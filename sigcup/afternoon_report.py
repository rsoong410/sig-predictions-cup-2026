"""10-03 afternoon orders item 4: the digest's and the report's new sections (read-only).

  a. Our own 24 h volume, trades and gain per 1,000 of volume beside the PEERS accounts (the stored
     leaderboard, all-time: our row by the platform's myRank), and their gains hour by hour.
  b. The fixed-size sweeper today (CT): its orders (the prints of one market at one timestamp summing to 30,000 or
     60,000 shares, +-1%) per hour, the markets, and the spread just before each one (the last stored depth).
  c. The touch layer per market: fills each side (fill_edges, touch:b / touch:a), round trips completed (its lots
     closed), realized (lot shrinkage at the market's average closing price), stock held and its age.
  d. The edge map's coverage after 6 hours of the touch layer (data/reports/edge_map_touch_<date>.md, when it exists).
"""
from __future__ import annotations

import json
import time
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

CT = ZoneInfo("America/Chicago")
PEERS = ("peer-a", "peer-b")  # usernames to show beside ours: set to the accounts you want to compare against
REPORTS = Path(__file__).resolve().parents[1] / "data" / "reports"


def _ct(t: float, fmt: str = "%H:%M") -> str:
    return datetime.fromtimestamp(t, CT).strftime(fmt)


def peers(con, now: float) -> list[str]:
    ts_now = con.execute("SELECT MAX(ts) FROM t_leaderboard WHERE period='all'").fetchone()[0]
    if not ts_now:
        return ["4a. Peers: no stored leaderboard"]
    ts_ago = con.execute("SELECT ts FROM t_leaderboard WHERE period='all' AND ts <= ? ORDER BY ts DESC LIMIT 1",
                         (ts_now - 86400,)).fetchone()
    meta = con.execute("SELECT raw FROM t_leaderboard_meta WHERE ts <= ? ORDER BY ts DESC LIMIT 1", (ts_now + 60,)).fetchone()
    my_rank = (json.loads(meta[0]) or {}).get("myRank") if meta and meta[0] else None
    rows = {r[0]: r for r in con.execute("SELECT username, profile_id, pnl, trades, volume, rank FROM t_leaderboard WHERE "
                                         "period='all' AND ts=?", (ts_now,))}
    me = next((r for r in rows.values() if r[5] == my_rank), None) if my_rank else None
    names = ([me[0]] if me else []) + [p for p in PEERS if p in rows]
    out = [f"4a. Us beside the peers (all-time board {_ct(ts_now, '%m-%d %H:%M')} CT; 24 h = since "
           + (_ct(ts_ago[0], '%m-%d %H:%M') if ts_ago else "n/a") + "; volume as the API reports it, cash)",
           f"   {'account':<22} {'rank':>4} {'P&L':>10} {'24 h gain':>10} {'24 h volume':>12} {'trades':>7} {'per 1k vol':>10}"]
    for n in names:
        r = rows[n]
        a = con.execute("SELECT pnl, trades, volume FROM t_leaderboard WHERE period='all' AND ts=? AND profile_id=?",
                        (ts_ago[0], r[1])).fetchone() if ts_ago else None
        if a is None:
            out.append(f"   {n + (' (us)' if me and n == me[0] else ''):<22} {r[5]:>4} {r[2]:>10,.0f}   (not on the board 24 h ago)")
            continue
        g, dv, dt = r[2] - (a[0] or 0), (r[4] or 0) - (a[2] or 0), (r[3] or 0) - (a[1] or 0)
        out.append(f"   {n + (' (us)' if me and n == me[0] else ''):<22} {r[5]:>4} {r[2]:>10,.0f} {g:>+10,.0f} {dv:>12,.0f} "
                   f"{dt:>7,} {(1000 * g / dv) if dv else 0:>+10.1f}")
    if not me:
        out.append("   (our row: not among the stored ranks)")
    # hourly gains of the peers (and ours)
    hours = [ts_now - k * 3600 for k in range(24, -1, -1)]
    series: dict[str, list] = defaultdict(list)
    pid = {n: rows[n][1] for n in names}
    for h in hours:
        snap = con.execute("SELECT MAX(ts) FROM t_leaderboard WHERE period='all' AND ts <= ?", (h,)).fetchone()[0]
        for n, p in pid.items():
            v = con.execute("SELECT pnl FROM t_leaderboard WHERE period='all' AND ts=? AND profile_id=?",
                            (snap, p)).fetchone() if snap else None
            series[n].append(None if v is None else float(v[0]))
    out.append("   hourly gains (the hour ending at):")
    out.append("   " + f"{'':<22}" + "".join(f"{_ct(h):>9}" for h in hours[1:]))
    for n in names:
        s = series[n]
        cells = [(f"{s[k] - s[k - 1]:>+9,.0f}" if s[k] is not None and s[k - 1] is not None else f"{'-':>9}")
                 for k in range(1, len(s))]
        out.append(f"   {n[:22]:<22}" + "".join(cells))
    return out


