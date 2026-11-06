"""The strategist's orders of 10-05 11:1x, items 1 and 2 (deploy 171): every line that is a percentage of bankroll reads
the bankroll at bid for our size (the daily-loss pause excepted); the ladder's backstop flag is cleared by the order
with its score kept; no order that buys YES goes out in a market on the no-bid list."""
from datetime import datetime, timezone

from sigcup.strategies.base import Intent

from conftest import make_fv, make_state
from test_catcher_unwind import _ladder_engine, _lfill
from test_mid_1005 import NOW, _mfill, _mid_engine, _mid_state, _set_centre


def _on(cfg):
    cfg.risk.cap_base_bid, cfg.risk.safety_base_bid = True, True


def test_d171_the_percentage_lines_base_is_the_bid_base_when_switched_on(cfg, tmp_path):
    eng = _ladder_engine(cfg, tmp_path)
    eng._cap_bank = 140_000.0
    assert eng.safety_bank(100_000.0) == 100_000.0  # off: the figure given (the bankroll at Kalshi's prices)
    _on(cfg)
    assert eng.safety_bank(100_000.0) == 140_000.0
    del eng.__dict__["_cap_bank"]  # before the first cap base of a process: the figure given
    assert eng.safety_bank(100_000.0) == 100_000.0
    cfg.risk.cap_base_bid = False  # no bid base at all: the figure given
    eng._cap_bank = 140_000.0
    assert eng.safety_bank(100_000.0) == 100_000.0


def test_d171_the_ladders_backstop_reads_the_bid_base(cfg, tmp_path):
    """-6,000 on its own size is under -5% of 100,000 at Kalshi's prices and over -5% of 140,000 at bid."""
    c = cfg.catcher
    c.touch_score_floor_pct, c.touch_score_hours = 5.0, 0.0
    now = 1_801_000_000.0

    def run(sub):
        eng = _ladder_engine(cfg, tmp_path / sub)
        eng.touch_list = lambda states, n: {"A": "bid"}
        eng._cap_bank = 140_000.0
        _lfill(eng, "A", now - 600, "buy", 0.10, 100_000, "touch:eb0.100")  # 10,000 at cost
        a = make_state(make_fv(0.03), bids=[(0.04, 100_000)], asks=[(0.11, 1_000)], mid="mA", ex="A", position=100_000,
                       avg_cost=0.10)  # worth 4,000 on its own size: -6,000
        eng.touch_layer({"mA": a}, 100_000.0, now)
        return eng._touch_kv()

    assert run("kalshi").get("bids_off")  # as before: -6% of the bankroll at Kalshi's prices
    _on(cfg)
    st = run("bid")
    assert not st.get("bids_off") and st.get("score") == -6000.0  # -4.3% of the bid base: on, the score recorded


