"""The strategist's orders of 10-05 (the corrected block), item 7 (deploy 170): dump size - in a dump market the
cheap-side bid is its ranked size plus the extra (the market's measured extra, at most 4x the ranked size on top), the
extra under its own caps (15% of bankroll a race, 20% over all dump markets, at cost) and funded only from cash that is
not behind the other markets' bids."""

import json

from conftest import make_fv, make_state
from test_catcher_unwind import _m1_engine


def _dump_setup(cfg, tmp_path, cash=500_000.0, extra=200_000, listed=("C",)):
    eng, states, now = _m1_engine(cfg, tmp_path, cash)
    states.pop("mA")
    states.pop("mN")
    eng._fv_split = None
    c = cfg.catcher
    c.under_fv_cap_pct, c.cheap_first, c.cheap_bid_market_pct, c.cheap_market_pct = 0.0, True, 8.0, 15.0
    c.cheap_by_mid, c.cheap_alternate, c.cheap_race_pct, c.max_level_qty = True, True, 25.0, 10**6
    c.dump_on, c.dump_mult, c.dump_min_cases, c.dump_race_pct, c.dump_total_pct = True, 5.0, 3, 15.0, 20.0
    r1 = make_state(make_fv(0.05), bids=[(0.03, 5_000)], asks=[(0.12, 5_000)], mid="mR1", ex="R1")
    r1.race_key = "SEN:XX"
    states["mR1"] = r1
    reach = {"C": (0.07, 0.15, 6, 6, 0.5, True, 0.5), "R1": (0.07, 0.15, 6, 6, 0.5, True, 0.5)}
    eng.cheap_reach = lambda ms, n: reach.get(ms.exchange_id)
    eng.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('dump_markets', ?, ?)",
                      (json.dumps({"ts": now, "markets": {ex: {"extra": extra, "x5_12h": 900.0} for ex in listed}}), now))
    return eng, states, now, reach


def _cash(out, ex):
    return sum(i.qty * (i.price if i.side == "bid" else 1 - i.price) for i in out if i.kind == "quote" and i.exchange_id == ex)


def test_d170_a_dump_markets_bid_is_its_ranked_size_plus_the_measured_extra_up_to_5x(cfg, tmp_path):
    """Item 7b: in a dump market with 3+ cases the cheap-side bid is its ranked size (8% of bankroll here) plus the market's
    measured extra at the bid's price, the whole at most 5x the ranked size; another market keeps its size."""
    eng, states, now, reach = _dump_setup(cfg, tmp_path)
    c = cfg.catcher
    out = eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    assert abs(_cash(out, "C") - 22_000) <= 1  # 8,000 + 200,000 x 0.07; 5x would be 40,000
    assert abs(_cash(out, "R1") - 8_000) <= 1  # not on the list: its ranked size
    hb = eng._dump_hb
    assert hb["markets"] == ["C"] and hb["bids"]["C"]["bound"] == "the extra" and abs(hb["past_ranked"] - 14_000) <= 1
    assert abs(hb["bids"]["C"]["ranked"] - 8_000) <= 1 and hb["bids"]["C"]["cases"] == 6
    assert [r["msg"] for r in eng.store.query("SELECT msg FROM events_log WHERE msg LIKE 'dump markets (10-05 item 7): C%'")]
    c.dump_mult = 2.0
    out = eng._catchers(states, 100_000.0, False, now + 1, cash=500_000.0)
    assert abs(_cash(out, "C") - 16_000) <= 1 and eng._dump_hb["bids"]["C"]["bound"] == "5x the ranked size"
    c.dump_mult = 5.0
    c.max_level_qty = 250_000  # the order cap stays: 250,000 x 0.07
    out = eng._catchers(states, 100_000.0, False, now + 2, cash=500_000.0)
    assert abs(_cash(out, "C") - 17_500) <= 1 and eng._dump_hb["bids"]["C"]["bound"] == "the order cap"
    c.max_level_qty = 10**6
    reach["C"] = (0.07, 0.15, 2, 6, 0.5, True, 0.5)  # two cases on its entry side: not a dump market
    out = eng._catchers(states, 100_000.0, False, now + 3, cash=500_000.0)
    assert _cash(out, "C") <= 8_000 + 1 and eng._dump_hb["bids"] == {} and eng._dump_hb["no_cases"] == {"C": 2}
    reach["C"] = (0.07, 0.15, 6, 6, 0.5, True, 0.5)
    c.dump_on = False  # off: the ranked size
    assert abs(_cash(eng._catchers(states, 100_000.0, False, now + 4, cash=500_000.0), "C") - 8_000) <= 1


