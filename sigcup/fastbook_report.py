"""The fast book's report sections (post-report orders item 5 a-e and one book 4g, 10-02 pm), read-only: the 2-hourly
digest and the 07:28 report print them.

  a. the cheap-side limiter table - each 20k+ sweep into a fast-book market in the last 3 h: our order on the side it
     hit (level, size), the shares we got, and what stopped us getting more (level, per-market cap, held cap, no
     bid, funding);
  b. realized cash per hour (platform books) and our share of the flow per hour;
  c. free cash now and its low over the last 3 h;
  d. the old-formula stock (lots opened before 16:15 CT 10-02): cost, FV, expected recovery, realized on its exits
     (its losses on their own line: post-report item 2);
  e. the flow takes: what they traded, what opened stock, where the rest went;
  g. round trips under the one-book rule vs the old wall fit over the same hours.
Sources: t_trades (the tape), order_snapshots (our orders, ~2 min), fill_edges (our fills; rebuilt from our own
orders while the platform's fills feed is frozen), lot_ledger, t_portfolio, t_leaderboard, intents, the heartbeat."""

from __future__ import annotations

import bisect
import json
import re
import sqlite3
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

CT = ZoneInfo("America/Chicago")
T_OLD = datetime(2026, 10, 2, 16, 15, tzinfo=CT).timestamp()  # the exit-aware bid rule's start (post-report item 2)
T_FLOW = datetime(2026, 10, 2, 17, 18, tzinfo=CT).timestamp()  # flow takes from deploy 73
T_ONEBOOK = datetime(2026, 10, 2, 23, 5, tzinfo=CT).timestamp()  # one book (deploy 80)
FAST = ("catcher:wall-c", "catcher:wall-r")
SWEEP_MIN = 20_000.0


def ct(t: float) -> str:
    return datetime.fromtimestamp(t, CT).strftime("%H:%M")


def m0(x: float, sign: bool = False) -> str:
    return f"{x:+,.0f}" if sign else f"{x:,.0f}"


def _q(con, sql, args=()):
    try:
        return con.execute(sql, args).fetchall()
    except sqlite3.Error:
        return []


def _one(con, sql, args=()):
    try:
        return con.execute(sql, args).fetchone()
    except sqlite3.Error:
        return None


def _heartbeat(con) -> dict:
    r = _one(con, "SELECT detail FROM heartbeats WHERE process='engine'")
    try:
        return json.loads(r[0]) if r and r[0] else {}
    except ValueError:
        return {}


def _sweeps(con, t0: float, t1: float, min_size: float) -> list[tuple]:
    """[(exchange, start, end, direction +1 buy / -1 dump, size, extreme print)] of the tape between t0 and t1."""
    from .flow import direction, sweeps

    out = []
    by: dict[str, list] = defaultdict(list)
    for r in _q(con, "SELECT exchange_id, ts, price, size FROM t_trades WHERE ts > ? AND ts <= ? ORDER BY exchange_id, ts, "
                     "trade_id", (t0, t1)):
        by[str(r[0])].append((float(r[1]), float(r[2]), float(r[3])))
    for ex, prints in by.items():
        for run in sweeps(prints):
            d = direction(run)
            size = sum(p[2] for p in run)
            if not d or size < min_size:
                continue
            ext = max(p[1] for p in run) if d > 0 else min(p[1] for p in run)
            out.append((ex, run[0][0], run[-1][0], d, size, ext))
    return sorted(out, key=lambda x: x[1])


