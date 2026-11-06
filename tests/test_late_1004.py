"""10-04 late afternoon orders. Item 2: the ladder's 30% total counts its stock only, and a lot older than 3 hours leaves
the ladder's counts. Item 3: the cheap side's bids alternate NO and YES by rank; an alert when a side has none resting.
Item 4: the per-race stock cap."""
from conftest import make_fv, make_state
from test_catcher_unwind import _ladder_engine, _lfill, _tq

NOW = 1_801_000_000.0
H = 3600.0


def _quotes(out, ex=None):
    return [i for i in out if i.kind == "quote" and i.strategy.startswith("touch:e") and (ex is None or i.exchange_id == ex)]


def test_item2_a_lot_older_than_three_hours_leaves_the_ladders_count(cfg, tmp_path):
    eng = _ladder_engine(cfg, tmp_path)
    c = cfg.catcher
    eng.touch_list = lambda states, n: {"A": "bid"}
    _lfill(eng, "A", NOW - 4 * H, "buy", 0.06, 50_000, "touch:eb0.060")   # 3,000 at cost, 4 h old: at the cheap side's exit
    _lfill(eng, "A", NOW - 1 * H, "buy", 0.06, 10_000, "touch:eb0.060")   # 600, young
    a = make_state(make_fv(0.05), bids=[(0.06, 1_000)], asks=[(0.065, 1_000)], mid="mA", ex="A", position=60_000, avg_cost=0.06)
    q = _quotes(eng.touch_layer({"mA": a}, 100_000.0, NOW))
    assert 1_300 <= sum(i.qty * i.price for i in q) <= 1_400 + 1          # all its stock counts: 5,000 - 3,600
    assert eng._touch_state["stock_cost"] == 3_600.0
    c.touch_count_young = True
    eng._ladder_book_c = None
    q = _quotes(eng.touch_layer({"mA": a}, 100_000.0, NOW + 1))
    assert len(q) == 4 and 3_900 <= sum(i.qty * i.price for i in q) <= 4_400 + 1   # only the young 600 counts
    assert eng._touch_state["stock_cost"] == 600.0 and eng._touch_state["stock_all"] == 3_600.0
    # the market tripwire reads the ladder's count too: 7,000 of old stock is not the ladder's any more
    c.touch_trip_market_pct = 6.0
    eng2 = _ladder_engine(cfg, tmp_path / "b")
    c.touch_count_young = True
    eng2.touch_list = lambda states, n: {"A": "bid"}
    _lfill(eng2, "A", NOW - 4 * H, "buy", 0.07, 100_000, "touch:eb0.070")  # 7,000, old
    big = make_state(make_fv(0.05), bids=[(0.06, 1_000)], asks=[(0.065, 1_000)], mid="mA", ex="A", position=100_000,
                     avg_cost=0.07)
    eng2.touch_layer({"mA": big}, 100_000.0, NOW)
    assert not eng2._touch_state.get("off")


def test_item2_the_total_counts_stock_only_and_stays_under_the_tripwire(cfg, tmp_path):
    eng = _ladder_engine(cfg, tmp_path)
    c = cfg.catcher
    c.touch_total_pct, c.touch_trip_total_pct, c.touch_trim_per_loop = 5.0, 7.0, 10
    eng.touch_list = lambda states, n: {"A": "bid", "B": "bid"}
    _lfill(eng, "A", NOW - 600, "buy", 0.06, 50_000, "touch:eb0.060")      # 3,000 of young stock in A
    ob1, mb1 = _tq("B1", "bid", 0.05, 20_000, "B", "touch:eb0.050")        # 1,000 resting in B
    ob2, mb2 = _tq("B2", "bid", 0.045, 20_000, "B", "touch:eb0.045")       # 900
    a = make_state(make_fv(0.05), bids=[(0.06, 1_000)], asks=[(0.065, 1_000)], mid="mA", ex="A", position=50_000, avg_cost=0.06)
    b = make_state(make_fv(0.04), bids=[(0.05, 21_000), (0.045, 21_000)], asks=[(0.055, 1_000)], mid="mB", ex="B",
                   orders=[ob1, ob2], meta={"B1": mb1, "B2": mb2})
    st = {"mA": a, "mB": b}
    # the old rule: stock 3,000 + entries 1,900 leave 100 under the 5,000 total - no new entry
    assert not _quotes(eng.touch_layer(st, 100_000.0, NOW))
    # stock only: the entries are free under the total, kept a point under the tripwire's 7,000 (stock + entries <= 6,000)
    c.touch_total_stock_only = True
    q = _quotes(eng.touch_layer(st, 100_000.0, NOW + 1))
    new = sum(i.qty * i.price for i in q)
    assert q and 900 <= new <= 1_100 + 1 and 3_000 + 1_900 + new <= 6_000 + 1
    assert not [i for i in eng.touch_layer(st, 100_000.0, NOW + 2) if i.kind == "cancel"]
    # at the total (5,200 of stock): no new entry, the resting ones go
    _lfill(eng, "A", NOW - 500, "buy", 0.055, 40_000, "touch:eb0.055")     # + 2,200
    a.position = 90_000
    out = eng.touch_layer(st, 100_000.0, NOW + 3)
    assert not _quotes(out) and sorted(x for i in out if i.kind == "cancel" for x in i.cancel_order_ids) == ["B1", "B2"]


