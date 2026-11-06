from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sigcup.config import Config  # noqa: E402
from sigcup.fv import FairValue  # noqa: E402
from sigcup.risk import RiskManager  # noqa: E402
from sigcup.strategies.base import MarketState, QuoteMeta  # noqa: E402
from sigcup.tournament.models import Book, Level, Order  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures"


def _skip_without_capture(fn, name: str):
    """The recorded captures the simulated tournament is built from (the platform's market list and pre-open books,
    Kalshi's race events) are platform and market data, so they are not in this repository. A test that needs one is
    skipped when the file is absent; drop your own captures into tests/fixtures/ to run them."""

    def wrapper(*args, **kwargs):
        if not (FIXTURES / name).exists():
            pytest.skip(f"needs tests/fixtures/{name} (recorded platform/market data, not in this repository)")
        return fn(*args, **kwargs)

    return wrapper


# data/mapping.csv (tournament market -> race and Kalshi ticker; `python -m sigcup map` builds it from the platform's
# market list) is platform data too. The tests that read the real map are marked with this.
needs_mapping = pytest.mark.skipif(
    not (ROOT / "data" / "mapping.csv").exists(),
    reason="needs data/mapping.csv (built from platform data by `python -m sigcup map`; not in this repository)",
)

import sigcup.demo as _demo  # noqa: E402

_demo.load_public_markets = _skip_without_capture(_demo.load_public_markets, "tsm_public_markets.json")
_demo.load_kalshi_events = _skip_without_capture(_demo.load_kalshi_events, "kalshi_race_events.json")
_demo.seed_from_snapshot = _skip_without_capture(_demo.seed_from_snapshot, "tsm_public_books_preopen.json")


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """Tests never touch the network: any real HTTP transport (tournament or Kalshi) fails loudly.
    Mock/replay transports are separate classes and unaffected."""
    import httpx

    def refuse(self, request):
        raise AssertionError(f"network access in a test: {request.method} {request.url}")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)


@pytest.fixture
def cfg(tmp_path) -> Config:
    c = Config()
    c.general.db_path = str(tmp_path / "t.db")
    c.general.raw_db_path = str(tmp_path / "raw.db")
    c.risk.stop_file = str(tmp_path / "STOP")
    return c


@pytest.fixture
def risk(cfg) -> RiskManager:
    return RiskManager(cfg)


def make_fv(v: float | None, *, spread: float = 0.01, conf: str = "high", stale: bool = False,
            source: str = "kalshi", age: float = 30.0, flip: bool = False) -> FairValue:
    if v is None:
        return FairValue("m", None, flags=["no_mapping"])
    return FairValue("m", v, bid=v - spread / 2, ask=v + spread / 2, spread=spread, age_s=age,
                     confidence=conf, stale=stale, source=source, kalshi_ticker="K-1", side_flip=flip)


def make_book(bids=(), asks=(), ex="100") -> Book:
    return Book(ex, "1", [Level(p, q) for p, q in bids], [Level(p, q) for p, q in asks])


def make_order(oid: str, side: str, price: float, qty: float, ex: str = "100") -> Order:
    # side in YES space: bid = buy yes, ask = sell yes
    return Order(oid, ex, "yes", "buy" if side == "bid" else "sell", qty, price, True)


def make_state(fv: FairValue, *, bids=(), asks=(), position: float = 0.0, avg_cost=None, orders=(),
               meta=None, status: str = "open", mid: str = "1", ex: str = "100", maker_owned: bool = True) -> MarketState:
    """Orders passed in are tagged as maker quotes (QuoteMeta) unless meta is given or maker_owned=False."""
    full = make_book(bids, asks, ex)
    orders = list(orders)
    if meta is None:
        meta = {}
        if maker_owned:
            for o in orders:
                meta[o.order_id] = QuoteMeta(o.order_id, "bid" if o.is_yes_bid else "ask", o.price_limit, o.quantity,
                                             fv.fv)
    ms = MarketState(market_id=mid, exchange_id=ex, title="Will the Democratic Party win the Test Senate?",
                     fv=fv, book=full, book_ex_own=full.without_own(orders), position=position,
                     avg_cost=avg_cost, open_orders=orders, quote_meta=meta, status=status)
    return ms


def qmeta(oid: str, side: str, price: float, qty: float, fv: float) -> QuoteMeta:
    return QuoteMeta(oid, side, price, qty, fv)
