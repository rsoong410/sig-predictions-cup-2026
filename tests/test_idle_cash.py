"""10-03 item 5: put idle cash to work - 5a (the markets with 5+ independent rebounds in 48 h: bids 12%, held stock 20%)
and 5c (round trips last: new entries while free cash is above 25% of bankroll, from the cash over that floor, after the
cheap side and the ladder; 5+ pts under FV; 10% of bankroll a race)."""
import json

import pytest

from sigcup.strategies.base import Intent

from conftest import make_fv, make_state
from test_catcher_unwind import _m1_engine, _tq

H = 3600.0


def _tune(eng, now, budget):
    eng.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('tune', ?, ?)",
                      (json.dumps({"budget": budget}), now))
    eng._tune = None


def test_5a_rebounds_one_exit_sweep_confirms_one_entry_sweep(cfg, tmp_path):
    """Dumps (the YES side's entries) each followed within 12 h by its own buy sweep one tick through the formula's exit
    (0.15), prices re-anchored to the FV now; two dumps sharing one buy sweep are one rebound; a buy that reaches the exit
    only after the re-anchoring falls short is not one."""
    eng, states, now = _m1_engine(cfg, tmp_path, 500_000.0)
    c = cfg.catcher
    c.cheap_entry_hours = 12.0
    ms = states["mC"]  # FV 0.05: the YES side is cheap; the formula's exit (its ask) 0.15
    eng.cheap_reach = lambda m, n: (0.07, 0.15, 6, 6, 0.5, True, 0.5)
    fv_then = {now - 1 * H: 0.10}  # the 0.20 buy an hour ago came with FV 0.10: 0.15 re-anchored, not through 0.15
    eng._fv_at = lambda mid, ts: fv_then.get(ts, 0.05)
    sw = [(now - 40 * H, 0.03, 30_000, -1), (now - 39 * H, 0.16, 30_000, 1),
          (now - 30 * H, 0.02, 30_000, -1), (now - 29 * H, 0.17, 30_000, 1),
          (now - 20 * H, 0.03, 30_000, -1), (now - 19.5 * H, 0.16, 30_000, 1),
          (now - 10 * H, 0.03, 30_000, -1), (now - 9 * H, 0.16, 30_000, 1),
          (now - 5 * H, 0.03, 30_000, -1), (now - 4.5 * H, 0.03, 30_000, -1), (now - 4 * H, 0.16, 30_000, 1),
          (now - 2 * H, 0.15, 30_000, 1), (now - 1 * H, 0.20, 30_000, 1)]
    eng.evidence = lambda n: {"C": (7, 6)}
    eng._evidence, eng._ev_sweeps = (now, {"C": (7, 6)}), {"C": sw}
    assert eng.rebounds(ms, now) == 5  # (the formula's own count would give 6: both 5 h and 4.5 h dumps took the 4 h buy)
    assert eng._rebound_both["C"] == (5, 6)
    c.rebound_one_to_one = False  # the formula's own count: both the 5 h and the 4.5 h dumps took the 4 h buy
    eng._rebound_c = {}
    assert eng.rebounds(ms, now) == 6
    c.rebound_one_to_one = True
    eng._rebound_c = {}
    eng._ev_sweeps = {"C": sw[:8]}
    assert eng.rebounds(ms, now) == 4
    eng.evidence = lambda n: None  # no tape: no count
    assert eng.rebounds(ms, now) is None


