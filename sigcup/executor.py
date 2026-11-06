"""Executors turn approved intents into (paper) orders and log every decision.

PaperExecutor (default; LIVE=false)
  * records every intent with FV, book snapshot and sizing reasoning;
  * takes/pairs fill immediately against the observed book (walking levels up to the limit,
    never consuming the same liquidity twice in one loop); leftovers rest until their TTL;
  * quotes rest in a paper book and fill when a later snapshot shows the other side
    crossing them (someone would have hit us first);
  * keeps a ledger (paper_fills) from which positions, cash and P&L are derived.

LiveExecutor (only when trading.live = true)
  * cancels first (cancel-all for an exchange when every order there goes, else per order),
    then places: quotes and takes via POST /orders/batch, pairs via POST /orders/multi-leg;
  * respects a per-loop write budget (priority order: urgent cancels, takes, pairs, cancels,
    quotes) and, on election night, a per-minute order cap;
  * stores order ids against intents so the maker knows what FV each quote was based on.
"""

from __future__ import annotations

import json
import logging
import math
import time
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Any, Callable

from .config import Config
from .db import Store
from .prices import on_grid
from .strategies.base import PRIORITY_IDLE, Intent, MarketState, QuoteMeta
from .timeutil import expiry_iso, iso_utc
from .tournament.client import ApiError, InFlight, StatusUnknown, TournamentClient, WritesDisabled
from .tournament.models import Book, Order

log = logging.getLogger("sigcup.executor")


def record_intent(store: Store, it: Intent, mode: str, loop_id: str = "") -> None:
    store.execute(
        "INSERT OR REPLACE INTO intents(intent_id,ts,loop_id,strategy,market_id,exchange_id,kind,side,price,qty,ttl_s,"
        "group_id,mode,status,fv,fv_detail,book,sizing,reason,result,idempotency_key) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            it.intent_id, it.ts, loop_id, it.strategy, it.market_id, it.exchange_id, it.kind, it.side, it.price,
            it.qty, it.ttl_s, it.group_id, mode, it.status, it.fv, json.dumps(it.fv_detail, default=str),
            json.dumps(it.book, default=str), json.dumps(it.sizing, default=str), it.reason,
            None, f"sigcup-{it.intent_id}",
        ),
    )


def yes_fill_price(limit: float, buy: bool, fill_price: Any) -> float:
    """A placement result's fillPrice in YES terms (fills feed outage, 10-02). The engine may book a sell of YES as a
    buy of NO, with fillPrice in NO terms: of the two readings, the one that honours the limit (a buy at or under it,
    a sell at or over it), within 10 pts of it, closest to it; neither (or no price) -> the limit."""
    try:
        fp = float(fill_price)
    except (TypeError, ValueError):
        return limit
    cands = [x for x in (fp, 1.0 - fp) if 0.0 < x < 1.0 and (x <= limit + 1e-9 if buy else x >= limit - 1e-9)
             and abs(x - limit) <= 0.10 + 1e-9]
    return round(min(cands, key=lambda x: abs(x - limit)), 6) if cands else limit


def record_own_fill(store: Store, fill_id: str, ts: float, exchange_id: str, buy: bool, price: float, qty: float,
                    order_id: str, source: str) -> None:
    """One of our fills, rebuilt from our own orders (own_fills; the edge breaker reads them while the platform's
    fills feed is frozen). The id makes a repeat a no-op."""
    store.execute("INSERT OR IGNORE INTO own_fills(fill_id, ts, exchange_id, side, price, qty, order_id, source) "
                  "VALUES(?,?,?,?,?,?,?,?)", (fill_id, ts, str(exchange_id), "buy" if buy else "sell", float(price),
                                              float(qty), str(order_id), source))


def update_intent(store: Store, intent_id: str, status: str, result: Any = None) -> None:
    store.execute(
        "UPDATE intents SET status=?, result=? WHERE intent_id=?",
        (status, json.dumps(result, default=str) if result is not None else None, intent_id),
    )


def take_value(it: Intent) -> float:
    """Edge x size at the limit price. On election night takes use the per-minute order cap in this
    order, so SIG's large stale quotes go before small student orders with a fatter edge per share."""
    if it.fv is None or it.price is None:
        return 0.0
    return ((it.fv - it.price) if it.side == "bid" else (it.price - it.fv)) * it.qty


# ====================================================================== paper
@dataclass
class PaperPosition:
    qty: float = 0.0  # signed YES
    cost: float = 0.0  # cost basis of the open position (side-relative)

    @property
    def avg_cost(self) -> float | None:
        return self.cost / abs(self.qty) if self.qty else None


def replay_position(fills: list[tuple[float, float]]) -> PaperPosition:
    """fills: (signed yes_qty, yes_price) in order. Returns the open position and its cost basis."""
    p = PaperPosition()
    for q, price in fills:
        x = p.qty
        new = x + q
        unit = price if q > 0 else 1.0 - price  # side-relative cost of the shares bought
        if x == 0 or (x > 0) == (q > 0):
            p.cost += abs(q) * unit
        elif abs(q) <= abs(x):
            p.cost *= abs(new) / abs(x) if x else 0
        else:
            p.cost = abs(new) * unit
        p.qty = new
    return p


