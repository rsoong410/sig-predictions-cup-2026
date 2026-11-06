"""The strategist's orders of 10-07 08:5x, item A33: the day tarball for B's 201, each switch off by default.
- risk.self_cross_keep (B's 995, 05:37-05:54): a quote the self-cross guard holds back no longer cancels the order it
  would replace, unless that order is larger than the quote;
- risk.exit_fill_net (B's 1027, 03:37): the closes the executor places are re-sized from the position as read, net of the
  closing fills booked in fill_edges since the read;
- unwind.dead_cash_flip_out: a named market whose position changes sides is seen out (B, 10-06 17:3x, 1076);
- unwind.dead_cash_dump_h: dump-size stock is outside the dead-cash rule only that many hours after its last exit fill;
- unwind.dead_cash_mid_in: the mid catcher's lots in the dead-cash rule's scope, cost + 1 tick and the rule's steps."""
from sigcup.executor import LiveExecutor
from sigcup.strategies.base import PRIORITY_QUOTE, Intent
from sigcup.tournament.client import TournamentClient

from conftest import make_fv, make_state
from test_b193_1006 import _fill, _setup, _st
from test_b_evening_1005 import NOW, _wlot
from test_catcher_unwind import _tq, engine0
from test_mid_1005 import _mfill, _mid_engine, _mid_state, _q, _set_centre
from test_review_regressions import mine_open, world  # noqa: F401 - the simulated platform (fixture)


# ---------------------------------------------------------------- 995: the self-cross guard keeps the replaced order
def _selfx_state(ex="995"):
    """995 at 05:36: 7,064 YES held; the ladder's own YES bid rests at 0.145, the cheap side's aged-lot exit at 0.150"""
    ob, mb = _tq("EB", "bid", 0.145, 731, ex, "touch:eb0.145")
    ox, mx = _tq("X150", "ask", 0.150, 5_400, ex, "unwind:cheap-rec")
    return make_state(make_fv(0.10), bids=[(0.14, 5_000)], asks=[(0.16, 5_000)], mid="m" + ex, ex=ex, position=7_064.0,
                      avg_cost=0.16, orders=[ob, ox], meta={"EB": mb, "X150": mx})


def _repl(qty, ex="995"):
    """the exit re-priced to 0.145, onto our own ladder bid: it replaces the 0.150 exit"""
    return Intent(strategy="unwind:cheap-rec", market_id="m" + ex, exchange_id=ex, fv=0.10, kind="quote", side="ask",
                  price=0.145, qty=qty, ttl_s=0.0, priority=PRIORITY_QUOTE - 1, cancel_order_ids=["X150"],
                  reason="the cheap side's aged-lot exit at its recovery price")


def test_a33_995_a_quote_held_back_by_the_self_cross_guard_keeps_the_order_it_would_replace(cfg, tmp_path):
    eng = engine0(cfg, tmp_path)
    st = {"m995": _selfx_state()}
    out = eng.no_self_cross([_repl(6_243)], st)  # off: as at 05:36:57 - held back, and the 0.150 exit cancelled anyway
    assert [(i.kind, i.cancel_order_ids) for i in out] == [("cancel", ["X150"])]
    cfg.risk.self_cross_keep = True
    out = eng.no_self_cross([_repl(6_243)], st)  # on: held back, the 0.150 exit stays
    assert out == [] and eng._selfx_kept == 1
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'self-cross guard (A33): 1 orders kept%'")
    out = eng.no_self_cross([_repl(3_000)], st)  # the loop sized the new one smaller: the larger one goes as before
    assert [(i.kind, i.cancel_order_ids) for i in out] == [("cancel", ["X150"])] and "larger" in out[0].reason
    ok = Intent(strategy="unwind:cheap-rec", market_id="m995", exchange_id="995", fv=0.10, kind="quote", side="ask",
                price=0.155, qty=6_243, ttl_s=0.0, priority=PRIORITY_QUOTE - 1, cancel_order_ids=["X150"])
    assert eng.no_self_cross([ok], st) == [ok]  # a replacement that crosses nothing goes out as before


