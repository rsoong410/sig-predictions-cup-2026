"""The strategist's order A43 of 10-07, for tomorrow's tarball: the dead-cash gate's cash condition becomes "a cheap-side or
ladder bid was cut by free cash in the last 30 minutes" (A20's record: Engine._bid_cuts / _ladder_cuts, "by" free cash),
in place of the percentage line (unwind.dead_cash_step_cash_cut_m); the Kalshi condition is unchanged."""
from conftest import make_fv, make_state
from test_a20_1006 import _race
from test_a36_a37_1007 import _gate_engine, _two
from test_b_evening_1005 import NOW


def _a43(cfg, tmp_path):
    eng = _gate_engine(cfg, tmp_path)
    cfg.unwind.dead_cash_step_cash_cut_m = 30.0
    return eng


def _gate(eng, ex="872"):
    return eng._dead_hb["markets"][ex]["gate"]


def _said(eng):
    return [r["msg"] for r in eng.store.query("SELECT msg FROM events_log WHERE msg LIKE 'dead cash (193): the cash "
                                               "condition%' ORDER BY rowid")]


def test_a43_a_cut_by_free_cash_opens_the_cash_condition_for_30_minutes(cfg, tmp_path):
    eng = _a43(cfg, tmp_path)
    st = _two()  # 872: Kalshi over its cost (its gate is the cash condition alone); 1000: Kalshi under its cost (open)
    # no sizing yet in this process: the record is not read - 872 holds (no step, no reset); 1000 is open on Kalshi
    eng.dead_cash(st, NOW, 152_000.0, {}, cash=10_000.0)
    g = _gate(eng)
    assert g["open"] is None and g["cash_open"] is None and _gate(eng, "1000")["open"] is True
    # the first record, no bid cut by free cash: shut - though free cash is 6.6% of the bankroll at bid, under any line
    eng._bid_cuts, eng._bid_cuts_at = {"1066|catcher:wall-ca0.900": {"side": "ask", "qty": 4_000, "by": "the race cap"}}, NOW + 30
    eng.dead_cash(st, NOW + 40, 152_000.0, {}, cash=10_000.0)
    g = _gate(eng)
    assert g["open"] is False and g["cash_open"] is False and g["line_pct"] is None and g["cut_m"] == 30.0
    assert g["cut_ago_m"] is None and _gate(eng, "1000")["open"] is True
    # the cheap side's sizing cuts one bid by free cash (A20's record); the rule reads it the next loop
    eng._bid_cuts = {"1044|catcher:wall-cb0.120": {"side": "bid", "qty": 900, "by": "free cash"},
                     "1066|catcher:wall-ca0.900": {"side": "ask", "qty": 4_000, "by": "the race cap"}}
    eng._bid_cuts_at = NOW + 60
    eng.dead_cash(st, NOW + 120, 152_000.0, {}, cash=60_000.0)  # (39.5%: over every line - not read)
    g = _gate(eng)
    assert g["open"] is True and g["cash_open"] is True and g["cut_ago_m"] == 1.0
    assert eng._dead_hb["cash_cond"] == {"open": True, "cash_pct": 39.5, "cut_m": 30.0, "cut_ago_m": 1.0,
                                         "cut_by": "1044|catcher:wall-cb0.120"}
    # the same record, read again, is the same cut: open through 30 minutes after it, shut after
    eng.dead_cash(st, NOW + 60 + 30 * 60, 152_000.0, {}, cash=60_000.0)
    assert _gate(eng)["open"] is True
    eng.dead_cash(st, NOW + 60 + 31 * 60, 152_000.0, {}, cash=60_000.0)
    assert _gate(eng)["open"] is False and _gate(eng, "1000")["open"] is True  # (Kalshi's condition unchanged)
    said = _said(eng)
    assert len(said) == 2, said
    assert "opens - free cash cut 1044|catcher:wall-cb0.120 1 min ago (A43: A20's record)" in said[0]
    assert "shuts - no cheap-side bid or ladder entry cut by free cash in 30 min (the last 31 min ago)" in said[1]
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'dead cash (193): 872 rests at cost + 1 tick%"
                           "A43: the last bid cut by free cash 31 min ago, the window 30 min%'")


