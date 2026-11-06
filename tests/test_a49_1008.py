"""The strategist's orders of 10-08 08:5x, item A49: coverage's second form - the favourite side only (bids 3 and 6 pts
under the 6-hour median in favourites, median 0.65+, with a 300k burst in 72 h; 2% of bankroll a level; a fill's exit at
the median of its moment; bank gains off for its lots; the 8c loss rule as before; the long-shot side stays off) -
catcher.cov_fav_only, and catcher.cov_state_key: a state of its own whose book starts empty."""
import importlib.util
import json
import pathlib

import pytest

from test_d175_1005 import NOW, _cfill, _cov_engine, _q, _set_centre, _st

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _trades(eng, rows):
    eng.store.conn.execute("CREATE TABLE IF NOT EXISTS t_trades (exchange_id TEXT, trade_id TEXT, ts REAL, price REAL, "
                           "size REAL, side TEXT, market_id TEXT)")
    eng.store.conn.executemany("INSERT INTO t_trades(exchange_id, trade_id, ts, price, size) VALUES(?, ?, ?, ?, ?)",
                               [(r[0], f"t{n}", r[1], r[2], r[3]) for n, r in enumerate(rows)])


BURSTS = [("F1", NOW - 9_000, 0.90, 200_000), ("F1", NOW - 8_800, 0.90, 150_000),  # 315,000 inside 200 s: a favourite
          ("L1", NOW - 5_000, 0.20, 900_000), ("L1", NOW - 4_701, 0.20, 700_000),  # 320,000: a long shot
          ("E2", NOW - 2_000, 0.35, 900_000)]                                      # a long shot on the line


def test_a49_the_second_form_lists_and_quotes_the_favourites_only(cfg, tmp_path):
    eng = _cov_engine(cfg, tmp_path, centre={"F1": 0.90, "L1": 0.20, "E2": 0.35})
    cfg.catcher.cov_fav_only = True
    _trades(eng, BURSTS)
    states = {"m" + ex: _st(ex, k=0.5) for ex in ("F1", "L1", "E2")}
    mk, changed = eng.cov_list(states, eng.cov_state(), NOW)
    assert changed and {ex: d["cls"] for ex, d in mk.items()} == {"F1": "fav"}
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'coverage list (10-05 item 8a): 1 favourites and 0 long shots%'")
    # a list from before the switch, with a long shot on it: no offer there; the favourite's bids as in the first form
    eng2 = _cov_engine(cfg, tmp_path / "b", listed={"F1": "fav", "L1": "long"})
    out = eng2.coverage({"mF1": _st("F1"), "mL1": _st("L1")}, 100_000.0, 50_000.0, NOW)
    q = {i.strategy: i for i in _q(out, "cov:e")}
    assert set(q) == {"cov:eb03@0.870", "cov:eb06@0.840"} and q["cov:eb03@0.870"].qty == int(2_000 / 0.87)
    assert eng2._cov_hb["n_markets"] == [1, 0]
    assert eng2.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'coverage (10-05 item 8): the play starts%the favourite "
                            "side only (10-08 A49, the second form: no long shot)%'")
    # switched off: the first form as it was - the long shot's offers too
    cfg.catcher.cov_fav_only = False
    eng3 = _cov_engine(cfg, tmp_path / "c", listed={"F1": "fav", "L1": "long"})
    out = eng3.coverage({"mF1": _st("F1"), "mL1": _st("L1")}, 100_000.0, 50_000.0, NOW)
    assert {i.strategy for i in _q(out, "cov:e")} == {"cov:eb03@0.870", "cov:eb06@0.840", "cov:ea03@0.230", "cov:ea06@0.260"}


