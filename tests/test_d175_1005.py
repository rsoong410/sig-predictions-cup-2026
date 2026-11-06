"""The strategist's orders of 10-05 11:15, item 8 (deploy 175): coverage - in every market with a 300k+ burst inside 5
minutes in the last 72 h whose 6-hour median mid is 0.65+ or 0.35 or under (the mid catcher's markets aside), a favourite
rests YES bids 3 and 6 points under its median and a long shot YES offers as far over it, 2% of bankroll each; a level
is off where it would cross or sit inside an own order or close another play's stock at a loss; a fill's exit rests at
the centre of its fill and moves after 12 hours unfilled; caps 6% a market and 40% in all; its own tripwire."""
import pytest

from sigcup import ledger
from sigcup.strategies.base import Intent

from conftest import make_fv, make_state
from test_catcher_unwind import _tq, engine0

NOW = 1_801_000_000.0


def _cov_engine(cfg, tmp_path, listed=None, centre=None):
    """An engine with coverage on; `listed` {exchange: 'fav' | 'long'} stands in for the tape's list, `centre` {exchange:
    median} for the stored tops."""
    c = cfg.catcher
    c.cov_on, c.cov_levels, c.cov_level_pct, c.cov_market_pct, c.cov_total_pct = True, [3.0, 6.0], 2.0, 6.0, 40.0
    c.cov_trip_pct, c.cov_trip_bid_pct, c.cov_hold_ticks, c.cov_new_per_loop, c.cov_exit_move_h = 3.0, 4.0, 2, 50, 12.0
    c.mid_on, c.mid_markets = False, []
    cfg.risk.race_bid_sum_max, cfg.risk.race_ask_sum_min, cfg.risk.race_closes_exempt = 0.98, 1.02, True
    eng = engine0(cfg, tmp_path)
    eng._one_order, eng._kalshi_bank = 50_000.0, 100_000.0
    eng.store.conn.execute("CREATE TABLE IF NOT EXISTS fill_edges (fill_id TEXT PRIMARY KEY, ts REAL, exchange_id TEXT, "
                           "market_id TEXT, side TEXT, price REAL, qty REAL, fv REAL, edge REAL, rule TEXT, locked REAL)")
    eng._test_centre = dict(centre or {"F1": 0.90, "L1": 0.20})
    eng.mid_median = lambda ex, n: (eng._test_centre[ex], 360) if ex in eng._test_centre else None
    if listed is not None:
        st = eng.cov_state()
        st["list"] = {"at": NOW - 60.0, "markets": {ex: {"cls": cls, "burst": 400_000, "burst_at": NOW - 3_600,
                                                         "median": eng._test_centre[ex]} for ex, cls in listed.items()}}
    return eng


def _st(ex="F1", k=None, bids=None, asks=None, position=0.0, avg_cost=None, orders=(), meta=None, race=None):
    k = (0.90 if ex.startswith("F") else 0.20) if k is None else k
    ms = make_state(make_fv(k), bids=list(bids if bids is not None else [(round(k - 0.02, 3), 1_000)]),
                    asks=list(asks if asks is not None else [(round(k + 0.02, 3), 1_000)]), mid="m" + ex, ex=ex,
                    position=position, avg_cost=avg_cost, orders=list(orders), meta=meta or {})
    ms.race_key = race or ("r" + ex)
    return ms


def _cfill(eng, ex, ts, side, px, q, tag):
    n = eng.store.one("SELECT COUNT(*) n FROM fill_edges")["n"]
    eng.store.execute("INSERT INTO fill_edges(fill_id, ts, exchange_id, side, price, qty, rule) VALUES(?, ?, ?, ?, ?, ?, ?)",
                      (f"cf{n}", ts, ex, side, px, q, f"{tag}: coverage"))
    eng._cov_book_c = None


def _set_centre(eng, ex, c, at):
    st = eng.cov_state()
    st.setdefault("centres", {})[ex] = {"c": c, "at": at, "n": 360}
    st.setdefault("centre_log", {}).setdefault(ex, []).append([at, c])
    eng._test_centre[ex] = c
    eng._cov_book_c = None


def _q(out, pre):
    return [i for i in out if i.kind == "quote" and i.strategy.startswith(pre)]


def _lot(eng, lid, ex, side, entry, q, origin="catcher:wall-ca0.950"):
    ledger.ensure(eng.store)
    eng.store.execute("INSERT INTO lot_ledger(lot_id, exchange_id, side, entry, opened_at, q_first, q_now, first_seen, "
                      "last_seen, gone_at, origin, order_id) VALUES(?, ?, ?, ?, 0, ?, ?, 0, 0, NULL, ?, 'o')",
                      (lid, ex, side, entry, q, q, origin))


