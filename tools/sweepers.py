"""How fast are the sweepers losing money, and how much do they have left? (your 10-01 15:50 item 6)

    python tools/sweepers.py [--hours 6] [--leaderboard]

Tape: t_trades (realtime-captured since 10-01 16:00 CT, plus the REST tape pulled earlier). A sweep is a run
of prints on one exchange, each within 2 s of the previous, prices moving one way (tick rule), at least two
prints or 5,000 shares. The sweeper's loss at FV: buy sweeps sum (price - FV) x size, sell sweeps
(FV - price) x size, with FV = the engine's fair value (fv_log) in force at the print. Per CT hour: sweeps,
giant sweeps (>= 20k SUSQies of the sweeper's money), their money spent, and their loss at FV - the flow
the catchers live on.

--leaderboard (one read per 100 accounts, up to 10): accounts with large negative P&L (the likely sweepers) and what they hold. Their
P&L is marked at the platform's VWAP, which their own sweeps distort, so it overstates what is left.
"""

from __future__ import annotations

import argparse
import bisect
import sys
import time
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

GAP_S = 2.0
MIN_SWEEP_SHARES = 5000
GIANT_SPEND = 20_000.0
CT = -5 * 3600


from sigcup.flow import sweeps  # noqa: E402  (the same detector the engine uses)


def sweep_stats(run: list[tuple[float, float, float]], fv_at) -> dict | None:
    d = (run[-1][1] > run[0][1]) - (run[-1][1] < run[0][1])
    if d == 0:
        return None  # one price: the tick rule cannot tell the aggressor
    loss = spend = shares = 0.0
    for ts, px, q in run:
        f = fv_at(ts)
        if f is None:
            return None
        shares += q
        spend += (px if d > 0 else 1.0 - px) * q  # the sweeper's money (YES bought, or NO bought = YES sold)
        loss += ((px - f) if d > 0 else (f - px)) * q
    return {"t": run[0][0], "dir": d, "shares": shares, "spend": spend, "loss": loss, "p0": run[0][1], "p1": run[-1][1]}


def tape_report(store, hours: float, now: float | None = None) -> list[str]:
    now = time.time() if now is None else now
    t0 = now - hours * 3600
    fvs: dict[str, tuple[list[float], list[float]]] = defaultdict(lambda: ([], []))
    for r in store.query("SELECT market_id, ts, fv FROM fv_log WHERE ts > ? AND fv IS NOT NULL ORDER BY market_id, ts",
                         (t0 - 86400,)):
        fvs[r["market_id"]][0].append(r["ts"])
        fvs[r["market_id"]][1].append(r["fv"])
    by_ex: dict[tuple[str, str], list[tuple[float, float, float]]] = defaultdict(list)
    for r in store.query("SELECT exchange_id, market_id, ts, price, size FROM t_trades WHERE ts > ? ORDER BY exchange_id, ts, trade_id",
                         (t0,)):
        by_ex[(r["exchange_id"], r["market_id"])].append((r["ts"], r["price"], float(r["size"])))
    hourly: dict[int, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    biggest: list[tuple[float, str, dict]] = []
    for (ex, mid), prints in by_ex.items():
        ts_list, fv_list = fvs.get(mid, ([], []))

        def fv_at(t: float, ts_list=ts_list, fv_list=fv_list) -> float | None:
            i = bisect.bisect_right(ts_list, t) - 1
            return fv_list[i] if i >= 0 else None

        for run in sweeps(prints):
            s = sweep_stats(run, fv_at)
            if s is None:
                continue
            h = int((s["t"] + CT) // 3600)
            hh = hourly[h]
            hh["sweeps"] += 1
            hh["spend"] += s["spend"]
            hh["loss"] += s["loss"]
            if s["spend"] >= GIANT_SPEND:
                hh["giant"] += 1
                hh["giant_loss"] += s["loss"]
            biggest.append((s["loss"], ex, s))
    lines = [f"Sweepers, last {hours:g} h (tape: {sum(len(v) for v in by_ex.values()):,} prints on {len(by_ex)} exchanges)",
             "CT hour  sweeps  giant(>=20k)  sweeper money   their loss at FV   (giant sweeps' loss)"]
    tot_loss = 0.0
    for h in sorted(hourly):
        x = hourly[h]
        tot_loss += x["loss"]
        lines.append(f"{time.strftime('%H:00', time.gmtime(h * 3600))}  {x['sweeps']:>6.0f}  {x['giant']:>12.0f}  "
                     f"{x['spend']:>13,.0f}   {x['loss']:>16,.0f}   ({x['giant_loss']:,.0f})")
    lines.append(f"total sweeper loss at FV: {tot_loss:,.0f}")
    biggest.sort(key=lambda b: -b[0])
    for loss, ex, s in biggest[:5]:
        lines.append(f"  {time.strftime('%H:%M:%S', time.gmtime(s['t'] + CT))} ex {ex} {'BUY ' if s['dir'] > 0 else 'SELL'} "
                     f"{s['shares']:>9,.0f} sh {s['p0']:.3f}->{s['p1']:.3f} money {s['spend']:>9,.0f} loss at FV {loss:>9,.0f}")
    return lines


def leaderboard_report(client, pages: int = 10) -> list[str]:
    rows = []
    for k in range(pages):
        d = client.leaderboard(period="all", limit=100, offset=100 * k)
        got = d.get("data") or d.get("entries") or d.get("leaderboard") or []
        rows += got
        if len(got) < 100:
            break
    losers = sorted((r for r in rows if float(r.get("pnl") or 0) < -20_000), key=lambda r: float(r.get("pnl") or 0))
    lines = [f"leaderboard: {len(rows)} accounts; {len(losers)} down more than 20k (VWAP-marked), together "
             f"{sum(float(r.get('pnl') or 0) for r in losers):,.0f}"]
    for r in losers[:10]:
        lines.append(f"  {r.get('username')}: P&L {float(r.get('pnl') or 0):>10,.0f}  trades {r.get('tradesCount')}  "
                     f"volume {float(r.get('volume') or 0):>10,.0f}")
    return lines


def main() -> int:
    from sigcup.config import load_config
    from sigcup.db import Store

    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=float, default=6.0)
    ap.add_argument("--leaderboard", action="store_true", help="also read the full leaderboard (1 read per 100 accounts)")
    args = ap.parse_args()
    cfg = load_config()
    store = Store.open(cfg.path(cfg.general.db_path), process="tools")
    for line in tape_report(store, args.hours):
        print(line)
    if args.leaderboard:
        from sigcup.app import App

        for line in leaderboard_report(App.build(cfg, "tools").tournament()):
            print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
