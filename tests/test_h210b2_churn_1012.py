"""The strategist's 10-12 20:2x item 2 (210b's churn line, ORDERS_STRAT_10-12_2016_A): "the four's walls re-place only when
the free-cash line's room moves by 5% or more of their resting total, or at the hourly re-set, whichever first". As built
(catcher.dump_hold_churn_pct): between re-sets the walls that are not anchors shrink only once the line's room for them has
fallen that % of their resting total below the room they were sized at; under it they stay as they rest; growth waits for
the re-set as in 210a; the anchors are not gated. 0: 210b as staged."""
from test_h210_1012 import _quotes
from test_h210b_1012 import _five, _off, _rest
from test_hold_1011 import _setup

H = 3600.0


def test_h210b2_a_small_fall_of_the_room_leaves_the_walls_as_they_rest(cfg, tmp_path):
    """room 6,000 (the floor's line 152,250 less the anchor's 146,250): K at its third (33,334 a level), D and E at 5,555.
    Their resting total 6,000 at their prices: 5% is 300. The room falls 200 (cash 297,050): nothing written, D and E held;
    without the line D's and E's six walls re-place at 4,814. It falls 600 (296,650): D and E re-sized to 3,333 a level"""
    eng, c, u, now = _setup(cfg, tmp_path, pin=("C", "P"))
    c.dump_hold_churn_pct = 5.0
    out = _five(eng, c, 297_250.0, now)
    assert _quotes(out, "D") == _quotes(out, "E") == [(0.055, 5_555), (0.045, 5_555), (0.035, 5_555)]
    st = {ex: _rest(out, ex) for ex in ("C", "K", "D", "E")}
    ch = eng._hold_hb["fc"]["churn"]
    assert ch["pct"] == 5.0 and ch["room"] == 6_000.0 and ch["held"] == [] and ch["ref"]["D"] == 6_000.0
    assert "C" not in ch["ref"] and ch["band"] == 0.0  # (nothing rests yet at the first loop)
    out2 = _five(eng, c, 297_050.0, now + 60, st=st)
    assert out2 == []
    ch2 = eng._hold_hb["fc"]["churn"]
    assert ch2["held"] == ["D", "E"] and ch2["room"] == 5_800.0 and ch2["ref"]["D"] == 6_000.0
    assert abs(ch2["rest"] - 6_000.0) < 0.1 and abs(ch2["band"] - 300.0) < 0.01
    assert eng.store.query("SELECT 1 x FROM events_log WHERE level='INFO' AND msg LIKE 'hold walls (210b): D, E - the line''s "
                           "room for the walls that are not anchors 5,800 is under the room they were sized at (6,000, "
                           "6,000) by less than 5% of their resting walls 6,000 (300)%'")
    out3 = _five(eng, c, 296_650.0, now + 120, st=st)
    assert _quotes(out3, "D") == _quotes(out3, "E") == [(0.055, 3_333), (0.045, 3_333), (0.035, 3_333)]
    assert not [i for i in out3 if i.exchange_id in ("C", "K")]
    assert eng._hold_hb["fc"]["churn"]["ref"]["D"] == 5_400.0 and eng._hold_hb["fc"]["churn"]["held"] == []
    assert eng.store.query("SELECT 1 x FROM events_log WHERE level='INFO' AND msg LIKE 'hold walls (210b): D re-sized between "
                           "re-sets - the line''s room for the walls that are not anchors 5,400 fell 600 from 6,000%'")
    # the line off (0): the same 200 re-places D's and E's six walls at 4,814 (210b as staged)
    eng2, c2, u2, now2 = _setup(cfg, tmp_path / "b", pin=("C", "P"))
    c2.dump_hold_churn_pct = 0.0
    out4 = _five(eng2, c2, 297_250.0, now2)
    st2 = {ex: _rest(out4, ex) for ex in ("C", "K", "D", "E")}
    out5 = _five(eng2, c2, 297_050.0, now2 + 60, st=st2)
    assert _quotes(out5, "D") == _quotes(out5, "E") == [(0.055, 4_814), (0.045, 4_814), (0.035, 4_814)]
    assert "churn" not in eng2._hold_hb["fc"]
    _off(c)


def test_h210b2_the_re_set_takes_the_line_and_the_anchor_is_not_gated(cfg, tmp_path):
    eng, c, u, now = _setup(cfg, tmp_path, pin=("C", "P"))
    c.dump_hold_churn_pct = 5.0
    out = _five(eng, c, 297_250.0, now)
    st = {ex: _rest(out, ex) for ex in ("C", "K", "D", "E")}
    assert _five(eng, c, 297_050.0, now + 60, st=st) == []  # (held)
    # the hourly re-set: every wall at the line's size now (cash back: x0.4938 for all four), the room it was sized at 20,000
    out2 = _five(eng, c, 311_250.0, now + H, st=st)
    for ex in ("K", "D", "E"):
        assert _quotes(out2, ex) == [(0.055, 49_382), (0.045, 49_382), (0.035, 49_382)]
    assert eng._hold_hb["fc"]["churn"]["ref"]["D"] == 20_000.0
    # the line under the anchor's walls (140,000 < 146,250): the anchor shrinks at once and the others go, whatever the line
    eng2, c2, u2, now2 = _setup(cfg, tmp_path / "b", pin=("C", "P"))
    c2.dump_hold_churn_pct = 5.0
    out3 = _five(eng2, c2, 297_250.0, now2)
    st2 = {ex: _rest(out3, ex) for ex in ("C", "K", "D", "E")}
    out4 = _five(eng2, c2, 285_000.0, now2 + 60, st=st2)
    assert _quotes(out4, "C") == [(0.14, 358_974), (0.13, 358_974), (0.12, 358_974)]
    gone = sorted(x for i in out4 if i.kind == "cancel" for x in i.cancel_order_ids)
    assert gone == ["D0", "D1", "D2", "E0", "E1", "E2", "K0", "K1", "K2"]
    _off(c)
