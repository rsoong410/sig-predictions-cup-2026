"""10-04 evening, a call of mine under the doctrine (the orders rank the ladder's NO side first and give alternation to the
cheap side only): when the ladder's room forces a choice its entries alternate NO-side and YES-side markets by rank."""
from conftest import make_fv, make_state
from test_catcher_unwind import _ladder_engine, _tq

NOW = 1_801_000_000.0


def _quotes(out):
    return [i for i in out if i.kind == "quote" and i.strategy.startswith("touch:e")]


def _cancels(out):
    return sorted(x for i in out if i.kind == "cancel" for x in i.cancel_order_ids)


def _setup(cfg, tmp_path, with_yes=True):
    """Two near-certain markets with three NO entries each (9,000 shares at 0.91, 0.915, 0.92: 810 + 765 + 720) and a long
    shot with none. The ladder's room is 6,000 (a point under the 7% tripwire, no stock)."""
    eng = _ladder_engine(cfg, tmp_path)
    c = cfg.catcher
    c.touch_total_pct, c.touch_trip_total_pct, c.touch_total_stock_only, c.touch_trim_per_loop = 5.0, 7.0, True, 10
    c.touch_no_first = True
    lst = {"N1": "ask", "N2": "ask"}
    states = {}
    for ex in ("N1", "N2"):
        od, meta = [], {}
        for px in (0.91, 0.915, 0.92):
            o, m = _tq(f"{ex}@{px:.3f}", "ask", px, 9_000, ex, f"touch:ea{px:.3f}")
            od.append(o)
            meta[o.order_id] = m
        states["m" + ex] = make_state(make_fv(0.95), bids=[(0.905, 1_000)], asks=[(0.91, 10_000), (0.915, 10_000), (0.92, 10_000)],
                                      mid="m" + ex, ex=ex, orders=od, meta=meta)
    if with_yes:
        lst["Y"] = "bid"
        states["mY"] = make_state(make_fv(0.05), bids=[(0.06, 1_000)], asks=[(0.065, 1_000)], mid="mY", ex="Y")
    eng.touch_list = lambda st, n: dict(lst)
    return eng, c, states


def test_no_first_leaves_the_yes_side_nothing_when_the_room_is_full(cfg, tmp_path):
    eng, c, states = _setup(cfg, tmp_path)
    out = eng.touch_layer(states, 100_000.0, NOW)
    q = _quotes(out)
    assert not _cancels(out) and len(q) == 1 and q[0].exchange_id == "N1" and q[0].side == "ask"  # 4,590 + 1,000: the NO side's


def test_alternating_trims_the_side_over_its_half_and_the_other_side_takes_the_room(cfg, tmp_path):
    eng, c, states = _setup(cfg, tmp_path)
    c.touch_alternate = True
    out = eng.touch_layer(states, 100_000.0, NOW)
    # the NO side rests 4,590 against its half of 3,000: its deepest levels go first, the less active market's before the
    # other's, until it is back at its half (2,385)
    assert _cancels(out) == ["N1@0.920", "N2@0.915", "N2@0.920"]
    q = _quotes(out)
    assert len(q) == 1 and q[0].exchange_id == "Y" and q[0].side == "bid" and q[0].price == 0.06  # the room that is free now
    hb = eng._touch_state
    assert hb["alternate"] and hb["room"] == 6_000.0 and hb["entries_side"] == {"NO": 2_385.0, "YES": round(q[0].qty * 0.06, 2)}
    # the next loop: the cancels are done and the first YES entry rests - the YES side fills its half, the NO side adds nothing
    for ex, keep in (("N1", ("N1@0.910", "N1@0.915")), ("N2", ("N2@0.910",))):
        ms = states["m" + ex]
        ms.open_orders = [o for o in ms.open_orders if o.order_id in keep]
        ms.quote_meta = {k: v for k, v in ms.quote_meta.items() if k in keep}
    o, m = _tq("Y@0.060", "bid", 0.06, q[0].qty, "Y", "touch:eb0.060")
    states["mY"].open_orders, states["mY"].quote_meta = [o], {"Y@0.060": m}
    out = eng.touch_layer(states, 100_000.0, NOW + 60)
    q = _quotes(out)
    assert not _cancels(out) and [(i.exchange_id, i.price) for i in q] == [("Y", 0.055), ("Y", 0.05)]
    tot = 2_385 + 0.06 * o.quantity + sum(i.qty * i.price for i in q)
    assert tot <= 6_000 + 1 and eng._touch_state["entries_side"]["YES"] <= 3_000 + 1
    # a third loop with those resting: nothing moves (no churn)
    od, meta = [o], {"Y@0.060": m}
    for i in q:
        o2, m2 = _tq(f"Y@{i.price:.3f}", "bid", i.price, i.qty, "Y", f"touch:eb{i.price:.3f}")
        od.append(o2)
        meta[o2.order_id] = m2
    states["mY"].open_orders, states["mY"].quote_meta = od, meta
    out = eng.touch_layer(states, 100_000.0, NOW + 120)
    assert not _cancels(out) and not _quotes(out)


