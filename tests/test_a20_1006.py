"""The strategist's orders of 10-06 14:2x, item A20 (the 186 piece): the engine records, per cheap-side bid it sizes, what
cut it - the race cap, a per-market cap, the total cap or free cash - with the amounts (Engine._bid_cuts, heartbeat
bid_cuts); the cash reserve (B1) then holds only bids that free cash cut, and never a side's last resting bid."""
from conftest import make_fv, make_state

NOW = 1_801_000_000.0


def _race(cfg, tmp_path, cash=500_000.0):
    """test_late_1004's race: 15,000 of NO held in D1; a NO bid there and a YES bid in R1 (8,000 each wanted, the race's
    cap 25,000); C in another race"""
    from test_catcher_unwind import _m1_engine

    eng, states, now = _m1_engine(cfg, tmp_path, cash)
    states.pop("mA")
    states.pop("mN")
    eng._fv_split = None
    c = cfg.catcher
    c.under_fv_cap_pct, c.cheap_first, c.cheap_bid_market_pct, c.cheap_market_pct = 0.0, True, 8.0, 30.0
    c.cheap_by_mid, c.cheap_no_first, c.cheap_race_pct = True, True, 25.0
    d1 = make_state(make_fv(0.95), bids=[(0.88, 5_000)], asks=[(0.97, 5_000)], mid="mD1", ex="D1", position=-150_000,
                    avg_cost=0.10)
    r1 = make_state(make_fv(0.05), bids=[(0.03, 5_000)], asks=[(0.12, 5_000)], mid="mR1", ex="R1")
    d1.race_key = r1.race_key = "SEN:XX"
    states["mD1"], states["mR1"] = d1, r1
    reach = {"C": (0.07, 0.15, 6, 6, 0.5, True, 0.5), "D1": (0.85, 0.93, 6, 6, 0.5, True, 0.5),
             "R1": (0.07, 0.15, 6, 6, 0.5, True, 0.5)}
    eng.cheap_reach = lambda ms, n: reach.get(ms.exchange_id)
    return eng, states, now


def _cut(eng, ex):
    rows = [v for k, v in (eng.__dict__.get("_bid_cuts") or {}).items() if k.startswith(ex + "|") and v.get("qty", 0) > 0]
    assert len(rows) == 1, (ex, eng.__dict__.get("_bid_cuts"))
    return rows[0]


def test_a20_each_cheap_side_bid_records_what_cut_it_with_the_amounts(cfg, tmp_path):
    eng, states, now = _race(cfg, tmp_path)
    eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    d1, r1, cx = _cut(eng, "D1"), _cut(eng, "R1"), _cut(eng, "C")
    assert d1["by"] == "a per-market cap" and abs(d1["caps"]["a per-market cap"] - 8_000) <= 1 and abs(d1["cash"] - 8_000) <= 1
    assert r1["by"] == "the race cap" and abs(r1["caps"]["the race cap"] - 2_000) <= 1  # the NO side first took 8,000 of 10,000
    assert abs(r1["cash"] - 2_000) <= 1 and r1["side"] == "bid" and d1["side"] == "ask"
    assert cx["by"] == "a per-market cap" and "the race cap" not in cx["caps"] or cx["caps"]["the race cap"] > 8_000


def test_a20_free_cash_cuts_are_recorded_with_what_was_wanted(cfg, tmp_path):
    eng, states, now = _race(cfg, tmp_path, cash=6_000.0)
    eng._catchers(states, 100_000.0, False, now, cash=6_000.0)
    cuts = eng.__dict__.get("_bid_cuts") or {}
    free = [v for v in cuts.values() if v.get("by") == "free cash"]
    assert free, cuts
    for v in free:
        assert v["wanted"] > v["cash"] + 1 and "free_cash" in v  # wanted more than free cash admitted


def test_a20_the_reserve_holds_only_what_free_cash_cut_and_never_a_sides_last_bid(cfg, tmp_path):
    from test_b_evening_1005 import _q, _reserve_engine
    from test_catcher_unwind import _tq

    eng = _reserve_engine(cfg, tmp_path)
    cfg.catcher.cash_reserve_cut_only = True
    eng._bid_cuts = {"A|catcher:wall-cb0.090": {"by": "the race cap"}, "E|catcher:wall-cb0.050": {"by": "free cash"},
                     "B|catcher:wall-ca0.920": {"by": "free cash"}}
    eng._ladder_cuts = {"L|touch:eb0.060": {"by": "a per-market cap"}}
    on, mn = _tq("N1", "ask", 0.93, 5_000, "F", "catcher:wall-ca0.930")  # a NO bid resting elsewhere: the NO side has one
    f = make_state(make_fv(0.95), bids=[(0.90, 1_000)], asks=[(0.96, 1_000)], mid="mF", ex="F", orders=[on], meta={"N1": mn})
    states = {"mF": f}
    ins = [_q("catcher:wall-cb0.090", "A", "bid", 0.09, 40_000),   # cut by the race cap: placed
           _q("catcher:wall-cb0.050", "E", "bid", 0.05, 30_000),   # cut by free cash: held (A's YES bid goes out)
           _q("catcher:wall-ca0.920", "B", "ask", 0.92, 10_000),   # cut by free cash: held (F's NO bid rests)
           _q("touch:eb0.060", "L", "bid", 0.06, 1_000)]           # the ladder's, a per-market cap: placed
    out = eng.cash_reserve(ins, states, 14_000.0, NOW)              # 14,000 < 15% of 100,000: the reserve in force
    assert sorted(i.strategy for i in out) == ["catcher:wall-cb0.090", "touch:eb0.060"]
    # no NO bid rests anywhere: B's is the NO side's last - it goes though free cash cut it
    f.open_orders, f.quote_meta = [], {}
    out = eng.cash_reserve(ins, states, 14_000.0, NOW + 1)
    assert sorted(i.strategy for i in out) == ["catcher:wall-ca0.920", "catcher:wall-cb0.090", "touch:eb0.060"]
    assert eng._reserve_kept == [("B", "catcher:wall-ca0.920")]
    # off: B1 as built - every new bid of the cheap side and the ladder held
    cfg.catcher.cash_reserve_cut_only = False
    assert eng.cash_reserve(ins, states, 14_000.0, NOW + 2) == []


def test_a20_each_ladder_entry_records_what_cut_it(cfg, tmp_path):
    from test_catcher_unwind import _ladder_engine

    eng = _ladder_engine(cfg, tmp_path)
    c = cfg.catcher
    c.cheap_race_pct = 25.0
    eng.touch_list = lambda states, n: {"A": "bid", "B": "bid"}
    a = make_state(make_fv(0.05), bids=[(0.06, 1_000)], asks=[(0.065, 1_000)], mid="mA", ex="A")
    b = make_state(make_fv(0.05), bids=[(0.06, 1_000)], asks=[(0.065, 1_000)], mid="mB", ex="B")
    a.race_key = b.race_key = "SEN:XX"
    eng._race_cap = {"ts": NOW, "done": True, "cap": 25_000.0, "used": {"SEN:XX": 20_000.0}, "rest": {}, "bids": {},
                     "after": {"SEN:XX": 2_500.0}}
    eng.touch_layer({"mA": a, "mB": b}, 100_000.0, NOW)
    cuts = eng.__dict__.get("_ladder_cuts") or {}
    placed = [v for v in cuts.values() if v["qty"] > 0]
    assert placed and any(v["by"] == "the race cap" for v in cuts.values())  # the race's 2,500 bound the entries
    assert all("free cash" in v["caps"] and "a per-market cap" in v["caps"] for v in cuts.values())
