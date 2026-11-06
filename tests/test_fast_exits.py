"""10-04 phase 2: the touch ladder's fast exits - on each account read the sniper offers the shares the ladder's entry
orders lost (at most what the position moved) at once, with the engine's exit price rule and guards; the engine leaves
the fresh lots to it and never drops its exits as "past the stock" before the fills feed books them."""
import json

import pytest

from sigcup.sniper import _Account, _Held
from sigcup.strategies.base import QuoteMeta
from sigcup.tournament.models import Book, Level, Order

from test_sniper import make_sniper, make_world


@pytest.fixture
def fx(tmp_path):
    cfg, store, sim, fair, clock, client = make_world(tmp_path / "w")
    c = cfg.catcher
    c.touch_on, c.touch_ladder, c.touch_fast_window_s = True, True, 180.0
    c.touch_inside_ticks, c.touch_ladder_levels, c.touch_level_pct, c.touch_size = 3, 3, 1.0, 30_000
    cfg.sniper.ladder_fast_exits, cfg.sniper.fast_exits_per_min = True, 6
    cfg.risk.race_closes_exempt = True
    sn = make_sniper(cfg, store, client, clock)
    m = sorted((m for m in sn.markets if sn.fvs.get(m.market_id) is not None and sn.fvs[m.market_id].fv is not None),
               key=lambda m: int(m.market_id))[0]
    sn.bankroll = 100_000.0
    return cfg, store, sn, m, clock


def _book(m, now, bids, asks):
    return Book(m.exchange_id, m.market_id, bids=[Level(p, q) for p, q in bids], asks=[Level(p, q) for p, q in asks],
                ts=now, source="rt")


def _acct(now, pos, orders, meta, ex):
    return _Account({ex: (float(pos), 0.10 if pos else None)}, 50_000.0, orders, meta, now, True)


def _order(oid, ex, side, px, q):
    return Order(oid, ex, "yes", "buy" if side == "bid" else "sell", float(q), float(px), True)


def _setup(sn, m, clock, bids=((0.10, 5_000),), asks=((0.15, 5_000),)):
    now = clock()
    sn.books[m.exchange_id] = _Held(_book(m, now, bids, asks), "rt")
    sn._push_at = now
    return now


def test_a_yes_fill_is_offered_at_once_inside_the_spread_then_at_the_best_ask(fx):
    cfg, store, sn, m, clock = fx
    ex = m.exchange_id
    now = _setup(sn, m, clock)
    e = _order("E1", ex, "bid", 0.10, 10_000)
    meta = {"E1": QuoteMeta("E1", "bid", 0.10, 10_000, 0.05, strategy="touch:eb0.100")}
    prev = _acct(now - 15, 0, [e], meta, ex)
    acct = _acct(now, 10_000, [], {}, ex)  # the order is gone and 10,000 YES more are held: filled
    sn.acct = acct
    out = sn.ladder_fast_exits(prev, acct, now)
    got = [(it.strategy, it.side, it.price, it.qty) for it, _ in out]
    # 1% of 100,000 = 1,000 of cash a level: 6,896 at 0.145 (one tick inside 0.15: a 10-tick spread), the rest at 0.15
    assert got == [("touch:xa0.145", "ask", 0.145, 6_896), ("touch:xa0.150", "ask", 0.15, 3_104)]
    assert all(it.sizing["ladder"]["fast"] for it, _ in out)
    # the same read again: these offers count against the shares held (no second offer for the same shares)
    assert sn.ladder_fast_exits(prev, acct, now) == [] and sn.skipped["fast_exit_a3"] == 1


def test_a3_our_resting_closes_and_the_held_shares_cap_it(fx):
    cfg, store, sn, m, clock = fx
    ex = m.exchange_id
    now = _setup(sn, m, clock)
    e = _order("E1", ex, "bid", 0.10, 10_000)
    u = _order("U1", ex, "ask", 0.20, 8_000)  # a cheap-side close resting: 8,000 of the 10,000 held
    meta = {"E1": QuoteMeta("E1", "bid", 0.10, 10_000, 0.05, strategy="touch:eb0.100"),
            "U1": QuoteMeta("U1", "ask", 0.20, 8_000, 0.05, strategy="unwind:cheap")}
    prev = _acct(now - 15, 0, [e, u], meta, ex)
    acct = _acct(now, 10_000, [u], {"U1": meta["U1"]}, ex)
    sn.acct = acct
    out = sn.ladder_fast_exits(prev, acct, now)
    assert sum(it.qty for it, _ in out) == 2_000


def test_no_offer_when_the_position_did_not_move_or_the_ladder_is_off(fx):
    cfg, store, sn, m, clock = fx
    ex = m.exchange_id
    now = _setup(sn, m, clock)
    e = _order("E1", ex, "bid", 0.10, 10_000)
    meta = {"E1": QuoteMeta("E1", "bid", 0.10, 10_000, 0.05, strategy="touch:eb0.100")}
    prev = _acct(now - 15, 0, [e], meta, ex)
    acct = _acct(now, 0, [], {}, ex)  # cancelled by the engine: nothing bought
    sn.acct = acct
    assert sn.ladder_fast_exits(prev, acct, now) == []
    acct = _acct(now, 10_000, [], {}, ex)
    sn.acct = acct
    store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('touch_off', ?, ?)",
                  (json.dumps({"off": True, "why": "tripwire"}), now))
    assert sn.ladder_fast_exits(prev, acct, now) == [] and sn.skipped["fast_exit_ladder_off"] == 1
    store.execute("DELETE FROM kv WHERE key='touch_off'")
    prev_late = _acct(now - 200, 0, [e], meta, ex)  # the last read is older than the hand-off window: the engine's
    assert sn.ladder_fast_exits(prev_late, acct, now) == []


