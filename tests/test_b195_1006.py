"""The strategist's orders of 10-06 12:2x for session B (the second add-on) as changed at 14:2x: deploy 195 - floor bids
and monster ladders off; their resting orders cancelled from the loop's leftover writes only (nothing else waits for them):
one per-market cancel-all where every order of ours in a market is one of them, single cancels elsewhere,
off_cancel_per_loop writes a loop, a pause 21:25-00:30 CT; the markets cancelled whole, the singles and the orders left
logged each loop."""
from conftest import make_fv, make_state
from test_batches import executor as live_executor, world  # noqa: F401 - the fixture
from test_catcher_unwind import _a4, _tq, engine0

from sigcup.strategies.base import PRIORITY_CANCEL, PRIORITY_IDLE, PRIORITY_QUOTE, Intent

NOW = 1_801_000_000.0


def _rest(ms, oid, side, px, q, strat):
    od, m = _tq(oid, side, px, q, ms.exchange_id, strat)
    ms.open_orders.append(od)
    ms.quote_meta[oid] = m


def test_195_off_cancels_admission_first_a_whole_market_in_one_cancel_all_singles_elsewhere_never_a_ladder_close(
        cfg, tmp_path):
    """14:2x: where every order of ours in a market is a floor bid or a monster level, one per-market cancel-all; elsewhere
    single cancels; off_cancel_per_loop counts writes"""
    c = cfg.catcher
    c.floor_ladders_off, c.off_cancel_per_loop = True, 2
    eng = engine0(cfg, tmp_path)
    a = make_state(make_fv(0.03), bids=[(0.02, 1_000)], asks=[(0.04, 1_000)], mid="mA", ex="A")
    b = make_state(make_fv(0.02), bids=[(0.015, 1_000)], asks=[(0.03, 1_000)], mid="mB", ex="B")
    h = make_state(make_fv(0.97), bids=[(0.96, 1_000)], asks=[(0.98, 1_000)], mid="mH", ex="H")
    m = make_state(make_fv(0.02), bids=[(0.015, 1_000)], asks=[(0.03, 1_000)], mid="mM", ex="M")
    _rest(a, "FA", "bid", 0.005, 10_000, "floor:b0.005")  # 50 if filled - but an entry waits for admission here
    _rest(b, "MB", "ask", 0.50, 2_000, "monster:a0.50")  # 1,000 } every order of ours in B: one cancel-all
    _rest(b, "FB", "ask", 0.995, 20_000, "floor:a0.995")  # 100   }
    _rest(h, "MH", "bid", 0.50, 4_000, "monster:b0.50")  # 2,000 - but another cancel of this loop targets it
    _rest(h, "CH", "bid", 0.97, 3_000, "unwind:monster")  # a ladder close: never
    _rest(m, "MM", "ask", 0.70, 3_000, "monster:a0.70")  # 900, beside a touch exit: a single
    _rest(m, "TM", "ask", 0.04, 500, "touch:xa0.040")
    eng._adm = {"A": {"held": 1_200.0}}
    other = Intent(strategy="monster:cancel", market_id="mH", exchange_id="H", fv=0.97, kind="cancel",
                   cancel_order_ids=["MH"], priority=PRIORITY_CANCEL)
    st = {"mA": a, "mB": b, "mH": h, "mM": m}
    out = eng.off_cancels(st, [other], NOW)
    assert [(i.strategy, sorted(i.cancel_order_ids), i.priority, (i.sizing or {}).get("cancel_market")) for i in out] == [
        ("floor:off", ["FA"], PRIORITY_IDLE, None), ("off:market", ["FB", "MB"], PRIORITY_IDLE, True)]
    assert "an entry held by the admission rule here" in out[0].reason
    hb = eng._off_hb
    assert (hb["resting"], hb["floor"], hb["monster"], hb["whole_markets"], hb["writes_left"], hb["held_markets"],
            hb["sent_for"]) == (4, 2, 2, 1, 3, 1, 2)
    c.off_cancel_per_loop = 4
    assert [i.strategy for i in eng.off_cancels(st, [other], NOW)] == ["floor:off", "off:market", "monster:off"]
    # after the executor: the cancel-all went, the single waited for the budget - the count logged
    out[0].status, out[1].status = "deferred", "done"
    eng._off_hb["cancelled"] = None
    eng.off_count([other] + out)
    hb = eng._off_hb
    assert (hb["cancelled"], hb["whole"], hb["whole_orders"], hb["singles"], hb["deferred"], hb["left"], hb["total"]) == (
        2, 1, 2, 0, 1, 2, 2)
    msg = eng.store.query("SELECT msg FROM events_log WHERE msg LIKE 'floor bids and monster ladders off (195)%'")
    assert len(msg) == 1 and "1 markets cancelled whole (2 orders), 0 singles this loop, of 2 writes sent for; 2 orders left" \
        in msg[0]["msg"]
    eng.off_count([other] + out)  # (once a loop)
    assert eng._off_hb["total"] == 2