def test_a49_a_state_key_of_its_own_starts_the_play_with_no_stock_no_realized_and_no_tripwire(cfg, tmp_path):
    eng = _cov_engine(cfg, tmp_path, listed={"F1": "fav"})
    # the first form's life under kv 'cov': its start, a fill whose stock another play's close sold (no cov:x fill came),
    # its tripwire
    _set_centre(eng, "F1", 0.90, NOW - 70_000)
    st = eng.cov_state()
    st["start"] = NOW - 90_000
    st["stopped"] = {"at": NOW - 40_000, "realized": -3_300.0, "at_bid": -3_300.0, "why": "a test"}
    eng._cov_save(st, NOW - 40_000)
    _cfill(eng, "F1", NOW - 60_000, "buy", 0.87, 2_298, "cov:eb03@0.870")
    held = _st("F1", position=5_000, avg_cost=0.80)  # 5,000 YES held now: another play's
    # under 'cov' the old lot comes back with the position, as before
    assert eng.cov_book({"mF1": held}, NOW)["stock"][("F1", "YES")]["total"] == 2_298
    # the second form, under kv 'cov2': a state of its own, and before its start no fill is its own
    cfg.catcher.cov_state_key = "cov2"
    eng._cov_book_c = None
    assert eng.cov_state() == {}
    assert eng.cov_book({"mF1": held}, NOW)["stock"] == {}
    eng.cov_state()["list"] = {"at": NOW - 60.0, "markets": {"F1": {"cls": "fav", "burst": 400_000, "burst_at": NOW - 3_600,
                                                                    "median": 0.90}}}
    out = eng.coverage({"mF1": held}, 100_000.0, 50_000.0, NOW)
    assert {i.strategy for i in _q(out, "cov:e")} == {"cov:eb03@0.870", "cov:eb06@0.840"}  # not stopped
    assert _q(out, "cov:x") == []  # no exit for the first form's lot
    assert eng.cov_state()["start"] == NOW and "stopped" not in eng.cov_state()
    assert eng._cov_hb["realized"] == 0 and eng._cov_hb["fills"] == [0, 0]
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE '%its state under kv ''cov2'': its book from now%'")
    # a fill after its start is its own: a lot whose exit is the centre of its moment
    _cfill(eng, "F1", NOW + 100, "buy", 0.87, 1_000, "cov:eb03@0.870")
    bk = eng.cov_book({"mF1": _st("F1", position=6_000, avg_cost=0.82)}, NOW + 130)
    assert bk["stock"][("F1", "YES")]["total"] == 1_000 and bk["stock"][("F1", "YES")]["by_exit"] == {0.9: 1_000}
    assert bk["entries"] == 1 and bk["realized"] == 0
    # kv: 'cov' keeps the first form's state, 'cov2' holds the second's
    kv = {r["key"]: json.loads(r["value"]) for r in eng.store.query("SELECT key, value FROM kv WHERE key IN ('cov', 'cov2')")}
    assert kv["cov"]["stopped"]["realized"] == -3_300.0 and kv["cov2"]["start"] == NOW
    # back to 'cov': the first form's state again, its tripwire in force
    cfg.catcher.cov_state_key = "cov"
    assert eng.cov_state()["stopped"]["realized"] == -3_300.0


def test_a49_the_replays_own_list_leaves_the_long_shots_out(cfg, tmp_path):
    spec = importlib.util.spec_from_file_location("replay_check_a49", ROOT / "tools" / "replay_check.py")
    rc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rc)
    eng = _cov_engine(cfg, tmp_path, centre={"F1": 0.90, "L1": 0.20})
    _trades(eng, BURSTS[:4])
    for ex, b, a in (("F1", 0.89, 0.91), ("L1", 0.19, 0.21)):
        eng.store.execute("INSERT INTO t_book_top(ts, exchange_id, best_bid, best_ask) VALUES(?, ?, ?, ?)",
                          (NOW - 7 * 3600, ex, b, a))
    c = cfg.catcher
    assert {ex: v[0] for ex, v in rc.cov_list_own(eng.store, c, NOW, {"F1", "L1"}).items()} == {"F1": "fav", "L1": "long"}
    c.cov_fav_only = True
    assert {ex: v[0] for ex, v in rc.cov_list_own(eng.store, c, NOW, {"F1", "L1"}).items()} == {"F1": "fav"}


