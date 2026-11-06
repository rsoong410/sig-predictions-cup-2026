"""How much fresh trade tape we have (the owner's 10-02 item 9, feed outage).

The realtime feed writes the tape (t_trades); when the platform pauses it, windowed decisions (the swept lists, the
60k-seller lists, the daily wall fit) would read the silence as "no sweeps". So they are taken as of the end of the
last good coverage until the tape has `min_hours` of fresh coverage again.
"""

from __future__ import annotations

BUCKET_S = 600.0  # 10-minute buckets
GAP_BUCKETS = 2  # two empty buckets in a row (20 min) = a gap


def coverage(store_or_con, now: float, lookback_h: float = 36.0) -> tuple[float, float, float | None]:
    """(fresh hours: the current unbroken stretch of tape up to now, 0 when the newest print is 20+ min old;
    effective now: `now` when fresh, else the time of the last print before the current gap / before this stretch;
    the newest print's time or None)."""
    q = store_or_con.query if hasattr(store_or_con, "query") else None
    sql = "SELECT CAST(ts / ? AS INTEGER) b, MAX(ts) t FROM t_trades WHERE ts > ? AND ts <= ? GROUP BY b"
    args = (BUCKET_S, now - lookback_h * 3600.0, now)
    try:
        rows = q(sql, args) if q else store_or_con.execute(sql, args).fetchall()
    except Exception:
        return 0.0, now, None
    last_in = {int(r[0]): float(r[1]) for r in rows}
    if not last_in:
        return 0.0, now, None
    newest = max(last_in.values())
    cur = int(now // BUCKET_S)
    if newest < now - GAP_BUCKETS * BUCKET_S:
        return 0.0, newest, newest  # the feed is out now: everything as of its last print
    b, miss = cur, 0
    start = cur
    while b > cur - int(lookback_h * 3600 / BUCKET_S):
        if b in last_in:
            start, miss = b, 0
        else:
            miss += 1
            if miss >= GAP_BUCKETS:
                break
        b -= 1
    fresh_h = (now - start * BUCKET_S) / 3600.0
    before = [t for bb, t in last_in.items() if bb < start - GAP_BUCKETS + 1]
    eff = now if not before else max(before)
    return fresh_h, eff, newest