def test_5a_proven_market_bids_twelve_pct_and_holds_twenty(cfg, tmp_path):
    eng, states, now = _m1_engine(cfg, tmp_path, 500_000.0)
    states.pop("mA")
    states.pop("mN")
    eng._fv_split = None
    c = cfg.catcher
    c.under_fv_cap_pct, c.cheap_first, c.cheap_bid_market_pct, c.cheap_market_pct = 0.0, True, 8.0, 15.0
    c.rebound_min, c.rebound_bid_pct, c.rebound_market_pct = 5, 12.0, 20.0
    states["mC"].position, states["mC"].avg_cost = 150_000, 0.06  # 9,000 at cost
    eng.rebounds = lambda ms, n: 4
    out = eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    q = [i for i in out if i.kind == "quote" and i.exchange_id == "C"]
    assert len(q) == 1 and abs(q[0].qty * 0.07 - 6_000) <= 1  # 15% held cap: 6,000 of room under the 8% bid
    assert eng._cheap_cap["rebounds"]["proven"] == {}
    eng.rebounds = lambda ms, n: 5
    out = eng._catchers(states, 100_000.0, False, now + 1, cash=500_000.0)
    q = [i for i in out if i.kind == "quote" and i.exchange_id == "C"]
    assert len(q) == 1 and abs(q[0].qty * 0.07 - 11_000) <= 1  # 20% held: 11,000 of room under the 12% bid
    assert eng._cheap_cap["rebounds"]["proven"] == {"C": 5}
    states["mC"].position = 0
    out = eng._catchers(states, 100_000.0, False, now + 2, cash=500_000.0)
    q = [i for i in out if i.kind == "quote" and i.exchange_id == "C"]
    assert len(q) == 1 and abs(q[0].qty * 0.07 - 12_000) <= 1  # the 12% bid
    c.evidence_min_sweeps, c.evidence_cap_pct = 5, 5.0  # thin evidence still wins
    eng.evidence = lambda n: {"C": (4, 30)}
    out = eng._catchers(states, 100_000.0, False, now + 3, cash=500_000.0)
    q = [i for i in out if i.kind == "quote" and i.exchange_id == "C"]
    assert len(q) == 1 and abs(q[0].qty * 0.07 - 5_000) <= 1


def _rt(cfg, tmp_path, cash):
    eng, states, now = _m1_engine(cfg, tmp_path, cash)
    states.pop("mA")
    eng._fv_split = None
    c = cfg.catcher
    c.under_fv_cap_pct, c.cheap_first, c.cheap_bid_market_pct, c.cheap_market_pct = 0.0, True, 20.0, 90.0
    c.rt_entries, c.rt_free_cash_pct, c.rt_race_pct, c.rt_min_edge_pts = True, 25.0, 10.0, 0.0
    _tune(eng, now, {"cheap": 100.0, "roundtrip": 0.0})  # the tuning budget gives the round trips nothing
    return eng, states, now


def _q(out, ex):
    return [i for i in out if i.kind == "quote" and i.exchange_id == ex]


def test_5c_round_trips_from_free_cash_over_the_floor_ten_pct_a_race(cfg, tmp_path):
    eng, states, now = _rt(cfg, tmp_path, 500_000.0)
    c = cfg.catcher
    out = eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    q = _q(out, "N")  # N's round trip (YES bid 0.46, FV 0.50): 10% of bankroll for its race, outside the tuning budget
    assert len(q) == 1 and q[0].strategy.startswith("catcher:wall-r") and abs(q[0].qty * 0.46 - 10_000) <= 1
    assert eng._cheap_cap["rt"]["on"] and eng._cheap_cap["rt"]["floor"] == 25_000.0
    states["mN"].position, states["mN"].avg_cost = 10_000, 0.45  # 4,500 of round-trip stock in the race
    out = eng._catchers(states, 100_000.0, False, now + 1, cash=500_000.0)
    assert abs(_q(out, "N")[0].qty * 0.46 - 5_500) <= 1
    states["mN"].position = 0
    # free cash 30,000: 5,000 over the floor
    out = eng._catchers(states, 100_000.0, False, now + 2, cash=30_000.0)
    assert abs(_q(out, "N")[0].qty * 0.46 - 5_000) <= 1
    # at the floor: none; back on only a point over it
    out = eng._catchers(states, 100_000.0, False, now + 3, cash=25_000.0)
    assert not _q(out, "N") and not eng._cheap_cap["rt"]["on"]
    out = eng._catchers(states, 100_000.0, False, now + 4, cash=25_500.0)
    assert not _q(out, "N")
    out = eng._catchers(states, 100_000.0, False, now + 5, cash=26_500.0)
    assert len(_q(out, "N")) == 1
    ev = [r["msg"] for r in eng.store.query("SELECT msg FROM events_log WHERE msg LIKE 'round trips (item 5c)%'")]
    assert len(ev) == 2 and "off" in ev[0] and "on" in ev[1]
    # 5 pts under FV: 0.46 is 4 under 0.50 - no entry
    c.rt_min_edge_pts = 5.0
    out = eng._catchers(states, 100_000.0, False, now + 6, cash=500_000.0)
    assert not _q(out, "N") and _q(out, "C")


