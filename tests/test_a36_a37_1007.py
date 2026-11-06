"""The strategist's orders of 10-07 12:5x (A36) and 13:0x (A37), for 201, each off by default:
- unwind.dead_cash_step_gate (A36): a dead-cash position steps toward the best bid only while free cash is under 30% of the
  bankroll at bid, or while its value at Kalshi is under its cost; otherwise it rests at cost + 1 tick without stepping
  (dead_cash_step_need_both: both must hold);
- catcher.touch_entry_loss_guard (A37a): a ladder entry whose fill would close another play's stock at a loss is left off
  and logged, as coverage's 8c; at a gain it rests;
- unwind.dead_cash_plays (A37b): round-trip stock in the dead-cash rule's scope by its play's tag."""
import json

from conftest import make_fv, make_state
from test_a25_1006 import _ents, _near_certain
from test_b193_1006 import _setup
from test_b_evening_1005 import NOW, _wlot
from test_catcher_unwind import _ladder_engine, _tq


def _st(ex, position, cost, fv, bids, asks):
    return make_state(make_fv(fv), bids=bids, asks=asks, mid="m" + ex, ex=ex, position=float(position), avg_cost=cost)


def _two():
    """this morning's two: 872 YES 68,405 at 0.4614 (Kalshi 0.465, over its cost), 1000 NO 115,356 at 0.1366 (Kalshi
    0.9465 - the NO at 0.0535, under its cost)"""
    return {"m872": _st("872", 68_405, 0.4614, 0.465, [(0.425, 9_000)], [(0.45, 9_000)]),
            "m1000": _st("1000", -115_356, 0.1366, 0.9465, [(0.915, 9_000)], [(0.92, 9_000)])}


def _gate_engine(cfg, tmp_path, *, both=False):
    eng = _setup(cfg, tmp_path, named=("872", "1000"))
    _wlot(eng, "L1", "872", "YES", 0.4614, 68_405, NOW - 90 * 3600, origin="catcher:wall-rb0.495")
    _wlot(eng, "L2", "1000", "NO", 0.1366, 115_356, NOW - 60 * 3600, origin="catcher:wall-ca0.865")
    u = cfg.unwind
    u.dead_cash_step_gate, u.dead_cash_step_cash_pct, u.dead_cash_step_need_both = True, 30.0, both
    return eng


def test_a36_cash_short_both_step_as_written(cfg, tmp_path):
    eng = _gate_engine(cfg, tmp_path)
    st = _two()
    lv = eng.dead_cash(st, NOW, 152_000.0, {}, cash=35_000.0)  # free cash 23.0% of the bankroll at bid: under 30%
    assert lv == {"872": [[0.47, 10**9]], "1000": [[0.855, 10**9]]}  # cost + 1 tick to start (0.4664 -> 0.470; NO 0.145)
    g = eng._dead_hb["markets"]["872"]["gate"]
    assert g["open"] is True and g["cash_pct"] == 23.0 and g["kalshi"] == 0.465 and g["cost"] == 0.4614
    lv = eng.dead_cash(st, NOW + 2 * 3600 + 1, 152_000.0, {}, cash=35_000.0)  # two hours: both step
    assert lv == {"872": [[0.465, 10**9]], "1000": [[0.86, 10**9]]}


def test_a36_cash_over_the_line_872_holds_1000_steps(cfg, tmp_path):
    eng = _gate_engine(cfg, tmp_path)
    st = _two()
    eng.dead_cash(st, NOW, 152_000.0, {}, cash=50_000.0)  # 32.9%: over the line
    lv = eng.dead_cash(st, NOW + 2 * 3600 + 1, 152_000.0, {}, cash=50_000.0)
    assert lv["872"] == [[0.47, 10**9]]  # Kalshi values it over its cost and cash is not short: it rests at cost + 1 tick
    assert lv["1000"] == [[0.86, 10**9]]  # Kalshi values its NO under its cost: it steps
    assert eng._dead_hb["markets"]["872"]["gate"]["open"] is False and eng._dead_st["mk"]["872"]["steps"] == 0
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'dead cash (193): 872 rests at cost + 1 tick, 0.470%'")
    # cash short again: it steps from there, a full two hours later (the clock runs only while the gate is open)
    t2 = NOW + 2 * 3600 + 60
    assert eng.dead_cash(st, t2, 152_000.0, {}, cash=35_000.0)["872"] == [[0.47, 10**9]]
    assert eng.dead_cash(st, t2 + 2 * 3600 + 1, 152_000.0, {}, cash=35_000.0)["872"] == [[0.465, 10**9]]


