import pytest

from sigcup.strategies import pairs
from sigcup.strategies.base import RaceInfo

from conftest import make_fv, make_state

BANK = 100_000.0


def legs2(d_bid, d_ask, r_bid, r_ask, size=100, fv_d=None, fv_r=None):
    # default FVs: each leg's own mid (realistic: the race's FVs then sum to about 1)
    fv_d = (d_bid + d_ask) / 2 if fv_d is None else fv_d
    fv_r = (r_bid + r_ask) / 2 if fv_r is None else fv_r
    d = make_state(make_fv(fv_d), bids=[(d_bid, size)] if d_bid else [], asks=[(d_ask, size)] if d_ask else [],
                   mid="1", ex="11")
    r = make_state(make_fv(fv_r), bids=[(r_bid, size)] if r_bid else [], asks=[(r_ask, size)] if r_ask else [],
                   mid="2", ex="12")
    return [d, r]


def race(n=2, residual=0.0, exhaustive=True):
    return RaceInfo("SEN:XX", [str(i) for i in range(1, n + 1)], ["D", "R", "I"][:n], residual, exhaustive)


def test_buy_all_when_asks_sum_below_1_minus_m(cfg, risk):
    out = pairs.generate_race(race(), legs2(0.30, 0.40, 0.45, 0.55, fv_d=0.42, fv_r=0.58), cfg, risk, BANK)
    assert len(out) == 2
    assert {i.side for i in out} == {"bid"}
    assert {i.price for i in out} == {0.40, 0.55}
    assert len({i.group_id for i in out}) == 1
    assert all(i.qty == 100 for i in out)


def test_no_buy_all_at_threshold(cfg, risk):
    # 0.43 + 0.55 = 0.98 = 1 - m -> not strictly below
    assert pairs.generate_race(race(), legs2(0.30, 0.43, 0.45, 0.55), cfg, risk, BANK) == []


def test_non_exhaustive_race_needs_residual_room(cfg, risk):
    r = race(residual=0.09, exhaustive=False)
    assert pairs.generate_race(r, legs2(0.30, 0.40, 0.45, 0.55), cfg, risk, BANK) == []  # 0.95 vs 0.89
    out = pairs.generate_race(r, legs2(0.20, 0.30, 0.45, 0.55), cfg, risk, BANK)  # 0.85 < 0.89
    assert out == []  # allow_buy_all_nonexhaustive is False and residual > 1%


def test_small_residual_treated_as_exhaustive(cfg, risk):
    r = race(residual=0.005, exhaustive=False)
    out = pairs.generate_race(r, legs2(0.30, 0.40, 0.45, 0.55, fv_d=0.42, fv_r=0.575), cfg, risk, BANK)
    assert len(out) == 2


def test_sell_all_when_bids_sum_above_1_plus_m(cfg, risk):
    out = pairs.generate_race(race(), legs2(0.50, 0.60, 0.55, 0.70, fv_d=0.48, fv_r=0.52), cfg, risk, BANK)
    sells = [i for i in out if i.side == "ask"]
    assert len(sells) == 2 and {i.price for i in sells} == {0.50, 0.55}


def test_sell_all_safe_even_if_not_exhaustive(cfg, risk):
    out = pairs.generate_race(race(residual=0.2, exhaustive=False), legs2(0.50, 0.60, 0.55, 0.70, fv_d=0.40, fv_r=0.45),
                              cfg, risk, BANK)
    assert len([i for i in out if i.side == "ask"]) == 2


def test_three_way_race(cfg, risk):
    legs = legs2(0.30, 0.35, 0.40, 0.45, fv_d=0.36, fv_r=0.50)
    legs.append(make_state(make_fv(0.14), bids=[(0.05, 50)], asks=[(0.10, 50)], mid="3", ex="13"))
    out = pairs.generate_race(race(3), legs, cfg, risk, BANK)  # 0.35+0.45+0.10 = 0.90 < 0.98
    assert len(out) == 3 and all(i.qty == 50 for i in out)


def test_requires_fv_on_every_leg(cfg, risk):
    legs = legs2(0.30, 0.40, 0.45, 0.55)
    legs[1].fv = make_fv(None)
    assert pairs.generate_race(race(), legs, cfg, risk, BANK) == []


def test_qty_limited_by_cap(cfg, risk):
    out = pairs.generate_race(race(), legs2(0.30, 0.40, 0.45, 0.55, size=1_000_000, fv_d=0.42, fv_r=0.58), cfg, risk, BANK)
    # leg 2 at 0.55: cap 5000 / 0.55 = 9090
    assert all(i.qty == 9090 for i in out)


def test_skip_when_a_leg_alone_would_be_bad(cfg, risk):
    # DE-Senate-like: D bid 0.95 vs FV 0.991 (-4.1 pts alone), R bid 0.08 vs FV 0.009 (+7.1 pts):
    # sum of bids 1.03 > 1.02, but if R's liquidity goes elsewhere the D leg is a bad trade alone.
    legs = legs2(0.95, None, 0.08, 0.16, fv_d=0.991, fv_r=0.009)
    legs[0].book.asks = []
    assert [i for i in pairs.generate_race(race(), legs, cfg, risk, BANK) if i.side == "ask"] == []
    cfg.pairs.min_leg_edge_pts = -5.0
    assert len([i for i in pairs.generate_race(race(), legs, cfg, risk, BANK) if i.side == "ask"]) == 2


def test_disabled(cfg, risk):
    cfg.pairs.enabled = False
    assert pairs.generate_race(race(), legs2(0.30, 0.40, 0.45, 0.55), cfg, risk, BANK) == []
