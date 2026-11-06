"""Election night targets SIG's resting quotes (decision 10-01 #6): sweep through the SIG-size level,
spend the per-minute order cap on the biggest prizes first, and paper mode obeys the same cap."""

import pytest

from sigcup.config import Config
from sigcup.db import Store
from sigcup.demo import build_world
from sigcup.executor import LiveExecutor, PaperExecutor, take_value
from sigcup.strategies import election_night as en
from sigcup.strategies import taker
from sigcup.strategies.base import PRIORITY_PAIR, PRIORITY_TAKE, Intent
from sigcup.tournament.client import TournamentClient
from sigcup.tournament.sim import ME

from conftest import make_fv, make_state

BANK = 100_000.0


def by_side(intents):
    return {i.side: i for i in intents}


def test_election_night_sweeps_through_to_the_sig_level(cfg, risk):
    cfg.trading.mode = "election_night"
    # three small orders in front of SIG's stale 1,000-share offer; all clear FV - 1.5
    ms = make_state(make_fv(0.80), asks=[(0.60, 50), (0.61, 50), (0.62, 50), (0.64, 1000), (0.70, 40)])
    out = by_side(taker.generate(ms, cfg, risk, BANK))
    assert out["bid"].price == pytest.approx(0.64)  # reaches SIG's level (4th) and stops there
    assert out["bid"].qty == 1150
    assert out["bid"].sizing["sig_level"] == [0.64, 1000]
    assert "incl SIG-size 1000@0.640" in out["bid"].reason


def test_election_night_hits_the_sig_bid_through_small_bids(cfg, risk):
    cfg.trading.mode = "election_night"
    ms = make_state(make_fv(0.20), bids=[(0.40, 30), (0.39, 30), (0.38, 30), (0.36, 2000)])
    out = by_side(taker.generate(ms, cfg, risk, BANK))
    assert out["ask"].price == pytest.approx(0.36) and out["ask"].qty == 2090


def test_normal_mode_keeps_max_depth_levels(cfg, risk):
    ms = make_state(make_fv(0.80), asks=[(0.60, 50), (0.61, 50), (0.62, 50), (0.64, 1000)])
    out = by_side(taker.generate(ms, cfg, risk, BANK))
    assert out["bid"].price == pytest.approx(0.62) and out["bid"].qty == 150
    assert "sig_level" not in out["bid"].sizing


def test_election_night_without_a_sig_level_is_unchanged(cfg, risk):
    cfg.trading.mode = "election_night"
    ms = make_state(make_fv(0.80), asks=[(0.60, 50), (0.61, 50), (0.62, 50), (0.64, 400)])
    out = by_side(taker.generate(ms, cfg, risk, BANK))
    assert out["bid"].price == pytest.approx(0.62) and out["bid"].qty == 150  # 400 < maker.sig_min_size


def test_called_sweep_logs_the_sig_levels(cfg, risk):
    cfg.trading.mode = "election_night"
    fv = en.called_fv(make_fv(0.97), "yes", cfg.election_night)
    ms = make_state(fv, asks=[(0.60, 100), (0.64, 1000), (0.975, 100)])
    out = en.generate(ms, cfg, risk, BANK)
    assert out[0].sizing["sig_levels"] == [[0.64, 1000]] and "incl SIG-size 1000 sh" in out[0].reason


def _take(mid, ex, fv, price, qty, side="bid"):
    return Intent(strategy="taker", market_id=mid, exchange_id=ex, kind="take", side=side, price=price, qty=qty,
                  fv=fv, ttl_s=10, priority=PRIORITY_TAKE)


