"""10-04 morning orders item 6: the call source is the earlier of an AP call seen on a page we are allowed to read and our
own projection at 99.5%; the results process runs in shadow and sends nothing."""
import json
import sqlite3

from sigcup.results import apcalls, consolidate, poller, project, run
from sigcup.results.consolidate import CallObs

from conftest import needs_mapping


def test_own_projection_is_a_call_source_at_level_two():
    con = consolidate.Consolidator(own_call=True)
    assert con.add(CallObs("SEN:TX", 1.0, "projection", None)) is None            # under its gates: no call
    rc = con.add(CallObs("SEN:TX", 2.0, "projection", "R"))
    assert rc is not None and rc.level == 2 and rc.winner == "R" and rc.sources == ["projection"]
    assert con.add(CallObs("SEN:TX", 3.0, "projection", "R")) is None             # the same call again: no change
    rc = con.add(CallObs("SEN:TX", 4.0, "ap", "R"))                                # the AP agrees: its level
    assert rc.level == 3 and rc.winner == "R" and rc.sources == ["ap", "projection"]
    # the earlier of the two: an AP call seen first calls the race before our projection gets there
    rc = con.add(CallObs("GOV:PA", 5.0, "ap", "D"))
    assert rc.level == 3 and rc.sources == ["ap"]
    assert con.add(CallObs("GOV:PA", 6.0, "projection", "D")) is None
    # our projection naming the other side than a desk: disputed, no action
    rc = con.add(CallObs("GOV:PA", 7.0, "projection", "R"))
    assert rc is not None and rc.disputed and con.action("GOV:PA") is None
    # it falls back under its gates before any desk called: back to no call, not a dispute
    con.add(CallObs("SEN:AZ", 8.0, "projection", "D"))
    rc = con.add(CallObs("SEN:AZ", 9.0, "projection", None))
    assert rc is not None and rc.level == 0 and not rc.disputed and "fell back" in rc.why
    # the Kalshi check still guards a call without the AP
    assert con.action("SEN:TX", {"R": 0.9}) is not None
    c2 = consolidate.Consolidator(own_call=True)
    c2.add(CallObs("SEN:OH", 1.0, "projection", "D"))
    assert c2.action("SEN:OH", {"D": 0.30}) is None and c2.action("SEN:OH", {"D": 0.70}) is not None
    # without own_call the projection alone stays level 1 (shadow), as before
    c3 = consolidate.Consolidator()
    assert c3.add(CallObs("SEN:OH", 1.0, "projection", "D")).level == 1
    assert project.ProjCfg().p_min == 0.995


def _page(**kw):
    d = dict(name="p1", url="https://calls.example/tx.json", state="TX", interval_s=5.0,
             allowed_by="owner 10-xx: the publisher's terms allow automated reading")
    d.update(kw)
    return apcalls.CallPage(**d)


BODY = {"races": [
    {"raceID": "44001", "officeName": "U.S. Senate", "statePostal": "TX",
     "candidates": [{"last": "A", "party": "GOP", "winner": "X"}, {"last": "B", "party": "Dem"}]},
    {"raceID": "44002", "officeName": "Governor", "statePostal": "TX",
     "candidates": [{"last": "C", "party": "GOP"}, {"last": "D", "party": "Dem"}]},
    {"raceID": "44003", "officeName": "State Senate District 4", "statePostal": "TX",
     "candidates": [{"last": "E", "party": "GOP", "winner": True}]}]}


@needs_mapping
def test_winners_page_to_ap_calls():
    calls = apcalls.parse_winners(_page(), json.dumps(BODY), 10.0)
    assert [(c.race_key, c.source, c.winner) for c in calls] == [("SEN:TX", "ap", "R")]  # no winner / not our race: nothing
    # the entry's own race table wins over the contest name
    calls = apcalls.parse_winners(_page(races={"44002": "GOV:TX"}), json.dumps({"races": [
        {"raceID": "44002", "name": "Some heading", "candidates": [{"party": "Dem", "winner": True}, {"party": "GOP"}]}]}), 1.0)
    assert [(c.race_key, c.winner) for c in calls] == [("GOV:TX", "D")]


