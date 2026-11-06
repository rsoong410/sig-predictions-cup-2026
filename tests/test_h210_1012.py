"""The strategist's 10-12 11:0x basket order, 210 (ORDERS_STRAT_10-12_1057_A item 1), as 12:3x and 12:4x amend it (210a,
ORDERS_STRAT_10-12_1231_A item 1 and 1236_A): catcher.dump_hold_by {market: target shares} - a hold market joins the dump
list with its own walls (Engine.hold_walls): three YES bids, resting only, never taking, re-set hourly, at full size - a
third of the remaining target a level, or dump_hold_level_qty_by's size (954: 375,000, the anchor) - at A54's quartile
levels (the 6 h median less the quartiles of its own dumps' reaches) or at the best offer less 0.005 / 0.015 / 0.025. Its
band cap (25% of the smoothed bid base, its stock at cost) and the 40% line (the hold stock at cost) stop the bids; the
free-cash line (free cash less the dump play's resting walls) shrinks the other walls first, the anchor last, every loop,
and they restore at the next re-set; the catcher bids none there and its caps leave the hold stock out."""
from conftest import make_fv, make_state
from test_catcher_unwind import _tq
from test_dump_1005 import _cash, _dump_setup
from test_hold_1011 import _ms, _setup

H = 3600.0


def _tape(eng, rows):
    eng.store.conn.execute("CREATE TABLE IF NOT EXISTS t_trades (exchange_id TEXT, trade_id TEXT, ts REAL, price REAL, "
                           "size REAL, side TEXT, market_id TEXT)")
    eng.store.conn.executemany("INSERT INTO t_trades(exchange_id, trade_id, ts, price, size) VALUES('C', ?, ?, ?, ?)",
                               [(f"t{k:05d}", ts, px, q) for k, (ts, px, q) in enumerate(rows)])


def _a54_tape(eng, now):
    """six dumps of 24,000 (one order a timestamp, walked down from 0.10), 8 h apart, each with three prints at 0.10 in the
    6 h before it: reaches 0.010 ... 0.035 - quartiles 0.01625 / 0.0225 / 0.02875; three prints at 0.10 in the last 6 h"""
    rows = []
    for k, low in enumerate((0.09, 0.085, 0.08, 0.075, 0.07, 0.065)):
        t = now - 60 * H + 8 * H * k
        rows += [(t - 3 * H, 0.10, 100), (t - 2 * H, 0.10, 100), (t - H, 0.10, 100)]
        rows += [(t, 0.10, 8_000), (t, 0.095, 8_000), (t, low, 8_000)]
    rows += [(now - 3 * H, 0.10, 100), (now - 2 * H, 0.10, 100), (now - H, 0.10, 100)]
    _tape(eng, sorted(rows, key=lambda r: r[0]))  # (by time only: an order's prints in their own order, walked down)


def _quotes(out, ex="C"):
    return sorted(((i.price, i.qty) for i in out if i.kind == "quote" and i.exchange_id == ex), reverse=True)


def _resting(out, ex="C"):
    """the quotes placed, resting as placed: (orders, meta)"""
    od, meta = [], {}
    for k, i in enumerate(i for i in out if i.kind == "quote" and i.exchange_id == ex):
        o, m = _tq(f"H{k}", "bid", i.price, i.qty, ex, i.strategy)
        od.append(o)
        meta[o.order_id] = m
    return od, meta


def test_h210_a_hold_market_joins_the_list_and_the_catcher_bids_none_there(cfg, tmp_path):
    eng, states, now, reach = _dump_setup(cfg, tmp_path, listed=())
    c = cfg.catcher
    off = eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    assert _cash(off, "C") > 0 and "C" not in eng.dump_markets(now)
    c.dump_hold_by = {"C": 450_000}
    eng._dump_c = None
    assert eng.dump_markets(now + 1)["C"] == {"extra": 0.0, "hold": True} and eng.hold_markets(now + 1) == {"C": 450_000.0}
    on = eng._catchers(states, 100_000.0, False, now + 1, cash=500_000.0)
    assert _cash(on, "C") == 0  # (its own walls buy there, not the catcher)
    assert abs(_cash(on, "R1") - _cash(off, "R1")) <= 1  # (the other market's bid as before)
    c.dump_hold_by = {}


