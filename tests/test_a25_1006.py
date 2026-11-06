"""10-06 18:3x orders item A25 (catcher.touch_entry_close_only): a ladder entry on the other side of stock we hold is
capped at the shares held - it closes, never opens the other side (1076, 10-06 17:02-17:34: the ladder's touch:ea0.855
sold the 17,273 YES held and went 3,454 short)."""
from conftest import make_fv, make_state
from sigcup.strategies.base import QuoteMeta
from test_catcher_unwind import _ladder_engine, _tq


def _near_certain(position, orders=(), meta=None):
    """B: mid 0.9025, NO the cheap contract - the ladder's entries are YES offers (NO bids). The book holds our orders
    too (the others': 2,000 at 0.905)."""
    ours = sum(o.quantity for o in orders if abs(o.yes_price - 0.905) < 1e-9 and not o.is_yes_bid)
    return make_state(make_fv(0.95), bids=[(0.90, 1_000)], asks=[(0.905, 2_000 + ours)], mid="mB", ex="B", position=position,
                      avg_cost=0.86 if position > 0 else 0.10, orders=list(orders), meta=meta)


def _ents(out):
    return sorted((i for i in out if i.kind == "quote" and i.strategy.startswith("touch:e")), key=lambda i: i.price)


def test_a25_entries_capped_at_the_yes_held(cfg, tmp_path):
    eng = _ladder_engine(cfg, tmp_path)
    now = 1_801_000_000.0
    eng.touch_list = lambda states, n: {"B": "ask"}
    b = _near_certain(6_804)
    off = _ents(eng.touch_layer({"mB": b}, 100_000.0, now))
    assert len(off) == 4 and off[0].qty == int(1_000 / 0.095 + 1e-6)  # as built: four levels of 10,526, past the 6,804 held
    cfg.catcher.touch_entry_close_only = True
    on = _ents(eng.touch_layer({"mB": b}, 100_000.0, now + 1))
    assert [(i.price, i.qty) for i in on] == [(0.905, 6_804)]  # the touch level takes the shares held; none after it
    cut = eng._ladder_cuts["B|touch:ea0.905"]
    assert cut["by"] == "the shares held on the other side (A25)" and cut["qty"] == 6_804
    # an entry of ours resting on that side counts: 5,000 rest at 0.905, 1,804 more at the next level
    o1, m1 = _tq("E1", "ask", 0.905, 5_000, "B", "touch:ea0.905")
    b2 = _near_certain(6_804, [o1], {"E1": m1})
    on = _ents(eng.touch_layer({"mB": b2}, 100_000.0, now + 2))
    assert [(i.price, i.qty) for i in on] == [(0.91, 1_804)]


def test_a25_flat_or_holding_the_entries_side_as_before(cfg, tmp_path):
    eng = _ladder_engine(cfg, tmp_path)
    cfg.catcher.touch_entry_close_only = True
    now = 1_801_000_000.0
    eng.touch_list = lambda states, n: {"B": "ask"}
    for pos in (0, -3_454):  # flat, or NO held (the entries' own contract)
        on = _ents(eng.touch_layer({"mB": _near_certain(pos)}, 100_000.0, now))
        assert len(on) == 4 and on[0].qty == int(1_000 / 0.095 + 1e-6)
        now += 1


def test_a25_a3_counts_the_entries_with_the_stocks_closes(cfg, tmp_path):
    """The dead-cash rule's offer rests for the 6,804 held: the ladder's new entry has no room left and goes; a resting
    entry past the shares held is cancelled (the least important close)."""
    eng = _ladder_engine(cfg, tmp_path)
    now = 1_801_000_000.0
    eng.touch_list = lambda states, n: {"B": "ask"}
    fx = _tq("F1", "ask", 0.915, 6_804, "B", "unwind:fixeda0.915")
    b = _near_certain(6_804, [fx[0]], {"F1": fx[1]})
    out = eng.touch_layer({"mB": b}, 100_000.0, now)
    assert sum(i.qty for i in eng.cap_resting_sells(out, {"mB": b}) if i.kind == "quote") == sum(i.qty for i in _ents(out))
    cfg.catcher.touch_entry_close_only = True  # (the ladder's own cap: A3 still leaves the entries)
    out = eng.touch_layer({"mB": b}, 100_000.0, now + 1)
    assert [(i.price, i.qty) for i in _ents(out)] == [(0.905, 6_804)]  # the ladder alone: the shares held
    assert sum(i.qty for i in eng.cap_resting_sells(out, {"mB": b}) if i.kind == "quote") == 6_804
    cfg.catcher.touch_entry_in_a3 = True  # (the strict form: they are closes for A3 too)
    kept = eng.cap_resting_sells(out, {"mB": b})
    assert not [i for i in kept if i.kind == "quote"]  # with the stock's exit resting for all of them: none
    # a resting entry of 10,258 past the 6,804 held, no other close: A3 cancels it
    o1, m1 = _tq("E1", "ask", 0.905, 10_258, "B", "touch:ea0.905")
    b2 = _near_certain(6_804, [o1], {"E1": m1})
    kept = eng.cap_resting_sells([], {"mB": b2})  # (touch_entry_in_a3 on)
    assert [(i.strategy, i.cancel_order_ids) for i in kept] == [("risk:a3", ["E1"])]
    cfg.catcher.touch_entry_in_a3 = False
    assert eng.cap_resting_sells([], {"mB": b2}) == []  # as built: an entry is never a close


