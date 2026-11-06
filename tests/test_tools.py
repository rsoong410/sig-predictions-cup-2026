import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))


def test_sweepers_tape_report(tmp_path):
    import importlib.util
    from sigcup.db import Store
    from sigcup.cli import TAPE_DDL

    spec = importlib.util.spec_from_file_location("sweepers", "tools/sweepers.py")
    sw = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sw)
    store = Store.open(str(tmp_path / "s.db"), process="tools")
    store.conn.executescript(TAPE_DDL)
    now = 1_790_900_000.0
    store.execute("INSERT INTO fv_log(ts, market_id, fv) VALUES(?,?,?)", (now - 7200, "388", 0.01))
    rows = [("1077", "a", now - 600, 0.25, 4000), ("1077", "b", now - 599.5, 0.60, 50000),
            ("1077", "c", now - 599.0, 0.99, 50000),  # a buy sweep 0.25 -> 0.99
            ("1077", "d", now - 300, 0.02, 100)]  # a lone small print: not a sweep
    store.executemany("INSERT INTO t_trades(exchange_id,trade_id,ts,price,size,side,market_id) VALUES(?,?,?,?,?,?,?)",
                      [(e, t, ts, p, q, None, "388") for e, t, ts, p, q in rows])
    out = "\n".join(sw.tape_report(store, 1.0, now=now))
    loss = (0.25 - 0.01) * 4000 + (0.60 - 0.01) * 50000 + (0.99 - 0.01) * 50000
    assert f"total sweeper loss at FV: {loss:,.0f}" in out and "BUY" in out


def test_flags_unfunded_closure_and_missed_sweep(tmp_path):
    import importlib.util
    from sigcup.cli import TAPE_DDL
    from sigcup.config import Config
    from sigcup.db import Store

    spec = importlib.util.spec_from_file_location("flags", "tools/flags.py")
    fl = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fl)
    cfg = Config()
    cfg.catcher.wall_exchanges = ["100"]
    store = Store.open(str(tmp_path / "f.db"), process="tools")
    store.conn.executescript(TAPE_DDL + fl.DDL)
    now = 1_790_900_000.0
    fl.kv_set(store, "flags_last", now - 120)
    fl.kv_set(store, "flags_open", {"o1": ["100", "bid", 1000.0, 0.10, None], "o2": ["100", "ask", 500.0, 0.90, None],
                                    "o3": ["100", "bid", 10.0, 0.05, "2026-10-01T00:00:00Z"]})  # o3 expired: no flag
    store.execute("INSERT INTO t_orders(order_id,exchange_id,side,action,price,quantity,open,expiration) VALUES(?,?,?,?,?,?,?,?)",
                  ("o1", "100", "yes", "buy", 0.10, 1000, 1, "2026-10-02T23:00:00Z"))
    store.execute("INSERT INTO t_orders(order_id,exchange_id,side,action,price,quantity,open,expiration) VALUES(?,?,?,?,?,?,?,?)",
                  ("o2", "100", "yes", "sell", 0.90, 500, 0, "2026-10-02T23:00:00Z"))  # we cancelled it
    store.executemany("INSERT INTO t_trades(exchange_id,trade_id,ts,price,size,side,market_id) VALUES(?,?,?,?,?,?,?)",
                      [("100", "a", now - 60, 0.30, 50_000, None, "1"), ("100", "b", now - 59, 0.60, 50_000, None, "1")])

    class Client:
        def open_orders(self):
            return []

        def fills(self, limit=200, max_pages=2):
            return []

    got = fl.run_pass(cfg, store, Client(), now=now)
    kinds = [k for k, _ in got]
    assert kinds.count("unfunded closure") == 1 and "o1" in got[kinds.index("unfunded closure")][1]
    assert "missed sweep" in kinds  # a 45k buy sweep with no offer of ours resting
    assert store.one("SELECT COUNT(*) c FROM flags")["c"] == len(got)


def test_news_moves_counts_stale_levels_and_reanchor_time(tmp_path):
    import importlib.util
    import json as _json
    from sigcup.db import Store

    spec = importlib.util.spec_from_file_location("news_moves", "tools/news_moves.py")
    nm = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(nm)
    store = Store.open(str(tmp_path / "n.db"), process="tools")
    t = 1_790_900_000.0
    store.executemany("INSERT INTO k_quotes(ts, ticker, yes_bid, yes_ask) VALUES(?,?,?,?)",
                      [(t - 60, "K", 0.49, 0.51), (t, "K", 0.44, 0.46)])  # mid 0.50 -> 0.45
    store.executemany("INSERT INTO t_book_depth(ts, market_id, exchange_id, bids, asks, source) VALUES(?,?,?,?,?,?)",
                      [(t - 1, "1", "100", _json.dumps([[0.49, 3000], [0.48, 500]]), _json.dumps([[0.51, 100]]), "rt"),
                       (t + 40, "1", "100", _json.dumps([[0.45, 100]]), _json.dumps([[0.47, 100]]), "rt")])
    ev = nm.events(store, [{"kalshi_ticker": "K", "exchange_id": "100", "side_flip": ""}], t - 120, t + 1, 0.03, 0.03)
    assert len(ev) == 1 and ev[0]["n"] == 2 and ev[0]["sh"] == 3500 and ev[0]["gone_s"] == 40
