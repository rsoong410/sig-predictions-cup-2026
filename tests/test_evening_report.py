"""10-03 evening orders item 7: the digest's and the report's new sections."""
import json

from sigcup import evening_report, ledger
from sigcup.db import Store

T = 1_801_000_000.0


def _db(tmp_path):
    st = Store.open(str(tmp_path / "e.db"), process="engine")
    c = st.conn
    ledger.ensure(st)
    c.executescript("CREATE TABLE IF NOT EXISTS t_trades (exchange_id TEXT, trade_id TEXT, ts REAL, price REAL, size "
                    "INTEGER, side TEXT, market_id TEXT, PRIMARY KEY (exchange_id, trade_id));"
                    "CREATE TABLE IF NOT EXISTS own_fills (fill_id TEXT PRIMARY KEY, ts REAL, exchange_id TEXT, side TEXT, "
                    "price REAL, qty REAL, order_id TEXT, source TEXT);"
                    "CREATE TABLE IF NOT EXISTS order_snapshots (ts REAL, order_id TEXT, exchange_id TEXT, side TEXT, price REAL, "
                    "qty REAL, strategy TEXT);")
    return st, c


def test_e7a_positions_cost_at_bid_kalshi_age_exit_and_play(tmp_path):
    st, c = _db(tmp_path)
    lots = [{"lotId": "L1", "side": "yes", "entryPrice": 0.10, "quantity": 30000, "openedAt": "2027-01-26T00:00:00Z"},
            {"lotId": "L2", "side": "yes", "entryPrice": 0.12, "quantity": 10000, "openedAt": "2027-01-26T04:00:00Z"}]
    c.execute("INSERT INTO t_positions(ts, exchange_id, market_id, quantity, avg_cost, raw) VALUES(?, 'A', 'mA', 40000, 0.105, ?)",
              (T, json.dumps({"lots": lots})))
    for lid, o in (("L1", "catcher:wall-cb0.100"), ("L2", "touch:eb0.120")):
        c.execute("INSERT INTO lot_ledger(lot_id, exchange_id, side, entry, opened_at, q_first, q_now, first_seen, last_seen, "
                  "gone_at, origin, order_id) VALUES(?, 'A', 'YES', 0.1, ?, 1, 1, 0, 0, NULL, ?, 'o')", (lid, T - 3600, o))
    c.execute("INSERT INTO t_book_depth_latest(ts, market_id, exchange_id, bids, asks) VALUES(?, 'mA', 'A', ?, ?)",
              (T - 60, json.dumps([[0.11, 25000], [0.10, 50000]]), json.dumps([[0.12, 1000]])))
    c.execute("INSERT INTO order_snapshots(ts, order_id, exchange_id, side, price, qty, strategy) VALUES(?, 'o1', 'A', 'ask', "
              "0.13, 30000, 'unwind:cheap')", (T - 30,))
    c.execute("INSERT INTO fv_log(ts, market_id, fv) VALUES(?, 'mA', 0.03)", (T - 100,))
    out = evening_report.positions(c, T)
    row = next(ln for ln in out if ln.strip().startswith("A "))
    assert "4,200" in row and "4,250" in row and "1,200" in row  # cost; 25,000 x 0.11 + 15,000 x 0.10; 40,000 x 0.03
    assert "30,000@0.130" in row and "cheap 30,000" in row and "touch 10,000" in row
    assert "21.8/20.8" in row  # the oldest lot 21.8 h; size-weighted (30,000 x 21.8 + 10,000 x 17.8) / 40,000


def test_e7b_ladder_queue_ahead_shares_and_ticks_per_round_trip(tmp_path):
    st, c = _db(tmp_path)
    c.execute("CREATE TABLE IF NOT EXISTS fill_edges (fill_id TEXT PRIMARY KEY, ts REAL, exchange_id TEXT, market_id TEXT, "
              "side TEXT, price REAL, qty REAL, fv REAL, edge REAL, rule TEXT, locked REAL)")
    for iid, ts, strat, side, px, lad in (
            ("i1", T - 600, "touch:eb0.060", "bid", 0.06, {"level": "0", "ahead": 5000, "role": "e"}),
            ("i2", T - 300, "touch:xa0.075", "ask", 0.075, {"level": "1", "ahead": 2000, "role": "x"})):
        c.execute("INSERT INTO intents(intent_id, ts, strategy, exchange_id, kind, side, price, qty, sizing, status) VALUES(?, ?, "
                  "?, 'A', 'quote', ?, ?, 10000, ?, 'sent')", (iid, ts, strat, side, px, json.dumps({"ladder": lad})))
    c.execute("INSERT INTO t_trades VALUES('A', 't1', ?, 0.06, 3000, NULL, 'mA')", (T - 500,))
    c.execute("INSERT INTO fill_edges(fill_id, ts, exchange_id, side, price, qty, rule) VALUES('f1', ?, 'A', 'buy', 0.06, "
              "10000, 'touch:eb0.060: touch ladder (evening item 1): YES bid at level 0')", (T - 400,))
    c.execute("INSERT INTO fill_edges(fill_id, ts, exchange_id, side, price, qty, rule) VALUES('f2', ?, 'A', 'sell', 0.075, "
              "10000, 'touch:xa0.075: touch ladder (evening item 1): its YES stock offered')", (T - 100,))
    out = evening_report.ladder(c, T)
    txt = "\n".join(out)
    e0 = next(ln for ln in out if ln.strip().startswith("entry 0 "))
    assert " 1 " in e0 and "10,000" in e0 and "2,000" in e0  # 5,000 ahead less 3,000 printed there
    assert "+3.00 ticks" in txt and "+150" in txt  # bought 0.06, sold 0.075: 3 ticks x 10,000 = 150
