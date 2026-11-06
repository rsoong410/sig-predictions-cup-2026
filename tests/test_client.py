"""Tournament client against the simulated exchange: parsing, paging, write gating, retries."""

import httpx
import pytest

from sigcup.config import TournamentCfg
from sigcup.db import RawLog, connect
from sigcup.ratelimit import RateLimiter
from sigcup.tournament.client import ApiError, TournamentClient, WritesDisabled
from sigcup.tournament.models import OrderRequest
from sigcup.tournament.sim import ME, SimExchange


class FakeTime:
    def __init__(self, t=1_801_000_000.0):
        self.t = t

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def sim_with_markets(n=3, **kw):
    sim = SimExchange(**kw)
    for i in range(n):
        sim.add_market(str(100 + i), str(500 + i), f"Will the Democratic Party win the M{i} Senate?")
    return sim


def client(sim, writes=False, **kw):
    return TournamentClient(TournamentCfg(), transport=sim.transport(), api_key="k", allow_writes=writes,
                            sleep=lambda s: None, **kw)


def test_list_markets_paginates():
    sim = sim_with_markets(237)
    ms = client(sim).list_markets()
    assert len(ms) == 237 and ms[0].exchange_id == "500"
    assert sum(1 for c in sim.calls if c[1].endswith("/markets")) == 3


def test_bulk_prices_chunks_by_100():
    sim = sim_with_markets(250)
    sim.seed_quote("500", 0.40, 0.45)
    tops = client(sim).bulk_prices([str(500 + i) for i in range(250)])
    assert len(tops) == 250 and tops["500"].best_bid == 0.40 and tops["500"].best_ask == 0.45
    assert sum(1 for c in sim.calls if c[1].endswith("/exchanges/prices")) == 3


def test_orderbook_parsing():
    sim = sim_with_markets(1)
    sim.seed_quote("500", 0.40, 0.45, size=10)
    sim.seed_quote("500", 0.39, 0.47, size=5)
    books = client(sim).market_orderbook("100")
    b = books[0]
    assert b.best_bid == 0.40 and b.best_ask == 0.45 and b.bids[1].price == 0.39 and b.asks[1].quantity == 5
    assert b.as_of_seq is not None


def test_read_only_client_cannot_trade():
    sim = sim_with_markets(1)
    c = client(sim)
    with pytest.raises(WritesDisabled):
        c.place_order(OrderRequest("500", "yes", "buy", 1, 0.5))
    with pytest.raises(WritesDisabled):
        c.cancel_all()
    with pytest.raises(WritesDisabled):
        c._request("POST", "/orders", body={})
    assert c.realtime_token()["token"] == "sim"  # non-order POST is allowed
    assert not [x for x in sim.calls if x[1].startswith("/api/v1/orders")]


def test_market_orders_refused():
    sim = sim_with_markets(1)
    with pytest.raises(ValueError):
        client(sim, writes=True).place_order(OrderRequest("500", "yes", "buy", 1, None))


def test_place_rest_cancel_cycle():
    sim = sim_with_markets(1)
    c = client(sim, writes=True)
    r = c.place_order(OrderRequest("500", "yes", "buy", 10, 0.30))
    assert r.open and r.quantity_traded == 0
    oo = c.open_orders()
    assert len(oo) == 1 and oo[0].yes_price == pytest.approx(0.30) and oo[0].is_yes_bid
    assert c.cancel_order(oo[0].order_id)["orderId"]
    assert c.open_orders() == []
    assert c.cancel_order(oo[0].order_id).get("alreadyClosed")  # 409 handled


def test_fill_and_netting_pays_one_per_pair():
    sim = sim_with_markets(1)
    sim.seed_quote("500", 0.40, 0.45, size=100)
    c = client(sim, writes=True)
    r = c.place_order(OrderRequest("500", "yes", "buy", 10, 0.45))  # lift 10 @ 0.45
    assert r.quantity_traded == 10 and r.fill_price == pytest.approx(0.45)
    cash_after_buy = sim.cash
    r = c.place_order(OrderRequest("500", "yes", "sell", 10, 0.40))  # hit 10 @ 0.40 == buy NO @ 0.60, nets
    assert r.side == "no" and r.action == "buy" and r.quantity_traded == 10
    assert sim.positions["500"] == 0
    assert sim.cash == pytest.approx(cash_after_buy - 10 * 0.60 + 10)  # paid 0.60, got 1 per cancelled pair


def test_self_trade_prevention():
    sim = sim_with_markets(1)
    c = client(sim, writes=True)
    c.place_order(OrderRequest("500", "yes", "sell", 5, 0.50))  # our resting ask
    r = c.place_order(OrderRequest("500", "yes", "buy", 5, 0.55))  # would cross ourselves
    assert r.terminal_reason == "SelfTradePrevented" and r.quantity_traded == 0