# ---------------------------------------------------------------- 1027: closes net of the fills booked since the read
def _fe(eng):
    eng.store.conn.executescript(
        "CREATE TABLE IF NOT EXISTS fill_edges (fill_id TEXT PRIMARY KEY, ts REAL, exchange_id TEXT, market_id TEXT, "
        "side TEXT, price REAL, qty REAL, fv REAL, edge REAL, rule TEXT, locked REAL)")


def _q27(strategy, side, px, q, cancels=()):
    return Intent(strategy=strategy, market_id="m1027", exchange_id="1027", fv=0.95, kind="quote", side=side, price=px,
                  qty=q, ttl_s=0.0, priority=PRIORITY_QUOTE, cancel_order_ids=list(cancels))


def test_a33_1027_a_close_is_resized_from_the_position_net_of_the_fills_booked_since_it_was_read(cfg, tmp_path):
    eng = engine0(cfg, tmp_path)
    _fe(eng)
    t_read = NOW - 24.0  # the engine's position read: NO 2,134
    eng._pos_read_at = t_read
    st = {"m1027": make_state(make_fv(0.95), bids=[(0.95, 1_000)], asks=[(0.96, 1_000)], mid="m1027", ex="1027",
                              position=-2_134.0, avg_cost=0.045)}
    for fid, ts, side, q in (("F0", t_read - 30, "buy", 558),  # before the read: in the position already
                             ("F1", t_read + 5, "buy", 558), ("F2", t_read + 15, "buy", 558),  # two takes on our exit
                             ("F3", t_read + 10, "sell", 100)):  # a YES sold: it adds NO, never counted
        _fill(eng, fid, ts, "1027", side, 0.955, q, rule="touch:xb0.955")
    qs = [_q27("touch:xb0.955", "bid", 0.955, 2_134, ["OLD"]), _q27("touch:eb0.950", "bid", 0.95, 500)]
    assert [(i.strategy, i.qty) for i in eng.exit_fill_net(qs, st)] == [("touch:xb0.955", 2_134), ("touch:eb0.950", 500)]
    cfg.risk.exit_fill_net, cfg.risk.exit_fill_net_book_s = True, 0.0
    out = eng.exit_fill_net(qs, st)  # 2,134 - 1,116 = 1,018, the NO held at 03:37:03; the ladder's entry is not a close
    assert [(i.strategy, i.qty) for i in out] == [("touch:xb0.955", 1_018), ("touch:eb0.950", 500)]
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'exit re-sized from the position net%1027 NO 2,134%"
                           "1,116 closed since: its new closes 2,134 -> 1,018%'")
    # the least important close shrinks first (A3's order): the ladder's exit (5) before the unwind's (4)
    qs = [_q27("unwind:buyback", "bid", 0.96, 1_134), _q27("touch:xb0.955", "bid", 0.955, 1_000, ["OLD"])]
    out = eng.exit_fill_net(qs, st)
    assert [(i.strategy, i.qty) for i in out] == [("unwind:buyback", 1_018)]
    # fills past the stock: no close at all
    _fill(eng, "F4", t_read + 20, "1027", "buy", 0.955, 2_000, rule="touch:xb0.955")
    assert eng.exit_fill_net([_q27("touch:xb0.955", "bid", 0.955, 2_134)], st) == []


def test_a33_1027_the_executor_places_the_re_sized_closes(world):  # noqa: F811
    from sigcup.tournament.models import OrderRequest

    cfg, store, sim, clock, tmp = world
    cfg.trading.live = True
    wc = TournamentClient(cfg.tournament, transport=sim.transport(), api_key="k", allow_writes=True, sleep=lambda s: None)
    ex = LiveExecutor(cfg, store, wc, clock=clock)
    e = sim.markets["166"].exchange_id
    old = wc.place_order(OrderRequest(e, "yes", "buy", 5, 0.30))
    q = Intent(strategy="touch:xb0.310", market_id="166", exchange_id=e, kind="quote", side="bid", price=0.31, qty=5,
               ttl_s=900, priority=PRIORITY_QUOTE, cancel_order_ids=[str(old.order_id)])
    seen = []

    def net(qs, states):
        seen.append([(i.strategy, i.qty) for i in qs])
        for i in qs:
            i.qty = 3
        return qs

    ex.fill_net = net
    ex.execute([q], {}, "l")
    assert seen == [[("touch:xb0.310", 5)]]
    assert [(o.yes_price, o.remaining) for o in mine_open(sim) if o.exchange_id == e] == [(0.31, 3)]


