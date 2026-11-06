"""Wiring: build stores, limiter and clients from a Config for a named process."""

from __future__ import annotations

import logging
import sys
from dataclasses import dataclass, field
from typing import Any

import httpx

from .config import Config
from .db import RawLog, Store, connect
from .kalshi.reader import KalshiReader
from .ratelimit import RateLimiter
from .tournament.client import TournamentClient


@dataclass
class App:
    cfg: Config
    process: str
    store: Store
    raw: RawLog
    limiter: RateLimiter
    _clients: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def build(cls, cfg: Config, process: str) -> "App":
        store = Store.open(cfg.path(cfg.general.db_path), process=process)
        raw = RawLog(cfg.path(cfg.general.raw_db_path), process=process)
        lconn = connect(cfg.path(cfg.general.db_path))
        if cfg.general.db_secure_delete_off:  # 10-08 A46: deleted pages to the free list, not zeroed
            for c_ in (store.conn, raw.conn, lconn):
                if c_ is not None:
                    c_.execute("PRAGMA secure_delete=OFF")
        limiter = RateLimiter(lconn)  # dedicated connection
        setup_logging(cfg.general.log_level)
        attach_sqlite_log(store)
        return cls(cfg, process, store, raw, limiter)

    def tournament(self, *, allow_writes: bool = False, allow_cancels: bool = False,
                   transport: httpx.BaseTransport | None = None) -> TournamentClient:
        """allow_cancels: cancel-only (no placements), allowed even with LIVE=false."""
        if allow_writes and not self.cfg.trading.live:
            raise RuntimeError("refusing to build a write-enabled tournament client while trading.live = false")
        key = f"tsm:{allow_writes}:{allow_cancels}"
        if key not in self._clients:
            self._clients[key] = TournamentClient(
                self.cfg.tournament,
                process=self.process,
                limiter=self.limiter,
                raw=self.raw,
                allow_writes=allow_writes,
                allow_cancels=allow_cancels,
                transport=transport,
            )
        return self._clients[key]

    def kalshi(self, transport: httpx.BaseTransport | None = None) -> KalshiReader:
        if "kalshi" not in self._clients:
            self._clients["kalshi"] = KalshiReader(
                self.cfg.kalshi, store=self.store, limiter=self.limiter, raw=self.raw, transport=transport
            )
        return self._clients["kalshi"]


class SqliteLogHandler(logging.Handler):
    """Mirror sigcup log records (INFO and up) into events_log, so all logs live in SQLite."""

    def __init__(self, store, level=logging.INFO):
        super().__init__(level)
        self.store = store

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if not record.name.startswith("sigcup"):
                return
            self.store.execute(
                "INSERT INTO events_log(ts,process,level,msg,data) VALUES(?,?,?,?,?)",
                (record.created, self.store.process, record.levelname, record.getMessage()[:2000],
                 None if not record.exc_info else self.formatException(record.exc_info)[:4000]),
            )
        except Exception:  # logging must never break the bot
            pass

    def formatException(self, ei) -> str:  # noqa: N802
        return logging.Formatter().formatException(ei)


def attach_sqlite_log(store) -> None:
    root = logging.getLogger()
    if not any(isinstance(h, SqliteLogHandler) for h in root.handlers):
        root.addHandler(SqliteLogHandler(store))


def setup_logging(level: str = "INFO") -> None:
    root = logging.getLogger()
    if root.handlers:
        return
    h = logging.StreamHandler(sys.stderr)
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s", "%H:%M:%S"))
    root.addHandler(h)
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    logging.getLogger("httpx").setLevel(logging.WARNING)
