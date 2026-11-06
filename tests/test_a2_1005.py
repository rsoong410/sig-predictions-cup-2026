"""The strategist's orders of 10-05 21:4x, item A2: the standing two-sided ladder (tag sl:). Its markets by the most
100-300k 5-minute buckets (never the touch ladder's or a market with fixed exits); the cheap contract bought at 4
levels 2 pts apart under its median, 300 an order, 4 new orders a loop; each lot offered at its entry + one step and
moved after 12 h to the median if at or above cost; never more offered than held; caps 2% / 15%; its tripwire."""
import pytest

from sigcup import ledger, pnl_play
from sigcup.executor import CLOSING

from test_catcher_unwind import _tq, engine0
from test_d175_1005 import _st

NOW = 1_801_000_000.0


def _sl_engine(cfg, tmp_path, listed=None, centre=None):
    c = cfg.catcher
    c.sl_on, c.sl_levels, c.sl_step_pts, c.sl_order_cash, c.sl_market_pct, c.sl_total_pct = True, 4, 2.0, 300.0, 2.0, 15.0
    c.sl_trip_pct, c.sl_trip_bid_pct, c.sl_hold_ticks, c.sl_new_per_loop, c.sl_exit_move_h = 2.0, 3.0, 2, 4, 12.0
    c.mid_on, c.mid_markets, c.cov_on = False, [], False
    cfg.risk.race_bid_sum_max, cfg.risk.race_ask_sum_min, cfg.risk.race_closes_exempt = 0.98, 1.02, True
    eng = engine0(cfg, tmp_path)
    eng._one_order, eng._kalshi_bank = 50_000.0, 100_000.0
    eng.store.conn.execute("CREATE TABLE IF NOT EXISTS fill_edges (fill_id TEXT PRIMARY KEY, ts REAL, exchange_id TEXT, "
                           "market_id TEXT, side TEXT, price REAL, qty REAL, fv REAL, edge REAL, rule TEXT, locked REAL)")
    eng._test_centre = dict(centre or {"F1": 0.90, "L1": 0.20})
    eng.mid_median = lambda ex, n: (eng._test_centre[ex], 360) if ex in eng._test_centre else None
    if listed is not None:
        st = eng.sl_state()
        st["list"] = {"at": NOW - 60.0, "markets": {ex: {"bursts": 9, "median": eng._test_centre[ex],
                                                         "c": "YES" if eng._test_centre[ex] < 0.5 else "NO"} for ex in listed}}
    return eng


def _fill(eng, ex, ts, side, px, q, tag):
    n = eng.store.one("SELECT COUNT(*) n FROM fill_edges")["n"]
    eng.store.execute("INSERT INTO fill_edges(fill_id, ts, exchange_id, side, price, qty, rule) VALUES(?, ?, ?, ?, ?, ?, ?)",
                      (f"sf{n}", ts, ex, side, px, q, f"{tag}: standing ladder"))
    eng._sl_book_c = None


def _q(out, pre):
    return [i for i in out if i.kind == "quote" and (i.strategy or "").startswith(pre)]


