"""The strategist's orders of 10-06 14:2x, item A21: the buy side of 171a's take. A NO position closed by YES bids (1000's
three fixed exits, and the dead-cash rule's (193) for any NO stock) takes when the others' asks pay a level's price - as
171a sells YES into bids that pay an offer's - and the take survives the loop's later stages."""
from conftest import make_fv, make_state
from test_catcher_unwind import _ladder_engine, _tq

LEVELS = [[0.895, 35_151], [0.880, 40_102], [0.860, 40_103]]  # 1000's three (YES bids: NO sold back at 0.105/0.12/0.14)


def _state(asks, orders=(), meta=None, position=-115_356):
    return make_state(make_fv(0.93), mid="m1000", ex="1000", position=position, avg_cost=0.137, bids=[(0.85, 1_000)],
                      asks=asks, orders=list(orders), meta=meta or {})


def test_a21_a_no_position_takes_where_the_asks_pay_a_bid_level(cfg, tmp_path):
    cfg.unwind.fixed_exits = {"1000": LEVELS}
    eng = _ladder_engine(cfg, tmp_path)
    clk = [1_801_000_000.0]
    eng.clock = lambda: clk[0]
    o1, m1 = _tq("B895", "bid", 0.885, 35_151, "1000", "unwind:fixedb0.895")  # as live: a tick off the ask
    o2, m2 = _tq("B880", "bid", 0.880, 40_102, "1000", "unwind:fixedb0.880")
    o3, m3 = _tq("B860", "bid", 0.860, 40_103, "1000", "unwind:fixedb0.860")
    st = _state([(0.89, 5_000), (0.895, 3_000), (0.90, 10_000)], [o1, o2, o3], {"B895": m1, "B880": m2, "B860": m3})
    out = eng.fixed_exits({"m1000": st}, [], {})
    takes = [(i.strategy, i.kind, i.side, i.price, i.qty) for i in out if i.kind == "take"]
    assert takes == [("unwind:fixed-takeb0.895", "take", "bid", 0.895, 8_000)]  # the asks at 0.890-0.895 that pay it
    q = [(i.strategy, i.price, i.qty) for i in out if i.kind == "quote"]
    assert q == [("unwind:fixedb0.895", 0.885, 27_151)]  # the rest of that level, one tick off the book
    # through the loop's later stages, as the engine runs them: the take stays
    its = eng._dedupe(out)
    its = eng.allocate(its, {"m1000": st}, 140_000.0, cash=20_000.0)
    its = eng.cap_resting_sells(its, {"m1000": st})
    its = eng.no_self_cross(its, {"m1000": st})
    its = eng.race_sum_guard(its, {"m1000": st})
    assert [(i.kind, i.side, i.price, i.qty) for i in its if i.kind == "take"] == [("take", "bid", 0.895, 8_000)]


def test_a21_the_dead_cash_exit_of_a_no_position_takes_the_same_way(cfg, tmp_path):
    eng = _ladder_engine(cfg, tmp_path)
    eng.clock = lambda: 1_801_000_000.0
    eng._dead_cash = {"1000": [[0.865, 10**9]]}  # (193's form: NO at 0.135 = a YES bid at 0.865 for all the shares)
    st = _state([(0.86, 20_000), (0.87, 9_000)])
    out = eng.fixed_exits({"m1000": st}, [], {})
    assert [(i.kind, i.side, i.price, i.qty) for i in out if i.kind == "take"] == [("take", "bid", 0.865, 20_000)]
    # the rest rests one tick under the best ask seen this loop (0.860), never crossing
    assert [(i.side, i.price, i.qty) for i in out if i.kind == "quote"] == [("bid", 0.855, 95_356)]
