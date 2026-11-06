"""The trade tape from REST while the realtime feed is paused (10-02 add-on item 4).

    python tools/tape_rest.py [--once] [--since "YYYY-MM-DD HH:MM"] [--cycle-min M] [--sweep-shares 5000]
(--cycle-min: observe.tape_cycle_min when not given, 10 as built; 10-08 A60)

sigcup-tape.service runs it all the time. Our read budget is 80 a minute IN TOTAL (every process, counted in
raw.db api_raw); this spends the spare reads on the tape and nothing else (the engine's book reads are untouched):
  a. GET /exchanges/{id}/price-history, 1m candles, for every open market from the start of the feed pause into
     t_candles (volume = shares); a candle of >= --sweep-shares shares is a sweep minute;
  b. GET /exchanges/{id}/trades (200 a page, from/to, cursor) only for markets with a sweep minute not yet read,
     most-swept first, into t_trades (the REST ids are the realtime feed's ids: no double prints);
  c. both kept current (each market's candles re-read every --cycle-min) while the feed is paused; once batches
     flow again the pause is finished once and the tool idles until the next one. Item 9's 6-hour coverage rule
     (sigcup/tape.py) still decides when the fits and the lists use the tape;
  d. memberCount (GET /tournaments/{slug}) hourly into t_members;
  e. a read goes out only while all our reads of the last 60 s are under the budget less --margin: 80, or 50
     while the 429 back-off holds (any 429 sets it for every process for 10 min; tools/alerts.py sends the line).
     Its own share (process "tape", tournament.ratelimit.reads_per_min) caps its pace.
The start of a pause is the last print the realtime feed wrote (REST rows carry a side, the feed's do not).
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

BUDGET, BACKOFF_BUDGET = 80, 50
STATE_KEY = "tape_rest_state"
FEED_OK_S = 120.0  # the feed's last batch younger than this: flowing
MAX_PAGES = 100  # trades pages in one read of a market (200 each)
SCHEMA = """
CREATE TABLE IF NOT EXISTS t_candles (exchange_id TEXT, ts REAL, open REAL, high REAL, low REAL, close REAL,
    vwap REAL, volume REAL, trade_count INTEGER, PRIMARY KEY (exchange_id, ts));
CREATE TABLE IF NOT EXISTS t_members (ts REAL, member_count INTEGER, market_count INTEGER, raw TEXT);
CREATE TABLE IF NOT EXISTS t_trades (exchange_id TEXT, trade_id TEXT, ts REAL, price REAL, size INTEGER, side TEXT,
    market_id TEXT, PRIMARY KEY (exchange_id, trade_id));
"""


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_ts(s: Any) -> float | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def our_reads_60s(raw_path: str, now: float) -> int:
    """All our processes' tournament reads in the last 60 s (raw.db api_raw); unknown counts as busy."""
    try:
        r = sqlite3.connect(f"file:{raw_path}?mode=ro", uri=True, timeout=5)
        n = r.execute("SELECT COUNT(*) FROM api_raw WHERE ts > ? AND service != 'kalshi' AND method IN ('GET', 'HEAD')",
                      (now - 60,)).fetchone()[0]
        r.close()
        return int(n)
    except Exception:
        return 10**6


