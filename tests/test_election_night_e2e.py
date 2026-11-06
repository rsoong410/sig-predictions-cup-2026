"""Election-night rehearsal on the simulator: a race gets called on Kalshi, stale student orders get swept."""

import pytest

from sigcup.config import Config
from sigcup.db import Store
from sigcup.demo import build_world
from sigcup.engine import Engine
from sigcup.executor import LiveExecutor, PaperExecutor
from sigcup.kalshi.reader import KalshiReader, KQuote
from sigcup.tournament.client import TournamentClient
from sigcup.tournament.sim import ME

GA_D, GA_R = "166", "167"  # Georgia Governor D / R
K_D, K_R = "GOVPARTYGA-26-D", "GOVPARTYGA-26-R"


class Clock:
    def __init__(self, t=1_801_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def set_kalshi(store, clock, d_mid, spread=0.01):
    r = KalshiReader(Config().kalshi, store=store)
    r.store_quotes([
        KQuote(K_D, clock.t, d_mid - spread / 2, d_mid + spread / 2, 100, 100, None, 0, 0, "active", None),
        KQuote(K_R, clock.t, 1 - d_mid - spread / 2, 1 - d_mid + spread / 2, 100, 100, None, 0, 0, "active", None),
    ])


@pytest.fixture
def night(tmp_path):
    clock = Clock()
    cfg = Config()
    cfg.general.db_path = str(tmp_path / "en.db")
    cfg.general.host_role = "vps"
    cfg.fv.mapping_file = str(tmp_path / "mapping.csv")
    cfg.fv.overrides_file = str(tmp_path / "ov.csv")
    cfg.risk.stop_file = str(tmp_path / "STOP")
    cfg.trading.mode = "election_night"
    store = Store.open(cfg.general.db_path)
    sim, _ = build_world(store, tmp_path / "mapping.csv", clock=clock, n_mispriced=0)
    exd, exr = sim.markets[GA_D].exchange_id, sim.markets[GA_R].exchange_id
    # stale student orders left over from the afternoon
    sim.seed_quote(exd, 0.40, 0.60, size=300, owner="student")
    sim.seed_quote(exr, 0.45, 0.62, size=300, owner="student")
    set_kalshi(store, clock, 0.485)
    return cfg, store, sim, clock, exd, exr


def engine(cfg, store, sim, clock, live=False):
    rc = TournamentClient(cfg.tournament, transport=sim.transport(), api_key="k", sleep=lambda s: None)
    if live:
        cfg.trading.live = True
        wc = TournamentClient(cfg.tournament, transport=sim.transport(), api_key="k", allow_writes=True,
                              sleep=lambda s: None)
        ex = LiveExecutor(cfg, store, wc, clock=clock)
    else:
        ex = PaperExecutor(cfg, store, clock=clock)
    return Engine(cfg, store, rc, ex, clock=clock, depth_reads_per_loop=12)


def step(eng, clock, store, d_mid=None, dt=5):
    clock.t += dt
    if d_mid is not None:
        set_kalshi(store, clock, d_mid)
    return eng.step()


def test_taker_sweeps_on_the_way_up(night):
    """Before any call, election-night t = 1.5 already takes orders far from the moving Kalshi FV."""
    cfg, store, sim, clock, exd, exr = night
    eng = engine(cfg, store, sim, clock)
    rep = eng.step()
    assert rep["called"] == 0
    assert store.one("SELECT COUNT(*) c FROM intents WHERE kind='quote'")["c"] == 0  # taker-only night
    step(eng, clock, store, 0.70)  # Kalshi moves; nothing called yet
    takes = {r["market_id"]: r for r in store.query("SELECT * FROM intents WHERE strategy='taker'")}
    assert takes[GA_D]["side"] == "bid" and takes[GA_D]["price"] == pytest.approx(0.60)
    assert takes[GA_R]["side"] == "ask"
    assert store.one("SELECT COUNT(*) c FROM intents WHERE strategy='election_night'")["c"] == 0


def test_race_call_pins_fv_and_sweeps_what_the_taker_could_not(night):
    cfg, store, sim, clock, exd, exr = night
    # Orders only the post-call rules reach: D offer at 0.96 (pre-call FV 0.965 - t = 0.95 < 0.96)
    # and an R bid at 0.035 (pre-call R FV 0.035 + t = 0.05 > 0.035).
    sim.seed_quote(exd, None, 0.96, size=200, owner="student")
    sim.seed_quote(exr, 0.035, None, size=200, owner="student")
    eng = engine(cfg, store, sim, clock)
    eng.step()
    step(eng, clock, store, 0.965)  # first poll above 95%: not yet called
    assert store.one("SELECT COUNT(*) c FROM intents WHERE strategy='election_night'")["c"] == 0
    assert not store.query("SELECT 1 FROM paper_fills WHERE exchange_id=? AND price=0.96", (exd,))
    rep = step(eng, clock, store, 0.97)  # second poll: called YES for D, NO for R
    assert rep["called"] >= 2
    fv = store.one("SELECT fv, source FROM fv_log WHERE market_id=? ORDER BY ts DESC LIMIT 1", (GA_D,))
    assert fv["source"] == "called" and fv["fv"] == pytest.approx(0.99)
    assert store.one("SELECT COUNT(*) c FROM intents WHERE strategy='election_night'")["c"] >= 1
    d_fill = store.one("SELECT SUM(yes_qty) q FROM paper_fills WHERE exchange_id=? AND price=0.96", (exd,))["q"]
    r_fill = store.one("SELECT SUM(yes_qty) q FROM paper_fills WHERE exchange_id=? AND price=0.035", (exr,))["q"]
    assert d_fill == 200 and r_fill == -200  # bought the stale offer, sold into the stale bid


def test_walk_back_uncalls(night):
    cfg, store, sim, clock, exd, exr = night
    eng = engine(cfg, store, sim, clock)
    eng.step()
    step(eng, clock, store, 0.70)
    step(eng, clock, store, 0.96)
    assert step(eng, clock, store, 0.80)["called"] == 0
    assert store.one("SELECT COUNT(*) c FROM intents WHERE strategy='election_night'")["c"] == 0


def test_live_sweep_respects_order_cap(night):
    cfg, store, sim, clock, exd, exr = night
    cfg.election_night.max_orders_per_min = 1
    eng = engine(cfg, store, sim, clock, live=True)
    eng.step()
    step(eng, clock, store, 0.70)
    step(eng, clock, store, 0.965)
    step(eng, clock, store, 0.97)
    orders = [o for o in sim.orders.values() if o.owner == ME]
    assert len(orders) <= 1  # cap of 1 order per minute held
    deferred = store.one("SELECT COUNT(*) c FROM intents WHERE status='deferred'")["c"]
    assert deferred >= 1
    clock.t += 61
    set_kalshi(store, clock, 0.975)
    eng.step()
    assert len([o for o in sim.orders.values() if o.owner == ME]) <= 2
