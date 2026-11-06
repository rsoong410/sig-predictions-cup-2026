"""10-01 pm strategy: extreme catchers C(i) and the unwind / netting closer C(iv) + D."""

import pytest

from sigcup.config import Config
from sigcup.db import Store
from sigcup.demo import build_world
from sigcup.engine import Engine
from sigcup.executor import PaperExecutor
from sigcup.strategies import catcher, unwind
from sigcup.strategies.base import QuoteMeta
from sigcup.tournament.client import TournamentClient

from conftest import make_book, make_fv, make_order, make_state

BANK = 100_000.0


def on(cfg):
    cfg.catcher.enabled = True
    cfg.unwind.enabled = True
    return cfg


def engine0(cfg, tmp_path):
    cfg.risk.stop_file = str(tmp_path / "STOP")
    store = Store.open(str(tmp_path / "e.db"), process="engine")
    return Engine(cfg, store, client=None, executor=PaperExecutor(cfg, store))


def gen(ms, cfg, tmp_path, budget=100, live=False, others=()):
    """The engine's catcher pass for one market (plus `others` in the same race)."""
    cfg.catcher.max_new_per_loop = budget
    eng = engine0(cfg, tmp_path)
    states = {m.market_id: m for m in (ms, *others)}
    for m in states.values():
        m.race_key = "race"
    return [i for i in eng._catchers(states, BANK, live, 1_801_000_000.0) if i.market_id == ms.market_id]


def quotes(intents):
    return {i.strategy: i for i in intents if i.kind == "quote"}


def test_two_levels_a_side_sized_to_a_sweep(cfg, tmp_path):
    q = quotes(gen(make_state(make_fv(0.50)), on(cfg), tmp_path))
    assert set(q) == {"catcher:b0.010", "catcher:b0.100", "catcher:a0.990", "catcher:a0.900"}
    # generic_notional 10,000 of the sweeper's money at our price: 10,000 / 0.99 and 10,000 / 0.90
    assert q["catcher:b0.010"].qty == 10101 and q["catcher:a0.990"].qty == 10101
    assert q["catcher:b0.100"].qty == 11111 and q["catcher:a0.900"].qty == 11111


def test_inner_levels_need_more_than_20_pts(cfg, tmp_path):
    q = quotes(gen(make_state(make_fv(0.15)), on(cfg), tmp_path))
    assert {t for t in q if t.startswith("catcher:b")} == {"catcher:b0.010"}  # 0.10 has 5 pts < 20
    assert {t for t in q if t.startswith("catcher:a")} == {"catcher:a0.990", "catcher:a0.900"}
    q = quotes(gen(make_state(make_fv(0.009)), on(cfg), tmp_path))
    assert not any(t.startswith("catcher:b") for t in q)  # a 0.01 bid has no edge at FV 0.009


def test_placement_throttle_biggest_edge_first(cfg, tmp_path):
    q = quotes(gen(make_state(make_fv(0.50)), on(cfg), tmp_path, budget=2))
    assert set(q) == {"catcher:b0.010", "catcher:a0.990"}  # 49 pts each: the furthest levels first


def _rest(ms, oid, t, side, price, qty, fv):
    o = make_order(oid, side, price, qty)
    ms.open_orders.append(o)
    ms.quote_meta[oid] = QuoteMeta(oid, side, price, qty, fv, t)
    return o


def test_resting_level_kept_then_pulled_when_its_edge_goes(cfg, tmp_path):
    on(cfg)
    ms = make_state(make_fv(0.50))
    _rest(ms, "b10", "catcher:b0.100", "bid", 0.10, 11111, 0.50)
    assert "catcher:b0.100" not in quotes(gen(ms, cfg, tmp_path))  # kept: queue position
    ms.fv = make_fv(0.25)  # 15 pts of edge: below 20 -> routine pull
    c = [i for i in gen(ms, cfg, tmp_path) if i.cancel_order_ids == ["b10"]]
    assert c and c[0].kind == "cancel" and c[0].priority > 0
    ms.fv = make_fv(0.05)  # below the minimum edge -> urgent
    c = [i for i in gen(ms, cfg, tmp_path) if i.cancel_order_ids == ["b10"]]
    assert c and c[0].priority == 0


def test_stale_fv_pulls_only_levels_near_fv(cfg, tmp_path):
    on(cfg)
    ms = make_state(make_fv(0.15, stale=True, age=1200))
    _rest(ms, "b01", "catcher:b0.010", "bid", 0.01, 1000, 0.15)  # 14 pts from FV: pulled
    _rest(ms, "a90", "catcher:a0.900", "ask", 0.90, 1000, 0.15)  # 75 pts from FV: stays
    out = gen(ms, cfg, tmp_path)
    assert [i.cancel_order_ids for i in out] == [["b01"]] and out[0].priority == 0


def test_cash_cap_per_race_counts_held_catches(cfg, tmp_path):
    on(cfg)
    # a catch held in the same (near-certain: 30%) race, NO bought at 0.10 x 320,000 = 32,000 cash: cap used
    held = make_state(make_fv(0.009), mid="2", ex="102", position=-320_000, avg_cost=0.10)
    assert {t for t in quotes(gen(make_state(make_fv(0.50)), cfg, tmp_path, others=(held,)))
            if not t.endswith("0.990") and not t.endswith("0.010")} == set()
    assert quotes(gen(make_state(make_fv(0.50)), cfg, tmp_path, others=(held,))) == {}


def test_paper_only_unless_live_flag(cfg, tmp_path):
    on(cfg)
    cfg.catcher.live = False
    assert gen(make_state(make_fv(0.50)), cfg, tmp_path, live=True) == []
    cfg.catcher.live = True
    assert quotes(gen(make_state(make_fv(0.50)), cfg, tmp_path, live=True))


# ---------------------------------------------------------------- wall stepping (10-01 15:05)
def wall_cfg(cfg):
    on(cfg)
    cfg.catcher.wall_exchanges = ["100"]
    return cfg


def test_steps_one_tick_inside_the_innermost_wall_sized_to_the_sweep(cfg, tmp_path):
    wall_cfg(cfg)
    ms = make_state(make_fv(0.009), asks=[(0.02, 500), (0.30, 3000), (0.92, 99_000), (0.95, 40_000)])
    q = quotes(gen(ms, cfg, tmp_path))
    w = q["catcher:wall-a"]
    assert w.price == pytest.approx(0.915) and w.side == "ask"
    assert w.qty == int(100_000 / 0.915)  # a 100k sweep buying YES at 0.915; cash at risk ~9.3k < 15%
    assert w.priority == catcher.PRIORITY_WALL < catcher.PRIORITY_CATCHER and "catcher:a0.990" not in q  # walls first; replaces the ladder


def test_wall_size_capped_by_cash_at_risk(cfg, tmp_path):
    wall_cfg(cfg)
    cfg.catcher.wall_notional = 1_000_000  # would be 1.09M shares: capped
    ms = make_state(make_fv(0.009), asks=[(0.92, 99_000)])
    w = quotes(gen(ms, cfg, tmp_path))["catcher:wall-a"]
    assert w.qty == 250_000  # 30% (a near-certain race) = 30,000 cash / 0.085 = 352,941: max_level_qty 250k


def test_re_steps_when_they_step_inside_us_but_never_past_the_floor(cfg, tmp_path):
    wall_cfg(cfg)
    ms = make_state(make_fv(0.009), asks=[(0.915, 109_289), (0.92, 99_000)])
    o = _rest(ms, "w1", "catcher:wall-a", "ask", 0.915, 109_289, 0.009)
    ms.book_ex_own = ms.book.without_own([o])
    assert "catcher:wall-a" not in quotes(gen(ms, cfg, tmp_path))  # ahead of the 0.92 wall: keep
    ms = make_state(make_fv(0.009), asks=[(0.91, 50_000), (0.915, 109_289), (0.92, 99_000)])
    o = _rest(ms, "w1", "catcher:wall-a", "ask", 0.915, 109_289, 0.009)
    ms.book_ex_own = ms.book.without_own([o])
    w = quotes(gen(ms, cfg, tmp_path))["catcher:wall-a"]
    assert w.price == pytest.approx(0.905) and w.cancel_order_ids == ["w1"]  # re-step inside them
    ms = make_state(make_fv(0.009), asks=[(0.21, 50_000)])
    w = quotes(gen(ms, cfg, tmp_path))["catcher:wall-a"]
    assert w.price == pytest.approx(0.205)  # 19.6 pts: fine with the 5-pt floor (15:50)
    ms = make_state(make_fv(0.009), asks=[(0.05, 50_000), (0.20, 100_000)])  # the front is inside the floor
    w = quotes(gen(ms, cfg, tmp_path))["catcher:wall-a"]
    assert w.price == pytest.approx(0.06) and "floor" in w.reason  # sit AT the floor (0.009 + 5 pts -> 0.06)


def test_wall_level_is_sticky_when_the_wall_goes(cfg, tmp_path):
    wall_cfg(cfg)
    ms = make_state(make_fv(0.009), asks=[(0.915, 109_289)])
    o = _rest(ms, "w1", "catcher:wall-a", "ask", 0.915, 109_289, 0.009)
    ms.book_ex_own = ms.book.without_own([o])
    out = gen(ms, cfg, tmp_path)
    assert not [i for i in out if "w1" in i.cancel_order_ids]  # no wall in view: our level stays


def test_bid_wall_in_a_near_certain_d_market(cfg, tmp_path):
    wall_cfg(cfg)
    ms = make_state(make_fv(0.99), bids=[(0.985, 2000), (0.5, 900), (0.08, 88_527)])
    w = quotes(gen(ms, cfg, tmp_path))["catcher:wall-b"]
    assert w.price == pytest.approx(0.085) and w.side == "bid" and w.qty == int(100_000 / 0.915)


def test_far_catcher_quotes_bypass_the_portfolio_budget(cfg, tmp_path):
    from sigcup.strategies.base import Intent
    wall_cfg(cfg)
    eng = engine0(cfg, tmp_path)
    ms = make_state(make_fv(0.009), position=-400_000, avg_cost=0.25)  # 100k committed: budget gone
    ms2 = make_state(make_fv(0.40), mid="2", ex="102")
    far = Intent(strategy="catcher:wall-a", market_id="1", exchange_id="100", kind="quote", side="ask",
                 price=0.915, qty=109_289, fv=0.009)
    other = Intent(strategy="taker", market_id="2", exchange_id="102", kind="take", side="bid", price=0.30,
                   qty=1000, fv=0.40)
    out = eng.allocate([far, other], {"1": ms, "2": ms2}, BANK)
    assert far in out and far.qty == 109_289
    assert other not in out or other.qty < 1000


# ---------------------------------------------------------------- unwind
def test_catcher_fill_closes_at_once_at_the_touch(cfg):
    on(cfg)
    ms = make_state(make_fv(0.50), bids=[(0.49, 1000), (0.48, 5000)], position=2500, avg_cost=0.02)
    out = unwind.generate(ms, cfg, live=False)
    assert len(out) == 1 and out[0].kind == "take" and out[0].side == "ask" and out[0].qty == 2500
    assert out[0].price == pytest.approx(0.48)


def test_no_position_closes_by_buying_yes(cfg):
    on(cfg)
    # sold YES at 0.30 (a NO at 0.70); FV 0.25: NO worth 0.75, edge 5 pts -> take when >= 2.5 pts realized
    ms = make_state(make_fv(0.25), asks=[(0.26, 500), (0.27, 800), (0.29, 900)], position=-1000, avg_cost=0.70)
    out = unwind.generate(ms, cfg, live=False)
    assert out[0].kind == "take" and out[0].side == "bid" and out[0].qty == 1000 and out[0].price == pytest.approx(0.27)


def test_otherwise_rests_the_close_at_fv_plus_one(cfg):
    on(cfg)
    ms = make_state(make_fv(0.50), bids=[(0.47, 1000)], asks=[(0.53, 1000)], position=300, avg_cost=0.47)
    out = unwind.generate(ms, cfg, live=False)  # edge 3: needs 1.5 pts now, the bid gives 0
    assert out[0].kind == "quote" and out[0].side == "ask" and out[0].price == pytest.approx(0.51) and out[0].qty == 300


def test_near_certain_catch_is_closed_at_once(cfg):
    """A catch in a near-certain market (sold YES at 0.95 = NO at 0.05, FV 0.01) is closed by buying YES ~0.02:
    YES + NO net to 1.00, so ~93 pts are realized as cash at once (forensics 10-01: that is where sweeps go)."""
    on(cfg)
    ms = make_state(make_fv(0.01), asks=[(0.02, 20000)], position=-10000, avg_cost=0.05)
    out = unwind.generate(ms, cfg, live=False)
    assert out[0].kind == "take" and out[0].side == "bid" and out[0].qty == 10000 and out[0].price == pytest.approx(0.02)


def test_near_certain_position_without_an_immediate_close_is_not_rested(cfg):
    on(cfg)
    ms = make_state(make_fv(0.99), bids=[(0.95, 10000)], position=5170, avg_cost=0.965)
    assert unwind.generate(ms, cfg, live=False) == []  # no resting sale of a near-certain winner at ~fair


def test_hold_markets_are_never_unwound(cfg):
    on(cfg)
    cfg.unwind.hold_markets = ["1"]
    ms = make_state(make_fv(0.99), bids=[(0.985, 10000)], position=5170, avg_cost=0.965)
    assert unwind.generate(ms, cfg, live=False) == []


def test_legacy_hold_qty_is_held_and_catches_on_top_are_closed(cfg):
    on(cfg)
    cfg.unwind.hold_qty = {"1": -5182}  # legacy: long NO (sold YES) in a near-certain R market
    ms = make_state(make_fv(0.009), asks=[(0.02, 50000)], position=-5182, avg_cost=0.97)
    assert unwind.generate(ms, cfg, live=False) == []  # exactly the legacy: held
    ms = make_state(make_fv(0.009), asks=[(0.02, 50000)], position=-6482, avg_cost=0.786)  # + 1,300 caught at 0.95
    out = unwind.generate(ms, cfg, live=False)
    assert out[0].kind == "take" and out[0].side == "bid" and out[0].qty == 1300  # only the catch is closed
    ms = make_state(make_fv(0.009), bids=[(0.25, 1000)], position=300, avg_cost=0.02)  # legacy gone, flipped
    assert unwind.generate(ms, cfg, live=False)[0].qty == 300


def test_race_cap_counts_the_legacy_unless_excluded(cfg, tmp_path):
    on(cfg)
    cfg.catcher.live = True
    cfg.catcher.max_new_per_loop = 1000
    cfg.risk.stop_file = str(tmp_path / "STOP")
    cfg.unwind.hold_qty = {"2": -16_000}
    store = Store.open(str(tmp_path / "e.db"), process="engine")
    eng = Engine(cfg, store, client=None, executor=PaperExecutor(cfg, store))
    d = make_state(make_fv(0.991), mid="1", ex="101", position=16_000, avg_cost=0.97)
    r = make_state(make_fv(0.009), mid="2", ex="102", position=-16_000, avg_cost=0.97)
    for ms in (d, r):
        ms.race_key = "senate-ri"
    states = {"1": d, "2": r}
    assert eng._catchers(states, BANK, False, 1_801_000_000.0) == []  # legacy (31k cash) fills the 30% cap
    cfg.unwind.hold_qty = {"1": 16_000, "2": -16_000}
    cfg.catcher.cap_excludes_held = True  # your option (a)
    out = [i for i in eng._catchers(states, BANK, False, 1_801_000_000.0) if i.kind == "quote"]
    assert {i.strategy for i in out if i.market_id == "2"} == {"catcher:a0.990", "catcher:a0.900"}  # R offers
    assert {i.strategy for i in out if i.market_id == "1"} == {"catcher:b0.010", "catcher:b0.100"}  # D bids


