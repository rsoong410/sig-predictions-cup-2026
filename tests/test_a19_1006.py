"""The strategist's orders of 10-06 11:1x, item A19: replays off the VPS. The replay's copy step reads the four big tables
through their indexes (they lead with the market: a filter on the time alone scanned the whole table on the server - a
45-minute replay read every stored book), and the copy holds the same rows; --end replays a window that ended earlier
(a laptop copy of an earlier window)."""
import importlib.util
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _rc():
    sys.path.insert(0, str(ROOT))
    spec = importlib.util.spec_from_file_location("replay_check_a19", ROOT / "tools" / "replay_check.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_a19_the_copy_reads_by_market_through_the_indexes(tmp_path):
    rc = _rc()
    where = {t: w for t, w, _ in rc.COPY}
    for t, col in (("t_trades", "exchange_id"), ("t_book_depth", "exchange_id"), ("t_book_top", "exchange_id"), ("fv_log", "market_id")):
        assert where[t].startswith(f"WHERE {col} IN (SELECT {col} FROM t_markets) AND ts > ?"), t
    db = tmp_path / "live.db"
    con = sqlite3.connect(db)
    con.executescript("""
    CREATE TABLE t_markets (market_id TEXT PRIMARY KEY, exchange_id TEXT, title TEXT);
    CREATE TABLE t_book_depth (ts REAL, market_id TEXT, exchange_id TEXT, as_of_seq INTEGER, as_of_at TEXT, bids TEXT, asks TEXT, source TEXT);
    CREATE INDEX ix_book_depth ON t_book_depth(exchange_id, ts);
    CREATE TABLE fv_log (ts REAL, market_id TEXT, fv REAL);
    CREATE INDEX ix_fv ON fv_log(market_id, ts);
    """)
    con.executemany("INSERT INTO t_markets VALUES(?, ?, ?)", [("m1", "1", "A"), ("m2", "2", "B")])
    con.executemany("INSERT INTO t_book_depth VALUES(?, ?, ?, 0, '', '[]', '[]', 'x')",
                    [(t, "m" + ex, ex) for ex in ("1", "2") for t in (100.0, 200.0, 300.0)])
    con.executemany("INSERT INTO fv_log VALUES(?, ?, 0.5)", [(t, m) for m in ("m1", "m2") for t in (100.0, 300.0)])
    con.commit()
    plan = " ".join(r[-1] for r in con.execute("EXPLAIN QUERY PLAN SELECT * FROM t_book_depth " + where["t_book_depth"], (150.0,)))
    assert "SEARCH t_book_depth USING INDEX ix_book_depth" in plan
    old = con.execute("SELECT COUNT(*) FROM t_book_depth WHERE ts > ?", (150.0,)).fetchone()[0]
    new = con.execute("SELECT COUNT(*) FROM t_book_depth " + where["t_book_depth"], (150.0,)).fetchone()[0]
    assert old == new == 4  # the same rows
    assert con.execute("SELECT COUNT(*) FROM fv_log " + where["fv_log"], (150.0,)).fetchone()[0] == 2
