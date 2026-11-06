"""The strategist's 10-10 13:5x item 3: the at-bid figure falls back to the top of book when the depth is older than 60 s
on 50+ markets, flagged in the log - risk.cap_base_top_when_stale (the caps' base and heartbeat cap_base.bid) and
scoreboard.compute(top_when_stale) (the reports' headline); both off by default."""
import json

import pytest

from sigcup import scoreboard
from sigcup.db import Store

from conftest import make_fv, make_state

T = 1_801_000_000.0


def _states():
    y = make_state(make_fv(0.05), bids=[(0.10, 1_000), (0.08, 1_000)], asks=[(0.12, 1_000)], mid="mY", ex="Y", position=3_000, avg_cost=0.09)
    n = make_state(make_fv(0.99), bids=[(0.90, 1_000)], asks=[(0.92, 500), (0.95, 500)], mid="mN", ex="N", position=-800, avg_cost=0.10)
    return {"mY": y, "mN": n}


def test_stalebid_top_bankroll_and_the_caps_base_fallback(cfg, tmp_path):
    from test_catcher_unwind import _m1_engine

    eng, _st, now = _m1_engine(cfg, tmp_path, 10_000.0)
    st = _states()
    # the walk: 1,000 at 0.10 + 1,000 at 0.08 + 1,000 past the depth; NO 500 at 1-0.92 + 300 at 1-0.95 = 10,235
    # the top: 3,000 at 0.10; 800 at 1-0.92 = 10,364
    assert eng.top_bankroll(st, 10_000.0) == (pytest.approx(10_000 + 300 + 64), 0)
    cfg.risk.cap_base_bid, cfg.risk.cap_base_ema = True, 1.0
    eng._depth_stale = 60  # (the states builder's count: depth older than risk.stale_depth_s on that many open markets)
    # off: the walk, whatever the count
    assert eng.cap_base(st, 50_000.0, 10_000.0, now) == pytest.approx(10_235.0)
    hb = eng._cap_base_hb
    assert hb["stale_markets"] == 60 and hb["stale"] is None
    assert not eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'at bid (10-10 item 3)%'")
    # on, 60 stale: the top of book, both figures in the heartbeat and the log
    cfg.risk.cap_base_top_when_stale = True
    assert eng.cap_base(st, 50_000.0, 10_000.0, now + 1) == pytest.approx(10_364.0)
    hb = eng._cap_base_hb
    assert hb["bid"] == 10_364.0 and hb["stale"] == {"markets": 60, "top": 10_364.0, "walk": 10_235.0}
    rows = eng.store.query("SELECT level, msg FROM events_log WHERE msg LIKE 'at bid (10-10 item 3)%' ORDER BY ts")
    assert len(rows) == 1 and rows[0]["level"] == "WARN" and "60 markets" in rows[0]["msg"] and "10,364" in rows[0]["msg"] \
        and "10,235" in rows[0]["msg"]
    eng.cap_base(st, 50_000.0, 10_000.0, now + 2)  # (still stale a loop later: the line is not repeated inside 5 minutes)
    assert len(eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'at bid (10-10 item 3)%'")) == 1
    # under the market count: the walk, and the end is logged once
    eng._depth_stale = 49
    assert eng.cap_base(st, 50_000.0, 10_000.0, now + 3) == pytest.approx(10_235.0)
    rows = eng.store.query("SELECT level, msg FROM events_log WHERE msg LIKE 'at bid (10-10 item 3)%' ORDER BY ts")
    assert len(rows) == 2 and rows[1]["level"] == "INFO" and "fresh again" in rows[1]["msg"]
    eng.cap_base(st, 50_000.0, 10_000.0, now + 4)
    assert len(eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'at bid (10-10 item 3)%'")) == 2
    # a position with no price counts at Kalshi's, as on the walk
    st["mN"].book_ex_own = st["mN"].book = None
    assert eng.top_bankroll(st, 0.0) == (pytest.approx(300 + 800 * (1 - 0.99)), 1)


def test_stalebid_the_reports_headline(tmp_path):
    st = Store.open(str(tmp_path / "s.db"), process="engine")
    c = st.conn
    c.executescript("CREATE TABLE IF NOT EXISTS order_snapshots (ts REAL, order_id TEXT, exchange_id TEXT, side TEXT, "
                    "price REAL, qty REAL, strategy TEXT);")
    c.execute("INSERT INTO t_portfolio(ts, cash) VALUES(?, 1000)", (T - 60,))
    c.execute("INSERT INTO t_positions(ts, exchange_id, market_id, quantity, avg_cost) VALUES(?, 'A', 'mA', 10000, 0.05)", (T - 60,))
    c.execute("INSERT INTO t_book_depth_latest(exchange_id, ts, bids, asks) VALUES('A', ?, ?, ?)",
              (T - 200, json.dumps([[0.06, 4000]]), json.dumps([[0.08, 100]])))  # (stale: 200 s old; the walk zeroes 6,000)
    c.execute("INSERT INTO t_book_top_latest(exchange_id, ts, best_bid, best_ask) VALUES('A', ?, 0.07, 0.08)", (T - 5,))
    for k in range(49):  # (49 other stale markets: 50 in all)
        c.execute("INSERT INTO t_book_depth_latest(exchange_id, ts, bids, asks) VALUES(?, ?, '[]', '[]')", (f"X{k}", T - 100))
    assert scoreboard.stale_depth(c, T) == 50
    sb = scoreboard.compute(c, T, top_when_stale=False)
    assert sb["stale_depth"] == 50 and sb["stale_top"] is False
    # the walk: 4,000 at 0.06, 6,000 past the stale depth; the top of book (t_book_top_latest, REST): 10,000 at 0.07
    assert sb["bankroll_size"] == pytest.approx(1000 + 4000 * 0.06) and sb["bankroll_top"] == pytest.approx(1000 + 10000 * 0.07)
    assert "DEPTH STALE on 50 markets: the walk may undercount (top of book 1,700)" in scoreboard.lines(sb)[0]
    sb = scoreboard.compute(c, T, top_when_stale=True)
    assert sb["stale_top"] is True and sb["bankroll_size"] == pytest.approx(1700) and sb["bankroll_size_walk"] == pytest.approx(1240)
    assert "Bankroll at bid for our size: 1,700" in scoreboard.lines(sb)[0] and "the headline is the top-of-book figure (the walk read 1,240)" in scoreboard.lines(sb)[0]
    c.execute("UPDATE t_book_depth_latest SET ts=? WHERE exchange_id='X0'", (T,))  # (49 stale: the walk, no flag)
    sb = scoreboard.compute(c, T, top_when_stale=True)
    assert sb["stale_depth"] == 49 and sb["stale_top"] is False and sb["bankroll_size"] == pytest.approx(1240)
    assert "DEPTH STALE" not in scoreboard.lines(sb)[0]