class PaperExecutor:
    mode = "paper"

    def __init__(self, cfg: Config, store: Store, *, clock: Callable[[], float] = time.time):
        self.cfg = cfg
        self.store = store
        self.clock = clock
        self.start_cash = cfg.trading.starting_bankroll
        # Liquidity our paper trades already consumed: (exchange, 'ask'|'bid', price) -> qty.
        # Paper trades do not change the real book, so without this the same stale offer
        # would be "bought" every loop. Memory clears when the level disappears.
        self.consumed: dict[tuple[str, str, float], float] = defaultdict(float)
        self.order_times: deque[float] = deque()  # election-night order cap, as the live executor counts it

    def _en_admitted(self, order: list[Intent], now: float) -> set[str] | None:
        """Election night: the intents the live per-minute order cap would let out this loop (takes by
        edge x size first, pair groups whole), so paper results are not better than live could be."""
        if not self.cfg.is_election_night:
            return None
        while self.order_times and now - self.order_times[0] > 60:
            self.order_times.popleft()
        left = max(0, self.cfg.election_night.max_orders_per_min - len(self.order_times))
        admitted: set[str] = set()
        groups: dict[str, list[Intent]] = defaultdict(list)
        for it in order:
            if it.kind == "pair" and it.group_id:
                groups[it.group_id].append(it)
        seen: set[str] = set()
        for it in order:
            if it.kind not in ("take", "pair", "quote"):
                continue
            legs = groups.get(it.group_id or "", [it]) if it.kind == "pair" else [it]
            if it.kind == "pair" and it.group_id:
                if it.group_id in seen:
                    continue
                seen.add(it.group_id)
            if left >= len(legs):
                left -= len(legs)
                admitted.update(x.intent_id for x in legs)
                self.order_times.extend([now] * len(legs))
        return admitted

    # ----------------------------------------------------------------- virtual book
    def adjust_book(self, book: Book | None) -> Book | None:
        """The observed book minus liquidity our paper trades already took."""
        if book is None:
            return None
        live_keys = {(book.exchange_id, "ask", round(lv.price, 3)) for lv in book.asks} | \
                    {(book.exchange_id, "bid", round(lv.price, 3)) for lv in book.bids}
        for k in [k for k in self.consumed if k[0] == book.exchange_id and k not in live_keys]:
            del self.consumed[k]

        def strip(levels: list, side: str) -> list:
            out = []
            for lv in levels:
                q = lv.quantity - self.consumed.get((book.exchange_id, side, round(lv.price, 3)), 0.0)
                if q > 1e-9 or lv.quantity == 0:  # keep size-unknown (top-only) levels as they are
                    out.append(type(lv)(lv.price, q if lv.quantity else 0.0))
            return out

        return Book(book.exchange_id, book.market_id, strip(book.bids, "bid"), strip(book.asks, "ask"),
                    book.as_of_seq, book.as_of_at, book.ts, book.source + "+paper")

    # ----------------------------------------------------------------- ledger views
    def positions(self) -> dict[str, PaperPosition]:
        rows = self.store.query("SELECT exchange_id, yes_qty, price FROM paper_fills ORDER BY id")
        by: dict[str, list[tuple[float, float]]] = defaultdict(list)
        for r in rows:
            by[r["exchange_id"]].append((r["yes_qty"], r["price"]))
        return {ex: replay_position(f) for ex, f in by.items()}

    def conv_cash(self) -> float:
        row = self.store.one("SELECT COALESCE(SUM(cash_delta),0) AS c FROM paper_fills")
        return self.start_cash + (row["c"] if row else 0.0)

    def platform_cash(self) -> float:
        """Cash as the platform would show it (NO shares tie up 1 - p each)."""
        return self.conv_cash() - sum(max(-p.qty, 0.0) for p in self.positions().values())

    def bankroll(self, mark: dict[str, float]) -> float:
        """Conventional cash + sum(x * fv). mark: exchange_id -> YES mark price."""
        total = self.conv_cash()
        for ex, p in self.positions().items():
            if p.qty:
                total += p.qty * mark.get(ex, 0.5)
        return total

    def open_orders(self) -> list[Order]:
        now = self.clock()
        self.store.execute("UPDATE paper_orders SET status='expired' WHERE status='open' AND expires_at IS NOT NULL AND expires_at<=?", (now,))
        out = []
        for r in self.store.query("SELECT * FROM paper_orders WHERE status='open' AND remaining>0"):
            bid = r["side"] == "bid"
            out.append(Order(r["order_id"], r["exchange_id"], "yes", "buy" if bid else "sell", r["remaining"],
                             r["price"], True, iso_utc(r["ts"]), iso_utc(r["expires_at"]) if r["expires_at"] else None))
        return out

    def quote_meta(self) -> dict[str, QuoteMeta]:
        rows = self.store.query(
            "SELECT p.order_id, p.side, p.price, p.remaining, p.strategy, i.fv FROM paper_orders p "
            "LEFT JOIN intents i ON i.intent_id = p.intent_id WHERE p.status='open'"
        )
        return {r["order_id"]: QuoteMeta(r["order_id"], r["side"], r["price"], r["remaining"], r["fv"], r["strategy"] or "")
                for r in rows}

    # ----------------------------------------------------------------- fills
    def _fill(self, order_id: str, it_id: str | None, market_id: str, ex: str, side: str, qty: float, price: float,
              reason: str, strategy: str) -> None:
        yes_qty = qty if side == "bid" else -qty
        self.store.execute(
            "INSERT INTO paper_fills(ts,order_id,intent_id,market_id,exchange_id,yes_qty,price,cash_delta,reason,strategy)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (self.clock(), order_id, it_id, market_id, ex, yes_qty, price, -yes_qty * price, reason, strategy),
        )

    def match_resting(self, books: dict[str, Book]) -> int:
        """Fill open paper orders that the latest books cross. Returns number of fills."""
        n = 0
        self.open_orders()  # expire first
        for r in self.store.query("SELECT * FROM paper_orders WHERE status='open' AND remaining>0 ORDER BY ts"):
            b = self.adjust_book(books.get(r["exchange_id"]))
            if b is None:
                continue
            levels = [lv for lv in (b.asks if r["side"] == "bid" else b.bids)
                      if (lv.price <= r["price"] + 1e-9 if r["side"] == "bid" else lv.price >= r["price"] - 1e-9)]
            want = r["remaining"]
            q = 0.0
            lvl_side = "ask" if r["side"] == "bid" else "bid"
            for lv in levels:
                take = min(lv.quantity, want - q)
                if take <= 0:
                    break
                self.consumed[(r["exchange_id"], lvl_side, round(lv.price, 3))] += take
                q += take
            q = math.floor(q)
            if q <= 0:
                continue
            self._fill(r["order_id"], r["intent_id"], r["market_id"], r["exchange_id"], r["side"], q, r["price"],
                       "resting order crossed by book", r["strategy"] or "")
            rem = r["remaining"] - q
            self.store.execute("UPDATE paper_orders SET remaining=?, status=? WHERE order_id=?",
                               (rem, "open" if rem > 0 else "filled", r["order_id"]))
            n += 1
        return n

    def cancel_everything(self) -> bool:
        n = self.store.execute("UPDATE paper_orders SET status='cancelled' WHERE status='open'").rowcount
        self.store.log("WARN", "paper: all resting orders cancelled", cancelled=n)
        return True

    def match_trades(self, exchange_id: str, trades: list[dict]) -> int:
        """Fill paper quotes that printed trades would have hit first.

        Direction-agnostic: a trade strictly above our resting ask means someone paid more than
        our offer for YES (our better offer would have filled first); strictly below our bid,
        likewise. Only trades after the order was placed count; each trade is used once and
        its size is shared out in time priority among our orders.
        """
        from .timeutil import parse_iso

        if not hasattr(self, "_seen_trades"):
            self._seen_trades: set[str] = set()
        rows = self.store.query(
            "SELECT * FROM paper_orders WHERE status='open' AND remaining>0 AND exchange_id=? ORDER BY ts", (exchange_id,))
        if not rows:
            return 0
        rem = {r["order_id"]: r["remaining"] for r in rows}
        n = 0
        for t in sorted(trades, key=lambda x: x.get("createdAt") or ""):
            tid = f"{exchange_id}:{t.get('id')}"
            price, size = t.get("price"), float(t.get("size") or 0)
            if tid in self._seen_trades or price is None or size <= 0:
                continue
            self._seen_trades.add(tid)
            when = parse_iso(t.get("createdAt"))
            tts = when.timestamp() if when else 0.0
            for r in rows:
                if size <= 0:
                    break
                if rem[r["order_id"]] <= 0 or r["ts"] >= tts:
                    continue
                hit = (r["side"] == "ask" and price > r["price"] + 1e-9) or (r["side"] == "bid" and price < r["price"] - 1e-9)
                if not hit:
                    continue
                q = math.floor(min(rem[r["order_id"]], size))
                if q <= 0:
                    continue
                self._fill(r["order_id"], r["intent_id"], r["market_id"], exchange_id, r["side"], q, r["price"],
                           f"trade printed at {price:.3f} through our {r['side']}", r["strategy"] or "")
                rem[r["order_id"]] -= q
                size -= q
                n += 1
        for oid, left in rem.items():
            self.store.execute("UPDATE paper_orders SET remaining=?, status=? WHERE order_id=?",
                               (left, "open" if left > 0 else "filled", oid))
        return n

    # ----------------------------------------------------------------- execute
    def execute(self, intents: list[Intent], states: dict[str, MarketState], loop_id: str = "") -> list[Intent]:
        # ms.book is already the virtual book (engine applied adjust_book); track what this loop
        # takes on top of it, and remember it for future loops in self.consumed.
        loop_used: dict[tuple[str, str, float], float] = defaultdict(float)
        now = self.clock()
        en = self.cfg.is_election_night
        order = sorted(intents, key=lambda i: (i.priority, -take_value(i) if en and i.kind == "take" else 0.0))
        admitted = self._en_admitted(order, now)
        for it in order:
            it.ts = now  # the executor's clock (sim time in tests) so time windows line up
            if admitted is not None and it.kind in ("take", "pair", "quote") and it.intent_id not in admitted:
                it.status = "deferred"
                record_intent(self.store, it, self.mode, loop_id)
                update_intent(self.store, it.intent_id, "deferred", {"why": "election-night order cap"})
                continue
            record_intent(self.store, it, self.mode, loop_id)
            if it.cancel_order_ids:
                self.store.execute(
                    f"UPDATE paper_orders SET status='cancelled' WHERE status='open' AND order_id IN "
                    f"({','.join('?' * len(it.cancel_order_ids))})",
                    it.cancel_order_ids,
                )
            if it.kind == "cancel":
                update_intent(self.store, it.intent_id, "paper_done", {"cancelled": it.cancel_order_ids})
                continue
            ms = states.get(it.market_id)
            book = ms.book if ms else None
            filled = 0.0
            fills: list[tuple[float, float]] = []
            if it.kind in ("take", "pair") and book is not None and it.price is not None:
                levels = book.asks if it.side == "bid" else book.bids
                lvl_side = "ask" if it.side == "bid" else "bid"
                for lv in levels:
                    if it.side == "bid" and lv.price > it.price + 1e-9:
                        break
                    if it.side == "ask" and lv.price < it.price - 1e-9:
                        break
                    key = (it.exchange_id, lvl_side, round(lv.price, 3))
                    avail = lv.quantity - loop_used[key]
                    q = math.floor(min(avail, it.qty - filled))
                    if q <= 0:
                        continue
                    loop_used[key] += q
                    self.consumed[key] += q
                    filled += q
                    fills.append((q, lv.price))
                    if filled >= it.qty:
                        break
            oid = "P" + uuid.uuid4().hex[:10]
            for q, px in fills:
                self._fill(oid, it.intent_id, it.market_id, it.exchange_id, it.side, q, px, f"{it.kind} vs book", it.strategy)
            remaining = int(it.qty - filled)
            if remaining > 0 and it.price is not None:
                exp = now + it.ttl_s if it.ttl_s else None
                self.store.execute(
                    "INSERT INTO paper_orders(order_id,intent_id,ts,market_id,exchange_id,side,price,qty,remaining,expires_at,status,strategy)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,'open',?)",
                    (oid, it.intent_id, now, it.market_id, it.exchange_id, it.side, it.price, it.qty, remaining, exp, it.strategy),
                )
            it.status = "paper_filled" if filled >= it.qty else ("paper_partial" if filled else "paper_resting")
            update_intent(self.store, it.intent_id, it.status,
                          {"order_id": oid, "filled": filled, "fills": fills, "resting": remaining})
        return intents


