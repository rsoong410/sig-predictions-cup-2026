"""The strategist's 10-12 14:3x item 3: tools/replay_check.py --budget puts a step's intents through the executor's own
per-loop write budget (LiveExecutor._execute_loop with a client that only records), so a cell that re-places more than
the budget shows what rests after each loop, not the end state."""
import sys
from pathlib import Path

from conftest import make_fv, make_order, make_state

from sigcup.db import Store, connect
from sigcup.strategies.base import Intent, QuoteMeta

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import replay_check as rc  # noqa: E402


def _cfg(cfg):
    cfg.tournament.ratelimit.writes_per_min = {"engine": 18, "tui": 6, "sniper": 6}
    cfg.trading.loop_interval_s = 25.0  # (18/min x 25 s x 2: 15 writes a loop, live's)
    cfg.trading.max_batch_orders = 10
    cfg.trading.batch_reconcile = False
    cfg.trading.batch_by_role = True
    cfg.trading.batch_role_max = 25
    return cfg


def _wall_market(ex, n=3, q=73_427):
    """a hold market with its n walls resting (old ids <ex>-o<k>)"""
    orders = [make_order(f"{ex}-o{k}", "bid", 0.05 - 0.005 * k, q, ex=ex) for k in range(n)]
    meta = {o.order_id: QuoteMeta(o.order_id, "bid", o.price_limit, o.quantity, 0.05,
                                  strategy=f"hold:wall-b{0.05 - 0.005 * k:.3f}") for k, o in enumerate(orders)}
    return make_state(make_fv(0.05), bids=[(0.04, 1_000)], asks=[(0.06, 1_000)], mid=f"m{ex}", ex=ex, orders=orders,
                      meta=meta)


def _replace(ms, k, q):
    px = round(0.05 - 0.005 * k, 3)
    return Intent(strategy=f"hold:wall-b{px:.3f}", market_id=ms.market_id, exchange_id=ms.exchange_id, fv=0.05,
                  kind="quote", side="bid", price=px, qty=q, ttl_s=0.0, priority=15, cancel_order_ids=[f"{ms.exchange_id}-o{k}"])


def test_rc_budget_a_restart_re_set_over_the_budget_defers_the_rest_and_they_still_rest(cfg):
    """B's 13:54:52: every hold wall a replacement (a cancel write each) - 14 go out (14 cancels and one batch; before 212,
    13: the reserve counted ceil(n / 10) batches where the role batches send one), the last two wait with their old orders
    still resting"""
    st = {f"m{ex}": _wall_market(ex) for ex in ("A", "B", "C", "D", "E", "F")}
    its = [_replace(st[f"m{ex}"], k, 17_505) for ex in ("A", "B", "C", "D", "E") for k in range(3)] + [
        _replace(st["mF"], 0, 17_505)]
    store = Store(connect(":memory:"))
    bl = rc.budget_loop(_cfg(cfg), store, st, its, 1_791_831_292.0)
    assert bl["budget"] == 15 and bl["writes"] == 15 and len(bl["sent"]) == 14
    assert [(i.exchange_id, i.price) for i, _w in bl["held"]] == [("E", 0.04), ("F", 0.05)]
    assert all(w.startswith("write budget (resting quote kept") for _i, w in bl["held"])
    orders = [o for ms in st.values() for o in ms.open_orders]
    qmeta = {k: m for ms in st.values() for k, m in ms.quote_meta.items()}
    after, qm = rc.chain_book_budget(orders, qmeta, its, bl, 1, type(orders[0]), QuoteMeta)
    rest = rc.budget_rest(after, qm, [("E", "hold:wall-b0.040"), ("A", "hold:wall-b0.050")])
    assert rest[("E", "hold:wall-b0.040")] == (73_427, ["E-o2"]) and rest[("A", "hold:wall-b0.050")][0] == 17_505
    assert all(len(ms.open_orders) == 3 for ms in st.values())  # (the step's own states untouched)