def test_195_the_pause_window_plans_none_and_logs_its_start_and_end(cfg, tmp_path):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    c = cfg.catcher
    c.floor_ladders_off, c.off_cancel_per_loop, c.off_pause_ct = True, 4, ["21:25", "00:30"]
    eng = engine0(cfg, tmp_path)
    a = make_state(make_fv(0.03), bids=[(0.02, 1_000)], asks=[(0.04, 1_000)], mid="mA", ex="A")
    _rest(a, "FA", "bid", 0.005, 10_000, "floor:b0.005")

    def at(hm, day=6):
        return datetime(2026, 10, day, int(hm[:2]), int(hm[3:]), tzinfo=ZoneInfo("America/Chicago")).timestamp()

    assert eng.in_ct_window(at("23:59"), c.off_pause_ct) and eng.in_ct_window(at("00:10", 7), c.off_pause_ct)
    assert not eng.in_ct_window(at("21:24"), c.off_pause_ct) and not eng.in_ct_window(at("00:30", 7), c.off_pause_ct)
    assert [i.strategy for i in eng.off_cancels({"mA": a}, [], at("21:20"))] == ["floor:off"]
    assert eng.off_cancels({"mA": a}, [], at("21:25")) == [] and eng._off_hb["paused"] is True
    assert eng.off_cancels({"mA": a}, [], at("23:00")) == []
    assert [i.strategy for i in eng.off_cancels({"mA": a}, [], at("00:31", 7))] == ["floor:off"]
    logs = [r["msg"] for r in eng.store.query("SELECT msg FROM events_log WHERE msg LIKE 'floor bids and monster ladders off (195): their cancels%' ORDER BY ts")]
    assert len(logs) == 2 and "pause (21:25-00:30 CT) with 1 orders left" in logs[0] and "resume" in logs[1]


def test_195_the_executor_cancels_a_whole_market_in_one_write_only_where_it_is_safe(world):  # noqa: F811
    cfg, store, sim, clock = world
    calls = []
    ex = live_executor(cfg, store, sim, clock, calls)
    m = list(sim.markets.values())[0]
    alls, singles = [], []
    ex.client.cancel_all = lambda exchange_id=None, **kw: alls.append(exchange_id) or 2
    ex.client.cancel_order = lambda oid: singles.append(oid) or {"orderId": oid}
    ms = make_state(make_fv(0.02), bids=[(0.015, 1_000)], asks=[(0.03, 1_000)], mid=m.market_id, ex=m.exchange_id)
    _rest(ms, "F1", "bid", 0.005, 10_000, "floor:b0.005")
    _rest(ms, "M1", "ask", 0.50, 2_000, "monster:a0.50")

    def whole():
        return Intent(strategy="off:market", market_id=m.market_id, exchange_id=m.exchange_id, kind="cancel", fv=0.02,
                      cancel_order_ids=["F1", "M1"], priority=PRIORITY_IDLE, sizing={"cancel_market": True})

    ex.writes_per_loop = lambda: 3
    it = whole()
    ex.execute([it], {m.market_id: ms}, "l1")
    assert alls == [m.exchange_id] and singles == [] and it.status in ("done", "cancelled")  # one write for the two
    # an order of ours there it does not name (placed since, or manual): no cancel-all, and no single either - it waits
    ms2 = make_state(make_fv(0.02), bids=[(0.015, 1_000)], asks=[(0.03, 1_000)], mid=m.market_id, ex=m.exchange_id)
    _rest(ms2, "F2", "bid", 0.005, 10_000, "floor:b0.005")
    _rest(ms2, "M2", "ask", 0.50, 2_000, "monster:a0.50")
    _rest(ms2, "T2", "bid", 0.01, 500, "touch:eb0.010")
    it2 = Intent(strategy="off:market", market_id=m.market_id, exchange_id=m.exchange_id, kind="cancel", fv=0.02,
                 cancel_order_ids=["F2", "M2"], priority=PRIORITY_IDLE, sizing={"cancel_market": True})
    clock.t += 30
    ex.execute([it2], {m.market_id: ms2}, "l2")
    assert alls == [m.exchange_id] and singles == [] and it2.status == "deferred"


