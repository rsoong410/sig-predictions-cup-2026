"""Longshot tickets (your 10-01 17:50 D8): Nov 3 tickets at a tenth of fair.

On every market whose FV is at most lottery.max_fv (0.10): bids at lottery.levels (0.005 and 0.01), only where the
price is below FV. Tagged "lottery:b0.005" / "lottery:b0.010"; no expiry (they wait for a seller dumping the
longshot, possibly on election night). Their fills are never unwound (see Engine.lottery_held and unwind's hold)
and are marked at cost in the engine's bankroll.

Size: everything the lottery holds or has resting costs at most lottery.cash_pct (2%) of free cash, so the
platform never has to close them for lack of funds; split equally across the orders it wants. Placement is the
lowest priority and throttled (lottery.max_new_per_loop): the walls and cycles use the scarce writes first.
"""

from __future__ import annotations

from ..config import Config
from .base import PRIORITY_CANCEL, PRIORITY_QUOTE, Intent, MarketState, book_summary

NAME = "lottery"
PRIORITY_LOTTERY = PRIORITY_QUOTE + 15  # after the walls (+5) and the ladder (+10)


def tag(price: float) -> str:
    return f"{NAME}:b{price:.3f}"


def mine(ms: MarketState) -> dict[str, list]:
    out: dict[str, list] = {}
    for o in ms.open_orders:
        m = ms.quote_meta.get(o.order_id)
        if o.open and m is not None and m.strategy.startswith(NAME + ":"):
            out.setdefault(m.strategy, []).append(o)
    return out


def wanted(ms: MarketState, cfg: Config) -> list[float]:
    """Prices to bid in this market (empty when it is not a longshot or cannot be quoted)."""
    lc = cfg.lottery
    f = ms.fv.fv
    if (not lc.enabled or cfg.is_election_night or ms.status != "open" or not ms.fv.has_fv or ms.fv.stale or f is None
            or f > lc.max_fv + 1e-9):
        return []
    return [p for p in sorted(lc.levels) if p < f - 1e-9]


def generate(ms: MarketState, cfg: Config, per_order_cash: float, *, live: bool, budget_left: list[int]) -> list[Intent]:
    lc = cfg.lottery
    have = mine(ms)
    base = dict(market_id=ms.market_id, exchange_id=ms.exchange_id, fv=ms.fv.fv, fv_detail=ms.fv.as_dict(),
                book=book_summary(ms.book))
    if live and not lc.live:
        return []  # paper-only unless lottery.live: never touch live orders from a paper config
    out: list[Intent] = []
    prices = wanted(ms, cfg)
    for t, orders in have.items():
        if t not in {tag(p) for p in prices} and ms.fv.fv is not None and ms.fv.fv > lc.pull_fv + 1e-9:
            # no longer a longshot by a wide margin: the ticket is pulled (a level that merely left the
            # 0.10 band stays: it is cheap and still far under fair)
            out.append(Intent(strategy=t, kind="cancel", cancel_order_ids=[o.order_id for o in orders],
                              reason=f"{t}: FV {ms.fv.fv:.3f} above {lc.pull_fv:g}", priority=PRIORITY_CANCEL, **base))
    for p in prices:
        t = tag(p)
        qty = int(per_order_cash / p)
        if qty < lc.min_qty:
            continue
        existing = have.get(t, [])
        if existing and all(0.5 * qty - 1e-9 <= o.quantity <= 2.0 * qty + 1e-9 for o in existing[:1]):
            continue  # a ticket rests at about the right size: keep its place in the queue
        if budget_left[0] <= 0:
            continue
        budget_left[0] -= 1
        out.append(Intent(strategy=t, kind="quote", side="bid", price=p, qty=qty, ttl_s=None, priority=PRIORITY_LOTTERY,
                          reason=f"{t}: longshot ticket at {p:.3f} (FV {ms.fv.fv:.3f}), {qty} sh, cost {qty * p:,.2f}",
                          cancel_order_ids=[o.order_id for o in existing], **base))
    return out
