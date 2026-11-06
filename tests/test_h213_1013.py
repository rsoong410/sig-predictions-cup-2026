"""213 (the strategist's 10-13 08:5x a; DECISIONS_STRAT 168): the 900 fix, two flags off by default.

The collision (REPORT_A_900_COLLISION_10-12): a ladder fill, unwind's cheap exit and the sniper's fast exit both rest
for the same shares; A3 takes the ladder's exit down (touch 5 against unwind 4); unwind then steps back for the young
shares by their count (exit_handover off since 10-05 item 7), and the ladder offers again only on its list or where an
order of its own rests - so nobody offers the stock until the lot turns 3 h old. 900 on 10-12 22:03-01:00 (2,303 YES
bought at 0.315), 1051 on 10-10 20:21-20:47 (1,143 YES at 0.09).

- flag 1, unwind.yield_resting: the stock's exit steps back only for the young shares the ladder's resting offers cover;
- flag 2, risk.a3_ladder_exit_kept: A3 ranks unwind's stand-in (the closes unwind places for a market's stock) over the
  ladder's exits (5.5 against 5), and a new ladder exit takes its room from those resting asks before it is cut; the
  engine's named exits under the unwind tag (the strategist's fixed exits, 10-05 item 6f; 1066 on 10-10 20:49 in 1051's
  replay) keep their place over the ladder's, as before.

Engine.plan then A3 (Engine.cap_resting_sells), loop by loop, on one market, from the old A's scratch reproduction."""
import json

import pytest

from sigcup.config import load_config
from sigcup.engine import Engine
from sigcup.strategies.base import PRIORITY_QUOTE, Intent

from conftest import _no_network, cfg, make_fv, make_state  # noqa: F401 (fixtures)
from test_a33_1007 import _fe, _q27
from test_b193_1006 import _fill
from test_b_evening_1005 import NOW
from test_catcher_unwind import _item3, _ladder_engine, _lfill, _tq, engine0

T = 1_801_000_000.0  # the fill (900: 22:00:40)

# the two cases: exchange, shares, cost, the book, unwind:cheap's reach (its ask), the fast exit's price
C900 = dict(ex="900", q=2_303, cost=0.315, fv=0.32, bid=0.315, ask=0.335, reach=(0.30, 0.34, 10, 4), u_px=0.345, x_px=0.33)
C1051 = dict(ex="1051", q=1_143, cost=0.09, fv=0.095, bid=0.09, ask=0.10, reach=(0.08, 0.14, 10, 4), u_px=0.14, x_px=0.095)


def _eng(cfg, tmp_path, c, listed, f1=False, f2=False):
    cfg.unwind.enabled = True
    eng = _ladder_engine(cfg, tmp_path)
    k = cfg.catcher
    _item3(cfg)
    k.touch_on, k.touch_ladder = True, True
    k.touch_mid_lo, k.cheap_mid_lo, k.cheap_by_mid = 0.35, 0.35, True  # (live)
    k.touch_fast_window_s, cfg.sniper.ladder_fast_exits = 180.0, True  # (live)
    k.touch_test_hours, k.touch_test_ratio, k.touch_test_held, k.touch_test_held_min = 2.0, 0.30, True, 500.0  # (A67, live)
    assert cfg.unwind.exit_handover is False  # (live: 10-05 17:2x item 7)
    cfg.unwind.yield_resting, cfg.risk.a3_ladder_exit_kept = f1, f2
    ex = c["ex"]
    eng.touch_list = (lambda states, n: {ex: "bid"}) if listed else (lambda states, n: {})
    eng.cheap_reach = lambda ms, now: c["reach"]
    eng.wall_fit = lambda: {}
    eng.recent_sweeps = lambda now: (set(), set())
    eng.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('touch_fast', ?, ?)",
                      (json.dumps({"X1": T + 11}), T + 11))  # (the sniper's fast exit, 11 s after the fill)
    return eng