def limiter_table(con, now: float, hours: float = 3.0, cfg=None) -> list[str]:
    """a. For each 20k+ sweep into a market where the fast book had (or had lately) an order on the side it hit."""
    t0 = now - hours * 3600.0
    snaps = [float(r[0]) for r in _q(con, "SELECT DISTINCT ts FROM order_snapshots WHERE ts > ? AND ts <= ? ORDER BY ts",
                                     (t0 - 600, now))]
    hb = _heartbeat(con)
    bank = float(hb.get("bankroll") or 0.0)
    cc = hb.get("cheap_cap") or {}
    per_bid = bank * float(getattr(getattr(cfg, "catcher", None), "cheap_bid_market_pct", 5.0) or 5.0) / 100.0
    cap_m = float(cc.get("cap_market") or bank * 0.10)
    # the qualifying (market, side) pairs: the fast book had an order there lately
    fast_ex = {(str(r[0]), str(r[1])) for r in _q(con, "SELECT DISTINCT exchange_id, side FROM order_snapshots WHERE ts > ? "
                                                      "AND (strategy LIKE 'catcher:wall-c%' OR strategy LIKE "
                                                      "'catcher:wall-r%')", (t0 - 3600,))}
    skipped = [float(r[0]) for r in _q(con, "SELECT ts FROM events_log WHERE ts > ? AND msg LIKE 'catcher levels skipped "
                                            "for lack of free cash%' ORDER BY ts", (t0 - 600,))]
    grouped: dict[tuple, list] = {}
    for ex, s, e, d, size, ext in _sweeps(con, t0, now, SWEEP_MIN):
        k = (ex, d, int(s // 60))  # one row per market, direction and minute (a seller's 30k prints in a row)
        if k in grouped:
            g = grouped[k]
            g[2] = e
            g[4] += size
            g[5] = min(g[5], ext) if d < 0 else max(g[5], ext)
        else:
            grouped[k] = [ex, s, e, d, size, ext]
    rows = []
    for ex, s, e, d, size, ext in sorted(grouped.values(), key=lambda g: g[1]):
        side = "bid" if d < 0 else "ask"  # a dump hits the bids, a buy sweep the offers
        if (ex, side) not in fast_ex:
            continue
        k = bisect.bisect_right(snaps, s) - 1
        ours = []
        if k >= 0:
            ours = _q(con, "SELECT price, qty, strategy FROM order_snapshots WHERE ts=? AND exchange_id=? AND side=? AND "
                           "(strategy LIKE 'catcher:wall-c%' OR strategy LIKE 'catcher:wall-r%')", (snaps[k], ex, side))
        got = _one(con, "SELECT COALESCE(SUM(qty), 0) q FROM fill_edges WHERE exchange_id=? AND ts >= ? AND ts <= ? AND "
                        "side=? AND (rule LIKE 'catcher:wall-c%' OR rule LIKE 'catcher:wall-r%')",
                   (ex, s - 5, e + 90, "buy" if side == "bid" else "sell"))
        got_q = float(got[0] or 0.0) if got else 0.0
        if not ours:
            j = bisect.bisect_left(skipped, s - 180)
            short = j < len(skipped) and skipped[j] <= e + 180
            lvl, qty, why = None, 0.0, ("funding (no order: levels skipped for lack of free cash)" if short else "no bid")
        else:
            px = max(float(o[0]) for o in ours) if side == "bid" else min(float(o[0]) for o in ours)
            qty = sum(float(o[1]) for o in ours)
            lvl = px
            cash = qty * (px if side == "bid" else 1.0 - px)
            reached = (ext <= px + 1e-9) if side == "bid" else (ext >= px - 1e-9)
            if not reached:
                why = "level (the sweep stopped short)"
            elif got_q < qty - 1:
                why = "level (the sweep's size past our level)" if got_q > 0 else "level / queue"
            elif cash >= per_bid * 0.95:
                why = "per-market cap"
            elif cash >= cap_m * 0.5:
                why = "held cap (market)"
            elif cc.get("trim"):
                why = "held cap (trim)"
            else:
                why = "funding (8x free cash)"
        rows.append((s, ex, d, size, ext, lvl, qty, got_q, why))
    out = [f"a. Fast-book limiter, 20k+ sweeps in fast-book markets, last {hours:g} h ({len(rows)}):"]
    if not rows:
        return out + ["   none"]
    out.append("   time  market  sweep        size  reach | our order        | got     | what stopped more")
    for s, ex, d, size, ext, lvl, qty, got_q, why in rows[-25:]:
        o = f"{'bid' if d < 0 else 'ask'} {qty:>8,.0f} @ {lvl:.3f}" if lvl is not None else "none".ljust(20)
        out.append(f"   {ct(s)} {ex:>6}  {'dump' if d < 0 else 'buy '} {size:>10,.0f}  {ext:.3f} | {o:<20} | "
                   f"{got_q:>7,.0f} | {why}")
    tally = defaultdict(int)
    for r in rows:
        tally[r[8].split(" (")[0]] += 1
    out.append("   stopped by: " + ", ".join(f"{k} {v}" for k, v in sorted(tally.items(), key=lambda kv: -kv[1])))
    return out


def realized_per_hour(con, now: float, hours: int = 6) -> list[str]:
    """b. Realized cash per hour (account value - unrealized, platform books) and our share of the flow per hour (that
    over the growth of the summed P&L of the accounts above 0 on the full leaderboard, every 30 min)."""
    out = [f"b. Realized cash and share of flow per hour, last {hours} h (CT):"]

    def realized(t):
        r = _one(con, "SELECT account_value, unrealized FROM t_portfolio WHERE ts <= ? AND account_value IS NOT NULL AND "
                      "unrealized IS NOT NULL ORDER BY ts DESC LIMIT 1", (t,))
        return None if r is None else float(r[0]) - float(r[1])

    def positive(t):
        r = _one(con, "SELECT MAX(ts) FROM t_leaderboard_meta WHERE period='all_full' AND ts <= ?", (t,))
        if not r or r[0] is None or t - float(r[0]) > 2400:
            return None
        s = _one(con, "SELECT SUM(pnl) FROM t_leaderboard WHERE ts=? AND period='all_full' AND pnl > 0", (r[0],))
        return float(s[0] or 0.0) if s else None

    end = now - (now % 3600)
    cells = []
    for k in range(hours, 0, -1):
        a, b = end - k * 3600, end - (k - 1) * 3600
        ra, rb = realized(a), realized(b)
        pa, pb = positive(a), positive(b)
        rz = (rb - ra) if (ra is not None and rb is not None) else None
        g = (pb - pa) if (pa is not None and pb is not None) else None
        share = f"{rz / g * 100:.1f}%" if (rz is not None and g and g > 0) else "n/a"
        cells.append(f"{ct(a)}-{ct(b)} {m0(rz, True) if rz is not None else 'n/a'} ({share})")
    out.append("   " + "; ".join(cells))
    out.append("   (share = our realized cash in the hour / the growth of the positive accounts' summed P&L on the full "
               "board; n/a where it did not grow)")
    return out


def free_cash(con, now: float, hours: float = 3.0) -> list[str]:
    """c. Free cash now (the engine heartbeat) and its low over the last 3 h (observe's balance reads, ~5 min)."""
    hb = _heartbeat(con)
    r = _one(con, "SELECT MIN(cash), MAX(cash) FROM t_portfolio WHERE ts > ? AND cash IS NOT NULL", (now - hours * 3600,))
    low = r[0] if r else None
    when = _one(con, "SELECT ts FROM t_portfolio WHERE ts > ? AND cash=? ORDER BY ts LIMIT 1", (now - hours * 3600, low)) \
        if low is not None else None
    return [f"c. Free cash now {m0(float(hb.get('cash') or 0.0))}; low over the last {hours:g} h "
            + (f"{m0(float(low))} ({ct(float(when[0]))} CT)" if low is not None and when else "n/a")
            + f"; resting multiple {hb.get('resting_mult')}x"]


def old_formula(con, now: float) -> list[str]:
    """d. The old-formula stock: open lots opened before 16:15 CT 10-02 in fast-book positions (lot ledger) - cost, FV,
    expected recovery (their resting unwind:cheap-old closes: p x price + (1 - p) x FV), realized on their exits."""
    fv = {str(r[0]): float(r[1]) for r in _q(con, "SELECT m.exchange_id, f.fv FROM fv_log f JOIN (SELECT market_id, MAX(ts) t "
                                                   "FROM fv_log WHERE fv IS NOT NULL GROUP BY market_id) l ON l.market_id="
                                                   "f.market_id AND l.t=f.ts JOIN t_markets m ON m.market_id=f.market_id")}
    lots = _q(con, "SELECT exchange_id, side, entry, q_now, origin FROM lot_ledger WHERE gone_at IS NULL AND opened_at < ? "
                   "AND (origin LIKE 'catcher:wall-c%' OR origin LIKE 'taker:flow%' OR origin='unknown')", (T_OLD,))
    cost = val = 0.0
    by_ex: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])
    for ex, side, entry, q, _o in lots:
        f = fv.get(str(ex))
        if f is None:
            continue
        v = float(q) * (f if side == "YES" else 1.0 - f)
        cost += float(q) * float(entry)
        val += v
        by_ex[str(ex)][0] += float(q)
        by_ex[str(ex)][1] += float(q) * float(entry)
        by_ex[str(ex)][2] += v
    snap = _one(con, "SELECT MAX(ts) FROM order_snapshots")
    exp = 0.0
    covered = 0.0
    if snap and snap[0]:
        for oex, side, px, qty in _q(con, "SELECT exchange_id, side, price, qty FROM order_snapshots WHERE ts=? AND "
                                          "strategy='unwind:cheap-old'", (snap[0],)):
            f = fv.get(str(oex))
            r = _one(con, "SELECT reason FROM intents WHERE exchange_id=? AND strategy='unwind:cheap-old' AND kind='quote' "
                          "ORDER BY ts DESC LIMIT 1", (oex,))
            m = re.search(r"after (\d+)% of past", (r[0] if r else "") or "")
            p = float(m.group(1)) / 100.0 if m else 0.0
            if f is None:
                continue
            yes = side == "ask"
            px_side = float(px) if yes else 1.0 - float(px)
            f_side = f if yes else 1.0 - f
            exp += float(qty) * (p * px_side + (1.0 - p) * f_side)
            covered += float(qty)
    rz = _one(con, "SELECT COALESCE(SUM(locked * qty), 0), COALESCE(SUM(CASE WHEN locked < 0 THEN locked * qty ELSE 0 END), "
                   "0), COUNT(*) FROM fill_edges WHERE rule LIKE 'unwind:cheap-old%' AND locked IS NOT NULL")
    out = [f"d. Old-formula stock (lots opened before 16:15 CT 10-02, still open): cost {m0(cost)}, FV {m0(val)}, "
           f"{len(by_ex)} markets; expected recovery of its resting closes {m0(exp)} on {m0(covered)} shares"]
    if rz:
        out.append(f"   realized on its exits (unwind:cheap-old): {m0(float(rz[0]), True)} over {int(rz[2])} fills")
        out.append(f"   its realized LOSSES (post-report item 2, out of the brake): {m0(float(rz[1]), True)}")
    top = sorted(by_ex.items(), key=lambda kv: -kv[1][1])[:6]
    if top:
        out.append("   largest: " + "; ".join(f"{ex} {v[0]:,.0f} sh cost {v[1]:,.0f} FV {v[2]:,.0f}" for ex, v in top))
    return out


