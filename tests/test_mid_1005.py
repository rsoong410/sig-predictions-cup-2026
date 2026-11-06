"""The strategist's orders of 10-05 (the corrected block), item 6 (deploy 169): the mid catcher - bids 6 and 12 pts under
each market's own 6-hour median mid and offers as far over it, a level left off unless it is 3 pts better than Kalshi,
a lot's exit at the centre of the moment it filled, the Kalshi-move pull, its caps and tripwires - and the fixed exits
of 872's stock."""

import pytest

from sigcup.strategies.base import Intent

from conftest import make_fv, make_state
from test_catcher_unwind import _tq, engine0

NOW = 1_801_000_000.0


def _mid_engine(cfg, tmp_path, markets=("M1",), centre=0.50):
    c = cfg.catcher
    c.mid_on, c.mid_markets, c.mid_levels, c.mid_level_pct, c.mid_min_kalshi_pts = True, list(markets), [6.0, 12.0], 2.0, 3.0
    c.mid_market_pct, c.mid_total_pct, c.mid_trip_pct, c.mid_trip_bid_pct, c.mid_hours, c.mid_hold_ticks = 8.0, 25.0, 2.0, 3.0, 48.0, 2
    c.mid_no_offers = []
    eng = engine0(cfg, tmp_path)
    eng.news_series = lambda states, n: {}
    eng._one_order, eng._kalshi_bank = 50_000.0, 100_000.0
    eng.store.conn.execute("CREATE TABLE IF NOT EXISTS fill_edges (fill_id TEXT PRIMARY KEY, ts REAL, exchange_id TEXT, "
                           "market_id TEXT, side TEXT, price REAL, qty REAL, fv REAL, edge REAL, rule TEXT, locked REAL)")
    eng.mid_median = lambda ex, n: (eng._test_centre, 360)
    eng._test_centre = centre
    return eng


def _set_centre(eng, c, at, ex="M1"):
    """A new centre from `at` on (as the 30-minute recompute would log it)."""
    st = eng.mid_state()
    st.setdefault("centres", {})[ex] = {"c": c, "at": at, "n": 360}
    st.setdefault("centre_log", {}).setdefault(ex, []).append([at, c])
    eng._test_centre = c
    eng._mid_book_c = None


def _mid_state(ex="M1", k=0.50, bids=((0.48, 1_000),), asks=((0.52, 1_000),), position=0.0, avg_cost=None, orders=(), meta=None):
    ms = make_state(make_fv(k), bids=list(bids), asks=list(asks), mid="m" + ex, ex=ex, position=position, avg_cost=avg_cost,
                    orders=list(orders), meta=meta or {})
    ms.race_key = "r" + ex
    return ms


def _mfill(eng, ex, ts, side, px, q, tag):
    n = eng.store.one("SELECT COUNT(*) n FROM fill_edges")["n"]
    eng.store.execute("INSERT INTO fill_edges(fill_id, ts, exchange_id, side, price, qty, rule) VALUES(?, ?, ?, ?, ?, ?, ?)",
                      (f"mf{n}", ts, ex, side, px, q, f"{tag}: mid catcher"))
    eng._mid_book_c = None


def _q(out, pre):
    return [i for i in out if i.kind == "quote" and i.strategy.startswith(pre)]


def _four(ex="M1"):
    o, m = {}, {}
    for oid, side, px, q, tag in (("B6", "bid", 0.44, 4545, "mid:eb06@0.440"), ("B12", "bid", 0.38, 5263, "mid:eb12@0.380"),
                                  ("A6", "ask", 0.56, 4545, "mid:ea06@0.560"), ("A12", "ask", 0.62, 5263, "mid:ea12@0.620")):
        o[oid], m[oid] = _tq(oid, side, px, q, ex, tag)
    return dict(orders=list(o.values()), meta=m)


