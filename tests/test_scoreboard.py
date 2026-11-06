"""10-02 three-hour orders step 2: the scoreboard (bankroll at FV, at expected exit, realized cash)."""

import json

import pytest

from sigcup import scoreboard
from sigcup.db import Store

T = 1_801_000_000.0


def test_scoreboard_three_figures(tmp_path):
    st = Store.open(str(tmp_path / "s.db"), process="engine")
    c = st.conn
    c.executescript("CREATE TABLE IF NOT EXISTS t_trades (exchange_id TEXT, trade_id TEXT, ts REAL, price REAL, size "
                    "INTEGER, side TEXT, market_id TEXT, PRIMARY KEY (exchange_id, trade_id));"
                    "CREATE TABLE IF NOT EXISTS order_snapshots (ts REAL, order_id TEXT, exchange_id TEXT, side TEXT, "
                    "price REAL, qty REAL, strategy TEXT);")
    c.execute("INSERT INTO t_markets(market_id, exchange_id, title, status) VALUES('mA', 'A', 'a', 'open')")
    c.execute("INSERT INTO fv_log(ts, market_id, fv) VALUES(?, 'mA', 0.02)", (T - 3600,))
    c.execute("INSERT INTO t_positions(ts, exchange_id, market_id, quantity, avg_cost) VALUES(?, 'A', 'mA', 10000, 0.05)", (T - 60,))
    c.execute("INSERT INTO t_portfolio(ts, cash, account_value, holdings_value, unrealized) VALUES(?, 5000, 106000, 1000, 500)", (T - 60,))
    c.execute("INSERT INTO t_portfolio(ts, cash, account_value, holdings_value, unrealized) VALUES(?, 5000, 101000, 1000, -1000)", (T - 86400 - 60,))
    c.execute("INSERT INTO order_snapshots(ts, order_id, exchange_id, side, price, qty, strategy) VALUES(?, 'o1', 'A', 'ask', 0.10, 10000, 'unwind:cheap')", (T - 30,))
    st.heartbeat("ok", {"bankroll": 100_000.0}, process="engine")
    c.execute("UPDATE heartbeats SET ts=? WHERE process='engine'", (T - 10,))
    # two dumps, the first followed within 12 h by a buy sweep through 0.105 (one tick past the 0.10 exit): p = 1/2
    rows, n = [], 0
    for t0, path in ((T - 20 * 3600, (0.05, 0.02)), (T - 19.5 * 3600, (0.03, 0.08, 0.12)), (T - 5 * 3600, (0.06, 0.03))):
        for j, px in enumerate(path):
            n += 1
            rows.append(("A", f"t{n}", t0 + j, px, 15_000, None, "mA"))
    c.executemany("INSERT INTO t_trades VALUES(?,?,?,?,?,?,?)", rows)
    sb = scoreboard.compute(c, T)
    assert sb["bankroll_fv"] == 100_000.0
    assert sb["bankroll_exit"] == pytest.approx(100_000.0 + 10_000 * 0.5 * (0.10 - 0.02))  # p x (exit - FV) a share
    assert sb["realized_launch"] == pytest.approx(106_000 - 500 - 100_000)
    assert sb["realized_24h"] == pytest.approx((106_000 - 500) - (101_000 + 1_000))
    assert [ln.split(":")[0] for ln in scoreboard.lines(sb)] == ["Bankroll at bid for our size", "If prices fell to Kalshi",
                                                                 "Realized cash profit"]
    # 10-03 morning item 8: the headline - cash + stock at the best bid for our side (no depth stored: 0 for it)
    assert sb["bankroll_bid"] == pytest.approx(5_000.0) and sb["stock_bid"] == pytest.approx(0.0)