def test_5c_round_trips_funded_after_the_cheap_side_and_the_ladder(cfg, tmp_path):
    """The resting budget: the cheap side's bid first, the touch ladder's budget set before the round trips, whose bid
    gets what is left after the ladder's resting entries."""
    eng, states, now = _rt(cfg, tmp_path, 40_000.0)
    c = cfg.catcher
    c.resting_cash_multiple, c.reserve_pct = 1.0, 0.0
    lo, lm = _tq("L1", "bid", 0.04, 400_000, "C", "touch:eb0.040")  # 16,000 of ladder entries resting
    states["mC"].open_orders.append(lo)
    states["mC"].quote_meta["L1"] = lm
    out = eng._catchers(states, 100_000.0, False, now, cash=40_000.0)
    qc, qn = _q(out, "C"), _q(out, "N")
    left = eng._resting_left  # what the ladder may rest: after the cheap side, before the round trips
    assert len(qc) == 1 and len(qn) == 1
    assert 16_000.0 < left < 26_000.0 and abs(qn[0].qty * 0.46 - (left - 16_000.0)) <= 1  # under the race's 10,000
    assert abs(left - (eng._one_order * (1.0 - c.sniper_reserve_pct / 100.0) - qc[0].qty * 0.07)) <= 2


def test_phase3_mid_priced_round_trips_three_pts_and_five_pct_a_market(cfg, tmp_path):
    """10-04 phase 3: in a market priced 0.15-0.85 that neither the cheap side nor the ladder covers (N: mid 0.50), round
    trips enter 3+ pts better than Kalshi (was 5) with their stock + bids <= 5% of bankroll there."""
    eng, states, now = _rt(cfg, tmp_path, 500_000.0)
    c = cfg.catcher
    c.rt_min_edge_pts = 5.0
    out = eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    assert not _q(out, "N")  # 0.46 is 4 pts under 0.50: under the 5
    c.rt_mid_edge_pts, c.rt_mid_market_pct = 3.0, 5.0
    out = eng._catchers(states, 100_000.0, False, now + 1, cash=500_000.0)
    q = _q(out, "N")
    assert len(q) == 1 and abs(q[0].qty * 0.46 - 5_000) <= 1  # 5% of bankroll a market (the race's 10% not reached)
    assert eng._cheap_cap["rt"]["mid"]["markets"] >= 1
    states["mN"].position, states["mN"].avg_cost = 4_000, 0.45  # 1,800 of round-trip stock there
    out = eng._catchers(states, 100_000.0, False, now + 2, cash=500_000.0)
    assert abs(_q(out, "N")[0].qty * 0.46 - 3_200) <= 1


def test_phase3_touch_include_puts_a_named_market_on_the_ladder_list(cfg, tmp_path):
    from test_catcher_unwind import _ladder_engine

    eng = _ladder_engine(cfg, tmp_path)
    c = cfg.catcher
    c.touch_markets, c.touch_sweeper_top = 1, 0
    now = 1_801_000_000.0
    a = make_state(make_fv(0.04), bids=[(0.04, 1_000)], asks=[(0.06, 1_000)], mid="mA", ex="A")
    b = make_state(make_fv(0.05), bids=[(0.05, 1_000)], asks=[(0.07, 1_000)], mid="mB", ex="B")
    m = make_state(make_fv(0.50), bids=[(0.49, 1_000)], asks=[(0.51, 1_000)], mid="mM", ex="M")
    eng._touch_rank = lambda states, n: ({"A": 10.0, "B": 5.0, "M": 50.0}, {})
    assert set(eng.touch_list({"mA": a, "mB": b, "mM": m}, now)) == {"A"}
    c.touch_include = ["B", "M"]  # M is priced 0.50: out of the ladder's bands, never added
    eng._touch_rank_cache = None
    assert set(eng.touch_list({"mA": a, "mB": b, "mM": m}, now)) == {"A", "B"}