# ---------------------------------------------------------------- engine (paper)
class Clock:
    def __init__(self, t=1_801_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def world(tmp_path):
    clock = Clock()
    cfg = Config()
    cfg.general.db_path = str(tmp_path / "c.db")
    cfg.general.host_role = "vps"
    cfg.fv.mapping_file = str(tmp_path / "mapping.csv")
    cfg.fv.overrides_file = str(tmp_path / "ov.csv")
    cfg.risk.stop_file = str(tmp_path / "STOP")
    cfg.maker.single_level = False
    store = Store.open(cfg.general.db_path, process="engine")
    sim, fair = build_world(store, tmp_path / "mapping.csv", clock=clock)
    client = TournamentClient(cfg.tournament, transport=sim.transport(), api_key="k", sleep=lambda s: None)
    eng = Engine(cfg, store, client, PaperExecutor(cfg, store, clock=clock), clock=clock, depth_reads_per_loop=12)
    return cfg, store, sim, fair, clock, eng


def test_paper_catcher_fill_is_closed_by_the_unwind(world):
    cfg, store, sim, fair, clock, eng = world
    on(cfg)
    cfg.catcher.max_new_per_loop = 1000
    cfg.catcher.cap_resting_to_free_cash = False  # the flow under test; the free-cash cap has its own test
    mid = next(m for m, f in sorted(fair.items()) if 0.45 < f < 0.55)
    ex = sim.markets[mid].exchange_id
    eng.step()
    rows = store.query("SELECT strategy, price FROM paper_orders WHERE status='open' AND exchange_id=?", (ex,))
    assert "catcher:b0.100" in {r["strategy"] for r in rows}
    clock.t += 10
    sim.seed_quote(ex, 0.08, None, size=5_000, owner="student")  # bids all the way down, like the real books
    r = sim.submit_other(ex, False, 0.005, 20_000, owner="fatfinger")  # a sell sweep through every bid
    assert r["quantityTraded"] > 0
    for o in [o for o in sim.orders.values() if o.owner == "fatfinger" and o.open]:
        o.open = False  # the fat finger's leftover: gone (the taker would otherwise buy it too)
    sim.seed_quote(ex, round(fair[mid] - 0.01, 3), None, size=50_000, owner="refill")  # bids refill near fair
    for _ in range(6):
        clock.t += 15
        eng.step()
    f = store.query("SELECT strategy, SUM(yes_qty) q FROM paper_fills WHERE exchange_id=? GROUP BY strategy", (ex,))
    got = {x["strategy"]: x["q"] for x in f}
    assert got.get("catcher:b0.100", 0) > 0  # the catcher bought YES far below FV ...
    assert got.get("unwind", 0) < 0  # ... and the unwind sold it back near fair


def test_off_grid_or_market_prices_never_reach_the_api(world):
    """Price 1 (buy) / 0 (sell) is a MARKET order on this platform: rejected before sending, logged."""
    from sigcup.executor import LiveExecutor
    from sigcup.strategies.base import Intent
    cfg, store, sim, fair, clock, eng = world
    cfg.trading.live = True
    sent = []

    class Spy:
        tournament_id = "t"
        def __getattr__(self, name):
            def f(*a, **k):
                sent.append(name)
                raise AssertionError(f"no API call expected, got {name}")
            return f
    ex = LiveExecutor(cfg, store, Spy(), clock=clock)
    bad = [Intent(strategy="x", market_id="1", exchange_id="100", kind="take", side="bid", price=1.0, qty=1),
           Intent(strategy="x", market_id="1", exchange_id="100", kind="quote", side="ask", price=0.0, qty=1),
           Intent(strategy="x", market_id="1", exchange_id="100", kind="quote", side="bid", price=0.0137, qty=1)]
    ex.execute(bad, {}, "L")
    assert not sent and {i.status for i in bad} == {"rejected"}
    rows = store.query("SELECT status FROM intents WHERE strategy='x'")
    assert [r["status"] for r in rows] == ["rejected"] * 3


def test_unwind_never_sweeps_more_than_three_levels(cfg):
    on(cfg)
    ms = make_state(make_fv(0.009), asks=[(0.01, 100), (0.02, 100), (0.03, 100), (0.04, 100), (0.05, 100)],
                    position=-10_000, avg_cost=0.085)
    out = unwind.generate(ms, cfg, live=False)
    assert out[0].kind == "take" and out[0].qty == 300 and out[0].price == pytest.approx(0.03)


def test_no_wall_level_where_the_floor_is_off_the_grid(cfg, tmp_path):
    wall_cfg(cfg)
    ms = make_state(make_fv(0.99), asks=[(0.995, 400_000)], bids=[(0.76, 20_000)])  # 0.99 + 20 pts > 0.995
    q = quotes(gen(ms, cfg, tmp_path))
    assert "catcher:wall-a" not in q and q["catcher:wall-b"].price == pytest.approx(0.765)
    assert not any(t.startswith("catcher:b0") for t in q)  # the wall replaces the ladder on its side


def test_race_wall_levels_split_the_cash_cap(cfg, tmp_path):
    wall_cfg(cfg)
    cfg.catcher.wall_exchanges = ["101", "102"]
    d = make_state(make_fv(0.99), mid="1", ex="101", bids=[(0.76, 20_000)])
    r = make_state(make_fv(0.009), mid="2", ex="102", asks=[(0.21, 19_000)])
    out = gen(d, cfg, tmp_path, others=(r,))
    wb = quotes(out)["catcher:wall-b"]
    assert wb.qty == int(15_000 / 0.765)  # half of the 30,000 near-certain race cap at 0.765 cash a share


def test_dropped_levels_still_far_from_fv_expire_instead_of_spending_writes(cfg, tmp_path):
    on(cfg)
    ms = make_state(make_fv(0.009))
    _rest(ms, "a95", "catcher:a0.950", "ask", 0.95, 1371, 0.009)  # an old 4-level ladder order, 94 pts: stays
    _rest(ms, "a30", "catcher:a0.300", "ask", 0.30, 1000, 0.15)  # FV moved: 29 pts... still far: stays
    out = gen(ms, cfg, tmp_path)
    assert not [i for i in out if i.kind == "cancel"]
    ms.fv = make_fv(0.20)  # now the 0.30 ask has 10 pts < 20: pulled
    out = gen(ms, cfg, tmp_path)
    assert [i.cancel_order_ids for i in out if i.kind == "cancel"] == [["a30"]]



def test_cycle_re_offers_a_front_fill_inside_the_other_sides_front_wall(cfg):
    """15:50 rule 3: we sold YES at our 0.21 wall level in a 0.009 market (a NO long at 0.79); no netting
    close (the asks start at 0.80): bid one tick inside the front bid wall."""
    wall_cfg(cfg)
    ms = make_state(make_fv(0.009), bids=[(0.02, 5000), (0.015, 22_940), (0.01, 1_000_000)], asks=[(0.80, 500)],
                    position=-9782, avg_cost=0.79)
    out = unwind.generate(ms, cfg, live=False)
    assert out[0].kind == "quote" and out[0].side == "bid" and out[0].price == pytest.approx(0.02)
    assert out[0].qty == 9782 and "cycle" in out[0].reason
    # a YES long bought at 0.765 in a 0.99 market: offer one tick inside the front offer wall (0.97 -> 0.965)
    ms = make_state(make_fv(0.99), bids=[(0.76, 50_000)], asks=[(0.97, 24_732), (0.99, 149_580)],
                    position=10_101, avg_cost=0.765)
    out = unwind.generate(ms, cfg, live=False)
    assert out[0].kind == "quote" and out[0].side == "ask" and out[0].price == pytest.approx(0.965)


def test_cycle_netting_close_still_first(cfg):
    wall_cfg(cfg)
    ms = make_state(make_fv(0.009), bids=[(0.015, 22_940)], asks=[(0.02, 20_000)], position=-9782, avg_cost=0.79)
    out = unwind.generate(ms, cfg, live=False)
    assert out[0].kind == "take" and out[0].price == pytest.approx(0.02)  # buys YES back at 0.02: +19 pts now


def test_cycle_holds_when_nothing_profitable_is_in_view(cfg):
    wall_cfg(cfg)
    ms = make_state(make_fv(0.50), bids=[(0.45, 1000)], asks=[(0.56, 1000)], position=1000, avg_cost=0.60)
    assert unwind.generate(ms, cfg, live=False) == []  # no offer wall: held until something arrives


def test_duplicate_orders_on_a_level_keep_the_right_one_and_cancel_the_rest_urgently(cfg, tmp_path):
    wall_cfg(cfg)
    ms = make_state(make_fv(0.99), bids=[(0.93, 21_172)])
    olds = [_rest(ms, "w1", "catcher:wall-b", "bid", 0.765, 13_635, 0.99),
            _rest(ms, "w2", "catcher:wall-b", "bid", 0.775, 13_460, 0.99)]
    keep = _rest(ms, "w3", "catcher:wall-b", "bid", 0.935, 33_000, 0.99)
    ms.book_ex_own = ms.book.without_own(olds + [keep])
    out = [i for i in gen(ms, cfg, tmp_path) if i.strategy == "catcher:wall-b"]
    assert [(i.kind, sorted(i.cancel_order_ids), i.priority) for i in out] == [("cancel", ["w1", "w2"], 0)]



def test_cycle_uses_the_catch_cost_not_the_blend_with_the_legacy(cfg):
    wall_cfg(cfg)
    cfg.unwind.hold_qty = {"1": -5182}
    cfg.unwind.hold_cost = {"1": 0.97}
    # legacy NO 5,182 at 0.97 + caught NO 16,437 at 0.94 (sold YES at 0.06): blended 0.947
    ms = make_state(make_fv(0.009), bids=[(0.045, 30_000)], asks=[(0.30, 1000)], position=-21_619, avg_cost=0.947183)
    out = unwind.generate(ms, cfg, live=False)
    assert out[0].kind == "quote" and out[0].side == "bid" and out[0].price == pytest.approx(0.05) and out[0].qty == 16_437


def test_cycle_close_is_sticky_when_the_wall_is_out_of_view(cfg):
    wall_cfg(cfg)
    ms = make_state(make_fv(0.875), bids=[(0.87, 500)], asks=[(0.88, 500)], position=1946, avg_cost=0.855)
    o = make_order("c1", "ask", 0.92, 1946)
    ms.open_orders.append(o)
    ms.quote_meta["c1"] = QuoteMeta("c1", "ask", 0.92, 1946, 0.875, "unwind")
    assert unwind.generate(ms, cfg, live=False) == []  # shallow read, no wall: the 0.92 close stays


def test_wall_markets_need_no_rest_reads_while_realtime_is_up(world):
    """E13: with the realtime feed up, its pushed books are the full book; the engine skips its own
    full-depth reads of the wall markets (they cost a read and seconds each)."""
    cfg, store, sim, fair, clock, eng = world
    on(cfg)
    cfg.trading.live = False
    wall_ex = sorted(m.exchange_id for m in sim.markets.values())[:2]
    cfg.catcher.wall_exchanges = wall_ex
    calls = []
    real = eng.md.fetch_depth
    eng.md.fetch_depth = lambda mid, depth=20: calls.append((mid, depth)) or real(mid, depth=depth)
    eng.step()
    deep = [c for c in calls if c[1] == 200]
    assert deep  # no realtime: the wall markets are read at full depth
    # realtime up: books pushed (source rt) and a fresh heartbeat
    from sigcup.marketdata import MarketData
    md = MarketData(store, None, clock=clock)
    books = [b for m in sim.markets.values() if m.exchange_id in wall_ex for b in real(m.market_id, depth=200)]
    md.record_depth(books, source="rt")
    store.heartbeat("ok", {}, process="realtime")
    store.execute("UPDATE heartbeats SET ts=? WHERE process='realtime'", (clock(),))
    calls.clear()
    clock.t += 30
    store.execute("UPDATE heartbeats SET ts=? WHERE process='realtime'", (clock(),))
    eng.step()
    assert not [c for c in calls if c[1] == 200]



def test_cash_floor_closes_non_hot_positions_at_fv(cfg):
    """Your 10-01 17:2x rules 1+2: free cash below 10% of bankroll -> outside the wall markets, close at ~FV."""
    wall_cfg(cfg)  # wall market is exchange "100"; the positions below are on "200"
    ms = make_state(make_fv(0.125), mid="2", ex="200", bids=[(0.12, 300), (0.115, 400), (0.10, 9000)],
                    asks=[(0.14, 500)], position=-6024, avg_cost=0.855)  # NO long; FV of NO 0.875
    out = unwind.generate(ms, cfg, live=False, cash_low=True)
    assert out[0].kind == "take" and out[0].side == "bid" and out[0].price == pytest.approx(0.125) or out[0].kind == "quote"
    # no ask within 1 pt of FV (0.14 > 0.135): rest a bid AT FV (0.125)
    assert out[0].kind == "quote" and out[0].side == "bid" and out[0].price == pytest.approx(0.125) and out[0].qty == 6024
    ms = make_state(make_fv(0.125), mid="2", ex="200", asks=[(0.13, 2000), (0.135, 3000), (0.14, 9000)],
                    position=-6024, avg_cost=0.855)
    out = unwind.generate(ms, cfg, live=False, cash_low=True)
    assert out[0].kind == "take" and out[0].price == pytest.approx(0.135) and out[0].qty == 5000  # within 1 pt
    # near-certain outside the band too (MA R: FV 0.015, NO at 0.96): bid at FV
    ms = make_state(make_fv(0.015), mid="3", ex="300", asks=[(0.05, 1000)], position=-5229, avg_cost=0.96)
    out = unwind.generate(ms, cfg, live=False, cash_low=True)
    assert out[0].kind == "quote" and out[0].price == pytest.approx(0.015)
    # without the cash floor: the old rule (near-certain, nothing realizes now: no resting close)
    assert unwind.generate(ms, cfg, live=False, cash_low=False) == []


def test_cash_floor_leaves_the_wall_markets_cycles_alone(cfg):
    wall_cfg(cfg)
    ms = make_state(make_fv(0.009), bids=[(0.015, 22_940)], asks=[(0.80, 500)], position=-9782, avg_cost=0.79)
    out = unwind.generate(ms, cfg, live=False, cash_low=True)
    assert out[0].kind == "quote" and "cycle" in out[0].reason


def test_catchers_rest_no_more_than_free_cash_less_the_sniper_reserve(cfg, tmp_path):
    wall_cfg(cfg)
    cfg.catcher.max_new_per_loop = 100
    eng = engine0(cfg, tmp_path)
    ms = make_state(make_fv(0.009), asks=[(0.92, 99_000)])
    ms.race_key = "r"
    out = [i for i in eng._catchers({"1": ms}, BANK, False, 1_801_000_000.0, cash=15_000.0) if i.kind == "quote"]
    tot = sum(i.qty * (i.price if i.side == "bid" else 1 - i.price) for i in out)
    assert 0 < tot <= 15_000 * 0.9 + 1  # free cash 15k less the sniper reserve (10% of free cash, 17:50 A4)
    assert out[0].strategy == "catcher:wall-a"  # walls first
    out = [i for i in eng._catchers({"1": ms}, BANK, False, 1_801_000_000.0, cash=0.0) if i.kind == "quote"]
    assert out == []  # no free cash: nothing rests



def test_parked_catch_in_a_one_way_market_is_sold_within_a_point_of_cost(cfg):
    """17:50 A2: a YES catch at 0.935 where sweeps come one way: sold into bids >= 0.925 at once."""
    wall_cfg(cfg)
    ms = make_state(make_fv(0.99), bids=[(0.93, 5000), (0.925, 20_000), (0.90, 50_000)], asks=[(0.97, 30_000)],
                    position=17_194, avg_cost=0.935)
    out = unwind.generate(ms, cfg, live=False, one_way=True)
    assert out[0].kind == "take" and out[0].side == "ask" and out[0].price == pytest.approx(0.925) and out[0].qty == 17_194
    # bids more than a point under cost: the cycle close instead
    ms = make_state(make_fv(0.99), bids=[(0.91, 50_000)], asks=[(0.97, 30_000)], position=17_194, avg_cost=0.935)
    out = unwind.generate(ms, cfg, live=False, one_way=True)
    assert out[0].kind == "quote" and "cycle" in out[0].reason
    # listed market, not one-way: same exit; keep_parked wins over everything
    ms = make_state(make_fv(0.99), bids=[(0.93, 20_000)], position=17_194, avg_cost=0.935)
    cfg.unwind.parked_exit_markets = ["1"]
    assert unwind.generate(ms, cfg, live=False)[0].kind == "take"
    cfg.unwind.keep_parked = ["1"]
    assert not [i for i in unwind.generate(ms, cfg, live=False) if i.kind == "take"]


def test_flow_two_way_rates(tmp_path):
    from sigcup.cli import TAPE_DDL
    from sigcup.flow import two_way
    store = Store.open(str(tmp_path / "f.db"), process="tools")
    store.conn.executescript(TAPE_DDL)
    now = 1_790_900_000.0
    rows = []
    for k in range(3):  # three buy sweeps of 2,000 shares in 3 h
        t = now - 3000 * (k + 1)
        rows += [("1", f"b{k}a", t, 0.50, 1000), ("1", f"b{k}b", t + 1, 0.55, 1000)]
    rows += [("1", "s0a", now - 100, 0.60, 600), ("1", "s0b", now - 99, 0.40, 600)]  # one sell sweep of 1,200
    rows += [("1", "x0a", now - 50, 0.50, 50), ("1", "x0b", now - 49, 0.45, 50)]  # a tiny one: not counted
    store.executemany("INSERT INTO t_trades(exchange_id,trade_id,ts,price,size,side,market_id) VALUES(?,?,?,?,?,?,?)",
                      [(e, t, ts, p, q, None, "m") for e, t, ts, p, q in rows])
    b, s_, qb, qs = two_way(store, now, 3.0)["1"]
    assert (b, s_) == pytest.approx((1.0, 1 / 3)) and qb == pytest.approx(2000.0) and qs == pytest.approx(400.0)


def test_one_way_race_gets_the_reduced_cash_cap(cfg, tmp_path):
    wall_cfg(cfg)
    cfg.catcher.max_new_per_loop = 100
    cfg.catcher.cap_resting_to_free_cash = False
    eng = engine0(cfg, tmp_path)
    eng._flow_cache = (1_801_000_000.0, {"100": (2.0, 0.0, 50_000.0, 0.0)})  # buys only: one-directional
    cfg.catcher.wall_notional = 1_000_000  # so the cap binds
    ms = make_state(make_fv(0.009), asks=[(0.92, 99_000)])
    ms.race_key = "r"
    w = quotes(eng._catchers({"1": ms}, BANK, False, 1_801_000_000.0))["catcher:wall-a"]
    assert w.qty == int(10_000 / 0.085)  # 10% of bankroll in cash at 0.085 a share (not the 30% near-certain cap)



# ---------------------------------------------------------------- lottery (10-01 17:50 D8)
def test_lottery_tickets_below_fv_sized_to_the_cash_budget(cfg):
    from sigcup.strategies import lottery
    cfg.lottery.enabled = True
    ms = make_state(make_fv(0.05))
    out = lottery.generate(ms, cfg, 1.0, live=False, budget_left=[10])
    assert [(i.strategy, i.price, i.qty, i.ttl_s) for i in out] == [("lottery:b0.005", 0.005, 200, None),
                                                                    ("lottery:b0.010", 0.01, 100, None)]
    assert lottery.wanted(make_state(make_fv(0.008)), cfg) == [0.005]
    assert lottery.wanted(make_state(make_fv(0.12)), cfg) == []
    assert lottery.wanted(make_state(make_fv(0.004)), cfg) == []


def test_lottery_tickets_are_never_unwound(cfg):
    on(cfg)
    ms = make_state(make_fv(0.05), bids=[(0.04, 10_000)], position=300, avg_cost=0.01)
    assert unwind.generate(ms, cfg, live=False, lottery_qty=300) == []
    out = unwind.generate(ms, cfg, live=False, lottery_qty=200)  # 100 shares more than the tickets: unwound
    assert out and out[0].qty == 100


def test_engine_lottery_budget_and_no_tickets_against_a_no_position(cfg, tmp_path):
    cfg.lottery.enabled = True
    cfg.lottery.window = "00:00-23:59"  # (the overnight pass is tested separately)
    eng = engine0(cfg, tmp_path)
    a = make_state(make_fv(0.05), mid="1", ex="101")
    b = make_state(make_fv(0.08), mid="2", ex="102", position=-500, avg_cost=0.9)  # NO held: skipped
    out = [i for i in eng._lottery({"1": a, "2": b}, 5_000.0, False) if i.kind == "quote"]
    assert {i.market_id for i in out} == {"1"}
    assert sum(i.qty * i.price for i in out) <= 5_000.0 * 0.02 + 1e-6



def test_portfolio_budget_is_free_cash_less_what_resting_orders_would_use(cfg, tmp_path):
    from sigcup.strategies.base import Intent
    eng = engine0(cfg, tmp_path)
    ms = make_state(make_fv(0.40), mid="1", ex="101", position=200_000, avg_cost=0.5)  # 100k paid: positions don't count
    take = Intent(strategy="sniper", market_id="2", exchange_id="102", kind="take", side="bid", price=0.30, qty=10_000, fv=0.40)
    ms2 = make_state(make_fv(0.40), mid="2", ex="102")
    out = eng.allocate([take], {"1": ms, "2": ms2}, BANK, cash=1_500.0)
    assert out and out[0].qty == 5_000  # 1,500 of free cash buys 5,000 at 0.30
    o = make_order("r1", "bid", 0.30, 4_000)  # a resting bid elsewhere would use 1,200 of it
    ms2.open_orders.append(o)
    out = eng.allocate([take], {"1": ms, "2": ms2}, BANK, cash=1_500.0)
    assert out and out[0].qty == 1_000



# ---------------------------------------------------------------- evening restatement B4: cash never sleeps
def test_aged_lots_get_one_resting_offer_never_into_bids(cfg):
    """Decision 3 (10-01 evening): max(FV, one tick inside the opposite wall); never crossing; never below FV."""
    on(cfg)
    cfg.unwind.max_hold_s = 3600
    ms = make_state(make_fv(0.845), bids=[(0.78, 50_000)], asks=[(0.82, 90_000), (0.90, 20_000)],
                    position=6_679, avg_cost=0.819)
    out = unwind.generate(ms, cfg, live=False, age_s=7200, old_qty=6_679)
    aged = [i for i in out if i.strategy == "unwind:aged"]
    assert len(aged) == 1 and aged[0].kind == "quote" and aged[0].side == "ask" and aged[0].qty == 6_679
    assert aged[0].price == pytest.approx(0.845)  # max(FV 0.845, 0.82 - tick) = 0.845: not into the 0.78 bid
    assert not [i for i in out if i.kind == "take"]
    # a NO lot: a bid at min(FV, one tick inside the bid wall)
    ms = make_state(make_fv(0.155), bids=[(0.17, 20_000)], asks=[(0.30, 50_000)], position=-6_719, avg_cost=0.815)
    aged = [i for i in unwind.generate(ms, cfg, live=False, age_s=7200, old_qty=6_719) if i.strategy == "unwind:aged"]
    assert aged[0].side == "bid" and aged[0].price == pytest.approx(0.155)


def test_old_position_rule_spares_the_held_pair_and_tickets(cfg):
    on(cfg)
    cfg.unwind.max_hold_s = 3600
    cfg.unwind.hold_qty = {"1": -1553}
    ms = make_state(make_fv(0.625), bids=[(0.62, 5000)], asks=[(0.63, 5000)], position=-1553, avg_cost=0.37)
    assert unwind.generate(ms, cfg, live=False, age_s=99_999) == []
    cfg.unwind.hold_qty = {}
    ms = make_state(make_fv(0.05), bids=[(0.04, 10_000)], position=300, avg_cost=0.01)
    assert unwind.generate(ms, cfg, live=False, lottery_qty=300, age_s=99_999) == []


def test_engine_position_ages_track_sign_and_flat(cfg, tmp_path):
    eng = engine0(cfg, tmp_path)
    a = make_state(make_fv(0.5), mid="1", ex="101", position=100)
    ages = eng.position_ages({"1": a}, 1000.0)
    assert ages["101"] == 0.0
    assert eng.position_ages({"1": a}, 4000.0)["101"] == 3000.0  # held on
    a.position = -50  # flipped: a new clock
    assert eng.position_ages({"1": a}, 4100.0)["101"] == 0.0
    a.position = 0
    assert "101" not in eng.position_ages({"1": a}, 4200.0)



def test_lottery_only_in_the_overnight_window(cfg, tmp_path):
    cfg.lottery.enabled = True
    eng = engine0(cfg, tmp_path)
    a = make_state(make_fv(0.05), mid="1", ex="101")
    cfg.lottery.window = "00:00-00:00"  # an empty window: never
    assert eng._lottery({"1": a}, 5_000.0, False) == []
    cfg.lottery.window = "00:00-23:59"
    assert [i for i in eng._lottery({"1": a}, 5_000.0, False) if i.kind == "quote"]


def test_dynamic_walls_from_two_way_flow(cfg, tmp_path):
    from sigcup.cli import TAPE_DDL
    on(cfg)
    cfg.catcher.wall_exchanges = ["100"]
    eng = engine0(cfg, tmp_path)
    eng.store.conn.executescript(TAPE_DDL)
    now = 1_801_000_000.0
    rows = []
    for k in range(4):  # 4 buy and 4 sell sweeps of 2,000 shares on "555" over 3 h: two-way 1.3/h
        t = now - 2500 * (k + 1)
        rows += [("555", f"b{k}a", t, 0.40, 1000), ("555", f"b{k}b", t + 1, 0.45, 1000),
                 ("555", f"s{k}a", t + 100, 0.45, 1000), ("555", f"s{k}b", t + 101, 0.40, 1000)]
    eng.store.executemany("INSERT INTO t_trades(exchange_id,trade_id,ts,price,size,side,market_id) VALUES(?,?,?,?,?,?,?)",
                          [(e, t, ts, p, q, None, "m") for e, t, ts, p, q in rows])
    eng.flow(now)
    assert set(cfg.catcher.wall_exchanges) == {"100", "555"}



def test_aged_offer_covers_only_the_old_shares(cfg):
    on(cfg)
    cfg.unwind.max_hold_s = 3600
    ms = make_state(make_fv(0.50), bids=[(0.47, 9000)], asks=[(0.53, 9000)], position=9_000, avg_cost=0.47)
    out = unwind.generate(ms, cfg, live=False, age_s=6000, old_qty=4_500)
    aged = [i for i in out if i.strategy == "unwind:aged"]
    young = [i for i in out if i.strategy == "unwind" and i.kind == "quote"]
    assert aged and aged[0].qty == 4_500 and young and young[0].qty == 4_500  # the fresh half keeps its normal close


def test_global_floor_bounds_every_close(cfg):
    on(cfg)
    cfg.unwind.global_floor_pts = 1.0
    # a netting close at 25 pts realized would sell at 0.30 when FV is 0.50: below FV - 1 -> not taken
    ms = make_state(make_fv(0.50), bids=[(0.30, 5000)], asks=[(0.60, 5000)], position=1000, avg_cost=0.05)
    assert not [i for i in unwind.generate(ms, cfg, live=False) if i.kind == "take"]
    # a cycle close for a NO lot in a near-certain market (bid 0.05 with FV 0.009) is held to FV + 1 at most
    wall_cfg(cfg)
    ms = make_state(make_fv(0.009), bids=[(0.045, 30_000)], asks=[(0.80, 500)], position=-9782, avg_cost=0.94)
    out = unwind.generate(ms, cfg, live=False)
    assert all(i.price <= 0.02 + 1e-9 for i in out if i.kind == "quote")


def test_sell_now_markets_go_whatever_their_age(cfg):
    on(cfg)
    cfg.unwind.sell_now = ["1"]
    ms = make_state(make_fv(0.009), asks=[(0.135, 572), (0.155, 14_201), (0.20, 50_000)], position=-20_239, avg_cost=0.947)
    out = unwind.generate(ms, cfg, live=False, age_s=0.0)
    assert out[0].kind == "take" and out[0].price == pytest.approx(0.155) and out[0].qty == 14_773  # 0.20 is past 15 pts


def test_taker_only_where_the_book_straddles_fv(cfg):
    from sigcup.risk import RiskManager
    from sigcup.strategies import taker
    cfg.taker.closable_pts = 3.0
    cfg.taker.t_pts = 2.0
    ms = make_state(make_fv(0.845), bids=[(0.78, 5000)], asks=[(0.82, 90_000)])  # the whole book 3+ pts under FV
    assert taker.generate(ms, cfg, RiskManager(cfg), BANK) == []
    ms = make_state(make_fv(0.845), bids=[(0.83, 5000)], asks=[(0.82, 90_000)])  # a bid near FV: closable
    assert taker.generate(ms, cfg, RiskManager(cfg), BANK)


def test_engine_lots_grow_and_shrink_fifo(cfg, tmp_path):
    cfg.unwind.max_hold_s = 3600
    eng = engine0(cfg, tmp_path)
    eng._opened, eng._opened_sign = {}, {}
    eng._live_positions = {"101": (1000.0, 0.5)}
    eng.executor = object()  # not paper: read _live_positions
    assert eng.old_shares(1000.0) == {"101": 0.0}
    eng._live_positions = {"101": (1500.0, 0.5)}
    eng.old_shares(2000.0)  # +500 at t=2000
    eng._live_positions = {"101": (1200.0, 0.5)}  # -300: from the oldest lot
    assert eng.old_shares(4700.0) == {"101": 700.0}  # the t=1000 lot (1000-300) is over the hour; the t=2000 one is not
    assert eng.old_shares(5700.0) == {"101": 1200.0}



def test_daily_loss_pause_needs_a_second_reading(cfg, tmp_path):
    from sigcup.risk import RiskManager
    store = Store.open(str(tmp_path / "d.db"), process="engine")
    rm = RiskManager(cfg, store)
    t = 1_790_900_000.0
    assert rm.daily_status(100_000.0, t, "live") == (False, "")  # start of day
    assert rm.daily_status(92_000.0, t + 10, "live") == (False, "")  # one bad reading: not yet
    assert rm.daily_status(102_000.0, t + 20, "live") == (False, "")  # back: the breach is forgotten
    assert rm.daily_status(92_000.0, t + 30, "live") == (False, "")
    assert rm.daily_status(92_000.0, t + 45, "live") == (False, "")  # too soon to confirm
    paused, why = rm.daily_status(92_000.0, t + 70, "live")
    assert paused and "confirmed" in why


def test_edge_breaker_pauses_on_bad_fills(cfg, tmp_path):
    """Decision 2b (evening): rolling 60-min edge at fill below -1,500 -> paused for the day, fills logged."""
    from sigcup.executor import LiveExecutor
    cfg.trading.live = True
    cfg.risk.edge_breaker = -1500.0
    cfg.risk.stop_file = str(tmp_path / "STOP")
    store = Store.open(str(tmp_path / "b.db"), process="engine")
    now = 1_801_000_000.0

    class C:
        tournament_id = "t"
        allow_writes = True
        allow_cancels = True

        def fills(self, limit=100, max_pages=1):
            from datetime import datetime, timezone
            iso = datetime.fromtimestamp(now - 60, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            return [{"id": 1, "orderId": 9, "exchangeId": "857", "marketId": "168", "price": 0.745, "quantity": 20000,
                     "side": "yes", "filledAt": iso}]
    store.execute("INSERT INTO fv_log(ts, market_id, fv) VALUES(?,?,?)", (now - 600, "168", 0.845))
    store.execute("INSERT INTO t_orders(order_id, exchange_id, side, action, price, quantity, open) VALUES('9','857','yes','sell',0.745,20000,0)")
    eng = Engine(cfg, store, client=C(), executor=LiveExecutor(cfg, store, C(), clock=lambda: now), clock=lambda: now)
    why = eng.edge_breaker(now)
    assert "edge breaker" in why  # 20,000 sold 10 pts under FV: -2,000
    assert store.one("SELECT paused FROM daily WHERE paused=1")["paused"] == 1
    assert store.one("SELECT COUNT(*) c FROM events_log WHERE msg='edge breaker: offending fill'")["c"] == 1


def test_aged_offer_resting_is_kept_not_crashed_and_size_growth_waits(cfg):
    """10-01 21:05: a resting aged offer crashed every engine loop (QuoteMeta has fv_at_place, not fv). It is kept
    while FV holds; more lots aging into it wait for the 10-min cadence; fewer aged shares than it offers: shrink now."""
    import time as _t
    from datetime import datetime, timezone

    on(cfg)
    cfg.unwind.max_hold_s = 3600
    cfg.unwind.aged_reprice_s = 600
    unwind._AGED_PLACED.clear()

    def state(created_s_ago, qty_on_order, fv=0.845):
        o = make_order("A1", "ask", 0.845, qty_on_order)
        o.created_at = datetime.fromtimestamp(_t.time() - created_s_ago, timezone.utc).isoformat()
        meta = {"A1": QuoteMeta("A1", "ask", 0.845, qty_on_order, 0.845, strategy="unwind:aged")}
        return make_state(make_fv(fv), bids=[(0.78, 50_000)], asks=[(0.82, 90_000)], position=6_679, avg_cost=0.819,
                          orders=[o], meta=meta)

    def aged(ms, old):
        return [i for i in unwind.generate(ms, cfg, live=False, age_s=7200, old_qty=old) if i.strategy == "unwind:aged"]

    assert aged(state(60, 6_679), 6_679) == []  # resting, FV unchanged: kept (and no crash)
    assert aged(state(60, 4_000), 6_679) == []  # more aged shares, placed 1 min ago: waits
    out = aged(state(900, 4_000), 6_679)  # 15 min later: re-placed with all of them
    assert len(out) == 1 and out[0].qty == 6_679 and out[0].cancel_order_ids == ["A1"]
    out = aged(state(60, 6_679), 3_000)  # fewer aged shares than offered: shrunk at once
    assert len(out) == 1 and out[0].qty == 3_000
    assert aged(state(60, 6_679, fv=0.86), 6_679) == []  # FV moved but placed 1 min ago: kept
    out = aged(state(900, 6_679, fv=0.86), 6_679)  # FV moved, 15 min old: re-priced
    assert len(out) == 1 and out[0].price == pytest.approx(0.86)


def test_one_strategy_failing_does_not_freeze_the_others(cfg, tmp_path):
    """10-01 21:05-21:13: an unwind bug failed every engine step, so walls and cycles stopped too."""
    eng = engine0(cfg, tmp_path)

    def boom():
        raise AttributeError("'QuoteMeta' object has no attribute 'fv'")

    assert eng._isolated("unwind", "1010", boom) == []
    assert "unwind" in eng._strategy_errors
    assert eng._isolated("catchers", "", lambda: ["ok"]) == ["ok"]



# ---------------------------------------------------------------- 21:2x strategist: walls get cash first
def test_sniper_lots_get_an_exit_at_fv_now_and_the_rest_goes_on(cfg):
    """Decision 3: every sniper lot gets its exit offer now (no 60-min wait) at FV rounded in our favour; the rest of
    the position keeps its normal close."""
    on(cfg)
    cfg.unwind.max_hold_s = 3600
    ms = make_state(make_fv(0.8425), bids=[(0.78, 50_000)], asks=[(0.82, 90_000)], position=9_000, avg_cost=0.82)
    out = unwind.generate(ms, cfg, live=False, age_s=0.0, old_qty=0.0, exit_qty=6_000)
    ex = [i for i in out if i.strategy == "unwind:exit"]
    assert len(ex) == 1 and ex[0].kind == "quote" and ex[0].side == "ask" and ex[0].qty == 6_000
    assert ex[0].price == pytest.approx(0.845)  # FV 0.8425 rounded UP to the tick
    rest = [i for i in out if i.strategy == "unwind" and i.kind in ("quote", "take")]
    assert all(i.qty <= 3_000 for i in rest)  # the other 3,000 only
    # a NO lot: a bid at FV rounded DOWN
    ms = make_state(make_fv(0.1575), bids=[(0.10, 20_000)], asks=[(0.30, 50_000)], position=-4_000, avg_cost=0.83)
    ex = [i for i in unwind.generate(ms, cfg, live=False, exit_qty=4_000) if i.strategy == "unwind:exit"]
    assert ex[0].side == "bid" and ex[0].price == pytest.approx(0.155) and ex[0].qty == 4_000
    assert not [i for i in unwind.generate(ms, cfg, live=False, exit_qty=4_000) if i.kind == "take"]


def test_sniper_exit_kept_at_fv_repriced_when_fv_passes_it_and_cancelled_when_off(cfg):
    on(cfg)

    def st(order_px, qty, fv):
        o = make_order("X1", "ask", order_px, qty)
        meta = {"X1": QuoteMeta("X1", "ask", order_px, qty, fv, strategy="unwind:exit")}
        return make_state(make_fv(fv), bids=[(0.78, 50_000)], asks=[(0.90, 90_000)], position=5_000, avg_cost=0.8,
                          orders=[o], meta=meta)

    ex = lambda ms, q: [i for i in unwind.generate(ms, cfg, live=False, exit_qty=q) if i.strategy == "unwind:exit"]  # noqa: E731
    assert ex(st(0.845, 5_000, 0.845), 5_000) == []  # at FV: kept
    assert ex(st(0.85, 5_000, 0.845), 5_000) == []  # a tick better than FV: kept
    out = ex(st(0.845, 5_000, 0.855), 5_000)  # FV moved past it: re-priced at once
    assert len(out) == 1 and out[0].price == pytest.approx(0.855) and out[0].cancel_order_ids == ["X1"]
    out = ex(st(0.845, 5_000, 0.845), 3_000)  # fewer sniper shares than it offers: shrunk
    assert len(out) == 1 and out[0].qty == 3_000
    out = ex(st(0.845, 5_000, 0.845), 0.0)  # exits off (free cash back): cancelled
    assert len(out) == 1 and out[0].kind == "cancel" and out[0].cancel_order_ids == ["X1"]


def test_sniper_inventory_fifo_over_recorded_fills(cfg, tmp_path):
    eng = engine0(cfg, tmp_path)
    eng.executor = object()  # not paper: the live position reads
    eng.store.conn.executescript(
        "CREATE TABLE IF NOT EXISTS fill_edges (fill_id TEXT PRIMARY KEY, ts REAL, exchange_id TEXT, market_id TEXT, "
        "side TEXT, price REAL, qty REAL, fv REAL, edge REAL, rule TEXT)")
    rows = [("a", 1.0, "101", "1", "buy", 0.80, 1000, 0.82, 20, "catcher:wall-a: x"),
            ("b", 2.0, "101", "1", "buy", 0.81, 3000, 0.84, 90, "sniper: push: offers"),
            ("c", 3.0, "101", "1", "sell", 0.85, 1500, 0.84, 15, "unwind: cycle"),  # FIFO: the catch, then 500 sniper
            ("d", 4.0, "102", "2", "sell", 0.30, 2000, 0.25, 100, "sniper: push: bids")]  # a NO lot from the sniper
    eng.store.executemany("INSERT INTO fill_edges VALUES(?,?,?,?,?,?,?,?,?,?)", rows)
    eng._live_positions = {"101": (2500.0, 0.81), "102": (-2000.0, 0.70), "103": (700.0, 0.5)}
    inv = eng.sniper_inventory()
    assert inv["101"] == (pytest.approx(2500.0), pytest.approx(2500 * 0.81))
    assert inv["102"] == (pytest.approx(2000.0), pytest.approx(2000 * 0.70))  # cost of NO = 1 - 0.30
    assert "103" not in inv  # no record: unknown origin, not the sniper's
    eng._live_positions = {"101": (4000.0, 0.81)}  # more than the record: the extra 1,500 are older, unknown
    assert eng.sniper_inventory()["101"][0] == pytest.approx(2500.0)
    eng._live_positions = {"101": (1000.0, 0.81)}  # a reduction the record missed comes off the oldest lots first
    assert eng.sniper_inventory()["101"][0] == pytest.approx(1000.0)



def test_ri_r_ladder_from_011_to_the_last_sweeps_reach_weighted_deep(cfg):
    """21:2x decision 4: asks from 0.11 to where the last three RI R buy sweeps reached, 2/3 of the cash deeper."""
    on(cfg)
    spec = {"side": "ask", "min_price": 0.11, "cap_pct": 10.0, "levels": 6, "deep_share": 0.667}
    ms = make_state(make_fv(0.009), bids=[(0.005, 400_000)], asks=[(0.13, 385), (0.21, 19_055)], ex="1077")
    lad = catcher.always_ladder(ms, cfg, spec, reach=0.30)
    px = [lv.price for lv in lad]
    assert px == pytest.approx([0.11, 0.145, 0.175, 0.205, 0.255, 0.30])
    assert all(lv.kind == "wall" and lv.first and lv.side == "ask" and lv.tag.startswith("catcher:wall-") for lv in lad)
    assert sum(lv.weight for lv in lad) == pytest.approx(1.0)
    assert sum(lv.weight for lv in lad if lv.price >= 0.205 - 1e-9) == pytest.approx(0.667, abs=1e-3)
    # no sweep on record: a single level at the floor price
    assert [lv.price for lv in catcher.always_ladder(ms, cfg, spec, reach=None)] == pytest.approx([0.11])


def test_ri_r_ladder_is_funded_first_within_its_cap(cfg, tmp_path):
    on(cfg)
    cfg.catcher.wall_exchanges = ["1077", "1076"]
    cfg.catcher.always_fund = {"1077": {"side": "ask", "min_price": 0.11, "cap_pct": 10.0, "levels": 6,
                                        "deep_share": 0.667, "sweeps": 3, "min_sweep_shares": 50_000}}
    cfg.catcher.cap_resting_to_free_cash = True
    cfg.catcher.sniper_reserve_pct = 0.0
    cfg.catcher.max_new_per_loop = 100
    eng = engine0(cfg, tmp_path)
    eng._sweep_reach = lambda ex, side, spec, now: 0.30
    r = make_state(make_fv(0.009), bids=[(0.005, 400_000)], asks=[(0.13, 385), (0.21, 19_055)], mid="388", ex="1077")
    d = make_state(make_fv(0.99), bids=[(0.885, 11_640)], asks=[(0.995, 50_000)], mid="387", ex="1076")
    for m in (r, d):
        m.race_key = "RI-SEN"
    states = {"388": r, "387": d}
    out = eng._catchers(states, 100_000.0, False, 1_801_000_000.0, cash=6_000.0)  # little free cash
    lad = [i for i in out if i.kind == "quote" and i.strategy.startswith("catcher:wall-l")]
    others = [i for i in out if i.kind == "quote" and i.exchange_id == "1076"]
    used = sum(i.qty * (1 - i.price) for i in lad)
    assert lad and used == pytest.approx(6_000, rel=0.02)  # all the free cash went to the RI R ladder first
    assert not others  # the RI D wall waits for more cash
    assert eng._walls_full is False  # so the sniper stays off
    out = eng._catchers(states, 100_000.0, False, 1_801_000_000.0, cash=80_000.0)  # plenty
    lad = [i for i in out if i.kind == "quote" and i.strategy.startswith("catcher:wall-l")]
    assert sum(i.qty * (1 - i.price) for i in lad) == pytest.approx(10_000, rel=0.02)  # its 10% cap



# ---------------------------------------------------------------- overnight orders (10-01 ~22:40): A1, A2, A3
def _fe(eng):
    eng.store.conn.executescript(
        "CREATE TABLE IF NOT EXISTS fill_edges (fill_id TEXT PRIMARY KEY, ts REAL, exchange_id TEXT, market_id TEXT, "
        "side TEXT, price REAL, qty REAL, fv REAL, edge REAL, rule TEXT)")


def test_a3_resting_sells_never_exceed_shares_held(cfg, tmp_path):
    from sigcup.strategies.base import Intent

    eng = engine0(cfg, tmp_path)
    ex_o, ag_o = make_order("E1", "ask", 0.85, 1_000), make_order("G1", "ask", 0.86, 400)
    meta = {"E1": QuoteMeta("E1", "ask", 0.85, 1_000, 0.845, strategy="unwind:exit"),
            "G1": QuoteMeta("G1", "ask", 0.86, 400, 0.845, strategy="unwind:aged")}
    ms = make_state(make_fv(0.845), bids=[(0.83, 5_000)], asks=[(0.90, 9_000)], position=1_000, orders=[ex_o, ag_o],
                    meta=meta)
    out = eng.cap_resting_sells([], {ms.market_id: ms})
    assert [(i.kind, i.cancel_order_ids) for i in out] == [("cancel", ["G1"])]  # the least important goes
    # a new aged offer with no room is dropped; a release take gets the cancel it needs, right before it
    ms = make_state(make_fv(0.845), bids=[(0.83, 5_000)], asks=[(0.90, 9_000)], position=1_000, orders=[ex_o],
                    meta={"E1": meta["E1"]})
    newq = Intent("unwind:aged", ms.market_id, ms.exchange_id, kind="quote", side="ask", price=0.86, qty=300)
    take = Intent("unwind:release", ms.market_id, ms.exchange_id, kind="take", side="ask", price=0.83, qty=200)
    out = eng.cap_resting_sells([newq, take], {ms.market_id: ms})
    assert newq not in out and take in out and take.cancel_order_ids == ["E1"]
    # within the shares held: untouched
    q = Intent("unwind:aged", ms.market_id, ms.exchange_id, kind="quote", side="ask", price=0.86, qty=300,
               cancel_order_ids=["E1"])
    assert eng.cap_resting_sells([q], {ms.market_id: ms}) == [q] and q.qty == 300


def test_a1_release_smallest_giveaway_first_within_the_hourly_budget(cfg, tmp_path):
    cfg.unwind.release_free_cash_pct, cfg.unwind.release_max_below_fv_pts = 30.0, 2.0
    cfg.unwind.release_giveaway_budget = 700.0
    eng = engine0(cfg, tmp_path)
    _fe(eng)
    eng._swept_wall_short = 50_000.0  # four-day item 1: a wall in a recently swept market is unfunded
    a = make_state(make_fv(0.50), bids=[(0.49, 10_000), (0.47, 50_000)], asks=[(0.60, 1_000)], position=20_000,
                   mid="1", ex="101")
    b = make_state(make_fv(0.80), bids=[(0.795, 3_000), (0.75, 10_000)], asks=[(0.85, 1_000)], position=5_000,
                   mid="2", ex="102")
    now = 1_801_000_000.0
    out = eng.release({"1": a, "2": b}, 100_000.0, 5_000.0, now)
    assert {(i.exchange_id, i.side, i.qty, i.price) for i in out} == {("102", "ask", 3_000, 0.795), ("101", "ask", 10_000, 0.49)}
    assert all(i.strategy == "unwind:release" and i.kind == "take" for i in out)  # 0.47 and 0.75 are > 2 pts under FV
    # 650 already given away this hour by other closes: 50 left -> b's 3,000 (15) then 3,500 of a (35)
    eng._release_pending = []
    eng.store.execute("INSERT INTO fill_edges VALUES('x', ?, '9', '9', 'sell', 0.5, 65000, 0.51, -650, 'unwind: cycle')",
                      (now - 100,))
    out = eng.release({"1": a, "2": b}, 100_000.0, 5_000.0, now)
    assert {(i.exchange_id, i.qty) for i in out} == {("102", 3_000), ("101", 3_500)}
    eng._release_pending = []
    assert eng.release({"1": a, "2": b}, 100_000.0, 31_000.0, now) == []  # free cash >= 30%
    eng._swept_wall_short = 0.0
    assert eng.release({"1": a, "2": b}, 100_000.0, 5_000.0, now) == []  # no swept market's wall is unfunded


def test_seller_level_and_ri_r_bands(cfg):
    on(cfg)
    ms = make_state(make_fv(0.895), bids=[(0.88, 5_000)], asks=[(0.90, 5_000)], ex="1049")
    lv = catcher.seller_level(ms, cfg, [0.80, 0.835, 0.80, 0.805, 0.815], rank=(1, 0.0))
    assert lv.side == "bid" and lv.price == pytest.approx(0.805) and lv.kind == "wall" and lv.first
    assert catcher.seller_level(ms, cfg, [0.86]) is None  # no sweep reached 5 pts under FV
    near = make_state(make_fv(0.97), bids=[(0.96, 5_000)], asks=[(0.975, 5_000)])
    assert catcher.seller_level(near, cfg, [0.915, 0.915]) is None  # near-certain: only <= 0.90, never reached
    assert catcher.seller_level(near, cfg, [0.89, 0.895]).price == pytest.approx(0.89)
    spec = {"side": "ask", "groups": [[0.15, 0.21, 4], [0.22, 0.30, 3]], "cap_pct": 10.0}
    r = make_state(make_fv(0.009), bids=[(0.005, 400_000)], asks=[(0.13, 385)], ex="1077")
    lad = sorted(catcher.always_ladder(r, cfg, spec, reach=None), key=lambda v: v.rank)
    assert [v.price for v in lad] == pytest.approx([0.21, 0.19, 0.17, 0.15, 0.30, 0.26, 0.22])
    assert all(v.first and v.kind == "wall" and v.weight == pytest.approx(1 / 7) for v in lad)


def test_overnight_funding_order_ri_bands_then_named_seller_then_the_rest(cfg, tmp_path):
    on(cfg)
    cfg.catcher.wall_exchanges = ["1077", "1049", "1066"]
    cfg.catcher.always_fund = {"1077": {"side": "ask", "groups": [[0.15, 0.21, 4], [0.22, 0.30, 3]], "cap_pct": 10.0}}
    cfg.catcher.seller_follow = {"size": 60_000, "named": ["1049"], "cap_pct": 10.0, "min_count": 2, "hours": 3.0}
    cfg.catcher.cap_resting_to_free_cash, cfg.catcher.sniper_reserve_pct, cfg.catcher.max_new_per_loop = True, 0.0, 100
    eng = engine0(cfg, tmp_path)
    now = 1_801_000_000.0
    eng._sweep_reach = lambda *a: None
    eng.seller_sweeps = lambda t: {"1049": [(t - 600, 0.80), (t - 300, 0.805), (t - 100, 0.81)]}
    r = make_state(make_fv(0.009), bids=[(0.005, 400_000)], asks=[(0.13, 385)], mid="388", ex="1077")
    m = make_state(make_fv(0.895), bids=[(0.88, 20_000)], asks=[(0.90, 20_000)], mid="390", ex="1049")
    k = make_state(make_fv(0.685), bids=[(0.61, 20_000)], asks=[(0.75, 20_000)], mid="391", ex="1066")
    for x, race in ((r, "RI"), (m, "MN"), (k, "AK")):
        x.race_key = race
    states = {"388": r, "390": m, "391": k}
    q = lambda out: {i.strategy: i for i in out if i.kind == "quote"}  # noqa: E731
    out = q(eng._catchers(states, 100_000.0, False, now, cash=1_500.0))
    assert "catcher:wall-la0.210" in out and out["catcher:wall-la0.210"].qty * 0.79 == pytest.approx(10_000 / 7, rel=0.01)
    assert not [s for s in out if s.startswith("catcher:wall-sb") or s.startswith("catcher:wall-a")]
    assert eng._walls_full is False and eng._wall_cash_short > 0
    out = q(eng._catchers(states, 100_000.0, False, now, cash=12_000.0))
    ri = sum(i.qty * (1 - i.price) for s, i in out.items() if s.startswith("catcher:wall-la"))
    assert ri == pytest.approx(10_000, rel=0.02)
    assert out["catcher:wall-sb0.805"].qty * 0.805 == pytest.approx(2_000, rel=0.03)  # the named seller wall next
    assert not [s for s, i in out.items() if i.exchange_id == "1066"]  # the rest waits



def test_sniper_inventory_starts_from_the_positions_held_when_the_record_began(cfg, tmp_path):
    """23:1x fix: a close of shares bought before the fill record must not become a phantom short."""
    eng = engine0(cfg, tmp_path)
    eng.executor = object()
    _fe(eng)
    eng.store.execute("INSERT INTO t_positions(ts, exchange_id, market_id, quantity, avg_cost) VALUES(0.5, '101', '1', 5000, 0.8)")
    rows = [("a", 1.0, "101", "1", "sell", 0.79, 5000, 0.80, -50, "unwind: offload"),  # the old 5,000 sold
            ("b", 2.0, "101", "1", "buy", 0.81, 3000, 0.84, 90, "sniper: push: offers")]
    eng.store.executemany("INSERT INTO fill_edges VALUES(?,?,?,?,?,?,?,?,?,?)", rows)
    eng._live_positions = {"101": (3000.0, 0.81)}
    assert eng.sniper_inventory()["101"][0] == pytest.approx(3000.0)  # without the seed the sell was a phantom short



# ---------------------------------------------------------------- four-day orders (10-02 ~11:00): items 1-6, 6a-6d
def _fourday(cfg):
    on(cfg)
    c = cfg.catcher
    c.fade_fv_lo, c.fade_fv_hi, c.fade_min_pts, c.fade_cap_pct, c.fade_class_cap_pct = 0.03, 0.97, 12.0, 10.0, 40.0
    c.cheap_fv, c.cheap_min_reach_pts, c.cheap_top_pts, c.cheap_levels = 0.10, 10.0, 1.0, 3
    c.cheap_market_pct, c.cheap_total_pct = 1.0, 5.0
    cfg.unwind.buyback_fv_lo, cfg.unwind.buyback_fv_hi, cfg.unwind.buyback_max_pts = 0.03, 0.97, 2.0
    return cfg


def test_fit_target_places_the_wall_and_keeps_the_6a_limits(cfg):
    _fourday(cfg)
    ms = make_state(make_fv(0.50), bids=[(0.48, 5_000)], asks=[(0.52, 5_000)])
    px, why, epch = catcher.fit_target(ms, cfg, "bid", {"pts": 9.0, "p": 0.4, "n": 6, "thin": False}, 5.0)
    assert px == pytest.approx(0.41) and "fit 9" in why and epch == pytest.approx(0.09 * 0.4 / 0.41, rel=1e-3)
    assert catcher.fit_target(ms, cfg, "bid", {"pts": 9.0, "p": 0.4, "n": 2, "thin": True}, 5.0)[0] == pytest.approx(0.45)
    hi = make_state(make_fv(0.93), bids=[(0.92, 5_000)], asks=[(0.94, 5_000)])
    assert catcher.fit_target(hi, cfg, "bid", None, 5.0)[0] == pytest.approx(0.88)  # under 0.90: fine
    top = make_state(make_fv(0.97), bids=[(0.96, 5_000)], asks=[(0.975, 5_000)])
    assert catcher.fit_target(top, cfg, "bid", None, 5.0)[0] == pytest.approx(0.90)  # 6a: never pays above 0.90
    low = make_state(make_fv(0.02), bids=[(0.01, 5_000)], asks=[(0.03, 5_000)])
    assert catcher.fit_target(low, cfg, "ask", None, 5.0)[0] == pytest.approx(0.10)  # sells YES at >= 0.10 (NO <= 0.90)
    assert catcher.fit_target(low, cfg, "bid", None, 5.0) is None  # no room under FV on the grid


def test_fade_and_cheap_bids_in_a_long_shot(cfg):
    _fourday(cfg)
    ms = make_state(make_fv(0.009), bids=[(0.005, 400_000)], asks=[(0.13, 385)], ex="1077")
    fit = {"ask": {"pts": 18.0, "p": 0.44, "n": 10, "thin": False, "max_reach": 93.5, "fade_pts": 18.0,
                   "fade_p": 0.44, "fade_n": 10, "fade_thin": False}}
    fl = catcher.fade_level(ms, cfg, fit)
    assert fl.side == "ask" and fl.fade and fl.price == pytest.approx(0.19) and fl.tag.startswith("catcher:wall-f")
    cb = catcher.cheap_bids(ms, cfg, fit)
    assert [lv.price for lv in cb] == pytest.approx([0.015, 0.01, 0.005])  # FV + 0.01 or lower
    assert [round(lv.weight, 3) for lv in cb] == [0.167, 0.333, 0.5]  # the largest size at the lowest price
    assert all(lv.rank[0] == -1 and lv.first for lv in cb)  # 6d: funded first
    assert catcher.fade_level(make_state(make_fv(0.5), bids=[(0.49, 1)], asks=[(0.51, 1)]), cfg, fit) is None
    assert catcher.cheap_bids(ms, cfg, {"ask": {"max_reach": 8.0}}) == []  # no sweep pushed it 10+ pts


def test_buyback_at_fv_plus_two_and_the_covered_ladder(cfg):
    _fourday(cfg)
    short = make_state(make_fv(0.009), bids=[(0.005, 400_000)], asks=[(0.13, 385)], position=-7_192, avg_cost=0.82)
    out = unwind.generate(short, cfg, live=False)
    bb = [i for i in out if i.strategy == "unwind:buyback"]
    assert len(bb) == 1 and bb[0].side == "bid" and bb[0].qty == 7_192 and bb[0].price == pytest.approx(0.025)
    longf = make_state(make_fv(0.98), bids=[(0.85, 5_000)], asks=[(0.985, 5_000)], position=5_000, avg_cost=0.86)
    bb = [i for i in unwind.generate(longf, cfg, live=False) if i.strategy == "unwind:buyback"]
    assert bb[0].side == "ask" and bb[0].price == pytest.approx(0.96)
    stock = make_state(make_fv(0.009), bids=[(0.005, 400_000)], asks=[(0.13, 385)], position=10_000, avg_cost=0.01)
    out = unwind.generate(stock, cfg, live=False, cheap={"pts": 18.0, "max_reach": 93.5})
    lad = [i for i in out if i.strategy == "unwind:cheap"]
    assert sum(i.qty for i in lad) == 10_000 and all(i.side == "ask" and i.price > 0.13 for i in lad)
    assert [i.qty for i in sorted(lad, key=lambda i: i.price)] == [5_000, 3_000, 2_000]


def test_fourday_sizing_cheap_first_fades_capped_a3_counts_closes_only(cfg, tmp_path):
    from sigcup.strategies.base import Intent

    _fourday(cfg)
    c = cfg.catcher
    c.wall_exchanges = []
    c.cap_resting_to_free_cash, c.sniper_reserve_pct, c.max_new_per_loop = True, 0.0, 100
    eng = engine0(cfg, tmp_path)
    _fe(eng)  # the fill record exists (without it the giveaway budget counts as spent: no bid above FV)
    eng.wall_fit = lambda: {"1077": {"ask": {"pts": 18.0, "p": 0.44, "n": 10, "thin": False, "max_reach": 93.5,
                                             "fade_pts": 18.0, "fade_p": 0.44, "fade_n": 10, "fade_thin": False}}}
    eng.recent_sweeps = lambda now: ({"1077"}, set())
    ms = make_state(make_fv(0.009), bids=[(0.005, 400_000)], asks=[(0.13, 385)], mid="388", ex="1077")
    ms.race_key = "RI"
    out = eng._catchers({"388": ms}, 100_000.0, False, 1_801_000_000.0, cash=50_000.0)
    q = {i.strategy: i for i in out if i.kind == "quote"}
    cheap = sum(i.qty * i.price for s, i in q.items() if s.startswith("catcher:wall-cb"))
    assert cheap == pytest.approx(1_000, rel=0.02)  # 1% of bankroll in this market
    fade = q["catcher:wall-fa0.190"]
    assert fade.qty * (1 - 0.19) == pytest.approx(10_000, rel=0.02)  # 10% of bankroll per market
    out = eng._catchers({"388": ms}, 100_000.0, False, 1_801_000_000.0, cash=600.0)  # little cash: 6b first
    q = {i.strategy: i for i in out if i.kind == "quote"}
    assert [s for s in q if s.startswith("catcher:wall-cb")] and "catcher:wall-fa0.190" not in q
    assert eng._swept_wall_short > 0  # the fade in a swept market is unfunded: A1 may release
    # A3 counts the closes only: a wall offer on the closing side is left alone
    held = make_state(make_fv(0.50), bids=[(0.49, 5_000)], asks=[(0.51, 5_000)], position=1_000,
                      orders=[make_order("W1", "ask", 0.60, 5_000), make_order("X1", "ask", 0.50, 1_000)],
                      meta={"W1": QuoteMeta("W1", "ask", 0.60, 5_000, 0.5, strategy="catcher:wall-a"),
                            "X1": QuoteMeta("X1", "ask", 0.50, 1_000, 0.5, strategy="unwind:exit")})
    assert eng.cap_resting_sells([], {held.market_id: held}) == []
    newq = Intent("unwind:aged", held.market_id, held.exchange_id, kind="quote", side="ask", price=0.52, qty=300)
    assert newq not in eng.cap_resting_sells([newq], {held.market_id: held})  # the exit already covers all 1,000



def test_item18_rests_up_to_twice_free_cash_each_order_fundable_and_falls_back(cfg, tmp_path):
    on(cfg)
    c = cfg.catcher
    c.wall_exchanges = ["1", "2", "3"]
    c.cap_resting_to_free_cash, c.sniper_reserve_pct, c.max_new_per_loop = True, 0.0, 100
    c.race_cash_cap_pct = c.race_cash_cap_certain_pct = c.two_way_cash_cap_pct = 100.0
    c.resting_cash_multiple, c.funding_fail_max_per_hour = 2.0, 2
    eng = engine0(cfg, tmp_path)
    states = {}
    for k in ("1", "2", "3"):
        m = make_state(make_fv(0.50), bids=[(0.30, 50_000)], asks=[(0.70, 50_000)], mid=k, ex=k)
        m.race_key = f"r{k}"
        states[k] = m
    now = 1_801_000_000.0

    def risk(out):
        return sum(i.qty * (i.price if i.side == "bid" else 1 - i.price) for i in out if i.kind == "quote")

    out = eng._catchers(states, 100_000.0, False, now, cash=10_000.0)
    assert 10_000 < risk(out) <= 20_000 + 1  # up to 2x free cash in all ...
    assert all(i.qty * (i.price if i.side == "bid" else 1 - i.price) <= 10_000 + 1 for i in out if i.kind == "quote")
    for n in range(3):  # three funding rejections in the last hour: back to 1x
        eng.store.execute("INSERT INTO intents(intent_id, ts, strategy, kind, status, result) VALUES(?,?,?,?,?,?)",
                          (f"x{n}", now - 60, "catcher:wall-b", "quote", "rejected", '{"error": "Insufficient available funds"}'))
    out = eng._catchers(states, 100_000.0, False, now, cash=10_000.0)
    assert risk(out) <= 10_000 + 1
    assert eng.store.one("SELECT COUNT(*) n FROM events_log WHERE msg LIKE 'item 18:%'")["n"] == 1



# ---------------------------------------------------------------- orders after R1-R4 (10-02 ~11:50): items 1-2
def test_reach_exit_where_opposite_sweeps_reach_if_it_locks_three_cents(cfg):
    _fourday(cfg)
    cfg.unwind.reach_min_lock = 0.03
    fit = {"ask": {"pts": 9.0, "p": 0.3, "n": 5, "thin": False}, "bid": {"pts": 6.0, "p": 0.2, "n": 4, "thin": False}}
    ms = make_state(make_fv(0.845), bids=[(0.83, 5_000)], asks=[(0.86, 5_000)], position=5_000, avg_cost=0.80)
    out = unwind.generate(ms, cfg, live=False, reach_fit=fit)
    r = [i for i in out if i.strategy == "unwind:reach"]
    assert len(r) == 1 and r[0].side == "ask" and r[0].price == pytest.approx(0.935) and r[0].qty == 5_000
    # entry too close to where the sweeps reach: no level locks 0.03 -> the current exit stays
    ms2 = make_state(make_fv(0.845), bids=[(0.83, 5_000)], asks=[(0.86, 5_000)], position=5_000, avg_cost=0.92)
    assert not [i for i in unwind.generate(ms2, cfg, live=False, reach_fit=fit) if i.strategy == "unwind:reach"]
    # a fade's short where dumps cannot reach 5 pts under FV (FV 0.009): no level -> the 6c buy-back stays
    short = make_state(make_fv(0.009), bids=[(0.005, 400_000)], asks=[(0.13, 385)], position=-7_192, avg_cost=0.82)
    thin = {"bid": {"pts": 5.0, "p": 0.0, "n": 0, "thin": True}}
    out = unwind.generate(short, cfg, live=False, reach_fit=thin)
    assert [i.strategy for i in out if i.kind == "quote"] == ["unwind:buyback"]


def test_breaker_skips_locked_closes_and_cheap_stock(cfg, tmp_path):
    cfg.unwind.reach_min_lock = 0.03
    cfg.risk.edge_breaker, cfg.risk.edge_window_s, cfg.risk.edge_check_s = -1500.0, 3600.0, 0.0
    eng = engine0(cfg, tmp_path)
    _fe(eng)
    eng.store.conn.execute("ALTER TABLE fill_edges ADD COLUMN locked REAL")

    class FakeClient:
        def fills(self, **kw):
            return []

    class LiveLike:  # not paper
        mode = "live"

    eng.client = FakeClient()
    eng.executor = LiveLike()
    now = 1_801_000_000.0
    rows = [("a", now - 60, "1", "1", "sell", 0.80, 100_000, 0.82, -2_000, "unwind:reach: x", 0.05),  # locked 5 pts
            ("b", now - 60, "2", "2", "buy", 0.02, 100_000, 0.005, -1_500, "catcher:wall-cb0.020: x", None),  # 6b stock
            ("c", now - 60, "3", "3", "sell", 0.50, 10_000, 0.55, -500, "unwind: cycle", 0.01)]  # counts
    eng.store.executemany("INSERT INTO fill_edges VALUES(?,?,?,?,?,?,?,?,?,?,?)", rows)
    assert eng.edge_breaker(now) == ""  # only -500 counts
    eng._edge_checked = 0.0
    eng.store.execute("UPDATE fill_edges SET locked=0.01 WHERE fill_id='a'")  # locked under 3 cents: it counts
    assert eng.edge_breaker(now).startswith("execution-edge breaker")



def test_tape_coverage_holds_decisions_at_the_last_good_tape(tmp_path):
    """Item 9 (feed outage): fresh hours of tape, and the time windowed decisions are held at."""
    from sigcup.cli import TAPE_DDL
    from sigcup.tape import coverage

    store = Store.open(str(tmp_path / "t.db"), process="engine")
    store.conn.executescript(TAPE_DDL)
    now = 1_801_000_000.0
    rows = [("1", f"a{k}", now - 10 * 3600 + k * 300, 0.5, 100, "buy", "1") for k in range(84)]  # -10h .. -3h
    store.executemany("INSERT INTO t_trades(exchange_id,trade_id,ts,price,size,side,market_id) VALUES(?,?,?,?,?,?,?)", rows)
    fresh, eff, newest = coverage(store, now)
    assert fresh == 0.0 and eff == pytest.approx(newest) and newest == pytest.approx(now - 10 * 3600 + 83 * 300)
    rows = [("1", f"b{k}", now - 2 * 3600 + k * 300, 0.5, 100, "buy", "1") for k in range(24)]  # back for 2 h
    store.executemany("INSERT INTO t_trades(exchange_id,trade_id,ts,price,size,side,market_id) VALUES(?,?,?,?,?,?,?)", rows)
    fresh, eff, newest = coverage(store, now)
    assert 1.5 < fresh < 2.5 and eff == pytest.approx(now - 10 * 3600 + 83 * 300)  # held before the gap



# ---------------------------------------------------------------- orders after R1-R4 (10-02): item 3, cheap-side stock
def _item3(cfg):
    _fourday(cfg)
    c = cfg.catcher
    c.cheap_flow, c.cheap_min_spread, c.cheap_min_lock = True, 0.03, 0.03
    c.cheap_total_pct, c.cheap_market_pct = 10.0, 3.0
    c.cheap_total_pct_hi, c.cheap_market_pct_hi, c.cheap_raise_realized = 20.0, 5.0, 3000.0
    c.cheap_old_h, c.cheap_old_frac = 12.0, 0.5
    return cfg


def test_item3_one_order_where_the_cheap_sides_sellers_reach(cfg):
    _item3(cfg)
    ms = make_state(make_fv(0.026), bids=[(0.02, 5_000)], asks=[(0.06, 5_000)], ex="1016")
    lv = catcher.cheap_open(ms, cfg, (0.045, 0.115, 10, 4))
    assert len(lv) == 1 and lv[0].side == "bid" and lv[0].price == pytest.approx(0.045)  # above FV: no FV condition
    assert lv[0].tag == "catcher:wall-cb0.045" and lv[0].rank == (-1, pytest.approx(-4 * 0.07 / 0.045))
    assert catcher.cheap_open(ms, cfg, (0.045, 0.07, 10, 4)) == []  # 0.025 apart: under 0.03
    assert catcher.cheap_open(ms, cfg, None) == []  # not swept both ways
    low = make_state(make_fv(0.026), bids=[(0.02, 5_000)], asks=[(0.04, 5_000)], ex="1016")
    assert catcher.cheap_open(low, cfg, (0.045, 0.115, 10, 4))[0].price == pytest.approx(0.035)  # never crosses
    hi = make_state(make_fv(0.97), bids=[(0.95, 5_000)], asks=[(0.98, 5_000)], ex="1015")
    lv = catcher.cheap_open(hi, cfg, (0.82, 0.955, 6, 1))
    assert lv[0].side == "ask" and lv[0].price == pytest.approx(0.955) and lv[0].tag == "catcher:wall-ca0.955"


def test_item3_stock_closes_at_the_reach_never_under_cost_plus_three(cfg):
    _item3(cfg)
    stock = make_state(make_fv(0.026), bids=[(0.02, 5_000)], asks=[(0.06, 5_000)], position=10_000, avg_cost=0.045)
    info = {"flow": (0.045, 0.115, 10, 4), "fit": None}
    ex = [i for i in unwind.generate(stock, cfg, live=False, cheap=info) if i.kind == "quote"]
    assert [(i.strategy, i.side, i.price, i.qty) for i in ex] == [("unwind:cheap", "ask", pytest.approx(0.115), 10_000)]
    dear = make_state(make_fv(0.026), bids=[(0.02, 5_000)], asks=[(0.06, 5_000)], position=10_000, avg_cost=0.10)
    assert [i.price for i in unwind.generate(dear, cfg, live=False, cheap=info) if i.kind == "quote"] == [pytest.approx(0.13)]
    no = make_state(make_fv(0.97), bids=[(0.95, 5_000)], asks=[(0.98, 5_000)], position=-5_000, avg_cost=0.04)
    info_no = {"flow": (0.82, 0.955, 6, 1), "fit": None}
    q = [i for i in unwind.generate(no, cfg, live=False, cheap=info_no) if i.kind == "quote"]
    assert [(i.side, i.price, i.qty) for i in q] == [("bid", pytest.approx(0.82), 5_000)]
    no_dear = make_state(make_fv(0.97), bids=[(0.75, 5_000)], asks=[(0.98, 5_000)], position=-5_000, avg_cost=0.20)
    assert [i.price for i in unwind.generate(no_dear, cfg, live=False, cheap=info_no) if i.kind == "quote"] == [pytest.approx(0.77)]
    # not swept both ways lately: the fit's distance, still never under cost + 0.03; a resting close at the right
    # price and size stays
    nf = unwind.generate(stock, cfg, live=False, cheap={"flow": None, "fit": {"pts": 18.0}})
    assert [i.price for i in nf if i.kind == "quote"] == [pytest.approx(0.21)]
    rest = make_state(make_fv(0.026), bids=[(0.02, 5_000)], asks=[(0.06, 5_000)], position=10_000, avg_cost=0.045,
                      orders=[make_order("C1", "ask", 0.115, 10_000)],
                      meta={"C1": QuoteMeta("C1", "ask", 0.115, 10_000, 0.026, strategy="unwind:cheap")})
    assert unwind.generate(rest, cfg, live=False, cheap=info) == []


def _item3_engine(cfg, tmp_path, reach):
    c = cfg.catcher
    c.wall_exchanges = []
    c.cap_resting_to_free_cash, c.sniper_reserve_pct, c.max_new_per_loop = True, 0.0, 100
    eng = engine0(cfg, tmp_path)
    _fe(eng)
    eng.store.conn.execute("ALTER TABLE fill_edges ADD COLUMN locked REAL")
    eng.wall_fit = lambda: {}
    eng.recent_sweeps = lambda now: (set(), set())
    eng.cheap_reach = lambda ms, now: reach.get(ms.exchange_id)
    return eng


def test_item3_cost_caps_best_first_raise_and_old_lot_stop(cfg, tmp_path):
    _item3(cfg)
    now = 1_801_000_000.0
    reach = {"A": (0.045, 0.115, 10, 9), "B": (0.045, 0.105, 10, 9), "C": (0.045, 0.095, 10, 9), "D": (0.045, 0.085, 10, 9)}
    eng = _item3_engine(cfg, tmp_path, reach)
    states = {}
    for k, ex in enumerate("ABCD"):
        ms = make_state(make_fv(0.026), bids=[(0.02, 5_000)], asks=[(0.06, 5_000)], mid=f"m{ex}", ex=ex)
        ms.race_key = f"r{k}"
        states[ms.market_id] = ms

    def cheap(out):
        return {i.exchange_id: round(i.qty * i.price) for i in out if i.kind == "quote" and i.strategy.startswith("catcher:wall-cb")}

    out = eng._catchers(states, 100_000.0, False, now, cash=50_000.0)
    assert cheap(out) == {"A": pytest.approx(3_000, abs=1), "B": pytest.approx(3_000, abs=1),
                          "C": pytest.approx(3_000, abs=1), "D": pytest.approx(1_000, abs=1)}  # 3% each, 10% in all
    states["mA"].position, states["mA"].avg_cost = 40_000, 0.045  # 1,800 of A's 3,000 is stock already
    out = eng._catchers(states, 100_000.0, False, now, cash=50_000.0)
    assert cheap(out) == {"A": pytest.approx(1_200, abs=1), "B": pytest.approx(3_000, abs=1),
                          "C": pytest.approx(3_000, abs=1), "D": pytest.approx(1_000, abs=1)}  # 10,000 - 1,800 left
    assert eng._cheap_cap["inventory_cost"] == pytest.approx(1_800) and eng._cheap_cap["total_pct"] == 10.0
    # add-on item 3: closed round trips realizing 3,000 no longer raise the caps
    eng.store.execute("INSERT INTO fill_edges(fill_id,ts,exchange_id,market_id,side,price,qty,fv,edge,rule,locked) "
                      "VALUES('f1',?,'A','mA','sell',0.115,60000,0.026,0,'unwind:cheap: x',0.05)", (now - 60,))
    out = eng._catchers(states, 100_000.0, False, now, cash=50_000.0)
    assert not eng._cheap_cap["raised"] and eng._cheap_cap["total_pct"] == 10.0 and eng._cheap_cap["realized"] == 3_000
    assert cheap(out) == {"A": pytest.approx(1_200, abs=1), "B": pytest.approx(3_000, abs=1),
                          "C": pytest.approx(3_000, abs=1), "D": pytest.approx(1_000, abs=1)}
    # the owner's SIGCUP_CHEAP_CAP_PCT (synced into kv): 5% in all; 0 = no new cheap-side bids; junk = the default
    def env(v):
        eng.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('env:SIGCUP_CHEAP_CAP_PCT', ?, ?)",
                          (v, now))
    env("5")
    out = eng._catchers(states, 100_000.0, False, now, cash=50_000.0)
    assert eng._cheap_cap["source"] == "env" and eng._cheap_cap["total_pct"] == 5.0
    assert cheap(out) == {"A": pytest.approx(1_200, abs=1), "B": pytest.approx(2_000, abs=1)}  # 5,000 - 1,800 held
    env("0")
    assert not cheap(eng._catchers(states, 100_000.0, False, now, cash=50_000.0))
    env("ten")
    eng._catchers(states, 100_000.0, False, now, cash=50_000.0)
    assert eng._cheap_cap["source"] == "config" and eng._cheap_cap["total_pct"] == 10.0
    eng.store.execute("DELETE FROM kv WHERE key='env:SIGCUP_CHEAP_CAP_PCT'")
    # lots older than 12 h holding more than half the cap: no new cheap-side bids anywhere
    e = make_state(make_fv(0.026), bids=[(0.02, 5_000)], asks=[(0.06, 5_000)], position=250_000, avg_cost=0.045,
                   mid="mE", ex="E")
    e.race_key = "rE"
    states["mE"] = e
    eng._lots = {"E": [[250_000, now - 13 * 3600]], "A": [[40_000, now - 3600]]}
    out = eng._catchers(states, 100_000.0, False, now, cash=50_000.0)
    assert eng._cheap_cap["old_half_cap_stop"] and eng._cheap_cap["old_cost"] == pytest.approx(11_250)
    assert not cheap(out)


def test_item3_never_cross_our_own_orders(cfg, tmp_path):
    from sigcup.strategies.base import Intent

    eng = engine0(cfg, tmp_path)
    ms = make_state(make_fv(0.03), bids=[(0.02, 5_000)], asks=[(0.06, 5_000)], ex="9",
                    orders=[make_order("A1", "ask", 0.04, 1_000, ex="9")])
    st = {ms.market_id: ms}
    cross = Intent("catcher:wall-cb0.045", ms.market_id, "9", kind="quote", side="bid", price=0.045, qty=1_000,
                   cancel_order_ids=["B0"])
    fine = Intent("catcher:wall-cb0.035", ms.market_id, "9", kind="quote", side="bid", price=0.035, qty=1_000)
    out = eng.no_self_cross([cross, fine], st)
    assert fine in out and cross not in out
    assert [i.cancel_order_ids for i in out if i.kind == "cancel"] == [["B0"]]  # what it replaced still goes
    # inside one loop: a take that would meet a quote placed before it (priority order) waits
    bare = make_state(make_fv(0.50), bids=[(0.45, 5_000)], asks=[(0.55, 5_000)], ex="8", mid="2")
    q = Intent("unwind:reach", "2", "8", kind="quote", side="ask", price=0.52, qty=100, priority=1)
    t = Intent("taker:swept", "2", "8", kind="take", side="bid", price=0.55, qty=100, priority=5)
    assert eng.no_self_cross([q, t], {"2": bare}) == [q]
    # a pair: one leg would cross -> every leg waits
    l1 = Intent("pairs", ms.market_id, "9", kind="pair", side="bid", price=0.05, qty=10, group_id="g")
    l2 = Intent("pairs", "2", "8", kind="pair", side="bid", price=0.40, qty=10, group_id="g")
    assert eng.no_self_cross([l1, l2], {**st, "2": bare}) == []


def test_item3_reach_from_the_tape(cfg, tmp_path):
    _item3(cfg)
    cfg.catcher.sweep_min_shares, cfg.catcher.cheap_hours, cfg.catcher.tape_fresh_min_h = 20_000.0, 24.0, 0.0
    eng = engine0(cfg, tmp_path)
    con = eng.store.conn
    con.execute("CREATE TABLE IF NOT EXISTS t_trades (exchange_id TEXT, trade_id TEXT, ts REAL, price REAL, size INTEGER, "
                "side TEXT, market_id TEXT, PRIMARY KEY (exchange_id, trade_id))")
    now = 1_801_000_000.0
    con.execute("INSERT INTO t_markets(market_id, exchange_id, title) VALUES('m1', '1016', 'x')")
    con.execute("INSERT INTO fv_log(ts, market_id, fv) VALUES(?, 'm1', 0.026)", (now - 30 * 3600,))
    rows, n = [], 0
    for k, (path, sizes) in enumerate([((0.05, 0.09, 0.12), (10_000, 10_000, 5_000)),
                                       ((0.05, 0.08, 0.11), (10_000, 10_000, 5_000)),
                                       ((0.06, 0.10, 0.13), (10_000, 10_000, 5_000)),
                                       ((0.06, 0.045), (15_000, 10_000)),
                                       ((0.07, 0.05), (15_000, 10_000)),
                                       ((0.08, 0.02), (1_000, 1_000))]):  # the last is too small to count
        t0 = now - (k + 1) * 3600
        for j, (px, sz) in enumerate(zip(path, sizes)):
            n += 1
            rows.append(("1016", f"t{n}", t0 + j, px, sz, None, "m1"))
    con.executemany("INSERT INTO t_trades VALUES(?,?,?,?,?,?,?)", rows)
    ms = make_state(make_fv(0.026), bids=[(0.02, 5_000)], asks=[(0.06, 5_000)], mid="m1", ex="1016")
    # buy sweeps reached +9.4, +8.4, +10.4 pts (median 9.4); dumps stopped 1.9 and 2.4 pts ABOVE FV (median 2.15)
    assert eng.cheap_reach(ms, now) == (pytest.approx(0.045), pytest.approx(0.12), 2, 3)
    assert eng.two_way_swept(now) == {"1016"}



# ---------------------------------------------------------------- orders after R1-R4 (10-02): item 4, swept takes
FIT8 = {"S": {"ask": {"pts": 8.0, "p": 0.3, "n": 5, "thin": False}, "bid": {"pts": 8.0, "p": 0.3, "n": 5, "thin": False}}}


def _item4(cfg, tmp_path, fit=FIT8, two=("S",), reach=None):
    _item3(cfg)
    cfg.catcher.swept_take_pts, cfg.catcher.swept_take_min_lock = 5.0, 0.03
    eng = engine0(cfg, tmp_path)
    eng.two_way_swept = lambda now: set(two)
    eng.wall_fit = lambda: fit
    eng.cheap_reach = lambda ms, now: reach
    eng._race_room = {"r": 100_000.0}
    return eng


def _swept(f=0.50, bids=((0.40, 1_000),), asks=((0.44, 3_000), (0.46, 2_000)), position=0.0, ts=None):
    ms = make_state(make_fv(f), bids=list(bids), asks=list(asks), mid="mS", ex="S", position=position)
    ms.race_key = "r"
    if ts is not None:
        ms.book.ts = ts
    return ms


def test_item4_takes_five_points_better_than_fv_when_an_exit_locks_three(cfg, tmp_path):
    import time as _t

    now = _t.time()
    eng = _item4(cfg, tmp_path)
    take = [(i.strategy, i.kind, i.side, i.price, i.qty) for i in eng.swept_takes({"mS": _swept()}, 50_000.0, now)]
    assert take == [("taker:swept", "take", "bid", pytest.approx(0.44), 3_000)]  # 0.46 is only 4 pts better
    sell = eng.swept_takes({"mS": _swept(bids=[(0.56, 1_000)], asks=[(0.60, 1_000)])}, 50_000.0, now)
    assert [(i.side, i.price, i.qty) for i in sell] == [("ask", pytest.approx(0.56), 1_000)]  # exit 0.42: locks 14
    eng._race_room = {"r": 600.0}  # the race cap less its positions bounds the new exposure
    assert [i.qty for i in eng.swept_takes({"mS": _swept()}, 50_000.0, now)] == [1_363]
    eng._race_room = {"r": 100_000.0}
    assert [i.qty for i in eng.swept_takes({"mS": _swept()}, 300.0, now)] == [681]  # one order within free cash
    eng._race_room = {"r": 0.0}  # closing a NO position needs neither
    assert [i.qty for i in eng.swept_takes({"mS": _swept(position=-2_000)}, 0.0, now)] == [2_000]
    eng._race_room = {"r": 100_000.0}
    assert eng.swept_takes({"mS": _swept(ts=now - 300)}, 50_000.0, now) == []  # an old book: no take
    assert _item4(cfg, tmp_path, two=()).swept_takes({"mS": _swept()}, 50_000.0, now) == []  # not swept both ways
    nofit = {"S": {"ask": {"pts": 8.0, "p": 0.0, "n": 0, "thin": True}}}
    assert _item4(cfg, tmp_path, fit=nofit).swept_takes({"mS": _swept()}, 50_000.0, now) == []  # no exit level
    # cheap-side stock exits at item 3's reach: it must lock 0.03 over the entry
    cheap = _swept(f=0.09, bids=[(0.02, 1_000)], asks=[(0.04, 5_000)])
    assert _item4(cfg, tmp_path, reach=(0.03, 0.06, 4, 4)).swept_takes({"mS": cheap}, 50_000.0, now) == []
    got = _item4(cfg, tmp_path, reach=(0.03, 0.08, 4, 4)).swept_takes({"mS": cheap}, 50_000.0, now)
    assert [(i.side, i.price, i.qty) for i in got] == [("bid", pytest.approx(0.04), 5_000)]
    # allocate leaves them as sized (the platform checks each order alone against free cash)
    t = eng.swept_takes({"mS": _swept()}, 50_000.0, now)[0]
    assert eng.allocate([t], {"mS": _swept()}, 100_000.0, cash=0.0) == [t] and t.qty == 3_000


# ---------------------------------------------------------------- 10-02 add-on item 2: the race-sum guard
def _race(cfg, tmp_path):
    cfg.risk.race_bid_sum_max, cfg.risk.race_ask_sum_min = 0.98, 1.02
    return engine0(cfg, tmp_path)


def _leg(mid, ex, f, orders=(), meta=None):
    ms = make_state(make_fv(f), bids=[(0.01, 1)], asks=[(0.99, 1)], mid=mid, ex=ex, orders=list(orders), meta=meta)
    ms.race_key = "SEN:XX"
    return ms


def test_race_sum_guard_keeps_the_most_edge_per_cash(cfg, tmp_path):
    from sigcup.strategies.base import Intent

    eng = _race(cfg, tmp_path)
    d = _leg("mD", "D", 0.65, orders=[make_order("BD", "bid", 0.60, 1_000, ex="D")],
             meta={"BD": QuoteMeta("BD", "bid", 0.60, 1_000, 0.65, strategy="catcher:wall-b")})
    r = _leg("mR", "R", 0.40)
    nr = Intent("catcher:wall-cb0.420", "mR", "R", kind="quote", side="bid", price=0.42, qty=1_000,
                cancel_order_ids=["OLD"])
    out = eng.race_sum_guard([nr], {"mD": d, "mR": r})
    assert nr not in out  # 0.60 + 0.42 = 1.02 > 0.98: the R bid (over FV) has the least edge per cash
    assert [i.cancel_order_ids for i in out if i.kind == "cancel"] == [["OLD"]]  # what it replaced still goes
    # the other way round: the resting order is the worse one -> cancelled at once, the new one stays
    r2 = _leg("mR", "R", 0.40, orders=[make_order("BR", "bid", 0.42, 1_000, ex="R")],
              meta={"BR": QuoteMeta("BR", "bid", 0.42, 1_000, 0.40, strategy="catcher:wall-cb0.420")})
    d2 = _leg("mD", "D", 0.65)
    nd = Intent("catcher:wall-b", "mD", "D", kind="quote", side="bid", price=0.60, qty=1_000)
    out = eng.race_sum_guard([nd], {"mD": d2, "mR": r2})
    assert nd in out and [(i.strategy, i.cancel_order_ids) for i in out if i.kind == "cancel"] == [("risk:race-sum", ["BR"])]
    ok = Intent("catcher:wall-b", "mD", "D", kind="quote", side="bid", price=0.55, qty=1_000)
    assert eng.race_sum_guard([ok], {"mD": d2, "mR": r2}) == [ok]  # 0.55 + 0.42 = 0.97: inside


def test_race_sum_guard_offers_manual_orders_and_replacements(cfg, tmp_path):
    from sigcup.strategies.base import Intent

    eng = _race(cfg, tmp_path)
    d = _leg("mD", "D", 0.65, orders=[make_order("AD", "ask", 0.66, 500, ex="D")],
             meta={"AD": QuoteMeta("AD", "ask", 0.66, 500, 0.65, strategy="unwind:aged")})
    r = _leg("mR", "R", 0.35)
    nr = Intent("unwind:aged", "mR", "R", kind="quote", side="ask", price=0.34, qty=500)
    assert nr not in eng.race_sum_guard([nr], {"mD": d, "mR": r})  # offers 0.66 + 0.34 = 1.00 < 1.02
    # a manual order counts but is never cancelled: the removable one goes instead
    dm = _leg("mD", "D", 0.65, orders=[make_order("MAN", "bid", 0.62, 100, ex="D")], meta={})
    nr2 = Intent("catcher:wall-b", "mR", "R", kind="quote", side="bid", price=0.37, qty=1_000)
    out = eng.race_sum_guard([nr2], {"mD": dm, "mR": r})
    assert nr2 not in out and not [i for i in out if i.kind == "cancel"]
    # a resting order this loop replaces does not count
    rr = _leg("mR", "R", 0.35, orders=[make_order("BR", "bid", 0.45, 1_000, ex="R")],
              meta={"BR": QuoteMeta("BR", "bid", 0.45, 1_000, 0.35, strategy="catcher:wall-b")})
    rep = Intent("catcher:wall-b", "mR", "R", kind="quote", side="bid", price=0.30, qty=1_000, cancel_order_ids=["BR"])
    nd = Intent("catcher:wall-b", "mD", "D", kind="quote", side="bid", price=0.60, qty=1_000)
    assert eng.race_sum_guard([rep, nd], {"mD": _leg("mD", "D", 0.65), "mR": rr}) == [rep, nd]  # 0.60 + 0.30
    # one leg only is no arbitrage; bounds at 0 = off
    solo = Intent("unwind:aged", "mR", "R", kind="quote", side="ask", price=0.30, qty=500)
    assert eng.race_sum_guard([solo], {"mD": _leg("mD", "D", 0.65), "mR": r}) == [solo]
    cfg.risk.race_bid_sum_max = cfg.risk.race_ask_sum_min = 0.0
    assert eng.race_sum_guard([nr], {"mD": d, "mR": r}) == [nr]



def test_env_sync_copies_the_owner_setting_and_alerts_on_change(tmp_path):
    import sqlite3
    import sys as _sys
    from pathlib import Path as _P

    _sys.path.insert(0, str(_P(__file__).resolve().parent.parent / "tools"))
    import env_sync

    con = sqlite3.connect(str(tmp_path / "k.db"))
    sent = []
    assert env_sync.sync(con, {}, sent.append) == [] and sent == []  # not set, nothing stored: no line
    assert len(env_sync.sync(con, {"SIGCUP_CHEAP_CAP_PCT": "5"}, sent.append)) == 1
    assert con.execute("SELECT value FROM kv WHERE key='env:SIGCUP_CHEAP_CAP_PCT'").fetchone()[0] == "5"
    assert env_sync.sync(con, {"SIGCUP_CHEAP_CAP_PCT": "5"}, sent.append) == []  # unchanged: no second line
    env_sync.sync(con, {"SIGCUP_CHEAP_CAP_PCT": "0"}, sent.append)
    assert "no new cheap-side bids" in sent[-1]
    env_sync.sync(con, {}, sent.append)  # removed from the file: the row goes, the default applies
    assert con.execute("SELECT COUNT(*) FROM kv").fetchone()[0] == 0 and "default 10%" in sent[-1]


# ---------------------------------------------------------------- 10-02 add-on 4 item 1: the cheap side at full size
def _a4(cfg):
    _item3(cfg)
    c = cfg.catcher
    c.cheap_bid_rule, c.cheap_bid_market_pct, c.cheap_bid_total_pct, c.cheap_trim_frac = "ev", 2.0, 40.0, 25 / 30
    c.cheap_total_pct, c.cheap_market_pct = 30.0, 4.0
    return cfg


def test_a4_opening_level_maximizes_share_reaching_times_spread(cfg, tmp_path):
    _a4(cfg)
    eng = engine0(cfg, tmp_path)
    t = 1_801_000_000.0
    f = 0.026
    lows = [0.01, 0.012, 0.015, 0.02, 0.09]  # where each dump bottomed (vs the FV of the time = the FV now)
    eng.flow_reach = lambda now: {"Y": {"buy": [(t, f + 0.094, 0.094)] * 3, "dump": [(t, lo, f - lo) for lo in lows]}}
    ms = make_state(make_fv(f), bids=[(0.005, 1)], asks=[(0.2, 1)], ex="Y")
    # exit = the median buy reach 0.12; 0.015 -> 0.6 x 0.105 = 0.063, 0.02 -> 0.8 x 0.10 = 0.080, 0.09 -> 1 x 0.03
    assert eng.cheap_reach(ms, t) == (pytest.approx(0.02), pytest.approx(0.12), 5, 3, pytest.approx(0.8))
    lv = catcher.cheap_open(ms, cfg, eng.cheap_reach(ms, t))[0]
    assert lv.price == pytest.approx(0.02) and lv.ev == pytest.approx(5 * 0.8 * 0.10) and lv.rank[:2] == (-1, -3.0)
    # the NO side of a high-FV market: the YES offer maximizes (share of buy sweeps reaching it) x (it - the dump level)
    g = 0.97
    highs = [0.99, 0.98, 0.975, 0.96, 0.90]
    eng.flow_reach = lambda now: {"N": {"buy": [(t, h, h - g) for h in highs], "dump": [(t, 0.82, g - 0.82)] * 3}}
    hi = make_state(make_fv(g), bids=[(0.80, 1)], asks=[(0.995, 1)], ex="N")
    assert eng.cheap_reach(hi, t) == (pytest.approx(0.82), pytest.approx(0.96), 3, 5, pytest.approx(0.8))
    cfg.catcher.cheap_bid_rule = "median"  # the item 3 rule still there behind the switch
    assert len(eng.cheap_reach(hi, t)) == 4


def test_a4_bids_two_pct_a_market_forty_in_all_trim_at_25_of_30(cfg, tmp_path):
    _a4(cfg)
    now = 1_801_000_000.0
    names = [f"M{k:02d}" for k in range(25)]
    reach = {ex: (0.045, 0.115, 30 - k, 30 - k, 0.5) for k, ex in enumerate(names)}  # M00 the most two-way
    eng = _item3_engine(cfg, tmp_path, reach)
    states = {}
    for k, ex in enumerate(names):
        ms = make_state(make_fv(0.026), bids=[(0.02, 5_000)], asks=[(0.06, 5_000)], mid=f"m{ex}", ex=ex)
        ms.race_key = f"r{k}"
        states[ms.market_id] = ms

    def bids(out):
        return {i.exchange_id: round(i.qty * i.price) for i in out if i.kind == "quote" and i.strategy.startswith("catcher:wall-cb")}

    out = eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    b = bids(out)
    assert len(b) == 20 and all(v == pytest.approx(2_000, abs=1) for v in b.values())  # 2% each, 40% in all
    assert "M20" not in b and "M00" in b  # the most two-way markets first
    states["mM00"].position, states["mM00"].avg_cost = 66_667, 0.045  # 3,000 held: a fill may add 1,000 (4% a market)
    assert bids(eng._catchers(states, 100_000.0, False, now, cash=500_000.0))["M00"] == pytest.approx(1_000, abs=1)
    # held reaches 25% (of the 30% cap): the bids that fit under the cap stay, the least expected value goes first
    for k in range(1, 6):
        states[f"mM{k:02d}"].position, states[f"mM{k:02d}"].avg_cost = 88_889, 0.045  # 4,000 held each
    states["mM06"].position, states["mM06"].avg_cost = 66_667, 0.045  # 3,000: 26,000 held in all (>= 25%)
    eng.cheap_reach = lambda ms, n: (0.045, 0.115, 30, 30, 0.9 if ms.exchange_id in ("M07", "M08") else 0.2)
    out = eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    assert eng._cheap_cap["trim"]
    assert eng._cheap_cap["inventory_cost"] == pytest.approx(26_000, abs=5)
    assert bids(out) == {"M07": pytest.approx(2_000, abs=1), "M08": pytest.approx(2_000, abs=1)}  # 4,000 of room left
    # the stock at the cap: no bids
    states["mM10"].position, states["mM10"].avg_cost = 88_889, 0.045  # +4,000 held -> 30,000
    assert not bids(eng._catchers(states, 100_000.0, False, now, cash=500_000.0))


def test_am1_bids_five_pct_in_every_bracket_market_no_total_trim_at_five_sixths(cfg, tmp_path):
    """Amendment item 1: 5% a market wherever the bracket is positive, no total of its own (only the resting-cash
    multiple), 10% held a market, 75% held in all, the least valuable bids trimmed from 5/6 of the cap."""
    _a4(cfg)
    c = cfg.catcher
    c.cheap_bid_market_pct, c.cheap_bid_total_pct, c.cheap_market_pct, c.cheap_total_pct = 5.0, 0.0, 10.0, 75.0
    c.cheap_trim_frac = 5 / 6
    now = 1_801_000_000.0
    names = [f"M{k:02d}" for k in range(25)]
    eng = _item3_engine(cfg, tmp_path, {ex: (0.045, 0.115, 30 - k, 30 - k, 0.5) for k, ex in enumerate(names)})
    states = {}
    for k, ex in enumerate(names):
        ms = make_state(make_fv(0.026), bids=[(0.02, 5_000)], asks=[(0.06, 5_000)], mid=f"m{ex}", ex=ex)
        ms.race_key = f"r{k}"
        states[ms.market_id] = ms

    def bids(out):
        return {i.exchange_id: round(i.qty * i.price) for i in out if i.kind == "quote" and i.strategy.startswith("catcher:wall-cb")}

    cfg.catcher.max_new_per_loop = 100
    b = bids(eng._catchers(states, 100_000.0, False, now, cash=500_000.0))
    assert len(b) == 25 and all(abs(v - 5_000) <= 1 for v in b.values())  # every market, 5% each: 125% resting
    assert eng._cheap_cap["bid_limit"] is None
    states["mM00"].position, states["mM00"].avg_cost = 166_667, 0.045  # 7,500 held: room 2,500 to the 10%
    assert abs(bids(eng._catchers(states, 100_000.0, False, now, cash=500_000.0))["M00"] - 2_500) <= 1
    # 63,000 held (>= 5/6 of 75,000): only what fits under the cap stays (12,000), least expected value first out
    for k in range(1, 7):
        states[f"mM{k:02d}"].position, states[f"mM{k:02d}"].avg_cost = 222_222, 0.045  # 10,000 each
    states["mM07"].position, states["mM07"].avg_cost = 66_667, 0.045  # 3,000
    states["mM00"].position = 0
    out = eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    assert eng._cheap_cap["trim"] and 0 < sum(bids(out).values()) <= 12_000 + 1


def test_ob_round_trip_orders_replace_walls_in_every_swept_market(cfg, tmp_path):
    """One book 4b: a round-trip order on each side of a market swept both ways where the bracket is positive and
    p >= 0.30 (no wall floor; any price level), sized with the cheap side (5% a market); no wall, ladder or far/near
    entries; round-trip stock (what no slow-book lot holds) counts against the fast book's caps."""
    from sigcup import ledger

    _a4(cfg)
    c = cfg.catcher
    c.cheap_bid_market_pct, c.cheap_bid_total_pct, c.cheap_market_pct, c.cheap_total_pct = 5.0, 0.0, 10.0, 75.0
    c.round_trip, c.rt_min_p, c.slow_book_off = True, 0.30, True
    now = 1_801_000_000.0
    eng = _item3_engine(cfg, tmp_path, {})
    rts = {"M": {"bid": (0.46, 0.55, 8, 8, 0.5, True, 0.6), "ask": (0.45, 0.54, 8, 8, 0.5, True, 0.25)},
           "N": {"bid": (0.40, 0.50, 8, 8, 0.4, False, None), "ask": (0.42, 0.52, 8, 8, 0.4, True, 0.5)}}
    eng.rt_reach = lambda ms, n: rts.get(ms.exchange_id)
    m = make_state(make_fv(0.50), bids=[(0.44, 5_000)], asks=[(0.56, 5_000)], mid="mM", ex="M")
    n = make_state(make_fv(0.48), bids=[(0.40, 5_000)], asks=[(0.58, 5_000)], mid="mN", ex="N")
    m.race_key, n.race_key = "rM", "rN"
    states = {"mM": m, "mN": n}
    out = eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    q = {(i.exchange_id, i.side): (i.price, round(i.qty * (i.price if i.side == "bid" else 1 - i.price)))
         for i in out if i.kind == "quote"}
    # M: the bid side only (the ask side's p 0.25 < 0.30); N: the ask side only (the bid side's bracket not positive)
    assert set(q) == {("M", "bid"), ("N", "ask")}
    assert q[("M", "bid")][0] == pytest.approx(0.46) and q[("N", "ask")][0] == pytest.approx(0.52)
    assert abs(q[("M", "bid")][1] - 5_000) <= 1 and abs(q[("N", "ask")][1] - 5_000) <= 1
    assert all(i.strategy.startswith("catcher:wall-r") for i in out if i.kind == "quote")
    # 8,000 held in M with no slow-book lot: round-trip stock - 2,000 of room to the 10% a market
    m.position, m.avg_cost = 16_000, 0.50
    ledger.ensure(eng.store)
    eng._slow_lots = None
    out = eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    bm = [i for i in out if i.kind == "quote" and i.exchange_id == "M"]
    assert len(bm) == 1 and abs(bm[0].qty * bm[0].price - 2_000) <= 1
    assert eng._cheap_cap["inventory_cost"] == pytest.approx(8_000)
    # the same 8,000 held by an old wall lot: slow-book stock, not counted - the full 5% again
    eng.store.execute("INSERT INTO lot_ledger(lot_id, exchange_id, side, entry, opened_at, q_first, q_now, first_seen, "
                      "last_seen, gone_at, origin, order_id) VALUES('W','M','YES',0.5,0,16000,16000,0,0,NULL,"
                      "'catcher:wall-b','w')")
    eng._slow_lots = None
    out = eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    bm = [i for i in out if i.kind == "quote" and i.exchange_id == "M"]
    assert len(bm) == 1 and abs(bm[0].qty * bm[0].price - 5_000) <= 1
    assert eng._cheap_cap["inventory_cost"] == pytest.approx(0)
    # a round-trip order that would close the stock held there is not placed (its exits, or the release, do that)
    n.position, n.avg_cost = 2_000, 0.45  # YES held in N: its ask-side round trip would sell it
    out = eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    assert not [i for i in out if i.kind == "quote" and i.exchange_id == "N"]


def test_ob_round_trip_stock_closes_at_the_brackets_exit(cfg):
    """One book: round-trip stock (no slow-book lot) gets the cheap side's kind of close - one order at the bracket's
    exit, never under cost + 0.03 - instead of the reach exit."""
    _item3(cfg)
    cfg.unwind.reach_min_lock = 0.03
    ms = make_state(make_fv(0.50), bids=[(0.44, 5_000)], asks=[(0.60, 5_000)], position=4_000, avg_cost=0.47, ex="M")
    out = unwind.generate(ms, cfg, live=False, cheap={"flow": (0.45, 0.55), "rt": True},
                          reach_fit={"ask": {"p": 0.5, "pts": 3.0}})
    q = [i for i in out if i.kind == "quote"]
    assert len(q) == 1 and q[0].strategy == "unwind:cheap" and q[0].side == "ask" and q[0].price == pytest.approx(0.55)
    ms.avg_cost = 0.54  # the floor: cost + 0.03
    q = [i for i in unwind.generate(ms, cfg, live=False, cheap={"flow": (0.45, 0.55), "rt": True}) if i.kind == "quote"]
    assert q[0].price == pytest.approx(0.57)


def test_liq_parked_book_takes_at_once_then_steps_and_stops_at_the_line(cfg, tmp_path):
    """10-03 early orders item 1: the parked book (non-fast lots, not cheap-side) - at once, take closes at FV - 0.06
    or better (the RI fade: YES up to 0.095); then one close at FV - 0.02 stepping a point every 15 min to FV - 0.10,
    taking inside the step; the RI fade rests a bid where its dumps reach; at 8,000 of giveaway: stop."""
    from sigcup import ledger

    _a4(cfg)
    u = cfg.unwind
    u.liq_start = "2026-10-03T01:45:00-05:00"
    u.liq_special = {"R": {"take_max": 0.095}}
    eng = engine0(cfg, tmp_path)
    eng.store.execute("CREATE TABLE IF NOT EXISTS fill_edges (fill_id TEXT PRIMARY KEY, ts REAL, exchange_id TEXT, "
                      "market_id TEXT, side TEXT, price REAL, qty REAL, fv REAL, edge REAL, rule TEXT, locked REAL)")
    ledger.ensure(eng.store)
    t0 = 1_791_046_000.0  # after liq_start

    def lot(ex, side, q, entry, origin):
        eng.store.execute("INSERT INTO lot_ledger(lot_id, exchange_id, side, entry, opened_at, q_first, q_now, first_seen, "
                          "last_seen, gone_at, origin, order_id) VALUES(?,?,?,?,0,?,?,0,0,NULL,?,'o')",
                          (ex + side, ex, side, entry, q, q, origin))

    w = make_state(make_fv(0.50), bids=[(0.45, 3_000), (0.40, 50_000)], asks=[(0.60, 5_000)], position=10_000,
                   avg_cost=0.5, mid="mW", ex="W")
    r = make_state(make_fv(0.009), bids=[(0.005, 1_000)], asks=[(0.08, 4_000), (0.20, 9_000)], position=-24_186,
                   avg_cost=0.776, mid="mR", ex="R")
    fast = make_state(make_fv(0.50), bids=[(0.45, 3_000)], asks=[(0.60, 5_000)], position=5_000, avg_cost=0.5,
                      mid="mF", ex="F")
    lot("W", "YES", 10_000, 0.5, "catcher:wall-b")
    lot("R", "NO", 24_186, 0.776, "catcher:wall-la0.150")
    lot("F", "YES", 5_000, 0.5, "catcher:wall-rb0.460")  # round-trip stock: not parked
    states = {"mW": w, "mR": r, "mF": fast}
    eng.cheap_reach = lambda ms, n: (0.045, 0.12, 5, 5, 0.5, True, 0.6)
    out = eng.liquidation(states, 100_000.0, t0)
    takes = {(i.exchange_id, i.side, i.price, i.qty) for i in out if i.kind == "take"}
    assert any(t[0] == "W" and t[1] == "ask" and abs(t[2] - 0.45) < 1e-9 and t[3] == 3_000 for t in takes)  # >= 0.44
    assert any(t[0] == "R" and t[1] == "bid" and abs(t[2] - 0.08) < 1e-9 and t[3] == 4_000 for t in takes)  # <= 0.095
    q = {i.exchange_id: (i.side, i.price, i.qty) for i in out if i.kind == "quote"}
    assert q["W"][0] == "ask" and q["W"][1] == pytest.approx(0.48) and q["W"][2] == 7_000  # FV - 0.02 for the rest
    assert q["R"][0] == "bid" and q["R"][1] == pytest.approx(0.045)  # the RI fade: where its dumps reach
    assert "F" not in q and not any(t[0] == "F" for t in takes)
    # 46 min in: step 3 (FV - 0.05); the 0.45 bid is inside it: taken; the 0.40 one is not
    out = eng.liquidation(states, 100_000.0, t0 + 46 * 60)
    tk = [i for i in out if i.kind == "take" and i.exchange_id == "W"]
    assert len(tk) == 1 and tk[0].price == pytest.approx(0.45)
    qw = [i for i in out if i.kind == "quote" and i.exchange_id == "W"]
    assert qw and qw[0].price == pytest.approx(0.455)  # (one tick over the bid this loop takes: never crossing)
    # the stop line: 8,000 of giveaway in the fill record -> stopped, alerted, nothing more
    eng.store.execute("INSERT INTO fill_edges(fill_id, ts, exchange_id, market_id, side, price, qty, fv, edge, rule) "
                      "VALUES('g', ?, 'W', 'mW', 'sell', 0.40, 80000, 0.50, -8000, 'unwind:release: x')", (t0 + 60,))  # (addendum: a late release fill counts)
    eng._liq_pending = []
    out = eng.liquidation(states, 100_000.0, t0 + 50 * 60)
    assert not [i for i in out if i.kind in ("take", "quote")]
    assert eng.store.one("SELECT COUNT(*) n FROM events_log WHERE msg LIKE 'liquidation stopped%'")["n"] == 1


def test_p2_monster_ladders_levels_fill_close_and_tripwire(cfg, tmp_path):
    """Overnight 10-03 Phase 2: YES asks at 0.50/0.70/0.85/0.95 where FV <= 0.05, bids at 0.50/0.30/0.15/0.05 where
    FV >= 0.95, each 1% of bankroll in cash, no expiry; a fill -> the full size back at the pre-sweep mid (taking within
    0.03); a fill worse than FV trips the halt."""
    _a4(cfg)
    c = cfg.catcher
    c.ladder_on, c.ladder_new_per_loop, c.ladder_first = True, 100, ["H"]
    eng = engine0(cfg, tmp_path)
    eng.store.execute("CREATE TABLE IF NOT EXISTS fill_edges (fill_id TEXT PRIMARY KEY, ts REAL, exchange_id TEXT, "
                      "market_id TEXT, side TEXT, price REAL, qty REAL, fv REAL, edge REAL, rule TEXT, locked REAL)")
    now = 1_801_000_000.0
    lo = make_state(make_fv(0.02), bids=[(0.015, 5_000)], asks=[(0.03, 5_000)], mid="mL", ex="L")
    hi = make_state(make_fv(0.97), bids=[(0.96, 5_000)], asks=[(0.98, 5_000)], mid="mH", ex="H")
    mid_ = make_state(make_fv(0.50), bids=[(0.48, 5_000)], asks=[(0.52, 5_000)], mid="mM", ex="M")
    states = {"mL": lo, "mH": hi, "mM": mid_}
    out = eng.ladders(states, 100_000.0, now)
    lv = sorted((i.exchange_id, i.side, i.price, i.qty, i.ttl_s) for i in out if i.strategy.startswith("monster:"))
    assert [x[0] for x in lv[:4]] == ["H"] * 4 and out[0].exchange_id == "H"  # the past-monster market first
    assert ("L", "ask", 0.95, 20_000, 0.0) in lv and ("L", "ask", 0.50, 2_000, 0.0) in lv  # 1,000 cash: 1,000/0.05
    assert ("H", "bid", 0.05, 20_000, 0.0) in lv and ("H", "bid", 0.50, 2_000, 0.0) in lv
    assert not [x for x in lv if x[0] == "M"]
    # a monster: our 0.70 ask filled (3,333 YES sold); the pre-sweep mid was 0.0225
    eng._mid_hist = {"L": [(now - 300, 0.0225)]}
    eng.store.execute("INSERT INTO intents(intent_id, ts, strategy, market_id, exchange_id, kind, side, price, qty, status) "
                      "VALUES('i1', ?, 'monster:a0.70', 'mL', 'L', 'quote', 'ask', 0.70, 3333, 'sent')", (now - 400,))
    eng.store.execute("INSERT INTO t_orders(order_id, exchange_id, side, action, price, quantity, open, intent_id) "
                      "VALUES('o1','L','yes','sell',0.70,3333,1,'i1')")
    eng.store.execute("INSERT INTO fv_log(ts, market_id, fv) VALUES(?, 'mL', 0.02)", (now - 1000,))
    eng.store.execute("INSERT INTO own_fills VALUES('rc:o1:0', ?, 'L', 'sell', 0.70, 3333, 'o1', 'maker')", (now - 60,))
    assert eng.ladder_fills(now) == ""  # sold 68 pts over FV: no trip
    lo = make_state(make_fv(0.02), bids=[(0.015, 5_000)], asks=[(0.04, 1_000), (0.10, 5_000)], mid="mL", ex="L",
                    position=-3_333, avg_cost=0.30)
    states["mL"] = lo
    out = eng.ladders(states, 100_000.0, now)
    tk = [i for i in out if i.strategy == "unwind:monster" and i.kind == "take"]
    qt = [i for i in out if i.strategy == "unwind:monster" and i.kind == "quote"]
    assert tk and tk[0].side == "bid" and tk[0].price == pytest.approx(0.04) and tk[0].qty == 1_000  # within 0.03
    assert qt and qt[0].qty == 2_333 and qt[0].price == pytest.approx(0.02)  # the rest at the pre-sweep mid
    # a ladder fill worse than FV: the tripwire
    eng.store.execute("INSERT INTO fv_log(ts, market_id, fv) VALUES(?, 'mL', 0.80)", (now - 30,))
    eng.store.execute("INSERT INTO own_fills VALUES('rc:o1:1', ?, 'L', 'sell', 0.70, 100, 'o1', 'maker')", (now + 5,))
    assert "ladder tripwire" in eng.ladder_fills(now + 10)


def test_cheap_close_guard_no_bid_that_sells_other_stock_under_fv(cfg, tmp_path):
    """10-02 night fix: a cheap-side order that would close the stock held there worse than its FV is not placed
    (1077: the YES bid at 0.09 against the RI fade's NO stock, FV 0.009); one that closes it better than FV is."""
    _a4(cfg)
    cfg.catcher.cheap_close_guard = True
    now = 1_801_000_000.0
    eng = _item3_engine(cfg, tmp_path, {"Y": (0.09, 0.195, 30, 30, 0.5), "N": (0.82, 0.93, 30, 30, 0.5)})
    y = make_state(make_fv(0.009), bids=[(0.005, 5_000)], asks=[(0.20, 5_000)], mid="mY", ex="Y", position=-24_186,
                   avg_cost=0.776)
    n = make_state(make_fv(0.917), bids=[(0.80, 5_000)], asks=[(0.99, 5_000)], mid="mN", ex="N", position=5_000,
                   avg_cost=0.865)
    y.race_key, n.race_key = "rY", "rN"
    out = eng._catchers({"mY": y, "mN": n}, 100_000.0, False, now, cash=500_000.0)
    q = {(i.exchange_id, i.side) for i in out if i.kind == "quote" and i.strategy.startswith("catcher:wall-c")}
    assert ("Y", "bid") not in q  # it would sell the NO stock at 0.91 (FV 0.991)
    assert ("N", "ask") in q  # it sells the YES stock at 0.93 (FV 0.917): better than FV, allowed
    cfg.catcher.cheap_close_guard = False
    out = eng._catchers({"mY": y, "mN": n}, 100_000.0, False, now, cash=500_000.0)
    assert ("Y", "bid") in {(i.exchange_id, i.side) for i in out if i.kind == "quote"}


def test_pr2_recovery_price_maximizes_p_times_premium_over_fv(cfg, tmp_path):
    """Post-report item 2: YES held closes at the ask maximizing p(a) x (a - FV) (p as in the bid rule: dumps followed
    within 12 h by a buy sweep one tick through a); NO held mirrored."""
    _a4(cfg)
    eng = engine0(cfg, tmp_path)
    t = 1_801_000_000.0
    f = 0.03
    # 4 dumps an hour apart; buy sweeps topping at 0.06, 0.08, 0.10 half an hour after the first three
    dumps = [(t + k * 3600, 0.01, f - 0.01) for k in range(4)]
    buys = [(t + 1800, 0.06, 0.03), (t + 3600 + 1800, 0.08, 0.05), (t + 7200 + 1800, 0.10, 0.07)]
    eng.flow_reach = lambda now: {"Y": {"buy": buys, "dump": dumps}, "N": {"buy": [(t, 0.99, 0.02)] * 4,
                                                                          "dump": [(t + 600, 0.90, 0.07)] * 2}}
    ms = make_state(make_fv(f), bids=[(0.01, 1)], asks=[(0.2, 1)], ex="Y")
    # the highest buy within 12 h of each dump: 0.10, 0.10, 0.10, none -> p 3/4 up to 0.095: 0.75 x 0.065 is the best
    assert eng.recovery_px(ms, t, True) == (pytest.approx(0.095), pytest.approx(0.75))
    buys[2] = (t + 7200 + 1800, 0.07, 0.04)  # the last sweep lower: 0.08, 0.08, 0.07, none
    # 0.065 at 3/4 (0.0263) beats 0.075 at 2/4 (0.0225)
    assert eng.recovery_px(ms, t, True) == (pytest.approx(0.065), pytest.approx(0.75))
    hi = make_state(make_fv(0.97), bids=[(0.8, 1)], asks=[(0.99, 1)], ex="N")
    px, p = eng.recovery_px(hi, t, False)  # NO held: a YES bid; half the buy sweeps... all 4 followed by a 0.90 dump
    assert p == pytest.approx(1.0) and px == pytest.approx(0.905)


def test_pr2_old_lots_close_by_expected_recovery_the_rest_keeps_its_close(cfg):
    """Post-report item 2: the old lots' shares at the recovery price (no cost floor, 'unwind:cheap-old'), the rest at
    its normal close (cost + 0.03); stale stock: all of it at the recovery price."""
    _item3(cfg)
    cfg.catcher.cheap_recovery_exits = True
    ms = make_state(make_fv(0.03), bids=[(0.02, 50_000)], asks=[(0.20, 50_000)], position=30_000, avg_cost=0.07, ex="Y")
    info = {"flow": (0.02, 0.12), "recover": {"px": 0.075, "p": 0.5, "q_old": 20_000.0, "stale": False}}
    q = sorted(((i.strategy, i.price, i.qty) for i in unwind._cheap_exit(ms, cfg, 30_000, info) if i.kind == "quote"))
    assert q == [("unwind:cheap", pytest.approx(0.12), 10_000), ("unwind:cheap-old", pytest.approx(0.075), 20_000)]
    info["recover"]["stale"] = True
    q = sorted(((i.strategy, i.price, i.qty) for i in unwind._cheap_exit(ms, cfg, 30_000, info) if i.kind == "quote"))
    assert q == [("unwind:cheap", pytest.approx(0.075), 10_000), ("unwind:cheap-old", pytest.approx(0.075), 20_000)]
    cfg.catcher.cheap_recovery_exits = False  # off: one close at cost + 0.03 or the reach level
    q = [(i.strategy, i.price, i.qty) for i in unwind._cheap_exit(ms, cfg, 30_000, info) if i.kind == "quote"]
    assert q == [("unwind:cheap", pytest.approx(0.12), 30_000)]


def test_i3_three_hour_horizon_aged_lots_reprice_young_keep_no_cost_floor(cfg):
    """10-03 item 3: lots under 3 h keep the original exit (no cost + 0.03 floor any more); 3 h old lots close at the
    p3 recovery price under unwind:cheap-rec, held 3 h unless it turned past FV."""
    from datetime import datetime, timezone

    _item3(cfg)
    c = cfg.catcher
    c.cheap_recovery_exits, c.cheap_cost_floor, c.recovery_hold_s = True, False, 3 * 3600.0
    now = 1_801_000_000.0
    ms = make_state(make_fv(0.03), bids=[(0.02, 50_000)], asks=[(0.20, 50_000)], position=30_000, avg_cost=0.09, ex="Y")
    info = {"flow": (0.02, 0.07), "recover": {"px": 0.075, "p": 0.6, "q_old": 0.0, "q_aged": 20_000.0, "stale": False,
                                               "hold_s": 3 * 3600.0, "now": now}}
    q = sorted(((i.strategy, i.price, i.qty) for i in unwind._cheap_exit(ms, cfg, 30_000, info) if i.kind == "quote"))
    # young 10,000 at the bracket's exit 0.07 (under cost 0.09 + 0.03: no floor now); aged 20,000 at the p3 price
    assert q == [("unwind:cheap", pytest.approx(0.07), 10_000), ("unwind:cheap-rec", pytest.approx(0.075), 20_000)]
    # a resting recovery order placed an hour ago at 0.085 stays though the price moved to 0.075 (held 3 h)...
    o = make_order("R1", "ask", 0.085, 20_000, ex="Y")
    o.created_at = datetime.fromtimestamp(now - 3600, timezone.utc).isoformat()
    ms.open_orders = [o]
    ms.quote_meta = {"R1": QuoteMeta("R1", "ask", 0.085, 20_000, 0.03, strategy="unwind:cheap-rec")}
    out = unwind._cheap_exit(ms, cfg, 30_000, info)
    assert not [i for i in out if i.kind == "quote" and i.strategy == "unwind:cheap-rec"]
    # ... but not past 3 h
    o.created_at = datetime.fromtimestamp(now - 4 * 3600, timezone.utc).isoformat()
    out = unwind._cheap_exit(ms, cfg, 30_000, info)
    assert [i.price for i in out if i.kind == "quote" and i.strategy == "unwind:cheap-rec"] == [pytest.approx(0.075)]


def test_i8_brake_fires_below_five_pct_over_12h_restores_after_a_positive_6h(cfg, tmp_path):
    _a4(cfg)
    c = cfg.catcher
    c.fast_brake_hours, c.fast_brake_factor, c.fast_brake_loss_pct, c.fast_brake_restore_hours = 12.0, 0.5, 5.0, 6.0
    eng = engine0(cfg, tmp_path)
    eng.store.execute("CREATE TABLE IF NOT EXISTS fill_edges (fill_id TEXT PRIMARY KEY, ts REAL, exchange_id TEXT, "
                      "market_id TEXT, side TEXT, price REAL, qty REAL, fv REAL, edge REAL, rule TEXT, locked REAL)")
    eng._last_bankroll = 100_000.0
    now = 1_801_000_000.0
    ins = "INSERT INTO fill_edges(fill_id, ts, exchange_id, side, price, qty, rule, locked) VALUES(?,?,?,?,?,?,?,?)"
    eng.store.execute(ins, ("a", now - 3600, "M", "sell", 0.05, 10_000, "unwind:cheap: x", -0.01))  # -100
    assert not eng.fast_brake(now)["on"]  # -100 is not below -5,000
    eng.store.execute(ins, ("b", now - 10 * 3600, "M", "sell", 0.05, 100_000, "unwind:cheap-rec: x", -0.06))  # -6,000
    eng._fast_brake = None
    assert eng.fast_brake(now)["on"]  # -6,100 over 12 h < -5,000
    eng.store.execute(ins, ("c", now - 600, "M", "sell", 0.10, 10_000, "unwind:cheap: x", 0.03))  # +300: 6 h +200
    eng._fast_brake = None
    assert not eng.fast_brake(now + 1)["on"]  # the trailing 6 h is positive: full again


def test_i6_flow_takes_off_after_15_round_trips_negative(cfg, tmp_path):
    import time as _t

    from sigcup import ledger

    _a4(cfg)
    c = cfg.catcher
    c.cheap_bid_rule, c.flow_take_min_edge = "exit12", 0.01
    c.flow_take_gate_pct, c.flow_take_proof_trips, c.flow_take_off_trips = 10.0, 5, 15
    eng = engine0(cfg, tmp_path)
    now = _t.time()
    eng.store.execute("CREATE TABLE IF NOT EXISTS fill_edges (fill_id TEXT PRIMARY KEY, ts REAL, exchange_id TEXT, "
                      "market_id TEXT, side TEXT, price REAL, qty REAL, fv REAL, edge REAL, rule TEXT, locked REAL)")
    ledger.ensure(eng.store)
    for k in range(15):  # 15 closed takes, each sold 1 pt under its entry
        eng.store.execute("INSERT INTO lot_ledger(lot_id, exchange_id, side, entry, opened_at, q_first, q_now, first_seen, "
                          "last_seen, gone_at, origin, order_id) VALUES(?,?,'YES',0.05,0,1000,0,0,?,?,'taker:flow',?)",
                          (f"L{k}", f"X{k}", now - 3600, now - 1800, f"o{k}"))
        eng.store.execute("INSERT INTO fill_edges(fill_id, ts, exchange_id, side, price, qty, rule) VALUES(?,?,?,'sell',"
                          "0.04,1000,'unwind:cheap: x')", (f"f{k}", now - 1900, f"X{k}"))
    eng._cheap_cap = {"cap_total": 60_000.0, "cap_market": 10_000.0, "inventory_cost": 0.0}
    eng._cheap_used_ex = {}
    eng.cheap_reach = lambda ms, n: (0.03, 0.12, 5, 5, 0.6, True, 0.8)
    y = make_state(make_fv(0.02), bids=[(0.01, 1_000)], asks=[(0.05, 1_000_000)], mid="mY", ex="Y")
    assert eng.flow_takes({"mY": y}, 100_000.0, 50_000.0, now) == []
    assert eng._flow_proof["off"]
    assert eng.store.one("SELECT COUNT(*) n FROM events_log WHERE msg LIKE 'flow takes off%'")["n"] == 1


def test_am2_brake_halves_every_bid_while_the_round_trips_lose(cfg, tmp_path):
    """Amendment item 2: the fast book's realized round trips over the trailing 6 h negative -> every bid x 0.5 and a
    WARN (alerted); a later positive 6 h -> full again. Old-formula lots' losses do not count."""
    _a4(cfg)
    cfg.catcher.fast_brake_hours, cfg.catcher.fast_brake_factor = 6.0, 0.5
    now = 1_801_000_000.0
    names = [f"M{k:02d}" for k in range(3)]
    eng = _item3_engine(cfg, tmp_path, {ex: (0.045, 0.115, 30, 30, 0.5) for ex in names})
    states = {}
    for k, ex in enumerate(names):
        ms = make_state(make_fv(0.026), bids=[(0.02, 5_000)], asks=[(0.06, 5_000)], mid=f"m{ex}", ex=ex)
        ms.race_key = f"r{k}"
        states[ms.market_id] = ms

    def bids():
        eng._fast_brake = None
        out = eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
        return {i.exchange_id: round(i.qty * i.price) for i in out if i.kind == "quote" and i.strategy.startswith("catcher:wall-cb")}

    eng.store.execute("CREATE TABLE IF NOT EXISTS fill_edges (fill_id TEXT PRIMARY KEY, ts REAL, exchange_id TEXT, "
                      "market_id TEXT, side TEXT, price REAL, qty REAL, fv REAL, edge REAL, rule TEXT, locked REAL)")
    assert all(abs(v - 2_000) <= 1 for v in bids().values()) and len(bids()) == 3  # no round trips yet: full
    ins = "INSERT INTO fill_edges(fill_id, ts, exchange_id, side, price, qty, rule, locked) VALUES(?,?,?,?,?,?,?,?)"
    eng.store.execute(ins, ("a", now - 3600, "M00", "sell", 0.05, 10_000, "unwind:cheap: x", -0.01))  # -100
    eng.store.execute(ins, ("b", now - 3000, "M01", "sell", 0.02, 50_000, "unwind:cheap-old: x", -0.05))  # old: not counted
    eng.store.execute(ins, ("c", now - 8 * 3600, "M02", "sell", 0.10, 50_000, "unwind:cheap: x", 0.05))  # before the 6 h
    assert all(abs(v - 1_000) <= 1 for v in bids().values()) and len(bids()) == 3  # halved
    assert eng._fast_brake["on"] and eng._fast_brake["realized"] == pytest.approx(-100)
    assert eng.store.one("SELECT COUNT(*) n FROM events_log WHERE msg LIKE 'fast-book brake on%'")["n"] == 1
    eng.store.execute(ins, ("d", now - 600, "M02", "sell", 0.10, 5_000, "unwind:cheap: x", 0.03))  # +150: positive
    assert all(abs(v - 2_000) <= 1 for v in bids().values()) and len(bids()) == 3
    assert eng.store.one("SELECT COUNT(*) n FROM events_log WHERE msg LIKE 'fast-book brake off%'")["n"] == 1


def test_a4_race_cap_thirty_where_two_way_over_one_an_hour_else_ten(cfg, tmp_path):
    on(cfg)
    c = cfg.catcher
    c.race_cap_flow_hours, c.two_way_cap_rate, c.two_way_cash_cap_pct, c.race_cash_cap_pct = 6.0, 1.0, 30.0, 10.0
    c.race_cash_cap_certain_pct, c.one_way_cash_cap_pct = 25.0, 5.0  # the B6 variants no longer apply
    c.wall_exchanges = []
    eng = engine0(cfg, tmp_path)
    eng.race_flow = lambda now: {"A1": (1.5, 1.2, 0, 0), "B1": (3.0, 1.0, 0, 0), "C1": (0.2, 0.1, 0, 0)}
    states = {}
    for race, exs in (("A", ("A1", "A2")), ("B", ("B1",)), ("C", ("C1",))):
        for ex in exs:
            ms = make_state(make_fv(0.50 if race != "C" else 0.98), bids=[(0.45, 1_000)], asks=[(0.55, 1_000)],
                            mid=f"m{ex}", ex=ex)
            ms.race_key = race
            states[ms.market_id] = ms
    eng._catchers(states, 100_000.0, False, 1_801_000_000.0, cash=50_000.0)
    # A: a market two-way > 1/h each way -> 30%; B: exactly 1/h one way is not "more than one" -> 10%; C: 10%
    assert eng._race_room == {"A": pytest.approx(30_000), "B": pytest.approx(10_000), "C": pytest.approx(10_000)}


def test_a4_resting_eight_x_then_four_then_one_then_back(cfg, tmp_path):
    on(cfg)
    c = cfg.catcher
    c.wall_exchanges = ["1", "2", "3"]
    c.cap_resting_to_free_cash, c.sniper_reserve_pct, c.max_new_per_loop = True, 0.0, 100
    c.race_cash_cap_pct = c.race_cash_cap_certain_pct = c.two_way_cash_cap_pct = 100.0
    c.resting_cash_multiple, c.resting_cash_fallback, c.funding_fail_max_per_hour = 8.0, 4.0, 2
    eng = engine0(cfg, tmp_path)
    states = {}
    for k in ("1", "2", "3"):
        m = make_state(make_fv(0.50), bids=[(0.30, 50_000)], asks=[(0.70, 50_000)], mid=k, ex=k)
        m.race_key = f"r{k}"
        states[k] = m
    now = 1_801_000_000.0

    def reject(n0, t):
        for n in range(n0, n0 + 3):
            eng.store.execute("INSERT INTO intents(intent_id, ts, strategy, kind, status, result) VALUES(?,?,?,?,?,?)",
                              (f"x{n}", t, "catcher:wall-b", "quote", "rejected", '{"error": "Insufficient available funds"}'))

    eng._catchers(states, 100_000.0, False, now, cash=10_000.0)
    assert eng._x18_mult == 8.0
    reject(0, now - 60)  # three rejections in the hour: 4x
    eng._catchers(states, 100_000.0, False, now, cash=10_000.0)
    assert eng._x18_mult == 4.0
    eng._catchers(states, 100_000.0, False, now + 10, cash=10_000.0)
    assert eng._x18_mult == 4.0  # none since the step down: it stays at 4x
    reject(10, now + 20)  # three more after it: 1x
    eng._catchers(states, 100_000.0, False, now + 30, cash=10_000.0)
    assert eng._x18_mult == 1.0
    msgs = [r["msg"] for r in eng.store.query("SELECT msg FROM events_log WHERE msg LIKE 'item 18:%' ORDER BY id")]
    assert len(msgs) == 2 and "4x" in msgs[0] and "1x" in msgs[1]  # each step alerted (tools/alerts.py: item 18:%)
    eng._catchers(states, 100_000.0, False, now + 3_700, cash=10_000.0)  # a clean hour: 8x again
    assert eng._x18_mult == 8.0


def test_a4_coverage_first_walls_in_every_swept_market_on_the_fits_sides(cfg, tmp_path):
    on(cfg)
    c = cfg.catcher
    c.coverage_first, c.wall_exchanges, c.max_new_per_loop = True, [], 100
    c.race_cash_cap_pct = c.race_cash_cap_certain_pct = c.two_way_cash_cap_pct = 30.0
    eng = engine0(cfg, tmp_path)
    eng.recent_sweeps = lambda now: ({"S"}, set())  # swept within 2 h, not both ways
    eng.two_way_swept = lambda now: {"W"}  # both ways within 24 h
    eng.wall_fit = lambda: {"S": {"bid": {"pts": 8.0, "p": 0.3, "n": 5, "thin": False}},
                            "W": {"bid": {"pts": 8.0, "p": 0.3, "n": 5, "thin": False},
                                  "ask": {"pts": 9.0, "p": 0.3, "n": 5, "thin": False}}}
    states = {}
    for ex in ("S", "W", "Q"):
        ms = make_state(make_fv(0.50), bids=[(0.45, 1_000)], asks=[(0.55, 1_000)], mid=f"m{ex}", ex=ex)
        ms.race_key = f"r{ex}"
        states[ms.market_id] = ms
    out = eng._catchers(states, 100_000.0, False, 1_801_000_000.0, cash=200_000.0)
    walls = {(i.exchange_id, i.side) for i in out if i.kind == "quote" and i.strategy.startswith("catcher:wall-")}
    assert ("S", "bid") in walls and ("S", "ask") not in walls  # the fit has only S's bid side
    assert {("W", "bid"), ("W", "ask")} <= walls  # both sides where the fit has both
    assert not [w for w in walls if w[0] == "Q"]  # not on a swept list: no wall
    assert eng._lists["swept2h"] == ["S"] and eng._lists["two_way24"] == ["W"]


# ---------------------------------------------------------------- 10-02 before-leaving orders
def test_bl_pause_reads_cheap_stock_at_cost(cfg, tmp_path):
    _a4(cfg)
    cfg.risk.cheap_at_cost_for_pause = True
    eng = engine0(cfg, tmp_path)
    positions = {"A": (10_000.0, 0.05), "B": (-5_000.0, 0.06), "C": (1_000.0, 0.50)}
    marks = {"A": 0.01, "B": 0.97, "C": 0.55}
    # A: 10,000 YES at 0.05 marked 0.01 (+400 back to cost); B: 5,000 NO at 0.06 marked 0.03 (+150); C: not cheap
    assert eng.pause_bankroll(50_000.0, positions, marks) == pytest.approx(50_550.0)
    cfg.risk.cheap_at_cost_for_pause = False
    assert eng.pause_bankroll(50_000.0, positions, marks) == 50_000.0


def _brute(f, lows, highs, side, sp=0.03, hold=12 * 3600.0, tick=0.005):
    """The before-leaving objective by brute force over the grid (the reference for the engine's search)."""
    best = None
    grid = [round(k * tick, 3) for k in range(1, 200)]
    for b in grid:
        for a in grid:
            if a - b < sp - 1e-9:
                continue
            if side == "bid":
                pf = sum(1 for _, lo in lows if lo <= b + 1e-9) / len(lows)
                p = sum(1 for td, _ in lows if any(td < tb <= td + hold and hi >= a + tick - 1e-9 for tb, hi in highs)) / len(lows)
                br = p * (a - b) - (1 - p) * (b - f)
            else:
                pf = sum(1 for _, hi in highs if hi >= a - 1e-9) / len(highs)
                p = sum(1 for tb, _ in highs if any(tb < td <= tb + hold and lo <= b - tick + 1e-9 for td, lo in lows)) / len(highs)
                br = p * (a - b) - (1 - p) * (f - a)
            if pf > 0 and p > 0 and br > 0 and (best is None or pf * br > best[0] + 1e-12):
                best = (pf * br, b, a)
    return best


def test_bl_bid_and_ask_maximize_fill_times_the_bracket(cfg, tmp_path):
    _a4(cfg)
    cfg.catcher.cheap_bid_rule = "exit12"
    eng = engine0(cfg, tmp_path)
    t, h = 1_801_000_000.0, 3600.0
    f = 0.02
    lows = [(t, 0.03), (t + h, 0.03), (t + 2 * h, 0.04), (t + 3 * h, 0.05), (t + 20 * h, 0.06)]
    highs = [(t + 0.5 * h, 0.15), (t + 2.5 * h, 0.12), (t + 4 * h, 0.09)]
    eng.flow_reach = lambda now: {"Y": {"buy": [(tb, hi, hi - f) for tb, hi in highs],
                                        "dump": [(td, lo, f - lo) for td, lo in lows]}}
    ms = make_state(make_fv(f), bids=[(0.005, 1)], asks=[(0.3, 1)], ex="Y")
    r = eng.cheap_reach(ms, t + 21 * h)
    ref = _brute(f, lows, highs, "bid")
    assert r[5] and (r[0], r[1]) == (pytest.approx(ref[1]), pytest.approx(ref[2]))
    assert catcher.cheap_open(ms, cfg, r)[0].price == pytest.approx(ref[1])
    # no buy sweep ever follows a dump: the exit never comes -> no bid (the median levels stay for exits)
    eng2 = engine0(cfg, tmp_path / "2")
    eng2.flow_reach = lambda now: {"Y": {"buy": [(t - h, 0.15, 0.13)], "dump": [(td, lo, f - lo) for td, lo in lows]}}
    r2 = eng2.cheap_reach(ms, t + 21 * h)
    assert r2[5] is False and catcher.cheap_open(ms, cfg, r2) == []
    # the NO side of a high-FV market, mirrored
    g = 0.97
    hl = [(t, 0.99), (t + h, 0.985), (t + 2 * h, 0.98)]
    ll = [(t + 0.5 * h, 0.85), (t + 1.5 * h, 0.88), (t + 30 * h, 0.80)]
    eng3 = engine0(cfg, tmp_path / "3")
    eng3.flow_reach = lambda now: {"N": {"buy": [(tb, hi, hi - g) for tb, hi in hl], "dump": [(td, lo, g - lo) for td, lo in ll]}}
    hi_ms = make_state(make_fv(g), bids=[(0.70, 1)], asks=[(0.995, 1)], ex="N")
    r3 = eng3.cheap_reach(hi_ms, t + 31 * h)
    ref3 = _brute(g, ll, hl, "ask")
    assert r3[5] and (r3[0], r3[1]) == (pytest.approx(ref3[1]), pytest.approx(ref3[2]))


def test_bl_held_stock_keeps_its_exit(cfg, tmp_path):
    _a4(cfg)
    cfg.catcher.cheap_keep_exits = True
    rest = make_state(make_fv(0.026), bids=[(0.02, 5_000)], asks=[(0.06, 5_000)], position=10_000, avg_cost=0.045,
                      orders=[make_order("C1", "ask", 0.115, 10_000)],
                      meta={"C1": QuoteMeta("C1", "ask", 0.115, 10_000, 0.026, strategy="unwind:cheap")})
    # a new ask level (0.13) does not move the resting exit while it is valid (>= cost + 0.03, not crossing)
    assert unwind.generate(rest, cfg, live=False, cheap={"flow": (0.045, 0.13, 10, 4), "fit": None}) == []
    cfg.catcher.cheap_keep_exits = False
    out = unwind.generate(rest, cfg, live=False, cheap={"flow": (0.045, 0.13, 10, 4), "fit": None})
    assert [i.price for i in out if i.kind == "quote"] == [pytest.approx(0.13)]


def test_bl_cap_grows_with_proof_and_alerts_each_step(cfg, tmp_path):
    _a4(cfg)
    c = cfg.catcher
    c.cheap_cap_base_pct, c.cheap_cap_step_pct, c.cheap_cap_step_profit = 15.0, 5.0, 1000.0
    c.cheap_cap_max_pct, c.cheap_cap_min_pct = 30.0, 5.0
    eng = engine0(cfg, tmp_path)
    now = 1_801_000_000.0
    for realized, want in ((0.0, 15.0), (999.0, 15.0), (2_000.0, 25.0), (5_000.0, 30.0), (-1_500.0, 10.0), (-9_000.0, 5.0)):
        eng.cheap_realized = lambda r=realized: r
        assert eng.cheap_cap(100_000.0, now, 0.0, {}, {})["total_pct"] == want
    c.cheap_total_pct = 20.0  # SIGCUP_CHEAP_CAP_PCT / the config stays the ceiling
    eng.cheap_realized = lambda: 5_000.0
    assert eng.cheap_cap(100_000.0, now, 0.0, {}, {})["total_pct"] == 20.0
    msgs = [r["msg"] for r in eng.store.query("SELECT msg FROM events_log WHERE msg LIKE 'cheap-side cap:%' ORDER BY id")]
    assert len(msgs) == 6 and "now 15%" in msgs[0] and "(was 30%)" in msgs[3]  # one line per step, none when unchanged


# ---------------------------------------------------------------- 10-02 three-hour orders, step 3: dead cash
def test_s3_dead_stock_released_to_six_points_budget_from_realized(cfg, tmp_path):
    on(cfg)
    u = cfg.unwind
    u.release_free_cash_pct, u.release_max_below_fv_pts, u.release_dead_band_pts, u.release_dead_hours = 30.0, 4.0, 6.0, 6.0
    u.release_budget_frac, u.release_budget_hours, u.release_budget_min, u.release_budget_max = 0.5, 3.0, 1200.0, 2000.0
    u.release_min_cash = 0.0
    cfg.catcher.cheap_fv = 0.10
    eng = engine0(cfg, tmp_path)
    _fe(eng)
    now = 1_801_000_000.0

    def held(ex, f, bid):
        ms = make_state(make_fv(f), bids=[(bid, 50_000)], asks=[(f + 0.10, 1_000)], position=10_000, avg_cost=f,
                        mid=f"m{ex}", ex=ex, orders=[make_order(f"X{ex}", "ask", f + 0.05, 10_000, ex=ex)],
                        meta={f"X{ex}": QuoteMeta(f"X{ex}", "ask", f + 0.05, 10_000, f, strategy="unwind:reach")})
        return ms

    dead, fresh, cheap = held("D", 0.50, 0.445), held("F", 0.50, 0.445), held("C", 0.05, 0.005)
    states = {ms.market_id: ms for ms in (dead, fresh, cheap)}
    eng._ages = {"D": 7 * 3600.0, "F": 7 * 3600.0, "C": 7 * 3600.0}
    eng.store.execute("INSERT INTO fill_edges(fill_id,ts,exchange_id,market_id,side,price,qty,fv,edge,rule) "
                      "VALUES('a',?,'D','mD','buy',0.5,10000,0.5,0,'catcher:wall-b: x')", (now - 8 * 3600,))
    eng.store.execute("INSERT INTO fill_edges(fill_id,ts,exchange_id,market_id,side,price,qty,fv,edge,rule) "
                      "VALUES('b',?,'F','mF','buy',0.5,10000,0.5,0,'catcher:wall-b: x')", (now - 3600,))
    assert eng.dead_stock(states, now) == {"D"}  # F filled an hour ago; C is cheap-side stock
    # the budget: half the realized cash profit of the previous 3 hours, 1,200 .. 2,000
    def realized(delta):
        eng.store.execute("DELETE FROM t_portfolio")
        eng.store.execute("INSERT INTO t_portfolio(ts, cash, account_value, holdings_value, unrealized) VALUES(?, 0, ?, 0, 0)",
                          (now - 3 * 3600 - 60, 100_000.0))
        eng.store.execute("INSERT INTO t_portfolio(ts, cash, account_value, holdings_value, unrealized) VALUES(?, 0, ?, 0, 0)",
                          (now - 60, 100_000.0 + delta))
    for delta, want in ((3_000.0, 1_500.0), (1_000.0, 1_200.0), (10_000.0, 2_000.0)):
        realized(delta)
        assert eng.release_budget(now) == want
    # the release: the dead market's bid 5.5 pts under FV is in reach (6-pt band); the fresh one's is not (4 pts)
    realized(10_000.0)
    eng._swept_wall_short = 50_000.0
    out = eng.release(states, 100_000.0, 1_000.0, now)
    assert {i.exchange_id for i in out} == {"D"} and all(i.price == pytest.approx(0.445) for i in out)


def test_am3_release_sells_only_the_slow_book_when_a_fast_book_bid_is_unfunded(cfg, tmp_path):
    """Amendment item 3: the release runs whenever a fast-book bid is unfunded (not on the free-cash share), for at
    most what the fast book lacks, at FV - 0.04 or better, 2,000 an hour - and sells only the slow book's lots."""
    from sigcup import ledger

    on(cfg)
    u = cfg.unwind
    u.release_fast, u.release_max_below_fv_pts, u.release_dead_band_pts = True, 4.0, 0.0
    u.release_budget_frac, u.release_giveaway_budget, u.release_min_cash = 0.0, 2000.0, 0.0
    u.release_free_cash_pct = 0.0
    cfg.catcher.cheap_fv = 0.10
    eng = engine0(cfg, tmp_path)
    _fe(eng)
    now = 1_801_000_000.0
    ledger.ensure(eng.store)

    def held(ex, q, origin):
        eng.store.execute("INSERT INTO lot_ledger(lot_id, exchange_id, side, entry, opened_at, q_first, q_now, first_seen, "
                          "last_seen, gone_at, origin, order_id) VALUES(?,?,'YES',0.5,0,?,?,0,0,NULL,?,'o')",
                          (ex, ex, q, q, origin))
        return make_state(make_fv(0.50), bids=[(0.47, 50_000)], asks=[(0.60, 1_000)], position=10_000, avg_cost=0.5,
                          mid=f"m{ex}", ex=ex)

    w, r = held("W", 6_000, "catcher:wall-b"), held("R", 10_000, "catcher:wall-rb0.460")
    states = {ms.market_id: ms for ms in (w, r)}
    eng._fast_short = 0.0
    assert eng.release(states, 100_000.0, 50_000.0, now) == []  # every fast-book bid funded: no release
    eng._fast_short = 50_000.0
    out = eng.release(states, 100_000.0, 50_000.0, now)
    # W: only its 6,000 wall shares (the rest of the position is round-trip stock); R (round-trip stock): none
    assert [(i.exchange_id, i.side, i.price, i.qty) for i in out] == [("W", "ask", pytest.approx(0.47), 6_000)]
    eng._fast_short = 940.0  # the fast book lacks 940: 2,000 shares at 0.47 free it
    eng._release_pending = []
    out = eng.release(states, 100_000.0, 50_000.0, now)
    assert [(i.exchange_id, i.qty) for i in out] == [("W", 2_000)]


# ---------------------------------------------------------------- 10-02 three-hour orders, step 4: flow takes
def test_s4_flow_takes_on_the_bracket_inside_the_caps(cfg, tmp_path):
    import time as _t

    _a4(cfg)
    c = cfg.catcher
    c.cheap_bid_rule, c.flow_take_min_edge, c.flow_take_pct, c.flow_take_hour_pct = "exit12", 0.01, 1.0, 3.0
    eng = engine0(cfg, tmp_path)
    now = _t.time()
    eng._cheap_cap = {"cap_total": 30_000.0, "cap_market": 4_000.0, "inventory_cost": 5_000.0}
    eng._cheap_used_ex = {"Y": 3_500.0}
    eng.cheap_reach = lambda ms, n: ((0.03, 0.12, 5, 5, 0.6, True, 0.8) if ms.exchange_id == "Y"
                                     else (0.82, 0.96, 5, 5, 0.6, True, 0.7) if ms.exchange_id == "N"
                                     else (0.03, 0.12, 5, 5, None, False, None))
    y = make_state(make_fv(0.02), bids=[(0.01, 1_000)], asks=[(0.05, 100_000), (0.10, 50_000)], mid="mY", ex="Y")
    z = make_state(make_fv(0.02), bids=[(0.01, 1_000)], asks=[(0.05, 100_000)], mid="mZ", ex="Z")  # not bid: no take
    n = make_state(make_fv(0.97), bids=[(0.95, 50_000)], asks=[(0.99, 1_000)], mid="mN", ex="N")
    out = eng.flow_takes({"mY": y, "mZ": z, "mN": n}, 100_000.0, 50_000.0, now)
    got = {i.exchange_id: (i.side, i.price, i.qty) for i in out}
    # Y: 0.8 x (0.12 - 0.05) - 0.2 x (0.05 - 0.02) = 0.05 >= 0.01 (0.10 is inside the 0.03 spread); room 500 at 4%
    assert got["Y"] == ("bid", pytest.approx(0.05), 10_000)
    # N: 0.7 x (0.95 - 0.82) - 0.3 x (0.97 - 0.95) > 0.01: sell YES at 0.95 (NO at 0.05), 1% of bankroll = 1,000
    assert got["N"] == ("ask", pytest.approx(0.95), 20_000) and "Z" not in got
    # the hour's 3%: 2,900 already sent -> 100 left
    eng.store.execute("INSERT INTO intents(intent_id, ts, strategy, kind, side, price, qty, status) VALUES('f1', ?, "
                      "'taker:flow', 'take', 'bid', 0.05, 58000, 'sent')", (now - 600,))
    out = eng.flow_takes({"mY": y}, 100_000.0, 50_000.0, now)
    assert [(i.exchange_id, i.qty) for i in out] == [("Y", 2_000)]
    c.flow_take_min_edge = 0.0
    assert eng.flow_takes({"mY": y}, 100_000.0, 50_000.0, now) == []


def test_pr3_flow_takes_proof_gate_and_the_other_side_guard(cfg, tmp_path):
    """Post-report item 3 / amendment item 4: no new flow takes while the open flow-take stock (lot ledger) is over
    10% of bankroll, until 5 profitable round trips closed; then 2% a take, 10% an hour. A market where we hold the
    other side gets no take (it would close that stock, as in 840 on 10-02)."""
    import time as _t

    from sigcup import ledger

    _a4(cfg)
    c = cfg.catcher
    c.cheap_bid_rule, c.flow_take_min_edge, c.flow_take_pct, c.flow_take_hour_pct = "exit12", 0.01, 1.0, 3.0
    c.flow_take_gate_pct, c.flow_take_proof_trips, c.flow_take_pct_proven, c.flow_take_hour_pct_proven = 10.0, 5, 2.0, 10.0
    eng = engine0(cfg, tmp_path)
    now = _t.time()
    eng._cheap_cap = {"cap_total": 60_000.0, "cap_market": 10_000.0, "inventory_cost": 5_000.0}
    eng._cheap_used_ex = {}
    eng.cheap_reach = lambda ms, n: (0.03, 0.12, 5, 5, 0.6, True, 0.8)
    y = make_state(make_fv(0.02), bids=[(0.01, 1_000)], asks=[(0.05, 1_000_000)], mid="mY", ex="Y")
    ledger.ensure(eng.store)

    def lot(lid, oid, q, entry, gone=None, ex="Y"):
        eng.store.execute("INSERT INTO lot_ledger(lot_id, exchange_id, side, entry, opened_at, q_first, q_now, first_seen, "
                          "last_seen, gone_at, origin, order_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                          (lid, ex, "YES", entry, now - 7200, q, 0 if gone else q, now - 7000, now - 3600, gone,
                           "taker:flow", oid))

    lot("L1", "o1", 220_000, 0.05)  # 11,000 open at cost: over 10% of 100,000
    eng.store.execute("CREATE TABLE IF NOT EXISTS fill_edges (fill_id TEXT PRIMARY KEY, ts REAL, exchange_id TEXT, "
                      "market_id TEXT, side TEXT, price REAL, qty REAL, fv REAL, edge REAL, rule TEXT, locked REAL)")
    assert eng.flow_takes({"mY": y}, 100_000.0, 50_000.0, now) == []
    assert eng._flow_proof["held"] and not eng._flow_proof["proven"]
    # five takes closed, each sold at 0.12 over a 0.05 entry
    for k in range(5):
        lot(f"C{k}", f"c{k}", 1_000, 0.05, gone=now - 1800, ex=f"X{k}")
        eng.store.execute("INSERT INTO fill_edges(fill_id, ts, exchange_id, market_id, side, price, qty, fv, edge, rule) "
                          "VALUES(?,?,?,?,?,?,?,?,?,?)", (f"f{k}", now - 1900, f"X{k}", "m", "sell", 0.12, 1_000, 0.02,
                                                          100.0, "unwind:cheap: x"))
    eng._flow_proof = None
    out = eng.flow_takes({"mY": y}, 100_000.0, 50_000.0, now)
    assert eng._flow_proof["proven"] and eng._flow_proof["profitable"] == 5
    assert [(i.exchange_id, i.qty) for i in out] == [("Y", 40_000)]  # 2% of bankroll = 2,000 at 0.05
    assert eng.store.one("SELECT COUNT(*) n FROM events_log WHERE msg LIKE 'flow takes proven%'")["n"] == 1
    # the other side held here: no take
    y2 = make_state(make_fv(0.02), bids=[(0.01, 1_000)], asks=[(0.05, 1_000_000)], mid="mY", ex="Y", position=-500,
                    avg_cost=0.97)
    assert eng.flow_takes({"mY": y2}, 100_000.0, 50_000.0, now) == []