def test_a49_on_a47a_line_the_list_is_every_favourite_with_100k_of_its_own_cash_in_24h(cfg, tmp_path):
    # 10-08 12:3x orders: A49's kit lists on A47(a)'s line (catcher.cov_list_cash_lo / cov_list_cash_hours)
    spec = importlib.util.spec_from_file_location("replay_check_a49b", ROOT / "tools" / "replay_check.py")
    rc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rc)
    centre = {"F1": 0.90, "F2": 0.80, "F3": 0.70, "L1": 0.20}
    rows = [("F1", NOW - 9_000, 0.90, 200_000), ("F1", NOW - 8_800, 0.90, 150_000),   # a 315k burst
            ("F2", NOW - 20 * 3600, 0.80, 40_000), ("F2", NOW - 10 * 3600, 0.80, 40_000),
            ("F2", NOW - 3_600, 0.80, 50_000),                                        # 104k in 24 h, no burst
            ("F3", NOW - 30 * 3600, 0.70, 1_000_000),                                 # a 700k burst 30 h ago, none since
            ("L1", NOW - 5_000, 0.20, 900_000)]                                       # a long shot
    c = cfg.catcher
    c.cov_fav_only, c.cov_list_cash_lo, c.cov_list_cash_hours = True, 100_000.0, 24.0
    eng = _cov_engine(cfg, tmp_path, centre=centre)
    _trades(eng, rows)
    states = {"m" + ex: _st(ex, k=0.5) for ex in centre}
    mk, changed = eng.cov_list(states, eng.cov_state(), NOW)
    assert changed and {ex: d["cls"] for ex, d in mk.items()} == {"F1": "fav", "F2": "fav"}
    assert mk["F2"]["burst"] == 104_000  # (its 24 h cash, kept where the burst was)
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'coverage list (10-05 item 8a): 2 favourites and 0 long "
                           "shots with 100,000+ of their own cash printed in the last 24 h (10-08 A47(a)''s line)%'")
    for ex, (b, a) in (("F1", (0.89, 0.91)), ("F2", (0.79, 0.81)), ("F3", (0.69, 0.71)), ("L1", (0.19, 0.21))):
        eng.store.execute("INSERT INTO t_book_top(ts, exchange_id, best_bid, best_ask) VALUES(?, ?, ?, ?)", (NOW - 7 * 3600, ex, b, a))
    assert {ex: v[0] for ex, v in rc.cov_list_own(eng.store, c, NOW, set(centre)).items()} == {"F1": "fav", "F2": "fav"}
    # the burst line, as before: F1 and F3 (a 300k+ burst in 72 h); F2's 104k never came inside 5 minutes
    c.cov_list_cash_lo = 0.0
    eng2 = _cov_engine(cfg, tmp_path / "b", centre=centre)
    _trades(eng2, rows)
    assert set(eng2.cov_list(states, eng2.cov_state(), NOW)[0]) == {"F1", "F3"}
    assert set(rc.cov_list_own(eng.store, c, NOW, set(centre))) == {"F1", "F3"}


def test_a49_the_lists_leavers_are_cancelled_a_few_a_loop(cfg, tmp_path):
    # 10-08 12:3x: catcher.cov_unlist_cancel_per_loop - a relist that drops many markets cancels their orders 3 a loop
    from test_catcher_unwind import _tq

    cfg.catcher.cov_unlist_cancel_per_loop = 3
    centre = {f"F{k}": 0.90 for k in range(1, 5)}
    eng = _cov_engine(cfg, tmp_path, listed={ex: "fav" for ex in centre}, centre=centre)
    states = {}
    for ex in centre:
        o1, m1 = _tq(ex + "a", "bid", 0.87, 2_000, ex, "cov:eb03@0.870")
        o2, m2 = _tq(ex + "b", "bid", 0.84, 2_000, ex, "cov:eb06@0.840")
        states["m" + ex] = _st(ex, orders=[o1, o2], meta={o1.order_id: m1, o2.order_id: m2})
    eng.cov_state()["list"]["markets"] = {}  # every market leaves the list
    gone = []
    for k in range(3):
        out = eng.coverage(states, 100_000.0, 50_000.0, NOW + 30 * k)
        ids = [x for i in out if i.kind == "cancel" for x in i.cancel_order_ids]
        gone.append(len(ids))
        for ms in states.values():  # (what was cancelled is gone the next loop)
            ms.open_orders = [od for od in ms.open_orders if od.order_id not in ids]
    assert gone == [3, 3, 2]
    cfg.catcher.cov_unlist_cancel_per_loop = 0  # (0: all at once, as before)
    eng2 = _cov_engine(cfg, tmp_path / "b", listed={"F1": "fav"}, centre={"F1": 0.90})
    o1, m1 = _tq("X1", "bid", 0.87, 2_000, "F1", "cov:eb03@0.870")
    o2, m2 = _tq("X2", "bid", 0.84, 2_000, "F1", "cov:eb06@0.840")
    eng2.cov_state()["list"]["markets"] = {}
    out = eng2.coverage({"mF1": _st("F1", orders=[o1, o2], meta={"X1": m1, "X2": m2})}, 100_000.0, 50_000.0, NOW)
    assert sorted(x for i in out if i.kind == "cancel" for x in i.cancel_order_ids) == ["X1", "X2"]