def test_a2_its_markets_are_the_most_100_300k_buckets_never_the_touch_ladders_or_fixed_exits(cfg, tmp_path):
    eng = _sl_engine(cfg, tmp_path, centre={"A": 0.20, "B": 0.90, "C": 0.30, "D": 0.60, "T": 0.10, "X": 0.95})
    c = cfg.catcher
    c.sl_markets_n = 3
    eng.store.conn.execute("CREATE TABLE IF NOT EXISTS t_trades (exchange_id TEXT, trade_id TEXT, ts REAL, price REAL, size "
                           "INTEGER, side TEXT, market_id TEXT, PRIMARY KEY (exchange_id, trade_id))")
    n = 0
    # buckets of 150k: A 5, B 4, T 6 (the touch ladder's), X 7 (fixed exits), C 2, D 1; one of 400k in D does not count
    for ex, k in (("A", 5), ("B", 4), ("T", 6), ("X", 7), ("C", 2), ("D", 1)):
        for b in range(k):
            n += 1
            eng.store.execute("INSERT INTO t_trades VALUES(?, ?, ?, 0.5, 300000, 'buy', ?)", (ex, f"t{n}", NOW - 3600 * (b + 1), "m" + ex))
    n += 1
    eng.store.execute("INSERT INTO t_trades VALUES('D', ?, ?, 0.5, 800000, 'buy', 'mD')", (f"t{n}", NOW - 30 * 3600))
    assert {ex: n for ex, (n, _v) in eng.sl_bursts(NOW).items()} == {"A": 5, "B": 4, "T": 6, "X": 7, "C": 2, "D": 1}
    c.touch_on, c.touch_ladder = True, True
    eng.touch_list = lambda states, now: {"T": "bid"}
    cfg.unwind.fixed_exits = {"X": [[0.9, 100]]}
    states = {f"m{ex}": _st(ex, k=v) for ex, v in eng._test_centre.items()}
    mk, changed = eng.sl_list(states, eng.sl_state(), NOW)
    assert changed and list(mk) == ["A", "B", "C"] and mk["A"]["c"] == "YES" and mk["B"]["c"] == "NO"
    # 10-05 22:2x A8: nor the mid catcher's markets - B is one: C and D move up; a tie goes to the more cash
    c.mid_markets = ["B"]
    eng.sl_state().pop("list", None)
    mk, _ch = eng.sl_list(states, eng.sl_state(), NOW)
    assert list(mk) == ["A", "C", "D"]
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'standing ladder list (10-05 21:4x A2a)%'")
    assert eng.sl_list(states, eng.sl_state(), NOW + 3600)[1] is False  # recomputed every 6 hours


def test_a2_four_levels_two_points_apart_300_an_order_four_new_a_loop_bids_only_without_stock(cfg, tmp_path):
    eng = _sl_engine(cfg, tmp_path, listed=["L1", "F1"])
    states = {"mL1": _st("L1", k=0.20, bids=[(0.19, 1_000)], asks=[(0.21, 1_000)]),
              "mF1": _st("F1", k=0.90, bids=[(0.89, 1_000)], asks=[(0.91, 1_000)])}
    out = eng.standing_ladder(states, 100_000.0, 50_000.0, NOW)
    got = sorted((i.exchange_id, i.side, i.price, i.qty) for i in _q(out, "sl:e"))
    # L1 first (the list's order): YES bought at 0.18, 0.16, 0.14, 0.12 - 300 of cash each; F1 waits for the next loop
    assert got == [("L1", "bid", 0.12, 2_500), ("L1", "bid", 0.14, 2_142), ("L1", "bid", 0.16, 1_875), ("L1", "bid", 0.18, 1_666)]
    assert not _q(out, "sl:x") and eng._sl_hb["waiting"] == 4 and eng._sl_hb["new_this_loop"] == 4
    # the next loop (L1's resting): F1's NO bought by YES offers at 0.92, 0.94, 0.96, 0.98 (NO at 0.08 ... 0.02)
    rest, meta = [], {}
    for i in _q(out, "sl:e"):
        o, m = _tq(f"o{i.price}", "bid", i.price, i.qty, "L1", i.strategy)
        rest.append(o)
        meta[o.order_id] = m
    states["mL1"] = _st("L1", k=0.20, bids=[(0.19, 1_000)], asks=[(0.21, 1_000)], orders=rest, meta=meta)
    out = eng.standing_ladder(states, 100_000.0, 50_000.0, NOW + 30)
    got = sorted((i.exchange_id, i.side, i.price, i.qty) for i in _q(out, "sl:e"))
    assert got == [("F1", "ask", 0.92, 3_750), ("F1", "ask", 0.94, 5_000), ("F1", "ask", 0.96, 7_500), ("F1", "ask", 0.98, 15_000)]
    assert not [i for i in out if i.kind == "cancel"]  # L1's held as they rest (the hold rule)


