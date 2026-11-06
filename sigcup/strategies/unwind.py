"""Unwind / netting closer (10-01 pm strategy, C(iv) + D): no fill is held to settlement by default.

On this platform YES + NO in one market pay 1.00 and net at once, so buying the opposite side IS the
close. For every position (except unwind.hold_markets, and the legacy carry in unwind.hold_qty: only
what was caught on top of it is closed):
* take the close at once when the others' prices realize at least unwind.net_pts a share (the netting
  close), or at least half the edge captured at fill (FV - cost) when that is smaller. At ANY FV: a catch
  in a near-certain market (NO bought at 0.05 where FV is 0.99) is closed by buying YES at ~0.02;
* otherwise, in the wall markets (catcher.wall_exchanges), CYCLE (10-01 15:50): rest the close one tick
  inside the front wall on the other side, where the next sweep the other way takes it (cycle_price);
* otherwise, only when FV is inside [unwind.min_fv, unwind.max_fv], rest the closing order at
  FV + rest_offset (closing a YES long) or FV - rest_offset (a NO long), re-priced when more than a
  point off. Near-certain positions are not sold at about fair.
Never more than the position, and never a second close while one of ours rests or was sent in the
last 90 s (`recent`): the position read may trail the fill.
"""

from __future__ import annotations

from ..config import Config, held_excess
from ..prices import TICK, ask_price, bid_price, pts
from ..timeutil import parse_iso
from .base import PRIORITY_CANCEL, PRIORITY_QUOTE, PRIORITY_TAKE, PRIORITY_URGENT_CANCEL, Intent, MarketState, book_summary

NAME = "unwind"
# 10-06 11:1x orders A16 (deploy 180's fault): the engine places the work-out exits (B7, unwind:workout*) and the
# third floor's exits (B8, unwind:floor3x*); this strategy's own-orders lists leave them alone - before, the cheap
# side's close functions took every unwind* order as their own and cancelled the ones their plan did not use
NOT_OURS = ("unwind:workout", "unwind:floor3x")


def _own(strategy: str) -> bool:
    """an order this strategy placed: tagged unwind*, but not the engine's work-out or third-floor exits"""
    return strategy.startswith(NAME) and not strategy.startswith(NOT_OURS)


def generate(ms: MarketState, cfg: Config, *, live: bool, recent: bool = False, cash_low: bool = False,
             one_way: bool = False, lottery_qty: float = 0.0, age_s: float = 0.0,
             old_qty: float | None = None, exit_qty: float = 0.0, cheap: dict | None = None,
             reach_fit: dict | None = None) -> list[Intent]:
    """Decision 3 (10-01 evening): shares older than unwind.max_hold_s are never sold into bids any more; they get ONE
    resting offer (tag 'unwind:aged', see _aged_offer). Everything else - the young lots - goes through _generate."""
    u = cfg.unwind
    aged: list[Intent] = []
    aq = 0
    have_aged = [o for o in ms.open_orders
                 if o.open and (m := ms.quote_meta.get(o.order_id)) is not None and m.strategy == NAME + ":aged"]
    fv = ms.fv.fv
    usable = (u.enabled and not (live and not u.live) and not cfg.is_election_night and ms.fv.has_fv and not ms.fv.stale
              and ms.status == "open" and fv is not None)
    # orders after R1-R4, item 1: close where the opposite sweeps typically reach when it locks >= reach_min_lock a
    # share over the entry (replaces the buy-back's FV + 0.02 when it does); cheap-side stock has its own rule (item 3)
    rt = cheap is not None and bool(cheap.get("rt"))  # one book: round-trip stock - the cheap side's kind of close
    # 10-03 evening item 5: a market whose stock's close the strategist placed where the sweeps reach - that close only
    rt = rt or (cheap is not None and cheap.get("at_reach") is not None)
    if usable and reach_fit and u.reach_min_lock > 0 and not (u.hold_qty or {}).get(ms.market_id) \
            and ms.market_id not in {str(m) for m in u.hold_markets}:
        pos_r = held_excess(ms.position, lottery_qty) if lottery_qty > 0 else ms.position
        cf = cfg.catcher.cheap_fv
        cs_ = _cheap_side(ms, cfg)  # (10-03 afternoon item 5: the platform's mid sorts the cheap side)
        stock = rt or (bool(cf) and ((pos_r > 0 and cs_ == "bid") or (pos_r < 0 and cs_ == "ask")))
        if abs(pos_r) >= cfg.risk.min_order_qty and not stock:
            ro = _reach_exit(ms, cfg, pos_r, reach_fit)
            if ro is not None:
                return ro
    # four-day orders item 5: a position a near-certain fade opened gets ONE buy-back for its full size at FV or
    # within one tick; nothing else closes it (A3)
    lo_b, hi_b = u.buyback_fv_lo, u.buyback_fv_hi
    if usable and not rt and (lo_b > 0 or hi_b < 1) and (fv <= lo_b + 1e-9 or fv >= hi_b - 1e-9) \
            and ms.market_id not in {str(m) for m in u.hold_markets}:
        held_b = float((u.hold_qty or {}).get(ms.market_id, 0) or 0)
        pos_b = held_excess(ms.position, held_b)
        if lottery_qty > 0:
            pos_b = held_excess(pos_b, lottery_qty)
        if abs(pos_b) >= cfg.risk.min_order_qty and ((pos_b < 0 and fv <= lo_b + 1e-9) or (pos_b > 0 and fv >= hi_b - 1e-9)):
            return _buyback(ms, cfg, pos_b)
    # four-day orders 6b: cheap-side inventory (YES held where FV <= cheap_fv, NO held where FV >= 1 - cheap_fv) goes
    # on a covered ladder inside the range the sweeps reached - selling owned shares needs no cash
    if usable and cheap is not None and cfg.catcher.cheap_fv:
        held_c = float((u.hold_qty or {}).get(ms.market_id, 0) or 0)
        pos_c = held_excess(ms.position, held_c)
        if lottery_qty > 0:
            pos_c = held_excess(pos_c, lottery_qty)
        cf = cfg.catcher.cheap_fv
        cs_ = _cheap_side(ms, cfg)  # (10-03 afternoon item 5: the platform's mid sorts the cheap side)
        if abs(pos_c) >= cfg.risk.min_order_qty and (rt or (pos_c > 0 and cs_ == "bid") or (pos_c < 0 and cs_ == "ask")):
            if cfg.catcher.cheap_flow:  # orders after R1-R4 item 3: one close at the buy sweeps' reach
                return _cheap_exit(ms, cfg, pos_c, cheap)
            return _cheap_ladder(ms, cfg, pos_c, cheap)
    # 21:2x strategist decision 3: the sniper's shares (exit_qty, > 0 only while free cash is under the threshold)
    # get ONE exit offer at FV now, whatever their age; the rest of the position goes on as before
    exits: list[Intent] = []
    eq = 0
    have_exit = [o for o in ms.open_orders
                 if o.open and (m := ms.quote_meta.get(o.order_id)) is not None and m.strategy == NAME + ":exit"]
    if usable and exit_qty >= cfg.risk.min_order_qty and ms.market_id not in {str(m) for m in u.hold_markets}:
        held = float((u.hold_qty or {}).get(ms.market_id, 0) or 0)
        pos = held_excess(ms.position, held)
        if lottery_qty > 0:
            pos = held_excess(pos, lottery_qty)
        eq = int(min(abs(pos), exit_qty))
        if eq >= cfg.risk.min_order_qty:
            exits = _exit_offer(ms, cfg, pos > 0, eq, have_exit)
        else:
            eq = 0
    if not eq and have_exit:
        exits = [Intent(strategy=NAME + ":exit", market_id=ms.market_id, exchange_id=ms.exchange_id, fv=fv,
                        kind="cancel", cancel_order_ids=[o.order_id for o in have_exit],
                        reason="sniper exits off (free cash back) or no sniper shares left", priority=PRIORITY_CANCEL)]
    if usable and u.max_hold_s > 0 and age_s >= u.max_hold_s and old_qty is not None \
            and ms.market_id not in {str(m) for m in u.sell_now}:
        held = float((u.hold_qty or {}).get(ms.market_id, 0) or 0)
        pos = held_excess(ms.position, held)
        if lottery_qty > 0:
            pos = held_excess(pos, lottery_qty)
        aq = int(min(abs(pos) - eq, old_qty))
        if aq >= cfg.risk.min_order_qty:
            aged = _aged_offer(ms, cfg, pos > 0, aq, have_aged)
        else:
            aq = 0
    if not aq and have_aged:
        aged = [Intent(strategy=NAME + ":aged", market_id=ms.market_id, exchange_id=ms.exchange_id, fv=fv,
                       kind="cancel", cancel_order_ids=[o.order_id for o in have_aged], reason="no aged lots left",
                       priority=PRIORITY_CANCEL)]
    return exits + aged + _generate(ms, cfg, live=live, recent=recent, cash_low=cash_low, one_way=one_way,
                                    lottery_qty=lottery_qty, age_s=0.0 if aq else age_s, old_qty=None, aged_qty=aq,
                                    exit_qty=eq)