def test_d170_the_extra_has_its_own_caps_fifteen_a_race_and_twenty_in_all(cfg, tmp_path):
    """Item 7c: the size above the ranked size is the extra - at most 15% of bankroll in one race and 20% over all dump
    markets, at cost: a dump market's stock past its bid size counts with the extras resting."""
    eng, states, now, reach = _dump_setup(cfg, tmp_path, extra=400_000, listed=("C", "R1"))
    out = eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    got = sorted([round(_cash(out, "C")), round(_cash(out, "R1"))])
    assert got == [13_000, 23_000]  # each wants 8,000 + 28,000: the first has its race's 15,000 of extra, the second the 5,000 the 20,000 has left
    hb = eng._dump_hb
    assert abs(hb["past_ranked"] - 20_000) <= 2 and hb["extra_caps_pct"] == [15.0, 20.0]
    assert sorted(b["bound"] for b in hb["bids"].values()) == ["the extra's cap a race", "the extra's cap in all"]
    # stock past a market's bid size is extra already held: 12,000 held in C against its 8,000 bid size = 4,000
    cm = states["mC"]
    cm.position, cm.avg_cost = 120_000, 0.10
    cfg.catcher.cheap_market_pct = 30.0  # (its own held cap out of the way: 30,000)
    eng._dump_c = None
    eng.store.execute("UPDATE kv SET value=? WHERE key='dump_markets'",
                      (json.dumps({"ts": now, "markets": {"C": {"extra": 400_000}}}),))
    out = eng._catchers(states, 100_000.0, False, now + 1, cash=500_000.0)
    b = eng._dump_hb["bids"]["C"]
    assert abs(eng._dump_hb["extra_stock"] - 4_000) <= 1
    assert abs(b["extra_cash"] - 5_000) <= 1 and b["bound"] == "the race cap"  # 25,000 - 12,000 of stock - the ranked 8,000
    cfg.catcher.cheap_race_pct = 60.0  # (the race cap out of the way: the extra's 15,000 a race less the 4,000 held)
    out = eng._catchers(states, 100_000.0, False, now + 2, cash=500_000.0)
    b = eng._dump_hb["bids"]["C"]
    assert abs(b["extra_cash"] - 11_000) <= 1 and b["bound"] == "the extra's cap a race"