def _gap_cell(cfg, n_x, walls_at):
    """n_x routine single cancels in market X (of n_x + 1 orders there), then an exit (no cancel) and one hold wall
    replacement at each of walls_at's markets (their old ids <ex>-o0)"""
    x = make_state(make_fv(0.5), bids=[(0.49, 100)], asks=[(0.51, 100)], mid="mX", ex="X",
                   orders=[make_order(f"x{k}", "bid", 0.40, 100, ex="X") for k in range(n_x + 1)])
    st = {"mX": x, **{f"m{ex}": _wall_market(ex, n=1) for ex in sorted(set(walls_at))}}
    cx = Intent(strategy="sl:cancel", market_id="mX", exchange_id="X", kind="cancel", priority=3,
                cancel_order_ids=[f"x{k}" for k in range(n_x)])
    ex_q = Intent(strategy="unwind:fixeda0.150", market_id="mA", exchange_id="A", fv=0.05, kind="quote", side="ask",
                  price=0.15, qty=1_000, priority=3)  # (an exit, no cancel)
    walls = [_replace(st[f"m{ex}"], 0, 17_505) for ex in walls_at]
    bl = rc.budget_loop(_cfg(cfg), Store(connect(":memory:")), st, [cx, ex_q] + walls, 1_791_831_292.0)
    return st, [cx, ex_q] + walls, ex_q, bl


def test_212_role_reserve_leaves_no_replaced_level_empty(cfg):
    """212 (10-12 20:2x item 1): the reserve counts the batches as they are sent, by role - the exits' batch and the
    entries'. Nine single cancels leave 6 writes: the exit and four replacements go (4 cancels, 2 batches), the last two
    keep their old orders; no level is cancelled and left empty (before 212, five were: the reserve counted one batch)"""
    st, its, ex_q, bl = _gap_cell(cfg, 9, ["A", "B", "C", "D", "E", "F"])
    why = {i.exchange_id: w for i, w in bl["held"]}
    assert bl["writes"] == 15 and len(bl["sent"]) == 5 and ex_q.intent_id in bl["sent"]
    assert sorted(why) == ["E", "F"] and all(w.startswith("write budget (resting quote kept") for w in why.values())
    assert {f"{ex}-o0" for ex in ("A", "B", "C", "D")} <= bl["gone"] and not {"E-o0", "F-o0"} & bl["gone"]
    orders = [o for ms in st.values() for o in ms.open_orders]
    qmeta = {k: m for ms in st.values() for k, m in ms.quote_meta.items()}
    after, qm = rc.chain_book_budget(orders, qmeta, its, bl, 1, type(orders[0]), QuoteMeta)
    keys = [("A", "hold:wall-b0.050"), ("E", "hold:wall-b0.050")]
    lines, never = rc.budget_lines(1_791_831_292.0, [bl], [rc.budget_rest(orders, qmeta, keys),
                                                         rc.budget_rest(after, qm, keys)], keys)
    assert "    rests at A hold:wall-b0.050: before 73,427 (A-o0) -> loop 1 17,505" in lines
    assert "    rests at E hold:wall-b0.050: before 73,427 (E-o0) -> loop 1 73,427 (E-o0)" in lines
    assert never == 2 and lines[-1].startswith("    BW never sent in the chain's 1 loops")


def test_212_the_1403_cell_nine_walls_none_emptied(cfg):
    """the 14:03 cell's shape (the 13:53 copy, 210b's gate): five routine cancels, then an exit and nine hold wall
    replacements (three markets of three, two, one) with 10 writes left. Before 212 all nine were cancelled and their
    batch deferred ("write budget"): nine levels empty. Now eight are replaced and the ninth keeps its old order"""
    st, its, ex_q, bl = _gap_cell(cfg, 5, ["A", "B", "C", "D", "E", "F", "G", "H", "J"])
    why = {i.exchange_id: w for i, w in bl["held"]}
    assert bl["writes"] == 15 and len(bl["sent"]) == 9  # (5 cancels + 8 cancels + 2 batches)
    assert list(why) == ["J"] and why["J"].startswith("write budget (resting quote kept")
    assert not any(w == "write budget" for w in why.values())  # (none cancelled and then not placed)
    assert "J-o0" not in bl["gone"]


def test_212_without_role_batches_the_reserve_is_as_before(cfg):
    """batch_by_role off: one batch of up to max_batch_orders, the reserve ceil(n / nb) as before 212"""
    c = _cfg(cfg)
    c.trading.batch_by_role = False
    st = {f"m{ex}": _wall_market(ex) for ex in ("A", "B", "C", "D", "E", "F")}
    its = [_replace(st[f"m{ex}"], k, 17_505) for ex in ("A", "B", "C", "D", "E") for k in range(3)] + [
        _replace(st["mF"], 0, 17_505)]
    bl = rc.budget_loop(c, Store(connect(":memory:")), st, its, 1_791_831_292.0)
    assert bl["writes"] == 15 and len(bl["sent"]) == 13  # (13 cancels + 2 batches of 10 and 3)
    assert all(w.startswith("write budget (resting quote kept") for _i, w in bl["held"])


