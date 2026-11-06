"""Election night (10-04 eight-hour orders, phase 4a; branch only, no trading deploy): pollers for the official state
results pages, in poll-closing order.

Each state is a Source: its official page (a URL template, filled with the election's date and ids from the state's test
page before the night), its adapter (the page's format -> rows of contest, candidate, party, votes, reporting), and its
poll close (ET). A Poller fetches each source no more often than its interval and never faster than once a second
per host; it sends conditional GETs (ETag / Last-Modified) so an unchanged page costs nothing; it starts a source's
polling 10 minutes before its first poll close; every fetched body is written to a JSON-lines recording (the rehearsal
replays it) with the fetch time; parsed rows become ResultObs per race (enr.rows / enr.clarity_summary). Nothing here
places orders: the observations go to the consolidator and the shadow (results/shadow.py).

Formats (adapters):
  * clarity  - Clarity/Scytl ENR summary.json (and current_ver.txt for the version): enr.clarity_summary.
  * ncsbe    - North Carolina's election-night results file (tab-separated: County, Contest Name, Choice, Choice Party,
               Total Votes, ...), the precinct-sorted file on the state's dl.ncsbe.gov bucket, summed by contest.
  * pa       - Pennsylvania's electionreturns.pa.gov JSON (a JSON string holding the results: Election > Statewide >
               candidates with votes and party), read tolerantly.
  * rows_csv / rows_json - a generic flattener for any CSV or JSON list with configurable column names.
  * tx_enr   - Texas's Civix results service, one election's JSON (10-07 A39: read on the 2026 Republican primary, 53813):
               base64 sections by office type, each {OffType, Races: [{N, T, Candidates: [{N, P, V, EV, PE}]}]}; the
               election-wide reporting in Home (PollingReporting PLR / PLT).
  * ak_pdf   - Alaska's election summary PDF (10-07 A40: A27's parse, results/akpdf.py; needs PyMuPDF where it runs).
Which states use which, and whether the format is verified against a live page, is in STATES (status field) and in
docs/ELECTION_NIGHT_PROTO.md.
"""
from __future__ import annotations

import csv
import io
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from . import enr


@dataclass
class Source:
    state: str
    url: str  # filled in from the state's test page before the night ({date} etc.)
    fmt: str  # clarity | ncsbe | pa | rows_csv | rows_json | none
    close_et: str  # first poll close, ET "HH:MM"
    interval_s: float = 30.0
    status: str = "unverified"  # verified | unverified | none (no official live statewide feed: AP)
    note: str = ""
    cols: dict[str, str] = field(default_factory=dict)  # rows_csv / rows_json column names


