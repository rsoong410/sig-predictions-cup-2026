"""The strategist's orders of 10-09 11:3x, item A66 (catcher.exit_precedence), off by default: once the dead-cash rule
(193) or B7's work-out exits take a market's held side, the standing ladder's and coverage's entries on that side are
cancelled and none is placed until the position is flat; 193, B7, the touch ladder and the self-cross guard unchanged.
B's case: 842's 5,884 NO in the dead-cash rule from 09:38 (10-09), its one exit a YES bid at 0.665 held back every loop
by the self-cross guard under the standing ladder's own NO entry, a YES offer at 0.655."""
from test_a2_1005 import _q as _sq
from test_a2_1005 import _sl_engine
from test_catcher_unwind import _tq
from test_d175_1005 import NOW, _cov_engine, _q, _st


def _dead(eng, ex, side):
    """this loop's dead-cash book holds the market's side (Engine.dead_cash's output and its state)"""
    eng._dead_cash = {ex: [[0.665, 10**9]]}
    eng._dead_state()["mk"][ex] = {"side": side, "since": NOW - 600, "px0": 0.665, "px": 0.665, "steps": 0}


def _842(on, eng):
    cfg_ = eng.cfg
    cfg_.catcher.exit_precedence = on
    o, m = _tq("E1", "ask", 0.655, 1_000, "842", "sl:ea1@0.655")
    states = {"m842": _st("842", k=0.6325, bids=[(0.62, 1_000)], asks=[(0.67, 1_000)], position=-5_884.0, avg_cost=0.3278,
                          orders=[o], meta={"E1": m})}
    _dead(eng, "842", "NO")
    eng._exit_first = eng.exit_first(states, NOW, {})
    return eng.standing_ladder(states, 100_000.0, 50_000.0, NOW)


def test_a66_842_the_standing_ladders_no_entries_go_while_193s_exit_holds_the_side(cfg, tmp_path):
    eng = _sl_engine(cfg, tmp_path / "off", listed=["842"], centre={"842": 0.6325})
    out = _842(False, eng)
    assert eng._exit_first == {}
    assert _sq(out, "sl:e") and not [i for i in out if i.kind == "cancel" and "(A66)" in (i.reason or "")]
    eng = _sl_engine(cfg, tmp_path / "on", listed=["842"], centre={"842": 0.6325})
    out = _842(True, eng)
    assert eng._exit_first == {"842": "NO"}
    gone = [i for i in out if i.kind == "cancel" and "E1" in i.cancel_order_ids]
    assert len(gone) == 1 and "(A66)" in gone[0].reason
    assert not _sq(out, "sl:e")  # none placed on the side the exit holds
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'exit precedence (A66): 842 NO closed to the standing "
                           "ladder''s and coverage''s entries - the dead-cash rule''s (193) exit takes it%'")


def test_a66_b7s_side_stays_closed_until_the_position_is_flat_across_a_restart(cfg, tmp_path):
    eng = _sl_engine(cfg, tmp_path, listed=["840"], centre={"840": 0.8675})
    cfg.catcher.exit_precedence = True

    def st(pos):
        return {"m840": _st("840", k=0.9005, bids=[(0.86, 1_000)], asks=[(0.87, 1_000)], position=pos, avg_cost=0.13)}

    assert eng.exit_first(st(-35_682.0), NOW, {"840": {"side": "NO", "q": 35_682}}) == {"840": "NO"}
    assert eng.exit_first(st(-1_000.0), NOW + 600, {}) == {"840": "NO"}  # out of B7's book, NO still held: closed
    eng._exit_first_st = None  # (a restart: the state from kv 'exit_first')
    assert eng.exit_first(st(-1_000.0), NOW + 1_200, {}) == {"840": "NO"}
    assert eng.exit_first(st(0.0), NOW + 1_800, {}) == {}  # flat: open again
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'exit precedence (A66): 840 NO open again - the "
                           "position is flat'")
    # a side the exits do not hold now (B7's book on the other side of the position) is not closed
    assert eng.exit_first(st(5_000.0), NOW + 2_400, {"840": {"side": "NO", "q": 5_000}}) == {}


def test_a66_coverage_loses_that_market_side_only(cfg, tmp_path):
    eng = _cov_engine(cfg, tmp_path, listed={"F1": "fav", "F2": "fav", "F3": "fav"},
                      centre={"F1": 0.90, "F2": 0.90, "F3": 0.90})
    cfg.catcher.exit_precedence = True
    o, m = _tq("C1", "bid", 0.87, 2_000, "F1", "cov:eb03@0.870")
    states = {"mF1": _st("F1", position=20_000.0, avg_cost=0.85, orders=[o], meta={"C1": m}), "mF2": _st("F2"),
              "mF3": _st("F3", position=-10_000.0, avg_cost=0.08)}  # (F3: NO held; coverage buys YES there)
    eng._dead_cash = {"F1": [[0.855, 10**9]], "F3": [[0.915, 10**9]]}
    eng._dead_state()["mk"].update({"F1": {"side": "YES", "since": NOW}, "F3": {"side": "NO", "since": NOW}})
    eng._exit_first = eng.exit_first(states, NOW, {})
    assert eng._exit_first == {"F1": "YES", "F3": "NO"}
    out = eng.coverage(states, 100_000.0, 50_000.0, NOW)
    assert {i.exchange_id for i in _q(out, "cov:e")} == {"F2", "F3"}  # F1's YES side closed; F3's NO side is not coverage's
    gone = [i for i in out if i.kind == "cancel" and "C1" in i.cancel_order_ids]
    assert len(gone) == 1 and "(A66)" in gone[0].reason and gone[0].sizing.get("cov_now")  # (not held back by A55b)
    cfg.catcher.exit_precedence = False  # off: the state is cleared and nothing is closed
    assert eng.exit_first(states, NOW + 60, {}) == {}