class Clock:
    def __init__(self, t=1_801_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def world(tmp_path):
    clock = Clock()
    cfg = Config()
    cfg.general.db_path = str(tmp_path / "s.db")
    cfg.general.host_role = "vps"
    cfg.fv.mapping_file = str(tmp_path / "mapping.csv")
    cfg.fv.overrides_file = str(tmp_path / "ov.csv")
    cfg.risk.stop_file = str(tmp_path / "STOP")
    store = Store.open(cfg.general.db_path, process="engine")
    sim, fair = build_world(store, tmp_path / "mapping.csv", clock=clock)
    return cfg, store, sim, clock


def test_take_value_is_edge_times_size():
    assert take_value(_take("1", "e", 0.80, 0.70, 1000)) == pytest.approx(100.0)
    assert take_value(_take("1", "e", 0.20, 0.30, 500, side="ask")) == pytest.approx(50.0)


def test_live_order_cap_goes_to_the_sig_size_take_first(world):
    cfg, store, sim, clock = world
    cfg.trading.live = True
    cfg.trading.mode = "election_night"
    wc = TournamentClient(cfg.tournament, transport=sim.transport(), api_key="k", allow_writes=True, sleep=lambda s: None)
    ex = LiveExecutor(cfg, store, wc, clock=clock)
    ex.order_times.extend([clock.t] * (cfg.election_night.max_orders_per_min - 1))  # one order left this minute
    small = _take("166", sim.markets["166"].exchange_id, 0.80, 0.60, 50)  # 20 pts/share, worth 10
    sig = _take("167", sim.markets["167"].exchange_id, 0.80, 0.70, 1000)  # 10 pts/share, worth 100
    ex.execute([small, sig], {}, "l1")  # the allocator hands them over by edge per share: small first
    st = {r["intent_id"]: r["status"] for r in store.query("SELECT intent_id, status FROM intents")}
    assert st[small.intent_id] == "deferred" and st[sig.intent_id] != "deferred"
    assert [o.qty for o in sim.orders.values() if o.owner == ME] == [1000]


def test_live_batch_results_exactly_as_the_platform_sent_them(world):
    """10-01 live regression: a batch result with data.error as a STRING crashed the engine step, and a
    sell stored as buy-NO came back with a negative remainingQuantity. Responses copied from the raw log."""
    import httpx

    cfg, store, sim, clock = world
    cfg.trading.live = True
    body = {"results": [
        {"index": 0, "ok": True, "status": 200, "data": {"orderId": 931970, "exchangeId": "1038", "open": True,
                                                       "remainingQuantity": -3749, "quantityTraded": 0, "totalCost": 0,
                                                       "fillPrice": 0, "action": "buy", "side": "no", "price": 0.645,
                                                       "quantity": 3749, "terminalReasonCode": None}},
        {"index": 1, "ok": False, "status": 400, "data": {"error": "Invalid expirationDate",
                                                        "details": "Expiration date must be in the future"}}]}

    def handler(req):
        if req.url.path.endswith("/orders/batch"):
            return httpx.Response(200, json=body)
        return sim.transport().handle_request(req)

    wc = TournamentClient(cfg.tournament, transport=httpx.MockTransport(handler), api_key="k", allow_writes=True,
                          sleep=lambda s: None)
    ex = LiveExecutor(cfg, store, wc, clock=clock)
    a = _take("153", "1038", 0.30, 0.355, 3749, side="ask")
    b = _take("387", "1076", 0.99, 0.97, 24)
    ex.execute([a, b], {}, "l1")  # must not raise
    st = {r["intent_id"]: r["status"] for r in store.query("SELECT intent_id, status FROM intents")}
    assert st[a.intent_id] == "sent" and st[b.intent_id] == "rejected"
    assert store.one("SELECT quantity FROM t_orders WHERE order_id='931970'")["quantity"] == 3749
    assert ex.placed_since_read["931970"] == 3749


def test_small_batches_when_the_engine_is_slow(world):
    """10-01: the platform processed ~6 s per order inside a batch; trading.max_batch_orders keeps writes short."""
    cfg, store, sim, clock = world
    cfg.trading.live = True
    cfg.trading.max_batch_orders = 2
    wc = TournamentClient(cfg.tournament, transport=sim.transport(), api_key="k", allow_writes=True, sleep=lambda s: None)
    ex = LiveExecutor(cfg, store, wc, clock=clock)
    takes = [_take(m, sim.markets[m].exchange_id, 0.80, 0.01, 1) for m in ("166", "167", "153", "154", "260")]
    ex.execute(takes, {}, "l1")
    sizes = [len(c[2]["orders"]) for c in sim.calls if c[0] == "POST" and c[1].endswith("/orders/batch")]
    assert sizes == [2, 2, 1]


def test_paper_obeys_the_election_night_order_cap(world):
    cfg, store, sim, clock = world
    cfg.trading.mode = "election_night"
    px = PaperExecutor(cfg, store, clock=clock)
    ex = sim.markets["166"].exchange_id
    ms = make_state(make_fv(0.80), asks=[(0.60, 100_000)], mid="166", ex=ex)
    n = cfg.election_night.max_orders_per_min
    its = [_take("166", ex, 0.80, 0.60, 1 + k) for k in range(n + 5)]
    px.execute(its, {"166": ms}, "l1")
    st = {r["intent_id"]: r["status"] for r in store.query("SELECT intent_id, status FROM intents")}
    deferred = [i for i in its if st[i.intent_id] == "deferred"]
    assert len(deferred) == 5 and {i.qty for i in deferred} == {1, 2, 3, 4, 5}  # the smallest prizes wait
    clock.t += 30
    px.execute([_take("166", ex, 0.80, 0.60, 7)], {"166": ms}, "l2")  # same minute: still full
    assert store.one("SELECT status FROM intents ORDER BY ts DESC, rowid DESC LIMIT 1")["status"] == "deferred"
    clock.t += 31
    px.execute([_take("166", ex, 0.80, 0.60, 7)], {"166": ms}, "l3")  # a minute later: room again
    assert store.one("SELECT status FROM intents ORDER BY ts DESC, rowid DESC LIMIT 1")["status"] != "deferred"


def test_paper_cap_keeps_pair_groups_whole(world):
    cfg, store, sim, clock = world
    cfg.trading.mode = "election_night"
    px = PaperExecutor(cfg, store, clock=clock)
    px.order_times.extend([clock.t] * (cfg.election_night.max_orders_per_min - 1))  # room for one order
    legs = [Intent(strategy="pairs", market_id=m, exchange_id=sim.markets[m].exchange_id, kind="pair", side="bid",
                   price=0.45, qty=10, fv=0.5, group_id="g1", ttl_s=10, priority=PRIORITY_PAIR) for m in ("166", "167")]
    px.execute(legs, {}, "l1")
    st = [store.one("SELECT status FROM intents WHERE intent_id=?", (i.intent_id,))["status"] for i in legs]
    assert st == ["deferred", "deferred"]


def test_paper_has_no_order_cap_outside_election_night(world):
    cfg, store, sim, clock = world
    px = PaperExecutor(cfg, store, clock=clock)
    ex = sim.markets["166"].exchange_id
    its = [_take("166", ex, 0.80, 0.60, 1) for _ in range(cfg.election_night.max_orders_per_min + 5)]
    px.execute(its, {}, "l1")
    assert store.one("SELECT COUNT(*) c FROM intents WHERE status='deferred'")["c"] == 0
