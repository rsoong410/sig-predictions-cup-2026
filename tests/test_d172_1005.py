"""The strategist's orders of 10-05 11:15, item 5 (deploy 172), the no-exit rule: a bid that lacks cash is first cut to
what free cash admits and left off only under a quarter of its size; the rule sells only at cost or better; a bid that
still cannot be funded stays unfunded and is listed; stock held 24+ hours with no exit expected is never sold by it."""
import pytest

from sigcup import ledger

from conftest import make_fv, make_state
from test_catcher_unwind import _m4_engine
from test_dump_1005 import _cash, _dump_setup


def test_d172_a_bid_that_lacks_cash_is_cut_and_placed_and_starves_nothing(cfg, tmp_path):
    """Two markets each want 8,000. With the first funded, what is left for the second decides: a quarter of its size or
    more and it is placed at that, nothing starves; less and it is left off and is the starved bid."""
    eng, states, now, reach = _dump_setup(cfg, tmp_path, cash=500_000.0, listed=())
    c = cfg.catcher
    c.dump_on = False
    out = eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    full = sorted(round(_cash(out, ex)) for ex in ("C", "R1"))
    assert full == [8_000, 8_000] and eng._cheap_short == 0 and eng._bids_cut == [] and eng._bids_unfunded == []

    def run(cash, frac):
        c.cut_min_frac = frac
        o = eng._catchers(states, 100_000.0, False, now + cash, cash=cash)
        return sorted(round(_cash(o, ex)) for ex in ("C", "R1"))

    # find a cash figure that leaves the second bid between a quarter and the whole of its size
    lo = next(x for x in range(9_000, 20_000, 250) if 2_000 <= run(float(x), 0.0)[0] < 8_000 and run(float(x), 0.0)[1] == 8_000)
    got = run(float(lo), 0.25)
    assert got[1] == 8_000 and 2_000 <= got[0] < 8_000  # placed at what cash admits
    assert eng._cheap_short == 0 and len(eng._bids_cut) == 1 and eng._bids_unfunded == []
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'cheap-side bid cut to what cash admits%'")
    before = run(float(lo), 0.0)  # the rule off: the same cut, but the shortfall starves it (the no-exit rule's need)
    assert before == got and eng._cheap_short > 0
    # under a quarter of its size: left off, and it is the starved bid
    tiny = next(x for x in range(8_000, 16_000, 100) if 0 < run(float(x), 0.0)[0] < 2_000 and run(float(x), 0.0)[1] == 8_000)
    got = run(float(tiny), 0.25)
    assert got == [0, 8_000] and eng._cheap_short > 6_000 and len(eng._bids_unfunded) == 1 and eng._bids_cut == []
    assert eng._cheap_short_first is not None
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'cheap-side bid left unfunded%'")


def test_d172_the_no_exit_rule_sells_only_at_cost_or_better(cfg, tmp_path):
    eng, now = _m4_engine(cfg, tmp_path)
    u = cfg.unwind
    ms = make_state(make_fv(0.40), bids=[(0.39, 3_000), (0.38, 10_000)], asks=[(0.42, 5_000)], position=20_000,
                    avg_cost=0.41, mid="mM", ex="M")  # bought at 0.41: every bid is under cost
    eng._noexit, eng._cheap_short = {"M": ("YES", 20_000.0)}, 5_000.0
    u.noexit_min_cost = True
    assert eng.noexit_sales({"mM": ms}, now) == []  # as closed this morning: 0.39 and 0.38 against 0.41 - no sale now
    ok = make_state(make_fv(0.40), bids=[(0.39, 3_000), (0.38, 10_000)], asks=[(0.42, 5_000)], position=20_000,
                    avg_cost=0.385, mid="mM", ex="M")  # bought at 0.385: the 0.39 bid is at cost or better, 0.38 is not
    out = eng.noexit_sales({"mM": ok}, now)
    assert len(out) == 1 and out[0].price == pytest.approx(0.39) and out[0].qty == 3_000
    # NO held at 0.05 a share, FV 0.96: YES bought back at 0.95 or under is at cost or better (NO sold at 0.05+)
    eng2, now2 = _m4_engine(cfg, tmp_path / "b")
    n = make_state(make_fv(0.96), bids=[(0.94, 5_000)], asks=[(0.95, 4_000), (0.965, 4_000), (0.97, 4_000)],
                   position=-10_000, avg_cost=0.05, mid="mN", ex="N")
    eng2._noexit, eng2._cheap_short = {"N": ("NO", 10_000.0)}, 50_000.0
    out = eng2.noexit_sales({"mN": n}, now2)
    assert len(out) == 1 and out[0].side == "bid" and out[0].price == pytest.approx(0.95) and out[0].qty == 4_000


