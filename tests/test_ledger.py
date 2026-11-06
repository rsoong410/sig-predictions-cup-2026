"""Lot ledger: the platform's FIFO lots followed over the position snapshots, attributed to our orders."""

import json
from datetime import datetime, timezone

from sigcup import ledger
from sigcup.db import Store

T = 1_801_000_000.0


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


def snap(store, ts, ex, lots):
    q = sum(l[2] if l[1] == "YES" else -l[2] for l in lots)
    raw = {"exchangeId": ex, "quantity": q,
           "lots": [{"lotId": lid, "side": side, "quantity": qty, "entryPrice": px, "openedAt": iso(op)}
                    for lid, side, qty, px, op in lots]}
    store.execute("INSERT INTO t_positions(ts, exchange_id, market_id, quantity, avg_cost, current_price, raw) "
                  "VALUES(?,?,?,?,?,?,?)", (ts, ex, "m" + ex, q, None, None, json.dumps(raw)))


def test_lots_open_shrink_close_and_are_attributed(tmp_path):
    store = Store.open(str(tmp_path / "l.db"), process="engine")
    # a take of ours (flow) at T-100 and a resting cheap-side bid at 0.05 placed at T-1000
    store.execute("INSERT INTO intents(intent_id, ts, strategy, exchange_id, kind, side, price, qty, status) "
                  "VALUES('i1', ?, 'taker:flow', '870', 'take', 'bid', 0.095, 1000, 'sent')", (T - 100,))
    store.execute("INSERT INTO t_orders(order_id, exchange_id, side, action, price, quantity, open, created_at, intent_id) "
                  "VALUES('o1','870','yes','buy',0.095,1000,0,?,'i1')", (iso(T - 100),))
    store.execute("INSERT INTO intents(intent_id, ts, strategy, exchange_id, kind, side, price, qty, status) "
                  "VALUES('i2', ?, 'catcher:wall-cb0.050', '870', 'quote', 'bid', 0.05, 5000, 'sent')", (T - 1000,))
    store.execute("INSERT INTO t_orders(order_id, exchange_id, side, action, price, quantity, open, created_at, intent_id) "
                  "VALUES('o2','870','yes','buy',0.05,5000,1,?,'i2')", (iso(T - 1000,),))
    snap(store, T, "870", [("L1", "YES", 5000, 0.05, T - 500), ("L2", "YES", 1000, 0.09, T - 99), ("L0", "YES", 300, 0.07, T - 9e4)])
    assert ledger.update(store, T) == 1
    rows = {r["lot_id"]: r for r in store.query("SELECT * FROM lot_ledger")}
    assert rows["L1"]["origin"] == "catcher:wall-cb0.050" and rows["L2"]["origin"] == "taker:flow"
    assert rows["L0"]["origin"] == "unknown"
    # FIFO close: L0 goes, L1 shrinks
    snap(store, T + 300, "870", [("L1", "YES", 3000, 0.05, T - 500), ("L2", "YES", 1000, 0.09, T - 99)])
    assert ledger.update(store, T + 300) == 1
    rows = {r["lot_id"]: r for r in store.query("SELECT * FROM lot_ledger")}
    assert rows["L0"]["gone_at"] == T + 300 and rows["L0"]["q_now"] == 0
    assert rows["L1"]["q_now"] == 3000 and rows["L1"]["q_first"] == 5000 and rows["L1"]["gone_at"] is None
    assert ledger.update(store, T + 400) == 0  # nothing new
    assert {ledger.family(r["origin"]) for r in ledger.open_lots(store)} == {"cheap", "flow"}
    assert abs(sum(ledger.lot_cost(r) for r in ledger.open_lots(store, "870")) - (3000 * 0.05 + 1000 * 0.09)) < 1e-9


def test_monster_ladder_lots_are_fast_stock():
    """Overnight Phase 2 (deploy 95 fix): lots the monster ladders open (monster:*) or their closes (unwind:monster)
    are the ladder family - fast stock, never parked (the hourly no-parking sweep must not liquidate them)."""
    from sigcup import ledger

    assert ledger.family("monster:a0.50") == "ladder"
    assert ledger.family("monster:b0.05") == "ladder"
    assert ledger.family("unwind:monster") == "ladder"
    assert ledger.family("ladder:b0.10") == "other"  # the retired ladder module's orders are not the monster ladders
