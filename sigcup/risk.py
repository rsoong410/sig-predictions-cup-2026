"""Sizing and risk: bankroll, per-market caps, quarter Kelly, daily-loss pause, kill switch.

Definitions
* Bankroll = cash + positions marked at FV (YES at fv, NO at 1 - fv).
* Exposure of a market = capital at risk = cost of the shares held (worst-case loss),
  plus what our resting orders on the same side would add if filled.
* Per-market cap = cap_pct x bankroll of exposure (5% normally, 15% on election night).
* Kelly for a share costing c that pays 1 with probability w: f* = (w - c) / (1 - c);
  we stake kelly_fraction x f* x bankroll (quarter Kelly by default), bounded by the cap.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import Config
from .db import Store
from .strategies.base import MarketState
from .timeutil import day_key


def share_cost(side: str, yes_price: float) -> float:
    """Cash per share: a bid buys YES at p; an ask is a NO buy at 1 - p."""
    return yes_price if side == "bid" else 1.0 - yes_price


def win_prob(side: str, fv: float) -> float:
    return fv if side == "bid" else 1.0 - fv


def kelly_fraction_full(side: str, yes_price: float, fv: float) -> float:
    c = share_cost(side, yes_price)
    w = win_prob(side, fv)
    if c <= 0 or c >= 1:
        return 0.0
    return max(0.0, (w - c) / (1.0 - c))


def position_exposure(position: float, avg_cost: float | None, fv: float | None) -> float:
    """Capital at risk in the current position (side-relative cost basis)."""
    if position == 0:
        return 0.0
    if avg_cost is not None and avg_cost > 0:
        return abs(position) * avg_cost
    if fv is None:
        return abs(position) * 0.5
    return abs(position) * (fv if position > 0 else 1.0 - fv)


def mark_value(position: float, fv: float) -> float:
    return position * fv if position >= 0 else (-position) * (1.0 - fv)


@dataclass
class SizeDecision:
    qty: int
    kelly_qty: int
    cap_qty: int
    depth_qty: int | None
    reducing_qty: int
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "qty": self.qty,
            "kelly_qty": self.kelly_qty,
            "cap_qty": self.cap_qty,
            "depth_qty": self.depth_qty,
            "reducing_qty": self.reducing_qty,
            "notes": self.notes,
        }


class RiskManager:
    def __init__(self, cfg: Config, store: Store | None = None, *, root: Path | None = None):
        self.cfg = cfg
        self.store = store
        self.root = root

    # ------------------------------------------------------------------ kill switch
    def stop_path(self) -> Path:
        p = Path(self.cfg.risk.stop_file)
        if p.is_absolute():
            return p
        return (self.root or self.cfg.path(".")) / p

    def stop_requested(self) -> bool:
        return self.stop_path().exists()

    # ------------------------------------------------------------------ caps / sizing
    def cap_pct(self) -> float:
        return self.cfg.election_night.size_cap_pct if self.cfg.is_election_night else self.cfg.risk.market_cap_pct

    def market_cap(self, bankroll: float) -> float:
        return max(0.0, bankroll) * self.cap_pct() / 100.0

    def resting_exposure(self, ms: MarketState, side: str, exclude_ids: set[str] | frozenset[str] = frozenset()) -> float:
        """Cost of our resting orders on a side (any origin: maker, manual, orphans), minus `exclude_ids`."""
        tot = 0.0
        for o in ms.own_quotes(side):
            if o.yes_price is not None and o.order_id not in exclude_ids:
                tot += o.quantity * share_cost(side, o.yes_price)
        return tot

    def size(
        self,
        ms: MarketState,
        side: str,
        price: float,
        fv: float,
        bankroll: float,
        *,
        depth_qty: float | None = None,
        cap_pct: float | None = None,
        use_kelly: bool = True,
        exclude_ids: set[str] | frozenset[str] = frozenset(),
    ) -> SizeDecision:
        """exclude_ids: resting orders that this order replaces (they stop counting against the cap)."""
        notes: list[str] = []
        cost = share_cost(side, price)
        if cost <= 0 or cost >= 1:
            return SizeDecision(0, 0, 0, None, 0, ["price out of range"])
        # Shares that only reduce the current position need no new capital.
        pos = ms.position
        reducing = 0
        if side == "bid" and pos < 0:
            reducing = int(-pos)
        elif side == "ask" and pos > 0:
            reducing = int(pos)
        cap = (max(0.0, bankroll) * cap_pct / 100.0) if cap_pct is not None else self.market_cap(bankroll)
        same_dir_exposure = 0.0
        if (side == "bid" and pos > 0) or (side == "ask" and pos < 0):
            same_dir_exposure = position_exposure(pos, ms.avg_cost, ms.fv.fv)
        same_dir_exposure += self.resting_exposure(ms, side, exclude_ids)
        room = max(0.0, cap - same_dir_exposure)
        cap_qty = reducing + int(math.floor(room / cost + 1e-9))
        if use_kelly:
            f = kelly_fraction_full(side, price, fv)
            stake = self.cfg.risk.kelly_fraction * f * max(0.0, bankroll)
            kelly_qty = reducing + int(math.floor(stake / cost + 1e-9))
            if f <= 0:
                notes.append("no edge vs FV")
        else:
            kelly_qty = cap_qty
        qty = min(cap_qty, kelly_qty, self.cfg.risk.max_order_qty)
        if depth_qty is not None:
            qty = min(qty, int(depth_qty))
        if qty < self.cfg.risk.min_order_qty:
            qty = 0
        if cap_qty <= reducing and reducing == 0:
            notes.append("market cap reached")
        return SizeDecision(int(qty), int(kelly_qty), int(cap_qty), None if depth_qty is None else int(depth_qty), reducing, notes)

    # ------------------------------------------------------------------ daily loss
    def daily_status(self, bankroll: float | None, now: float | None = None, mode: str = "paper") -> tuple[bool, str]:
        """Record the start-of-day bankroll; pause if today's loss exceeds the limit."""
        if self.store is None:
            return False, ""
        now = time.time() if now is None else now
        day = day_key(now, self.cfg.risk.day_boundary_tz)
        key = f"{day}:{mode}"
        row = self.store.one("SELECT * FROM daily WHERE day=?", (key,))
        if bankroll is None:  # no consistent reading: report the current pause state only
            return (bool(row["paused"]), row["pause_reason"] or "paused") if row is not None and row["paused"] else (False, "")
        if row is None:
            self.store.execute(
                "INSERT INTO daily(day,mode,start_bankroll,start_ts,paused,pause_reason) VALUES(?,?,?,?,0,NULL)",
                (key, mode, bankroll, now),
            )
            return False, ""
        if row["paused"]:
            return True, row["pause_reason"] or "paused"
        start = row["start_bankroll"] or bankroll  # the day's opening bankroll at FV (its first reading)
        limit = start * self.cfg.risk.max_daily_loss_pct / 100.0
        kv = f"daily_breach:{key}"
        if start - bankroll > limit:
            first = self.store.one("SELECT value FROM kv WHERE key=?", (kv,))
            t0 = float(first["value"]) if first and first["value"] else None
            if t0 is None or now - t0 > 600:
                # the first breached reading: confirmed only by another one >= confirm_s later (a reading taken
                # mid-trade can have the cash after a fill and the positions before it)
                self.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES(?,?,?)", (kv, str(now), now))
                self.store.log("WARN", "daily loss limit breached on one reading; confirming", loss=round(start - bankroll),
                               limit=round(limit))
                return False, ""
            if now - t0 < self.cfg.risk.daily_loss_confirm_s:
                return False, ""
            reason = f"daily loss {start - bankroll:,.0f} > limit {limit:,.0f} (start {start:,.0f}), confirmed"
            self.store.execute("UPDATE daily SET paused=1, pause_reason=? WHERE day=?", (reason, key))
            self.store.log("WARN", "daily loss limit hit; pausing new orders", reason=reason)
            return True, reason
        self.store.execute("DELETE FROM kv WHERE key=?", (kv,))  # back under the limit: no pending breach
        return False, ""

    def pause_today(self, reason: str, now: float | None = None, mode: str = "live") -> None:
        """Pause new orders for the rest of the day (the engine and sniper then cancel and halt)."""
        if self.store is None:
            return
        now = time.time() if now is None else now
        key = f"{day_key(now, self.cfg.risk.day_boundary_tz)}:{mode}"
        if self.store.one("SELECT day FROM daily WHERE day=?", (key,)) is None:
            self.store.execute("INSERT INTO daily(day,mode,start_bankroll,start_ts,paused,pause_reason) VALUES(?,?,?,?,1,?)",
                               (key, mode, None, now, reason))
        else:
            self.store.execute("UPDATE daily SET paused=1, pause_reason=? WHERE day=?", (reason, key))
        self.store.log("WARN", "paused for the day", reason=reason)

    def resume_today(self, now: float | None = None) -> None:
        if self.store is None:
            return
        day = day_key(time.time() if now is None else now, self.cfg.risk.day_boundary_tz)
        self.store.execute("UPDATE daily SET paused=0, pause_reason=NULL WHERE day LIKE ?", (f"{day}:%",))
