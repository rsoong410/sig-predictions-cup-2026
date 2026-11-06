"""The strategist's orders of 10-06 11:1x for session B: item 5 (deploy 190) - two more pinned dump markets; where the
entry formula has no bracket the dump bid rests at the market's median dump reach over 72 h, sized as every dump-size
bid; a dump market's own three exit multipliers - and item 10, a market's fixed exits count as exits in every list."""
from conftest import make_fv, make_state
from test_b_evening_1005 import NOW, _wlot
from test_catcher_unwind import engine0
from test_dump_1005 import _dump_setup


def _pin(cfg, eng, reach, bracket, markets=("C",)):
    c = cfg.catcher
    c.dump_pin, c.dump_pin_reach, c.dump_pin_reach_h = list(markets), list(markets), 72.0
    reach["C"] = (0.07, 0.15, 6, 6, 0.5, bracket, 0.5)  # (index 5: the bracket positive or not)
    seen = []

    def r72(ms, now, hours):
        seen.append(hours)
        return {"bid": 0.06, "ask": 0.16, "n_dump": 8, "n_buy": 5, "dn": -0.01, "up": 0.11}

    eng.dump_reach_h = r72
    return seen


def _quotes(out, ex):
    return [i for i in out if i.kind == "quote" and i.exchange_id == ex]


def test_190_a_pinned_market_with_no_bracket_bids_at_its_72h_median_dump_reach_sized_as_a_dump_bid(cfg, tmp_path):
    eng, states, now, reach = _dump_setup(cfg, tmp_path, cash=500_000.0, listed=())  # C on no 6-hourly list: pinned only
    seen = _pin(cfg, eng, reach, False)
    out = eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    qs = _quotes(out, "C")
    assert [i.strategy for i in qs] == ["catcher:wall-cb0.060"]  # the median dump reach over 72 h, not reach[0] (0.07)
    assert seen and set(seen) == {72.0}
    b = eng._dump_hb["bids"]["C"]  # sized as every dump-size bid: its ranked size plus the extra
    assert b["past_ranked"] > 0 and abs(b["cash"] - b["ranked"] - b["past_ranked"]) <= 1
    assert abs(qs[0].qty * qs[0].price - b["cash"]) <= 1
    assert eng._pin_reach_hb["C"] == {"side": "YES", "px": 0.06, "n": 8, "median_pts": -1.0, "fv": 0.05}


def test_190_where_the_formula_has_a_bracket_its_own_level_stands_and_off_nothing_falls_back(cfg, tmp_path):
    eng, states, now, reach = _dump_setup(cfg, tmp_path / "a", cash=500_000.0, listed=())
    _pin(cfg, eng, reach, True)
    out = eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    assert [i.price for i in _quotes(out, "C")] == [0.07] and "C" not in (eng._pin_reach_hb or {})
    eng2, states2, now2, reach2 = _dump_setup(cfg, tmp_path / "b", cash=500_000.0, listed=())
    _pin(cfg, eng2, reach2, False)
    cfg.catcher.dump_pin_reach = []  # pinned, no fallback: no bid without a bracket, as before
    assert not _quotes(eng2._catchers(states2, 100_000.0, False, now2, cash=500_000.0), "C")


def test_190_a_no_cheap_market_bids_its_no_at_the_buy_sweeps_reach_and_none_without_a_cheap_side(cfg, tmp_path):
    eng, states, now, reach = _dump_setup(cfg, tmp_path, cash=500_000.0, listed=())
    _pin(cfg, eng, reach, False)
    cfg.catcher.cheap_mid_lo, cfg.catcher.cheap_mid_hi = 0.35, 0.65  # (the live lines: NO is cheap at a mid of 0.65+)
    eng.dump_reach_h = lambda ms, now, h: {"bid": 0.66, "ask": 0.73, "n_dump": 4, "n_buy": 6, "dn": 0.09, "up": -0.02}
    lv = eng.dump_pin_level(make_state(make_fv(0.75), bids=[(0.74, 5_000)], asks=[(0.76, 5_000)], mid="mC", ex="C"), now)
    # the YES buy sweeps' reach (0.73) would cross the others' bid 0.74: one tick over it, a NO bid at 0.255
    assert lv is not None and lv.side == "ask" and lv.price == 0.745 and lv.tag == "catcher:wall-ca0.745"
    assert eng._pin_reach_hb["C"] == {"side": "NO", "px": 0.745, "n": 6, "median_pts": -2.0, "fv": 0.75}
    assert eng.dump_pin_level(make_state(make_fv(0.50), bids=[(0.49, 5_000)], asks=[(0.51, 5_000)], mid="mC", ex="C"),
                              now) is None  # a mid of 0.50: neither side cheap
    assert eng._pin_reach_hb["C"] == {"why": "neither side cheap"}


def test_190_a_dump_markets_own_three_exits_and_177s_for_the_others(cfg, tmp_path):
    eng, states, now, reach = _dump_setup(cfg, tmp_path, listed=())
    c, u = cfg.catcher, cfg.unwind
    c.dump_pin = ["C", "R1"]
    u.dump_exit_mults, u.dump_exit_mults_by = [1.11, 1.185, 1.30], {"C": [1.185, 1.30, 1.44]}
    _wlot(eng, "LC", "C", "YES", 0.12, 3_000, now - 600, origin="catcher:wall-cb0.120")
    _wlot(eng, "LR", "R1", "YES", 0.12, 3_000, now - 600, origin="catcher:wall-cb0.120")
    states["mC"].position, states["mR1"].position = 3_000.0, 3_000.0
    lv = eng.dump_exit_levels(states, now)
    assert lv["C"] == [[0.14, 1000], [0.155, 1000], [0.175, 1000]]  # 0.12 x 1.185 / 1.30 / 1.44 on the grid
    assert lv["R1"] == [[0.135, 1000], [0.14, 1000], [0.155, 1000]]  # 177's three: x 1.11 / 1.185 / 1.30


def test_item10_a_markets_fixed_exits_keep_it_off_the_no_exit_list(cfg, tmp_path):
    eng = engine0(cfg, tmp_path)
    u = cfg.unwind
    u.noexit_max_age_h = 24.0
    _wlot(eng, "LK", "K", "NO", 0.137, 10_000, NOW - 30 * 3600)
    st = {"mK": make_state(make_fv(0.97), bids=[(0.88, 50_000)], asks=[(0.90, 50_000)], mid="mK", ex="K",
                           position=-10_000.0, avg_cost=0.137)}
    eng._noexit = {"K": ("NO", 10_000.0)}
    assert "K" in eng.noexit_old(st, NOW)  # no fixed exits: listed as before
    u.fixed_exits = {"K": [[0.895, 10_000]]}
    assert "K" in eng.fixed_exit_markets() and eng.noexit_old(st, NOW) == {}
    u.fixed_exits = {}
    eng._dump_exit_lv = {"K": [[0.88, 10_000]]}  # a dump market's three a fill are fixed exits too
    assert eng.noexit_old(st, NOW) == {}
