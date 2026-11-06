"""Typed views over API payloads. Parsing is lenient: unknown fields stay in `.raw`."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Any


def _f(x: Any) -> float | None:
    if x is None or x == "":
        return None
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _s(x: Any) -> str | None:
    return None if x is None else str(x)


@dataclass
class Level:
    price: float
    quantity: float


@dataclass
class Book:
    """YES-normalized book for one exchange. Bids descending, asks ascending."""

    exchange_id: str
    market_id: str | None = None
    bids: list[Level] = field(default_factory=list)
    asks: list[Level] = field(default_factory=list)
    as_of_seq: int | None = None
    as_of_at: str | None = None
    ts: float = field(default_factory=time.time)
    source: str = "rest"
    # Realtime books only: when the next resting order in this book expires. Expiry emits no push, so a held book
    # may show an order that is already gone once this time has passed.
    next_expiry_at: str | None = None

    @property
    def best_bid(self) -> float | None:
        return self.bids[0].price if self.bids else None

    @property
    def best_ask(self) -> float | None:
        return self.asks[0].price if self.asks else None

    @property
    def best_bid_size(self) -> float:
        return self.bids[0].quantity if self.bids else 0.0

    @property
    def best_ask_size(self) -> float:
        return self.asks[0].quantity if self.asks else 0.0

    @property
    def mid(self) -> float | None:
        if self.best_bid is None or self.best_ask is None:
            return None
        return (self.best_bid + self.best_ask) / 2

    @property
    def spread(self) -> float | None:
        if self.best_bid is None or self.best_ask is None:
            return None
        return self.best_ask - self.best_bid

    def asks_at_or_below(self, limit: float) -> list[Level]:
        return [lv for lv in self.asks if lv.price <= limit + 1e-9]

    def bids_at_or_above(self, limit: float) -> list[Level]:
        return [lv for lv in self.bids if lv.price >= limit - 1e-9]

    def without_own(self, own: list["Order"]) -> "Book":
        """Book with our own resting quantity removed (for 'what do others show' logic)."""
        bid_own: dict[float, float] = {}
        ask_own: dict[float, float] = {}
        for o in own:
            if not o.open or o.exchange_id != self.exchange_id or o.yes_price is None:
                continue
            tgt = bid_own if o.is_yes_bid else ask_own
            tgt[round(o.yes_price, 3)] = tgt.get(round(o.yes_price, 3), 0.0) + o.quantity

        def strip(levels: list[Level], own_map: dict[float, float]) -> list[Level]:
            out = []
            for lv in levels:
                q = lv.quantity - own_map.get(round(lv.price, 3), 0.0)
                if q > 1e-9:
                    out.append(Level(lv.price, q))
            return out

        return Book(
            self.exchange_id,
            self.market_id,
            strip(self.bids, bid_own),
            strip(self.asks, ask_own),
            self.as_of_seq,
            self.as_of_at,
            self.ts,
            self.source + "-ex-own",
        )

    @classmethod
    def from_api(cls, d: dict[str, Any], *, market_id: str | None = None, source: str = "rest") -> "Book":
        as_of = d.get("asOf") or {}
        bids = [Level(float(x["price"]), float(x["quantity"])) for x in d.get("bids") or []]
        asks = [Level(float(x["price"]), float(x["quantity"])) for x in d.get("asks") or []]
        bids.sort(key=lambda lv: -lv.price)
        asks.sort(key=lambda lv: lv.price)
        return cls(
            exchange_id=str(d.get("exchangeId")),
            market_id=_s(d.get("marketId")) or market_id,
            bids=bids,
            asks=asks,
            as_of_seq=as_of.get("sequence") if isinstance(as_of, dict) else None,
            as_of_at=as_of.get("at") if isinstance(as_of, dict) else None,
            source=source,
        )


@dataclass
class TopOfBook:
    exchange_id: str
    market_id: str | None
    best_bid: float | None
    best_ask: float | None
    last: float | None
    spread: float | None
    ts: float = field(default_factory=time.time)

    @classmethod
    def from_api(cls, d: dict[str, Any]) -> "TopOfBook":
        return cls(
            exchange_id=str(d.get("exchangeId")),
            market_id=_s(d.get("marketId")),
            best_bid=_f(d.get("bestBid")),
            best_ask=_f(d.get("bestAsk")),
            last=_f(d.get("latestPrice")),
            spread=_f(d.get("spread")),
        )


@dataclass
class Exchange:
    exchange_id: str
    option: str | None
    latest_price: float | None
    initial_price: float | None


@dataclass
class Market:
    market_id: str
    title: str
    status: str
    categories: list[str]
    settlement_date: str | None
    settled_with: str | None
    is_multi_outcome: bool
    exchanges: list[Exchange]
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def exchange_id(self) -> str:
        return self.exchanges[0].exchange_id if self.exchanges else ""

    @property
    def latest_price(self) -> float | None:
        return self.exchanges[0].latest_price if self.exchanges else None

    @property
    def category(self) -> str:
        return self.categories[0] if self.categories else ""

    @classmethod
    def from_api(cls, d: dict[str, Any], tournament_id: str | None = None) -> "Market":
        exchanges_src = d.get("exchanges") or []
        # Prefer the tournament context's prices when the row carries contexts.
        ctx_prices: dict[str, float | None] = {}
        for ctx in d.get("contexts") or []:
            t = ctx.get("tournament") or {}
            if tournament_id and t.get("id") != tournament_id:
                continue
            for ex in ctx.get("exchanges") or []:
                ctx_prices[str(ex.get("id") or ex.get("exchangeId"))] = _f(ex.get("latestPrice"))
        exchanges = []
        for ex in exchanges_src:
            eid = str(ex.get("id"))
            lp = ctx_prices[eid] if eid in ctx_prices else _f(ex.get("latestPrice"))
            exchanges.append(
                Exchange(
                    exchange_id=eid,
                    option=ex.get("option") or ex.get("settlementOption"),
                    latest_price=lp,
                    initial_price=_f(ex.get("initialPrice")),
                )
            )
        cats = d.get("categories") or []
        return cls(
            market_id=str(d.get("id")),
            title=d.get("title") or "",
            status=d.get("status") or ("settled" if d.get("isSettled") else "open"),
            categories=list(cats),
            settlement_date=d.get("settlementDate") or d.get("rootSettlementDate"),
            settled_with=d.get("settledWith"),
            is_multi_outcome=bool(d.get("isMultiOutcome", len(exchanges) > 1)),
            exchanges=exchanges,
            raw=d,
        )


@dataclass
class Order:
    order_id: str
    exchange_id: str
    side: str  # 'yes' | 'no'
    action: str  # 'buy' | 'sell'
    quantity: float
    price_limit: float | None  # side-relative limit
    open: bool
    created_at: str | None = None
    expiration: str | None = None
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def is_yes_bid(self) -> bool:
        """True if this order adds YES exposure (buy YES or sell NO) -> sits on the YES bid side."""
        return (self.side == "yes") == (self.action == "buy")

    @property
    def yes_price(self) -> float | None:
        """Limit price expressed in YES terms."""
        if self.price_limit is None:
            return None
        return self.price_limit if self.side == "yes" else round(1.0 - self.price_limit, 6)

    @classmethod
    def from_api(cls, d: dict[str, Any]) -> "Order":
        return cls(
            order_id=str(d.get("id", d.get("orderId"))),
            exchange_id=str(d.get("exchangeId")),
            side=(d.get("side") or "yes").lower(),
            action=(d.get("action") or "buy").lower(),
            quantity=float(d.get("quantity") or 0),
            price_limit=_f(d.get("priceLimit", d.get("price"))),
            open=bool(d.get("open")),
            created_at=d.get("createdAt"),
            expiration=d.get("expirationDate"),
            raw=d,
        )


@dataclass
class Position:
    exchange_id: str
    market_id: str
    title: str
    quantity: float  # +YES / -NO shares
    avg_cost: float | None
    current_price: float | None
    market_value: float | None
    settled: bool = False
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def from_api(cls, d: dict[str, Any]) -> "Position":
        return cls(
            exchange_id=str(d.get("exchangeId")),
            market_id=str(d.get("marketId")),
            title=d.get("marketTitle") or "",
            quantity=float(d.get("quantity") or 0),
            avg_cost=_f(d.get("avgCost")),
            current_price=_f(d.get("currentPrice")),
            market_value=_f(d.get("marketValue")),
            settled=bool(d.get("settled")),
            raw=d,
        )


@dataclass
class OrderRequest:
    exchange_id: str
    side: str  # 'yes' | 'no'
    action: str  # 'buy' | 'sell'
    quantity: int
    price: float | None  # None -> market order (we never send these from strategies)
    expiration: str | None = None
    tournament_id: str | None = None
    idempotency_key: str = field(default_factory=lambda: str(uuid.uuid4()))

    def to_api(self, include_key: bool = True) -> dict[str, Any]:
        body: dict[str, Any] = {
            "exchangeId": str(self.exchange_id),
            "side": self.side,
            "action": self.action,
            "quantity": int(self.quantity),
        }
        if self.price is not None:
            body["price"] = round(float(self.price), 3)
        if self.expiration:
            body["expirationDate"] = self.expiration
        if self.tournament_id:
            body["tournamentId"] = self.tournament_id
        if include_key:
            body["idempotencyKey"] = self.idempotency_key
        return body

    @property
    def is_yes_bid(self) -> bool:
        return (self.side == "yes") == (self.action == "buy")

    @property
    def yes_price(self) -> float | None:
        if self.price is None:
            return None
        return self.price if self.side == "yes" else round(1 - self.price, 6)


@dataclass
class OrderResult:
    order_id: str | None
    exchange_id: str
    open: bool
    quantity_traded: float
    remaining: float | None
    fill_price: float | None
    total_cost: float | None
    side: str | None = None
    action: str | None = None
    price: float | None = None
    quantity: int | None = None
    terminal_reason: str | None = None
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def from_api(cls, d: dict[str, Any]) -> "OrderResult":
        oid = d.get("orderId")
        return cls(
            order_id=None if oid is None else str(oid),
            exchange_id=str(d.get("exchangeId")),
            open=bool(d.get("open")),
            quantity_traded=float(d.get("quantityTraded") or 0),
            # a sell stored as "buy NO" reports a NEGATIVE remainingQuantity (10-01 live): keep the size
            remaining=None if _f(d.get("remainingQuantity")) is None else abs(_f(d.get("remainingQuantity"))),
            fill_price=_f(d.get("fillPrice")),
            total_cost=_f(d.get("totalCost")),
            side=d.get("side"),
            action=d.get("action"),
            price=_f(d.get("price")),
            quantity=d.get("quantity"),
            terminal_reason=d.get("terminalReasonCode"),
            raw=d,
        )
