"""The strategist's orders of 10-05 22:2x, item A12: coverage's two levels from each market's measured reach - the 50th
and 80th percentile of how far its 20k+ share sweeps on the side coverage catches went past its 6-hour median, floored
at 2 pts and capped at 10, recomputed with the list; a market with under 3 such sweeps keeps the fixed levels."""
from sigcup.reach import reach_levels, sweep_reaches

from test_d175_1005 import NOW, _cov_engine, _q, _st


def _fav_tape():
    """a favourite printing about 0.90 for 6 hours, then four down sweeps of 25,000 shares reaching 0.88, 0.86, 0.84 and
    0.79, an up sweep (not coverage's side) and a down run of 10,000 shares (too small)"""
    t, out = 1_000_000.0, []
    for k in range(40):
        out.append((t + k * 600, 0.90, 500))
    t = out[-1][0] + 600
    for far in (0.88, 0.86, 0.84, 0.79):
        out += [(t, 0.895, 10_000), (t + 20, far, 15_000)]
        t += 3_600
    out += [(t, 0.92, 30_000), (t + 3_600, 0.85, 10_000)]
    return out


def test_a12_reaches_and_levels():
    r = sweep_reaches(_fav_tape(), "fav")
    assert r == [2.0, 4.0, 6.0, 11.0]
    assert reach_levels(r, [50.0, 80.0]) == [5.0, 8.0]  # p50 5.0, p80 8.0 (half points)
    assert reach_levels([1.0, 1.2, 1.5, 30.0], [50.0, 80.0]) == [2.0, 10.0]  # floored at 2, capped at 10
    assert reach_levels([3.0, 4.0], [50.0, 80.0]) is None  # under 3 sweeps: the fixed levels
    assert sweep_reaches(_fav_tape(), "long") == [2.0]  # a long shot catches the up sweep only (0.92 over 0.90)
    assert sweep_reaches(_fav_tape(), "fav", since=1_000_000.0 + 40 * 600 + 2 * 3_600) == [6.0, 11.0]


def test_a12_coverage_rests_at_a_markets_measured_levels_with_the_switch(cfg, tmp_path):
    eng = _cov_engine(cfg, tmp_path, listed={"F1": "fav"})
    st = eng.cov_state()
    st["list"]["markets"]["F1"]["levels"] = [4.0, 8.0]
    states = {"mF1": _st("F1", k=0.90, bids=[(0.80, 1_000)], asks=[(0.95, 1_000)])}
    out = eng.coverage(states, 100_000.0, 50_000.0, NOW)
    assert sorted(i.strategy for i in _q(out, "cov:e")) == ["cov:eb03@0.870", "cov:eb06@0.840"]  # off: 3 and 6 pts
    cfg.catcher.cov_levels_reach = True
    eng2 = _cov_engine(cfg, tmp_path / "b", listed={"F1": "fav"})
    eng2.cov_state()["list"]["markets"]["F1"]["levels"] = [4.0, 8.0]
    out = eng2.coverage(states, 100_000.0, 50_000.0, NOW)
    assert sorted(i.strategy for i in _q(out, "cov:e")) == ["cov:eb04@0.860", "cov:eb08@0.820"]
    assert eng2._cov_hb["markets"]["F1"]["level_pts"] == [4.0, 8.0]
