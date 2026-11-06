"""Election-night prototype (overnight orders 10-03 Phase 7; branch only, not deployed): each race -> its markets.

data/mapping.csv gives every tournament market its race_key (HOUSE:FL-13, SEN:AZ, GOV:AZ, CTRL:H) and party (D / R);
a race's two markets are its D and R contracts. An official results page names a contest in its own words ("U.S.
Representative in Congress, District 13", "United States Senator", "Governor and Lieutenant Governor"); contest_key()
turns that name plus the page's state into the race_key, so a results row lands on the right two markets.
"""
from __future__ import annotations

import csv
import re
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

_HOUSE = re.compile(r"(u\.?\s*s\.?|united\s+states|us)?\s*(house|representative|rep\.?|congress)", re.I)
_DIST = re.compile(r"(?:district|dist\.?|cd)\s*(?:no\.?\s*)?(\d{1,2})\b|\b(\d{1,2})(?:st|nd|rd|th)\s+(?:congressional\s+)?district", re.I)
_SENATE = re.compile(r"(u\.?\s*s\.?|united\s+states|us)\s*senat", re.I)
# a "governor" not preceded by "lieutenant" / "lt." ("Governor and Lieutenant Governor" yes, "Lieutenant Governor" no)
_GOV = re.compile(r"(?<!lieutenant )(?<!lt\. )(?<!lt )\bgovernor\b", re.I)
_STATE_LEG = re.compile(r"\bstate\s+(senat|house|representative|assembl)|\bassembly\b|\bdelegates\b", re.I)
AT_LARGE = {"AK", "DE", "ND", "SD", "VT", "WY"}  # (one House seat: a contest named with no district is the at-large race)


@dataclass
class Race:
    key: str  # HOUSE:FL-13 | SEN:AZ | GOV:AZ
    office: str  # H | S | G
    state: str
    district: int | None
    markets: dict[str, str] = field(default_factory=dict)  # party (D/R) -> exchange id
    titles: dict[str, str] = field(default_factory=dict)  # party -> tournament market title


def parse_key(key: str) -> tuple[str, str, int | None] | None:
    m = re.fullmatch(r"HOUSE:([A-Z]{2})-(\d{1,2})", key)
    if m:
        return "H", m.group(1), int(m.group(2))
    m = re.fullmatch(r"(SEN|GOV):([A-Z]{2})(?:-[A-Z0-9]+)?", key)
    if m:
        return ("S" if m.group(1) == "SEN" else "G"), m.group(2), None
    return None


def load(path: str | Path | None = None) -> dict[str, Race]:
    """race_key -> Race (House, Senate and Governor races with both a D and an R market; control markets left out)."""
    out: dict[str, Race] = {}
    with open(path or ROOT / "data" / "mapping.csv", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            k = (r.get("race_key") or "").strip()
            pk = parse_key(k)
            if pk is None or r.get("party") not in ("D", "R") or not r.get("exchange_id"):
                continue
            race = out.setdefault(k, Race(k, pk[0], pk[1], pk[2]))
            race.markets[r["party"]] = str(r["exchange_id"])
            race.titles[r["party"]] = r.get("title") or ""
    return {k: v for k, v in out.items() if len(v.markets) == 2}


def contest_key(state: str, name: str) -> str | None:
    """The race_key an official page's contest name means in `state`, or None (state legislature, local, a ballot
    measure, a primary...). Conservative: an unclear name maps to nothing rather than to the wrong race."""
    st = state.strip().upper()
    nm = " ".join(name.split())
    if _STATE_LEG.search(nm):
        return None
    if _SENATE.search(nm):
        return f"SEN:{st}"
    if _GOV.search(nm):
        return f"GOV:{st}"
    if _HOUSE.search(nm):
        d = _DIST.search(nm)
        if d:
            n = int(d.group(1) or d.group(2))
            return f"HOUSE:{st}-{n:02d}"
        if re.search(r"at[\s-]+large", nm, re.I) or st in AT_LARGE:
            return f"HOUSE:{st}-01"
    return None