def test_alternating_a_side_keeps_the_room_the_other_cannot_use(cfg, tmp_path):
    eng, c, states = _setup(cfg, tmp_path, with_yes=False)
    c.touch_alternate = True
    out = eng.touch_layer(states, 100_000.0, NOW)
    q = _quotes(out)
    assert not _cancels(out) and len(q) == 1 and q[0].side == "ask"  # no YES-side market wants room: the NO side keeps it all


def test_alternating_within_the_slack_nothing_is_trimmed(cfg, tmp_path):
    """A side over its half by less than the slack (10% of the room) keeps its entries: a fill on the other side moves the
    half a little every time, and that must not cost a cancel."""
    eng, c, states = _setup(cfg, tmp_path)
    c.touch_alternate = True
    for ex, keep in (("N1", ("N1@0.910", "N1@0.915")), ("N2", ("N2@0.910", "N2@0.915"))):  # 3,150 resting: 150 over its half
        ms = states["m" + ex]
        ms.open_orders = [o for o in ms.open_orders if o.order_id in keep]
        ms.quote_meta = {k: v for k, v in ms.quote_meta.items() if k in keep}
    out = eng.touch_layer(states, 100_000.0, NOW)
    q = _quotes(out)
    assert not _cancels(out) and q and all(i.exchange_id == "Y" for i in q)
    assert 3_150 + sum(i.qty * i.price for i in q) <= 6_000 + 1


def test_alternating_list_and_governor_take_the_two_sides_in_turn(cfg, tmp_path):
    eng = _ladder_engine(cfg, tmp_path)
    c = cfg.catcher
    c.touch_markets, c.touch_sweeper_top, c.touch_no_first, c.touch_alternate = 6, 0, True, True
    states = {}
    for ex, f, bb, ba in (("Y1", 0.05, 0.06, 0.065), ("Y2", 0.05, 0.07, 0.075), ("N1", 0.95, 0.935, 0.94), ("N2", 0.95, 0.925, 0.93)):
        states["m" + ex] = make_state(make_fv(f), bids=[(bb, 1_000)], asks=[(ba, 1_000)], mid="m" + ex, ex=ex)
    eng._touch_rank = lambda st, n: ({"Y1": 10.0, "Y2": 9.0, "N1": 5.0, "N2": 4.0}, {})
    assert list(eng.touch_list(states, NOW)) == ["N1", "Y1", "N2", "Y2"]  # NO, YES, NO, YES: each side by edge printed
    # the governor keeps the best of each side when only two markets may keep entries
    eng._touch_allowed = 2
    eng._loop_ema = None
    q = _quotes(eng.touch_layer(states, 100_000.0, NOW))
    assert {i.exchange_id for i in q} == {"N1", "Y1"}


