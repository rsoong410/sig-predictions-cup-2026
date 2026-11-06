"""213a (the strategist's 10-13 08:5x b and e; DECISIONS_STRAT 169 and 172), config, both off by default.

- b, catcher.dump_hold_churn_both: "the churn line is literal: the four re-place on a 5% move of the room either way, growth
  included, or at the hourly re-set" - between re-sets the walls that are not anchors also grow back toward the line's size
  once the room has risen dump_hold_churn_pct of their resting total over the room they were sized at (210b2 read "moves"
  as falls: a rise waited for the re-set).
- e, catcher.dump_hold_step_fill_pct: "a step restarts the level's clock; only a fill of 5% or more of the level's size
  resets it" - the size of the wall the fill hit, as placed (its reason, in fill_edges' rule: "YES bid N @ p")."""
import json

from conftest import make_fv, make_state
from test_h210_1012 import _quotes
from test_h210b_1012 import _five, _off, _rest
from test_h210d_1012 import H, T0, _fills_table, _iso
from test_hold_1011 import _setup

from sigcup.config import load_config
from sigcup.engine import Engine


def _churn(cfg, tmp_path, both):
    eng, c, u, now = _setup(cfg, tmp_path, pin=("C", "P"))
    c.dump_hold_churn_pct, c.dump_hold_churn_both = 5.0, both
    return eng, c, now


def _empty(ex):
    return make_state(make_fv(0.05), bids=[(0.04, 1_000)], asks=[(0.06, 1_000)], mid=f"m{ex}", ex=ex)


def test_h213a_off_by_default():
    c0 = load_config(None).catcher
    assert (c0.dump_hold_churn_both, c0.dump_hold_step_fill_pct) == (False, 0.0)


def test_h213a_b_the_walls_grow_back_on_a_rise_of_the_room(cfg, tmp_path):
    """room 6,000 (D and E at 5,555 a level); it falls 600 (D and E to 3,333, as 210b2); it rises 600 again: their resting
    total is 5,400 now (5% = 270), so D and E re-place at 5,555 a level - with the line off for growth (210b2), the rise waits
    for the re-set"""
    for both in (True, False):
        eng, c, now = _churn(cfg, tmp_path / str(both), both)
        out = _five(eng, c, 297_250.0, now)
        st = {ex: _rest(out, ex) for ex in ("C", "K", "D", "E")}
        out2 = _five(eng, c, 296_650.0, now + 60, st=st)
        assert _quotes(out2, "D") == _quotes(out2, "E") == [(0.055, 3_333), (0.045, 3_333), (0.035, 3_333)]
        st.update({ex: _rest(out2, ex) for ex in ("D", "E")})
        out3 = _five(eng, c, 297_250.0, now + 120, st=st)
        if not both:
            assert out3 == [] and eng._hold_hb["fc"]["churn"]["both"] is False
            continue
        assert _quotes(out3, "D") == _quotes(out3, "E") == [(0.055, 5_555), (0.045, 5_555), (0.035, 5_555)]
        assert not [i for i in out3 if i.exchange_id in ("C", "K")]
        d = [i for i in out3 if i.exchange_id == "D"]
        assert [i.cancel_order_ids for i in d] == [["D0"], ["D1"], ["D2"]]
        assert all("grown (213a: the room rose)" in i.reason for i in d)
        ch = eng._hold_hb["fc"]["churn"]
        assert ch["both"] is True and ch["ref"]["D"] == 6_000.0 and abs(ch["band"] - 270.0) < 0.01
        assert eng.store.query("SELECT 1 x FROM events_log WHERE level='INFO' AND msg LIKE 'hold walls (213a): D re-sized "
                               "between re-sets - the line''s room for the walls that are not anchors 6,000 rose 600 from "
                               "5,400%'")
        # the loop after: resting at their size - nothing written
        st.update({ex: _rest(out3, ex) for ex in ("D", "E")})
        assert _five(eng, c, 297_250.0, now + 180, st=st) == []
        # a fall again is 210b2's (the same 600 under the band 300)
        out5 = _five(eng, c, 296_650.0, now + 240, st=st)
        assert _quotes(out5, "D") == [(0.055, 3_333), (0.045, 3_333), (0.035, 3_333)]
        assert all("grown" not in i.reason for i in out5 if i.kind == "quote")
        _off(c)