def test_d171_a_flag_set_before_the_order_is_cleared_once_with_its_score_and_a_new_trip_sticks(cfg, tmp_path):
    c = cfg.catcher
    c.touch_score_floor_pct, c.touch_score_hours = 5.0, 0.0
    now = 1_801_000_000.0
    eng = _ladder_engine(cfg, tmp_path)
    eng.touch_list = lambda states, n: {"A": "bid"}
    _lfill(eng, "A", now - 7200, "buy", 0.10, 100_000, "touch:eb0.100")
    eng._touch_kv_save({"bids_off": True, "at": now - 3600, "why": "own-size score -4,811 under -5% of bankroll (-4,777)",
                        "score": -4810.92}, now - 3600)
    ok = make_state(make_fv(0.03), bids=[(0.06, 100_000)], asks=[(0.11, 1_000)], mid="mA", ex="A", position=100_000,
                    avg_cost=0.10)  # -4,000: over the line
    eng.touch_layer({"mA": ok}, 100_000.0, now)
    assert eng._touch_kv().get("bids_off")  # no order: sticky as ever
    c.touch_bids_on_at = datetime.fromtimestamp(now - 600, timezone.utc).isoformat()
    eng._touch_score_at, eng._ladder_book_c = 0.0, None
    out = eng.touch_layer({"mA": ok}, 100_000.0, now + 10)
    st = eng._touch_kv()
    assert not st.get("bids_off") and st.get("cleared_at") == now - 3600 and st.get("score") is not None
    assert not [i for i in out if i.kind == "cancel" and "bids off" in (i.reason or "")]  # no cancel for the switch
    assert len(eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'touch ladder bids on again by order%'")) == 1
    # it trips again: sticky, and the order's time does not clear a later flag
    bad = make_state(make_fv(0.03), bids=[(0.04, 100_000)], asks=[(0.11, 1_000)], mid="mA", ex="A", position=100_000,
                     avg_cost=0.10)  # -6,000
    eng._touch_score_at, eng._ladder_book_c = 0.0, None
    eng.touch_layer({"mA": bad}, 100_000.0, now + 400)
    assert eng._touch_kv().get("bids_off") and eng._touch_kv().get("at") == now + 400
    eng._touch_score_at, eng._ladder_book_c = 0.0, None
    eng.touch_layer({"mA": ok}, 100_000.0, now + 800)
    assert eng._touch_kv().get("bids_off")
    assert len(eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'touch ladder bids on again by order%'")) == 1


def test_d171_the_mid_catchers_tripwires_read_the_bid_base(cfg, tmp_path):
    """-2,100 realized is past -2% of 100,000 (Kalshi's prices) and inside -2% of 150,000 (at bid for our size)."""
    _on(cfg)
    eng = _mid_engine(cfg, tmp_path)
    eng._cap_bank = 150_000.0
    _set_centre(eng, 0.50, NOW - 2_000)
    _mfill(eng, "M1", NOW - 900, "buy", 0.44, 30_500, "mid:eb06@0.440")
    _mfill(eng, "M1", NOW - 600, "sell", 0.37, 30_000, "mid:xa@0.500")
    ms = _mid_state(position=500, avg_cost=0.44)
    eng.mid_catcher({"mM1": ms}, 100_000.0, 50_000.0, NOW)
    assert not eng.mid_state().get("stopped")
    assert not eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'mid catcher tripwire%'")


def test_d171_no_order_that_buys_yes_goes_out_in_a_no_bid_market(cfg, tmp_path):
    eng = _ladder_engine(cfg, tmp_path)

    def it(kind, side, ex, strat):
        return Intent(strategy=strat, market_id="m" + ex, exchange_id=ex, kind=kind, side=side, price=0.13, qty=100)

    ins = [it("quote", "bid", "1077", "catcher:wall-cb0.135"), it("quote", "bid", "1077", "touch:eb0.125"),
           it("take", "bid", "1077", "taker:flow"), it("quote", "ask", "1077", "unwind:fixeda0.150"),
           it("quote", "ask", "1077", "monster:a0.95"), it("cancel", "", "1077", "catcher:wall-cb0.135"),
           it("quote", "bid", "1076", "catcher:wall-cb0.135")]
    assert eng.no_bid_markets(list(ins)) == ins and eng._no_bid_hb is None  # no list: nothing changes
    cfg.catcher.no_bid_markets = ["1077"]
    out = eng.no_bid_markets(list(ins))
    assert [(i.kind, i.side, i.exchange_id) for i in out] == [("quote", "ask", "1077"), ("quote", "ask", "1077"),
                                                              ("cancel", "", "1077"), ("quote", "bid", "1076")]
    assert eng._no_bid_hb == {"markets": ["1077"], "dropped": {"1077": 3}}


def test_d171a_a_level_the_book_already_pays_is_sold_into_it_by_a_take(cfg, tmp_path):
    """1077 at 11:40: the bid had come back to 0.155 / 0.150 and the 0.150 exit was rested at 0.160, a tick off the book.
    Now that level is sold into the bids at 0.150 or better by a take; the other two rest; and no second take or new
    resting order goes while the first may still be filling."""
    from test_catcher_unwind import _tq

    cfg.unwind.fixed_exits = {"F": [[0.150, 100], [0.160, 100], [0.175, 100]]}
    eng = _ladder_engine(cfg, tmp_path)
    clk = [1_801_000_000.0]
    eng.clock = lambda: clk[0]
    o1, m1 = _tq("X15", "ask", 0.16, 100, "F", "unwind:fixeda0.150")  # as 171 left it: a tick off the book
    o2, m2 = _tq("X16", "ask", 0.16, 100, "F", "unwind:fixeda0.160")
    o3, m3 = _tq("X17", "ask", 0.175, 100, "F", "unwind:fixeda0.175")
    book = dict(bids=[(0.155, 50), (0.15, 500)], asks=[(0.165, 100)])
    f = make_state(make_fv(0.01), mid="mF", ex="F", position=300, avg_cost=0.135, orders=[o1, o2, o3],
                   meta={"X15": m1, "X16": m2, "X17": m3}, **book)
    out = eng.fixed_exits({"mF": f}, [], {})
    assert [(i.strategy, i.kind, i.side, i.price, i.qty) for i in out if i.kind == "take"] == [
        ("unwind:fixed-takea0.150", "take", "ask", 0.15, 100)]
    assert [i.cancel_order_ids for i in out if i.kind == "cancel"] == [["X15"]]  # its resting order goes with the take
    assert not [i for i in out if i.kind == "quote"]  # the two higher levels rest as they are
    # the position has not come down yet: nothing more goes in this market
    assert eng.fixed_exits({"mF": f}, [], {}) == []
    # the take filled: the two higher levels hold the rest, nothing at 0.150
    f2 = make_state(make_fv(0.01), mid="mF", ex="F", position=200, avg_cost=0.135, orders=[o2, o3], meta={"X16": m2, "X17": m3},
                    bids=[(0.15, 450)], asks=[(0.165, 100)])
    assert eng.fixed_exits({"mF": f2}, [], {}) == []
    # a bid that reaches only part of a level: that part is taken, the rest rests one tick off the book
    eng2 = _ladder_engine(cfg, tmp_path / "part")
    g = make_state(make_fv(0.01), mid="mF", ex="F", position=300, avg_cost=0.135, bids=[(0.15, 60)], asks=[(0.165, 100)])
    out = eng2.fixed_exits({"mF": g}, [], {})
    assert sorted((i.strategy, i.kind, i.price, i.qty) for i in out) == [
        ("unwind:fixed-takea0.150", "take", 0.15, 60), ("unwind:fixeda0.150", "quote", 0.155, 40),
        ("unwind:fixeda0.160", "quote", 0.16, 100), ("unwind:fixeda0.175", "quote", 0.175, 100)]
    # a take that never filled is forgotten after three minutes
    clk[0] += 200.0
    eng._fixed_take["F"] = (300.0, 100.0, clk[0] - 190.0)
    assert [i.kind for i in eng.fixed_exits({"mF": f}, [], {}) if i.kind == "take"] == ["take"]