def test_d170_the_race_cap_and_the_total_cap_hold_the_whole_bid(cfg, tmp_path):
    eng, states, now, reach = _dump_setup(cfg, tmp_path)
    cm = states["mC"]
    cm.position, cm.avg_cost = 100_000, 0.10  # 10,000 of stock: the market's 15% leaves a ranked bid of 5,000
    out = eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    assert abs(_cash(out, "C") - 15_000) <= 1  # the race's 25,000 less its 10,000 of stock
    b = eng._dump_hb["bids"]["C"]
    assert b["bound"] == "the race cap" and abs(b["ranked"] - 5_000) <= 1 and abs(b["past_ranked"] - 10_000) <= 1
    cm.position = 260_000  # 26,000 of stock: the race is full - no bid at all
    assert _cash(eng._catchers(states, 100_000.0, False, now + 1, cash=500_000.0), "C") == 0
    cm.position, cm.avg_cost = 0.0, None
    # the total cap holds the stock plus this one bid, also before its trim line (75,000 of the 90,000)
    r1 = states["mR1"]
    r1.position, r1.avg_cost = 720_000, 0.10
    out = eng._catchers(states, 100_000.0, False, now + 2, cash=500_000.0)
    assert abs(_cash(out, "C") - 18_000) <= 1 and eng._dump_hb["bids"]["C"]["bound"] == "the total cap"
    assert not eng._cheap_cap["trim"]
    r1.position, r1.avg_cost = 0.0, None
    eng._dump_c = None
    eng.store.execute("UPDATE kv SET value=? WHERE key='dump_markets'",
                      (json.dumps({"ts": now - 14 * 3600, "markets": {"C": {"extra": 200_000}}}),))
    out = eng._catchers(states, 100_000.0, False, now + 3, cash=500_000.0)  # a list 14 h old is not used
    assert abs(_cash(out, "C") - 8_000) <= 1
    assert eng.store.query("SELECT msg FROM events_log WHERE msg LIKE 'dump markets: the list is%'")


def test_d170_a_thin_market_with_three_cases_takes_its_extra_on_its_ranked_size(cfg, tmp_path):
    """The order's evidence test is the entry formula's cases: a market the sweep count calls thin keeps its ranked size
    under the thin cap (5,000) and takes the extra on top of it."""
    eng, states, now, reach = _dump_setup(cfg, tmp_path)
    c = cfg.catcher
    c.evidence_min_sweeps, c.evidence_cap_pct = 5, 5.0
    eng.evidence = lambda n: {"C": (2, 2), "R1": (9, 9)}  # C: two sweeps buying its cheap contract in 48 h - thin
    out = eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    assert abs(_cash(out, "C") - 19_000) <= 1 and "C" in eng._cheap_cap["evidence"]["thin"]  # 5,000 + 14,000
    assert abs(eng._dump_hb["bids"]["C"]["ranked"] - 5_000) <= 1
    c.dump_on = False
    assert abs(_cash(eng._catchers(states, 100_000.0, False, now + 1, cash=500_000.0), "C") - 5_000) <= 1


def test_d170_one_dump_fill_cannot_take_the_cash_behind_the_other_markets_bids(cfg, tmp_path):
    """Item 7c: the extra is funded from free cash outside the resting multiple, and only as far as, with the whole
    dump-size bid filled, free cash still covers the largest bid of any other market (R1's 8,000 here)."""
    eng, states, now, reach = _dump_setup(cfg, tmp_path, cash=40_000.0)
    out = eng._catchers(states, 100_000.0, False, now, cash=40_000.0)
    assert abs(_cash(out, "C") - 22_000) <= 1 and abs(_cash(out, "R1") - 8_000) <= 1  # 40,000 - 22,000 leaves 18,000
    out = eng._catchers(states, 100_000.0, False, now + 1, cash=26_000.0)
    assert abs(_cash(out, "C") - 18_000) <= 1 and abs(_cash(out, "R1") - 8_000) <= 1  # 26,000 - 18,000 = R1's 8,000
    assert eng._dump_hb["bids"]["C"]["bound"] == "the other bids' cash"
    assert eng._cheap_short == 0
    # a bid of another market resting larger than it is sized now (12,000, about to be cut to 8,000) is still on the book
    from test_catcher_unwind import _tq

    o1, m1 = _tq("R1B", "bid", 0.07, 171_428, "R1", "catcher:wall-cb0.070")
    r1 = states["mR1"]
    r1.open_orders, r1.quote_meta = [o1], {"R1B": m1}
    out = eng._catchers(states, 100_000.0, False, now + 10, cash=26_000.0)
    assert abs(_cash(out, "C") - 14_000) <= 1  # 26,000 less the 12,000 resting there
    r1.open_orders, r1.quote_meta = [], {}
    # 12,000 of cash: no room for any extra; the ranked bids are funded as they would be without dump size
    out = eng._catchers(states, 100_000.0, False, now + 2, cash=12_000.0)
    assert abs(_cash(out, "C") - 8_000) <= 1 and abs(_cash(out, "R1") - 4_000) <= 1 and eng._dump_hb["bids"] == {}
    assert abs(eng._cheap_short - 4_000) <= 1 and eng._cheap_short_first[0] == "R1"
    cfg.catcher.dump_on = False
    out = eng._catchers(states, 100_000.0, False, now + 3, cash=12_000.0)
    assert abs(_cash(out, "C") - 8_000) <= 1 and abs(_cash(out, "R1") - 4_000) <= 1


