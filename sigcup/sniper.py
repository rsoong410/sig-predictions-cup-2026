"""Realtime sniper: the taker, run on every pushed order book instead of on every engine loop.

    python -m sigcup sniper            # PAPER: every decision is logged (strategy "sniper"), nothing is sent
    python -m sigcup sniper --live     # also needs trading.live = true, [sniper] live = true and
                                       # [taker] engine_enabled = false in config.toml

Why: the engine's taker sees a mispriced book only when its loop next reads that book over REST, 30-90 s on
the read budget. The platform's realtime channels push the full book of every exchange that changed within
about a second and cost no REST budget (MECHANICS §10); a marketable order fills in ~0.8 s. A stale student
order, or a SIG quote that lags Kalshi, goes to whoever is first.

Reused, so the sniper prices, sizes and caps exactly like the engine's taker:
* the book stream: BookFeed + RealtimeClient (tournament/realtime.py, the `realtime --shadow` client);
* fair values: Engine.fair_values over the poller's k_latest, the mapping file and the overrides;
* account state: Engine.account_state (live: GET /orders and positions under the sniper's own read share;
  paper: the paper ledger); MarketStates: Engine._states;
* the decision: strategies/taker.generate with the RiskManager (threshold, FV band, depth levels, per-market
  cap, quarter Kelly), then the engine's portfolio budget (Engine.allocate); execution: Paper/LiveExecutor.

What it looks at:
* every pushed book, the moment it arrives (the take goes out from that same callback);
* every held book again when FVs refresh: Kalshi moved but the book did not, so nothing is pushed;
* depth other processes just read over REST (observe, the engine) from the shared cache, so switching the
  engine's taker off loses nothing that taker would have seen.
A held pushed book stops counting when its market needs a resync (reconnect, gap, token refresh: the sniper's
read share can't refetch 237 books, the next push brings it back), when an order in it may have expired
unannounced (nextExpiryAt), or when the socket has been silent for FEED_QUIET_S.

When it does not take (each reason counted in its heartbeat):
* paper unless trading.live AND [sniper] live AND --live. Live also refuses to start while [taker]
  engine_enabled is true, and stands down while a fresh engine heartbeat says its loop is taking;
* election-night mode unless [sniper] election_night = true; the STOP file; the daily-loss pause; positions or
  open orders unknown or older than ACCOUNT_MAX_AGE_S (fail closed); FVs older than FV_MAX_AGE_S;
* a take on that exchange is still in flight, or it took there less than cooldown_s ago and no positions read
  issued after that take has come back since. Whichever comes first frees the exchange. A take whose fill is
  known is added to that exchange's position until a read shows it, so the next take there is sized against
  it; a take with an unknown outcome (lost response) holds the exchange until that read;
* max_takes_per_min takes in the last minute, or no write token within WRITE_WAIT_S (the sniper's write
  share): a take that waits for budget is a take on a book that has moved on.

Threads: the websocket pump, the decisions and the FV/REST/heartbeat ticks run on the asyncio loop; account
reads run on a worker thread (they wait on the read share); live takes go out on one send thread, so a slow
POST never stalls the feed. Paper takes run inline (nothing leaves the machine).
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import threading
import time
import uuid
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable

from .config import Config
from .db import Store
from .engine import BlackoutExit, Engine, check_blackout
from .executor import LiveExecutor, PaperExecutor, replay_position
from .fv import FairValue, load_overrides
from .prices import TICK
from .strategies import taker
from .strategies.base import PRIORITY_QUOTE, Intent, MarketState, QuoteMeta, book_summary
from .timeutil import parse_iso
from .tournament.client import TournamentClient
from .tournament.models import Book, Market, Order
from .tournament.realtime import BookFeed, RealtimeClient, newer

log = logging.getLogger("sigcup.sniper")

NAME = "sniper"
ACCOUNT_MAX_AGE_S = 120.0  # positions/open orders read longer ago than this: fail closed (no takes)
FV_MAX_AGE_S = 60.0  # FVs not refreshed for this long: no takes (their stale flags are frozen too)
FEED_QUIET_S = 60.0  # no frame at all (Phoenix heartbeat replies count) for this long: held pushed books are not used
REST_SCAN_S = 2.0  # how often the shared cache is checked for depth another process just read
WRITE_WAIT_S = 1.0  # a live take waits at most this long for a write token, else it is deferred
DEFER_BACKOFF_S = 5.0  # a deferred take (no budget) is retried on that exchange after this
HEARTBEAT_S = 10.0
ENGINE_HB_MAX_AGE_S = 180.0  # an engine heartbeat older than this says nothing about what the engine does now


class _AccountReader:
    """The internal Engine's executor in live mode. The Engine reads the account through it (the live branch of
    account_state); takes go out through the sniper's own LiveExecutor on the send thread, so the refresh thread
    and the send thread never share one executor's bookkeeping."""

    mode = "live"


@dataclass
class _Held:
    """The newest book held for an exchange."""

    book: Book
    origin: str  # "rt": pushed by our feed; "rest": read over REST by another process (shared cache)
    expires_at: float | None = None  # rt: nextExpiryAt. After it an order in the book may be gone unannounced


@dataclass
class _Take:
    """Our latest take on an exchange, kept until a positions read issued after it has come back."""

    done_at: float
    yes_qty: float = 0.0  # signed YES shares it filled on arrival: added to the position until a read shows them
    price: float | None = None  # their YES price
    known: bool = True  # False: outcome unknown (lost response): the exchange waits for the positions read
    hold_s: float | None = None  # how long the exchange is left alone (None: cooldown_s)


@dataclass
class _Account:
    """One account read, as Engine.account_state returned it."""

    positions: dict[str, tuple[float, float | None]]
    cash: float
    orders: list[Order]
    qmeta: dict[str, QuoteMeta]
    at: float  # when it was issued: every fill before this is in it
    known: bool  # positions and open orders were both readable (else fail closed)


def with_fill(pos: tuple[float, float | None], yes_qty: float, price: float) -> tuple[float, float | None]:
    """A position (signed YES shares, side-relative average cost) after a fill of yes_qty at YES price `price`."""
    q, avg = pos
    if not q:
        p = replay_position([(yes_qty, price)])
    elif avg is None:
        return q + yes_qty, None
    else:
        p = replay_position([(q, avg if q > 0 else 1.0 - avg), (yes_qty, price)])
    return p.qty, p.avg_cost


