"""The strategist's 10-10 07:3x item 1 (with the A54 joins): catcher.sl_exclude_dump - the dump list's markets out of the
standing ladder: out of its list at each recompute, and every loop their entries cancelled at once and none placed; their
stock keeps its offers. Off: as before (only a market whose stock has dump exits is left out, at the recompute)."""
from test_a2_1005 import _fill, _sl_engine
from test_a2_1005 import _q as _sq
from test_catcher_unwind import _tq
from test_d175_1005 import NOW, _st


def _run(on, cfg, tmp_path):
    eng = _sl_engine(cfg, tmp_path, listed=["L1", "L2"], centre={"L1": 0.20, "L2": 0.20})
    cfg.catcher.sl_exclude_dump = on
    eng.dump_markets = lambda now: {"L1": {"extra": 1e12, "pinned": True}}  # (L1 joined to the dump list)
    _fill(eng, "L1", NOW - 3_600, "buy", 0.18, 1_000, "sl:eb1@0.180")  # (L1: a lot of the ladder's, its offer at 0.200)
    o, m = _tq("E1", "bid", 0.18, 1_000, "L1", "sl:eb1@0.180")
    states = {"mL1": _st("L1", k=0.20, bids=[(0.17, 5_000)], asks=[(0.23, 5_000)], position=1_000.0, avg_cost=0.18,
                         orders=[o], meta={"E1": m}),
              "mL2": _st("L2", k=0.20, bids=[(0.17, 5_000)], asks=[(0.23, 5_000)])}
    return eng, eng.standing_ladder(states, 100_000.0, 50_000.0, NOW)


def test_slnodump_off_a_dump_list_market_keeps_its_ladder_entries(cfg, tmp_path):
    eng, out = _run(False, cfg, tmp_path)
    assert [i for i in _sq(out, "sl:e") if i.exchange_id == "L1"]  # (its levels as before; 4 new orders a loop, L1 first)
    assert not [i for i in out if i.kind == "cancel" and "E1" in i.cancel_order_ids]


def test_slnodump_on_its_entries_go_at_once_none_placed_its_stock_keeps_its_offer(cfg, tmp_path):
    from sigcup.strategies.base import PRIORITY_URGENT_CANCEL

    eng, out = _run(True, cfg, tmp_path)
    gone = [i for i in out if i.kind == "cancel" and "E1" in i.cancel_order_ids]
    assert len(gone) == 1 and "on the dump list (sl_exclude_dump)" in gone[0].reason
    assert gone[0].priority == PRIORITY_URGENT_CANCEL
    assert not [i for i in _sq(out, "sl:e") if i.exchange_id == "L1"]  # none placed there
    assert [i for i in _sq(out, "sl:e") if i.exchange_id == "L2"]  # the other market as before
    assert [(i.exchange_id, i.side, i.price) for i in _sq(out, "sl:x")] == [("L1", "ask", 0.2)]  # its lot's offer stays
    assert eng._sl_hb["markets"]["L1"]["off"] == "on the dump list"
    # the next recompute leaves it out of the list, with its reason
    st = eng.sl_state()
    st["list"]["at"] = NOW - 10 * 86_400.0
    eng.sl_cash = lambda now: {"L1": (0, 500_000.0), "L2": (0, 400_000.0)}
    eng.sl_bursts = lambda now: {"L1": (9, 500_000.0), "L2": (8, 400_000.0)}
    eng.touch_list = lambda states, now: {}
    states = {"mL1": _st("L1", k=0.20), "mL2": _st("L2", k=0.20)}
    mk, changed = eng.sl_list(states, st, NOW)
    assert changed and set(mk) == {"L2"}
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'standing ladder list%passed over:%the dump list''s%'")
