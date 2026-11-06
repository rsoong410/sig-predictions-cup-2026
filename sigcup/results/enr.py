"""Election-night prototype (Phase 7, branch only): official state results pages -> per-race vote observations.

Two input shapes, both normalized to ResultObs (race_key, D votes, R votes, other, share of precincts reporting):
  * clarity_summary(): a Clarity/Scytl ENR summary JSON (many counties and several states - CO, IA, SC in our set -
    publish on it). Field names are read tolerantly ("C"/"contest", "CH"/"choices", "P"/"parties", "V"/"votes",
    "PR"/"TP" precincts) because they must be verified on the 2026 test pages before the night.
  * rows(): a state page already flattened into rows (contest, candidate, party, votes, reporting, total) - the shape
    each small per-state adapter (FL, VA, PA, TX, MN, KY ...) produces from its JSON/CSV/HTML.
A candidate on several party lines (NY fusion) counts once, under its major party. Contests that do not map to one of
our races (racemap.contest_key) are dropped.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from . import racemap

DEM = ("dem", "democratic", "democrat", "d", "dfl")  # (MN: Democratic-Farmer-Labor)
REP = ("rep", "republican", "gop", "r")


def party_of(p: str | None) -> str:
    s = (p or "").strip().lower().rstrip(".")
    if s in DEM or s.startswith("democrat"):
        return "D"
    if s in REP or s.startswith("republican"):
        return "R"
    return "O"


@dataclass
class ResultObs:
    race_key: str
    ts: float
    source: str
    d: float
    r: float
    other: float
    reporting: float | None  # share of precincts (or of expected ballots) reporting, 0-1
    contest: str = ""

    @property
    def counted(self) -> float:
        return self.d + self.r + self.other

    @property
    def leader(self) -> str | None:
        return None if self.d == self.r else ("D" if self.d > self.r else "R")


def _combine(state: str, ts: float, source: str, contest: str, cands: list[tuple[str, str, float]],
             reporting: float | None) -> ResultObs | None:
    key = racemap.contest_key(state, contest)
    if key is None:
        return None
    by_cand: dict[str, list] = defaultdict(lambda: ["O", 0.0])
    for name, party, votes in cands:
        c = by_cand[(name or "").strip().lower()]
        pp = party_of(party)
        if pp != "O":
            c[0] = pp  # a major-party line decides the candidate's side (fusion lines add to it)
        c[1] += float(votes or 0)
    tot = {"D": 0.0, "R": 0.0, "O": 0.0}
    for side, v in by_cand.values():
        tot[side] += v
    return ResultObs(key, ts, source, tot["D"], tot["R"], tot["O"], reporting, contest)


def _get(d: dict, *names, default=None):
    for n in names:
        if n in d and d[n] is not None:
            return d[n]
    return default


def clarity_summary(state: str, payload: list, ts: float, source: str = "clarity") -> list[ResultObs]:
    out = []
    for c in payload or []:
        if not isinstance(c, dict):
            continue
        name = str(_get(c, "C", "contest", "name", default=""))
        ch = _get(c, "CH", "choices", default=[]) or []
        pa = _get(c, "P", "parties", default=[]) or []
        vo = _get(c, "V", "votes", default=[]) or []
        pr, tp = _get(c, "PR", "precincts_reporting"), _get(c, "TP", "precincts_total")
        rep = (float(pr) / float(tp)) if pr is not None and tp else None
        cands = [(ch[i] if i < len(ch) else f"#{i}", pa[i] if i < len(pa) else "", vo[i] if i < len(vo) else 0)
                 for i in range(max(len(ch), len(vo)))]
        o = _combine(state, ts, source, name, cands, rep)
        if o is not None:
            out.append(o)
    return out


def rows(state: str, data: list[dict], ts: float, source: str) -> list[ResultObs]:
    by_contest: dict[str, dict] = {}
    for r in data or []:
        c = by_contest.setdefault(str(r.get("contest") or ""), {"cands": [], "rep": None})
        c["cands"].append((str(r.get("candidate") or ""), str(r.get("party") or ""), float(r.get("votes") or 0)))
        if r.get("reporting") is not None and r.get("total"):
            c["rep"] = float(r["reporting"]) / float(r["total"])
    out = []
    for name, c in by_contest.items():
        o = _combine(state, ts, source, name, c["cands"], c["rep"])
        if o is not None:
            out.append(o)
    return out