def test_a36_both_needed_872_holds_while_cash_is_short(cfg, tmp_path):
    eng = _gate_engine(cfg, tmp_path, both=True)
    st = _two()
    # a stepped 872 from this morning (9 steps to 0.445) comes back to cost + 1 tick
    eng.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('dead_cash', ?, ?)", (json.dumps({"mk": {
        "872": {"side": "YES", "since": NOW - 30 * 3600, "px0": 0.49, "px": 0.445, "steps": 9, "last_step": NOW - 7_000,
                "cost": 0.48029}}}), NOW))
    eng._dead_st = None
    lv = eng.dead_cash(st, NOW + 300, 152_000.0, {}, cash=35_000.0)
    assert lv["872"] == [[0.47, 10**9]] and eng._dead_st["mk"]["872"]["steps"] == 0
    assert eng.dead_cash(st, NOW + 3 * 3600, 152_000.0, {}, cash=35_000.0)["872"] == [[0.47, 10**9]]  # no step
    # 1000 steps meanwhile: NO 0.145 -> 0.140 -> 0.135 (YES 0.855 -> 0.86 -> 0.865)
    assert eng.dead_cash(st, NOW + 5 * 3600, 152_000.0, {}, cash=35_000.0)["1000"] == [[0.865, 10**9]]


def test_a36_another_plays_stock_aside_uses_the_cost_the_rule_recorded(cfg, tmp_path):
    eng = _gate_engine(cfg, tmp_path, both=True)
    st = _two()
    eng.dead_cash(st, NOW, 152_000.0, {"872": 25_358.0}, cash=35_000.0)  # the mid catcher's 25,358 aside
    eng._dead_st["mk"]["872"]["cost"] = 0.48029  # (the dead-cash lots' own cost, recorded when it took them)
    eng.dead_cash(st, NOW + 60, 152_000.0, {"872": 25_358.0}, cash=35_000.0)
    g = eng._dead_hb["markets"]["872"]["gate"]
    assert g["cost"] == 0.4803 and g["kalshi"] == 0.465 and g["open"] is True  # under that cost at Kalshi: it steps


def test_a36_off_steps_as_before(cfg, tmp_path):
    eng = _gate_engine(cfg, tmp_path)
    cfg.unwind.dead_cash_step_gate = False
    st = _two()
    eng.dead_cash(st, NOW, 152_000.0, {}, cash=50_000.0)
    lv = eng.dead_cash(st, NOW + 2 * 3600 + 1, 152_000.0, {}, cash=50_000.0)
    assert lv["872"] == [[0.465, 10**9]] and eng._dead_hb["markets"]["872"]["gate"] is None


# ---------------------------------------------------------------- A37a: the ladder entry's loss guard
def test_a37_a_ladder_entry_that_would_close_another_plays_stock_at_a_loss_is_left_off(cfg, tmp_path):
    eng = _ladder_engine(cfg, tmp_path)
    cfg.catcher.touch_entry_close_only = True
    now = 1_801_000_000.0
    eng.touch_list = lambda states, n: {"B": "ask"}
    _wlot(eng, "R1", "B", "YES", 0.93, 6_804, now - 30 * 3600, origin="catcher:wall-rb0.930")  # the round trips' YES
    o1, m1 = _tq("E1", "ask", 0.905, 3_000, "B", "touch:ea0.905")  # a NO entry resting at 0.905, under that cost
    b = _near_certain(6_804, [o1], {"E1": m1})
    out = eng.touch_layer({"mB": b}, 100_000.0, now)
    assert [(e.price, e.qty) for e in _ents(out)] == [(0.91, 3_804)]  # off: as built (A25 caps it at the shares held)
    assert not [i for i in out if i.kind == "cancel" and "(A37)" in (i.reason or "")]
    cfg.catcher.touch_entry_loss_guard = True
    out = eng.touch_layer({"mB": b}, 100_000.0, now + 1)
    assert _ents(out) == []  # 0.905-0.92 all sell the YES under its 0.93 cost
    assert [i.cancel_order_ids for i in out if i.kind == "cancel" and "(A37)" in (i.reason or "")] == [["E1"]]
    assert eng._ladder_cuts["B|touch:ea0.910"]["by"] == "another play's stock at a loss (A37)"
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'touch ladder (A37): B its NO entries rest only%'")


