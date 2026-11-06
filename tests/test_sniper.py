"""Realtime sniper: pushed books -> taker -> one take inside the same callback; its guards; the engine hand-off.

The books come from the simulated exchange (the demo world other tests use) and reach the sniper through the
realtime client's own BookFeed, as the platform's market channels would push them."""

import asyncio
import json
from pathlib import Path

import pytest

from sigcup import cli
from sigcup.config import Config, ConfigError, validate
from sigcup.db import Store
from sigcup.demo import build_world
from sigcup.engine import Engine
from sigcup.executor import LiveExecutor, PaperExecutor
from sigcup.prices import ask_price, bid_price
from sigcup.sniper import Sniper, serve, with_fill
from sigcup.timeutil import iso_utc
from sigcup.tournament.client import TournamentClient
from sigcup.tournament.realtime import BookFeed, RealtimeClient, topic_for

T = 0.04  # the default taker threshold (4 pts)


class Clock:
    def __init__(self, t=1_801_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def make_world(path):
    path.mkdir(parents=True, exist_ok=True)
    clock = Clock()
    cfg = Config()
    cfg.general.db_path = str(path / "s.db")
    cfg.general.host_role = "vps"
    cfg.fv.mapping_file = str(path / "mapping.csv")
    cfg.fv.overrides_file = str(path / "ov.csv")
    cfg.risk.stop_file = str(path / "STOP")
    store = Store.open(cfg.general.db_path, process="sniper")
    sim, fair = build_world(store, path / "mapping.csv", clock=clock)
    client = TournamentClient(cfg.tournament, process="sniper", transport=sim.transport(), api_key="k",
                              sleep=lambda s: None)
    return cfg, store, sim, fair, clock, client


@pytest.fixture
def world(tmp_path):
    return make_world(tmp_path / "w")


class FakeStream:
    """The platform's market channels, played from the simulator: every push is the full, versioned book of the
    market's exchange (books are never deltas), fed through the realtime client's BookFeed."""

    def __init__(self, sim, sn):
        self.sim = sim
        self.feed = BookFeed(sn.on_book, sn.on_resync)
        sn.feed = self.feed
        self.rev: dict[str, int] = {}
        self.seq = 0

    def batch(self, market_id, *, gap=False, next_expiry=None):
        mk = self.sim.markets[market_id]
        bids, asks = self.sim.book_levels(mk.exchange_id, 50)
        rev = self.rev.get(market_id, 0) + (2 if gap else 1)  # gap: one revision never arrived
        self.rev[market_id] = rev
        self.seq += 1
        return {"delivery": {"revision": rev, "previousRevision": rev - 1},
                "books": [{"exchangeId": int(mk.exchange_id), "asOf": {"sequence": self.seq, "at": iso_utc(self.sim.clock())},
                           "nextExpiryAt": next_expiry, "bids": bids, "asks": asks}],
                "trades": [], "bookDirty": [], "marketSettled": []}

    def push(self, market_id, **kw):
        topic = topic_for(self.sim.tournament_id, market_id)
        if topic not in self.feed.topics:
            self.feed.add_topic(topic, market_id)
        self.feed.handle(topic, self.batch(market_id, **kw))


def make_sniper(cfg, store, client, clock, executor=None, submit=None):
    sn = Sniper(cfg, store, client, executor or PaperExecutor(cfg, store, clock=clock), clock=clock, submit=submit)
    sn.refresh_markets()
    sn.refresh_account()
    sn.refresh_fv()
    return sn


def calm_market(sn, sim, lo=0.3, hi=0.7, skip=(), high_conf=True):
    """(market, exchange, FV): a Kalshi FV in [lo, hi] (high confidence: plain t) and a book the taker leaves alone."""
    for m in sorted(sn.markets, key=lambda m: int(m.market_id)):
        f = sn.fvs.get(m.market_id)
        if m.market_id in skip or f is None or f.fv is None or f.source != "kalshi" or (high_conf and f.low_conf):
            continue
        if not lo <= f.fv <= hi:
            continue
        bids, asks = sim.book_levels(m.exchange_id, 50)
        if (asks and asks[0]["price"] <= f.fv - T + 1e-9) or (bids and bids[0]["price"] >= f.fv + T - 1e-9):
            continue
        return m.market_id, m.exchange_id, f.fv
    pytest.skip(f"no calm market with FV in [{lo}, {hi}] in the demo world")


def takes(store):
    return store.query("SELECT * FROM intents WHERE strategy='sniper' ORDER BY ts, rowid")


def writes(sim):
    return [c for c in sim.calls if c[0] != "GET"]


# ---------------------------------------------------------------- the core
def test_pushed_mispriced_level_is_taken_in_the_same_callback(world):
    cfg, store, sim, fair, clock, client = world
    sn = make_sniper(cfg, store, client, clock)
    stream = FakeStream(sim, sn)
    mid, ex, fv = calm_market(sn, sim)
    stream.push(mid)
    assert takes(store) == []  # a sane book: nothing to do
    px = bid_price(fv - 0.08)
    sim.seed_quote(ex, None, px, size=300, owner="student")  # a student offers 8 pts under FV
    stream.push(mid)  # ... and that one push is all it takes: no loop, no timer ran in between
    rows = takes(store)
    assert len(rows) == 1
    r = rows[0]
    assert (r["kind"], r["side"], r["mode"], r["status"]) == ("take", "bid", "paper", "paper_filled")
    assert r["price"] == pytest.approx(px) and r["qty"] == 300 and r["ttl_s"] == cfg.taker.ioc_ttl_s
    assert json.loads(r["sizing"])["trigger"] == "push" and json.loads(r["book"])["src"].startswith("rt")
    assert r["fv"] == pytest.approx(fv) and r["reason"].startswith("push: offers")
    fills = store.query("SELECT yes_qty, price FROM paper_fills WHERE strategy='sniper'")
    assert sum(f["yes_qty"] for f in fills) == 300 and all(f["price"] == pytest.approx(px) for f in fills)
    stream.push(mid)  # the same book again: the paper fill consumed that liquidity
    assert len(takes(store)) == 1
    assert writes(sim) == []


def test_cooldown_blocks_a_second_take_on_that_exchange(world):
    cfg, store, sim, fair, clock, client = world
    sn = make_sniper(cfg, store, client, clock)
    stream = FakeStream(sim, sn)
    mid, ex, fv = calm_market(sn, sim)
    other, ex2, fv2 = calm_market(sn, sim, skip=(mid,))
    sim.seed_quote(ex, None, bid_price(fv - 0.08), size=300, owner="student")
    stream.push(mid)
    assert len(takes(store)) == 1
    clock.t += 5
    sim.seed_quote(ex, None, bid_price(fv - 0.07), size=200, owner="student2")  # fresh mispriced liquidity, same book
    stream.push(mid)
    assert len(takes(store)) == 1 and sn.skipped["cooldown"] == 1  # positions not re-read since the take
    sim.seed_quote(ex2, None, bid_price(fv2 - 0.08), size=100, owner="student")
    stream.push(other)  # another exchange is not held back
    assert len(takes(store)) == 2
    clock.t += cfg.sniper.cooldown_s  # 25 s after the first take, still no positions read in between
    stream.push(mid)
    rows = [r for r in takes(store) if r["exchange_id"] == ex]
    assert len(rows) == 2 and rows[1]["qty"] == 200


def test_cooldown_counts_the_known_fill_in_the_position(world):
    """Freed by the clock before positions were re-read: the take's own fill is in the position it is sized on."""
    cfg, store, sim, fair, clock, client = world
    sn = make_sniper(cfg, store, client, clock)
    stream = FakeStream(sim, sn)
    mid, ex, fv = calm_market(sn, sim)
    px1, px2 = bid_price(fv - 0.10), bid_price(fv - 0.09)
    sim.seed_quote(ex, None, px1, size=2000, owner="student")
    stream.push(mid)
    assert takes(store)[0]["qty"] == 2000
    clock.t += cfg.sniper.cooldown_s + 1
    sim.seed_quote(ex, None, px2, size=50_000, owner="whale")
    stream.push(mid)
    second = takes(store)[1]
    # The 5% cap (5,000 of a 100,000 bankroll) already holds the first take's 2,000 shares: only the rest is room.
    assert sn.bankroll == pytest.approx(cfg.trading.starting_bankroll)
    assert json.loads(second["sizing"])["cap_qty"] == int((5_000 - 2000 * px1) / px2 + 1e-9)


def test_positions_reread_frees_the_exchange_before_the_cooldown(world):
    cfg, store, sim, fair, clock, client = world
    sn = make_sniper(cfg, store, client, clock)
    stream = FakeStream(sim, sn)
    mid, ex, fv = calm_market(sn, sim)
    sim.seed_quote(ex, None, bid_price(fv - 0.08), size=300, owner="student")
    stream.push(mid)
    clock.t += 3
    sn.refresh_account()  # a read issued after the take: the fill is in it, the position is no longer stale
    sim.seed_quote(ex, None, bid_price(fv - 0.07), size=200, owner="student2")
    stream.push(mid)
    assert len(takes(store)) == 2


def test_in_flight_take_blocks_that_exchange(world):
    """Live takes go out on a send thread: while one is in flight, pushes on that exchange send nothing more."""
    cfg, store, sim, fair, clock, client = world
    queued = []
    sn = make_sniper(cfg, store, client, clock, submit=queued.append)  # the send thread, held back
    stream = FakeStream(sim, sn)
    mid, ex, fv = calm_market(sn, sim)
    sim.seed_quote(ex, None, bid_price(fv - 0.08), size=300, owner="student")
    stream.push(mid)
    stream.push(mid)
    assert len(queued) == 1 and sn.skipped["in_flight"] == 1
    queued.pop()()  # the take completes
    assert len(takes(store)) == 1 and not sn._inflight
    sim.seed_quote(ex, None, bid_price(fv - 0.07), size=200, owner="student2")
    stream.push(mid)
    assert queued == [] and sn.skipped["cooldown"] == 1


def test_no_take_outside_the_fv_band(world):
    cfg, store, sim, fair, clock, client = world
    cfg.taker.min_fv, cfg.taker.max_fv = 0.10, 0.90
    sn = make_sniper(cfg, store, client, clock)
    stream = FakeStream(sim, sn)
    hi_mid, hi_ex, hi_fv = calm_market(sn, sim, lo=0.905, hi=0.985, high_conf=False)
    sim.seed_quote(hi_ex, None, bid_price(hi_fv - 0.10), size=300, owner="student")  # 10 pts under a 0.9x FV
    stream.push(hi_mid)
    lo_mid, lo_ex, lo_fv = calm_market(sn, sim, lo=0.015, hi=0.095, high_conf=False)
    sim.seed_quote(lo_ex, ask_price(lo_fv + 0.10), None, size=300, owner="student")  # 10 pts over a 0.0x FV
    stream.push(lo_mid)
    assert takes(store) == [] and sn.stats["would_take"] == 0
    mid, ex, fv = calm_market(sn, sim)  # the same mistake inside the band is taken
    sim.seed_quote(ex, None, bid_price(fv - 0.10), size=300, owner="student")
    stream.push(mid)
    assert [r["exchange_id"] for r in takes(store)] == [ex]


def test_paper_mode_never_calls_a_write_endpoint(world):
    cfg, store, sim, fair, clock, client = world
    sn = make_sniper(cfg, store, client, clock)
    stream = FakeStream(sim, sn)
    for _ in range(2):
        for mid in sorted(sim.markets, key=int):  # every book, the demo's six mispriced ones included
            stream.push(mid)
        clock.t += 30
        sn.refresh_account()
        sn.tick()
    assert takes(store), "the demo world's mispriced books should have been taken (in paper)"
    assert {r["mode"] for r in takes(store)} == {"paper"}
    assert writes(sim) == []  # not one POST/DELETE: no order, no cancel, not even a realtime token
    assert store.one("SELECT COUNT(*) c FROM t_orders")["c"] == 0


# ---------------------------------------------------------------- inputs other than the push
def _move_kalshi(store, ticker, by, clock):
    store.execute("UPDATE k_latest SET yes_bid=yes_bid+?, yes_ask=yes_ask+?, ts=? WHERE ticker=?", (by, by, clock(), ticker))


def test_kalshi_move_retakes_a_held_book_unless_its_market_needs_a_resync(world):
    cfg, store, sim, fair, clock, client = world
    sn = make_sniper(cfg, store, client, clock)
    stream = FakeStream(sim, sn)
    mid, ex, fv = calm_market(sn, sim, lo=0.3, hi=0.6)
    mid2, ex2, fv2 = calm_market(sn, sim, lo=0.3, hi=0.6, skip=(mid,))
    for m, e, f in ((mid, ex, fv), (mid2, ex2, fv2)):
        if sn.fvs[m].side_flip:
            pytest.skip("flipped mapping")
        sim.seed_quote(e, None, ask_price(f + 0.02), size=400, owner="student")  # fine at today's FV
        stream.push(m)
    stream.push(mid2, gap=True)  # a revision never arrived: that market's held book is no longer trusted
    assert takes(store) == [] and ex in sn.books and ex2 not in sn.books
    clock.t += cfg.sniper.fv_refresh_s
    for m in (mid, mid2):
        _move_kalshi(store, sn.fvs[m].kalshi_ticker, 0.10, clock)  # Kalshi up 10 pts; no book changed, no push
    sn.tick()  # the FV refresh re-checks every held book
    rows = takes(store)
    assert [r["exchange_id"] for r in rows] == [ex]
    assert json.loads(rows[0]["sizing"])["trigger"] == "fv" and rows[0]["side"] == "bid"


def test_expired_orders_make_a_held_book_unusable(world):
    """Order expiry pushes nothing: past the book's nextExpiryAt, a held book may show an order that is gone."""
    cfg, store, sim, fair, clock, client = world
    sn = make_sniper(cfg, store, client, clock)
    stream = FakeStream(sim, sn)
    mid, ex, fv = calm_market(sn, sim, lo=0.3, hi=0.6)
    if sn.fvs[mid].side_flip:
        pytest.skip("flipped mapping")
    sim.seed_quote(ex, None, ask_price(fv + 0.02), size=400, owner="student")
    stream.push(mid, next_expiry=iso_utc(clock() + 5))
    clock.t += cfg.sniper.fv_refresh_s
    _move_kalshi(store, sn.fvs[mid].kalshi_ticker, 0.10, clock)
    sn.tick()
    assert takes(store) == []


def test_depth_another_process_reads_over_rest_is_picked_up(world):
    """With the engine's taker off, a book the engine or observe just read over REST still reaches a taker."""
    cfg, store, sim, fair, clock, client = world
    sn = make_sniper(cfg, store, client, clock)
    mid, ex, fv = calm_market(sn, sim)
    sim.seed_quote(ex, None, bid_price(fv - 0.08), size=300, owner="student")
    clock.t += 1
    sn.eng.md.fetch_depth(mid)  # what observe / the engine do (it lands in the shared cache)
    clock.t += 1
    assert sn.scan_rest() == 1
    rows = takes(store)
    assert len(rows) == 1 and json.loads(rows[0]["sizing"])["trigger"] == "rest"
    assert sn.scan_rest() == 0  # each snapshot once


# ---------------------------------------------------------------- guards
def test_election_night_off_unless_enabled(world):
    cfg, store, sim, fair, clock, client = world
    sn = make_sniper(cfg, store, client, clock)
    stream = FakeStream(sim, sn)
    mid, ex, fv = calm_market(sn, sim)
    sim.seed_quote(ex, None, bid_price(fv - 0.08), size=300, owner="student")
    cfg.trading.mode = "election_night"
    stream.push(mid)
    assert takes(store) == [] and sn.skipped["election_night"] == 1
    cfg.sniper.election_night = True
    stream.push(mid)
    assert len(takes(store)) == 1


def test_election_night_seen_in_the_engine_heartbeat(world):
    """The engine was started with --election-night, the sniper without: it stands down rather than take with the
    wrong parameters next to the engine's sweeps."""
    cfg, store, sim, fair, clock, client = world
    sn = make_sniper(cfg, store, client, clock)
    stream = FakeStream(sim, sn)
    mid, ex, fv = calm_market(sn, sim)
    store.heartbeat("ok", {"trading_mode": "election_night", "engine_taker": True}, process="engine")
    sn.refresh_fv()
    sim.seed_quote(ex, None, bid_price(fv - 0.08), size=300, owner="student")
    stream.push(mid)
    assert takes(store) == [] and sn.skipped["election_night"] == 1


def test_stop_file_and_takes_per_minute(world):
    cfg, store, sim, fair, clock, client = world
    cfg.sniper.max_takes_per_min = 1
    sn = make_sniper(cfg, store, client, clock)
    stream = FakeStream(sim, sn)
    a, ex_a, fv_a = calm_market(sn, sim)
    b, ex_b, fv_b = calm_market(sn, sim, skip=(a,))
    sim.seed_quote(ex_a, None, bid_price(fv_a - 0.08), size=300, owner="student")
    sim.seed_quote(ex_b, None, bid_price(fv_b - 0.08), size=300, owner="student")
    stop = Path(cfg.risk.stop_file)
    stop.write_text("halt")
    stream.push(a)
    assert takes(store) == [] and sn.skipped["stop"] == 1
    stop.unlink()
    clock.t += 1
    stream.push(a)
    stream.push(b)
    assert len(takes(store)) == 1 and sn.skipped["max_takes_per_min"] == 1
    clock.t += 61
    sn.refresh_account()
    sn.refresh_fv()
    stream.push(b)
    assert len(takes(store)) == 2


def test_unknown_outcome_holds_the_exchange_until_positions_are_read(world):
    cfg, store, sim, fair, clock, client = world

    class LostResponse(PaperExecutor):
        def execute(self, intents, states, loop_id=""):
            out = super().execute(intents, states, loop_id)
            for it in intents:  # as if the response never came back
                store.execute("UPDATE intents SET status='unknown', result=NULL WHERE intent_id=?", (it.intent_id,))
            return out

    sn = make_sniper(cfg, store, client, clock, executor=LostResponse(cfg, store, clock=clock))
    stream = FakeStream(sim, sn)
    mid, ex, fv = calm_market(sn, sim)
    sim.seed_quote(ex, None, bid_price(fv - 0.08), size=300, owner="student")
    stream.push(mid)
    clock.t += 3 * cfg.sniper.cooldown_s  # well past the cooldown: an unknown outcome needs the read
    sn.refresh_fv()
    sim.seed_quote(ex, None, bid_price(fv - 0.07), size=200, owner="student2")
    stream.push(mid)
    assert len(takes(store)) == 1 and sn.skipped["cooldown"] == 1
    sn.refresh_account()
    stream.push(mid)
    assert len(takes(store)) == 2


def test_heartbeat_counts(world):
    cfg, store, sim, fair, clock, client = world
    sn = make_sniper(cfg, store, client, clock)
    stream = FakeStream(sim, sn)
    mid, ex, fv = calm_market(sn, sim)
    sim.seed_quote(ex, None, bid_price(fv - 0.08), size=300, owner="student")
    stream.push(mid)
    stream.push(mid)
    sn.heartbeat()
    hb = store.one("SELECT * FROM heartbeats WHERE process='sniper'")
    d = json.loads(hb["detail"])
    assert hb["status"] == "ok" and d["mode"] == "paper"
    assert d["books_seen"] == 2 and d["takes_sent"] == 1 and d["last_take"]["status"] == "paper_filled"
    assert d["last_error"] is None and d["feed"]["books"] == 2


def test_overlay_math():
    assert with_fill((0.0, None), 100, 0.40) == (100, pytest.approx(0.40))
    q, avg = with_fill((100.0, 0.40), 100, 0.50)
    assert q == 200 and avg == pytest.approx(0.45)
    q, avg = with_fill((-100.0, 0.70), -100, 0.20)  # NO at 0.70, then selling YES at 0.20 = NO at 0.80
    assert q == -200 and avg == pytest.approx(0.75)
    q, avg = with_fill((100.0, 0.40), -50, 0.60)  # half closed: the rest keeps its cost
    assert q == 50 and avg == pytest.approx(0.40)


# ---------------------------------------------------------------- live, against the simulator
def test_live_take_is_one_write_and_waits_for_the_engine_to_stop_taking(world):
    cfg, store, sim, fair, clock, client = world
    cfg.trading.live = cfg.sniper.live = True
    cfg.taker.engine_enabled = False
    wc = TournamentClient(cfg.tournament, process="sniper", transport=sim.transport(), api_key="k", allow_writes=True,
                          sleep=lambda s: None)
    store.heartbeat("ok", {"trading_mode": "normal", "engine_taker": True}, process="engine")  # not restarted yet
    sn = make_sniper(cfg, store, client, clock, executor=LiveExecutor(cfg, store, wc, clock=clock))
    stream = FakeStream(sim, sn)
    mid, ex, fv = calm_market(sn, sim)
    px = bid_price(fv - 0.08)
    sim.seed_quote(ex, None, px, size=300, owner="student")
    sn.eng.md.fetch_depth(mid)  # another process's REST snapshot of that book, in the shared cache
    stream.push(mid)
    assert takes(store) == [] and sn.skipped["engine_taking"] == 1 and writes(sim) == []
    store.heartbeat("ok", {"trading_mode": "normal", "engine_taker": False}, process="engine")  # restarted
    sn._read_engine()  # (the next FV refresh does this, and would re-check the held book at once)
    stream.push(mid)
    sent = writes(sim)
    assert [(c[0], c[1].rsplit("/", 2)[-2:]) for c in sent] == [("POST", ["orders", "batch"])]  # one write
    assert len(sent[0][2]["orders"]) == 1 and sent[0][2]["orders"][0]["price"] == pytest.approx(px)
    assert sim.positions[ex] == 300  # filled on arrival
    r = takes(store)[0]
    assert (r["mode"], r["status"]) == ("live", "sent")
    assert sn._force_positions and ex not in sn.books  # positions re-read next; that book waits for its next push
    assert store.one("SELECT ts FROM t_book_depth_latest WHERE exchange_id=?", (ex,))["ts"] == 0  # pre-trade snapshot
    sim.seed_quote(ex, None, bid_price(fv - 0.07), size=200, owner="student2")
    stream.push(mid)
    assert len(writes(sim)) == 1 and sn.skipped["cooldown"] == 1  # no positions read since the take
    sn.refresh_account()
    assert sn.acct.positions[ex][0] == 300 and not sn._takes


def _live_sniper(world, *, limiter=None, submit=None):
    cfg, store, sim, fair, clock, client = world
    cfg.trading.live = cfg.sniper.live = True
    cfg.taker.engine_enabled = False
    wc = TournamentClient(cfg.tournament, process="sniper", transport=sim.transport(), api_key="k", allow_writes=True,
                          limiter=limiter, sleep=lambda s: None)
    return make_sniper(cfg, store, client, clock, executor=LiveExecutor(cfg, store, wc, clock=clock), submit=submit), wc


def test_live_push_arriving_while_the_take_is_in_flight_is_kept(world):
    cfg, store, sim, fair, clock, client = world
    queued = []
    sn, _ = _live_sniper(world, submit=queued.append)  # the send thread, held back
    stream = FakeStream(sim, sn)
    mid, ex, fv = calm_market(sn, sim)
    sim.seed_quote(ex, None, bid_price(fv - 0.08), size=300, owner="student")
    stream.push(mid)
    clock.t += 1
    stream.push(mid)  # a newer book arrives while the take is in flight: in flight, so no second take
    newer_book = sn.books[ex].book
    queued.pop()()
    assert len(writes(sim)) == 1 and sn.books[ex].book is newer_book  # only the traded-on snapshot is dropped


def test_live_take_never_waits_long_for_a_write_token(world):
    """A take that would wait for the write share is deferred (not sent late against a moved book), then retried."""
    from sigcup.db import connect
    from sigcup.ratelimit import RateLimiter

    cfg, store, sim, fair, clock, client = world
    rl = RateLimiter(connect(cfg.general.db_path), clock=clock, sleep=lambda s: None)
    sn, wc = _live_sniper(world, limiter=rl)
    stream = FakeStream(sim, sn)
    mid, ex, fv = calm_market(sn, sim)
    sim.seed_quote(ex, None, bid_price(fv - 0.08), size=300, owner="student")
    rl.penalize(wc._proc_write_bucket.name, 3.0)  # the sniper's write share is empty for 3 s
    stream.push(mid)
    assert writes(sim) == [] and takes(store)[0]["status"] == "deferred" and sn.stats["takes_deferred"] == 1
    assert not sn._force_positions  # nothing went out: no position to re-read
    clock.t += 1
    stream.push(mid)
    assert sn.skipped["cooldown"] == 1  # a short backoff (5 s), not the full cooldown
    clock.t += 10  # the penalty is over and the 6/min share has refilled one token (one per 10 s)
    stream.push(mid)
    assert len(writes(sim)) == 1 and takes(store)[-1]["status"] == "sent"


def test_disabled_sniper_takes_nothing(world):
    cfg, store, sim, fair, clock, client = world
    cfg.sniper.enabled = False
    sn = make_sniper(cfg, store, client, clock)
    stream = FakeStream(sim, sn)
    mid, ex, fv = calm_market(sn, sim)
    sim.seed_quote(ex, None, bid_price(fv - 0.08), size=300, owner="student")
    stream.push(mid)
    assert takes(store) == [] and sn.skipped["disabled"] == 1
    sn.tick()
    assert store.one("SELECT status FROM heartbeats WHERE process='sniper'")["status"] == "disabled"


# ---------------------------------------------------------------- the engine hands taking over
def _engine_takes(path, *, engine_enabled, mode="normal"):
    cfg, store, sim, fair, clock, client = make_world(path)
    cfg.taker.engine_enabled = engine_enabled
    cfg.trading.mode = mode
    eng = Engine(cfg, store, client, PaperExecutor(cfg, store, clock=clock), clock=clock, depth_reads_per_loop=12)
    for _ in range(4):
        eng.step()
        clock.t += 10
    n = store.one("SELECT COUNT(*) c FROM intents WHERE strategy='taker'")["c"]
    rest = store.one("SELECT COUNT(*) c FROM intents WHERE strategy!='taker'")["c"]
    return n, rest, eng


def test_engine_enabled_false_stops_the_engines_taker(tmp_path):
    on, _, eng_on = _engine_takes(tmp_path / "on", engine_enabled=True)
    off, rest, eng_off = _engine_takes(tmp_path / "off", engine_enabled=False)
    assert on > 0 and off == 0
    assert eng_on.last_report["engine_taker"] is True and eng_off.last_report["engine_taker"] is False
    assert rest > 0  # everything else still runs (quotes, pairs, ...)


def test_election_night_engine_takes_unless_the_sniper_is_on_that_night(tmp_path):
    cfg = Config()
    cfg.taker.engine_enabled = False
    cfg.trading.mode = "election_night"
    store = Store.open(tmp_path / "e.db")
    eng = Engine(cfg, store, None, PaperExecutor(cfg, store))
    assert eng.engine_takes is True  # the sniper is off that night: nobody else would take
    cfg.sniper.election_night = True
    assert eng.engine_takes is False


# ---------------------------------------------------------------- config and CLI
def test_write_share_counts_once_the_sniper_can_go_live():
    c = Config()
    validate(c)  # defaults: engine 20 + tui 6; the paper sniper's 6 does not count
    c.sniper.live = True
    with pytest.raises(ConfigError, match="engine's to 14"):
        validate(c)
    c.tournament.ratelimit.writes_per_min["engine"] = 14
    warnings = validate(c)  # 14 + 6 + 6 = 26 <= 27 key-wide
    assert not any("key-wide" in w for w in warnings) and any("engine_enabled" in w for w in warnings)
    c.taker.engine_enabled = False
    assert not any("sniper" in w for w in validate(c))


def test_cli_live_needs_every_switch(tmp_path, monkeypatch):
    base = (f'[general]\nhost_role = "vps"\ndb_path = "{(tmp_path / "x.db").as_posix()}"\n'
            f'raw_db_path = "{(tmp_path / "r.db").as_posix()}"\n[tournament]\napi_key = "k"\n')
    shares = '[tournament.ratelimit]\nwrites_per_min = { engine = 14, tui = 6, sniper = 6 }\n'
    started = []
    monkeypatch.setattr("sigcup.sniper.run_sniper", lambda cfg, app, live: started.append(live))
    cases = [
        ("", "trading.live = false"),
        ("[trading]\nlive = true\n", "[sniper] live = false"),
        (shares + "[trading]\nlive = true\n[sniper]\nlive = true\n", "engine_enabled = true"),
    ]
    for extra, why in cases:
        p = tmp_path / "c.toml"
        p.write_text(base + extra, encoding="utf-8")
        with pytest.raises(SystemExit) as e:
            cli.main(["--config", str(p), "sniper", "--live"])
        assert why in str(e.value)
    p.write_text(base + shares + "[trading]\nlive = true\n[sniper]\nlive = true\n[taker]\nengine_enabled = false\n",
                 encoding="utf-8")
    cli.main(["--config", str(p), "sniper", "--live"])
    cli.main(["--config", str(p), "sniper"])  # no flag: paper, whatever the config says
    assert started == [True, False]


# ---------------------------------------------------------------- the process, end to end
def test_serve_takes_a_book_pushed_over_a_websocket(world):
    websockets = pytest.importorskip("websockets")
    cfg, store, sim, fair, clock, client = world
    sn = make_sniper(cfg, store, client, clock)
    mid, ex, fv = calm_market(sn, sim)
    sim.seed_quote(ex, None, bid_price(fv - 0.08), size=300, owner="student")
    stream = FakeStream(sim, sn)  # builds the payload; the books travel over the socket this time

    async def scenario():
        async def server(ws):
            async for raw in ws:
                m = json.loads(raw)
                if m["event"] == "phx_join":
                    await ws.send(json.dumps({"topic": m["topic"], "event": "phx_reply", "ref": m["ref"],
                                              "payload": {"status": "ok", "response": {}}}))
                    await ws.send(json.dumps({"topic": m["topic"], "event": "broadcast", "ref": None,
                                              "payload": {"type": "broadcast", "event": "market_batch",
                                                          "payload": stream.batch(mid)}}))

        async with websockets.serve(server, "127.0.0.1", 0) as srv:
            port = srv.sockets[0].getsockname()[1]
            sn.feed = BookFeed(sn.on_book, sn.on_resync)
            rt = RealtimeClient(lambda: {"token": "jwt", "supabaseUrl": f"http://127.0.0.1:{port}", "anonKey": "anon"},
                                sim.tournament_id, [mid], sn.feed, heartbeat_s=0.2)
            stop = asyncio.Event()
            task = asyncio.create_task(serve(sn, rt, stop=stop, tick_s=0.05))
            for _ in range(100):
                await asyncio.sleep(0.05)
                if takes(store):
                    break
            stop.set()
            await asyncio.wait_for(task, 10)

    asyncio.run(scenario())
    rows = takes(store)
    assert len(rows) == 1 and rows[0]["mode"] == "paper"
    assert store.one("SELECT COUNT(*) c FROM heartbeats WHERE process='sniper'")["c"] == 1  # the tick loop beat
    assert sn.heartbeat()["feed"]["books"] == 1 and sn.feed.stats.last_rx_ts > 0
    assert writes(sim) == []


def test_walls_get_cash_first_gate(world):
    """10-01 21:2x strategist decision: takes that add exposure only while free cash > 50% of bankroll at FV and
    every wall is funded (engine heartbeat), within the 25% sniper-inventory cap."""
    cfg, store, sim, fair, clock, client = world
    cfg.sniper.min_free_cash_pct, cfg.sniper.require_walls_full, cfg.sniper.max_inventory_pct = 50.0, True, 25.0
    sn = make_sniper(cfg, store, client, clock)
    stream = FakeStream(sim, sn)
    mid, ex, fv = calm_market(sn, sim)
    sim.seed_quote(ex, None, bid_price(fv - 0.08), size=300, owner="student")
    sn._read_engine = lambda: None  # the test sets the engine's heartbeat detail itself
    sn._engine = {}
    stream.push(mid)
    assert takes(store) == [] and sn.skipped["walls_not_full"] == 1  # no engine word on the walls: no take
    sn._engine = {"loop_id": "a", "walls_full": True, "sniper_inv_cost": 0.3 * sn.bankroll}
    stream.push(mid)
    assert takes(store) == [] and sn.skipped["inventory_cap"] == 1  # 30% > 25% of bankroll already
    sn._engine = {"loop_id": "b", "walls_full": True, "sniper_inv_cost": 0.0}
    cash = sn.acct.cash
    sn.acct.cash = 0.4 * sn.bankroll
    stream.push(mid)
    assert takes(store) == [] and sn.skipped["free_cash_gate"] == 1  # free cash 40% < 50%
    sn.acct.cash = cash
    stream.push(mid)
    assert len(takes(store)) == 1  # all three hold: it takes


def test_cash_gate_lets_a_closing_take_through(world):
    from sigcup.strategies.base import Intent

    cfg, store, sim, fair, clock, client = world
    cfg.sniper.min_free_cash_pct = 50.0
    sn = make_sniper(cfg, store, client, clock)
    sn.acct.cash = 0.0
    ms = type("MS", (), {"position": 500.0, "open_orders": []})()
    sell = Intent("sniper", "1", "100", kind="take", side="ask", price=0.6, qty=300)
    buy = Intent("sniper", "1", "100", kind="take", side="bid", price=0.6, qty=300)
    assert sn._cash_gate(sell, ms) is None  # sells YES we hold: frees cash
    assert sn._cash_gate(buy, ms) == "free_cash_gate"
    from sigcup.tournament.models import Order

    ms.open_orders = [Order("o1", "100", "yes", "sell", 400.0, 0.65, True)]  # an exit already offers 400 of the 500
    assert sn._cash_gate(sell, ms) == "a3_resting_sells"  # overnight A3: 400 resting > 500 - 300 held after it



def test_sniper_never_records_the_days_opening_bankroll(world):
    """Overnight B4: the day's opening reading comes from the engine's clean snapshot only; the sniper (cash and
    positions read apart) obeys the pause state and never creates or moves the day's row."""
    cfg, store, sim, fair, clock, client = world
    sn = make_sniper(cfg, store, client, clock)
    sn._update_risk(clock())
    assert store.query("SELECT * FROM daily") == []
    sn.risk.daily_status(100_000.0, clock(), sn.eng.mode)  # the engine's reading
    store.execute("UPDATE daily SET paused=1, pause_reason='daily loss test'")
    sn._update_risk(clock())
    assert sn.paused == "daily loss test"



def test_no_new_takes_until_further_notice(world):
    """Four-day orders item 6: no new takes; closing takes still go."""
    from sigcup.strategies.base import Intent

    cfg, store, sim, fair, clock, client = world
    cfg.sniper.allow_new_takes = False
    sn = make_sniper(cfg, store, client, clock)
    ms = type("MS", (), {"position": 500.0, "open_orders": []})()
    assert sn._cash_gate(Intent("sniper", "1", "100", kind="take", side="bid", price=0.6, qty=300), ms) == "no_new_takes"
    assert sn._cash_gate(Intent("sniper", "1", "100", kind="take", side="ask", price=0.6, qty=300), ms) is None
