"""10-04 pm fix: the platform admits a new opening order in a market only up to free cash less the notional of our resting
buy orders there, counting a NO stock's exit (a YES bid for the whole position) at its full YES price. Where entries would
come back with no order they are not sent, a replacement never costs the order it replaces, and - once per cooldown - the
exit steps aside two loops so the entries can be admitted (Engine.admission)."""
import json

from sigcup.strategies.base import Intent

from conftest import make_fv, make_state
from test_catcher_unwind import _tq, engine0

NOW = 1_801_000_000.0
REFUSED = {"orderId": None, "exchangeId": "X", "open": False, "remainingQuantity": 0, "quantityTraded": 0,
           "terminalReasonCode": None}
ADMITTED = {"orderId": 77, "exchangeId": "X", "open": True, "remainingQuantity": -100, "quantityTraded": 0}


def _intent_row(eng, k, ts, ex, result, strategy="catcher:wall-ca0.875", side="ask", price=0.875, qty=1000):
    eng.store.execute("INSERT INTO intents(intent_id, ts, strategy, market_id, exchange_id, kind, side, price, qty, status, result) "
                      "VALUES(?, ?, ?, ?, ?, 'quote', ?, ?, ?, 'sent', ?)",
                      (f"i{k}", ts, strategy, "m" + ex, ex, side, price, qty, json.dumps(result)))


def _q(ex, strategy, side, price, qty, cancel=None):
    return Intent(strategy=strategy, market_id="m" + ex, exchange_id=ex, fv=0.99, kind="quote", side=side, price=price,
                  qty=qty, cancel_order_ids=cancel or [])


def _market(pos=-117_756, exit_px=0.78, extra=()):
    o1, m1 = _tq("EX1", "bid", exit_px, abs(pos), "X", "unwind:cheap")          # the exit: a YES bid for the whole stock
    o2, m2 = _tq("LX1", "bid", 0.86, 500, "X", "touch:xb0.860")                 # a ladder exit (stays)
    o3, m3 = _tq("MB1", "bid", 0.05, 23_076, "X", "monster:b0.05")
    orders, meta = [o1, o2, o3], {"EX1": m1, "LX1": m2, "MB1": m3}
    for o, m in extra:
        orders.append(o)
        meta[o.order_id] = m
    return make_state(make_fv(0.99), bids=[(0.86, 24_500), (0.78, abs(pos)), (0.05, 23_076)], asks=[(0.865, 2_500)],
                      mid="mX", ex="X", position=pos, avg_cost=0.1345, orders=orders, meta=meta)


def _plan():  # this loop's intents as plan() built them: the cheap side's NO bid, a ladder entry, a ladder exit
    return [_q("X", "catcher:wall-ca0.875", "ask", 0.875, 74_663), _q("X", "touch:ea0.890", "ask", 0.89, 8_016),
            _q("X", "touch:xb0.855", "bid", 0.855, 300), _q("Y", "catcher:wall-ca0.900", "ask", 0.90, 5_000)]


def _small():  # 15,000 NO: an exit worth 13,000 - nothing is blocked there by the platform's rule
    return _market(pos=-15_000, exit_px=0.865)


def test_off_by_default_and_untouched_where_nothing_is_blocked(cfg, tmp_path):
    eng = engine0(cfg, tmp_path)
    _intent_row(eng, 1, NOW - 30, "X", REFUSED)
    its = _plan()
    assert eng.admission(its, {"mX": _market()}, 72_000.0, NOW) == its      # off: nothing changes
    cfg.unwind.admission_dance = True
    (tmp_path / "b").mkdir()
    eng2 = engine0(cfg, tmp_path / "b")
    _intent_row(eng2, 1, NOW - 30, "X", ADMITTED)
    assert eng2.admission(its, {"mX": _small()}, 72_000.0, NOW) == its      # no refusal, cash covers it: nothing changes
    assert eng2._adm == {}


