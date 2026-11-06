"""The strategist's orders of 10-05 21:5x, item A7: the ticket book, mechanism only. Stock in a market of
unwind.ticket_markets keeps one resting exit at the price set there, or none; the generic closes the loop adds later
(liquidation, no-exit and order sales, bank gains, the release) are dropped there and any resting one is cancelled; the
reports read the book from the heartbeat."""
import pytest

from sigcup.strategies.base import Intent

from conftest import make_fv, make_state
from test_catcher_unwind import _tq, engine0


def _eng(cfg, tmp_path):
    eng = engine0(cfg, tmp_path)
    eng._one_order, eng._kalshi_bank = 50_000.0, 100_000.0
    return eng


def test_a7_a_ticket_rests_its_one_exit_and_nothing_else(cfg, tmp_path):
    eng = _eng(cfg, tmp_path)
    cfg.unwind.ticket_markets = {"T1": 0.60}
    ox, mx = _tq("U1", "ask", 0.30, 40_000, "T1", "unwind:cheap-rec")
    ms = make_state(make_fv(0.20), bids=[(0.18, 5_000)], asks=[(0.22, 5_000)], mid="mT1", ex="T1", position=40_000, avg_cost=0.15,
                    orders=[ox], meta={"U1": mx})
    un = [Intent(strategy="unwind:cheap-rec", market_id="mT1", exchange_id="T1", kind="quote", side="ask", price=0.30, qty=40_000)]
    out = eng.fixed_exits({"mT1": ms}, un, {})
    quotes = [(i.strategy, i.side, i.price, i.qty) for i in out if i.kind == "quote"]
    assert quotes == [("unwind:fixeda0.600", "ask", 0.6, 40_000)]  # the whole stock at the ticket's price
    assert [i.cancel_order_ids for i in out if i.kind == "cancel"] == [["U1"]]  # its other close goes
    # none: no exit at all
    cfg.unwind.ticket_markets = {"T1": 0}
    out = eng.fixed_exits({"mT1": ms}, un, {})
    assert not [i for i in out if i.kind == "quote"] and [i.cancel_order_ids for i in out if i.kind == "cancel"] == [["U1"]]


def test_a7_the_later_closes_are_dropped_and_the_plays_own_exits_stay(cfg, tmp_path):
    eng = _eng(cfg, tmp_path)
    cfg.unwind.ticket_markets = {"T1": 0.60}
    ob, mb = _tq("B1", "ask", 0.25, 5_000, "T1", "bank:runnera0.250")
    ms = make_state(make_fv(0.20), bids=[(0.18, 5_000)], asks=[(0.22, 5_000)], mid="mT1", ex="T1", position=40_000, avg_cost=0.15,
                    orders=[ob], meta={"B1": mb})
    ins = [Intent(strategy="unwind:fixeda0.600", market_id="mT1", exchange_id="T1", kind="quote", side="ask", price=0.60, qty=40_000),
           Intent(strategy="unwind:liquidate-noexit", market_id="mT1", exchange_id="T1", kind="take", side="ask", price=0.18, qty=5_000),
           Intent(strategy="bank:gain", market_id="mT1", exchange_id="T1", kind="take", side="ask", price=0.18, qty=5_000),
           Intent(strategy="touch:xa0.230", market_id="mT1", exchange_id="T1", kind="quote", side="ask", price=0.23, qty=1_000),
           Intent(strategy="unwind:liquidate", market_id="mX", exchange_id="X", kind="take", side="ask", price=0.18, qty=5_000)]
    out = eng.ticket_gate(list(ins), {"mT1": ms})
    kept = [(i.exchange_id, i.strategy) for i in out if i.kind != "cancel"]
    assert kept == [("T1", "unwind:fixeda0.600"), ("T1", "touch:xa0.230"), ("X", "unwind:liquidate")]
    assert [i.cancel_order_ids for i in out if i.kind == "cancel"] == [["B1"]]
    cfg.unwind.ticket_markets = {}
    assert eng.ticket_gate(list(ins), {"mT1": ms}) == ins  # off: nothing changes


def test_a7_the_ticket_book_for_the_reports(cfg, tmp_path):
    eng = _eng(cfg, tmp_path)
    cfg.unwind.ticket_markets = {"T1": 0, "T2": 0.90}
    t1 = make_state(make_fv(0.20), bids=[(0.18, 100_000)], asks=[(0.22, 5_000)], mid="mT1", ex="T1", position=40_000, avg_cost=0.15)
    t2 = make_state(make_fv(0.80), bids=[(0.78, 1_000)], asks=[(0.85, 100_000)], mid="mT2", ex="T2", position=-10_000, avg_cost=0.25)
    bk = eng.ticket_book({"mT1": t1, "mT2": t2})
    assert bk["T1"] == {"side": "YES", "shares": 40_000, "cost": pytest.approx(6_000.0), "at_bid": pytest.approx(7_200.0),
                        "at_kalshi": pytest.approx(8_000.0), "payout": 40_000, "exit": None}
    assert bk["T2"]["side"] == "NO" and bk["T2"]["at_kalshi"] == pytest.approx(2_000.0) and bk["T2"]["exit"] == 0.9
    cfg.unwind.ticket_markets = {}
    assert eng.ticket_book({"mT1": t1}) is None
