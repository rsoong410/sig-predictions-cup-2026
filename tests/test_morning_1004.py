"""10-04 morning orders. Item 1: the cheap side and the ladder widened to mid <= 0.35 / >= 0.65; the stock of the new band
(mid past 0.15 / 0.85) at most 8% of bankroll a market and 25% in all. Item 2: more behind the NO side."""
from sigcup.strategies import catcher

from conftest import make_fv, make_state
from test_catcher_unwind import _ladder_engine, _m1_engine, _tq


def _q(out, ex):
    return [i for i in out if i.kind == "quote" and i.exchange_id == ex]


def _band_cfg(cfg):
    c = cfg.catcher
    c.cheap_by_mid, c.cheap_mid_lo, c.cheap_mid_hi = True, 0.35, 0.65
    c.touch_mid_lo, c.touch_mid_hi = 0.35, 0.65
    c.cheap_band_lo, c.cheap_band_hi, c.cheap_band_market_pct, c.cheap_band_total_pct = 0.15, 0.85, 8.0, 25.0
    c.cheap_band_ladder_pct = 3.0
    return c


def _band_engine(cfg, tmp_path):
    eng, states, now = _m1_engine(cfg, tmp_path, 500_000.0)
    states.pop("mA")
    states.pop("mN")
    eng._fv_split = None
    c = _band_cfg(cfg)
    c.under_fv_cap_pct, c.cheap_first, c.cheap_bid_market_pct, c.cheap_market_pct = 0.0, True, 8.0, 15.0
    c.touch_on = False
    b = make_state(make_fv(0.22), bids=[(0.24, 5_000)], asks=[(0.28, 5_000)], mid="mB", ex="B")  # mid 0.26: the band, YES
    b.race_key = "rB"
    states["mB"] = b
    reach = {"C": (0.07, 0.15, 6, 6, 0.5, True, 0.5), "B": (0.20, 0.30, 6, 6, 0.5, True, 0.5),
             "B2": (0.20, 0.30, 6, 6, 0.5, True, 0.5), "NB": (0.70, 0.80, 6, 6, 0.5, True, 0.5)}
    eng.cheap_reach = lambda ms, n: reach.get(ms.exchange_id)
    return eng, states, now


def test_item1_cheap_contract_by_mid_to_035_and_065(cfg):
    c = _band_cfg(cfg)
    c.cheap_fv = 0.10
    assert catcher.cheap_side(make_state(make_fv(0.20), bids=[(0.33, 1)], asks=[(0.37, 1)]), cfg) == "bid"   # mid 0.35
    assert catcher.cheap_side(make_state(make_fv(0.20), bids=[(0.34, 1)], asks=[(0.38, 1)]), cfg) is None    # mid 0.36
    assert catcher.cheap_side(make_state(make_fv(0.80), bids=[(0.63, 1)], asks=[(0.67, 1)]), cfg) == "ask"   # mid 0.65
    assert catcher.cheap_side(make_state(make_fv(0.80), bids=[(0.62, 1)], asks=[(0.66, 1)]), cfg) is None    # mid 0.64


def test_item1_in_band_only_past_the_old_limits(cfg, tmp_path):
    eng, states, now = _band_engine(cfg, tmp_path)
    mk = lambda b, a: make_state(make_fv(0.2), bids=[(b, 1)], asks=[(a, 1)])  # noqa: E731
    assert eng.in_band(mk(0.24, 0.28)) and eng.in_band(mk(0.72, 0.76))
    assert not eng.in_band(mk(0.10, 0.14)) and not eng.in_band(mk(0.86, 0.90))   # the old band: its own caps
    assert not eng.in_band(mk(0.13, 0.17))                                       # mid 0.15: still the old band
    assert not eng.in_band(mk(0.45, 0.55))                                       # neither play's market
    assert not eng.in_band(make_state(make_fv(0.2), bids=[(0.24, 1)]))           # a one-sided book
    cfg.catcher.cheap_band_market_pct = cfg.catcher.cheap_band_total_pct = 0.0
    assert not eng.in_band(mk(0.24, 0.28))                                       # the caps off: no band


