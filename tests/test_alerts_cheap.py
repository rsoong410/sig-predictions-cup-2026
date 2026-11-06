"""10-02 add-on 4 item 6: alerts when the cheap-side held stock passes 15% and 25% of bankroll."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import alerts  # noqa: E402


def test_cheap_held_lines_once_per_level_and_rearm():
    """Amendment item 5 (10-02 pm): the levels are 40% and 60% (were 15% and 25%)."""
    armed = {}
    cc = {"total_pct": 75.0}
    assert alerts.cheap_held_lines(30.0, armed, cc) == []
    out = alerts.cheap_held_lines(40.2, armed, cc)
    assert len(out) == 1 and "passed 40%" in out[0] and "trimmed from 62.5%" in out[0]
    assert alerts.cheap_held_lines(41.0, armed, cc) == []  # once
    out = alerts.cheap_held_lines(61.0, armed, cc)
    assert len(out) == 1 and "passed 60%" in out[0]
    assert alerts.cheap_held_lines(39.0, armed, cc) == []  # 60 re-arms (< 58), 40 not yet (>= 38)
    assert alerts.cheap_held_lines(37.0, armed, cc) == []  # 40 re-arms
    assert len(alerts.cheap_held_lines(40.5, armed, cc)) == 1  # passes 40% again: a new line
    assert alerts.cheap_held_lines(None, armed, cc) == []


def test_morning_push_top_lines_cheap_stock_and_halts(tmp_path):
    rep = tmp_path / "overnight.md"
    rep.write_text("# Overnight\n\n## Top lines (last 24 h)\n\n24 h = a -> b.\n\n1. Bankroll at FV **106,030** (x)\n"
                   "2. Cash turns **1.7**\n\n## Summary\n\n1. other\n", encoding="utf-8")
    top = alerts.report_top_lines(rep)
    assert top == ["1. Bankroll at FV 106,030 (x)", "2. Cash turns 1.7"]
    msg = alerts.morning_push(top, {"inventory_cost": 4836.0, "inventory_fv": 1600.0, "total_pct": 15.0}, [], "engine ok")
    assert msg.splitlines() == ["07:30 SIG Cup", "1. Bankroll at FV 106,030 (x)", "2. Cash turns 1.7",
                                "Cheap-side stock: at cost 4,836, at FV 1,600 (held cap 15.0%)", "Nothing halted (engine ok)."]
    assert alerts.morning_push(top, None, ["HALT: trading paused - x"], "s").splitlines()[-1] == "Halted: HALT: trading paused - x"
    assert alerts.report_top_lines(tmp_path / "missing.md") == []



def test_morning_push_no_second_cheap_line_when_the_report_has_it():
    top = ["1. Bankroll at FV 1", "8. Cheap-side stock: at cost 5, at FV 2"]
    msg = alerts.morning_push(top, {"inventory_cost": 5.0, "inventory_fv": 2.0, "total_pct": 25.0}, [], "ok")
    assert msg.splitlines() == ["07:30 SIG Cup", "1. Bankroll at FV 1", "8. Cheap-side stock: at cost 5, at FV 2",
                                "Nothing halted (ok)."]


def test_morning_line_cheap_side_kalshi_line_and_overnight_bank_gains(tmp_path):
    """10-03 night decision item 3: the 07:28 report's and the 07:30 push's line - the cheap side's own stock at cost as a
    share of bankroll (the fast book beside it), the Kalshi worst case, and the bank-gains rule's realized since 18:00 CT
    the evening before; the push then drops its older cheap-side line."""
    import json
    import sqlite3

    from sigcup import night_report

    con = sqlite3.connect(str(tmp_path / "m.db"))
    con.execute("CREATE TABLE heartbeats (process TEXT PRIMARY KEY, ts REAL, pid INTEGER, host TEXT, status TEXT, detail TEXT)")
    con.execute("CREATE TABLE fill_edges (fill_id TEXT PRIMARY KEY, ts REAL, exchange_id TEXT, market_id TEXT, side TEXT, "
                "price REAL, qty REAL, fv REAL, edge REAL, rule TEXT, locked REAL)")
    hb = {"bankroll": 134_049.0, "cheap_cap": {"inventory_cost": 70_781.0, "cheap_side": {"used": 36_371.0}}}
    con.execute("INSERT INTO heartbeats VALUES('engine', 0, 0, '', 'ok', ?)", (json.dumps(hb),))
    t = 1_791_109_800.0  # 10-04 07:30 CT
    for k, (dt, ex, q, lk) in enumerate([(-11 * 3600, "1074", 111_111, 0.03), (-9.5 * 3600, "958", 20_000, 0.05),
                                         (-14 * 3600, "1077", 1_000, 0.10)]):  # (17:30: before 18:00, not counted)
        con.execute("INSERT INTO fill_edges(fill_id, ts, exchange_id, side, price, qty, rule, locked) "
                    "VALUES(?, ?, ?, 'sell', 0.1, ?, 'unwind:cheap-bank: bank gains', ?)", (f"f{k}", t + dt, ex, q, lk))
    ln = night_report.morning_line(con, t)
    assert ln == ("Cheap-side stock at cost 36,371 = 27.1% of bankroll (with the round trips' stock, the fast book 70,781 = "
                  "52.8%) | Kalshi worst case 134,049 | Bank gains realized since 10-03 18:00 CT: +4,333 (1074 +3,333, "
                  "958 +1,000)")
    msg = alerts.morning_push(["s1", "s2", "s3", ln], {"inventory_cost": 5.0, "inventory_fv": 2.0, "total_pct": 90.0}, [], "ok")
    assert msg.splitlines() == ["07:30 SIG Cup", "s1", "s2", "s3", ln, "Nothing halted (ok)."]