def test_h213a_b_a_level_the_line_dropped_is_placed_again_on_the_rise(cfg, tmp_path):
    """the room falls to 4,600: K keeps its third (4,500), D and E get 50 each - under 25 a level, so their walls go; the
    room back at 6,000 (a rise of 1,400 over K's resting 4,500's band 225): D and E placed again at 5,555, though their levels
    rested before (210b2: they wait for the re-set)"""
    for both in (True, False):
        eng, c, now = _churn(cfg, tmp_path / str(both), both)
        out = _five(eng, c, 297_250.0, now)
        st = {ex: _rest(out, ex) for ex in ("C", "K")}
        st.update({ex: _rest(out, ex) for ex in ("D", "E")})
        out2 = _five(eng, c, 295_850.0, now + 60, st=st)
        gone = [i for i in out2 if i.exchange_id in ("D", "E")]
        assert [(i.kind, sorted(i.cancel_order_ids)) for i in gone] == [("cancel", ["D0", "D1", "D2"]),
                                                                         ("cancel", ["E0", "E1", "E2"])]
        assert not [i for i in out2 if i.exchange_id == "K"]  # (K kept at its third)
        st.update({"D": _empty("D"), "E": _empty("E")})
        out3 = _five(eng, c, 297_250.0, now + 120, st=st)
        if not both:
            assert out3 == []
            continue
        assert _quotes(out3, "D") == _quotes(out3, "E") == [(0.055, 5_555), (0.045, 5_555), (0.035, 5_555)]
        assert all("grown (213a: the room rose)" in i.reason and i.cancel_order_ids == [] for i in out3)
        assert abs(eng._hold_hb["fc"]["churn"]["band"] - 225.0) < 0.01
        _off(c)


def test_h213a_b_a_small_rise_holds_the_walls_as_they_rest(cfg, tmp_path):
    """after the fall to 3,333 (the room 5,400), a rise of 200 (under 5% of their resting 5,400: 270): D and E held, said
    once; the hourly re-set takes the line's size whatever the band"""
    eng, c, now = _churn(cfg, tmp_path, True)
    out = _five(eng, c, 297_250.0, now)
    st = {ex: _rest(out, ex) for ex in ("C", "K", "D", "E")}
    out2 = _five(eng, c, 296_650.0, now + 60, st=st)
    st.update({ex: _rest(out2, ex) for ex in ("D", "E")})
    assert _five(eng, c, 296_850.0, now + 120, st=st) == []
    ch = eng._hold_hb["fc"]["churn"]
    assert ch["held"] == ["D", "E"] and ch["room"] == 5_600.0 and ch["ref"]["D"] == 5_400.0
    assert eng.store.query("SELECT 1 x FROM events_log WHERE level='INFO' AND msg LIKE 'hold walls (213a): D, E - the line''s "
                           "room for the walls that are not anchors 5,600 is off the room they were sized at (5,400, 5,400) "
                           "by less than 5% of their resting walls 5,400 (270): their walls stay as they rest until it moves "
                           "that far or their re-set (the churn line)'")
    out4 = _five(eng, c, 296_850.0, now + H, st=st)
    assert _quotes(out4, "D") == [(0.055, 4_074), (0.045, 4_074), (0.035, 4_074)]
    assert all("re-set" in i.reason for i in out4 if i.exchange_id == "D")
    _off(c)


def _up(st, now, fills=(), pct=5.0):
    return Engine.hold_step_up(st, [0.04, 0.03, 0.02], 0.05, now, list(fills), 72.0, 0, None, T0, None, 0.005, pct)