def _generate(ms: MarketState, cfg: Config, *, live: bool, recent: bool = False, cash_low: bool = False,
              one_way: bool = False, lottery_qty: float = 0.0, age_s: float = 0.0,
              old_qty: float | None = None, aged_qty: int = 0, exit_qty: int = 0) -> list[Intent]:
    u = cfg.unwind
    have = [o for o in ms.open_orders
            if o.open and (m := ms.quote_meta.get(o.order_id)) is not None and m.strategy == NAME]
    fv = ms.fv
    base = dict(strategy=NAME, market_id=ms.market_id, exchange_id=ms.exchange_id, fv=fv.fv,
                fv_detail=fv.as_dict(), book=book_summary(ms.book))

    def cancel(reason: str, urgent: bool = False) -> list[Intent]:
        if not have:
            return []
        return [Intent(kind="cancel", cancel_order_ids=[o.order_id for o in have], reason=reason,
                       priority=PRIORITY_URGENT_CANCEL if urgent else PRIORITY_CANCEL, **base)]

    if not u.enabled or (live and not u.live) or cfg.is_election_night:
        return cancel("unwind off")
    pos = ms.position
    if abs(pos) < cfg.risk.min_order_qty:
        return cancel("no position left")
    if not fv.has_fv or fv.stale or ms.status != "open":
        return cancel("FV stale/missing or market not open", urgent=True)
    f = fv.fv
    assert f is not None
    if ms.market_id in {str(m) for m in u.hold_markets}:
        return cancel("held by your decision (legacy carry position)")
    held = float((u.hold_qty or {}).get(ms.market_id, 0) or 0)
    total = pos
    pos = held_excess(pos, held)  # only what was caught on top of the legacy carry is unwound
    if lottery_qty > 0:
        pos = held_excess(pos, lottery_qty)  # longshot tickets (17:50 D8) are never unwound
    if abs(pos) < cfg.risk.min_order_qty:
        return cancel("held by your decision (legacy carry position)")
    in_band = u.min_fv - 1e-9 <= f <= u.max_fv + 1e-9
    long_yes = pos > 0
    qty = int(abs(pos)) - int(aged_qty) - int(exit_qty)  # the aged and the sniper's shares have their own offers
    if qty < cfg.risk.min_order_qty:
        return cancel("all of it has its own offer (unwind:aged / unwind:exit)")
    value = f if long_yes else 1.0 - f
    cost = ms.avg_cost if ms.avg_cost else value
    hc = (u.hold_cost or {}).get(ms.market_id)
    if hc is not None and ms.avg_cost and held and total * held > 0 and abs(pos) > 0 and abs(total) > abs(pos):
        cost = (ms.avg_cost * abs(total) - float(hc) * abs(held)) / abs(pos)  # the catch's own cost
    edge = value - cost  # captured at fill, per share at FV
    need = pts(u.net_pts)
    if u.half_edge and edge > 0:
        need = min(need, edge / 2)
    others = ms.others
    if long_yes:
        levels, side = (others.bids if others else []), "ask"  # sell YES into the bids
        realized = lambda p: p - cost  # noqa: E731
    else:
        levels, side = (others.asks if others else []), "bid"  # buy YES from the asks (closes the NO)
        realized = lambda p: (1.0 - p) - cost  # noqa: E731
    hot = ms.exchange_id in {str(x) for x in cfg.catcher.wall_exchanges}
    if u.global_floor_pts:
        # decision 3 (evening): no rule sells a lot below FV - 0.01 (nor buys YES above FV + 0.01 to close a NO)
        fl = pts(u.global_floor_pts)
        levels = [lv for lv in levels if ((lv.price >= f - fl - 1e-9) if long_yes else (lv.price <= f + fl + 1e-9))]
    sell_now = ms.market_id in {str(m) for m in u.sell_now}
    if sell_now:  # (decision 3: aged lots are never sold into bids; only an explicit sell_now market is)
        # your evening restatement B4: cash never sleeps - a position not closed within the hour is sold at the
        # best price on the other side, a clip the size of that level, every loop until it is gone
        if recent or have:
            if have and not recent:
                return cancel(f"held {age_s / 60:.0f} min: its resting close makes way for the sale", urgent=True)
            return []
        lim = pts(u.max_hold_safety_pts)
        ok = [lv for lv in levels if lv.quantity > 0
              and ((lv.price >= f - lim - 1e-9) if long_yes else (lv.price <= f + lim + 1e-9))]
        ok = ok[: max(1, cfg.taker.max_depth_levels)]  # the resting levels, at most 3 a loop (never the sweeper)
        if not ok:
            return []  # nothing within the safety bound: wait for a level (reported in the hourly)
        q = min(qty, int(sum(lv.quantity for lv in ok)))
        if q >= cfg.risk.min_order_qty:
            return [Intent(kind="take", side=side, price=ok[-1].price, qty=q, ttl_s=cfg.taker.ioc_ttl_s, priority=PRIORITY_TAKE,
                           reason=f"held {age_s / 60:.0f} min > {u.max_hold_s / 60:.0f}: sell {q} of {'YES' if long_yes else 'NO'} "
                                  f"{qty} into the resting levels down to {ok[-1].price:.3f} (cost {cost:.3f}, FV {f:.3f})", **base)]
        return []
    if cash_low and not hot:
        return _close_at_fv(ms, cfg, have, base, cancel, long_yes, side, levels, qty, cost, f, recent)
    if u.global_floor_pts:  # decision 3: the netting close is bound by the global floor too
        _fl = pts(u.global_floor_pts)
        levels = [lv for lv in levels if ((lv.price >= f - _fl - 1e-9) if long_yes else (lv.price <= f + _fl + 1e-9))]
    good = [lv for lv in levels if lv.quantity > 0 and realized(lv.price) >= need - 1e-9]
    good = good[: max(1, cfg.taker.max_depth_levels)]  # we are never the sweeper (10-01): at most 3 levels
    if good and not have and not recent:
        q = min(qty, int(sum(lv.quantity for lv in good)))
        if q >= cfg.risk.min_order_qty:
            return [Intent(kind="take", side=side, price=good[-1].price, qty=q, ttl_s=cfg.taker.ioc_ttl_s,
                           priority=PRIORITY_TAKE,
                           reason=f"close {q} of {'YES' if long_yes else 'NO'} {qty} (cost {cost:.3f}, FV {f:.3f}): "
                                  f"realizes >= {need * 100:.1f} pts a share down to {good[-1].price:.3f}", **base)]
    if hot and not recent and not have and ms.market_id not in {str(m) for m in u.keep_parked} and (
            one_way or ms.market_id in {str(m) for m in u.parked_exit_markets}):
        # your 17:50 A2: a parked catch where sweeps come one way only is sold into the other side at once when
        # that costs at most parked_exit_pts a share against its cost (cash back for the walls and the sniper)
        lim = pts(u.parked_exit_pts)
        ok = [lv for lv in levels if lv.quantity > 0 and realized(lv.price) >= -lim - 1e-9][: max(1, cfg.taker.max_depth_levels)]
        q = min(qty, int(sum(lv.quantity for lv in ok)))
        if ok and q >= cfg.risk.min_order_qty:
            return [Intent(kind="take", side=side, price=ok[-1].price, qty=q, ttl_s=cfg.taker.ioc_ttl_s,
                           priority=PRIORITY_TAKE,
                           reason=f"parked catch out: {q} of {'YES' if long_yes else 'NO'} {qty} (cost {cost:.3f}) "
                                  f"at {ok[-1].price:.3f}, within {u.parked_exit_pts:g} pt of cost", **base)]
    if recent:
        return []  # a close just went out: wait for the position read to catch up
    if cfg.catcher.enabled and ms.exchange_id in {str(x) for x in cfg.catcher.wall_exchanges}:
        # Cycle, do not hold (your 15:50 rule 3): in the wall markets the close rests one tick inside the
        # front wall on the other side (toward 0.99 / 0.01), where the next sweep the other way takes it.
        cpx, why = cycle_price(ms, cfg, long_yes, cost)
        if cpx is None and len(have) == 1 and have[0].yes_price is not None and abs(have[0].quantity - qty) < 1 and (
                (have[0].yes_price - cost) if long_yes else ((1.0 - have[0].yes_price) - cost)) >= TICK - 1e-9:
            return []  # no wall in this (maybe shallow) book read: a resting close that still realizes stays
        if cpx is None:
            return cancel(f"cycle: {why}; held until something arrives")
        if len(have) == 1 and abs((have[0].yes_price or 0) - cpx) < 1e-9 and abs(have[0].quantity - qty) < 1:
            return []  # resting cycle close is still right (keeps its queue position)
        return [Intent(kind="quote", side=side, price=cpx, qty=qty, ttl_s=cfg.catcher.ttl_s, priority=PRIORITY_QUOTE,
                       reason=f"cycle: re-offer {'YES' if long_yes else 'NO'} {qty} (cost {cost:.3f}) at {cpx:.3f}, {why}",
                       cancel_order_ids=[o.order_id for o in have], **base)]
    if not in_band:
        # Near-certain markets: only the immediate close above (a catch there realizes ~90 pts at once);
        # a resting close at FV +/- 1 would just sell a near-certain winner at about fair.
        return cancel("near-certain: closes only when it realizes the edge at once")
    off = pts(u.rest_offset_pts)
    px = ask_price(f + off) if long_yes else bid_price(f - off)
    best_other = (others.best_bid if long_yes else others.best_ask) if others else None
    if best_other is not None and ((long_yes and px <= best_other) or (not long_yes and px >= best_other)):
        px = best_other + TICK if long_yes else best_other - TICK  # rest, never cross (crossing = a take above)
    if len(have) == 1 and abs((have[0].yes_price or 0) - px) <= pts(1.0) + 1e-9 and abs(have[0].quantity - qty) < 1:
        return []  # resting close is still right
    return [Intent(kind="quote", side=side, price=px, qty=qty, ttl_s=u.ttl_s, priority=PRIORITY_QUOTE,
                   reason=f"rest the close of {'YES' if long_yes else 'NO'} {qty} at FV {'+' if long_yes else '-'} "
                          f"{u.rest_offset_pts:g} pt",
                   cancel_order_ids=[o.order_id for o in have], **base)]