def test_a55_resting_entries_count_inside_the_40_pct_with_the_stock(cfg, tmp_path):
    # 10-08 13:2x A55a: catcher.cov_total_with_entries - each entry sized to what is left of cov_total_pct after the stock
    # and the entries sized before it this loop (the list's order)
    centre = {"F1": 0.90, "F2": 0.80, "F3": 0.70}
    eng = _cov_engine(cfg, tmp_path, listed={ex: "fav" for ex in centre}, centre=centre)
    cfg.catcher.cov_total_pct, cfg.catcher.cov_total_with_entries = 5.0, True  # 5,000 of 100,000 in all
    states = {"m" + ex: _st(ex, k=centre[ex]) for ex in centre}
    out = eng.coverage(states, 100_000.0, 50_000.0, NOW)
    cash = {i.strategy[:8] + i.exchange_id: round(i.qty * i.price) for i in _q(out, "cov:e")}
    # F1's two levels (2,000 each), then 1,000 left for F2's near level; nothing for F3
    assert cash == {"cov:eb03F1": pytest.approx(2_000, abs=2), "cov:eb06F1": pytest.approx(2_000, abs=2),
                    "cov:eb03F2": pytest.approx(1_000, abs=2)}
    assert sum(cash.values()) <= 5_000
    # as built (off): every level its 2% - 12,000 if all filled, the cap held only the stock
    cfg.catcher.cov_total_with_entries = False
    eng2 = _cov_engine(cfg, tmp_path / "b", listed={ex: "fav" for ex in centre}, centre=centre)
    out = eng2.coverage({"m" + ex: _st(ex, k=centre[ex]) for ex in centre}, 100_000.0, 50_000.0, NOW)
    assert len(_q(out, "cov:e")) == 6


def test_a55_the_plays_cancels_go_four_a_loop_from_leftover_writes(cfg, tmp_path):
    # 10-08 13:2x A55b: catcher.cov_cancel_per_loop - at most 4 a loop, at the idle priority; the rest wait
    from sigcup.strategies.base import PRIORITY_IDLE, PRIORITY_URGENT_CANCEL
    from test_catcher_unwind import _tq

    cfg.catcher.cov_cancel_per_loop = 4
    centre = {f"F{k}": 0.90 for k in range(1, 5)}
    eng = _cov_engine(cfg, tmp_path, listed={ex: "fav" for ex in centre}, centre=centre)
    states = {}
    for k, ex in enumerate(centre):
        o1, m1 = _tq(ex + "a", "bid", 0.87, 2_000 + 100 * k, ex, "cov:eb03@0.870")
        o2, m2 = _tq(ex + "b", "bid", 0.84, 1_000, ex, "cov:eb06@0.840")
        states["m" + ex] = _st(ex, orders=[o1, o2], meta={o1.order_id: m1, o2.order_id: m2})
    eng.cov_state()["list"]["markets"] = {}  # every market leaves the list: 8 orders to cancel
    out = eng.coverage(states, 100_000.0, 50_000.0, NOW)
    cx = [i for i in out if i.kind == "cancel"]
    ids = [x for i in cx for x in i.cancel_order_ids]
    assert len(ids) == 4 and all(i.priority == PRIORITY_IDLE for i in cx)
    assert set(ids) == {"F4a", "F3a", "F2a", "F1a"}  # the largest cash if filled first
    assert eng._cov_hb["cancels"] == [4, 4] and "A55: 4 of 8 cancels this loop" in cx[0].reason
    # an urgent cancel is not held back: a stale Kalshi price in F1
    eng.cov_state()["list"]["markets"] = {"F1": {"cls": "fav", "burst": 400_000, "burst_at": NOW, "median": 0.90}}
    stale = _st("F1", orders=list(states["mF1"].open_orders), meta=dict(states["mF1"].quote_meta))
    stale.fv.stale = True
    out = eng.coverage({"mF1": stale}, 100_000.0, 50_000.0, NOW + 30)
    urg = [i for i in out if i.kind == "cancel" and i.priority == PRIORITY_URGENT_CANCEL]
    assert sorted(x for i in urg for x in i.cancel_order_ids) == ["F1a", "F1b"]


