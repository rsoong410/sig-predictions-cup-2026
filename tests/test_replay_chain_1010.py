"""The strategist's 10-09 23:3x item 2 (docs/PROPOSAL_REPLAY_PACING_10-10.md): tools/replay_check.py --chain N - at a step
whose lines include a "must be gone" one, the loops run on to N in all on the step's own book (cancels applied, new orders
resting, no fills), reported beside the one-loop result, which stays the gate; the engine's state and the scratch DB are
put back after the chain."""
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import replay_check as rc  # noqa: E402
from sigcup.strategies.base import Intent, QuoteMeta  # noqa: E402
from sigcup.tournament.models import Book, Level, Order  # noqa: E402
from test_catcher_unwind import engine0  # noqa: E402

CV = "CV {} a coverage entry outside its list"
T35 = ("T ladder stock + entries {} over the tripwire's 35% of bankroll (98,000, the base the engine's guard reads) with "
       "new entries")


def test_rc_chain_the_must_be_gone_lines_and_the_others():
    for line in (CV.format("1044"), T35.format("61,234"), "T m12 ladder stock + entries 4,100 over 3% of bankroll",
                 "CV 973 stock 2,000 + its entries 1,500 over 2% of bankroll",
                 "CV 973 cov:eb03@0.150: the play's stock 41,000 + it over 40% of bankroll",
                 "CV2 race r:ga ([1044, 973]): coverage's stock 3,000 + entries 900 over 2% of bankroll together",
                 "I3 cheap-side bids resting 12,000 + new 5,000 over their limit 15,000",
                 "I3 cheap-side stock 50,000 + resting 9,000 + new 2,000 over the cap 58,000"):
        assert rc.must_gone(line), line
    for line in ("A4 m1 a close at 0.410 under FV 0.430 - 0.01", "RT new round-trip bids 3,000 over the free cash above the floor",
                 "OFF 5 off-cancel writes (at most 4; singles one order each; idle)",
                 "T m12 ladder entry bid 0.120 off its levels (0.13/0.14, 2 ticks)", "CV 973 a coverage entry outside the band"):
        assert not rc.must_gone(line), line
    # the same rule, market and order whatever the figures; another market or order is another line
    assert rc.line_key(T35.format("61,234")) == rc.line_key(T35.format("58,900"))
    assert rc.line_key(CV.format("1044")) != rc.line_key(CV.format("973"))
    assert rc.line_key("CV 973 cov:eb03@0.150: the play's stock 41,000 + it over 40% of bankroll") != \
        rc.line_key("CV 973 cov:eb06@0.140: the play's stock 41,000 + it over 40% of bankroll")


def test_rc_chain_six_entries_off_the_list_at_four_a_loop_are_pacing_and_one_never_cancelled_is_not():
    # 204a's case: 6 coverage entries off the list (2 each in 1044, 973, 1042), 4 cancels a loop - one loop leaves 973's
    # and 1042's (4 of them in 1044 and 973 went first); the second loop takes the rest
    first = [CV.format("973"), CV.format("1042")]
    out, n = rc.chain_verdict(first, [[], []])
    assert n == Counter(gone=2) and out == [f"gone on loop 2 (pacing): {CV.format('973')}",
                                            f"gone on loop 2 (pacing): {CV.format('1042')}"]
    # a leftover the engine never cancels: still there after the chain
    out, n = rc.chain_verdict(first, [[CV.format("1042")], [CV.format("1042")]])
    assert n == Counter(gone=1, still=1) and out[1] == f"still there after 3 loops: {CV.format('1042')}"
    # gone on loop 2, back on loop 3: still there; gone only from loop 3 on: gone on loop 3
    out, n = rc.chain_verdict(first, [[], [CV.format("973")]] )
    assert n["still"] == 1
    out, n = rc.chain_verdict(first, [[CV.format("973"), CV.format("1042")], []])
    assert out == [f"gone on loop 3 (pacing): {CV.format('973')}", f"gone on loop 3 (pacing): {CV.format('1042')}"]


def test_rc_chain_rule_t_while_the_trims_drain_and_the_lines_later_loops_add():
    # 20 gated touch entries trimmed 12 a loop: rule T's line on loop 1 (figures change), under the line by loop 3
    first = [T35.format("61,234"), "A4 m1 a close at 0.410 under FV 0.430 - 0.01"]
    loops = [[T35.format("58,100"), "A4 m1 a close at 0.410 under FV 0.430 - 0.01"],
             ["A4 m1 a close at 0.410 under FV 0.430 - 0.01", "T m9 ladder entry bid 0.120 off its levels (0.13/0.14, 2 ticks)",
              CV.format("880")]]
    out, n = rc.chain_verdict(first, loops)
    # the one-loop A4 line is the gate's (not repeated); a new order off its levels on loop 3 is a line of the chained
    # view; a "must be gone" line that shows first on the last loop is still there
    assert n == Counter(gone=1, added=2)
    assert out == [f"gone on loop 3 (pacing): {T35.format('61,234')}",
                   "added on loop 3: T m9 ladder entry bid 0.120 off its levels (0.13/0.14, 2 ticks)",
                   f"added on loop 3: {CV.format('880')}"]
    # a "must be gone" line on loop 2 only (gone by the last) is not reported
    out, n = rc.chain_verdict([T35.format("61,234")], [[CV.format("880")], []])
    assert n == Counter(gone=1)