def test_h210_a54_walls_a_third_of_the_target_left_each_at_full_size_re_set_hourly(cfg, tmp_path):
    eng, c, u, now = _setup(cfg, tmp_path)  # (C holds 120,000 YES at 0.13625: 16,350 at cost)
    c.sweep_by_ts = True
    _a54_tape(eng, now)
    c.dump_hold_by = {"C": 450_000}
    eng._cap_bank, eng._cap_base_hb = 100_000.0, {"bid": 100_000.0}
    ms = _ms()
    a = eng.hold_a54("C", now)
    assert a["n"] == 6 and a["q"] == [0.0163, 0.0225, 0.0288]  # (0.01625 / 0.0225 / 0.02875, rounded)
    out = eng.hold_walls({"mC": ms}, now)
    # 0.10 less the depths: 0.080 / 0.075 / 0.070; 330,000 left: 110,000 a level at full size (210a: no line scales it)
    assert _quotes(out) == [(0.08, 110_000), (0.075, 110_000), (0.07, 110_000)]
    assert all(i.strategy.startswith("hold:wall-b") and i.side == "bid" and i.ttl_s == 0.0 for i in out if i.kind == "quote")
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'hold walls (210): C re-set (a54: the 6 h median 0.1000%"
                           "110,000 @ 0.080, 110,000 @ 0.075, 110,000 @ 0.070; target 450,000, held 120,000, left 330,000%'")
    hb = eng._hold_hb["walls"]["C"]
    assert hb["form"] == "a54" and hb["anchor"] == 0.1 and hb["levels"] == [[0.08, 110_000], [0.075, 110_000], [0.07, 110_000]]
    # resting as placed: nothing to write until the re-set
    od, meta = _resting(out)
    assert eng.hold_walls({"mC": _ms(orders=od, meta=meta)}, now + 60) == []
    # the 0.080 level filled: it waits for the re-set (no top-up inside the hour)
    od2, meta2 = od[1:], {o.order_id: meta[o.order_id] for o in od[1:]}
    assert eng.hold_walls({"mC": _ms(orders=od2, meta=meta2)}, now + 120) == []
    # the re-set an hour on: a third of what is left again (291,556: 97,185 a level) - the two resting re-sized, 0.080 placed
    out3 = eng.hold_walls({"mC": _ms(pos=158_444, orders=od2, meta=meta2)}, now + H)
    assert _quotes(out3) == [(0.08, 97_185), (0.075, 97_185), (0.07, 97_185)]
    assert sorted(len(i.cancel_order_ids or []) for i in out3 if i.kind == "quote") == [0, 1, 1]
    c.dump_hold_by = {}


def test_h210_offer_walls_under_the_best_offer_never_at_or_over_it(cfg, tmp_path):
    eng, c, u, now = _setup(cfg, tmp_path)
    c.dump_hold_by = {"C": 450_000}
    c.dump_hold_levels = {"C": "offer"}
    eng._cap_bank, eng._cap_base_hb = 100_000.0, {"bid": 100_000.0}
    ms = _ms()  # (the best offer 0.145)
    assert eng.hold_levels(ms, now) == ("offer", 0.145, [0.14, 0.13, 0.12], "")
    c.dump_hold_offer_offs = [0.0, 0.005, 0.015]
    assert eng.hold_levels(ms, now)[2] == [0.14, 0.14, 0.13]  # (at the offer: one tick under it)
    c.dump_hold_offer_offs = [0.005, 0.015, 0.025]
    out = eng.hold_walls({"mC": ms}, now)
    assert _quotes(out) == [(0.14, 110_000), (0.13, 110_000), (0.12, 110_000)]
    # the offer down to 0.125 before two of them rest: those two wait (never over the offer); 0.120 placed
    od, meta = _resting([i for i in out if i.price == 0.12])
    low = make_state(make_fv(0.12), bids=[(0.10, 10_000)], asks=[(0.125, 10_000)], mid="mC", ex="C", position=120_000,
                     avg_cost=0.13625, orders=od, meta=meta)
    eng._hold_walls_st["C"]["seen"] = set()
    assert eng.hold_walls({"mC": low}, now + 60) == []
    # the offer back at 0.145: the two never placed go up now; 0.120, resting, stays
    assert [p for p, _ in _quotes(eng.hold_walls({"mC": _ms(orders=od, meta=meta)}, now + 120))] == [0.14, 0.13]
    c.dump_hold_by, c.dump_hold_levels = {}, {}


