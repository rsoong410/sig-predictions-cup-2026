"""The strategist's orders of 10-09 12:0x, item A67 (catcher.touch_test_held), off by default: the touch ladder's per-market
sales test on the stock held - a market holding ladder stock passes while its sells over the trailing touch_test_hours are
at least touch_test_ratio of the stock it holds, tested at every refresh with no pause; a market that fails stops bidding
(its resting bids trimmed) and keeps its exits until it passes again. As built the test reads its buys and passes any
market holding under one level's size (908: 17,875 bought and 53 sold in 48 h, never tested out)."""
from conftest import make_fv, make_state
from test_catcher_unwind import _ladder_engine, _lfill, _tq

NOW = 1_801_000_000.0


def _setup(cfg, tmp_path, held_on):
    eng = _ladder_engine(cfg, tmp_path)
    c = cfg.catcher
    c.touch_test_hours, c.touch_test_ratio, c.touch_test_pause_h, c.touch_trim_per_loop = 2.0, 0.30, 2.0, 10
    c.touch_test_held = held_on
    return eng


def _908(pos, orders=(), meta=None):
    return make_state(make_fv(0.04), bids=[(0.07, 1_000)], asks=[(0.075, 1_000)], mid="m908", ex="908", position=pos,
                      avg_cost=0.075, orders=list(orders), meta=meta or {})


def test_a67_908_under_one_level_passes_as_built_and_stops_bidding_on_its_stock_held(cfg, tmp_path):
    for held_on in (False, True):
        eng = _setup(cfg, tmp_path / str(held_on), held_on)
        eng.touch_list = lambda states, n: {"908": "bid"}
        _lfill(eng, "908", NOW - 6000, "buy", 0.075, 10_000, "touch:eb0.075")
        _lfill(eng, "908", NOW - 1000, "buy", 0.075, 6_657, "touch:eb0.075")
        _lfill(eng, "908", NOW - 500, "sell", 0.08, 53, "touch:xa0.080")
        o, m = _tq("B1", "bid", 0.07, 13_000, "908", "touch:eb0.070")
        out = eng.touch_layer({"m908": _908(16_604, [o], {"B1": m})}, 160_000.0, NOW)  # (a level: 1,600 / 0.075 = 21,333)
        if not held_on:
            assert eng._touch_state["test_paused"] == []  # under one level's size: passes whatever it sold
            continue
        assert eng._touch_state["test_paused"] == ["908"]  # sold 53 against 16,604 held
        assert any(i.kind == "cancel" and i.cancel_order_ids == ["B1"] and "(A67)" in i.reason for i in out)
        assert not [i for i in out if i.kind == "quote" and i.strategy.startswith("touch:e")]
        assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'touch ladder: 908 stops bidding - sold 53 over 2 h "
                               "against 16,604 held (< 30%)%(A67)'")


def test_a67_tested_at_every_refresh_it_bids_again_once_it_sold_30_pct_of_its_stock(cfg, tmp_path):
    eng = _setup(cfg, tmp_path, True)
    eng.touch_list = lambda states, n: {"A": "bid"}
    _lfill(eng, "A", NOW - 3000, "buy", 0.05, 30_000, "touch:eb0.050")
    _lfill(eng, "A", NOW - 2000, "sell", 0.055, 5_000, "touch:xa0.055")  # 5,000 of 25,000 held: under 30%

    def st(pos):
        return make_state(make_fv(0.04), bids=[(0.05, 1_000)], asks=[(0.055, 1_000)], mid="mA", ex="A", position=pos,
                          avg_cost=0.05)

    out = eng.touch_layer({"mA": st(25_000)}, 100_000.0, NOW)
    assert eng._touch_state["test_paused"] == ["A"]
    assert not [i for i in out if i.kind == "quote" and i.strategy.startswith("touch:e")]
    assert [i for i in out if i.kind == "quote" and i.strategy.startswith("touch:x")]  # its exits stay
    eng.touch_layer({"mA": st(25_000)}, 100_000.0, NOW + 60)  # (a refresh later: still under 30%, still stopped)
    assert eng._touch_state["test_paused"] == ["A"]
    _lfill(eng, "A", NOW + 100, "sell", 0.055, 3_000, "touch:xa0.055")  # 8,000 sold in 2 h against 22,000 held
    eng.touch_layer({"mA": st(22_000)}, 100_000.0, NOW + 200)  # no 2 h pause: it bids again at once
    assert eng._touch_state["test_paused"] == []
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'touch ladder: A bids again - sold 8,000 over 2 h, "
                           "holds 22,000 (A67)'")
    # holding nothing passes; a market with no ladder stock is never stopped
    eng2 = _setup(cfg, tmp_path / "b", True)
    eng2.touch_list = lambda states, n: {"C": "bid"}
    eng2.touch_layer({"mC": make_state(make_fv(0.04), bids=[(0.05, 1_000)], asks=[(0.055, 1_000)], mid="mC", ex="C")},
                     100_000.0, NOW)
    assert eng2._touch_state["test_paused"] == []


def test_a67_a_remnant_under_the_floor_does_not_stop_the_market(cfg, tmp_path):
    for floor, paused in ((0.0, ["A"]), (500.0, [])):
        eng = _setup(cfg, tmp_path / str(floor), True)
        cfg.catcher.touch_test_held_min = floor
        eng.touch_list = lambda states, n: {"A": "bid"}
        _lfill(eng, "A", NOW - 3000, "buy", 0.05, 300, "touch:eb0.050")  # 300 held, nothing sold
        eng.touch_layer({"mA": make_state(make_fv(0.04), bids=[(0.05, 1_000)], asks=[(0.055, 1_000)], mid="mA", ex="A",
                                          position=300, avg_cost=0.05)}, 100_000.0, NOW)
        assert eng._touch_state["test_paused"] == paused
