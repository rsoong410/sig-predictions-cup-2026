"""Read the market list from the public website (no API key needed).

The Markets page loads its list from /api/markets/page-data (the endpoint the site
itself calls when you scroll). We use it only to build the mapping before a key
exists. It is not part of the documented API, so the authenticated GET /markets
remains the source of truth once a key is configured.
"""

from __future__ import annotations

import time
from typing import Any

import httpx

from .models import Exchange, Market


def fetch_public_markets(
    base_url: str = "https://sig.thesuper.market",
    *,
    status: str = "open",
    page_size: int = 100,
    pause_s: float = 1.5,
    transport: httpx.BaseTransport | None = None,
    max_pages: int = 20,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Return (raw market rows, meta) from the public page-data endpoint."""
    rows: list[dict[str, Any]] = []
    meta: dict[str, Any] = {}
    offset = 0
    with httpx.Client(base_url=base_url, timeout=30, headers={"User-Agent": "sigcup/0.1"}, transport=transport) as http:
        for page in range(max_pages):
            r = http.get("/api/markets/page-data", params={"limit": page_size, "offset": offset, "status": status})
            r.raise_for_status()
            d = r.json()
            batch = d.get("markets") or []
            rows.extend(batch)
            meta = {"totalMarkets": d.get("totalMarkets"), "effectiveTournamentId": d.get("effectiveTournamentId")}
            nxt = d.get("nextOffset")
            if not batch or nxt is None:
                break
            offset = int(nxt)
            time.sleep(pause_s)
    return rows, meta


def public_row_to_market(d: dict[str, Any]) -> Market:
    exchanges = [
        Exchange(
            exchange_id=str(ex.get("id")),
            option=ex.get("settlementOption"),
            latest_price=ex.get("latestPrice"),
            initial_price=ex.get("initialPrice"),
        )
        for ex in d.get("exchanges") or []
    ]
    return Market(
        market_id=str(d.get("id")),
        title=d.get("title") or "",
        status="settled" if d.get("isSettled") else "open",
        categories=list(d.get("categories") or []),
        settlement_date=d.get("rootSettlementDate"),
        settled_with=d.get("settledWith"),
        is_multi_outcome=not d.get("isBinary", True),
        exchanges=exchanges,
        raw=d,
    )


def public_display_price(d: dict[str, Any]) -> tuple[float | None, str | None]:
    exs = d.get("exchanges") or []
    if not exs:
        return None, None
    return exs[0].get("displayPrice"), exs[0].get("displayPriceSource")