def sweeper_today(con, now: float) -> list[str]:
    d0 = datetime.fromtimestamp(now, CT).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    groups: dict[tuple[str, float], list] = defaultdict(list)
    for ex, ts, px, sz in con.execute("SELECT exchange_id, ts, price, size FROM t_trades WHERE ts >= ? ORDER BY ts, trade_id",
                                      (d0,)):
        groups[(str(ex), float(ts))].append((float(px), float(sz or 0)))
    hits = []
    for (ex, ts), fills in groups.items():
        size = sum(q for _, q in fills)
        if abs(size - 30_000) <= 300 or abs(size - 60_000) <= 600:
            r = con.execute("SELECT bids, asks FROM t_book_depth WHERE exchange_id=? AND ts < ? ORDER BY ts DESC LIMIT 1",
                            (ex, ts)).fetchone()
            sp = None
            if r:
                b, a = json.loads(r[0] or "[]"), json.loads(r[1] or "[]")
                if b and a:
                    sp = round(a[0][0] - b[0][0], 3)
            hits.append((ts, ex, size, fills[0][0], fills[-1][0], sp))
    out = [f"4b. The fixed-size sweeper today: {len(hits)} orders of 30k/60k since 00:00 CT"]
    if not hits:
        return out
    per_h = Counter(_ct(h[0], "%H") for h in hits)
    out.append("   per hour (CT): " + ", ".join(f"{h}: {n}" for h, n in sorted(per_h.items())))
    out.append("   markets: " + ", ".join(f"{m} x{n}" for m, n in Counter(h[1] for h in hits).most_common(20)))
    sps = Counter(h[5] for h in hits)
    out.append("   spread just before (YES ask - bid): " + ", ".join(f"{s if s is not None else 'n/a'}: {n}"
                                                                    for s, n in sorted(sps.items(), key=lambda x: (x[0] is None, x[0] or 0))))
    out.append("   the last 12: " + "; ".join(f"{_ct(h[0])} {h[1]} {h[2]:,.0f} {h[3]:.3f}->{h[4]:.3f} spread "
                                             f"{h[5] if h[5] is not None else 'n/a'}" for h in hits[-12:]))
    return out


