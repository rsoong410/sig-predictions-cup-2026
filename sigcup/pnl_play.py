"""10-03 morning orders item 8: the scoreboard by P&L, per play (read-only).

Per play (the lot ledger's families: cheap side, round trips, flow takes, ladders, and the legacy rest), over a window:
P&L = realized cash (what its closes brought in less what its new lots cost) + the change in its open stock valued at
the current best bid for our side (YES: the others' best bid; NO: 1 - the others' best ask; our own orders out of the
book). Lot by lot from the position snapshots (t_positions, ~5 min apart, each with its FIFO lots): a lot's shares at
the window's start and end, its cost when opened inside it, its shrinkage closed at the average price of that market's
closing fills in the window (fill_edges: YES sold for YES lots, YES bought for NO lots). Per 1,000 cash-hours: P&L over
the play's stock at cost summed hour by hour (thousands). Round trips: lots that closed out inside the window.
"""
from __future__ import annotations

import json
import time
from collections import defaultdict

from . import ledger

PLAYS = ("cheap", "touch", "news", "roundtrip", "flow", "ladder", "mid", "cov", "sl", "legacy")
NAMES = {"cheap": "cheap side", "touch": "touch layer", "news": "news takes", "roundtrip": "round trips", "flow": "flow takes", "ladder": "ladders",
         "mid": "mid catcher", "cov": "coverage", "sl": "standing ladder",
         "legacy": "legacy (walls, swept, sniper, other)"}


def _play(origin: str | None) -> str:
    f = ledger.family(origin)
    return f if f in ("cheap", "touch", "news", "roundtrip", "flow", "ladder", "mid", "cov", "sl") else "legacy"


def _snap(con, t: float) -> float | None:
    r = con.execute("SELECT MAX(ts) FROM t_positions WHERE ts <= ?", (t,)).fetchone()
    return float(r[0]) if r and r[0] else None


def lots_at(con, ts: float) -> dict[str, tuple[str, str, float, float]]:
    """{lot_id: (exchange, 'YES'/'NO', entry, shares)} in the position snapshot taken at ts."""
    out: dict[str, tuple[str, str, float, float]] = {}
    for e, raw in con.execute("SELECT exchange_id, raw FROM t_positions WHERE ts=?", (ts,)):
        try:
            d = json.loads(raw or "{}")
        except ValueError:
            continue
        for lot in d.get("lots") or []:
            if lot.get("lotId") is None or lot.get("entryPrice") is None:
                continue
            out[str(lot["lotId"])] = (str(e), str(lot.get("side") or "").upper(), float(lot["entryPrice"]),
                                      abs(float(lot.get("quantity") or 0.0)))
    return out


def tops_at(con, t: float, exs: set[str]) -> dict[str, tuple[float | None, float | None]]:
    """Per exchange: the others' best bid and ask at time t (the last stored depth at or before t, less our own resting
    orders of the order snapshot at or before t)."""
    own: dict[tuple[str, str, float], float] = defaultdict(float)
    try:
        s = con.execute("SELECT MAX(ts) FROM order_snapshots WHERE ts <= ?", (t,)).fetchone()[0]
        for e, side, px, q in (con.execute("SELECT exchange_id, side, price, qty FROM order_snapshots WHERE ts=?", (s,))
                               if s else []):
            if px is not None:
                own[(str(e), str(side), round(float(px), 3))] += float(q or 0.0)
    except Exception:  # noqa: BLE001
        pass
    out: dict[str, tuple[float | None, float | None]] = {}
    for e in exs:
        r = con.execute("SELECT bids, asks FROM t_book_depth WHERE exchange_id=? AND ts <= ? ORDER BY ts DESC LIMIT 1",
                        (e, t)).fetchone()
        if r is None:
            continue
        try:
            b, a = json.loads(r[0] or "[]"), json.loads(r[1] or "[]")
        except ValueError:
            continue
        bb = next((float(p) for p, q in b if float(q) - own.get((e, "bid", round(float(p), 3)), 0.0) > 1e-9), None)
        ba = next((float(p) for p, q in a if float(q) - own.get((e, "ask", round(float(p), 3)), 0.0) > 1e-9), None)
        out[e] = (bb, ba)
    return out


def _val(side: str, q: float, top: tuple[float | None, float | None] | None) -> float:
    if not top:
        return 0.0
    bb, ba = top
    if side == "YES":
        return q * bb if bb is not None else 0.0
    return q * (1.0 - ba) if ba is not None else 0.0


