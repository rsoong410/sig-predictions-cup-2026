"""Observe mode: record the tournament regardless of whether strategies run.

From observe.start_at (11:00 CT on Oct 1 by default):
* every book_interval_s (30 s): top of book for every exchange (bulk endpoint, 3 reads);
* every cycle: full depth for a budgeted number of markets (depth_reads_per_cycle),
  choosing markets whose top of book changed since their last depth snapshot first,
  then the oldest snapshots (round-robin);
* every leaderboard_interval_s (5 min): leaderboard (top N pages) + our rank;
* every portfolio_interval_s: our P&L / positions when enrolled;
* every market_refresh_s: the market list (markets can be added during the competition).
Everything lands in SQLite (history tables store changes; *_latest tables the newest).
Full depth for all 237 books every 30 s would need ~474 reads/min against a 100/min key
budget, so depth is round-robin (see DECISIONS.md); the realtime feed is the fix.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Callable

from .config import Config
from .db import Store
from .marketdata import MarketData
from .timeutil import parse_iso
from .tournament.client import ApiError, TournamentClient

log = logging.getLogger("sigcup.observe")


class Observer:
    def __init__(self, cfg: Config, store: Store, client: TournamentClient, *, clock: Callable[[], float] = time.time):
        self.cfg = cfg
        self.store = store
        self.client = client
        self.clock = clock
        self.md = MarketData(store, client, clock=clock)
        self.last_lb = 0.0
        self.last_pf = 0.0
        self.last_markets = 0.0
        self.last_prune = 0.0
        self.cycles = 0

    def start_ts(self) -> float:
        dt = parse_iso(self.cfg.observe.start_at)
        return dt.timestamp() if dt else 0.0

    def cycle(self) -> dict:
        now = self.clock()
        oc = self.cfg.observe
        rep: dict = {"cycle": self.cycles}
        if now - self.last_markets >= oc.market_refresh_s or not self.md.load_markets():
            ms = self.client.list_markets(status="any")
            self.md.save_markets(ms)
            self.last_markets = now
            rep["markets_refreshed"] = len(ms)
        markets = [m for m in self.md.load_markets() if m.status == "open" and m.exchange_id]
        ex_ids = [m.exchange_id for m in markets]
        prev = self.md.latest_tops()
        tops = self.client.bulk_prices(ex_ids) if ex_ids else {}
        rep["tops"] = len(tops)
        rep["top_rows"] = self.md.record_tops(tops)

        depth_age = {ex: b.ts for ex, b in self.md.latest_depth().items()}
        changed = [m for m in markets if m.exchange_id in tops and (
            m.exchange_id not in prev
            or (prev[m.exchange_id].best_bid, prev[m.exchange_id].best_ask)
            != (tops[m.exchange_id].best_bid, tops[m.exchange_id].best_ask))
            and depth_age.get(m.exchange_id, 0) < now - 1]
        rest = sorted((m for m in markets if m not in changed), key=lambda m: depth_age.get(m.exchange_id, 0))
        n = 0
        for m in changed + rest:
            limit = self.cfg.election_night.observe_depth_reads if self.cfg.is_election_night else oc.depth_reads_per_cycle
            if n >= limit:
                break
            try:
                self.md.fetch_depth(m.market_id, depth=oc.depth)
            except ApiError as e:
                log.warning("depth %s failed: %s", m.market_id, e)
                if e.status == 429:
                    break
            n += 1
        rep["depth_reads"] = n

        if now - self.last_lb >= oc.leaderboard_interval_s:
            self.last_lb = now
            try:
                rep["leaderboard_rows"] = self.record_leaderboard(now)
            except ApiError as e:
                rep["leaderboard_error"] = str(e)
        if now - self.last_pf >= oc.portfolio_interval_s:
            self.last_pf = now
            try:
                self.record_portfolio(now)
            except ApiError as e:
                rep["portfolio_error"] = str(e)
        if now - self.last_prune >= 3600 and getattr(self.client, "raw", None) is not None:
            self.last_prune = now
            rep["raw_pruned"] = self.client.raw.prune(self.cfg.general.raw_retention_days)
        self.cycles += 1
        return rep

    def record_leaderboard(self, now: float) -> int:
        rows = 0
        for page in range(max(1, self.cfg.observe.leaderboard_pages)):
            d = self.client.leaderboard(period="all", limit=100, offset=page * 100)
            lb = d.get("leaderboard") or []
            self.store.executemany(
                "INSERT INTO t_leaderboard(ts,period,rank,profile_id,username,pnl,trades,volume,raw) VALUES(?,?,?,?,?,?,?,?,?)",
                [(now, "all", r.get("rank"), r.get("profileId"), r.get("username"), r.get("pnl", r.get("finalTotalValue")),
                  r.get("tradesCount"), r.get("volume"), json.dumps(r)) for r in lb],
            )
            if page == 0:
                self.store.execute(
                    "INSERT INTO t_leaderboard_meta(ts,period,total,my_rank,raw) VALUES(?,?,?,?,?)",
                    (now, "all", d.get("total"), d.get("myRank"), json.dumps({k: v for k, v in d.items() if k != "leaderboard"})),
                )
            rows += len(lb)
            if len(lb) < 100:
                break
        return rows

    def record_portfolio(self, now: float) -> None:
        pnl = self.client.pnl(period="all")
        t = self.client.tournament()
        self.store.execute(
            "INSERT INTO t_portfolio(ts,cash,account_value,holdings_value,unrealized,raw) VALUES(?,?,?,?,?,?)",
            (now, t.get("myBalance"), pnl.get("totalAccountValue"), pnl.get("totalHoldingsValue"), pnl.get("unrealizedPnl"),
             json.dumps({"pnl": pnl, "tournament": t})),
        )
        pos = self.client.positions()
        self.store.executemany(
            "INSERT INTO t_positions(ts,exchange_id,market_id,quantity,avg_cost,current_price,raw) VALUES(?,?,?,?,?,?,?)",
            [(now, p.exchange_id, p.market_id, p.quantity, p.avg_cost, p.current_price, json.dumps(p.raw)) for p in pos],
        )

    def run_forever(self, sleep: Callable[[float], None] = time.sleep, max_cycles: int | None = None) -> None:
        from .engine import BlackoutExit, check_blackout

        start = self.start_ts()
        while self.clock() < start:
            wait = start - self.clock()
            self.store.heartbeat("waiting", {"starts_in_s": round(wait)}, process="observe")
            log.info("observe starts at %s (%.0f s)", self.cfg.observe.start_at, wait)
            sleep(min(wait, 60))
        n = 0  # attempts (a failing cycle must count too, or --cycles 1 never ends)
        while max_cycles is None or n < max_cycles:
            n += 1
            t0 = self.clock()
            inside, _ = check_blackout(self.cfg, t0)
            if inside:
                self.store.log("WARN", "laptop blackout window: observer exiting")
                raise BlackoutExit("laptop blackout window: exiting")
            try:
                rep = self.cycle()
                self.store.heartbeat("ok", rep, process="observe")
                log.info("observe: %s", rep)
            except ApiError as e:
                self.store.heartbeat("error", {"error": str(e)}, process="observe")
                log.warning("observe cycle failed: %s", e)
            except Exception as e:  # never die silently
                self.store.heartbeat("error", {"error": repr(e)}, process="observe")
                log.exception("observe cycle crashed")
            if max_cycles is not None and n >= max_cycles:
                break  # no pointless wait after the last cycle
            sleep(max(1.0, self.cfg.observe.book_interval_s - (self.clock() - t0)))
