"""The strategist's orders of 10-07 14:1x, items A39 (the Texas adapter, B9: the results poller's tx_enr format, read on the
2026 Republican primary from Texas's Civix results service) and A40 (Alaska's source at the summary PDF with A27's parse,
format ak_pdf). Shadow only: the results poller places nothing."""
import base64
import json

from sigcup.results import akpdf, poller, racemap


def _b64(x) -> str:
    return base64.b64encode(json.dumps(x).encode()).decode()


def test_a39_tx_enr_rows_and_race_keys():
    body = json.dumps({
        "Version": "enr/53815/1/",
        "Home": _b64({"PollingReporting": {"PLR": 100, "PLT": 400}, "CountiesReporting": {"CR": 20, "CT": 254}}),
        "Federal": _b64({"OffType": "FEDERAL OFFICES", "OffTypeID": 1, "Races": [
            {"id": 1, "N": "U. S. SENATOR ", "T": 150, "Candidates": [{"ID": 1, "N": "ANNE ADAMS (I)", "P": "REP", "V": 100},
                                                                       {"ID": 2, "N": "BEN BAKER", "P": "DEM", "V": 50}]},
            {"id": 2, "N": "U. S. REPRESENTATIVE DISTRICT 28", "T": 16, "Candidates": [
                {"ID": 3, "N": "CARL COLE", "P": "DEM", "V": 7}, {"ID": 4, "N": "DORA DIAZ", "P": "REP", "V": 9}]}]}),
        "StateWide": _b64({"OffType": "STATEWIDE OFFICES", "Races": [
            {"id": 3, "N": "LIEUTENANT GOVERNOR", "T": 5, "Candidates": [{"ID": 5, "N": "EVE EGAN", "P": "REP", "V": 5}]}]}),
        "Lookups": _b64({"Candidates": [], "County": []}),
    }).encode()
    rows = poller.tx_enr_rows(body)
    assert len(rows) == 5 and rows[0] == {"contest": "U. S. SENATOR", "candidate": "ANNE ADAMS (I)", "party": "REP",
                                          "votes": 100.0, "reporting": 100, "total": 400}
    tx = next(s for s in poller.STATES if s.state == "TX")
    assert tx.fmt == "tx_enr" and "election/{election}" in tx.url
    obs = {o.race_key: o for o in poller.parse(tx, body, 1.0)}
    assert set(obs) == {"SEN:TX", "HOUSE:TX-28"}  # (the lieutenant governor maps to nothing)
    s = obs["SEN:TX"]
    assert (s.r, s.d, s.other, s.reporting) == (100.0, 50.0, 0.0, 0.25) and s.leader == "R"
    assert (obs["HOUSE:TX-28"].d, obs["HOUSE:TX-28"].r) == (7.0, 9.0)


def _rows(*lines):
    """synthetic word rows in the state's layout: each line [(x, word), ...] on page 0"""
    return [(0, [(float(x), w) for x, w in ln]) for ln in lines]


def test_a40_ak_pdf_rows_and_the_at_large_seat(monkeypatch):
    lines = [
        [(50, "U.S."), (80, "Senator")],
        [(50, "Precincts"), (90, "Reported:"), (130, "2"), (140, "of"), (150, "4")],
        [(50, "Times"), (80, "Cast"), (261, "50"), (270, "/"), (290, "100")],
        [(50, "Candidate"), (162, "Party"), (261, "Total")],
        [(50, "Smith,"), (80, "Ann"), (162, "REP"), (261, "30"), (300, "60.00%")],
        [(50, "Jones,"), (80, "Bob"), (162, "DEM"), (261, "18"), (300, "36.00%")],
        [(50, "Write-in"), (261, "2"), (300, "4.00%")],
        [(50, "Total"), (80, "Votes"), (261, "50")],
        [(50, "U.S."), (80, "Representative")],
        [(50, "Precincts"), (90, "Reported:"), (130, "4"), (140, "of"), (150, "4")],
        [(50, "Candidate"), (162, "Party"), (261, "Total")],
        [(50, "Lee,"), (80, "Cy"), (162, "DEM"), (261, "70")],
        [(50, "Moe,"), (80, "Di"), (162, "REP"), (261, "65")],
        [(50, "Total"), (80, "Votes"), (261, "135")],
    ]
    monkeypatch.setattr(akpdf, "pdf_rows", lambda body: _rows(*lines))
    p = akpdf.parse_summary(b"%PDF")
    assert [c["contest"] for c in p["contests"]] == ["U.S. Senator", "U.S. Representative"] and p["missed"] == []
    assert all(c["sum_ok"] for c in p["contests"])
    ak = next(s for s in poller.STATES if s.state == "AK")
    assert ak.fmt == "ak_pdf" and ak.url.endswith("ElectionSummaryReportRPT.pdf")
    obs = {o.race_key: o for o in poller.parse(ak, b"%PDF", 1.0)}
    assert set(obs) == {"SEN:AK", "HOUSE:AK-01"}
    assert (obs["SEN:AK"].r, obs["SEN:AK"].d, obs["SEN:AK"].other, obs["SEN:AK"].reporting) == (30.0, 18.0, 2.0, 0.5)
    assert (obs["HOUSE:AK-01"].d, obs["HOUSE:AK-01"].r, obs["HOUSE:AK-01"].reporting) == (70.0, 65.0, 1.0)


def test_a40_racemap_at_large_states_only():
    assert racemap.contest_key("AK", "U.S. Representative") == "HOUSE:AK-01"
    assert racemap.contest_key("WY", "United States Representative") == "HOUSE:WY-01"
    assert racemap.contest_key("CA", "U.S. Representative") is None  # (a district state: no district, no race)
    assert racemap.contest_key("TX", "U. S. REPRESENTATIVE DISTRICT 28") == "HOUSE:TX-28"
    assert racemap.contest_key("TX", "STATE REPRESENTATIVE DISTRICT 93") is None
