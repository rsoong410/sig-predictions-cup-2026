"""The strategist's 10-10 13:5x item 1 (205d): catcher.cheap_band_market_pct_by - a market's own band market cap in place
of cheap_band_market_pct there (its room, the touch ladder's band checks, the replay's rule BAND); empty = as before."""
from test_morning_1004 import _band_engine, _q


def test_bandby_a_market_with_its_own_cap_fills_to_it_the_others_keep_eight_pct(cfg, tmp_path):
    eng, states, now = _band_engine(cfg, tmp_path)
    states["mB"].position, states["mB"].avg_cost = 40_000, 0.25  # 10,000 of band stock: over 8% - no bid as built
    out = eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    assert not _q(out, "B")
    cfg.catcher.cheap_band_market_pct_by = {"B": 15.0}  # its own 15%: 5,000 of room
    out = eng._catchers(states, 100_000.0, False, now + 1, cash=500_000.0)
    assert abs(_q(out, "B")[0].qty * 0.20 - 5_000) <= 1
    bd = eng.band_state(states, 100_000.0, now + 1)
    assert bd["cap_m"] == 8_000.0 and bd["cap_m_ex"] == {"B": 15_000.0} and abs(bd["room_ex"]["B"] - 5_000.0) < 1e-6
    # another market keeps the global 8%
    cfg.catcher.cheap_band_market_pct_by = {"X": 30.0}
    bd2 = eng.band_state(states, 100_000.0, now + 2)
    assert bd2["cap_m_ex"] == {} and bd2["room_ex"]["B"] == 0.0