def test_d172_stock_held_24h_with_no_exit_is_listed_and_never_sold(cfg, tmp_path):
    eng, now = _m4_engine(cfg, tmp_path)
    u = cfg.unwind
    u.noexit_max_age_h = 24.0
    ledger.ensure(eng.store)
    for lid, age_h, q in (("old", 30.0, 12_000), ("young", 2.0, 8_000)):
        eng.store.execute("INSERT INTO lot_ledger(lot_id, exchange_id, side, entry, opened_at, q_first, q_now, first_seen, "
                          "last_seen, gone_at, origin, order_id) VALUES(?, 'M', 'YES', 0.38, ?, ?, ?, ?, ?, NULL, "
                          "'catcher:wall-cb0.380', '')", (lid, now - age_h * 3600, q, q, now - age_h * 3600, now))
    ms = make_state(make_fv(0.40), bids=[(0.39, 30_000)], asks=[(0.42, 5_000)], position=20_000, avg_cost=0.38, mid="mM",
                    ex="M")
    eng._noexit, eng._cheap_short = {"M": ("YES", 20_000.0)}, 50_000.0
    old = eng.noexit_old({"mM": ms}, now)
    assert old["M"]["shares"] == 12_000 and old["M"]["cost"] == pytest.approx(4_560.0) and old["M"]["side"] == "YES"
    assert old["M"]["at_kalshi"] == pytest.approx(4_800.0) and old["M"]["at_bid"] == pytest.approx(4_680.0)
    out = eng.noexit_sales({"mM": ms}, now)
    assert len(out) == 1 and out[0].qty == 8_000  # the young lot only; the 12,000 held 30 hours stay
    u.noexit_max_age_h = 0.0
    eng._noexit_at = {}
    assert eng.noexit_sales({"mM": ms}, now + 100)[0].qty == 20_000  # no age limit: as before


def test_d173_bank_gains_leave_out_the_lots_bought_under_five_cents(cfg, tmp_path):
    """10-05 11:15 orders item 6: a lot bought under 0.05 is outside bank gains - not sold by it, not in its trigger;
    the rest of the position is tested and sold on its own shares and cost."""
    from test_catcher_unwind import _bank_engine

    eng = _bank_engine(cfg, tmp_path)  # bank_gain_pct 25
    u = cfg.unwind
    u.bank_gain_cheap_pct, u.bank_min_entry = 30.0, 0.05
    now = 1_801_000_000.0

    def lot(lid, ex, entry, q, origin="catcher:wall-cb0.040"):
        eng.store.execute("INSERT INTO lot_ledger(lot_id, exchange_id, side, entry, opened_at, q_first, q_now, first_seen, "
                          "last_seen, gone_at, origin, order_id) VALUES(?, ?, 'YES', ?, 0, ?, ?, 0, 0, NULL, ?, 'o')",
                          (lid, ex, entry, q, q, origin))

    # P: one lot of 100,000 bought at 0.04 - the bids pay 0.06 (+50%): the old rule would sell, this one leaves it
    lot("P1", "P", 0.04, 100_000)
    p = make_state(make_fv(0.01), bids=[(0.06, 200_000)], asks=[(0.07, 1_000)], mid="mP", ex="P", position=100_000, avg_cost=0.04)
    assert eng.bank_gains({"mP": p}, now) == [] and eng._bank_low == {"P": 100_000}
    u.bank_min_entry = 0.0
    assert len(eng.bank_gains({"mP": p}, now)) == 1  # the line off: sold, as before
    u.bank_min_entry = 0.05
    # Q: 60,000 at 0.04 and 40,000 at 0.10 (average 0.064). The rule acts on the 40,000 at 0.10 alone: trigger 0.13
    lot("Q1", "Q", 0.04, 60_000)
    lot("Q2", "Q", 0.10, 40_000, "catcher:wall-cb0.100")
    q1 = make_state(make_fv(0.01), bids=[(0.12, 200_000)], asks=[(0.14, 1_000)], mid="mQ", ex="Q", position=100_000,
                    avg_cost=0.064)
    assert eng.bank_gains({"mQ": q1}, now) == []  # 0.12 is +88% on the average, but +20% on the lot the rule may sell
    q2 = make_state(make_fv(0.01), bids=[(0.13, 200_000)], asks=[(0.14, 1_000)], mid="mQ", ex="Q", position=100_000,
                    avg_cost=0.064)
    out = eng.bank_gains({"mQ": q2}, now + 100)
    assert len(out) == 1 and out[0].qty == 40_000 and out[0].price == pytest.approx(0.13)  # +30%: its 40,000 only
    assert eng._bank_low["Q"] == 60_000