def test_195_the_executor_spends_on_idle_cancels_only_what_the_loop_leaves(world):  # noqa: F811
    cfg, store, sim, clock = world
    calls = []
    ex = live_executor(cfg, store, sim, clock, calls)
    m = list(sim.markets.values())[0]
    sent = []
    inner_cancel = ex.client.cancel_order

    def cancel(oid):
        sent.append(oid)
        return inner_cancel(oid)

    ex.client.cancel_order = cancel

    def loop():
        q = Intent(strategy="catcher:wall-cb0.100", market_id=m.market_id, exchange_id=m.exchange_id, kind="quote",
                   side="bid", price=0.10, qty=10, ttl_s=3600, fv=0.50, priority=PRIORITY_QUOTE + 5)
        i1 = Intent(strategy="floor:off", market_id=m.market_id, exchange_id=m.exchange_id, kind="cancel",
                    cancel_order_ids=["gone-1"], priority=PRIORITY_IDLE, fv=0.5)
        return q, i1

    ex.writes_per_loop = lambda: 1
    q, i1 = loop()
    ex.execute([i1, q], {}, "l1")
    assert len(calls) == 1 and sent == [] and i1.status == "deferred"  # the quote had the one write
    clock.t += 30
    ex.writes_per_loop = lambda: 2
    q, i1 = loop()
    ex.execute([i1, q], {}, "l2")
    assert len(calls) == 2 and sent == ["gone-1"]  # the quote first, then the idle cancel from what was left


def test_195_the_floor_bids_place_none_new_and_the_ladders_no_level_but_their_far_cancel_stays(cfg, tmp_path):
    _a4(cfg)
    c = cfg.catcher
    c.floor_on, c.floor_frozen, c.floor_per_loop = True, False, 4
    c.ladder_on, c.ladder_new_per_loop = True, 100
    eng = engine0(cfg, tmp_path)
    lo = make_state(make_fv(0.02), bids=[(0.015, 5_000)], asks=[(0.03, 5_000)], mid="mL", ex="L")
    assert [i for i in eng.floor_bids({"mL": lo}, 100_000.0, NOW) if i.kind == "quote"]  # (as before: new floor bids)
    assert [i for i in eng.ladders({"mL": lo}, 100_000.0, NOW) if i.kind == "quote"]  # (and ladder levels)
    c.floor_ladders_off = True
    _rest(lo, "FX", "bid", 0.025, 1_000, "floor:b0.025")  # off its band's prices: frozen, it stays for the slow cancel
    _rest(lo, "MX", "ask", 0.20, 1_000, "monster:a0.20")  # within 0.25 of FV: cancelled at once, as before
    fl = eng.floor_bids({"mL": lo}, 100_000.0, NOW + 30)
    assert not [i for i in fl if i.kind == "quote"] and not [i for i in fl if i.kind == "cancel"]
    lad = eng.ladders({"mL": lo}, 100_000.0, NOW + 30)
    assert not [i for i in lad if i.kind == "quote"]
    assert [(i.strategy, i.cancel_order_ids) for i in lad if i.kind == "cancel"] == [("monster:cancel", ["MX"])]