def _ts(v: Any) -> float | None:
    """nextExpiryAt as epoch seconds (ISO-8601, or a number in s / ms); None when absent or unreadable."""
    if v is None or v == "":
        return None
    try:
        x = float(v)
        return x / 1000.0 if x > 1e11 else x
    except (TypeError, ValueError):
        pass
    try:
        dt = parse_iso(str(v))
    except ValueError:
        return None
    return dt.timestamp() if dt else None


def live_problems(cfg: Config) -> list[str]:
    """Why `sniper --live` must not start live (empty: it may)."""
    out = []
    if not cfg.trading.live:
        out.append("trading.live = false")
    if not cfg.sniper.live:
        out.append("[sniper] live = false")
    if not cfg.sniper.enabled:
        out.append("[sniper] enabled = false")
    if cfg.taker.engine_enabled:
        out.append("[taker] engine_enabled = true (the engine would take the same books; set it false and restart "
                   "the engine)")
    return out


class Sniper:
    """Holds the latest book per exchange and takes the moment a book is mispriced. Transport-agnostic: the feed
    calls on_book / on_resync; serve() drives tick() and refresh_account() (tests call them directly)."""

    def __init__(
        self,
        cfg: Config,
        store: Store,
        client: TournamentClient | None,
        executor: PaperExecutor | LiveExecutor,
        *,
        clock: Callable[[], float] = time.time,
        submit: Callable[[Callable[[], None]], Any] | None = None,
        feed: BookFeed | None = None,
    ):
        self.cfg = cfg
        self.store = store
        self.client = client
        self.executor = executor
        self.clock = clock
        self.live = isinstance(executor, LiveExecutor)
        if self.live:
            executor.write_wait_s = WRITE_WAIT_S
        # submit(fn) runs a take: inline by default (paper, tests); the live process passes its send thread's submit
        self.submit = submit or (lambda fn: fn())
        self.feed = feed
        # The engine's machinery, for its helpers only (this Engine never steps).
        self.eng = Engine(cfg, store, client, _AccountReader() if self.live else executor, clock=clock)
        self.risk = self.eng.risk
        self.lock = threading.RLock()
        self.markets: list[Market] = []
        self.by_ex: dict[str, Market] = {}
        self.fvs: dict[str, FairValue] = {}
        self.acct: _Account | None = None
        self.bankroll: float | None = None
        self.paused = ""  # the daily-loss pause reason ("" = not paused)
        self._spent_since_engine = 0.0  # cash our takes used since the engine last counted sniper inventory
        self.books: dict[str, _Held] = {}
        self._takes: dict[str, _Take] = {}
        self._inflight: set[str] = set()
        self._own: dict[str, list[tuple[Order, float | None]]] = {}  # our take remainders resting since (until expiry)
        self._sent: deque[float] = deque()  # when takes went out (max_takes_per_min)
        self._force_positions = False
        never = float("-inf")
        self._fv_at = self._acct_at = self._rest_at = self._hb_at = self._push_at = never
        self._rest_seen: dict[str, float] = {}
        self._stop_seen: tuple[float, bool] = (never, False)
        self._engine: dict[str, Any] = {}  # the engine's last heartbeat detail (when fresh)
        self._block: str | None = "starting"
        self.stats: dict[str, int] = defaultdict(int)
        self.skipped: dict[str, int] = defaultdict(int)
        self.last_take: dict[str, Any] | None = None
        self.last_error: str | None = None
        self._fast: list[dict[str, Any]] = []  # 10-04 phase 2: the ladder's fast exits placed (ex, side, price, qty, at, oid)
        self._fast_sent: deque[float] = deque()
        self.last_fast_exit: dict[str, Any] | None = None

    # ------------------------------------------------------------------ inputs
    def refresh_markets(self) -> list[Market]:
        """The market list: the shared cache, re-read from the API (sniper read share) only when it is old."""
        return self.eng.md.refresh_markets(self.cfg.observe.market_refresh_s)

    def refresh_fv(self, now: float | None = None) -> None:
        """FVs exactly as the engine computes them, from the DB only (the poller's quotes; never a Kalshi call); then
        the bankroll, the daily-loss pause and the engine's heartbeat; then every held book again."""
        now = self.clock() if now is None else now
        eng = self.eng
        markets = [m for m in eng.md.load_markets() if m.exchange_id]
        eng.load_mapping()
        overrides = load_overrides(self.cfg.path(self.cfg.fv.overrides_file))
        fvs, _ = eng.fair_values(markets, eng.kalshi_quotes(now), overrides, now)
        with self.lock:
            self.markets, self.fvs = markets, fvs
            self.by_ex = {m.exchange_id: m for m in markets}
            self._fv_at = now
        self._update_risk(now)
        self._read_engine()
        self.sweep(now)

    def refresh_account(self, now: float | None = None) -> None:
        """Positions and open orders, the engine's way (live: API reads under the sniper's read share, on a worker
        thread; paper: the paper ledger). Both are re-read every time."""
        now = self.clock() if now is None else now
        self._acct_at = now
        self._force_positions = False
        eng = self.eng
        # The sniper's cadence, not the engine's periods. An empty previous order list skips the engine's
        # vanished-order fills check: it only decides whether to re-read positions, which happens anyway, and it
        # would cost one of the sniper's few reads.
        eng._last_orders = eng._last_positions = float("-inf")
        eng._live_orders = []
        ex_ids = [m.exchange_id for m in self.markets if m.status == "open"]
        positions, cash, orders, qmeta = eng.account_state(now, ex_ids)
        known = eng.positions_known and eng.orders_known
        positions_read = known and (not self.live or eng._last_positions == now)
        acct = _Account(dict(positions), float(cash or 0.0), list(orders), dict(qmeta), now, known)
        fast: list[tuple[Intent, MarketState]] = []
        with self.lock:
            prev = self.acct
            self.acct = acct
            self.stats["account_reads"] += 1
            if positions_read:  # takes done before this read was issued are in it: drop them from the overlay
                for ex in [ex for ex, t in self._takes.items() if t.done_at <= now]:
                    del self._takes[ex]
            if self.cfg.sniper.ladder_fast_exits and positions_read:
                try:  # 10-04 phase 2: the ladder's fills since the last read, offered at once
                    fast = self.ladder_fast_exits(prev, acct, now)
                except Exception as e:  # noqa: BLE001 - never a reason to stop the reads; the engine's loop covers them
                    log.exception("ladder fast exits failed")
                    self.error(f"fast exits: {type(e).__name__}: {e}")
                    fast = []
        for it, ms in fast:
            self.submit(lambda it=it, ms=ms: self._exec_exit(it, ms))
        if not known:
            self.error("account unreadable: failing closed (no takes)")

    def account_due(self, now: float | None = None) -> bool:
        now = self.clock() if now is None else now
        return self._force_positions or now - self._acct_at >= self.cfg.sniper.account_refresh_s

    def _update_risk(self, now: float) -> None:
        """Bankroll (as the engine marks it) and the daily-loss pause, which the engine's taker path obeys too."""
        acct = self.acct
        if acct is None or not self.fvs:
            return
        marks = Engine.marks(self.markets, self.fvs, self.eng.md.latest_tops())
        self.bankroll = self.eng.bankroll(acct.cash, acct.positions, marks)
        if not acct.known:
            return  # no verdict without positions (the engine does the same); no takes either
        # decision 1 (10-01 evening) / overnight B4: only the engine's clean single-snapshot readings record the
        # day's opening bankroll and count toward the daily loss; the sniper reads its cash and positions apart,
        # so it obeys the pause state only (its own _snap_ok was never set, so its readings still counted)
        try:
            paused, why = self.risk.daily_status(None, now, self.eng.mode)
        except sqlite3.Error as e:  # e.g. the engine created today's row a moment ago: no takes until re-checked
            paused, why = True, f"daily-loss check failed: {e}"
        self.paused = (why or "paused") if paused else ""

    def _read_engine(self) -> None:
        """The engine's last heartbeat: is its loop taking (live interlock), is it in election-night mode?"""
        row = self.store.one("SELECT ts, detail FROM heartbeats WHERE process='engine'")
        d: Any = {}
        if row is not None and time.time() - (row["ts"] or 0.0) <= ENGINE_HB_MAX_AGE_S:  # heartbeats use wall time
            try:
                d = json.loads(row["detail"] or "{}")
            except ValueError:
                d = {}
        new = d if isinstance(d, dict) else {}
        if new.get("loop_id") != self._engine.get("loop_id"):
            self._spent_since_engine = 0.0  # the engine's sniper inventory now includes our takes so far
        self._engine = new

    # ------------------------------------------------------------------ the feed
    def on_book(self, book: Book) -> list[Intent]:
        """BookFeed callback for every pushed book: hold it and, if the taker would take, take now."""
        now = self.clock()
        book.ts = now  # arrival, on our clock
        with self.lock:
            self.stats["books_seen"] += 1
            self._push_at = now
            self.books[book.exchange_id] = _Held(book, "rt", _ts(book.next_expiry_at))
            return self._consider(book.exchange_id, book, now, "push")

    def on_resync(self, market_id: str) -> None:
        """BookFeed callback: (re)connect, token refresh, a revision gap or resyncRequired. That market's pushed books
        may be stale now; they are dropped until the feed pushes them again (a REST resync of every market does not
        fit the sniper's read share)."""
        with self.lock:
            self.stats["resyncs"] += 1
            for ex, held in list(self.books.items()):
                if held.origin == "rt" and held.book.market_id == str(market_id):
                    del self.books[ex]

    def scan_rest(self, now: float | None = None) -> int:
        """Depth that another process (observe, the engine) just read over REST: a book the feed hasn't given us,
        or a newer one. Returns the takes sent."""
        now = self.clock() if now is None else now
        self._rest_at = now
        fresh = self.eng.md.latest_depth(max_age=self.eng.taker_depth_max_age)
        n = 0
        with self.lock:
            for ex, b in fresh.items():
                if b.ts <= self._rest_seen.get(ex, float("-inf")):
                    continue
                self._rest_seen[ex] = b.ts
                held = self.books.get(ex)
                if held is not None and self._usable(held, now) and not newer(
                        (held.book.as_of_seq, held.book.as_of_at), (b.as_of_seq, b.as_of_at)):
                    continue  # what we hold is at least as new
                self.books[ex] = _Held(b, "rest")
                n += len(self._consider(ex, b, now, "rest"))
        return n

    def sweep(self, now: float | None = None) -> int:
        """Every usable held book again, against the FVs just refreshed. Returns the takes sent."""
        now = self.clock() if now is None else now
        n = 0
        with self.lock:
            for ex, held in list(self.books.items()):
                if self._usable(held, now):
                    n += len(self._consider(ex, held.book, now, "fv"))
        return n

    def _usable(self, held: _Held, now: float) -> bool:
        """May a held book (not pushed just now) still be traded on?"""
        if held.origin == "rest":
            return now - held.book.ts <= self.eng.taker_depth_max_age  # the engine's own limit for taking on depth
        if held.expires_at is not None and now >= held.expires_at:
            return False
        rx = self.feed.stats.last_rx_ts if self.feed is not None else float("-inf")
        return now - max(self._push_at, rx) <= FEED_QUIET_S

    # ------------------------------------------------------------------ decisions
    def _consider(self, ex: str, book: Book, now: float, trigger: str) -> list[Intent]:
        """The taker on this book; the take goes out at once unless a guard says no. Caller holds the lock."""
        m = self.by_ex.get(ex)
        fv = self.fvs.get(m.market_id) if m is not None else None
        acct = self.acct
        if m is None or fv is None or acct is None or self.bankroll is None:
            return []  # starting up, or a market we don't know yet
        ms = self._state(m, fv, book, acct, now)
        takes = [i for i in taker.generate(ms, self.cfg, self.risk, self.bankroll) if i.kind == "take"]
        if not takes:
            return []
        self.stats["would_take"] += 1
        why_not = self._global_block(now) or self._exchange_block(ex, now) or self._cash_gate(takes[0], ms)
        if why_not:
            self.skipped[why_not] += 1
            return []
        # A book is never mispriced on both sides of one FV (bid >= fv + t > fv - t >= ask would be crossed).
        return self._dispatch(takes[0], ms, now, trigger)

    def _global_block(self, now: float) -> str | None:
        """Why the sniper takes nothing at all right now (None: it may take)."""
        c = self.cfg.sniper
        if not c.enabled:
            return "disabled"
        if self.cfg.is_election_night or self._engine.get("trading_mode") == "election_night":
            if not c.election_night:
                return "election_night"
            if not self.cfg.is_election_night:
                return "election_night_mode"  # the engine runs the night's parameters, the sniper doesn't
        at, stop = self._stop_seen
        if not 0.0 <= now - at < 0.5:  # the STOP file, checked at most twice a second
            stop = self.risk.stop_requested()
            self._stop_seen = (now, stop)
        if stop:
            return "stop"
        if self.paused:
            return "paused"
        acct = self.acct
        if acct is None or self.bankroll is None or not self.fvs:
            return "starting"
        if not acct.known:
            return "account_unknown"
        if now - acct.at > ACCOUNT_MAX_AGE_S:
            return "account_stale"
        if now - self._fv_at > FV_MAX_AGE_S:
            return "fv_stale"
        if self.live and self._engine.get("engine_taker") is True:
            return "engine_taking"  # config says engine_enabled = false, but the running engine hasn't restarted
        return None

    def _cash_gate(self, it: Intent, ms: MarketState) -> str | None:
        """10-01 21:2x strategist decision, walls get cash first: a take that adds exposure needs free cash above
        sniper.min_free_cash_pct of bankroll at FV, every wall level funded (the engine's heartbeat says so), and
        open sniper inventory at cost + this take within sniper.max_inventory_pct of bankroll. A take that only
        closes part of a position (frees cash at FV + t or better) is always allowed."""
        c = self.cfg.sniper
        acct = self.acct
        if acct is None or self.bankroll is None:
            return "starting"
        pos = float(ms.position or 0.0)
        qty = float(it.qty or 0)
        px = float(it.price or 0.0)
        for o in (getattr(ms, "open_orders", None) or []):  # orders after R1-R4 item 3: never cross our own orders
            yp = o.yes_price if o.open else None
            if yp is not None and ((it.side == "bid" and not o.is_yes_bid and yp <= px + 1e-9)
                                   or (it.side == "ask" and o.is_yes_bid and yp >= px - 1e-9)):
                return "own_order"
        if (it.side == "ask" and pos >= qty - 1e-9) or (it.side == "bid" and -pos >= qty - 1e-9):
            # closing only; overnight orders A3: it may not leave our resting sells above the shares still held
            side_c = "ask" if pos > 0 else "bid"
            resting = sum(float(o.quantity) for o in (getattr(ms, "open_orders", None) or [])
                          if o.open and ("bid" if o.is_yes_bid else "ask") == side_c)
            if resting > abs(pos) - qty + 0.5:
                return "a3_resting_sells"
            return None
        if not c.allow_new_takes:
            return "no_new_takes"  # four-day orders item 6: closing takes only, until further notice
        bank = max(0.0, self.bankroll)
        if c.min_free_cash_pct > 0 and acct.cash < bank * c.min_free_cash_pct / 100.0:
            return "free_cash_gate"
        if c.require_walls_full and self._engine.get("walls_full") is not True:
            return "walls_not_full"
        if c.max_inventory_pct > 0:
            inv = self._engine.get("sniper_inv_cost")
            if inv is None:
                return "inventory_unknown"
            px = float(it.price or 0.0)
            cost = qty * (px if it.side == "bid" else 1.0 - px)
            if float(inv) + self._spent_since_engine + cost > bank * c.max_inventory_pct / 100.0:
                return "inventory_cap"
        return None

    def _cooling(self, ex: str, now: float) -> bool:
        """Is the exchange still left alone after our last take there? (Kept until a positions read drops it.)"""
        t = self._takes.get(ex)
        if t is None:
            return False
        hold = self.cfg.sniper.cooldown_s if t.hold_s is None else t.hold_s
        return not t.known or now - t.done_at < hold

    def _exchange_block(self, ex: str, now: float) -> str | None:
        """Why not on this exchange right now: one take in flight, the cooldown, the per-minute cap."""
        if ex in self._inflight:
            return "in_flight"
        if self._cooling(ex, now):
            return "cooldown"
        while self._sent and now - self._sent[0] >= 60.0:
            self._sent.popleft()
        if len(self._sent) >= max(0, int(self.cfg.sniper.max_takes_per_min)):
            return "max_takes_per_min"
        return None

    def _positions(self, acct: _Account) -> dict[str, tuple[float, float | None]]:
        """The last read's positions, plus the fills of our takes that read cannot contain yet."""
        if not self._takes:
            return acct.positions
        out = dict(acct.positions)
        for ex, t in self._takes.items():
            if t.known and t.yes_qty and t.price is not None:
                out[ex] = with_fill(out.get(ex, (0.0, None)), t.yes_qty, t.price)
        return out

    def _orders(self, acct: _Account, now: float) -> list[Order]:
        """The last read's open orders, plus remainders of our own takes still resting (GET /orders may not show them
        yet): they are ours in the book (not liquidity to take) and count against the cap."""
        seen = {o.order_id for o in acct.orders}
        own = []
        for ex in list(self._own):
            self._own[ex] = [(o, exp) for o, exp in self._own[ex] if exp is None or exp > now]
            own += [o for o, _ in self._own[ex] if o.order_id not in seen]
            if not self._own[ex]:
                del self._own[ex]
        return acct.orders + own if own else acct.orders

    # ------------------------------------------------------------------ 10-04 phase 2: the ladder's fast exits
    def ladder_fills(self, prev: _Account | None, acct: _Account) -> list[tuple[str, bool, float, float]]:
        """The touch ladder's entry fills between two account reads: per exchange and contract, the shares its entry
        orders (touch:e*) lost since the last read (an order gone counts in full), at most what the position moved that
        way (an entry cancelled by the engine moves nothing). -> [(exchange, YES held?, shares, cost a share)]."""
        if prev is None or not prev.known or not acct.known:
            return []
        cur = {o.order_id: o for o in acct.orders}
        agg: dict[tuple[str, bool], list[float]] = {}
        for o in prev.orders:
            m = prev.qmeta.get(o.order_id)
            if m is None or not str(m.strategy or "").startswith("touch:e") or o.yes_price is None:
                continue
            c = cur.get(o.order_id)
            lost = float(o.quantity) - (float(c.quantity) if c is not None else 0.0)
            if lost <= 0.5:
                continue
            yes = bool(o.is_yes_bid)  # touch:eb: a YES bid (YES bought); touch:ea: a YES offer (NO bought)
            a = agg.setdefault((o.exchange_id, yes), [0.0, 0.0])
            a[0] += lost
            a[1] += lost * (o.yes_price if yes else 1.0 - o.yes_price)
        out = []
        for (ex, yes), (q, cq) in agg.items():
            p0 = float((prev.positions.get(ex) or (0.0, None))[0] or 0.0)
            p1 = float((acct.positions.get(ex) or (0.0, None))[0] or 0.0)
            moved = (p1 - p0) if yes else (p0 - p1)
            got = min(q, max(0.0, moved))
            if got >= 1.0:
                out.append((ex, yes, got, cq / q))
        return out

    def _exit_block(self, now: float) -> str | None:
        """Why no fast exit goes out now (None: it may)."""
        c, cc = self.cfg.sniper, self.cfg.catcher
        if not c.enabled or not c.ladder_fast_exits:
            return "disabled"
        if not (cc.touch_on and cc.touch_ladder):
            return "ladder_off"
        at, stop = self._stop_seen
        if not 0.0 <= now - at < 0.5:
            stop = self.risk.stop_requested()
            self._stop_seen = (now, stop)
        if stop:
            return "stop"
        if self.paused:
            return "paused"
        acct = self.acct
        if acct is None or not acct.known or self.bankroll is None:
            return "account_unknown"
        if now - acct.at > ACCOUNT_MAX_AGE_S:
            return "account_stale"
        if not self.cfg.risk.race_closes_exempt:
            return "race_guard"  # (the race guard counts closes: the engine's loop places them, under its guard)
        try:
            row = self.store.one("SELECT value FROM kv WHERE key='touch_off'")
            st = json.loads(row["value"]) if row and row["value"] else {}
        except Exception:  # noqa: BLE001 - unknown: the engine's loop decides
            return "ladder_state_unknown"
        if st.get("off"):
            return "ladder_off"  # (the tripwire: the engine cancels every ladder order)
        return None

    def ladder_fast_exits(self, prev: _Account | None, acct: _Account, now: float) -> list[tuple[Intent, MarketState]]:
        """10-04 phase 2: the ladder's entry fills since the last account read, offered at once - the engine's exit price
        rule (Engine.touch_ladder): one tick inside the others' best opposite price where the spread is touch_inside_ticks+
        ticks, else that price, then the ticks behind it; never under the shares' cost + one tick; one order a price (none
        where a ladder exit of ours rests); touch_size shares or touch_level_pct of bankroll a level. Guards: never crossing
        the others' book or our own orders, our resting closes + these <= the shares held (A3), the STOP file, the day's
        pause, the ladder's tripwire, fast_exits_per_min. Only for fills seen inside touch_fast_window_s (else the engine's
        loop offers them). Caller holds the lock."""
        why = self._exit_block(now)
        if why:
            if why != "disabled":
                self.skipped[f"fast_exit_{why}"] += 1
            return []
        win = float(self.cfg.catcher.touch_fast_window_s or 0.0)
        if prev is None or not win or acct.at - prev.at > max(5.0, win - 60.0):
            return []  # (the fills may be older than the engine's hand-off window: its loop offers them)
        out: list[tuple[Intent, MarketState]] = []
        for ex, yes, q, cost in self.ladder_fills(prev, acct):
            self.stats["ladder_fills_seen"] += 1
            out += self._fast_exit(ex, yes, q, cost, acct, now)
        return out

    def _fast_live(self, ex: str, after: float) -> list[dict[str, Any]]:
        """Fast exits placed on this exchange after `after` (the account read that cannot show them yet)."""
        return [f for f in self._fast if f["ex"] == ex and f["at"] >= after]  # (placed right after the read: counted)

    def _fast_exit(self, ex: str, yes: bool, q: float, cost: float, acct: _Account, now: float) -> list[tuple[Intent, MarketState]]:
        c, s = self.cfg.catcher, self.cfg.sniper
        m = self.by_ex.get(ex)
        fv = self.fvs.get(m.market_id) if m is not None else None
        held_b = self.books.get(ex)
        if m is None or fv is None or held_b is None or not self._usable(held_b, now):
            self.skipped["fast_exit_no_book"] += 1
            return []
        ms = self._state(m, fv, held_b.book, acct, now)
        o = ms.others
        bb = o.best_bid if o is not None else None
        ba = o.best_ask if o is not None else None
        if bb is None or ba is None:
            self.skipped["fast_exit_no_book"] += 1
            return []
        x_side = "ask" if yes else "bid"
        pos = float(ms.position or 0.0)
        held_now = max(0.0, pos if yes else -pos)
        mine = [od for od in (ms.open_orders or []) if od.open and od.yes_price is not None]

        def strat(od) -> str:
            qm = ms.quote_meta.get(od.order_id)
            return str(qm.strategy or "") if qm is not None else ""

        def closes(st: str) -> bool:
            return st == "" or st.startswith(("unwind", "risk", "touch:x", "news:exit", "news:fast", "bank:runner", "mid:x", "cov:x", "sl:x"))

        new = self._fast_live(ex, acct.at)
        rest_closes = sum(float(od.quantity) for od in mine if ("bid" if od.is_yes_bid else "ask") == x_side
                          and closes(strat(od))) + sum(float(f["qty"]) for f in new if f["side"] == x_side)
        min_q = max(1, int(self.cfg.risk.min_order_qty))
        q = min(q, held_now - rest_closes)  # (A3: our resting closes never past the shares held)
        if q < min_q:
            self.skipped["fast_exit_a3"] += 1
            return []
        # (10-04 phase 2, after the first watches: the new shares may join a price where a ladder exit of ours already
        # rests - a second order behind ours; one order a price only among this read's own fast exits. A3 above still
        # caps every close at the shares held)
        have = {round(float(f["price"]), 3) for f in new if f["side"] == x_side}
        our_bids = [od.yes_price for od in mine if od.is_yes_bid] + [float(f["price"]) for f in new if f["side"] == "bid"]
        our_asks = [od.yes_price for od in mine if not od.is_yes_bid] + [float(f["price"]) for f in new if f["side"] == "ask"]
        spread_t = int(round((ba - bb) / TICK))
        inside = spread_t >= c.touch_inside_ticks
        k_n = max(0, int(c.touch_ladder_levels))
        if yes:
            lv = ([(round(ba - TICK, 3), "in")] if inside else []) + [(round(ba + k * TICK, 3), str(k)) for k in range(k_n + 1)]
        else:
            lv = ([(round(bb + TICK, 3), "in")] if inside else []) + [(round(bb - k * TICK, 3), str(k)) for k in range(k_n + 1)]
        lvl_cash = max(0.0, float(self.bankroll or 0.0)) * c.touch_level_pct / 100.0
        out: list[tuple[Intent, MarketState]] = []
        left = q
        while self._fast_sent and now - self._fast_sent[0] >= 60.0:
            self._fast_sent.popleft()
        for px, lab in lv:
            if left < min_q:
                break
            if len(self._fast_sent) >= max(0, int(s.fast_exits_per_min)):
                self.skipped["fast_exit_per_min"] += 1
                break
            if px in have or not (0.005 - 1e-9 <= px <= 0.995 + 1e-9):
                continue
            if (yes and px <= bb + 1e-9) or (not yes and px >= ba - 1e-9):
                continue  # never crossing the others' book
            if (yes and our_bids and px <= max(our_bids) + 1e-9) or (not yes and our_asks and px >= min(our_asks) - 1e-9):
                continue  # never crossing our own orders
            cp = px if yes else 1.0 - px
            if cp < cost + TICK - 1e-9:
                continue  # never under the shares' cost + one tick
            qq = int(min(c.touch_size, lvl_cash / max(cp, 0.005), left) + 1e-6)
            if qq < min_q or qq * cp < 25.0:
                continue  # (not worth one of the sniper's writes: the engine's loop offers it after the window)
            ahead = float(sum(x.quantity for x in ((o.asks if yes else o.bids) or []) if abs(x.price - px) < 1e-9))
            it = Intent(strategy=f"touch:x{'a' if yes else 'b'}{px:.3f}", market_id=ms.market_id, exchange_id=ex,
                        fv=ms.fv.fv, fv_detail=ms.fv.as_dict(), book=book_summary(ms.book), kind="quote", side=x_side,
                        price=px, qty=qq, ttl_s=0.0, priority=PRIORITY_QUOTE,
                        sizing={"ladder": {"level": lab, "ahead": ahead, "role": "x", "best": ba if yes else bb,
                                           "spread_ticks": spread_t, "cash": round(qq * cp, 2), "fast": True}},
                        reason=(f"touch ladder fast exit (10-04 phase 2): {q:,.0f} {'YES' if yes else 'NO'} bought at "
                                f"{cost:.3f} since the last read, offered at level {lab} ({cp:.3f}); held {held_now:,.0f}"))
            out.append((it, ms))
            self._fast_sent.append(now)
            have.add(px)
            left -= qq
            # (counted at once: the next fill of this read sees it)
            self._fast.append({"ex": ex, "side": x_side, "price": px, "qty": qq, "at": now, "oid": None, "intent": it.intent_id})
        return out

    def _exec_exit(self, it: Intent, ms: MarketState) -> None:
        """Send one fast exit (one write) and name it for the engine (kv 'touch_fast': order id -> placed at)."""
        status = "error"
        try:
            self.executor.execute([it], {ms.market_id: ms}, f"{NAME}-x-{uuid.uuid4().hex[:10]}")
            row = self.store.one("SELECT status FROM intents WHERE intent_id=?", (it.intent_id,))
            status = (row["status"] if row is not None else None) or status
        except Exception as e:  # noqa: BLE001 - the engine's loop offers them instead
            log.exception("fast exit %s on %s failed", it.intent_id, it.exchange_id)
            self.error(f"fast exit on {it.exchange_id}: {type(e).__name__}: {e}")
        if isinstance(self.executor, LiveExecutor):
            self.executor.placed_since_read.clear()
            self.executor.fresh.clear()
        oid = None
        try:
            r = self.store.one("SELECT order_id FROM t_orders WHERE intent_id=?", (it.intent_id,))
            if r is None:
                r = self.store.one("SELECT order_id FROM paper_orders WHERE intent_id=?", (it.intent_id,))
            oid = str(r["order_id"]) if r is not None else None
        except Exception:  # noqa: BLE001
            oid = None
        now = self.clock()
        ok = status in ("sent", "unknown") or status.startswith("paper_")
        with self.lock:
            for f in self._fast:
                if f.get("intent") == it.intent_id:
                    f["oid"] = oid
                    if not ok:
                        f["qty"] = 0  # (nothing rests: the A3 count drops it)
            win = float(self.cfg.catcher.touch_fast_window_s or 0.0) or 600.0
            self._fast = [f for f in self._fast if now - f["at"] < max(win, 600.0)]
            self.stats[f"fast_exits_{'sent' if ok else status}"] += 1
            self.last_fast_exit = {"ex": it.exchange_id, "side": it.side, "price": it.price, "qty": it.qty,
                                   "status": status, "at": round(now, 3)}
        if ok and oid:
            try:
                row = self.store.one("SELECT value FROM kv WHERE key='touch_fast'")
                st = json.loads(row["value"]) if row and row["value"] else {}
                st = {k: v for k, v in st.items() if now - float(v) < 3600.0}
                st[oid] = now
                self.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('touch_fast', ?, ?)",
                                   (json.dumps(st), now))
            except Exception as e:  # noqa: BLE001 - unnamed: the engine counts it as its own exit (never offers twice)
                log.warning("touch_fast kv: %s", e)
        log.info("ladder fast exit %s %s %s@%s -> %s", it.exchange_id, it.side, it.qty, it.price, status)

    def _state(self, m: Market, fv: FairValue, book: Book, acct: _Account, now: float) -> MarketState:
        """The MarketState the engine would build for this market with this book (own orders stripped in live,
        liquidity our paper takes consumed removed in paper)."""
        return self.eng._states([m], {m.market_id: fv}, {}, {m.exchange_id: book}, self._positions(acct),
                                self._orders(acct, now), acct.qmeta, now)[m.market_id]

    def _dispatch(self, it: Intent, ms: MarketState, now: float, trigger: str) -> list[Intent]:
        """Through the engine's portfolio budget, then out (one write). Caller holds the lock."""
        acct = self.acct
        assert acct is not None and self.bankroll is not None
        it.strategy = NAME
        it.reason = f"{trigger}: {it.reason}"
        it.sizing = {**it.sizing, "trigger": trigger, "book_age_s": round(max(0.0, now - (ms.book.ts if ms.book else now)), 3)}
        states = self.eng._states(self.markets, self.fvs, {}, {}, self._positions(acct), self._orders(acct, now),
                                  acct.qmeta, now)
        states[ms.market_id] = ms
        kept = [i for i in self.eng.allocate([it], states, self.bankroll, cash=acct.cash) if i.kind == "take"]
        if not kept:
            self.skipped["portfolio_budget"] += 1
            return []
        it = kept[0]
        px = float(it.price or 0.0)
        self._spent_since_engine += float(it.qty or 0) * (px if it.side == "bid" else 1.0 - px)
        self._inflight.add(it.exchange_id)
        self._sent.append(now)
        self.stats["dispatched"] += 1
        log.info("sniper %s %s: %s", "LIVE" if self.live else "paper", trigger, it.summary())
        self.submit(lambda: self._execute(it, ms))
        return [it]

    def _execute(self, it: Intent, ms: MarketState) -> None:
        """Send one take (one write) and keep what came back: the cooldown, the fill, a resting remainder."""
        ex = it.exchange_id
        status, result = "error", {}
        try:
            self.executor.execute([it], {ms.market_id: ms}, f"{NAME}-{uuid.uuid4().hex[:10]}")
            row = self.store.one("SELECT status, result FROM intents WHERE intent_id=?", (it.intent_id,))
            if row is not None:
                status = row["status"] or status
                result = json.loads(row["result"]) if row["result"] else {}
        except Exception as e:  # one failed take must never stop the feed; unknown outcome: wait for a read
            log.exception("sniper take %s on %s failed", it.intent_id, ex)
            self.error(f"take on {ex}: {type(e).__name__}: {e}")
        if isinstance(self.executor, LiveExecutor):
            # Bookkeeping for the engine's account reads, which never run through this executor (the sniper tracks
            # its own resting remainders in _own): keep it from growing for the life of the process.
            self.executor.placed_since_read.clear()
            self.executor.fresh.clear()
        done = self.clock()
        take = _outcome(it, status, result if isinstance(result, dict) else {}, done)
        rest = _remainder(it, status, result if isinstance(result, dict) else {}, done)
        went_out = self.live and status in ("sent", "unknown", "error")
        traded_on = ms.book.ts if ms.book is not None else float("inf")
        with self.lock:
            self._inflight.discard(ex)
            self._takes[ex] = take
            if rest is not None:
                self._own.setdefault(ex, []).append(rest)
            if went_out:
                held = self.books.get(ex)
                # Our order changed that book: drop the snapshot we traded on (a push that arrived while the take was
                # in flight is newer and stays) and any REST copy, which may predate the trade.
                if held is not None and (held.origin == "rest" or held.book.ts <= traded_on):
                    del self.books[ex]
                self._force_positions = True  # re-read positions as soon as the read share allows
            kind = ("sent" if status in ("sent", "unknown") or status.startswith("paper_") else
                    "deferred" if status == "deferred" else "failed")
            self.stats[f"takes_{kind}"] += 1
            self.last_take = {"market": it.market_id, "side": it.side, "price": it.price, "qty": it.qty,
                              "status": status, "filled": abs(take.yes_qty), "trigger": it.sizing.get("trigger"),
                              "at": round(done, 3)}
        if went_out:
            # As the engine does after its own orders: never act on the pre-trade snapshot in the shared cache again.
            self.store.execute("UPDATE t_book_depth_latest SET ts=0 WHERE exchange_id=?", (ex,))
            self.store.execute("UPDATE t_book_top_latest SET ts=0 WHERE exchange_id=?", (ex,))
        log.info("sniper take %s %s %s@%s -> %s (filled %s)", it.market_id, it.side, it.qty, it.price, status,
                 abs(take.yes_qty))

    # ------------------------------------------------------------------ housekeeping
    def tick(self, now: float | None = None) -> None:
        """Periodic work on the event loop (DB only, never an API call): FVs, the REST cache, the heartbeat."""
        now = self.clock() if now is None else now
        if self.cfg.sniper.enabled:
            if now - self._fv_at >= self.cfg.sniper.fv_refresh_s:
                self.refresh_fv(now)
            if now - self._rest_at >= REST_SCAN_S:
                self.scan_rest(now)
        if now - self._hb_at >= HEARTBEAT_S:
            self.heartbeat(now)

    def error(self, msg: str) -> None:
        self.stats["errors"] += 1
        self.last_error = f"{time.strftime('%H:%M:%S')} {msg}"

    def status(self, now: float) -> str:
        block = self._global_block(now)
        if block != self._block:  # say it once when the reason changes, not on every push
            if block:
                log.warning("sniper not taking: %s", block)
            else:
                log.info("sniper taking (was: %s)", self._block)
            self._block = block
        names = {"disabled": "disabled", "election_night": "off-election-night", "election_night_mode": "off-election-night",
                 "stop": "stopped", "paused": "paused", "starting": "waiting", "account_unknown": "blind",
                 "account_stale": "blind", "fv_stale": "fv-stale", "engine_taking": "engine-taking"}
        if block:
            return names.get(block, block)
        rx = self.feed.stats.last_rx_ts if self.feed is not None else float("-inf")
        if self.feed is not None and now - max(self._push_at, rx) > FEED_QUIET_S:
            return "quiet"
        return "ok"

    def heartbeat(self, now: float | None = None) -> dict[str, Any]:
        now = self.clock() if now is None else now
        self._hb_at = now
        with self.lock:
            status = self.status(now)
            acct = self.acct
            detail: dict[str, Any] = {
                "mode": "live" if self.live else "paper",
                "books_seen": self.stats["books_seen"],
                "books_held": len(self.books),
                "would_take": self.stats["would_take"],
                "takes_sent": self.stats["takes_sent"],
                "takes_failed": self.stats["takes_failed"],
                "takes_deferred": self.stats["takes_deferred"],
                "skipped": dict(self.skipped),
                "fast_exits": {"fills_seen": self.stats["ladder_fills_seen"], "sent": self.stats["fast_exits_sent"],
                               "last": self.last_fast_exit},  # (10-04 phase 2)
                "in_flight": len(self._inflight),
                "cooling": sum(1 for ex in self._takes if self._cooling(ex, now)),
                "last_take": self.last_take,
                "last_error": self.last_error,
                "bankroll": None if self.bankroll is None else round(self.bankroll, 2),
                "fv_age_s": None if self._fv_at == float("-inf") else round(now - self._fv_at, 1),
                "account_age_s": None if acct is None else round(now - acct.at, 1),
                "account_known": None if acct is None else acct.known,
            }
            if self.feed is not None:
                s = self.feed.stats
                detail["feed"] = {"batches": s.batches, "books": s.books_applied, "gaps": s.gaps, "resyncs": s.resyncs,
                                  "mode": s.mode, "fallbacks": s.fallbacks, "gap_waits": s.gap_waits, "gap_filled": s.gap_filled,
                                  "reconnects": s.reconnects, "joined": sum(1 for t in self.feed.topics.values() if t.joined)}
        self.store.heartbeat(status, detail, process=NAME)
        return detail


