"""10-02 add-on 4 item 4: packed batches, reconciled with GET /orders?status=open after every batch."""

import json

import pytest

from sigcup.config import Config
from sigcup.db import Store
from sigcup.demo import build_world
from sigcup.executor import LiveExecutor
from sigcup.strategies.base import PRIORITY_QUOTE, Intent
from sigcup.tournament.client import TournamentClient
from sigcup.tournament.sim import ME


class Clock:
    def __init__(self, t=1_801_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def world(tmp_path):
    clock = Clock()
    cfg = Config()
    cfg.general.db_path = str(tmp_path / "b.db")
    cfg.general.host_role = "vps"
    cfg.fv.mapping_file = str(tmp_path / "mapping.csv")
    cfg.fv.overrides_file = str(tmp_path / "ov.csv")
    cfg.risk.stop_file = str(tmp_path / "STOP")
    store = Store.open(cfg.general.db_path, process="engine")
    sim, _fair = build_world(store, tmp_path / "mapping.csv", clock=clock)
    cfg.trading.live = True
    t = cfg.trading
    t.max_batch_orders, t.batch_reconcile, t.batch_orders_after_clean, t.batch_clean_needed = 5, True, 10, 2
    return cfg, store, sim, clock


def executor(cfg, store, sim, clock, calls):
    inner = sim.transport()

    import httpx

    def handler(req):
        if req.url.path.endswith("/orders/batch"):
            calls.append(json.loads(req.content)["orders"])
        return inner.handle_request(req)

    wc = TournamentClient(cfg.tournament, transport=httpx.MockTransport(handler), api_key="k", allow_writes=True,
                          sleep=lambda s: None)
    ex = LiveExecutor(cfg, store, wc, clock=clock)
    ex.writes_per_loop = lambda: 20
    return ex


def quotes(sim, n, prices=None):
    out = []
    for k, m in enumerate(list(sim.markets.values())[:n]):
        px = (prices or [0.10] * n)[k]
        out.append(Intent(strategy="catcher:wall-b", market_id=m.market_id, exchange_id=m.exchange_id, kind="quote",
                          side="bid", price=px, qty=10, ttl_s=3600, fv=0.50, priority=PRIORITY_QUOTE + 5))
    return out


def state(store):
    r = store.one("SELECT value FROM kv WHERE key='batch_state'")
    return json.loads(r["value"]) if r else {}


def test_packed_batches_most_valuable_first_clean_then_ten(world):
    cfg, store, sim, clock = world
    calls = []
    ex = executor(cfg, store, sim, clock, calls)
    assert ex._batch_size() == 5
    ex.execute(quotes(sim, 3, [0.03, 0.01, 0.02]), {}, "l1")
    assert len(calls) == 1 and [o["price"] for o in calls[0]] == [0.01, 0.02, 0.03]  # most edge at FV 0.50 first
    assert state(store)["clean"] == 1  # (an order that filled on arrival is fine: nothing of it rests)
    clock.t += 60
    ex.execute(quotes(sim, 3, [0.015, 0.025, 0.035])[:2], {}, "l2")
    assert state(store)["clean"] == 2
    assert ex._batch_size() == 10  # batch_clean_needed clean batches: 10 per batch


def test_an_order_we_do_not_know_sends_us_back_to_single_orders(world):
    cfg, store, sim, clock = world
    calls = []
    ex = executor(cfg, store, sim, clock, calls)
    m = list(sim.markets.values())[0]
    sim.seed_quote(m.exchange_id, 0.05, None, size=7, owner=ME)  # rests in our name, no record of ours
    ex.execute(quotes(sim, 2, [0.02, 0.03]), {}, "l1")
    st = state(store)
    assert st["mode"] == "single" and "not in our records" in st["why"]
    assert store.one("SELECT COUNT(*) n FROM events_log WHERE msg LIKE 'packed batches:%' AND level='WARN'")["n"] == 1
    assert ex._batch_size() == 1  # from now on one order per write
    calls.clear()
    clock.t += 60
    ex.execute(quotes(sim, 3, [0.015, 0.025, 0.035]), {}, "l2")
    assert [len(c) for c in calls] == [1, 1, 1]


def test_b5_the_writer_returns_to_batches_after_ten_minutes_of_single_sends_and_logs_each_return(world):
    cfg, store, sim, clock = world
    cfg.trading.batch_single_return_s = 600.0
    calls = []
    ex = executor(cfg, store, sim, clock, calls)
    m = list(sim.markets.values())[0]
    sim.seed_quote(m.exchange_id, 0.05, None, size=7, owner=ME)  # rests in our name, no record of ours: a mismatch
    ex.execute(quotes(sim, 2, [0.02, 0.03]), {}, "l1")
    assert state(store)["mode"] == "single"
    clock.t += 599
    assert ex._batch_size() == 1  # still single short of ten minutes
    clock.t += 1
    assert ex._batch_size() == 5  # ten minutes: back to batches on its own
    st = state(store)
    assert "mode" not in st and st["returns"] == 1 and st["single_min"] == 10.0 and "not in our records" in st["last_why"]
    ev = store.query("SELECT level, msg FROM events_log WHERE msg LIKE 'packed batches: back to batches%'")
    assert len(ev) == 1 and ev[0]["level"] == "INFO" and "after 10 min of single sends (return 1" in ev[0]["msg"]
    # the stray order is still there: the next batch finds it again, single again, and returns again ten minutes later
    calls.clear()
    ex.execute(quotes(sim, 3, [0.015, 0.025, 0.035]), {}, "l2")
    assert len(calls[0]) == 3 and state(store)["mode"] == "single"
    clock.t += 600
    assert ex._batch_size() == 5 and state(store)["returns"] == 2
    assert len(store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'packed batches: back to batches%'")) == 2


def test_b5_off_by_default_single_stays(world):
    cfg, store, sim, clock = world
    calls = []
    ex = executor(cfg, store, sim, clock, calls)
    m = list(sim.markets.values())[0]
    sim.seed_quote(m.exchange_id, 0.05, None, size=7, owner=ME)
    ex.execute(quotes(sim, 2, [0.02, 0.03]), {}, "l1")
    clock.t += 3 * 3600
    assert ex._batch_size() == 1 and state(store)["mode"] == "single"


def test_single_orders_are_not_reconciled_and_off_by_default(world):
    cfg, store, sim, clock = world
    calls = []
    cfg.trading.batch_reconcile = False
    ex = executor(cfg, store, sim, clock, calls)
    ex.execute(quotes(sim, 3, [0.01, 0.02, 0.03]), {}, "l1")
    assert [len(c) for c in calls] == [3] and state(store) == {}