def test_h210a_the_40_line_on_stock_only_and_the_band_cap_stop_the_bids(cfg, tmp_path):
    eng, c, u, now = _setup(cfg, tmp_path)
    c.dump_hold_by = {"C": 450_000}
    c.dump_hold_levels = {"C": "offer"}
    eng._cap_bank, eng._cap_base_hb = 100_000.0, {"bid": 100_000.0}
    c.dump_hold_total_pct = 20.0  # (16,350 of stock under 20,000: the bids at full size - resting bids are not counted)
    out = eng.hold_walls({"mC": _ms()}, now)
    assert _quotes(out) == [(0.14, 110_000), (0.13, 110_000), (0.12, 110_000)]
    od, meta = _resting(out)
    c.dump_hold_total_pct = 15.0  # (16,350 at the 15,000 line: every hold bid stops, its walls cancelled at once)
    out2 = eng.hold_walls({"mC": _ms(orders=od, meta=meta)}, now + 60)
    assert _quotes(out2) == [] and [i.priority for i in out2 if i.kind == "cancel"] == [0]
    assert sorted(x for i in out2 if i.kind == "cancel" for x in i.cancel_order_ids) == ["H0", "H1", "H2"]
    assert eng._hold_stop[1] == {"C": "line"}
    assert eng.store.query("SELECT 1 x FROM events_log WHERE level='WARN' AND msg LIKE 'hold mode: the global line%'")
    c.dump_hold_total_pct, c.dump_hold_cap_pct = 40.0, 15.0  # (the band cap: 16,350 at 15,000 - a stop, not a scale)
    out3 = eng.hold_walls({"mC": _ms(orders=od, meta=meta)}, now + 120)
    assert _quotes(out3) == [] and eng._hold_stop[1] == {"C": "cap"}
    c.dump_hold_cap_pct, c.dump_hold_by, c.dump_hold_levels = 25.0, {}, {}


