"""10-04 eight-hour orders, phase 4 (branch only): the pollers and adapters, the shadow wiring into news.py, Brazil's TSE
adapter and the real-speed rehearsal."""
import json
import sys
from pathlib import Path

from sigcup.results import consolidate, poller, racemap, shadow, tse

from conftest import needs_mapping

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))


def test_poller_conditional_gets_records_and_parses(tmp_path):
    src = poller.Source("TX", "https://x.example/{e}.json", "rows_json", "20:00", interval_s=0.0,
                        cols={"contest": "race", "candidate": "name", "party": "party", "votes": "votes"})
    body = json.dumps({"races": [{"race": "United States Senator", "name": "A", "party": "REP", "votes": 600},
                                 {"race": "United States Senator", "name": "B", "party": "DEM", "votes": 400}]}).encode()
    calls = []

    def fetch(url, headers):
        calls.append((url, dict(headers)))
        if len(calls) == 1:
            return 200, {"ETag": "v1"}, body
        return 304, {}, b""

    rec = tmp_path / "night.jsonl"
    pl = poller.Poller([src], {"TX": {"e": "2026"}}, record=rec, fetch=fetch, clock=lambda: 1_793_833_200.0 + len(calls))
    obs = pl.poll_once()
    assert len(obs) == 1 and obs[0].race_key == "SEN:TX" and obs[0].r == 600 and obs[0].d == 400
    assert calls[0][0] == "https://x.example/2026.json"
    assert pl.poll_once() == [] and calls[1][1].get("If-None-Match") == "v1"  # unchanged: 304, nothing recorded
    lines = rec.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["kind"] == "page"
    assert [s.state for s in poller.STATES][:3] == ["GA", "NC", "OH"]  # poll-closing order


def test_ncsbe_rows_sum_counties():
    tsv = ("County\tContest Name\tChoice\tChoice Party\tTotal Votes\n"
           "WAKE\tUS SENATE\tAlice\tDEM\t1,000\nDURHAM\tUS SENATE\tAlice\tDEM\t500\nWAKE\tUS SENATE\tBob\tREP\t900\n")
    rows = poller.ncsbe_rows(tsv.encode())
    got = {(r["candidate"], r["party"]): r["votes"] for r in rows}
    assert got == {("Alice", "DEM"): 1500.0, ("Bob", "REP"): 900.0}


def test_tse_file_to_an_observation():
    body = json.dumps({"pst": "87,50", "cand": [{"n": "13", "nm": "CANDIDATO A", "vap": "51000000"},
                                                {"n": "22", "nm": "CANDIDATO B", "vap": "49000000"},
                                                {"n": "30", "nm": "C", "vap": "1000"}]})
    o = tse.tse_obs(body, 1.0)
    assert o is not None and o.race_key == "PRES:BR" and o.d == 51_000_000 and o.r == 49_000_000 and o.other == 1000
    assert abs(o.reporting - 0.875) < 1e-9


def test_shadow_logs_cancels_and_takes_never_sends(tmp_path):
    books = {"X1": ([(0.89, 1_000)], [(0.90, 1_000), (0.97, 500), (0.98, 100)]),
             "X2": ([(0.10, 1_000), (0.03, 500), (0.02, 100)], [(0.11, 1_000)])}
    orders = {"X1": [shadow.Od("o1", False, 0.95, 2_000), shadow.Od("o2", True, 0.88, 500)],
              "X2": [shadow.Od("o3", True, 0.20, 2_000)]}
    sn = shadow.ShadowNews(lambda k: {"D": "X1", "R": "X2"}, lambda ex: books[ex], lambda ex: orders[ex],
                           tmp_path / "shadow.jsonl")
    rc = consolidate.RaceCall("SEN:XX", 2, "D", ["ddhq"], 1.0, False, "ddhq")
    line = sn.on_call(rc, 1.0)
    m1, m2 = line["markets"]["X1"], line["markets"]["X2"]
    assert m1["cancel"] == ["o1"] and m1["take"] == {"limit": 0.97, "shares": 1_500, "cash": 1_385.0}
    assert m2["cancel"] == ["o3"] and m2["take"]["limit"] == 0.03 and m2["take"]["shares"] == 1_500
    assert line["sent"] == 0 and len((tmp_path / "shadow.jsonl").read_text().splitlines()) == 1
    assert sn.on_call(consolidate.RaceCall("SEN:XX", 1, "D"), 2.0) is None  # our projection alone: nothing