def test_d175_the_list_is_every_market_with_a_300k_burst_and_a_median_outside_the_middle(cfg, tmp_path):
    cfg.catcher.mid_on, cfg.catcher.mid_markets = True, ["M9"]
    cfg.catcher.no_bid_markets = ["N7"]
    eng = _cov_engine(cfg, tmp_path, centre={"F1": 0.90, "F2": 0.80, "L1": 0.20, "X1": 0.50, "M9": 0.70, "N7": 0.15, "E1": 0.65,
                                             "E2": 0.35})
    cfg.catcher.mid_on, cfg.catcher.mid_markets = True, ["M9"]  # (the helper cleared them)
    eng.store.conn.execute("CREATE TABLE IF NOT EXISTS t_trades (exchange_id TEXT, trade_id TEXT, ts REAL, price REAL, "
                           "size REAL, side TEXT, market_id TEXT)")
    rows = [("F1", NOW - 9_000, 0.90, 200_000), ("F1", NOW - 8_800, 0.90, 150_000),   # 315,000 inside 200 s
            ("F2", NOW - 9_000, 0.80, 200_000), ("F2", NOW - 8_640, 0.80, 200_000),   # 160,000 twice, 6 minutes apart
            ("L1", NOW - 5_000, 0.20, 900_000), ("L1", NOW - 4_701, 0.20, 700_000),   # 320,000 inside 299 s
            ("X1", NOW - 4_000, 0.50, 800_000),                                       # a burst, but a median in the middle
            ("M9", NOW - 3_000, 0.70, 600_000),                                       # the mid catcher's market
            ("N7", NOW - 3_000, 0.15, 3_000_000),                                     # a no-bid market (1077)
            ("E1", NOW - 2_000, 0.65, 500_000), ("E2", NOW - 2_000, 0.35, 900_000),   # medians on the lines: in
            ("F1", NOW - 73 * 3600, 0.90, 900_000)]                                   # older than 72 h: not read
    eng.store.conn.executemany("INSERT INTO t_trades(exchange_id, trade_id, ts, price, size) VALUES(?, ?, ?, ?, ?)",
                               [(r[0], f"t{n}", r[1], r[2], r[3]) for n, r in enumerate(rows)])
    b = eng.cov_bursts(NOW)
    assert b["F1"] == (pytest.approx(315_000.0), NOW - 8_800) and b["F2"][0] == pytest.approx(160_000.0)
    assert b["L1"][0] == pytest.approx(320_000.0)
    states = {"m" + ex: _st(ex, k=0.5) for ex in ("F1", "F2", "L1", "X1", "M9", "N7", "E1", "E2")}
    st = eng.cov_state()
    mk, changed = eng.cov_list(states, st, NOW)
    assert changed and {ex: d["cls"] for ex, d in mk.items()} == {"F1": "fav", "L1": "long", "E1": "fav", "E2": "long"}
    assert mk["F1"]["burst"] == 315_000 and mk["F1"]["median"] == 0.90
    ev = eng.store.query("SELECT msg FROM events_log WHERE msg LIKE 'coverage list (10-05 item 8a): 2 favourites and 2 long shots%'")
    assert len(ev) == 1 and "M9" in ev[0]["msg"] and "N7" in ev[0]["msg"]  # (named as left out)
    # the list stands for 6 hours whatever the medians do, then it is read again
    eng._test_centre["F1"] = 0.50
    assert eng.cov_list(states, st, NOW + 3_600) == (mk, False)
    mk2, changed = eng.cov_list(states, st, NOW + 21_600)
    assert changed and "F1" not in mk2 and len(st["list_log"]) == 2
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'coverage list%gone [''F1'']%'")


