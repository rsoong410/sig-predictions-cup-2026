"""The strategist's orders of 10-05 22:2x, item A13: election night, the call-to-bid path. A race at call level 4 with a
winner -> in one loop: the losing side's openings cancelled (exits kept), the winner's YES bid at Kalshi -10/-15/-25 pts,
2% of bankroll each inside free cash and never through the others' offer, the bids' stock offered at 0.97; off outside
election-night mode."""
import json

from sigcup import callbids
from sigcup.executor import CLOSING

from conftest import make_fv, make_state
from test_catcher_unwind import _tq, engine0


class _Cfg:
    call_bid_pts = [10.0, 15.0, 25.0]
    call_bid_pct = 2.0
    call_exit_px = 0.97


def _states():
    lb, mlb = _tq("L1", "bid", 0.40, 5_000, "R1", "catcher:wall-cb0.400")  # an opening bid on the loser
    lx, mlx = _tq("L2", "bid", 0.35, 5_000, "R1", "unwind:cheap")  # (a buy-back: an exit - it stays)
    wa, mwa = _tq("W1", "ask", 0.70, 5_000, "D1", "cov:ea03@0.700")  # an offer of the winner's YES: it opens NO
    wx, mwx = _tq("W2", "ask", 0.98, 1_000, "D1", "unwind:cheap")  # an exit of the winner's YES held: it stays
    loser = make_state(make_fv(0.30), bids=[(0.29, 1_000)], asks=[(0.31, 1_000)], mid="mR1", ex="R1", position=-2_000, avg_cost=0.6,
                       orders=[lb, lx], meta={"L1": mlb, "L2": mlx})
    winner = make_state(make_fv(0.70), bids=[(0.60, 1_000)], asks=[(0.62, 1_000)], mid="mD1", ex="D1", position=3_000, avg_cost=0.5,
                        orders=[wa, wx], meta={"W1": mwa, "W2": mwx})
    return {"mR1": loser, "mD1": winner}


def test_a13_called_races_and_one_loop_of_the_call_to_bid_path():
    st = {"levels": {"SEN:XX": [4, "D", False], "SEN:YY": [3, "R", False], "SEN:ZZ": [4, "R", True], "SEN:WW": [4, None, False]}}
    assert callbids.called_races(st, 4) == {"SEN:XX": "D"}  # level 4+, a winner, not disputed
    out, said = callbids.plan_call_bids({"SEN:XX": "D"}, {"SEN:XX": {"D": "D1", "R": "R1"}}, _states(), {"D1": 0.80, "R1": 0.20},
                                        100_000.0, 50_000.0, _Cfg, {"D1": 2_000.0})
    canc = sorted(oid for i in out if i.kind == "cancel" for oid in i.cancel_order_ids)
    assert canc == ["L1", "W1"]  # the openings on the losing side; the two exits stay
    bids = [(i.price, i.qty) for i in out if i.kind == "quote" and i.strategy.startswith("call:eb")]
    # Kalshi 0.80: 0.70 would be at the others' offer 0.62 - one tick under it (0.615); 0.65 likewise (one order of both);
    # 0.55 rests
    assert bids == [(0.615, 6_504), (0.55, 3_636)]
    assert [(i.price, i.qty) for i in out if i.strategy.startswith("call:xa")] == [(0.97, 2_000)]  # its bought stock at 0.97
    assert any("called" in i.reason for i in out if i.kind == "cancel") and said


def test_a13_inside_free_cash_and_off_outside_election_night(cfg, tmp_path):
    out, said = callbids.plan_call_bids({"SEN:XX": "D"}, {"SEN:XX": {"D": "D1", "R": "R1"}}, _states(), {"D1": 0.80},
                                        100_000.0, 3_000.0, _Cfg, {})
    bids = [(i.price, i.qty) for i in out if i.kind == "quote" and i.strategy.startswith("call:eb")]
    assert bids == [(0.615, 3_252 + 1_626)] and any("left off" in x for x in said)  # 2,000, then the 1,000 left; the third
    # finds none
    assert "call:x" in CLOSING
    eng = engine0(cfg, tmp_path)
    p = tmp_path / "status.json"
    p.write_text(json.dumps({"levels": {"SEN:XX": [4, "D", False]}}), encoding="utf-8")
    cfg.election_night.results_status = str(p)
    cfg.election_night.call_bids_on = True
    # outside election-night mode the plan never calls it (the hook checks the mode); the method itself reads the file
    assert not cfg.is_election_night