def _outcome(it: Intent, status: str, result: dict, done: float) -> _Take:
    """What a take did, for the cooldown and the position overlay."""
    sign = 1.0 if it.side == "bid" else -1.0
    if status.startswith("paper_"):
        fills = result.get("fills") or []
        q = sum(float(f[0]) for f in fills)
        px = sum(float(f[0]) * float(f[1]) for f in fills) / q if q else None
        return _Take(done, sign * q, px)
    if status == "sent":
        q = abs(float(result.get("quantityTraded") or 0.0))
        # The limit, not fillPrice (whose side convention for a canonicalized sell is unverified): it overstates
        # the cost of the shares either way, which is the safe side for the cap.
        return _Take(done, sign * q, it.price if q else None)
    if status in ("rejected", "failed"):
        return _Take(done)  # nothing traded; the exchange still rests cooldown_s before another try
    if status == "deferred":
        return _Take(done, hold_s=DEFER_BACKOFF_S)  # nothing went out (budget): try again shortly
    return _Take(done, known=False)  # unknown / error: may have traded; hold the exchange until positions are read


def _remainder(it: Intent, status: str, result: dict, done: float) -> tuple[Order, float | None] | None:
    """Our take's unfilled rest, if it went on to rest until its expiry (ioc_ttl_s)."""
    exp = done + it.ttl_s if it.ttl_s else None
    action = "buy" if it.side == "bid" else "sell"
    if status.startswith("paper_"):
        left = float(result.get("resting") or 0.0)
        oid = result.get("order_id")
    elif status == "sent" and result.get("open"):
        left = abs(float(result.get("remainingQuantity") or 0.0))  # a sell comes back as "buy NO": negative (10-01)
        oid = result.get("orderId")
    else:
        return None
    if left <= 0 or oid is None or it.price is None:
        return None
    return Order(str(oid), it.exchange_id, "yes", action, left, it.price, True), exp