def test_t1_cheap_side_ranked_by_return_on_cash_per_hour(cfg):
    """10-04 add-on T1: a penny contract (cost 0.02, 3-pt spread) outranks a 0.10 one (4-pt spread) by return on cash per
    hour; by expected profit per share (the old rank) the 0.10 one led."""
    from sigcup.strategies import catcher

    c = cfg.catcher
    c.cheap_fv, c.cheap_by_mid, c.cheap_min_spread, c.cheap_entry_hours = 0.15, False, 0.03, 12.0
    p = make_state(make_fv(0.02), bids=[(0.01, 1_000)], asks=[(0.06, 1_000)], mid="mP", ex="P")
    q = make_state(make_fv(0.10), bids=[(0.08, 1_000)], asks=[(0.16, 1_000)], mid="mQ", ex="Q")
    rp = (0.02, 0.05, 10, 10, 0.5, True, 0.5, 1.0)
    rq = (0.10, 0.14, 10, 10, 0.5, True, 0.5, 1.0)
    c.cheap_rank_roch = False
    lp, lq = catcher.cheap_open(p, cfg, rp)[0], catcher.cheap_open(q, cfg, rq)[0]
    assert lq.rank < lp.rank and lp.roch is None
    c.cheap_rank_roch = True
    lp, lq = catcher.cheap_open(p, cfg, rp)[0], catcher.cheap_open(q, cfg, rq)[0]
    assert lp.rank < lq.rank  # penny first
    # 0.5 x 0.03 / 0.02 = 75% a round trip over 0.5 x 1 h + 0.5 x 12 h = 6.5 h
    assert abs(lp.roch - 0.75 / 6.5) < 1e-9 and abs(lq.roch - 0.20 / 6.5) < 1e-9


def test_t1_floor_bids_bands_sizes_cancels_and_cap(cfg, tmp_path):
    from sigcup import ledger
    from test_catcher_unwind import _tq

    eng, states, now = _m1_engine(cfg, tmp_path, 500_000.0)
    c = cfg.catcher
    c.floor_on, c.floor_prices, c.floor_bid_pct, c.floor_total_pct, c.floor_per_loop = True, [0.005, 0.015], 0.5, 5.0, 10
    ledger.ensure(eng.store)
    lo = make_state(make_fv(0.05), bids=[(0.04, 1_000)], asks=[(0.06, 1_000)], mid="mL", ex="L")
    hi = make_state(make_fv(0.95), bids=[(0.94, 1_000)], asks=[(0.96, 1_000)], mid="mH", ex="H")
    md = make_state(make_fv(0.50), bids=[(0.49, 1_000)], asks=[(0.51, 1_000)], mid="mM", ex="M")
    st = {"mL": lo, "mH": hi, "mM": md}
    out = eng.floor_bids(st, 100_000.0, now)
    got = sorted((i.exchange_id, i.side, i.price, i.qty) for i in out if i.kind == "quote")
    assert got == [("H", "ask", 0.985, 33_333), ("H", "ask", 0.995, 100_000), ("L", "bid", 0.005, 100_000),
                   ("L", "bid", 0.015, 33_333)]
    assert all(i.priority > 4 and i.ttl_s == 0.0 for i in out)
    # a resting floor bid is kept; one in a market that left its band is cancelled
    o1, m1 = _tq("F1", "bid", 0.015, 33_333, "L", "floor:b0.015")
    o2, m2 = _tq("F2", "bid", 0.015, 33_333, "M", "floor:b0.015")
    lo.open_orders, lo.quote_meta = [o1], {"F1": m1}
    md.open_orders, md.quote_meta = [o2], {"F2": m2}
    out = eng.floor_bids(st, 100_000.0, now + 1)
    assert [i.cancel_order_ids for i in out if i.kind == "cancel"] == [["F2"]]
    assert not [i for i in out if i.kind == "quote" and i.exchange_id == "L" and i.price == 0.015]
    # their stock at 5% less two bids (4,000): every floor bid cancelled, none placed
    eng.store.execute("INSERT INTO lot_ledger(lot_id, exchange_id, side, entry, opened_at, q_first, q_now, first_seen, last_seen, "
                      "gone_at, origin, order_id) VALUES('LF','L','YES',0.015,?,300000,300000,0,0,NULL,'floor:b0.015','x')", (now,))
    out = eng.floor_bids(st, 100_000.0, now + 2)
    assert not [i for i in out if i.kind == "quote"] and [i for i in out if i.kind == "cancel"]
    assert eng._floor_state["stop"]