def test_item1_band_bid_fills_only_the_room_under_eight_pct_a_market(cfg, tmp_path):
    eng, states, now = _band_engine(cfg, tmp_path)
    out = eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    qb, qc = _q(out, "B"), _q(out, "C")
    assert len(qb) == 1 and qb[0].side == "bid" and abs(qb[0].qty * 0.20 - 8_000) <= 1  # the band: 8% of bankroll
    assert len(qc) == 1 and abs(qc[0].qty * 0.07 - 8_000) <= 1                          # the old band: its 8% bid
    assert eng._cheap_cap["band"]["markets"] == 1 and eng._cheap_cap["band"]["bids"] > 7_990
    states["mB"].position, states["mB"].avg_cost = 20_000, 0.25  # 5,000 of stock there: 3,000 of room
    out = eng._catchers(states, 100_000.0, False, now + 1, cash=500_000.0)
    assert abs(_q(out, "B")[0].qty * 0.20 - 3_000) <= 1
    states["mC"].position, states["mC"].avg_cost = 150_000, 0.06  # 9,000 in the old band: its 15% cap, 6,000 of room
    out = eng._catchers(states, 100_000.0, False, now + 2, cash=500_000.0)
    assert abs(_q(out, "C")[0].qty * 0.07 - 6_000) <= 1
    states["mB"].position = 40_000  # 10,000 of stock: over the band's 8% - no bid, nothing sold for it
    out = eng._catchers(states, 100_000.0, False, now + 3, cash=500_000.0)
    assert not _q(out, "B") and eng._cheap_cap["band"]["stock"] == {"B": 10_000.0}
    # the rebound raise (12% bids, 20% held) and the deep cap do not lift the band's cap
    states["mB"].position = 0
    cfg.catcher.rebound_min, cfg.catcher.deep_market_pct = 3, 30.0
    eng.rebounds = lambda ms, n: 5
    out = eng._catchers(states, 100_000.0, False, now + 4, cash=500_000.0)
    assert abs(_q(out, "B")[0].qty * 0.20 - 8_000) <= 1


def test_item1_band_total_trims_then_stops(cfg, tmp_path):
    eng, states, now = _band_engine(cfg, tmp_path)
    b2 = make_state(make_fv(0.22), bids=[(0.24, 5_000)], asks=[(0.28, 5_000)], mid="mB2", ex="B2", position=80_000,
                    avg_cost=0.25)  # 20,000 of band stock: under the trim line (25,000 x 5/6 = 20,833)
    b2.race_key = "rB2"
    states["mB2"] = b2
    out = eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    assert abs(_q(out, "B")[0].qty * 0.20 - 8_000) <= 1 and not _q(out, "B2")  # (B2 is over its own 8%)
    assert not eng._cheap_cap["band"]["trim"]
    b2.position = 90_000  # 22,500: past the trim line - the band's bids only fill the 2,500 left
    out = eng._catchers(states, 100_000.0, False, now + 1, cash=500_000.0)
    assert abs(_q(out, "B")[0].qty * 0.20 - 2_500) <= 1 and eng._cheap_cap["band"]["trim"]
    assert len(_q(out, "C")) == 1  # the old band is not the band's business
    b2.position = 100_000  # 25,000: at the total - none
    out = eng._catchers(states, 100_000.0, False, now + 2, cash=500_000.0)
    assert not _q(out, "B") and eng._cheap_cap["band"]["stop"]


def test_item1_no_mirror_counts_no_stock(cfg, tmp_path):
    eng, states, now = _band_engine(cfg, tmp_path)
    nb = make_state(make_fv(0.78), bids=[(0.72, 5_000)], asks=[(0.76, 5_000)], mid="mNB", ex="NB", position=-20_000,
                    avg_cost=0.25)  # mid 0.74: NO is the cheap contract; 20,000 NO at 0.25 = 5,000
    nb.race_key = "rNB"
    states["mNB"] = nb
    out = eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    q = _q(out, "NB")
    assert len(q) == 1 and q[0].side == "ask" and abs(q[0].qty * (1 - q[0].price) - 3_000) <= 1
    assert eng._cheap_cap["band"]["stock"] == {"NB": 5_000.0} and eng._cheap_cap["band"]["markets"] == 2
    nb.position, nb.avg_cost = 20_000, 0.74  # YES held there (the expensive side): not the band's stock
    out = eng._catchers(states, 100_000.0, False, now + 1, cash=500_000.0)
    assert eng._cheap_cap["band"]["stock"] == {}