def test_d175_a_favourite_rests_bids_under_its_median_and_a_long_shot_offers_over_it(cfg, tmp_path):
    eng = _cov_engine(cfg, tmp_path, listed={"F1": "fav", "L1": "long"})
    states = {"mF1": _st("F1"), "mL1": _st("L1")}
    out = eng.coverage(states, 100_000.0, 50_000.0, NOW)
    q = {i.strategy: i for i in _q(out, "cov:e")}
    assert set(q) == {"cov:eb03@0.870", "cov:eb06@0.840", "cov:ea03@0.230", "cov:ea06@0.260"}
    assert q["cov:eb03@0.870"].side == "bid" and q["cov:eb03@0.870"].qty == int(2_000 / 0.87)  # 2% of bankroll each
    assert q["cov:eb06@0.840"].qty == int(2_000 / 0.84)
    assert q["cov:ea03@0.230"].side == "ask" and q["cov:ea03@0.230"].qty == int(2_000 / 0.77)  # NO bought at 0.77
    assert q["cov:ea06@0.260"].qty == int(2_000 / 0.74)
    hb = eng._cov_hb
    assert hb["entries"] == {"bid": 2, "ask": 2} and hb["n_markets"] == [1, 1] and hb["entries_cash"] == pytest.approx(8_000, abs=4)
    assert hb["markets"]["F1"]["cls"] == "fav" and hb["markets"]["F1"]["levels"]["b03"] == [0.87, int(2_000 / 0.87)]
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'coverage (10-05 item 8): the play starts%'")
    # resting: kept. The hold rule: a centre one point up is two ticks - the orders stay; two points up moves them
    o1, m1 = _tq("B3", "bid", 0.87, 2298, "F1", "cov:eb03@0.870")
    o2, m2 = _tq("B6", "bid", 0.84, 2380, "F1", "cov:eb06@0.840")
    rest = dict(orders=[o1, o2], meta={"B3": m1, "B6": m2})
    assert _q(eng.coverage({"mF1": _st("F1", **rest)}, 100_000.0, 50_000.0, NOW + 30), "cov:e") == []
    eng._test_centre["F1"] = 0.91
    assert _q(eng.coverage({"mF1": _st("F1", **rest)}, 100_000.0, 50_000.0, NOW + 1_801), "cov:e") == []
    assert eng.cov_state()["centres"]["F1"]["c"] == 0.91
    eng._test_centre["F1"] = 0.92
    out = eng.coverage({"mF1": _st("F1", k=0.92, **rest)}, 100_000.0, 50_000.0, NOW + 3_700)
    q = {i.strategy: i for i in _q(out, "cov:e")}
    assert set(q) == {"cov:eb03@0.890", "cov:eb06@0.860"} and q["cov:eb03@0.890"].cancel_order_ids == ["B3"]
    # a market off the list with no stock of the play: its orders go
    eng.cov_state()["list"]["markets"].pop("F1")
    out = eng.coverage({"mF1": _st("F1", **rest)}, 100_000.0, 50_000.0, NOW + 3_730)
    assert sorted(x for i in out for x in i.cancel_order_ids) == ["B3", "B6"]
    # the others' offer under a bid's price: the bid rests one tick under it, never crossing
    eng2 = _cov_engine(cfg, tmp_path / "b", listed={"F1": "fav"})
    out = eng2.coverage({"mF1": _st("F1", asks=[(0.86, 500)], bids=[(0.80, 500)])}, 100_000.0, 50_000.0, NOW)
    assert sorted(i.price for i in _q(out, "cov:eb")) == [0.84, 0.855]
    # no fresh Kalshi price: no entries; switched off: every order of the play goes
    stale = _st("F1", **rest)
    stale.fv.stale = True
    out = eng2.coverage({"mF1": stale}, 100_000.0, 50_000.0, NOW + 30)
    assert _q(out, "cov:e") == [] and sorted(x for i in out for x in i.cancel_order_ids) == ["B3", "B6"]
    cfg.catcher.cov_on = False
    out = eng2.coverage({"mF1": _st("F1", **rest)}, 100_000.0, 50_000.0, NOW + 60)
    assert sorted(x for i in out for x in i.cancel_order_ids) == ["B3", "B6"] and eng2._cov_hb is None


