"""10-05 22:2x orders item A13: election night, the call-to-bid path (election_night.call_bids_on, off outside
election-night mode). When the results process (sigcup/results) has a race at call level call_bid_level (4) with a
winner, the engine in one loop:
- cancels every opening order of ours on the losing side of that race - the loser's YES bids and the winner's YES offers
  (an offer of the winner's YES opens NO) - and keeps every exit (orders of the closing strategies stay);
- rests bids on the winner's YES at Kalshi minus call_bid_pts (10, 15 and 25 pts), call_bid_pct (2%) of bankroll at bid
  each, all of them inside free cash, never at or through the others' best offer (a tick under it) - no take, no market
  order;
- offers what those bids bought at call_exit_px (0.97), never more than held.
The calls come from the results process's status file (its "levels": {race: [level, winner, disputed]}); a race's
markets from the race map (party -> exchange id)."""
from __future__ import annotations

import json
from pathlib import Path

from .prices import TICK
from .strategies.base import PRIORITY_CANCEL, PRIORITY_QUOTE, Intent, MarketState

CLOSES = ("unwind", "touch:x", "bank", "news:exit", "news:fast", "risk", "mid:x", "cov:x", "sl:x", "call:x")


def called_races(status: dict, level: int) -> dict[str, str]:
    """race -> its winner ('D' or 'R') for the races at `level` or higher, not disputed"""
    out = {}
    for race, v in (status.get("levels") or {}).items():
        try:
            lvl, win, disp = int(v[0]), v[1], bool(v[2])
        except (TypeError, ValueError, IndexError):
            continue
        if lvl >= level and win in ("D", "R") and not disp:
            out[str(race)] = win
    return out


def plan_call_bids(called: dict[str, str], race_markets: dict[str, dict[str, str]], states: dict[str, MarketState],
                   kalshi: dict[str, float | None], bankroll: float, cash: float | None, cfg, held_call: dict[str, float],
                   min_q: int = 1) -> tuple[list[Intent], list[str]]:
    """The intents of one loop for the called races -> (intents, lines saying what was done). `kalshi`: exchange ->
    Kalshi's YES price; `held_call`: exchange -> the YES shares the call bids bought and still held."""
    by_ex = {ms.exchange_id: ms for ms in states.values()}
    out: list[Intent] = []
    said: list[str] = []
    free = max(0.0, float(cash or 0.0))
    per = max(0.0, bankroll) * cfg.call_bid_pct / 100.0
    for race, win in sorted(called.items()):
        mk = race_markets.get(race) or {}
        lose = "R" if win == "D" else "D"
        w_ex, l_ex = mk.get(win), mk.get(lose)
        # 1. the losing side's openings come off; every exit stays
        for ex, side in ((l_ex, "bid"), (w_ex, "ask")):
            ms = by_ex.get(ex) if ex else None
            if ms is None:
                continue
            ids = [od.order_id for od in ms.open_orders if od.open and ("bid" if od.is_yes_bid else "ask") == side
                   and not str(getattr(ms.quote_meta.get(od.order_id), "strategy", "") or "").startswith(CLOSES)]
            if ids:
                out.append(Intent(strategy="call:cancel", market_id=ms.market_id, exchange_id=ms.exchange_id, kind="cancel",
                                  cancel_order_ids=ids, priority=PRIORITY_CANCEL,
                                  reason=f"call-to-bid (A13): {race} called for {win} at level 4+ - our openings on the losing "
                                         "side go"))
                said.append(f"{race}: cancel {len(ids)} opening {'bids' if side == 'bid' else 'offers'} in {ex}")
        ms = by_ex.get(w_ex) if w_ex else None
        if ms is None:
            said.append(f"{race}: no market for the winner {win}")
            continue
        k = kalshi.get(w_ex)
        o = ms.others
        # 3. what the call bids bought rests at the exit price, never more than held
        q_x = int(min(held_call.get(w_ex, 0.0), max(0.0, float(ms.position or 0.0))) + 1e-6)
        if q_x >= min_q:
            out.append(Intent(strategy=f"call:xa@{cfg.call_exit_px:.3f}", market_id=ms.market_id, exchange_id=w_ex, kind="quote",
                              side="ask", price=round(cfg.call_exit_px, 3), qty=q_x, priority=PRIORITY_QUOTE - 1,
                              reason=f"call-to-bid exit (A13): the call bids' {q_x:,} shares at {cfg.call_exit_px:.2f}"))
        if k is None:
            said.append(f"{race}: no Kalshi price for {w_ex} - no bid")
            continue
        # 2. the winner's YES bids under Kalshi, inside free cash, never through the others' offer (levels that land on
        # one price - the offer caps both - go as one order)
        by_px: dict[float, Intent] = {}
        for pts in cfg.call_bid_pts:
            px = round(int((k - pts / 100.0) / TICK + 1e-9) * TICK, 3)
            if o is not None and o.best_ask is not None and px >= o.best_ask - 1e-9:
                px = round(o.best_ask - TICK, 3)
            if px < 0.01:
                continue
            q = int(min(per, free) / px + 1e-6)
            if q < min_q or q * px < 25.0:
                said.append(f"{race}: bid {pts:g} pts under Kalshi left off (free cash {free:,.0f})")
                continue
            free -= q * px
            said.append(f"{race}: bid {q:,} YES @ {px:.3f} in {w_ex} ({pts:g} pts under Kalshi {k:.3f})")
            if px in by_px:
                by_px[px].qty += q
                continue
            by_px[px] = Intent(strategy=f"call:eb{int(pts):02d}@{px:.3f}", market_id=ms.market_id, exchange_id=w_ex, kind="quote",
                               side="bid", price=px, qty=q, priority=PRIORITY_QUOTE,
                               reason=f"call-to-bid (A13): {race} called for {win} - YES bid {pts:g} pts under Kalshi {k:.3f} "
                                      f"(or a tick under the others' offer)")
            out.append(by_px[px])
    return out, said


def read_status(path: str) -> dict:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