def _four_cheap(cfg, tmp_path, cash):
    from test_catcher_unwind import _m1_engine

    eng, states, now = _m1_engine(cfg, tmp_path, cash)
    states.pop("mA")
    states.pop("mN")
    eng._fv_split = None
    c = cfg.catcher
    c.under_fv_cap_pct, c.cheap_first, c.reserve_pct, c.resting_cash_multiple = 0.0, True, 0.0, 1.0
    c.cheap_rank_roch, c.cheap_no_first, c.cheap_by_mid = True, True, True
    for ex, f, b_, a_ in (("NO1", 0.95, 0.88, 0.97), ("NO2", 0.95, 0.88, 0.97), ("C2", 0.05, 0.03, 0.12)):
        m = make_state(make_fv(f), bids=[(b_, 5_000)], asks=[(a_, 5_000)], mid="m" + ex, ex=ex)
        m.race_key = "r" + ex
        states["m" + ex] = m
    reach = {"NO1": (0.85, 0.93, 6, 6, 0.5, True, 0.5), "NO2": (0.87, 0.93, 6, 6, 0.5, True, 0.5),
             "C": (0.07, 0.15, 6, 6, 0.5, True, 0.5), "C2": (0.07, 0.13, 6, 6, 0.5, True, 0.5)}
    eng.cheap_reach = lambda ms, n: reach.get(ms.exchange_id)
    return eng, states, now


def test_item3_cheap_bids_alternate_no_and_yes_by_rank(cfg, tmp_path):
    """Free cash for two full bids among four (5,000 each): NO-first funds the two NO-side bids; alternating funds the NO
    side's best and the YES side's best."""
    eng, states, now = _four_cheap(cfg, tmp_path, 10_400.0)
    c = cfg.catcher

    def full(out):
        return sorted(i.exchange_id for i in out if i.kind == "quote" and i.qty * (i.price if i.side == "bid" else 1 - i.price) > 4_900)

    assert full(eng._catchers(states, 100_000.0, False, now, cash=10_400.0)) == ["NO1", "NO2"]
    c.cheap_alternate = True
    out = eng._catchers(states, 100_000.0, False, now + 1, cash=10_400.0)
    assert full(out) == ["C", "NO1"]
    # with room for all four, all four rest: the alternation only decides when a limit binds
    out = eng._catchers(states, 100_000.0, False, now + 2, cash=500_000.0)
    assert full(out) == ["C", "C2", "NO1", "NO2"]


def test_item3_alert_when_a_side_has_no_resting_bid_for_fifteen_minutes(cfg, tmp_path):
    eng, states, now = _four_cheap(cfg, tmp_path, 500_000.0)
    c = cfg.catcher
    c.cheap_side_alert_s = 900.0
    o1, m1 = _tq("N1", "ask", 0.93, 10_000, "NO1", "catcher:wall-ca0.930")
    states["mNO1"].open_orders, states["mNO1"].quote_meta = [o1], {"N1": m1}

    def warns():
        return [r["msg"] for r in eng.store.query("SELECT msg FROM events_log WHERE msg LIKE 'cheap side: no % bids resting%'")]

    eng._cheap_sides_watch(states, now)
    eng._cheap_sides_watch(states, now + 600)
    assert not warns()                                           # ten minutes: not yet
    eng._cheap_sides_watch(states, now + 905)
    eng._cheap_sides_watch(states, now + 1_500)
    w = warns()
    assert len(w) == 1 and w[0].startswith("cheap side: no YES bids resting for 15 min") and "the NO side: 1 bids" in w[0]
    assert eng._cheap_sides_hb["YES"]["bids"] == 0 and eng._cheap_sides_hb["NO"]["bids"] == 1
    o2, m2 = _tq("Y1", "bid", 0.07, 10_000, "C", "catcher:wall-cb0.070")
    states["mC"].open_orders, states["mC"].quote_meta = [o2], {"Y1": m2}
    eng._cheap_sides_watch(states, now + 1_600)
    assert [r["msg"] for r in eng.store.query("SELECT msg FROM events_log WHERE msg LIKE 'cheap side: YES bids resting again%'")]
    states["mC"].open_orders, states["mC"].quote_meta = [], {}
    eng._cheap_sides_watch(states, now + 1_700)
    eng._cheap_sides_watch(states, now + 2_700)                  # gone again for 15 min more: a second alert
    assert len(warns()) == 2