def test_governor_reads_the_loop_average_from_the_third_loop_after_a_start(cfg, tmp_path):
    """The first loop after a restart runs long (the cold start); at deploy 156 its 82 s cut the ladder from 53 to 42
    markets. It stays out of the average and the governor waits for the third loop."""
    eng = _ladder_engine(cfg, tmp_path)
    c = cfg.catcher
    c.touch_loop_max_s, c.touch_trim_per_loop = 90.0, 20
    exs = [f"M{k}" for k in range(8)]
    eng.touch_list = lambda states, n: {e: "bid" for e in exs}
    states = {}
    for k, e in enumerate(exs):
        o, m = _tq(f"O{k}", "bid", 0.05, 10_000, e, "touch:eb0.050")
        states[f"m{e}"] = make_state(make_fv(0.04), bids=[(0.05, 1_000)], asks=[(0.055, 1_000)], mid=f"m{e}", ex=e,
                                     orders=[o], meta={f"O{k}": m})
    eng._loop_ema, eng._loop_n = 85.0, 2  # two loops since the start: no reading yet
    out = eng.touch_layer(states, 100_000.0, NOW)
    assert eng._touch_allowed == 8 and not _cancels(out)
    eng._loop_n = 3
    eng.touch_layer(states, 100_000.0, NOW + 60)
    assert eng._touch_allowed == 6

    # the run loop: the first loop's time stays out of the average
    t = [1_000.0]
    eng.clock = lambda: t[0]
    steps = iter([82.0, 40.0, 50.0])

    def step():
        t[0] += next(steps)
        return {"status": "ok"}

    eng.step = step
    eng.__dict__.pop("_loop_ema", None)
    eng.run_forever(sleep=lambda s: None, max_loops=4)
    assert eng._loop_n == 3 and abs(eng._loop_ema - (0.7 * 40.0 + 0.3 * 50.0)) < 1e-9  # 82 s is not in it


def test_floor_bids_frozen_no_new_no_resize_no_cancel(cfg, tmp_path):
    """Evening decisions item 3: the floor bids stop - no new one, no resize; the resting ones stay, also where the market
    left its band or the size is off its share. Their stock line still cancels them all."""
    from sigcup import ledger
    from test_catcher_unwind import _m1_engine

    eng, _states, now = _m1_engine(cfg, tmp_path, 500_000.0)
    c = cfg.catcher
    c.floor_on, c.floor_prices, c.floor_bid_pct, c.floor_total_pct, c.floor_per_loop = True, [0.005, 0.015], 10.0, 50.0, 10
    c.floor_all_fill_pct, c.floor_resize_per_loop = 20.0, 2
    ledger.ensure(eng.store)
    lo = make_state(make_fv(0.05), bids=[(0.04, 1_000)], asks=[(0.06, 1_000)], mid="mL", ex="L")
    hi = make_state(make_fv(0.95), bids=[(0.94, 1_000)], asks=[(0.96, 1_000)], mid="mH", ex="H")
    mid = make_state(make_fv(0.50), bids=[(0.49, 1_000)], asks=[(0.51, 1_000)], mid="mM", ex="M")  # outside the floor's band
    o1, m1 = _tq("F1", "bid", 0.005, 2_000_000, "L", "floor:b0.005")   # 10,000 if filled: twice its share
    o2, m2 = _tq("F2", "bid", 0.015, 100_000, "M", "floor:b0.015")     # its market left the band
    lo.open_orders, lo.quote_meta = [o1], {"F1": m1}
    mid.open_orders, mid.quote_meta = [o2], {"F2": m2}
    st = {"mL": lo, "mH": hi, "mM": mid}
    out = eng.floor_bids(st, 100_000.0, now)
    assert sorted(x for i in out if i.kind == "cancel" for x in i.cancel_order_ids) == ["F1", "F2"]  # the rule until now
    assert [i for i in out if i.kind == "quote"]
    c.floor_frozen = True
    out = eng.floor_bids(st, 100_000.0, now + 1)
    assert out == []                                                   # nothing placed, nothing cancelled
    fs = eng._floor_state
    assert fs["frozen"] and fs["resting"] == 2 and fs["kept_frozen"] == 1 and fs["new_this_loop"] == 0
    # the stock line is a cap: at it every floor bid is still cancelled
    eng.store.execute("INSERT INTO lot_ledger(lot_id, exchange_id, side, entry, opened_at, q_first, q_now, first_seen, last_seen, "
                      "origin) VALUES('fl1', 'L', 'YES', 0.015, ?, 3200000, 3200000, ?, ?, 'floor:b0.015')",
                      (now - 60, now - 60, now))  # 48,000 of floor stock: past the line (50% less two bids)
    out = eng.floor_bids(st, 100_000.0, now + 2)
    assert sorted(x for i in out if i.kind == "cancel" for x in i.cancel_order_ids) == ["F1", "F2"]
    assert not [i for i in out if i.kind == "quote"]