async def serve(sn: Sniper, rt: RealtimeClient | None, *, stop: asyncio.Event | None = None, tick_s: float = 0.5) -> None:
    """The process: the realtime pump (books -> on_book) and the ticks on the event loop, account reads on a worker
    thread (they wait on the read share; the pump never does). Runs until `stop` is set or a laptop blackout."""
    stop = stop or asyncio.Event()

    async def ticks() -> None:
        while not stop.is_set():
            now = sn.clock()
            if check_blackout(sn.cfg, now)[0]:
                sn.store.log("WARN", "laptop blackout window: sniper exiting")
                raise BlackoutExit("laptop blackout window: exiting")
            try:
                sn.tick(now)
            except Exception as e:  # keep running; the heartbeat shows the error
                log.exception("sniper tick failed")
                sn.error(f"tick: {type(e).__name__}: {e}")
            await asyncio.sleep(tick_s)

    async def account() -> None:
        markets_at = sn.clock()
        while not stop.is_set():
            now = sn.clock()
            try:
                if sn.cfg.sniper.enabled:
                    if now - markets_at >= sn.cfg.observe.market_refresh_s:
                        markets_at = now
                        await asyncio.to_thread(sn.refresh_markets)
                    if sn.account_due(now):
                        await asyncio.to_thread(sn.refresh_account)
            except Exception as e:
                log.exception("sniper account refresh failed")
                sn.error(f"account: {type(e).__name__}: {e}")
            await asyncio.sleep(tick_s)

    async def until_stopped() -> None:
        await stop.wait()
        if rt is not None:
            rt.stop.set()

    jobs = [ticks(), account(), until_stopped()]
    if rt is not None:
        jobs.append(rt.run())
    await asyncio.gather(*jobs)


