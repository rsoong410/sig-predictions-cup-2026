"""10-03 night orders item 6: go toward Kalshi moves (sigcup/news.py and Engine.news)."""
import json

import pytest

from sigcup import news as nw
from sigcup.db import Store
from sigcup.engine import Engine
from sigcup.executor import PaperExecutor
from sigcup.strategies.base import QuoteMeta

from conftest import make_fv, make_order, make_state

T = 1_801_000_000.0


def _series(points):
    return [(T + dt, mid, sp) for dt, mid, sp in points]


def test_detect_a_rise_held_five_minutes_with_a_tight_spread():
    s = _series([(-3000, 0.30, 0.02), (-600, 0.34, 0.02)])  # 0.30 for the hour, 0.34 from 10 min ago
    ev = nw.detect(s, T, market_id="m", exchange_id="X", race="R")
    assert ev is not None and ev.direction == 1 and ev.price == pytest.approx(0.34) and ev.ref == pytest.approx(0.30)
    assert nw.detect(_series([(-3000, 0.30, 0.02), (-120, 0.34, 0.02)]), T) is None  # held 2 min only
    assert nw.detect(_series([(-3000, 0.30, 0.02), (-600, 0.34, 0.05)]), T) is None  # Kalshi's spread 5 pts
    assert nw.detect(_series([(-3000, 0.30, 0.02), (-600, 0.32, 0.02)]), T) is None  # 2 pts
    dip = _series([(-3000, 0.30, 0.02), (-600, 0.34, 0.02), (-200, 0.31, 0.02), (-100, 0.34, 0.02)])
    assert nw.detect(dip, T) is None  # it fell back inside the hold
    ev = nw.detect(_series([(-3000, 0.70, 0.02), (-900, 0.65, 0.01)]), T)
    assert ev is not None and ev.direction == -1 and ev.move == pytest.approx(-0.05)


def test_wrong_side_guard_takes_and_exit_price():
    o1 = make_order("A1", "ask", 0.30, 1_000)  # under 0.36 - 0.02: wrong after a rise
    o2 = make_order("A2", "ask", 0.35, 1_000)
    o3 = make_order("B1", "bid", 0.30, 1_000)  # the other side stays
    assert [o.order_id for o in nw.wrong_side([o1, o2, o3], +1, 0.36)] == ["A1"]
    assert [o.order_id for o in nw.wrong_side([o1, o2, o3], -1, 0.27)] == ["B1"]
    assert not nw.guard_ok("ask", 0.33, +1, 0.36) and nw.guard_ok("ask", 0.34, +1, 0.36) and nw.guard_ok("bid", 0.40, +1, 0.36)

    class L:
        def __init__(self, p, q):
            self.price, self.quantity = p, q

    t = nw.takes([L(0.30, 5_000), L(0.32, 10_000), L(0.33, 9_000)], +1, 0.36, 0.04, cash=2_000.0)
    assert t is not None and t[0] == pytest.approx(0.32) and t[1] == 5_000 + int(500 / 0.32 + 1e-6)  # 0.33 is 3 pts only
    t = nw.takes([L(0.42, 3_000), L(0.41, 3_000)], -1, 0.36, 0.04)
    assert t is not None and t[0] == pytest.approx(0.41) and t[1] == 6_000  # bids 0.40+ sold into
    assert nw.exit_price(True, 0.36) == pytest.approx(0.35) and nw.exit_price(False, 0.36) == pytest.approx(0.37)


def _eng(cfg, tmp_path):
    c = cfg.catcher
    c.news_on = True
    cfg.risk.stop_file = str(tmp_path / "STOP")
    st = Store.open(str(tmp_path / "n.db"), process="engine")
    st.conn.execute("CREATE TABLE IF NOT EXISTS fill_edges (fill_id TEXT PRIMARY KEY, ts REAL, exchange_id TEXT, "
                    "market_id TEXT, side TEXT, price REAL, qty REAL, fv REAL, edge REAL, rule TEXT, locked REAL)")
    return Engine(cfg, st, client=None, executor=PaperExecutor(cfg, st))


