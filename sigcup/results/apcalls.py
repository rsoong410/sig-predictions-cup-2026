"""Election night (10-04 morning orders item 6): AP race calls seen on a page we are allowed to read.

The call source for a race is the earlier of (a) an AP call seen on such a page and (b) our own projection at 99.5%
(results/project.py, consolidate.Consolidator(own_call=True)). This module is (a): it polls the pages listed in
data/results_pages.json and turns the winners they mark into consolidate.CallObs(source="ap").

A page is read only when ALL of these hold:
  * it is listed in the pages file (nothing is discovered or crawled);
  * its entry says who allowed it (the "allowed_by" note: the owner's decision or the publisher's written terms);
  * the host's robots.txt allows our user agent to fetch that URL (checked at start and every 6 hours; a robots.txt that
    cannot be read counts as "not allowed").
Polling is gentle: one request a second per host at most, conditional GETs (ETag / Last-Modified), each page no more
often than its interval (30 s by default). Nothing here sends an order; the calls go to the consolidator and from there
to the shadow log only.

The pages file: [{"name": "...", "url": "https://...", "fmt": "winners_json", "state": "TX", "interval_s": 30,
                  "allowed_by": "owner 10-xx: <the terms / the licence>", "races": {"<their race id or name>": "SEN:TX"}}]
Format "winners_json": any JSON in which a contest object (a dict with a name / office / race id and a list of
candidates) marks one candidate as the winner ("winner": true / "X" / "called": true; party under "party" / "pol").
The contest maps to our race through the entry's "races" table first, then through racemap.contest_key(state, name).
Every page format must be verified on its 2026 test page before the night (docs/ELECTION_NIGHT_PROTO.md); until one is,
the pages file stays empty and our own projection is the only call source.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib import robotparser
from urllib.parse import urlparse

from . import enr, racemap
from .consolidate import CallObs

USER_AGENT = "sigcup-results/1.0"
ROBOTS_TTL_S = 6 * 3600.0
_NAME_KEYS = ("name", "raceName", "race", "office", "officeName", "contest", "seatName", "description", "title")
_ID_KEYS = ("raceID", "raceId", "race_id", "id", "electionId")
_CAND_KEYS = ("candidates", "choices", "reportingUnits", "results")
_WIN_KEYS = ("winner", "isWinner", "called", "won")


@dataclass
class CallPage:
    name: str
    url: str
    fmt: str = "winners_json"
    state: str = ""
    interval_s: float = 30.0
    allowed_by: str = ""
    races: dict[str, str] = field(default_factory=dict)  # their race id or contest name -> our race key


def load_pages(path) -> list[CallPage]:
    """The pages file (see the module docstring); a missing or unreadable file = no page."""
    try:
        with open(path, encoding="utf-8") as fh:
            rows = json.load(fh)
    except (OSError, ValueError):
        return []
    out = []
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, dict) or not r.get("url") or not r.get("name"):
            continue
        out.append(CallPage(str(r["name"]), str(r["url"]), str(r.get("fmt") or "winners_json"), str(r.get("state") or ""),
                            float(r.get("interval_s") or 30.0), str(r.get("allowed_by") or ""),
                            {str(k): str(v) for k, v in (r.get("races") or {}).items()}))
    return out


def _truthy_winner(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("x", "true", "yes", "1", "winner", "w")


def parse_winners(page: CallPage, body: bytes | str, ts: float) -> list[CallObs]:
    """The races a "winners_json" page marks as won: one CallObs(source "ap") per contest with exactly one winning
    candidate whose party is D or R and whose contest maps to one of our races."""
    d = json.loads(body if isinstance(body, str) else body.decode("utf-8-sig"))
    races = racemap.load()
    out: dict[str, str] = {}

    def cands_of(x: dict) -> list[dict] | None:
        for k in _CAND_KEYS:
            v = x.get(k)
            if isinstance(v, list) and v and all(isinstance(c, dict) for c in v):
                if any(any(wk in c for wk in _WIN_KEYS) or "party" in c or "pol" in c for c in v):
                    return v
        return None

    def walk(x: Any) -> None:
        if isinstance(x, list):
            for v in x:
                walk(v)
            return
        if not isinstance(x, dict):
            return
        cs = cands_of(x)
        if cs is not None:
            rid = next((str(x[k]) for k in _ID_KEYS if x.get(k) is not None), None)
            nm = next((str(x[k]) for k in _NAME_KEYS if isinstance(x.get(k), str) and x.get(k)), "")
            st = str(x.get("statePostal") or x.get("state") or page.state or "")
            key = (page.races.get(rid) if rid is not None else None) or page.races.get(nm) or (
                racemap.contest_key(st, nm) if (st and nm) else None)
            wins = [c for c in cs if any(_truthy_winner(c.get(wk)) for wk in _WIN_KEYS if c.get(wk) is not None)]
            if key in races and len(wins) == 1:
                p = enr.party_of(str(wins[0].get("party") or wins[0].get("pol") or wins[0].get("partyName") or ""))
                if p in ("D", "R"):
                    out[key] = p
            return
        for v in x.values():
            walk(v)

    walk(d)
    return [CallObs(k, ts, "ap", w) for k, w in sorted(out.items())]


class CallPoller:
    """Polls the allowed pages (see the module docstring) and returns the calls they show. `seen` keeps the last winner a
    page showed per race: a race it no longer marks as won becomes CallObs(winner None) - a retraction, which the
    consolidator turns into a dispute."""

    def __init__(self, pages: list[CallPage], fetch: Callable[[str, dict], tuple[int, dict, bytes]] | None = None,
                 clock: Callable[[], float] = time.time, robots: Callable[[str], str | None] | None = None):
        self.pages = pages
        self._fetch = fetch or self._http
        self._robots = robots or self._http_robots
        self.clock = clock
        self.last: dict[str, float] = {}
        self.host_at: dict[str, float] = {}
        self.etag: dict[str, dict[str, str]] = {}
        self.seen: dict[str, dict[str, str]] = {}
        self._rp: dict[str, tuple[float, robotparser.RobotFileParser | None]] = {}
        self.stats: dict[str, dict[str, Any]] = {}

    @staticmethod
    def _http(url: str, headers: dict) -> tuple[int, dict, bytes]:
        import httpx

        r = httpx.get(url, headers={"User-Agent": USER_AGENT, **headers}, timeout=20.0, follow_redirects=True)
        return r.status_code, dict(r.headers), r.content

    @staticmethod
    def _http_robots(host_url: str) -> str | None:
        import httpx

        try:
            r = httpx.get(host_url + "/robots.txt", headers={"User-Agent": USER_AGENT}, timeout=20.0, follow_redirects=True)
        except Exception:  # noqa: BLE001 - unreadable: not allowed
            return None
        if r.status_code == 404:
            return ""  # no robots.txt: nothing is disallowed
        return r.text if r.status_code == 200 else None

    def allowed(self, page: CallPage) -> tuple[bool, str]:
        """(may this page be read now, why not)."""
        if not page.allowed_by.strip():
            return False, "no allowed_by note (the owner's decision or the publisher's terms)"
        u = urlparse(page.url)
        host = f"{u.scheme}://{u.netloc}"
        now = self.clock()
        got = self._rp.get(host)
        if got is None or now - got[0] > ROBOTS_TTL_S:
            txt = self._robots(host)
            rp = None
            if txt is not None:
                rp = robotparser.RobotFileParser()
                rp.parse(txt.splitlines())
            got = (now, rp)
            self._rp[host] = got
        if got[1] is None:
            return False, "robots.txt could not be read"
        if not got[1].can_fetch(USER_AGENT, page.url):
            return False, "robots.txt disallows it for our user agent"
        return True, ""

    def poll_once(self) -> list[CallObs]:
        out: list[CallObs] = []
        for pg in self.pages:
            now = self.clock()
            if now - self.last.get(pg.name, 0.0) < max(5.0, pg.interval_s):
                continue
            st = self.stats.setdefault(pg.name, {"fetches": 0, "changed": 0, "errors": 0, "calls": 0, "allowed": None, "why": ""})
            ok, why = self.allowed(pg)
            st["allowed"], st["why"] = ok, why
            self.last[pg.name] = now
            if not ok:
                continue
            host = urlparse(pg.url).netloc
            wait = 1.0 - (self.clock() - self.host_at.get(host, 0.0))
            if wait > 0:
                time.sleep(wait)
            self.host_at[host] = self.clock()
            hdr = {}
            e = self.etag.get(pg.name) or {}
            if e.get("etag"):
                hdr["If-None-Match"] = e["etag"]
            if e.get("lm"):
                hdr["If-Modified-Since"] = e["lm"]
            st["fetches"] += 1
            try:
                code, h, body = self._fetch(pg.url, hdr)
            except Exception:  # noqa: BLE001 - the next interval tries again
                st["errors"] += 1
                continue
            if code == 304:
                continue
            if code != 200:
                st["errors"] += 1
                continue
            hl = {k.lower(): v for k, v in (h or {}).items()}
            self.etag[pg.name] = {"etag": hl.get("etag", ""), "lm": hl.get("last-modified", "")}
            st["changed"] += 1
            ts = self.clock()
            try:
                calls = parse_winners(pg, body, ts)
            except Exception:  # noqa: BLE001 - an unreadable body is no call (and no retraction)
                st["errors"] += 1
                continue
            seen = self.seen.setdefault(pg.name, {})
            now_w = {c.race_key: c.winner for c in calls}
            for rk, w in now_w.items():
                if seen.get(rk) != w:
                    out.append(CallObs(rk, ts, "ap", w))
                    st["calls"] += 1
            for rk in [k for k in seen if k not in now_w]:
                out.append(CallObs(rk, ts, "ap", None))  # the page no longer marks it: a retraction
            self.seen[pg.name] = now_w
        return out
