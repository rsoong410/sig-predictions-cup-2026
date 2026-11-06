"""10-03 night orders items 7 and 9: the digest's and the report's new sections (read-only).

  a. The ladder: its buys and sells per hour (its own fills: entries touch:e*, exits touch:x*), the stock it holds and its
     age, realized, and the item 5 score (the engine's heartbeat: realized + open stock at bid for our size - its cost).
  b. Rhode Island Governor R (1074): cost, value at bid for our size, the play that opened it, its exit now, and the item 8
     bank sale there.
  c. Per news trigger (item 6): the move, the takes, the exits, realized.
  9. SIG's account value reconciled to the cent: cash + each position at SIG's price (the positions read with it).
"""
from __future__ import annotations

import json
import time
from collections import defaultdict
from datetime import datetime
from zoneinfo import ZoneInfo

CT = ZoneInfo("America/Chicago")


def _ct(t: float, fmt: str = "%H:%M") -> str:
    return datetime.fromtimestamp(t, CT).strftime(fmt)


def _hb(con) -> dict:
    r = con.execute("SELECT detail FROM heartbeats WHERE process='engine'").fetchone()
    try:
        return json.loads(r[0] or "{}") if r else {}
    except ValueError:
        return {}


def ladder(con, now: float) -> list[str]:
    hb = _hb(con)
    tl = hb.get("touch") or {}
    since = None
    try:
        from .config import load_config
        from .timeutil import parse_iso

        t0 = parse_iso(load_config().catcher.touch_since or "")
        since = t0.timestamp() if t0 else None
    except Exception:  # noqa: BLE001
        since = None
    since = since or now - 86400.0
    per_h: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0, 0.0])  # entry sh, entry cash, exit sh, exit cash
    lots: dict[tuple[str, str], list[list[float]]] = defaultdict(list)
    for ts, ex, px, q, rule in con.execute("SELECT ts, exchange_id, price, qty, rule FROM fill_edges WHERE ts >= ? AND (rule "
                                           "LIKE 'touch:e%' OR rule LIKE 'touch:x%') ORDER BY ts", (since,)):
        tag = (str(rule).split(":") + ["", ""])[1][:2]
        if len(tag) < 2:
            continue
        yes_c = (tag[1] == "b") if tag[0] == "e" else (tag[1] == "a")
        cpx = float(px) if yes_c else 1.0 - float(px)
        h = _ct(float(ts), "%m-%d %H:00")
        k = (str(ex), "YES" if yes_c else "NO")
        if tag[0] == "e":
            per_h[h][0] += float(q or 0)
            per_h[h][1] += float(q or 0) * cpx
            lots[k].append([float(ts), float(q or 0), cpx])
        else:
            per_h[h][2] += float(q or 0)
            per_h[h][3] += float(q or 0) * cpx
            left = float(q or 0)
            for lot in lots[k]:
                if left <= 1e-9:
                    break
                tk = min(lot[1], left)
                lot[1] -= tk
                left -= tk
    out = [f"N7a. The ladder since {_ct(since, '%m-%d %H:%M')} CT: buys (entries) vs sells (exits) per hour, its own fills",
           f"   {'hour (CT)':<12} {'bought':>9} {'cash':>8} {'sold':>9} {'cash':>8}"]
    for h in sorted(per_h):
        b = per_h[h]
        out.append(f"   {h[6:]:<12} {b[0]:>9,.0f} {b[1]:>8,.0f} {b[2]:>9,.0f} {b[3]:>8,.0f}")
    ages = [(now - x[0]) / 3600.0 for ls in lots.values() for x in ls if x[1] > 1e-9]
    qs = [x[1] for ls in lots.values() for x in ls if x[1] > 1e-9]
    wavg = (sum(a * q for a, q in zip(ages, qs)) / sum(qs)) if qs else 0.0
    out.append(f"   stock held (the engine's book, capped at the shares held): {tl.get('stock_cost', 0) or 0:,.0f} at cost, "
               f"{tl.get('stock_val', 0) or 0:,.0f} at bid for our size; its age: oldest {max(ages) if ages else 0:.1f} h, "
               f"size-weighted {wavg:.1f} h (own fills before other closes)")
    out.append(f"   realized {tl.get('realized', 0) or 0:+,.0f}; item 5 score {tl.get('score', 0) or 0:+,.0f} (realized + open stock at "
               f"bid for our size - its cost); bids {'OFF: ' + str(tl.get('why')) if tl.get('bids_off') else 'on'}; "
               f"{'LADDER OFF: ' + str(tl.get('why')) if tl.get('off') else 'not tripped'}; entries kept in "
               f"{tl.get('allowed')} of {tl.get('of')} markets (loop {tl.get('loop_ema')} s)")
    return out


