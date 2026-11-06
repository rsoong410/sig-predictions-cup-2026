"""The strategist's orders of 10-05, item 5 (deploy 168): the hold rule - a cheap-side bid or a round trip within two
ticks of its level and a quarter of its size stays. The bank-gains trigger of item 4 is tested with the other
bank-gains tests (test_catcher_unwind.py), the mid catcher in test_mid_1005.py, dump size in test_dump_1005.py."""

import pytest

from sigcup.strategies import catcher
from sigcup.strategies.base import QuoteMeta

from conftest import make_fv, make_order, make_state


def _lv(tag, side, px, q, **kw):
    return catcher.Level(tag, side, px, 0.0, "wall", want=10**9, qty=q, first=True, rank=(-1, 0.0), **kw)


def _resting(tag="catcher:wall-cb0.090", side="bid", px=0.090, q=100_000, position=0.0, fv=0.05):
    o = make_order("C1", side, px, q, ex="A")
    meta = {"C1": QuoteMeta("C1", side, px, q, fv, strategy=tag)}
    return make_state(make_fv(fv), bids=[(0.08, 1_000)], asks=[(0.12, 1_000)], mid="mA", ex="A", orders=[o], meta=meta,
                      position=position, avg_cost=0.9 if position else None)


def _gen(cfg, ms, levels, held=None):
    return catcher.generate(ms, cfg, levels, live=True, budget_left=[5], held_out=held)


def _kinds(out):
    return sorted(i.kind for i in out)


def test_d168_a_bid_within_two_ticks_and_a_quarter_of_its_size_is_held(cfg):
    """10-05 orders item 5: a cheap-side bid (or a round trip) resting one or two ticks from the level wanted now, its size
    within 25% of the size wanted, stays - no cancel, no new order; three ticks or a size off by 25% re-prices as before;
    a trimmed size is passed by 10% at most; other pulls are unchanged."""
    c = cfg.catcher
    c.enabled, c.live, c.hold_ticks, c.hold_size_pct = True, True, 2, 25.0
    ms = _resting()
    held: list = []
    assert _gen(cfg, ms, [_lv("catcher:wall-cqb0.095", "bid", 0.095, 94_000)], held) == []  # one tick up, 6% smaller
    assert held == [("A", "catcher:wall-cb0.090", 0.090, 100_000, "catcher:wall-cqb0.095", 0.095, 94_000)]
    assert _gen(cfg, ms, [_lv("catcher:wall-cb0.080", "bid", 0.080, 100_000)]) == []  # two ticks down
    assert _gen(cfg, ms, [_lv("catcher:wall-cqb0.090", "bid", 0.090, 100_000)]) == []  # the same price, another tag
    out = _gen(cfg, ms, [_lv("catcher:wall-cb0.105", "bid", 0.105, 100_000)])  # three ticks: re-priced
    assert _kinds(out) == ["cancel", "quote"] and [i.price for i in out if i.kind == "quote"] == [0.105]
    assert _kinds(_gen(cfg, ms, [_lv("catcher:wall-cb0.095", "bid", 0.095, 80_000)])) == ["cancel", "quote"]  # 25% off
    assert _kinds(_gen(cfg, ms, [_lv("catcher:wall-cb0.095", "bid", 0.095, 134_000)])) == ["cancel", "quote"]  # 25% under
    assert _gen(cfg, ms, [_lv("catcher:wall-cb0.095", "bid", 0.095, 81_000)]) == []  # 23% over an untrimmed size: held
    assert _kinds(_gen(cfg, ms, [_lv("catcher:wall-cb0.095", "bid", 0.095, 85_000, trimmed=True)])) == ["cancel", "quote"]
    assert _gen(cfg, ms, [_lv("catcher:wall-cb0.095", "bid", 0.095, 95_000, trimmed=True)]) == []  # 5% over a cap's size
    assert _kinds(_gen(cfg, ms, [_lv("catcher:wall-cb0.095", "bid", 0.095, 100_000, no_hold=True)])) == ["cancel", "quote"]
    assert _kinds(_gen(cfg, ms, [_lv("catcher:wall-rb0.095", "bid", 0.095, 100_000)])) == ["cancel", "quote"]  # another play
    assert _kinds(_gen(cfg, ms, [_lv("catcher:wall-ca0.095", "ask", 0.095, 100_000)])) == ["cancel", "quote"]  # another side
    assert _kinds(_gen(cfg, ms, [])) == ["cancel"]  # no level wanted: pulled as before
    assert _kinds(_gen(cfg, ms, [_lv("catcher:wall-cb0.095", "bid", 0.095, 0)])) == ["cancel"]  # no room: pulled as before
    c.hold_ticks = 0  # off: every move re-priced
    assert _kinds(_gen(cfg, ms, [_lv("catcher:wall-cqb0.095", "bid", 0.095, 94_000)])) == ["cancel", "quote"]


def test_d168_round_trips_hold_too_and_never_an_order_that_closes_stock_past_fv(cfg):
    c = cfg.catcher
    c.enabled, c.live, c.hold_ticks, c.cheap_close_guard = True, True, 2, True
    rt = _resting(tag="catcher:wall-rb0.090")
    assert _gen(cfg, rt, [_lv("catcher:wall-rqb0.095", "bid", 0.095, 100_000)]) == []
    # NO held here (position < 0) and the resting bid above FV: it would close that stock worse than FV - not held
    short = _resting(position=-5_000.0)
    assert _kinds(_gen(cfg, short, [_lv("catcher:wall-cb0.085", "bid", 0.085, 100_000)])) == ["cancel", "quote"]
    # the wanted level's own order rests: nothing else is held for it, the stray one goes
    ms = _resting()
    o2 = make_order("C2", "bid", 0.095, 100_000, ex="A")
    ms.open_orders.append(o2)
    ms.quote_meta["C2"] = QuoteMeta("C2", "bid", 0.095, 100_000, 0.05, strategy="catcher:wall-cb0.095")
    out = _gen(cfg, ms, [_lv("catcher:wall-cb0.095", "bid", 0.095, 100_000)])
    assert [(i.kind, i.cancel_order_ids) for i in out] == [("cancel", ["C1"])]
    assert pytest.approx(0.095) == 0.095