def test_a2_each_lot_offered_at_its_entry_plus_a_step_moved_after_12h_if_at_or_over_cost(cfg, tmp_path):
    eng = _sl_engine(cfg, tmp_path, listed=["L1", "F1"])
    st = eng.sl_state()
    st.setdefault("centre_log", {})["L1"] = [[NOW - 20 * 3600, 0.20]]
    st["centre_log"]["F1"] = [[NOW - 20 * 3600, 0.90]]
    _fill(eng, "L1", NOW - 3600, "buy", 0.16, 1_875, "sl:ebb2@0.160")
    _fill(eng, "F1", NOW - 3600, "sell", 0.94, 5_000, "sl:ea2@0.940")  # NO bought at 0.06
    states = {"mL1": _st("L1", k=0.20, bids=[(0.15, 1_000)], asks=[(0.25, 1_000)], position=1_875, avg_cost=0.16),
              "mF1": _st("F1", k=0.90, bids=[(0.85, 1_000)], asks=[(0.97, 1_000)], position=-5_000, avg_cost=0.06)}
    out = eng.standing_ladder(states, 100_000.0, 50_000.0, NOW)
    offers = sorted((i.exchange_id, i.strategy, i.side, i.price, i.qty) for i in _q(out, "sl:x"))
    # YES bought at 0.16: offered at 0.18; NO bought at 0.06 (YES 0.94): bought back as YES at 0.92 (NO sold at 0.08)
    assert offers == [("F1", "sl:xb@0.920", "bid", 0.92, 5_000), ("L1", "sl:xa@0.180", "ask", 0.18, 1_875)]
    # never more offered than held: 1,000 of L1's sold elsewhere - its offer is for 875
    states["mL1"] = _st("L1", k=0.20, bids=[(0.15, 1_000)], asks=[(0.25, 1_000)], position=875, avg_cost=0.16)
    eng._sl_book_c = None
    assert [(i.price, i.qty) for i in _q(eng.standing_ladder(states, 100_000.0, 50_000.0, NOW + 30), "sl:xa")] == [(0.18, 875)]
    # 12 hours on, unfilled: the median then 0.17 is over its cost 0.16 - the offer moves there; F1's median 0.95 means
    # NO at 0.05, under its cost 0.06 - it stays
    st["centre_log"]["L1"].append([NOW + 6 * 3600, 0.17])
    st["centre_log"]["F1"].append([NOW + 6 * 3600, 0.95])
    eng._sl_book_c = None
    bk = eng.sl_book(states, NOW + 12 * 3600)
    assert bk["stock"][("L1", "YES")]["by_exit"] == {0.17: 875.0}
    assert bk["stock"][("F1", "NO")]["by_exit"] == {0.92: 5_000.0}
    # the offer's fill closes the lot: realized +0.02 a share
    _fill(eng, "L1", NOW + 13 * 3600, "sell", 0.17, 875, "sl:xa@0.170")
    eng._sl_book_c = None
    states["mL1"] = _st("L1", k=0.20, position=0.0)
    bk = eng.sl_book(states, NOW + 13 * 3600)
    assert ("L1", "YES") not in bk["stock"] and bk["realized_ex"]["L1"] == pytest.approx(875 * 0.01 + 1_000 * 0.0, abs=1e-6)


def test_a2_caps_and_its_tripwire(cfg, tmp_path):
    eng = _sl_engine(cfg, tmp_path, listed=["L1"])
    # a market's cap: 2% of 100,000 = 2,000 at cost. Stock of 1,900 leaves 100: one order cut to it (555 at 0.18)
    _fill(eng, "L1", NOW - 3600, "buy", 0.19, 10_000, "sl:eb1@0.190")
    states = {"mL1": _st("L1", k=0.20, bids=[(0.15, 1_000)], asks=[(0.25, 1_000)], position=10_000, avg_cost=0.19)}
    out = eng.standing_ladder(states, 100_000.0, 50_000.0, NOW)
    assert [(i.price, i.qty) for i in _q(out, "sl:e")] == [(0.18, 555)]
    assert [(i.price, i.qty) for i in _q(out, "sl:x")] == [(0.21, 10_000)]
    # stock of 1,995 leaves 5: under an order of 25 - every level is off "caps or cash"
    eng1 = _sl_engine(cfg, tmp_path / "a", listed=["L1"])
    _fill(eng1, "L1", NOW - 3600, "buy", 0.19, 10_500, "sl:eb1@0.190")
    states = {"mL1": _st("L1", k=0.20, bids=[(0.15, 1_000)], asks=[(0.25, 1_000)], position=10_500, avg_cost=0.19)}
    out = eng1.standing_ladder(states, 100_000.0, 50_000.0, NOW)
    assert not _q(out, "sl:e") and eng1._sl_hb["markets"]["L1"]["levels"]["b1"] == "off: caps or cash"
    # the tripwire: realized -2,100 (under -2% of 100,000) - the entries stop, said once; the offers stay
    eng2 = _sl_engine(cfg, tmp_path / "b", listed=["L1"])
    _fill(eng2, "L1", NOW - 7200, "buy", 0.30, 30_000, "sl:eb1@0.300")
    _fill(eng2, "L1", NOW - 3600, "sell", 0.23, 30_000, "sl:xa@0.320")
    st2 = {"mL1": _st("L1", k=0.20, bids=[(0.15, 1_000)], asks=[(0.25, 1_000)], position=0.0)}
    out = eng2.standing_ladder(st2, 100_000.0, 50_000.0, NOW)
    assert eng2.sl_state()["stopped"]["realized"] == pytest.approx(-2_100.0) and not _q(out, "sl:e")
    assert len(eng2.store.query("SELECT 1 x FROM events_log WHERE level='WARN' AND msg LIKE 'standing ladder tripwire%'")) == 1


