"""Typed client for The Super Market API (https://sig.thesuper.market/api/v1).

* Every request passes the shared SQLite rate limiter (per-process share and the
  key-wide budget, separately for reads and writes; see MECHANICS §9).
* Every response is logged raw (zlib) to the raw DB.
* Retries follow the API's contract: 429 -> shared back-off for Retry-After;
  503 TX_CONFLICT/SERVICE_UNAVAILABLE -> exponential backoff; 502
  ORDER_STATUS_UNKNOWN -> retry with the same idempotency key; other 4xx raise.
* Order-mutating calls are impossible unless the client was built with
  allow_writes=True, which only the live executor does when LIVE=true.
"""

from __future__ import annotations

import hashlib
import json
import random
import re
import time
from typing import Any, Callable, Iterable, Iterator

import httpx

from ..config import TournamentCfg
from ..db import RawLog
from ..ratelimit import Bucket, RateLimiter
from .models import Book, Market, Order, OrderRequest, OrderResult, Position, TopOfBook

# Non-GET endpoints that never place or cancel anything (still count as writes server-side).
SAFE_WRITE_PATHS = ("/realtime/token",)


def _is_cancel(method: str, path: str) -> bool:
    p = path.split("?")[0].rstrip("/")
    return (method == "DELETE" and p.startswith("/orders/") and p.count("/") == 2) or \
        (method == "POST" and p == "/orders/cancel-all")
# Never failed fast just because OTHER endpoints are down (one backend, e.g. the order-book service,
# trips several endpoints at once); they keep full retries until their own breaker trips.
_CRITICAL = ("GET /orders", "POST /orders/cancel-all", "DELETE /orders/{n}")
_DIGITS = re.compile(r"\d+")  # ids in paths: one circuit breaker per endpoint, not per order/market


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, details: Any = None, body: Any = None):
        super().__init__(f"{status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message
        self.details = details
        self.body = body
        # True when an EARLIER attempt of this write may have been processed (network error, 5xx,
        # ORDER_STATUS_UNKNOWN) even if this final error looks definitive (e.g. a 429 on the retry).
        self.maybe_processed = False


class RateLimited(ApiError):
    pass


class InFlight(ApiError):
    """409 REQUEST_IN_FLIGHT: same idempotency key still executing. Retry later with the same key."""


class StatusUnknown(ApiError):
    """502 ORDER_STATUS_UNKNOWN after retries: the order may or may not exist."""


class WritesDisabled(RuntimeError):
    """Raised on any attempt to place/cancel orders through a read-only (paper) client."""


def key_fingerprint(api_key: str) -> str:
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:10] if api_key else "nokey"