def test_h213a_e_only_a_fill_of_5pct_of_its_wall_resets_its_level():
    st, px, _ = _up(None, T0 + 72 * H)
    assert px == [0.045, 0.035, 0.025]
    # 874's form: one-share fills on a wall of 73,427 - logged once, its clock and steps as they are
    f1 = [(T0 + 72.2 * H, 0.035, 1.0, 73_427.0), (T0 + 72.4 * H, 0.035, 1.0, 73_427.0), (T0 + 72.5 * H, 0.035, 3_671.0, 73_427.0)]
    st, px, logs = _up(st, T0 + 73 * H, f1)
    assert px == [0.045, 0.035, 0.025] and st["levels"][1]["steps"] == 1 and st["levels"][1]["since"] == T0 + 72 * H
    assert logs == ["level 2 (0.035): 3 fill(s) under 5% of its wall, 3,673 shares (the largest 3,671 of 73,427) - its clock "
                    "and steps as they are (213a)"]
    st2, px2, logs2 = _up(st, T0 + 74 * H, f1)  # (read again: said once)
    assert px2 == px and logs2 == []
    # 5% of 73,427 is 3,671.35: 3,672 resets it - back to its base, its clock from the fill
    f2 = f1 + [(T0 + 74.5 * H, 0.035, 3_672.0, 73_427.0)]
    st3, px3, logs3 = _up(st2, T0 + 75 * H, f2)
    assert px3 == [0.045, 0.03, 0.025] and st3["levels"][1]["since"] == T0 + 74.5 * H
    assert logs3 == ["level 2 (0.035): 1 fill(s), 3,672 shares, the last at 10-15 16:24 - its clock restarts and its 1 "
                     "step(s) over its base reset: back to 0.030"]
    # a fill with no size (a 3-item fill, or a rule without "YES bid N @") counts, as 210d; and 0 = any fill (210d)
    st4, px4, _ = _up(st, T0 + 73 * H, [(T0 + 72.2 * H, 0.035, 1.0)])
    assert px4[1] == 0.03
    st5, px5, _ = _up(st, T0 + 73 * H, f1[:1], pct=0.0)
    assert px5[1] == 0.03
    # a step restarts the clock (210d): 72 h after the step, not after the small fill
    st6, px6, logs6 = _up(st2, T0 + 144 * H)
    assert px6[1] == 0.04 and any(x.startswith("level 2: 0.035 -> 0.040 - no fill on it for 72 h (its clock from 10-15 13:54)")
                                  for x in logs6)


def test_h213a_e_in_the_engine_reads_the_size_from_the_rule(cfg, tmp_path):
    """C's level 3 stepped to 0.125 (its 375,000 wall); a 1-share fill on it - kept; then 50,000 (13%) - back to 0.120"""
    eng, c, u, now = _setup(cfg, tmp_path, pin=("C", "P"))
    _fills_table(eng)
    c.dump_hold_step_h, c.dump_hold_step_from, c.dump_hold_step_fill_pct = 72.0, _iso(now - 73 * H), 5.0
    out = _five(eng, c, 5_000_000.0, now)
    assert _quotes(out, "C") == [(0.14, 375_000), (0.135, 375_000), (0.125, 375_000)]
    st = {ex: _rest(out, ex) for ex in ("C", "K", "D", "E")}
    rule = "hold:wall-b0.125: hold walls (210): C YES bid 375,000 @ 0.125 (offer; re-set; resting o"
    ins = ("INSERT INTO fill_edges(fill_id, ts, exchange_id, market_id, side, price, qty, fv, edge, rule) VALUES"
           "(?, ?, 'C', 'mC', 'buy', 0.125, ?, 0.12, 0, ?)")
    eng.store.execute(ins, ("f1", now + 0.5 * H, 1.0, rule))
    assert not [i for i in _five(eng, c, 5_000_000.0, now + H + 60, st=st) if i.exchange_id == "C"]
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'hold walls (210d): C level 3 (0.125): 1 fill(s) under "
                           "5% of its wall, 1 shares (the largest 1 of 375,000) - its clock and steps as they are (213a)'")
    kv = json.loads(eng.store.one("SELECT value FROM kv WHERE key='hold_step'")["value"])
    assert [d["steps"] for d in kv["C"]["levels"]] == [0, 1, 1]
    eng.store.execute(ins, ("f2", now + 1.5 * H, 50_000.0, rule))
    c3 = [i for i in _five(eng, c, 5_000_000.0, now + 2 * H + 120, st=st) if i.exchange_id == "C"]
    assert [(i.kind, i.price, i.cancel_order_ids) for i in c3] == [("quote", 0.12, ["C2"])]
    _off(c)
    c.dump_hold_step_h, c.dump_hold_step_from, c.dump_hold_step_fill_pct = 0.0, "", 0.0