def test_never_crossing_our_own_bids_or_under_cost_plus_a_tick(fx):
    cfg, store, sn, m, clock = fx
    ex = m.exchange_id
    now = _setup(sn, m, clock, bids=((0.13, 5_000),), asks=((0.15, 5_000),))  # 4 ticks: one inside = 0.145
    e = _order("E1", ex, "bid", 0.14, 10_000)  # bought at 0.14: 0.145 is cost + one tick, ok
    b = _order("B1", ex, "bid", 0.145, 1_000)  # ... but a bid of ours rests at 0.145: never crossing it
    meta = {"E1": QuoteMeta("E1", "bid", 0.14, 10_000, 0.05, strategy="touch:eb0.140"),
            "B1": QuoteMeta("B1", "bid", 0.145, 1_000, 0.05, strategy="catcher:wall-cb0.145")}
    prev = _acct(now - 15, 0, [e, b], meta, ex)
    acct = _acct(now, 10_000, [b], {"B1": meta["B1"]}, ex)
    sn.acct = acct
    out = sn.ladder_fast_exits(prev, acct, now)
    assert [it.price for it, _ in out] and min(it.price for it, _ in out) >= 0.15 - 1e-9


def test_a_no_fill_is_offered_as_a_yes_bid(fx):
    cfg, store, sn, m, clock = fx
    ex = m.exchange_id
    now = _setup(sn, m, clock, bids=((0.85, 5_000),), asks=((0.88, 5_000),))  # 6 ticks: one inside = 0.855
    e = _order("E1", ex, "ask", 0.90, 5_000)  # a YES offer at 0.90 = NO bought at 0.10
    meta = {"E1": QuoteMeta("E1", "ask", 0.90, 5_000, 0.95, strategy="touch:ea0.900")}
    prev = _acct(now - 15, 0, [e], meta, ex)
    acct = _acct(now, -5_000, [], {}, ex)
    sn.acct = acct
    out = sn.ladder_fast_exits(prev, acct, now)
    assert [(it.strategy, it.side, it.price, it.qty) for it, _ in out][0][:3] == ("touch:xb0.855", "bid", 0.855)
    assert sum(it.qty for it, _ in out) == 5_000


def test_engine_leaves_fresh_lots_to_the_fast_path_and_keeps_its_exits(cfg, tmp_path):
    """The engine's ladder: no new exits for lots younger than the window; a fast exit (kv touch_fast) whose fill is not
    booked yet is not dropped as past the young stock."""
    from test_catcher_unwind import _ladder_engine, _lfill, _tq
    from conftest import make_fv, make_state

    eng = _ladder_engine(cfg, tmp_path)
    c = cfg.catcher
    c.touch_fast_window_s = 180.0
    cfg.sniper.ladder_fast_exits = True
    now = 1_801_000_000.0
    eng.touch_list = lambda states, n: {"A": "bid"}
    _lfill(eng, "A", now - 60, "buy", 0.04, 10_000, "touch:eb0.040")  # bought a minute ago: fresh
    a = make_state(make_fv(0.04), bids=[(0.04, 1_000)], asks=[(0.06, 1_000)], mid="mA", ex="A", position=10_000, avg_cost=0.04)
    out = eng.touch_layer({"mA": a}, 100_000.0, now)
    assert not [i for i in out if i.kind == "quote" and i.strategy.startswith("touch:x")]  # the fast path's
    # its fast exit rests (the fills feed has not booked a second fill of 5,000 yet): not cancelled as past the stock
    xo, xm = _tq("X1", "ask", 0.055, 15_000, "A", "touch:xa0.055")
    a2 = make_state(make_fv(0.04), bids=[(0.04, 1_000)], asks=[(0.06, 1_000)], mid="mA", ex="A", position=15_000,
                    avg_cost=0.04, orders=[xo], meta={"X1": xm})
    eng.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('touch_fast', ?, ?)",
                      (json.dumps({"X1": now - 30}), now))
    eng._ladder_book_c = None
    out = eng.touch_layer({"mA": a2}, 100_000.0, now + 1)
    assert not [i for i in out if i.kind == "cancel" and "X1" in (i.cancel_order_ids or [])]
    # once the lot is older than the window, the engine offers what no exit covers
    eng._ladder_book_c = None
    a3 = make_state(make_fv(0.04), bids=[(0.04, 1_000)], asks=[(0.06, 1_000)], mid="mA", ex="A", position=10_000, avg_cost=0.04)
    out = eng.touch_layer({"mA": a3}, 100_000.0, now + 300)
    assert [i for i in out if i.kind == "quote" and i.strategy.startswith("touch:x")]


def test_the_new_shares_join_a_price_where_our_exit_already_rests(fx):
    """A ladder exit of ours rests at the inside level for older stock: the fast exit for the new shares stacks there too
    (a second order behind ours), still never past the shares held."""
    cfg, store, sn, m, clock = fx
    ex = m.exchange_id
    now = _setup(sn, m, clock)
    e = _order("E1", ex, "bid", 0.10, 10_000)
    x = _order("X1", ex, "ask", 0.145, 5_000)  # the engine's exit for 5,000 older shares
    meta = {"E1": QuoteMeta("E1", "bid", 0.10, 10_000, 0.05, strategy="touch:eb0.100"),
            "X1": QuoteMeta("X1", "ask", 0.145, 5_000, 0.05, strategy="touch:xa0.145")}
    prev = _acct(now - 15, 5_000, [e, x], meta, ex)
    acct = _acct(now, 15_000, [x], {"X1": meta["X1"]}, ex)
    sn.acct = acct
    out = sn.ladder_fast_exits(prev, acct, now)
    assert out and out[0][0].price == 0.145 and sum(it.qty for it, _ in out) == 10_000