def cycle_price(ms: MarketState, cfg: Config, long_yes: bool, cost: float) -> tuple[float | None, str]:
    """One tick inside the front wall (innermost level of others' orders >= catcher.wall_min_qty) on the side
    that closes the position: offers for a YES long, bids for a NO long. Never crosses the book, and must
    realize at least a tick over the position's cost."""
    c = cfg.catcher
    book = ms.book_ex_own or ms.book
    others = ms.others
    if book is None:
        return None, "no book"
    if long_yes:
        walls = [lv for lv in book.asks if lv.quantity >= c.wall_min_qty]
        if not walls:
            return None, "no offer wall in view"
        w = min(walls, key=lambda lv: lv.price)
        px = round(w.price - TICK, 3)
        if others is not None and others.best_bid is not None and px <= others.best_bid + 1e-9:
            px = round(others.best_bid + TICK, 3)
        if px - cost < TICK - 1e-9 or px > 0.995 + 1e-9:
            return None, f"one tick inside the {w.price:.3f} offer wall realizes nothing over cost {cost:.3f}"
    else:
        walls = [lv for lv in book.bids if lv.quantity >= c.wall_min_qty]
        if not walls:
            return None, "no bid wall in view"
        w = max(walls, key=lambda lv: lv.price)
        px = round(w.price + TICK, 3)
        if others is not None and others.best_ask is not None and px >= others.best_ask - 1e-9:
            px = round(others.best_ask - TICK, 3)
        if (1.0 - px) - cost < TICK - 1e-9 or px < 0.005 - 1e-9:
            return None, f"one tick inside the {w.price:.3f} bid wall realizes nothing over cost {cost:.3f}"
    f = ms.fv.fv
    if cfg.unwind.global_floor_pts and f is not None:
        fl = pts(cfg.unwind.global_floor_pts)
        if long_yes and px < f - fl - 1e-9:
            px = ask_price(f - fl)  # decision 3: never sold below FV - 0.01
        elif not long_yes and px > f + fl + 1e-9:
            px = bid_price(f + fl)
    return px, f"one tick inside a {w.quantity:,.0f}-share wall at {w.price:.3f}"


def _close_at_fv(ms: MarketState, cfg: Config, have, base, cancel, long_yes: bool, side: str, levels, qty: int,
                 cost: float, f: float, recent: bool) -> list[Intent]:
    """Your 10-01 17:2x cash floor (free cash < unwind.cash_floor_pct of bankroll), outside the wall markets:
    close at ~FV. Take any level within unwind.floor_take_pts of FV (at most 3 levels: never the sweeper),
    else rest the close AT FV - in band or not - until free cash is back above the floor."""
    u = cfg.unwind
    band = pts(u.floor_take_pts)
    if u.global_floor_pts:
        band = min(band, pts(u.global_floor_pts))  # decision 3: the global floor binds the cash-floor takes
    ok = [lv for lv in levels if lv.quantity > 0
          and ((lv.price >= f - band - 1e-9) if long_yes else (lv.price <= f + band + 1e-9))]
    ok = ok[: max(1, cfg.taker.max_depth_levels)]
    if ok and not have and not recent:
        q = min(qty, int(sum(lv.quantity for lv in ok)))
        if q >= cfg.risk.min_order_qty:
            return [Intent(kind="take", side=side, price=ok[-1].price, qty=q, ttl_s=cfg.taker.ioc_ttl_s,
                           priority=PRIORITY_TAKE,
                           reason=f"cash floor: close {q} of {'YES' if long_yes else 'NO'} {qty} at ~FV {f:.3f} "
                                  f"(cost {cost:.3f}) down to {ok[-1].price:.3f}", **base)]
    if recent:
        return []
    px = ask_price(f) if long_yes else bid_price(f)
    others = ms.others
    best_other = (others.best_bid if long_yes else others.best_ask) if others else None
    if best_other is not None and ((long_yes and px <= best_other) or (not long_yes and px >= best_other)):
        px = best_other + TICK if long_yes else best_other - TICK  # rest, never cross
    if not (0.005 - 1e-9 <= px <= 0.995 + 1e-9):
        return cancel("cash floor: no price on the grid")
    if len(have) == 1 and abs((have[0].yes_price or 0) - px) < 1e-9 and abs(have[0].quantity - qty) < 1:
        return []
    return [Intent(kind="quote", side=side, price=px, qty=qty, ttl_s=u.ttl_s, priority=PRIORITY_QUOTE,
                   reason=f"cash floor: rest the close of {'YES' if long_yes else 'NO'} {qty} at FV ({px:.3f})",
                   cancel_order_ids=[o.order_id for o in have], **base)]



