"""Flags to raise at once (your 10-01 17:50 F13): orphans, duplicates, 429s, unfunded-order closures, and giant
sweeps in the wall markets that found no wall of ours (and why).

    python tools/flags.py            # one pass: new flags since the last pass -> table `flags`, printed
    python tools/flags.py --recent 6 # print the flags of the last 6 hours

Runs every 2 minutes on the VPS (deploy/sigcup-flags.timer). State (last pass, the open-orders snapshot) is in
the kv table. Reads: open orders (1-2) and fills (1-2 pages) per pass.
* orphan: the engine cancelled an open order it had no record of (events_log), or one is open now.
* duplicate: a catcher level had more than one order (intents reason).
* 429: rate-limit events in events_log.
* unfunded closure: an order of ours that was open at the last pass, is gone now, and was neither cancelled by
  us (t_orders.open = 0), nor expired, nor filled (fills): the platform closed it - in practice an order it could
  not fund (10-01: 'Insufficient available funds').
* missed sweep: a giant sweep (>= 20k of the sweeper's money) in a wall market whose side had no catcher order of
  ours at the last snapshot before it, with the free cash and positions at the time as the likely reason.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

DDL = """
CREATE TABLE IF NOT EXISTS flags (id INTEGER PRIMARY KEY, ts REAL, kind TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS order_snapshots (ts REAL, order_id TEXT, exchange_id TEXT, side TEXT, price REAL,
    qty REAL, strategy TEXT);
CREATE INDEX IF NOT EXISTS ix_osnap ON order_snapshots(ts);
"""
GIANT = 20_000.0


def kv_get(store, k, default=None):
    r = store.one("SELECT value FROM kv WHERE key=?", (k,))
    return json.loads(r["value"]) if r and r["value"] else default


def kv_set(store, k, v):
    store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES(?, ?, ?)", (k, json.dumps(v), time.time()))


def run_pass(cfg, store, client, now: float | None = None) -> list[tuple[str, str]]:
    from sigcup.flow import direction, sweeps
    from sigcup.timeutil import parse_iso

    now = time.time() if now is None else now
    store.conn.executescript(DDL)
    last = float(kv_get(store, "flags_last", now - 300))
    new: list[tuple[str, str]] = []
    # orphans, duplicates, 429s (logged by the engine / executor)
    for r in store.query("SELECT ts, msg, data FROM events_log WHERE ts > ? AND ts <= ? AND "
                         "(msg LIKE 'cancelled an open order with no record%' OR msg LIKE '%orphan%')", (last, now)):
        new.append(("orphan", f"{r['msg']} {r['data'] or ''}"[:240]))
    for r in store.query("SELECT exchange_id, strategy, COUNT(*) n FROM intents WHERE ts > ? AND ts <= ? AND "
                         "reason LIKE '%duplicate order%' GROUP BY exchange_id, strategy", (last, now)):
        new.append(("duplicate", f"ex {r['exchange_id']} {r['strategy']}: {r['n']} duplicate cancel(s)"))
    n429 = store.one("SELECT COUNT(*) c FROM events_log WHERE ts > ? AND ts <= ? AND (data LIKE '%\"RATE_LIMITED\"%' OR "
                     "data LIKE '%\"status\": 429%' OR msg LIKE '%HTTP 429%' OR msg LIKE '%429 RATE_LIMITED%')", (last, now))["c"]
    if n429:
        new.append(("429", f"{n429} rate-limit events since the last pass"))
    # unfunded closures: snapshot diff
    oo = client.open_orders()
    tags = {r["order_id"]: (r["strategy"], r["open"], r["expiration"]) for r in store.query(
        "SELECT o.order_id, i.strategy, o.open, o.expiration FROM t_orders o LEFT JOIN intents i ON i.intent_id=o.intent_id")}
    cur = {o.order_id: o for o in oo}
    prev = kv_get(store, "flags_open", {})
    vanished = [oid for oid in prev if oid not in cur]
    if vanished:
        filled = set()
        for f in client.fills(limit=200, max_pages=2):
            filled.add(str(f.get("orderId")))
        for oid in vanished:
            strat, still_open, exp = tags.get(oid, (None, None, None))
            exp = (prev[oid][4] if len(prev[oid]) > 4 else None) or exp  # the API's expirationDate (t_orders' is blank)
            at = parse_iso(exp) if exp else None
            if oid in filled or still_open == 0 or (at is not None and at.timestamp() <= now + 5):
                continue
            # 10-02: 8 of 17 "unfunded closures" were fills older than the fills page read above; the engine's own
            # fill record (fill_edges) has them: same exchange, side and price since the last pass
            pv = prev[oid]
            try:
                hit = store.one("SELECT 1 x FROM fill_edges WHERE exchange_id=? AND side=? AND ABS(price - ?) < 1e-6 "
                                "AND ts > ?", (str(pv[0]), "buy" if pv[1] == "bid" else "sell", float(pv[3] or -1),
                                               last - 300))
            except Exception:
                hit = None
            if hit:
                continue
            p = prev[oid]
            new.append(("unfunded closure", f"order {oid} ({strat or '?'}) ex {p[0]} {p[1]} {p[2]:,.0f} @ {p[3]} "
                                            f"closed by the platform without a fill, a cancel or an expiry"))
    kv_set(store, "flags_open", {o.order_id: [o.exchange_id, "bid" if o.is_yes_bid else "ask", o.quantity, o.yes_price,
                                              (o.raw or {}).get("expirationDate")] for o in oo})
    store.executemany("INSERT INTO order_snapshots(ts,order_id,exchange_id,side,price,qty,strategy) VALUES(?,?,?,?,?,?,?)",
                      [(now, o.order_id, o.exchange_id, "bid" if o.is_yes_bid else "ask", o.yes_price, o.quantity,
                        (tags.get(o.order_id) or (None,))[0]) for o in oo])
    store.execute("DELETE FROM order_snapshots WHERE ts < ?", (now - 2 * 86400,))
    # missed giant sweeps in the wall markets
    walls = {str(x) for x in cfg.catcher.wall_exchanges}
    by = defaultdict(list)
    for r in store.query("SELECT exchange_id, ts, price, size FROM t_trades WHERE ts > ? AND ts <= ? ORDER BY exchange_id, ts, trade_id",
                         (last - 5, now)):
        if r["exchange_id"] in walls:
            by[r["exchange_id"]].append((r["ts"], r["price"], float(r["size"])))
    for ex, prints in by.items():
        for run in sweeps(prints):
            d = direction(run)
            if d == 0 or run[0][0] <= last:
                continue
            money = sum((px if d > 0 else 1.0 - px) * q for _, px, q in run)
            if money < GIANT:
                continue
            fvr = store.one("SELECT fv FROM fv_log f JOIN t_markets m ON m.market_id=f.market_id WHERE m.exchange_id=? "
                            "AND f.ts <= ? ORDER BY f.ts DESC LIMIT 1", (ex, run[0][0]))
            floor = cfg.catcher.wall_floor_pts / 100.0
            if fvr and fvr["fv"] is not None:
                reach = max(x[1] for x in run) if d > 0 else min(x[1] for x in run)
                if (d > 0 and reach < fvr["fv"] + floor) or (d < 0 and reach > fvr["fv"] - floor):
                    continue  # it never reached a price where a wall of ours may stand (>= 5 pts through FV)
            side = "ask" if d > 0 else "bid"  # a buy sweep lifts offers: our offer (wall-a) catches it
            snap = store.one("SELECT MAX(ts) t FROM order_snapshots WHERE ts <= ?", (run[0][0],))["t"]
            had = snap is not None and store.one(
                "SELECT COUNT(*) c FROM order_snapshots WHERE ts=? AND exchange_id=? AND side=? AND strategy LIKE 'catcher%'",
                (snap, ex, side))["c"] > 0
            if had:
                continue
            cash = store.one("SELECT cash FROM t_portfolio WHERE ts <= ? ORDER BY ts DESC LIMIT 1", (run[0][0],))
            why = f"free cash then {cash['cash']:,.0f}" if cash and cash["cash"] is not None else "free cash unknown"
            paused = store.one("SELECT pause_reason FROM daily WHERE paused=1 AND mode='live' ORDER BY day DESC LIMIT 1")
            if paused:
                why = f"TRADING PAUSED ({paused['pause_reason']}); {why}"
            new.append(("missed sweep", f"ex {ex} {'BUY' if d > 0 else 'SELL'} {sum(x[2] for x in run):,.0f} sh "
                                        f"{run[0][1]:.3f}->{run[-1][1]:.3f} (sweeper's money {money:,.0f}): no catcher "
                                        f"{side} of ours resting; {why}"))
    store.executemany("INSERT INTO flags(ts, kind, detail) VALUES(?,?,?)", [(now, k, d) for k, d in new])
    kv_set(store, "flags_last", now)
    return new


def main() -> int:
    from sigcup.app import App
    from sigcup.config import load_config

    ap = argparse.ArgumentParser()
    ap.add_argument("--recent", type=float, default=None, help="print the flags of the last N hours instead")
    args = ap.parse_args()
    cfg = load_config()
    app = App.build(cfg, "tools")
    if args.recent is not None:
        app.store.conn.executescript(DDL)
        for r in app.store.query("SELECT id, ts, kind, detail FROM flags WHERE ts > ? ORDER BY id", (time.time() - args.recent * 3600,)):
            print(f"#{r['id']} {time.strftime('%H:%M', time.gmtime(r['ts'] - 5 * 3600))} CT  {r['kind']}: {r['detail']}")
        return 0
    for k, d in run_pass(cfg, app.store, app.tournament()):
        print(f"FLAG {k}: {d}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