def test_a37_at_a_gain_it_rests_and_the_ladders_own_stock_is_not_guarded(cfg, tmp_path):
    for origin, cost in (("catcher:wall-rb0.880", 0.88), ("touch:eb0.950", 0.95)):
        eng = _ladder_engine(cfg, tmp_path / origin.replace(":", "_"))
        cfg.catcher.touch_entry_close_only = cfg.catcher.touch_entry_loss_guard = True
        now = 1_801_000_000.0
        eng.touch_list = lambda states, n: {"B": "ask"}
        _wlot(eng, "R1", "B", "YES", cost, 6_804, now - 30 * 3600, origin=origin)
        out = eng.touch_layer({"mB": _near_certain(6_804)}, 100_000.0, now)
        # over another play's 0.88 cost it rests (and counts as that lot's exit); the ladder's own stock: not guarded
        assert [(e.price, e.qty) for e in _ents(out)] == [(0.905, 6_804)], origin


# ---------------------------------------------------------------- A37b: round-trip stock in the rule by its play's tag
def test_a37_round_trip_stock_joins_the_rule_by_its_tag(cfg, tmp_path):
    eng = _setup(cfg, tmp_path, named=(), auto=True)
    _wlot(eng, "R1", "1044", "YES", 0.84, 17_645, NOW - 20 * 3600, origin="catcher:wall-rb0.840")  # 20 h: not the 24 h test
    _wlot(eng, "R2", "1044", "YES", 0.81, 1_018, NOW - 11 * 3600, origin="catcher:wall-rb0.810")
    _wlot(eng, "C1", "1046", "YES", 0.60, 5_000, NOW - 20 * 3600, origin="catcher:wall-cb0.600")  # another play: not listed
    st = {"m1044": _st("1044", 18_663, 0.8384, 0.86, [(0.80, 5_000)], [(0.81, 5_000)]),
          "m1046": _st("1046", 5_000, 0.60, 0.62, [(0.58, 5_000)], [(0.61, 5_000)])}
    assert eng.dead_cash(st, NOW, 150_000.0, {}) == {}  # off: neither is 24 h old
    cfg.unwind.dead_cash_plays = ["catcher:wall-r"]
    lv = eng.dead_cash(st, NOW + 60, 150_000.0, {})
    assert lv == {"1044": [[0.845, 10**9]]}  # cost 0.8384 + 1 tick: the 0.845 the strategist named
    assert eng._dead_hb["markets"]["1044"]["by_tag"] == "catcher:wall-r"
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE "
                           "'dead cash (193): 1044 18,663 YES%by its play''s tag catcher:wall-r (A37)%'")
    # the stock gone: it leaves after its ten minutes, and nothing names it any more
    flat = {"m1044": _st("1044", 0, 0.8384, 0.86, [(0.80, 5_000)], [(0.81, 5_000)]),
            "m1046": st["m1046"]}
    eng.store.execute("UPDATE lot_ledger SET gone_at=?, q_now=0 WHERE exchange_id='1044'", (NOW + 100,))
    eng.dead_cash(flat, NOW + 200, 150_000.0, {})
    assert eng.dead_cash(flat, NOW + 900, 150_000.0, {}) == {} and "1044" not in eng._dead_st["mk"]
