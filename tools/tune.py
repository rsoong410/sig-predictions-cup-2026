"""Overnight orders 10-03, Phase 6: the tuning loop - run every 2 hours; adjusts only inside the stated bounds.

  1. Ladders: a level (market x price) that filled and closed at a profit doubles its size, up to
     catcher.ladder_level_pct_max (2%) of bankroll (kv 'tune' 'lvpct', over the ladder state's). The cash reserve is
     fixed in config (catcher.reserve_pct, 5% from the 10-03 morning orders item 6): this loop no longer changes it.
  2. Queue priority: a market with 10+ round trips closed since queue priority went live (lots its queue-priority
     orders opened, now gone) whose realized per round trip there is not positive -> reverted (kv 'qp' revert).
  3. Fast book: free cash above the reserve never under 2% of bankroll in the last 2 hours (unused) and no sweep
     unfunded in them -> bids 8% -> 12% a market (kv 'tune' bid_market_pct). Not further.
  4. Flow takes: the engine applies their rule itself (the gate; off if negative after 15) - reported here.

Every change: a WARN 'tuning: ...' event (tools/alerts.py pushes it), a deploys.log line, the kv write (the engine
reads it within a minute; no restart). Without --apply nothing is written (a dry run prints what it would do).

    runuser -u sigcup -- .venv/bin/python tools/tune.py --apply --live-since EPOCH --qp-since EPOCH
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
CT = ZoneInfo("America/Chicago")


def kv(con, key: str) -> dict:
    r = con.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    try:
        v = json.loads(r[0]) if r and r[0] else {}
    except ValueError:
        v = {}
    return v if isinstance(v, dict) else {}


def ladder_trips(con, st: dict) -> list[dict]:
    """Each ladder level fill (kv 'ladder' 'filled') with the closes that followed it in that market (our fills on the
    other side by unwind orders, up to the fill's size): closed share, profit."""
    out = []
    for key, f in (st.get("filled") or {}).items():
        ex, lv = key.split(":", 1)
        sold = lv.startswith("a")  # a YES offer filled: we sold YES; a bid: we bought YES
        rows = con.execute("SELECT f.price, f.qty FROM own_fills f JOIN t_orders o ON o.order_id=f.order_id JOIN intents i "
                           "ON i.intent_id=o.intent_id WHERE f.exchange_id=? AND f.ts > ? AND f.side=? AND i.strategy LIKE "
                           "'unwind%' ORDER BY f.ts", (ex, float(f["ts"]), "buy" if sold else "sell")).fetchall()
        q, cash = 0.0, 0.0
        for px, qty in rows:
            take = min(float(qty), float(f["q"]) - q)
            if take <= 0:
                break
            q += take
            cash += take * float(px)
        avg = cash / q if q else None
        pnl = None if avg is None else ((float(f["px"]) - avg) if sold else (avg - float(f["px"]))) * q
        out.append({"key": key, "ex": ex, "level": lv, "fill_px": float(f["px"]), "q": float(f["q"]), "closed": q,
                    "close_px": avg, "pnl": pnl, "ts": float(f["ts"]),
                    "cash": float(f["q"]) * ((1.0 - float(f["px"])) if sold else float(f["px"]))})
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(ROOT / "data" / "sigcup.db"))
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--live-since", type=float, required=True, help="when the ladders went live (deploy 94)")
    ap.add_argument("--qp-since", type=float, required=True, help="when queue priority went live (deploy 96)")
    ap.add_argument("--log", default=str(ROOT / "data" / "reports" / "deploys.log"))
    a = ap.parse_args(argv)
    from sigcup import fastbook_report
    from sigcup.config import load_config
    from sigcup.db import Store

    cfg = load_config(str(ROOT / "config.toml"))
    c = cfg.catcher
    now = time.time()
    con = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True, timeout=30)
    hb = json.loads((con.execute("SELECT detail FROM heartbeats WHERE process='engine'").fetchone() or ["{}"])[0] or "{}")
    bank = float(hb.get("bankroll") or 0.0)
    tune = kv(con, "tune")
    lad = kv(con, "ladder")
    qp = kv(con, "qp")
    res_pct = float(c.reserve_pct)  # 10-03 morning item 6: fixed in config; this loop no longer changes it
    bid_pct = float(tune.get("bid_market_pct", c.cheap_bid_market_pct))
    changes: list[tuple[str, str, object]] = []  # (what, kv key, new value)
    lines: list[str] = []

    # 1. ladders: a level that filled and closed at a profit doubles (up to the max)
    trips = ladder_trips(con, lad)
    lvpct = dict(lad.get("lvpct") or {})
    lvpct.update(tune.get("lvpct") or {})  # (the engine reads the tuning loop's sizes from kv 'tune')
    doubled = set(tune.get("doubled") or [])
    for t in trips:
        tag = f"{t['key']}@{t['ts']:.0f}"
        done = t["closed"] >= 0.95 * t["q"]
        lines.append(f"ladder {t['key']}: filled {t['q']:,.0f} at {t['fill_px']:.3f}, closed {t['closed']:,.0f}"
                     + (f" at {t['close_px']:.3f}, {t['pnl']:+,.0f}" if t["pnl"] is not None else ""))
        if done and (t["pnl"] or 0) > 0 and tag not in doubled:
            cur = float(lvpct.get(t["key"], c.ladder_level_pct))
            new = min(c.ladder_level_pct_max, cur * 2.0)
            doubled.add(tag)
            if new > cur + 1e-9:
                lvpct[t["key"]] = new
                changes.append((f"ladder level {t['key']} filled and closed at a profit ({t['pnl']:+,.0f}): its size "
                                f"{cur:g}% -> {new:g}% of bankroll", "tune.lvpct", dict(lvpct)))
    lad_pnl = sum(t["pnl"] or 0.0 for t in trips if t["closed"] >= 0.95 * t["q"])
    lines.append(f"ladders: {len(trips)} level fills, {lad_pnl:+,.0f} closed; reserve fixed at {res_pct:g}% (item 6)")

    # 2. queue priority: revert a market whose realized per round trip is not positive over 10+ round trips
    rev = set(str(x) for x in (qp.get("revert") or []))
    trips_qp = defaultdict(int)
    for ex, n in con.execute("SELECT exchange_id, COUNT(*) FROM lot_ledger WHERE gone_at IS NOT NULL AND gone_at > ? AND "
                             "(origin LIKE 'catcher:wall-cq%' OR origin LIKE 'catcher:wall-rq%') GROUP BY exchange_id",
                             (a.qp_since,)):
        trips_qp[str(ex)] = int(n)
    for ex, n in sorted(trips_qp.items()):
        rz = con.execute("SELECT COALESCE(SUM(locked * qty), 0) FROM fill_edges WHERE exchange_id=? AND ts > ? AND locked "
                         "IS NOT NULL AND rule LIKE 'unwind:cheap%'", (ex, a.qp_since)).fetchone()[0]
        lines.append(f"queue priority {ex}: {n} round trips, realized {float(rz):+,.0f}")
        if n >= 10 and float(rz) / n <= 0 and ex not in rev:
            rev.add(ex)
            changes.append((f"queue priority off in {ex}: {n} round trips realized {float(rz) / n:+,.1f} a trip",
                            "qp.revert", sorted(rev)))

    # 3. fast book: unused free cash above the reserve for 2 h and no sweep unfunded -> bids 8% -> 12% a market
    lows = con.execute("SELECT MIN(cash), COUNT(*) FROM t_portfolio WHERE ts > ? AND cash IS NOT NULL",
                       (now - 7200.0,)).fetchone()
    lim = fastbook_report.limiter_table(con, now, 2.0, cfg)
    unfunded = sum(1 for ln in lim if re.match(r"\s+\d\d:\d\d\s+\S+\s+(dump|buy)\s.*\| funding", ln))
    idle = (float(lows[0]) - bank * res_pct / 100.0) if lows and lows[0] is not None else None
    lines.append(f"fast book: free cash above the reserve, 2 h low {idle:,.0f} ({lows[1]} snapshots); sweeps unfunded "
                 f"{unfunded}; bids {bid_pct:g}% a market" if idle is not None else "fast book: no cash snapshots")
    if (idle is not None and lows[1] >= 12 and idle >= bank * 0.02 and unfunded == 0 and abs(bid_pct - 8.0) < 1e-9
            and now - a.live_since >= 7200.0):
        changes.append((f"free cash above the reserve unused for 2 h (low {idle:,.0f}) and no sweep unfunded: fast-book "
                        f"bids 8% -> 12% a market", "tune.bid_market_pct", 12.0))

    # 5. 10-03 morning item 8: move bid budget toward the play with the higher 24 h score (P&L at bid per 1,000
    # cash-hours), 10% of bankroll a run, only between plays with 10+ closed round trips in the 24 h
    from sigcup import pnl_play

    try:
        sc = pnl_play.compute(con, now, 24.0)
    except Exception as e:  # noqa: BLE001 - no score: no move
        sc = {}
        lines.append(f"P&L by play: n/a ({type(e).__name__}: {e})")
    if sc:
        lines.append("P&L by play, 24 h: " + "; ".join(
            f"{p} {v['pnl']:+,.0f} ({v['per_1000h']:+,.1f} per 1k cash-h, {v['trips']} trips)"
            for p, v in sc.items() if v.get("cash_h") and v.get("per_1000h") is not None))
    elig = {p: sc[p] for p in ("cheap", "roundtrip") if sc.get(p) and sc[p]["trips"] >= 10
            and sc[p].get("per_1000h") is not None}
    if not c.rt_entries or c.rt_free_cash_pct > 0:  # 10-03 evening item 2: round trips take no new entries - all the
        # budget is the cheap side's (item 5c: the round trips are funded last, from the free cash over the floor)
        bud = tune.get("budget") or {}
        why = ("round trips take no new entries (evening item 2)" if not c.rt_entries else
               f"round trips are funded last from the free cash over {c.rt_free_cash_pct:g}% of bankroll (item 5c)")
        lines.append(f"bid budgets: no move - {why}; cheap "
                     f"{float(bud.get('cheap') or 0):g}%, roundtrip {float(bud.get('roundtrip') or 0):g}% of bankroll")
        if float(bud.get("roundtrip") or 0.0) > 1e-9:  # whatever is left with the round trips goes to the cheap side
            new = {"cheap": float(bud.get("cheap") or 0.0) + float(bud.get("roundtrip") or 0.0), "roundtrip": 0.0}
            changes.append((f"bid budget: the round trips' {float(bud['roundtrip']):g}% to the cheap side (evening item 2): "
                            f"cheap {new['cheap']:g}%, roundtrip 0%", "tune.budget", new))
    elif len(elig) == 2:
        hi, lo = sorted(elig, key=lambda p: elig[p]["per_1000h"], reverse=True)
        if elig[hi]["per_1000h"] > elig[lo]["per_1000h"] + 1e-9:
            budget = {str(k): float(v) for k, v in (tune.get("budget") or {}).items()}
            if not budget:  # the start: today's bids by play (engine heartbeat), to the nearest 10% of bankroll
                bp = (hb.get("cheap_cap") or {}).get("bids_by_play") or {}
                budget = {p: max(10.0, round(100.0 * float(bp.get(p) or 0.0) / max(bank, 1.0) / 10.0) * 10.0)
                          for p in ("cheap", "roundtrip")}
            if budget.get(lo, 0.0) >= 10.0 - 1e-9:
                budget[lo] = budget.get(lo, 0.0) - 10.0
                budget[hi] = budget.get(hi, 0.0) + 10.0
                changes.append((f"bid budget 10% of bankroll from {lo} ({elig[lo]['per_1000h']:+,.1f} per 1k cash-h, "
                                f"{elig[lo]['trips']} trips) to {hi} ({elig[hi]['per_1000h']:+,.1f}, {elig[hi]['trips']} "
                                f"trips): {lo} {budget[lo]:g}%, {hi} {budget[hi]:g}% of bankroll", "tune.budget", budget))
    else:
        trips = ", ".join(f"{p} {sc[p]['trips']}" for p in ("cheap", "roundtrip") if sc.get(p)) or "no plays"
        lines.append(f"bid budgets: no move ({trips} closed round trips in 24 h; both need 10+)")

    # 4. flow takes (the engine's own rule)
    fp = hb.get("flow_proof") or {}
    lines.append(f"flow takes: proven {fp.get('proven')}, off {fp.get('off')}, {fp.get('closed')} round trips closed, "
                 f"total {fp.get('total')}")
    con.close()

    stamp = datetime.now(CT).strftime("%Y-%m-%d %H:%M CT")
    print(f"tuning {stamp} (bankroll {bank:,.0f}; reserve {res_pct:g}%, bids {bid_pct:g}%)")
    for ln in lines:
        print("  " + ln)
    for what, _, _ in changes:
        print("  CHANGE: " + what)
    if not a.apply or not changes:
        if a.apply:
            print("  no change")
        return 0
    store = Store.open(a.db, process="tune")
    for what, key, val in changes:
        k, field = key.split(".", 1)
        cur = json.loads((store.one("SELECT value FROM kv WHERE key=?", (k,)) or {"value": "{}"})["value"] or "{}")
        cur[field] = val
        if k == "tune":
            cur["doubled"] = sorted(doubled)
        store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES(?, ?, ?)", (k, json.dumps(cur), now))
        store.log("WARN", f"tuning: {what}")
        with open(a.log, "a", encoding="utf-8") as fh:
            fh.write(f"{stamp} | tuning (overnight orders 10-03 Phase 6, tools/tune.py): {what} - kv {key} = "
                     f"{json.dumps(val) if not isinstance(val, dict) else 'updated'}\n")
    if doubled and not any(k.startswith("tune.") for _, k, _ in changes):
        cur = json.loads((store.one("SELECT value FROM kv WHERE key='tune'") or {"value": "{}"})["value"] or "{}")
        cur["doubled"] = sorted(doubled)
        store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('tune', ?, ?)", (json.dumps(cur), now))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
