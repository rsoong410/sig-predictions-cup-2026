"""Owner settings from /etc/sigcup/env, picked up without a restart (10-02 add-on item 3).

    python tools/env_sync.py

/etc/sigcup/env is root-only; systemd reads it for this oneshot (it runs as sigcup with the variables in its
environment) whenever the file changes (sigcup-envsync.path) and every minute (sigcup-envsync.timer). It copies the
whitelisted variables into the main DB (kv 'env:<NAME>'; the row goes when the variable does), where the engine
reads them every loop. A change gets one alert line (tools/alerts.py post: the log, and the phone when a topic is
set). Whitelist:
  SIGCUP_CHEAP_CAP_PCT   cheap-side stock cap, % of bankroll in all (default 10; 0 = no new cheap-side bids;
                         the stock keeps its closes)
"""

from __future__ import annotations

import os
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

NAMES = ("SIGCUP_CHEAP_CAP_PCT",)
DB = os.environ.get("SIGCUP_DB", str(ROOT / "data" / "sigcup.db"))


def describe(name: str, value: str | None) -> str:
    if name == "SIGCUP_CHEAP_CAP_PCT":
        if value is None:
            return "not set (the default 10% applies)"
        try:
            v = float(value)
        except ValueError:
            return f"{value!r} is not a number: ignored (the default 10% applies)"
        if not 0.0 <= v <= 100.0:
            return f"{value!r} is outside 0-100: ignored (the default 10% applies)"
        return "0: no new cheap-side bids (the stock keeps its closes)" if v == 0 else f"{v:g}% of bankroll"
    return str(value)


def sync(con: sqlite3.Connection, env: dict[str, str], post=None) -> list[str]:
    """Copy the whitelisted variables into kv; returns the alert lines for what changed (posted when `post`)."""
    con.execute("CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT, updated_at REAL)")
    lines = []
    for name in NAMES:
        key = f"env:{name}"
        new = env.get(name)
        new = new.strip().strip('"').strip("'") if new is not None else None
        if new == "":
            new = None
        row = con.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        old = row[0] if row is not None else None
        if new is None:
            if row is not None:
                con.execute("DELETE FROM kv WHERE key=?", (key,))
        else:
            con.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES(?, ?, ?)", (key, new, time.time()))
        if new != old:
            lines.append(f"SETTING: {name} now {describe(name, new)} (was {describe(name, old) if old is not None else 'not set'}); "
                         "the engine applies it on its next loop")
    con.commit()
    for ln in lines:
        if post is not None:
            post(ln)
    return lines


def main() -> int:
    con = sqlite3.connect(DB, timeout=30)
    con.execute("PRAGMA busy_timeout = 30000")
    try:
        import alerts

        post = alerts.post
    except Exception:  # noqa: BLE001 - the sync matters more than the alert line
        post = None
    lines = sync(con, dict(os.environ), post)
    con.close()
    print("env sync: " + ("; ".join(lines) if lines else "no change"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