def _aged_offer(ms: MarketState, cfg: Config, long_yes: bool, aq: int, have: list) -> list[Intent]:
    """Decision 3 (10-01 evening): ONE resting offer for the aged shares at max(FV, one tick inside the opposite
    wall) - a NO lot: a bid at min(FV, one tick inside the bid wall) - never crossing the book (they are not sold
    into bids). Re-priced only when FV moved by a tick or more since it was placed, and then at most once per
    unwind.aged_reprice_s. A lot that does not fill stays on the book (parked)."""
    import time as _t

    u, c = cfg.unwind, cfg.catcher
    f = ms.fv.fv
    assert f is not None
    book = ms.book_ex_own or ms.book
    others = ms.others
    if long_yes:
        walls = [lv for lv in (book.asks if book else []) if lv.quantity >= c.wall_min_qty]
        px = ask_price(f)
        if walls:
            px = max(px, round(min(w.price for w in walls) - TICK, 3))
        if others is not None and others.best_bid is not None and px <= others.best_bid + 1e-9:
            px = round(others.best_bid + TICK, 3)
        side = "ask"
    else:
        walls = [lv for lv in (book.bids if book else []) if lv.quantity >= c.wall_min_qty]
        px = bid_price(f)
        if walls:
            px = min(px, round(max(w.price for w in walls) + TICK, 3))
        if others is not None and others.best_ask is not None and px >= others.best_ask - 1e-9:
            px = round(others.best_ask - TICK, 3)
        side = "bid"
    if not (0.005 - 1e-9 <= px <= 0.995 + 1e-9):
        return []
    tagname = NAME + ":aged"
    if have:
        from ..timeutil import parse_iso

        m = ms.quote_meta.get(have[0].order_id)
        placed_fv = m.fv_at_place if m is not None else None
        # when it was placed: the order's own creation time (survives restarts), else when we last emitted it
        placed_at = _AGED_PLACED.get(ms.exchange_id)
        ca = parse_iso(have[0].created_at) if getattr(have[0], "created_at", None) else None
        if ca is not None:
            placed_at = ca.timestamp()
        recent = placed_at is not None and _t.time() - placed_at < u.aged_reprice_s
        fv_moved = placed_fv is None or abs(placed_fv - f) >= TICK - 1e-9
        hq = sum(float(o.quantity) for o in have)
        oversized = hq > aq + 0.5  # fewer aged shares than it offers (a fill elsewhere): shrink it now
        # 21:1x fix: more lots aging into it (the sniper adds lots all the time) waits for the same 10-min cadence
        # as an FV re-price; until then the newly aged shares rest nowhere (never sold into bids)
        if len(have) == 1 and not oversized and (recent or (not fv_moved and abs(hq - aq) < 1)):
            return []  # keep its place: re-priced only when FV moved, at most once per aged_reprice_s
    it = Intent(strategy=tagname, market_id=ms.market_id, exchange_id=ms.exchange_id, fv=f, fv_detail=ms.fv.as_dict(),
                book=book_summary(ms.book), kind="quote", side=side, price=px, qty=aq, ttl_s=cfg.catcher.ttl_s,
                priority=PRIORITY_QUOTE + 12,
                reason=f"aged lots: one resting offer for {aq} {'YES' if long_yes else 'NO'} at {px:.3f} (FV {f:.3f}); "
                       f"stays until filled (parked)",
                cancel_order_ids=[o.order_id for o in have])
    _AGED_PLACED[ms.exchange_id] = _t.time()
    return [it]


def _exit_offer(ms: MarketState, cfg: Config, long_yes: bool, eq: int, have: list) -> list[Intent]:
    """21:2x strategist decision 3: the sniper's shares, ONE resting exit at FV rounded up to the tick in our favour
    (a YES lot: an offer at FV rounded up; a NO lot: a bid at FV rounded down), never crossing the book. Kept while
    it is at FV or one tick better; re-priced at once when FV moves past it; shrunk at once when it offers more
    than the sniper's shares (it never sells what is not the sniper's)."""
    f = ms.fv.fv
    assert f is not None
    px = ask_price(f) if long_yes else bid_price(f)
    others = ms.others
    best_other = (others.best_bid if long_yes else others.best_ask) if others else None
    if best_other is not None and ((long_yes and px <= best_other + 1e-9) or (not long_yes and px >= best_other - 1e-9)):
        px = round(best_other + TICK, 3) if long_yes else round(best_other - TICK, 3)  # rest, never cross
    if not (0.005 - 1e-9 <= px <= 0.995 + 1e-9):
        return []
    if len(have) == 1 and have[0].yes_price is not None:
        cur, hq = have[0].yes_price, float(have[0].quantity)
        at_fv = (px - 1e-9 <= cur <= px + TICK + 1e-9) if long_yes else (px - TICK - 1e-9 <= cur <= px + 1e-9)
        if at_fv and hq <= eq + 0.5 and hq >= 0.9 * eq:
            return []  # at FV (or a tick better) with about the right size: keep its place
    return [Intent(strategy=NAME + ":exit", market_id=ms.market_id, exchange_id=ms.exchange_id, fv=f,
                   fv_detail=ms.fv.as_dict(), book=book_summary(ms.book), kind="quote", side="ask" if long_yes else "bid",
                   price=px, qty=eq, ttl_s=cfg.catcher.ttl_s, priority=PRIORITY_QUOTE - 1,
                   reason=f"sniper exit: {eq} {'YES' if long_yes else 'NO'} at FV {f:.3f} -> {px:.3f} (free cash low)",
                   cancel_order_ids=[o.order_id for o in have])]


