"""Election-night prototype (overnight orders 10-03 Phase 7; branch only): race map, official-page parsing, our
projection, the call consolidator and the rehearsal."""
import sys
from pathlib import Path

import pytest

from sigcup.results import consolidate, enr, project, racemap

from conftest import needs_mapping

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))


@needs_mapping
def test_every_race_maps_to_its_two_markets():
    races = racemap.load()
    assert len([r for r in races.values() if r.office == "H"]) == 46
    fl = races.get("HOUSE:AZ-01")
    assert fl is not None and fl.markets == {"D": "886", "R": "887"} and fl.state == "AZ" and fl.district == 1


@pytest.mark.parametrize("state,name,key", [
    ("FL", "U.S. Representative in Congress, District 13", "HOUSE:FL-13"),
    ("PA", "Representative in Congress - 7th Congressional District", "HOUSE:PA-07"),
    ("MT", "U.S. House At-Large", "HOUSE:MT-01"),
    ("TX", "United States Senator", "SEN:TX"),
    ("AZ", "Governor", "GOV:AZ"),
    ("PA", "Governor and Lieutenant Governor", "GOV:PA"),
    ("PA", "Lieutenant Governor", None),
    ("FL", "State Representative, District 13", None),
    ("VA", "Member House of Delegates (District 7)", None),
    ("NY", "State Senator 17th District", None),
])
def test_contest_names_map_conservatively(state, name, key):
    assert racemap.contest_key(state, name) == key


def test_clarity_and_row_pages_give_votes_per_race_fusion_lines_counted_once():
    clar = [{"C": "U.S. Representative District 1", "CH": ["A Dem", "B Rep", "C Lib"], "P": ["DEM", "REP", "LIB"],
             "V": [1000, 900, 50], "PR": 30, "TP": 60},
            {"C": "County Sheriff", "CH": ["X"], "P": ["REP"], "V": [5]}]
    o = enr.clarity_summary("IA", clar, 1.0)
    assert len(o) == 1 and o[0].race_key == "HOUSE:IA-01" and (o[0].d, o[0].r, o[0].other) == (1000, 900, 50)
    assert o[0].reporting == pytest.approx(0.5)
    rows = [{"contest": "Representative in Congress 17th District", "candidate": "Dem Cand", "party": "Democratic",
             "votes": 500}, {"contest": "Representative in Congress 17th District", "candidate": "Dem Cand",
             "party": "Working Families", "votes": 40}, {"contest": "Representative in Congress 17th District",
             "candidate": "Rep Cand", "party": "Republican", "votes": 520}]
    o = enr.rows("NY", rows, 2.0, "ny-boe")
    assert len(o) == 1 and o[0].race_key == "HOUSE:NY-17" and o[0].d == 540 and o[0].r == 520 and o[0].other == 0


def test_projection_calls_only_past_every_gate():
    o = enr.ResultObs("HOUSE:FL-13", 0.0, "t", d=120_000, r=90_000, other=2_000, reporting=None)
    p = project.project(o, expected_total=300_000)  # 71% counted, 14-pt margin
    assert p.call and p.leader == "D" and p.p_hold >= 0.999
    early = enr.ResultObs("HOUSE:FL-13", 0.0, "t", d=40_000, r=30_000, other=0, reporting=None)
    assert not project.project(early, expected_total=300_000).call  # 23% counted
    close = enr.ResultObs("HOUSE:FL-13", 0.0, "t", d=101_000, r=99_000, other=0, reporting=None)
    q = project.project(close, expected_total=280_000)
    assert not q.call and "margin" in q.why or "P " in q.why


def test_consolidator_levels_disputes_and_the_sanity_check():
    c = consolidate.Consolidator()
    k = "HOUSE:FL-13"
    assert c.add(consolidate.CallObs(k, 1, "projection", "D")).level == 1
    assert c.action(k) is None  # L1 is shadow
    assert c.add(consolidate.CallObs(k, 2, "ddhq", "D")).level == 2
    assert c.action(k, {"D": 0.40}) is None  # a desk-only call against a 0.40 Kalshi mid: no action
    assert c.action(k, {"D": 0.80}) == {"D": (0.99, "buy", 0.97), "R": (0.01, "sell", 0.03)}
    assert c.add(consolidate.CallObs(k, 3, "ap", "D")).level == 4
    rc = c.add(consolidate.CallObs(k, 4, "ddhq", None))  # a retraction
    assert rc.level == 0 and rc.disputed and c.action(k, {"D": 0.9}) is None
    assert c.add(consolidate.CallObs(k, 5, "kalshi", "D")) is None  # sticky until cleared by hand
    c.clear(k, 6)
    assert c.add(consolidate.CallObs(k, 7, "ap", "D")).level == 3
    k2 = "HOUSE:PA-07"
    c.add(consolidate.CallObs(k2, 1, "ddhq", "D"))
    assert c.add(consolidate.CallObs(k2, 2, "nbc", "R")).disputed  # sources disagree


@needs_mapping
def test_rehearsal_on_a_synthetic_night_makes_no_wrong_call():
    import rehearse_results

    res = rehearse_results.replay(rehearse_results.synthetic(46, 7))
    assert not res["wrong"] and len(res["first_l1"]) >= 10 and res["acted"]
    assert any("races with returns" in ln for ln in rehearse_results.report(res))
