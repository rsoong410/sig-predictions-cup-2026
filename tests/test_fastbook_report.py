"""Post-report orders item 5 a-e and one book 4g: the fast book's report sections (read-only)."""

import json

from sigcup import fastbook_report as fr
from sigcup import ledger
from sigcup.db import Store

T = 1_801_000_000.0


def test_sections_run_on_an_empty_record(tmp_path):
    store = Store.open(str(tmp_path / "r.db"), process="tools")
    ledger.ensure(store)
    store.execute("CREATE TABLE IF NOT EXISTS fill_edges (fill_id TEXT PRIMARY KEY, ts REAL, exchange_id TEXT, "
                  "market_id TEXT, side TEXT, price REAL, qty REAL, fv REAL, edge REAL, rule TEXT, locked REAL)")
    out = fr.sections(store.conn, T)
    text = "\n".join(out)
    for head in ("a. Fast-book limiter", "b. Realized cash", "c. Free cash", "d. Old-formula stock", "e. Flow takes",
                 "g. Round trips"):
        assert head in text
    assert "section n/a" not in text


def test_limiter_row_names_what_stopped_us(tmp_path):
    store = Store.open(str(tmp_path / "r.db"), process="tools")
    ledger.ensure(store)
    store.execute("CREATE TABLE IF NOT EXISTS order_snapshots (ts REAL, order_id TEXT, exchange_id TEXT, side TEXT, "
                  "price REAL, qty REAL, strategy TEXT)")
    store.execute("CREATE TABLE IF NOT EXISTS t_trades (trade_id TEXT PRIMARY KEY, exchange_id TEXT, market_id TEXT, "
                  "ts REAL, price REAL, size REAL, side TEXT)")
    store.execute("CREATE TABLE IF NOT EXISTS fill_edges (fill_id TEXT PRIMARY KEY, ts REAL, exchange_id TEXT, "
                  "market_id TEXT, side TEXT, price REAL, qty REAL, fv REAL, edge REAL, rule TEXT, locked REAL)")
    store.execute("INSERT INTO heartbeats(process, ts, detail) VALUES('engine', ?, ?)",
                  (T, json.dumps({"bankroll": 100_000.0, "cash": 5_000.0, "cheap_cap": {"cap_market": 10_000.0}})))
    # our cheap-side bid at 0.045 for 100,000 (4,500: under the 5% a market) rests before a 50k dump to 0.04
    store.execute("INSERT INTO order_snapshots(ts, order_id, exchange_id, side, price, qty, strategy) VALUES(?,?,?,?,?,?,?)",
                  (T - 600, "o1", "Y", "bid", 0.045, 100_000, "catcher:wall-cb0.045"))
    for k in range(5):
        store.execute("INSERT INTO t_trades(exchange_id, ts, price, size, trade_id) VALUES(?,?,?,?,?)",
                      ("Y", T - 300 + k, 0.05 - 0.002 * k, 10_000, f"t{k}"))
    store.execute("INSERT INTO fill_edges(fill_id, ts, exchange_id, side, price, qty, rule) VALUES('f', ?, 'Y', 'buy', "
                  "0.045, 100000, 'catcher:wall-cb0.045: x')", (T - 296,))
    out = fr.limiter_table(store.conn, T, 3.0)
    row = [x for x in out if " Y " in x or "     Y" in x]
    assert row and "100,000" in row[0] and "funding" in row[0]  # all of it filled; under both caps: free cash limited it
