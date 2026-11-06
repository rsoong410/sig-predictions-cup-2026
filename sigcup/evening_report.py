"""10-03 evening orders item 7: the digest's and the report's new sections (read-only).

  a. Per position: cost, value at bid for our size (the full position walked down the others' resting book, our own orders
     out), value at Kalshi (FV), age (the oldest open lot, and the size-weighted one), its resting exit (our closing orders:
     unwind*, the touch ladder's exits, risk), and the play that opened it (the lot ledger's origin families, by shares).
  b. The touch ladder (evening item 1), per level: the shares resting ahead of us when a fill came (estimate: the others'
     shares at our price when the order went in, less the prints at that price before the fill), the shares we got, and
     realized per round trip in ticks (its own entry fills matched first-in first-out with its exit fills, per market).
  c. Our 24 h volume and gain per 1,000 beside the peer accounts (afternoon_report.peers).
"""
from __future__ import annotations

import json
import statistics
import time
from collections import defaultdict
from datetime import datetime
from zoneinfo import ZoneInfo

CT = ZoneInfo("America/Chicago")
TICK = 0.005


def _ct(t: float, fmt: str = "%H:%M") -> str:
    return datetime.fromtimestamp(t, CT).strftime(fmt)


def positions(con, now: float) -> list[str]:
    from . import pnl_play, scoreboard

    pos_ts = con.execute("SELECT MAX(ts) FROM t_positions").fetchone()[0]
    if not pos_ts:
        return ["7a. Positions: no position snapshot"]
    rows = [(str(e), str(m), float(q or 0.0), float(ac or 0.0), raw) for e, m, q, ac, raw in con.execute(
        "SELECT exchange_id, market_id, quantity, avg_cost, raw FROM t_positions WHERE ts=?", (pos_ts,))
        if abs(float(q or 0.0)) > 1e-9]
    books = scoreboard.others_books(con, {r[0] for r in rows})
    try:
        origin = {str(lid): str(o or "") for lid, o in con.execute("SELECT lot_id, origin FROM lot_ledger WHERE gone_at IS NULL")}
    except Exception:  # noqa: BLE001 - no ledger: the plays unknown
        origin = {}
    orders: dict[str, list] = defaultdict(list)
    try:
        snap = con.execute("SELECT MAX(ts) FROM order_snapshots").fetchone()[0]
        for e, side, px, q, strat in (con.execute("SELECT exchange_id, side, price, qty, strategy FROM order_snapshots WHERE "
                                                  "ts=?", (snap,)) if snap else []):
            orders[str(e)].append((str(side), float(px or 0.0), float(q or 0.0), str(strat or "")))
    except Exception:  # noqa: BLE001 - no snapshots: no exits shown
        pass
    out = [f"7a. Positions at {_ct(pos_ts, '%m-%d %H:%M')} CT ({len(rows)}; cost at our average; at bid = the full position "
           "walked down the others' resting book; age = oldest lot / size-weighted)",
           f"   {'market':<7} {'held':>11} {'cost':>8} {'at bid':>8} {'at Kalshi':>9} {'age h':>11} "
           f"{'resting exit':<34} play (shares)"]
    tot = [0.0, 0.0, 0.0]
    lines = []
    for e, m, q, ac, raw in rows:
        long_yes = q > 0
        cost = abs(q) * ac
        b = books.get(e, ([], []))
        at_bid = scoreboard.walk_value(q, *b)
        f = con.execute("SELECT fv FROM fv_log WHERE market_id=? AND fv IS NOT NULL ORDER BY ts DESC LIMIT 1", (m,)).fetchone()
        at_k = None if f is None else abs(q) * (float(f[0]) if long_yes else 1.0 - float(f[0]))
        try:
            lots = (json.loads(raw or "{}") or {}).get("lots") or []
        except ValueError:
            lots = []
        plays: dict[str, float] = defaultdict(float)
        ages, wsum, qsum = [], 0.0, 0.0
        from .timeutil import parse_iso

        for lot in lots:
            lq = abs(float(lot.get("quantity") or 0.0))
            plays[pnl_play._play(origin.get(str(lot.get("lotId")), "unknown"))] += lq
            t = parse_iso(lot.get("openedAt")) if lot.get("openedAt") else None
            if t is not None:
                a = (now - t.timestamp()) / 3600.0
                ages.append(a)
                wsum += a * lq
                qsum += lq
        close_side = "ask" if long_yes else "bid"
        ex = [(px, oq, st) for sd, px, oq, st in orders.get(e, []) if sd == close_side
              and (st.startswith(("unwind", "risk", "touch:x")) or st in ("touch:a", "touch:b"))]
        ex_txt = "; ".join(f"{oq:,.0f}@{px:.3f} {st.split(':', 1)[-1][:10]}" for px, oq, st in sorted(ex)[:3]) or "none"
        age = f"{max(ages):.1f}/{wsum / qsum:.1f}" if ages and qsum else "-"
        lines.append((cost, f"   {e:<7} {q:>+11,.0f} {cost:>8,.0f} {at_bid:>8,.0f} "
                            f"{(f'{at_k:,.0f}' if at_k is not None else 'n/a'):>9} {age:>11} {ex_txt[:34]:<34} "
                            + ", ".join(f"{p} {v:,.0f}" for p, v in sorted(plays.items(), key=lambda x: -x[1]))))
        tot[0] += cost
        tot[1] += at_bid
        tot[2] += at_k or 0.0
    out += [ln for _, ln in sorted(lines, key=lambda x: -x[0])]
    out.append(f"   {'all':<7} {'':>11} {tot[0]:>8,.0f} {tot[1]:>8,.0f} {tot[2]:>9,.0f}")
    return out


