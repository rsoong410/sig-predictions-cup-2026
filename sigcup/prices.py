"""Price-grid helpers. Tournament prices are probabilities on a 0.005 grid in [0.005, 0.995]."""

from __future__ import annotations

import math

TICK = 0.005
MIN_PRICE = 0.005
MAX_PRICE = 0.995
PT = 0.01  # one "point"


def pts(x: float) -> float:
    """Points -> price units (3 pts -> 0.03)."""
    return x * PT


def _ticks(p: float) -> float:
    return round(p / TICK, 9)


def floor_tick(p: float) -> float:
    return round(math.floor(_ticks(p)) * TICK, 3)


def ceil_tick(p: float) -> float:
    return round(math.ceil(_ticks(p)) * TICK, 3)


def round_tick(p: float) -> float:
    return round(round(p / TICK) * TICK, 3)


def clamp_price(p: float) -> float:
    return min(MAX_PRICE, max(MIN_PRICE, p))


def bid_price(p: float) -> float:
    """A price we are willing to pay: round DOWN to the grid (never pay more than intended)."""
    return clamp_price(floor_tick(p))


def ask_price(p: float) -> float:
    """A price we are willing to sell at: round UP to the grid (never sell cheaper than intended)."""
    return clamp_price(ceil_tick(p))


def on_grid(p: float) -> bool:
    return MIN_PRICE - 1e-9 <= p <= MAX_PRICE + 1e-9 and abs(_ticks(p) - round(_ticks(p))) < 1e-6
