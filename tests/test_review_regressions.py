"""Regressions for the independent code review of 2026-10-01 01:00 (findings #1-#12)."""

import httpx
import pytest

from sigcup.config import Config
from sigcup.db import Store
from sigcup.demo import build_world
from sigcup.engine import Engine, check_blackout
from sigcup.executor import LiveExecutor, PaperExecutor
from sigcup.strategies import taker
from sigcup.strategies.base import PRIORITY_CANCEL, PRIORITY_QUOTE, PRIORITY_TAKE, Intent
from sigcup.timeutil import parse_iso
from sigcup.tournament.client import TournamentClient
from sigcup.tournament.sim import ME

from conftest import make_book, make_fv, make_state

BANK = 100_000.0


class Clock:
    def __init__(self, t=1_801_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def world(tmp_path):
    clock = Clock()
    cfg = Config()
    cfg.general.db_path = str(tmp_path / "r.db")
    cfg.general.host_role = "vps"
    cfg.fv.mapping_file = str(tmp_path / "mapping.csv")
    cfg.fv.overrides_file = str(tmp_path / "ov.csv")
    cfg.risk.stop_file = str(tmp_path / "STOP")
    store = Store.open(cfg.general.db_path, process="engine")
    sim, fair = build_world(store, tmp_path / "mapping.csv", clock=clock)
    return cfg, store, sim, clock, tmp_path


def live_engine(cfg, store, sim, clock, transport=None, depth_reads=12):
    cfg.trading.live = True
    rc = TournamentClient(cfg.tournament, transport=sim.transport(), api_key="k", sleep=lambda s: None)
    wc = TournamentClient(cfg.tournament, transport=transport or sim.transport(), api_key="k", allow_writes=True,
                          sleep=lambda s: None)
    return Engine(cfg, store, rc, LiveExecutor(cfg, store, wc, clock=clock), clock=clock, depth_reads_per_loop=depth_reads)


def mine_open(sim):
    return [o for o in sim.orders.values() if o.owner == ME and o.open]


def run(eng, clock, n, dt=10):
    out = None
    for _ in range(n):
        out = eng.step()
        clock.t += dt
    return out


# --- #1 daily-loss pause cancels EVERYTHING (one tournament-wide write), retried until confirmed
def test_pause_cancels_all_resting_orders(world):
    cfg, store, sim, clock, tmp = world
    eng = live_engine(cfg, store, sim, clock)
    run(eng, clock, 6)
    assert len(mine_open(sim)) > 6  # more orders than one loop's write budget
    store.execute("UPDATE daily SET start_bankroll = start_bankroll * 2")  # force a big 'loss'
    run(eng, clock, 1)  # the first breached reading only (10-01 evening: a breach must be seen twice, >= 30 s apart)
    rep = run(eng, clock, 4)
    assert rep["paused"] and mine_open(sim) == []


def test_pause_cancel_retried_after_failure(world):
    cfg, store, sim, clock, tmp = world
    state = {"fail": 2, "n": 0}
    inner = sim.transport()

    def handler(req):
        if req.url.path.endswith("/orders/cancel-all") and state["fail"] > 0:
            state["fail"] -= 1
            state["n"] += 1
            return httpx.Response(400, json={"error": {"code": "VALIDATION_ERROR", "message": "boom"}})
        return inner.handle_request(req)

    eng = live_engine(cfg, store, sim, clock, transport=httpx.MockTransport(handler))
    run(eng, clock, 4)
    assert mine_open(sim)
    store.execute("UPDATE daily SET start_bankroll = start_bankroll * 2")
    run(eng, clock, 1)  # the first breached reading only (confirmed by a second one >= 30 s later)
    for _ in range(6):  # pause confirmed, then the cancel-all: two failures, then success
        if state["n"] >= 2 and not mine_open(sim):
            break
        run(eng, clock, 1)
    assert mine_open(sim) == [] and state["n"] == 2


# --- #2 STOP retries the cancel-all until it is confirmed
def test_stop_cancel_retried_until_confirmed(world):
    cfg, store, sim, clock, tmp = world
    state = {"fail": 3}
    inner = sim.transport()

    def handler(req):
        if req.url.path.endswith("/orders/cancel-all") and state["fail"] > 0:
            state["fail"] -= 1
            return httpx.Response(400, json={"error": {"code": "VALIDATION_ERROR", "message": "boom"}})
        return inner.handle_request(req)

    eng = live_engine(cfg, store, sim, clock, transport=httpx.MockTransport(handler))
    run(eng, clock, 3)
    assert mine_open(sim)
    (tmp / "STOP").write_text("x")
    for _ in range(3):
        rep = run(eng, clock, 1)
        assert rep["status"] == "stopped"
    assert mine_open(sim)  # three failures so far
    rep = run(eng, clock, 1)
    assert rep["cancel_confirmed"] and mine_open(sim) == []


# --- #3 a filled quote is not re-posted at full size against a stale (flat) position
def test_filled_quote_sees_position_before_requoting(world):
    cfg, store, sim, clock, tmp = world
    cfg.maker.max_total_pct = 1000.0  # make sure a portfolio budget cannot mask a cap breach
    cfg.risk.max_total_exposure_pct = 1000.0
    cfg.trading.orders_refresh_s = 10.0
    cfg.trading.positions_refresh_s = 600.0  # positions would otherwise only refresh slowly
    eng = live_engine(cfg, store, sim, clock)
    run(eng, clock, 3)
    run(eng, clock, 2)  # settle: no sends in the last loop
    bids = [o for o in mine_open(sim) if o.is_yes_bid]
    assert bids
    o = bids[0]
    ex = o.exchange_id
    sim.submit_other(ex, False, None, o.remaining)  # a student hits our whole bid
    assert sim.positions.get(ex, 0) == o.qty
    for _ in range(2):  # the observer re-reads changed books first; do that here
        eng.md.fetch_depth(sim.by_exchange[ex].market_id)
        run(eng, clock, 1)
    # cap check: position cost + any new resting bid on that exchange stays within ~5% of bankroll
    new_bids = [x for x in mine_open(sim) if x.exchange_id == ex and x.is_yes_bid]
    pos_cost = sim.cost.get(ex, 0.0)
    resting = sum(x.remaining * x.yes_price for x in new_bids)
    assert pos_cost + resting <= 0.05 * 101_000 + 1


# --- #4 adverse quotes are pulled even when this loop has no usable book for the market
def test_adverse_quote_pulled_without_fresh_depth(world):
    from sigcup.kalshi.reader import KalshiReader, KQuote

    cfg, store, sim, clock, tmp = world
    eng = live_engine(cfg, store, sim, clock, depth_reads=12)
    run(eng, clock, 3)
    asks = [o for o in mine_open(sim) if not o.is_yes_bid and 0.2 < o.yes_price < 0.8]
    assert asks
    o = asks[0]
    mid = sim.by_exchange[o.exchange_id].market_id
    row = eng.mapping[mid]
    # make every depth snapshot stale/inconsistent, and move Kalshi so the ask has < 1 pt edge
    store.execute("UPDATE t_book_depth_latest SET ts=0")
    eng.depth_reads_per_loop = 0
    new_fv = o.yes_price - 0.005
    if row.side_flip:
        new_fv = 1 - new_fv
    KalshiReader(Config().kalshi, store=store).store_quotes(
        [KQuote(row.kalshi_ticker, clock.t, new_fv - 0.005, new_fv + 0.005, 1, 1, None, 0, 0, "active", None)])
    run(eng, clock, 1)
    assert o.order_id not in {x.order_id for x in mine_open(sim)}


# --- #5 reducing one share must not bypass the portfolio budget
def test_reducing_share_does_not_bypass_budget(cfg, tmp_path):
    cfg.maker.max_total_pct = 0.0  # maker budget exhausted
    store = Store.open(tmp_path / "b.db")
    eng = Engine(cfg, store, None, PaperExecutor(cfg, store))
    states, ints = {}, []
    for i in range(40):
        mid = str(i)
        states[mid] = make_state(make_fv(0.5), position=1, avg_cost=0.5, mid=mid, ex="e" + mid)
        ints.append(Intent(strategy="maker", market_id=mid, exchange_id="e" + mid, kind="quote", side="ask",
                           price=0.53, qty=5000, fv=0.5, priority=PRIORITY_QUOTE))
    out = eng.allocate(ints, states, BANK)
    # only the single reducing share per market is free; everything else needs maker budget (0)
    assert all(i.qty <= 1 for i in out if i.kind == "quote")


# --- #7 taker and race-called sweep on the same market+side: only one survives
def test_one_take_per_market_side(cfg, tmp_path):
    store = Store.open(tmp_path / "c.db")
    eng = Engine(cfg, store, None, PaperExecutor(cfg, store))
    a = Intent(strategy="taker", market_id="1", exchange_id="e1", kind="take", side="bid", price=0.90, qty=100, fv=0.99,
               priority=PRIORITY_TAKE)
    b = Intent(strategy="election_night", market_id="1", exchange_id="e1", kind="take", side="bid", price=0.90, qty=100,
               fv=0.99, priority=PRIORITY_TAKE)
    out = eng._dedupe([a, b])
    assert [i.strategy for i in out] == ["election_night"]


# --- #8 routine cancels do not starve takes of the write budget
def test_takes_before_routine_cancels(world):
    cfg, store, sim, clock, tmp = world
    cfg.trading.live = True
    wc = TournamentClient(cfg.tournament, transport=sim.transport(), api_key="k", allow_writes=True, sleep=lambda s: None)
    ex = LiveExecutor(cfg, store, wc, clock=clock)
    ex.writes_per_loop = lambda: 1  # one write available
    take_ex = sim.markets["166"].exchange_id
    sim.seed_quote(take_ex, None, 0.30, size=10, owner="student")
    cancels = [Intent(strategy="maker", market_id=str(i), exchange_id=f"x{i}", kind="cancel",
                      cancel_order_ids=[f"o{i}"], priority=PRIORITY_CANCEL) for i in range(5)]
    take = Intent(strategy="taker", market_id="166", exchange_id=take_ex, kind="take", side="bid", price=0.30, qty=10,
                  ttl_s=10, fv=0.48, priority=PRIORITY_TAKE)
    ex.execute(cancels + [take], {}, "l")
    assert sim.positions.get(take_ex, 0) == 10


# --- #9 taker never divides by zero on a size-less (top-of-book only) book
def test_taker_on_sizeless_book(cfg, risk):
    ms = make_state(make_fv(0.60), asks=[(0.40, 0.0)], bids=[(0.70, 0.0)])
    ms.book_ex_own = ms.book  # paper mode: 'others' is the raw book, size-less levels included
    assert taker.generate(ms, cfg, risk, BANK) == []


# --- #10 expiry is stamped when each write is sent
def test_expiry_stamped_per_send(world):
    cfg, store, sim, clock, tmp = world
    cfg.trading.live = True
    seen = []
    inner = sim.transport()

    def handler(req):
        if req.url.path.endswith("/orders/batch"):
            import json as _j

            body = _j.loads(req.content)
            seen.append(body["orders"][0].get("expirationDate"))
            clock.t += 5  # this write took a while (rate limiter)
        return inner.handle_request(req)

    wc = TournamentClient(cfg.tournament, transport=httpx.MockTransport(handler), api_key="k", allow_writes=True,
                          sleep=lambda s: None)
    ex = LiveExecutor(cfg, store, wc, clock=clock)
    e1, e2 = sim.markets["166"].exchange_id, sim.markets["167"].exchange_id
    ints = [Intent(strategy="taker", market_id="166", exchange_id=e1, kind="take", side="bid", price=0.30, qty=1,
                   ttl_s=10, priority=PRIORITY_TAKE),
            Intent(strategy="maker", market_id="167", exchange_id=e2, kind="quote", side="bid", price=0.30, qty=1,
                   ttl_s=10, priority=PRIORITY_QUOTE)]
    ex.execute(ints, {}, "l")
    assert len(seen) == 2 and seen[0] != seen[1]


# --- #12 the last minutes of a blackout window are blocked too
def test_blackout_tail_blocked():
    c = Config()
    end = parse_iso("2026-10-02T10:00:00-05:00").timestamp()
    assert check_blackout(c, end - 60)[0] is True
    assert check_blackout(c, end + 1)[0] is False


# --- #6 positions unreadable -> fail closed (no new risk), and no spurious daily-loss pause
def test_positions_unknown_fails_closed(world):
    cfg, store, sim, clock, tmp = world
    inner = sim.transport()

    def handler(req):
        if req.url.path.endswith("/portfolio/positions") or req.url.path.endswith("/portfolio/fills"):
            return httpx.Response(409, json={"error": {"code": "CONFLICT", "message": "no valuation"}})
        return inner.handle_request(req)

    cfg.trading.live = True
    rc = TournamentClient(cfg.tournament, transport=httpx.MockTransport(handler), api_key="k", sleep=lambda s: None)
    wc = TournamentClient(cfg.tournament, transport=sim.transport(), api_key="k", allow_writes=True, sleep=lambda s: None)
    eng = Engine(cfg, store, rc, LiveExecutor(cfg, store, wc, clock=clock), clock=clock, depth_reads_per_loop=12)
    rep = run(eng, clock, 2)
    assert eng.positions_known is False and not rep["paused"]
    assert not [o for o in sim.orders.values() if o.owner == ME]  # nothing placed


def test_positions_rebuilt_from_fills_when_endpoint_409s(world):
    cfg, store, sim, clock, tmp = world
    inner = sim.transport()

    def handler(req):
        if req.url.path.endswith("/portfolio/positions"):
            return httpx.Response(409, json={"error": {"code": "CONFLICT", "message": "no valuation"}})
        return inner.handle_request(req)

    cfg.trading.live = True
    rc = TournamentClient(cfg.tournament, transport=httpx.MockTransport(handler), api_key="k", sleep=lambda s: None)
    wc = TournamentClient(cfg.tournament, transport=sim.transport(), api_key="k", allow_writes=True, sleep=lambda s: None)
    eng = Engine(cfg, store, rc, LiveExecutor(cfg, store, wc, clock=clock), clock=clock, depth_reads_per_loop=12)
    run(eng, clock, 2)
    assert eng.positions_known is True
    pos = {ex: q for ex, (q, _) in eng._live_positions.items()}
    for ex, q in sim.positions.items():
        if q:
            assert pos.get(ex) == q


# ============================================================ review round 2 (2026-10-01 ~01:15)
def _strategy_of(store, order_id):
    r = store.one("SELECT i.strategy FROM t_orders o LEFT JOIN intents i ON i.intent_id=o.intent_id "
                  "WHERE o.order_id=?", (str(order_id),))
    return (r["strategy"] if r else None) or "unknown"


# --- R2 #2 a placement whose response was lost is adopted, not duplicated
def test_r2_lost_batch_response_is_adopted_not_duplicated(world):
    import collections

    cfg, store, sim, clock, tmp = world
    state = {"lose": True}
    inner = sim.transport()

    def handler(req):
        resp = inner.handle_request(req)  # the exchange DOES process it (idempotent on retries)...
        if req.url.path.endswith("/orders/batch") and state["lose"]:
            return httpx.Response(503, json={"error": {"code": "SERVICE_UNAVAILABLE", "message": "lost"}})
        return resp  # ...but every response of the first batch is lost

    cfg.taker.enabled = cfg.pairs.enabled = False  # the first batch is the quotes (a lost take batch
    #                                               would make the loop defer its quotes: write trouble)
    eng = live_engine(cfg, store, sim, clock, transport=httpx.MockTransport(handler))
    run(eng, clock, 1)
    assert store.one("SELECT COUNT(*) c FROM intents WHERE status='unknown'")["c"] > 0
    assert mine_open(sim)  # the orders exist although we never saw a response
    state["lose"] = False
    run(eng, clock, 5)
    assert store.one("SELECT COUNT(*) c FROM intents WHERE status='adopted'")["c"] > 0
    makerish = collections.Counter((o.exchange_id, o.is_yes_bid) for o in mine_open(sim)
                                   if _strategy_of(store, o.order_id) in ("maker", "unknown"))
    assert makerish and max(makerish.values()) == 1  # never two maker quotes on one exchange side


# --- R2 #3 no per-exchange cancel-all on an exchange we placed on earlier in the same loop
def test_r2_no_exchange_cancel_all_after_placing_there(world):
    from sigcup.strategies.base import MarketState, QuoteMeta
    from sigcup.tournament.models import OrderRequest

    cfg, store, sim, clock, tmp = world
    cfg.trading.live = True
    wc = TournamentClient(cfg.tournament, transport=sim.transport(), api_key="k", allow_writes=True, sleep=lambda s: None)
    ex = LiveExecutor(cfg, store, wc, clock=clock)
    exd = sim.markets["166"].exchange_id
    for o in list(sim.orders.values()):  # clear the seeded book on this exchange
        if o.exchange_id == exd:
            o.open = False
    sim.seed_quote(exd, None, 0.30, size=100, owner="student")
    old = wc.place_order(OrderRequest(exd, "yes", "sell", 5, 0.70))  # our resting maker ask
    meta = {str(old.order_id): QuoteMeta(str(old.order_id), "ask", 0.70, 5, 0.5, "maker")}
    ms = MarketState("166", exd, "t", make_fv(0.5), open_orders=wc.open_orders(), quote_meta=meta)
    take = Intent(strategy="taker", market_id="166", exchange_id=exd, kind="take", side="bid", price=0.30, qty=500,
                  ttl_s=60, priority=PRIORITY_TAKE, fv=0.5)
    requote = Intent(strategy="maker", market_id="166", exchange_id=exd, kind="quote", side="ask", price=0.69, qty=5,
                     ttl_s=900, priority=PRIORITY_QUOTE, cancel_order_ids=[str(old.order_id)])
    ex.execute([take, requote], {"166": ms}, "l")
    bids = [o for o in mine_open(sim) if o.exchange_id == exd and o.is_yes_bid]
    asks = [o for o in mine_open(sim) if o.exchange_id == exd and not o.is_yes_bid]
    assert [o.remaining for o in bids] == [400]  # the take's resting remainder survived the re-quote
    assert [o.yes_price for o in asks] == [0.69]  # old ask cancelled individually, new one placed


# --- R2 #5 a positions read error mid-session fails closed and the loop still pulls quotes
def test_r2_positions_503_fails_closed_and_quotes_pulled(world):
    cfg, store, sim, clock, tmp = world
    state = {"fail": False}
    inner = sim.transport()

    def handler(req):
        if state["fail"] and req.url.path.endswith("/portfolio/positions"):
            return httpx.Response(503, json={"error": {"code": "SERVICE_UNAVAILABLE", "message": "down"}})
        return inner.handle_request(req)

    cfg.trading.live = True
    cfg.trading.positions_refresh_s = 10.0
    rc = TournamentClient(cfg.tournament, transport=httpx.MockTransport(handler), api_key="k", sleep=lambda s: None)
    wc = TournamentClient(cfg.tournament, transport=sim.transport(), api_key="k", allow_writes=True, sleep=lambda s: None)
    eng = Engine(cfg, store, rc, LiveExecutor(cfg, store, wc, clock=clock), clock=clock, depth_reads_per_loop=12)
    run(eng, clock, 3)
    assert [o for o in mine_open(sim) if _strategy_of(store, o.order_id) == "maker"]
    state["fail"] = True
    rep = run(eng, clock, 2)
    assert eng.positions_known is False and rep["loop_id"]  # the loop ran to completion
    assert not [o for o in mine_open(sim) if _strategy_of(store, o.order_id) == "maker"]
    placed_after = store.one("SELECT COUNT(*) c FROM intents WHERE kind IN ('quote','take','pair') AND status='sent' "
                             "AND ts >= ?", (clock.t - 15,))["c"]
    assert placed_after == 0  # and nothing new was placed while blind


# --- R2 #6 fills fallback: our order record sets direction; incremental; settled excluded; truncation = unknown
def test_r2_fills_fallback_direction_incremental_settled_truncated(world):
    cfg, store, sim, clock, tmp = world
    eng = live_engine(cfg, store, sim, clock)
    store.execute("INSERT INTO t_orders(order_id,exchange_id,side,action,price,quantity,open) "
                  "VALUES('77','e9','yes','sell',0.6,10,0)")
    fills = [{"id": 1, "orderId": 77, "exchangeId": "e9", "price": 0.6, "quantity": 10, "side": "yes",
              "filledAt": "2026-10-01T16:00:00Z"}]
    calls = {"n": 0}

    def one_page(path, **params):
        calls["n"] += 1
        return {"data": fills, "pagination": {"hasMore": False, "nextCursor": None}}

    eng.client._get = one_page
    assert eng._positions_from_fills()["e9"][0] == -10  # recorded as a YES sell, whatever the fill says
    eng._positions_from_fills()
    assert calls["n"] == 2  # incremental: one page per call once the history is cached
    store.execute("INSERT OR REPLACE INTO t_markets(market_id,exchange_id,title,status) VALUES('9','e9','x','settled')")
    assert "e9" not in eng._positions_from_fills()  # settled markets are not positions any more

    eng._fills_cache = {}

    def endless(path, **params):
        n = int(params.get("cursor") or 0)
        return {"data": [{"id": 1000 + n, "exchangeId": "e8", "price": 0.5, "quantity": 1, "filledAt": "x"}],
                "pagination": {"hasMore": True, "nextCursor": str(n + 1)}}

    eng.client._get = endless
    assert eng._positions_from_fills() is None  # never a partial answer


# --- R2 #4 positions are not re-read just because we sent orders or cancelled our own quotes
def test_r2_positions_not_reread_without_fills(world):
    cfg, store, sim, clock, tmp = world
    cfg.trading.positions_refresh_s = 600.0  # keep the regular cadence out of the measurement
    eng = live_engine(cfg, store, sim, clock)
    run(eng, clock, 6)
    k0 = len(sim.calls)
    # move every FV by 2 pts: the maker cancels and replaces its quotes (our own cancels, no fills)
    store.execute("UPDATE k_latest SET yes_bid = yes_bid + 0.02, yes_ask = yes_ask + 0.02, ts = ?", (clock.t,))
    run(eng, clock, 4, dt=5)
    window = sim.calls[k0:]
    assert any(c[0] == "DELETE" or c[1].endswith("/orders/cancel-all") for c in window)  # it did re-quote
    assert any(c[1].endswith("/orders") and c[0] == "GET" for c in window)  # and re-read its orders
    assert not [c for c in window if c[1].endswith("/portfolio/positions")]


# --- R2 #7 a quote is never pulled when the budget cannot also place its replacement
def test_r2_quote_not_pulled_without_budget_to_replace(world):
    from sigcup.tournament.models import OrderRequest

    cfg, store, sim, clock, tmp = world
    cfg.trading.live = True
    wc = TournamentClient(cfg.tournament, transport=sim.transport(), api_key="k", allow_writes=True, sleep=lambda s: None)
    ex = LiveExecutor(cfg, store, wc, clock=clock)
    ex.writes_per_loop = lambda: 1  # enough to cancel, not to cancel AND place
    exd = sim.markets["166"].exchange_id
    old = wc.place_order(OrderRequest(exd, "yes", "buy", 5, 0.30))
    q = Intent(strategy="maker", market_id="166", exchange_id=exd, kind="quote", side="bid", price=0.31, qty=5,
               ttl_s=900, priority=PRIORITY_QUOTE, cancel_order_ids=[str(old.order_id)])
    ex.execute([q], {}, "l")
    assert [o.yes_price for o in mine_open(sim) if o.exchange_id == exd] == [0.30]  # kept, not pulled


# --- R2 #8 expiries are stamped AFTER the rate-limit wait for that write
def test_r2_expiry_stamped_after_rate_limit_wait(world):
    from sigcup.db import connect
    from sigcup.ratelimit import RateLimiter

    cfg, store, sim, clock, tmp = world
    cfg.trading.live = True

    def sleep(s):
        clock.t += s

    sim.clock = clock
    lim = RateLimiter(connect(tmp / "rl.db"), clock=clock, sleep=sleep)
    wc = TournamentClient(cfg.tournament, transport=sim.transport(), api_key="k", allow_writes=True, limiter=lim,
                          sleep=sleep)
    ex = LiveExecutor(cfg, store, wc, clock=clock)
    for b in wc._buckets(True):
        lim.penalize(b.name, 60)  # e.g. a 429 seen by another process: writes blocked for 60 s
    t0 = clock.t
    exd = sim.markets["166"].exchange_id
    take = Intent(strategy="taker", market_id="166", exchange_id=exd, kind="take", side="bid", price=0.30, qty=1,
                  ttl_s=10, priority=PRIORITY_TAKE)
    ex.execute([take], {}, "l")
    assert clock.t - t0 >= 59  # we really waited
    row = store.one("SELECT status, result FROM intents WHERE intent_id=?", (take.intent_id,))
    assert row["status"] == "sent", row["result"]  # not rejected as already expired


# ============================================================ review round 3 (2026-10-01 ~01:50)
def _fail_path(sim, suffix, state, status=503):
    inner = sim.transport()

    def handler(req):
        if state.get(suffix) and req.url.path.endswith(suffix) and req.method == "GET":
            return httpx.Response(status, json={"error": {"code": "SERVICE_UNAVAILABLE", "message": "down"}})
        return inner.handle_request(req)

    return httpx.MockTransport(handler)


def _live_engine_rt(cfg, store, sim, clock, read_transport):
    cfg.trading.live = True
    rc = TournamentClient(cfg.tournament, transport=read_transport, api_key="k", sleep=lambda s: None)
    wc = TournamentClient(cfg.tournament, transport=sim.transport(), api_key="k", allow_writes=True, sleep=lambda s: None)
    return Engine(cfg, store, rc, LiveExecutor(cfg, store, wc, clock=clock), clock=clock, depth_reads_per_loop=12)


# --- R3 #1 a quote placed and filled between two order reads still forces a positions re-read
def test_r3_fill_on_fresh_quote_is_seen_before_reposting(world):
    cfg, store, sim, clock, tmp = world
    cfg.maker.max_total_pct = 1000.0
    cfg.risk.max_total_exposure_pct = 1000.0
    cfg.trading.positions_refresh_s = 600.0  # only the fill triggers may re-read positions
    cfg.taker.enabled = cfg.pairs.enabled = False  # their own fills would force a re-read anyway
    cfg.trading.fresh_order_grace_s = 0.0  # isolate this mechanism from the projection-lag grace
    eng = live_engine(cfg, store, sim, clock)
    run(eng, clock, 1)  # positions read, then brand-new quotes: no earlier order of ours exists
    bids = sorted((o for o in mine_open(sim) if o.is_yes_bid), key=lambda o: -(o.remaining * o.yes_price))
    assert bids and bids[0].remaining * bids[0].yes_price > 0.5 * 0.05 * 100_000
    ex = bids[0].exchange_id
    sim.submit_other(ex, False, None, bids[0].remaining)  # filled before any GET /orders ever saw it
    for _ in range(3):
        eng.md.fetch_depth(sim.by_exchange[ex].market_id)
        run(eng, clock, 1)
        for b in [o for o in mine_open(sim) if o.exchange_id == ex and o.is_yes_bid]:
            sim.submit_other(ex, False, None, b.remaining)  # students keep hitting whatever we re-post
    assert sim.cost.get(ex, 0.0) <= 0.05 * 101_000 + 1


# --- R3 #2 a truncated fills history stays "unknown" on every later call, not just the first
def test_r3_truncated_fills_never_become_complete(world):
    cfg, store, sim, clock, tmp = world
    eng = live_engine(cfg, store, sim, clock)

    def endless(path, **params):
        n = int(params.get("cursor") or 0)
        return {"data": [{"id": 5000 - n, "exchangeId": "e8", "price": 0.5, "quantity": 1, "filledAt": "x"}],
                "pagination": {"hasMore": True, "nextCursor": str(n + 1)}}

    eng.client._get = endless
    assert eng._positions_from_fills() is None
    clock.t += 301  # past the 5-minute back-off (round 4 #4)
    assert eng._positions_from_fills() is None  # used to "complete" off the truncated cache


# --- R3 #3 with several re-quotes and little budget, no quote is pulled without its replacement
def test_r3_requotes_never_leave_a_gap(world):
    from sigcup.tournament.models import OrderRequest

    cfg, store, sim, clock, tmp = world
    cfg.trading.live = True
    wc = TournamentClient(cfg.tournament, transport=sim.transport(), api_key="k", allow_writes=True, sleep=lambda s: None)
    ex = LiveExecutor(cfg, store, wc, clock=clock)
    ex.writes_per_loop = lambda: 2
    qs = []
    for mid in ("166", "167"):
        exd = sim.markets[mid].exchange_id
        old = wc.place_order(OrderRequest(exd, "yes", "buy", 5, 0.30))
        qs.append(Intent(strategy="maker", market_id=mid, exchange_id=exd, kind="quote", side="bid", price=0.31,
                         qty=5, ttl_s=900, priority=PRIORITY_QUOTE, cancel_order_ids=[str(old.order_id)]))
    ex.execute(qs, {}, "l")
    for q in qs:
        assert len([o for o in mine_open(sim) if o.exchange_id == q.exchange_id and o.is_yes_bid]) == 1


# --- R3 #4 open orders unreadable -> one cancel-all (covers quotes placed since the last read)
def test_r3_orders_unreadable_cancels_everything(world):
    cfg, store, sim, clock, tmp = world
    state = {}
    eng = _live_engine_rt(cfg, store, sim, clock, _fail_path(sim, "/orders", state))
    run(eng, clock, 3)
    assert mine_open(sim)
    state["/orders"] = True
    clock.t += 30  # the next orders read is due
    run(eng, clock, 2)
    assert eng.orders_known is False and mine_open(sim) == []
    n_writes = sum(1 for c in sim.calls if c[0] != "GET")
    run(eng, clock, 2)
    assert sum(1 for c in sim.calls if c[0] != "GET") == n_writes  # nothing new while blind
    state["/orders"] = False
    run(eng, clock, 3)
    assert eng.orders_known is True and mine_open(sim)  # back to quoting


# --- R3 #5 one positions blip is retried next loop, not after a whole refresh period
def test_r3_positions_blip_retried_next_loop(world):
    cfg, store, sim, clock, tmp = world
    state = {}
    cfg.trading.positions_refresh_s = 30.0
    eng = _live_engine_rt(cfg, store, sim, clock, _fail_path(sim, "/portfolio/positions", state))
    run(eng, clock, 4)
    state["/portfolio/positions"] = True
    clock.t += 30
    run(eng, clock, 1)
    assert eng.positions_known is False
    state["/portfolio/positions"] = False
    run(eng, clock, 1)
    assert eng.positions_known is True  # retried 10 s later


# --- R3 #6 the election-night write budget follows the 5 s loop
def test_r3_election_night_writes_per_loop(world):
    cfg, store, sim, clock, tmp = world
    cfg.trading.live = True
    cfg.trading.mode = "election_night"
    wc = TournamentClient(cfg.tournament, transport=sim.transport(), api_key="k", allow_writes=True, sleep=lambda s: None)
    ex = LiveExecutor(cfg, store, wc, clock=clock)
    per_min = cfg.tournament.ratelimit.writes_per_min["engine"]
    assert ex.writes_per_loop() * 60 / cfg.election_night.loop_interval_s <= 2 * per_min


# --- R3 caveat: a too-long rate-limit wait or a failed top-of-book read never ends the loop
def test_r3_limiter_timeout_and_tops_failure_do_not_abort_the_loop(world):
    from sigcup.db import connect
    from sigcup.ratelimit import RateLimiter

    cfg, store, sim, clock, tmp = world
    state = {}
    eng = _live_engine_rt(cfg, store, sim, clock, _fail_path(sim, "/exchanges/prices", state))
    run(eng, clock, 2)
    state["/exchanges/prices"] = True
    store.execute("UPDATE t_book_top_latest SET ts=0")  # force the engine to fetch tops itself
    rep = run(eng, clock, 1)
    assert rep.get("loop_id")
    # writes blocked for 200 s (> the 120 s max wait): placements are deferred, the loop completes
    lim = RateLimiter(connect(tmp / "rl.db"), clock=clock, sleep=lambda s: None)
    eng.executor.client.limiter = lim
    for b in eng.executor.client._buckets(True):
        lim.penalize(b.name, 200)
    store.execute("UPDATE k_latest SET yes_bid=yes_bid+0.03, yes_ask=yes_ask+0.03, ts=?", (clock.t,))
    rep = run(eng, clock, 1)
    assert rep.get("loop_id")


# ============================================================ review round 4 (2026-10-01 ~02:10)
# --- R4 #1 a fill just before a blind spell (orders unreadable) is seen on recovery
def test_r4_fill_before_blind_spell_seen_on_recovery(world):
    cfg, store, sim, clock, tmp = world
    cfg.maker.max_total_pct = 1000.0
    cfg.risk.max_total_exposure_pct = 1000.0
    cfg.trading.positions_refresh_s = 600.0
    cfg.taker.enabled = cfg.pairs.enabled = False
    state = {}
    eng = _live_engine_rt(cfg, store, sim, clock, _fail_path(sim, "/orders", state))
    run(eng, clock, 4)
    for _ in range(10):  # settle: a good GET /orders with nothing placed since (the reviewer's case)
        eng._last_orders = 0.0
        run(eng, clock, 1)
        if not eng.executor.placed_since_read:
            break
    assert not eng.executor.placed_since_read
    bids = sorted((o for o in mine_open(sim) if o.is_yes_bid), key=lambda o: -(o.remaining * o.yes_price))
    assert bids and bids[0].remaining * bids[0].yes_price > 0.5 * 0.05 * 100_000
    ex = bids[0].exchange_id
    sim.submit_other(ex, False, None, bids[0].remaining)  # filled ...
    state["/orders"] = True  # ... then GET /orders goes down before we see it
    clock.t += 30
    run(eng, clock, 1)
    assert eng.orders_known is False
    state["/orders"] = False
    for _ in range(3):
        eng.md.fetch_depth(sim.by_exchange[ex].market_id)
        run(eng, clock, 1)
        for b in [o for o in mine_open(sim) if o.exchange_id == ex and o.is_yes_bid]:
            sim.submit_other(ex, False, None, b.remaining)
    assert sim.cost.get(ex, 0.0) <= 0.05 * 101_000 + 1


# --- a re-quote whose cancel finds the old quote already closed (filled since the last read) must not
#     post a full-size replacement against the stale position
def test_cancel_finding_order_closed_holds_the_replacement(world):
    cfg, store, sim, clock, tmp = world
    cfg.maker.max_total_pct = 1000.0
    cfg.risk.max_total_exposure_pct = 1000.0
    cfg.trading.positions_refresh_s = 600.0
    cfg.trading.orders_refresh_s = 600.0  # nothing re-read unless something forces it
    cfg.taker.enabled = cfg.pairs.enabled = False
    eng = live_engine(cfg, store, sim, clock)
    run(eng, clock, 4)
    for _ in range(10):
        eng._last_orders = 0.0
        run(eng, clock, 1)
        if not eng.executor.placed_since_read:
            break
    bids = sorted((o for o in mine_open(sim) if o.is_yes_bid), key=lambda o: -(o.remaining * o.yes_price))
    assert bids and bids[0].remaining * bids[0].yes_price > 0.5 * 0.05 * 100_000
    ex = bids[0].exchange_id
    sim.submit_other(ex, False, None, bids[0].remaining)  # filled after our last GET /orders
    row = eng.mapping[sim.by_exchange[ex].market_id]
    d = -0.02 if row.side_flip else 0.02  # FV moves 2 pts: the maker re-quotes that (filled) bid
    store.execute("UPDATE k_latest SET yes_bid=yes_bid+?, yes_ask=yes_ask+?, ts=? WHERE ticker=?",
                  (d, d, clock.t, row.kalshi_ticker))
    for _ in range(4):
        eng.md.fetch_depth(sim.by_exchange[ex].market_id)
        run(eng, clock, 1)
        for b in [o for o in mine_open(sim) if o.exchange_id == ex and o.is_yes_bid]:
            sim.submit_other(ex, False, None, b.remaining)  # students hit whatever we re-post
    assert sim.cost.get(ex, 0.0) <= 0.05 * 101_000 + 1


def test_cancel_finding_order_fully_filled_holds_the_replacement(world):
    """Same, with the quote FULLY filled and the pre-placement fills check switched off: the cancel
    (409 / cancel-all count) alone must hold the replacement."""
    cfg, store, sim, clock, tmp = world
    cfg.maker.max_total_pct = 1000.0
    cfg.risk.max_total_exposure_pct = 1000.0
    cfg.trading.positions_refresh_s = 600.0
    cfg.trading.orders_refresh_s = 600.0
    cfg.taker.enabled = cfg.pairs.enabled = False
    eng = live_engine(cfg, store, sim, clock)
    eng.executor.fills_since = None
    run(eng, clock, 4)
    for _ in range(10):
        eng._last_orders = 0.0
        run(eng, clock, 1)
        if not eng.executor.placed_since_read:
            break
    bids = sorted((o for o in mine_open(sim) if o.is_yes_bid), key=lambda o: -(o.remaining * o.yes_price))
    assert bids and bids[0].remaining * bids[0].yes_price > 0.5 * 0.05 * 100_000
    b0 = bids[0]
    ex = b0.exchange_id
    ahead = sum(o.remaining for o in sim.orders.values()
                if o.open and o.exchange_id == ex and o.is_yes_bid and o.yes_price >= b0.yes_price)
    sim.submit_other(ex, False, b0.yes_price, ahead)  # fills everything down to (and including) our bid
    assert not sim.orders[b0.order_id].open
    row = eng.mapping[sim.by_exchange[ex].market_id]
    d = -0.02 if row.side_flip else 0.02
    store.execute("UPDATE k_latest SET yes_bid=yes_bid+?, yes_ask=yes_ask+?, ts=? WHERE ticker=?",
                  (d, d, clock.t, row.kalshi_ticker))
    for _ in range(4):
        eng.md.fetch_depth(sim.by_exchange[ex].market_id)
        run(eng, clock, 1)
        for b in [o for o in mine_open(sim) if o.exchange_id == ex and o.is_yes_bid]:
            sim.submit_other(ex, False, None, b.remaining)
    assert sim.cost.get(ex, 0.0) <= 0.05 * 101_000 + 1


# --- R4 #2 a blind loop in an exchange outage is short (STOP stays responsive)
def test_r4_blind_loop_does_not_stall_in_an_outage(world):
    cfg, store, sim, clock, tmp = world
    state = {"down": False}
    inner = sim.transport()

    def handler(req):
        if state["down"]:
            return httpx.Response(503, json={"error": {"code": "SERVICE_UNAVAILABLE", "message": "down"}})
        return inner.handle_request(req)

    def sleep(s):
        clock.t += s

    cfg.trading.live = True
    t = httpx.MockTransport(handler)
    rc = TournamentClient(cfg.tournament, transport=t, api_key="k", sleep=sleep)
    wc = TournamentClient(cfg.tournament, transport=t, api_key="k", allow_writes=True, sleep=sleep)
    eng = Engine(cfg, store, rc, LiveExecutor(cfg, store, wc, clock=clock), clock=clock, depth_reads_per_loop=12)
    run(eng, clock, 3)
    state["down"] = True
    clock.t += 30
    for _ in range(3):
        t0 = clock.t
        eng.step()
        assert clock.t - t0 < 20, f"a blind loop took {clock.t - t0:.0f} s"
        clock.t += 10


def test_r4_client_circuit_breaker():
    state = {"down": True, "n": 0}

    def handler(req):
        state["n"] += 1
        if state["down"]:
            return httpx.Response(503, json={"error": {"code": "SERVICE_UNAVAILABLE", "message": "down"}})
        return httpx.Response(200, json={"data": []})

    c = TournamentClient(Config().tournament, transport=httpx.MockTransport(handler), api_key="k", sleep=lambda s: None)
    for expected in (c.cfg.max_retries + 1, 1, 1):  # full retries once, then one attempt per request
        state["n"] = 0
        with pytest.raises(Exception):
            c._get("/x")
        assert state["n"] == expected
    state["down"] = False
    c._get("/x")  # the server answers: breaker resets
    state["down"], state["n"] = True, 0
    with pytest.raises(Exception):
        c._get("/x")
    assert state["n"] == c.cfg.max_retries + 1


# ============================================================ review round 5 (2026-10-01 ~02:40)
# --- R5 #1 one flaky endpoint does not take the retries away from the others (e.g. GET /orders)
def test_r5_breaker_is_per_endpoint():
    state = {"orders_fail": 0}

    def handler(req):
        if req.url.path.endswith("/exchanges/prices"):
            return httpx.Response(503, json={"error": {"code": "SERVICE_UNAVAILABLE", "message": "down"}})
        if req.url.path.endswith("/orders") and state["orders_fail"] > 0:
            state["orders_fail"] -= 1
            return httpx.Response(503, json={"error": {"code": "SERVICE_UNAVAILABLE", "message": "blip"}})
        return httpx.Response(200, json={"data": [], "pagination": {"hasMore": False, "nextCursor": None}})

    c = TournamentClient(Config().tournament, transport=httpx.MockTransport(handler), api_key="k", sleep=lambda s: None)
    for _ in range(2):
        with pytest.raises(Exception):
            c._get("/exchanges/prices")  # this endpoint's breaker opens
    state["orders_fail"] = 2
    assert c._get("/orders") == {"data": [], "pagination": {"hasMore": False, "nextCursor": None}}  # still retried


def test_r5_two_tripped_endpoints_mean_outage():
    n = {"x": 0}

    def handler(req):
        n["x"] += 1
        return httpx.Response(503, json={"error": {"code": "SERVICE_UNAVAILABLE", "message": "down"}})

    c = TournamentClient(Config().tournament, transport=httpx.MockTransport(handler), api_key="k", sleep=lambda s: None)
    for p in ("/a", "/b"):
        with pytest.raises(Exception):
            c._get(p)
    n["x"] = 0
    with pytest.raises(Exception):
        c._get("/c")  # a third endpoint fails fast too
    assert n["x"] == 1


# --- R5 #2 the urgent cancel-all shortcut never takes down a manual order the engine hasn't seen yet
def test_r5_shortcut_spares_unseen_manual_order(world):
    import json as _j

    from sigcup.tournament.models import OrderRequest

    cfg, store, sim, clock, tmp = world
    eng = live_engine(cfg, store, sim, clock)
    run(eng, clock, 5)
    exd = sim.markets["166"].exchange_id
    manual = eng.executor.client.place_order(OrderRequest(exd, "yes", "buy", 1, 0.01))
    store.execute("INSERT INTO t_orders(order_id,exchange_id,side,action,price,quantity,open,raw,updated_at) "
                  "VALUES(?,?,?,?,?,?,?,?,?)", (str(manual.order_id), exd, "yes", "buy", 0.01, 1, 1,
                                                 _j.dumps({"manual": True}), clock.t))  # as the TUI records it
    store.execute("UPDATE k_latest SET ts=?", (clock.t - cfg.fv.stale_after_s - 60,))
    eng._last_orders = clock.t  # no GET /orders this loop: the engine has not seen the manual order
    run(eng, clock, 1)
    assert [o for o in mine_open(sim) if str(o.order_id) == str(manual.order_id)]


# --- R5 #4 adopted rows do not vote on the NO-price convention
def test_r5_adopted_rows_do_not_teach_the_convention(world):
    from sigcup.executor import adopt_orphans, record_intent
    from sigcup.tournament.models import Order

    cfg, store, sim, clock, tmp = world
    store.execute("INSERT INTO t_orders(order_id,exchange_id,side,action,price,quantity,open,raw) "
                  "VALUES('1','e1','yes','sell',0.70,5,1,'{\"adopted\": true}')")
    voter = Order.from_api({"id": 1, "exchangeId": "e1", "side": "no", "action": "buy", "quantity": 5,
                            "priceLimit": 0.70, "status": "open"})  # would vote "YES-denominated"
    ids = {}
    for p in (0.40, 0.60):
        it = Intent(strategy="maker", market_id="166", exchange_id="e1", kind="quote", side="ask", price=p, qty=5)
        it.ts = clock.t
        record_intent(store, it, "live")
        store.execute("UPDATE intents SET status='unknown' WHERE intent_id=?", (it.intent_id,))
        ids[p] = it.intent_id
    orphan = Order.from_api({"id": 2, "exchangeId": "e1", "side": "no", "action": "buy", "quantity": 5,
                             "priceLimit": 0.40, "status": "open"})
    assert adopt_orphans(store, [voter, orphan], clock.t) == 1
    assert store.one("SELECT intent_id FROM t_orders WHERE order_id='2'")["intent_id"] == ids[0.60]  # side-relative


# --- R4 #3 orphan adoption uses the NO-price convention our own orders reveal
def test_r4_orphan_price_convention_learned_from_own_orders(world):
    from sigcup.executor import adopt_orphans, record_intent
    from sigcup.tournament.models import Order

    cfg, store, sim, clock, tmp = world
    store.execute("INSERT INTO t_orders(order_id,exchange_id,side,action,price,quantity,open) "
                  "VALUES('1','e1','yes','sell',0.70,5,1)")
    known = Order.from_api({"id": 1, "exchangeId": "e1", "side": "no", "action": "buy", "quantity": 5,
                            "priceLimit": 0.70, "status": "open"})  # API reports YES-denominated limits
    ids = {}
    for p in (0.40, 0.60):
        it = Intent(strategy="maker", market_id="166", exchange_id="e1", kind="quote", side="ask", price=p, qty=5)
        it.ts = clock.t
        record_intent(store, it, "live")
        store.execute("UPDATE intents SET status='unknown' WHERE intent_id=?", (it.intent_id,))
        ids[p] = it.intent_id
    orphan = Order.from_api({"id": 2, "exchangeId": "e1", "side": "no", "action": "buy", "quantity": 5,
                             "priceLimit": 0.40, "status": "open"})  # YES price 0.40 under that convention
    assert adopt_orphans(store, [known, orphan], clock.t) == 1
    row = store.one("SELECT price, intent_id FROM t_orders WHERE order_id='2'")
    assert row["price"] == 0.40 and row["intent_id"] == ids[0.40]


# --- R4 #4 a too-long fills history is not re-read on every retry
def test_r4_truncated_fills_backoff(world):
    cfg, store, sim, clock, tmp = world
    eng = live_engine(cfg, store, sim, clock)
    calls = {"n": 0}

    def endless(path, **params):
        calls["n"] += 1
        n = int(params.get("cursor") or 0)
        return {"data": [{"id": 9000 - n, "exchangeId": "e8", "price": 0.5, "quantity": 1, "filledAt": "x"}],
                "pagination": {"hasMore": True, "nextCursor": str(n + 1)}}

    eng.client._get = endless
    assert eng._positions_from_fills() is None
    first = calls["n"]
    clock.t += 30
    assert eng._positions_from_fills() is None and calls["n"] == first  # no reads within 5 minutes


# --- API spec: GET /orders is a reporting projection that may trail the engine (coverage.
#     projectedThroughSequence). A just-placed quote missing from the next read must not be duplicated.
def _lagging_orders(sim, clock, lag):
    import json as _j

    inner = sim.transport()

    def handler(req):
        resp = inner.handle_request(req)
        if req.method == "GET" and req.url.path.endswith("/orders") and resp.status_code == 200:
            d = _j.loads(resp.content)
            d["data"] = [o for o in d.get("data") or [] if parse_iso(o["createdAt"]).timestamp() <= clock.t - lag]
            return httpx.Response(200, json=d)
        return resp

    return httpx.MockTransport(handler)


def test_projection_lag_does_not_duplicate_quotes(world):
    import collections

    cfg, store, sim, clock, tmp = world
    eng = _live_engine_rt(cfg, store, sim, clock, _lagging_orders(sim, clock, 15))
    for i in range(8):  # at EVERY loop: the duplicates get cleaned up later, so the end state hides them
        run(eng, clock, 1)
        per_side = collections.Counter((o.exchange_id, o.is_yes_bid) for o in mine_open(sim)
                                       if _strategy_of(store, o.order_id) == "maker")
        assert not per_side or max(per_side.values()) == 1, f"duplicate maker quotes after loop {i}"


def test_projection_lag_grace_never_resurrects_a_cancelled_quote(world):
    cfg, store, sim, clock, tmp = world
    eng = _live_engine_rt(cfg, store, sim, clock, _lagging_orders(sim, clock, 15))
    run(eng, clock, 1)
    fresh = dict(eng.executor.fresh)
    assert fresh
    oid = next(iter(fresh))
    from sigcup.strategies.base import MarketState

    ex = fresh[oid][0].exchange_id
    ms = MarketState(sim.by_exchange[ex].market_id, ex, "t", make_fv(0.5))
    it = Intent(strategy="maker", market_id=ms.market_id, exchange_id=ex, kind="cancel", cancel_order_ids=[oid],
                priority=PRIORITY_CANCEL)
    eng.executor.execute([it], {ms.market_id: ms}, "l")
    assert oid not in eng.executor.fresh


# ============================================================ review round 6 (2026-10-01 ~02:45)
# --- R6 #1 a FRESH quote (inside the projection-lag grace) that fully fills is never re-posted at full size
def test_r6_fresh_quote_filled_inside_grace(world):
    cfg, store, sim, clock, tmp = world
    cfg.maker.max_total_pct = 1000.0
    cfg.risk.max_total_exposure_pct = 1000.0
    cfg.trading.positions_refresh_s = 600.0
    cfg.trading.orders_refresh_s = 10.0  # GET /orders every loop (as when something is sent each loop)
    cfg.taker.enabled = cfg.pairs.enabled = False
    eng = _live_engine_rt(cfg, store, sim, clock, _lagging_orders(sim, clock, 25))
    run(eng, clock, 1)  # quotes placed: fresh, hidden from GET /orders for 25 s
    bids = sorted((o for o in mine_open(sim) if o.is_yes_bid), key=lambda o: -(o.remaining * o.yes_price))
    assert bids and bids[0].remaining * bids[0].yes_price > 0.5 * 0.05 * 100_000
    ex = bids[0].exchange_id
    sim.submit_other(ex, False, None, bids[0].remaining + 5000)  # filled completely
    row = eng.mapping[sim.by_exchange[ex].market_id]
    d = -0.02 if row.side_flip else 0.02  # and the maker wants to re-quote it inside the grace
    store.execute("UPDATE k_latest SET yes_bid=yes_bid+?, yes_ask=yes_ask+?, ts=? WHERE ticker=?",
                  (d, d, clock.t, row.kalshi_ticker))
    for _ in range(4):
        eng.md.fetch_depth(sim.by_exchange[ex].market_id)
        run(eng, clock, 1)
        for b in [o for o in mine_open(sim) if o.exchange_id == ex and o.is_yes_bid]:
            sim.submit_other(ex, False, None, b.remaining)
    assert sim.cost.get(ex, 0.0) <= 0.05 * 101_000 + 1


# --- R6 #2 GET /orders and cancels keep their retries when OTHER endpoints are tripped
def test_r6_critical_endpoints_keep_retries():
    n = {"orders": 0}

    def handler(req):
        p = req.url.path
        if p.endswith("/orders"):
            n["orders"] += 1
        return httpx.Response(503, json={"error": {"code": "SERVICE_UNAVAILABLE", "message": "down"}})

    c = TournamentClient(Config().tournament, transport=httpx.MockTransport(handler), api_key="k", sleep=lambda s: None)
    for p in ("/exchanges/prices", "/markets/12/orderbook"):  # one backend, two endpoints
        with pytest.raises(Exception):
            c._get(p)
    with pytest.raises(Exception):
        c._get("/orders")
    assert n["orders"] == c.cfg.max_retries + 1  # full retries, not fail-fast


# --- R6 #3 a lost response plus projection lag never stacks a duplicate quote
def test_r6_lost_response_with_projection_lag_no_duplicate(world):
    import collections

    cfg, store, sim, clock, tmp = world
    cfg.taker.enabled = cfg.pairs.enabled = False
    state = {"lose": True}
    lag = _lagging_orders(sim, clock, 25)

    def writes(req):
        resp = sim.transport().handle_request(req)
        if req.url.path.endswith("/orders/batch") and state["lose"]:
            return httpx.Response(503, json={"error": {"code": "SERVICE_UNAVAILABLE", "message": "lost"}})
        return resp

    cfg.trading.live = True
    rc = TournamentClient(cfg.tournament, transport=lag, api_key="k", sleep=lambda s: None)
    wc = TournamentClient(cfg.tournament, transport=httpx.MockTransport(writes), api_key="k", allow_writes=True,
                          sleep=lambda s: None)
    eng = Engine(cfg, store, rc, LiveExecutor(cfg, store, wc, clock=clock), clock=clock, depth_reads_per_loop=12)
    run(eng, clock, 1)
    state["lose"] = False
    for i in range(6):
        run(eng, clock, 1)
        per_side = collections.Counter((o.exchange_id, o.is_yes_bid) for o in mine_open(sim))
        assert not per_side or max(per_side.values()) == 1, f"duplicate quotes after loop {i}"


# --- R6 (with #2) one transient write failure stops this loop's other writes (no outage stall)
def test_r6_write_trouble_stops_the_loop(world):
    cfg, store, sim, clock, tmp = world
    cfg.trading.live = True
    calls = {"DELETE": 0, "POST": 0}
    inner = sim.transport()

    def handler(req):
        if req.method in calls:
            calls[req.method] += 1
        if req.method == "DELETE":
            return httpx.Response(503, json={"error": {"code": "SERVICE_UNAVAILABLE", "message": "down"}})
        return inner.handle_request(req)

    wc = TournamentClient(cfg.tournament, transport=httpx.MockTransport(handler), api_key="k", allow_writes=True,
                          sleep=lambda s: None)
    ex = LiveExecutor(cfg, store, wc, clock=clock)
    cancels = [Intent(strategy="maker", market_id=str(i), exchange_id=f"x{i}", kind="cancel",
                      cancel_order_ids=[f"o{i}"], priority=PRIORITY_CANCEL) for i in range(5)]
    quote = Intent(strategy="maker", market_id="166", exchange_id=sim.markets["166"].exchange_id, kind="quote",
                   side="bid", price=0.30, qty=1, ttl_s=900, priority=PRIORITY_QUOTE)
    ex.execute(cancels + [quote], {}, "l")
    assert calls["DELETE"] == wc.cfg.max_retries + 1  # one cancel tried (with its retries), the rest deferred
    assert calls["POST"] == 0  # and nothing placed while writes are failing


# ============================================================ review round 7 (2026-10-01 ~02:55)
def _two_markets_one_failing(sim, store, cfg, clock, fail_ex):
    """A live executor whose cancels fail (503) on one exchange only; one resting bid per market."""
    from sigcup.strategies.base import MarketState, QuoteMeta
    from sigcup.tournament.models import OrderRequest

    cfg.trading.live = True
    inner = sim.transport()

    def handler(req):
        import json as _j

        body = _j.loads(req.content) if req.content else {}
        target = (req.method == "DELETE" and req.url.path.rsplit("/", 1)[-1] in fail_ex["ids"]) or \
                 (req.url.path.endswith("/orders/cancel-all") and str(body.get("exchangeId")) == fail_ex["ex"])
        if target:
            return httpx.Response(503, json={"error": {"code": "SERVICE_UNAVAILABLE", "message": "shard down"}})
        return inner.handle_request(req)

    wc = TournamentClient(cfg.tournament, transport=httpx.MockTransport(handler), api_key="k", allow_writes=True,
                          sleep=lambda s: None)
    ex = LiveExecutor(cfg, store, wc, clock=clock)
    states, intents = {}, []
    for mid in ("166", "167"):
        exd = sim.markets[mid].exchange_id
        o = TournamentClient(cfg.tournament, transport=inner, api_key="k", allow_writes=True,
                             sleep=lambda s: None).place_order(OrderRequest(exd, "yes", "buy", 5, 0.30))
        oid = str(o.order_id)
        if mid == "166":
            fail_ex["ex"], fail_ex["ids"] = exd, {oid}
        open_o = wc.open_orders()
        states[mid] = MarketState(mid, exd, "t", make_fv(0.25), open_orders=[x for x in open_o if x.exchange_id == exd],
                                  quote_meta={oid: QuoteMeta(oid, "bid", 0.30, 5, 0.31, "maker")})
        intents.append(Intent(strategy="maker", market_id=mid, exchange_id=exd, kind="cancel", cancel_order_ids=[oid],
                              priority=0, reason="guard: adverse"))  # urgent
    return ex, states, intents


# --- R7 #1 one market's failing cancel never starves the other markets' URGENT cancels
def test_r7_failing_market_does_not_starve_urgent_cancels(world):
    cfg, store, sim, clock, tmp = world
    fail = {"ex": None, "ids": set()}
    ex, states, intents = _two_markets_one_failing(sim, store, cfg, clock, fail)
    ex.execute(intents, states, "l1")
    good = sim.markets["167"].exchange_id
    assert not [o for o in mine_open(sim) if o.exchange_id == good]  # B's adverse bid is gone


def test_r7_failing_exchange_goes_last(world):
    from sigcup.tournament.models import OrderRequest

    cfg, store, sim, clock, tmp = world
    fail = {"ex": None, "ids": set()}
    ex, states, intents = _two_markets_one_failing(sim, store, cfg, clock, fail)
    good = sim.markets["167"].exchange_id
    target = intents[1].cancel_order_ids[0]
    # an untargeted HEALTHY maker quote: the tournament-wide shortcut must not apply (it would take it down)
    from sigcup.strategies.base import QuoteMeta

    keep = ex.client.place_order(OrderRequest(good, "yes", "buy", 1, 0.01))
    kid = str(keep.order_id)
    states["167"].open_orders = states["167"].open_orders + [o for o in ex.client.open_orders() if o.order_id == kid]
    states["167"].quote_meta[kid] = QuoteMeta(kid, "bid", 0.01, 1, 0.3, "maker")
    ex.writes_per_loop = lambda: 1  # one cancel per loop
    ex.execute(intents, states, "l1")  # the failing market goes first and fails
    for it in intents:
        it.status = "new"
    ex.execute(intents, states, "l2")  # now it goes last: the other market's cancel runs
    assert target not in {str(o.order_id) for o in mine_open(sim)}


# --- R7 #2 a fill on one market only holds back replacements on THAT market
def test_r7_fills_check_is_per_market(world):
    from sigcup.tournament.models import OrderRequest

    cfg, store, sim, clock, tmp = world
    cfg.trading.live = True
    wc = TournamentClient(cfg.tournament, transport=sim.transport(), api_key="k", allow_writes=True, sleep=lambda s: None)
    ex = LiveExecutor(cfg, store, wc, clock=clock)
    ea, eb = sim.markets["166"].exchange_id, sim.markets["167"].exchange_id
    ex.fills_since = lambda: {ea}  # a fill on market A only
    qs = []
    for mid, e in (("166", ea), ("167", eb)):
        old = wc.place_order(OrderRequest(e, "yes", "buy", 5, 0.30))
        qs.append(Intent(strategy="maker", market_id=mid, exchange_id=e, kind="quote", side="bid", price=0.31, qty=5,
                         ttl_s=900, priority=PRIORITY_QUOTE, cancel_order_ids=[str(old.order_id)]))
    ex.execute(qs, {}, "l")
    assert [o.yes_price for o in mine_open(sim) if o.exchange_id == eb] == [0.31]  # B replaced
    assert [o for o in mine_open(sim) if o.exchange_id == ea] == []  # A cancelled, replacement waits
    assert ex.maybe_filled is True


# --- R7 #3 a cancel that went out but is reported "not done" still marks the book stale
def test_r7_unsuccessful_cancel_still_marks_book(world):
    from sigcup.tournament.models import OrderRequest

    cfg, store, sim, clock, tmp = world
    cfg.trading.live = True
    wc = TournamentClient(cfg.tournament, transport=sim.transport(), api_key="k", allow_writes=True, sleep=lambda s: None)
    ex = LiveExecutor(cfg, store, wc, clock=clock)
    e = sim.markets["166"].exchange_id
    old = wc.place_order(OrderRequest(e, "yes", "buy", 5, 0.30))
    sim.submit_other(e, False, None, 5)  # filled: the cancel will answer 409 "already closed"
    q = Intent(strategy="maker", market_id="166", exchange_id=e, kind="quote", side="bid", price=0.31, qty=5,
               ttl_s=900, priority=PRIORITY_QUOTE, cancel_order_ids=[str(old.order_id)])
    ex.execute([q], {}, "l")
    assert e in ex.touched and ex.maybe_filled


# --- soak finding: Kalshi feed stale everywhere -> every quote pulled in ONE loop (one cancel-all)
def test_soak_feed_outage_pulls_all_quotes_in_one_loop(world):
    cfg, store, sim, clock, tmp = world
    eng = live_engine(cfg, store, sim, clock)
    run(eng, clock, 5)
    quoted = {o.exchange_id for o in mine_open(sim)}
    assert len(quoted) > eng.executor.writes_per_loop()  # more markets than one loop's writes
    store.execute("UPDATE k_latest SET ts=?", (clock.t - cfg.fv.stale_after_s - 60,))
    run(eng, clock, 1)
    assert mine_open(sim) == []


def test_soak_cancel_all_shortcut_spares_manual_orders(world):
    from sigcup.tournament.models import OrderRequest

    cfg, store, sim, clock, tmp = world
    import json as _j

    eng = live_engine(cfg, store, sim, clock)
    run(eng, clock, 5)
    exd = sim.markets["166"].exchange_id
    manual = eng.executor.client.place_order(OrderRequest(exd, "yes", "buy", 1, 0.01))
    store.execute("INSERT INTO t_orders(order_id,exchange_id,side,action,price,quantity,open,raw,updated_at) "
                  "VALUES(?,?,?,?,?,?,?,?,?)", (str(manual.order_id), exd, "yes", "buy", 0.01, 1, 1,
                                                 _j.dumps({"manual": True}), clock.t - 1000))  # as the TUI records it
    clock.t += 31  # next loop re-reads orders and sees the manual one
    store.execute("UPDATE k_latest SET ts=?", (clock.t - cfg.fv.stale_after_s - 60,))
    run(eng, clock, 1)
    assert [o.order_id for o in mine_open(sim) if str(o.order_id) == str(manual.order_id)]


def test_soak_processed_then_rate_limited_is_unknown_not_failed(world):
    """Soak seed 71 (48 h): attempt 1 was processed but answered 502 ORDER_STATUS_UNKNOWN, the retry got a
    429. Judged by the last error the intent was 'failed', so the live order was never adopted and the
    maker quoted beside it. Any possibly-processed attempt must leave the outcome 'unknown'."""
    cfg, store, sim, clock, tmp = world
    cfg.trading.live = True
    inner = sim.transport()
    state = {"n": 0}

    def handler(req):
        if req.url.path.endswith("/orders/batch"):
            state["n"] += 1
            if state["n"] == 1:
                inner.handle_request(req)  # the exchange processed it...
                return httpx.Response(502, json={"error": {"code": "ORDER_STATUS_UNKNOWN", "message": "?"}})
            return httpx.Response(429, json={"error": {"code": "RATE_LIMITED", "message": "slow down"}},
                                  headers={"Retry-After": "60"})  # ...and the retry was rate-limited
        return inner.handle_request(req)

    wc = TournamentClient(cfg.tournament, transport=httpx.MockTransport(handler), api_key="k", allow_writes=True,
                          sleep=lambda s: None)
    ex = LiveExecutor(cfg, store, wc, clock=clock)
    exd = sim.markets["166"].exchange_id
    q = Intent(strategy="maker", market_id="166", exchange_id=exd, kind="quote", side="bid", price=0.30, qty=5,
               ttl_s=900, priority=PRIORITY_QUOTE)
    ex.execute([q], {}, "l")
    assert store.one("SELECT status FROM intents WHERE intent_id=?", (q.intent_id,))["status"] == "unknown"
    assert (exd, "bid") in ex.unknown_sides  # no new quote on that side until it is adopted
    assert [o for o in mine_open(sim) if o.exchange_id == exd]  # (it does exist)


def test_retry_wait_too_long_after_possibly_processed_attempt_is_unknown(world):
    """Review: attempt 1 processed but answered 503, then the limiter wait for the retry exceeds max_wait.
    The local RateLimited must still carry maybe_processed (else 'failed' and never adopted)."""
    from sigcup.db import connect
    from sigcup.ratelimit import RateLimiter

    cfg, store, sim, clock, tmp = world
    cfg.trading.live = True
    inner = sim.transport()
    state = {"n": 0}
    lim = RateLimiter(connect(tmp / "rl2.db"), clock=clock, sleep=lambda s: None)

    def handler(req):
        if req.url.path.endswith("/orders/batch"):
            state["n"] += 1
            inner.handle_request(req)  # processed...
            for b in wc._buckets(True):
                lim.penalize(b.name, 200)  # ...and the key is rate-limited for longer than max_wait
            return httpx.Response(503, json={"error": {"code": "SERVICE_UNAVAILABLE", "message": "lost"}})
        return inner.handle_request(req)

    wc = TournamentClient(cfg.tournament, transport=httpx.MockTransport(handler), api_key="k", allow_writes=True,
                          limiter=lim, sleep=lambda s: None)
    ex = LiveExecutor(cfg, store, wc, clock=clock)
    exd = sim.markets["166"].exchange_id
    q = Intent(strategy="maker", market_id="166", exchange_id=exd, kind="quote", side="bid", price=0.30, qty=5,
               ttl_s=900, priority=PRIORITY_QUOTE)
    ex.execute([q], {}, "l")
    assert state["n"] == 1
    assert store.one("SELECT status FROM intents WHERE intent_id=?", (q.intent_id,))["status"] == "unknown"


def test_soak_feed_outage_shortcut_takes_orphans_along(world):
    """Orphans (orders of ours with no record yet, e.g. a lost response) must not block the one-loop
    cancel-all when every FV goes stale (soak seed 74: 20% faults, 25 s lag)."""
    from sigcup.tournament.models import OrderRequest

    from sigcup.executor import record_intent

    cfg, store, sim, clock, tmp = world
    eng = live_engine(cfg, store, sim, clock)
    run(eng, clock, 5)
    e167 = sim.markets["167"].exchange_id
    orphan = eng.executor.client.place_order(OrderRequest(e167, "yes", "buy", 1, 0.02))
    # ...left by one of OUR placements on that exchange whose outcome is unknown (not matched for adoption)
    lost = Intent(strategy="taker", market_id="167", exchange_id=e167, kind="take", side="ask", price=0.9, qty=1)
    lost.ts = clock.t
    record_intent(store, lost, "live")
    store.execute("UPDATE intents SET status='unknown' WHERE intent_id=?", (lost.intent_id,))
    clock.t += 31  # the next read sees it, unrecorded
    store.execute("UPDATE k_latest SET ts=?", (clock.t - cfg.fv.stale_after_s - 60,))
    run(eng, clock, 1)
    assert mine_open(sim) == []  # every quote AND the orphan gone in one loop
    assert str(orphan.order_id) not in {str(o.order_id) for o in mine_open(sim)}


def test_soak_unseen_orphan_cancelled_blind_when_fv_goes_stale(world):
    """Soak seed 74: a quote placed seconds before the feed went stale lost its response; hidden by the
    projection lag, it rested on the stale FV until adopted. An unknown placement on a market whose FV is
    stale now triggers a blind cancel-all on that exchange."""
    from sigcup.executor import record_intent
    from sigcup.strategies.base import MarketState
    from sigcup.tournament.models import OrderRequest

    cfg, store, sim, clock, tmp = world
    cfg.trading.live = True
    wc = TournamentClient(cfg.tournament, transport=sim.transport(), api_key="k", allow_writes=True, sleep=lambda s: None)
    ex = LiveExecutor(cfg, store, wc, clock=clock)
    exd = sim.markets["166"].exchange_id
    orphan = wc.place_order(OrderRequest(exd, "yes", "buy", 5, 0.30))  # placed, response "lost"
    it = Intent(strategy="maker", market_id="166", exchange_id=exd, kind="quote", side="bid", price=0.30, qty=5)
    it.ts = clock.t
    record_intent(store, it, "live")
    store.execute("UPDATE intents SET status='unknown' WHERE intent_id=?", (it.intent_id,))
    ex._block_side(it)
    states = {"166": MarketState("166", exd, "t", make_fv(0.32, stale=True))}  # nothing of ours visible yet
    ex.execute([], states, "l")
    assert str(orphan.order_id) not in {str(o.order_id) for o in mine_open(sim)}
    # with a fresh FV the same unknown placement is left alone (adoption handles it)
    orphan2 = wc.place_order(OrderRequest(exd, "yes", "buy", 5, 0.30))
    ex._block_side(it)
    ex.execute([], {"166": MarketState("166", exd, "t", make_fv(0.32))}, "l2")
    assert str(orphan2.order_id) in {str(o.order_id) for o in mine_open(sim)}


def test_soak_election_night_order_cap_counts_lost_responses(world):
    """Soak (election night, 20% faults): orders whose response was lost were not counted against the
    20/min cap, so the exchange saw up to 24 in a minute. Orders count when they are SENT."""
    cfg, store, sim, clock, tmp = world
    cfg.trading.live = True
    cfg.trading.mode = "election_night"
    inner = sim.transport()
    state = {"lose": True}

    def handler(req):
        resp = inner.handle_request(req)
        if req.url.path.endswith("/orders/batch") and state["lose"]:
            return httpx.Response(503, json={"error": {"code": "SERVICE_UNAVAILABLE", "message": "lost"}})
        return resp

    wc = TournamentClient(cfg.tournament, transport=httpx.MockTransport(handler), api_key="k", allow_writes=True,
                          sleep=lambda s: None)
    ex = LiveExecutor(cfg, store, wc, clock=clock)
    exd = sim.markets["166"].exchange_id

    def takes(n):
        return [Intent(strategy="election_night", market_id="166", exchange_id=exd, kind="take", side="bid",
                       price=0.01, qty=1, ttl_s=30, priority=PRIORITY_TAKE) for _ in range(n)]

    ex.execute(takes(15), {}, "l1")  # 15 orders reach the exchange; the response is lost
    state["lose"] = False
    clock.t += 5
    ex.execute(takes(15), {}, "l2")  # same minute: only 5 more may go out
    placed = [o for o in sim.orders.values() if o.owner == ME]
    assert len(placed) <= cfg.election_night.max_orders_per_min


def test_soak_feed_outage_shortcut_spares_website_orders(world):
    """An order with no record and no unknown placement of ours behind it (e.g. placed on the website)
    is not ours to take down: it blocks the tournament-wide shortcut."""
    from sigcup.tournament.models import OrderRequest

    cfg, store, sim, clock, tmp = world
    eng = live_engine(cfg, store, sim, clock)
    run(eng, clock, 5)
    web = eng.executor.client.place_order(OrderRequest(sim.markets["167"].exchange_id, "yes", "buy", 1, 0.02))
    clock.t += 31
    store.execute("UPDATE k_latest SET ts=?", (clock.t - cfg.fv.stale_after_s - 60,))
    run(eng, clock, 1)
    assert str(web.order_id) in {str(o.order_id) for o in mine_open(sim)}


# --- soak finding (seed 54: 10% faults, 20 s projection lag): an unknown-outcome side stays blocked until
#     a GET /orders ISSUED late enough to show the orphan has come back without it, not on wall-clock time
def test_soak_unknown_side_needs_a_late_enough_read(world):
    from sigcup.executor import record_intent

    cfg, store, sim, clock, tmp = world
    cfg.trading.live = True
    wc = TournamentClient(cfg.tournament, transport=sim.transport(), api_key="k", allow_writes=True, sleep=lambda s: None)
    ex = LiveExecutor(cfg, store, wc, clock=clock)
    it = Intent(strategy="maker", market_id="166", exchange_id="e1", kind="quote", side="bid", price=0.3, qty=5)
    it.ts = clock.t
    record_intent(store, it, "live")
    store.execute("UPDATE intents SET status='unknown' WHERE intent_id=?", (it.intent_id,))
    ex._block_side(it)
    t0 = clock.t
    clock.t += 100  # long past the grace on the wall clock...
    ex.last_orders_read = t0 + 5  # ...but the last read was issued 5 s after: projection lag could hide it
    assert ("e1", "bid") in ex._blocked_sides()
    ex.last_orders_read = t0 + cfg.trading.fresh_order_grace_s  # a read late enough to show it, without it
    assert ("e1", "bid") not in ex._blocked_sides()
    ex._block_side(it)
    store.execute("UPDATE intents SET status='adopted' WHERE intent_id=?", (it.intent_id,))
    assert ("e1", "bid") not in ex._blocked_sides()  # adoption unblocks at once


# --- R3 #2 caveat: an orphan NO order whose limit is reported YES-denominated is still adopted
def test_r3_orphan_adopted_under_either_no_price_convention(world):
    from sigcup.executor import adopt_orphans
    from sigcup.tournament.models import Order

    cfg, store, sim, clock, tmp = world
    it = Intent(strategy="maker", market_id="166", exchange_id="e1", kind="quote", side="ask", price=0.70, qty=5)
    it.ts = clock.t
    from sigcup.executor import record_intent

    record_intent(store, it, "live")
    store.execute("UPDATE intents SET status='unknown' WHERE intent_id=?", (it.intent_id,))
    o = Order.from_api({"id": 9001, "exchangeId": "e1", "side": "no", "action": "buy", "quantity": 5,
                        "priceLimit": 0.70, "status": "open"})  # YES-denominated reading of U13
    assert adopt_orphans(store, [o], clock.t) == 1