def test_a25_long_shot_side_mirror(cfg, tmp_path):
    """A long shot (YES the cheap contract): where NO is held the YES entries close it only."""
    eng = _ladder_engine(cfg, tmp_path)
    cfg.catcher.touch_entry_close_only = cfg.catcher.touch_entry_in_a3 = True
    now = 1_801_000_000.0
    eng.touch_list = lambda states, n: {"A": "bid"}
    a = make_state(make_fv(0.05), bids=[(0.06, 1_000)], asks=[(0.065, 1_000)], mid="mA", ex="A", position=-2_500,
                   avg_cost=0.93)
    on = [i for i in eng.touch_layer({"mA": a}, 100_000.0, now) if i.kind == "quote" and i.strategy.startswith("touch:e")]
    assert sum(i.qty for i in on) == 2_500 and len(on) == 1
    a.quote_meta["E9"] = QuoteMeta("E9", "bid", 0.06, 2_500, 0.05, strategy="touch:eb0.060")
    assert all(i.kind != "cancel" for i in eng.cap_resting_sells(on, {"mA": a}))


def test_a25_resting_entries_past_the_shares_held_go_farthest_first(cfg, tmp_path):
    """23:4x (B's 981: 40,583 NO entries resting against 5,952 YES held): the resting entries on the other side past the
    shares held are cancelled, the farthest from the touch first, and a new entry takes only what is left."""
    eng = _ladder_engine(cfg, tmp_path)
    cfg.catcher.touch_entry_close_only = cfg.catcher.touch_entry_trim_resting = True
    now = 1_801_000_000.0
    eng.touch_list = lambda states, n: {"B": "ask"}
    o1, m1 = _tq("E1", "ask", 0.905, 5_000, "B", "touch:ea0.905")
    o2, m2 = _tq("E2", "ask", 0.915, 10_000, "B", "touch:ea0.915")
    b = make_state(make_fv(0.95), bids=[(0.90, 1_000)], asks=[(0.905, 7_000), (0.915, 10_000)], mid="mB", ex="B",
                   position=6_804, avg_cost=0.86, orders=[o1, o2], meta={"E1": m1, "E2": m2})
    out = eng.touch_layer({"mB": b}, 100_000.0, now)
    cx = [i for i in out if i.kind == "cancel" and "(A25)" in (i.reason or "")]
    assert [c_.cancel_order_ids for c_ in cx] == [["E2"]]  # the farthest (0.915) goes; 5,000 at the touch stays
    new = [(i.price, i.qty) for i in out if i.kind == "quote" and i.strategy.startswith("touch:e")]
    assert new == [(0.91, 1_804)]  # the 1,804 left of the 6,804 held
    cfg.catcher.touch_entry_trim_resting = False  # 10-07 A33: as built under 199's switch - nothing cancelled, no new entry
    out = eng.touch_layer({"mB": b}, 100_000.0, now + 1)
    assert not [i for i in out if i.kind == "cancel" and "(A25)" in (i.reason or "")]
    assert not [i for i in out if i.kind == "quote" and i.strategy.startswith("touch:e")]  # (15,000 resting past 6,804)
    cfg.catcher.touch_entry_close_only = False  # off: nothing cancelled for it
    out = eng.touch_layer({"mB": b}, 100_000.0, now + 2)
    assert not [i for i in out if i.kind == "cancel" and "(A25)" in (i.reason or "")]
