"""Ladder variant and the t = 2 counterfactual (decisions 10-01 12:15, #2 and #3)."""

import pytest

from sigcup.config import Config
from sigcup.db import Store
from sigcup.demo import build_world
from sigcup.engine import Engine
from sigcup.executor import PaperExecutor
from sigcup.prices import ask_price
from sigcup.strategies import ladder
from sigcup.strategies.base import PRIORITY_QUOTE, QuoteMeta
from sigcup.tournament.client import TournamentClient

from conftest import make_fv, make_order, make_state

BANK = 100_000.0


def on(cfg):
    cfg.maker.ladder_enabled = True
    return cfg


def quotes(intents):
    return {(i.strategy, i.side): i for i in intents if i.kind == "quote"}


def test_levels_prices_sizes_and_tags(cfg, risk):
    ms = make_state(make_fv(0.50, spread=0.01), bids=[(0.49, 100)], asks=[(0.51, 100)])
    q = quotes(ladder.generate(ms, on(cfg), risk, BANK, live=False))
    # s_eff = 3 + 0.5 = 3.5 pts; level o sits at s_eff + (o - 3.5) = o pts from FV
    want = {6: (0.44, 0.56), 10: (0.40, 0.60), 15: (0.35, 0.65), 25: (0.25, 0.75)}
    for o, (b, a) in want.items():
        assert q[(f"ladder{o}", "bid")].price == pytest.approx(b) and q[(f"ladder{o}", "ask")].price == pytest.approx(a)
    assert q[("ladder25", "ask")].qty == int(30 / 0.25) and q[("ladder6", "bid")].qty == int(30 / 0.44)
    assert all(i.ttl_s == cfg.maker.quote_ttl_s for i in q.values())
    # after the maker's quotes; deepest first (per SUSQie at risk they earned ~3x in the 10-01 replay)
    assert [q[(f"ladder{o}", "bid")].priority for o in (25, 15, 10, 6)] == [PRIORITY_QUOTE + k for k in (1, 2, 3, 4)]


def _eng(cfg):
    from sigcup.engine import Engine

    eng = Engine.__new__(Engine)  # only allocate() is used
    eng.cfg = cfg
    return eng


def test_ladder_budget_funds_deep_levels_first(cfg, risk):
    on(cfg)
    ms = make_state(make_fv(0.50))
    its = ladder.generate(ms, cfg, risk, BANK, live=False)
    cfg.maker.ladder_budget_pct = 0.12  # 120 SUSQies: the 25 and 15 levels (4 x 30) only
    kept = {i.strategy for i in _eng(cfg).allocate(its, {ms.market_id: ms}, BANK) if i.qty > 0}
    assert kept == {"ladder25", "ladder15"}


def test_maker_quotes_cannot_use_the_ladder_share(cfg, risk):
    from sigcup.strategies import maker

    on(cfg)
    ms = make_state(make_fv(0.50), bids=[(0.40, 100)], asks=[(0.60, 100)])
    its = maker.generate(ms, cfg, risk, BANK) + ladder.generate(ms, cfg, risk, BANK, live=False)
    cfg.maker.max_total_pct = 2.0  # 2,000 SUSQies: less than the maker's two Kelly-sized quotes alone
    out = _eng(cfg).allocate(its, {ms.market_id: ms}, BANK)
    lad = [i for i in out if i.strategy.startswith("ladder") and i.qty > 0]
    assert len(lad) == 8  # the whole ladder (8 x ~30) is funded from its reserved share
    mk = sum(i.qty * (i.price if i.side == "bid" else 1 - i.price) for i in out if i.strategy == "maker")
    assert mk <= 2000 - sum(i.qty * (i.price if i.side == "bid" else 1 - i.price) for i in lad) + 1e-6


def test_no_ladder_no_reserve(cfg, risk):
    from sigcup.strategies import maker

    ms = make_state(make_fv(0.50), bids=[(0.40, 100)], asks=[(0.60, 100)])
    its = maker.generate(ms, cfg, risk, BANK)
    want = {i.side: i.qty for i in its if i.kind == "quote"}
    out = _eng(cfg).allocate(its, {ms.market_id: ms}, BANK)
    assert {i.side: i.qty for i in out if i.kind == "quote"} == want  # unchanged when the ladder is off


def test_off_by_default_and_paper_only(cfg, risk):
    ms = make_state(make_fv(0.50))
    assert ladder.generate(ms, cfg, risk, BANK, live=False) == []
    assert ladder.generate(ms, on(cfg), risk, BANK, live=True) == []  # LIVE alone never turns it on
    cfg.maker.ladder_live = True
    assert quotes(ladder.generate(ms, cfg, risk, BANK, live=True))


def test_extreme_fv_drops_levels_out_of_range(cfg, risk):
    ms = make_state(make_fv(0.95))
    q = quotes(ladder.generate(ms, on(cfg), risk, BANK, live=False))
    assert not any(side == "ask" for _, side in q)  # 0.95 + 6 pts > 0.995
    assert {t for t, side in q} == {"ladder6", "ladder10", "ladder15", "ladder25"}


