"""Maker: rest a bid at FV - s and an offer at FV + s.

s_eff = s + spread_widen_mult x (Kalshi half-spread) + (low_conf_widen if low confidence).
Inventory skew shifts both quotes away from the side we already hold.
Touch-aware: if the competing touch is further from FV than our quote, we quote one tick
inside it instead (same queue position, more edge). We never cross the others' book (that
is the taker's job), never quote on a stale FV, and never make where a tight two-sided
quote with large size on both sides already exists (treated as SIG).
"""

from __future__ import annotations

from ..config import Config
from ..prices import MAX_PRICE, MIN_PRICE, TICK, ask_price, bid_price, pts
from ..risk import RiskManager
from .base import (
    PRIORITY_CANCEL,
    PRIORITY_QUOTE,
    PRIORITY_URGENT_CANCEL,
    Intent,
    MarketState,
    book_summary,
)

NAME = "maker"


def is_sig_market(ms: MarketState, cfg: Config) -> bool:
    b = ms.others
    if b is None or b.best_bid is None or b.best_ask is None:
        return False
    tight = (b.best_ask - b.best_bid) <= pts(cfg.maker.sig_tight_spread_pts) + 1e-9
    big = b.best_bid_size >= cfg.maker.sig_min_size and b.best_ask_size >= cfg.maker.sig_min_size
    return tight and big


def desired_quotes(ms: MarketState, cfg: Config, risk: RiskManager, bankroll: float) -> dict[str, tuple[float, str]]:
    """side -> (price, explanation). Empty dict = no quotes wanted."""
    mc = cfg.maker
    fv = ms.fv
    assert fv.fv is not None
    half = (fv.spread or 0.0) / 2.0
    s_eff = pts(mc.s_pts) + mc.spread_widen_mult * half + (pts(mc.low_conf_widen_pts) if fv.low_conf else 0.0)
    cap = risk.market_cap(bankroll)
    # Signed inventory as a fraction of the cap: + when long YES.
    exposure = abs(ms.position) * (ms.avg_cost if ms.avg_cost else (fv.fv if ms.position > 0 else 1 - fv.fv))
    u = 0.0 if cap <= 0 else max(-1.0, min(1.0, (exposure / cap) * (1 if ms.position > 0 else -1 if ms.position < 0 else 0)))
    skew = pts(mc.skew_max_pts) * u
    center = fv.fv - skew
    raw_bid, raw_ask = center - s_eff, center + s_eff
    others = ms.others
    ob = others.best_bid if others else None
    oa = others.best_ask if others else None
    out: dict[str, tuple[float, str]] = {}

    bid = raw_bid
    why_b = f"fv {fv.fv:.3f} - s_eff {s_eff:.3f} - skew {skew:+.3f}"
    if mc.touch_aware and ob is not None and ob + TICK < raw_bid:
        bid = ob + TICK
        why_b += f"; touch-aware: 1 tick over others' bid {ob:.3f}"
    if oa is not None and bid >= oa:  # never cross: post-only emulation
        bid = oa - TICK
        why_b += f"; capped below others' ask {oa:.3f}"
    bid = bid_price(bid) if bid >= MIN_PRICE else -1.0
    if bid >= MIN_PRICE and fv.fv - bid >= pts(mc.min_edge_pts) - 1e-9:
        out["bid"] = (bid, why_b)

    ask = raw_ask
    why_a = f"fv {fv.fv:.3f} + s_eff {s_eff:.3f} - skew {skew:+.3f}"
    if mc.touch_aware and oa is not None and oa - TICK > raw_ask:
        ask = oa - TICK
        why_a += f"; touch-aware: 1 tick under others' ask {oa:.3f}"
    if ob is not None and ask <= ob:
        ask = ob + TICK
        why_a += f"; capped above others' bid {ob:.3f}"
    ask = ask_price(ask) if ask <= MAX_PRICE else 2.0
    if ask <= MAX_PRICE and ask - fv.fv >= pts(mc.min_edge_pts) - 1e-9:
        out["ask"] = (ask, why_a)
    if "bid" in out and "ask" in out and out["bid"][0] >= out["ask"][0]:
        out.pop("bid")
        out.pop("ask")
    return out