def test_t2_runner_odd_markets_sell_two_thirds_and_rest_the_last_third(cfg, tmp_path):
    """10-04 add-on T2: odd exchange ids sell two-thirds at the bank-gains trigger and rest the last third at the 90th
    percentile of the rebound reach (2x cost with no data) for 12 h, then it goes back; even ones sell as before."""
    from sigcup import ledger
    from test_catcher_unwind import _tq, engine0

    cfg.unwind.bank_gain_pct, cfg.unwind.bank_markets, cfg.unwind.bank_runner = 25.0, [], True
    eng = engine0(cfg, tmp_path)
    ledger.ensure(eng.store)
    for lid, ex in (("L11", "11"), ("L12", "12")):
        eng.store.execute("INSERT INTO lot_ledger(lot_id, exchange_id, side, entry, opened_at, q_first, q_now, first_seen, "
                          "last_seen, gone_at, origin, order_id) VALUES(?, ?, 'YES', 0.1, 0, 1, 1, 0, 0, NULL, "
                          "'catcher:wall-cb0.100', 'o')", (lid, ex))
    eng.evidence = lambda n: {}
    eng._ev_sweeps = {}
    now = 1_801_000_000.0
    bids = [(0.14, 30_000), (0.13, 40_000), (0.12, 50_000)]
    odd = make_state(make_fv(0.05), bids=bids, asks=[(0.15, 1_000)], mid="m11", ex="11", position=90_000, avg_cost=0.10)
    even = make_state(make_fv(0.05), bids=bids, asks=[(0.15, 1_000)], mid="m12", ex="12", position=90_000, avg_cost=0.10)
    out = eng.bank_gains({"m11": odd, "m12": even}, now)
    t = {i.exchange_id: i for i in out if i.kind == "take"}
    assert t["11"].qty == 60_000 and t["12"].qty == 70_000  # two-thirds of 90,000 vs everything at 0.125+
    r = eng._runner_st()["11"]
    assert r["q"] == 30_000 and r["px"] == pytest.approx(0.20) and "12" not in eng._runner_st()  # 2x cost, no data
    q = [i for i in eng.bank_runners({"m11": odd, "m12": even}, now + 1) if i.kind == "quote"]
    assert len(q) == 1 and q[0].strategy == "bank:runnera0.200" and q[0].qty == 30_000 and q[0].side == "ask"
    assert not [i for i in eng.bank_gains({"m11": odd}, now + 120) if i.exchange_id == "11"]  # its runner holds the third
    ro, rm = _tq("R1", "ask", 0.20, 30_000, "11", "bank:runnera0.200")
    odd.open_orders, odd.quote_meta = [ro], {"R1": rm}
    assert not [i for i in eng.bank_runners({"m11": odd}, now + 2) if i.kind in ("quote", "cancel")]  # resting: kept
    out = eng.bank_runners({"m11": odd}, now + 12 * 3600 + 5)  # 12 h unfilled: back to the normal exit
    assert [i.cancel_order_ids for i in out if i.kind == "cancel"] == [["R1"]] and "11" not in eng._runner_st()
    # A3 counts the runner as a close: with 30,000 held and the runner resting for all of it, a new close finds no room
    odd.position = 30_000
    nq = Intent(strategy="unwind:cheap", market_id="m11", exchange_id="11", kind="quote", side="ask", price=0.16, qty=30_000)
    kept = eng.cap_resting_sells([nq], {"m11": odd})
    assert not [i for i in kept if i.kind == "quote" and i.strategy == "unwind:cheap" and (i.qty or 0) > 0]


