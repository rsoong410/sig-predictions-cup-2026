"""Realtime book feed against a local fake Phoenix (Supabase Realtime) server."""

import asyncio
import json

import pytest

from sigcup.tournament.realtime import BookFeed, RealtimeClient, newer, topic_for, ws_url


def batch(rev, prev, books=(), trades=(), resync=False):
    d = {"delivery": {"revision": rev, "previousRevision": prev}, "books": list(books), "trades": list(trades),
         "bookDirty": [], "marketSettled": []}
    if resync:
        d["resyncRequired"] = True
    return d


def bk(ex, seq, bid=0.40, ask=0.45):
    return {"exchangeId": int(ex), "asOf": {"sequence": seq, "at": f"2026-10-01T16:00:{seq:02d}Z"},
            "nextExpiryAt": None, "bids": [{"price": bid, "quantity": 10}], "asks": [{"price": ask, "quantity": 7}]}


def test_shadow_sink_never_touches_the_trading_cache(tmp_path):
    """Validation runs (`realtime --shadow`) record pushed books in rt_shadow only (10-01 #6)."""
    from sigcup.cli import shadow_sink
    from sigcup.db import Store

    store = Store.open(tmp_path / "s.db")
    books = []
    f = BookFeed(shadow_sink(store), books.append)
    t = topic_for("T", "100")
    f.add_topic(t, "100")
    f.handle(t, batch(5, 4, [bk(500, 10)]))
    r = store.one("SELECT * FROM rt_shadow")
    assert r["exchange_id"] == "500" and r["as_of_seq"] == 10 and json.loads(r["bids"]) == [[0.4, 10.0]]
    assert store.one("SELECT COUNT(*) c FROM t_book_depth_latest")["c"] == 0


def test_ws_url():
    assert ws_url("https://abc.supabase.co", "anon") == "wss://abc.supabase.co/realtime/v1/websocket?apikey=anon&vsn=1.0.0"
    assert ws_url("http://127.0.0.1:9", "a").startswith("ws://127.0.0.1:9/realtime")


def test_version_compare():
    assert newer(None, (1, "a")) and newer((1, "a"), (2, "a")) and not newer((2, "a"), (1, "z"))
    assert newer((2, "a"), (2, "b")) and not newer((2, "b"), (2, "a")) and newer((None, None), (1, "x"))


def test_book_feed_versions_duplicates_and_gaps():
    books, resyncs = [], []
    f = BookFeed(books.append, resyncs.append)
    t = topic_for("T", "100")
    f.add_topic(t, "100")
    f.handle(t, batch(5, 4, [bk(500, 10)]))
    assert len(books) == 1 and books[0].best_bid == 0.40 and books[0].as_of_seq == 10 and books[0].market_id == "100"
    f.handle(t, batch(5, 4, [bk(500, 9, bid=0.1)]))  # duplicate revision, older book -> ignored
    assert len(books) == 1 and f.stats.duplicates == 1
    f.handle(t, batch(6, 5, [bk(500, 11, bid=0.41)]))
    assert books[-1].best_bid == 0.41 and not resyncs
    f.handle(t, batch(9, 8, [bk(500, 12)]))  # previousRevision 8 > last accepted 6 -> gap
    assert resyncs == ["100"] and f.stats.gaps == 1
    f.handle(t, batch(10, 9, resync=True))
    assert resyncs == ["100", "100"]
    f.handle(t, batch(11, 10, trades=[{"id": None, "sequence": None}]))  # unordered trade -> resync
    assert len(resyncs) == 3


