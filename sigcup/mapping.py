"""Match tournament markets to Kalshi markets (race + party), with a confidence score.

Tournament titles are uniform: "Will the {Democratic|Republican|Independent} Party win the {race}?"
with race = "<State> Senate" | "<State> Governor" | "<ST>-<NN> House race" | "U.S. House" | "U.S. Senate".

Kalshi race events: SENATE{ST}-26 / KXSENATE{ST}-26NOV (title "<State> Senate winner?"),
GOVPARTY{ST}-26 ("<State> Governor winner?"), HOUSE{ST}{N}-26 / KXHOUSERACE-{ST}{NN}-26 /
KXHOUSE{ST}{N}-26 ("<ST>-<NN> House winner?"), CONTROLH-2026 / CONTROLS-2026.
Kalshi tickers are not trusted for the state (SENATELA-26 is Kentucky): the state comes
from the event title and is cross-checked against the market rules.

Output: data/mapping.csv. The first six columns are the brief's
(tournament_id, title, kalshi_ticker, kalshi_title, confidence, side_flip); extra
columns follow. Rows you edit by hand are preserved on re-runs (see merge_mappings).
"""

from __future__ import annotations

import csv
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable

STATES = {
    "Alabama": "AL", "Alaska": "AK", "Arizona": "AZ", "Arkansas": "AR", "California": "CA", "Colorado": "CO",
    "Connecticut": "CT", "Delaware": "DE", "Florida": "FL", "Georgia": "GA", "Hawaii": "HI", "Idaho": "ID",
    "Illinois": "IL", "Indiana": "IN", "Iowa": "IA", "Kansas": "KS", "Kentucky": "KY", "Louisiana": "LA",
    "Maine": "ME", "Maryland": "MD", "Massachusetts": "MA", "Michigan": "MI", "Minnesota": "MN",
    "Mississippi": "MS", "Missouri": "MO", "Montana": "MT", "Nebraska": "NE", "Nevada": "NV",
    "New Hampshire": "NH", "New Jersey": "NJ", "New Mexico": "NM", "New York": "NY", "North Carolina": "NC",
    "North Dakota": "ND", "Ohio": "OH", "Oklahoma": "OK", "Oregon": "OR", "Pennsylvania": "PA",
    "Rhode Island": "RI", "South Carolina": "SC", "South Dakota": "SD", "Tennessee": "TN", "Texas": "TX",
    "Utah": "UT", "Vermont": "VT", "Virginia": "VA", "Washington": "WA", "West Virginia": "WV",
    "Wisconsin": "WI", "Wyoming": "WY",
}
ABBR_TO_STATE = {v: k for k, v in STATES.items()}

CSV_COLUMNS = [
    "tournament_id", "title", "kalshi_ticker", "kalshi_title", "confidence", "side_flip",
    "exchange_id", "race_key", "party", "kalshi_event", "method", "alt_tickers", "notes",
]

# Put one of these in kalshi_ticker to mark "no Kalshi equivalent" by hand (blocks auto-fill).
NO_MAPPING = ("NONE", "-", "SKIP")

T_TITLE_RX = re.compile(r"^Will the (Democratic|Republican|Independent) Party win the (.+?)\??$")
PARTY_CODE = {"Democratic": "D", "Republican": "R", "Independent": "I"}


@dataclass
class TRace:
    race_key: str  # e.g. SEN:KY, GOV:AZ, HOUSE:PA-10, CTRL:H
    party: str  # D / R / I
    kind: str
    state: str | None = None
    district: str | None = None


def parse_tournament_title(title: str) -> TRace | None:
    m = T_TITLE_RX.match(title.strip())
    if not m:
        return None
    party = PARTY_CODE[m.group(1)]
    race = m.group(2).strip()
    if race == "U.S. House":
        return TRace("CTRL:H", party, "CTRL")
    if race == "U.S. Senate":
        return TRace("CTRL:S", party, "CTRL")
    hm = re.fullmatch(r"([A-Z]{2})-(\d{1,2}|AL) House race", race)
    if hm:
        st, d = hm.group(1), hm.group(2)
        d = "AL" if d == "AL" else f"{int(d):02d}"
        return TRace(f"HOUSE:{st}-{d}", party, "HOUSE", st, d)
    for suffix, kind in ((" Senate", "SEN"), (" Governor", "GOV")):
        if race.endswith(suffix):
            name = race[: -len(suffix)].strip()
            st = STATES.get(name)
            if st:
                return TRace(f"{kind}:{st}", party, kind, st)
    return None