def _reach_exit(ms: MarketState, cfg: Config, pos: float, fit: dict) -> list[Intent] | None:
    """Orders after R1-R4, item 1: ONE resting close for the whole position where the opposite sweeps typically
    reach (the wall fit: buy sweeps lift YES above FV - a YES lot's exit; dumps push it under - a NO lot's exit),
    if that locks at least unwind.reach_min_lock a share over the entry (the position's average cost). None: no
    such level (the lot keeps its current exit). Never crossing the book; every other unwind order here goes (A3)."""
    f = ms.fv.fv
    entry = ms.avg_cost
    if f is None or not entry:
        return None
    long_yes = pos > 0
    fs = fit.get("ask" if long_yes else "bid")
    if not fs or float(fs.get("p") or 0.0) <= 0.0 or fs.get("pts") is None:
        return None
    d = float(fs["pts"])
    px = round(ask_price(f + d / 100) if long_yes else bid_price(f - d / 100), 3)
    others = ms.others
    if others is not None:
        if long_yes and others.best_bid is not None and px <= others.best_bid + 1e-9:
            px = round(others.best_bid + TICK, 3)
        elif not long_yes and others.best_ask is not None and px >= others.best_ask - 1e-9:
            px = round(others.best_ask - TICK, 3)
    if not (0.005 - 1e-9 <= px <= 0.995 + 1e-9):
        return None
    lock = (px - entry) if long_yes else ((1.0 - px) - entry)
    if lock < cfg.unwind.reach_min_lock - 1e-9:
        return None
    q = int(abs(pos))
    mine = [o for o in ms.open_orders if o.open and (m := ms.quote_meta.get(o.order_id)) is not None
            and _own(m.strategy)]
    have = [o for o in mine if ms.quote_meta[o.order_id].strategy == NAME + ":reach"]
    rest = [o for o in mine if o not in have]
    out: list[Intent] = []
    if rest:
        out.append(Intent(strategy=NAME, market_id=ms.market_id, exchange_id=ms.exchange_id, fv=f, kind="cancel",
                          cancel_order_ids=[o.order_id for o in rest], priority=PRIORITY_CANCEL,
                          reason="the reach exit is this position's only close (item 1)"))
    if len(have) == 1 and have[0].yes_price is not None and abs(have[0].yes_price - px) < 1e-9 and abs(have[0].quantity - q) < 1:
        return out
    out.append(Intent(strategy=NAME + ":reach", market_id=ms.market_id, exchange_id=ms.exchange_id, fv=f,
                      fv_detail=ms.fv.as_dict(), book=book_summary(ms.book), kind="quote",
                      side="ask" if long_yes else "bid", price=px, qty=q, ttl_s=cfg.catcher.ttl_s,
                      priority=PRIORITY_QUOTE - 1, cancel_order_ids=[o.order_id for o in have],
                      reason=f"reach exit: {q} {'YES' if long_yes else 'NO'} at {px:.3f} where the opposite sweeps reach "
                             f"({d:g} pts from FV {f:.3f}); locks {lock * 100:.1f} pts over entry {entry:.3f}"))
    return out


def _buyback(ms: MarketState, cfg: Config, pos: float) -> list[Intent]:
    """Four-day orders item 5: the full size a fade opened, closed by ONE resting order at FV or within one tick of
    it - a short YES (an offer filled above a long shot): a bid at FV + 1 tick rounded down (RI R: 0.01); a long YES
    (a bid filled under a favourite): an offer at FV - 1 tick rounded up. Never crossing. Every other unwind order
    on this market goes (A3: resting sells never above the shares held)."""
    f = ms.fv.fv
    assert f is not None
    q = int(abs(pos))
    short = pos < 0
    side = "bid" if short else "ask"
    up = cfg.unwind.buyback_max_pts / 100.0  # 6c: buy the side we are short back at its FV + 0.02 or lower
    px = round(bid_price(f + up) if short else ask_price(f - up), 3)
    others = ms.others
    if others is not None:
        if short and others.best_ask is not None and px >= others.best_ask - 1e-9:
            px = round(others.best_ask - TICK, 3)
        elif not short and others.best_bid is not None and px <= others.best_bid + 1e-9:
            px = round(others.best_bid + TICK, 3)
    mine = [o for o in ms.open_orders if o.open and (m := ms.quote_meta.get(o.order_id)) is not None
            and _own(m.strategy)]
    bb = [o for o in mine if ms.quote_meta[o.order_id].strategy == NAME + ":buyback"]
    rest = [o for o in mine if o not in bb]
    out: list[Intent] = []
    if rest:
        out.append(Intent(strategy=NAME, market_id=ms.market_id, exchange_id=ms.exchange_id, fv=f, kind="cancel",
                          cancel_order_ids=[o.order_id for o in rest], priority=PRIORITY_CANCEL,
                          reason="fade position: its buy-back is the only close (four-day item 5)"))
    if not (0.005 - 1e-9 <= px <= 0.995 + 1e-9):
        return out
    if len(bb) == 1 and bb[0].yes_price is not None and abs(bb[0].yes_price - px) < 1e-9 and abs(bb[0].quantity - q) < 1:
        return out  # resting at the right price and size
    out.append(Intent(strategy=NAME + ":buyback", market_id=ms.market_id, exchange_id=ms.exchange_id, fv=f,
                      fv_detail=ms.fv.as_dict(), book=book_summary(ms.book), kind="quote", side=side, price=px, qty=q,
                      ttl_s=cfg.catcher.ttl_s, priority=PRIORITY_QUOTE - 1, cancel_order_ids=[o.order_id for o in bb],
                      reason=f"fade buy-back: {q} {'NO' if short else 'YES'} closed at {px:.3f} (FV {f:.3f}); a fill "
                             f"nets the pair back into cash"))
    return out


def _cheap_ladder(ms: MarketState, cfg: Config, pos: float, fs: dict) -> list[Intent]:
    """Four-day orders 6b: every cheap-side share we hold offered on a ladder inside the range the sweeps reached
    (C2 logic, the wall fit): at the fitted distance (most), half way to the furthest reach, and near it; YES held:
    offers above FV; NO held: bids under FV (buying YES back sells the NO). Covered: no cash. Never crossing."""
    f = ms.fv.fv
    assert f is not None
    q = int(abs(pos))
    long_yes = pos > 0
    d1 = max(cfg.catcher.wall_floor_pts, float(fs.get("pts") or cfg.catcher.wall_floor_pts))
    dmax = max(d1, float(fs.get("max_reach") or d1))
    ds = [d1]
    if (d1 + dmax) / 2 > d1 + 0.5:
        ds.append((d1 + dmax) / 2)
    if dmax * 0.9 > ds[-1] + 0.5:
        ds.append(dmax * 0.9)
    split = {1: [1.0], 2: [0.6, 0.4], 3: [0.5, 0.3, 0.2]}[len(ds)]
    others = ms.others
    plan: dict[float, int] = {}
    left = q
    for i, (d, w) in enumerate(zip(ds, split)):
        px = round(ask_price(f + d / 100) if long_yes else bid_price(f - d / 100), 3)
        px = min(max(px, 0.005), 0.995)
        if others is not None and ((long_yes and others.best_bid is not None and px <= others.best_bid + 1e-9)
                                   or (not long_yes and others.best_ask is not None and px >= others.best_ask - 1e-9)):
            continue
        n = left if i == len(ds) - 1 else min(left, int(q * w))
        if n >= cfg.risk.min_order_qty:
            plan[px] = plan.get(px, 0) + n
            left -= n
    if left > 0 and plan:  # whatever a skipped level would have carried goes on the last one
        k = max(plan) if long_yes else min(plan)
        plan[k] += left
    mine = [o for o in ms.open_orders if o.open and (m := ms.quote_meta.get(o.order_id)) is not None
            and _own(m.strategy)]
    have = {}
    rest = []
    for o in mine:
        if ms.quote_meta[o.order_id].strategy == NAME + ":cheap" and o.yes_price is not None and round(o.yes_price, 3) in plan \
                and round(o.yes_price, 3) not in have:
            have[round(o.yes_price, 3)] = o
        else:
            rest.append(o)
    out: list[Intent] = []
    side = "ask" if long_yes else "bid"
    for px, n in sorted(plan.items()):
        o = have.get(px)
        if o is not None and abs(o.quantity - n) <= max(1.0, 0.1 * n) and o.quantity <= n + 0.5:
            continue  # resting at the right price and size
        out.append(Intent(strategy=NAME + ":cheap", market_id=ms.market_id, exchange_id=ms.exchange_id, fv=f,
                          fv_detail=ms.fv.as_dict(), book=book_summary(ms.book), kind="quote", side=side, price=px,
                          qty=n, ttl_s=cfg.catcher.ttl_s, priority=PRIORITY_QUOTE - 1,
                          cancel_order_ids=[o.order_id] if o is not None else [],
                          reason=f"cheap-side inventory (6b): {n} of {q} {'YES' if long_yes else 'NO'} offered at "
                                 f"{px:.3f} (FV {f:.3f}), inside the range the sweeps reached"))
    if rest:
        out.insert(0, Intent(strategy=NAME, market_id=ms.market_id, exchange_id=ms.exchange_id, fv=f, kind="cancel",
                             cancel_order_ids=[o.order_id for o in rest], priority=PRIORITY_CANCEL,
                             reason="cheap-side inventory: its covered ladder is the only close (6b)"))
    return out


