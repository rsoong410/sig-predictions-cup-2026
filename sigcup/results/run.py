"""The results process, in SHADOW (10-04 morning orders item 6). Run it as its own service:

    python -m sigcup.results.run [--db data/sigcup.db] [--fill data/results_fill.json] [--pages data/results_pages.json]

What it does, in a loop:
  * polls the official state pages whose template values are filled in (data/results_fill.json: {state: {election: ...}});
    before a state's night window (10 min before its first poll close on 3 November) a filled-in page is read every
    --idle-interval seconds (the 2026 test pages), inside the window every source's own interval;
  * polls the AP-call pages we are allowed to read (results/apcalls.py; data/results_pages.json);
  * projects each race from the official count (results/project.py) and consolidates one call level per race - the call
    source is the earlier of an AP call seen and our own projection at 99.5% (consolidate.Consolidator(own_call=True));
  * on each call (level 2+), logs what news.py would cancel and take (results/shadow.py) to
    data/reports/results_shadow.jsonl, reading our orders, the others' books and Kalshi's price from the engine's
    database READ-ONLY;
  * writes data/reports/results_status.json every 30 s (its heartbeat) and every changed page to
    data/results/night_<date>.jsonl (the rehearsal replays it).
It imports no tournament client and no executor: no order can be sent from here. Shadow only until the rehearsal.
"""
from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from . import apcalls, consolidate, poller, project, racemap, shadow

ROOT = Path(__file__).resolve().parents[2]
ET = ZoneInfo("America/New_York")
NIGHT = (2026, 11, 3)
log = logging.getLogger("sigcup.results")


def night_open(state_close_et: str, lead_min: float = 10.0) -> float:
    """The epoch from which a state's page is polled at its own interval: lead_min before its first poll close (ET) on
    election day (a close at 00:00 is the next day's midnight: Alaska)."""
    hh, mm = int(state_close_et[:2]), int(state_close_et[3:5])
    d = datetime(*NIGHT, hh, mm, tzinfo=ET)
    t = d.timestamp() + (86400.0 if hh < 6 else 0.0)
    return t - lead_min * 60.0


def _json(path: Path) -> dict | list | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


class Db:
    """The engine's database, read-only: Kalshi's price for a race's two markets, our free cash."""

    def __init__(self, path: str | Path):
        self.path = str(path)
        self.con: sqlite3.Connection | None = None

    def open(self) -> sqlite3.Connection | None:
        if self.con is None:
            try:
                self.con = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, timeout=5.0)
            except sqlite3.Error as e:
                log.warning("results: the engine's database cannot be opened read-only: %s", e)
                self.con = None
        return self.con

    def mids(self, race: racemap.Race) -> dict[str, float]:
        con = self.open()
        out: dict[str, float] = {}
        if con is None:
            return out
        for party, ex in race.markets.items():
            try:
                r = con.execute("SELECT f.fv FROM t_markets m JOIN fv_log f ON f.market_id=m.market_id WHERE m.exchange_id=? "
                                "AND f.fv IS NOT NULL ORDER BY f.ts DESC LIMIT 1", (ex,)).fetchone()
            except sqlite3.Error:
                r = None
            if r is not None and r[0] is not None:
                out[party] = float(r[0])
        return out

    def cash(self) -> float:
        con = self.open()
        if con is None:
            return 0.0
        try:
            r = con.execute("SELECT cash FROM t_portfolio WHERE cash IS NOT NULL ORDER BY ts DESC LIMIT 1").fetchone()
        except sqlite3.Error:
            return 0.0
        return float(r[0]) if r and r[0] is not None else 0.0