# ====================================================================== live
class LiveExecutor:
    mode = "live"
    # How long a placement may wait for a write token before it is deferred instead. The realtime sniper sets ~1 s:
    # a take that waited longer would go out against a book that has moved on.
    write_wait_s: float | None = 120.0

    def __init__(self, cfg: Config, store: Store, client: TournamentClient, *, clock: Callable[[], float] = time.time):
        if not cfg.trading.live:
            raise WritesDisabled("LiveExecutor requires trading.live = true")
        if not client.allow_writes:
            raise WritesDisabled("LiveExecutor needs a write-enabled client")
        self.cfg = cfg
        self.store = store
        self.client = client
        self.clock = clock
        self.order_times: deque[float] = deque()
        self.placed_ex: set[str] = set()
        self.touched: set[str] = set()
        self.sent_any = False
        self.sent_fills = False
        self.maybe_filled = False  # a cancel found an order already closed (see _cancel)
        # Since the engine's last successful GET /orders: orders we placed (id -> resting qty at
        # placement) and whether any placement had an unknown outcome. Fills on these are invisible
        # to an "order vanished" check that only knows the previous read (review round 3, #1).
        self.placed_since_read: dict[str, float] = {}
        self.unknown_since_read = False
        # set by the engine: exchanges with fills since the last check (None = can't tell -> assume all)
        self.fills_since: Callable[[], set[str] | None] | None = None
        # set by the engine (10-07 A33, risk.exit_fill_net): the quotes about to be placed -> the same with each market's
        # closes re-sized from the position net of the fills booked since it was read (Engine.exit_fill_net)
        self.fill_net: Callable[[list[Intent], dict[str, MarketState]], list[Intent]] | None = None
        # set by the engine each loop (10-07 A35, trading.light_reads_on): the API is slow - the batch reconcile runs once,
        # after the loop's last batch, over all its batches (a mismatch sends the writer to single orders from the next loop
        # either way: the loop's batch size is fixed at its start)
        self.light_reads = False
        self._recon_pending: list | None = None
        # exchange -> consecutive transient cancel failures: those go to the back of the queue so one
        # failing market never starves the other markets' cancels (review round 7, #1)
        self.cancel_failures: dict[str, int] = {}
        # (exchange, side) -> (since, intent_id): a quote placement there had an UNKNOWN outcome. No new
        # quote on that side until it is adopted, or until a GET /orders issued at least the grace period
        # after it found no such order (lost response + projection lag would otherwise stack a duplicate
        # before adoption can see it; review round 6, #3). Wall-clock expiry is NOT enough: a slow loop
        # can decide on a read taken before the orphan was visible (soak, seed 54).
        self.unknown_sides: dict[tuple[str, str], tuple[float, str]] = {}
        self.last_orders_read = 0.0  # when the engine ISSUED its last successful GET /orders
        self.write_trouble = False  # a write failed transiently this loop: defer the rest
        # Orders the API confirmed open, for trading.fresh_order_grace_s: GET /orders is served from a
        # reporting projection (OpenAPI coverage.projectedThroughSequence) that may not show them yet.
        # oid -> (synthesized Order, placed_at, expires_at)
        self.fresh: dict[str, tuple[Order, float, float | None]] = {}

    def writes_per_loop(self) -> int:
        per_min = self.cfg.tournament.ratelimit.writes_per_min.get("engine", 20)
        interval = (self.cfg.election_night.loop_interval_s if self.cfg.is_election_night
                    else self.cfg.trading.loop_interval_s)
        return max(2, int(per_min * interval / 60.0 * 2))

    def _order_cap_left(self) -> int:
        if not self.cfg.is_election_night:
            return 10**9
        now = self.clock()
        while self.order_times and now - self.order_times[0] > 60:
            self.order_times.popleft()
        return max(0, self.cfg.election_night.max_orders_per_min - len(self.order_times))

    def _remember_orders(self, it: Intent, result: dict) -> None:
        traded = float(result.get("quantityTraded") or 0)
        oid = result.get("orderId")
        if traded > 0:
            self.sent_fills = True  # it traded on arrival (a quote that crossed a moved book): re-read positions
            if it.price is not None:  # fills feed outage (10-02): the trade, from the result (average price)
                try:
                    tc = float(result.get("totalCost") or 0.0)
                    avg = tc / traded if tc > 0 else result.get("fillPrice")
                    record_own_fill(self.store, f"rc:{oid if oid is not None else it.intent_id}:arrival", self.clock(),
                                    it.exchange_id, it.side == "bid",
                                    yes_fill_price(float(it.price), it.side == "bid", avg), traded,
                                    str(oid if oid is not None else ""), "arrival")
                except Exception as e:  # noqa: BLE001 - the record never breaks a placement
                    log.warning("own fill record failed: %s", e)
        if oid is None:
            return
        # A sell stored as "buy NO" comes back with a NEGATIVE remainingQuantity (10-01 live): use its size.
        rem = abs(float(result.get("remainingQuantity", it.qty) or 0))
        if result.get("open"):
            self.placed_since_read[str(oid)] = rem
            now = self.clock()
            self.fresh[str(oid)] = (
                Order(str(oid), it.exchange_id, "yes", "buy" if it.side == "bid" else "sell", rem, it.price, True,
                      iso_utc(now), None),
                now, now + it.ttl_s if it.ttl_s else None)
        self.store.execute(
            "INSERT OR REPLACE INTO t_orders(order_id,exchange_id,side,action,price,quantity,open,created_at,expiration,intent_id,raw,updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (str(oid), it.exchange_id, "yes", "buy" if it.side == "bid" else "sell", it.price,
             rem, 1 if result.get("open") else 0, iso_utc(self.clock()),
             None, it.intent_id, json.dumps(result, default=str), self.clock()),
        )

    # Cancel errors that will never succeed on retry (order not ours/not found/invalid). Transient
    # errors (5xx, network, 429) are NEVER treated as success: the cancel is simply retried.
    TERMINAL_CANCEL = (400, 403, 404, 422)

    def _live_ids(self, it: Intent) -> list[str]:
        gone = self.__dict__.setdefault("_cancel_gone", set())
        return [oid for oid in it.cancel_order_ids if oid not in gone]

    def _uses_shortcut(self, it: Intent, ids: list[str], states: dict[str, MarketState]) -> bool:
        """One cancel-all for the exchange saves writes, but only when every order we know of there is
        being cancelled, all are maker quotes, and nothing was placed there earlier in this loop."""
        ms = states.get(it.market_id)
        all_ids = {o.order_id for o in (ms.open_orders if ms else [])}
        if (it.sizing or {}).get("cancel_market"):
            # 10-06 14:2x (195): every order of ours in this market is a floor bid or a monster level - one cancel-all, only
            # while every order we know of there is targeted, none was placed there this loop, no placement there has an
            # unknown outcome and no manual order is fresh (one we may not see yet)
            return (bool(all_ids) and set(ids) >= all_ids and it.exchange_id not in self.placed_ex
                    and not any(ex_ == it.exchange_id for ex_, _sd in self._blocked_sides())
                    and not self._recent_manual_orders())
        maker_ids = {oid for oid, m in (ms.quote_meta.items() if ms else []) if m.strategy == "maker"}
        return bool(all_ids) and set(ids) >= all_ids and all_ids <= maker_ids and it.exchange_id not in self.placed_ex

    def _recent_manual_orders(self) -> bool:
        """A manual (TUI) order placed in the last few minutes may rest without being in our last
        GET /orders yet: the tournament-wide cancel shortcut must not take it down."""
        horizon = self.clock() - (self.cfg.trading.orders_refresh_s + self.cfg.trading.fresh_order_grace_s + 60)
        row = self.store.one("SELECT COUNT(*) c FROM t_orders WHERE open=1 AND raw LIKE '%\"manual\": true%' "
                             "AND updated_at > ?", (horizon,))
        return bool(row and row["c"])

    def _sent_cancel(self, it: Intent) -> None:
        """A cancel request went out (whatever its outcome): our own orders changed that book, so its
        cached snapshot must be re-read before we price against it (review round 7, #3)."""
        self.touched.add(it.exchange_id)
        self.sent_any = True

    def _block_side(self, it: Intent) -> None:
        if it.kind == "quote" and it.side:
            self.unknown_sides[(it.exchange_id, it.side)] = (self.clock(), it.intent_id)

    def _blocked_sides(self) -> set[tuple[str, str]]:
        """Sides still waiting for an unknown-outcome quote to be adopted, or for an order read late
        enough to have shown it (issued >= grace after the placement) to come back without it."""
        grace = self.cfg.trading.fresh_order_grace_s
        out: set[tuple[str, str]] = set()
        for key, (since, iid) in list(self.unknown_sides.items()):
            row = self.store.one("SELECT status FROM intents WHERE intent_id=?", (iid,))
            if (row is not None and row["status"] != "unknown") or self.last_orders_read - since >= grace:
                del self.unknown_sides[key]
            else:
                out.add(key)
        return out

    def cancel_cost(self, it: Intent, states: dict[str, MarketState]) -> int:
        ids = self._live_ids(it)
        if not ids:
            return 0
        return 1 if self._uses_shortcut(it, ids, states) else len(ids)

    def _cancel(self, it: Intent, states: dict[str, MarketState], budget: list[int]) -> bool:
        """True when every targeted order is confirmed gone (cancelled, already closed, or terminally
        un-cancellable). False = not done (budget or transient error): the caller must not replace it."""
        gone = self.__dict__.setdefault("_cancel_gone", set())
        ids = self._live_ids(it)
        if not ids:
            return True
        ms = states.get(it.market_id)
        if self._uses_shortcut(it, ids, states):
            if budget[0] < 1:
                return False
            budget[0] -= 1
            self._sent_cancel(it)
            try:
                n = self.client.cancel_all(exchange_id=it.exchange_id, attempts=2, retries=1)  # retried next loop
            except ApiError as e:
                log.warning("cancel-all %s failed: %s", it.exchange_id, e)
                update_intent(self.store, it.intent_id, "cancel_failed", {"error": str(e)})
                if e.status == 0 or e.status >= 429:
                    self.write_trouble = True
                    self.cancel_failures[it.exchange_id] = self.cancel_failures.get(it.exchange_id, 0) + 1
                return False
            self.cancel_failures.pop(it.exchange_id, None)
            update_intent(self.store, it.intent_id, "cancelled", {"cancel_all": it.exchange_id, "n": n})
            self.store.execute("UPDATE t_orders SET open=0, updated_at=? WHERE exchange_id=? AND open=1",
                               (self.clock(), it.exchange_id))  # ours: tools/flags.py tells them from platform closures
            for oid in [k for k, v in self.fresh.items() if v[0].exchange_id == it.exchange_id]:
                del self.fresh[oid]
            known = len(ms.open_orders) if ms else 0
            if ms:
                ms.open_orders = []
            if n < known:  # fewer cancelled than we knew of: some filled meanwhile (see the per-order path)
                self.maybe_filled = True
                return False
            return True
        if (it.sizing or {}).get("cancel_market"):
            return False  # (195: one write or none - the market's cancel-all waits for a loop where it is safe)
        done: list[str] = []
        closed: list[str] = []
        ok = True
        for oid in ids:
            if budget[0] < 1:
                ok = False
                break
            budget[0] -= 1
            self._sent_cancel(it)
            try:
                r = self.client.cancel_order(oid)
                done.append(oid)
                if isinstance(r, dict) and r.get("alreadyClosed"):  # 409: filled or expired meanwhile
                    closed.append(oid)
            except ApiError as e:
                if e.status in self.TERMINAL_CANCEL:
                    gone.add(oid)  # not ours / not found: it cannot rest under our name any more
                    done.append(oid)
                    log.warning("cancel %s terminal %s: treating as gone", oid, e.code)
                else:
                    ok = False
                    self.write_trouble = True  # the rest of this loop's writes would most likely fail too
                    self.cancel_failures[it.exchange_id] = self.cancel_failures.get(it.exchange_id, 0) + 1
                    log.warning("cancel %s failed (will retry): %s", oid, e)
                    update_intent(self.store, it.intent_id, "cancel_failed", {"error": str(e), "order": oid})
                    break
        if ok:
            self.cancel_failures.pop(it.exchange_id, None)
        if done:
            self.store.executemany("UPDATE t_orders SET open=0, updated_at=? WHERE order_id=?",
                                   [(self.clock(), oid) for oid in done])  # ours (see tools/flags.py)
        for oid in done:
            self.fresh.pop(oid, None)
        if ms:
            ms.open_orders = [o for o in ms.open_orders if o.order_id not in done]
        if closed:
            # The order was gone before we cancelled it: it may have FILLED since our last GET /orders,
            # so our position is stale. Never replace it in this loop (the replacement would be sized
            # against the stale position); the engine re-reads orders and positions first.
            gone.update(closed)
            self.__dict__.setdefault("_closed_seen", set()).update(closed)  # (not our cancel: Engine._own_maker_fills)
            self.maybe_filled = True
            ok = False
        return ok

    def cancel_everything(self) -> bool:
        """One tournament-wide cancel-all (one write). True only when the API confirmed it. Few retries:
        every caller tries again on its next loop. 10-11 21:1x (kit 208, risk.cancel_all_5xx_retries): a platform 5xx is
        tried again that many times, risk.cancel_all_retry_s apart, each try logged; `cancel_all_5xx` says afterwards
        whether every try was refused with a 5xx (the engine's halt reads it)."""
        rk = self.cfg.risk
        n_retry = max(0, int(getattr(rk, "cancel_all_5xx_retries", 0) or 0))
        wait = max(0.0, float(getattr(rk, "cancel_all_retry_s", 10.0) or 0.0))
        tries = 1 + n_retry
        self.cancel_all_5xx = False
        for k in range(1, tries + 1):
            try:
                n = self.client.cancel_all(attempts=2, retries=1)
                self.store.log("WARN", "cancel-all (tournament-wide) confirmed", cancelled=n, **({"try": k} if k > 1 else {}))
                self.store.execute("UPDATE t_orders SET open=0, updated_at=? WHERE open=1", (self.clock(),))
                self.fresh.clear()
                return True
            except Exception as e:
                st = getattr(e, "status", None)
                five = isinstance(st, int) and 500 <= st <= 599
                last = k >= tries or not five
                log.error("tournament-wide cancel-all failed: %s", e)
                if tries == 1:
                    self.store.log("ERROR", "tournament-wide cancel-all failed", error=str(e))
                else:
                    self.store.log("ERROR", f"tournament-wide cancel-all failed (208: try {k} of {tries}"
                                            + (f"; again in {wait:g} s)" if not last else ")"), error=str(e), status=st)
                if last:
                    self.cancel_all_5xx = five and tries > 1
                    return False
                getattr(self, "sleep_fn", time.sleep)(wait)
        return False

    def execute(self, intents: list[Intent], states: dict[str, MarketState], loop_id: str = "") -> list[Intent]:
        """The loop's writes (Engine.step), then - in the lighter read loop (10-07 A35) - the one batch reconcile."""
        self._recon_pending = [] if self.light_reads else None
        try:
            return self._execute_loop(intents, states, loop_id)
        finally:
            pend, self._recon_pending = self._recon_pending, None
            if pend:
                try:
                    self._reconcile([it for c, _a, _f in pend for it in c], [x for _c, a, _f in pend for x in a],
                                    failed=any(f for _c, _a, f in pend))
                except Exception as e:  # noqa: BLE001 - no verdict this loop
                    log.warning("batch reconcile (A35, once a loop): %s", e)

    def _execute_loop(self, intents: list[Intent], states: dict[str, MarketState], loop_id: str = "") -> list[Intent]:
        """Spend the loop's write budget strictly by priority (DECISIONS #43, #67):

        1  urgent cancels (adverse/stale quotes, pause): their replacements wait for step 5
        2  takes                -> one batch write (<= 50 orders)
        3  pair groups          -> one atomic multi-leg write each
        4  routine cancels
        5  quotes: urgent replacements first, then the rest. A quote that replaces a resting one
           is only touched when the budget covers its cancel AND a placement write. Exception, for
           safety: if that market had a fill since the last check (or a cancel finds the order
           already closed), the replacement waits one loop for fresh positions (DECISIONS #100).
        A transient write failure defers the loop's remaining placements and routine cancels;
        urgent cancels are always attempted, failing exchanges last.
        A per-exchange cancel-all is never used on an exchange we placed on earlier this loop.
        Expiries are stamped after the rate-limit wait for that very write.
        `touched` / `sent_any` / `sent_fills` tell the engine what to refresh next loop.
        """
        budget = [self.writes_per_loop()]
        ordered = sorted(intents, key=lambda i: i.priority)
        bad = [i for i in ordered if i.kind in ("quote", "take")
               and (i.price is None or not on_grid(round(i.price, 3)))]
        if bad:
            # price 1 (buy) / 0 (sell) is a MARKET order on this platform; off-tick prices are rejected
            ordered = [i for i in ordered if i not in bad]
            for it in bad:
                it.ts, it.status = self.clock(), "rejected"
                record_intent(self.store, it, self.mode, loop_id)
                update_intent(self.store, it.intent_id, "rejected", {"why": f"price {it.price!r} off the 0.005 grid"})
        self.touched: set[str] = set()
        self.placed_ex: set[str] = set()
        self.sent_any = False
        self.sent_fills = False
        self.maybe_filled = False  # a cancel found an order already closed (see _cancel)
        self.write_trouble = False
        now = self.clock()
        for it in ordered:
            it.ts = now  # same clock as adopt_orphans' window (sim time in tests)
            record_intent(self.store, it, self.mode, loop_id)

        def defer_all(items: list[Intent], why: str) -> None:
            for it in items:
                it.status = "deferred"
                update_intent(self.store, it.intent_id, "deferred", {"why": why})

        def cancel_one(it: Intent) -> bool:
            if it.cancel_order_ids:
                if self.write_trouble and it.priority > 0 and self._live_ids(it):
                    # urgent (protective) cancels are always attempted: the per-endpoint breaker keeps
                    # repeats cheap, and one failing market must not leave others' adverse quotes up
                    defer_all([it], "writes failing this loop (retried next loop)")
                    return False
                if not self._cancel(it, states, budget):
                    defer_all([it], "cancel not done (write budget or transient error)")
                    return False
                self.touched.add(it.exchange_id)
                self.sent_any = True
            if it.kind == "cancel" and it.status != "cancelled":
                it.status = "done"
                update_intent(self.store, it.intent_id, "done")
            return True

        def place(kind: str, items: list[Intent]) -> None:
            if not items:
                return
            if getattr(self, "stopping", False):
                # SIGTERM (a deploy restart): start nothing new. A process killed mid-request leaves an order
                # the platform accepted and we never recorded (10-01 15:51/15:56: two orphan wall orders).
                defer_all(items, "engine stopping")
                return
            if budget[0] < 1:
                defer_all(items, "write budget")
                return
            if self.write_trouble:
                defer_all(items, "writes failing this loop (retried next loop)")
                return
            cap_left = self._order_cap_left()
            need = len(items) if kind == "multi" else 1
            if cap_left < need:
                defer_all(items, "election-night order cap")
                return
            if kind == "batch" and len(items) > cap_left:
                defer_all(items[cap_left:], "election-night order cap")
                items = items[:cap_left]
            budget[0] -= 1
            self.sent_any = True
            self.touched.update(x.exchange_id for x in items)
            self.placed_ex.update(x.exchange_id for x in items)
            if any(x.kind in ("take", "pair") for x in items):
                self.sent_fills = True
            if kind == "multi":
                self._send_multi(items)
            else:
                self._send_batch(items)

        nb = self._batch_size()  # the API takes <= 50 per batch (add-on 4 item 4: packed, reconciled)

        def batches(items: list[Intent]) -> list[list[Intent]]:
            # 10-01: the engine processed a batch one order at a time (~6 s each), so a long batch outlives
            # the client timeout; smaller batches keep every write short.
            return [items[i : i + nb] for i in range(0, len(items), nb)]

        def failing_last(items: list[Intent]) -> list[Intent]:
            return sorted(items, key=lambda i: self.cancel_failures.get(i.exchange_id, 0))  # stable

        urgent = failing_last([i for i in ordered if i.priority <= 0])
        takes = [i for i in ordered if i.priority > 0 and i.kind == "take"]
        if self.cfg.is_election_night:
            takes.sort(key=lambda i: -take_value(i))  # the order cap goes to the biggest prizes first
        else:
            takes.sort(key=lambda i: (i.priority, -(i.qty or 0) * (i.price or 0)))  # the biggest first (10-01 evening A1)
        pairs_ = [i for i in ordered if i.priority > 0 and i.kind == "pair"]
        cancels = failing_last([i for i in ordered if i.priority > 0 and i.kind == "cancel" and i.priority < PRIORITY_IDLE])
        idle = [i for i in ordered if i.kind == "cancel" and i.priority >= PRIORITY_IDLE]  # (10-06 12:2x, 195: step 6)
        quotes = [i for i in ordered if i.priority > 0 and i.kind == "quote"]
        # evening restatement B7: walls (and their cycle closes) have the order slots right after the takes, and
        # nothing else is placed or cancelled while a take or a wall is still queued
        def is_wall(i: Intent) -> bool:
            return i.strategy.startswith("catcher:wall") or (i.strategy == "unwind" and (i.reason or "").startswith("cycle"))

        wall_quotes = [i for i in quotes if is_wall(i)]
        quotes = [i for i in quotes if not is_wall(i)]

        # 1: urgent cancels (urgent replacement quotes are placed in step 5). When they target EVERY
        # order we know of (e.g. the Kalshi feed went stale everywhere) and would take more than this
        # loop's budget one by one, a single tournament-wide cancel-all does exactly the same job.
        urgent_ids = {oid for it in urgent for oid in self._live_ids(it)}
        all_ids = {o.order_id for ms in states.values() for o in ms.open_orders}
        meta = {oid: m for ms in states.values() for oid, m in ms.quote_meta.items()}
        ex_of = {o.order_id: o.exchange_id for ms in states.values() for o in ms.open_orders}
        unknown_ex = {r["exchange_id"] for r in self.store.query(
            "SELECT DISTINCT exchange_id FROM intents WHERE status='unknown' AND mode='live' AND ts > ?",
            (self.clock() - 900,))} if urgent else set()

        def collateral_ok(oid: str) -> bool:
            """An untargeted order a cancel-all may take down too: our orphan (no record, on an exchange
            where one of our placements has an unknown outcome) or a short-lived take/sweep/pair
            remainder. Never a healthy maker quote, a manual TUI order, or an order with no record and
            no unknown placement behind it (e.g. one you placed on the website)."""
            m = meta.get(oid)
            if m is None:
                return ex_of.get(oid) in unknown_ex
            return m.strategy in ("taker", "sniper", "election_night", "pairs")  # sniper: the realtime taker's IOC

        if (urgent_ids and all(collateral_ok(oid) for oid in all_ids - urgent_ids) and budget[0] >= 1
                and sum(self.cancel_cost(it, states) for it in urgent) > budget[0]
                and not self._recent_manual_orders()):
            budget[0] -= 1
            if not self.cancel_everything():
                self.write_trouble = True
            else:
                gone = self.__dict__.setdefault("_cancel_gone", set())
                gone.update(urgent_ids)  # confirmed: their intents need no per-order cancel
                for ms in states.values():
                    ms.open_orders = []
                self.touched.update(it.exchange_id for it in urgent)
                self.sent_any = True
        urgent_quotes = [it for it in urgent if cancel_one(it) and it.kind == "quote"]
        # A quote placement with an unknown outcome on a market whose FV is now stale or gone: the order
        # may rest unseen (projection lag) where we must not quote, so cancel that exchange blind, one
        # write each (soak seed 74: such orphans rested 3+ loops on a stale FV until adopted).
        blind = sorted({ex for (ex, _side) in self._blocked_sides()})
        for ex_id in blind:
            ms = next((m for m in states.values() if m.exchange_id == ex_id), None)
            if ms is None or (ms.fv.has_fv and not ms.fv.stale and ms.status == "open"):
                continue
            if budget[0] < 1:
                break
            budget[0] -= 1
            self.touched.add(ex_id)
            self.sent_any = True
            try:
                n = self.client.cancel_all(exchange_id=ex_id, attempts=2, retries=1)
                self.store.log("WARN", "blind cancel-all on an exchange with an unknown placement and stale FV",
                               exchange=ex_id, cancelled=n)
            except ApiError as e:
                log.warning("blind cancel-all %s failed: %s", ex_id, e)
        # 2: takes
        for chunk in batches([it for it in takes if cancel_one(it)]):
            place("batch", chunk)
        # 2b (B7): the walls and their cycle closes
        if wall_quotes:
            self._place_quotes([], wall_quotes, states, budget, cancel_one, defer_all, place, nb, batches)
        if any(i.status == "deferred" for i in takes + wall_quotes):
            defer_all(pairs_ + cancels + quotes + idle, "a take or a wall is queued: they have the order slots first (B7)")
            return ordered
        # 3: pairs (whole groups)
        groups: dict[str, list[Intent]] = defaultdict(list)
        for it in pairs_:
            if cancel_one(it):
                groups[it.group_id or it.intent_id].append(it)
        for legs in groups.values():
            place("multi", legs)
        # 4: routine cancels
        for it in cancels:
            cancel_one(it)
        # 5: quotes (none on a side whose last placement had an unknown outcome, until it resolves)
        self._place_quotes(urgent_quotes, quotes, states, budget, cancel_one, defer_all, place, nb, batches)
        # 6 (10-06 12:2x orders, deploy 195): idle cancels - from what the loop's other writes left of the budget
        for it in idle:
            cancel_one(it)
        return ordered

    def _place_quotes(self, urgent_quotes, quotes, states, budget, cancel_one, defer_all, place, nb, batches) -> None:
        """Step 5 of execute (and B7's 2b): place quotes, replacing resting ones only when the budget covers the
        cancel and a placement; none on a side whose last placement had an unknown outcome."""
        blocked = self._blocked_sides()
        to_place = []
        for it in urgent_quotes:
            if (it.exchange_id, it.side) in blocked:
                defer_all([it], "an earlier placement on this side has an unknown outcome")
            else:
                to_place.append(it)
        for it in quotes:
            if (it.exchange_id, it.side) in blocked:
                defer_all([it], "an earlier placement on this side has an unknown outcome")
                continue
            cost = self.cancel_cost(it, states)
            # after this cancel, the writes for EVERY placement batch (this quote included) must remain. 212 (10-12 20:2x
            # item 1): counted as the batches are sent - by role (the exits' batches, then the entries'), so a re-set's
            # entries never wait behind their own cancels
            if self.cfg.trading.batch_by_role:
                reserve = len(role_batches(to_place + [it], self.cfg.trading.batch_role_max))
            else:
                reserve = (len(to_place) + 1 + nb - 1) // nb
            if budget[0] < cost + reserve:
                defer_all([it], "write budget (resting quote kept until it can be replaced)")
                continue
            if cancel_one(it):
                to_place.append(it)
        # A replaced quote may have filled PARTLY just before its cancel (cancel responses don't say).
        # One fills read decides: replacements on a market with a fill since the last check wait one
        # loop and are sized against freshly read positions instead of the stale ones.
        repl = [it for it in to_place if it.cancel_order_ids]
        if repl and self.fills_since is not None:
            moved = self.fills_since()
            if moved is None or moved:
                self.maybe_filled = True  # positions are stale somewhere: re-read before the next sizing
            hit = {it.intent_id for it in repl if moved is None or it.exchange_id in moved}
            if hit:
                defer_all([it for it in repl if it.intent_id in hit],
                          "a fill on this market since the last check: positions are re-read before replacing")
                to_place = [it for it in to_place if it.intent_id not in hit]
        if self.fill_net is not None and to_place:  # 10-07 A33 (1027): closes net of the fills booked since the read
            try:
                to_place = self.fill_net(to_place, states)
            except Exception as e:  # noqa: BLE001 - as planned (the fill check above stands)
                log.warning("exit fill net: %s", e)
        # add-on 4 item 4: the most valuable first (edge at FV x size), within each priority
        to_place.sort(key=lambda i: (i.priority, -abs((i.fv if i.fv is not None else (i.price or 0.5)) - (i.price or 0.5))
                                     * float(i.qty or 0)))
        if self.cfg.trading.batch_by_role:  # 10-04 evening decisions item 7: the exits in one batch, then the entries
            for chunk in role_batches(to_place, self.cfg.trading.batch_role_max):
                place("batch", chunk)
            return
        for chunk in batches(to_place):
            place("batch", chunk)

    # ------------------------------------------------------------------ add-on 4 item 4: packed batches
    def _batch_state(self) -> dict:
        try:
            row = self.store.one("SELECT value FROM kv WHERE key='batch_state'")
            return json.loads(row["value"]) if row and row["value"] else {}
        except Exception:
            return {}

    def _save_batch_state(self, st: dict) -> None:
        self.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('batch_state', ?, ?)",
                           (json.dumps(st), self.clock()))

    def _batch_size(self) -> int:
        """Orders per POST /orders/batch: trading.max_batch_orders; with batch_reconcile, 1 once a reconcile found a
        mismatch (kv batch_state mode 'single'), batch_orders_after_clean once batch_clean_needed were clean."""
        t = self.cfg.trading
        base = max(1, min(50, int(t.max_batch_orders)))
        if base <= 1 or not t.batch_reconcile:
            return base
        st = self._batch_state()
        if st.get("mode") == "single":
            ret = float(t.batch_single_return_s or 0.0)
            since = float(st.get("since") or 0.0)
            if ret <= 0 or not since or self.clock() - since < ret:
                return 1
            self._batch_return(st)  # 10-05 evening B5: back to batches on its own after ret seconds of single sends
        if t.batch_orders_after_clean and int(st.get("clean", 0)) >= t.batch_clean_needed:
            return max(1, min(50, int(t.batch_orders_after_clean)))
        return base

    def _batch_return(self, st: dict) -> None:
        """10-05 evening orders B5: the writer returns to batches on its own trading.batch_single_return_s after a fallback
        to single orders; each return is logged (INFO - the phone gets the fallbacks, not the returns) and counted in kv
        batch_state (returns, returned_at, the minutes it sent single orders, the fallback's reason). A new mismatch sends
        it back to single orders as before."""
        now = self.clock()
        mins = (now - float(st.get("since") or now)) / 60.0
        why = st.get("why")
        st.pop("mode", None)
        st.update({"returns": int(st.get("returns", 0)) + 1, "returned_at": now, "single_min": round(mins, 1),
                   "last_why": why})
        self._save_batch_state(st)
        self.store.log("INFO", f"packed batches: back to batches after {mins:.0f} min of single sends (return "
                               f"{st['returns']}; the fallback was: {str(why or '')[:200]}) - B5",
                       returns=st["returns"], single_min=st["single_min"])

    def _batch_fallback(self, problems: list[str], st: dict) -> None:
        st.update({"mode": "single", "since": self.clock(), "why": "; ".join(problems)[:500]})
        self._save_batch_state(st)
        self.store.log("WARN", "packed batches: our records and GET /orders?status=open disagree after a batch - back "
                               "to single orders", problems=problems[:6], clean_before=st.get("clean", 0))

    def _reconcile_or_defer(self, chunk: list[Intent], accepted: list[tuple[Intent, str, dict]], failed: bool) -> None:
        """After a batch: its reconcile now, or - in the lighter read loop (10-07 A35) - with the loop's others at its end."""
        if self._recon_pending is not None:
            self._recon_pending.append((list(chunk), list(accepted), failed))
            return
        self._reconcile(chunk, accepted, failed)

    def _reconcile(self, chunk: list[Intent], accepted: list[tuple[Intent, str, dict]], failed: bool) -> None:
        """Add-on 4 item 4: after every batch of 2+ orders, our records against GET /orders?status=open. Every order
        the batch reported placed and still open must be open at its side, price and size (one filled on arrival
        need not be; one missing from the list is asked for by id: closed is fine, open-but-unlisted or not found is
        a mismatch); no open order on the batch's markets may be unknown to us (t_orders holds every order any of
        our processes placed or adopted). Any mismatch: single orders from now on and an alert. A reconcile read
        that fails is no verdict; three in a row also fall back. A clean batch counts toward the larger size."""
        st = self._batch_state()
        try:
            open_now = self.client.open_orders()
        except Exception as e:  # noqa: BLE001 - no verdict
            st["read_fails"] = int(st.get("read_fails", 0)) + 1
            self._save_batch_state(st)
            if st["read_fails"] >= 3:
                self._batch_fallback([f"the reconcile read failed {st['read_fails']} times in a row ({e})"], st)
            return
        st["read_fails"] = 0
        by_id = {o.order_id: o for o in open_now}
        exs = sorted({it.exchange_id for it in chunk})
        known = {str(r["order_id"]) for r in self.store.query(
            f"SELECT order_id FROM t_orders WHERE exchange_id IN ({','.join('?' * len(exs))})", tuple(exs))}
        problems: list[str] = []
        acc = set()
        for it, oid, data in accepted:
            acc.add(oid)
            o = by_id.get(oid)
            if o is None:
                if not data.get("open") or abs(float(data.get("remainingQuantity") or 0)) < 1e-9:
                    continue  # filled on arrival: nothing rests
                try:
                    g = self.client.get_order(oid)
                    if g.open:
                        problems.append(f"{oid} ({it.exchange_id}) open but not in GET /orders?status=open")
                except ApiError as e:
                    if e.status == 404:
                        problems.append(f"{oid} ({it.exchange_id}) reported placed but not found")
                except Exception:  # noqa: BLE001 - unverified, not a mismatch
                    pass
                continue
            side = "bid" if o.is_yes_bid else "ask"
            if side != it.side or o.yes_price is None or abs(o.yes_price - float(it.price or 0)) > 1e-6 \
                    or o.quantity > float(it.qty or 0) + 0.5:
                problems.append(f"{oid} ({it.exchange_id}) open as {side} {o.quantity:g} @ {o.yes_price} vs sent "
                                f"{it.side} {it.qty} @ {it.price}")
        for o in open_now:
            if o.exchange_id in exs and o.order_id not in known and o.order_id not in acc:
                problems.append(f"{o.order_id} ({o.exchange_id}) open but not in our records")
        if problems:
            self._batch_fallback(problems, st)
            return
        if not failed:
            st["clean"] = int(st.get("clean", 0)) + 1
            t = self.cfg.trading
            if t.batch_orders_after_clean and st["clean"] == t.batch_clean_needed:
                self.store.log("INFO", f"packed batches: {st['clean']} clean batches - {t.batch_orders_after_clean} "
                                       "orders per batch from now on")
        self._save_batch_state(st)

    @staticmethod
    def _uncertain(e: Exception) -> bool:
        """The order may or may not exist (lost response): reconcile from GET /orders later."""
        if isinstance(e, (StatusUnknown, InFlight)) or getattr(e, "maybe_processed", False):
            return True  # (an earlier attempt may have been processed even if this error looks final)
        return isinstance(e, ApiError) and (e.status == 0 or e.status >= 500)

    def _waited_out(self, items: list[Intent]) -> bool:
        """Wait for the rate limiter BEFORE stamping expiries. True = gave up waiting (nothing sent)."""
        try:
            self.client.acquire_write(max_wait=self.write_wait_s)
            return False
        except ApiError as e:
            for it in items:
                update_intent(self.store, it.intent_id, "deferred", {"why": "rate-limit wait too long", "error": str(e)})
            return True

    def _send_multi(self, legs: list[Intent]) -> None:
        gid = legs[0].group_id
        if self._waited_out(legs):
            return
        now = self.clock()
        reqs = [it.to_order_request(self.client.tournament_id, expiry_iso(it.ttl_s or 10, now)) for it in legs]
        # Count every order that goes OUT against the per-minute cap, whatever the response: a lost
        # response still reached the exchange (soak: election night with 20% faults hit 24/min).
        self.order_times.extend([now] * len(legs))
        try:
            res = self.client.place_multi_leg(reqs, idempotency_key=f"sigcup-{gid}", prepaid=True)
            for it, r in zip(legs, res):
                self._remember_orders(it, r.raw)
                update_intent(self.store, it.intent_id, "sent", r.raw)
        except (ApiError, InFlight, StatusUnknown) as e:
            st = "unknown" if self._uncertain(e) else "failed"
            self.unknown_since_read |= st == "unknown"
            self.write_trouble = self.write_trouble or self._uncertain(e)
            for it in legs:
                update_intent(self.store, it.intent_id, st, {"error": str(e), "code": getattr(e, "code", "")})

    def _send_batch(self, chunk: list[Intent]) -> None:
        if self._waited_out(chunk):
            return
        now = self.clock()
        reqs = [it.to_order_request(self.client.tournament_id, expiry_iso(it.ttl_s, now) if it.ttl_s else None)
                for it in chunk]
        key = "sigcup-batch-" + uuid.uuid5(uuid.NAMESPACE_OID, ",".join(i.intent_id for i in chunk)).hex
        self.order_times.extend([now] * len(chunk))  # counted when sent, whatever the response (see _send_multi)
        packed = len(chunk) >= 2 and self.cfg.trading.batch_reconcile
        try:  # (a retry reuses the same idempotency key: it is derived from the chunk's intents)
            results = self.client.place_batch(reqs, idempotency_key=key, prepaid=True,
                                              timeout=self.cfg.trading.batch_timeout_s or None)
        except (ApiError, InFlight, StatusUnknown) as e:
            st = "unknown" if self._uncertain(e) else "failed"
            self.unknown_since_read |= st == "unknown"
            self.write_trouble = self.write_trouble or self._uncertain(e)
            for it in chunk:
                update_intent(self.store, it.intent_id, st, {"error": str(e), "code": getattr(e, "code", "")})
                if st == "unknown":
                    self._block_side(it)
            if packed:
                self._reconcile_or_defer(chunk, [], failed=True)
            return
        accepted: list[tuple[Intent, str, dict]] = []
        by_index = {r.get("index"): r for r in results if isinstance(r, dict)}
        for k, it in enumerate(chunk):
            r = by_index.get(k) or {}
            try:
                if r.get("ok"):
                    data = r.get("data") if isinstance(r.get("data"), dict) else {}
                    self._remember_orders(it, data)
                    update_intent(self.store, it.intent_id, "sent", data)
                    if data.get("orderId") is not None:
                        accepted.append((it, str(data.get("orderId")), data))
                else:
                    code = error_code(r)
                    uncertain = (r.get("status") or 0) >= 500 or code == "ORDER_STATUS_UNKNOWN" or not r
                    self.unknown_since_read |= uncertain
                    update_intent(self.store, it.intent_id, "unknown" if uncertain else "rejected", r)
                    if uncertain:
                        self._block_side(it)
            except Exception as e:  # a result we can't read must not abort the loop (10-01 live: crashed here)
                log.exception("unreadable batch result %r", r)
                self.unknown_since_read = True
                update_intent(self.store, it.intent_id, "unknown", {"error": f"unreadable result: {e}", "raw": str(r)[:500]})
                self._block_side(it)
        if packed:
            self._reconcile_or_defer(chunk, accepted, failed=False)