def test_item1_ladder_share_in_the_band(cfg, tmp_path):
    """In a band market the ladder's stock + entries keep to 3% of bankroll, the cheap side's bid leaves that share, and
    the market's stock + the ladder's entries + the cheap side's bid stay within 8%."""
    eng = _ladder_engine(cfg, tmp_path)
    _band_cfg(cfg)
    now = 1_801_000_000.0
    a = make_state(make_fv(0.22), bids=[(0.25, 1_000)], asks=[(0.255, 1_000)], mid="mA", ex="A")  # mid 0.2525: the band
    eng.touch_list = lambda states, n: {"A": "bid"}
    states = {"mA": a}
    assert not [i for i in eng.touch_layer(states, 100_000.0, now) if i.kind == "quote"]  # no figures this loop: none
    bd = eng.band_state(states, 100_000.0, now)
    assert bd["markets"] == {"A"} and abs(bd["room_ex"]["A"] - 5_000) < 1e-6  # 8% less the ladder's 3%
    bd["ladder_left"] = float("inf")
    eng._band = bd
    q = [i for i in eng.touch_layer(states, 100_000.0, now) if i.kind == "quote"]
    assert sum(i.qty * i.price for i in q) <= 3_000 + 1 and len(q) == 3  # three levels of 1%: its 3% share
    bd["cheap_bid_ex"] = {"A": 6_500.0}  # (a cheap-side bid of 6,500 there: 1,500 left under the 8%)
    q = [i for i in eng.touch_layer(states, 100_000.0, now) if i.kind == "quote"]
    assert 1_000 <= sum(i.qty * i.price for i in q) <= 1_500 + 1
    bd["cheap_bid_ex"] = {}
    bd["stop"] = True  # the band's stock at its total: no new entry
    assert not [i for i in eng.touch_layer(states, 100_000.0, now) if i.kind == "quote"]
    bd["stop"] = False
    bd["ladder_left"] = 1_200.0  # past the trim line: its new entries only fill what is left
    q = [i for i in eng.touch_layer(states, 100_000.0, now) if i.kind == "quote"]
    assert len(q) == 1
    # outside the band the ladder keeps its 5%
    lo = make_state(make_fv(0.05), bids=[(0.06, 1_000)], asks=[(0.065, 1_000)], mid="mA", ex="A")
    eng._band = eng.band_state({"mA": lo}, 100_000.0, now + 1)
    eng._band["ladder_left"] = float("inf")
    q = [i for i in eng.touch_layer({"mA": lo}, 100_000.0, now + 1) if i.kind == "quote"]
    assert len(q) == 4 and sum(i.qty * i.price for i in q) > 3_500


def test_item1_ladder_entries_over_the_band_cap_are_trimmed(cfg, tmp_path):
    eng = _ladder_engine(cfg, tmp_path)
    _band_cfg(cfg)
    now = 1_801_000_000.0
    eng.touch_list = lambda states, n: {"A": "bid"}
    o1, m1 = _tq("L1", "bid", 0.25, 4_000, "A", "touch:eb0.250")   # 1,000 resting
    o2, m2 = _tq("L2", "bid", 0.245, 6_000, "A", "touch:eb0.245")  # 1,470 resting
    a = make_state(make_fv(0.22), bids=[(0.25, 5_000), (0.245, 7_000)], asks=[(0.255, 1_000)], mid="mA", ex="A",
                   position=25_000, avg_cost=0.24, orders=[o1, o2], meta={"L1": m1, "L2": m2})  # 6,000 of stock (the
    # cheap side's); the book holds our two orders and 1,000 of the others' at each price
    states = {"mA": a}
    bd = eng.band_state(states, 100_000.0, now)
    bd["ladder_left"] = float("inf")
    eng._band = bd
    out = eng.touch_layer(states, 100_000.0, now)
    cx = [x for i in out if i.kind == "cancel" for x in i.cancel_order_ids]
    assert cx == ["L2"]  # 6,000 + 1,000 + 1,470 passes 8,000: the level farther from the touch goes, the nearer stays
    assert not [i for i in out if i.kind == "quote" and i.strategy.startswith("touch:e")]