def flow_takes(con, now: float) -> list[str]:
    """e. The flow takes since deploy 73: what was sent, what traded, how much of it opened flow-take lots (lot ledger),
    what those lots did, and where the rest went."""
    rows = _q(con, "SELECT exchange_id, side, price, qty, result FROM intents WHERE strategy='taker:flow' AND kind='take' "
                   "AND status IN ('sent','unknown') AND ts > ?", (T_FLOW,))
    sent_q = sent_c = traded = traded_c = 0.0
    by_ex: dict[str, list[float]] = defaultdict(lambda: [0, 0.0, 0.0])
    for ex, side, px, qty, res in rows:
        c = float(px) if side == "bid" else 1.0 - float(px)
        sent_q += float(qty)
        sent_c += float(qty) * c
        try:
            t = float(json.loads(res or "{}").get("quantityTraded") or 0.0)
        except ValueError:
            t = 0.0
        traded += t
        traded_c += t * c
        by_ex[str(ex)][0] += 1
        by_ex[str(ex)][1] += t
        by_ex[str(ex)][2] += t * c
    lots = _q(con, "SELECT exchange_id, side, entry, q_first, q_now, gone_at, order_id FROM lot_ledger WHERE origin LIKE "
                   "'taker:flow%'")
    opened_q = sum(float(r[3]) for r in lots)
    opened_c = sum(float(r[3]) * float(r[2]) for r in lots)
    open_c = sum(float(r[4]) * float(r[2]) for r in lots if r[5] is None)
    closed_orders = defaultdict(list)
    for r in lots:
        closed_orders[str(r[6])].append(r)
    n_closed = sum(1 for v in closed_orders.values() if all(x[5] is not None for x in v))
    t_rep = datetime(2026, 10, 2, 19, 48, tzinfo=CT).timestamp()  # the 3-hour report's cut: 22 takes, 9,632
    first = [r for r in _q(con, "SELECT exchange_id, side, price, qty, result, ts FROM intents WHERE strategy='taker:flow' "
                               "AND kind='take' AND status IN ('sent','unknown') AND ts > ? AND ts <= ?", (T_FLOW, t_rep))]
    f_c = sum(float(r[3]) * (float(r[2]) if r[1] == "bid" else 1.0 - float(r[2])) for r in first)
    f_t = 0.0
    for r in first:
        try:
            f_t += float(json.loads(r[4] or "{}").get("quantityTraded") or 0.0)
        except ValueError:
            pass
    f_lots = [r for r in lots if r[6] and _one(con, "SELECT 1 FROM t_orders o JOIN intents i ON i.intent_id=o.intent_id "
                                                    "WHERE o.order_id=? AND i.ts <= ?", (r[6], t_rep))]
    f_open_q = sum(float(r[3]) for r in f_lots)
    out0 = [f"e0. The 3-hour report's 22 takes (17:18-19:47): {len(first)} takes, {m0(f_c)} at the take's cost; traded "
            f"{m0(f_t)} shares; {m0(f_open_q)} of them opened flow-take lots ({m0(sum(float(r[3]) * float(r[2]) for r in f_lots))}"
            f" at cost; open now {m0(sum(float(r[4]) * float(r[2]) for r in f_lots if r[5] is None))}); the other "
            f"{m0(max(0.0, f_t - f_open_q))} shares closed YES the 840 wall bid had bought (no lot opened)"]
    out = out0 + [f"e. Flow takes since 17:18 CT: {len(rows)} sent, {m0(sent_q)} shares, {m0(sent_c)} at the take's cost "
           f"(qty x limit); traded {m0(traded)} shares, {m0(traded_c)}",
           f"   opened flow-take lots (lot ledger): {m0(opened_q)} shares, {m0(opened_c)} at cost; open now {m0(open_c)}; "
           f"{n_closed} of {len(closed_orders)} takes with lots fully closed",
           f"   the rest ({m0(max(0.0, traded - opened_q))} shares) opened no lot: those takes closed stock we held on the "
           f"other side (840 17:27-19:43: YES the wall bid had just bought at 0.865, sold at 0.855-0.86)",
           "   by market: " + "; ".join(f"{ex} {v[0]:.0f} takes {v[1]:,.0f} sh {v[2]:,.0f}" for ex, v in
                                         sorted(by_ex.items(), key=lambda kv: -kv[1][2])[:6]),
           "   (the 1,708 'open' in the step-1 table was the fills feed's view: it froze at 17:23 CT and held only the "
           "first three 870 takes)"]
    return out