CLOSING = ("unwind", "touch:x", "bank", "news:exit", "news:fast", "risk", "mid:x", "cov:x", "sl:x", "call:x")  # the strategies whose quotes close stock


def role_batches(to_place: list, m: int) -> list[list]:
    """10-04 evening decisions item 7: the loop's quotes as batches by role - every exit (CLOSING strategies) first, then
    every entry, each role in batches of at most m orders (the API takes 50; the platform works a batch's orders one by
    one, about 2 s each when it is busy). The order inside a role is the caller's (priority, then value)."""
    m = max(1, min(50, int(m)))
    exits = [i for i in to_place if str(i.strategy or "").startswith(CLOSING)]
    entries = [i for i in to_place if not str(i.strategy or "").startswith(CLOSING)]
    out: list[list] = []
    for grp in (exits, entries):
        out.extend(grp[k:k + m] for k in range(0, len(grp), m))
    return out


def error_code(r: dict) -> str | None:
    """The error code of one batch result. The platform sends `data.error` as an object with a code, or
    (10-01, e.g. "Invalid expirationDate") as a plain string."""
    data = r.get("data") if isinstance(r.get("data"), dict) else {}
    err = data.get("error")
    if isinstance(err, dict):
        return err.get("code") or data.get("code")
    return data.get("code") or (err if isinstance(err, str) else None)