def test_s6_held_back_take_keeps_the_closes_a3_would_have_cancelled(cfg, tmp_path):
    from sigcup.strategies.base import Intent

    eng = engine0(cfg, tmp_path)
    ms = make_state(make_fv(0.90), bids=[(0.80, 5_000)], asks=[(0.99, 5_000)], ex="9", position=1_000,
                    orders=[make_order("B1", "bid", 0.86, 1_000, ex="9"), make_order("A1", "ask", 0.95, 1_000, ex="9")])
    take = Intent("taker:flow", ms.market_id, "9", kind="take", side="ask", price=0.85, qty=500, cancel_order_ids=["A1"])
    out = eng.no_self_cross([take], {ms.market_id: ms})
    assert out == []  # the take would meet our own 0.86 bid: held back, and our resting close A1 stays
    q = Intent("unwind:exit", ms.market_id, "9", kind="quote", side="ask", price=0.85, qty=500, cancel_order_ids=["A1"])
    assert [i.cancel_order_ids for i in eng.no_self_cross([q], {ms.market_id: ms}) if i.kind == "cancel"] == [["A1"]]


def test_p3_qp_one_tick_better_than_the_largest_wall_at_or_better_than_our_price(cfg):
    """Overnight Phase 3: queue priority - the largest resting wall on our side (0.42, 300k) sits better than the
    round trip's plain bid (0.40): bid one tick better (0.425), tagged wall-rq; off -> the plain price."""
    c = cfg.catcher
    c.queue_priority, c.qp_min_spread = True, 0.015
    reach = (0.40, 0.50, 8, 8, 0.5, True, 0.6)
    ms = make_state(make_fv(0.45), bids=[(0.44, 2_000), (0.42, 300_000), (0.38, 5_000)], asks=[(0.52, 5_000)], ex="M")
    lv = catcher.rt_open(ms, cfg, reach, "bid", qp=True)
    assert len(lv) == 1 and lv[0].price == pytest.approx(0.425) and lv[0].tag == "catcher:wall-rqb0.425"
    assert "queue priority" in lv[0].note and "300,000-share wall at 0.420" in lv[0].note
    lv = catcher.rt_open(ms, cfg, reach, "bid", qp=False)
    assert lv[0].price == pytest.approx(0.40) and lv[0].tag == "catcher:wall-rb0.400"
    # the cheap side's order too (catcher:wall-cq*): YES cheap at FV 0.10, the wall 0.06 above the plain 0.05
    c.cheap_fv = 0.15
    ms2 = make_state(make_fv(0.10), bids=[(0.06, 400_000), (0.04, 9_000)], asks=[(0.14, 5_000)], ex="C")
    lv = catcher.cheap_open(ms2, cfg, (0.05, 0.12, 6, 6, 0.4, True, 0.5), qp=True)
    assert len(lv) == 1 and lv[0].price == pytest.approx(0.065) and lv[0].tag == "catcher:wall-cqb0.065"


