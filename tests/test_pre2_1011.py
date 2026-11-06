"""The strategist's 10-11 21:1x To S 2a/2b, Monday's 07:30 pre-commits (one-line kits; the code inert until them):
2a catcher.touch_guard_pct - the touch ladder's guard (young stock plus resting entries under this % of the bid base) on
its own, the tripwire unchanged; 0 = touch_trip_total_pct less a point, as before.
2b the standing ladder's list saved under the other form (A47's cash list against A2's bursts list) is recomputed now."""
from test_a47_1008 import _trades
from test_a2_1005 import _sl_engine
from test_d175_1005 import _st
from test_evening_1004 import NOW, _setup


def test_pre2a_the_guard_on_its_own_and_off_as_before(cfg, tmp_path):
    eng, c, states = _setup(cfg, tmp_path)
    eng.touch_layer(states, 100_000.0, NOW)
    assert eng._touch_state["room"] == 6_000.0 and eng._touch_state["guard_pct"] == 6.0  # (off: the 7% trip less a point)
    eng2, c2, states2 = _setup(cfg, tmp_path / "b")
    c2.touch_guard_pct = 3.0
    out = eng2.touch_layer(states2, 100_000.0, NOW)
    hb = eng2._touch_state
    assert hb["room"] == 3_000.0 and hb["guard_pct"] == 3.0 and c2.touch_trip_total_pct == 7.0  # (the tripwire unchanged)
    assert not [i for i in out if i.kind == "quote" and i.strategy.startswith("touch:e")]  # (no new entry over the guard)
    assert [i for i in out if i.kind == "cancel"]  # (the resting entries over it trimmed; no stock cancelled: none held)
    cfg.catcher.touch_guard_pct = 0.0


def test_pre2b_a_list_saved_under_the_other_form_is_recomputed_at_once_and_the_rollback_too(cfg, tmp_path):
    eng = _sl_engine(cfg, tmp_path, centre={"A": 0.20, "B": 0.90, "C": 0.30})
    c = cfg.catcher
    c.sl_markets_n, c.sl_list_cash_lo, c.sl_list_cash_hours = 1, 100_000.0, 24.0
    _trades(eng, [("A", NOW - 3_600, 0.5, 300_000), ("B", NOW - 7_200, 0.9, 120_000), ("C", NOW - 25 * 3_600, 0.5, 500_000)])
    states = {f"m{ex}": _st(ex, k=v) for ex, v in eng._test_centre.items()}
    st = eng.sl_state()
    mk, changed = eng.sl_list(states, st, NOW)
    assert changed and list(mk) == ["A", "B"] and st["list"]["form"] == "cash"  # (A47's cash list)
    # the same config a minute on: the saved list stands
    assert eng.sl_list(states, st, NOW + 60) == (mk, False)
    # 2b's kit (sl_list_cash_lo 0): saved as the cash list, the config's is the bursts list - recomputed at once
    c.sl_list_cash_lo = 0.0
    mk2, changed2 = eng.sl_list(states, st, NOW + 120)
    assert changed2 and list(mk2) == ["C"] and st["list"]["form"] == "bursts"
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'standing ladder list: saved as the cash list, the "
                           "config''s is the bursts list - recomputed now%'")
    # the rollback (202d's 100,000): back at once
    c.sl_list_cash_lo = 100_000.0
    mk3, changed3 = eng.sl_list(states, st, NOW + 180)
    assert changed3 and list(mk3) == ["A", "B"]
    # a list saved before this change (no form): its form read from its entries' cash
    st["list"].pop("form")
    assert eng.sl_list(states, st, NOW + 240)[1] is False
    c.sl_list_cash_lo = 0.0
