"""The strategist's 10-12 20:2x-b and 20:3x item 2 (210d, ORDERS_STRAT_10-12_2017_A / 2018_A): "a hold wall level with no
fill for 72 h moves one tick toward the best offer at its next re-set, never at or over it, logged; a fill resets its
clock. 954's bottom level (0.020) is exempt for the first week"; "a level's 72 h runs from its last fill, or from its
placement if it has never filled (for walls already live, from 10-12 13:54). A step is state on the level: every routine
re-set re-places at the stepped price until a fill resets it to the base level. 954's bottom-level exemption ends 10-19
13:54." As built: catcher.dump_hold_step_h (72), dump_hold_step_max (0: no cap but the offer and the level above),
dump_hold_step_from (the clock's start for the walls live), dump_hold_step_exempt_bottom ({954: 10-19 13:54}); Engine.
hold_step_up (pure) at each re-set; state in kv 'hold_step'."""
import json
from datetime import UTC, datetime

from conftest import make_fv, make_state
from test_catcher_unwind import _tq
from test_h210_1012 import _quotes
from test_h210b_1012 import _five, _off, _rest
from test_hold_1011 import _setup

from sigcup.engine import Engine

H = 3600.0
T0 = 1_791_831_240.0  # (10-12 13:54:00 CT: 210a's walls live)


def _up(st, bases, ask, now, fills=(), max_ticks=0, bottom_from=None, rested=None):
    return Engine.hold_step_up(st, list(bases), ask, now, list(fills), 72.0, max_ticks, bottom_from, T0, rested)


def test_h210d_a_level_steps_a_tick_after_72_h_without_a_fill_never_at_the_offer_nor_the_level_above():
    """954's form (0.040 / 0.030 / 0.020 under the offer 0.050), its bottom exempt to 10-19 13:54 (T0 + 7 days)"""
    wk = T0 + 7 * 24 * H
    st, px, logs = _up(None, [0.04, 0.03, 0.02], 0.05, T0 + 71 * H, bottom_from=wk)
    assert px == [0.04, 0.03, 0.02] and logs == [] and [d["since"] for d in st["levels"]] == [T0, T0, T0]
    st, px, logs = _up(st, [0.04, 0.03, 0.02], 0.05, T0 + 72 * H, bottom_from=wk)
    assert px == [0.045, 0.035, 0.02]
    assert logs[0].startswith("level 1: 0.040 -> 0.045 - no fill on it for 72 h (its clock from 10-12 13:54): one tick "
                              "toward the best offer 0.050 (its base 0.040, 1 tick(s) over it)")
    assert logs[1].startswith("level 2: 0.030 -> 0.035") and logs[2] == ("level 3 (0.020, the bottom): no fill on it for "
                                                                         "72 h, exempt until 10-19 13:54")
    # the next re-set: the clocks restarted at the step, the exemption said once
    st, px, logs = _up(st, [0.04, 0.03, 0.02], 0.05, T0 + 73 * H, bottom_from=wk)
    assert px == [0.045, 0.035, 0.02] and logs == []
    # 72 h on: level 1 would be at the offer (it stays, said once), level 2 steps to one under level 1
    st, px, logs = _up(st, [0.04, 0.03, 0.02], 0.05, T0 + 144 * H, bottom_from=wk)
    assert px == [0.045, 0.04, 0.02]
    assert logs[0] == ("level 1 (0.045): no fill on it for 72 h, but one tick more (0.050) would be at or over the best "
                       "offer 0.050: it stays") and logs[1].startswith("level 2: 0.035 -> 0.040")
    st, px, logs = _up(st, [0.04, 0.03, 0.02], 0.05, T0 + 145 * H, bottom_from=wk)
    assert px == [0.045, 0.04, 0.02] and logs == []
    # the exemption ends: the bottom steps (its clock from T0: 169 h)
    st, px, logs = _up(st, [0.04, 0.03, 0.02], 0.05, wk + H, bottom_from=wk)
    assert px == [0.045, 0.04, 0.025] and logs[-1].startswith("level 3: 0.020 -> 0.025 - no fill on it for 169 h")
    assert [d["steps"] for d in st["levels"]] == [1, 2, 1]


