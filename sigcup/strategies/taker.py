"""Taker: lift offers below FV - t, hit bids above FV + t.

t_eff = t (+ stale_extra if the Kalshi quote is stale, + low_conf_extra if low confidence).
On election night t = election_night.t_pts. Orders are limit orders at the worst level we
accept, sweeping at most max_depth_levels levels, with a short expiry so leftovers do not
rest. Size: quarter Kelly on the average edge, bounded by the per-market cap and depth.

Election night targets SIG's own resting quotes: they lag Kalshi by about a minute, and they
are the size worth taking. A level of at least maker.sig_min_size shares is treated as SIG's;
the sweep reaches the deepest such level that clears the threshold, even when small orders in
front of it use up max_depth_levels.
"""

from __future__ import annotations

from ..config import Config
from ..prices import pts
from ..risk import RiskManager
from ..tournament.models import Level
from .base import PRIORITY_TAKE, Intent, MarketState, book_summary

NAME = "taker"


def sweep_levels(cands: list[Level], cfg: Config) -> tuple[list[Level], Level | None]:
    """The qualifying levels to take, best first, and the deepest SIG-size level among them (if any)."""
    n = max(1, cfg.taker.max_depth_levels)
    if cfg.is_election_night:
        big = [k for k, lv in enumerate(cands) if lv.quantity >= cfg.maker.sig_min_size]
        if big:
            return cands[: max(n, big[-1] + 1)], cands[big[-1]]
    return cands[:n], None


def threshold(ms: MarketState, cfg: Config) -> tuple[float, list[str]]:
    tc = cfg.taker
    notes: list[str] = []
    if cfg.is_election_night:
        t = pts(cfg.election_night.t_pts)
        notes.append(f"election-night t={cfg.election_night.t_pts}")
    else:
        t = pts(tc.t_pts)
    if ms.fv.stale:
        t += pts(tc.stale_extra_pts)
        notes.append(f"stale +{tc.stale_extra_pts}")
    elif ms.fv.low_conf and ms.fv.source == "kalshi":
        t += pts(tc.low_conf_extra_pts)
        notes.append(f"low-conf +{tc.low_conf_extra_pts}")
    return t, notes


def generate(ms: MarketState, cfg: Config, risk: RiskManager, bankroll: float) -> list[Intent]:
    tc = cfg.taker
    if not tc.enabled or ms.status != "open" or not ms.fv.has_fv:
        return []
    book = ms.others
    if book is None:
        return []
    fv = ms.fv.fv
    assert fv is not None
    if not cfg.is_election_night and not (tc.min_fv - 1e-9 <= fv <= tc.max_fv + 1e-9):
        return []  # 10-01 pm (A1): no new near-certain positions; capital is not parked at 3% a month
    t, notes = threshold(ms, cfg)
    cap_pct = cfg.election_night.size_cap_pct if cfg.is_election_night else None
    intents: list[Intent] = []
    base = dict(strategy=NAME, market_id=ms.market_id, exchange_id=ms.exchange_id, fv=fv,
                fv_detail=ms.fv.as_dict(), book=book_summary(ms.book), ttl_s=tc.ioc_ttl_s, priority=PRIORITY_TAKE)

    close_pts = tc.closable_pts / 100.0 if (tc.closable_pts and not cfg.is_election_night) else None
    # Buy YES: offers at or below fv - t. Size-unknown levels (top-of-book only) are not tradable.
    levels, sig = sweep_levels([lv for lv in book.asks_at_or_below(fv - t) if lv.quantity > 0], cfg)
    if levels and close_pts is not None and (book.best_bid is None or book.best_bid < fv - close_pts - 1e-9):
        levels = []  # B8: nobody bids near FV here, so the position could not be closed near it
    if levels:
        limit = levels[-1].price
        depth = sum(lv.quantity for lv in levels)
        avg = sum(lv.price * lv.quantity for lv in levels) / depth
        sz = risk.size(ms, "bid", avg, fv, bankroll, depth_qty=depth, cap_pct=cap_pct)
        if sz.qty > 0:
            extra = [f"incl SIG-size {sig.quantity:.0f}@{sig.price:.3f}"] if sig else []
            intents.append(Intent(kind="take", side="bid", price=limit, qty=sz.qty,
                                  sizing={**sz.as_dict(), **({"sig_level": [sig.price, sig.quantity]} if sig else {})},
                                  reason=f"offers {levels[0].price:.3f}..{limit:.3f} below fv {fv:.3f} - t {t:.3f} "
                                         f"({len(levels)} lvls, {depth:.0f} sh) {' '.join(notes + extra)}".strip(), **base))
    # Sell YES: bids at or above fv + t.
    levels, sig = sweep_levels([lv for lv in book.bids_at_or_above(fv + t) if lv.quantity > 0], cfg)
    if levels and close_pts is not None and (book.best_ask is None or book.best_ask > fv + close_pts + 1e-9):
        levels = []  # B8: nobody offers near FV here, so the short could not be closed near it
    if levels:
        limit = levels[-1].price
        depth = sum(lv.quantity for lv in levels)
        avg = sum(lv.price * lv.quantity for lv in levels) / depth
        sz = risk.size(ms, "ask", avg, fv, bankroll, depth_qty=depth, cap_pct=cap_pct)
        if sz.qty > 0:
            extra = [f"incl SIG-size {sig.quantity:.0f}@{sig.price:.3f}"] if sig else []
            intents.append(Intent(kind="take", side="ask", price=limit, qty=sz.qty,
                                  sizing={**sz.as_dict(), **({"sig_level": [sig.price, sig.quantity]} if sig else {})},
                                  reason=f"bids {levels[0].price:.3f}..{limit:.3f} above fv {fv:.3f} + t {t:.3f} "
                                         f"({len(levels)} lvls, {depth:.0f} sh) {' '.join(notes + extra)}".strip(), **base))
    return intents