def _i(strategy, ex, kind, side="", price=None, qty=0, cancels=(), priority=10):
    return Intent(strategy=strategy, market_id="m" + ex, exchange_id=ex, kind=kind, side=side, price=price, qty=qty,
                  cancel_order_ids=list(cancels), priority=priority)


def test_rc_chain_the_book_carried_cancels_applied_new_orders_resting_no_fills():
    orders = [Order("A", "1044", "yes", "buy", 500.0, 0.12, True), Order("B", "1044", "yes", "buy", 400.0, 0.11, True),
              Order("C", "973", "yes", "sell", 300.0, 0.90, True)]
    qmeta = {o.order_id: QuoteMeta(o.order_id, "bid", o.price_limit, o.quantity, 0.1, strategy="cov:eb03@0.120")
             for o in orders}
    intents = [_i("cov:cancel", "1044", "cancel", cancels=["A"]),
               _i("cov:eb06@0.110", "1044", "quote", "bid", 0.105, 600, cancels=["B"]),  # (a re-price)
               _i("touch:eb0.100", "973", "quote", "bid", 0.10, 700),
               _i("catcher:take", "973", "take", "ask", 0.89, 50),  # (a take: no fill, nothing rests)
               _i("cov:cancel", "973", "cancel", cancels=["C"], priority=0)]  # (not sent: priority 0)
    out, qm = rc.chain_book(orders, qmeta, intents, 2, Order, QuoteMeta)
    assert [(o.order_id, o.exchange_id, o.action, o.quantity, o.price_limit) for o in out] == [
        ("C", "973", "sell", 300.0, 0.90), ("chain2-0", "1044", "buy", 600.0, 0.105), ("chain2-1", "973", "buy", 700.0, 0.10)]
    assert qm["chain2-0"].strategy == "cov:eb06@0.110" and set(qm) == {"C", "chain2-0", "chain2-1"}
    n = rc.chain_moves(intents)
    assert n == Counter({"cov cancels": 2, "cov new": 1, "touch new": 1})
    assert rc.chain_line([Counter({"cov cancels": 4}), Counter({"cov cancels": 2}), Counter()]) == "cov cancels 4 + 2 + 0"
    # the stored book as the next loop sees it: the others' orders as at the step, plus ours as carried
    depth = {"1044": Book("1044", "m1044", bids=[Level(0.12, 1_500.0), Level(0.11, 400.0)], asks=[Level(0.14, 900.0)])}
    d2 = rc.chain_depth(depth, orders, out, Book, Level)["1044"]
    assert [(x.price, x.quantity) for x in d2.bids] == [(0.12, 1_000.0), (0.105, 600.0)]
    assert [(x.price, x.quantity) for x in d2.asks] == [(0.14, 900.0)]
    assert [(x.price, x.quantity) for x in d2.without_own(out).bids] == [(0.12, 1_000.0)]


def test_rc_chain_the_engine_and_the_db_are_put_back_after_the_chain(cfg, tmp_path):
    eng = engine0(cfg, tmp_path)
    st = eng.store
    st.kv_set("cov", {"list": {"at": 1.0}})
    eng._cov_hb = {"markets": {"1044": {"off": None}}}
    eng._alias = eng._cov_hb["markets"]  # (two attributes sharing one dict stay sharing it)
    n_ev = st.one("SELECT COUNT(*) n FROM events_log")["n"]
    saved = rc.chain_save(eng, st)
    # inside the chain: the engine's state moves on, kv and events_log are written, Store's BEGIN/COMMIT and a script
    eng._cov_hb["markets"]["1044"]["off"] = "on the dump list"
    eng._new_thing = [1, 2]
    st.kv_set("cov", {"list": {"at": 2.0}})
    st.executemany("INSERT INTO events_log(ts, process, level, msg) VALUES(?, ?, ?, ?)", [(1.0, "replay", "INFO", "x")] * 3)
    st.conn.executescript("CREATE TABLE IF NOT EXISTS zz (a INTEGER); INSERT INTO zz VALUES(1);")
    assert st.kv_get("cov")["list"]["at"] == 2.0
    assert rc.chain_restore(eng, st, saved)
    assert st.kv_get("cov") == {"list": {"at": 1.0}}
    assert st.one("SELECT COUNT(*) n FROM events_log")["n"] == n_ev
    assert st.one("SELECT name FROM sqlite_master WHERE name='zz'") is None
    assert eng._cov_hb == {"markets": {"1044": {"off": None}}} and "_new_thing" not in eng.__dict__
    assert eng._alias is eng._cov_hb["markets"] and eng.store is st and eng.cfg is cfg
    # and the store works as before: its own BEGIN/COMMIT, autocommitted
    st.executemany("INSERT INTO events_log(ts, process, level, msg) VALUES(?, ?, ?, ?)", [(2.0, "replay", "INFO", "y")])
    assert not st.conn.in_transaction and st.one("SELECT COUNT(*) n FROM events_log")["n"] == n_ev + 1
    assert json.loads(st.one("SELECT value FROM kv WHERE key='cov'")["value"]) == {"list": {"at": 1.0}}
