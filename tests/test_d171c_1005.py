"""The strategist's orders of 10-05 17:2x (deploy 171c): item 5, the cheap side bids only where it has been earning (YES
in the markets whose YES-side lots since 10-04 show a gain, NO off); item 2 option (b), the ladder's score starts at
the clearing; its lots 12+ hours old go on the list of stock with no exit expected and the no-exit rule keeps them."""
import json

import pytest

from sigcup import ledger
from sigcup.strategies.base import Intent

from conftest import make_fv, make_state
from test_catcher_unwind import _ladder_engine, _lfill, _m4_engine, _tq


def _q(strat, ex, side, px):
    return Intent(strategy=strat, market_id="m" + ex, exchange_id=ex, kind="quote", side=side, price=px, qty=1_000)


def test_d171c_the_cheap_side_bids_only_where_it_has_been_earning(cfg, tmp_path):
    eng, now = _m4_engine(cfg, tmp_path)
    c = cfg.catcher
    o1, m1 = _tq("B1", "bid", 0.10, 5_000, "A", "catcher:wall-cb0.100")  # an allowed market's YES bid
    o2, m2 = _tq("B2", "bid", 0.10, 5_000, "B", "catcher:wall-cb0.100")  # B is not on the list
    o3, m3 = _tq("B3", "ask", 0.92, 5_000, "B", "catcher:wall-ca0.920")  # the NO side
    o4, m4 = _tq("B4", "ask", 0.15, 5_000, "B", "unwind:cheap")  # the stock's exit
    o5, m5 = _tq("B5", "bid", 0.015, 9_000, "B", "floor:b0.015")  # the floor's bids are left as they are
    a = make_state(make_fv(0.10), bids=[(0.09, 1_000)], asks=[(0.11, 1_000)], mid="mA", ex="A", orders=[o1], meta={"B1": m1})
    b = make_state(make_fv(0.10), bids=[(0.09, 1_000)], asks=[(0.11, 1_000)], mid="mB", ex="B", position=5_000, avg_cost=0.10,
                   orders=[o2, o3, o4, o5], meta={"B2": m2, "B3": m3, "B4": m4, "B5": m5})
    states = {"mA": a, "mB": b}
    intents = [_q("catcher:wall-cb0.095", "A", "bid", 0.095), _q("catcher:wall-cb0.095", "B", "bid", 0.095),
               _q("catcher:wall-ca0.930", "B", "ask", 0.93), _q("unwind:cheap", "B", "ask", 0.15),
               _q("catcher:wall-ra0.200", "B", "ask", 0.20)]
    assert eng.cheap_gate(list(intents), states, now) == intents  # both switches off: as before
    c.cheap_yes_gain, c.cheap_yes_markets, c.cheap_no_off = True, ["A"], True
    out = eng.cheap_gate(list(intents), states, now)
    kept = sorted((i.exchange_id, i.strategy) for i in out if i.kind == "quote")
    # A's YES bid, B's exit and B's round trip stay; B's YES bid and its NO bid go
    assert kept == [("A", "catcher:wall-cb0.095"), ("B", "catcher:wall-ra0.200"), ("B", "unwind:cheap")]
    gone = sorted(oid for i in out if i.kind == "cancel" for oid in i.cancel_order_ids)
    assert gone == ["B2", "B3"]  # the resting entries there come off; the exit B4 and the floor's B5 stay
    hb = eng._cheap_gate_hb
    assert hb["dropped"] == {"B": 2} and hb["cancelled"] == 2 and hb["yes_markets"] == ["A"] and hb["from"] == "config"
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'cheap side (10-05 17:2x item 5): YES bids only in A; NO bids off%'")
    # a cancel already in the list is not sent twice
    out2 = eng.cheap_gate(list(intents) + [Intent(strategy="risk:x", market_id="mB", exchange_id="B", kind="cancel",
                                                  cancel_order_ids=["B2"])], states, now)
    assert sorted(oid for i in out2 if i.kind == "cancel" for oid in i.cancel_order_ids) == ["B2", "B3"]
    # the catchers' own levels: no cheap entry in a barred market or side is built (nothing starves for it)
    assert eng._cheap_barred("B", "bid", now) and eng._cheap_barred("A", "ask", now) and not eng._cheap_barred("A", "bid", now)


