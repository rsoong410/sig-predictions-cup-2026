"""Ladder: small resting quotes deeper in the book than the maker's own quote (paper first).

Why (10-01 trade tape): every few minutes someone walks a whole book to 0.995 or 0.005, and the
resting quotes in the way are the ones that get paid. A level deep in the book earns its full
offset whenever such a sweep passes through it.

* Levels: for each o in maker.ladder_offsets_pts, a bid and an ask at s_eff + (o - 3.5) pts from
  the (skewed) FV centre, the maker's own formula; the maker's quote is the 3.5 level.
* Size: about maker.ladder_level_risk SUSQies at risk per level and side, never more than the
  per-market cap room (risk.size counts every resting order of ours on that side).
* Budget: maker.ladder_budget_pct of bankroll, held for the ladder inside the existing quote
  budget (maker.max_total_pct), so the maker's own Kelly-sized quotes cannot use it all. Within
  it the deepest levels are funded first (priority PRIORITY_QUOTE + 1 for the deepest, + 2 ...):
  per SUSQie at risk they earned about 3x the shallow ones in the 10-01 replay.
* Same rules as the maker otherwise: no quotes on a stale or missing FV, wider when FV is low
  confidence, never cross the others' book, nothing on election night or in a closed market.
* A level is re-priced only when it is off by more than ladder_requote_frac x its offset (deep
  levels need no 1-pt precision; this saves writes).
* Each level is its own strategy tag ("ladder6", "ladder10", ...): fills and P&L per level.
* PAPER ONLY unless maker.ladder_live is also true: turning LIVE on never switches it on by itself.
"""

from __future__ import annotations

from ..config import Config
from ..prices import MAX_PRICE, MIN_PRICE, TICK, ask_price, bid_price, pts
from ..risk import RiskManager, share_cost
from .base import PRIORITY_CANCEL, PRIORITY_QUOTE, PRIORITY_URGENT_CANCEL, Intent, MarketState, book_summary
from ..tournament.models import Order

NAME = "ladder"
PRIORITY_LADDER = PRIORITY_QUOTE + 1


def tag(offset: float) -> str:
    return f"{NAME}{offset:g}"


def own_ladder_orders(ms: MarketState) -> list[tuple[Order, str]]:
    out = []
    for o in ms.open_orders:
        m = ms.quote_meta.get(o.order_id)
        if o.open and m is not None and m.strategy.startswith(NAME):
            out.append((o, m.strategy))
    return out


