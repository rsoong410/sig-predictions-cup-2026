"""213b (the strategist's 10-13 08:5x g; DECISIONS_STRAT 174): "the free-cash line and the floor count every wall-class
entry (catcher walls, dump walls, hold walls), 1059's 250k @ 0.925 included; the ladders' lots stay out. Base and shrink
order unchanged." As built: catcher.dump_hold_fc_walls (["catcher:wall"] in the kit) - beside the dump list's markets and
dump_hold_fc_also's, every market's resting catcher walls that spend cash on a fill count, at the cash a fill uses, the
market's stock netted against its other orders (its closes) first. Off ([]): 213a."""
from conftest import make_fv, make_state
from test_catcher_unwind import _tq
from test_h210_1012 import _quotes
from test_h210b_1012 import THIRD, _off
from test_hold_1011 import _ms, _setup

from sigcup.config import load_config


def _six(eng, c, cash, now, w_orders=(), w_pos=0.0):
    """_five's five (C the anchor 146,250; K / D / E 13,500 each at full size; P the dump play's wall 45,000; the floor 10% of
    the smoothed base 1,000,000) and W, a catcher market outside the dump list (1059's form): w_orders [(id, side, px, qty,
    strategy)], w_pos its stock (NO < 0)"""
    c.dump_hold_by = {"C": 800_000, "K": 300_000, "D": 300_000, "E": 300_000}
    c.dump_hold_levels = {"C": "offer", "K": "offer", "D": "offer", "E": "offer"}
    c.dump_hold_level_qty_by = {"C": 375_000}
    c.dump_hold_keep_frac_by = {"K": THIRD}
    eng._cap_bank, eng._cap_base_hb = 1_000_000.0, {"bid": 1_000_000.0}
    w1, mw = _tq("PW", "bid", 0.12, 375_000, "P", "catcher:wall-cb0.120")
    p = make_state(make_fv(0.12), bids=[(0.11, 1_000)], asks=[(0.13, 1_000)], mid="mP", ex="P", orders=[w1], meta={"PW": mw})
    od, meta = [], {}
    for oid, side, px, q, strat in w_orders:
        o, m = _tq(oid, side, px, q, "W", strat)
        od.append(o)
        meta[oid] = m
    w = make_state(make_fv(0.93), bids=[(0.92, 1_000)], asks=[(0.935, 1_000)], mid="mW", ex="W", position=w_pos,
                   avg_cost=0.08 if w_pos < 0 else 0.9, orders=od, meta=meta)
    states = {"mC": _ms(), "mP": p, "mW": w}
    for ex in ("K", "D", "E"):
        states[f"m{ex}"] = make_state(make_fv(0.05), bids=[(0.04, 1_000)], asks=[(0.06, 1_000)], mid=f"m{ex}", ex=ex)
    return eng.hold_walls(states, now, cash=cash)


WALL = ("CW", "ask", 0.925, 250_000, "catcher:wall-ca0.925")  # (1059's: buys NO at 0.075 - 18,750 if it all fills)


def test_h213b_off_by_default():
    assert load_config(None).catcher.dump_hold_fc_walls == []