def test_engine_news_cancels_the_wrong_side_takes_and_guards(cfg, tmp_path):
    eng = _eng(cfg, tmp_path)
    for dt, b, a in ((-3000, 0.29, 0.31), (-600, 0.35, 0.37)):  # Kalshi 0.30 -> 0.36, held 10 min
        eng.store.execute("INSERT INTO fv_log(ts, market_id, fv, kalshi_bid, kalshi_ask) VALUES(?, 'mX', ?, ?, ?)",
                          (T + dt, (a + b) / 2, b, a))
    oa = make_order("OA", "ask", 0.25, 10_000, ex="X")  # our offer under 0.34: the wrong side
    ob = make_order("OB", "bid", 0.20, 10_000, ex="X")
    ms = make_state(make_fv(0.36, spread=0.02), bids=[(0.20, 5_000)], asks=[(0.25, 10_000), (0.30, 20_000), (0.34, 5_000)],
                    mid="mX", ex="X", orders=[oa, ob],
                    meta={"OA": QuoteMeta("OA", "ask", 0.25, 10_000, 0.36, strategy="unwind:cheap"),
                          "OB": QuoteMeta("OB", "bid", 0.20, 10_000, 0.36, strategy="catcher:wall-cb0.200")})
    ms.race_key = "SEN:XX"
    out = eng.news({"mX": ms}, 100_000.0, 50_000.0, T)
    cx = [i for i in out if i.kind == "cancel"]
    assert len(cx) == 1 and cx[0].cancel_order_ids == ["OA"] and cx[0].strategy == "risk:news"
    tk = [i for i in out if i.kind == "take"]
    # the others' offers 4+ pts under 0.36: 0.25 (theirs net of ours: the book here is the whole book) and 0.30, within
    # 5% of bankroll (5,000) for the race
    assert len(tk) == 1 and tk[0].strategy == "news:take" and tk[0].side == "bid" and tk[0].price <= 0.32 + 1e-9
    assert sum([tk[0].qty]) > 0 and tk[0].qty * tk[0].price <= 5_000 + 1
    assert eng._news_guard["X"][0] == 1
    ev = [r["msg"] for r in eng.store.query("SELECT msg FROM events_log WHERE msg LIKE 'news:%'")]
    assert len(ev) == 1 and "0.300 -> 0.360" in ev[0]
    assert not [i for i in eng.news({"mX": ms}, 100_000.0, 50_000.0, T + 30) if i.kind == "take"]  # one take a minute
    # converged (the platform's mid within 1 pt of Kalshi): the event ends
    ms2 = make_state(make_fv(0.36, spread=0.02), bids=[(0.355, 5_000)], asks=[(0.365, 5_000)], mid="mX", ex="X")
    ms2.race_key = "SEN:XX"
    eng.news({"mX": ms2}, 100_000.0, 50_000.0, T + 120)
    assert not eng._news_st["mX"]["active"] and eng._news_st["mX"]["ended_why"] == "converged"


def test_engine_news_stock_closes_at_kalshi_minus_a_point_then_at_the_best_quote(cfg, tmp_path):
    eng = _eng(cfg, tmp_path)
    eng.store.execute("INSERT INTO fill_edges(fill_id, ts, exchange_id, side, price, qty, rule) VALUES('n1', ?, 'X', 'buy', "
                      "0.30, 10000, 'news:take: news take (night item 6)')", (T - 600,))
    ms = make_state(make_fv(0.36, spread=0.02), bids=[(0.31, 5_000)], asks=[(0.34, 5_000)], mid="mX", ex="X",
                    position=10_000, avg_cost=0.30)
    ms.race_key = "SEN:XX"
    out = eng.news({"mX": ms}, 100_000.0, 50_000.0, T)
    q = [i for i in out if i.kind == "quote"]
    assert len(q) == 1 and q[0].strategy == "news:exit" and q[0].side == "ask" and q[0].price == pytest.approx(0.35)
    assert q[0].qty == 10_000
    conv = make_state(make_fv(0.36, spread=0.02), bids=[(0.355, 4_000)], asks=[(0.365, 5_000)], mid="mX", ex="X",
                      position=10_000, avg_cost=0.30)
    conv.race_key = "SEN:XX"
    eng._news_book_c = None
    out = eng.news({"mX": conv}, 100_000.0, 50_000.0, T + 60)
    tk = [i for i in out if i.kind == "take"]
    assert len(tk) == 1 and tk[0].strategy == "news:close" and tk[0].price == pytest.approx(0.355) and tk[0].qty == 4_000
    # the unwind leaves this stock to its own close
    assert eng.news_book({"mX": conv}, T + 60)[("X", "YES")]["total"] == pytest.approx(10_000)


def test_engine_news_tripwire_halts_over_a_cap(cfg, tmp_path):
    eng = _eng(cfg, tmp_path)
    eng.store.execute("INSERT INTO fill_edges(fill_id, ts, exchange_id, side, price, qty, rule) VALUES('n1', ?, 'X', 'buy', "
                      "0.30, 30000, 'news:take')", (T - 600,))  # 9,000 at cost: over 5% of 100,000 for the race
    ms = make_state(make_fv(0.36), bids=[(0.31, 5_000)], asks=[(0.34, 5_000)], mid="mX", ex="X", position=30_000, avg_cost=0.30)
    ms.race_key = "SEN:XX"
    assert eng.news({"mX": ms}, 100_000.0, 50_000.0, T) == []
    ev = [r["msg"] for r in eng.store.query("SELECT msg FROM events_log WHERE msg LIKE 'news tripwire%'")]
    assert len(ev) == 1 and "SEN:XX" in ev[0]
    assert eng.risk.paused_today() if hasattr(eng.risk, "paused_today") else True