def test_h210d_a_fill_resets_its_level_to_its_base_and_restarts_its_clock():
    st, px, _ = _up(None, [0.04, 0.03, 0.02], 0.05, T0 + 72 * H)
    assert px == [0.045, 0.035, 0.025]
    # a fill on level 2 at its price as placed (0.035): back to 0.030 at this re-set, its clock from the fill
    f = [(T0 + 72.5 * H, 0.035, 12_000.0), (T0 + 72.6 * H, 0.035, 3_000.0)]
    st, px, logs = _up(st, [0.04, 0.03, 0.02], 0.05, T0 + 73 * H, fills=f)
    assert px == [0.045, 0.03, 0.025] and st["levels"][1]["since"] == T0 + 72.6 * H
    assert logs == ["level 2 (0.035): 2 fill(s), 15,000 shares, the last at 10-15 14:30 - its clock restarts and its 1 "
                    "step(s) over its base reset: back to 0.030"]
    # read again (a margin): counted once - nothing changes
    st2, px2, logs2 = _up(st, [0.04, 0.03, 0.02], 0.05, T0 + 74 * H, fills=f)
    assert px2 == px and logs2 == [] and st2["levels"][1]["since"] == T0 + 72.6 * H
    # a price no level was placed at goes to the nearest (0.026 -> level 3 at 0.025)
    st3, px3, logs3 = _up(st2, [0.04, 0.03, 0.02], 0.05, T0 + 75 * H, fills=[(T0 + 74.5 * H, 0.026, 100.0)])
    assert px3 == [0.045, 0.03, 0.02] and logs3[0].startswith("level 3 (0.025): 1 fill(s), 100 shares")
    # 72 h after the fill: level 2 steps again (its base 0.030)
    st4, px4, logs4 = _up(st3, [0.04, 0.03, 0.02], 0.05, T0 + 144.6 * H)
    assert px4[1] == 0.035 and any(x.startswith("level 2: 0.030 -> 0.035 - no fill on it for 72 h") for x in logs4)


def test_h210d_its_steps_ride_on_its_base_one_step_only_and_a_level_without_a_wall():
    st, px, _ = _up(None, [0.04, 0.03, 0.02], 0.05, T0 + 72 * H)
    # the A54 refresh moves the bases down a tick: each level keeps its step over its new base
    st, px, logs = _up(st, [0.035, 0.025, 0.015], 0.05, T0 + 73 * H)
    assert px == [0.04, 0.03, 0.02] and logs == []
    # the offer form, re-set to the offer each hour (0.105: 0.100 / 0.090 / 0.080): the top never steps (one under the
    # offer already), the others up to one under the level above; the offer falls a tick - they ride down with it
    so, po, lo = _up(None, [0.1, 0.09, 0.08], 0.105, T0 + 72 * H)
    assert po == [0.1, 0.095, 0.085] and lo[0].endswith("would be at or over the best offer 0.105: it stays")
    so, po, lo = _up(so, [0.095, 0.085, 0.075], 0.1, T0 + 73 * H)
    assert po == [0.095, 0.09, 0.08]
    # one step only (dump_hold_step_max 1): the second 72 h leaves it, said once
    s1, p1, _ = _up(None, [0.04, 0.03, 0.02], 0.06, T0 + 72 * H, max_ticks=1)
    s1, p1, l1 = _up(s1, [0.04, 0.03, 0.02], 0.06, T0 + 144 * H, max_ticks=1)
    assert p1 == [0.045, 0.035, 0.025] and l1[0] == "level 1 (0.045): no fill on it for 72 h, at its most - 1 tick(s) over its base 0.040"
    # a level the free-cash line left without a wall since its last re-set: its clock restarts (its next placement)
    sr, pr, lr = _up(None, [0.04, 0.03, 0.02], 0.05, T0 + 71 * H)
    sr, pr, lr = _up(sr, [0.04, 0.03, 0.02], 0.05, T0 + 72 * H, rested=[True, False, False])
    assert pr == [0.045, 0.03, 0.02] and [d["since"] for d in sr["levels"]] == [T0 + 72 * H] * 3


def _iso(t):
    return datetime.fromtimestamp(t, tz=UTC).isoformat()


def _fills_table(eng):
    eng.store.conn.executescript(
        "CREATE TABLE IF NOT EXISTS fill_edges (fill_id TEXT PRIMARY KEY, ts REAL, exchange_id TEXT, market_id TEXT, "
        "side TEXT, price REAL, qty REAL, fv REAL, edge REAL, rule TEXT, locked REAL)")