def test_p3_qp_wall_behind_us_or_no_depth_keeps_the_plain_price(cfg):
    c = cfg.catcher
    c.queue_priority = True
    reach = (0.40, 0.50, 8, 8, 0.5, True, 0.6)
    ms = make_state(make_fv(0.45), bids=[(0.41, 2_000), (0.35, 300_000)], asks=[(0.52, 5_000)], ex="M")
    assert catcher.rt_open(ms, cfg, reach, "bid", qp=True)[0].price == pytest.approx(0.40)  # the wall is behind us
    ms = make_state(make_fv(0.45), bids=[(0.42, 300_000)], asks=[(0.52, 5_000)], ex="M")
    ms.book_ex_own.source = "top-only-ex-own"  # a top-only view does not show the walls
    assert catcher.rt_open(ms, cfg, reach, "bid", qp=True)[0].price == pytest.approx(0.40)


def test_p3_qp_needs_the_spread_and_a_positive_bracket(cfg):
    c = cfg.catcher
    c.queue_priority, c.qp_min_spread = True, 0.015
    # under 0.015 to the exit: the wall at 0.43 -> 0.435, exit 0.44
    ms = make_state(make_fv(0.45), bids=[(0.43, 300_000)], asks=[(0.52, 5_000)], ex="M")
    assert catcher.rt_open(ms, cfg, (0.40, 0.44, 8, 8, 0.5, True, 0.6), "bid", qp=True)[0].price == pytest.approx(0.40)
    # under 0.015 to the other side's best: 0.435 vs an ask at 0.445
    ms = make_state(make_fv(0.45), bids=[(0.43, 300_000)], asks=[(0.445, 5_000)], ex="M")
    assert catcher.rt_open(ms, cfg, (0.40, 0.50, 8, 8, 0.5, True, 0.6), "bid", qp=True)[0].price == pytest.approx(0.40)
    # the bracket not positive at the new price: FV 0.30, p 0.30 - 0.3 x 0.025 - 0.7 x (0.475 - 0.30) < 0
    ms = make_state(make_fv(0.30), bids=[(0.47, 300_000)], asks=[(0.55, 5_000)], ex="M")
    assert catcher.rt_open(ms, cfg, (0.40, 0.50, 8, 8, 0.5, True, 0.30), "bid", qp=True)[0].price == pytest.approx(0.40)
    # an offer mirrored: the largest ask wall 0.58 under our plain 0.60 -> 0.575 (exit 0.50, best bid 0.52)
    ms = make_state(make_fv(0.55), bids=[(0.52, 5_000)], asks=[(0.56, 1_000), (0.58, 250_000)], ex="M")
    lv = catcher.rt_open(ms, cfg, (0.50, 0.60, 8, 8, 0.5, True, 0.6), "ask", qp=True)
    assert lv[0].price == pytest.approx(0.575) and lv[0].tag == "catcher:wall-rqa0.575"