def _plan(eng, c, now, orders, full=False):
    rem, meta = [], {}
    for oid, px, q, st in orders:
        o, m = _tq(oid, "ask", px, q, c["ex"], st)
        rem.append(o)
        meta[oid] = m
    a = make_state(make_fv(c["fv"]), bids=[(c["bid"], 5_000)], asks=[(c["ask"], 5_000)], mid="m" + c["ex"], ex=c["ex"],
                   position=c["q"], avg_cost=c["cost"], orders=rem, meta=meta)
    a.race_key = "r" + c["ex"]
    eng._ladder_book_c = eng._touch_stock_loop = None
    out = eng.plan({a.market_id: a}, 100_000.0, 50_000.0, now, False)
    out = eng.cap_resting_sells(out, {a.market_id: a})  # (A3, after everything else: Engine.run_once)
    if full:
        return out
    # (the test config's catchers' far asks - opening orders, not closes - are left out)
    return [(i.strategy, i.kind, i.price, i.qty, list(i.cancel_order_ids or []), (i.reason or "")) for i in out
            if i.exchange_id == c["ex"] and not (i.strategy or "").startswith("catcher:")]


def _u(c):
    return ("U1", c["u_px"], c["q"], "unwind:cheap")


def _x(c):
    return ("X1", c["x_px"], c["q"], f"touch:xa{c['x_px']:.3f}")


def _a3(loop):
    return [x for x in loop if x[0] == "risk:a3"]


def _asks(loop, pre):
    return sum(x[3] for x in loop if x[1] == "quote" and x[0].startswith(pre))


def _cancels(loop, oid):
    return [x for x in loop if x[1] == "cancel" and oid in x[4]]


