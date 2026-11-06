"""The strategist's 10-12 20:2x item 3 and 20:3x item 1 (210c, ORDERS_STRAT_10-12_2016_A / 2018_A): 1065's target to
800,000, its walls a third of the target a level, its own cap at 35% of the smoothed bid base (raw logged) so the target
fits at its wall prices; 954 and the others at dump_hold_cap_pct (25%). As built: catcher.dump_hold_cap_pct_by {market: %},
in place of dump_hold_cap_pct for that market (Engine.hold_step: its stop, the heartbeat, the logs)."""
from conftest import make_fv, make_state
from test_catcher_unwind import _tq
from test_h210_1012 import _quotes
from test_h210b_1012 import THIRD, _off
from test_hold_1011 import _ms, _setup


def test_h210c_a_market_s_own_cap_in_place_of_the_common_one(cfg, tmp_path):
    eng, c, u, now = _setup(cfg, tmp_path)  # (C holds 120,000 YES at 0.13625: 16,350 at cost)
    c.dump_hold_by = {"C": 450_000}
    eng._cap_bank, eng._cap_base_hb = 100_000.0, {"bid": 99_000.0}
    c.dump_hold_cap_pct = 15.0  # (the common cap 15,000: C stops)
    assert eng.hold_step({"mC": _ms()}, now) == {"C"} and eng._hold_stop[1] == {"C": "cap"}
    c.dump_hold_cap_pct_by = {"C": 20.0}  # (its own: 20,000 - its bids resume)
    assert eng.hold_step({"mC": _ms()}, now + 1) == set()
    hb = eng._hold_hb["markets"]["C"]
    assert hb["cap_pct"] == 20.0 and hb["cap"] == 20_000.0 and hb["cap_raw"] == 19_800.0
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'hold mode: C its stock at cost 16,350 is under its cap "
                           "20,000 again%'")
    c.dump_hold_cap_pct_by = {"C": 16.0}  # (its own under the stock: it stops, the log with its own %)
    assert eng.hold_step({"mC": _ms()}, now + 2) == {"C"}
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'hold mode: C its stock at cost 16,350 reaches its cap "
                           "16,000 (16% of the smoothed bid base 100,000; raw 15,840)%'")
    c.dump_hold_cap_pct_by = {"X": 50.0}  # (another market named: C at the common cap again)
    assert eng.hold_step({"mC": _ms()}, now + 3) == {"C"} and eng._hold_hb["markets"]["C"]["cap_pct"] == 15.0
    c.dump_hold_cap_pct, c.dump_hold_cap_pct_by, c.dump_hold_by = 25.0, {}, {}


def _five_by(eng, c, cash, now, by):
    """test_h210b_1012._five's book (C the anchor at 375,000 a level, K / D / E at the best offer 0.06 less the offs, P the
    dump play's wall 45,000, the floor 10% of 1,000,000) with these targets"""
    c.dump_hold_by = dict(by)
    c.dump_hold_levels = {"C": "offer", "K": "offer", "D": "offer", "E": "offer"}
    c.dump_hold_level_qty_by = {"C": 375_000}
    c.dump_hold_keep_frac_by = {"K": THIRD}
    eng._cap_bank, eng._cap_base_hb = 1_000_000.0, {"bid": 1_000_000.0}
    w1, mw = _tq("PW", "bid", 0.12, 375_000, "P", "catcher:wall-cb0.120")
    p = make_state(make_fv(0.12), bids=[(0.11, 1_000)], asks=[(0.13, 1_000)], mid="mP", ex="P", orders=[w1], meta={"PW": mw})
    states = {"mC": _ms(), "mP": p}
    for ex in ("K", "D", "E"):
        states[f"m{ex}"] = make_state(make_fv(0.05), bids=[(0.04, 1_000)], asks=[(0.06, 1_000)], mid=f"m{ex}", ex=ex)
    return eng.hold_walls(states, now, cash=cash)


def test_h210c_the_target_at_800k_a_third_a_level_and_its_own_cap_in_the_re_set_line(cfg, tmp_path):
    """K (1065's place) at 800,000: 266,666 a level at full size (36,000 at its prices). The free-cash line binds (room
    6,000 after the anchor) and K's least, a third of its full size (12,000), is more than the room: K takes all of it
    (x0.1667: 44,444 a level) and D and E go. The re-set's line names K's own cap (35%) and D's (25%)"""
    eng, c, u, now = _setup(cfg, tmp_path, pin=("C", "P"))
    c.dump_hold_cap_pct_by = {"K": 35.0}
    out = _five_by(eng, c, 297_250.0, now, {"C": 800_000, "K": 800_000, "D": 300_000, "E": 300_000})
    assert _quotes(out, "K") == [(0.055, 44_444), (0.045, 44_444), (0.035, 44_444)]
    assert _quotes(out, "D") == _quotes(out, "E") == []
    assert _quotes(out, "C") == [(0.14, 375_000), (0.13, 375_000), (0.12, 375_000)]
    hb = eng._hold_hb["markets"]
    assert hb["K"]["cap_pct"] == 35.0 and hb["K"]["cap"] == 350_000.0 and hb["D"]["cap_pct"] == 25.0
    assert eng._hold_hb["walls"]["K"]["full"] == [[0.055, 266_666], [0.045, 266_666], [0.035, 266_666]]
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'hold walls (210): K re-set%target 800,000, held 0, "
                           "left 800,000; its band cap 350,000 (35% of the smoothed bid base 1,000,000; raw 350,000)%'")
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'hold walls (210): D re-set%its band cap 250,000 (25% of "
                           "the smoothed bid base 1,000,000;%'")
    _off(c)
    c.dump_hold_cap_pct_by = {}