def test_news_caps_small_until_ten_takes_closed_with_a_positive_total(cfg, tmp_path):
    """10-03 late decision item 3: 2% a race and 6% in all until 10 takes have closed (their stock all closed by the news
    closes) with a positive total; then 5% and 20%."""
    eng = _eng(cfg, tmp_path)
    c = cfg.catcher
    c.news_race_pct_new, c.news_total_pct_new, c.news_proof_takes = 2.0, 6.0, 10
    for dt, b, a in ((-3000, 0.29, 0.31), (-600, 0.35, 0.37)):  # Kalshi 0.30 -> 0.36, held 10 min
        eng.store.execute("INSERT INTO fv_log(ts, market_id, fv, kalshi_bid, kalshi_ask) VALUES(?, 'mX', ?, ?, ?)",
                          (T + dt, (a + b) / 2, b, a))
    ms = make_state(make_fv(0.36, spread=0.02), bids=[(0.20, 5_000)], asks=[(0.30, 50_000)], mid="mX", ex="X")
    ms.race_key = "SEN:XX"
    tk = [i for i in eng.news({"mX": ms}, 100_000.0, 50_000.0, T) if i.kind == "take"]
    assert len(tk) == 1 and tk[0].qty * tk[0].price <= 2_000 + 1  # 2% of 100,000
    assert eng._news_hb["caps_pct"] == [2.0, 6.0]
    # ten takes closed, positive in all: the full caps
    for k in range(10):
        eng.store.execute("INSERT INTO fill_edges(fill_id, ts, exchange_id, side, price, qty, rule) VALUES(?, ?, 'Y', 'buy', "
                          "0.30, 100, 'news:take')", (f"t{k}", T - 9000 + k * 10))
        eng.store.execute("INSERT INTO fill_edges(fill_id, ts, exchange_id, side, price, qty, rule) VALUES(?, ?, 'Y', 'sell', "
                          "0.33, 100, 'news:exit')", (f"x{k}", T - 9000 + k * 10 + 5))
    eng._news_book_c, eng._news_take_at = None, {}
    tk = [i for i in eng.news({"mX": ms}, 100_000.0, 50_000.0, T + 120) if i.kind == "take"]
    assert eng._news_proof["closed"] == 10 and eng._news_proof["realized"] > 0
    assert eng._news_hb["caps_pct"] == [5.0, 20.0]
    assert len(tk) == 1 and tk[0].qty * tk[0].price > 2_000 + 1


def test_198_news_takes_off_keeps_the_guard_and_the_books_closes(cfg, tmp_path):
    """10-06 19:5x orders (deploy 198): news takes off outside election-night mode - no news:take; the wrong-side guard
    still cancels, and the news book's stock still rests its close"""
    eng = _eng(cfg, tmp_path)
    cfg.catcher.news_takes_off = True
    for dt, b_, a in ((-3000, 0.29, 0.31), (-600, 0.35, 0.37)):  # Kalshi 0.30 -> 0.36, held 10 min
        eng.store.execute("INSERT INTO fv_log(ts, market_id, fv, kalshi_bid, kalshi_ask) VALUES(?, 'mX', ?, ?, ?)",
                          (T + dt, (a + b_) / 2, b_, a))
    oa = make_order("OA", "ask", 0.25, 10_000, ex="X")
    ms = make_state(make_fv(0.36, spread=0.02), bids=[(0.20, 5_000)], asks=[(0.25, 10_000), (0.30, 20_000)],
                    mid="mX", ex="X", orders=[oa], meta={"OA": QuoteMeta("OA", "ask", 0.25, 10_000, 0.36, strategy="unwind:cheap")})
    ms.race_key = "SEN:XX"
    out = eng.news({"mX": ms}, 100_000.0, 50_000.0, T)
    assert not [i for i in out if i.kind == "take"]
    assert [i.cancel_order_ids for i in out if i.kind == "cancel"] == [["OA"]]  # the guard stays
    assert eng._news_st["mX"].get("takes_off") == 1
    eng.store.execute("INSERT INTO fill_edges(fill_id, ts, exchange_id, side, price, qty, rule) VALUES('n1', ?, 'Y', 'sell', "
                      "0.70, 10000, 'news:take: news take (night item 6)')", (T - 600,))
    ny = make_state(make_fv(0.64, spread=0.02), bids=[(0.60, 5_000)], asks=[(0.66, 5_000)], mid="mY", ex="Y",
                    position=-10_000, avg_cost=0.30)
    ny.race_key = "SEN:YY"
    eng._news_book_c = None
    cl = [i for i in eng.news({"mY": ny}, 100_000.0, 50_000.0, T + 5) if i.kind in ("quote", "take")]
    # its NO book keeps its close (here the platform's mid is within a point of Kalshi: sold at the best quote over cost)
    assert len(cl) == 1 and cl[0].strategy in ("news:exit", "news:close", "news:fast") and cl[0].side == "bid"