def test_client_against_fake_server():
    websockets = pytest.importorskip("websockets")

    async def scenario():
        joined = []
        heartbeats = []

        async def server(ws):
            async for raw in ws:
                m = json.loads(raw)
                if m["event"] == "phx_join":
                    assert m["payload"]["config"]["private"] is True and m["payload"]["access_token"] == "jwt"
                    joined.append(m["topic"])
                    await ws.send(json.dumps({"topic": m["topic"], "event": "phx_reply", "ref": m["ref"],
                                              "payload": {"status": "ok", "response": {}}}))
                    if len(joined) == 2:
                        for b in (batch(1, 0, [bk(500, 1)]), batch(2, 1, [bk(500, 2, bid=0.42)])):
                            await ws.send(json.dumps({"topic": joined[0], "event": "broadcast", "ref": None,
                                                      "payload": {"type": "broadcast", "event": "market_batch",
                                                                  "payload": b}}))
                elif m["event"] == "heartbeat":
                    heartbeats.append(m)

        async with websockets.serve(server, "127.0.0.1", 0) as srv:
            port = srv.sockets[0].getsockname()[1]
            books, resyncs = [], []
            feed = BookFeed(books.append, resyncs.append)
            rc = RealtimeClient(lambda: {"token": "jwt", "supabaseUrl": f"http://127.0.0.1:{port}", "anonKey": "anon"},
                                "T", ["100", "101"], feed, heartbeat_s=0.2)
            task = asyncio.create_task(rc.run())
            for _ in range(50):
                await asyncio.sleep(0.05)
                if len(books) >= 2 and heartbeats:
                    break
            rc.stop.set()
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
            return joined, books, resyncs, heartbeats, feed

    joined, books, resyncs, heartbeats, feed = asyncio.run(scenario())
    assert joined == [topic_for("T", "100"), topic_for("T", "101")]
    assert [b.best_bid for b in books] == [0.40, 0.42]
    assert set(resyncs) == {"100", "101"}  # initial subscription requires an authoritative resync
    assert heartbeats and all(h["topic"] == "phoenix" for h in heartbeats)
    assert all(t.joined for t in feed.topics.values())


# ---------------------------------------------------------------- channel upkeep (10-02 review)
def _ok(m):
    return json.dumps({"topic": m["topic"], "event": "phx_reply", "ref": m["ref"], "payload": {"status": "ok", "response": {}}})


def _run_client(server, markets, until, mint=None, timeout=8.0):
    """Run a RealtimeClient against `server` (a websockets handler) until until(feed, conns) or the timeout.
    Returns (feed, resyncs, conns); conns[i] = the messages the server received on connection i."""
    websockets = pytest.importorskip("websockets")
    conns = []

    async def handler(ws):
        msgs = []
        conns.append(msgs)
        await server(ws, msgs)

    async def scenario():
        async with websockets.serve(handler, "127.0.0.1", 0) as srv:
            port = srv.sockets[0].getsockname()[1]
            url = f"http://127.0.0.1:{port}"
            resyncs = []
            feed = BookFeed(lambda b: None, resyncs.append)
            rc = RealtimeClient((lambda: mint(url)) if mint else (lambda: {"token": "jwt", "supabaseUrl": url, "anonKey": "a"}),
                                "T", markets, feed, heartbeat_s=0.2)
            task = asyncio.create_task(rc.run())
            deadline = asyncio.get_running_loop().time() + timeout
            while asyncio.get_running_loop().time() < deadline and not until(feed, conns):
                await asyncio.sleep(0.02)
            rc.stop.set()
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
            return feed, resyncs

    feed, resyncs = asyncio.run(scenario())
    return feed, resyncs, conns


def _joins(conns, topic):
    return [m for msgs in conns for m in msgs if m["event"] == "phx_join" and m["topic"] == topic]


def test_token_refresh_reaches_every_socket(monkeypatch):
    """10-02 VPS: the socket that minted the new token re-authorized only its own topics; the server closed the
    other sockets' channels at the old token's expiry (2 of 3 sockets torn down every 2 h 50 min)."""
    from sigcup.tournament import realtime as rt

    monkeypatch.setattr(rt, "CHANNELS_PER_SOCKET", 1)  # 2 markets -> 2 sockets
    monkeypatch.setattr(rt, "TOKEN_TTL_S", 3.0)
    monkeypatch.setattr(rt, "TOKEN_REFRESH_BEFORE_S", 2.5)  # the first token is due 0.5 s after its mint
    mints = []

    def mint(url):
        mints.append(1)
        if len(mints) == 2:
            rt.TOKEN_TTL_S = 3600.0  # (restored by monkeypatch) the refreshed token is not due again in the test
        return {"token": f"jwt{len(mints)}", "supabaseUrl": url, "anonKey": "a"}

    async def server(ws, msgs):
        async for raw in ws:
            m = json.loads(raw)
            msgs.append(m)
            if m["event"] == "phx_join":
                await ws.send(_ok(m))

    def refreshed(msgs):
        return [m for m in msgs if m["event"] == "access_token" and m["payload"]["access_token"] == "jwt2"]

    feed, resyncs, conns = _run_client(server, ["100", "101"], lambda f, c: len(c) == 2 and all(refreshed(x) for x in c),
                                       mint=mint)
    assert len(conns) == 2 and all(len(refreshed(msgs)) == 1 for msgs in conns)  # both sockets, once each
    assert len(mints) == 2  # one mint serves every socket
    assert feed.stats.reconnects == 0 and feed.stats.token_refreshes == 2
    assert all(t.joined for t in feed.topics.values())
    assert resyncs.count("100") >= 2 and resyncs.count("101") >= 2  # connect + token refresh


