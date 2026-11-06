"""The strategist's orders of 10-08 08:3x, items A44 and A45, each off by default:
- catcher.workout_floor_pts (A44): B7's work-out exits floored at Kalshi - 0.01 in the contract held's terms - an exit
  never rests below the floor; above it, B7's own pricing (B's 842 case: YES bids 0.655 and 0.640 against FV 0.625);
- unwind.dead_cash_pin_step_h and dead_cash_dump_h_by_market (A45): the pinned dump markets' stock in the dead-cash rule
  steps every 4 h, outside the 25%-cap hourly acceleration; 1074's own dump_h of 72."""
from conftest import make_fv, make_state
from test_b193_1006 import _fill, _setup, _st
from test_b_evening_1005 import NOW, _wlot
from test_catcher_unwind import _tq, engine0


# ---------------------------------------------------------------- A44: the work-out exits floored at Kalshi - 0.01
def _b7(cfg, tmp_path, ex, side, fv, bids, asks, position, cost, orders=(), meta=None):
    cfg.catcher.workout_on = True
    eng = engine0(cfg, tmp_path)
    _wlot(eng, "W1", ex, side, cost, abs(position), NOW - 13 * 3600,
          origin="catcher:wall-ca0.625" if side == "NO" else "catcher:wall-cb0.300")
    eng._cheap_bids_now = set()
    states = {"m" + ex: make_state(fv, bids=bids, asks=asks, mid="m" + ex, ex=ex, position=position, avg_cost=cost,
                                   orders=list(orders), meta=meta or {})}
    eng.workout_book(states, NOW)  # (the quiet clock: 30 minutes first)
    return eng, states


def _quotes(eng, states, t=NOW + 1_800):
    out = eng.workout(states, t, eng.workout_book(states, t))
    return [(i.side, i.price, i.qty, i.reason) for i in out if i.kind == "quote"]


ARGS_842 = ("842", "NO", make_fv(0.625), [(0.60, 10_000)], [(0.67, 10_000)], -22_330, 0.375)


def test_a44_842_no_held_the_yes_bids_never_over_kalshi_plus_a_point(cfg, tmp_path):
    # B's 842 case (10-08 00:30): NO 22,330 held, the ask 0.670, Kalshi's FV 0.625
    eng, st = _b7(cfg, tmp_path / "off", *ARGS_842)
    assert [(s, p, q) for s, p, q, _r in _quotes(eng, st)] == [("bid", 0.655, 7_443), ("bid", 0.64, 7_443),
                                                                ("bid", 0.62, 7_444)]  # as built: 1.5/3/5 pts under the ask
    cfg.catcher.workout_floor_pts = 1.0
    eng, st = _b7(cfg, tmp_path / "on", *ARGS_842)
    q = _quotes(eng, st)
    assert [(s, p, qq) for s, p, qq, _r in q] == [("bid", 0.635, 7_443), ("bid", 0.635, 7_443), ("bid", 0.62, 7_444)]
    assert "floored at Kalshi 0.625 + 1 pt (A44)" in q[0][3] and "floored" not in q[2][3]  # (the third is B7's own)
    assert eng._workout_hb["842"]["floor"] == 0.635


def test_a44_yes_held_the_asks_never_under_kalshi_less_a_point(cfg, tmp_path):
    cfg.catcher.workout_floor_pts = 1.0
    eng, st = _b7(cfg, tmp_path, "Y", "YES", make_fv(0.36), [(0.30, 10_000)], [(0.40, 10_000)], 30_000, 0.30)
    # B7 alone: 0.315, 0.330, 0.350 over the 0.300 bid; Kalshi 0.360 - 1 pt = 0.350
    assert [(s, p) for s, p, _q, _r in _quotes(eng, st)] == [("ask", 0.35), ("ask", 0.35), ("ask", 0.35)]