@dataclass
class KCandidate:
    ticker: str
    event_ticker: str
    series_ticker: str
    race_key: str
    party: str | None  # D / R / I / None (named candidate, party unknown)
    title: str
    yes_sub_title: str
    open_interest: float
    mid: float | None
    notes: list[str] = field(default_factory=list)
    confidence_penalty: float = 0.0


def _f(x: Any) -> float | None:
    try:
        return None if x in (None, "") else float(x)
    except (TypeError, ValueError):
        return None


def kalshi_event_race_key(e: dict[str, Any]) -> tuple[str | None, list[str]]:
    """Race key from the event title (cross-checked with series/rules). Returns (key, notes)."""
    notes: list[str] = []
    series = e.get("series_ticker", "")
    title = (e.get("title") or "").strip()
    if series == "CONTROLH":
        return "CTRL:H", notes
    if series == "CONTROLS":
        return "CTRL:S", notes
    m = re.match(r"^([A-Z]{2})-(\d{1,2}|AL) House winner\?", title)
    if m:
        st, d = m.group(1), m.group(2)
        d = "AL" if d == "AL" else f"{int(d):02d}"
        return f"HOUSE:{st}-{d}", notes
    m = re.match(r"^(.+?) House winner\?", title)  # "Alaska House winner?" (at-large)
    if m and m.group(1) in STATES:
        return f"HOUSE:{STATES[m.group(1)]}-AL", notes
    for word, kind in (("Senate", "SEN"), ("Governor", "GOV")):
        m = re.match(rf"^(.+?) {word} winner\?", title)
        if m and m.group(1) in STATES:
            st = STATES[m.group(1)]
            # cross-check the series ticker's state code (SENATELA-26 is titled Kentucky)
            sm = re.match(r"^(KX)?(SENATE|GOVPARTY)([A-Z]{2})S?$", series)
            if sm and sm.group(3) != st:
                notes.append(f"ticker state {sm.group(3)} != title state {st}; using title/rules")
            if series.endswith("S") and re.match(r"^SENATE[A-Z]{2}S$", series):
                notes.append("special election series")
            return f"{kind}:{st}", notes
    return None, notes


def kalshi_market_party(m: dict[str, Any]) -> str | None:
    suffix = m.get("ticker", "").rsplit("-", 1)[-1]
    if suffix in ("D", "DEM"):
        return "D"
    if suffix in ("R", "GOP", "REP"):
        return "R"
    if suffix in ("I", "IND"):
        return "I"
    title = m.get("title") or ""
    if re.search(r"\bDemocrat", title):
        return "D"
    if re.search(r"\bRepublican", title):
        return "R"
    if re.search(r"\bIndependent|as an independent", title, re.I):
        return "I"
    return None


def rules_state_ok(m: dict[str, Any], race_key: str) -> bool:
    """For Senate/Governor, the rules text should name the state."""
    kind, _, rest = race_key.partition(":")
    if kind not in ("SEN", "GOV"):
        return True
    rules = m.get("rules_primary") or ""
    return ABBR_TO_STATE.get(rest, "~") in rules or ABBR_TO_STATE.get(rest, "~") in (m.get("title") or "")


def build_candidates(events: Iterable[dict[str, Any]]) -> dict[str, list[KCandidate]]:
    """race_key -> Kalshi candidate markets."""
    from .kalshi.reader import YEAR_SUFFIX_RX, is_2026_cycle

    out: dict[str, list[KCandidate]] = {}
    for e in events:
        if not is_2026_cycle(e):
            continue
        key, notes = kalshi_event_race_key(e)
        if not key:
            continue
        if not YEAR_SUFFIX_RX.search(e.get("event_ticker", "")):
            notes = notes + [f"ticker {e['event_ticker']} labelled by term; rules/sub-title say the 2026 election"]
        for m in e.get("markets") or []:
            if m.get("status") not in (None, "active", "open", "initialized"):
                continue
            party = kalshi_market_party(m)
            bid, ask = _f(m.get("yes_bid_dollars")), _f(m.get("yes_ask_dollars"))
            if bid is not None and bid <= 0:
                bid = None
            if ask is not None and ask >= 1:
                ask = None
            mid = (bid + ask) / 2 if bid is not None and ask is not None else None
            c = KCandidate(
                ticker=m["ticker"],
                event_ticker=e["event_ticker"],
                series_ticker=e.get("series_ticker", ""),
                race_key=key,
                party=party,
                title=m.get("title") or "",
                yes_sub_title=m.get("yes_sub_title") or "",
                open_interest=_f(m.get("open_interest_fp")) or 0.0,
                mid=mid,
                notes=list(notes),
            )
            if notes:
                c.confidence_penalty += 0.05
            if not rules_state_ok(m, key):
                c.notes.append("rules text does not name the state")
                c.confidence_penalty += 0.2
            out.setdefault(key, []).append(c)
    return out