def _fit_exit(cur: list, qq: int, price_ok, u, min_q: int) -> tuple[list, int, list]:
    """10-05 11:15 orders item 9 (deploy 176): how a part's resting exits meet the size wanted now. cur: its resting
    orders; price_ok(order): its price still stands under the part's own rule. -> (the orders that stay, the size of a
    new order to place - 0: none -, the orders that go). The largest order at a standing price is the exit; it is not
    re-sized while the size wanted is at least its own and exceeds it by less than unwind.exit_resize_shares shares
    and exit_resize_pct of it: that difference goes into a second small order beside it, itself re-sized as the
    difference changes. A larger difference, or a size wanted under the exit's own, re-sizes it as before."""
    valid = sorted((o for o in cur if price_ok(o)), key=lambda o: -o.quantity)
    gone = [o for o in cur if not any(o is v for v in valid)]
    if not valid:
        return [], qq, gone
    main, second = valid[0], (valid[1] if len(valid) > 1 else None)
    gone += valid[2:]
    s_new = qq - main.quantity  # what a second order beside the exit would be
    thr = max(float(u.exit_resize_shares), float(u.exit_resize_pct) / 100.0 * float(main.quantity))
    if s_new < -0.5 or s_new >= thr:
        return [], qq, gone + [main] + ([second] if second is not None else [])
    if second is not None and abs(second.quantity - s_new) < 1:
        return [main, second], 0, gone
    if s_new < min_q:
        return [main], 0, gone + ([second] if second is not None else [])
    return [main], int(s_new), gone + ([second] if second is not None else [])


def _cheap_exit(ms: MarketState, cfg: Config, pos: float, info: dict) -> list[Intent]:
    """Orders after R1-R4 item 3: the cheap-side stock's ONE close for its full size - YES held offered where the
    buy sweeps typically reach, NO held bid for (YES bought back) where the dumps typically reach (Engine.cheap_reach,
    info["flow"]); without such a level, at the wall fit's distance (or the wall floor) from FV. Never under cost +
    catcher.cheap_min_lock a share, never past the FV -/+ global floor (A4), never crossing the book. Covered."""
    f = ms.fv.fv
    assert f is not None
    c = cfg.catcher
    q = int(abs(pos)) - int(float(info.get("touch_young") or 0.0))  # (afternoon item 1: the touch layer offers those)
    long_yes = pos > 0
    if q < max(1, int(cfg.risk.min_order_qty)):  # all of it is the touch layer's young stock: no other close
        mine0 = [o.order_id for o in ms.open_orders if o.open and (m := ms.quote_meta.get(o.order_id)) is not None
                 and _own(m.strategy)]
        return [Intent(strategy=NAME, market_id=ms.market_id, exchange_id=ms.exchange_id, fv=f, kind="cancel",
                       cancel_order_ids=mine0, priority=PRIORITY_CANCEL,
                       reason="the touch layer offers this stock itself (afternoon item 1)")] if mine0 else []
    fl = info.get("flow")
    ar = info.get("at_reach")  # 10-03 evening item 5: the strategist's order - this close rests where the sweeps reach
    if ar is not None:
        px = float(ar)
    elif fl is not None:
        px = fl[1] if long_yes else fl[0]
    else:
        fs = info.get("fit") or {}
        d = max(c.wall_floor_pts, float(fs.get("pts") or c.wall_floor_pts))
        px = ask_price(f + d / 100) if long_yes else bid_price(f - d / 100)
    floor = pts(cfg.unwind.global_floor_pts)
    cost = ms.avg_cost
    # 10-03 night item 3 (catcher.fast_close_at_cost): no FV floor in the fast book - this close (where the sweeps reach,
    # the expensive side's buy-back included) locks at least its cost; a close at a loss comes only from the expected-
    # recovery rule (and the fast exit is at or above cost)
    at_cost = bool(c.fast_close_at_cost)
    lock = c.cheap_min_lock if c.cheap_cost_floor else 0.0
    if long_yes:
        lim = 0.005 if at_cost else ask_price(round(f - floor, 6))
        if cost and (c.cheap_cost_floor or at_cost):  # (10-03 item 3: the 3-hour regime drops the cost + 0.03 floor)
            lim = max(lim, ask_price(round(cost + lock, 6)))
        px = max(px, lim) if (ar is None or at_cost) else px
    else:
        lim = 0.995 if at_cost else bid_price(round(f + floor, 6))
        if cost and (c.cheap_cost_floor or at_cost):
            lim = min(lim, bid_price(round(1.0 - cost - lock, 6)))
        px = min(px, lim) if (ar is None or at_cost) else px  # (item 5: past the FV floor, A4)
    px = round(px, 3)
    others = ms.others
    if others is not None:  # never cross the book (moving away from it only raises what the close locks)
        if long_yes and others.best_bid is not None and px <= others.best_bid + 1e-9:
            px = round(others.best_bid + TICK, 3)
        elif not long_yes and others.best_ask is not None and px >= others.best_ask - 1e-9:
            px = round(others.best_ask - TICK, 3)
    ok = 0.005 - 1e-9 <= px <= 0.995 + 1e-9
    rec = info.get("recover") if (c.cheap_recovery_exits and ar is None) else None  # (item 5: no recovery re-pricing)
    fpart = _fast_exit(ms, q, long_yes, info.get("fast")) if info.get("fast") else None  # 10-03 morning item 3
    if (rec is not None or fpart is not None) and ok:
        return _cheap_exit_recovery(ms, cfg, q, long_yes, px, rec if rec is not None else {"px": px}, fpart)
    mine = [o for o in ms.open_orders if o.open and (m := ms.quote_meta.get(o.order_id)) is not None
            and _own(m.strategy)]
    have = [o for o in mine if ms.quote_meta[o.order_id].strategy == NAME + ":cheap"]
    rest = [o for o in mine if o not in have] + ([] if ok else have)
    out: list[Intent] = []
    if rest:
        out.append(Intent(strategy=NAME, market_id=ms.market_id, exchange_id=ms.exchange_id, fv=f, kind="cancel",
                          cancel_order_ids=[o.order_id for o in rest], priority=PRIORITY_CANCEL,
                          reason="cheap-side stock: its one close is the only close (item 3)"))
    if not ok:
        return out
    if cfg.unwind.exit_resize_shares > 0:
        # 10-05 11:15 orders item 9 (deploy 176): the exit rests through small fills - re-sized only for 500 shares or
        # 5%; a smaller difference goes into a second small order at the price wanted now
        def stands(o) -> bool:
            if o.yes_price is None:
                return False
            if abs(o.yes_price - px) < 1e-9:
                return True
            if not (c.cheap_keep_exits and ar is None):
                return False
            hp_ = o.yes_price  # (before-leaving item 2: the stock already held keeps its exit while it is valid)
            return (hp_ >= lim - 1e-9 and (others is None or others.best_bid is None or hp_ > others.best_bid + 1e-9)) \
                if long_yes else (hp_ <= lim + 1e-9 and (others is None or others.best_ask is None or hp_ < others.best_ask - 1e-9))

        kept, place_q, gone_ = _fit_exit(have, q, stands, cfg.unwind, max(1, int(cfg.risk.min_order_qty)))
        if place_q <= 0:
            if gone_:
                out.append(Intent(strategy=NAME, market_id=ms.market_id, exchange_id=ms.exchange_id, fv=f, kind="cancel",
                                  cancel_order_ids=[o.order_id for o in gone_], priority=PRIORITY_CANCEL,
                                  reason="cheap-side stock: an exit past its size or off its price goes (item 9)"))
            return out
        lock_ = (px - cost) if (cost and long_yes) else ((1.0 - px - cost) if cost else None)
        out.append(Intent(strategy=NAME + ":cheap", market_id=ms.market_id, exchange_id=ms.exchange_id, fv=f,
                          fv_detail=ms.fv.as_dict(), book=book_summary(ms.book), kind="quote",
                          side="ask" if long_yes else "bid", price=px, qty=place_q, ttl_s=cfg.catcher.ttl_s,
                          priority=PRIORITY_QUOTE - 1, cancel_order_ids=[o.order_id for o in gone_],
                          reason=f"cheap-side stock (item 3): {place_q} {'YES' if long_yes else 'NO'} at {px:.3f} where the "
                                 f"{'buy sweeps' if long_yes else 'dumps'} reach (FV {f:.3f})"
                                 + (f"; a second order beside the {sum(o.quantity for o in kept):,.0f} resting (item 9: the exit "
                                    "rests through small fills)" if kept else "")
                                 + (f"; locks {lock_ * 100:.1f} pts over cost {cost:.3f}" if lock_ is not None else "")))
        return out
    if len(have) == 1 and have[0].yes_price is not None and abs(have[0].yes_price - px) < 1e-9 and abs(have[0].quantity - q) < 1:
        return out
    if c.cheap_keep_exits and ar is None and len(have) == 1 and have[0].yes_price is not None and abs(have[0].quantity - q) < 1:
        hp = have[0].yes_price  # before-leaving item 2: the stock already held keeps its exit while it is valid
        valid = (hp >= lim - 1e-9 and (others is None or others.best_bid is None or hp > others.best_bid + 1e-9)) \
            if long_yes else (hp <= lim + 1e-9 and (others is None or others.best_ask is None or hp < others.best_ask - 1e-9))
        if valid:
            return out
    lock = (px - cost) if (cost and long_yes) else ((1.0 - px - cost) if cost else None)
    out.append(Intent(strategy=NAME + ":cheap", market_id=ms.market_id, exchange_id=ms.exchange_id, fv=f,
                      fv_detail=ms.fv.as_dict(), book=book_summary(ms.book), kind="quote",
                      side="ask" if long_yes else "bid", price=px, qty=q, ttl_s=cfg.catcher.ttl_s,
                      priority=PRIORITY_QUOTE - 1, cancel_order_ids=[o.order_id for o in have],
                      reason=f"cheap-side stock (item 3): {q} {'YES' if long_yes else 'NO'} at {px:.3f} where the "
                             f"{'buy sweeps' if long_yes else 'dumps'} reach"
                             f"{' (evening item 5: by order, past the FV floor)' if ar is not None else '' if fl else ' (no reach level: the fit)'} "
                             f"(FV {f:.3f})" + (f"; locks {lock * 100:.1f} pts over cost {cost:.3f}" if lock is not None else "")))
    return out


