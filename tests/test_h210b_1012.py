"""The strategist's 10-12 14:1x item 2 (210b, ORDERS_STRAT_10-12_1409_A): the shrink order under the free-cash line and the
floor - 954 whole first (the anchor), then 1065 at no less than a third of its full size, then 1035 / 967 / 874 in
proportion; 1077's wall keeps its priority (the dump play's walls come off the line first, as in 210a). As built: the
walls that are not anchors shrink in proportion (210a) until a market in catcher.dump_hold_keep_frac_by reaches its least;
it holds there while the others absorb the cut; with less room than its kept part it shrinks too; the anchor last. The
key empty: 210a's order exactly."""
from conftest import make_fv, make_state
from test_catcher_unwind import _tq
from test_h210_1012 import _quotes
from test_hold_1011 import _ms, _setup

from sigcup.engine import Engine

H = 3600.0
THIRD = 0.3333333333333333  # (the kit's figure: the double nearest a third)


def test_h210b_hold_shrink_the_order_by_market():
    full = {"1065": 39_416.67, "1035": 22_500.0, "967": 33_750.0, "874": 38_250.0}  # (210a's full sizes, at their prices)
    keep = {"1065": THIRD}
    # today's figures (B's 13:4x gate): the floor's line 49,962 less 954 whole (33,750) = 16,212 for the four
    k, by = Engine.hold_shrink(16_212.0, full, keep)
    assert by["1065"] == THIRD and abs(k - (16_212.0 - 39_416.67 / 3) / 94_500.0) < 1e-12
    assert by["1035"] == by["967"] == by["874"] == k and 0.0325 < k < 0.0326
    # 12:04's copy (88,621 less 33,750 = 54,871): the four in proportion at x0.4097, over the third - 210a's figure
    k2, by2 = Engine.hold_shrink(54_871.0, full, keep)
    assert abs(k2 - 54_871.0 / sum(full.values())) < 1e-12 and set(by2.values()) == {k2}
    # less room than 1065's third: 1065 under it, the three gone
    k3, by3 = Engine.hold_shrink(10_000.0, full, keep)
    assert k3 == 0.0 and abs(by3["1065"] - 10_000.0 / 39_416.67) < 1e-12 and by3["1035"] == by3["967"] == by3["874"] == 0.0
    # room for all: whole; no keep: 210a's one k
    assert Engine.hold_shrink(200_000.0, full, keep) == (1.0, {ex: 1.0 for ex in full})
    k5, by5 = Engine.hold_shrink(16_212.0, full, {})
    assert abs(k5 - 16_212.0 / sum(full.values())) < 1e-12 and set(by5.values()) == {k5}
    # two kept markets: the lesser keep shares the common k once it is under it, the greater stays at its own
    k6, by6 = Engine.hold_shrink(160.0, {"A": 100.0, "B": 100.0, "C": 100.0}, {"A": 0.79, "B": 0.1})
    assert by6["A"] == 0.79 and abs(k6 - 0.405) < 1e-12 and by6["B"] == by6["C"] == k6


def _five(eng, c, cash, now, keep=None, st=None):
    """C the anchor (375,000 a level at 0.140 / 0.130 / 0.120: 146,250), K / D / E at the best offer 0.06 less the offs
    (100,000 a level at 0.055 / 0.045 / 0.035: 13,500 each), P the dump play's wall (45,000); the floor 10% of the smoothed
    base 1,000,000 (100,000)"""
    c.dump_hold_by = {"C": 800_000, "K": 300_000, "D": 300_000, "E": 300_000}
    c.dump_hold_levels = {"C": "offer", "K": "offer", "D": "offer", "E": "offer"}
    c.dump_hold_level_qty_by = {"C": 375_000}
    c.dump_hold_keep_frac_by = {"K": THIRD} if keep is None else dict(keep)
    eng._cap_bank, eng._cap_base_hb = 1_000_000.0, {"bid": 1_000_000.0}
    w1, mw = _tq("PW", "bid", 0.12, 375_000, "P", "catcher:wall-cb0.120")
    p = make_state(make_fv(0.12), bids=[(0.11, 1_000)], asks=[(0.13, 1_000)], mid="mP", ex="P", orders=[w1], meta={"PW": mw})
    st = dict(st or {})
    states = {"mC": st.pop("C", None) or _ms(), "mP": p}
    for ex in ("K", "D", "E"):
        states[f"m{ex}"] = st.pop(ex, None) or make_state(make_fv(0.05), bids=[(0.04, 1_000)], asks=[(0.06, 1_000)],
                                                          mid=f"m{ex}", ex=ex)
    return eng.hold_walls(states, now, cash=cash)


