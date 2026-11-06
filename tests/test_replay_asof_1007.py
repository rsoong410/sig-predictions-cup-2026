"""10-07 01:5x (B: two replays minutes apart with the same --end drifted): the replay's copy as of the window's end + 60 s
- the windowed tables bounded there, fill_edges by its ts, lot_ledger by opened_at (lots closed after it open again at
their first size), the latest stored books rebuilt from the copied ones."""
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import replay_check as rc  # noqa: E402
from sigcup import ledger  # noqa: E402
from sigcup.db import Store  # noqa: E402

T0, TE = 1_801_000_000.0, 1_801_001_800.0  # a 30-minute window


def _live(tmp_path):
    p = str(tmp_path / "live.db")
    st = Store.open(p, process="engine")
    ledger.ensure(st)
    st.conn.execute("CREATE TABLE IF NOT EXISTS fill_edges (fill_id TEXT PRIMARY KEY, ts REAL, exchange_id TEXT, market_id TEXT, "
                    "side TEXT, price REAL, qty REAL, fv REAL, edge REAL, rule TEXT, locked REAL)")
    con = st.conn
    con.execute("INSERT INTO t_markets(market_id, exchange_id, title) VALUES('m1', 'X', 'Will X win?')")
    for fid, ts in (("f1", TE - 100), ("f2", TE + 30), ("f3", TE + 600)):  # (the last after the end + 60 s)
        con.execute("INSERT INTO fill_edges(fill_id, ts, exchange_id, side, price, qty, rule) VALUES(?, ?, 'X', 'buy', 0.1, 10, "
                    "'touch:eb0.100')", (fid, ts))
    rows = [("L1", T0 - 3600, None, 1000, 1000),  # open all along
            ("L2", T0 - 3600, TE + 900, 2000, 0),  # closed after the end: open then, at its first size
            ("L3", TE + 900, None, 500, 500),  # opened after the end: not there yet
            ("L4", T0 - 7200, T0 + 60, 300, 0)]  # closed inside the window: closed
    for lid, op, gone, qf, qn in rows:
        con.execute("INSERT INTO lot_ledger(lot_id, exchange_id, side, entry, opened_at, q_first, q_now, gone_at, origin) "
                    "VALUES(?, 'X', 'YES', 0.1, ?, ?, ?, ?, 'catcher:wall-cb0.100')", (lid, op, qf, qn, gone))
    con.execute("INSERT INTO own_fills(fill_id, ts, exchange_id, side, price, qty, order_id, source) VALUES('o1', ?, 'X', "
                "'buy', 0.1, 10, 'a', 'maker')", (TE - 100,))
    con.execute("INSERT INTO own_fills(fill_id, ts, exchange_id, side, price, qty, order_id, source) VALUES('o2', ?, 'X', "
                "'buy', 0.1, 10, 'b', 'maker')", (TE + 600,))
    for ts, b in ((TE - 120, "[[0.1, 5]]"), (TE + 600, "[[0.2, 5]]")):
        con.execute("INSERT INTO t_book_depth(ts, market_id, exchange_id, bids, asks, source) VALUES(?, 'm1', 'X', ?, '[]', 'ws')",
                    (ts, b))
    con.execute("INSERT INTO t_book_depth_latest(exchange_id, ts, market_id, bids, asks, source, changed_ts) VALUES('X', ?, 'm1', "
                "'[[0.2, 5]]', '[]', 'ws', ?)", (TE + 600, TE + 600))
    con.commit()
    return p


def test_the_copy_as_of_the_window_end(tmp_path):
    path = rc.scratch_db(_live(tmp_path), T0, TE)
    con = sqlite3.connect(path)
    assert sorted(r[0] for r in con.execute("SELECT fill_id FROM fill_edges")) == ["f1", "f2"]
    assert sorted(r[0] for r in con.execute("SELECT fill_id FROM own_fills")) == ["o1"]
    lots = {r[0]: (r[1], r[2]) for r in con.execute("SELECT lot_id, gone_at, q_now FROM lot_ledger")}
    assert set(lots) == {"L1", "L2", "L4"}
    assert lots["L2"] == (None, 2000.0) and lots["L4"][0] is not None and lots["L1"] == (None, 1000.0)
    assert con.execute("SELECT ts, bids FROM t_book_depth_latest WHERE exchange_id='X'").fetchone() == (TE - 120, "[[0.1, 5]]")
    con.close()


def test_without_an_end_the_copy_is_as_before(tmp_path):
    path = rc.scratch_db(_live(tmp_path), T0)
    con = sqlite3.connect(path)
    assert sorted(r[0] for r in con.execute("SELECT fill_id FROM fill_edges")) == ["f1", "f2", "f3"]
    assert {r[0] for r in con.execute("SELECT lot_id FROM lot_ledger")} == {"L1", "L2", "L3", "L4"}
    assert con.execute("SELECT ts FROM t_book_depth_latest WHERE exchange_id='X'").fetchone()[0] == TE + 600
    con.close()
