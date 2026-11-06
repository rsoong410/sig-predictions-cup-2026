"""The strategist's orders of 10-05 11:15, item 7 (deploy 174): the mid catcher's second form - levels 3 and 6 points
from the centre, a level left off only where it is more than 3 points worse than Kalshi's price, no entry that would
close another play's stock at a loss - and the ladder's sweeper count on 50,000 and 100,000 shares."""
from sigcup import ledger

from conftest import make_fv, make_state
from test_mid_1005 import NOW, _mfill, _mid_engine, _mid_state, _q


def _eng174(cfg, tmp_path, **kw):
    eng = _mid_engine(cfg, tmp_path, **kw)
    c = cfg.catcher
    c.mid_levels, c.mid_min_kalshi_pts, c.mid_close_guard = [3.0, 6.0], -3.0, True
    return eng


def _lot(eng, lid, ex, side, entry, q, origin="catcher:wall-cb0.400"):
    ledger.ensure(eng.store)
    eng.store.execute("INSERT INTO lot_ledger(lot_id, exchange_id, side, entry, opened_at, q_first, q_now, first_seen, "
                      "last_seen, gone_at, origin, order_id) VALUES(?, ?, ?, ?, 0, ?, ?, 0, 0, NULL, ?, 'o')",
                      (lid, ex, side, entry, q, q, origin))


def test_d174_levels_three_and_six_and_off_only_more_than_three_points_worse_than_kalshi(cfg, tmp_path):
    eng = _eng174(cfg, tmp_path)
    out = eng.mid_catcher({"mM1": _mid_state()}, 100_000.0, 50_000.0, NOW)
    q = {i.strategy: i for i in _q(out, "mid:e")}
    assert set(q) == {"mid:eb03@0.470", "mid:eb06@0.440", "mid:ea03@0.530", "mid:ea06@0.560"}
    assert q["mid:eb03@0.470"].qty == 4255 and q["mid:ea03@0.530"].qty == 4255  # 2,000 / 0.47 either way
    # Kalshi 0.44: the bid at 0.47 is 3 points worse than Kalshi - not more: it stays (the old rule left both bids off)
    out = eng.mid_catcher({"mM1": _mid_state(k=0.44)}, 100_000.0, 50_000.0, NOW + 30)
    assert {i.strategy for i in _q(out, "mid:e")} == {"mid:eb03@0.470", "mid:eb06@0.440", "mid:ea03@0.530", "mid:ea06@0.560"}
    assert eng._mid_hb["off3"] == []
    # Kalshi 0.43: 0.47 is 4 points worse - off; 0.44 is 1 point worse - on
    out = eng.mid_catcher({"mM1": _mid_state(k=0.43)}, 100_000.0, 50_000.0, NOW + 60)
    assert {i.strategy for i in _q(out, "mid:e")} == {"mid:eb06@0.440", "mid:ea03@0.530", "mid:ea06@0.560"}
    assert eng._mid_hb["markets"]["M1"]["levels"]["b03"] == "off: 3-pt rule" and eng._mid_hb["off3"] == ["M1:b03"]
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'mid catcher level off: M1 bid 3 pts under its centre "
                           "0.5000 = 0.470 is more than 3 pts worse than Kalshi 0.430%'")
    # Kalshi 0.40: both bids are more than 3 points worse
    out = eng.mid_catcher({"mM1": _mid_state(k=0.40)}, 100_000.0, 50_000.0, NOW + 90)
    assert {i.strategy for i in _q(out, "mid:e")} == {"mid:ea03@0.530", "mid:ea06@0.560"}
    # Kalshi over the centre: the offers are the ones tested (0.53 is 4 points under 0.57: off; 0.56 one point: on)
    out = eng.mid_catcher({"mM1": _mid_state(k=0.57)}, 100_000.0, 50_000.0, NOW + 120)
    assert {i.strategy for i in _q(out, "mid:e")} == {"mid:eb03@0.470", "mid:eb06@0.440", "mid:ea06@0.560"}
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'mid catcher level back: M1 bid 3 pts%'")