def test_h213_off_by_default_and_the_rank(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text("[unwind]\nyield_resting = true\n[risk]\na3_ladder_exit_kept = true\n", encoding="utf-8")
    c0, c1 = load_config(None), load_config(p)
    assert (c0.unwind.yield_resting, c0.risk.a3_ladder_exit_kept) == (False, False)
    assert (c1.unwind.yield_resting, c1.risk.a3_ladder_exit_kept) == (True, True)
    r = Engine._a3_rank
    tags = ("unwind:exit0.10", "touch:xa0.330", "touch:xb0.955", "unwind:cheap", "touch:eb0.315")
    assert [r(s) for s in tags] == [3, 5, 5, 4, 25]
    assert [r(s, True) for s in tags] == [3, 5, 5, 5.5, 25]
    # unwind's stand-in (its own closes for the stock) over the ladder's exits; the engine's named exits under the unwind
    # tag, unwind:release and unwind:aged as before
    standin = ("unwind", "unwind:cheap-rec", "unwind:cheap-old", "unwind:cheap-fast", "unwind:cheap-deep", "unwind:buyback",
               "unwind:reach")
    assert [r(s, True) for s in standin] == [5.5] * 7 and [r(s) for s in standin] == [4] * 7
    named = ("unwind:fixedb0.605", "unwind:fixed-take", "unwind:floor3x@0.345", "unwind:monster", "unwind:liquidate",
             "unwind:workout0.30", "unwind:admission", "unwind:cheap-order", "unwind:cheap-bank")
    assert [r(s, True) for s in named] == [r(s) for s in named] == [4] * 9
    assert (r("unwind:release", True), r("unwind:aged", True)) == (1, 16)


@pytest.mark.parametrize("c", [C900, C1051], ids=["900", "1051"])
def test_h213_flags_off_no_exit_until_the_lot_ages(cfg, tmp_path, c):
    """as live (the reproduction): A3 takes the fast exit down, unwind steps back for the young shares by their count,
    and off the ladder's list nobody offers them until the lot is 3 h old"""
    eng = _eng(cfg, tmp_path, c, listed=False)
    l1 = _plan(eng, c, T + 35, [_u(c), _x(c)])  # the fill not yet in fill_edges
    assert [x[4] for x in _a3(l1)] == [["X1"]]
    _lfill(eng, c["ex"], T, "buy", c["cost"], c["q"], f"touch:eb{c['cost']:.3f}")
    l2 = _plan(eng, c, T + 153, [_u(c)])
    assert [x[5] for x in _cancels(l2, "U1")] == ["the touch layer offers this stock itself (afternoon item 1)"]
    assert _plan(eng, c, T + 240, []) == [] and eng._yield_standin == {}  # the hole
    l4 = _plan(eng, c, T + 3 * 3600 + 1, [])
    assert _asks(l4, "unwind") == c["q"]


@pytest.mark.parametrize("c", [C900, C1051], ids=["900", "1051"])
def test_h213_flag1_unwind_stands_in_until_a_ladder_offer_rests(cfg, tmp_path, c):
    """unwind.yield_resting alone: A3 still takes the fast exit down (touch 5), but unwind's ask stays for the young shares
    no ladder offer covers; a stand-in gone is placed again the next loop. Its cost alone: where unwind's ask rests, the
    ladder's new exit has no room under A3 (flag 2's case)"""
    eng = _eng(cfg, tmp_path, c, listed=False, f1=True)
    l1 = _plan(eng, c, T + 35, [_u(c), _x(c)])
    assert [x[4] for x in _a3(l1)] == [["X1"]]
    _lfill(eng, c["ex"], T, "buy", c["cost"], c["q"], f"touch:eb{c['cost']:.3f}")
    l2 = _plan(eng, c, T + 153, [_u(c)])
    assert l2 == [] and eng._yield_standin == {c["ex"]: c["q"]}  # unwind's ask stays
    l3 = _plan(eng, c, T + 240, [])  # had it gone: placed again
    assert [(x[0], x[2], x[3]) for x in l3 if x[1] == "quote"] == [("unwind:cheap", c["u_px"], c["q"])]
    # listed, the ladder's own exit resting beside unwind's: unwind steps back for the shares it covers
    eng2 = _eng(cfg, tmp_path / "b", c, listed=True, f1=True)
    _lfill(eng2, c["ex"], T, "buy", c["cost"], c["q"], f"touch:eb{c['cost']:.3f}")
    l2b = _plan(eng2, c, T + 240, [_x(c), _u(c)])
    assert [x[5] for x in _cancels(l2b, "U1")] == ["the touch layer offers this stock itself (afternoon item 1)"]
    assert eng2._yield_standin == {}
    # flag 1's cost alone: unwind's ask resting, the ladder's new exit is cut by A3 (no room under the shares held)
    l3b = _plan(eng2, c, T + 240, [_u(c)])
    assert l3b == [] and _asks(l3b, "touch:x") == 0


@pytest.mark.parametrize("c", [C900, C1051], ids=["900", "1051"])
def test_h213_both_flags_900_and_1051_keep_an_exit_every_loop(cfg, tmp_path, c):
    """both flags (213 as ordered): at the race A3 cancels unwind's ask and keeps the ladder's fast exit; the fill booked,
    the ladder's resting exit covers the young shares and unwind steps back; the ladder's exit gone, unwind's ask is back
    the next loop; listed, the ladder's own exit is placed over unwind's new stand-in"""
    eng = _eng(cfg, tmp_path, c, listed=False, f1=True, f2=True)
    l1 = _plan(eng, c, T + 35, [_u(c), _x(c)])
    assert [(x[4], x[5]) for x in _a3(l1)] == [(["U1"], f"A3: resting sells over the {c['q']:,} shares held")]
    _lfill(eng, c["ex"], T, "buy", c["cost"], c["q"], f"touch:eb{c['cost']:.3f}")
    assert _plan(eng, c, T + 153, [_x(c)]) == [] and eng._yield_standin == {}  # the ladder's exit rests: covered
    assert _plan(eng, c, T + 240, [_x(c)]) == []  # off the list, its own order resting: it stays
    l3 = _plan(eng, c, T + 240, [])  # the ladder's exit gone (filled, expired or cancelled): unwind's is back
    assert [(x[0], x[2], x[3]) for x in l3 if x[1] == "quote"] == [("unwind:cheap", c["u_px"], c["q"])]
    assert eng._yield_standin == {c["ex"]: c["q"]}
    # listed, nothing resting: the ladder offers and unwind's new stand-in is the one A3 cuts (no overlap placed)
    eng2 = _eng(cfg, tmp_path / "b", c, listed=True, f1=True, f2=True)
    _lfill(eng2, c["ex"], T, "buy", c["cost"], c["q"], f"touch:eb{c['cost']:.3f}")
    l4 = _plan(eng2, c, T + 240, [])
    assert _asks(l4, "touch:x") == c["q"] and _asks(l4, "unwind") == 0 and not _a3(l4)


@pytest.mark.parametrize("c", [C900, C1051], ids=["900", "1051"])
def test_h213_flag2_a_new_ladder_exit_takes_its_room_from_unwinds_resting_ask(cfg, tmp_path, c):
    """unwind's stand-in resting, the ladder (back on its list) offers: A3 cancels unwind's ask (213's reason) and places
    the ladder's exit in the same loop; the loop after, the ladder's exit rests and unwind places nothing"""
    eng = _eng(cfg, tmp_path, c, listed=True, f1=True, f2=True)
    _lfill(eng, c["ex"], T, "buy", c["cost"], c["q"], f"touch:eb{c['cost']:.3f}")
    l1 = _plan(eng, c, T + 240, [_u(c)])
    why = f"A3: unwind's ask gives its room to the ladder's new exit (213) - resting sells over the {c['q']:,} shares held"
    assert [(x[4], x[5]) for x in _a3(l1)] == [(["U1"], why)]
    x = [i for i in l1 if i[1] == "quote" and i[0].startswith("touch:x")]
    assert len(x) == 1 and x[0][3] == c["q"]
    xr = ("X2", x[0][2], c["q"], x[0][0])
    assert _plan(eng, c, T + 265, [xr]) == [] and eng._yield_standin == {}


def _held(rest, held=2_303.0):
    orders, meta = [], {}
    for oid, px, q, st in rest:
        o, m = _tq(oid, "ask", px, q, "A", st)
        orders.append(o)
        meta[oid] = m
    return make_state(make_fv(0.32), bids=[(0.315, 5_000)], asks=[(0.335, 5_000)], mid="mA", ex="A", position=held,
                      avg_cost=0.315, orders=orders, meta=meta)


def _new(strat, q, px=0.33, cancels=()):
    return Intent(strategy=strat, market_id="mA", exchange_id="A", fv=0.32, kind="quote", side="ask", price=px, qty=q,
                  ttl_s=0.0, priority=PRIORITY_QUOTE, cancel_order_ids=list(cancels))


def test_h213_a3_cells(cfg, tmp_path):
    eng = engine0(cfg, tmp_path)

    def run(new, rest, held=2_303.0):
        return [(i.strategy, i.kind, i.qty, i.cancel_order_ids) for i in eng.cap_resting_sells(new, {"mA": _held(rest, held)})]

    U = ("U1", 0.345, 2_303, "unwind:cheap")
    X = ("X1", 0.33, 2_303, "touch:xa0.330")
    # both resting: off, the ladder's exit goes (5 over 4); on, unwind's
    assert run([], [U, X]) == [("risk:a3", "cancel", 0, ["X1"])]
    cfg.risk.a3_ladder_exit_kept = True
    assert run([], [U, X]) == [("risk:a3", "cancel", 0, ["U1"])]
    # a new ladder exit over unwind's resting ask: off, the new exit is cut; on, unwind's ask goes and the exit is placed
    cfg.risk.a3_ladder_exit_kept = False
    assert run([_new("touch:xa0.330", 2_303)], [U]) == []
    cfg.risk.a3_ladder_exit_kept = True
    assert run([_new("touch:xa0.330", 2_303)], [U]) == [("touch:xa0.330", "quote", 2_303, []),
                                                        ("risk:a3", "cancel", 0, ["U1"])]
    # unwind's ask also covered older stock (5,000 held, 2,303 of it young): it goes whole - the older 2,697 wait one loop,
    # and the loop after, unwind's new ask for them fits beside the ladder's resting exit
    U5 = ("U1", 0.345, 5_000, "unwind:cheap")
    assert run([_new("touch:xa0.330", 2_303)], [U5], 5_000.0) == [("touch:xa0.330", "quote", 2_303, []),
                                                                   ("risk:a3", "cancel", 0, ["U1"])]
    assert run([_new("unwind:cheap", 2_697)], [X], 5_000.0) == [("unwind:cheap", "quote", 2_697, [])]
    # only unwind's stand-ins give room: unwind:exit (3) and unwind:release (1) rank above the ladder's exits
    for st in ("unwind:exit0.345", "unwind:release"):
        assert run([_new("touch:xa0.330", 2_303)], [("U1", 0.345, 2_303, st)]) == []
    # nor do the engine's named exits under the unwind tag - the strategist's fixed exits (10-05 item 6f: 1066 on 10-10
    # 20:49, unwind:fixedb0.605 resting for the 2,734 NO held, the ladder's touch:xb0.705 new), floor3x, monster,
    # liquidate, workout: the new ladder exit is cut and, both resting, the ladder's exit goes, as before
    for st in ("unwind:fixeda0.345", "unwind:floor3x@0.345", "unwind:monster", "unwind:liquidate", "unwind:workout0.345"):
        assert run([_new("touch:xa0.330", 2_303)], [("U1", 0.345, 2_303, st)]) == []
        assert run([], [("U1", 0.345, 2_303, st), X]) == [("risk:a3", "cancel", 0, ["X1"])]
    # nor do other plays' resting exits (cov:x 3): the new ladder exit is cut, as before
    assert run([_new("touch:xa0.330", 2_303)], [("C1", 0.345, 2_303, "cov:xa0.345")]) == []
    # new orders ranked above the ladder's exits still shrink first (a new unwind stand-in), with nothing cancelled
    assert run([_new("unwind:cheap", 2_303), _new("touch:xa0.330", 2_303)], []) == [("touch:xa0.330", "quote", 2_303, [])]
    # only as many as the ladder's new exits need: 1,000, two unwind asks resting - the least important goes first
    two = [("U1", 0.345, 1_303, "unwind:cheap"), ("A1", 0.36, 1_000, "unwind:aged")]
    assert run([_new("touch:xa0.330", 1_000)], two) == [("touch:xa0.330", "quote", 1_000, []),
                                                        ("risk:a3", "cancel", 0, ["A1"])]
    # a take on the closing side carries the cancels, as before
    tk = Intent(strategy="unwind:take", market_id="mA", exchange_id="A", fv=0.32, kind="take", side="ask", price=0.315,
                qty=100)
    out = run([_new("touch:xa0.330", 2_203), tk], [U])
    assert ("unwind:take", "take", 100, ["U1"]) in out and ("touch:xa0.330", "quote", 2_203, []) in out


def test_h213_a33_resize_reads_the_same_order(cfg, tmp_path):
    """A33 (risk.exit_fill_net): the least important new close shrinks first - with flag 2 unwind's before the ladder's"""
    eng = engine0(cfg, tmp_path)
    _fe(eng)
    t_read = NOW - 24.0
    eng._pos_read_at = t_read
    st = {"m1027": make_state(make_fv(0.95), bids=[(0.95, 1_000)], asks=[(0.96, 1_000)], mid="m1027", ex="1027",
                              position=-2_134.0, avg_cost=0.045)}
    for fid, ts in (("F1", t_read + 5), ("F2", t_read + 15)):
        _fill(eng, fid, ts, "1027", "buy", 0.955, 558, rule="touch:xb0.955")
    cfg.risk.exit_fill_net, cfg.risk.exit_fill_net_book_s = True, 0.0

    def qs():
        return [_q27("unwind:buyback", "bid", 0.96, 1_134), _q27("touch:xb0.955", "bid", 0.955, 1_000, ["OLD"])]

    assert [(i.strategy, i.qty) for i in eng.exit_fill_net(qs(), st)] == [("unwind:buyback", 1_018)]  # off: as before
    cfg.risk.a3_ladder_exit_kept = True
    assert [(i.strategy, i.qty) for i in eng.exit_fill_net(qs(), st)] == [("unwind:buyback", 18), ("touch:xb0.955", 1_000)]