def test_d169_bids_six_and_twelve_under_the_centre_and_offers_as_far_over_two_percent_each(cfg, tmp_path):
    eng = _mid_engine(cfg, tmp_path)
    out = eng.mid_catcher({"mM1": _mid_state()}, 100_000.0, 50_000.0, NOW)
    q = {i.strategy: i for i in _q(out, "mid:e")}
    assert set(q) == {"mid:eb06@0.440", "mid:eb12@0.380", "mid:ea06@0.560", "mid:ea12@0.620"}
    assert q["mid:eb06@0.440"].side == "bid" and q["mid:eb06@0.440"].qty == 4545  # 2,000 / 0.44
    assert q["mid:eb12@0.380"].qty == 5263 and q["mid:ea06@0.560"].side == "ask" and q["mid:ea06@0.560"].qty == 4545
    assert q["mid:ea12@0.620"].qty == 5263  # NO bought at 0.38
    st = eng.mid_state()
    assert st["start"] == NOW and st["centres"]["M1"]["c"] == 0.50 and st["centre_log"]["M1"] == [[NOW, 0.50]]
    assert eng._mid_hb["entries"] == {"bid": 2, "ask": 2} and eng._mid_hb["markets"]["M1"]["centre"] == 0.50
    rest = _four()
    assert eng.mid_catcher({"mM1": _mid_state(**rest)}, 100_000.0, 50_000.0, NOW + 30) == []  # resting: kept
    # the centre is recomputed every 30 minutes only: a new median is not read before
    eng._test_centre = 0.53
    assert eng.mid_catcher({"mM1": _mid_state(**rest)}, 100_000.0, 50_000.0, NOW + 600) == []
    assert eng.mid_state()["centres"]["M1"]["c"] == 0.50
    # after 30 minutes: one point up is two ticks - the orders stay (item 5's rule); two points up moves them
    eng._test_centre = 0.51
    assert eng.mid_catcher({"mM1": _mid_state(**rest)}, 100_000.0, 50_000.0, NOW + 1_801) == []
    assert eng.mid_state()["centres"]["M1"]["c"] == 0.51
    eng._test_centre = 0.52
    out = eng.mid_catcher({"mM1": _mid_state(bids=[(0.50, 1_000)], asks=[(0.54, 1_000)], **rest)}, 100_000.0, 50_000.0, NOW + 3_700)
    q = {i.strategy: i for i in _q(out, "mid:e")}
    assert set(q) == {"mid:eb06@0.460", "mid:eb12@0.400", "mid:ea06@0.580", "mid:ea12@0.640"}
    assert q["mid:eb06@0.460"].cancel_order_ids == ["B6"]
    # a book that trades through a bid's price: one tick under the others' best offer, never crossing
    eng2 = _mid_engine(cfg, tmp_path / "b")
    out = eng2.mid_catcher({"mM1": _mid_state(asks=[(0.43, 500)], bids=[(0.30, 500)])}, 100_000.0, 50_000.0, NOW)
    assert sorted(i.price for i in _q(out, "mid:eb")) == [0.38, 0.425]
    # free cash too small for an order: none; a market that is not on its list: nothing
    eng2._one_order = 10.0
    assert _q(eng2.mid_catcher({"mM1": _mid_state()}, 100_000.0, 10.0, NOW + 30), "mid:e") == []
    eng2._one_order = 50_000.0
    assert eng2.mid_catcher({"mZ": _mid_state(ex="Z")}, 100_000.0, 50_000.0, NOW + 60) == []