def test_never_crosses_the_book(cfg, risk):
    ms = make_state(make_fv(0.50), bids=[(0.57, 100)], asks=[(0.58, 100)])  # someone bids above our 0.56 ask
    q = quotes(ladder.generate(ms, on(cfg), risk, BANK, live=False))
    assert ("ladder6", "ask") not in q and ("ladder10", "ask") in q


def _resting(ms, oid, tag_, side, price, qty, fv_at):
    o = make_order(oid, side, price, qty)
    ms.open_orders.append(o)
    ms.quote_meta[oid] = QuoteMeta(oid, side, price, qty, fv_at, tag_)


def test_keeps_a_level_within_tolerance_and_reprices_beyond(cfg, risk):
    on(cfg)
    ms = make_state(make_fv(0.50))
    _resting(ms, "a25", "ladder25", "ask", 0.75, 120, 0.50)
    assert ("ladder25", "ask") not in quotes(ladder.generate(ms, cfg, risk, BANK, live=False))
    ms.fv = make_fv(0.53)  # 3 pts: inside 25 x 0.2 = 5 pts of tolerance, so the level stays
    assert ("ladder25", "ask") not in quotes(ladder.generate(ms, cfg, risk, BANK, live=False))
    ms.fv = make_fv(0.57)  # 7 pts: re-priced, replacing the old order
    it = quotes(ladder.generate(ms, cfg, risk, BANK, live=False))[("ladder25", "ask")]
    assert it.price == pytest.approx(0.82) and it.cancel_order_ids == ["a25"]


def test_fv_moving_through_a_resting_level_replaces_it_urgently(cfg, risk):
    """Live safety (10-01 go-live): Kalshi moved through our 3.5 ask -> it must go now, not at quote priority."""
    on(cfg)
    cfg.maker.ladder_offsets_pts = [3.5, 6, 10, 15, 25]
    ms = make_state(make_fv(0.53))  # FV jumped from 0.50: our 0.535 ask now has 0.5 pt of edge (< 1)
    _resting(ms, "a35", "ladder3.5", "ask", 0.535, 100, 0.50)
    it = quotes(ladder.generate(ms, cfg, risk, BANK, live=False))[("ladder3.5", "ask")]
    assert it.priority == 0 and it.cancel_order_ids == ["a35"] and it.price == pytest.approx(0.565)
    assert "ADVERSE" in it.reason


def test_adverse_level_out_of_range_is_cancelled_urgently(cfg, risk):
    on(cfg)
    ms = make_state(make_fv(0.97))  # the 6-pt ask (was 0.56 at FV 0.50) is now far below FV, and 0.97+6 > 0.995
    _resting(ms, "a6", "ladder6", "ask", 0.56, 50, 0.50)
    out = [i for i in ladder.generate(ms, cfg, risk, BANK, live=False) if i.cancel_order_ids == ["a6"]]
    assert len(out) == 1 and out[0].kind == "cancel" and out[0].priority == 0


def test_level_qty_shares_mode(cfg, risk):
    on(cfg)
    cfg.maker.ladder_level_qty = 100
    cfg.maker.ladder_offsets_pts = [3.5, 6, 10, 15, 25]
    q = quotes(ladder.generate(make_state(make_fv(0.50)), cfg, risk, BANK, live=False))
    assert len(q) == 10 and all(i.qty == 100 for i in q.values())
    assert q[("ladder3.5", "ask")].price == pytest.approx(0.535) and q[("ladder3.5", "bid")].price == pytest.approx(0.465)


def test_single_level_maker_off_keeps_the_ladder(cfg, risk):
    from sigcup.strategies import maker

    on(cfg)
    cfg.maker.single_level = False
    ms = make_state(make_fv(0.50), bids=[(0.40, 100)], asks=[(0.60, 100)],
                    orders=[make_order("m1", "bid", 0.465, 500)])  # a maker quote left from before
    out = maker.generate(ms, cfg, risk, BANK)
    assert [i.kind for i in out] == ["cancel"] and out[0].cancel_order_ids == ["m1"]
    assert quotes(ladder.generate(ms, cfg, risk, BANK, live=False))


def test_stale_fv_pulls_every_level_urgently(cfg, risk):
    on(cfg)
    ms = make_state(make_fv(0.50, stale=True, age=1200))
    _resting(ms, "b6", "ladder6", "bid", 0.44, 60, 0.50)
    out = ladder.generate(ms, cfg, risk, BANK, live=False)
    assert len(out) == 1 and out[0].kind == "cancel" and out[0].cancel_order_ids == ["b6"] and out[0].priority == 0


