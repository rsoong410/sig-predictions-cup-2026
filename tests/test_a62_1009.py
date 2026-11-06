"""The owner's orders of 10-09 10:5x, item A62: B7's work-out levels at 0 / +1.5 / +3 points better for us than the bid
of the moment (catcher.workout_pts = [0.0, 1.5, 3.0]; as built 1.5 / 3 / 5), A44's floor kept. Config only: the first
third rests at the bid of the moment as B7 prices it - never crossing the others' book, one tick off it (NO held: a YES
bid a tick under the others' ask, the NO offered a tick over its bid) - and the levels are re-set every workout_reset_h
from the bid of that moment, as built."""
from conftest import make_fv
from test_a44_a45_1008 import _b7, _quotes

# 840 at 05:04:42 (10-09): 7,088 NO of the 17:04 catcher lot 12 h old, the others' ask 0.870, Kalshi's FV 0.9005
ARGS_840 = ("840", "NO", make_fv(0.9005), [(0.86, 10_000)], [(0.87, 10_000)], -7_088, 0.135)


def test_a62_840_the_first_third_at_the_bid_of_the_moment_then_1_5_and_3_pts(cfg, tmp_path):
    cfg.catcher.workout_floor_pts = 1.0  # (A44, live)
    eng, st = _b7(cfg, tmp_path / "built", *ARGS_840)
    assert [(s, p, q) for s, p, q, _r in _quotes(eng, st)] == [("bid", 0.855, 2_362), ("bid", 0.84, 2_362),
                                                               ("bid", 0.82, 2_364)]  # live at 05:04:42: 0.855/0.840/0.820
    cfg.catcher.workout_pts = [0.0, 1.5, 3.0]
    eng, st = _b7(cfg, tmp_path / "a62", *ARGS_840)
    q = _quotes(eng, st)
    # the first third a tick under the others' 0.870 ask (NO offered at 0.135 over its 0.130 bid): where cheap-rec sold
    assert [(s, p, qq) for s, p, qq, _r in q] == [("bid", 0.865, 2_362), ("bid", 0.855, 2_362), ("bid", 0.84, 2_364)]
    assert not any("floored" in r for _s, _p, _q, r in q)  # (Kalshi 0.9005 + 1 pt = 0.910: the floor is far)
    assert eng._workout_hb["840"]["levels"] == [0.87, 0.855, 0.84] and eng._workout_hb["840"]["floor"] == 0.91


def test_a62_yes_held_the_mirror_and_the_floor_still_binds(cfg, tmp_path):
    cfg.catcher.workout_pts = [0.0, 1.5, 3.0]
    args = ("Y", "YES", make_fv(0.36), [(0.34, 10_000)], [(0.40, 10_000)], 30_000, 0.30)
    eng, st = _b7(cfg, tmp_path / "nofloor", *args)
    assert [(s, p) for s, p, _q, _r in _quotes(eng, st)] == [("ask", 0.345), ("ask", 0.355), ("ask", 0.37)]
    cfg.catcher.workout_floor_pts = 1.0  # Kalshi 0.360 - 1 pt = 0.350: the first third floored, the others B7's own
    eng, st = _b7(cfg, tmp_path / "floor", *args)
    q = _quotes(eng, st)
    assert [(s, p) for s, p, _q, _r in q] == [("ask", 0.35), ("ask", 0.355), ("ask", 0.37)]
    assert "floored at Kalshi 0.360 - 1 pt (A44)" in q[0][3] and "floored" not in q[1][3]


def test_a62_the_first_third_follows_the_bid_between_resets_never_crossing(cfg, tmp_path):
    from conftest import make_state

    cfg.catcher.workout_pts = [0.0, 1.5, 3.0]
    cfg.catcher.workout_floor_pts = 1.0
    eng, st = _b7(cfg, tmp_path, *ARGS_840)
    t0 = 1_801_000_000.0 + 1_800

    def at(t, ask):
        s = {"m840": make_state(make_fv(0.9005), bids=[(0.85, 10_000)], asks=[(ask, 10_000)], mid="m840", ex="840",
                                position=-7_088, avg_cost=0.135)}
        return [(p, qq) for _s, p, qq, _r in [(i.side, i.price, i.qty, i.reason)
                                              for i in eng.workout(s, t, eng.workout_book(s, t)) if i.kind == "quote"]]

    assert at(t0, 0.87) == [(0.865, 2_362), (0.855, 2_362), (0.84, 2_364)]  # set from the 0.870 ask
    assert at(t0 + 3_600, 0.86) == [(0.855, 2_362), (0.855, 2_362), (0.84, 2_364)]  # the ask down: a tick under it
    assert at(t0 + 7_200, 0.88) == [(0.87, 2_362), (0.855, 2_362), (0.84, 2_364)]  # up: back to its set level, no further
    assert at(t0 + 6 * 3_600 + 60, 0.88) == [(0.875, 2_362), (0.865, 2_362), (0.85, 2_364)]  # re-set at 6 h from 0.880