def test_d169_a_level_not_three_points_better_than_kalshi_is_left_off(cfg, tmp_path):
    eng = _mid_engine(cfg, tmp_path)
    out = eng.mid_catcher({"mM1": _mid_state(k=0.46)}, 100_000.0, 50_000.0, NOW)  # Kalshi 4 pts under the centre
    assert {i.strategy for i in _q(out, "mid:e")} == {"mid:eb12@0.380", "mid:ea06@0.560", "mid:ea12@0.620"}
    assert eng._mid_hb["markets"]["M1"]["levels"]["b06"] == "off: 3-pt rule" and eng._mid_hb["off3"] == ["M1:b06"]
    assert len(eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'mid catcher level off: M1 bid 6 pts%'")) == 1
    ob, mb = _tq("B6", "bid", 0.44, 4545, "M1", "mid:eb06@0.440")
    out = eng.mid_catcher({"mM1": _mid_state(k=0.46, orders=[ob], meta={"B6": mb})}, 100_000.0, 50_000.0, NOW + 30)
    assert [i.cancel_order_ids for i in out if i.kind == "cancel"] == [["B6"]]  # a resting one comes off
    assert len(eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'mid catcher level off%'")) == 1  # said once
    out = eng.mid_catcher({"mM1": _mid_state(k=0.50)}, 100_000.0, 50_000.0, NOW + 60)  # Kalshi back: the level returns
    assert "mid:eb06@0.440" in {i.strategy for i in _q(out, "mid:e")} and eng._mid_hb["off3"] == []
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'mid catcher level back: M1 bid 6 pts%'")
    # Kalshi over the centre: the near offer is the one left off
    out = eng.mid_catcher({"mM1": _mid_state(k=0.54)}, 100_000.0, 50_000.0, NOW + 90)
    assert {i.strategy for i in _q(out, "mid:e")} == {"mid:eb06@0.440", "mid:eb12@0.380", "mid:ea12@0.620"}
    # a market whose offers are stood in for by its stock's fixed exits: bids only
    cfg.catcher.mid_no_offers = ["M1"]
    out = eng.mid_catcher({"mM1": _mid_state()}, 100_000.0, 50_000.0, NOW + 120)
    assert {i.strategy for i in _q(out, "mid:e")} == {"mid:eb06@0.440", "mid:eb12@0.380"}
    assert eng._mid_hb["markets"]["M1"]["levels"]["a06"] == "off: its stock's fixed exits"


def test_d169_a_kalshi_move_takes_the_wrong_side_off_until_it_fades(cfg, tmp_path):
    eng = _mid_engine(cfg, tmp_path)
    c = cfg.catcher
    c.news_move_pts, c.news_hold_s, c.news_window_s, c.news_spread_pts = 3.0, 300.0, 3600.0, 3.0
    rest = _four()
    eng.news_series = lambda states, n: {"mM1": [(NOW - 4_000, 0.45, 0.01), (NOW - 400, 0.50, 0.01), (n, 0.50, 0.01)]}
    out = eng.mid_catcher({"mM1": _mid_state(**rest)}, 100_000.0, 50_000.0, NOW)  # a 5-point rise, held: the offers are off
    assert sorted(x for i in out for x in i.cancel_order_ids) == ["A12", "A6"] and all(i.kind == "cancel" and i.priority <= 0 for i in out)
    assert eng.mid_state()["pulls"]["M1"]["dir"] == 1 and eng._mid_hb["markets"]["M1"]["pulled"] == "ask"
    bids = {k: v for k, v in rest["meta"].items() if k.startswith("B")}
    only_bids = dict(orders=[o for o in rest["orders"] if o.order_id in bids], meta=bids)
    assert eng.mid_catcher({"mM1": _mid_state(**only_bids)}, 100_000.0, 50_000.0, NOW + 30) == []  # still off, nothing placed
    assert len(eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'mid catcher pull: M1%'")) == 1
    eng.news_series = lambda states, n: {"mM1": [(NOW - 4_000, 0.50, 0.01), (n, 0.50, 0.01)]}  # the move has left the window
    out = eng.mid_catcher({"mM1": _mid_state(**only_bids)}, 100_000.0, 50_000.0, NOW + 1_000)
    assert sorted(i.strategy for i in _q(out, "mid:e")) == ["mid:ea06@0.560", "mid:ea12@0.620"]  # it fades: the offers return
    st = eng.mid_state()
    assert st["pulls"] == {} and st["pull_log"][0]["end"] == NOW + 1_000
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'mid catcher pull over: M1%'")
    # a fall takes the bids off instead
    eng.news_series = lambda states, n: {"mM1": [(NOW - 3_000, 0.55, 0.01), (NOW + 700, 0.50, 0.01), (n, 0.50, 0.01)]}
    out = eng.mid_catcher({"mM1": _mid_state(**rest)}, 100_000.0, 50_000.0, NOW + 1_100)
    assert sorted(x for i in out for x in i.cancel_order_ids) == ["B12", "B6"]


def test_d169_a_lots_exit_rests_at_the_centre_of_the_moment_it_filled(cfg, tmp_path):
    eng = _mid_engine(cfg, tmp_path)
    _set_centre(eng, 0.50, NOW - 1_000)
    _mfill(eng, "M1", NOW - 600, "buy", 0.44, 4_545, "mid:eb06@0.440")
    ms = _mid_state(position=4_545, avg_cost=0.44)
    out = eng.mid_catcher({"mM1": ms}, 100_000.0, 50_000.0, NOW)
    assert [(i.strategy, i.side, i.price, i.qty) for i in _q(out, "mid:x")] == [("mid:xa@0.500", "ask", 0.50, 4_545)]
    assert eng.mid_book({"mM1": ms}, NOW)["q"] == {"M1": 4_545}
    assert eng._mid_hb["fills_by_level"] == {"M1": {"eb06": 4_545.0}}
    # the centre moves two points down; a second fill comes after it: its own exit at the new centre, the first untouched
    ox, mx = _tq("X1", "ask", 0.50, 4_545, "M1", "mid:xa@0.500")
    _set_centre(eng, 0.48, NOW + 5)
    _mfill(eng, "M1", NOW + 10, "buy", 0.42, 1_000, "mid:eb06@0.420")
    ms2 = _mid_state(position=5_545, avg_cost=0.44, orders=[ox], meta={"X1": mx}, bids=[(0.46, 1_000)], asks=[(0.50, 9_000)])
    out = eng.mid_catcher({"mM1": ms2}, 100_000.0, 50_000.0, NOW + 20)
    assert [(i.strategy, i.price, i.qty, i.cancel_order_ids) for i in _q(out, "mid:x")] == [("mid:xa@0.480", 0.48, 1_000, [])]
    bk = eng.mid_book({"mM1": ms2}, NOW + 20)
    assert bk["stock"][("M1", "YES")]["by_exit"] == {0.5: 4_545, 0.48: 1_000}
    # the second lot's exit fills: it closes that lot (0.48 - 0.42 a share), the first lot keeps its exit at 0.50
    ox2, mx2 = _tq("X2", "ask", 0.48, 1_000, "M1", "mid:xa@0.480")
    _mfill(eng, "M1", NOW + 30, "sell", 0.48, 1_000, "mid:xa@0.480")
    ms3 = _mid_state(position=4_545, avg_cost=0.44, orders=[ox], meta={"X1": mx}, bids=[(0.46, 1_000)], asks=[(0.50, 9_000)])
    bk = eng.mid_book({"mM1": ms3}, NOW + 40)
    assert bk["stock"][("M1", "YES")]["by_exit"] == {0.5: 4_545} and bk["realized"] == pytest.approx(60.0)
    assert _q(eng.mid_catcher({"mM1": ms3}, 100_000.0, 50_000.0, NOW + 40), "mid:x") == []
    # the stock sold by another order: the exit shrinks to what is held (never past the stock)
    less = _mid_state(position=2_000, avg_cost=0.44, orders=[ox], meta={"X1": mx}, bids=[(0.46, 1_000)], asks=[(0.50, 9_000)])
    out = eng.mid_catcher({"mM1": less}, 100_000.0, 50_000.0, NOW + 60)
    assert [(i.qty, i.cancel_order_ids) for i in _q(out, "mid:x")] == [(2_000, ["X1"])]
    # the book bid at or over a lot's exit price: the exit rests one tick over the bid
    high = _mid_state(position=4_545, avg_cost=0.44, bids=[(0.51, 1_000)], asks=[(0.53, 1_000)])
    out = eng.mid_catcher({"mM1": high}, 100_000.0, 50_000.0, NOW + 80)
    assert [(i.strategy, i.price) for i in _q(out, "mid:x")] == [("mid:xa@0.500", 0.515)]
    # an offer filled where we held no YES: NO stock at 1 - 0.56, its exit a YES bid at the centre of that moment
    eng3 = _mid_engine(cfg, tmp_path / "c")
    _set_centre(eng3, 0.50, NOW - 1_000)
    _mfill(eng3, "M1", NOW - 90, "sell", 0.56, 1_000, "mid:ea06@0.560")
    out = eng3.mid_catcher({"mM1": _mid_state(position=-1_000, avg_cost=0.44)}, 100_000.0, 50_000.0, NOW)
    assert [(i.strategy, i.side, i.price, i.qty) for i in _q(out, "mid:x")] == [("mid:xb@0.500", "bid", 0.50, 1_000)]
    # a bid's fill while the play holds NO there closes that NO first (the platform nets them): 0.44 - 0.44 realized
    _mfill(eng3, "M1", NOW + 5, "buy", 0.44, 1_000, "mid:eb06@0.440")
    bk = eng3.mid_book({"mM1": _mid_state()}, NOW + 10)
    assert bk["stock"] == {} and bk["realized"] == pytest.approx(1_000 * (0.56 - 0.44))


def test_d169_tripwires_test_end_and_the_off_switch(cfg, tmp_path):
    eng = _mid_engine(cfg, tmp_path)
    _set_centre(eng, 0.50, NOW - 2_000)
    ob, mb = _tq("B6", "bid", 0.44, 4545, "M1", "mid:eb06@0.440")
    ox, mx = _tq("X1", "ask", 0.50, 500, "M1", "mid:xa@0.500")
    _mfill(eng, "M1", NOW - 900, "buy", 0.44, 30_500, "mid:eb06@0.440")
    _mfill(eng, "M1", NOW - 600, "sell", 0.37, 30_000, "mid:xa@0.500")  # -2,100 realized: past -2% of 100,000
    ms = _mid_state(position=500, avg_cost=0.44, orders=[ob, ox], meta={"B6": mb, "X1": mx})
    out = eng.mid_catcher({"mM1": ms}, 100_000.0, 50_000.0, NOW)
    assert [(i.kind, i.cancel_order_ids) for i in out] == [("cancel", ["B6"])]  # entries go, the exit stays
    assert eng.mid_state()["stopped"]["realized"] == pytest.approx(-2_100.0)
    assert len(eng.store.query("SELECT 1 x FROM events_log WHERE level='WARN' AND msg LIKE 'mid catcher tripwire: realized%'")) == 1
    later = _mid_state(position=500, avg_cost=0.44, orders=[ox], meta={"X1": mx})
    assert eng.mid_catcher({"mM1": later}, 100_000.0, 50_000.0, NOW + 30) == []
    assert len(eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'mid catcher tripwire%'")) == 1  # sticky, said once
    # the other line: open stock at bid for our size - 30,000 YES bought at 0.44 fetch 0.33 from the book: -3,300
    eng_b = _mid_engine(cfg, tmp_path / "bid")
    _set_centre(eng_b, 0.50, NOW - 2_000)
    _mfill(eng_b, "M1", NOW - 900, "buy", 0.44, 30_000, "mid:eb06@0.440")
    low = _mid_state(position=30_000, avg_cost=0.44, bids=[(0.33, 50_000)], asks=[(0.36, 1_000)], orders=[ob], meta={"B6": mb})
    out = eng_b.mid_catcher({"mM1": low}, 100_000.0, 50_000.0, NOW)
    assert eng_b.mid_state()["stopped"]["at_bid"] == pytest.approx(-3_300.0)
    assert ["B6"] in [i.cancel_order_ids for i in out if i.kind == "cancel"]
    assert [i.strategy for i in _q(out, "mid:x")] == ["mid:xa@0.500"] and not _q(out, "mid:e")  # the exit is still placed
    assert eng_b.store.query("SELECT 1 x FROM events_log WHERE level='WARN' AND msg LIKE 'mid catcher tripwire: at bid%'")
    # another engine: the 48 hours are over - no entries, the exits stay
    eng2 = _mid_engine(cfg, tmp_path / "b")
    eng2.mid_state()["start"] = NOW - 49 * 3600
    out = eng2.mid_catcher({"mM1": _mid_state(orders=[ob], meta={"B6": mb})}, 100_000.0, 50_000.0, NOW)
    assert ["B6"] in [i.cancel_order_ids for i in out] and not _q(out, "mid:e") and eng2.mid_state().get("ended") == NOW
    # switched off: every order of the play goes
    cfg.catcher.mid_on = False
    out = eng2.mid_catcher({"mM1": _mid_state(orders=[ob, ox], meta={"B6": mb, "X1": mx})}, 100_000.0, 50_000.0, NOW + 30)
    assert sorted(x for i in out for x in i.cancel_order_ids) == ["B6", "X1"] and eng2._mid_hb is None
    assert eng2.mid_book({}, NOW + 31)["q"] == {}


def test_d169_caps_eight_percent_a_market_and_twenty_five_in_all(cfg, tmp_path):
    eng = _mid_engine(cfg, tmp_path, markets=("M1", "M2"))
    _set_centre(eng, 0.50, NOW - 2_000)
    _set_centre(eng, 0.50, NOW - 2_000, ex="M2")
    _mfill(eng, "M1", NOW - 600, "buy", 0.44, 16_000, "mid:eb06@0.440")  # 7,040 of YES stock in M1
    _mfill(eng, "M2", NOW - 500, "sell", 0.56, 39_000, "mid:ea06@0.560")  # 17,160 of NO stock in M2: 24,200 in all
    deep = dict(bids=[(0.48, 100_000)], asks=[(0.52, 100_000)])  # (books deep enough to value the stock near its cost)
    st = {"mM1": _mid_state(position=16_000, avg_cost=0.44, **deep),
          "mM2": _mid_state(ex="M2", position=-39_000, avg_cost=0.44, **deep)}
    out = eng.mid_catcher(st, 100_000.0, 50_000.0, NOW)
    q = {(i.exchange_id, i.strategy[:8]): i for i in _q(out, "mid:e")}
    # M1: the market's 8,000 less its 7,040 leaves 960 a side, and the 25,000 total less 24,200 leaves 800 an order
    assert q[("M1", "mid:eb06")].qty == int(800 / 0.44) and q[("M1", "mid:ea06")].qty == int(800 / 0.44)
    assert q[("M1", "mid:eb12")].qty == int(160 / 0.38)  # what the market's 8% has left after the nearer level
    assert not [k for k in q if k[0] == "M2"]  # its stock is past the market's 8%
    assert eng._mid_hb["markets"]["M2"]["levels"]["b06"] == "off: caps or cash"
    assert eng._mid_hb["stock_cost"] == pytest.approx(24_200.0)


def test_d169_the_centre_is_the_median_of_the_mid_in_force_each_minute(cfg, tmp_path):
    cfg.catcher.mid_on, cfg.catcher.mid_centre_hours = True, 6.0
    eng = engine0(cfg, tmp_path)
    eng.store.conn.execute("CREATE TABLE IF NOT EXISTS t_book_top (ts REAL, exchange_id TEXT, market_id TEXT, best_bid REAL, "
                           "best_ask REAL, last REAL, spread REAL, source TEXT)")
    rows = [(NOW - 7 * 3600, 0.48, 0.49),          # in force when the window starts: 0.485 for 4 hours
            (NOW - 2 * 3600, 0.50, 0.51),          # then 0.505 for 2 hours less 10 minutes
            (NOW - 600, 0.60, None),               # a one-sided book: those minutes have no mid
            (NOW - 300, 0.52, 0.53)]               # 0.525 for the last 5 minutes
    for ts, bb, ba in rows:
        eng.store.execute("INSERT INTO t_book_top(ts, exchange_id, market_id, best_bid, best_ask) VALUES(?, 'M1', 'mM1', ?, ?)",
                          (ts, bb, ba))
    med, n = eng.mid_median("M1", NOW)
    assert med == pytest.approx(0.485) and 350 <= n <= 356  # 240 minutes at 0.485, 110 at 0.505, 5 at 0.525
    assert eng.mid_median("ZZ", NOW) is None  # no stored tops: no centre
    assert eng._mid_centre_at([[100.0, 0.50], [200.0, 0.48]], 150.0, None) == 0.50
    assert eng._mid_centre_at([[100.0, 0.50], [200.0, 0.48]], 250.0, None) == 0.48
    assert eng._mid_centre_at([[100.0, 0.50]], 50.0, None) == 0.50 and eng._mid_centre_at([], 50.0, 0.4) == 0.4


def test_d169_fixed_exits_replace_a_stocks_close_highest_price_first(cfg, tmp_path):
    cfg.unwind.fixed_exits = {"F": [[0.515, 100], [0.530, 100], [0.560, 100]]}
    eng = engine0(cfg, tmp_path)
    oa, ma = _tq("U1", "ask", 0.525, 300, "F", "unwind:aged")
    book = dict(bids=[(0.48, 500)], asks=[(0.485, 500)], mid="mF", ex="F", avg_cost=0.48)
    f = make_state(make_fv(0.525), position=300, orders=[oa], meta={"U1": ma}, **book)
    un = [Intent(strategy="unwind:aged", market_id="mF", exchange_id="F", kind="quote", side="ask", price=0.525, qty=300),
          Intent(strategy="unwind", market_id="mO", exchange_id="O", kind="quote", side="ask", price=0.3, qty=5)]
    out = eng.fixed_exits({"mF": f}, un, {})
    q = {i.strategy: i.qty for i in out if i.kind == "quote" and i.exchange_id == "F"}
    assert q == {"unwind:fixeda0.515": 100, "unwind:fixeda0.530": 100, "unwind:fixeda0.560": 100}
    assert [i.cancel_order_ids for i in out if i.kind == "cancel"] == [["U1"]]  # its one offer at 0.525 goes
    assert [i.exchange_id for i in out if i.strategy == "unwind"] == ["O"]  # another market's close is untouched
    o1, m1 = _tq("F1", "ask", 0.515, 100, "F", "unwind:fixeda0.515")
    o2, m2 = _tq("F2", "ask", 0.530, 100, "F", "unwind:fixeda0.530")
    o3, m3 = _tq("F3", "ask", 0.560, 100, "F", "unwind:fixeda0.560")
    rest = dict(orders=[o1, o2, o3], meta={"F1": m1, "F2": m2, "F3": m3})
    assert eng.fixed_exits({"mF": make_state(make_fv(0.525), position=300, **book, **rest)}, [], {}) == []  # as ordered
    # the lowest offer half filled: what is held stays with the higher ones, the rest of it where it rests
    o1b, m1b = _tq("F1", "ask", 0.515, 50, "F", "unwind:fixeda0.515")
    f3 = make_state(make_fv(0.525), position=250, orders=[o1b, o2, o3], meta={"F1": m1b, "F2": m2, "F3": m3}, **book)
    assert eng.fixed_exits({"mF": f3}, [], {}) == []
    # 60 of the 360 held are the mid catcher's own: the fixed exits offer the other 300
    f4 = make_state(make_fv(0.525), position=360, **book, **rest)
    assert eng.fixed_exits({"mF": f4}, [], {"F": 60.0}) == []
    # stock past the listed sizes joins the offer nearest the market
    out = eng.fixed_exits({"mF": f4}, [], {})
    assert [(i.strategy, i.qty, i.cancel_order_ids) for i in out] == [("unwind:fixeda0.515", 160, ["F1"])]
    # the book's bid above an offer's price: that level is sold into the bid by a take at its own price (171a; until
    # then it was rested one tick over the bid)
    f5 = make_state(make_fv(0.525), bids=[(0.52, 500)], asks=[(0.55, 500)], mid="mF", ex="F", position=300, avg_cost=0.48)
    out = eng.fixed_exits({"mF": f5}, [], {})
    assert sorted((i.strategy, i.kind, i.price) for i in out) == [("unwind:fixed-takea0.515", "take", 0.515),
                                                                  ("unwind:fixeda0.530", "quote", 0.53),
                                                                  ("unwind:fixeda0.560", "quote", 0.56)]


def test_d169_the_plays_orders_are_known_to_the_shared_rules(cfg, tmp_path):
    from sigcup import ledger
    from sigcup.executor import CLOSING

    assert ledger.family("mid:eb06@0.445") == "mid" and "mid:xa@0.525".startswith(CLOSING)
    eng = engine0(cfg, tmp_path)
    # A3: the mid exit counts as a close - with it resting, a new close has only the rest of the stock
    ox, mx = _tq("X1", "ask", 0.50, 600, "M1", "mid:xa@0.500")
    ms = _mid_state(position=1_000, avg_cost=0.42, orders=[ox], meta={"X1": mx})
    new = Intent(strategy="unwind:aged", market_id="mM1", exchange_id="M1", kind="quote", side="ask", price=0.52, qty=1_000)
    out = eng.cap_resting_sells([new], {"mM1": ms})
    assert [(i.strategy, i.qty) for i in out if i.kind == "quote"] == [("unwind:aged", 400)]
    # the race-sum guard: a mid exit of stock we hold is not an opening offer
    cfg.risk.race_ask_sum_min, cfg.risk.race_bid_sum_max, cfg.risk.race_closes_exempt = 1.02, 0.98, True
    oxa, mxa = _tq("XA", "ask", 0.50, 1_000, "A", "mid:xa@0.500")
    a = _mid_state(ex="A", position=1_000, avg_cost=0.42, orders=[oxa], meta={"XA": mxa})
    b = _mid_state(ex="B")
    a.race_key = b.race_key = "SEN:ME"
    offer = Intent(strategy="mid:ea06@0.510", market_id="mB", exchange_id="B", kind="quote", side="ask", price=0.51, qty=100,
                   fv=0.43)
    assert eng.race_sum_guard([offer], {"mA": a, "mB": b}) == [offer]  # 0.50 + 0.51 would break 1.02 if the exit counted
    # two legs of one race: the guard sums the play's best bid in each (0.51 + 0.48 = 0.99 > 0.98: the least edge goes)
    b1 = Intent(strategy="mid:eb06@0.510", market_id="mA", exchange_id="A", kind="quote", side="bid", price=0.51, qty=100, fv=0.56)
    b2 = Intent(strategy="mid:eb06@0.480", market_id="mB", exchange_id="B", kind="quote", side="bid", price=0.48, qty=100, fv=0.53)
    a0, b0 = _mid_state(ex="A"), _mid_state(ex="B")
    a0.race_key = b0.race_key = "SEN:ME"
    assert len(eng.race_sum_guard([b1, b2], {"mA": a0, "mB": b0})) == 1
    # the portfolio budget leaves the play's orders to its own caps
    bid = Intent(strategy="mid:eb06@0.440", market_id="mM1", exchange_id="M1", kind="quote", side="bid", price=0.44, qty=4_545,
                 fv=0.5)
    assert eng.allocate([bid], {"mM1": _mid_state()}, 100_000.0, cash=10.0) == [bid]


def test_d169_the_generic_closes_leave_the_plays_stock_to_its_own_exit(cfg, tmp_path):
    """Engine.plan: a market holding 1,000 YES of which 600 are the mid catcher's - the unwind closes 400, the play 600."""
    cfg.unwind.enabled = True
    eng = _mid_engine(cfg, tmp_path)
    _set_centre(eng, 0.50, NOW - 1_000)
    _mfill(eng, "M1", NOW - 600, "buy", 0.44, 600, "mid:eb06@0.440")
    ms = _mid_state(position=1_000, avg_cost=0.45)
    out = eng.plan({"mM1": ms}, 100_000.0, 50_000.0, NOW, False)
    sells = [("mid:x" if i.strategy.startswith("mid:x") else "unwind", i.qty)
             for i in out if i.kind in ("quote", "take") and i.side == "ask" and not i.strategy.startswith("mid:e")]
    assert ("mid:x", 600) in sells
    assert sum(q for s, q in sells if s == "unwind") <= 400
    assert eng._mid_q == {"M1": 600}


def test_d169_the_plays_fills_and_the_fixed_exits_are_outside_the_general_edge_breaker(cfg, tmp_path):
    """The play works around a market's own mid: an exit at the centre of its fill can sit points under Kalshi's price
    (872). Its fills - and the strategist's fixed exits - do not count in the general edge breaker (the play has its
    own tripwires); another close at the same giveaway still trips it."""
    from test_catcher_unwind import _fe

    cfg.risk.edge_breaker, cfg.risk.edge_window_s, cfg.risk.edge_check_s = -1500.0, 3600.0, 0.0
    eng = engine0(cfg, tmp_path)
    _fe(eng)
    eng.store.conn.execute("ALTER TABLE fill_edges ADD COLUMN locked REAL")

    class FakeClient:
        def fills(self, **kw):
            return []

    class LiveLike:  # not paper
        mode = "live"

    eng.client = FakeClient()
    eng.executor = LiveLike()
    rows = [("a", NOW - 60, "872", "m872", "sell", 0.485, 30_000, 0.525, -1_200, "mid:xa@0.485: mid catcher exit", None),
            ("b", NOW - 50, "1031", "m1031", "buy", 0.50, 30_000, 0.465, -1_050, "mid:xb@0.500: mid catcher exit", None),
            ("c", NOW - 40, "872", "m872", "sell", 0.515, 100_000, 0.525, -1_000, "unwind:fixeda0.515: the strategist's exits", None)]
    eng.store.executemany("INSERT INTO fill_edges VALUES(?,?,?,?,?,?,?,?,?,?,?)", rows)
    assert eng.edge_breaker(NOW) == ""  # -3,250 of edge at fill, none of it the breaker's
    assert eng.close_giveaway(NOW) == 0.0
    eng._edge_checked = 0.0
    eng.store.execute("INSERT INTO fill_edges VALUES('d', ?, '900', 'm900', 'sell', 0.50, 40000, 0.54, -1600, 'unwind: cycle', NULL)",
                      (NOW - 30,))
    assert eng.edge_breaker(NOW).startswith("execution-edge breaker")

