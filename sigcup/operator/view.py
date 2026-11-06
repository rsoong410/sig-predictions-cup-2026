"""Read-only view model over the shared SQLite state (used by `status` and the TUI)."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any

from ..config import Config
from ..db import Store
from ..executor import PaperExecutor
from ..fv import FairValue, compute_fv, load_overrides
from ..kalshi.reader import latest_quotes
from ..mapping import MappingRow, NO_MAPPING, read_mapping
from ..marketdata import MarketData
from ..risk import mark_value


@dataclass
class Row:
    market_id: str
    exchange_id: str
    title: str
    short: str
    race_key: str
    party: str
    bid: float | None
    ask: float | None
    bid_size: float | None
    ask_size: float | None
    last: float | None
    fv: FairValue
    position: float = 0.0
    avg_cost: float | None = None
    book_age_s: float | None = None
    open_orders: int = 0

    @property
    def gap_pts(self) -> float | None:
        """Best immediately available edge vs FV in points (+ = an opportunity)."""
        if self.fv.fv is None:
            return None
        best = None
        if self.ask is not None:
            best = (self.fv.fv - self.ask) * 100
        if self.bid is not None:
            g = (self.bid - self.fv.fv) * 100
            best = g if best is None else max(best, g)
        return best

    @property
    def mid_gap_pts(self) -> float | None:
        if self.fv.fv is None or self.bid is None or self.ask is None:
            return None
        return ((self.bid + self.ask) / 2 - self.fv.fv) * 100


def multiplier_line(summary: dict[str, Any], start: float, live: bool) -> str:
    """bankroll / starting bankroll: the number we maximize. At FV; live also shows the platform's own value."""
    bank = summary.get("bankroll_at_fv")
    if bank is None or not start:
        return f"bankroll multiplier: -  ({summary.get('note') or 'no bankroll yet'})"
    line = f"bankroll multiplier: {bank / start:.4f}x  ({'' if live else 'paper '}bankroll@FV {bank:,.2f} / {start:,.0f})"
    plat = summary.get("account_value_platform")
    if live and plat:
        line += f"   platform value: {plat / start:.4f}x ({plat:,.2f})"
    return line


def short_title(title: str, race_key: str, party: str) -> str:
    if race_key:
        kind, _, rest = race_key.partition(":")
        label = {"SEN": "Sen", "GOV": "Gov", "HOUSE": "House", "CTRL": "Ctrl"}.get(kind, kind)
        rest = {"H": "U.S. House", "S": "U.S. Senate"}.get(rest, rest) if kind == "CTRL" else rest
        return f"{label} {rest} {party}"
    return title[:40]