def test_h210d_in_the_engine_steps_replacements_a_fill_a_restart_and_off(cfg, tmp_path):
    """C the anchor (the offer form under 0.145: 0.140 / 0.130 / 0.120, 375,000 a level), K / D / E (0.055 / 0.045 / 0.035
    under 0.060); cash enough that the line does not bind. The walls live since 73 h ago"""
    eng, c, u, now = _setup(cfg, tmp_path, pin=("C", "P"))
    _fills_table(eng)
    c.dump_hold_step_h, c.dump_hold_step_from = 72.0, _iso(now - 73 * H)
    out = _five(eng, c, 5_000_000.0, now)
    assert _quotes(out, "C") == [(0.14, 375_000), (0.135, 375_000), (0.125, 375_000)]
    assert _quotes(out, "K") == [(0.055, 100_000), (0.05, 100_000), (0.04, 100_000)]
    kv = json.loads(eng.store.one("SELECT value FROM kv WHERE key='hold_step'")["value"])
    assert [d["steps"] for d in kv["C"]["levels"]] == [0, 1, 1] and kv["C"]["read"] == now
    assert eng._hold_walls_hb["C"]["steps"][1] == [0.135, 0.13, 1, now]
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'hold walls (210d): C level 2: 0.130 -> 0.135 - no "
                           "fill on it for 73 h%'")
    st = {ex: _rest(out, ex) for ex in ("C", "K", "D", "E")}
    # the hourly re-set: nothing moves (the clocks restarted at the steps)
    assert not [i for i in _five(eng, c, 5_000_000.0, now + H, st=st) if i.exchange_id == "C"]
    # 72 h on: C's level 3 steps to 0.130 (one under level 2), as one replacement of its 0.125 order
    out2 = _five(eng, c, 5_000_000.0, now + 72 * H + 60, st=st)
    c_ = [i for i in out2 if i.exchange_id == "C"]
    assert [(i.kind, i.price, i.cancel_order_ids) for i in c_] == [("quote", 0.13, ["C2"])]
    assert "its level re-priced from 0.125 (210d)" in c_[0].reason
    st["C"] = _rest([i for i in out if i.exchange_id == "C" and i.price != 0.125] + c_, "C")
    # a fill on it (0.130) - back to its base 0.120 at the next re-set, again one replacement
    eng.store.execute("INSERT INTO fill_edges(fill_id, ts, exchange_id, market_id, side, price, qty, fv, edge, rule) VALUES"
                      "('f1', ?, 'C', 'mC', 'buy', 0.13, 50000, 0.12, -500, 'hold:wall-b0.130: hold walls (210): C YES bid')",
                      (now + 72.5 * H,))
    out3 = _five(eng, c, 5_000_000.0, now + 73 * H + 120, st=st)
    c3 = [i for i in out3 if i.exchange_id == "C"]
    assert [(i.kind, i.price, i.cancel_order_ids) for i in c3] == [("quote", 0.12, ["C2"])]
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'hold walls (210d): C level 3 (0.130): 1 fill(s), "
                           "50,000 shares%its clock restarts and its 2 step(s) over its base reset: back to 0.120'")
    st["C"] = _rest([i for i in out if i.exchange_id == "C" and i.price in (0.14, 0.135)] + c3, "C")
    # a restart: the state comes back from kv - its walls rest as planned, nothing written, no step before its clock has run
    eng._hold_walls_st, eng._hold_step_st = {}, None
    out4 = _five(eng, c, 5_000_000.0, now + 74 * H + 180, st=st)
    assert not [i for i in out4 if i.exchange_id == "C"]
    assert [d["steps"] for d in json.loads(eng.store.one("SELECT value FROM kv WHERE key='hold_step'")["value"])["C"][
        "levels"]] == [0, 1, 0]
    _off(c)
    c.dump_hold_step_h, c.dump_hold_step_from = 0.0, ""


def test_h210d_off_is_210c_and_writes_no_state(cfg, tmp_path):
    eng, c, u, now = _setup(cfg, tmp_path, pin=("C", "P"))
    out = _five(eng, c, 5_000_000.0, now)
    assert _quotes(out, "C") == [(0.14, 375_000), (0.13, 375_000), (0.12, 375_000)]
    assert eng.store.one("SELECT value FROM kv WHERE key='hold_step'") is None and eng._hold_walls_hb["C"]["steps"] is None
    _off(c)


def _rest_at(out, ex, ask):
    """that market's quotes resting as placed (K / D / E), its best offer moved to `ask`"""
    od, meta = [], {}
    for k, i in enumerate(i for i in out if i.kind == "quote" and i.exchange_id == ex):
        o, m = _tq(f"{ex}{k}", "bid", i.price, i.qty, ex, i.strategy)
        od.append(o)
        meta[o.order_id] = m
    return make_state(make_fv(0.05), bids=[(0.04, 1_000)], asks=[(ask, 1_000)], mid=f"m{ex}", ex=ex, orders=od, meta=meta)


