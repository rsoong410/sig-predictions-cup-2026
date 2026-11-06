"""Overnight orders 10-03 Phase 6: the tuning loop (tools/tune.py) and the engine's kv 'tune' overrides."""
import json
import sys
import time
from pathlib import Path

import pytest

from sigcup.config import Config
from sigcup.db import Store

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import tune  # noqa: E402


def _db(tmp_path, bank=100_000.0, cash_low=60_000.0, now=None):
    now = now or time.time()
    path = str(tmp_path / "t.db")
    s = Store.open(path, process="test")
    s.execute("INSERT OR REPLACE INTO heartbeats(process, ts, status, detail) VALUES('engine', ?, 'ok', ?)",
              (now, json.dumps({"bankroll": bank, "cheap_cap": {"inventory_cost": 50_000.0},
                                "flow_proof": {"proven": True, "off": False, "closed": 3, "total": 10.0}})))
    for k in range(25):
        s.execute("INSERT INTO t_portfolio(ts, cash) VALUES(?, ?)", (now - 7100 + k * 290, cash_low + k))
    s.execute("CREATE TABLE IF NOT EXISTS lot_ledger (lot_id TEXT PRIMARY KEY, exchange_id TEXT, side TEXT, entry REAL, "
              "opened_at REAL, q_first REAL, q_now REAL, first_seen REAL, last_seen REAL, gone_at REAL, origin TEXT, "
              "order_id TEXT)")
    s.execute("CREATE TABLE IF NOT EXISTS fill_edges (fill_id TEXT PRIMARY KEY, ts REAL, exchange_id TEXT, market_id TEXT, "
              "side TEXT, price REAL, qty REAL, fv REAL, edge REAL, rule TEXT, locked REAL)")
    return path, s


def _run(tmp_path, path, live_h, monkeypatch, cfg_over=None):
    cfg = Config()
    cfg.catcher.reserve_pct, cfg.catcher.cheap_bid_market_pct = 30.0, 8.0
    cfg.catcher.ladder_level_pct, cfg.catcher.ladder_level_pct_max = 1.0, 2.0
    for k, v in (cfg_over or {}).items():
        setattr(cfg.catcher, k, v)
    monkeypatch.setattr("sigcup.config.load_config", lambda *_a, **_k: cfg)
    now = time.time()
    log = tmp_path / "deploys.log"
    tune.main(["--db", path, "--apply", "--live-since", str(now - live_h * 3600), "--qp-since", str(now - 3600),
               "--log", str(log)])
    s = Store.open(path, process="check")
    kv = {r["key"]: json.loads(r["value"]) for r in s.query("SELECT key, value FROM kv")}
    ev = [r["msg"] for r in s.query("SELECT msg FROM events_log WHERE msg LIKE 'tuning:%'")]
    return kv, ev, (log.read_text() if log.exists() else "")


def test_tune_never_changes_the_reserve_and_idle_cash_raises_bids(tmp_path, monkeypatch):
    """10-03 morning item 6: the reserve is fixed in config - no ladder fill in 4 h no longer cuts it."""
    path, _ = _db(tmp_path)
    kv, ev, log = _run(tmp_path, path, 4.2, monkeypatch)
    assert "reserve_pct" not in kv["tune"] and kv["tune"]["bid_market_pct"] == 12.0
    assert not any("the reserve 30% ->" in m for m in ev) and any("8% -> 12%" in m for m in ev)
    assert log.count("| tuning (overnight orders 10-03 Phase 6") == 1


def test_tune_before_4h_and_with_busy_cash_changes_nothing(tmp_path, monkeypatch):
    path, _ = _db(tmp_path, cash_low=31_000.0)  # 1,000 above the 30% reserve: under 2% of bankroll -> not unused
    kv, ev, _ = _run(tmp_path, path, 3.0, monkeypatch)
    assert "tune" not in kv and not ev


def test_tune_a_ladder_level_that_closed_at_a_profit_doubles_once(tmp_path, monkeypatch):
    path, s = _db(tmp_path, cash_low=31_000.0)
    t0 = time.time() - 3 * 3600
    s.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('ladder', ?, ?)",
              (json.dumps({"filled": {"1076:a0.50": {"ts": t0, "px": 0.50, "q": 2000.0, "mid": 0.03}}}), t0))
    s.execute("INSERT INTO intents(intent_id, ts, strategy) VALUES('i1', ?, 'unwind:monster')", (t0,))
    s.execute("INSERT INTO t_orders(order_id, exchange_id, intent_id) VALUES('o1', '1076', 'i1')")
    s.execute("INSERT INTO own_fills(fill_id, ts, exchange_id, side, price, qty, order_id, source) "
              "VALUES('f1', ?, '1076', 'buy', 0.04, 2000, 'o1', 'test')", (t0 + 60,))
    kv, ev, _ = _run(tmp_path, path, 3.0, monkeypatch)
    assert kv["tune"]["lvpct"] == {"1076:a0.50": 2.0}
    assert any("1076:a0.50 filled and closed at a profit (+920)" in m for m in ev)
    kv, ev2, _ = _run(tmp_path, path, 3.0, monkeypatch)  # the same fill never doubles twice
    assert kv["tune"]["lvpct"] == {"1076:a0.50": 2.0} and len(ev2) == len(ev)