def test_item6a_the_no_exit_rule_sells_only_what_the_starved_bid_needs_least_giveaway_first(cfg, tmp_path):
    """Evening decisions item 6a. Two positions with no exit expected: A's best bid is a point under FV, B's is at FV. All
    the cheap side's unfunded bids lack 50,000, the best-ranked of them 2,000. The rule until now sells both (the larger
    value first); with noexit_first_bid it sells B alone, 2,000 of cash."""
    from test_catcher_unwind import _m4_engine

    eng, now = _m4_engine(cfg, tmp_path)
    a = make_state(make_fv(0.40), bids=[(0.39, 50_000)], asks=[(0.42, 5_000)], position=20_000, avg_cost=0.41, mid="mA", ex="A")
    b = make_state(make_fv(0.20), bids=[(0.20, 50_000)], asks=[(0.22, 5_000)], position=20_000, avg_cost=0.21, mid="mB", ex="B")
    st = {"mA": a, "mB": b}
    eng._noexit = {"A": ("YES", 20_000.0), "B": ("YES", 20_000.0)}
    eng._cheap_short, eng._cheap_short_first = 50_000.0, ("X", 2_000.0)
    out = eng.noexit_sales(st, now)
    assert [(i.exchange_id, i.qty) for i in out] == [("A", 20_000), ("B", 20_000)]
    eng2, now2 = _m4_engine(cfg, tmp_path / "b")
    cfg.unwind.noexit_first_bid = True
    eng2._noexit = {"A": ("YES", 20_000.0), "B": ("YES", 20_000.0)}
    eng2._cheap_short, eng2._cheap_short_first = 50_000.0, ("X", 2_000.0)
    out = eng2.noexit_sales(st, now2)
    assert [(i.exchange_id, i.qty, i.price) for i in out] == [("B", 10_000, 0.20)]  # 2,000 of cash, nothing given away
    assert "the starved bid, in X" in out[0].reason
    eng2._cheap_short_first = None  # no starved bid: no sale
    assert eng2.noexit_sales(st, now2 + 120) == []


def test_item6b_no_cheap_bid_at_or_above_a_no_exit_sale_for_twelve_hours(cfg, tmp_path):
    from test_late_1004 import _four_cheap

    eng, states, now = _four_cheap(cfg, tmp_path, 500_000.0)
    u = cfg.unwind

    def bids(out):
        return {i.exchange_id: i for i in out if i.kind == "quote" and i.strategy.startswith("catcher:wall-c")}

    q0 = bids(eng._catchers(states, 100_000.0, False, now, cash=500_000.0))
    assert {"C", "NO1"} <= set(q0)
    c_px = q0["C"].price                      # the YES bid in C
    no_px = 1.0 - q0["NO1"].price             # the NO bid in NO1, as the NO's price
    u.noexit_rebid_h = 12.0
    eng._noexit_sold_add("C", "YES", c_px, now)            # YES sold at the bid's own price: at or above it, no bid
    eng._noexit_sold_add("NO1", "NO", no_px + 0.02, now)   # NO sold two points higher: the bid is under it, it stays
    q1 = bids(eng._catchers(states, 100_000.0, False, now + 60, cash=500_000.0))
    assert "C" not in q1 and "NO1" in q1
    assert eng._cheap_cap["noexit_block"]["held_back"] == {"C": [round(c_px, 3), round(c_px, 3)]}
    # the other contract of the market is not held back, and the state survives a restart (kv)
    eng._nx_sold = None
    assert set(eng.noexit_sold(now + 120)) == {"C", "NO1"}
    # twelve hours on: the bid is back
    q2 = bids(eng._catchers(states, 100_000.0, False, now + 12 * 3600 + 61, cash=500_000.0))
    assert "C" in q2