def test_failed_join_is_sent_again_on_the_same_socket(monkeypatch):
    """A join answered with an error used to stay dark until its socket happened to reconnect (10-01 night: 162 of
    237 joined while the platform was degraded)."""
    from sigcup.tournament import realtime as rt

    monkeypatch.setattr(rt, "REJOIN_BACKOFF_S", (0.05,))
    t101 = topic_for("T", "101")

    async def server(ws, msgs):
        async for raw in ws:
            m = json.loads(raw)
            msgs.append(m)
            if m["event"] == "phx_join":
                if m["topic"] == t101 and len(_joins([msgs], t101)) == 1:
                    # a stray reply with another ref must not mark it joined; then the real answer: an error
                    await ws.send(json.dumps({"topic": t101, "event": "phx_reply", "ref": "999",
                                              "payload": {"status": "ok", "response": {}}}))
                    await ws.send(json.dumps({"topic": t101, "event": "phx_reply", "ref": m["ref"],
                                              "payload": {"status": "error", "response": {"reason": "Node request timeout"}}}))
                else:
                    await ws.send(_ok(m))

    feed, resyncs, conns = _run_client(server, ["100", "101"],
                                       lambda f, c: len(f.topics) == 2 and all(t.joined for t in f.topics.values()))
    assert len(conns) == 1 and feed.stats.reconnects == 0  # the socket stayed up
    assert len(_joins(conns, t101)) == 2 and len(_joins(conns, topic_for("T", "100"))) == 1
    assert all(t.joined for t in feed.topics.values())
    assert feed.stats.join_failures == 1 and feed.stats.rejoins == 1
    assert any("Node request timeout" in e for e in feed.stats.errors)
    assert resyncs.count("101") == 2  # at connect, and again once it is back


def test_channel_closed_by_server_rejoins_that_topic_only(monkeypatch):
    """phx_close on one topic used to tear down the socket with all its 90 channels."""
    from sigcup.tournament import realtime as rt

    monkeypatch.setattr(rt, "REJOIN_BACKOFF_S", (0.05,))
    t100, t101 = topic_for("T", "100"), topic_for("T", "101")

    async def server(ws, msgs):
        refs = {}
        async for raw in ws:
            m = json.loads(raw)
            msgs.append(m)
            if m["event"] == "phx_join":
                first = m["topic"] not in refs
                refs.setdefault(m["topic"], m["ref"])
                await ws.send(_ok(m))
                if m["topic"] == t101:  # both joined: the server ends channel 100 (ref = its join ref, as Phoenix does)
                    await ws.send(json.dumps({"topic": t100, "event": "phx_close", "ref": refs[t100], "payload": {}}))
                elif m["topic"] == t100 and not first:
                    # re-joined; a late close of the superseded join must not end the live one, then data
                    await ws.send(json.dumps({"topic": t100, "event": "phx_close", "ref": refs[t100], "payload": {}}))
                    await ws.send(json.dumps({"topic": t100, "event": "broadcast", "ref": None,
                                              "payload": {"type": "broadcast", "event": "market_batch",
                                                          "payload": batch(1, 0, [bk(500, 1)])}}))

    feed, resyncs, conns = _run_client(server, ["100", "101"], lambda f, c: f.stats.batches >= 1)
    assert len(conns) == 1 and feed.stats.reconnects == 0
    assert len(_joins(conns, t100)) == 2 and len(_joins(conns, t101)) == 1
    assert all(t.joined for t in feed.topics.values()) and feed.stats.join_failures == 1 and feed.stats.batches == 1