# ---------------------------------------------------------------- the side flip: a named market changing sides is seen out
def test_a33_a_named_market_that_changes_sides_is_seen_out(cfg, tmp_path):
    for on in (False, True):
        cfg.unwind.dead_cash_flip_out = on
        eng = _setup(cfg, tmp_path / ("on" if on else "off"), named=("1076",))
        _wlot(eng, "L1", "1076", "YES", 0.86, 17_273, NOW - 13 * 3600, origin="catcher:wall-fb0.860")
        st = {"m1076": _st("1076", 17_273, 0.86, [(0.85, 9_000)], [(0.88, 5_000)])}
        assert eng.dead_cash(st, NOW, 150_000.0, {}) == {"1076": [[0.865, 10**9]]}
        # 16:17-17:34 on 10-06: the ladder's NO entries sold the fade stock and went 3,454 short
        _wlot(eng, "L2", "1076", "NO", 0.145, 3_454, NOW + 60, origin="touch:ea0.855")
        short = {"m1076": _st("1076", -3_454, 0.145, [(0.85, 9_000)], [(0.88, 5_000)])}
        lv = eng.dead_cash(short, NOW + 400, 150_000.0, {})
        if not on:  # as on 10-06: the short rejoins by name, a NO exit at its cost + 1 tick (a YES bid at 0.850)
            assert lv == {"1076": [[0.85, 10**9]]}
            continue
        assert lv == {} and eng._dead_st["done"]["1076"] == NOW + 400
        assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'dead cash (193): 1076 changed sides (YES -> NO)%'")
        back = {"m1076": _st("1076", 2_000, 0.86, [(0.85, 9_000)], [(0.88, 5_000)])}
        assert eng.dead_cash(back, NOW + 800, 150_000.0, {}) == {}  # seen out: by its name no more (the 24 h test only)


# ---------------------------------------------------------------- dump-size stock: outside only 48 h after its last exit
def test_a33_dump_stock_is_outside_the_rule_only_48h_after_its_last_exit_fill(cfg, tmp_path):
    eng = _setup(cfg, tmp_path, named=(), auto=True)
    _wlot(eng, "LA", "1074", "YES", 0.1249, 187_886, NOW - 80 * 3600, origin="catcher:wall-cb0.125")
    _fill(eng, "FA", NOW - 50 * 3600, "1074", "sell", 0.140, 335)  # its last exit fill, 50 h ago
    _wlot(eng, "LB", "1077", "YES", 0.150, 29_694, NOW - 60 * 3600, origin="catcher:wall-cb0.150")
    _fill(eng, "FB", NOW - 10 * 3600, "1077", "sell", 0.180, 2_260)  # 10 h ago: still within its hours
    _wlot(eng, "LC", "1066", "NO", 0.255, 9_000, NOW - 30 * 3600, origin="catcher:wall-ca0.745")  # no exit fill, 30 h old
    eng._dump_exit_lv = {"1074": [[0.15, 100_000], [0.16, 87_886]], "1077": [[0.165, 29_694]], "1066": [[0.70, 9_000]]}
    st = {"m1074": _st("1074", 187_886, 0.1249, [(0.12, 10_000)], [(0.15, 10_000)]),
          "m1077": _st("1077", 29_694, 0.150, [(0.14, 10_000)], [(0.17, 10_000)]),
          "m1066": _st("1066", -9_000, 0.255, [(0.72, 10_000)], [(0.76, 10_000)])}
    assert eng.dead_cash(st, NOW, 150_000.0, {}) == {}  # off: dump-size stock is always outside
    cfg.unwind.dead_cash_dump_h = 48.0
    lv = eng.dead_cash(st, NOW + 60, 150_000.0, {})
    assert lv == {"1074": [[0.13, 10**9]]}  # 1074 joins (cost 0.1249 + 1 tick); 1077 (10 h) and 1066 (30 h, none) stay out
    assert eng._dead_hb["dump_in"] == ["1074"]
    eng._dead_cash = lv
    out = eng.fixed_exits(st, [], {})  # the rule's one exit in place of the dump's levels
    assert [(i.exchange_id, i.strategy, i.price, i.qty) for i in out if i.kind == "quote" and i.exchange_id == "1074"] == \
        [("1074", "unwind:fixeda0.130", 0.13, 187_886)]
    assert {i.strategy for i in out if i.kind == "quote" and i.exchange_id == "1077"} == {"unwind:fixeda0.165"}


