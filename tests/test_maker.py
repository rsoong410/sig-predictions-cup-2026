import pytest

from sigcup.strategies import maker
from sigcup.strategies.base import PRIORITY_URGENT_CANCEL

from conftest import make_fv, make_order, make_state, qmeta

BANK = 100_000.0


def quotes(intents):
    return {i.side: i for i in intents if i.kind == "quote"}


def test_basic_quotes_around_fv(cfg, risk):
    ms = make_state(make_fv(0.60, spread=0.01))
    q = quotes(maker.generate(ms, cfg, risk, BANK))
    # s_eff = 3 pts + 1.0 x half-spread (0.005) = 0.035
    assert q["bid"].price == pytest.approx(0.565)
    assert q["ask"].price == pytest.approx(0.635)
    assert q["bid"].ttl_s == cfg.maker.quote_ttl_s


def test_prices_on_tick_and_rounded_away_from_fv(cfg, risk):
    ms = make_state(make_fv(0.6012, spread=0.004))
    q = quotes(maker.generate(ms, cfg, risk, BANK))
    for side in ("bid", "ask"):
        assert round(q[side].price / 0.005, 6) == round(q[side].price / 0.005)
    assert q["bid"].price <= 0.6012 - 0.03
    assert q["ask"].price >= 0.6012 + 0.03


def test_touch_aware_pennies_wide_competition(cfg, risk):
    ms = make_state(make_fv(0.60), bids=[(0.40, 50)], asks=[(0.80, 50)])
    q = quotes(maker.generate(ms, cfg, risk, BANK))
    assert q["bid"].price == pytest.approx(0.405)
    assert q["ask"].price == pytest.approx(0.795)


def test_touch_aware_off_uses_plain_fv_minus_s(cfg, risk):
    cfg.maker.touch_aware = False
    ms = make_state(make_fv(0.60), bids=[(0.40, 50)], asks=[(0.80, 50)])
    q = quotes(maker.generate(ms, cfg, risk, BANK))
    assert q["bid"].price == pytest.approx(0.565)


def test_never_crosses_others(cfg, risk):
    # someone offers at 0.55 < fv - s: maker must not cross (taker's job), it rests below.
    ms = make_state(make_fv(0.60), asks=[(0.55, 10)])
    q = quotes(maker.generate(ms, cfg, risk, BANK))
    assert q["bid"].price == pytest.approx(0.545)


def test_low_confidence_widens(cfg, risk):
    ms = make_state(make_fv(0.60, conf="low"))
    q = quotes(maker.generate(ms, cfg, risk, BANK))
    assert q["bid"].price == pytest.approx(0.545)  # 0.60 - (0.03 + 0.005 + 0.02)
    assert q["ask"].price == pytest.approx(0.655)


def test_wide_kalshi_spread_widens(cfg, risk):
    ms = make_state(make_fv(0.60, spread=0.06))
    q = quotes(maker.generate(ms, cfg, risk, BANK))
    assert q["bid"].price == pytest.approx(0.54)  # 0.60 - 0.03 - 0.03
    assert q["ask"].price == pytest.approx(0.66)


def test_inventory_skew_leans_away_from_held_side(cfg, risk):
    flat = quotes(maker.generate(make_state(make_fv(0.50)), cfg, risk, BANK))
    # long YES worth half a cap (5% of 100k = 5000; 5000 shares at 0.5 = 2500) -> skew 1 pt
    long_ = quotes(maker.generate(make_state(make_fv(0.50), position=5_000, avg_cost=0.5), cfg, risk, BANK))
    assert long_["bid"].price == pytest.approx(flat["bid"].price - 0.01)
    assert long_["ask"].price == pytest.approx(flat["ask"].price - 0.01)
    short = quotes(maker.generate(make_state(make_fv(0.50), position=-5_000, avg_cost=0.5), cfg, risk, BANK))
    assert short["bid"].price == pytest.approx(flat["bid"].price + 0.01)
    assert short["ask"].price == pytest.approx(flat["ask"].price + 0.01)
    # at a full cap the skew is the full 2 pts and only the reducing side is quoted
    full = quotes(maker.generate(make_state(make_fv(0.50), position=10_000, avg_cost=0.5), cfg, risk, BANK))
    assert "bid" not in full
    assert full["ask"].price == pytest.approx(flat["ask"].price - 0.02)


def test_size_quarter_kelly_bounded_by_cap(cfg, risk):
    ms = make_state(make_fv(0.60))
    q = quotes(maker.generate(ms, cfg, risk, BANK))
    # bid 0.565, fv 0.6 -> f* = 0.035/0.435; stake = 0.25 f* 100k; qty = stake / 0.565
    f = (0.60 - 0.565) / (1 - 0.565)
    assert q["bid"].qty == int(0.25 * f * BANK / 0.565)
    assert q["bid"].qty * 0.565 <= 0.05 * BANK


def test_cap_reached_no_more_bids_but_asks_allowed(cfg, risk):
    ms = make_state(make_fv(0.50), position=10_500, avg_cost=0.5)  # 5250 > 5% cap
    q = quotes(maker.generate(ms, cfg, risk, BANK))
    assert "bid" not in q
    assert "ask" in q and q["ask"].qty > 0


def test_stale_fv_cancels_and_does_not_quote(cfg, risk):
    o = make_order("o1", "bid", 0.55, 100)
    ms = make_state(make_fv(0.60, stale=True, age=900), orders=[o])
    out = maker.generate(ms, cfg, risk, BANK)
    assert not quotes(out)
    assert out and out[0].kind == "cancel" and out[0].cancel_order_ids == ["o1"]
    assert out[0].priority == PRIORITY_URGENT_CANCEL


