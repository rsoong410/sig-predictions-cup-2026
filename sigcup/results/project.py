"""Election-night prototype (Phase 7, branch only): our own call from official returns (RESULTS_FEED.md 3.3, "L1").

District level only in this prototype (the design's county-part model is missing): the votes still to count are
expected_total - counted; their two-party D share is the share counted so far shifted by a vote-type prior (delta),
with sd sigma; the expected total itself is uncertain (sd total_sd x the remaining votes). The final margin is then
normal, and P(the leader holds) is closed-form. A call needs all the gates: P >= p_min, >= min_counted of the expected
vote counted, a two-party margin >= max(1 pt, 3 x the sd of the final margin), and the Kalshi sanity check, which
the consolidator applies.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from .enr import ResultObs


@dataclass
class ProjCfg:
    sigma: float = 0.06  # sd of the remaining vote's two-party D share
    delta: float = 0.0  # vote-type shift of the remaining vote's D share (e.g. -0.03: election day leans R)
    total_sd: float = 0.15  # sd of the remaining vote count, as a share of it
    p_min: float = 0.995  # (10-04 morning item 6: our own call at 99.5%; was 0.999)
    min_counted: float = 0.60
    min_margin_pts: float = 1.0


@dataclass
class Projection:
    race_key: str
    leader: str | None
    p_hold: float
    counted_share: float
    margin_pts: float
    sd_pts: float
    call: bool
    why: str


def _phi(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def project(o: ResultObs, expected_total: float | None, cfg: ProjCfg | None = None) -> Projection:
    cfg = cfg or ProjCfg()
    two = o.d + o.r
    counted = o.counted
    if two <= 0:
        return Projection(o.race_key, None, 0.5, 0.0, 0.0, 0.0, False, "no votes")
    exp = expected_total if expected_total else (counted / o.reporting if o.reporting else None)
    if not exp or exp <= 0:
        return Projection(o.race_key, o.leader, 0.5, 0.0, 0.0, 0.0, False, "no expected total")
    share = min(1.0, counted / exp)
    rem = max(0.0, exp - counted) * (two / max(counted, 1.0))  # the two-party part of what is left
    s_obs = o.d / two
    mu = min(1.0, max(0.0, s_obs + cfg.delta))
    m_now = o.d - o.r
    m_mean = m_now + rem * (2.0 * mu - 1.0)
    var = (2.0 * rem * cfg.sigma) ** 2 + ((2.0 * mu - 1.0) * cfg.total_sd * rem) ** 2
    sd = math.sqrt(var)
    lead = "D" if m_mean > 0 else ("R" if m_mean < 0 else None)
    p = 1.0 if sd == 0 else _phi(abs(m_mean) / sd)
    final = two + rem
    margin_pts = 100.0 * abs(m_mean) / final
    sd_pts = 100.0 * sd / final
    gates = [(p >= cfg.p_min, f"P {p:.4f} < {cfg.p_min}"),
             (share >= cfg.min_counted, f"{share:.0%} counted < {cfg.min_counted:.0%}"),
             (margin_pts >= max(cfg.min_margin_pts, 3.0 * sd_pts), f"margin {margin_pts:.1f} pts < max(1, 3 x {sd_pts:.1f})"),
             (lead is not None and lead == o.leader, "the projected leader is not the leader now")]
    failed = [why for ok, why in gates if not ok]
    return Projection(o.race_key, lead, p, share, margin_pts, sd_pts, not failed,
                      "all gates pass" if not failed else "; ".join(failed))
