"""The strategist's orders of 10-05 11:15, item 9 (deploy 176): exits rest through small fills - an exit is re-sized only
when its position changed by 5% or 500 shares, whichever is larger, and a smaller difference goes into a second small
exit order; in the hand-over the stock's exit covers the ladder's young shares until the ladder's own offer rests."""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from sigcup.strategies import unwind
from sigcup.strategies.base import Intent, QuoteMeta

from conftest import make_fv, make_order, make_state
from test_catcher_unwind import _item3, _ladder_engine, _lfill, _tq

NOW = 1_801_000_000.0


def _o(q, px=0.115):
    return SimpleNamespace(quantity=float(q), yes_price=px, order_id=f"o{q}")


def test_d176_fit_a_small_difference_goes_into_a_second_order_and_a_large_one_resizes():
    u = SimpleNamespace(exit_resize_shares=500.0, exit_resize_pct=5.0)
    ok = lambda o: True  # noqa: E731
    main = _o(10_000)
    assert unwind._fit_exit([], 10_000, ok, u, 1) == ([], 10_000, [])  # nothing rests: the exit itself
    assert unwind._fit_exit([main], 10_000, ok, u, 1) == ([main], 0, [])  # as wanted: it stays
    assert unwind._fit_exit([main], 10_200, ok, u, 1) == ([main], 200, [])  # 200 more: a second order of 200
    sec = _o(200)
    assert unwind._fit_exit([main, sec], 10_200, ok, u, 1) == ([main, sec], 0, [])  # both stay
    assert unwind._fit_exit([main, sec], 10_350, ok, u, 1) == ([main], 350, [sec])  # the second is re-sized, not the exit
    assert unwind._fit_exit([main, sec], 10_000, ok, u, 1) == ([main], 0, [sec])  # the difference is gone: so is the second
    assert unwind._fit_exit([main, sec], 10_500, ok, u, 1) == ([], 10_500, [main, sec])  # 500 = 5%: one order again
    assert unwind._fit_exit([main, sec], 9_900, ok, u, 1) == ([], 9_900, [main, sec])  # under the exit's own size: re-sized
    big = _o(100_000)
    assert unwind._fit_exit([big], 103_000, ok, u, 1) == ([big], 3_000, [])  # 5% of 100,000 is the larger line
    assert unwind._fit_exit([big], 105_000, ok, u, 1) == ([], 105_000, [big])
    # an order whose price no longer stands goes with whatever is placed; the largest standing one is the exit
    off = _o(4_000, px=0.2)
    keep, q, gone = unwind._fit_exit([main, off], 10_100, lambda o: o.yes_price < 0.15, u, 1)
    assert keep == [main] and q == 100 and gone == [off]