def touch_layer(con, now: float) -> list[str]:
    from . import ledger

    fills = defaultdict(lambda: {"b": [0, 0.0], "a": [0, 0.0]})
    try:
        for ex, rule, q in con.execute("SELECT exchange_id, rule, qty FROM fill_edges WHERE rule LIKE 'touch:%'"):
            tg = (str(rule).split(":") + ["", ""])[1]  # touch:b / touch:a, or the ladder's touch:e<b|a>... / touch:x<b|a>...
            k = "b" if (tg[1:2] if tg[:1] in ("e", "x") else tg[:1]) == "b" else "a"
            fills[str(ex)][k][0] += 1
            fills[str(ex)][k][1] += float(q or 0)
    except Exception:  # noqa: BLE001
        pass
    lots = defaultdict(lambda: {"open": 0.0, "oldest": None, "closed": 0, "realized": 0.0, "cost": 0.0})
    cols = [c[1] for c in con.execute("PRAGMA table_info(lot_ledger)")]
    if not cols:
        return ["4c. Touch layer: no lot ledger"]
    for r in con.execute("SELECT lot_id, exchange_id, side, entry, opened_at, q_first, q_now, gone_at, origin FROM lot_ledger "
                         "WHERE origin LIKE 'touch:%'"):
        lid, ex, sd, entry, op, q1, qn, gone, origin = r
        d = lots[str(ex)]
        if gone is None:
            d["open"] += float(qn or 0)
            d["cost"] += float(qn or 0) * float(entry or 0)
            d["oldest"] = float(op) if d["oldest"] is None else min(d["oldest"], float(op))
        else:
            d["closed"] += 1
        shrink = float(q1 or 0) - float(qn or 0)
        if shrink > 0:  # realized: the shares that left, at the market's average closing price since the lot opened
            side = "sell" if sd == "YES" else "buy"
            cp = con.execute("SELECT SUM(price * qty), SUM(qty) FROM fill_edges WHERE exchange_id=? AND side=? AND ts >= ?",
                             (ex, side, float(op))).fetchone()
            if cp and cp[1]:
                px = float(cp[0]) / float(cp[1])
                d["realized"] += shrink * ((px - float(entry)) if sd == "YES" else ((1.0 - px) - float(entry)))
    exs = sorted(set(fills) | set(lots), key=lambda e: -(lots[e]["cost"] if e in lots else 0))
    out = [f"4c. The touch layer per market ({len(exs)} markets with fills or stock)",
           f"   {'market':<7} {'bid fills':>14} {'offer fills':>14} {'trips':>5} {'realized':>9} {'stock':>9} {'cost':>8} {'oldest':>7}"]
    for e in exs:
        f, d = fills.get(e) or {"b": [0, 0.0], "a": [0, 0.0]}, lots.get(e) or {}
        age = f"{(now - d['oldest']) / 3600:.1f} h" if d.get("oldest") else "-"
        out.append(f"   {e:<7} {f['b'][0]:>4} / {f['b'][1]:>7,.0f} {f['a'][0]:>4} / {f['a'][1]:>7,.0f} {d.get('closed', 0):>5} "
                   f"{d.get('realized', 0.0):>+9,.0f} {d.get('open', 0.0):>9,.0f} {d.get('cost', 0.0):>8,.0f} {age:>7}")
    if not exs:
        out.append("   (no touch fills or stock yet)")
    return out


def edge_coverage(now: float) -> list[str]:
    files = sorted(REPORTS.glob("edge_map_touch_*.md")) if REPORTS.exists() else []
    if not files:
        return ["4d. Edge-map coverage after 6 h of the touch layer: not run yet (due 6 h after deploy 110, ~22:05 CT)"]
    txt = files[-1].read_text(encoding="utf-8").splitlines()
    keep = [ln for ln in txt if ln.startswith(("## 7a", "| long", "| toss", "| near", "Our fills"))]
    return [f"4d. Edge-map coverage after 6 h of the touch layer ({files[-1].name}):"] + ["   " + ln for ln in keep]


def sections(con, now: float | None = None) -> list[str]:
    now = time.time() if now is None else now
    out = ["AFTERNOON ORDERS ITEM 4 (10-03)"]
    for fn in (lambda: peers(con, now), lambda: sweeper_today(con, now), lambda: touch_layer(con, now),
               lambda: edge_coverage(now)):
        try:
            out += fn()
        except Exception as e:  # noqa: BLE001 - one section must not lose the others
            out.append(f"   (section failed: {type(e).__name__}: {e})")
    return out
