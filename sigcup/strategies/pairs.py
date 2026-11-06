"""Pairs: cross-market arbitrage between the party markets of one race.

* Buy-all: if the best offers for YES on every listed party sum to < 1 - m (minus the Kalshi
  probability of unlisted candidates), buy one YES of each per "set". A set pays exactly 1 if one
  of the listed parties wins. Only when the listed parties are (near-)exhaustive.
* Sell-all: if the best bids for YES sum to > 1 + m, sell YES on each (= buy NO on each). n NO
  shares cost n - sum(bids) and pay at least n - 1, so this is safe even when the list is not
  exhaustive (an unlisted winner pays n).
* YES/NO inside one market is a single book on this platform (selling YES == buying NO), so
  there is no within-market pair to trade (MECHANICS §5).
Legs go out together (multi-leg on the live API) with a short expiry.
"""

from __future__ import annotations

import uuid

from ..config import Config
from ..prices import pts
from ..risk import RiskManager, share_cost
from .base import PRIORITY_PAIR, Intent, MarketState, RaceInfo, book_summary

NAME = "pairs"
EXHAUSTIVE_RESIDUAL = 0.01


def generate_race(
    race: RaceInfo, legs: list[MarketState], cfg: Config, risk: RiskManager, bankroll: float
) -> list[Intent]:
    pc = cfg.pairs
    if not pc.enabled or len(legs) < 2:
        return []
    if any(ms.status != "open" or ms.others is None or not ms.fv.has_fv for ms in legs):
        return []
    m = pts(pc.m_pts)
    intents: list[Intent] = []

    min_leg = pts(pc.min_leg_edge_pts)

    def legs_ok(side: str, prices: list[float]) -> bool:
        # each leg alone (if its partner does not fill) must not be worse than min_leg_edge vs FV
        for ms, p in zip(legs, prices):
            fv = ms.fv.fv
            edge = (fv - p) if side == "bid" else (p - fv)  # type: ignore[operator]
            if edge < min_leg - 1e-9:
                return False
        return True

    asks = [ms.others.best_ask for ms in legs]  # type: ignore[union-attr]
    if all(a is not None for a in asks):
        total = sum(asks)  # type: ignore[arg-type]
        residual = race.residual_prob
        ok_exhaustive = race.exhaustive or residual <= EXHAUSTIVE_RESIDUAL or pc.allow_buy_all_nonexhaustive
        if ok_exhaustive and total < 1.0 - m - residual - 1e-9 and legs_ok("bid", asks):  # type: ignore[arg-type]
            sizes = [ms.others.best_ask_size for ms in legs]  # type: ignore[union-attr]
            qty = _pair_qty(legs, "bid", asks, sizes, cfg, risk, bankroll)  # type: ignore[arg-type]
            if qty > 0:
                gid = "pair-" + uuid.uuid4().hex[:12]
                edge = 1.0 - total - residual
                for ms, a in zip(legs, asks):
                    intents.append(_leg(ms, "bid", a, qty, gid, pc.ioc_ttl_s,  # type: ignore[arg-type]
                                        f"buy-all {race.race_key}: sum asks {total:.3f} < 1 - m {m:.3f} - residual "
                                        f"{residual:.3f}; edge/set {edge:.3f}", qty))

    bids = [ms.others.best_bid for ms in legs]  # type: ignore[union-attr]
    if all(b is not None for b in bids):
        total = sum(bids)  # type: ignore[arg-type]
        if total > 1.0 + m + 1e-9 and legs_ok("ask", bids):  # type: ignore[arg-type]
            sizes = [ms.others.best_bid_size for ms in legs]  # type: ignore[union-attr]
            qty = _pair_qty(legs, "ask", bids, sizes, cfg, risk, bankroll)  # type: ignore[arg-type]
            if qty > 0:
                gid = "pair-" + uuid.uuid4().hex[:12]
                for ms, b in zip(legs, bids):
                    intents.append(_leg(ms, "ask", b, qty, gid, pc.ioc_ttl_s,  # type: ignore[arg-type]
                                        f"sell-all {race.race_key}: sum bids {total:.3f} > 1 + m {m:.3f}; "
                                        f"locked edge/set >= {total - 1:.3f}", qty))
    return intents


def _pair_qty(legs: list[MarketState], side: str, prices: list[float], sizes: list[float], cfg: Config,
              risk: RiskManager, bankroll: float) -> int:
    qty = int(min(sizes))
    qty = min(qty, cfg.pairs.max_sets_per_race, cfg.risk.max_order_qty)
    for ms, p in zip(legs, prices):
        # each leg must fit its market cap (riskless sets still tie up capital)
        sz = risk.size(ms, side, p, ms.fv.fv if ms.fv.fv is not None else p, bankroll, use_kelly=False)
        qty = min(qty, sz.cap_qty)
    # and the whole set must be affordable from bankroll
    set_cost = sum(share_cost(side, p) for p in prices)
    if set_cost > 0:
        qty = min(qty, int(max(0.0, bankroll) / set_cost))
    return max(0, qty)


def _leg(ms: MarketState, side: str, price: float, qty: int, gid: str, ttl: float, reason: str, set_qty: int) -> Intent:
    return Intent(strategy=NAME, market_id=ms.market_id, exchange_id=ms.exchange_id, kind="pair", side=side,
                  price=price, qty=qty, ttl_s=ttl, group_id=gid, priority=PRIORITY_PAIR, reason=reason,
                  fv=ms.fv.fv, fv_detail=ms.fv.as_dict(), book=book_summary(ms.book),
                  sizing={"sets": set_qty, "rule": "min touch size across legs, each leg within its cap"})