def test_d176_the_cheap_sides_one_close_rests_through_a_small_fill(cfg):
    _item3(cfg)
    info = {"flow": (0.045, 0.115, 10, 4), "fit": None}

    def state(pos, orders):
        meta = {oid: QuoteMeta(oid, "ask", px, q, 0.026, strategy="unwind:cheap") for oid, px, q in orders}
        return make_state(make_fv(0.026), bids=[(0.02, 5_000)], asks=[(0.06, 5_000)], position=pos, avg_cost=0.045,
                          orders=[make_order(oid, "ask", px, q) for oid, px, q in orders], meta=meta)

    # as it was: 10,000 offered, 79 more bought - the whole exit is pulled and placed again at 10,079
    out = unwind.generate(state(10_079, [("C1", 0.115, 10_000)]), cfg, live=False, cheap=info)
    assert [(i.qty, i.cancel_order_ids) for i in out if i.kind == "quote"] == [(10_079, ["C1"])]
    cfg.unwind.exit_resize_shares, cfg.unwind.exit_resize_pct = 500.0, 5.0
    out = unwind.generate(state(10_079, [("C1", 0.115, 10_000)]), cfg, live=False, cheap=info)
    q = [i for i in out if i.kind == "quote"]
    assert [(i.strategy, i.price, i.qty, i.cancel_order_ids) for i in q] == [("unwind:cheap", pytest.approx(0.115), 79, [])]
    assert not [i for i in out if i.kind == "cancel"]  # the 10,000 rest where they are
    # both rest: nothing to do; another 100 shares: the second order becomes 179, the exit is untouched
    assert unwind.generate(state(10_079, [("C1", 0.115, 10_000), ("C2", 0.115, 79)]), cfg, live=False, cheap=info) == []
    out = unwind.generate(state(10_179, [("C1", 0.115, 10_000), ("C2", 0.115, 79)]), cfg, live=False, cheap=info)
    assert [(i.qty, i.cancel_order_ids) for i in out if i.kind == "quote"] == [(179, ["C2"])]
    # 600 more than the exit (over 500 and 5%): one order for all of it
    out = unwind.generate(state(10_600, [("C1", 0.115, 10_000), ("C2", 0.115, 79)]), cfg, live=False, cheap=info)
    q = [i for i in out if i.kind == "quote"]
    assert [i.qty for i in q] == [10_600] and sorted(q[0].cancel_order_ids) == ["C1", "C2"]
    # the exit's own partial fill needs nothing: 4,000 of it sold, 6,000 held, 6,000 resting
    assert unwind.generate(state(6_000, [("C1", 0.115, 6_000)]), cfg, live=False, cheap=info) == []
    # stock sold by another close: the second order gives way first, then the exit is cut (never past the stock)
    out = unwind.generate(state(10_040, [("C1", 0.115, 10_000), ("C2", 0.115, 79)]), cfg, live=False, cheap=info)
    assert [(i.qty, i.cancel_order_ids) for i in out if i.kind == "quote"] == [(40, ["C2"])]
    out = unwind.generate(state(9_500, [("C1", 0.115, 10_000), ("C2", 0.115, 79)]), cfg, live=False, cheap=info)
    q = [i for i in out if i.kind == "quote"]
    assert [i.qty for i in q] == [9_500] and sorted(q[0].cancel_order_ids) == ["C1", "C2"]
    # an exit whose price no longer stands is replaced whole, as before
    out = unwind.generate(state(10_079, [("C1", 0.30, 10_000)]), cfg, live=False, cheap=info)
    q = [i for i in out if i.kind == "quote"]
    assert [(i.price, i.qty, i.cancel_order_ids) for i in q] == [(pytest.approx(0.115), 10_079, ["C1"])]


def test_d176_a_recovery_parts_exit_rests_when_a_small_lot_ages_into_it(cfg):
    """1000 on 10-05: 118,044 offered at the recovery price; 2,263 young shares turn 3 hours old. As it was the 118,044
    were pulled and placed again as 120,307. Now they rest and 2,263 go beside them."""
    _item3(cfg)
    c = cfg.catcher
    c.cheap_recovery_exits, c.cheap_cost_floor, c.recovery_hold_s = True, False, 3 * 3600.0
    ms = make_state(make_fv(0.03), bids=[(0.02, 50_000)], asks=[(0.20, 50_000)], position=120_307, avg_cost=0.06, ex="Y")
    info = {"flow": (0.02, 0.07), "recover": {"px": 0.075, "p": 0.6, "q_old": 0.0, "q_aged": 120_307.0, "stale": False,
                                               "hold_s": 3 * 3600.0, "now": NOW}}
    o = make_order("R1", "ask", 0.075, 118_044, ex="Y")
    o.created_at = datetime.fromtimestamp(NOW - 3600, timezone.utc).isoformat()
    ms.open_orders = [o]
    ms.quote_meta = {"R1": QuoteMeta("R1", "ask", 0.075, 118_044, 0.03, strategy="unwind:cheap-rec")}
    out = unwind._cheap_exit(ms, cfg, 120_307, info)
    assert [(i.qty, i.cancel_order_ids) for i in out if i.kind == "quote"] == [(120_307, ["R1"])]  # as it was
    cfg.unwind.exit_resize_shares, cfg.unwind.exit_resize_pct = 500.0, 5.0
    out = unwind._cheap_exit(ms, cfg, 120_307, info)
    q = [i for i in out if i.kind == "quote"]
    assert [(i.strategy, i.price, i.qty, i.cancel_order_ids) for i in q] == [("unwind:cheap-rec", pytest.approx(0.075), 2_263, [])]
    assert not [i for i in out if i.kind == "cancel"] and "a second order beside the 118,044 resting" in q[0].reason
    # both resting: nothing; the held price of the first (0.085, an hour old) stands too - the second goes at the price now
    o2 = make_order("R2", "ask", 0.075, 2_263, ex="Y")
    o2.created_at = datetime.fromtimestamp(NOW - 60, timezone.utc).isoformat()
    ms.open_orders = [o, o2]
    ms.quote_meta["R2"] = QuoteMeta("R2", "ask", 0.075, 2_263, 0.03, strategy="unwind:cheap-rec")
    assert unwind._cheap_exit(ms, cfg, 120_307, info) == []
    # a lot of 7,000 ages in (over 5% of the exit): one order for the part again
    info["recover"]["q_aged"] = 127_307.0
    big = make_state(make_fv(0.03), bids=[(0.02, 50_000)], asks=[(0.20, 50_000)], position=127_307, avg_cost=0.06, ex="Y",
                     orders=[o, o2], meta=ms.quote_meta)
    out = unwind._cheap_exit(big, cfg, 127_307, info)
    q = [i for i in out if i.kind == "quote"]
    assert [i.qty for i in q] == [127_307] and sorted(q[0].cancel_order_ids) == ["R1", "R2"]
    # two parts side by side: the young part's small fill goes beside the young part's exit, the aged part is untouched
    info2 = {"flow": (0.02, 0.07), "recover": {"px": 0.075, "p": 0.6, "q_old": 0.0, "q_aged": 118_044.0, "stale": False,
                                                "hold_s": 3 * 3600.0, "now": NOW}}
    oy = make_order("Y1", "ask", 0.07, 2_000, ex="Y")
    two = make_state(make_fv(0.03), bids=[(0.02, 50_000)], asks=[(0.20, 50_000)], position=120_144, avg_cost=0.06, ex="Y",
                     orders=[o, oy], meta={"R1": ms.quote_meta["R1"],
                                           "Y1": QuoteMeta("Y1", "ask", 0.07, 2_000, 0.03, strategy="unwind:cheap")})
    out = unwind._cheap_exit(two, cfg, 120_144, info2)
    assert [(i.strategy, i.qty, i.cancel_order_ids) for i in out if i.kind == "quote"] == [("unwind:cheap", 100, [])]
    assert not [i for i in out if i.kind == "cancel"]