def test_h210a_the_free_cash_line_shrinks_the_others_first_the_anchor_last_and_restores_at_the_re_set(cfg, tmp_path):
    eng, c, u, now = _setup(cfg, tmp_path, pin=("C", "P"))
    c.dump_hold_by = {"C": 800_000, "D": 300_000}
    c.dump_hold_levels = {"C": "offer", "D": "offer"}
    c.dump_hold_level_qty_by = {"C": 375_000}  # (C the anchor: 375,000 a level at 0.140 / 0.130 / 0.120 = 146,250)
    c.dump_hold_floor_pct = 0.0  # (the free-cash line alone here; the floor has its own case)
    eng._cap_bank, eng._cap_base_hb = 1_000_000.0, {"bid": 1_000_000.0}
    d = make_state(make_fv(0.05), bids=[(0.04, 1_000)], asks=[(0.06, 1_000)], mid="mD", ex="D")  # (100,000 a level: 13,500)
    w1, mw = _tq("PW", "bid", 0.12, 375_000, "P", "catcher:wall-cb0.120")  # (the dump play's wall: 45,000)
    p = make_state(make_fv(0.12), bids=[(0.11, 1_000)], asks=[(0.13, 1_000)], mid="mP", ex="P", orders=[w1], meta={"PW": mw})

    def st(c_=None, d_=None):
        return {"mC": c_ or _ms(), "mD": d_ or d, "mP": p}

    # free cash 195,000 less the dump play's 45,000 = 150,000: the anchor whole (146,250), D shrinks to 3,750 of 13,500
    out = eng.hold_walls(st(), now, cash=195_000.0)
    assert _quotes(out, "C") == [(0.14, 375_000), (0.13, 375_000), (0.12, 375_000)]
    assert _quotes(out, "D") == [(0.055, 27_777), (0.045, 27_777), (0.035, 27_777)]
    fc = eng._hold_hb["fc"]
    assert fc["dump_walls"] == 45_000.0 and fc["line"] == 150_000.0 and fc["binding"] is True and fc["k_anchor"] == 1.0
    assert eng.store.query("SELECT 1 x FROM events_log WHERE level='WARN' AND msg LIKE 'hold walls (210a): the free-cash line "
                           "binds (free cash) - free cash 195,000 less the dump play''s resting walls 45,000 = 150,000%'")
    oc, mc = _resting(out, "C")
    od_, md_ = _resting(out, "D")
    cs = _ms(orders=oc, meta=mc)
    ds = make_state(make_fv(0.05), bids=[(0.04, 1_000)], asks=[(0.06, 1_000)], mid="mD", ex="D", orders=od_, meta=md_)
    # less cash (185,000: the line 140,000 under the anchor's 146,250): D's walls go, the anchor shrinks (x0.9573)
    out2 = eng.hold_walls(st(cs, ds), now + 60, cash=185_000.0)
    assert _quotes(out2, "D") == []
    assert sorted(x for i in out2 if i.kind == "cancel" and i.exchange_id == "D" for x in i.cancel_order_ids) == ["H0", "H1", "H2"]
    assert _quotes(out2, "C") == [(0.14, 358_974), (0.13, 358_974), (0.12, 358_974)]
    # cash back (400,000): not binding - the shrunk sizes stay until the re-set, then they restore
    c2, m2 = _resting(out2, "C")
    assert eng.hold_walls(st(_ms(orders=c2, meta=m2), d), now + 120, cash=400_000.0) == []
    out4 = eng.hold_walls(st(_ms(orders=c2, meta=m2), d), now + H, cash=400_000.0)
    assert _quotes(out4, "C") == [(0.14, 375_000), (0.13, 375_000), (0.12, 375_000)]
    assert _quotes(out4, "D") == [(0.055, 100_000), (0.045, 100_000), (0.035, 100_000)]
    assert eng.store.query("SELECT 1 x FROM events_log WHERE level='INFO' AND msg LIKE 'hold walls (210a): the free-cash line "
                           "is clear%'")
    c.dump_hold_by, c.dump_hold_levels, c.dump_hold_level_qty_by, c.dump_hold_floor_pct = {}, {}, {}, 10.0


