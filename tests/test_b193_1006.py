"""The strategist's orders of 10-06 12:2x for session B: deploy 193, the dead-cash rule (standing) - a position whose
exit has not filled in 24 h rests one exit at cost + 1 tick, sold into the book where it pays that, stepping one tick
toward the best bid every 2 h (the oldest every hour above the 25% cap) until it rests at the best bid, never crossing,
no other close touching it; dump-size stock under 177 and ticket stock excepted; fade entries off; the locked-cash line."""
from conftest import make_fv, make_state
from test_b_evening_1005 import NOW, _wlot
from test_catcher_unwind import _tq, engine0


def _fill(eng, fid, ts, ex, side, px, q, rule="unwind:cheap"):
    eng.store.execute("INSERT INTO fill_edges(fill_id, ts, exchange_id, market_id, side, price, qty, fv, edge, rule, locked) "
                      "VALUES(?, ?, ?, ?, ?, ?, ?, 0.5, 0, ?, 0)", (fid, ts, ex, "m" + ex, side, px, q, rule))


def _setup(cfg, tmp_path, named=("872",), auto=True):
    u = cfg.unwind
    u.dead_cash_on, u.dead_cash_auto, u.dead_cash_markets = True, auto, list(named)
    u.dead_cash_h, u.dead_cash_step_h, u.dead_cash_step_fast_h, u.dead_cash_cap_pct = 24.0, 2.0, 1.0, 25.0
    eng = engine0(cfg, tmp_path)
    eng.clock = lambda: NOW
    eng.store.conn.executescript(  # (as Engine.edge_breaker makes it)
        "CREATE TABLE IF NOT EXISTS fill_edges (fill_id TEXT PRIMARY KEY, ts REAL, exchange_id TEXT, market_id TEXT, "
        "side TEXT, price REAL, qty REAL, fv REAL, edge REAL, rule TEXT, locked REAL)")
    return eng


def _st(ex, position, cost, bids, asks, orders=(), meta=None):
    return make_state(make_fv(0.5), bids=bids, asks=asks, mid="m" + ex, ex=ex, position=float(position), avg_cost=cost,
                      orders=list(orders), meta=meta or {})


def test_193_a_named_market_rests_one_exit_at_cost_plus_a_tick_and_no_other_close(cfg, tmp_path):
    eng = _setup(cfg, tmp_path)
    cfg.unwind.fixed_exits = {"872": [[0.515, 14349], [0.530, 14349], [0.560, 14349]]}  # the strategist's three: replaced
    _wlot(eng, "L1", "872", "YES", 0.4803, 43_047, NOW - 3600, origin="catcher:wall-rb0.480")  # young: in by its name
    o, m = _tq("X1", "ask", 0.62, 43_047, "872", "unwind:cheap-rec")  # a generic close resting there
    st = {"m872": _st("872", 43_047, 0.4803, [(0.465, 5_000)], [(0.50, 5_000)], [o], {"X1": m})}
    lv = eng.dead_cash(st, NOW, 150_000.0, {})
    assert lv == {"872": [[0.49, 10**9]]}  # 0.4803 + 0.005 = 0.4853 -> 0.490 on the grid
    eng._dead_cash, eng._dump_exit_lv = lv, {}
    out = eng.fixed_exits(st, [], {})
    q = [i for i in out if i.kind == "quote"]
    assert [(i.strategy, i.side, i.price, i.qty) for i in q] == [("unwind:fixeda0.490", "ask", 0.49, 43_047)]
    assert "the dead-cash rule (193)" in q[0].reason
    assert ["X1"] == [x for i in out if i.kind == "cancel" for x in i.cancel_order_ids]  # the generic close goes
    gated = eng.ticket_gate([eng_q for eng_q in out] + [_bank(st["m872"])], st)
    assert not [i for i in gated if i.strategy.startswith("unwind:cheap-bank")]  # bank gains: no other close touches it
    assert "872" in eng.fixed_exit_markets()


def _bank(ms):
    from sigcup.strategies.base import Intent

    return Intent(strategy="unwind:cheap-bank", market_id=ms.market_id, exchange_id=ms.exchange_id, fv=0.5, kind="take",
                  side="ask", price=0.47, qty=1_000, reason="bank gains")