def test_tune_reverts_queue_priority_where_ten_round_trips_lost(tmp_path, monkeypatch):
    path, s = _db(tmp_path, cash_low=31_000.0)
    t = time.time() - 600
    for k in range(10):
        s.execute("INSERT INTO lot_ledger(lot_id, exchange_id, side, entry, opened_at, q_first, q_now, first_seen, last_seen, "
                  "gone_at, origin, order_id) VALUES(?, '991', 'YES', 0.025, ?, 100, 0, 0, 0, ?, 'catcher:wall-cqb0.025', '')",
                  (f"L{k}", t - 100, t))
    s.execute("INSERT INTO fill_edges(fill_id, ts, exchange_id, rule, qty, locked) VALUES('e1', ?, '991', 'unwind:cheap', 1000, -0.01)",
              (t,))
    kv, ev, _ = _run(tmp_path, path, 3.0, monkeypatch)
    assert kv["qp"]["revert"] == ["991"] and any("queue priority off in 991" in m for m in ev)


def test_engine_reads_the_tuning_loops_values(tmp_path):
    from sigcup.engine import Engine  # noqa: F401
    from test_catcher_unwind import engine0

    cfg = Config()
    cfg.catcher.reserve_pct = 30.0
    eng = engine0(cfg, tmp_path)
    now = 1_801_000_000.0
    assert eng.tuned(now, "reserve_pct", 30.0) == pytest.approx(30.0)
    eng.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('tune', ?, ?)",
                      (json.dumps({"reserve_pct": 15.0, "bid_market_pct": 12.0}), now))
    assert eng.tuned(now + 30, "reserve_pct", 30.0) == pytest.approx(30.0)  # cached for a minute
    assert eng.tuned(now + 61, "reserve_pct", 30.0) == pytest.approx(15.0)
    assert eng.tuned(now + 61, "bid_market_pct", 8.0) == pytest.approx(12.0)


def _scores(cheap_trips=20, rt_trips=12):
    return {"cheap": {"pnl": 1_000.0, "per_1000h": 50.0, "trips": cheap_trips, "cash_h": 20_000.0},
            "roundtrip": {"pnl": 10.0, "per_1000h": 1.0, "trips": rt_trips, "cash_h": 10_000.0},
            "flow": {"pnl": -50.0, "per_1000h": -5.0, "trips": 30, "cash_h": 10_000.0}}


def test_tune_moves_bid_budget_toward_the_better_play(tmp_path, monkeypatch):
    """10-03 morning item 8: 10% of bankroll of bid budget toward the play with the higher 24 h score, only between
    plays with 10+ closed round trips; the start is today's bids by play to the nearest 10%."""
    path, s = _db(tmp_path, cash_low=31_000.0)
    s.execute("UPDATE heartbeats SET detail=? WHERE process='engine'",
              (json.dumps({"bankroll": 100_000.0, "cheap_cap": {"inventory_cost": 50_000.0,
                                                                "bids_by_play": {"cheap": 40_000.0, "roundtrip": 30_000.0}}}),))
    monkeypatch.setattr("sigcup.pnl_play.compute", lambda con, now, hours: _scores())
    kv, ev, log = _run(tmp_path, path, 3.0, monkeypatch)
    assert kv["tune"]["budget"] == {"cheap": 50.0, "roundtrip": 20.0}
    assert any("bid budget 10% of bankroll from roundtrip" in m for m in ev)
    kv, ev2, _ = _run(tmp_path, path, 3.0, monkeypatch)  # the next run: one more step
    assert kv["tune"]["budget"] == {"cheap": 60.0, "roundtrip": 10.0}


def test_tune_no_budget_move_under_ten_round_trips(tmp_path, monkeypatch):
    path, _ = _db(tmp_path, cash_low=31_000.0)
    monkeypatch.setattr("sigcup.pnl_play.compute", lambda con, now, hours: _scores(rt_trips=3))
    kv, ev, _ = _run(tmp_path, path, 3.0, monkeypatch)
    assert "budget" not in (kv.get("tune") or {}) and not any("bid budget" in m for m in ev)


def test_tune_no_budget_move_while_round_trip_entries_are_off(tmp_path, monkeypatch):
    """10-03 evening item 2: round trips take no new entries - no 10% steps either way; what is left with the round
    trips goes to the cheap side at once."""
    path, s = _db(tmp_path, cash_low=31_000.0)
    s.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('tune', ?, ?)",
              (json.dumps({"budget": {"cheap": 130.0, "roundtrip": 10.0}}), time.time()))
    monkeypatch.setattr("sigcup.pnl_play.compute", lambda con, now, hours: _scores())
    kv, ev, _ = _run(tmp_path, path, 3.0, monkeypatch, cfg_over={"rt_entries": False})
    assert kv["tune"]["budget"] == {"cheap": 140.0, "roundtrip": 0.0}
    assert any("the round trips' 10% to the cheap side" in m for m in ev)
    # roundtrip scoring higher changes nothing while its entries are off
    monkeypatch.setattr("sigcup.pnl_play.compute", lambda con, now, hours: {
        "cheap": {"pnl": 10.0, "per_1000h": 1.0, "trips": 20, "cash_h": 10.0},
        "roundtrip": {"pnl": 900.0, "per_1000h": 90.0, "trips": 20, "cash_h": 10.0}})
    kv, ev2, _ = _run(tmp_path, path, 3.0, monkeypatch, cfg_over={"rt_entries": False})
    assert kv["tune"]["budget"] == {"cheap": 140.0, "roundtrip": 0.0} and len(ev2) == len(ev)