def test_d170a_a_dump_size_bid_rests_at_its_size_and_comes_back_down_with_its_extra(cfg, tmp_path):
    """The catcher keeps a resting wall from half its size up (its queue position). A dump-size bid is placed again when
    the resting order is short of a tenth of it; and in a market on the list - or just dropped from it - an order more
    than 10% over the size wanted now is placed again, so the bid shrinks when its extra is cut or gone."""
    from test_catcher_unwind import _tq

    eng, states, now, reach = _dump_setup(cfg, tmp_path)
    cm = states["mC"]
    o1, m1 = _tq("CB", "bid", 0.07, 114_285, "C", "catcher:wall-cb0.070")  # its ranked bid rests: 8,000
    cm.open_orders, cm.quote_meta = [o1], {"CB": m1}
    out = eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    q = [i for i in out if i.kind == "quote" and i.exchange_id == "C"]
    assert len(q) == 1 and abs(_cash(out, "C") - 22_000) <= 1 and q[0].cancel_order_ids == ["CB"]  # 36% of it: placed again
    o2, m2 = _tq("CB2", "bid", 0.07, 300_000, "C", "catcher:wall-cb0.070")  # 21,000 resting: within a tenth - kept
    cm.open_orders, cm.quote_meta = [o2], {"CB2": m2}
    out = eng._catchers(states, 100_000.0, False, now + 1, cash=500_000.0)
    assert not [i for i in out if i.exchange_id == "C"]
    # the extra is cut by the cash rule (26,000 of free cash: 18,000 wanted): 21,000 resting is 17% over - placed again
    out = eng._catchers(states, 100_000.0, False, now + 2, cash=26_000.0)
    q = [i for i in out if i.kind == "quote" and i.exchange_id == "C"]
    assert len(q) == 1 and abs(_cash(out, "C") - 18_000) <= 1 and q[0].cancel_order_ids == ["CB2"]
    # the market drops off the list at a recompute: its resting dump-size order comes back to the ranked 8,000
    eng._dump_c = None
    eng.store.execute("UPDATE kv SET value=? WHERE key='dump_markets'", (json.dumps({"ts": now, "markets": {}, "dropped": ["C"]}),))
    out = eng._catchers(states, 100_000.0, False, now + 3, cash=500_000.0)
    q = [i for i in out if i.kind == "quote" and i.exchange_id == "C"]
    assert len(q) == 1 and abs(_cash(out, "C") - 8_000) <= 1 and q[0].cancel_order_ids == ["CB2"]
    # the same when the list is stale (over dump_stale_h old) and when dump size is switched off: the ranked size again
    eng._dump_c = None
    eng.store.execute("UPDATE kv SET value=? WHERE key='dump_markets'",
                      (json.dumps({"ts": now - 14 * 3600.0, "markets": {"C": {"extra": 200_000}}}),))
    out = eng._catchers(states, 100_000.0, False, now + 3.2, cash=500_000.0)
    q = [i for i in out if i.kind == "quote" and i.exchange_id == "C"]
    assert len(q) == 1 and abs(_cash(out, "C") - 8_000) <= 1 and q[0].cancel_order_ids == ["CB2"]
    eng._dump_c = None
    eng.store.execute("UPDATE kv SET value=? WHERE key='dump_markets'",
                      (json.dumps({"ts": now, "markets": {"C": {"extra": 200_000}}}),))
    cfg.catcher.dump_on = False
    out = eng._catchers(states, 100_000.0, False, now + 3.4, cash=500_000.0)
    q = [i for i in out if i.kind == "quote" and i.exchange_id == "C"]
    assert len(q) == 1 and abs(_cash(out, "C") - 8_000) <= 1 and q[0].cancel_order_ids == ["CB2"]
    cfg.catcher.dump_on = True
    # a market that never was on the list keeps the general rule: an order up to 1.5x its size stays
    eng._dump_c = None
    eng.store.execute("UPDATE kv SET value=? WHERE key='dump_markets'", (json.dumps({"ts": now, "markets": {}, "dropped": []}),))
    o3, m3 = _tq("CB3", "bid", 0.07, 160_000, "C", "catcher:wall-cb0.070")  # 11,200 against the ranked 8,000
    cm.open_orders, cm.quote_meta = [o3], {"CB3": m3}
    assert not [i for i in eng._catchers(states, 100_000.0, False, now + 4, cash=500_000.0) if i.exchange_id == "C"]