def test_p3_qp_engine_skips_markets_the_tuning_loop_reverted(cfg, tmp_path):
    """Phase 3/6: kv 'qp' {"revert": [...]} - those markets keep the plain price."""
    import json as _json

    _a4(cfg)
    c = cfg.catcher
    c.cheap_bid_market_pct, c.cheap_bid_total_pct, c.cheap_market_pct, c.cheap_total_pct = 5.0, 0.0, 10.0, 75.0
    c.round_trip, c.rt_min_p, c.slow_book_off, c.queue_priority = True, 0.30, True, True
    now = 1_801_000_000.0
    eng = _item3_engine(cfg, tmp_path, {})
    eng.rt_reach = lambda ms, n: {"bid": (0.40, 0.50, 8, 8, 0.5, True, 0.6)}
    m = make_state(make_fv(0.45), bids=[(0.42, 300_000)], asks=[(0.52, 5_000)], mid="mM", ex="M")
    m.race_key = "rM"
    out = eng._catchers({"mM": m}, 100_000.0, False, now, cash=500_000.0)
    q = [i for i in out if i.kind == "quote"]
    assert len(q) == 1 and q[0].price == pytest.approx(0.425) and q[0].strategy == "catcher:wall-rqb0.425"
    eng.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('qp', ?, ?)",
                      (_json.dumps({"revert": ["M"]}), now))
    eng._qp_rev = None
    out = eng._catchers({"mM": m}, 100_000.0, False, now + 120, cash=500_000.0)
    q = [i for i in out if i.kind == "quote"]
    assert len(q) == 1 and q[0].price == pytest.approx(0.40) and q[0].strategy == "catcher:wall-rb0.400"