class TournamentClient:
    def __init__(
        self,
        cfg: TournamentCfg,
        *,
        process: str = "tools",
        limiter: RateLimiter | None = None,
        raw: RawLog | None = None,
        allow_writes: bool = False,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        api_key: str | None = None,
        allow_cancels: bool = False,
    ):
        self.cfg = cfg
        self.process = process
        self.limiter = limiter
        self.raw = raw
        self.allow_writes = allow_writes
        # Cancel-only clients may cancel even with LIVE=false: a cancel can only reduce exposure, and
        # an order left resting after LIVE was switched back off must still be removable.
        self.allow_cancels = allow_cancels or allow_writes
        self.sleep = sleep
        self.api_key = api_key if api_key is not None else cfg.resolved_api_key()
        self.tournament_id = cfg.tournament_id or None
        self.slug = cfg.tournament_slug
        headers = {"Accept": "application/json", "User-Agent": "sigcup/0.1"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        self.http = httpx.Client(
            base_url=cfg.base_url.rstrip("/"), headers=headers, timeout=cfg.timeout_s, transport=transport
        )
        fp = key_fingerprint(self.api_key)
        rl = cfg.ratelimit
        self._rl = rl
        self._key_read_bucket = Bucket.per_minute(f"tsm:{fp}:reads", rl.global_reads_per_min, rl.burst)
        self._key_write_bucket = Bucket.per_minute(f"tsm:{fp}:writes", rl.global_writes_per_min, rl.burst)
        self._proc_read_bucket = Bucket.per_minute(
            f"tsm:{fp}:reads:{process}", rl.reads_per_min.get(process, 5), rl.burst
        )
        self._proc_write_bucket = Bucket.per_minute(
            f"tsm:{fp}:writes:{process}", rl.writes_per_min.get(process, 1), rl.burst
        )
        self.stats = {"reads": 0, "writes": 0, "errors": 0, "rate_limited": 0}
        self.read_lat: list[tuple[float, float]] = []  # (10-07 A35: the last 64 reads - when, how long in s)
        self._down: set[str] = set()  # endpoints whose circuit breaker is open, see _request

    # ------------------------------------------------------------------ transport
    def close(self) -> None:
        self.http.close()

    def _buckets(self, write: bool) -> list[Bucket]:
        if write:
            return [self._proc_write_bucket, self._key_write_bucket]
        return [self._proc_read_bucket, self._key_read_bucket]

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: Any = None,
        retry_unknown: bool = True,
        retry_rate_limited: bool = True,
        max_wait: float | None = 120.0,
        prepaid: bool = False,
        retries: int | None = None,
        timeout: float | None = None,
    ) -> Any:
        """retries: override cfg.max_retries (callers that retry on their next loop use few).

        Circuit breaker, per endpoint: once a request to an endpoint has exhausted its retries on
        5xx/network errors, later requests to it get a single attempt until it answers again. With two
        or more endpoints tripped (an outage, not one flaky endpoint) every request fails fast, so the
        loop and its STOP check keep turning instead of each call burning seconds of back-off. One
        flaky endpoint alone never takes the retries away from the others (e.g. GET /orders)."""
        method = method.upper()
        brk = method + " " + _DIGITS.sub("{n}", path)
        max_retries = self.cfg.max_retries if retries is None else retries
        if brk in self._down or (len(self._down) >= 2 and brk not in _CRITICAL):
            max_retries = 0
        write = method not in ("GET", "HEAD")
        if write and not self.allow_writes and not path.startswith(SAFE_WRITE_PATHS) \
                and not (self.allow_cancels and _is_cancel(method, path)):
            raise WritesDisabled(f"{method} {path} refused: client is read-only (paper mode / LIVE=false)")
        params = {k: v for k, v in (params or {}).items() if v is not None}
        attempts = 0
        backoff = 0.2
        maybe = False  # an attempt so far may have reached the matching engine

        def fail(exc: ApiError, uncertain_now: bool = False) -> ApiError:
            exc.maybe_processed = write and (maybe or uncertain_now)
            return exc

        while True:
            attempts += 1
            if self.limiter is not None and not (prepaid and attempts == 1):
                try:
                    self._acquire(write, max_wait)
                except ApiError as e:  # a too-long wait on a RETRY: an earlier attempt may have landed
                    raise fail(e)
            t0 = time.perf_counter()
            status: int | None = None
            text: str | None = None
            err: str | None = None
            try:
                kw = {"timeout": timeout} if timeout else {}  # (None would mean no timeout at all in httpx)
                resp = self.http.request(method, path, params=params or None, json=body, **kw)
                status = resp.status_code
                text = resp.text
            except httpx.HTTPError as e:  # network/timeouts
                err = f"{type(e).__name__}: {e}"
                resp = None
            latency = (time.perf_counter() - t0) * 1000
            if self.raw is not None:
                url = path + ("?" + "&".join(f"{k}={v}" for k, v in params.items()) if params else "")
                self.raw.record(
                    service="tsm",
                    method=method,
                    url=url,
                    req_body=body,
                    status=status,
                    latency_ms=latency,
                    resp_text=text,
                    error=err,
                )
            self.stats["writes" if write else "reads"] += 1
            if not write:
                self.read_lat.append((time.time(), latency / 1000.0))
                del self.read_lat[:-64]

            if resp is None:
                self.stats["errors"] += 1
                maybe = True  # the request may have been processed before the connection failed
                if attempts <= max_retries:
                    self.sleep(backoff + random.random() * backoff)
                    backoff *= 2
                    continue
                self._down.add(brk)
                raise fail(ApiError(0, "NETWORK", err or "network error"), True)

            if resp.status_code < 500:
                self._down.discard(brk)  # the endpoint answered
            if 200 <= resp.status_code < 300:
                if not text:
                    return {}
                try:
                    return resp.json()
                except json.JSONDecodeError:
                    return {"_text": text}

            payload: Any
            try:
                payload = resp.json()
            except json.JSONDecodeError:
                payload = {"_text": text}
            e = (payload or {}).get("error") if isinstance(payload, dict) else None
            code = (e or {}).get("code", f"HTTP_{resp.status_code}") if isinstance(e, dict) else f"HTTP_{resp.status_code}"
            message = (e or {}).get("message", text or "") if isinstance(e, dict) else (text or "")
            details = (e or {}).get("details") if isinstance(e, dict) else None
            self.stats["errors"] += 1

            if resp.status_code == 429:
                self.stats["rate_limited"] += 1
                retry_after = _retry_after(resp, default=60.0)
                if self.limiter is not None:
                    for b in self._buckets(write):
                        if b.name.count(":") == 2:  # key-wide bucket
                            self.limiter.penalize(b.name, retry_after)
                    if self._rl.backoff_reads_per_min and self._rl.backoff_s:
                        # add-on item 4e: any 429 holds every process's reads to 50/min for 10 min (alerted)
                        self.limiter.set_override(self._key_read_bucket.name, self._rl.backoff_reads_per_min,
                                                  self._rl.backoff_s)
                    if self._rl.backoff_writes_per_min and self._rl.backoff_s:
                        # 10-03 item 9: and the writes to 15/min for those 10 min (the key-wide write ceiling is 25)
                        self.limiter.set_override(self._key_write_bucket.name, self._rl.backoff_writes_per_min,
                                                  self._rl.backoff_s)
                if retry_rate_limited and attempts <= max_retries:
                    if self.limiter is None:
                        self.sleep(retry_after)
                    continue
                raise fail(RateLimited(429, code, message, details, payload))
            if resp.status_code == 409 and code == "REQUEST_IN_FLIGHT":
                raise fail(InFlight(409, code, message, details, payload), True)
            if resp.status_code >= 500:
                maybe = True
            if resp.status_code == 502 and code == "ORDER_STATUS_UNKNOWN":
                if retry_unknown and attempts <= max_retries:
                    self.sleep(backoff + random.random() * backoff)
                    backoff *= 2
                    continue
                raise fail(StatusUnknown(502, code, message, details, payload), True)
            if resp.status_code in (500, 502, 503, 504):
                ra = _retry_after(resp, default=None)
                if attempts <= max_retries:
                    self.sleep(ra if ra is not None else backoff + random.random() * backoff)
                    backoff *= 2
                    continue
                self._down.add(brk)
            raise fail(ApiError(resp.status_code, code, message, details, payload))

    def _get(self, path: str, **params: Any) -> Any:
        return self._request("GET", path, params=params)

    def _paged(self, path: str, params: dict[str, Any], *, key: str = "data", max_pages: int = 50) -> Iterator[dict]:
        cursor = None
        for _ in range(max_pages):
            p = dict(params)
            if cursor:
                p["cursor"] = cursor
            d = self._request("GET", path, params=p)
            for row in d.get(key) or []:
                yield row
            pag = d.get("pagination") or {}
            cursor = pag.get("nextCursor")
            if not pag.get("hasMore") or not cursor:
                return

    # ------------------------------------------------------------------ reads
    def account(self) -> dict:
        return self._get("/account")

    def tournaments(self) -> list[dict]:
        return list(self._get("/tournaments", status="any", limit=100).get("data") or [])

    def tournament(self, slug: str | None = None) -> dict:
        return self._get(f"/tournaments/{slug or self.slug}")

    def resolve_tournament_id(self) -> str | None:
        t = self.tournament()
        self.tournament_id = t.get("id") or self.tournament_id
        return self.tournament_id

    def list_markets(self, status: str = "open") -> list[Market]:
        rows = self._paged("/markets", {"tournamentId": self.tournament_id, "status": status, "limit": 100})
        return [Market.from_api(r, self.tournament_id) for r in rows]

    def market_orderbook(self, market_id: str, depth: int = 20) -> list[Book]:
        d = self._get(f"/markets/{market_id}/orderbook", tournamentId=self.tournament_id, depth=depth)
        books_src = d.get("exchanges") or []
        if self.tournament_id:
            for ctx in d.get("contexts") or []:
                t = ctx.get("tournament") or {}
                if t.get("id") == self.tournament_id and ctx.get("orderbook"):
                    books_src = ctx["orderbook"].get("exchanges") or books_src
        return [Book.from_api(b, market_id=str(market_id)) for b in books_src]

    def exchange_orderbook(self, exchange_id: str, depth: int = 20) -> Book:
        d = self._get(f"/exchanges/{exchange_id}/orderbook", tournamentId=self.tournament_id, depth=depth)
        return Book.from_api(d)

    def bulk_prices(self, exchange_ids: Iterable[str]) -> dict[str, TopOfBook]:
        ids = [str(x) for x in exchange_ids]
        out: dict[str, TopOfBook] = {}
        for i in range(0, len(ids), 100):
            chunk = ids[i : i + 100]
            d = self._get("/exchanges/prices", ids=",".join(chunk), tournamentId=self.tournament_id)
            for row in d.get("data") or []:
                tob = TopOfBook.from_api(row)
                out[tob.exchange_id] = tob
        return out

    def trades(self, exchange_id: str, limit: int = 50) -> list[dict]:
        d = self._get(f"/exchanges/{exchange_id}/trades", tournamentId=self.tournament_id, limit=limit)
        return list(d.get("data") or [])

    def open_orders(self) -> list[Order]:
        rows = self._paged("/orders", {"status": "open", "tournamentId": self.tournament_id, "limit": 200})
        return [Order.from_api(r) for r in rows]

    def get_order(self, order_id: str) -> Order:
        return Order.from_api(self._get(f"/orders/{order_id}"))

    def positions(self) -> list[Position]:
        d = self._get(f"/tournaments/{self.slug}/portfolio/positions")
        return [Position.from_api(p) for p in d.get("positions") or []]

    def pnl(self, period: str = "all") -> dict:
        return self._get(f"/tournaments/{self.slug}/portfolio/pnl", period=period)

    def fills(self, limit: int = 200, max_pages: int = 5) -> list[dict]:
        return list(
            self._paged("/portfolio/fills", {"tournamentId": self.tournament_id, "limit": limit}, max_pages=max_pages)
        )

    def leaderboard(self, period: str = "all", limit: int = 100, offset: int = 0) -> dict:
        return self._get(f"/tournaments/{self.slug}/leaderboard", period=period, limit=limit, offset=offset)

    def relationships(self, market_id: str | None = None) -> list[dict]:
        return list(
            self._paged("/relationships", {"tournamentId": self.tournament_id, "marketId": market_id, "limit": 200})
        )

    def constraint_violations(self) -> dict:
        return self._get("/relationships/constraints", tournamentId=self.tournament_id, violationsOnly="true")

    def realtime_token(self) -> dict:
        return self._request("POST", "/realtime/token")

    # ------------------------------------------------------------------ writes (live only)
    def _require_writes(self) -> None:
        if not self.allow_writes:
            raise WritesDisabled("order placement/cancellation requires LIVE=true (client is read-only)")

    def acquire_write(self, max_wait: float | None = 120.0) -> None:
        """Wait for one write token now, so the caller can stamp expiries AFTER any rate-limit wait
        and then send with prepaid=True."""
        self._require_writes()
        if self.limiter is not None:
            self._acquire(True, max_wait)

    def _acquire(self, write: bool, max_wait: float | None) -> None:
        """Rate-limiter wait. Too long a wait surfaces as RateLimited (an ApiError, nothing was sent),
        so every caller's ApiError handling covers it instead of a bare TimeoutError ending a loop."""
        assert self.limiter is not None
        try:
            self.limiter.acquire(self._buckets(write), max_wait=max_wait)
        except TimeoutError as e:
            raise RateLimited(429, "LOCAL_RATE_LIMIT_WAIT", str(e)) from e

    def place_order(self, req: OrderRequest, prepaid: bool = False) -> OrderResult:
        self._require_writes()
        if req.price is None:
            raise ValueError("market orders are disabled in this toolkit; always send a limit price")
        if req.tournament_id is None:
            req.tournament_id = self.tournament_id
        # no automatic 429 retry: a placement replayed 60 s later carries a stale decision/expiry
        d = self._request("POST", "/orders", body=req.to_api(), retry_rate_limited=False, prepaid=prepaid)
        return OrderResult.from_api(d)

    def place_batch(self, reqs: list[OrderRequest], idempotency_key: str, prepaid: bool = False,
                    timeout: float | None = None) -> list[dict]:
        """Best-effort batch (<=50). Returns per-item results [{index, ok, status, data}]."""
        self._require_writes()
        if not 1 <= len(reqs) <= 50:
            raise ValueError("batch size must be 1..50")
        for r in reqs:
            if r.price is None:
                raise ValueError("market orders are disabled in this toolkit")
            if r.tournament_id is None:
                r.tournament_id = self.tournament_id
        body = {"idempotencyKey": idempotency_key, "orders": [r.to_api(include_key=False) for r in reqs]}
        try:
            d = self._request("POST", "/orders/batch", body=body, retry_rate_limited=False, prepaid=prepaid,
                              timeout=timeout)
        except ApiError as e:
            if e.status in (207, 422) and isinstance(e.body, dict):
                return list(e.body.get("results") or [])
            raise
        return list(d.get("results") or [])

    def place_multi_leg(self, legs: list[OrderRequest], idempotency_key: str, prepaid: bool = False) -> list[OrderResult]:
        """Atomic placement of up to 10 legs (all placed or none). Fills are not guaranteed."""
        self._require_writes()
        if not 1 <= len(legs) <= 10:
            raise ValueError("multi-leg size must be 1..10")
        for r in legs:
            if r.price is None:
                raise ValueError("market orders are disabled in this toolkit")
            if r.tournament_id is None:
                r.tournament_id = self.tournament_id
        body = {"idempotencyKey": idempotency_key, "legs": [r.to_api(include_key=False) for r in legs]}
        d = self._request("POST", "/orders/multi-leg", body=body, retry_rate_limited=False, prepaid=prepaid)
        return [OrderResult.from_api(x.get("data") or {}) for x in d.get("results") or []]

    def _require_cancels(self) -> None:
        if not self.allow_cancels:
            raise WritesDisabled("cancelling needs a cancel-capable client (App.tournament(allow_cancels=True))")

    def cancel_order(self, order_id: str) -> dict:
        self._require_cancels()
        try:
            return self._request("DELETE", f"/orders/{order_id}")
        except ApiError as e:
            if e.status == 409:  # already closed (filled or cancelled)
                return {"orderId": order_id, "alreadyClosed": True}
            raise

    def cancel_all(self, *, exchange_id: str | None = None, market_id: str | None = None, attempts: int = 6,
                   retries: int | None = None) -> int:
        """Cancel our open orders in the tournament (optionally one exchange/market). Retries 503 until 200.
        Allowed on a cancel-only client too (LIVE=false).

        The engine's protective calls (STOP, pause, blind, stale feed) pass attempts=2, retries=1: they
        are retried on the next loop anyway, and a long retry chain in an outage would stall the loop
        (and the STOP check) for minutes while draining the key's write budget (review round 4, #2)."""
        self._require_cancels()
        body: dict[str, Any] = {"tournamentId": self.tournament_id}
        if exchange_id:
            body["exchangeId"] = str(exchange_id)
        if market_id:
            body["marketId"] = str(market_id)
        total = 0
        if "POST /orders/cancel-all" in self._down:
            attempts = 1  # its breaker is open: one probe per call, the caller's next loop retries
        for _ in range(attempts):
            try:
                d = self._request("POST", "/orders/cancel-all", body=body, retries=retries)
                return total + int(d.get("cancelled") or 0)
            except ApiError as e:
                if e.status == 503:
                    total += int(((e.details or {}) if isinstance(e.details, dict) else {}).get("cancelled") or 0)
                    self.sleep(1.0)
                    continue
                raise
        raise ApiError(503, "CANCEL_INCOMPLETE", "cancel-all did not confirm after retries")


def _retry_after(resp: httpx.Response, default: float | None) -> float | None:
    v = resp.headers.get("Retry-After")
    if v is None:
        return default
    try:
        return float(v)
    except ValueError:
        return default