def test_rc_budget_a_cancel_deferred_then_done_is_not_bw_and_its_levels_show(cfg):
    """10-12 20:5x (210c's cell: the three's walls go whole under the line and the restart's first loop has no room for
    their cancels): the view follows the levels a deferred cancel targets (its own tag, hold:walls, rests nowhere), and
    the cancel is not BW once its orders are gone in a later loop - only if no loop of the chain cancels them"""
    st = {"mX": make_state(make_fv(0.5), bids=[(0.49, 100)], asks=[(0.51, 100)], mid="mX", ex="X",
                           orders=[make_order(f"x{k}", "bid", 0.40, 100, ex="X") for k in range(15)]),
          "mG": _wall_market("G")}  # (X: 14 of its 15 cancelled, one write each - no cancel-all)
    cx = Intent(strategy="sl:cancel", market_id="mX", exchange_id="X", kind="cancel", priority=1,
                cancel_order_ids=[f"x{k}" for k in range(14)])
    cg = Intent(strategy="hold:walls", market_id="mG", exchange_id="G", kind="cancel", priority=3,
                cancel_order_ids=["G-o0", "G-o1", "G-o2"])
    bl1 = rc.budget_loop(_cfg(cfg), Store(connect(":memory:")), st, [cx, cg], 1_791_831_292.0)
    assert bl1["writes"] == 15 and [(i.exchange_id, w[:15]) for i, w in bl1["held"]] == [("G", "cancel not done")]
    assert "G-o0" in bl1["gone"] and not {"G-o1", "G-o2"} & bl1["gone"]  # (one write was left: one of the three)
    orders = [o for ms in st.values() for o in ms.open_orders]
    qmeta = {k: m for ms in st.values() for k, m in ms.quote_meta.items()}
    keys = rc.budget_keys(bl1["held"], qmeta)
    assert keys == [("G", "hold:wall-b0.040"), ("G", "hold:wall-b0.045"), ("G", "hold:wall-b0.050")]
    after1, qm1 = rc.chain_book_budget(orders, qmeta, [cx, cg], bl1, 1, type(orders[0]), QuoteMeta)
    lines, never = rc.budget_lines(1_791_831_292.0, [bl1], [rc.budget_rest(orders, qmeta, keys),
                                                          rc.budget_rest(after1, qm1, keys)], keys)
    assert never == 1 and lines[-1] == "    BW never sent in the chain's 1 loops (the plan's, not what rests): G hold:walls cancel"
    # loop 2: the line still wants them gone - the two left are cancelled
    st2 = {"mG": make_state(make_fv(0.05), bids=[(0.04, 1_000)], asks=[(0.06, 1_000)], mid="mG", ex="G",
                            orders=[o for o in after1 if o.exchange_id == "G"], meta={k: qm1[k] for k in ("G-o1", "G-o2")})}
    cg2 = Intent(strategy="hold:walls", market_id="mG", exchange_id="G", kind="cancel", priority=3,
                 cancel_order_ids=["G-o1", "G-o2"])
    bl2 = rc.budget_loop(_cfg(cfg), Store(connect(":memory:")), st2, [cg2], 1_791_831_317.0)
    assert bl2["writes"] == 2 and not bl2["held"] and {"G-o1", "G-o2"} <= bl2["gone"]
    after2, qm2 = rc.chain_book_budget(after1, qm1, [cg2], bl2, 2, type(orders[0]), QuoteMeta)
    lines, never = rc.budget_lines(1_791_831_292.0, [bl1, bl2], [rc.budget_rest(orders, qmeta, keys),
                                                               rc.budget_rest(after1, qm1, keys),
                                                               rc.budget_rest(after2, qm2, keys)], keys)
    assert never == 0 and not [x for x in lines if "BW never" in x]
    assert "    rests at G hold:wall-b0.050: before 73,427 (G-o0) -> loop 1 0 -> loop 2 0" in lines
    assert "    rests at G hold:wall-b0.045: before 73,427 (G-o1) -> loop 1 73,427 (G-o1) -> loop 2 0" in lines