def _rest(out, ex):
    """that market's quotes, resting as placed"""
    od, meta = [], {}
    for k, i in enumerate(i for i in out if i.kind == "quote" and i.exchange_id == ex):
        o, m = _tq(f"{ex}{k}", "bid", i.price, i.qty, ex, i.strategy)
        od.append(o)
        meta[o.order_id] = m
    if ex == "C":
        return _ms(orders=od, meta=meta)
    return make_state(make_fv(0.05), bids=[(0.04, 1_000)], asks=[(0.06, 1_000)], mid=f"m{ex}", ex=ex, orders=od, meta=meta)


def _off(c):
    c.dump_hold_by, c.dump_hold_levels, c.dump_hold_level_qty_by, c.dump_hold_keep_frac_by = {}, {}, {}, {}


def test_h210b_today_the_anchor_whole_k_at_a_third_the_others_absorb_the_cut(cfg, tmp_path):
    """the floor binds (free cash 297,250: the free-cash line 252,250, the floor's 152,250); the anchor whole leaves 6,000:
    K keeps a third (4,500), D and E share the 1,500 left (x0.0556) - 210a would give the three x0.1481 each"""
    eng, c, u, now = _setup(cfg, tmp_path, pin=("C", "P"))
    out = _five(eng, c, 297_250.0, now)
    assert _quotes(out, "C") == [(0.14, 375_000), (0.13, 375_000), (0.12, 375_000)]
    assert _quotes(out, "K") == [(0.055, 33_334), (0.045, 33_334), (0.035, 33_334)]  # (no less than a third of 100,000)
    assert _quotes(out, "D") == _quotes(out, "E") == [(0.055, 5_555), (0.045, 5_555), (0.035, 5_555)]
    fc = eng._hold_hb["fc"]
    assert fc["bound"] == "the floor" and fc["line"] == 152_250.0 and fc["k_anchor"] == 1.0
    assert abs(fc["k_others"] - 0.0556) < 1e-9 and fc["k_keep"] == {"K": 0.3333} and fc["keep_frac"] == {"K": 0.3333}
    assert eng.store.query("SELECT 1 x FROM events_log WHERE level='WARN' AND msg LIKE 'hold walls (210a): the free-cash line "
                           "binds (the floor)%the others shrink x0.056, K kept at x0.333 (210b: its least x0.333 of its full "
                           "size), the anchor x1.000'")
    # the key empty: 210a's order - the three in proportion at x0.1481
    eng2, c2, u2, now2 = _setup(cfg, tmp_path / "b", pin=("C", "P"))
    out2 = _five(eng2, c2, 297_250.0, now2, keep={})
    assert _quotes(out2, "K") == _quotes(out2, "D") == _quotes(out2, "E") == [(0.055, 14_814), (0.045, 14_814), (0.035, 14_814)]
    assert "k_keep" not in eng2._hold_hb["fc"]
    _off(c)


def test_h210b_over_a_third_the_four_in_proportion_as_210a(cfg, tmp_path):
    """room 20,000 for the three (x0.4938, over a third): every one at the common k, the same as 210a"""
    eng, c, u, now = _setup(cfg, tmp_path, pin=("C", "P"))
    out = _five(eng, c, 311_250.0, now)
    for ex in ("K", "D", "E"):
        assert _quotes(out, ex) == [(0.055, 49_382), (0.045, 49_382), (0.035, 49_382)]
    eng2, c2, u2, now2 = _setup(cfg, tmp_path / "b", pin=("C", "P"))
    out2 = _five(eng2, c2, 311_250.0, now2, keep={})
    assert sorted((i.exchange_id, i.price, i.qty) for i in out if i.kind == "quote") == sorted(
        (i.exchange_id, i.price, i.qty) for i in out2 if i.kind == "quote")
    _off(c)