def test_bankroll_at_bid_values_our_side_at_the_others_best_bid(tmp_path):
    """Item 8: YES held at the others' best bid (our own bid at the touch taken out), NO held at 1 - the others' best ask."""
    st = Store.open(str(tmp_path / "b.db"), process="engine")
    c = st.conn
    c.executescript("CREATE TABLE IF NOT EXISTS order_snapshots (ts REAL, order_id TEXT, exchange_id TEXT, side TEXT, "
                    "price REAL, qty REAL, strategy TEXT);")
    c.execute("INSERT INTO t_portfolio(ts, cash) VALUES(?, 1000)", (T - 60,))
    c.execute("INSERT INTO t_positions(ts, exchange_id, market_id, quantity, avg_cost) VALUES(?, 'A', 'mA', 10000, 0.05)", (T - 60,))
    c.execute("INSERT INTO t_positions(ts, exchange_id, market_id, quantity, avg_cost) VALUES(?, 'B', 'mB', -2000, 0.70)", (T - 60,))
    c.execute("INSERT INTO t_book_depth_latest(exchange_id, ts, bids, asks) VALUES('A', ?, ?, ?)",
              (T, json.dumps([[0.06, 500], [0.05, 9000]]), json.dumps([[0.08, 100]])))
    c.execute("INSERT INTO t_book_depth_latest(exchange_id, ts, bids, asks) VALUES('B', ?, ?, ?)",
              (T, json.dumps([[0.20, 100]]), json.dumps([[0.25, 300]])))
    c.execute("INSERT INTO order_snapshots VALUES(?, 'o1', 'A', 'bid', 0.06, 500, 'catcher:wall-cb0.060')", (T - 30,))
    bb, stock, cash = scoreboard.bankroll_bid(c)
    assert cash == 1000 and stock == pytest.approx(10_000 * 0.05 + 2_000 * (1 - 0.25)) and bb == pytest.approx(cash + stock)


def test_bankroll_at_bid_for_our_size_walks_the_book(tmp_path):
    """10-03 afternoon item 3: each position walked down the others' resting bids for its full quantity (NO: the asks,
    mirrored); past the depth it counts 0."""
    st = Store.open(str(tmp_path / "w.db"), process="engine")
    c = st.conn
    c.executescript("CREATE TABLE IF NOT EXISTS order_snapshots (ts REAL, order_id TEXT, exchange_id TEXT, side TEXT, "
                    "price REAL, qty REAL, strategy TEXT);")
    c.execute("INSERT INTO t_portfolio(ts, cash) VALUES(?, 1000)", (T - 60,))
    c.execute("INSERT INTO t_positions(ts, exchange_id, market_id, quantity, avg_cost) VALUES(?, 'A', 'mA', 10000, 0.05)", (T - 60,))
    c.execute("INSERT INTO t_positions(ts, exchange_id, market_id, quantity, avg_cost) VALUES(?, 'B', 'mB', -2000, 0.70)", (T - 60,))
    c.execute("INSERT INTO t_book_depth_latest(exchange_id, ts, bids, asks) VALUES('A', ?, ?, ?)",
              (T, json.dumps([[0.06, 500], [0.05, 4000], [0.04, 3000]]), json.dumps([[0.08, 100]])))
    c.execute("INSERT INTO t_book_depth_latest(exchange_id, ts, bids, asks) VALUES('B', ?, ?, ?)",
              (T, json.dumps([[0.20, 100]]), json.dumps([[0.25, 300], [0.30, 5000]])))
    c.execute("INSERT INTO order_snapshots VALUES(?, 'o1', 'A', 'bid', 0.06, 500, 'catcher:wall-cb0.060')", (T - 30,))
    bs, stock = scoreboard.bankroll_size(c)
    # A: 4,000 at 0.05 + 3,000 at 0.04, 3,000 past the depth (0); B: 300 at 1 - 0.25, 1,700 at 1 - 0.30
    assert stock == pytest.approx(4000 * 0.05 + 3000 * 0.04 + 300 * 0.75 + 1700 * 0.70) and bs == pytest.approx(1000 + stock)
