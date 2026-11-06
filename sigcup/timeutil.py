"""Time helpers: time zones, ISO parsing, the laptop blackout windows."""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
CT = ZoneInfo("America/Chicago")
UTC = timezone.utc

TOURNAMENT_START = datetime(2026, 10, 1, 12, 0, tzinfo=ET)
TOURNAMENT_END = datetime(2026, 11, 4, 12, 0, tzinfo=ET)


def now_ts() -> float:
    return time.time()


def parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    s = s.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def iso_utc(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(ts if ts is not None else time.time(), tz=UTC)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def fmt_local(ts: float | None, tz: str = "America/Chicago") -> str:
    if ts is None:
        return "-"
    return datetime.fromtimestamp(ts, tz=ZoneInfo(tz)).strftime("%m-%d %H:%M:%S")


def day_key(ts: float, tz: str = "America/Chicago") -> str:
    return datetime.fromtimestamp(ts, tz=ZoneInfo(tz)).strftime("%Y-%m-%d")


def in_blackout(windows: list[list[str]], ts: float | None = None) -> tuple[bool, float]:
    """Return (inside, seconds_until_end) for the first window containing `ts`."""
    t = ts if ts is not None else time.time()
    for w in windows:
        if len(w) != 2:
            continue
        a, b = parse_iso(w[0]), parse_iso(w[1])
        if a is None or b is None:
            continue
        if a.timestamp() <= t < b.timestamp():
            return True, b.timestamp() - t
    return False, 0.0


def expiry_iso(seconds_from_now: float, ts: float | None = None) -> str:
    base = datetime.fromtimestamp(ts if ts is not None else time.time(), tz=UTC)
    return (base + timedelta(seconds=seconds_from_now)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