def test_h210d_a_base_move_alone_is_210cs_only_a_step_or_a_reset_links_the_old_order(cfg, tmp_path):
    """the forced cell (10-12 21:2x): a re-priced level is one replacement only where 210d moved it (its steps changed);
    a base move alone - the offer re-set, the A54 refresh - is placed as 210c places it, the old price's order a stray"""
    eng, c, u, now = _setup(cfg, tmp_path, pin=("C", "P"))
    _fills_table(eng)
    c.dump_hold_step_h, c.dump_hold_step_from = 72.0, _iso(now - 73 * H)
    out = _five(eng, c, 5_000_000.0, now)
    assert _quotes(out, "K") == [(0.055, 100_000), (0.05, 100_000), (0.04, 100_000)]  # (steps 0 / 1 / 1)
    # the offer 0.060 -> 0.065: the bases 0.060 / 0.050 / 0.040, the steps kept - 0.060 / 0.055 / 0.045
    st = {ex: _rest(out, ex) for ex in ("C", "D", "E")}
    st["K"] = _rest_at(out, "K", 0.065)
    k_ = [i for i in _five(eng, c, 5_000_000.0, now + H, st=st) if i.exchange_id == "K"]
    assert [(i.kind, i.price, i.cancel_order_ids) for i in k_] == [
        ("quote", 0.06, []), ("quote", 0.045, []), ("cancel", None, ["K1", "K2"])]  # (0.055's K0 rests on as level 2)
    assert all("re-priced" not in i.reason for i in k_)
    assert [d["steps"] for d in json.loads(eng.store.one("SELECT value FROM kv WHERE key='hold_step'")["value"])["K"][
        "levels"]] == [0, 1, 1]
    _off(c)
    c.dump_hold_step_h, c.dump_hold_step_from = 0.0, ""


def test_h210d_adjacent_levels_stepping_together_the_top_takes_the_bottoms_old_order(cfg, tmp_path):
    """the forced cell (10-12 21:2x): K's levels a tick apart (the best offer 0.060 less 0.010 / 0.015 / 0.020: 0.050 /
    0.045 / 0.040) all step at one re-set, each onto the old price of the one above - 0.055 takes 0.040's order as one
    replacement, 0.050 and 0.045 rest on as they are (abcbceb placed 0.055 plain and cancelled 0.040 as a stray)"""
    eng, c, u, now = _setup(cfg, tmp_path, pin=("C", "P"))
    _fills_table(eng)
    c.dump_hold_offer_offs = [0.010, 0.015, 0.020]
    c.dump_hold_step_h, c.dump_hold_step_from = 72.0, _iso(now - 70 * H)
    out = _five(eng, c, 5_000_000.0, now)
    assert _quotes(out, "K") == [(0.05, 100_000), (0.045, 100_000), (0.04, 100_000)]  # (70 h: no step)
    st = {ex: _rest(out, ex) for ex in ("C", "K", "D", "E")}
    k_ = [i for i in _five(eng, c, 5_000_000.0, now + 3 * H, st=st) if i.exchange_id == "K"]
    assert [(i.kind, i.price, i.cancel_order_ids) for i in k_] == [("quote", 0.055, ["K2"])]
    assert "its level re-priced from 0.050 (210d, in place of the order at 0.040)" in k_[0].reason
    assert [d["steps"] for d in json.loads(eng.store.one("SELECT value FROM kv WHERE key='hold_step'")["value"])["K"][
        "levels"]] == [1, 1, 1]
    _off(c)
    c.dump_hold_step_h, c.dump_hold_step_from, c.dump_hold_offer_offs = 0.0, "", [0.005, 0.015, 0.025]


def test_h210d_a_step_at_the_first_run_replaces_the_walls_resting_at_their_bases(cfg, tmp_path):
    """no stored state yet (the deploy) and a clock already past 72 h (a deploy after 10-15 13:54): the walls rest at their
    bases (210c's), so each level that steps replaces its base's order (0f46d4f placed them plain and cancelled the old as
    strays - the forced cell at abcbceb, a loop with two of 954's levels empty)"""
    eng, c, u, now = _setup(cfg, tmp_path, pin=("C", "P"))
    _fills_table(eng)
    out = _five(eng, c, 5_000_000.0, now)  # (210c's walls: K at 0.055 / 0.045 / 0.035)
    assert _quotes(out, "K") == [(0.055, 100_000), (0.045, 100_000), (0.035, 100_000)]
    st = {ex: _rest(out, ex) for ex in ("C", "K", "D", "E")}
    eng._hold_walls_st = {}  # (a restart with the kit)
    c.dump_hold_step_h, c.dump_hold_step_from = 72.0, _iso(now - 73 * H)
    k_ = [i for i in _five(eng, c, 5_000_000.0, now + 60, st=st) if i.exchange_id == "K"]
    assert [(i.kind, i.price, i.cancel_order_ids) for i in k_] == [("quote", 0.05, ["K1"]), ("quote", 0.04, ["K2"])]
    assert "its level re-priced from 0.045 (210d)" in k_[0].reason
    _off(c)
    c.dump_hold_step_h, c.dump_hold_step_from = 0.0, ""
