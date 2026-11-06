"""Replay the engine's planning against the last hour of recorded data before a deploy (overnight orders B2).

    python tools/replay_check.py [--minutes 60] [--step 5] [--db /opt/sigcup/data/sigcup.db]

Copies what the plan needs from the live DB (read-only) into a scratch DB in /tmp: markets, FV history, the trade
tape (24 h), fill_edges, kv, and the last hour of book depth, positions, cash and our open orders (order_snapshots).
Then, every --step minutes over the last --minutes, rebuilds the market states as they were and runs exactly what
the engine loop runs (Engine.plan -> _dedupe -> allocate -> cap_resting_sells), with no client and no executor:
nothing is sent. It checks the rules of the overnight orders on every result and exits non-zero on a violation:
  A1  release takes only at FV - 0.02 or better, the hour's giveaway of all closes within the budget
  A3  per position, resting sells after the loop <= shares held (after its takes)
  A4  every other close at FV - 0.01 or better; walls >= the wall floor from FV; seller bids inside 0.10-0.90;
      no quote crosses the others' book
  I3  (orders after R1-R4 item 3, catcher.cheap_flow) cheap-side orders only in markets swept both ways lately, at
      the reach levels >= 0.03 apart; the stock's closes never under cost + 0.03; open stock + cheap-side orders
      within the cost cap; no new order meets one of our own on the other side, in any market
  O   (10-03 evening item 6) an order sale only in its market, a take that closes, at min_px or better, <= the stock
  E5  (10-03 evening item 5) an exit_at_reach market's close where the opposite sweeps reach (past the FV floor)
With --chain N (10-10), a step whose lines include a "must be gone" one runs on to N loops on its own book, reported
beside the one-loop result, which stays the gate (see chain_verdict).
With --budget (10-12 14:3x item 3), every step's intents go through the executor's per-loop write budget; a step where it
defers any (a restart, a re-set) runs on loop by loop with only what was sent applied, and the budget view shows what
rests after each loop, not the end state (see budget_loop).
"""

from __future__ import annotations

import argparse
import copy
import io
import json
import os
import re
import sqlite3
import statistics
import sys
import tempfile
import time
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

FAST = ("catcher:wall-c", "catcher:wall-r")  # the fast book's entries: cheap side, round trips (one book)

FV_HOURS = 80.0  # (fv_log's copy: the FV of every sweep on the 80 h of tape the replay copies)
COPY = [  # (table, where clause over the live DB, params builder)
    ("t_markets", "", None),
    ("kv", "", None),
    ("daily", "", None),
    ("fill_edges", "", None),
    ("lottery_fills", "", None),
    ("lot_ledger", "", None),  # post-report orders: the platform's lots over time (sigcup/ledger.py)
    ("own_fills", "WHERE ts > ?", lambda t0: (t0 - 30 * 3600,)),
    # (10-06 11:1x A19: the four big tables are read by market - their indexes lead with it; on the time alone the copy
    # scanned the whole table on the server, every stored book for a 45-minute replay)
    # (item 3: the FV at each sweep of the last 24 h; 10-06 19:3x, B: 80 h like the tape - 190's pinned fallback counts its
    # cases over 72 h (dump_pin_reach_h), each at the FV of its time, and with 30 h the replay found 1 of 1066's 6)
    ("fv_log", "WHERE market_id IN (SELECT market_id FROM t_markets) AND ts > ?", lambda t0: (t0 - FV_HOURS * 3600,)),
    # (10-03 evening item 3: 48 h of evidence; 10-05 evening B: 80 h - coverage's list reads 72 h of tape before its own time,
    # which can be up to 6 h before the replay: with 50 h rule CV's recount missed the older bursts)
    ("t_trades", "WHERE exchange_id IN (SELECT exchange_id FROM t_markets) AND ts > ?", lambda t0: (t0 - 80 * 3600,)),
    ("t_book_depth", "WHERE exchange_id IN (SELECT exchange_id FROM t_markets) AND ts > ?", lambda t0: (t0 - 15 * 60,)),
    ("t_book_depth_latest", "", None),  # (10-03 late item 1: the own-size walks value on the stored depth)
    ("t_book_top", "WHERE exchange_id IN (SELECT exchange_id FROM t_markets) AND ts > ?", lambda t0: (t0 - 8 * 3600,)),  # (10-05 item 6a: the mid catcher's 6 h median mid)
    ("t_positions", "WHERE ts > ?", lambda t0: (t0 - 15 * 60,)),
    ("t_portfolio", "WHERE ts > ?", lambda t0: (t0 - 15 * 60,)),
    ("order_snapshots", "WHERE ts > ?", lambda t0: (t0 - 15 * 60,)),
    ("intents", "WHERE ts > ?", lambda t0: (t0 - 15 * 60,)),
]


# 10-07 01:5x (B: two runs minutes apart with the same --end differed in 57 market-steps): with the window's end given,
# the copy is as of the end + 60 s where a table keeps a time - the windowed tables bounded there, fill_edges by its ts,
# lot_ledger by opened_at (a lot closed after it is open again at its first size; one partly sold after it keeps its
# size now - the ledger keeps no history), the latest stored books rebuilt from the copied ones. kv has no history and
# stays as copied
ASOF = {"fill_edges": "ts", "lot_ledger": "opened_at"}


def asof_fix(con, t_end: float) -> None:
    """after the copy, as of the window's end + 60 s: the lots closed after it open again at their first size; the
    latest stored book of each market with a copied one is the last at or before it"""
    lim = t_end + 60.0
    try:
        con.execute("UPDATE lot_ledger SET gone_at = NULL, q_now = q_first WHERE gone_at > ?", (lim,))
    except sqlite3.Error:
        pass
    try:
        con.execute("INSERT OR REPLACE INTO t_book_depth_latest(exchange_id, ts, market_id, as_of_seq, as_of_at, bids, asks, "
                    "source, changed_ts) SELECT d.exchange_id, d.ts, d.market_id, d.as_of_seq, d.as_of_at, d.bids, d.asks, "
                    "d.source, d.ts FROM t_book_depth d JOIN (SELECT exchange_id, MAX(ts) t FROM t_book_depth WHERE ts <= ? "
                    "GROUP BY exchange_id) l ON l.exchange_id = d.exchange_id AND l.t = d.ts", (lim,))
    except sqlite3.Error:
        pass


def scratch_db(live: str, t0: float, t_end: float | None = None, tape_extra: dict | None = None) -> str:
    fd, path = tempfile.mkstemp(prefix="replay_", suffix=".db", dir="/tmp" if os.path.isdir("/tmp") else None)
    os.close(fd)
    os.unlink(path)
    from sigcup.db import Store

    Store.open(path, process="replay").conn.close()  # the schema
    con = sqlite3.connect(path)
    src = sqlite3.connect(f"file:{live}?mode=ro", uri=True)
    for table, where, params in COPY:
        try:
            cols = [r[1] for r in src.execute(f"PRAGMA table_info({table})")]
        except sqlite3.Error:
            continue
        if not cols:
            continue
        ddl = src.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
        if ddl and ddl[0]:
            con.execute(ddl[0].replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))
        where_, args_ = where, (params(t0) if params else ())
        if t_end is not None and params:  # (as of the window's end: bounded there too)
            where_, args_ = where + " AND ts <= ?", tuple(args_) + (t_end + 60.0,)
        elif t_end is not None and table in ASOF:
            where_, args_ = f"WHERE {ASOF[table]} <= ?", (t_end + 60.0,)
        rows = src.execute(f"SELECT {','.join(cols)} FROM {table} {where_}", args_).fetchall()
        con.executemany(f"INSERT OR REPLACE INTO {table}({','.join(cols)}) VALUES({','.join('?' * len(cols))})", rows)
    # 10-12 210: a hold market's A54 depths read its own dumps over catcher.dump_hold_a54_days - its tape from then (one
    # market at a time, through the (exchange_id, ts) index)
    for ex_x, lo_x in (tape_extra or {}).items():
        try:
            cols = [r[1] for r in src.execute("PRAGMA table_info(t_trades)")]
            rows = src.execute(f"SELECT {','.join(cols)} FROM t_trades WHERE exchange_id=? AND ts > ? AND ts <= ?",
                               (str(ex_x), float(lo_x), (t_end if t_end is not None else 1e12) + 60.0)).fetchall()
            con.executemany(f"INSERT OR REPLACE INTO t_trades({','.join(cols)}) VALUES({','.join('?' * len(cols))})", rows)
        except sqlite3.Error:
            pass
    # the latest FV of every market from before the window too
    rows = src.execute("SELECT f.* FROM fv_log f JOIN (SELECT market_id, MAX(ts) t FROM fv_log WHERE ts <= ? "
                       "GROUP BY market_id) l ON l.market_id=f.market_id AND l.t=f.ts", (t0 - FV_HOURS * 3600,)).fetchall()
    if rows:
        n = len(rows[0])
        con.executemany(f"INSERT INTO fv_log VALUES({','.join('?' * n)})", rows)
    if t_end is not None:
        asof_fix(con, t_end)
    con.commit()
    con.close()
    src.close()
    return path


def qp_violation(ms, c, side: str, price: float, r: tuple | None, f: float, tick: float) -> str | None:
    """Overnight orders 10-03 Phase 3 (checked on its own terms, not with the engine's function): a queue-priority entry
    sits one tick better than the largest wall on its side (others' size), that wall at or better than the plain entry
    level; at least qp_min_spread to the exit and to the other side's best price; the bracket positive there."""
    if not c.queue_priority:
        return "queue priority is off"
    if r is None or len(r) < 7 or r[6] is None:
        return f"no bracket ({r})"
    o = ms.others
    bid = side == "bid"
    lv = (o.bids if bid else o.asks) if o is not None else []
    if not lv:
        return "no wall on its side"
    w = max(lv, key=lambda x: x.quantity)
    base, ex, p = (r[0], r[1], r[6]) if bid else (r[1], r[0], r[6])
    if (bid and w.price < base - 1e-9) or (not bid and w.price > base + 1e-9):
        return f"the largest wall {w.price:.3f} sits behind the plain level {base:.3f}"
    if abs(price - (round(w.price + tick, 3) if bid else round(w.price - tick, 3))) > 1e-9:
        return f"not one tick better than the largest wall ({w.quantity:,.0f} at {w.price:.3f})"
    to_exit = (ex - price) if bid else (price - ex)
    opp = o.best_ask if bid else o.best_bid
    if to_exit < c.qp_min_spread - 1e-9 or (opp is not None and ((opp - price) if bid else (price - opp)) < c.qp_min_spread - 1e-9):
        return f"under {c.qp_min_spread:.3f} of spread (exit {ex:.3f}, other side {opp})"
    if p * to_exit - (1.0 - p) * ((price - f) if bid else (f - price)) <= 0:
        return "the bracket is not positive there"
    return None


CHEAP_LOT = ("catcher:wall-c", "floor:")  # the cheap side's lots by their origin (sigcup/ledger.family: 'cheap')


def is_close(st: str | None) -> bool:
    """An order that closes stock (as A3 counts them): unwind and risk orders, the ladder's exits, the news exits, a
    runner; an order of ours without a record counts as one."""
    return st is None or st.startswith(("unwind", "risk")) or (st.startswith("touch") and not st.startswith("touch:e")) \
        or st.startswith(("news:exit", "news:fast", "bank:runner", "mid:x", "cov:x", "sl:x"))


def bank_trigger(store, u, ex: str) -> float:
    """10-05 orders item 4 (on its own terms): a position's bank-gains trigger - its open lots' triggers weighted by
    their cost: the cheap side's lots at bank_gain_cheap_pct, every other lot at bank_gain_pct."""
    g0 = u.bank_gain_pct / 100.0
    gc = u.bank_gain_cheap_pct / 100.0 if u.bank_gain_cheap_pct > 0 else g0
    cheap = other = 0.0
    for r in store.query("SELECT origin, q_now, entry FROM lot_ledger WHERE gone_at IS NULL AND exchange_id=?", (ex,)):
        cst = float(r["q_now"] or 0.0) * float(r["entry"] or 0.0)
        if u.bank_min_entry > 0 and float(r["entry"] or 0.0) < u.bank_min_entry - 1e-9:
            continue  # (10-05 item 6: a lot bought under bank_min_entry is outside the rule)
        if str(r["origin"] or "").startswith(("cov:", "sl:")):
            continue  # (10-05 item 8d: so is a coverage lot)
        if str(r["origin"] or "").startswith(CHEAP_LOT):
            cheap += cst
        else:
            other += cst
    return (cheap * gc + other * g0) / (cheap + other) if cheap + other > 1e-9 else g0


def bank_basis(store, u, ms) -> tuple[float, float]:
    """10-05 11:15 orders item 6 (on its own terms): the shares and the average cost bank gains may act on - the
    position less the open lots bought under unwind.bank_min_entry (their shares, their cost)."""
    q, cost = abs(float(ms.position or 0.0)), float(ms.avg_cost or 0.0)
    ql = cl = 0.0
    for r in store.query("SELECT q_now, entry, origin FROM lot_ledger WHERE gone_at IS NULL AND exchange_id=?",
                         (ms.exchange_id,)):
        if float(r["entry"] or 0.0) < u.bank_min_entry - 1e-9 or str(r["origin"] or "").startswith(("cov:", "sl:")):
            ql += float(r["q_now"] or 0.0)
            cl += float(r["q_now"] or 0.0) * float(r["entry"] or 0.0)
    ql = min(q, ql)
    if q - ql <= 1e-9:
        return 0.0, cost
    return q - ql, max(0.0, q * cost - min(cl, q * cost)) / (q - ql)


def lot_cost_others(store, ex: str, side: str, own: tuple, default: float | None = None) -> float | None:
    """10-05 11:15 orders items 7d / 8c (on its own terms): the average entry price of the open lots of `side` in a market
    that do not belong to the play whose origins start with `own`; `default` when the ledger has none."""
    q = cst = 0.0
    for r in store.query("SELECT origin, q_now, entry FROM lot_ledger WHERE gone_at IS NULL AND exchange_id=? AND side=?",
                         (ex, side)):
        if str(r["origin"] or "").startswith(own):
            continue
        q += float(r["q_now"] or 0.0)
        cst += float(r["q_now"] or 0.0) * float(r["entry"] or 0.0)
    return cst / q if q > 1e-9 else default


def cov_list_own(store, c, at: float, allowed: set) -> dict:
    """10-05 11:15 orders item 8a (on its own terms): coverage's list as of `at` -> {exchange: (class, the most cash printed
    inside one 5-minute interval, median)}: the tape's prints of the 72 h before it, and the median of the mid in force
    at each minute of the 6 h before it (the stored tops), 0.65+ a favourite, 0.35 or under a long shot."""
    best: dict[str, float] = {}
    line = float(c.cov_burst_cash)
    wide = float(getattr(c, "cov_list_cash_lo", 0.0) or 0.0) > 0
    if wide:  # (10-08 12:3x: A47(a)'s line - its own cash in the last N hours)
        line = float(c.cov_list_cash_lo)
        for r in store.query("SELECT exchange_id, SUM(price * size) v FROM t_trades WHERE ts > ? AND ts <= ? GROUP BY exchange_id",
                             (at - float(c.cov_list_cash_hours) * 3600.0, at)):
            best[str(r["exchange_id"])] = float(r["v"] or 0.0)
    prev, win, s, j = None, [], 0.0, 0
    for r in ([] if wide else store.query("SELECT exchange_id, ts, price, size FROM t_trades WHERE ts > ? AND ts <= ? "
                                          "ORDER BY exchange_id, ts", (at - c.cov_burst_hours * 3600.0, at))):
        ex = str(r["exchange_id"])
        if ex != prev:
            prev, win, s, j = ex, [], 0.0, 0
        ts, v = float(r["ts"]), float(r["price"] or 0.0) * float(r["size"] or 0.0)
        win.append((ts, v))
        s += v
        while win[j][0] < ts - c.cov_burst_s:
            s -= win[j][1]
            j += 1
        best[ex] = max(best.get(ex, 0.0), s)
    out: dict = {}
    t0 = at - c.mid_centre_hours * 3600.0
    for ex, mx in best.items():
        if mx < line - 1e-6 or ex not in allowed:
            continue
        first = store.query("SELECT ts, best_bid, best_ask FROM t_book_top WHERE exchange_id=? AND ts <= ? AND best_bid IS NOT "
                            "NULL AND best_ask IS NOT NULL ORDER BY ts DESC LIMIT 1", (ex, t0))
        rws = list(first) + list(store.query("SELECT ts, best_bid, best_ask FROM t_book_top WHERE exchange_id=? AND ts > ? AND "
                                             "ts <= ? ORDER BY ts", (ex, t0, at)))
        vals: list[float] = []
        cur, k, tt = None, 0, t0 + 60.0
        while tt <= at + 1e-6:
            while k < len(rws) and float(rws[k]["ts"]) <= tt:
                r_ = rws[k]
                cur = ((float(r_["best_bid"]) + float(r_["best_ask"])) / 2.0
                       if (r_["best_bid"] is not None and r_["best_ask"] is not None) else None)
                k += 1
            if cur is not None:
                vals.append(cur)
            tt += 60.0
        if len(vals) < 30:
            continue
        med = statistics.median(vals)
        cls = "fav" if med >= c.cov_fav_min - 1e-9 else "long" if med <= c.cov_long_max + 1e-9 else None
        if cls == "long" and getattr(c, "cov_fav_only", False):  # (10-08 A49: the favourite side only)
            cls = None
        if cls is not None:
            out[ex] = (cls, mx, med)
    return out


def rt5c_violation(eng, c, i, f: float, ms=None) -> str | None:
    """10-03 item 5c (on its own terms): a round-trip entry only while free cash is above rt_free_cash_pct of bankroll
    (the engine's gate this loop) and rt_min_edge_pts+ under FV (Kalshi); 10-04 phase 3: rt_mid_edge_pts in a market
    priced rt_mid_lo-rt_mid_hi that neither the cheap side nor the ladder covers."""
    if c.rt_free_cash_pct > 0 and not ((eng.__dict__.get("_cheap_cap") or {}).get("rt") or {}).get("on"):
        return f"a round-trip entry while free cash is at or under {c.rt_free_cash_pct:g}% of bankroll"
    me = c.rt_min_edge_pts
    if ms is not None and c.rt_mid_edge_pts:
        from sigcup.strategies.catcher import cheap_side
        o = ms.others
        mid = ((o.best_bid + o.best_ask) / 2.0 if (o is not None and o.best_bid is not None and o.best_ask is not None)
               else ms.fv.fv)
        if mid is not None and c.rt_mid_lo - 1e-9 <= mid <= c.rt_mid_hi + 1e-9 and cheap_side(ms, eng.cfg) is None:
            me = c.rt_mid_edge_pts
    if me and ((f - i.price) if i.side == "bid" else (i.price - f)) < me / 100.0 - 1e-9:
        return f"under {me:g} pts from FV {f:.3f}"
    return None


def ladder_violations(eng, ms, its, bankroll: float, t: float, tick: float) -> list[str]:
    """10-03 evening item 1 (checked on its own terms): the touch ladder's new orders in one market - entries only in a
    listed market, at the best price or up to touch_ladder_levels ticks behind it (one tick inside only at a spread of
    touch_inside_ticks+), never where one of ours rests, <= touch_size / touch_level_pct a level, this layer's stock + its
    entries <= touch_market_pct, none while the above-FV cap is full; exits at the best opposite price or behind it (inside
    likewise), >= their young stock's cost + one tick, all of them <= the young stock and what we hold; a far cancel only
    for a level 6+ ticks from the best price."""
    c = eng.cfg.catcher
    bad: list[str] = []
    lst = eng.touch_list(eng.__dict__.get("_rp_states") or {ms.market_id: ms}, t)
    cls = lst.get(ms.exchange_id) or eng.touch_class(ms) or (eng.__dict__.get("_touch_cls") or {}).get(ms.exchange_id)
    o = ms.others
    gone = {oid for i in its for oid in (i.cancel_order_ids or [])}
    mine = [od for od in ms.open_orders if od.open and od.yes_price is not None and od.order_id not in gone
            and ms.quote_meta.get(od.order_id) is not None and ms.quote_meta[od.order_id].strategy.startswith("touch:")]
    for i in its:
        if i.kind == "cancel" and i.strategy == "touch:cancel" and "ticks from the best price" in (i.reason or ""):
            for oid in i.cancel_order_ids or []:
                od = next((x for x in ms.open_orders if x.order_id == oid), None)
                best = None if od is None or o is None else (o.best_bid if od.is_yes_bid else o.best_ask)
                if od is None or best is None or ((best - od.yes_price) if od.is_yes_bid else (od.yes_price - best)) \
                        < c.touch_far_ticks * tick - 1e-9:
                    bad.append(f"T {ms.market_id} far cancel of a level under {c.touch_far_ticks} ticks from the best price")
    new = [i for i in its if i.kind == "quote" and i.strategy.startswith(("touch:e", "touch:x"))]
    if not new:
        return bad
    if cls is None or o is None or o.best_bid is None or o.best_ask is None:
        return bad + [f"T {ms.market_id} ladder order without a class or a two-sided book"]
    yes = cls == "bid"
    bb, ba = o.best_bid, o.best_ask
    sp = int(round((ba - bb) / tick))
    ins = sp >= c.touch_inside_ticks
    k_n = c.touch_ladder_levels
    if yes:
        e_lv = {round(bb - k * tick, 3) for k in range(k_n + 1)} | ({round(bb + tick, 3)} if ins else set())
        x_lv = {round(ba + k * tick, 3) for k in range(k_n + 1)} | ({round(ba - tick, 3)} if ins else set())
    else:
        e_lv = {round(ba + k * tick, 3) for k in range(k_n + 1)} | ({round(ba - tick, 3)} if ins else set())
        x_lv = {round(bb - k * tick, 3) for k in range(k_n + 1)} | ({round(bb + tick, 3)} if ins else set())
    cps = (lambda p: p) if yes else (lambda p: 1.0 - p)
    st = (eng.__dict__.get("_touch_stock_loop") or eng.touch_stock(t)).get((ms.exchange_id, "YES" if yes else "NO")) or {}
    cc = eng.__dict__.get("_cheap_cap") or {}
    above_stop = bool(((cc.get("split") or {}).get("above") or {}).get("stop")) or bool(cc.get("old_half_cap_stop"))
    e_side = "bid" if yes else "ask"
    ents_new = [i for i in new if i.strategy.startswith("touch:e")]
    exits_new = [i for i in new if i.strategy.startswith("touch:x")]
    rest_px = {round(od.yes_price, 3) for od in mine}
    rest_at: dict[float, float] = defaultdict(float)
    for od in mine:
        rest_at[round(od.yes_price, 3)] += od.quantity
    for i in new:
        if round(i.price, 3) in rest_px:
            # 10-05 13:30 fix (deploy 171b): an EXIT level that holds an order of ours may be topped up - with
            # touch_exit_topup on, where the young stock not offered before this loop's exits is that many shares or more
            # (and 5% of what rests on the level), and the level's orders together stay inside its size
            on_i = rest_at[round(i.price, 3)]
            young_i = min(float(st.get("young", 0.0)), max(0.0, ms.position if yes else -ms.position))
            not_off = young_i - sum(od.quantity for od in mine if od.is_yes_bid != (e_side == "bid"))
            cp_i = max(cps(i.price), 0.005)
            if not (i.strategy.startswith("touch:x") and c.touch_exit_topup > 0
                    and not_off >= max(c.touch_exit_topup, 0.05 * on_i) - 1.0
                    and on_i + i.qty <= min(c.touch_size, bankroll * c.touch_level_pct / 100.0 / cp_i) + 1.0):
                bad.append(f"T {ms.market_id} ladder {i.strategy} where one of ours rests already")
    if ents_new:
        if ms.exchange_id not in lst:
            bad.append(f"T {ms.market_id} ladder entry outside the touch list")
        if above_stop:
            bad.append(f"T {ms.market_id} ladder entry while the above-FV cap is full")
        for i in ents_new:
            cp = max(cps(i.price), 0.005)
            if i.side != e_side or round(i.price, 3) not in e_lv:
                bad.append(f"T {ms.market_id} ladder entry {i.side} {i.price:.3f} off its levels ({bb}/{ba}, {sp} ticks)")
            if i.qty > c.touch_size + 1 or i.qty * cp > bankroll * c.touch_level_pct / 100.0 + 1.0:  # (bankroll here: the caps' base)
                bad.append(f"T {ms.market_id} ladder entry {i.qty:,} over a level's size")
        held_e = sum(od.quantity * cps(od.yes_price) for od in mine if od.is_yes_bid == (e_side == "bid")
                     and ms.quote_meta[od.order_id].strategy.startswith("touch:e"))
        tot = float(st.get("young_cost" if c.touch_count_young else "cost", 0.0)) + held_e + sum(
            i.qty * cps(i.price) for i in ents_new)  # (late afternoon item 2: the ladder's count)
        if tot > min(bankroll, float(eng.__dict__.get("_kalshi_bank") or bankroll)) * c.touch_market_pct / 100.0 + 25.0:
            bad.append(f"T {ms.market_id} ladder stock + entries {tot:,.0f} over {c.touch_market_pct:g}% of bankroll")
    if exits_new:
        young, ycost = float(st.get("young", 0.0)), float(st.get("young_cost", 0.0))
        avg = ycost / young if young > 1e-9 else None
        held = max(0.0, ms.position if yes else -ms.position)
        for i in exits_new:
            if i.side == e_side or round(i.price, 3) not in x_lv:
                bad.append(f"T {ms.market_id} ladder exit {i.side} {i.price:.3f} off its levels ({bb}/{ba}, {sp} ticks)")
            if avg is None or cps(i.price) < avg + tick - 1e-9:
                bad.append(f"T {ms.market_id} ladder exit {i.price:.3f} under its cost + one tick ({avg})")
        rest_x = sum(od.quantity for od in mine if od.is_yes_bid != (e_side == "bid"))
        if rest_x + sum(i.qty for i in exits_new) > min(young, held) + 1:
            bad.append(f"T {ms.market_id} ladder exits past the young stock / what we hold ({young:,.0f} / {held:,.0f})")
    return bad


# ---------------------------------------------------------------- 10-10: chained loops (--chain), beside the gate
# The strategist's 10-09 23:3x item 2 (docs/PROPOSAL_REPLAY_PACING_10-10.md). One loop at a step can leave lines that are
# only pacing: a play cancels or trims a few orders a loop, and the next step starts from the live book again, so every
# snapshot repeats them. With --chain N, a step whose one-loop lines include one of the "must be gone" kind runs on to N
# loops in all on its own book: the loop's cancels applied, its new orders resting as placed (others' orders as at the
# step), takes not filled, the data as of the step, the clock on by --chain-loop-s a loop. A "must be gone" line is judged
# on the last loop (gone: pacing; still there: a line of the chained view); any other line a chained loop adds is a line
# of the chained view too. The engine's in-memory state and the scratch DB are put back after the chain, so the one-loop
# result - the gate, the exit code - is what it is without --chain.
MUST_GONE = (  # what a later loop must take away: our resting orders outside a list, or a resting set over its line
    re.compile(r"^CV \S+ a coverage entry outside its list"),
    re.compile(r"^CV \S+ \S+: the play's stock [\d,]+ \+ it over"),
    re.compile(r"^CV \S+ stock [\d,]+ \+ its entries [\d,]+ over"),
    # 10-11 (the strategist's 11:0x item 1): a coverage level over its level cash - the resting bids coverage's own
    # cancels (4 a loop) take away after cov_level_pct goes to 0 (206); a new entry over its line stays there and fails
    re.compile(r"^CV \S+ cov:\S+ [\d,]+ over [\d.]+% of bankroll"),
    re.compile(r"^CV2 race "),
    re.compile(r"^T (\S+ )?ladder stock \+ entries [\d,]+ over "),
    re.compile(r"^I3 cheap-side (bids resting|stock [\d,]+ \+ resting)"),
)


