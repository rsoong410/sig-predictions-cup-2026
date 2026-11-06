"""The strategist's orders of 10-08 08:3x, item A46: general.db_secure_delete_off (PRAGMA secure_delete=OFF where each
process opens its databases)."""
import pathlib
import sqlite3

from sigcup.app import App
from sigcup.db import connect

ROOT = pathlib.Path(__file__).resolve().parent.parent
NOW = 1_801_000_000.0


def test_a46_secure_delete_off_where_each_process_opens_its_databases(cfg, tmp_path):
    cfg.general.db_path, cfg.general.raw_db_path = str(tmp_path / "s.db"), str(tmp_path / "r.db")
    app = App.build(cfg, "engine")
    on = app.store.conn.execute("PRAGMA secure_delete").fetchone()[0]
    cfg.general.db_secure_delete_off = True
    app2 = App.build(cfg, "engine")
    assert app2.store.conn.execute("PRAGMA secure_delete").fetchone()[0] == 0
    assert app2.raw.conn.execute("PRAGMA secure_delete").fetchone()[0] == 0
    assert app2.limiter.conn.execute("PRAGMA secure_delete").fetchone()[0] == 0
    assert on in (0, 1)  # (off: the library's default, whatever it is - 1 on the server's 3.45.1)


def _db(path):
    con = connect(path)
    rows = []
    # A changes every 10 minutes for 100 h; B's book last changed 90 h ago (its only rows are old); C rows from 70 h ago
    for k in range(600):
        rows.append(("A", NOW - 100 * 3600 + 600 * k))
    rows += [("B", NOW - 95 * 3600), ("B", NOW - 90 * 3600)]
    rows += [("C", NOW - 70 * 3600 + 3600 * k) for k in range(70)]
    rows.sort(key=lambda r: r[1])
    con.executemany("INSERT INTO t_book_depth(ts, market_id, exchange_id, bids, asks, source) VALUES(?, ?, ?, '[]', '[]', 'rt')",
                    [(ts, "m" + ex, ex) for ex, ts in rows])
    con.executemany("INSERT OR REPLACE INTO t_book_depth_latest(exchange_id, market_id, ts, bids, asks, source) "
                    "VALUES(?, ?, ?, '[]', '[]', 'rt')", [(ex, "m" + ex, NOW) for ex in "ABC"])
    con.close()
    return rows


def _count(path, sql, args=()):
    con = sqlite3.connect(path)
    try:
        return con.execute(sql, args).fetchone()[0]
    finally:
        con.close()
