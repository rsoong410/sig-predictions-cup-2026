"""Lot ledger (post-report orders, 10-02): the platform's own FIFO lots, followed over time.

GET /tournaments/{slug}/portfolio/positions carries each position's FIFO lots (lotId, side, quantity, entryPrice,
openedAt); observe stores the raw positions in t_positions every ~5 min. Read in order, they tell when each lot opened
(exact entry, side and time), when it shrank or went (closed - FIFO, by the platform), and - matched to our own orders
- which mechanism opened it. The fills feed is not needed (it froze at 17:23 CT on 10-02).

lot_ledger: one row per lot. origin = the strategy of the order that opened it (a take placed within a minute of the
lot opening, else the resting order at exactly that price, else 'unknown'); gone_at = the first snapshot without it.
"""

from __future__ import annotations

import json
import time
from datetime import datetime
from typing import Any

from .db import Store
from .timeutil import parse_iso

DDL = ("CREATE TABLE IF NOT EXISTS lot_ledger (lot_id TEXT PRIMARY KEY, exchange_id TEXT, side TEXT, entry REAL, "
       "opened_at REAL, q_first REAL, q_now REAL, first_seen REAL, last_seen REAL, gone_at REAL, origin TEXT, "
       "order_id TEXT)")
IDX = "CREATE INDEX IF NOT EXISTS ix_lot_ledger_ex ON lot_ledger(exchange_id, gone_at)"


def ensure(store: Store) -> None:
    store.conn.executescript(DDL + ";" + IDX)


def _ts(s: Any) -> float | None:
    t = parse_iso(s) if s else None
    return t.timestamp() if t is not None else None


def attribute(store: Store, ex: str, side: str, entry: float, opened: float) -> tuple[str, str]:
    """(origin strategy, order id) of the order that opened this lot: a take of ours placed within a minute before it
    opened, on its side (buy YES for a YES lot, sell YES for a NO lot), else our resting order on that side at exactly
    its price (YES terms) placed before it, the latest such; else ('unknown', '')."""
    yes = side.upper() == "YES"
    action = "buy" if yes else "sell"
    px = entry if yes else round(1.0 - entry, 6)
    r = store.one("SELECT i.strategy, o.order_id FROM intents i JOIN t_orders o ON o.intent_id=i.intent_id WHERE "
                  "i.exchange_id=? AND i.kind='take' AND o.action=? AND i.ts BETWEEN ? AND ? AND i.status='sent' "
                  "ORDER BY ABS(i.ts - ?) LIMIT 1", (ex, action, opened - 60.0, opened + 5.0, opened))
    if r is not None:
        return str(r["strategy"]), str(r["order_id"])
    for row in store.query("SELECT i.strategy, o.order_id, o.created_at FROM t_orders o LEFT JOIN intents i ON "
                           "i.intent_id=o.intent_id WHERE o.exchange_id=? AND o.action=? AND ABS(o.price - ?) < 1e-6 "
                           "ORDER BY o.rowid DESC LIMIT 50", (ex, action, px)):
        c = _ts(row["created_at"])
        if c is not None and c <= opened + 2.0:
            return str(row["strategy"] or "unknown"), str(row["order_id"])
    return "unknown", ""