def _fast_exit(ms: MarketState, q: int, long_yes: bool, fast: dict | None) -> tuple[float, int, str] | None:
    """10-03 morning item 3: the close of the shares bought under FV, one tick inside the best opposite quote (YES
    held: under the best ask; NO held: a YES bid over the best bid), strictly inside the spread (never crossing), when
    that locks >= fast['lock'] over their cost. -> (YES price, shares, why) or None (they keep the reach exit)."""
    o = ms.others
    if not fast or o is None or o.best_bid is None or o.best_ask is None:
        return None
    qq = int(min(q, float(fast.get("q") or 0.0)))
    cost = float(fast.get("cost") or 0.0)
    need = float(fast["lock"]) if fast.get("lock") is not None else 0.02  # (afternoon item 2: 0 = at or above cost)
    if long_yes:
        px = round(o.best_ask - TICK, 3)
        if px <= o.best_bid + 1e-9:
            return None  # a one-tick spread: no price inside it
        locks = px - cost
    else:
        px = round(o.best_bid + TICK, 3)
        if px >= o.best_ask - 1e-9:
            return None
        locks = (1.0 - px) - cost
    if qq < 1 or locks < need - 1e-9 or not (0.005 - 1e-9 <= px <= 0.995 + 1e-9):
        return None
    return px, qq, (f"stock bought under FV (morning item 3): one tick inside the best "
                    f"{'ask' if long_yes else 'bid'} {(o.best_ask if long_yes else o.best_bid):.3f}, locks "
                    f"{locks * 100:.1f} pts over its cost {cost:.3f}")


