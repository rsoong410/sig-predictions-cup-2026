"""The strategist's orders of 10-08 08:3x, item A47 (a) and (c), each off by default:
- catcher.sl_list_cash_lo / sl_list_cash_hours (a): the standing ladder's list is every market with that much of its own
  cash printed in the last hours, with the same markets left out as before and no count limit;
- catcher.sl_busy_mult (c): each entry's cash is sl_order_cash x this inside a busy window."""
from test_a2_1005 import NOW, _q, _sl_engine
from test_catcher_unwind import _tq
from test_d175_1005 import _st


def _trades(eng, rows):
    eng.store.conn.execute("CREATE TABLE IF NOT EXISTS t_trades (exchange_id TEXT, trade_id TEXT, ts REAL, price REAL, size "
                           "INTEGER, side TEXT, market_id TEXT, PRIMARY KEY (exchange_id, trade_id))")
    for n, (ex, ts, px, sz) in enumerate(rows):
        eng.store.execute("INSERT INTO t_trades VALUES(?, ?, ?, ?, ?, 'buy', ?)", (ex, f"t{n}", ts, px, sz, "m" + ex))


def test_a47a_every_market_with_100k_of_its_own_cash_in_24h_no_count_limit(cfg, tmp_path):
    eng = _sl_engine(cfg, tmp_path, centre={"A": 0.20, "B": 0.90, "C": 0.30, "D": 0.60, "T": 0.10, "X": 0.95, "E": 0.40})
    c = cfg.catcher
    c.sl_markets_n, c.sl_list_cash_lo, c.sl_list_cash_hours = 1, 100_000.0, 24.0
    _trades(eng, [("A", NOW - 3_600, 0.5, 300_000),  # 150k in 24 h
                  ("B", NOW - 7_200, 0.9, 120_000),  # 108k
                  ("C", NOW - 25 * 3_600, 0.5, 500_000),  # 250k, but 25 h ago
                  ("D", NOW - 3_600, 0.6, 100_000),  # 60k
                  ("E", NOW - 600, 0.4, 250_000),  # exactly 100k
                  ("T", NOW - 3_600, 0.1, 9_000_000),  # 900k, the touch ladder's
                  ("X", NOW - 3_600, 0.95, 400_000)])  # 380k, fixed exits
    c.touch_on, c.touch_ladder = True, True
    eng.touch_list = lambda states, now: {"T": "bid"}
    cfg.unwind.fixed_exits = {"X": [[0.9, 100]]}
    states = {f"m{ex}": _st(ex, k=v) for ex, v in eng._test_centre.items()}
    mk, changed = eng.sl_list(states, eng.sl_state(), NOW)
    assert changed and list(mk) == ["A", "B", "E"]  # by cash, more than sl_markets_n (1)
    assert mk["A"]["cash"] == 150_000.0 and mk["B"]["c"] == "NO"
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'standing ladder list (10-08 A47a): 3 markets with "
                           "100,000+ of their own cash in 24 h: A 150,000 (YES 0.200)%'")
    c.sl_list_cash_lo = 0.0  # off: the bursts list as built - 72 h of 100-300k buckets, one market
    eng.sl_state().pop("list", None)
    mk, _ch = eng.sl_list(states, eng.sl_state(), NOW)
    assert list(mk) == ["C"]  # (A, B, C and E have one bucket each; C's 250k, 25 h ago, is the most cash)