def test_d171c_the_list_is_the_markets_whose_yes_lots_gained_recomputed_every_six_hours(cfg, tmp_path):
    eng, now = _m4_engine(cfg, tmp_path)
    c = cfg.catcher
    c.cheap_yes_gain, c.cheap_gain_since, c.cheap_yes_markets = True, "2027-01-26T00:00:00Z", ["Z"]
    ledger.ensure(eng.store)

    def lot(lid, ex, q0, qn, gone, origin="catcher:wall-cb0.100", side="YES", age_h=3.0):
        eng.store.execute("INSERT INTO lot_ledger(lot_id, exchange_id, side, entry, opened_at, q_first, q_now, first_seen, "
                          "last_seen, gone_at, origin, order_id) VALUES(?, ?, ?, 0.10, ?, ?, ?, ?, ?, ?, ?, '')",
                          (lid, ex, side, now - age_h * 3600, q0, qn, now - age_h * 3600, now, gone, origin))

    def sell(ex, px, q, ago_h):
        n = eng.store.one("SELECT COUNT(*) n FROM fill_edges")["n"]
        eng.store.execute("INSERT INTO fill_edges(fill_id, ts, exchange_id, side, price, qty, rule) VALUES(?, ?, ?, 'sell', ?, ?, "
                          "'unwind:cheap')", (f"s{n}", now - ago_h * 3600, ex, px, q))

    lot("g", "G", 10_000, 0, now - 3600)  # G: 10,000 bought at 0.10, sold at 0.13: +300
    sell("G", 0.13, 10_000, 2.0)
    lot("l", "L", 10_000, 5_000, None)  # L: 5,000 sold at 0.08 (-100), 5,000 held, bid 0.07 for them (-150)
    sell("L", 0.08, 5_000, 2.0)
    lot("old", "O", 10_000, 0, now - 3600, age_h=60.0)  # O: a gain, but bought before the start
    sell("O", 0.20, 10_000, 50.0)
    lot("n", "N", 10_000, 0, now - 3600, side="NO")  # the NO side is not counted
    g_ = make_state(make_fv(0.12), bids=[(0.11, 1_000)], asks=[(0.13, 1_000)], mid="mG", ex="G")
    l_ = make_state(make_fv(0.08), bids=[(0.07, 100_000)], asks=[(0.09, 1_000)], mid="mL", ex="L", position=5_000, avg_cost=0.10)
    states = {"mG": g_, "mL": l_}
    assert eng.cheap_allow(now) == {"Z"}  # before the first list: the configured one
    eng.cheap_allow_refresh(states, now)
    assert eng.cheap_allow(now) == {"G"}
    st = json.loads(eng.store.one("SELECT value FROM kv WHERE key='cheap_allow'")["value"])
    assert st["markets"] == ["G"] and st["figures"]["G"] == [1_000, 300, 0] and st["figures"]["L"] == [1_000, -100, -150]
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'cheap side list (10-05 17:2x item 5): YES bids only in G%'")
    # not recomputed inside six hours (a new gain in L waits), then it is
    sell("L", 0.30, 5_000, 0.5)
    eng.store.execute("UPDATE lot_ledger SET q_now=0, gone_at=? WHERE lot_id='l'", (now - 1200,))
    eng.cheap_allow_refresh(states, now + 3600)
    assert eng.cheap_allow(now + 3600) == {"G"}
    eng.cheap_allow_refresh(states, now + 6 * 3600 + 1)
    assert eng.cheap_allow(now + 6 * 3600 + 1) == {"G", "L"}