# poll-closing order (ET): GA, NC, OH; ME, NH, PA, MI, TX; AZ, IA, KS, NE, WI; NV, AK
STATES: list[Source] = [
    Source("GA", "https://results.sos.ga.gov/cdn/results/Georgia/export-{election}.json", "rows_json", "19:00",
           status="unverified", note="Georgia's election-night reporting (Enhanced Voting) exports JSON per election; the "
           "column names and the export path come from the 2026 test page",
           cols={"contest": "ballotName", "candidate": "name", "party": "politicalParty", "votes": "voteCount",
                 "reporting": "precinctsReporting", "total": "precinctsParticipating"}),
    Source("NC", "https://s3.amazonaws.com/dl.ncsbe.gov/ENRS/{date_us}/results_pct_{date}.zip", "ncsbe", "19:30",
           status="unverified", note="the NCSBE election-night file (zip of a tab-separated file), refreshed through the night"),
    Source("OH", "https://liveresults.ohiosos.gov/Api/v1/download?filename={file}", "rows_csv", "19:30",
           status="unverified", note="Ohio's live results download (CSV); the filename from the 2026 test page"),
    Source("ME", "", "none", "20:00", status="none",
           note="Maine posts results after the night (town spreadsheets): no official live statewide feed - AP"),
    Source("NH", "", "none", "20:00", status="none",
           note="New Hampshire reports town by town after polls close; no official live statewide feed - AP"),
    Source("PA", "https://www.electionreturns.pa.gov/api/ElectionReturn/GetCountyBreak?officeId={office}&districtId={district}"
           "&methodName=GetCountyBreak&electionid={election}&electiontype=G&isactive=1", "pa", "20:00",
           status="unverified", note="Pennsylvania's election returns JSON (one call per office and district)"),
    Source("MI", "https://mielections.us/election/results/{election}_CENR.json", "rows_json", "20:00",
           status="unverified", note="Michigan's election-night results data file; path from the 2026 test page"),
    Source("TX", "https://goelect.txelections.civixapps.com/api-ivis-system/api/s3/enr/election/{election}", "tx_enr", "20:00",
           status="verified", note="Texas's results service (Civix), one election's JSON, 1.8 MB for the 2026 primary "
           "(10-07 A39: the Republican primary 53813 read and parsed, no check). The general is election 53815 in "
           "api-ivis-system/api/s3/enr/electionConstants (2.9 KB; its flag O turns from N when it opens)"),
    Source("AZ", "https://results.arizona.vote/api/{election}/results.json", "rows_json", "21:00",
           status="unverified", note="Arizona's results site; data path from the 2026 test page"),
    Source("IA", "https://results.enr.clarityelections.com/IA/{election}/{version}/json/en/summary.json", "clarity", "21:00",
           status="unverified", note="Clarity ENR: current_ver.txt gives {version}; the parser handles summary.json"),
    Source("KS", "https://results.enr.clarityelections.com/KS/{election}/{version}/json/en/summary.json", "clarity", "21:00",
           status="unverified", note="Kansas's statewide page; Clarity if the 2026 test page is on it, else rows_json"),
    Source("NE", "https://electionresults.nebraska.gov/api/{election}/results", "rows_json", "21:00",
           status="unverified", note="Nebraska's results site; data path from the 2026 test page"),
    Source("WI", "", "none", "21:00", status="none",
           note="Wisconsin's Elections Commission posts no live statewide results (counties do) - AP or county pages"),
    Source("NV", "https://silverstateelection.nv.gov/{path}.json", "rows_json", "22:00",
           status="unverified", note="Nevada's Silver State Election results (JSON); paths from the 2026 test page"),
    Source("AK", "https://www.elections.alaska.gov/results/{election}/ElectionSummaryReportRPT.pdf", "ak_pdf", "00:00",
           interval_s=300.0, status="verified", note="Alaska's election summary PDF, the file its results index links (10-07 "
           "A40: A27's parse read every version of 26REAA - 33 contests, 80 rows, nothing missed; there is no .txt). The "
           "site's cache holds a new count back up to about 13 minutes, so every 5 minutes is enough. First choices "
           "only: ranked-choice tabulation comes later (not called from them). Needs PyMuPDF in the venv"),
]


def parse(src: Source, body: bytes, ts: float) -> list[enr.ResultObs]:
    """One fetched body -> the races it reports (ResultObs). Unknown shapes return [] (the recording still keeps it)."""
    if src.fmt == "clarity":
        return enr.clarity_summary(src.state, json.loads(body.decode("utf-8")), ts, source=f"official:{src.state}")
    if src.fmt == "ncsbe":
        return enr.rows(src.state, ncsbe_rows(body), ts, source=f"official:{src.state}")
    if src.fmt == "pa":
        return enr.rows(src.state, pa_rows(body), ts, source=f"official:{src.state}")
    if src.fmt == "rows_csv":
        return enr.rows(src.state, rows_csv(body, src.cols), ts, source=f"official:{src.state}")
    if src.fmt == "rows_json":
        return enr.rows(src.state, rows_json(body, src.cols), ts, source=f"official:{src.state}")
    if src.fmt == "tx_enr":
        return enr.rows(src.state, tx_enr_rows(body), ts, source=f"official:{src.state}")
    if src.fmt == "ak_pdf":
        from . import akpdf

        return enr.rows(src.state, akpdf.rows(body), ts, source=f"official:{src.state}")
    return []


TX_SKIP = ("Version", "Home", "Lookups", "OfficeSummary", "Race", "ReportList")  # (sections that are not office types)