@dataclass
class MappingRow:
    tournament_id: str
    title: str
    kalshi_ticker: str = ""
    kalshi_title: str = ""
    confidence: float | str = ""
    side_flip: int = 0
    exchange_id: str = ""
    race_key: str = ""
    party: str = ""
    kalshi_event: str = ""
    method: str = "auto"
    alt_tickers: str = ""
    notes: str = ""

    def as_csv(self) -> dict[str, Any]:
        d = asdict(self)
        if isinstance(d["confidence"], float):
            d["confidence"] = f"{d['confidence']:.2f}"
        return d


def _event_oi(cands: list[KCandidate], event: str) -> float:
    return sum(c.open_interest for c in cands if c.event_ticker == event)


def match_one(tr: TRace, cands: list[KCandidate]) -> tuple[KCandidate | None, float, int, list[str], list[str]]:
    """Return (candidate, confidence, side_flip, notes, alternatives)."""
    notes: list[str] = []
    if not cands:
        return None, 0.0, 0, ["no Kalshi event for this race"], []
    events = sorted({c.event_ticker for c in cands}, key=lambda ev: -_event_oi(cands, ev))
    best_event = events[0]
    alts = [ev for ev in events[1:]]
    if alts:
        notes.append(f"{len(events)} Kalshi events for this race; chose most open interest ({best_event})")
    in_event = [c for c in cands if c.event_ticker == best_event]
    direct = [c for c in in_event if c.party == tr.party]
    if len(direct) == 1:
        c = direct[0]
        conf = 1.0 - c.confidence_penalty - (0.05 if alts else 0.0)
        if tr.party == "I":
            conf = min(conf, 0.95)
            if "independent" in c.title.lower() and "as an independent" in c.title.lower():
                conf = min(conf, 0.85)
        return c, round(conf, 2), 0, notes + c.notes, [x.ticker for x in cands if x.event_ticker in alts and x.party == tr.party]
    if len(direct) > 1:
        notes.append("several Kalshi markets for this party; picked largest open interest")
        c = max(direct, key=lambda x: x.open_interest)
        return c, 0.7, 0, notes, [x.ticker for x in direct if x is not c]
    # Independent: a named candidate with no party label is the only option.
    if tr.party == "I":
        named = [c for c in in_event if c.party is None]
        if len(named) == 1:
            c = named[0]
            return c, 0.6, 0, notes + [f"Independent mapped to named candidate '{c.yes_sub_title}' - verify"], []
        if len(named) > 1:
            return None, 0.0, 0, notes + ["several named non-major candidates; map by hand"], [c.ticker for c in named]
        return None, 0.0, 0, notes + ["no independent market on Kalshi"], []
    # Complement: only valid in a strictly two-way Kalshi event (D and R only).
    other = "R" if tr.party == "D" else "D"
    parties = {c.party for c in in_event}
    opp = [c for c in in_event if c.party == other]
    if len(opp) == 1 and parties == {other}:
        return opp[0], 0.8, 1, notes + ["only the opposite party is listed; FV = 1 - Kalshi"], []
    return None, 0.0, 0, notes + ["party not found in Kalshi event"], []


def auto_map(tournament_markets: Iterable[Any], kalshi_events: Iterable[dict[str, Any]]) -> list[MappingRow]:
    """tournament_markets: objects with .market_id, .title, .exchange_id (Market) or dicts."""
    cands = build_candidates(kalshi_events)
    rows: list[MappingRow] = []
    for tm in tournament_markets:
        mid = str(getattr(tm, "market_id", None) or tm["id"])
        title = getattr(tm, "title", None) or tm["title"]
        ex = getattr(tm, "exchange_id", None) or (tm.get("exchanges") or [{}])[0].get("id", "")
        row = MappingRow(tournament_id=mid, title=title, exchange_id=str(ex))
        tr = parse_tournament_title(title)
        if tr is None:
            row.notes = "title not recognised; map by hand"
            rows.append(row)
            continue
        row.race_key, row.party = tr.race_key, tr.party
        c, conf, flip, notes, alts = match_one(tr, cands.get(tr.race_key, []))
        if c is not None:
            row.kalshi_ticker = c.ticker
            row.kalshi_title = f"{c.title} [{c.yes_sub_title}]"
            row.confidence = conf
            row.side_flip = flip
            row.kalshi_event = c.event_ticker
        row.alt_tickers = ";".join(alts)
        row.notes = "; ".join(notes)
        rows.append(row)
    rows.sort(key=_sort_key)
    return rows


