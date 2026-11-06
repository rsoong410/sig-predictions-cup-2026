"""A simulated tournament built from recorded fixtures, for end-to-end paper runs and tests.

* markets: the 237 real markets captured from the public site on 2026-09-30;
* Kalshi: the race events/markets captured the same night (prices as of capture);
* books: synthetic. Roughly a third of markets get a tight, large two-sided quote around
  the Kalshi mid (SIG-like), the rest a wide small one, and a handful get deliberately
  mispriced orders so the taker and pairs strategies have something to do.
"""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Callable

from .db import Store
from .kalshi.reader import KalshiReader, parse_market_quote
from .mapping import auto_map, write_mapping
from .prices import ask_price, bid_price
from .tournament.public import public_row_to_market
from .tournament.sim import SimExchange

FIXTURES = Path(__file__).resolve().parent.parent / "tests" / "fixtures"


def load_public_markets(path: Path | None = None) -> list:
    d = json.loads((path or FIXTURES / "tsm_public_markets.json").read_text(encoding="utf-8"))
    return [public_row_to_market(r) for r in d["markets"]]


def load_kalshi_events(path: Path | None = None) -> list[dict]:
    return json.loads((path or FIXTURES / "kalshi_race_events.json").read_text(encoding="utf-8"))


def seed_kalshi(store: Store, events: list[dict], ts: float) -> None:
    """Store fixture events/markets and their quotes as if the poller just ran."""
    from .config import KalshiCfg

    r = KalshiReader(KalshiCfg(), store=store)
    r.save_events(events)
    r.store_quotes([parse_market_quote(m, ts) for e in events for m in e.get("markets") or []])
    r.close()


def seed_from_snapshot(sim: SimExchange, path: Path | None = None) -> int:
    """Seed the simulator with the real pre-open books (SIG's quotes) captured from the public site."""
    snap = json.loads((path or FIXTURES / "tsm_public_books_preopen.json").read_text(encoding="utf-8"))
    n = 0
    for mid, m in snap["markets"].items():
        for b in m.get("books") or []:
            ex = str(b["exchangeId"])
            if ex not in sim.by_exchange:
                continue
            for lv in b.get("bids") or []:
                sim.seed_quote(ex, lv["price"], None, size=int(lv["quantity"]), owner="sig")
                n += 1
            for lv in b.get("asks") or []:
                sim.seed_quote(ex, None, lv["price"], size=int(lv["quantity"]), owner="sig")
                n += 1
    return n


def build_world(
    store: Store,
    mapping_path: Path,
    *,
    clock: Callable[[], float],
    seed: int = 7,
    n_mispriced: int = 6,
    books: str = "synthetic",  # "synthetic" | "snapshot" (real pre-open SIG books + student mistakes)
) -> tuple[SimExchange, dict[str, float]]:
    rng = random.Random(seed)
    markets = load_public_markets()
    events = load_kalshi_events()
    seed_kalshi(store, events, clock())
    rows = auto_map(markets, events)
    write_mapping(mapping_path, rows)
    k_mid: dict[str, float] = {}
    for e in events:
        for m in e.get("markets") or []:
            q = parse_market_quote(m, 0)
            if q.mid is not None:
                k_mid[m["ticker"]] = q.mid
    sim = SimExchange(clock=clock)
    fair: dict[str, float] = {}
    for mk in markets:
        sim.add_market(mk.market_id, mk.exchange_id, mk.title, mk.category)
    by_id = {r.tournament_id: r for r in rows}
    ids = sorted(by_id)
    mispriced = set(rng.sample(ids, n_mispriced))
    if books == "snapshot":
        seed_from_snapshot(sim)
    for mid in ids:
        r = by_id[mid]
        km = k_mid.get(r.kalshi_ticker) if r.kalshi_ticker else None
        if km is None:
            continue
        fv = 1 - km if r.side_flip else km
        fair[mid] = fv
        ex = r.exchange_id
        if books == "snapshot":
            pass  # SIG's real quotes are already in; only add the student mistakes below
        elif rng.random() < 0.33:
            sim.seed_quote(ex, bid_price(fv - 0.01), ask_price(fv + 0.01), size=1000, owner="sig")
        else:
            b, a = bid_price(fv - 0.06), ask_price(fv + 0.06)
            sim.seed_quote(ex, b if b >= 0.005 else None, a if a <= 0.995 else None, size=50, owner="student")
        if mid in mispriced:
            if books == "snapshot":
                # Realistic: a student's limit order goes through the matching engine, so anything that
                # crosses SIG's +/-4 quotes trades with SIG at once; what is left rests inside SIG's spread.
                if fv > 0.2:
                    sim.submit_other(ex, False, ask_price(max(0.005, fv - 0.10)), 200)
                else:
                    sim.submit_other(ex, True, bid_price(min(0.995, fv + 0.10)), 200)
            elif fv > 0.2:
                sim.seed_quote(ex, None, ask_price(max(0.005, fv - 0.10)), size=200, owner="student")
            else:
                sim.seed_quote(ex, bid_price(min(0.995, fv + 0.10)), None, size=200, owner="student")
    return sim, fair