def test_193_it_sells_into_the_book_where_it_pays_and_steps_toward_the_best_bid_every_two_hours(cfg, tmp_path):
    eng = _setup(cfg, tmp_path, named=("1076",))
    _wlot(eng, "L1", "1076", "YES", 0.86, 17_273, NOW - 13 * 3600, origin="catcher:wall-fb0.860")
    st = {"m1076": _st("1076", 17_273, 0.86, [(0.865, 4_000), (0.85, 9_000)], [(0.88, 5_000)])}
    lv = eng.dead_cash(st, NOW, 150_000.0, {})
    assert lv == {"1076": [[0.865, 10**9]]}
    eng._dead_cash, eng._dump_exit_lv = lv, {}
    out = eng.fixed_exits(st, [], {})
    tk = [i for i in out if i.kind == "take"]
    assert [(i.price, i.qty) for i in tk] == [(0.865, 4_000)]  # the book pays 0.865 for 4,000: sold into it at once
    rest = [i for i in out if i.kind == "quote"]
    assert [(i.price, i.qty) for i in rest] == [(0.87, 13_273)]  # the rest rests a tick off the book: it never crosses
    # two hours unfilled, the best bid now 0.85: one tick down, to 0.860; then 0.855; then it stops at the best bid
    st2 = {"m1076": _st("1076", 13_273, 0.86, [(0.85, 9_000)], [(0.88, 5_000)])}
    for k, want in ((1, 0.86), (2, 0.855), (3, 0.85), (4, 0.85)):
        lv = eng.dead_cash(st2, NOW + k * 2 * 3600 + 1, 150_000.0, {})
        assert lv["1076"] == [[want, 10**9]], (k, lv)
    assert eng._dead_st["mk"]["1076"]["steps"] == 3
    lv = eng.dead_cash(st2, NOW + 4 * 2 * 3600 + 3000, 150_000.0, {})  # under two hours since the last step: no step
    assert lv["1076"] == [[0.85, 10**9]]


def test_193_no_stock_rests_a_yes_bid_and_steps_up_toward_the_no_bid(cfg, tmp_path):
    eng = _setup(cfg, tmp_path, named=("1074",))
    _wlot(eng, "L1", "1074", "NO", 0.865, 17_009, NOW - 5 * 3600, origin="catcher:wall-fa0.135")
    st = {"m1074": _st("1074", -17_009, 0.865, [(0.155, 5_000)], [(0.16, 5_000)])}  # the NO's best bid 0.840
    assert eng.dead_cash(st, NOW, 150_000.0, {}) == {"1074": [[0.13, 10**9]]}  # NO at 0.870: a YES bid at 0.130
    assert eng.dead_cash(st, NOW + 2 * 3600 + 1, 150_000.0, {}) == {"1074": [[0.135, 10**9]]}  # NO 0.865
    hb = eng._dead_hb["markets"]["1074"]
    assert hb["side"] == "NO" and hb["px"] == 0.865 and hb["steps"] == 1


def test_193_the_24h_test_auto_or_named_only_and_the_exceptions(cfg, tmp_path):
    eng = _setup(cfg, tmp_path, named=(), auto=True)
    _wlot(eng, "LA", "1071", "YES", 0.165, 42_416, NOW - 26 * 3600, origin="catcher:wall-cb0.165")  # 26 h, no exit fill
    _wlot(eng, "LB", "984", "NO", 0.065, 30_387, NOW - 30 * 3600, origin="touch:ea0.935")
    _fill(eng, "F1", NOW - 3 * 3600, "984", "buy", 0.93, 1_000)  # 984's exit filled 3 h ago: not dead
    _wlot(eng, "LE", "985", "YES", 0.20, 5_000, NOW - 30 * 3600, origin="catcher:wall-cb0.200")
    eng.store.execute("INSERT INTO own_fills(fill_id, ts, exchange_id, side, price, qty, order_id, source) "
                      "VALUES('rc:o9:0', ?, '985', 'sell', 0.21, 500, 'o9', 'maker')", (NOW - 2 * 3600,))  # (own_fills too)
    _wlot(eng, "LC", "1077", "YES", 0.157, 172_456, NOW - 40 * 3600, origin="catcher:wall-cb0.150")  # dump stock (177)
    _wlot(eng, "LD", "900", "YES", 0.10, 10_000, NOW - 40 * 3600, origin="catcher:wall-cb0.100")  # a ticket
    cfg.unwind.ticket_markets = {"900": 0.30}
    eng._dump_exit_lv = {"1077": [[0.185, 57_485]]}
    st = {f"m{ex}": _st(ex, q, c, [(c - 0.01, 1_000)], [(c + 0.02, 1_000)]) for ex, q, c in
          (("1071", 42_416, 0.165), ("984", -30_387, 0.065), ("1077", 172_456, 0.157), ("900", 10_000, 0.10),
           ("985", 5_000, 0.20))}
    lv = eng.dead_cash(st, NOW, 150_000.0, {})
    assert set(lv) == {"1071"}
    lk = eng._locked_hb
    assert set(lk["markets"]) == {"1071", "1077", "900"} and lk["n"] == 3  # the line lists every locked position
    assert abs(lk["cost"] - (42_416 * 0.165 + 172_456 * 0.157 + 10_000 * 0.10)) < 1.0
    cfg.unwind.dead_cash_auto = False  # named only: 1071 leaves
    assert eng.dead_cash(st, NOW + 60, 150_000.0, {}) == {}