def test_a2_off_and_on_election_night_its_orders_go(cfg, tmp_path):
    eng = _sl_engine(cfg, tmp_path, listed=["L1"])
    o, m = _tq("E1", "bid", 0.18, 1_666, "L1", "sl:eb1@0.180")
    states = {"mL1": _st("L1", k=0.20, orders=[o], meta={"E1": m})}
    cfg.catcher.sl_on = False
    out = eng.standing_ladder(states, 100_000.0, 50_000.0, NOW)
    assert [i.cancel_order_ids for i in out if i.kind == "cancel"] == [["E1"]] and eng._sl_hb is None


def test_a2_the_shared_rules_know_its_orders_and_lots():
    assert "sl:x" in CLOSING
    assert ledger.family("sl:eb1@0.180") == "sl" and pnl_play.NAMES["sl"] == "standing ladder" and "sl" in pnl_play.PLAYS


def test_a2_against_the_live_rules_self_cross_race_guard_admission_and_a3(cfg, tmp_path):
    eng = _sl_engine(cfg, tmp_path, listed=["L1", "L2"], centre={"L1": 0.20, "L2": 0.50})
    # another play's offer rests in L1 at 0.17: the bids at 0.18 would cross it (off, said); 0.16 and under rest
    ox, mx = _tq("U1", "ask", 0.17, 1_000, "L1", "unwind:cheap")
    l1 = _st("L1", k=0.20, bids=[(0.15, 1_000)], asks=[(0.25, 1_000)], position=1_000, avg_cost=0.10, orders=[ox],
             meta={"U1": mx}, race="SEN:ZZ")
    # the race's other leg rests our bid at 0.83: 0.83 + 0.16 = 0.99 breaks 0.98 - 0.16 off too; 0.14 and 0.12 rest
    ob, mb = _tq("C9", "bid", 0.83, 1_000, "L9", "catcher:wall-rb0.830")
    l9 = _st("L9", k=0.80, orders=[ob], meta={"C9": mb}, race="SEN:ZZ")
    out = eng.standing_ladder({"mL1": l1, "mL9": l9}, 100_000.0, 50_000.0, NOW)
    lv = eng._sl_hb["markets"]["L1"]["levels"]
    assert lv["b1"] == "off: cross" and lv["b2"] == "off: race" and lv["b3"][0] == 0.14 and lv["b4"][0] == 0.12
    # the engine's shared guards leave what it sends as it is: no self-cross, the race guard's sums, A3
    ins = list(out)
    assert eng.no_self_cross(list(ins), {"mL1": l1, "mL9": l9}) == ins
    assert eng.race_sum_guard(list(ins), {"mL1": l1, "mL9": l9}) == ins
    assert eng.cap_resting_sells(list(ins), {"mL1": l1, "mL9": l9}) == ins
    # admission: with free cash 200 less our resting buys there (none), an order of 300 would be refused - its level is off
    eng2 = _sl_engine(cfg, tmp_path / "b", listed=["L1"])
    out2 = eng2.standing_ladder({"mL1": _st("L1", k=0.20, bids=[(0.15, 1_000)], asks=[(0.25, 1_000)])}, 100_000.0, 200.0, NOW)
    assert not _q(out2, "sl:e") and eng2._sl_hb["off"].get("L1:b1") == "admission"