def test_item2_near_certain_no_bids_twelve_pct_and_hold_twenty_without_the_rebound_test(cfg, tmp_path):
    eng, states, now = _band_engine(cfg, tmp_path)
    c = cfg.catcher
    c.rebound_min, c.rebound_bid_pct, c.rebound_market_pct = 3, 12.0, 20.0
    eng.rebounds = lambda ms, n: 0  # no market passes the rebound-count test
    no1 = make_state(make_fv(0.95), bids=[(0.88, 5_000)], asks=[(0.97, 5_000)], mid="mNO", ex="NO1")  # mid 0.925
    no1.race_key = "rNO"
    nb = make_state(make_fv(0.78), bids=[(0.72, 5_000)], asks=[(0.76, 5_000)], mid="mNB", ex="NB")  # mid 0.74: the band
    nb.race_key = "rNB"
    states["mNO"], states["mNB"] = no1, nb
    reach = {"C": (0.07, 0.15, 6, 6, 0.5, True, 0.5), "NO1": (0.85, 0.93, 6, 6, 0.5, True, 0.5),
             "NB": (0.70, 0.80, 6, 6, 0.5, True, 0.5), "B": (0.20, 0.30, 6, 6, 0.5, True, 0.5)}
    eng.cheap_reach = lambda ms, n: reach.get(ms.exchange_id)
    out = eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    assert abs(_q(out, "NO1")[0].qty * 0.07 - 8_000) <= 1 and "no_raise" not in eng._cheap_cap  # off: the 8% bid
    c.cheap_no_raise = True
    out = eng._catchers(states, 100_000.0, False, now + 1, cash=500_000.0)
    q = _q(out, "NO1")
    assert len(q) == 1 and q[0].side == "ask" and abs(q[0].qty * 0.07 - 12_000) <= 1   # the NO side: 12% of bankroll
    assert abs(_q(out, "C")[0].qty * 0.07 - 8_000) <= 1                                  # a long shot: as before
    assert abs(_q(out, "NB")[0].qty * 0.20 - 8_000) <= 1                                 # the band's NO side: its 8%
    assert eng._cheap_cap["no_raise"]["markets"] == ["NO1"]
    no1.position, no1.avg_cost = -150_000, 0.06  # 9,000 of NO held: 11,000 of room under the 20%
    out = eng._catchers(states, 100_000.0, False, now + 2, cash=500_000.0)
    assert abs(_q(out, "NO1")[0].qty * 0.07 - 11_000) <= 1
    no1.position = 0
    c.evidence_min_sweeps, c.evidence_cap_pct = 5, 5.0  # the thin-evidence cap still wins
    eng.evidence = lambda n: {"NO1": (30, 4)}  # (4 dumps: the NO side's entry sweeps)
    out = eng._catchers(states, 100_000.0, False, now + 3, cash=500_000.0)
    assert abs(_q(out, "NO1")[0].qty * 0.07 - 5_000) <= 1


def test_item2_ladder_ranks_no_side_markets_first(cfg, tmp_path):
    eng = _ladder_engine(cfg, tmp_path)
    c = cfg.catcher
    c.touch_markets, c.touch_sweeper_top, c.touch_new_per_loop = 5, 0, 4
    now = 1_801_000_000.0
    a = make_state(make_fv(0.05), bids=[(0.06, 1_000)], asks=[(0.065, 1_000)], mid="mA", ex="A")      # a long shot
    b = make_state(make_fv(0.95), bids=[(0.935, 1_000)], asks=[(0.94, 1_000)], mid="mB", ex="B")     # near-certain
    states = {"mA": a, "mB": b}
    eng._touch_rank = lambda st, n: ({"A": 10.0, "B": 5.0}, {})
    assert list(eng.touch_list(states, now)) == ["A", "B"]  # by edge printed
    q = [i for i in eng.touch_layer(states, 100_000.0, now) if i.kind == "quote"]
    assert {i.exchange_id for i in q} == {"A", "B"} and len(q) == 4  # the nearest levels of both markets first
    c.touch_no_first = True
    eng._touch_rank_cache = None
    assert list(eng.touch_list(states, now)) == ["B", "A"]  # the NO side first
    q = [i for i in eng.touch_layer(states, 100_000.0, now + 1) if i.kind == "quote"]
    assert {i.exchange_id for i in q} == {"B"} and len(q) == 4 and all(i.side == "ask" for i in q)
    # the governor keeps the NO-side market when only one may keep entries
    eng._touch_allowed = 1
    eng._loop_ema = None
    q = [i for i in eng.touch_layer(states, 100_000.0, now + 2) if i.kind == "quote"]
    assert {i.exchange_id for i in q} == {"B"}