def ri_gov(con, now: float) -> list[str]:
    from .evening_report import positions

    rows = positions(con, now)
    row = next((ln for ln in rows if ln.strip().startswith("1074 ")), None)
    out = ["N7b. Rhode Island Governor R (1074):", rows[1] if len(rows) > 1 else ""]
    out.append(row or "   1074: no position now")
    try:
        r = con.execute("SELECT value FROM kv WHERE key='bank_gains'").fetchone()
        bg = (json.loads(r[0]) if r and r[0] else {}).get("1074")
    except Exception:  # noqa: BLE001
        bg = None
    if bg:
        out.append(f"   bank gains (item 8): {float(bg.get('sold') or 0):,.0f} YES sold for {float(bg.get('cash') or 0):,.0f} "
                   f"(cost {float(bg.get('cost') or 0):.4f}), last at {_ct(float(bg.get('at') or 0))} CT; its entry bid then "
                   "rests where the dumps reach")
    return out


def news(con, now: float) -> list[str]:
    evs = con.execute("SELECT ts, msg, data FROM events_log WHERE msg LIKE 'news: %' ORDER BY ts").fetchall()
    out = [f"N7c. News triggers (item 6): {len(evs)}"]
    if not evs:
        return out + ["   none yet"]
    for ts, msg, data in evs:
        try:
            d = json.loads(data or "{}")
        except ValueError:
            d = {}
        ex = str(d.get("exchange") or "")
        fills = con.execute("SELECT rule, side, price, qty FROM fill_edges WHERE exchange_id=? AND ts >= ? AND rule LIKE 'news:%'",
                            (ex, float(ts))).fetchall()
        tk = [f for f in fills if str(f[0]).startswith("news:take")]
        xs = [f for f in fills if not str(f[0]).startswith("news:take")]
        tq = sum(float(f[3] or 0) for f in tk)
        tc = sum(float(f[3] or 0) * (float(f[2]) if f[1] == "buy" else 1.0 - float(f[2])) for f in tk)
        xq = sum(float(f[3] or 0) for f in xs)
        xc = sum(float(f[3] or 0) * (float(f[2]) if f[1] == "sell" else 1.0 - float(f[2])) for f in xs)
        rz = (xc - tc * (xq / tq)) if tq and xq else 0.0
        out.append(f"   {_ct(float(ts), '%m-%d %H:%M')} {msg[6:120]} | takes {tq:,.0f} sh for {tc:,.0f} | exits {xq:,.0f} sh for "
                   f"{xc:,.0f} | realized {rz:+,.0f}")
    return out


def sig_reconcile(con) -> list[str]:
    """Night item 9: SIG's account value to the cent - its cash plus each position at SIG's price (the positions read
    nearest that portfolio read): marketValue = shares x the price of the side held."""
    p = con.execute("SELECT ts, cash, account_value, holdings_value, raw FROM t_portfolio WHERE account_value IS NOT NULL "
                    "ORDER BY ts DESC LIMIT 1").fetchone()
    if p is None:
        return ["N9. SIG's account value: no portfolio read"]
    pts = con.execute("SELECT ts FROM t_positions ORDER BY ABS(ts - ?) LIMIT 1", (float(p[0]),)).fetchone()
    tot_mv = tot_px = 0.0
    n = 0
    for ex, q, raw in con.execute("SELECT exchange_id, quantity, raw FROM t_positions WHERE ts=?", (pts[0],)) if pts else []:
        try:
            d = json.loads(raw or "{}")
        except ValueError:
            continue
        q = float(q or 0.0)
        cp = float(d.get("currentPrice") or 0.0)
        tot_mv += float(d.get("marketValue") or 0.0)
        tot_px += abs(q) * (cp if q > 0 else 1.0 - cp)
        n += 1
    cash, av, hv = float(p[1] or 0.0), float(p[2]), float(p[3] or 0.0)
    return [f"N9. SIG's account value {av:,.2f} at {_ct(float(p[0]), '%m-%d %H:%M:%S')} CT = cash {cash:,.2f} + holdings "
            f"{hv:,.2f} (SIG's own sum; difference {av - cash - hv:+,.2f}); the {n} positions read at "
            f"{_ct(float(pts[0]), '%H:%M:%S') if pts else 'n/a'} at SIG's prices: market values {tot_mv:,.2f}, shares x price "
            f"{tot_px:,.2f} -> cash + them {cash + tot_mv:,.2f} ({cash + tot_mv - av:+,.2f} vs SIG)"]


