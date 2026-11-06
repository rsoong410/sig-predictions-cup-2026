import pytest

from sigcup.strategies import taker

from conftest import make_fv, make_state

BANK = 100_000.0


def by_side(intents):
    return {i.side: i for i in intents}


def test_lifts_offer_below_fv_minus_t(cfg, risk):
    ms = make_state(make_fv(0.60), asks=[(0.55, 100), (0.58, 100)])
    out = by_side(taker.generate(ms, cfg, risk, BANK))
    assert out["bid"].price == pytest.approx(0.55)  # 0.58 is inside fv - 4pts = 0.56? no: 0.58 > 0.56
    assert out["bid"].qty == 100
    assert out["bid"].ttl_s == cfg.taker.ioc_ttl_s
    assert out["bid"].kind == "take"


def test_hits_bid_above_fv_plus_t(cfg, risk):
    ms = make_state(make_fv(0.40), bids=[(0.46, 300), (0.45, 300), (0.43, 300)])
    out = by_side(taker.generate(ms, cfg, risk, BANK))
    assert out["ask"].price == pytest.approx(0.45)  # 0.44 threshold: 0.46 and 0.45 qualify
    assert out["ask"].qty == 600


def test_exactly_at_threshold_is_taken(cfg, risk):
    ms = make_state(make_fv(0.60), asks=[(0.56, 10)])
    assert by_side(taker.generate(ms, cfg, risk, BANK))["bid"].qty == 10


def test_not_taken_inside_threshold(cfg, risk):
    ms = make_state(make_fv(0.60), asks=[(0.565, 10)], bids=[(0.635, 10)])
    assert taker.generate(ms, cfg, risk, BANK) == []


def test_depth_levels_capped(cfg, risk):
    cfg.taker.max_depth_levels = 2
    ms = make_state(make_fv(0.60), asks=[(0.40, 10), (0.45, 10), (0.50, 10)])
    out = by_side(taker.generate(ms, cfg, risk, BANK))
    assert out["bid"].price == pytest.approx(0.45)
    assert out["bid"].qty == 20


def test_stale_fv_needs_wider_threshold(cfg, risk):
    ms = make_state(make_fv(0.60, stale=True, age=1200), asks=[(0.54, 10)])
    assert taker.generate(ms, cfg, risk, BANK) == []  # needs <= 0.52 when stale (t + 4)
    ms = make_state(make_fv(0.60, stale=True, age=1200), asks=[(0.52, 10)])
    assert by_side(taker.generate(ms, cfg, risk, BANK))["bid"].qty == 10


def test_low_conf_adds_extra(cfg, risk):
    ms = make_state(make_fv(0.60, conf="low"), asks=[(0.55, 10)])
    assert taker.generate(ms, cfg, risk, BANK) == []  # needs <= 0.54
    ms = make_state(make_fv(0.60, conf="low"), asks=[(0.54, 10)])
    assert taker.generate(ms, cfg, risk, BANK)


def test_election_night_threshold(cfg, risk):
    cfg.trading.mode = "election_night"
    ms = make_state(make_fv(0.60), asks=[(0.585, 10)])
    assert by_side(taker.generate(ms, cfg, risk, BANK))["bid"].qty == 10


def test_no_takes_outside_the_fv_band(cfg, risk):
    """10-01 pm (A1): taker off where FV > 0.90 or < 0.10 (normal mode only)."""
    cfg.taker.min_fv, cfg.taker.max_fv = 0.10, 0.90
    assert taker.generate(make_state(make_fv(0.97), asks=[(0.90, 100)]), cfg, risk, BANK) == []
    assert taker.generate(make_state(make_fv(0.05), bids=[(0.15, 100)]), cfg, risk, BANK) == []
    assert taker.generate(make_state(make_fv(0.60), asks=[(0.50, 100)]), cfg, risk, BANK)
    cfg.trading.mode = "election_night"  # called races sweep at 0.99: the band never applies then
    assert taker.generate(make_state(make_fv(0.97), asks=[(0.90, 100)]), cfg, risk, BANK)


def test_no_fv_no_trade(cfg, risk):
    ms = make_state(make_fv(None), asks=[(0.05, 1000)])
    assert taker.generate(ms, cfg, risk, BANK) == []


def test_cap_limits_size(cfg, risk):
    ms = make_state(make_fv(0.90), asks=[(0.50, 100_000)])
    out = by_side(taker.generate(ms, cfg, risk, BANK))
    assert out["bid"].qty * 0.50 <= 0.05 * BANK + 1e-6
    assert out["bid"].qty == 10_000


def test_cap_already_used_means_no_trade(cfg, risk):
    ms = make_state(make_fv(0.90), asks=[(0.50, 100_000)], position=10_000, avg_cost=0.5)
    assert taker.generate(ms, cfg, risk, BANK) == []


def test_reducing_trade_allowed_at_cap(cfg, risk):
    # long a full cap; bids far above fv -> selling reduces risk, allowed
    ms = make_state(make_fv(0.40), bids=[(0.60, 3000)], position=10_000, avg_cost=0.5)
    out = by_side(taker.generate(ms, cfg, risk, BANK))
    assert out["ask"].qty == 3000


def test_closed_market_ignored(cfg, risk):
    ms = make_state(make_fv(0.60), asks=[(0.40, 10)], status="closed")
    assert taker.generate(ms, cfg, risk, BANK) == []