def round_trips_vs_fit(con, now: float, root: Path | None = None) -> list[str]:
    """g. One book 4b vs the old wall fit, since one book started (23:05 CT): fills, round trips and realized profit
    under the round-trip rule (fill_edges catcher:wall-r*, lot ledger) vs what the old wall fit's levels would have
    caught over the same hours (each sweep reaching the fit's level filled; a round trip when a later opposite sweep
    reached the fit's exit; per share)."""
    t0 = max(T_ONEBOOK, now - 24 * 3600)
    f = _one(con, "SELECT COUNT(*), COALESCE(SUM(qty), 0), COALESCE(SUM(qty * CASE WHEN side='buy' THEN price ELSE 1 - price "
                  "END), 0) FROM fill_edges WHERE rule LIKE 'catcher:wall-r%' AND ts > ?", (t0,))
    lots = _q(con, "SELECT exchange_id, side, entry, q_first, gone_at, last_seen FROM lot_ledger WHERE origin LIKE "
                   "'catcher:wall-r%'")
    closed = [r for r in lots if r[4] is not None]
    rz = 0.0
    for ex, side, entry, q, gone, last in closed:
        yes = side == "YES"
        c = _one(con, "SELECT SUM(price * qty), SUM(qty) FROM fill_edges WHERE exchange_id=? AND side=? AND ts > ? AND "
                      "ts <= ?", (ex, "sell" if yes else "buy", float(last) - 600, float(gone) + 60))
        if c and c[1]:
            px = float(c[0]) / float(c[1])
            rz += float(q) * ((px if yes else 1.0 - px) - float(entry))
    out = [f"g. Round trips (one book) vs the old wall fit, since {ct(t0)} CT:",
           f"   rule: {int(f[0]) if f else 0} entry fills, {m0(float(f[1]) if f else 0)} shares, "
           f"{m0(float(f[2]) if f else 0)} at cost; {len(closed)} lots closed of {len(lots)}, realized {m0(rz, True)}"]
    fit_path = (root or Path(__file__).resolve().parents[1]) / "data" / "wall_fit.json"
    try:
        fit = json.loads(fit_path.read_text(encoding="utf-8")).get("markets") or {}
    except (OSError, ValueError):
        fit = None
    if fit is None:
        return out + ["   old wall fit: n/a (no data/wall_fit.json)"]
    mids = {str(r[0]): str(r[1]) for r in _q(con, "SELECT exchange_id, market_id FROM t_markets")}

    def fv_at(ex, t):
        r = _one(con, "SELECT fv FROM fv_log WHERE market_id=? AND ts <= ? AND fv IS NOT NULL ORDER BY ts DESC LIMIT 1",
                 (mids.get(ex), t))
        return float(r[0]) if r else None

    sw = _sweeps(con, t0, now, 10_000.0)
    by_ex: dict[str, list] = defaultdict(list)
    for x in sw:
        by_ex[x[0]].append(x)
    fills = trips = 0
    pnl = 0.0
    for ex, xs in by_ex.items():
        fm = fit.get(ex) or {}
        for k, (_, s, e, d, size, ext) in enumerate(xs):
            side = "bid" if d < 0 else "ask"
            fs = fm.get(side) or {}
            pts = max(5.0, float(fs.get("pts") or 5.0))
            fv = fv_at(ex, s)
            if fv is None:
                continue
            lvl = fv - pts / 100 if side == "bid" else fv + pts / 100
            if not ((ext <= lvl + 1e-9) if side == "bid" else (ext >= lvl - 1e-9)) or not (0.01 <= lvl <= 0.99):
                continue
            fills += 1
            xs_side = fm.get("ask" if side == "bid" else "bid") or {}
            if not xs_side or float(xs_side.get("p") or 0.0) <= 0:
                continue
            xp = lvl + float(xs_side.get("pts") or 0.0) / 100 if side == "bid" else lvl - float(xs_side.get("pts") or 0.0) / 100
            for _, s2, _e2, d2, _sz2, ext2 in xs[k + 1:]:
                if d2 != -d:
                    continue
                if (side == "bid" and ext2 >= xp - 1e-9) or (side == "ask" and ext2 <= xp + 1e-9):
                    trips += 1
                    pnl += abs(xp - lvl)
                    break
    out.append(f"   old wall fit over the same hours (10k+ sweeps, per level): {fills} would-be fills, {trips} round "
               f"trips closed, {pnl * 100:+.1f} pts in all (per share each; sizes are not modelled)")
    return out


