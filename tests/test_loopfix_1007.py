"""10-07 (B's loop question, docs/REPORT_LOOP_10-07.md): catcher.touch_close_px_once - the ladder's book reads the other
closes' prices from one read of fill_edges a loop instead of one full scan of the table for each lot. The same prices."""
import pytest

from conftest import make_fv, make_state
from test_catcher_unwind import _ladder_engine, _lfill

NOW = 1_801_000_000.0


def _edge(eng, fid, ex, ts, side, px, q, rule):
    eng.store.execute("INSERT INTO fill_edges(fill_id, ts, exchange_id, side, price, qty, rule) VALUES(?, ?, ?, ?, ?, ?, ?)",
                      (fid, ts, ex, side, px, q, rule))


def _closes(eng):
    rows = [  # (id, market, ts, side, price, qty, rule)
        ("c1", "A", NOW - 9000, "sell", 0.05, 3_000, "unwind:cheap-rec: expected recovery"),
        ("c2", "A", NOW - 5000, "sell", 0.061, 1_250, "catcher:wall-ca0.061"),
        ("c3", "A", NOW - 5000, "sell", 0.064, 500, "bank:gain"),  # (the same time as c2: both count from it)
        ("c4", "A", NOW - 4000, "sell", 0.09, 7_000, "touch:xa0.090: touch ladder"),  # the ladder's own: never
        ("c5", "A", NOW - 3000, "sell", 0.07, 2_000, "TOUCH:xa0.070"),  # (NOT LIKE is case-blind: never)
        ("c6", "A", NOW - 2000, "sell", 0.08, 900, None),  # (a NULL rule: NOT LIKE gives NULL - never)
        ("c7", "A", NOW - 1000, "buy", 0.03, 4_000, "unwind:x"),  # the other side: for NO held
        ("c8", "B", NOW - 8000, "buy", 0.96, 10_000, "unwind:cheap-rec: expected recovery"),
        ("c9", "B", NOW - 100, "buy", 0.97, 2_500, "dead:x"),
        ("c10", "A", NOW - 500, "sell", 0.075, 0, "unwind:zero"),  # (no size)
    ]
    for r in rows:
        _edge(eng, *r)


def test_close_px_once_gives_the_queries_prices(cfg, tmp_path):
    eng = _ladder_engine(cfg, tmp_path)
    _closes(eng)
    once = eng._close_px_once()
    cases = [(ex, sd, NOW - d) for ex in ("A", "B", "Z") for sd in ("YES", "NO")
             for d in (20_000, 9_000, 8_999.5, 5_000, 4_000, 1_000, 500, 100, 0, -5)]
    seen = 0
    for ex, sd, since in cases:
        a, b = eng._close_px(ex, sd, since), once(ex, sd, since)
        assert (a is None) == (b is None), (ex, sd, since, a, b)
        if a is not None:
            seen += 1
            assert b == pytest.approx(a, abs=1e-12), (ex, sd, since)
    assert seen >= 10
    # spot checks: A's YES since c2's time - c2, c3 and the zero-size c10 (the ladder's, the NULL rule and c5 left out)
    assert once("A", "YES", NOW - 5000) == pytest.approx((0.061 * 1_250 + 0.064 * 500) / 1_750)
    assert once("A", "YES", NOW - 499) is None and once("Z", "YES", NOW - 99_999) is None
    assert once("B", "NO", NOW - 9_000) == pytest.approx(1.0 - (0.96 * 10_000 + 0.97 * 2_500) / 12_500)


def test_ladder_book_the_same_with_the_switch(cfg, tmp_path):
    eng = _ladder_engine(cfg, tmp_path)
    # the ladder's lots in A (YES) and B (NO), most of them taken by other closes since
    for k in range(12):
        _lfill(eng, "A", NOW - 10_000 + 300 * k, "buy", 0.06 + 0.001 * k, 2_000, f"touch:eb{0.06 + 0.001 * k:.3f}")
    for k in range(6):
        _lfill(eng, "B", NOW - 9_500 + 600 * k, "sell", 0.95 - 0.002 * k, 3_000, f"touch:ea{0.95 - 0.002 * k:.3f}")
    _lfill(eng, "A", NOW - 3500, "sell", 0.08, 5_000, "touch:xa0.080")
    _closes(eng)
    a = make_state(make_fv(0.04), bids=[(0.065, 2_000), (0.06, 10_000)], asks=[(0.09, 1_000)], mid="mA", ex="A",
                   position=4_000, avg_cost=0.07)
    b = make_state(make_fv(0.96), bids=[(0.95, 2_000)], asks=[(0.965, 5_000), (0.97, 9_000)], mid="mB", ex="B",
                   position=-5_000, avg_cost=0.06)
    st = {"mA": a, "mB": b}
    cfg.catcher.touch_close_px_once = False
    off = eng.ladder_book(st, NOW)
    eng._ladder_book_c = None
    cfg.catcher.touch_close_px_once = True
    on = eng.ladder_book(st, NOW)
    assert off["dropped"] != 0.0  # (lots were taken by other closes, priced by them)
    for key in ("dropped", "realized", "score", "score_own", "score_pos", "open_val", "open_cost"):
        assert on[key] == pytest.approx(off[key], abs=1e-9), key
    for ex in ("A", "B"):
        for key in ("dropped", "realized", "score"):
            assert on["mkt"][ex].get(key) == pytest.approx(off["mkt"][ex].get(key), abs=1e-9), (ex, key)
    assert on["stock"] == off["stock"]


def test_close_px_once_reads_fill_edges_once(cfg, tmp_path):
    eng = _ladder_engine(cfg, tmp_path)
    _closes(eng)
    n = {"q": 0}
    q0 = eng.store.query

    def counting(sql, params=()):
        if "FROM fill_edges" in sql:
            n["q"] += 1
        return q0(sql, params)

    eng.store.query = counting
    once = eng._close_px_once()
    for d in range(0, 10_000, 250):
        once("A", "YES", NOW - d)
        once("B", "NO", NOW - d)
    assert n["q"] == 1
