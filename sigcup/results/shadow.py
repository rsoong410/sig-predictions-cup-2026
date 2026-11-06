"""Election night (10-04 eight-hour orders, phase 4b; branch only): race calls -> sigcup/news.py, in SHADOW - what the news
module would cancel and take on a call is computed from our open orders and the others' books, and logged; no order is
ever sent from here.

A call (consolidate.RaceCall, level >= 2, a winner) pins its race: the winner's contract at PIN[level] (0.99, or 0.995 at
L4), the loser's at 1 - that. Per market of the race, as a price event of that size:
  * cancel: our orders on the wrong side of the new price (news.wrong_side: offers under it in the winner's market, bids
    over it in the loser's), whatever play placed them;
  * take: the others' resting orders up to the call's sweep limit (consolidate.PIN: 0.97, or 0.98 at L4), for the
    winner's contract (asks at or under the limit; the loser's: bids at or over 1 - the limit), news.takes with the
    cash the night allows (night_cap of bankroll, split over the race's markets);
  * guard: no new order of ours may rest on the wrong side until the platform converges (news.guard_ok).
Each call is one line of JSON in the shadow log (ts, race, level, winner, sources, per market: cancels, take limit /
shares / cash).
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .. import news
from .consolidate import PIN, RaceCall


@dataclass
class Lv:
    price: float
    quantity: float


@dataclass
class Od:
    order_id: str
    is_yes_bid: bool
    yes_price: float
    quantity: float
    open: bool = True


class ShadowNews:
    def __init__(self, race_markets: Callable[[str], dict[str, str]], books: Callable[[str], tuple[list, list]],
                 orders: Callable[[str], list], log_path: str | Path, cash: float = 0.0, night_cap: float = 0.40):
        """race_markets(race_key) -> {party: exchange id}; books(ex) -> (bids, asks) as [(price, shares)] (the others',
        best first); orders(ex) -> our open orders there (is_yes_bid, yes_price, quantity, order_id)."""
        self.race_markets = race_markets
        self.books = books
        self.orders = orders
        self.log_path = Path(log_path)
        self.cash = cash
        self.night_cap = night_cap
        self.lines: list[dict] = []

    def on_call(self, rc: RaceCall, ts: float | None = None) -> dict | None:
        if rc.disputed or rc.level < 2 or rc.winner is None:
            return None
        ts = time.time() if ts is None else ts
        pin, lim = PIN[rc.level]
        mk = self.race_markets(rc.race_key) or {}
        line = {"ts": ts, "race": rc.race_key, "level": rc.level, "winner": rc.winner, "sources": rc.sources,
                "markets": {}, "sent": 0}
        per_cash = self.cash * self.night_cap / max(1, len(mk))
        for party, ex in mk.items():
            win = party == rc.winner
            price = pin if win else 1.0 - pin
            direction = 1 if win else -1
            ords = [o for o in (self.orders(ex) or []) if getattr(o, "open", True)]
            cancel = [str(o.order_id) for o in news.wrong_side(ords, direction, price, gap=0.0)]
            bids, asks = self.books(ex) or ([], [])
            levels = [Lv(p, q) for p, q in (asks if win else bids)]
            # the sweep limit: the winner's asks at or under lim; the loser's bids at or over 1 - lim
            edge = pin - lim
            t = news.takes(levels, direction, price, edge=edge, cash=per_cash if per_cash > 0 else float("inf"))
            line["markets"][ex] = {"party": party, "price": round(price, 4), "cancel": cancel,
                                   "take": None if t is None else {"limit": t[0], "shares": t[1], "cash": round(t[2], 2)}}
        self.lines.append(line)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(line) + "\n")
        return line


def from_db(con, mapping_path: str | Path | None = None):
    """The night's inputs from the engine's database (read-only): the race's markets (racemap), the others' books (the
    latest stored depth less our orders) and our open orders (the latest order snapshot)."""
    from .. import scoreboard
    from . import racemap

    races = racemap.load(mapping_path)
    snap = con.execute("SELECT MAX(ts) FROM order_snapshots").fetchone()[0]

    def race_markets(key: str) -> dict[str, str]:
        r = races.get(key)
        return {} if r is None else dict(r.markets)

    def books(ex: str):
        b = scoreboard.others_books(con, {ex}).get(ex)
        return b if b is not None else ([], [])

    def orders(ex: str):
        return [Od(str(oid), side == "bid", float(px), float(q)) for oid, side, px, q in con.execute(
            "SELECT order_id, side, price, qty FROM order_snapshots WHERE ts=? AND exchange_id=? AND price IS NOT NULL",
            (snap, ex))] if snap else []

    return race_markets, books, orders