def test_joins_are_paced_and_a_lost_join_is_sent_again(monkeypatch):
    """The server answers joins one at a time (~4-6 s each on 10-02): at most JOIN_WINDOW go out at once, and a join
    that is never answered is sent again once the socket's joins stall."""
    from sigcup.tournament import realtime as rt

    monkeypatch.setattr(rt, "JOIN_WINDOW", 2)
    monkeypatch.setattr(rt, "JOIN_STALL_S", 0.3)
    monkeypatch.setattr(rt, "REJOIN_BACKOFF_S", (0.05,))
    t103 = topic_for("T", "103")
    worst = [0]

    async def server(ws, msgs):
        state = {"received": 0, "replied": 0, "dropped": 0}
        queue: asyncio.Queue = asyncio.Queue()

        async def answer():
            while True:
                m = await queue.get()
                await asyncio.sleep(0.03)  # one join at a time
                if m["topic"] == t103 and len(_joins([msgs], t103)) == 1:
                    state["dropped"] += 1  # lost: never answered
                    continue
                state["replied"] += 1
                await ws.send(_ok(m))

        worker = asyncio.create_task(answer())
        try:
            async for raw in ws:
                m = json.loads(raw)
                msgs.append(m)
                if m["event"] == "phx_join":
                    state["received"] += 1
                    worst[0] = max(worst[0], state["received"] - state["replied"] - state["dropped"])
                    await queue.put(m)
        finally:
            worker.cancel()

    markets = ["100", "101", "102", "103", "104"]
    feed, resyncs, conns = _run_client(server, markets,
                                       lambda f, c: len(f.topics) == 5 and all(t.joined for t in f.topics.values()))
    assert all(t.joined for t in feed.topics.values()) and len(conns) == 1
    assert worst[0] <= 2  # paced
    assert len(_joins(conns, t103)) == 2 and feed.stats.join_failures == 1
    assert any("no reply" in e for e in feed.stats.errors)


def test_failed_token_refresh_keeps_the_socket(monkeypatch):
    """A refresh that fails (the API was degraded on 10-01 night) is retried; the socket and its channels stay up."""
    from sigcup.tournament import realtime as rt

    monkeypatch.setattr(rt, "TOKEN_TTL_S", 3.0)
    monkeypatch.setattr(rt, "TOKEN_REFRESH_BEFORE_S", 2.5)
    monkeypatch.setattr(rt, "TOKEN_RETRY_S", 0.1)
    mints = []

    def mint(url):
        mints.append(1)
        if len(mints) == 2:
            raise RuntimeError("503 SERVICE_UNAVAILABLE")
        if len(mints) == 3:
            rt.TOKEN_TTL_S = 3600.0
        return {"token": f"jwt{len(mints)}", "supabaseUrl": url, "anonKey": "a"}

    async def server(ws, msgs):
        async for raw in ws:
            m = json.loads(raw)
            msgs.append(m)
            if m["event"] == "phx_join":
                await ws.send(_ok(m))

    def got(c):
        return [m for msgs in c for m in msgs if m["event"] == "access_token" and m["payload"]["access_token"] == "jwt3"]

    feed, resyncs, conns = _run_client(server, ["100"], lambda f, c: bool(got(c)), mint=mint)
    assert got(conns) and len(conns) == 1 and feed.stats.reconnects == 0
    assert len(mints) == 3 and any("token refresh failed" in e for e in feed.stats.errors)
    assert all(t.joined for t in feed.topics.values())