def test_d176_the_stocks_exit_covers_the_ladders_young_shares_until_its_offer_rests(cfg, tmp_path):
    """Engine.plan's reading for the cheap exit: with the hand-over on, only the young shares the ladder's resting offers
    cover are left out of the stock's exit; A3 lets the ladder's new offer rest beside it for the shares in hand-over."""
    _item3(cfg)
    ms = make_state(make_fv(0.05), bids=[(0.04, 5_000)], asks=[(0.09, 5_000)], position=40_000, avg_cost=0.06, ex="A")
    # as it was: 30,000 young shares are the ladder's to offer - the stock's exit is 10,000 whether or not it offers them
    out = unwind.generate(ms, cfg, live=False, cheap={"flow": (0.04, 0.12), "touch_young": 30_000.0})
    assert [i.qty for i in out if i.kind == "quote"] == [10_000]
    # the hand-over: the ladder's offers rest for 12,000 of its 30,000 - Engine.plan passes 12,000, the stock's exit 28,000
    out = unwind.generate(ms, cfg, live=False, cheap={"flow": (0.04, 0.12), "touch_young": 12_000.0})
    assert [i.qty for i in out if i.kind == "quote"] == [28_000]
    # A3 with the hand-over: 28,000 of the stock's exit rest, 12,000 of the ladder's; its new offer of 18,000 is let in
    # this loop (the shares in hand-over), the stock's exit steps back the loop after
    eng = _ladder_engine(cfg, tmp_path)
    o1, m1 = _tq("U1", "ask", 0.12, 28_000, "A", "unwind:cheap")
    o2, m2 = _tq("X1", "ask", 0.09, 12_000, "A", "touch:xa0.090")
    held = make_state(make_fv(0.05), bids=[(0.04, 5_000)], asks=[(0.09, 5_000)], position=40_000, avg_cost=0.06, ex="A",
                      mid="mA", orders=[o1, o2], meta={"U1": m1, "X1": m2})
    new = Intent(strategy="touch:xa0.085", market_id="mA", exchange_id="A", kind="quote", side="ask", price=0.085, qty=18_000)
    out = eng.cap_resting_sells([new], {"mA": held})
    assert not [i for i in out if i.kind == "quote"]  # as it was: no room under the shares held - the offer is held back
    cfg.unwind.exit_handover = True
    eng._handover = {"A": 18_000.0}
    new = Intent(strategy="touch:xa0.085", market_id="mA", exchange_id="A", kind="quote", side="ask", price=0.085, qty=18_000)
    out = eng.cap_resting_sells([new], {"mA": held})
    assert [(i.strategy, i.qty) for i in out if i.kind == "quote"] == [("touch:xa0.085", 18_000)]
    assert not [i for i in out if i.kind == "cancel"]
    # only the shares in hand-over: an offer of 25,000 is cut to what they and the room allow
    new = Intent(strategy="touch:xa0.085", market_id="mA", exchange_id="A", kind="quote", side="ask", price=0.085, qty=25_000)
    out = eng.cap_resting_sells([new], {"mA": held})
    assert [i.qty for i in out if i.kind == "quote"] == [18_000]
    # another close is not let in by it
    eng._handover = {"A": 18_000.0}
    aged = Intent(strategy="unwind:aged", market_id="mA", exchange_id="A", kind="quote", side="ask", price=0.2, qty=5_000)
    assert not [i for i in eng.cap_resting_sells([aged], {"mA": held}) if i.kind == "quote"]