def ladder_markets(con, now: float) -> list[str]:
    """10-03 late decision item 4a: the ladder per market - buys, sells and the ratio over the test's 2 h and since its
    start, its stock and age, its own-size score, and the markets the per-market test has paused (kv 'touch_mkt')."""
    tl = _hb(con).get("touch") or {}
    mk = tl.get("mkt") or {}
    try:
        r = con.execute("SELECT value FROM kv WHERE key='touch_mkt'").fetchone()
        tm = json.loads(r[0]) if r and r[0] else {}
    except Exception:  # noqa: BLE001
        tm = {}
    paused = {ex for ex, s in tm.items() if float((s or {}).get("until") or 0.0) > now}
    out = [f"L4a. The ladder per market (own-size score {tl.get('score', 0) or 0:+,.0f}; the whole-position reading "
           f"{tl.get('score_pos', 0) or 0:+,.0f}; paused by the per-market test: {', '.join(sorted(paused)) or 'none'})",
           f"   {'market':<7} {'2h buys':>9} {'2h sells':>9} {'ratio':>6} {'buys':>9} {'sells':>9} {'stock':>9} {'cost':>7} "
           f"{'age h':>6} {'own value':>9} {'score':>7}  test"]
    for ex, v in sorted(mk.items(), key=lambda kv: -float(kv[1][5] or 0)):
        bw, sw, ba, sa, stk, cost, oldest, val, sc = v
        ratio = f"{sw / bw:.0%}" if bw else "-"
        age = f"{(now - float(oldest)) / 3600:.1f}" if oldest else "-"
        s = tm.get(ex) or {}
        test = (f"paused to {_ct(float(s['until']))}" if ex in paused else "on")
        out.append(f"   {ex:<7} {bw:>9,} {sw:>9,} {ratio:>6} {ba:>9,} {sa:>9,} {stk:>9,} {cost:>7,.0f} {age:>6} {val:>9,.0f} "
                   f"{sc:>+7,.0f}  {test}")
    if not mk:
        out.append("   (no ladder figures in the heartbeat yet)")
    try:  # (10-04 quick check item 3: the loop governor's word goes to the digest only, not the phone)
        g = con.execute("SELECT ts, msg FROM events_log WHERE msg LIKE 'touch ladder: the engine loop averages%' AND ts > ? "
                        "ORDER BY ts DESC LIMIT 1", (now - 7200,)).fetchone()
        n = con.execute("SELECT COUNT(*) FROM events_log WHERE msg LIKE 'touch ladder: the engine loop averages%' AND ts > ?",
                        (now - 7200,)).fetchone()[0]
        if g:
            out.append(f"   loop governor ({n} changes in 2 h), the latest at {_ct(float(g[0]))}: {str(g[1])[14:150]}")
    except Exception:  # noqa: BLE001
        pass
    return out


def bought_since(con, now: float, since: float | None = None) -> list[str]:
    """10-04 quick check item 4: the stock bought since 10-03 22:45 CT, by play (the lot ledger's lots opened since, by
    their origin): shares and cost at entry, and the part still held at cost and at bid for our size (each market's
    whole position walked down the others' resting book, per share, as the headline values it)."""
    from . import pnl_play, scoreboard

    t0 = since if since is not None else datetime(2026, 10, 3, 22, 45, tzinfo=CT).timestamp()
    try:
        lots = con.execute("SELECT exchange_id, side, entry, q_first, q_now, origin FROM lot_ledger WHERE opened_at >= ?",
                           (t0,)).fetchall()
    except Exception:  # noqa: BLE001 - no lot ledger yet
        return [f"Q4. Stock bought since {_ct(t0, '%m-%d %H:%M')} CT by play: no lot ledger"]
    exs = {str(r[0]) for r in lots}
    books = scoreboard.others_books(con, exs) if exs else {}
    ps = con.execute("SELECT MAX(ts) FROM t_positions").fetchone()[0]
    pos = {str(e): float(q or 0.0) for e, q in con.execute("SELECT exchange_id, quantity FROM t_positions WHERE ts=?",
                                                          (ps,))} if ps else {}
    per = {}
    for ex in exs:
        q = pos.get(ex, 0.0)
        b, a = books.get(ex, ([], []))
        per[ex] = scoreboard.walk_value(q, b, a) / abs(q) if abs(q) > 1e-9 else 0.0
    agg = defaultdict(lambda: [0.0, 0.0, 0.0, 0.0, 0.0, 0])
    for ex, side, entry, qf, qn, origin in lots:
        ex, entry, qf, qn = str(ex), float(entry or 0.0), float(qf or 0.0), float(qn or 0.0)
        a = agg[pnl_play._play(origin)]
        a[0] += qf
        a[1] += qf * entry
        a[2] += qn
        a[3] += qn * entry
        q = pos.get(ex, 0.0)
        a[4] += qn * (per.get(ex, 0.0) if ((q > 0 and side == "YES") or (q < 0 and side == "NO")) else 0.0)
        a[5] += 1
    out = [f"Q4. Stock bought since {_ct(t0, '%m-%d %H:%M')} CT by play: bought (shares, at cost); still held (shares, at cost, "
           f"at bid for our size)"]
    tot = [0.0] * 5
    for p, a in sorted(agg.items(), key=lambda kv: -kv[1][1]):
        out.append(f"   {pnl_play.NAMES.get(p, p):<24} {a[5]:>4} lots  bought {a[0]:>10,.0f} for {a[1]:>9,.0f}  held {a[2]:>10,.0f}: "
                   f"cost {a[3]:>9,.0f}, at bid for our size {a[4]:>9,.0f} ({a[4] - a[3]:+,.0f})")
        for k in range(5):
            tot[k] += a[k]
    out.append(f"   {'all':<24}       bought {tot[0]:>10,.0f} for {tot[1]:>9,.0f}  held {tot[2]:>10,.0f}: cost {tot[3]:>9,.0f}, "
               f"at bid for our size {tot[4]:>9,.0f} ({tot[4] - tot[3]:+,.0f})")
    return out