def test_item4_floor_bids_all_filling_at_once_cost_at_most_twenty_pct(cfg, tmp_path):
    from sigcup import ledger

    eng, _states, now = _m1_engine(cfg, tmp_path, 500_000.0)
    c = cfg.catcher
    c.floor_on, c.floor_prices, c.floor_bid_pct, c.floor_total_pct, c.floor_per_loop = True, [0.005, 0.015], 10.0, 50.0, 10
    ledger.ensure(eng.store)
    lo = make_state(make_fv(0.05), bids=[(0.04, 1_000)], asks=[(0.06, 1_000)], mid="mL", ex="L")
    hi = make_state(make_fv(0.95), bids=[(0.94, 1_000)], asks=[(0.96, 1_000)], mid="mH", ex="H")
    st = {"mL": lo, "mH": hi}
    out = eng.floor_bids(st, 100_000.0, now)
    assert sum(i.qty * (i.price if i.side == "bid" else 1 - i.price) for i in out if i.kind == "quote") > 39_990  # 4 x 10%
    c.floor_all_fill_pct, c.floor_resize_per_loop = 20.0, 1
    out = eng.floor_bids(st, 100_000.0, now + 1)
    q = [i for i in out if i.kind == "quote"]
    cash = [i.qty * (i.price if i.side == "bid" else 1 - i.price) for i in q]
    assert len(q) == 4 and all(abs(x - 4_500) <= 1 for x in cash)  # 90% of an even share of 20,000 over four bids
    assert eng._floor_state["all_fill"] <= 20_000 and eng._floor_state["all_fill_cap"] == 20_000.0
    # two resting bids over their share (10,000 each against 5,000): the cancels go one a loop, the largest first, and no
    # new bid goes while the resting ones would pass the total
    o1, m1 = _tq("F1", "bid", 0.005, 2_000_000, "L", "floor:b0.005")   # 10,000 if filled
    o2, m2 = _tq("F2", "bid", 0.015, 800_000, "L", "floor:b0.015")     # 12,000 if filled
    lo.open_orders, lo.quote_meta = [o1, o2], {"F1": m1, "F2": m2}
    out = eng.floor_bids(st, 100_000.0, now + 2)
    assert [i.cancel_order_ids for i in out if i.kind == "cancel"] == [["F2"]]
    q = [i for i in out if i.kind == "quote"]
    assert {i.exchange_id for i in q} == {"H"} and len(q) == 2  # 10,000 resting + 2 x 4,500 fit under 20,000
    assert eng._floor_state["resize_waiting"] == 1 and eng._floor_state["all_fill"] <= 20_000
    o3, m3 = _tq("F3", "ask", 0.995, 2_400_000, "H", "floor:a0.995")   # 12,000 if filled
    hi.open_orders, hi.quote_meta = [o3], {"F3": m3}
    out = eng.floor_bids(st, 100_000.0, now + 3)  # 34,000 resting: the largest goes, 22,000 left - still no new one
    assert len([i for i in out if i.kind == "cancel"]) == 1 and not [i for i in out if i.kind == "quote"]
    # a resting bid within its share stays (no churn when the count or the bankroll moves a little)
    o4, m4 = _tq("F4", "bid", 0.005, 980_000, "L", "floor:b0.005")     # 4,900: within the 5,000 share
    lo.open_orders, lo.quote_meta = [o4], {"F4": m4}
    hi.open_orders, hi.quote_meta = [], {}
    out = eng.floor_bids(st, 100_000.0, now + 4)
    assert not [i for i in out if i.kind == "cancel"] and len([i for i in out if i.kind == "quote"]) == 3


def test_frozen_tuning_budget_starves_the_yes_side_until_it_is_switched_off(cfg, tmp_path):
    """10-04 pm fix: with the NO side funded first, a tuning budget smaller than the NO side's bids leaves the YES side's
    bid nothing; cheap_budget_off gives every cheap-side bid its own caps again."""
    import json as _json

    eng, states, now = _band_engine(cfg, tmp_path)
    c = cfg.catcher
    c.cheap_no_first = True
    no1 = make_state(make_fv(0.95), bids=[(0.88, 5_000)], asks=[(0.97, 5_000)], mid="mNO", ex="NO1")
    no1.race_key = "rNO"
    states["mNO"] = no1
    reach = {"C": (0.07, 0.15, 6, 6, 0.5, True, 0.5), "NO1": (0.85, 0.93, 6, 6, 0.5, True, 0.5),
             "B": (0.20, 0.30, 6, 6, 0.5, True, 0.5)}
    eng.cheap_reach = lambda ms, n: reach.get(ms.exchange_id)
    eng.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('tune', ?, ?)",
                      (_json.dumps({"budget": {"cheap": 8.0, "roundtrip": 0.0}}), now))
    eng._tune = None
    out = eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    assert abs(_q(out, "NO1")[0].qty * 0.07 - 8_000) <= 1 and not _q(out, "C") and not _q(out, "B")  # the NO side took it all
    c.cheap_budget_off = True
    out = eng._catchers(states, 100_000.0, False, now + 1, cash=500_000.0)
    assert abs(_q(out, "NO1")[0].qty * 0.07 - 8_000) <= 1
    assert abs(_q(out, "C")[0].qty * 0.07 - 8_000) <= 1 and abs(_q(out, "B")[0].qty * 0.20 - 8_000) <= 1
    assert eng._cheap_cap["budget"] is None
