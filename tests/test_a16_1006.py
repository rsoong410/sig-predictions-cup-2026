"""The strategist's orders of 10-06 11:1x, item A16: deploy 180's fault fixed for B7 and B8.
- The unwind strategy's own-orders lists leave the engine's work-out exits (B7, unwind:workout*) and third-floor exits
  (B8, unwind:floor3x*) alone - before, the cheap side's close functions took every unwind* order as their own and
  cancelled the ones their plan did not use, the loop after each was placed (180, 02:01-02:06 on 10-06).
- B7's quiet clock starts at the cheap side's last bid on that contract in the order snapshots (or workout_quiet_s ago
  when none rested in that time), not with the process: a restart and a 30-minute replay both see it act."""
from sigcup.strategies import unwind

from conftest import make_fv, make_state
from test_b_evening_1005 import NOW, _wsetup, _wstate
from test_catcher_unwind import _item3, _tq


def test_a16_the_cheap_sides_closes_leave_the_work_out_and_third_floor_exits_alone(cfg):
    _item3(cfg)
    cfg.catcher.cheap_recovery_exits = True
    ow, mw = _tq("W1", "ask", 0.20, 5_000, "Y", "unwind:workout1@0.200")  # B7's exit
    of, mf = _tq("F1", "ask", 0.25, 5_000, "Y", "unwind:floor3x@0.250")  # B8's exit
    oc, mc = _tq("C1", "ask", 0.30, 30_000, "Y", "unwind:cheap")  # the strategy's own close at an old price
    ms = make_state(make_fv(0.03), bids=[(0.02, 50_000)], asks=[(0.40, 50_000)], position=30_000, avg_cost=0.07, ex="Y",
                    orders=[ow, of, oc], meta={"W1": mw, "F1": mf, "C1": mc})
    info = {"flow": (0.02, 0.12), "recover": {"px": 0.075, "p": 0.5, "q_old": 20_000.0, "stale": False}}
    out = unwind._cheap_exit(ms, cfg, 30_000, info)
    gone = {x for i in out for x in (i.cancel_order_ids or [])}
    assert "C1" in gone  # its own old close is replaced, as before
    assert not ({"W1", "F1"} & gone)  # the engine's exits stay
    assert sorted((i.strategy, i.qty) for i in out if i.kind == "quote") == [("unwind:cheap", 10_000), ("unwind:cheap-old", 20_000)]
    assert unwind._own("unwind:cheap-rec") and unwind._own("unwind") and not unwind._own("unwind:workout2@0.070")
    assert not unwind._own("unwind:floor3x@0.050") and not unwind._own("touch:xa0.060")


def _snap(eng, ex, side, ts, strategy):
    eng.store.conn.execute("CREATE TABLE IF NOT EXISTS order_snapshots (ts REAL, order_id TEXT, exchange_id TEXT, side TEXT, "
                           "price REAL, qty REAL, strategy TEXT)")
    eng.store.conn.execute("INSERT INTO order_snapshots VALUES(?, 'c', ?, ?, 0.04, 9000, ?)", (ts, ex, side, strategy))


def test_a16_b7s_quiet_clock_starts_at_the_cheap_sides_last_bid_in_the_snapshots(cfg, tmp_path):
    eng = _wsetup(cfg, tmp_path)
    states = {"mW": _wstate()}
    _snap(eng, "W", "bid", NOW - 600, "catcher:wall-cb0.040")  # a cheap YES bid rested 10 minutes ago
    _snap(eng, "W", "ask", NOW - 60, "catcher:wall-ca0.960")  # (a NO bid: another contract, not counted for YES)
    _snap(eng, "W", "bid", NOW - 30, "touch:eb0.040")  # (the ladder's bid: not the cheap side's)
    assert eng.workout_book(states, NOW) == {}  # quiet since 10 minutes ago: 20 more
    assert eng.workout_book(states, NOW + 1_200) == {"W": {"side": "YES", "q": 20_000, "quiet_since": NOW - 600}}
    # no cheap bid in the last 30 minutes, or no snapshots at all: quiet already - the first loop after a restart (and the
    # first step of a replay after the catcher's pass) acts
    eng2 = _wsetup(cfg, tmp_path / "b")
    assert eng2.workout_book(states, NOW) == {"W": {"side": "YES", "q": 20_000, "quiet_since": NOW - 1_800}}
    eng3 = _wsetup(cfg, tmp_path / "c")
    _snap(eng3, "W", "bid", NOW - 2_400, "catcher:wall-cb0.040")  # 40 minutes ago: outside the interval
    assert eng3.workout_book(states, NOW)["W"]["quiet_since"] == NOW - 1_800
    # a market the cheap side bids in this loop is not quiet, whatever the snapshots say
    eng3._cheap_bids_now = {("W", "YES")}
    assert eng3.workout_book(states, NOW + 60) == {}


def test_a16_where_the_work_out_takes_the_whole_position_its_generic_close_goes(cfg, tmp_path):
    """1054 and 1071 on 10-06 at 02:01: the work-out took the whole position, the generic close (unwind:cheap-rec, the whole
    position) stayed resting - the unwind strategy sees no shares there - and the resting-sells cap (A3) cut the new exits"""
    eng = _wsetup(cfg, tmp_path)
    og, mg = _tq("G1", "ask", 0.07, 20_000, "W", "unwind:cheap-rec")  # the generic close resting for the whole position
    states = {"mW": _wstate(position=20_000, orders=[og], meta={"G1": mg})}
    book = eng.workout_book(states, NOW)  # (no snapshots: quiet already)
    assert book["W"]["q"] == 20_000
    out = eng.workout(states, NOW, book)
    canc = [i for i in out if i.kind == "cancel"]
    assert [x for i in canc for x in i.cancel_order_ids] == ["G1"] and canc[0].strategy == "unwind:workout-cancel"
    assert sum(i.qty for i in out if i.kind == "quote") == 20_000
    kept = eng.cap_resting_sells(out, states)  # with the generic close going, the three exits fit the shares held
    assert sum(i.qty for i in kept if i.kind == "quote") == 20_000
    # where it takes a part (20,000 of 30,000), the generic close stays: the unwind strategy re-sizes it to the rest
    states2 = {"mW": _wstate(position=30_000, orders=[og], meta={"G1": mg})}
    out2 = eng.workout(states2, NOW + 60, eng.workout_book(states2, NOW + 60))
    assert not [i for i in out2 if i.kind == "cancel"]
