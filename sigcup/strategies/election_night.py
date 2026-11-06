"""Election night (mode switch: trading.mode = "election_night").

What changes in that mode
* Kalshi is polled every 5 s (the poller reads the mode) and remains capped at 1 req/s.
* Maker is off and every resting quote is cancelled (maker.generate handles that).
* Taker uses t = 1.5 pts and a 15% per-market cap (taker.threshold / risk caps).
* The executor enforces election_night.max_orders_per_min.
* Race-called detector (this module): a Kalshi market is "called" when its mid crosses
  called_hi (0.95) or called_lo (0.05) and stays there for called_confirm_polls polls. A
  market that was already outside the band when the night started counts once it
  reaches the snap level (0.99 / 0.01), which is what a call looks like for a safe seat.
  Called markets get FV = max(Kalshi mid, 0.99) (or min(mid, 0.01)) and a sweep of every
  stale order on the tournament book up to sweep_limit_hi / down to sweep_limit_lo.
* The prize is SIG's own resting quote, which follows Kalshi only about a minute later (overnight
  watcher, 10-01). The taker sweeps through the deepest SIG-size level (maker.sig_min_size),
  and takes use the per-minute order cap in order of edge x size, so SIG's levels go first.

STATUS: designed and unit-tested on synthetic polls; not yet exercised against a live
night (see REPORT_10-01.md). Full rehearsal planned before Nov 3.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from ..config import Config, ElectionNightCfg
from ..db import Store
from ..fv import FairValue
from ..kalshi.reader import KQuote
from ..risk import RiskManager
from .base import PRIORITY_TAKE, Intent, MarketState, book_summary

NAME = "election_night"


@dataclass
class CallState:
    ticker: str
    called: str | None = None  # 'yes' | 'no' | None (Kalshi YES space)
    inside_seen: bool = False
    consec_hi: int = 0
    consec_lo: int = 0
    last_ts: float | None = None
    last_mid: float | None = None
    confirmed_at: float | None = None


class CallDetector:
    def __init__(self, cfg: ElectionNightCfg, store: Store | None = None):
        self.cfg = cfg
        self.store = store
        self.state: dict[str, CallState] = {}
        if store is not None:
            for r in store.query("SELECT * FROM race_calls"):
                self.state[r["kalshi_ticker"]] = CallState(
                    r["kalshi_ticker"], r["called"], True, 0, 0, None, r["last_mid"], r["confirmed_at"]
                )

    def update(self, q: KQuote) -> str | None:
        st = self.state.setdefault(q.ticker, CallState(q.ticker))
        if st.last_ts is not None and q.ts <= st.last_ts:
            return st.called  # same poll, no new information
        st.last_ts = q.ts
        mid = q.mid
        if q.result in ("yes", "no"):
            st.called = q.result
            self._save(st)
            return st.called
        if mid is None:
            return st.called
        st.last_mid = mid
        c = self.cfg
        if c.called_lo < mid < c.called_hi:
            st.inside_seen = True
            st.consec_hi = st.consec_lo = 0
            if st.called is not None:  # Kalshi walked it back: un-call
                st.called = None
                st.confirmed_at = None
                self._save(st)
            return None
        if mid >= c.called_hi:
            st.consec_hi += 1
            st.consec_lo = 0
            if st.consec_hi >= c.called_confirm_polls and (st.inside_seen or mid >= c.snap_hi) and st.called != "yes":
                st.called, st.confirmed_at = "yes", time.time()
                self._save(st)
        else:
            st.consec_lo += 1
            st.consec_hi = 0
            if st.consec_lo >= c.called_confirm_polls and (st.inside_seen or mid <= c.snap_lo) and st.called != "no":
                st.called, st.confirmed_at = "no", time.time()
                self._save(st)
        return st.called

    def _save(self, st: CallState) -> None:
        if self.store is None:
            return
        self.store.execute(
            "INSERT OR REPLACE INTO race_calls(kalshi_ticker,called,first_seen,confirmed_at,consecutive,last_mid)"
            " VALUES(?,?,?,?,?,?)",
            (st.ticker, st.called, time.time(), st.confirmed_at, max(st.consec_hi, st.consec_lo), st.last_mid),
        )


def called_fv(fv: FairValue, called_yes_kalshi: str, cfg: ElectionNightCfg) -> FairValue:
    """FV for a called market, in the tournament market's YES space (flip-aware)."""
    yes = (called_yes_kalshi == "yes") != fv.side_flip
    base = fv.fv
    if yes:
        v = max(cfg.called_fv_hi, base if base is not None else 0.0)
    else:
        v = min(cfg.called_fv_lo, base if base is not None else 1.0)
    out = FairValue(**{**fv.__dict__, "flags": list(fv.flags)})
    out.fv, out.confidence, out.source, out.stale = v, "high", "called", False
    out.flags.append(f"called_{'yes' if yes else 'no'}")
    return out


def generate(ms: MarketState, cfg: Config, risk: RiskManager, bankroll: float) -> list[Intent]:
    """Sweep stale orders in a called market."""
    if not cfg.is_election_night or ms.fv.source != "called" or ms.status != "open" or ms.others is None:
        return []
    en = cfg.election_night
    fv = ms.fv.fv
    assert fv is not None
    book = ms.others
    out: list[Intent] = []
    base = dict(strategy=NAME, market_id=ms.market_id, exchange_id=ms.exchange_id, fv=fv, fv_detail=ms.fv.as_dict(),
                book=book_summary(ms.book), ttl_s=cfg.taker.ioc_ttl_s, priority=PRIORITY_TAKE)
    if fv >= 0.5:
        levels = [lv for lv in book.asks_at_or_below(min(en.sweep_limit_hi, fv - 0.005)) if lv.quantity > 0]
        if levels:
            depth = sum(lv.quantity for lv in levels)
            sz = risk.size(ms, "bid", levels[-1].price, fv, bankroll, depth_qty=depth, cap_pct=en.size_cap_pct)
            if sz.qty > 0:
                sig, note = _sig(levels, cfg)
                out.append(Intent(kind="take", side="bid", price=levels[-1].price, qty=sz.qty, sizing={**sz.as_dict(), **sig},
                                  reason=f"race called YES: sweep {len(levels)} offer lvls <= {levels[-1].price:.3f}{note}",
                                  **base))
    else:
        levels = [lv for lv in book.bids_at_or_above(max(en.sweep_limit_lo, fv + 0.005)) if lv.quantity > 0]
        if levels:
            depth = sum(lv.quantity for lv in levels)
            sz = risk.size(ms, "ask", levels[-1].price, fv, bankroll, depth_qty=depth, cap_pct=en.size_cap_pct)
            if sz.qty > 0:
                sig, note = _sig(levels, cfg)
                out.append(Intent(kind="take", side="ask", price=levels[-1].price, qty=sz.qty, sizing={**sz.as_dict(), **sig},
                                  reason=f"race called NO: sweep {len(levels)} bid lvls >= {levels[-1].price:.3f}{note}",
                                  **base))
    return out


def _sig(levels: list, cfg: Config) -> tuple[dict, str]:
    """The SIG-size levels a sweep reaches (maker.sig_min_size or more), for the intent log."""
    big = [[lv.price, lv.quantity] for lv in levels if lv.quantity >= cfg.maker.sig_min_size]
    if not big:
        return {}, ""
    return {"sig_levels": big}, f" incl SIG-size {sum(q for _, q in big):.0f} sh"
