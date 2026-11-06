"""Kalshi poller process: refresh quotes for every mapped ticker (and its event siblings).

Default once per minute; every 5 s in election-night mode. All requests share the
"kalshi:global" bucket (<= 1 req/s, no burst), so running this alongside anything else
that reads Kalshi can never exceed the account-wide ceiling.
"""

from __future__ import annotations

import logging
import time
from typing import Callable

from ..config import Config
from ..db import Store
from ..mapping import NO_MAPPING, read_mapping
from .reader import KalshiReader

log = logging.getLogger("sigcup.kalshi")


def tickers_to_poll(cfg: Config, store: Store) -> list[str]:
    rows = read_mapping(cfg.path(cfg.fv.mapping_file))
    tickers = {r.kalshi_ticker for r in rows if r.kalshi_ticker and r.kalshi_ticker.upper() not in NO_MAPPING}
    events = {r.kalshi_event for r in rows if r.kalshi_event}
    if events:
        q = f"SELECT ticker FROM k_markets WHERE event_ticker IN ({','.join('?' * len(events))})"
        tickers |= {r["ticker"] for r in store.query(q, list(events))}
    return sorted(tickers)


def poll_interval(cfg: Config, election_night: bool | None = None) -> float:
    en = cfg.is_election_night if election_night is None else election_night
    return cfg.election_night.kalshi_poll_s if en else cfg.kalshi.poll_interval_s


def run_poller(
    cfg: Config,
    store: Store,
    reader: KalshiReader,
    *,
    once: bool = False,
    election_night: bool | None = None,
    interval: float | None = None,
    sleep: Callable[[float], None] = time.sleep,
    should_exit: Callable[[], bool] = lambda: False,
) -> None:
    from ..engine import BlackoutExit, check_blackout

    while True:
        t0 = time.time()
        inside, _ = check_blackout(cfg, t0)
        if inside:
            store.log("WARN", "laptop blackout window: kalshi poller exiting")
            raise BlackoutExit("laptop blackout window: exiting")
        tickers = tickers_to_poll(cfg, store)
        status, detail = "ok", {}
        if not tickers:
            status, detail = "idle", {"why": "no mapped tickers (run `sigcup map` first)"}
        else:
            try:
                quotes = reader.fetch_quotes(tickers)
                detail = {"tickers": len(tickers), "quotes": len(quotes), "requests": reader.stats["requests"]}
            except Exception as e:  # keep the loop alive; staleness shows in FV
                status, detail = "error", {"error": str(e)}
                log.warning("kalshi poll failed: %s", e)
        iv = interval if interval is not None else poll_interval(cfg, election_night)
        detail["interval_s"] = iv
        store.heartbeat(status, detail, process="kalshi")
        if once or should_exit():
            return
        sleep(max(0.5, iv - (time.time() - t0)))