def run_sniper(cfg: Config, app: Any, *, live: bool) -> None:
    """Build the sniper for this process (`sigcup sniper`) and run it until Ctrl-C, a blackout or a crash. It joins
    the channels of the markets open at start (as `realtime` does): a market added later needs a restart."""
    client = app.tournament()
    pool: ThreadPoolExecutor | None = None
    executor: PaperExecutor | LiveExecutor
    if live:
        executor = LiveExecutor(cfg, app.store, app.tournament(allow_writes=True))
        pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sniper-send")
    else:
        executor = PaperExecutor(cfg, app.store)
    sn = Sniper(cfg, app.store, client, executor, submit=pool.submit if pool is not None else None)
    rt = None
    if cfg.sniper.enabled:
        markets = [m for m in sn.refresh_markets() if m.status == "open" and m.exchange_id]
        sn.refresh_account()
        sn.refresh_fv()
        sn.feed = BookFeed(sn.on_book, sn.on_resync, gap_wait_s=cfg.sniper.gap_wait_s)
        rt = RealtimeClient(client.realtime_token, client.tournament_id or cfg.tournament.tournament_id,
                            [m.market_id for m in markets], sn.feed, tournament_channel=cfg.sniper.tournament_channel,
                            ex_to_market={str(m.exchange_id): str(m.market_id) for m in markets if m.exchange_id})
        print(f"sniper: subscribing to {len(markets)} market channels; FVs every {cfg.sniper.fv_refresh_s:g} s, "
              f"positions + orders every {cfg.sniper.account_refresh_s:g} s. Ctrl-C to stop.", flush=True)
    else:
        print("sniper: [sniper] enabled = false: idling (heartbeat only)", flush=True)
    try:
        asyncio.run(serve(sn, rt))
    finally:
        if pool is not None:
            pool.shutdown(wait=True)  # a take in flight is recorded before the process goes
        sn.heartbeat()