def hourly(con, now: float, hours: int = 12) -> list[str]:
    """10-03 late decision item 4b / item 5d: free cash each hour (the portfolio read at the hour's end), what the cheap
    side (catcher:wall-c*) and the ladder (touch:e*) had resting then (cash of their resting orders: YES bids at their price,
    YES offers at 1 - it), and what each play earned per 1,000 of cash per hour over that hour (pnl_play)."""
    from . import pnl_play

    out = [f"L4b. Each hour: free cash, what rested (cash), and each play's P&L per 1,000 of cash per hour (pnl_play)",
           f"   {'hour (CT)':<11} {'free cash':>10} {'cheap rest':>11} {'ladder rest':>12} {'rt rest':>8}  "
           + " ".join(f"{p:>9}" for p in pnl_play.PLAYS)]
    end = now - (now % 3600.0)
    for k in range(hours, 0, -1):
        t1 = end - (k - 1) * 3600.0
        r = con.execute("SELECT cash FROM t_portfolio WHERE ts <= ? AND cash IS NOT NULL ORDER BY ts DESC LIMIT 1", (t1,)).fetchone()
        s = con.execute("SELECT MAX(ts) FROM order_snapshots WHERE ts <= ? AND ts > ?", (t1, t1 - 900)).fetchone()[0]
        cheap = ladder_ = rt = 0.0
        if s:
            for side, px, q, st in con.execute("SELECT side, price, qty, strategy FROM order_snapshots WHERE ts=?", (s,)):
                if px is None:
                    continue
                cash = float(q or 0) * (float(px) if side == "bid" else 1.0 - float(px))
                if str(st or "").startswith("catcher:wall-c"):
                    cheap += cash
                elif str(st or "").startswith("touch:e"):
                    ladder_ += cash
                elif str(st or "").startswith("catcher:wall-r"):  # (item 5c: the round trips' entries)
                    rt += cash
        try:
            sc = pnl_play.compute(con, t1, 1.0)
        except Exception:  # noqa: BLE001
            sc = {}
        cells = " ".join(f"{(sc.get(p) or {}).get('per_1000h'):>+9.1f}" if (sc.get(p) or {}).get("per_1000h") is not None
                         else f"{'-':>9}" for p in pnl_play.PLAYS)
        out.append(f"   {_ct(t1 - 3600, '%m-%d %H')}-{_ct(t1, '%H')} {(float(r[0]) if r else 0):>10,.0f} {cheap:>11,.0f} "
                   f"{ladder_:>12,.0f} {rt:>8,.0f}  {cells}")
    return out


