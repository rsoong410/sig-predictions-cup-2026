"""Shared strategy types: market state in, intents out.

Everything is expressed in YES space: a "bid" buys YES at `price`, an "ask" sells
YES at `price` (the platform treats that as buying NO at 1 - price).
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from ..fv import FairValue
from ..prices import TICK, on_grid
from ..tournament.models import Book, Order, OrderRequest

PRIORITY_URGENT_CANCEL = 0
PRIORITY_TAKE = 1
PRIORITY_PAIR = 2
PRIORITY_CANCEL = 3
PRIORITY_QUOTE = 4
# 10-06 12:2x orders (deploy 195): a cancel at this priority or over is idle - the executor's last step, from the budget
# the loop's other writes leave (nothing else waits for it)
PRIORITY_IDLE = 20


@dataclass
class QuoteMeta:
    """What we knew when a resting quote was placed (for re-quote decisions)."""

    order_id: str
    side: str  # bid | ask
    price: float
    qty: float
    fv_at_place: float | None
    strategy: str = "maker"


@dataclass
class MarketState:
    market_id: str
    exchange_id: str
    title: str
    fv: FairValue
    book: Book | None = None  # full book (includes our orders)
    book_ex_own: Book | None = None  # others only
    position: float = 0.0  # signed YES shares (+YES / -NO)
    avg_cost: float | None = None  # side-relative average cost of the position
    open_orders: list[Order] = field(default_factory=list)
    quote_meta: dict[str, QuoteMeta] = field(default_factory=dict)  # order_id -> meta
    race_key: str | None = None
    party: str | None = None
    status: str = "open"
    book_age_s: float | None = None

    @property
    def others(self) -> Book | None:
        return self.book_ex_own if self.book_ex_own is not None else self.book

    def own_quotes(self, side: str) -> list[Order]:
        """All our resting orders on a side (any origin). Used for risk/caps."""
        want_bid = side == "bid"
        return [o for o in self.open_orders if o.open and o.is_yes_bid == want_bid]

    def maker_quotes(self, side: str) -> list[Order]:
        """Only the resting quotes the maker placed. Manual (TUI) orders and take/sweep leftovers
        have no maker metadata, so the maker neither keeps them as 'its quote' nor cancels them."""
        return [o for o in self.own_quotes(side)
                if (m := self.quote_meta.get(o.order_id)) is not None and m.strategy == "maker"]


@dataclass
class RaceInfo:
    race_key: str
    market_ids: list[str]
    parties: list[str]
    residual_prob: float = 0.0  # Kalshi probability of outcomes NOT listed in the tournament for this race
    exhaustive: bool = True
    notes: list[str] = field(default_factory=list)


@dataclass
class Intent:
    strategy: str
    market_id: str
    exchange_id: str
    kind: str  # quote | take | pair | cancel
    side: str = ""  # bid | ask ('' for cancels)
    price: float | None = None  # YES price
    qty: int = 0
    ttl_s: float | None = None
    group_id: str | None = None
    priority: int = PRIORITY_QUOTE
    reason: str = ""
    fv: float | None = None
    fv_detail: dict[str, Any] = field(default_factory=dict)
    book: dict[str, Any] = field(default_factory=dict)
    sizing: dict[str, Any] = field(default_factory=dict)
    cancel_order_ids: list[str] = field(default_factory=list)  # orders to cancel first (re-quote) or the cancel targets
    intent_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    ts: float = field(default_factory=time.time)
    status: str = "new"

    def to_order_request(self, tournament_id: str | None, expiration: str | None) -> OrderRequest:
        if self.price is None:
            raise ValueError("intent has no limit price")
        if not on_grid(round(self.price, 3)):
            # the platform reads price 1 (buy) / 0 (sell) as a MARKET order and rejects off-tick prices
            raise ValueError(f"limit price {self.price!r} is off the 0.005 grid in [0.005, 0.995]")
        return OrderRequest(
            exchange_id=self.exchange_id,
            side="yes",
            action="buy" if self.side == "bid" else "sell",
            quantity=int(self.qty),
            price=round(self.price, 3),
            expiration=expiration,
            tournament_id=tournament_id,
            idempotency_key=f"sigcup-{self.intent_id}",
        )

    def summary(self) -> str:
        if self.kind == "cancel":
            return f"[{self.strategy}] CANCEL {self.market_id} {self.cancel_order_ids or 'all'}: {self.reason}"
        return (
            f"[{self.strategy}] {self.kind.upper()} {self.side} {self.qty}@{self.price:.3f} m={self.market_id} "
            f"fv={'-' if self.fv is None else f'{self.fv:.3f}'} :: {self.reason}"
        )


def book_summary(book: Book | None, levels: int = 3) -> dict[str, Any]:
    if book is None:
        return {}
    return {
        "bids": [[lv.price, lv.quantity] for lv in book.bids[:levels]],
        "asks": [[lv.price, lv.quantity] for lv in book.asks[:levels]],
        "as_of": book.as_of_seq,
        "src": book.source,
    }


def ticks_apart(a: float, b: float) -> float:
    return abs(a - b) / TICK