class Tape:
    def __init__(self, store, client, raw_path: str, *, since: float | None = None, cycle_s: float = 600.0,
                 sweep_shares: float = 5000.0, margin: int = 10, clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep, reads_60s: Callable[[float], int] | None = None):
        self.store, self.client, self.raw_path = store, client, raw_path
        self.since, self.cycle_s, self.sweep_shares, self.margin = since, cycle_s, sweep_shares, margin
        self.clock, self.sleep = clock, sleep
        self.reads_60s = reads_60s or (lambda now: our_reads_60s(raw_path, now))
        store.conn.executescript(SCHEMA)
        row = store.one("SELECT value FROM kv WHERE key=?", (STATE_KEY,))
        self.st: dict[str, Any] = json.loads(row["value"]) if row and row["value"] else {}
        self.stats = {"reads": 0, "candles": 0, "trades_new": 0, "errors": 0, "waits": 0}
        self.last = ""

    # ------------------------------------------------------------------ plumbing
    def save(self) -> None:
        self.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES(?, ?, ?)",
                           (STATE_KEY, json.dumps(self.st), self.clock()))

    def budget(self) -> int:
        lim = getattr(self.client, "limiter", None)
        try:
            held = lim is not None and lim.override(self.client._key_read_bucket.name) is not None
        except Exception:
            held = False
        return BACKOFF_BUDGET if held else BUDGET

    def get(self, path: str, params: dict | None) -> dict | None:
        """One read once our total leaves room for it (waits up to 60 s); None when there was no room or it failed."""
        from sigcup.tournament.client import ApiError

        t0 = self.clock()
        while self.reads_60s(self.clock()) >= self.budget() - self.margin:
            self.stats["waits"] += 1
            if self.clock() - t0 >= 60:
                return None
            self.sleep(3.0)
        try:
            d = self.client._request("GET", path, params=params)
        except ApiError as e:
            self.stats["errors"] += 1
            self.store.log("WARN", "tape: read failed", path=path.split("?")[0][:60], status=e.status)
            self.sleep(60.0 if e.status == 429 else 20.0)
            return None
        self.stats["reads"] += 1
        return d if isinstance(d, dict) else {"data": d}

    def feed_age(self) -> float | None:
        r = self.store.one("SELECT ts, detail FROM heartbeats WHERE process='realtime'")
        if r is None:
            return None
        try:
            ba = (json.loads(r["detail"] or "{}") or {}).get("batch_age_s")
        except ValueError:
            return None
        return None if ba is None else float(ba) + max(0.0, self.clock() - float(r["ts"] or 0.0))

    def markets(self) -> list[tuple[str, str]]:
        return [(str(r["exchange_id"]), r["market_id"]) for r in
                self.store.query("SELECT exchange_id, market_id FROM t_markets WHERE status='open' ORDER BY exchange_id")]

    def pause_start(self) -> float:
        """The last print the realtime feed wrote before this pause (REST rows carry a side, the feed's do not)."""
        if self.since is not None:
            return self.since
        r = self.store.one("SELECT MAX(ts) t FROM t_trades WHERE (side IS NULL OR side = '') AND ts > ?",
                           (self.clock() - 7 * 86400,))
        return float(r["t"]) if r and r["t"] else self.clock() - 3600.0

    # ------------------------------------------------------------------ the work
    def members(self, now: float) -> None:
        if now - float(self.st.get("members_ts", 0.0)) < 3600.0:
            return
        d = self.get(f"/tournaments/{self.client.slug}", None)
        if d is None:
            return
        keep = {k: d.get(k) for k in ("memberCount", "marketCount", "status", "name")}
        self.store.execute("INSERT INTO t_members(ts, member_count, market_count, raw) VALUES(?, ?, ?, ?)",
                           (now, d.get("memberCount"), d.get("marketCount"), json.dumps(keep)))
        self.st["members_ts"] = now
        self.save()

    def candles(self, ex: str, start: float, now: float) -> bool:
        s = self.st["m"].setdefault(ex, {})
        frm = max(start, float(s.get("c", start)) - 120.0)
        d = self.get(f"/exchanges/{ex}/price-history",
                     {"tournamentId": self.client.tournament_id, "resolution": "1m", "from": iso(frm), "to": iso(now),
                      "limit": 1000})
        if d is None:
            return False
        rows = []
        for c in d.get("candles") or []:
            t = parse_ts(c.get("time"))
            if t is not None:
                rows.append((ex, t, c.get("open"), c.get("high"), c.get("low"), c.get("close"), c.get("vwap"),
                             float(c.get("volume") or 0.0), int(c.get("tradeCount") or 0)))
        if rows:
            self.store.executemany("INSERT OR REPLACE INTO t_candles(exchange_id, ts, open, high, low, close, vwap, "
                                   "volume, trade_count) VALUES(?,?,?,?,?,?,?,?,?)", rows)
        self.stats["candles"] += len(rows)
        s["c"] = max(r[1] for r in rows) if len(rows) >= 1000 else now  # a full page: the next read continues
        self.save()
        return True

    def trades(self, ex: str, mid: str | None, start: float, now: float) -> bool:
        s = self.st["m"].setdefault(ex, {})
        frm = max(start, float(s.get("t", start)) - 5.0)
        cursor, pages, new = None, 0, 0
        while True:
            params = {"tournamentId": self.client.tournament_id, "from": iso(frm), "to": iso(now), "limit": 200}
            if cursor:
                params["cursor"] = cursor
            d = self.get(f"/exchanges/{ex}/trades", params)
            if d is None:
                self.save()
                return False  # its window stays: read again later
            pages += 1
            rows = []
            for t in d.get("data") or []:
                ts = parse_ts(t.get("createdAt") or t.get("executedAt"))
                if ts is None or t.get("price") is None:
                    continue
                rows.append((ex, str(t.get("id")), ts, float(t["price"]), int(t.get("size") or 0), t.get("side"), mid))
            if rows:
                before = self.store.one("SELECT COUNT(*) c FROM t_trades WHERE exchange_id=?", (ex,))["c"]
                self.store.executemany("INSERT OR IGNORE INTO t_trades(exchange_id, trade_id, ts, price, size, side, "
                                       "market_id) VALUES(?,?,?,?,?,?,?)", rows)
                new += self.store.one("SELECT COUNT(*) c FROM t_trades WHERE exchange_id=?", (ex,))["c"] - before
            pag = d.get("pagination") or {}
            cursor = pag.get("nextCursor")
            if not pag.get("hasMore") or not cursor or pages >= MAX_PAGES:
                break
        self.stats["trades_new"] += new
        if pages < MAX_PAGES:
            s["t"] = now
        self.save()
        return True

    def step(self) -> str:
        """One unit of work (a few reads at most); returns what it did."""
        now = self.clock()
        self.members(now)
        age = self.feed_age()
        flowing = age is not None and age < FEED_OK_S
        if "start" not in self.st:
            if flowing and self.since is None:
                return "idle: the feed is flowing"
            self.st = {"start": self.pause_start(), "m": {}, "members_ts": self.st.get("members_ts", 0.0)}
            self.save()
        start = float(self.st["start"])
        self.st.setdefault("m", {})
        mk = self.markets()
        mids = dict(mk)
        # b: trades for markets with a sweep minute after what was read, most-swept first
        sweeps: dict[str, int] = {}  # sweep minutes not yet read (the minute ends after the last trades read)
        active: set[str] = set()
        for r in self.store.query("SELECT exchange_id, ts FROM t_candles WHERE ts >= ? AND volume >= ?",
                                  (start - 60.0, self.sweep_shares)):
            ex = str(r["exchange_id"])
            if ex not in mids:
                continue
            active.add(ex)
            t_read = float((self.st["m"].get(ex) or {}).get("t", start))
            if float(r["ts"]) + 60.0 > t_read and now - t_read >= 60.0:
                sweeps[ex] = sweeps.get(ex, 0) + 1
        if sweeps:
            ex = max(sweeps, key=lambda e: (sweeps[e], e))
            ok = self.trades(ex, mids.get(ex), start, now)
            return f"trades {ex} ({sweeps[ex]} sweep minutes): {'ok' if ok else 'deferred'}"
        # a: candles, the stalest market first (markets with sweeps every half cycle)
        due = [(float((self.st["m"].get(ex) or {}).get("c", 0.0)), ex) for ex, _ in mk]
        due = [x for x in due if now - x[0] >= (self.cycle_s / 2 if x[1] in active else self.cycle_s)]
        if due:
            _, ex = min(due)
            ok = self.candles(ex, start, now)
            return f"candles {ex}: {'ok' if ok else 'deferred'}"
        if flowing:  # c: the pause is read to the end: idle until the next one
            self.store.log("INFO", "tape: the feed pause is read; idle until the next one",
                           start=round(start), reads=self.stats["reads"], trades_new=self.stats["trades_new"])
            self.st = {"members_ts": self.st.get("members_ts", 0.0)}
            self.save()
            return "finished the pause"
        return "nothing due"