def test_a47c_entries_one_and_a_half_times_inside_the_busy_window(cfg, tmp_path):
    eng = _sl_engine(cfg, tmp_path, listed=["L1"])
    c = cfg.catcher
    c.busy_windows, c.busy_preload_min = [["11:00", "17:00"]], 30.0
    states = {"mL1": _st("L1", k=0.20, bids=[(0.19, 1_000)], asks=[(0.21, 1_000)])}
    # NOW (2027-01-26 21:46:40 UTC) is 15:46:40 CST: inside the window
    out = eng.standing_ladder(states, 100_000.0, 50_000.0, NOW)
    assert sorted(i.qty for i in _q(out, "sl:e")) == [1_666, 1_875, 2_142, 2_500]  # off: 300 an order
    c.sl_busy_mult = 1.5
    eng2 = _sl_engine(cfg, tmp_path / "x", listed=["L1"])
    out = eng2.standing_ladder(states, 100_000.0, 50_000.0, NOW)
    assert sorted((i.price, i.qty) for i in _q(out, "sl:e")) == [(0.12, 3_750), (0.14, 3_214), (0.16, 2_812), (0.18, 2_500)]
    eng3 = _sl_engine(cfg, tmp_path / "y", listed=["L1"])
    out = eng3.standing_ladder(states, 100_000.0, 50_000.0, NOW + 3 * 3_600)  # 18:46 CST: outside - 300 an order
    assert sorted(i.qty for i in _q(out, "sl:e")) == [1_666, 1_875, 2_142, 2_500]


def test_a47_the_lists_leavers_entries_cancelled_six_a_loop(cfg, tmp_path):
    eng = _sl_engine(cfg, tmp_path, listed=["L1"], centre={"L1": 0.20, "G1": 0.20, "G2": 0.20, "G3": 0.20})
    states = {"mL1": _st("L1", k=0.20, bids=[(0.19, 1_000)], asks=[(0.21, 1_000)])}
    for ex in ("G1", "G2", "G3"):  # three markets off the list, four resting entries each
        od, meta = [], {}
        for k, px in enumerate((0.18, 0.16, 0.14, 0.12), start=1):
            o, m = _tq(f"{ex}e{k}", "bid", px, 1_000, ex, f"sl:eb{k}@{px:.3f}")
            od.append(o)
            meta[o.order_id] = m
        states["m" + ex] = _st(ex, k=0.20, orders=od, meta=meta)

    def gone(out):
        return sorted(x for i in out if i.kind == "cancel" for x in i.cancel_order_ids)

    assert len(gone(eng.standing_ladder(states, 100_000.0, 50_000.0, NOW))) == 12  # off: all at once
    cfg.catcher.sl_unlist_cancel_per_loop = 6
    eng2 = _sl_engine(cfg, tmp_path / "x", listed=["L1"], centre={"L1": 0.20, "G1": 0.20, "G2": 0.20, "G3": 0.20})
    out = eng2.standing_ladder(states, 100_000.0, 50_000.0, NOW)
    assert len(gone(out)) == 6  # six this loop, the rest in the next
    assert any("the rest in the next loops (A47)" in (i.reason or "") for i in out if i.kind == "cancel")


def test_a47c_its_own_windows_11_to_17_and_22_to_24(cfg, tmp_path):
    c = cfg.catcher
    c.busy_windows, c.sl_busy_mult = [["11:00", "17:00"]], 1.5
    c.sl_busy_windows = [["11:00", "17:00"], ["22:00", "24:00"]]
    states = {"mL1": _st("L1", k=0.20, bids=[(0.19, 1_000)], asks=[(0.21, 1_000)])}
    # NOW is 15:46:40 CST: 21:30 is NOW + 20,600 s, 22:30 NOW + 24,200 s, 23:59:30 NOW + 29,570 s, 00:00:30 NOW + 29,630 s
    sizes = {}
    for label, dt in (("15:46", 0), ("21:30", 20_600), ("22:30", 24_200), ("23:59", 29_570), ("00:00", 29_630)):
        eng = _sl_engine(cfg, tmp_path / label.replace(":", ""), listed=["L1"])
        sizes[label] = sorted(i.qty for i in _q(eng.standing_ladder(states, 100_000.0, 50_000.0, NOW + dt), "sl:e"))
    big, small = [2_500, 2_812, 3_214, 3_750], [1_666, 1_875, 2_142, 2_500]
    assert sizes == {"15:46": big, "21:30": small, "22:30": big, "23:59": big, "00:00": small}
    eng = _sl_engine(cfg, tmp_path / "busy", listed=["L1"])
    assert eng.sl_busy_in(NOW + 24_200) and not eng.busy_state(NOW + 24_200)[0]  # (the other plays' window unchanged)
