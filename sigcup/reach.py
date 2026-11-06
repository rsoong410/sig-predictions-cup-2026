"""10-05 22:2x orders item A12: a market's sweeps' reach past its own median, for coverage's levels from measured reach.

A sweep is a run of prints in one market each within `gap_s` of the last, of `sweep_sh`+ shares in all. Its reach is how
far its far print went past the median of the market's prints over the `median_h` hours before it, in points, on the
side coverage catches: a favourite's coverage bids under its median, so its down sweeps (reach = median - the lowest
print); a long shot's offers over it, so its up sweeps (reach = the highest print - median). Coverage's two levels are
the `pcts` percentiles of those reaches, floored at `lo` and capped at `hi`, on half points."""
from __future__ import annotations

import bisect
import statistics


def sweep_reaches(prints: list[tuple[float, float, float]], cls: str, sweep_sh: float = 20_000.0, gap_s: float = 60.0,
                  median_h: float = 6.0, since: float = float("-inf")) -> list[float]:
    """prints: [(ts, price, shares)] in time order -> the reaches (points, > 0) of the sweeps on coverage's side that
    start at or after `since` (the prints before it serve the medians)"""
    out: list[float] = []
    ts_all = [p[0] for p in prints]
    run: list[tuple[float, float, float]] = []

    def close(r: list) -> None:
        if not r or sum(x[2] for x in r) < sweep_sh - 1e-9 or r[0][0] < since:
            return
        a = bisect.bisect_left(ts_all, r[0][0] - median_h * 3600.0)
        b = bisect.bisect_left(ts_all, r[0][0])
        before = [p[1] for p in prints[a:b]]
        if len(before) < 3:
            return
        m = statistics.median(before)
        far = min(x[1] for x in r) if cls == "fav" else max(x[1] for x in r)
        reach = (m - far) if cls == "fav" else (far - m)
        if reach > 1e-9:
            out.append(round(reach * 100.0, 2))

    for p in prints:
        if run and p[0] - run[-1][0] > gap_s:
            close(run)
            run = []
        run.append(p)
    close(run)
    return out


def reach_levels(reaches: list[float], pcts: list[float], lo: float = 2.0, hi: float = 10.0, min_n: int = 3) -> list[float] | None:
    """the levels (points from the centre) at the given percentiles of the reaches, clamped to [lo, hi], on half
    points; None with fewer than min_n sweeps (the fixed levels apply)"""
    if len(reaches) < min_n:
        return None
    xs = sorted(reaches)
    out = []
    for q in pcts:
        k = (len(xs) - 1) * q / 100.0
        f, c = int(k), min(int(k) + 1, len(xs) - 1)
        v = xs[f] + (xs[c] - xs[f]) * (k - f)
        out.append(min(hi, max(lo, round(v * 2.0) / 2.0)))
    return out


def a17_levels(reaches: list[float], rule, base: list[float], lo: float = 1.0, hi: float = 10.0,
               min_passed: int = 3) -> tuple[list[float], int] | None:
    """10-06 11:1x orders item A18: coverage's two levels by a market's rule from A17 (docs/REPORT_PASSED_10-06.md) -
    rule "pct:<q>" (the q-th percentile of the reaches) or "fixed:<pts>" (or [kind, value]); base the levels in force
    (points, near first). When min_passed+ of the reaches stopped short of the near level in force: the near level at
    the rule's, on whole points within [lo, hi], the far one at the far level in force or a point past the near one,
    whichever is further -> (levels, sweeps that stopped short); None: the levels in force stay."""
    if not rule or not base:
        return None
    kind, _, val = rule.partition(":") if isinstance(rule, str) else (str(rule[0]), ":", rule[1])
    base = sorted(float(x) for x in base)
    xs = sorted(reaches)
    passed = sum(1 for x in xs if x < base[0] - 1e-9)
    if passed < min_passed or not xs:
        return None
    if kind == "pct":
        k = (len(xs) - 1) * float(val) / 100.0
        f, c = int(k), min(int(k) + 1, len(xs) - 1)
        lv = xs[f] + (xs[c] - xs[f]) * (k - f)
    elif kind == "fixed":
        lv = float(val)
    else:
        return None
    near = float(min(hi, max(lo, round(lv))))
    far = max(base[-1], near + 1.0)
    if int(round(far)) == int(round(near)):  # (coverage labels its levels by whole points)
        far = near + 1.0
    return [near, far], passed