def test_frames_we_do_not_act_on_are_counted():
    """10-02 03:30-09:24 CT every channel stayed joined and silent: count (and log once) frames the client drops, so a
    renamed event shows up in the heartbeat instead of looking like a stopped publisher."""
    t100 = topic_for("T", "100")

    async def server(ws, msgs):
        async for raw in ws:
            m = json.loads(raw)
            msgs.append(m)
            if m["event"] == "phx_join":
                await ws.send(_ok(m))
                for ev, inner in (("system", {"status": "ok", "message": "hello"}),
                                  ("broadcast", {"type": "broadcast", "event": "market_batch_v2", "payload": {}}),
                                  ("broadcast", {"type": "broadcast", "event": "market_batch_v2", "payload": {}}),
                                  ("broadcast", {"type": "broadcast", "event": "market_batch",
                                                 "payload": batch(1, 0, [bk(500, 1)])})):
                    await ws.send(json.dumps({"topic": t100, "event": ev, "ref": None, "payload": inner}))

    feed, resyncs, conns = _run_client(server, ["100"], lambda f, c: f.stats.batches >= 1)
    assert feed.stats.batches == 1 and feed.stats.books_applied == 1
    assert feed.stats.unknown_events == {"system": 1, "broadcast/market_batch_v2": 2}


def test_tape_sink_stores_pushed_trades(tmp_path):
    from sigcup.cli import tape_sink
    from sigcup.db import Store

    store = Store.open(str(tmp_path / "t.db"), process="realtime")
    sink = tape_sink(store)
    sink("387", [{"id": 11, "sequence": 5, "exchangeId": "1076", "price": 0.08, "size": 88527, "side": "sell",
                  "createdAt": "2026-10-01T17:52:23.000Z"},
                 {"id": 12, "sequence": 6, "exchangeId": "1076", "price": 0.07, "quantity": -100, "takerSide": "sell"},
                 {"id": 13, "exchangeId": "1076"}])  # no price: skipped
    sink("387", [{"id": 11, "sequence": 5, "exchangeId": "1076", "price": 0.08, "size": 88527}])  # duplicate
    rows = store.query("SELECT trade_id, price, size, side, market_id FROM t_trades ORDER BY trade_id")
    assert [(r["trade_id"], r["price"], r["size"], r["side"], r["market_id"]) for r in rows] == [
        ("11", 0.08, 88527, "sell", "387"), ("12", 0.07, 100, "sell", "387")]
    assert store.one("SELECT COUNT(*) c FROM events_log WHERE msg='realtime trade sample'")["c"] == 1


def test_tournament_channel_feeds_each_market_and_falls_back_when_quiet():
    """10-04: one channel (realtime:tournament:T:markets) - each markets_batch entry goes through its market's own state
    (books, revisions, gaps); a book_dirty hint resyncs its market; quiet for stale_s -> back on the per-market channels."""
    websockets = pytest.importorskip("websockets")
    from sigcup.tournament.realtime import tournament_topic

    async def scenario():
        joined = []

        async def server(ws):
            async for raw in ws:
                m = json.loads(raw)
                if m["event"] == "phx_join":
                    joined.append(m["topic"])
                    await ws.send(_ok(m))
                    if m["topic"] == tournament_topic("T"):
                        mb = {"markets": [{"marketId": "100", "batch": batch(1, 0, [bk(500, 1)])},
                                          {"marketId": "101", "batch": batch(7, 6, [bk(501, 3, bid=0.30)])}]}
                        await ws.send(json.dumps({"topic": m["topic"], "event": "broadcast", "ref": None,
                                                  "payload": {"type": "broadcast", "event": "markets_batch", "payload": mb}}))
                        mb2 = {"markets": [{"marketId": "100", "batch": batch(3, 2, [bk(500, 2, bid=0.41)])}]}  # gap: 2 > 1
                        await ws.send(json.dumps({"topic": m["topic"], "event": "broadcast", "ref": None,
                                                  "payload": {"type": "broadcast", "event": "markets_batch", "payload": mb2}}))
                        await ws.send(json.dumps({"topic": m["topic"], "event": "broadcast", "ref": None,
                                                  "payload": {"type": "broadcast", "event": "book_dirty",
                                                              "payload": {"exchangeId": 501}}}))

        async with websockets.serve(server, "127.0.0.1", 0) as srv:
            port = srv.sockets[0].getsockname()[1]
            books, resyncs = [], []
            feed = BookFeed(books.append, resyncs.append)
            rc = RealtimeClient(lambda: {"token": "jwt", "supabaseUrl": f"http://127.0.0.1:{port}", "anonKey": "anon"},
                                "T", ["100", "101"], feed, heartbeat_s=0.2, tournament_channel=True,
                                ex_to_market={"501": "101"}, stale_s=1.0)
            task = asyncio.create_task(rc.run())
            for _ in range(200):
                await asyncio.sleep(0.05)
                if feed.stats.fallbacks and len(joined) >= 3:
                    break
            rc.stop.set()
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
            return joined, books, resyncs, feed

    joined, books, resyncs, feed = asyncio.run(scenario())
    assert joined[0] == tournament_topic("T")
    assert sorted((b.market_id, b.best_bid) for b in books)[:3] == [("100", 0.40), ("100", 0.41), ("101", 0.30)]
    assert resyncs.count("100") >= 2 and resyncs.count("101") >= 2  # at connect; then the gap (100) and the hint (101)
    assert feed.stats.gaps >= 1  # (market 100: revision 3 after 1 - a gap, through its own state)
    # quiet for stale_s: back on the per-market channels
    assert feed.stats.fallbacks == 1 and {topic_for("T", "100"), topic_for("T", "101")} <= set(joined[1:])