def test_d174_an_entry_that_would_close_another_plays_stock_at_a_loss_is_left_off(cfg, tmp_path):
    eng = _eng174(cfg, tmp_path)
    # another play holds 10,000 NO there that cost 0.55 a share: a YES bid at 0.47 would close them at 0.53 - a loss;
    # one at 0.44 closes them at 0.56 - a gain: allowed. The offers buy more NO: no close.
    _lot(eng, "L1", "M1", "NO", 0.55, 10_000)
    ms = _mid_state(position=-10_000, avg_cost=0.55)
    out = eng.mid_catcher({"mM1": ms}, 100_000.0, 50_000.0, NOW)
    assert {i.strategy for i in _q(out, "mid:e")} == {"mid:eb06@0.440", "mid:ea03@0.530", "mid:ea06@0.560"}
    assert eng._mid_hb["markets"]["M1"]["levels"]["b03"] == "off: would close other stock at a loss"
    assert len(eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'mid catcher level off: M1 bid at 0.470 would "
                               "close 10,000 NO another play holds (cost 0.55) at a loss%'")) == 1
    eng.mid_catcher({"mM1": ms}, 100_000.0, 50_000.0, NOW + 30)
    assert len(eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'mid catcher level off: M1 bid at%'")) == 1  # once
    # the guard off: as before
    cfg.catcher.mid_close_guard = False
    out = eng.mid_catcher({"mM1": ms}, 100_000.0, 50_000.0, NOW + 60)
    assert "mid:eb03@0.470" in {i.strategy for i in _q(out, "mid:e")}
    cfg.catcher.mid_close_guard = True
    # YES held by another play at 0.55: the offer at 0.53 would sell it under cost - off; 0.56 is over cost - on
    eng2 = _eng174(cfg, tmp_path / "b")
    _lot(eng2, "L2", "M1", "YES", 0.55, 8_000, origin="touch:e-b0.550")
    out = eng2.mid_catcher({"mM1": _mid_state(position=8_000, avg_cost=0.55)}, 100_000.0, 50_000.0, NOW)
    assert {i.strategy for i in _q(out, "mid:e")} == {"mid:eb03@0.470", "mid:eb06@0.440", "mid:ea06@0.560"}
    # no ledger row: the position's average cost decides (0.50: the offer at 0.53 is over it)
    eng3 = _eng174(cfg, tmp_path / "c")
    out = eng3.mid_catcher({"mM1": _mid_state(position=8_000, avg_cost=0.50)}, 100_000.0, 50_000.0, NOW)
    assert len(_q(out, "mid:e")) == 4
    # the play's own stock is not another play's: 4,000 YES it bought at 0.47 itself, and nothing else held
    eng4 = _eng174(cfg, tmp_path / "d")
    eng4.mid_catcher({"mM1": _mid_state()}, 100_000.0, 50_000.0, NOW)
    _mfill(eng4, "M1", NOW + 10, "buy", 0.47, 4_000, "mid:eb03@0.470")
    _lot(eng4, "L4", "M1", "YES", 0.47, 4_000, origin="mid:eb03@0.470")
    out = eng4.mid_catcher({"mM1": _mid_state(position=4_000, avg_cost=0.47)}, 100_000.0, 50_000.0, NOW + 30)
    assert {i.strategy for i in _q(out, "mid:ea")} == {"mid:ea03@0.530", "mid:ea06@0.560"}
    assert [i.strategy for i in _q(out, "mid:x")] == ["mid:xa@0.500"]


def test_d174_the_sweeper_count_uses_the_configured_sizes(cfg, tmp_path):
    eng = _mid_engine(cfg, tmp_path)
    c = cfg.catcher
    eng.store.conn.execute("CREATE TABLE IF NOT EXISTS t_trades (exchange_id TEXT, trade_id TEXT, ts REAL, price REAL, "
                           "size REAL, side TEXT, market_id TEXT)")
    rows = [("A", "a1", NOW - 600, 0.05, 30_000), ("A", "a2", NOW - 500, 0.05, 20_000), ("A", "a3", NOW - 500, 0.055, 30_300),
            ("B", "b1", NOW - 400, 0.05, 100_900), ("B", "b2", NOW - 300, 0.05, 60_000), ("B", "b3", NOW - 200, 0.05, 101_100)]
    eng.store.conn.executemany("INSERT INTO t_trades(exchange_id, trade_id, ts, price, size) VALUES(?,?,?,?,?)", rows)
    a = make_state(make_fv(0.05), bids=[(0.05, 1_000)], asks=[(0.06, 1_000)], mid="mA", ex="A")
    assert c.touch_sweeper_sizes == [30000.0, 60000.0]  # the default: as before
    assert eng._touch_rank({"mA": a}, NOW)[1] == {"A": 1, "B": 1}  # A's 30,000 and B's 60,000
    c.touch_sweeper_sizes = [50_000.0, 100_000.0]
    # A's two prints of one moment sum to 50,300 (within 1% of 50,000); B's 100,900 counts, 101,100 does not
    assert eng._touch_rank({"mA": a}, NOW)[1] == {"A": 1, "B": 1}
    c.touch_sweeper_sizes = []
    assert eng._touch_rank({"mA": a}, NOW)[1] == {}


def test_d174_an_entry_resting_on_a_level_the_play_no_longer_has_goes(cfg, tmp_path):
    from test_catcher_unwind import _tq

    eng = _eng174(cfg, tmp_path)
    o6, m6 = _tq("B6", "bid", 0.44, 4545, "M1", "mid:eb06@0.440")
    o12, m12 = _tq("B12", "bid", 0.38, 5263, "M1", "mid:eb12@0.380")
    a12, n12 = _tq("A12", "ask", 0.62, 5263, "M1", "mid:ea12@0.620")
    ms = _mid_state(orders=[o6, o12, a12], meta={"B6": m6, "B12": m12, "A12": n12})
    out = eng.mid_catcher({"mM1": ms}, 100_000.0, 50_000.0, NOW)
    assert sorted(x for i in out if i.kind == "cancel" for x in i.cancel_order_ids) == ["A12", "B12"]  # the 12-point orders
    assert {i.strategy for i in _q(out, "mid:e")} == {"mid:eb03@0.470", "mid:ea03@0.530", "mid:ea06@0.560"}  # b06 rests