def test_d175_a_level_is_off_where_it_would_cross_or_sit_inside_an_own_order(cfg, tmp_path):
    eng = _cov_engine(cfg, tmp_path, listed={"F1": "fav", "L1": "long"})
    # an own offer of another play at 0.86 in the favourite: the bid at 0.87 would cross it; 0.84 does not
    oa, ma = _tq("A1", "ask", 0.86, 5_000, "F1", "catcher:wall-ca0.860")
    out = eng.coverage({"mF1": _st("F1", orders=[oa], meta={"A1": ma})}, 100_000.0, 50_000.0, NOW)
    assert {i.strategy for i in _q(out, "cov:e")} == {"cov:eb06@0.840"}
    assert eng._cov_hb["markets"]["F1"]["levels"]["b03"] == "off: cross" and eng._cov_hb["off"] == {"F1:b03": "cross"}
    assert len(eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'coverage level off: F1 bid 3 pts under its centre "
                               "0.9000 = 0.870 would cross an own offer at 0.860%'")) == 1
    eng.coverage({"mF1": _st("F1", orders=[oa], meta={"A1": ma})}, 100_000.0, 50_000.0, NOW + 30)
    assert len(eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'coverage level off%'")) == 1  # once in 30 minutes
    # an own bid of another play at 0.85 (the exit of NO it holds, bought at 0.10): 0.87 would sit inside it - off; 0.84 is
    # behind it, and its fill would close that NO at 0.16, a gain - on
    eng2 = _cov_engine(cfg, tmp_path / "b", listed={"F1": "fav", "L1": "long"})
    _lot(eng2, "N1", "F1", "NO", 0.10, 5_000)
    ob, mb = _tq("U1", "bid", 0.85, 5_000, "F1", "unwind:exit")
    held = _st("F1", position=-5_000, avg_cost=0.10, orders=[ob], meta={"U1": mb})
    out = eng2.coverage({"mF1": held}, 100_000.0, 50_000.0, NOW)
    assert {i.strategy for i in _q(out, "cov:e")} == {"cov:eb06@0.840"}
    assert eng2._cov_hb["markets"]["F1"]["levels"]["b03"] == "off: inside"
    assert eng2.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'coverage level off: F1 bid 3 pts%would sit inside an "
                            "own exit bid at 0.850%'")
    # a deep entry of another play on the same side (a monster ladder's bid at 0.50) is not an exit: both levels rest
    om, mm = _tq("M1", "bid", 0.50, 2_307, "F1", "monster:b0.50")
    eng5 = _cov_engine(cfg, tmp_path / "e", listed={"F1": "fav"})
    out = eng5.coverage({"mF1": _st("F1", orders=[om], meta={"M1": mm})}, 100_000.0, 50_000.0, NOW)
    assert {i.strategy for i in _q(out, "cov:e")} == {"cov:eb03@0.870", "cov:eb06@0.840"} and eng5._cov_hb["off"] == {}
    # a resting order of the play that an own order has since come to cross is not held: it goes
    o3, m3 = _tq("B3", "bid", 0.87, 2298, "F1", "cov:eb03@0.870")
    out = eng.coverage({"mF1": _st("F1", orders=[oa, o3], meta={"A1": ma, "B3": m3})}, 100_000.0, 50_000.0, NOW + 60)
    assert ["B3"] in [i.cancel_order_ids for i in out if i.kind == "cancel"]
    # the long shot: an own offer of another play at 0.30 (YES it holds, bought at 0.15) - both levels would sit inside it
    _lot(eng2, "Y1", "L1", "YES", 0.15, 4_000, origin="catcher:wall-cb0.150")
    ox, mx = _tq("U2", "ask", 0.30, 4_000, "L1", "unwind:cheap-exit")
    out = eng2.coverage({"mL1": _st("L1", position=4_000, avg_cost=0.15, orders=[ox], meta={"U2": mx})}, 100_000.0, 50_000.0,
                        NOW + 90)
    assert _q(out, "cov:e") == [] and eng2._cov_hb["markets"]["L1"]["levels"] == {"a03": "off: inside", "a06": "off: inside"}
    # the same stock with its offer at 0.22: the play's offers at 0.23 and 0.26 are behind it and sell that YES at a gain
    ox2, mx2 = _tq("U3", "ask", 0.22, 4_000, "L1", "unwind:cheap-exit")
    out = eng2.coverage({"mL1": _st("L1", position=4_000, avg_cost=0.15, orders=[ox2], meta={"U3": mx2})}, 100_000.0,
                        50_000.0, NOW + 120)
    assert {i.strategy for i in _q(out, "cov:e")} == {"cov:ea03@0.230", "cov:ea06@0.260"}
    # the play's own exit is an own order too: a bid at or over it would cross - and its own other level is not "inside"
    eng3 = _cov_engine(cfg, tmp_path / "c", listed={"F1": "fav"})
    _set_centre(eng3, "F1", 0.86, NOW - 1_000)
    _cfill(eng3, "F1", NOW - 600, "buy", 0.83, 1_000, "cov:eb03@0.830")
    eng3._test_centre["F1"] = 0.90  # (read at the next recompute: the centre has risen four points since the fill)
    eng3.cov_state()["centres"]["F1"]["at"] = NOW - 2_000
    oxa, mxa = _tq("X1", "ask", 0.86, 1_000, "F1", "cov:xa@0.860")
    out = eng3.coverage({"mF1": _st("F1", position=1_000, avg_cost=0.83, orders=[oxa], meta={"X1": mxa})}, 100_000.0,
                        50_000.0, NOW)
    assert {i.strategy for i in _q(out, "cov:e")} == {"cov:eb06@0.840"}  # 0.87 would cross the play's own exit at 0.86
    assert eng3._cov_hb["markets"]["F1"]["levels"]["b03"] == "off: cross"


def test_d175_a_fill_that_would_close_another_plays_stock_at_a_loss_is_off_and_at_a_gain_is_that_lots_exit(cfg, tmp_path):
    eng = _cov_engine(cfg, tmp_path, listed={"F1": "fav"})
    # another play holds 5,000 NO bought at 0.15: a bid at 0.87 would close them at 0.13 - a loss: off; 0.84 closes them
    # at 0.16: allowed
    _lot(eng, "N1", "F1", "NO", 0.15, 5_000)
    held = _st("F1", position=-5_000, avg_cost=0.15)
    out = eng.coverage({"mF1": held}, 100_000.0, 50_000.0, NOW)
    assert {i.strategy for i in _q(out, "cov:e")} == {"cov:eb06@0.840"}
    assert eng._cov_hb["markets"]["F1"]["levels"]["b03"] == "off: loss"
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'coverage level off: F1 bid 3 pts%its fill would close "
                           "5,000 NO another play holds (cost 0.1500) at a loss%'")
    # the bid at 0.84 fills 2,000: the platform nets them against the NO - 3,000 NO are left, and the play has no lot of
    # its own from it (the fill was that lot's exit, not a coverage entry)
    _cfill(eng, "F1", NOW + 10, "buy", 0.84, 2_000, "cov:eb06@0.840")
    after = _st("F1", position=-3_000, avg_cost=0.15)
    bk = eng.cov_book({"mF1": after}, NOW + 20)
    assert bk["stock"] == {} and bk["q"] == {} and bk["entries"] == 1 and bk["realized"] == 0.0
    out = eng.coverage({"mF1": after}, 100_000.0, 50_000.0, NOW + 20)
    assert _q(out, "cov:x") == [] and eng._cov_hb["stock_cost"] == 0.0
    # a fill larger than what the other play held: the rest is the play's own lot
    _cfill(eng, "F1", NOW + 30, "buy", 0.84, 4_000, "cov:eb06@0.840")
    own = _st("F1", position=1_000, avg_cost=0.84)
    bk = eng.cov_book({"mF1": own}, NOW + 40)
    assert bk["stock"][("F1", "YES")]["total"] == 1_000 and bk["q"] == {"F1": 1_000}
    # no ledger row for the other play's stock: the position's average cost decides
    eng2 = _cov_engine(cfg, tmp_path / "b", listed={"F1": "fav"})
    out = eng2.coverage({"mF1": _st("F1", position=-5_000, avg_cost=0.12)}, 100_000.0, 50_000.0, NOW)
    assert {i.strategy for i in _q(out, "cov:e")} == {"cov:eb03@0.870", "cov:eb06@0.840"}  # 0.13 and 0.16 against 0.12


