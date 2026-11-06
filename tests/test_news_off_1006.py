"""10-06 19:5x orders: news takes off outside election-night mode (catcher.news_takes_off); the takes' stock keeps its
exits, and the events, the wrong-side cancels and the guard stay."""
import pytest

from sigcup.strategies.base import QuoteMeta

from conftest import make_fv, make_order, make_state
from test_news import T, _eng


def _rise(eng):
    for dt, b, a in ((-3000, 0.29, 0.31), (-600, 0.35, 0.37)):  # Kalshi 0.30 -> 0.36, held 10 min
        eng.store.execute("INSERT INTO fv_log(ts, market_id, fv, kalshi_bid, kalshi_ask) VALUES(?, 'mX', ?, ?, ?)",
                          (T + dt, (a + b) / 2, b, a))


def _state():
    oa = make_order("OA", "ask", 0.25, 10_000, ex="X")  # our offer under 0.34: the wrong side after the rise
    ms = make_state(make_fv(0.36, spread=0.02), bids=[(0.20, 5_000)], asks=[(0.25, 10_000), (0.30, 20_000), (0.34, 5_000)],
                    mid="mX", ex="X", orders=[oa], meta={"OA": QuoteMeta("OA", "ask", 0.25, 10_000, 0.36, strategy="unwind:cheap")})
    ms.race_key = "SEN:XX"
    return ms


def test_news_takes_off_no_take_the_event_and_its_cancels_stay(cfg, tmp_path):
    eng = _eng(cfg, tmp_path)
    cfg.catcher.news_takes_off = True
    _rise(eng)
    out = eng.news({"mX": _state()}, 100_000.0, 50_000.0, T)
    assert not [i for i in out if i.kind == "take"]  # no news:take
    cx = [i for i in out if i.kind == "cancel"]
    assert len(cx) == 1 and cx[0].cancel_order_ids == ["OA"]  # the wrong-side cancel stays
    assert eng._news_guard["X"][0] == 1 and eng._news_st["mX"]["active"]  # the event and its guard stay
    assert eng._news_hb["takes_off"] is True
    cfg.catcher.news_takes_off = False  # as built: the take
    out = eng.news({"mX": _state()}, 100_000.0, 50_000.0, T + 61)
    assert [i.strategy for i in out if i.kind == "take"] == ["news:take"]


def test_news_takes_off_the_stock_keeps_its_exits(cfg, tmp_path):
    eng = _eng(cfg, tmp_path)
    cfg.catcher.news_takes_off = True
    eng.store.execute("INSERT INTO fill_edges(fill_id, ts, exchange_id, side, price, qty, rule) VALUES('n1', ?, 'X', 'sell', "
                      "0.40, 5000, 'news:take: news take (night item 6)')", (T - 600,))  # 5,000 NO from a YES sale at 0.40 (3,000)
    ms = make_state(make_fv(0.36, spread=0.02), bids=[(0.40, 5_000)], asks=[(0.42, 5_000)], mid="mX", ex="X",
                    position=-5_000, avg_cost=0.60)  # (the platform 5 pts over Kalshi: not converged)
    ms.race_key = "SEN:XX"
    out = eng.news({"mX": ms}, 100_000.0, 50_000.0, T)
    q = [i for i in out if i.kind == "quote"]
    assert len(q) == 1 and q[0].strategy == "news:exit" and q[0].side == "bid" and q[0].qty == 5_000
    assert q[0].price == pytest.approx(0.37)  # its close at Kalshi + 1 pt (YES bought back)
    conv = make_state(make_fv(0.36, spread=0.02), bids=[(0.355, 5_000)], asks=[(0.365, 4_000)], mid="mX", ex="X",
                      position=-5_000, avg_cost=0.60)
    conv.race_key = "SEN:XX"
    eng._news_book_c = None
    tk = [i for i in eng.news({"mX": conv}, 100_000.0, 50_000.0, T + 60) if i.kind == "take"]
    assert len(tk) == 1 and tk[0].strategy == "news:close" and tk[0].qty == 4_000  # the close at the best quote stays


def test_news_takes_off_reads_election_night_mode(cfg, tmp_path):
    """In election-night mode the switch does not apply (and Engine.news does not run there: the call path takes)."""
    eng = _eng(cfg, tmp_path)
    cfg.catcher.news_takes_off = True
    cfg.trading.mode = "election_night"
    assert eng.news({"mX": _state()}, 100_000.0, 50_000.0, T) == []
    cfg.trading.mode = "normal"
    _rise(eng)
    assert not [i for i in eng.news({"mX": _state()}, 100_000.0, 50_000.0, T) if i.kind == "take"]