def test_193_above_the_cap_the_oldest_step_every_hour(cfg, tmp_path):
    eng = _setup(cfg, tmp_path, named=("A", "B"))
    _wlot(eng, "LA", "A", "YES", 0.50, 60_000, NOW - 70 * 3600)  # 30,000 at cost, the oldest
    _wlot(eng, "LB", "B", "YES", 0.50, 30_000, NOW - 30 * 3600)  # 15,000
    st = {f"m{ex}": _st(ex, q, 0.50, [(0.45, 1_000)], [(0.52, 1_000)]) for ex, q in (("A", 60_000), ("B", 30_000))}
    eng.dead_cash(st, NOW, 100_000.0, {})  # 45,000 old against 25,000: A steps hourly; B alone (15,000) fits
    assert eng._dead_hb["fast"] == ["A"]
    lv = eng.dead_cash(st, NOW + 3600 + 1, 100_000.0, {})
    assert lv["A"] == [[0.5, 10**9]] and lv["B"] == [[0.505, 10**9]]  # A stepped after an hour, B waits for two


def test_193_fade_entries_off_cancels_the_resting_ones(cfg, tmp_path):
    eng = engine0(cfg, tmp_path)
    o, m = _tq("F1", "bid", 0.85, 60, "987", "catcher:wall-fb0.850")
    o2, m2 = _tq("C1", "bid", 0.10, 5_000, "987", "catcher:wall-cb0.100")
    st = {"m987": make_state(make_fv(0.9), bids=[(0.84, 100)], asks=[(0.86, 100)], mid="m987", ex="987",
                             orders=[o, o2], meta={"F1": m, "C1": m2})}
    out = eng.fades_off(st)
    assert [(i.strategy, i.cancel_order_ids) for i in out] == [("catcher:fade-off", ["F1"])]


def test_193_a_take_into_the_book_and_the_rest_resting_in_the_same_loop(cfg, tmp_path):
    """the 193 replay's 1075: NO held, the book pays the rule's price for part of it - the take and, in the same loop, the
    rest resting one tick off the book (the dedupe keeps a fixed exit's quote beside its own take; A3 holds them to the
    shares)"""
    eng = _setup(cfg, tmp_path, named=("1075",))
    _wlot(eng, "L1", "1075", "NO", 0.865, 17_341, NOW - 4 * 3600, origin="catcher:wall-fa0.135")
    st = {"m1075": _st("1075", -17_341, 0.865, [(0.125, 5_000)], [(0.13, 2_766), (0.135, 9_000)])}
    lv = eng.dead_cash(st, NOW, 150_000.0, {})
    assert lv == {"1075": [[0.13, 10**9]]}
    eng._dead_cash, eng._dump_exit_lv = lv, {}
    out = eng.cap_resting_sells(eng._dedupe(eng.fixed_exits(st, [], {})), st)
    assert sorted((i.kind, i.side, i.price, i.qty) for i in out if i.kind in ("take", "quote")) == [
        ("quote", "bid", 0.125, 14_575), ("take", "bid", 0.13, 2_766)]


def test_193_a_bad_position_read_keeps_the_clock_and_a_named_market_seen_out_joins_again_only_by_the_test(cfg, tmp_path):
    eng = _setup(cfg, tmp_path, named=("1076",), auto=True)
    _wlot(eng, "L1", "1076", "YES", 0.86, 17_273, NOW - 13 * 3600, origin="catcher:wall-fb0.860")
    st = {"m1076": _st("1076", 17_273, 0.86, [(0.85, 9_000)], [(0.88, 5_000)])}
    eng.dead_cash(st, NOW, 150_000.0, {})
    assert eng.dead_cash(st, NOW + 2 * 3600 + 1, 150_000.0, {}) == {"1076": [[0.86, 10**9]]}  # one step
    gone = {"m1076": _st("1076", 0, 0.86, [(0.85, 9_000)], [(0.88, 5_000)])}
    assert eng.dead_cash(gone, NOW + 2 * 3600 + 60, 150_000.0, {}) == {}  # one bad read: out of this loop's exits
    assert eng.dead_cash(st, NOW + 2 * 3600 + 120, 150_000.0, {}) == {"1076": [[0.86, 10**9]]}  # back: its clock kept
    assert eng._dead_st["mk"]["1076"]["steps"] == 1 and "gone_since" not in eng._dead_st["mk"]["1076"]
    eng.dead_cash(gone, NOW + 3 * 3600, 150_000.0, {})
    eng.dead_cash(gone, NOW + 3 * 3600 + 601, 150_000.0, {})  # sold out for 10 minutes: it leaves
    assert "1076" not in eng._dead_st["mk"] and "1076" in eng._dead_st["done"]
    fresh = {"m1076": _st("1076", 5_000, 0.80, [(0.79, 9_000)], [(0.81, 5_000)])}
    _wlot(eng, "L2", "1076", "YES", 0.80, 5_000, NOW + 3 * 3600 + 700, origin="catcher:wall-cb0.800")
    eng.store.execute("UPDATE lot_ledger SET gone_at=? WHERE lot_id='L1'", (NOW + 3 * 3600,))
    eng._dead_test_c = None
    assert eng.dead_cash(fresh, NOW + 3 * 3600 + 900, 150_000.0, {}) == {}  # a fresh position there: not by its name