def test_p4_deep_entries_may_fill_a_market_to_the_deep_cap(cfg, tmp_path):
    """Overnight Phase 4: a fast-book entry deep_pts+ under FV may fill the market's stock to deep_market_pct (30%)
    where an ordinary one stops at the held cap (cheap_market_pct)."""
    from sigcup import ledger

    _a4(cfg)
    c = cfg.catcher
    c.cheap_bid_market_pct, c.cheap_bid_total_pct, c.cheap_market_pct, c.cheap_total_pct = 5.0, 0.0, 10.0, 90.0
    c.round_trip, c.rt_min_p, c.slow_book_off = True, 0.30, True
    now = 1_801_000_000.0
    eng = _item3_engine(cfg, tmp_path, {})
    ledger.ensure(eng.store)
    rts = {"M": {"bid": (0.46, 0.60, 8, 8, 0.5, True, 0.6)}}
    eng.rt_reach = lambda ms, n: rts.get(ms.exchange_id)
    m = make_state(make_fv(0.55), bids=[(0.44, 5_000)], asks=[(0.62, 5_000)], mid="mM", ex="M", position=16_000,
                   avg_cost=0.75)  # 12,000 of round-trip stock: over the 10% held cap
    m.race_key = "rM"
    out = eng._catchers({"mM": m}, 100_000.0, False, now, cash=500_000.0)
    assert not [i for i in out if i.kind == "quote" and i.exchange_id == "M"]  # off: the held cap stops it
    c.deep_market_pct, c.deep_pts = 30.0, 5.0
    eng._slow_lots = None
    out = eng._catchers({"mM": m}, 100_000.0, False, now, cash=500_000.0)
    q = [i for i in out if i.kind == "quote" and i.exchange_id == "M"]
    assert len(q) == 1 and q[0].price == pytest.approx(0.46) and abs(q[0].qty * 0.46 - 5_000) <= 1  # 9 pts under FV
    # an entry under 5 pts below FV keeps the ordinary held cap
    rts["M"]["bid"] = (0.52, 0.60, 8, 8, 0.5, True, 0.6)
    eng._slow_lots = None
    out = eng._catchers({"mM": m}, 100_000.0, False, now + 1, cash=500_000.0)
    assert not [i for i in out if i.kind == "quote" and i.exchange_id == "M"]


def test_p4_deep_lots_six_hours_old_sell_into_the_best_bid_at_cost_plus_a_point(cfg):
    from sigcup.strategies import unwind as uw

    _item3(cfg)
    cfg.catcher.cheap_recovery_exits = True
    uw._DEEP_TAKEN.clear()
    ms = make_state(make_fv(0.97), bids=[(0.93, 3_000), (0.92, 9_000)], asks=[(0.99, 5_000)], position=10_000,
                    avg_cost=0.90, ex="D")
    rec = {"px": 0.985, "p": 0.5, "q_old": 0.0, "q_aged": 10_000, "stale": False, "hold_s": 10_800.0,
           "now": 1_801_000_000.0, "q_deep": 6_000, "c_deep": 0.90, "deep_lock": 0.01}
    out = unwind.generate(ms, cfg, live=False, cheap={"flow": (0.90, 0.99), "rt": True, "recover": rec})
    t = [i for i in out if i.kind == "take"]
    assert len(t) == 1 and t[0].strategy == "unwind:cheap-deep" and t[0].side == "ask"
    assert t[0].price == pytest.approx(0.93) and t[0].qty == 3_000  # the best bid only (0.93 >= 0.90 + 0.01)
    rest = [i for i in out if i.kind == "quote"]
    assert sum(i.qty for i in rest) == 7_000  # the closes cover what is left
    # within the minute: no second sale (the position must show the first)
    out = unwind.generate(ms, cfg, live=False, cheap={"flow": (0.90, 0.99), "rt": True, "recover": dict(rec, now=1_801_000_030.0)})
    assert not [i for i in out if i.kind == "take"]
    # the best bid under cost + 0.01: no sale
    uw._DEEP_TAKEN.clear()
    ms = make_state(make_fv(0.97), bids=[(0.905, 3_000)], asks=[(0.99, 5_000)], position=10_000, avg_cost=0.90, ex="D")
    out = unwind.generate(ms, cfg, live=False, cheap={"flow": (0.90, 0.99), "rt": True, "recover": rec})
    assert not [i for i in out if i.kind == "take"]
    # NO stock mirrored: NO bought at 0.10 (YES 0.90) - YES bought back at the best ask <= 1 - 0.10 - 0.01 = 0.89
    ms = make_state(make_fv(0.03), bids=[(0.01, 5_000)], asks=[(0.05, 4_000), (0.06, 9_000)], position=-8_000,
                    avg_cost=0.80, ex="N")
    rec_n = dict(rec, px=0.02, q_aged=8_000, q_deep=8_000, c_deep=0.80)
    out = unwind.generate(ms, cfg, live=False, cheap={"flow": (0.01, 0.10), "rt": True, "recover": rec_n})
    t = [i for i in out if i.kind == "take"]
    assert len(t) == 1 and t[0].side == "bid" and t[0].price == pytest.approx(0.05) and t[0].qty == 4_000


def test_p4_deep_lots_from_the_ledger_and_the_fv_when_they_opened(cfg, tmp_path):
    from sigcup import ledger

    cfg.catcher.deep_market_pct, cfg.catcher.deep_pts, cfg.catcher.deep_sell_h = 30.0, 5.0, 6.0
    eng = engine0(cfg, tmp_path)
    ledger.ensure(eng.store)
    now = 1_801_000_000.0
    ms = make_state(make_fv(0.97), mid="mD", ex="D")
    for ts, fv in ((now - 8 * 3600 - 60, 0.97), (now - 7 * 3600, 0.95)):
        eng.store.execute("INSERT INTO fv_log(ts, market_id, fv) VALUES(?, 'mD', ?)", (ts, fv))
    rows = [("a", "YES", 0.90, now - 8 * 3600, 4_000, "catcher:wall-rb0.900"),   # 7 pts under 0.97: deep, 8 h
            ("b", "YES", 0.94, now - 8 * 3600, 2_000, "catcher:wall-rb0.940"),   # 3 pts under: not deep
            ("c", "YES", 0.88, now - 2 * 3600, 3_000, "catcher:wall-rb0.880"),   # deep but 2 h old
            ("d", "YES", 0.85, now - 8 * 3600, 5_000, "catcher:wall-b")]         # an old wall lot: not fast
    for lid, sd, e, op, q, orig in rows:
        eng.store.execute("INSERT INTO lot_ledger(lot_id, exchange_id, side, entry, opened_at, q_first, q_now, first_seen, "
                          "last_seen, gone_at, origin, order_id) VALUES(?, 'D', ?, ?, ?, ?, ?, 0, 0, NULL, ?, '')",
                          (lid, sd, e, op, q, q, orig))
    d = eng.deep_lots({"mD": ms}, now)
    assert set(d) == {("D", "YES")} and d[("D", "YES")][0] == pytest.approx(4_000) and d[("D", "YES")][1] == pytest.approx(0.90)
    cfg.catcher.deep_market_pct = 0.0
    assert eng.deep_lots({"mD": ms}, now) == {}


def test_m2_caps_split_stock_bought_above_and_under_fv(cfg, tmp_path):
    """10-03 morning item 2: the 90% cap counts only stock bought above FV; stock bought under FV has its own 50% cap.
    60k of round-trip stock bought under FV fills the 50% cap: a new under-FV round-trip bid stops, an above-FV
    cheap-side bid still goes out; with the split off, one cap counts all (60k < the 75k trim) and both go out."""
    from sigcup import ledger

    _a4(cfg)
    c = cfg.catcher
    c.cheap_bid_market_pct, c.cheap_bid_total_pct, c.cheap_market_pct, c.cheap_total_pct = 5.0, 0.0, 70.0, 90.0
    c.round_trip, c.rt_min_p, c.slow_book_off, c.cheap_fv = True, 0.30, True, 0.10
    now = 1_801_000_000.0
    eng = _item3_engine(cfg, tmp_path, {"C": (0.07, 0.15, 6, 6, 0.5, True, 0.5)})
    ledger.ensure(eng.store)
    eng.rt_reach = lambda ms, n: {"bid": (0.46, 0.56, 8, 8, 0.5, True, 0.6)} if ms.exchange_id == "N" else None
    m = make_state(make_fv(0.45), bids=[(0.30, 5_000)], asks=[(0.60, 5_000)], mid="mM", ex="M", position=150_000,
                   avg_cost=0.40)
    n = make_state(make_fv(0.50), bids=[(0.40, 5_000)], asks=[(0.60, 5_000)], mid="mN", ex="N")
    cc_ = make_state(make_fv(0.05), bids=[(0.03, 5_000)], asks=[(0.12, 5_000)], mid="mC", ex="C")
    for ms, rk in ((m, "rM"), (n, "rN"), (cc_, "rC")):
        ms.race_key = rk
    states = {"mM": m, "mN": n, "mC": cc_}
    eng.store.execute("INSERT INTO fv_log(ts, market_id, fv) VALUES(?, 'mM', 0.45)", (now - 3700,))
    eng.store.execute("INSERT INTO lot_ledger(lot_id, exchange_id, side, entry, opened_at, q_first, q_now, first_seen, "
                      "last_seen, gone_at, origin, order_id) VALUES('L1','M','YES',0.40,?,150000,150000,0,0,NULL,"
                      "'catcher:wall-rb0.400','o1')", (now - 3600,))
    c.under_fv_cap_pct = 50.0
    out = eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    q = {i.exchange_id: i for i in out if i.kind == "quote"}
    assert "N" not in q  # under FV (0.46 < 0.50): the 50% cap is full
    assert "C" in q and q["C"].price == pytest.approx(0.07) and abs(q["C"].qty * 0.07 - 5_000) <= 1  # above FV
    sp = eng._cheap_cap["split"]
    assert sp["under"]["used"] == pytest.approx(60_000) and sp["under"]["stop"] and sp["above"]["used"] == pytest.approx(0)
    c.under_fv_cap_pct = 0.0
    eng._fv_split = None
    out = eng._catchers(states, 100_000.0, False, now + 1, cash=500_000.0)
    q = {i.exchange_id: i for i in out if i.kind == "quote"}
    assert "N" in q and "C" in q and "split" not in eng._cheap_cap


def test_m1_cheap_side_entries_use_the_12_hour_horizon(cfg, tmp_path):
    """10-03 morning item 1: a dump followed 5 h later by a buy sweep - no bracket on the 3-hour horizon (round trips),
    a positive one on the cheap side's 12 hours."""
    cfg.catcher.cheap_exit_hours = 3.0
    eng = engine0(cfg, tmp_path)
    ms = make_state(make_fv(0.05), ex="C")
    t0 = 1_801_000_000.0
    dumps = [(t0 + k * 600.0, 20_000, 0.02) for k in range(4)]  # (ts, size, distance past FV): lows 0.03
    buys = [(t0 + 5 * 3600.0 + k * 600.0, 20_000, 0.10) for k in range(4)]  # highs 0.15, 5 h after
    r3 = eng._cheap_exit12(ms, 0.05, buys, dumps, 0.03, 0.15, side="bid")
    r12 = eng._cheap_exit12(ms, 0.05, buys, dumps, 0.03, 0.15, side="bid", hours=12.0)
    assert not r3[5] and r12[5] and r12[6] == pytest.approx(1.0) and r12[0] <= 0.03 + 1e-9


def _m1_engine(cfg, tmp_path, cash):
    from sigcup import ledger

    _a4(cfg)
    c = cfg.catcher
    c.cheap_bid_market_pct, c.cheap_bid_total_pct, c.cheap_market_pct, c.cheap_total_pct = 5.0, 0.0, 90.0, 90.0
    c.round_trip, c.rt_min_p, c.slow_book_off, c.cheap_fv = True, 0.30, True, 0.10
    c.under_fv_cap_pct, c.resting_cash_multiple, c.reserve_pct = 50.0, 1.0, 0.0
    now = 1_801_000_000.0
    eng = _item3_engine(cfg, tmp_path, {"C": (0.07, 0.15, 6, 6, 0.5, True, 0.5)})
    ledger.ensure(eng.store)
    eng.rt_reach = lambda ms, n: {"bid": (0.46, 0.56, 20, 20, 0.6, True, 0.6)} if ms.exchange_id == "N" else None
    a = make_state(make_fv(0.30), bids=[(0.20, 5_000)], asks=[(0.40, 5_000)], mid="mA", ex="A", position=260_000,
                   avg_cost=0.33)  # 85.8k of stock bought above FV (0.33 > 0.30): the 90% cap's trim (75k) is passed
    n = make_state(make_fv(0.50), bids=[(0.40, 5_000)], asks=[(0.60, 5_000)], mid="mN", ex="N")
    cm = make_state(make_fv(0.05), bids=[(0.03, 5_000)], asks=[(0.12, 5_000)], mid="mC", ex="C")
    for ms, rk in ((a, "rA"), (n, "rN"), (cm, "rC")):
        ms.race_key = rk
    eng.store.execute("INSERT INTO fv_log(ts, market_id, fv) VALUES(?, 'mA', 0.30)", (now - 3700,))
    eng.store.execute("INSERT INTO lot_ledger(lot_id, exchange_id, side, entry, opened_at, q_first, q_now, first_seen, "
                      "last_seen, gone_at, origin, order_id) VALUES('LA','A','YES',0.33,?,260000,260000,0,0,NULL,"
                      "'catcher:wall-rb0.330','oa')", (now - 3600,))
    return eng, {"mA": a, "mN": n, "mC": cm}, now


def test_m1_cheap_bids_untrimmed_under_the_30pct_floor(cfg, tmp_path):
    """Item 1: the 90% cap's trim limits above-FV bids to the room left (90k - 85.8k = 4.2k); a cheap-side bid is not
    trimmed while the cheap side's own stock is under 30% of bankroll (here 0): its full 5% a market."""
    eng, states, now = _m1_engine(cfg, tmp_path, 500_000.0)
    c = cfg.catcher
    c.cheap_first, c.cheap_trim_floor_pct = True, 30.0
    out = eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    q = {i.exchange_id: i for i in out if i.kind == "quote"}
    assert "C" in q and abs(q["C"].qty * 0.07 - 5_000) <= 1
    assert eng._cheap_cap["cheap_side"]["exempt"] and eng._cheap_cap["split"]["above"]["trim"]
    c.cheap_trim_floor_pct = 0.0  # no floor: the trim cuts it to the room left
    eng._fv_split = None
    out = eng._catchers(states, 100_000.0, False, now + 1, cash=500_000.0)
    q = {i.exchange_id: i for i in out if i.kind == "quote"}
    assert "C" not in q or q["C"].qty * 0.07 <= 4_200 + 1


def test_m1_cheap_bids_funded_before_round_trips(cfg, tmp_path):
    """Item 1: with free cash for one order only, the cheap-side bid is funded first even though the round trip
    ranks higher (more two-way sweeps); without cheap_first the round trip takes the cash."""
    eng, states, now = _m1_engine(cfg, tmp_path, 5_200.0)
    states.pop("mA")  # (no trim here: funding order only)
    eng._fv_split = None
    c = cfg.catcher
    c.under_fv_cap_pct = 0.0
    c.cheap_first, c.cheap_trim_floor_pct = True, 30.0
    out = eng._catchers(states, 100_000.0, False, now, cash=5_200.0)
    q = {i.exchange_id: i for i in out if i.kind == "quote"}
    assert "C" in q and q["C"].qty * 0.07 >= 4_900 and ("N" not in q or q["N"].qty * 0.46 <= 300)
    assert eng._cheap_short <= 1.0
    c.cheap_first = False
    out = eng._catchers(states, 100_000.0, False, now + 1, cash=5_200.0)
    q = {i.exchange_id: i for i in out if i.kind == "quote"}
    assert "N" in q and q["N"].qty * 0.46 >= 4_900 and eng._cheap_short > 1_000


def test_m3_under_fv_stock_offers_one_tick_inside_the_best_ask(cfg):
    """10-03 morning item 3: the shares bought under FV close one tick inside the best opposite quote when that locks
    0.02+ over their cost (re-priced every loop); the rest keeps the reach exit; no room or too little lock -> the
    reach exit for all."""
    _item3(cfg)
    cfg.catcher.cheap_recovery_exits = True
    ms = make_state(make_fv(0.50), bids=[(0.47, 5_000)], asks=[(0.52, 5_000)], position=10_000, avg_cost=0.47, ex="M")
    fast = {"q": 6_000, "cost": 0.46, "lock": 0.02}
    out = unwind.generate(ms, cfg, live=False, cheap={"flow": (0.45, 0.58), "rt": True, "fast": fast})
    q = {i.strategy: i for i in out if i.kind == "quote"}
    assert q["unwind:cheap-fast"].side == "ask" and q["unwind:cheap-fast"].price == pytest.approx(0.515)
    assert q["unwind:cheap-fast"].qty == 6_000 and q["unwind:cheap"].qty == 4_000
    assert q["unwind:cheap"].price == pytest.approx(0.58)
    # a one-tick spread: no price inside it -> the reach exit for all
    ms1 = make_state(make_fv(0.50), bids=[(0.47, 5_000)], asks=[(0.475, 5_000)], position=10_000, avg_cost=0.47, ex="M")
    out = unwind.generate(ms1, cfg, live=False, cheap={"flow": (0.45, 0.58), "rt": True, "fast": fast})
    assert [i.qty for i in out if i.kind == "quote" and i.strategy == "unwind:cheap"] == [10_000]
    assert not [i for i in out if i.strategy == "unwind:cheap-fast"]
    # under 0.02 locked (cost 0.50: 0.515 locks 0.015) -> the reach exit
    out = unwind.generate(ms, cfg, live=False, cheap={"flow": (0.45, 0.58), "rt": True, "fast": dict(fast, cost=0.50)})
    assert not [i for i in out if i.strategy == "unwind:cheap-fast"]


def test_m3_no_stock_bids_one_tick_over_the_best_bid_and_follows_it(cfg):
    _item3(cfg)
    cfg.catcher.cheap_recovery_exits = True
    fast = {"q": 8_000, "cost": 0.45, "lock": 0.02}
    ms = make_state(make_fv(0.50), bids=[(0.45, 5_000)], asks=[(0.55, 5_000)], position=-8_000, avg_cost=0.45, ex="N")
    out = unwind.generate(ms, cfg, live=False, cheap={"flow": (0.42, 0.55), "rt": True, "fast": fast})
    f = [i for i in out if i.strategy == "unwind:cheap-fast"]
    assert len(f) == 1 and f[0].side == "bid" and f[0].price == pytest.approx(0.455) and f[0].qty == 8_000
    # our order rests at 0.455; the best bid moves up to 0.46 -> re-priced to 0.465 (the old one replaced)
    o = make_order("q1", "bid", 0.455, 8_000, ex="N")
    meta = {"q1": QuoteMeta("q1", "bid", 0.455, 8_000, 0.50, strategy="unwind:cheap-fast")}
    ms2 = make_state(make_fv(0.50), bids=[(0.46, 5_000), (0.455, 8_000)], asks=[(0.55, 5_000)], position=-8_000,
                     avg_cost=0.45, ex="N", orders=[o], meta=meta)
    out = unwind.generate(ms2, cfg, live=False, cheap={"flow": (0.42, 0.55), "rt": True, "fast": fast})
    f = [i for i in out if i.strategy == "unwind:cheap-fast" and i.kind == "quote"]
    assert len(f) == 1 and f[0].price == pytest.approx(0.465) and "q1" in (f[0].cancel_order_ids or [])
    # unchanged book: the resting one stays (no new order)
    ms3 = make_state(make_fv(0.50), bids=[(0.45, 5_000), (0.455, 8_000)], asks=[(0.55, 5_000)], position=-8_000,
                     avg_cost=0.45, ex="N", orders=[o], meta=meta)
    out = unwind.generate(ms3, cfg, live=False, cheap={"flow": (0.42, 0.55), "rt": True, "fast": fast})
    assert not [i for i in out if i.strategy == "unwind:cheap-fast" and i.kind == "quote"]


def _m4_engine(cfg, tmp_path, given=0.0):
    import json as _json

    cfg.unwind.noexit_fv_close, cfg.unwind.noexit_sell_pts, cfg.unwind.noexit_value_frac = True, 3.0, 0.25
    cfg.unwind.liq_giveaway_stop = 8_000.0
    eng = engine0(cfg, tmp_path)
    eng.store.conn.execute("CREATE TABLE IF NOT EXISTS fill_edges (fill_id TEXT PRIMARY KEY, ts REAL, exchange_id TEXT, "
                           "market_id TEXT, side TEXT, price REAL, qty REAL, fv REAL, edge REAL, rule TEXT, locked REAL)")
    now = 1_801_000_000.0
    eng.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('liquidation', ?, ?)",
                      (_json.dumps({"start": now - 7200, "stopped": False, "markets": {}}), now))
    if given:
        eng.store.execute("INSERT INTO fill_edges(fill_id, ts, exchange_id, rule, qty, edge) VALUES('g', ?, 'X', "
                          "'unwind:liquidate', 1, ?)", (now - 3600, -given))
    return eng, now


def test_m4_no_exit_stock_sold_only_while_a_cheap_bid_is_unfunded(cfg, tmp_path):
    """10-03 morning item 4: stock with no exit expected is sold at FV - min(0.03, a quarter of its value) or better,
    as much as the cheap side lacks in cash, only while a cheap-side bid is unfunded, once a minute a market."""
    eng, now = _m4_engine(cfg, tmp_path)
    ms = make_state(make_fv(0.40), bids=[(0.39, 3_000), (0.38, 10_000), (0.36, 50_000)], asks=[(0.42, 5_000)],
                    position=20_000, avg_cost=0.41, mid="mM", ex="M")
    eng._noexit = {"M": ("YES", 20_000.0)}
    eng._cheap_short = 0.0
    assert eng.noexit_sales({"mM": ms}, now) == []  # no cheap-side bid unfunded: no sale
    eng._cheap_short = 5_000.0
    out = eng.noexit_sales({"mM": ms}, now)
    assert len(out) == 1 and out[0].strategy == "unwind:liquidate-noexit" and out[0].kind == "take"
    assert out[0].side == "ask" and out[0].price == pytest.approx(0.38) and out[0].qty == 13_000  # 0.37 floor: 2 levels
    assert eng.noexit_sales({"mM": ms}, now + 30) == []  # once a minute a market


def test_m4_no_exit_sale_stays_inside_the_line_and_mirrors_for_no(cfg, tmp_path):
    eng, now = _m4_engine(cfg, tmp_path, given=7_900.0)  # 100 left on the 8,000 line
    ms = make_state(make_fv(0.40), bids=[(0.39, 3_000), (0.38, 10_000)], asks=[(0.42, 5_000)], position=20_000,
                    avg_cost=0.41, mid="mM", ex="M")
    eng._noexit, eng._cheap_short = {"M": ("YES", 20_000.0)}, 50_000.0
    out = eng.noexit_sales({"mM": ms}, now)
    assert len(out) == 1 and out[0].qty == 6_500  # 3,000 x 0.01 + 3,500 x 0.02 = 100
    # NO held at FV 0.96 (worth 0.04): at most a quarter of it, 0.01 - YES bought at 0.97 or better
    eng2, now2 = _m4_engine(cfg, tmp_path / "b")
    n = make_state(make_fv(0.96), bids=[(0.95, 5_000)], asks=[(0.965, 4_000), (0.97, 4_000), (0.98, 9_000)],
                   position=-10_000, avg_cost=0.05, mid="mN", ex="N")
    eng2._noexit, eng2._cheap_short = {"N": ("NO", 10_000.0)}, 50_000.0
    out = eng2.noexit_sales({"mN": n}, now2)
    assert len(out) == 1 and out[0].side == "bid" and out[0].price == pytest.approx(0.97) and out[0].qty == 8_000


def test_m4_no_exit_close_rests_at_fv(cfg):
    _item3(cfg)
    cfg.catcher.cheap_recovery_exits = True
    ms = make_state(make_fv(0.40), bids=[(0.30, 5_000)], asks=[(0.50, 5_000)], position=10_000, avg_cost=0.41, ex="M")
    rec = {"px": 0.40, "p": 0.0, "q_old": 0.0, "q_aged": 10_000, "stale": False, "hold_s": 10_800.0,
           "now": 1_801_000_000.0, "noexit": True}
    out = unwind.generate(ms, cfg, live=False, cheap={"flow": (0.35, 0.47), "rt": True, "recover": rec})
    q = [i for i in out if i.kind == "quote"]
    assert len(q) == 1 and q[0].strategy == "unwind:cheap-rec" and q[0].price == pytest.approx(0.40)
    assert "no exit expected" in q[0].reason


def test_m8_play_bid_budget_caps_its_bids(cfg, tmp_path):
    """10-03 morning item 8: the tuning loop's bid budget per play (kv 'tune' budget, % of bankroll) caps that play's
    bids; the bids by play are published for its starting budgets."""
    import json as _json

    eng, states, now = _m1_engine(cfg, tmp_path, 500_000.0)
    states.pop("mA")
    eng._fv_split = None
    c = cfg.catcher
    c.under_fv_cap_pct, c.cheap_first = 0.0, True
    out = eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    q = {i.exchange_id: i for i in out if i.kind == "quote"}
    assert abs(q["C"].qty * 0.07 - 5_000) <= 1 and abs(q["N"].qty * 0.46 - 5_000) <= 1
    assert eng._cheap_cap["bids_by_play"]["cheap"] == pytest.approx(5_000, abs=1)
    eng.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('tune', ?, ?)",
                      (_json.dumps({"budget": {"cheap": 3.0, "roundtrip": 10.0}}), now))
    eng._tune = None
    out = eng._catchers(states, 100_000.0, False, now + 120, cash=500_000.0)
    q = {i.exchange_id: i for i in out if i.kind == "quote"}
    assert q["C"].qty * 0.07 <= 3_000 + 1 and abs(q["N"].qty * 0.46 - 5_000) <= 1


def test_a2_fast_exit_at_or_above_cost(cfg):
    """10-03 afternoon item 2: the fast exit goes one tick inside the best opposite quote whenever that is at or above
    cost (lock 0; was cost + 0.02)."""
    _item3(cfg)
    cfg.catcher.cheap_recovery_exits = True
    ms = make_state(make_fv(0.50), bids=[(0.47, 5_000)], asks=[(0.52, 5_000)], position=10_000, avg_cost=0.47, ex="M")
    at_cost = {"q": 6_000, "cost": 0.515, "lock": 0.0}
    out = unwind.generate(ms, cfg, live=False, cheap={"flow": (0.45, 0.58), "rt": True, "fast": at_cost})
    f = [i for i in out if i.strategy == "unwind:cheap-fast"]
    assert len(f) == 1 and f[0].price == pytest.approx(0.515) and f[0].qty == 6_000
    out = unwind.generate(ms, cfg, live=False, cheap={"flow": (0.45, 0.58), "rt": True, "fast": dict(at_cost, cost=0.52)})
    assert not [i for i in out if i.strategy == "unwind:cheap-fast"]


def _touch_engine(cfg, tmp_path):
    from sigcup import ledger

    c = cfg.catcher
    c.touch_on, c.touch_mid_lo, c.touch_mid_hi, c.touch_markets, c.touch_sweeper_top = True, 0.15, 0.85, 2, 1
    c.touch_min_gap, c.touch_size, c.touch_cash_pct, c.touch_market_max, c.touch_exit_hours = 0.015, 30_000, 3.0, 60_000, 3.0
    c.cheap_lot_hours = 6.0
    eng = engine0(cfg, tmp_path)
    ledger.ensure(eng.store)
    eng.store.conn.execute("CREATE TABLE IF NOT EXISTS t_trades (exchange_id TEXT, trade_id TEXT, ts REAL, price REAL, "
                           "size INTEGER, side TEXT, market_id TEXT, PRIMARY KEY (exchange_id, trade_id))")
    eng._cheap_cap = {"split": {"above": {"stop": False}}}
    eng._resting_left, eng._one_order = 1e9, 1e9
    return eng


def test_t1_touch_list_by_mid_edge_and_the_sweeper(cfg, tmp_path):
    """10-03 afternoon item 1: long shots and near-certain markets by the platform's mid; the top by edge printed, plus
    the fixed-size sweeper's most-hit market even when its edge ranks lower."""
    eng = _touch_engine(cfg, tmp_path)
    now = 1_801_000_000.0
    a = make_state(make_fv(0.05), bids=[(0.06, 1_000)], asks=[(0.10, 1_000)], mid="mA", ex="A")   # mid 0.08: long shot
    b = make_state(make_fv(0.95), bids=[(0.90, 1_000)], asks=[(0.94, 1_000)], mid="mB", ex="B")   # mid 0.92: near-certain
    m = make_state(make_fv(0.50), bids=[(0.48, 1_000)], asks=[(0.52, 1_000)], mid="mM", ex="M")   # toss-up: out
    d = make_state(make_fv(0.04), bids=[(0.05, 1_000)], asks=[(0.09, 1_000)], mid="mD", ex="D")   # long shot, low edge
    rows = [("A", "t1", now - 600, 0.10, 20_000), ("B", "t2", now - 600, 0.80, 10_000), ("D", "t3", now - 600, 0.05, 1_000),
            ("D", "t4", now - 300, 0.06, 30_000), ("M", "t5", now - 600, 0.10, 90_000)]
    eng.store.conn.executemany("INSERT INTO t_trades(exchange_id, trade_id, ts, price, size) VALUES(?,?,?,?,?)", rows)
    states = {"mA": a, "mB": b, "mM": m, "mD": d}
    tl = eng.touch_list(states, now)
    assert tl == {"A": "bid", "B": "ask", "D": "bid"}  # top 2 by edge (A 1,000, B 1,500) + D, the sweeper's 30k order