class Results:
    def __init__(self, db: str | Path, fill: Path, pages: Path, expected: Path, shadow_log: Path, record_dir: Path,
                 status: Path, idle_interval: float = 600.0, clock=time.time):
        self.db = Db(db)
        self.fill_path, self.pages_path, self.expected_path = fill, pages, expected
        self.shadow_log, self.record_dir, self.status_path = shadow_log, record_dir, status
        self.idle_interval = idle_interval
        self.clock = clock
        self.races = racemap.load()
        self.con = consolidate.Consolidator(own_call=True)
        self.pcfg = project.ProjCfg()  # (p_min 0.995: our own call at 99.5%)
        self.base_interval = {s.state: s.interval_s for s in poller.STATES}
        self.open_from = {s.state: night_open(s.close_et) for s in poller.STATES}
        self._mt: dict[str, float] = {}
        self.fill: dict = {}
        self.expected: dict[str, float] = {}
        self.poller: poller.Poller | None = None
        self.calls: apcalls.CallPoller | None = None
        self.n_obs = self.n_calls = self.n_shadow = 0
        self.last_call: dict | None = None
        self.started = clock()

    def _reload(self) -> None:
        """The owner's files, re-read when they change: the template values, the AP-call pages, the expected totals."""
        for key, path in (("fill", self.fill_path), ("pages", self.pages_path), ("expected", self.expected_path)):
            try:
                mt = path.stat().st_mtime
            except OSError:
                mt = 0.0
            if self._mt.get(key) == mt and (key != "fill" or self.poller is not None) and (key != "pages" or self.calls is not None):
                continue
            self._mt[key] = mt
            if key == "fill":
                self.fill = _json(path) if mt else {}
                self.fill = self.fill if isinstance(self.fill, dict) else {}
                rec = self.record_dir / f"night_{datetime.fromtimestamp(self.clock(), ET):%Y-%m-%d}.jsonl"
                self.record_dir.mkdir(parents=True, exist_ok=True)
                self.poller = poller.Poller(poller.STATES, self.fill, record=rec, clock=self.clock)
            elif key == "pages":
                self.calls = apcalls.CallPoller(apcalls.load_pages(path), clock=self.clock)
            else:
                e = _json(path) if mt else {}
                self.expected = {str(k): float(v) for k, v in (e if isinstance(e, dict) else {}).items()}

    def _shadow(self, rc: consolidate.RaceCall, ts: float) -> None:
        con = self.db.open()
        line = None
        if con is not None:
            try:
                rm, bk, od = shadow.from_db(con)
                line = shadow.ShadowNews(rm, bk, od, self.shadow_log, cash=self.db.cash()).on_call(rc, ts)
            except sqlite3.Error as e:  # (the engine's tables unreadable: the call is still logged, without its orders)
                log.warning("results: the engine's database could not be read for the shadow: %s", e)
                con = None
        if con is None:
            rm = lambda k: (self.races[k].markets if k in self.races else {})  # noqa: E731
            line = shadow.ShadowNews(rm, lambda ex: ([], []), lambda ex: [], self.shadow_log).on_call(rc, ts)
        if line is not None:
            self.n_shadow += 1
            self.last_call = {"ts": ts, "race": rc.race_key, "level": rc.level, "winner": rc.winner, "sources": rc.sources}
            log.warning("results (shadow): %s called for %s at level %d by %s - logged, nothing sent", rc.race_key, rc.winner,
                        rc.level, "+".join(rc.sources))

    def step(self) -> None:
        self._reload()
        now = self.clock()
        assert self.poller is not None and self.calls is not None
        for s in self.poller.sources:  # the test pages before the night, each source's own pace inside its window
            s.interval_s = self.base_interval.get(s.state, 30.0) if now >= self.open_from.get(s.state, 0.0) else max(
                self.idle_interval, self.base_interval.get(s.state, 30.0))
        for o in self.poller.poll_once():
            self.n_obs += 1
            race = self.races.get(o.race_key)
            p = project.project(o, self.expected.get(o.race_key), self.pcfg)
            m = self.db.mids(race) if race is not None else {}
            sane = p.leader is not None and (m.get(p.leader) is None or m[p.leader] >= 0.60)  # the Kalshi check
            rc = self.con.add(consolidate.CallObs(o.race_key, o.ts, "projection", p.leader if (p.call and sane) else None))
            if rc is not None:
                self.n_calls += 1
                self._shadow(rc, o.ts)
        for c in self.calls.poll_once():
            rc = self.con.add(c)
            if rc is not None:
                self.n_calls += 1
                self._shadow(rc, c.ts)

    def write_status(self) -> None:
        now = self.clock()
        filled = sorted(s.state for s in (self.poller.sources if self.poller else []) if self.fill.get(s.state))
        st = {"ts": now, "mode": "shadow", "sent": 0, "uptime_s": round(now - self.started),
              "states": {"listed": [s.state for s in poller.STATES], "with_a_page": [s.state for s in (self.poller.sources if self.poller else [])],
                         "filled_in": filled, "stats": self.poller.stats if self.poller else {}},
              "call_pages": {"listed": [p.name for p in (self.calls.pages if self.calls else [])],
                             "stats": self.calls.stats if self.calls else {}},
              "call_source": "the earlier of an AP call seen on an allowed page and our own projection at 99.5%",
              "observations": self.n_obs, "level_changes": self.n_calls, "shadow_lines": self.n_shadow,
              "last_call": self.last_call,
              "levels": {k: [v.level, v.winner, v.disputed] for k, v in self.con.calls.items() if v.level or v.disputed}}
        self.status_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.status_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(st, default=str), encoding="utf-8")
        tmp.replace(self.status_path)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(ROOT / "data" / "sigcup.db"))
    ap.add_argument("--fill", default=str(ROOT / "data" / "results_fill.json"))
    ap.add_argument("--pages", default=str(ROOT / "data" / "results_pages.json"))
    ap.add_argument("--expected", default=str(ROOT / "data" / "results_expected.json"))
    ap.add_argument("--shadow-log", default=str(ROOT / "data" / "reports" / "results_shadow.jsonl"))
    ap.add_argument("--record-dir", default=str(ROOT / "data" / "results"))
    ap.add_argument("--status", default=str(ROOT / "data" / "reports" / "results_status.json"))
    ap.add_argument("--idle-interval", type=float, default=600.0)
    ap.add_argument("--once", action="store_true", help="one pass and the status file, then exit (a smoke test)")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    r = Results(a.db, Path(a.fill), Path(a.pages), Path(a.expected), Path(a.shadow_log), Path(a.record_dir), Path(a.status),
                idle_interval=a.idle_interval)
    log.info("results process in SHADOW: no order code is loaded; state pages %s; call source: the earlier of an AP call "
             "seen on an allowed page and our own projection at 99.5%%", [s.state for s in poller.STATES if s.url])
    last_status = 0.0
    while True:
        try:
            r.step()
        except Exception as e:  # noqa: BLE001 - one bad page must not stop the night
            log.warning("results: step failed: %s: %s", type(e).__name__, e)
        if time.time() - last_status >= 30.0 or a.once:
            try:
                r.write_status()
            except OSError as e:
                log.warning("results: status not written: %s", e)
            last_status = time.time()
        if a.once:
            return 0
        time.sleep(1.0)


if __name__ == "__main__":
    raise SystemExit(main())