def ladder(con, now: float) -> list[str]:
    """7b: the touch ladder's fills per level (role e = entry, x = exit; level 'in' = one tick inside, k = k ticks
    behind the best price when placed)."""
    n_orders = con.execute("SELECT COUNT(*) FROM intents WHERE (strategy LIKE 'touch:e%' OR strategy LIKE 'touch:x%') AND "
                           "kind='quote' AND status='sent'").fetchone()[0]
    if not n_orders:
        return ["7b. Touch ladder: no ladder orders yet"]
    fills = []  # (ts, exchange, role, level, YES side of our order, YES price, qty, ahead at fill)
    # the fills (fill_edges: the platform's fills feed, its rule = our order's tag); each to the latest placement of that
    # tag in that market before it (the ladder never rests two orders at one price and side)
    for ts, ex, side, px, qty, rule in con.execute("SELECT ts, exchange_id, side, price, qty, rule FROM fill_edges WHERE "
                                                   "rule LIKE 'touch:e%' OR rule LIKE 'touch:x%' ORDER BY ts"):
        tag = ":".join(str(rule).split(":")[:2])
        r = con.execute("SELECT ts, sizing FROM intents WHERE exchange_id=? AND strategy=? AND kind='quote' AND ts <= ? "
                        "ORDER BY ts DESC LIMIT 1", (str(ex), tag, float(ts))).fetchone()
        try:
            lad = (json.loads(r[1] or "{}") or {}).get("ladder") or {} if r else {}
        except ValueError:
            lad = {}
        t0 = float(r[0]) if r else float(ts)
        printed = con.execute("SELECT COALESCE(SUM(size), 0) FROM t_trades WHERE exchange_id=? AND ts > ? AND ts < ? AND "
                              "ABS(price - ?) < 1e-9", (str(ex), t0, float(ts) - 2.0, float(px))).fetchone()[0]
        ahead = max(0.0, float(lad.get("ahead") or 0.0) - float(printed or 0.0))
        oside = "bid" if str(side) == "buy" else "ask"  # (a YES buy filled our YES bid)
        fills.append((float(ts), str(ex), tag[6], str(lad.get("level", "?")), oside, float(px), float(qty or 0.0), ahead))
    meta = range(int(n_orders))
    out = [f"7b. Touch ladder ({len(meta)} orders placed, {len(fills)} fills): per level, the shares ahead of us when a fill "
           "came (the others at our price when placed, less the prints there before the fill), the shares we got",
           f"   {'role/level':<11} {'fills':>5} {'shares got':>11} {'ahead median':>13} {'ahead mean':>11}"]
    grp: dict[tuple[str, str], list] = defaultdict(list)
    for f in fills:
        grp[(f[2], f[3])].append(f)
    for (role, lvl), fs in sorted(grp.items()):
        ah = [f[7] for f in fs]
        out.append(f"   {('entry' if role == 'e' else 'exit') + ' ' + lvl:<11} {len(fs):>5} {sum(f[6] for f in fs):>11,.0f} "
                   f"{statistics.median(ah):>13,.0f} {sum(ah) / len(ah):>11,.0f}")
    # realized per round trip in ticks: per market, entries matched first-in first-out with exits (contract terms)
    by_ex: dict[str, list] = defaultdict(list)
    for f in fills:
        by_ex[f[1]].append(f)
    trips: dict[str, list] = defaultdict(list)  # entry level -> [(shares, ticks)]
    cash = 0.0
    for ex, fs in by_ex.items():
        q_ent = [f for f in fs if f[2] == "e"]
        cheap_yes = bool(q_ent) and q_ent[0][4] == "bid"  # (an entry YES bid: YES is the cheap contract)
        book = []  # [shares left, contract price, level]
        for f in sorted(fs):
            c_px = f[5] if cheap_yes else 1.0 - f[5]
            if f[2] == "e":
                book.append([f[6], c_px, f[3], 0.0, 0.0])
                continue
            left = f[6]
            for lot in book:
                if left <= 1e-9:
                    break
                take = min(lot[0], left)
                if take <= 0:
                    continue
                lot[0] -= take
                lot[3] += take
                lot[4] += take * (c_px - lot[1])
                left -= take
                if lot[0] <= 1e-9:
                    trips[lot[2]].append((lot[3], lot[4] / lot[3] / TICK if lot[3] else 0.0))
                    cash += lot[4]
    if trips:
        out.append("   round trips (entry fills closed by the ladder's own exits), per entry level: count, ticks a share")
        for lvl, tl in sorted(trips.items()):
            sh = sum(x[0] for x in tl)
            out.append(f"   entry {lvl:<5} {len(tl):>4} trips, {sh:>9,.0f} shares, "
                       f"{sum(x[0] * x[1] for x in tl) / sh if sh else 0:+.2f} ticks a share on average")
        out.append(f"   realized by the ladder's own round trips: {cash:+,.0f}")
    else:
        out.append("   round trips: none closed by the ladder's own exits yet")
    return out


def sections(con, now: float | None = None) -> list[str]:
    now = time.time() if now is None else now
    out = ["EVENING ORDERS ITEM 7 (10-03)"]
    from . import afternoon_report

    for fn in (lambda: positions(con, now), lambda: ladder(con, now),
               lambda: ["7c. " + ln[4:] if ln.startswith("4a. ") else ln for ln in afternoon_report.peers(con, now)]):
        try:
            out += fn()
        except Exception as e:  # noqa: BLE001 - one section must not lose the others
            out.append(f"   (section failed: {type(e).__name__}: {e})")
    return out