class View:
    def __init__(self, cfg: Config, store: Store, *, clock=time.time):
        self.cfg = cfg
        self.store = store
        self.clock = clock
        self.md = MarketData(store, None, clock=clock)

    def mapping(self) -> tuple[dict[str, MappingRow], dict[str, MappingRow]]:
        rows = read_mapping(self.cfg.path(self.cfg.fv.mapping_file))
        all_rows = {r.tournament_id: r for r in rows}
        mc = self.cfg.fv.min_mapping_confidence
        usable = {r.tournament_id: r for r in rows if r.kalshi_ticker and r.kalshi_ticker.upper() not in NO_MAPPING
                  and isinstance(r.confidence, float) and r.confidence >= mc}
        return usable, all_rows

    def positions(self, live: bool) -> dict[str, tuple[float, float | None]]:
        if not live:
            px = PaperExecutor(self.cfg, self.store)
            return {ex: (p.qty, p.avg_cost) for ex, p in px.positions().items()}
        ts = self.store.one("SELECT MAX(ts) t FROM t_positions")
        if not ts or ts["t"] is None:
            return {}
        return {r["exchange_id"]: (r["quantity"], r["avg_cost"])
                for r in self.store.query("SELECT * FROM t_positions WHERE ts=?", (ts["t"],))}

    def rows(self, live: bool | None = None) -> list[Row]:
        live = self.cfg.trading.live if live is None else live
        now = self.clock()
        usable, all_rows = self.mapping()
        overrides = load_overrides(self.cfg.path(self.cfg.fv.overrides_file))
        quotes = latest_quotes(self.store)
        tops = self.md.latest_tops()
        depth = self.md.latest_depth()
        pos = self.positions(live)
        orders: dict[str, int] = {}
        if not live:
            for r in self.store.query("SELECT exchange_id, COUNT(*) c FROM paper_orders WHERE status='open' GROUP BY exchange_id"):
                orders[r["exchange_id"]] = r["c"]
        else:
            for r in self.store.query("SELECT exchange_id, COUNT(*) c FROM t_orders WHERE open=1 GROUP BY exchange_id"):
                orders[r["exchange_id"]] = r["c"]
        markets = self.md.load_markets()
        if not markets:  # no API yet: fall back to the mapping file
            from ..tournament.models import Exchange, Market

            markets = [Market(r.tournament_id, r.title, "open", [], None, None, False,
                              [Exchange(r.exchange_id, "YES", None, None)]) for r in all_rows.values()]
        out = []
        for m in markets:
            mr = all_rows.get(m.market_id)
            row = usable.get(m.market_id)
            q = quotes.get(row.kalshi_ticker) if row else None
            fv = compute_fv(m.market_id, row, q, self.cfg.fv, now=now, override=overrides.get(m.market_id))
            ex = m.exchange_id
            d = depth.get(ex)
            t = tops.get(ex)
            use_depth = d is not None and (t is None or d.ts >= t.ts - 30)
            bid = d.best_bid if use_depth else (t.best_bid if t else None)
            ask = d.best_ask if use_depth else (t.best_ask if t else None)
            age = (now - (d.ts if use_depth else t.ts)) if (use_depth or t) else None
            qty, avg = pos.get(ex, (0.0, None))
            out.append(Row(m.market_id, ex, m.title, short_title(m.title, mr.race_key if mr else "", mr.party if mr else ""),
                           mr.race_key if mr else "", mr.party if mr else "", bid, ask,
                           d.best_bid_size if use_depth else None, d.best_ask_size if use_depth else None,
                           t.last if t else None, fv, qty, avg, age, orders.get(ex, 0)))
        return out

    # ------------------------------------------------------------------ health
    def heartbeats(self) -> list[dict[str, Any]]:
        out = []
        for r in self.store.query("SELECT * FROM heartbeats ORDER BY process"):
            d = dict(r)
            d["age_s"] = self.clock() - (r["ts"] or 0)
            try:
                d["detail"] = json.loads(r["detail"]) if r["detail"] else None
            except json.JSONDecodeError:
                pass
            out.append(d)
        return out

    def paper_summary(self, rows: list[Row]) -> dict[str, Any]:
        px = PaperExecutor(self.cfg, self.store)
        marks = {r.exchange_id: r.fv.fv for r in rows if r.fv.fv is not None}
        for r in rows:
            if r.exchange_id not in marks and r.bid is not None and r.ask is not None:
                marks[r.exchange_id] = (r.bid + r.ask) / 2
        bank = px.bankroll(marks)
        start = self.cfg.trading.starting_bankroll
        fills = self.store.one("SELECT COUNT(*) c FROM paper_fills")["c"]
        return {"bankroll_at_fv": bank, "pnl": bank - start, "platform_cash": px.platform_cash(),
                "open_orders": len(px.open_orders()), "fills": fills}

    def live_summary(self, rows: list[Row]) -> dict[str, Any]:
        r = self.store.one("SELECT * FROM t_portfolio ORDER BY ts DESC LIMIT 1")
        pos_val = sum(mark_value(x.position, x.fv.fv) for x in rows if x.position and x.fv.fv is not None)
        if not r:
            return {"bankroll_at_fv": None, "note": "no portfolio snapshot yet (observe records one every 5 min)"}
        return {"cash": r["cash"], "account_value_platform": r["account_value"], "positions_at_fv": pos_val,
                "bankroll_at_fv": (r["cash"] or 0) + pos_val, "snapshot_age_s": self.clock() - r["ts"],
                "open_orders": self.store.one("SELECT COUNT(*) c FROM t_orders WHERE open=1")["c"]}

    def kalshi_staleness(self) -> dict[str, Any]:
        r = self.store.one("SELECT COUNT(*) n, MIN(ts) oldest, MAX(ts) newest FROM k_latest")
        if not r or not r["n"]:
            return {"tickers": 0}
        now = self.clock()
        stale = self.store.one("SELECT COUNT(*) c FROM k_latest WHERE ts < ?", (now - self.cfg.fv.stale_after_s,))["c"]
        return {"tickers": r["n"], "newest_age_s": now - r["newest"], "oldest_age_s": now - r["oldest"], "stale": stale}

    def leaderboard(self) -> dict[str, Any]:
        r = self.store.one("SELECT * FROM t_leaderboard_meta ORDER BY ts DESC LIMIT 1")
        if not r:
            return {}
        top = self.store.query("SELECT rank, username, pnl FROM t_leaderboard WHERE ts=? ORDER BY rank LIMIT 5", (r["ts"],))
        return {"my_rank": r["my_rank"], "total": r["total"], "age_s": self.clock() - r["ts"],
                "top": [dict(x) for x in top]}
