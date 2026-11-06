"""In-memory simulation of the tournament exchange, served through an httpx transport.

The real TournamentClient talks to it exactly as it would talk to the live API,
so tests exercise request building, response parsing, pagination, errors and
rate limits. Behaviour follows MECHANICS.md:
* YES-normalized books, 0.005 tick, limit + market orders, expirationDate;
* selling without holding == buying the complement; opposite buys net and pay 1 per pair;
* self-trade prevention: fill others, cancel the crossing remainder;
* idempotency keys replay identical requests and 409 on payload mismatch;
* optional per-minute read/write limits returning 429 + Retry-After: 60.
Other participants are simulated with `submit_other`.
"""

from __future__ import annotations

import itertools
import json
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import parse_qs

import httpx

from ..prices import on_grid

ME = "me"


@dataclass
class SimOrder:
    order_id: int
    owner: str
    exchange_id: str
    is_yes_bid: bool
    yes_price: float  # 1.0 / 0.0 sentinel for market orders never rests
    qty: int
    remaining: int
    ts: float
    side: str
    action: str
    expires_at: float | None = None
    open: bool = True
    reason: str | None = None


@dataclass
class SimMarket:
    market_id: str
    exchange_id: str
    title: str
    category: str = "Election Outcome"
    status: str = "open"
    settlement_date: str = "2026-11-04T17:00:00.000Z"
    settled_with: str | None = None
    latest_price: float | None = None
    initial_price: float = 0.5
    trades: list[dict] = field(default_factory=list)