def adverse_guard(ms: MarketState, cfg: Config) -> list[Intent]:
    """Book-free safety net: pull maker quotes whose edge vs the current FV is gone, or whose FV is
    stale/missing, even when this loop has no usable depth for the market (the full maker needs a book)."""
    mc = cfg.maker
    quotes = ms.maker_quotes("bid") + ms.maker_quotes("ask")
    if not quotes:
        return []
    fv = ms.fv
    base = dict(strategy=NAME, market_id=ms.market_id, exchange_id=ms.exchange_id, fv=fv.fv, fv_detail=fv.as_dict(),
                book=book_summary(ms.book), priority=PRIORITY_URGENT_CANCEL)
    if not fv.has_fv or fv.stale or cfg.is_election_night or ms.status != "open":
        why = "no FV" if not fv.has_fv else ("Kalshi quote stale" if fv.stale else
                                           ("election-night mode" if cfg.is_election_night else f"status {ms.status}"))
        return [Intent(kind="cancel", cancel_order_ids=[o.order_id for o in quotes], reason=f"guard: {why}", **base)]
    bad = [o for o in quotes if o.yes_price is not None and (
        (o.is_yes_bid and fv.fv - o.yes_price < pts(mc.min_edge_pts) - 1e-9)
        or (not o.is_yes_bid and o.yes_price - fv.fv < pts(mc.min_edge_pts) - 1e-9))]
    if not bad:
        return []
    return [Intent(kind="cancel", cancel_order_ids=[o.order_id for o in bad],
                   reason=f"guard: quote edge below {mc.min_edge_pts} pt vs FV {fv.fv:.3f}", **base)]


def generate(ms: MarketState, cfg: Config, risk: RiskManager, bankroll: float) -> list[Intent]:
    mc = cfg.maker
    own_bids, own_asks = ms.maker_quotes("bid"), ms.maker_quotes("ask")
    own = {"bid": own_bids, "ask": own_asks}
    fv = ms.fv
    base = dict(strategy=NAME, market_id=ms.market_id, exchange_id=ms.exchange_id,
                fv=fv.fv, fv_detail=fv.as_dict(), book=book_summary(ms.book))

    def cancel_all(reason: str, urgent: bool = False) -> list[Intent]:
        ids = [o.order_id for o in own_bids + own_asks]
        if not ids:
            return []
        return [Intent(kind="cancel", cancel_order_ids=ids, reason=reason,
                       priority=PRIORITY_URGENT_CANCEL if urgent else PRIORITY_CANCEL, **base)]

    if not mc.enabled:
        return []
    if not mc.single_level:
        return cancel_all("single-level maker off: the ladder quotes (its 3.5 level replaces this quote)")
    if cfg.is_election_night:
        return cancel_all("election-night mode: taker only", urgent=True)
    if ms.status != "open":
        return cancel_all(f"market status {ms.status}", urgent=True)
    if not fv.has_fv:
        return cancel_all("no FV")
    if fv.stale:
        return cancel_all(f"Kalshi quote stale ({fv.age_s:.0f}s)", urgent=True)
    if is_sig_market(ms, cfg):
        return cancel_all("tight two-sided size on both sides (SIG): take only")

    want = desired_quotes(ms, cfg, risk, bankroll)
    intents: list[Intent] = []
    for side in ("bid", "ask"):
        existing = own[side]
        target = want.get(side)
        # Adverse check first: an existing quote that now has too little edge must go now.
        adverse = [o for o in existing if o.yes_price is not None and (
            (side == "bid" and fv.fv - o.yes_price < pts(mc.min_edge_pts) - 1e-9)
            or (side == "ask" and o.yes_price - fv.fv < pts(mc.min_edge_pts) - 1e-9))]
        if target is None:
            if existing:
                intents.append(Intent(kind="cancel", side=side, cancel_order_ids=[o.order_id for o in existing],
                                      reason="no quote wanted on this side",
                                      priority=PRIORITY_URGENT_CANCEL if adverse else PRIORITY_CANCEL, **base))
            continue
        price, why = target
        # only the maker quotes this one replaces stop counting; manual/orphan orders still use cap room
        sz = risk.size(ms, side, price, fv.fv, bankroll, exclude_ids={o.order_id for o in existing})
        if sz.qty <= 0:
            if existing:
                intents.append(Intent(kind="cancel", side=side, cancel_order_ids=[o.order_id for o in existing],
                                      reason="size 0 (cap/Kelly)", priority=PRIORITY_CANCEL, **base))
            continue
        if existing and not adverse:
            o = existing[0]
            meta = ms.quote_meta.get(o.order_id)
            fv_moved = meta is not None and meta.fv_at_place is not None and \
                abs(fv.fv - meta.fv_at_place) > pts(mc.requote_fv_move_pts) + 1e-9
            off_touch = abs((o.yes_price or 0) - price) > mc.near_touch_ticks * TICK + 1e-9
            # Only resize when the resting quote is too BIG (risk). A smaller one is usually a
            # partial fill or a portfolio-budget shrink; re-posting it would just churn writes.
            size_off = o.quantity > 1.5 * sz.qty
            if len(existing) == 1 and not fv_moved and not off_touch and not size_off:
                continue  # keep the resting quote (and its queue position)
            why = why + ("; FV moved" if fv_moved else "") + ("; off target/touch" if off_touch else "") + \
                ("; size off" if size_off else "")
        intents.append(Intent(kind="quote", side=side, price=price, qty=sz.qty, ttl_s=mc.quote_ttl_s,
                              priority=PRIORITY_URGENT_CANCEL if adverse else PRIORITY_QUOTE,
                              reason=why, sizing=sz.as_dict(),
                              cancel_order_ids=[o.order_id for o in existing], **base))
    return intents