def test_a55_the_tripwires_stop_is_not_held_back(cfg, tmp_path):
    from sigcup.strategies.base import PRIORITY_CANCEL
    from test_catcher_unwind import _tq

    cfg.catcher.cov_cancel_per_loop = 4
    centre = {f"F{k}": 0.90 for k in range(1, 4)}
    eng = _cov_engine(cfg, tmp_path, listed={ex: "fav" for ex in centre}, centre=centre)
    eng.cov_state()["stopped"] = {"at": NOW - 60, "realized": -4_000.0, "at_bid": -4_000.0, "why": "a test"}
    states = {}
    for ex in centre:
        o1, m1 = _tq(ex + "a", "bid", 0.87, 2_000, ex, "cov:eb03@0.870")
        o2, m2 = _tq(ex + "b", "bid", 0.84, 2_000, ex, "cov:eb06@0.840")
        states["m" + ex] = _st(ex, orders=[o1, o2], meta={o1.order_id: m1, o2.order_id: m2})
    out = eng.coverage(states, 100_000.0, 50_000.0, NOW)
    cx = [i for i in out if i.kind == "cancel"]
    assert len([x for i in cx for x in i.cancel_order_ids]) == 6 and all(i.priority == PRIORITY_CANCEL for i in cx)


def test_a55_revised_two_caps_stock_plus_a_bid_under_40_and_what_rests_under_its_own(cfg, tmp_path):
    # 10-08 13:4x A55 revised: catcher.cov_rest_pct - what rests capped on its own, in the list's order; each bid still
    # shrinks so that the stock plus it stays under cov_total_pct
    centre = {"F1": 0.90, "F2": 0.80, "X9": 0.90}
    eng = _cov_engine(cfg, tmp_path, listed={"F1": "fav", "F2": "fav"}, centre=centre)
    c = cfg.catcher
    c.cov_total_pct, c.cov_rest_pct, c.cov_market_pct = 10.0, 2.5, 100.0  # stock 10,000 at most; what rests 2,500
    eng.cov_state()["start"] = NOW - 3_600
    _set_centre(eng, "X9", 0.90, NOW - 3_000)
    _cfill(eng, "X9", NOW - 600, "buy", 0.90, 10_000, "cov:eb03@0.900")  # 9,000 of stock held elsewhere
    states = {"mF1": _st("F1"), "mF2": _st("F2", k=0.80),  # (X9's book deep enough that its stock at bid trips nothing)
              "mX9": _st("X9", position=10_000.0, avg_cost=0.90, bids=[(0.89, 20_000)], asks=[(0.91, 20_000)])}
    out = eng.coverage(states, 100_000.0, 50_000.0, NOW)
    q = {i.strategy[:8] + i.exchange_id: (i.qty, i.price) for i in _q(out, "cov:e")}
    # each bid at most 10,000 - 9,000 = 1,000 (the stock's cap); what rests 2,500 in all: F1's two, then 500 for F2's near
    f1a, f1b = int(1_000 / 0.87 + 1e-6), int(1_000 / 0.84 + 1e-6)
    left = 2_500 - f1a * 0.87 - f1b * 0.84
    assert q == {"cov:eb03F1": (f1a, 0.87), "cov:eb06F1": (f1b, 0.84), "cov:eb03F2": (int(left / 0.77 + 1e-6), 0.77)}
    assert sum(n * p for n, p in q.values()) <= 2_500 + 1e-6
    # without the resting cap (as A49 stood): each level its 1,000 under the stock's cap, all four rest
    c.cov_rest_pct = 0.0
    eng2 = _cov_engine(cfg, tmp_path / "b", listed={"F1": "fav", "F2": "fav"}, centre=centre)
    eng2.cov_state()["start"] = NOW - 3_600
    _set_centre(eng2, "X9", 0.90, NOW - 3_000)
    _cfill(eng2, "X9", NOW - 600, "buy", 0.90, 10_000, "cov:eb03@0.900")
    out = eng2.coverage(states, 100_000.0, 50_000.0, NOW)
    assert len(_q(out, "cov:e")) == 4