def test_h210a_the_cash_floor_keeps_10_of_the_base_after_a_full_fill_of_every_resting_bid(cfg, tmp_path):
    """13:2x item 4 as 13:2x-b reads it: 10% of the smoothed bid base kept after a full fill of every resting bid of the
    free-cash line's set - the hold walls within free cash less the dump play's walls (45,000) less the floor; the others
    shrink first, the anchor last"""
    eng, c, u, now = _setup(cfg, tmp_path, pin=("C", "P"))
    c.dump_hold_by = {"C": 800_000, "D": 300_000}
    c.dump_hold_levels = {"C": "offer", "D": "offer"}
    c.dump_hold_level_qty_by = {"C": 375_000}
    eng._cap_bank, eng._cap_base_hb = 1_000_000.0, {"bid": 990_000.0}  # (the floor 100,000; raw 99,000)
    d = make_state(make_fv(0.05), bids=[(0.04, 1_000)], asks=[(0.06, 1_000)], mid="mD", ex="D")
    w1, mw = _tq("PW", "bid", 0.12, 375_000, "P", "catcher:wall-cb0.120")
    p = make_state(make_fv(0.12), bids=[(0.11, 1_000)], asks=[(0.13, 1_000)], mid="mP", ex="P", orders=[w1], meta={"PW": mw})
    st = {"mC": _ms(), "mD": d, "mP": p}
    # free cash 400,000: the free-cash line 355,000, the floor's 255,000 - both over the 159,750 at full size
    out = eng.hold_walls(st, now, cash=400_000.0)
    assert _quotes(out, "C") == [(0.14, 375_000), (0.13, 375_000), (0.12, 375_000)] and len(_quotes(out, "D")) == 3
    fc = eng._hold_hb["fc"]
    assert fc["floor"] == 100_000.0 and fc["floor_raw"] == 99_000.0 and fc["dump_walls"] == 45_000.0
    assert fc["line_floor"] == 255_000.0 and fc["binding"] is False
    # free cash 250,000: the free-cash line 205,000 is clear, the floor's 105,000 binds - D's walls go, the anchor x0.7179
    eng2, c2, u2, now2 = _setup(cfg, tmp_path / "b", pin=("C", "P"))
    eng2._cap_bank, eng2._cap_base_hb = 1_000_000.0, {"bid": 990_000.0}
    out2 = eng2.hold_walls(st, now2, cash=250_000.0)
    assert _quotes(out2, "D") == [] and _quotes(out2, "C") == [(0.14, 269_230), (0.13, 269_230), (0.12, 269_230)]
    fc2 = eng2._hold_hb["fc"]
    assert fc2["bound"] == "the floor" and fc2["line"] == 105_000.0 and fc2["k_others"] == 0.0
    assert eng2.store.query("SELECT 1 x FROM events_log WHERE level='WARN' AND msg LIKE 'hold walls (210a): the free-cash line "
                            "binds (the floor)%less 10% of the smoothed bid base 1,000,000 (100,000; raw 99,000) = 105,000%'")
    c.dump_hold_by, c.dump_hold_levels, c.dump_hold_level_qty_by = {}, {}, {}


def test_h210_its_target_and_tripwires_stop_its_walls_and_keep_its_stock(cfg, tmp_path):
    eng, c, u, now = _setup(cfg, tmp_path)
    c.dump_hold_by = {"C": 450_000}
    c.dump_hold_levels = {"C": "offer"}
    eng._cap_bank, eng._cap_base_hb = 100_000.0, {"bid": 100_000.0}
    out = eng.hold_walls({"mC": _ms()}, now)
    od, meta = _resting(out)
    # the tripwire: Kalshi 0.05 under half of its first-loop 0.12 - its walls go at once (urgent), its stock kept
    out2 = eng.hold_walls({"mC": _ms(k=0.05, orders=od, meta=meta)}, now + 60)
    assert _quotes(out2) == [] and [i.priority for i in out2 if i.kind == "cancel"] == [0]
    assert eng.dump_exit_levels({"mC": _ms(k=0.05)}, now + 60) == {"C": []}
    c.dump_hold_clear = ["C"]
    eng.hold_walls({"mC": _ms()}, now + 120)
    c.dump_hold_clear = []
    # the rollback, stakes 0: no walls (cancelled, routine), the stock still held (no exits)
    c.dump_hold_by = {"C": 0}
    eng._dump_c = None
    out3 = eng.hold_walls({"mC": _ms(orders=od, meta=meta)}, now + 180)
    assert _quotes(out3) == [] and [i.priority for i in out3 if i.kind == "cancel"] == [3]
    assert eng._hold_stop[1] == {"C": "target"} and eng.dump_exit_levels({"mC": _ms()}, now + 180) == {"C": []}
    # out of dump_hold_by: its walls go (not a hold market now)
    c.dump_hold_by = {}
    eng._dump_c = None
    out4 = eng.hold_walls({"mC": _ms(orders=od, meta=meta)}, now + 240)
    assert sorted(x for i in out4 if i.kind == "cancel" for x in i.cancel_order_ids) == ["H0", "H1", "H2"]
    c.dump_hold_levels = {}


