"""Daily wall fit (the owner's four-day orders, items 2-4): where each market's walls should rest.

    python tools/wall_fit.py [--db /opt/sigcup/data/sigcup.db] [--hours 24] [--out data/wall_fit.json]

For every market and side, from the sweeps of the last --hours on the tape (t_trades, sigcup.flow's sweep runs of
>= --min-shares shares): how far past FV each sweep reached (in pts; buy sweeps lift offers above FV, sell sweeps
hit bids below it), and for each distance d >= the floor, the fill probability P(d) = share of the tape's hours in
which at least one sweep reached d. The wall rests at the d that maximizes d x P(d) (edge per share x fill
probability). Fewer than --min-n sweeps reaching that d: the tape is too thin to tell, so the floor (5 pts). The
same fit with a 12-pt floor gives the near-certain fades (item 4), with the furthest reach of the window.
Reads the DB only (read-only); writes one JSON file the engine reloads when it changes (catcher.wall_fit_file).
"""

from __future__ import annotations

import argparse
import bisect
import json
import os
import sqlite3
import sys
import time
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

GRID = [x / 2 for x in range(10, 121)]  # 5.0 .. 60.0 pts in half points


def fit_side(reaches: list[tuple[int, float]], n_hours: int, floor: float, min_n: int) -> dict:
    """reaches: (hour index, pts past FV) per sweep on one side. -> the fitted distance and its numbers."""
    best = None
    for d in GRID:
        if d < floor - 1e-9:
            continue
        hit_hours = {h for h, r in reaches if r >= d - 1e-9}
        n = sum(1 for _, r in reaches if r >= d - 1e-9)
        if not hit_hours:
            break  # nothing reaches further out
        p = len(hit_hours) / max(1, n_hours)
        e = d * p
        if best is None or e > best["e"] + 1e-12:
            best = {"pts": d, "p": round(p, 4), "n": n, "e": round(e, 4)}
    mx = max((r for _, r in reaches), default=0.0)
    if best is None or best["n"] < min_n:
        hit = {h for h, r in reaches if r >= floor - 1e-9}
        p = len(hit) / max(1, n_hours)
        return {"pts": floor, "p": round(p, 4), "n": sum(1 for _, r in reaches if r >= floor - 1e-9),
                "e": round(floor * p, 4), "thin": True, "max_reach": round(mx, 2)}
    return {**best, "thin": False, "max_reach": round(mx, 2)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/opt/sigcup/data/sigcup.db")
    ap.add_argument("--hours", type=float, default=24.0)
    ap.add_argument("--min-shares", type=float, default=5000.0)
    ap.add_argument("--min-n", type=int, default=3)
    ap.add_argument("--floor", type=float, default=5.0)
    ap.add_argument("--fade-floor", type=float, default=12.0)
    ap.add_argument("--out", default=str(ROOT / "data" / "wall_fit.json"))
    ap.add_argument("--now", type=float, default=None)
    ap.add_argument("--min-fresh-h", type=float, default=6.0,
                    help="item 9: refit only with this many hours of fresh tape (else keep the last good fit)")
    args = ap.parse_args()
    from sigcup.flow import direction, sweeps

    con = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA query_only = ON")
    now = args.now or time.time()
    from sigcup.tape import coverage

    fresh, eff, newest = coverage(con, now)
    if args.min_fresh_h and fresh < args.min_fresh_h and os.path.exists(args.out):
        print(f"wall fit: kept the last good fit ({args.out}): the tape has {fresh:.1f} h of fresh coverage "
              f"(< {args.min_fresh_h:g} h; feed out or just back)")
        return 0
    t0 = now - args.hours * 3600
    mk = {r["exchange_id"]: (r["market_id"], r["title"]) for r in con.execute("SELECT exchange_id, market_id, title FROM t_markets")}
    fvh: dict[str, tuple[list[float], list[float]]] = {}
    for r in con.execute("SELECT market_id, ts, fv FROM fv_log WHERE ts > ? AND ts <= ? AND fv IS NOT NULL ORDER BY market_id, ts",
                         (t0 - 6 * 3600, now)):
        a = fvh.setdefault(r["market_id"], ([], []))
        a[0].append(r["ts"])
        a[1].append(r["fv"])

    def fv_at(mid: str, t: float) -> float | None:
        a = fvh.get(mid)
        if not a:
            return None
        i = bisect.bisect_right(a[0], t) - 1
        return a[1][i] if i >= 0 else None

    hours = set()
    by_side: dict[tuple[str, str], list[tuple[int, float]]] = defaultdict(list)
    cur_ex, prints = None, []

    def flush(ex, prints):
        if not prints or ex not in mk:
            return
        mid = mk[ex][0]
        for run in sweeps(prints):
            sh = sum(p[2] for p in run)
            d = direction(run)
            if d == 0 or sh < args.min_shares:
                continue
            f = fv_at(mid, run[0][0])
            if f is None:
                continue
            if d > 0:
                reach = (max(p[1] for p in run) - f) * 100
                side = "ask"
            else:
                reach = (f - min(p[1] for p in run)) * 100
                side = "bid"
            if reach > 0:
                by_side[(ex, side)].append((int((run[0][0] - t0) // 3600), reach))

    for r in con.execute("SELECT exchange_id, ts, price, size FROM t_trades WHERE ts > ? AND ts <= ? ORDER BY exchange_id, ts, trade_id",
                         (t0, now)):
        hours.add(int((r["ts"] - t0) // 3600))
        if r["exchange_id"] != cur_ex:
            flush(cur_ex, prints)
            cur_ex, prints = r["exchange_id"], []
        prints.append((r["ts"], r["price"], float(r["size"])))
    flush(cur_ex, prints)
    n_hours = max(1, len(hours))
    out = {"generated": now, "hours": args.hours, "tape_hours": n_hours, "min_shares": args.min_shares,
           "floor": args.floor, "fade_floor": args.fade_floor, "markets": {}}
    for (ex, side), reaches in sorted(by_side.items()):
        m = out["markets"].setdefault(ex, {"title": mk.get(ex, ("", ""))[1]})
        fs = fit_side(reaches, n_hours, args.floor, args.min_n)
        ff = fit_side(reaches, n_hours, args.fade_floor, args.min_n)
        fs.update({"fade_pts": ff["pts"], "fade_p": ff["p"], "fade_n": ff["n"], "fade_thin": ff["thin"]})
        m[side] = fs
    tmp = args.out + ".tmp"
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(out, fh, indent=1)
    os.replace(tmp, args.out)
    fitted = sum(1 for m in out["markets"].values() for s in ("bid", "ask") if s in m and not m[s]["thin"])
    print(f"wall fit: {len(out['markets'])} markets with sweeps, {fitted} sides fitted (others at the floor), "
          f"tape {n_hours} h -> {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