def test_h210b_as_the_line_tightens_the_others_go_then_k_then_the_anchor(cfg, tmp_path):
    eng, c, u, now = _setup(cfg, tmp_path, pin=("C", "P"))
    out = _five(eng, c, 297_250.0, now)
    st = {ex: _rest(out, ex) for ex in ("C", "K", "D", "E")}
    # room 4,800: D and E shrink to x0.0111 (1,111 a level, re-placed), K stays at its third (nothing to write there)
    out2 = _five(eng, c, 296_050.0, now + 60, st=st)
    assert _quotes(out2, "K") == [] and not [i for i in out2 if i.exchange_id == "K"]
    assert _quotes(out2, "D") == _quotes(out2, "E") == [(0.055, 1_111), (0.045, 1_111), (0.035, 1_111)]
    assert _quotes(out2, "C") == []
    # room 3,000, under K's third (4,500): K shrinks (x0.2222), D's and E's walls go
    out3 = _five(eng, c, 294_250.0, now + 120, st=st)
    assert _quotes(out3, "K") == [(0.055, 22_222), (0.045, 22_222), (0.035, 22_222)]
    assert _quotes(out3, "D") == _quotes(out3, "E") == []
    assert sorted(x for i in out3 if i.kind == "cancel" and i.exchange_id == "D" for x in i.cancel_order_ids) == ["D0", "D1", "D2"]
    # the line under the anchor's 146,250 (140,000): K goes too, the anchor shrinks (x0.9573) - the anchor last
    eng2, c2, u2, now2 = _setup(cfg, tmp_path / "b", pin=("C", "P"))
    out4 = _five(eng2, c2, 285_000.0, now2)
    assert _quotes(out4, "C") == [(0.14, 358_974), (0.13, 358_974), (0.12, 358_974)]
    assert _quotes(out4, "K") == _quotes(out4, "D") == _quotes(out4, "E") == []
    _off(c)


def test_h210b_restores_at_the_re_set_and_an_anchor_named_is_still_an_anchor(cfg, tmp_path):
    eng, c, u, now = _setup(cfg, tmp_path, pin=("C", "P"))
    out = _five(eng, c, 297_250.0, now)
    st = {ex: _rest(out, ex) for ex in ("C", "K", "D", "E")}
    # cash back (311,250: x0.4938 for all): nothing grows between re-sets; at the re-set all three at the common k
    assert _five(eng, c, 311_250.0, now + 60, st=st) == []
    out2 = _five(eng, c, 311_250.0, now + H, st=st)
    for ex in ("K", "D", "E"):
        assert _quotes(out2, ex) == [(0.055, 49_382), (0.045, 49_382), (0.035, 49_382)]
    assert eng.store.query("SELECT 1 x FROM events_log WHERE level='WARN' AND msg LIKE 'hold walls (210a): the free-cash line "
                           "binds (the floor)%the others shrink x0.494, the anchor x1.000'")  # (K no longer kept over: said)
    # a keep naming the anchor changes nothing (the anchors shrink last as before)
    eng2, c2, u2, now2 = _setup(cfg, tmp_path / "b", pin=("C", "P"))
    out3 = _five(eng2, c2, 297_250.0, now2, keep={"K": THIRD, "C": 0.5})
    assert _quotes(out3, "C") == [(0.14, 375_000), (0.13, 375_000), (0.12, 375_000)]
    assert eng2._hold_hb["fc"]["k_keep"] == {"K": 0.3333}
    _off(c)


def _c_orders(*specs):
    """C's resting hold walls: (order id, price, shares)"""
    od, meta = [], {}
    for oid, px, q in specs:
        o, m = _tq(oid, "bid", px, q, "C", f"hold:wall-b{px:.3f}")
        od.append(o)
        meta[oid] = m
    return _ms(orders=od, meta=meta)