def test_a43_only_cuts_by_free_cash_count_and_the_ladders_do(cfg, tmp_path):
    eng = _a43(cfg, tmp_path)
    st = _two()
    eng._bid_cuts = {"A|catcher:wall-cb0.090": {"by": "the race cap"}, "B|catcher:wall-cb0.050": {"by": "a per-market cap"},
                     "C|catcher:wall-cb0.070": {"by": "the total cap"}}
    eng._bid_cuts_at = NOW
    eng._ladder_cuts = {"L|touch:eb0.060": {"by": "the level's size"}}
    eng._ladder_cuts_at = NOW
    eng.dead_cash(st, NOW + 10, 152_000.0, {}, cash=5_000.0)
    assert _gate(eng)["open"] is False  # (cut, but not by free cash; and the line is not read)
    eng._ladder_cuts = {"L|touch:eb0.060": {"by": "free cash"}}  # a ladder entry free cash cut, the next loop
    eng._ladder_cuts_at = NOW + 15
    eng.dead_cash(st, NOW + 20, 152_000.0, {}, cash=5_000.0)
    assert _gate(eng)["open"] is True and eng._dead_hb["cash_cond"]["cut_by"] == "L|touch:eb0.060"


def test_a43_the_last_cut_survives_a_restart(cfg, tmp_path):
    eng = _a43(cfg, tmp_path)
    st = _two()
    eng._bid_cuts, eng._bid_cuts_at = {"E|catcher:wall-cb0.050": {"by": "free cash"}}, NOW
    eng.dead_cash(st, NOW + 5, 152_000.0, {}, cash=60_000.0)
    assert _gate(eng)["open"] is True
    # a restart: the records were in memory only, the state is read from kv 'dead_cash'
    for k in ("_bid_cuts", "_bid_cuts_at", "_ladder_cuts", "_ladder_cuts_at"):
        eng.__dict__.pop(k, None)
    eng._dead_st = None
    eng.dead_cash(st, NOW + 20 * 60, 152_000.0, {}, cash=60_000.0)
    assert _gate(eng)["open"] is True and _gate(eng)["cut_ago_m"] == 20.0
    eng.dead_cash(st, NOW + 31 * 60, 152_000.0, {}, cash=60_000.0)
    assert _gate(eng)["open"] is None  # (31 minutes, and no sizing yet since the restart: it holds a loop)
    eng._ladder_cuts, eng._ladder_cuts_at = {}, NOW + 31 * 60 + 2  # (the first loop's record: nothing cut)
    eng.dead_cash(st, NOW + 31 * 60 + 4, 152_000.0, {}, cash=60_000.0)
    assert _gate(eng)["open"] is False


def test_a43_the_first_loop_after_a_start_holds_a_stepped_position(cfg, tmp_path):
    import json

    eng = _a43(cfg, tmp_path)
    st = _two()
    eng.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('dead_cash', ?, ?)", (json.dumps({"mk": {
        "872": {"side": "YES", "since": NOW - 30 * 3600, "px0": 0.49, "px": 0.445, "steps": 9, "last_step": NOW - 7_000,
                "cost": 0.4803}}, "done": {}}), NOW))
    assert eng.dead_cash(st, NOW, 152_000.0, {}, cash=60_000.0)["872"] == [[0.445, 10**9]]  # holds: no reset to 0.470
    assert eng._dead_st["mk"]["872"]["steps"] == 9 and _gate(eng)["open"] is None
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'dead cash (193): A43''s cash condition is not read yet%'")
    # the record after the first loop: a bid cut by free cash - it steps when its clock is due
    eng._bid_cuts, eng._bid_cuts_at = {"1077|catcher:wall-cb0.145": {"by": "free cash"}}, NOW + 5
    assert eng.dead_cash(st, NOW + 260, 152_000.0, {}, cash=60_000.0)["872"] == [[0.44, 10**9]]


