"""Backfill the trade tape from REST while the realtime feed is paused (the owner's 10-02 item 9).

    python tools/tape_backfill.py [--max-reads 30] [--hours 24] [--markets 40]

Gaps of 20+ minutes in t_trades over the last --hours are filled per market from GET /exchanges/{id}/trades
(from/to, 200 per page), the most-swept markets first (data/wall_fit.json, sweeps on record). Reads stay inside half
the documented read limit IN TOTAL: before every request, all our processes' tournament reads in the last 60 s
(raw.db, api_raw) must be under 50 minus a margin, else the run stops; the client's own limiter (process "tools")
applies on top, and the run stops at --max-reads or at the first 429 / 5xx. It never polls harder than that - the
platform is under load. Trades go into t_trades with the REST trade ids (the realtime feed uses the same ids).
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

HALF_LIMIT = 50  # the documented limit is 100 reads a minute per key
MARGIN = 6


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def gaps(con, now: float, hours: float) -> list[tuple[float, float]]:
    """Global gaps of 20+ min in the tape over the window (10-min buckets), the open one up to now."""
    rows = con.execute("SELECT CAST(ts / 600 AS INTEGER) b, MIN(ts) lo, MAX(ts) hi FROM t_trades WHERE ts > ? "
                       "GROUP BY b ORDER BY b", (now - hours * 3600,)).fetchall()
    out = []
    prev_hi = None
    for b, lo, hi in rows:
        if prev_hi is not None and lo - prev_hi >= 1200:
            out.append((prev_hi, lo))
        prev_hi = hi
    if prev_hi is not None and now - prev_hi >= 1200:
        out.append((prev_hi, now))
    return out


def reads_last_minute(raw_path: str) -> int:
    try:
        r = sqlite3.connect(f"file:{raw_path}?mode=ro", uri=True)
        n = r.execute("SELECT COUNT(*) FROM api_raw WHERE ts > ? AND service != 'kalshi' AND method IN ('GET', 'HEAD')",
                      (time.time() - 60,)).fetchone()[0]
        r.close()
        return int(n)
    except Exception:
        return HALF_LIMIT  # unknown: assume busy (no read)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-reads", type=int, default=30)
    ap.add_argument("--hours", type=float, default=24.0)
    ap.add_argument("--markets", type=int, default=40)
    args = ap.parse_args()
    from sigcup.app import App
    from sigcup.config import load_config
    from sigcup.timeutil import parse_iso
    from sigcup.tournament.client import ApiError

    cfg = load_config()
    app = App.build(cfg, "tools")
    store = app.store
    client = app.tournament()
    raw_path = str(Path(cfg.general.db_path).with_name("raw.db"))
    now = time.time()
    gs = gaps(store.conn, now, args.hours)
    if not gs:
        print("tape backfill: no gap of 20+ min in the last %g h" % args.hours)
        return 0
    try:
        fit = json.loads(cfg.path(cfg.catcher.wall_fit_file or "data/wall_fit.json").read_text(encoding="utf-8"))["markets"]
    except Exception:
        fit = {}
    rank = sorted(fit, key=lambda ex: -sum(int((fit[ex].get(s) or {}).get("n") or 0) for s in ("bid", "ask")))
    mids = {r["exchange_id"]: r["market_id"] for r in store.query("SELECT exchange_id, market_id FROM t_markets")}
    done = {}
    row = store.one("SELECT value FROM kv WHERE key='tape_backfill_done'")
    if row and row["value"]:
        done = json.loads(row["value"])
    reads = new = 0
    stop = ""
    for ex in rank[: args.markets]:
        for g0, g1 in gs:
            key = f"{ex}:{int(g0)}"
            since = max(g0, float(done.get(key, g0)))
            if g1 - since < 60:
                continue
            cursor = None
            while True:
                if reads >= args.max_reads:
                    stop = "read cap for this run"
                    break
                if reads_last_minute(raw_path) >= HALF_LIMIT - MARGIN:
                    stop = "our reads near half the documented limit"
                    break
                params = {"tournamentId": client.tournament_id, "from": iso(since), "to": iso(g1), "limit": 200}
                if cursor:
                    params["cursor"] = cursor
                try:
                    d = client._request("GET", f"/exchanges/{ex}/trades", params=params)
                except ApiError as e:
                    stop = f"API error {e.status}: stopped (the platform is under load)"
                    break
                reads += 1
                items = (d.get("data") if isinstance(d, dict) else d) or []
                rows = []
                for t in items:
                    ts = parse_iso(t.get("createdAt") or t.get("executedAt"))
                    if ts is None or t.get("price") is None:
                        continue
                    rows.append((ex, str(t.get("id")), ts.timestamp(), float(t["price"]), int(t.get("size") or 0),
                                 t.get("side"), mids.get(ex)))
                if rows:
                    before = store.one("SELECT COUNT(*) c FROM t_trades")["c"]
                    store.executemany("INSERT OR IGNORE INTO t_trades(exchange_id,trade_id,ts,price,size,side,market_id) "
                                      "VALUES(?,?,?,?,?,?,?)", rows)
                    new += store.one("SELECT COUNT(*) c FROM t_trades")["c"] - before
                pag = (d.get("pagination") if isinstance(d, dict) else None) or {}
                cursor = pag.get("nextCursor")
                if not pag.get("hasMore") or not cursor:
                    done[key] = g1  # this market's gap is filled
                    break
            if stop:
                break
        if stop:
            break
    store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('tape_backfill_done', ?, ?)",
                  (json.dumps(done), time.time()))
    print(f"tape backfill: {len(gs)} gap(s), {reads} reads, {new} new trades" + (f"; stopped: {stop}" if stop else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
