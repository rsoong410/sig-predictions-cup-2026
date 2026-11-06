import json

import pytest

from sigcup.demo import load_kalshi_events, load_public_markets
from sigcup.mapping import (
    MappingRow,
    auto_map,
    coverage,
    load_usable,
    merge_mappings,
    parse_tournament_title,
    read_mapping,
    write_mapping,
)


@pytest.fixture(scope="module")
def rows():
    return {r.tournament_id: r for r in auto_map(load_public_markets(), load_kalshi_events())}


def test_title_parsing():
    t = parse_tournament_title("Will the Republican Party win the NH-01 House race?")
    assert (t.race_key, t.party) == ("HOUSE:NH-01", "R")
    assert parse_tournament_title("Will the Democratic Party win the U.S. Senate?").race_key == "CTRL:S"
    assert parse_tournament_title("Will the Independent Party win the Rhode Island Governor?").race_key == "GOV:RI"
    assert parse_tournament_title("Will the Democratic Party win the New Hampshire Senate?").race_key == "SEN:NH"
    assert parse_tournament_title("Will it rain?") is None


def test_fixture_coverage(rows):
    cov = coverage(list(rows.values()), 0.7)
    assert cov == {"markets": 237, "matched": 236, "below_threshold": 1, "unmatched": 0}


@pytest.mark.parametrize("mid,ticker", [
    ("151", "CONTROLH-2026-D"), ("154", "CONTROLS-2026-R"),
    ("266", "SENATELA-26-D"),  # Kentucky lives under a mislabelled LA ticker
    ("268", "KXSENATELA-26NOV-D"),  # Louisiana
    ("303", "GOVPARTYKS-27-D"),  # Kansas 2026 race labelled by term start
    ("373", "GOVPARTYNH-28-R"),
    ("276", "SENATEMT-26-IND"), ("280", "SENATENE-26-DOSB"),
    ("354", "SENATEFLS-26-D"),
])
def test_specific_matches(rows, mid, ticker):
    assert rows[mid].kalshi_ticker == ticker
    assert rows[mid].side_flip == 0


def test_ri_independent_needs_review(rows):
    r = rows["191"]
    assert r.kalshi_ticker == "GOVPARTYRI-26-KBLO" and r.confidence < 0.7


def test_every_match_is_same_state_and_party(rows):
    for r in rows.values():
        if not r.kalshi_ticker:
            continue
        party = r.kalshi_ticker.rsplit("-", 1)[-1]
        if r.party in ("D", "R"):
            assert party == r.party, r


def test_side_flip_when_only_opposite_party_listed():
    ev = [{"event_ticker": "SENATEZZ-26", "series_ticker": "SENATEWY", "title": "Wyoming Senate winner?",
           "sub_title": "In 2026", "category": "Elections",
           "markets": [{"ticker": "SENATEWY-26-R", "title": "Will Republicans win the Senate race in Wyoming?",
                        "rules_primary": "Senator of Wyoming", "status": "active", "yes_bid_dollars": "0.97",
                        "yes_ask_dollars": "0.98"}]}]
    mk = [{"id": "1", "title": "Will the Democratic Party win the Wyoming Senate?", "exchanges": [{"id": "9"}]}]
    r = auto_map(mk, ev)[0]
    assert r.kalshi_ticker == "SENATEWY-26-R" and r.side_flip == 1 and r.confidence == 0.8


def test_csv_round_trip_and_merge(tmp_path):
    p = tmp_path / "m.csv"
    auto = [MappingRow("1", "A", "K-1", "k", 1.0, 0, "11", "SEN:AA", "D", "K", "auto"),
            MappingRow("2", "B", "", "", "", 0, "12", "SEN:BB", "D", "", "auto")]
    write_mapping(p, auto)
    back = read_mapping(p)
    assert back[0].kalshi_ticker == "K-1" and back[0].confidence == 1.0 and back[1].kalshi_ticker == ""
    header = p.read_text(encoding="utf-8").splitlines()[0].split(",")
    assert header[:6] == ["tournament_id", "title", "kalshi_ticker", "kalshi_title", "confidence", "side_flip"]
    # hand edit: fill row 2, override row 1
    back[1].kalshi_ticker, back[1].confidence = "MAN-2", ""
    back[0].kalshi_ticker = "MAN-1"
    write_mapping(p, back)
    merged, log = merge_mappings(auto, read_mapping(p))
    m = {r.tournament_id: r for r in merged}
    assert m["1"].kalshi_ticker == "MAN-1" and m["1"].method == "manual"
    assert m["2"].kalshi_ticker == "MAN-2" and m["2"].confidence == 1.0
    forced, _ = merge_mappings(auto, read_mapping(p), force=True)
    assert {r.tournament_id: r.kalshi_ticker for r in forced}["1"] == "K-1"


def test_none_blocks_a_market(tmp_path):
    p = tmp_path / "m.csv"
    write_mapping(p, [MappingRow("1", "A", "NONE", "", 1.0, 0, "11", "", "", "", "manual")])
    assert load_usable(p, 0.7) == {}
    merged, _ = merge_mappings([MappingRow("1", "A", "K-1", "k", 1.0)], read_mapping(p))
    assert merged[0].kalshi_ticker == "NONE"