def test_h210b_retry_a_replacement_its_re_set_missed_while_that_very_order_rests(cfg, tmp_path):
    """14:3x item 1 (B's 954 at 13:54:52: the write budget deferred the 0.020's replacement and 210's 73,427 kept resting
    under size until the next re-set): issued again every loop while the order the re-set meant to replace (by id) still
    rests there; a new wall partly filled since, or a level gone, waits for the re-set as before"""
    eng, c, u, now = _setup(cfg, tmp_path)
    c.dump_hold_by = {"C": 450_000}
    c.dump_hold_levels = {"C": "offer"}
    c.dump_hold_retry = True
    eng._cap_bank, eng._cap_base_hb = 100_000.0, {"bid": 100_000.0}
    old = (("O1", 0.14, 50_000), ("O2", 0.13, 50_000), ("O3", 0.12, 50_000))
    out = eng.hold_walls({"mC": _c_orders(*old)}, now)  # (the re-set: 110,000 a level - all three under size, replaced)
    assert sorted((i.price, i.qty, tuple(i.cancel_order_ids)) for i in out if i.kind == "quote") == [
        (0.12, 110_000, ("O3",)), (0.13, 110_000, ("O2",)), (0.14, 110_000, ("O1",))]
    # the executor placed two; O3's replacement deferred (the write budget): O3 still rests - issued again, the rest kept
    out2 = eng.hold_walls({"mC": _c_orders(("N1", 0.14, 110_000), ("N2", 0.13, 110_000), ("O3", 0.12, 50_000))}, now + 60)
    assert [(i.price, i.qty, i.cancel_order_ids) for i in out2] == [(0.12, 110_000, ["O3"])]
    assert "retried (210b: its re-set missed it)" in out2[0].reason and out2[0].priority == 15
    assert eng._hold_hb["walls"]["C"]["retry"] == ["0.120"]
    assert eng.store.query("SELECT 1 x FROM events_log WHERE level='INFO' AND msg LIKE 'hold walls (210b): C 0.120 - its "
                           "re-set''s replacement was not placed (order O3 still rests at 50,000)%'")
    # N2 partly filled meanwhile (60,000 left): it waits for its re-set as built; O3's retry goes on
    out3 = eng.hold_walls({"mC": _c_orders(("N1", 0.14, 110_000), ("N2", 0.13, 60_000), ("O3", 0.12, 50_000))}, now + 120)
    assert [(i.price, i.cancel_order_ids) for i in out3] == [(0.12, ["O3"])]
    # placed at last (N3): nothing more, the retry over
    out4 = eng.hold_walls({"mC": _c_orders(("N1", 0.14, 110_000), ("N2", 0.13, 60_000), ("N3", 0.12, 110_000))}, now + 180)
    assert out4 == [] and eng._hold_hb["walls"]["C"]["retry"] is None
    # a level whose old order is gone (filled) before its replacement: it waits for the re-set (no retry)
    eng2, c2, u2, now2 = _setup(cfg, tmp_path / "b")
    eng2._cap_bank, eng2._cap_base_hb = 100_000.0, {"bid": 100_000.0}
    eng2.hold_walls({"mC": _c_orders(*old)}, now2)
    assert eng2.hold_walls({"mC": _c_orders(("N1", 0.14, 110_000), ("N2", 0.13, 110_000))}, now2 + 60) == []
    # the key off: 210a - the under-size O3 waits for the next re-set
    c.dump_hold_retry = False
    eng3, c3, u3, now3 = _setup(cfg, tmp_path / "c")
    eng3._cap_bank, eng3._cap_base_hb = 100_000.0, {"bid": 100_000.0}
    eng3.hold_walls({"mC": _c_orders(*old)}, now3)
    assert eng3.hold_walls({"mC": _c_orders(("N1", 0.14, 110_000), ("N2", 0.13, 110_000), ("O3", 0.12, 50_000))},
                           now3 + 60) == []
    c.dump_hold_by, c.dump_hold_levels = {}, {}