def test_no_fv_no_quotes(cfg, risk):
    assert maker.generate(make_state(make_fv(None)), cfg, risk, BANK) == []


def test_sig_market_take_only(cfg, risk):
    ms = make_state(make_fv(0.60), bids=[(0.59, 2000)], asks=[(0.61, 2000)])
    assert maker.is_sig_market(ms, cfg)
    assert not quotes(maker.generate(ms, cfg, risk, BANK))


def test_tight_but_small_is_not_sig(cfg, risk):
    ms = make_state(make_fv(0.60), bids=[(0.59, 20)], asks=[(0.61, 20)])
    assert not maker.is_sig_market(ms, cfg)


def test_keeps_resting_quote_when_nothing_changed(cfg, risk):
    ms0 = make_state(make_fv(0.60))
    q = quotes(maker.generate(ms0, cfg, risk, BANK))
    ob = make_order("b1", "bid", q["bid"].price, q["bid"].qty)
    oa = make_order("a1", "ask", q["ask"].price, q["ask"].qty)
    meta = {"b1": qmeta("b1", "bid", ob.price_limit, ob.quantity, 0.60),
            "a1": qmeta("a1", "ask", oa.price_limit, oa.quantity, 0.60)}
    ms = make_state(make_fv(0.60), orders=[ob, oa], meta=meta)
    assert maker.generate(ms, cfg, risk, BANK) == []


def test_requotes_when_fv_moves_more_than_1pt(cfg, risk):
    ob = make_order("b1", "bid", 0.565, 3000)
    meta = {"b1": qmeta("b1", "bid", 0.565, 3000, 0.60)}
    ms = make_state(make_fv(0.615), orders=[ob], meta=meta)
    q = quotes(maker.generate(ms, cfg, risk, BANK))
    assert q["bid"].cancel_order_ids == ["b1"]
    assert q["bid"].price == pytest.approx(0.58)


def test_adverse_quote_is_urgent(cfg, risk):
    # FV fell to 0.57: our resting bid at 0.565 has < 1pt edge -> urgent replace
    ob = make_order("b1", "bid", 0.565, 3000)
    ms = make_state(make_fv(0.57), orders=[ob], meta={"b1": qmeta("b1", "bid", 0.565, 3000, 0.60)})
    out = maker.generate(ms, cfg, risk, BANK)
    bid_int = [i for i in out if i.side == "bid"][0]
    assert bid_int.priority == PRIORITY_URGENT_CANCEL
    assert "b1" in bid_int.cancel_order_ids


def test_requotes_when_touch_moves(cfg, risk):
    # we sit at 0.405 over a 0.40 bid; competitor now bids 0.50 -> our bid should move up
    ob = make_order("b1", "bid", 0.405, 3000)
    meta = {"b1": qmeta("b1", "bid", 0.405, 3000, 0.60)}
    ms = make_state(make_fv(0.60), bids=[(0.50, 50), (0.405, 3000)], orders=[ob], meta=meta)
    q = quotes(maker.generate(ms, cfg, risk, BANK))
    assert q["bid"].price == pytest.approx(0.505)


def test_election_night_cancels_all_quotes(cfg, risk):
    cfg.trading.mode = "election_night"
    ms = make_state(make_fv(0.60), orders=[make_order("b1", "bid", 0.5, 10), make_order("a1", "ask", 0.7, 10)])
    out = maker.generate(ms, cfg, risk, BANK)
    assert len(out) == 1 and out[0].kind == "cancel" and set(out[0].cancel_order_ids) == {"b1", "a1"}


def test_extreme_prices_stay_in_range(cfg, risk):
    q = quotes(maker.generate(make_state(make_fv(0.02, spread=0.004)), cfg, risk, BANK))
    assert "bid" not in q  # 0.02 - 0.032 < 0.005
    assert q["ask"].price <= 0.995
    q = quotes(maker.generate(make_state(make_fv(0.985, spread=0.004)), cfg, risk, BANK))
    assert "ask" not in q
    assert q["bid"].price >= 0.005


def test_maker_ignores_orders_it_did_not_place(cfg, risk):
    # a manual TUI bid (no maker metadata) in a stale market: the maker must not cancel or adopt it
    manual = make_order("m1", "bid", 0.55, 100)
    ms = make_state(make_fv(0.60, stale=True, age=900), orders=[manual], maker_owned=False)
    assert maker.generate(ms, cfg, risk, BANK) == []
    ms = make_state(make_fv(0.60), orders=[manual], maker_owned=False)
    q = quotes(maker.generate(ms, cfg, risk, BANK))
    assert q["bid"].cancel_order_ids == []  # places its own quote, leaves the manual order alone


def test_adverse_guard_without_book(cfg, risk):
    ob = make_order("b1", "bid", 0.565, 3000)
    oa = make_order("a1", "ask", 0.635, 3000)
    # FV jumped to 0.57: the bid at 0.565 has 0.5 pt edge (< 1 pt) -> pull it; the ask is fine
    ms = make_state(make_fv(0.57), orders=[ob, oa])
    out = maker.adverse_guard(ms, cfg)
    assert len(out) == 1 and out[0].cancel_order_ids == ["b1"] and out[0].priority == PRIORITY_URGENT_CANCEL
    # stale FV -> pull everything
    ms = make_state(make_fv(0.60, stale=True, age=900), orders=[ob, oa])
    assert set(maker.adverse_guard(ms, cfg)[0].cancel_order_ids) == {"b1", "a1"}
    # healthy -> nothing
    assert maker.adverse_guard(make_state(make_fv(0.60), orders=[ob, oa]), cfg) == []