def test_item5_bid_bankroll_walks_the_others_book_and_the_caps_scale_on_it(cfg, tmp_path):
    """Evening decisions item 5: the base of the position caps is cash plus each position walked down the others' resting
    orders (own excluded, 0 past the depth); the Kalshi figure stays for the safety rules."""
    from test_catcher_unwind import _m1_engine

    eng, states, now = _m1_engine(cfg, tmp_path, 10_000.0)
    y = make_state(make_fv(0.05), bids=[(0.10, 1_000), (0.08, 1_000)], asks=[(0.12, 1_000)], mid="mY", ex="Y", position=3_000, avg_cost=0.09)
    n = make_state(make_fv(0.99), bids=[(0.90, 1_000)], asks=[(0.92, 500), (0.95, 500)], mid="mN", ex="N", position=-800, avg_cost=0.10)
    st = {"mY": y, "mN": n}
    total, nobook = eng.bid_bankroll(st, 10_000.0)
    # YES: 1,000 at 0.10 + 1,000 at 0.08, the last 1,000 past the depth = 0; NO: 500 at 1-0.92 + 300 at 1-0.95
    assert nobook == 0 and abs(total - (10_000 + 100 + 80 + 40 + 15)) < 1e-6
    # off: the caps' base is the Kalshi bankroll; on: the smoothed bid figure, and the Kalshi one is kept for the tripwires
    assert eng.cap_base(st, 50_000.0, 10_000.0, now) == 50_000.0 and eng._kalshi_bank == 50_000.0
    cfg.risk.cap_base_bid, cfg.risk.cap_base_ema = True, 1.0
    assert abs(eng.cap_base(st, 50_000.0, 10_000.0, now) - 10_235.0) < 1e-6 and eng._kalshi_bank == 50_000.0
    assert eng._cap_base_hb["kalshi"] == 50_000.0 and eng._cap_base_hb["bid"] == 10_235.0
    cfg.risk.cap_base_ema = 0.5  # smoothed: halfway from the last base to the new reading
    assert abs(eng.cap_base(st, 50_000.0, 20_000.0, now + 1) - (0.5 * 10_235.0 + 0.5 * 20_235.0)) < 1e-6


def test_item5_the_ladder_market_cap_stays_a_point_under_its_tripwire(cfg, tmp_path):
    """With the caps' base far above the Kalshi figure, a ladder market's cap (5% of the base) would pass its 6% tripwire
    on the Kalshi figure; it is held one point under that tripwire instead."""
    eng = _ladder_engine(cfg, tmp_path)
    c = cfg.catcher
    c.touch_trip_market_pct = 6.0
    eng.touch_list = lambda states, n: {"A": "bid"}
    a = make_state(make_fv(0.05), bids=[(0.06, 1_000)], asks=[(0.065, 1_000)], mid="mA", ex="A")
    eng._kalshi_bank = 100_000.0                      # the tripwire's base: a market may hold 6,000; the guard 5,000
    q = _quotes(eng.touch_layer({"mA": a}, 200_000.0, NOW))   # the caps' base 200,000: 5% would be 10,000
    assert q and 4_000 <= sum(i.qty * i.price for i in q) <= 5_000 + 1
    eng._kalshi_bank = 200_000.0                      # the two bases equal: 5% of 200,000 (the levels' own cash caps it)
    q = _quotes(eng.touch_layer({"mA": a}, 200_000.0, NOW + 1))
    assert q and sum(i.qty * i.price for i in q) > 5_000 + 1