def liquidation_section(con, now: float) -> list[str]:
    """10-03 item 7a: the liquidation (10-03 item 1) per position - shares, price vs FV, giveaway, cash freed, time taken
    (start to its last fill); late release fills (retired) shown with it; what is left."""
    r = _one(con, "SELECT value FROM kv WHERE key='liquidation'")
    try:
        st = json.loads(r[0]) if r and r[0] else {}
    except ValueError:
        st = {}
    if not st.get("start"):
        return ["7a. Liquidation: not started"]
    t0 = float(st["start"])
    rows = defaultdict(lambda: [0.0, 0.0, 0.0, 0.0, 0.0, None, ""])  # qty, px*q, fv*q, giveaway, freed, last, rule
    for ex, side, px, q, fv, edge, ts, rule in _q(con, "SELECT exchange_id, side, price, qty, fv, edge, ts, rule FROM fill_edges "
                                                      "WHERE ts >= ? AND (rule LIKE 'unwind:liquidate%' OR rule LIKE "
                                                      "'unwind:release%')", (t0 - 60,)):
        x = rows[(str(ex), "release" if str(rule).startswith("unwind:release") else "liquidation")]
        x[0] += float(q)
        x[1] += float(q) * float(px)
        x[2] += float(q) * float(fv or px)
        x[3] += -min(0.0, float(edge or 0.0))
        x[4] += float(q) * (float(px) if side == "sell" else 1.0 - float(px))
        x[5] = max(x[5] or 0.0, float(ts))
        x[6] = side
    hb = _heartbeat(con)
    ls = hb.get("liquidation") or {}
    out = [f"7a. Liquidation from {ct(t0)} CT: {sum(v[0] for v in rows.values()):,.0f} shares, giveaway "
           f"{sum(v[3] for v in rows.values()):,.0f} vs FV (stop line 8,000), cash freed {sum(v[4] for v in rows.values()):,.0f}; "
           f"left: {ls.get('markets', '?')} markets, {m0(float(ls.get('parked_cost') or 0))} at cost "
           f"({ls.get('parked_pct', '?')}% of bankroll; target < 5% by {ct(t0 + 7200)} CT)"
           + ("; STOPPED at the line" if st.get("stopped") else ""),
           "   market   kind         shares   avg px   avg FV  giveaway   freed   last fill (min in)"]
    for (ex, kind), v in sorted(rows.items(), key=lambda kv: -kv[1][4]):
        out.append(f"   {ex:>6}  {kind:<11} {v[0]:>8,.0f}   {v[1] / v[0]:.3f}    {v[2] / v[0]:.3f}  {v[3]:>8,.0f} "
                   f"{v[4]:>8,.0f}   {ct(v[5])} ({(v[5] - t0) / 60:.0f})")
    if st.get("markets"):
        out.append("   still parked: " + ", ".join(sorted(st["markets"])))
    return out