def test_t1_touch_quotes_one_tick_inside_with_sizes_and_caps(cfg, tmp_path):
    from sigcup import ledger  # noqa: F401

    eng = _touch_engine(cfg, tmp_path)
    now = 1_801_000_000.0
    a = make_state(make_fv(0.05), bids=[(0.06, 1_000)], asks=[(0.10, 1_000)], mid="mA", ex="A")
    eng.touch_list = lambda states, n: {"A": "bid"}
    out = eng.touch_layer({"mA": a}, 100_000.0, now)
    q = [i for i in out if i.kind == "quote"]
    assert len(q) == 1 and q[0].strategy == "touch:b" and q[0].price == pytest.approx(0.065) and q[0].qty == 30_000
    # stock of this layer, young: offered one tick inside the best ask; the bid capped at 60,000 - held
    eng.store.execute("INSERT INTO lot_ledger(lot_id, exchange_id, side, entry, opened_at, q_first, q_now, first_seen, "
                      "last_seen, gone_at, origin, order_id) VALUES('T1','A','YES',0.065,?,45000,45000,0,0,NULL,'touch:b','o')",
                      (now - 600,))
    a.position, a.avg_cost = 45_000, 0.065
    eng._touch_stock_loop = None
    out = eng.touch_layer({"mA": a}, 100_000.0, now)
    q = {i.side: i for i in out if i.kind == "quote"}
    assert q["bid"].qty == 15_000 and q["ask"].strategy == "touch:a" and q["ask"].price == pytest.approx(0.095)
    assert q["ask"].qty == 30_000  # (touch_size at most a side)
    # a tight spread (the quotes would be 0.005 apart): only the side that reduces our stock
    t = make_state(make_fv(0.05), bids=[(0.06, 1_000)], asks=[(0.075, 1_000)], mid="mA", ex="A", position=45_000,
                   avg_cost=0.065)
    out = eng.touch_layer({"mA": t}, 100_000.0, now)
    q = {i.side: i for i in out if i.kind == "quote"}
    assert set(q) == {"ask"} and q["ask"].price == pytest.approx(0.07)
    # 3% of bankroll is smaller than 30,000 shares at a high price: NO in a near-certain market (cash 1 - 0.88)
    b = make_state(make_fv(0.95), bids=[(0.85, 1_000)], asks=[(0.89, 1_000)], mid="mB", ex="B")
    eng.touch_list = lambda states, n: {"B": "ask"}
    out = eng.touch_layer({"mB": b}, 10_000.0, now)
    q = [i for i in out if i.kind == "quote"]
    assert len(q) == 1 and q[0].side == "ask" and q[0].price == pytest.approx(0.885) and q[0].qty == int(300 / 0.115 + 1e-6)
    # the above-FV cap full: no entry
    eng._cheap_cap = {"split": {"above": {"stop": True}}}
    assert not [i for i in eng.touch_layer({"mB": b}, 10_000.0, now) if i.kind == "quote"]


def test_t1_cheap_exits_leave_the_touch_layers_young_stock(cfg):
    _item3(cfg)
    ms = make_state(make_fv(0.05), bids=[(0.04, 5_000)], asks=[(0.09, 5_000)], position=40_000, avg_cost=0.06, ex="A")
    out = unwind.generate(ms, cfg, live=False, cheap={"flow": (0.04, 0.12), "touch_young": 30_000.0})
    q = [i for i in out if i.kind == "quote"]
    assert len(q) == 1 and q[0].strategy == "unwind:cheap" and q[0].qty == 10_000
    out = unwind.generate(ms, cfg, live=False, cheap={"flow": (0.04, 0.12), "touch_young": 40_000.0})
    assert not [i for i in out if i.kind == "quote"]


def test_a5_cheap_side_sorted_by_the_platforms_mid(cfg):
    """10-03 afternoon item 5: long shot = the others' mid <= 0.15 (YES cheap), near-certain = mid >= 0.85 (NO cheap),
    whatever FV says; FV only where the book is one-sided."""
    c = cfg.catcher
    c.cheap_fv, c.cheap_by_mid, c.cheap_mid_lo, c.cheap_mid_hi = 0.10, True, 0.15, 0.85
    assert catcher.cheap_side(make_state(make_fv(0.25), bids=[(0.10, 1)], asks=[(0.14, 1)]), cfg) == "bid"   # mid 0.12
    assert catcher.cheap_side(make_state(make_fv(0.05), bids=[(0.20, 1)], asks=[(0.30, 1)]), cfg) is None    # mid 0.25
    assert catcher.cheap_side(make_state(make_fv(0.70), bids=[(0.86, 1)], asks=[(0.90, 1)]), cfg) == "ask"   # mid 0.88
    assert catcher.cheap_side(make_state(make_fv(0.05), bids=[(0.04, 1)]), cfg) == "bid"                     # one-sided: FV
    c.cheap_by_mid = False
    assert catcher.cheap_side(make_state(make_fv(0.25), bids=[(0.10, 1)], asks=[(0.14, 1)]), cfg) is None    # FV 0.25


def test_a5_local_value_replaces_fv_as_the_entry_fallback(cfg, tmp_path):
    """10-03 afternoon item 5: when the exit never comes, the stock is worth what our full size fetches from the resting
    book now - a thin book turns a bracket that FV made positive into no bid."""
    c = cfg.catcher
    c.cheap_exit_hours, c.cheap_min_spread, c.cheap_bid_market_pct, c.local_value = 3.0, 0.01, 8.0, True
    eng = engine0(cfg, tmp_path)
    eng._last_bankroll = 100_000.0
    ms = make_state(make_fv(0.05), bids=[(0.04, 50_000)], asks=[(0.06, 10_000)], ex="C")
    v, w = eng.local_values(ms, 0.03, 0.08)
    # 8,000 of cash at 0.03 = 266,667 YES: 50,000 fetch 0.04, the rest 0; NO: 8,000 / 0.92 = 8,696 bought back at 0.06
    assert v == pytest.approx(round(50_000 * 0.04 / (8_000 / 0.03), 4)) and w == pytest.approx(0.06)
    t0 = 1_801_000_000.0
    dumps = [(t0 + k * 600.0, 20_000, 0.005) for k in range(4)]  # lows 0.045
    buys = [(t0 + 300.0, 20_000, 0.01), (t0 + 900.0, 20_000, 0.01)]  # highs 0.06 after half the dumps: p = 0.5
    r_fv = eng._cheap_exit12(ms, 0.05, buys, dumps, 0.045, 0.06, side="bid")
    r_loc = eng._cheap_exit12(ms, 0.05, buys, dumps, 0.045, 0.06, side="bid", local=(0.0, 1.0))
    assert r_fv[5] and not r_loc[5]
    c.local_value = False
    assert eng.local_values(ms, 0.03, 0.08) is None


def test_a5_kalshi_move_pauses_the_race(cfg, tmp_path):
    """10-03 afternoon item 5: Kalshi moving 5+ pts within the hour in a race (the price in force at the window's start
    counted) cancels our fast-book orders in every market of it for 30 min, alerted once per move."""
    c = cfg.catcher
    c.kalshi_move_pts, c.kalshi_pause_s = 5.0, 1800.0
    eng = engine0(cfg, tmp_path)
    now = 1_801_000_000.0
    a = make_state(make_fv(0.30), bids=[(0.28, 1_000)], asks=[(0.32, 1_000)], mid="mA", ex="A")
    b = make_state(make_fv(0.70), bids=[(0.68, 1_000)], asks=[(0.72, 1_000)], mid="mB", ex="B")
    o = make_state(make_fv(0.50), mid="mO", ex="O")
    a.race_key = b.race_key = "SEN:XX"
    o.race_key = "SEN:YY"
    states = {"mA": a, "mB": b, "mO": o}
    eng.store.execute("INSERT INTO fv_log(ts, market_id, fv, kalshi_bid, kalshi_ask) VALUES(?, 'mA', 0.24, 0.23, 0.25)",
                      (now - 5000,))  # in force at the window's start
    eng.store.execute("INSERT INTO fv_log(ts, market_id, fv, kalshi_bid, kalshi_ask) VALUES(?, 'mA', 0.30, 0.29, 0.31)",
                      (now - 600,))
    eng.store.execute("INSERT INTO fv_log(ts, market_id, fv, kalshi_bid, kalshi_ask) VALUES(?, 'mO', 0.50, 0.49, 0.51)",
                      (now - 600,))
    assert eng.kalshi_pause(states, now) == {"A", "B"}
    ev = [r["msg"] for r in eng.store.query("SELECT msg FROM events_log WHERE msg LIKE 'kalshi move:%'")]
    assert len(ev) == 1 and "SEN:XX" in ev[0]
    assert eng.kalshi_pause(states, now + 600) == {"A", "B"} and len(eng.store.query(
        "SELECT msg FROM events_log WHERE msg LIKE 'kalshi move:%'")) == 1  # the same move: no second alert
    assert eng.kalshi_pause(states, now + 1900) == set()  # 30 min on
    c.kalshi_move_pts = 0.0
    assert eng.kalshi_pause(states, now) == set()


def test_t1_touch_offer_never_past_the_position(cfg, tmp_path):
    """Deploy 112 fix: the ledger follows the positions minutes behind - a touch lot already sold still looks young;
    the offer is capped by what we hold now (none: no offer), and the A3 guard counts touch closes too."""
    eng = _touch_engine(cfg, tmp_path)
    now = 1_801_000_000.0
    eng.store.execute("INSERT INTO lot_ledger(lot_id, exchange_id, side, entry, opened_at, q_first, q_now, first_seen, "
                      "last_seen, gone_at, origin, order_id) VALUES('T9','A','YES',0.065,?,5000,5000,0,0,NULL,'touch:b','o')",
                      (now - 600,))
    a = make_state(make_fv(0.05), bids=[(0.06, 1_000)], asks=[(0.10, 1_000)], mid="mA", ex="A", position=0)
    eng.touch_list = lambda states, n: {"A": "bid"}
    eng._touch_stock_loop = None
    out = eng.touch_layer({"mA": a}, 100_000.0, now)
    assert not [i for i in out if i.kind == "quote" and i.side == "ask"]
    a2 = make_state(make_fv(0.05), bids=[(0.06, 1_000)], asks=[(0.10, 1_000)], mid="mA", ex="A", position=2_000,
                    avg_cost=0.065)
    out = eng.touch_layer({"mA": a2}, 100_000.0, now)
    ask = [i for i in out if i.kind == "quote" and i.side == "ask"]
    assert len(ask) == 1 and ask[0].qty == 2_000


def test_e6_order_sale_sells_into_bids_at_min_px_once_a_minute_inside_the_window(cfg, tmp_path):
    """10-03 evening item 6: the strategist's one-market sale - the stock sold into the others' resting bids that fetch
    min_px or better (walking down to the last such level), one take a minute, for the window from the first; A3 makes
    the take's room by cancelling the resting close right before it. NO held: YES asks at 1 - min_px or under."""
    cfg.unwind.order_sales, cfg.unwind.order_sale_window_s = [{"exchange": "S", "min_px": 0.045}], 600.0
    eng = engine0(cfg, tmp_path)
    now = 1_801_000_000.0
    bids = [(0.085, 1_959), (0.08, 163), (0.075, 1_601), (0.07, 127_071), (0.065, 7_349), (0.06, 13_025),
            (0.05, 171_200), (0.04, 3_665)]
    o = make_order("X1", "ask", 0.12, 141_062, ex="S")
    ms = make_state(make_fv(0.003), bids=bids, asks=[(0.12, 30_000)], position=141_062, avg_cost=0.02, mid="mS", ex="S",
                    orders=[o], meta={"X1": QuoteMeta("X1", "ask", 0.12, 141_062, 0.003, strategy="unwind:cheap")})
    out = eng.order_sales({"mS": ms}, now)
    assert len(out) == 1 and out[0].strategy == "unwind:cheap-order" and out[0].kind == "take"
    assert out[0].side == "ask" and out[0].price == pytest.approx(0.06) and out[0].qty == 141_062
    capped = eng.cap_resting_sells(out, {"mS": ms})
    assert "X1" in (capped[0].cancel_order_ids or [])  # the resting close goes right before the take
    assert eng.order_sales({"mS": ms}, now + 30) == []  # one take a minute
    small = make_state(make_fv(0.003), bids=[(0.05, 2_000), (0.04, 90_000)], position=141_062, mid="mS", ex="S")
    out = eng.order_sales({"mS": small}, now + 61)
    assert len(out) == 1 and out[0].qty == 2_000 and out[0].price == pytest.approx(0.05)  # only what fetches 0.045+
    assert eng.order_sales({"mS": ms}, now + 700) == []  # past the window: done
    assert [r["msg"] for r in eng.store.query("SELECT msg FROM events_log WHERE msg LIKE 'order sale%'")]
    # NO held, mirrored: YES asks at 0.955 or under
    cfg2 = cfg
    cfg2.unwind.order_sales = [{"exchange": "N", "min_px": 0.045}]
    eng2 = engine0(cfg2, tmp_path / "b")
    n = make_state(make_fv(0.99), bids=[(0.90, 5_000)], asks=[(0.95, 5_000), (0.955, 1_000), (0.96, 8_000)],
                   position=-10_000, avg_cost=0.03, mid="mN", ex="N")
    out = eng2.order_sales({"mN": n}, now)
    assert len(out) == 1 and out[0].side == "bid" and out[0].price == pytest.approx(0.955) and out[0].qty == 6_000


def test_e5_exit_at_reach_buys_back_where_the_dumps_reach_past_the_fv_floor(cfg):
    """10-03 evening item 5: NO held in a long shot - its one close is the YES bid where the dumps reach (the cheap
    side's entry level), past the FV + 0.01 floor (A4), replacing a resting close at the floor; no recovery re-pricing."""
    _item3(cfg)
    cfg.catcher.cheap_recovery_exits, cfg.catcher.cheap_keep_exits = True, True
    old = make_order("B1", "bid", 0.015, 13_325)
    meta = {"B1": QuoteMeta("B1", "bid", 0.015, 13_325, 0.007, strategy="unwind:cheap")}
    ms = make_state(make_fv(0.007), bids=[(0.11, 11_925), (0.105, 8_628)], asks=[(0.12, 200), (0.135, 15_040)],
                    position=-13_325, avg_cost=0.87, ex="963", orders=[old], meta=meta)
    rec = {"px": 0.005, "p": 0.0, "q_old": 0.0, "q_aged": 13_325, "stale": False, "hold_s": 10_800.0,
           "now": 1_801_000_000.0, "noexit": True}
    flow = (0.095, 0.135, 10, 6, 0.8, True, 0.6)
    out = unwind.generate(ms, cfg, live=False, cheap={"flow": flow, "rt": True, "recover": rec})
    q = [i for i in out if i.kind == "quote"]
    assert len(q) == 1 and q[0].price < 0.02  # without the order: the FV floor (or the recovery rest)
    out = unwind.generate(ms, cfg, live=False, cheap={"flow": flow, "at_reach": 0.095, "recover": None})
    q = [i for i in out if i.kind == "quote"]
    assert len(q) == 1 and q[0].strategy == "unwind:cheap" and q[0].side == "bid" and q[0].qty == 13_325
    assert q[0].price == pytest.approx(0.095) and "B1" in (q[0].cancel_order_ids or []) and "evening item 5" in q[0].reason
    # never crossing the book: one tick under the best ask
    tight = make_state(make_fv(0.007), bids=[(0.08, 1_000)], asks=[(0.09, 5_000)], position=-13_325, avg_cost=0.87, ex="963")
    q = [i for i in unwind.generate(tight, cfg, live=False, cheap={"flow": flow, "at_reach": 0.095}) if i.kind == "quote"]
    assert len(q) == 1 and q[0].price == pytest.approx(0.085)


def test_e6_rebid_where_the_dumps_reach_without_a_positive_bracket(cfg, tmp_path):
    """10-03 evening item 6: in the market of an order sale the cheap-side bid rests where the dumps typically reach (the
    median level) also while the entry formula's bracket is not positive; elsewhere no bracket, no bid."""
    eng, states, now = _m1_engine(cfg, tmp_path, 500_000.0)
    states.pop("mA")
    eng._fv_split = None
    c = cfg.catcher
    c.under_fv_cap_pct, c.cheap_first = 0.0, True
    eng.cheap_reach = lambda ms, n: (0.07, 0.15, 6, 2, None, False, None) if ms.exchange_id == "C" else None
    out = eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    assert not [i for i in out if i.kind == "quote" and i.exchange_id == "C"]
    cfg.unwind.order_sales = [{"exchange": "C", "min_px": 0.045}]
    out = eng._catchers(states, 100_000.0, False, now + 1, cash=500_000.0)
    q = [i for i in out if i.kind == "quote" and i.exchange_id == "C"]
    assert len(q) == 1 and q[0].side == "bid" and q[0].price == pytest.approx(0.07) and q[0].qty > 0
    cfg.unwind.order_sales = [{"exchange": "C", "min_px": 0.045, "rebid": False}]
    out = eng._catchers(states, 100_000.0, False, now + 2, cash=500_000.0)
    assert not [i for i in out if i.kind == "quote" and i.exchange_id == "C"]


def test_e2_round_trips_take_no_new_entries(cfg, tmp_path):
    """10-03 evening item 2: with round-trip entries off no round-trip order is planned (the cheap side's still is)."""
    eng, states, now = _m1_engine(cfg, tmp_path, 500_000.0)
    states.pop("mA")
    eng._fv_split = None
    c = cfg.catcher
    c.under_fv_cap_pct, c.cheap_first = 0.0, True
    out = eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    assert {i.exchange_id for i in out if i.kind == "quote"} >= {"C", "N"}
    c.rt_entries = False
    out = eng._catchers(states, 100_000.0, False, now + 1, cash=500_000.0)
    q = {i.exchange_id for i in out if i.kind == "quote"}
    assert "C" in q and "N" not in q


def test_e3_thin_evidence_caps_the_markets_stock_at_five_pct(cfg, tmp_path):
    """10-03 evening item 3: fewer than 5 sweeps of 20k+ buying the cheap contract in 48 h -> that market's stock is
    capped at 5% of bankroll at cost: its bid only fills the room left (none when full); nothing is sold."""
    eng, states, now = _m1_engine(cfg, tmp_path, 500_000.0)
    states.pop("mA")
    states.pop("mN")
    eng._fv_split = None
    c = cfg.catcher
    c.under_fv_cap_pct, c.cheap_first, c.cheap_bid_market_pct = 0.0, True, 8.0
    out = eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    q = [i for i in out if i.kind == "quote" and i.exchange_id == "C"]
    assert len(q) == 1 and abs(q[0].qty * 0.07 - 8_000) <= 1  # off: 8% a market
    c.evidence_min_sweeps, c.evidence_cap_pct = 5, 5.0
    eng.evidence = lambda n: {"C": (4, 30)}  # 4 buy sweeps (YES cheap): thin
    out = eng._catchers(states, 100_000.0, False, now + 1, cash=500_000.0)
    q = [i for i in out if i.kind == "quote" and i.exchange_id == "C"]
    assert len(q) == 1 and abs(q[0].qty * 0.07 - 5_000) <= 1 and eng._cheap_cap["evidence"]["thin"] == {"C": 4}
    states["mC"].position, states["mC"].avg_cost = 50_000, 0.06  # 3,000 at cost: 2,000 of room
    out = eng._catchers(states, 100_000.0, False, now + 2, cash=500_000.0)
    q = [i for i in out if i.kind == "quote" and i.exchange_id == "C"]
    assert len(q) == 1 and abs(q[0].qty * 0.07 - 2_000) <= 1
    states["mC"].position = 100_000  # 6,000 at cost: over the cap - no bid, no sale
    out = eng._catchers(states, 100_000.0, False, now + 3, cash=500_000.0)
    assert not [i for i in out if i.kind in ("quote", "take") and i.exchange_id == "C"]
    eng.evidence = lambda n: {"C": (5, 0)}  # 5 buy sweeps: not thin
    states["mC"].position = 0
    out = eng._catchers(states, 100_000.0, False, now + 4, cash=500_000.0)
    q = [i for i in out if i.kind == "quote" and i.exchange_id == "C"]
    assert len(q) == 1 and abs(q[0].qty * 0.07 - 8_000) <= 1
    eng.evidence = lambda n: None  # the tape unreadable: thin everywhere
    out = eng._catchers(states, 100_000.0, False, now + 5, cash=500_000.0)
    q = [i for i in out if i.kind == "quote" and i.exchange_id == "C"]
    assert len(q) == 1 and abs(q[0].qty * 0.07 - 5_000) <= 1


def test_e3_evidence_counts_sweeps_each_way_over_48_hours(cfg, tmp_path):
    c = cfg.catcher
    c.sweep_min_shares, c.evidence_hours = 20_000.0, 48.0
    eng = engine0(cfg, tmp_path)
    eng.store.conn.execute("CREATE TABLE IF NOT EXISTS t_trades (exchange_id TEXT, trade_id TEXT, ts REAL, price REAL, "
                           "size INTEGER, side TEXT, market_id TEXT, PRIMARY KEY (exchange_id, trade_id))")
    now = 1_801_000_000.0
    eng.tape_now = lambda n: n
    rows = []
    for k, (ts, prices) in enumerate([(now - 40 * 3600, (0.10, 0.11, 0.12)), (now - 30 * 3600, (0.12, 0.10, 0.08)),
                                      (now - 3600, (0.09, 0.10, 0.11)), (now - 50 * 3600, (0.10, 0.11, 0.12))]):
        for j, px in enumerate(prices):
            rows.append(("X", f"t{k}{j}", ts + j, px, 10_000))
    eng.store.conn.executemany("INSERT INTO t_trades(exchange_id, trade_id, ts, price, size) VALUES(?,?,?,?,?)", rows)
    ev = eng.evidence(now)
    assert ev == {"X": (2, 1)}  # two buy sweeps and one dump of 30k in 48 h (the one 50 h ago is out)


def _ladder_engine(cfg, tmp_path):
    eng = _touch_engine(cfg, tmp_path)
    c = cfg.catcher
    c.touch_ladder, c.touch_ladder_levels, c.touch_inside_ticks, c.touch_far_ticks, c.touch_far_s = True, 3, 3, 6, 3600.0
    c.touch_level_pct, c.touch_market_pct, c.touch_new_per_loop, c.touch_size = 1.0, 5.0, 40, 30_000
    c.touch_since = "2027-01-26T00:00:00Z"  # (before the tests' now, 2027-01-26 21:46 UTC)
    eng.store.conn.execute("CREATE TABLE IF NOT EXISTS fill_edges (fill_id TEXT PRIMARY KEY, ts REAL, exchange_id TEXT, "
                           "market_id TEXT, side TEXT, price REAL, qty REAL, fv REAL, edge REAL, rule TEXT, locked REAL)")
    return eng


def _lfill(eng, ex, ts, side, px, q, tag):
    """A ladder fill in fill_edges (the ladder's own book)."""
    n = eng.store.one("SELECT COUNT(*) n FROM fill_edges")["n"]
    eng.store.execute("INSERT INTO fill_edges(fill_id, ts, exchange_id, side, price, qty, rule) VALUES(?, ?, ?, ?, ?, ?, ?)",
                      (f"lf{n}", ts, ex, side, px, q, f"{tag}: touch ladder"))
    eng._ladder_book_c = None


def _tq(oid, side, px, q, ex, strat):
    return make_order(oid, side, px, q, ex=ex), QuoteMeta(oid, side, px, q, 0.05, strategy=strat)


def test_e1_ladder_joins_the_queue_four_levels_inside_only_at_three_ticks(cfg, tmp_path):
    """10-03 evening item 1: bids at the best bid and 3 ticks under it (one tick inside only at a 3+ tick spread), 1% of
    bankroll in cash a level (30,000 shares at most), this market's stock + bids <= 5%; the queue ahead recorded."""
    eng = _ladder_engine(cfg, tmp_path)
    now = 1_801_000_000.0
    a = make_state(make_fv(0.05), bids=[(0.06, 1_000), (0.055, 500)], asks=[(0.065, 1_000)], mid="mA", ex="A")
    eng.touch_list = lambda states, n: {"A": "bid"}
    out = eng.touch_layer({"mA": a}, 100_000.0, now)
    q = sorted((i for i in out if i.kind == "quote"), key=lambda i: -i.price)
    assert [(i.strategy, i.price) for i in q] == [("touch:eb0.060", 0.06), ("touch:eb0.055", 0.055),
                                                   ("touch:eb0.050", 0.05), ("touch:eb0.045", 0.045)]
    assert [i.qty for i in q] == [16_666, 18_181, 20_000, 22_222] and all(i.ttl_s == 0.0 for i in q)
    assert q[0].sizing["ladder"]["ahead"] == 1_000 and q[1].sizing["ladder"]["ahead"] == 500 and q[0].sizing["ladder"]["level"] == "0"
    wide = make_state(make_fv(0.05), bids=[(0.06, 1_000)], asks=[(0.075, 1_000)], mid="mA", ex="A")
    q = [i for i in eng.touch_layer({"mA": wide}, 100_000.0, now) if i.kind == "quote"]
    assert sorted(i.price for i in q) == [0.045, 0.05, 0.055, 0.06, 0.065]  # 3 ticks: one tick inside too
    assert next(i for i in q if i.price == 0.065).sizing["ladder"]["level"] == "in"
    assert sum(i.qty * i.price for i in q) <= 5_000 + 1  # 5% of bankroll a market


def test_e1_ladder_stands_adds_levels_and_cancels_only_far_for_an_hour(cfg, tmp_path):
    eng = _ladder_engine(cfg, tmp_path)
    now = 1_801_000_000.0
    eng.touch_list = lambda states, n: {"A": "bid"}
    o1, m1 = _tq("L1", "bid", 0.06, 16_666, "A", "touch:eb0.060")
    o2, m2 = _tq("L2", "bid", 0.02, 10_000, "A", "touch:eb0.020")
    a = make_state(make_fv(0.05), bids=[(0.065, 500)], asks=[(0.07, 1_000)], mid="mA", ex="A", orders=[o1, o2],
                   meta={"L1": m1, "L2": m2})
    out = eng.touch_layer({"mA": a}, 100_000.0, now)
    assert not [i for i in out if i.kind == "cancel"]  # the best moved up: nothing moved or cancelled
    q = sorted(i.price for i in out if i.kind == "quote")
    assert q == [0.05, 0.055, 0.065]  # new levels where none of ours rests (0.06 stands)
    out = eng.touch_layer({"mA": a}, 100_000.0, now + 1800)
    assert not [i for i in out if i.kind == "cancel"]  # 0.02 is 9 ticks off, not yet an hour
    out = eng.touch_layer({"mA": a}, 100_000.0, now + 3601)
    cx = [i for i in out if i.kind == "cancel"]
    assert len(cx) == 1 and cx[0].cancel_order_ids == ["L2"] and "ticks from the best price" in cx[0].reason
    # the afternoon quotes go; the layer off: everything goes, nothing new
    o3, m3 = _tq("L3", "bid", 0.065, 5_000, "A", "touch:b")
    b = make_state(make_fv(0.05), bids=[(0.065, 500)], asks=[(0.07, 1_000)], mid="mA", ex="A", orders=[o1, o3],
                   meta={"L1": m1, "L3": m3})
    out = eng.touch_layer({"mA": b}, 100_000.0, now + 3700)
    assert any(i.kind == "cancel" and i.cancel_order_ids == ["L3"] for i in out)
    eng._touch_off_st = {"off": True}
    out = eng.touch_layer({"mA": b}, 100_000.0, now + 3800)
    assert not [i for i in out if i.kind == "quote"]
    assert sorted(x for i in out if i.kind == "cancel" for x in i.cancel_order_ids) == ["L1", "L3"]


def test_e1_ladder_offers_young_stock_never_under_cost_plus_a_tick(cfg, tmp_path):
    eng = _ladder_engine(cfg, tmp_path)
    now = 1_801_000_000.0
    eng.touch_list = lambda states, n: {"A": "bid"}
    _lfill(eng, "A", now - 600, "buy", 0.06, 30_000, "touch:eb0.060")
    a = make_state(make_fv(0.05), bids=[(0.06, 1_000)], asks=[(0.065, 1_000)], mid="mA", ex="A", position=30_000, avg_cost=0.06)
    eng._touch_stock_loop = None
    x = sorted((i for i in eng.touch_layer({"mA": a}, 100_000.0, now) if i.kind == "quote" and i.strategy.startswith("touch:x")),
               key=lambda i: i.price)
    assert [(i.price, i.qty) for i in x] == [(0.065, 15_384), (0.07, 14_285), (0.075, 331)]  # 1% a level, up to the stock
    eng.store.execute("UPDATE fill_edges SET price=0.064")
    eng._ladder_book_c = None
    x = [i for i in eng.touch_layer({"mA": a}, 100_000.0, now) if i.kind == "quote" and i.strategy.startswith("touch:x")]
    assert min(i.price for i in x) == pytest.approx(0.07)  # 0.065 < cost 0.064 + 0.005
    # resting offers past the stock: the farthest go first
    o1, m1 = _tq("X1", "ask", 0.07, 20_000, "A", "touch:xa0.070")
    o2, m2 = _tq("X2", "ask", 0.075, 15_000, "A", "touch:xa0.075")
    b = make_state(make_fv(0.05), bids=[(0.06, 1_000)], asks=[(0.065, 1_000)], mid="mA", ex="A", position=25_000,
                   avg_cost=0.064, orders=[o1, o2], meta={"X1": m1, "X2": m2})
    out = eng.touch_layer({"mB": b}, 100_000.0, now)
    assert [i.cancel_order_ids for i in out if i.kind == "cancel"] == [["X2"]]


def test_e1_ladder_near_certain_works_the_no_side_and_a3_leaves_entries(cfg, tmp_path):
    eng = _ladder_engine(cfg, tmp_path)
    now = 1_801_000_000.0
    eng.touch_list = lambda states, n: {"B": "ask"}
    b = make_state(make_fv(0.95), bids=[(0.90, 1_000)], asks=[(0.905, 2_000)], mid="mB", ex="B", position=50_000, avg_cost=0.80)
    out = eng.touch_layer({"mB": b}, 100_000.0, now)
    q = sorted((i for i in out if i.kind == "quote"), key=lambda i: i.price)
    assert [(i.strategy, i.side, i.price) for i in q] == [("touch:ea0.905", "ask", 0.905), ("touch:ea0.910", "ask", 0.91),
                                                          ("touch:ea0.915", "ask", 0.915), ("touch:ea0.920", "ask", 0.92)]
    assert q[0].qty == int(1_000 / 0.095 + 1e-6) and q[0].sizing["ladder"]["ahead"] == 2_000
    # we hold YES here (50,000, the expensive side): the NO entries (YES offers) are not closes for A3
    capped = eng.cap_resting_sells(out, {"mB": b})
    assert sum(i.qty for i in capped if i.kind == "quote") == sum(i.qty for i in q)


def test_e1_ladder_placements_exits_first_then_the_touch_levels_across_markets(cfg, tmp_path):
    eng = _ladder_engine(cfg, tmp_path)
    cfg.catcher.touch_new_per_loop = 3
    now = 1_801_000_000.0
    eng.touch_list = lambda states, n: {"A": "bid", "C": "bid"}
    _lfill(eng, "C", now - 600, "buy", 0.06, 5_000, "touch:eb0.060")
    eng._touch_stock_loop = None
    a = make_state(make_fv(0.05), bids=[(0.06, 1_000)], asks=[(0.065, 1_000)], mid="mA", ex="A")
    cm = make_state(make_fv(0.05), bids=[(0.06, 1_000)], asks=[(0.065, 1_000)], mid="mC", ex="C", position=5_000, avg_cost=0.06)
    out = [i for i in eng.touch_layer({"mA": a, "mC": cm}, 100_000.0, now) if i.kind == "quote"]
    # (exits first; then the touch levels, the most active market first - C, where the ladder filled lately)
    assert [(i.exchange_id, i.strategy) for i in out] == [("C", "touch:xa0.065"), ("C", "touch:eb0.060"), ("A", "touch:eb0.060")]
    assert eng._touch_state["waiting"] == 6


def test_n1_ladder_book_first_in_first_out_capped_at_the_shares_held_and_its_score(cfg, tmp_path):
    """10-03 night items 1/5: the ladder's own book - its entries matched first-in first-out by its exits; what remains
    capped at the shares held (the oldest go first, at the price other closes got); score = realized + open stock at bid
    for our size - its cost."""
    eng = _ladder_engine(cfg, tmp_path)
    now = 1_801_000_000.0
    _lfill(eng, "A", now - 7200, "buy", 0.06, 10_000, "touch:eb0.060")
    _lfill(eng, "A", now - 3600, "buy", 0.07, 10_000, "touch:eb0.070")
    _lfill(eng, "A", now - 1800, "sell", 0.08, 12_000, "touch:xa0.080")
    eng.store.execute("INSERT INTO fill_edges(fill_id, ts, exchange_id, side, price, qty, rule) VALUES('u1', ?, 'A', 'sell', "
                      "0.05, 3000, 'unwind:cheap-rec: expected recovery')", (now - 900,))
    a = make_state(make_fv(0.03), bids=[(0.065, 2_000), (0.06, 10_000)], asks=[(0.09, 1_000)], mid="mA", ex="A",
                   position=5_000, avg_cost=0.07)
    b = eng.ladder_book({"mA": a}, now)
    st = b["stock"][("A", "YES")]
    assert b["realized"] == pytest.approx(220.0) and b["trips"] == 1  # 10,000 x 0.02 + 2,000 x 0.01; one entry closed
    assert st["total"] == pytest.approx(5_000) and st["cost"] == pytest.approx(350.0)  # 8,000 left, 5,000 held
    assert b["dropped"] == pytest.approx(3_000 * (0.05 - 0.07))  # 3,000 taken by the recovery exit at 0.05
    assert b["open_val"] == pytest.approx(310.0)  # 2,000 x 0.065 + 3,000 x 0.06
    assert b["score"] == pytest.approx(220.0 - 60.0 + 310.0 - 350.0)
    assert st["young"] == pytest.approx(5_000) and b["active"]["A"] == pytest.approx(32_000)