def test_t4_busy_windows_pause_round_trips_and_raise_the_bank_gains_trigger(cfg, tmp_path):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    eng, states, now0 = _rt(cfg, tmp_path, 500_000.0)
    c = cfg.catcher
    c.busy_windows, c.busy_preload_min, c.busy_bank_gain_pct = [["11:00", "17:00"]], 30.0, 40.0
    ct = ZoneInfo("America/Chicago")
    at = lambda h, m: datetime(2026, 10, 5, h, m, tzinfo=ct).timestamp()  # noqa: E731
    assert eng.busy_state(at(10, 45)) == ("pre", "11:00-17:00") and eng.busy_state(at(12, 0))[0] == "in"
    assert eng.busy_state(at(17, 30)) == (None, None) and eng.busy_state(at(10, 0)) == (None, None)
    out = eng._catchers(states, 100_000.0, False, at(12, 0), cash=500_000.0)
    assert not _q(out, "N") and _q(out, "C")  # round trips paused, the cheap side stays
    out = eng._catchers(states, 100_000.0, False, at(18, 0), cash=500_000.0)
    assert _q(out, "N")
    # the bank-gains trigger: 25% normally, 40% inside the window (a full size fetching +30%)
    from sigcup import ledger

    cfg.unwind.bank_gain_pct, cfg.unwind.bank_markets = 25.0, ["B1"]
    ledger.ensure(eng.store)
    b = make_state(make_fv(0.05), bids=[(0.14, 30_000), (0.13, 40_000), (0.12, 50_000)], asks=[(0.15, 1_000)], mid="mB",
                   ex="B1", position=100_000, avg_cost=0.10)
    assert not [i for i in eng.bank_gains({"mB": b}, at(12, 0)) if i.kind == "take"]
    assert [i for i in eng.bank_gains({"mB": b}, at(18, 0)) if i.kind == "take"]
    # 10-04 late afternoon item 1: busy_bank_gain_pct 0 = the normal trigger at all hours (the pre-load stays)
    c.busy_bank_gain_pct = 0.0
    eng._bank_at = {}
    assert [i for i in eng.bank_gains({"mB": b}, at(12, 0)) if i.kind == "take"]
    out = eng._catchers(states, 100_000.0, False, at(12, 5), cash=500_000.0)
    assert not _q(out, "N")  # round trips still paused inside the window


def test_t5_no_side_cheap_bids_funded_first(cfg, tmp_path):
    """With free cash for one bid only, the NO side's cheap bid (a YES offer in a near-certain market) is funded first."""
    eng, states, now = _m1_engine(cfg, tmp_path, 5_200.0)
    states.pop("mA")
    states.pop("mN")
    eng._fv_split = None
    c = cfg.catcher
    c.under_fv_cap_pct, c.cheap_first, c.reserve_pct, c.resting_cash_multiple = 0.0, True, 0.0, 1.0
    nm = make_state(make_fv(0.95), bids=[(0.88, 5_000)], asks=[(0.97, 5_000)], mid="mNO", ex="NO1")
    nm.race_key = "rNO"
    states["mNO"] = nm
    reach = {"C": (0.07, 0.15, 6, 6, 0.5, True, 0.5), "NO1": (0.85, 0.93, 6, 6, 0.5, True, 0.5)}
    eng.cheap_reach = lambda ms, n: reach.get(ms.exchange_id)
    c.cheap_no_first = False
    out = eng._catchers(states, 100_000.0, False, now, cash=5_200.0)
    first = {i.exchange_id for i in out if i.kind == "quote"}
    c.cheap_no_first = True
    out = eng._catchers(states, 100_000.0, False, now + 1, cash=5_200.0)
    q = {i.exchange_id: i for i in out if i.kind == "quote"}
    assert "NO1" in q and q["NO1"].side == "ask"
    assert "C" not in q or q["C"].qty * 0.07 < 5_200 - q["NO1"].qty * (1 - q["NO1"].price) + 1
    assert first != set(q) or "NO1" in first
