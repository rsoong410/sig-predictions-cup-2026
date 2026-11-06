"""SQLite state. One main DB (state, quotes, books, intents, paper ledger) and one raw DB
(compressed raw API responses). Both run in WAL mode so several processes
(observe, kalshi poller, engine, TUI) can share them.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import zlib
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY, value TEXT, updated_at REAL
);
CREATE TABLE IF NOT EXISTS ratelimit (
    bucket TEXT PRIMARY KEY, tokens REAL NOT NULL, updated REAL NOT NULL, penalty_until REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS heartbeats (
    process TEXT PRIMARY KEY, ts REAL, pid INTEGER, host TEXT, status TEXT, detail TEXT
);
CREATE TABLE IF NOT EXISTS events_log (
    id INTEGER PRIMARY KEY, ts REAL, process TEXT, level TEXT, msg TEXT, data TEXT
);
CREATE INDEX IF NOT EXISTS ix_events_ts ON events_log(ts);

-- tournament (The Super Market) -------------------------------------------
CREATE TABLE IF NOT EXISTS t_markets (
    market_id TEXT PRIMARY KEY, exchange_id TEXT, title TEXT, status TEXT, category TEXT,
    settlement_date TEXT, settled_with TEXT, latest_price REAL, initial_price REAL,
    raw TEXT, updated_at REAL
);
CREATE TABLE IF NOT EXISTS t_book_top (
    ts REAL, exchange_id TEXT, market_id TEXT, best_bid REAL, best_ask REAL, last REAL,
    spread REAL, source TEXT
);
CREATE INDEX IF NOT EXISTS ix_book_top ON t_book_top(exchange_id, ts);
CREATE TABLE IF NOT EXISTS t_book_top_latest (
    exchange_id TEXT PRIMARY KEY, ts REAL, market_id TEXT, best_bid REAL, best_ask REAL, last REAL,
    spread REAL, source TEXT, changed_ts REAL
);
CREATE TABLE IF NOT EXISTS t_book_depth_latest (
    exchange_id TEXT PRIMARY KEY, ts REAL, market_id TEXT, as_of_seq INTEGER, as_of_at TEXT,
    bids TEXT, asks TEXT, source TEXT, changed_ts REAL
);
CREATE TABLE IF NOT EXISTS t_book_depth (
    ts REAL, market_id TEXT, exchange_id TEXT, as_of_seq INTEGER, as_of_at TEXT,
    bids TEXT, asks TEXT, source TEXT
);
CREATE INDEX IF NOT EXISTS ix_book_depth ON t_book_depth(exchange_id, ts);
CREATE TABLE IF NOT EXISTS t_leaderboard (
    ts REAL, period TEXT, rank INTEGER, profile_id TEXT, username TEXT, pnl REAL,
    trades INTEGER, volume REAL, raw TEXT
);
CREATE INDEX IF NOT EXISTS ix_lb_ts ON t_leaderboard(ts);
CREATE TABLE IF NOT EXISTS t_leaderboard_meta (
    ts REAL, period TEXT, total INTEGER, my_rank INTEGER, raw TEXT
);
CREATE TABLE IF NOT EXISTS t_portfolio (
    ts REAL, cash REAL, account_value REAL, holdings_value REAL, unrealized REAL, raw TEXT
);
CREATE TABLE IF NOT EXISTS t_positions (
    ts REAL, exchange_id TEXT, market_id TEXT, quantity REAL, avg_cost REAL,
    current_price REAL, raw TEXT
);
CREATE INDEX IF NOT EXISTS ix_pos_ts ON t_positions(ts);
CREATE TABLE IF NOT EXISTS t_orders (
    order_id TEXT PRIMARY KEY, exchange_id TEXT, side TEXT, action TEXT, price REAL,
    quantity REAL, open INTEGER, created_at TEXT, expiration TEXT, intent_id TEXT,
    raw TEXT, updated_at REAL
);
CREATE TABLE IF NOT EXISTS t_fills (
    fill_id TEXT PRIMARY KEY, order_id TEXT, exchange_id TEXT, market_id TEXT, price REAL,
    quantity REAL, side TEXT, filled_at TEXT, raw TEXT
);

-- kalshi (read-only) ----------------------------------------------------
CREATE TABLE IF NOT EXISTS k_events (
    event_ticker TEXT PRIMARY KEY, series_ticker TEXT, title TEXT, sub_title TEXT,
    category TEXT, mutually_exclusive INTEGER, raw TEXT, updated_at REAL
);
CREATE TABLE IF NOT EXISTS k_markets (
    ticker TEXT PRIMARY KEY, event_ticker TEXT, series_ticker TEXT, title TEXT,
    yes_sub_title TEXT, rules_primary TEXT, status TEXT, close_time TEXT, raw TEXT, updated_at REAL
);
CREATE TABLE IF NOT EXISTS k_quotes (
    ts REAL, ticker TEXT, yes_bid REAL, yes_ask REAL, bid_size REAL, ask_size REAL,
    last REAL, volume_24h REAL, open_interest REAL, status TEXT, result TEXT
);
CREATE INDEX IF NOT EXISTS ix_kq ON k_quotes(ticker, ts);
CREATE TABLE IF NOT EXISTS k_latest (
    ticker TEXT PRIMARY KEY, ts REAL, yes_bid REAL, yes_ask REAL, bid_size REAL, ask_size REAL,
    last REAL, volume_24h REAL, open_interest REAL, status TEXT, result TEXT
);

-- decisions --------------------------------------------------------------
CREATE TABLE IF NOT EXISTS fv_log (
    ts REAL, market_id TEXT, fv REAL, confidence TEXT, stale INTEGER, source TEXT,
    kalshi_ticker TEXT, kalshi_bid REAL, kalshi_ask REAL, age_s REAL, flags TEXT
);
CREATE INDEX IF NOT EXISTS ix_fv ON fv_log(market_id, ts);
CREATE TABLE IF NOT EXISTS intents (
    intent_id TEXT PRIMARY KEY, ts REAL, loop_id TEXT, strategy TEXT, market_id TEXT,
    exchange_id TEXT, kind TEXT, side TEXT, price REAL, qty INTEGER, ttl_s REAL,
    group_id TEXT, mode TEXT, status TEXT, fv REAL, fv_detail TEXT, book TEXT,
    sizing TEXT, reason TEXT, result TEXT, idempotency_key TEXT
);
CREATE INDEX IF NOT EXISTS ix_intents_ts ON intents(ts);
CREATE TABLE IF NOT EXISTS race_calls (
    kalshi_ticker TEXT PRIMARY KEY, called TEXT, first_seen REAL, confirmed_at REAL,
    consecutive INTEGER, last_mid REAL
);
-- realtime feed under validation (`sigcup realtime --shadow`): books land here, never in the trading cache
CREATE TABLE IF NOT EXISTS rt_shadow (
    ts REAL, exchange_id TEXT, market_id TEXT, as_of_seq INTEGER, as_of_at TEXT, bids TEXT, asks TEXT
);
CREATE INDEX IF NOT EXISTS ix_rt_shadow ON rt_shadow(exchange_id, as_of_seq);
-- what a strategy WOULD have done with other parameters (logged only, never executed)
CREATE TABLE IF NOT EXISTS counterfactuals (
    ts REAL, loop_id TEXT, name TEXT, market_id TEXT, exchange_id TEXT, side TEXT, price REAL,
    qty INTEGER, fv REAL, fv_conf TEXT, kalshi_spread REAL, fv_stale INTEGER, edge_pts REAL,
    book TEXT, reason TEXT
);
CREATE INDEX IF NOT EXISTS ix_cf ON counterfactuals(name, ts);
-- our fills rebuilt from our own orders (10-02 17:23 CT: the platform's fills feed froze): trades on arrival from the
-- placement results, resting fills from consecutive GET /orders reads (see Engine._own_maker_fills)
CREATE TABLE IF NOT EXISTS own_fills (
    fill_id TEXT PRIMARY KEY, ts REAL, exchange_id TEXT, side TEXT, price REAL, qty REAL, order_id TEXT, source TEXT
);
CREATE INDEX IF NOT EXISTS ix_own_fills_ts ON own_fills(ts);

-- paper ledger ---------------------------------------------------------------
CREATE TABLE IF NOT EXISTS paper_orders (
    order_id TEXT PRIMARY KEY, intent_id TEXT, ts REAL, market_id TEXT, exchange_id TEXT,
    side TEXT, price REAL, qty INTEGER, remaining INTEGER, expires_at REAL, status TEXT,
    strategy TEXT
);
CREATE TABLE IF NOT EXISTS paper_fills (
    id INTEGER PRIMARY KEY, ts REAL, order_id TEXT, intent_id TEXT, market_id TEXT,
    exchange_id TEXT, yes_qty REAL, price REAL, cash_delta REAL, reason TEXT, strategy TEXT
);
CREATE INDEX IF NOT EXISTS ix_pf_ex ON paper_fills(exchange_id);
CREATE TABLE IF NOT EXISTS daily (
    day TEXT PRIMARY KEY, mode TEXT, start_bankroll REAL, start_ts REAL, paused INTEGER DEFAULT 0,
    pause_reason TEXT
);
"""

