"""10-03 afternoon orders item 4: the digest's and the report's new sections."""
import json

from sigcup import afternoon_report, ledger
from sigcup.db import Store

T = 1_801_000_000.0


def test_afternoon_sections_peers_sweeper_touch(tmp_path):
    st = Store.open(str(tmp_path / "a.db"), process="engine")
    c = st.conn
    ledger.ensure(st)
    c.executescript("CREATE TABLE IF NOT EXISTS t_trades (exchange_id TEXT, trade_id TEXT, ts REAL, price REAL, size "
                    "INTEGER, side TEXT, market_id TEXT, PRIMARY KEY (exchange_id, trade_id));"
                    "CREATE TABLE IF NOT EXISTS fill_edges (fill_id TEXT PRIMARY KEY, ts REAL, exchange_id TEXT, market_id "
                    "TEXT, side TEXT, price REAL, qty REAL, fv REAL, edge REAL, rule TEXT, locked REAL);")
    for ts, pnl in ((T - 86400, 1000.0), (T, 5000.0)):
        for rank, name, k in ((5, "peer-a", 10), (9, "peer-b", 5), (28, "us-1", 1)):
            c.execute("INSERT INTO t_leaderboard(ts, period, rank, profile_id, username, pnl, trades, volume) VALUES"
                      "(?, 'all', ?, ?, ?, ?, ?, ?)", (ts, rank, "p" + name, name, pnl * k, int(ts - T + 86400) // 864 * k,
                                                      (ts - T + 86400) * k))
        c.execute("INSERT INTO t_leaderboard_meta(ts, period, total, my_rank, raw) VALUES(?, 'all', 100, 28, ?)",
                  (ts, json.dumps({"myRank": 28})))
    c.execute("INSERT INTO t_trades VALUES('964', 'x1', ?, 0.30, 30000, NULL, 'm964')", (T - 600,))
    c.execute("INSERT INTO t_book_depth(ts, market_id, exchange_id, bids, asks) VALUES(?, 'm964', '964', ?, ?)",
              (T - 700, json.dumps([[0.295, 100]]), json.dumps([[0.30, 30000]])))
    c.execute("INSERT INTO lot_ledger(lot_id, exchange_id, side, entry, opened_at, q_first, q_now, first_seen, last_seen, "
              "gone_at, origin, order_id) VALUES('t1', 'A', 'YES', 0.05, ?, 30000, 20000, 0, 0, NULL, 'touch:b', 'o')",
              (T - 7200,))
    c.execute("INSERT INTO fill_edges(fill_id, ts, exchange_id, side, price, qty, rule) VALUES('f1', ?, 'A', 'buy', 0.05, "
              "30000, 'touch:b')", (T - 7200,))
    c.execute("INSERT INTO fill_edges(fill_id, ts, exchange_id, side, price, qty, rule) VALUES('f2', ?, 'A', 'sell', 0.07, "
              "10000, 'touch:a')", (T - 3600,))
    out = afternoon_report.sections(c, T)
    txt = "\n".join(out)
    assert "us-1 (us)" in txt and "peer-a" in txt and "peer-b" in txt
    assert "4b. The fixed-size sweeper today" in txt
    a = next(ln for ln in out if ln.strip().startswith("A "))
    assert "+200" in a and "20,000" in a  # 10,000 closed at 0.07 over 0.05; 20,000 held
    assert "4d. Edge-map coverage" in txt