def test_switched_off_cancels_leftovers(cfg, risk):
    ms = make_state(make_fv(0.50))
    _resting(ms, "b6", "ladder6", "bid", 0.44, 60, 0.50)
    out = ladder.generate(ms, cfg, risk, BANK, live=False)
    assert [i.cancel_order_ids for i in out] == [["b6"]]


def test_maker_ignores_ladder_orders(cfg, risk):
    from sigcup.strategies import maker

    ms = make_state(make_fv(0.50), bids=[(0.40, 100)], asks=[(0.60, 100)])
    _resting(ms, "b6", "ladder6", "bid", 0.44, 60, 0.50)
    assert ms.maker_quotes("bid") == []
    assert all("b6" not in i.cancel_order_ids for i in maker.generate(ms, cfg, risk, BANK))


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
    cfg.general.db_path = str(tmp_path / "l.db")
    cfg.general.host_role = "vps"
    cfg.fv.mapping_file = str(tmp_path / "mapping.csv")
    cfg.fv.overrides_file = str(tmp_path / "ov.csv")
    cfg.risk.stop_file = str(tmp_path / "STOP")
    store = Store.open(cfg.general.db_path, process="engine")
    sim, fair = build_world(store, tmp_path / "mapping.csv", clock=clock)
    client = TournamentClient(cfg.tournament, transport=sim.transport(), api_key="k", sleep=lambda s: None)
    eng = Engine(cfg, store, client, PaperExecutor(cfg, store, clock=clock), clock=clock, depth_reads_per_loop=12)
    return cfg, store, sim, fair, clock, eng


def test_paper_ladder_rests_and_a_sweep_fills_it_per_level(world):
    cfg, store, sim, fair, clock, eng = world
    on(cfg)
    mid = next(m for m, f in sorted(fair.items()) if 0.35 < f < 0.65)
    ex = sim.markets[mid].exchange_id
    eng.step()
    rows = store.query("SELECT strategy, side, price FROM paper_orders WHERE status='open' AND exchange_id=? "
                       "AND strategy LIKE 'ladder%'", (ex,))
    # 237 markets of ladders exceed the ladder's share of the budget: the deep levels are funded first
    assert {"ladder25", "ladder15"} <= {r["strategy"] for r in rows}
    asks = {r["strategy"]: r["price"] for r in rows if r["side"] == "ask"}
    clock.t += 10
    sim.seed_quote(ex, None, 0.99, size=2_000, owner="student")  # real books have offers all the way up (10-01)
    r = sim.submit_other(ex, True, 0.995, 3_000, owner="sweeper")  # walks every offer up to 0.995
    assert r["quantityTraded"] > 0
    clock.t += 10
    for _ in range(3):
        eng.step()
        clock.t += 10
    fills = {r["strategy"]: r for r in store.query(
        "SELECT strategy, SUM(-yes_qty) q, MAX(price) p FROM paper_fills WHERE exchange_id=? GROUP BY strategy", (ex,))}
    assert set(asks) <= set(fills)  # every resting ask level was paid by the sweep, at its own price
    assert all(fills[t]["p"] == pytest.approx(p) and fills[t]["q"] > 0 for t, p in asks.items())


def test_counterfactual_t2_is_logged_never_sent(world):
    cfg, store, sim, fair, clock, eng = world
    mid = next(m for m, f in sorted(fair.items()) if 0.35 < f < 0.65 and m not in ("166",))
    ex = sim.markets[mid].exchange_id
    p = ask_price(fair[mid] - 0.03)  # 3 pts under FV: t = 4 leaves it, t = 2 would take it
    sim.seed_quote(ex, None, p, size=300, owner="student")
    for _ in range(3):
        eng.step()
        clock.t += 10
    cf = store.query("SELECT * FROM counterfactuals WHERE market_id=?", (mid,))
    assert cf and cf[0]["name"] == "taker_t2" and cf[0]["side"] == "bid" and cf[0]["fv_conf"] == "high"
    assert cf[0]["edge_pts"] == pytest.approx((fair[mid] - p) * 100, abs=0.6) and cf[0]["kalshi_spread"] is not None
    assert not store.query("SELECT 1 FROM intents WHERE market_id=? AND kind='take'", (mid,))
    assert not store.query("SELECT 1 FROM paper_fills WHERE market_id=? AND strategy='taker'", (mid,))
    from sigcup.operator.report import counterfactual_lines

    line = counterfactual_lines(store, 0)[0]
    assert line.startswith("counterfactual taker_t2 (logged, never sent): 1 opportunities in 1 markets")


def test_counterfactual_off_when_zero(world):
    cfg, store, sim, fair, clock, eng = world
    cfg.taker.counterfactual_t_pts = 0
    mid = next(m for m, f in sorted(fair.items()) if 0.35 < f < 0.65)
    sim.seed_quote(sim.markets[mid].exchange_id, None, ask_price(fair[mid] - 0.03), size=300, owner="student")
    eng.step()
    assert store.one("SELECT COUNT(*) c FROM counterfactuals")["c"] == 0
