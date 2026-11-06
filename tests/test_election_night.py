import pytest

from sigcup.config import ElectionNightCfg
from sigcup.kalshi.reader import KQuote
from sigcup.strategies import election_night as en

from conftest import make_fv, make_state

BANK = 100_000.0


def kq(mid, ts, spread=0.004, result=None):
    return KQuote("K", ts, mid - spread / 2, mid + spread / 2, 1, 1, None, 0, 0, "active", result)


def test_crossing_then_confirm_two_polls():
    d = en.CallDetector(ElectionNightCfg())
    assert d.update(kq(0.80, 1)) is None
    assert d.update(kq(0.96, 2)) is None  # first poll outside
    assert d.update(kq(0.97, 3)) == "yes"  # stays for 2 polls


def test_same_poll_twice_does_not_count():
    d = en.CallDetector(ElectionNightCfg())
    d.update(kq(0.80, 1))
    d.update(kq(0.96, 2))
    assert d.update(kq(0.96, 2)) is None  # identical timestamp = same poll


def test_blip_does_not_call():
    d = en.CallDetector(ElectionNightCfg())
    d.update(kq(0.80, 1))
    d.update(kq(0.96, 2))
    assert d.update(kq(0.90, 3)) is None
    assert d.update(kq(0.96, 4)) is None


def test_safe_seat_needs_snap_level():
    d = en.CallDetector(ElectionNightCfg())
    assert d.update(kq(0.975, 1)) is None  # was never inside the band
    assert d.update(kq(0.975, 2)) is None
    d.update(kq(0.995, 3))
    assert d.update(kq(0.996, 4)) == "yes"


def test_no_call_and_uncall():
    d = en.CallDetector(ElectionNightCfg())
    d.update(kq(0.30, 1))
    d.update(kq(0.04, 2))
    assert d.update(kq(0.03, 3)) == "no"
    assert d.update(kq(0.20, 4)) is None  # walked back


def test_kalshi_result_is_immediate():
    d = en.CallDetector(ElectionNightCfg())
    assert d.update(kq(0.5, 1, result="yes")) == "yes"


def test_called_fv_respects_flip():
    cfg = ElectionNightCfg()
    fv = en.called_fv(make_fv(0.97), "yes", cfg)
    assert fv.fv == pytest.approx(0.99) and fv.source == "called"
    flipped = en.called_fv(make_fv(0.03, flip=True), "yes", cfg)
    assert flipped.fv == pytest.approx(0.01)


def test_sweep_after_yes_call(cfg, risk):
    cfg.trading.mode = "election_night"
    fv = en.called_fv(make_fv(0.97), "yes", cfg.election_night)
    ms = make_state(fv, asks=[(0.60, 100), (0.90, 100), (0.975, 100)])
    out = en.generate(ms, cfg, risk, BANK)
    assert len(out) == 1 and out[0].side == "bid"
    assert out[0].price == pytest.approx(0.90) and out[0].qty == 200


def test_sweep_after_no_call(cfg, risk):
    cfg.trading.mode = "election_night"
    fv = en.called_fv(make_fv(0.03), "no", cfg.election_night)
    ms = make_state(fv, bids=[(0.40, 100), (0.10, 100), (0.02, 100)])
    out = en.generate(ms, cfg, risk, BANK)
    assert out[0].side == "ask" and out[0].price == pytest.approx(0.10) and out[0].qty == 200


def test_no_sweep_outside_election_mode(cfg, risk):
    fv = en.called_fv(make_fv(0.97), "yes", cfg.election_night)
    ms = make_state(fv, asks=[(0.60, 100)])
    assert en.generate(ms, cfg, risk, BANK) == []