RAW_SCHEMA = """
CREATE TABLE IF NOT EXISTS api_raw (
    id INTEGER PRIMARY KEY, ts REAL, service TEXT, process TEXT, method TEXT, url TEXT,
    req_body BLOB, status INTEGER, latency_ms REAL, resp_body BLOB, resp_bytes INTEGER, error TEXT
);
CREATE INDEX IF NOT EXISTS ix_raw_ts ON api_raw(ts);
"""


def connect(path: str | Path, *, schema: str = SCHEMA) -> sqlite3.Connection:
    """Open a WAL-mode connection usable across threads (callers serialize writes)."""
    path = Path(path)
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30.0, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.executescript(schema)
    return conn


class Store:
    """Thin helper around the main DB connection. Thread-safe for writes via a lock."""

    def __init__(self, conn: sqlite3.Connection, process: str = "main"):
        self.conn = conn
        self.process = process
        self.lock = threading.RLock()

    @classmethod
    def open(cls, path: str | Path, process: str = "main") -> "Store":
        return cls(connect(path), process)

    # -- generic -----------------------------------------------------------------
    def execute(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self.lock:
            return self.conn.execute(sql, tuple(params))

    def executemany(self, sql: str, rows: Iterable[Iterable[Any]]) -> None:
        with self.lock:
            self.conn.execute("BEGIN")
            try:
                self.conn.executemany(sql, [tuple(r) for r in rows])
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self.lock:
            return self.conn.execute(sql, tuple(params)).fetchall()

    def one(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Row | None:
        with self.lock:
            return self.conn.execute(sql, tuple(params)).fetchone()

    # -- kv ------------------------------------------------------------------------
    def kv_get(self, key: str, default: Any = None) -> Any:
        row = self.one("SELECT value FROM kv WHERE key=?", (key,))
        return default if row is None else json.loads(row["value"])

    def kv_set(self, key: str, value: Any) -> None:
        self.execute(
            "INSERT INTO kv(key,value,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, json.dumps(value), time.time()),
        )

    # -- logging / health ---------------------------------------------------------------
    def log(self, level: str, msg: str, **data: Any) -> None:
        self.execute(
            "INSERT INTO events_log(ts,process,level,msg,data) VALUES(?,?,?,?,?)",
            (time.time(), self.process, level, msg, json.dumps(data, default=str) if data else None),
        )

    def heartbeat(self, status: str = "ok", detail: Any = None, process: str | None = None) -> None:
        import os
        import socket

        self.execute(
            "INSERT INTO heartbeats(process,ts,pid,host,status,detail) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(process) DO UPDATE SET ts=excluded.ts, pid=excluded.pid, host=excluded.host, "
            "status=excluded.status, detail=excluded.detail",
            (
                process or self.process,
                time.time(),
                os.getpid(),
                socket.gethostname(),
                status,
                json.dumps(detail, default=str) if detail is not None else None,
            ),
        )


class RawLog:
    """Raw API response log in its own DB, bodies zlib-compressed."""

    def __init__(self, path: str | Path | None, process: str = "main"):
        self.process = process
        self.lock = threading.Lock()
        self.conn = connect(path, schema=RAW_SCHEMA) if path else None

    def record(
        self,
        *,
        service: str,
        method: str,
        url: str,
        req_body: Any,
        status: int | None,
        latency_ms: float,
        resp_text: str | None,
        error: str | None = None,
    ) -> None:
        if self.conn is None:
            return
        body = resp_text.encode("utf-8") if resp_text is not None else None
        req = json.dumps(req_body).encode("utf-8") if req_body is not None else None
        with self.lock:
            self.conn.execute(
                "INSERT INTO api_raw(ts,service,process,method,url,req_body,status,latency_ms,resp_body,resp_bytes,error)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    time.time(),
                    service,
                    self.process,
                    method,
                    url,
                    zlib.compress(req) if req else None,
                    status,
                    latency_ms,
                    zlib.compress(body) if body else None,
                    len(body) if body else 0,
                    error,
                ),
            )

    def prune(self, retention_days: float) -> int:
        if self.conn is None:
            return 0
        cutoff = time.time() - retention_days * 86400
        with self.lock:
            cur = self.conn.execute("DELETE FROM api_raw WHERE ts < ?", (cutoff,))
            return cur.rowcount

    @staticmethod
    def decode(blob: bytes | None) -> str | None:
        return zlib.decompress(blob).decode("utf-8") if blob else None