def test_d170a_a_dump_size_bid_that_moves_a_tick_takes_over_the_resting_order_in_one_write(cfg, tmp_path):
    """Item 5 holds an order one or two ticks off its level while its size is within 25%. A dump-size bid rests within a
    tenth of its size: an order a tick off that is short of it is replaced - by the new order's own write, so the old
    one stays while the placement throttle keeps the new one back, and nothing is cancelled on its own."""
    from test_catcher_unwind import _tq

    eng, states, now, reach = _dump_setup(cfg, tmp_path)
    c = cfg.catcher
    c.hold_ticks, c.hold_size_pct = 2, 25.0
    cm = states["mC"]
    o1, m1 = _tq("CB", "bid", 0.075, 240_000, "C", "catcher:wall-cb0.075")  # 18,000 a tick above: 18% short of 22,000
    cm.open_orders, cm.quote_meta = [o1], {"CB": m1}
    out = [i for i in eng._catchers(states, 100_000.0, False, now, cash=500_000.0) if i.exchange_id == "C"]
    assert len(out) == 1 and out[0].kind == "quote" and abs(out[0].price - 0.07) < 1e-9
    assert out[0].cancel_order_ids == ["CB"] and abs(_cash(out, "C") - 22_000) <= 1
    assert eng._catcher_budget_left is not None
    c.max_new_per_loop = 0  # the throttle: nothing new this loop - the old order stays, no cancel
    assert not [i for i in eng._catchers(states, 100_000.0, False, now + 1, cash=500_000.0) if i.exchange_id == "C"]
    assert eng._catcher_budget_left == 0
    c.max_new_per_loop = 10
    o2, m2 = _tq("CB2", "bid", 0.075, 300_000, "C", "catcher:wall-cb0.075")  # 300,000 of the 314,285 shares, a tick above: held
    cm.open_orders, cm.quote_meta = [o2], {"CB2": m2}
    assert not [i for i in eng._catchers(states, 100_000.0, False, now + 2, cash=500_000.0) if i.exchange_id == "C"]
    assert [h for h in eng._held if h[0] == "C"]
    # an ordinary bid (no extra) keeps item 5 as it is: 18% short a tick off is held
    eng._dump_c = None
    eng.store.execute("UPDATE kv SET value=? WHERE key='dump_markets'", (json.dumps({"ts": now, "markets": {}}),))
    o3, m3 = _tq("CB3", "bid", 0.075, 87_000, "C", "catcher:wall-cb0.075")  # 6,525 against the ranked 8,000
    cm.open_orders, cm.quote_meta = [o3], {"CB3": m3}
    assert not [i for i in eng._catchers(states, 100_000.0, False, now + 3, cash=500_000.0) if i.exchange_id == "C"]

