"""Tournament market data with SQLite as the shared cache between processes.

The read budget (100/min/key) cannot cover 237 order books every few seconds, so:
* top of book for every exchange comes from GET /exchanges/prices (100 per read, no sizes);
* full depth comes from GET /markets/{id}/orderbook, fetched selectively;
* whatever any process fetched is written to *_latest tables (one row per exchange) and,
  when it changed, appended to the history tables. Other processes reuse a fresh enough
  snapshot instead of spending their own reads.
"""

from __future__ import annotations

import json
import time
from typing import Callable, Iterable

from .db import Store
from .tournament.client import TournamentClient
from .tournament.models import Book, Level, Market, TopOfBook

HEARTBEAT_ROW_S = 600.0  # write an unchanged top-of-book row at least this often (proves liveness)


class MarketData:
    def __init__(self, store: Store, client: TournamentClient | None = None, *, clock: Callable[[], float] = time.time):
        self.store = store
        self.client = client
        self.clock = clock

    # ------------------------------------------------------------------ markets
    def save_markets(self, markets: Iterable[Market]) -> None:
        now = self.clock()
        rows = []
        for m in markets:
            ex = m.exchanges[0] if m.exchanges else None
            rows.append((m.market_id, m.exchange_id, m.title, m.status, m.category, m.settlement_date, m.settled_with,
                         ex.latest_price if ex else None, ex.initial_price if ex else None, json.dumps(m.raw, default=str), now))
        self.store.executemany(
            "INSERT OR REPLACE INTO t_markets(market_id,exchange_id,title,status,category,settlement_date,settled_with,"
            "latest_price,initial_price,raw,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )

    def load_markets(self) -> list[Market]:
        from .tournament.models import Exchange

        out = []
        for r in self.store.query("SELECT * FROM t_markets ORDER BY CAST(market_id AS INTEGER)"):
            m = Market(r["market_id"], r["title"] or "", r["status"] or "open", [r["category"] or ""],
                       r["settlement_date"], r["settled_with"], False,
                       [Exchange(r["exchange_id"], "YES", r["latest_price"], r["initial_price"])], {})
            out.append(m)
        return out

    def markets_age(self) -> float:
        row = self.store.one("SELECT MAX(updated_at) AS t FROM t_markets")
        return float("inf") if not row or row["t"] is None else self.clock() - row["t"]

    def refresh_markets(self, max_age: float = 1800.0) -> list[Market]:
        if self.client is not None and (self.markets_age() > max_age):
            ms = self.client.list_markets(status="any")
            if ms:
                self.save_markets(ms)
        return self.load_markets()

    # ------------------------------------------------------------------ tops
    def record_tops(self, tops: dict[str, TopOfBook], source: str = "rest") -> int:
        """Upsert latest; append history only on change (or every HEARTBEAT_ROW_S). Returns rows appended."""
        now = self.clock()
        prev = {r["exchange_id"]: r for r in self.store.query("SELECT * FROM t_book_top_latest")}
        hist, latest = [], []
        for ex, t in tops.items():
            p = prev.get(ex)
            changed = p is None or (p["best_bid"], p["best_ask"], p["last"]) != (t.best_bid, t.best_ask, t.last)
            # changed_ts = when we last appended a history row for this exchange
            due = p is None or now - (p["changed_ts"] or 0) >= HEARTBEAT_ROW_S
            write_hist = changed or due
            latest.append((ex, now, t.market_id, t.best_bid, t.best_ask, t.last, t.spread, source,
                           now if write_hist else p["changed_ts"]))
            if write_hist:
                hist.append((now, ex, t.market_id, t.best_bid, t.best_ask, t.last, t.spread, source))
        self.store.executemany(
            "INSERT OR REPLACE INTO t_book_top_latest(exchange_id,ts,market_id,best_bid,best_ask,last,spread,source,changed_ts)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            latest,
        )
        if hist:
            self.store.executemany(
                "INSERT INTO t_book_top(ts,exchange_id,market_id,best_bid,best_ask,last,spread,source) VALUES(?,?,?,?,?,?,?,?)",
                hist,
            )
        return len(hist)

    def latest_tops(self, max_age: float | None = None) -> dict[str, TopOfBook]:
        now = self.clock()
        out = {}
        for r in self.store.query("SELECT * FROM t_book_top_latest"):
            if max_age is not None and now - r["ts"] > max_age:
                continue
            out[r["exchange_id"]] = TopOfBook(r["exchange_id"], r["market_id"], r["best_bid"], r["best_ask"], r["last"],
                                              r["spread"], r["ts"])
        return out

    def tops(self, exchange_ids: list[str], max_age: float) -> dict[str, TopOfBook]:
        """Fresh-enough cached tops, fetching (and recording) when the cache is stale."""
        cached = self.latest_tops(max_age)
        missing = [e for e in exchange_ids if e not in cached]
        if missing and self.client is not None:
            fetched = self.client.bulk_prices(missing if len(missing) < len(exchange_ids) else exchange_ids)
            now = self.clock()
            for t in fetched.values():
                t.ts = now  # one clock for every comparison (tests inject a fake clock)
            self.record_tops(fetched)
            cached.update(fetched)
        return cached

    # ------------------------------------------------------------------ depth
    def record_depth(self, books: Iterable[Book], source: str = "rest") -> int:
        now = self.clock()
        n = 0
        for b in books:
            bids = json.dumps([[lv.price, lv.quantity] for lv in b.bids])
            asks = json.dumps([[lv.price, lv.quantity] for lv in b.asks])
            p = self.store.one("SELECT bids, asks, changed_ts FROM t_book_depth_latest WHERE exchange_id=?", (b.exchange_id,))
            changed = p is None or p["bids"] != bids or p["asks"] != asks
            self.store.execute(
                "INSERT OR REPLACE INTO t_book_depth_latest(exchange_id,ts,market_id,as_of_seq,as_of_at,bids,asks,source,changed_ts)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (b.exchange_id, now, b.market_id, b.as_of_seq, b.as_of_at, bids, asks, source,
                 now if changed else p["changed_ts"]),
            )
            if changed:
                self.store.execute(
                    "INSERT INTO t_book_depth(ts,market_id,exchange_id,as_of_seq,as_of_at,bids,asks,source) VALUES(?,?,?,?,?,?,?,?)",
                    (now, b.market_id, b.exchange_id, b.as_of_seq, b.as_of_at, bids, asks, source),
                )
                n += 1
            # Deliberately NOT refreshing the top-of-book cache here: depth carries no last-trade
            # price, and refreshing tops' timestamp would hide a stale `last` (paper fills rely on it).
        return n

    def _last(self, ex: str) -> float | None:
        r = self.store.one("SELECT last FROM t_book_top_latest WHERE exchange_id=?", (ex,))
        return r["last"] if r else None

    def latest_depth(self, max_age: float | None = None) -> dict[str, Book]:
        now = self.clock()
        out = {}
        # With max_age, SQLite skips the clearly stale rows (the sniper asks every 2 s); the check below decides.
        rows = (self.store.query("SELECT * FROM t_book_depth_latest") if max_age is None else
                self.store.query("SELECT * FROM t_book_depth_latest WHERE ts >= ?", (now - max_age - 1.0,)))
        for r in rows:
            if max_age is not None and now - r["ts"] > max_age:
                continue
            b = Book(r["exchange_id"], r["market_id"], [Level(p, q) for p, q in json.loads(r["bids"])],
                     [Level(p, q) for p, q in json.loads(r["asks"])], r["as_of_seq"], r["as_of_at"], r["ts"], r["source"])
            out[r["exchange_id"]] = b
        return out

    def fetch_depth(self, market_id: str, depth: int = 20) -> list[Book]:
        if self.client is None:
            return []
        books = self.client.market_orderbook(market_id, depth=depth)
        for b in books:
            b.ts = self.clock()
        self.record_depth(books)
        return books


def book_from_top(t: TopOfBook) -> Book:
    """A size-less book from a bulk price row. Sizes are unknown (0): strategies will not size off it."""
    return Book(t.exchange_id, t.market_id,
                [Level(t.best_bid, 0.0)] if t.best_bid is not None else [],
                [Level(t.best_ask, 0.0)] if t.best_ask is not None else [], ts=t.ts, source="top-only")