def test_h213b_1059s_wall_counts_in_the_line_and_the_floor(cfg, tmp_path):
    """cash 340,000: off, the floor's line 195,000 leaves the others 48,750 against their 40,500 - whole; with 1059's wall
    (18,750) the line is 176,250, the others' room 30,000: K, D and E at x0.7407 (the shrink order as before)"""
    eng, c, u, now = _setup(cfg, tmp_path, pin=("C", "P"))
    out = _six(eng, c, 340_000.0, now, [WALL])
    fc = eng._hold_hb["fc"]
    assert fc["dump_walls"] == 45_000.0 and fc["line"] == 195_000.0 and "walls_by" not in fc and not fc["binding"]
    assert _quotes(out, "K") == [(0.055, 100_000), (0.045, 100_000), (0.035, 100_000)]
    eng2, c2, u2, now2 = _setup(cfg, tmp_path / "on", pin=("C", "P"))
    c2.dump_hold_fc_walls = ["catcher:wall"]
    out2 = _six(eng2, c2, 340_000.0, now2, [WALL])
    fc2 = eng2._hold_hb["fc"]
    assert fc2["dump_walls"] == 63_750.0 and fc2["walls_by"] == {"W": 18_750.0}
    assert fc2["line_fc"] == 276_250.0 and fc2["line"] == 176_250.0 and fc2["bound"] == "the floor" and fc2["binding"]
    assert _quotes(out2, "C") == [(0.14, 375_000), (0.13, 375_000), (0.12, 375_000)]  # (the anchor whole)
    for ex in ("K", "D", "E"):
        assert _quotes(out2, ex) == [(0.055, 74_074), (0.045, 74_074), (0.035, 74_074)]
    assert eng2.store.query("SELECT 1 x FROM events_log WHERE level='WARN' AND msg LIKE 'hold walls (210a): the free-cash line "
                            "binds (the floor) - free cash 340,000 less the dump play''s resting walls 63,750 (of which the "
                            "catcher''s walls beyond the dump list W 18,750, 213b) = 276,250; the floor: free cash less the "
                            "dump play''s walls 63,750 less 10% of the smoothed bid base 1,000,000 (100,000; %'")
    # under the anchor: the others go first, then the anchor shrinks (cash 290,000: the line 126,250 under its 146,250)
    out3 = _six(eng2, c2, 290_000.0, now2 + 3_600, [WALL])
    assert abs(eng2._hold_hb["fc"]["k_anchor"] - 126_250 / 146_250) < 1e-4 and eng2._hold_hb["fc"]["k_others"] == 0.0
    assert not _quotes(out3, "K")
    _off(c)
    _off(c2)
    c2.dump_hold_fc_walls = []


def test_h213b_the_markets_stock_nets_against_its_closes_first(cfg, tmp_path):
    eng, c, u, now = _setup(cfg, tmp_path, pin=("C", "P"))
    c.dump_hold_fc_walls = ["catcher:wall"]

    def walls(orders, pos):
        _six(eng, c, 5_000_000.0, now, orders, pos)
        return (eng._hold_hb["fc"].get("walls_by") or {}).get("W", 0.0)

    # 1059 this morning: 22,567 NO held, unwind's bid for it (returns cash) and the catcher's NO wall - all 18,750
    rec = ("U1", "bid", 0.905, 22_567, "unwind:cheap-rec")
    assert walls([WALL, rec], -22_567.0) == 18_750.0
    # 100,000 YES held and no close: the wall's first 100,000 sell it (cash back) - 150,000 count (11,250)
    assert abs(walls([WALL], 100_000.0) - 11_250.0) < 1e-6
    # the same with unwind's ask for the 100,000 resting: the close takes the stock first - the wall counts whole
    assert walls([WALL, ("U2", "ask", 0.95, 100_000, "unwind:cheap")], 100_000.0) == 18_750.0
    # a catcher wall bid (buys YES at 0.05) counts at its price; the ladders' and the lottery's orders stay out
    other = [("B1", "bid", 0.05, 100_000, "catcher:wall-b0.050"), ("T1", "bid", 0.9, 50_000, "touch:eb0.900"),
             ("L1", "bid", 0.01, 10_000, "lottery:b0.010"), ("S1", "bid", 0.9, 10_000, "sl:eb0.900")]
    assert walls(other, 0.0) == 5_000.0
    # a market on the dump list keeps 13:2x-c's rule (every order that spends cash, whatever its label): not counted twice
    c.dump_hold_fc_also = ["W"]
    _six(eng, c, 5_000_000.0, now, [WALL, ("T1", "bid", 0.9, 50_000, "touch:eb0.900")], 0.0)
    fc = eng._hold_hb["fc"]
    assert "walls_by" not in fc and fc["dump_walls"] == 45_000.0 + 18_750.0 + 45_000.0
    c.dump_hold_fc_also, c.dump_hold_fc_walls = [], []
    _off(c)
