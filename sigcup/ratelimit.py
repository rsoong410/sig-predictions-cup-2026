"""Cross-process token buckets stored in SQLite.

Every process that talks to an API acquires tokens from the same SQLite table, so
the budget holds across the observer, the engine, the Kalshi poller and the TUI.
A request may need several buckets at once (for example a per-process share *and*
the key-wide budget); `acquire` takes them atomically inside one IMMEDIATE
transaction. A 429 sets `penalty_until` on the shared bucket so every process
backs off, and (10-02 add-on item 4e) may hold a bucket to a lower rate for a while
(`set_override`, a row 'ovr:<bucket>' in the same table) - every process obeys it.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from dataclasses import dataclass
from typing import Callable, Sequence


@dataclass(frozen=True)
class Bucket:
    name: str
    rate_per_s: float  # refill rate
    capacity: float  # max burst

    @staticmethod
    def per_minute(name: str, per_min: float, capacity: float = 1.0) -> "Bucket":
        return Bucket(name, per_min / 60.0, max(1.0, capacity))


class RateLimiter:
    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.conn = conn
        self.clock = clock
        self.sleep = sleep
        self.lock = threading.Lock()

    def _try(self, buckets: Sequence[Bucket], cost: float) -> float:
        """One attempt. Returns 0.0 on success, otherwise seconds to wait."""
        now = self.clock()
        with self.lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                state = {}
                wait = 0.0
                for b in buckets:
                    row = self.conn.execute(
                        "SELECT tokens, updated, penalty_until FROM ratelimit WHERE bucket=?", (b.name,)
                    ).fetchone()
                    rate = b.rate_per_s
                    ov = self.conn.execute(
                        "SELECT tokens, penalty_until FROM ratelimit WHERE bucket=?", ("ovr:" + b.name,)
                    ).fetchone()
                    if ov is not None and (ov[1] or 0.0) > now and (ov[0] or 0.0) > 0:
                        rate = min(rate, float(ov[0]) / 60.0)  # held lower for a while (after a 429)
                    if row is None:
                        tokens, penalty = b.capacity, 0.0
                    else:
                        elapsed = max(0.0, now - row[1])
                        tokens = min(b.capacity, row[0] + elapsed * rate)
                        penalty = row[2] or 0.0
                    state[b.name] = tokens
                    if penalty > now:
                        wait = max(wait, penalty - now)
                    elif tokens < cost:
                        wait = max(wait, (cost - tokens) / rate)
                if wait <= 0:
                    for b in buckets:
                        state[b.name] -= cost
                for b in buckets:
                    self.conn.execute(
                        "INSERT INTO ratelimit(bucket,tokens,updated,penalty_until) VALUES(?,?,?,0) "
                        "ON CONFLICT(bucket) DO UPDATE SET tokens=excluded.tokens, updated=excluded.updated",
                        (b.name, state[b.name], now),
                    )
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise
        return wait

    def acquire(self, buckets: Sequence[Bucket], cost: float = 1.0, max_wait: float | None = None) -> float:
        """Block until every bucket has `cost` tokens; return seconds waited.

        Raises TimeoutError if that would exceed `max_wait`.
        """
        waited = 0.0
        while True:
            wait = self._try(buckets, cost)
            if wait <= 0:
                return waited
            if max_wait is not None and waited + wait > max_wait:
                raise TimeoutError(f"rate limit wait {waited + wait:.1f}s exceeds {max_wait}s")
            step = min(wait, 1.0) + 0.001
            self.sleep(step)
            waited += step

    def penalize(self, bucket_name: str, seconds: float) -> None:
        """Make every acquirer of `bucket_name` wait (e.g. after a 429 with Retry-After)."""
        until = self.clock() + seconds
        with self.lock:
            self.conn.execute(
                "INSERT INTO ratelimit(bucket,tokens,updated,penalty_until) VALUES(?,0,?,?) "
                "ON CONFLICT(bucket) DO UPDATE SET penalty_until=MAX(penalty_until, excluded.penalty_until), tokens=0",
                (bucket_name, self.clock(), until),
            )

    def set_override(self, bucket_name: str, per_min: float, seconds: float) -> None:
        """Hold `bucket_name` to `per_min` for `seconds`, in every process (add-on item 4e: after a 429)."""
        now = self.clock()
        with self.lock:
            self.conn.execute(
                "INSERT INTO ratelimit(bucket,tokens,updated,penalty_until) VALUES(?,?,?,?) "
                "ON CONFLICT(bucket) DO UPDATE SET tokens=excluded.tokens, updated=excluded.updated, "
                "penalty_until=MAX(penalty_until, excluded.penalty_until)",
                ("ovr:" + bucket_name, float(per_min), now, now + seconds),
            )

    def override(self, bucket_name: str) -> tuple[float, float] | None:
        """(per minute, until) while `bucket_name` is held lower, else None."""
        row = self.conn.execute("SELECT tokens, penalty_until FROM ratelimit WHERE bucket=?",
                                ("ovr:" + bucket_name,)).fetchone()
        if row is None or (row[1] or 0.0) <= self.clock():
            return None
        return float(row[0]), float(row[1])

    def penalty_remaining(self, bucket_name: str) -> float:
        row = self.conn.execute("SELECT penalty_until FROM ratelimit WHERE bucket=?", (bucket_name,)).fetchone()
        return max(0.0, (row[0] or 0.0) - self.clock()) if row else 0.0