def test_a43_cuts_every_loop_keep_kv_within_5_minutes(cfg, tmp_path):
    eng = _a43(cfg, tmp_path)
    st = _two()
    for k in range(11):  # a cut by free cash each minute for 10 minutes
        eng._bid_cuts, eng._bid_cuts_at = {"E|catcher:wall-cb0.050": {"by": "free cash"}}, NOW + 60 * k
        eng.dead_cash(st, NOW + 60 * k + 5, 152_000.0, {}, cash=60_000.0)
    import json

    kv = json.loads(eng.store.one("SELECT value FROM kv WHERE key='dead_cash'")["value"])
    assert kv["cut_at"] == NOW + 600  # (saved at the first cut, then each 5 minutes: NOW + 300, NOW + 600)
    for k in ("_bid_cuts", "_bid_cuts_at"):
        eng.__dict__.pop(k, None)
    eng._dead_st = None  # a restart 29 minutes after the last cut: still open, no reset of the steps
    eng.dead_cash(st, NOW + 600 + 29 * 60, 152_000.0, {}, cash=60_000.0)
    assert _gate(eng)["open"] is True
    assert len(_said(eng)) == 1  # (one opening, no shutting)


def test_a43_off_the_line_as_before(cfg, tmp_path):
    eng = _gate_engine(cfg, tmp_path)  # (dead_cash_step_cash_cut_m 0: A36's line, 30%)
    st = _two()
    eng._bid_cuts, eng._bid_cuts_at = {"E|catcher:wall-cb0.050": {"by": "free cash"}}, NOW
    eng.dead_cash(st, NOW + 5, 152_000.0, {}, cash=60_000.0)  # 39.5%: over the line - shut, whatever the record says
    g = _gate(eng)
    assert g["open"] is False and g["line_pct"] == 30.0 and g["cut_m"] is None and g["cut_ago_m"] is None
    assert eng._dead_hb["cash_cond"]["cut_by"] is None and "cut_at" not in eng._dead_st
    eng.dead_cash(st, NOW + 65, 152_000.0, {}, cash=35_000.0)  # 23.0%: under it - open
    assert _gate(eng)["open"] is True


def test_a43_the_sizing_stamps_its_records_and_the_gate_reads_them(cfg, tmp_path):
    # the cheap side short of cash (A20's test): a bid cut by free cash, the record stamped with the loop's time
    eng, states, now = _race(cfg, tmp_path, cash=6_000.0)
    eng._catchers(states, 100_000.0, False, now, cash=6_000.0)
    assert eng._bid_cuts_at == now and any(v.get("by") == "free cash" for v in eng._bid_cuts.values())
    u = cfg.unwind
    u.dead_cash_step_gate, u.dead_cash_step_cash_cut_m = True, 30.0
    eng.dead_cash(states, now + 3, 100_000.0, {}, cash=6_000.0)
    cc = eng._dead_hb["cash_cond"]
    assert cc["open"] is True and cc["cut_by"] in eng._bid_cuts and eng._bid_cuts[cc["cut_by"]]["by"] == "free cash"


def test_a43_the_ladders_record_carries_its_time(cfg, tmp_path):
    from test_catcher_unwind import _ladder_engine

    eng2 = _ladder_engine(cfg, tmp_path)
    eng2.touch_list = lambda states, n: {"A": "bid"}
    a = make_state(make_fv(0.05), bids=[(0.06, 1_000)], asks=[(0.065, 1_000)], mid="mA", ex="A")
    eng2.touch_layer({"mA": a}, 100_000.0, NOW)
    assert eng2._ladder_cuts_at == NOW