def hourly_fast(con, now: float, hours: int = 6) -> list[str]:
    """10-03 item 7b: per hour - free cash (end of hour, and its low), sweeps unfunded (20k+ sweeps into a fast-book
    market/side where no order rested while levels were skipped for lack of free cash), and what the fast book
    realized (its closes: unwind:cheap*, locked x shares; the old lots' part shown in brackets)."""
    end = now - (now % 3600)
    lim = limiter_table(con, now, hours + (now - end) / 3600.0)
    unfunded = defaultdict(int)
    for ln in lim:
        m = re.match(r"\s+(\d\d):\d\d\s+\S+\s+(dump|buy)\s.*\| funding", ln)
        if m:
            unfunded[m.group(1)] += 1
    out = [f"7b. Per hour (CT), last {hours} h: free cash (end; low) | sweeps unfunded | fast book realized (old lots)"]
    for k in range(hours, -1, -1):
        a, b = end - k * 3600, min(now, end - (k - 1) * 3600)
        if b <= a:
            continue
        c_end = _one(con, "SELECT cash FROM t_portfolio WHERE ts <= ? AND cash IS NOT NULL ORDER BY ts DESC LIMIT 1", (b,))
        c_low = _one(con, "SELECT MIN(cash) FROM t_portfolio WHERE ts > ? AND ts <= ?", (a, b))
        rz = _one(con, "SELECT COALESCE(SUM(locked * qty), 0), COALESCE(SUM(CASE WHEN rule LIKE 'unwind:cheap-old%' THEN "
                       "locked * qty ELSE 0 END), 0) FROM fill_edges WHERE ts > ? AND ts <= ? AND rule LIKE 'unwind:cheap%' "
                       "AND locked IS NOT NULL", (a, b))
        hh = datetime.fromtimestamp(a, CT).strftime("%H")
        out.append(f"   {ct(a)}-{ct(b)}  {m0(float(c_end[0])) if c_end else 'n/a':>8}; "
                   f"{m0(float(c_low[0])) if c_low and c_low[0] is not None else 'n/a':>7} | {unfunded.get(hh, 0):>3} | "
                   f"{m0(float(rz[0]), True) if rz else 'n/a'} ({m0(float(rz[1]), True) if rz else 'n/a'})")
    return out