def test_d176_plan_leaves_out_of_the_stocks_exit_only_what_the_ladders_offers_cover(cfg, tmp_path):
    """Engine.plan end to end on one market: 20,000 young ladder shares, the ladder's offers resting for 233 of them
    (945 on 10-05). As it was the stock's exit left all 20,000 to the ladder; with the hand-over it covers the 19,767
    the ladder does not offer."""
    cfg.unwind.enabled = True
    eng = _ladder_engine(cfg, tmp_path)
    c = cfg.catcher
    _item3(cfg)
    c.touch_on, c.touch_ladder = True, True
    eng.touch_list = lambda states, n: {"A": "bid"}
    eng.cheap_reach = lambda ms, now: (0.04, 0.12, 10, 4)
    eng.wall_fit = lambda: {}
    eng.recent_sweeps = lambda now: (set(), set())
    _lfill(eng, "A", NOW - 600, "buy", 0.06, 20_000, "touch:eb0.060")
    rem, meta = [], {}
    for oid, px, q in (("X1", 0.065, 1), ("X2", 0.07, 1), ("X3", 0.075, 30), ("X4", 0.08, 201)):
        o, m = _tq(oid, "ask", px, q, "A", f"touch:xa{px:.3f}")
        rem.append(o)
        meta[oid] = m

    def run():
        eng._ladder_book_c = eng._touch_stock_loop = None
        a = make_state(make_fv(0.05), bids=[(0.06, 1_000)], asks=[(0.065, 1_000)], mid="mA", ex="A", position=20_000,
                       avg_cost=0.06, orders=list(rem), meta=dict(meta))
        a.race_key = "rA"
        out = eng.plan({"mA": a}, 100_000.0, 50_000.0, NOW, False)
        return sum(i.qty for i in out if i.kind == "quote" and i.side == "ask" and i.strategy.startswith("unwind"))

    assert run() == 0  # as it was: every share is the ladder's to offer, and it offers 233
    cfg.unwind.exit_handover = True
    assert run() == 19_767 and eng._handover == {"A": 19_767.0}
    # with 171b's top-up the ladder places its own offers for those shares in this loop: the stock's exit does not
    # stand in for them (nothing placed to be pulled a loop later, no overlap), and A3 has nothing to allow
    c.touch_exit_topup = 500.0
    eng._ladder_book_c = eng._touch_stock_loop = None
    a = make_state(make_fv(0.05), bids=[(0.06, 1_000)], asks=[(0.065, 1_000)], mid="mA", ex="A", position=20_000,
                   avg_cost=0.06, orders=list(rem), meta=dict(meta))
    a.race_key = "rA"
    out = eng.plan({"mA": a}, 100_000.0, 50_000.0, NOW, False)
    asks = {"touch:x": 0, "unwind": 0}
    for i in out:
        if i.kind == "quote" and i.side == "ask" and i.strategy.startswith(("touch:x", "unwind")):
            asks["touch:x" if i.strategy.startswith("touch:x") else "unwind"] += i.qty
    assert asks == {"touch:x": 19_767, "unwind": 0} and eng._handover == {}
    # the ladder cannot offer them (the book is under its cost + one tick): the stock's exit stands in for all of them
    eng.store.execute("UPDATE fill_edges SET price=0.09")
    eng._ladder_book_c = eng._touch_stock_loop = None
    b = make_state(make_fv(0.05), bids=[(0.06, 1_000)], asks=[(0.065, 1_000)], mid="mA", ex="A", position=20_000,
                   avg_cost=0.09, orders=[], meta={})
    b.race_key = "rA"
    out = eng.plan({"mA": b}, 100_000.0, 50_000.0, NOW + 60, False)
    assert sum(i.qty for i in out if i.kind == "quote" and i.side == "ask" and i.strategy.startswith("unwind")) == 20_000
    assert not [i for i in out if i.kind == "quote" and i.strategy.startswith("touch:x")]