@needs_mapping
def test_replay_at_real_speed_waits_the_recorded_gaps():
    import rehearse_results as rr

    waits = []
    ev = [{"ts": 100.0, "kind": "mid", "race": "SEN:TX", "party": "R", "mid": 0.8},
          {"ts": 110.0, "kind": "mid", "race": "SEN:TX", "party": "R", "mid": 0.8},
          {"ts": 130.0, "kind": "tse", "body": json.dumps({"pst": "10,0", "cand": [{"n": "1", "vap": "10"}, {"n": "2", "vap": "5"}]})}]
    rr.replay(ev, speed=1.0, sleep=waits.append)
    assert waits == [10.0, 20.0]
    waits.clear()
    rr.replay(ev, speed=10.0, sleep=waits.append)
    assert waits == [1.0, 2.0]


def test_tse_2026_format_and_the_file_url_from_the_config():
    """10-04 morning item 6: the 2026 file nests the candidates (carg > agr > par > cand, the running mate under "vs"),
    the sections sit under "s"; the file's URL comes from the TSE's config (the first round's code, the runoff's cdt2)."""
    body = {"ele": "6257", "carg": [{"cd": "1", "agr": [
        {"par": [{"n": "22", "cand": [{"n": "22", "nm": "A FULL NAME", "nmu": "CAND A", "vap": "40000000",
                                         "vs": [{"tp": "v", "nm": "VICE A"}]}]}]},
        {"par": [{"n": "13", "cand": [{"n": "13", "nm": "B FULL NAME", "nmu": "CAND B", "vap": "45000000"}]}]},
        {"par": [{"n": "30", "cand": [{"n": "30", "nmu": "CAND C", "vap": "5000000"}]}]}]}],
        "s": {"ts": "499248", "pst": "62,50"}}
    assert len(tse.candidates(body)) == 3
    o = tse.tse_obs(json.dumps(body), 1.0)
    assert o is not None and o.d == 45_000_000 and o.r == 40_000_000 and o.other == 5_000_000
    assert abs(o.reporting - 0.625) < 1e-9
    cfg = {"pl": [{"c": "ele2024", "e": [{"cd": "619", "cdt2": "620", "abr": [{"cd": "br", "cp": [{"cd": "11"}]}]}]},
                  {"c": "ele2026", "e": [{"cd": "6257", "cdt2": "6258", "abr": [{"cd": "br", "cp": [{"cd": "1"}]}]},
                                         {"cd": "6259", "cdt2": "6260", "abr": [{"cd": "br", "cp": [{"cd": "3"}]}]}]}]}
    base = "https://resultados.tse.jus.br/oficial/ele2026"
    assert tse.results_url(cfg, "2026", 1) == base + "/6257/dados/br/br-c0001-e006257-u.json"
    assert tse.results_url(cfg, "2026", 2) == base + "/6258/dados/br/br-c0001-e006258-u.json"
    cfg["pl"][1]["e"][0]["cdt2"] = ""
    assert tse.results_url(cfg, "2026", 2) is None and tse.results_url(cfg, "2030", 1) is None


def test_tse_signed_file_decodes_to_the_same_json():
    import base64

    body = json.dumps({"s": {"pst": "10,00"}, "carg": [{"agr": [{"par": [{"cand": [{"n": "1", "nmu": "A", "vap": "9"},
                                                                                   {"n": "2", "nmu": "B", "vap": "5"}]}]}]}]})
    jws = "eyJhbGciOiJFZERTQSJ9." + base64.urlsafe_b64encode((" " + body).encode()).decode().rstrip("=") + ".c2ln"
    assert json.loads(tse.decode(jws)) == json.loads(body) and tse.decode(body.encode()) == body
    o = tse.tse_obs(tse.decode(jws.encode()), 1.0)
    assert o is not None and (o.d, o.r) == (9, 5) and abs(o.reporting - 0.10) < 1e-9