def no_exit_share(con, now: float) -> list[str]:
    """10-03 item 7c: the share of bankroll (at FV) in positions with no exit expected within 3 hours - no resting close
    of ours, or one that no opposite sweep reached within 3 h of the entry-side sweeps of the last 24 h (p3 = 0)."""
    hb = _heartbeat(con)
    bank = float(hb.get("bankroll") or 0.0)
    snap = _one(con, "SELECT MAX(ts) FROM t_positions")
    osnap = _one(con, "SELECT MAX(ts) FROM order_snapshots")
    if not snap or not snap[0] or bank <= 0:
        return ["7c. No exit within 3 h: n/a"]
    fv = {str(r[0]): float(r[1]) for r in _q(con, "SELECT m.exchange_id, f.fv FROM fv_log f JOIN (SELECT market_id, MAX(ts) t "
                                                   "FROM fv_log WHERE fv IS NOT NULL GROUP BY market_id) l ON l.market_id="
                                                   "f.market_id AND l.t=f.ts JOIN t_markets m ON m.market_id=f.market_id")}
    closes = defaultdict(list)
    for ex, side, px in _q(con, "SELECT exchange_id, side, price FROM order_snapshots WHERE ts=? AND strategy LIKE 'unwind%'",
                           (osnap[0] if osnap else 0,)):
        closes[str(ex)].append((side, float(px)))
    sw = defaultdict(lambda: {"buy": [], "dump": []})
    for ex, s, e, d, size, ext in _sweeps(con, now - 24 * 3600, now, 10_000.0):
        sw[ex]["buy" if d > 0 else "dump"].append((s, ext))
    none_val = 0.0
    worst = []
    for ex, q in _q(con, "SELECT exchange_id, quantity FROM t_positions WHERE ts=?", (snap[0],)):
        q = float(q or 0)
        f = fv.get(str(ex))
        if abs(q) < 1 or f is None:
            continue
        yes = q > 0
        val = abs(q) * (f if yes else 1.0 - f)
        cl = [px for sd, px in closes.get(str(ex), []) if sd == ("ask" if yes else "bid")]
        p3 = 0.0
        if cl:
            xp = min(cl) if yes else max(cl)
            ent, opp = (sw[str(ex)]["dump"], sw[str(ex)]["buy"]) if yes else (sw[str(ex)]["buy"], sw[str(ex)]["dump"])
            if ent:
                hit = sum(1 for te, _ in ent if any(te < to <= te + 3 * 3600 and ((x >= xp + 0.005 - 1e-9) if yes
                                                                                   else (x <= xp - 0.005 + 1e-9))
                                                    for to, x in opp))
                p3 = hit / len(ent)
        if not cl or p3 <= 0.0:
            none_val += val
            worst.append((val, str(ex), "no close" if not cl else "p3 0"))
    worst.sort(reverse=True)
    return [f"7c. Bankroll with no exit expected within 3 h: {none_val / bank * 100:.1f}% ({m0(none_val)} at FV of "
            f"{m0(bank)}; should read near 0)",
            "   largest: " + ("; ".join(f"{ex} {v:,.0f} ({why})" for v, ex, why in worst[:8]) or "none")]