def _sort_key(r: MappingRow) -> tuple:
    kind_order = {"CTRL": 0, "SEN": 1, "GOV": 2, "HOUSE": 3}
    kind = r.race_key.split(":")[0] if r.race_key else "ZZZ"
    return (kind_order.get(kind, 9), r.race_key, {"D": 0, "R": 1, "I": 2}.get(r.party, 3), r.tournament_id)


# ---------------------------------------------------------------------- CSV I/O + merge
def read_mapping(path: str | Path) -> list[MappingRow]:
    p = Path(path)
    if not p.exists():
        return []
    rows = []
    with open(p, newline="", encoding="utf-8") as fh:
        for d in csv.DictReader(fh):
            conf_s = (d.get("confidence") or "").strip()
            try:
                conf: float | str = float(conf_s) if conf_s else ""
            except ValueError:
                conf = ""
            flip_s = (d.get("side_flip") or "0").strip().lower()
            rows.append(
                MappingRow(
                    tournament_id=(d.get("tournament_id") or "").strip(),
                    title=d.get("title") or "",
                    kalshi_ticker=(d.get("kalshi_ticker") or "").strip(),
                    kalshi_title=d.get("kalshi_title") or "",
                    confidence=conf,
                    side_flip=1 if flip_s in ("1", "true", "yes", "y") else 0,
                    exchange_id=(d.get("exchange_id") or "").strip(),
                    race_key=(d.get("race_key") or "").strip(),
                    party=(d.get("party") or "").strip(),
                    kalshi_event=(d.get("kalshi_event") or "").strip(),
                    method=(d.get("method") or "manual").strip() or "manual",
                    alt_tickers=d.get("alt_tickers") or "",
                    notes=d.get("notes") or "",
                )
            )
    return rows


def write_mapping(path: str | Path, rows: list[MappingRow]) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=CSV_COLUMNS, lineterminator="\n")
        w.writeheader()
        for r in rows:
            w.writerow(r.as_csv())


def merge_mappings(auto: list[MappingRow], existing: list[MappingRow], force: bool = False) -> tuple[list[MappingRow], list[str]]:
    """Keep hand edits: an existing non-empty kalshi_ticker that differs from the auto
    result (or is marked method=manual) wins, unless force=True."""
    log: list[str] = []
    old = {r.tournament_id: r for r in existing}
    out: list[MappingRow] = []
    for a in auto:
        e = old.pop(a.tournament_id, None)
        if e is None or force:
            out.append(a)
            continue
        if e.kalshi_ticker and (e.method == "manual" or e.kalshi_ticker != a.kalshi_ticker):
            e.method = "manual"
            if e.confidence == "":
                e.confidence = 1.0
            e.exchange_id = e.exchange_id or a.exchange_id
            e.race_key = e.race_key or a.race_key
            e.party = e.party or a.party
            if a.kalshi_ticker and a.kalshi_ticker != e.kalshi_ticker:
                log.append(f"kept manual {e.tournament_id} -> {e.kalshi_ticker} (auto suggests {a.kalshi_ticker})")
            out.append(e)
        else:
            out.append(a)
    for e in old.values():  # rows for markets no longer listed: keep, flagged
        e.notes = (e.notes + "; " if e.notes else "") + "market not in current list"
        out.append(e)
        log.append(f"kept row for unlisted market {e.tournament_id}")
    out.sort(key=_sort_key)
    return out, log


def coverage(rows: list[MappingRow], min_conf: float) -> dict[str, int]:
    usable = sum(1 for r in rows if r.kalshi_ticker and isinstance(r.confidence, float) and r.confidence >= min_conf)
    suggested = sum(1 for r in rows if r.kalshi_ticker and isinstance(r.confidence, float) and r.confidence < min_conf)
    return {
        "markets": len(rows),
        "matched": usable,
        "below_threshold": suggested,
        "unmatched": sum(1 for r in rows if not r.kalshi_ticker),
    }


def load_usable(path: str | Path, min_conf: float) -> dict[str, MappingRow]:
    """tournament_id -> row, only rows with a ticker and confidence >= min_conf."""
    out = {}
    for r in read_mapping(path):
        if r.kalshi_ticker.upper() in NO_MAPPING:
            continue
        if r.kalshi_ticker and isinstance(r.confidence, float) and r.confidence >= min_conf:
            out[r.tournament_id] = r
    return out
