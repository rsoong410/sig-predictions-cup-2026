"""Stale walls after a Kalshi move (your 10-01 17:50 E9, paper): what a news sniper would have had.

    python tools/news_moves.py [--hours 6] [--move 3] [--wrong 4]

For every Kalshi mid move of at least --move pts between two consecutive polls of one mapped market, the
tournament book right after the poll (the realtime-fed history, t_book_depth) is checked against the new FV:
levels now at least --wrong pts on the wrong side (bids above FV + wrong, offers below FV - wrong) are stale.
Then the later book snapshots show how long until no stale level is left (the wall bots re-anchoring).
Prints each event and a summary: events, stale shares and their edge at the new FV, median time to re-anchor.
Reads the local DB only (no API, no Kalshi calls).
"""

from __future__ import annotations

import argparse
import bisect
import csv
import json
import statistics
import sys
import time
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def stale_levels(bids, asks, fv: float, wrong: float):
    """[(side, price, qty, edge)] of levels at least `wrong` (price units) on the wrong side of fv."""
    out = [("bid", p, q, p - fv) for p, q in bids if p >= fv + wrong - 1e-9]
    out += [("ask", p, q, fv - p) for p, q in asks if p <= fv - wrong + 1e-9]
    return out


def events(store, mapping_rows, t0: float, t1: float, move: float, wrong: float, horizon_s: float = 600.0):
    by_ticker: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for r in store.query("SELECT ts, ticker, yes_bid, yes_ask FROM k_quotes WHERE ts BETWEEN ? AND ? AND yes_bid IS NOT NULL "
                         "AND yes_ask IS NOT NULL ORDER BY ticker, ts", (t0 - 600, t1)):
        by_ticker[r["ticker"]].append((r["ts"], (r["yes_bid"] + r["yes_ask"]) / 2.0))
    books: dict[str, list[tuple[float, list, list]]] = defaultdict(list)
    for r in store.query("SELECT ts, exchange_id, bids, asks FROM t_book_depth WHERE ts BETWEEN ? AND ? ORDER BY exchange_id, ts",
                         (t0 - 600, t1 + horizon_s)):
        books[r["exchange_id"]].append((r["ts"], json.loads(r["bids"]), json.loads(r["asks"])))
    out = []
    for m in mapping_rows:
        tk, ex = (m.get("kalshi_ticker") or "").strip(), m.get("exchange_id")
        if not tk or not ex or tk not in by_ticker:
            continue
        flip = str(m.get("side_flip", "")).strip().lower() in ("1", "true", "yes")
        series = by_ticker[tk]
        bk = books.get(ex, [])
        bts = [b[0] for b in bk]
        for (ta, ma), (tb, mb) in zip(series, series[1:]):
            if tb < t0 or abs(mb - ma) < move - 1e-9:
                continue
            fv = 1.0 - mb if flip else mb
            i = bisect.bisect_right(bts, tb) - 1  # the book as it stood when the move was seen
            if i < 0:
                continue
            st = stale_levels(bk[i][1], bk[i][2], fv, wrong)
            if not st:
                out.append({"ex": ex, "t": tb, "move": (mb - ma), "fv": fv, "n": 0, "sh": 0.0, "edge": 0.0, "gone_s": 0.0})
                continue
            gone = None
            for j in range(i + 1, len(bk)):
                if bk[j][0] > tb + horizon_s:
                    break
                if not stale_levels(bk[j][1], bk[j][2], fv, wrong):
                    gone = bk[j][0] - tb
                    break
            out.append({"ex": ex, "t": tb, "move": (mb - ma), "fv": fv, "n": len(st), "sh": sum(x[2] for x in st),
                        "edge": sum(x[2] * x[3] for x in st), "gone_s": gone})
    return out


def main() -> int:
    from sigcup.config import load_config
    from sigcup.db import Store

    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=float, default=6.0)
    ap.add_argument("--move", type=float, default=3.0)
    ap.add_argument("--wrong", type=float, default=4.0)
    args = ap.parse_args()
    cfg = load_config()
    store = Store.open(cfg.path(cfg.general.db_path), process="tools")
    rows = list(csv.DictReader(open(cfg.path(cfg.fv.mapping_file), encoding="utf-8")))
    now = time.time()
    ev = events(store, rows, now - args.hours * 3600, now, args.move / 100.0, args.wrong / 100.0)
    with_st = [e for e in ev if e["n"]]
    print(f"Kalshi moves >= {args.move:g} pts in {args.hours:g} h: {len(ev)}; with stale levels (>= {args.wrong:g} pts wrong): "
          f"{len(with_st)}")
    for e in sorted(with_st, key=lambda e: -e["edge"])[:15]:
        g = "not within 10 min" if e["gone_s"] is None else f"{e['gone_s']:.0f} s"
        print(f"  {time.strftime('%H:%M:%S', time.gmtime(e['t'] - 5 * 3600))} ex {e['ex']:>5} move {e['move'] * 100:+.1f} -> FV "
              f"{e['fv']:.3f}: {e['n']} stale levels, {e['sh']:,.0f} sh, edge {e['edge']:,.0f}; re-anchored in {g}")
    if with_st:
        gs = [e["gone_s"] for e in with_st if e["gone_s"] is not None]
        print(f"summary: stale shares {sum(e['sh'] for e in with_st):,.0f}, edge at the new FV {sum(e['edge'] for e in with_st):,.0f}; "
              f"median re-anchor {statistics.median(gs):.0f} s over {len(gs)} events" if gs else "summary: none re-anchored in 10 min")
    return 0


if __name__ == "__main__":
    sys.exit(main())