def test_h210a_a_market_named_in_dump_hold_level_qty_by_takes_the_1077_form(cfg, tmp_path):
    """10-12 12:3x (210a, the anchor): 954's walls at 375,000 a level (max_level_qty_by's figure) in place of a third of its
    target left, at full size; its band cap stops them (a stop, not a scale)"""
    eng, c, u, now = _setup(cfg, tmp_path)
    c.dump_hold_by = {"C": 800_000}
    c.dump_hold_levels = {"C": "offer"}
    c.dump_hold_level_qty_by = {"C": 375_000}
    eng._cap_bank, eng._cap_base_hb = 100_000.0, {"bid": 100_000.0}
    assert _quotes(eng.hold_walls({"mC": _ms()}, now)) == [(0.14, 375_000), (0.13, 375_000), (0.12, 375_000)]
    eng2, c2, u2, now2 = _setup(cfg, tmp_path / "b")
    eng2._cap_bank, eng2._cap_base_hb = 60_000.0, {"bid": 60_000.0}  # (its band cap 15,000 under its 16,350 of stock)
    assert _quotes(eng2.hold_walls({"mC": _ms()}, now2)) == [] and eng2._hold_stop[1] == {"C": "cap"}
    c.dump_hold_by, c.dump_hold_levels, c.dump_hold_level_qty_by = {}, {}, {}


def test_h210a_the_dump_plays_walls_count_what_spends_cash_on_a_fill_whatever_its_label(cfg, tmp_path):
    """13:2x-c, the standing rule for the free-cash line and the floor: in the dump play's markets (the dump list, and
    dump_hold_fc_also's 1066) a resting order that spends cash on a fill is in, one that returns cash is out"""
    eng, c, u, now = _setup(cfg, tmp_path, pin=("C", "P"))
    c.dump_hold_by = {"C": 450_000}
    c.dump_hold_fc_also = ["Q"]
    wp, mp = _tq("PW", "bid", 0.12, 375_000, "P", "catcher:wall-cb0.120")  # (in: 45,000)
    xp, mxp = _tq("PX", "ask", 0.15, 10_000, "P", "unwind:fixeda0.150")  # (a sale of the YES held: out)
    lp, mlp = _tq("PL", "bid", 0.01, 1_866, "P", "lottery:b0.010")  # (another label, a buy: in, 18.66)
    p = make_state(make_fv(0.12), bids=[(0.11, 1_000)], asks=[(0.13, 1_000)], mid="mP", ex="P", position=10_000,
                   avg_cost=0.12, orders=[wp, xp, lp], meta={"PW": mp, "PX": mxp, "PL": mlp})
    wq, mwq = _tq("QW", "ask", 0.725, 30_297, "Q", "catcher:wall-ca0.725")  # (the NO entry: in, 30,297 x 0.275)
    xq, mxq = _tq("QX", "bid", 0.605, 811, "Q", "unwind:fixedb0.605")  # (its fixed exit on the 811 NO held: out)
    q = make_state(make_fv(0.70), bids=[(0.60, 1_000)], asks=[(0.75, 1_000)], mid="mQ", ex="Q", position=-811,
                   avg_cost=0.30, orders=[wq, xq], meta={"QW": mwq, "QX": mxq})
    got = eng.hold_fc_dump_walls({"mC": _ms(), "mP": p, "mQ": q}, now)
    assert abs(got - (45_000.0 + 18.66 + 30_297 * 0.275)) < 0.01
    c.dump_hold_fc_also = []
    assert abs(eng.hold_fc_dump_walls({"mC": _ms(), "mP": p, "mQ": q}, now) - 45_018.66) < 0.01  # (Q not named: out)
    c.dump_hold_by = {}