def update(store: Store, now: float | None = None, *, max_snaps: int = 30, max_s: float = 3.0) -> int:
    """Read the position snapshots stored since the last call (at most max_snaps, max_s seconds) into lot_ledger.
    Returns how many snapshots it read."""
    ensure(store)
    t0 = time.monotonic()
    row = store.one("SELECT value FROM kv WHERE key='lot_ledger_ts'")
    last = float(row["value"]) if row and row["value"] else 0.0
    snaps = [float(r["ts"]) for r in store.query("SELECT DISTINCT ts FROM t_positions WHERE ts > ? ORDER BY ts LIMIT ?",
                                                 (last, max_snaps))]
    n = 0
    for ts in snaps:
        seen: dict[str, tuple] = {}
        for r in store.query("SELECT exchange_id, raw FROM t_positions WHERE ts=?", (ts,)):
            try:
                d = json.loads(r["raw"] or "{}")
            except ValueError:
                continue
            for lot in d.get("lots") or []:
                lid = str(lot.get("lotId"))
                op = _ts(lot.get("openedAt"))
                if not lid or op is None or lot.get("entryPrice") is None:
                    continue
                seen[lid] = (str(r["exchange_id"]), str(lot.get("side") or "").upper(), float(lot["entryPrice"]), op,
                             abs(float(lot.get("quantity") or 0)))
        if not seen and store.one("SELECT COUNT(*) c FROM t_positions WHERE ts=?", (ts,))["c"]:
            # positions without lots (an old snapshot): nothing to follow
            last = ts
            n += 1
            continue
        known = {str(r["lot_id"]): r for r in store.query("SELECT lot_id, q_now FROM lot_ledger WHERE gone_at IS NULL")}
        for lid in set(known) - set(seen):
            store.execute("UPDATE lot_ledger SET gone_at=?, q_now=0 WHERE lot_id=?", (ts, lid))
        for lid, (ex, side, entry, op, q) in seen.items():
            if lid in known:
                if abs(float(known[lid]["q_now"] or 0) - q) > 1e-9:
                    store.execute("UPDATE lot_ledger SET q_now=?, last_seen=? WHERE lot_id=?", (q, ts, lid))
                else:
                    store.execute("UPDATE lot_ledger SET last_seen=? WHERE lot_id=?", (ts, lid))
                continue
            if store.one("SELECT 1 x FROM lot_ledger WHERE lot_id=?", (lid,)):
                continue  # gone earlier and back (should not happen): keep the first record
            origin, oid = attribute(store, ex, side, entry, op)
            store.execute("INSERT INTO lot_ledger(lot_id, exchange_id, side, entry, opened_at, q_first, q_now, first_seen, "
                          "last_seen, gone_at, origin, order_id) VALUES(?,?,?,?,?,?,?,?,?,NULL,?,?)",
                          (lid, ex, side, entry, op, q, q, ts, ts, origin, oid))
        last = ts
        n += 1
        if time.monotonic() - t0 > max_s:
            break
    if n:
        store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('lot_ledger_ts', ?, ?)",
                      (str(last), now if now is not None else time.time()))
    return n


def family(origin: str | None) -> str:
    """The mechanism a lot's origin belongs to: cheap (catcher:wall-c*), roundtrip (catcher:wall-r*), fade
    (catcher:wall-f*), wall (other catcher levels), swept, flow, sniper, lottery, other, unknown."""
    o = origin or "unknown"
    if o.startswith("catcher:wall-c") or o.startswith("floor:"):  # (10-04 add-on T1: floor bids are the cheap side's)
        return "cheap"
    if o.startswith("catcher:wall-r"):
        return "roundtrip"
    if o.startswith("catcher:wall-f"):
        return "fade"
    if o.startswith("catcher"):
        return "wall"
    if o.startswith("taker:swept"):
        return "swept"
    if o.startswith("taker:flow"):
        return "flow"
    if o.startswith(("monster", "unwind:monster")):  # overnight 10-03 Phase 2: the monster ladders (fast book)
        return "ladder"
    if o.startswith("touch"):  # 10-03 afternoon item 1: the touch layer on the cheap side (fast book)
        return "touch"
    if o.startswith("news"):  # 10-03 night item 6: the takes toward a Kalshi move (fast book, their own close)
        return "news"
    if o.startswith("sl:"):  # 10-05 21:4x orders item A2: the standing ladder (its own book, caps and offers)
        return "sl"
    if o.startswith("cov:"):  # 10-05 11:15 orders item 8: coverage (its own book, caps and exits, as the mid catcher's)
        return "cov"
    if o.startswith("mid:"):  # 10-05 orders item 6: the mid catcher (its own book and caps; a lot's exit at the centre of its fill)
        return "mid"
    if o.startswith("sniper"):
        return "sniper"
    if o.startswith("lottery"):
        return "lottery"
    if o == "unknown":
        return "unknown"
    return "other"


def open_lots(store: Store, ex: str | None = None) -> list:
    ensure(store)
    if ex is None:
        return store.query("SELECT * FROM lot_ledger WHERE gone_at IS NULL")
    return store.query("SELECT * FROM lot_ledger WHERE gone_at IS NULL AND exchange_id=?", (ex,))


def lot_cost(r) -> float:
    """What an open lot cost (its side's entry price x the shares left)."""
    return float(r["q_now"] or 0.0) * float(r["entry"] or 0.0)


def ct(ts: float) -> str:
    from zoneinfo import ZoneInfo

    return datetime.fromtimestamp(ts, ZoneInfo("America/Chicago")).strftime("%m-%d %H:%M")