def test_gap_wait_holds_a_revision_gap_for_the_missing_batch():
    """10-04 morning item 5: on a revision gap the feed holds up to gap_wait_s for the missing batch; when it comes (out of
    order) nothing is refetched; when it does not, the market is resynced once."""
    now = [100.0]
    resyncs: list[str] = []
    feed = BookFeed(lambda b: None, resyncs.append, gap_wait_s=1.0, clock=lambda: now[0])
    feed.add_topic("t", "m1")

    def batch(rev, prev, **kw):
        return {"delivery": {"revision": rev, "previousRevision": prev}, "books": [], "trades": [], **kw}

    feed.handle("t", batch(10, 9))
    feed.handle("t", batch(12, 11))          # 11 has not come: a gap, held
    assert not resyncs and feed.stats.gap_waits == 1 and feed.topics["t"].last_revision == 10
    now[0] += 0.4
    feed.handle("t", batch(13, 12))          # more behind the gap: still one wait
    assert feed.stats.gap_waits == 1 and not resyncs
    feed.handle("t", batch(11, 10))          # the missing batch, 0.4 s late: the chain closes to 13, no resync
    assert not resyncs and feed.stats.gap_filled == 1 and feed.topics["t"].last_revision == 13
    assert not feed.topics["t"].held and feed.stats.gaps == 0
    feed.handle("t", batch(12, 11))          # a late copy: a duplicate
    assert feed.stats.duplicates == 1 and not resyncs
    feed.handle("t", batch(15, 14))          # 14 never comes
    now[0] += 0.9
    feed.tick()
    assert not resyncs                       # 0.9 s: still inside the wait
    now[0] += 0.2
    feed.tick()
    assert resyncs == ["m1"] and feed.stats.gaps == 1 and feed.topics["t"].last_revision == 15
    feed.handle("t", batch(14, 13))          # it comes after the resync: a duplicate, no second resync
    assert resyncs == ["m1"] and feed.stats.duplicates == 2
    feed.handle("t", batch(16, 15))          # in order again
    assert resyncs == ["m1"] and feed.topics["t"].last_revision == 16
    # resyncRequired and a trade without a sequence still resync at once; a server resync clears an open gap
    feed.handle("t", batch(18, 17))
    feed.handle("t", batch(19, 18, resyncRequired=True))
    assert resyncs == ["m1", "m1"] and not feed.topics["t"].held and feed.topics["t"].last_revision == 19
    now[0] += 5.0
    feed.tick()
    assert resyncs == ["m1", "m1"]
    feed.handle("t", {"delivery": {"revision": 20, "previousRevision": 19}, "books": [], "trades": [{"id": "x", "sequence": None}]})
    assert resyncs == ["m1", "m1", "m1"]
    # without the wait (0): a gap resyncs at once, as before
    r2: list[str] = []
    f2 = BookFeed(lambda b: None, r2.append)
    f2.add_topic("t", "m1")
    f2.handle("t", batch(10, 9))
    f2.handle("t", batch(12, 11))
    assert r2 == ["m1"] and f2.stats.gaps == 1 and f2.stats.gap_waits == 0
