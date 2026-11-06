"""The strategist's orders of 10-06 11:1x, item A18: coverage's levels in a market follow its rule from A17 when the last
48 h hold 3+ sweeps on coverage's side that stopped short of the near level in force (sigcup/reach.a17_levels,
Engine.cov_a17_levels; catcher.cov_levels_a17, off) - fixed levels otherwise."""
from sigcup.reach import a17_levels

from test_catcher_unwind import engine0

NOW = 1_801_000_000.0


def test_a18_the_level_by_the_rule_where_three_sweeps_stopped_short():
    r = [0.5, 1.0, 1.5, 2.0, 4.0, 8.0]
    assert a17_levels(r, "pct:60", [3.0, 6.0]) == ([2.0, 6.0], 4)  # the 60th percentile, 2.0; the far level stays
    assert a17_levels(r, "fixed:5", [3.0, 6.0]) == ([5.0, 6.0], 4)
    assert a17_levels(r, ["pct", 90], [3.0, 6.0]) == ([6.0, 7.0], 4)  # 6.0; the far one a point past it (a list rule)
    assert a17_levels([2.0, 3.5, 4.0], "pct:50", [3.0, 6.0]) is None  # one sweep short of 3: the levels in force stay
    assert a17_levels(r, "pct:0", [3.0, 6.0]) == ([1.0, 6.0], 4)  # floored at 1 point
    assert a17_levels(r, "fixed:20", [3.0, 6.0]) == ([10.0, 11.0], 4)  # capped at 10; the far one a point past it
    assert a17_levels(r, "pct:50", [2.5, 5.5]) == ([2.0, 5.5], 4)  # A12's levels in force: short of 2.5
    assert a17_levels(r, "", [3.0, 6.0]) is None and a17_levels(r, "median:5", [3.0, 6.0]) is None


def _tape(eng, rows):
    eng.store.conn.execute("CREATE TABLE IF NOT EXISTS t_trades (exchange_id TEXT, trade_id TEXT, ts REAL, price REAL, size REAL, "
                           "side TEXT, market_id TEXT)")
    eng.store.conn.executemany("INSERT INTO t_trades(exchange_id, trade_id, ts, price, size) VALUES(?, ?, ?, ?, ?)",
                               [("F", f"t{k:05d}", ts, px, q) for k, (ts, px, q) in enumerate(rows)])


def test_a18_coverage_takes_the_rules_level_from_its_own_tape(cfg, tmp_path):
    c = cfg.catcher
    c.cov_levels_a17, c.a17_rules = True, {"F": {"bid": "pct:50", "ask": "fixed:4"}}
    eng = engine0(cfg, tmp_path)
    rows = [(NOW - 40 * 3600 + 120 * k, 0.90, 100) for k in range(600)]  # a favourite at 0.90 (the medians), 2 min apart
    for k, low in enumerate((0.89, 0.885, 0.88, 0.85)):  # four dumps of 30,000: reach 1, 1.5, 2 and 5 points
        t = NOW - 20 * 3600 + 3600 * k
        rows += [(t, 0.90, 10_000), (t + 20, (0.90 + low) / 2, 10_000), (t + 40, low, 10_000)]
    rows += [(NOW - 20 * 3600 + 3600 * k + 600 + 120 * j, 0.90, 100) for k in range(4) for j in range(10)]
    _tape(eng, sorted(rows))
    out = eng.cov_a17_levels("F", "fav", NOW, None)
    assert out["levels"] == [2.0, 6.0] and out["passed"] == 3  # three dumps stopped short of 3 pts; the median reach 1.75
    assert "pct:50" in out["by"]
    assert eng.cov_a17_levels("F", "long", NOW, None) is None  # no buy sweeps: the long-shot side keeps its levels
    assert eng.cov_a17_levels("G", "fav", NOW, None) is None  # no rule for G
    assert eng.cov_a17_levels("F", "fav", NOW, [1.0, 6.0]) is None  # none stopped short of a 1-point level