def adopt_orphans(store: Store, open_orders: list[Order], now: float, window_s: float = 900.0) -> int:
    """Re-attach open orders we placed but never got a response for (status 'unknown') to their
    intents, matching exchange + YES side + YES price. Adopted orders get a t_orders row, so the
    maker manages them again instead of stacking a duplicate (review round 2, finding #2)."""
    rows = store.query("SELECT order_id, price, raw FROM t_orders")
    rec = {r["order_id"]: r["price"] for r in rows}
    orphans = [o for o in open_orders if o.order_id not in rec]
    if not orphans:
        return 0
    # MECHANICS U13: is a NO order's priceLimit side-relative (NO price) or YES-denominated? Our own
    # recorded orders answer it: compare what the API reports with the YES price we SENT. Adopted
    # rows don't vote: their price was itself inferred (one wrong adoption must not teach the rest).
    adopted_rows = {r["order_id"] for r in rows if '"adopted": true' in (r["raw"] or "")}
    rel = yes = 0
    for o in open_orders:
        p = rec.get(o.order_id)
        if p is None or o.order_id in adopted_rows or o.side != "no" or o.price_limit is None or abs(p - 0.5) < 1e-9:
            continue
        rel += abs(o.price_limit - (1 - p)) <= 1e-6
        yes += abs(o.price_limit - p) <= 1e-6
    convention = "yes" if yes > rel else ("rel" if rel else None)
    cands = store.query("SELECT intent_id, exchange_id, side, price, qty, kind FROM intents "
                        "WHERE status='unknown' AND mode='live' AND ts > ? ORDER BY ts", (now - window_s,))
    used: set[str] = set()
    adopted: set[str] = set()

    def matches(o: Order, price: float | None) -> list:
        side = "bid" if o.is_yes_bid else "ask"
        return [c for c in cands if c["intent_id"] not in used and c["exchange_id"] == o.exchange_id
                and c["side"] == side and c["price"] is not None and price is not None
                and abs(c["price"] - price) <= 1e-6 and o.quantity <= (c["qty"] or 0) + 1e-9]

    def adopt(o: Order, c) -> None:
        used.add(c["intent_id"])
        adopted.add(o.order_id)
        store.execute(
            "INSERT OR REPLACE INTO t_orders(order_id,exchange_id,side,action,price,quantity,open,created_at,expiration,"
            "intent_id,raw,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (o.order_id, o.exchange_id, "yes", "buy" if o.is_yes_bid else "sell", c["price"], o.quantity, 1,
             o.created_at, o.expiration, c["intent_id"], json.dumps({"adopted": True}), now),
        )
        store.execute("UPDATE intents SET status='adopted' WHERE intent_id=?", (c["intent_id"],))

    def yes_px(o: Order) -> float | None:
        return o.price_limit if (convention == "yes" and o.side == "no") else o.yes_price

    # Pass 1: the convention our own orders show (side-relative, as documented, when unknown).
    for o in orphans:
        m = matches(o, yes_px(o))
        if m:
            adopt(o, m[0])
    # Pass 2, only while the convention is unknown: a NO order whose priceLimit may already be
    # YES-denominated. Unambiguous matches only: a wrong price in t_orders would hide an adverse
    # quote from the guard (review round 4, #3).
    if convention is None:
        for o in orphans:
            if o.order_id in adopted or o.side != "no":
                continue
            m = matches(o, o.price_limit)
            if len(m) == 1:
                adopt(o, m[0])
    return len(adopted)


def live_quote_meta(store: Store, open_orders: list[Order]) -> dict[str, QuoteMeta]:
    ids = [o.order_id for o in open_orders]
    if not ids:
        return {}
    rows = store.query(
        f"SELECT o.order_id, o.side, o.action, o.price, i.fv, i.strategy FROM t_orders o LEFT JOIN intents i "
        f"ON i.intent_id=o.intent_id WHERE o.order_id IN ({','.join('?' * len(ids))})",
        ids,
    )
    out = {}
    for r in rows:
        side = "bid" if r["action"] == "buy" else "ask"
        out[r["order_id"]] = QuoteMeta(r["order_id"], side, r["price"], 0, r["fv"], r["strategy"] or "")
    return out