def must_gone(line: str) -> bool:
    return any(p.search(line) for p in MUST_GONE)


def line_key(line: str) -> str:
    """a line without its amounts: the same rule, market and order, whatever the figures (its first two words and any
    word with ':' or '@' - a tag - kept as they are)"""
    return " ".join(w if (k < 2 or ":" in w or "@" in w) else re.sub(r"\d[\d,]*(\.\d+)?", "#", w)
                    for k, w in enumerate(line.split(" ")))


def chain_moves(intents: list) -> Counter:
    """a loop's writes by play, as the executor sends them (priority > 0): the orders it cancels, the orders it places"""
    n: Counter = Counter()
    for i in intents:
        if (i.priority or 0) <= 0:
            continue
        p = (i.strategy or "?").split(":")[0]
        if i.cancel_order_ids:
            n[p + " cancels"] += len(i.cancel_order_ids)
        if i.kind == "quote" and i.price is not None and i.qty > 0:
            n[p + " new"] += 1
    return n


def chain_book(orders: list, qmeta: dict, intents: list, k: int, order_cls, meta_cls) -> tuple[list, dict]:
    """the book the next loop starts from: this loop's cancels applied and its new orders resting as placed, as the
    executor sends them (priority > 0); no fills, so takes and pairs leave nothing resting"""
    sent = [i for i in intents if (i.priority or 0) > 0]
    gone = {oid for i in sent for oid in (i.cancel_order_ids or [])}
    out = [o for o in orders if o.order_id not in gone]
    qm = {oid: m for oid, m in qmeta.items() if oid not in gone}
    for n_, i in enumerate(i for i in sent if i.kind == "quote" and i.price is not None and i.qty > 0):
        oid = f"chain{k}-{n_}"
        out.append(order_cls(oid, i.exchange_id, "yes", "buy" if i.side == "bid" else "sell", float(i.qty), float(i.price),
                             True))
        qm[oid] = meta_cls(oid, i.side, float(i.price), float(i.qty), i.fv, strategy=i.strategy)
    return out, qm


def chain_depth(depth: dict, step_orders: list, orders: list, book_cls, level_cls) -> dict:
    """the stored books as a chained loop sees them: the others' orders as at the step, plus our orders as carried"""
    out = {}
    for ex, bk in depth.items():
        oth = bk.without_own([o for o in step_orders if o.exchange_id == ex])
        lv: dict[str, dict[float, float]] = {"bid": defaultdict(float), "ask": defaultdict(float)}
        for side_, levels in (("bid", oth.bids), ("ask", oth.asks)):
            for x in levels:
                lv[side_][round(x.price, 3)] += x.quantity
        for o in orders:
            if o.open and o.exchange_id == ex and o.yes_price is not None:
                lv["bid" if o.is_yes_bid else "ask"][round(o.yes_price, 3)] += o.quantity
        out[ex] = book_cls(ex, bk.market_id, bids=[level_cls(p, q) for p, q in sorted(lv["bid"].items(), reverse=True)],
                           asks=[level_cls(p, q) for p, q in sorted(lv["ask"].items())], ts=bk.ts, source="replay")
    return out


class _ChainConn:
    """the scratch DB's connection inside a chain: as it is, but executescript runs its statements one at a time
    (sqlite3's own commits first, which would end the chain's savepoint)"""

    def __init__(self, conn):
        self.__dict__["_c"] = conn

    def __getattr__(self, name):
        return getattr(self._c, name)

    def __setattr__(self, name, value):
        setattr(self._c, name, value)

    def executescript(self, script: str):
        cur, stmt = None, ""
        for part in script.split(";"):
            stmt += part + ";"
            if sqlite3.complete_statement(stmt):
                if stmt.strip(" ;\r\n\t"):
                    cur = self._c.execute(stmt)
                stmt = ""
        return cur


def chain_save(eng, store) -> dict:
    """before a chain: the engine's in-memory state (a deep copy; the config, the store and anything that cannot be
    copied kept as they are) and the scratch DB (a savepoint, rolled back after; Store's own BEGIN/COMMIT and
    executescript's commit held off meanwhile)"""
    keep = {id(x): x for x in (eng, store, store.conn, getattr(store, "lock", None), eng.cfg, getattr(eng, "client", None),
                               getattr(eng, "executor", None), getattr(eng, "clock", None)) if x is not None}
    shallow: list[str] = []
    while True:
        try:
            state = copy.deepcopy(eng.__dict__, dict(keep))
            break
        except Exception:
            for k_, v_ in eng.__dict__.items():
                if k_ in shallow:
                    continue
                try:
                    copy.deepcopy(v_, dict(keep))
                except Exception:
                    shallow.append(k_)
                    keep[id(v_)] = v_
                    break
            else:
                raise
    conn = store.conn
    conn.execute("SAVEPOINT rc_chain")
    store.conn = _ChainConn(conn)
    store.executemany = lambda sql, rows: conn.executemany(sql, [tuple(r) for r in rows])
    return {"eng": state, "shallow": shallow, "conn": conn}


def chain_restore(eng, store, saved: dict) -> bool:
    """after a chain: the engine's state and the scratch DB as they were before it -> False where the DB's savepoint did
    not hold (something committed inside the chain: its writes stay)"""
    conn = saved["conn"]
    store.conn = conn
    store.__dict__.pop("executemany", None)
    ok = bool(conn.in_transaction)
    if ok:
        conn.execute("ROLLBACK TO rc_chain")
        conn.execute("RELEASE rc_chain")
    eng.__dict__.clear()
    eng.__dict__.update(saved["eng"])
    return ok


def chain_verdict(first: list[str], loops: list[list[str]]) -> tuple[list[str], Counter]:
    """the chained view of one step: its one-loop lines (`first`, loop 1) against each chained loop's (`loops`, loops 2..)
    -> the report's lines and their counts. A "must be gone" line of loop 1 is gone (pacing: from the loop after which no
    later loop has it) or still there on the last loop. A line a chained loop adds: any line of another kind, on the loop
    it first shows; a "must be gone" one only where it is still there on the last loop."""
    keys0 = {line_key(b) for b in first}
    lk = [{line_key(b) for b in lines} for lines in loops]
    last = lk[-1] if lk else set()
    out: list[str] = []
    n: Counter = Counter()
    for b in first:
        if not must_gone(b):
            continue
        k = line_key(b)
        if k in last:
            out.append(f"still there after {len(loops) + 1} loops: {b}")
            n["still"] += 1
        else:
            j = min(j_ for j_ in range(len(loops)) if all(k not in lk[m] for m in range(j_, len(loops))))
            out.append(f"gone on loop {j + 2} (pacing): {b}")
            n["gone"] += 1
    seen: set[str] = set()
    for j, lines in enumerate(loops):
        for b in lines:
            k = line_key(b)
            if k in keys0 or k in seen or (must_gone(b) and k not in last):
                continue
            seen.add(k)
            out.append(f"added on loop {j + 2}: {b}")
            n["added"] += 1
    return out, n


def chain_line(moves: list[Counter]) -> str:
    """the writes of a chain's loops by play, e.g. 'cov cancels 4 + 2 + 0'"""
    keys = sorted({k for m in moves for k in m})
    return "; ".join(f"{k} " + " + ".join(str(m.get(k, 0)) for m in moves) for k in keys) or "no writes"


# ---------------------------------------------------------------- 10-12 14:3x item 3: the executor's write budget (--budget)
# Live, a loop's intents go out within the executor's write budget (LiveExecutor.writes_per_loop: 18/min x 25 s x 2 = 15
# writes): a cancel is one write each (the API has no batch cancel), placements go packed in batches, takes and the
# catcher's walls first (B7: anything else waits while one of those is queued), the rest by priority; what does not fit
# is deferred to a later loop, where the engine plans again. A restart re-sets every wall in one loop, an hourly re-set
# many - 10-12 13:54:52, 210a's restart: 16 quotes and 1 cancel, three replacements deferred (954 0.020, 967 0.085 /
# 0.075). Without --budget a step's intents count as all sent. With it, each step's intents go through the executor's own
# _execute_loop - a client that only records, no rate-limit wait (the per-minute line stretches a live loop, it defers
# nothing under 120 s), no batch reconcile, an in-memory store - and a step where it defers any for the budget runs on
# (to --chain N loops, at least 2, at most 6; it ends at the first loop that defers none) with only what was sent applied;
# the budget view shows each loop's writes, what it deferred, what rests at each deferred level after each loop, and
# what no loop of the chain sent. Beside the gate: the one-loop lines stay the gate (the exit code).
BUDGET_WHY = ("write budget", "a take or a wall is queued", "cancel not done", "election-night order cap")


class BudgetClient:
    """the executor's client in the budget model: every write accepted and recorded, nothing sent anywhere"""
    allow_writes = True
    tournament_id = "replay"

    def __init__(self, states: dict):
        self.states = states
        self.cancelled: list[str] = []
        self.cancel_all_ex: list = []

    def cancel_order(self, oid):
        self.cancelled.append(str(oid))
        return {}

    def cancel_all(self, exchange_id=None, **_kw):
        self.cancel_all_ex.append(exchange_id)
        return sum(1 for ms in self.states.values() if exchange_id is None or ms.exchange_id == exchange_id
                   for o in ms.open_orders if o.open)

    def open_orders(self):
        return []

    def acquire_write(self, max_wait=None):
        return None


def budget_loop(cfg, store, states: dict, intents: list, now: float) -> dict:
    """one loop's intents through the executor's write budget -> {"sent": intent ids placed, "gone": order ids
    cancelled, "gone_ex": exchanges cancelled whole, "deferred": [(intent, why)], "held": the ones deferred for the
    budget, "writes": writes sent, "budget": the loop's budget}"""
    from sigcup.db import Store, connect
    from sigcup.executor import LiveExecutor

    mem = Store(connect(":memory:"))
    row = store.one("SELECT value FROM kv WHERE key='batch_state'")  # (the batch size as live has it: single or packed)
    if row is not None and row["value"]:
        mem.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('batch_state', ?, ?)", (row["value"], now))
    cfg2 = copy.deepcopy(cfg)
    cfg2.trading.live = True
    st2 = copy.deepcopy(states)
    cl = BudgetClient(st2)
    ex = LiveExecutor(cfg2, mem, cl, clock=lambda: now)
    sent: list = []
    n_send = [0]

    def send(items):
        n_send[0] += 1
        sent.extend(items)

    ex._send_batch = send
    ex._send_multi = send
    ex._reconcile_or_defer = lambda *a, **k: None
    budget = ex.writes_per_loop()
    its = [copy.copy(i) for i in intents]
    ex.execute(its, st2, loop_id="replay-budget")
    why = {r["intent_id"]: (json.loads(r["result"]).get("why") if r["result"] else None) or ""
           for r in mem.query("SELECT intent_id, result FROM intents WHERE status='deferred'")}
    by_id = {i.intent_id: i for i in intents}
    deferred = [(by_id[k], w) for k, w in why.items() if k in by_id]
    gone_ex = {x for x in cl.cancel_all_ex}
    gone = set(cl.cancelled) | {o.order_id for ms in states.values() if (None in gone_ex or ms.exchange_id in gone_ex)
                                for o in ms.open_orders}
    mem.conn.close()
    return {"sent": [i.intent_id for i in sent], "gone": gone, "gone_ex": gone_ex, "deferred": deferred,
            "held": [(i, w) for i, w in deferred if w.startswith(BUDGET_WHY)],
            "writes": len(cl.cancelled) + len(cl.cancel_all_ex) + n_send[0], "budget": budget}


def chain_book_budget(orders: list, qmeta: dict, intents: list, bl: dict, k: int, order_cls, meta_cls) -> tuple[list, dict]:
    """the book the next loop starts from under the budget: only what the executor sent - the orders it cancelled gone,
    its placements resting as placed (no fills: takes leave nothing resting)"""
    sent = set(bl["sent"])
    out = [o for o in orders if o.order_id not in bl["gone"]]
    qm = {oid: m for oid, m in qmeta.items() if oid not in bl["gone"]}
    for n_, i in enumerate(i for i in intents if i.intent_id in sent and i.kind == "quote" and i.price is not None
                           and i.qty > 0):
        oid = f"budget{k}-{n_}"
        out.append(order_cls(oid, i.exchange_id, "yes", "buy" if i.side == "bid" else "sell", float(i.qty), float(i.price),
                             True))
        qm[oid] = meta_cls(oid, i.side, float(i.price), float(i.qty), i.fv, strategy=i.strategy)
    return out, qm


def budget_rest(orders: list, qmeta: dict, keys: list) -> dict:
    """what rests of ours at each (exchange, strategy) key: shares and order ids"""
    out = {}
    for ex, st in keys:
        ods = [o for o in orders if o.exchange_id == ex and o.open and getattr(qmeta.get(o.order_id), "strategy", None) == st]
        out[(ex, st)] = (int(sum(float(o.quantity) for o in ods)), [o.order_id for o in ods])
    return out


def budget_keys(held: list, qmeta: dict) -> list:
    """the levels the budget view follows: each deferred quote's (exchange, strategy) and, for a deferred cancel, the
    levels its orders rest at (10-12 20:5x, 210c's cell: a cancel's own tag - hold:walls - rests nowhere, so the view
    showed 0 at every loop)"""
    keys = set()
    for i, _w in held:
        if i.kind == "cancel" and i.cancel_order_ids:
            keys |= {(i.exchange_id, str(getattr(qmeta.get(o_), "strategy", "") or i.strategy)) for o_ in i.cancel_order_ids}
        else:
            keys.add((i.exchange_id, i.strategy))
    return sorted(keys)


