"""The strategy engine loop.

Each step:
 1. STOP file -> cancel everything once (configurable) and idle. Laptop blackout -> exit.
 2. Markets, mapping, overrides, Kalshi quotes (from the poller's table; polls itself if the
    poller is not running), tournament tops (shared cache, fetched if stale).
 3. Fair values; on election night the race-called detector pins called markets.
 4. Account state (paper ledger, or live orders/positions from the API) and bankroll.
 5. Daily-loss check (pause = cancel resting orders, no new ones).
 6. Depth reads for the markets most likely to trade (budgeted), then MarketStates.
 7. Strategies -> intents -> executor (paper logs and simulates; live sends). The taker runs here unless
    [taker] engine_enabled = false hands taking to the realtime sniper (sniper.py).
"""

from __future__ import annotations

import dataclasses
import json
import logging
import time
import uuid
from collections import defaultdict
from itertools import zip_longest
from pathlib import Path
from typing import Any, Callable

from .config import Config, held_excess
from .db import Store
from .executor import LiveExecutor, PaperExecutor, live_quote_meta
from .fv import FairValue, compute_fv, load_overrides
from .kalshi.reader import KalshiReader, KQuote, latest_quotes
from .mapping import MappingRow, read_mapping, NO_MAPPING
from .marketdata import MarketData, book_from_top
from .prices import TICK, ask_price, bid_price, pts
from .risk import RiskManager, mark_value
from .holdplay import HoldMixin
from .standing import StandingLadderMixin
from .strategies import catcher, election_night, ladder, lottery, maker, pairs, taker, unwind
from .strategies.base import (PRIORITY_CANCEL, PRIORITY_IDLE, PRIORITY_QUOTE, PRIORITY_TAKE, PRIORITY_URGENT_CANCEL, Intent, MarketState, RaceInfo,
                              book_summary)
from .strategies.election_night import CallDetector, called_fv
from .timeutil import in_blackout
from .tournament.client import ApiError, TournamentClient
from .tournament.models import Book, Order

log = logging.getLogger("sigcup.engine")


def is_cheap_lv(lv) -> bool:
    """10-03 morning item 1: a cheap-side entry level (catcher:wall-c*, its queue-priority form included)."""
    return str(getattr(lv, "tag", "")).startswith("catcher:wall-c")

BLACKOUT_LEAD_S = 300.0  # stop this long before a laptop blackout window starts
CF_DEPTH_MAX_AGE = 120.0  # the counterfactual taker re-reads a book at most this often (statistics, not trading)


class BlackoutExit(SystemExit):
    pass


def check_blackout(cfg: Config, now: float | None = None) -> tuple[bool, float]:
    """Inside [start - 5 min, end) of any laptop blackout window."""
    if cfg.general.host_role != "laptop":
        return False, 0.0
    t = time.time() if now is None else now
    inside, left = in_blackout(cfg.schedule.blackout, t)
    if inside:
        return True, left
    return in_blackout(cfg.schedule.blackout, t + BLACKOUT_LEAD_S)


class Engine(StandingLadderMixin, HoldMixin):
    def __init__(
        self,
        cfg: Config,
        store: Store,
        client: TournamentClient | None,
        executor: PaperExecutor | LiveExecutor,
        *,
        kalshi: KalshiReader | None = None,
        clock: Callable[[], float] = time.time,
        root: Path | None = None,
        depth_reads_per_loop: int = 3,
        maker_depth_max_age: float = 900.0,
        taker_depth_max_age: float = 20.0,
    ):
        self.cfg = cfg
        self.store = store
        self.client = client
        self.executor = executor
        self.kalshi = kalshi
        self.clock = clock
        self.md = MarketData(store, client, clock=clock)
        self.risk = RiskManager(cfg, store, root=root)
        self.detector = CallDetector(cfg.election_night, store)
        self.depth_reads_per_loop = depth_reads_per_loop
        self.maker_depth_max_age = maker_depth_max_age
        self.taker_depth_max_age = taker_depth_max_age
        if isinstance(executor, LiveExecutor) and client is not None:
            executor.fills_since = self._new_fills  # checked before replacing quotes (partial fills)
            executor.fill_net = self.exit_fill_net  # (10-07 A33: risk.exit_fill_net - off, it returns the quotes as they are)
        self.mapping_path = cfg.path(cfg.fv.mapping_file)
        self._mapping_mtime: float | None = None
        self.rows: list[MappingRow] = []
        self.mapping: dict[str, MappingRow] = {}
        self._live_orders: list[Order] = []
        self._live_positions: dict[str, tuple[float, float | None]] = {}
        self._live_cash: float | None = None
        self._last_orders = 0.0
        self._last_positions = 0.0
        self._stop_handled = False
        self._pause_cancelled: str | None = None  # pause reason whose cancel-all was confirmed
        self.positions_known = True  # live: False while positions cannot be read (fail closed)
        self.orders_known = True  # live: False while open orders cannot be read (fail closed)
        self._pos_fails = 0  # consecutive failed positions reads (sets the retry delay)
        self._blind_cancelled = False  # the cancel-all for "orders unknown" is confirmed
        self._newest_fill: str | None = None  # newest fill id seen by _fills_moved
        self._rebaseline_fills = False  # our own takes forced a positions read: move the baseline too
        self._last_fv: dict[str, float] = {}
        self._last_fv_log: dict[str, float] = {}
        self._seen_last: dict[str, float] = {}  # exchange -> last trade price already checked (paper fills)
        self._seen_at: dict[str, float] = {}  # exchange -> when its tape was last checked
        self.trade_reads_per_loop = 3
        self.last_report: dict[str, Any] = {}

    @property
    def mode(self) -> str:
        return self.executor.mode

    # ------------------------------------------------------------------ inputs
    def load_mapping(self) -> None:
        p = self.mapping_path
        mtime = p.stat().st_mtime if p.exists() else None
        if mtime == self._mapping_mtime:
            return
        self._mapping_mtime = mtime
        self.rows = read_mapping(p) if p.exists() else []
        mc = self.cfg.fv.min_mapping_confidence
        self.mapping = {
            r.tournament_id: r
            for r in self.rows
            if r.kalshi_ticker and r.kalshi_ticker.upper() not in NO_MAPPING
            and isinstance(r.confidence, float) and r.confidence >= mc
        }
        log.info("mapping loaded: %d usable of %d rows", len(self.mapping), len(self.rows))

    def kalshi_tickers(self) -> list[str]:
        """Mapped tickers plus their event siblings (needed for the pairs residual)."""
        tickers = {r.kalshi_ticker for r in self.mapping.values()}
        events = {r.kalshi_event for r in self.mapping.values() if r.kalshi_event}
        if events:
            rows = self.store.query(
                f"SELECT ticker FROM k_markets WHERE event_ticker IN ({','.join('?' * len(events))})", list(events)
            )
            tickers |= {r["ticker"] for r in rows}
        return sorted(tickers)

    def kalshi_quotes(self, now: float) -> dict[str, KQuote]:
        tickers = self.kalshi_tickers()
        quotes = latest_quotes(self.store, tickers)
        interval = (self.cfg.election_night.kalshi_poll_s if self.cfg.is_election_night else self.cfg.kalshi.poll_interval_s)
        newest = max((q.ts for q in quotes.values()), default=0.0)
        if self.kalshi is not None and tickers and now - newest > 2 * interval:
            try:
                quotes.update(self.kalshi.fetch_quotes(tickers))
            except Exception as e:  # keep trading on what we have; FV staleness rules apply
                log.warning("engine Kalshi poll failed: %s", e)
        return quotes

    def account_state(self, now: float, ex_ids: list[str]) -> tuple[dict[str, tuple[float, float | None]], float, list[Order], dict]:
        if isinstance(self.executor, PaperExecutor):
            pos = {ex: (p.qty, p.avg_cost) for ex, p in self.executor.positions().items()}
            return pos, self.executor.platform_cash(), self.executor.open_orders(), self.executor.quote_meta()
        assert self.client is not None
        from .executor import adopt_orphans

        # Any read failure keeps the last known state and FAILS CLOSED (no new risk) instead of
        # aborting the loop, so protective cancels still run (review round 2, #5).
        orders_read = False
        if now - self._last_orders >= self.cfg.trading.orders_refresh_s:
            prev = {o.order_id: o.quantity for o in self._live_orders}
            prev_orders = list(self._live_orders)  # (fills feed outage: Engine._own_maker_fills)
            placed = dict(getattr(self.executor, "placed_since_read", {}))
            fresh_before = dict(getattr(self.executor, "fresh", {}))
            # Orders placed since the last read may have filled before we ever saw them (review r3 #1).
            prev.update(getattr(self.executor, "placed_since_read", {}))
            uncertain = getattr(self.executor, "unknown_since_read", False)
            read_ts = self.clock()  # when this read was ISSUED (what it can show is at least this old)
            try:
                orders = self.client.open_orders()
                if not self.orders_known:
                    # Anything may have filled while we were blind: re-read positions before sizing
                    # anything (review round 4, #1).
                    self.store.log("INFO", "open orders readable again")
                    self._last_positions = 0.0
                    self._rebaseline_fills = True
                self.orders_known = True
                self._blind_cancelled = False
            except ApiError as e:
                orders = None
                self.orders_known = False
                self.store.log("ERROR", "open orders unreadable; failing closed", code=e.code)
            if orders is not None:
                if isinstance(self.executor, LiveExecutor):
                    self.executor.placed_since_read.clear()
                    self.executor.unknown_since_read = False
                    self.executor.last_orders_read = read_ts
                    # The order list may trail the matching engine: an order the API confirmed open
                    # moments ago and that is missing here still rests (else the maker duplicates it).
                    # Past the grace period a missing order is gone, and the vanish check below runs.
                    seen = {o.order_id for o in orders}
                    grace = self.cfg.trading.fresh_order_grace_s
                    # (10-03 night fix: the loop's time no longer overwrites `placed`, the orders placed since the last
                    # read that _own_maker_fills needs - from 10-02 22:03 CT every loop with a fresh order failed there)
                    for oid, (o, placed_t, exp) in list(self.executor.fresh.items()):
                        if oid in seen or now - placed_t > grace or (exp is not None and exp <= now):
                            del self.executor.fresh[oid]
                        else:
                            orders.append(o)
                            uncertain = True  # lag, or it FILLED already: the fill check below decides
                # Re-attach orders whose placement response was lost (status 'unknown').
                if adopt_orphans(self.store, orders, now):
                    self.store.log("WARN", "adopted orphan orders after a lost placement response")
                if not getattr(self, "_orphans_swept", False) and isinstance(self.executor, LiveExecutor):
                    # First read after a start: an open order we have NO record of was placed by a process
                    # killed mid-request (10-01 15:51/15:56, deploy restarts). Nothing manages it (caps,
                    # re-steps, stale-FV pulls): cancel it.
                    self._orphans_swept = True
                    ids = [o.order_id for o in orders]
                    known = {r["order_id"] for r in self.store.query(
                        f"SELECT order_id FROM t_orders WHERE order_id IN ({','.join('?' * len(ids))})", ids)} if ids else set()
                    unknown = [o for o in orders if o.order_id not in known]
                    for o in unknown:
                        try:
                            self.executor.client.cancel_order(o.order_id)
                            self.store.log("WARN", "cancelled an open order with no record (orphan of a killed process)",
                                           order_id=o.order_id, exchange_id=o.exchange_id, qty=o.quantity)
                        except Exception as e:  # it stays visible; the next start tries again
                            self.store.log("ERROR", "orphan cancel failed", order_id=o.order_id, error=str(e))
                    orders = [o for o in orders if o.order_id in known]
                # The engine may canonicalize "sell YES @ p" into "buy NO @ 1-p" (MECHANICS U13):
                # for orders we placed, trust the YES-space side/price we recorded.
                if orders:
                    ids = [o.order_id for o in orders]
                    rec = {r["order_id"]: r for r in self.store.query(
                        f"SELECT order_id, action, price FROM t_orders WHERE order_id IN ({','.join('?' * len(ids))})", ids)}
                    for o in orders:
                        r = rec.get(o.order_id)
                        if r is not None and r["price"] is not None:
                            o.side, o.action, o.price_limit = "yes", r["action"], r["price"]
                # An order that vanished or shrank, or a placement with an unknown outcome, MAY mean a
                # fill (our own cancels too: a quote can fill partly just before we cancel it). One
                # cheap fills read decides; positions are re-read before anything is sized (review #3).
                if isinstance(self.executor, LiveExecutor):
                    try:
                        self._own_maker_fills(prev_orders, placed, fresh_before, orders, now)
                    except Exception as e:  # noqa: BLE001 - a record, never a reason to skip the loop
                        log.warning("own fills: %s", e)
                cur = {o.order_id: o.quantity for o in orders}
                if uncertain or any(oid not in cur or cur[oid] < q - 1e-9 for oid, q in prev.items()):
                    if self._fills_moved():
                        self._last_positions = 0.0
                self._live_orders = orders
                self._last_orders = now
                orders_read = True
        pos_read = False
        pr_s = self.cfg.trading.positions_refresh_s
        if self.__dict__.get("_light"):  # (10-07 A35: the lighter read loop - a suspected fill still forces a read)
            pr_s = max(pr_s, float(self.cfg.trading.light_positions_s))
        if now - self._last_positions >= pr_s:
            self._last_positions = now
            if self._newest_fill is None or self._rebaseline_fills:
                self._fills_moved()  # baseline, taken BEFORE positions so they include every fill up to it
                self._rebaseline_fills = False
            try:
                # decision 1 (evening): one snapshot - positions read on both sides of the cash read must agree,
                # else this reading gives no daily-loss verdict (a fill landed in between)
                try:
                    pre = {p.exchange_id: p.quantity for p in self.client.positions()}
                except ApiError:
                    pre = None  # no consistent snapshot this time (the positions path below handles the error)
                t = self.client.tournament()
                self._live_cash = float(t.get("myBalance") or 0.0)
                self._snap_pre = pre
            except ApiError as e:
                t = {}
                self.positions_known = False
                self.store.log("ERROR", "tournament/balance unreadable; failing closed", code=e.code)
            if t:
                try:
                    t_rd = float(self.clock())
                    self._live_positions = {p.exchange_id: (p.quantity, p.avg_cost) for p in self.client.positions()}
                    self.positions_known = True
                    self._snap_ok = getattr(self, "_snap_pre", None) == {ex: q for ex, (q, _) in self._live_positions.items()}
                    pos_read = True
                    self._pos_read_at = t_rd  # (10-07 A33: the closes the executor places are netted of the fills since)
                except ApiError as e:
                    if e.status == 403 and t.get("isPendingEnrolment"):  # not enrolled yet: truly flat
                        self._live_positions = {}
                        self.positions_known = True
                    else:
                        rebuilt = self._positions_from_fills() if e.status in (403, 409) else None
                        if rebuilt is not None:
                            self._live_positions = rebuilt
                            self.positions_known = True
                            self.store.log("WARN", "positions endpoint unavailable; rebuilt from fills", code=e.code)
                        else:
                            self.positions_known = False
                            self.store.log("ERROR", "positions unknown; failing closed", code=e.code)
            if self.positions_known:
                self._pos_fails = 0
            else:  # retry after one loop, then two, ... rather than staying dark for a whole period (r3 #5)
                self._pos_fails += 1
                retry = min(self.cfg.trading.positions_refresh_s, self.cfg.trading.loop_interval_s * self._pos_fails)
                self._last_positions = now - self.cfg.trading.positions_refresh_s + retry
        if pos_read and isinstance(self.executor, LiveExecutor):  # fills feed outage: check the rebuilt resting fills
            try:
                self._confirm_own_fills()
            except Exception as e:  # noqa: BLE001 - a record, never a reason to skip the loop
                log.warning("own fills: %s", e)
            if orders_read:
                self._pos_after_orders = (dict(self._live_positions), now)
        return (self._live_positions, self._live_cash or 0.0, self._live_orders,
                live_quote_meta(self.store, self._live_orders))

    def _fills_moved(self) -> bool:
        """Has anything filled since the last check? (One read; errors and doubt say yes.)"""
        moved = self._new_fills()
        return moved is None or bool(moved)

    def _new_fills(self) -> set[str] | None:
        """One read of the newest fills (newest first). Returns the exchanges with fills since the last
        check, or None when that can't be told (read error, no baseline yet, or more than a page of new
        fills): callers then assume every market may have changed."""
        assert self.client is not None
        if self.__dict__.get("_fills_stale"):
            return None  # fills feed outage (10-02): the feed cannot tell - every market may have changed
        limit = 20
        try:
            d = self.client._get("/portfolio/fills", tournamentId=self.client.tournament_id, limit=limit)
        except ApiError:
            return None
        rows = d.get("data") or []
        prev = self._newest_fill
        self._newest_fill = str(rows[0].get("id")) if rows else ""
        if prev is None:
            return None
        out: set[str] = set()
        for f in rows:
            if str(f.get("id")) == prev:
                return out
            out.add(str(f.get("exchangeId")))
        if not rows or (prev == "" and len(rows) < limit):
            return out  # no fills at all, or none before the baseline: everything on the page is new
        return None  # the baseline fell off the first page: more new fills than we can see

    def _own_maker_fills(self, prev_orders: list[Order], placed: dict[str, float], fresh: dict, orders: list[Order],
                         now: float) -> int:
        """Fills feed outage (the platform's fills froze at 17:23 CT 10-02; GET /orders stayed live): our resting
        orders' fills from two consecutive GET /orders reads, into own_fills at the order's limit - an order that
        shrank filled the difference; one that vanished without our cancel and before its expiry filled in full (one
        a cancel found already closed counts as vanished). Trades on arrival are recorded at placement (executor).
        Returns how many fills were recorded."""
        from .executor import record_own_fill
        from .timeutil import parse_iso

        info: dict[str, tuple[float, float, bool, str, float | None]] = {}  # oid -> qty, YES price, buy, exchange, expiry
        for o in prev_orders:
            if o.yes_price is None:
                continue
            exp = parse_iso(o.expiration) if o.expiration else None
            info[o.order_id] = (abs(o.quantity), float(o.yes_price), o.is_yes_bid, o.exchange_id,
                                exp.timestamp() if exp is not None else None)
        for oid, q in placed.items():
            f = fresh.get(oid)
            if oid in info or f is None or f[0].yes_price is None:
                continue
            info[oid] = (abs(q), float(f[0].yes_price), f[0].is_yes_bid, f[0].exchange_id, f[2])
        if not info:
            return 0
        cur = {o.order_id: abs(o.quantity) for o in orders}
        gone = [oid for oid in info if oid not in cur]
        cancelled: set[str] = set()
        if gone:
            cancelled = {str(r["order_id"]) for r in self.store.query(
                f"SELECT order_id FROM t_orders WHERE open=0 AND order_id IN ({','.join('?' * len(gone))})", gone)}
        closed = self.executor.__dict__.setdefault("_closed_seen", set())
        base = self.__dict__.get("_pos_after_orders")  # (positions, when) read right after the previous orders read
        cands = self.__dict__.setdefault("_fill_cands", [])
        n = 0
        for oid, (q0, px, buy, ex, exp) in info.items():
            if oid in cur:
                d, left = q0 - cur[oid], cur[oid]
                if d < 0.5:
                    continue
            else:
                if oid in cancelled and oid not in closed:
                    continue  # our cancel
                if exp is not None and exp <= now + 1.0:
                    continue  # expired
                d, left = q0, 0.0
            if base is None:
                continue  # no position read to check it against (the first read after a start)
            cands.append({"oid": oid, "ex": ex, "buy": buy, "px": px, "q": d, "left": left, "ts": now,
                          "base": float((base[0].get(ex) or (0.0, None))[0] or 0.0), "base_ts": base[1]})
            n += 1
        closed.difference_update(gone)
        return n

    def _confirm_own_fills(self) -> int:
        """Fills feed outage: a rebuilt resting fill (Engine._own_maker_fills) is recorded only when the position read
        after it moved its way by at least half its size since the read before it (less our trades on arrival in that
        market meanwhile, recorded exactly): a vanished order we did not cancel could still be one we cannot see
        cancelled (a per-market cancel-all race). Unconfirmed candidates are dropped. Returns how many it recorded."""
        from .executor import record_own_fill

        cands = self.__dict__.get("_fill_cands") or []
        self._fill_cands = []
        if not cands:
            return 0
        pos = self._live_positions or {}
        by_ex: dict[str, list[dict]] = defaultdict(list)
        for c in cands:
            by_ex[c["ex"]].append(c)
        n = 0
        for ex, cs in by_ex.items():
            b = min(cs, key=lambda c: c["base_ts"])
            d = float((pos.get(ex) or (0.0, None))[0] or 0.0) - b["base"]
            r = self.store.one("SELECT SUM(CASE WHEN side='buy' THEN qty ELSE -qty END) q FROM own_fills WHERE "
                               "exchange_id=? AND source='arrival' AND ts > ?", (ex, b["base_ts"]))
            d -= float(r["q"] or 0.0) if r else 0.0
            for c in sorted(cs, key=lambda c: -c["q"]):
                sq = c["q"] if c["buy"] else -c["q"]
                if sq * d > 0 and abs(d) >= 0.5 * c["q"] - 1e-9:
                    record_own_fill(self.store, f"rc:{c['oid']}:{int(round(c['left']))}", c["ts"], ex, c["buy"],
                                    c["px"], min(c["q"], abs(d)), c["oid"], "maker")
                    d -= sq
                    n += 1
        return n

    def fills_feed(self, feed_newest: float | None, now: float) -> dict:
        """Fills feed outage: the platform's fills feed counts as frozen while our own rebuilt fills (own_fills) run
        more than risk.fills_stale_s past its newest fill. State in kv 'fills_feed' (stale, the feed's newest fill,
        since; rc_until = the last rebuilt fill once the feed is live again: feed fills up to it were rebuilt, skipped).
        Each change is logged (WARN 'fills feed frozen', alerted)."""
        try:
            row = self.store.one("SELECT value FROM kv WHERE key='fills_feed'")
            st = json.loads(row["value"]) if row and row["value"] else {}
        except Exception:
            st = {}
        st.setdefault("stale", False)
        st.setdefault("rc_until", 0.0)
        try:
            own = self.store.one("SELECT MAX(ts) t FROM own_fills")
            own_newest = float(own["t"]) if own and own["t"] is not None else None
        except Exception:
            own_newest = None
        lag = self.cfg.risk.fills_stale_s
        gap = (own_newest - feed_newest) if (feed_newest is not None and own_newest is not None) else None
        # hysteresis (10-02 23:19-23:25: a lagging feed flipped live/frozen): frozen past fills_stale_s, live again
        # only once the feed is within 60 s of our own newest fill
        stale = bool(lag) and gap is not None and (gap > lag or (bool(st["stale"]) and gap > 60.0))
        if stale and not st["stale"]:
            from datetime import datetime
            from zoneinfo import ZoneInfo

            at = datetime.fromtimestamp(feed_newest, ZoneInfo("America/Chicago")).strftime("%m-%d %H:%M")
            self.store.log("WARN", f"fills feed frozen: the platform's newest fill is from {at} CT; our fills are "
                                   "rebuilt from our own orders (edge breaker, realized, last-fill clocks)",
                           feed_newest=round(feed_newest), own_newest=round(own_newest))
            st.update({"stale": True, "since": now})
        elif not stale and st["stale"] and feed_newest is not None:
            try:
                r = self.store.one("SELECT MAX(ts) t FROM fill_edges WHERE fill_id LIKE 'rc:%'")
            except Exception:  # no fill_edges yet
                r = None
            st.update({"stale": False, "rc_until": float(r["t"]) if r and r["t"] is not None else 0.0, "since": now})
            self.store.log("INFO", "fills feed live again: platform fills from here on (rebuilt fills up to the last "
                                   "one stand)", rc_until=round(st["rc_until"]))
        if feed_newest is not None:
            st["feed_newest"] = feed_newest
        self.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('fills_feed', ?, ?)",
                           (json.dumps(st), now))
        self._fills_stale = st["stale"]
        return st

    def _positions_from_fills(self) -> dict[str, tuple[float, float | None]] | None:
        """Signed YES positions from GET /portfolio/fills (fallback when /positions fails).

        Incremental: pages newest-first only until a fill we already hold, so steady-state cost is
        one read. Returns None (unknown) rather than a partial answer if history is truncated.
        Direction comes from our own order record when we placed the order (fill sign conventions
        for conventional sells are unverified, MECHANICS U14); settled markets are excluded.
        """
        from .executor import replay_position

        assert self.client is not None
        # Only a COMPLETE read is ever committed to the cache: otherwise a truncated first read would
        # look complete on the next call, which stops at the first cached fill (review r3 #2).
        cache: dict[str, dict] = self.__dict__.setdefault("_fills_cache", {})
        if self.clock() - self.__dict__.get("_fills_truncated_at", -1e18) < 300:
            return None  # the history was too long 5 min ago; don't spend 20 reads per retry (r4 #4)
        new: dict[str, dict] = {}
        cursor = None
        complete = False
        try:
            for _ in range(20):
                params = {"tournamentId": self.client.tournament_id, "limit": 200}
                if cursor:
                    params["cursor"] = cursor
                d = self.client._get("/portfolio/fills", **params)
                rows = d.get("data") or []
                seen_old = False
                for f in rows:
                    fid = str(f.get("id"))
                    if fid in cache:
                        seen_old = True
                        continue
                    new[fid] = f
                pag = d.get("pagination") or {}
                cursor = pag.get("nextCursor")
                if seen_old or not pag.get("hasMore") or not cursor:
                    complete = True
                    break
        except ApiError:
            return None
        if not complete:
            self.store.log("ERROR", "fills history longer than the fallback can read; positions unknown")
            self._fills_truncated_at = self.clock()
            return None
        cache.update(new)
        orders = {r["order_id"]: r["action"] for r in self.store.query("SELECT order_id, action FROM t_orders")}
        settled = {r["exchange_id"] for r in self.store.query("SELECT exchange_id FROM t_markets WHERE status='settled'")}
        by_ex: dict[str, list[tuple[float, float]]] = defaultdict(list)
        for f in sorted(cache.values(), key=lambda x: (x.get("filledAt") or "", str(x.get("id")))):
            q, p, ex = f.get("quantity"), f.get("price"), str(f.get("exchangeId"))
            if q is None or p is None:
                return None
            if ex in settled:
                continue
            q = float(q)
            action = orders.get(str(f.get("orderId")))
            if action is not None:  # our own order: we know the YES direction for sure
                q = abs(q) if action == "buy" else -abs(q)
            by_ex[ex].append((q, float(p)))
        out = {}
        for ex, seq in by_ex.items():
            pos = replay_position(seq)
            if pos.qty:
                out[ex] = (pos.qty, pos.avg_cost)
        return out

    # ------------------------------------------------------------------ helpers
    def fair_values(self, markets: list, quotes: dict[str, KQuote], overrides: dict, now: float
                    ) -> tuple[dict[str, FairValue], int]:
        """FV per market from the Kalshi quotes (on election night the race-called detector pins called markets),
        and how many are called. The realtime sniper prices through this too, so both use the same rules."""
        fvs: dict[str, FairValue] = {}
        called = 0
        for m in markets:
            row = self.mapping.get(m.market_id)
            q = quotes.get(row.kalshi_ticker) if row else None
            fv = compute_fv(m.market_id, row, q, self.cfg.fv, now=now, override=overrides.get(m.market_id))
            if self.cfg.is_election_night and q is not None and fv.source == "kalshi":
                c = self.detector.update(q)
                if c is not None:
                    fv = called_fv(fv, c, self.cfg.election_night)
                    called += 1
            fvs[m.market_id] = fv
        return fvs, called

    @staticmethod
    def marks(markets: list, fvs: dict[str, FairValue], tops: dict) -> dict[str, float]:
        """YES mark per exchange for the bankroll: FV, else the book's mid, else its last trade."""
        marks: dict[str, float] = {}
        for m in markets:
            fv = fvs[m.market_id]
            t = tops.get(m.exchange_id)
            if fv.fv is not None:
                marks[m.exchange_id] = fv.fv
            elif t is not None and t.best_bid is not None and t.best_ask is not None:
                marks[m.exchange_id] = (t.best_bid + t.best_ask) / 2
            elif t is not None and t.last is not None:
                marks[m.exchange_id] = t.last
        return marks

    @property
    def engine_takes(self) -> bool:
        """Does this loop take? Not when [taker] engine_enabled = false hands taking to the realtime sniper (both
        would hit the same books). On election night the sniper is off unless [sniper] election_night = true:
        then the engine takes regardless, so that night never ends up with nobody taking."""
        return self.cfg.taker.engine_enabled or (self.cfg.is_election_night and not self.cfg.sniper.election_night)

    def bankroll(self, cash: float, positions: dict[str, tuple[float, float | None]], marks: dict[str, float]) -> float:
        if isinstance(self.executor, PaperExecutor):
            b = self.executor.bankroll(marks)
        else:
            b = cash + sum(mark_value(q, marks.get(ex, 0.5)) for ex, (q, _) in positions.items())
        # longshot tickets are marked at cost, not at FV (your 17:50 D8)
        for ex, (lq, lc) in self.__dict__.get("_lottery_cache", (0.0, {}))[1].items():
            q = (positions.get(ex) or (0.0, None))[0]
            if q > 0 and lq > 0:
                b -= min(lq, q) * (marks.get(ex, lc) - lc)
        return b

    def pause_bankroll(self, bankroll: float, positions: dict[str, tuple[float, float | None]],
                       marks: dict[str, float]) -> float:
        """Before-leaving orders item 1: the bankroll the daily-loss pause reads - the cheap-side stock (YES held where
        FV <= catcher.cheap_fv, NO where FV >= 1 - cheap_fv; longshot tickets are at cost already) at cost, not at
        FV: its loss is bounded by the cost cap, and at FV it could trip the pause and cancel its own exits."""
        cf = self.cfg.catcher.cheap_fv
        if not self.cfg.risk.cheap_at_cost_for_pause or not cf:
            return bankroll
        tickets = self.__dict__.get("_lottery_cache", (0.0, {}))[1]
        adj = 0.0
        for ex, (q, ac) in positions.items():
            m = marks.get(ex)
            if m is None or not q or not ac:
                continue
            if q > 0 and m <= cf + 1e-9:
                qc = q - max(0.0, min(q, float((tickets.get(ex) or (0.0, 0.0))[0] or 0.0)))
                if qc > 0:
                    adj += qc * (float(ac) - m)
            elif q < 0 and m >= 1.0 - cf - 1e-9:
                adj += -q * (float(ac) - (1.0 - m))
        return bankroll + adj

    def _blind_cancel(self, now: float) -> None:
        """Open orders unreadable (fail closed): one tournament-wide cancel-all, retried every loop until confirmed.
        10-11 21:1x (kit 208, risk.cancel_all_5xx_retries): the executor tries a platform 5xx again that many times,
        risk.cancel_all_retry_s apart; where every try was refused with a 5xx, the engine halts as the breaker does - the
        day's pause (its cancel-all tried each loop until confirmed) and a breaker-trip line (HALT and BREAKER pushed)."""
        if self._blind_cancelled:
            return
        if self.executor.cancel_everything():
            self._blind_cancelled = True  # keep _live_orders: on recovery, vanished ones trigger the fill check
            self.store.log("WARN", "orders unreadable: cancelled everything until they can be read")
        elif getattr(self.executor, "cancel_all_5xx", False):
            rk = self.cfg.risk
            why = (f"cancel-all breaker (208): the fail-closed tournament-wide cancel-all was refused with a 5xx "
                   f"{1 + int(rk.cancel_all_5xx_retries)} times, {float(rk.cancel_all_retry_s):g} s apart, while open orders are "
                   "unreadable - halted for the day; the cancel-all is tried each loop until it is confirmed")
            self.risk.pause_today(why, now, self.mode)
            self.store.log("ERROR", f"{why} - breaker trip")

    def edge_breaker(self, now: float) -> str:
        """Decision 2b (evening): edge at fill per fill, FV at the fill; rolling sum over risk.edge_window_s. Below
        risk.edge_breaker: pause for the day (cancel everything, halt), logging the offending fills. Never sells."""
        rc = self.cfg.risk
        if not rc.edge_breaker or self.client is None or isinstance(self.executor, PaperExecutor):
            return ""
        ec_s = max(rc.edge_check_s, float(self.cfg.trading.light_edge_check_s)) if self.__dict__.get("_light") else rc.edge_check_s
        if now - self.__dict__.get("_edge_checked", 0.0) < ec_s:  # (10-07 A35: less often in the lighter read loop)
            return ""
        self._edge_checked = now
        if self._book_fills(now) is None:
            return ""
        since = now - rc.edge_window_s
        if rc.edge_breaker_since:
            from .timeutil import parse_iso as _p

            a = _p(rc.edge_breaker_since)
            if a is not None:
                since = max(since, a.timestamp())  # fills before the breaker's activation do not count
        return self._edge_verdict(now, since)

    def light_reads_check(self, now: float) -> bool:
        """10-07 08:5x orders A35 (trading.light_reads_on): whether this loop reads lightly - the median time of the API's
        last reads (up to 24 within 10 minutes, the client's own timings) at light_reads_slow_s or more turns it on, under
        light_reads_fast_s off; each change logged (WARN on, INFO off). The executor is told (its batch reconcile). Off:
        False always."""
        import statistics

        t = self.cfg.trading
        was = bool(self.__dict__.get("_light"))
        lat = [s for ts, s in list(getattr(self.client, "read_lat", None) or [])[-24:] if time.time() - ts <= 600.0]             if (t.light_reads_on and self.client is not None) else []
        med = statistics.median(lat) if len(lat) >= 3 else None
        on = was
        if not t.light_reads_on or self.client is None:
            on = False
        elif med is not None:
            on = med >= t.light_reads_slow_s if not was else med >= t.light_reads_fast_s
        if on != was:
            self._light_since = now
            if on:
                self.store.log("WARN", f"the lighter read loop is on (A35): the API's last {len(lat)} reads took a median "
                                       f"{med:.1f} s (from {t.light_reads_slow_s:g} s) - positions every "
                                       f"{t.light_positions_s:g} s unless a fill is suspected, the edge check every "
                                       f"{t.light_edge_check_s:g} s, one batch reconcile a loop", median_s=round(med, 2))
            else:
                self.store.log("INFO", "the lighter read loop is off (A35): " + (
                    f"the API's reads take a median {med:.1f} s again (under {t.light_reads_fast_s:g} s)" if med is not None
                    else "switched off"), median_s=None if med is None else round(med, 2))
        self._light = on
        self._light_hb = ({"on": on, "median_s": None if med is None else round(med, 2), "reads": len(lat),
                           "since": self.__dict__.get("_light_since")} if t.light_reads_on else None)
        if self.executor is not None:
            self.executor.light_reads = on
        return on

    def _book_fills(self, now: float) -> dict | None:
        """The fills booking of decision 2b (split out of Engine.edge_breaker on 10-07 for A33, unchanged): one read of the
        platform's newest 100 fills; each not yet in fill_edges is booked with the FV at its time, its rule (the order's
        strategy and reason) and, for a close, what it locked over the position's average cost; while the fills feed is
        frozen our fills rebuilt from our orders stand in for it. -> the fills feed's state, or None when the fills were
        unreadable."""
        from .timeutil import parse_iso

        self.store.conn.executescript(
            "CREATE TABLE IF NOT EXISTS fill_edges (fill_id TEXT PRIMARY KEY, ts REAL, exchange_id TEXT, market_id TEXT, "
            "side TEXT, price REAL, qty REAL, fv REAL, edge REAL, rule TEXT, locked REAL)")
        try:  # orders after R1-R4 item 2: a closing fill's locked profit a share over its entry
            self.store.conn.execute("ALTER TABLE fill_edges ADD COLUMN locked REAL")
        except Exception:
            pass  # already there
        try:
            fills = self.client.fills(limit=100, max_pages=1)
        except Exception as e:
            log.warning("edge breaker: fills unreadable: %s", e)
            return None
        times = [t.timestamp() for t in (parse_iso(fl.get("filledAt") or fl.get("createdAt")) for fl in fills) if t]
        st = self.fills_feed(max(times) if times else None, now)  # fills feed outage (10-02 17:23 CT)

        def edge_row(fid: str, ts: float, ex: str, mid: str, order_id: str, buy_hint: bool, py: float, q: float):
            r = self.store.one("SELECT o.action, i.strategy, i.reason FROM t_orders o LEFT JOIN intents i "
                               "ON i.intent_id=o.intent_id WHERE o.order_id=?", (order_id,))
            buy = (r["action"] == "buy") if r and r["action"] else buy_hint
            fvr = self.store.one("SELECT fv FROM fv_log WHERE market_id=? AND ts <= ? ORDER BY ts DESC LIMIT 1",
                                 (mid, ts))
            if fvr is None or fvr["fv"] is None:
                return None
            fv = float(fvr["fv"])
            edge = ((fv - py) if buy else (py - fv)) * q
            rule = f"{(r['strategy'] if r and r['strategy'] else 'manual/other')}: {((r['reason'] or '') if r else '')[:70]}"
            locked = None
            if rule.startswith("unwind"):  # a close: what it locked over the position's average cost before it
                pr = self.store.one("SELECT quantity, avg_cost FROM t_positions WHERE exchange_id=? AND ts <= ? "
                                    "ORDER BY ts DESC LIMIT 1", (ex, ts))
                if pr is not None and pr["avg_cost"]:
                    if not buy and (pr["quantity"] or 0) > 0:
                        locked = py - float(pr["avg_cost"])
                    elif buy and (pr["quantity"] or 0) < 0:
                        locked = (1.0 - py) - float(pr["avg_cost"])
            return (fid, ts, ex, mid, "buy" if buy else "sell", py, q, fv, edge, rule, locked)

        rows = []
        for fl in fills:
            fid = str(fl.get("id"))
            if self.store.one("SELECT 1 x FROM fill_edges WHERE fill_id=?", (fid,)):
                continue
            t = parse_iso(fl.get("filledAt") or fl.get("createdAt"))
            if t is None or fl.get("price") is None:
                continue
            if st["stale"] or t.timestamp() <= float(st.get("rc_until") or 0.0):
                continue  # rebuilt from our own orders already (the outage's fills)
            py = float(fl["price"]) if fl.get("side") == "yes" else 1.0 - float(fl["price"])
            row = edge_row(fid, t.timestamp(), str(fl.get("exchangeId")), str(fl.get("marketId")), str(fl.get("orderId")),
                           fl.get("side") == "yes", py, abs(float(fl.get("quantity") or 0)))
            if row is not None:
                rows.append(row)
        if st["stale"]:  # the feed is frozen: our own rebuilt fills after its newest one stand in for it
            mids = {str(r["exchange_id"]): str(r["market_id"]) for r in self.store.query(
                "SELECT exchange_id, market_id FROM t_markets")}
            for o in self.store.query("SELECT * FROM own_fills WHERE ts > ? AND fill_id NOT IN (SELECT fill_id FROM "
                                      "fill_edges) ORDER BY ts", (float(st.get("feed_newest") or 0.0),)):
                mid = mids.get(str(o["exchange_id"]))
                if mid is None:
                    continue
                row = edge_row(str(o["fill_id"]), float(o["ts"]), str(o["exchange_id"]), mid, str(o["order_id"]),
                               o["side"] == "buy", float(o["price"]), float(o["qty"]))
                if row is not None:
                    rows.append(row)
        if rows:
            self.store.executemany("INSERT OR IGNORE INTO fill_edges(fill_id,ts,exchange_id,market_id,side,price,qty,fv,edge,"
                                   "rule,locked) VALUES(?,?,?,?,?,?,?,?,?,?,?)", rows)
        self._fills_booked_at = now
        return st

    def _edge_verdict(self, now: float, since: float) -> str:
        """Decision 2b's verdict over the booked fills since `since` (the rest of Engine.edge_breaker, split 10-07)."""
        rc = self.cfg.risk
        # item 2 (after R1-R4): a close that locked >= reach_min_lock over its entry, and cheap-side stock (item 3,
        # tracked against its cost cap), do not count
        lk = self.cfg.unwind.reach_min_lock or 1e9
        # one book 4d (10-02 pm): round-trip entries (catcher:wall-r*) count against the fast book's caps, not here;
        # 10-03 item 1f: the liquidation (its own stop line; the addendum: late release fills - the release is retired -
        # count there too); 10-03 item 5: the flow takes (their own tripwire, below)
        # 10-03 evening: the touch layer works the cheap side (its entries priced over FV by design, like the cheap side's
        # bids): out too - the above-FV cap bounds it (and its own off switch, evening item 1)
        # 10-05 orders item 6: the mid catcher works around a market's own mid, not Kalshi's price (its exits rest at the
        # centre of their fill - under Kalshi in 872): out too, with its own tripwires (realized and at bid); so are the
        # strategist's fixed exits of a stock (unwind:fixed*: their prices are by order)
        counted = ("NOT ((locked IS NOT NULL AND locked >= ?) OR rule LIKE 'catcher:wall-c%' OR rule LIKE 'unwind:cheap%' "
                   "OR rule LIKE 'catcher:wall-r%' OR rule LIKE 'unwind:liquidate%' OR rule LIKE 'unwind:release%' "
                   "OR rule LIKE 'monster:%' OR rule LIKE 'unwind:monster%' OR rule LIKE 'touch:%' "
                   "OR rule LIKE 'mid:%' OR rule LIKE 'cov:%' OR rule LIKE 'sl:%' OR rule LIKE 'unwind:fixed%'"
                   + (" OR rule LIKE 'taker:flow%'" if rc.flow_tripwire_pts else "") + ")")
        tw = self.flow_tripwire(now) or self.ladder_fills(now)  # (overnight 10-03 Phase 2: the ladder tripwire)
        if tw:
            self.risk.pause_today(tw, now, self.mode)
            return tw
        tot = self.store.one(f"SELECT SUM(edge) e FROM fill_edges WHERE ts > ? AND {counted}", (since, lk - 1e-9))["e"] or 0.0
        if tot >= rc.edge_breaker:
            return ""
        why = f"execution-edge breaker: {tot:,.0f} of edge at fill in {rc.edge_window_s / 60:.0f} min < {rc.edge_breaker:,.0f}"
        for b in self.store.query(f"SELECT * FROM fill_edges WHERE ts > ? AND edge < 0 AND {counted} ORDER BY edge LIMIT 20",
                                  (since, lk - 1e-9)):
            self.store.log("WARN", "edge breaker: offending fill", market=b["market_id"], exchange=b["exchange_id"],
                           side=b["side"], price=round(b["price"], 3), qty=b["qty"], fv=round(b["fv"], 3),
                           edge=round(b["edge"]), rule=b["rule"])
        self.risk.pause_today(why, now, self.mode)
        return why

    def flow_tripwire(self, now: float) -> str:
        """10-03 early orders item 5: the flow takes' own tripwire, from the fill record - their fills over the last
        hour (fill_edges, rule taker:flow*: shares x the side's price) above their hourly limit (catcher.flow_take_
        hour_pct, or the proven one) + risk.flow_tripwire_pts of bankroll -> the halt (the engine pauses for the day,
        alerted as a breaker trip). '' = clear (or off: flow_tripwire_pts 0)."""
        rc = self.cfg.risk
        if not rc.flow_tripwire_pts:
            return ""
        c = self.cfg.catcher
        bank = self.safety_bank(float(self.__dict__.get("_last_bankroll") or 0.0))  # (10-05 item 1a)
        if bank <= 0:
            return ""
        # the proof state from its own record (kv, sticky), never only this process's cache: right after a restart the
        # cache is empty and the unproven 3% limit tripped the wire on 8,289 of legitimate fills (10-03 02:38 CT)
        try:
            fp = self.flow_proof(now, bank) if c.flow_take_gate_pct else {}
        except Exception:  # noqa: BLE001 - no proof record: the larger limit, never a false trip
            fp = {"proven": True}
        hour = (c.flow_take_hour_pct_proven or c.flow_take_hour_pct) if fp.get("proven") else c.flow_take_hour_pct
        try:
            r = self.store.one("SELECT COALESCE(SUM(qty * CASE WHEN side='buy' THEN price ELSE 1 - price END), 0) s FROM "
                               "fill_edges WHERE ts > ? AND rule LIKE 'taker:flow%'", (now - 3600.0,))
            spent = float(r["s"] or 0.0) if r else 0.0
        except Exception:
            return ""
        line = bank * (hour + rc.flow_tripwire_pts) / 100.0
        self._flow_tw = {"spent_1h": round(spent), "line": round(line)}
        if spent <= line:
            return ""
        why = (f"flow-take tripwire: {spent:,.0f} of flow-take fills in 60 min > {line:,.0f} ({hour:g}% + "
               f"{rc.flow_tripwire_pts:g} pts of bankroll) - breaker trip")
        self.store.log("WARN", why, spent=round(spent), line=round(line))
        return why

    def _isolated(self, name: str, where: str, fn: Callable[[], list[Intent]]) -> list[Intent]:
        """One strategy's bug must not freeze the others (10-01 21:05-21:13: an unwind error failed every engine
        step, so walls and cycles stopped too). The error is logged and counted; the heartbeat says 'degraded'."""
        try:
            return fn()
        except Exception as e:  # noqa: BLE001 - logged, counted, and shown in the heartbeat
            log.exception("strategy %s failed%s: %s", name, f" on {where}" if where else "", e)
            errs = self.__dict__.setdefault("_strategy_errors", {})
            errs[name] = f"{type(e).__name__}: {e}"[:160]
            self.store.log("ERROR", "strategy failed; the others ran", strategy=name, where=where, error=str(e)[:200])
            return []

    def _isolated_map(self, name: str, fn: Callable[[], Any]) -> Any:
        """Like _isolated, for a helper that returns a mapping: None when it failed (logged, heartbeat degraded)."""
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            log.exception("%s failed: %s", name, e)
            self.__dict__.setdefault("_strategy_errors", {})[name] = f"{type(e).__name__}: {e}"[:160]
            self.store.log("ERROR", "strategy failed; the others ran", strategy=name, error=str(e)[:200])
            return None

    def sniper_inventory(self) -> dict[str, tuple[float, float]]:
        """21:2x strategist decision 2/3: per exchange, the shares of the position that came from sniper takes and
        what they cost (YES price for YES, 1 - price for NO). FIFO over the fills the edge breaker records
        (fill_edges, whose rule starts with the strategy), reconciled with the last position read: shares older
        than that record are of unknown origin (the oldest); reductions it missed come off the oldest lots."""
        import math

        positions = getattr(self, "_live_positions", {}) or {}
        if isinstance(self.executor, PaperExecutor):
            positions = {ex: (p.qty, p.avg_cost) for ex, p in self.executor.positions().items()}
        try:
            rows = self.store.query("SELECT exchange_id, side, price, qty, rule FROM fill_edges ORDER BY ts, rowid")
        except Exception:  # no fill_edges yet (paper, or the breaker never ran)
            rows = []
        by_ex: dict[str, list] = defaultdict(list)
        for r in rows:
            by_ex[str(r["exchange_id"])].append(r)
        # 23:1x fix: the FIFO starts from the positions held when the record began (the last snapshot before its
        # first fill), as lots of unknown origin; without it a close of older shares (the 18:4x-19:1x offload)
        # became a phantom opposite lot that later swallowed sniper buys (inventory 45.8k counted vs 55.8k true)
        seed = self.__dict__.get("_sinv_seed")
        if seed is None and rows:
            try:
                t0r = self.store.one("SELECT MIN(ts) t FROM fill_edges")["t"]
                st = self.store.one("SELECT MAX(ts) t FROM t_positions WHERE ts <= ?", (t0r,))["t"] if t0r else None
                seed = {str(r["exchange_id"]): float(r["quantity"] or 0.0) for r in
                        self.store.query("SELECT exchange_id, quantity FROM t_positions WHERE ts=?", (st,))} if st else {}
            except Exception:  # no snapshot table
                seed = {}
            self._sinv_seed = seed
        seed = seed or {}

        def take_oldest(lots: list, left: float) -> None:
            while left > 1e-9 and lots:
                t = min(left, abs(lots[0][0]))
                lots[0][0] -= math.copysign(t, lots[0][0])
                left -= t
                if abs(lots[0][0]) < 1e-9:
                    lots.pop(0)

        out: dict[str, tuple[float, float]] = {}
        for ex, pv in positions.items():
            q_now = float((pv or (0.0, None))[0] or 0.0)
            if abs(q_now) < 1e-9:
                continue
            q0 = seed.get(str(ex), 0.0)
            lots: list[list] = [[q0, None, "unknown"]] if abs(q0) > 1e-9 else []  # [signed YES qty, price, origin]
            for r in by_ex.get(str(ex), []):
                yq = float(r["qty"] or 0.0) * (1.0 if r["side"] == "buy" else -1.0)
                if not yq:
                    continue
                origin = (r["rule"] or "").split(":", 1)[0].strip()
                if lots and (lots[0][0] > 0) != (yq > 0):
                    before = sum(abs(x[0]) for x in lots)
                    take_oldest(lots, abs(yq))
                    left = abs(yq) - before
                    if left > 1e-9:
                        lots.append([math.copysign(left, yq), float(r["price"]), origin])
                else:
                    lots.append([yq, float(r["price"]), origin])
            net = sum(x[0] for x in lots)
            if not lots or (net > 0) != (q_now > 0):
                lots = [[q_now, None, "unknown"]]
            elif abs(net) > abs(q_now) + 1e-9:
                take_oldest(lots, abs(net) - abs(q_now))
            elif abs(net) < abs(q_now) - 1e-9:
                lots.insert(0, [math.copysign(abs(q_now) - abs(net), q_now), None, "unknown"])
            sn = [x for x in lots if x[2] == "sniper" and x[1] is not None]
            sq = sum(abs(x[0]) for x in sn)
            if sq >= 1:
                out[str(ex)] = (sq, sum(abs(x[0]) * (x[1] if x[0] > 0 else 1.0 - x[1]) for x in sn))
        return out

    def old_shares(self, now: float) -> dict[str, float]:
        """Shares of each position whose lot is older than unwind.max_hold_s (19:20 fix: the hour runs per lot, so a
        fresh sniper buy on top of an old position is not sold with it). Lots are kept from the position reads:
        an increase opens a lot now, a decrease closes the oldest lots first, a flip starts over."""
        lots: dict[str, list] = self.__dict__.get("_lots")  # type: ignore[assignment]
        if lots is None:
            row = self.store.one("SELECT value FROM kv WHERE key='position_lots'")
            lots = json.loads(row["value"]) if row and row["value"] else {}
            # (no seed: the positions held when this starts begin their hour now - after the 19:20 churn, fresh
            # sniper buys must never be dumped as "old"; the evening A1/A2 offload is done by unwind.sell_now)
            self._lots = lots
        positions = getattr(self, "_live_positions", {}) or {}
        if isinstance(self.executor, PaperExecutor):
            positions = {ex: (p.qty, p.avg_cost) for ex, p in self.executor.positions().items()}
        for ex in set(lots) | set(positions):
            q = float((positions.get(ex) or (0.0, None))[0] or 0.0)
            book = lots.setdefault(ex, [])
            held = sum(x[0] for x in book)
            if abs(q) < 1e-9:
                lots.pop(ex, None)
                continue
            if held and (held > 0) != (q > 0):
                book[:] = [[q, now]]  # flipped: a new position
                continue
            d = q - held
            if abs(d) < 1e-9:
                continue
            if (d > 0) == (q > 0):
                book.append([d, now])  # it grew: a new lot
            else:
                left = abs(d)
                while left > 1e-9 and book:
                    take = min(left, abs(book[0][0]))
                    book[0][0] -= take if book[0][0] > 0 else -take
                    left -= take
                    if abs(book[0][0]) < 1e-9:
                        book.pop(0)
        self.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('position_lots', ?, ?)",
                           (json.dumps(lots), now))
        cut = now - max(0.0, self.cfg.unwind.max_hold_s)
        return {ex: abs(sum(x[0] for x in book if x[1] <= cut)) for ex, book in lots.items()}

    def position_ages(self, states: dict[str, MarketState], now: float) -> dict[str, float]:
        """Seconds since each position's oldest open lot (your evening restatement B4: cash never sleeps).
        Seeded once from the fills (first in, first out) at the first call, then kept from the position reads:
        a position that goes flat or flips side starts a new clock. Kept in kv across restarts."""
        opened: dict[str, float] = self.__dict__.get("_opened")  # type: ignore[assignment]
        if opened is None:
            row = self.store.one("SELECT value FROM kv WHERE key='position_opened'")
            opened = json.loads(row["value"]) if row and row["value"] else {}
            if not opened and self.client is not None and not isinstance(self.executor, PaperExecutor):
                opened = self._fifo_opened(now)
            self._opened = opened
            self._opened_sign = {}
        for ms in states.values():
            ex, q = ms.exchange_id, ms.position
            sign = (q > 0) - (q < 0)
            prev = self._opened_sign.get(ex)
            if sign == 0:
                opened.pop(ex, None)
            elif ex not in opened or (prev is not None and prev != 0 and prev != sign):
                opened[ex] = now
            self._opened_sign[ex] = sign
        self.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('position_opened', ?, ?)",
                           (json.dumps(opened), now))
        return {ex: now - t for ex, t in opened.items()}

    def _fifo_opened(self, now: float) -> dict[str, float]:
        """{exchange_id: time of the oldest open lot} from the fills, first in first out (one-time, <= 10 reads)."""
        from collections import deque

        from .timeutil import parse_iso

        assert self.client is not None
        try:
            fills = self.client.fills(limit=200, max_pages=10)
        except Exception as e:
            log.warning("position ages: fills unreadable (%s); ages start now", e)
            return {}
        act = {r["order_id"]: r["action"] for r in self.store.query("SELECT order_id, action FROM t_orders")}
        lots: dict[str, deque] = defaultdict(deque)
        for f in sorted(fills, key=lambda f: f.get("filledAt") or ""):
            ex = str(f.get("exchangeId"))
            t = parse_iso(f.get("filledAt") or f.get("createdAt"))
            a = act.get(str(f.get("orderId")))
            q = abs(float(f.get("quantity") or 0)) * ((1 if a == "buy" else -1) if a else (1 if f.get("side") == "yes" else -1))
            book = lots[ex]
            while q and book and (book[0][0] > 0) != (q > 0):
                take = min(abs(q), abs(book[0][0]))
                book[0][0] -= take if book[0][0] > 0 else -take
                q -= take if q > 0 else -take
                if abs(book[0][0]) < 1e-9:
                    book.popleft()
            if abs(q) > 1e-9:
                book.append([q, t.timestamp() if t else now])
        return {ex: b[0][1] for ex, b in lots.items() if b}

    def lottery_held(self, now: float) -> dict[str, tuple[float, float]]:
        """{exchange_id: (YES shares the longshot tickets bought, their average price)}: never unwound, marked
        at cost. Live: from the fills (one read every lottery.fills_refresh_s), kept in table lottery_fills;
        paper: from the paper ledger."""
        lc = self.cfg.lottery
        cache = self.__dict__.setdefault("_lottery_cache", (0.0, {}))
        if not lc.enabled:
            return {}
        if now - cache[0] < lc.fills_refresh_s and cache[0] > 0:
            return cache[1]
        if isinstance(self.executor, PaperExecutor):
            rows = self.store.query("SELECT exchange_id, SUM(yes_qty) q, SUM(yes_qty * price) c FROM paper_fills "
                                    "WHERE strategy LIKE 'lottery:%' GROUP BY exchange_id")
        else:
            self.store.conn.executescript(
                "CREATE TABLE IF NOT EXISTS lottery_fills (fill_id TEXT PRIMARY KEY, ts REAL, exchange_id TEXT, "
                "market_id TEXT, qty REAL, price REAL)")
            if self.client is not None:
                try:
                    ids = {r["order_id"] for r in self.store.query(
                        "SELECT o.order_id FROM t_orders o JOIN intents i ON i.intent_id=o.intent_id "
                        "WHERE i.strategy LIKE 'lottery:%'")}
                    if ids:
                        new = []
                        for f in self.client.fills(limit=200, max_pages=1):
                            if str(f.get("orderId")) in ids and f.get("price") is not None:
                                px = float(f["price"]) if f.get("side") == "yes" else 1.0 - float(f["price"])
                                new.append((str(f.get("id")), now, str(f.get("exchangeId")), str(f.get("marketId")),
                                            abs(float(f.get("quantity") or 0)), px))
                        if new:
                            self.store.executemany("INSERT OR IGNORE INTO lottery_fills(fill_id,ts,exchange_id,market_id,"
                                                   "qty,price) VALUES(?,?,?,?,?,?)", new)
                except Exception as e:  # keep the last known tickets
                    log.warning("lottery fills read failed: %s", e)
            rows = self.store.query("SELECT exchange_id, SUM(qty) q, SUM(qty * price) c FROM lottery_fills GROUP BY exchange_id")
        held = {r["exchange_id"]: (float(r["q"] or 0), float(r["c"] or 0) / max(float(r["q"] or 0), 1e-9))
                for r in rows if (r["q"] or 0) > 0}
        self._lottery_cache = (now, held)
        return held

    def _lottery(self, states: dict[str, MarketState], cash: float, live: bool) -> list[Intent]:
        """Longshot tickets (your 17:50 D8): all resting tickets together cost <= lottery.cash_pct of free cash,
        split equally; none where we hold NO (a YES bid there would net against it, not be a ticket)."""
        lc = self.cfg.lottery
        if not lc.enabled or not self._in_window(lc.window):
            return []  # evening B9: placed or refreshed only in the overnight pass
        eligible = [ms for ms in states.values() if ms.position >= 0 and lottery.wanted(ms, self.cfg)]
        # overnight orders A2d: the long-shot markets the repeated-size seller hits share seller_bankroll_pct of
        # BANKROLL (reserved by the catchers after the walls a-c); the rest keep cash_pct of free cash
        sl = self.__dict__.get("_seller_long", set()) if lc.seller_bankroll_pct else set()
        s_el = [ms for ms in eligible if ms.exchange_id in sl]
        o_el = [ms for ms in eligible if ms.exchange_id not in sl]
        n_s = sum(len(lottery.wanted(ms, self.cfg)) for ms in s_el)
        n = sum(len(lottery.wanted(ms, self.cfg)) for ms in o_el)
        per_s = float(self.__dict__.get("_lottery_seller_budget", 0.0) or 0.0) / max(1, n_s)
        per_order = max(0.0, cash) * lc.cash_pct / 100.0 / max(1, n)
        budget = [max(0, int(lc.window_new_per_loop))]
        out: list[Intent] = []
        for ms in sorted(s_el, key=lambda m: -(m.fv.fv or 0.0)):
            out += lottery.generate(ms, self.cfg, per_s, live=live, budget_left=budget)
        for ms in sorted(o_el, key=lambda m: -(m.fv.fv or 0.0)):  # the most edge (highest FV) first
            out += lottery.generate(ms, self.cfg, per_order, live=live, budget_left=budget)
        for ms in states.values():  # tickets resting where we no longer want them (pulled above lottery.pull_fv)
            if ms not in eligible and lottery.mine(ms):
                out += lottery.generate(ms, self.cfg, 0.0, live=live, budget_left=[0])
        return out

    def race_infos(self, states: dict[str, MarketState], quotes: dict[str, KQuote]) -> list[RaceInfo]:
        by_race: dict[str, list[str]] = defaultdict(list)
        for mid, ms in states.items():
            if ms.race_key:
                by_race[ms.race_key].append(mid)
        out = []
        for rk, mids in by_race.items():
            if len(mids) < 2:
                continue
            rows = [self.mapping.get(m) for m in mids]
            events = {r.kalshi_event for r in rows if r and r.kalshi_event}
            mapped = {r.kalshi_ticker for r in rows if r}
            residual = 0.0
            exhaustive = True
            notes = []
            if len(events) == 1:
                ev = next(iter(events))
                sibs = [r["ticker"] for r in self.store.query("SELECT ticker FROM k_markets WHERE event_ticker=?", (ev,))]
                for t in sibs:
                    if t in mapped:
                        continue
                    q = quotes.get(t)
                    if q is None or (q.mid is None and q.yes_ask is None):
                        residual = 1.0
                        notes.append(f"no quote for unlisted outcome {t}")
                        continue
                    residual += q.mid if q.mid is not None else (q.yes_ask or 0.0)
                    exhaustive = False
            else:
                residual, exhaustive = 1.0, False
                notes.append("legs map to different Kalshi events")
            out.append(RaceInfo(rk, mids, [states[m].party or "" for m in mids], residual, exhaustive and residual == 0.0, notes))
        return out

    def tops_max_age(self) -> float:
        """How old the shared top-of-book snapshot may be before the engine reads its own (3 bulk reads): the observer's
        snapshots are reused - two loops or 30 s, and (10-08 A60) with the observer slower than its 30 s, at least its own
        interval + 10 s, so its tops every 45 s stay the engine's whatever the loop. Results night:
        election_night.tops_max_age_s."""
        if self.cfg.is_election_night:
            return float(self.cfg.election_night.tops_max_age_s)
        base = max(30.0, self.cfg.trading.loop_interval_s * 2)
        bi = float(self.cfg.observe.book_interval_s)
        return max(base, bi + 10.0) if bi > 30.0 else base  # (as built while the observer runs at its 30 s)

    def depth_candidates(self, states: dict[str, MarketState], tops: dict, depth: dict[str, Book], now: float) -> list[str]:
        scored: list[tuple[float, str]] = []
        t_min = pts(self.cfg.election_night.t_pts if self.cfg.is_election_night else self.cfg.taker.t_pts)
        cf_t = self.cfg.taker.counterfactual_t_pts
        cf_min = pts(cf_t) if cf_t and not self.cfg.is_election_night and pts(cf_t) < t_min else None
        for mid, ms in states.items():
            if ms.status != "open" or not ms.fv.has_fv:
                continue
            fv = ms.fv.fv
            top = tops.get(ms.exchange_id)
            d = depth.get(ms.exchange_id)
            d_age = now - d.ts if d else float("inf")
            score = 0.0
            if top is not None and fv is not None:
                if top.best_ask is not None and top.best_ask <= fv - t_min + 1e-9:
                    score = max(score, 100 + (fv - top.best_ask) * 100)
                if top.best_bid is not None and top.best_bid >= fv + t_min - 1e-9:
                    score = max(score, 100 + (top.best_bid - fv) * 100)
                if score and d_age <= self.taker_depth_max_age:
                    score = 0.0  # fresh enough already
                elif (not score and self.cfg.unwind.enabled and ms.position and d_age > self.taker_depth_max_age
                      and self.cfg.unwind.min_fv <= fv <= self.cfg.unwind.max_fv):
                    score = 90.0  # a position to close needs the sizes at the touch (10-01 pm unwind)
                elif not score and cf_min is not None and d_age > CF_DEPTH_MAX_AGE and (
                        (top.best_ask is not None and top.best_ask <= fv - cf_min + 1e-9)
                        or (top.best_bid is not None and top.best_bid >= fv + cf_min - 1e-9)):
                    score = 40.0  # the logged-only counterfactual taker needs sizes: below real takes and pairs
            if (not score and self.cfg.maker.enabled and self.cfg.maker.single_level and not self.cfg.is_election_night
                    and d_age > self.maker_depth_max_age):
                score = 1 + min(d_age, 1e6) / 1e6
            if score:
                scored.append((score, mid))
        # pairs: race sums from tops
        by_race: dict[str, list[MarketState]] = defaultdict(list)
        for ms in states.values():
            if ms.race_key:
                by_race[ms.race_key].append(ms)
        m = pts(self.cfg.pairs.m_pts)
        for legs in by_race.values():
            if len(legs) < 2 or not self.cfg.pairs.enabled:
                continue
            asks = [tops.get(l.exchange_id).best_ask if tops.get(l.exchange_id) else None for l in legs]
            bids = [tops.get(l.exchange_id).best_bid if tops.get(l.exchange_id) else None for l in legs]
            hot = (all(a is not None for a in asks) and sum(asks) < 1 - m) or (all(b is not None for b in bids) and sum(bids) > 1 + m)
            if hot:
                for l in legs:
                    d = depth.get(l.exchange_id)
                    if not d or now - d.ts > self.taker_depth_max_age:
                        scored.append((50.0, l.market_id))
        seen, out = set(), []
        for _, mid in sorted(scored, reverse=True):
            if mid not in seen:
                seen.add(mid)
                out.append(mid)
        return out

    def handle_stop(self) -> dict[str, Any]:
        """STOP: no new orders; cancel everything once, retrying every loop until confirmed."""
        if not self._stop_handled:
            if not self.cfg.risk.cancel_all_on_stop or self.executor.cancel_everything():
                self._stop_handled = True
                self.store.log("WARN", "STOP file present: order activity halted, resting orders cancelled")
                log.warning("STOP file present: halted; resting orders cancelled")
            else:
                log.error("STOP: cancel-all NOT confirmed; retrying next loop")
        status = "stopped" if self._stop_handled else "stopped-cancel-pending"
        self.store.heartbeat(status, {"mode": self.mode}, process="engine")
        return {"status": "stopped", "cancel_confirmed": self._stop_handled}

    # ------------------------------------------------------------------ the loop
    def step(self) -> dict[str, Any]:
        now = self.clock()
        loop_id = uuid.uuid4().hex[:12]
        if self.risk.stop_requested():
            return self.handle_stop()
        self._stop_handled = False
        self.light_reads_check(now)  # 10-07 A35: the lighter read loop while the platform's API is slow (off by default)
        inside, _ = check_blackout(self.cfg, now)
        if inside:
            ok = False
            for _attempt in range(3):  # must exit regardless; quotes also expire within quote_ttl_s
                if self.executor.cancel_everything():
                    ok = True
                    break
            self.store.log("WARN" if ok else "ERROR", "laptop blackout window: engine exiting",
                           cancel_confirmed=ok)
            raise BlackoutExit("laptop blackout window (see [schedule].blackout): exiting")

        # A failed read must never end the loop before the protective steps below have run: fall back
        # to the cached copy (cached tops are size-less and timestamped, so they can't trigger a take).
        try:
            markets = self.md.refresh_markets(self.cfg.observe.market_refresh_s) if self.client else self.md.load_markets()
        except ApiError as e:
            log.warning("market list refresh failed (using cache): %s", e)
            markets = self.md.load_markets()
        markets = [m for m in markets if m.exchange_id]
        self.load_mapping()
        overrides = load_overrides(self.cfg.path(self.cfg.fv.overrides_file))
        ex_ids = [m.exchange_id for m in markets if m.status == "open"]
        tops_age = self.tops_max_age()  # (results night: fresh tops every loop; else the observer's snapshots)
        try:
            tops = (self.md.tops(ex_ids, max_age=tops_age) if self.client and ex_ids else self.md.latest_tops())
        except ApiError as e:
            log.warning("top-of-book refresh failed (using cache): %s", e)
            tops = self.md.latest_tops()
        depth = self.md.latest_depth()
        # (10-10 13:5x item 3: the open markets whose depth is older than risk.stale_depth_s, or missing - the top-of-book
        # fallback's test in Engine.cap_base)
        self._depth_stale = sum(1 for ex in ex_ids if (d_ := depth.get(ex)) is None or now - d_.ts > self.cfg.risk.stale_depth_s)
        quotes = self.kalshi_quotes(now)
        fvs, called = self.fair_values(markets, quotes, overrides, now)

        positions, cash, open_orders, qmeta = self.account_state(now, ex_ids)
        marks = self.marks(markets, fvs, tops)
        bankroll = self.bankroll(cash, positions, marks)
        self._last_bankroll = bankroll  # (10-03 item 5: the flow takes' tripwire)
        pause_bank = self.pause_bankroll(bankroll, positions, marks)  # before-leaving item 1: cheap stock at cost
        self._pause_bank = round(pause_bank, 2)
        if self.positions_known and self.orders_known and getattr(self, "_snap_ok", True):
            paused, why = self.risk.daily_status(pause_bank, now, self.mode)
        else:  # no consistent snapshot: no daily-loss verdict this loop (decision 1), but no new risk either
            paused, why = self.risk.daily_status(None, now, self.mode) if self.risk.store is not None else (False, "")
        if not paused:
            tripped = self.edge_breaker(now)
            if tripped:
                paused, why = True, tripped
        if isinstance(self.executor, LiveExecutor):  # post-report orders: the platform's lots over time (ledger.py)
            try:
                from . import ledger

                ledger.update(self.store, now, max_snaps=30, max_s=2.0)
            except Exception as e:  # noqa: BLE001 - measurement, never a reason to skip the loop
                log.warning("lot ledger: %s", e)

        if isinstance(self.executor, PaperExecutor):
            # Paper quotes: trades printed through our price would have hit us first (trade tape,
            # fetched only where we rest paper orders and the last price moved; budgeted).
            if self.client is not None:
                open_ex = sorted({o.exchange_id for o in self.executor.open_orders()})
                moved = [ex for ex in open_ex if ex in tops and tops[ex].last is not None
                         and tops[ex].last != self._seen_last.get(ex)]
                moved.sort(key=lambda ex: self._seen_at.get(ex, 0.0))  # longest unchecked first: none starves
                for ex in moved[: self.trade_reads_per_loop]:
                    try:
                        self.executor.match_trades(ex, self.client.trades(ex, limit=200))  # a sweep is many prints
                        self._seen_last[ex] = tops[ex].last
                        self._seen_at[ex] = now
                    except Exception as e:
                        log.warning("trade tape %s failed: %s", ex, e)
                        break
            fresh_books = {ex: b for ex, b in depth.items() if now - b.ts <= self.taker_depth_max_age * 3}
            self.executor.match_resting(fresh_books)
            positions, cash, open_orders, qmeta = self.account_state(now, ex_ids)

        states = self._states(markets, fvs, tops, depth, positions, open_orders, qmeta, now)
        reads = 0
        if self.client is not None and not paused and self.cfg.catcher.enabled and self.cfg.catcher.wall_exchanges:
            # wall stepping needs the whole book (walls sit 20-90 pts from FV): 200 levels, oldest first
            wx = {str(x) for x in self.cfg.catcher.wall_exchanges}
            seen = self.__dict__.setdefault("_wall_read_at", {})
            # E13 (10-01, validated): while the realtime feed is up, its pushed books ARE the full book (it
            # pushes on every change), so the wall markets need no REST reads of their own.
            hb = self.store.one("SELECT ts, status FROM heartbeats WHERE process='realtime'")
            rt_up = hb is not None and hb["status"] == "ok" and now - hb["ts"] <= 30.0
            stale_w = sorted((now - seen.get(mid, 0.0), mid)
                             for mid, ms in states.items() if ms.exchange_id in wx and ms.status == "open"
                             and not (rt_up and ms.exchange_id in depth and depth[ms.exchange_id].source == "rt"))
            wr = 0
            for age, mid in sorted(stale_w, reverse=True):
                if age <= self.cfg.catcher.wall_depth_max_age_s or wr >= self.cfg.catcher.wall_depth_reads_per_loop:
                    break
                try:
                    for b in self.md.fetch_depth(mid, depth=200):
                        depth[b.exchange_id] = b
                    seen[mid] = now
                    wr += 1
                except Exception as e:
                    log.warning("wall depth fetch %s failed: %s", mid, e)
                    break
            if wr:
                states = self._states(markets, fvs, tops, depth, positions, open_orders, qmeta, now)
        if self.client is not None and not paused:
            for mid in self.depth_candidates(states, tops, depth, now):
                if reads >= self.depth_reads_per_loop:
                    break
                try:
                    for b in self.md.fetch_depth(mid, depth=self.cfg.observe.depth):
                        depth[b.exchange_id] = b
                    reads += 1
                except Exception as e:
                    log.warning("depth fetch %s failed: %s", mid, e)
                    break
            if reads:
                states = self._states(markets, fvs, tops, depth, positions, open_orders, qmeta, now)

        intents: list[Intent] = []
        if paused:
            # One tournament-wide cancel-all (one write), retried every loop until confirmed (review #1).
            if self._pause_cancelled != why:
                if self.executor.cancel_everything():
                    self._pause_cancelled = why
                    self._last_orders = 0.0
        elif not self.orders_known:
            # We can't see what is resting (quotes placed since the last read included, review r3 #4):
            # one tournament-wide cancel-all, retried every loop until confirmed. Nothing new.
            self._blind_cancel(now)
        elif not self.positions_known:
            # Fail closed: without positions, caps and skew would be computed blind (review #6,
            # round 2 #8). No new orders, and every resting maker quote is pulled (they could fill).
            for ms in states.values():
                ids = [o.order_id for o in ms.maker_quotes("bid") + ms.maker_quotes("ask")]
                if ids:
                    intents.append(Intent(strategy="risk", market_id=ms.market_id, exchange_id=ms.exchange_id,
                                          kind="cancel", cancel_order_ids=ids, priority=PRIORITY_URGENT_CANCEL,
                                          reason="fail closed: positions/orders unknown"))
        else:
            cf_t = self.cfg.taker.counterfactual_t_pts
            cf_cfg = (dataclasses.replace(self.cfg, taker=dataclasses.replace(self.cfg.taker, t_pts=cf_t))
                      if cf_t and cf_t != self.cfg.taker.t_pts and not self.cfg.is_election_night else None)
            counterfactual: list[Intent] = []
            engine_takes = self.engine_takes
            for ms in states.values():
                b = ms.book
                depth_ok = b is not None and not b.source.startswith("top-only") and now - b.ts <= self.maker_depth_max_age
                if depth_ok or not ms.fv.has_fv or ms.fv.stale or self.cfg.is_election_night:
                    intents += maker.generate(ms, self.cfg, self.risk, bankroll)
                else:
                    # no usable book this loop: still pull quotes whose edge vs the new FV is gone (review #4)
                    intents += maker.adverse_guard(ms, self.cfg)
                if self.cfg.maker.ladder_enabled or ms.quote_meta:  # also cancels leftovers once switched off
                    intents += ladder.generate(ms, self.cfg, self.risk, bankroll,
                                               live=isinstance(self.executor, LiveExecutor))
                # [taker] engine_enabled = false: the sniper takes, the loop doesn't. The t-counterfactual (logged
                # only, never sent) still needs the takes at t as its baseline, so they are computed when it is on.
                takes = taker.generate(ms, self.cfg, self.risk, bankroll) if engine_takes or cf_cfg is not None else []
                if engine_takes:
                    intents += takes
                if cf_cfg is not None:  # what the taker would ADD at the other t (logged, never executed)
                    counterfactual += [i for i in taker.generate(ms, cf_cfg, self.risk, bankroll)
                                       if not any(x.side == i.side for x in takes)]
                if self.cfg.is_election_night:
                    intents += election_night.generate(ms, self.cfg, self.risk, bankroll)
            if counterfactual:
                self._log_counterfactuals(f"taker_t{cf_t:g}", counterfactual, states, loop_id, now)
            live = isinstance(self.executor, LiveExecutor)
            intents += self.plan(states, bankroll, cash, now, live)
            for race in self.race_infos(states, quotes):
                intents += pairs.generate_race(race, [states[m] for m in race.market_ids], self.cfg, self.risk,
                                               self.safety_bank(bankroll))
            intents = self._dedupe(intents)
            intents = self.allocate(intents, states, float(self.__dict__.get("_cap_bank") or bankroll), cash=cash)  # (item 5)
            intents = self.cap_resting_sells(intents, states)  # overnight orders A3, after everything else
            intents = self.no_self_cross(intents, states)  # orders after R1-R4 item 3: never cross our own orders
            intents = self.race_sum_guard(intents, states)  # add-on item 2: race sums of our resting bids / offers

        self.executor.execute(intents, states, loop_id)
        self.off_count(intents)  # 10-06 12:2x (deploy 195): the count cancelled this loop, logged
        self._after_execute()
        self._log_fvs(fvs, now)
        return self._report_and_heartbeat(loop_id, markets, fvs, quotes, bankroll, cash, open_orders, intents, reads,
                                          paused, why, called)

    def bid_bankroll(self, states: dict[str, MarketState], cash: float) -> tuple[float, int]:
        """10-04 evening decisions item 5: the bankroll at bid for our size - cash plus every position walked down the
        others' resting orders (our own excluded: MarketState.others): YES held sold down the bids, NO held bought back
        up the asks (a NO share fetches 1 - the ask). Past the depth a share is worth 0, as the headline figure has it;
        a position without a book counts at Kalshi's price. -> (value, positions without a book)."""
        total, nobook = float(cash or 0.0), 0
        for ms in states.values():
            q = float(ms.position or 0.0)
            if abs(q) < 1e-9:
                continue
            o = ms.others
            f = ms.fv.fv if (ms.fv is not None and ms.fv.fv is not None) else 0.5
            if o is None:
                nobook += 1
                total += abs(q) * (f if q > 0 else 1.0 - f)
                continue
            left, got = abs(q), 0.0
            for lv in (o.bids if q > 0 else o.asks):
                n = min(left, float(lv.quantity))
                if n <= 0:
                    continue
                got += n * (float(lv.price) if q > 0 else 1.0 - float(lv.price))
                left -= n
                if left <= 1e-9:
                    break
            total += got
        return total, nobook

    def top_bankroll(self, states: dict[str, MarketState], cash: float) -> tuple[float, int]:
        """10-10 13:5x item 3: the bankroll at the top of book - cash plus every position at the best bid (YES held) or
        1 - the best ask (NO held), whatever the depth behind it (B's guard's figure while the depth is stale); a position
        with no price counts at Kalshi's. -> (value, positions without a price)."""
        total, nobook = float(cash or 0.0), 0
        for ms in states.values():
            q = float(ms.position or 0.0)
            if abs(q) < 1e-9:
                continue
            o = ms.others
            px = None if o is None else (o.best_bid if q > 0 else o.best_ask)
            if px is None:
                f = ms.fv.fv if (ms.fv is not None and ms.fv.fv is not None) else 0.5
                nobook += 1
                total += abs(q) * (f if q > 0 else 1.0 - f)
                continue
            total += abs(q) * (float(px) if q > 0 else 1.0 - float(px))
        return total, nobook

    def cap_base(self, states: dict[str, MarketState], bankroll: float, cash: float, now: float) -> float:
        """Item 5: the base every position cap scales on - the smoothed bankroll at bid for our size when
        risk.cap_base_bid, else the engine's bankroll (Kalshi's prices). The safety rules (the daily-loss pause, the
        brake, the edge breaker, the flow tripwire, the ladder's tripwires and score switch) read Engine._kalshi_bank
        and Engine._last_bankroll, which stay at Kalshi's prices."""
        self._kalshi_bank = bankroll
        if not self.cfg.risk.cap_base_bid:
            self._cap_bank = bankroll
            self._cap_base_hb = None
            return bankroll
        raw, nobook = self.bid_bankroll(states, cash)
        # 10-10 13:5x item 3 (risk.cap_base_top_when_stale): with the depth older than stale_depth_s on stale_depth_markets+
        # open markets, the reading is the top of book - a position whose stale depth no longer matches its top counts 0
        # on the walk (10-09 16:13: -3.5% on the walk against +3.4% at the top; 10-10 10:49: -1.18%); both figures logged
        r = self.cfg.risk
        n_stale = int(self.__dict__.get("_depth_stale") or 0)
        stale_hb = None
        if getattr(r, "cap_base_top_when_stale", False) and n_stale >= int(r.stale_depth_markets):
            top_v, nb_t = self.top_bankroll(states, cash)
            walk, raw, nobook = raw, top_v, nb_t
            stale_hb = {"markets": n_stale, "top": round(top_v, 2), "walk": round(walk, 2)}
            said = self.__dict__.get("_stale_said")
            if said is None or now - float(said) >= 300.0:
                self._stale_said = now
                self.store.log("WARN", f"at bid (10-10 item 3): depth older than {r.stale_depth_s:g} s on {n_stale} markets - "
                                       f"the caps' base reads the top of book {top_v:,.0f}; the walk down the stale depth "
                                       f"reads {walk:,.0f} ({(top_v / walk - 1.0) * 100.0 if walk > 0 else 0.0:+.2f}%)",
                               stale_markets=n_stale, top=round(top_v, 2), walk=round(walk, 2))
        elif self.__dict__.get("_stale_said") is not None:
            self._stale_said = None
            self.store.log("INFO", f"at bid (10-10 item 3): the depth is fresh again (stale on {n_stale} markets) - the caps' "
                                   f"base reads the walk {raw:,.0f}", stale_markets=n_stale)
        # 10-11 21:1x A3: the -5% at-bid line's figure takes the hold stock at cost (heartbeat cap_base.bid; the walk
        # beside it as bid_raw); the caps' smoothed base stays on the walk, as before
        hold_adj = 0.0
        try:
            hold_adj, hold_cost, hold_bid = self.hold_base_adjust(states, now, top=bool(stale_hb))
        except Exception as e:  # noqa: BLE001 - the walk as before
            log.warning("hold base: %s", e)
            hold_cost = hold_bid = 0.0
        prev = self.__dict__.get("_cap_raw_prev")
        w = min(1.0, max(0.05, float(self.cfg.risk.cap_base_ema)))
        base = raw if prev is None else (1.0 - w) * prev + w * raw
        self._cap_raw_prev = base
        self._cap_bank = base
        self._cap_base_hb = {"bid": round(raw + hold_adj, 2), "smoothed": round(base, 2), "kalshi": round(bankroll, 2),
                             "no_book": nobook, "stale_markets": n_stale, "stale": stale_hb}
        if hold_adj or hold_cost:  # (21:1x A3: the line's figure with the hold stock at cost; the walk the caps take beside it)
            self._cap_base_hb.update(bid_raw=round(raw, 2), hold_cost=round(hold_cost, 2), hold_at_bid=round(hold_bid, 2))
        return base

    def safety_bank(self, kalshi: float) -> float:
        """10-05 11:1x orders item 1a: the base of every line that is a percentage of bankroll - the bankroll at bid for
        our size (the caps' smoothed base, Engine._cap_bank) when risk.safety_base_bid, else the figure given (the
        bankroll at Kalshi's prices, as before). Before the first cap base of a process: the figure given."""
        if self.cfg.risk.safety_base_bid and self.cfg.risk.cap_base_bid:
            cb = self.__dict__.get("_cap_bank")
            if cb is not None and float(cb) > 0:
                return float(cb)
        return float(kalshi or 0.0)

    def plan(self, states: dict[str, MarketState], bankroll: float, cash: float, now: float, live: bool) -> list[Intent]:
        """Every close, wall, release and ticket for this loop (step() and tools/replay_check.py both call this):
        the unwind (sniper exits first, largest first), the catchers (A2 funding order), the controlled release (A1,
        needs this loop's wall verdict), the lottery. Pairs, dedupe, allocation and A3 come after, in step()."""
        intents: list[Intent] = []
        capb = self.cap_base(states, bankroll, cash, now)  # item 5: the position caps' base (= bankroll unless risk.cap_base_bid)
        sbank = self.safety_bank(bankroll)  # 10-05 item 1a: the percentage lines' base (the bid base when safety_base_bid)
        self._safety_hb = {"bid": bool(self.cfg.risk.safety_base_bid and self.cfg.risk.cap_base_bid), "base": round(sbank, 2),
                           "kalshi": round(bankroll, 2)}
        recent = self._recent_unwinds(now)
        # your 10-01 17:2x cash rules: below the floor, positions outside the wall markets close at ~FV
        cash_low = cash < max(0.0, sbank) * self.cfg.unwind.cash_floor_pct / 100.0
        one_way = self._one_way(now)
        tickets = self.lottery_held(now)
        ages = self.position_ages(states, now)
        self._ages = ages  # (step 3: the release's dead-stock test)
        old = self.old_shares(now)
        if True:
            # 21:2x strategist decision 2/3: the sniper's shares per position (its cap); under the free-cash
            # threshold every sniper lot gets its exit offer now, largest first, right after the walls
            sinv = self._isolated_map("sniper inventory", lambda: self.sniper_inventory())
            self._sniper_inv_cost = round(sum(v[1] for v in sinv.values()), 2) if sinv is not None else None
            ue = self.cfg.unwind.sniper_exit_free_cash_pct
            exits_on = bool(ue) and sinv is not None and cash < max(0.0, sbank) * ue / 100.0
            un: list[Intent] = []
            fit = self.wall_fit() or {}

            slow_rt = self.slow_lots() if self.cfg.catcher.round_trip else None
            rec_on = self.cfg.catcher.cheap_recovery_exits
            old_q = self.old_lot_shares() if rec_on else {}
            stale = self.stale_fast(states, now) if rec_on else set()

            lot_h = self.cfg.catcher.fast_lot_hours
            aged_q = self.aged_lot_shares(now - lot_h * 3600.0) if (rec_on and lot_h) else {}
            deep_q = self.deep_lots(states, now) if rec_on else {}
            ch = self.cfg.catcher.cheap_lot_hours  # 10-03 morning item 1: the cheap side's stock keeps its ask 6 h
            self._noexit: dict[str, tuple[str, float]] = {}  # 10-03 morning item 4: positions with no exit expected
            # 10-03 afternoon item 1: the touch layer's stock - its young shares are offered by the layer itself (the
            # cheap exits leave them out), its lots 3-6 h old join the expected-recovery exit early
            # (10-03 night items 1/5: the standing ladder's stock is its own book)
            tst = ((self.ladder_book(states, now)["stock"] if self.cfg.catcher.touch_ladder else self.touch_stock(now))
                   if self.cfg.catcher.touch_on else {})
            self._touch_stock_loop = tst
            fast_on = self.cfg.catcher.fast_exit_on or self.cfg.catcher.fast_exit_lock > 0  # 10-03 morning item 3 / afternoon
            # item 2: faster exits for stock bought under FV (lock 0 = at or above cost)
            under_q = self.under_lots(states) if fast_on else {}

            t_off = self.cfg.catcher.touch_on and self.cfg.catcher.touch_ladder and self.touch_off(now)

            # 10-05 11:15 orders item 9 (deploy 176), the hand-over: the stock's exit covers the layer's young shares until
            # the layer's own offer for them rests - exchange -> the young shares it still covers (A3 lets the layer's new
            # offer rest beside it for that many shares this loop; the loop after, the stock's exit steps back)
            ho_on = bool(self.cfg.unwind.exit_handover)
            self._handover: dict[str, float] = {}
            # 10-13 08:5x a (213, flag 1, unwind.yield_resting): the same coverage, without the hand-over's A3 allowance -
            # exchange -> the young shares the stock's exit stands in for (no ladder offer resting for them)
            yr_on = bool(self.cfg.unwind.yield_resting)
            self._yield_standin: dict[str, float] = {}

            def touch_young(ms: MarketState) -> float:  # afternoon item 1: the layer offers these itself
                if not ms.position or t_off:  # (evening item 1: the layer off - its stock takes the cheap side's exits)
                    return 0.0
                y = float((tst.get((ms.exchange_id, "YES" if ms.position > 0 else "NO")) or {}).get("young", 0.0))
                if not (ho_on or yr_on) or y <= 0:
                    return y
                x_bid = ms.position < 0  # (NO held: the layer's offers of it are YES bids)
                off_q = sum(float(od.quantity) for od in ms.open_orders if od.open and od.yes_price is not None
                            and od.is_yes_bid == x_bid and (m_ := ms.quote_meta.get(od.order_id)) is not None
                            and m_.strategy.startswith("touch:x"))
                cov = min(y, off_q)  # (what the layer's offers cover now: only that much is left out of the stock's exit)
                gap = min(y, abs(float(ms.position))) - cov
                if gap >= 1.0:
                    if ho_on:
                        self._handover[ms.exchange_id] = gap
                    else:
                        self._yield_standin[ms.exchange_id] = gap
                return cov

            def fast_of(ms: MarketState) -> dict | None:
                if not fast_on or not ms.position:
                    return None
                u = under_q.get((ms.exchange_id, "YES" if ms.position > 0 else "NO"))
                return None if u is None else {"q": u[0], "cost": u[1], "lock": self.cfg.catcher.fast_exit_lock}
            aged_qc = self.aged_lot_shares(now - ch * 3600.0) if (rec_on and ch) else None

            def recover(ms: MarketState) -> dict | None:  # post-report item 2: the exit by expected recovery
                if not rec_on or not ms.position:
                    return None
                long_yes = ms.position > 0
                sd = "YES" if long_yes else "NO"
                cs = catcher.cheap_side(ms, self.cfg)
                cheap_pos = aged_qc is not None and cs is not None and (cs == "bid") == long_yes
                q_old = old_q.get((ms.exchange_id, sd), 0.0)
                st = ms.exchange_id in stale and not lot_h
                # 10-03 item 3: lots 3 h old and more (not the old ones); the cheap side's (morning item 1): 6 h
                q_aged = (aged_qc if cheap_pos else aged_q).get((ms.exchange_id, sd), 0.0)
                if cheap_pos:  # afternoon item 1: touch lots with no exit fill in 3 h take the recovery exit
                    q_aged += float((tst.get((ms.exchange_id, sd)) or {}).get("aged36", 0.0))
                if q_old + q_aged < max(1.0, self.cfg.risk.min_order_qty) and not st:
                    return None
                r = self.recovery_px(ms, now, long_yes,
                                     hours=(self.cfg.catcher.cheap_entry_hours or None) if cheap_pos else None)
                dq, dc = deep_q.get((ms.exchange_id, sd), (0.0, None))  # overnight Phase 4: deep lots 6 h old
                noexit = False
                if r is None and self.cfg.unwind.noexit_fv_close and ms.fv.fv is not None:
                    # 10-03 morning item 4: no exit expected (no recovery price) - no forced sale; its close rests at FV
                    f0 = ms.fv.fv
                    r, noexit = ((ask_price(round(f0, 6)) if long_yes else bid_price(round(f0, 6))), 0.0), True
                    self._noexit[ms.exchange_id] = (sd, q_old + q_aged)
                return None if r is None else {"px": r[0], "p": r[1], "q_old": q_old, "q_aged": q_aged, "stale": st,
                                               "noexit": noexit,
                                               "hold_s": ch * 3600.0 if cheap_pos else self.cfg.catcher.recovery_hold_s,
                                               "now": now, "q_deep": dq, "c_deep": dc,
                                               "deep_lock": self.cfg.catcher.deep_sell_lock}

            ear = {str(x) for x in (self.cfg.unwind.exit_at_reach or [])}
            self._at_reach: set[str] = set()  # (the markets whose close rests where the sweeps reach this loop)

            def reach_px(ms: MarketState) -> float | None:
                """10-03 evening item 5: a market whose stock's one close the strategist placed where the opposite
                sweeps reach - NO held: the YES bid where the dumps reach (the cheap side's entry level there); YES held:
                the ask where the buy sweeps reach (Engine.cheap_reach)."""
                if not ms.position:
                    return None
                # 10-03 night item 3: every buy-back of expensive-side stock (the position against the cheap side, by the
                # platform's mid) rests where the dumps reach - as 963's (evening item 5)
                cs_r = catcher.cheap_side(ms, self.cfg) if self.cfg.catcher.fast_close_at_cost else None
                expensive = cs_r is not None and ((cs_r == "bid") != (ms.position > 0))
                if ms.exchange_id not in ear and not expensive:
                    return None
                r = self.cheap_reach(ms, now)
                if not r:
                    return None
                self._at_reach.add(ms.exchange_id)
                return float(r[0]) if ms.position < 0 else float(r[1])

            def cheap_fit(ms: MarketState) -> dict | None:  # 6b: the sweeps that pushed the cheap side up
                ar = reach_px(ms)
                if ar is not None:  # (evening item 5: that close only - no recovery re-pricing, no no-exit sale)
                    return {"flow": self.cheap_reach(ms, now), "at_reach": ar, "recover": None, "fast": fast_of(ms),
                            "touch_young": touch_young(ms)}
                cs = catcher.cheap_side(ms, self.cfg)
                pos = ms.position
                if slow_rt is not None and pos and not (cs and (cs == "bid") == (pos > 0)) \
                        and slow_rt.get((ms.exchange_id, "YES" if pos > 0 else "NO"), 0.0) <= 1e-9:
                    # one book: stock no slow-book lot holds is round-trip stock - its one close at the bracket's exit
                    # (YES held: the bid side's exit; NO held: the ask side's), like the cheap side's
                    rt = self.rt_reach(ms, now) or {}
                    b, a = rt.get("ask"), rt.get("bid")
                    if (pos > 0 and a) or (pos < 0 and b):
                        return {"flow": ((b[0] if b else None), (a[1] if a else None)), "rt": True,
                                "recover": recover(ms), "fast": fast_of(ms), "touch_young": touch_young(ms)}
                if cs and self.cfg.catcher.cheap_flow:  # item 3: the reach levels, the fit as the fallback
                    return {"flow": self.cheap_reach(ms, now),
                            "fit": (fit.get(ms.exchange_id) or {}).get("ask" if cs == "bid" else "bid"),
                            "recover": recover(ms) if pos and (cs == "bid") == (pos > 0) else None,
                            "fast": fast_of(ms) if pos and (cs == "bid") == (pos > 0) else None,
                            "touch_young": touch_young(ms)}
                f = (fit.get(ms.exchange_id) or {}).get("ask" if cs == "bid" else "bid") if cs else None
                return f if f and float(f.get("max_reach") or 0.0) >= self.cfg.catcher.cheap_min_reach_pts - 1e-9 else None

            # 10-03 night item 6: the news takes' stock has its own close - kept out of the other closes, as tickets are
            nbk = self.news_book(states, now) if self.cfg.catcher.news_on else {}
            news_q: dict[str, float] = defaultdict(float)
            for (ex_n, sd_n), d_n in nbk.items():
                news_q[ex_n] += float(d_n["total"]) if sd_n == "YES" else -float(d_n["total"])

            def excl(ex_e: str) -> float:  # (a ticket's YES and the news stock, when on one side)
                lq, nq = tickets.get(ex_e, (0.0, 0.0))[0], news_q.get(ex_e, 0.0)
                return lq + nq if (not lq or not nq or lq * nq > 0) else nq

            # 10-05 orders item 6: the mid catcher's stock has its own exits (Engine.mid_catcher) - the closes below see the
            # position without it (YES or NO alike)
            mid_q = dict(self._isolated_map("mid book", lambda: self.mid_book(states, now)["q"]) or {})
            # 10-05 11:15 orders item 8: so has coverage's (Engine.coverage; never one of the mid catcher's markets)
            for ex_c, q_c in (self._isolated_map("coverage book", lambda: self.cov_book(states, now)["q"]) or {}).items():
                mid_q[ex_c] = float(mid_q.get(ex_c, 0.0)) + float(q_c)
            # 10-05 21:4x item A2: and the standing ladder's (its offers are its exits)
            for ex_c, q_c in (self._isolated_map("standing ladder book", lambda: self.sl_book(states, now)["q"]) or {}).items():
                mid_q[ex_c] = float(mid_q.get(ex_c, 0.0)) + float(q_c)
            # 10-05 evening B7: the cheap side's stock 12+ h old where it no longer bids has its own three exits (Engine.workout)
            wbook = (self._isolated_map("work-out book", lambda: self.workout_book(states, now)) or {}) \
                if self.cfg.catcher.workout_on else {}
            for ex_w, d_w in wbook.items():
                mid_q[ex_w] = float(mid_q.get(ex_w, 0.0)) + (float(d_w["q"]) if d_w["side"] == "YES" else -float(d_w["q"]))
            if self.cfg.catcher.floor3_on:  # 10-05 evening B8: the third floor's stock has its own exits (Engine.floor3)
                for ex_f, q_f in (self._isolated_map("third floor book", lambda: self.floor3_book(states, now)["q"]) or {}).items():
                    mid_q[ex_f] = float(mid_q.get(ex_f, 0.0)) + float(q_f)
            self._mid_q = mid_q

            def less_mid(ms: MarketState) -> MarketState:
                mq_ = float(mid_q.get(ms.exchange_id, 0.0) or 0.0)
                if mq_ and ms.position * mq_ > 0:
                    return dataclasses.replace(ms, position=held_excess(ms.position, mq_))
                return ms

            for ms in states.values():  # 10-01 pm C(iv)+D: every fill gets a close
                un += self._isolated("unwind", ms.exchange_id, lambda ms=less_mid(ms): unwind.generate(
                    ms, self.cfg, live=live, recent=ms.market_id in recent, cash_low=cash_low,
                    one_way=ms.exchange_id in one_way, lottery_qty=excl(ms.exchange_id),
                    age_s=ages.get(ms.exchange_id, 0.0), old_qty=old.get(ms.exchange_id, 0.0),
                    exit_qty=(sinv or {}).get(ms.exchange_id, (0.0, 0.0))[0] if exits_on else 0.0,
                    cheap=cheap_fit(ms), reach_fit=fit.get(ms.exchange_id)))
            # 10-05 17:2x item 13 (deploy 177): a dump market's cheap-side stock rests three exits a fill (as fixed exits)
            self._dump_exit_lv = self._isolated_map("dump exits", lambda: self.dump_exit_levels(states, now)) or {}
            # 10-06 12:2x orders (deploy 193): the dead-cash rule's exits, through Engine.fixed_exits
            mid_q_dc = self.dead_mid_q(states, now, mid_q)  # (10-07 A33: with the mid catcher's stock, unwind.dead_cash_mid_in)
            self._mid_q_dc = mid_q_dc
            self._dead_cash = ((self._isolated_map("dead cash", lambda: self.dead_cash(states, now, capb, mid_q_dc, cash=cash))
                                or {})
                               if self.cfg.unwind.dead_cash_on else {})
            if not self.cfg.unwind.dead_cash_on:
                self._dead_hb = None
                self._locked_hb = self._isolated_map("locked cash", lambda: self.locked_cash(states, now, capb, mid_q_dc)) or None
            if (self.cfg.unwind.fixed_exits or self._dump_exit_lv or self.cfg.unwind.ticket_markets
                    or self._dead_cash):  # 10-05 orders item 6f: the stock whose exits the strategist fixed (872)
                un = self._isolated_list("fixed exits", lambda: self.fixed_exits(states, un, mid_q), un)
            un += self._isolated("work-out exits", "", lambda: self.workout(states, now, wbook))  # 10-05 evening B7
            # 10-09 A66: the sides 193's or B7's exits have taken - closed to the standing ladder's and coverage's entries
            self._exit_first = self._isolated_map("exit precedence", lambda: self.exit_first(states, now, wbook)) or {}
            hs_ = self._isolated_map("hold sides", lambda: self.hold_sides(states, now)) or {}
            if hs_:  # 10-11 21:1x A3: a hold market's side is A66's (no entry of coverage's or the standing ladder's there)
                self._exit_first = {**hs_, **self._exit_first}
            # 10-03 early orders item 1: the parked book's one close is its liquidation (other closes of it go)
            self._liq_markets = set()
            liq = self._isolated("liquidation", "", lambda: self.liquidation(states, sbank, now))
            dead_ = set(self.__dict__.get("_dead_cash") or {})  # (193: the dead-cash rule's markets - no liquidation there)
            if dead_:
                liq = [i for i in liq if i.exchange_id not in dead_]
            lm = (self.__dict__.get("_liq_markets") or set()) - dead_
            if lm:
                keep = ("unwind:cheap", "unwind:liquidate", "unwind:monster")
                un = [i for i in un if i.exchange_id not in lm or i.strategy.startswith(keep)
                      or (i.kind == "cancel" and not i.strategy.startswith(keep))]
                for ms in states.values():
                    if ms.exchange_id not in lm:
                        continue
                    old_c = [o.order_id for o in ms.open_orders if o.open and (m := ms.quote_meta.get(o.order_id))
                             is not None and m.strategy.startswith(("unwind", "risk")) and not m.strategy.startswith(keep)]
                    if old_c:
                        un.append(Intent(strategy="unwind", market_id=ms.market_id, exchange_id=ms.exchange_id,
                                         fv=ms.fv.fv, kind="cancel", cancel_order_ids=old_c, priority=PRIORITY_CANCEL,
                                         reason="parked stock: its liquidation is its only close (10-03 item 1)"))
            un += liq
            ar_set = (ear | self._at_reach) - set(self.__dict__.get("_dead_cash") or {})  # (193: not where dead cash rests)
            if ar_set:  # 10-03 evening item 5 / night item 3: there the buy-back where the dumps reach is the one close (its
                # exit cancels any other close resting there; the liquidation's step would take the same room under A3)
                un = [i for i in un if not (i.exchange_id in ar_set and i.kind in ("quote", "take")
                                            and (i.strategy or "").startswith("unwind:liquidate"))]
            self._ladder_markets = set()
            lad = self._isolated("ladders", "", lambda: self.ladders(states, capb, now))  # overnight Phase 2
            ladm = self.__dict__.get("_ladder_markets") or set()
            if ladm:
                lids = {o.order_id for ms in states.values() if ms.exchange_id in ladm for o in ms.open_orders
                        if (m := ms.quote_meta.get(o.order_id)) is not None and m.strategy.startswith("unwind:monster")}
                kept = []
                for i in un:
                    if i.exchange_id in ladm and i.cancel_order_ids and set(i.cancel_order_ids) & lids:
                        i.cancel_order_ids = [x for x in i.cancel_order_ids if x not in lids]
                        if i.kind == "cancel" and not i.cancel_order_ids:
                            continue
                    kept.append(i)
                un = kept
            un += lad
            ex_q = sorted((i for i in un if i.strategy == "unwind:exit" and i.kind == "quote"),
                          key=lambda i: -(i.qty or 0) * ((i.fv or 0.5) if i.side == "ask" else 1.0 - (i.fv or 0.5)))
            for k, i in enumerate(ex_q):  # largest first, whatever reorders the list later (the executor sorts by it)
                i.priority = i.priority + k * 1e-4
            intents += ex_q + [i for i in un if not (i.strategy == "unwind:exit" and i.kind == "quote")]
            self._isolated_map("cheap side list", lambda: self.cheap_allow_refresh(states, now))  # 17:2x item 5
            intents += self._isolated("catchers", "", lambda: self._catchers(states, capb, live, now, cash=cash))
            if self.cfg.catcher.fade_entries_off:  # 10-06 12:2x (deploy 193): the fade entries resting go
                intents += self._isolated("fades off", "", lambda: self.fades_off(states))
            intents += self._isolated("release", "", lambda: self.release(states, sbank, cash, now))  # A1
            intents += self._isolated("no-exit sales", "", lambda: self.noexit_sales(states, now))  # morning item 4
            self._noexit_old_hb = self._isolated_map("no-exit stock held 24 h+", lambda: self.noexit_old(states, now))  # item 5d
            self._ladder_old_hb = self._isolated_map("ladder lots 12 h+", lambda: self.ladder_old(states, now))  # 17:2x item 2
            self._ticket_hb = self._isolated_map("ticket book", lambda: self.ticket_book(states))  # 21:5x item A7
            intents += self._isolated("order sales", "", lambda: self.order_sales(states, now))  # evening item 6
            intents += self._isolated("bank gains", "", lambda: self.bank_gains(states, now))  # night item 8
            intents += self._isolated("bank runners", "", lambda: self.bank_runners(states, now))  # 10-04 add-on T2
            intents += self._isolated("touch layer", "", lambda: self.touch_layer(states, capb, now))  # afternoon 1
            if self.cfg.unwind.exit_handover and self.__dict__.get("_handover"):  # 10-05 11:15 item 9
                intents = self._isolated_list("hand-over", lambda: self.handover_trim(intents, states), intents)
            intents += self._isolated("floor bids", "", lambda: self.floor_bids(states, capb, now))  # 10-04 add-on T1
            intents += self._isolated("third floor", "", lambda: self.floor3(states, capb, now))  # 10-05 evening B8
            intents += self._isolated("mid catcher", "", lambda: self.mid_catcher(states, capb, cash, now))  # 10-05 item 6
            pend_c = list(intents)  # (10-05 11:15 item 8c: the quotes this loop's other plays place count as own orders)
            intents += self._isolated("coverage", "", lambda: self.coverage(states, capb, cash, now, pend_c))  # item 8
            pend_s = list(intents)  # (10-05 21:4x item A2: the other plays' quotes of this loop count as own orders)
            intents += self._isolated("standing ladder", "", lambda: self.standing_ladder(states, capb, cash, now, pend_s))
            intents += self._isolated("news", "", lambda: self.news(states, capb, cash, now))  # night item 6
            intents += self._isolated("swept takes", "", lambda: self.swept_takes(states, cash, now))  # item 4
            intents += self._isolated("flow takes", "", lambda: self.flow_takes(states, capb, cash, now))  # 3h step 4
            intents += self._isolated("lottery", "", lambda: self._lottery(states, cash, live))  # 10-01 17:50 D8
            # 10-03 night item 6: while a Kalshi move is in force in a market, no new order of ours on its wrong side
            ng_ = self.__dict__.get("_news_guard") or {}
            if ng_:
                from . import news as _nw

                intents = [i for i in intents if not (i.kind == "quote" and i.exchange_id in ng_ and i.price is not None
                                                      and i.side in ("bid", "ask") and not _nw.guard_ok(
                                                          i.side, i.price, ng_[i.exchange_id][0], ng_[i.exchange_id][1],
                                                          ng_[i.exchange_id][2]))]
            # 10-03 night item 8: no new order where a bank-gains sale (or the cancels ahead of it) goes this loop that the
            # sale would meet
            bb_ = self.__dict__.get("_bank_block") or {}
            if bb_:
                intents = [i for i in intents if not (i.kind == "quote" and i.exchange_id in bb_ and i.price is not None and (
                    (i.side == "bid" and i.price >= bb_[i.exchange_id][1] - 1e-9) if bb_[i.exchange_id][0]
                    else (i.side == "ask" and i.price <= 1.0 - bb_[i.exchange_id][1] + 1e-9)))]
            # 10-03 afternoon item 5: a race whose Kalshi price moved 5+ pts within the hour - no fast-book orders there
            # for 30 min (its quotes dropped, its resting ones cancelled at once)
            kp = self.kalshi_pause(states, now)
            if kp:
                fp = ("catcher:wall-c", "catcher:wall-r", "touch:", "unwind:cheap")
                intents = [i for i in intents if not (i.exchange_id in kp and i.kind in ("quote", "take")
                                                      and (i.strategy or "").startswith(fp))]
                for ms in states.values():
                    if ms.exchange_id not in kp:
                        continue
                    old = [o.order_id for o in ms.open_orders if o.open and (m := ms.quote_meta.get(o.order_id)) is not None
                           and m.strategy.startswith(fp)]
                    if old:
                        intents.append(Intent(strategy="risk:kalshi-move", market_id=ms.market_id, exchange_id=ms.exchange_id,
                                              fv=ms.fv.fv, kind="cancel", cancel_order_ids=old,
                                              priority=PRIORITY_URGENT_CANCEL,
                                              reason="Kalshi moved 5+ pts in this race within the hour: fast-book orders off "
                                                     "for 30 min (afternoon item 5)"))
        # 10-05 evening orders B1: the cash reserve holds the cheap side's and the ladder's new bids (before the admission
        # rule, so a held entry does not step an exit aside)
        intents = self._isolated_list("cash reserve", lambda: self.cash_reserve(intents, states, cash, now), intents)
        intents = self._isolated_list("admission", lambda: self.admission(intents, states, cash, now), intents)
        intents = self._isolated_list("no-bid markets", lambda: self.no_bid_markets(intents), intents)
        intents = self._isolated_list("cheap gate", lambda: self.cheap_gate(intents, states, now), intents)
        intents = self._isolated_list("NO-side floor", lambda: self.no_floor(intents, states, now), intents)  # B10
        intents = self._isolated_list("ticket gate", lambda: self.ticket_gate(intents, states), intents)  # A7
        intents = self._isolated_list("hold gate", lambda: self.hold_gate(intents, states, now), intents)  # 21:1x A3
        intents += self._isolated("hold walls", "", lambda: self.hold_walls(states, now, cash=cash))  # 10-12 210/210a: outside every gate
        if self.cfg.is_election_night and self.cfg.election_night.call_bids_on:  # 10-05 22:2x A13: the call-to-bid path
            intents += self._isolated("call bids", "", lambda: self.call_bids(states, capb, cash, now))
        self._off_hb = None
        if self.cfg.catcher.floor_ladders_off:  # 10-06 12:2x (deploy 195): their resting orders go, a few a loop, last
            pend_o = list(intents)
            intents += self._isolated("floor and ladders off", "", lambda: self.off_cancels(states, pend_o, now))
        return intents

    def no_floor_refuses(self, ms: MarketState, yes_px: float, now: float) -> bool:
        """10-05 evening orders B10 (catcher.cheap_no_kalshi_pts): a NO entry of the cheap side - a YES offer at yes_px, NO
        bought at 1 - yes_px - is refused when that NO price is more than cheap_no_kalshi_pts over Kalshi's NO price (1 -
        Kalshi's YES mid, Engine.kalshi_now), or when there is no fresh Kalshi price to test it against. Each refusal is
        logged once a market every 30 minutes and counted for the heartbeat (no_floor)."""
        c = self.cfg.catcher
        k = self.kalshi_now(ms) if (ms.fv is not None and not ms.fv.stale) else None
        if k is not None and (1.0 - yes_px) - (1.0 - k) <= c.cheap_no_kalshi_pts / 100.0 + 1e-9:
            return False
        hb = self.__dict__.setdefault("_no_floor_hb", {"at": now, "refused": {}})
        if hb.get("at") != now:
            hb.clear()
            hb.update(at=now, refused={})
        hb["refused"][ms.exchange_id] = hb["refused"].get(ms.exchange_id, 0) + 1
        said = self.__dict__.setdefault("_no_floor_said", {})
        if now - float(said.get(ms.exchange_id, 0.0)) >= 1800.0:
            said[ms.exchange_id] = now
            why = ("no fresh Kalshi price" if k is None else
                   f"{100.0 * ((1.0 - yes_px) - (1.0 - k)):.1f} pts over Kalshi's NO {1.0 - k:.3f}")
            self.store.log("INFO", f"cheap side NO floor (B10): {ms.exchange_id} a NO entry at {1.0 - yes_px:.3f} is left off - "
                                   f"{why} (the floor: {c.cheap_no_kalshi_pts:g} pts)", exchange=ms.exchange_id)
        return True

    def exit_first(self, states: dict[str, MarketState], now: float, wbook: dict[str, dict]) -> dict[str, str]:
        """10-09 11:3x orders A66 (catcher.exit_precedence): the market sides whose held stock an exit of the dead-cash rule
        (193: this loop's Engine.dead_cash) or of B7 (this loop's Engine.workout_book) has taken -> {exchange: 'YES'|'NO'}.
        Each stays closed to the standing ladder's and coverage's entries until the position there is flat or held on the
        other side (kv 'exit_first'; each closing and opening logged). Off: {} (the state cleared)."""
        st = self.__dict__.get("_exit_first_st")
        if st is None:
            try:
                row = self.store.one("SELECT value FROM kv WHERE key='exit_first'")
                st = json.loads(row["value"]) if row and row["value"] else {}
            except Exception:  # noqa: BLE001 - no reading: none closed yet
                st = {}
            self._exit_first_st = st
        changed = False
        if not self.cfg.catcher.exit_precedence:
            if st:
                st.clear()
                changed = True
        else:
            by_ex = {ms.exchange_id: ms for ms in states.values()}
            dmk = self._dead_state().get("mk") or {}
            takers = ([(ex, "the dead-cash rule's (193)", (dmk.get(ex) or {}).get("side"))
                       for ex in (self.__dict__.get("_dead_cash") or {})]
                      + [(ex, "B7's work-out", (d or {}).get("side")) for ex, d in (wbook or {}).items()])
            for ex, by, sd in takers:
                ms = by_ex.get(ex)
                pos = float(ms.position or 0.0) if ms is not None else 0.0
                if ex in st or sd not in ("YES", "NO") or abs(pos) < 0.5 or (pos > 0) != (sd == "YES"):
                    continue  # (already closed, or not a side held now)
                st[ex] = {"side": sd, "since": now, "by": by}
                changed = True
                self.store.log("INFO", f"exit precedence (A66): {ex} {sd} closed to the standing ladder's and coverage's entries - "
                                       f"{by} exit takes it; open again when the position is flat", exchange=ex)
            for ex in list(st):
                ms = by_ex.get(ex)
                if ms is None:
                    continue  # (not in this loop's markets: kept)
                pos = float(ms.position or 0.0)
                if abs(pos) < 0.5 or (pos > 0) != (st[ex]["side"] == "YES"):
                    sd = st.pop(ex)["side"]
                    changed = True
                    self.store.log("INFO", f"exit precedence (A66): {ex} {sd} open again - the position is "
                                           f"{'flat' if abs(pos) < 0.5 else 'held on the other side'}", exchange=ex)
        if changed:
            try:
                self.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('exit_first', ?, ?)",
                                   (json.dumps(st), now))
            except Exception as e:  # noqa: BLE001 - kept in memory
                log.warning("exit precedence state: %s", e)
        return {ex: str(v["side"]) for ex, v in st.items()}

    def _workout_state(self) -> dict:
        st = self.__dict__.get("_workout_st")
        if st is None:
            try:
                row = self.store.one("SELECT value FROM kv WHERE key='workout'")
                st = json.loads(row["value"]) if row and row["value"] else {}
            except Exception:  # noqa: BLE001 - no reading: a fresh start
                st = {}
            st.setdefault("quiet", {})
            st.setdefault("mk", {})
            self._workout_st = st
        return st

    def workout_book(self, states: dict[str, MarketState], now: float) -> dict[str, dict]:
        """10-05 evening orders B7: the cheap side's stock catcher.workout_age_h+ hours old (open lots of catcher:wall-c* or
        floor:* origin, on the side the position holds, at most the shares held) in the markets where the cheap side has
        planned no bid on that contract for workout_quiet_s (Engine._cheap_bids_now of the loops before), the markets
        with fixed exits aside - the strategist's (1000) and the dump markets' (177's three exits a fill) -> {exchange:
        {"side", "q"}}. Before the first catcher pass of a process: nothing."""
        c = self.cfg.catcher
        bids = self.__dict__.get("_cheap_bids_now")
        st = self._workout_state()
        if bids is None:
            return {}
        quiet = st["quiet"]
        fx = {str(k) for k in (self.cfg.unwind.fixed_exits or {})}
        fx |= {str(k) for k in (self._isolated_map("dump exit levels", lambda: self.dump_exit_levels(states, now)) or {})}
        rows = self.store.query("SELECT exchange_id, side, SUM(q_now) q FROM lot_ledger WHERE gone_at IS NULL AND opened_at <= ? AND "
                                "(origin LIKE 'catcher:wall-c%' OR origin LIKE 'floor:%') GROUP BY exchange_id, side",
                                (now - c.workout_age_h * 3600.0,))
        by_ex = {ms.exchange_id: ms for ms in states.values()}
        out: dict[str, dict] = {}
        seen: set[str] = set()
        for r in rows:
            ex, sd, q = str(r["exchange_id"]), str(r["side"]), float(r["q"] or 0.0)
            ms = by_ex.get(ex)
            if ms is None or ex in fx or ms.status != "open":
                continue
            held = max(0.0, float(ms.position or 0.0) if sd == "YES" else -float(ms.position or 0.0))
            q = min(q, held)
            if q < max(1.0, float(self.cfg.risk.min_order_qty)):
                continue
            key = f"{ex}:{sd}"
            seen.add(key)
            if (ex, sd) in bids:
                quiet.pop(key, None)
                continue
            if key not in quiet:  # (10-06 11:1x A16: the market's own clock, not the process's)
                quiet[key] = self._workout_quiet_seed(ex, sd, now)
            since = float(quiet[key])
            if now - since >= c.workout_quiet_s - 1e-6:
                out[ex] = {"side": sd, "q": int(q), "quiet_since": since}
        for key in [k for k in quiet if k not in seen]:
            quiet.pop(key)
        return out

    def _workout_quiet_seed(self, ex: str, sd: str, now: float) -> float:
        """10-06 11:1x orders A16: when the work-out book first meets a contract, its quiet clock starts at the cheap side's
        last bid on that contract in the order snapshots (catcher:wall-c* - a YES bid for YES, a YES offer for NO) within
        catcher.workout_quiet_s, or workout_quiet_s ago when none rested in that time. Before, it started with the
        process: no work-out exit in the first 30 minutes after a restart, and none inside a 30-minute replay."""
        c = self.cfg.catcher
        try:
            r = self.store.one("SELECT MAX(ts) AS t FROM order_snapshots WHERE exchange_id=? AND side=? AND strategy LIKE "
                               "'catcher:wall-c%' AND ts <= ? AND ts > ?",
                               (ex, "bid" if sd == "YES" else "ask", now, now - c.workout_quiet_s))
            last = r["t"] if r is not None else None
        except Exception:  # noqa: BLE001 - no snapshots: quiet for the whole interval
            last = None
        return float(last) if last is not None else now - c.workout_quiet_s

    def workout(self, states: dict[str, MarketState], now: float, book: dict[str, dict]) -> list[Intent]:
        """10-05 evening orders B7, work-out exits: in each market of Engine.workout_book its old shares rest three exits, a
        third each, catcher.workout_pts points better for us than the current bid - YES held: YES asks over the best bid;
        NO held: YES bids under the best ask (NO sold over its bid, 1 - the ask) - never crossing the others' book; the
        prices are set from the bid of the moment and re-set every workout_reset_h hours (kv 'workout'). A resting one is
        kept while its price stands and its size is within 500 shares or 5% (deploy 176's rule). Orders unwind:workout<k>@
        <price>; where a market leaves the book (its stock sold, or the cheap side bids there again) or the switch is off,
        its work-out orders go."""
        c = self.cfg.catcher
        out: list[Intent] = []
        st = self._workout_state()
        mk = st["mk"]
        changed = False
        by_ex = {ms.exchange_id: ms for ms in states.values()}
        min_q = max(1, int(self.cfg.risk.min_order_qty))
        for ms in states.values():  # (orders of markets that left the book, or the switch off)
            mine = [od for od in ms.open_orders if od.open and (m := ms.quote_meta.get(od.order_id)) is not None
                    and m.strategy.startswith("unwind:workout")]
            d = book.get(ms.exchange_id) if c.workout_on else None
            if mine and (d is None or any((od.is_yes_bid == (d["side"] == "YES")) for od in mine)):
                gone = mine if d is None else [od for od in mine if od.is_yes_bid == (d["side"] == "YES")]
                out.append(Intent(strategy="unwind:workout-cancel", market_id=ms.market_id, exchange_id=ms.exchange_id,
                                  fv=ms.fv.fv, kind="cancel", cancel_order_ids=[od.order_id for od in gone],
                                  priority=PRIORITY_CANCEL, reason="work-out exits (B7): the market left the work-out book or "
                                                                   "its side changed"))
        for ex in [k for k in mk if k not in book]:
            mk.pop(ex)
            changed = True
        if not c.workout_on:
            if changed:
                self._workout_save(st, now)
            self._workout_hb = None
            return out
        hb: dict[str, dict] = {}

        def hhmm(ts: float) -> str:
            from datetime import datetime as _dtm
            from zoneinfo import ZoneInfo as _ZI

            return _dtm.fromtimestamp(ts, _ZI("America/Chicago")).strftime("%H:%M")

        for ex, d in sorted(book.items()):
            ms = by_ex.get(ex)
            o = ms.others if ms is not None else None
            if ms is None or o is None:
                continue
            yes = d["side"] == "YES"
            cur = mk.get(ex)
            if cur is None or cur.get("side") != d["side"] or now - float(cur.get("set_at") or 0.0) >= c.workout_reset_h * 3600.0:
                ref = o.best_bid if yes else o.best_ask
                if ref is None:
                    continue
                lv = [round(ask_price(round(ref + p / 100.0, 6)), 3) if yes else round(bid_price(round(ref - p / 100.0, 6)), 3)
                      for p in c.workout_pts]
                cur = {"side": d["side"], "set_at": now, "ref": ref, "levels": lv}
                mk[ex] = cur
                changed = True
                self.store.log("INFO", f"work-out exits (B7): {ex} {d['q']:,} {d['side']} {c.workout_age_h:g}+ h old, the cheap side "
                                       f"no longer bids there - a third each at {', '.join(f'{x:.3f}' for x in lv)} (YES "
                                       f"{'asks over the bid' if yes else 'bids under the ask'} {ref:.3f}; re-set every "
                                       f"{c.workout_reset_h:g} h)", exchange=ex)
            q = int(d["q"])
            sizes = [q // 3, q // 3, q - 2 * (q // 3)]
            mine = [od for od in ms.open_orders if od.open and (m := ms.quote_meta.get(od.order_id)) is not None
                    and m.strategy.startswith("unwind:workout")]
            hb[ex] = {"side": d["side"], "q": q, "levels": cur["levels"], "set_at": cur["set_at"], "ref": cur["ref"]}
            fl_pts = float(c.workout_floor_pts or 0.0)
            floor_px = f_k = None
            if fl_pts > 0:  # 10-08 A44: never under Kalshi - fl_pts in the contract held's terms
                f_k = (float(ms.fv.fv) if (ms.fv is not None and ms.fv.has_fv and not ms.fv.stale and ms.fv.fv is not None)
                       else None)
                if f_k is None:
                    hb[ex]["floor"] = None
                    said = self.__dict__.setdefault("_workout_nofv_said", {})
                    if now - float(said.get(ex, 0.0)) >= 1800.0:
                        said[ex] = now
                        self.store.log("INFO", f"work-out exits (B7): {ex} no Kalshi price to floor them at - they wait, the "
                                               f"resting ones stay (A44)", exchange=ex)
                    continue
                floor_px = (ask_price(round(f_k - fl_pts / 100.0, 6)) if yes
                            else bid_price(round(f_k + fl_pts / 100.0, 6)))
                hb[ex]["floor"] = floor_px
            # (10-06 11:1x A16: where the work-out takes the whole position, the generic cheap close that rested for it goes -
            # the unwind strategy sees no shares left there and never cancels it, and the resting-sells cap (A3) then cut the
            # new work-out exits instead: 1054 and 1071 on 10-06 at 02:01, no work-out order sent)
            if abs(float(ms.position or 0.0)) - q < min_q:
                gen = [od.order_id for od in ms.open_orders if od.open and (m := ms.quote_meta.get(od.order_id)) is not None
                       and m.strategy.startswith("unwind:cheap") and od.is_yes_bid != yes]
                if gen:
                    out.append(Intent(strategy="unwind:workout-cancel", market_id=ms.market_id, exchange_id=ex, fv=ms.fv.fv,
                                      kind="cancel", cancel_order_ids=gen, priority=PRIORITY_CANCEL,
                                      reason="work-out exits (B7): they take the whole position - its generic cheap close goes"))
            for k, (px, qk) in enumerate(zip(cur["levels"], sizes), start=1):
                if yes and o.best_bid is not None:
                    px = max(px, round(o.best_bid + TICK, 3))  # (never crossing the book: one tick off it, a better price)
                elif not yes and o.best_ask is not None:
                    px = min(px, round(o.best_ask - TICK, 3))
                floored = False
                if floor_px is not None:  # (A44: the floor binds - no YES ask under it, no YES bid over it)
                    floored = (px < floor_px - 1e-9) if yes else (px > floor_px + 1e-9)
                    px = max(px, floor_px) if yes else min(px, floor_px)
                px = round(px, 3)
                have = [od for od in mine if ms.quote_meta[od.order_id].strategy.startswith(f"unwind:workout{k}@")]
                if not (0.005 - 1e-9 <= px <= 0.995 + 1e-9) or qk < min_q:
                    if have:
                        out.append(Intent(strategy="unwind:workout-cancel", market_id=ms.market_id, exchange_id=ex, fv=ms.fv.fv,
                                          kind="cancel", cancel_order_ids=[od.order_id for od in have], priority=PRIORITY_CANCEL,
                                          reason="work-out exits (B7): no price or size for this third"))
                    continue
                keep = next((od for od in have if od.yes_price is not None and abs(od.yes_price - px) < 1e-9
                             and abs(od.quantity - qk) <= max(500.0, 0.05 * qk)), None)
                if keep is not None and len(have) == 1:
                    continue
                out.append(Intent(strategy=f"unwind:workout{k}@{px:.3f}", market_id=ms.market_id, exchange_id=ex, fv=ms.fv.fv,
                                  fv_detail=ms.fv.as_dict(), book=book_summary(ms.book), kind="quote",
                                  side="ask" if yes else "bid", price=px, qty=qk, ttl_s=0.0, priority=PRIORITY_QUOTE - 1,
                                  cancel_order_ids=[od.order_id for od in have],
                                  reason=(f"work-out exit (B7) {k} of 3: {qk:,} {d['side']} at {px:.3f} - {c.workout_pts[k - 1]:g} "
                                          f"pts better for us than the {'bid' if yes else 'ask'} of {hhmm(cur['set_at'])} CT ({cur['ref']:.3f})"
                                          + (f"; floored at Kalshi {f_k:.3f} {'-' if yes else '+'} {fl_pts:g} pt (A44)" if floored
                                             else ""))))
        if changed or now - float(self.__dict__.get("_workout_saved_at", 0.0)) >= 300.0:  # (the quiet clocks too)
            self._workout_save(st, now)
            self._workout_saved_at = now
        self._workout_hb = hb
        return out

    # ------------------------------------------------------------------ 10-05 evening B8: the third floor level
    def floor3_list(self, now: float) -> dict[str, dict]:
        """10-05 evening orders B8: the markets with catcher.floor3_dumps+ dumps of floor3_min_shares+ shares of the cheap
        contract reaching under floor3_under in the last floor3_hours (Engine.market_sweeps over the tape: a YES dump in a
        long shot; a YES buy past 1 - floor3_under in a near-certain market, its NO dumped) -> {exchange: {"side",
        "n", "low", "px"}}: the lowest price those dumps reached (the cheap contract's) and the bid one tick over it.
        Recomputed every floor3_every_s and kept in kv 'floor3' (logged when it changes)."""
        c = self.cfg.catcher
        st = self.__dict__.get("_floor3_st")
        if st is None:
            try:
                row = self.store.one("SELECT value FROM kv WHERE key='floor3'")
                st = json.loads(row["value"]) if row and row["value"] else {}
            except Exception:  # noqa: BLE001
                st = {}
            self._floor3_st = st
        if st.get("at") and now - float(st["at"]) < c.floor3_every_s and isinstance(st.get("markets"), dict):
            return st["markets"]
        u = float(c.floor3_under)
        rows = self.store.query("SELECT exchange_id, ts, price, size FROM t_trades WHERE ts > ? AND ts <= ? AND (price < ? OR "
                                "price > ?) ORDER BY exchange_id, ts, trade_id",
                                (now - c.floor3_hours * 3600.0, now, 2.0 * u, 1.0 - 2.0 * u))
        prints: dict[str, list] = defaultdict(list)
        for r in rows:
            prints[str(r["exchange_id"])].append((float(r["ts"]), float(r["price"]), float(r["size"] or 0.0)))
        found: dict[str, dict] = {}
        for ex, pr in prints.items():
            by_sd: dict[str, list[float]] = {"YES": [], "NO": []}
            for _t, reached, sz, d in self.market_sweeps(ex, pr):
                if sz < c.floor3_min_shares:
                    continue
                if d < 0 and reached < u - 1e-9:
                    by_sd["YES"].append(reached)
                elif d > 0 and reached > 1.0 - u + 1e-9:
                    by_sd["NO"].append(1.0 - reached)
            sd = max(("YES", "NO"), key=lambda s: len(by_sd[s]))
            if len(by_sd[sd]) >= c.floor3_dumps:
                low = round(min(by_sd[sd]), 3)
                found[ex] = {"side": sd, "n": len(by_sd[sd]), "low": low, "px": round(low + TICK, 3)}
        old = st.get("markets")
        st = {"at": now, "markets": found}
        self._floor3_st = st
        try:
            self.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('floor3', ?, ?)", (json.dumps(st), now))
        except Exception as e:  # noqa: BLE001
            log.warning("third floor list: %s", e)
        if old != found:
            self.store.log("INFO", f"third floor (B8): {len(found)} markets with {c.floor3_dumps}+ dumps of "
                                   f"{c.floor3_min_shares:,.0f}+ shares under {u:.2f} in {c.floor3_hours:g} h - "
                                   + ("; ".join(f"{ex} {d['side']} {d['n']} dumps, low {d['low']:.3f}, bid {d['px']:.3f}"
                                                for ex, d in sorted(found.items())) or "none"))
        return found

    def _pre_dump_bid(self, ex: str, side: str, ts: float) -> float | None:
        """B8: the cheap contract's best bid stored just before a fill (YES: the best bid; NO: 1 - the best ask)."""
        cache = self.__dict__.setdefault("_pre_dump_c", {})
        key = (ex, side, ts)
        if key not in cache:
            r = self.store.one("SELECT best_bid, best_ask FROM t_book_top WHERE exchange_id=? AND ts < ? ORDER BY ts DESC LIMIT 1",
                               (ex, ts - 1.0))
            v = None
            if r is not None:
                v = (float(r["best_bid"]) if r["best_bid"] is not None else None) if side == "YES" else \
                    (1.0 - float(r["best_ask"]) if r["best_ask"] is not None else None)
            cache[key] = v
        return cache[key]

    def floor3_book(self, states: dict[str, MarketState], now: float) -> dict:
        """B8: the third floor's own stock - its entry fills (fill_edges rule floor3:*) matched first in, first out by its
        exit fills (unwind:floor3x*), what remains capped at the shares of that contract held now (the oldest leave first)
        -> {"q": {exchange: signed shares}, "stock": {(exchange, side): [[ts, shares, cost a share, pre-dump bid], ...]}}."""
        cache = self.__dict__.get("_floor3_book_c")
        if cache is not None and cache[0] == now:
            return cache[1]
        lots: dict[tuple[str, str], list[list]] = defaultdict(list)
        try:
            rows = self.store.query("SELECT ts, exchange_id, side, price, qty, rule FROM fill_edges WHERE rule LIKE 'floor3:%' OR "
                                    "rule LIKE 'unwind:floor3%' ORDER BY ts")
        except Exception as e:  # noqa: BLE001 - no reading: no stock of its own (the generic closes keep it)
            log.warning("third floor book: %s", e)
            rows = []
        for r in rows:
            rule, ex = str(r["rule"]), str(r["exchange_id"])
            ts, q, px = float(r["ts"]), float(r["qty"] or 0.0), float(r["price"])
            if rule.startswith("floor3:"):
                yes = rule.startswith("floor3:b")
                sd = "YES" if yes else "NO"
                lots[(ex, sd)].append([ts, q, px if yes else 1.0 - px, self._pre_dump_bid(ex, sd, ts)])
                continue
            sd = "YES" if str(r["side"]) == "sell" else "NO"
            left = q
            for lot in lots[(ex, sd)]:
                if left <= 1e-9:
                    break
                take = min(lot[1], left)
                lot[1] -= take
                left -= take
            lots[(ex, sd)] = [x for x in lots[(ex, sd)] if x[1] > 1e-9]
        by_ex = {ms.exchange_id: ms for ms in states.values()}
        qmap: dict[str, float] = {}
        stock: dict[tuple[str, str], list[list]] = {}
        for (ex, sd), ls in lots.items():
            ms = by_ex.get(ex)
            pos = float(ms.position or 0.0) if ms is not None else 0.0
            held = max(0.0, pos if sd == "YES" else -pos)
            over = max(0.0, sum(x[1] for x in ls) - held)
            for x in ls:  # (the oldest first: what other closes took)
                if over <= 1e-9:
                    break
                take = min(x[1], over)
                x[1] -= take
                over -= take
            ls = [x for x in ls if x[1] > 1e-9]
            if ls:
                stock[(ex, sd)] = ls
                qmap[ex] = qmap.get(ex, 0.0) + (sum(x[1] for x in ls) * (1.0 if sd == "YES" else -1.0))
        out = {"q": qmap, "stock": stock}
        self._floor3_book_c = (now, out)
        return out

    def floor3(self, states: dict[str, MarketState], bankroll: float, now: float) -> list[Intent]:
        """10-05 evening orders B8, the third floor level (catcher.floor3_on): in each market of Engine.floor3_list a bid one
        tick over the lowest price the dumps reached (floor3:b<price> a YES bid; floor3:a<price> a YES offer, NO bought),
        its stock plus the bid at most floor3_pct of the bankroll at bid; none where it would cross the others' book or
        where we hold the other contract. Its stock (Engine.floor3_book) exits in halves at one and two ticks under the
        best bid from before the dump that filled it (unwind:floor3x@<price>, the cheap contract's price), never crossing
        the book. Off: every order of the play is cancelled and its stock goes back to the generic closes."""
        c = self.cfg.catcher
        out: list[Intent] = []

        def mine(ms: MarketState, pre: str) -> list:
            return [od for od in ms.open_orders if od.open and od.yes_price is not None
                    and (m := ms.quote_meta.get(od.order_id)) is not None and m.strategy.startswith(pre)]

        def cancel(ms: MarketState, orders: list, why: str) -> None:
            if orders:
                out.append(Intent(strategy="floor3:cancel", market_id=ms.market_id, exchange_id=ms.exchange_id, fv=ms.fv.fv,
                                  kind="cancel", cancel_order_ids=[od.order_id for od in orders], priority=PRIORITY_CANCEL,
                                  reason=f"third floor (B8): {why}"))

        if not c.floor3_on:
            for ms in states.values():
                cancel(ms, mine(ms, "floor3:") + mine(ms, "unwind:floor3x"), "off - its orders go, its stock takes the generic "
                                                                            "closes")
            self._floor3_hb = None
            return out
        lst = self.floor3_list(now)
        book = self.floor3_book(states, now)
        bank = max(0.0, bankroll)
        cap = bank * c.floor3_pct / 100.0
        min_q = max(1, int(self.cfg.risk.min_order_qty))
        new_left = max(0, int(c.floor3_new_per_loop))
        hb: dict[str, dict] = {}
        for ms in states.values():
            ex = ms.exchange_id
            o = ms.others
            # its stock's exits: half one tick, half two ticks under the cheap contract's best bid from before the dump
            for sd in ("YES", "NO"):
                ls = book["stock"].get((ex, sd)) or []
                yes_s = sd == "YES"
                have_x = [od for od in mine(ms, "unwind:floor3x") if od.is_yes_bid != yes_s]
                want: dict[float, int] = defaultdict(int)
                for _ts, q, cpx, pre in ls:
                    ref = pre if pre is not None else cpx + 3 * TICK  # (no stored book before the fill: two ticks over cost)
                    h1 = int(q // 2)
                    want[round(ref - TICK, 3)] += h1
                    want[round(ref - 2 * TICK, 3)] += int(q) - h1
                tagged: dict[float, list] = defaultdict(list)
                for od in have_x:
                    try:
                        p_t = round(float(ms.quote_meta[od.order_id].strategy.split("@")[1]), 3)
                    except (IndexError, ValueError):
                        p_t = None
                    tagged[p_t].append(od)
                for p_t in [k for k in tagged if k not in want]:
                    cancel(ms, tagged.pop(p_t), "its stock is gone or its exit moved")
                for p_c, wq in sorted(want.items()):
                    if wq < min_q or ms.status != "open":
                        continue
                    yp = p_c if yes_s else 1.0 - p_c
                    if o is not None:  # (never crossing the others' book: one tick off it, a better price)
                        if yes_s and o.best_bid is not None and yp <= o.best_bid + 1e-9:
                            yp = o.best_bid + TICK
                        elif not yes_s and o.best_ask is not None and yp >= o.best_ask - 1e-9:
                            yp = o.best_ask - TICK
                    yp = round(yp, 3)
                    if not (0.005 - 1e-9 <= yp <= 0.995 + 1e-9):
                        continue
                    have = tagged.get(p_c, [])
                    if len(have) == 1 and abs(have[0].yes_price - yp) < 1e-9 and abs(have[0].quantity - wq) <= max(1.0, 0.05 * wq):
                        continue
                    out.append(Intent(strategy=f"unwind:floor3x@{p_c:.3f}", market_id=ms.market_id, exchange_id=ex, fv=ms.fv.fv,
                                      fv_detail=ms.fv.as_dict(), book=book_summary(ms.book), kind="quote",
                                      side="ask" if yes_s else "bid", price=yp, qty=wq, ttl_s=0.0, priority=PRIORITY_QUOTE - 1,
                                      cancel_order_ids=[od.order_id for od in have],
                                      reason=(f"third floor exit (B8): {wq:,} {sd} at {p_c:.3f}, one or two ticks under the best "
                                              f"bid from before the dump that filled it")))
                if ls:
                    hb.setdefault(ex, {})["stock"] = [sd, round(sum(x[1] for x in ls)), round(sum(x[1] * x[2] for x in ls), 2),
                                                      {f"{k:.3f}": v for k, v in sorted(want.items())}]
            # the entry
            ents = mine(ms, "floor3:")
            d = lst.get(ex)
            if d is None or ms.status != "open":
                cancel(ms, ents, "not on its list now" if d is None else f"market {ms.status}")
                continue
            yes = d["side"] == "YES"
            px_c = float(d["px"])
            yp = round(px_c if yes else 1.0 - px_c, 3)
            pos = float(ms.position or 0.0)
            why = None
            if o is not None and ((yes and o.best_ask is not None and yp >= o.best_ask - 1e-9)
                                  or (not yes and o.best_bid is not None and yp <= o.best_bid + 1e-9)):
                why = "it would cross the others' book"
            elif (yes and pos < -1e-9) or (not yes and pos > 1e-9):
                why = "we hold the other contract here"
            st_cost = sum(x[1] * x[2] for x in (book["stock"].get((ex, d["side"])) or []))
            q = int(max(0.0, cap - st_cost) / max(px_c, 0.005) + 1e-6) if why is None else 0
            hb.setdefault(ex, {})["bid"] = [d["side"], px_c, q, d["n"], d["low"]] + ([why] if why else [])
            if q < min_q or q * px_c < 25.0:
                cancel(ms, ents, why or f"its stock at its {c.floor3_pct:g}% of bankroll")
                continue
            if len(ents) == 1 and abs(ents[0].yes_price - yp) < 1e-9 and abs(ents[0].quantity - q) <= 0.10 * q:
                continue
            if new_left <= 0:
                continue
            new_left -= 1
            out.append(Intent(strategy=f"floor3:{'b' if yes else 'a'}{yp:.3f}", market_id=ms.market_id, exchange_id=ex,
                              fv=ms.fv.fv, fv_detail=ms.fv.as_dict(), book=book_summary(ms.book), kind="quote",
                              side="bid" if yes else "ask", price=yp, qty=q, ttl_s=0.0, priority=PRIORITY_QUOTE + 1,
                              cancel_order_ids=[od.order_id for od in ents],
                              reason=(f"third floor (B8): {d['side']} at {px_c:.3f}, one tick over the lowest price ({d['low']:.3f}) "
                                      f"of {d['n']} dumps of {c.floor3_min_shares:,.0f}+ shares under {c.floor3_under:.2f} in "
                                      f"{c.floor3_hours:g} h; {q:,} sh = {q * px_c:,.0f} (its stock + bid at most "
                                      f"{c.floor3_pct:g}% of bankroll)")))
        self._floor3_hb = {"markets": len(lst), "by_market": hb}
        return out

    def _workout_save(self, st: dict, now: float) -> None:
        self._workout_st = st
        try:
            self.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('workout', ?, ?)", (json.dumps(st), now))
        except Exception as e:  # noqa: BLE001 - kept in memory
            log.warning("work-out state: %s", e)

    def no_floor(self, intents: list[Intent], states: dict[str, MarketState], now: float) -> list[Intent]:
        """10-05 evening orders B10, the safety net after the cheap side's own levels: no new NO entry of the cheap side's
        family (catcher:wall-ca*, floor:a*) over Kalshi's NO price + catcher.cheap_no_kalshi_pts reaches the executor."""
        c = self.cfg.catcher
        if c.cheap_no_kalshi_pts <= 0:
            return intents
        by_m = {ms.market_id: ms for ms in states.values()}
        out = []
        for i in intents:
            ms = by_m.get(i.market_id)
            if (i.kind in ("quote", "take") and i.side == "ask" and i.price is not None and ms is not None
                    and (i.strategy or "").startswith(("catcher:wall-ca", "catcher:wall-cqa", "floor:a"))
                    and self.no_floor_refuses(ms, float(i.price), now)):
                continue
            out.append(i)
        return out

    def handover_trim(self, intents: list[Intent], states: dict[str, MarketState]) -> list[Intent]:
        """10-05 11:15 orders item 9 (deploy 176), the hand-over: the stock's exit covers the ladder's young shares only
        until the ladder's own offer for them rests. Where the ladder places that offer in this very loop, the part of the
        stock's exit placed this loop that would only stand in for the same shares is not placed (no overlap, no order
        placed to be pulled a loop later). A stand-in already resting stays this loop beside the ladder's new offer (A3
        allows that many shares, Engine._handover) and steps back the loop after."""
        ho = self.__dict__.get("_handover") or {}
        if not ho:
            return intents
        by_ex = {ms.exchange_id: ms for ms in states.values()}
        tst = self.__dict__.get("_touch_stock_loop") or {}
        min_q = max(1, int(self.cfg.risk.min_order_qty))
        out = list(intents)
        gone = {oid for i in out for oid in (i.cancel_order_ids or [])}
        for ex in list(ho):
            ms = by_ex.get(ex)
            if ms is None or not ms.position:
                continue
            side = "ask" if ms.position > 0 else "bid"
            n_new = sum(float(i.qty or 0) for i in out if i.exchange_id == ex and i.kind == "quote" and i.side == side
                        and (i.strategy or "").startswith("touch:x"))
            if n_new < 1:
                continue
            young = float((tst.get((ex, "YES" if ms.position > 0 else "NO")) or {}).get("young", 0.0))
            old_stock = max(0.0, abs(float(ms.position)) - young)
            rest_unw = sum(float(od.quantity) for od in ms.open_orders if od.open and od.yes_price is not None
                           and ("bid" if od.is_yes_bid else "ask") == side and od.order_id not in gone
                           and (m_ := ms.quote_meta.get(od.order_id)) is not None and m_.strategy.startswith("unwind"))
            new_standin = max(0.0, float(ho[ex]) - max(0.0, rest_unw - old_stock))  # (the stand-in this loop would add)
            cut_left = min(n_new, new_standin)
            for i in [x for x in out if x.exchange_id == ex and x.kind == "quote" and x.side == side
                      and (x.strategy or "") == "unwind:cheap"]:
                if cut_left < 1:
                    break
                cut = min(cut_left, float(i.qty or 0))
                i.qty = int(float(i.qty or 0) - cut + 1e-6)
                cut_left -= cut
                ho[ex] = float(ho[ex]) - cut
                if i.qty < min_q:
                    out.remove(i)
                    if i.cancel_order_ids:
                        out.append(Intent(strategy=i.strategy, market_id=i.market_id, exchange_id=ex, fv=i.fv, kind="cancel",
                                          cancel_order_ids=list(i.cancel_order_ids), priority=PRIORITY_CANCEL,
                                          reason="hand-over (item 9): the ladder offers these shares itself this loop - the "
                                                 "stock's exit does not stand in for them"))
            if float(ho.get(ex, 0.0)) < 1.0:
                ho.pop(ex, None)
        return out

    def no_bid_markets(self, intents: list[Intent]) -> list[Intent]:
        """10-05 11:1x orders item 2 (catcher.no_bid_markets; "1077 stays; no new bids there"): in these markets no
        order that buys YES goes out - no bid of any play and no take on the bid side. Offers, closes and cancels pass;
        a re-size of a bid resting there is dropped whole, so that order stays as it is. Counted for the heartbeat."""
        nb = {str(x) for x in (self.cfg.catcher.no_bid_markets or [])}
        self._no_bid_hb = None
        if not nb:
            return intents
        out, dropped = [], defaultdict(int)
        for i in intents:
            if i.exchange_id in nb and i.kind in ("quote", "take") and i.side == "bid":
                dropped[i.exchange_id] += 1
                continue
            out.append(i)
        self._no_bid_hb = {"markets": sorted(nb), "dropped": dict(dropped)}
        return out

    def cheap_gain_list(self, states: dict[str, MarketState], now: float) -> dict:
        """10-05 17:2x orders item 5: the markets whose YES-side cheap lots (lot ledger, origin catcher:wall-c* or floor:*,
        opened since catcher.cheap_gain_since) show a gain, realized plus mark - a lot's closed shares at the average
        price of our selling fills in its life, what it still holds at the whole position's walk down the others' bids
        (research 14's method) -> {"markets": [...], "figures": {exchange: [cost, realized, mark]}}."""
        from .timeutil import parse_iso

        t0 = parse_iso(self.cfg.catcher.cheap_gain_since)
        if t0 is None:
            raise ValueError("catcher.cheap_gain_since is not set")
        t0s = t0.timestamp()
        lots = self.store.query("SELECT exchange_id, entry, opened_at, q_first, q_now, gone_at FROM lot_ledger WHERE side='YES' "
                                "AND opened_at >= ? AND (origin LIKE 'catcher:wall-c%' OR origin LIKE 'floor:%')", (t0s,))
        by_ex = {ms.exchange_id: ms for ms in states.values()}
        per: dict[str, list] = defaultdict(lambda: [0.0, 0.0, 0.0])
        sells: dict[str, list] = {}
        for r in lots:
            ex = str(r["exchange_id"])
            if ex not in sells:
                sells[ex] = [(float(x["ts"]), float(x["price"]), float(x["qty"] or 0.0)) for x in self.store.query(
                    "SELECT ts, price, qty FROM fill_edges WHERE exchange_id=? AND ts > ? AND side='sell'", (ex, t0s))]
            entry, op, q0 = float(r["entry"] or 0.0), float(r["opened_at"]), float(r["q_first"] or 0.0)
            left = 0.0 if r["gone_at"] is not None else float(r["q_now"] or 0.0)
            end = float(r["gone_at"]) if r["gone_at"] is not None else now
            ss = [(p, q) for t, p, q in sells[ex] if op < t <= end + 60.0]
            sq = sum(q for _, q in ss)
            cp = (sum(p * q for p, q in ss) / sq) if sq > 0 else entry
            ms = by_ex.get(ex)
            psh = self.bid_size_per_share(ms) if (ms is not None and float(ms.position or 0.0) > 0) else 0.0
            per[ex][0] += q0 * entry
            per[ex][1] += (q0 - left) * (cp - entry)
            per[ex][2] += left * (psh - entry)
        return {"markets": sorted(ex for ex, v in per.items() if v[1] + v[2] > 0),
                "figures": {ex: [round(v[0]), round(v[1]), round(v[2])] for ex, v in sorted(per.items())}}

    def cheap_allow_refresh(self, states: dict[str, MarketState], now: float) -> None:
        """10-05 17:2x item 5: the allowed list recomputed every catcher.cheap_gain_every_s (6 h), kept in kv 'cheap_allow'
        and logged. On an error the last list stands (catcher.cheap_yes_markets when there is none)."""
        c = self.cfg.catcher
        if not c.cheap_yes_gain:
            return
        st = self.__dict__.get("_cheap_allow_st")
        if st is None:
            try:
                row = self.store.one("SELECT value FROM kv WHERE key='cheap_allow'")
                st = json.loads(row["value"]) if row and row["value"] else {}
            except Exception:  # noqa: BLE001
                st = {}
            self._cheap_allow_st = st
        if st.get("at") and now - float(st["at"]) < c.cheap_gain_every_s:
            return
        try:
            g = self.cheap_gain_list(states, now)
        except Exception as e:  # noqa: BLE001
            self.store.log("ERROR", f"cheap side list (10-05 17:2x item 5) failed: {type(e).__name__}: {e} - the last list "
                                    "stands")
            st = dict(st, at=now)
            self._cheap_allow_st = st
            return
        old = st.get("markets")
        st = {"at": now, "since": c.cheap_gain_since, "markets": g["markets"], "figures": g["figures"]}
        self._cheap_allow_st = st
        self._cheap_allow_c = None
        self.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('cheap_allow', ?, ?)", (json.dumps(st), now))
        fig = "; ".join(f"{ex} {v[1] + v[2]:+,} on {v[0]:,}" for ex, v in g["figures"].items() if v[1] + v[2] > 0)
        self.store.log("WARN", f"cheap side list (10-05 17:2x item 5): YES bids only in {', '.join(g['markets']) or 'no market'} "
                               f"(YES-side cheap lots since {c.cheap_gain_since[:16]}: realized + mark over zero: {fig or 'none'}); "
                               f"was {', '.join(old) if old is not None else 'the configured ' + ', '.join(map(str, c.cheap_yes_markets))}; "
                               f"{len(g['figures'])} markets with such lots")

    def call_bids(self, states: dict[str, MarketState], bankroll: float, cash: float | None, now: float) -> list[Intent]:
        """10-05 22:2x orders item A13 (sigcup/callbids.py): the races the results process has at call level 4+ ->
        their losing side's openings cancelled, bids on the winner under Kalshi, the bids' stock offered at 0.97."""
        from . import callbids
        from .results import racemap

        en = self.cfg.election_night
        called = callbids.called_races(callbids.read_status(str(self.cfg.path(en.results_status))), en.call_bid_level)
        if not called:
            return []
        rm = self.__dict__.get("_racemap_c")
        if rm is None:
            rm = {k: dict(v.markets) for k, v in racemap.load().items()}
            self._racemap_c = rm
        kal = {ms.exchange_id: self.kalshi_now(ms) for ms in states.values()}
        held: dict[str, float] = {}
        try:  # the YES the call bids bought, by their fills (fill_edges 'call:e*'), less what their exits sold
            for r in self.store.query("SELECT exchange_id, side, qty, rule FROM fill_edges WHERE rule LIKE 'call:%'"):
                q = float(r["qty"] or 0.0) * (1 if str(r["side"]) == "buy" else -1)
                held[str(r["exchange_id"])] = held.get(str(r["exchange_id"]), 0.0) + q
        except Exception:  # noqa: BLE001
            held = {}
        out, said = callbids.plan_call_bids(called, rm, states, kal, bankroll or self.__dict__.get("_cap_bank", 0.0), cash, en,
                                            held, max(1, int(self.cfg.risk.min_order_qty)))
        key = tuple(sorted(called.items()))
        if key != self.__dict__.get("_call_bids_key"):
            self._call_bids_key = key
            self.store.log("WARN", "call-to-bid (10-05 22:2x A13): " + "; ".join(said[:12]), races=dict(called))
        return out

    def ticket_gate(self, intents: list[Intent], states: dict[str, MarketState]) -> list[Intent]:
        """10-05 21:5x orders item A7: in a ticket market (unwind.ticket_markets) the stock's only close is its ticket exit
        (Engine.fixed_exits: unwind:fixed*, or none). The generic closes the loop adds after it - the liquidation sweep,
        the monster ladders' closes, the no-exit and order sales, bank gains and runners, the release - are dropped, and
        such an order resting there is cancelled. The plays' own exits (the ladder's, the catcher's, coverage's, the
        standing ladder's) are their own books' and stay."""
        tk = ({str(k_) for k_ in (self.cfg.unwind.ticket_markets or {})}
              | {str(k_) for k_ in (self.__dict__.get("_dead_cash") or {})})  # (10-06 12:2x, deploy 193: dead cash too)
        tk |= {ex for ex, lv in (self.__dict__.get("_dump_exit_lv") or {}).items() if not lv}  # (21:1x A3: hold stock)
        if not tk:
            return intents
        gen = ("unwind", "bank")
        have = {oid for i in intents if i.kind == "cancel" for oid in (i.cancel_order_ids or [])}
        out = [i for i in intents if not (i.exchange_id in tk and i.kind in ("quote", "take")
                                          and (i.strategy or "").startswith(gen) and not (i.strategy or "").startswith("unwind:fixed"))]
        for ms in states.values():
            if ms.exchange_id not in tk:
                continue
            ids = [od.order_id for od in ms.open_orders if od.open and od.order_id not in have
                   and (m := ms.quote_meta.get(od.order_id)) is not None and (m.strategy or "").startswith(gen)
                   and not (m.strategy or "").startswith("unwind:fixed")]
            if ids:
                out.append(Intent(strategy="unwind:fixed", market_id=ms.market_id, exchange_id=ms.exchange_id, fv=ms.fv.fv,
                                  kind="cancel", cancel_order_ids=ids, priority=PRIORITY_CANCEL,
                                  reason="ticket stock (A7) or dead cash (193): its only close is its fixed exit"))
        return out

    def ticket_book(self, states: dict[str, MarketState]) -> dict | None:
        """A7: the ticket book for the reports - {exchange: {side, shares, cost, at_bid (walked down the others' book for
        that size), at_kalshi, payout (what it pays if its side wins), exit}}; None when there is none."""
        tk = {str(k_): v for k_, v in (self.cfg.unwind.ticket_markets or {}).items()}
        if not tk:
            return None
        out: dict[str, dict] = {}
        for ms in states.values():
            if ms.exchange_id not in tk or abs(float(ms.position or 0.0)) < 1.0:
                continue
            q = abs(float(ms.position))
            sd = "YES" if float(ms.position) > 0 else "NO"
            f = ms.fv.fv
            cost = q * float(ms.avg_cost) if ms.avg_cost is not None else None
            out[ms.exchange_id] = {"side": sd, "shares": round(q), "cost": None if cost is None else round(cost, 2),
                                   "at_bid": round(self.own_size_value(ms, sd, q), 2),
                                   "at_kalshi": None if f is None else round(q * (f if sd == "YES" else 1.0 - f), 2),
                                   "payout": round(q), "exit": float(tk[ms.exchange_id] or 0.0) or None}
        return out

    def cheap_allow(self, now: float) -> set[str] | None:
        """10-05 17:2x orders item 5: the markets where the cheap side may bid YES - the list Engine.cheap_allow_refresh
        keeps (kv 'cheap_allow'), else catcher.cheap_yes_markets. None = no limit (cheap_yes_gain off)."""
        c = self.cfg.catcher
        if not c.cheap_yes_gain:
            return None
        ca = self.__dict__.get("_cheap_allow_c")
        if ca is None or now - ca[0] >= 60.0:
            st = self.__dict__.get("_cheap_allow_st") or {}
            mk = st.get("markets") if isinstance(st.get("markets"), list) else None
            al = {str(x) for x in mk} if mk is not None else {str(x) for x in (c.cheap_yes_markets or [])}
            if c.dump_on:  # 10-05 17:2x item 13 (177): a market pinned to the dump list bids by the strategist's order
                al |= {str(x) for x in (c.dump_pin or [])}
            ca = (now, al, mk is not None)
            self._cheap_allow_c = ca
        return ca[1]

    def _cheap_barred(self, ex: str, side: str, now: float) -> bool:
        """10-05 17:2x item 5: a cheap-side entry (side 'bid' = its YES side, 'ask' = its NO side) not to be placed."""
        c = self.cfg.catcher
        if side == "ask":
            return bool(c.cheap_no_off)
        allow = self.cheap_allow(now)
        return allow is not None and str(ex) not in allow

    def cheap_gate(self, intents: list[Intent], states: dict[str, MarketState], now: float) -> list[Intent]:
        """10-05 17:2x orders item 5 (catcher.cheap_yes_gain / cheap_no_off): the cheap side's new entries only where it
        has been earning. Its entries (catcher:wall-c*) are dropped in a market or side it may not bid, and those resting
        there are cancelled; its stock keeps its exits.
        Counted for the heartbeat (cheap_gate)."""
        c = self.cfg.catcher
        self._cheap_gate_hb = None
        if not (c.cheap_yes_gain or c.cheap_no_off):
            return intents
        # (the floor's bids are left as they are: the reports count them apart from the cheap side, and its ~140 resting
        # bids cancelled in one loop would hold the loop - and the exits - for minutes of the write limit)
        fam = ("catcher:wall-c",)
        have = {oid for i in intents if i.kind == "cancel" for oid in (i.cancel_order_ids or [])}
        out, dropped = [], defaultdict(int)
        for i in intents:
            if (i.strategy or "").startswith(fam) and i.kind in ("quote", "take") and self._cheap_barred(i.exchange_id, i.side, now):
                dropped[i.exchange_id] += 1
                continue
            out.append(i)
        n_c = 0
        for ms in states.values():
            by_st: dict[str, list] = defaultdict(list)
            for od in ms.open_orders:
                m = ms.quote_meta.get(od.order_id)
                if (od.open and m is not None and (m.strategy or "").startswith(fam) and od.order_id not in have
                        and self._cheap_barred(ms.exchange_id, "bid" if od.is_yes_bid else "ask", now)):
                    by_st[m.strategy].append(od.order_id)
            for st_, ids in by_st.items():
                out.append(Intent(strategy=st_, market_id=ms.market_id, exchange_id=ms.exchange_id, fv=ms.fv.fv, kind="cancel",
                                  cancel_order_ids=ids, priority=PRIORITY_CANCEL,
                                  reason="10-05 17:2x item 5: the cheap side bids only where it has been earning (YES: the "
                                         "allowed markets; NO: off) - its entry here comes off, its stock keeps its exits"))
                n_c += len(ids)
        allow = self.cheap_allow(now)
        ca = self.__dict__.get("_cheap_allow_c")
        self._cheap_gate_hb = {"yes_markets": None if allow is None else sorted(allow), "no_off": bool(c.cheap_no_off),
                               "from": ("kv" if ca and ca[2] else "config") if allow is not None else None,
                               "dropped": dict(dropped), "cancelled": n_c}
        key = (None if allow is None else tuple(sorted(allow)), bool(c.cheap_no_off))
        if key != self.__dict__.get("_cheap_gate_key"):
            self._cheap_gate_key = key
            self.store.log("WARN", "cheap side (10-05 17:2x item 5): YES bids only in "
                                   + (", ".join(key[0]) if key[0] else "no market") + "; NO bids "
                                   + ("off" if key[1] else "on") + f"; {n_c} resting entries cancelled this loop")
        return out

    def _reserve_state(self) -> dict:
        st = self.__dict__.get("_reserve_st")
        if st is None:
            try:
                row = self.store.one("SELECT value FROM kv WHERE key='cash_reserve'")
                st = json.loads(row["value"]) if row and row["value"] else {}
            except Exception:  # noqa: BLE001 - no reading: a new spell
                st = {}
            self._reserve_st = st
        return st

    def _reserve_save(self, st: dict, now: float) -> None:
        self._reserve_st = st
        try:
            self.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('cash_reserve', ?, ?)",
                               (json.dumps(st), now))
        except Exception as e:  # noqa: BLE001 - kept in memory
            log.warning("cash reserve state: %s", e)

    def _reserve_cut_only(self, cand: list[Intent], intents: list[Intent], states: dict[str, MarketState]) -> list[Intent]:
        """10-06 14:2x orders item A20 (catcher.cash_reserve_cut_only): of the new bids the reserve would hold (cand), only
        those that free cash cut (the sizing's record: Engine._bid_cuts for the cheap side, _ladder_cuts for the ladder),
        and never a side's last bid - a side (the cheap side's or the ladder's YES bids, or NO bids) with no order resting
        after this loop's cancels and no other new bid going out keeps its first held one. -> the bids to hold."""
        cuts = self.__dict__.get("_bid_cuts") or {}
        lcuts = self.__dict__.get("_ladder_cuts") or {}

        def fam(strategy: str) -> str:
            return "cheap" if strategy.startswith("catcher:wall-c") else "ladder"

        def by_cash(i: Intent) -> bool:
            rec = (cuts if fam(i.strategy) == "cheap" else lcuts).get(f"{i.exchange_id}|{i.strategy}") or {}
            return rec.get("by") == "free cash"

        held = [i for i in cand if by_cash(i)]
        gone = {oid for i in intents for oid in (i.cancel_order_ids or [])}
        resting: dict[tuple, int] = defaultdict(int)
        for ms in states.values():
            for od in ms.open_orders:
                m = ms.quote_meta.get(od.order_id)
                if od.open and m is not None and od.order_id not in gone and m.strategy.startswith(("catcher:wall-c", "touch:e")):
                    resting[(fam(m.strategy), "bid" if od.is_yes_bid else "ask")] += 1
        sent: dict[tuple, int] = defaultdict(int)
        for i in cand:
            if i not in held:
                sent[(fam(i.strategy), i.side)] += 1
        keep: list[Intent] = []
        for i in held:
            k = (fam(i.strategy), i.side)
            if resting[k] + sent[k] == 0:
                sent[k] += 1  # (the side's last bid: it goes)
                keep.append(i)
        self._reserve_kept = [(i.exchange_id, i.strategy) for i in keep]
        return [i for i in held if i not in keep]

    def cash_reserve(self, intents: list[Intent], states: dict[str, MarketState], cash: float | None,
                     now: float) -> list[Intent]:
        """10-05 evening orders B1 (catcher.cash_reserve_pct), the cash reserve. While free cash is under that % of the
        bankroll at bid for our size (the caps' base, Engine._cap_bank), the cheap side (catcher:wall-c*, its dump-size
        bids included) and the ladder (touch:e*) place no new bid: their new quotes are not sent. What rests stays - a
        re-size or a swap is not sent and the order it names keeps resting; where the cheap side moves a bid (its old
        level's order cancelled, the new level placed) the routine cancel of its orders on that market's side is held
        with the new bid, so no side loses its bid to the reserve. Urgent cancels (edge, a stale FV, the market closing,
        duplicates), the trims and the cap cancels still go. Exits, the mid catcher, coverage and every other play are not
        held. Held bids are logged once a market every 30 minutes; a hold that lasts cash_reserve_alert_s straight (from
        the first bid it held, the reserve in force throughout) is alerted to the phone once ("cash reserve:" WARN) - not
        a rule C event; its end is logged. State: kv 'cash_reserve'; heartbeat 'reserve'."""
        c = self.cfg.catcher
        self._reserve_hb = None
        self._reserve_held = []
        if not c.cash_reserve_pct or cash is None:
            return intents
        base = float(self.__dict__.get("_cap_bank") or 0.0)
        line = max(0.0, base) * c.cash_reserve_pct / 100.0
        in_force = base > 0 and float(cash) < line - 1e-9
        st = self._reserve_state()
        out, held, held_c = intents, [], []
        if in_force:
            held = [i for i in intents if i.kind == "quote" and (i.strategy or "").startswith(("catcher:wall-c", "touch:e"))]
            if c.cash_reserve_cut_only:
                held = self._reserve_cut_only(held, intents, states)  # (10-06 14:2x A20)
            self._reserve_held = [(i.exchange_id, i.strategy, i.side) for i in held]  # (A20: rule RS reads it)
            moved = {(i.exchange_id, i.side) for i in held if (i.strategy or "").startswith("catcher:wall-c")}
            side_of = {(ms.exchange_id, od.order_id): ("bid" if od.is_yes_bid else "ask")
                       for ms in states.values() for od in ms.open_orders}
            held_c = [i for i in intents if i.kind == "cancel" and (i.strategy or "").startswith("catcher:wall-c")
                      and i.priority == PRIORITY_CANCEL and i.cancel_order_ids
                      and all((i.exchange_id, side_of.get((i.exchange_id, oid))) in moved for oid in i.cancel_order_ids)]
            gone = {id(i) for i in held + held_c}
            out = [i for i in intents if id(i) not in gone]

        def cash_of(i: Intent) -> float:
            return float(i.qty or 0) * (float(i.price) if i.side == "bid" else 1.0 - float(i.price)) if i.price is not None else 0.0

        def hhmm(ts: float) -> str:
            from datetime import datetime as _dtm
            from zoneinfo import ZoneInfo as _ZI

            return _dtm.fromtimestamp(ts, _ZI("America/Chicago")).strftime("%H:%M")

        changed = False
        cash_h = sum(cash_of(i) for i in held)
        if in_force:
            if not st.get("since"):
                st = {"since": now, "held_first": None, "held_n": 0, "held_cash": 0.0, "alerted": False, "logged": {},
                      "last": st.get("last")}
                self.store.log("INFO", f"cash reserve: free cash {cash:,.0f} under {c.cash_reserve_pct:g}% of the bankroll "
                                       f"at bid ({line:,.0f}) - the cheap side and the ladder place no new bid (B1)")
                changed = True
            if held:
                st["held_first"] = st.get("held_first") or now
                st["held_last"] = now
                st["held_n"] = int(st.get("held_n") or 0) + len(held)
                st["held_cash"] = round(float(st.get("held_cash") or 0.0) + cash_h, 2)
                changed = True
                lg = st.setdefault("logged", {})
                by_ex: dict[str, list[Intent]] = defaultdict(list)
                for i in held:
                    by_ex[i.exchange_id].append(i)
                for ex, its in sorted(by_ex.items()):
                    if now - float(lg.get(ex) or 0.0) < 1800.0:
                        continue
                    lg[ex] = now
                    self.store.log("INFO", f"cash reserve: held {len(its)} new bid(s) in {ex} - "
                                           + ", ".join(f"{i.strategy} {i.side} {int(i.qty or 0):,} @ {float(i.price):.3f}"
                                                       for i in its[:4] if i.price is not None)
                                           + f" (free cash {cash:,.0f} under the line {line:,.0f}; B1)", exchange=ex)
            hf = st.get("held_first")
            if hf and not st.get("alerted") and now - float(hf) >= c.cash_reserve_alert_s - 1e-6:
                st["alerted"] = True
                changed = True
                self.store.log("WARN", f"cash reserve: holding the cheap side's and the ladder's new bids for "
                                       f"{(now - float(hf)) / 60:.0f} min straight - free cash {cash:,.0f} under "
                                       f"{c.cash_reserve_pct:g}% of the bankroll at bid ({line:,.0f}); {st.get('held_n', 0)} "
                                       f"bids held ({float(st.get('held_cash') or 0.0):,.0f}) since {hhmm(float(hf))} CT "
                                       "(B1; not a rule C event)")
        elif st.get("since"):
            self.store.log("INFO", f"cash reserve: free cash {cash:,.0f} back over the line ({line:,.0f}) after "
                                   f"{(now - float(st['since'])) / 60:.0f} min; {st.get('held_n', 0)} new bids held "
                                   f"({float(st.get('held_cash') or 0.0):,.0f}) (B1)")
            st = {"last": {"since": st.get("since"), "until": now, "held_first": st.get("held_first"),
                           "held_n": st.get("held_n"), "held_cash": st.get("held_cash"), "alerted": st.get("alerted")}}
            changed = True
        if changed:
            self._reserve_save(st, now)
        self._reserve_hb = {"pct": c.cash_reserve_pct, "line": round(line, 2), "cash": round(float(cash), 2),
                            "in_force": in_force, "held": len(held), "held_cash": round(cash_h, 2),
                            "held_cancels": len(held_c), "markets": sorted({i.exchange_id for i in held})[:20],
                            "since": st.get("since"), "held_first": st.get("held_first"), "spell_held": st.get("held_n"),
                            "alerted": st.get("alerted")}
        return out

    def _isolated_list(self, what: str, fn, fallback: list) -> list:
        """A filter over the loop's intents that must not break the loop: on an error the list goes on unfiltered."""
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            log.exception("%s failed: %s", what, e)
            self.store.log("ERROR", f"{what} failed: {type(e).__name__}: {e}")
            return fallback

    def admission(self, intents: list[Intent], states: dict[str, MarketState], cash: float | None, now: float) -> list[Intent]:
        """10-04 pm fix (unwind.admission_dance). The platform admits a new opening order in a market only up to free cash
        less the notional of our resting buy orders there, and it counts a NO stock's exit - a YES bid for the whole
        position - at its full YES price. Where that passes free cash every new NO buy comes back with no order (orderId
        null, open false, no reason code): 1076 on 10-04, 91.9k of exit against 72k of cash, every entry refused from 10:00
        to 14:30 (~150 writes an hour); an entry sent while the exit was off the book was admitted and stayed once the
        exit was back (14:01 by chance, 14:43 by this rule).
        A market is blocked when a quote of ours was refused that way within unwind.admission_backoff_s, or - the
        platform's rule applied ahead - when we hold NO there and our resting YES bids plus the entries wanted pass free
        cash. In a blocked market:
          * entries (new quotes that add to the position) are not sent: they would be refused. A replacement that only
            grows a resting entry leaves that order resting; one that moves its price or cuts its size becomes the cancel
            of the old order (no order we no longer want rests);
          * the step - when we hold NO there, unwind YES bids rest worth more than half of free cash, the entries wanted
            are worth admission_min_cash or more and the market's cooldown (admission_cooldown_s) is over: this loop the
            exit is cancelled (its re-placement held), the next loop the entries go (the exit still held), the loop after
            the exit comes back as unwind places it.
        State in memory (Engine._adm); the heartbeat shows it."""
        u = self.cfg.unwind
        if not u.admission_dance:
            return intents
        st: dict[str, dict] = self.__dict__.setdefault("_adm", {})
        try:
            rows = self.store.query("SELECT exchange_id, MAX(ts) t FROM intents WHERE ts > ? AND ts <= ? AND kind='quote' AND "
                                    "status='sent' AND result LIKE '%\"orderId\": null%' AND result LIKE '%\"open\": false%' "
                                    "GROUP BY exchange_id", (now - u.admission_backoff_s, now))
            refused = {str(r["exchange_id"]): float(r["t"]) for r in rows}
        except Exception as e:  # noqa: BLE001 - no reading: nothing held back
            log.warning("admission: %s", e)
            refused = {}
        by_ex = {ms.exchange_id: ms for ms in states.values()}
        closes = ("unwind", "risk", "touch:x", "news:exit", "news:fast", "bank:", "mid:x", "cov:x", "sl:x", "call:x")
        out = list(intents)

        def cost(i: Intent) -> float:
            return float(i.qty or 0) * (float(i.price) if i.side == "bid" else 1.0 - float(i.price)) if i.price is not None else 0.0

        # the platform's rule applied ahead: NO stock whose resting YES bids and the NO buys wanted pass free cash
        bids_cash: dict[str, float] = {}
        ahead: set[str] = set()
        if cash is not None:
            want: dict[str, float] = defaultdict(float)
            for i in out:
                if i.kind == "quote" and i.side == "ask" and not (i.strategy or "").startswith(closes):
                    want[i.exchange_id] += cost(i)
            for ex, ec in want.items():
                ms = by_ex.get(ex)
                if ms is None or ms.position >= -1e-9 or ec <= 0:
                    continue
                bids_cash[ex] = sum(od.quantity * od.yes_price for od in ms.open_orders
                                    if od.open and od.yes_price is not None and od.is_yes_bid)
                if bids_cash[ex] + ec > max(0.0, cash):
                    ahead.add(ex)
        for ex in sorted(set(refused) | set(st) | ahead):
            ms = by_ex.get(ex)
            s = dict(st.get(ex) or {})
            if ms is None:
                st.pop(ex, None)
                continue
            add_side = "ask" if ms.position < -1e-9 else "bid" if ms.position > 1e-9 else None

            def is_entry(i: Intent, ex=ex, add_side=add_side) -> bool:
                return (i.exchange_id == ex and i.kind == "quote" and (add_side is None or i.side == add_side)
                        and not (i.strategy or "").startswith(closes))

            def is_exit_quote(i: Intent, ex=ex) -> bool:
                return i.exchange_id == ex and i.kind == "quote" and (i.strategy or "").startswith("unwind")

            phase = int(s.get("phase") or 0)
            if phase == 1:  # the exit was cancelled last loop: the entries go now, the exit waits one more loop
                out = [i for i in out if not is_exit_quote(i)]
                s.update(phase=2, at=now)
                st[ex] = s
                continue
            if phase == 2:  # the entries went last loop: the exit comes back now (unwind places it); a new entry sent with
                # it would be refused again, so none goes this loop
                out = [i for i in out if not is_entry(i)]
                s.update(phase=0, at=now, cool=now + u.admission_cooldown_s, dances=int(s.get("dances") or 0) + 1)
                st[ex] = s
                self.store.log("INFO", f"admission: {ex} - the exit is back after its entries went (the next such step not "
                                       f"before {u.admission_cooldown_s / 60:g} min)", exchange=ex)
                continue
            if ex not in refused and ex not in ahead:
                if float(s.get("cool") or 0.0) < now:
                    st.pop(ex, None)
                continue
            ents = [i for i in out if is_entry(i)]
            exits = [od for od in ms.open_orders if od.open and od.yes_price is not None and od.is_yes_bid
                     and (m := ms.quote_meta.get(od.order_id)) is not None and m.strategy.startswith("unwind")]
            exit_cash = sum(od.quantity * od.yes_price for od in exits)
            ent_cash = sum(cost(i) for i in ents)
            fresh = ex in refused and now - refused[ex] <= u.admission_refused_s
            step = (add_side == "ask" and bool(exits) and cash is not None and exit_cash > 0.5 * max(0.0, cash)
                    and ent_cash >= u.admission_min_cash and now >= float(s.get("cool") or 0.0) and (fresh or ex in ahead))
            out = [i for i in out if not is_entry(i)]  # (not sent while the platform would refuse them)
            if not step:  # a replacement that moves the price or cuts the size: its old order goes; one that grows it: stays
                open_by = {od.order_id: od for od in ms.open_orders if od.open}
                for i in ents:
                    stale = [oid for oid in (i.cancel_order_ids or []) if (od := open_by.get(oid)) is not None and (
                        od.yes_price is None or i.price is None or abs(od.yes_price - float(i.price)) > 1e-9
                        or od.quantity > float(i.qty or 0) + 0.5)]
                    if stale:
                        out.append(Intent(strategy=i.strategy, market_id=ms.market_id, exchange_id=ex, fv=ms.fv.fv, kind="cancel",
                                          cancel_order_ids=stale, priority=PRIORITY_CANCEL,
                                          reason="admission: its replacement would be refused while the exit rests - the old "
                                                 "order goes (its price moved or its size was cut)"))
            s.update(refused_at=refused.get(ex), ahead=ex in ahead, held=len(ents), held_cash=round(ent_cash, 2),
                     bids_cash=round(bids_cash.get(ex, exit_cash), 2))
            if step:
                out = [i for i in out if not is_exit_quote(i)]
                out.append(Intent(strategy="unwind:admission", market_id=ms.market_id, exchange_id=ex, fv=ms.fv.fv, kind="cancel",
                                  cancel_order_ids=[od.order_id for od in exits], priority=PRIORITY_CANCEL,
                                  reason=f"admission: the platform refuses new NO buys here while the exit rests ({exit_cash:,.0f} "
                                         f"of YES bids against {cash:,.0f} of free cash): the exit steps aside two loops so "
                                         f"{len(ents)} entries worth {ent_cash:,.0f} can be admitted"))
                s.update(phase=1, at=now)
                self.store.log("INFO", f"admission: {ex} - the exit ({exit_cash:,.0f} of YES bids) steps aside so {len(ents)} "
                                       f"entries worth {ent_cash:,.0f} can be admitted (free cash {cash:,.0f})", exchange=ex)
            st[ex] = s
        self._adm_hb = {ex: {k: (round(v, 1) if isinstance(v, float) else v) for k, v in s.items()} for ex, s in st.items()}
        return out

    def _after_execute(self) -> None:
        if isinstance(self.executor, LiveExecutor):
            touched = getattr(self.executor, "touched", set())
            if touched:
                # Our own orders changed these books: never act on the pre-trade snapshot again.
                ph = ",".join("?" * len(touched))
                self.store.execute(f"UPDATE t_book_depth_latest SET ts=0 WHERE exchange_id IN ({ph})", list(touched))
                self.store.execute(f"UPDATE t_book_top_latest SET ts=0 WHERE exchange_id IN ({ph})", list(touched))
            if getattr(self.executor, "sent_any", False):
                self._last_orders = 0.0
            if getattr(self.executor, "sent_fills", False):
                self._last_positions = 0.0
                self._rebaseline_fills = True
            if getattr(self.executor, "maybe_filled", False):
                # A cancel found an order already closed: it filled (or expired) since our last
                # GET /orders. Re-read orders and positions before anything is sized against it.
                self._last_positions = 0.0
                self._last_orders = 0.0
                self._rebaseline_fills = True

    def _report_and_heartbeat(self, loop_id, markets, fvs, quotes, bankroll, cash, open_orders, intents, reads, paused,
                              why, called) -> dict:
        now = self.clock()
        stale = sum(1 for f in fvs.values() if f.stale)
        report = {
            "loop_id": loop_id,
            "mode": self.mode,
            "trading_mode": self.cfg.trading.mode,
            "markets": len(markets),
            "with_fv": sum(1 for f in fvs.values() if f.has_fv),
            "stale_fv": stale,
            "called": called,
            "bankroll": round(bankroll, 2),
            "cash": round(cash, 2),
            "open_orders": len(open_orders),
            "intents": len(intents),
            "by_kind": dict(_count(i.kind for i in intents)),
            "depth_reads": reads,
            "paused": paused,
            "pause_reason": why,
            "kalshi_newest_age_s": round(now - max((q.ts for q in quotes.values()), default=now), 1) if quotes else None,
            "positions_known": self.positions_known,
            "orders_known": self.orders_known,
            "engine_taker": self.engine_takes,  # the sniper won't take live while a fresh engine heartbeat says true
            "walls_full": self.__dict__.get("_walls_full"),  # 21:2x decision: the sniper's restart condition
            "sniper_inv_cost": self.__dict__.get("_sniper_inv_cost"),  # 21:2x decision 2: the sniper's cap
            "cheap_cap": self.__dict__.get("_cheap_cap"),  # orders after R1-R4 item 3 (the 07:28 report, 9d)
            "resting_mult": self.__dict__.get("_x18_mult"),  # add-on 4 item 3: the resting multiple in force
            "lists": self.__dict__.get("_lists"),  # add-on 4 item 4 / the 07:28 top line 4: swept lists, where we rest
            "pause_bankroll": self.__dict__.get("_pause_bank"),  # before-leaving item 1: what the daily-loss pause reads
            "flow_proof": {k: v for k, v in (self.__dict__.get("_flow_proof") or {}).items() if k != "ts"},
            "fast_brake": {k: v for k, v in (self.__dict__.get("_fast_brake") or {}).items() if k != "ts"},
            "liquidation": self.__dict__.get("_liq_state"),  # 10-03 early orders item 1
            "ladder": self.__dict__.get("_ladder_state_hb"),  # overnight 10-03 Phase 2
            "touch": self.__dict__.get("_touch_state"),  # 10-03 afternoon item 1
            "kalshi_pause": self.__dict__.get("_kpause_hb"),  # 10-03 afternoon item 5: race -> paused until
            "news": self.__dict__.get("_news_hb"),  # 10-03 night item 6: the moves in force, the takes' stock
            "floor": self.__dict__.get("_floor_state"),  # 10-04 add-on T1: the floor bids
            "off_cancel": self.__dict__.get("_off_hb"),  # 10-06 12:2x (195): floor bids and monster ladders off
            "busy": self.__dict__.get("_busy_hb"),  # 10-04 add-on T4: the busy window
            "admission": self.__dict__.get("_adm_hb"),  # 10-04 pm fix: markets whose entries the platform refuses
            "cap_base": self.__dict__.get("_cap_base_hb"),  # evening item 5: the position caps' base (bid for our size)
            "safety_base": self.__dict__.get("_safety_hb"),  # 10-05 item 1a: the percentage lines' base
            "no_bid": self.__dict__.get("_no_bid_hb"),  # 10-05 item 2: the markets with no new bids, what was dropped
            "reserve": self.__dict__.get("_reserve_hb"),  # 10-05 evening B1: the cash reserve - in force, bids held
            # 10-06 14:2x A20: what cut each cheap-side bid and ladder entry this loop, with the amounts; the bids the
            # reserve kept as a side's last (catcher.cash_reserve_cut_only)
            "bid_cuts": {"cheap": self.__dict__.get("_bid_cuts") or {}, "ladder": self.__dict__.get("_ladder_cuts") or {},
                         "reserve_kept": self.__dict__.get("_reserve_kept") or []},
            # 10-05 item 5 (deploy 172): the cheap-side bids cut to what cash admits, those left unfunded, and the stock held
            # 24+ h with no exit expected (no rule sells it)
            "bids_cut": self.__dict__.get("_bids_cut"), "bids_unfunded": self.__dict__.get("_bids_unfunded"),
            "noexit_old": self.__dict__.get("_noexit_old_hb"),
            # 10-05 17:2x orders: item 2 - the ladder's lots 12+ h old (on the same list); item 5 - the cheap side's gate
            "ladder_old": self.__dict__.get("_ladder_old_hb"), "cheap_gate": self.__dict__.get("_cheap_gate_hb"),
            "tickets": self.__dict__.get("_ticket_hb"),  # 10-05 21:5x item A7: the ticket book
            "no_floor": self.__dict__.get("_no_floor_hb"),  # 10-05 evening B10: NO entries refused this loop, by market
            "cheap_sides": self.__dict__.get("_cheap_sides_hb"),  # late afternoon item 3: resting cheap bids, YES and NO
            # 10-05 orders: item 4 - positions' bank-gains triggers where the cheap side's differs; item 5 - orders held a
            # tick or two off their level this loop (exchange, tag, price, size, the level wanted)
            "bank_trig": self.__dict__.get("_bank_trig") or None,
            "held": {"n": len(self.__dict__.get("_held") or []), "orders": (self.__dict__.get("_held") or [])[:12]},
            "dump": self.__dict__.get("_dump_hb"),  # 10-05 item 7: the dump list in force and the bids sized by it
            "dump_pin_reach": self.__dict__.get("_pin_reach_hb") or None,  # 10-06 11:1x (190): the fallback dump bids
            "dead_cash": self.__dict__.get("_dead_hb"),  # 10-06 12:2x (193): the dead-cash rule's book
            "light_reads": self.__dict__.get("_light_hb"),  # 10-07 A35: the lighter read loop (on, the reads' median, since)
            "locked": self.__dict__.get("_locked_hb"),  # 10-06 12:2x: the locked-cash line (24 h+ with no exit fill)
            "handover": {k_: round(v_) for k_, v_ in (self.__dict__.get("_handover") or {}).items()},  # item 9
            # 10-13 08:5x a (213, unwind.yield_resting): the young ladder shares the stock's exit stands in for this loop
            "yield_standin": {k_: round(v_) for k_, v_ in (self.__dict__.get("_yield_standin") or {}).items()} or None,
            "sl": self.__dict__.get("_sl_hb"),  # 10-05 21:4x item A2: the standing ladder
            "hold": self.__dict__.get("_hold_hb"),  # 10-11 21:1x A3: the dump play's hold mode
            "dump_kept": self.__dict__.get("_dump_kept_hb"),  # 10-11 21:3x: the exits that follow the stock
            "workout": self.__dict__.get("_workout_hb"),  # 10-05 evening B7: the work-out exits by market (side, shares, levels)
            "exit_first": self.__dict__.get("_exit_first"),  # 10-09 A66: the sides closed to the ladder's and coverage's entries
            "floor3": self.__dict__.get("_floor3_hb"),  # 10-05 evening B8: the third floor - its list, bids and stock
            "cov": self.__dict__.get("_cov_hb"),  # 10-05 11:15 item 8: coverage - its list, orders, stock, levels off
            "mid": self.__dict__.get("_mid_hb"),  # 10-05 item 6: the mid catcher - its orders, stock, pulls, realized
            "tune": (self.__dict__.get("_tune") or (0, {}))[1],  # overnight 10-03 Phase 6: the tuning loop's overrides
            "breakers": sorted(set(getattr(self.client, "_down", ()))
                               | set(getattr(getattr(self.executor, "client", None), "_down", ()))),
        }
        self.last_report = report
        blind = not (self.positions_known and self.orders_known)
        errs = self.__dict__.pop("_strategy_errors", None)
        if errs:
            report["strategy_errors"] = errs
        self.store.heartbeat("paused" if paused else ("blind" if blind else ("degraded" if errs else "ok")), report,
                             process="engine")
        return report

    def _states(self, markets, fvs, tops, depth, positions, open_orders, qmeta, now) -> dict[str, MarketState]:
        states: dict[str, MarketState] = {}
        own_by_ex: dict[str, list[Order]] = defaultdict(list)
        for o in open_orders:
            own_by_ex[o.exchange_id].append(o)
        paper = isinstance(self.executor, PaperExecutor)
        for m in markets:
            ex = m.exchange_id
            d = depth.get(ex)
            t = tops.get(ex)
            # Depth is usable while its touch still matches the latest top of book (or it is newer);
            # otherwise the book changed since and only a size-less top-of-book view is trustworthy.
            consistent = d is not None and (
                t is None or d.ts >= t.ts or (d.best_bid, d.best_ask) == (t.best_bid, t.best_ask))
            if consistent:
                book = d
            elif t is not None:
                book = book_from_top(t)
            else:
                book = None
            own = own_by_ex.get(ex, [])
            if paper and book is not None and book.source != "top-only":
                book = self.executor.adjust_book(book)  # minus liquidity our paper trades consumed
            others = book if (paper or book is None) else book.without_own(own)
            q, avg = positions.get(ex, (0.0, None))
            row = self.mapping.get(m.market_id)
            all_row = row or next((r for r in self.rows if r.tournament_id == m.market_id), None)
            states[m.market_id] = MarketState(
                market_id=m.market_id, exchange_id=ex, title=m.title, fv=fvs[m.market_id], book=book,
                book_ex_own=others, position=q, avg_cost=avg, open_orders=own,
                quote_meta={k: v for k, v in qmeta.items() if any(o.order_id == k for o in own)},
                race_key=(all_row.race_key if all_row else None) or None, party=(all_row.party if all_row else None),
                status=m.status, book_age_s=(now - book.ts) if book else None,
            )
        return states

    def allocate(self, intents: list[Intent], states: dict[str, MarketState], bankroll: float,
                 cash: float | None = None) -> list[Intent]:
        """Portfolio budget: positions + resting orders + new orders <= max_total_exposure_pct of bankroll.

        Cancels always pass. Takes and pairs are funded first (by priority), then quotes by
        edge. Intents that do not fit are shrunk (pairs shrink as whole sets) or dropped, and
        the reason is written into their sizing notes.
        """
        from .risk import position_exposure, share_cost

        cancelling = {oid for i in intents for oid in i.cancel_order_ids}

        def far_catcher(strategy: str, side: str, price: float | None, fv: float | None) -> bool:
            """Catcher orders are bounded by their per-race caps instead (your decisions 15:05 / 15:50: 15% or
            30% of bankroll in cash per race, full bankroll, no portfolio reserve): resting orders reserve no
            cash on this platform (U2), and their fills count here as positions like any other."""
            return (strategy.startswith(("catcher:", "monster:", "unwind:monster", "touch:", "floor:", "bank:runner", "mid:", "cov:", "sl:",
                                         "floor3:", "hold:wall"))  # (10-12 210: the hold walls have their own caps)
                    and price is not None)  # (10-04 add-on T1/T2: floor bids and runners have their own caps; overnight
            # 10-03 Phase 2: the monster ladders have their own caps and a free-cash reserve for their fills)

        committed = 0.0
        resting = 0.0
        ladder_resting = 0.0
        for ms in states.values():
            committed += position_exposure(ms.position, ms.avg_cost, ms.fv.fv)
            for o in ms.open_orders:
                if o.order_id in cancelling or o.yes_price is None:
                    continue
                m = ms.quote_meta.get(o.order_id)
                if m is not None and far_catcher(m.strategy, "bid" if o.is_yes_bid else "ask", o.yes_price, ms.fv.fv):
                    continue
                c = o.quantity * share_cost("bid" if o.is_yes_bid else "ask", o.yes_price)
                committed += c
                resting += c
                if m is not None and m.strategy.startswith("ladder"):
                    ladder_resting += c
        budget = max(0.0, bankroll) * self.cfg.risk.max_total_exposure_pct / 100.0 - committed
        maker_budget = max(0.0, bankroll) * self.cfg.maker.max_total_pct / 100.0 - resting
        if cash is not None and self.cfg.risk.budget_from_free_cash:
            # your 17:50 A4: effective capacity is FREE CASH (the platform refuses or closes what it cannot fund).
            # Every resting order counts by the cash it would use if it filled (catchers included: they are capped
            # at 90% of free cash, so the sniper keeps its 10%); the part that nets against a position is free.
            use = 0.0
            for ms in states.values():
                left_long = max(0.0, ms.position)  # YES we could sell without new cash
                left_short = max(0.0, -ms.position)  # NO we could close by buying YES without new cash
                for o in ms.open_orders:
                    if o.order_id in cancelling or o.yes_price is None:
                        continue
                    if o.is_yes_bid:
                        red = min(o.quantity, left_short)
                        left_short -= red
                    else:
                        red = min(o.quantity, left_long)
                        left_long -= red
                    use += (o.quantity - red) * share_cost("bid" if o.is_yes_bid else "ask", o.yes_price)
            budget = maker_budget = max(0.0, cash - use)

        def new_cost(i: Intent, qty: int) -> float:
            ms = states.get(i.market_id)
            reducing = 0
            if ms is not None:
                if i.side == "bid" and ms.position < 0:
                    reducing = int(-ms.position)
                elif i.side == "ask" and ms.position > 0:
                    reducing = int(ms.position)
            return max(0, qty - reducing) * share_cost(i.side, i.price or 0.5)

        def edge(i: Intent) -> float:
            if i.fv is None or i.price is None:
                return 0.0
            return (i.fv - i.price) if i.side == "bid" else (i.price - i.fv)

        # item 4's takes are sized by their own rule (per-race cap, one order within the free cash: the platform
        # reserves no cash for resting orders, so the resting-use model here would starve them)
        out: list[Intent] = [i for i in intents if i.kind == "cancel"
                             or (i.kind == "quote" and far_catcher(i.strategy, i.side, i.price, i.fv))
                             or (i.kind == "take" and i.strategy in ("taker:swept", "taker:flow"))]
        groups: dict[str, list[Intent]] = defaultdict(list)
        singles: list[Intent] = []
        for i in intents:
            if i.kind == "cancel" or (i.kind == "quote" and far_catcher(i.strategy, i.side, i.price, i.fv)) \
                    or (i.kind == "take" and i.strategy in ("taker:swept", "taker:flow")):
                continue
            if i.kind == "pair" and i.group_id:
                groups[i.group_id].append(i)
            else:
                singles.append(i)
        units: list[tuple[int, float, list[Intent]]] = [(min(x.priority for x in g), -sum(edge(x) for x in g), g)
                                                        for g in groups.values()]
        units += [(i.priority, -edge(i), [i]) for i in singles]
        units.sort(key=lambda u: (u[0], u[1]))
        def fit_sets(g: list[Intent], avail: float) -> int:
            """Largest common qty (<= every leg's qty) whose NEW cost fits `avail`. new_cost is
            piecewise linear (reducing shares are free), so binary-search it (review #5)."""
            lo, hi = 0, min(x.qty for x in g)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if sum(new_cost(x, mid) for x in g) <= avail + 1e-9:
                    lo = mid
                else:
                    hi = mid - 1
            return lo

        def is_ladder(g: list[Intent]) -> bool:
            return all(x.kind == "quote" and x.strategy.startswith("ladder") for x in g)

        # The ladder's share of the quote budget is held back from the maker's own (larger, Kelly-sized)
        # quotes, which are funded first and would otherwise use it all (10-01: both run side by side).
        ladder_room = max(0.0, max(0.0, bankroll) * self.cfg.maker.ladder_budget_pct / 100.0 - ladder_resting)
        reserve = min(ladder_room, sum(new_cost(x, x.qty) for _, _, g in units if is_ladder(g) for x in g))

        for _, _, g in units:
            is_quote = all(x.kind == "quote" for x in g)
            lad = is_ladder(g)
            if lad:
                avail = max(0.0, min(budget, maker_budget, reserve))
            elif is_quote:
                avail = max(0.0, min(budget, maker_budget - reserve))
            else:
                avail = max(0.0, budget)
            need = sum(new_cost(x, x.qty) for x in g)
            if need <= avail + 1e-9:
                budget -= need
                if is_quote:
                    maker_budget -= need
                if lad:
                    reserve -= need
                out.extend(g)
                continue
            if len(g) > 1:
                q_all = fit_sets(g, avail)
                for x in g:
                    x.sizing = {**x.sizing, "portfolio_budget": f"shrunk {x.qty}->{q_all}"}
                    x.qty = q_all
            else:
                x = g[0]
                q = fit_sets(g, avail)
                x.sizing = {**x.sizing, "portfolio_budget": f"shrunk {x.qty}->{q}"}
                x.qty = q
            big_enough = all(x.qty >= self.cfg.risk.min_order_qty for x in g) and all(
                x.kind != "quote" or x.qty * share_cost(x.side, x.price or 0.5) >= self.cfg.maker.min_quote_notional
                for x in g)
            if big_enough:
                spent = sum(new_cost(x, x.qty) for x in g)
                budget -= spent
                if is_quote:
                    maker_budget -= spent
                if lad:
                    reserve -= spent
                out.extend(g)
            else:
                # dropped: a quote that cannot be funded must not leave its predecessor half-replaced
                for x in g:
                    if x.cancel_order_ids:
                        out.append(Intent(strategy=x.strategy, market_id=x.market_id, exchange_id=x.exchange_id,
                                          kind="cancel", side=x.side, cancel_order_ids=x.cancel_order_ids,
                                          reason="replacement not funded (portfolio budget)", priority=x.priority))
        return out

    @staticmethod
    def _dedupe(intents: list[Intent]) -> list[Intent]:
        """One claim per market+side per loop: takes beat pairs beat quotes.

        A pair group is dropped whole if any leg collides with a take (otherwise the take
        consumes the liquidity and the other leg fills alone, unhedged).
        """
        # Several takes on one market+side (taker and election-night sweep) would each size to the full
        # cap (review #7): keep one, preferring the race-called sweep, then the larger edge.
        best_take: dict[tuple[str, str], Intent] = {}
        for i in intents:
            if i.kind != "take":
                continue
            k = (i.market_id, i.side)
            cur = best_take.get(k)
            rank = (i.strategy == "election_night", 0 if i.price is None or i.fv is None else
                    ((i.fv - i.price) if i.side == "bid" else (i.price - i.fv)))
            if cur is None or rank > (cur.strategy == "election_night", 0 if cur.price is None or cur.fv is None else
                                      ((cur.fv - cur.price) if cur.side == "bid" else (cur.price - cur.fv))):
                best_take[k] = i
        intents = [i for i in intents if i.kind != "take" or best_take.get((i.market_id, i.side)) is i]
        takes = set(best_take)
        bad_groups = {i.group_id for i in intents if i.kind == "pair" and (i.market_id, i.side) in takes}
        kept = [i for i in intents if not (i.kind == "pair" and i.group_id in bad_groups)]
        claimed = {(i.market_id, i.side) for i in kept if i.kind in ("take", "pair")}
        # 10-06 12:2x (193): a fixed exit's own take sells into the book what it pays and the rest of that stock rests in
        # the same loop, one tick off the book (Engine.fixed_exits; A3 holds the two to the shares): the claim of a fixed
        # exit's take does not drop its market's fixed-exit quote on that side (until then the rest rested only once the
        # book stopped paying - 1075 in the 193 replay: 2,766 taken, 14,575 with no exit)
        paired = {(i.market_id, i.side) for i in kept if i.kind == "pair"}
        fx_take = {k for k, t in best_take.items() if (t.strategy or "").startswith("unwind:fixed-take")}
        out = []
        for i in kept:
            if i.kind == "quote" and (i.market_id, i.side) in claimed and not (
                    (i.market_id, i.side) in fx_take and (i.market_id, i.side) not in paired
                    and (i.strategy or "").startswith("unwind:fixed") and not i.strategy.startswith("unwind:fixed-take")):
                continue
            out.append(i)
        return out

    def _sweep_reach(self, ex: str, side: str, spec: dict, now: float) -> float | None:
        """21:2x decision 4: the furthest price the last spec['sweeps'] sweeps of >= spec['min_sweep_shares'] that
        would hit `side` (buy sweeps lift offers) reached on the stored tape (3 days); cached 10 minutes."""
        cache = self.__dict__.setdefault("_reach_cache", {})
        hit = cache.get((ex, side))
        if hit is not None and now - hit[0] < 600:
            return hit[1]
        from .flow import direction, sweeps

        try:
            rows = self.store.query("SELECT ts, price, size FROM t_trades WHERE exchange_id=? AND ts > ? AND ts <= ? "
                                    "ORDER BY ts, trade_id", (str(ex), now - 3 * 86400, now))
        except Exception:  # no tape table
            rows = []
        want = 1 if side == "ask" else -1
        runs = [r for r in sweeps([(x["ts"], x["price"], float(x["size"])) for x in rows])
                if direction(r) == want and sum(p[2] for p in r) >= float(spec.get("min_sweep_shares", 50_000))]
        last = runs[-max(1, int(spec.get("sweeps", 3))):]
        reach = None
        if last:
            reach = (max(max(p[1] for p in r) for r in last) if want > 0 else min(min(p[1] for p in r) for r in last))
        cache[(ex, side)] = (now, reach)
        return reach

    def _recent_unwinds(self, now: float, window_s: float = 90.0) -> set[str]:
        """Markets where a closing take went out lately: the position read may not show it yet."""
        rows = self.store.query("SELECT DISTINCT market_id FROM intents WHERE strategy='unwind' AND kind='take' "
                                "AND ts > ? AND status NOT IN ('rejected','failed','deferred')", (now - window_s,))
        return {r["market_id"] for r in rows}

    def _in_window(self, window: str) -> bool:
        """'HH:MM-HH:MM' in the display timezone (wraps past midnight)."""
        from datetime import datetime
        from zoneinfo import ZoneInfo

        try:
            a, b = window.split("-")
            t = datetime.fromtimestamp(self.clock(), ZoneInfo(self.cfg.general.display_tz)).strftime("%H:%M")
            return (a <= t < b) if a <= b else (t >= a or t < b)
        except Exception:
            return False

    def flow(self, now: float) -> dict[str, tuple[float, float, float, float]]:
        """Two-way flow of the wall markets (sigcup/flow.py), cached 10 minutes (your 17:50 B6)."""
        cache = self.__dict__.setdefault("_flow_cache", (0.0, {}))
        if now - cache[0] < 600:
            return cache[1]
        from .flow import two_way

        c = self.cfg.catcher
        base = self.__dict__.setdefault("_base_walls", [str(x) for x in c.wall_exchanges])
        rates = two_way(self.store, now, c.flow_hours, None, c.flow_min_shares)
        if c.dynamic_walls:
            # evening B5: walls wherever the flow is two-way (>= two_way_cap_rate an hour each way), plus your list
            extra = {ex for ex, r in rates.items() if min(r[:2]) >= c.two_way_cap_rate - 1e-9}
            c.wall_exchanges = sorted(set(base) | extra)
        self._flow_cache = (now, rates)
        return rates

    def race_flow(self, now: float) -> dict[str, tuple]:
        """Add-on 4 item 2: {exchange: (buy sweeps/h, sell sweeps/h, ...)} over the last catcher.race_cap_flow_hours of
        tape as of its last good coverage (item 9), sweeps >= catcher.flow_min_shares; cached 10 minutes."""
        from .flow import two_way

        cache = self.__dict__.get("_race_flow")
        if cache is not None and 0 <= now - cache[0] < 600:
            return cache[1]
        c = self.cfg.catcher
        try:
            rf = two_way(self.store, self.tape_now(now), c.race_cap_flow_hours, None, c.flow_min_shares)
        except Exception:
            rf = {}
        self._race_flow = (now, rf)
        return rf

    def _one_way(self, now: float) -> set[str]:
        """Wall markets whose minor direction is below catcher.one_way_rate sweeps an hour (with a tape)."""
        c = self.cfg.catcher
        rates = self.flow(now)
        if not rates:
            return set()  # no tape: nothing is called one-directional
        return {str(ex) for ex in c.wall_exchanges if min(rates.get(str(ex), (0.0, 0.0))[:2]) < c.one_way_rate - 1e-9}

    def _sweep_scores(self, now: float) -> dict[str, int]:
        """Extreme prints (<= 0.02 / >= 0.98) per exchange on the stored tape: catchers go to the most-swept
        markets first. Cached for 10 minutes; empty when no tape has been stored."""
        cache = self.__dict__.setdefault("_sweep_cache", (0.0, {}))
        if now - cache[0] < 600:
            return cache[1]
        try:
            rows = self.store.query("SELECT exchange_id, COUNT(*) n FROM t_trades WHERE (price <= 0.02 OR price >= 0.98) "
                                    "AND ts > ? GROUP BY exchange_id", (now - 86400,))
            scores = {r["exchange_id"]: r["n"] for r in rows}
        except Exception:  # no t_trades table yet
            scores = {}
        self._sweep_cache = (now, scores)
        return scores

    def _catchers(self, states: dict[str, MarketState], bankroll: float, live: bool, now: float,
                  cash: float | None = None) -> list[Intent]:
        """Plan every catcher level per race, size it (walls first, cash cap for far levels, FV cap for near
        ones), then place in order: wall markets first, then the most-swept (see strategies/catcher.py)."""
        c = self.cfg.catcher
        hold = self.cfg.unwind.hold_qty or {}
        hold_x = set(self.hold_markets(now)) if getattr(c, "dump_hold_by", None) else set()  # (10-12 210: the hold markets)
        walls = {str(x) for x in c.wall_exchanges}
        one_way = self._one_way(now)
        rates = self.flow(now)
        cap_fv = max(0.0, bankroll) * c.race_cap_pct / 100.0
        cap_cash = max(0.0, bankroll) * c.race_cash_cap_pct / 100.0
        used_fv: dict[str, float] = defaultdict(float)
        used_cash: dict[str, float] = defaultdict(float)
        used_ex: dict[str, float] = defaultdict(float)  # cash in each market's own position (21:2x decision 4 cap)
        always = {str(k): v for k, v in (c.always_fund or {}).items()}
        # overnight orders A2b/c: the repeated-size seller's sweeps (named markets always, others >= min_count lately)
        sf = c.seller_follow or {}
        seller = self.seller_sweeps(now) if sf else {}
        named = {str(x) for x in sf.get("named", [])}
        cut3 = self.tape_now(now) - float(sf.get("hours", 3.0)) * 3600.0  # item 9: the held tape's clock
        follow = {ex for ex, v in seller.items() if sum(1 for t, _ in v if t >= cut3) >= int(sf.get("min_count", 2))}
        lmax = self.cfg.lottery.max_fv
        self._seller_long = {ms.exchange_id for ms in states.values() if ms.fv.fv is not None and ms.fv.fv <= lmax + 1e-9
                             and any(t >= cut3 for t, _ in seller.get(ms.exchange_id, []))}
        # four-day orders: the wall fit (item 2), the recent sweeps (items 1 and 3), the fade class (item 4) and the
        # cheap-side stock (6b) - the last two have their own caps, outside the per-race cap (item 7)
        fit = self.wall_fit()
        swept2h, two_way6 = self.recent_sweeps(now)
        two_way24 = self.two_way_swept(now) if (c.coverage_first or c.cheap_flow) else set()
        resting = sorted({ms.exchange_id for ms in states.values() if any(o.open for o in ms.open_orders)})
        self._lists = {"swept2h": sorted(swept2h), "two_way6": sorted(two_way6), "two_way24": sorted(two_way24),
                       "resting": resting}
        swept_lists = (swept2h | two_way6 | two_way24) if c.coverage_first else set()
        cover_only = swept_lists - walls  # add-on 4 item 4: walls in every swept market, on the sides the fit has
        walls = walls | swept_lists
        fade_on = c.fade_fv_lo > 0 or c.fade_fv_hi < 1

        def fade_class(f: float | None) -> bool:
            return fade_on and f is not None and (f <= c.fade_fv_lo + 1e-9 or f >= c.fade_fv_hi - 1e-9)

        class_used = 0.0
        cheap_val = 0.0  # before-leaving item 1: the cheap-side stock at FV (reports)
        cheap_used = 0.0
        cs_used = 0.0  # 10-03 morning item 1: the cheap side's own stock at cost (its trim floor)
        cheap_used_ex: dict[str, float] = defaultdict(float)
        race_cs_used: dict[str, float] = {}  # (10-04 late afternoon item 4: cheap-contract stock at cost a race)
        cheap_q_ex: dict[str, tuple[float, float]] = {}  # item 3: (cheap-side shares, the whole position's shares)
        members: dict[str, list[MarketState]] = defaultdict(list)
        slow = self.slow_lots() if c.round_trip else None  # one book: the slow book's open lots at cost, per market+side
        qp_off = self.qp_reverted(now) if c.queue_priority else set()  # overnight Phase 3/6: markets taken off it
        rebid = {str(s.get("exchange")) for s in (self.cfg.unwind.order_sales or []) if s.get("rebid", True)}
        # (10-03 night item 8: after a bank-gains sale the entry bid rests where the dumps reach, bank_rebid_hours)
        rebid |= {str(ex) for ex, s in (self.__dict__.get("_bank_st") or {}).items()
                  if now - float((s or {}).get("at") or 0.0) < self.cfg.unwind.bank_rebid_hours * 3600.0}
        self._rt_used = 0.0
        rt_used_race: dict[str, float] = defaultdict(float)  # (10-03 item 5c: round-trip stock a race at cost)
        rt_used_ex: dict[str, float] = defaultdict(float)  # (10-04 phase 3: and a market)
        # 10-03 item 5c: round trips take new entries only while free cash is above rt_free_cash_pct of bankroll (back on
        # one point of bankroll over it after a stop, so a balance at the floor does not flip the bids every loop)
        rt_floor = max(0.0, bankroll) * c.rt_free_cash_pct / 100.0
        rt_gate = True
        busy = self.busy_state(time.time() if now is None else now)  # (10-04 add-on T4)
        if busy[0] is not None:
            self._busy_cash_watch(busy, bankroll, cash, now)
        if c.rt_free_cash_pct > 0 and busy[0] is not None:
            rt_gate = False  # (10-04 add-on T4: no new round-trip entries from the pre-load until the window ends)
            self._rt_gate_on = False
        elif c.rt_free_cash_pct > 0:
            was = self.__dict__.get("_rt_gate_on", True)
            line_ = rt_floor if was else rt_floor + max(0.0, bankroll) * 0.01
            rt_gate = cash is not None and cash > line_ + 1e-9
            if rt_gate != was:
                self.store.log("INFO", f"round trips (item 5c): new entries {'on' if rt_gate else 'off'} - free cash "
                                       f"{(cash or 0.0):,.0f} vs the {c.rt_free_cash_pct:g}% floor {rt_floor:,.0f}")
            self._rt_gate_on = rt_gate
        for ms in states.values():
            key = ms.race_key or f"m:{ms.market_id}"
            members[key].append(ms)
            pos = ms.position
            if c.cap_excludes_held:
                pos = held_excess(pos, float(hold.get(ms.market_id, 0) or 0))
            lq = self.__dict__.get("_lottery_cache", (0.0, {}))[1].get(ms.exchange_id, (0.0, 0.0))[0]
            if lq > 0:
                pos = held_excess(pos, lq)  # longshot tickets are not catches
            mq_ = float((self.__dict__.get("_mid_q") or {}).get(ms.exchange_id, 0.0) or 0.0)
            if mq_ and pos * mq_ > 0:
                pos = held_excess(pos, mq_)  # (10-05 item 6: the mid catcher's stock has its own caps)
            if ms.exchange_id in hold_x:
                pos = 0.0  # (10-12 210: a hold market's stock has its own caps - none of the catcher's)
            f = ms.fv.fv
            if pos and f is not None:
                value = f if pos > 0 else 1.0 - f
                cost = abs(pos) * (ms.avg_cost if ms.avg_cost else value)  # what the catch cost
                used_ex[ms.exchange_id] += cost
                cs = catcher.cheap_side(ms, self.cfg)
                if cs is not None and ((cs == "bid" and pos > 0) or (cs == "ask" and pos < 0)):
                    cheap_used += cost  # 6b stock (its own caps)
                    cs_used += cost
                    cheap_used_ex[ms.exchange_id] += cost
                    race_cs_used[key] = race_cs_used.get(key, 0.0) + cost  # (late afternoon item 4: the race's stock)
                    cheap_val += abs(pos) * value
                    cheap_q_ex[ms.exchange_id] = (abs(pos), abs(ms.position))
                    continue
                if fade_class(f) and ((f <= 0.5 and pos < 0) or (f > 0.5 and pos > 0)):
                    class_used += cost  # a fade position (the class cap)
                    continue
                if slow is not None:  # one book: what the slow book's lots do not hold is round-trip stock (fast caps)
                    fast = max(0.0, cost - slow.get((ms.exchange_id, "YES" if pos > 0 else "NO"), 0.0))
                    if fast > 0:
                        share = fast / cost
                        cheap_used += fast
                        cheap_used_ex[ms.exchange_id] += fast
                        cheap_val += abs(pos) * value * share
                        self._rt_used += fast
                        rt_used_race[key] += fast
                        rt_used_ex[ms.exchange_id] += fast
                        cost -= fast
                        if cost <= 1e-9:
                            continue
                        used_fv[key] += abs(pos) * value * (1.0 - share)
                        used_cash[key] += cost
                        continue
                used_fv[key] += abs(pos) * value
                used_cash[key] += cost
        plans: dict[str, list[catcher.Level]] = {}
        race_room: dict[str, float] = {}  # item 4: each race's cash cap less its positions at cost
        # 10-06 11:1x orders (deploy 190): the pinned dump markets whose dump bid falls back to the 72 h median dump reach
        pin_reach = ({str(x) for x in (c.dump_pin_reach or [])} & {str(x) for x in (c.dump_pin or [])}) if c.dump_on else set()
        self._pin_reach_hb = {}
        for key, mss in members.items():
            levels: list[tuple[MarketState, catcher.Level]] = []
            for ms in mss:
                if catcher.usable(ms, self.cfg, live) and ms.exchange_id not in hold_x:  # (210: a hold market's own walls)
                    fm = (fit.get(ms.exchange_id) or {}) if fit is not None else None
                    # one book: no new wall, ladder or far/near entries (the slow book), fades stay
                    lvs = [] if c.slow_book_off else catcher.plan_levels(ms, self.cfg, wall=ms.exchange_id in walls, fit=fm)
                    spec = always.get(ms.exchange_id)
                    fl = (catcher.fade_level(ms, self.cfg, fm) if (fm is not None and not spec and not c.fade_entries_off
                                                                 and ms.exchange_id not in {str(x) for x in c.fade_exclude})
                          else None)  # (10-03 item 2: RI Senate R an ordinary fast-book market, no fade; 193: fades off)
                    if spec:  # 21:2x decision 4: this side is the always-funded ladder, nothing else
                        sd = str(spec.get("side", "ask"))
                        band = catcher.always_ladder(ms, self.cfg, spec, self._sweep_reach(ms.exchange_id, sd, spec, now))
                        for lv in band:
                            lv.fade = fade_class(ms.fv.fv)  # RI Senate R: a near-certain fade too (item 4: 20%)
                        if c.slow_book_off:
                            band = [lv for lv in band if lv.fade]
                        lvs = [lv for lv in lvs if lv.side != sd] + band
                    elif (ms.exchange_id in named or ms.exchange_id in follow) and not c.slow_book_off:  # A2b/c
                        nm = ms.exchange_id in named
                        rs = [r for t, r in seller.get(ms.exchange_id, []) if nm or t >= cut3]
                        slv = catcher.seller_level(ms, self.cfg, rs, max_bid=float(sf.get("max_bid", 0.90)),
                                                   rank=(1 if nm else 2, 0.0))
                        if slv is not None:
                            lvs = [lv for lv in lvs if lv.side != "bid"] + [slv]
                    elif fl is not None:  # four-day item 4: the fade replaces that side
                        lvs = [lv for lv in lvs if lv.side != fl.side] + [fl]
                    if c.cheap_flow:  # orders after R1-R4 item 3 (replaces the 6b bids)
                        f0 = ms.fv.fv
                        reach = self.cheap_reach(ms, now)
                        if ms.exchange_id in rebid and reach is not None and len(reach) > 5 and not reach[5]:
                            # 10-03 evening item 6: by order, the cheap-side bid rests where the dumps typically reach
                            # (the median) there, also while the bracket is not positive
                            reach = tuple(reach[:4])
                        # (10-02 night fix) never where it would close the stock held here worse than its FV - 1077:
                        # a YES bid at 0.09 (FV 0.009) would have sold the RI fade's NO stock at 0.91 (FV 0.991), not
                        # at its buy-back near FV
                        new_c = [lv for lv in catcher.cheap_open(ms, self.cfg, reach,
                                                                 qp=c.queue_priority and ms.exchange_id not in qp_off)
                                 if not (c.cheap_close_guard and f0 is not None
                                         and ((lv.side == "bid" and ms.position < -1e-9 and lv.price > f0 + 1e-9)
                                              or (lv.side == "ask" and ms.position > 1e-9 and lv.price < f0 - 1e-9)))]
                        if not new_c and ms.exchange_id in pin_reach:
                            # 10-06 11:1x orders (deploy 190): a pinned dump market whose entry formula has no bracket -
                            # its dump bid at the median dump reach over dump_pin_reach_h hours
                            lv_p = self.dump_pin_level(ms, now)
                            if lv_p is not None and not (c.cheap_close_guard and f0 is not None and (
                                    (lv_p.side == "bid" and ms.position < -1e-9 and lv_p.price > f0 + 1e-9)
                                    or (lv_p.side == "ask" and ms.position > 1e-9 and lv_p.price < f0 - 1e-9))):
                                new_c = [lv_p]
                        lvs += new_c
                    else:
                        lvs += catcher.cheap_bids(ms, self.cfg, fm)  # 6b
                    if c.round_trip and c.rt_entries and rt_gate:  # one book 4b: the round-trip order on each side the
                        # cheap side does not hold (10-03 evening item 2: none while rt_entries is off; item 5c: none
                        # while free cash is at or under its floor)
                        rt = self.rt_reach(ms, now)
                        if rt:
                            cs0 = catcher.cheap_side(ms, self.cfg)
                            for sd in ("bid", "ask"):
                                if (sd == cs0 and c.cheap_flow) or any(lv.side == sd and lv.fade for lv in lvs):
                                    continue  # the cheap side's own order, or a fade holds this side
                                if c.rt_close_guard and ((sd == "bid" and ms.position < -1e-9) or (sd == "ask" and ms.position > 1e-9)):
                                    continue  # it would close the stock held here: its exits (or the release) do that
                                lvs += catcher.rt_open(ms, self.cfg, rt.get(sd), sd,
                                                       qp=c.queue_priority and ms.exchange_id not in qp_off,
                                                       min_edge_pts=(c.rt_mid_edge_pts if (c.rt_mid_edge_pts
                                                                                         and self.rt_mid(ms)) else None))
                    if ms.exchange_id in cover_only:  # coverage: only the sides its wall fit has (both where both)
                        lvs = [lv for lv in lvs if not (lv.kind == "wall" and lv.rank == (4, 0.0) and not lv.fade
                                                        and fm is not None and not fm.get(lv.side))]
                    if c.cheap_yes_gain or c.cheap_no_off:  # 10-05 17:2x item 5: no cheap entry where it may not bid
                        lvs = [lv for lv in lvs if not (is_cheap_lv(lv) and self._cheap_barred(ms.exchange_id, lv.side, now))]
                    if c.cheap_no_kalshi_pts > 0:  # 10-05 evening B10: no NO entry over Kalshi's NO price + the floor
                        lvs = [lv for lv in lvs if not (is_cheap_lv(lv) and lv.side == "ask"
                                                        and self.no_floor_refuses(ms, float(lv.price), now))]
                    for lv in lvs:  # four-day item 3: two-way markets first, then edge per cash per hour
                        if lv.rank == (4, 0.0) and lv.kind == "wall" and ms.exchange_id in swept_lists:
                            lv.rank = (3.5, -lv.epch)  # add-on 4 item 4: every swept market before depth anywhere
                        if lv.rank == (4, 0.0):
                            lv.rank = ((4, 0 if ms.exchange_id in two_way6 else 1, -lv.epch) if lv.kind == "wall"
                                       else (5, 0, -lv.edge))
                    levels += [(ms, lv) for lv in lvs]
            certain = any(m.fv.fv is not None and (m.fv.fv >= c.certain_fv - 1e-9 or m.fv.fv <= 1 - c.certain_fv + 1e-9)
                          for m in mss)
            race_pct = c.race_cash_cap_certain_pct if certain else c.race_cash_cap_pct
            race_walls = [m.exchange_id for m in mss if m.exchange_id in walls]
            if c.race_cap_flow_hours > 0:  # add-on 4 item 2: 30% where a market is two-way > 1/h each way (6 h), else 10%
                rf = self.race_flow(now)
                two = any(min(rf.get(m.exchange_id, (0.0, 0.0))[:2]) > c.two_way_cap_rate + 1e-9 for m in mss)
                race_pct = c.two_way_cash_cap_pct if two else c.race_cash_cap_pct
            else:
                if race_walls and all(ex in one_way for ex in race_walls):
                    race_pct = min(race_pct, c.one_way_cash_cap_pct)  # 17:50 B6: one-directional: catches park
                if race_walls and any(min(rates.get(ex, (0.0, 0.0))[:2]) >= c.two_way_cap_rate - 1e-9 for ex in race_walls):
                    race_pct = max(race_pct, c.two_way_cash_cap_pct)  # evening B6: two-way > 1/h each way: 30%
            race_cap = max(0.0, bankroll) * race_pct / 100.0
            room = max(0.0, race_cap - used_cash[key])
            race_room[key] = room
            # 21:2x decision 4: the always-funded ladders first, each within its own cap (its position included)
            def in_room(lv) -> bool:  # seller walls, and an always-funded ladder that is not a fade (fades off)
                return lv.first and (lv.rank[0] in (1, 2) or (lv.rank[0] == 0 and not lv.fade))

            for ex in {ms.exchange_id for ms, lv in levels if in_room(lv)}:
                lad = [(ms, lv) for ms, lv in levels if in_room(lv) and ms.exchange_id == ex]
                cap_ex = max(0.0, bankroll) * float((always.get(ex) or sf).get("cap_pct", 10.0)) / 100.0
                cash_l = max(0.0, min(room, cap_ex - used_ex.get(ex, 0.0)))
                for ms, lv in lad:
                    cp = catcher.cash_px(lv.side, lv.price)
                    lv.qty = int(min(c.max_level_qty, cash_l * lv.weight / max(cp, 0.005)))
                    room -= lv.qty * cp
                room = max(0.0, room)
            far = [x for x in levels if x[1].kind != "near"]
            wl = [x for x in far if x[1].kind == "wall" and not x[1].first and not x[1].fade]
            for ms, lv in levels:
                if lv.first and (lv.rank[0] == -1 or (lv.rank[0] == 0 and lv.fade)):
                    lv.qty = 0  # 6b stock and the RI R fade bands are sized below (their own caps)
            share_w = room / max(1, len(wl))  # the race's wall levels split its cash cap (each up to its sweep size)
            for ms, lv in wl:
                cp = catcher.cash_px(lv.side, lv.price)
                lv.qty = int(min(lv.want, c.max_level_qty, share_w / max(cp, 0.005)))
                room -= lv.qty * cp
            generic = [x for x in far if x[1].kind == "far"]
            share = room / max(1, len(generic))
            for ms, lv in generic:
                lv.qty = int(min(lv.want, c.max_level_qty, share / max(catcher.cash_px(lv.side, lv.price), 0.005)))
            near = [x for x in levels if x[1].kind == "near"]
            share_fv = max(0.0, cap_fv - used_fv[key]) / max(1, len(near))
            for ms, lv in near:
                f = ms.fv.fv or 0.0
                value = f if lv.side == "bid" else 1.0 - f  # what a filled share is worth at FV
                lv.qty = int(min(lv.want, c.max_level_qty, share_fv / max(value, 0.01)))
            for ms, lv in levels:
                plans.setdefault(ms.market_id, []).append(lv)
        self._race_room = race_room
        # four-day 6b: cheap-side bids, <= cheap_market_pct per market and cheap_total_pct in all (holdings included)
        bank = max(0.0, bankroll)
        cheap_left = bank * c.cheap_total_pct / 100.0 - cheap_used
        over_budget = self.close_giveaway(now) >= self.cfg.unwind.release_giveaway_budget
        by_ex_cheap: dict[str, list] = defaultdict(list)
        for mid, lvs in plans.items():
            for lv in lvs:
                if lv.rank[0] == -1:
                    by_ex_cheap[states[mid].exchange_id].append(lv)
        if c.cheap_alternate:
            # 10-04 late afternoon item 3: when any limit forces a choice the cheap side's bids alternate NO and YES by rank -
            # the NO side's best, the YES side's best, the NO side's second ... (each side by its own rank: return on cash
            # per hour). The alternating place is the level's rank from here on: the sizing, the resting budget, the
            # placements; a trim takes the last place first
            for sd_, off_ in (("ask", 0), ("bid", 1)):
                side_lv = sorted((lv for lvs in by_ex_cheap.values() for lv in lvs if is_cheap_lv(lv) and lv.side == sd_),
                                 key=lambda v: v.rank)
                for k_, lv in enumerate(side_lv):
                    lv.rank = (-1, float(2 * k_ + off_))
        self._cheap_sides_watch(states, now)
        # 10-04 morning item 1: the band (mid past the old limits) - a market's cheap-side bid only fills its room under the
        # band's market cap (the stock and the ladder's share taken off), and the band's total once it trims
        band = (self.band_state(states, bankroll, now)
                if (c.cheap_flow and c.cheap_bid_market_pct > 0
                    and (c.cheap_band_market_pct > 0 or c.cheap_band_total_pct > 0)) else None)
        self._band = band
        # 10-04 late afternoon item 4: the cheap side's and the ladder's stock across all legs of one race <= cheap_race_pct of
        # bankroll at cost. A race's cheap-side bids, ladder entries and flow takes together only fill its room: the
        # ladder's resting entries are counted first, the cheap side's bids are sized in rank order inside what is left,
        # the ladder's new entries and the flow takes inside what the bids leave. Nothing is sold to get under
        race = None
        if c.cheap_flow and c.cheap_bid_market_pct > 0 and c.cheap_race_pct > 0:
            rest_r: dict[str, float] = defaultdict(float)
            for m_ in states.values():
                for od in m_.open_orders:
                    qm = m_.quote_meta.get(od.order_id)
                    if od.open and od.yes_price is not None and qm is not None and qm.strategy.startswith("touch:e"):
                        rest_r[m_.race_key or f"m:{m_.market_id}"] += od.quantity * (
                            od.yes_price if od.is_yes_bid else 1.0 - od.yes_price)
            by_r: dict[str, float] = {}  # (10-09 22:0x A70 at 1.5x: catcher.cheap_race_pct_by - a race's own cap)
            for ex_o, pct_o in (c.cheap_race_pct_by or {}).items():
                m_o = next((m_ for m_ in states.values() if m_.exchange_id == str(ex_o)), None)
                if m_o is not None:
                    rk_o = m_o.race_key or f"m:{m_o.market_id}"
                    by_r[rk_o] = max(by_r.get(rk_o, 0.0), bank * float(pct_o) / 100.0)
            race = {"ts": now, "cap": bank * c.cheap_race_pct / 100.0, "used": dict(race_cs_used), "rest": dict(rest_r),
                    "left": {}, "bids": {}, "cap_by": by_r}
        self._race_cap = race
        # 10-05 orders item 7 (dump size): the dump list (kv 'dump_markets'), each market's ranked size in cash (its bid by
        # its rank, its own stock aside), the bids sized by it this loop, the listed markets with the cases and those short
        dump = self.dump_markets(now) if (c.cheap_flow and c.cheap_bid_market_pct > 0) else {}
        dump_dropped = set(self.__dict__.get("_dump_dropped") or ())
        nom_ex: dict[str, float] = {}
        dump_bids: dict[str, dict] = {}
        dump_ok: dict[str, int] = {}
        dump_no: dict[str, int | None] = {}
        dump_x_stock = [0.0]  # (item 7c: the dump markets' stock past their bid size, at cost)
        if c.cheap_flow and c.cheap_bid_market_pct > 0:
            # add-on 4 item 1: resting bids cheap_bid_market_pct per market (never past a market's held cap), the most
            # two-way markets first, cheap_bid_total_pct in all; the held stock is what the caps count; once it
            # reaches cheap_trim_frac of the total cap the bids with the least expected value go first until the rest
            # fits under the cap; none while old lots hold over half the cap or the stock fills the cap
            cc = self.cheap_cap(bankroll, now, cheap_used, cheap_used_ex, cheap_q_ex)
            self._cheap_used_ex = dict(cheap_used_ex)  # (step 4: the flow takes' per-market room)
            brake = self.fast_brake(now)  # amendment item 2: every bid x 0.5 while the round trips' 6 h is negative
            per_m = bank * self.tuned(now, "bid_market_pct", c.cheap_bid_market_pct) / 100.0 * brake["factor"]  # (Phase 6)
            # 10-03 morning item 2: the cap (cap_total, the env's 90%) counts only the stock bought above FV; the stock
            # bought under FV has its own cap, under_fv_cap_pct (50%) of bankroll at cost. Each bucket keeps the trim
            # (at cheap_trim_frac of its cap the bids with the least expected value go first) and stops at its cap; an
            # entry goes to the under bucket when its price is under FV now. under_fv_cap_pct 0 = one cap for all
            split = self.fv_split(states, now, cheap_used) if c.under_fv_cap_pct > 0 else None
            if split is None:
                caps = {"all": (cheap_used, cc["cap_total"])}
            else:
                caps = {"above": (split[0], cc["cap_total"]), "under": (split[1], bank * c.under_fv_cap_pct / 100.0)}

            def bucket(lv) -> str:
                return "all" if split is None else ("under" if lv.edge > 1e-9 else "above")

            bk: dict[str, dict] = {}
            for k, (used, cap) in caps.items():
                tr = used >= cap * c.cheap_trim_frac - 1e-9
                # amendment item 1 (10-02 pm): cheap_bid_total_pct 0 = no total of its own (the resting-cash multiple)
                lim = (max(0.0, cap - used) if tr
                       else bank * c.cheap_bid_total_pct / 100.0 if c.cheap_bid_total_pct > 0 else float("inf"))
                bk[k] = {"used": used, "cap": cap, "trim": tr, "limit": lim, "left": lim if not tr else float("inf"),
                         "stop": used >= cap - 1e-9, "placed": []}
            deep_cap = bank * c.deep_market_pct / 100.0 if c.deep_market_pct > 0 else 0.0  # overnight Phase 4
            # 10-03 morning item 1: the cheap side's bids first, and not trimmed while the cheap side's own stock is
            # under cheap_trim_floor_pct of bankroll (they still stop at their bucket's cap)
            exempt_on = c.cheap_trim_floor_pct > 0 and cs_used < bank * c.cheap_trim_floor_pct / 100.0 - 1e-9
            # 10-03 morning item 8: the tuning loop's bid budget per play (kv 'tune' budget, % of bankroll; none = no limit)
            # (10-04 pm, catcher.cheap_budget_off: the frozen budget no longer caps the cheap side - its own caps do)
            bud = {} if c.cheap_budget_off else ((self.__dict__.get("_tune") or (0, {}))[1].get("budget") or {})
            bud_left = {str(k): bank * float(v) / 100.0 for k, v in bud.items() if v is not None}
            nx_sold = self.noexit_sold(now)  # 10-04 evening item 6b: markets the no-exit rule sold in lately
            nx_hits: dict[str, list] = {}

            def order(kv) -> tuple:
                r = min((lv.rank for lv in kv[1] if is_cheap_lv(lv)), default=min(lv.rank for lv in kv[1]))
                no1 = 0 if (c.cheap_no_first and not c.cheap_alternate
                            and any(is_cheap_lv(lv) and lv.side == "ask" for lv in kv[1])) else 1
                return (0 if any(is_cheap_lv(lv) for lv in kv[1]) else 1, no1, r) if c.cheap_first else (0, no1, r)

            # 10-03 evening item 3: evidence scales size - a market with fewer than evidence_min_sweeps sweeps buying its
            # cheap contract in evidence_hours keeps its stock under evidence_cap_pct of bankroll at cost
            ev_on = c.evidence_min_sweeps > 0 or c.evidence_min_cases > 0
            evid = self.evidence(now) if ev_on else {}
            ev_cap = bank * c.evidence_cap_pct / 100.0
            st_ex = {m.exchange_id: m for m in states.values()}
            thin: dict[str, int] = {}
            # 10-03 item 5a: the markets with rebound_min+ independent rebounds over evidence_hours (their cheap side)
            proven: dict[str, int] = {}
            if c.rebound_min > 0:
                for ex in by_ex_cheap:
                    n_rb = self.rebounds(st_ex[ex], now) if ex in st_ex else None
                    if n_rb is not None and n_rb >= c.rebound_min:
                        proven[ex] = n_rb
            # 10-03 item 5c: the round trips last - sized after every cheap-side level, from the free cash above the
            # floor, rt_race_pct of bankroll a race (their stock included), outside the tuning loop's budget
            rt_last = c.rt_free_cash_pct > 0
            rt_idle = max(0.0, float(cash or 0.0) - rt_floor) if rt_last else float("inf")
            rt_race_left: dict[str, float] = {}
            rt_mkt_left: dict[str, float] = {}  # (10-04 phase 3)
            rt_mid_ex = {m.exchange_id for m in states.values() if c.rt_mid_market_pct > 0 and self.rt_mid(m)}
            race_of = {m.exchange_id: (m.race_key or f"m:{m.market_id}") for m in states.values()}
            room_ex: dict[str, list[float]] = {}
            no_up: list[str] = []  # (10-04 morning item 2: the near-certain markets raised without the rebound test)
            # 10-05 orders item 7c: the extra at cost - a dump market's cheap-side stock past its bid size (12% where the
            # rebound or the NO raise applies, the tuned size elsewhere; in the band its 8% less the ladder's share) is the
            # stock the extras bought; it counts in its race and in all with the extras sized below
            dump_x_race: dict[str, float] = defaultdict(float)
            dump_x_all = [0.0]
            band_side_done: set[str] = set()  # (10-06 18:3x A24: the band's sides that have a bid this loop)
            for ex_d in dump:
                s_d = cheap_used_ex.get(ex_d, 0.0)
                if s_d <= 0 or st_ex.get(ex_d) is None:
                    continue
                pm_d = per_m
                if ex_d in proven or (c.cheap_no_raise and catcher.cheap_side(st_ex[ex_d], self.cfg) == "ask"
                                      and not (band is not None and ex_d in band["markets"])):
                    pm_d = max(per_m, bank * c.rebound_bid_pct / 100.0 * brake["factor"])
                if band is not None and ex_d in band["markets"]:
                    pm_d = min(pm_d, float((band.get("nom_ex") or {}).get(ex_d, pm_d)))
                if s_d > pm_d:
                    dump_x_race[race_of.get(ex_d, ex_d)] += s_d - pm_d
                    dump_x_all[0] += s_d - pm_d
            dump_x_stock[0] = dump_x_all[0]
            for pass_ in ((0, 1) if rt_last else (None,)):
                for ex, lvs in sorted(by_ex_cheap.items(), key=order):
                    if ex not in room_ex:
                        pm_, capm_ = per_m, cc["cap_market"]
                        # 10-04 morning item 2: a near-certain market (NO the cheap contract, outside the band) takes the
                        # raise without the rebound-count test
                        if (c.cheap_no_raise and ex not in proven and st_ex.get(ex) is not None
                                and catcher.cheap_side(st_ex[ex], self.cfg) == "ask"
                                and not (band is not None and ex in band["markets"])):
                            no_up.append(ex)
                        if ex in proven or ex in no_up:  # item 5a: bids to rebound_bid_pct, held stock to rebound_market_pct
                            pm_ = max(per_m, bank * c.rebound_bid_pct / 100.0 * brake["factor"])
                            capm_ = max(capm_, bank * c.rebound_market_pct / 100.0)
                        nom_ex[ex] = pm_
                        cash_m = max(0.0, min(pm_, capm_ - cheap_used_ex.get(ex, 0.0)))
                        deep_m = max(0.0, min(pm_, deep_cap - cheap_used_ex.get(ex, 0.0))) if deep_cap else 0.0
                        if ev_on and st_ex.get(ex) is not None:
                            cs_e = catcher.cheap_side(st_ex[ex], self.cfg)
                            nb, nd = (evid or {}).get(ex, (0, 0))
                            n_ev = nb if cs_e == "bid" else nd if cs_e == "ask" else nb + nd
                            # (10-03 night item 4: fewer independent cases - entry-side sweeps in the formula's window -
                            # than evidence_min_cases is thin evidence too)
                            rr_ = self.cheap_reach(st_ex[ex], now) if c.evidence_min_cases else None
                            n_cases = None if not rr_ else int(rr_[2] if cs_e == "bid" else rr_[3])
                            if evid is None or n_ev < c.evidence_min_sweeps or (
                                    c.evidence_min_cases and (n_cases is None or n_cases < c.evidence_min_cases)):
                                room_e = max(0.0, ev_cap - cheap_used_ex.get(ex, 0.0))
                                cash_m, deep_m = min(cash_m, room_e), min(deep_m, room_e)
                                thin[ex] = n_ev if not c.evidence_min_cases else [n_ev, n_cases]
                        room_ex[ex] = [cash_m, deep_m]
                    cash_m, deep_m = room_ex[ex]
                    for lv in (sorted(lvs, key=lambda x: not is_cheap_lv(x)) if c.cheap_first else lvs):
                        rt_lv = rt_last and not is_cheap_lv(lv)
                        if pass_ is not None and (pass_ == 1) != rt_lv:
                            continue  # (item 5c: the cheap side's levels in the first pass, the round trips in the second)
                        b = bk[bucket(lv)]
                        exempt = exempt_on and is_cheap_lv(lv)
                        pk = "cheap" if is_cheap_lv(lv) else "roundtrip"
                        cp = catcher.cash_px(lv.side, lv.price)
                        stop = cc["old_half_cap_stop"] or b["stop"]
                        # Phase 4: an entry deep_pts+ under FV may fill the market's stock to the deep cap (30%)
                        room = max(cash_m, deep_m) if (deep_cap and lv.edge >= c.deep_pts / 100.0 - 1e-9) else cash_m
                        caps_ = {"a per-market cap": room}  # (10-06 14:2x A20: what cut this bid, with the amounts)
                        if not (exempt and b["trim"]):
                            room = min(room, b["left"])
                            caps_["the total cap"] = b["left"]
                        if pk in bud_left and not rt_lv:  # item 8: inside the play's bid budget
                            room = min(room, bud_left[pk])
                            caps_["the play's budget"] = bud_left[pk]
                        rk_ = race_of.get(ex, ex)
                        if rt_lv:  # item 5c: the free cash above the floor, rt_race_pct a race
                            if rk_ not in rt_race_left:
                                rt_race_left[rk_] = (max(0.0, bank * c.rt_race_pct / 100.0 - rt_used_race.get(rk_, 0.0))
                                                     if c.rt_race_pct > 0 else float("inf"))
                            room = min(room, rt_idle, rt_race_left[rk_])
                            caps_["free cash"], caps_["the race cap"] = rt_idle, rt_race_left[rk_]
                            if c.rt_mid_market_pct > 0 and ex in rt_mid_ex:  # (10-04 phase 3: a mid-priced market's cap)
                                if ex not in rt_mkt_left:
                                    rt_mkt_left[ex] = max(0.0, bank * c.rt_mid_market_pct / 100.0 - rt_used_ex.get(ex, 0.0))
                                room = min(room, rt_mkt_left[ex])
                                caps_["a per-market cap"] = min(caps_["a per-market cap"], rt_mkt_left[ex])
                        in_bd = band is not None and ex in band["markets"] and is_cheap_lv(lv)
                        # (10-06 18:3x A24: a pinned dump market is outside the band's total; the first band bid of each side this loop is
                        # not bound by the total - its ranked size: a dump extra on it keeps to the total as before)
                        bd_out = in_bd and ex in (band.get("pinned_out") or {})
                        bd_side = "YES" if lv.side == "bid" else "NO"
                        bd_free = in_bd and c.cheap_band_side_room and bd_side not in band_side_done
                        if in_bd:  # (10-04 morning item 1: the band's market cap and, once it trims, its total)
                            tot_ = float("inf") if (bd_out or bd_free) else band["left"]
                            room = min(room, band["room_ex"].get(ex, 0.0), tot_)
                            caps_["the band's market cap"] = band["room_ex"].get(ex, 0.0)
                            if tot_ != float("inf"):
                                caps_["the band's total"] = tot_
                        in_rc = race is not None and is_cheap_lv(lv)
                        rc_bound = False
                        if in_rc:  # (late afternoon item 4: the race's room)
                            if rk_ not in race["left"]:
                                race["left"][rk_] = max(0.0, race["cap_by"].get(rk_, race["cap"]) - race["used"].get(rk_, 0.0)
                                                        - race["rest"].get(rk_, 0.0))
                            rc_bound = race["left"][rk_] < room - 1e-9
                            room = min(room, race["left"][rk_])
                            caps_["the race cap"] = min(caps_.get("the race cap", float("inf")), race["left"][rk_])
                        # 10-05 orders item 7 (dump size): in a dump market with the cases the cheap-side bid is its ranked
                        # size - the bid as every rule above sizes it - plus the extra: the market's measured extra at the
                        # bid's price, at most (dump_mult - 1) x the ranked size. The per-market caps (cash_m: the bid's, the
                        # held stock's, the thin-evidence cap; the band's market cap) limit the ranked size only. On the
                        # extra (7c): dump_race_pct of bankroll a race and dump_total_pct over all dump markets, at cost -
                        # their stock past a market's bid size counts with the extras resting. On the whole bid (7d): the
                        # race cap, and the total cap and the band's total held strictly (the stock plus this one bid never
                        # passes them, also before their trim line)
                        ranked_room = room
                        x_d = 0.0
                        dm = dump.get(ex) if (dump and is_cheap_lv(lv) and ex in nom_ex
                                              and not (stop or cc["old_half_cap_stop"])) else None
                        if dm is not None:
                            rr_d = self.cheap_reach(st_ex[ex], now) if ex in st_ex else None
                            n_d = None if not rr_d else int(rr_d[2] if lv.side == "bid" else rr_d[3])
                            if ex in pin_reach and ex in st_ex:  # (190: its cases over dump_pin_reach_h too)
                                rh_ = self.dump_reach_h(st_ex[ex], now, c.dump_pin_reach_h) or {}
                                n_h = int(rh_.get("n_dump" if lv.side == "bid" else "n_buy") or 0)
                                n_d = n_h if n_d is None else max(n_d, n_h)
                            if n_d is None or n_d < c.dump_min_cases:
                                dump_no[ex] = n_d
                                dm = None
                        if dm is not None:
                            dump_ok[ex] = n_d
                            r_d = max(0.0, ranked_room)
                            ext_sh = float(dm.get("extra") or 0.0)
                            x_d = min((c.dump_mult - 1.0) * r_d, ext_sh * cp)
                            bound = "5x the ranked size" if (c.dump_mult - 1.0) * r_d <= ext_sh * cp else "the extra"
                            for lim_, why_ in ((bank * c.dump_race_pct / 100.0 - dump_x_race[rk_], "the extra's cap a race"),
                                               (bank * c.dump_total_pct / 100.0 - dump_x_all[0], "the extra's cap in all"),
                                               (b["cap"] - b["used"] - r_d, "the total cap"),
                                               (float("inf") if (exempt and b["trim"]) else b["left"] - r_d, "the total cap"),
                                               ((band["cap_t"] - band["used"] - r_d) if (in_bd and not bd_out) else float("inf"), "the band's total"),
                                               ((band["left"] - r_d) if (in_bd and not bd_out) else float("inf"), "the band's total"),
                                               ((race["left"][rk_] - r_d) if in_rc else float("inf"), "the race cap")):
                                if lim_ < x_d:
                                    x_d, bound = max(0.0, lim_), why_
                            if x_d >= 25.0 and r_d >= 25.0:
                                room = r_d + x_d
                            else:
                                dm, x_d = None, 0.0  # (no ranked bid to size, or no extra worth a write: an ordinary bid)
                        # 10-04 evening decisions item 6b: after a no-exit sale here the cheap side does not bid that contract
                        # in this market at or above the sale price for unwind.noexit_rebid_h
                        nx_rec = nx_sold.get(ex) if (nx_sold and is_cheap_lv(lv)) else None
                        nx_block = (nx_rec is not None and nx_rec[1] == ("YES" if lv.side == "bid" else "NO")
                                    and cp >= float(nx_rec[2]) - 1e-9)
                        if nx_rec is not None:
                            lv.no_hold = True  # (10-05 item 5: no resting bid is held near a level a no-exit sale limits)
                        if nx_block:
                            nx_hits[ex] = [round(cp, 3), round(float(nx_rec[2]), 3)]
                        mlq_ = int((c.max_level_qty_by or {}).get(ex, c.max_level_qty))  # (10-09 22:0x A70 at 1.5x: its own)
                        lv.qty = 0 if (stop or nx_block) else int(min(mlq_, max(0.0, room) / max(cp, 0.005)))
                        jc_ = (c.dump_join_level_cash or {}).get(ex)  # (10-09 22:0x A54 joins: a joined market's level cash)
                        if jc_ is not None and is_cheap_lv(lv) and lv.qty * cp > float(jc_) + 1e-6:
                            lv.qty = int(float(jc_) / max(cp, 0.005))
                            caps_["the join's level cash (A54)"] = float(jc_)
                            if dm is not None:
                                x_d = max(0.0, min(x_d, lv.qty * cp - max(0.0, ranked_room)))
                                bound = "the join's level cash (A54)"
                        bind_ = min(caps_.items(), key=lambda kv_: kv_[1])[0]
                        lv.cut = {"by": ("stopped (the old lots' half cap or the bucket's cap)" if stop else "a no-exit sale here" if nx_block
                                         else "the order cap" if lv.qty >= mlq_ else bind_),
                                  "caps": {k_: round(max(0.0, v_), 2) for k_, v_ in caps_.items() if v_ != float("inf")}}
                        if dm is not None:
                            lv.cut["dump"] = {"ranked": round(max(0.0, ranked_room), 2), "extra": round(x_d, 2)}
                        if lv.qty * cp < 25.0:
                            lv.qty = 0  # not worth a write
                        # (item 7: the ranked size is what the per-market rooms give up; the rest of the bid is the extra)
                        in_caps = min(lv.qty * cp, max(0.0, ranked_room)) if dm is not None else lv.qty * cp
                        lv.dump_cash = lv.qty * cp - in_caps
                        if dm is not None and lv.qty and lv.dump_cash > 1.0:
                            if lv.qty >= mlq_:
                                bound = "the order cap"
                            lv.trimmed = True  # (a resting one kept at most 10% over its size: the caps that stay hold)
                            dump_x_race[rk_] += lv.dump_cash
                            dump_x_all[0] += lv.dump_cash
                            dump_bids[ex] = {"side": "YES" if lv.side == "bid" else "NO", "px": round(lv.price, 3), "qty": lv.qty,
                                             "cash": round(lv.qty * cp, 2), "ranked": round(in_caps, 2),
                                             "extra_cash": round(lv.dump_cash, 2), "extra": round(float(dm.get("extra") or 0.0)),
                                             "cases": n_d, "bound": bound, "race": rk_}
                        else:
                            lv.dump_cash = 0.0
                        if is_cheap_lv(lv) and (ex in dump or ex in dump_dropped):
                            # (item 7: a market on the dump list, or dropped from it at the last recompute, may have a
                            # dump-size order resting - one more than 10% over the size wanted now is placed again)
                            lv.trimmed = True
                        if in_bd:
                            band["room_ex"][ex] = band["room_ex"].get(ex, 0.0) - in_caps
                            if not bd_out:  # (A24: a pinned dump market's bid is outside the band's total)
                                band["left"] -= lv.qty * cp
                            if lv.qty > 0:
                                band_side_done.add(bd_side)
                            lv.trimmed = True  # (a resting one kept at most 10% over its size: the cap holds)
                        if in_rc:
                            race["left"][rk_] -= lv.qty * cp
                            if rc_bound:
                                lv.trimmed = True
                        cash_m -= in_caps
                        deep_m -= in_caps
                        b["left"] -= lv.qty * cp
                        if pk in bud_left and not rt_lv:
                            bud_left[pk] -= lv.qty * cp
                        if rt_lv:
                            rt_idle -= lv.qty * cp
                            rt_race_left[rk_] -= lv.qty * cp
                            if ex in rt_mkt_left:
                                rt_mkt_left[ex] -= lv.qty * cp
                            lv.trimmed = True  # (a resting one kept at most 10% over its size: the floor holds)
                        if lv.qty:
                            b["placed"].append((lv, lv.qty * cp, exempt))
                    room_ex[ex] = [cash_m, deep_m]
            tot = 0.0
            for b in bk.values():
                tb = sum(x[1] for x in b["placed"])
                # at the trim: the least EV first (item 5c: the round trips before any cheap-side bid; 10-04 add-on T1: the
                # least return on cash per hour first)
                for lv, cost, ex_ in sorted(b["placed"], key=lambda x: (
                        0 if (rt_last and not is_cheap_lv(x[0])) else 1,
                        1 if (c.cheap_no_first and not c.cheap_alternate and x[0].side == "ask") else 0,
                        # (late afternoon item 3: alternating - the last place goes first)
                        (-x[0].rank[1] if (c.cheap_alternate and is_cheap_lv(x[0]))
                         else x[0].roch if (c.cheap_rank_roch and x[0].roch is not None) else x[0].ev))):
                    if tb <= b["limit"] + 1.0:  # (a unit of cash for rounding)
                        break
                    if ex_:
                        continue  # item 1: a cheap-side bid is not trimmed under the floor
                    lv.qty = 0
                    lv.cut = {**(lv.cut or {}), "by": "the total cap (its trim: the least valuable bids go first)"}
                    tb -= cost
                b["bids"] = tb
                tot += tb
            lim1 = bk["all"]["limit"] if split is None else None  # (one total only without the split)
            cc.update({"bids_cost": round(tot, 2),
                       "bid_markets": sum(1 for b in bk.values() for lv, *_ in b["placed"] if lv.qty),
                       "inventory_fv": round(cheap_val, 2), "brake": brake["on"], "brake_realized": brake["realized"],
                       "trim": any(b["trim"] for b in bk.values()),
                       "held_pct": round(100.0 * cheap_used / bank, 2) if bank else None,
                       "bid_limit": round(lim1, 2) if lim1 is not None and lim1 != float("inf") else None})
            bp = {"cheap": 0.0, "roundtrip": 0.0}  # item 8: today's bids by play (the tuning loop's starting budgets)
            for b in bk.values():
                for lv, *_ in b["placed"]:
                    bp["cheap" if is_cheap_lv(lv) else "roundtrip"] += lv.qty * catcher.cash_px(lv.side, lv.price)
            cc["bids_by_play"] = {k: round(v, 2) for k, v in bp.items()}
            cc["budget"] = bud or None
            if ev_on:  # evening item 3: the thin-evidence markets with a fast-book level (sweeps counted)
                cc["evidence"] = {"min": c.evidence_min_sweeps, "hours": c.evidence_hours, "cap_pct": c.evidence_cap_pct,
                                  "cap": round(ev_cap, 2), "tape": evid is not None, "thin": thin}
            if c.rebound_min > 0:  # item 5a: the markets raised (their independent rebounds; thin evidence still caps)
                both = self.__dict__.get("_rebound_both") or {}
                cc["rebounds"] = {"min": c.rebound_min, "bid_pct": c.rebound_bid_pct, "market_pct": c.rebound_market_pct,
                                  "one_to_one": c.rebound_one_to_one, "proven": proven,
                                  "counts": {ex: list(v) for ex, v in both.items() if ex in by_ex_cheap and max(v) >= 3}}
            if c.cheap_no_raise:  # 10-04 morning item 2 (the thin-evidence cap still wins)
                cc["no_raise"] = {"bid_pct": c.rebound_bid_pct, "market_pct": c.rebound_market_pct, "markets": sorted(no_up)}
            if nx_sold:  # 10-04 evening item 6b: no bid at or above a no-exit sale's price ({market: [bid, sale price]})
                cc["noexit_block"] = {"hours": self.cfg.unwind.noexit_rebid_h, "markets": len(nx_sold), "held_back": nx_hits}
            if rt_last:  # item 5c: the round trips' gate and cash
                cc["rt"] = {"on": rt_gate, "floor": round(rt_floor, 2), "cash": None if cash is None else round(cash, 2),
                            "idle": round(max(0.0, float(cash or 0.0) - rt_floor), 2), "bids": round(bp["roundtrip"], 2),
                            "race_pct": c.rt_race_pct,
                            "mid": ({"edge_pts": c.rt_mid_edge_pts, "market_pct": c.rt_mid_market_pct,
                                     "markets": len(rt_mid_ex),
                                     "stock": {ex: round(v, 2) for ex, v in rt_used_ex.items() if ex in rt_mid_ex and v > 0.5}}
                                    if (c.rt_mid_edge_pts or c.rt_mid_market_pct) else None),
                            "races": {k: round(v, 2) for k, v in rt_used_race.items() if v > 0.5}}
            cc["cheap_side"] = {"used": round(cs_used, 2), "pct": round(100.0 * cs_used / bank, 2) if bank else None,
                                "floor_pct": c.cheap_trim_floor_pct, "exempt": exempt_on, "first": c.cheap_first}
            if split is not None:  # item 2: the two buckets (reports, replay)
                cc["split"] = {k: {"used": round(b["used"], 2), "cap": round(b["cap"], 2), "trim": b["trim"],
                                   "stop": b["stop"], "bids": round(b["bids"], 2),
                                   "limit": None if b["limit"] == float("inf") else round(b["limit"], 2)}
                               for k, b in bk.items()}
        elif c.cheap_flow:
            # orders after R1-R4 item 3: open cheap-side stock at cost within the total and per-market caps (raised
            # once closed round trips realized enough), none while old lots hold over half the cap; the best round
            # trips first (the level's rank). Not the release budget: no FV condition on these
            cc = self.cheap_cap(bankroll, now, cheap_used, cheap_used_ex, cheap_q_ex)
            cheap_left = max(0.0, cc["cap_total"] - cheap_used)
            for ex, lvs in sorted(by_ex_cheap.items(), key=lambda kv: min(lv.rank for lv in kv[1])):
                cash_m = max(0.0, min(cc["cap_market"] - cheap_used_ex.get(ex, 0.0), cheap_left))
                for lv in lvs:
                    cp = catcher.cash_px(lv.side, lv.price)
                    lv.qty = 0 if cc["old_half_cap_stop"] else int(min(c.max_level_qty, cash_m / max(cp, 0.005)))
                    if lv.qty * cp < 25.0:
                        lv.qty = 0  # not worth a write
                    cash_m -= lv.qty * cp
                    cheap_left -= lv.qty * cp
        for ex, lvs in ([] if c.cheap_flow else sorted(by_ex_cheap.items())):
            ms0 = next(m for m in states.values() if m.exchange_id == ex)
            f0 = ms0.fv.fv or 0.0
            cash_m = max(0.0, min(bank * c.cheap_market_pct / 100.0 - cheap_used_ex.get(ex, 0.0), cheap_left))
            for lv in lvs:
                above = (lv.side == "bid" and lv.price > f0 + 1e-9) or (lv.side == "ask" and lv.price < f0 - 1e-9)
                if above and over_budget:
                    lv.qty = 0  # bought above FV counts against the 700/h giveaway: none while it is spent
                    continue
                cp = catcher.cash_px(lv.side, lv.price)
                lv.qty = int(min(c.max_level_qty, cash_m * lv.weight / max(cp, 0.005)))
                if lv.qty * cp < 25.0:
                    lv.qty = 0  # not worth a write
            cheap_left -= sum(lv.qty * catcher.cash_px(lv.side, lv.price) for lv in lvs)
        # four-day item 4: the near-certain fades (RI R bands first, its cap from always_fund; the rest by expected
        # edge per cash-hour), <= fade_cap_pct per market (its position included) and fade_class_cap_pct in all
        class_left = bank * c.fade_class_cap_pct / 100.0 - class_used
        fades = [(mid, lv) for mid, lvs in plans.items() for lv in lvs if lv.fade]
        fades.sort(key=lambda x: (x[1].rank[0] != 0, -x[1].epch))
        per_ex: dict[str, float] = {}
        for mid, lv in fades:
            ex = states[mid].exchange_id
            spec = always.get(ex)
            cap = bank * float((spec or {}).get("cap_pct", c.fade_cap_pct)) / 100.0
            if ex not in per_ex:
                per_ex[ex] = max(0.0, cap - used_ex.get(ex, 0.0))
            n_lv = sum(1 for m2, l2 in fades if states[m2].exchange_id == ex)
            want_cash = per_ex[ex] / max(1, n_lv) if spec else per_ex[ex]
            cp = catcher.cash_px(lv.side, lv.price)
            cash_l = max(0.0, min(want_cash, class_left))
            lv.qty = int(min(c.max_level_qty, cash_l / max(cp, 0.005)))
            class_left -= lv.qty * cp
        if c.cap_resting_to_free_cash and cash is not None:
            # your rule 3 (10-01 17:2x) / A4 (17:50): all catcher levels together rest at most the free cash, less
            # a reserve kept for the sniper (10% of free cash); walls first, then the ladder. A trimmed level must
            # rest no more than its trimmed size (catcher.generate's keep rule).
            res = max(0.0, bankroll) * self.tuned(now, "reserve_pct", c.reserve_pct) / 100.0  # Phase 2 (Phase 6 tunes it)
            avail = max(0.0, cash - res)
            left = max(0.0, avail * (1.0 - c.sniper_reserve_pct / 100.0))  # 17:50 A4: the reserve is 10% of FREE cash
            # four-day item 18: up to resting_cash_multiple x free cash in all, each order fundable on its own
            mult = max(1.0, float(c.resting_cash_multiple))
            if mult > 1.0:
                # add-on 4 item 3: > funding_fail_max_per_hour rejections in an hour -> resting_cash_fallback (4x),
                # more after that -> 1x; back to the full multiple once the hour is clean (each step alerted)
                fails = self.funding_failures(now)
                step = int(self.__dict__.get("_x18_step", 0))
                mid = float(c.resting_cash_fallback or 0.0)
                if fails > c.funding_fail_max_per_hour:
                    if step == 0 and 1.0 < mid < mult:
                        step = 1
                        self._x18_step_at = now
                        self.store.log("WARN", f"item 18: funding rejected too often - resting orders back to {mid:g}x "
                                               "free cash", fails=fails, limit=c.funding_fail_max_per_hour)
                    elif step == 0 or (step == 1 and self.funding_failures(now, since=self.__dict__.get("_x18_step_at"))
                                       > c.funding_fail_max_per_hour):
                        step = 2
                        self.store.log("WARN", "item 18: funding rejected too often - resting orders back to 1x free cash",
                                       fails=fails, limit=c.funding_fail_max_per_hour)
                elif step:
                    self.store.log("INFO", f"item 18: the last hour is clean - resting orders up to {mult:g}x free cash again")
                    step = 0
                self._x18_step = step
                self._x18_back = step == 2
                mult = {0: mult, 1: mid, 2: 1.0}[step]
                self._x18_mult = mult
            left *= mult
            one_order = avail  # every order individually fundable (above the ladder reserve)
            # walls by two-way rank (the minor direction's sweeps an hour: the cycle rate, 17:50 B6), then edge
            ex_of = {lv_id: mid for mid, lvs in plans.items() for lv_id in map(id, lvs)}
            exch = {mid: states[mid].exchange_id for mid in plans if mid in states}
            two = lambda lv: min(rates.get(exch.get(ex_of[id(lv)], ""), (0.0, 0.0))[:2])  # noqa: E731
            # overnight orders A2: a RI Senate R bands, b named seller walls, c seller-following walls, d the
            # seller's long-shot tickets (cash reserved here, placed by _lottery), e the rest by two-way rank
            # (10-03 morning item 1: within a rank group, the cheap side's bids are funded first)
            # (10-03 item 5c: the round trips after every other level and after the ladder's resting entries)
            rt_last = c.rt_free_cash_pct > 0

            def is_rt(lv) -> bool:
                return rt_last and str(getattr(lv, "tag", "")).startswith("catcher:wall-r")

            ordered = sorted((((1 if is_rt(lv) else 0, (lv.rank[0], 0 if (c.cheap_first and is_cheap_lv(lv)) else 1,
                                                          0 if (c.cheap_no_first and not c.cheap_alternate and is_cheap_lv(lv)
                                                                and lv.side == "ask") else 1)
                                + tuple(lv.rank[1:]), lv.kind != "wall", lv.kind == "near",
                                -two(lv) if lv.kind == "wall" else 0.0, -lv.edge), lv)
                              for lvs in plans.values() for lv in lvs), key=lambda t: t[0])
            ladder_rest = 0.0  # the ladder's resting entries (cash), ahead of the round trips
            if rt_last:
                for m_ in states.values():
                    for od in m_.open_orders:
                        qm = m_.quote_meta.get(od.order_id)
                        if od.open and od.yes_price is not None and qm is not None and qm.strategy.startswith("touch:e"):
                            ladder_rest += od.quantity * (od.yes_price if od.is_yes_bid else 1.0 - od.yes_price)
            rt_set = False
            lc = self.cfg.lottery
            d_target = (max(0.0, bankroll) * lc.seller_bankroll_pct / 100.0
                        if lc.enabled and lc.seller_bankroll_pct and self._seller_long and self._in_window(lc.window)
                        else 0.0)
            d_got = None
            trims = {"wall": 0, "ladder": 0}
            walls_cut = 0
            short = 0.0
            swept_short = 0.0
            fast_short = 0.0
            cheap_short = 0.0  # 10-03 morning item 4: a cheap-side bid unfunded
            cheap_first = None  # 10-04 evening item 6a: the best-ranked one of them (exchange, what it lacks)
            bids_cut: list = []  # 10-05 item 5a: cheap-side bids placed at what cash admits [exchange, tag, wanted, placed]
            bids_off: list = []  # 10-05 item 5c: cheap-side bids left unfunded [exchange, tag, wanted, what cash admitted]
            ex_by_id = {id(lv): exch.get(ex_of[id(lv)], "") for lvs in plans.values() for lv in lvs}
            big_other: dict[str, float] = {}  # (item 7c: per dump market, the largest bid of any other market, as sized)
            # (10-05 evening B6: what the extras together may still take - free cash above the reserve line)
            x_free = [max(0.0, float(cash) - max(0.0, bankroll) * c.dump_cash_reserve_pct / 100.0)]
            if dump_bids:
                top_ex: dict[str, float] = defaultdict(float)
                for lvs_ in plans.values():
                    for lv_ in lvs_:
                        if lv_.qty > 0:
                            e_ = ex_by_id.get(id(lv_)) or ""
                            top_ex[e_] = max(top_ex[e_], min(one_order, lv_.qty * catcher.cash_px(lv_.side, lv_.price)
                                                             - float(lv_.dump_cash or 0.0)))
                for m_ in states.values():  # (and as they rest now: a bid being cut is on the book at its old size still)
                    for od in m_.open_orders:
                        qm = m_.quote_meta.get(od.order_id)
                        if od.open and od.yes_price is not None and qm is not None and qm.strategy.startswith("catcher:"):
                            top_ex[m_.exchange_id] = max(top_ex[m_.exchange_id], min(one_order, od.quantity * (
                                od.yes_price if od.is_yes_bid else 1.0 - od.yes_price)))
                for e_ in dump_bids:
                    big_other[e_] = max((v for k_, v in top_ex.items() if k_ != e_), default=0.0)
            for _, lv in ordered:
                if is_rt(lv) and not rt_set:  # item 5c: the ladder's budget is set before the round trips take any
                    if d_got is None:
                        d_got = min(d_target, left)
                        left -= d_got
                    self._resting_left = max(0.0, left)
                    left = max(0.0, left - ladder_rest)
                    rt_set = True
                if d_got is None and lv.rank[0] >= 3:
                    d_got = min(d_target, left)  # A2d before the rest
                    left -= d_got
                cp = max(catcher.cash_px(lv.side, lv.price), 0.005)
                dc = float(lv.dump_cash or 0.0) if lv.qty else 0.0
                if dc > 0:
                    # 10-05 orders item 7: a dump-size bid is funded from free cash. Its ranked part is funded in its place
                    # like any other bid. The extra is outside the resting multiple and never counts as an unfunded bid
                    # (nothing is released or sold for it), and one dump fill must not take the cash behind the other
                    # markets' bids (7c): with the whole bid filled, free cash above the reserve still covers the largest
                    # bid of any other market - the extra is cut to that
                    base = max(0.0, lv.qty * cp - dc)
                    base_ok = min(base, left, one_order)
                    lack = base - base_ok
                    ex_d = ex_by_id.get(id(lv)) or ""
                    if c.dump_cash_total:
                        # 10-05 evening B6: the extras across all dump markets, at cost, at or below free cash at placement
                        x_ok = max(0.0, min(dc, x_free[0]))
                        x_free[0] -= x_ok
                    else:
                        x_ok = max(0.0, min(dc, one_order - big_other.get(ex_d, 0.0) - base_ok))
                    allowed = int((base_ok + x_ok) / cp + 1e-6)
                    if lack > 1.0:
                        walls_cut += 1
                        short += lack
                        fast_short += lack
                        cheap_short += lack
                        if cheap_first is None:
                            cheap_first = (ex_by_id.get(id(lv)) or "", lack)
                    if lv.qty > allowed:
                        if allowed < max(self.cfg.risk.min_order_qty, c.min_qty):
                            trims["wall"] += 1
                        lv.cut = {**(lv.cut or {}), "by": "free cash", "wanted": round(lv.qty * cp, 2),
                                  "free_cash": round(base_ok + x_ok, 2)}  # (A20: a dump-size bid's cut)
                        lv.qty = allowed
                        if ex_d in dump_bids:
                            dump_bids[ex_d].update(qty=lv.qty, cash=round(lv.qty * cp, 2), bound=(
                                ("the extras' total within free cash (B6)" if c.dump_cash_total else "the other bids' cash")
                                if x_ok < dc - 1.0 else "free cash"))
                    lv.dump_cash = max(0.0, lv.qty * cp - base_ok)
                    left -= base_ok
                    continue
                allowed = int(min(left, one_order) / cp)
                if lv.qty > allowed:
                    # 10-05 item 5a (deploy 172): a cheap-side bid that lacks cash is first cut to what free cash admits
                    # and placed - it starves nothing; it is left off, and is the starved bid the no-exit rule may sell
                    # for, only when that is under cut_min_frac of its size
                    cut_rule = (c.cut_min_frac > 0 and lv.kind == "wall" and not is_rt(lv) and lv.rank[0] == -1
                                and is_cheap_lv(lv))
                    placed_cut = cut_rule and allowed >= c.cut_min_frac * lv.qty and allowed >= max(
                        self.cfg.risk.min_order_qty, c.min_qty)
                    if cut_rule:
                        (bids_cut if placed_cut else bids_off).append(
                            [ex_by_id.get(id(lv)) or "", str(getattr(lv, "tag", "")), round(lv.qty * cp, 2), round(allowed * cp, 2)])
                    lack_q = lv.qty - allowed
                    if cut_rule and not placed_cut:
                        allowed = 0  # (left off: under a quarter of its size it is not placed, and it is the starved one)
                    if allowed < max(self.cfg.risk.min_order_qty, c.min_qty):
                        trims["wall" if lv.kind == "wall" else "ladder"] += 1  # not placed for lack of free cash
                    walls_cut += lv.kind == "wall" and not is_rt(lv)
                    if lv.kind == "wall" and not is_rt(lv):  # (item 5c: an unfunded round trip releases nothing)
                        short += lack_q * cp
                        if lv.rank[0] != -1 and ex_by_id.get(id(lv)) in swept2h:
                            swept_short += lack_q * cp  # four-day item 1: a swept market's wall unfunded
                        if lv.rank[0] == -1:
                            fast_short += lack_q * cp  # amendment item 3: a fast-book bid unfunded
                            if is_cheap_lv(lv) and not placed_cut:
                                cheap_short += lack_q * cp
                                if cheap_first is None:
                                    cheap_first = (ex_by_id.get(id(lv)) or "", lack_q * cp)
                    lv.cut = {**(lv.cut or {}), "by": "free cash", "wanted": round(lv.qty * cp, 2),
                              "free_cash": round(max(0.0, min(left, one_order)), 2)}  # (A20: what free cash admitted)
                    lv.qty, lv.trimmed = allowed, True
                left -= lv.qty * cp
            if d_got is None:
                d_got = min(d_target, left)
            self._lottery_seller_budget = d_got
            short += max(0.0, d_target - d_got)
            self._wall_cash_short = short  # A1 releases at most what the A2 set still lacks
            self._swept_wall_short = swept_short
            self._fast_short = fast_short
            self._cheap_short = cheap_short
            self._cheap_short_first = cheap_first
            self._bids_cut, self._bids_unfunded = bids_cut, bids_off  # (item 5a / 5c: the heartbeat's and the reports' lists)
            # (10-06 14:2x A20: every cheap-side bid sized this loop - what cut it, with the amounts; heartbeat bid_cuts)
            self._bid_cuts = {f"{ex_by_id.get(id(lv)) or ''}|{lv.tag}": {"side": lv.side, "px": round(lv.price, 3), "qty": int(lv.qty),
                                                                      "cash": round(lv.qty * max(catcher.cash_px(lv.side, lv.price), 0.005), 2),
                                                                      **(getattr(lv, "cut", None) or {})}
                               for lvs in plans.values() for lv in lvs if is_cheap_lv(lv)}
            self._bid_cuts_at = now  # (10-07 A43: the record's time - the dead-cash gate's cash condition reads its cuts)
            if bids_cut or bids_off:
                said = self.__dict__.setdefault("_bids_said", {})
                for kind_, rows_ in (("cut to what cash admits (10-05 item 5a)", bids_cut), ("left unfunded (10-05 item 5c)", bids_off)):
                    for ex_, tag_, want_, got_ in rows_:
                        k_ = (kind_[:3], ex_)
                        if now - float(said.get(k_, 0.0)) >= 1800.0:  # (once a market every 30 minutes)
                            said[k_] = now
                            self.store.log("INFO", f"cheap-side bid {kind_}: {ex_} {tag_} wanted {want_:,.0f}, free cash admits "
                                                   f"{got_:,.0f}", exchange=ex_, wanted=want_, admitted=got_)
            if not rt_set:  # (item 5c: set before the round trips when there are any)
                self._resting_left = max(0.0, left)  # 10-03 afternoon item 1: what the touch layer's bids may rest
            self._one_order = one_order
            # 21:2x decision 5 / overnight A1: every wall (and the seller tickets) funded?
            self._walls_full = walls_cut == 0 and d_got >= d_target - 1.0
            if trims["wall"] or trims["ladder"]:  # for the hourly digest (your evening decision 6)
                self.store.log("INFO", "catcher levels skipped for lack of free cash", walls=trims["wall"],
                               ladder=trims["ladder"], free_cash=round(cash))
        if c.dump_on:
            # 10-05 orders item 7: the dump-size bids as sized (after every trim and the funding), the list in force and
            # the listed markets short of cases - the heartbeat's and the replay's figures; a change of the list is logged
            live_d: dict[str, dict] = {}
            for mid_, lvs in plans.items():
                ex_ = states[mid_].exchange_id if mid_ in states else None
                for lv in lvs:
                    if not is_cheap_lv(lv):
                        continue
                    if ex_ in dump_bids and lv.qty > 0 and lv.dump_cash > 1.0:
                        cp_ = catcher.cash_px(lv.side, lv.price)
                        live_d[ex_] = dict(dump_bids[ex_], qty=lv.qty, cash=round(lv.qty * cp_, 2),
                                           past_ranked=round(lv.dump_cash, 2))
                    else:
                        lv.dump_cash = 0.0
            mem = self.__dict__.setdefault("_dump_cases", {})  # (the last count seen: a market without a level keeps it)
            mem.update(dump_ok)
            mem.update({ex_: (n_ if n_ is not None else -1) for ex_, n_ in dump_no.items()})
            listed = sorted(ex_ for ex_ in dump if int(mem.get(ex_, -1)) >= c.dump_min_cases and ex_ not in dump_no)
            prev_l = self.__dict__.get("_dump_listed")
            if prev_l != listed:
                self.store.log("INFO", f"dump markets (10-05 item 7): {', '.join(listed) or 'none'}"
                                       + (f" (added {sorted(set(listed) - set(prev_l)) or 'none'}, dropped "
                                          f"{sorted(set(prev_l) - set(listed)) or 'none'})" if prev_l is not None else "")
                                       + f"; on the list without the cases or thin: {dump_no or 'none'}", listed=listed)
            self._dump_listed = listed
            self._dump_hb = {"list": sorted(dump), "markets": listed, "no_cases": dump_no, "bids": live_d,
                             "cash": round(sum(d_["cash"] for d_ in live_d.values()), 2),
                             "past_ranked": round(sum(d_["past_ranked"] for d_ in live_d.values()), 2),
                             "extra_stock": round(dump_x_stock[0], 2),
                             "extra_caps_pct": [c.dump_race_pct, c.dump_total_pct],
                             "dropped": sorted(dump_dropped), "list_age_h": self.__dict__.get("_dump_age_h")}
        if band is not None:
            # 10-04 morning item 1: the band's cheap-side bids as sized (after every trim) - what the ladder's entries and
            # the flow takes may still add there; the heartbeat's and the replay's figures
            # (10-05 item 7: the part of a dump-size bid past its ranked size is outside the market's cap - the ladder's room
            # there is as before; the band's total counts all of it)
            cb: dict[str, float] = defaultdict(float)
            cb_past = 0.0
            for mid_, lvs in plans.items():
                ex_ = states[mid_].exchange_id if mid_ in states else None
                if ex_ in band["markets"]:
                    for lv in lvs:
                        if is_cheap_lv(lv) and lv.qty > 0:
                            cb[ex_] += lv.qty * catcher.cash_px(lv.side, lv.price) - lv.dump_cash
                            cb_past += lv.dump_cash
            band["cheap_bid_ex"] = dict(cb)
            rest_t = sum(band["rest_ex"].values())
            pin_ = band.get("pinned_out") or {}  # (A24: the pinned markets' entries and bids outside the total)
            rest_in = sum(v for k_, v in band["rest_ex"].items() if k_ not in pin_)
            cb_in = sum(v for k_, v in cb.items() if k_ not in pin_)
            cb_past_in = cb_past - sum(lv.dump_cash for mid_, lvs in plans.items() for lv in lvs
                                     if mid_ in states and states[mid_].exchange_id in pin_ and is_cheap_lv(lv) and lv.qty > 0)
            band["ladder_left"] = (0.0 if band["stop"] else
                                   max(0.0, band["cap_t"] - band["used"] - rest_in - cb_in - cb_past_in) if band["trim"]
                                   else float("inf"))
            cc_ = self.__dict__.get("_cheap_cap")
            if isinstance(cc_, dict):
                bank_ = max(0.0, bankroll)
                cc_["band"] = {"markets": len(band["markets"]), "market_pct": c.cheap_band_market_pct,
                               "total_pct": c.cheap_band_total_pct, "ladder_pct": c.cheap_band_ladder_pct,
                               "used": round(band["used"], 2),
                               "pct": round(100.0 * band["used"] / bank_, 2) if bank_ else None,
                               "trim": band["trim"], "stop": band["stop"], "bids": round(sum(cb.values()), 2),
                               "bid_markets": len(cb), "ladder_rest": round(rest_t, 2),
                               "stock": {ex_: round(v, 2) for ex_, v in band["used_ex"].items() if v > 0.5},
                               "pinned_out": pin_ or None}  # (A24: the pinned markets' stock outside the total)
        if race is not None:
            # late afternoon item 4: the race's cheap-side bids as sized (after every trim) - what the ladder's new entries
            # and the flow takes may still add; the heartbeat's and the replay's figures
            rb: dict[str, float] = defaultdict(float)
            for mid_, lvs in plans.items():
                m_ = states.get(mid_)
                if m_ is None:
                    continue
                for lv in lvs:
                    if is_cheap_lv(lv) and lv.qty > 0:
                        rb[m_.race_key or f"m:{m_.market_id}"] += lv.qty * catcher.cash_px(lv.side, lv.price)
            race["bids"] = dict(rb)
            race["after"] = {rk: race["cap_by"].get(rk, race["cap"]) - race["used"].get(rk, 0.0) - race["rest"].get(rk, 0.0)
                             - rb.get(rk, 0.0)
                             for rk in set(race["used"]) | set(race["rest"]) | set(rb)}
            race["done"] = True
            cc_ = self.__dict__.get("_cheap_cap")
            if isinstance(cc_, dict):
                show = sorted(race["after"], key=lambda rk: race["after"][rk])[:8]
                cc_["race_cap"] = {"pct": c.cheap_race_pct, "cap": round(race["cap"], 2),
                                   "cap_by": {rk: round(v, 2) for rk, v in race["cap_by"].items()},
                                   "races": {rk: {"stock": round(race["used"].get(rk, 0.0), 2),
                                                  "ladder_rest": round(race["rest"].get(rk, 0.0), 2),
                                                  "bids": round(rb.get(rk, 0.0), 2), "left": round(race["after"][rk], 2)}
                                             for rk in show}}
        score = self._sweep_scores(now)
        budget = [max(0, int(c.max_new_per_loop))]
        out: list[Intent] = []
        def first_rank(m: MarketState) -> tuple:
            return min((lv.rank for lv in plans.get(m.market_id, []) if lv.qty > 0), default=(9, 0.0))

        held: list = []  # 10-05 item 5: the orders held one or two ticks off their level this loop (heartbeat, replay)
        for ms in sorted(states.values(), key=lambda m: (first_rank(m), m.exchange_id not in walls,
                                                         -score.get(m.exchange_id, 0))):
            out += catcher.generate(ms, self.cfg, plans.get(ms.market_id, []), live=live, budget_left=budget,
                                    held_out=held)
        self._held = held
        self._catcher_budget_left = budget[0]  # (0: the placement throttle kept some new orders for the next loops)
        # (10-05 evening B7: where the cheap side bids this loop - exchange and contract - for the next loop's work-out book)
        min_qc = max(self.cfg.risk.min_order_qty, c.min_qty)
        self._cheap_bids_now = {(states[mid].exchange_id, "YES" if lv.side == "bid" else "NO")
                                for mid, lvs in plans.items() if mid in states for lv in lvs
                                if is_cheap_lv(lv) and lv.qty >= min_qc}
        return out

    def _cheap_sides_watch(self, states: dict[str, MarketState], now: float) -> None:
        """10-04 late afternoon item 3: a WARN (the phone: tools/alerts.py) when a side of the cheap play has had no bid
        resting for catcher.cheap_side_alert_s - its YES bids (long shots), or its NO bids (YES offers in near-certain
        markets) - and an INFO when that side has bids again. Counted from the open orders each loop; the heartbeat
        shows both sides (cheap_sides)."""
        c = self.cfg.catcher
        if not c.cheap_side_alert_s or not c.cheap_flow:
            return
        n = {"YES": [0, 0.0], "NO": [0, 0.0]}
        for ms in states.values():
            for od in ms.open_orders:
                m = ms.quote_meta.get(od.order_id)
                if od.open and od.yes_price is not None and m is not None and m.strategy.startswith("catcher:wall-c"):
                    k = "YES" if od.is_yes_bid else "NO"
                    n[k][0] += 1
                    n[k][1] += od.quantity * (od.yes_price if od.is_yes_bid else 1.0 - od.yes_price)
        st = self.__dict__.setdefault("_cheap_sides", {k: {"seen": now, "warned": False} for k in n})
        # 10-05 17:2x orders (rule C's addition): a side the allowed list of item 5 leaves empty is not an alarm
        empty = {"NO": bool(c.cheap_no_off), "YES": bool(c.cheap_yes_gain) and not self.cheap_allow(now)}
        for k in ("YES", "NO"):
            s = st[k]
            if n[k][0] > 0 or empty[k]:
                if s["warned"] and n[k][0] > 0:
                    self.store.log("INFO", f"cheap side: {k} bids resting again ({n[k][0]} worth {n[k][1]:,.0f})")
                s["seen"], s["warned"] = now, False
            elif now - s["seen"] >= c.cheap_side_alert_s and not s["warned"]:
                o = "NO" if k == "YES" else "YES"
                s["warned"] = True
                self.store.log("WARN", f"cheap side: no {k} bids resting for {(now - s['seen']) / 60.0:.0f} min (the {o} side: "
                                       f"{n[o][0]} bids worth {n[o][1]:,.0f})")
        self._cheap_sides_hb = {k: {"bids": n[k][0], "cash": round(n[k][1], 2),
                                    "none_for_s": 0 if n[k][0] else round(now - st[k]["seen"])} for k in n}

    def wall_fit(self) -> dict | None:
        """Four-day orders item 2: the daily wall fit (tools/wall_fit.py) as {exchange: {bid/ask: {...}}}, reloaded
        when the file changes. None = the fit is off (the old wall rule); {} = on but no file yet (the floor)."""
        c = self.cfg.catcher
        if not c.wall_fit_file:
            return None
        p = self.cfg.path(c.wall_fit_file)
        try:
            mt = p.stat().st_mtime
        except OSError:
            return {}
        cache = self.__dict__.get("_fit_cache")
        if cache is not None and cache[0] == mt:
            return cache[1]
        try:
            data = json.loads(p.read_text(encoding="utf-8")).get("markets") or {}
        except Exception as e:  # a half-written or bad file: the floor everywhere until the next one
            log.warning("wall fit unreadable: %s", e)
            data = {}
        self._fit_cache = (mt, data)
        return data

    def tape_now(self, now: float) -> float:
        """Item 9 (feed outage): the time windowed tape decisions are taken at - now when the tape has at least
        catcher.tape_fresh_min_h of fresh coverage, else the end of the last good coverage. Cached 5 minutes."""
        mh = self.cfg.catcher.tape_fresh_min_h
        if not mh:
            return now
        cache = self.__dict__.get("_tape_now")
        if cache is not None and 0 <= now - cache[0] < 300:
            return now if cache[1] is None else cache[1]
        from .tape import coverage

        fresh, eff, _newest = coverage(self.store, now)
        held = None if fresh >= mh else eff
        if held is not None and (cache is None or cache[1] is None):
            self.store.log("WARN", "tape coverage short: swept and seller lists held at the last good coverage",
                           fresh_h=round(fresh, 2), held_at=round(eff))
        self._tape_now = (now, held)
        return now if held is None else held

    def flow_reach(self, now: float) -> dict[str, dict[str, list[tuple[float, float, float]]]]:
        """Orders after R1-R4, items 3-4: each market's sweeps (>= catcher.sweep_min_shares) within catcher.cheap_hours
        of the tape, as of its last good coverage (item 9): {exchange: {"buy": [(start, highest print, reach past the
        FV of the time)], "dump": [(start, lowest print, reach under the FV of the time)]}}. Cached 5 minutes."""
        cache = self.__dict__.get("_flow_reach")
        if cache is not None and 0 <= now - cache[0] < 300:
            return cache[1]
        from .flow import direction, sweeps

        c = self.cfg.catcher
        t1 = self.tape_now(now)
        try:
            rows = self.store.query("SELECT exchange_id, ts, price, size FROM t_trades WHERE ts > ? AND ts <= ? "
                                    "ORDER BY exchange_id, ts, trade_id", (t1 - c.cheap_hours * 3600.0, t1))
            mids = {str(r["exchange_id"]): r["market_id"] for r in self.store.query("SELECT exchange_id, market_id FROM t_markets")}
        except Exception:
            rows, mids = [], {}
        by: dict[str, list] = defaultdict(list)
        for r in rows:
            by[str(r["exchange_id"])].append((r["ts"], r["price"], float(r["size"])))
        out: dict[str, dict[str, list[tuple[float, float, float]]]] = {}
        for ex, prints in by.items():
            mid = mids.get(ex)
            if mid is None:
                continue
            for t0, ext, _sz, d in self.market_sweeps(ex, prints):
                fr = self.store.one("SELECT fv FROM fv_log WHERE market_id=? AND ts <= ? AND fv IS NOT NULL "
                                    "ORDER BY ts DESC LIMIT 1", (mid, t0))
                if fr is None:
                    continue
                f = float(fr["fv"])
                e = out.setdefault(ex, {"buy": [], "dump": []})
                if d > 0:
                    e["buy"].append((t0, ext, ext - f))
                else:
                    e["dump"].append((t0, ext, f - ext))
        self._flow_reach = (now, out)
        return out

    def market_sweeps(self, ex: str, prints: list[tuple[float, float, float]]) -> list[tuple[float, float, float, int]]:
        """One market's sweeps of catcher.sweep_min_shares+ on the tape (prints: (ts, price, size), in order): [(start, the
        price it reached - the highest for a buy, the lowest for a dump -, shares, +1 a buy / -1 a dump)]. 10-03 night item 4
        (catcher.sweep_by_ts): the prints at one timestamp are one sweep (one order) - its direction from its prices (walked
        up: a buy; down: a dump), at one price from the book stored just before it (at or over its best ask: a buy; at or
        under its best bid: a dump), else the tick rule against the print before it; unknown: not counted. Else the run
        detector (flow.sweeps: prints within 2 s moving one way)."""
        from .flow import direction, sweeps

        c = self.cfg.catcher
        out: list[tuple[float, float, float, int]] = []
        if not c.sweep_by_ts:
            for run in sweeps(prints):
                d = direction(run)
                sz = sum(p[2] for p in run)
                if d and sz >= c.sweep_min_shares:
                    out.append((run[0][0], max(p[1] for p in run) if d > 0 else min(p[1] for p in run), sz, d))
            return out
        prev, k, n = None, 0, len(prints)
        while k < n:
            j = k
            while j + 1 < n and prints[j + 1][0] == prints[k][0]:
                j += 1
            grp = prints[k:j + 1]
            sz = sum(float(p[2] or 0.0) for p in grp)
            first, last = float(grp[0][1]), float(grp[-1][1])
            if sz >= c.sweep_min_shares:
                d = (last > first) - (last < first)
                if d == 0:
                    d = self._print_side(ex, float(grp[0][0]), first, prev)
                if d:
                    out.append((float(grp[0][0]), max(float(p[1]) for p in grp) if d > 0 else min(float(p[1]) for p in grp),
                                sz, d))
            prev = last
            k = j + 1
        return out

    def _print_side(self, ex: str, ts: float, px: float, prev: float | None) -> int:
        """10-03 night item 4: the side of a one-price order on the tape - the book stored just before it (at or over its
        best ask: +1, a buy; at or under its best bid: -1, a dump), else the tick rule against the print before it."""
        cache = self.__dict__.setdefault("_print_side_c", {})
        key = (ex, ts, px)
        if key in cache:
            return cache[key]
        d = 0
        try:
            r = self.store.one("SELECT bids, asks FROM t_book_depth WHERE exchange_id=? AND ts < ? ORDER BY ts DESC LIMIT 1",
                               (ex, ts))
            if r is not None:
                bl, al = json.loads(r["bids"] or "[]"), json.loads(r["asks"] or "[]")
                bb = float(bl[0][0]) if bl else None
                ba = float(al[0][0]) if al else None
                if ba is not None and px >= ba - 1e-9:
                    d = 1
                elif bb is not None and px <= bb + 1e-9:
                    d = -1
        except Exception:  # noqa: BLE001 - no book: the tick rule
            pass
        if d == 0 and prev is not None:
            d = (px > prev) - (px < prev)
        if len(cache) > 20000:
            cache.clear()
        cache[key] = d
        return d

    def two_way_swept(self, now: float) -> set[str]:
        """Markets swept both ways within catcher.cheap_hours (items 3-4)."""
        return {ex for ex, v in self.flow_reach(now).items() if v["buy"] and v["dump"]}

    def evidence(self, now: float) -> dict[str, tuple[int, int]] | None:
        """10-03 evening item 3: each market's sweeps (>= catcher.sweep_min_shares) over the last catcher.evidence_hours
        of the tape, as of its last good coverage: {exchange: (buy sweeps, dumps)} (absent: none). None = the tape cannot
        be read (every market then counts as thin). Cached 5 minutes."""
        cache = self.__dict__.get("_evidence")
        if cache is not None and 0 <= now - cache[0] < 300:
            return cache[1]
        from .flow import direction, sweeps

        c = self.cfg.catcher
        t1 = self.tape_now(now)
        out: dict[str, tuple[int, int]] | None = {}
        try:
            rows = self.store.query("SELECT exchange_id, ts, price, size FROM t_trades WHERE ts > ? AND ts <= ? "
                                    "ORDER BY exchange_id, ts, trade_id", (t1 - c.evidence_hours * 3600.0, t1))
        except Exception as e:  # noqa: BLE001 - fail closed: every market thin (its cheap side capped)
            log.warning("evidence: %s", e)
            rows, out = [], None
        by: dict[str, list] = defaultdict(list)
        for r in rows:
            by[str(r["exchange_id"])].append((r["ts"], r["price"], float(r["size"] or 0.0)))
        sw_by: dict[str, list] = {}  # (10-03 item 5a: the sweeps themselves, for the rebound count)
        for ex, prints in by.items():
            nb = nd = 0
            sw_by[ex] = self.market_sweeps(ex, prints)
            for _t0, _ext, _sz, d in sw_by[ex]:  # (night item 4: one timestamp, one sweep)
                if d > 0:
                    nb += 1
                else:
                    nd += 1
            out[ex] = (nb, nd)
        self._ev_sweeps = sw_by
        self._evidence = (now, out)
        return out

    def _fv_at(self, mid: str, ts: float) -> float | None:
        """The FV logged for a market at or before ts (cached)."""
        cache = self.__dict__.setdefault("_fv_at_c", {})
        key = (mid, ts)
        if key not in cache:
            if len(cache) > 50000:
                cache.clear()
            try:
                r = self.store.one("SELECT fv FROM fv_log WHERE market_id=? AND ts <= ? AND fv IS NOT NULL "
                                   "ORDER BY ts DESC LIMIT 1", (mid, ts))
            except Exception:  # noqa: BLE001 - no FV then: the sweep is not counted
                r = None
            cache[key] = float(r["fv"]) if r is not None else None
        return cache[key]

    def rebounds(self, ms: MarketState, now: float) -> int | None:
        """10-03 item 5a: this market's independent rebounds over the last catcher.evidence_hours of the tape - its cheap
        side's entry sweeps (one timestamp, one sweep: dumps under a YES bid, buy sweeps under a NO bid) each followed
        within catcher.cheap_entry_hours by its own exit-side sweep one tick through the entry formula's exit (prices
        re-anchored to the FV now from the FV of each sweep's time, as the formula does; one exit sweep confirms one entry
        sweep only, matched in time order). None = not a cheap-side market, or no tape, FV or exit."""
        c = self.cfg.catcher
        f = ms.fv.fv
        cs = catcher.cheap_side(ms, self.cfg)
        if f is None or cs not in ("bid", "ask") or self.evidence(now) is None:
            return None
        rr = self.cheap_reach(ms, now)
        if not rr:
            return None
        ex_px = float(rr[1] if cs == "bid" else rr[0])  # the exit: the YES offer over a YES bid, the YES bid under an offer
        key = (ms.exchange_id, (self.__dict__.get("_evidence") or (0.0,))[0], round(f, 4), round(ex_px, 3))
        cache = self.__dict__.setdefault("_rebound_c", {})
        if key in cache:
            return cache[key]
        ent_d = -1 if cs == "bid" else 1
        hold = (c.cheap_entry_hours or c.cheap_exit_hours) * 3600.0
        entries: list[float] = []
        exits: list[float] = []
        for t0, ext, _sz, d in (self.__dict__.get("_ev_sweeps") or {}).get(ms.exchange_id) or []:
            f0 = self._fv_at(ms.market_id, float(t0))
            if f0 is None:
                continue
            px = f + (float(ext) - f0)  # re-anchored to the FV now
            if d == ent_d:
                entries.append(float(t0))
            elif (px >= ex_px + TICK - 1e-9) if cs == "bid" else (px <= ex_px - TICK + 1e-9):
                exits.append(float(t0))
        exits.sort()
        used = [False] * len(exits)
        n = 0
        for td in sorted(entries):  # each entry sweep takes the first free exit sweep inside its hold
            for k, tb in enumerate(exits):
                if not used[k] and td < tb <= td + hold:
                    used[k] = True
                    n += 1
                    break
        # (the formula's own count beside it: every entry sweep followed inside its hold by any exit sweep through the
        # exit; catcher.rebound_one_to_one False counts that instead)
        loose = sum(1 for td in entries if any(td < tb <= td + hold for tb in exits))
        self.__dict__.setdefault("_rebound_both", {})[ms.exchange_id] = (n, loose)
        out = n if c.rebound_one_to_one else loose
        if len(cache) > 2000:
            cache.clear()
        cache[key] = out
        return out

    def cheap_reach(self, ms: MarketState, now: float) -> tuple[float, float, int, int] | None:
        """Orders after R1-R4 item 3, on the YES book: (where this market's dumps typically reach, where its buy
        sweeps typically reach, dumps, buy sweeps) - the median reach past the FV of the time of the sweeps within
        catcher.cheap_hours, re-anchored to the FV now (no FV condition: a level may sit across FV) - or None when
        it was not swept both ways."""
        import statistics

        f = ms.fv.fv
        if f is None:
            return None
        fr = self.flow_reach(now).get(ms.exchange_id) or {}
        b, d = fr.get("buy") or [], fr.get("dump") or []
        if not b or not d:
            return None
        up = statistics.median(x[2] for x in b)
        dn = statistics.median(x[2] for x in d)
        bid = round(bid_price(round(f - dn, 6)), 3)
        ask = round(ask_price(round(f + up, 6)), 3)
        c = self.cfg.catcher
        if c.cheap_bid_rule == "exit12":  # before-leaving item 2 (cached per market while the sweeps and FV hold)
            lv = self.local_values(ms, bid, ask)  # (10-03 afternoon item 5: the fallback when the exit never comes)
            key = (ms.exchange_id, (self.__dict__.get("_flow_reach") or (0.0,))[0], round(f, 4), lv)
            cache = self.__dict__.setdefault("_exit12_cache", {})
            if key not in cache:
                if len(cache) > 2000:
                    cache.clear()
                cache[key] = self._cheap_exit12(ms, f, b, d, bid, ask, hours=self.cfg.catcher.cheap_entry_hours or None,
                                                local=lv)
            return cache[key]
        if c.cheap_bid_rule != "ev":
            return (bid, ask, len(d), len(b))
        # add-on 4 item 1: the opening level maximizes (share of that side's sweeps reaching it, re-anchored to the FV
        # now) x (the exit level - it); the exit stays where the other side's sweeps typically reach (the median)
        cs = catcher.cheap_side(ms, self.cfg)
        best = None
        if cs == "bid":
            lows = [f - x[2] for x in d]
            px = 0.005
            while px <= ask - c.cheap_min_spread + 1e-9:
                share = sum(1 for lo in lows if lo <= px + 1e-9) / len(lows)
                if share > 0 and (best is None or share * (ask - px) > best[0] + 1e-12):
                    best = (share * (ask - px), px, share)
                px = round(px + TICK, 3)
            if best is not None:
                return (best[1], ask, len(d), len(b), best[2])
        elif cs == "ask":
            highs = [f + x[2] for x in b]
            px = 0.995
            while px >= bid + c.cheap_min_spread - 1e-9:
                share = sum(1 for hi in highs if hi >= px - 1e-9) / len(highs)
                if share > 0 and (best is None or share * (px - bid) > best[0] + 1e-12):
                    best = (share * (px - bid), px, share)
                px = round(px - TICK, 3)
            if best is not None:
                return (bid, best[1], len(d), len(b), best[2])
        return (bid, ask, len(d), len(b))

    def recovery_px(self, ms: MarketState, now: float, long_yes: bool, hours: float | None = None) -> tuple[float, float] | None:
        """Post-report orders item 2 (10-02 pm): the exit by expected recovery - YES held: the ask a maximizing
        p(a) x a + (1 - p(a)) x FV, i.e. p(a) x (a - FV), p(a) as in the bid rule (the share of the dumps within
        catcher.cheap_hours followed within cheap_exit_hours by a buy sweep one tick through a); NO held mirrored (the
        YES bid b maximizing p(b) x (FV - b), p(b) = the share of buy sweeps followed by a dump one tick through b).
        No cost floor. -> (price, p) or None (no sweeps both ways, or nothing beats holding at FV)."""
        import bisect

        f = ms.fv.fv
        if f is None:
            return None
        fr = self.flow_reach(now).get(ms.exchange_id) or {}
        b, d = fr.get("buy") or [], fr.get("dump") or []
        if not b or not d:
            return None
        hold = (hours or self.cfg.catcher.cheap_exit_hours) * 3600.0  # (item 1: the cheap side's horizon for its stock)
        lows = [(x[0], f - x[2]) for x in d]
        highs = [(x[0], f + x[2]) for x in b]
        best = None
        if long_yes:
            after = sorted(max((hi for tb, hi in highs if td < tb <= td + hold), default=-1.0) for td, _ in lows)
            n = len(after)
            a = round(ask_price(round(f + TICK / 2, 6)), 3)
            while a <= 0.995 + 1e-9:
                p = (n - bisect.bisect_left(after, a + TICK - 1e-9)) / n
                if p > 0 and (best is None or p * (a - f) > best[0] + 1e-12):
                    best = (p * (a - f), a, p)
                a = round(a + TICK, 3)
        else:
            after = sorted(min((lo for td, lo in lows if tb < td <= tb + hold), default=2.0) for tb, _ in highs)
            n = len(after)
            bb = round(bid_price(round(f - TICK / 2, 6)), 3)
            while bb >= 0.005 - 1e-9:
                p = bisect.bisect_right(after, bb - TICK + 1e-9) / n
                if p > 0 and (best is None or p * (f - bb) > best[0] + 1e-12):
                    best = (p * (f - bb), bb, p)
                bb = round(bb - TICK, 3)
        if best is None or best[0] <= 1e-12:
            return None
        return (best[1], best[2])

    def stale_fast(self, states: dict[str, MarketState], now: float) -> set[str]:
        """Post-report orders item 2: exchanges whose fast-book stock (cheap side, round trips) has rested at its close
        unwind.release_dead_hours+ without a fill - held that long, a close of ours resting, no fill of ours in that
        market since (the dead-stock test, for the stock dead_stock leaves out)."""
        cut = self.cfg.unwind.release_dead_hours * 3600.0
        ages = self.__dict__.get("_ages") or {}
        try:
            last = {str(r["exchange_id"]): float(r["t"]) for r in
                    self.store.query("SELECT exchange_id, MAX(ts) t FROM fill_edges GROUP BY exchange_id")}
        except Exception:
            return set()
        out = set()
        for ms in states.values():
            pos = ms.position
            if abs(pos) < 1e-9 or ages.get(ms.exchange_id, 0.0) < cut or now - last.get(ms.exchange_id, 0.0) < cut:
                continue
            side = "ask" if pos > 0 else "bid"
            if any(o.open and ("bid" if o.is_yes_bid else "ask") == side and o.order_id in ms.quote_meta
                   and ms.quote_meta[o.order_id].strategy.startswith("unwind:cheap") for o in ms.open_orders):
                out.add(ms.exchange_id)
        self._stale_fast = out
        return out

    def old_lot_shares(self) -> dict[tuple[str, str], float]:
        """Post-report orders item 2: shares of the lots opened before catcher.cheap_old_formula_before (16:15 CT on
        10-02, the exit-aware bid rule's start) still open, per (exchange, 'YES'/'NO') - the lot ledger."""
        from . import ledger
        from .timeutil import parse_iso

        t = parse_iso(self.cfg.catcher.cheap_old_formula_before) if self.cfg.catcher.cheap_old_formula_before else None
        if t is None:
            return {}
        out: dict[tuple[str, str], float] = defaultdict(float)
        try:
            for r in ledger.open_lots(self.store):
                if float(r["opened_at"] or 0.0) < t.timestamp():
                    out[(str(r["exchange_id"]), str(r["side"]))] += float(r["q_now"] or 0.0)
        except Exception as e:  # noqa: BLE001 - no ledger: no old lots known (their exits stay as they are)
            log.warning("old lots: %s", e)
            return {}
        return dict(out)

    def aged_lot_shares(self, before: float) -> dict[tuple[str, str], float]:
        """10-03 early orders item 3: shares of open lots opened at or before `before` but after the old-formula cut
        (catcher.cheap_old_formula_before: those are old_lot_shares'), per (exchange, 'YES'/'NO') - lot ledger."""
        from . import ledger
        from .timeutil import parse_iso

        t = parse_iso(self.cfg.catcher.cheap_old_formula_before) if self.cfg.catcher.cheap_old_formula_before else None
        cut = t.timestamp() if t is not None else 0.0
        out: dict[tuple[str, str], float] = defaultdict(float)
        try:
            for r in ledger.open_lots(self.store):
                op = float(r["opened_at"] or 0.0)
                if cut <= op <= before:
                    out[(str(r["exchange_id"]), str(r["side"]))] += float(r["q_now"] or 0.0)
        except Exception as e:  # noqa: BLE001 - no ledger: no lot counts as aged (their closes stay as they are)
            log.warning("aged lots: %s", e)
            return {}
        return dict(out)

    def _fv_at_open(self, lot_id: str, mid: str | None, opened: float) -> float | None:
        """The FV of a lot's market when it opened (fv_log), looked up once per lot (shared by Phase 4 and item 2)."""
        memo: dict[str, float | None] = self.__dict__.setdefault("_deep_fv0", {})
        if lot_id not in memo:
            if mid is None:
                return None
            row = self.store.one("SELECT fv FROM fv_log WHERE market_id=? AND ts<=? AND fv IS NOT NULL ORDER BY ts DESC "
                                 "LIMIT 1", (mid, opened))
            memo[lot_id] = float(row["fv"]) if row and row["fv"] is not None else None
        return memo[lot_id]

    def under_lots(self, states: dict[str, MarketState]) -> dict[tuple[str, str], tuple[float, float]]:
        """10-03 morning item 3: per (exchange, 'YES'/'NO'), the open lots of the cheap side, round trips and flow takes
        bought under the FV of when they opened - (shares, average entry on that side). Ladder lots keep their own
        close (Phase 2). {} when the ledger is unreadable."""
        from . import ledger

        mid_of = {ms.exchange_id: ms.market_id for ms in states.values()}
        acc: dict[tuple[str, str], list[float]] = {}
        try:
            for r in ledger.open_lots(self.store):
                if ledger.family(r["origin"]) not in ("cheap", "roundtrip", "flow"):
                    continue
                ex, sd = str(r["exchange_id"]), str(r["side"])
                f0 = self._fv_at_open(str(r["lot_id"]), mid_of.get(ex), float(r["opened_at"] or 0.0))
                e = float(r["entry"] or 0.0)
                if f0 is None or e >= (f0 if sd == "YES" else 1.0 - f0) - 1e-9:
                    continue
                a = acc.setdefault((ex, sd), [0.0, 0.0])
                a[0] += float(r["q_now"] or 0.0)
                a[1] += float(r["q_now"] or 0.0) * e
        except Exception as e:  # noqa: BLE001 - no ledger: no fast exits (the other exits stand)
            log.warning("under-FV lots: %s", e)
            return {}
        return {k: (v[0], v[1] / v[0]) for k, v in acc.items() if v[0] > 0}

    def fv_split(self, states: dict[str, MarketState], now: float, used: float) -> tuple[float, float] | None:
        """10-03 morning item 2: the fast book's stock at cost split into (bought above FV, bought under FV) - the open
        fast lots (cheap side, round trips, flow takes, ladders; lot ledger) by entry vs the FV of when they opened, the
        shares applied to `used` (the caps' own figure). None when the ledger is unreadable or holds no fast lot while
        stock is held (then one cap counts all). Cached 60 s."""
        from . import ledger

        cache = self.__dict__.get("_fv_split")
        if cache is not None and 0 <= now - cache[0] < 60:
            above, under = cache[1]
        else:
            mid_of = {ms.exchange_id: ms.market_id for ms in states.values()}
            above = under = 0.0
            try:
                for r in ledger.open_lots(self.store):
                    if ledger.family(r["origin"]) not in ("cheap", "roundtrip", "flow", "ladder", "touch"):
                        continue
                    f0 = self._fv_at_open(str(r["lot_id"]), mid_of.get(str(r["exchange_id"])), float(r["opened_at"] or 0.0))
                    cost = float(r["q_now"] or 0.0) * float(r["entry"] or 0.0)
                    if f0 is not None and float(r["entry"] or 0.0) < (f0 if r["side"] == "YES" else 1.0 - f0) - 1e-9:
                        under += cost
                    else:
                        above += cost  # (no FV known: counted against the 90% cap, the stricter side)
            except Exception as e:  # noqa: BLE001 - no ledger: one cap for all
                log.warning("fv split: %s", e)
                return None
            self._fv_split = (now, (above, under))
        if above + under <= 1e-9:
            return None if used > 1e-9 else (0.0, 0.0)
        return used * above / (above + under), used * under / (above + under)

    def deep_lots(self, states: dict[str, MarketState], now: float) -> dict[tuple[str, str], tuple[float, float]]:
        """Overnight orders 10-03 Phase 4: the fast book's open lots (cheap side, round trips, flow takes, ladders)
        bought catcher.deep_pts+ under the FV of when they opened (fv_log, looked up once per lot) and open
        catcher.deep_sell_h+ hours - per (exchange, 'YES'/'NO') -> (shares, average entry on that side). {} when off."""
        from . import ledger

        c = self.cfg.catcher
        if not c.deep_market_pct or not c.deep_sell_h:
            return {}
        mid_of = {ms.exchange_id: ms.market_id for ms in states.values()}
        memo: dict[str, float | None] = self.__dict__.setdefault("_deep_fv0", {})
        cut = now - c.deep_sell_h * 3600.0
        acc: dict[tuple[str, str], list[float]] = {}
        try:
            for r in ledger.open_lots(self.store):
                op = float(r["opened_at"] or 0.0)
                if op > cut or ledger.family(r["origin"]) not in ("cheap", "roundtrip", "flow", "ladder", "touch"):
                    continue
                ex, sd, lid = str(r["exchange_id"]), str(r["side"]), str(r["lot_id"])
                if lid not in memo:
                    mid = mid_of.get(ex)
                    if mid is None:
                        continue
                    row = self.store.one("SELECT fv FROM fv_log WHERE market_id=? AND ts<=? AND fv IS NOT NULL "
                                         "ORDER BY ts DESC LIMIT 1", (mid, op))
                    memo[lid] = float(row["fv"]) if row and row["fv"] is not None else None
                fv0 = memo[lid]
                if fv0 is None:
                    continue
                entry = float(r["entry"] or 0.0)
                if (fv0 if sd == "YES" else 1.0 - fv0) - entry < c.deep_pts / 100.0 - 1e-9:
                    continue
                a = acc.setdefault((ex, sd), [0.0, 0.0])
                a[0] += float(r["q_now"] or 0.0)
                a[1] += float(r["q_now"] or 0.0) * entry
        except Exception as e:  # noqa: BLE001 - no ledger: no deep sale (the other exits stand)
            log.warning("deep lots: %s", e)
            return {}
        return {k: (v[0], v[1] / v[0]) for k, v in acc.items() if v[0] > 0}

    def slow_lots(self) -> dict[tuple[str, str], float] | None:
        """One book: the slow book's open lots at cost per (exchange, 'YES'/'NO') - lots the old walls, swept takes,
        the sniper or orders of unknown origin opened (lot ledger; cheap-side, round-trip, flow-take, fade and ticket
        lots are not slow). What a position holds beyond them is round-trip stock. None = the ledger is unreadable
        (then no stock counts as round-trip stock). Cached 60 s."""
        from . import ledger

        now = self.clock()
        cache = self.__dict__.get("_slow_lots")
        if cache is not None and 0 <= now - cache[0] < 60:
            return cache[1]
        out: dict[tuple[str, str], float] | None = defaultdict(float)
        try:
            for r in ledger.open_lots(self.store):
                if ledger.family(r["origin"]) in ("cheap", "roundtrip", "flow", "fade", "lottery", "ladder", "touch", "mid", "cov", "sl"):
                    continue
                out[(str(r["exchange_id"]), str(r["side"]))] += ledger.lot_cost(r)
            out = dict(out)
        except Exception as e:  # noqa: BLE001
            log.warning("slow lots: %s", e)
            out = None
        self._slow_lots = (now, out)
        return out

    def tuned(self, now: float, key: str, default: float) -> float:
        """Overnight orders 10-03 Phase 6: a value the tuning loop (tools/tune.py) set inside its bounds - kv 'tune'
        {"reserve_pct": 15 | 30 | 40, "bid_market_pct": 8 | 12} - else the config's. Cached 60 s."""
        cache = self.__dict__.get("_tune")
        if cache is None or not (0 <= now - cache[0] < 60):
            try:
                row = self.store.one("SELECT value FROM kv WHERE key='tune'")
                st = json.loads(row["value"]) if row and row["value"] else {}
            except Exception:
                st = {}
            cache = (now, st if isinstance(st, dict) else {})
            self._tune = cache
        v = cache[1].get(key)
        try:
            return float(v) if v is not None else default
        except (TypeError, ValueError):
            return default

    def qp_reverted(self, now: float) -> set[str]:
        """Overnight orders 10-03 Phase 3/6: the markets the tuning loop took off queue priority (kv 'qp' {"revert":
        [exchange ids]}: their realized per round trip was not positive over 10+ round trips). Cached 60 s."""
        cache = self.__dict__.get("_qp_rev")
        if cache is not None and 0 <= now - cache[0] < 60:
            return cache[1]
        try:
            row = self.store.one("SELECT value FROM kv WHERE key='qp'")
            st = json.loads(row["value"]) if row and row["value"] else {}
        except Exception:
            st = {}
        out = {str(x) for x in (st.get("revert") or [])}
        self._qp_rev = (now, out)
        return out

    def local_values(self, ms: MarketState, bid_m: float, ask_m: float) -> tuple[float, float] | None:
        """10-03 afternoon item 5: the entry formula's fallback when the exit never comes - (what our full size of YES would
        fetch walking the others' resting bids now, the price our full size of YES would cost bought back up the others'
        resting asks: the NO side mirrored). Our full size: the market's bid budget (cheap_bid_market_pct of bankroll) in
        shares at the level the sweeps reach. Shares past the depth: 0 for YES sold, 1.0 for YES bought back. None when
        off (catcher.local_value false) or no book: FV stays the fallback."""
        c = self.cfg.catcher
        o = ms.others
        if not c.local_value or o is None:
            return None
        bank = max(0.0, float(self.__dict__.get("_cap_bank") or self.__dict__.get("_last_bankroll") or 0.0))  # (item 5)
        cash = bank * c.cheap_bid_market_pct / 100.0
        if cash <= 0:
            return None

        def walk(levels, q: float, worst: float) -> float:
            left, got = q, 0.0
            for lv in levels:
                take = min(left, float(lv.quantity))
                got += take * float(lv.price)
                left -= take
                if left <= 1e-9:
                    break
            return (got + max(0.0, left) * worst) / q

        qy = cash / max(bid_m, 0.005)
        qn = cash / max(1.0 - ask_m, 0.005)
        return round(walk(o.bids, qy, 0.0), 4), round(walk(o.asks, qn, 1.0), 4)

    def rt_mid(self, ms: MarketState) -> bool:
        """10-04 phase 3: a market priced catcher.rt_mid_lo-rt_mid_hi (the platform's mid; FV where the book is one-sided)
        that neither the cheap side nor the ladder covers (no cheap contract by the cheap side's own rule)."""
        c = self.cfg.catcher
        o = ms.others
        mid = ((o.best_bid + o.best_ask) / 2.0 if (o is not None and o.best_bid is not None and o.best_ask is not None)
               else ms.fv.fv)
        if mid is None or not (c.rt_mid_lo - 1e-9 <= mid <= c.rt_mid_hi + 1e-9):
            return False
        return catcher.cheap_side(ms, self.cfg) is None

    def in_band(self, ms: MarketState) -> bool:
        """10-04 morning item 1: a market of the band - its mid (the others' book) past the old cheap-side limits (over
        catcher.cheap_band_lo, under cheap_band_hi) and inside the widened ones (the cheap side's or the ladder's). Its
        cheap contract: YES under a mid of 0.50, NO over it. False while the band caps are off or the book is one-sided."""
        c = self.cfg.catcher
        if not (c.cheap_band_market_pct > 0 or c.cheap_band_total_pct > 0):
            return False
        o = ms.others
        if o is None or o.best_bid is None or o.best_ask is None:
            return False
        mid = (o.best_bid + o.best_ask) / 2.0
        if not (c.cheap_band_lo + 1e-9 < mid < c.cheap_band_hi - 1e-9):
            return False
        return mid <= max(c.cheap_mid_lo, c.touch_mid_lo) + 1e-9 or mid >= min(c.cheap_mid_hi, c.touch_mid_hi) - 1e-9

    def band_state(self, states: dict[str, MarketState], bankroll: float, now: float) -> dict:
        """10-04 morning item 1: the band's figures for this loop - per market the cheap contract's stock at cost (every
        play's: the position on that side), the ladder's resting entries and its own stock there, and what the cheap
        side's bid may add: the market cap (cheap_band_market_pct of bankroll) less the stock and less the ladder's share
        (its resting entries, or what is left of cheap_band_ladder_pct of bankroll for its stock + entries where it lists
        the market). In all: the stock against cheap_band_total_pct - at cheap_trim_frac of it (trim) the band's bids only
        fill the room left, at the cap none (stop)."""
        c = self.cfg.catcher
        bank = max(0.0, bankroll)
        inf = float("inf")
        cap_m = bank * c.cheap_band_market_pct / 100.0 if c.cheap_band_market_pct > 0 else inf
        cap_by = {str(k_): bank * float(v_) / 100.0 for k_, v_ in (c.cheap_band_market_pct_by or {}).items()}  # (10-10 205d)
        cap_t = bank * c.cheap_band_total_pct / 100.0 if c.cheap_band_total_pct > 0 else inf
        lad_on = c.touch_on and c.touch_ladder and not self.touch_off(now)
        lad_list = self.touch_list(states, now) if lad_on else {}
        lad_stock = self.ladder_book(states, now)["stock"] if lad_on else {}
        lad_cash = bank * min(c.touch_market_pct, c.cheap_band_ladder_pct) / 100.0
        used_ex: dict[str, float] = {}
        rest_ex: dict[str, float] = {}
        room_ex: dict[str, float] = {}
        for ms in states.values():
            if not self.in_band(ms):
                continue
            ex, o = ms.exchange_id, ms.others
            yes = (o.best_bid + o.best_ask) / 2.0 <= 0.5
            held = max(0.0, ms.position if yes else -ms.position)
            f = ms.fv.fv
            per = float(ms.avg_cost) if ms.avg_cost else ((f if yes else 1.0 - f) if f is not None else 0.0)
            used_ex[ex] = held * per
            e = 0.0
            for od in ms.open_orders:
                qm = ms.quote_meta.get(od.order_id)
                if od.open and od.yes_price is not None and qm is not None and qm.strategy.startswith("touch:e") \
                        and od.is_yes_bid == yes:
                    e += od.quantity * (od.yes_price if yes else 1.0 - od.yes_price)
            rest_ex[ex] = e
            s_l = float((lad_stock.get((ex, "YES" if yes else "NO")) or {}).get(
                "young_cost" if c.touch_count_young else "cost", 0.0))  # (late afternoon item 2: the ladder's count)
            reserve = max(e, lad_cash - s_l) if ex in lad_list else e
            room_ex[ex] = max(0.0, cap_by.get(ex, cap_m) - used_ex[ex] - reserve)
        # (10-06 18:3x A24, catcher.cheap_band_pin_outside: the pinned dump markets' stock and entries are outside the total)
        pinned = {str(x) for x in (c.dump_pin or [])} if (c.cheap_band_pin_outside and c.dump_on) else set()
        used = sum(v for k_, v in used_ex.items() if k_ not in pinned)
        trim = used >= cap_t * c.cheap_trim_frac - 1e-9
        stop = used >= cap_t - 1e-9
        left = max(0.0, cap_t - used - sum(v for k_, v in rest_ex.items() if k_ not in pinned)) if trim else inf
        return {"ts": now, "markets": set(used_ex), "cap_m": cap_m, "cap_t": cap_t, "used_ex": used_ex, "rest_ex": rest_ex,
                "cap_m_ex": {ex: cap_by[ex] for ex in used_ex if ex in cap_by},  # (10-10 205d: a market's own cap)
                "room_ex": room_ex, "used": used, "trim": trim, "stop": stop, "left": 0.0 if stop else left,
                "ladder_cash": lad_cash, "cheap_bid_ex": {},
                "pinned_out": {ex: round(used_ex[ex], 2) for ex in used_ex if ex in pinned},  # (A24)
                # (10-05 item 7c: a market's bid size with no stock of its own - past it a dump market's stock is the extras')
                "nom_ex": {ex: max(0.0, cap_by.get(ex, cap_m) - (max(rest_ex[ex], lad_cash) if ex in lad_list else rest_ex[ex]))
                           for ex in used_ex}}

    def rt_reach(self, ms: MarketState, now: float) -> dict[str, tuple] | None:
        """One book 4b (10-02 pm): the round-trip bracket for each side of a market swept both ways within
        catcher.cheap_hours, at any price level - {"bid": (bid, ask, dumps, buy sweeps, P(fill), ok, p) for buying YES
        on the dumps and selling where the buy sweeps reach, "ask": the same for selling YES (buying NO) on the buy
        sweeps and buying back on the dumps} (Engine._cheap_exit12 for the side); None = not swept both ways. Cached
        per market while its sweeps and FV hold."""
        import statistics

        f = ms.fv.fv
        if f is None:
            return None
        fr = self.flow_reach(now).get(ms.exchange_id) or {}
        b, d = fr.get("buy") or [], fr.get("dump") or []
        if not b or not d:
            return None
        up = statistics.median(x[2] for x in b)
        dn = statistics.median(x[2] for x in d)
        bid_m = round(bid_price(round(f - dn, 6)), 3)
        ask_m = round(ask_price(round(f + up, 6)), 3)
        lv = self.local_values(ms, bid_m, ask_m)  # (10-03 afternoon item 5: the fallback follows the book)
        key = (ms.exchange_id, (self.__dict__.get("_flow_reach") or (0.0,))[0], round(f, 4), lv)
        cache = self.__dict__.setdefault("_rt_cache", {})
        if key not in cache:
            if len(cache) > 2000:
                cache.clear()
            cache[key] = {s: self._cheap_exit12(ms, f, b, d, bid_m, ask_m, side=s, local=lv) for s in ("bid", "ask")}
        return cache[key]

    def _cheap_exit12(self, ms: MarketState, f: float, buys: list, dumps: list, bid_m: float, ask_m: float,
                      side: str | None = None, hours: float | None = None,
                      local: tuple[float, float] | None = None) -> tuple:
        """Before-leaving orders item 2: the bid and ask maximizing P(the bid fills) x [p x (ask - bid) - (1 - p) x
        (bid - FV)]: P(fill) = the share of the dumps (re-anchored to the FV now) reaching the bid; p = the share of
        those dumps followed within catcher.cheap_exit_hours by a buy sweep one tick through the ask (the depth ahead
        of us at that price). NO side mirrored: the YES offer fills on buy sweeps, its exit (a YES bid) on a dump
        within the hours after, and an exit that never comes loses FV - offer. Only where the bracket is positive;
        ask - bid >= cheap_min_spread. -> (bid, ask, dumps, buy sweeps, P(fill), ok, p); ok False = no bid here (the
        median levels stay for the stock's exits)."""
        import bisect

        c = self.cfg.catcher
        hold = (hours or c.cheap_exit_hours) * 3600.0  # (10-03 morning item 1: the cheap side's entries on 12 h)
        sp = c.cheap_min_spread
        cs = side or catcher.cheap_side(ms, self.cfg)  # (one book 4b: either side, any price level)
        lows = [(x[0], f - x[2]) for x in dumps]
        highs = [(x[0], f + x[2]) for x in buys]
        nd, nb = len(lows), len(highs)
        best = None
        if cs == "bid" and nd:
            fills = sorted(lo for _, lo in lows)
            after = sorted(max((hi for tb, hi in highs if td < tb <= td + hold), default=-1.0) for td, _ in lows)
            a = round(0.005 + sp, 3)
            while a <= min(0.995, after[-1] - TICK) + 1e-9:
                rb_ = nd - bisect.bisect_left(after, a + TICK - 1e-9)
                p = ((rb_ + 1) / (nd + 3)) if c.p_shrink else rb_ / nd  # (10-03 night item 4: p shrunk)
                if p > 0:
                    bb = 0.005
                    while bb <= a - sp + 1e-9:
                        pf = bisect.bisect_right(fills, bb + 1e-9) / nd
                        if pf > 0:
                            br = p * (a - bb) - (1.0 - p) * (bb - (local[0] if local else f))  # (item 5: local value)
                            if br > 0 and (best is None or pf * br > best[0] + 1e-12):
                                best = (pf * br, bb, a, pf, p)
                        bb = round(bb + TICK, 3)
                a = round(a + TICK, 3)
        elif cs == "ask" and nb:
            fills = sorted(hi for _, hi in highs)
            after = sorted(min((lo for td, lo in lows if tb < td <= tb + hold), default=2.0) for tb, _ in highs)
            bb = max(0.005, round(bid_price(max(0.005, after[0] + TICK)), 3))
            while bb <= 0.995 - sp + 1e-9:
                rb_ = bisect.bisect_right(after, bb - TICK + 1e-9)
                p = ((rb_ + 1) / (nb + 3)) if c.p_shrink else rb_ / nb  # (10-03 night item 4: p shrunk)
                if p > 0:
                    a = round(bb + sp, 3)
                    while a <= min(0.995, fills[-1]) + 1e-9:
                        pf = (nb - bisect.bisect_left(fills, a - 1e-9)) / nb
                        if pf > 0:
                            br = p * (a - bb) - (1.0 - p) * ((local[1] if local else f) - a)  # (item 5: local value)
                            if br > 0 and (best is None or pf * br > best[0] + 1e-12):
                                best = (pf * br, bb, a, pf, p)
                        a = round(a + TICK, 3)
                bb = round(bb + TICK, 3)
        if best is not None:
            # (10-04 add-on T1: the median hours from an entry-side sweep to the exit-side sweep through the exit, inside
            # the hold - the time the cash is held when the exit comes; None = none came)
            if cs == "bid":
                gaps = [next((tb - td for tb, hi in sorted(highs) if td < tb <= td + hold and hi >= best[2] + TICK - 1e-9),
                             None) for td, _ in lows]
            else:
                gaps = [next((td - tb for td, lo in sorted(lows) if tb < td <= tb + hold and lo <= best[1] - TICK + 1e-9),
                             None) for tb, _ in highs]
            gaps = sorted(g for g in gaps if g is not None)
            h_med = (gaps[len(gaps) // 2] / 3600.0) if gaps else None
            return (best[1], best[2], len(dumps), len(buys), best[3], True, best[4], h_med)
        return (bid_m, ask_m, len(dumps), len(buys), None, False, None, None)

    def cheap_realized(self) -> float:
        """Item 3: the profit closed cheap-side round trips locked (the stock's closing fills: per share over the
        position's average cost, times shares; recorded since fill_edges has the locked column)."""
        try:
            r = self.store.one("SELECT SUM(locked * qty) s FROM fill_edges WHERE rule LIKE 'unwind:cheap%' "
                               "AND locked IS NOT NULL")
            return float(r["s"] or 0.0) if r else 0.0
        except Exception:
            return 0.0

    def fast_brake(self, now: float) -> dict:
        """Amendment item 2 (10-02 pm): the brake on results. Realized profit of the fast book's round trips over the
        trailing catcher.fast_brake_hours - their closes (fill_edges rule 'unwind:cheap%': the cheap-side, flow-take and
        round-trip stock's one close; locked x shares over the position's average cost), the old-formula lots' losses
        ('unwind:cheap-old', post-report item 2) left out. Negative -> on (every fast-book bid x fast_brake_factor);
        on and a later trailing window positive -> off. kv 'fast_brake'; each change a WARN 'fast-book brake' (alerted).
        Cached 60 s."""
        c = self.cfg.catcher
        cache = self.__dict__.get("_fast_brake")
        if cache is not None and 0 <= now - cache["ts"] < 60:
            return cache
        try:
            row = self.store.one("SELECT value FROM kv WHERE key='fast_brake'")
            st = json.loads(row["value"]) if row and row["value"] else {}
        except Exception:
            st = {}
        on = bool(st.get("on"))
        realized = None

        def window(hours: float) -> float | None:
            try:
                r = self.store.one("SELECT SUM(locked * qty) s, COUNT(*) n FROM fill_edges WHERE ts > ? AND locked IS NOT "
                                   "NULL AND rule LIKE 'unwind:cheap%' AND NOT (rule LIKE 'unwind:cheap-old%' AND locked "
                                   "< 0)", (now - hours * 3600.0,))
                return float(r["s"] or 0.0) if r and r["n"] else 0.0
            except Exception:
                return None

        if c.fast_brake_hours:
            realized = window(c.fast_brake_hours)
        # 10-03 item 8: fires only below -fast_brake_loss_pct of bankroll over the trailing fast_brake_hours (12); back
        # to full after a positive trailing fast_brake_restore_hours (6). 0 = the 10-02 rule (below 0, same window)
        # (10-05 item 1a: the bid base when risk.safety_base_bid)
        line = -(self.safety_bank(float(self.__dict__.get("_last_bankroll") or 0.0)) * c.fast_brake_loss_pct / 100.0) \
            if c.fast_brake_loss_pct else 0.0
        back = window(c.fast_brake_restore_hours) if (c.fast_brake_restore_hours and on) else realized
        if realized is not None:
            if not on and realized < line - 1e-9:
                on = True
                self.store.log("WARN", f"fast-book brake on: realized round trips over the last {c.fast_brake_hours:g} h "
                                       f"{realized:+,.0f} (line {line:+,.0f}) - every fast-book bid x {c.fast_brake_factor:g}",
                               realized=round(realized, 2))
            elif on and back is not None and back > 1e-9:
                on = False
                self.store.log("WARN", f"fast-book brake off: realized round trips over the last "
                                       f"{c.fast_brake_restore_hours or c.fast_brake_hours:g} h {back:+,.0f} - full bids again",
                               realized=round(back, 2))
            if on != bool(st.get("on")) or st.get("realized") is None or abs((st.get("realized") or 0) - realized) > 1:
                self.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('fast_brake', ?, ?)",
                                   (json.dumps({"on": on, "since": now if on != bool(st.get("on")) else st.get("since"),
                                                "realized": round(realized, 2)}), now))
        out = {"ts": now, "on": on and bool(c.fast_brake_hours), "realized": None if realized is None else round(realized, 2),
               "factor": c.fast_brake_factor if (on and c.fast_brake_hours) else 1.0}
        self._fast_brake = out
        return out

    def dump_markets(self, now: float) -> dict[str, dict]:
        """10-05 orders item 7: the dump list from kv 'dump_markets' (tools/dump_markets.py; read once a minute) as
        {exchange: {extra: the largest dump's measured extra in shares, ...}}. {} while catcher.dump_on is off, the list
        is missing, or it is older than dump_stale_h (warned once) - then every bid has its ranked size. Sets
        _dump_dropped: the markets that may still have a dump-size order resting with no extra of theirs now."""
        c = self.cfg.catcher
        cache = self.__dict__.get("_dump_c")
        if cache is not None and abs(now - cache[0]) < 60.0 and cache[2] == c.dump_on:
            return cache[1]
        out: dict[str, dict] = {}
        try:
            row = self.store.one("SELECT value FROM kv WHERE key='dump_markets'")
            d = json.loads(row["value"]) if row and row["value"] else {}
            ts = float(d.get("ts") or 0.0) if d else 0.0
            self._dump_age_h = round((now - ts) / 3600.0, 2) if d else None
            if not c.dump_on:
                pass
            elif d and now - ts <= c.dump_stale_h * 3600.0:
                out = {str(k): v for k, v in (d.get("markets") or {}).items() if float((v or {}).get("extra") or 0.0) > 0}
                self._dump_stale = False
            elif d and not self.__dict__.get("_dump_stale"):
                self._dump_stale = True
                self.store.log("WARN", f"dump markets: the list is {(now - ts) / 3600.0:.1f} h old (over {c.dump_stale_h:g} h) - "
                                       "every bid keeps its ranked size until it is recomputed")
            # (170a: a market dropped at the last recompute - or on a list that is stale or switched off - may have a
            # dump-size order resting still: _catchers has it placed again at the size wanted now)
            self._dump_dropped = ({str(x) for x in (d.get("dropped") or [])}
                                  | {str(k) for k in (d.get("markets") or {})}) - set(out) if d else set()
        except Exception as e:  # noqa: BLE001 - no reading: the ranked sizes
            log.warning("dump markets: %s", e)
        if c.dump_on:  # 10-05 17:2x item 13 (177): on the list by the strategist's order, whatever the recompute says - the
            for ex_p in (c.dump_pin or []):  # extra bounded by dump_mult and the caps alone
                if str(ex_p) not in out:
                    out[str(ex_p)] = {"extra": 1e12, "pinned": True}
            for ex_h in (getattr(c, "dump_hold_by", None) or {}):  # (10-12 210: a hold market joins the list - its own walls)
                if str(ex_h) not in out:
                    out[str(ex_h)] = {"extra": 0.0, "hold": True}
            self.__dict__["_dump_dropped"] = set(self.__dict__.get("_dump_dropped") or set()) - {str(x) for x in (c.dump_pin or [])}
            # 10-09 22:0x item 3 (A54 joins): a joined market under 193 or a fixed exit is not eligible - off the list while
            # it is (193's exit and the fixed exits stay theirs); logged when that set changes
            join = {str(x) for x in (c.dump_join_level_cash or {})} | {str(x) for x in (self.cfg.unwind.dump_exit_auto or [])}
            if join:
                blk = sorted(join & self.join_blocked() & set(out))
                # (10-11 21:1x A3: a hold market stays on the list though 193 had it - 193 never touches hold stock; the
                # strategist's fixed exits and tickets still take it)
                hold_c = {str(x) for x in (getattr(c, "dump_hold_by", None) or {})}
                if hold_c:
                    u_ = self.cfg.unwind
                    fx_tk = {str(k) for k in (u_.fixed_exits or {})} | {str(k) for k in (u_.ticket_markets or {})}
                    blk = [x for x in blk if x not in hold_c or x in fx_tk]
                for ex_j in blk:
                    out.pop(ex_j, None)
                if blk != self.__dict__.get("_join_blk_logged"):
                    self._join_blk_logged = blk
                    if blk:
                        self.store.log("INFO", f"dump list (A54 joins): {', '.join(blk)} not eligible while under 193 or a fixed "
                                               "exit - off the dump list")
        self._dump_c = (now, out, c.dump_on)
        return out

    def join_blocked(self) -> set[str]:
        """10-09 22:0x item 3 (A54 joins): the markets a join may not take - 193's (the dead-cash rule's, in memory, or its
        kv 'dead_cash' record on a first loop) and the fixed exits' (unwind.fixed_exits, the tickets). A dump market's own
        three exits do not count here. 10-12 12:3x (211, the 1072 join fix): a market whose unwind.dead_cash_dump_h_by_market
        is off (0: 209's six) is not blocked by 193's record - it stays on the dump list, where its dump stock is outside
        193 (its dump hours 0), so 193 lets it go in the same loop and its thirds rest; a fixed exit or a ticket still
        blocks it."""
        u = self.cfg.unwind
        out = {str(k) for k in (u.fixed_exits or {})} | {str(k) for k in (u.ticket_markets or {})}
        dead = self.__dict__.get("_dead_cash")
        if dead is None:
            try:
                row = self.store.one("SELECT value FROM kv WHERE key='dead_cash'")
                dead = ((json.loads(row["value"]) if row and row["value"] else {}) or {}).get("mk") or {}
            except Exception:  # noqa: BLE001
                dead = {}
        off = {str(k) for k, v in (u.dead_cash_dump_h_by_market or {}).items() if float(v or 0.0) <= 0.0}  # (211)
        return out | ({str(k) for k in dead} - off)

    def dump_exit_auto_mults(self, now: float) -> dict[str, list]:
        """10-09 22:0x item 3 (A54 joins, unwind.dump_exit_auto): {exchange: its three exit multipliers} - its own dumps'
        quartiles (A54's form), recomputed every dump_exit_auto_h and kept in kv 'dump_exit_auto'; a market with under
        dump_exit_auto_min dumps has none here (dump_exit_mults_by or dump_exit_mults stand)."""
        u = self.cfg.unwind
        mk = [str(x) for x in (u.dump_exit_auto or [])]
        if not mk:
            return {}
        st = self.__dict__.get("_dump_auto")
        if st is None:
            try:
                row = self.store.one("SELECT value FROM kv WHERE key='dump_exit_auto'")
                st = json.loads(row["value"]) if row and row["value"] else {}
            except Exception:  # noqa: BLE001
                st = {}
            self._dump_auto = st
        changed = False
        for ex in mk:
            e = st.get(ex) or {}
            if e and 0 <= now - float(e.get("at") or 0.0) < u.dump_exit_auto_h * 3600.0:
                continue
            got = self.dump_auto_quartiles(ex, now)
            st[ex] = {"at": now, "mults": got[0] if got else None, "n": got[1] if got else 0}
            changed = True
            self.store.log("INFO", (f"dump exits (A54 joins): {ex} its three at x{got[0][0]:.3f} / x{got[0][1]:.3f} / "
                                    f"x{got[0][2]:.3f} - the quartiles of its latest {got[1]} dumps' 12 h peaks over their lows"
                                    if got else f"dump exits (A54 joins): {ex} has under {u.dump_exit_auto_min} dumps of "
                                    f"{u.dump_exit_auto_shares:,.0f}+ in {u.dump_exit_auto_days:g} days - its exits as configured"),
                           exchange=ex)
        if changed:
            try:
                self.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('dump_exit_auto', ?, ?)",
                                   (json.dumps(st), now))
            except Exception as e:  # noqa: BLE001 - kept in memory
                log.warning("dump exit auto: %s", e)
        return {ex: [float(x) for x in st[ex]["mults"]] for ex in mk if (st.get(ex) or {}).get("mults")}

    def dump_auto_quartiles(self, ex: str, now: float) -> tuple[list, int] | None:
        """A54's form for one market: its latest dump_exit_auto_n dumps (market_sweeps: one order a timestamp, walked down,
        dump_exit_auto_shares+) in dump_exit_auto_days with 12 h behind them; each one's highest print within 12 h over
        its low; the 25th / 50th / 75th percentiles of those gains -> ([1 + each], dumps) or None under the minimum."""
        import bisect

        u = self.cfg.unwind
        t0 = now - u.dump_exit_auto_days * 86400.0
        try:
            rows = self.store.query("SELECT ts, price, size FROM t_trades WHERE exchange_id=? AND ts > ? AND ts <= ? "
                                    "ORDER BY ts, trade_id", (ex, t0, now))
        except Exception:  # noqa: BLE001
            return None
        prints = [(float(r["ts"]), float(r["price"]), float(r["size"] or 0.0)) for r in rows]
        if not prints:
            return None
        ts_ = [p[0] for p in prints]
        dumps = [(t, low) for t, low, sz, d in self.market_sweeps(ex, prints)
                 if d < 0 and sz >= u.dump_exit_auto_shares - 1e-6 and t + 12 * 3600.0 <= now and low > 0]
        dumps = dumps[-max(1, int(u.dump_exit_auto_n)):]
        gains = []
        for t, low in dumps:
            i0, i1 = bisect.bisect_right(ts_, t), bisect.bisect_right(ts_, t + 12 * 3600.0)
            if i1 > i0:
                gains.append(max(p[1] for p in prints[i0:i1]) / low - 1.0)
        if len(gains) < max(1, int(u.dump_exit_auto_min)):
            return None
        gains.sort()

        def q(p_: float) -> float:
            k_ = (len(gains) - 1) * p_
            f_, c_ = int(k_), min(int(k_) + 1, len(gains) - 1)
            return gains[f_] + (gains[c_] - gains[f_]) * (k_ - f_)

        return [round(1.0 + max(0.0, q(p_)), 4) for p_ in (0.25, 0.5, 0.75)], len(gains)

    def cheap_cap(self, bankroll: float, now: float, inv: float, inv_ex: dict[str, float],
                  q_ex: dict[str, tuple[float, float]]) -> dict:
        """Item 3: the cheap-side caps now (published in the heartbeat): the total % of bankroll - the owner's
        SIGCUP_CHEAP_CAP_PCT (add-on item 3: /etc/sigcup/env, synced into kv by tools/env_sync.py within a minute;
        0 = no new cheap-side bids, the stock keeps its closes), else catcher.cheap_total_pct - and the per-market %
        (no automatic raise any more), the stock at cost, and the old-lot stop: lots older than cheap_old_h
        (old_shares' FIFO lots from the position reads; any non-cheap part of a position, held tickets, counted as
        its oldest) at the position's average cost above cheap_old_frac of the total cap."""
        c = self.cfg.catcher
        realized = self.cheap_realized()
        hi = False  # add-on item 3: the automatic raise to 20% / 5% is removed
        tot, src = c.cheap_total_pct, "config"
        try:
            row = self.store.one("SELECT value FROM kv WHERE key='env:SIGCUP_CHEAP_CAP_PCT'")
        except Exception:
            row = None
        raw = (row["value"] if row is not None else None) or ""
        if str(raw).strip():
            try:
                v = float(str(raw).strip())
            except ValueError:
                v = -1.0
            env_max = max(100.0, float(c.cheap_cap_env_max))  # (10-04 evening item 2: over 100 only where the config allows)
            if 0.0 <= v <= env_max:
                tot, src = v, "env"
            elif self.__dict__.get("_cheap_env_bad") != raw:
                self.store.log("WARN", f"SIGCUP_CHEAP_CAP_PCT is not a number from 0 to {env_max:g}: ignored",
                               value=str(raw)[:20], cap_pct=tot)
            self._cheap_env_bad = raw if src != "env" else None
        mkt = c.cheap_market_pct
        if c.cheap_cap_base_pct > 0:  # before-leaving item 3: the held cap grows (and shrinks) with realized profit
            steps = int(realized / c.cheap_cap_step_profit) if c.cheap_cap_step_profit > 0 else 0
            proof = min(c.cheap_cap_max_pct, max(c.cheap_cap_min_pct, c.cheap_cap_base_pct + c.cheap_cap_step_pct * steps))
            ceiling = tot
            tot = min(proof, ceiling)
            src = f"proof ({src} ceiling {ceiling:g}%)"
            try:
                row = self.store.one("SELECT value FROM kv WHERE key='cheap_cap_step'")
                prev = float(row["value"]) if row and row["value"] else None
            except Exception:
                prev = None
            if prev is None or abs(prev - tot) > 1e-9:
                self.store.log("WARN", f"cheap-side cap: now {tot:g}% of bankroll at cost"
                                       + (f" (was {prev:g}%)" if prev is not None else "")
                                       + f"; realized cheap-side profit {realized:+,.0f}", ceiling=ceiling)
                self.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('cheap_cap_step', ?, ?)",
                                   (str(tot), now))
        bank = max(0.0, bankroll)
        cap_total = bank * tot / 100.0
        lots = self.__dict__.get("_lots") or {}
        cut = now - c.cheap_old_h * 3600.0
        old = 0.0
        for ex, cost in inv_ex.items():
            cq, allq = q_ex.get(ex, (0.0, 0.0))
            if cq <= 0:
                continue
            old_q = sum(abs(x[0]) for x in (lots.get(ex) or []) if x[1] <= cut) - max(0.0, allq - cq)
            old += max(0.0, min(cq, old_q)) * cost / cq
        stop = bool(c.cheap_old_frac) and old > c.cheap_old_frac * cap_total + 1e-9
        if stop and not self.__dict__.get("_cheap_stop"):
            self.store.log("WARN", "item 3: cheap-side lots older than the limit hold over the cap share - no new "
                                   "cheap-side bids", old_cost=round(old), cap_total=round(cap_total))
        self._cheap_stop = stop
        out = {"total_pct": tot, "market_pct": mkt, "realized": round(realized, 2), "inventory_cost": round(inv, 2),
               "old_half_cap_stop": stop, "old_cost": round(old, 2), "cap_total": round(cap_total, 2),
               "cap_market": round(bank * mkt / 100.0, 2), "raised": hi, "source": src}
        self._cheap_cap = out
        return out

    def flow_proof(self, now: float, bank: float) -> dict:
        """Post-report orders item 3 / amendment item 4: the flow takes' record from the lot ledger - open flow-take
        stock at cost (lots a take of ours opened, still open), and closed round trips (a take whose lots have all
        closed: per lot, the shares x (the average closing fill in that market while it went - fill_edges, sells for
        YES lots, YES buys for NO lots - less its entry); no closing fill found = not counted). Proven (sticky, kv
        'flow_proof', logged) once flow_take_proof_trips of them were profitable and their total is positive.
        Cached 60 s."""
        from . import ledger

        c = self.cfg.catcher
        cache = self.__dict__.get("_flow_proof")
        if cache is not None and 0 <= now - cache["ts"] < 60:
            return cache
        try:
            row = self.store.one("SELECT value FROM kv WHERE key='flow_proof'")
            st = json.loads(row["value"]) if row and row["value"] else {}
        except Exception:
            st = {}
        ledger.ensure(self.store)
        lots = self.store.query("SELECT * FROM lot_ledger WHERE origin LIKE 'taker:flow%'")
        open_cost = sum(ledger.lot_cost(r) for r in lots if r["gone_at"] is None)
        by_order: dict[str, list] = defaultdict(list)
        for r in lots:
            by_order[str(r["order_id"] or r["lot_id"])].append(r)
        trips = []
        for oid, rs in by_order.items():
            if any(r["gone_at"] is None for r in rs):
                continue
            pnl, known = 0.0, True
            for r in rs:
                yes = r["side"] == "YES"
                try:
                    f = self.store.one("SELECT SUM(price * qty) pq, SUM(qty) q FROM fill_edges WHERE exchange_id=? AND "
                                       "side=? AND ts > ? AND ts <= ?", (r["exchange_id"], "sell" if yes else "buy",
                                                                         float(r["last_seen"]) - 600.0,
                                                                         float(r["gone_at"]) + 60.0))
                except Exception:  # no fill_edges yet
                    f = None
                if f is None or not f["q"]:
                    known = False
                    break
                px = float(f["pq"]) / float(f["q"])
                pnl += float(r["q_first"]) * ((px if yes else 1.0 - px) - float(r["entry"]))
            if known:
                trips.append((oid, pnl))
        good = sum(1 for _, p in trips if p > 0)
        total = sum(p for _, p in trips)
        proven = bool(st.get("proven")) or (good >= c.flow_take_proof_trips and total > 0)
        if proven and not st.get("proven"):
            self.store.log("WARN", f"flow takes proven: {good} profitable round trips closed ({total:+,.0f} in all) - "
                                   f"limits now {c.flow_take_pct_proven or c.flow_take_pct:g}% a take, "
                                   f"{c.flow_take_hour_pct_proven or c.flow_take_hour_pct:g}% an hour",
                           trips=len(trips), open_cost=round(open_cost))
            self.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('flow_proof', ?, ?)",
                               (json.dumps({"proven": True, "at": now, "good": good, "total": round(total, 2)}), now))
        off = bool(st.get("off"))
        if c.flow_take_off_trips and not off and len(trips) >= c.flow_take_off_trips and total < 0:
            off = True  # 10-03 item 6: negative in all after 15 closed round trips - flow takes off (sticky, alerted)
            self.store.log("WARN", f"flow takes off: {len(trips)} closed round trips, {total:+,.0f} in all (10-03 item 6)",
                           profitable=good)
            st2 = dict(st)
            st2.update({"off": True, "off_at": now, "proven": proven})
            self.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('flow_proof', ?, ?)",
                               (json.dumps(st2), now))
        gate = bank * c.flow_take_gate_pct / 100.0
        held = not proven and open_cost > gate
        if held != bool(self.__dict__.get("_flow_held")):
            self.store.log("INFO", ("flow takes held: open flow-take stock over the gate" if held
                                    else "flow takes free: open flow-take stock under the gate"),
                           open_cost=round(open_cost), gate=round(gate), closed=len(trips), profitable=good)
        self._flow_held = held
        out = {"ts": now, "proven": proven, "off": off, "open_cost": round(open_cost, 2), "gate": round(gate, 2), "held": held,
               "closed": len(trips), "profitable": good, "total": round(total, 2)}
        self._flow_proof = out
        return out

    def flow_takes(self, states: dict[str, MarketState], bankroll: float, cash: float | None, now: float) -> list[Intent]:
        """Three-hour orders step 4: in the cheap-side markets being bid (the exit12 bracket positive), take the
        others' resting orders at x when p x (ask - x) - (1 - p) x (x - FV) >= catcher.flow_take_min_edge a share - p
        and the ask (the stock's exit) from the cheap-side fit; NO side mirrored: sell YES into bids at x when p x (x -
        bid) - (1 - p) x (FV - x) >= it. Each take <= flow_take_pct of bankroll and <= the free cash; all of them <=
        flow_take_hour_pct an hour; inside the cheap-side held cap (total and per market). The stock's exit goes up on
        the next loop (the cheap-side close). Books older than swept_take_book_age_s are not taken from."""
        c = self.cfg.catcher
        if not c.flow_take_min_edge or cash is None or self.cfg.is_election_night or c.cheap_bid_rule != "exit12":
            return []
        cc = self.__dict__.get("_cheap_cap") or {}
        if not cc.get("cap_total"):
            return []
        bank = max(0.0, bankroll)
        held = float(cc.get("inventory_cost") or 0.0)
        held_ex = dict(self.__dict__.get("_cheap_used_ex") or {})
        try:
            r = self.store.one("SELECT SUM(qty * CASE WHEN side='bid' THEN price ELSE 1 - price END) s FROM intents "
                               "WHERE strategy='taker:flow' AND kind='take' AND status IN ('sent', 'unknown') AND ts > ?",
                               (now - 3600.0,))
            spent = float(r["s"] or 0.0) if r else 0.0
        except Exception:
            return []
        take_pct, hour_pct = c.flow_take_pct, c.flow_take_hour_pct
        if c.flow_take_gate_pct:  # post-report item 3 / amendment item 4: the proof gate
            fp = self.flow_proof(now, bank)
            if fp.get("off"):
                return []  # 10-03 item 6: off after 15 closed round trips negative in all
            if fp["proven"]:
                take_pct = c.flow_take_pct_proven or take_pct
                hour_pct = c.flow_take_hour_pct_proven or hour_pct
            elif fp["open_cost"] > bank * c.flow_take_gate_pct / 100.0:
                return []
        room_h = bank * hour_pct / 100.0 - spent
        flow_race: dict[str, float] = {}  # (late afternoon item 4: this loop's flow takes a race)
        free = max(0.0, cash - bank * self.tuned(now, "reserve_pct", c.reserve_pct) / 100.0)  # (above the ladder reserve)
        min_q = max(1, int(self.cfg.risk.min_order_qty))
        out: list[Intent] = []
        for ms in states.values():
            f = ms.fv.fv
            cs = catcher.cheap_side(ms, self.cfg)
            if cs is None or f is None or ms.status != "open" or not ms.fv.has_fv or ms.fv.stale:
                continue
            if c.flow_close_guard and ((cs == "bid" and ms.position < -1e-9) or (cs == "ask" and ms.position > 1e-9)):
                continue  # we hold the other side here: the take would close that stock, not open cheap-side stock
            reach = self.cheap_reach(ms, now)
            if reach is None or len(reach) < 7 or not reach[5] or reach[6] is None:
                continue
            book = ms.book_ex_own
            if book is None or ms.book is None or now - ms.book.ts > c.swept_take_book_age_s:
                continue
            p, bid_x, ask_x = float(reach[6]), reach[0], reach[1]
            if cs == "bid":  # buy YES from the offers
                lv = [x for x in book.asks if x.quantity > 0 and ask_x - x.price >= c.cheap_min_spread - 1e-9
                      and p * (ask_x - x.price) - (1 - p) * (x.price - f) >= c.flow_take_min_edge - 1e-9]
                if not lv:
                    continue
                px = max(x.price for x in lv)
                cp = px
            else:  # NO side: sell YES into the bids (buy NO)
                lv = [x for x in book.bids if x.quantity > 0 and x.price - bid_x >= c.cheap_min_spread - 1e-9
                      and p * (x.price - bid_x) - (1 - p) * (f - x.price) >= c.flow_take_min_edge - 1e-9]
                if not lv:
                    continue
                px = min(x.price for x in lv)
                cp = 1.0 - px
            ex = ms.exchange_id
            # overnight Phase 4: a take deep_pts+ under FV may fill the market's stock to the deep cap (30%)
            deep = c.deep_market_pct > 0 and ((f - px) if cs == "bid" else (px - f)) >= c.deep_pts / 100.0 - 1e-9
            mcap = bank * c.deep_market_pct / 100.0 if deep else float(cc.get("cap_market") or 0.0)
            budget = min(bank * take_pct / 100.0, room_h, float(cc["cap_total"]) - held,
                         mcap - held_ex.get(ex, 0.0), free)
            if (c.cheap_band_market_pct > 0 or c.cheap_band_total_pct > 0) and self.in_band(ms):
                # 10-04 morning item 1: in the band only the room its market cap leaves after the stock, the ladder's
                # share and the cheap side's bid; none without this loop's figures or once the band's total trims
                bd = self.__dict__.get("_band")
                if bd is None or bd.get("ts") != now or "ladder_left" not in bd or bd["trim"]:
                    continue
                budget = min(budget, float(bd["room_ex"].get(ex, 0.0)))
            if c.cheap_race_pct > 0:  # (late afternoon item 4: within the race's room; none without this loop's figures)
                rc = self.__dict__.get("_race_cap")
                if rc is None or rc.get("ts") != now or not rc.get("done"):
                    continue
                rk_f = ms.race_key or f"m:{ms.market_id}"
                budget = min(budget, float(rc["after"].get(rk_f, rc.get("cap_by", {}).get(rk_f, rc["cap"])))
                             - flow_race.get(rk_f, 0.0))
            q = int(min(sum(x.quantity for x in lv), max(0.0, budget) / max(cp, 0.005)) + 1e-6)
            if q < min_q or q * cp < 25.0:
                continue
            spend = q * cp
            if c.cheap_race_pct > 0:
                flow_race[ms.race_key or f"m:{ms.market_id}"] = flow_race.get(ms.race_key or f"m:{ms.market_id}", 0.0) + spend
            room_h -= spend
            held += spend
            free -= spend
            held_ex[ex] = held_ex.get(ex, 0.0) + spend
            br = p * ((ask_x - px) if cs == "bid" else (px - bid_x)) - (1 - p) * ((px - f) if cs == "bid" else (f - px))
            out.append(Intent(strategy="taker:flow", market_id=ms.market_id, exchange_id=ex, fv=f,
                              fv_detail=ms.fv.as_dict(), book=book_summary(ms.book), kind="take", side=cs, price=round(px, 3),
                              qty=q, ttl_s=self.cfg.taker.ioc_ttl_s, priority=PRIORITY_TAKE,
                              reason=f"flow take (3h step 4): {q} {'YES' if cs == 'bid' else 'NO'} at {px:.3f} (FV {f:.3f}); "
                                     f"exit {(ask_x if cs == 'bid' else bid_x):.3f} reached after {p:.0%} of past "
                                     f"{'dumps' if cs == 'bid' else 'buy sweeps'}: {br * 100:.1f} pts a share expected"))
        return out

    def take_exit(self, ms: MarketState, side: str, now: float) -> float | None:
        """Item 4: where a lot this take opens would close - cheap-side stock (item 3): the reach level of the other
        side; any other lot (item 1): where the opposite sweeps typically reach (the wall fit). None: no such level."""
        f = ms.fv.fv
        if f is None:
            return None
        long_yes = side == "bid"
        cs = catcher.cheap_side(ms, self.cfg) if self.cfg.catcher.cheap_flow else None
        if cs is not None and ((cs == "bid") == long_yes):
            r = self.cheap_reach(ms, now)
            return None if r is None else (r[1] if long_yes else r[0])
        fs = ((self.wall_fit() or {}).get(ms.exchange_id) or {}).get("ask" if long_yes else "bid")
        if not fs or float(fs.get("p") or 0.0) <= 0.0 or fs.get("pts") is None:
            return None
        d = float(fs["pts"])
        return round(ask_price(round(f + d / 100, 6)) if long_yes else bid_price(round(f - d / 100, 6)), 3)

    def swept_takes(self, states: dict[str, MarketState], cash: float | None, now: float) -> list[Intent]:
        """Orders after R1-R4 item 4: in a market swept both ways (sweeps >= sweep_min_shares) within cheap_hours,
        take the others' resting orders priced swept_take_pts+ better than FV when the lot's exit level (take_exit)
        is >= swept_take_min_lock past the entry. No straddle filter and no free-cash threshold: the size is bounded
        by the race's cash cap less its positions at cost (per-race caps apply) and by the free cash (the platform
        checks each order alone); the part that closes a position we hold needs neither. Books older than
        swept_take_book_age_s are not taken from."""
        c = self.cfg.catcher
        if not c.swept_take_pts or cash is None or self.cfg.is_election_night:
            return []
        two = self.two_way_swept(now)
        if not two:
            return []
        room = dict(self.__dict__.get("_race_room") or {})
        free = max(0.0, cash)
        gap = c.swept_take_pts / 100.0
        min_q = max(1, int(self.cfg.risk.min_order_qty))
        out: list[Intent] = []
        for ms in states.values():
            f = ms.fv.fv
            if ms.exchange_id not in two or f is None or ms.status != "open" or not ms.fv.has_fv or ms.fv.stale:
                continue
            book = ms.book_ex_own
            if book is None or ms.book is None or now - ms.book.ts > c.swept_take_book_age_s:
                continue
            key = ms.race_key or f"m:{ms.market_id}"
            for side in ("bid", "ask"):  # bid: buy YES from the offers; ask: sell YES into the bids (= buy NO)
                lv = [x for x in (book.asks if side == "bid" else book.bids) if x.quantity > 0
                      and ((side == "bid" and x.price <= f - gap + 1e-9) or (side == "ask" and x.price >= f + gap - 1e-9))]
                if not lv:
                    continue
                px = max(x.price for x in lv) if side == "bid" else min(x.price for x in lv)
                ex = self.take_exit(ms, side, now)
                if ex is None:
                    continue
                lock = (ex - px) if side == "bid" else (px - ex)
                if lock < c.swept_take_min_lock - 1e-9:
                    continue
                qty = sum(x.quantity for x in lv)
                reducing = max(0.0, -ms.position) if side == "bid" else max(0.0, ms.position)
                cp = max(px if side == "bid" else 1.0 - px, 0.005)
                fund = max(0.0, min(room.get(key, 0.0), free)) / cp
                q = int(min(qty, reducing + fund) + 1e-6)
                if q < min_q:
                    continue
                spend = max(0.0, q - reducing) * cp
                room[key] = room.get(key, 0.0) - spend
                free -= spend
                out.append(Intent(strategy="taker:swept", market_id=ms.market_id, exchange_id=ms.exchange_id, fv=f,
                                  fv_detail=ms.fv.as_dict(), book=book_summary(ms.book), kind="take", side=side,
                                  price=round(px, 3), qty=q, ttl_s=self.cfg.taker.ioc_ttl_s, priority=PRIORITY_TAKE,
                                  reason=f"swept take (item 4): {q} {'YES' if side == 'bid' else 'NO'} at {px:.3f}, "
                                         f"{abs(f - px) * 100:.1f} pts better than FV {f:.3f}; exit level {ex:.3f} locks "
                                         f"{lock * 100:.1f} pts; race room {room.get(key, 0.0) + spend:,.0f}, free cash "
                                         f"{free + spend:,.0f}"))
        return out

    def race_sum_guard(self, intents: list[Intent], states: dict[str, MarketState]) -> list[Intent]:
        """Add-on item 2 (10-02 pm): within one race, our own resting YES bids across its party legs sum to at most
        risk.race_bid_sum_max and our own resting YES offers to at least risk.race_ask_sum_min - public arbitrage
        bots hit every leg at once when a race's best bids sum to 1.005+. Per leg, the order that counts is our best
        on that side (highest bid / lowest offer): resting (unless this loop cancels or replaces it) or new in this
        loop; a side is checked over the legs where we have one (2+ legs: a single offer is no arbitrage). While a
        side breaks its bound, of the legs' best orders the one with the least edge per unit of cash goes - a new
        one is held back this loop (what it replaces is still cancelled), a resting one is cancelled at once.
        Orders with no record of ours (manual) count but are never cancelled. Takes and pair legs do not rest."""
        rk = self.cfg.risk
        bmax, amin = rk.race_bid_sum_max, rk.race_ask_sum_min
        if not bmax and not amin:
            return intents
        by_race: dict[str, list[MarketState]] = defaultdict(list)
        for ms in states.values():
            if ms.race_key:
                by_race[ms.race_key].append(ms)
        gone = {oid for i in intents for oid in (i.cancel_order_ids or [])}
        new_by_mid: dict[str, list[Intent]] = defaultdict(list)
        for i in intents:
            if i.kind == "quote" and i.price is not None and i.side in ("bid", "ask"):
                new_by_mid[i.market_id].append(i)
        drop: set[int] = set()
        cancel_ids: dict[str, list[str]] = defaultdict(list)
        held: list[str] = []
        dump_mk: set[str] = set()
        if rk.race_keep_priority and self.cfg.catcher.dump_on:  # (A1: the markets whose cheap-side entry is a dump-size bid)
            try:
                dump_mk = {str(k_) for k_ in self.dump_markets(float(self.clock()))}
            except Exception:  # noqa: BLE001 - no list: no order counts as a dump-size bid
                dump_mk = set()
        for race, legs in by_race.items():
            if len(legs) < 2:
                continue
            for side in ("bid", "ask"):
                if (side == "bid" and not bmax) or (side == "ask" and not amin):
                    continue
                cand: dict[str, list[tuple[float, str, Any]]] = {}
                for ms in legs:
                    lst: list[tuple[float, str, Any]] = []
                    # 10-03 night item 2: only orders that open or add to a position count - a close of stock we hold
                    # (an offer from YES held, a buy-back bid for NO held: unwind*, the touch ladder's exits, risk) is
                    # neither counted nor ever dropped
                    def closes(strat: str | None, ms: MarketState = ms) -> bool:
                        return rk.race_closes_exempt and bool(strat) and strat.startswith(
                            ("unwind", "touch:x", "risk", "news:exit", "news:fast", "bank:runner", "mid:x", "cov:x",
                             "sl:x", "call:x")) and (
                            (side == "ask" and ms.position > 1e-9) or (side == "bid" and ms.position < -1e-9))

                    for o in ms.open_orders:
                        if o.open and o.yes_price is not None and o.order_id not in gone \
                                and ("bid" if o.is_yes_bid else "ask") == side \
                                and not closes(ms.quote_meta[o.order_id].strategy if o.order_id in ms.quote_meta else None):
                            lst.append((float(o.yes_price), "rest" if o.order_id in ms.quote_meta else "manual", o))
                    lst += [(float(i.price), "new", i) for i in new_by_mid.get(ms.market_id, []) if i.side == side
                            and not closes(i.strategy)]
                    if lst:
                        cand[ms.market_id] = lst
                while len(cand) >= 2:
                    best = {mid: (max(v, key=lambda x: x[0]) if side == "bid" else min(v, key=lambda x: x[0]))
                            for mid, v in cand.items()}
                    tot = sum(b[0] for b in best.values())
                    if (side == "bid" and tot <= bmax + 1e-9) or (side == "ask" and tot >= amin - 1e-9):
                        break

                    def epc(mid: str, b: tuple) -> float:  # edge at FV per unit of the cash a fill takes
                        f = states[mid].fv.fv
                        if f is None:
                            return float("-inf")
                        p = b[0]
                        return (f - p) / max(p, 0.005) if side == "bid" else (p - f) / max(1.0 - p, 0.005)

                    movable = [(mid, b) for mid, b in best.items() if b[1] != "manual"]
                    if not movable:
                        held.append(f"{race} {side}s {tot:.3f}: only manual orders left")
                        break
                    def strat_of(mid: str, b: tuple) -> str:
                        if b[1] == "new":
                            return str(b[2].strategy or "")
                        qm_ = states[mid].quote_meta.get(b[2].order_id)
                        return str(qm_.strategy or "") if qm_ is not None else ""

                    def is_cov(mid: str, b: tuple) -> bool:  # (10-05 item 8e: coverage yields to the other plays' orders)
                        return strat_of(mid, b).startswith("cov:e")

                    def keep_rank(mid: str, b: tuple) -> int:  # 10-05 21:4x item A1: the higher is kept longer
                        s_ = strat_of(mid, b)
                        if s_.startswith("catcher:wall-c") and states[mid].exchange_id in dump_mk:
                            return 3  # the dump-size bid
                        if s_.startswith("cov:e"):
                            return 2
                        if s_.startswith("mid:e"):
                            return 1
                        return 0

                    if rk.race_keep_priority:
                        mid_w, b_w = min(movable, key=lambda kv: (keep_rank(*kv), epc(*kv)))
                    else:
                        mid_w, b_w = min(movable, key=lambda kv: (not is_cov(*kv), epc(*kv)))
                    cand[mid_w].remove(b_w)
                    if not cand[mid_w]:
                        del cand[mid_w]
                    if b_w[1] == "new":
                        drop.add(id(b_w[2]))
                    else:
                        cancel_ids[mid_w].append(b_w[2].order_id)
                    held.append(f"{race} {side}s sum {tot:.3f}: {'held' if b_w[1] == 'new' else 'cancelled'} "
                                f"{states[mid_w].exchange_id} {side} {b_w[0]:.3f}")
                    if rk.race_keep_priority:  # (A1: each order held back is logged with the one kept)
                        kept_ = "; ".join(f"{states[m_].exchange_id} {strat_of(m_, k_) or 'manual'} {k_[0]:.3f}"
                                          for m_, k_ in best.items() if m_ != mid_w)
                        names_ = {3: "the dump-size bid", 2: "coverage", 1: "the mid catcher", 0: "edge per cash"}
                        self._race_keep_log(
                            f"race guard (10-05 21:4x A1): {race} {side}s {tot:.3f} past "
                            f"{(bmax if side == 'bid' else amin):.2f} - {'held back' if b_w[1] == 'new' else 'cancelled'} "
                            f"{states[mid_w].exchange_id} {strat_of(mid_w, b_w) or 'manual'} {b_w[0]:.3f} "
                            f"({names_[keep_rank(mid_w, b_w)]}); kept {kept_}",
                            (race, side, states[mid_w].exchange_id, strat_of(mid_w, b_w)))
        if not drop and not cancel_ids:
            if held:
                self._race_sum_log(held)
            return intents
        out: list[Intent] = []
        for i in intents:
            if id(i) in drop:
                if i.cancel_order_ids:
                    out.append(Intent(strategy=i.strategy, market_id=i.market_id, exchange_id=i.exchange_id,
                                      kind="cancel", cancel_order_ids=list(i.cancel_order_ids), priority=PRIORITY_CANCEL,
                                      reason="its replacement would break the race-sum guard: held back (add-on item 2)"))
                continue
            out.append(i)
        for mid, ids in cancel_ids.items():
            ms = states[mid]
            out.append(Intent(strategy="risk:race-sum", market_id=mid, exchange_id=ms.exchange_id, kind="cancel",
                              cancel_order_ids=ids, priority=PRIORITY_URGENT_CANCEL,
                              reason=f"race-sum guard (add-on item 2): our {ms.race_key} orders broke "
                                     f"{bmax:.2f} (bids) / {amin:.2f} (offers); the least edge per cash goes"))
        self._race_sum_log(held)
        return out

    def _race_keep_log(self, msg: str, key: tuple) -> None:
        """10-05 21:4x item A1: an order the race guard holds back, with the one it kept - once per order and race every
        30 minutes (the same order is held back every loop while the other leg's stands)."""
        seen = self.__dict__.setdefault("_race_keep_seen", {})
        now_ = time.time()
        if now_ - float(seen.get(key, 0.0)) >= 1800.0:
            seen[key] = now_
            self.store.log("INFO", msg)

    def _race_sum_log(self, held: list[str]) -> None:
        last = self.__dict__.get("_race_sum_logged", 0.0)
        if time.time() - last >= 600:
            self.store.log("INFO", "race-sum guard: orders held back or cancelled", n=len(held), held=held[:12])
            self._race_sum_logged = time.time()

    def no_self_cross(self, intents: list[Intent], states: dict[str, MarketState]) -> list[Intent]:
        """Orders after R1-R4 item 3: never cross our own orders, in any market. A new quote, take or pair leg that
        would meet one of our own orders on the other side - resting (also one this loop cancels: the cancel may
        land after the placement) or placed earlier in this loop's order - is held back this loop (a pair: every
        leg); what it was to replace is still cancelled."""
        by_mid: dict[str, list[Intent]] = defaultdict(list)
        for i in intents:
            by_mid[i.market_id].append(i)
        drop: set[int] = set()
        groups: set[str] = set()
        held: list[str] = []
        for mid, its in by_mid.items():
            ms = states.get(mid)
            oo = [o for o in (ms.open_orders if ms is not None else []) if o.open and o.yes_price is not None]
            bids = [o.yes_price for o in oo if o.is_yes_bid]
            asks = [o.yes_price for o in oo if not o.is_yes_bid]
            for i in sorted((i for i in its if i.kind in ("quote", "take", "pair") and i.price is not None
                             and i.side in ("bid", "ask")), key=lambda i: i.priority):
                if (i.side == "bid" and asks and i.price >= min(asks) - 1e-9) or \
                        (i.side == "ask" and bids and i.price <= max(bids) + 1e-9):
                    drop.add(id(i))
                    if i.kind == "pair" and i.group_id:
                        groups.add(i.group_id)
                    held.append(f"{i.strategy.split(':')[0]}:{i.exchange_id}:{i.side}{i.price:.3f}")
                    continue
                (bids if i.side == "bid" else asks).append(i.price)
        if not drop:
            return intents
        out: list[Intent] = []
        keep = bool(self.cfg.risk.self_cross_keep)
        kept: list[str] = []
        for i in intents:
            if id(i) in drop or (i.kind == "pair" and i.group_id in groups):
                if i.cancel_order_ids and i.kind == "quote":
                    # a quote's ids are the order it replaces (cancelled anyway); a take's are the room A3 made for it
                    # (our own resting closes): with the take held back they stay (10-02 three-hour orders, step 6 fix)
                    ids = list(i.cancel_order_ids)
                    if keep:  # (10-07 A33, risk.self_cross_keep: the order it replaces stays, unless larger than the quote)
                        ms_k = states.get(i.market_id)
                        rq = {o.order_id: abs(float(o.quantity)) for o in (ms_k.open_orders if ms_k is not None else [])}
                        big = [x for x in ids if rq.get(x, 0.0) > float(i.qty or 0) + 0.5]
                        kept += [f"{i.exchange_id}:{x}" for x in ids if x not in big]
                        ids = big
                    if ids:
                        out.append(Intent(strategy=i.strategy, market_id=i.market_id, exchange_id=i.exchange_id,
                                          kind="cancel", cancel_order_ids=ids, priority=PRIORITY_CANCEL,
                                          reason="its replacement would cross our own order: held back (item 3)"
                                                 + (" - larger than its replacement, so not kept (A33)" if keep else "")))
                continue
            out.append(i)
        self._selfx_kept = len(kept)
        if kept:
            self._selfx_kept_total = int(self.__dict__.get("_selfx_kept_total", 0)) + len(kept)
            if time.time() - float(self.__dict__.get("_selfx_kept_logged", 0.0)) >= 600:
                self.store.log("INFO", f"self-cross guard (A33): {len(kept)} orders kept whose replacements were held back "
                                       f"({self._selfx_kept_total} since the start)", kept=kept[:12])
                self._selfx_kept_logged = time.time()
        last = self.__dict__.get("_self_cross_logged", 0.0)
        if time.time() - last >= 600:
            self.store.log("INFO", "self-cross guard: orders held back (would meet our own)", n=len(held), held=held[:12])
            self._self_cross_logged = time.time()
        return out

    def recent_sweeps(self, now: float) -> tuple[set[str], set[str]]:
        """(markets swept (>= catcher.sweep_min_shares) within swept_hours, markets swept BOTH ways within
        two_way_hours); cached 5 minutes. Four-day orders items 1 and 3."""
        cache = self.__dict__.get("_recent_sw")
        if cache is not None and 0 <= now - cache[0] < 300:
            return cache[1]
        from .flow import direction, sweeps

        c = self.cfg.catcher
        h = max(c.two_way_hours, c.swept_hours)
        now0 = now
        now = self.tape_now(now)  # item 9: as of the last good coverage while the feed is out
        try:
            rows = self.store.query("SELECT exchange_id, ts, price, size FROM t_trades WHERE ts > ? AND ts <= ? "
                                    "ORDER BY exchange_id, ts, trade_id", (now - h * 3600.0, now))
        except Exception:
            rows = []
        by: dict[str, list] = defaultdict(list)
        for r in rows:
            by[str(r["exchange_id"])].append((r["ts"], r["price"], float(r["size"])))
        swept, two = set(), set()
        for ex, prints in by.items():
            dirs = set()
            for run in sweeps(prints):
                if sum(p[2] for p in run) < c.sweep_min_shares:
                    continue
                d = direction(run)
                if run[0][0] >= now - c.swept_hours * 3600.0:
                    swept.add(ex)
                if d and run[0][0] >= now - c.two_way_hours * 3600.0:
                    dirs.add(d)
            if len(dirs) == 2:
                two.add(ex)
        self._recent_sw = (now0, (swept, two))  # (cached on the wall clock: the held tape clock never moves)
        return swept, two

    def seller_sweeps(self, now: float) -> dict[str, list[tuple[float, float]]]:
        """Overnight orders A2: the repeated-size seller (catcher.seller_follow.size shares a sweep, within tol):
        per exchange, (start time, deepest price) of each of its SELL sweeps over lookback_h; cached 5 minutes."""
        sf = self.cfg.catcher.seller_follow or {}
        if not sf:
            return {}
        cache = self.__dict__.setdefault("_seller_cache", (0.0, {}))
        if 0 <= now - cache[0] < 300:
            return cache[1]
        from .flow import direction, sweeps

        size = float(sf.get("size", 60_000))
        tol = float(sf.get("tol", 0.01))
        now0 = now
        now = self.tape_now(now)  # item 9: as of the last good coverage while the feed is out
        try:
            rows = self.store.query("SELECT exchange_id, ts, price, size FROM t_trades WHERE ts > ? AND ts <= ? "
                                    "ORDER BY exchange_id, ts, trade_id",
                                    (now - float(sf.get("lookback_h", 24.0)) * 3600.0, now))
        except Exception:  # no tape table
            rows = []
        by: dict[str, list] = defaultdict(list)
        for r in rows:
            by[str(r["exchange_id"])].append((r["ts"], r["price"], float(r["size"])))
        out: dict[str, list[tuple[float, float]]] = {}
        for ex, prints in by.items():
            for run in sweeps(prints):
                if direction(run) >= 0:
                    continue
                sh = sum(p[2] for p in run)
                if abs(sh - size) <= size * tol:
                    out.setdefault(ex, []).append((run[0][0], min(p[1] for p in run)))
        self._seller_cache = (now0, out)
        return out

    def funding_failures(self, now: float, since: float | None = None) -> int:
        """Item 18: orders the platform refused (or cut) for funding in the last hour (intents whose result says so);
        `since`: only those after it (add-on 4 item 3: the rejections after the first step down)."""
        try:
            r = self.store.one("SELECT COUNT(*) n FROM intents WHERE ts > ? AND ts <= ? AND result LIKE '%nsufficient%'",
                               (max(now - 3600.0, since or 0.0), now))
            return int(r["n"] or 0) if r else 0
        except Exception:
            return 10**6  # unknown: count it as failing (1x)

    def close_giveaway(self, now: float) -> float:
        """Overnight orders A1's budget: the giveaway vs FV (negative edge at fill) of ALL closes (rules 'unwind...')
        over the last hour, plus release takes sent in the last 3 minutes the fill record may not show yet."""
        try:
            r = self.store.one("SELECT COALESCE(SUM(-edge), 0) g FROM fill_edges WHERE ts > ? AND ts <= ? AND edge < 0 "
                               "AND rule LIKE 'unwind%' AND rule NOT LIKE 'unwind:cheap%' AND rule NOT LIKE 'unwind:liquidate%' "
                               "AND rule NOT LIKE 'unwind:fixed%'", (now - 3600.0, now))
            g = float(r["g"] or 0.0) if r else 0.0
        except Exception:
            return float("inf")  # no fill record: no release
        pend = [x for x in self.__dict__.get("_release_pending", []) if 0 <= now - x[0] < 180]
        self._release_pending = pend
        return g + sum(x[1] for x in pend)

    def release(self, states: dict[str, MarketState], bankroll: float, cash: float, now: float) -> list[Intent]:
        """Overnight orders A1, controlled release: while free cash is under unwind.release_free_cash_pct of bankroll
        and the A2 wall set is not fully funded, sell held shares (any origin, any age; not the held pair, not the
        tickets) into resting bids at FV - release_max_below_fv_pts or better, smallest giveaway first, never more
        than the walls still lack, and with the giveaway of ALL closes <= release_giveaway_budget per rolling hour."""
        u = self.cfg.unwind
        slow_q: dict[tuple[str, str], float] | None = None
        if u.release_fast:  # amendment item 3: whenever a fast-book bid is unfunded, the slow book's stock only
            need = float(self.__dict__.get("_fast_short", 0.0) or 0.0)
            if need <= 0:
                return []
            try:
                from . import ledger

                slow_q = defaultdict(float)  # the slow book's shares per (exchange, side): old walls, swept, unknown
                for r in ledger.open_lots(self.store):
                    if ledger.family(r["origin"]) in ("wall", "swept", "unknown"):
                        slow_q[(str(r["exchange_id"]), str(r["side"]))] += float(r["q_now"] or 0.0)
            except Exception as e:  # noqa: BLE001 - no ledger: no release (it could sell fast-book stock)
                log.warning("release: no lot ledger: %s", e)
                return []
        else:
            if not u.release_free_cash_pct or cash >= max(0.0, bankroll) * u.release_free_cash_pct / 100.0:
                return []
            swept_short = float(self.__dict__.get("_swept_wall_short", 0.0) or 0.0)
            if swept_short <= 0:
                return []  # four-day item 1: only while a wall in a market swept in the last 2 h is unfunded
            need = max(0.0, bankroll) * u.release_free_cash_pct / 100.0 - cash
            need = min(need, swept_short)
        left = self.release_budget(now) - self.close_giveaway(now)
        if left <= 0:
            return []
        if need <= 0:
            return []
        band = pts(u.release_max_below_fv_pts)
        dead = self.dead_stock(states, now)  # three-hour orders step 3: these may go down to FV - release_dead_band_pts
        dband = pts(max(u.release_dead_band_pts, u.release_max_below_fv_pts))
        hold = u.hold_qty or {}
        holds = {str(m) for m in u.hold_markets}
        tickets = self.__dict__.get("_lottery_cache", (0.0, {}))[1]
        min_q = max(1, int(self.cfg.risk.min_order_qty))
        cands = []
        for ms in states.values():
            f = ms.fv.fv
            if f is None or not ms.fv.has_fv or ms.fv.stale or ms.status != "open" or ms.market_id in holds:
                continue
            pos = held_excess(ms.position, float(hold.get(ms.market_id, 0) or 0))
            lq = tickets.get(ms.exchange_id, (0.0, 0.0))[0]
            if lq > 0:
                pos = held_excess(pos, lq)
            if abs(pos) < min_q:
                continue
            cs = catcher.cheap_side(ms, self.cfg) if self.cfg.catcher.cheap_flow else None
            if cs is not None and ((cs == "bid" and pos > 0) or (cs == "ask" and pos < 0)):
                continue  # item 3: cheap-side stock is never sold under cost + 0.03 (its own close)
            if slow_q is not None:  # amendment item 3: no more than the slow book's shares here
                sq = slow_q.get((ms.exchange_id, "YES" if pos > 0 else "NO"), 0.0)
                if sq < min_q:
                    continue
                pos = min(abs(pos), sq) * (1.0 if pos > 0 else -1.0)
            book = ms.book_ex_own or ms.book
            if book is None:
                continue
            bd = dband if ms.exchange_id in dead else band
            if pos > 0:
                cands += [(f - lv.price, ms, lv, pos) for lv in book.bids if lv.quantity > 0 and lv.price >= f - bd - 1e-9]
            else:
                cands += [(lv.price - f, ms, lv, pos) for lv in book.asks if lv.quantity > 0 and lv.price <= f + bd + 1e-9]
        cands.sort(key=lambda x: x[0])  # smallest giveaway first (a bid above FV before anything)
        take: dict[str, list] = {}
        for g, ms, lv, pos in cands:
            if need <= 1e-9 or (g > 1e-9 and left <= 1e-9):
                break
            t = take.setdefault(ms.market_id, [0, None, 0.0, ms, pos > 0])
            q = min(abs(pos) - t[0], lv.quantity)
            if g > 1e-9:
                q = min(q, left / g)
            per = lv.price if pos > 0 else 1.0 - lv.price  # the cash a share frees
            q = int(min(q, need / max(per, 0.005)) + 1e-6)  # (float noise must not cost a share)
            if q < min_q:
                continue
            t[0] += q
            t[1] = lv.price
            t[2] += max(0.0, g) * q
            left -= max(0.0, g) * q
            need -= q * per
        out: list[Intent] = []
        for mid, (q, px, gv, ms, long_yes) in take.items():
            if q < min_q or px is None or q * (px if long_yes else 1.0 - px) < u.release_min_cash:
                continue  # (a take frees too little to be worth its writes)
            out.append(Intent(strategy="unwind:release", market_id=mid, exchange_id=ms.exchange_id, fv=ms.fv.fv,
                              fv_detail=ms.fv.as_dict(), book=book_summary(ms.book), kind="take",
                              side="ask" if long_yes else "bid", price=round(px, 3), qty=int(q),
                              ttl_s=self.cfg.taker.ioc_ttl_s, priority=PRIORITY_TAKE,
                              reason=f"controlled release (A1): {q} {'YES' if long_yes else 'NO'} down to {px:.3f} "
                                     f"(FV {ms.fv.fv:.3f}), giveaway {gv:,.0f}; free cash {cash:,.0f}"))
            self.__dict__.setdefault("_release_pending", []).append((now, gv))
        return out

    def parked_shares(self, states: dict[str, MarketState]) -> dict[str, tuple[str, float]] | None:
        """10-03 early orders item 1 (doctrine): the parked book now - per exchange (side held 'YES'/'NO', shares): a
        position not on the cheap side, for the shares its open non-fast-book lots hold (lot ledger: anything but
        cheap-side, round-trip and flow-take lots - old walls, swept takes, sniper, unknown origin, fades, the RI band),
        capped at the position. None = no lot ledger (then nothing counts as parked)."""
        from . import ledger

        try:
            lots = ledger.open_lots(self.store)
        except Exception as e:  # noqa: BLE001
            log.warning("parked shares: no lot ledger: %s", e)
            return None
        non_fast: dict[tuple[str, str], float] = defaultdict(float)
        for r in lots:
            if ledger.family(r["origin"]) not in ("cheap", "roundtrip", "flow", "ladder", "touch", "news", "mid", "cov", "sl"):
                non_fast[(str(r["exchange_id"]), str(r["side"]))] += float(r["q_now"] or 0.0)
        out: dict[str, tuple[str, float]] = {}
        for ms in states.values():
            pos = ms.position
            if abs(pos) < 1e-9:
                continue
            cs = catcher.cheap_side(ms, self.cfg)
            if cs is not None and (cs == "bid") == (pos > 0):
                continue  # cheap-side stock is the fast book's (its closes by the bid rule / expected recovery)
            side = "YES" if pos > 0 else "NO"
            q = min(abs(pos), non_fast.get((ms.exchange_id, side), 0.0))
            if q >= max(1.0, self.cfg.risk.min_order_qty):
                out[ms.exchange_id] = (side, q)
        return out

    def _touch_rank(self, states: dict[str, MarketState], now: float) -> tuple[dict[str, float], dict[str, int]]:
        """10-03 afternoon item 1: (edge printed per exchange over the last touch_rank_hours - |price - FV| x shares, FV
        now - and the fixed-size sweeper's orders per exchange over 24 h - the prints of one market at one timestamp
        summing to 30,000 or 60,000 shares, +-1%)."""
        c = self.cfg.catcher
        fv_now = {ms.exchange_id: ms.fv.fv for ms in states.values() if ms.fv.fv is not None}
        edge: dict[str, float] = defaultdict(float)
        groups: dict[tuple[str, float], float] = defaultdict(float)
        t_edge = now - c.touch_rank_hours * 3600.0
        try:
            for r in self.store.query("SELECT exchange_id, ts, price, size FROM t_trades WHERE ts > ?", (now - 86400.0,)):
                ex, ts, px, sz = str(r["exchange_id"]), float(r["ts"]), float(r["price"]), float(r["size"] or 0.0)
                groups[(ex, ts)] += sz
                f = fv_now.get(ex)
                if ts > t_edge and f is not None:
                    edge[ex] += abs(px - f) * sz
        except Exception as e:  # noqa: BLE001 - no tape: no ranking (no touch markets)
            log.warning("touch ranking: %s", e)
        sweep: dict[str, int] = defaultdict(int)
        vol: dict[str, float] = defaultdict(float)  # (10-03 night item 5: shares printed in touch_rank_hours - activity)
        sizes = [float(x) for x in (c.touch_sweeper_sizes or [])]  # (10-05 item 7c: 50,000 and 100,000 now)
        for (ex, ts), sz in groups.items():
            if any(abs(sz - s_) <= 0.01 * s_ for s_ in sizes):
                sweep[ex] += 1
            if ts > t_edge:
                vol[ex] += sz
        self._touch_vol = dict(vol)
        return dict(edge), dict(sweep)

    def touch_list(self, states: dict[str, MarketState], now: float) -> dict[str, str]:
        """10-03 afternoon item 1: the touch layer's markets -> the side of their cheap contract ('bid': YES, in a long
        shot; 'ask': NO, in a near-certain market), classed by the platform's own mid (the others' book): mid <=
        touch_mid_lo / >= touch_mid_hi. The top touch_markets by edge printed lately, plus the fixed-size sweeper's
        touch_sweeper_top most-hit ones among them. The ranking is recomputed every 10 minutes, the class every loop."""
        c = self.cfg.catcher
        univ: dict[str, str] = {}
        for ms in states.values():
            o = ms.others
            if (o is None or o.best_bid is None or o.best_ask is None or ms.status != "open" or not ms.fv.has_fv
                    or ms.fv.stale):
                continue
            mid = (o.best_bid + o.best_ask) / 2.0
            if mid <= c.touch_mid_lo + 1e-9:
                univ[ms.exchange_id] = "bid"
            elif mid >= c.touch_mid_hi - 1e-9:
                univ[ms.exchange_id] = "ask"
        if getattr(c, "tl_exclude_dump", False):  # 10-10 20:0x: the dump list's markets are not the ladder's (every loop)
            dmp = set(self.dump_markets(now))
            univ = {ex: sd for ex, sd in univ.items() if ex not in dmp}
        cache = self.__dict__.get("_touch_rank_cache")
        if cache is None or not (0 <= now - cache[0] < 600):
            cache = (now, self._touch_rank(states, now))
            self._touch_rank_cache = cache
        edge, sweep = cache[1]
        top = [ex for ex in sorted(univ, key=lambda e: -edge.get(e, 0.0)) if edge.get(ex, 0.0) > 0][: c.touch_markets]
        sw = [ex for ex in sorted(univ, key=lambda e: -sweep.get(e, 0)) if sweep.get(ex, 0) > 0][: c.touch_sweeper_top]
        inc = [str(ex) for ex in (c.touch_include or []) if str(ex) in univ]  # (10-04 phase 3: named, while in a band)
        lst = list(dict.fromkeys(top + sw + inc))
        if c.touch_alternate:  # 10-04 evening: NO-side and YES-side markets alternate (the order within each side kept)
            no_s, yes_s = [ex for ex in lst if univ[ex] == "ask"], [ex for ex in lst if univ[ex] != "ask"]
            lst = [ex for pair in zip_longest(no_s, yes_s) for ex in pair if ex is not None]
        elif c.touch_no_first:  # 10-04 morning item 2: the NO-side markets first (the order within each side kept)
            lst.sort(key=lambda ex: univ[ex] != "ask")
        return {ex: univ[ex] for ex in lst}

    def touch_stock(self, now: float) -> dict[tuple[str, str], dict]:
        """10-03 afternoon item 1: this layer's open lots (lot ledger, origin touch:*) per (exchange, 'YES'/'NO'): total,
        young (under touch_exit_hours: its offers sell them), aged36 (from touch_exit_hours to the cheap side's
        cheap_lot_hours: they join the expected-recovery exit early), cost, the oldest opening."""
        from . import ledger

        c = self.cfg.catcher
        out: dict[tuple[str, str], dict] = {}
        try:
            for r in ledger.open_lots(self.store):
                if ledger.family(r["origin"]) != "touch":
                    continue
                k = (str(r["exchange_id"]), str(r["side"]))
                d = out.setdefault(k, {"total": 0.0, "young": 0.0, "aged36": 0.0, "cost": 0.0, "oldest": None,
                                       "young_cost": 0.0})
                q, op = float(r["q_now"] or 0.0), float(r["opened_at"] or 0.0)
                age = now - op
                d["total"] += q
                d["cost"] += q * float(r["entry"] or 0.0)
                if age < c.touch_exit_hours * 3600.0:
                    d["young"] += q
                    d["young_cost"] += q * float(r["entry"] or 0.0)  # (evening item 1: the offers' cost floor)
                elif age < (c.cheap_lot_hours or c.fast_lot_hours or 0.0) * 3600.0:
                    d["aged36"] += q
                d["oldest"] = op if d["oldest"] is None else min(d["oldest"], op)
        except Exception as e:  # noqa: BLE001 - no ledger: no touch stock known (no offers; the bids stay capped)
            log.warning("touch stock: %s", e)
            return {}
        return out

    def touch_layer(self, states: dict[str, MarketState], bankroll: float, now: float) -> list[Intent]:
        """10-03 afternoon item 1: the touch layer on the cheap side (catcher.touch_*): in each of its markets
        (Engine.touch_list), the cheap contract bid one tick inside the best bid and its stock offered one tick inside the
        best ask (NO: a YES offer one tick inside the best ask buys it; a YES bid one tick inside the best bid sells it),
        both while they stay touch_min_gap+ apart, else only the side that reduces our stock. The entry: touch_size shares
        or touch_cash_pct of bankroll in cash if smaller, this layer's stock <= touch_market_max shares a market, inside the
        above-FV cap, funded from the resting budget the catchers left (each order fundable on its own). The offer: this
        layer's young stock (touch_size at most) - never more than we hold. Re-quoted every loop (exact price and size);
        touch orders in markets that left the list are cancelled."""
        c = self.cfg.catcher
        if not c.touch_on or self.cfg.is_election_night:
            return []
        if c.touch_ladder:  # 10-03 evening item 1: the standing ladder replaces these quotes
            return self.touch_ladder(states, bankroll, now)
        lst = self.touch_list(states, now)
        stock = self.__dict__.get("_touch_stock_loop")
        if stock is None:
            stock = self.touch_stock(now)
        cc = self.__dict__.get("_cheap_cap") or {}
        above_stop = bool(((cc.get("split") or {}).get("above") or {}).get("stop")) or bool(cc.get("old_half_cap_stop"))
        left = float(self.__dict__.get("_resting_left", 0.0) or 0.0)
        one = float(self.__dict__.get("_one_order", 0.0) or 0.0)
        bank = max(0.0, bankroll)
        min_q = max(1, int(self.cfg.risk.min_order_qty))
        out: list[Intent] = []
        self._touch_state = {"markets": len(lst), "long_shots": sum(1 for v in lst.values() if v == "bid"),
                             "near_certain": sum(1 for v in lst.values() if v == "ask"), "above_stop": above_stop}
        for ms in states.values():
            ex = ms.exchange_id
            mine = {"bid": [], "ask": []}
            for od in ms.open_orders:
                m = ms.quote_meta.get(od.order_id)
                if od.open and m is not None and m.strategy.startswith("touch:"):
                    mine["bid" if od.is_yes_bid else "ask"].append(od)
            want: dict[str, tuple[float, int, str]] = {}
            cs = lst.get(ex)
            o = ms.others
            if cs is not None and o is not None and o.best_bid is not None and o.best_ask is not None:
                bb, ba = o.best_bid, o.best_ask
                bid_px, ask_px = round(bb + TICK, 3), round(ba - TICK, 3)
                two = ask_px - bid_px >= c.touch_min_gap - 1e-9
                yes = cs == "bid"
                st = stock.get((ex, "YES" if yes else "NO")) or {}
                held, young = float(st.get("total", 0.0)), float(st.get("young", 0.0))
                e_side, e_px = ("bid", bid_px) if yes else ("ask", ask_px)
                x_side, x_px = ("ask", ask_px) if yes else ("bid", bid_px)
                cps = e_px if yes else 1.0 - e_px  # the cash a share of the cheap contract costs at the entry
                inside_e = (e_px < ba - 1e-9) if yes else (e_px > bb + 1e-9)
                if two and not above_stop and held < c.touch_market_max - 1e-9 and inside_e \
                        and 0.005 - 1e-9 <= e_px <= 0.995 + 1e-9:
                    q = int(min(c.touch_size, bank * c.touch_cash_pct / 100.0 / max(cps, 0.005),
                                c.touch_market_max - held, left / max(cps, 0.005), one / max(cps, 0.005)) + 1e-6)
                    if q >= min_q and q * cps >= 25.0:
                        want[e_side] = (e_px, q, f"touch layer (afternoon item 1): {'YES' if yes else 'NO'} bought one tick "
                                                 f"inside the best {'bid' if yes else 'ask'} {(bb if yes else ba):.3f}; "
                                                 f"its stock here {held:,.0f} of {c.touch_market_max:,}")
                        left -= q * cps
                # (deploy 112 fix: never more than we hold now - the ledger follows the positions minutes behind, so a
                # sold lot can still look young; an offer past the position would open the expensive side)
                held_now = max(0.0, ms.position if yes else -ms.position)
                qx = int(min(c.touch_size, young, held_now) + 1e-6)
                inside_x = (x_px > bb + 1e-9) if x_side == "ask" else (x_px < ba - 1e-9)
                if qx >= min_q and inside_x and 0.005 - 1e-9 <= x_px <= 0.995 + 1e-9:
                    want[x_side] = (x_px, qx, f"touch layer (afternoon item 1): its {'YES' if yes else 'NO'} stock "
                                              f"({young:,.0f} under {c.touch_exit_hours:g} h) offered one tick inside the "
                                              f"best {'ask' if x_side == 'ask' else 'bid'} {(ba if x_side == 'ask' else bb):.3f}")
            for side in ("bid", "ask"):
                cur, w = mine[side], want.get(side)
                keep = None
                if w is not None:
                    keep = next((od for od in cur if od.yes_price is not None and abs(od.yes_price - w[0]) < 1e-9
                                 and abs(od.quantity - w[1]) < 1), None)
                gone = [od.order_id for od in cur if od is not keep]
                if w is not None and keep is None:
                    out.append(Intent(strategy=f"touch:{'b' if side == 'bid' else 'a'}", market_id=ms.market_id,
                                      exchange_id=ex, fv=ms.fv.fv, fv_detail=ms.fv.as_dict(), book=book_summary(ms.book),
                                      kind="quote", side=side, price=w[0], qty=w[1], ttl_s=c.ttl_s,
                                      priority=PRIORITY_QUOTE, cancel_order_ids=gone, reason=w[2]))
                elif gone:
                    out.append(Intent(strategy=f"touch:{'b' if side == 'bid' else 'a'}", market_id=ms.market_id,
                                      exchange_id=ex, fv=ms.fv.fv, kind="cancel", cancel_order_ids=gone,
                                      priority=PRIORITY_CANCEL, reason="touch layer: no quote on this side now"))
        return out

    def touch_class(self, ms: MarketState) -> str | None:
        """The touch layer's class of a market by the platform's own mid (the others' book): 'bid' (a long shot: YES is
        the cheap contract), 'ask' (near-certain: NO), None (in between, or a one-sided book)."""
        c = self.cfg.catcher
        o = ms.others
        if o is None or o.best_bid is None or o.best_ask is None:
            return None
        mid = (o.best_bid + o.best_ask) / 2.0
        return "bid" if mid <= c.touch_mid_lo + 1e-9 else "ask" if mid >= c.touch_mid_hi - 1e-9 else None

    def _touch_kv(self) -> dict:
        st = self.__dict__.get("_touch_off_st")
        if st is None:
            try:
                row = self.store.one("SELECT value FROM kv WHERE key='touch_off'")
                st = json.loads(row["value"]) if row and row["value"] else {}
            except Exception:  # noqa: BLE001 - unreadable: on (the checks below retry)
                st = {}
            self._touch_off_st = st
        return st

    def _touch_kv_save(self, st: dict, now: float) -> None:
        self._touch_off_st = st
        try:
            self.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('touch_off', ?, ?)",
                               (json.dumps(st), now))
        except Exception as e:  # noqa: BLE001 - kept in memory
            log.warning("touch ladder state: %s", e)

    def touch_off(self, now: float) -> bool:
        """The touch ladder off (10-03 night item 1, the tripwire: kv 'touch_off' off - sticky; deleting the key restores
        it): its orders cancelled, its stock takes the cheap side's exits."""
        return bool(self._touch_kv().get("off"))

    def touch_trip(self, why: str, now: float) -> None:
        """10-03 night item 1: the ladder tripwire fired - the ladder off (sticky), alerted ('touch ladder tripwire')."""
        st = dict(self._touch_kv())
        if st.get("off"):
            return
        st.update(off=True, at=now, why=why)
        self.store.log("WARN", f"touch ladder tripwire: {why} - the ladder is off, its orders cancelled, its stock takes the "
                               "cheap side's exits (night item 1)")
        self._touch_kv_save(st, now)

    def touch_score_check(self, states: dict[str, MarketState], now: float, bank: float = 0.0) -> dict:
        """The ladder's whole-ladder switch. 10-03 late decision item 2 (catcher.touch_score_floor_pct): the backstop - its
        own-size score (Engine.ladder_book: realized + its open stock walked alone down the others' book - its cost) under
        -touch_score_floor_pct of bankroll -> every new ladder bid paused, its resting bids cancelled (kv 'touch_off'
        bids_off, sticky), alerted ('touch ladder bids off'). Checked every 5 minutes. (The night item 5 switch - any
        negative score touch_score_hours after its start, valued for the whole position - stays in the code, 0 = off.)"""
        c = self.cfg.catcher
        st = self._touch_kv()
        if st.get("bids_off") and c.touch_bids_on_at:
            # 10-05 11:1x orders item 1b: a flag set before the order's time is cleared once - the bids on, the score kept
            from datetime import datetime as _dtm
            from zoneinfo import ZoneInfo as _ZI

            from .timeutil import parse_iso as _piso

            on_at = _piso(c.touch_bids_on_at)
            if on_at is not None and float(st.get("at") or 0.0) < on_at.timestamp():
                was, why_was = float(st.get("at") or 0.0), st.get("why")
                st = dict(st)
                st.update(bids_off=False, cleared=now, cleared_at=was, cleared_why=why_was)
                kept = f"its score is kept ({st.get('score')})"
                if c.touch_score_from_clear:  # 10-05 17:2x item 2, option (b): the score starts at the clearing
                    b0 = self.ladder_book(states, now)
                    st.update(score_base=round(b0["score"], 2), score_base_pos=round(b0["score_pos"], 2), score_base_at=now,
                              score_base_own=round(b0["score_own"], 2))  # (B4: the own score's value at the clearing too)
                    kept = (f"its score starts here (17:2x orders item 2b): the backstop tests the score less "
                            f"{b0['score']:+,.0f}, its value at the clearing")
                self.store.log("WARN", f"touch ladder bids on again by order (10-05 item 1b): the backstop's flag of "
                                       f"{_dtm.fromtimestamp(was, _ZI('America/Chicago')).strftime('%H:%M')} CT cleared ({why_was}); {kept}; "
                                       f"a new trip is sticky as before")
                self._touch_kv_save(st, now)
        if st.get("off") or st.get("bids_off") or not c.touch_since or not (c.touch_score_floor_pct or c.touch_score_hours):
            return st
        if now - float(self.__dict__.get("_touch_score_at", 0.0)) < 300.0:
            return st
        self._touch_score_at = now
        from .timeutil import parse_iso

        t0 = parse_iso(c.touch_since)
        if t0 is None:
            return st
        hrs = (now - t0.timestamp()) / 3600.0
        b = self.ladder_book(states, now)
        st = dict(st)
        st.update(checked=now, score=round(b["score"], 2), score_pos=round(b["score_pos"], 2), hours=round(hrs, 2),
                  score_own=round(b["score_own"], 2))
        based = bool(c.touch_score_from_clear and "score_base" in st)  # 10-05 17:2x item 2b: from the clearing
        sc = b["score"] - (float(st["score_base"]) if based else 0.0)
        sc_pos = b["score_pos"] - (float(st.get("score_base_pos") or 0.0) if based else 0.0)
        own_txt = ""
        if c.touch_score_own_only:
            # 10-05 evening B4: the line reads its own exits and its open stock only - the stock other rules closed is out.
            # From the clearing, its base is the own score's value then; a clearing older than this switch kept none, so the
            # base is taken at the first check after it (logged)
            if based and st.get("score_base_own") is None:
                st.update(score_base_own=round(b["score_own"], 2), score_base_own_at=now)
                self.store.log("INFO", f"touch ladder: the backstop reads its own exits and open stock (B4) from now - its own "
                                       f"score {b['score_own']:+,.0f} is the base (the clearing kept no own-score base)")
            sc = b["score_own"] - (float(st["score_base_own"]) if based else 0.0)
            own_txt = " (its own exits and open stock)"
        if based:
            st.update(score_since=round(sc, 2))
        since_txt = own_txt + (" since the clearing" if based else "")
        line = -bank * c.touch_score_floor_pct / 100.0
        why = None
        if c.touch_score_floor_pct and bank > 0 and sc < line:
            why = f"own-size score{since_txt} {sc:+,.0f} under -{c.touch_score_floor_pct:g}% of bankroll ({line:+,.0f})"
        elif c.touch_score_hours and hrs >= c.touch_score_hours and sc_pos < 0:
            why = f"score{since_txt} {sc_pos:+,.0f} after {hrs:.1f} h"
        if why:
            st.update(bids_off=True, at=now, why=why)
            rl_ = b["realized"] + (0.0 if c.touch_score_own_only else b["dropped"])  # (B4: its own exits only)
            self.store.log("WARN", f"touch ladder bids off: {why} (realized {rl_:+,.0f}, open stock "
                                   f"{b['open_cost']:,.0f} at cost worth {b['open_val']:,.0f} on its own size) - no new entries, "
                                   "its resting ones cancelled (late decision item 2)")
        self._touch_kv_save(st, now)
        return st

    def touch_test(self, states: dict[str, MarketState], now: float, book: dict, bank: float) -> set[str]:
        """10-03 late decision item 2, the per-market test (catcher.touch_test_hours): in each market the ladder works, its
        bids stay on while, over the trailing touch_test_hours, its sells are at least touch_test_ratio of its buys in
        shares (its own fills), or it holds less than one level's size there (touch_size shares or touch_level_pct of
        bankroll in cash at its cost, if smaller). A market that fails takes no new ladder bids for touch_test_pause_h (its
        resting ones are trimmed, its offers stay), then is tested again. State in kv 'touch_mkt'. -> the markets paused."""
        c = self.cfg.catcher
        if not c.touch_test_hours:
            return set()
        st = self.__dict__.get("_touch_mkt_st")
        if st is None:
            try:
                row = self.store.one("SELECT value FROM kv WHERE key='touch_mkt'")
                st = json.loads(row["value"]) if row and row["value"] else {}
            except Exception:  # noqa: BLE001
                st = {}
            self._touch_mkt_st = st
        mk = book.get("mkt") or {}
        lvl_cash = max(0.0, bank) * c.touch_level_pct / 100.0
        changed = False
        paused: set[str] = set()
        for ex in sorted(set(mk) | set(st)):
            s = st.get(ex) or {}
            if float(s.get("until") or 0.0) > now:
                paused.add(ex)
                continue
            m = mk.get(ex) or {}
            b2, s2 = float(m.get("buys_w") or 0.0), float(m.get("sells_w") or 0.0)
            held = float(m.get("stock") or 0.0)
            cps = (float(m.get("cost") or 0.0) / held) if held > 1e-9 else 0.0
            level = min(float(c.touch_size), lvl_cash / max(cps, 0.005)) if cps > 0 else float(c.touch_size)
            ok = s2 >= c.touch_test_ratio * b2 - 1e-9 or held < level - 1e-9
            if c.touch_test_held:  # 10-09 A67: on the stock held, at every refresh, no pause
                ok = held < max(1.0, float(c.touch_test_held_min or 0.0)) or s2 >= c.touch_test_ratio * held - 1e-9
                was = ex in st
                if ok:
                    if was:
                        st.pop(ex)
                        changed = True
                        self.store.log("INFO", f"touch ladder: {ex} bids again - sold {s2:,.0f} over {c.touch_test_hours:g} h, "
                                               f"holds {held:,.0f} (A67)", exchange=ex)
                    continue
                paused.add(ex)
                if not was:
                    st[ex] = {"at": now, "until": 0.0, "mode": "held", "buys": round(b2), "sells": round(s2), "held": round(held)}
                    changed = True
                    self.store.log("INFO", f"touch ladder: {ex} stops bidding - sold {s2:,.0f} over {c.touch_test_hours:g} h "
                                           f"against {held:,.0f} held (< {c.touch_test_ratio:.0%}); its offers stay, it bids again "
                                           f"once it passes (A67)", exchange=ex)
                continue
            if not ok:
                st[ex] = {"at": now, "until": now + c.touch_test_pause_h * 3600.0, "buys": round(b2), "sells": round(s2),
                          "held": round(held), "level": round(level)}
                paused.add(ex)
                changed = True
                self.store.log("INFO", f"touch ladder: {ex} takes no new bids for {c.touch_test_pause_h:g} h - sold {s2:,.0f} vs "
                                       f"bought {b2:,.0f} over {c.touch_test_hours:g} h (< {c.touch_test_ratio:.0%}), holds "
                                       f"{held:,.0f} (a level {level:,.0f}); its offers stay (late decision item 2)", exchange=ex)
            elif ex in st:
                st.pop(ex)
                changed = True
        if changed:
            try:
                self.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('touch_mkt', ?, ?)",
                                   (json.dumps(st), now))
            except Exception as e:  # noqa: BLE001 - kept in memory
                log.warning("touch test state: %s", e)
        return paused

    def _close_px(self, ex: str, side: str, since: float) -> float | None:
        """The average price (contract terms) of a market's closes other than the ladder's own since a time (fill_edges:
        YES sold for YES held, YES bought for NO held) - what ladder stock taken by other closes was sold at."""
        try:
            r = self.store.one("SELECT SUM(price * qty) v, SUM(qty) q FROM fill_edges WHERE exchange_id=? AND side=? AND ts >= "
                               "? AND rule NOT LIKE 'touch:%'", (ex, "sell" if side == "YES" else "buy", since))
        except Exception:  # noqa: BLE001
            return None
        if not r or not r["q"]:
            return None
        px = float(r["v"]) / float(r["q"])
        return px if side == "YES" else 1.0 - px

    def _close_px_once(self):
        """10-07 (B's loop question; catcher.touch_close_px_once): Engine._close_px for every lot of one loop from a single
        read of fill_edges - the closes other than the ladder's (rule not 'touch:...', as the query's NOT LIKE reads it),
        by market and side in time order, with the sums from each time on - instead of a full scan of the table for each
        lot. -> a function (ex, side, since) -> the average price in contract terms, or None, as _close_px gives."""
        import bisect

        by: dict[tuple[str, str], list] = defaultdict(list)
        try:
            rows = self.store.query("SELECT exchange_id, side, ts, price, qty, rule FROM fill_edges")
        except Exception:  # noqa: BLE001 - no reading: no price, as _close_px gives then
            rows = None
        for r in rows or []:
            rule = r["rule"]
            if rule is None or r["ts"] is None or str(rule)[:6].lower() == "touch:":
                continue  # (NULL NOT LIKE ... is NULL - left out; LIKE is case-blind for ASCII)
            by[(str(r["exchange_id"]), str(r["side"]))].append((float(r["ts"]), r["price"], r["qty"]))
        idx: dict[tuple[str, str], tuple] = {}

        def px_of(ex: str, side: str, since: float) -> float | None:
            if rows is None:
                return None
            k = (str(ex), "sell" if side == "YES" else "buy")
            if k not in idx:
                xs = sorted(by.get(k, []), key=lambda t: t[0])
                n = len(xs)
                v_s, q_s, nv_s, nq_s = [0.0] * (n + 1), [0.0] * (n + 1), [0] * (n + 1), [0] * (n + 1)
                for i in range(n - 1, -1, -1):  # (the sums from each time on; SUM leaves out what is NULL)
                    _t, p_, q_ = xs[i]
                    v_ok, q_ok = p_ is not None and q_ is not None, q_ is not None
                    v_s[i] = v_s[i + 1] + (float(p_) * float(q_) if v_ok else 0.0)
                    nv_s[i] = nv_s[i + 1] + v_ok
                    q_s[i] = q_s[i + 1] + (float(q_) if q_ok else 0.0)
                    nq_s[i] = nq_s[i + 1] + q_ok
                idx[k] = ([t[0] for t in xs], v_s, q_s, nv_s, nq_s)
            ts_, v_s, q_s, nv_s, nq_s = idx[k]
            i = bisect.bisect_left(ts_, float(since))  # (ts >= since)
            if not nq_s[i] or not q_s[i] or not nv_s[i]:
                return None  # (no closes since then, or none with a size: no price)
            px = v_s[i] / q_s[i]
            return px if side == "YES" else 1.0 - px

        return px_of

    @staticmethod
    def bid_size_per_share(ms: MarketState | None) -> float:
        """What a share of the position fetches when the whole position is walked down the others' resting book (YES held:
        the bids; NO held: the asks, a share at 1 - the YES ask); past the depth 0."""
        if ms is None or not ms.position or ms.others is None:
            return 0.0
        q = abs(float(ms.position))
        left, got = q, 0.0
        for lv in (ms.others.bids if ms.position > 0 else ms.others.asks):
            take = min(left, float(lv.quantity))
            got += take * (float(lv.price) if ms.position > 0 else 1.0 - float(lv.price))
            left -= take
            if left <= 1e-9:
                break
        return got / q

    def own_size_value(self, ms: MarketState | None, side: str, q: float) -> float:
        """10-03 late decision item 1: what q shares of one side fetch walked alone down the others' resting book (YES: the
        bids; NO: the asks, a share at 1 - the YES ask); past the depth 0. The book: the latest stored depth of the market
        less our own resting orders (scoreboard.others_books - the headline's source; this loop's view can be the top of
        the book only), else this loop's."""
        if ms is None or q <= 1e-9:
            return 0.0
        lv_list = None
        try:
            from . import scoreboard

            cache = self.__dict__.setdefault("_val_books_c", {})
            if ms.exchange_id not in cache:
                cache.update(scoreboard.others_books(self.store.conn, {ms.exchange_id}))
            bk = cache.get(ms.exchange_id)
            if bk is not None:
                lv_list = [(float(p), float(n)) for p, n in (bk[0] if side == "YES" else bk[1])]
        except Exception:  # noqa: BLE001 - no stored depth: this loop's book
            lv_list = None
        if lv_list is None:
            if ms.others is None:
                return 0.0
            lv_list = [(float(x.price), float(x.quantity)) for x in (ms.others.bids if side == "YES" else ms.others.asks)]
        left, got = q, 0.0
        for p, n in lv_list:
            take = min(left, n)
            got += take * (p if side == "YES" else 1.0 - p)
            left -= take
            if left <= 1e-9:
                break
        return got

    def ladder_book(self, states: dict[str, MarketState], now: float) -> dict:
        """10-03 night items 1 and 5: the touch ladder's own book - its entry fills (touch:e*) matched first-in first-out by
        its exit fills (touch:x*) since catcher.touch_since (fill_edges: the fills feed, our rebuilt fills while it is
        frozen), per market and contract (the cheap one: YES in a long shot, NO in a near-certain market); what remains is
        capped at the shares of that contract held now, the oldest leaving first (closed by other closes - the cheap
        side's expected recovery - valued at those closes' average price, else on its own size now). -> {"stock": {(ex,
        'YES'/'NO'): {total, young, young_cost, aged36, cost, oldest}} as touch_stock gives, "realized" (its exits over
        their entries), "dropped" (what other closes took, over cost), "open_cost", "open_val" (10-03 late item 1: its open
        stock walked alone down the others' book - its own size), "open_val_pos" (per share at the whole position's walk),
        "score" = realized + dropped + open_val - open_cost (own size), "score_pos" (the whole-position reading), "trips",
        "active" (ladder shares filled a market in the last 3 h), "entries"/"exits" (shares), "mkt": per market its buys and
        sells over the trailing touch_test_hours (buys_w, sells_w) and since its start, stock, cost, oldest, its value on its
        own size, realized and score}. Once a loop."""
        c = self.cfg.catcher
        cache = self.__dict__.get("_ladder_book_c")
        if cache is not None and cache[0] == now:
            return cache[1]
        from .timeutil import parse_iso

        t0 = parse_iso(c.touch_since) if c.touch_since else None
        win = (c.touch_test_hours or 2.0) * 3600.0
        self._val_books_c = {}  # (the stored books for the own-size walks, read once a loop)
        lots: dict[tuple[str, str], list[list[float]]] = defaultdict(list)  # [ts, shares, contract price]
        realized, trips, n_in, n_out = 0.0, 0, 0.0, 0.0
        active: dict[str, float] = defaultdict(float)
        mk: dict[str, dict] = defaultdict(lambda: {"buys_w": 0.0, "sells_w": 0.0, "buys": 0.0, "sells": 0.0, "realized": 0.0})
        try:
            rows = self.store.query("SELECT ts, exchange_id, price, qty, rule FROM fill_edges WHERE ts >= ? AND (rule LIKE "
                                    "'touch:e%' OR rule LIKE 'touch:x%') ORDER BY ts", (t0.timestamp() if t0 else now,))
        except Exception as e:  # noqa: BLE001 - no reading: an empty book (the caps then see no ladder stock)
            log.warning("ladder book: %s", e)
            rows = []
        for r in rows:
            tag = (str(r["rule"]).split(":") + ["", ""])[1][:2]
            if len(tag) < 2 or tag[0] not in ("e", "x"):
                continue
            yes_c = (tag[1] == "b") if tag[0] == "e" else (tag[1] == "a")  # entry YES bid / exit YES ask: YES stock
            ts, ex, q = float(r["ts"]), str(r["exchange_id"]), float(r["qty"] or 0.0)
            cpx = float(r["price"]) if yes_c else 1.0 - float(r["price"])
            k = (ex, "YES" if yes_c else "NO")
            if ts > now - 3 * 3600.0:
                active[ex] += q
            m = mk[ex]
            if tag[0] == "e":
                lots[k].append([ts, q, cpx])
                n_in += q
                m["buys"] += q
                if ts > now - win:
                    m["buys_w"] += q
                continue
            n_out += q
            m["sells"] += q
            if ts > now - win:
                m["sells_w"] += q
            left = q
            for lot in lots[k]:
                if left <= 1e-9:
                    break
                take = min(lot[1], left)
                if take <= 0:
                    continue
                realized += take * (cpx - lot[2])
                m["realized"] += take * (cpx - lot[2])
                lot[1] -= take
                left -= take
                if lot[1] <= 1e-9:
                    trips += 1
            lots[k] = [x for x in lots[k] if x[1] > 1e-9]
        by_ex = {ms.exchange_id: ms for ms in states.values()}
        young_s = c.touch_exit_hours * 3600.0
        old_s = (c.cheap_lot_hours or c.fast_lot_hours or 0.0) * 3600.0
        stock: dict[tuple[str, str], dict] = {}
        dropped = open_val = open_val_pos = open_cost = 0.0
        # (10-07, catcher.touch_close_px_once: the other closes' prices from one read of fill_edges this loop)
        close_px = self._close_px_once() if c.touch_close_px_once else self._close_px
        for k, ls in lots.items():
            ex, sd = k
            ms = by_ex.get(ex)
            pos = float(ms.position) if ms is not None else 0.0
            held = max(0.0, pos if sd == "YES" else -pos)
            over = max(0.0, sum(x[1] for x in ls) - held)
            vps = self.bid_size_per_share(ms) if (ms is not None and ((pos > 0) == (sd == "YES"))) else 0.0
            tot_now = sum(x[1] for x in ls) - over
            own_ps = (self.own_size_value(ms, sd, tot_now) / tot_now) if tot_now > 1e-9 else 0.0
            for x in ls:  # the oldest first
                if over <= 1e-9:
                    break
                take = min(x[1], over)
                px = close_px(ex, sd, x[0])
                dv = take * ((px if px is not None else own_ps) - x[2])
                dropped += dv
                mk[ex]["realized"] += dv
                mk[ex]["dropped"] = float(mk[ex].get("dropped") or 0.0) + dv  # (10-05 evening B4: what other rules closed)
                x[1] -= take
                over -= take
            d = {"total": 0.0, "young": 0.0, "young_cost": 0.0, "aged36": 0.0, "cost": 0.0, "oldest": None, "fresh": 0.0,
                 "old": 0.0, "old_cost": 0.0}
            for ts, q, cpx in ls:
                if q <= 1e-9:
                    continue
                d["total"] += q
                d["cost"] += q * cpx
                if c.touch_old_h and now - ts >= c.touch_old_h * 3600.0:  # (10-05 17:2x item 2: on the no-exit list)
                    d["old"] += q
                    d["old_cost"] += q * cpx
                if now - ts < young_s:
                    d["young"] += q
                    d["young_cost"] += q * cpx
                if c.touch_fast_window_s and now - ts < c.touch_fast_window_s:
                    d["fresh"] += q  # (10-04 phase 2: lots the sniper's fast path offers)
                elif now - ts < old_s:
                    d["aged36"] += q
                d["oldest"] = ts if d["oldest"] is None else min(d["oldest"], ts)
            if d["total"] > 1e-9:
                stock[k] = d
                v_own = d["total"] * own_ps
                open_val += v_own
                open_val_pos += d["total"] * vps
                open_cost += d["cost"]
                mk[ex].update(side=sd, stock=d["total"], cost=d["cost"], oldest=d["oldest"], val_own=v_own,
                              val_pos=d["total"] * vps)
        for ex, m in mk.items():
            m["score"] = m["realized"] + float(m.get("val_own") or 0.0) - float(m.get("cost") or 0.0)
            # 10-05 evening B4: its own exits and its open stock only - not the stock other rules closed
            m["score_own"] = m["score"] - float(m.get("dropped") or 0.0)
        out = {"stock": stock, "realized": realized, "dropped": dropped, "open_cost": open_cost, "open_val": open_val,
               "open_val_pos": open_val_pos, "score": realized + dropped + open_val - open_cost,
               "score_own": realized + open_val - open_cost,
               "score_pos": realized + dropped + open_val_pos - open_cost, "trips": trips, "active": dict(active),
               "entries": n_in, "exits": n_out, "mkt": {k: dict(v) for k, v in mk.items()}}
        self._ladder_book_c = (now, out)
        return out

    def touch_ladder(self, states: dict[str, MarketState], bankroll: float, now: float) -> list[Intent]:
        """10-03 evening item 1: the touch layer as a standing ladder, on the cheap contract of each market of the touch
        list (Engine.touch_list). Entries (YES bids in a long shot; YES offers - NO bids - in a near-certain market) at the
        others' best price and touch_ladder_levels ticks behind it; exits (offers of this layer's young stock: YES asks in
        a long shot; YES bids - NO offers - in a near-certain one) at the others' best opposite price and the ticks behind
        it, never under their cost + one tick a share; plus one tick inside the best price where the spread is
        touch_inside_ticks+ ticks (else the queue is joined). New levels only where none of ours rests; none moved: a level
        goes only after touch_far_ticks+ ticks from the best price on its side for touch_far_s (kv 'touch_far'), on the
        Kalshi-move pause (Engine.plan), when the offers outgrow the stock (the farthest first), when the market closes
        or the layer is off. Sizes: touch_size shares or touch_level_pct of bankroll in cash a level; this layer's stock at
        cost plus its resting entries <= touch_market_pct of bankroll a market; no new entry while the above-FV cap is
        full; entries funded from the resting budget the catchers left (each fundable alone); touch_new_per_loop
        placements a loop. Tags: touch:e<b|a><price> (entries), touch:x<b|a><price> (exits); the afternoon quotes
        (touch:b / touch:a) are cancelled. Each placement records its level, the shares resting ahead of it and the best
        price (sizing.ladder) for the evening item 7b report.
        10-03 night items 1 and 5: its stock is its own book (Engine.ladder_book); its stock + resting entries <=
        touch_total_pct of bankroll in all - the entries of the least active markets (ladder fills in 3 h, then shares
        printed) trimmed first, touch_trim_per_loop cancels a loop, new ones in the most active first; the loop governor
        keeps entries in fewer markets while the engine loop runs over 85% of touch_loop_max_s; the score switch
        (Engine.touch_score_check) stops new entries and trims the resting ones; the tripwire (any ladder order that would
        open the expensive side, its stock over touch_trip_market_pct of bankroll in a market or touch_trip_total_pct in
        all) turns the ladder off (Engine.touch_trip). Exits always first."""
        c = self.cfg.catcher
        lst = self.touch_list(states, now)
        rank = {ex: k for k, ex in enumerate(lst)}
        book = self.ladder_book(states, now)
        stock = book["stock"]
        # (item 5: the tripwires' and switch's base; 10-05 item 1a: the bid base when risk.safety_base_bid)
        kb = max(0.0, self.safety_bank(float(self.__dict__.get("_kalshi_bank") or bankroll)))
        ctl = self.touch_score_check(states, now, kb)
        off, bids_off = bool(ctl.get("off")), bool(ctl.get("bids_off"))
        tpaused = self.touch_test(states, now, book, max(0.0, bankroll))  # 10-03 late decision item 2
        dmp_now = set(self.dump_markets(now)) if getattr(c, "tl_exclude_dump", False) else set()  # (10-10 20:0x)
        dump_off: list[str] = []  # (the dump-list markets with ladder orders this loop, for the heartbeat)
        # 10-04 phase 2: the sniper offers the ladder's fresh fills (its fast exits: kv 'touch_fast', order id -> placed at)
        fast_on = bool(c.touch_fast_window_s) and bool(self.cfg.sniper.ladder_fast_exits)
        fast_ids: set[str] = set()
        if fast_on:
            try:
                row = self.store.one("SELECT value FROM kv WHERE key='touch_fast'")
                fast_ids = {str(k) for k, v in (json.loads(row["value"]) if row and row["value"] else {}).items()
                            if now - float(v) < c.touch_fast_window_s}
            except Exception:  # noqa: BLE001 - none known: every exit counts as the engine's own
                fast_ids = set()
        cc = self.__dict__.get("_cheap_cap") or {}
        above_stop = bool(((cc.get("split") or {}).get("above") or {}).get("stop")) or bool(cc.get("old_half_cap_stop"))
        left = float(self.__dict__.get("_resting_left", 0.0) or 0.0)
        one = float(self.__dict__.get("_one_order", 0.0) or 0.0)
        bank = max(0.0, bankroll)
        lvl_cash = bank * c.touch_level_pct / 100.0
        # (item 5: a market's cap never past one point under its tripwire, which stays on Kalshi's figure)
        mkt_cap = min(bank * c.touch_market_pct / 100.0,
                      kb * (c.touch_trip_market_pct - 1.0) / 100.0 if c.touch_trip_market_pct else float("inf"))
        min_q = max(1, int(self.cfg.risk.min_order_qty))
        cls_mem = self.__dict__.setdefault("_touch_cls", {})
        far = self._touch_far(now)
        far_changed = False
        new_left = max(0, int(c.touch_new_per_loop))
        self._ladder_cuts = {}  # (10-06 14:2x A20: each entry sized this loop - what cut it, with the amounts)
        self._ladder_cuts_at = now  # (10-07 A43: the record's time)
        cand_x: list[Intent] = []
        cand_e: list[Intent] = []
        n = {"entries": 0, "exits": 0, "cancels": 0, "resting": 0, "markets": 0, "trimmed": 0}
        out: list[Intent] = []
        vol = self.__dict__.get("_touch_vol") or {}
        act = book["active"]

        # 10-04 evening (touch_alternate): the markets' alternating places - the NO side's most active, the YES side's
        # most active, the NO side's second ... (each side by its own activity)
        alt_place: dict[str, int] = {}
        if c.touch_alternate:
            for sd_, off_ in (("ask", 0), ("bid", 1)):
                exs_ = sorted((e for e in set(lst) | set(cls_mem) if (lst.get(e) or cls_mem.get(e)) == sd_),
                              key=lambda e: (-float(act.get(e, 0.0)), -float(vol.get(e, 0.0)), e))
                for k_, e in enumerate(exs_):
                    alt_place[e] = 2 * k_ + off_

        def activity(ex: str) -> tuple:  # the ladder's own fills lately, then the shares printed there
            # (10-04 morning item 2, touch_no_first: its NO-side markets rank before every YES-side one; 10-04 evening,
            # touch_alternate: the alternating place first)
            if c.touch_alternate:
                return (-float(alt_place.get(ex, 10 ** 6)), float(act.get(ex, 0.0)), float(vol.get(ex, 0.0)))
            if c.touch_no_first:
                return (1.0 if (lst.get(ex) or cls_mem.get(ex)) == "ask" else 0.0, float(act.get(ex, 0.0)),
                        float(vol.get(ex, 0.0)))
            return (float(act.get(ex, 0.0)), float(vol.get(ex, 0.0)))

        def cancel(ms: MarketState, ids: list[str], why: str) -> None:
            if ids:
                out.append(Intent(strategy="touch:cancel", market_id=ms.market_id, exchange_id=ms.exchange_id, fv=ms.fv.fv,
                                  kind="cancel", cancel_order_ids=ids, priority=PRIORITY_CANCEL, reason=why))
                n["cancels"] += len(ids)

        # the loop governor (night item 5): fewer markets keep entries while the loop runs long, the least active go first
        ladder_mkts = sorted({ms.exchange_id for ms in states.values() if ms.exchange_id in rank or any(
            o.open and (m := ms.quote_meta.get(o.order_id)) is not None and m.strategy.startswith("touch:e")
            for o in ms.open_orders)}, key=lambda e: activity(e), reverse=True)
        allowed_n = self.__dict__.get("_touch_allowed") or len(ladder_mkts)
        ema = self.__dict__.get("_loop_ema")
        if c.touch_loop_max_s and ema is not None and int(self.__dict__.get("_loop_n", 99)) >= 3 \
                and now - float(self.__dict__.get("_touch_gov_at", 0.0)) >= 180.0:
            prev = allowed_n
            if ema > 0.85 * c.touch_loop_max_s:
                allowed_n = max(5, int(allowed_n * 0.8))
            elif ema < (2.0 / 3.0) * c.touch_loop_max_s:
                allowed_n = min(len(ladder_mkts), allowed_n + max(1, allowed_n // 10))
            if allowed_n != prev:
                self.store.log("INFO", f"touch ladder: the engine loop averages {ema:.0f} s - entries kept in {allowed_n} "
                                       f"markets (was {prev}; the least active trimmed first; night item 5)")
            self._touch_gov_at = now
        self._touch_allowed = allowed_n
        allowed = set(ladder_mkts[:allowed_n])
        rest_ents: list[tuple[tuple, int, MarketState, Order, float]] = []  # (activity, distance, ms, order, cash)
        # 10-04 morning item 1: the band's figures of this loop (Engine.band_state, completed by the catchers); without
        # them no new entry goes into a band market
        band_cfg = c.cheap_band_market_pct > 0 or c.cheap_band_total_pct > 0
        bd = self.__dict__.get("_band") if band_cfg else None
        bd_ok = bd is not None and bd.get("ts") == now and "ladder_left" in bd
        band_seen: set[str] = set()
        # late afternoon item 4: the race's room this loop (Engine._catchers); without it no new entry goes where it applies
        rc = self.__dict__.get("_race_cap") if c.cheap_race_pct > 0 else None
        rc_ok = rc is not None and rc.get("ts") == now and bool(rc.get("done"))
        rc_left: dict[str, float] = {}
        # 10-04 late afternoon item 2: the ladder's count - with touch_count_young a lot older than touch_exit_hours has moved
        # to the cheap side's exit and left it (the total, a market's cap, the tripwires, the band's share); the cheap side's
        # caps count it from then on (they count the whole position)
        ck = "young_cost" if c.touch_count_young else "cost"
        tot_stock = sum(d[ck] for d in stock.values())
        tot_stock_all = sum(d["cost"] for d in stock.values())
        trip: list[str] = []
        seen: set[str] = set()
        gated: dict[str, str] = {}  # (10-05 evening B4: market -> why it takes offers only)
        gate_said: dict = self.__dict__.setdefault("_touch_gate_said", {})
        for ms in sorted(states.values(), key=lambda m: (m.exchange_id not in rank, rank.get(m.exchange_id, 0))):
            ex = ms.exchange_id
            mine = [od for od in ms.open_orders if od.open and od.yes_price is not None
                    and (m := ms.quote_meta.get(od.order_id)) is not None and m.strategy.startswith("touch:")]
            seen.update(od.order_id for od in mine)
            if not mine and ex not in rank:
                continue
            legacy = [od.order_id for od in mine if ms.quote_meta[od.order_id].strategy in ("touch:b", "touch:a")]
            cancel(ms, legacy, "the touch layer is a standing ladder now (evening item 1): the afternoon quote goes")
            mine = [od for od in mine if od.order_id not in legacy]
            if off or ms.status != "open":
                cancel(ms, [od.order_id for od in mine], f"touch ladder off ({ctl.get('why') or 'tripwire'})" if off
                       else "touch ladder: the market is not open")
                continue
            o = ms.others
            bb = o.best_bid if o is not None else None
            ba = o.best_ask if o is not None else None
            gone: list[str] = []
            for od in mine:  # a level 6+ ticks from the best price on its side for an hour goes
                best = bb if od.is_yes_bid else ba
                dist = None if best is None else ((best - od.yes_price) if od.is_yes_bid else (od.yes_price - best)) / TICK
                if dist is not None and dist >= c.touch_far_ticks - 1e-6:
                    if od.order_id not in far:
                        far[od.order_id], far_changed = now, True
                    elif now - far[od.order_id] >= c.touch_far_s:
                        gone.append(od.order_id)
                elif od.order_id in far:
                    far.pop(od.order_id)
                    far_changed = True
            cancel(ms, gone, f"touch ladder: {c.touch_far_ticks}+ ticks from the best price for "
                             f"{c.touch_far_s / 3600:g} h (evening item 1)")
            mine = [od for od in mine if od.order_id not in gone]
            # its entries by their tag (touch:eb = a YES bid, YES the contract; touch:ea = a YES offer, NO bought) - counted
            # in the total and checked by the tripwire whatever the market's class is now
            ents = [od for od in mine if ms.quote_meta[od.order_id].strategy.startswith("touch:e")]
            for od in ents:
                cpe = od.yes_price if od.is_yes_bid else 1.0 - od.yes_price
                if cpe > 0.5 + 1e-9:
                    trip.append(f"{ex}: an entry at {od.yes_price:.3f} buys the expensive side")
                d0 = (((bb - od.yes_price) if od.is_yes_bid else (od.yes_price - ba)) / TICK) if (bb is not None and ba is not None) else 99.0
                rest_ents.append((activity(ex), int(round(d0)), ms, od, od.quantity * cpe))
            if dmp_now and ex in dmp_now:  # 10-10 20:0x (catcher.tl_exclude_dump): a dump-list market, every loop - its
                # entries go at once and none is placed (it is off the list: Engine.touch_list); its stock keeps its exits
                ids_d = [od.order_id for od in ents]
                if ids_d:
                    out.append(Intent(strategy="touch:cancel", market_id=ms.market_id, exchange_id=ex, fv=ms.fv.fv, kind="cancel",
                                      cancel_order_ids=ids_d, priority=PRIORITY_URGENT_CANCEL,
                                      reason="touch ladder: on the dump list (tl_exclude_dump) - its entries go, its stock keeps "
                                             "its exits"))
                    n["cancels"] += len(ids_d)
                    rest_ents[:] = [x for x in rest_ents if x[3].order_id not in ids_d]
                    mine = [od for od in mine if od.order_id not in ids_d]
                    ents = []
                dump_off.append(ex)
                if now - float(gate_said.get(f"dump:{ex}", 0.0)) >= 1800.0:
                    gate_said[f"dump:{ex}"] = now
                    self.store.log("INFO", f"touch ladder: {ex} is on the dump list (tl_exclude_dump) - no entries here"
                                           + (f"; {len(ids_d)} cancelled" if ids_d else "") + "; its stock keeps its exits",
                                   exchange=ex)
            # 10-05 evening B4: offers only in a market whose ladder stock is at its cap or whose own-size score is under the line
            stk_ex = sum(float((stock.get((ex, sd_)) or {}).get(ck, 0.0)) for sd_ in ("YES", "NO"))
            sc_ex = (book.get("mkt") or {}).get(ex, {}).get("score_own" if c.touch_score_own_only else "score")
            g_why = None
            if c.touch_stock_market_pct and stk_ex >= bank * c.touch_stock_market_pct / 100.0 - 1e-6:
                g_why = f"its stock {stk_ex:,.0f} at or over {c.touch_stock_market_pct:g}% of bankroll"
            elif c.touch_mkt_score_min and sc_ex is not None and float(sc_ex) < c.touch_mkt_score_min:
                g_why = f"its own-size score {float(sc_ex):+,.0f} under {c.touch_mkt_score_min:+,.0f}"
            if g_why:
                gated[ex] = g_why
                if now - float(gate_said.get(ex, 0.0)) >= 1800.0:
                    gate_said[ex] = now
                    self.store.log("INFO", f"touch ladder: {ex} offers only - {g_why} (B4)", exchange=ex)
            cls = lst.get(ex) or self.touch_class(ms) or cls_mem.get(ex)
            if cls is None:
                n["resting"] += len(mine)
                continue
            cls_mem[ex] = cls
            yes = cls == "bid"
            e_side, x_side = ("bid", "ask") if yes else ("ask", "bid")
            exits = [od for od in mine if ms.quote_meta[od.order_id].strategy.startswith("touch:x")
                     and od.is_yes_bid == (x_side == "bid")]

            def cps(yp: float) -> float:  # the cash a share of the cheap contract at YES price yp
                return yp if yes else 1.0 - yp

            st = stock.get((ex, "YES" if yes else "NO")) or {}
            young, ycost = float(st.get("young", 0.0)), float(st.get("young_cost", 0.0))
            held_now = max(0.0, ms.position if yes else -ms.position)
            avail = min(young, held_now)
            # 10-04 phase 2: the sniper's fast exits resting here (kv 'touch_fast'), and the young lots it offers (fresh);
            # a fast exit whose fill the fills feed has not booked yet is not "past the stock" (held shares still cap it)
            fresh = float(st.get("fresh", 0.0)) if fast_on else 0.0
            fast_q = sum(od.quantity for od in exits if od.order_id in fast_ids) if fast_on else 0.0
            cap_x = min(young + max(0.0, fast_q - fresh), held_now) if fast_on else avail
            # the offers never past the stock: the farthest from the touch go first
            xq = sum(od.quantity for od in exits)
            drop: list[str] = []
            for od in sorted(exits, key=lambda d: -d.yes_price if x_side == "ask" else d.yes_price):
                if xq <= cap_x + 0.5:
                    break
                drop.append(od.order_id)
                xq -= od.quantity
            cancel(ms, drop, f"touch ladder: its offers past this layer's young stock ({avail:,.0f} held)")
            exits = [od for od in exits if od.order_id not in drop]
            # tripwire (night item 1): an order that would open the expensive side
            if sum(od.quantity for od in exits) > held_now + 0.5:
                trip.append(f"{ex}: its offers {sum(od.quantity for od in exits):,.0f} past the {held_now:,.0f} held")
            if float(st.get(ck, 0.0)) > kb * c.touch_trip_market_pct / 100.0 + 1e-6 and c.touch_trip_market_pct:
                trip.append(f"{ex}: its stock {float(st[ck]):,.0f} over {c.touch_trip_market_pct:g}% of bankroll")
            n["resting"] += len(ents) + len(exits)
            n["markets"] += 1
            if bb is None or ba is None:
                continue
            spread_t = int(round((ba - bb) / TICK))
            inside = spread_t >= c.touch_inside_ticks
            k_n = max(0, int(c.touch_ladder_levels))
            if yes:  # (YES prices, nearest the touch first; labels: 'in' one tick inside, k ticks behind the best)
                e_lv = ([(round(bb + TICK, 3), "in")] if inside else []) + [(round(bb - k * TICK, 3), str(k)) for k in range(k_n + 1)]
                x_lv = ([(round(ba - TICK, 3), "in")] if inside else []) + [(round(ba + k * TICK, 3), str(k)) for k in range(k_n + 1)]
            else:
                e_lv = ([(round(ba - TICK, 3), "in")] if inside else []) + [(round(ba + k * TICK, 3), str(k)) for k in range(k_n + 1)]
                x_lv = ([(round(bb + TICK, 3), "in")] if inside else []) + [(round(bb - k * TICK, 3), str(k)) for k in range(k_n + 1)]

            def ahead(side: str, px: float) -> float:  # the others' shares resting at our price on our side (the queue)
                lv = (o.bids if side == "bid" else o.asks) if o is not None else []
                return float(sum(x.quantity for x in lv if abs(x.price - px) < 1e-9))

            def place(side: str, px: float, q: int, lab: str, role: str, why: str) -> None:
                (cand_x if role == "x" else cand_e).append(Intent(strategy=f"touch:{role}{'b' if side == 'bid' else 'a'}{px:.3f}", market_id=ms.market_id,
                                  exchange_id=ex, fv=ms.fv.fv, fv_detail=ms.fv.as_dict(), book=book_summary(ms.book),
                                  kind="quote", side=side, price=px, qty=q, ttl_s=0.0, priority=PRIORITY_QUOTE,
                                  sizing={"ladder": {"level": lab, "ahead": ahead(side, px), "role": role,
                                                     "best": bb if side == "bid" else ba, "spread_ticks": spread_t,
                                                     "cash": round(q * cps(px), 2)}},
                                  reason=why))

            # entries: listed markets the governor keeps, while the above-FV cap has room and this market's stock + bids fit
            have = {round(od.yes_price, 3) for od in ents}
            ent_cash = sum(od.quantity * (od.yes_price if od.is_yes_bid else 1.0 - od.yes_price) for od in ents)
            room = mkt_cap - float(st.get(ck, 0.0)) - ent_cash
            rcaps_ = {"a per-market cap": room}  # (A20: the room's parts)
            if band_cfg and self.in_band(ms):
                # 10-04 morning item 1: in the band its stock + entries keep to the ladder's share, and the market's stock
                # (every play's) + its entries + the cheap side's bid to the band's market cap; none at the band's total
                band_seen.add(ex)
                if not bd_ok or bd["stop"]:
                    room = 0.0
                    rcaps_["the band's cap"] = 0.0
                else:
                    room = min(room, bd["ladder_cash"] - float(st.get(ck, 0.0)) - ent_cash,
                               (bd.get("cap_m_ex") or {}).get(ex, bd["cap_m"]) - bd["used_ex"].get(ex, 0.0) - ent_cash - bd["cheap_bid_ex"].get(ex, 0.0))
                    rcaps_["the band's cap"] = min(bd["ladder_cash"] - float(st.get(ck, 0.0)) - ent_cash,
                                                   (bd.get("cap_m_ex") or {}).get(ex, bd["cap_m"]) - bd["used_ex"].get(ex, 0.0) - ent_cash - bd["cheap_bid_ex"].get(ex, 0.0))
            rk_r = ms.race_key or f"m:{ms.market_id}"
            if c.cheap_race_pct > 0:  # (late afternoon item 4: the race's stock + bids + entries within its cap)
                if not rc_ok:
                    room = 0.0
                    rcaps_["the race cap"] = 0.0
                else:
                    if rk_r not in rc_left:
                        rc_left[rk_r] = rc["after"].get(rk_r, rc.get("cap_by", {}).get(rk_r, rc["cap"]))
                    room = min(room, rc_left[rk_r])
                    rcaps_["the race cap"] = rc_left[rk_r]
            # 10-06 18:3x orders item A25 (catcher.touch_entry_close_only): where we hold stock on the other side of the
            # entries (YES held under a NO entry, NO held under a YES entry) an entry closes it only - a new one takes only what
            # the resting ones leave of the shares held; with catcher.touch_entry_trim_resting (the full form) the resting ones
            # past them go too, the farthest from the touch first (23:4x, B's 981: 40,583 resting against 5,952 held)
            opp_left = float("inf")
            if c.touch_entry_close_only:
                held_o = max(0.0, (-ms.position) if yes else ms.position)
                if held_o > 0:
                    side_e = [od for od in ents if od.is_yes_bid == (e_side == "bid")]
                    rest_q = sum(od.quantity for od in side_e)
                    if c.touch_entry_trim_resting and rest_q > held_o + 0.5:  # (the full form's own switch, 10-07 A33)
                        drop_: list[str] = []
                        for od in sorted(side_e, key=lambda d: d.yes_price if e_side == "bid" else -d.yes_price):
                            if rest_q <= held_o + 0.5:
                                break
                            drop_.append(od.order_id)
                            rest_q -= od.quantity
                        cancel(ms, drop_, f"touch ladder (A25): its entries past the {held_o:,.0f} shares held on the other side "
                                       "- an entry closes only")
                        ents = [od for od in ents if od.order_id not in drop_]
                        rest_ents[:] = [x for x in rest_ents if x[3].order_id not in drop_]
                    opp_left = held_o - rest_q
            # 10-07 13:0x orders A37a (catcher.touch_entry_loss_guard, as coverage's 8c): where another play holds stock on
            # the other side of the entries, an entry whose fill would close it under that stock's average cost is left off
            # (a resting one cancelled) and logged; at a gain it rests (A25's cap) and counts as that lot's exit
            loss_fn = None
            if c.touch_entry_loss_guard:
                sd_h = "NO" if yes else "YES"  # (the contract an entry's fill would close)
                held_h = max(0.0, (-ms.position) if yes else ms.position)
                q_o, oc_ = self.other_lots(ex, sd_h, ("touch:",)) if held_h >= 1.0 else (0.0, None)
                if q_o >= 1.0 and oc_ is not None:
                    def loss_fn(yp: float, _oc=oc_) -> bool:  # (what a share of the closed stock fetches, under its cost)
                        return ((1.0 - yp) if yes else yp) < _oc - 1e-9

                    bad_ = [od.order_id for od in ents if od.is_yes_bid == (e_side == "bid") and od.yes_price is not None
                            and loss_fn(od.yes_price)]
                    if bad_:
                        cancel(ms, bad_, f"touch ladder (A37): its entries would close {min(q_o, held_h):,.0f} {sd_h} another "
                                         f"play holds (cost {oc_:.4f}) at a loss")
                        ents = [od for od in ents if od.order_id not in bad_]
                        rest_ents[:] = [x for x in rest_ents if x[3].order_id not in bad_]
                    lg_ = self.__dict__.setdefault("_loss_guard_said", {})
                    if bad_ or now - float(lg_.get(ex, 0.0)) >= 1800.0:
                        lg_[ex] = now
                        self.store.log("INFO", f"touch ladder (A37): {ex} its {'YES' if yes else 'NO'} entries rest only where "
                                               f"a fill closes the {min(q_o, held_h):,.0f} {sd_h} another play holds at its cost "
                                               f"{oc_:.4f} or better" + (f"; {len(bad_)} cancelled" if bad_ else ""), exchange=ex)
            if ex in rank and ex in allowed and ex not in tpaused and not above_stop and not bids_off and ex not in gated:
                for px, lab in e_lv:
                    if room < 25.0 or left < 25.0:
                        self._ladder_cuts[f"{ex}|touch:e{'b' if e_side == 'bid' else 'a'}{px:.3f}"] = {  # (A20: not placed - why)
                            "side": e_side, "px": round(px, 3), "qty": 0, "cash": 0.0,
                            "by": "free cash" if left < 25.0 else min(rcaps_.items(), key=lambda kv_: kv_[1])[0],
                            "caps": {**{k_: round(max(0.0, v_), 2) for k_, v_ in rcaps_.items()}, "free cash": round(max(0.0, left), 2)}}
                        break
                    if px in have or not (0.005 - 1e-9 <= px <= 0.995 + 1e-9) \
                            or (yes and px >= ba - 1e-9) or (not yes and px <= bb + 1e-9):
                        continue  # one of ours rests there already, or it would cross the book
                    if loss_fn is not None and loss_fn(px):  # (A37a: its fill would close another play's stock at a loss)
                        self._ladder_cuts[f"{ex}|touch:e{'b' if e_side == 'bid' else 'a'}{px:.3f}"] = {
                            "side": e_side, "px": round(px, 3), "qty": 0, "cash": 0.0,
                            "by": "another play's stock at a loss (A37)", "caps": {}}
                        continue
                    cp = max(cps(px), 0.005)
                    if cp > 0.5:
                        continue  # (never the expensive side)
                    q = int(min(c.touch_size, lvl_cash / cp, room / cp, left / cp, one / cp, max(0.0, opp_left)) + 1e-6)
                    lims_ = {"the level's size": min(c.touch_size * cp, lvl_cash), "free cash": left, "one order's cash": one,
                             **rcaps_}  # (A20: what this entry's size came from)
                    if opp_left != float("inf"):
                        lims_["the shares held on the other side (A25)"] = max(0.0, opp_left) * cp
                    self._ladder_cuts[f"{ex}|touch:e{'b' if e_side == 'bid' else 'a'}{px:.3f}"] = {
                        "side": e_side, "px": round(px, 3), "qty": max(0, q), "cash": round(max(0, q) * cp, 2),
                        "by": min(lims_.items(), key=lambda kv_: kv_[1])[0],
                        "caps": {k_: round(max(0.0, v_), 2) for k_, v_ in lims_.items()}}
                    if q < min_q or q * cp < 25.0:
                        continue
                    place(e_side, px, q, lab, "e", f"touch ladder (evening item 1): {'YES' if yes else 'NO'} bid at level "
                                                   f"{lab} (best {(bb if yes else 1.0 - ba):.3f}, spread {spread_t} ticks); "
                                                   f"this market's stock + bids {mkt_cap - room:,.0f} of {mkt_cap:,.0f}")
                    room -= q * cp
                    left -= q * cp
                    opp_left -= q
                    if rk_r in rc_left:
                        rc_left[rk_r] -= q * cp
                    for k_ in rcaps_:  # (A20: every part of the room gives up what this entry takes)
                        rcaps_[k_] -= q * cp
            # exits: the young stock not yet offered, from the touch outwards, never under its cost + one tick
            avg = (ycost / young) if young > 1e-9 else None
            rest = avail - sum(od.quantity for od in exits)
            if fast_on:  # (10-04 phase 2: the fresh lots are the fast path's - never offered twice: every exit counts)
                rest = min(young - fresh, held_now) - sum(od.quantity for od in exits)
            on_x: dict[float, float] = defaultdict(float)  # (what rests of ours on each exit level)
            for od in exits:
                on_x[round(od.yes_price, 3)] += od.quantity
            for px, lab in x_lv:
                if rest < min_q:
                    break
                if not (0.005 - 1e-9 <= px <= 0.995 + 1e-9) \
                        or (yes and px <= bb + 1e-9) or (not yes and px >= ba - 1e-9):
                    continue
                on = on_x.get(px, 0.0)
                # 10-05 13:30 fix (rule C, 945): a level where one of ours rests is skipped - unless what rests there is the
                # remnant of a filled offer and the stock not offered is touch_exit_topup shares or more (and 5% of what
                # rests): then a second order goes on the level for the rest, inside the level's size. Before, four
                # remnants of 1 to 201 shares on the four levels left 15,000 young shares with no offer at all
                if on > 0 and not (c.touch_exit_topup > 0 and rest >= max(c.touch_exit_topup, 0.05 * on)):
                    continue
                if avg is None or cps(px) < avg + TICK - 1e-9:
                    continue  # never under its cost + one tick
                cp = max(cps(px), 0.005)
                q = int(min(c.touch_size - on, lvl_cash / cp - on, rest) + 1e-6)
                if q < min_q:
                    continue
                place(x_side, px, q, lab, "x", f"touch ladder (evening item 1): its {'YES' if yes else 'NO'} stock offered at "
                                               f"level {lab} ({cps(px):.3f}; cost {avg:.3f}, young {young:,.0f}, held "
                                               f"{held_now:,.0f})")
                rest -= q
        if c.touch_trip_total_pct and tot_stock > kb * c.touch_trip_total_pct / 100.0 + 1e-6:
            trip.append(f"its stock {tot_stock:,.0f} over {c.touch_trip_total_pct:g}% of bankroll in all")
        if trip and not off and (c.touch_trip_market_pct or c.touch_trip_total_pct):
            self.touch_trip("; ".join(trip[:3]), now)
            out = [i for i in out if i.kind == "cancel"]  # (the next loop cancels every ladder order)
            for ms in states.values():
                ids = [od.order_id for od in ms.open_orders if od.open and (m := ms.quote_meta.get(od.order_id)) is not None
                       and m.strategy.startswith("touch:") and not any(od.order_id in (i.cancel_order_ids or []) for i in out)]
                cancel(ms, ids, "touch ladder tripwire (night item 1)")
            self._touch_state = {"ladder": True, "off": True, "why": "; ".join(trip[:3])}
            return out
        # night item 5: its stock + resting entries <= touch_total_pct of bankroll in all; the score switch and the governor
        # trim resting entries - the least active markets and the levels farthest from the touch first, a few a loop
        budget = bank * c.touch_total_pct / 100.0 - tot_stock if c.touch_total_pct else float("inf")
        if c.touch_total_pct and c.touch_total_stock_only:
            # 10-04 late afternoon item 2: the total counts its stock only, not its resting entries. Under the total its
            # entries are free - kept a point under the tripwire's total, stock + entries, so a full fill cannot trip it;
            # at the total no new entry goes and the resting ones are trimmed
            g_pct = float(getattr(c, "touch_guard_pct", 0.0) or 0.0)  # (10-11 21:1x 2a: the guard on its own)
            if g_pct > 0:
                guard = kb * g_pct / 100.0 - tot_stock
            else:
                guard = (kb * (c.touch_trip_total_pct - 1.0) / 100.0 - tot_stock) if c.touch_trip_total_pct else float("inf")
            budget = max(0.0, guard) if budget > 0 else 0.0
        keep_cash = 0.0
        trim: list[tuple[MarketState, Order, str]] = []
        over_budget = False  # (only trims for the total hold new entries back - the others stay in their own markets)
        # 10-04 morning item 1: a band market's resting entries go when its stock + they pass the band's market cap, and the
        # band's when its stock + they pass the band's total (from the trim line on)
        band_budget = (bd["cap_t"] - bd["used"]) if (bd_ok and bd["trim"]) else float("inf")
        band_pin = set((bd.get("pinned_out") or {}) if bd_ok else ())  # (A24: outside the band's total)
        band_keep = 0.0
        band_keep_ex: dict[str, float] = defaultdict(float)
        race_keep: dict[str, float] = defaultdict(float)
        kept: list[tuple[tuple, int, MarketState, Order, float]] = []
        for a, dist, ms, od, cash in sorted(rest_ents, key=lambda x: (x[0], -x[1]), reverse=True):
            ex_b = ms.exchange_id
            in_b = bd_ok and ex_b in bd["markets"]
            if bids_off:
                trim.append((ms, od, f"its bids are off ({ctl.get('why')})"))
            elif ms.exchange_id in tpaused:
                trim.append((ms, od, "the per-market test: its sells under 30% of its stock held over 2 h (A67)" if c.touch_test_held
                             else "the per-market test: its sells under 30% of its buys over 2 h (late decision item 2)"))
            elif ms.exchange_id in gated:
                trim.append((ms, od, f"offers only here: {gated[ms.exchange_id]} (B4)"))
            elif ms.exchange_id not in allowed:
                trim.append((ms, od, "the loop runs long: the least active markets' levels go (night item 5)"))
            elif in_b and ((ex_b not in band_pin and band_keep + cash > band_budget + 1.0)
                           or bd["used_ex"].get(ex_b, 0.0) + band_keep_ex[ex_b] + cash > (bd.get("cap_m_ex") or {}).get(ex_b, bd["cap_m"]) + 1.0):
                trim.append((ms, od, "the band's stock + entries over its cap (10-04 morning item 1)"))
            elif rc_ok and rc["used"].get(ms.race_key or f"m:{ms.market_id}", 0.0) + race_keep[
                    ms.race_key or f"m:{ms.market_id}"] + cash > rc.get("cap_by", {}).get(ms.race_key or f"m:{ms.market_id}",
                                                                         rc["cap"]) + 1.0:
                trim.append((ms, od, f"its race's stock + entries over {c.cheap_race_pct:g}% of bankroll (late afternoon "
                                     "item 4)"))
            elif keep_cash + cash > budget + 1.0:
                trim.append((ms, od, f"its stock + entries over {c.touch_total_pct:g}% of bankroll (night item 5)"))
                over_budget = True
            else:
                keep_cash += cash
                kept.append((a, dist, ms, od, cash))
                race_keep[ms.race_key or f"m:{ms.market_id}"] += cash
                if in_b:
                    if ex_b not in band_pin:
                        band_keep += cash
                    band_keep_ex[ex_b] += cash
        for ms, od, why in trim[::-1][: max(0, int(c.touch_trim_per_loop))]:  # (the least active first)
            cancel(ms, [od.order_id], f"touch ladder trim: {why}")
            n["trimmed"] += 1
        n["trim_waiting"] = max(0, len(trim) - max(0, int(c.touch_trim_per_loop)))
        # 10-04 evening (touch_alternate): when the room forces a choice the two sides alternate - each has half the room,
        # more only where the other side cannot use its half (its resting entries + the new ones it would place). A side
        # over its share by touch_alt_slack_pct of the room is trimmed back to it: its deepest levels first, then its least
        # active markets, touch_alt_trim_per_loop cancels a loop. A trimmed entry counts in the total until it is gone
        # (keep_cash), so the other side's new entries only take room that is free
        side_keep = {"ask": 0.0, "bid": 0.0}
        side_ent = {"ask": float("inf"), "bid": float("inf")}
        alt_trim: list[tuple[MarketState, Order, float]] = []
        for _a, _d, _ms, od, cash in kept:
            side_keep["bid" if od.is_yes_bid else "ask"] += cash
        if c.touch_alternate and budget != float("inf") and not over_budget:
            want = {"ask": 0.0, "bid": 0.0}
            for it in cand_e:
                want["bid" if it.side == "bid" else "ask"] += float((it.sizing.get("ladder") or {}).get("cash") or 0.0)
            for s_, o_ in (("ask", "bid"), ("bid", "ask")):
                side_ent[s_] = max(budget / 2.0, budget - side_keep[o_] - want[o_])
            slack = budget * max(0.0, c.touch_alt_slack_pct) / 100.0
            for s_ in ("ask", "bid"):
                if side_keep[s_] <= side_ent[s_] + slack + 1.0:
                    continue
                for a, dist, ms, od, cash in sorted((k for k in kept if ("bid" if k[3].is_yes_bid else "ask") == s_),
                                                    key=lambda k: (-k[1], k[0])):
                    if side_keep[s_] <= side_ent[s_] + 1.0:
                        break
                    alt_trim.append((ms, od, cash))
                    side_keep[s_] -= cash
            for ms, od, _c in alt_trim[: max(0, int(c.touch_alt_trim_per_loop))]:
                cancel(ms, [od.order_id], "touch ladder trim: its side's entries over its half of the ladder's room while the "
                                          "other side waits (10-04 evening: NO and YES alternate)")
                n["trimmed"] += 1
            n["trim_waiting"] += max(0, len(alt_trim) - max(0, int(c.touch_alt_trim_per_loop)))

        # the loop's placements: the exits first (they sell this layer's stock), then the entries within the total; within
        # each, the levels nearest the touch in every market before the deeper ones, the most active markets first
        def lvl_key(i: Intent) -> tuple:
            lab = str((i.sizing.get("ladder") or {}).get("level"))
            a = activity(i.exchange_id)
            lv_ = -1 if lab == "in" else int(lab) if lab.isdigit() else 99
            if c.touch_alternate:  # (10-04 evening: the nearest level in every market, the markets in alternating order)
                return (lv_, -a[0], -a[1], -a[2])
            if c.touch_no_first:  # (10-04 morning item 2: every NO-side market's levels before the YES-side ones)
                return (-a[0], lv_, -a[1], -a[2])
            return (lv_, -a[0], -a[1])

        ents_ok: list[Intent] = []
        band_new = float(bd["ladder_left"]) if bd_ok else 0.0  # (the band's total: what its new entries may still add)
        for it in sorted(cand_e, key=lvl_key):
            cash = float((it.sizing.get("ladder") or {}).get("cash") or 0.0)
            if keep_cash + cash > budget + 1.0 or over_budget:
                continue  # (no new entry while some resting one waits to be trimmed for the total)
            sd_e = "bid" if it.side == "bid" else "ask"
            if side_keep[sd_e] + cash > side_ent[sd_e] + 1.0:
                continue  # (10-04 evening: its side has its share of the room)
            if it.exchange_id in band_seen and it.exchange_id not in band_pin:
                if cash > band_new + 1.0:
                    continue
                band_new -= cash
            keep_cash += cash
            side_keep[sd_e] += cash
            ents_ok.append(it)
        for it in (sorted(cand_x, key=lvl_key) + ents_ok)[:new_left]:
            out.append(it)
            n["exits" if it.strategy.startswith("touch:x") else "entries"] += 1
        n["waiting"] = max(0, len(cand_x) + len(ents_ok) - new_left)
        for oid in [k for k in far if k not in seen]:  # (filled or cancelled since)
            far.pop(oid)
            far_changed = True
        if far_changed:
            self._touch_far_save(far, now)
        self._touch_state = {"ladder": True, "markets": len(lst), "long_shots": sum(1 for v in lst.values() if v == "bid"),
                             "near_certain": sum(1 for v in lst.values() if v == "ask"), "above_stop": above_stop,
                             "off": off, "bids_off": bids_off, "why": ctl.get("why"),
                             "score": round(book["score"], 2), "score_pos": round(book["score_pos"], 2),
                             "realized": round(book["realized"] + book["dropped"], 2),
                             "stock_cost": round(tot_stock, 2), "stock_all": round(tot_stock_all, 2),
                             "stock_only": c.touch_total_stock_only, "stock_val": round(book["open_val"], 2),
                             "stock_val_pos": round(book["open_val_pos"], 2), "test_paused": sorted(tpaused),
                             "gated": gated, "dump_off": sorted(dump_off),  # (10-10 20:0x tl_exclude_dump)
                             "score_own": round(book["score_own"], 2), "dropped": round(book["dropped"], 2),
                             "score_since": ctl.get("score_since"), "own_only": c.touch_score_own_only,
                             # (10-03 late item 4a: per market - buys and sells over the test window and since its start,
                             # its stock, cost, oldest, value on its own size, score; 10-05 evening B4: and the score of its
                             # own trades only, a tenth field)
                             "mkt": {ex: [round(m.get("buys_w", 0)), round(m.get("sells_w", 0)), round(m.get("buys", 0)),
                                          round(m.get("sells", 0)), round(float(m.get("stock") or 0)),
                                          round(float(m.get("cost") or 0), 2), m.get("oldest"),
                                          round(float(m.get("val_own") or 0), 2), round(float(m.get("score") or 0), 2),
                                          round(float(m.get("score_own", m.get("score")) or 0), 2)]
                                     for ex, m in (book.get("mkt") or {}).items()},
                             "entries_cash": round(keep_cash, 2), "budget_pct": c.touch_total_pct,
                             "guard_pct": (float(getattr(c, "touch_guard_pct", 0.0) or 0.0)
                                           or (c.touch_trip_total_pct - 1.0 if c.touch_trip_total_pct else None)),
                             "alternate": c.touch_alternate,
                             "entries_side": {"NO": round(side_keep["ask"], 2), "YES": round(side_keep["bid"], 2)},
                             "room": None if budget == float("inf") else round(budget, 2),
                             "allowed": allowed_n, "of": len(ladder_mkts), "loop_ema": None if ema is None else round(ema, 1),
                             "far": len(far), **{f"{k}_this_loop" if k in ("entries", "exits", "cancels") else k: v
                                                 for k, v in n.items()}}
        return out

    def floor_bids(self, states: dict[str, MarketState], bankroll: float, now: float) -> list[Intent]:
        """10-04 add-on T1, floor bids: in every market whose mid (the others' book) is catcher.floor_mid_lo or lower, YES
        bids at each of floor_prices; where it is floor_mid_hi or higher, the NO side's (YES offers at 1 - each price);
        each sized to use floor_bid_pct of bankroll if filled; no expiry; placed after every other quote (a lower
        priority), floor_per_loop new ones a loop. Their stock (lots opened by floor:*) <= floor_total_pct of bankroll at
        cost: at that line less two bids every floor bid is cancelled and none placed. Exits by the cheap-side rules (its
        lots are the cheap side's family). Never crossing the book or our own orders; none where an order of ours already
        rests at that price on that side, or where we hold the other contract."""
        c = self.cfg.catcher
        out: list[Intent] = []
        if not c.floor_on:
            return out
        from . import ledger

        bank = max(0.0, bankroll)
        used = 0.0
        try:
            for r in ledger.open_lots(self.store):
                if str(r["origin"] or "").startswith("floor:"):
                    used += float(r["q_now"] or 0.0) * float(r["entry"] or 0.0)
        except Exception as e:  # noqa: BLE001 - no ledger: fail closed (none placed, the resting ones cancelled)
            log.warning("floor bids: no lot ledger: %s", e)
            used = float("inf")
        line = bank * (c.floor_total_pct - 2.0 * c.floor_bid_pct) / 100.0
        stop = used >= line - 1e-9
        if stop and not self.__dict__.get("_floor_stop"):
            self.store.log("WARN", f"floor bids: their stock {used:,.0f} at cost reached {c.floor_total_pct:g}% of bankroll "
                                   f"less two bids ({line:,.0f}) - every floor bid cancelled, none placed", used=round(used, 2))
        self._floor_stop = stop
        # 10-04 evening decisions item 3 (floor_frozen): no new floor bid, no resize, and the resting ones stay where they
        # are - no cancel for a market that left its band, a duplicate or a size off its share. Their stock line (a cap)
        # still cancels them all
        frozen = bool(c.floor_frozen) or bool(c.floor_ladders_off)  # (10-06 12:2x, 195: off - as frozen, and they go)
        new_left = 0 if frozen else max(0, int(c.floor_per_loop))
        n_frozen = 0
        # 10-04 evening decisions item 8 (floor_unblock_admission): frozen, a floor bid is cancelled only where the
        # platform's admission rule holds an entry back in its market (Engine.admission, the loop before) - its notional
        # counts against the entry; one a market a loop, the largest first
        adm = self.__dict__.get("_adm") or {}
        unblock = {ex for ex, st_ in adm.items() if isinstance(st_, dict) and float(st_.get("held") or 0) > 0} \
            if (frozen and c.floor_unblock_admission) else set()
        n_unblocked = 0
        n_rest = n_mk = 0
        # the bids wanted, per market: (side, YES price) -> the cash a share costs
        wants: dict[str, dict[tuple[str, float], float]] = {}
        for ms in states.values():
            o = ms.others
            w: dict[tuple[str, float], float] = {}
            if not stop and ms.status == "open" and o is not None and o.best_bid is not None and o.best_ask is not None:
                mid = (o.best_bid + o.best_ask) / 2.0
                pos = float(ms.position or 0.0)
                if mid <= c.floor_mid_lo + 1e-9 and pos > -1e-9:  # long shot: YES bids (none where we hold NO)
                    for p in c.floor_prices:
                        p = round(float(p), 3)
                        if p < o.best_ask - 1e-9:
                            w[("bid", p)] = max(p, 0.005)
                elif mid >= c.floor_mid_hi - 1e-9 and pos < 1e-9:  # near-certain: NO bids = YES offers at 1 - p
                    for p in c.floor_prices:
                        yp = round(1.0 - float(p), 3)
                        if yp > o.best_bid + 1e-9:
                            w[("ask", yp)] = max(float(p), 0.005)
            wants[ms.market_id] = w
        n_want = sum(len(w) for w in wants.values())
        bid_cash = bank * c.floor_bid_pct / 100.0
        # 10-04 morning item 4: every floor bid filling at once costs at most floor_all_fill_pct of bankroll - an even share
        # of it a bid (each sized at 90% of its share: room for the count and the bankroll to move); a resting one over its
        # share, or under half the size wanted, is replaced - floor_resize_per_loop cancels a loop, the largest first; no
        # new one while the resting ones and it would pass the total
        inf = float("inf")
        all_cap = bank * c.floor_all_fill_pct / 100.0 if c.floor_all_fill_pct > 0 else inf
        share = all_cap / n_want if (n_want and all_cap != inf) else inf
        if share != inf:
            bid_cash = min(bid_cash, 0.9 * share)
        resize: list[tuple[float, MarketState, Order]] = []  # (cash, market, order): over its share or under half its size
        rest_cash = 0.0
        plan_m: list[tuple[MarketState, dict, set, list]] = []
        for ms in sorted(states.values(), key=lambda m: m.exchange_id):
            mine = [od for od in ms.open_orders if od.open and od.yes_price is not None]
            fl = [od for od in mine if (m := ms.quote_meta.get(od.order_id)) is not None and m.strategy.startswith("floor:")]
            w = wants.get(ms.market_id) or {}
            want = {k: int(bid_cash / cp) for k, cp in w.items()}
            keep = set()
            for od in fl:
                k = ("bid" if od.is_yes_bid else "ask", round(od.yes_price, 3))
                if k in want and k not in keep:
                    keep.add(k)
                    cash_od = od.quantity * w[k]
                    rest_cash += cash_od
                    if share != inf and (cash_od > share + 1e-6 or cash_od < 0.5 * bid_cash - 1e-6):
                        resize.append((cash_od, ms, od))
                elif frozen and not stop:
                    n_frozen += 1  # (it stays: frozen)
                    rest_cash += od.quantity * (od.yes_price if od.is_yes_bid else 1.0 - od.yes_price)
                else:
                    out.append(Intent(strategy="floor:cancel", market_id=ms.market_id, exchange_id=ms.exchange_id,
                                      fv=ms.fv.fv, kind="cancel", cancel_order_ids=[od.order_id], priority=PRIORITY_CANCEL,
                                      reason="floor bids: the market left its band, its cap is reached, or a duplicate"))
            if ms.exchange_id in unblock and fl:  # (item 8: one floor bid goes where an entry waits for admission)
                od = max(fl, key=lambda d: d.quantity * (d.yes_price if d.is_yes_bid else 1.0 - d.yes_price))
                out.append(Intent(strategy="floor:cancel", market_id=ms.market_id, exchange_id=ms.exchange_id, fv=ms.fv.fv,
                                  kind="cancel", cancel_order_ids=[od.order_id], priority=PRIORITY_CANCEL,
                                  reason="floor bid: it blocks the admission of an entry in this market (evening decisions item 8)"))
                n_unblocked += 1
            n_rest += len(keep)
            n_mk += 1 if want else 0
            plan_m.append((ms, want, keep, mine))
        resize.sort(key=lambda x: -x[0])
        for cash_od, ms, od in resize[: 0 if frozen else max(0, int(c.floor_resize_per_loop))]:
            out.append(Intent(strategy="floor:cancel", market_id=ms.market_id, exchange_id=ms.exchange_id, fv=ms.fv.fv,
                              kind="cancel", cancel_order_ids=[od.order_id], priority=PRIORITY_CANCEL,
                              reason=f"floor bids (10-04 morning item 4): {cash_od:,.0f} if filled against a share of "
                                     f"{share:,.0f} - replaced at its size"))
            rest_cash -= cash_od
            n_rest -= 1  # (its price stays taken this loop: the new one goes once the cancel is through)
        room_c = self.cov_room_markets()  # (10-05 evening B3: coverage took the admission room there - no new YES bid)
        for ms, want, keep, mine in plan_m:
            w = wants.get(ms.market_id) or {}
            bids_px = [od.yes_price for od in mine if od.is_yes_bid]
            asks_px = [od.yes_price for od in mine if not od.is_yes_bid]
            for (side, px), q in sorted(want.items(), key=lambda kv: kv[0][1] if kv[0][0] == "bid" else -kv[0][1]):
                if (side, px) in keep or new_left <= 0 or q < max(1, int(self.cfg.risk.min_order_qty)):
                    continue
                if side == "bid" and ms.exchange_id in room_c:
                    continue
                cross = ((side == "bid" and (px in {round(x, 3) for x in bids_px} or (asks_px and px >= min(asks_px) - 1e-9)))
                         or (side == "ask" and (px in {round(x, 3) for x in asks_px}
                                                or (bids_px and px <= max(bids_px) + 1e-9))))
                if cross:
                    continue  # (one of ours rests there, or it would cross one of ours)
                cash_q = q * w[(side, px)]
                if rest_cash + cash_q > all_cap + 1e-6:
                    continue  # (item 4: the resting ones and this one would pass the total)
                rest_cash += cash_q
                pct_txt = (f"{c.floor_bid_pct:g}% of bankroll if filled" if share == inf else
                           f"{cash_q:,.0f} if filled (all of them at most {c.floor_all_fill_pct:g}% of bankroll)")
                out.append(Intent(strategy=f"floor:{'b' if side == 'bid' else 'a'}{px:.3f}", market_id=ms.market_id,
                                  exchange_id=ms.exchange_id, fv=ms.fv.fv, fv_detail=ms.fv.as_dict(), book=book_summary(ms.book),
                                  kind="quote", side=side, price=px, qty=q, ttl_s=0.0, priority=PRIORITY_QUOTE + 1,
                                  sizing={"floor": {"cash": round(cash_q, 2)}},
                                  reason=(f"floor bid (10-04 add-on T1): {'YES' if side == 'bid' else 'NO'} at "
                                          f"{px if side == 'bid' else 1.0 - px:.3f}, {pct_txt}; "
                                          f"floor stock {used:,.0f} of {bank * c.floor_total_pct / 100.0:,.0f}")))
                new_left -= 1
        self._floor_state = {"markets": n_mk, "resting": n_rest + n_frozen,
                             "stock": round(used, 2) if used != float("inf") else None,
                             "cap": round(bank * c.floor_total_pct / 100.0, 2), "stop": stop, "frozen": frozen,
                             "kept_frozen": n_frozen,  # (resting ones the unfrozen rule would cancel)
                             "unblocked": n_unblocked,  # (item 8: cancelled this loop for an entry's admission)
                             "new_this_loop": (0 if frozen else max(0, int(c.floor_per_loop))) - new_left,
                             "wanted": n_want, "bid_cash": round(bid_cash, 2),
                             "all_fill": round(rest_cash, 2),
                             "all_fill_cap": None if all_cap == inf else round(all_cap, 2),
                             "resize_waiting": (len(resize) if frozen else
                                                max(0, len(resize) - max(0, int(c.floor_resize_per_loop))))}
        return out

    def _touch_far(self, now: float) -> dict[str, float]:
        """The touch ladder's levels far from the best price: order id -> since (kv 'touch_far', kept across restarts)."""
        far = self.__dict__.get("_touch_far_st")
        if far is None:
            try:
                row = self.store.one("SELECT value FROM kv WHERE key='touch_far'")
                far = {str(k): float(v) for k, v in (json.loads(row["value"]) if row and row["value"] else {}).items()}
            except Exception:  # noqa: BLE001 - lost: the hour restarts (later cancels, never earlier)
                far = {}
            self._touch_far_st = far
        return far

    def _touch_far_save(self, far: dict[str, float], now: float) -> None:
        try:
            self.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('touch_far', ?, ?)",
                               (json.dumps(far), now))
        except Exception as e:  # noqa: BLE001 - kept in memory
            log.warning("touch far state: %s", e)

    def kalshi_pause(self, states: dict[str, MarketState], now: float) -> set[str]:
        """10-03 afternoon item 5: when Kalshi's price in a race moves catcher.kalshi_move_pts+ within an hour (fv_log:
        the Kalshi mid, the price in force at the window's start included - the log keeps changes only), the fast book's
        orders in every market of that race are cancelled for kalshi_pause_s (alerted: 'kalshi move'); the same move
        does not pause the race again (a new trigger needs an hour since the last). -> the exchanges paused now.
        State in kv 'kalshi_pause'. Read every loop (two light queries); off while kalshi_move_pts is 0."""
        c = self.cfg.catcher
        if not c.kalshi_move_pts:
            return set()
        t0 = now - 3600.0
        val = "COALESCE((kalshi_bid + kalshi_ask) / 2.0, fv)"
        lo_hi: dict[str, list[float]] = {}
        try:
            for r in self.store.query(f"SELECT market_id, MIN({val}) lo, MAX({val}) hi FROM fv_log WHERE ts > ? AND fv IS "
                                      f"NOT NULL GROUP BY market_id", (t0,)):
                lo_hi[str(r["market_id"])] = [float(r["lo"]), float(r["hi"])]
            if lo_hi:
                ph = ",".join("?" * len(lo_hi))
                vf = "COALESCE((f.kalshi_bid + f.kalshi_ask) / 2.0, f.fv)"
                for r in self.store.query(f"SELECT f.market_id, {vf} v FROM fv_log f JOIN (SELECT market_id, MAX(ts) t FROM fv_log WHERE ts <= ? AND "
                                          f"market_id IN ({ph}) GROUP BY market_id) l ON l.market_id=f.market_id AND "
                                          f"l.t=f.ts", (t0, *lo_hi)):
                    if r["v"] is not None:
                        x = lo_hi[str(r["market_id"])]
                        x[0], x[1] = min(x[0], float(r["v"])), max(x[1], float(r["v"]))
            row = self.store.one("SELECT value FROM kv WHERE key='kalshi_pause'")
            st = json.loads(row["value"]) if row and row["value"] else {}
        except Exception as e:  # noqa: BLE001 - no reading: no new pause (the ones in force stay)
            log.warning("kalshi pause: %s", e)
            st = self.__dict__.get("_kpause_st") or {}
            lo_hi = {}
        race_of = {ms.market_id: (ms.race_key or f"m:{ms.market_id}") for ms in states.values()}
        changed = False
        for mid, (lo, hi) in lo_hi.items():
            if hi - lo < c.kalshi_move_pts / 100.0 - 1e-9 or mid not in race_of:
                continue
            race = race_of[mid]
            p = st.get(race) or {}
            if now - float(p.get("at") or 0.0) < 3600.0:
                continue  # this move paused the race already
            st[race] = {"at": now, "until": now + c.kalshi_pause_s, "market": mid, "move": round(100 * (hi - lo), 1)}
            changed = True
            self.store.log("WARN", f"kalshi move: {race} - market {mid} moved {100 * (hi - lo):.1f} pts on Kalshi within the "
                                   f"hour ({lo:.3f}-{hi:.3f}): fast-book orders in the race cancelled for "
                                   f"{c.kalshi_pause_s / 60:.0f} min", race=race, market=mid)
        if changed:
            st = {k: v for k, v in st.items() if now - float(v.get("at") or 0.0) < 7200.0}
            self.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('kalshi_pause', ?, ?)",
                               (json.dumps(st), now))
        self._kpause_st = st
        live = {k for k, v in st.items() if float(v.get("until") or 0.0) > now}
        self._kpause_hb = {k: round(float(v["until"])) for k, v in st.items() if k in live}
        return {ms.exchange_id for ms in states.values() if (ms.race_key or f"m:{ms.market_id}") in live}

    def news_series(self, states: dict[str, MarketState], now: float) -> dict[str, list[tuple[float, float, float | None]]]:
        """10-03 night item 6: each market's Kalshi price over the last news_window_s + news_hold_s (fv_log: the mid of
        Kalshi's bid and ask, else FV; the value in force at the window's start included) plus this loop's quote, as
        (ts, mid, spread) in time order."""
        c = self.cfg.catcher
        cache = self.__dict__.get("_news_series_c")
        if cache is not None and cache[0] == now:  # (10-05 item 6: the mid catcher reads it in the same loop)
            return cache[1]
        t0 = now - c.news_window_s - c.news_hold_s - 60.0
        out: dict[str, list[tuple[float, float, float | None]]] = defaultdict(list)

        def row(r) -> tuple[float, float, float | None] | None:
            kb, ka, f = r["kalshi_bid"], r["kalshi_ask"], r["fv"]
            if kb is not None and ka is not None:
                return float(r["ts"]), (float(kb) + float(ka)) / 2.0, float(ka) - float(kb)
            return (float(r["ts"]), float(f), None) if f is not None else None

        try:
            for r in self.store.query("SELECT f.* FROM fv_log f JOIN (SELECT market_id, MAX(ts) t FROM fv_log WHERE ts <= ? "
                                      "GROUP BY market_id) l ON l.market_id=f.market_id AND l.t=f.ts", (t0,)):
                x = row(r)
                if x is not None:
                    out[str(r["market_id"])].append(x)
            for r in self.store.query("SELECT market_id, ts, kalshi_bid, kalshi_ask, fv FROM fv_log WHERE ts > ? ORDER BY ts",
                                      (t0,)):
                x = row(r)
                if x is not None:
                    out[str(r["market_id"])].append(x)
        except Exception as e:  # noqa: BLE001 - no reading: no new event (those in force stay)
            log.warning("news series: %s", e)
            return {}
        for ms in states.values():  # this loop's quote, newest
            f = ms.fv
            if f.bid is not None and f.ask is not None:
                out[ms.market_id].append((now, (float(f.bid) + float(f.ask)) / 2.0, float(f.ask) - float(f.bid)))
            elif f.fv is not None:
                out[ms.market_id].append((now, float(f.fv), None))
        self._news_series_c = (now, dict(out))
        return dict(out)

    @staticmethod
    def kalshi_now(ms: MarketState) -> float | None:
        f = ms.fv
        if f.bid is not None and f.ask is not None:
            return (float(f.bid) + float(f.ask)) / 2.0
        return None if f.fv is None else float(f.fv)

    def news_book(self, states: dict[str, MarketState], now: float) -> dict[tuple[str, str], dict]:
        """10-03 night item 6: the news takes' own stock - their fills (fill_edges 'news:take...') matched first-in first-out
        by their closes' fills ('news:exit' / 'news:close' / 'news:fast'), capped at the shares held (the oldest first):
        {(exchange, 'YES'/'NO'): {total, cost, oldest, realized}}. Once a loop."""
        cache = self.__dict__.get("_news_book_c")
        if cache is not None and cache[0] == now:
            return cache[1]
        lots: dict[tuple[str, str], list[list]] = defaultdict(list)
        real: dict[tuple[str, str], float] = defaultdict(float)
        tk_left: dict[str, float] = defaultdict(float)  # (10-03 late item 3: per take - its fills within a second - what
        tk_real: dict[str, float] = defaultdict(float)  #  is still open and what its closes realized)
        try:
            rows = self.store.query("SELECT ts, exchange_id, side, price, qty, rule FROM fill_edges WHERE rule LIKE 'news:%' "
                                    "ORDER BY ts")
        except Exception as e:  # noqa: BLE001
            log.warning("news book: %s", e)
            rows = []
        for r in rows:
            tag = (str(r["rule"]).split(":") + ["", ""])[1].split(" ")[0]
            buy = str(r["side"]) == "buy"
            px, q, ts, ex = float(r["price"]), float(r["qty"] or 0.0), float(r["ts"]), str(r["exchange_id"])
            if tag.startswith("take"):
                k = (ex, "YES" if buy else "NO")  # a YES bought: YES stock; a YES sold: NO stock
                tid = f"{ex}:{int(ts)}"
                lots[k].append([ts, q, px if buy else 1.0 - px, tid])
                tk_left[tid] += q
                continue
            k = (ex, "NO" if buy else "YES")  # a close: YES sold closes YES stock, YES bought closes NO stock
            cpx = (1.0 - px) if buy else px
            left = q
            for lot in lots[k]:
                if left <= 1e-9:
                    break
                take = min(lot[1], left)
                real[k] += take * (cpx - lot[2])
                tk_real[lot[3]] += take * (cpx - lot[2])
                tk_left[lot[3]] -= take
                lot[1] -= take
                left -= take
            lots[k] = [x for x in lots[k] if x[1] > 1e-9]
        closed = [t for t, v in tk_left.items() if v <= 1e-6]
        self._news_proof = {"takes": len(tk_left), "closed": len(closed), "realized": round(sum(tk_real[t] for t in closed), 2)}
        by_ex = {ms.exchange_id: ms for ms in states.values()}
        out: dict[tuple[str, str], dict] = {}
        for k, ls in lots.items():
            ex, sd = k
            ms = by_ex.get(ex)
            pos = float(ms.position) if ms is not None else 0.0
            held = max(0.0, pos if sd == "YES" else -pos)
            over = max(0.0, sum(x[1] for x in ls) - held)
            for x in ls:
                if over <= 1e-9:
                    break
                tk = min(x[1], over)
                x[1] -= tk
                over -= tk
            ls = [x for x in ls if x[1] > 1e-9]
            if ls or real.get(k):
                out[k] = {"total": sum(x[1] for x in ls), "cost": sum(x[1] * x[2] for x in ls),
                          "oldest": min((x[0] for x in ls), default=None), "realized": real.get(k, 0.0)}
        self._news_book_c = (now, out)
        return out

    def news(self, states: dict[str, MarketState], bankroll: float, cash: float, now: float) -> list[Intent]:
        """10-03 night item 6: go toward Kalshi moves (sigcup/news.py; replaces the 30-minute pause). Per market: a move
        (news.detect over Engine.news_series) starts an event, kept in kv 'news' (a new one in the same direction needs
        another news_move_pts) and alerted ('news: ...'); while it is in force (until the platform's mid is within
        news_converge_pts of Kalshi now, at most news_active_h) our orders on its wrong side are cancelled (and none placed
        there: Engine._news_guard, applied at the end of the plan), and the others' resting orders news_edge_pts+ better
        than Kalshi now on the side of the move are taken (news:take), one take a minute a market, within news_race_pct of
        bankroll a race and news_total_pct in all (the takes' stock at cost, Engine.news_book). Their stock rests one close
        at Kalshi now -/+ news_exit_off_pts (news:exit), closes at the best quote at or above cost once the platform's mid
        is within news_converge_pts of Kalshi (news:close), and after news_fast_after_h one tick inside the best opposite
        quote at or above cost (news:fast). Tripwire: its stock over a cap -> halt (the day's pause), alerted."""
        from . import news as nw

        c = self.cfg.catcher
        self._news_guard = {}
        if not c.news_on or self.cfg.is_election_night:
            return []
        st = self.__dict__.get("_news_st")
        if st is None:
            try:
                row = self.store.one("SELECT value FROM kv WHERE key='news'")
                st = json.loads(row["value"]) if row and row["value"] else {}
            except Exception:  # noqa: BLE001
                st = {}
            self._news_st = st
        bank = max(0.0, bankroll)
        move, gap, edge = c.news_move_pts / 100.0, c.news_gap_pts / 100.0, c.news_edge_pts / 100.0
        series = self.news_series(states, now)
        book = self.news_book(states, now)
        out: list[Intent] = []
        changed = False
        race_of = {ms.market_id: (ms.race_key or f"m:{ms.market_id}") for ms in states.values()}
        # the caps: the takes' stock at cost, per race and in all
        cost_race: dict[str, float] = defaultdict(float)
        for (ex, _sd), d in book.items():
            ms = next((m for m in states.values() if m.exchange_id == ex), None)
            if ms is not None:
                cost_race[race_of[ms.market_id]] += float(d["cost"])
        tot = sum(cost_race.values())
        # 10-03 late decision item 3: the smaller caps until news_proof_takes takes have closed with a positive total
        proof = self.__dict__.get("_news_proof") or {}
        proven = int(proof.get("closed") or 0) >= c.news_proof_takes and float(proof.get("realized") or 0.0) > 0
        r_pct = c.news_race_pct if (proven or not c.news_race_pct_new) else c.news_race_pct_new
        t_pct = c.news_total_pct if (proven or not c.news_total_pct_new) else c.news_total_pct_new
        race_cap, tot_cap = bank * r_pct / 100.0, bank * t_pct / 100.0
        over = [f"{r} {v:,.0f} over {r_pct:g}%" for r, v in cost_race.items() if v > race_cap * 1.02 + 25.0]
        if tot > tot_cap * 1.02 + 25.0:
            over.append(f"in all {tot:,.0f} over {t_pct:g}%")
        if over:  # tripwire: halt, alerted
            why = "news tripwire: the takes' stock " + "; ".join(over[:3])
            self.store.log("WARN", why + " (night item 6) - halted")
            self.risk.pause_today(why, now, self.mode)
            return []
        last_take = self.__dict__.setdefault("_news_take_at", {})
        for ms in states.values():
            mid_k, ex = ms.market_id, ms.exchange_id
            k_now = self.kalshi_now(ms)
            ev = nw.detect(series.get(mid_k) or [], now, move=move, hold_s=c.news_hold_s, window_s=c.news_window_s,
                           spread_max=c.news_spread_pts / 100.0, market_id=mid_k, exchange_id=ex, race=race_of[mid_k])
            s = st.get(mid_k)
            # (a new event: none before, the other direction, another news_move_pts beyond the last, or the last older than
            # its window - the same move does not start a second event once one ended)
            if ev is not None and ms.status == "open" and (
                    s is None or int(s.get("dir") or 0) != ev.direction
                    or abs(ev.price - float(s.get("price") or 0.0)) >= move - 1e-9
                    or now - float(s.get("at") or 0.0) > c.news_window_s + c.news_hold_s):
                s = {"dir": ev.direction, "price": round(ev.price, 4), "ref": round(ev.ref, 4), "at": now, "race": ev.race,
                     "exchange": ex, "spread": None if ev.spread is None else round(ev.spread, 4), "active": True,
                     "takes": 0.0, "take_cash": 0.0, "cancels": 0}
                st[mid_k], changed = s, True
                self.store.log("WARN", f"news: {ev.race} {ex} Kalshi {ev.ref:.3f} -> {ev.price:.3f} ({ev.move * 100:+.1f} pts "
                                       f"within the hour, held {c.news_hold_s / 60:.0f} min, spread "
                                       f"{(ev.spread or 0) * 100:.1f} pts): our wrong-side orders cancelled, takes "
                                       f"{c.news_edge_pts:g}+ pts better than Kalshi (night item 6)",
                               market=mid_k, exchange=ex, race=ev.race, dir=ev.direction, price=round(ev.price, 4))
            s = st.get(mid_k)
            if not s or not s.get("active"):
                continue
            o = ms.others
            pm = (o.best_bid + o.best_ask) / 2.0 if (o is not None and o.best_bid is not None and o.best_ask is not None) else None
            if now - float(s.get("at") or 0.0) > c.news_active_h * 3600.0 or (
                    k_now is not None and nw.converged(pm, k_now, c.news_converge_pts / 100.0)):
                s.update(active=False, ended=now, ended_why="converged" if now - float(s.get("at") or 0.0) <= c.news_active_h * 3600.0 else "6 h")
                changed = True
                continue
            if k_now is None or ms.status != "open":
                continue
            d = int(s["dir"])
            self._news_guard[ex] = (d, k_now, gap)
            wrong = nw.wrong_side([od for od in ms.open_orders if od.open], d, k_now, gap)
            if wrong:
                out.append(Intent(strategy="risk:news", market_id=mid_k, exchange_id=ex, fv=ms.fv.fv, kind="cancel",
                                  cancel_order_ids=[od.order_id for od in wrong], priority=PRIORITY_URGENT_CANCEL,
                                  reason=f"Kalshi {'rose' if d > 0 else 'fell'} to {k_now:.3f}: our "
                                         f"{'offers under' if d > 0 else 'bids over'} {k_now - gap if d > 0 else k_now + gap:.3f} "
                                         "go (night item 6)"))
                s["cancels"] = int(s.get("cancels") or 0) + len(wrong)
                changed = True
            if o is None or now - float(last_take.get(ex, 0.0)) < 60.0:
                continue
            if c.news_takes_off:  # 10-06 19:5x (deploy 198): no take; the guard above and the book's closes below go on
                s["takes_off"] = int(s.get("takes_off") or 0) + 1
                continue
            room = min(race_cap - cost_race.get(race_of[mid_k], 0.0), tot_cap - tot, max(0.0, cash),
                       float(self.__dict__.get("_one_order", cash) or cash))
            if room < 25.0:
                continue
            tk = nw.takes(o.asks if d > 0 else o.bids, d, k_now, edge, room, max(1, int(self.cfg.risk.min_order_qty)))
            if tk is None:
                continue
            lim, q, spent = tk
            out.append(Intent(strategy="news:take", market_id=mid_k, exchange_id=ex, fv=ms.fv.fv, fv_detail=ms.fv.as_dict(),
                              book=book_summary(ms.book), kind="take", side="bid" if d > 0 else "ask", price=lim, qty=q,
                              ttl_s=self.cfg.taker.ioc_ttl_s, priority=PRIORITY_TAKE,
                              reason=f"news take (night item 6): Kalshi {'rose' if d > 0 else 'fell'} to {k_now:.3f} - "
                                     f"{q:,} {'YES bought at' if d > 0 else 'YES sold at'} {lim:.3f} or better "
                                     f"({c.news_edge_pts:g}+ pts better), {spent:,.0f} of the {room:,.0f} the caps leave"))
            last_take[ex] = now
            cost_race[race_of[mid_k]] += spent
            tot += spent
            s["takes"] = float(s.get("takes") or 0.0) + q
            s["take_cash"] = round(float(s.get("take_cash") or 0.0) + spent, 2)
            changed = True
        # the takes' stock: its one close
        by_ex = {ms.exchange_id: ms for ms in states.values()}
        min_q = max(1, int(self.cfg.risk.min_order_qty))
        for (ex, sd), dd in book.items():
            ms = by_ex.get(ex)
            q = int(dd["total"] + 1e-6)
            if ms is None or q < min_q or ms.status != "open":
                continue
            long_yes = sd == "YES"
            k_now = self.kalshi_now(ms)
            o = ms.others
            cost = float(dd["cost"]) / max(float(dd["total"]), 1e-9)
            mine = [od for od in ms.open_orders if od.open and (m := ms.quote_meta.get(od.order_id)) is not None
                    and m.strategy.startswith(("news:exit", "news:fast"))]
            pm = (o.best_bid + o.best_ask) / 2.0 if (o is not None and o.best_bid is not None and o.best_ask is not None) else None
            want = None
            if k_now is not None and nw.converged(pm, k_now, c.news_converge_pts / 100.0) and o is not None:
                top = (o.bids[0] if o.bids else None) if long_yes else (o.asks[0] if o.asks else None)
                if top is not None and ((top.price >= cost - 1e-9) if long_yes else (1.0 - top.price >= cost - 1e-9)):
                    qq = int(min(q, top.quantity) + 1e-6)
                    if qq >= min_q and now - float(last_take.get("c:" + ex, 0.0)) >= 60.0:
                        out.append(Intent(strategy="news:close", market_id=ms.market_id, exchange_id=ex, fv=ms.fv.fv,
                                          kind="take", side="ask" if long_yes else "bid", price=round(top.price, 3), qty=qq,
                                          ttl_s=self.cfg.taker.ioc_ttl_s, priority=PRIORITY_TAKE,
                                          cancel_order_ids=[od.order_id for od in mine],
                                          reason=f"news close (night item 6): the platform's mid {pm:.3f} within "
                                                 f"{c.news_converge_pts:g} pt of Kalshi {k_now:.3f} - {qq:,} at the best "
                                                 f"{'bid' if long_yes else 'ask'} {top.price:.3f}, at or above cost {cost:.4f}"))
                        last_take["c:" + ex] = now
                        continue
            if dd.get("oldest") is not None and now - float(dd["oldest"]) >= c.news_fast_after_h * 3600.0 and o is not None \
                    and o.best_bid is not None and o.best_ask is not None:
                px = round(o.best_ask - TICK, 3) if long_yes else round(o.best_bid + TICK, 3)
                ok = (px > o.best_bid + 1e-9 and px >= cost - 1e-9) if long_yes else (px < o.best_ask - 1e-9 and 1.0 - px >= cost - 1e-9)
                if ok:
                    want = ("news:fast", px, f"news stock {c.news_fast_after_h:g} h old: the fast exit, one tick inside the "
                                             f"best {'ask' if long_yes else 'bid'}, at or above cost {cost:.4f}")
            if want is None and k_now is not None:
                px = nw.exit_price(long_yes, k_now, c.news_exit_off_pts / 100.0)
                if o is not None:  # never crossing the book
                    if long_yes and o.best_bid is not None and px <= o.best_bid + 1e-9:
                        px = round(o.best_bid + TICK, 3)
                    elif not long_yes and o.best_ask is not None and px >= o.best_ask - 1e-9:
                        px = round(o.best_ask - TICK, 3)
                want = ("news:exit", px, f"news stock's close at Kalshi {k_now:.3f} {'-' if long_yes else '+'} "
                                         f"{c.news_exit_off_pts:g} pt")
            if want is None:
                continue
            keep = next((od for od in mine if od.yes_price is not None and abs(od.yes_price - want[1]) < 1e-9
                         and abs(od.quantity - q) < 1 and ms.quote_meta[od.order_id].strategy == want[0]), None)
            if keep is not None:
                continue
            out.append(Intent(strategy=want[0], market_id=ms.market_id, exchange_id=ex, fv=ms.fv.fv, fv_detail=ms.fv.as_dict(),
                              book=book_summary(ms.book), kind="quote", side="ask" if long_yes else "bid", price=want[1],
                              qty=q, ttl_s=self.cfg.catcher.ttl_s, priority=PRIORITY_QUOTE - 1,
                              cancel_order_ids=[od.order_id for od in mine], reason=want[2] + " (night item 6)"))
        if changed:
            st = {k: v for k, v in st.items() if now - float(v.get("at") or 0.0) < 7 * 86400.0}
            self._news_st = st
            try:
                self.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('news', ?, ?)",
                                   (json.dumps(st), now))
            except Exception as e:  # noqa: BLE001 - kept in memory
                log.warning("news state: %s", e)
        self._news_hb = {"active": sorted(k for k, v in st.items() if v.get("active")), "takes_off": bool(c.news_takes_off),
                         "stock_cost": round(tot, 2), "races": {r: round(v, 2) for r, v in cost_race.items() if v},
                         "caps_pct": [r_pct, t_pct], "proof": proof}
        return out

    # ------------------------------------------------------------------ 10-05 orders item 6: the mid catcher
    def mid_state(self) -> dict:
        """The mid catcher's state (kv 'mid'): start, ended, stopped, each market's centre and the centres' log, the
        Kalshi-move pulls in force and their log, the levels the 3-pt rule leaves off."""
        st = self.__dict__.get("_mid_st")
        if st is None:
            try:
                row = self.store.one("SELECT value FROM kv WHERE key='mid'")
                st = json.loads(row["value"]) if row and row["value"] else {}
            except Exception:  # noqa: BLE001
                st = {}
            self._mid_st = st
        return st

    def _mid_save(self, st: dict, now: float) -> None:
        try:
            self.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('mid', ?, ?)", (json.dumps(st), now))
        except Exception as e:  # noqa: BLE001 - kept in memory
            log.warning("mid catcher state: %s", e)

    def mid_median(self, ex: str, now: float) -> tuple[float, int] | None:
        """The market's own median mid over the last catcher.mid_centre_hours: the stored tops of its book (t_book_top, a
        row at each change: best bid and best offer), the mid in force at each minute of the window. -> (median,
        minutes with a two-sided book), None with fewer than 30 such minutes."""
        c = self.cfg.catcher
        t0 = now - c.mid_centre_hours * 3600.0
        try:
            first = self.store.one("SELECT ts, best_bid, best_ask FROM t_book_top WHERE exchange_id=? AND ts <= ? AND best_bid IS "
                                   "NOT NULL AND best_ask IS NOT NULL ORDER BY ts DESC LIMIT 1", (ex, t0))
            rows = self.store.query("SELECT ts, best_bid, best_ask FROM t_book_top WHERE exchange_id=? AND ts > ? AND ts <= ? "
                                    "ORDER BY ts", (ex, t0, now))
        except Exception as e:  # noqa: BLE001 - no stored tops: no centre
            log.warning("mid centre %s: %s", ex, e)
            return None
        series = ([first] if first is not None else []) + list(rows)
        vals: list[float] = []
        i, cur = 0, None
        t = t0 + 60.0
        while t <= now + 1e-6:
            while i < len(series) and float(series[i]["ts"]) <= t:
                r = series[i]
                cur = ((float(r["best_bid"]) + float(r["best_ask"])) / 2.0
                       if (r["best_bid"] is not None and r["best_ask"] is not None) else None)
                i += 1
            if cur is not None:
                vals.append(cur)
            t += 60.0
        if len(vals) < 30:
            return None
        vals.sort()
        n = len(vals)
        med = vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2.0
        return med, n

    def mid_centres(self, markets: list[str], st: dict, now: float, who: str = "mid catcher", keep: int = 300,
                    dedup: bool = False) -> tuple[dict[str, float], bool]:
        """Item 6a: each market's centre - its own median mid over the last 6 hours, recomputed every
        catcher.mid_centre_every_s (kv 'mid': 'centres' {exchange: {c, at, n}}, 'centre_log' {exchange: [[ts, c], ...]} -
        a lot's exit is the centre in force when it filled). -> ({exchange: centre}, changed)."""
        c = self.cfg.catcher
        cen: dict = st.setdefault("centres", {})
        clog: dict = st.setdefault("centre_log", {})
        changed = False
        for ex in markets:
            cur = cen.get(ex)
            if cur is not None and 0 <= now - float(cur.get("at") or 0.0) < c.mid_centre_every_s:
                continue
            m = self.mid_median(ex, now)
            if m is None:
                if cur is None and self.__dict__.setdefault("_mid_nocentre", {}).get((who, ex)) is None:
                    self._mid_nocentre[(who, ex)] = now
                    self.store.log("INFO", f"{who}: {ex} has no centre yet (under 30 minutes of a two-sided book in the last "
                                           f"{c.mid_centre_hours:g} h) - no orders there", exchange=ex)
                continue
            old = None if cur is None else float(cur["c"])
            cen[ex] = {"c": round(m[0], 5), "at": now, "n": m[1]}
            lg = clog.setdefault(ex, [])
            if not (dedup and lg and abs(float(lg[-1][1]) - round(m[0], 5)) < 1e-9):  # (coverage keeps a change only)
                lg.append([now, round(m[0], 5)])
            del lg[:-keep]
            changed = True
            if old is None or abs(old - m[0]) >= TICK - 1e-9:
                self.store.log("INFO", f"{who} centre: {ex} {m[0]:.4f}" + (f" (was {old:.4f})" if old is not None else "")
                               + f" - its median mid over {c.mid_centre_hours:g} h ({m[1]} minutes)", exchange=ex,
                               centre=round(m[0], 5))
        return {ex: float(v["c"]) for ex, v in cen.items() if ex in markets}, changed

    @staticmethod
    def _mid_centre_at(clog: list, ts: float, default: float | None) -> float | None:
        """The centre in force at ts (the last one computed at or before it; the first one for a fill before any)."""
        out = None
        for t_c, c_c in clog or []:
            if float(t_c) <= ts + 1.0:
                out = float(c_c)
            else:
                break
        if out is None and clog:
            out = float(clog[0][1])
        return out if out is not None else default

    def mid_book(self, states: dict[str, MarketState], now: float) -> dict:
        """Item 6c: the mid catcher's own book from its fills (fill_edges: 'mid:e*' entries, 'mid:x*' exits), in time
        order. A fill that buys YES first closes the play's NO stock in that market and one that sells YES its YES stock
        (the platform nets them the same way) - an exit's fill the lots whose exit is its price first, then first in,
        first out; what is left of an entry opens a lot on its side (a YES bought at its price; a YES sold = NO at 1 - its
        price) whose exit is the centre in force when it filled (the YES price on the grid: rounded up for YES held,
        down for NO held). The stock is then capped at the shares of that contract held now, the oldest leaving first
        (closed by another order: not in the play's realized). -> {"stock": {(exchange, 'YES'|'NO'): {total, cost, oldest,
        by_exit: {YES price: shares}}}, "q": {exchange: YES shares - NO shares}, "realized", "realized_ex", "entries",
        "exits" (fills), "levels": {exchange: {entry tag: shares filled}}}. Once a loop; empty while catcher.mid_on is off."""
        cache = self.__dict__.get("_mid_book_c")
        if cache is not None and cache[0] == now:
            return cache[1]
        lots: dict[tuple[str, str], list[list[float]]] = defaultdict(list)  # [ts, shares, cost a share, exit (YES price)]
        real: dict[str, float] = defaultdict(float)
        lvl: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
        n_e = n_x = 0
        rows: list = []
        st = self.mid_state() if self.cfg.catcher.mid_on else {}
        clog = st.get("centre_log") or {}
        cen = st.get("centres") or {}
        if self.cfg.catcher.mid_on:
            try:
                rows = self.store.query("SELECT ts, exchange_id, side, price, qty, rule FROM fill_edges WHERE rule LIKE 'mid:%' "
                                        "ORDER BY ts")
            except Exception as e:  # noqa: BLE001 - no reading: no stock of its own this loop (the generic closes cover it)
                log.warning("mid book: %s", e)
                rows = []
        for r in rows:
            name = (str(r["rule"]).split(":") + ["", ""])[1].split(" ")[0]
            tag = name[:1]  # 'e' an entry, 'x' an exit
            buy = str(r["side"]) == "buy"
            px, q, ts, ex = float(r["price"]), float(r["qty"] or 0.0), float(r["ts"]), str(r["exchange_id"])
            if q <= 0 or tag not in ("e", "x"):
                continue
            n_e += tag == "e"
            n_x += tag == "x"
            if tag == "e":
                lvl[ex][name.split("@")[0]] += q
            k_close = (ex, "NO" if buy else "YES")
            cpx = (1.0 - px) if buy else px  # what a share of the contract it closes fetches
            left = q
            order = lots[k_close]
            if tag == "x":  # (its own lots first: those whose exit is this order's price)
                order = sorted(order, key=lambda x: (abs(x[3] - px) > 1e-9, x[0]))
            for lot in order:
                if left <= 1e-9:
                    break
                take = min(lot[1], left)
                real[ex] += take * (cpx - lot[2])
                lot[1] -= take
                left -= take
            lots[k_close] = [x for x in lots[k_close] if x[1] > 1e-9]
            if left > 1e-9 and tag == "e":
                ce = self._mid_centre_at(clog.get(ex) or [], ts, (cen.get(ex) or {}).get("c"))
                if ce is None:
                    ce = px  # (no centre on record: its own price - never the case once the play has run a loop)
                x_px = round(ask_price(round(ce, 6)) if buy else bid_price(round(ce, 6)), 3)
                lots[(ex, "YES" if buy else "NO")].append([ts, left, px if buy else 1.0 - px, x_px])
        by_ex = {ms.exchange_id: ms for ms in states.values()}
        stock: dict[tuple[str, str], dict] = {}
        qn: dict[str, float] = defaultdict(float)
        for k, ls in lots.items():
            ex, sd = k
            ms = by_ex.get(ex)
            pos = float(ms.position) if ms is not None else 0.0
            held = max(0.0, pos if sd == "YES" else -pos)
            over = max(0.0, sum(x[1] for x in ls) - held)
            for x in ls:
                if over <= 1e-9:
                    break
                tk = min(x[1], over)
                x[1] -= tk
                over -= tk
            ls = [x for x in ls if x[1] > 1e-9]
            if ls:
                tot = sum(x[1] for x in ls)
                by_exit: dict[float, float] = defaultdict(float)
                for x in ls:
                    by_exit[round(x[3], 3)] += x[1]
                stock[k] = {"total": tot, "cost": sum(x[1] * x[2] for x in ls), "oldest": min(x[0] for x in ls),
                            "by_exit": dict(by_exit)}
                qn[ex] += tot if sd == "YES" else -tot
        out = {"stock": stock, "q": dict(qn), "realized": sum(real.values()), "realized_ex": dict(real), "entries": n_e,
               "exits": n_x, "levels": {ex: dict(v) for ex, v in lvl.items()}}
        self._mid_book_c = (now, out)
        return out

    def other_lots(self, ex: str, side: str, own: tuple) -> tuple[float, float | None]:
        """10-07 A37a: (shares, average entry price a share) of the open lots on `side` in a market that do NOT belong
        to the play whose origins start with `own` (the lot ledger); (0, None) without a reading."""
        from . import ledger

        try:
            q = c_ = 0.0
            for r in ledger.open_lots(self.store, ex):
                if str(r["side"]) != side or str(r["origin"] or "").startswith(own):
                    continue
                q += float(r["q_now"] or 0.0)
                c_ += ledger.lot_cost(r)
            return (q, c_ / q) if q > 1e-9 else (0.0, None)
        except Exception:  # noqa: BLE001 - no ledger: no guard
            return (0.0, None)

    def other_cost(self, ex: str, side: str, own: tuple, default: float | None = None) -> float | None:
        """10-05 11:15 orders items 7d / 8c: the average entry price (a share of that side) of the open lots in a market
        that do NOT belong to the play whose origins start with `own` - what closing that stock must fetch to be at
        cost or better. From the lot ledger; `default` (the position's average) when the ledger has none."""
        from . import ledger

        try:
            q = c_ = 0.0
            for r in ledger.open_lots(self.store, ex):
                if str(r["side"]) != side or str(r["origin"] or "").startswith(own):
                    continue
                q += float(r["q_now"] or 0.0)
                c_ += ledger.lot_cost(r)
            return c_ / q if q > 1e-9 else default
        except Exception:  # noqa: BLE001 - no ledger: the position's average
            return default

    def mid_catcher(self, states: dict[str, MarketState], bankroll: float, cash: float | None, now: float) -> list[Intent]:
        """10-05 orders item 6, the mid catcher (catcher.mid_on; a test of mid_hours from its first loop). In each of
        catcher.mid_markets:
        a. the centre - the market's own median mid over the last 6 hours, recomputed every 30 minutes (Engine.mid_centres);
        b. YES bids mid_levels points under the centre and YES offers as far over it (mid:eb<LL>@<price> / mid:ea<LL>@<price>;
           NO bought where we hold no YES), each mid_level_pct of bankroll in cash, one tick inside the others' book where
           the price would cross it. A level that is not mid_min_kalshi_pts better than Kalshi's price is left off (logged);
           so is every level without a fresh Kalshi price. The markets of mid_no_offers rest no offer (872: the
           strategist's three offers of its stock stand in for them). An order moves only under item 5's rule: within
           mid_hold_ticks ticks of its price and a quarter of its size it stays;
        c. the play's stock (Engine.mid_book) rests each lot's exit at the centre in force when it filled
           (mid:xa@<price> for YES held, mid:xb@<price> for NO held): a new order for stock not yet offered at that price,
           the resting ones untouched; an exit that would cross the others' book rests one tick off it; never past the stock;
        d. the Kalshi-move test (sigcup/news.detect over Engine.news_series: news_move_pts+ within the hour, held
           news_hold_s, Kalshi's spread within news_spread_pts): after a rise the market's offers are off, after a fall its
           bids, until the test no longer holds (each pull logged and kept in kv 'mid');
        e. caps at cost: the play's stock in a market + its entries on a side <= mid_market_pct of bankroll; its stock in
           all + an entry <= mid_total_pct; each order fundable alone from free cash. Tripwire: realized <= -mid_trip_pct
           of bankroll, or realized + its open stock at bid for our size less its cost <= -mid_trip_bid_pct (Kalshi's
           figure of the bankroll) -> its entries stop for good and are cancelled, a WARN to the phone; the exits stay.
        After mid_hours: no entries, the exits stay. Switched off: every order of the play is cancelled and its stock goes
        back to the generic closes."""
        from . import news as nw

        c = self.cfg.catcher
        out: list[Intent] = []

        def mine_of(ms: MarketState) -> list:
            return [od for od in ms.open_orders if od.open and od.yes_price is not None
                    and (m := ms.quote_meta.get(od.order_id)) is not None and m.strategy.startswith("mid:")]

        def cancel(ms: MarketState, orders: list, why: str, urgent: bool = False) -> None:
            if orders:
                out.append(Intent(strategy="mid:cancel", market_id=ms.market_id, exchange_id=ms.exchange_id, fv=ms.fv.fv,
                                  kind="cancel", cancel_order_ids=[od.order_id for od in orders],
                                  priority=PRIORITY_URGENT_CANCEL if urgent else PRIORITY_CANCEL, reason=why))

        if not c.mid_on or self.cfg.is_election_night:
            for ms in states.values():
                cancel(ms, mine_of(ms), "mid catcher off: its orders go, its stock takes the generic closes")
            self._mid_hb = None
            return out
        st = self.mid_state()
        changed = False
        markets = [str(x) for x in (c.mid_markets or [])]
        levels = sorted(float(x) for x in (c.mid_levels or []))
        no_offers = {str(x) for x in (c.mid_no_offers or [])}
        if not st.get("start"):
            st["start"] = now
            changed = True
            self.store.log("INFO", f"mid catcher (10-05 item 6): the {c.mid_hours:g} h test starts in {', '.join(markets)} - bids "
                                   f"{' and '.join(f'{x:g}' for x in levels)} pts under each market's 6 h median mid and offers "
                                   f"as far over it, {c.mid_level_pct:g}% of bankroll each; a lot's exit at the centre of its fill")
        centres, ch = self.mid_centres(markets, st, now)
        changed = changed or ch
        book = self.mid_book(states, now)
        stock = book["stock"]
        bank = max(0.0, bankroll)
        kb = max(0.0, self.safety_bank(float(self.__dict__.get("_kalshi_bank") or bankroll)))  # (10-05 item 1a)
        by_ex = {ms.exchange_id: ms for ms in states.values()}
        tot_cost = sum(float(d["cost"]) for d in stock.values())
        open_val = sum(self.own_size_value(by_ex.get(ex), sd, float(d["total"])) for (ex, sd), d in stock.items())
        pnl_bid = book["realized"] + open_val - tot_cost
        trip, trip_b = -kb * c.mid_trip_pct / 100.0, -kb * c.mid_trip_bid_pct / 100.0
        if not st.get("stopped") and kb > 0:
            why_t = None
            if c.mid_trip_pct > 0 and book["realized"] <= trip - 1e-9:
                why_t = f"realized {book['realized']:+,.0f} at or under -{c.mid_trip_pct:g}% of bankroll ({trip:,.0f})"
            elif c.mid_trip_bid_pct > 0 and pnl_bid <= trip_b - 1e-9:
                why_t = (f"at bid for our size {pnl_bid:+,.0f} (realized {book['realized']:+,.0f}, open stock {open_val:,.0f} "
                         f"against a cost of {tot_cost:,.0f}) at or under -{c.mid_trip_bid_pct:g}% of bankroll ({trip_b:,.0f})")
            if why_t:
                st["stopped"] = {"at": now, "realized": round(book["realized"], 2), "at_bid": round(pnl_bid, 2), "why": why_t}
                changed = True
                self.store.log("WARN", f"mid catcher tripwire: {why_t} - its entries are stopped and cancelled; its exits stay "
                                       "(10-05 item 6e)", realized=round(book["realized"], 2), at_bid=round(pnl_bid, 2))
        ended = now >= float(st["start"]) + c.mid_hours * 3600.0
        if ended and not st.get("ended"):
            st["ended"] = now
            changed = True
            self.store.log("INFO", f"mid catcher: the {c.mid_hours:g} h test is over - no new entries, its exits stay "
                                   f"(realized {book['realized']:+,.0f}, at bid for our size {pnl_bid:+,.0f})")
        entries_on = not st.get("stopped") and not ended
        series = self.news_series(states, now) if entries_on else {}
        level_cash = bank * c.mid_level_pct / 100.0
        mkt_cap = bank * c.mid_market_pct / 100.0
        tot_cap = bank * c.mid_total_pct / 100.0
        one = max(0.0, float(self.__dict__.get("_one_order", cash if cash is not None else 0.0) or 0.0))
        min_q = max(1, int(self.cfg.risk.min_order_qty))
        hold = max(0, int(c.mid_hold_ticks)) * TICK + 1e-9
        min_k = c.mid_min_kalshi_pts / 100.0
        # (10-05 item 7a: a negative figure = a level is left off only where it is more than that many points WORSE)
        k_rule = (f"not {c.mid_min_kalshi_pts:g} pts better than" if c.mid_min_kalshi_pts >= 0
                  else f"more than {-c.mid_min_kalshi_pts:g} pts worse than")
        pulls: dict = st.setdefault("pulls", {})
        plog: list = st.setdefault("pull_log", [])
        off3: dict = st.setdefault("off3", {})  # (levels the 3-pt rule leaves off now: "exchange:b06" -> since)
        hb_m: dict[str, dict] = {}
        ent_cash = 0.0
        n_rest = {"bid": 0, "ask": 0}
        new_left = max(0, int(c.mid_new_per_loop))  # (new entries this loop; the rest wait for the next ones)
        n_wait = 0
        for ms in states.values():  # an order of the play outside its markets (a market taken off the list) goes
            if ms.exchange_id not in markets:
                cancel(ms, mine_of(ms), "mid catcher: not one of its markets")
        for ex in markets:
            ms = by_ex.get(ex)
            if ms is None:
                continue
            mine = mine_of(ms)
            ents = [od for od in mine if ms.quote_meta[od.order_id].strategy.startswith("mid:e")]
            exits = {"YES": [od for od in mine if ms.quote_meta[od.order_id].strategy.startswith("mid:x") and not od.is_yes_bid],
                     "NO": [od for od in mine if ms.quote_meta[od.order_id].strategy.startswith("mid:x") and od.is_yes_bid]}
            k = self.kalshi_now(ms)
            ce = centres.get(ex)
            o = ms.others
            info: dict = {"centre": None if ce is None else round(ce, 4), "kalshi": None if k is None else round(k, 4),
                          "levels": {}, "pulled": None,
                          "stock": {sd: [round(float(d["total"])), round(float(d["cost"]), 2)] for sd in ("YES", "NO")
                                    if (d := stock.get((ex, sd))) is not None}}
            hb_m[ex] = info
            dc_here = bool(self.cfg.unwind.dead_cash_mid_in) and ex in (self.__dict__.get("_dead_cash") or {})
            if dc_here:
                info["dead_cash"] = True
            # c. the play's stock: each lot's exit at the centre of its fill; a new order for what is not yet offered there
            for sd in ("YES", "NO"):
                have_x = exits[sd]
                if dc_here:  # (10-07 A33, unwind.dead_cash_mid_in: the dead-cash rule's one exit sells this stock)
                    cancel(ms, have_x, "mid catcher: its stock here is in the dead-cash rule (A33) - the rule's one exit sells it")
                    continue
                dd = stock.get((ex, sd))
                long_yes = sd == "YES"
                want_x = {p: int(q + 1e-6) for p, q in ((dd or {}).get("by_exit") or {}).items() if int(q + 1e-6) >= min_q}
                tagged: dict[float, list] = defaultdict(list)
                stray = []
                for od in have_x:
                    try:
                        p_tag = round(float(ms.quote_meta[od.order_id].strategy.split("@")[1]), 3)
                    except (IndexError, ValueError):
                        p_tag = None
                    (tagged[p_tag] if p_tag in want_x else stray).append(od)
                if ms.status != "open":
                    continue
                cancel(ms, stray, "mid catcher: this stock is gone - its exit goes")
                for p, w in sorted(want_x.items()):
                    px = p
                    if o is not None:  # never crossing the others' book: one tick off it (a better price than the centre)
                        if long_yes and o.best_bid is not None and px <= o.best_bid + 1e-9:
                            px = round(o.best_bid + TICK, 3)
                        elif not long_yes and o.best_ask is not None and px >= o.best_ask - 1e-9:
                            px = round(o.best_ask - TICK, 3)
                    if not (0.005 - 1e-9 <= px <= 0.995 + 1e-9):
                        continue
                    good = [od for od in tagged.get(p, []) if abs(od.yes_price - px) <= hold]
                    gone = [od for od in tagged.get(p, []) if od not in good]
                    covered = sum(od.quantity for od in good)
                    for od in sorted(good, key=lambda d: -d.quantity):  # past the stock: the largest first
                        if covered <= w + 0.5:
                            break
                        gone.append(od)
                        covered -= od.quantity
                    rest = w - int(covered + 1e-6)
                    info.setdefault("exits", {}).setdefault(sd, []).append([p, w, int(covered)])
                    if rest >= min_q:
                        out.append(Intent(strategy=f"mid:x{'a' if long_yes else 'b'}@{p:.3f}", market_id=ms.market_id,
                                          exchange_id=ex, fv=ms.fv.fv, fv_detail=ms.fv.as_dict(), book=book_summary(ms.book),
                                          kind="quote", side="ask" if long_yes else "bid", price=px, qty=rest, ttl_s=0.0,
                                          priority=PRIORITY_QUOTE - 1, cancel_order_ids=[od.order_id for od in gone],
                                          reason=(f"mid catcher exit (10-05 item 6c): {rest:,} {sd} at {p:.3f}, the centre when "
                                                  f"it filled ({w:,} to offer there, {int(covered):,} resting)"
                                                  + (f"; resting at {px:.3f}, one tick off the book" if abs(px - p) > 1e-9 else ""))))
                    else:
                        cancel(ms, gone, "mid catcher: an exit off its price or past its stock")
            if ms.status != "open" or k is None or ce is None or not ms.fv.has_fv or ms.fv.stale:
                cancel(ms, ents, "mid catcher: no fresh Kalshi price or no centre here (or the market is not open)", urgent=True)
                info["off"] = ("no centre" if ce is None else "no Kalshi price") if ms.status == "open" else f"market {ms.status}"
                continue
            # d. the Kalshi-move test: a side is off while a move against it holds
            d_now = 0
            if entries_on:
                ev = nw.detect(series.get(ms.market_id) or [], now, move=c.news_move_pts / 100.0, hold_s=c.news_hold_s,
                               window_s=c.news_window_s, spread_max=c.news_spread_pts / 100.0, market_id=ms.market_id,
                               exchange_id=ex, race=ms.race_key or "")
                d_now = int(ev.direction) if ev is not None else 0
                p_ = pulls.get(ex)
                if d_now and (p_ is None or int(p_.get("dir") or 0) != d_now):
                    if p_ is not None:
                        for rec in plog[::-1]:
                            if rec.get("ex") == ex and rec.get("end") is None:
                                rec["end"] = now
                                break
                    pulls[ex] = {"dir": d_now, "since": now, "price": round(ev.price, 4), "ref": round(ev.ref, 4)}
                    plog.append({"ex": ex, "dir": d_now, "at": now, "price": round(ev.price, 4), "ref": round(ev.ref, 4),
                                 "end": None})
                    del plog[:-200]
                    changed = True
                    self.store.log("INFO", f"mid catcher pull: {ex} Kalshi {'rose' if d_now > 0 else 'fell'} {ev.ref:.3f} -> "
                                           f"{ev.price:.3f} ({ev.move * 100:+.1f} pts within the hour, held "
                                           f"{c.news_hold_s / 60:.0f} min): its {'offers are' if d_now > 0 else 'bids are'} off "
                                           "until the move fades", exchange=ex, dir=d_now, price=round(ev.price, 4))
                elif not d_now and p_ is not None:
                    pulls.pop(ex, None)
                    for rec in plog[::-1]:
                        if rec.get("ex") == ex and rec.get("end") is None:
                            rec["end"] = now
                            break
                    changed = True
                    self.store.log("INFO", f"mid catcher pull over: {ex} - the Kalshi move has faded after "
                                           f"{(now - float(p_.get('since') or now)) / 60.0:.0f} min; its "
                                           f"{'offers' if int(p_.get('dir') or 0) > 0 else 'bids'} return", exchange=ex)
            pulled = "ask" if d_now > 0 else "bid" if d_now < 0 else None
            info["pulled"] = pulled
            # (10-05 item 7a: an entry resting on a level the play no longer has - 12 pts - goes)
            labs_now = {f"{s_}{int(round(x_)):02d}" for x_ in levels for s_ in ("b", "a")}
            cancel(ms, [od for od in ents if ms.quote_meta[od.order_id].strategy[5:8] not in labs_now],
                   "mid catcher: not one of its levels now")
            # b. the entries: each level on each side, nearest the centre first
            s_mkt = sum(float((stock.get((ex, sd_)) or {}).get("cost", 0.0)) for sd_ in ("YES", "NO"))
            for side in ("bid", "ask"):
                room_side = mkt_cap - s_mkt
                for lv_pts in levels:
                    lab = f"{'b' if side == 'bid' else 'a'}{int(round(lv_pts)):02d}"
                    have = [od for od in ents if ms.quote_meta[od.order_id].strategy.startswith(f"mid:e{lab}@")]
                    px = (bid_price(round(ce - lv_pts / 100.0, 6)) if side == "bid"
                          else ask_price(round(ce + lv_pts / 100.0, 6)))
                    if o is not None:  # never crossing the others' book: one tick off it
                        if side == "bid" and o.best_ask is not None and px >= o.best_ask - 1e-9:
                            px = round(o.best_ask - TICK, 3)
                        elif side == "ask" and o.best_bid is not None and px <= o.best_bid + 1e-9:
                            px = round(o.best_bid + TICK, 3)
                    px = round(px, 3)
                    cp = px if side == "bid" else 1.0 - px
                    k3 = f"{ex}:{lab}"
                    by3 = ((side == "bid" and px > k - min_k + 1e-9) or (side == "ask" and px < k + min_k - 1e-9))
                    if entries_on and by3 and k3 not in off3 and not (side == "ask" and ex in no_offers):
                        off3[k3] = now
                        changed = True
                        self.store.log("INFO", f"mid catcher level off: {ex} {'bid' if side == 'bid' else 'offer'} {lv_pts:g} pts "
                                               f"{'under' if side == 'bid' else 'over'} its centre {ce:.4f} = {px:.3f} is "
                                               f"{k_rule} Kalshi {k:.3f}", exchange=ex, lvl=lab)
                    elif not by3 and k3 in off3:
                        off3.pop(k3, None)
                        changed = True
                        self.store.log("INFO", f"mid catcher level back: {ex} {'bid' if side == 'bid' else 'offer'} {lv_pts:g} pts "
                                               f"- {px:.3f} is inside the rule against Kalshi {k:.3f} again",
                                       exchange=ex, lvl=lab)
                    # 10-05 11:15 orders item 7d: an entry whose fill would close stock another play holds here at a loss
                    # (a YES bid where others hold NO that cost more than 1 - the bid; a YES offer under the cost of YES
                    # others hold) is left off, logged once while it lasts
                    loss_close = False
                    if c.mid_close_guard and entries_on:
                        own_net = (float((stock.get((ex, "YES")) or {}).get("total", 0.0))
                                   - float((stock.get((ex, "NO")) or {}).get("total", 0.0)))
                        oth = float(ms.position or 0.0) - own_net
                        if (side == "bid" and oth < -0.5) or (side == "ask" and oth > 0.5):
                            oc = self.other_cost(ex, "NO" if oth < 0 else "YES", ("mid:",),
                                                 float(ms.avg_cost) if ms.avg_cost is not None else None)
                            loss_close = oc is None or ((1.0 - px) if side == "bid" else px) < oc - 1e-9
                            kc = f"{ex}:{lab}"
                            offc = st.setdefault("offc", {})
                            if loss_close and kc not in offc:
                                offc[kc] = now
                                changed = True
                                self.store.log("INFO", f"mid catcher level off: {ex} {'bid' if side == 'bid' else 'offer'} at {px:.3f} "
                                                       f"would close {abs(oth):,.0f} {'NO' if oth < 0 else 'YES'} another play holds "
                                                       f"(cost {oc if oc is None else round(oc, 4)}) at a loss", exchange=ex, lvl=lab)
                            elif not loss_close and kc in offc:
                                offc.pop(kc, None)
                                changed = True
                    why = None
                    if side == "ask" and ex in no_offers:
                        why = "mid catcher: this market's offers are its stock's fixed exits"
                    elif not entries_on:
                        why = "mid catcher: " + ("stopped by its tripwire" if st.get("stopped") else "its test is over")
                    elif side == pulled:
                        why = (f"mid catcher: Kalshi {'rose' if d_now > 0 else 'fell'} {c.news_move_pts:g}+ pts and held - "
                               "this side is off until it fades")
                    elif by3:
                        why = f"mid catcher: {k_rule} Kalshi {k:.3f} - the level is left off"
                    elif loss_close:
                        why = "mid catcher: its fill would close another play's stock here at a loss - the level is left off"
                    elif not (0.005 - 1e-9 <= px <= 0.995 + 1e-9):
                        why = "mid catcher: no price on the grid"
                    room = min(level_cash, room_side, tot_cap - tot_cost, one)
                    q = int(max(0.0, room) / max(cp, 0.005) + 1e-6) if why is None else 0
                    if q < min_q or q * cp < 25.0:
                        cancel(ms, have, why or "mid catcher: no room under its caps", urgent=side == pulled)
                        info["levels"][lab] = "off: " + ("its stock's fixed exits" if (side == "ask" and ex in no_offers)
                                                         else "stopped" if not entries_on else "Kalshi move" if side == pulled
                                                         else "3-pt rule" if by3
                                                         else "would close other stock at a loss" if loss_close else "caps or cash")
                        continue
                    keep = next((od for od in have if abs(od.yes_price - px) <= hold and abs(od.quantity - q) < 0.25 * q
                                 and od.quantity <= 1.1 * q + 0.5), None)
                    if keep is not None:
                        cancel(ms, [od for od in have if od is not keep], "mid catcher: a second order on this level")
                        used = keep.quantity * (keep.yes_price if side == "bid" else 1.0 - keep.yes_price)
                        info["levels"][lab] = [round(keep.yes_price, 3), int(keep.quantity)]
                    else:
                        used = q * cp
                        info["levels"][lab] = [px, q]
                        if new_left <= 0:  # (placed in a later loop; a resting one off its price stays until then)
                            n_wait += 1
                            info.setdefault("waiting", []).append(lab)
                            room_side -= used
                            ent_cash += used
                            continue
                        new_left -= 1
                        out.append(Intent(strategy=f"mid:e{lab}@{px:.3f}", market_id=ms.market_id, exchange_id=ex, fv=ms.fv.fv,
                                          fv_detail=ms.fv.as_dict(), book=book_summary(ms.book), kind="quote", side=side,
                                          price=px, qty=q, ttl_s=0.0, priority=PRIORITY_QUOTE,
                                          cancel_order_ids=[od.order_id for od in have],
                                          reason=(f"mid catcher (10-05 item 6): {'YES bid' if side == 'bid' else 'YES offer (NO bought)'} "
                                                  f"{lv_pts:g} pts {'under' if side == 'bid' else 'over'} its centre {ce:.4f} (the 6 h "
                                                  f"median mid), {q:,} sh = {q * cp:,.0f}; Kalshi {k:.3f}")))
                    room_side -= used
                    ent_cash += used
                    n_rest[side] += 1
        if changed:
            self._mid_save(st, now)
        self._mid_hb = {"start": st.get("start"), "ends": float(st["start"]) + c.mid_hours * 3600.0,
                        "stopped": st.get("stopped"), "ended": st.get("ended"), "markets": hb_m,
                        "stock_cost": round(tot_cost, 2), "stock_at_bid": round(open_val, 2), "at_bid": round(pnl_bid, 2),
                        "entries_cash": round(ent_cash, 2), "entries": dict(n_rest), "waiting": n_wait,
                        "realized": round(book["realized"], 2), "realized_ex": {k_: round(v, 2) for k_, v in book["realized_ex"].items()},
                        "fills": [book["entries"], book["exits"]], "fills_by_level": book["levels"],
                        "pulls": {k_: v for k_, v in pulls.items()}, "pulls_logged": len(plog), "off3": sorted(off3),
                        "trip_lines": [round(trip, 2), round(trip_b, 2)],
                        "caps": [c.mid_level_pct, c.mid_market_pct, c.mid_total_pct]}
        return out

    # ---- 10-05 11:15 orders item 8 (deploy 175): coverage - the shape of research 12's nine cells ------------------------
    def cov_state(self) -> dict:
        """Coverage's state (kv 'cov'): start, stopped, the market list in force and its log, each market's centre and the
        centres' log. 10-08 A49: under the key catcher.cov_state_key ('cov' the first form's)."""
        key = str(self.cfg.catcher.cov_state_key or "cov")
        st = self.__dict__.get("_cov_st")
        if st is None or self.__dict__.get("_cov_st_key") != key:
            try:
                row = self.store.one("SELECT value FROM kv WHERE key=?", (key,))
                st = json.loads(row["value"]) if row and row["value"] else {}
            except Exception:  # noqa: BLE001
                st = {}
            self._cov_st, self._cov_st_key = st, key
        return st

    def _cov_save(self, st: dict, now: float) -> None:
        try:
            self.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES(?, ?, ?)",
                               (str(self.cfg.catcher.cov_state_key or "cov"), json.dumps(st), now))
        except Exception as e:  # noqa: BLE001 - kept in memory
            log.warning("coverage state: %s", e)

    def cov_bursts(self, now: float) -> dict[str, tuple[float, float]]:
        """Item 8a: exchange -> (the most cash - price x shares - printed inside one catcher.cov_burst_s interval over the
        last cov_burst_hours, the time of that interval's last print), from the stored tape (t_trades)."""
        c = self.cfg.catcher
        best: dict[str, tuple[float, float]] = {}
        rows = self.store.query("SELECT exchange_id, ts, price, size FROM t_trades WHERE ts > ? AND ts <= ? "
                                "ORDER BY exchange_id, ts", (now - c.cov_burst_hours * 3600.0, now))
        cur, win, s, j = None, [], 0.0, 0
        for r in rows:
            ex = str(r["exchange_id"])
            if ex != cur:
                cur, win, s, j = ex, [], 0.0, 0
            ts, v = float(r["ts"]), float(r["price"] or 0.0) * float(r["size"] or 0.0)
            win.append((ts, v))
            s += v
            while win[j][0] < ts - c.cov_burst_s:
                s -= win[j][1]
                j += 1
            if s > best.get(ex, (0.0, 0.0))[0]:
                best[ex] = (s, ts)
        return best

    def cov_cash(self, now: float) -> dict[str, tuple[float, float]]:
        """10-08 12:3x orders (A49's kit, A47(a)'s line): exchange -> (its own cash - price x shares - printed in the last
        catcher.cov_list_cash_hours, now) for the markets at or over cov_list_cash_lo, from the stored tape (t_trades); the
        shape of cov_bursts."""
        c = self.cfg.catcher
        rows = self.store.query("SELECT exchange_id, SUM(price * size) v FROM t_trades WHERE ts > ? AND ts <= ? "
                                "GROUP BY exchange_id", (now - float(c.cov_list_cash_hours) * 3600.0, now))
        return {str(r["exchange_id"]): (float(r["v"] or 0.0), now) for r in rows
                if float(r["v"] or 0.0) >= float(c.cov_list_cash_lo) - 1e-6}

    def cov_list(self, states: dict[str, MarketState], st: dict, now: float) -> tuple[dict[str, dict], bool]:
        """Item 8a: the play's markets -> {exchange: {cls: 'fav' | 'long', burst, burst_at, median}}: every market with
        cov_burst_cash+ printed inside one 5-minute interval in the last 72 h whose own 6-hour median mid is cov_fav_min
        or over (a favourite) or cov_long_max or under (a long shot). Left out: the mid catcher's markets (by order), the
        markets whose stock has the strategist's fixed exits and the no-bid markets (1077 stays as it is), cov_exclude.
        Recomputed every cov_list_every_s and logged (kv 'cov': 'list', 'list_log'). -> (the list, changed)."""
        c = self.cfg.catcher
        cur = st.get("list")
        # (10-05 evening B2: the markets the config leaves out are kept with the list; when they change - 182 brings 1071
        # back - the list is computed again at once, not at its next 6-hour turn. A list kept without them, from before this
        # code, is computed again once, so the change is seen whenever it lands)
        cfg_out = sorted({str(x) for x in (c.mid_markets or [])} | {str(x) for x in (c.cov_exclude or [])}
                         | {str(x) for x in (c.no_bid_markets or [])} | {str(k_) for k_ in (self.cfg.unwind.fixed_exits or {})})
        out_changed = cur is not None and (list(cur.get("out")) if cur.get("out") is not None else None) != cfg_out
        if cur is not None and not out_changed and 0 <= now - float(cur.get("at") or 0.0) < c.cov_list_every_s:
            return cur.get("markets") or {}, False
        if out_changed:
            self.store.log("INFO", f"coverage list (B2): the markets it leaves out changed ({cur.get('out')} -> {cfg_out}) - "
                                   "computed again now")
        if 0 <= now - float(self.__dict__.get("_cov_list_fail") or 0.0) < 300.0:
            return (cur or {}).get("markets") or {}, False
        out_of = ({str(x) for x in (c.mid_markets or [])} | {str(x) for x in (c.cov_exclude or [])}
                  | {str(x) for x in (c.no_bid_markets or [])} | {str(k_) for k_ in (self.cfg.unwind.fixed_exits or {})}
                  | {str(k_) for k_ in (self.__dict__.get("_dump_exit_lv") or {})})
        tracked = {ms.exchange_id for ms in states.values()}
        wide = float(c.cov_list_cash_lo or 0.0) > 0  # (10-08 12:3x: A47(a)'s line - its own cash in the last N hours)
        try:
            bursts = self.cov_cash(now) if wide else self.cov_bursts(now)
        except Exception as e:  # noqa: BLE001 - no tape: the list in force stays (none on a first loop); tried again in 5 min
            log.warning("coverage list: %s", e)
            self._cov_list_fail = now
            return (cur or {}).get("markets") or {}, False
        line = float(c.cov_list_cash_lo) if wide else float(c.cov_burst_cash)
        mk: dict[str, dict] = {}
        left: list[str] = []
        for ex, (cash_b, at_b) in sorted(bursts.items(), key=lambda kv: -kv[1][0]):
            if cash_b < line - 1e-6:
                continue
            if ex in out_of or ex not in tracked:
                left.append(ex)
                continue
            m = self.mid_median(ex, now)
            if m is None:
                left.append(ex)
                continue
            cls = "fav" if m[0] >= c.cov_fav_min - 1e-9 else "long" if m[0] <= c.cov_long_max + 1e-9 else None
            if cls is None or (cls == "long" and c.cov_fav_only):  # (10-08 A49: the favourite side only)
                continue
            mk[ex] = {"cls": cls, "burst": round(cash_b), "burst_at": round(at_b), "median": round(m[0], 5)}
            if c.cov_levels_reach:  # 10-05 22:2x A12: its two levels from its sweeps' measured reach
                mk[ex]["levels"] = self._isolated_map("coverage reach", lambda ex=ex, cls=cls: self.cov_reach_levels(ex, cls, now))
            if c.cov_levels_a17 and ex in {str(k_) for k_ in (c.a17_rules or {})}:  # 10-06 11:1x A18: A17's rule
                a18 = self._isolated_map("coverage A17 rule", lambda ex=ex, cls=cls, lv0=mk[ex].get("levels"):
                                         self.cov_a17_levels(ex, cls, now, lv0))
                if a18:
                    mk[ex]["levels"], mk[ex]["levels_by"] = a18["levels"], a18["by"]
        was = set((cur or {}).get("markets") or {})
        st["list"] = {"at": now, "markets": mk, "out": cfg_out}
        lg = st.setdefault("list_log", [])
        lg.append({"at": now, "markets": {ex: d["cls"] for ex, d in mk.items()}})
        del lg[:-40]
        n_f = sum(1 for d in mk.values() if d["cls"] == "fav")
        self.store.log("INFO", f"coverage list (10-05 item 8a): {n_f} favourites and {len(mk) - n_f} long shots with "
                               + (f"{c.cov_list_cash_lo:,.0f}+ of their own cash printed in the last {c.cov_list_cash_hours:g} h "
                                  "(10-08 A47(a)'s line): " if wide else
                                  f"{c.cov_burst_cash:,.0f}+ printed inside 5 minutes in the last {c.cov_burst_hours:g} h: ")
                               + ", ".join(f"{ex} {'F' if d['cls'] == 'fav' else 'L'} {d['median']:.3f}" for ex, d in mk.items())
                               + (f"; new {sorted(set(mk) - was)}, gone {sorted(was - set(mk))}" if cur is not None else "")
                               + (f"; left out (the mid catcher's, fixed exits, no-bid, not tracked or no median): {left}"
                                  if left else ""), n=len(mk))
        return mk, True

    def cov_reach_levels(self, ex: str, cls: str, now: float) -> list[float] | None:
        """10-05 22:2x orders item A12: a listed market's two levels (points from its centre) from its sweeps' measured
        reach over cov_burst_hours (sigcup/reach.py); None with under 3 sweeps (cov_levels apply)."""
        from .reach import reach_levels, sweep_reaches

        c = self.cfg.catcher
        rows = self.store.query("SELECT ts, price, size FROM t_trades WHERE exchange_id=? AND ts > ? AND ts <= ? ORDER BY ts",
                                (ex, now - (c.cov_burst_hours + 6.0) * 3600.0, now))
        prints = [(float(r["ts"]), float(r["price"]), float(r["size"] or 0.0)) for r in rows]
        reaches = sweep_reaches(prints, cls, c.cov_reach_sweep_sh, since=now - c.cov_burst_hours * 3600.0)
        return reach_levels(reaches, list(c.cov_reach_pcts), c.cov_reach_min_pts, c.cov_reach_max_pts)

    def cov_a17_levels(self, ex: str, cls: str, now: float, lv0: list[float] | None) -> dict | None:
        """10-06 11:1x orders item A18: a listed market's two levels by its rule from A17 (catcher.a17_rules, "pct:<q>" or
        "fixed:<pts>" for its "bid" side - the dumps' - or "ask") when its last a17_hours hold a17_min_passed+ sweeps on
        coverage's side (sigcup/reach.py, cov_reach_sweep_sh+) whose reach stopped short of the near level in force (lv0:
        A12's measured levels, else cov_levels): sigcup/reach.a17_levels. -> {"levels", "by", "passed"}, or None: the
        levels in force stay."""
        from .reach import a17_levels, sweep_reaches

        c = self.cfg.catcher
        rule = ({str(k_): v for k_, v in (c.a17_rules or {}).items()}.get(ex) or {}).get("bid" if cls == "fav" else "ask")
        if not rule:
            return None
        base = list(lv0 or c.cov_levels or [3.0, 6.0])
        rows = self.store.query("SELECT ts, price, size FROM t_trades WHERE exchange_id=? AND ts > ? AND ts <= ? ORDER BY ts",
                                (ex, now - (c.a17_hours + 6.0) * 3600.0, now))
        prints = [(float(r["ts"]), float(r["price"]), float(r["size"] or 0.0)) for r in rows]
        reaches = sweep_reaches(prints, cls, c.cov_reach_sweep_sh, since=now - c.a17_hours * 3600.0)
        r = a17_levels(reaches, rule, base, c.a17_min_pts, c.a17_max_pts, int(c.a17_min_passed))
        if r is None:
            return None
        return {"levels": r[0], "passed": r[1],
                "by": f"A17 rule {rule}: {r[1]} of {len(reaches)} sweeps in {c.a17_hours:g} h stopped short of "
                      f"{min(float(x) for x in base):g} pts"}

    def cov_book(self, states: dict[str, MarketState], now: float) -> dict:
        """Item 8d: coverage's own book from its fills (fill_edges: 'cov:e*' entries, 'cov:x*' exits), in time order, as
        Engine.mid_book keeps the mid catcher's: a fill that buys YES first closes the play's NO stock in that market and
        one that sells YES its YES stock - an exit's fill the lots whose exit was its order's price first, then first in,
        first out; what is left of an entry opens a lot on its side whose exit is the centre in force when it filled (the
        YES price on the grid: rounded up for YES held, down for NO held). After every cov_exit_move_h hours unfilled a
        lot's exit moves to the centre of that moment if that is at or above its cost; otherwise it stays. The stock is
        capped at the shares of that contract held now, the oldest leaving first - so an entry's fill that closed stock
        another play held leaves no lot here (item 8c: it counts as that lot's exit, not a coverage entry).
        -> {"stock": {(exchange, 'YES'|'NO'): {total, cost, oldest, by_exit: {YES price: shares}, moved: shares whose exit
        has moved}}, "q": {exchange: YES shares - NO shares}, "realized", "realized_ex", "entries", "exits" (fills),
        "levels": {exchange: {entry tag: shares filled}}}. Once a loop; empty while catcher.cov_on is off."""
        cache = self.__dict__.get("_cov_book_c")
        if cache is not None and cache[0] == now:
            return cache[1]
        c = self.cfg.catcher
        lots: dict[tuple[str, str], list[list[float]]] = defaultdict(list)  # [ts, shares, cost a share, exit at its fill]
        real: dict[str, float] = defaultdict(float)
        lvl: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
        n_e = n_x = 0
        rows: list = []
        st = self.cov_state() if c.cov_on else {}
        clog = st.get("centre_log") or {}
        cen = st.get("centres") or {}
        # (10-08 A49: under a state key of its own, the fills from that state's start only - none before the play starts;
        # under 'cov' every fill of the play, as before)
        since = None if str(c.cov_state_key or "cov") == "cov" else st.get("start")
        if c.cov_on and (since is not None or str(c.cov_state_key or "cov") == "cov"):
            try:
                rows = self.store.query("SELECT ts, exchange_id, side, price, qty, rule FROM fill_edges WHERE rule LIKE 'cov:%' "
                                        "AND ts >= ? ORDER BY ts", (float(since or 0.0),))
            except Exception as e:  # noqa: BLE001 - no reading: no stock of its own this loop (the generic closes cover it)
                log.warning("coverage book: %s", e)
                rows = []
        move_s = max(0.0, float(c.cov_exit_move_h)) * 3600.0

        def exit_at(lot: list[float], ex: str, sd: str, t: float) -> float:
            """the lot's exit (YES price) in force at t: the centre of its fill, moved at each full cov_exit_move_h since
            to the centre of that moment where that is at or above its cost"""
            x = lot[3]
            if move_s <= 0:
                return x
            k_ = 1
            while lot[0] + k_ * move_s <= t + 1e-6:
                ce_k = self._mid_centre_at(clog.get(ex) or [], lot[0] + k_ * move_s, None)
                if ce_k is not None:
                    nx = round(ask_price(round(ce_k, 6)) if sd == "YES" else bid_price(round(ce_k, 6)), 3)
                    if (nx if sd == "YES" else 1.0 - nx) >= lot[2] - 1e-9:
                        x = nx
                k_ += 1
            return x

        for r in rows:
            name = (str(r["rule"]).split(":") + ["", ""])[1].split(" ")[0]
            tag = name[:1]  # 'e' an entry, 'x' an exit
            buy = str(r["side"]) == "buy"
            px, q, ts, ex = float(r["price"]), float(r["qty"] or 0.0), float(r["ts"]), str(r["exchange_id"])
            if q <= 0 or tag not in ("e", "x"):
                continue
            n_e += tag == "e"
            n_x += tag == "x"
            if tag == "e":
                lvl[ex][name.split("@")[0]] += q
            k_close = (ex, "NO" if buy else "YES")
            cpx = (1.0 - px) if buy else px  # what a share of the contract it closes fetches
            left = q
            order = lots[k_close]
            if tag == "x":  # (its own lots first: those whose exit was this order's price)
                try:
                    p_tag = float(name.split("@")[1])
                except (IndexError, ValueError):
                    p_tag = px
                order = sorted(order, key=lambda x: (abs(exit_at(x, ex, k_close[1], ts) - p_tag) > 1e-9, x[0]))
            for lot in order:
                if left <= 1e-9:
                    break
                take = min(lot[1], left)
                real[ex] += take * (cpx - lot[2])
                lot[1] -= take
                left -= take
            lots[k_close] = [x for x in lots[k_close] if x[1] > 1e-9]
            if left > 1e-9 and tag == "e":
                ce = self._mid_centre_at(clog.get(ex) or [], ts, (cen.get(ex) or {}).get("c"))
                if ce is None:
                    ce = px  # (no centre on record: its own price - never the case once the play has run a loop)
                x_px = round(ask_price(round(ce, 6)) if buy else bid_price(round(ce, 6)), 3)
                lots[(ex, "YES" if buy else "NO")].append([ts, left, px if buy else 1.0 - px, x_px])
        by_ex = {ms.exchange_id: ms for ms in states.values()}
        stock: dict[tuple[str, str], dict] = {}
        qn: dict[str, float] = defaultdict(float)
        for k, ls in lots.items():
            ex, sd = k
            ms = by_ex.get(ex)
            pos = float(ms.position) if ms is not None else 0.0
            held = max(0.0, pos if sd == "YES" else -pos)
            over = max(0.0, sum(x[1] for x in ls) - held)
            for x in ls:
                if over <= 1e-9:
                    break
                tk = min(x[1], over)
                x[1] -= tk
                over -= tk
            ls = [x for x in ls if x[1] > 1e-9]
            if ls:
                tot = sum(x[1] for x in ls)
                by_exit: dict[float, float] = defaultdict(float)
                moved = 0.0
                for x in ls:
                    x_now = exit_at(x, ex, sd, now)
                    by_exit[round(x_now, 3)] += x[1]
                    moved += x[1] if abs(x_now - x[3]) > 1e-9 else 0.0
                stock[k] = {"total": tot, "cost": sum(x[1] * x[2] for x in ls), "oldest": min(x[0] for x in ls),
                            "by_exit": dict(by_exit), "moved": moved}
                qn[ex] += tot if sd == "YES" else -tot
        out = {"stock": stock, "q": dict(qn), "realized": sum(real.values()), "realized_ex": dict(real), "entries": n_e,
               "exits": n_x, "levels": {ex: dict(v) for ex, v in lvl.items()}}
        self._cov_book_c = (now, out)
        return out

    def coverage(self, states: dict[str, MarketState], bankroll: float, cash: float | None, now: float,
                 pending: list[Intent] | None = None) -> list[Intent]:
        """10-05 11:15 orders item 8, coverage (catcher.cov_on) - the shape of research 12's nine cells: resting orders a
        few points from a market's own median, where the sweeps on the expensive side reach.
        a. Markets: Engine.cov_list - 300k+ printed inside one 5-minute interval in the last 72 h, the 6-hour median mid
           0.65+ (a favourite) or 0.35 or under (a long shot), the mid catcher's markets aside; recomputed every 6 hours.
        b. Orders: a favourite rests YES bids cov_levels points under its centre (cov:eb<LL>@<price>); a long shot rests
           YES offers as far over it - NO bought at 1 - the price (cov:ea<LL>@<price>). Each cov_level_pct of bankroll in
           cash. The centre is the market's own median mid over 6 hours, recomputed every 30 minutes (Engine.mid_centres);
           an order moves only under deploy 168's hold rule (within cov_hold_ticks ticks of its price and a quarter of
           its size it stays). One tick inside the others' book where the price would cross it.
        c. A level is off, logged, where it would cross an own order (rest at or through an own order of the other side),
           sit inside one (a better price than an exit of another play resting on its side - in front of it; the deep
           entries of the monster ladders and the fades do not count), or where its fill would close stock another play
           holds there at a loss. At a gain that fill is allowed and is that lot's exit: it leaves no
           lot in the play's book (Engine.cov_book).
        d. A fill's exit rests at the centre of the moment it filled, lot by lot (cov:xa@<price> for YES held, cov:xb@<price>
           for NO held); after every cov_exit_move_h hours unfilled it moves to the centre of that moment if that is at or
           above the lot's cost. The stock is outside the generic closes and bank gains.
        e. Caps at cost: the play's stock in a market + its entries there <= cov_market_pct of bankroll; its stock in all +
           an entry <= cov_total_pct; each order fundable alone from free cash. Tripwire: realized <= -cov_trip_pct of
           bankroll, or realized + its open stock at bid for our size less its cost <= -cov_trip_bid_pct -> its entries
           stop for good and are cancelled, a WARN to the phone; the exits stay. The race guard applies: a level whose
           price with our best orders of that side on the race's other legs would break the guard's line is off (and the
           guard drops the play's order first); under the daily-loss pause nothing rests.
        Switched off: every order of the play is cancelled and its stock goes back to the generic closes."""
        c = self.cfg.catcher
        out: list[Intent] = []

        def mine_of(ms: MarketState) -> list:
            return [od for od in ms.open_orders if od.open and od.yes_price is not None
                    and (m := ms.quote_meta.get(od.order_id)) is not None and m.strategy.startswith("cov:")]

        def cancel(ms: MarketState, orders: list, why: str, urgent: bool = False, now_: bool = False) -> None:
            if orders:  # (10-08 A55b: now_ - not held back by cov_cancel_per_loop, as the tripwire's stop)
                out.append(Intent(strategy="cov:cancel", market_id=ms.market_id, exchange_id=ms.exchange_id, fv=ms.fv.fv,
                                  kind="cancel", cancel_order_ids=[od.order_id for od in orders],
                                  priority=PRIORITY_URGENT_CANCEL if urgent else PRIORITY_CANCEL, reason=why,
                                  sizing={"cov_now": True} if now_ else {}))

        if not c.cov_on or self.cfg.is_election_night:
            for ms in states.values():
                cancel(ms, mine_of(ms), "coverage off: its orders go, its stock takes the generic closes")
            self._cov_hb = None
            return out
        st = self.cov_state()
        changed = False
        levels = sorted(float(x) for x in (c.cov_levels or []))
        if not st.get("start"):
            st["start"] = now
            changed = True
            self.store.log("INFO", f"coverage (10-05 item 8): the play starts - a favourite (6 h median mid {c.cov_fav_min:g}+) "
                                   f"rests YES bids {' and '.join(f'{x:g}' for x in levels)} pts under its median, "
                                   + ("the favourite side only (10-08 A49, the second form: no long shot), " if c.cov_fav_only
                                      else f"a long shot ({c.cov_long_max:g} or under) YES offers as far over it (NO bought), ")
                                   + f"{c.cov_level_pct:g}% of bankroll each; a lot's exit at the centre of its fill"
                                   + (f" (its state under kv '{c.cov_state_key}': its book from now)"
                                      if str(c.cov_state_key or "cov") != "cov" else ""))
        listed, ch = self.cov_list(states, st, now)
        if c.cov_fav_only:  # (10-08 A49: the favourite side only - a long shot on a list from before the switch leaves)
            listed = {ex_: d_ for ex_, d_ in listed.items() if d_.get("cls") == "fav"}
        changed = changed or ch
        book = self.cov_book(states, now)
        held_only = sorted({ex for (ex, _sd) in book["stock"]} - set(listed))
        markets = list(listed) + held_only
        centres, ch = self.mid_centres(markets, st, now, who="coverage", keep=1500, dedup=True)
        if ch:
            changed = True
            self._cov_book_c = None  # (a lot's exit reads the centres' log)
            book = self.cov_book(states, now)
        stock = book["stock"]
        bank = max(0.0, bankroll)
        kb = max(0.0, self.safety_bank(float(self.__dict__.get("_kalshi_bank") or bankroll)))
        by_ex = {ms.exchange_id: ms for ms in states.values()}
        tot_cost = sum(float(d["cost"]) for d in stock.values())
        open_val = sum(self.own_size_value(by_ex.get(ex), sd, float(d["total"])) for (ex, sd), d in stock.items())
        pnl_bid = book["realized"] + open_val - tot_cost
        trip, trip_b = -kb * c.cov_trip_pct / 100.0, -kb * c.cov_trip_bid_pct / 100.0
        if not st.get("stopped") and kb > 0:
            why_t = None
            if c.cov_trip_pct > 0 and book["realized"] <= trip - 1e-9:
                why_t = f"realized {book['realized']:+,.0f} at or under -{c.cov_trip_pct:g}% of bankroll ({trip:,.0f})"
            elif c.cov_trip_bid_pct > 0 and pnl_bid <= trip_b - 1e-9:
                why_t = (f"at bid for our size {pnl_bid:+,.0f} (realized {book['realized']:+,.0f}, open stock {open_val:,.0f} "
                         f"against a cost of {tot_cost:,.0f}) at or under -{c.cov_trip_bid_pct:g}% of bankroll ({trip_b:,.0f})")
            if why_t:
                st["stopped"] = {"at": now, "realized": round(book["realized"], 2), "at_bid": round(pnl_bid, 2), "why": why_t}
                changed = True
                self.store.log("WARN", f"coverage tripwire: {why_t} - its entries are stopped and cancelled; its exits stay "
                                       "(10-05 item 8e)", realized=round(book["realized"], 2), at_bid=round(pnl_bid, 2))
        entries_on = not st.get("stopped")
        level_cash = bank * c.cov_level_pct / 100.0
        mkt_cap = bank * c.cov_market_pct / 100.0
        tot_cap = bank * c.cov_total_pct / 100.0
        one = max(0.0, float(self.__dict__.get("_one_order", cash if cash is not None else 0.0) or 0.0))
        min_q = max(1, int(self.cfg.risk.min_order_qty))
        hold = max(0, int(c.cov_hold_ticks)) * TICK + 1e-9
        rk = self.cfg.risk
        closes_pre = ("unwind", "touch:x", "risk", "news:exit", "news:fast", "bank:runner", "mid:x", "cov:x", "sl:x")
        legs_of: dict[str, list[MarketState]] = defaultdict(list)
        for ms in states.values():
            if ms.race_key:
                legs_of[ms.race_key].append(ms)

        def race_others(ms: MarketState, side: str) -> float | None:
            """the race guard's count over the race's other legs: our best resting order of that side in each (a close
            of stock held aside, as the guard counts them); None where no other leg has one"""
            tot, n = 0.0, 0
            for leg in legs_of.get(ms.race_key or "", []):
                if leg.market_id == ms.market_id:
                    continue
                best = None
                for od in leg.open_orders:
                    if not (od.open and od.yes_price is not None) or ("bid" if od.is_yes_bid else "ask") != side:
                        continue
                    stg = leg.quote_meta[od.order_id].strategy if od.order_id in leg.quote_meta else None
                    if rk.race_closes_exempt and stg and stg.startswith(closes_pre) and (
                            (side == "ask" and leg.position > 1e-9) or (side == "bid" and leg.position < -1e-9)):
                        continue
                    p = float(od.yes_price)
                    best = p if best is None else (max(best, p) if side == "bid" else min(best, p))
                if best is not None:
                    tot += best
                    n += 1
            return tot if n else None

        # (item 8c: "inside an own order" is read as inside an own EXIT - an order of another play that closes stock.
        # The monster ladders' and the fades' deep entries on the same side do not switch a level off: a bid 3 points
        # under the median takes nothing from a bid at 0.50)
        exit_pre = ("unwind", "risk", "touch:x", "news:exit", "news:fast", "bank", "mid:x", "sl:x")
        pend: dict[str, list[tuple[bool, float, bool]]] = defaultdict(list)  # market -> [(a YES bid?, price, an exit?)]
        pend_buys: dict[str, float] = defaultdict(float)  # market -> the cash of the YES bids other plays place this loop
        for i_p in pending or []:
            if i_p.kind == "quote" and i_p.price is not None and i_p.side in ("bid", "ask") \
                    and not (i_p.strategy or "").startswith("cov:"):
                pend[i_p.market_id].append((i_p.side == "bid", float(i_p.price), (i_p.strategy or "").startswith(exit_pre)))
                if i_p.side == "bid":
                    pend_buys[i_p.market_id] += float(i_p.qty or 0) * float(i_p.price)
        said: dict = self.__dict__.setdefault("_cov_off_said", {})
        off_now: dict[str, str] = {}
        hb_m: dict[str, dict] = {}
        ent_cash = 0.0
        n_rest = {"bid": 0, "ask": 0}
        new_left = max(0, int(c.cov_new_per_loop))  # (new entries this loop; the rest wait for the next ones)
        n_wait = 0
        # 10-05 evening B2: the race's shared room - its stock in the race's markets at cost, then its entries, within
        # cov_market_pct together; a far level waits for the near levels of the race's markets still to come
        race_of = {ex_: ((by_ex[ex_].race_key or f"m:{by_ex[ex_].market_id}") if ex_ in by_ex else f"x:{ex_}") for ex_ in markets}
        race_left: dict[str, float] = {}
        near_wait: dict[str, int] = defaultdict(int)
        if c.cov_race_shared:
            for ex_ in markets:
                race_left[race_of[ex_]] = race_left.get(race_of[ex_], mkt_cap) - sum(
                    float((stock.get((ex_, sd_)) or {}).get("cost", 0.0)) for sd_ in ("YES", "NO"))
            for ex_ in listed:
                near_wait[race_of[ex_]] += 1
        # 10-05 evening B3: the markets where coverage takes the admission room from the monster ladders and floor bids
        room_st: dict = st.setdefault("room", {}) if c.cov_clear_room else {}
        pend_cx = {oid for i_p in pending or [] for oid in (i_p.cancel_order_ids or [])}
        room_seen: set[str] = set()
        unl_left = int(c.cov_unlist_cancel_per_loop) if int(c.cov_unlist_cancel_per_loop or 0) > 0 else None  # (12:3x)
        for ms in states.values():  # an order of the play where it neither lists the market nor holds stock goes
            if ms.exchange_id not in markets:
                gone_ = mine_of(ms)
                if unl_left is not None and gone_:  # (10-08 12:3x: the list's leavers, cov_unlist_cancel_per_loop a loop)
                    n_all = len(gone_)
                    gone_ = gone_[:max(0, unl_left)]
                    unl_left -= len(gone_)
                    cancel(ms, gone_, "coverage: not one of its markets" + ("; the rest in the next loops" if len(gone_) < n_all else ""))
                    continue
                cancel(ms, gone_, "coverage: not one of its markets")
        for ex in markets:
            ms = by_ex.get(ex)
            if ms is None:
                continue
            d_l = listed.get(ex)
            if c.cov_race_shared and d_l is not None:
                near_wait[race_of[ex]] -= 1  # (this market's levels are placed now: it no longer waits)
            mine = mine_of(ms)
            mine_ids = {od.order_id for od in mine}
            ents = [od for od in mine if ms.quote_meta[od.order_id].strategy.startswith("cov:e")]
            ent_ids = {od.order_id for od in ents}
            exits = {"YES": [od for od in mine if ms.quote_meta[od.order_id].strategy.startswith("cov:x") and not od.is_yes_bid],
                     "NO": [od for od in mine if ms.quote_meta[od.order_id].strategy.startswith("cov:x") and od.is_yes_bid]}
            k = self.kalshi_now(ms)
            ce = centres.get(ex)
            o = ms.others
            info: dict = {"cls": None if d_l is None else d_l["cls"], "centre": None if ce is None else round(ce, 4),
                          "kalshi": None if k is None else round(k, 4), "levels": {},
                          "stock": {sd: [round(float(d["total"])), round(float(d["cost"]), 2)] for sd in ("YES", "NO")
                                    if (d := stock.get((ex, sd))) is not None}}
            hb_m[ex] = info
            # d. the play's stock: each lot's exit at the centre of its fill (or of its last 12 h move); a new order for what
            # is not yet offered there, the resting ones untouched
            for sd in ("YES", "NO"):
                have_x = exits[sd]
                dd = stock.get((ex, sd))
                long_yes = sd == "YES"
                want_x = {p: int(q + 1e-6) for p, q in ((dd or {}).get("by_exit") or {}).items() if int(q + 1e-6) >= min_q}
                tagged: dict[float, list] = defaultdict(list)
                stray = []
                for od in have_x:
                    try:
                        p_tag = round(float(ms.quote_meta[od.order_id].strategy.split("@")[1]), 3)
                    except (IndexError, ValueError):
                        p_tag = None
                    (tagged[p_tag] if p_tag in want_x else stray).append(od)
                if ms.status != "open":
                    continue
                cancel(ms, stray, "coverage: this stock is gone or its exit has moved - the old exit goes")
                for p, w in sorted(want_x.items()):
                    px = p
                    if o is not None:  # never crossing the others' book: one tick off it (a better price than the centre)
                        if long_yes and o.best_bid is not None and px <= o.best_bid + 1e-9:
                            px = round(o.best_bid + TICK, 3)
                        elif not long_yes and o.best_ask is not None and px >= o.best_ask - 1e-9:
                            px = round(o.best_ask - TICK, 3)
                    if not (0.005 - 1e-9 <= px <= 0.995 + 1e-9):
                        continue
                    good = [od for od in tagged.get(p, []) if abs(od.yes_price - px) <= hold]
                    gone = [od for od in tagged.get(p, []) if od not in good]
                    covered = sum(od.quantity for od in good)
                    for od in sorted(good, key=lambda d: -d.quantity):  # past the stock: the largest first
                        if covered <= w + 0.5:
                            break
                        gone.append(od)
                        covered -= od.quantity
                    rest = w - int(covered + 1e-6)
                    info.setdefault("exits", {}).setdefault(sd, []).append([p, w, int(covered)])
                    if rest >= min_q:
                        out.append(Intent(strategy=f"cov:x{'a' if long_yes else 'b'}@{p:.3f}", market_id=ms.market_id,
                                          exchange_id=ex, fv=ms.fv.fv, fv_detail=ms.fv.as_dict(), book=book_summary(ms.book),
                                          kind="quote", side="ask" if long_yes else "bid", price=px, qty=rest, ttl_s=0.0,
                                          priority=PRIORITY_QUOTE - 1, cancel_order_ids=[od.order_id for od in gone],
                                          reason=(f"coverage exit (10-05 item 8d): {rest:,} {sd} at {p:.3f}, the centre when it "
                                                  f"filled or of its last {c.cov_exit_move_h:g} h move ({w:,} to offer there, "
                                                  f"{int(covered):,} resting)"
                                                  + (f"; resting at {px:.3f}, one tick off the book" if abs(px - p) > 1e-9 else ""))))
                    else:
                        cancel(ms, gone, "coverage: an exit off its price or past its stock")
            if d_l is None:
                take = ents if unl_left is None else ents[:max(0, unl_left)]
                if unl_left is not None:  # (10-08 12:3x: the list's leavers' entries, cov_unlist_cancel_per_loop a loop)
                    unl_left -= len(take)
                cancel(ms, take, "coverage: not on its list now (its stock keeps its exits)"
                       + ("; the rest in the next loops" if len(take) < len(ents) else ""))
                info["off"] = "not on the list now"
                continue
            if ms.status != "open" or k is None or ce is None or not ms.fv.has_fv or ms.fv.stale:
                cancel(ms, ents, "coverage: no fresh Kalshi price or no centre here (or the market is not open)", urgent=True)
                info["off"] = ("no centre" if ce is None else "no Kalshi price") if ms.status == "open" else f"market {ms.status}"
                continue
            # b. the entries: a favourite's YES bids under its centre, a long shot's YES offers over it, nearest first
            side = "bid" if d_l["cls"] == "fav" else "ask"
            if (self.__dict__.get("_exit_first") or {}).get(ex) == ("YES" if side == "bid" else "NO"):  # 10-09 A66
                cancel(ms, ents, "coverage: the dead-cash rule's or B7's exit holds this side (A66) - no entries here "
                                 "until the position is flat", urgent=True, now_=True)
                info["off"] = "an exit holds this side (A66)"
                continue
            own_net = (float((stock.get((ex, "YES")) or {}).get("total", 0.0))
                       - float((stock.get((ex, "NO")) or {}).get("total", 0.0)))
            oth = float(ms.position or 0.0) - own_net  # (the stock other plays hold here: YES > 0, NO < 0)
            rest_o = [od for od in ms.open_orders if od.open and od.yes_price is not None and od.order_id not in ent_ids]
            opp = [float(od.yes_price) for od in rest_o if od.is_yes_bid != (side == "bid")]  # (the play's own exits too)
            same = [float(od.yes_price) for od in rest_o if od.is_yes_bid == (side == "bid") and od.order_id not in mine_ids
                    and ((qm_ := ms.quote_meta.get(od.order_id)) is None or str(qm_.strategy or "").startswith(exit_pre))]
            opp += [p_ for is_b, p_, _x in pend.get(ms.market_id, []) if is_b != (side == "bid")]
            same += [p_ for is_b, p_, is_x in pend.get(ms.market_id, []) if is_b == (side == "bid") and is_x]
            oc = None
            if (side == "bid" and oth < -0.5) or (side == "ask" and oth > 0.5):
                oc = self.other_cost(ex, "NO" if oth < 0 else "YES", ("cov:",),
                                     float(ms.avg_cost) if ms.avg_cost is not None else None)
            ob_r = race_others(ms, side)

            def check(px_: float) -> tuple[str, str] | None:
                """item 8c and the race guard at one price -> (code, text) why an order may not rest there; None: it may"""
                if side == "bid":
                    if opp and px_ >= min(opp) - 1e-9:
                        return "cross", f"would cross an own offer at {min(opp):.3f}"
                    if same and px_ > min(same) + 1e-9:
                        return "inside", f"would sit inside an own exit bid at {min(same):.3f}"
                    if oth < -0.5 and (oc is None or 1.0 - px_ < oc - 1e-9):
                        return "loss", (f"its fill would close {abs(oth):,.0f} NO another play holds (cost "
                                        f"{'unknown' if oc is None else f'{oc:.4f}'}) at a loss")
                    if rk.race_bid_sum_max and ob_r is not None and px_ + ob_r > rk.race_bid_sum_max + 1e-9:
                        return "race", (f"with our bids on the race's other legs ({ob_r:.3f}) it would break the race "
                                        f"guard's {rk.race_bid_sum_max:g}")
                else:
                    if opp and px_ <= max(opp) + 1e-9:
                        return "cross", f"would cross an own bid at {max(opp):.3f}"
                    if same and px_ < max(same) - 1e-9:
                        return "inside", f"would sit inside an own exit offer at {max(same):.3f}"
                    if oth > 0.5 and (oc is None or px_ < oc - 1e-9):
                        return "loss", (f"its fill would close {abs(oth):,.0f} YES another play holds (cost "
                                        f"{'unknown' if oc is None else f'{oc:.4f}'}) at a loss")
                    if rk.race_ask_sum_min and ob_r is not None and px_ + ob_r < rk.race_ask_sum_min - 1e-9:
                        return "race", (f"with our offers on the race's other legs ({ob_r:.3f}) it would break the race "
                                        f"guard's {rk.race_ask_sum_min:g}")
                return None

            s_mkt = sum(float((stock.get((ex, sd_)) or {}).get("cost", 0.0)) for sd_ in ("YES", "NO"))
            room_side = mkt_cap - s_mkt
            # the platform's admission rule as measured (10-04 pm): a new opening order only up to free cash less our
            # resting buys in that market - every YES bid of ours there, a NO stock's exit at its notional
            bids_here = sum(float(od.quantity) * float(od.yes_price) for od in ms.open_orders
                            if od.open and od.yes_price is not None and od.is_yes_bid) + pend_buys.get(ms.market_id, 0.0)
            lv_m = (d_l.get("levels") if ((c.cov_levels_reach or c.cov_levels_a17) and d_l.get("levels"))
                    else levels)  # (A12: its own, if measured; A18: by its A17 rule)
            info["level_pts"] = list(lv_m)
            labs_now = {f"{'b' if side == 'bid' else 'a'}{int(round(x_)):02d}" for x_ in lv_m}
            cancel(ms, [od for od in ents if ms.quote_meta[od.order_id].strategy[5:8] not in labs_now],
                   "coverage: not one of its levels on this side now")
            rk_c = race_of.get(ex, f"x:{ex}")
            for lv_i, lv_pts in enumerate(lv_m):  # (A12's levels, measured or fixed; B2 funds the near one first)
                lab = f"{'b' if side == 'bid' else 'a'}{int(round(lv_pts)):02d}"
                have = [od for od in ents if ms.quote_meta[od.order_id].strategy.startswith(f"cov:e{lab}@")]
                px = (bid_price(round(ce - lv_pts / 100.0, 6)) if side == "bid"
                      else ask_price(round(ce + lv_pts / 100.0, 6)))
                if o is not None:  # never crossing the others' book: one tick off it
                    if side == "bid" and o.best_ask is not None and px >= o.best_ask - 1e-9:
                        px = round(o.best_ask - TICK, 3)
                    elif side == "ask" and o.best_bid is not None and px <= o.best_bid + 1e-9:
                        px = round(o.best_bid + TICK, 3)
                px = round(px, 3)
                cp = px if side == "bid" else 1.0 - px
                why: tuple[str, str] | None = None
                if not entries_on:
                    why = ("stopped", "stopped by its tripwire")
                elif not (0.005 - 1e-9 <= px <= 0.995 + 1e-9):
                    why = ("grid", "no price on the grid")
                else:
                    why = check(px)
                room = min(level_cash, room_side, tot_cap - tot_cost, one)
                if c.cov_total_with_entries:  # (10-08 A55a: the entries sized before it this loop count in the 40% too)
                    room = min(room, tot_cap - tot_cost - ent_cash)
                if float(c.cov_rest_pct or 0.0) > 0:  # (10-08 13:4x A55 revised: what rests has its own cap, in list order)
                    room = min(room, bank * float(c.cov_rest_pct) / 100.0 - ent_cash)
                if c.cov_race_shared:  # (B2: the race's room; a far level after the near levels still to come)
                    room = min(room, race_left.get(rk_c, mkt_cap) - (near_wait[rk_c] * level_cash if lv_i > 0 else 0.0))
                q = int(max(0.0, room) / max(cp, 0.005) + 1e-6) if why is None else 0
                keep = None
                if why is None and q >= min_q and q * cp >= 25.0:
                    keep = next((od for od in have if abs(od.yes_price - px) <= hold and abs(od.quantity - q) < 0.25 * q
                                 and od.quantity <= 1.1 * q + 0.5 and check(float(od.yes_price)) is None), None)
                    # a new order the platform would refuse is not sent loop after loop: the level is off, logged
                    buys_o = bids_here - sum(float(od.quantity) * float(od.yes_price) for od in have if od.is_yes_bid)
                    if keep is None and cash is not None and cash - buys_o < q * cp - 1.0:
                        why = ("admission", f"would be refused by the platform: free cash {cash:,.0f} less our resting buys there "
                                            f"{buys_o:,.0f} is under its {q * cp:,.0f}")
                        if c.cov_clear_room:
                            # 10-05 evening B3: the monster ladders' and the floor bids' YES bids resting here are cancelled
                            # first - the fewest that admit it, the largest first - and the level goes when they are gone
                            # (a later loop: the platform reads the book as it is); none of theirs is placed here meanwhile
                            short = q * cp - (cash - buys_o)
                            mf = sorted((od for od in ms.open_orders if od.open and od.yes_price is not None and od.is_yes_bid
                                         and od.order_id not in pend_cx and (m_ := ms.quote_meta.get(od.order_id)) is not None
                                         and str(m_.strategy or "").startswith(("monster:", "floor:"))),
                                        key=lambda d: -float(d.quantity) * float(d.yes_price))
                            if mf and sum(float(od.quantity) * float(od.yes_price) for od in mf) >= short - 1.0:
                                pick, got = [], 0.0
                                for od in mf:
                                    if got >= short - 1.0:
                                        break
                                    pick.append(od)
                                    got += float(od.quantity) * float(od.yes_price)
                                out.append(Intent(strategy="cov:room", market_id=ms.market_id, exchange_id=ex, fv=ms.fv.fv,
                                                  kind="cancel", cancel_order_ids=[od.order_id for od in pick],
                                                  priority=PRIORITY_CANCEL,
                                                  reason=(f"coverage (B3): its {lv_pts:g}-pt level would be refused for admission "
                                                          f"room ({cash:,.0f} free less {buys_o:,.0f} of resting buys, under its "
                                                          f"{q * cp:,.0f}) - {len(pick)} monster/floor YES bids ({got:,.0f}) go "
                                                          "first; the level is placed when they are gone")))
                                pend_cx.update(od.order_id for od in pick)
                                room_st[ex] = {"at": float((room_st.get(ex) or {}).get("at") or now), "seen": now,
                                               "level": lab, "cancelled": int((room_st.get(ex) or {}).get("cancelled") or 0)
                                               + len(pick)}
                                changed = True
                                why = ("room", f"admission room: {len(pick)} monster/floor YES bids ({got:,.0f}) cancelled "
                                               "first, the level follows when they are gone (B3)")
                                if now - float(said.get((f"{ex}:{lab}", "room"), 0.0)) >= 1800.0:
                                    said[(f"{ex}:{lab}", "room")] = now
                                    self.store.log("INFO", f"coverage (B3): {ex} {lab} would be refused for admission room - "
                                                           f"cancelling {len(pick)} monster/floor YES bids "
                                                           + ", ".join(f"{ms.quote_meta[od.order_id].strategy} {od.quantity:,.0f}"
                                                                       for od in pick[:4])
                                                           + f" ({got:,.0f}) first; the level follows", exchange=ex, lvl=lab)
                        q = 0
                if ex in room_st and why is None and q >= min_q:
                    room_seen.add(ex)  # (B3: coverage still wants an entry where it took the room)
                kc = f"{ex}:{lab}"
                if why is not None and why[0] in ("cross", "inside", "loss", "race", "admission", "room"):
                    off_now[kc] = why[0]
                    if now - float(said.get((kc, why[0]), 0.0)) >= 1800.0:  # (logged once a level and reason every 30 minutes)
                        said[(kc, why[0])] = now
                        self.store.log("INFO", f"coverage level off: {ex} {'bid' if side == 'bid' else 'offer'} {lv_pts:g} pts "
                                               f"{'under' if side == 'bid' else 'over'} its centre {ce:.4f} = {px:.3f} {why[1]}",
                                       exchange=ex, lvl=lab, why=why[0])
                if q < min_q or q * cp < 25.0:
                    cancel(ms, have, "coverage: " + (why[1] if why is not None else "no room under its caps or no cash for an order"),
                           urgent=why is not None and why[0] == "cross", now_=why is not None and why[0] == "stopped")
                    info["levels"][lab] = "off: " + (why[0] if why is not None else "caps or cash")
                    continue
                if keep is not None:
                    cancel(ms, [od for od in have if od is not keep], "coverage: a second order on this level")
                    used = keep.quantity * (keep.yes_price if side == "bid" else 1.0 - keep.yes_price)
                    info["levels"][lab] = [round(keep.yes_price, 3), int(keep.quantity)]
                else:
                    used = q * cp
                    info["levels"][lab] = [px, q]
                    if new_left <= 0:  # (placed in a later loop; a resting one off its price stays until then)
                        n_wait += 1
                        info.setdefault("waiting", []).append(lab)
                        room_side -= used
                        ent_cash += used
                        if c.cov_race_shared:
                            race_left[rk_c] = race_left.get(rk_c, mkt_cap) - used
                        continue
                    new_left -= 1
                    out.append(Intent(strategy=f"cov:e{lab}@{px:.3f}", market_id=ms.market_id, exchange_id=ex, fv=ms.fv.fv,
                                      fv_detail=ms.fv.as_dict(), book=book_summary(ms.book), kind="quote", side=side,
                                      price=px, qty=q, ttl_s=0.0, priority=PRIORITY_QUOTE,
                                      cancel_order_ids=[od.order_id for od in have],
                                      reason=(f"coverage (10-05 item 8): {'YES bid' if side == 'bid' else 'YES offer (NO bought)'} "
                                              f"{lv_pts:g} pts {'under' if side == 'bid' else 'over'} its centre {ce:.4f} (the 6 h "
                                              f"median mid of a {'favourite' if side == 'bid' else 'long shot'}), {q:,} sh = "
                                              f"{q * cp:,.0f}; Kalshi {k:.3f}")))
                    if side == "bid":
                        bids_here += q * px  # (the next level's admission counts this one as a resting buy)
                room_side -= used
                ent_cash += used
                n_rest[side] += 1
                if c.cov_race_shared:
                    race_left[rk_c] = race_left.get(rk_c, mkt_cap) - used
            if c.cov_race_shared:
                info["race"] = [rk_c, round(race_left.get(rk_c, mkt_cap), 2)]
        if c.cov_clear_room:  # (B3: the room is kept while coverage wants an entry there; 30 minutes without one frees it)
            for ex_r in list(room_st):
                if ex_r in room_seen:
                    room_st[ex_r]["seen"] = now
                    changed = True
                elif now - float((room_st[ex_r] or {}).get("seen") or 0.0) > 1800.0:
                    room_st.pop(ex_r)
                    changed = True
                    self.store.log("INFO", f"coverage (B3): {ex_r} - no entry of coverage wanted there for 30 minutes: the "
                                           "monster ladder and the floor bids may place YES bids there again", exchange=ex_r)
        if changed:
            self._cov_save(st, now)
        cx_sent = cx_wait = 0
        if int(c.cov_cancel_per_loop or 0) > 0:
            # 10-08 13:2x A55b: at most cov_cancel_per_loop of the play's cancels a loop, at the executor's idle priority
            # (from the writes the loop's other orders leave, as 195's); the rest wait for the next loop, which plans them
            # again. Exits' first, then the largest cash if filled. The urgent ones and the tripwire's stop go as before
            keep_i: list[Intent] = []
            units: list[tuple] = []
            for i_c in out:
                if i_c.kind != "cancel" or i_c.priority <= PRIORITY_URGENT_CANCEL or (i_c.sizing or {}).get("cov_now"):
                    keep_i.append(i_c)
                    continue
                ms_c = by_ex.get(i_c.exchange_id)
                ods = {od.order_id: od for od in (ms_c.open_orders if ms_c is not None else [])}
                for k_c, oid in enumerate(i_c.cancel_order_ids or []):
                    od = ods.get(oid)
                    cash_c = 0.0 if (od is None or od.yes_price is None) else \
                        float(od.quantity) * (float(od.yes_price) if od.is_yes_bid else 1.0 - float(od.yes_price))
                    m_c = ms_c.quote_meta.get(oid) if ms_c is not None else None
                    is_x = m_c is not None and str(m_c.strategy or "").startswith("cov:x")
                    units.append((0 if is_x else 1, -cash_c, len(units), i_c, oid))
            units.sort(key=lambda u: u[:3])
            take = units[:int(c.cov_cancel_per_loop)]
            cx_sent, cx_wait = len(take), len(units) - len(take)
            ids_of: dict[int, list[str]] = defaultdict(list)
            first: dict[int, Intent] = {}
            for _x, _c, _n, i_c, oid in take:
                ids_of[id(i_c)].append(oid)
                first.setdefault(id(i_c), i_c)
            for key_c, i_c in first.items():
                keep_i.append(dataclasses.replace(i_c, cancel_order_ids=ids_of[key_c], priority=PRIORITY_IDLE,
                                                  reason=(i_c.reason or "") + f" (A55: {cx_sent} of {cx_sent + cx_wait} cancels this "
                                                                              "loop, from leftover writes)"))
            out = keep_i
        lst = st.get("list") or {}
        self._cov_hb = {"start": st.get("start"), "stopped": st.get("stopped"), "list_at": lst.get("at"),
                        "cancels": [cx_sent, cx_wait] if int(c.cov_cancel_per_loop or 0) > 0 else None,
                        "list_next": None if lst.get("at") is None else float(lst["at"]) + c.cov_list_every_s,
                        "n_markets": [sum(1 for d in listed.values() if d["cls"] == "fav"),
                                      sum(1 for d in listed.values() if d["cls"] == "long")],
                        "markets": hb_m, "stock_cost": round(tot_cost, 2), "stock_at_bid": round(open_val, 2),
                        "at_bid": round(pnl_bid, 2), "entries_cash": round(ent_cash, 2), "entries": dict(n_rest),
                        "waiting": n_wait, "realized": round(book["realized"], 2),
                        "realized_ex": {k_: round(v, 2) for k_, v in book["realized_ex"].items()},
                        "fills": [book["entries"], book["exits"]], "fills_by_level": book["levels"], "off": off_now,
                        "trip_lines": [round(trip, 2), round(trip_b, 2)],
                        "caps": [c.cov_level_pct, c.cov_market_pct, c.cov_total_pct],
                        "race_shared": c.cov_race_shared, "room": {k_: dict(v_) for k_, v_ in room_st.items()}}
        return out

    def cov_room_markets(self) -> set[str]:
        """10-05 evening B3: the markets where coverage took the admission room (kv 'cov' room) - the monster ladders and
        the floor bids place no new YES bid there while it holds."""
        c = self.cfg.catcher
        if not (c.cov_on and c.cov_clear_room):
            return set()
        try:
            return {str(k) for k in (self.cov_state().get("room") or {})}
        except Exception:  # noqa: BLE001 - no reading: nothing blocked
            return set()

    def fixed_exits(self, states: dict[str, MarketState], un: list[Intent], mid_q: dict[str, float]) -> list[Intent]:
        """10-05 orders item 6f (872's stock), unwind.fixed_exits {exchange: [[YES price, shares], ...]}: the stock held there
        (the mid catcher's own aside) rests these orders and no other close - every other unwind order and intent of that
        market goes. What is held fills the levels from the far end (YES held: the highest offer first - a buy sweep
        takes the lowest first, so what is left belongs to the higher ones; NO held: the lowest bid first); stock past the
        listed sizes joins the level nearest the market. Not re-priced. A level the others' book already pays is sold
        into it by a take at the level's price or better (171a); the rest of an offer that would cross rests one tick
        off the book. -> the unwind intents with this market's replaced."""
        fx = {str(k_): v for k_, v in (self.cfg.unwind.fixed_exits or {}).items()}
        dead = self.__dict__.get("_dead_cash") or {}
        for ex_c, lv_c in dead.items():  # (10-06 12:2x, deploy 193: the dead-cash rule's one exit - in place of any listed here)
            fx[str(ex_c)] = lv_c
        for ex_d, lv_d in (self.__dict__.get("_dump_exit_lv") or {}).items():  # (177: a dump market's three exits a fill)
            fx.setdefault(str(ex_d), lv_d)
        for ex_t, px_t in (self.cfg.unwind.ticket_markets or {}).items():  # (A7: a ticket's one exit, or none)
            fx.setdefault(str(ex_t), [[float(px_t), 10**9]] if float(px_t or 0.0) > 0 else [])
        if not fx:
            return un
        by_ex = {ms.exchange_id: ms for ms in states.values()}
        min_q = max(1, int(self.cfg.risk.min_order_qty))
        for ex, levels in fx.items():
            ms = by_ex.get(ex)
            if ms is None or ms.status != "open":
                continue
            mq_ = mid_q
            if ex in dead and self.cfg.unwind.dead_cash_mid_in:  # (10-07 A33: the mid catcher's stock is the rule's too)
                mq_ = self.__dict__.get("_mid_q_dc") or mid_q
            pos = float(ms.position or 0.0) - float(mq_.get(ex, 0.0))
            un = [i for i in un if not (i.exchange_id == ex and (i.strategy or "").startswith(("unwind", "risk")))]
            long_yes = pos > 0
            side = "ask" if long_yes else "bid"
            lv = sorted(([round(float(p), 3), int(n)] for p, n in levels), key=lambda x: -x[0] if long_yes else x[0])
            q_left = int(abs(pos) + 1e-6)
            want: dict[float, int] = {}
            for p, n in lv:
                take = min(n, q_left)
                if take >= min_q:
                    want[p] = take
                q_left -= take
            if q_left >= min_q and lv:  # (stock past the listed sizes: with the level nearest the market)
                want[lv[-1][0]] = want.get(lv[-1][0], 0) + q_left
            mine = [od for od in ms.open_orders if od.open and od.yes_price is not None
                    and (m := ms.quote_meta.get(od.order_id)) is not None and m.strategy.startswith(("unwind", "risk"))]
            kept: set[str] = set()
            o = ms.others
            new: list[Intent] = []
            # 10-05 11:1x item 2, deploy 171a: a level the others' book already pays - their bids at or over an offer's price
            # (NO held: their asks at or under a bid's) - is sold into those orders by a take at the level's price or better,
            # as far as they reach; what they do not reach rests one tick off the book as before. Until 171a the whole
            # level was rested a tick off the book: 1077's 0.150 exit sat at 0.160 with 113,000 bid at 0.150-0.155.
            # One take a market at a time: none while the last one may still be filling (the position has not come down
            # by half of it and 180 s have not passed) - and no new resting order for that market meanwhile.
            pend = self.__dict__.setdefault("_fixed_take", {})
            pt = pend.get(ex)
            clk = float(self.clock())
            if pt is not None and (abs(pos) <= abs(pt[0]) - 0.5 * pt[1] or clk - pt[2] >= 180.0):
                pend.pop(ex, None)
                pt = None
            if pt is not None:
                continue  # (a take is in flight here: this market's orders stay as they are for now)
            taken = False
            for p, n in want.items():
                tag = f"unwind:fixed{'a' if long_yes else 'b'}{p:.3f}"
                px = p
                if o is not None and not taken:
                    lv_o = o.bids if long_yes else o.asks
                    avail = sum(float(x.quantity) for x in lv_o if float(x.quantity) > 0
                                and ((float(x.price) >= p - 1e-9) if long_yes else (float(x.price) <= p + 1e-9)))
                    tq = int(min(n, avail) + 1e-6)
                    if tq >= min_q:
                        new.append(Intent(strategy=f"unwind:fixed-take{'a' if long_yes else 'b'}{p:.3f}", market_id=ms.market_id,
                                          exchange_id=ex, fv=ms.fv.fv, fv_detail=ms.fv.as_dict(), book=book_summary(ms.book),
                                          kind="take", side=side, price=p, qty=tq, ttl_s=self.cfg.taker.ioc_ttl_s,
                                          priority=PRIORITY_TAKE,
                                          reason=((f"the dead-cash rule's exit (193) at {p:.3f}: the others " if ex in dead
                                                   else f"the strategist's exit at {p:.3f} (10-05 item 2): the others ")
                                                  + f"{'bid' if long_yes else 'offer'} {avail:,.0f} at that price or better - "
                                                  f"{tq:,} {'YES sold' if long_yes else 'NO sold (YES bought)'} into them")))
                        pend[ex] = (pos, float(tq), clk)
                        taken = True
                        n -= tq
                        if n < min_q:
                            continue  # (the whole level is taken: its resting order, if any, goes as a stray)
                if o is not None:
                    if long_yes and o.best_bid is not None and px <= o.best_bid + 1e-9:
                        px = round(o.best_bid + TICK, 3)
                    elif not long_yes and o.best_ask is not None and px >= o.best_ask - 1e-9:
                        px = round(o.best_ask - TICK, 3)
                same = [od for od in mine if ms.quote_meta[od.order_id].strategy == tag and od.order_id not in kept
                        and ("bid" if od.is_yes_bid else "ask") == side]
                ok = next((od for od in same if abs(od.yes_price - px) < 1e-9 and abs(od.quantity - n) <= 0.5), None)
                if ok is not None:
                    kept.add(ok.order_id)
                    continue
                kept.update(od.order_id for od in same)  # (replaced: the new order's cancels)
                new.append(Intent(strategy=tag, market_id=ms.market_id, exchange_id=ex, fv=ms.fv.fv, fv_detail=ms.fv.as_dict(),
                                  book=book_summary(ms.book), kind="quote", side=side, price=px, qty=n, ttl_s=0.0,
                                  priority=PRIORITY_QUOTE - 1, cancel_order_ids=[od.order_id for od in same],
                                  reason=((f"the dead-cash rule (193): {n:,} " if ex in dead else
                                           f"the strategist's exits for this stock (10-05 item 6f): {n:,} ")
                                          + f"{'YES offered' if long_yes else 'NO offered (a YES bid)'} at {p:.3f}"
                                          + (f" (resting at {px:.3f}: one tick off the book)" if abs(px - p) > 1e-9 else ""))))
            stray = [od.order_id for od in mine if od.order_id not in kept]
            if stray:
                un.append(Intent(strategy="unwind:fixed", market_id=ms.market_id, exchange_id=ex, fv=ms.fv.fv, kind="cancel",
                                 cancel_order_ids=stray, priority=PRIORITY_CANCEL,
                                 reason="this stock rests the strategist's exits only (10-05 item 6f): its other closes go"))
            un += new
        return un

    @staticmethod
    def in_ct_window(now: float, win: list) -> bool:
        """now inside the CT window [start, end) of "HH:MM" strings (it may cross midnight); False for no window"""
        if not win or len(win) != 2:
            return False
        from datetime import datetime as _dt
        from zoneinfo import ZoneInfo as _ZI

        hm = _dt.fromtimestamp(float(now), _ZI("America/Chicago")).strftime("%H:%M")
        a, z = str(win[0]), str(win[1])
        return (a <= hm < z) if a <= z else (hm >= a or hm < z)

    def off_cancels(self, states: dict[str, MarketState], intents: list[Intent], now: float | None = None) -> list[Intent]:
        """10-06 12:2x orders (deploy 195, catcher.floor_ladders_off), as changed at 14:2x: floor bids and monster ladders off
        - no new floor bid (Engine.floor_bids as frozen) or ladder level (Engine.ladders: its closes, its cancel of an order
        within 0.25 of FV and the tripwire stay while any rests). Their resting orders (floor:*, monster:* - never a ladder
        close, unwind:monster) go: where every order of ours in a market is one of them (catcher.off_cancel_whole; two or
        more), one per-market cancel-all (off:market - the executor's cancel-all, one write, only where it is safe); elsewhere
        single cancels (floor:off, monster:off). catcher.off_cancel_per_loop writes a loop, at PRIORITY_IDLE: the executor's
        last step, from the budget the loop's other writes leave - nothing else waits for them. Markets where the admission
        rule held an entry back (Engine._adm) first, then whole markets, then the largest cash if filled; none another cancel
        or replacement of this loop already targets. None in the CT window catcher.off_pause_ct (its start and end logged).
        The count is logged after the executor (Engine.off_count); heartbeat off_cancel."""
        c = self.cfg.catcher
        now = float(self.clock()) if now is None else float(now)
        have = {oid for i in intents for oid in (i.cancel_order_ids or [])}
        adm = self.__dict__.get("_adm") or {}
        held = {str(ex) for ex, s in adm.items() if isinstance(s, dict) and float(s.get("held") or 0) > 0}
        units: list[tuple] = []
        n_f = n_m = n_whole = 0
        for ms in states.values():
            mine = [od for od in ms.open_orders if od.open]
            offs = []
            for od in mine:
                m = ms.quote_meta.get(od.order_id)
                s = (m.strategy or "") if m is not None else ""
                if s.startswith(("floor:", "monster:")) and od.order_id not in have:
                    px = od.yes_price
                    offs.append((od, s, float(od.quantity) * ((px if od.is_yes_bid else 1.0 - px) if px is not None else 0.0)))
            if not offs:
                continue
            nf_ = sum(1 for x in offs if x[1].startswith("floor:"))
            n_f += nf_
            n_m += len(offs) - nf_
            h_ = 0 if ms.exchange_id in held else 1
            if c.off_cancel_whole and len(offs) >= 2 and len(offs) == len(mine):
                n_whole += 1
                units.append((h_, 0, -sum(x[2] for x in offs), ms.exchange_id, "whole", ms, offs))
            else:
                units += [(h_, 1, -x[2], ms.exchange_id, "single", ms, [x]) for x in offs]
        units.sort(key=lambda u: u[:4])
        paused = self.in_ct_window(now, c.off_pause_ct)
        was = bool(self.__dict__.get("_off_paused"))
        if paused != was and units:
            self.store.log("INFO", f"floor bids and monster ladders off (195): their cancels "
                                   + (f"pause ({c.off_pause_ct[0]}-{c.off_pause_ct[1]} CT) with {n_f + n_m} orders left "
                                      f"({n_f} floor, {n_m} monster; {n_whole} markets whole)" if paused
                                      else f"resume with {n_f + n_m} orders left ({n_f} floor, {n_m} monster)"))
        self._off_paused = paused
        n = 0 if paused else max(0, int(c.off_cancel_per_loop))
        out: list[Intent] = []
        for k, (h_, _w, ncash, ex, what, ms, xs) in enumerate(units[:n]):
            ids = [od.order_id for od, _s, _c in xs]
            nf_ = sum(1 for _o, s, _c in xs if s.startswith("floor:"))
            note = ", an entry held by the admission rule here" if h_ == 0 else ""
            if what == "whole":
                out.append(Intent(strategy="off:market", market_id=ms.market_id, exchange_id=ex, fv=ms.fv.fv, kind="cancel",
                                  cancel_order_ids=ids, priority=PRIORITY_IDLE,
                                  sizing={"cancel_market": True, "floor": nf_, "monster": len(ids) - nf_},
                                  reason=(f"floor bids and monster ladders off (10-06 12:2x/14:2x, deploy 195): every order "
                                          f"of ours here is one of them - one cancel-all for its {len(ids)} ({nf_} floor, "
                                          f"{len(ids) - nf_} monster; {-ncash:,.0f} if filled{note})")))
            else:
                od, s, cash_ = xs[0]
                kind = "floor" if s.startswith("floor:") else "monster"
                out.append(Intent(strategy=f"{kind}:off", market_id=ms.market_id, exchange_id=ex, fv=ms.fv.fv, kind="cancel",
                                  cancel_order_ids=ids, priority=PRIORITY_IDLE,
                                  reason=(f"floor bids and monster ladders off (10-06 12:2x/14:2x, deploy 195): {s} "
                                          f"({cash_:,.0f} if filled{note}) - {k + 1} of {len(units)} writes left")))
        self._off_hb = {"resting": n_f + n_m, "floor": n_f, "monster": n_m, "whole_markets": n_whole,
                        "writes_left": len(units), "held_markets": len(held & {u[3] for u in units}),
                        "sent_for": len(out), "per_loop": n, "paused": paused, "cancelled": None,
                        "total": int(self.__dict__.get("_off_total") or 0)}
        return out

    def off_count(self, intents: list[Intent]) -> None:
        """10-06 12:2x orders (deploy 195, 14:2x's log): after the executor, the markets cancelled whole, the single
        cancels and the orders left - logged each loop with cancels sent for; the heartbeat's off_cancel."""
        hb = self.__dict__.get("_off_hb")
        if not hb or hb.get("cancelled") is not None:
            return
        mine = [i for i in intents if i.strategy in ("floor:off", "monster:off", "off:market")]
        done = [i for i in mine if i.status in ("done", "cancelled")]
        whole = [i for i in done if i.strategy == "off:market"]
        singles = [i for i in done if i.strategy != "off:market"]
        n_whole_o = sum(len(i.cancel_order_ids or []) for i in whole)
        n_gone = n_whole_o + len(singles)
        self._off_total = int(self.__dict__.get("_off_total") or 0) + n_gone
        hb.update(cancelled=n_gone, whole=len(whole), whole_orders=n_whole_o, singles=len(singles),
                  deferred=sum(1 for i in mine if i.status == "deferred"), total=self._off_total,
                  left=max(0, int(hb["resting"]) - n_gone))
        if mine:
            self.store.log("INFO", f"floor bids and monster ladders off (195): {len(whole)} markets cancelled whole "
                                   f"({n_whole_o} orders), {len(singles)} singles this loop, of {len(mine)} writes sent for; "
                                   f"{hb['left']} orders left ({hb['floor']} floor, {hb['monster']} monster before this loop); "
                                   f"{self._off_total} since the start", whole=len(whole), singles=len(singles),
                           left=hb["left"])

    def fades_off(self, states: dict[str, MarketState]) -> list[Intent]:
        """10-06 12:2x orders (deploy 193, catcher.fade_entries_off): the fade entries resting (catcher:wall-f*) are
        cancelled; no new one is planned (Engine._catchers)."""
        out: list[Intent] = []
        for ms in states.values():
            ids = [od.order_id for od in ms.open_orders if od.open and (m := ms.quote_meta.get(od.order_id)) is not None
                   and (m.strategy or "").startswith("catcher:wall-f")]
            if ids:
                out.append(Intent(strategy="catcher:fade-off", market_id=ms.market_id, exchange_id=ms.exchange_id,
                                  fv=ms.fv.fv, kind="cancel", cancel_order_ids=ids, priority=PRIORITY_CANCEL,
                                  reason="fade entries off (10-06 12:2x, deploy 193)"))
        return out

    def _dead_state(self) -> dict:
        st = self.__dict__.get("_dead_st")
        if st is None:
            try:
                row = self.store.one("SELECT value FROM kv WHERE key='dead_cash'")
                st = json.loads(row["value"]) if row and row["value"] else {}
            except Exception:  # noqa: BLE001 - no reading: a fresh start
                st = {}
            st.setdefault("mk", {})
            self._dead_st = st
        return st

    def _dead_save(self, st: dict, now: float) -> None:
        self._dead_st = st
        self._dead_cut_saved = st.get("cut_at")  # (10-07 A43: the last cut's time as kv holds it)
        try:
            self.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('dead_cash', ?, ?)",
                               (json.dumps(st), now))
        except Exception as e:  # noqa: BLE001
            log.warning("dead cash: its state not saved (%s)", e)

    def dead_mid_q(self, states: dict[str, MarketState], now: float, mid_q: dict[str, float]) -> dict[str, float]:
        """10-07 08:5x orders A33 (unwind.dead_cash_mid_in): the plays' books the dead-cash rule and its 24 h test leave aside -
        without the mid catcher's own when its lots are in the rule's scope (coverage's, the standing ladder's, B7's and
        B8's stay aside). Off: the books as given."""
        if not self.cfg.unwind.dead_cash_mid_in:
            return mid_q
        own = dict(self._isolated_map("mid book", lambda: self.mid_book(states, now)["q"]) or {})
        return {k_: float(v_) - float(own.get(k_, 0.0)) for k_, v_ in mid_q.items()}

    def dead_test(self, now: float) -> dict[tuple[str, str], dict]:
        """10-06 12:2x orders: each held side's age and its exits' last fill - {(exchange, 'YES'|'NO'): {"age_h": the
        oldest open lot's age, "exit_h": hours since its last closing fill (a YES sold for YES held, a YES bought for NO
        held), None when never}} from the lot ledger, and the fills from fill_edges and own_fills both (the platform's
        fills feed can freeze for hours: own_fills holds ours from the orders' results); cached 5 minutes."""
        c = self.__dict__.get("_dead_test_c")
        if c is not None and 0 <= now - c[0] < 300.0:
            return c[1]
        res: dict[tuple[str, str], dict] = {}
        try:
            opened = {(str(r["exchange_id"]), str(r["side"])): float(r["o"] or now) for r in self.store.query(
                "SELECT exchange_id, side, MIN(opened_at) o FROM lot_ledger WHERE gone_at IS NULL GROUP BY exchange_id, side")}
        except Exception as e:  # noqa: BLE001 - no reading: nothing is known to be old
            log.warning("dead cash: the 24 h test has no reading (%s)", e)
            return {}
        last: dict[tuple[str, str], float] = {}
        n_src = 0
        for tbl in ("fill_edges", "own_fills"):
            try:
                for r in self.store.query(f"SELECT exchange_id, side, MAX(ts) t FROM {tbl} GROUP BY exchange_id, side"):
                    k_ = (str(r["exchange_id"]), str(r["side"]))
                    last[k_] = max(last.get(k_, 0.0), float(r["t"] or 0.0))
                n_src += 1
            except Exception as e:  # noqa: BLE001 - that source missing: the other one
                log.warning("dead cash: no %s reading (%s)", tbl, e)
        if not n_src:
            return {}
        for (ex, sd), o in opened.items():
            lx = last.get((ex, "sell" if sd == "YES" else "buy"))
            res[(ex, sd)] = {"age_h": (now - o) / 3600.0, "exit_h": None if lx is None else (now - lx) / 3600.0}
        self._dead_test_c = (now, res)
        return res

    @staticmethod
    def _tick_up(x: float) -> float:
        """the grid price at or over x (its own contract's price)"""
        import math

        return round(math.ceil(round(x / TICK, 6) - 1e-9) * TICK, 3)

    def locked_cash(self, states: dict[str, MarketState], now: float, bankroll_bid: float,
                    mid_q: dict[str, float]) -> dict | None:
        """10-06 12:2x orders: the locked-cash line - the positions unwind.dead_cash_h+ hours old with no exit fill in that
        time (Engine.dead_test; the plays' own books aside): their cost, value at bid for our size and share of the
        bankroll at bid, by market. None without a reading."""
        u = self.cfg.unwind
        test = self.dead_test(now)
        if not test:
            return None
        mk: dict[str, dict] = {}
        for ms in states.values():
            ex = ms.exchange_id
            pos = float(ms.position or 0.0) - float(mid_q.get(ex, 0.0))
            if abs(pos) < 1.0 or ms.avg_cost is None:
                continue
            sd = "YES" if pos > 0 else "NO"
            t = test.get((ex, sd))
            if t is None or t["age_h"] < u.dead_cash_h or (t["exit_h"] is not None and t["exit_h"] < u.dead_cash_h):
                continue
            q = abs(pos)
            mk[ex] = {"side": sd, "shares": round(q), "cost": round(q * float(ms.avg_cost), 2),
                      "at_bid": round(self.own_size_value(ms, sd, q), 2), "age_h": round(t["age_h"], 1),
                      "exit_h": None if t["exit_h"] is None else round(t["exit_h"], 1)}
        cost = sum(v["cost"] for v in mk.values())
        return {"n": len(mk), "cost": round(cost, 2), "at_bid": round(sum(v["at_bid"] for v in mk.values()), 2),
                "pct": round(100.0 * cost / bankroll_bid, 2) if bankroll_bid > 0 else None, "markets": mk}

    def dead_cash(self, states: dict[str, MarketState], now: float, bankroll_bid: float,
                  mid_q: dict[str, float], cash: float | None = None) -> dict[str, list]:
        """10-06 12:2x orders (deploy 193), the dead-cash rule (unwind.dead_cash_*): the book - unwind.dead_cash_markets and,
        with dead_cash_auto, every position the locked-cash test finds (Engine.locked_cash), less dump-size stock under 177
        (this loop's Engine.dump_exit_levels) and ticket stock - each resting one exit, at cost + 1 tick to start (its own
        contract's price on the grid), stepping one tick toward that contract's best bid every dead_cash_step_h hours (the
        oldest every dead_cash_step_fast_h while the book's positions dead_cash_h+ old pass dead_cash_cap_pct of the
        bankroll at bid at cost) until it rests at the best bid. -> {exchange: [[YES price, all its shares]]} for
        Engine.fixed_exits, which sells into the book where it pays that and never crosses. kv 'dead_cash'; heartbeat
        dead_cash and locked; each join, step and leave logged. 10-07 A33, each off by default: dead_cash_dump_h - dump-size
        stock is excepted only for that many hours after its last exit fill (with none, while its oldest open lot is
        younger), heartbeat dump_in; dead_cash_flip_out - a named market whose position changes sides is seen out (done);
        dead_cash_mid_in - the caller passes the plays' books without the mid catcher's (Engine.plan). 10-07 A37b,
        dead_cash_plays: a market holding an open lot of a listed play (by its origin's tag) on the side held joins as a
        named market does. 10-07 A36, dead_cash_step_gate: a position steps only while free cash (`cash`) is under
        dead_cash_step_cash_pct of the bankroll at bid, or while its value at Kalshi is under its cost; otherwise it rests
        at cost + 1 tick, its steps reset (heartbeat gate per market). 10-07 A43, dead_cash_step_cash_cut_m: the cash
        condition is A20's record instead - a cheap-side bid or a ladder entry cut by free cash within that many minutes
        (the sizing runs after this rule in the loop, so the records read are the last loop's; kv cut_at across a restart;
        heartbeat cash_cond)."""
        u = self.cfg.unwind
        st = self._dead_state()
        mk = st["mk"]
        changed = False
        locked = self.locked_cash(states, now, bankroll_bid, mid_q)
        self._locked_hb = locked
        lk = (locked or {}).get("markets") or {}
        tickets = {str(k) for k in (u.ticket_markets or {})}
        dump_ex = {str(k) for k in (self.__dict__.get("_dump_exit_lv") or {})}
        hold_ = set(self.hold_markets(now))  # (10-11 21:1x A3: 193 never touches hold stock - named, by its hours or by A45)
        exc = dump_ex | tickets | hold_
        named = {str(x) for x in (u.dead_cash_markets or [])}
        done = st.setdefault("done", {})  # (named markets the rule saw out: "applies now" - again only by the 24 h test)
        test = self.dead_test(now)
        by_ex = {ms.exchange_id: ms for ms in states.values()}
        dump_h = float(u.dead_cash_dump_h or 0.0)
        dump_h_mk = {str(k_): float(v_) for k_, v_ in (u.dead_cash_dump_h_by_market or {}).items()}
        dump_in: list[str] = []
        if dump_h > 0 or dump_h_mk:  # (10-07 A33: dump-size stock is outside only for dump_h hours after its last exit fill)
            for ex in sorted(dump_ex - tickets - hold_):
                dh = dump_h_mk.get(ex, dump_h)  # (10-08 A45: a market's own dump_h - 1074's 72)
                if dh <= 0:
                    continue
                ms = by_ex.get(ex)
                pos = 0.0 if ms is None else float(ms.position or 0.0) - float(mid_q.get(ex, 0.0))
                t = test.get((ex, "YES" if pos > 0 else "NO")) if abs(pos) >= 1.0 else None
                if t is not None and (t["exit_h"] if t["exit_h"] is not None else t["age_h"]) >= dh:
                    exc.discard(ex)
                    dump_in.append(ex)
        flip_out = bool(u.dead_cash_flip_out)
        plays = tuple(str(x) for x in (u.dead_cash_plays or []) if str(x))
        tagged: dict[tuple[str, str], str] = {}
        if plays:  # (10-07 A37b: the markets and sides holding an open lot of a listed play)
            try:
                for r in self.store.query("SELECT exchange_id, side, origin FROM lot_ledger WHERE gone_at IS NULL AND q_now > 0"):
                    og = str(r["origin"] or "")
                    if og.startswith(plays):
                        tagged.setdefault((str(r["exchange_id"]), str(r["side"])), next(p for p in plays if og.startswith(p)))
            except Exception as e:  # noqa: BLE001 - no ledger reading: by the name and the 24 h test only
                log.warning("dead cash: no lot ledger for its plays (%s)", e)
        want: dict[str, tuple] = {}
        by_tag: dict[str, str] = {}
        for ex, ms in by_ex.items():
            if ex in exc:
                continue
            tag_in = any(k_[0] == ex for k_ in tagged)
            if not (tag_in or (ex in named and ex not in done) or (u.dead_cash_auto and ex in lk)):
                continue
            pos = float(ms.position or 0.0) - float(mid_q.get(ex, 0.0))
            if abs(pos) < 1.0 or ms.avg_cost is None or ms.status != "open":
                continue
            sd = "YES" if pos > 0 else "NO"
            tg = tagged.get((ex, sd))
            if tg is None and not ((ex in named and ex not in done) or (u.dead_cash_auto and ex in lk)):
                continue  # (a listed play's lot on the other side only: not this position)
            if tg is not None:
                by_tag[ex] = tg
            if flip_out and ex in named and ex not in done and (mk.get(ex) or {}).get("side") not in (None, sd):
                # (10-07 A33, unwind.dead_cash_flip_out: a named market changed sides - the rule's stock is seen out)
                old_sd = mk.pop(ex).get("side")
                done[ex] = now
                changed = True
                self.store.log("INFO", f"dead cash (193): {ex} changed sides ({old_sd} -> {sd}) - the rule's stock is seen out "
                                       "(A33); named, it joins again only by the 24 h test", exchange=ex)
                if not (u.dead_cash_auto and ex in lk):
                    continue
            t = test.get((ex, sd)) or {}
            want[ex] = (sd, abs(pos), float(ms.avg_cost), float(t.get("age_h") or 0.0))
        cap = max(0.0, bankroll_bid) * u.dead_cash_cap_pct / 100.0
        # 10-08 A45: the pinned dump markets' stock steps every dead_cash_pin_step_h, outside the cap's acceleration
        pin_slow = ({str(x) for x in (self.cfg.catcher.dump_pin or [])} & set(want)
                    if float(u.dead_cash_pin_step_h or 0.0) > 0 else set())
        aged = sorted(((a, ex) for ex, (_sd, _q, _ac, a) in want.items() if a >= u.dead_cash_h and ex not in pin_slow),
                      reverse=True)
        tot = sum(want[ex][1] * want[ex][2] for _a, ex in aged)
        fast: set[str] = set()
        for _a, ex in aged:  # (the oldest step faster until the rest of the old ones fit under the cap)
            if tot <= cap + 1e-9:
                break
            fast.add(ex)
            tot -= want[ex][1] * want[ex][2]
        out: dict[str, list] = {}
        hb: dict[str, dict] = {}

        def step_h(ex_: str) -> float:  # (10-08 A45: a pinned dump market's own step; else hourly when fast, else 2 h)
            if ex_ in pin_slow:
                return float(u.dead_cash_pin_step_h)
            return float(u.dead_cash_step_fast_h if ex_ in fast else u.dead_cash_step_h)

        # 10-07 A36's cash condition, once for the book: free cash under dead_cash_step_cash_pct of the bankroll at bid; with
        # A38's buffer (dead_cash_step_cash_close_pct over it) once open it shuts only over the higher line
        cpct = None if (cash is None or bankroll_bid <= 0) else 100.0 * float(cash) / float(bankroll_bid)
        lo_c, hi_c = float(u.dead_cash_step_cash_pct), float(u.dead_cash_step_cash_close_pct or 0.0)
        c_was = bool(st.get("cash_open"))
        cut_m = float(u.dead_cash_step_cash_cut_m or 0.0)
        cut_ago = None
        if cut_m > 0:
            # 10-07 A43: the cash condition is A20's record, in place of the line - a cheap-side bid or a ladder entry that
            # free cash cut within cut_m minutes (each record with its time; this rule runs before the sizing in the loop)
            for rec_, at_ in ((self.__dict__.get("_bid_cuts"), self.__dict__.get("_bid_cuts_at")),
                              (self.__dict__.get("_ladder_cuts"), self.__dict__.get("_ladder_cuts_at"))):
                hit_ = sorted(k_ for k_, r_ in (rec_ or {}).items() if (r_ or {}).get("by") == "free cash")
                last_ = float(st.get("cut_at") or 0.0)
                if at_ is None or not hit_ or float(at_) <= last_ + 1e-6:
                    continue
                if float(at_) - float(self.__dict__.get("_dead_cut_saved") or 0.0) >= 300.0:
                    changed = True  # (its time kept in kv at most every 5 minutes while the cuts go on)
                st["cut_at"], st["cut_by"] = float(at_), hit_[0]
            if st.get("cut_at") is not None:
                cut_ago = max(0.0, now - float(st["cut_at"])) / 60.0
            c_open = cut_ago is not None and cut_ago <= cut_m + 1e-9
            if not c_open and self.__dict__.get("_bid_cuts_at") is None and self.__dict__.get("_ladder_cuts_at") is None:
                # (no sizing yet in this process - the record not read: where it decides, a position holds as it is, no
                # step and no reset to cost + 1 tick, until the first loop's record; kv's cut_at decides where it is fresh)
                c_open = None
                if not self.__dict__.get("_dead_unread_said"):
                    self._dead_unread_said = True
                    self.store.log("INFO", "dead cash (193): A43's cash condition is not read yet (no sizing since the "
                                           "start) - where it decides, the positions hold as they are for this loop")
        elif cpct is None:
            c_open = False if hi_c <= lo_c else c_was  # (no reading: the line alone says shut; the buffer keeps its state)
        elif hi_c > lo_c:
            c_open = (cpct <= hi_c + 1e-9) if c_was else (cpct < lo_c - 1e-9)
        else:
            c_open = cpct < lo_c - 1e-9
        if u.dead_cash_step_gate and c_open is not None and c_open != c_was:
            st["cash_open"] = c_open
            changed = True
            if cut_m > 0:
                last_txt = "none on record" if cut_ago is None else f"the last {cut_ago:.0f} min ago"
                self.store.log("INFO", f"dead cash (193): the cash condition " + (
                    f"opens - free cash cut {st.get('cut_by')} {cut_ago:.0f} min ago" if c_open else
                    f"shuts - no cheap-side bid or ladder entry cut by free cash in {cut_m:g} min ({last_txt})")
                    + " (A43: A20's record)")
            elif hi_c > lo_c:
                self.store.log("INFO", f"dead cash (193): the cash condition " + (
                    f"opens - free cash {cpct:.1f}% of the bankroll at bid, under {lo_c:g}%" if c_open else
                    f"shuts - free cash {cpct:.1f}% of the bankroll at bid, over {hi_c:g}%") + " (A38's buffer)")
        for ex, (sd, q, ac, age) in sorted(want.items()):
            ms = by_ex[ex]
            s = mk.get(ex)
            if s is not None and s.get("gone_since") is not None:  # (back within its 10 minutes: as it was)
                s.pop("gone_since", None)
                changed = True
            if s is None or s.get("side") != sd:
                px0 = self._tick_up(ac + TICK)
                s = {"side": sd, "since": now, "px0": px0, "px": px0, "steps": 0, "last_step": now, "cost": round(ac, 5)}
                mk[ex] = s
                changed = True
                self.store.log("INFO", f"dead cash (193): {ex} {q:,.0f} {sd} at cost {ac:.4f} ({age:.0f} h old"
                                       + (", named" if ex in named else (f", by its play's tag {by_tag[ex]} (A37)" if ex in by_tag
                                                                        else ", no exit fill in its hours")) + f") - its exit at "
                                       f"{px0:.3f} (cost + 1 tick), one tick toward the best bid each "
                                       f"{step_h(ex):g} h" + (" (a pinned dump market, A45)" if ex in pin_slow else ""),
                                       exchange=ex)
            o = ms.others
            fl = None
            if o is not None:
                fl = (o.best_bid if sd == "YES" else (None if o.best_ask is None else round(1.0 - float(o.best_ask), 3)))
            per = step_h(ex) * 3600.0
            px = float(s["px"])
            gate = None
            if u.dead_cash_step_gate:  # 10-07 12:5x A36: it steps only while cash is short or Kalshi values it under cost
                aside = abs(float(mid_q.get(ex, 0.0) or 0.0)) >= 1.0
                cost_g = float(s.get("cost") or ac) if aside else float(ac)
                f_ = ms.fv.fv if (ms.fv is not None and ms.fv.has_fv and not ms.fv.stale) else None
                kv_ = None if f_ is None else (float(f_) if sd == "YES" else 1.0 - float(f_))
                k_open = kv_ is not None and kv_ < cost_g - 1e-9
                if c_open is None and (k_open if u.dead_cash_step_need_both else not k_open):
                    g_open = None  # (A43: the cash condition decides and is not read yet - it holds: no step, no reset)
                else:
                    g_open = (bool(c_open) and k_open) if u.dead_cash_step_need_both else (bool(c_open) or k_open)
                rest_px = self._tick_up(cost_g + TICK)
                gate = {"open": g_open, "cash_pct": None if cpct is None else round(cpct, 1),
                        "line_pct": None if cut_m > 0 else u.dead_cash_step_cash_pct,
                        "close_pct": hi_c if (hi_c > lo_c and cut_m <= 0) else None,
                        "cash_open": c_open, "kalshi": None if kv_ is None else round(kv_, 4),
                        "cost": round(cost_g, 4), "rest": rest_px, "both": bool(u.dead_cash_step_need_both),
                        "cut_m": cut_m or None, "cut_ago_m": None if cut_ago is None else round(cut_ago, 1)}  # (A43)
                if g_open is not None and s.get("gate_open") is not g_open:
                    s["gate_open"] = g_open
                    changed = True
                    c_txt = "?" if cpct is None else f"{cpct:.1f}"
                    k_txt = "?" if kv_ is None else f"{kv_:.4f}"
                    what = ("steps toward the best bid" if g_open
                            else f"rests at cost + 1 tick, {rest_px:.3f}, without stepping")
                    if cut_m > 0:  # (A43: the record's last cut by free cash)
                        ago_txt = "none on record" if cut_ago is None else f"{cut_ago:.0f} min ago"
                        c_why = f"A43: the last bid cut by free cash {ago_txt}, the window {cut_m:g} min"
                    else:
                        c_why = f"A36: free cash {c_txt}% of the bankroll at bid, line {u.dead_cash_step_cash_pct:g}%"
                    self.store.log("INFO", f"dead cash (193): {ex} {what} ({c_why}; at Kalshi {k_txt} against its cost "
                                           f"{cost_g:.4f}" + ("; both needed" if u.dead_cash_step_need_both else "") + ")",
                                   exchange=ex)
                if g_open is False:
                    if abs(px - rest_px) > 1e-9 or int(s.get("steps") or 0):
                        s.update(px=rest_px, steps=0)
                        changed = True
                    s["last_step"] = now  # (the step clock runs only while the gate is open)
                    px = rest_px
            if (gate is None or gate["open"]) and fl is not None and px > float(fl) + 1e-9 \
                    and now - float(s["last_step"]) >= per - 1e-6:
                px_n = max(round(float(fl), 3), round(px - TICK, 3))
                s.update(px=px_n, steps=int(s.get("steps") or 0) + 1, last_step=now)
                changed = True
                self.store.log("INFO", f"dead cash (193): {ex} its exit steps {px:.3f} -> {px_n:.3f} ({sd}; the best bid "
                                       f"{float(fl):.3f})", exchange=ex)
                px = px_n
            yp = round(px if sd == "YES" else 1.0 - px, 3)
            out[ex] = [[yp, 10**9]]
            hb[ex] = {"side": sd, "shares": round(q), "cost": round(q * ac, 2), "px": round(px, 3), "yes_px": yp,
                      "px0": s.get("px0"), "steps": s.get("steps"), "fast": ex in fast, "age_h": round(age, 1),
                      "next_step_in_m": round(max(0.0, per - (now - float(s["last_step"]))) / 60.0),
                      "gate": gate, "by_tag": by_tag.get(ex), "pinned": ex in pin_slow}
        for ex in [k for k in mk if k not in want]:
            g = mk[ex].get("gone_since")
            if g is None:  # (not found this loop: it leaves after 10 minutes - one bad position read keeps its clock)
                mk[ex]["gone_since"] = now
                changed = True
                continue
            if now - float(g) < 600.0:
                continue
            self.store.log("INFO", f"dead cash (193): {ex} leaves the rule (its stock sold, excepted, or no longer named or "
                                   f"found, for 10 minutes)" + (" - named, it joins again only by the 24 h test" if ex in named
                                                                 else ""), exchange=ex)
            mk.pop(ex, None)
            if ex in named:
                done[ex] = now
            changed = True
        if changed:
            self._dead_save(st, now)
        self._dead_hb = {"markets": hb, "cap": round(cap, 2), "fast": sorted(fast), "auto": bool(u.dead_cash_auto),
                         "named": sorted(named), "dump_in": dump_in, "plays": list(plays),
                         # (10-07 A36/A38/A43: the book's cash condition this loop - the line's or the record's)
                         "cash_cond": None if not u.dead_cash_step_gate else {
                             "open": c_open, "cash_pct": None if cpct is None else round(cpct, 1),
                             "cut_m": cut_m or None, "cut_ago_m": None if cut_ago is None else round(cut_ago, 1),
                             "cut_by": st.get("cut_by") if cut_m > 0 else None}}
        return out

    def fixed_exit_markets(self) -> set[str]:
        """10-06 11:1x orders item 10: the markets whose stock rests fixed exits - the strategist's (unwind.fixed_exits:
        1000, 872) and a dump market's three a fill (this loop's Engine.dump_exit_levels). Their fixed bids or offers count
        as exits in every list."""
        return ({str(k) for k in (self.cfg.unwind.fixed_exits or {})}
                | {str(k) for k in (self.__dict__.get("_dump_exit_lv") or {})}
                | {str(k) for k in (self.cfg.unwind.ticket_markets or {})}
                | {str(k) for k in (self.__dict__.get("_dead_cash") or {})})

    def noexit_old(self, states: dict[str, MarketState], now: float) -> dict[str, dict]:
        """10-05 11:15 orders item 5d: the stock held unwind.noexit_max_age_h+ hours with no exit expected (this loop's
        Engine._noexit: no recovery price) -> {exchange: {side, shares, cost, at_bid (walked down the others' book for
        that size), at_kalshi}} from the lot ledger's open lots. No rule sells it; the reports list it."""
        h = float(self.cfg.unwind.noexit_max_age_h or 0.0)
        todo = dict(self.__dict__.get("_noexit") or {})
        # 10-06 11:1x orders item 10: a market's fixed exits (unwind.fixed_exits, a dump market's three a fill) are exits -
        # its stock is not on this list (1000's NO behind its three fixed bids)
        fx = self.fixed_exit_markets()
        todo = {ex_: v for ex_, v in todo.items() if ex_ not in fx}
        if h <= 0 or not todo:
            return {}
        from . import ledger

        by_ex = {ms.exchange_id: ms for ms in states.values()}
        out: dict[str, dict] = {}
        try:
            lots = ledger.open_lots(self.store)
        except Exception:  # noqa: BLE001 - no ledger: nothing is known to be old (the rule's other limits still hold)
            return {}
        for r in lots:
            ex = str(r["exchange_id"])
            if ex not in todo or ex not in by_ex or str(r["side"]) != todo[ex][0]:
                continue
            if now - float(r["opened_at"] or now) < h * 3600.0:
                continue
            d = out.setdefault(ex, {"side": todo[ex][0], "shares": 0.0, "cost": 0.0})
            d["shares"] += float(r["q_now"] or 0.0)
            d["cost"] += ledger.lot_cost(r)
        for ex, d in out.items():
            ms = by_ex[ex]
            f = ms.fv.fv
            d["shares"] = min(d["shares"], abs(float(ms.position or 0.0)))
            d["at_bid"] = round(self.own_size_value(ms, d["side"], d["shares"]), 2)
            d["at_kalshi"] = None if f is None else round(d["shares"] * (f if d["side"] == "YES" else 1.0 - f), 2)
            d["shares"], d["cost"] = round(d["shares"]), round(d["cost"], 2)
        return out

    def dump_reach_h(self, ms: MarketState, now: float, hours: float) -> dict | None:
        """10-06 11:1x orders (deploy 190): one market's sweeps of catcher.sweep_min_shares+ over the last `hours` of the
        tape, counted as Engine.flow_reach counts them - the median reach of its dumps under the FV of their time and of
        its buy sweeps over it, re-anchored to the FV now: {"bid": the YES bid where the dumps reach, "ask": the YES offer
        where the buy sweeps reach (None without such sweeps), "n_dump", "n_buy", "dn", "up"}. Cached 5 minutes a market."""
        import statistics

        f = ms.fv.fv
        if f is None:
            return None
        ex = ms.exchange_id
        cache = self.__dict__.setdefault("_dump_reach_h", {})
        hit = cache.get(ex)
        if hit is not None and 0 <= now - hit[0] < 300 and hit[1] == hours:
            d = hit[2]
        else:
            t1 = self.tape_now(now)
            try:
                rows = self.store.query("SELECT ts, price, size FROM t_trades WHERE exchange_id=? AND ts > ? AND ts <= ? "
                                        "ORDER BY ts, trade_id", (ex, t1 - hours * 3600.0, t1))
            except Exception:  # noqa: BLE001 - no tape: no reach
                rows = []
            dn: list[float] = []
            up: list[float] = []
            for t0, ext, _sz, dr in self.market_sweeps(ex, [(r["ts"], r["price"], float(r["size"])) for r in rows]):
                fr = self.store.one("SELECT fv FROM fv_log WHERE market_id=? AND ts <= ? AND fv IS NOT NULL "
                                    "ORDER BY ts DESC LIMIT 1", (ms.market_id, t0))
                if fr is None:
                    continue
                f0 = float(fr["fv"])
                if dr > 0:
                    up.append(float(ext) - f0)
                else:
                    dn.append(f0 - float(ext))
            d = {"dn": statistics.median(dn) if dn else None, "up": statistics.median(up) if up else None,
                 "n_dump": len(dn), "n_buy": len(up)}
            cache[ex] = (now, hours, d)
        out = dict(d)
        out["bid"] = None if d["dn"] is None else round(bid_price(round(f - d["dn"], 6)), 3)
        out["ask"] = None if d["up"] is None else round(ask_price(round(f + d["up"], 6)), 3)
        return out

    def dump_pin_level(self, ms: MarketState, now: float):
        """10-06 11:1x orders (deploy 190): the cheap side's dump bid in a pinned market (catcher.dump_pin_reach) whose
        entry formula has no bracket - a Level at the market's median dump reach over catcher.dump_pin_reach_h
        (Engine.dump_reach_h): YES cheap, a YES bid where its dumps reach; NO cheap, a YES offer (a NO bid) where the YES
        buy sweeps reach - one tick inside the others' book at most. Sized later as every dump-size bid. None when neither
        side is cheap or no such sweep printed. Each market's state goes on the heartbeat (dump_pin_reach)."""
        c = self.cfg.catcher
        ex = ms.exchange_id
        hb = self.__dict__.setdefault("_pin_reach_hb", {})
        side = catcher.cheap_side(ms, self.cfg)
        f = ms.fv.fv
        if side is None or f is None:
            hb[ex] = {"why": "neither side cheap" if side is None else "no FV"}
            return None
        r = self.dump_reach_h(ms, now, c.dump_pin_reach_h)
        px = None if r is None else (r["bid"] if side == "bid" else r["ask"])
        if px is None:
            hb[ex] = {"why": f"no {'dump' if side == 'bid' else 'buy sweep'} in {c.dump_pin_reach_h:g} h"}
            return None
        o = ms.others
        if o is not None:  # never cross the book: rest one tick inside it
            if side == "bid" and o.best_ask is not None and px >= o.best_ask - 1e-9:
                px = round(o.best_ask - TICK, 3)
            elif side == "ask" and o.best_bid is not None and px <= o.best_bid + 1e-9:
                px = round(o.best_bid + TICK, 3)
        if not (0.005 - 1e-9 <= px <= 0.995 + 1e-9):
            hb[ex] = {"why": f"{px:.3f} off the grid"}
            return None
        n = int(r["n_dump"] if side == "bid" else r["n_buy"])
        med = float(r["dn"] if side == "bid" else r["up"])
        hb[ex] = {"side": "YES" if side == "bid" else "NO", "px": round(px, 3), "n": n, "median_pts": round(100.0 * med, 2),
                  "fv": round(f, 4)}
        last = self.__dict__.setdefault("_pin_reach_logged", {})
        if now - float(last.get(ex, 0.0)) >= 1800.0:
            last[ex] = now
            self.store.log("INFO", f"dump size, pinned with no bracket (190): {ex} its dump bid at {px:.3f} - the median "
                                   f"reach of its {n} {'dumps' if side == 'bid' else 'buy sweeps'} over "
                                   f"{c.dump_pin_reach_h:g} h ({100.0 * med:+.1f} pts from the FV of their time, FV now "
                                   f"{f:.4f})", exchange=ex)
        return catcher.Level(f"catcher:wall-c{'b' if side == 'bid' else 'a'}{px:.3f}", side, px,
                             (f - px) if side == "bid" else (px - f), "wall", want=10**9,
                             note=(f"dump size, pinned with no bracket (10-06 11:1x, deploy 190): its "
                                   f"{'dumps' if side == 'bid' else 'buy sweeps'} over {c.dump_pin_reach_h:g} h reach "
                                   f"{px:.3f} (the median of {n})"),
                             first=True, weight=1.0, rank=(-1, -float(n)), ev=0.0, roch=None)

    def dump_exit_levels(self, states: dict[str, MarketState], now: float) -> dict[str, list]:
        """10-05 17:2x orders item 13 (deploy 177): in a dump market (the list, 1077 pinned) the cheap side's stock rests
        three exits a fill - each open lot of the cheap side's (lot ledger, origin catcher:wall-c*, the position's side)
        puts a third of its size at its cost x each of unwind.dump_exit_mults (+11%, +18.5%, +30%: 0.150, 0.160 and 0.175
        on 0.135), the nearest grid price and at least a tick over its cost -> {exchange: [[YES price, shares], ...]} for
        Engine.fixed_exits, which holds what is left on the far levels (a buy sweep takes the near ones first)."""
        from . import ledger
        from .prices import MAX_PRICE, MIN_PRICE

        mults = [float(m) for m in (self.cfg.unwind.dump_exit_mults or [])]
        if not mults or not self.cfg.catcher.dump_on:
            return {}
        by_m = {str(k): [float(x) for x in v] for k, v in (self.cfg.unwind.dump_exit_mults_by or {}).items() if v}  # (190)
        dm = self.dump_markets(now)
        auto = self.dump_exit_auto_mults(now) if dm else {}  # (10-09 22:0x A54 joins: a market's own dumps' quartiles, every 12 h)
        # 10-11 21:3x (unwind.dump_exit_follows_stock): a market that left the list keeps its exits on the dump play's lots
        kept = (self.dump_kept(states, now, dm, auto, by_m, mults)
                if getattr(self.cfg.unwind, "dump_exit_follows_stock", False) else {})
        if not dm and not kept:
            return {}
        hold = self.hold_markets(now)  # (10-11 21:1x A3: a hold market's thirds are off - held to resolution)
        by_ex = {ms.exchange_id: ms for ms in states.values()}
        out: dict[str, list] = {}
        for ex in sorted(set(dm) | set(kept)):
            ms = by_ex.get(ex)
            if ms is None or abs(float(ms.position or 0.0)) < 1.0:
                continue
            if ex in hold and ex in dm:
                out[ex] = []  # (no exit level: Engine.fixed_exits rests none and the generic closes go - its stock is held)
                continue
            sd = "YES" if float(ms.position) > 0 else "NO"
            t_left = float((kept.get(ex) or {}).get("at") or 0.0) if ex not in dm else 0.0
            lv: dict[float, float] = defaultdict(float)
            for r in ledger.open_lots(self.store, ex):
                if str(r["side"]) != sd or not str(r["origin"] or "").startswith("catcher:wall-c"):
                    continue
                if t_left and float(r["opened_at"] or 0.0) > t_left + 1e-6:
                    continue  # (21:3x: bought after it left the list - not the dump play's)
                e, q = float(r["entry"] or 0.0), float(r["q_first"] or 0.0)
                if e <= 0 or q <= 0:
                    continue
                if t_left:
                    m_ex = [float(x) for x in (kept[ex].get("mults") or mults)]  # (the multiples in force when it left)
                else:
                    m_ex = auto.get(ex) or by_m.get(ex) or mults  # (190: a market's own three - 1074, 1066: +18.5/+30/+44%)
                for m in m_ex:
                    cpx = max(round(round(e * m / TICK) * TICK, 3), round(e + TICK, 3))  # (its own contract's price)
                    yp = min(MAX_PRICE, max(MIN_PRICE, round(cpx if sd == "YES" else 1.0 - cpx, 3)))
                    lv[yp] += q / len(m_ex)
            if lv:
                out[ex] = [[p, int(n + 1e-6)] for p, n in sorted(lv.items())]
        return out

    def dump_kept(self, states: dict[str, MarketState], now: float, dm: dict, auto: dict, by_m: dict,
                  mults: list) -> dict[str, dict]:
        """10-11 21:3x (unwind.dump_exit_follows_stock): the markets that left the dump list with the dump play's stock -
        {exchange: {at: when it left, side, mults: the three in force then}}; kv 'dump_kept' {"listed": {exchange: {mults}},
        "kept": {...}}. Each loop the listed markets are recorded with their multiples; one that leaves while it holds stock
        on its side is kept (logged) until it is flat or held on the other side, or 193, a fixed exit or a ticket takes it
        (theirs: logged). A first loop (no record) seeds the listed markets from kv 'dump_exit_auto' (the joins' own three),
        so a join whose lines are removed before the first loop of this code still keeps its exits."""
        st = self.__dict__.get("_dump_kept_st")
        if st is None:
            try:
                row = self.store.one("SELECT value FROM kv WHERE key='dump_kept'")
                st = json.loads(row["value"]) if row and row["value"] else {}
            except Exception:  # noqa: BLE001
                st = {}
            self._dump_kept_st = st
        listed: dict = st.setdefault("listed", {})
        kept: dict = st.setdefault("kept", {})
        changed = False
        if not st.get("seeded"):
            st["seeded"] = now
            changed = True
            try:
                row = self.store.one("SELECT value FROM kv WHERE key='dump_exit_auto'")
                for ex_a, e_a in ((json.loads(row["value"]) if row and row["value"] else {}) or {}).items():
                    if str(ex_a) not in listed:  # (a join under its dumps' minimum has no three of its own: as configured)
                        m_a = (e_a or {}).get("mults")
                        listed[str(ex_a)] = {"mults": [float(x) for x in m_a] if m_a else
                                             [float(x) for x in (by_m.get(str(ex_a)) or mults)]}
            except Exception as e:  # noqa: BLE001 - the listed markets from this loop on
                log.warning("dump kept: no kv dump_exit_auto to seed from: %s", e)
        by_ex = {ms.exchange_id: ms for ms in states.values()}
        for ex in dm:
            m_now = [float(x) for x in (auto.get(ex) or by_m.get(ex) or mults)]
            if (listed.get(ex) or {}).get("mults") != m_now:
                listed[ex] = {"mults": m_now}
                changed = True
            if ex in kept:
                kept.pop(ex)
                changed = True
                self.store.log("INFO", f"dump exits (21:3x): {ex} is on the dump list again - its exits as listed", exchange=ex)
        try:
            blocked = self.join_blocked()
        except Exception:  # noqa: BLE001
            blocked = set()
        for ex in [x for x in listed if x not in dm]:
            e = listed.pop(ex)
            changed = True
            ms = by_ex.get(ex)
            q = float(ms.position or 0.0) if ms is not None else 0.0
            if abs(q) >= 1.0 and ex not in blocked:
                kept[ex] = {"at": now, "side": "YES" if q > 0 else "NO", "mults": e.get("mults") or mults}
                self.store.log("INFO", f"dump exits (21:3x): {ex} left the dump list - the dump play's {abs(q):,.0f} "
                                       f"{'YES' if q > 0 else 'NO'} keep their three exits (x" + " / x".join(
                                           f"{float(m):.3f}" for m in kept[ex]["mults"]) + ") until flat; no entries",
                               exchange=ex)
        for ex in list(kept):
            ms = by_ex.get(ex)
            if ms is None:
                continue
            q = float(ms.position or 0.0)
            why = ("flat" if abs(q) < 1.0 else "held on the other side" if ("YES" if q > 0 else "NO") != kept[ex]["side"]
                   else "193, a fixed exit or a ticket takes it" if ex in blocked else None)
            if why:
                kept.pop(ex)
                changed = True
                self.store.log("INFO", f"dump exits (21:3x): {ex} no longer kept - {why}", exchange=ex)
        if changed:
            try:
                self.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('dump_kept', ?, ?)",
                                   (json.dumps(st), now))
            except Exception as e:  # noqa: BLE001 - kept in memory
                log.warning("dump kept state: %s", e)
        self._dump_kept_hb = {ex: {"at": d["at"], "side": d["side"], "mults": d["mults"]} for ex, d in kept.items()} or None
        return dict(kept)

    def ladder_old(self, states: dict[str, MarketState], now: float) -> dict[str, dict]:
        """10-05 17:2x orders item 2: the ladder's lots catcher.touch_old_h+ hours old (Engine.ladder_book: first in, first
        out, capped at the shares held) -> {exchange: {side, shares, cost, at_bid (that size walked down the others' book),
        at_kalshi, oldest_h}}. They go on the list of stock with no exit expected; the no-exit rule does not sell them."""
        c = self.cfg.catcher
        if not c.touch_old_h or not c.touch_since:
            return {}
        b = self.ladder_book(states, now)
        by_ex = {ms.exchange_id: ms for ms in states.values()}
        fx = self.fixed_exit_markets()  # (10-06 11:1x item 10: fixed exits are exits - their markets are not listed)
        out: dict[str, dict] = {}
        for k, d in (b.get("stock") or {}).items():
            ex, sd = k
            q = float(d.get("old") or 0.0)
            ms = by_ex.get(ex)
            if q < 1.0 or ms is None or ex in fx:
                continue
            f = ms.fv.fv
            out[ex] = {"side": sd, "shares": round(q), "cost": round(float(d.get("old_cost") or 0.0), 2),
                       "at_bid": round(self.own_size_value(ms, sd, q), 2),
                       "at_kalshi": None if f is None else round(q * (f if sd == "YES" else 1.0 - f), 2),
                       "oldest_h": round((now - float(d["oldest"])) / 3600.0, 1) if d.get("oldest") else None}
        return out

    def noexit_sold(self, now: float) -> dict[str, list]:
        """10-04 evening decisions item 6b: the markets the no-exit rule sold in during the last unwind.noexit_rebid_h hours
        -> {exchange: [when, 'YES'|'NO', the lowest price of that contract it sold at]} (kv 'noexit_sold'; {} when the
        rule is off). The cheap side does not bid that contract there at or above that price (Engine._catchers)."""
        h = float(self.cfg.unwind.noexit_rebid_h or 0.0)
        if h <= 0:
            return {}
        st = self.__dict__.get("_nx_sold")
        if st is None:
            try:
                row = self.store.one("SELECT value FROM kv WHERE key='noexit_sold'")
                st = json.loads(row["value"]) if row and row["value"] else {}
            except Exception:  # noqa: BLE001 - unreadable: nothing held back
                st = {}
            self._nx_sold = st
        return {ex: v for ex, v in st.items() if 0 <= now - float(v[0]) < h * 3600.0}

    def _noexit_sold_add(self, ex: str, side: str, cpx: float, now: float) -> None:
        h = float(self.cfg.unwind.noexit_rebid_h or 0.0)
        if h <= 0:
            return
        st = {k: v for k, v in self.noexit_sold(now).items()}
        old = st.get(ex)
        if old is not None and old[1] == side:
            cpx = min(cpx, float(old[2]))  # (the lowest price it sold at stays the line)
        st[ex] = [now, side, round(cpx, 4)]
        self._nx_sold = st
        try:
            self.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('noexit_sold', ?, ?)",
                               (json.dumps(st), now))
        except Exception as e:  # noqa: BLE001 - kept in memory until the next sale
            log.warning("no-exit sales: the sold-markets state was not saved: %s", e)

    def noexit_sales(self, states: dict[str, MarketState], now: float) -> list[Intent]:
        """10-03 morning item 4: while a cheap-side bid is unfunded (this loop's Engine._cheap_short), the stock with no
        exit expected (Engine._noexit, from the exits' expected recovery) is sold into the book at FV - min(
        unwind.noexit_sell_pts, noexit_value_frac x its value) or better (NO held: YES bought at FV + that or better), at
        most three levels, as much as the cheap side lacks in cash, once a minute a market - inside what is left of the
        liquidation's liq_giveaway_stop line (the giveaway vs FV of unwind:liquidate* fills since its start, plus these
        takes while they are pending; the same line, so this sale counts there)."""
        u = self.cfg.unwind
        need = float(self.__dict__.get("_cheap_short", 0.0) or 0.0)
        first = self.__dict__.get("_cheap_short_first")
        if u.noexit_first_bid:  # 10-04 evening decisions item 6a: only what the starved bid needs (the best-ranked one)
            need = float(first[1]) if first else 0.0
        todo = dict(self.__dict__.get("_noexit") or {})
        if not u.noexit_sell_pts or need <= 1.0 or not todo:
            return []
        try:
            row = self.store.one("SELECT value FROM kv WHERE key='liquidation'")
            lst = json.loads(row["value"]) if row and row["value"] else {}
        except Exception:
            lst = {}
        if lst.get("stopped"):
            return []
        start = float(lst.get("start") or now)
        try:
            g = self.store.one("SELECT COALESCE(SUM(-edge), 0) g FROM fill_edges WHERE ts >= ? AND edge < 0 AND (rule LIKE "
                               "'unwind:liquidate%' OR rule LIKE 'unwind:release%')", (start - 60.0,))
            give = float(g["g"] or 0.0) if g else 0.0
        except Exception:
            return []  # the line cannot be read: no sale
        pend = [x for x in self.__dict__.get("_liq_pending", []) if 0 <= now - x[0] < 180]
        room = u.liq_giveaway_stop - give - sum(x[1] for x in pend)
        last = self.__dict__.setdefault("_noexit_at", {})
        by_ex = {ms.exchange_id: ms for ms in states.values()}
        min_q = max(1, int(self.cfg.risk.min_order_qty))
        out: list[Intent] = []
        val = lambda kv: kv[1][1] * ((by_ex[kv[0]].fv.fv or 0.0) if kv[1][0] == "YES" else 1.0 - (by_ex[kv[0]].fv.fv or 1.0))  # noqa: E731

        def give_first(kv) -> tuple:
            # 10-04 evening decisions item 6a: the stock that gives away least first - what its best closing price gives
            # away against FV for each unit of cash it frees (0 where it sells at FV or better); then the larger value
            ms_ = by_ex[kv[0]]
            f_, o_ = ms_.fv.fv, ms_.others
            long_ = kv[1][0] == "YES"
            lv_ = (o_.bids if long_ else o_.asks) if o_ is not None else []
            if f_ is None or not lv_:
                return (float("inf"), 0.0)
            px_ = lv_[0].price
            gps_ = max(0.0, (f_ - px_) if long_ else (px_ - f_))
            return (gps_ / max(px_ if long_ else 1.0 - px_, 0.005), -val(kv))

        fx_ = ({str(k_) for k_ in (u.fixed_exits or {})}  # (10-05 item 2: stock with the strategist's own exits is never sold here)
               | {str(k_) for k_ in (self.__dict__.get("_dump_exit_lv") or {})}  # (177: nor a dump market's, with its three exits)
               | {str(k_) for k_ in (u.ticket_markets or {})}  # (A7: nor a ticket's)
               | {str(k_) for k_ in (self.__dict__.get("_dead_cash") or {})})  # (193: nor dead cash's)
        cand = [(k, v) for k, v in todo.items() if k in by_ex and k not in fx_]
        old_q = self.noexit_old(states, now) if u.noexit_max_age_h > 0 else {}  # (item 5d: held 24+ h - no rule sells it)
        lad_old = self.ladder_old(states, now) if self.cfg.catcher.touch_old_h > 0 else {}  # (17:2x item 2: the same)
        for ex, (sd, q) in sorted(cand, key=give_first if u.noexit_first_bid else (lambda kv: -val(kv))):
            ms = by_ex[ex]
            f, o = ms.fv.fv, ms.others
            if f is None or o is None or room <= 1.0 or need <= 1.0 or now - float(last.get(ex, 0.0)) < 60.0:
                continue
            long_yes = sd == "YES"
            value = f if long_yes else 1.0 - f
            d = min(u.noexit_sell_pts / 100.0, u.noexit_value_frac * value)
            if long_yes:
                lv = [x for x in o.bids if x.quantity > 0 and x.price >= f - d - 1e-9][:3]
            else:
                lv = [x for x in o.asks if x.quantity > 0 and x.price <= f + d + 1e-9][:3]
            if u.noexit_min_cost:  # 10-05 item 5b: only at the stock's cost or better (the position's average, a share)
                cost_ = float(ms.avg_cost) if ms.avg_cost is not None else None
                if cost_ is None:
                    continue
                lv = [x for x in lv if ((x.price if long_yes else 1.0 - x.price) >= cost_ - 1e-9)]
            if ex in old_q:  # item 5d: the shares of lots held 24+ hours stay; the strategist decides on them
                q = max(0.0, q - float(old_q[ex]["shares"]))
            if ex in lad_old and lad_old[ex]["side"] == sd:  # 17:2x item 2: the ladder's lots 12+ h old stay too (a lot
                q = max(0.0, q - float(lad_old[ex]["shares"]))  # on both lists is kept twice over: it sells less, not more)
            qq, give_q, cash_q = 0, 0.0, 0.0
            for x in lv:
                cps = x.price if long_yes else 1.0 - x.price  # cash freed a share
                gps = (f - x.price) if long_yes else (x.price - f)  # giveaway vs FV a share (<= 0: none)
                n = min(x.quantity, q - qq, (need - cash_q) / max(cps, 0.005))
                if gps > 1e-9:
                    n = min(n, (room - give_q) / gps)
                n = int(n + 1e-6)  # (float rounding: 70 / 0.02 is 3,499.99...)
                if n <= 0:
                    break
                qq += n
                give_q += max(0.0, gps) * n
                cash_q += cps * n
                px = x.price
            if qq < min_q:
                continue
            out.append(Intent(strategy="unwind:liquidate-noexit", market_id=ms.market_id, exchange_id=ex, fv=f,
                              fv_detail=ms.fv.as_dict(), kind="take", side="ask" if long_yes else "bid", price=round(px, 3),
                              qty=qq, ttl_s=self.cfg.taker.ioc_ttl_s, priority=PRIORITY_TAKE,
                              reason=f"no exit expected (morning item 4): a cheap-side bid lacks {need:,.0f}"
                                     f"{(' (the starved bid, in ' + str(first[0]) + ')') if (u.noexit_first_bid and first) else ''}"
                                     f" - {qq:,} "
                                     f"{sd} sold down to {px:.3f} (FV {f:.3f}, at most {d * 100:.1f} pts under), "
                                     f"giveaway {give_q:,.0f} of the {room:,.0f} left on the line"))
            self._noexit_sold_add(ex, sd, px if long_yes else 1.0 - px, now)  # (item 6b)
            self._liq_pending = pend = pend + [(now, give_q)]
            last[ex] = now
            room -= give_q
            need -= cash_q
        return out

    def order_sales(self, states: dict[str, MarketState], now: float) -> list[Intent]:
        """10-03 evening item 6: the strategist's one-market sales (unwind.order_sales: [{exchange, min_px}]) - the stock
        held there sold into the others' resting bids that fetch min_px or better a share (NO held: YES bought back at
        the asks at 1 - min_px or under), walking the book to the last such level; at most one take a minute (the
        position must show it before the next), for unwind.order_sale_window_s from the first, then done. The rest keeps
        its exit (A3 makes room for the take: the resting close is cancelled right before it, re-placed for what is
        left); the cheap side's bid there goes on where its dumps reach. State in kv 'order_sales'."""
        u = self.cfg.unwind
        if not u.order_sales:
            return []
        st = self.__dict__.get("_order_sales_st")
        if st is None:
            try:
                row = self.store.one("SELECT value FROM kv WHERE key='order_sales'")
                st = json.loads(row["value"]) if row and row["value"] else {}
            except Exception as e:  # noqa: BLE001 - the state cannot be read: no sale (it could repeat)
                log.warning("order sales: %s", e)
                return []
            self._order_sales_st = st
        by_ex = {ms.exchange_id: ms for ms in states.values()}
        min_q = max(1, int(self.cfg.risk.min_order_qty))
        out: list[Intent] = []
        changed = False
        for spec in u.order_sales:
            ex, px_min = str(spec.get("exchange")), float(spec.get("min_px") or 0.0)
            key = f"{ex}@{px_min:g}"
            s = dict(st.get(key) or {})
            if s.get("done") or px_min <= 0:
                continue
            first = s.get("first")
            if first is not None and now - float(first) > u.order_sale_window_s:
                s["done"] = now
                st[key], changed = s, True
                self.store.log("INFO", f"order sale {key} done: {float(s.get('sent') or 0):,.0f} shares sent in "
                                       f"{int(s.get('takes') or 0)} take(s)", exchange=ex)
                continue
            if now - float(s.get("last") or 0.0) < 60.0:
                continue
            ms = by_ex.get(ex)
            o = ms.others if ms is not None else None
            if ms is None or o is None or ms.status != "open" or abs(ms.position) < min_q:
                continue
            long_yes = ms.position > 0
            held = abs(ms.position)
            lv = ([x for x in o.bids if x.quantity > 0 and x.price >= px_min - 1e-9] if long_yes
                  else [x for x in o.asks if x.quantity > 0 and x.price <= 1.0 - px_min + 1e-9])
            q, cash, px = 0, 0.0, None
            for x in lv:
                n = int(min(float(x.quantity), held - q) + 1e-6)
                if n <= 0:
                    break
                q += n
                cash += n * (x.price if long_yes else 1.0 - x.price)
                px = x.price
            if q < min_q or px is None:
                continue
            out.append(Intent(strategy="unwind:cheap-order", market_id=ms.market_id, exchange_id=ex, fv=ms.fv.fv,
                              fv_detail=ms.fv.as_dict(), book=book_summary(ms.book), kind="take",
                              side="ask" if long_yes else "bid", price=round(px, 3), qty=q, ttl_s=self.cfg.taker.ioc_ttl_s,
                              priority=PRIORITY_TAKE,
                              reason=f"strategist's order (evening item 6): {q:,} {'YES' if long_yes else 'NO'} of {held:,.0f} "
                                     f"sold into the resting {'bids' if long_yes else 'asks'} that fetch {px_min:.3f} or "
                                     f"better, down to {px:.3f} (avg {cash / q:.4f} a share); the rest keeps its exit"))
            s.update(first=first if first is not None else now, last=now, sent=float(s.get("sent") or 0.0) + q,
                     takes=int(s.get("takes") or 0) + 1)
            st[key], changed = s, True
        if changed:
            try:
                self.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('order_sales', ?, ?)",
                                   (json.dumps(st), now))
            except Exception as e:  # noqa: BLE001 - kept in memory; a restart could repeat one take inside the window
                log.warning("order sales state: %s", e)
        return out

    def bank_gains(self, states: dict[str, MarketState], now: float) -> list[Intent]:
        """10-03 night item 8, bank gains (unwind.bank_gain_pct): a fast-book position (open lots of the cheap side, round
        trips, flow takes or the touch ladder; the unwind.bank_markets named are checked first, whatever opened them) whose
        full size walked down the others' resting book (YES held: the bids; NO held: the asks, a share at 1 - the YES ask)
        fetches bank_gain_pct+ over its cost (the position's average) -> every share that fetches cost x (1 +
        bank_gain_pct) or better is sold into the book in one take (unwind:cheap-bank), at most one a minute a market; our
        own orders the take would meet (YES held: our bids at or over that line) are cancelled first, a loop ahead, and no
        new one goes there that loop (Engine._bank_block). The market's cheap-side entry bid then rests where its dumps
        reach for unwind.bank_rebid_hours (the order sales' rebid). Checked every loop; kv 'bank_gains' keeps the sales."""
        u = self.cfg.unwind
        self._bank_block = {}
        if not u.bank_gain_pct:
            return []
        from . import ledger

        g = u.bank_gain_pct / 100.0
        # (10-04 add-on T4: inside a busy window the trigger was busy_bank_gain_pct; 10-04 late afternoon item 1: 0 = the
        # normal trigger at all hours)
        # 10-05 orders item 4: the cheap side's lots trigger at bank_gain_cheap_pct; the ladder's, the round trips', the flow
        # takes' and the named markets' keep bank_gain_pct. A position's trigger is its open lots' at cost (lot_trig)
        g_cheap = u.bank_gain_cheap_pct / 100.0 if u.bank_gain_cheap_pct > 0 else g
        if self.cfg.catcher.busy_bank_gain_pct > 0 and self.busy_state(now)[0] == "in":
            g = g_cheap = self.cfg.catcher.busy_bank_gain_pct / 100.0
        named = [str(x) for x in (u.bank_markets or [])]
        lot_trig: dict[str, list[float]] = {}  # exchange -> [the cheap side's open lots at cost, every other open lot]
        # 10-05 11:15 orders item 6 (deploy 173): the lots bought under bank_min_entry are outside the rule - exchange ->
        # [their shares, their cost]; they are not in lot_trig either
        low_lots: dict[str, list[float]] = {}
        try:
            fast = set()
            for r in ledger.open_lots(self.store):
                fam = ledger.family(r["origin"])
                if fam in ("cheap", "roundtrip", "flow", "touch"):
                    fast.add(str(r["exchange_id"]))
                if fam in ("cov", "sl") or (u.bank_min_entry > 0 and float(r["entry"] or 0.0) < u.bank_min_entry - 1e-9):
                    # (10-05 item 8d: bank gains do not apply to coverage's lots either)
                    ll = low_lots.setdefault(str(r["exchange_id"]), [0.0, 0.0])
                    ll[0] += float(r["q_now"] or 0.0)
                    ll[1] += ledger.lot_cost(r)
                    continue
                lot_trig.setdefault(str(r["exchange_id"]), [0.0, 0.0])[0 if fam == "cheap" else 1] += ledger.lot_cost(r)
        except Exception as e:  # noqa: BLE001 - no ledger: the named markets only
            log.warning("bank gains: %s", e)
            fast = set()
            lot_trig = {}
            low_lots = {}
        self._bank_low = {}  # (the shares left out as bought under bank_min_entry: the heartbeat, the replay)
        self._bank_trig = {}  # (the trigger each position checked this loop was held to: the heartbeat, the replay)
        st = self.__dict__.get("_bank_st")
        if st is None:
            try:
                row = self.store.one("SELECT value FROM kv WHERE key='bank_gains'")
                st = json.loads(row["value"]) if row and row["value"] else {}
            except Exception:  # noqa: BLE001
                st = {}
            self._bank_st = st
        last = self.__dict__.setdefault("_bank_at", {})
        min_q = max(1, int(self.cfg.risk.min_order_qty))
        out: list[Intent] = []
        changed = False
        cands = [ms for ms in states.values() if ms.position and (ms.exchange_id in named or ms.exchange_id in fast)]
        cands.sort(key=lambda m: (m.exchange_id not in named, -abs(m.position) * float(m.avg_cost or 0.0)))
        runners = self._runner_st()  # (10-04 add-on T2)
        ab_on = self.runner_ab_on(now)
        g0 = g
        for ms in cands:
            ex, o = ms.exchange_id, ms.others
            if ms.status != "open" or o is None or not ms.avg_cost or now - float(last.get(ex, 0.0)) < 60.0:
                continue
            if ex in runners:
                continue  # (10-04 add-on T2: its runner holds the last third until it fills or goes back)
            q, long_yes, cost = abs(float(ms.position)), ms.position > 0, float(ms.avg_cost)
            if ex in low_lots:
                # item 6: the lots bought under bank_min_entry stay out - the rest is tested and sold on its own shares
                # and its own cost (the position's cost less theirs)
                q_low = min(q, low_lots[ex][0])
                self._bank_low[ex] = round(q_low)
                if q - q_low < min_q:
                    continue  # (the whole position was bought under the line: it runs to its rebound exit)
                cost = max(0.0, q * cost - min(low_lots[ex][1], q * cost)) / (q - q_low)
                q = q - q_low
                if cost <= 1e-9:
                    continue
            g = g0
            if g_cheap != g0:  # (item 4: this position's trigger - its lots' triggers weighted by their cost)
                lc_, lo_ = lot_trig.get(ex) or (0.0, 0.0)
                if lc_ + lo_ > 1e-9:
                    g = (lc_ * g_cheap + lo_ * g0) / (lc_ + lo_)
                self._bank_trig[ex] = round(g, 6)
            lv = o.bids if long_yes else o.asks
            left, walk = q, 0.0
            for x in lv:
                take = min(left, float(x.quantity))
                walk += take * (x.price if long_yes else 1.0 - x.price)
                left -= take
                if left <= 1e-9:
                    break
            if walk < q * cost * (1.0 + g) - 1e-6:
                if g > g0 + 1e-9 and walk >= q * cost * (1.0 + g0) - 1e-6:
                    self._bank_held_note(ex, q, long_yes, cost, g0, g, lv, walk, now)
                continue
            line = cost * (1.0 + g)
            mine = [od for od in ms.open_orders if od.open and od.yes_price is not None and od.is_yes_bid == long_yes
                    and ((od.yes_price >= line - 1e-9) if long_yes else (od.yes_price <= 1.0 - line + 1e-9))]
            if mine:  # (our own orders the take would meet go first; the take follows next loop)
                out.append(Intent(strategy="unwind:cheap-bank", market_id=ms.market_id, exchange_id=ex, fv=ms.fv.fv,
                                  kind="cancel", cancel_order_ids=[od.order_id for od in mine], priority=PRIORITY_CANCEL,
                                  reason=f"bank gains (night item 8): our own {'bids' if long_yes else 'offers'} the sale at "
                                         f"{line:.4f}+ would meet go first"))
                self._bank_block[ex] = (long_yes, line)
                continue
            runner = ab_on and ex.isdigit() and int(ex) % 2 == 1  # (10-04 add-on T2: odd = runner, even = as now)
            q_max = int(q * 2.0 / 3.0) if runner else q
            qq, cash, px = 0, 0.0, None
            for x in lv:
                cpx = x.price if long_yes else 1.0 - x.price
                if cpx < line - 1e-9:
                    break
                n = int(min(float(x.quantity), q_max - qq) + 1e-6)
                if n <= 0:
                    break
                qq += n
                cash += n * cpx
                px = x.price
            if qq < min_q or px is None:
                continue
            out.append(Intent(strategy="unwind:cheap-bank", market_id=ms.market_id, exchange_id=ex, fv=ms.fv.fv,
                              fv_detail=ms.fv.as_dict(), book=book_summary(ms.book), kind="take",
                              side="ask" if long_yes else "bid", price=round(px, 3), qty=qq, ttl_s=self.cfg.taker.ioc_ttl_s,
                              priority=PRIORITY_TAKE,
                              reason=f"bank gains (night item 8): the full {q:,.0f} {'YES' if long_yes else 'NO'} fetches "
                                     f"{walk:,.0f} = {walk / (q * cost) - 1:+.0%} over cost {cost:.4f}; {qq:,} sold at "
                                     f"{line:.4f}+ (to {px:.3f}, avg {cash / qq:.4f}), the rest keeps its exit"))
            self._bank_block[ex] = (long_yes, line)
            last[ex] = now
            if runner:  # the last third rests at the 90th percentile of the market's rebound reach (2x cost with no data)
                rq = int(q - q_max)
                rpx = self.runner_price(ms, long_yes, cost, line, now)
                if rq >= min_q and rpx is not None:
                    runners[ex] = {"q": rq, "px": rpx, "at": now, "until": now + u.bank_runner_rest_h * 3600.0,
                                   "yes": long_yes, "cost": round(cost, 5), "sold": qq, "line": round(line, 5)}
                    self._runner_save(runners, now)
                    self.store.log("INFO", f"bank gains runner (10-04 add-on T2): {ex} sold {qq:,} of {q:,.0f}; the last "
                                           f"{rq:,} rest at {rpx:.3f} ({'YES' if long_yes else 'NO'} price "
                                           f"{rpx if long_yes else 1.0 - rpx:.3f}) for {u.bank_runner_rest_h:g} h", exchange=ex)
            s = dict(st.get(ex) or {})
            s.update(at=now, sold=float(s.get("sold") or 0.0) + qq, cash=round(float(s.get("cash") or 0.0) + cash, 2),
                     cost=round(cost, 5), takes=int(s.get("takes") or 0) + 1)
            st[ex] = s
            changed = True
            self.store.log("INFO", f"bank gains: {ex} {qq:,} {'YES' if long_yes else 'NO'} sold at {line:.4f}+ (full size "
                                   f"{walk / (q * cost) - 1:+.0%} over cost)", exchange=ex)
        if changed:
            try:
                self.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('bank_gains', ?, ?)",
                                   (json.dumps(st), now))
            except Exception as e:  # noqa: BLE001 - kept in memory
                log.warning("bank gains state: %s", e)
        return out

    def _bank_held_note(self, ex: str, q: float, long_yes: bool, cost: float, g0: float, g: float, lv: list, walk: float,
                        now: float) -> None:
        """10-05 orders item 4 (the busy report's 9d): a position the old trigger (bank_gain_pct) would bank now and its own
        trigger does not - the sale the old rule would have made (every share fetching cost x (1 + g0) or better), logged
        once a market every 30 minutes."""
        seen = self.__dict__.setdefault("_bank_held_at", {})
        if now - float(seen.get(ex, 0.0)) < 1800.0:
            return
        seen[ex] = now
        line0 = cost * (1.0 + g0)
        qq, cash = 0, 0.0
        for x in lv:
            cpx = x.price if long_yes else 1.0 - x.price
            if cpx < line0 - 1e-9:
                break
            n = int(min(float(x.quantity), q - qq) + 1e-6)
            if n <= 0:
                break
            qq += n
            cash += n * cpx
        self.store.log("INFO", f"bank gains held (10-05 item 4): {ex} would have sold {qq:,} {'YES' if long_yes else 'NO'} at "
                               f"+{g0:.0%} over cost ({line0:.4f}+, {cash:,.0f}); its trigger is +{g:.0%}; the full size "
                               f"fetches {walk / (q * cost) - 1:+.0%}", exchange=ex, held=round(q), q_old=qq,
                       cash_old=round(cash, 2), cost=round(cost, 5), trigger=round(g, 4), side="YES" if long_yes else "NO")

    def busy_state(self, now: float) -> tuple[str | None, str | None]:
        """10-04 add-on T4: ("pre", window) from catcher.busy_preload_min before a busy window starts, ("in", window) inside
        it, else (None, None); windows are [start, end] CT clock times (an end at or before its start runs past midnight)."""
        c = self.cfg.catcher
        if not c.busy_windows:
            return None, None
        from datetime import datetime as _dt
        from zoneinfo import ZoneInfo

        t = _dt.fromtimestamp(now, ZoneInfo("America/Chicago"))
        m = t.hour * 60 + t.minute + t.second / 60.0
        for w in c.busy_windows:
            try:
                a = int(str(w[0])[:2]) * 60 + int(str(w[0])[3:5])
                b = int(str(w[1])[:2]) * 60 + int(str(w[1])[3:5])
            except (ValueError, IndexError, TypeError):
                continue
            span = (b - a) % 1440 or 1440
            if (m - a) % 1440 < span:
                return "in", f"{w[0]}-{w[1]}"
            if (a - m) % 1440 <= c.busy_preload_min:
                return "pre", f"{w[0]}-{w[1]}"
        return None, None

    def _busy_cash_watch(self, busy: tuple, bankroll: float, cash: float | None, now: float) -> None:
        """10-04 add-on T4: from the pre-load to the window's end, free cash should stay at busy_free_cash_pct of bankroll
        or more: under it, one WARN per window (alerted)."""
        c = self.cfg.catcher
        line = max(0.0, bankroll) * c.busy_free_cash_pct / 100.0
        key = (busy[1], int(now // 86400))
        if cash is not None and cash < line - 1e-9 and self.__dict__.get("_busy_warned") != key:
            self._busy_warned = key
            self.store.log("WARN", f"busy window {busy[1]} ({busy[0]}): free cash {cash:,.0f} under "
                                   f"{c.busy_free_cash_pct:g}% of bankroll ({line:,.0f}) - round trips are paused",
                           cash=round(cash), line=round(line))
        self._busy_hb = {"state": busy[0], "window": busy[1], "cash": None if cash is None else round(cash),
                         "line": round(line)}

    def runner_ab_on(self, now: float) -> bool:
        """10-04 add-on T2: the runner A/B runs for unwind.bank_runner_hours from its first loop (kv 'bank_runner_ab')."""
        u = self.cfg.unwind
        if not u.bank_runner:
            return False
        st = self.__dict__.get("_runner_ab")
        if st is None:
            try:
                row = self.store.one("SELECT value FROM kv WHERE key='bank_runner_ab'")
                st = json.loads(row["value"]) if row and row["value"] else {}
            except Exception:  # noqa: BLE001
                st = {}
            if not st.get("start"):
                st = {"start": now}
                try:
                    self.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('bank_runner_ab', ?, ?)",
                                       (json.dumps(st), now))
                    self.store.log("INFO", f"bank gains runner A/B (10-04 add-on T2) starts: {u.bank_runner_hours:g} h, odd "
                                           "exchange ids keep a runner, even ones sell as before")
                except Exception as e:  # noqa: BLE001
                    log.warning("runner A/B state: %s", e)
            self._runner_ab = st
        return now < float(st.get("start") or now) + u.bank_runner_hours * 3600.0

    def _runner_st(self) -> dict:
        st = self.__dict__.get("_runners")
        if st is None:
            try:
                row = self.store.one("SELECT value FROM kv WHERE key='bank_runner'")
                st = json.loads(row["value"]) if row and row["value"] else {}
            except Exception:  # noqa: BLE001
                st = {}
            self._runners = st
        return st

    def _runner_save(self, st: dict, now: float) -> None:
        try:
            self.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('bank_runner', ?, ?)",
                               (json.dumps(st), now))
        except Exception as e:  # noqa: BLE001 - kept in memory
            log.warning("bank runner state: %s", e)

    def runner_price(self, ms: MarketState, long_yes: bool, cost: float, line: float, now: float) -> float | None:
        """10-04 add-on T2: the runner's YES price - the 90th percentile of the market's rebound reach over the last 48 h
        (its one-timestamp sweeps of sweep_min_shares+: buy sweeps' highs for YES held, dumps' lows for NO held, as the
        contract held), 2x cost with no data; never under the trigger line, never crossing the others' book."""
        ev = self.evidence(now)
        sw = ((self.__dict__.get("_ev_sweeps") or {}).get(ms.exchange_id) or []) if ev is not None else []
        reach = sorted(((float(p) if long_yes else 1.0 - float(p)) for _t, p, _s, d in sw if (d > 0) == long_yes))
        target = reach[min(len(reach) - 1, int(0.9 * len(reach)))] if reach else 2.0 * cost
        target = max(target, line)
        o = ms.others
        if long_yes:
            px = round(ask_price(min(0.995, target)), 3)
            if o is not None and o.best_bid is not None and px <= o.best_bid + 1e-9:
                px = round(o.best_bid + TICK, 3)
        else:
            px = round(bid_price(max(0.005, 1.0 - target)), 3)
            if o is not None and o.best_ask is not None and px >= o.best_ask - 1e-9:
                px = round(o.best_ask - TICK, 3)
        return px if 0.005 - 1e-9 <= px <= 0.995 + 1e-9 else None

    def bank_runners(self, states: dict[str, MarketState], now: float) -> list[Intent]:
        """10-04 add-on T2: each runner's offer (bank:runner) rests at its price for its shares, never past the shares held;
        after unwind.bank_runner_rest_h, or with the position gone, it is cancelled and the third goes back to the normal
        exit (kv 'bank_runner'; each end logged)."""
        runners = self._runner_st()
        if not runners:
            return []
        by_ex = {ms.exchange_id: ms for ms in states.values()}
        out: list[Intent] = []
        changed = False
        min_q = max(1, int(self.cfg.risk.min_order_qty))
        for ex, r in list(runners.items()):
            ms = by_ex.get(ex)
            yes = bool(r.get("yes"))
            mine = [od for od in (ms.open_orders if ms is not None else []) if od.open
                    and (m := ms.quote_meta.get(od.order_id)) is not None and m.strategy.startswith("bank:runner")]
            held = 0.0 if ms is None else max(0.0, float(ms.position) if yes else -float(ms.position))
            done = now >= float(r.get("until") or 0.0) or ms is None or ms.status != "open" or held < min_q
            if done:
                if mine and ms is not None:
                    out.append(Intent(strategy="bank:runner", market_id=ms.market_id, exchange_id=ex, fv=ms.fv.fv,
                                      kind="cancel", cancel_order_ids=[od.order_id for od in mine], priority=PRIORITY_CANCEL,
                                      reason="bank gains runner: its time is up - the third goes back to the normal exit"))
                self.store.log("INFO", f"bank gains runner (10-04 add-on T2): {ex} ends - "
                                       f"{'its time is up' if now >= float(r.get('until') or 0.0) else 'the position is gone'}",
                               exchange=ex, held=round(held))
                del runners[ex]
                changed = True
                continue
            q = int(min(float(r["q"]), held))
            px = float(r["px"])
            ok = [od for od in mine if abs(od.yes_price - px) < 1e-9 and od.quantity <= q + 0.5]
            bad = [od.order_id for od in mine if od not in ok]
            if bad:
                out.append(Intent(strategy="bank:runner", market_id=ms.market_id, exchange_id=ex, fv=ms.fv.fv, kind="cancel",
                                  cancel_order_ids=bad, priority=PRIORITY_CANCEL,
                                  reason="bank gains runner: past the shares held or off its price"))
            if not ok and q >= min_q:
                out.append(Intent(strategy=f"bank:runner{'a' if yes else 'b'}{px:.3f}", market_id=ms.market_id,
                                  exchange_id=ex, fv=ms.fv.fv, fv_detail=ms.fv.as_dict(), book=book_summary(ms.book),
                                  kind="quote", side="ask" if yes else "bid", price=px, qty=q, ttl_s=0.0,
                                  priority=PRIORITY_QUOTE,
                                  reason=(f"bank gains runner (10-04 add-on T2): the last {q:,} {'YES' if yes else 'NO'} at "
                                          f"{px if yes else 1.0 - px:.3f} for up to {self.cfg.unwind.bank_runner_rest_h:g} h")))
        if changed:
            self._runner_save(runners, now)
        return out

    def liquidation(self, states: dict[str, MarketState], bankroll: float, now: float) -> list[Intent]:
        """10-03 early orders item 1: liquidate the parked book (Engine.parked_shares) from unwind.liq_start.
        a. at once (liq_at_once_s): take any resting order closing it at FV - liq_take_pts or better (NO held: YES asks
           <= FV + that); a market in unwind.liq_special takes YES up to its take_max instead (c: the RI fade).
        b. what is left rests ONE close (unwind:liquidate) at FV - liq_step_start_pts, one liq_step_pts deeper every
           liq_step_s down to FV - liq_step_max_pts, taking anything inside the current step; a liq_special market rests
           a YES bid where its dumps reach instead.
        d. the stop line: the giveaway vs FV of all liquidation fills (fill_edges, rule unwind:liquidate*, plus takes
           sent in the last 3 min) >= liq_giveaway_stop -> stopped (sticky), every liquidation order cancelled, alerted.
        f. outside the release budget and the general breaker (both leave unwind:liquidate* out).
        The set is fixed at the start; with liq_sweep_s (item 4) parked stock that appears later joins every
        liq_sweep_s. State in kv 'liquidation' (per market: side, since, the shares at entry)."""
        from .timeutil import parse_iso

        u = self.cfg.unwind
        t0 = parse_iso(u.liq_start) if u.liq_start else None
        if t0 is None or now < t0.timestamp():
            return []
        try:
            row = self.store.one("SELECT value FROM kv WHERE key='liquidation'")
            st = json.loads(row["value"]) if row and row["value"] else {}
        except Exception:
            st = {}
        if st.get("start_cfg") != u.liq_start:  # a new liquidation (or the first)
            st = {"start_cfg": u.liq_start, "start": now, "markets": {}, "stopped": False, "sweep_at": 0.0}
        parked = self.parked_shares(states)
        if parked is None:
            return []
        mk = st["markets"]
        if not mk and not st.get("added0"):  # the parked book at the start
            for ex, (side, q) in parked.items():
                mk[ex] = {"side": side, "since": now, "q0": q}
            st["added0"] = True
            self.store.log("WARN", f"liquidation started (10-03 orders item 1): {len(mk)} parked positions",
                           shares=round(sum(v["q0"] for v in mk.values())))
        elif u.liq_sweep_s and now - float(st.get("sweep_at") or 0.0) >= u.liq_sweep_s:  # item 4: the no-parking sweep
            new = {ex: v for ex, v in parked.items() if ex not in mk}
            for ex, (side, q) in new.items():
                mk[ex] = {"side": side, "since": now, "q0": q}
            st["sweep_at"] = now
            if new:
                self.store.log("WARN", f"liquidation: the no-parking sweep found {len(new)} parked positions",
                               markets=",".join(sorted(new))[:200])
        try:
            # (10-03 addendum: a late release fill - the release is retired - counts toward this line too)
            g = self.store.one("SELECT COALESCE(SUM(-edge), 0) g FROM fill_edges WHERE ts >= ? AND edge < 0 AND (rule LIKE "
                               "'unwind:liquidate%' OR rule LIKE 'unwind:release%')", (float(st["start"]) - 60.0,))
            give = float(g["g"] or 0.0) if g else 0.0
        except Exception:
            give = 0.0
        pend = [x for x in self.__dict__.get("_liq_pending", []) if 0 <= now - x[0] < 180]
        self._liq_pending = pend
        give_all = give + sum(x[1] for x in pend)
        by_ex = {ms.exchange_id: ms for ms in states.values()}
        out: list[Intent] = []

        def mine(ms: MarketState) -> list:
            return [o for o in ms.open_orders if o.open and (m := ms.quote_meta.get(o.order_id)) is not None
                    and m.strategy == "unwind:liquidate"]

        if not st.get("stopped") and give_all >= u.liq_giveaway_stop:
            st["stopped"] = True
            left = {ex: round(parked.get(ex, ("", 0.0))[1]) for ex in mk if parked.get(ex)}
            self.store.log("WARN", f"liquidation stopped at the line: giveaway {give_all:,.0f} >= "
                                   f"{u.liq_giveaway_stop:,.0f} vs FV; parked left in {len(left)} markets",
                           left=json.dumps(left)[:300])
        if st.get("stopped"):
            for ms in states.values():
                if mine(ms):
                    out.append(Intent(strategy="unwind:liquidate", market_id=ms.market_id, exchange_id=ms.exchange_id,
                                      fv=ms.fv.fv, kind="cancel", cancel_order_ids=[o.order_id for o in mine(ms)],
                                      priority=PRIORITY_CANCEL, reason="liquidation stopped at the giveaway line (item 1d)"))
            self._liq_state = {"stopped": True, "giveaway": round(give_all), "markets": len(mk)}
            self._save_liq(st, now)
            return out
        min_q = max(1, int(self.cfg.risk.min_order_qty))
        left_cost = 0.0
        for ex in list(mk):
            ms = by_ex.get(ex)
            side, q = parked.get(ex, (mk[ex]["side"], 0.0))
            if ms is None or side != mk[ex]["side"] or q < min_q:
                if ms is not None and mine(ms):
                    out.append(Intent(strategy="unwind:liquidate", market_id=ms.market_id, exchange_id=ex, fv=ms.fv.fv,
                                      kind="cancel", cancel_order_ids=[o.order_id for o in mine(ms)],
                                      priority=PRIORITY_CANCEL, reason="parked stock gone: its liquidation close too"))
                done = mk.pop(ex)
                self.store.log("INFO", "liquidation: a position is out", exchange=ex,
                               minutes=round((now - float(done["since"])) / 60.0, 1))
                continue
            f = ms.fv.fv
            if f is None or not ms.fv.has_fv or ms.fv.stale or ms.status != "open":
                continue
            yes = side == "YES"
            left_cost += q * (ms.avg_cost or (f if yes else 1.0 - f))
            age = now - float(mk[ex]["since"])
            spec = (u.liq_special or {}).get(ex) or {}
            k = int(age // max(60.0, u.liq_step_s))
            band = min(u.liq_step_max_pts, u.liq_step_start_pts + u.liq_step_pts * k) / 100.0
            if age < u.liq_at_once_s:  # a / c: at once
                band_take = (float(spec["take_max"]) - f) if (spec.get("take_max") is not None and not yes) \
                    else u.liq_take_pts / 100.0
            else:
                band_take = band
            book = ms.book_ex_own or ms.book
            have = mine(ms)
            took = 0
            if book is not None:
                if yes:
                    lv = [x for x in book.bids if x.quantity > 0 and x.price >= f - band_take - 1e-9]
                else:
                    lv = [x for x in book.asks if x.quantity > 0 and x.price <= f + band_take + 1e-9]
                if lv:
                    px = min(x.price for x in lv) if yes else max(x.price for x in lv)
                    tq = int(min(q, sum(x.quantity for x in lv)) + 1e-6)
                    if tq >= min_q:
                        gv = sum(min(x.quantity, tq) * ((f - x.price) if yes else (x.price - f)) for x in lv)
                        out.append(Intent(strategy="unwind:liquidate", market_id=ms.market_id, exchange_id=ex, fv=f,
                                          fv_detail=ms.fv.as_dict(), book=book_summary(ms.book), kind="take",
                                          side="ask" if yes else "bid", price=round(px, 3), qty=tq,
                                          ttl_s=self.cfg.taker.ioc_ttl_s, priority=PRIORITY_TAKE,
                                          cancel_order_ids=[o.order_id for o in have],
                                          reason=f"liquidation (10-03 item 1{'a' if age < u.liq_at_once_s else 'b'}): "
                                                 f"{tq} {side} closed at {px:.3f} (FV {f:.3f}, within "
                                                 f"{band_take * 100:.1f} pts)"))
                        self._liq_pending = self._liq_pending + [(now, max(0.0, gv))]
                        took = tq
                        have = []
            rest_q = int(q - took)
            if rest_q < min_q:
                continue
            if spec.get("take_max") is not None and not yes:  # c: the RI fade - a bid where its dumps reach
                r = self.cheap_reach(ms, now)
                rp = r[0] if r is not None else None
                if rp is None:  # no dump reach known: the stepped close instead
                    rp = bid_price(round(f + band, 6))
            else:
                rp = ask_price(round(f - band, 6)) if yes else bid_price(round(f + band, 6))
            rp = round(rp, 3)
            others = ms.others
            if others is not None:  # resting, not crossing (anything inside the step was taken above)
                if yes and others.best_bid is not None and rp <= others.best_bid + 1e-9:
                    rp = round(others.best_bid + TICK, 3)
                elif not yes and others.best_ask is not None and rp >= others.best_ask - 1e-9:
                    rp = round(others.best_ask - TICK, 3)
            if not (0.005 - 1e-9 <= rp <= 0.995 + 1e-9):
                continue
            keep = [o for o in have if o.yes_price is not None and abs(o.yes_price - rp) < 1e-9
                    and abs(o.quantity - rest_q) < 1]
            if keep and len(have) == 1:
                continue
            out.append(Intent(strategy="unwind:liquidate", market_id=ms.market_id, exchange_id=ex, fv=f,
                              fv_detail=ms.fv.as_dict(), book=book_summary(ms.book), kind="quote",
                              side="ask" if yes else "bid", price=rp, qty=rest_q, ttl_s=self.cfg.catcher.ttl_s,
                              priority=PRIORITY_QUOTE, cancel_order_ids=[o.order_id for o in have],
                              reason=f"liquidation (10-03 item 1{'c' if spec else 'b'}): {rest_q} {side} resting at "
                                     f"{rp:.3f} (FV {f:.3f}; step {band * 100:.0f} pts, {age / 60:.0f} min in)"))
        if mk == {} and st.get("added0") and not st.get("done_logged"):
            st["done_logged"] = True
            self.store.log("WARN", f"liquidation done: no parked stock left; giveaway {give_all:,.0f} vs FV",
                           minutes=round((now - float(st["start"])) / 60.0, 1))
        bank = max(1.0, bankroll)
        if not st.get("target_logged") and now - float(st["start"]) >= 2 * 3600.0:
            st["target_logged"] = True
            self.store.log("WARN", f"liquidation 2 h check (target < 5%): parked stock {left_cost / bank * 100:.1f}% of "
                                   f"bankroll at cost ({left_cost:,.0f})", giveaway=round(give_all))
        self._liq_state = {"stopped": False, "giveaway": round(give_all), "markets": len(mk),
                           "parked_cost": round(left_cost), "parked_pct": round(left_cost / bank * 100.0, 2),
                           "minutes": round((now - float(st["start"])) / 60.0, 1)}
        self._liq_markets = set(mk)
        self._save_liq(st, now)
        return out

    def _ladder_state(self) -> dict:
        try:
            row = self.store.one("SELECT value FROM kv WHERE key='ladder'")
            return json.loads(row["value"]) if row and row["value"] else {}
        except Exception:
            return {}

    def _pre_mid(self, ex: str, t: float) -> float | None:
        """The mid of the others' book recorded before t - 90 s (the mid before a sweep; Engine.ladders records it)."""
        h = (self.__dict__.get("_mid_hist") or {}).get(ex) or []
        best = None
        for ts, m in h:
            if ts <= t - 90.0:
                best = m
        return best

    def ladder_fills(self, now: float) -> str:
        """Overnight 10-03 Phase 2: new fills of our monster-ladder orders (own_fills joined to the intent's strategy
        'monster:*') - each opens a close obligation: the full size back at the pre-sweep mid (kv 'ladder', 'obl');
        close fills (unwind:monster) reduce it; after catcher.ladder_hold_s it lapses (the fast-book exit rule takes the
        stock). The tripwire: a ladder fill at a price worse than FV (fv_log at the fill) -> the halt (returned)."""
        c = self.cfg.catcher
        if not c.ladder_on:
            return ""
        st = self._ladder_state()
        last = float(st.get("last") or (now - 600.0))
        obl = st.setdefault("obl", {})
        try:
            rows = self.store.query(
                "SELECT f.fill_id, f.ts, f.exchange_id, f.side, f.price, f.qty, i.strategy, i.market_id FROM own_fills f "
                "JOIN t_orders o ON o.order_id=f.order_id JOIN intents i ON i.intent_id=o.intent_id WHERE f.ts > ? AND "
                "(i.strategy LIKE 'monster:%' OR i.strategy LIKE 'unwind:monster%') ORDER BY f.ts", (last,))
        except Exception:
            rows = []
        why = ""
        for r in rows:
            ex, q, px, buy = str(r["exchange_id"]), float(r["qty"]), float(r["price"]), r["side"] == "buy"
            if str(r["strategy"]).startswith("monster:"):
                fr = self.store.one("SELECT fv FROM fv_log WHERE market_id=? AND ts <= ? AND fv IS NOT NULL ORDER BY ts DESC "
                                    "LIMIT 1", (str(r["market_id"]), float(r["ts"])))
                f = float(fr["fv"]) if fr else None
                if f is not None and ((not buy and px < f - 1e-9) or (buy and px > f + 1e-9)):
                    why = (f"ladder tripwire: {q:,.0f} YES {'bought' if buy else 'sold'} at {px:.3f}, worse than FV {f:.3f} "
                           f"in {ex} - breaker trip")
                pre = self._pre_mid(ex, float(r["ts"]))
                pre = pre if pre is not None else (f if f is not None else px)
                o = obl.setdefault(ex, {"q": 0.0, "mid": pre, "since": float(r["ts"]), "buy": not buy, "cash": 0.0})
                o["q"] += q
                o["mid"], o["since"] = pre, float(r["ts"])
                o["cash"] += q * ((1.0 - px) if not buy else px)
                lvk = f"{ex}:{str(r['strategy']).split(':', 1)[1]}"
                st.setdefault("filled", {})[lvk] = {"ts": float(r["ts"]), "px": px, "q": q, "mid": pre}
                self.store.log("WARN", f"ladder fill: {q:,.0f} YES {'bought' if buy else 'sold'} at {px:.3f} in {ex} (FV "
                                       + (f"{f:.3f}" if f is not None else "?") + f"); closing at the pre-sweep mid {pre:.3f}")
            else:
                o = obl.get(ex)
                if o is not None:
                    o["q"] = max(0.0, o["q"] - q)
            last = max(last, float(r["ts"]))
        for ex in [k for k, o in obl.items() if o["q"] < 1.0 or now - float(o["since"]) > c.ladder_hold_s]:
            obl.pop(ex)
        st["last"] = last
        self.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('ladder', ?, ?)", (json.dumps(st), now))
        if why:
            self.store.log("WARN", why)
        return why

    def ladders(self, states: dict[str, MarketState], bankroll: float, now: float) -> list[Intent]:
        """Overnight 10-03 Phase 2: the monster ladders (catcher.ladder_*). (1) every open close obligation
        (Engine.ladder_fills): take anything within ladder_close_take of the pre-sweep mid, rest the rest at it
        (unwind:monster); (2) the levels - FV <= ladder_fv_lo: YES asks at ladder_asks, FV >= ladder_fv_hi: YES bids at
        ladder_bids, each sized so a full fill uses its share of bankroll in cash (kv 'ladder' 'lvpct' per level from
        the tuning loop, else ladder_level_pct), no expiry, never crossing the book; past-monster markets
        (ladder_first) then thin books first; ladder_new_per_loop placements a loop; the market and total stock caps.
        A ladder order that came within 0.25 of FV is cancelled."""
        c = self.cfg.catcher
        if not c.ladder_on:
            return []
        bank = max(0.0, bankroll)
        st = self._ladder_state()
        obl = st.get("obl", {})
        lvpct = dict(st.get("lvpct", {}))
        self.tuned(now, "reserve_pct", 0.0)  # (loads kv 'tune')
        lvpct.update((self.__dict__.get("_tune") or (0, {}))[1].get("lvpct") or {})  # Phase 6: the tuning loop's sizes
        hist = self.__dict__.setdefault("_mid_hist", {})
        out: list[Intent] = []
        by_ex = {ms.exchange_id: ms for ms in states.values()}

        def ours(ms: MarketState, pre: str) -> list:
            return [o for o in ms.open_orders if o.open and (m := ms.quote_meta.get(o.order_id)) is not None
                    and m.strategy.startswith(pre)]

        lm = set()
        for ex, o in obl.items():  # (1) the closes
            ms = by_ex.get(ex)
            if ms is None or ms.fv.fv is None or o["q"] < 1:
                continue
            lm.add(ex)
            mid, q, buy = float(o["mid"]), int(o["q"]), bool(o["buy"])
            have = ours(ms, "unwind:monster")
            book = ms.book_ex_own or ms.book
            took = 0
            if book is not None:
                lv = ([x for x in book.asks if x.quantity > 0 and x.price <= mid + c.ladder_close_take + 1e-9] if buy
                      else [x for x in book.bids if x.quantity > 0 and x.price >= mid - c.ladder_close_take - 1e-9])
                if lv:
                    px = max(x.price for x in lv) if buy else min(x.price for x in lv)
                    tq = int(min(q, sum(x.quantity for x in lv)) + 1e-6)
                    if tq >= 1:
                        out.append(Intent(strategy="unwind:monster", market_id=ms.market_id, exchange_id=ex, fv=ms.fv.fv,
                                          fv_detail=ms.fv.as_dict(), book=book_summary(ms.book), kind="take",
                                          side="bid" if buy else "ask", price=round(px, 3), qty=tq,
                                          ttl_s=self.cfg.taker.ioc_ttl_s, priority=PRIORITY_TAKE,
                                          cancel_order_ids=[x.order_id for x in have],
                                          reason=f"ladder close (Phase 2): {tq} YES {'bought' if buy else 'sold'} back at "
                                                 f"{px:.3f}, within {c.ladder_close_take:.2f} of the pre-sweep mid {mid:.3f}"))
                        took, have = tq, []
            rest = q - took
            if rest < 1:
                continue
            rp = round(bid_price(round(mid, 6)) if buy else ask_price(round(mid, 6)), 3)
            ob = ms.others
            if ob is not None:
                if buy and ob.best_ask is not None and rp >= ob.best_ask - 1e-9:
                    rp = round(ob.best_ask - TICK, 3)
                elif not buy and ob.best_bid is not None and rp <= ob.best_bid + 1e-9:
                    rp = round(ob.best_bid + TICK, 3)
            if not (0.005 - 1e-9 <= rp <= 0.995 + 1e-9):
                continue
            if len(have) == 1 and have[0].yes_price is not None and abs(have[0].yes_price - rp) < 1e-9 \
                    and abs(have[0].quantity - rest) < 1:
                continue
            out.append(Intent(strategy="unwind:monster", market_id=ms.market_id, exchange_id=ex, fv=ms.fv.fv,
                              fv_detail=ms.fv.as_dict(), book=book_summary(ms.book), kind="quote",
                              side="bid" if buy else "ask", price=rp, qty=rest, ttl_s=self.cfg.catcher.ttl_s,
                              priority=PRIORITY_QUOTE - 1, cancel_order_ids=[x.order_id for x in have],
                              reason=f"ladder close (Phase 2): {rest} YES back at the pre-sweep mid {mid:.3f}"))
        self._ladder_markets = lm
        stock = {ex: float(o.get("cash") or 0.0) for ex, o in obl.items()}
        tot = sum(stock.values())
        first = [str(x) for x in c.ladder_first]
        cands = []
        for ms in states.values():
            f = ms.fv.fv
            if f is None or not ms.fv.has_fv or ms.fv.stale or ms.status != "open":
                continue
            ob = ms.others
            if ob is not None and ob.best_bid is not None and ob.best_ask is not None:
                h = hist.setdefault(ms.exchange_id, [])
                h.append((now, (ob.best_bid + ob.best_ask) / 2.0))
                del h[:-30]
            have = ours(ms, "monster:")
            side = "ask" if f <= c.ladder_fv_lo + 1e-9 else "bid" if f >= c.ladder_fv_hi - 1e-9 else None
            far = [o for o in have if o.yes_price is not None and ((not o.is_yes_bid and o.yes_price < f + 0.25 - 1e-9)
                                                                   or (o.is_yes_bid and o.yes_price > f - 0.25 + 1e-9))]
            if far:
                out.append(Intent(strategy="monster:cancel", market_id=ms.market_id, exchange_id=ms.exchange_id, fv=f,
                                  kind="cancel", cancel_order_ids=[o.order_id for o in far], priority=PRIORITY_CANCEL,
                                  reason="ladder order within 0.25 of FV: off (Phase 2)"))
            if side is None:
                continue
            book = ms.book_ex_own or ms.book
            ahead = 0.0
            if book is not None:
                ahead = (sum(x.quantity for x in book.asks if x.price <= 0.50 + 1e-9) if side == "ask"
                         else sum(x.quantity for x in book.bids if x.price >= 0.50 - 1e-9))
            cands.append((0 if ms.exchange_id in first else 1, ahead, ms, side, have, f))
        cands.sort(key=lambda x: (x[0], x[1]))
        if c.floor_ladders_off:  # (10-06 12:2x, deploy 195: no new level; the closes, the far cancels and the tripwire stay)
            cands = []
        new = 0
        # the platform refusing for order count: stop placing there (overnight orders: stop and report)
        try:
            rj = self.store.one("SELECT COUNT(*) n, MAX(result) r FROM intents WHERE strategy LIKE 'monster:%' AND status "
                                "IN ('rejected', 'failed') AND ts > ? AND (LOWER(result) LIKE '%limit%' OR LOWER(result) "
                                "LIKE '%too many%' OR LOWER(result) LIKE '%max%')", (now - 3600.0,))
        except Exception:
            rj = None
        if rj is not None and rj["n"]:
            if not st.get("count_stop"):
                st["count_stop"] = now
                self.store.log("WARN", "ladder placement stopped: the platform refused ladder orders for order count",
                               result=str(rj["r"])[:200])
                self.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('ladder', ?, ?)",
                                   (json.dumps(st), now))
            cands = []
        room_c = self.cov_room_markets()  # (10-05 evening B3: coverage took the admission room there - no new YES bid)
        for _, _, ms, side, have, f in cands:
            ex = ms.exchange_id
            if side == "bid" and ex in room_c:
                continue
            for L in (c.ladder_asks if side == "ask" else c.ladder_bids):
                L = float(L)
                if (side == "ask" and L < f + 0.25) or (side == "bid" and L > f - 0.25):
                    continue
                pct = float(lvpct.get(f"{ex}:{'a' if side == 'ask' else 'b'}{L:.2f}", c.ladder_level_pct))
                cash_l = bank * pct / 100.0
                q = int(cash_l / max(0.005, (1.0 - L) if side == "ask" else L) + 1e-6)
                cur = [o for o in have if o.yes_price is not None and abs(o.yes_price - L) < 1e-9
                       and (o.is_yes_bid == (side == "bid"))]
                if cur and abs(cur[0].quantity - q) <= 0.25 * q:
                    continue
                if stock.get(ex, 0.0) + cash_l > bank * c.ladder_market_pct / 100.0 + 1e-6 or \
                        tot + cash_l > bank * c.ladder_total_pct / 100.0 + 1e-6:
                    continue
                ob = ms.others
                if ob is not None and ((side == "ask" and ob.best_bid is not None and L <= ob.best_bid + 1e-9)
                                       or (side == "bid" and ob.best_ask is not None and L >= ob.best_ask - 1e-9)):
                    continue  # never crossing the book
                if new >= c.ladder_new_per_loop:
                    break
                new += 1
                out.append(Intent(strategy=f"monster:{'a' if side == 'ask' else 'b'}{L:.2f}", market_id=ms.market_id,
                                  exchange_id=ex, fv=f, fv_detail=ms.fv.as_dict(), book=book_summary(ms.book),
                                  kind="quote", side=side, price=L, qty=q, ttl_s=0.0, priority=PRIORITY_QUOTE + 1,
                                  cancel_order_ids=[o.order_id for o in cur],
                                  reason=f"monster ladder (Phase 2): YES {'ask' if side == 'ask' else 'bid'} at {L:.2f} "
                                         f"(FV {f:.3f}), {q:,} sh = {pct:g}% of bankroll in cash, no expiry"))
        self._ladder_state_hb = {"markets": len(cands), "obligations": len(obl), "stock_cash": round(tot),
                                 "new_this_loop": new}
        return out

    def _save_liq(self, st: dict, now: float) -> None:
        self.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('liquidation', ?, ?)",
                           (json.dumps(st), now))

    def release_budget(self, now: float) -> float:
        """The release's giveaway budget per rolling hour: unwind.release_giveaway_budget, or (three-hour orders step
        3) release_budget_frac of the realized cash profit of the previous release_budget_hours (the platform's
        books: account value - unrealized), between release_budget_min and release_budget_max."""
        u = self.cfg.unwind
        if not u.release_budget_frac:
            return u.release_giveaway_budget

        def realized(t: float):
            try:
                r = self.store.one("SELECT account_value, unrealized FROM t_portfolio WHERE ts <= ? AND account_value IS "
                                   "NOT NULL AND unrealized IS NOT NULL ORDER BY ts DESC LIMIT 1", (t,))
            except Exception:
                return None
            return None if r is None else float(r["account_value"]) - float(r["unrealized"])

        a, b = realized(now), realized(now - u.release_budget_hours * 3600.0)
        prof = (a - b) if (a is not None and b is not None) else 0.0
        out = min(u.release_budget_max, max(u.release_budget_min, u.release_budget_frac * prof))
        self._release_budget = round(out, 2)
        return out

    def dead_stock(self, states: dict[str, MarketState], now: float) -> set[str]:
        """Three-hour orders step 3: exchanges whose stock (not cheap-side) has rested at its exit
        unwind.release_dead_hours+ without a fill - held that long, a close of ours resting, and no fill of ours in
        that market since. Empty while release_dead_band_pts is 0."""
        u = self.cfg.unwind
        if not u.release_dead_band_pts:
            return set()
        cut = u.release_dead_hours * 3600.0
        ages = self.__dict__.get("_ages") or {}
        try:
            last = {str(r["exchange_id"]): float(r["t"]) for r in
                    self.store.query("SELECT exchange_id, MAX(ts) t FROM fill_edges GROUP BY exchange_id")}
        except Exception:
            last = {}
        out = set()
        for ms in states.values():
            pos = ms.position
            if abs(pos) < 1e-9 or ages.get(ms.exchange_id, 0.0) < cut or now - last.get(ms.exchange_id, 0.0) < cut:
                continue
            cs = catcher.cheap_side(ms, self.cfg)
            if cs is not None and ((cs == "bid" and pos > 0) or (cs == "ask" and pos < 0)):
                continue  # cheap-side stock keeps its own close
            side = "ask" if pos > 0 else "bid"
            if any(o.open and ("bid" if o.is_yes_bid else "ask") == side and o.order_id in ms.quote_meta
                   and ms.quote_meta[o.order_id].strategy.startswith(("unwind", "risk")) for o in ms.open_orders):
                out.add(ms.exchange_id)
        self._release_dead = out
        return out

    # A3's closes among the new placements (Engine.cap_resting_sells; 10-07 A33's exit re-size reads the same list)
    A3_CLOSES = ("unwind", "touch", "news:exit", "news:fast", "mid:x", "cov:x", "sl:x", "call:x")
    # 213's flag 2 (risk.a3_ladder_exit_kept): unwind's stand-in - the closes sigcup/strategies/unwind.py places for a
    # market's stock (and plain "unwind"); unwind:aged ranks 16 already. The engine's takes unwind:cheap-order/-bank are not.
    A3_STANDIN = ("unwind:cheap", "unwind:buyback", "unwind:reach")

    @staticmethod
    def _a3_rank(strategy: str | None, ladder_kept: bool = False) -> float:
        """A3's order of importance (the higher the number, the sooner an order shrinks or goes; 0 = never cancelled).
        ladder_kept (10-13 08:5x a, 213's risk.a3_ladder_exit_kept): unwind's stand-in - the closes unwind places for a
        market's stock itself (Engine.A3_STANDIN) - ranks 5.5, over the ladder's exits (touch, 5), so it goes before
        them; every other rank is unchanged (unwind:exit 3, unwind:release 1, and the engine's named exits under the
        unwind tag - the strategist's fixed exits, floor3x, monster, liquidate, workout - 4, kept over the ladder's)."""
        s = strategy or ""
        for pre, r in (("unwind:release", 1), ("unwind:exit", 3), ("bank:runner", 3), ("unwind:aged", 16), ("unwind", 4),
                       ("catcher:wall", 9), ("catcher", 14), ("lottery", 19), ("risk", 2), ("touch:e", 25), ("touch", 5),
                       ("news:exit", 3), ("news:fast", 3), ("mid:x", 3), ("cov:x", 3), ("sl:x", 3), ("call:x", 3)):
            if s.startswith(pre):
                if ladder_kept and r == 4 and (s == "unwind" or s.startswith(Engine.A3_STANDIN))                         and not s.startswith(("unwind:cheap-order", "unwind:cheap-bank")):
                    return 5.5
                return r
        return 0

    def exit_fill_net(self, quotes: list[Intent], states: dict[str, MarketState]) -> list[Intent]:
        """10-07 08:5x orders A33 (risk.exit_fill_net; B's 1027 at 03:37). Called by the executor just before it places
        quotes: in each market where we hold stock, the new closes (A3's: unwind*, the ladder's exits, the plays' own exits;
        a ladder entry only under catcher.touch_entry_in_a3) are re-sized from the position as read net of the closing
        fills booked in fill_edges since that read (from risk.exit_fill_net_margin_s before it) - YES sold where we held
        YES, YES bought where we held NO. The market's new closes shrink by that many shares, the least important first (A3's
        order); one left under min_order_qty goes (the order it replaced is cancelled anyway). The booking is topped up
        first (Engine._book_fills: one read of the newest 100 fills) at most once each risk.exit_fill_net_book_s. Each
        re-size is logged. -> the quotes to place."""
        import math

        rc = self.cfg.risk
        if not rc.exit_fill_net or not quotes:
            return quotes
        t_read = self.__dict__.get("_pos_read_at")
        if t_read is None:
            return quotes
        e_close = bool(self.cfg.catcher.touch_entry_in_a3)
        cands: dict[str, list[Intent]] = defaultdict(list)
        for i in quotes:
            ms = states.get(i.market_id)
            if ms is None or i.kind != "quote" or abs(float(ms.position or 0.0)) < 1e-9:
                continue
            s = i.strategy or ""
            if (i.side == ("ask" if ms.position > 0 else "bid") and s.startswith(self.A3_CLOSES)
                    and (e_close or not s.startswith("touch:e"))):
                cands[i.market_id].append(i)
        if not cands:
            return quotes
        now = float(self.clock())
        bk = float(rc.exit_fill_net_book_s or 0.0)
        if bk > 0 and self.client is not None and not self.__dict__.get("_light")                 and now - float(self.__dict__.get("_fills_booked_at", 0.0)) >= bk:  # (A35: no extra read when the API is slow)
            try:
                self._book_fills(now)
            except Exception as e:  # noqa: BLE001 - the booking as it stands
                log.warning("exit fill net: the fills top-up failed (%s)", e)
        exs = sorted({states[m].exchange_id for m in cands})
        try:
            rows = self.store.query(f"SELECT exchange_id, side, SUM(qty) q FROM fill_edges WHERE ts >= ? AND exchange_id IN "
                                    f"({','.join('?' * len(exs))}) GROUP BY exchange_id, side",
                                    (float(t_read) - float(rc.exit_fill_net_margin_s or 0.0), *exs))
        except Exception as e:  # noqa: BLE001 - no fill_edges reading: as planned (the executor's own fill check stands)
            log.warning("exit fill net: no fill_edges reading (%s)", e)
            return quotes
        filled = {(str(r["exchange_id"]), str(r["side"])): float(r["q"] or 0.0) for r in rows}
        min_q = max(1, int(rc.min_order_qty))
        out = list(quotes)
        said: list[str] = []
        for mid, its in cands.items():
            ms = states[mid]
            held = float(ms.position)
            f = filled.get((ms.exchange_id, "sell" if held > 0 else "buy"), 0.0)
            if f < 0.5:
                continue
            before = sum(int(i.qty or 0) for i in its)
            left = f
            kx = bool(rc.a3_ladder_exit_kept)  # (213: A3's order with the ladder's exits kept over unwind's)
            for i in sorted(its, key=lambda i: -self._a3_rank(i.strategy, kx)):
                if left <= 0.5:
                    break
                q0 = float(i.qty or 0)
                q1 = max(0.0, q0 - math.ceil(left))
                if q1 < min_q:
                    q1 = 0.0
                left -= q0 - q1
                if q1 <= 0:
                    out.remove(i)
                else:
                    i.qty = int(q1)
            after = sum(int(i.qty or 0) for i in its if i in out)
            said.append(f"{ms.exchange_id} {'YES' if held > 0 else 'NO'} {abs(held):,.0f} read {now - float(t_read):.0f} s ago, "
                        f"{f:,.0f} closed since: its new closes {before:,} -> {after:,}")
        if said:
            self.store.log("INFO", "exit re-sized from the position net of the fills booked since it was read (A33): "
                                   + "; ".join(said[:12]), n=len(said))
        return out

    def cap_resting_sells(self, intents: list[Intent], states: dict[str, MarketState]) -> list[Intent]:
        """Overnight orders A3: per position, our resting sells (offers when we hold YES, bids when we hold NO) never
        exceed the shares held, after this loop's takes. The least important new placements shrink or go first
        (a replacement that goes still cancels what it replaced), then resting orders are cancelled, least important
        first: right before the take when a take needs the room, else as an urgent cancel (before anything is
        placed). Orders with no record of ours (manual) are counted, never cancelled."""
        import math

        # (10-13 08:5x a, 213's flag 2: the ladder's exits kept over unwind's stand-in)
        kx = bool(self.cfg.risk.a3_ladder_exit_kept)
        rank = (lambda s: Engine._a3_rank(s, True)) if kx else Engine._a3_rank
        r_x = rank("touch:x")
        by_mid: dict[str, list[Intent]] = defaultdict(list)
        for i in intents:
            by_mid[i.market_id].append(i)
        out = list(intents)
        extra: list[Intent] = []
        min_q = max(1, int(self.cfg.risk.min_order_qty))
        # (10-06 18:3x A25's stricter form, catcher.touch_entry_in_a3: a ladder entry on the closing side of a position is
        # a close too)
        e_close = bool(self.cfg.catcher.touch_entry_in_a3)
        for mid, ms in states.items():
            try:
                held = float(ms.position or 0.0)
                if abs(held) < 1e-9:
                    continue
                side = "ask" if held > 0 else "bid"
                its = by_mid.get(mid, [])
                gone = {oid for i in its for oid in (i.cancel_order_ids or [])}
                # A3 counts the closes (unwind orders, and orders with no record of ours); walls, fades and the 6b
                # bids are opening orders by design (four-day orders; logged as an interpretation)
                # (10-03 evening item 1: the touch ladder's entries - touch:e* - open the cheap side by design, its exits
                # are closes)
                mine = [o for o in ms.open_orders if o.open and ("bid" if o.is_yes_bid else "ask") == side
                        and o.order_id not in gone
                        and (o.order_id not in ms.quote_meta
                             or (ms.quote_meta[o.order_id].strategy.startswith(("unwind", "risk", "touch", "news:exit",
                                                                                 "news:fast", "bank:runner", "mid:x", "cov:x",
                                                                                 "sl:x", "call:x"))
                                 and (e_close or not ms.quote_meta[o.order_id].strategy.startswith("touch:e"))))]
                takes_out = sum(float(i.qty or 0) for i in its if i.kind == "take" and i.side == side)
                cap = max(0.0, abs(held) - takes_out)
                newq = [i for i in its if i.kind == "quote" and i.side == side
                        and i.strategy.startswith(("unwind", "touch", "news:exit", "news:fast", "mid:x", "cov:x", "sl:x", "call:x"))
                        and (e_close or not i.strategy.startswith("touch:e"))]
                total = sum(float(o.quantity) for o in mine) + sum(float(i.qty or 0) for i in newq)
                if self.cfg.unwind.exit_handover:
                    # 10-05 11:15 orders item 9 (deploy 176): in the hand-over the ladder's new offer may rest this loop
                    # beside the stock's exit for the same shares - that many are not counted twice
                    allow = float((self.__dict__.get("_handover") or {}).get(ms.exchange_id, 0.0))
                    if allow > 0:
                        total -= min(allow, sum(float(i.qty or 0) for i in newq if i.strategy.startswith("touch:x")))
                if total <= cap + 0.5:
                    continue
                meta = ms.quote_meta
                victims: list[str] = []
                gave: list[str] = []  # (213 flag 2: unwind's resting asks that gave their room to the ladder's new exits)
                # 213 flag 2: what the ladder's new exits may take from unwind's resting asks before they are cut
                x_need = sum(float(i.qty or 0) for i in newq if i.strategy.startswith("touch:x")) if kx else 0.0
                for i in sorted(newq, key=lambda i: -rank(i.strategy)):
                    if x_need > 0.5 and rank(i.strategy) <= r_x:
                        # (the new orders ranked above the ladder's exits have shrunk, as before; now unwind's resting asks
                        # go - the least important first - as many as the ladder's new exits need, before any is cut)
                        need = min(total - cap, x_need)
                        x_need = 0.0
                        for o in sorted(mine, key=lambda o: -rank(meta[o.order_id].strategy if o.order_id in meta else "")):
                            if need <= 0.5:
                                break
                            s_o = meta[o.order_id].strategy if o.order_id in meta else ""
                            if not s_o.startswith("unwind") or rank(s_o) <= r_x:
                                continue
                            victims.append(o.order_id)
                            gave.append(o.order_id)
                            total -= float(o.quantity)
                            need -= float(o.quantity)
                    over = total - cap
                    if over <= 0.5:
                        break
                    q0 = float(i.qty or 0)
                    q1 = max(0.0, q0 - math.ceil(over))
                    if q1 < min_q:
                        q1 = 0.0
                    total -= q0 - q1
                    if q1 <= 0:
                        out.remove(i)
                        if i.cancel_order_ids:
                            extra.append(Intent(strategy=i.strategy, market_id=mid, exchange_id=ms.exchange_id,
                                                kind="cancel", cancel_order_ids=list(i.cancel_order_ids),
                                                priority=PRIORITY_CANCEL,
                                                reason="A3: its replacement has no room under the shares held"))
                    else:
                        i.qty = int(q1)
                if total > cap + 0.5:
                    for o in sorted(mine, key=lambda o: -rank(meta[o.order_id].strategy if o.order_id in meta else "")):
                        if total <= cap + 0.5:
                            break
                        if o.order_id in victims or rank(meta[o.order_id].strategy if o.order_id in meta else "") == 0:
                            continue
                        victims.append(o.order_id)
                        total -= float(o.quantity)
                if victims:
                    tk = [i for i in its if i.kind == "take" and i.side == side and i in out]
                    if tk:
                        tk[0].cancel_order_ids = list(tk[0].cancel_order_ids or []) + victims
                    else:
                        rest_v = [v for v in victims if v not in gave]
                        if gave:
                            extra.append(Intent(strategy="risk:a3", market_id=mid, exchange_id=ms.exchange_id,
                                                kind="cancel", cancel_order_ids=gave, priority=PRIORITY_URGENT_CANCEL,
                                                reason=f"A3: unwind's ask gives its room to the ladder's new exit (213) - "
                                                       f"resting sells over the {abs(held):,.0f} shares held"))
                        if rest_v:
                            extra.append(Intent(strategy="risk:a3", market_id=mid, exchange_id=ms.exchange_id,
                                                kind="cancel", cancel_order_ids=rest_v, priority=PRIORITY_URGENT_CANCEL,
                                                reason=f"A3: resting sells over the {abs(held):,.0f} shares held"))
            except Exception as e:  # noqa: BLE001 - fail closed for this market: no new sells on its closing side
                log.exception("A3 check failed on %s: %s", mid, e)
                out = [i for i in out if not (i.market_id == mid and i.kind == "quote")]
        return out + extra

    def _log_counterfactuals(self, name: str, items: list[Intent], states: dict[str, MarketState], loop_id: str,
                             now: float) -> None:
        """What a strategy would have ADDED with other parameters, with the FV confidence and Kalshi spread."""
        rows = []
        for i in items:
            ms = states.get(i.market_id)
            f = ms.fv if ms else None
            edge = None if i.fv is None or i.price is None else ((i.fv - i.price) if i.side == "bid" else (i.price - i.fv)) * 100
            rows.append((now, loop_id, name, i.market_id, i.exchange_id, i.side, i.price, i.qty, i.fv,
                         f.confidence if f else None, f.spread if f else None, int(bool(f and f.stale)), edge,
                         json.dumps(i.book, default=str), i.reason))
        self.store.executemany(
            "INSERT INTO counterfactuals(ts,loop_id,name,market_id,exchange_id,side,price,qty,fv,fv_conf,kalshi_spread,"
            "fv_stale,edge_pts,book,reason) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)

    def _log_fvs(self, fvs: dict[str, FairValue], now: float) -> None:
        rows = []
        for mid, f in fvs.items():
            if f.fv is None:
                continue
            last = self._last_fv.get(mid)
            if last is None or abs(last - f.fv) >= 0.005 or now - self._last_fv_log.get(mid, 0) >= 600:
                self._last_fv[mid] = f.fv
                self._last_fv_log[mid] = now
                rows.append((now, mid, f.fv, f.confidence, 1 if f.stale else 0, f.source, f.kalshi_ticker, f.bid, f.ask,
                             f.age_s, ",".join(f.flags)))
        if rows:
            self.store.executemany(
                "INSERT INTO fv_log(ts,market_id,fv,confidence,stale,source,kalshi_ticker,kalshi_bid,kalshi_ask,age_s,flags)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                rows,
            )

    def run_forever(self, sleep: Callable[[float], None] = time.sleep, max_loops: int | None = None) -> None:
        n = 0
        while max_loops is None or n < max_loops:
            if getattr(self, "stopping", False):
                log.info("engine stopping (signal): exiting between loops")
                break
            t0 = self.clock()
            try:
                rep = self.step()
                if rep.get("status") != "stopped":
                    log.info("loop %s: %s", n, {k: rep[k] for k in ("bankroll", "with_fv", "intents", "by_kind", "paused") if k in rep})
            except BlackoutExit:
                raise
            except Exception as e:  # keep running; the heartbeat shows the error
                log.exception("engine step failed: %s", e)
                self.store.heartbeat("error", {"error": str(e)}, process="engine")
            n += 1
            if max_loops is not None and n >= max_loops:
                break  # no pointless wait after the last loop
            elapsed = self.clock() - t0
            ema = self.__dict__.get("_loop_ema")  # (10-03 night item 5: the touch ladder keeps the loop under its limit)
            # (10-04 evening: the first loop after a start is the cold start and no measure - it stays out of the average,
            # and the ladder's governor reads the average from the third loop on: Engine.touch_ladder)
            if n > 1:
                self._loop_ema = elapsed if ema is None else 0.7 * ema + 0.3 * elapsed
            self._loop_n = n
            interval = (self.cfg.election_night.loop_interval_s if self.cfg.is_election_night
                        else self.cfg.trading.loop_interval_s)
            left = max(0.5, interval - elapsed)
            while left > 0 and not getattr(self, "stopping", False):
                sleep(min(1.0, left))
                left -= 1.0


def _count(xs):
    d: dict[str, int] = defaultdict(int)
    for x in xs:
        d[x] += 1
    return d