def _ladder_with_loss(cfg, tmp_path, now, bid):
    eng = _ladder_engine(cfg, tmp_path)
    c = cfg.catcher
    c.touch_score_floor_pct = 5.0
    _lfill(eng, "A", now - 13 * 3600, "buy", 0.06, 20_000, "touch:eb0.060")
    a = make_state(make_fv(0.05), bids=[(bid, 100_000)], asks=[(0.07, 1_000)], mid="mA", ex="A", position=20_000, avg_cost=0.06)
    return eng, {"mA": a}


def test_d171c_the_ladder_score_starts_at_the_clearing(cfg, tmp_path):
    now = 1_801_000_000.0
    eng, states = _ladder_with_loss(cfg, tmp_path, now, 0.03)  # 20,000 at 0.06 worth 0.03 on its own size: -600
    c = cfg.catcher
    flag = {"bids_off": True, "at": now - 7200, "why": "own-size score -900 under -5% of bankroll (-500)", "score": -900.0}
    eng.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('touch_off', ?, ?)", (json.dumps(flag), now))
    eng._touch_off_st = None
    c.touch_bids_on_at = "2027-01-26T21:00:00Z"  # after the flag, before now
    # option (a) as on 10-05 11:40 (the score kept): cleared, and tripped again at once
    st = eng.touch_score_check(states, now, bank=10_000.0)
    assert st.get("bids_off") is True and st["at"] == now
    # option (b): cleared, the score starts at the clearing - no trip until it falls 5% of bankroll from there
    eng2, states2 = _ladder_with_loss(cfg, tmp_path / "b", now, 0.03)
    eng2.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('touch_off', ?, ?)", (json.dumps(flag), now))
    eng2._touch_off_st = None
    c.touch_score_from_clear = True
    st = eng2.touch_score_check(states2, now, bank=10_000.0)
    assert not st.get("bids_off") and st["score_base"] == pytest.approx(-600.0) and st["score_since"] == pytest.approx(0.0)
    assert eng2.store.query("SELECT 1 x FROM events_log WHERE msg LIKE '%its score starts here (17:2x orders item 2b)%'")
    low = make_state(make_fv(0.05), bids=[(0.01, 100_000)], asks=[(0.07, 1_000)], mid="mA", ex="A", position=20_000, avg_cost=0.06)
    eng2._ladder_book_c = None
    st = eng2.touch_score_check({"mA": low}, now + 301, bank=10_000.0)  # -1,000 in all, -400 since the clearing
    assert not st.get("bids_off") and st["score_since"] == pytest.approx(-400.0)
    none_ = make_state(make_fv(0.05), bids=[], asks=[(0.07, 1_000)], mid="mA", ex="A", position=20_000, avg_cost=0.06)
    eng2._ladder_book_c = None
    st = eng2.touch_score_check({"mA": none_}, now + 602, bank=10_000.0)  # -1,200 in all, -600 since: under -500
    assert st.get("bids_off") is True and "since the clearing" in st["why"]


def test_d171c_the_ladder_lots_12h_old_are_listed_and_the_no_exit_rule_keeps_them(cfg, tmp_path):
    now = 1_801_000_000.0
    eng, states = _ladder_with_loss(cfg, tmp_path, now, 0.03)
    c = cfg.catcher
    _lfill(eng, "A", now - 3600, "buy", 0.05, 5_000, "touch:eb0.050")
    a = make_state(make_fv(0.05), bids=[(0.03, 100_000)], asks=[(0.07, 1_000)], mid="mA", ex="A", position=25_000, avg_cost=0.058)
    assert eng.ladder_old({"mA": a}, now) == {}  # off
    c.touch_old_h = 12.0
    eng._ladder_book_c = None
    old = eng.ladder_old({"mA": a}, now)
    assert old["A"]["shares"] == 20_000 and old["A"]["cost"] == pytest.approx(1_200.0) and old["A"]["side"] == "YES"
    assert old["A"]["at_bid"] == pytest.approx(600.0) and old["A"]["oldest_h"] == pytest.approx(13.0)
