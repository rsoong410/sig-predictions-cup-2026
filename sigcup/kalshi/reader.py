"""Read-only Kalshi market-data reader.

Hard rules (from the brief):
* READ-ONLY: the HTTP layer here can only issue GET requests; there is no order code.
* Never more than 1 request/second in any mode, across all processes: every request
  takes a token from one shared SQLite bucket ("kalshi:global", rate <= 1/s, no burst).
* Default cadence: one batched poll of all mapped tickers per minute.

Public market data needs no authentication. If a read-only key is configured
(kalshi.key_id + kalshi.private_key_path) requests are signed (RSA-PSS), which
Kalshi accepts on the same GET endpoints.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

import httpx

from ..config import KALSHI_MAX_RPS, KalshiCfg
from ..db import RawLog, Store
from ..ratelimit import Bucket, RateLimiter

log = logging.getLogger("sigcup.kalshi")

# Events we care about: 2026 general-election races and chamber control.
RACE_SERIES_RX = re.compile(
    r"^(SENATE[A-Z]{2}S?|KXSENATE[A-Z]{2}|GOVPARTY[A-Z]{2}|KXGOVPARTY[A-Z]{2}|HOUSE[A-Z]{2}(\d+|AL)|"
    r"HOUSEPARTY-?[A-Z]{2}\d+|KXHOUSERACE|KXHOUSE[A-Z]{2}\d+|CONTROL[HS])$"
)
YEAR_SUFFIX_RX = re.compile(r"-(26|2026)(NOV(\d{2})?)?$")
# Kalshi sometimes labels a 2026 race by its term start: GOVPARTYKS-27 ("In 2027") and
# GOVPARTYNH-28 ("In 2026") are both the 2026 elections; their rules say "pursuant to the
# 2026 election". 2028 races (SENATENC-28 "In 2028") must not match.
CANDIDATE_SUFFIX_RX = re.compile(r"-(26|2026|27|28)(NOV(\d{2})?)?$")


def is_2026_cycle(e: dict[str, Any]) -> bool:
    if YEAR_SUFFIX_RX.search(e.get("event_ticker", "")):
        return True
    if "2026" in (e.get("sub_title") or ""):
        return True
    return any("2026 election" in (m.get("rules_primary") or "") for m in e.get("markets") or [])


def _num(v: Any) -> float | None:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


@dataclass
class KQuote:
    ticker: str
    ts: float
    yes_bid: float | None
    yes_ask: float | None
    bid_size: float | None
    ask_size: float | None
    last: float | None
    volume_24h: float | None
    open_interest: float | None
    status: str | None
    result: str | None

    @property
    def mid(self) -> float | None:
        if self.yes_bid is None or self.yes_ask is None:
            return None
        return (self.yes_bid + self.yes_ask) / 2

    @property
    def spread(self) -> float | None:
        if self.yes_bid is None or self.yes_ask is None:
            return None
        return self.yes_ask - self.yes_bid


def parse_market_quote(m: dict[str, Any], ts: float) -> KQuote:
    """Kalshi now reports prices as *_dollars strings; older integer-cent fields are null."""

    def price(dollars_key: str, cents_key: str) -> float | None:
        v = _num(m.get(dollars_key))
        if v is None:
            c = _num(m.get(cents_key))
            v = c / 100.0 if c is not None else None
        return v

    bid = price("yes_bid_dollars", "yes_bid")
    ask = price("yes_ask_dollars", "yes_ask")
    # Kalshi shows an empty side as 0 (no bid) or 1.00 (no ask).
    if bid is not None and bid <= 0:
        bid = None
    if ask is not None and ask >= 1:
        ask = None
    return KQuote(
        ticker=m.get("ticker", ""),
        ts=ts,
        yes_bid=bid,
        yes_ask=ask,
        bid_size=_num(m.get("yes_bid_size_fp", m.get("yes_bid_size"))),
        ask_size=_num(m.get("yes_ask_size_fp", m.get("yes_ask_size"))),
        last=price("last_price_dollars", "last_price"),
        volume_24h=_num(m.get("volume_24h_fp", m.get("volume_24h"))),
        open_interest=_num(m.get("open_interest_fp", m.get("open_interest"))),
        status=m.get("status"),
        result=m.get("result") or None,
    )


class _Signer:
    def __init__(self, key_id: str, private_key_path: str):
        from cryptography.hazmat.primitives import serialization  # optional dependency

        self.key_id = key_id
        self.key = serialization.load_pem_private_key(Path(private_key_path).expanduser().read_bytes(), password=None)

    def headers(self, path: str) -> dict[str, str]:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding

        ts = str(int(time.time() * 1000))
        msg = (ts + "GET" + path).encode("utf-8")
        sig = self.key.sign(  # type: ignore[union-attr]
            msg,
            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
            hashes.SHA256(),
        )
        return {
            "KALSHI-ACCESS-KEY": self.key_id,
            "KALSHI-ACCESS-TIMESTAMP": ts,
            "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode(),
        }


class KalshiReader:
    def __init__(
        self,
        cfg: KalshiCfg,
        *,
        store: Store | None = None,
        limiter: RateLimiter | None = None,
        raw: RawLog | None = None,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.cfg = cfg
        self.store = store
        self.limiter = limiter
        self.raw = raw
        self.clock = clock
        rps = min(cfg.requests_per_second, KALSHI_MAX_RPS)
        # capacity 1: no bursts, so the 1 req/s ceiling holds over any window.
        self.bucket = Bucket("kalshi:global", rps, 1.0)
        self.http = httpx.Client(
            base_url=cfg.base_url.rstrip("/"),
            timeout=cfg.timeout_s,
            transport=transport,
            headers={"Accept": "application/json", "User-Agent": "sigcup-readonly/0.1"},
        )
        self._base_path = httpx.URL(cfg.base_url).path.rstrip("/")
        self.signer: _Signer | None = None
        self.auth_note = "public (no key configured)"
        # The VPS keeps the key outside the pushed config.toml: env vars win over the file.
        key_id = os.environ.get("SIGCUP_KALSHI_KEY_ID", "").strip() or cfg.key_id
        key_path = os.environ.get("SIGCUP_KALSHI_PRIVATE_KEY_PATH", "").strip() or cfg.private_key_path
        if key_id and key_path:
            try:
                self.signer = _Signer(key_id, key_path)
                self.auth_note = "signed with the read-only key"
            except Exception as e:  # market data is public: a bad key path must not stop the poller
                self.auth_note = f"public (key NOT loaded: {type(e).__name__})"
                log.warning("Kalshi key not loaded (%s: %s); reading public data unsigned", type(e).__name__, key_path)
                if store is not None:
                    store.log("WARN", "Kalshi key not loaded; reading public data unsigned",
                              error=type(e).__name__, path=str(key_path))
        self._last_request = 0.0
        self.stats = {"requests": 0, "errors": 0}

    def close(self) -> None:
        self.http.close()

    # ------------------------------------------------------------------ the only HTTP verb we have
    def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if self.limiter is not None:
            self.limiter.acquire([self.bucket])
        else:  # still never exceed the ceiling in-process
            gap = 1.0 / min(self.cfg.requests_per_second, KALSHI_MAX_RPS)
            wait = self._last_request + gap - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last_request = time.monotonic()
        headers = self.signer.headers(self._base_path + path) if self.signer else None
        t0 = time.perf_counter()
        status, text, err = None, None, None
        backoff = 1.0
        for attempt in range(4):
            try:
                r = self.http.get(path, params=params, headers=headers)
                status, text = r.status_code, r.text
                if status == 429 or status >= 500:
                    err = f"HTTP {status}"
                    time.sleep(backoff)
                    backoff *= 2
                    if self.limiter is not None:
                        self.limiter.acquire([self.bucket])
                    continue
                break
            except httpx.HTTPError as e:
                err = f"{type(e).__name__}: {e}"
                time.sleep(backoff)
                backoff *= 2
        self.stats["requests"] += 1
        if self.raw is not None:
            q = "&".join(f"{k}={v}" for k, v in (params or {}).items())
            self.raw.record(
                service="kalshi",
                method="GET",
                url=path + ("?" + q if q else ""),
                req_body=None,
                status=status,
                latency_ms=(time.perf_counter() - t0) * 1000,
                resp_text=text,
                error=err if status != 200 else None,
            )
        if status != 200 or text is None:
            self.stats["errors"] += 1
            raise RuntimeError(f"Kalshi GET {path} failed: {err or status}")
        return json.loads(text)

    # ------------------------------------------------------------------ discovery
    def discover(self, *, max_pages: int | None = None, progress: Callable[[str], None] | None = None) -> list[dict]:
        """Crawl open events (with nested markets) and keep 2026 race events. ~70 requests."""
        events: list[dict] = []
        cursor = None
        pages = max_pages or self.cfg.discovery_max_pages
        for page in range(pages):
            params: dict[str, Any] = {"status": "open", "limit": 200, "with_nested_markets": "true"}
            if cursor:
                params["cursor"] = cursor
            d = self._get("/events", params)
            batch = d.get("events") or []
            events.extend(e for e in batch if is_race_event(e))
            cursor = d.get("cursor")
            if progress:
                progress(f"page {page + 1}: {len(batch)} events, {len(events)} race events so far")
            if not cursor or not batch:
                break
        if self.store is not None:
            self.save_events(events)
        return events

    def save_events(self, events: Iterable[dict]) -> None:
        assert self.store is not None
        now = self.clock()
        ev_rows, mk_rows = [], []
        for e in events:
            ev_rows.append(
                (
                    e["event_ticker"],
                    e.get("series_ticker"),
                    e.get("title"),
                    e.get("sub_title"),
                    e.get("category"),
                    1 if e.get("mutually_exclusive") else 0,
                    json.dumps({k: v for k, v in e.items() if k != "markets"}),
                    now,
                )
            )
            for m in e.get("markets") or []:
                if not m.get("ticker"):
                    continue
                mk_rows.append(
                    (
                        m["ticker"],
                        e["event_ticker"],
                        e.get("series_ticker"),
                        m.get("title"),
                        m.get("yes_sub_title"),
                        m.get("rules_primary"),
                        m.get("status"),
                        m.get("close_time"),
                        json.dumps(m),
                        now,
                    )
                )
        self.store.executemany(
            "INSERT OR REPLACE INTO k_events(event_ticker,series_ticker,title,sub_title,category,mutually_exclusive,raw,updated_at)"
            " VALUES(?,?,?,?,?,?,?,?)",
            ev_rows,
        )
        self.store.executemany(
            "INSERT OR REPLACE INTO k_markets(ticker,event_ticker,series_ticker,title,yes_sub_title,rules_primary,status,close_time,raw,updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            mk_rows,
        )

    def load_events(self) -> list[dict]:
        """Events + nested markets as stored by the last discovery."""
        assert self.store is not None
        evs = {r["event_ticker"]: json.loads(r["raw"]) for r in self.store.query("SELECT event_ticker, raw FROM k_events")}
        for e in evs.values():
            e["markets"] = []
        for r in self.store.query("SELECT event_ticker, raw FROM k_markets"):
            if r["event_ticker"] in evs:
                evs[r["event_ticker"]]["markets"].append(json.loads(r["raw"]))
        return list(evs.values())

    # ------------------------------------------------------------------ quotes
    def fetch_quotes(self, tickers: Iterable[str]) -> dict[str, KQuote]:
        """Batched GET /markets?tickers=... ; returns latest quotes and stores them."""
        tickers = sorted({t for t in tickers if t})
        out: dict[str, KQuote] = {}
        size = max(1, min(self.cfg.batch_size, 200))
        for i in range(0, len(tickers), size):
            chunk = tickers[i : i + size]
            cursor = None
            for _ in range(5):
                params: dict[str, Any] = {"tickers": ",".join(chunk), "limit": 1000}
                if cursor:
                    params["cursor"] = cursor
                d = self._get("/markets", params)
                ts = self.clock()
                for m in d.get("markets") or []:
                    q = parse_market_quote(m, ts)
                    out[q.ticker] = q
                cursor = d.get("cursor")
                if not cursor:
                    break
        if self.store is not None and out:
            self.store_quotes(out.values())
        return out

    HISTORY_HEARTBEAT_S = 600.0

    def store_quotes(self, quotes: Iterable[KQuote]) -> None:
        """k_latest always; k_quotes history only on change (bid/ask/last/status/result) or every 10 min."""
        assert self.store is not None
        quotes = list(quotes)
        rows = [
            (q.ts, q.ticker, q.yes_bid, q.yes_ask, q.bid_size, q.ask_size, q.last, q.volume_24h, q.open_interest, q.status, q.result)
            for q in quotes
        ]
        prev = {r["ticker"]: r for r in self.store.query("SELECT ticker, ts, yes_bid, yes_ask, last, status, result FROM k_latest")}
        if not hasattr(self, "_hist_ts"):
            self._hist_ts: dict[str, float] = {}
        hist = []
        for q, row in zip(quotes, rows):
            p = prev.get(q.ticker)
            changed = p is None or (p["yes_bid"], p["yes_ask"], p["last"], p["status"], p["result"]) != (
                q.yes_bid, q.yes_ask, q.last, q.status, q.result)
            if changed or q.ts - self._hist_ts.get(q.ticker, 0.0) >= self.HISTORY_HEARTBEAT_S:
                hist.append(row)
                self._hist_ts[q.ticker] = q.ts
        if hist:
            self.store.executemany(
                "INSERT INTO k_quotes(ts,ticker,yes_bid,yes_ask,bid_size,ask_size,last,volume_24h,open_interest,status,result)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                hist,
            )
        self.store.executemany(
            "INSERT OR REPLACE INTO k_latest(ts,ticker,yes_bid,yes_ask,bid_size,ask_size,last,volume_24h,open_interest,status,result)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )


def is_race_event(e: dict[str, Any]) -> bool:
    """A 2026 general-election race or chamber-control event (needs nested markets for the rules check)."""
    if e.get("category") not in ("Elections", "Politics"):
        return False
    if not RACE_SERIES_RX.match(e.get("series_ticker", "")):
        return False
    if not CANDIDATE_SUFFIX_RX.search(e.get("event_ticker", "")):
        return False
    return is_2026_cycle(e)


def latest_quotes(store: Store, tickers: Iterable[str] | None = None) -> dict[str, KQuote]:
    rows = store.query("SELECT * FROM k_latest")
    want = set(tickers) if tickers is not None else None
    out = {}
    for r in rows:
        if want is not None and r["ticker"] not in want:
            continue
        out[r["ticker"]] = KQuote(
            r["ticker"], r["ts"], r["yes_bid"], r["yes_ask"], r["bid_size"], r["ask_size"], r["last"],
            r["volume_24h"], r["open_interest"], r["status"], r["result"],
        )
    return out
