"""The strategist's orders of 10-07 14:1x, item A38: the buffer on A36's cash line (unwind.dead_cash_step_cash_close_pct) -
the cash condition opens when free cash is under 20% of the bankroll at bid and shuts only once it is over 25%, so it
does not flap on one line. For tomorrow's tarball."""
from test_a36_a37_1007 import _gate_engine, _two
from test_b193_1006 import _st
from test_b_evening_1005 import NOW


def _run(eng, st, pcts, t0=NOW):
    """free cash at each pct of a 100,000 bankroll at bid, a minute apart -> 872's gate (open?) after each"""
    out = []
    for k, p in enumerate(pcts):
        eng.dead_cash(st, t0 + 60 * k, 100_000.0, {}, cash=1_000.0 * p)
        out.append(eng._dead_hb["markets"]["872"]["gate"]["open"])
    return out


def test_a38_the_buffer_opens_under_20_and_shuts_only_over_25(cfg, tmp_path):
    eng = _gate_engine(cfg, tmp_path)
    u = cfg.unwind
    u.dead_cash_step_cash_pct, u.dead_cash_step_cash_close_pct = 20.0, 25.0
    st = _two()  # 872: Kalshi over its cost, so its gate is the cash condition alone; 1000: always open (Kalshi under cost)
    seq = [22, 19.9, 23, 24.9, 25.0, 25.1, 22, 20.5, 19.5, 26]
    assert _run(eng, st, seq) == [False, True, True, True, True, False, False, False, True, False]
    log = [r["msg"] for r in eng.store.query("SELECT msg FROM events_log WHERE msg LIKE 'dead cash (193): the cash condition%' "
                                              "ORDER BY rowid")]
    assert len(log) == 4 and "opens - free cash 19.9%" in log[0] and "shuts - free cash 25.1%" in log[1], log
    assert all(eng._dead_hb["markets"]["1000"]["gate"]["open"] for _ in [0])
    assert eng._dead_hb["markets"]["872"]["gate"]["close_pct"] == 25.0


def test_a38_without_the_buffer_the_line_alone_flaps(cfg, tmp_path):
    eng = _gate_engine(cfg, tmp_path)
    cfg.unwind.dead_cash_step_cash_pct = 20.0  # (tonight's 201h: the 20% line, no buffer)
    seq = [22, 19.9, 20.1, 19.8, 20.2, 19.9]
    assert _run(eng, _two(), seq) == [False, True, False, True, False, True]  # every crossing opens or shuts it
    assert not eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'dead cash (193): the cash condition%'")
    # the same series with the buffer: one opening, no shutting
    eng2 = _gate_engine(cfg, tmp_path / "b")
    cfg.unwind.dead_cash_step_cash_pct, cfg.unwind.dead_cash_step_cash_close_pct = 20.0, 25.0
    assert _run(eng2, _two(), seq) == [False, True, True, True, True, True]


def test_a38_the_buffers_state_survives_a_restart(cfg, tmp_path):
    eng = _gate_engine(cfg, tmp_path)
    u = cfg.unwind
    u.dead_cash_step_cash_pct, u.dead_cash_step_cash_close_pct = 20.0, 25.0
    st = _two()
    assert _run(eng, st, [19, 23]) == [True, True]
    eng._dead_st = None  # (a restart reads kv 'dead_cash' again: still open at 23%)
    assert _run(eng, st, [23], t0=NOW + 600) == [True]
    one = {"m872": _st("872", 68_405, 0.4614, [(0.425, 9_000)], [(0.45, 9_000)])}
    assert one["m872"].position == 68_405