def cycle_minutes(arg: float | None, cfg) -> float:
    """10-08 A60: the candle cycle in minutes - --cycle-min when given, else observe.tape_cycle_min (10 as built)"""
    if arg is not None:
        return float(arg)
    return float(getattr(cfg.observe, "tape_cycle_min", 10.0) or 10.0)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="one step (testing)")
    ap.add_argument("--since", default=None, help="pause start, CT 'YYYY-MM-DD HH:MM' (default: the feed's last print)")
    ap.add_argument("--cycle-min", type=float, default=None, help="default: observe.tape_cycle_min (10-08 A60)")
    ap.add_argument("--sweep-shares", type=float, default=5000.0)
    ap.add_argument("--margin", type=int, default=10)
    args = ap.parse_args()
    from sigcup.app import App
    from sigcup.config import load_config

    cfg = load_config()
    app = App.build(cfg, "tape")
    since = None
    if args.since:
        from zoneinfo import ZoneInfo

        since = datetime.strptime(args.since, "%Y-%m-%d %H:%M").replace(tzinfo=ZoneInfo("America/Chicago")).timestamp()
    tape = Tape(app.store, app.tournament(), str(Path(cfg.path(cfg.general.db_path)).with_name("raw.db")), since=since,
                cycle_s=cycle_minutes(args.cycle_min, cfg) * 60.0, sweep_shares=args.sweep_shares, margin=args.margin)
    hb = 0.0
    while True:
        try:
            what = tape.step()
        except Exception as e:  # noqa: BLE001 - the service keeps going; the reason is logged
            what = f"error: {type(e).__name__}"
            app.store.log("WARN", "tape: step failed", error=str(e)[:200])
            time.sleep(30)
        if time.time() - hb >= 30 or args.once:
            app.store.heartbeat("ok", {"last": what, "budget": tape.budget(), **tape.stats,
                                       "start": tape.st.get("start")}, process="tape")
            hb = time.time()
        if args.once:
            print(what, tape.stats)
            return 0
        if what.startswith(("idle", "nothing", "finished")):
            time.sleep(30)


if __name__ == "__main__":
    sys.exit(main())
