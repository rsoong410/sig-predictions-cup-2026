"""The strategist's 10-10 20:0x item 2: catcher.tl_exclude_dump - the dump list's markets out of the touch ladder: out of
its list every loop (Engine.touch_list, which rule T reads too), their ladder entries cancelled at once (urgent) and none
placed; their ladder stock keeps its exits and leaves through them. Off: as before."""
from sigcup.strategies.base import PRIORITY_URGENT_CANCEL

from conftest import make_fv, make_state
from test_catcher_unwind import _ladder_engine, _lfill, _tq

NOW = 1_801_000_000.0


def _run(on, cfg, tmp_path):
    eng = _ladder_engine(cfg, tmp_path)
    c = cfg.catcher
    c.touch_include = ["D1", "L2"]  # (listed by name: no tape in the test)
    c.tl_exclude_dump = on
    eng.dump_markets = lambda now: {"D1": {"extra": 1e12, "pinned": True}}  # (D1 is on the dump list)
    _lfill(eng, "D1", NOW - 600, "buy", 0.07, 2_000, "touch:eb0.070")  # (its young lot: an exit is owed)
    o, m = _tq("E1", "bid", 0.065, 10_000, "D1", "touch:eb0.065")
    states = {"mD1": make_state(make_fv(0.05), bids=[(0.07, 1_000)], asks=[(0.08, 1_000)], mid="mD1", ex="D1",
                                position=2_000.0, avg_cost=0.07, orders=[o], meta={"E1": m}),
              "mL2": make_state(make_fv(0.05), bids=[(0.07, 1_000)], asks=[(0.08, 1_000)], mid="mL2", ex="L2")}
    return eng, states, eng.touch_layer(states, 100_000.0, NOW)


def _ents(out, ex):
    return [i for i in out if i.kind == "quote" and i.strategy.startswith("touch:e") and i.exchange_id == ex]


def test_tlnodump_off_a_dump_list_market_stays_on_the_list_with_its_entries(cfg, tmp_path):
    eng, states, out = _run(False, cfg, tmp_path)
    assert set(eng.touch_list(states, NOW)) == {"D1", "L2"}
    assert _ents(out, "D1") and _ents(out, "L2")
    assert not [i for i in out if i.kind == "cancel" and "E1" in i.cancel_order_ids]
    assert eng._touch_state["dump_off"] == []


def test_tlnodump_on_its_entries_go_at_once_none_placed_its_stock_keeps_its_exit(cfg, tmp_path):
    eng, states, out = _run(True, cfg, tmp_path)
    assert set(eng.touch_list(states, NOW)) == {"L2"}  # (off the list every loop: rule T reads this)
    gone = [i for i in out if i.kind == "cancel" and "E1" in i.cancel_order_ids]
    assert len(gone) == 1 and "on the dump list (tl_exclude_dump)" in gone[0].reason
    assert gone[0].priority == PRIORITY_URGENT_CANCEL
    assert not _ents(out, "D1") and _ents(out, "L2")
    xs = [(i.exchange_id, i.side, i.price, i.qty) for i in out if i.kind == "quote" and i.strategy.startswith("touch:x")]
    assert xs and all(x[0] == "D1" and x[1] == "ask" for x in xs) and sum(x[3] for x in xs) == 2_000  # its lot's exits
    assert eng._touch_state["dump_off"] == ["D1"]
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'touch ladder: D1 is on the dump list (tl_exclude_dump)%'")
    # the next loop: nothing of its rests, still off the list, nothing placed, the log line not repeated inside 30 min
    states["mD1"].open_orders, states["mD1"].quote_meta = [], {}
    out2 = eng.touch_layer(states, 100_000.0, NOW + 30)
    assert not _ents(out2, "D1") and not [i for i in out2 if i.kind == "cancel"]
    assert len(eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'touch ladder: D1 is on the dump list%'")) == 1
