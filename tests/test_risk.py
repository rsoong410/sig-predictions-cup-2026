import pytest

from sigcup.db import Store
from sigcup.risk import RiskManager, kelly_fraction_full, mark_value, position_exposure

from conftest import make_fv, make_order, make_state

BANK = 100_000.0


def test_kelly_formula():
    assert kelly_fraction_full("bid", 0.50, 0.60) == pytest.approx(0.2)
    assert kelly_fraction_full("ask", 0.50, 0.40) == pytest.approx(0.2)  # NO at 0.5 with p(NO)=0.6
    assert kelly_fraction_full("bid", 0.60, 0.50) == 0.0


def test_quarter_kelly_stake(cfg, risk):
    ms = make_state(make_fv(0.60))
    d = risk.size(ms, "bid", 0.50, 0.60, BANK)
    assert d.kelly_qty == int(0.25 * 0.2 * BANK / 0.50)  # 10000
    assert d.cap_qty == int(0.05 * BANK / 0.50)  # 10000
    assert d.qty == 10_000


def test_cap_counts_resting_orders(cfg, risk):
    ms = make_state(make_fv(0.90), orders=[make_order("o", "bid", 0.50, 6000)])
    d = risk.size(ms, "bid", 0.50, 0.90, BANK)
    assert d.cap_qty == 4000  # (5000 - 3000) / 0.5


def test_reducing_not_capped(cfg, risk):
    ms = make_state(make_fv(0.30), position=20_000, avg_cost=0.5)  # 10k exposure, 2x cap
    d = risk.size(ms, "ask", 0.40, 0.30, BANK, use_kelly=False)
    assert d.reducing_qty == 20_000 and d.qty >= 20_000


def test_cap_pct_override_for_election_night(cfg):
    cfg.trading.mode = "election_night"
    r = RiskManager(cfg)
    assert r.cap_pct() == 15.0
    assert r.market_cap(BANK) == 15_000


def test_exposure_and_mark():
    assert position_exposure(100, 0.4, 0.5) == pytest.approx(40)
    assert position_exposure(-100, 0.3, 0.5) == pytest.approx(30)
    assert position_exposure(-100, None, 0.8) == pytest.approx(20)
    assert mark_value(100, 0.7) == pytest.approx(70)
    assert mark_value(-100, 0.7) == pytest.approx(30)


def test_kill_switch_file(cfg, tmp_path):
    r = RiskManager(cfg)
    assert not r.stop_requested()
    (tmp_path / "STOP").write_text("stop")
    assert r.stop_requested()


def test_daily_loss_pauses(cfg, tmp_path):
    store = Store.open(tmp_path / "d.db")
    r = RiskManager(cfg, store)
    now = 1_801_000_000.0
    assert r.daily_status(100_000, now) == (False, "")  # records start
    assert r.daily_status(96_000, now + 60)[0] is False  # -4%
    assert r.daily_status(94_000, now + 120) == (False, "")  # -6% > 5%: the first breached reading
    paused, why = r.daily_status(94_000, now + 160)  # seen again >= 30 s later: paused
    assert paused and "daily loss" in why
    assert r.daily_status(99_000, now + 180)[0] is True  # stays paused today
    r.resume_today(now + 200)
    assert r.daily_status(99_000, now + 240)[0] is False
    # next day starts fresh
    assert r.daily_status(90_000, now + 86_400)[0] is False