@needs_mapping
def test_a_page_is_read_only_when_allowed_and_a_dropped_winner_is_a_retraction():
    now = [1000.0]
    fetched = []
    body = [json.dumps(BODY).encode()]

    def fetch(url, headers):
        fetched.append(url)
        return 200, {"ETag": f"v{len(fetched)}"}, body[0]

    # no allowed_by note: never fetched
    cp = apcalls.CallPoller([_page(allowed_by="")], fetch=fetch, clock=lambda: now[0], robots=lambda h: "")
    assert cp.poll_once() == [] and not fetched and cp.stats["p1"]["allowed"] is False
    # robots.txt disallows it, or cannot be read: never fetched
    cp = apcalls.CallPoller([_page()], fetch=fetch, clock=lambda: now[0], robots=lambda h: "User-agent: *\nDisallow: /")
    assert cp.poll_once() == [] and not fetched
    cp = apcalls.CallPoller([_page()], fetch=fetch, clock=lambda: now[0], robots=lambda h: None)
    assert cp.poll_once() == [] and not fetched and "could not be read" in cp.stats["p1"]["why"]
    # allowed: read, the winner becomes an AP call once; the same page again adds nothing
    cp = apcalls.CallPoller([_page()], fetch=fetch, clock=lambda: now[0], robots=lambda h: "User-agent: *\nAllow: /")
    got = cp.poll_once()
    assert [(c.race_key, c.source, c.winner) for c in got] == [("SEN:TX", "ap", "R")] and len(fetched) == 1
    now[0] += 2.0
    assert cp.poll_once() == [] and len(fetched) == 1          # inside its interval: not fetched again
    now[0] += 10.0
    assert cp.poll_once() == [] and len(fetched) == 2          # the same winner: no new call
    b2 = json.loads(json.dumps(BODY))
    b2["races"][0]["candidates"][0].pop("winner")
    body[0] = json.dumps(b2).encode()
    now[0] += 10.0
    got = cp.poll_once()                                         # the mark is gone: a retraction
    assert [(c.race_key, c.winner) for c in got] == [("SEN:TX", None)]
    con = consolidate.Consolidator(own_call=True)
    con.add(CallObs("SEN:TX", 1.0, "ap", "R"))
    assert con.add(got[0]).disputed


@needs_mapping
def test_results_process_in_shadow_logs_a_call_and_sends_nothing(tmp_path, monkeypatch):
    """One pass of the results process: a filled-in state page gives a count our projection calls at 99.5%; the call is
    logged to the shadow file with sent = 0, the status file says shadow, and the page is recorded."""
    fill = tmp_path / "fill.json"
    fill.write_text(json.dumps({"TX": {"election": "53815"}}), encoding="utf-8")
    import base64

    def b64(x):
        return base64.b64encode(json.dumps(x).encode()).decode()

    # (10-07 A39: Texas's source is its Civix results service - base64 sections of races, the reporting in Home)
    body = json.dumps({"Version": "enr/53815/1/", "Home": b64({"PollingReporting": {"PLR": 70, "PLT": 100}}),
                       "Federal": b64({"OffType": "FEDERAL OFFICES", "Races": [{"N": "U. S. SENATOR", "T": 5_800_000, "Candidates": [
                           {"N": "A", "P": "REP", "V": 3_300_000}, {"N": "B", "P": "DEM", "V": 2_500_000}]}]})}).encode()
    urls = []

    def http(url, headers):
        urls.append(url)
        return 200, {"ETag": "v1"}, body

    monkeypatch.setattr(poller.Poller, "_http", staticmethod(http))
    db = tmp_path / "engine.db"
    sqlite3.connect(db).close()  # (an engine database without its tables: the shadow still logs the call)
    now = [run.night_open("20:00") + 60.0]  # inside Texas's night window
    r = run.Results(db, fill, tmp_path / "pages.json", tmp_path / "expected.json", tmp_path / "shadow.jsonl",
                    tmp_path / "rec", tmp_path / "status.json", clock=lambda: now[0])
    r.step()
    assert urls and all("txelections" in u and u.endswith("/election/53815") for u in urls)  # only the filled-in state
    lines = [json.loads(x) for x in (tmp_path / "shadow.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 1 and lines[0]["race"] == "SEN:TX" and lines[0]["winner"] == "R" and lines[0]["sent"] == 0
    assert lines[0]["level"] == 2 and lines[0]["sources"] == ["projection"]
    r.write_status()
    st = json.loads((tmp_path / "status.json").read_text(encoding="utf-8"))
    assert st["mode"] == "shadow" and st["sent"] == 0 and st["shadow_lines"] == 1 and st["states"]["filled_in"] == ["TX"]
    assert list((tmp_path / "rec").glob("night_*.jsonl"))
    # before the night window a filled-in page is read at the idle pace (the test pages)
    assert run.night_open("00:00") > run.night_open("22:00")  # Alaska closes after midnight ET