def bankroll_change(con, t_a: float, t_b: float) -> list[str]:
    """10-03 item 7d: the change of bankroll at FV between t_a and t_b, on the platform's own books (no fill record
    needed - it is incomplete for 17:23-00:09): bankroll at FV = cash + stock at FV = 100,000 + realized cash +
    (stock at FV - stock at cost). Realized cash = account value - unrealized - 100,000 (t_portfolio); stock at cost =
    shares x the platform's average cost (t_positions). The stock-vs-cost change is split into the FV moves on the stock
    held (shares x FV change over each ~5 min snapshot step), the entry edge vs FV of the lots opened in between (lot
    ledger, by the mechanism that opened them), and the rest (stock closed: its gap to cost moved into realized)."""
    import bisect as _b

    mids = {str(r[0]): str(r[1]) for r in _q(con, "SELECT exchange_id, market_id FROM t_markets")}
    fvs: dict[str, tuple[list, list]] = {}

    def fv_at(ex, t):
        mid = mids.get(ex)
        if mid not in fvs:
            rows = _q(con, "SELECT ts, fv FROM fv_log WHERE market_id=? AND fv IS NOT NULL AND ts <= ? AND ts > ? ORDER BY ts",
                      (mid, t_b + 600, t_a - 6 * 3600))
            fvs[mid] = ([float(x[0]) for x in rows], [float(x[1]) for x in rows])
        ts_, vs_ = fvs[mid]
        k = _b.bisect_right(ts_, t) - 1
        return vs_[k] if k >= 0 else None

    def book_at(t):
        s = _one(con, "SELECT MAX(ts) FROM t_positions WHERE ts <= ?", (t,))
        p = _one(con, "SELECT cash, account_value, unrealized FROM t_portfolio WHERE ts <= ? AND account_value IS NOT NULL "
                      "ORDER BY ts DESC LIMIT 1", (t,))
        if not s or not s[0] or not p:
            return None
        val = cost = 0.0
        for ex, q, ac in _q(con, "SELECT exchange_id, quantity, avg_cost FROM t_positions WHERE ts=?", (s[0],)):
            q = float(q or 0)
            f = fv_at(str(ex), t)
            if not q or f is None:
                continue
            val += q * f if q > 0 else -q * (1.0 - f)
            cost += abs(q) * float(ac or 0.0)
        return {"snap": float(s[0]), "cash": float(p[0]), "realized": float(p[1]) - float(p[2]) - 100_000.0,
                "val": val, "cost": cost, "bank": float(p[0]) + val}

    a, b = book_at(t_a), book_at(t_b)
    if a is None or b is None:
        return ["7d. Bankroll-at-FV change: n/a (no snapshots)"]
    snaps = [float(x[0]) for x in _q(con, "SELECT DISTINCT ts FROM t_positions WHERE ts >= ? AND ts <= ? ORDER BY ts",
                                     (a["snap"], b["snap"]))]
    moves = 0.0
    for s0, s1 in zip(snaps, snaps[1:]):
        for ex, q in _q(con, "SELECT exchange_id, quantity FROM t_positions WHERE ts=?", (s0,)):
            f0, f1 = fv_at(str(ex), s0), fv_at(str(ex), s1)
            if f0 is not None and f1 is not None and q:
                moves += float(q) * (f1 - f0)  # YES-signed shares x the YES FV change
    entry = defaultdict(float)
    try:
        from . import ledger as _lg
        for ex, side, px, q, op, origin in _q(con, "SELECT exchange_id, side, entry, q_first, opened_at, origin FROM lot_ledger "
                                                  "WHERE opened_at > ? AND opened_at <= ?", (t_a, t_b)):
            f = fv_at(str(ex), float(op))
            if f is None:
                continue
            o = str(origin or "unknown")
            fam = "RI fade band" if o.startswith("catcher:wall-l") else _lg.family(o)
            entry[fam] += float(q) * (((f if side == "YES" else 1.0 - f)) - float(px))
    except Exception:  # noqa: BLE001 - no ledger
        pass
    d_bank = b["bank"] - a["bank"]
    d_real = b["realized"] - a["realized"]
    d_gap = (b["val"] - b["cost"]) - (a["val"] - a["cost"])
    e_tot = sum(entry.values())
    return [f"7d. Bankroll at FV {ct(t_a)} -> {ct(t_b)} CT: {m0(a['bank'])} -> {m0(b['bank'])} = {m0(d_bank, True)}",
            f"   = realized cash (platform books) {m0(d_real, True)} + stock at FV vs its cost {m0(d_gap, True)} "
            f"({m0(a['val'] - a['cost'], True)} -> {m0(b['val'] - b['cost'], True)})",
            f"   stock vs cost, split: FV moves on the stock held {m0(moves, True)}; entry edge vs FV of the lots opened "
            f"{m0(e_tot, True)} ("
            + ", ".join(f"{k} {m0(v, True)}" for k, v in sorted(entry.items(), key=lambda kv: -abs(kv[1]))) + "); "
            f"the rest {m0(d_gap - moves - e_tot, True)} (stock closed: its gap to cost moved into realized)"]


def sections(con, now: float | None = None, cfg=None) -> list[str]:
    now = now if now is not None else time.time()
    out = ["FAST BOOK (post-report item 5, one book 4g; 10-03 item 7)"]
    t_a = datetime(2026, 10, 2, 19, 47, tzinfo=CT).timestamp()
    t_b = datetime(2026, 10, 3, 0, 9, tzinfo=CT).timestamp()
    for fn in (lambda: liquidation_section(con, now), lambda: hourly_fast(con, now, 6), lambda: no_exit_share(con, now),
               lambda: bankroll_change(con, t_a, t_b),
               lambda: limiter_table(con, now, 3.0, cfg), lambda: realized_per_hour(con, now, 6),
               lambda: free_cash(con, now, 3.0), lambda: old_formula(con, now), lambda: flow_takes(con, now),
               lambda: round_trips_vs_fit(con, now)):
        try:
            out += fn()
        except Exception as e:  # noqa: BLE001 - one section's failure leaves the others
            out.append(f"(section n/a: {type(e).__name__}: {e})")
    return out