class SimExchange:
    def __init__(
        self,
        *,
        tournament_id: str = "00000000-0000-0000-0000-000000000000",  # placeholder id (the simulated tournament)
        slug: str = "midterm-elections",
        cash: float = 100_000.0,
        clock: Callable[[], float] = time.time,
        read_limit_per_min: int | None = None,
        write_limit_per_min: int | None = None,
    ):
        self.tournament_id = tournament_id
        self.slug = slug
        self.cash = cash
        self.initial_cash = cash
        self.clock = clock
        self.markets: dict[str, SimMarket] = {}
        self.by_exchange: dict[str, SimMarket] = {}
        self.orders: dict[int, SimOrder] = {}
        self.positions: dict[str, int] = {}  # exchange -> signed YES qty
        self.cost: dict[str, float] = {}  # exchange -> cost basis of the open position
        self.fills: list[dict] = []
        self.ids = itertools.count(1001)
        self.fill_ids = itertools.count(1)
        self.idem: dict[str, tuple[str, int, Any]] = {}
        self.read_limit = read_limit_per_min
        self.write_limit = write_limit_per_min
        self.req_log: list[tuple[float, str, str]] = []
        self.calls: list[tuple[str, str, Any]] = []
        self.leaderboard_rows: list[dict] = []
        self.lock = threading.RLock()

    # ------------------------------------------------------------------ setup
    def add_market(self, market_id: str, exchange_id: str, title: str, category: str = "Election Outcome") -> SimMarket:
        m = SimMarket(str(market_id), str(exchange_id), title, category)
        self.markets[m.market_id] = m
        self.by_exchange[m.exchange_id] = m
        return m

    def seed_quote(self, exchange_id: str, bid: float | None, ask: float | None, size: int = 100, owner: str = "sig") -> None:
        if bid is not None:
            self._rest(owner, str(exchange_id), True, bid, size, "yes", "buy")
        if ask is not None:
            self._rest(owner, str(exchange_id), False, ask, size, "yes", "sell")

    def _rest(self, owner: str, ex: str, is_yes_bid: bool, price: float, qty: int, side: str, action: str,
              expires_at: float | None = None) -> SimOrder:
        o = SimOrder(next(self.ids), owner, ex, is_yes_bid, round(price, 3), qty, qty, self.clock(), side, action, expires_at)
        self.orders[o.order_id] = o
        return o

    # ------------------------------------------------------------------ book
    def _expire(self) -> None:
        now = self.clock()
        for o in self.orders.values():
            if o.open and o.expires_at is not None and now >= o.expires_at:
                o.open = False
                o.reason = "Expired"

    def resting(self, ex: str) -> tuple[list[SimOrder], list[SimOrder]]:
        self._expire()
        live = [o for o in self.orders.values() if o.open and o.exchange_id == ex and o.remaining > 0]
        bids = sorted([o for o in live if o.is_yes_bid], key=lambda o: (-o.yes_price, o.ts, o.order_id))
        asks = sorted([o for o in live if not o.is_yes_bid], key=lambda o: (o.yes_price, o.ts, o.order_id))
        return bids, asks

    def book_levels(self, ex: str, depth: int = 20) -> tuple[list[dict], list[dict]]:
        bids, asks = self.resting(ex)

        def agg(orders: list[SimOrder]) -> list[dict]:
            out: dict[float, float] = {}
            for o in orders:
                out[o.yes_price] = out.get(o.yes_price, 0) + o.remaining
            return [{"price": p, "quantity": q} for p, q in out.items()][:depth]

        return agg(bids), agg(asks)

    # ------------------------------------------------------------------ matching
    def _apply_fill(self, owner: str, ex: str, yes_buy: bool, yes_price: float, qty: int) -> None:
        if owner != ME:
            return
        x = self.positions.get(ex, 0)
        if yes_buy:
            self.cash -= qty * yes_price
            k = min(qty, max(-x, 0))
            self.cash += k  # cancelled pairs pay 1 each immediately
            new_x = x + qty
        else:
            self.cash -= qty * (1 - yes_price)
            k = min(qty, max(x, 0))
            self.cash += k
            new_x = x - qty
        # cost basis bookkeeping (average cost in side-relative price)
        if (x >= 0 and new_x > 0) or (x <= 0 and new_x < 0):
            same_dir = (yes_buy and x >= 0) or ((not yes_buy) and x <= 0)
            if same_dir:
                self.cost[ex] = self.cost.get(ex, 0.0) + qty * (yes_price if yes_buy else 1 - yes_price)
            else:
                remaining = abs(new_x)
                prev = abs(x)
                self.cost[ex] = self.cost.get(ex, 0.0) * (remaining / prev) if prev else 0.0
        else:
            remaining = abs(new_x)
            self.cost[ex] = remaining * (yes_price if yes_buy else 1 - yes_price) if remaining else 0.0
        self.positions[ex] = new_x

    def _record_trade(self, ex: str, price: float, qty: int, taker_yes_buy: bool, maker: SimOrder, taker_owner: str,
                      taker_order_id: int | None) -> None:
        m = self.by_exchange[ex]
        m.latest_price = price
        t = {
            "id": str(len(m.trades) + 1),
            "createdAt": _iso(self.clock()),
            "price": price,
            "size": qty,
            "side": "YES" if taker_yes_buy else "NO",
            "volume": round(price * qty, 6),
        }
        m.trades.append(t)
        for owner, oid, yes_buy in ((maker.owner, maker.order_id, not taker_yes_buy), (taker_owner, taker_order_id, taker_yes_buy)):
            if owner == ME:
                self.fills.append(
                    {
                        "id": next(self.fill_ids),
                        "orderId": oid,
                        "exchangeId": ex,
                        "marketId": m.market_id,
                        "price": price,
                        "quantity": qty if yes_buy else -qty,
                        "side": "yes" if yes_buy else "no",
                        "filledAt": t["createdAt"],
                    }
                )

    def match(self, owner: str, ex: str, is_yes_bid: bool, limit: float | None, qty: int, side: str, action: str,
              expires_at: float | None = None) -> dict:
        """Match an incoming order. limit None -> market order (never rests)."""
        bids, asks = self.resting(ex)
        book = asks if is_yes_bid else bids

        def crosses(o: SimOrder) -> bool:
            if limit is None:
                return True
            return o.yes_price <= limit + 1e-9 if is_yes_bid else o.yes_price >= limit - 1e-9

        remaining = qty
        traded = 0
        cost = 0.0
        own_cross = False
        order_id = next(self.ids)
        for o in book:
            if remaining <= 0 or not crosses(o):
                break
            if o.owner == owner:
                own_cross = True
                continue
            q = min(remaining, o.remaining)
            if owner == ME:
                unit = o.yes_price if is_yes_bid else 1 - o.yes_price
                x = self.positions.get(ex, 0)
                netting = min(q, max(-x, 0)) if is_yes_bid else min(q, max(x, 0))
                need = q * unit - netting
                if need > self.cash + 1e-9:
                    affordable = int((self.cash + netting) // unit) if unit > 0 else q
                    q = max(0, min(q, affordable))
                    if q == 0:
                        break
            if o.owner == ME:
                # our resting order gets hit by another participant
                unit_me = o.yes_price if o.is_yes_bid else 1 - o.yes_price
                xm = self.positions.get(ex, 0)
                net_me = min(q, max(-xm, 0)) if o.is_yes_bid else min(q, max(xm, 0))
                if q * unit_me - net_me > self.cash + 1e-9:
                    o.open = False
                    o.reason = "InsufficientBalance"
                    continue
            o.remaining -= q
            if o.remaining == 0:
                o.open = False
                o.reason = "Filled"
            remaining -= q
            traded += q
            cost += q * (o.yes_price if is_yes_bid else 1 - o.yes_price)
            self._apply_fill(owner, ex, is_yes_bid, o.yes_price, q)
            self._apply_fill(o.owner, ex, not is_yes_bid, o.yes_price, q)
            self._record_trade(ex, o.yes_price, q, is_yes_bid, o, owner, order_id)
        terminal = None
        rests = False
        if remaining > 0:
            if limit is None:
                terminal = "MarketRemainderCancelled"
            elif own_cross:
                terminal = "SelfTradePrevented"
            else:
                rests = True
        if rests:
            o = SimOrder(order_id, owner, ex, is_yes_bid, round(limit, 3), qty, remaining, self.clock(), side, action, expires_at)
            o.remaining = remaining
            self.orders[order_id] = o
        else:
            o = SimOrder(order_id, owner, ex, is_yes_bid, round(limit if limit is not None else (1.0 if is_yes_bid else 0.0), 3),
                         qty, 0, self.clock(), side, action, expires_at, open=False, reason=terminal or "Filled")
            self.orders[order_id] = o
        return {
            "orderId": order_id,
            "exchangeId": ex,
            "open": rests,
            "remainingQuantity": remaining if rests else 0,
            "quantityTraded": traded,
            "totalCost": round(cost, 6),
            "fillPrice": round(cost / traded, 6) if traded else None,
            "terminalReasonCode": terminal,
        }

    def submit_other(self, exchange_id: str, is_yes_bid: bool, yes_price: float | None, qty: int, owner: str = "student") -> dict:
        """Another participant trades (limit or market). Used by tests and the paper driver."""
        with self.lock:
            return self.match(owner, str(exchange_id), is_yes_bid, yes_price, qty, "yes", "buy" if is_yes_bid else "sell")

    # ------------------------------------------------------------------ API surface
    def _rate(self, kind: str) -> bool:
        now = self.clock()
        self.req_log = [r for r in self.req_log if now - r[0] < 60]
        limit = self.read_limit if kind == "read" else self.write_limit
        if limit is None:
            self.req_log.append((now, kind, ""))
            return True
        used = sum(1 for r in self.req_log if r[1] == kind)
        if used >= limit:
            return False
        self.req_log.append((now, kind, ""))
        return True

    def handle(self, method: str, path: str, query: dict[str, str], body: Any) -> tuple[int, Any, dict[str, str]]:
        with self.lock:
            self.calls.append((method, path, body))
            kind = "read" if method in ("GET", "HEAD") else "write"
            if not self._rate(kind):
                return 429, _err("RATE_LIMITED", "Rate limit exceeded"), {"Retry-After": "60"}
            try:
                return self._route(method, path, query, body)
            except _SimError as e:
                return e.status, _err(e.code, e.message), {}

    def _route(self, method: str, path: str, q: dict[str, str], body: Any) -> tuple[int, Any, dict[str, str]]:
        p = path
        if p.startswith("/api/v1"):
            p = p[len("/api/v1"):]
        if method == "GET" and p == "/account":
            return 200, {"id": "me-profile", "username": "test-user", "balance": round(self.cash, 6)}, {}
        if method == "GET" and p == "/tournaments":
            return 200, {"data": [self._tournament_row()], "pagination": {"limit": 100, "offset": 0, "hasMore": False, "total": 1}}, {}
        m = re.fullmatch(r"/tournaments/([^/]+)", p)
        if method == "GET" and m:
            if m.group(1) != self.slug:
                raise _SimError(404, "NOT_FOUND", "Tournament not found.")
            row = self._tournament_row()
            row.update({"memberCount": 1000, "marketCount": len(self.markets)})
            return 200, row, {}
        if method == "GET" and p == "/markets":
            return 200, self._markets_page(q), {}
        m = re.fullmatch(r"/markets/(\d+)/orderbook", p)
        if method == "GET" and m:
            mk = self.markets.get(m.group(1))
            if not mk:
                raise _SimError(404, "NOT_FOUND", "Market not found.")
            depth = int(q.get("depth", 20))
            bids, asks = self.book_levels(mk.exchange_id, depth)
            ex = {"exchangeId": mk.exchange_id, "option": "YES", "asOf": {"sequence": len(self.orders), "at": _iso(self.clock())},
                  "impliedProbability": asks[0]["price"] if asks else mk.latest_price, "bids": bids, "asks": asks}
            return 200, {"exchanges": [ex], "overround": None, "hasArbitrageOpportunity": False, "contexts": []}, {}
        m = re.fullmatch(r"/exchanges/(\d+)/orderbook", p)
        if method == "GET" and m:
            mk = self.by_exchange.get(m.group(1))
            if not mk:
                raise _SimError(404, "NOT_FOUND", "Exchange not found.")
            bids, asks = self.book_levels(mk.exchange_id, int(q.get("depth", 20)))
            return 200, self._book_payload(mk, bids, asks), {}
        if method == "GET" and p == "/exchanges/prices":
            ids = [x for x in q.get("ids", "").split(",") if x]
            if not ids or len(ids) > 100:
                raise _SimError(400, "VALIDATION_ERROR", "ids required (max 100)")
            data, missing = [], []
            for i in ids:
                mk = self.by_exchange.get(i)
                if not mk:
                    missing.append(i)
                    continue
                bids, asks = self.book_levels(i, 1)
                bb = bids[0]["price"] if bids else None
                ba = asks[0]["price"] if asks else None
                data.append({"exchangeId": i, "marketId": mk.market_id, "option": "YES", "latestPrice": mk.latest_price,
                             "bestBid": bb, "bestAsk": ba, "spread": round(ba - bb, 6) if bb is not None and ba is not None else None})
            return 200, {"data": data, "missingIds": missing}, {}
        m = re.fullmatch(r"/exchanges/(\d+)/trades", p)
        if method == "GET" and m:
            mk = self.by_exchange.get(m.group(1))
            if not mk:
                raise _SimError(404, "NOT_FOUND", "Exchange not found.")
            lim = int(q.get("limit", 50))
            data = list(reversed(mk.trades))[:lim]
            return 200, {"exchangeId": mk.exchange_id, "marketId": mk.market_id, "data": data,
                         "pagination": {"limit": lim, "hasMore": False, "nextCursor": None}}, {}
        if method == "GET" and p == "/orders":
            status = q.get("status", "open")
            self._expire()
            rows = [self._order_row(o) for o in self.orders.values() if o.owner == ME and (o.open if status == "open" else True)]
            return 200, {"data": rows, "pagination": {"limit": 200, "hasMore": False, "nextCursor": None}}, {}
        m = re.fullmatch(r"/orders/(\d+)", p)
        if m and method == "GET":
            o = self.orders.get(int(m.group(1)))
            if not o or o.owner != ME:
                raise _SimError(404, "NOT_FOUND", "Order not found.")
            return 200, self._order_row(o), {}
        if m and method == "DELETE":
            o = self.orders.get(int(m.group(1)))
            if not o or o.owner != ME:
                raise _SimError(404, "NOT_FOUND", "Order not found.")
            self._expire()
            if not o.open:
                raise _SimError(409, "CONFLICT", "Order is already closed.")
            o.open = False
            o.reason = "Cancelled"
            return 200, {"orderId": o.order_id, "tournamentId": self.tournament_id, "message": "Order cancelled"}, {}
        if method == "POST" and p == "/orders/cancel-all":
            body = body or {}
            ex, mid = body.get("exchangeId"), body.get("marketId")
            if ex and mid:
                raise _SimError(400, "VALIDATION_ERROR", "exchangeId and marketId are mutually exclusive")
            target_ex = {ex} if ex else ({self.markets[mid].exchange_id} if mid and mid in self.markets else None)
            n = 0
            self._expire()
            for o in self.orders.values():
                if o.owner == ME and o.open and (target_ex is None or o.exchange_id in target_ex):
                    o.open = False
                    o.reason = "Cancelled"
                    n += 1
            return 200, {"cancelled": n}, {}
        if method == "POST" and p == "/orders":
            return self._idempotent(body, lambda: (200, self._place(body)))
        if method == "POST" and p == "/orders/batch":
            return self._idempotent(body, lambda: self._batch(body))
        if method == "POST" and p == "/orders/multi-leg":
            return self._idempotent(body, lambda: self._multi(body))
        m = re.fullmatch(r"/tournaments/([^/]+)/portfolio/positions", p)
        if method == "GET" and m:
            return 200, self._positions_payload(), {}
        m = re.fullmatch(r"/tournaments/([^/]+)/portfolio/pnl", p)
        if method == "GET" and m:
            pos = self._positions_payload()
            hv = pos["summary"]["totalMarketValue"]
            return 200, {"period": q.get("period", "all"), "periodStart": None, "periodEnd": _iso(self.clock()), "periodPnl": None,
                         "unrealizedPnl": pos["summary"]["totalUnrealizedPnl"], "totalAccountValue": round(self.cash + hv, 6),
                         "totalHoldingsValue": hv, "totalCostBasis": pos["summary"]["totalCostBasis"],
                         "roi": None, "sharpe": None}, {}
        if method == "GET" and p == "/portfolio/fills":
            data = list(reversed(self.fills))[: int(q.get("limit", 50))]
            return 200, {"data": data, "pagination": {"limit": 200, "hasMore": False, "nextCursor": None}}, {}
        m = re.fullmatch(r"/tournaments/([^/]+)/leaderboard", p)
        if method == "GET" and m:
            rows = list(self.leaderboard_rows)
            return 200, {"leaderboard": rows, "total": len(rows), "period": q.get("period", "all"), "limit": 100, "offset": 0,
                         "myRank": None, "season": None, "boundGroups": [], "activeGroupId": None}, {}
        if method == "GET" and p in ("/relationships", "/relationships/constraints"):
            if p == "/relationships":
                return 200, {"data": [], "pagination": {"limit": 200, "hasMore": False, "nextCursor": None}}, {}
            return 200, {"data": [], "violationsCount": 0, "computedAt": _iso(self.clock())}, {}
        if method == "POST" and p == "/realtime/token":
            return 200, {"token": "sim", "expiresAt": _iso(self.clock() + 10800), "supabaseUrl": "wss://sim", "anonKey": "anon",
                         "channels": {"user": "user:me-profile"}}, {}
        raise _SimError(404, "NOT_FOUND", f"no sim route for {method} {p}")

    # ------------------------------------------------------------------ helpers
    def _tournament_row(self) -> dict:
        return {"id": self.tournament_id, "slug": self.slug, "name": "Midterm Elections", "description": None,
                "status": "active", "startDate": "2026-10-01T16:00:00.000Z", "endDate": "2026-11-04T17:00:00.000Z",
                "initialBalance": self.initial_cash, "currencyName": "SUSQies", "myBalance": round(self.cash, 6),
                "joinedAt": None, "isPendingEnrolment": False}

    def _markets_page(self, q: dict[str, str]) -> dict:
        status = q.get("status", "any")
        rows = [m for m in self.markets.values() if status in ("any", m.status)]
        rows.sort(key=lambda m: int(m.market_id))
        limit = min(int(q.get("limit", 20)), 100)
        start = int(q.get("cursor", "0") or 0)
        page = rows[start : start + limit]
        nxt = start + limit if start + limit < len(rows) else None
        data = []
        for m in page:
            ex = {"id": m.exchange_id, "option": "YES", "latestPrice": m.latest_price, "initialPrice": m.initial_price}
            data.append({"id": m.market_id, "title": m.title, "thumbnailUrl": None, "status": m.status, "createdAt": None,
                         "settlementDate": m.settlement_date, "settledWith": m.settled_with, "settledOn": None,
                         "categories": [m.category], "isComposite": False, "isMultiOutcome": False, "exchanges": [ex],
                         "contexts": [{"type": "tournament", "tournament": {"id": self.tournament_id, "slug": self.slug,
                                       "name": "Midterm Elections", "currencyName": "SUSQies", "isOngoingPlay": False},
                                       "exchanges": [dict(ex)]}],
                         "creator": {"id": "00000000-0000-0000-0000-000000000001", "username": "sig"}})
        return {"data": data, "pagination": {"total": len(rows), "limit": limit, "hasMore": nxt is not None,
                                             "nextCursor": str(nxt) if nxt is not None else None}}

    def _book_payload(self, mk: SimMarket, bids: list[dict], asks: list[dict]) -> dict:
        bb = bids[0]["price"] if bids else None
        ba = asks[0]["price"] if asks else None
        return {"exchangeId": mk.exchange_id, "marketId": mk.market_id, "asOf": {"sequence": len(self.orders), "at": _iso(self.clock())},
                "depth": 20, "bids": bids, "asks": asks, "bestBid": bb, "bestAsk": ba,
                "spread": round(ba - bb, 6) if bb is not None and ba is not None else None}

    def _order_row(self, o: SimOrder) -> dict:
        return {"id": o.order_id, "exchangeId": o.exchange_id, "side": o.side, "action": o.action,
                "quantity": o.remaining if o.open else o.qty,
                "priceLimit": o.yes_price if o.side == "yes" else round(1 - o.yes_price, 6),
                "open": o.open, "createdAt": _iso(o.ts), "expirationDate": _iso(o.expires_at) if o.expires_at else None}

    def _validate_order(self, d: dict) -> tuple[str, bool, float | None, int, float | None]:
        ex = str(d.get("exchangeId", ""))
        if ex not in self.by_exchange:
            raise _SimError(404, "NOT_FOUND", "Exchange not found.")
        side, action = d.get("side"), d.get("action")
        if side not in ("yes", "no") or action not in ("buy", "sell"):
            raise _SimError(400, "VALIDATION_ERROR", "side/action invalid")
        qty = d.get("quantity")
        if not isinstance(qty, int) or qty <= 0:
            raise _SimError(400, "VALIDATION_ERROR", "quantity must be a positive integer")
        price = d.get("price")
        market = price is None or (action == "buy" and price == 1) or (action == "sell" and price == 0)
        if not market and not on_grid(float(price)):
            raise _SimError(400, "VALIDATION_ERROR", "price must be on the 0.005 tick between 0.005 and 0.995")
        is_yes_bid = (side == "yes") == (action == "buy")
        yes_limit = None if market else (float(price) if side == "yes" else round(1 - float(price), 6))
        exp = d.get("expirationDate")
        exp_ts = _parse_iso(exp) if exp else None
        if exp_ts is not None and exp_ts <= self.clock():
            raise _SimError(400, "VALIDATION_ERROR", "expirationDate must be in the future")
        return ex, is_yes_bid, yes_limit, qty, exp_ts

    def _place(self, d: dict) -> dict:
        ex, is_yes_bid, yes_limit, qty, exp_ts = self._validate_order(d)
        if self.markets[self.by_exchange[ex].market_id].status != "open":
            raise _SimError(403, "FORBIDDEN", "Market is not open for trading.")
        # Like the real engine, store/report the order canonically as a BUY of the side it adds
        # (a "sell YES @ p" is reported as "buy NO @ 1-p"; GET /orders priceLimit is side-relative).
        res = self.match(ME, ex, is_yes_bid, yes_limit, qty, "yes" if is_yes_bid else "no", "buy", exp_ts)
        # canonical: report as a buy of the side that adds exposure
        res.update({"action": "buy", "side": "yes" if is_yes_bid else "no",
                    "price": (yes_limit if is_yes_bid else (round(1 - yes_limit, 6) if yes_limit is not None else None)),
                    "quantity": qty, "all": None})
        return res

    def _batch(self, body: dict) -> tuple[int, dict]:
        orders = body.get("orders") or []
        if not 1 <= len(orders) <= 50:
            raise _SimError(400, "VALIDATION_ERROR", "1..50 orders")
        for d in orders:
            self._validate_order(d)
        results = []
        for i, d in enumerate(orders):
            try:
                results.append({"index": i, "ok": True, "status": 200, "data": self._place(d)})
            except _SimError as e:
                results.append({"index": i, "ok": False, "status": e.status, "data": _err(e.code, e.message)})
        ok = sum(1 for r in results if r["ok"])
        status = 200 if ok == len(results) else (207 if ok else 422)
        return status, {"results": results}

    def _multi(self, body: dict) -> tuple[int, dict]:
        legs = body.get("legs") or []
        if not 1 <= len(legs) <= 10:
            raise _SimError(400, "VALIDATION_ERROR", "1..10 legs")
        for d in legs:
            self._validate_order(d)
        total_need = 0.0
        for d in legs:
            if d.get("price") is not None:
                p = float(d["price"])
                total_need += d["quantity"] * (p if d["action"] == "buy" else 1 - p)
        if total_need > self.cash + 1e-9:
            raise _SimError(400, "VALIDATION_ERROR", "Insufficient balance for all legs")
        return 200, {"results": [{"index": i, "data": self._place(d)} for i, d in enumerate(legs)]}

    def _idempotent(self, body: Any, fn: Callable[[], tuple[int, Any]]) -> tuple[int, Any, dict[str, str]]:
        body = body or {}
        key = body.get("idempotencyKey")
        if not key:
            raise _SimError(400, "VALIDATION_ERROR", "idempotencyKey is required")
        fp = json.dumps(body, sort_keys=True)
        if key in self.idem:
            prev_fp, status, payload = self.idem[key]
            if prev_fp != fp:
                raise _SimError(409, "CONFLICT", "Idempotency key reused with a different payload.")
            return status, payload, {}
        status, payload = fn()
        self.idem[key] = (fp, status, payload)
        return status, payload, {}

    def valuation_price(self, ex: str) -> float:
        mk = self.by_exchange[ex]
        if mk.latest_price is not None:
            return mk.latest_price
        bids, asks = self.book_levels(ex, 1)
        if bids and asks:
            return (bids[0]["price"] + asks[0]["price"]) / 2
        return mk.initial_price

    def _positions_payload(self) -> dict:
        rows = []
        tmv = tcb = tun = 0.0
        for ex, x in self.positions.items():
            if x == 0:
                continue
            mk = self.by_exchange[ex]
            vp = self.valuation_price(ex)
            mv = x * vp if x > 0 else (-x) * (1 - vp)
            cb = self.cost.get(ex, 0.0)
            rows.append({"exchangeId": ex, "marketId": mk.market_id, "marketTitle": mk.title, "option": "YES",
                         "settled": False, "quantity": x, "avgCost": round(cb / abs(x), 6) if x else 0,
                         "currentPrice": vp, "marketValue": round(mv, 6), "costBasis": round(cb, 6),
                         "unrealizedPnl": round(mv - cb, 6), "unrealizedPnlPct": 0, "moneyEarned": 0, "lots": []})
            tmv += mv
            tcb += cb
            tun += mv - cb
        return {"positions": rows, "summary": {"totalMarketValue": round(tmv, 6), "totalCostBasis": round(tcb, 6),
                                               "totalUnrealizedPnl": round(tun, 6)}}

    # ------------------------------------------------------------------ transport
    def transport(self) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            q = {k: v[0] for k, v in parse_qs(request.url.query.decode()).items()}
            body = json.loads(request.content) if request.content else None
            status, payload, headers = self.handle(request.method, request.url.path, q, body)
            return httpx.Response(status, json=payload, headers=headers)

        return httpx.MockTransport(handler)


class _SimError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def _err(code: str, message: str) -> dict:
    return {"error": {"code": code, "message": message}}


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    from datetime import datetime, timezone

    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _parse_iso(s: str) -> float:
    from datetime import datetime

    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    return datetime.fromisoformat(s).timestamp()