def tx_enr_rows(body: bytes) -> list[dict]:
    """Texas's Civix results for one election (10-07 A39): the JSON's office-type sections are base64 JSON
    {OffType, Races: [{N (the race), T (its total), Candidates: [{N, P (party), V (votes), ...}]}]}; the reporting is the
    election's own (Home: polling places reporting PLR of PLT). -> rows for enr.rows."""
    import base64

    d: Any = json.loads(body.decode("utf-8"))

    def dec(v: Any) -> Any:
        return json.loads(base64.b64decode(v)) if isinstance(v, str) else v

    home = dec(d.get("Home")) if d.get("Home") else {}
    pr = (home or {}).get("PollingReporting") or {}
    rep, tot = pr.get("PLR"), pr.get("PLT")
    out = []
    for k, v in d.items():
        if k in TX_SKIP:
            continue
        try:
            sec = dec(v)
        except Exception:  # noqa: BLE001 - not a section of races
            continue
        if not isinstance(sec, dict) or not isinstance(sec.get("Races"), list):
            continue
        for r in sec["Races"]:
            contest = " ".join(str(r.get("N") or "").split())
            for c in r.get("Candidates") or []:
                out.append({"contest": contest, "candidate": " ".join(str(c.get("N") or "").split()),
                            "party": str(c.get("P") or ""), "votes": float(c.get("V") or 0), "reporting": rep, "total": tot})
    return out


def ncsbe_rows(body: bytes) -> list[dict]:
    """North Carolina's results file: a zip holding one tab-separated file, or the file itself. Summed by contest and
    choice over counties and precincts."""
    import zipfile

    data = body
    if body[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(body)) as z:
            name = next(n for n in z.namelist() if n.lower().endswith((".txt", ".csv", ".tsv")))
            data = z.read(name)
    text = data.decode("utf-8", errors="replace")
    rd = csv.DictReader(io.StringIO(text), delimiter="\t")
    tot: dict[tuple[str, str, str], float] = {}
    for r in rd:
        k = (str(r.get("Contest Name") or "").strip(), str(r.get("Choice") or "").strip(), str(r.get("Choice Party") or "").strip())
        try:
            v = float(str(r.get("Total Votes") or "0").replace(",", ""))
        except ValueError:
            continue
        tot[k] = tot.get(k, 0.0) + v
    return [{"contest": c, "candidate": ch, "party": p, "votes": v, "reporting": None, "total": None}
            for (c, ch, p), v in tot.items()]


def pa_rows(body: bytes) -> list[dict]:
    """Pennsylvania's returns: the response is a JSON string that holds JSON (read either way), Election > {office: [
    {candidate rows with Votes / PartyName ...}]} - field names read tolerantly."""
    d: Any = json.loads(body.decode("utf-8"))
    if isinstance(d, str):
        d = json.loads(d)
    out = []

    def walk(x, contest=None):
        if isinstance(x, dict):
            name = x.get("OfficeName") or x.get("Office") or contest
            if any(k in x for k in ("Votes", "votes", "VoteCount")) and any(k in x for k in ("CandidateName", "Name", "name")):
                out.append({"contest": str(name or ""), "candidate": str(x.get("CandidateName") or x.get("Name") or x.get("name")),
                            "party": str(x.get("PartyName") or x.get("Party") or x.get("party") or ""),
                            "votes": float(str(x.get("Votes") or x.get("votes") or x.get("VoteCount") or 0).replace(",", "")),
                            "reporting": x.get("PrecinctsReporting"), "total": x.get("TotalPrecincts")})
                return
            for k, v in x.items():
                walk(v, name if name else (k if isinstance(k, str) else contest))
        elif isinstance(x, list):
            for v in x:
                walk(v, contest)

    walk(d)
    return out


def _cols(cols: dict[str, str]) -> dict[str, str]:
    base = {"contest": "contest", "candidate": "candidate", "party": "party", "votes": "votes", "reporting": "reporting",
            "total": "total"}
    base.update(cols or {})
    return base


