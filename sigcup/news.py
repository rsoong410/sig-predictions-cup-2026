"""10-03 night orders item 6: go toward Kalshi moves (replaces the 30-minute Kalshi pause), on a path the election-night
prototype (branch election-night-proto, sigcup/results) can reuse. A price event is a market's new price from outside the
platform - here a Kalshi move; on election night a race call (results.consolidate.action: FV pinned at 0.99, a sweep to
0.97) - and these pure functions say what we do about one, over a market's book and our orders:

  detect(series, now, ...)      -> PriceEvent | None: Kalshi's price (its mid) moved move+ within window_s and held hold_s
                                   (the lowest price of the hold window still move+ over the lowest of the hour before it;
                                   a fall mirrored), Kalshi's own spread <= spread_max through the hold.
  wrong_side(orders, ev, gap)   -> our orders to cancel: after a rise our YES offers under price - gap, after a fall our YES
                                   bids over price + gap (a NO order is a YES order mirrored); the other side stays.
  guard_ok(side, px, ev, gap)   -> may a new order of ours rest there while the event is in force.
  takes(levels, ev, edge, cash) -> (YES price limit, shares, cash): the others' resting orders edge+ better than the new
                                   price on the side of the move (YES offers at or under price - edge after a rise; YES
                                   bids at or over price + edge after a fall), walked best first within the cash.
  exit_price(long_yes, price)   -> the close of the stock the takes bought: YES held at price - off; NO held (YES bought
                                   back) at price + off.

The engine (Engine.news) keeps the events in force (kv 'news'), applies the caps and the tripwire, books the takes' own
stock from their fills and closes it; tools/news_replay.py runs the same functions over the logs since launch.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .prices import TICK, ask_price, bid_price


@dataclass
class PriceEvent:
    market_id: str
    exchange_id: str
    race: str
    direction: int  # +1 the price rose, -1 it fell
    price: float  # the new price (YES), at the trigger
    ref: float  # the hour's extreme it moved from
    at: float  # when it had held its hold
    spread: float | None = None
    source: str = "kalshi"  # "kalshi" now; "call" on election night
    extra: dict = field(default_factory=dict)

    @property
    def move(self) -> float:
        return self.price - self.ref


def _values(series: list[tuple[float, float, float | None]], t0: float, t1: float) -> list[tuple[float, float, float | None]]:
    """The values in force over (t0, t1]: the last one at or before t0, and every one after it up to t1 (a step function:
    each value holds until the next)."""
    before = [x for x in series if x[0] <= t0]
    inside = [x for x in series if t0 < x[0] <= t1]
    return ([before[-1]] if before else []) + inside


def detect(series: list[tuple[float, float, float | None]], now: float, *, move: float = 0.03, hold_s: float = 300.0,
           window_s: float = 3600.0, spread_max: float = 0.03, market_id: str = "", exchange_id: str = "",
           race: str = "") -> PriceEvent | None:
    """series: (ts, mid, spread) of one market's Kalshi price, in time order, each in force until the next. A rise: the
    lowest price in force over the last hold_s is move+ over the lowest in force over the window_s before that; a fall
    mirrored; Kalshi's spread <= spread_max all through the hold (unknown spread: no event)."""
    hold = _values(series, now - hold_s, now)
    ref = _values(series, now - hold_s - window_s, now - hold_s)
    if not hold or not ref:
        return None
    if any(s is None or s > spread_max + 1e-9 for _, _, s in hold):
        return None
    lo_h, hi_h = min(x[1] for x in hold), max(x[1] for x in hold)
    lo_r, hi_r = min(x[1] for x in ref), max(x[1] for x in ref)
    up, down = lo_h - lo_r, hi_r - hi_h
    last = hold[-1]
    if up >= move - 1e-9 and up >= down:
        return PriceEvent(market_id, exchange_id, race, +1, float(last[1]), float(lo_r), now, last[2])
    if down >= move - 1e-9:
        return PriceEvent(market_id, exchange_id, race, -1, float(last[1]), float(hi_r), now, last[2])
    return None


def wrong_side(orders, direction: int, price: float, gap: float = 0.02) -> list:
    """Our orders on the wrong side of a move (objects with yes_price, is_yes_bid): after a rise our YES offers under
    price - gap (we would sell under the new price), after a fall our YES bids over price + gap."""
    out = []
    for o in orders:
        px = getattr(o, "yes_price", None)
        if px is None:
            continue
        if direction > 0 and not o.is_yes_bid and px < price - gap - 1e-9:
            out.append(o)
        elif direction < 0 and o.is_yes_bid and px > price + gap + 1e-9:
            out.append(o)
    return out


def guard_ok(side: str, px: float, direction: int, price: float, gap: float = 0.02) -> bool:
    """May a new order of ours rest at px (YES side 'bid'/'ask') while a move to `price` is in force."""
    if direction > 0 and side == "ask":
        return px >= price - gap - 1e-9
    if direction < 0 and side == "bid":
        return px <= price + gap + 1e-9
    return True


def takes(levels, direction: int, price: float, edge: float = 0.04, cash: float = float("inf"),
          min_q: int = 1) -> tuple[float, int, float] | None:
    """The others' resting orders edge+ better than the new price on the side of the move, best first, within `cash`
    (the cash a share takes: the YES price bought after a rise; 1 - the YES price sold after a fall). levels: the others'
    YES offers (a rise) or YES bids (a fall), best first, each with price and quantity. -> (YES limit, shares, cash)."""
    q, spent, lim = 0, 0.0, None
    for lv in levels:
        px = float(lv.price)
        if (direction > 0 and px > price - edge + 1e-9) or (direction < 0 and px < price + edge - 1e-9):
            break
        cps = px if direction > 0 else 1.0 - px
        n = int(min(float(lv.quantity), max(0.0, cash - spent) / max(cps, 0.005)) + 1e-6)
        if n <= 0:
            break
        q += n
        spent += n * cps
        lim = px
    if lim is None or q < max(1, min_q):
        return None
    return round(lim, 3), q, spent


def exit_price(long_yes: bool, price: float, off: float = 0.01) -> float:
    """The resting close of the takes' stock: YES held offered at price - off; NO held, YES bid at price + off (on the
    grid, inside 0.005-0.995)."""
    px = ask_price(round(price - off, 6)) if long_yes else bid_price(round(price + off, 6))
    return round(min(0.995, max(0.005, px)), 3)


def converged(mid: float | None, price: float, within: float = 0.01) -> bool:
    """The platform's mid within `within` of the new price."""
    return mid is not None and abs(mid - price) <= within + 1e-9


__all__ = ["PriceEvent", "detect", "wrong_side", "guard_ok", "takes", "exit_price", "converged", "TICK"]