def test_item4_a_races_stock_and_bids_stay_within_a_quarter_of_bankroll(cfg, tmp_path):
    """One race, two legs: 15,000 of NO held in the D market, a NO bid there and a YES bid in the R market (8,000 each
    wanted). The race's cap is 25,000: the two bids together only fill the 10,000 left; another race is untouched."""
    from test_catcher_unwind import _m1_engine

    eng, states, now = _m1_engine(cfg, tmp_path, 500_000.0)
    states.pop("mA")
    states.pop("mN")
    eng._fv_split = None
    c = cfg.catcher
    c.under_fv_cap_pct, c.cheap_first, c.cheap_bid_market_pct, c.cheap_market_pct = 0.0, True, 8.0, 30.0
    c.cheap_by_mid, c.cheap_no_first = True, True
    d1 = make_state(make_fv(0.95), bids=[(0.88, 5_000)], asks=[(0.97, 5_000)], mid="mD1", ex="D1", position=-150_000,
                    avg_cost=0.10)
    r1 = make_state(make_fv(0.05), bids=[(0.03, 5_000)], asks=[(0.12, 5_000)], mid="mR1", ex="R1")
    d1.race_key = r1.race_key = "SEN:XX"
    states["mD1"], states["mR1"] = d1, r1
    reach = {"C": (0.07, 0.15, 6, 6, 0.5, True, 0.5), "D1": (0.85, 0.93, 6, 6, 0.5, True, 0.5),
             "R1": (0.07, 0.15, 6, 6, 0.5, True, 0.5)}
    eng.cheap_reach = lambda ms, n: reach.get(ms.exchange_id)

    def cash_of(out, ex):
        return sum(i.qty * (i.price if i.side == "bid" else 1 - i.price) for i in out if i.kind == "quote" and i.exchange_id == ex)

    out = eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    assert abs(cash_of(out, "D1") - 8_000) <= 1 and abs(cash_of(out, "R1") - 8_000) <= 1  # no race cap: 31,000 if both fill
    c.cheap_race_pct = 25.0
    out = eng._catchers(states, 100_000.0, False, now + 1, cash=500_000.0)
    assert abs(cash_of(out, "D1") - 8_000) <= 1 and abs(cash_of(out, "R1") - 2_000) <= 1  # the NO side first, then the rest
    assert abs(cash_of(out, "C") - 8_000) <= 1                                            # another race: untouched
    rc = eng._cheap_cap["race_cap"]["races"]["SEN:XX"]
    assert rc["stock"] == 15_000.0 and abs(rc["bids"] - 10_000) <= 1 and abs(rc["left"]) <= 1
    c.cheap_alternate = True  # (item 3 decides who is first; the race's total is the same)
    out = eng._catchers(states, 100_000.0, False, now + 2, cash=500_000.0)
    assert abs(cash_of(out, "D1") + cash_of(out, "R1") - 10_000) <= 2
    d1.position = -260_000  # 26,000 of stock: over the cap - no bid in either leg, nothing sold for it
    out = eng._catchers(states, 100_000.0, False, now + 3, cash=500_000.0)
    assert cash_of(out, "D1") == 0 and cash_of(out, "R1") == 0 and abs(cash_of(out, "C") - 8_000) <= 1


def test_item4_ladder_entries_keep_to_the_races_room(cfg, tmp_path):
    eng = _ladder_engine(cfg, tmp_path)
    c = cfg.catcher
    c.cheap_race_pct = 25.0
    eng.touch_list = lambda states, n: {"A": "bid", "B": "bid"}
    a = make_state(make_fv(0.05), bids=[(0.06, 1_000)], asks=[(0.065, 1_000)], mid="mA", ex="A")
    b = make_state(make_fv(0.05), bids=[(0.06, 1_000)], asks=[(0.065, 1_000)], mid="mB", ex="B")
    a.race_key = b.race_key = "SEN:XX"
    st = {"mA": a, "mB": b}
    assert not _quotes(eng.touch_layer(st, 100_000.0, NOW))            # no figures this loop: no new entry
    eng._race_cap = {"ts": NOW, "done": True, "cap": 25_000.0, "used": {"SEN:XX": 20_000.0}, "rest": {}, "bids": {},
                     "after": {"SEN:XX": 2_500.0}}
    q = _quotes(eng.touch_layer(st, 100_000.0, NOW))
    assert q and 2_000 <= sum(i.qty * i.price for i in q) <= 2_500 + 1  # both legs together: the 2,500 the race has left
    eng._race_cap["after"]["SEN:XX"] = 50_000.0
    q = _quotes(eng.touch_layer(st, 100_000.0, NOW))
    assert sum(i.qty * i.price for i in q) > 7_000                      # room for both markets' ladders
    # resting entries of a race over its cap are trimmed
    o1, m1 = _tq("L1", "bid", 0.06, 16_000, "A", "touch:eb0.060")      # 960 resting
    a2 = make_state(make_fv(0.05), bids=[(0.06, 17_000)], asks=[(0.065, 1_000)], mid="mA", ex="A", orders=[o1], meta={"L1": m1})
    a2.race_key = "SEN:XX"
    eng._race_cap = {"ts": NOW + 1, "done": True, "cap": 25_000.0, "used": {"SEN:XX": 24_500.0}, "rest": {"SEN:XX": 960.0},
                     "bids": {}, "after": {"SEN:XX": -460.0}}
    out = eng.touch_layer({"mA": a2, "mB": b}, 100_000.0, NOW + 1)
    assert [x for i in out if i.kind == "cancel" for x in i.cancel_order_ids] == ["L1"] and not _quotes(out)