def test_d175_a_fills_exit_rests_at_the_centre_of_its_fill_and_moves_after_twelve_hours_unfilled(cfg, tmp_path):
    eng = _cov_engine(cfg, tmp_path, listed={"F1": "fav", "L1": "long"})
    _set_centre(eng, "F1", 0.90, NOW - 1_000)
    _set_centre(eng, "L1", 0.20, NOW - 1_000)
    _cfill(eng, "F1", NOW - 600, "buy", 0.87, 2_298, "cov:eb03@0.870")
    _cfill(eng, "L1", NOW - 600, "sell", 0.23, 2_597, "cov:ea03@0.230")
    f = _st("F1", position=2_298, avg_cost=0.87)
    l_ = _st("L1", position=-2_597, avg_cost=0.77)
    out = eng.coverage({"mF1": f, "mL1": l_}, 100_000.0, 50_000.0, NOW)
    assert sorted((i.strategy, i.side, i.price, i.qty) for i in _q(out, "cov:x")) == [
        ("cov:xa@0.900", "ask", 0.90, 2_298), ("cov:xb@0.200", "bid", 0.20, 2_597)]
    assert eng._cov_hb["fills_by_level"] == {"F1": {"eb03": 2_298.0}, "L1": {"ea03": 2_597.0}}
    assert eng._cov_hb["stock_cost"] == pytest.approx(2_298 * 0.87 + 2_597 * 0.77)
    # a resting exit is left as it is; 11 hours on, with the centre lower, it still rests at the centre of its fill
    oxa, mxa = _tq("XA", "ask", 0.90, 2_298, "F1", "cov:xa@0.900")
    oxb, mxb = _tq("XB", "bid", 0.20, 2_597, "L1", "cov:xb@0.200")
    f = _st("F1", position=2_298, avg_cost=0.87, orders=[oxa], meta={"XA": mxa}, bids=[(0.86, 1_000)], asks=[(0.92, 1_000)])
    l_ = _st("L1", position=-2_597, avg_cost=0.77, orders=[oxb], meta={"XB": mxb})
    _set_centre(eng, "F1", 0.88, NOW + 11 * 3600)
    _set_centre(eng, "L1", 0.24, NOW + 11 * 3600)
    eng.cov_state()["list"]["at"] = NOW + 11 * 3600  # (the list is not the matter here)
    assert _q(eng.coverage({"mF1": f, "mL1": l_}, 100_000.0, 50_000.0, NOW + 11 * 3600 + 30), "cov:x") == []
    # 12 hours after its fill: F1's centre 0.88 is at or above its cost 0.87 - the exit moves there; L1's centre 0.24
    # would sell the NO at 0.76, under its cost 0.77 - it stays
    t12 = NOW - 600 + 12 * 3600 + 5
    out = eng.coverage({"mF1": f, "mL1": l_}, 100_000.0, 50_000.0, t12)
    assert [(i.strategy, i.price, i.qty) for i in _q(out, "cov:x")] == [("cov:xa@0.880", 0.88, 2_298)]
    assert ["XA"] in [i.cancel_order_ids for i in out if i.kind == "cancel"]
    bk = eng.cov_book({"mF1": f, "mL1": l_}, t12)
    assert bk["stock"][("F1", "YES")]["by_exit"] == {0.88: 2_298} and bk["stock"][("F1", "YES")]["moved"] == 2_298
    assert bk["stock"][("L1", "NO")]["by_exit"] == {0.2: 2_597} and bk["stock"][("L1", "NO")]["moved"] == 0
    # the next 12 hours: L1's centre is back at 0.22 (NO at 0.78, over cost) - it moves; F1's is 0.85, under cost - stays
    _set_centre(eng, "F1", 0.85, NOW + 23 * 3600)
    _set_centre(eng, "L1", 0.22, NOW + 23 * 3600)
    eng.cov_state()["list"]["at"] = NOW + 23 * 3600
    t24 = NOW - 600 + 24 * 3600 + 5
    bk = eng.cov_book({"mF1": f, "mL1": l_}, t24)
    assert bk["stock"][("F1", "YES")]["by_exit"] == {0.88: 2_298} and bk["stock"][("L1", "NO")]["by_exit"] == {0.22: 2_597}
    # the moved exit fills: realized against the lot's cost, the stock is gone
    _cfill(eng, "F1", t24 + 10, "sell", 0.88, 2_298, "cov:xa@0.880")
    bk = eng.cov_book({"mF1": _st("F1"), "mL1": l_}, t24 + 20)
    assert ("F1", "YES") not in bk["stock"] and bk["realized"] == pytest.approx(2_298 * 0.01)
    # a market off the list keeps its stock's exit, with no new entry
    eng.cov_state()["list"]["markets"].pop("L1")
    out = eng.coverage({"mL1": _st("L1", position=-2_597, avg_cost=0.77)}, 100_000.0, 50_000.0, t24 + 30)
    assert [(i.strategy, i.qty) for i in _q(out, "cov:x")] == [("cov:xb@0.220", 2_597)] and _q(out, "cov:e") == []
    assert eng._cov_hb["markets"]["L1"]["off"] == "not on the list now"