def test_a44_resting_exits_at_the_floor_stay_and_without_kalshi_they_wait(cfg, tmp_path):
    cfg.catcher.workout_floor_pts = 1.0
    od, meta = [], {}
    for k, (px, q) in enumerate(((0.635, 7_443), (0.635, 7_443), (0.62, 7_444)), start=1):
        o, m = _tq(f"X{k}", "bid", px, q, "842", f"unwind:workout{k}@{px:.3f}")
        od.append(o)
        meta[o.order_id] = m
    eng, st = _b7(cfg, tmp_path, *ARGS_842, orders=od, meta=meta)
    assert _quotes(eng, st) == []  # each rests where the floor puts it: nothing re-sent
    # Kalshi's price stale: no new or re-priced exit, and the resting ones are left alone
    eng2, st2 = _b7(cfg, tmp_path / "stale", "842", "NO", make_fv(0.625, stale=True), [(0.60, 10_000)],
                    [(0.67, 10_000)], -22_330, 0.375, orders=od, meta=meta)
    out = eng2.workout(st2, NOW + 1_800, eng2.workout_book(st2, NOW + 1_800))
    assert [i for i in out if i.kind in ("quote", "cancel")] == []
    assert eng2._workout_hb["842"]["floor"] is None
    assert eng2.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'work-out exits (B7): 842 no Kalshi price%'")


# ---------------------------------------------------------------- A45: pinned dump stock, a 4 h step; 1074's own dump_h
def _pin(cfg, tmp_path):
    eng = _setup(cfg, tmp_path, named=(), auto=True)
    cfg.catcher.dump_pin = ["1077", "1074", "1066"]
    cfg.unwind.dead_cash_dump_h = 48.0
    _wlot(eng, "LA", "1074", "YES", 0.1249, 187_886, NOW - 80 * 3600, origin="catcher:wall-cb0.125")
    _fill(eng, "FA", NOW - 50 * 3600, "1074", "sell", 0.140, 335)  # its last exit fill 50 h ago: in under 48 h
    _wlot(eng, "LX", "X1", "YES", 0.40, 50_000, NOW - 30 * 3600, origin="catcher:wall-cb0.400")  # no exit fill, 30 h old
    eng._dump_exit_lv = {"1074": [[0.15, 100_000], [0.16, 87_886]]}
    st = {"m1074": _st("1074", 187_886, 0.1249, [(0.10, 50_000)], [(0.15, 10_000)]),
          "mX1": _st("X1", 50_000, 0.40, [(0.30, 50_000)], [(0.45, 10_000)])}
    return eng, st


def _px(eng, st, t):
    lv = eng.dead_cash(st, t, 50_000.0, {})  # (the cap: 25% of 50,000 - both positions are over it alone)
    eng._dead_test_c = None
    return {ex: v[0][0] for ex, v in lv.items()}


def test_a45_pinned_dump_stock_steps_every_4h_never_hourly(cfg, tmp_path):
    eng, st = _pin(cfg, tmp_path / "off")
    assert _px(eng, st, NOW) == {"1074": 0.13, "X1": 0.405}  # both join at cost + 1 tick
    assert set(eng._dead_hb["fast"]) == {"1074", "X1"}  # (as built: both over the cap step hourly)
    assert _px(eng, st, NOW + 3_600) == {"1074": 0.125, "X1": 0.4}
    cfg.unwind.dead_cash_pin_step_h = 4.0
    eng, st = _pin(cfg, tmp_path / "on")
    assert _px(eng, st, NOW) == {"1074": 0.13, "X1": 0.405}
    hb = eng._dead_hb
    assert hb["fast"] == ["X1"] and hb["markets"]["1074"]["pinned"] is True and hb["markets"]["X1"]["pinned"] is False
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'dead cash (193): 1074 %each 4 h (a pinned dump market, A45)'")
    assert _px(eng, st, NOW + 3_600) == {"1074": 0.13, "X1": 0.4}  # X1 hourly still; 1074 waits
    assert _px(eng, st, NOW + 2 * 3_600 + 60) == {"1074": 0.13, "X1": 0.395}
    assert _px(eng, st, NOW + 4 * 3_600) == {"1074": 0.125, "X1": 0.39}  # 1074's first step at 4 h (one a pass each)


def test_a45_a_markets_own_dump_h_keeps_1074_out_until_72h(cfg, tmp_path):
    eng, st = _pin(cfg, tmp_path)
    cfg.unwind.dead_cash_dump_h_by_market = {"1074": 72.0}
    assert "1074" not in _px(eng, st, NOW)  # 50 h since its last exit fill: under its own 72 h
    assert eng._dead_hb["dump_in"] == []
    assert "1074" not in _px(eng, st, NOW + 21 * 3_600)  # 71 h
    assert _px(eng, st, NOW + 22 * 3_600 + 60)["1074"] == 0.13  # 72 h: it joins
    assert eng._dead_hb["dump_in"] == ["1074"]