def test_n1_tripwire_ladder_stock_over_its_market_or_total_line_turns_the_ladder_off(cfg, tmp_path):
    eng = _ladder_engine(cfg, tmp_path)
    c = cfg.catcher
    c.touch_trip_market_pct, c.touch_trip_total_pct = 6.0, 35.0
    now = 1_801_000_000.0
    eng.touch_list = lambda states, n: {"A": "bid"}
    _lfill(eng, "A", now - 600, "buy", 0.07, 100_000, "touch:eb0.070")  # 7,000 at cost: over 6% of 100,000
    o1, m1 = _tq("E1", "bid", 0.06, 10_000, "A", "touch:eb0.060")
    a = make_state(make_fv(0.05), bids=[(0.065, 1_000)], asks=[(0.075, 1_000)], mid="mA", ex="A", position=100_000,
                   avg_cost=0.07, orders=[o1], meta={"E1": m1})
    out = eng.touch_layer({"mA": a}, 100_000.0, now)
    assert not [i for i in out if i.kind == "quote"] and any("E1" in (i.cancel_order_ids or []) for i in out)
    ev = [r["msg"] for r in eng.store.query("SELECT msg FROM events_log WHERE msg LIKE 'touch ladder tripwire%'")]
    assert len(ev) == 1 and "over 6% of bankroll" in ev[0] and eng.touch_off(now)
    out = eng.touch_layer({"mA": a}, 100_000.0, now + 60)  # off: everything goes, nothing new
    assert not [i for i in out if i.kind == "quote"]
    # the total line: 4,000 in each of two markets (8% in all) over a 7% total line
    eng2 = _ladder_engine(cfg, tmp_path / "b")
    c.touch_trip_market_pct, c.touch_trip_total_pct = 6.0, 7.0
    eng2.touch_list = lambda states, n: {"A": "bid", "B": "bid"}
    _lfill(eng2, "A", now - 600, "buy", 0.04, 100_000, "touch:eb0.040")
    _lfill(eng2, "B", now - 600, "buy", 0.04, 100_000, "touch:eb0.040")
    a2 = make_state(make_fv(0.05), bids=[(0.045, 1_000)], asks=[(0.055, 1_000)], mid="mA", ex="A", position=100_000, avg_cost=0.04)
    b2 = make_state(make_fv(0.05), bids=[(0.045, 1_000)], asks=[(0.055, 1_000)], mid="mB", ex="B", position=100_000, avg_cost=0.04)
    eng2.touch_layer({"mA": a2, "mB": b2}, 100_000.0, now)
    assert eng2.touch_off(now) and "in all" in (eng2._touch_kv().get("why") or "")


def test_n5_negative_score_after_3h_stops_entries_trims_them_and_keeps_exits(cfg, tmp_path):
    eng = _ladder_engine(cfg, tmp_path)
    c = cfg.catcher
    c.touch_score_hours, c.touch_trim_per_loop = 3.0, 10
    now = 1_801_000_000.0
    eng.touch_list = lambda states, n: {"A": "bid"}
    _lfill(eng, "A", now - 1200, "buy", 0.10, 20_000, "touch:eb0.100")  # 2,000 at cost, worth 1,000 at bid (0.05)
    o1, m1 = _tq("E1", "bid", 0.045, 10_000, "A", "touch:eb0.045")
    a = make_state(make_fv(0.05), bids=[(0.05, 50_000)], asks=[(0.115, 1_000)], mid="mA", ex="A", position=20_000,
                   avg_cost=0.10, orders=[o1], meta={"E1": m1})
    c.touch_since = "2027-01-26T20:00:00Z"  # 1.8 h before now: not yet judged
    out = eng.touch_layer({"mA": a}, 100_000.0, now)
    assert [i for i in out if i.kind == "quote" and i.strategy.startswith("touch:e")]
    assert not eng._touch_kv().get("bids_off")
    c.touch_since = "2027-01-26T18:00:00Z"  # 3.8 h: judged - score -1,000
    eng._touch_score_at, eng._ladder_book_c = 0.0, None
    out = eng.touch_layer({"mA": a}, 100_000.0, now + 1)
    st = eng._touch_kv()
    assert st.get("bids_off") and not st.get("off")
    assert not [i for i in out if i.kind == "quote" and i.strategy.startswith("touch:e")]
    assert any(i.kind == "cancel" and i.cancel_order_ids == ["E1"] for i in out)  # its resting entry trimmed
    assert [i for i in out if i.kind == "quote" and i.strategy.startswith("touch:x")]  # its stock still offered
    ev = [r["msg"] for r in eng.store.query("SELECT msg FROM events_log WHERE msg LIKE 'touch ladder bids off%'")]
    assert len(ev) == 1 and "-1,000" in ev[0]


def test_n5_total_cap_trims_the_least_active_market_first_and_blocks_new_entries(cfg, tmp_path):
    eng = _ladder_engine(cfg, tmp_path)
    c = cfg.catcher
    c.touch_total_pct, c.touch_trim_per_loop = 3.0, 10
    now = 1_801_000_000.0
    eng.touch_list = lambda states, n: {"A": "bid", "B": "bid"}
    _lfill(eng, "A", now - 600, "buy", 0.05, 2_000, "touch:eb0.050")  # 100 at cost; A is the active one
    _lfill(eng, "A", now - 500, "sell", 0.055, 2_000, "touch:xa0.055")
    oa1, ma1 = _tq("A1", "bid", 0.05, 20_000, "A", "touch:eb0.050")
    oa2, ma2 = _tq("A2", "bid", 0.045, 20_000, "A", "touch:eb0.045")
    ob1, mb1 = _tq("B1", "bid", 0.05, 20_000, "B", "touch:eb0.050")
    ob2, mb2 = _tq("B2", "bid", 0.045, 20_000, "B", "touch:eb0.045")
    a = make_state(make_fv(0.04), bids=[(0.05, 1_000)], asks=[(0.055, 1_000)], mid="mA", ex="A", orders=[oa1, oa2],
                   meta={"A1": ma1, "A2": ma2})
    b = make_state(make_fv(0.04), bids=[(0.05, 1_000)], asks=[(0.055, 1_000)], mid="mB", ex="B", orders=[ob1, ob2],
                   meta={"B1": mb1, "B2": mb2})
    out = eng.touch_layer({"mA": a, "mB": b}, 100_000.0, now)  # resting 1,000 + 900 + 1,000 + 900 = 3,800 > 3,000
    cx = [x for i in out if i.kind == "cancel" for x in i.cancel_order_ids]
    assert cx == ["B2"]  # B (no ladder fills) and its farthest level first: 2,900 left
    assert not [i for i in out if i.kind == "quote" and i.strategy.startswith("touch:e")]


def test_n5_loop_over_its_limit_keeps_entries_in_fewer_markets(cfg, tmp_path):
    eng = _ladder_engine(cfg, tmp_path)
    c = cfg.catcher
    c.touch_loop_max_s, c.touch_trim_per_loop = 90.0, 20
    now = 1_801_000_000.0
    exs = [f"M{k}" for k in range(8)]
    eng.touch_list = lambda states, n: {e: "bid" for e in exs}
    states = {}
    for k, e in enumerate(exs):
        o, m = _tq(f"O{k}", "bid", 0.05, 10_000, e, "touch:eb0.050")
        states[f"m{e}"] = make_state(make_fv(0.04), bids=[(0.05, 1_000)], asks=[(0.055, 1_000)], mid=f"m{e}", ex=e,
                                     orders=[o], meta={f"O{k}": m})
    eng._touch_vol = {e: 1000.0 * (k + 1) for k, e in enumerate(exs)}  # M0 the least active
    eng._loop_ema = 85.0  # over 85% of 90 s
    out = eng.touch_layer(states, 100_000.0, now)
    assert eng._touch_allowed == 6
    assert sorted(x for i in out if i.kind == "cancel" for x in i.cancel_order_ids) == ["O0", "O1"]
    eng._loop_ema, eng._touch_gov_at = 40.0, 0.0  # under two thirds: one more market back
    eng.touch_layer(states, 100_000.0, now + 200)
    assert eng._touch_allowed == 7


def _bank_engine(cfg, tmp_path):
    from sigcup import ledger

    cfg.unwind.bank_gain_pct, cfg.unwind.bank_markets = 25.0, ["N"]
    eng = engine0(cfg, tmp_path)
    ledger.ensure(eng.store)
    for lid, ex, sd, origin in (("L1", "A", "YES", "catcher:wall-cb0.100"), ("L2", "B", "NO", "touch:ea0.900"),
                                ("L3", "S", "YES", "catcher:wall-a0.300"), ("L4", "N", "NO", "catcher:wall-fa0.130")):
        eng.store.execute("INSERT INTO lot_ledger(lot_id, exchange_id, side, entry, opened_at, q_first, q_now, first_seen, "
                          "last_seen, gone_at, origin, order_id) VALUES(?, ?, ?, 0.1, 0, 1, 1, 0, 0, NULL, ?, 'o')",
                          (lid, ex, sd, origin))
    return eng


def test_n8_bank_gains_sells_what_fetches_cost_plus_25_when_the_full_size_does(cfg, tmp_path):
    """10-03 night item 8: the full position walked down the resting book fetches 25%+ over cost -> every share that
    fetches cost + 25% or better is sold; not otherwise; once a minute; NO held mirrored; the named market whatever
    opened it, a slow-book position not."""
    eng = _bank_engine(cfg, tmp_path)
    now = 1_801_000_000.0
    a = make_state(make_fv(0.05), bids=[(0.14, 30_000), (0.13, 40_000), (0.12, 50_000)], asks=[(0.15, 1_000)], mid="mA",
                   ex="A", position=100_000, avg_cost=0.10)
    out = eng.bank_gains({"mA": a}, now)
    assert len(out) == 1 and out[0].strategy == "unwind:cheap-bank" and out[0].kind == "take"
    assert out[0].side == "ask" and out[0].price == pytest.approx(0.13) and out[0].qty == 70_000  # 13,000 = +30%
    assert eng.bank_gains({"mA": a}, now + 30) == []  # once a minute
    thin = make_state(make_fv(0.05), bids=[(0.14, 10_000), (0.10, 200_000)], asks=[(0.15, 1_000)], mid="mA", ex="A",
                      position=100_000, avg_cost=0.10)
    assert eng.bank_gains({"mA": thin}, now + 120) == []  # the full size fetches +4%: no sale
    b = make_state(make_fv(0.95), bids=[(0.80, 1_000)], asks=[(0.86, 30_000), (0.87, 40_000), (0.88, 50_000)], mid="mB",
                   ex="B", position=-100_000, avg_cost=0.10)
    out = eng.bank_gains({"mB": b}, now)
    assert len(out) == 1 and out[0].side == "bid" and out[0].price == pytest.approx(0.87) and out[0].qty == 70_000
    s = make_state(make_fv(0.30), bids=[(0.50, 100_000)], asks=[(0.55, 1_000)], mid="mS", ex="S", position=10_000,
                   avg_cost=0.30)
    assert eng.bank_gains({"mS": s}, now) == []  # a slow-book position (a wall's lots), not named
    n = make_state(make_fv(0.99), bids=[(0.80, 1_000)], asks=[(0.84, 100_000)], mid="mN", ex="N", position=-10_000,
                   avg_cost=0.10)
    out = eng.bank_gains({"mN": n}, now)
    assert len(out) == 1 and out[0].qty == 10_000  # named: a fade's NO, 0.16 a share = +60%


def test_n8_bank_gains_cancels_our_own_crossing_bids_first_and_blocks_new_ones(cfg, tmp_path):
    eng = _bank_engine(cfg, tmp_path)
    now = 1_801_000_000.0
    o1 = make_order("E1", "bid", 0.135, 10_000, ex="A")
    a = make_state(make_fv(0.05), bids=[(0.14, 30_000), (0.13, 40_000), (0.12, 50_000)], asks=[(0.15, 1_000)], mid="mA",
                   ex="A", position=100_000, avg_cost=0.10, orders=[o1],
                   meta={"E1": QuoteMeta("E1", "bid", 0.135, 10_000, 0.05, strategy="touch:eb0.135")})
    out = eng.bank_gains({"mA": a}, now)
    assert [(i.kind, i.cancel_order_ids) for i in out] == [("cancel", ["E1"])]  # the take waits a loop
    assert eng._bank_block == {"A": (True, pytest.approx(0.125))}


def test_d167_bank_gains_the_cheap_sides_lots_have_their_own_trigger(cfg, tmp_path):
    """10-05 orders item 4: the cheap side's lots bank at bank_gain_cheap_pct; the ladder's (and the round trips', the
    flow takes', the named markets') keep bank_gain_pct; a position holding both triggers at its lots' blend by cost; a
    position the old trigger would have banked is logged once."""
    eng = _bank_engine(cfg, tmp_path)  # bank_gain_pct 25; A holds a cheap-side lot, B a ladder lot
    cfg.unwind.bank_gain_cheap_pct = 50.0
    now = 1_801_000_000.0
    a = make_state(make_fv(0.05), bids=[(0.14, 30_000), (0.13, 40_000), (0.12, 50_000)], asks=[(0.15, 1_000)], mid="mA",
                   ex="A", position=100_000, avg_cost=0.10)
    assert eng.bank_gains({"mA": a}, now) == []  # +30% over cost: past the old 25%, under the cheap side's 50%
    assert eng._bank_trig == {"A": pytest.approx(0.50)}
    held = eng.store.query("SELECT msg FROM events_log WHERE msg LIKE 'bank gains held%'")
    assert len(held) == 1 and "would have sold 70,000 YES" in held[0]["msg"]
    assert eng.bank_gains({"mA": a}, now + 30) == []
    assert len(eng.store.query("SELECT msg FROM events_log WHERE msg LIKE 'bank gains held%'")) == 1  # once in 30 minutes
    b = make_state(make_fv(0.95), bids=[(0.80, 1_000)], asks=[(0.86, 30_000), (0.87, 40_000), (0.88, 50_000)], mid="mB",
                   ex="B", position=-100_000, avg_cost=0.10)
    out = eng.bank_gains({"mB": b}, now)
    assert len(out) == 1 and out[0].side == "bid" and out[0].qty == 70_000  # the ladder's lot: +25% as before
    rich = make_state(make_fv(0.05), bids=[(0.16, 100_000)], asks=[(0.17, 1_000)], mid="mA", ex="A", position=100_000,
                      avg_cost=0.10)
    out = eng.bank_gains({"mA": rich}, now + 120)
    assert len(out) == 1 and out[0].price == pytest.approx(0.16) and out[0].qty == 100_000  # +60%: sold at 0.15 or better
    eng.store.execute("INSERT INTO lot_ledger(lot_id, exchange_id, side, entry, opened_at, q_first, q_now, first_seen, "
                      "last_seen, gone_at, origin, order_id) VALUES('L5', 'A', 'YES', 0.1, 0, 1, 1, 0, 0, NULL, "
                      "'touch:eb0.100', 'o')")  # a ladder lot beside the cheap side's, the same cost: (50 + 25) / 2
    mix = make_state(make_fv(0.05), bids=[(0.135, 100_000)], asks=[(0.15, 1_000)], mid="mA", ex="A", position=100_000,
                     avg_cost=0.10)
    assert eng.bank_gains({"mA": mix}, now + 240) == []  # +35% < 37.5%
    assert eng._bank_trig == {"A": pytest.approx(0.375)}
    mix2 = make_state(make_fv(0.05), bids=[(0.14, 100_000)], asks=[(0.15, 1_000)], mid="mA", ex="A", position=100_000,
                      avg_cost=0.10)
    out = eng.bank_gains({"mA": mix2}, now + 240)
    assert len(out) == 1 and out[0].qty == 100_000  # +40%: over the blend
    cfg.unwind.bank_gain_cheap_pct = 0.0  # off: every lot at bank_gain_pct
    assert len(eng.bank_gains({"mA": a}, now + 400)) == 1


def test_n2_race_guard_never_drops_a_close_of_stock_we_hold(cfg, tmp_path):
    """10-03 night item 2: only orders that open or add to a position count in the race sums; a close of stock we hold
    (an offer from YES held, a buy-back bid for NO held) is neither counted nor dropped - 1074 (RI Governor R) lost its
    exit for 1.5 h to our 0.50 ask on the Independent leg."""
    from sigcup.strategies.base import Intent

    eng = _race(cfg, tmp_path)
    cfg.risk.race_closes_exempt = True
    r = _leg("mR", "R", 0.05)
    r.position, r.avg_cost = 145_000, 0.105
    i_leg = _leg("mI", "I", 0.02, orders=[make_order("MI", "ask", 0.50, 2_000, ex="I")],
                 meta={"MI": QuoteMeta("MI", "ask", 0.50, 2_000, 0.02, strategy="monster:a0.50")})
    exit_ = Intent("unwind:cheap", "mR", "R", kind="quote", side="ask", price=0.195, qty=145_000)
    out = eng.race_sum_guard([exit_], {"mR": r, "mI": i_leg})
    assert exit_ in out and not [i for i in out if i.kind == "cancel"]
    # an opening offer there still counts: 0.50 + 0.30 = 0.80 < 1.02 -> one of them goes
    opening = Intent("monster:a0.30", "mR", "R", kind="quote", side="ask", price=0.30, qty=1_000)
    out = eng.race_sum_guard([exit_, opening], {"mR": r, "mI": i_leg})
    assert exit_ in out and (opening not in out or any(i.kind == "cancel" for i in out))
    # a buy-back bid for NO held is a close too
    n = _leg("mR", "R", 0.95)
    n.position, n.avg_cost = -50_000, 0.10
    d = _leg("mD", "D", 0.05, orders=[make_order("BD", "bid", 0.10, 1_000, ex="D")],
             meta={"BD": QuoteMeta("BD", "bid", 0.10, 1_000, 0.05, strategy="catcher:wall-cb0.100")})
    bb = Intent("unwind:cheap", "mR", "R", kind="quote", side="bid", price=0.92, qty=50_000)
    assert bb in eng.race_sum_guard([bb], {"mR": n, "mD": d})  # 0.92 + 0.10 = 1.02 would break 0.98 - but it closes


def test_n3_fast_book_close_no_fv_floor_at_least_its_cost(cfg):
    """10-03 night item 3: the fast book's close where the sweeps reach no longer sits within 1 pt of FV - it may rest
    anywhere while it locks a profit; never at a loss (that comes only from the expected-recovery rule)."""
    _item3(cfg)
    cfg.catcher.cheap_cost_floor, cfg.catcher.fast_close_at_cost = False, True
    # FV far above the reach: the old floor (FV - 0.01 = 0.19) is gone; 0.08 locks 3 pts over the 0.05 cost
    a = make_state(make_fv(0.20), bids=[(0.04, 5_000)], asks=[(0.30, 5_000)], position=10_000, avg_cost=0.05, ex="A")
    q = [i for i in unwind.generate(a, cfg, live=False, cheap={"flow": (0.04, 0.08), "rt": True}) if i.kind == "quote"]
    assert [(i.strategy, i.price) for i in q] == [("unwind:cheap", pytest.approx(0.08))]
    # the reach under cost: the close rests at cost, not at the loss
    b = make_state(make_fv(0.03), bids=[(0.05, 5_000)], asks=[(0.15, 5_000)], position=10_000, avg_cost=0.12, ex="B")
    q = [i for i in unwind.generate(b, cfg, live=False, cheap={"flow": (0.04, 0.10)}) if i.kind == "quote"]
    assert [i.price for i in q] == [pytest.approx(0.12)]
    # NO held: the YES bid at most 1 - cost
    n = make_state(make_fv(0.95), bids=[(0.85, 5_000)], asks=[(0.97, 5_000)], position=-10_000, avg_cost=0.10, ex="N")
    q = [i for i in unwind.generate(n, cfg, live=False, cheap={"flow": (0.95, 0.99)}) if i.kind == "quote"]
    assert [i.price for i in q] == [pytest.approx(0.90)]
    # off: the 1-pt FV floor as before
    cfg.catcher.fast_close_at_cost = False
    q = [i for i in unwind.generate(a, cfg, live=False, cheap={"flow": (0.04, 0.08), "rt": True}) if i.kind == "quote"]
    assert len(q) == 1 and q[0].price >= 0.19 - 1e-9  # (FV - 0.01, on the grid)


def test_n3_expensive_side_buy_back_where_the_dumps_reach_floored_at_cost(cfg):
    _item3(cfg)
    cfg.catcher.cheap_cost_floor, cfg.catcher.fast_close_at_cost = False, True
    cfg.catcher.cheap_recovery_exits = True
    # YES held in a near-certain market (the expensive side): its close where the YES buy sweeps reach, at least its cost
    y = make_state(make_fv(0.85), bids=[(0.84, 5_000)], asks=[(0.90, 5_000)], position=9_310, avg_cost=0.81, ex="Y")
    q = [i for i in unwind.generate(y, cfg, live=False, cheap={"flow": (0.80, 0.88), "at_reach": 0.88}) if i.kind == "quote"]
    assert [(i.side, i.price, i.qty) for i in q] == [("ask", pytest.approx(0.88), 9_310)]
    q = [i for i in unwind.generate(y, cfg, live=False, cheap={"flow": (0.80, 0.79), "at_reach": 0.79}) if i.kind == "quote"]
    assert [i.price for i in q] == [pytest.approx(0.845)]  # 0.81 cost, never crossing the 0.84 bid: one tick over it


def test_n4_one_timestamp_is_one_sweep_its_side_from_prices_the_book_or_the_tick(cfg, tmp_path):
    """10-03 night item 4: the prints at one timestamp in one market are one sweep (one order) - walked up: a buy; down: a
    dump; at one price: the book stored just before it, else the tick rule. The run detector split one order or joined
    two within 2 s, and gave a one-price order no side."""
    import json as _json

    c = cfg.catcher
    c.sweep_min_shares, c.sweep_by_ts = 20_000.0, True
    eng = engine0(cfg, tmp_path)
    t = 1_801_000_000.0
    eng.store.execute("INSERT INTO t_book_depth(ts, market_id, exchange_id, bids, asks) VALUES(?, 'm', 'X', ?, ?)",
                      (t + 5, _json.dumps([[0.10, 1000]]), _json.dumps([[0.12, 30000]])))
    prints = [(t, 0.12, 10_000), (t, 0.13, 15_000),  # one order walking the asks up: a buy of 25,000
              (t + 1, 0.13, 5_000),  # another order 1 s later (the run detector joined it)
              (t + 10, 0.12, 30_000),  # one price, at the best ask stored before it: a buy
              (t + 20, 0.10, 22_000),  # one price, no book before at the bid... the tick rule: lower -> a dump
              (t + 30, 0.11, 8_000), (t + 30, 0.11, 2_000)]  # 10,000: under the size
    out = eng.market_sweeps("X", prints)
    assert [(s[0], s[1], s[2], s[3]) for s in out] == [(t, 0.13, 25_000, 1), (t + 10, 0.12, 30_000, 1), (t + 20, 0.10, 22_000, -1)]
    c.sweep_by_ts = False  # the run detector: the two orders at t and t + 1 are one run; the one-price ones have no side
    old = eng.market_sweeps("X", prints)
    assert [(s[0], s[2], s[3]) for s in old] == [(t, 30_000, 1)]


def test_n4_p_shrunk_toward_a_third(cfg, tmp_path):
    """p = (rebounds + 1) / (cases + 3): one dump followed by a rebound is p = 0.5, not 1.0."""
    c = cfg.catcher
    c.cheap_exit_hours, c.cheap_min_spread = 12.0, 0.03
    eng = engine0(cfg, tmp_path)
    ms = make_state(make_fv(0.034), ex="T")
    t0 = 1_801_000_000.0
    dumps = [(t0, 22_642, 0.034 - 0.115)]  # (start, size, reach under FV): the low at 0.115
    buys = [(t0 + 5400.0, 22_838, 0.165 - 0.034)]  # 1.5 h later up to 0.165
    r_old = eng._cheap_exit12(ms, 0.034, buys, dumps, 0.115, 0.165, side="bid")
    c.p_shrink = True
    r_new = eng._cheap_exit12(ms, 0.034, buys, dumps, 0.115, 0.165, side="bid")
    assert r_old[5] and r_old[6] == pytest.approx(1.0)  # 1051's 12:35 bid: p 1.0 on one dump
    assert not r_new[5]  # p 0.5: 0.5 x 0.04 - 0.5 x 0.086 < 0 - no bid
    dumps3 = [(t0 + k * 7200.0, 22_642, 0.034 - 0.115) for k in range(3)]
    buys3 = [(t0 + k * 7200.0 + 5400.0, 22_838, 0.165 - 0.034) for k in range(3)]
    r3 = eng._cheap_exit12(ms, 0.034, buys3, dumps3, 0.115, 0.165, side="bid")
    assert r3[5] and r3[6] == pytest.approx(4 / 6)  # three of three: (3 + 1) / (3 + 3)


def test_n4_fewer_than_three_cases_is_thin_evidence(cfg, tmp_path):
    eng, states, now = _m1_engine(cfg, tmp_path, 500_000.0)
    states.pop("mA")
    states.pop("mN")
    eng._fv_split = None
    c = cfg.catcher
    c.under_fv_cap_pct, c.cheap_first, c.cheap_bid_market_pct = 0.0, True, 8.0
    c.evidence_min_sweeps, c.evidence_cap_pct, c.evidence_min_cases = 5, 5.0, 3
    eng.evidence = lambda n: {"C": (9, 9)}  # plenty of sweeps in 48 h
    eng.cheap_reach = lambda ms, n: (0.07, 0.15, 2, 6, 0.5, True, 0.5)  # but 2 dumps (the YES side's cases) in the window
    out = eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    q = [i for i in out if i.kind == "quote" and i.exchange_id == "C"]
    assert len(q) == 1 and abs(q[0].qty * 0.07 - 5_000) <= 1 and eng._cheap_cap["evidence"]["thin"] == {"C": [9, 2]}
    eng.cheap_reach = lambda ms, n: (0.07, 0.15, 3, 6, 0.5, True, 0.5)  # three: not thin
    out = eng._catchers(states, 100_000.0, False, now + 1, cash=500_000.0)
    q = [i for i in out if i.kind == "quote" and i.exchange_id == "C"]
    assert len(q) == 1 and abs(q[0].qty * 0.07 - 8_000) <= 1


def test_n5_entries_of_a_market_out_of_its_class_still_count_in_the_total(cfg, tmp_path):
    """Fix to deploy 121 (found by the replay of 124): a resting ladder entry in a market whose mid left the long-shot /
    near-certain bands (no class now) counts in the 30% total like any other; new entries wait while it is over."""
    eng = _ladder_engine(cfg, tmp_path)
    c = cfg.catcher
    c.touch_total_pct, c.touch_trim_per_loop = 3.0, 10
    now = 1_801_000_000.0
    eng.touch_list = lambda states, n: {"A": "bid"}
    ob, mb = _tq("B1", "bid", 0.25, 12_000, "B", "touch:eb0.250")  # 3,000 of cash, B's mid now 0.30: no class
    b = make_state(make_fv(0.30), bids=[(0.29, 1_000)], asks=[(0.31, 1_000)], mid="mB", ex="B", orders=[ob], meta={"B1": mb})
    a = make_state(make_fv(0.04), bids=[(0.05, 1_000)], asks=[(0.055, 1_000)], mid="mA", ex="A")
    out = eng.touch_layer({"mA": a, "mB": b}, 100_000.0, now)
    assert not [i for i in out if i.kind == "quote" and i.strategy.startswith("touch:e")]  # 3,000 of 3,000 used


def test_l1_ladder_stock_valued_on_its_own_size(cfg, tmp_path):
    """10-03 late decision item 1: the ladder's open stock walked alone down the others' book, not per share of the whole
    position's walk (the cheap side's size no longer weighs on it)."""
    eng = _ladder_engine(cfg, tmp_path)
    now = 1_801_000_000.0
    _lfill(eng, "A", now - 600, "buy", 0.10, 10_000, "touch:eb0.100")
    # we hold 110,000 YES (100,000 the cheap side's): the whole walk goes deep, the ladder's 10,000 alone fetch 0.10
    a = make_state(make_fv(0.03), bids=[(0.10, 10_000), (0.05, 200_000)], asks=[(0.11, 1_000)], mid="mA", ex="A",
                   position=110_000, avg_cost=0.12)
    b = eng.ladder_book({"mA": a}, now)
    assert b["open_val"] == pytest.approx(1_000.0) and b["score"] == pytest.approx(0.0)
    whole = (10_000 * 0.10 + 100_000 * 0.05) / 110_000
    assert b["open_val_pos"] == pytest.approx(10_000 * whole) and b["score_pos"] < -400


def test_l2_per_market_test_pauses_a_market_buying_far_more_than_it_sells(cfg, tmp_path):
    """10-03 late decision item 2: over the trailing 2 h its sells >= 30% of its buys, or it holds under one level: bids
    stay on; else no new bids there for 2 h (its resting ones trimmed, its offers stay), then tested again."""
    eng = _ladder_engine(cfg, tmp_path)
    c = cfg.catcher
    c.touch_test_hours, c.touch_test_ratio, c.touch_test_pause_h, c.touch_trim_per_loop = 2.0, 0.30, 2.0, 10
    now = 1_801_000_000.0
    eng.touch_list = lambda states, n: {"A": "bid", "B": "bid"}
    _lfill(eng, "A", now - 3000, "buy", 0.05, 100_000, "touch:eb0.050")  # A: bought 100,000, sold 10,000: fails
    _lfill(eng, "A", now - 2000, "sell", 0.055, 10_000, "touch:xa0.055")
    _lfill(eng, "B", now - 3000, "buy", 0.05, 30_000, "touch:eb0.050")  # B: bought 30,000, sold 10,000: passes
    _lfill(eng, "B", now - 2000, "sell", 0.055, 10_000, "touch:xa0.055")
    oa, ma = _tq("A1", "bid", 0.045, 20_000, "A", "touch:eb0.045")
    a = make_state(make_fv(0.04), bids=[(0.05, 1_000)], asks=[(0.055, 1_000)], mid="mA", ex="A", position=90_000,
                   avg_cost=0.05, orders=[oa], meta={"A1": ma})
    b = make_state(make_fv(0.04), bids=[(0.05, 1_000)], asks=[(0.055, 1_000)], mid="mB", ex="B", position=20_000,
                   avg_cost=0.05)
    out = eng.touch_layer({"mA": a, "mB": b}, 100_000.0, now)
    assert eng._touch_state["test_paused"] == ["A"]
    assert any(i.kind == "cancel" and i.cancel_order_ids == ["A1"] for i in out)  # A's resting bid trimmed
    assert not [i for i in out if i.kind == "quote" and i.exchange_id == "A" and i.strategy.startswith("touch:e")]
    assert [i for i in out if i.kind == "quote" and i.exchange_id == "B" and i.strategy.startswith("touch:e")]
    assert [i for i in out if i.kind == "quote" and i.exchange_id == "A" and i.strategy.startswith("touch:x")]  # offers stay
    eng._ladder_book_c = None
    eng.touch_layer({"mA": a, "mB": b}, 100_000.0, now + 3600)  # still paused within its 2 h
    assert eng._touch_state["test_paused"] == ["A"]
    eng._ladder_book_c = None
    eng.touch_layer({"mA": a, "mB": b}, 100_000.0, now + 7300)  # tested again: no buys in the last 2 h - on
    assert eng._touch_state["test_paused"] == []
    # holding less than one level's size passes whatever the ratio (1% of 100,000 at 0.05 = 20,000 shares)
    eng2 = _ladder_engine(cfg, tmp_path / "b")
    _lfill(eng2, "C", now - 3000, "buy", 0.05, 15_000, "touch:eb0.050")
    cm = make_state(make_fv(0.04), bids=[(0.05, 1_000)], asks=[(0.055, 1_000)], mid="mC", ex="C", position=15_000,
                    avg_cost=0.05)
    eng2.touch_list = lambda states, n: {"C": "bid"}
    eng2.touch_layer({"mC": cm}, 100_000.0, now)
    assert eng2._touch_state["test_paused"] == []


def test_l2_backstop_own_size_score_under_minus_five_pct_pauses_all_bids(cfg, tmp_path):
    eng = _ladder_engine(cfg, tmp_path)
    c = cfg.catcher
    c.touch_score_floor_pct, c.touch_score_hours = 5.0, 0.0
    now = 1_801_000_000.0
    eng.touch_list = lambda states, n: {"A": "bid"}
    _lfill(eng, "A", now - 600, "buy", 0.10, 100_000, "touch:eb0.100")  # 10,000 at cost
    a = make_state(make_fv(0.03), bids=[(0.06, 100_000)], asks=[(0.11, 1_000)], mid="mA", ex="A", position=100_000,
                   avg_cost=0.10)  # worth 6,000 on its own size: -4,000 = -4% of 100,000
    eng.touch_layer({"mA": a}, 100_000.0, now)
    assert not eng._touch_kv().get("bids_off")
    a2 = make_state(make_fv(0.03), bids=[(0.04, 100_000)], asks=[(0.11, 1_000)], mid="mA", ex="A", position=100_000,
                    avg_cost=0.10)  # 4,000: -6,000 = -6%
    eng._touch_score_at, eng._ladder_book_c = 0.0, None
    eng.touch_layer({"mA": a2}, 100_000.0, now + 400)
    st = eng._touch_kv()
    assert st.get("bids_off") and "under -5% of bankroll" in st.get("why")