def generate(ms: MarketState, cfg: Config, risk: RiskManager, bankroll: float, *, live: bool) -> list[Intent]:
    mc = cfg.maker
    fv = ms.fv
    mine = own_ladder_orders(ms)
    base = dict(market_id=ms.market_id, exchange_id=ms.exchange_id, fv=fv.fv, fv_detail=fv.as_dict(),
                book=book_summary(ms.book))

    def cancel(orders: list[Order], reason: str, urgent: bool = False, strategy: str = NAME) -> list[Intent]:
        if not orders:
            return []
        return [Intent(strategy=strategy, kind="cancel", cancel_order_ids=[o.order_id for o in orders], reason=reason,
                       priority=PRIORITY_URGENT_CANCEL if urgent else PRIORITY_CANCEL, **base)]

    every = [o for o, _ in mine]
    if not (mc.enabled and mc.ladder_enabled) or (live and not mc.ladder_live):
        return cancel(every, "ladder off" if not (mc.enabled and mc.ladder_enabled) else "ladder is paper-only")
    if cfg.is_election_night:
        return cancel(every, "election-night mode: taker only", urgent=True)
    if ms.status != "open":
        return cancel(every, f"market status {ms.status}", urgent=True)
    if not fv.has_fv:
        return cancel(every, "no FV")
    if fv.stale:
        return cancel(every, f"Kalshi quote stale ({fv.age_s:.0f}s)", urgent=True)

    levels = {tag(float(o)): float(o) for o in mc.ladder_offsets_pts}
    intents = cancel([o for o, t in mine if t not in levels], "level no longer configured")
    # the maker's own centre and half-width (strategies/maker.py desired_quotes)
    s_eff = pts(mc.s_pts) + mc.spread_widen_mult * (fv.spread or 0.0) / 2.0 + (pts(mc.low_conf_widen_pts) if fv.low_conf else 0.0)
    cap = risk.market_cap(bankroll)
    exposure = abs(ms.position) * (ms.avg_cost if ms.avg_cost else (fv.fv if ms.position > 0 else 1 - fv.fv))
    u = 0.0 if cap <= 0 else max(-1.0, min(1.0, (exposure / cap) * (1 if ms.position > 0 else -1 if ms.position < 0 else 0)))
    center = fv.fv - pts(mc.skew_max_pts) * u
    others = ms.others
    ob = others.best_bid if others else None
    oa = others.best_ask if others else None
    for rank, (t, off) in enumerate(sorted(levels.items(), key=lambda kv: -kv[1])):
        # Deepest levels first when the ladder's budget is short: per SUSQie at risk they earned ~3x the
        # shallow ones in the 10-01 tape replay (cheaper to carry, and most sweeps run to 0.995/0.005).
        prio = PRIORITY_LADDER + rank
        dist = s_eff + pts(off - 3.5)
        for side in ("bid", "ask"):
            existing = [o for o, tt in mine if tt == t and o.is_yes_bid == (side == "bid")]
            # A resting level whose edge vs the CURRENT FV fell below the minimum (Kalshi moved through it)
            # goes at once, urgent, like the maker's adverse quotes: it is what a faster bot picks off.
            adverse = any(o.yes_price is not None and (
                (side == "bid" and fv.fv - o.yes_price < pts(mc.min_edge_pts) - 1e-9)
                or (side == "ask" and o.yes_price - fv.fv < pts(mc.min_edge_pts) - 1e-9)) for o in existing)
            raw = center - dist if side == "bid" else center + dist
            in_range = MIN_PRICE - 1e-9 <= raw <= MAX_PRICE + 1e-9  # a level past 0.005/0.995 is dropped, not clamped
            px = bid_price(raw) if side == "bid" else ask_price(raw)
            crosses = (side == "bid" and oa is not None and px >= oa) or (side == "ask" and ob is not None and px <= ob)
            edge = (fv.fv - px) if side == "bid" else (px - fv.fv)
            if not in_range or crosses or edge < pts(mc.min_edge_pts) - 1e-9:
                intents += cancel(existing, f"{t} {side}: {'crosses the book' if crosses else 'out of range'}",
                                  urgent=adverse, strategy=t)
                continue
            if mc.ladder_level_qty > 0:
                want = int(mc.ladder_level_qty)
            else:
                want = int(mc.ladder_level_risk / max(share_cost(side, px), 1e-9))
            sz = risk.size(ms, side, px, fv.fv, bankroll, exclude_ids={o.order_id for o in existing})
            qty = min(want, sz.qty)
            if qty < cfg.risk.min_order_qty:
                intents += cancel(existing, f"{t} {side}: size 0 (cap)", urgent=adverse, strategy=t)
                continue
            if len(existing) == 1 and not adverse:
                o = existing[0]
                meta = ms.quote_meta.get(o.order_id)
                tol = max(mc.near_touch_ticks * TICK, pts(mc.ladder_requote_frac * off))
                fv_moved = meta is not None and meta.fv_at_place is not None and abs(fv.fv - meta.fv_at_place) > tol + 1e-9
                if abs((o.yes_price or 0) - px) <= tol + 1e-9 and not fv_moved and o.quantity <= 1.5 * qty:
                    continue  # close enough: keep it (and its queue position)
            intents.append(Intent(strategy=t, kind="quote", side=side, price=px, qty=qty, ttl_s=mc.quote_ttl_s,
                                  priority=PRIORITY_URGENT_CANCEL if adverse else prio, sizing=sz.as_dict(),
                                  reason=f"{t}: fv {fv.fv:.3f} {'-' if side == 'bid' else '+'} {dist * 100:.1f} pts, "
                                         f"{qty} sh" + ("; ADVERSE: FV moved through the resting level" if adverse else ""),
                                  cancel_order_ids=[o.order_id for o in existing], **base))
    return intents