def compute(con, now: float | None = None, hours: float = 24.0) -> dict[str, dict]:
    now = time.time() if now is None else now
    t0 = now - hours * 3600.0
    s0, s1 = _snap(con, t0), _snap(con, now)
    if s0 is None or s1 is None:
        return {}
    l0, l1 = lots_at(con, s0), lots_at(con, s1)
    org = {str(r[0]): (str(r[1] or ""), float(r[2] or 0.0), float(r[3] or 0.0), float(r[4] or 0.0))
           for r in con.execute("SELECT lot_id, origin, opened_at, q_first, entry FROM lot_ledger WHERE opened_at > ? OR "
                                "gone_at IS NULL OR gone_at > ?", (t0 - 86400.0, t0))}
    play_of = {lid: _play(org.get(lid, ("unknown",))[0]) for lid in set(l0) | set(l1) | set(org)}
    # the closing fills' average price per (exchange, lot side) in the window
    close_px: dict[tuple[str, str], list[float]] = defaultdict(lambda: [0.0, 0.0])
    for e, side, px, q in con.execute("SELECT exchange_id, side, price, qty FROM fill_edges WHERE ts > ? AND ts <= ?",
                                      (t0, now)):
        q = float(q or 0.0)
        if side == "sell":  # YES sold: closes YES lots
            a = close_px[(str(e), "YES")]
            a[0] += q * float(px)
        else:  # YES bought: closes NO lots (the NO side's price is 1 - YES)
            a = close_px[(str(e), "NO")]
            a[0] += q * (1.0 - float(px))
        a[1] += q
    exs = {v[0] for v in l0.values()} | {v[0] for v in l1.values()}
    top0, top1 = tops_at(con, s0, {v[0] for v in l0.values()}), tops_at(con, now, exs)
    res = {p: {"realized": 0.0, "v0": 0.0, "v1": 0.0, "cost_in": 0.0, "cash_in": 0.0, "trips": 0, "cash_h": 0.0}
           for p in PLAYS}
    opened_in = {lid for lid, o in org.items() if o[1] > t0}
    for lid in set(l0) | set(l1) | opened_in:
        p = play_of.get(lid, "legacy")
        r = res[p]
        if lid in l0:
            e, sd, entry, q0 = l0[lid]
            r["v0"] += _val(sd, q0, top0.get(e))
        elif lid in opened_in:
            o = org[lid]
            e1 = l1.get(lid)
            q0, entry = o[2], o[3]
            r["cost_in"] += q0 * entry
            if e1 is None:  # opened and closed inside the window: its exchange from the ledger
                row = con.execute("SELECT exchange_id, side FROM lot_ledger WHERE lot_id=?", (lid,)).fetchone()
                if row is None:
                    continue
                e, sd = str(row[0]), str(row[1])
            else:
                e, sd = e1[0], e1[1]
        else:
            continue
        q1 = l1[lid][3] if lid in l1 else 0.0
        if lid in l1:
            r["v1"] += _val(l1[lid][1], q1, top1.get(l1[lid][0]))
        shrink = max(0.0, q0 - q1)
        if shrink > 0:
            cp = close_px.get((e, sd))
            px = (cp[0] / cp[1]) if cp and cp[1] > 0 else None
            if px is None:  # no closing fill seen: valued at the bid now (or its entry)
                t = top1.get(e)
                px = (t[0] if sd == "YES" else (None if t[1] is None else 1.0 - t[1])) if t else None
                px = entry if px is None else px
            r["cash_in"] += shrink * px
            r["realized"] += shrink * (px - entry)
            if q1 <= 1e-9:
                r["trips"] += 1
    # cash-hours: each play's stock at cost, from the snapshots hour by hour
    t = t0
    while t < now:
        s = _snap(con, t)
        if s is not None:
            w = min(1.0, (now - t) / 3600.0)
            for lid, (e, sd, entry, q) in lots_at(con, s).items():
                res[play_of.get(lid, "legacy")]["cash_h"] += q * entry * w
        t += 3600.0
    for p, r in res.items():
        r["pnl"] = r["cash_in"] - r["cost_in"] + r["v1"] - r["v0"]
        r["per_1000h"] = (1000.0 * r["pnl"] / r["cash_h"]) if r["cash_h"] > 1.0 else None
    return res


def lines(con, now: float | None = None) -> list[str]:
    """The per-play table for the digest and the reports: 6 h and 24 h."""
    now = time.time() if now is None else now
    a, b = compute(con, now, 6.0), compute(con, now, 24.0)
    out = ["P&L BY PLAY (10-03 morning item 8): realized cash + the change in open stock at bid; per 1,000 cash-hours at "
           "cost; round trips = lots closed out",
           f"   {'play':<38} {'6 h P&L':>9} {'/1k c-h':>8} {'trips':>5} | {'24 h P&L':>9} {'/1k c-h':>8} {'trips':>5}"]
    for p in PLAYS:
        x, y = a.get(p) or {}, b.get(p) or {}
        if not (x.get("cash_h") or y.get("cash_h") or x.get("trips") or y.get("trips")):
            continue

        def f(v, sign=True):
            return "n/a" if v is None else (f"{v:+,.0f}" if sign else f"{v:,.0f}")

        out.append(f"   {NAMES[p]:<38} {f(x.get('pnl')):>9} {f(x.get('per_1000h')):>8} {x.get('trips', 0):>5} | "
                   f"{f(y.get('pnl')):>9} {f(y.get('per_1000h')):>8} {y.get('trips', 0):>5}")
    return out