def test_item5_plan_hands_the_caps_base_to_the_plays(cfg, tmp_path):
    from test_catcher_unwind import _m1_engine

    eng, states, now = _m1_engine(cfg, tmp_path, 500_000.0)
    cfg.risk.cap_base_bid, cfg.risk.cap_base_ema = True, 1.0
    eng.plan(states, 100_000.0, 500_000.0, now, False)
    hb = eng._cap_base_hb
    assert hb and hb["kalshi"] == 100_000.0 and eng._cap_bank == hb["smoothed"] and eng._kalshi_bank == 100_000.0
    cc = eng._cheap_cap
    assert abs(cc["cap_total"] - eng._cap_bank * cc["total_pct"] / 100.0) < 1.0  # the cheap cap on the caps' base


def test_item8_frozen_floor_bid_cancelled_only_where_an_entry_waits_for_admission(cfg, tmp_path):
    from sigcup import ledger
    from test_catcher_unwind import _m1_engine

    eng, _states, now = _m1_engine(cfg, tmp_path, 500_000.0)
    c = cfg.catcher
    c.floor_on, c.floor_prices, c.floor_bid_pct, c.floor_total_pct, c.floor_per_loop = True, [0.005, 0.015], 10.0, 50.0, 10
    c.floor_all_fill_pct, c.floor_resize_per_loop, c.floor_frozen, c.floor_unblock_admission = 20.0, 2, True, True
    ledger.ensure(eng.store)
    lo = make_state(make_fv(0.05), bids=[(0.04, 1_000)], asks=[(0.06, 1_000)], mid="mL", ex="L")
    hi = make_state(make_fv(0.95), bids=[(0.94, 1_000)], asks=[(0.96, 1_000)], mid="mH", ex="H")
    o1, m1 = _tq("F1", "bid", 0.005, 200_000, "L", "floor:b0.005")    # 1,000 if filled
    o2, m2 = _tq("F2", "bid", 0.015, 100_000, "L", "floor:b0.015")    # 1,500: the larger
    o3, m3 = _tq("F3", "ask", 0.995, 200_000, "H", "floor:a0.995")
    lo.open_orders, lo.quote_meta = [o1, o2], {"F1": m1, "F2": m2}
    hi.open_orders, hi.quote_meta = [o3], {"F3": m3}
    st = {"mL": lo, "mH": hi}
    eng._adm = {}
    assert eng.floor_bids(st, 100_000.0, now) == []                        # frozen, no entry waiting: nothing
    eng._adm = {"L": {"held": 1, "held_cash": 900.0, "phase": 0}, "H": {"held": 0}}
    out = eng.floor_bids(st, 100_000.0, now + 1)
    assert [i.cancel_order_ids for i in out if i.kind == "cancel"] == [["F2"]]  # one, the largest, in L only
    assert not [i for i in out if i.kind == "quote"] and eng._floor_state["unblocked"] == 1


def test_item7_quotes_batched_by_role_exits_first_then_entries(cfg, tmp_path):
    """Evening decisions item 7: the loop's quotes go out as one batch of exits and one of entries (each chunked at
    batch_role_max), the caller's order kept inside each role."""
    from sigcup.executor import role_batches
    from sigcup.strategies.base import Intent

    def q(strat, ex):
        return Intent(strategy=strat, market_id="m" + ex, exchange_id=ex, fv=0.5, kind="quote", side="bid", price=0.1, qty=100)

    lst = [q("catcher:wall-cb0.100", "1"), q("unwind:cheap", "2"), q("touch:eb0.060", "3"), q("touch:xb0.870", "4"),
           q("bank:runnerb0.830", "5"), q("floor:b0.005", "6"), q("unwind:cheap-rec", "7")]
    out = role_batches(lst, 25)
    assert [[i.exchange_id for i in b] for b in out] == [["2", "4", "5", "7"], ["1", "3", "6"]]
    out = role_batches(lst, 3)
    assert [[i.exchange_id for i in b] for b in out] == [["2", "4", "5"], ["7"], ["1", "3", "6"]]
    assert role_batches([], 25) == []