# ---------------------------------------------------------------- the mid catcher's lots in the dead-cash rule's scope
def _mid_dead(cfg, tmp_path):
    eng = _mid_engine(cfg, tmp_path)
    u = cfg.unwind
    u.dead_cash_on, u.dead_cash_auto, u.dead_cash_markets = True, True, []
    u.dead_cash_h, u.dead_cash_step_h, u.dead_cash_step_fast_h, u.dead_cash_cap_pct = 24.0, 2.0, 1.0, 25.0
    _set_centre(eng, 0.50, NOW - 31 * 3600)
    _mfill(eng, "M1", NOW - 30 * 3600, "buy", 0.44, 4_545, "mid:eb06@0.440")
    _wlot(eng, "LM", "M1", "YES", 0.44, 4_545, NOW - 30 * 3600, origin="mid:eb06@0.440")
    return eng


def test_a33_the_mid_catchers_lots_join_the_dead_cash_rule_at_cost_plus_a_tick(cfg, tmp_path):
    for on in (False, True):
        cfg.unwind.dead_cash_mid_in = on
        eng = _mid_dead(cfg, tmp_path / ("on" if on else "off"))
        ox, mx = _tq("X1", "ask", 0.50, 4_545, "M1", "mid:xa@0.500")  # its exit at the centre of the fill
        ms = _mid_state(position=4_545, avg_cost=0.44, orders=[ox], meta={"X1": mx}, bids=[(0.42, 1_000)],
                        asks=[(0.52, 1_000)])
        st = {"mM1": ms}
        mid_q = {"M1": float(eng.mid_book(st, NOW)["q"]["M1"])}  # the plays' books as the loop builds them
        dq = eng.dead_mid_q(st, NOW, mid_q)
        lv = eng.dead_cash(st, NOW, 100_000.0, dq)
        eng._dead_cash, eng._dump_exit_lv, eng._mid_q_dc = lv, {}, dq
        fx = [i for i in eng.fixed_exits(st, [], mid_q) if i.kind == "quote"]
        mc = eng.mid_catcher(st, 100_000.0, 50_000.0, NOW)
        if not on:  # off: its stock is aside - the rule does not see it, and its own exit stays
            assert dq == mid_q and lv == {} and fx == []
            assert not [i for i in mc if i.kind == "cancel" and "X1" in (i.cancel_order_ids or [])]
            continue
        assert dq == {"M1": 0.0}
        assert lv == {"M1": [[0.445, 10**9]]}  # 30 h old, no exit fill: the 24 h test; cost 0.44 + 1 tick
        assert [(i.strategy, i.price, i.qty) for i in fx] == [("unwind:fixeda0.445", 0.445, 4_545)]
        assert [i.cancel_order_ids for i in mc if i.kind == "cancel" and "A33" in (i.reason or "")] == [["X1"]]
        assert _q(mc, "mid:x") == [] and eng._mid_hb["markets"]["M1"]["dead_cash"] is True
        lv2 = eng.dead_cash(st, NOW + 2 * 3600 + 1, 100_000.0, dq)  # two hours unfilled: one tick toward the best bid
        assert lv2 == {"M1": [[0.44, 10**9]]}