def test_d175_caps_six_percent_a_market_forty_in_all_and_the_tripwire(cfg, tmp_path):
    eng = _cov_engine(cfg, tmp_path, listed={"F1": "fav", "F2": "fav"}, centre={"F1": 0.90, "F2": 0.80})
    _set_centre(eng, "F1", 0.90, NOW - 1_000)
    _set_centre(eng, "F2", 0.80, NOW - 1_000)
    _cfill(eng, "F1", NOW - 600, "buy", 0.87, 6_000, "cov:eb03@0.870")  # 5,220 of stock in F1: 780 of the 6,000 left
    deep = dict(bids=[(0.88, 100_000)], asks=[(0.92, 100_000)])
    f1 = _st("F1", position=6_000, avg_cost=0.87, **deep)
    out = eng.coverage({"mF1": f1, "mF2": _st("F2", k=0.80)}, 100_000.0, 50_000.0, NOW)
    q = {(i.exchange_id, i.strategy[:8]): i for i in _q(out, "cov:e")}
    assert q[("F1", "cov:eb03")].qty == int(780 / 0.87) and ("F1", "cov:eb06") not in q
    assert eng._cov_hb["markets"]["F1"]["levels"]["b06"] == "off: caps or cash"
    assert q[("F2", "cov:eb03")].qty == int(2_000 / 0.77) and q[("F2", "cov:eb06")].qty == int(2_000 / 0.74)
    # 40% in all: with 39,000 of stock elsewhere an order has 1,000 left
    cfg.catcher.cov_market_pct = 100.0
    _cfill(eng, "F1", NOW - 500, "buy", 0.87, 38_828, "cov:eb03@0.870")  # 44,828 x 0.87 = 39,000
    f1 = _st("F1", position=44_828, avg_cost=0.87, **deep)
    out = eng.coverage({"mF1": f1, "mF2": _st("F2", k=0.80)}, 100_000.0, 50_000.0, NOW + 30)
    q = {(i.exchange_id, i.strategy[:8]): i for i in _q(out, "cov:e")}
    assert q[("F2", "cov:eb03")].qty == int(1_000 / 0.77)
    # the tripwire: realized -3% of bankroll - entries stop and are cancelled, the phone is alerted, the exits stay
    eng2 = _cov_engine(cfg, tmp_path / "b", listed={"F1": "fav"})
    _set_centre(eng2, "F1", 0.90, NOW - 2_000)
    _cfill(eng2, "F1", NOW - 900, "buy", 0.87, 30_500, "cov:eb03@0.870")
    _cfill(eng2, "F1", NOW - 600, "sell", 0.76, 30_000, "cov:xa@0.900")  # -3,300 realized: past -3% of 100,000
    ob, mb = _tq("B6", "bid", 0.84, 2_380, "F1", "cov:eb06@0.840")
    ox, mx = _tq("X1", "ask", 0.90, 500, "F1", "cov:xa@0.900")
    ms = _st("F1", position=500, avg_cost=0.87, orders=[ob, ox], meta={"B6": mb, "X1": mx})
    out = eng2.coverage({"mF1": ms}, 100_000.0, 50_000.0, NOW)
    assert [(i.kind, i.cancel_order_ids) for i in out] == [("cancel", ["B6"])]
    assert eng2.cov_state()["stopped"]["realized"] == pytest.approx(-3_300.0)
    assert len(eng2.store.query("SELECT 1 x FROM events_log WHERE level='WARN' AND msg LIKE 'coverage tripwire: realized%'")) == 1
    eng2.coverage({"mF1": ms}, 100_000.0, 50_000.0, NOW + 30)
    assert len(eng2.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'coverage tripwire%'")) == 1  # sticky, said once
    # the other line: 30,000 YES bought at 0.87 fetch 0.73 from the book - 4,200 under cost, past -4%
    eng3 = _cov_engine(cfg, tmp_path / "c", listed={"F1": "fav"})
    _set_centre(eng3, "F1", 0.90, NOW - 2_000)
    _cfill(eng3, "F1", NOW - 900, "buy", 0.87, 30_000, "cov:eb03@0.870")
    low = _st("F1", position=30_000, avg_cost=0.87, bids=[(0.73, 50_000)], asks=[(0.76, 1_000)])
    out = eng3.coverage({"mF1": low}, 100_000.0, 50_000.0, NOW)
    assert eng3.cov_state()["stopped"]["at_bid"] == pytest.approx(-4_200.0) and not _q(out, "cov:e")
    assert [i.strategy for i in _q(out, "cov:x")] == ["cov:xa@0.900"]


def test_d175_the_race_guard_applies_and_coverage_is_the_first_to_go(cfg, tmp_path):
    eng = _cov_engine(cfg, tmp_path, listed={"F1": "fav"})
    # the long shot of the same race rests an own bid at 0.12: 0.87 + 0.12 = 0.99 breaks the guard's 0.98 - that level is
    # off; 0.84 + 0.12 = 0.96 is inside it
    ob, mb = _tq("C1", "bid", 0.12, 20_000, "L9", "catcher:wall-cb0.120")
    leg = _st("L9", k=0.10, orders=[ob], meta={"C1": mb}, race="GOV:XX")
    out = eng.coverage({"mF1": _st("F1", race="GOV:XX"), "mL9": leg}, 100_000.0, 50_000.0, NOW)
    assert {i.strategy for i in _q(out, "cov:e")} == {"cov:eb06@0.840"}
    assert eng._cov_hb["markets"]["F1"]["levels"]["b03"] == "off: race"
    # the guard itself: where the sum breaks with a new order of the play in it, the play's order is the one held back -
    # whatever the edge per cash says (by that the long shot's bid over Kalshi would go)
    cov = Intent(strategy="cov:eb03@0.870", market_id="mF1", exchange_id="F1", kind="quote", side="bid", price=0.87, qty=100,
                 fv=0.95)
    kept = eng.race_sum_guard([cov], {"mF1": _st("F1", race="GOV:XX"), "mL9": leg})
    assert [i for i in kept if i.kind == "quote"] == [] and not [i for i in kept if i.kind == "cancel"]
    # without the play in the race the guard chooses as before: the least edge per cash goes (the long shot's bid)
    other = Intent(strategy="catcher:wall-rb0.870", market_id="mF1", exchange_id="F1", kind="quote", side="bid", price=0.87,
                   qty=100, fv=0.95)
    kept = eng.race_sum_guard([other], {"mF1": _st("F1", race="GOV:XX"), "mL9": leg})
    assert other in kept and [i.cancel_order_ids for i in kept if i.kind == "cancel"] == [["C1"]]


def test_d175_the_plays_orders_and_lots_are_known_to_the_shared_rules(cfg, tmp_path):
    from sigcup import pnl_play
    from sigcup.executor import CLOSING

    assert ledger.family("cov:eb03@0.870") == "cov" and "cov:xa@0.900".startswith(CLOSING)
    assert pnl_play._play("cov:eb03@0.870") == "cov" and "cov" in pnl_play.PLAYS and pnl_play.NAMES["cov"] == "coverage"
    eng = _cov_engine(cfg, tmp_path, listed={"F1": "fav"})
    # A3: the play's exit counts as a close - with it resting, a new close has only the rest of the stock
    ox, mx = _tq("X1", "ask", 0.90, 600, "F1", "cov:xa@0.900")
    ms = _st("F1", position=1_000, avg_cost=0.85, orders=[ox], meta={"X1": mx})
    new = Intent(strategy="unwind:aged", market_id="mF1", exchange_id="F1", kind="quote", side="ask", price=0.92, qty=1_000)
    out = eng.cap_resting_sells([new], {"mF1": ms})
    assert [(i.strategy, i.qty) for i in out if i.kind == "quote"] == [("unwind:aged", 400)]
    # the portfolio budget leaves the play's orders to its own caps
    bid = Intent(strategy="cov:eb03@0.870", market_id="mF1", exchange_id="F1", kind="quote", side="bid", price=0.87, qty=2_298,
                 fv=0.9)
    assert eng.allocate([bid], {"mF1": _st("F1")}, 100_000.0, cash=10.0) == [bid]


def test_d175_the_generic_closes_and_bank_gains_leave_the_plays_stock_to_its_own_exit(cfg, tmp_path):
    """Engine.plan: a market holding 1,000 YES of which 600 are coverage's - the unwind closes 400 at most, the play 600."""
    cfg.unwind.enabled = True
    eng = _cov_engine(cfg, tmp_path, listed={"F1": "fav"})
    _set_centre(eng, "F1", 0.90, NOW - 1_000)
    _cfill(eng, "F1", NOW - 600, "buy", 0.87, 600, "cov:eb03@0.870")
    ms = _st("F1", position=1_000, avg_cost=0.86)
    out = eng.plan({"mF1": ms}, 100_000.0, 50_000.0, NOW, False)
    sells = [("cov:x" if i.strategy.startswith("cov:x") else "other", i.qty)
             for i in out if i.kind in ("quote", "take") and i.side == "ask" and not i.strategy.startswith("cov:e")]
    assert ("cov:x", 600) in sells
    assert sum(q for s, q in sells if s == "other") <= 400
    assert eng._mid_q == {"F1": 600}
    # bank gains: the play's lot is outside the rule - a position that is all coverage's is not sold by it at +30%
    from test_catcher_unwind import _bank_engine

    eng2 = _bank_engine(cfg, tmp_path / "b")
    cfg.unwind.bank_gain_cheap_pct, cfg.unwind.bank_min_entry = 30.0, 0.0
    _lot(eng2, "C1", "P", "YES", 0.10, 50_000, origin="cov:eb03@0.100")
    _lot(eng2, "C2", "P", "YES", 0.10, 50_000, origin="catcher:wall-cb0.100")
    p = make_state(make_fv(0.01), bids=[(0.14, 200_000)], asks=[(0.15, 1_000)], mid="mP", ex="P", position=100_000, avg_cost=0.10)
    out = eng2.bank_gains({"mP": p}, NOW)
    assert len(out) == 1 and out[0].qty == 50_000  # the cheap side's 50,000 at +40%; coverage's 50,000 stay


def test_d175_a_quote_another_play_places_this_loop_counts_as_an_own_order(cfg, tmp_path):
    eng = _cov_engine(cfg, tmp_path, listed={"F1": "fav"})
    offer = Intent(strategy="catcher:wall-ca0.860", market_id="mF1", exchange_id="F1", kind="quote", side="ask", price=0.86,
                   qty=5_000)
    bid = Intent(strategy="unwind:exit", market_id="mF1", exchange_id="F1", kind="quote", side="bid", price=0.80, qty=500)
    out = eng.coverage({"mF1": _st("F1")}, 100_000.0, 50_000.0, NOW, [offer])
    assert {i.strategy for i in _q(out, "cov:e")} == {"cov:eb06@0.840"}  # 0.87 would cross the offer placed this loop
    out = eng.coverage({"mF1": _st("F1")}, 100_000.0, 50_000.0, NOW + 30, [bid])
    assert _q(out, "cov:e") == [] and eng._cov_hb["off"] == {"F1:b03": "inside", "F1:b06": "inside"}
    deep = Intent(strategy="monster:b0.50", market_id="mF1", exchange_id="F1", kind="quote", side="bid", price=0.50, qty=500)
    out = eng.coverage({"mF1": _st("F1")}, 100_000.0, 50_000.0, NOW + 60, [deep])
    assert len(_q(out, "cov:e")) == 2  # an entry of another play placed this loop is no exit


def test_d175_a_level_the_platform_would_refuse_is_not_sent(cfg, tmp_path):
    """1000 on 10-05: 120,000 NO held, its exit a YES bid of 118,044 at 0.855 = 100,928 of resting buys against 50,000
    of free cash. The platform admits a new opening order only up to free cash less our resting buys there: a coverage
    bid would come back refused every loop. The level is off and logged; with cash enough it rests."""
    eng = _cov_engine(cfg, tmp_path, listed={"F1": "fav"})
    _lot(eng, "N1", "F1", "NO", 0.09, 120_000)
    ox, mx = _tq("U1", "bid", 0.855, 118_044, "F1", "unwind:cheap-rec")
    big = _st("F1", position=-120_000, avg_cost=0.09, orders=[ox], meta={"U1": mx})
    out = eng.coverage({"mF1": big}, 100_000.0, 50_000.0, NOW)
    # 0.87 would sit inside the exit at 0.855; 0.84 is behind it and closes NO at a gain - but the platform would refuse it
    assert _q(out, "cov:e") == [] and eng._cov_hb["off"] == {"F1:b03": "inside", "F1:b06": "admission"}
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'coverage level off: F1 bid 6 pts%would be refused by the "
                           "platform: free cash 50,000 less our resting buys there 100,928%'")
    out = eng.coverage({"mF1": big}, 100_000.0, 104_000.0, NOW + 30)  # free cash 104,000: 3,072 left over the exit's notional
    assert {i.strategy for i in _q(out, "cov:e")} == {"cov:eb06@0.840"}
    # a resting order of the play is not pulled for it (it was admitted when it was placed)
    o6, m6 = _tq("B6", "bid", 0.84, 2_380, "F1", "cov:eb06@0.840")
    out = eng.coverage({"mF1": _st("F1", position=-120_000, avg_cost=0.09, orders=[ox, o6], meta={"U1": mx, "B6": m6})},
                       100_000.0, 50_000.0, NOW + 60)
    assert not [i for i in out if i.kind == "cancel" and "B6" in i.cancel_order_ids] and _q(out, "cov:e") == []
    # the second level counts the first as a resting buy: 5,000 of free cash admits the 2,000 at 0.87 and then not the next
    eng2 = _cov_engine(cfg, tmp_path / "b", listed={"F1": "fav"})
    eng2._one_order = 5_000.0
    out = eng2.coverage({"mF1": _st("F1")}, 100_000.0, 3_500.0, NOW)
    assert {i.strategy for i in _q(out, "cov:e")} == {"cov:eb03@0.870"} and eng2._cov_hb["off"] == {"F1:b06": "admission"}