def test_d171b_the_ladder_tops_up_an_exit_level_that_holds_a_remnant(cfg, tmp_path):
    """10-05 13:30 (rule C, 945): the ladder's four exit levels each held the remnant of a filled offer (1 to 201 shares)
    and a level with an order of ours was skipped - 15,000 young shares had no offer. With touch_exit_topup the stock
    not offered goes on the levels as second orders, inside each level's size; a small rest still waits."""
    from test_catcher_unwind import _ladder_engine, _lfill, _tq

    eng = _ladder_engine(cfg, tmp_path)
    c = cfg.catcher
    now = 1_801_000_000.0
    eng.touch_list = lambda states, n: {"A": "bid"}
    _lfill(eng, "A", now - 600, "buy", 0.06, 20_000, "touch:eb0.060")
    rem, meta = [], {}
    for oid, px, q in (("X1", 0.065, 1), ("X2", 0.07, 1), ("X3", 0.075, 30), ("X4", 0.08, 201)):
        o, m = _tq(oid, "ask", px, q, "A", f"touch:xa{px:.3f}")
        rem.append(o)
        meta[oid] = m
    a = make_state(make_fv(0.05), bids=[(0.06, 1_000)], asks=[(0.065, 1_000)], mid="mA", ex="A", position=20_000, avg_cost=0.06,
                   orders=rem, meta=meta)

    def exits():
        eng._touch_stock_loop = None
        return sorted(((i.price, i.qty) for i in eng.touch_layer({"mA": a}, 100_000.0, now)
                       if i.kind == "quote" and i.strategy.startswith("touch:x")))

    assert exits() == []  # as it was: every level holds an order of ours - 19,767 shares with no offer
    c.touch_exit_topup = 500.0
    got = exits()
    # 1% of bankroll a level: 15,384 at 0.065 less the 1 resting, then the rest (19,767 - 15,383) at 0.07
    assert got == [(0.065, 15_383), (0.07, 4_384)] and sum(q for _p, q in got) + 233 == 20_000
    # a rest under 500 shares waits (no order for a few shares on a level that holds one)
    big, mb = _tq("X9", "ask", 0.065, 15_383, "A", "touch:xa0.065")
    big2, mb2 = _tq("X8", "ask", 0.07, 4_000, "A", "touch:xa0.070")
    a = make_state(make_fv(0.05), bids=[(0.06, 1_000)], asks=[(0.065, 1_000)], mid="mA", ex="A", position=20_000, avg_cost=0.06,
                   orders=rem + [big, big2], meta={**meta, "X9": mb, "X8": mb2})
    assert exits() == []  # 384 shares are not offered: under the 500 line