def test_the_exit_steps_aside_two_loops_then_comes_back(cfg, tmp_path):
    cfg.unwind.admission_dance = True
    eng = engine0(cfg, tmp_path)
    ms = _market()
    states = {"mX": ms}
    _intent_row(eng, 1, NOW - 40, "X", REFUSED)
    _intent_row(eng, 2, NOW - 40, "X", REFUSED, strategy="touch:ea0.890", price=0.89, qty=8_016)
    # loop N: the exit (91,850 of YES bids against 72,000 of cash) is cancelled, the entries wait, other markets go on
    out = eng.admission(_plan() + [_q("X", "unwind:cheap", "bid", 0.78, 117_756, cancel=["EX1"])], states, 72_000.0, NOW)
    cx = [i for i in out if i.kind == "cancel"]
    assert len(cx) == 1 and cx[0].strategy == "unwind:admission" and cx[0].cancel_order_ids == ["EX1"]
    assert sorted(i.strategy for i in out if i.kind == "quote") == ["catcher:wall-ca0.900", "touch:xb0.855"]
    assert eng._adm["X"]["phase"] == 1
    # loop N+1: the exit is off the book - the entries go, the exit's re-placement is held
    ms.open_orders = [o for o in ms.open_orders if o.order_id != "EX1"]
    out = eng.admission(_plan() + [_q("X", "unwind:cheap", "bid", 0.78, 117_756)], states, 72_000.0, NOW + 40)
    assert sorted(i.strategy for i in out if i.exchange_id == "X") == ["catcher:wall-ca0.875", "touch:ea0.890", "touch:xb0.855"]
    assert not [i for i in out if i.kind == "cancel"] and eng._adm["X"]["phase"] == 2
    # loop N+2: the exit comes back; no new entry goes with it; the cooldown starts
    out = eng.admission(_plan() + [_q("X", "unwind:cheap", "bid", 0.78, 117_756)], states, 72_000.0, NOW + 80)
    assert sorted(i.strategy for i in out if i.exchange_id == "X") == ["touch:xb0.855", "unwind:cheap"]
    assert eng._adm["X"]["phase"] == 0 and eng._adm["X"]["cool"] == NOW + 80 + cfg.unwind.admission_cooldown_s
    # inside the cooldown the entries are held back and the exit stays, with or without a new refusal
    ms.open_orders = _market().open_orders
    out = eng.admission(_plan(), states, 72_000.0, NOW + 120)
    assert sorted(i.strategy for i in out if i.exchange_id == "X") == ["touch:xb0.855"] and not [i for i in out if i.kind == "cancel"]
    _intent_row(eng, 3, NOW + 130, "X", REFUSED)
    out = eng.admission(_plan(), states, 72_000.0, NOW + 160)
    assert sorted(i.strategy for i in out if i.exchange_id == "X") == ["touch:xb0.855"] and not [i for i in out if i.kind == "cancel"]
    # after the cooldown: the next step, no refusal needed (the platform's rule applied ahead)
    t2 = NOW + 80 + cfg.unwind.admission_cooldown_s + 5
    out = eng.admission(_plan(), states, 72_000.0, t2)
    assert [i.strategy for i in out if i.kind == "cancel"] == ["unwind:admission"]


def test_the_block_is_seen_ahead_and_a_replacement_never_costs_its_order(cfg, tmp_path):
    cfg.unwind.admission_dance = True
    eng = engine0(cfg, tmp_path)
    # no refusal on record: the exit's 91,850 plus the entry pass 72,000 of cash - the step goes without a wasted order
    out = eng.admission(_plan(), {"mX": _market()}, 72_000.0, NOW)
    assert [i.strategy for i in out if i.kind == "cancel"] == ["unwind:admission"] and eng._adm["X"]["ahead"]
    assert not [i for i in out if i.exchange_id == "X" and i.side == "ask"]
    # in the cooldown, with an admitted entry resting (14,354 at 0.875):
    eng._adm["X"] = {"phase": 0, "cool": NOW + 1_000}
    rest = _tq("C1", "ask", 0.875, 14_354, "X", "catcher:wall-ca0.875")
    ms = _market(extra=[rest])
    # a replacement that only grows it (74,663 at the same price): held back, the resting order stays
    out = eng.admission([_q("X", "catcher:wall-ca0.875", "ask", 0.875, 74_663, cancel=["C1"])], {"mX": ms}, 72_000.0, NOW + 10)
    assert out == []
    # one that moves its price: the old order goes, the new one waits for the next step
    out = eng.admission([_q("X", "catcher:wall-ca0.890", "ask", 0.89, 74_663, cancel=["C1"])], {"mX": ms}, 72_000.0, NOW + 20)
    assert len(out) == 1 and out[0].kind == "cancel" and out[0].cancel_order_ids == ["C1"]
    # one that cuts its size: the old order goes too
    out = eng.admission([_q("X", "catcher:wall-ca0.875", "ask", 0.875, 5_000, cancel=["C1"])], {"mX": ms}, 72_000.0, NOW + 30)
    assert len(out) == 1 and out[0].kind == "cancel" and out[0].cancel_order_ids == ["C1"]
    # cash that covers the bids and the entry: nothing is held
    its = [_q("X", "catcher:wall-ca0.875", "ask", 0.875, 74_663, cancel=["C1"])]
    eng._adm = {}
    assert eng.admission(its, {"mX": ms}, 200_000.0, NOW + 40) == its


def test_no_step_when_the_exit_is_small_or_the_entries_are_not_worth_it(cfg, tmp_path):
    cfg.unwind.admission_dance = True
    eng = engine0(cfg, tmp_path)
    _intent_row(eng, 1, NOW - 40, "X", REFUSED)
    # an exit worth 13,000 against 72,000 of cash is not what blocks: the refused entries are only held back
    out = eng.admission(_plan(), {"mX": _small()}, 72_000.0, NOW)
    assert not [i for i in out if i.kind == "cancel"] and not [i for i in out if i.exchange_id == "X" and i.side == "ask"]
    # entries worth less than admission_min_cash: held back, no step
    eng._adm = {}
    out = eng.admission([_q("X", "floor:a0.995", "ask", 0.995, 19_165)], {"mX": _market()}, 72_000.0, NOW)  # 96 of cash
    assert out == []
    # past the back-off and nothing blocked ahead: the entries are sent again
    (tmp_path / "d").mkdir()
    eng3 = engine0(cfg, tmp_path / "d")
    _intent_row(eng3, 1, NOW - 700, "X", REFUSED)
    its = _plan()
    assert eng3.admission(its, {"mX": _small()}, 72_000.0, NOW) == its