def budget_lines(t0: float, loops: list[dict], rests: list[dict], keys: list) -> tuple[list[str], int]:
    """the budget view of one step: each loop's writes and deferrals, what rests at each deferred level before the step
    and after each loop, and what no loop of the chain sent -> (lines, how many no loop sent)"""
    out = [f"{time.strftime('%H:%M', time.gmtime(t0 - 5 * 3600))} CT ({len(loops)} loops, {loops[0]['budget']} writes a "
           f"loop): writes " + " + ".join(str(b["writes"]) for b in loops) + "; deferred for the budget "
           + " + ".join(str(len(b["held"])) for b in loops)]
    for n_, b in enumerate(loops, 1):
        if b["held"]:
            out.append(f"    loop {n_} deferred: " + "; ".join(
                f"{i.exchange_id} {i.strategy} {i.kind}" + (f" {i.side} {int(i.qty or 0):,} @ {i.price:.3f}" if i.kind == "quote"
                                                         and i.price is not None else "")
                + (f" (replaces {', '.join(i.cancel_order_ids)})" if i.cancel_order_ids and i.kind == "quote" else "")
                + f" [{w[:40]}]" for i, w in b["held"][:12]) + (f"; +{len(b['held']) - 12} more" if len(b["held"]) > 12 else ""))
    for key in keys:
        ex, st = key
        out.append(f"    rests at {ex} {st}: " + " -> ".join(
            ("before " if n_ == 0 else f"loop {n_} ") + f"{r[key][0]:,}"
            + (f" ({', '.join(x for x in r[key][1] if not x.startswith('budget'))})"
               if any(not x.startswith('budget') for x in r[key][1]) else "") for n_, r in enumerate(rests)))
    sent_keys = {(i.exchange_id, i.strategy, None if i.price is None else round(float(i.price), 3))
                 for b in loops for i in b.get("_sent_its", [])}
    # (a cancel places nothing: it is done once every order it targets is gone in a loop of the chain - 10-12 20:5x,
    # 210c's cell, where 874's and 967's walls went at loop 2 and the view said BW)
    gone_ = {str(x) for b in loops for x in (b.get("gone") or ())}
    never = [(i, w) for i, w in loops[0]["held"]
             if (i.exchange_id, i.strategy, None if i.price is None else round(float(i.price), 3)) not in sent_keys
             and not (i.kind == "cancel" and i.cancel_order_ids and {str(x) for x in i.cancel_order_ids} <= gone_)]
    if never:
        out.append(f"    BW never sent in the chain's {len(loops)} loops (the plan's, not what rests): " + "; ".join(
            f"{i.exchange_id} {i.strategy} {i.kind}" + (f" {int(i.qty or 0):,} @ {i.price:.3f}" if i.price is not None else "")
            for i, _w in never[:12]))
    return out, len(never)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/opt/sigcup/data/sigcup.db")
    ap.add_argument("--minutes", type=float, default=60.0)
    ap.add_argument("--step", type=float, default=5.0)
    ap.add_argument("--keep", action="store_true", help="keep the scratch DB")
    ap.add_argument("--end", type=float, default=None, help="10-06 A19: the window ends at this epoch (a laptop copy of an "
                    "earlier window); default a minute ago")
    ap.add_argument("--show", action="store_true", help="print the last snapshot's takes and wall quotes")
    ap.add_argument("--dump", default=None, metavar="PATH", help="10-06 12:2x (B): every step's intents as JSON lines, "
                    "to compare two runs (tools/replay_diff.py)")
    ap.add_argument("--drop-strategy", default="", metavar="PREFIXES", help="10-06 12:2x (B, 195): resting orders whose "
                    "strategy starts with one of these (comma-separated) are left out of the snapshots - the book once they "
                    "are cancelled; 10-09 (A66): EXCHANGE/PREFIX drops them in that market only")
    ap.add_argument("--set-kv", action="append", default=[], metavar="KEY=VALUE",
                    help="override a kv row in the scratch copy (e.g. env:SIGCUP_CHEAP_CAP_PCT=30, a change to replay)")
    ap.add_argument("--hold-data", type=float, default=None, metavar="EPOCH",
                    help="10-08 (A45): every step reads the copy as of min(its time, EPOCH) - the clock runs on past the data "
                         "(a window after the copy's end: the rules' timing on the book as it stood). The plays that read the "
                         "tape or the fills by the clock see nothing new past EPOCH")
    ap.add_argument("--chain", type=int, default=0, metavar="N", help="10-10 (the strategist's 23:3x item 2): at a step whose "
                    "lines include a 'must be gone' one (an entry outside its list, a resting set over its line), run on to N "
                    "loops in all (2 or 3; at most 6) on the step's own book - each loop's cancels applied, its new orders "
                    "resting as placed, no fills, the data as of the step - and report beside the one-loop result whether the "
                    "line is gone (pacing) or still there, and any line the later loops add. The one-loop result stays the "
                    "gate (the exit code); the engine's state and the scratch DB are put back after each chain")
    ap.add_argument("--chain-loop-s", type=float, default=30.0, metavar="S",
                    help="10-10 --chain: the clock between chained loops (the engine's loop time)")
    ap.add_argument("--budget", action="store_true",
                    help="10-12 14:3x item 3: every step's intents through the executor's per-loop write budget (its own "
                         "_execute_loop: writes_per_loop, a write per cancel, packed batches, B7's takes and walls first); a "
                         "step where it defers any runs on loop by loop with only what was sent applied (to --chain N, at "
                         "least 2, at most 6; it ends at the first loop that defers none), and the budget view shows what "
                         "rests after each loop - beside the gate")
    ap.add_argument("--carry-hold", action="store_true",
                    help="10-12 20:2x item 2 (210b's churn line): the hold walls carried from step to step - each step's "
                         "hold-wall intents applied (cancels gone, quotes resting as placed, no fills) and the next step's "
                         "book holding them in place of the copy's; with --step at the loop's time (25 s: 0.4167) the hold "
                         "walls' writes a loop are counted (HOLD CHURN, beside the gate). Not with --chain or --budget")
    args = ap.parse_args()
    if args.carry_hold and (args.chain or args.budget):
        ap.error("--carry-hold runs without --chain and --budget")

    from sigcup.config import load_config
    from sigcup.db import Store
    from sigcup.engine import Engine
    from sigcup.fv import FairValue
    from sigcup.prices import TICK
    from sigcup.strategies.base import QuoteMeta
    from sigcup.tournament.models import Book, Level, Order

    cfg = load_config()
    now = time.time()
    t_end = args.end if args.end else now - 60  # (A19: --end, a window that ended earlier)
    t_start = t_end - args.minutes * 60
    hold = args.hold_data
    a54_s = float(getattr(cfg.catcher, "dump_hold_a54_days", 14.0) or 0.0) * 86400.0 + 6 * 3600.0  # (10-12 210)
    tape_x = {str(ex): (min(t_start, hold) if hold else t_start) - a54_s
              for ex in (getattr(cfg.catcher, "dump_hold_by", None) or {})}
    path = scratch_db(args.db, min(t_start, hold) if hold else t_start,  # (10-07: as of the window's end; 10-08: or the hold)
                      min(t_end, hold) if hold else t_end, tape_extra=tape_x)
    store = Store.open(path, process="replay")
    for kv in args.set_kv:
        k, _, v = kv.partition("=")
        store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES(?, ?, ?)", (k, v, time.time()))

    class _Dry:  # no executor: nothing can be sent
        pass

    t = t_start
    eng = Engine(cfg, store, client=None, executor=_Dry(), clock=lambda: t)
    eng.load_mapping()
    markets = eng.md.load_markets()
    bad: list[str] = []
    totals: Counter = Counter()
    t = t_start
    steps = 0
    a43_last = None  # (10-07 A43, rule DC9: the last step whose record held a bid cut by free cash)
    chain_n = max(0, min(6, int(args.chain or 0)))  # (10-10 --chain: the loops in all at a chained step; 0 or 1: off)
    chain_q: list = []  # (the chained loops still to run at this step: (loop number, clock))
    ch_: dict = {}  # (the chain in progress: the step's own state, kept for after it)
    ch_out: list[str] = []  # (the chained view, beside the gate)
    ch_n: Counter = Counter()
    bw_out: list[str] = []  # (10-12 14:3x item 3, --budget: the budget view, beside the gate)
    bw_n: Counter = Counter()
    carry = None  # (20:2x item 2, --carry-hold: our hold walls as the step before left them)
    churn_rows: list = []
    while t <= t_end + 1e-6 or chain_q:
        in_chain = bool(chain_q)  # (10-10 --chain: a chained loop of the step before, not a step of its own)
        if in_chain:
            k_ch, t = chain_q.pop(0)
            bad, totals = [], Counter()  # (the loop's own lines; the gate's are kept in ch_)
            sys.stdout = io.StringIO()  # (and its prints are not the gate's)
        else:
            steps += 1
        n0_ = len(bad)
        td = ch_["td"] if in_chain else (min(t, hold) if hold else t)  # (10-08 --hold-data: the data's time; the engine's clock is t)
        fvs = {}
        for m in markets:
            r = store.one("SELECT * FROM fv_log WHERE market_id=? AND ts <= ? ORDER BY ts DESC LIMIT 1", (m.market_id, td))
            if r is None or r["fv"] is None:
                fvs[m.market_id] = FairValue(m.market_id, None)
                continue
            fvs[m.market_id] = FairValue(m.market_id, float(r["fv"]), bid=r["kalshi_bid"], ask=r["kalshi_ask"],
                                         confidence=r["confidence"] or "high", stale=False,
                                         source=r["source"] or "kalshi", kalshi_ticker=r["kalshi_ticker"])
        depth = {}
        for r in store.query("SELECT d.* FROM t_book_depth d JOIN (SELECT exchange_id, MAX(ts) t FROM t_book_depth "
                             "WHERE ts <= ? AND ts > ? GROUP BY exchange_id) l ON l.exchange_id=d.exchange_id "
                             "AND l.t=d.ts", (td, td - 900)):
            bids = [Level(float(p), float(q)) for p, q in json.loads(r["bids"] or "[]")]
            asks = [Level(float(p), float(q)) for p, q in json.loads(r["asks"] or "[]")]
            depth[r["exchange_id"]] = Book(r["exchange_id"], r["market_id"], bids=bids, asks=asks, ts=t,
                                           source="replay")
        ps = store.one("SELECT MAX(ts) t FROM t_positions WHERE ts <= ?", (td,))["t"]
        positions = {r["exchange_id"]: (float(r["quantity"]), r["avg_cost"]) for r in
                     store.query("SELECT * FROM t_positions WHERE ts=?", (ps,))} if ps else {}
        cr = store.one("SELECT cash FROM t_portfolio WHERE ts <= ? ORDER BY ts DESC LIMIT 1", (td,))
        cash = float(cr["cash"]) if cr and cr["cash"] is not None else 0.0
        os_t = store.one("SELECT MAX(ts) t FROM order_snapshots WHERE ts <= ?", (td,))["t"]
        orders, qmeta = [], {}
        drop_ = tuple(x for x in (args.drop_strategy or "").split(",") if x and "/" not in x)
        drop_mk = [tuple(x.split("/", 1)) for x in (args.drop_strategy or "").split(",") if "/" in x]  # (10-09 A66)
        for r in (store.query("SELECT * FROM order_snapshots WHERE ts=?", (os_t,)) if os_t else []):
            st_ = r["strategy"] or ""
            if r["price"] is None or (drop_ and st_.startswith(drop_)) or any(
                    str(r["exchange_id"]) == e_ and st_.startswith(p_) for e_, p_ in drop_mk):
                continue
            o = Order(str(r["order_id"]), str(r["exchange_id"]), "yes", "buy" if r["side"] == "bid" else "sell",
                      float(r["qty"]), float(r["price"]), True)
            orders.append(o)
            if r["strategy"]:
                mk = next((m for m in markets if m.exchange_id == o.exchange_id), None)
                f = fvs.get(mk.market_id).fv if mk is not None else None
                qmeta[o.order_id] = QuoteMeta(o.order_id, r["side"], o.price_limit, o.quantity, f, strategy=r["strategy"])
        if in_chain:  # (10-10 --chain: our book as the chain carried it, the others' orders as at the step)
            depth = chain_depth(depth, ch_["orders0"], ch_["orders"], Book, Level)
            orders, qmeta = ch_["orders"], ch_["qmeta"]
        elif args.carry_hold and carry is not None:  # (20:2x item 2: our hold walls as the step before left them)
            keep_ = [o for o in orders if not str(getattr(qmeta.get(o.order_id), "strategy", "") or "").startswith("hold:wall")]
            qm_ = {k_: m_ for k_, m_ in qmeta.items() if not str(m_.strategy or "").startswith("hold:wall")}
            depth = chain_depth(depth, orders, keep_ + carry[0], Book, Level)
            orders, qmeta = keep_ + carry[0], {**qm_, **carry[1]}
        eng._live_positions = positions
        states = eng._states(markets, fvs, {}, depth, positions, orders, qmeta, t)
        bankroll = cash + sum((q * (fvs[m].fv or 0) if q > 0 else -q * (1 - (fvs[m].fv or 0)))
                              for m, s in states.items() for q in [s.position] if q and fvs[m].fv is not None)
        intents = eng.plan(states, bankroll, cash, t, True)
        cap_bank = float(eng.__dict__.get("_cap_bank") or bankroll)  # item 5: the position caps' base (= bankroll when off)
        intents = eng._dedupe(intents)
        intents = eng.allocate(intents, states, bankroll, cash=cash)
        intents = eng.cap_resting_sells(intents, states)
        intents = eng.no_self_cross(intents, states)
        totals["selfx_kept"] += int(eng.__dict__.get("_selfx_kept") or 0)  # (10-07 A33, risk.self_cross_keep)
        intents = eng.race_sum_guard(intents, states)
        totals.update(f"{i.strategy.split(':')[0] if not i.strategy.startswith('unwind:') else i.strategy}/{i.kind}"
                      for i in intents)
        # ---------------------------------------------------------------- the checks
        by = defaultdict(list)
        for i in intents:
            by[i.market_id].append(i)
        u, c = cfg.unwind, cfg.catcher
        eng._rp_states = states  # (the touch list over every market, for the ladder checks)
        gv = 0.0
        xc_rows: list = []  # (item 9: each 500+ position's share of exits after the loop)
        # 10-06 12:2x: the fixed exits as Engine.fixed_exits merges them - the dead-cash rule's (193) in place of any listed,
        # then the dump exits (177) and the tickets (A7) where none is
        fx_all = {str(k_): v_ for k_, v_ in (u.fixed_exits or {}).items()}
        for k_, v_ in (eng.__dict__.get("_dead_cash") or {}).items():
            fx_all[str(k_)] = v_
        for k_, v_ in (eng.__dict__.get("_dump_exit_lv") or {}).items():
            fx_all.setdefault(str(k_), v_)
        for k_, p_ in (getattr(u, "ticket_markets", None) or {}).items():
            fx_all.setdefault(str(k_), [[float(p_), 10**9]] if float(p_ or 0.0) > 0 else [])
        for mid, ms in states.items():
            f = ms.fv.fv
            its = by.get(mid, [])
            for i in its:
                if i.kind not in ("quote", "take") or i.price is None or f is None:
                    continue
                if i.strategy == "taker:flow":  # three-hour step 4
                    rr = eng.cheap_reach(ms, t)
                    ok = rr is not None and len(rr) >= 7 and rr[5] and rr[6] is not None
                    if ok:
                        pp = float(rr[6])
                        br = (pp * (rr[1] - i.price) - (1 - pp) * (i.price - f)) if i.side == "bid" else \
                            (pp * (i.price - rr[0]) - (1 - pp) * (f - i.price))
                    if not ok or br < c.flow_take_min_edge - 1e-9:
                        bad.append(f"I5 {mid} flow take {i.side} {i.price:.3f} without the {c.flow_take_min_edge:.2f} bracket")
                    cst = i.qty * (i.price if i.side == "bid" else 1 - i.price)
                    if cst > cap_bank * c.flow_take_pct / 100 + 25.0:
                        bad.append(f"I5 {mid} flow take {cst:,.0f} over {c.flow_take_pct:g}% of bankroll")
                    totals["flow_take_cash"] += int(cst)
                elif i.strategy == "taker:swept":  # item 4
                    gap = c.swept_take_pts / 100
                    ex = eng.take_exit(ms, i.side, t)
                    if ms.exchange_id not in eng.two_way_swept(t):
                        bad.append(f"I4 {mid} swept take in a market not swept both ways")
                    if (i.side == "bid" and i.price > f - gap + 1e-9) or (i.side == "ask" and i.price < f + gap - 1e-9):
                        bad.append(f"I4 {mid} swept take {i.side} {i.price:.3f} less than {c.swept_take_pts:g} pts better than FV {f:.3f}")
                    if ex is None or ((ex - i.price) if i.side == "bid" else (i.price - ex)) < c.swept_take_min_lock - 1e-9:
                        bad.append(f"I4 {mid} swept take {i.side} {i.price:.3f} without an exit {c.swept_take_min_lock:.2f} past it ({ex})")
                    totals["swept_take_cash"] += int(i.qty * (i.price if i.side == "bid" else 1 - i.price))
                    print(f"    I4 {time.strftime('%H:%M', time.gmtime(t - 5 * 3600))} ex {ms.exchange_id} {i.side} {i.qty:,} @ "
                          f"{i.price:.3f} FV {f:.3f} exit {ex} held {ms.position:,.0f} book age {t - ms.book.ts:.0f}s")
                elif i.strategy == "unwind:release":
                    bpts = (max(u.release_dead_band_pts, u.release_max_below_fv_pts)
                            if ms.exchange_id in (eng.__dict__.get("_release_dead") or set()) else u.release_max_below_fv_pts)
                    lim = f - bpts / 100 if i.side == "ask" else f + bpts / 100
                    if (i.side == "ask" and i.price < lim - 1e-9) or (i.side == "bid" and i.price > lim + 1e-9):
                        bad.append(f"A1 {mid} release {i.side} {i.price:.3f} past FV {f:.3f} - 2 pts")
                    gv += max(0.0, (f - i.price) if i.side == "ask" else (i.price - f)) * i.qty
                elif i.strategy == "unwind:buyback":  # 6c: the side we are short bought back at its FV + 0.02 or lower
                    up = u.buyback_max_pts / 100
                    if (i.side == "bid" and i.price > f + up + 1e-9) or (i.side == "ask" and i.price < f - up - 1e-9):
                        bad.append(f"6c {mid} buy-back {i.side} {i.price:.3f} beyond FV +/- {up:.2f} (FV {f:.3f})")
                elif i.strategy == "unwind:monster":  # overnight Phase 2: back at the pre-sweep mid (+/- the take), own rule
                    pass
                elif i.strategy.startswith("unwind:fixed"):  # 10-05 item 6f: a stock's exits fixed by the strategist (872)
                    fx_ = fx_all.get(ms.exchange_id)  # (10-06 12:2x: as Engine.fixed_exits merges them - dead cash first)
                    lv_ = next(((float(p_), int(n_)) for p_, n_ in (fx_ or []) if i.strategy.endswith(f"{float(p_):.3f}")), None)
                    closing_ = (i.side == "ask" and ms.position > 0) or (i.side == "bid" and ms.position < 0)
                    if lv_ is None or not closing_ or (i.kind != "quote" and not (
                            i.kind == "take" and i.strategy.startswith("unwind:fixed-take"))):  # (171a: a level the book pays)
                        bad.append(f"FX {mid} {i.strategy} {i.kind} {i.side} outside the fixed exits of its market")
                    elif (i.side == "ask" and i.price < lv_[0] - 1e-9) or (i.side == "bid" and i.price > lv_[0] + 1e-9):
                        bad.append(f"FX {mid} {i.strategy} at {i.price:.3f}, worse than its level {lv_[0]:.3f}")
                    elif i.qty > abs(ms.position) + 0.5:
                        bad.append(f"FX {mid} {i.strategy} of {i.qty:,} past the {abs(ms.position):,.0f} held")
                    totals["fixed_exits"] += 1
                elif i.strategy.startswith("touch:") and c.touch_ladder:  # 10-03 evening item 1: checked per market below
                    totals["touch/" + i.kind] += 1
                elif i.strategy.startswith("touch:") and i.kind == "quote":  # 10-03 afternoon item 1: the touch layer
                    tl = eng.touch_list(states, t)
                    cs = tl.get(ms.exchange_id)
                    o = ms.others
                    if cs is None or o is None or o.best_bid is None or o.best_ask is None:
                        bad.append(f"T {mid} touch quote outside the touch list or without a two-sided book")
                    else:
                        want = round(o.best_bid + TICK, 3) if i.side == "bid" else round(o.best_ask - TICK, 3)
                        if abs(i.price - want) > 1e-9 or not (o.best_bid < i.price < o.best_ask):
                            bad.append(f"T {mid} touch {i.side} {i.price:.3f} not one tick inside ({o.best_bid}/{o.best_ask})")
                        entry = (cs == "bid") == (i.side == "bid")
                        st = (eng.__dict__.get("_touch_stock_loop") or eng.touch_stock(t)).get(
                            (ms.exchange_id, "YES" if cs == "bid" else "NO")) or {}
                        if entry:
                            cps = i.price if i.side == "bid" else 1.0 - i.price
                            gap = round(o.best_ask - TICK, 3) - round(o.best_bid + TICK, 3)
                            if gap < c.touch_min_gap - 1e-9:
                                bad.append(f"T {mid} touch entry with the quotes {gap:.3f} apart (< {c.touch_min_gap})")
                            if i.qty > c.touch_size or i.qty * cps > cap_bank * c.touch_cash_pct / 100.0 + 1.0:
                                bad.append(f"T {mid} touch entry {i.qty:,} over its size")
                            if float(st.get("total", 0.0)) + i.qty > c.touch_market_max + 1:
                                bad.append(f"T {mid} touch stock {st.get('total', 0):,.0f} + {i.qty:,} over {c.touch_market_max:,}")
                        else:
                            held = ms.position if cs == "bid" else -ms.position
                            if i.qty > float(st.get("young", 0.0)) + 1 or i.qty > held + 1:
                                bad.append(f"T {mid} touch offer {i.qty:,} past this layer's young stock "
                                           f"({st.get('young', 0):,.0f}) or what we hold ({held:,.0f})")
                    totals["touch/quote"] += 1
                elif i.strategy == "unwind:liquidate-noexit":  # 10-03 morning item 4: only while a cheap bid is unfunded
                    ne = (eng.__dict__.get("_noexit") or {}).get(ms.exchange_id)
                    long_y = i.side == "ask"
                    d = min(u.noexit_sell_pts / 100.0, u.noexit_value_frac * (f if long_y else 1.0 - f))
                    if float(eng.__dict__.get("_cheap_short", 0.0) or 0.0) <= 1.0:
                        bad.append(f"N {mid} no-exit sale while no cheap-side bid is unfunded")
                    if ne is None or ne[0] != ("YES" if long_y else "NO") or i.qty > ne[1] + 1:
                        bad.append(f"N {mid} no-exit sale of {i.qty} {i.side} without that much stock with no exit ({ne})")
                    if (long_y and i.price < f - d - 1e-9) or (not long_y and i.price > f + d + 1e-9):
                        bad.append(f"N {mid} no-exit sale {i.side} {i.price:.3f} past FV {f:.3f} -/+ {d:.3f}")
                    # 10-05 11:15 orders item 5 (deploy 172, on its own terms): only at the position's cost or better; never
                    # the shares of lots held noexit_max_age_h hours or more
                    if u.noexit_min_cost and (ms.avg_cost is None or (i.price if long_y else 1.0 - i.price) < float(ms.avg_cost) - 1e-9):
                        bad.append(f"N {mid} no-exit sale {i.side} {i.price:.3f} under the stock's cost ({ms.avg_cost})")
                    if u.noexit_max_age_h > 0:
                        old_n = sum(float(r_["q_now"] or 0.0) for r_ in store.query(
                            "SELECT q_now FROM lot_ledger WHERE gone_at IS NULL AND exchange_id=? AND side=? AND opened_at <= ?",
                            (ms.exchange_id, "YES" if long_y else "NO", t - u.noexit_max_age_h * 3600.0)))
                        if i.qty > max(0.0, abs(float(ms.position or 0.0)) - old_n) + 1:
                            bad.append(f"N {mid} no-exit sale of {i.qty:,} reaches into the {old_n:,.0f} shares held "
                                       f"{u.noexit_max_age_h:g} h or more")
                elif i.strategy == "unwind:cheap-fast":  # 10-03 morning item 3: one tick inside the best opposite quote
                    ul = eng.under_lots(states).get((ms.exchange_id, "YES" if i.side == "ask" else "NO"))
                    o = ms.others
                    if ul is None or i.qty > ul[0] + 1:
                        bad.append(f"F {mid} fast exit of {i.qty} without that many shares bought under FV ({ul})")
                    elif o is None or o.best_bid is None or o.best_ask is None:
                        bad.append(f"F {mid} fast exit without a two-sided book")
                    else:
                        want = round(o.best_ask - TICK, 3) if i.side == "ask" else round(o.best_bid + TICK, 3)
                        lk = (i.price - ul[1]) if i.side == "ask" else (1.0 - i.price - ul[1])
                        if abs(i.price - want) > 1e-9 or not (o.best_bid + 1e-9 < i.price < o.best_ask - 1e-9):
                            bad.append(f"F {mid} fast exit {i.side} {i.price:.3f} not one tick inside the book "
                                       f"({o.best_bid}/{o.best_ask})")
                        if lk < c.fast_exit_lock - 1e-9:
                            bad.append(f"F {mid} fast exit {i.side} {i.price:.3f} locks {lk:.3f} < {c.fast_exit_lock}")
                elif i.strategy == "unwind:cheap-deep":  # overnight Phase 4: deep lots 6 h old, into the best bid >= cost + lock
                    dl = eng.deep_lots(states, t).get((ms.exchange_id, "YES" if i.side == "ask" else "NO"))
                    lk = c.deep_sell_lock
                    o = ms.others
                    top = None if o is None else (o.best_bid if i.side == "ask" else o.best_ask)
                    if dl is None or i.qty > dl[0] + 1:
                        bad.append(f"D {mid} deep sale of {i.qty} without that many deep lots 6 h old ({dl})")
                    elif (i.side == "ask" and i.price < dl[1] + lk - 1e-9) or (i.side == "bid" and i.price > 1.0 - dl[1] - lk + 1e-9):
                        bad.append(f"D {mid} deep sale {i.side} {i.price:.3f} past cost {dl[1]:.3f} + {lk:.2f}")
                    if top is None or abs(i.price - top) > 1e-9:
                        bad.append(f"D {mid} deep sale {i.side} {i.price:.3f} not at the best price on the other side ({top})")
                    if (i.side == "ask" and ms.position < i.qty - 1e-9) or (i.side == "bid" and -ms.position < i.qty - 1e-9):
                        bad.append(f"D {mid} deep sale of {i.qty} past the stock held ({ms.position:,.0f})")
                elif i.strategy == "unwind:liquidate" and ms.exchange_id in {str(x) for x in (u.exit_at_reach or [])}:
                    bad.append(f"E5 {mid} liquidation {i.kind} {i.side} {i.price:.3f} where the strategist's buy-back is the close")
                elif i.strategy == "unwind:liquidate":  # 10-03 item 1: within its band (or the RI fade's take_max)
                    spec = (u.liq_special or {}).get(ms.exchange_id) or {}
                    deep = max(u.liq_take_pts, u.liq_step_max_pts) / 100 + 1e-9
                    if i.side == "ask" and i.price < f - deep - TICK:
                        bad.append(f"L {mid} liquidation {i.kind} ask {i.price:.3f} deeper than FV {f:.3f} - {deep:.2f}")
                    elif i.side == "bid" and i.price > max(f + deep, float(spec.get("take_max") or 0.0)) + TICK:
                        bad.append(f"L {mid} liquidation {i.kind} bid {i.price:.3f} past FV {f:.3f} + {deep:.2f}")
                    if (i.side == "ask" and ms.position <= 0) or (i.side == "bid" and ms.position >= 0):
                        bad.append(f"L {mid} liquidation {i.side} without the stock it closes (held {ms.position:,.0f})")
                elif i.strategy == "news:take":  # 10-03 night item 6: 4+ pts better than Kalshi now, on the move's side
                    kn = eng.kalshi_now(ms)
                    sn = (eng.__dict__.get("_news_st") or {}).get(mid) or {}
                    e_ = c.news_edge_pts / 100.0
                    if not c.news_on or kn is None or not sn.get("active"):
                        bad.append(f"N6 {mid} news take without a move in force ({sn})")
                    elif (i.side == "bid" and (int(sn["dir"]) < 0 or i.price > kn - e_ + 1e-9)) or (
                            i.side == "ask" and (int(sn["dir"]) > 0 or i.price < kn + e_ - 1e-9)):
                        bad.append(f"N6 {mid} news take {i.side} {i.price:.3f} not {c.news_edge_pts:g}+ pts better than "
                                   f"Kalshi {kn:.3f} on the move's side")
                    print(f"    N6 {time.strftime('%H:%M', time.gmtime(t - 5 * 3600))} ex {ms.exchange_id} {i.side} {i.qty:,} @ "
                          f"{i.price:.3f} Kalshi {kn}")
                elif i.strategy == "unwind:cheap-bank" and i.kind == "take":  # 10-03 night item 8: bank gains
                    long_y = ms.position > 0
                    q_b, cost = bank_basis(store, u, ms)  # (10-05 item 6: the lots bought under 0.05 are outside the rule)
                    g_b = bank_trigger(store, u, ms.exchange_id)  # (10-05 item 4: the cheap side's lots at their own trigger)
                    line = cost * (1.0 + g_b)
                    o = ms.others
                    walk, left = 0.0, q_b
                    for x in ((o.bids if long_y else o.asks) if o is not None else []):
                        tk = min(left, x.quantity)
                        walk += tk * (x.price if long_y else 1.0 - x.price)
                        left -= tk
                        if left <= 1e-9:
                            break
                    if not u.bank_gain_pct or q_b <= 0 or walk < q_b * line - 1.0:
                        bad.append(f"B {mid} bank sale while the full size fetches {walk:,.0f} (< cost + {100 * g_b:g}%)")
                    if (long_y and (i.side != "ask" or i.price < line - 1e-9)) or (not long_y and (i.side != "bid" or i.price > 1.0 - line + 1e-9)):
                        bad.append(f"B {mid} bank sale {i.side} {i.price:.3f} past its line {line:.4f} (held {ms.position:,.0f})")
                    if i.qty > q_b + 1e-9:
                        bad.append(f"B {mid} bank sale of {i.qty:,} past the stock the rule may sell ({q_b:,.0f} of "
                                   f"{ms.position:,.0f}: the lots bought under {u.bank_min_entry:g} stay)")
                    print(f"    B {time.strftime('%H:%M', time.gmtime(t - 5 * 3600))} ex {ms.exchange_id} {i.side} {i.qty:,} @ "
                          f"{i.price:.3f} held {ms.position:,.0f} cost {cost:.4f} full walk {walk:,.0f}")
                elif i.strategy == "unwind:cheap-order":  # 10-03 evening item 6: the strategist's one-market sale
                    spec = next((s for s in (u.order_sales or []) if str(s.get("exchange")) == ms.exchange_id), None)
                    long_y = ms.position > 0
                    if spec is None or i.kind != "take":
                        bad.append(f"O {mid} order sale {i.kind} in a market without an order ({ms.exchange_id})")
                    else:
                        mp = float(spec.get("min_px") or 0.0)
                        if (long_y and (i.side != "ask" or i.price < mp - 1e-9)) or \
                                (not long_y and (i.side != "bid" or i.price > 1.0 - mp + 1e-9)):
                            bad.append(f"O {mid} order sale {i.side} {i.price:.3f} past its {mp:.3f} (held {ms.position:,.0f})")
                        if i.qty > abs(ms.position) + 1e-9:
                            bad.append(f"O {mid} order sale of {i.qty:,} past the stock held ({ms.position:,.0f})")
                    print(f"    O {time.strftime('%H:%M', time.gmtime(t - 5 * 3600))} ex {ms.exchange_id} {i.side} {i.qty:,} @ "
                          f"{i.price:.3f} held {ms.position:,.0f} cancels {len(i.cancel_order_ids or [])}")
                elif i.strategy.startswith("unwind") and ms.exchange_id in ({str(x) for x in (u.exit_at_reach or [])}
                                                                            | set(eng.__dict__.get("_at_reach") or ())):
                    # 10-03 evening item 5: this market's close rests where the opposite sweeps reach, past the FV floor
                    r = eng.cheap_reach(ms, t)
                    want = None if not r else (r[0] if i.side == "bid" else r[1])
                    if want is not None and c.fast_close_at_cost and ms.avg_cost:  # (night item 3: floored at cost)
                        from sigcup.prices import ask_price as _ap, bid_price as _bp
                        want = (min(want, _bp(round(1.0 - float(ms.avg_cost), 6))) if i.side == "bid"
                                else max(want, _ap(round(float(ms.avg_cost), 6))))
                    o = ms.others
                    if o is not None and want is not None:  # (never crossing the book: one tick off it)
                        if i.side == "bid" and o.best_ask is not None and want >= o.best_ask - 1e-9:
                            want = round(o.best_ask - TICK, 3)
                        elif i.side == "ask" and o.best_bid is not None and want <= o.best_bid + 1e-9:
                            want = round(o.best_bid + TICK, 3)
                    if i.kind == "quote" and i.strategy == "unwind:cheap" and (want is None or abs(i.price - want) > 1e-9):
                        bad.append(f"E5 {mid} close {i.side} {i.price:.3f} not where the sweeps reach ({want})")
                    print(f"    E5 {time.strftime('%H:%M', time.gmtime(t - 5 * 3600))} ex {ms.exchange_id} {i.strategy} "
                          f"{i.kind} {i.side} {i.qty:,} @ {i.price:.3f} held {ms.position:,.0f} reach {want}")
                elif i.strategy.startswith("unwind"):
                    if i.strategy == "unwind:cheap" and c.cheap_flow and ms.avg_cost and c.cheap_cost_floor \
                            and "expected recovery" not in (i.reason or ""):  # item 3: cost + 0.03 or better (not item 2)
                        lk = c.cheap_min_lock
                        if (i.side == "ask" and i.price < ms.avg_cost + lk - 1e-9) or \
                                (i.side == "bid" and i.price > 1.0 - ms.avg_cost - lk + 1e-9):
                            bad.append(f"I3 {mid} cheap-side close {i.side} {i.price:.3f} under cost {ms.avg_cost:.3f} + {lk:.2f}")
                    fl = u.global_floor_pts / 100
                    closing = (i.side == "ask" and ms.position > 0) or (i.side == "bid" and ms.position < 0)
                    if c.fast_close_at_cost and i.strategy.startswith("unwind:cheap"):
                        # 10-03 night item 3: no FV floor in the fast book; a close at a loss only by expected recovery
                        rec_rule = any(s in (i.reason or "") for s in ("expected recovery", "rested 6+ h", "no exit expected",
                                                                         "the old lots", "deep stock", "strategist's order",
                                                                         "bank gains"))
                        cst = float(ms.avg_cost or 0.0)
                        if closing and cst and not rec_rule and i.strategy in ("unwind:cheap", "unwind:cheap-fast") and (
                                (i.side == "ask" and i.price < cst - TICK / 2) or (i.side == "bid" and i.price > 1.0 - cst + TICK / 2)):
                            bad.append(f"C3 {mid} {i.strategy} {i.side} {i.price:.3f} closes at a loss (cost {cst:.4f}) "
                                       f"outside the expected-recovery rule")
                    elif closing and ((i.side == "ask" and i.price < f - fl - 1e-9) or (i.side == "bid" and i.price > f + fl + 1e-9)):
                        bad.append(f"A4 {mid} {i.strategy} {i.kind} {i.side} {i.price:.3f} past the FV -/+ 0.01 floor (FV {f:.3f})")
                elif i.strategy.startswith(("catcher:wall-cq", "catcher:wall-rq")) and i.kind == "quote":  # Phase 3
                    r = eng.cheap_reach(ms, t) if i.strategy.startswith("catcher:wall-cq") else \
                        (eng.rt_reach(ms, t) or {}).get(i.side)
                    err = qp_violation(ms, c, i.side, i.price, r, f, TICK)
                    if i.strategy.startswith("catcher:wall-rq") and not c.rt_entries:
                        err = "a round-trip entry while round-trip entries are off (evening item 2)"
                    elif i.strategy.startswith("catcher:wall-rq"):
                        err = rt5c_violation(eng, c, i, f, ms) or err
                    if err:
                        bad.append(f"Q {mid} queue-priority order {i.strategy} {i.side} {i.price:.3f}: {err}")
                    totals["qp/quote"] += 1
                elif i.strategy.startswith("catcher:wall-c") and i.kind == "quote" and c.cheap_flow and (
                        (pr_ := (eng.__dict__.get("_pin_reach_hb") or {}).get(ms.exchange_id) or {}).get("px") is not None
                        and ms.exchange_id in {str(x) for x in (getattr(c, "dump_pin_reach", None) or [])}
                        and abs(float(pr_["px"]) - i.price) < 1e-9 and (pr_.get("side") == "YES") == (i.side == "bid")):
                    # 10-06 11:1x (deploy 190): a pinned market whose formula has no bracket bids at its median dump reach
                    # over dump_pin_reach_h - no two-way reach by design; the level is the engine's own (dump_pin_reach)
                    o_ = ms.others
                    if o_ is not None and ((i.side == "bid" and o_.best_ask is not None and i.price >= o_.best_ask - 1e-9)
                                           or (i.side == "ask" and o_.best_bid is not None and i.price <= o_.best_bid + 1e-9)):
                        bad.append(f"I3P {mid} the pinned fallback {i.side} {i.price:.3f} crosses the book")
                    totals["pin_reach_quotes"] += 1
                elif i.strategy.startswith("catcher:wall-c") and i.kind == "quote" and c.cheap_flow:  # item 3
                    r = eng.cheap_reach(ms, t)
                    if r is None or r[1] - r[0] < c.cheap_min_spread - 1e-9:
                        bad.append(f"I3 {mid} cheap-side order {i.side} {i.price:.3f} without a two-way reach >= "
                                   f"{c.cheap_min_spread:.2f} ({r})")
                    elif (i.side == "bid" and i.price > r[0] + 1e-9) or (i.side == "ask" and i.price < r[1] - 1e-9):
                        bad.append(f"I3 {mid} cheap-side order {i.side} {i.price:.3f} past its reach level {r}")
                elif i.strategy.startswith("catcher:wall-c") and i.kind == "quote":  # 6b: at FV + 0.01 or lower
                    top = c.cheap_top_pts / 100
                    if (i.side == "bid" and i.price > f + top + 1e-9) or (i.side == "ask" and i.price < f - top - 1e-9):
                        bad.append(f"6b {mid} cheap-side order {i.side} {i.price:.3f} beyond FV +/- {top:.2f} (FV {f:.3f})")
                elif i.strategy.startswith("catcher:wall-r") and i.kind == "quote":  # one book 4b: the round-trip rule
                    rt = (eng.rt_reach(ms, t) or {}).get(i.side)
                    if not c.rt_entries:  # 10-03 evening item 2: round trips take no new entries
                        bad.append(f"R {mid} round-trip entry {i.side} {i.price:.3f} while round-trip entries are off")
                    elif rt5c_violation(eng, c, i, f, ms):  # 10-03 item 5c: the free-cash gate and 5 pts under FV
                        bad.append(f"R {mid} round-trip entry {i.side} {i.price:.3f}: {rt5c_violation(eng, c, i, f, ms)}")
                    elif not c.round_trip or rt is None or len(rt) < 7 or not rt[5] or rt[6] is None \
                            or rt[6] < c.rt_min_p - 1e-9 or rt[1] - rt[0] < c.cheap_min_spread - 1e-9:
                        bad.append(f"R {mid} round-trip order {i.side} {i.price:.3f} without a positive bracket and "
                                   f"p >= {c.rt_min_p:.2f} ({rt})")
                    elif (i.side == "bid" and i.price > rt[0] + 1e-9) or (i.side == "ask" and i.price < rt[1] - 1e-9):
                        bad.append(f"R {mid} round-trip order {i.side} {i.price:.3f} past its bracket level {rt[:2]}")
                elif i.strategy.startswith("catcher:wall") and i.kind == "quote" and c.slow_book_off \
                        and not i.strategy.startswith("catcher:wall-f") \
                        and not (i.strategy.startswith("catcher:wall-l") and (f <= c.fade_fv_lo + 1e-9
                                                                              or f >= c.fade_fv_hi - 1e-9)):
                    # (fades stay: the fade levels, and the always-funded ladder where it is a near-certain fade)
                    bad.append(f"R {mid} slow-book entry {i.strategy} {i.side} {i.price:.3f} with the slow book off")
                elif i.strategy.startswith("catcher:wall") and i.kind == "quote":
                    floor_w = c.fade_min_pts if i.strategy.startswith("catcher:wall-f") else c.wall_floor_pts
                    if abs(i.price - f) < floor_w / 100 - TICK / 2:
                        bad.append(f"A4 {mid} wall {i.strategy} at {i.price:.3f} inside its {floor_w:g}-pt floor (FV {f:.3f})")
                    if (i.side == "bid" and i.price > c.wall_price_max + 1e-9) or (i.side == "ask" and i.price < c.wall_price_min - 1e-9):
                        bad.append(f"6a {mid} wall {i.strategy} {i.side} {i.price:.3f} buys the expensive side past 0.90")
                if i.kind == "quote" and ms.others is not None:
                    o = ms.others
                    if (i.side == "bid" and o.best_ask is not None and i.price >= o.best_ask - 1e-9) or \
                            (i.side == "ask" and o.best_bid is not None and i.price <= o.best_bid + 1e-9):
                        bad.append(f"A4 {mid} {i.strategy} {i.side} {i.price:.3f} crosses the book")
            if c.touch_on and c.touch_ladder:  # 10-03 evening item 1: the standing ladder, per market
                bad += ladder_violations(eng, ms, its, cap_bank, t, TICK)
            # item 3: no new order meets one of our own on the other side (resting, or new in this loop)
            new = [i for i in its if i.kind in ("quote", "take", "pair") and i.price is not None]
            rb = [o.yes_price for o in ms.open_orders if o.open and o.is_yes_bid and o.yes_price is not None]
            ra = [o.yes_price for o in ms.open_orders if o.open and not o.is_yes_bid and o.yes_price is not None]
            for i in new:
                oa = ra + [x.price for x in new if x is not i and x.side == "ask"]
                ob = rb + [x.price for x in new if x is not i and x.side == "bid"]
                if (i.side == "bid" and oa and i.price >= min(oa) - 1e-9) or (i.side == "ask" and ob and i.price <= max(ob) + 1e-9):
                    bad.append(f"I3 {mid} {i.strategy} {i.kind} {i.side} {i.price:.3f} would meet our own order")
            if getattr(c, "news_takes_off", False) and not cfg.is_election_night:  # (10-06 19:5x: no news take)
                for i in its:
                    if i.strategy.startswith("news:take"):
                        bad.append(f"NT {mid} {i.strategy} {i.side} {i.qty:,} with news takes off")
            held = ms.position
            if abs(held) > 1e-9:
                side = "ask" if held > 0 else "bid"
                gone = {oid for i in its for oid in (i.cancel_order_ids or [])}
                e_cl = bool(getattr(cfg.catcher, "touch_entry_in_a3", False))  # (A25's strict form: a ladder entry closes)
                if getattr(cfg.catcher, "touch_entry_loss_guard", False):  # 10-07 A37a, rule LG
                    sd_lg = "YES" if held > 0 else "NO"
                    q_lg, oc_lg = eng.other_lots(ms.exchange_id, sd_lg, ("touch:",))
                    if q_lg >= 1.0 and oc_lg is not None:
                        for i in its:
                            if i.kind == "quote" and i.side == side and i.strategy.startswith("touch:e") and i.price is not None \
                                    and ((i.price if held > 0 else 1.0 - i.price) < oc_lg - 1e-9):
                                bad.append(f"LG {mid} ({ms.exchange_id}) {i.strategy} {i.side} {i.price:.3f} closes {sd_lg} "
                                           f"another play holds (cost {oc_lg:.4f}) at a loss")
                        totals["loss_guard_markets"] += 1
                if getattr(cfg.catcher, "touch_entry_close_only", False):
                    # 10-06 18:3x A25 on its own terms: the ladder's entries on the other side of the stock held (resting and
                    # new) never pass the shares held
                    ents_r = sum(o.quantity for o in ms.open_orders if ("bid" if o.is_yes_bid else "ask") == side
                                and o.order_id not in gone and o.order_id in ms.quote_meta
                                and ms.quote_meta[o.order_id].strategy.startswith("touch:e"))
                    ents_n = sum(i.qty for i in its if i.kind == "quote" and i.side == side and i.strategy.startswith("touch:e"))
                    # (23:4x, the full form - catcher.touch_entry_trim_resting: the resting ones too, past the shares held they
                    # go; as built only a new entry is capped by what the resting ones leave)
                    if (getattr(cfg.catcher, "touch_entry_trim_resting", False) or ents_n > 0) and ents_r + ents_n > abs(held) + 1:
                        bad.append(f"A25 {mid} ({ms.exchange_id}) the ladder's entries {ents_r + ents_n:,.0f} past the "
                                   f"{abs(held):,.0f} held on the other side")
                closes = lambda st: st is None or st.startswith(("unwind", "risk")) or (  # noqa: E731 - A3 counts closes
                    st.startswith("touch") and (e_cl or not st.startswith("touch:e"))) or st.startswith(("news:exit", "news:fast",
                                                                                               "bank:runner", "mid:x", "cov:x", "sl:x"))
                rest = sum(o.quantity for o in ms.open_orders if ("bid" if o.is_yes_bid else "ask") == side
                           and o.order_id not in gone
                           and closes(ms.quote_meta[o.order_id].strategy if o.order_id in ms.quote_meta else None))
                rest += sum(i.qty for i in its if i.kind == "quote" and i.side == side and closes(i.strategy))
                out = sum(i.qty for i in its if i.kind == "take" and i.side == side)
                # 10-05 11:15 orders item 9 (deploy 176), the hand-over on its own terms: the ladder's offers placed this
                # loop may rest beside the stock's exit for the same shares - at most the ladder's young stock that its
                # resting offers did not cover - until the stock's exit steps back the loop after
                allow_h = 0.0
                if u.exit_handover:
                    st_h = (eng.__dict__.get("_touch_stock_loop") or {}).get((ms.exchange_id, "YES" if held > 0 else "NO")) or {}
                    rest_tx = sum(o.quantity for o in ms.open_orders if ("bid" if o.is_yes_bid else "ask") == side
                                  and o.order_id in ms.quote_meta and ms.quote_meta[o.order_id].strategy.startswith("touch:x"))
                    new_tx = sum(i.qty for i in its if i.kind == "quote" and i.side == side and i.strategy.startswith("touch:x"))
                    allow_h = max(0.0, min(new_tx, min(float(st_h.get("young", 0.0)), abs(held)) - rest_tx))
                    totals["handover_shares"] += int(allow_h)
                if rest > abs(held) - out + allow_h + 0.5:
                    # (10-05 evening B: which orders make the sells - kept ones and new ones - so the cause can be read)
                    kept_a3 = [f"{ms.quote_meta[o.order_id].strategy if o.order_id in ms.quote_meta else '?'} {o.quantity:,.0f}"
                               for o in ms.open_orders if ("bid" if o.is_yes_bid else "ask") == side and o.order_id not in gone
                               and closes(ms.quote_meta[o.order_id].strategy if o.order_id in ms.quote_meta else None)]
                    new_a3 = [f"{i.strategy} {i.qty:,}" for i in its if i.kind == "quote" and i.side == side and closes(i.strategy)]
                    bad.append(f"A3 {mid} ({ms.exchange_id}) resting sells {rest:,.0f} > held {abs(held):,.0f} - takes {out:,.0f} "
                               f"at {time.strftime('%H:%M', time.gmtime(t - 5 * 3600))}: kept {kept_a3}; new {new_a3}")
                # item 9's replay line: what of each position of 500+ at cost keeps an exit after this loop
                cost_x = abs(held) * float(ms.avg_cost or 0.0)
                if cost_x >= 500.0:
                    cov_x = min(1.0, (rest + out) / abs(held))
                    xc_rows.append((cov_x, ms.exchange_id, abs(held), rest + out))
        if args.show and xc_rows:
            thin_x = sorted(x for x in xc_rows if x[0] < 0.99)
            print(f"    EXIT COVER {time.strftime('%H:%M', time.gmtime(t - 5 * 3600))}: positions of 500+ at cost {len(xc_rows)}; "
                  f"with exits for 99%+ of their shares after this loop {len(xc_rows) - len(thin_x)}; under 99%: "
                  + ("; ".join(f"{ex_} {c_ * 100:.0f}% ({r_:,.0f} of {h_:,.0f})" for c_, ex_, h_, r_ in thin_x[:12]) or "none")
                  + f"; under half: {sum(1 for x in thin_x if x[0] < 0.5)}")
            totals["exit_cover_under_half"] += sum(1 for x in thin_x if x[0] < 0.5)
        if True:
            # 10-05 orders item 5 (rule CH, on its own terms): no cheap-side bid, round trip or ladder entry is cancelled and
            # placed again in the same loop at the same price and size; no cheap-side bid or round trip is re-priced by
            # hold_ticks ticks or fewer while its size is within hold_size_pct of the new one (and not over 110% of it:
            # a trimmed size) - except under a no-exit sale's hold or where the order would close stock past FV. Each
            # order held is within the rule and still rests. With the rule off the same cases are only counted
            gone_h = {oid for i in intents for oid in (i.cancel_order_ids or [])}
            fams_h = ("catcher:wall-c", "catcher:wall-r", "touch:e")
            ht_ = c.hold_ticks or 2
            nx_h = eng.noexit_sold(t) if cfg.unwind.noexit_rebid_h > 0 else {}
            n_same = n_near = n_dump_h = 0
            dump_h = ((eng.__dict__.get("_dump_hb") or {}).get("bids") or {}) if c.dump_on else {}
            for ms in states.values():
                for i in by.get(ms.market_id, []):
                    if i.kind != "quote" or i.price is None:
                        continue
                    fam_h = next((p for p in fams_h if i.strategy.startswith(p)), None)
                    if fam_h is None:
                        continue
                    for od in ms.open_orders:
                        mq = ms.quote_meta.get(od.order_id)
                        if not od.open or od.order_id not in gone_h or mq is None or od.yes_price is None \
                                or not mq.strategy.startswith(fam_h) or od.is_yes_bid != (i.side == "bid"):
                            continue
                        d_t = abs(od.yes_price - i.price) / TICK
                        if d_t < 0.5 and abs(od.quantity - i.qty) <= 0.01 * max(i.qty, 1):
                            n_same += 1
                            if c.hold_ticks > 0:
                                bad.append(f"CH {ms.exchange_id} {i.strategy} placed again at the price and size of the order "
                                           f"cancelled this loop ({od.quantity:,.0f} @ {od.yes_price:.3f})")
                        elif fam_h != "touch:e" and d_t <= ht_ + 0.5 \
                                and abs(od.quantity - i.qty) < c.hold_size_pct / 100.0 * i.qty - 1e-9 \
                                and od.quantity <= 1.1 * i.qty + 1e-9:
                            guard_h = ms.fv.fv is not None and c.cheap_close_guard and (
                                (od.is_yes_bid and ms.position < -1e-9 and od.yes_price > ms.fv.fv + 1e-9)
                                or (not od.is_yes_bid and ms.position > 1e-9 and od.yes_price < ms.fv.fv - 1e-9))
                            if ms.exchange_id in nx_h or guard_h:
                                continue
                            if ms.exchange_id in dump_h and i.strategy.startswith("catcher:wall-c") \
                                    and od.quantity < 0.9 * i.qty - 1e-9:
                                n_dump_h += 1  # (170a: a dump-size bid rests within a tenth of its size - the order it
                                continue  # replaces was short of it: the extra was not on the book)
                            n_near += 1
                            if c.hold_ticks > 0:
                                bad.append(f"CH {ms.exchange_id} {mq.strategy} {od.quantity:,.0f} @ {od.yes_price:.3f} re-priced "
                                           f"{d_t:.0f} tick(s) to {i.price:.3f} x {i.qty:,} (inside the hold)")
            held_h = list(eng.__dict__.get("_held") or [])
            by_ex_h = {ms.exchange_id: ms for ms in states.values()}
            for ex_h, tag_h, px_h, q_h, wtag_h, wpx_h, wq_h in held_h:
                ms_h = by_ex_h.get(ex_h)
                od_h = next((od for od in (ms_h.open_orders if ms_h is not None else [])
                             if (mq := ms_h.quote_meta.get(od.order_id)) is not None and mq.strategy == tag_h), None)
                ok_h = (od_h is not None and od_h.order_id not in gone_h and tag_h[:14] == wtag_h[:14]
                        and abs(px_h - wpx_h) <= c.hold_ticks * TICK + 1e-9
                        and abs(q_h - wq_h) < c.hold_size_pct / 100.0 * wq_h)
                if not ok_h:
                    bad.append(f"CH {ex_h} held {tag_h} {q_h:,.0f} @ {px_h} for {wtag_h} {wq_h:,} @ {wpx_h} outside the rule")
            n_can = sum(len(i.cancel_order_ids or []) for i in intents)
            n_plc = sum(1 for i in intents if i.kind == "quote")
            totals["cancelled_orders"] += n_can
            totals["placements"] += n_plc
            totals["held"] += len(held_h)
            totals["repriced_inside_hold"] += n_near
            totals["replaced_same"] += n_same
            if args.show:
                print(f"    CHURN {time.strftime('%H:%M', time.gmtime(t - 5 * 3600))}: hold {c.hold_ticks} ticks / {c.hold_size_pct:g}%; "
                      f"orders cancelled {n_can}, placed {n_plc}; held {len(held_h)}"
                      + (": " + "; ".join(f"{h[0]} {h[1]} {h[3]:,.0f} for {h[5]:.3f} x {h[6]:,}" for h in held_h[:8]) if held_h else "")
                      + f"; re-priced inside the hold {n_near}, placed again at the same price and size {n_same}"
                      + (f"; re-priced for a dump-size bid short of its size {n_dump_h}" if n_dump_h else ""))
        if c.mid_on:
            # 10-05 orders item 6 (rule MC, on its own terms): the mid catcher's orders only in its markets. A centre is the
            # median of the market's mid in force each minute of the 6 h before it was computed (the stored tops). An entry:
            # one of its levels, that many points from the centre on its side (or one tick off the others' book where that
            # price would cross it), mid_min_kalshi_pts better than Kalshi's price, mid_level_pct of bankroll at most, no
            # offer where the stock's fixed exits stand in, none on the side a Kalshi move in force is against; the play's
            # stock + a side's entries within mid_market_pct a market, its stock + an entry within mid_total_pct; admitted
            # by the platform's rule as measured (free cash less our resting buy orders in that market). An exit: within
            # the play's stock on that side, at its lot's centre or better. Printed: every level as sized, the cash if all
            # filled, the admission count, the races the guard sees
            from sigcup import news as nw_m
            from sigcup.prices import ask_price as ap_m, bid_price as bp_m

            mh = eng.__dict__.get("_mid_hb") or {}
            st_m = eng.mid_state()
            cen_m = st_m.get("centres") or {}
            mk_m = [str(x) for x in (c.mid_markets or [])]
            no_off = {str(x) for x in (c.mid_no_offers or [])}
            lv_m = sorted(float(x) for x in (c.mid_levels or []))
            gone_m = {oid for i in intents for oid in (i.cancel_order_ids or [])}
            by_ex_m = {ms.exchange_id: ms for ms in states.values()}
            bk_m = eng.mid_book(states, t)
            lvl_cash = cap_bank * c.mid_level_pct / 100.0
            tot_m = sum(float(d_["cost"]) for d_ in bk_m["stock"].values())
            ser_m = eng.news_series(states, t)
            rows_m: list[str] = []
            n_adm = n_new = 0
            for ms in states.values():
                ex_m = ms.exchange_id
                its_m = by.get(ms.market_id, [])
                new_e = [i for i in its_m if i.kind == "quote" and i.strategy.startswith("mid:e") and i.price is not None]
                new_x = [i for i in its_m if i.kind == "quote" and i.strategy.startswith("mid:x") and i.price is not None]
                rest_e = [od for od in ms.open_orders if od.open and od.yes_price is not None and od.order_id not in gone_m
                          and (mq := ms.quote_meta.get(od.order_id)) is not None and mq.strategy.startswith("mid:e")]
                if ex_m not in mk_m:
                    if new_e or new_x:
                        bad.append(f"MC {ex_m} a mid catcher order outside its markets")
                    continue
                k_m = eng.kalshi_now(ms)
                ce_m = (cen_m.get(ex_m) or {}).get("c")
                if ce_m is not None:
                    at_m = float(cen_m[ex_m]["at"])
                    t0_m = at_m - c.mid_centre_hours * 3600.0
                    rws = store.query("SELECT ts, best_bid, best_ask FROM t_book_top WHERE exchange_id=? AND ts <= ? ORDER BY ts",
                                      (ex_m, at_m))
                    vals_m: list[float] = []
                    cur_m, j_m, tt = None, 0, t0_m + 60.0
                    while tt <= at_m + 1e-6:
                        while j_m < len(rws) and float(rws[j_m]["ts"]) <= tt:
                            r_ = rws[j_m]
                            cur_m = ((float(r_["best_bid"]) + float(r_["best_ask"])) / 2.0
                                     if (r_["best_bid"] is not None and r_["best_ask"] is not None) else None)
                            j_m += 1
                        if cur_m is not None:
                            vals_m.append(cur_m)
                        tt += 60.0
                    med_m = statistics.median(vals_m) if vals_m else None
                    if med_m is None or abs(med_m - float(ce_m)) > 1e-4:
                        bad.append(f"MC {ex_m} centre {ce_m} is not its median mid over {c.mid_centre_hours:g} h ({med_m})")
                ev_m = nw_m.detect(ser_m.get(ms.market_id) or [], t, move=c.news_move_pts / 100.0, hold_s=c.news_hold_s,
                                   window_s=c.news_window_s, spread_max=c.news_spread_pts / 100.0)
                d_m = int(ev_m.direction) if ev_m is not None else 0
                o_m = ms.others
                s_cost = sum(float((bk_m["stock"].get((ex_m, sd_)) or {}).get("cost", 0.0)) for sd_ in ("YES", "NO"))
                side_cash = {"bid": 0.0, "ask": 0.0}
                for od in rest_e:
                    side_cash["bid" if od.is_yes_bid else "ask"] += od.quantity * (od.yes_price if od.is_yes_bid else 1.0 - od.yes_price)
                for i in new_e:
                    n_new += 1
                    bid_i = i.side == "bid"
                    cp_i = i.price if bid_i else 1.0 - i.price
                    side_cash[i.side] += i.qty * cp_i
                    try:
                        l_i, tag_side = float(i.strategy[6:8]), i.strategy[5]
                    except ValueError:
                        l_i, tag_side = -1.0, "?"
                    if ce_m is None or k_m is None:
                        bad.append(f"MC {ex_m} {i.strategy} without a centre or a Kalshi price")
                        continue
                    want_i = bp_m(round(ce_m - l_i / 100.0, 6)) if bid_i else ap_m(round(ce_m + l_i / 100.0, 6))
                    inside_i = o_m is not None and (
                        (bid_i and o_m.best_ask is not None and want_i >= o_m.best_ask - 1e-9
                         and abs(i.price - round(o_m.best_ask - TICK, 3)) < 1e-9)
                        or (not bid_i and o_m.best_bid is not None and want_i <= o_m.best_bid + 1e-9
                            and abs(i.price - round(o_m.best_bid + TICK, 3)) < 1e-9))
                    if l_i not in lv_m or (tag_side == "b") != bid_i:
                        bad.append(f"MC {ex_m} {i.strategy} {i.side}: not one of its levels")
                    elif abs(i.price - want_i) > 1e-9 and not inside_i:
                        bad.append(f"MC {ex_m} {i.strategy} at {i.price:.3f}, not {l_i:g} pts from its centre {ce_m:.4f} ({want_i:.3f})")
                    # 10-05 11:15 orders item 7d: no entry of the play closes stock another play holds there at a loss
                    own_m = sum((1.0 if sd_ == "YES" else -1.0) * float(d_["total"]) for (e_, sd_), d_ in bk_m["stock"].items()
                                if e_ == ex_m)
                    oth_m = float(ms.position or 0.0) - own_m
                    if c.mid_close_guard and ((bid_i and oth_m < -0.5) or (not bid_i and oth_m > 0.5)):
                        oc_m = lot_cost_others(store, ex_m, "NO" if oth_m < 0 else "YES", ("mid:",),
                                               float(ms.avg_cost) if ms.avg_cost is not None else None)
                        if oc_m is None or ((1.0 - i.price) if bid_i else i.price) < oc_m - 1e-9:
                            bad.append(f"MC {ex_m} {i.strategy} at {i.price:.3f} would close {abs(oth_m):,.0f} "
                                       f"{'NO' if oth_m < 0 else 'YES'} of another play (cost {oc_m}) at a loss")
                    if (bid_i and i.price > k_m - c.mid_min_kalshi_pts / 100.0 + 1e-9) or \
                            (not bid_i and i.price < k_m + c.mid_min_kalshi_pts / 100.0 - 1e-9):
                        bad.append(f"MC {ex_m} {i.strategy} {i.price:.3f} is " + (
                            f"not {c.mid_min_kalshi_pts:g} pts better than" if c.mid_min_kalshi_pts >= 0
                            else f"more than {-c.mid_min_kalshi_pts:g} pts worse than") + f" Kalshi {k_m:.3f}")
                    if i.qty * cp_i > lvl_cash + 1.0:
                        bad.append(f"MC {ex_m} {i.strategy} {i.qty * cp_i:,.0f} over {c.mid_level_pct:g}% of bankroll")
                    if not bid_i and ex_m in no_off:
                        bad.append(f"MC {ex_m} an offer where the stock's fixed exits stand in for the play's offers")
                    if (d_m > 0 and not bid_i) or (d_m < 0 and bid_i):
                        bad.append(f"MC {ex_m} {i.strategy} on the wrong side of a Kalshi move in force")
                    if tot_m + i.qty * cp_i > cap_bank * c.mid_total_pct / 100.0 + 25.0:
                        bad.append(f"MC {ex_m} {i.strategy}: the play's stock {tot_m:,.0f} + it over {c.mid_total_pct:g}% of bankroll")
                    buys_i = sum(od.quantity * od.yes_price for od in ms.open_orders if od.open and od.yes_price is not None
                                 and od.is_yes_bid and od.order_id not in gone_m)
                    buys_i += sum(x.qty * x.price for x in its_m if x.kind == "quote" and x.side == "bid" and x is not i
                                  and x.price is not None)
                    if cash - buys_i >= i.qty * cp_i - 1.0:
                        n_adm += 1
                    else:
                        bad.append(f"MC {ex_m} {i.strategy}: the admission rule would refuse it (free cash {cash:,.0f} less "
                                   f"{buys_i:,.0f} of our resting buys there against {i.qty * cp_i:,.0f})")
                for sd_k, tot_k in side_cash.items():
                    if any(x.side == sd_k for x in new_e) and s_cost + tot_k > cap_bank * c.mid_market_pct / 100.0 + 50.0:
                        bad.append(f"MC {ex_m} stock {s_cost:,.0f} + its {sd_k} entries {tot_k:,.0f} over {c.mid_market_pct:g}% of "
                                   "bankroll")
                for i in new_x:
                    sd_x = "YES" if i.side == "ask" else "NO"
                    q_x = float((bk_m["stock"].get((ex_m, sd_x)) or {}).get("total", 0.0))
                    try:
                        p_x = float(i.strategy.split("@")[1])
                    except (IndexError, ValueError):
                        p_x = None
                    if i.qty > q_x + 0.5 or p_x is None or (i.side == "ask" and i.price < p_x - 1e-9) or \
                            (i.side == "bid" and i.price > p_x + 1e-9):
                        bad.append(f"MC {ex_m} exit {i.strategy} {i.qty:,} @ {i.price:.3f} past its stock ({q_x:,.0f}) or worse "
                                   "than its lot's centre")
                info_m = (mh.get("markets") or {}).get(ex_m) or {}
                rows_m.append(f"{ex_m} centre {ce_m} Kalshi {k_m}: " + ", ".join(
                    (f"{lab} {v[1]:,} @ {v[0]:.3f} = {v[1] * (v[0] if lab[0] == 'b' else 1.0 - v[0]):,.0f}" if isinstance(v, list)
                     else f"{lab} {v}") for lab, v in sorted((info_m.get("levels") or {}).items()))
                    + (f"; waiting for a later loop {info_m.get('waiting')}" if info_m.get("waiting") else "")
                    + (f"; side off by a Kalshi move: {info_m.get('pulled')}" if info_m.get("pulled") else "")
                    + (f"; stock {info_m.get('stock')}" if info_m.get("stock") else "")
                    + (f"; {info_m.get('off')}" if info_m.get("off") else ""))
            race_m: dict[str, list[str]] = defaultdict(list)
            for ex_m in mk_m:
                ms = by_ex_m.get(ex_m)
                if ms is not None:
                    race_m[ms.race_key or f"m:{ms.market_id}"].append(ex_m)
            sums_m = []
            for rk_m, legs_m in race_m.items():
                if len(legs_m) < 2:
                    continue
                lv_of = {e_: ((mh.get("markets") or {}).get(e_) or {}).get("levels") or {} for e_ in legs_m}
                bb_ = [max((v[0] for lab, v in lv_of[e_].items() if lab[0] == "b" and isinstance(v, list)), default=None) for e_ in legs_m]
                aa_ = [min((v[0] for lab, v in lv_of[e_].items() if lab[0] == "a" and isinstance(v, list)), default=None) for e_ in legs_m]
                sums_m.append(f"{rk_m} = {' + '.join(legs_m)}: the play's best bids " + " + ".join(str(x) for x in bb_)
                              + (f" = {sum(bb_):.3f} (the guard's line {cfg.risk.race_bid_sum_max:g})" if all(x is not None for x in bb_) else "")
                              + ", best offers " + " + ".join(str(x) for x in aa_)
                              + (f" = {sum(aa_):.3f} (the guard's line {cfg.risk.race_ask_sum_min:g})" if all(x is not None for x in aa_) else ""))
            totals["mid_new_entries"] += n_new
            if args.show:
                print(f"    MID CATCHER {time.strftime('%H:%M', time.gmtime(t - 5 * 3600))}: entries as sized {mh.get('entries')} = "
                      f"{mh.get('entries_cash')} if all filled at once; placed this loop {n_new} (the admission rule admits {n_adm} of "
                      f"them with free cash {cash:,.0f}), waiting {mh.get('waiting')}; stock at cost {mh.get('stock_cost')}, realized "
                      f"{mh.get('realized')}, at bid {mh.get('at_bid')}; levels off by the 3-pt rule {mh.get('off3')}; pulls "
                      f"{mh.get('pulls')}; stopped {mh.get('stopped')}")
                for r_ in rows_m:
                    print("      " + r_)
                print("      races the guard sees among its markets: " + ("; ".join(sums_m) or "no two of its markets share a race"))
        if c.cov_on:
            # 10-05 11:15 orders item 8 (rule CV, on its own terms): coverage. The list: every market with cov_burst_cash+
            # printed inside one 5-minute interval in the 72 h before the list's time whose median mid over the 6 h before
            # it is cov_fav_min+ (a favourite) or cov_long_max or under (a long shot), the mid catcher's, fixed-exit and
            # no-bid markets aside - recomputed here from the tape and the stored tops. An entry: only in a listed market,
            # a YES bid in a favourite and a YES offer in a long shot, one of its levels, cov_level_pct of bankroll at most;
            # a new one that many points from the centre (or one tick off the others' book where that would cross it). No
            # entry at or through an own order of the other side, none at a better price than an own exit of another
            # play on its side, none whose fill would close another play's stock at a loss; the play's stock + its entries
            # within cov_market_pct a market, its stock + an entry within cov_total_pct; a new one admitted by the
            # platform's rule as measured. An exit: within the play's stock on that side, at its lot's price or better.
            # Printed: the list, every level as sized and its cash, the cash if all filled, the levels left off and why
            from sigcup.prices import ask_price as ap_v, bid_price as bp_v

            vh = eng.__dict__.get("_cov_hb") or {}
            st_v = eng.cov_state()
            lst_v = st_v.get("list") or {}
            mk_v = lst_v.get("markets") or {}
            at_v = float(lst_v.get("at") or t)
            own_c = eng.__dict__.setdefault("_cv_own_lists", {})
            if at_v not in own_c:
                out_v = ({str(x) for x in (c.mid_markets or [])} | {str(x) for x in (c.cov_exclude or [])}
                         | {str(x) for x in (c.no_bid_markets or [])} | {str(k_) for k_ in (u.fixed_exits or {})}
                         | {str(k_) for k_ in (eng.__dict__.get("_dump_exit_lv") or {})})  # (10-08: the dump markets with exits, as the engine)
                own_c[at_v] = cov_list_own(store, c, at_v, {ms.exchange_id for ms in states.values()} - out_v)
            own_v = own_c[at_v]
            if {ex_: d_["cls"] for ex_, d_ in mk_v.items()} != {ex_: d_[0] for ex_, d_ in own_v.items()}:
                bad.append(f"CV the list differs from the tape's: the engine's {sorted(mk_v)} against {sorted(own_v)}")
            lv_v = sorted(float(x) for x in (c.cov_levels or []))
            gone_v = {oid for i in intents for oid in (i.cancel_order_ids or [])}
            bk_v = eng.cov_book(states, t)
            cen_v = st_v.get("centres") or {}
            lvl_cash_v = cap_bank * c.cov_level_pct / 100.0
            tot_v = sum(float(d_["cost"]) for d_ in bk_v["stock"].values())
            rows_v: list[str] = []
            n_new_v = n_adm_v = n_rest_v = 0
            cash_all_v = 0.0
            race_v: dict[str, float] = defaultdict(float)  # (B2: the play's stock + entries after the loop, by race)
            race_ent_v: dict[str, float] = defaultdict(float)  # (B2: its entries alone - fills may take the stock past the cap)
            race_mk_v: dict[str, list] = defaultdict(list)
            for ms in states.values():
                ex_v = ms.exchange_id
                its_v = by.get(ms.market_id, [])
                rk_v = ms.race_key or f"m:{ms.market_id}"
                sc_r = sum(float((bk_v["stock"].get((ex_v, sd_)) or {}).get("cost", 0.0)) for sd_ in ("YES", "NO"))
                if sc_r:
                    race_v[rk_v] += sc_r
                    race_mk_v[rk_v].append(ex_v)
                new_e = [i for i in its_v if i.kind == "quote" and i.strategy.startswith("cov:e") and i.price is not None]
                new_x = [i for i in its_v if i.kind == "quote" and i.strategy.startswith("cov:x") and i.price is not None]
                rest_e = [od for od in ms.open_orders if od.open and od.yes_price is not None and od.order_id not in gone_v
                          and (mq := ms.quote_meta.get(od.order_id)) is not None and mq.strategy.startswith("cov:e")]
                d_v = mk_v.get(ex_v)
                for i in new_x:
                    sd_x = "YES" if i.side == "ask" else "NO"
                    q_x = float((bk_v["stock"].get((ex_v, sd_x)) or {}).get("total", 0.0))
                    try:
                        p_x = float(i.strategy.split("@")[1])
                    except (IndexError, ValueError):
                        p_x = None
                    if i.qty > q_x + 0.5 or p_x is None or (i.side == "ask" and i.price < p_x - 1e-9) or \
                            (i.side == "bid" and i.price > p_x + 1e-9):
                        bad.append(f"CV {ex_v} exit {i.strategy} {i.qty:,} @ {i.price:.3f} past its stock ({q_x:,.0f}) or worse "
                                   "than its lot's price")
                if d_v is None:
                    if new_e or rest_e:
                        bad.append(f"CV {ex_v} a coverage entry outside its list")
                    continue
                fav_v = d_v["cls"] == "fav"
                k_v = eng.kalshi_now(ms)
                ce_v = (cen_v.get(ex_v) or {}).get("c")
                o_v = ms.others
                own_n = sum((1.0 if sd_ == "YES" else -1.0) * float(d_["total"]) for (e_, sd_), d_ in bk_v["stock"].items()
                            if e_ == ex_v)
                oth_v = float(ms.position or 0.0) - own_n
                s_cost_v = sum(float((bk_v["stock"].get((ex_v, sd_)) or {}).get("cost", 0.0)) for sd_ in ("YES", "NO"))
                # our other orders that rest after this loop: on the other side (any play), on its side (other plays)
                want_bid = fav_v
                opp_v = [float(od.yes_price) for od in ms.open_orders if od.open and od.yes_price is not None
                         and od.order_id not in gone_v and od.is_yes_bid != want_bid]
                opp_v += [float(i.price) for i in its_v if i.kind == "quote" and i.price is not None
                          and (i.side == "bid") != want_bid]
                # ("inside an own order": an own exit of another play - an order that closes stock; deep entries do not count)
                same_v = [float(od.yes_price) for od in ms.open_orders if od.open and od.yes_price is not None
                          and od.order_id not in gone_v and od.is_yes_bid == want_bid
                          and is_close(ms.quote_meta[od.order_id].strategy if od.order_id in ms.quote_meta else None)
                          and not (od.order_id in ms.quote_meta and ms.quote_meta[od.order_id].strategy.startswith("cov:"))]
                same_v += [float(i.price) for i in its_v if i.kind == "quote" and i.price is not None
                           and (i.side == "bid") == want_bid and not i.strategy.startswith("cov:") and is_close(i.strategy)]
                ents_v = [(i.strategy, i.side, float(i.price), float(i.qty), True) for i in new_e] + \
                         [(ms.quote_meta[od.order_id].strategy, "bid" if od.is_yes_bid else "ask", float(od.yes_price),
                           float(od.quantity), False) for od in rest_e]
                cash_m = 0.0
                for stg_e, side_e, px_e, q_e, is_new in ents_v:
                    bid_e = side_e == "bid"
                    cp_e = px_e if bid_e else 1.0 - px_e
                    cash_m += q_e * cp_e
                    n_new_v += is_new
                    n_rest_v += 1
                    try:
                        l_e, tag_side = float(stg_e[6:8]), stg_e[5]
                    except ValueError:
                        l_e, tag_side = -1.0, "?"
                    if bid_e != want_bid or (tag_side == "b") != bid_e:
                        bad.append(f"CV {ex_v} {stg_e} {side_e}: the wrong side for a {'favourite' if fav_v else 'long shot'}")
                    if l_e not in lv_v:
                        bad.append(f"CV {ex_v} {stg_e}: not one of its levels")
                    if ce_v is None or k_v is None:
                        bad.append(f"CV {ex_v} {stg_e} without a centre or a Kalshi price")
                        continue
                    if is_new:
                        want_e = bp_v(round(ce_v - l_e / 100.0, 6)) if bid_e else ap_v(round(ce_v + l_e / 100.0, 6))
                        inside_e = o_v is not None and (
                            (bid_e and o_v.best_ask is not None and want_e >= o_v.best_ask - 1e-9
                             and abs(px_e - round(o_v.best_ask - TICK, 3)) < 1e-9)
                            or (not bid_e and o_v.best_bid is not None and want_e <= o_v.best_bid + 1e-9
                                and abs(px_e - round(o_v.best_bid + TICK, 3)) < 1e-9))
                        if abs(px_e - want_e) > 1e-9 and not inside_e:
                            bad.append(f"CV {ex_v} {stg_e} at {px_e:.3f}, not {l_e:g} pts from its centre {ce_v:.4f} ({want_e:.3f})")
                    if q_e * cp_e > lvl_cash_v * 1.1 + 1.0:
                        bad.append(f"CV {ex_v} {stg_e} {q_e * cp_e:,.0f} over {c.cov_level_pct:g}% of bankroll")
                    if (bid_e and opp_v and px_e >= min(opp_v) - 1e-9) or (not bid_e and opp_v and px_e <= max(opp_v) + 1e-9):
                        bad.append(f"CV {ex_v} {stg_e} at {px_e:.3f} crosses an own order "
                                   f"({min(opp_v) if bid_e else max(opp_v):.3f})")
                    if (bid_e and same_v and px_e > min(same_v) + 1e-9) or (not bid_e and same_v and px_e < max(same_v) - 1e-9):
                        bad.append(f"CV {ex_v} {stg_e} at {px_e:.3f} sits inside an own exit "
                                   f"({min(same_v) if bid_e else max(same_v):.3f})")
                    if (bid_e and oth_v < -0.5) or (not bid_e and oth_v > 0.5):
                        oc_v = lot_cost_others(store, ex_v, "NO" if oth_v < 0 else "YES", ("cov:",),
                                               float(ms.avg_cost) if ms.avg_cost is not None else None)
                        if oc_v is None or ((1.0 - px_e) if bid_e else px_e) < oc_v - 1e-9:
                            bad.append(f"CV {ex_v} {stg_e} at {px_e:.3f} would close {abs(oth_v):,.0f} "
                                       f"{'NO' if oth_v < 0 else 'YES'} of another play (cost {oc_v}) at a loss")
                    if tot_v + q_e * cp_e > cap_bank * c.cov_total_pct / 100.0 + 25.0:
                        bad.append(f"CV {ex_v} {stg_e}: the play's stock {tot_v:,.0f} + it over {c.cov_total_pct:g}% of bankroll")
                    if is_new:
                        buys_e = sum(od.quantity * od.yes_price for od in ms.open_orders if od.open and od.yes_price is not None
                                     and od.is_yes_bid and od.order_id not in gone_v)
                        buys_e += sum(x.qty * x.price for x in its_v if x.kind == "quote" and x.side == "bid"
                                      and x.price is not None and not (x.strategy == stg_e and abs(x.price - px_e) < 1e-9))
                        if cash - buys_e >= q_e * cp_e - 1.0:
                            n_adm_v += 1
                        else:
                            bad.append(f"CV {ex_v} {stg_e}: the admission rule would refuse it (free cash {cash:,.0f} less "
                                       f"{buys_e:,.0f} of our resting buys there against {q_e * cp_e:,.0f})")
                if cash_m and s_cost_v + cash_m > cap_bank * c.cov_market_pct / 100.0 + 50.0:
                    bad.append(f"CV {ex_v} stock {s_cost_v:,.0f} + its entries {cash_m:,.0f} over {c.cov_market_pct:g}% of bankroll")
                if cash_m:
                    race_v[rk_v] += cash_m
                    race_ent_v[rk_v] += cash_m
                    if ex_v not in race_mk_v[rk_v]:
                        race_mk_v[rk_v].append(ex_v)
                cash_all_v += cash_m
                info_v = (vh.get("markets") or {}).get(ex_v) or {}
                rows_v.append(f"{ex_v} {'F' if fav_v else 'L'} burst {d_v.get('burst', 0):,} "
                              f"{time.strftime('%m-%d %H:%M', time.gmtime(float(d_v.get('burst_at') or 0) - 5 * 3600))} median "
                              f"{d_v.get('median')}, centre {ce_v} Kalshi {k_v}: " + ", ".join(
                    (f"{lab} {v[1]:,} @ {v[0]:.3f} = {v[1] * (v[0] if lab[0] == 'b' else 1.0 - v[0]):,.0f}" if isinstance(v, list)
                     else f"{lab} {v}") for lab, v in sorted((info_v.get("levels") or {}).items()))
                    + (f"; waiting for a later loop {info_v.get('waiting')}" if info_v.get("waiting") else "")
                    + (f"; stock {info_v.get('stock')}" if info_v.get("stock") else "")
                    + (f"; exits {info_v.get('exits')}" if info_v.get("exits") else "")
                    + (f"; {info_v.get('off')}" if info_v.get("off") else ""))
            totals["cov_new_entries"] += n_new_v
            if c.cov_race_shared:  # 10-05 evening B2 (rule CV2): a race's markets share cov_market_pct (stock + entries)
                for rk_v, v_ in race_v.items():
                    if len(race_mk_v[rk_v]) > 1 and args.show:
                        print(f"    CV2 race {rk_v}: {race_mk_v[rk_v]} stock + entries {v_:,.0f} of "
                              f"{cap_bank * c.cov_market_pct / 100.0:,.0f}")
                    cap_r = cap_bank * c.cov_market_pct / 100.0
                    if race_ent_v[rk_v] > 0 and v_ > cap_r + 50.0 and race_ent_v[rk_v] > max(0.0, cap_r - (v_ - race_ent_v[rk_v])) + 50.0:
                        bad.append(f"CV2 race {rk_v} ({race_mk_v[rk_v]}): coverage's stock {v_ - race_ent_v[rk_v]:,.0f} + entries "
                                   f"{race_ent_v[rk_v]:,.0f} over {c.cov_market_pct:g}% of bankroll together")
            # 10-05 evening B3 (rule CV3): a room cancel takes only monster / floor YES bids in a listed market; no new such
            # bid where coverage took the room
            room_v = eng.cov_room_markets()
            for i in intents:
                if i.strategy == "cov:room":
                    ms_r = states.get(i.market_id)
                    ok_r = {od.order_id for od in (ms_r.open_orders if ms_r is not None else []) if od.is_yes_bid
                            and od.order_id in ms_r.quote_meta
                            and ms_r.quote_meta[od.order_id].strategy.startswith(("monster:", "floor:"))}
                    if not c.cov_clear_room or not set(i.cancel_order_ids or []) <= ok_r:
                        bad.append(f"CV3 {i.exchange_id} cov:room cancels an order that is not a monster / floor YES bid")
                    if i.exchange_id not in mk_v:
                        bad.append(f"CV3 {i.exchange_id} cov:room in a market not on coverage's list")
                    totals["cov_room_cancels"] += len(i.cancel_order_ids or [])
                    print(f"    CV3 {time.strftime('%H:%M', time.gmtime(t - 5 * 3600))} {i.exchange_id}: {i.reason}")
                elif i.kind == "quote" and i.side == "bid" and i.strategy.startswith(("monster:", "floor:")) \
                        and i.exchange_id in room_v:
                    bad.append(f"CV3 {i.exchange_id} {i.strategy}: a new YES bid where coverage took the admission room")
            if args.show:
                print(f"    COVERAGE {time.strftime('%H:%M', time.gmtime(t - 5 * 3600))}: the list of "
                      f"{time.strftime('%H:%M', time.gmtime(at_v - 5 * 3600))} = {vh.get('n_markets')} (favourites, long shots), "
                      f"the tape's own count {len(own_v)}; entries as sized {vh.get('entries')} = {vh.get('entries_cash')} if "
                      f"all filled at once; resting or placed after this loop {n_rest_v} = {cash_all_v:,.0f}; placed this loop "
                      f"{n_new_v} (the admission rule admits {n_adm_v} of them with free cash {cash:,.0f}), waiting "
                      f"{vh.get('waiting')}; stock at cost {vh.get('stock_cost')}, realized {vh.get('realized')}, at bid "
                      f"{vh.get('at_bid')}; levels left off under 8c or the race guard {vh.get('off')}; stopped {vh.get('stopped')}")
                for r_ in rows_v:
                    print("      " + r_)
        # 10-05 11:1x orders item 2 (rule NB): no order that buys YES in a no-bid market
        for i in intents:
            if i.exchange_id in {str(x) for x in (c.no_bid_markets or [])} and i.kind in ("quote", "take") and i.side == "bid":
                bad.append(f"NB {i.exchange_id} {i.strategy}: a bid in a no-bid market")
        if args.show:
            # 10-05 11:1x orders item 1a: each line that is a percentage of bankroll, at Kalshi's prices and at bid for our size
            sh_ = eng.__dict__.get("_safety_hb") or {}
            kb_, bb_ = float(sh_.get("kalshi") or 0.0), float(eng.__dict__.get("_cap_bank") or 0.0)
            tk_ = eng._touch_kv() if hasattr(eng, "_touch_kv") else {}
            rows_s = [("cash floor", cfg.unwind.cash_floor_pct), ("sniper-exit cash line", cfg.unwind.sniper_exit_free_cash_pct),
                      ("release cash line", cfg.unwind.release_free_cash_pct), ("brake", -c.fast_brake_loss_pct),
                      ("flow tripwire (hourly limit + pts)", (c.flow_take_hour_pct_proven or c.flow_take_hour_pct) + cfg.risk.flow_tripwire_pts),
                      ("ladder backstop", -c.touch_score_floor_pct), ("ladder tripwire a market", c.touch_trip_market_pct),
                      ("ladder tripwire in all", c.touch_trip_total_pct), ("mid catcher realized", -c.mid_trip_pct),
                      ("mid catcher at bid", -c.mid_trip_bid_pct)]
            print(f"    SAFETY LINES {time.strftime('%H:%M', time.gmtime(t - 5 * 3600))}: the base in force {sh_.get('base')} "
                  f"({'at bid for our size' if sh_.get('bid') else 'at Kalshi'}); at Kalshi {kb_:,.0f}, at bid (smoothed) {bb_:,.0f}; free cash {cash:,.0f} | "
                  + "; ".join(f"{n_} {p_:g}%: {kb_ * p_ / 100.0:,.0f} -> {bb_ * p_ / 100.0:,.0f}" for n_, p_ in rows_s if p_)
                  + f" | ladder switch: bids_off {tk_.get('bids_off')}, score {tk_.get('score')}; brake {json.dumps(eng.__dict__.get('_fast_brake'), default=str)[:120]}"
                  + f" | no-bid {json.dumps(eng.__dict__.get('_no_bid_hb'))}")
        if c.dump_on:
            # 10-05 orders item 7 (rule DS, on its own terms): a dump-size bid only in a market on the list (kv 'dump_markets')
            # whose entry formula has dump_min_cases+ independent cases. Its extra (the size above its ranked size): at most
            # (dump_mult - 1) x the ranked size and the measured extra at its price; the extras in one race within
            # dump_race_pct of bankroll and all of them, with the dump markets' stock past their bid size, within
            # dump_total_pct. The whole bid: fundable alone; with it filled, free cash above the reserve still covers most
            # of the largest bid of any other market (the engine sizes on wanted sizes: 15% of tolerance for kept orders);
            # under the order cap; the order placed or resting for it no more than 10% over it; alone with the stock under
            # the total cap and the band's total. The race cap (RC) is checked as before
            dh = eng.__dict__.get("_dump_hb") or {}
            try:
                kv_d = (json.loads(store.one("SELECT value FROM kv WHERE key='dump_markets'")["value"]) or {}).get("markets") or {}
            except Exception:  # noqa: BLE001
                kv_d = {}
            by_ex_d = {ms.exchange_id: ms for ms in states.values()}
            gone_d = {oid for i in intents for oid in (i.cancel_order_ids or [])}
            res_d = cap_bank * eng.tuned(t, "reserve_pct", c.reserve_pct) / 100.0
            top_d: dict[str, float] = defaultdict(float)  # per market: its largest catcher bid after this loop (new, else kept)
            for ms in states.values():
                new_c = [i.qty * (i.price if i.side == "bid" else 1.0 - i.price) for i in by.get(ms.market_id, [])
                         if i.kind == "quote" and i.price is not None and i.strategy.startswith("catcher:")]
                kept_c = [od.quantity * (od.yes_price if od.is_yes_bid else 1.0 - od.yes_price) for od in ms.open_orders
                          if od.open and od.yes_price is not None and od.order_id not in gone_d
                          and (mq := ms.quote_meta.get(od.order_id)) is not None and mq.strategy.startswith("catcher:")]
                if new_c or kept_c:
                    top_d[ms.exchange_id] = max(new_c + kept_c) - float(((dh.get("bids") or {}).get(ms.exchange_id) or {}).get(
                        "past_ranked") or 0.0)
            rows_d = []
            sum_d: dict[str, float] = defaultdict(float)
            x_race: dict[str, float] = defaultdict(float)
            for ex_d, b_d in sorted((dh.get("bids") or {}).items(), key=lambda kv: -kv[1]["cash"]):
                ms_d = by_ex_d.get(ex_d)
                yes_d = b_d["side"] == "YES"
                rr_d = eng.cheap_reach(ms_d, t) if ms_d is not None else None
                n_cd = None if not rr_d else int(rr_d[2] if yes_d else rr_d[3])
                # (190 on its own terms: a market pinned to the list and to dump_pin_reach counts its cases over
                # dump_pin_reach_h too - its dumps for a YES bid, its buy sweeps for a NO bid - the larger count holds)
                pinr_d = ({str(x) for x in (getattr(c, "dump_pin_reach", None) or [])}
                          & {str(x) for x in (getattr(c, "dump_pin", None) or [])}) if c.dump_on else set()
                if ms_d is not None and str(ex_d) in pinr_d:
                    rh_d = eng.dump_reach_h(ms_d, t, c.dump_pin_reach_h) or {}
                    n_h = int(rh_d.get("n_dump" if yes_d else "n_buy") or 0)
                    n_cd = n_h if n_cd is None else max(n_cd, n_h)
                cp_d = b_d["px"] if yes_d else 1.0 - b_d["px"]
                ex_kv = float((kv_d.get(ex_d) or {}).get("extra") or 0.0)
                pin_d = str(ex_d) in {str(x) for x in (getattr(c, "dump_pin", None) or [])}
                if pin_d:  # (177: a market pinned to the list by order - its extra is bounded by dump_mult and the caps alone)
                    ex_kv = float("inf")
                rk_d, xc_d = float(b_d["ranked"]), float(b_d["past_ranked"])
                x_race[(ms_d.race_key if ms_d is not None else None) or f"m:{ex_d}"] += xc_d
                if (ex_d not in kv_d and not pin_d) or n_cd is None or n_cd < c.dump_min_cases:
                    bad.append(f"DS {ex_d} a dump-size bid outside the list or with {n_cd} cases (< {c.dump_min_cases})")
                if xc_d > (c.dump_mult - 1.0) * rk_d + 25.0 or xc_d > ex_kv * cp_d + 25.0:
                    bad.append(f"DS {ex_d} extra {xc_d:,.0f} over {c.dump_mult - 1:g}x its ranked size {rk_d:,.0f} or the measured "
                               f"extra {ex_kv:,.0f} x {cp_d:.3f}")
                if b_d["cash"] > cash - res_d + 25.0:
                    bad.append(f"DS {ex_d} dump-size bid {b_d['cash']:,.0f} not fundable alone (free cash {cash:,.0f}, the "
                               f"reserve {res_d:,.0f})")
                oth_d = max((v for k_, v in top_d.items() if k_ != ex_d), default=0.0)
                oth_d = min(oth_d, max(0.0, cash - res_d))
                if not c.dump_cash_total and cash - res_d - b_d["cash"] < 0.85 * oth_d - 100.0:
                    bad.append(f"DS {ex_d} dump-size bid {b_d['cash']:,.0f}: filled, free cash {cash:,.0f} less the reserve "
                               f"{res_d:,.0f} would not cover the largest other bid {oth_d:,.0f}")
                mlq_d = int((getattr(c, "max_level_qty_by", None) or {}).get(ex_d, c.max_level_qty))  # (10-10: A70x, its own)
                if b_d["qty"] > mlq_d:
                    bad.append(f"DS {ex_d} dump-size bid {b_d['qty']:,} shares over the order cap {mlq_d:,}")
                f_d = ms_d.fv.fv if ms_d is not None else None
                under_d = f_d is not None and ((yes_d and b_d["px"] < f_d - 1e-9) or (not yes_d and b_d["px"] > f_d + 1e-9))
                k_b = "under" if under_d else "above"
                sum_d[k_b] = max(sum_d[k_b], b_d["cash"])  # (the largest one: each alone must fit with the stock)
                # (A24 on its own terms: with cheap_band_pin_outside a pinned dump market is outside the band's total)
                if ms_d is not None and eng.in_band(ms_d) and not (pin_d and c.dump_on
                                                                  and getattr(c, "cheap_band_pin_outside", False)):
                    sum_d["band"] = max(sum_d["band"], b_d["cash"])
                side_d = "bid" if yes_d else "ask"
                new_d = [i for i in by.get(ms_d.market_id, []) if i.kind == "quote" and i.side == side_d
                         and i.strategy.startswith("catcher:wall-c")] if ms_d is not None else []
                rest_d = [od for od in (ms_d.open_orders if ms_d is not None else []) if od.open and od.order_id not in gone_d
                          and od.yes_price is not None and od.is_yes_bid == yes_d
                          and (mq := ms_d.quote_meta.get(od.order_id)) is not None and mq.strategy.startswith("catcher:wall-c")]
                on_d = sum(i.qty * cp_d for i in new_d) + sum(od.quantity * (od.yes_price if yes_d else 1.0 - od.yes_price)
                                                              for od in rest_d)
                if on_d > 1.1 * b_d["cash"] + 25.0:
                    bad.append(f"DS {ex_d} cheap-side bids placed and resting {on_d:,.0f} over its dump size {b_d['cash']:,.0f}")
                wait_d = on_d < 0.9 * b_d["cash"] - 25.0 and not new_d and eng.__dict__.get("_catcher_budget_left") == 0
                # (177: the race guard - risk.race_bid_sum_max - holds a leg's YES bid back while another leg of the race
                # keeps a YES bid that leaves no room at its price; the dump-size bid then waits, as the guard orders)
                rkey_d = ms_d.race_key if ms_d is not None else None
                oth_bid = 0.0
                if yes_d and rkey_d and eng.cfg.risk.race_bid_sum_max:
                    for m2 in states.values():
                        if m2.race_key != rkey_d or m2.exchange_id == ex_d:
                            continue
                        for i2 in by.get(m2.market_id, []):
                            if i2.kind == "quote" and i2.side == "bid" and i2.price is not None:
                                oth_bid = max(oth_bid, float(i2.price))
                        for od2 in m2.open_orders:
                            if od2.open and od2.is_yes_bid and od2.yes_price is not None and od2.order_id not in gone_d:
                                oth_bid = max(oth_bid, float(od2.yes_price))
                guard_d = yes_d and oth_bid + float(b_d["px"]) > float(eng.cfg.risk.race_bid_sum_max or 9.0) + 1e-9
                if on_d < 0.9 * b_d["cash"] - 25.0 and not wait_d and guard_d:
                    print(f"    DUMP SIZE {ex_d}: the bid waits - the race guard keeps {rkey_d}'s YES bids at "
                          f"{eng.cfg.risk.race_bid_sum_max:.2f} or under (another leg bids {oth_bid:.3f}, this one {b_d['px']:.3f})")
                elif on_d < 0.9 * b_d["cash"] - 25.0 and not wait_d:  # (170a: the keep rule left a smaller order in its place)
                    bad.append(f"DS {ex_d} cheap-side bids placed and resting {on_d:,.0f} short of its dump size "
                               f"{b_d['cash']:,.0f} (the extra is not on the book)")
                if wait_d:
                    totals["dump_waiting_throttle"] += 1
                    if not rest_d:  # (the throttle may keep the new order a loop: the old one has to stay meanwhile)
                        bad.append(f"DS {ex_d} no cheap-side bid on the book while its dump-size bid waits for the "
                                   f"placement throttle")
                rows_d.append(f"{ex_d} {b_d['side']} {b_d['qty']:,} @ {b_d['px']:.3f} = {b_d['cash']:,.0f} (its ranked size {rk_d:,.0f} + "
                              f"the extra {xc_d:,.0f}; measured extra {ex_kv:,.0f} sh, {n_cd} cases, bound by {b_d['bound']}; "
                              f"{'placed now' if new_d else 'resting' if rest_d else 'not on the book'} {on_d:,.0f}"
                              f"{' (the new order waits for the placement throttle)' if wait_d else ''}; filled, free "
                              f"cash less the reserve leaves {cash - res_d - b_d['cash']:,.0f} against the largest other bid "
                              f"{oth_d:,.0f})")
                for i in (by.get(ms_d.market_id, []) if ms_d is not None else []):  # (what the loop does to its orders)
                    if i.strategy.startswith("catcher:"):
                        rows_d.append(f"  {i.kind} {i.strategy} {i.side or ''} {i.qty or 0:,} @ {i.price if i.price is not None else '-'}"
                                      f" cancels {len(i.cancel_order_ids or [])}: {(i.reason or '')[:110]}")
                for od in (ms_d.open_orders if ms_d is not None else []):
                    mq = ms_d.quote_meta.get(od.order_id)
                    if od.open and mq is not None and mq.strategy.startswith("catcher:"):
                        rows_d.append(f"  resting {mq.strategy} {od.quantity:,.0f} @ {od.yes_price}"
                                      f"{' (cancelled this loop)' if od.order_id in gone_d else ''}")
            for rk_x, v_x in x_race.items():
                if v_x > cap_bank * c.dump_race_pct / 100.0 + 50.0:
                    bad.append(f"DS {rk_x} the extras {v_x:,.0f} over {c.dump_race_pct:g}% of bankroll in one race")
            x_line = cap_bank * c.dump_cash_reserve_pct / 100.0  # 10-05 evening B6 (rule DS6): within free cash above the line
            if c.dump_cash_total and sum(x_race.values()) > max(0.0, cash - x_line) + 25.0:
                bad.append(f"DS6 the extras across all dump markets {sum(x_race.values()):,.0f} over free cash {cash:,.0f} above "
                           f"the {c.dump_cash_reserve_pct:g}% line ({x_line:,.0f})")
            x_all = sum(x_race.values()) + float(dh.get("extra_stock") or 0.0)
            if sum(x_race.values()) > 25.0 and x_all > cap_bank * c.dump_total_pct / 100.0 + 50.0:
                bad.append(f"DS the extras {sum(x_race.values()):,.0f} + the dump markets' stock past their bid size "
                           f"{float(dh.get('extra_stock') or 0.0):,.0f} over {c.dump_total_pct:g}% of bankroll")
            sp_d = (eng.__dict__.get("_cheap_cap") or {}).get("split") or {}
            cc_d = eng.__dict__.get("_cheap_cap") or {}
            for k_d in ("above", "under"):  # (each dump-size bid alone fits under the total cap with the stock)
                if sum_d[k_d] > 25.0:
                    room_k = (float(sp_d[k_d]["cap"]) - float(sp_d[k_d]["used"]) if k_d in sp_d
                              else float(cc_d.get("cap_total") or 0.0) - float(cc_d.get("inventory_cost") or 0.0))
                    if sum_d[k_d] > room_k + 50.0:
                        bad.append(f"DS a dump-size bid of {sum_d[k_d]:,.0f} ({k_d} FV) over the total cap's room {room_k:,.0f}")
            bd_d = eng.__dict__.get("_band") or {}
            if sum_d["band"] > 25.0 and c.cheap_band_total_pct > 0 \
                    and sum_d["band"] > float(bd_d.get("cap_t") or 0.0) - float(bd_d.get("used") or 0.0) + 50.0:
                bad.append(f"DS a dump-size bid in the band of {sum_d['band']:,.0f} over the band's total room "
                           f"{float(bd_d.get('cap_t') or 0.0) - float(bd_d.get('used') or 0.0):,.0f}")
            totals["dump_bids"] += len(dh.get("bids") or {})
            totals["dump_cash"] += round(float(dh.get("cash") or 0.0))
            if args.show:
                print(f"    DUMP SIZE {time.strftime('%H:%M', time.gmtime(t - 5 * 3600))}: the list {sorted(kv_d)}; with the cases "
                      f"{dh.get('markets')}; short of cases {dh.get('no_cases') or 'none'}; {len(dh.get('bids') or {})} dump-size bids, "
                      f"{float(dh.get('cash') or 0.0):,.0f} if all filled at once, of it the extras "
                      f"{float(dh.get('past_ranked') or 0.0):,.0f} (caps {c.dump_race_pct:g}% a race = "
                      f"{cap_bank * c.dump_race_pct / 100.0:,.0f}, {c.dump_total_pct:g}% in all = "
                      f"{cap_bank * c.dump_total_pct / 100.0:,.0f}; stock past the bid sizes "
                      f"{float(dh.get('extra_stock') or 0.0):,.0f}); free cash {cash:,.0f}")
                for r_ in rows_d:
                    print("      " + r_)
        if args.show:
            # 10-05 orders item 8: the cash committed if every resting bid filled at once - the entries kept and placed this
            # loop by play (closes are not bids) - against free cash
            gone_a = {oid for i in intents for oid in (i.cancel_order_ids or [])}
            af: dict[str, list[float]] = defaultdict(lambda: [0, 0.0])

            def play_a(st_: str, side_: str) -> str | None:
                if st_.startswith("catcher:wall-c"):
                    return "cheap " + ("YES" if side_ == "bid" else "NO")
                if st_.startswith("catcher:wall-r"):
                    return "round trips"
                if st_.startswith("catcher"):
                    return "other catcher"
                if st_.startswith("touch:e"):
                    return "ladder " + ("YES" if side_ == "bid" else "NO")
                if st_.startswith("floor:"):
                    return "floor"
                if st_.startswith("mid:e"):
                    return "mid catcher"
                if st_.startswith("cov:e"):
                    return "coverage " + ("YES" if side_ == "bid" else "NO")
                return None

            for ms in states.values():
                for od in ms.open_orders:
                    mq = ms.quote_meta.get(od.order_id)
                    if od.open and od.yes_price is not None and mq is not None and od.order_id not in gone_a:
                        k_a = play_a(mq.strategy, "bid" if od.is_yes_bid else "ask")
                        if k_a:
                            af[k_a][0] += 1
                            af[k_a][1] += od.quantity * (od.yes_price if od.is_yes_bid else 1.0 - od.yes_price)
            for i in intents:
                if i.kind == "quote" and i.price is not None:
                    k_a = play_a(i.strategy or "", i.side)
                    if k_a:
                        af[k_a][0] += 1
                        af[k_a][1] += i.qty * (i.price if i.side == "bid" else 1.0 - i.price)
            tot_a = sum(v[1] for v in af.values())
            print(f"    ALL FILLED {time.strftime('%H:%M', time.gmtime(t - 5 * 3600))}: every resting bid at once = {tot_a:,.0f} against "
                  f"free cash {cash:,.0f} ({tot_a / max(cash, 1.0):.1f}x): "
                  + "; ".join(f"{k} {v[0]} = {v[1]:,.0f}" for k, v in sorted(af.items())))
        if u.bank_gain_pct:
            # 10-05 orders item 4 (rule BG): every market holding cheap-side lots keeps an exit resting after the loop - a
            # close on its side that rests and is not cancelled, or one placed or taken now - whatever the bank-gains
            # trigger is; not counted against the rule where a step of this loop has just moved it (a bank-gains take or
            # its cancels, the admission step) or a Kalshi-move pause holds the race
            lots_c: dict[tuple[str, str], float] = defaultdict(float)
            for r in store.query("SELECT exchange_id, side, q_now, origin FROM lot_ledger WHERE gone_at IS NULL"):
                if str(r["origin"] or "").startswith(CHEAP_LOT):
                    lots_c[(str(r["exchange_id"]), str(r["side"] or "").upper())] += float(r["q_now"] or 0.0)
            gone_g = {oid for i in intents for oid in (i.cancel_order_ids or [])}
            kp_g = set(eng.__dict__.get("_kpause_hb") or {})
            min_g = max(1.0, float(cfg.risk.min_order_qty))
            n_g = n_ok = 0
            sh_g = sh_x = 0.0
            miss_g: list[str] = []
            trig_g: Counter = Counter()
            try:  # (10-11 21:1x A3: the hold mode's stock is held to resolution - no exit there is its rule, not a miss)
                hold_g = set(eng.hold_markets(t))
            except Exception:  # noqa: BLE001
                hold_g = set()
            held_g: list[str] = []
            for ms in states.values():
                if abs(ms.position) < min_g or ms.status != "open":
                    continue
                sd_g = "YES" if ms.position > 0 else "NO"
                ql = min(lots_c.get((ms.exchange_id, sd_g), 0.0), abs(ms.position))
                if ql < min_g:
                    continue
                if ms.exchange_id in hold_g:
                    held_g.append(f"{ms.exchange_id} ({ql:,.0f} {sd_g})")
                    continue
                side_g = "ask" if ms.position > 0 else "bid"
                its_g = by.get(ms.market_id, [])
                rest_g = sum(o.quantity for o in ms.open_orders if o.open and ("bid" if o.is_yes_bid else "ask") == side_g
                             and o.order_id not in gone_g
                             and is_close(ms.quote_meta[o.order_id].strategy if o.order_id in ms.quote_meta else None))
                rest_g += sum(i.qty for i in its_g if i.kind in ("quote", "take") and i.side == side_g and is_close(i.strategy))
                n_g += 1
                sh_g += ql
                sh_x += min(ql, rest_g)
                trig_g[round(100.0 * bank_trigger(store, u, ms.exchange_id))] += 1
                if rest_g >= 1.0:
                    n_ok += 1
                    continue
                moved = (any(i.strategy in ("unwind:cheap-bank", "unwind:admission", "risk:kalshi-move") for i in its_g)
                         or (ms.race_key or f"m:{ms.market_id}") in kp_g)
                miss_g.append(f"{ms.exchange_id} ({ql:,.0f} {sd_g}{', moved by a step of this loop' if moved else ''})")
                if not moved and u.bank_gain_cheap_pct > 0:
                    bad.append(f"BG {ms.exchange_id} holds {ql:,.0f} {sd_g} of cheap-side lots with no exit resting or placed")
            totals["cheap_lot_markets"] += n_g
            totals["cheap_lot_markets_with_exit"] += n_ok
            if args.show:
                print(f"    BANK GAINS {time.strftime('%H:%M', time.gmtime(t - 5 * 3600))}: trigger {u.bank_gain_pct:g}% "
                      f"(cheap-side lots {u.bank_gain_cheap_pct or u.bank_gain_pct:g}%); {n_g} markets hold cheap-side lots "
                      f"({sh_g:,.0f} shares); an exit rests for {n_ok} of them ({sh_x:,.0f} shares); without: {miss_g or 'none'}; "
                      f"positions by trigger %: {dict(sorted(trig_g.items()))}; held this loop for the higher trigger: "
                      f"{len(eng.__dict__.get('_bank_held_at') or {})}")
            if held_g:  # (21:1x A3)
                print(f"    HOLD {time.strftime('%H:%M', time.gmtime(t - 5 * 3600))}: held to resolution with no exit (the "
                      f"hold mode, catcher.dump_hold_by; outside rule BG): {', '.join(held_g)}")
        # 10-12 11:0x (210, rule HW): a hold market's own walls rest only - a hold wall at or over the best offer (it would
        # take), or a take of theirs, is a violation; under --show each step's walls (form, anchor, levels), caps and line
        try:
            hm_w = eng.hold_markets(t)
        except Exception:  # noqa: BLE001
            hm_w = {}
        if hm_w:
            st_w = {ms.exchange_id: ms for ms in states.values()}
            for i in intents:
                if i.kind not in ("quote", "take") or not str(i.strategy or "").startswith("hold:wall"):
                    continue
                o_w = st_w[i.exchange_id].others if i.exchange_id in st_w else None
                ask_w = None if (o_w is None or o_w.best_ask is None) else float(o_w.best_ask)
                if i.kind == "take" or (ask_w is not None and i.price is not None and float(i.price) >= ask_w - 1e-9):
                    bad.append(f"HW {i.exchange_id} a hold wall {i.kind} {i.qty:,} @ {i.price} with the best offer {ask_w} - "
                               "it would take")
            if args.show:
                hb_w = eng.__dict__.get("_hold_hb") or {}
                ln_w = hb_w.get("line") or {}
                mk_w = hb_w.get("markets") or {}
                print(f"    HOLD WALLS {time.strftime('%H:%M', time.gmtime(t - 5 * 3600))}: the 40% line (stock) "
                      f"{float(ln_w.get('at') or 0):,.0f} ({ln_w.get('pct')}%; hit {ln_w.get('hit')}), the hold stock at cost "
                      f"{float(hb_w.get('cost') or 0):,.0f}; " + "; ".join(
                          f"{ex} {w.get('form')} anchor {w.get('anchor')} bids "
                          + (", ".join(f"{q_:,} @ {p_:.3f}" for p_, q_ in (w.get('levels') or [])) or "none")
                          + (f" (full {', '.join(f'{q_:,}' for _p, q_ in (w.get('full') or []))})"
                             if w.get("full") and w.get("full") != w.get("levels") else "")
                          + f" (band cap {float((mk_w.get(ex) or {}).get('cap') or 0):,.0f}, stock at cost "
                          f"{float((mk_w.get(ex) or {}).get('cost') or 0):,.0f}"
                          + (f"; {w.get('note')}" if w.get("note") else "") + ")"
                          for ex, w in sorted((hb_w.get("walls") or {}).items()))
                      + ("" if not hb_w.get("fc") else
                         f"; the free-cash line {hb_w['fc'].get('line_fc', hb_w['fc']['line']):,.0f} (free cash "
                         f"{hb_w['fc']['free_cash']:,.0f} less the dump play's walls {hb_w['fc']['dump_walls']:,.0f})"
                         + ("" if hb_w['fc'].get('line_floor') is None else
                            f", the floor's {hb_w['fc']['line_floor']:,.0f} ({hb_w['fc']['floor_pct']:g}%: "
                            f"{hb_w['fc']['floor']:,.0f}, raw {hb_w['fc']['floor_raw']:,.0f})")
                         + f" against the hold walls at full size {hb_w['fc']['hold_full']:,.0f} - "
                         + (f"binds ({hb_w['fc'].get('bound')}): x{hb_w['fc']['k_others']} / anchor x{hb_w['fc']['k_anchor']}"
                            + "".join(f" / {ex} x{k_} (210b: least x{(hb_w['fc'].get('keep_frac') or {}).get(ex)})"
                                      for ex, k_ in sorted((hb_w['fc'].get('k_keep') or {}).items()))
                            if hb_w['fc']['binding'] else "clear")
                         + ("" if not hb_w['fc'].get('churn') else  # (20:2x item 2, 210b's churn line)
                            f"; the churn line {hb_w['fc']['churn']['pct']:g}% (room {hb_w['fc']['churn']['room']:,.0f}, "
                            f"their resting walls {hb_w['fc']['churn']['rest']:,.0f}: {hb_w['fc']['churn']['band']:,.0f}"
                            + (f"; held {', '.join(hb_w['fc']['churn']['held'])}" if hb_w['fc']['churn']['held'] else "")
                            + ")"))
                      + (f"; stopped {hb_w.get('stopped')}" if hb_w.get("stopped") else ""))
        if c.floor_on:  # 10-04 add-on T1: floor bids - their prices, bands, sizes, and none once their stock is at its line
            fst = eng.__dict__.get("_floor_state") or {}
            for i in intents:
                if not (i.kind == "quote" and i.strategy.startswith("floor:")):
                    continue
                ms = states.get(i.market_id)
                o = ms.others if ms is not None else None
                mid = ((o.best_bid + o.best_ask) / 2.0 if (o is not None and o.best_bid is not None and o.best_ask is not None)
                       else None)
                cp = i.price if i.side == "bid" else 1.0 - i.price
                okp = any(abs(cp - float(p)) < 1e-9 for p in c.floor_prices)
                okm = mid is not None and ((i.side == "bid" and mid <= c.floor_mid_lo + 1e-9)
                                           or (i.side == "ask" and mid >= c.floor_mid_hi - 1e-9))
                if not okp or not okm or i.qty * cp > cap_bank * c.floor_bid_pct / 100.0 + 1.0 or fst.get("stop"):
                    bad.append(f"F {i.market_id} floor order {i.side} {i.qty:,} @ {i.price:.3f} (mid {mid}) outside its rule")
            if c.floor_all_fill_pct > 0:  # 10-04 morning item 4: every floor bid filling at once <= 20% of bankroll
                gone_f = {oid for i in intents for oid in (i.cancel_order_ids or [])}
                rest_f = sum(od.quantity * (od.yes_price if od.is_yes_bid else 1.0 - od.yes_price)
                             for ms in states.values() for od in ms.open_orders
                             if od.open and od.yes_price is not None and od.order_id not in gone_f
                             and ms.quote_meta.get(od.order_id) is not None
                             and ms.quote_meta[od.order_id].strategy.startswith("floor:"))
                new_f = [i for i in intents if i.kind == "quote" and i.strategy.startswith("floor:")]
                new_fc = sum(i.qty * (i.price if i.side == "bid" else 1.0 - i.price) for i in new_f)
                cap_f = cap_bank * c.floor_all_fill_pct / 100.0
                if new_f and rest_f + new_fc > cap_f + 5.0:
                    bad.append(f"F4 floor bids resting {rest_f:,.0f} + new {new_fc:,.0f} over {c.floor_all_fill_pct:g}% of "
                               f"bankroll ({cap_f:,.0f}) if all filled")
                shr = cap_f / max(1, int(fst.get("wanted") or 1))
                for i in new_f:
                    if i.qty * (i.price if i.side == "bid" else 1.0 - i.price) > shr + 1.0:
                        bad.append(f"F4 {i.market_id} floor bid {i.qty:,} @ {i.price:.3f} over its even share {shr:,.0f}")
                totals["floor_resize_cancels"] += sum(1 for i in intents if i.kind == "cancel" and i.strategy == "floor:cancel"
                                                      and "item 4" in (i.reason or ""))
            if args.show and t + args.step * 60 > t_end + 1e-6:
                print(f"    FLOOR {json.dumps(fst, default=str)}; new {sum(1 for i in intents if i.kind == 'quote' and i.strategy.startswith('floor:'))}")
        if c.cheap_band_market_pct > 0 or c.cheap_band_total_pct > 0:
            # 10-04 morning item 1 (on its own terms): in a band market (mid past the old limits) the cheap contract's
            # stock at cost + our resting and new buys of it (the cheap side's bid, the ladder's entries, flow takes) stay
            # within the band's market cap whenever a new one goes there; none once the band's stock is at its total, and
            # from the trim line on the band's stock + buys within the total
            bd = eng.__dict__.get("_band") or {}
            gone_b = {oid for i in intents for oid in (i.cancel_order_ids or [])}
            buy_tags = ("catcher:wall-c", "touch:e")
            tot_s = tot_k = tot_n = 0.0
            n_band = 0
            # (10-06 18:3x A24 on its own terms: with cheap_band_pin_outside the pinned dump markets are outside the total;
            # with cheap_band_side_room one cheap-side bid a side - resting or new, its largest - is exempt from it)
            pin_b = ({str(x) for x in (c.dump_pin or [])} if (getattr(c, "cheap_band_pin_outside", False) and c.dump_on)
                    else set())
            side_b: dict[str, list[tuple[float, bool]]] = {"YES": [], "NO": []}
            for ms in states.values():
                if not eng.in_band(ms):
                    continue
                n_band += 1
                o = ms.others
                yes = (o.best_bid + o.best_ask) / 2.0 <= 0.5
                cpx = (lambda p: p) if yes else (lambda p: 1.0 - p)
                held = max(0.0, ms.position if yes else -ms.position)
                s_b = held * float(ms.avg_cost or 0.0)
                kept_b = sum(od.quantity * cpx(od.yes_price) for od in ms.open_orders
                             if od.open and od.yes_price is not None and od.order_id not in gone_b and od.is_yes_bid == yes
                             and ms.quote_meta.get(od.order_id) is not None
                             and ms.quote_meta[od.order_id].strategy.startswith(buy_tags))
                new_b = sum(i.qty * cpx(i.price) for i in by.get(ms.market_id, [])
                            if i.price is not None and i.side == ("bid" if yes else "ask")
                            and ((i.kind == "quote" and i.strategy.startswith(buy_tags))
                                 or (i.kind == "take" and i.strategy == "taker:flow")))
                if ms.exchange_id not in pin_b:
                    tot_s, tot_k, tot_n = tot_s + s_b, tot_k + kept_b, tot_n + new_b
                    side_b["YES" if yes else "NO"] += [
                        (od.quantity * cpx(od.yes_price), False) for od in ms.open_orders
                        if od.open and od.yes_price is not None and od.order_id not in gone_b and od.is_yes_bid == yes
                        and ms.quote_meta.get(od.order_id) is not None
                        and ms.quote_meta[od.order_id].strategy.startswith("catcher:wall-c")] + [
                        (i.qty * cpx(i.price), True) for i in by.get(ms.market_id, [])
                        if i.price is not None and i.kind == "quote" and i.side == ("bid" if yes else "ask")
                        and i.strategy.startswith("catcher:wall-c")]
                pct_b = float((getattr(c, "cheap_band_market_pct_by", None) or {}).get(ms.exchange_id, c.cheap_band_market_pct))
                cap_b = cap_bank * pct_b / 100.0  # (10-10 205d: a market's own band cap where cheap_band_market_pct_by names it)
                # (10-05 item 6: the part of a dump-size bid past its ranked size is outside the market's cap - rule DS)
                past_b = float((((eng.__dict__.get("_dump_hb") or {}).get("bids") or {}).get(ms.exchange_id) or {}).get(
                    "past_ranked") or 0.0) if c.dump_on else 0.0
                if c.cheap_band_market_pct > 0 and new_b > 25.0 and s_b + kept_b + new_b - past_b > 1.1 * cap_b + 50.0:
                    bad.append(f"BAND {ms.exchange_id} stock {s_b:,.0f} + resting {kept_b:,.0f} + new {new_b:,.0f} over "
                               f"{pct_b:g}% of bankroll ({cap_b:,.0f})")
            cap_bt = cap_bank * c.cheap_band_total_pct / 100.0
            if getattr(c, "cheap_band_side_room", False):  # (A24: each side's largest bid is the side's own)
                for v_ in side_b.values():
                    if v_:
                        amt_, new_ = max(v_)
                        tot_n, tot_k = (tot_n - amt_, tot_k) if new_ else (tot_n, tot_k - amt_)
            if c.cheap_band_total_pct > 0 and tot_n > 25.0:
                if tot_s >= cap_bt - 1e-9:
                    bad.append(f"BAND new buys {tot_n:,.0f} while the band's stock {tot_s:,.0f} is at its total {cap_bt:,.0f}")
                elif tot_s >= cap_bt * c.cheap_trim_frac - 1e-9 and tot_s + tot_k + tot_n > 1.1 * cap_bt + 100.0:
                    bad.append(f"BAND stock {tot_s:,.0f} + resting {tot_k:,.0f} + new {tot_n:,.0f} over the band's total "
                               f"{cap_bt:,.0f} past its trim line")
            totals["band_new_cash"] += int(tot_n)
            if args.show and t + args.step * 60 > t_end + 1e-6:
                print(f"    BAND {n_band} markets; stock {tot_s:,.0f}, resting buys {tot_k:,.0f}, new {tot_n:,.0f}; caps "
                      f"{c.cheap_band_market_pct:g}% a market, {c.cheap_band_total_pct:g}% ({cap_bt:,.0f}) in all; "
                      f"{json.dumps((eng.__dict__.get('_cheap_cap') or {}).get('band'), default=str)[:600]}")
        if c.cheap_race_pct > 0:
            # 10-04 late afternoon item 4 (on its own terms): per race, the cheap contract's stock at cost across its legs +
            # our resting and new buys of it (the cheap side's bids, the ladder's entries, flow takes) within cheap_race_pct of
            # bankroll whenever a new one goes there
            from sigcup.strategies.catcher import cheap_side as _csr

            gone_r = {oid for i in intents for oid in (i.cancel_order_ids or [])}
            tags_r = ("catcher:wall-c", "touch:e")
            agg_r: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])
            for ms in states.values():
                rk_ = ms.race_key or f"m:{ms.market_id}"
                cs_ = _csr(ms, cfg)
                if cs_ is not None and ((cs_ == "bid" and ms.position > 0) or (cs_ == "ask" and ms.position < 0)):
                    agg_r[rk_][0] += abs(ms.position) * float(ms.avg_cost or 0.0)
                for od in ms.open_orders:
                    mq = ms.quote_meta.get(od.order_id)
                    if od.open and od.yes_price is not None and od.order_id not in gone_r and mq is not None \
                            and mq.strategy.startswith(tags_r):
                        agg_r[rk_][1] += od.quantity * (od.yes_price if od.is_yes_bid else 1.0 - od.yes_price)
                for i in by.get(ms.market_id, []):
                    if i.price is not None and ((i.kind == "quote" and i.strategy.startswith(tags_r))
                                                or (i.kind == "take" and i.strategy == "taker:flow")):
                        agg_r[rk_][2] += i.qty * (i.price if i.side == "bid" else 1.0 - i.price)
            cap_r = cap_bank * c.cheap_race_pct / 100.0
            by_rc: dict[str, float] = {}  # (10-10: A70x's catcher.cheap_race_pct_by - a race's own cap, as the engine reads it)
            for ex_o, pct_o in (getattr(c, "cheap_race_pct_by", None) or {}).items():
                m_o = next((m_ for m_ in states.values() if m_.exchange_id == str(ex_o)), None)
                if m_o is not None:
                    rk_o = m_o.race_key or f"m:{m_o.market_id}"
                    by_rc[rk_o] = max(by_rc.get(rk_o, 0.0), float(pct_o))
            for rk_, (s_r, k_r, n_r) in agg_r.items():
                pct_k = by_rc.get(rk_, c.cheap_race_pct)
                cap_k = cap_bank * pct_k / 100.0
                if n_r > 25.0 and s_r + k_r + n_r > 1.1 * cap_k + 100.0:
                    bad.append(f"RC {rk_} stock {s_r:,.0f} + resting {k_r:,.0f} + new {n_r:,.0f} over {pct_k:g}% of "
                               f"bankroll ({cap_k:,.0f})")
            if args.show and t + args.step * 60 > t_end + 1e-6:
                top_r = sorted(agg_r.items(), key=lambda kv: -(kv[1][0] + kv[1][1] + kv[1][2]))[:5]
                print("    RACE CAP " + f"{c.cheap_race_pct:g}% ({cap_r:,.0f}): " + "; ".join(
                    f"{rk_} stock {v[0]:,.0f} resting {v[1]:,.0f} new {v[2]:,.0f}" for rk_, v in top_r))
        for i in intents:  # 10-04 pm fix: an admission step cancels only unwind YES bids of a NO stock
            if i.strategy == "unwind:admission":
                ms = states.get(i.market_id)
                ok = ms is not None and ms.position < 0 and i.kind == "cancel" and bool(i.cancel_order_ids) and all(
                    any(o.order_id == oid and o.is_yes_bid and ms.quote_meta.get(oid) is not None
                        and ms.quote_meta[oid].strategy.startswith("unwind") for o in ms.open_orders)
                    for oid in i.cancel_order_ids)
                if not ok:
                    bad.append(f"AD {i.market_id} admission step outside its rule ({i.cancel_order_ids})")
                totals["admission_steps"] += 1
                print(f"    AD {time.strftime('%H:%M', time.gmtime(t - 5 * 3600))} ex {i.exchange_id}: {(i.reason or '')[:200]}")
        # 10-04 evening decisions item 6 (rule NX): a. the no-exit sales free at most what the starved bid lacks; b. no
        # cheap-side bid at or above a no-exit sale's price in that market inside the hold
        nx_takes = [i for i in intents if i.strategy.startswith("unwind:liquidate-noexit")]
        if cfg.unwind.noexit_first_bid and nx_takes:
            first_ = eng.__dict__.get("_cheap_short_first")
            freed_ = sum(i.qty * (i.price if i.side == "ask" else 1.0 - i.price) for i in nx_takes)
            if first_ is None or freed_ > float(first_[1]) + 1.0:
                bad.append(f"NX the no-exit sales free {freed_:,.0f}, more than the starved bid lacks ({first_})")
            totals["noexit_freed"] += round(freed_)
        if cfg.unwind.noexit_rebid_h > 0:
            sold_ = eng.noexit_sold(t)
            for i in intents:
                rec_ = sold_.get(i.exchange_id)
                if rec_ is None or i.kind != "quote" or not i.strategy.startswith("catcher:wall-c"):
                    continue
                cp_ = i.price if i.side == "bid" else 1.0 - i.price
                if rec_[1] == ("YES" if i.side == "bid" else "NO") and cp_ >= float(rec_[2]) - 1e-9:
                    bad.append(f"NX {i.exchange_id} a cheap-side bid at {cp_:.3f}, at or above the no-exit sale's {rec_[2]}")
            if args.show and sold_:
                print(f"    NO-EXIT HOLD {time.strftime('%H:%M', time.gmtime(t - 5 * 3600))}: {len(sold_)} markets "
                      f"{ {k: v[1:] for k, v in sold_.items()} }; held back {((eng.__dict__.get('_cheap_cap') or {}).get('noexit_block') or {}).get('held_back')}")
        if args.show and (c.cut_min_frac > 0 or u.noexit_max_age_h > 0):
            # 10-05 11:15 orders item 5 (deploy 172): the bids cut to what cash admits, the bids left unfunded, and the
            # stock held 24 h+ with no exit expected (no rule sells it; the reports list it)
            old_s = eng.__dict__.get("_noexit_old_hb") or {}
            print(f"    NO-EXIT RULE {time.strftime('%H:%M', time.gmtime(t - 5 * 3600))}: cheap-side bids cut to what cash admits "
                  f"{eng.__dict__.get('_bids_cut') or []}; left unfunded {eng.__dict__.get('_bids_unfunded') or []}; starved "
                  f"{float(eng.__dict__.get('_cheap_short', 0.0) or 0.0):,.0f}; stock with no exit expected: {len(eng.__dict__.get('_noexit') or {})} "
                  f"markets; of it held {u.noexit_max_age_h:g} h+: {len(old_s)} markets, {sum(v['shares'] for v in old_s.values()):,.0f} sh, "
                  f"{sum(v['cost'] for v in old_s.values()):,.0f} at cost, {sum(v['at_bid'] for v in old_s.values()):,.0f} at bid for our size, "
                  f"{sum((v['at_kalshi'] or 0.0) for v in old_s.values()):,.0f} at Kalshi")
            for ex_o, v in sorted(old_s.items(), key=lambda kv: -kv[1]["cost"]):
                print(f"      {ex_o} {v['side']} {v['shares']:,} sh: cost {v['cost']:,.0f}, at bid {v['at_bid']:,.0f}, at Kalshi {v['at_kalshi']}")
        if args.show and u.bank_min_entry > 0:
            print(f"    BANK GAINS, LOTS UNDER {u.bank_min_entry:g} {time.strftime('%H:%M', time.gmtime(t - 5 * 3600))}: left out of the rule "
                  f"{eng.__dict__.get('_bank_low') or {}}")
        if args.show and t + args.step * 60 > t_end + 1e-6:  # evening item 5: each cap on both bases, and a buy's effect
            hb_ = eng.__dict__.get("_cap_base_hb") or {}
            kb_ = float(eng.__dict__.get("_kalshi_bank") or bankroll)
            cb_ = float(eng.__dict__.get("_cap_bank") or bankroll)
            cc_ = eng.__dict__.get("_cheap_cap") or {}
            caps_ = [("cheap total", float(cc_.get("total_pct") or c.cheap_total_pct)), ("cheap market", c.cheap_market_pct),
                     ("NO raise bids", c.rebound_bid_pct), ("NO raise stock", c.rebound_market_pct),
                     ("band market", c.cheap_band_market_pct), ("band total", c.cheap_band_total_pct), ("race", c.cheap_race_pct),
                     ("under-FV", c.under_fv_cap_pct), ("ladder level", c.touch_level_pct), ("ladder market", c.touch_market_pct),
                     ("ladder total", c.touch_total_pct), ("round trips market", c.rt_mid_market_pct), ("round trips race", c.rt_race_pct),
                     ("floor all-fill", c.floor_all_fill_pct), ("floor stock", c.floor_total_pct), ("evidence", c.evidence_cap_pct),
                     ("flow take gate", c.flow_take_gate_pct), ("reserve", c.reserve_pct),
                     ("portfolio (allocate)", cfg.risk.max_total_exposure_pct)]
            print(f"    CAP BASES: Kalshi {kb_:,.0f}; at bid for our size {hb_.get('bid', 'off')} (smoothed {hb_.get('smoothed', '-')}); "
                  f"the caps scale on {cb_:,.0f} (risk.cap_base_bid {cfg.risk.cap_base_bid})")
            for nm_, pc_ in caps_:
                if pc_:
                    print(f"      {nm_:<22} {pc_:>5g}%  Kalshi base {kb_ * pc_ / 100.0:>10,.0f}  ->  caps' base {cb_ * pc_ / 100.0:>10,.0f}")
            print(f"      ladder market guard: a point under the tripwire on Kalshi's figure = {kb_ * (c.touch_trip_market_pct - 1) / 100.0:,.0f}; "
                  f"ladder total guard {kb_ * (c.touch_trip_total_pct - 1) / 100.0:,.0f}")
            print(f"      safety, on Kalshi's figure: daily loss {cfg.risk.max_daily_loss_pct:g}% = {kb_ * cfg.risk.max_daily_loss_pct / 100.0:,.0f}; "
                  f"brake {c.fast_brake_loss_pct:g}%; ladder tripwires {c.touch_trip_market_pct:g}% / {c.touch_trip_total_pct:g}%; "
                  f"flow tripwire +{cfg.risk.flow_tripwire_pts:g} pts; score switch {c.touch_score_floor_pct:g}%")
            # a buy of 10,000 of NO at the best bid in the largest NO-side cheap market: what each base does
            big_ = None
            for ms_ in states.values():
                o_ = ms_.others
                if o_ is None or not o_.bids or not o_.asks or ms_.fv.fv is None or ms_.fv.fv < 0.85:
                    continue
                if big_ is None or (o_.bids[0].quantity * (1 - o_.bids[0].price)) > (big_.others.bids[0].quantity * (1 - big_.others.bids[0].price)):
                    big_ = ms_
            if big_ is not None:
                o_ = big_.others
                px_ = o_.bids[0].price
                q_ = int(10_000 / max(1.0 - px_, 0.005))
                k_after = -10_000 + q_ * (1.0 - big_.fv.fv)
                left_, got_ = q_, 0.0
                for lv_ in o_.asks:
                    n_ = min(left_, lv_.quantity)
                    got_ += n_ * (1.0 - lv_.price)
                    left_ -= n_
                    if left_ <= 0:
                        break
                print(f"      buying 10,000 of NO in {big_.exchange_id} at {1 - px_:.3f}: the Kalshi base moves {k_after:+,.0f}; the base at bid "
                      f"for our size moves {got_ - 10_000:+,.0f} (the spread and depth only)")
        if args.show:  # 10-04 evening decisions item 7: the loop's batch plan - what the executor would send, and its time
            from sigcup.executor import CLOSING
            m_ = max(1, min(50, int(cfg.trading.batch_role_max)))
            nb_ = max(1, min(50, int(cfg.trading.max_batch_orders)))
            q_ = [i for i in intents if i.kind == "quote"]
            x_ = [i for i in q_ if str(i.strategy or "").startswith(CLOSING)]
            e_ = [i for i in q_ if not str(i.strategy or "").startswith(CLOSING)]
            k_ = [i for i in intents if i.kind == "take"]
            cn_ = [i for i in intents if i.kind == "cancel"]
            if cfg.trading.batch_by_role:
                qb_ = -(-len(x_) // m_) + -(-len(e_) // m_)
            else:
                qb_ = -(-len(q_) // nb_)
            writes_ = len(cn_) + qb_ + -(-len(k_) // nb_)
            pace_ = 60.0 / max(1, int(cfg.tournament.ratelimit.writes_per_min.get("engine", 18)))
            est_ = 5.0 + writes_ * pace_ + len(q_ + k_) * 2.0
            print(f"    BATCH PLAN {time.strftime('%H:%M', time.gmtime(t - 5 * 3600))}: cancels {len(cn_)} (single writes), exits {len(x_)}, "
                  f"entries {len(e_)}, takes {len(k_)} -> {writes_} writes ({'by role, ' + str(m_) + ' a batch' if cfg.trading.batch_by_role else str(nb_) + ' a batch'}); "
                  f"about {est_:.0f} s at {pace_:.1f} s a write and 2 s an order; the loop interval {cfg.trading.loop_interval_s:g} s")
            totals["batch_plan_writes"] += writes_
            totals["batch_plan_est_s"] += round(est_)
        if c.cash_reserve_pct:  # 10-05 evening B1 (rule RS): under the line no new cheap-side or ladder bid; what rests stays
            rv_ = eng.__dict__.get("_reserve_hb") or {}
            gone_r = {oid for i in intents for oid in (i.cancel_order_ids or [])}
            before_r = {"YES": 0, "NO": 0}
            after_r = {"YES": 0, "NO": 0}
            for ms in states.values():
                for o in ms.open_orders:
                    m = ms.quote_meta.get(o.order_id)
                    if o.open and o.yes_price is not None and m is not None and m.strategy.startswith("catcher:wall-c"):
                        k_ = "YES" if o.is_yes_bid else "NO"
                        before_r[k_] += 1
                        after_r[k_] += 0 if o.order_id in gone_r else 1
            new_r = [i for i in intents if i.kind == "quote" and i.strategy.startswith(("catcher:wall-c", "touch:e"))]
            for i in new_r:
                if i.strategy.startswith("catcher:wall-c"):
                    after_r["YES" if i.side == "bid" else "NO"] += 1
            line_r = cap_bank * c.cash_reserve_pct / 100.0
            if cash < line_r - 1e-6:
                if not rv_.get("in_force"):
                    bad.append(f"RS free cash {cash:,.0f} under the line {line_r:,.0f} and the reserve not in force")
                if new_r and getattr(c, "cash_reserve_cut_only", False):
                    # (10-06 14:2x A20: the reserve holds only the bids free cash cut, and never a side's last)
                    cuts_ = eng.__dict__.get("_bid_cuts") or {}
                    lcuts_ = eng.__dict__.get("_ladder_cuts") or {}
                    kept_ = {tuple(x) for x in (eng.__dict__.get("_reserve_kept") or [])}
                    wrong_ = [i for i in new_r if ((cuts_ if i.strategy.startswith("catcher:wall-c") else lcuts_)
                                                   .get(f"{i.exchange_id}|{i.strategy}") or {}).get("by") == "free cash"
                              and (i.exchange_id, i.strategy) not in kept_]
                    if wrong_:
                        bad.append(f"RS {len(wrong_)} new bids that free cash cut went out while free cash {cash:,.0f} is under "
                                   f"the line {line_r:,.0f} (A20): " + ", ".join(f"{i.exchange_id} {i.strategy}" for i in wrong_[:4]))
                elif new_r:
                    bad.append(f"RS {len(new_r)} new cheap-side / ladder bids while free cash {cash:,.0f} is under the line "
                               f"{line_r:,.0f}: " + ", ".join(f"{i.exchange_id} {i.strategy}" for i in new_r[:4]))
                for k_ in ("YES", "NO"):
                    if before_r[k_] and not after_r[k_]:
                        if getattr(c, "cash_reserve_cut_only", False) and not any(
                                h_[1].startswith("catcher:wall-c") and ("YES" if h_[2] == "bid" else "NO") == k_
                                for h_ in (eng.__dict__.get("_reserve_held") or [])):
                            totals[f"empty_{k_}_not_the_reserve"] += 1  # (A20: a cap or the catcher's cancel, not the reserve)
                            continue
                        held_c_ = rv_.get("held_cancels")
                        bad.append(f"RS the cheap side's {k_} side had {before_r[k_]} resting bids and has none after the loop "
                                   f"while the reserve holds (cancels held {held_c_})")
                totals["reserve_held"] += int(rv_.get("held") or 0)
                totals["reserve_held_cancels"] += int(rv_.get("held_cancels") or 0)
            elif rv_.get("in_force"):
                bad.append(f"RS the reserve in force with free cash {cash:,.0f} over the line {line_r:,.0f}")
            print(f"    RESERVE {time.strftime('%H:%M', time.gmtime(t - 5 * 3600))}: line {line_r:,.0f} ({c.cash_reserve_pct:g}% of "
                  f"{cap_bank:,.0f}), free cash {cash:,.0f}, in force {bool(rv_.get('in_force'))}, held {rv_.get('held')} bids "
                  f"({rv_.get('held_cash')}) and {rv_.get('held_cancels')} cancels; cheap bids resting before / after: YES "
                  f"{before_r['YES']} / {after_r['YES']}, NO {before_r['NO']} / {after_r['NO']}")
        if args.show and c.cheap_flow:  # the two sides of the cheap play after this loop: resting (not cancelled) + new
            gone_c = {oid for i in intents for oid in (i.cancel_order_ids or [])}
            sides_c = {"YES": [0, 0.0], "NO": [0, 0.0]}
            for ms in states.values():
                for o in ms.open_orders:
                    m = ms.quote_meta.get(o.order_id)
                    if o.open and o.yes_price is not None and m is not None and m.strategy.startswith("catcher:wall-c") \
                            and o.order_id not in gone_c:
                        k_ = "YES" if o.is_yes_bid else "NO"
                        sides_c[k_][0] += 1
                        sides_c[k_][1] += o.quantity * (o.yes_price if o.is_yes_bid else 1.0 - o.yes_price)
            for i in intents:
                if i.kind == "quote" and i.strategy.startswith("catcher:wall-c"):
                    k_ = "YES" if i.side == "bid" else "NO"
                    sides_c[k_][0] += 1
                    sides_c[k_][1] += i.qty * (i.price if i.side == "bid" else 1.0 - i.price)
            cc_ = eng.__dict__.get("_cheap_cap") or {}
            nx_ = [i for i in intents if i.strategy.startswith("unwind:liquidate-noexit")]
            print(f"    CHEAP SIDES {time.strftime('%H:%M', time.gmtime(t - 5 * 3600))}: YES {sides_c['YES'][0]} bids "
                  f"{sides_c['YES'][1]:,.0f}, NO {sides_c['NO'][0]} bids {sides_c['NO'][1]:,.0f} | stock {cc_.get('held_pct')}% of "
                  f"the base against {cc_.get('total_pct')}% ({cc_.get('source')}), cap {cc_.get('cap_total')}, trim "
                  f"{cc_.get('trim')} | no-exit sales {len(nx_)} ({sum(i.qty * (i.price if i.side == 'ask' else 1.0 - i.price) for i in nx_):,.0f})")
        if c.touch_on and c.touch_ladder:  # 10-03 night items 1/5: the ladder's switches and its total
            ctl = eng._touch_kv() if hasattr(eng, "_touch_kv") else {}
            new_e = [i for i in intents if i.kind == "quote" and i.strategy.startswith("touch:e")]
            if new_e and (ctl.get("off") or ctl.get("bids_off")):
                bad.append(f"T ladder entries ({len(new_e)}) while the ladder is off or its bids are ({ctl.get('why')})")
            tp_ = set((eng.__dict__.get("_touch_state") or {}).get("test_paused") or [])  # (late decision item 2)
            if [i for i in new_e if i.exchange_id in tp_]:
                bad.append(f"T ladder entries in a market the per-market test paused ({sorted(tp_)[:5]})")
            if c.touch_total_pct and new_e:
                gone_t = {oid for i in intents for oid in (i.cancel_order_ids or [])}
                st_all = eng.__dict__.get("_touch_stock_loop") or {}
                tot = sum(float(d.get("young_cost" if c.touch_count_young else "cost") or 0.0) for d in st_all.values())
                stock_t = tot
                for ms in states.values():
                    for o in ms.open_orders:
                        m = ms.quote_meta.get(o.order_id)
                        if o.open and m is not None and m.strategy.startswith("touch:e") and o.order_id not in gone_t:
                            tot += o.quantity * (o.yes_price if o.is_yes_bid else 1.0 - o.yes_price)
                tot += sum(i.qty * (i.price if i.side == "bid" else 1.0 - i.price) for i in new_e)
                if c.touch_total_stock_only:  # late afternoon item 2: the total counts stock only; stock + entries
                    # stay under the tripwire's total
                    if stock_t >= cap_bank * c.touch_total_pct / 100.0 - 1e-6:
                        bad.append(f"T new ladder entries while its stock {stock_t:,.0f} is at {c.touch_total_pct:g}% of bankroll")
                    # (10-05 11:15 item 1a, deploy 171: the ladder's tripwire and its guard read the bankroll at bid for our
                    # size - Engine.safety_bank - so the replay checks the same line the engine keeps)
                    kb_t = float(eng.safety_bank(float(eng.__dict__.get("_kalshi_bank") or bankroll)))
                    if c.touch_trip_total_pct and tot > kb_t * c.touch_trip_total_pct / 100.0 + 50.0:
                        bad.append(f"T ladder stock + entries {tot:,.0f} over the tripwire's {c.touch_trip_total_pct:g}% of "
                                   f"bankroll ({kb_t:,.0f}, the base the engine's guard reads) with new entries")
                elif tot > cap_bank * c.touch_total_pct / 100.0 + 50.0:
                    bad.append(f"T ladder stock + entries {tot:,.0f} over {c.touch_total_pct:g}% of bankroll with new entries")
            if c.touch_alternate:  # 10-04 evening: a side's new entries only inside its share of the ladder's room
                ts_ = eng.__dict__.get("_touch_state") or {}
                room_, es_ = ts_.get("room"), ts_.get("entries_side") or {}
                for s_, o_ in (("NO", "YES"), ("YES", "NO")):
                    new_s = sum(i.qty * (i.price if i.side == "bid" else 1.0 - i.price) for i in new_e
                                if (i.side == "bid") == (s_ == "YES"))
                    if room_ is not None and new_s > 0 and float(es_.get(s_, 0.0)) > max(
                            room_ / 2.0, room_ - float(es_.get(o_, 0.0))) + 1.0:
                        bad.append(f"LA new ladder entries on the {s_} side ({new_s:,.0f}) take it to {es_.get(s_):,.0f}, past "
                                   f"its share of the room {room_:,.0f} (the {o_} side {es_.get(o_):,.0f})")
                    totals[f"ladder_new_{s_}"] += round(new_s)
                if args.show:
                    print(f"    LADDER SIDES {time.strftime('%H:%M', time.gmtime(t - 5 * 3600))}: room {room_}, entries {es_}, "
                          f"trimmed {ts_.get('trimmed')}, waiting {ts_.get('trim_waiting')}, new entries {len(new_e)}")
            if args.show and t + args.step * 60 > t_end + 1e-6:
                print(f"    LADDER {json.dumps(eng.__dict__.get('_touch_state'), default=str)[:900]}")
        rk = cfg.risk
        if rk.race_bid_sum_max or rk.race_ask_sum_min:  # add-on item 2: per race, our resting bid / offer sums
            gone_all2 = {oid for i in intents for oid in (i.cancel_order_ids or [])}
            races = defaultdict(list)
            for ms in states.values():
                if ms.race_key:
                    races[ms.race_key].append(ms)
            for race, legs in races.items():
                for side in ("bid", "ask"):
                    lim = rk.race_bid_sum_max if side == "bid" else rk.race_ask_sum_min
                    if not lim or len(legs) < 2:
                        continue
                    best = []
                    for ms in legs:
                        def cl(st, ms=ms):  # (10-03 night item 2: closes of stock we hold do not count)
                            return rk.race_closes_exempt and bool(st) and st.startswith(("unwind", "touch:x", "risk", "news:exit", "news:fast", "bank:runner", "mid:x", "cov:x", "sl:x")) and (
                                (side == "ask" and ms.position > 1e-9) or (side == "bid" and ms.position < -1e-9))
                        px = [o.yes_price for o in ms.open_orders if o.open and o.yes_price is not None
                              and o.order_id not in gone_all2 and ("bid" if o.is_yes_bid else "ask") == side
                              and not cl(ms.quote_meta[o.order_id].strategy if o.order_id in ms.quote_meta else None)]
                        px += [i.price for i in by.get(ms.market_id, []) if i.kind == "quote" and i.side == side
                               and i.price is not None and not cl(i.strategy)]
                        if px:
                            best.append(max(px) if side == "bid" else min(px))
                    if len(best) >= 2 and ((side == "bid" and sum(best) > lim + 1e-9) or (side == "ask" and sum(best) < lim - 1e-9)):
                        bad.append(f"R2 {race} our resting {side}s sum {sum(best):.3f} past {lim:.2f}")
            totals["race_sum_actions"] += sum(1 for i in intents if i.strategy == "risk:race-sum")
        cc = eng.__dict__.get("_cheap_cap")
        if c.cheap_flow and cc:  # item 3: open stock + new and kept cheap-side orders within the cost cap
            from sigcup.strategies.catcher import cash_px

            gone_all = {oid for i in intents for oid in (i.cancel_order_ids or [])}
            kept = sum(o.quantity * cash_px("bid" if o.is_yes_bid else "ask", o.yes_price) for ms in states.values()
                       for o in ms.open_orders if o.open and o.yes_price is not None and o.order_id not in gone_all
                       and (ms.quote_meta.get(o.order_id) is not None
                            and ms.quote_meta[o.order_id].strategy.startswith(FAST)))
            newc = sum(i.qty * cash_px(i.side, i.price) for i in intents if i.kind == "quote"
                       and i.strategy.startswith(FAST))
            if c.cheap_bid_market_pct > 0:  # add-on 4 item 1: the bids have their own caps; the stock is capped
                lim = cc.get("bid_limit")  # None: no total of their own (amendment item 1; the resting multiple only)
                bmp = eng.tuned(t, "bid_market_pct", c.cheap_bid_market_pct)  # (overnight Phase 6: the tuning loop's value)
                per = cap_bank * bmp / 100.0
                per_ex: dict[str, float] = defaultdict(float)  # one book: the cheap side and the round trips together
                for i in intents:
                    if i.kind == "quote" and i.strategy.startswith(FAST):
                        per_ex[i.exchange_id] += i.qty * cash_px(i.side, i.price)
                rb5 = cc.get("rebounds") or {}  # 10-03 item 5a: the proven markets' bids up to rebound_bid_pct
                nr5 = cc.get("no_raise") or {}  # 10-04 morning item 2: the near-certain markets' too (NO-side offers only)
                for ex, cst in per_ex.items():
                    per_x = (max(per, cap_bank * float(rb5.get("bid_pct") or 0.0) / 100.0)
                             if ex in (rb5.get("proven") or {}) else per)
                    if ex in (nr5.get("markets") or []):
                        m_nr = next((s_ for s_ in states.values() if s_.exchange_id == ex), None)
                        from sigcup.strategies.catcher import cheap_side as _cs

                        if m_nr is not None and _cs(m_nr, eng.cfg) == "ask" and not eng.in_band(m_nr):
                            per_x = max(per, cap_bank * float(nr5.get("bid_pct") or 0.0) / 100.0)
                        else:
                            bad.append(f"NO {ex} raised without being a near-certain market outside the band")
                    # (10-05 item 7: a dump-size bid's extra has its own limits - rule DS; its ranked size stays under these)
                    cst -= float((((eng.__dict__.get("_dump_hb") or {}).get("bids") or {}).get(ex) or {}).get("past_ranked") or 0.0)
                    if cst > per_x + 25.0:
                        bad.append(f"I3 fast-book orders {ex} {cst:,.0f} over {100.0 * per_x / max(cap_bank, 1.0):g}% a market")
                if args.show and t + args.step * 60 > t_end + 1e-6 and rb5:
                    print(f"    5a markets with {rb5.get('min')}+ independent rebounds in 48 h (bids {rb5.get('bid_pct')}%, "
                          f"stock {rb5.get('market_pct')}%): {rb5.get('proven')}")
                rt5 = cc.get("rt")  # 10-03 item 5c: the round trips from the free cash above the floor, 10% a race
                if rt5 is not None:
                    new_rt = [i for i in intents if i.kind == "quote" and i.strategy.startswith("catcher:wall-r")]
                    nrt = sum(i.qty * cash_px(i.side, i.price) for i in new_rt)
                    if nrt > float(rt5.get("idle") or 0.0) + 50.0:
                        bad.append(f"RT new round-trip bids {nrt:,.0f} over the free cash above the floor "
                                   f"{float(rt5.get('idle') or 0.0):,.0f}")
                    if c.rt_race_pct:
                        by_race: dict[str, float] = defaultdict(float)
                        for i in new_rt:
                            m_ = states.get(i.market_id)
                            by_race[(m_.race_key if m_ is not None else None) or f"m:{i.market_id}"] += i.qty * cash_px(i.side, i.price)
                        for rk_, v in by_race.items():
                            stock_r = float((rt5.get("races") or {}).get(rk_) or 0.0)
                            if stock_r + v > cap_bank * c.rt_race_pct / 100.0 + 50.0:
                                bad.append(f"RT {rk_} round-trip stock {stock_r:,.0f} + new bids {v:,.0f} over "
                                           f"{c.rt_race_pct:g}% of bankroll")
                    mid5 = rt5.get("mid") or {}  # 10-04 phase 3: a mid-priced market's round trips <= its cap
                    if c.rt_mid_market_pct and mid5:
                        by_m: dict[str, float] = defaultdict(float)
                        for i in new_rt:
                            by_m[i.exchange_id] += i.qty * cash_px(i.side, i.price)
                        for ex_, v in by_m.items():
                            m_ = next((s_ for s_ in states.values() if s_.exchange_id == ex_), None)
                            if m_ is None or not eng.rt_mid(m_):
                                continue
                            stock_m = float((mid5.get("stock") or {}).get(ex_) or 0.0)
                            if stock_m + v > cap_bank * c.rt_mid_market_pct / 100.0 + 50.0:
                                bad.append(f"RT {ex_} mid-priced round-trip stock {stock_m:,.0f} + new bids {v:,.0f} over "
                                           f"{c.rt_mid_market_pct:g}% of bankroll")
                    if args.show and t + args.step * 60 > t_end + 1e-6:
                        print(f"    5c round trips: {json.dumps(rt5, default=str)[:400]}; new {len(new_rt)} ({nrt:,.0f})")
                        print("    5c round-trip entries: " + "; ".join(f"{i.exchange_id} {i.side} {i.qty:,} @ {i.price:.3f} (FV "
                                                                         f"{(i.fv or 0):.3f})" for i in new_rt))
                ev = cc.get("evidence") or {}  # 10-03 evening item 3: thin evidence -> the stock <= 5% of bankroll at cost
                ue = eng.__dict__.get("_cheap_used_ex") or {}
                for ex, n in (ev.get("thin") or {}).items():
                    room = max(0.0, float(ev.get("cap") or 0.0) - ue.get(ex, 0.0))
                    past_e = float((((eng.__dict__.get("_dump_hb") or {}).get("bids") or {}).get(ex) or {}).get("past_ranked") or 0.0)
                    if per_ex.get(ex, 0.0) - past_e > room + 25.0:  # (10-05 item 7: the extra of a dump-size bid is DS's)
                        bad.append(f"EV fast-book orders {ex} {per_ex[ex]:,.0f} over the evidence cap's room {room:,.0f} "
                                   f"({n} sweeps in {ev.get('hours')} h)")
                if args.show and t + args.step * 60 > t_end + 1e-6 and ev:
                    print(f"    EV thin-evidence markets with a fast-book level (< {ev.get('min')} sweeps in "
                          f"{ev.get('hours')} h, cap {ev.get('cap', 0):,.0f}): {ev.get('thin')}")
                if lim is not None and (newc > lim + 50.0 or kept + newc > 1.5 * lim + 50.0):  # (a kept order: <= 1.5x)
                    bad.append(f"I3 cheap-side bids resting {kept:,.0f} + new {newc:,.0f} over their limit {lim:,.0f}")
                for k, b in (cc.get("split") or {}).items():  # 10-03 morning item 2: each bucket on its own
                    ex_on = bool((cc.get("cheap_side") or {}).get("exempt"))  # (morning item 1: not trimmed under 30%)
                    nk = sum(i.qty * cash_px(i.side, i.price) for i in intents if i.kind == "quote"
                             and i.strategy.startswith(FAST) and i.fv is not None
                             and not (ex_on and i.strategy.startswith("catcher:wall-c") and not b["stop"])
                             and (k == "under") == ((i.side == "bid" and i.price < i.fv - 1e-9)
                                                    or (i.side == "ask" and i.price > i.fv + 1e-9)))
                    if b["stop"] and nk > 25.0:
                        bad.append(f"M2 new {k}-FV fast-book orders {nk:,.0f} while that cap is full ({b['used']:,.0f})")
                    elif b.get("limit") is not None and nk > b["limit"] + 50.0:
                        bad.append(f"M2 new {k}-FV fast-book orders {nk:,.0f} over the room left {b['limit']:,.0f}")
            elif cc["inventory_cost"] + kept + newc > max(cc["cap_total"], cc["inventory_cost"]) + 25.0:
                bad.append(f"I3 cheap-side stock {cc['inventory_cost']:,.0f} + resting {kept:,.0f} + new {newc:,.0f} "
                           f"over the cap {cc['cap_total']:,.0f}")
            totals["cheap_new_cash"] += int(newc)
        # 10-07 A43, rule DC9 (unwind.dead_cash_step_cash_cut_m): the gate's cash condition is open exactly while the
        # sizing's record (A20) holds a cheap-side bid or a ladder entry cut by free cash within cut_m minutes - read here
        # from the records each step leaves (the rule reads the last step's: it runs before the sizing)
        cc_ = (eng.__dict__.get("_dead_hb") or {}).get("cash_cond") or None
        fc_ = sorted(k_ for k_, r_ in (eng.__dict__.get("_bid_cuts") or {}).items() if (r_ or {}).get("by") == "free cash") \
            + sorted(k_ for k_, r_ in (eng.__dict__.get("_ladder_cuts") or {}).items() if (r_ or {}).get("by") == "free cash")
        cut_m_ = float(getattr(u, "dead_cash_step_cash_cut_m", 0.0) or 0.0)
        if cc_ is not None and cut_m_ > 0 and getattr(u, "dead_cash_on", False):
            if steps == 1:
                a43_last = eng._dead_state().get("cut_at")  # (the seeded state's)
            want_ = a43_last is not None and t - float(a43_last) <= cut_m_ * 60.0 + 1e-6
            totals["dead_cash_cut_unread" if cc_.get("open") is None else "dead_cash_cut_open" if cc_.get("open")
                   else "dead_cash_cut_shut"] += 1
            if cc_.get("open") is not None and bool(cc_.get("open")) != want_:
                bad.append(f"DC9 the cash condition is {'open' if cc_.get('open') else 'shut'} but the record's last cut by free "
                           f"cash is {'none' if a43_last is None else f'{(t - float(a43_last)) / 60.0:.0f} min old'} "
                           f"(the window {cut_m_:g} min)")
        if fc_:
            a43_last = t
            totals["cut_by_free_cash_steps"] += 1
        if args.dump and not in_chain:  # 10-06 12:2x (B): this step's intents, to compare two runs (10-10: not a chained loop's)
            with open(args.dump, "a", encoding="utf-8") as fh_d:
                bd_d = eng.__dict__.get("_band") or {}  # (10-06 18:3x A24: the band's figures of the step)
                fh_d.write(json.dumps({"t": t, "cash": cash, "adm": {k_: v_.get("held") for k_, v_ in
                                                                   (eng.__dict__.get("_adm") or {}).items()
                                                                   if isinstance(v_, dict)},
                                       "band": {k_: bd_d.get(k_) for k_ in ("cap_t", "used", "trim", "stop", "left",
                                                                            "pinned_out", "cheap_bid_ex", "ladder_left")},
                                       # (10-07 A43: the book's cash condition, the dead-cash markets' exits, the bids
                                       # free cash cut this step)
                                       "dc": {"cash_cond": cc_, "mk": {ex_: [h_.get("px"), h_.get("steps"), (h_.get("gate") or {}).get("open")]
                                                                     for ex_, h_ in ((eng.__dict__.get("_dead_hb") or {}).get("markets") or {}).items()}},
                                       "fc": fc_[:20], "n_fc": len(fc_),
                                       "intents": [[i.strategy, i.exchange_id, i.kind, i.side, i.price, i.qty,
                                                    sorted(i.cancel_order_ids or []), i.priority, (i.reason or "")[:160]]
                                                   for i in intents]},
                                      default=str) + "\n")
        dead_c = eng.__dict__.get("_dead_cash") or {}
        if getattr(u, "dead_cash_on", False):  # 10-06 12:2x orders (deploy 193): rule DC, the dead-cash rule
            dhb = (eng.__dict__.get("_dead_hb") or {}).get("markets") or {}
            other_fx = ({str(k_) for k_ in (u.fixed_exits or {})} | {str(k_) for k_ in (eng.__dict__.get("_dump_exit_lv") or {})}
                        | {str(k_) for k_ in (getattr(u, "ticket_markets", None) or {})})
            for ms in states.values():
                ex = ms.exchange_id
                its = [i for i in by.get(ms.market_id, []) if i.kind in ("quote", "take")]
                fxi = [i for i in its if i.strategy.startswith("unwind:fixed")]
                if ex not in dead_c:
                    if fxi and ex not in other_fx:
                        bad.append(f"DC3 {ex} {fxi[0].strategy} outside the dead-cash rule and every fixed exit")
                    continue
                yp = float(dead_c[ex][0][0])
                h = dhb.get(ex) or {}
                long_ = h.get("side") == "YES"
                q_ = [i for i in fxi if i.kind == "quote"]
                tk_ = [i for i in fxi if i.kind == "take"]
                o = ms.others
                if len(q_) > 1:
                    bad.append(f"DC1 {ex} {len(q_)} dead-cash exits resting (one wanted)")
                for i in q_ + tk_:
                    if not i.strategy.endswith(f"{yp:.3f}"):
                        bad.append(f"DC1 {ex} {i.strategy} not at the rule's price {yp:.3f}")
                    if i.kind == "take" and ((i.side == "ask" and i.price < yp - 1e-9) or (i.side == "bid" and i.price > yp + 1e-9)):
                        bad.append(f"DC1 {ex} a take at {i.price:.3f} worse than the rule's {yp:.3f}")
                    if i.kind == "quote" and o is not None and ((i.side == "ask" and o.best_bid is not None and i.price <= o.best_bid + 1e-9)
                                                                or (i.side == "bid" and o.best_ask is not None and i.price >= o.best_ask - 1e-9)):
                        bad.append(f"DC2 {ex} the exit {i.side} {i.price:.3f} crosses the book ({o.best_bid}/{o.best_ask})")
                gen_ = [i for i in its if not i.strategy.startswith("unwind:fixed") and (i.strategy or "").startswith(("unwind", "bank"))
                        and ((i.side == "ask") == long_)]
                if gen_:
                    bad.append(f"DC4 {ex} another close rests with the rule's: {sorted({i.strategy for i in gen_})}")
                totals["dead_cash_exits"] += len(q_)
                totals["dead_cash_takes"] += len(tk_)
                # 10-07 A36, rule DC8 (unwind.dead_cash_step_gate): a closed gate rests at cost + 1 tick with no step taken
                g_ = h.get("gate")
                if g_ is not None:
                    totals["dead_cash_gate_hold" if g_.get("open") is None else "dead_cash_gate_open" if g_.get("open")
                           else "dead_cash_gate_closed"] += 1  # (A43: hold - its cash condition not read yet)
                    if g_.get("open") is False and (abs(float(h.get("px") or 0.0) - float(g_.get("rest") or 0.0)) > 1e-9
                                               or int(h.get("steps") or 0) != 0):
                        bad.append(f"DC8 {ex} the gate is closed but the rule rests at {h.get('px')} after {h.get('steps')} "
                                   f"steps (cost + 1 tick {g_.get('rest')})")
                if h.get("by_tag"):
                    totals["dead_cash_by_tag"] += 1
                # 10-07 A33, rule DC6 (unwind.dead_cash_mid_in): where the rule holds the mid catcher's lots too, the mid
                # catcher rests no exit of its own; off, its stock stays aside and its exits stay
                mx_ = [i for i in its if i.kind == "quote" and (i.strategy or "").startswith("mid:x")]
                if getattr(u, "dead_cash_mid_in", False) and mx_:
                    bad.append(f"DC6 {ex} the mid catcher's exit planned where the dead-cash rule holds its lots: "
                               f"{sorted({i.strategy for i in mx_})[:3]}")
                if args.show and t + args.step * 60 > t_end + 1e-6:
                    bb_ = None if o is None else (o.best_bid if long_ else (None if o.best_ask is None else round(1 - o.best_ask, 3)))
                    if h.get("gate") is not None or h.get("by_tag"):
                        print(f"    DC {ex:>5} gate {h.get('gate')} by_tag {h.get('by_tag')}")
                    print(f"    DC {ex:>5} {h.get('side')} {h.get('shares', 0):>8,} cost {h.get('cost', 0):>9,.0f} "
                          f"({(h.get('cost') or 0) / max(1, h.get('shares') or 1):.4f}/sh) age {h.get('age_h')} h  rule px "
                          f"{h.get('px')} (start {h.get('px0')}, steps {h.get('steps')}, next in {h.get('next_step_in_m')} min"
                          f"{', hourly' if h.get('fast') else ''})  its best bid {bb_}  -> "
                          + ", ".join(f"{i.kind} {i.side} {i.qty:,} @ {i.price:.3f}" for i in tk_ + q_))
            # 10-07 A33, rule DC7 (unwind.dead_cash_dump_h): a dump market (its three exits a fill) is in the rule only past
            # dump_h hours since its last exit fill (with none, its oldest open lot's age) - off, never
            dh_ = float(getattr(u, "dead_cash_dump_h", 0.0) or 0.0)
            dtest_ = eng.dead_test(t)
            for ex_d in sorted(set(dead_c) & {str(k_) for k_ in (eng.__dict__.get("_dump_exit_lv") or {})}):
                sd_d = ((eng.__dict__.get("_dead_hb") or {}).get("markets") or {}).get(ex_d, {}).get("side")
                td_ = dtest_.get((ex_d, sd_d)) if sd_d else None
                ref_ = None if td_ is None else (td_["exit_h"] if td_["exit_h"] is not None else td_["age_h"])
                if dh_ <= 0 or ref_ is None or ref_ < dh_ - 1e-6:
                    bad.append(f"DC7 {ex_d} dump-size stock in the dead-cash rule "
                               + (f"{ref_:.1f} h after its last exit fill (under {dh_:g})" if dh_ > 0 and ref_ is not None
                                  else "with dead_cash_dump_h off"))
                else:
                    totals["dead_cash_dump_in"] += 1
            if args.show and t + args.step * 60 > t_end + 1e-6:
                lk_ = eng.__dict__.get("_locked_hb") or {}
                print(f"    DC locked cash: {lk_.get('n')} markets, {lk_.get('cost', 0):,.0f} at cost, {lk_.get('at_bid', 0):,.0f} at bid, "
                      f"{lk_.get('pct')}% of the bankroll at bid; by market: "
                      + ", ".join(f"{k_} {v_['side']} {v_['cost']:,.0f}" for k_, v_ in sorted(
                          (lk_.get("markets") or {}).items(), key=lambda kv: -kv[1]["cost"])))
                print(f"    DC cap {(eng.__dict__.get('_dead_hb') or {}).get('cap')}, hourly: {(eng.__dict__.get('_dead_hb') or {}).get('fast')}")
        if getattr(c, "fade_entries_off", False):
            fq = [i for i in intents if i.kind == "quote" and (i.strategy or "").startswith("catcher:wall-f")]
            if fq:
                bad.append(f"DC5 fade entries planned with fades off: {[(i.exchange_id, i.price) for i in fq][:5]}")
            totals["fade_cancels"] += sum(len(i.cancel_order_ids or []) for i in intents if i.strategy == "catcher:fade-off")
        if getattr(c, "floor_ladders_off", False):  # 10-06 12:2x orders (deploy 195): rule OFF
            offs = [i for i in intents if i.strategy in ("floor:off", "monster:off", "off:market")]
            newq = [i for i in intents if i.kind == "quote" and (i.strategy or "").startswith(("floor:", "monster:"))]
            if newq:
                bad.append(f"OFF new floor or ladder orders with them off: {[(i.strategy, i.exchange_id) for i in newq][:5]}")
            if len(offs) > max(0, int(c.off_cancel_per_loop)) or any(
                    i.kind != "cancel" or i.priority < 20
                    or (i.strategy != "off:market" and len(i.cancel_order_ids or []) != 1) for i in offs):
                bad.append(f"OFF {len(offs)} off-cancel writes (at most {c.off_cancel_per_loop}; singles one order each; idle)")
            for i in offs:  # (14:2x: a cancel-all only where every order of ours in the market is a floor bid or a level)
                if i.strategy != "off:market":
                    continue
                ms_o = states.get(i.market_id)
                mine_o = {od.order_id for od in (ms_o.open_orders if ms_o else []) if od.open}
                bad_o = [oid for oid in mine_o if not str((ms_o.quote_meta.get(oid).strategy if oid in ms_o.quote_meta else "")
                                                          or "").startswith(("floor:", "monster:"))]
                if bad_o or not (i.sizing or {}).get("cancel_market") or set(i.cancel_order_ids or []) != mine_o:
                    bad.append(f"OFF a cancel-all in {i.exchange_id} that would take other orders ({len(bad_o)}) or misses some")
            totals["off_cancel_writes"] += len(offs)
            totals["off_cancel_orders"] += sum(len(i.cancel_order_ids or []) for i in offs)
            if args.show and t + args.step * 60 > t_end + 1e-6:
                print(f"    OFF {eng.__dict__.get('_off_hb')}: " + ", ".join(f"{i.strategy} ex {i.exchange_id} {i.reason[-60:]}" for i in offs))
        used = eng.close_giveaway(t)
        if gv > max(0.0, eng.release_budget(t) - (used - gv)) + 1.0 and gv > 0:
            bad.append(f"A1 giveaway {gv:,.0f} over the hour's budget (used {used:,.0f})")
        print(f"{time.strftime('%H:%M', time.gmtime(t - 5 * 3600))} CT  cash {cash:>9,.0f}  bankroll {bankroll:>9,.0f}  "
              f"intents {len(intents):>3}  release takes {sum(1 for i in intents if i.strategy == 'unwind:release')}"
              f"  walls_full {eng.__dict__.get('_walls_full')}"
              + (f"  cheap {eng.__dict__.get('_cheap_cap')}" if c.cheap_flow else ""))
        if args.show and t + args.step * 60 > t_end + 1e-6:
            for i in sorted(intents, key=lambda i: (i.kind, i.strategy)):
                if i.kind == "take" or (i.kind == "quote" and i.strategy.startswith(("catcher", "unwind:cheap", "touch:"))):
                    ms = states.get(i.market_id)
                    print(f"    {i.strategy:<22} {i.kind:<5} ex {i.exchange_id:>5} {i.side} {i.qty:>7,} @ {i.price:.3f} "
                          f"FV {ms.fv.fv if ms else float('nan'):.3f}  held {ms.position if ms else 0:>9,.0f}  "
                          f"cancels {len(i.cancel_order_ids or [])}")
        if args.carry_hold and not in_chain:  # (20:2x item 2: the hold walls' writes this loop, then their book carried)
            hi_ = [i for i in intents if str(i.strategy or "").startswith("hold:")]
            n_c = sum(len(i.cancel_order_ids or []) for i in hi_)
            n_p = sum(1 for i in hi_ if i.kind == "quote" and i.price is not None and (i.qty or 0) > 0)
            fc_h = (eng.__dict__.get("_hold_hb") or {}).get("fc") or {}
            ch_h = fc_h.get("churn") or {}
            churn_rows.append((t, n_c, n_p, n_c + (n_p + 24) // 25, fc_h.get("line"), fc_h.get("k_others"),
                               ch_h.get("room"), ch_h.get("band"), list(ch_h.get("held") or []),
                               sorted({i.exchange_id for i in hi_ if i.kind == "quote"})))
            o2_, q2_ = chain_book(orders, qmeta, intents, steps, Order, QuoteMeta)
            carry = ([o for o in o2_ if str(getattr(q2_.get(o.order_id), "strategy", "") or "").startswith("hold:wall")],
                     {k_: m_ for k_, m_ in q2_.items() if str(m_.strategy or "").startswith("hold:wall")})
        bl_ = budget_loop(cfg, store, states, intents, t) if args.budget else None  # (14:3x item 3: what the budget sends)
        if bl_ is not None:
            bl_["_sent_its"] = [i for i in intents if i.intent_id in set(bl_["sent"])]
        if in_chain:  # 10-10 --chain: the loop's lines and book kept; after the last, the step's state put back
            ch_["loops"].append(bad)
            ch_["moves"].append(chain_moves(intents))
            if bl_ is not None and ch_.get("bw") is not None:  # (--budget: only what the executor sent)
                ch_["orders"], ch_["qmeta"] = chain_book_budget(ch_["orders"], ch_["qmeta"], intents, bl_, k_ch, Order,
                                                                QuoteMeta)
                ch_["bw"].append(bl_)
                ch_["bw_rest"].append(budget_rest(ch_["orders"], ch_["qmeta"], ch_["bw_keys"]))
                if not bl_["held"] and not ch_.get("must"):
                    chain_q = []  # (no backlog left: the budget's chain ends at this loop)
            else:
                ch_["orders"], ch_["qmeta"] = chain_book(ch_["orders"], ch_["qmeta"], intents, k_ch, Order, QuoteMeta)
            bad, totals = ch_["bad"], ch_["totals"]
            sys.stdout = ch_["stdout"]
            if not chain_q:
                if ch_.get("bw") is not None:
                    lines_, never_ = budget_lines(ch_["t0"], ch_["bw"], ch_["bw_rest"], ch_["bw_keys"])
                    bw_out.extend(lines_)
                    bw_n["steps"] += 1
                    bw_n["never"] += bool(never_)
                rep_, nv_ = chain_verdict(ch_["first"], ch_["loops"])
                ch_n.update(nv_)
                ch_n["steps"] += 1
                ch_out.append(f"{time.strftime('%H:%M', time.gmtime(ch_['t0'] - 5 * 3600))} CT ({len(ch_['loops']) + 1} loops): "
                              + chain_line(ch_["moves"]))
                ch_out += ["    " + r_ for r_ in rep_]
                print(f"    chain ({len(ch_['loops']) + 1} loops): " + "; ".join(
                    f"{k_} {v_}" for k_, v_ in sorted(nv_.items())) + " | " + chain_line(ch_["moves"]))
                if not chain_restore(eng, store, ch_["saved"]):
                    ch_out.append("    the scratch DB's savepoint did not hold (a commit inside the chain): its writes stay; "
                                  "chaining stopped here - the gate's lines after this step may differ from a run without "
                                  "--chain")
                    chain_n = 0
                a43_last = ch_["a43_last"]
                t, ch_ = ch_["t_next"], {}
        elif (chain_n > 1 and any(must_gone(b_) for b_ in bad[n0_:])) or (bl_ is not None and bl_["held"]):
            # 10-10 --chain: a "must be gone" line - chain on; 14:3x item 3 (--budget): the budget deferred some - chain on
            must_ = chain_n > 1 and any(must_gone(b_) for b_ in bad[n0_:])
            ch_ = {"t0": t, "td": td, "t_next": t + args.step * 60, "first": bad[n0_:], "loops": [],
                   "moves": [chain_moves(intents)], "bad": bad, "totals": totals, "a43_last": a43_last, "stdout": sys.stdout,
                   "orders0": orders, "saved": chain_save(eng, store), "must": must_}
            if bl_ is not None and bl_["held"]:  # (to 6 loops; without a "must be gone" line it ends at the first that defers none)
                ch_["bw_keys"] = budget_keys(bl_["held"], qmeta)
                ch_["orders"], ch_["qmeta"] = chain_book_budget(orders, qmeta, intents, bl_, 1, Order, QuoteMeta)
                ch_["bw"] = [bl_]
                ch_["bw_rest"] = [budget_rest(orders, qmeta, ch_["bw_keys"]),
                                  budget_rest(ch_["orders"], ch_["qmeta"], ch_["bw_keys"])]
                n_ch = max(chain_n, 2) if must_ else 6
            else:
                ch_["orders"], ch_["qmeta"] = chain_book(orders, qmeta, intents, 1, Order, QuoteMeta)
                n_ch = chain_n
            chain_q = [(k_, t + (k_ - 1) * args.chain_loop_s) for k_ in range(2, n_ch + 1)]
        else:
            t += args.step * 60
    print("intents over the replay:", dict(totals.most_common(20)))
    if args.carry_hold and churn_rows:  # 20:2x item 2: the hold walls' writes a loop, beside the gate
        w_ = [r_[3] for r_ in churn_rows]
        print(f"HOLD CHURN (--carry-hold, beside the gate): {len(churn_rows)} loops of {args.step * 60:.0f} s; the hold "
              f"walls' writes (a write a cancel, a batch of up to 25 placements): {sum(w_)} in all - {w_[0]} at the first loop "
              f"(its re-set), {sum(w_[1:])} after it in {sum(1 for x in w_[1:] if x)} loops, {max(w_[1:] or [0])} at most in "
              f"one; the churn line {cfg.catcher.dump_hold_churn_pct if hasattr(cfg.catcher, 'dump_hold_churn_pct') else '-'}%")
        for (t_, n_c, n_p, w__, ln_, k_, rm_, bd_, hd_, ex_) in churn_rows:
            if w__ or hd_:
                print(f"  {time.strftime('%H:%M:%S', time.gmtime(t_ - 5 * 3600))} writes {w__:>2} (cancels {n_c}, new {n_p}"
                      + (f": {', '.join(ex_)}" if ex_ else "") + ")"
                      + ("" if ln_ is None else f"; the line {float(ln_):,.0f}, the others x{k_}")
                      + ("" if rm_ is None else f"; the room {float(rm_):,.0f} (5% band {float(bd_ or 0):,.0f})")
                      + (f"; held {', '.join(hd_)}" if hd_ else ""))
    if args.budget:  # 14:3x item 3: the budget view, beside the gate
        print(f"BUDGET VIEW (--budget, beside the gate; the one-loop result below stays the gate): {bw_n['steps']} steps "
              f"over the write budget, chained loop by loop with only what was sent applied; {bw_n['never']} with a deferred "
              f"order no later loop sent (BW)")
        for r_ in bw_out[:300]:
            print("  " + r_)
    if chain_n > 1 or ch_n:  # 10-10 --chain: the chained view, beside the gate (which follows, as without --chain)
        print(f"CHAINED VIEW (--chain {args.chain}, beside the gate; the one-loop result below stays the gate): "
              f"{ch_n['steps']} steps chained; 'must be gone' lines {ch_n['gone'] + ch_n['still']}: {ch_n['gone']} gone "
              f"(pacing), {ch_n['still']} still there; {ch_n['added']} lines the later loops add")
        for r_ in ch_out[:200]:
            print("  " + r_)
    store.conn.close()
    if not args.keep:
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(path + suffix)
            except OSError:
                pass
    if bad:
        print(f"VIOLATIONS ({len(bad)}):")
        for b in bad[:40]:
            print("  " + b)
        return 1
    print(f"replay OK: {steps} snapshots over the last {args.minutes:.0f} min, no violation")
    return 0


if __name__ == "__main__":
    sys.exit(main())
