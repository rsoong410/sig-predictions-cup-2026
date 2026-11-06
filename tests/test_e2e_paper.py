"""End-to-end paper run on recorded fixtures against the simulated exchange."""

import json

import pytest

from sigcup.config import Config
from sigcup.db import Store, connect
from sigcup.demo import build_world
from sigcup.engine import Engine
from sigcup.executor import LiveExecutor, PaperExecutor
from sigcup.ratelimit import RateLimiter
from sigcup.tournament.client import TournamentClient, WritesDisabled
from sigcup.tournament.sim import ME


class Clock:
    def __init__(self, t=1_801_000_000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += s


@pytest.fixture
def world(tmp_path):
    clock = Clock()
    cfg = Config()
    cfg.general.db_path = str(tmp_path / "e2e.db")
    cfg.general.raw_db_path = str(tmp_path / "raw.db")
    cfg.general.host_role = "vps"
    cfg.fv.mapping_file = str(tmp_path / "mapping.csv")
    cfg.fv.overrides_file = str(tmp_path / "ov.csv")
    cfg.risk.stop_file = str(tmp_path / "STOP")
    store = Store.open(cfg.general.db_path, process="engine")
    sim, fair = build_world(store, tmp_path / "mapping.csv", clock=clock)
    return cfg, store, sim, fair, clock, tmp_path


def make_engine(cfg, store, sim, clock, *, live=False):
    client = TournamentClient(cfg.tournament, process="engine", transport=sim.transport(), api_key="test",
                              sleep=lambda s: None)
    if live:
        cfg.trading.live = True
        wclient = TournamentClient(cfg.tournament, process="engine", transport=sim.transport(), api_key="test",
                                   allow_writes=True, sleep=lambda s: None)
        ex = LiveExecutor(cfg, store, wclient, clock=clock)
    else:
        ex = PaperExecutor(cfg, store, clock=clock)
    return Engine(cfg, store, client, ex, clock=clock, depth_reads_per_loop=12)


def order_writes(sim):
    return [c for c in sim.calls if c[0] in ("POST", "DELETE") and c[1].startswith(("/api/v1/orders", "/orders"))]


def test_paper_run_places_nothing_and_logs_everything(world):
    cfg, store, sim, fair, clock, tmp = world
    eng = make_engine(cfg, store, sim, clock)
    reports = []
    for _ in range(12):
        reports.append(eng.step())
        clock.advance(10)
    assert order_writes(sim) == []  # PAPER: nothing reaches the exchange
    n_int = store.one("SELECT COUNT(*) c FROM intents")["c"]
    assert n_int > 0
    kinds = {r["kind"] for r in store.query("SELECT DISTINCT kind FROM intents")}
    assert "take" in kinds and "quote" in kinds
    # every intent carries FV, book and sizing reasoning
    row = store.one("SELECT * FROM intents WHERE kind='take' LIMIT 1")
    assert row["fv"] is not None and json.loads(row["book"]) and json.loads(row["sizing"])["qty"] > 0
    assert row["mode"] == "paper"
    # paper fills happened on the mispriced books, and P&L is positive at FV
    assert store.one("SELECT COUNT(*) c FROM paper_fills")["c"] > 0
    assert reports[-1]["bankroll"] > cfg.trading.starting_bankroll


def test_kill_switch_halts_within_one_loop(world):
    cfg, store, sim, fair, clock, tmp = world
    eng = make_engine(cfg, store, sim, clock)
    eng.step()
    before = store.one("SELECT COUNT(*) c FROM intents")["c"]
    open_before = store.one("SELECT COUNT(*) c FROM paper_orders WHERE status='open'")["c"]
    assert open_before > 0
    (tmp / "STOP").write_text("halt")
    clock.advance(10)
    rep = eng.step()
    assert rep["status"] == "stopped"
    assert store.one("SELECT COUNT(*) c FROM intents")["c"] == before  # no new intents
    assert store.one("SELECT COUNT(*) c FROM paper_orders WHERE status='open'")["c"] == 0
    (tmp / "STOP").unlink()
    clock.advance(10)
    assert eng.step().get("status") != "stopped"


def test_live_requires_live_flag(world):
    cfg, store, sim, fair, clock, tmp = world
    client = TournamentClient(cfg.tournament, transport=sim.transport(), api_key="t", allow_writes=True)
    with pytest.raises(WritesDisabled):
        LiveExecutor(cfg, store, client)  # cfg.trading.live is False


def test_live_mode_against_sim(world):
    cfg, store, sim, fair, clock, tmp = world
    eng = make_engine(cfg, store, sim, clock, live=True)
    for _ in range(6):
        eng.step()
        clock.advance(10)
    writes = order_writes(sim)
    assert writes, "live mode should send orders to the (simulated) exchange"
    assert any(c[1].endswith("/orders/batch") for c in writes)
    # we bought the mispriced offers: positive position value at fair prices
    sim_val = sim.cash + sum(q * fair.get(sim.by_exchange[ex].market_id, 0.5) for ex, q in sim.positions.items())
    # cash convention differs (NO shares cost 1-p); compare via the platform's own valuation instead
    pos = sim._positions_payload()
    assert pos["positions"], "expected fills in live sim"
    sent = store.one("SELECT COUNT(*) c FROM intents WHERE mode='live' AND status IN ('sent')")["c"]
    assert sent > 0
    assert sim_val > 0


def test_live_no_duplicate_quotes_no_repeat_takes_bounded_writes(world):
    """Regression for three live-mode bugs found against the simulator (see DECISIONS #43-45)."""
    import collections

    from sigcup.tournament.sim import ME

    cfg, store, sim, fair, clock, tmp = world
    eng = make_engine(cfg, store, sim, clock, live=True)
    for _ in range(20):
        eng.step()
        clock.advance(10)
        mine = [o for o in sim.orders.values() if o.owner == ME and o.open]
        per_side = collections.Counter((o.exchange_id, o.is_yes_bid) for o in mine)
        assert max(per_side.values(), default=0) <= 1, "duplicate resting quotes on one side"
    takes = store.one("SELECT COUNT(*) c FROM intents WHERE kind='take' AND status='sent'")["c"]
    assert takes == 6  # each mispriced offer is taken once, not every loop against a stale book
    writes = [c for c in sim.calls if c[0] != "GET"]
    assert len(writes) <= 20  # no churn: placements settle and stay
    # takes go first; any pair multi-leg comes after the take batch (pairs overlapping a take are dropped)
    first_batch = next(i for i, c in enumerate(sim.calls) if c[1].endswith("/orders/batch"))
    multis = [i for i, c in enumerate(sim.calls) if c[1].endswith("/orders/multi-leg")]
    assert all(first_batch < i for i in multis)


def test_stale_kalshi_cancels_quotes(world):
    cfg, store, sim, fair, clock, tmp = world
    eng = make_engine(cfg, store, sim, clock)
    eng.step()
    assert store.one("SELECT COUNT(*) c FROM paper_orders WHERE status='open' AND strategy='maker'")["c"] > 0
    clock.advance(700)  # Kalshi quotes now 11+ minutes old, no poller running
    eng.step()
    assert store.one("SELECT COUNT(*) c FROM paper_orders WHERE status='open' AND strategy='maker'")["c"] == 0
    assert store.one("SELECT COUNT(*) c FROM intents WHERE kind='quote' AND ts > ?", (clock.t - 1,))["c"] == 0


def test_live_failed_cancels_are_not_retried_forever(world):
    """A cancel that keeps failing (e.g. a closed market) must not burn the write budget every loop."""
    import httpx

    from sigcup.executor import LiveExecutor
    from sigcup.strategies.base import Intent

    cfg, store, sim, fair, clock, tmp = world
    cfg.trading.live = True
    calls = {"n": 0}

    def handler(req):
        if req.method == "DELETE" or req.url.path.endswith("/cancel-all"):
            calls["n"] += 1
            return httpx.Response(403, json={"error": {"code": "FORBIDDEN", "message": "market closed"}})
        return sim.transport().handle_request(req)

    wc = TournamentClient(cfg.tournament, transport=httpx.MockTransport(handler), api_key="k", allow_writes=True,
                          sleep=lambda s: None)
    ex = LiveExecutor(cfg, store, wc, clock=clock)
    for _ in range(5):
        it = Intent(strategy="maker", market_id="153", exchange_id="842", kind="cancel", cancel_order_ids=["999"])
        ex.execute([it], {}, "l")
    assert calls["n"] == 1  # a terminal (403) cancel failure is not retried; the order is treated as gone


def test_live_transient_cancel_failure_never_counts_as_done(world):
    """Review round 2 #1: a 503 on cancel must be retried, and the replacement must NOT go out meanwhile."""
    import httpx

    from sigcup.executor import LiveExecutor
    from sigcup.strategies.base import PRIORITY_QUOTE, Intent

    cfg, store, sim, fair, clock, tmp = world
    cfg.trading.live = True
    state = {"fail": True, "deletes": 0}
    inner = sim.transport()

    def handler(req):
        if req.method == "DELETE":
            state["deletes"] += 1
            if state["fail"]:
                return httpx.Response(503, json={"error": {"code": "SERVICE_UNAVAILABLE", "message": "busy"}})
        return inner.handle_request(req)

    wc = TournamentClient(cfg.tournament, transport=httpx.MockTransport(handler), api_key="k", allow_writes=True,
                          sleep=lambda s: None)
    ex = LiveExecutor(cfg, store, wc, clock=clock)
    exd = sim.markets["166"].exchange_id
    old = wc.place_order(__import__("sigcup.tournament.models", fromlist=["OrderRequest"]).OrderRequest(exd, "yes", "buy", 5, 0.30))
    for _ in range(3):
        q = Intent(strategy="maker", market_id="166", exchange_id=exd, kind="quote", side="bid", price=0.29, qty=5,
                   ttl_s=900, priority=PRIORITY_QUOTE, cancel_order_ids=[str(old.order_id)])
        ex.execute([q], {}, "l")
    mine = [o for o in sim.orders.values() if o.owner == ME and o.open and o.exchange_id == exd]
    assert [o.yes_price for o in mine] == [0.30]  # the old bid is still there, no replacement stacked on it
    assert state["deletes"] >= 3  # retried every loop
    state["fail"] = False
    ex.execute([Intent(strategy="maker", market_id="166", exchange_id=exd, kind="quote", side="bid", price=0.29, qty=5,
                       ttl_s=900, priority=PRIORITY_QUOTE, cancel_order_ids=[str(old.order_id)])], {}, "l")
    mine = [o for o in sim.orders.values() if o.owner == ME and o.open and o.exchange_id == exd]
    assert [o.yes_price for o in mine] == [0.29]


def test_live_engine_cancels_orphan_orders_on_its_first_read(world):
    """10-01 15:51/15:56: a deploy restart killed the engine mid-request; the platform accepted the order
    and nothing recorded it. The next engine's first orders read cancels any open order with no record."""
    from sigcup.engine import Engine
    from sigcup.executor import LiveExecutor
    from sigcup.tournament.models import OrderRequest

    cfg, store, sim, fair, clock, tmp = world
    cfg.trading.live = True
    wc = TournamentClient(cfg.tournament, transport=sim.transport(), api_key="k", allow_writes=True, sleep=lambda s: None)
    exd = sim.markets["166"].exchange_id
    orphan = wc.place_order(OrderRequest(exd, "yes", "buy", 500, 0.05))  # placed, never recorded in t_orders
    eng = Engine(cfg, store, wc, LiveExecutor(cfg, store, wc, clock=clock), clock=clock)
    eng.account_state(clock(), [exd])
    mine = [o for o in sim.orders.values() if o.owner == ME and o.open and o.exchange_id == exd]
    assert not mine and str(orphan.order_id)
    assert store.one("SELECT COUNT(*) c FROM events_log WHERE msg LIKE 'cancelled an open order with no record%'")["c"] == 1


def test_stopping_executor_starts_no_new_placement(world):
    from sigcup.executor import LiveExecutor
    from sigcup.strategies.base import PRIORITY_QUOTE, Intent

    cfg, store, sim, fair, clock, tmp = world
    cfg.trading.live = True
    wc = TournamentClient(cfg.tournament, transport=sim.transport(), api_key="k", allow_writes=True, sleep=lambda s: None)
    ex = LiveExecutor(cfg, store, wc, clock=clock)
    ex.stopping = True
    exd = sim.markets["166"].exchange_id
    q = Intent(strategy="maker", market_id="166", exchange_id=exd, kind="quote", side="bid", price=0.05, qty=5,
               ttl_s=900, priority=PRIORITY_QUOTE)
    ex.execute([q], {}, "l")
    assert q.status == "deferred" and not [o for o in sim.orders.values() if o.owner == ME and o.open and o.exchange_id == exd]
