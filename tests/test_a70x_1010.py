"""The strategist's 10-09 22:0x item 4, A70 at 1.5x: per-market overrides so only 1077's and 1074's walls grow - a market's
own order cap for its cheap-side (dump-size) bid (catcher.max_level_qty_by) and its race's own cap
(catcher.cheap_race_pct_by); every other market and race as before."""
from test_b190_1006 import _quotes
from test_dump_1005 import _dump_setup


def test_a70x_a_markets_own_order_cap_for_its_dump_bid(cfg, tmp_path):
    eng, states, now, reach = _dump_setup(cfg, tmp_path, cash=500_000.0)  # C on the dump list: 22,000 at 0.07 wanted
    c = cfg.catcher
    c.max_level_qty = 100_000
    out = eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    assert [i.qty for i in _quotes(out, "C")] == [100_000]  # (22,000 / 0.07 = 314,285, held to the order cap)
    c.max_level_qty_by = {"C": 150_000}
    try:
        eng2, states2, now2, _r = _dump_setup(cfg, tmp_path / "b", cash=500_000.0)
        out2 = eng2._catchers(states2, 100_000.0, False, now2, cash=500_000.0)
        assert [i.qty for i in _quotes(out2, "C")] == [150_000]
        assert eng2._dump_hb["bids"]["C"]["bound"] == "the order cap"
    finally:
        c.max_level_qty_by = {}


def test_a70x_a_races_own_cap(cfg, tmp_path):
    eng, states, now, reach = _dump_setup(cfg, tmp_path, cash=500_000.0)
    c = cfg.catcher
    c.cheap_race_pct = 5.0  # 5,000 of a 100,000 bankroll a race
    cash0 = sum(i.qty * i.price for i in _quotes(eng._catchers(states, 100_000.0, False, now, cash=500_000.0), "C"))
    assert 0 < cash0 <= 5_000 + 1
    c.cheap_race_pct_by = {"C": 10.0}
    try:
        eng2, states2, now2, _r = _dump_setup(cfg, tmp_path / "b", cash=500_000.0)
        c.cheap_race_pct = 5.0  # (_dump_setup sets 25)
        out2 = eng2._catchers(states2, 100_000.0, False, now2, cash=500_000.0)
        cash2 = sum(i.qty * i.price for i in _quotes(out2, "C"))
        assert 5_000 + 1 < cash2 <= 10_000 + 1
        rc = eng2._race_cap
        rk_c = states2["mC"].race_key or "m:mC"
        assert abs(rc["cap_by"][rk_c] - 10_000.0) < 1e-6 and abs(rc["cap"] - 5_000.0) < 1e-6
        # R1's race keeps the 5%
        assert all(abs(v - 10_000.0) < 1e-6 for v in rc["cap_by"].values()) and states2["mR1"].race_key not in rc["cap_by"]
    finally:
        c.cheap_race_pct_by = {}