def rows_csv(body: bytes, cols: dict[str, str]) -> list[dict]:
    c = _cols(cols)
    rd = csv.DictReader(io.StringIO(body.decode("utf-8", errors="replace")))
    return [{k: r.get(v) for k, v in c.items()} for r in rd]


def rows_json(body: bytes, cols: dict[str, str]) -> list[dict]:
    c = _cols(cols)
    d: Any = json.loads(body.decode("utf-8"))
    items: list = []

    def walk(x):
        if isinstance(x, list):
            for v in x:
                walk(v)
        elif isinstance(x, dict):
            if c["votes"] in x and c["candidate"] in x:
                items.append(x)
            else:
                for v in x.values():
                    walk(v)

    walk(d)
    return [{k: it.get(v) for k, v in c.items()} for it in items]


class Poller:
    """Fetches the sources on their intervals (from 10 min before each first poll close), one request a second per host
    at most, with conditional GETs; records every changed body; returns the new observations."""

    def __init__(self, sources: list[Source], fill: dict[str, dict[str, str]], record: str | Path | None = None,
                 fetch: Callable[[str, dict], tuple[int, dict, bytes]] | None = None, clock: Callable[[], float] = time.time,
                 open_from: dict[str, float] | None = None):
        self.sources = [s for s in sources if s.url and s.fmt != "none"]
        self.fill = fill  # state -> template values (date, election, version ...)
        self.record = Path(record) if record else None
        self._fetch = fetch or self._http
        self.clock = clock
        self.open_from = open_from or {}  # state -> epoch from which it is polled (poll close - 10 min)
        self.last: dict[str, float] = {}
        self.host_at: dict[str, float] = {}
        self.etag: dict[str, dict[str, str]] = {}
        self.stats: dict[str, dict[str, int]] = {}

    @staticmethod
    def _http(url: str, headers: dict) -> tuple[int, dict, bytes]:
        import httpx

        r = httpx.get(url, headers={"User-Agent": "sigcup-results/1.0", **headers}, timeout=20.0, follow_redirects=True)
        return r.status_code, dict(r.headers), r.content

    def due(self, now: float) -> list[Source]:
        return [s for s in self.sources if now >= self.open_from.get(s.state, 0.0)
                and now - self.last.get(s.state, 0.0) >= s.interval_s]

    def poll_once(self) -> list[enr.ResultObs]:
        out: list[enr.ResultObs] = []
        for s in self.due(self.clock()):
            try:
                url = s.url.format(**self.fill.get(s.state, {}))
            except KeyError:
                continue  # not filled in yet (no test page read)
            host = urlparse(url).netloc
            wait = 1.0 - (self.clock() - self.host_at.get(host, 0.0))
            if wait > 0:
                time.sleep(wait)
            self.host_at[host] = self.clock()
            self.last[s.state] = self.clock()
            st = self.stats.setdefault(s.state, {"fetches": 0, "changed": 0, "errors": 0, "rows": 0})
            st["fetches"] += 1
            hdr = {}
            e = self.etag.get(s.state) or {}
            if e.get("etag"):
                hdr["If-None-Match"] = e["etag"]
            if e.get("lm"):
                hdr["If-Modified-Since"] = e["lm"]
            try:
                code, h, body = self._fetch(url, hdr)
            except Exception:  # noqa: BLE001 - the next interval tries again
                st["errors"] += 1
                continue
            if code == 304:
                continue
            if code != 200:
                st["errors"] += 1
                continue
            hl = {k.lower(): v for k, v in (h or {}).items()}
            self.etag[s.state] = {"etag": hl.get("etag", ""), "lm": hl.get("last-modified", "")}
            st["changed"] += 1
            ts = self.clock()
            if self.record is not None:
                with open(self.record, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"ts": ts, "kind": "page", "state": s.state, "fmt": s.fmt, "url": url,
                                         "body": body.decode("utf-8", errors="replace")}) + "\n")
            try:
                obs = parse(s, body, ts)
            except Exception:  # noqa: BLE001 - recorded; the adapter is fixed from the recording
                st["errors"] += 1
                continue
            st["rows"] += len(obs)
            out += obs
        return out