def idle_cash(con, now: float) -> list[str]:
    """10-03 item 5: the order idle cash is put to work in - 5a the markets raised for 5+ independent rebounds in 48 h
    (bids 12%, held stock 20%; both counts: one exit sweep confirming one entry sweep, and the formula's own), 5c the
    round trips' gate (free cash over 25% of bankroll), the cash over the floor and their bids (engine heartbeat)."""
    cc = _hb(con).get("cheap_cap") or {}
    rb, rt = cc.get("rebounds") or {}, cc.get("rt") or {}
    out = ["I5. Idle cash at work (item 5): the cheap side first, the ladder second, the round trips last"]
    if rb:
        cnt = rb.get("counts") or {}
        out.append(f"   5a raised (bids {rb.get('bid_pct')}%, held {rb.get('market_pct')}% a market; {rb.get('min')}+ "
                   f"{'independent (one exit sweep, one entry)' if rb.get('one_to_one', True) else 'formula-count'} "
                   f"rebounds in 48 h): {', '.join(f'{ex} ({n})' for ex, n in sorted((rb.get('proven') or {}).items())) or 'none'}")
        if cnt:
            out.append("   rebound counts (independent / the formula's): " + ", ".join(
                f"{ex} {v[0]}/{v[1]}" for ex, v in sorted(cnt.items(), key=lambda kv: -kv[1][0])))
    else:
        out.append("   5a off")
    if rt:
        out.append(f"   5c round trips {'ON' if rt.get('on') else 'off'}: free cash {float(rt.get('cash') or 0):,.0f} vs the floor "
                   f"{float(rt.get('floor') or 0):,.0f}; {float(rt.get('idle') or 0):,.0f} over it; their new bids "
                   f"{float(rt.get('bids') or 0):,.0f}; {rt.get('race_pct')}% of bankroll a race; their stock by race "
                   + (", ".join(f"{k} {float(v):,.0f}" for k, v in sorted((rt.get('races') or {}).items())) or "none"))
    else:
        out.append("   5c off (round trips take no new entries)")
    return out


def morning_line(con, now: float | None = None) -> str:
    """10-03 night decision item 3: one line for the 07:28 report and the 07:30 push - the cheap side's own stock at cost
    as a share of bankroll (the bankroll the caps use: the Kalshi line), the whole fast book with the round trips' stock
    beside it, the Kalshi worst case, and what the bank-gains rule realized overnight (its closes' profit over the
    position's cost, fill_edges unwind:cheap-bank, since 18:00 CT the evening before)."""
    from datetime import timedelta

    now = time.time() if now is None else now
    d = _hb(con)
    cc = d.get("cheap_cap") or {}
    cs = cc.get("cheap_side") or {}
    bank = d.get("bankroll")

    def pct(v):
        return f"{100.0 * float(v) / float(bank):.1f}%" if (v is not None and bank) else "n/a"

    t_ct = datetime.fromtimestamp(now, CT)
    start = t_ct.replace(hour=18, minute=0, second=0, microsecond=0)
    if start > t_ct:
        start -= timedelta(days=1)
    try:
        rows = con.execute("SELECT exchange_id, SUM(locked * qty) s FROM fill_edges WHERE rule LIKE 'unwind:cheap-bank%' "
                           "AND locked IS NOT NULL AND ts > ? AND ts <= ? GROUP BY exchange_id ORDER BY MIN(ts)",
                           (start.timestamp(), now)).fetchall()
        tot = sum(float(r[1] or 0.0) for r in rows)
        bank_g = (f"{tot:+,.0f}" + (f" ({', '.join(f'{r[0]} {float(r[1] or 0.0):+,.0f}' for r in rows)})" if rows else
                                    " (no sale)"))
    except Exception as e:  # noqa: BLE001 - the line goes out anyway
        bank_g = f"n/a ({type(e).__name__})"
    used, fast = cs.get("used"), cc.get("inventory_cost")
    return (f"Cheap-side stock at cost {float(used):,.0f} = {pct(used)} of bankroll" if used is not None else
            "Cheap-side stock at cost n/a") + (
        f" (with the round trips' stock, the fast book {float(fast):,.0f} = {pct(fast)})" if fast is not None else "") + (
        f" | Kalshi worst case {float(bank):,.0f}" if bank else " | Kalshi worst case n/a") + (
        f" | Bank gains realized since {start:%m-%d %H:%M} CT: {bank_g}")


def sections(con, now: float | None = None) -> list[str]:
    now = time.time() if now is None else now
    out = ["NIGHT ORDERS ITEMS 7 AND 9, LATE DECISION ITEM 4 AND ITEM 5 (10-03)"]
    for fn in (lambda: sig_reconcile(con), lambda: ladder(con, now), lambda: ladder_markets(con, now),
               lambda: hourly(con, now), lambda: idle_cash(con, now), lambda: bought_since(con, now),
               lambda: ri_gov(con, now), lambda: news(con, now)):
        try:
            out += fn()
        except Exception as e:  # noqa: BLE001 - one section must not lose the others
            out.append(f"   (section failed: {type(e).__name__}: {e})")
    return out