def _cheap_exit_recovery(ms: MarketState, cfg: Config, q: int, long_yes: bool, px: float, rec: dict,
                         fpart: tuple[float, int, str] | None = None) -> list[Intent]:
    """Post-report orders item 2 (10-02 pm): exits by expected recovery. The shares of lots opened before the
    exit-aware bid rule (rec["q_old"], lot ledger) - or the whole position when its close rested 6+ h without a fill
    (rec["stale"]) - close at rec["px"], the price maximizing p x price + (1 - p) x FV, with no cost floor; old lots under
    'unwind:cheap-old' (their losses stay out of the brake), the rest under 'unwind:cheap' (the rest of a position
    that is not stale keeps its normal close at px). Never crossing the book; one order per part; a resting part
    within a tick of its price and at its size stays."""
    f = ms.fv.fv
    assert f is not None
    rp = round(float(rec["px"]), 3)
    others = ms.others
    if others is not None:  # never cross the book (resting closes, not takes)
        if long_yes and others.best_bid is not None and rp <= others.best_bid + 1e-9:
            rp = round(others.best_bid + TICK, 3)
        elif not long_yes and others.best_ask is not None and rp >= others.best_ask - 1e-9:
            rp = round(others.best_ask - TICK, 3)
    min_q = max(1, int(cfg.risk.min_order_qty))
    # overnight Phase 4: lots bought deep_pts+ under FV and open 6+ h without an exit fill go into the best bid when it
    # is at or above their cost + deep_sell_lock (NO: the best ask at or under 1 - cost - lock) - one level a loop, at
    # most once a minute per market (the position must show the sale before the next)
    deep_take: list[Intent] = []
    q_deep = int(min(q, max(0.0, float(rec.get("q_deep") or 0.0))))
    c_deep = rec.get("c_deep")
    now_r = float(rec.get("now") or 0.0)
    if (q_deep >= min_q and c_deep is not None and others is not None
            and now_r - _DEEP_TAKEN.get(ms.exchange_id, 0.0) >= 60.0):
        lk = float(rec.get("deep_lock") or 0.01)
        top = (others.bids[0] if others.bids else None) if long_yes else (others.asks[0] if others.asks else None)
        if top is not None and top.quantity > 0 and (
                (top.price >= float(c_deep) + lk - 1e-9) if long_yes else (top.price <= 1.0 - float(c_deep) - lk + 1e-9)):
            tq = int(min(q_deep, top.quantity))
            if tq >= min_q:
                deep_take.append(Intent(
                    strategy=NAME + ":cheap-deep", market_id=ms.market_id, exchange_id=ms.exchange_id, fv=f,
                    fv_detail=ms.fv.as_dict(), book=book_summary(ms.book), kind="take", side="ask" if long_yes else "bid",
                    price=round(top.price, 3), qty=tq, ttl_s=cfg.taker.ioc_ttl_s, priority=PRIORITY_TAKE,
                    reason=f"deep stock 6 h without an exit fill (Phase 4): {tq} {'YES' if long_yes else 'NO'} bought "
                           f"5+ pts under FV at {float(c_deep):.3f} sold into the best {'bid' if long_yes else 'ask'} "
                           f"{top.price:.3f} (cost + {lk:.2f} or better; FV {f:.3f})"))
                _DEEP_TAKEN[ms.exchange_id] = now_r
                q -= tq
    parts: list[tuple[str, float, int, str]] = []
    if fpart is not None and int(min(q, fpart[1])) >= min_q:  # 10-03 morning item 3: the under-FV shares, fast
        fq = int(min(q, fpart[1]))
        parts.append((NAME + ":cheap-fast", fpart[0], fq, fpart[2]))
        q -= fq
    q_old = int(min(q, max(0.0, float(rec.get("q_old") or 0.0))))
    noexit = bool(rec.get("noexit"))  # 10-03 morning item 4: no exit expected - its close rests at FV
    if q_old >= min_q:
        parts.append((NAME + ":cheap-old", rp, q_old, "no exit expected: rests at FV (morning item 4)" if noexit
                      else "lots bought before the exit-aware bid rule"))
    left = q - (q_old if q_old >= min_q else 0)
    sold = deep_take[0].qty if deep_take else 0  # (the deep lots are aged lots: what was sold leaves the aged part)
    q_aged = int(min(left, max(0.0, float(rec.get("q_aged") or 0.0) - sold)))
    if q_aged >= min_q:  # 10-03 item 3: lots 3 h old - their close by expected recovery, re-priced every 3 h
        parts.append((NAME + ":cheap-rec", rp, q_aged, "no exit expected: rests at FV (morning item 4)" if noexit else
                      f"lots {float(rec.get('hold_s') or 10800.0) / 3600:g} h old without a fill"))
        left -= q_aged
    if left >= min_q:
        if rec.get("stale"):
            parts.append((NAME + ":cheap", rp, left, "its close rested 6+ h without a fill"))
        else:
            parts.append((NAME + ":cheap", round(px, 3), left, ""))
    mine = [o for o in ms.open_orders if o.open and (m := ms.quote_meta.get(o.order_id)) is not None
            and _own(m.strategy)]
    out: list[Intent] = []
    used: set[str] = set()
    for strat, ppx, qq, why in parts:
        cur = [o for o in mine if ms.quote_meta[o.order_id].strategy == strat and o.order_id not in used]
        fast = strat == NAME + ":cheap-fast"  # (re-priced every loop: its exact price, no hold)
        keep = next((o for o in cur if o.yes_price is not None and abs(o.yes_price - ppx) < (1e-9 if fast else TICK + 1e-9)
                     and abs(o.quantity - qq) < 1), None)
        hold = 0.0 if (fast or noexit) else float(rec.get("hold_s") or 0.0)  # (item 4: at FV, follows it)
        if keep is None and hold > 0 and why:  # 10-03 item 3: a recovery price holds 3 h unless it turned past FV
            for o in cur:
                t = parse_iso(o.created_at) if o.created_at else None
                fresh = t is not None and float(rec.get("now") or 0.0) - t.timestamp() < hold
                fair = o.yes_price is not None and ((o.yes_price >= f - 1e-9) if long_yes else (o.yes_price <= f + 1e-9))
                clear = others is None or o.yes_price is None or (
                    (others.best_bid is None or o.yes_price > others.best_bid + 1e-9) if long_yes
                    else (others.best_ask is None or o.yes_price < others.best_ask - 1e-9))
                if fresh and fair and clear and abs(o.quantity - qq) < 1:
                    keep = o
                    break
        second_txt = ""
        if cfg.unwind.exit_resize_shares > 0 and not fast and keep is None:
            # 10-05 11:15 orders item 9 (deploy 176): a part's exit rests through small fills - re-sized only for 500
            # shares or 5%; a smaller difference goes into a second small order of the part, at its price now
            def stands(o, ppx=ppx, why=why, hold=hold) -> bool:
                if o.yes_price is None:
                    return False
                if abs(o.yes_price - ppx) < TICK + 1e-9:
                    return True
                if not (hold > 0 and why):
                    return False
                t_ = parse_iso(o.created_at) if o.created_at else None
                fresh_ = t_ is not None and float(rec.get("now") or 0.0) - t_.timestamp() < hold
                fair_ = (o.yes_price >= f - 1e-9) if long_yes else (o.yes_price <= f + 1e-9)
                clear_ = others is None or ((others.best_bid is None or o.yes_price > others.best_bid + 1e-9) if long_yes
                                            else (others.best_ask is None or o.yes_price < others.best_ask - 1e-9))
                return fresh_ and fair_ and clear_

            kept, place_q, gone_ = _fit_exit(cur, qq, stands, cfg.unwind, min_q)
            used.update(o.order_id for o in kept)
            if place_q <= 0:
                continue  # (what goes is not in `used`: the cancel below takes it)
            if kept:
                cur = gone_
                qq = place_q
                second_txt = f"; a second order beside the {sum(o.quantity for o in kept):,.0f} resting (item 9)"
        if keep is not None:
            used.add(keep.order_id)
            continue
        if not (0.005 - 1e-9 <= ppx <= 0.995 + 1e-9):
            continue
        rep = [o.order_id for o in cur]
        used.update(rep)
        rec_txt = (f"{qq} {'YES' if long_yes else 'NO'} at {ppx:.3f} (FV {f:.3f}): {why}" if (fast or (noexit and why)) else
                   f"expected recovery (post-report item 2, {why}): {qq} {'YES' if long_yes else 'NO'} at {ppx:.3f} "
                   f"(FV {f:.3f}), reached after {float(rec.get('p') or 0):.0%} of past "
                   f"{'dumps' if long_yes else 'buy sweeps'}; no cost floor" if why else
                   f"cheap-side stock (item 3): {qq} {'YES' if long_yes else 'NO'} at {ppx:.3f} (FV {f:.3f}); the old "
                   f"lots' part closes by expected recovery")
        out.append(Intent(strategy=strat, market_id=ms.market_id, exchange_id=ms.exchange_id, fv=f,
                          fv_detail=ms.fv.as_dict(), book=book_summary(ms.book), kind="quote",
                          side="ask" if long_yes else "bid", price=ppx, qty=qq, ttl_s=cfg.catcher.ttl_s,
                          priority=PRIORITY_QUOTE - 1, cancel_order_ids=rep, reason=rec_txt + second_txt))
    cancel = [o.order_id for o in mine if o.order_id not in used]
    if cancel:
        out.insert(0, Intent(strategy=NAME, market_id=ms.market_id, exchange_id=ms.exchange_id, fv=f, kind="cancel",
                             cancel_order_ids=cancel, priority=PRIORITY_CANCEL,
                             reason="cheap-side stock: its closes by expected recovery are the only closes (item 2)"))
    return deep_take + out


_DEEP_TAKEN: dict[str, float] = {}  # exchange id -> when its last Phase 4 deep sale went out (one a minute)
def _cheap_side(ms: MarketState, cfg: Config) -> str | None:
    from .catcher import cheap_side

    return cheap_side(ms, cfg)


_AGED_PLACED: dict[str, float] = {}  # exchange id -> when its aged offer was last (re)emitted (re-price throttle)