def test_off_tick_is_400_not_retried():
    sim = sim_with_markets(1)
    c = client(sim, writes=True)
    with pytest.raises(ApiError) as e:
        c.place_order(OrderRequest("500", "yes", "buy", 5, 0.333))
    assert e.value.status == 400 and e.value.code == "VALIDATION_ERROR"
    assert sum(1 for x in sim.calls if x[1].endswith("/orders")) == 1


def test_idempotent_retry_on_502_does_not_double_place():
    sim = sim_with_markets(1)
    sim.seed_quote("500", None, 0.45, size=100)
    inner = sim.transport()
    state = {"n": 0}

    def handler(req):
        if req.url.path.endswith("/orders") and req.method == "POST":
            state["n"] += 1
            resp = inner.handle_request(req)  # the order IS placed ...
            if state["n"] == 1:  # ... but the first response is lost
                return httpx.Response(502, json={"error": {"code": "ORDER_STATUS_UNKNOWN", "message": "?"}})
            return resp
        return inner.handle_request(req)

    c = TournamentClient(TournamentCfg(), transport=httpx.MockTransport(handler), api_key="k", allow_writes=True,
                         sleep=lambda s: None)
    r = c.place_order(OrderRequest("500", "yes", "buy", 10, 0.45))
    assert state["n"] == 2 and r.quantity_traded == 10
    assert sim.positions["500"] == 10  # placed exactly once


def test_429_penalizes_shared_bucket_and_retries(tmp_path):
    ft = FakeTime()
    sim = sim_with_markets(1, read_limit_per_min=2, clock=ft)
    lim = RateLimiter(connect(tmp_path / "rl.db"), clock=ft, sleep=ft.sleep)
    c = TournamentClient(TournamentCfg(), transport=sim.transport(), api_key="k", limiter=lim, sleep=ft.sleep)
    t0 = ft.t
    for _ in range(3):
        c.account()
    assert c.stats["rate_limited"] == 1
    assert ft.t - t0 >= 60  # waited out Retry-After via the shared penalty


def test_429_holds_every_reader_to_fifty_for_ten_minutes(tmp_path):
    ft = FakeTime()
    sim = sim_with_markets(1, read_limit_per_min=2, clock=ft)
    lim = RateLimiter(connect(tmp_path / "rl.db"), clock=ft, sleep=ft.sleep)
    cfg = TournamentCfg()
    cfg.ratelimit.backoff_reads_per_min, cfg.ratelimit.backoff_s = 50.0, 600.0
    c = TournamentClient(cfg, transport=sim.transport(), api_key="k", limiter=lim, sleep=ft.sleep)
    for _ in range(3):
        c.account()
    assert c.stats["rate_limited"] == 1
    ov = lim.override(c._key_read_bucket.name)
    assert ov is not None and ov[0] == 50.0  # (add-on item 4e)


def test_batch_partial_success():
    sim = sim_with_markets(2)
    c = client(sim, writes=True)
    reqs = [OrderRequest("500", "yes", "buy", 5, 0.30), OrderRequest("501", "yes", "buy", 5, 0.30)]
    sim.markets["101"].status = "closed"
    res = c.place_batch(reqs, "batch-1")
    assert [r["ok"] for r in res] == [True, False]


def test_multi_leg_all_or_nothing():
    sim = sim_with_markets(2, cash=10.0)
    c = client(sim, writes=True)
    legs = [OrderRequest("500", "yes", "buy", 20, 0.40), OrderRequest("501", "yes", "buy", 20, 0.40)]
    with pytest.raises(ApiError):
        c.place_multi_leg(legs, "ml-1")  # needs 16 > 10 cash
    assert c.open_orders() == []


def test_raw_log_records_every_response(tmp_path):
    sim = sim_with_markets(2)
    raw = RawLog(tmp_path / "raw.db")
    c = TournamentClient(TournamentCfg(), transport=sim.transport(), api_key="k", raw=raw)
    c.account()
    c.list_markets()
    rows = raw.conn.execute("SELECT method, url, status, resp_body FROM api_raw").fetchall()
    assert len(rows) == 2 and all(r[2] == 200 for r in rows)
    assert "test-user" in RawLog.decode(rows[0][3])


def test_api_key_sent_as_bearer():
    seen = {}

    def handler(req):
        seen["auth"] = req.headers.get("authorization")
        return httpx.Response(200, json={"id": "x"})

    TournamentClient(TournamentCfg(), transport=httpx.MockTransport(handler), api_key="secret123").account()
    assert seen["auth"] == "Bearer secret123"
