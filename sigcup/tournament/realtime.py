"""Realtime order books over the platform's Supabase Realtime channels (OPTIONAL, opt-in).

    python -m sigcup realtime            # separate process; writes books into the shared cache

Why: REST depth for 237 books every few seconds does not fit 100 reads/min. The tournament
market channels push the *full, versioned* book of every exchange a 1-second batch touches,
and Realtime traffic does not count against the REST budget (MECHANICS §10).

Protocol (from the API reference, POST /realtime/token):
* POST /realtime/token -> {token, expiresAt, supabaseUrl, anonKey}; token lasts 3 h.
* WebSocket: wss://<supabase host>/realtime/v1/websocket?apikey=<anonKey>&vsn=1.0.0
  (Phoenix channels, JSON objects). Join "realtime:tournament:{tid}:market:{mid}" with
  config.private = true and the access token; heartbeat every 25 s; refresh the token
  before expiry by sending an "access_token" event to every joined topic.
* Inbound {"event":"broadcast","payload":{"event":"market_batch","payload":{...}}}:
  books[] = {exchangeId, asOf:{sequence,at}, nextExpiryAt, bids, asks}; apply a book only
  if its asOf is newer than the one held. delivery.revision/previousRevision detect gaps;
  resyncRequired or a gap -> REST resync of that market (budgeted).

STATUS: live since 10-01 (the `realtime` process and the sniper, 3 sockets each: 237 channels / 90).

Channel upkeep (10-02 review, measured on the VPS):
* ONE token for all sockets. The server closes every channel whose token expired, so a refresh must reach
  every socket's topics, not only the socket that minted it (before: the 2 other sockets were torn down
  at each old-token expiry, every 2 h 50 min, and their 180 markets re-joined and resynced).
* The server answers joins one at a time per socket (~4-6 s each on 10-02: a re-joined socket of 90
  needed 6-9 min), so joins are paced (JOIN_WINDOW in flight per socket) and every failed, closed or
  unanswered join is sent again with backoff on the same socket (before: a failed join stayed dark until
  that socket happened to reconnect; a phx_close on one topic tore down all 90).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable
from urllib.parse import urlencode, urlparse

from .models import Book, Level

log = logging.getLogger("sigcup.realtime")

HEARTBEAT_S = 25.0
CHANNELS_PER_SOCKET = 90  # stay under Supabase's default per-connection channel cap (100)
TOKEN_REFRESH_BEFORE_S = 600.0
TOKEN_TTL_S = 3 * 3600.0  # expiresAt - mint = 180 min on every mint (10-01/10-02 raw log)
TOKEN_RETRY_S = 30.0  # a failed refresh is tried again after this; the held token still has minutes left
JOIN_WINDOW = 5  # joins in flight per socket (the server answers them one at a time)
JOIN_STALL_S = 60.0  # joins in flight and no join reply on the socket for this long: send them again
REJOIN_BACKOFF_S = (2.0, 5.0, 10.0, 30.0, 60.0)  # after the 1st, 2nd, ... consecutive failure of a topic
MAX_ERRORS = 200  # RealtimeStats.errors keeps the newest ones


def ws_url(supabase_url: str, anon_key: str) -> str:
    u = urlparse(supabase_url)
    scheme = "wss" if u.scheme in ("https", "wss", "") else "ws"
    host = u.netloc or u.path
    return f"{scheme}://{host}/realtime/v1/websocket?" + urlencode({"apikey": anon_key, "vsn": "1.0.0"})


def topic_for(tournament_id: str, market_id: str) -> str:
    return f"realtime:tournament:{tournament_id}:market:{market_id}"


def tournament_topic(tournament_id: str) -> str:
    """10-04: the tournament's markets topic - markets_batch {markets: [{marketId, batch}]}, each batch exactly its market
    topic's market_batch (its own delivery revisions); book_dirty / market_settled hints arrive unbatched on it."""
    return f"realtime:tournament:{tournament_id}:markets"


TOURNAMENT_STALE_S = 600.0  # no market batch on the tournament channel for this long: back on the per-market channels


def book_from_push(b: dict[str, Any], market_id: str | None) -> Book:
    as_of = b.get("asOf") or {}
    bids = sorted((Level(float(x["price"]), float(x["quantity"])) for x in b.get("bids") or []), key=lambda lv: -lv.price)
    asks = sorted((Level(float(x["price"]), float(x["quantity"])) for x in b.get("asks") or []), key=lambda lv: lv.price)
    nxt = b.get("nextExpiryAt")
    return Book(str(b.get("exchangeId")), market_id, bids, asks, as_of.get("sequence"), as_of.get("at"), time.time(), "rt",
                None if nxt is None else str(nxt))


def newer(a: tuple[int | None, str | None] | None, b: tuple[int | None, str | None]) -> bool:
    """Is version b newer than a? Compare sequence, then at."""
    if a is None or a == (None, None):
        return True
    sa, ta = a
    sb, tb = b
    if sb is None:
        return False
    if sa is None or sb != sa:
        return sa is None or sb > sa
    return (tb or "") > (ta or "")


@dataclass
class TopicState:
    topic: str
    market_id: str
    last_revision: int | None = None
    joined: bool = False
    # channel upkeep on the current socket (RealtimeClient): ref of the join in flight or accepted (None: waiting
    # to be sent), when it was sent, consecutive failures, and the earliest time (monotonic) to send it again
    join_ref: str | None = None
    join_sent: float = 0.0
    failures: int = 0
    retry_at: float = 0.0
    old_refs: set[str] = field(default_factory=set)  # refs of this topic's superseded joins on this socket
    # 10-04 morning item 5, the gap wait (BookFeed.gap_wait_s > 0): last_revision is then the revision up to which the
    # deliveries are complete; held = the batches received past a gap (previousRevision -> revision); gap_since = when
    # the gap opened (0 = none)
    held: dict[int, int] = field(default_factory=dict)
    gap_since: float = 0.0


@dataclass
class RealtimeStats:
    batches: int = 0
    books_applied: int = 0
    duplicates: int = 0
    gaps: int = 0
    resyncs: int = 0
    reconnects: int = 0
    last_message_ts: float = 0.0  # last market batch
    last_rx_ts: float = 0.0  # last frame of any kind (Phoenix heartbeat replies too): the socket is alive
    errors: list[str] = field(default_factory=list)
    join_failures: int = 0  # joins answered with an error or never answered, channels closed by the server
    rejoins: int = 0  # joins sent again after such a failure (same socket)
    token_refreshes: int = 0
    # frames we do not act on, by kind ("system", "broadcast/<event>"): on 10-02 03:30-09:24 and from 11:0x CT
    # every channel stayed joined and silent; this tells a stopped publisher from a renamed event next time
    unknown_events: dict[str, int] = field(default_factory=dict)
    mode: str = "per-market"  # 10-04: "tournament" while the tournament's markets channel feeds the books
    fallbacks: int = 0  # times the tournament channel went quiet and the per-market channels took over
    gap_waits: int = 0  # 10-04 morning item 5: revision gaps held for the missing batch
    gap_filled: int = 0  # ... of them closed by the missing batch inside the wait (no resync)


class BookFeed:
    """Version-checked application of pushed books; transport-agnostic (unit-testable)."""

    def __init__(self, on_book: Callable[[Book], None], on_resync: Callable[[str], None], gap_wait_s: float = 0.0,
                 clock: Callable[[], float] = time.monotonic):
        self.on_book = on_book
        self.on_resync = on_resync
        self.versions: dict[str, tuple[int | None, str | None]] = {}
        self.topics: dict[str, TopicState] = {}
        self.stats = RealtimeStats()
        # 10-04 morning item 5: on a revision gap, hold up to gap_wait_s for the missing batch before the REST resync
        # (the tournament channel delivers some batches out of order). 0 = resync at once (the rule until now)
        self.gap_wait_s = gap_wait_s
        self._clock = clock
        self._gapped: set[str] = set()  # topics with an open gap

    def add_topic(self, topic: str, market_id: str) -> None:
        self.topics[topic] = TopicState(topic, market_id)
        self._gapped.discard(topic)

    def tick(self, now: float | None = None) -> None:
        """The gap wait's clock: a gap open for gap_wait_s without its missing batch becomes a REST resync of that market
        (the held batches' books were applied on arrival; the resync brings what the missing one carried)."""
        if not self._gapped:
            return
        now = self._clock() if now is None else now
        for topic in list(self._gapped):
            st = self.topics.get(topic)
            if st is None or not st.gap_since:
                self._gapped.discard(topic)
                continue
            if now - st.gap_since >= self.gap_wait_s:
                st.last_revision = max([st.last_revision or 0] + list(st.held.values()))
                st.held.clear()
                st.gap_since = 0.0
                self._gapped.discard(topic)
                self.stats.gaps += 1
                self.on_resync(st.market_id)

    def _chain(self, st: TopicState, rev: int | None, prev: int | None) -> bool:
        """The gap wait's bookkeeping for one delivery (revision, previousRevision). -> False for a duplicate."""
        if rev is None:
            return True
        if st.last_revision is None:
            st.last_revision = rev
            return True
        if rev <= st.last_revision or rev in st.held.values():
            return False
        if prev is None or prev <= st.last_revision:
            st.last_revision = rev
            moved = True
            while moved and st.held:  # the held batches this one links to
                moved = False
                for p, r in list(st.held.items()):
                    if p <= st.last_revision:
                        st.held.pop(p)
                        st.last_revision = max(st.last_revision, r)
                        moved = True
            if not st.held and st.gap_since:
                st.gap_since = 0.0
                self._gapped.discard(st.topic)
                self.stats.gap_filled += 1
        else:  # a gap: hold this batch's link and wait for the missing one
            st.held[prev] = rev
            if not st.gap_since:
                st.gap_since = self._clock()
                self._gapped.add(st.topic)
                self.stats.gap_waits += 1
        return True

    def handle(self, topic: str, batch: dict[str, Any]) -> None:
        st = self.topics.get(topic)
        if st is None:
            return
        self.stats.batches += 1
        self.stats.last_message_ts = time.time()
        # books apply even on duplicate revisions (versions never go backwards)
        for b in batch.get("books") or []:
            ver = ((b.get("asOf") or {}).get("sequence"), (b.get("asOf") or {}).get("at"))
            ex = str(b.get("exchangeId"))
            if newer(self.versions.get(ex), ver):
                self.versions[ex] = ver
                self.on_book(book_from_push(b, st.market_id))
                self.stats.books_applied += 1
        delivery = batch.get("delivery") or {}
        rev, prev = delivery.get("revision"), delivery.get("previousRevision")
        if batch.get("resyncRequired"):
            if rev is not None and (st.last_revision is None or rev > st.last_revision):
                st.last_revision = rev
            if st.held or st.gap_since:  # (the resync covers an open gap too)
                st.last_revision = max([st.last_revision or 0] + list(st.held.values()))
                st.held.clear()
                st.gap_since = 0.0
                self._gapped.discard(st.topic)
            self.stats.resyncs += 1
            self.on_resync(st.market_id)
            return
        if self.gap_wait_s > 0:  # 10-04 morning item 5: a gap waits up to gap_wait_s for its missing batch
            if not self._chain(st, rev, prev):
                self.stats.duplicates += 1
            elif any(t.get("sequence") is None for t in (batch.get("trades") or [])):
                self.stats.gaps += 1
                self.on_resync(st.market_id)
            self.tick()
            return
        if rev is not None and st.last_revision is not None and rev <= st.last_revision:
            self.stats.duplicates += 1
            return
        missed = st.last_revision is not None and prev is not None and prev > st.last_revision
        if rev is not None:
            st.last_revision = rev
        trades = batch.get("trades") or []
        if missed or any(t.get("sequence") is None for t in trades):
            self.stats.gaps += 1
            self.on_resync(st.market_id)


class RealtimeClient:
    """Phoenix-channel client: join topics, heartbeat, refresh token, feed BookFeed. Reconnects.

    One token serves every socket: whichever socket finds it due mints the next one (off the event loop, one
    mint at a time) and every socket then sends it to its own topics. Joins are paced and retried per topic
    (module docstring); only a socket error, or a close of a topic this socket doesn't hold, reconnects."""

    def __init__(
        self,
        mint_token: Callable[[], dict[str, Any]],
        tournament_id: str,
        market_ids: list[str],
        feed: BookFeed,
        *,
        connect: Callable[[str], Awaitable[Any]] | None = None,
        heartbeat_s: float = HEARTBEAT_S,
        tournament_channel: bool = False,
        ex_to_market: dict[str, str] | None = None,
        stale_s: float = TOURNAMENT_STALE_S,
    ):
        self.mint_token = mint_token
        self.tournament_id = tournament_id
        self.market_ids = list(market_ids)
        self.feed = feed
        self.heartbeat_s = heartbeat_s
        self._connect = connect
        self._ref = 0
        self.token: dict[str, Any] = {}
        self.token_gen = 0  # +1 per minted token; a socket whose topics hold an older one re-authorizes them
        self._token_lock = asyncio.Lock()
        self._token_retry_at = 0.0  # monotonic: no refresh attempt before this (after a failed one)
        self._refresh_task: asyncio.Task | None = None
        self.stop = asyncio.Event()
        # 10-04: one channel for every market (tournament:{tid}:markets) instead of one each; the per-market path stays
        # as the fallback (a quiet tournament channel for stale_s switches back, logged as a WARNING)
        self.tournament_channel = tournament_channel
        self.ex_to_market = dict(ex_to_market or {})
        self.stale_s = stale_s

    def _next_ref(self) -> str:
        self._ref += 1
        return str(self._ref)

    def _error(self, msg: str) -> None:
        errs = self.feed.stats.errors
        errs.append(f"{time.strftime('%H:%M:%S')} {msg}")
        if len(errs) > MAX_ERRORS:
            del errs[: len(errs) - MAX_ERRORS]

    def _unknown(self, kind: str, msg: dict[str, Any]) -> None:
        """Count a frame we do not act on; log the first one of each kind (WARNING -> events_log)."""
        n = self.feed.stats.unknown_events.get(kind, 0)
        self.feed.stats.unknown_events[kind] = n + 1
        if n == 0:
            log.warning("realtime: unhandled %s frame on %s (first of its kind): %s", kind, msg.get("topic"),
                        str(msg.get("payload"))[:300])

    async def _open(self, url: str):
        if self._connect is not None:
            return await self._connect(url)
        import websockets

        return await websockets.connect(url, max_size=8 * 1024 * 1024, ping_interval=None)

    def _token_due(self) -> bool:
        return not self.token or self.token.get("_exp", 0) - time.time() < TOKEN_REFRESH_BEFORE_S

    async def _refresh_token(self) -> None:
        """Mint a new token unless another socket just did. The mint is a blocking REST call (POST
        /realtime/token, 12-21 s on the degraded night of 10-01): it runs in a thread so the other sockets keep
        their heartbeats and pumps going."""
        async with self._token_lock:
            if not self._token_due():
                return
            tok = dict(await asyncio.to_thread(self.mint_token))
            tok["_exp"] = time.time() + TOKEN_TTL_S
            self.token = tok
            self.token_gen += 1
            self.feed.stats.token_refreshes += 1

    def _kick_refresh(self) -> None:
        """From a pump: refresh in the background, so no socket's pump waits on the mint."""
        if (self._refresh_task is None or self._refresh_task.done()) and time.monotonic() >= self._token_retry_at:
            self._refresh_task = asyncio.create_task(self._refresh_in_background())

    async def _refresh_in_background(self) -> None:
        try:
            await self._refresh_token()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # keep every socket: the held token is still valid for a while
            self._token_retry_at = time.monotonic() + TOKEN_RETRY_S
            self._error(f"token refresh failed: {type(e).__name__}: {e}")
            log.warning("realtime token refresh failed (%s); retrying in %.0fs", e, TOKEN_RETRY_S)

    async def _send_join(self, ws, st: TopicState) -> None:
        ref = self._next_ref()
        if st.join_ref is not None:
            st.old_refs.add(st.join_ref)
        st.joined, st.join_ref, st.join_sent = False, ref, time.monotonic()
        await ws.send(json.dumps({
            "topic": st.topic, "event": "phx_join", "ref": ref, "join_ref": ref,
            "payload": {"config": {"broadcast": {"ack": False, "self": False},
                                   "presence": {"key": "", "enabled": False},
                                   "postgres_changes": [], "private": True},
                        "access_token": self.token["token"]},
        }))

    def _join_failed(self, st: TopicState, why: str) -> None:
        """The topic is not joined (error reply, no reply, or closed by the server): send it again later."""
        if st.join_ref is not None:
            st.old_refs.add(st.join_ref)
        st.joined, st.join_ref = False, None
        st.failures += 1
        st.retry_at = time.monotonic() + REJOIN_BACKOFF_S[min(st.failures, len(REJOIN_BACKOFF_S)) - 1]
        self.feed.stats.join_failures += 1
        self._error(why)

    async def run_socket(self, market_ids: list[str], *, tournament: bool = False) -> None:
        backoff = 1.0
        while not self.stop.is_set():
            try:
                if self._token_due():
                    try:
                        await self._refresh_token()
                    except Exception:
                        if not self.token or self.token.get("_exp", 0) <= time.time():
                            raise
                        # the held token is still valid: connect with it, the pump retries the refresh
                url = ws_url(self.token["supabaseUrl"], self.token["anonKey"])
                ws = await self._open(url)
                try:
                    topics = []
                    if tournament:  # (10-04: one topic; the markets keep their own revision state, not joined)
                        topic = tournament_topic(self.tournament_id)
                        self.feed.add_topic(topic, "*")
                        topics.append(topic)
                        for mid in market_ids:
                            # fresh revision state on every (re)connect: the first batch is the new baseline (the
                            # resync below is the authoritative read); a kept state would see a gap in it
                            self.feed.add_topic(topic_for(self.tournament_id, mid), mid)
                    for mid in ([] if tournament else market_ids):
                        topic = topic_for(self.tournament_id, mid)
                        self.feed.add_topic(topic, mid)  # fresh state: not joined; _upkeep sends the join
                        topics.append(topic)
                    # every (re)connect requires an authoritative resync
                    for mid in market_ids:
                        self.feed.on_resync(mid)
                    backoff = 1.0
                    await self._pump(ws, topics)
                finally:
                    await ws.close()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # reconnect with backoff
                self._error(f"{type(e).__name__}: {e}")
                self.feed.stats.reconnects += 1
                log.warning("realtime socket error (%s); reconnecting in %.0fs", e, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)

    async def _upkeep(self, ws, topics: list[str], progress_at: float) -> float:
        """Send the joins that are due, at most JOIN_WINDOW in flight; give up on a stalled wave. Returns the
        time of the last join progress on this socket."""
        now = time.monotonic()
        inflight, due = [], []
        for t in topics:
            st = self.feed.topics.get(t)
            if st is None or st.joined:
                continue
            if st.join_ref is not None:
                inflight.append(st)
            elif now >= st.retry_at:
                due.append(st)
        if inflight and now - progress_at > JOIN_STALL_S:
            for st in inflight:  # not one join reply for a minute: these joins are lost, send them again
                self._join_failed(st, f"join {st.topic}: no reply in {JOIN_STALL_S:g}s")
            inflight = []
        if not inflight and due:
            progress_at = now  # a new wave: its first reply is due from now
        for st in due[: max(0, JOIN_WINDOW - len(inflight))]:
            if st.failures:
                self.feed.stats.rejoins += 1
            await self._send_join(ws, st)
        return progress_at

    async def _pump(self, ws, topics: list[str]) -> None:
        last_hb = time.monotonic()
        gen = self.token_gen  # the token this socket's joins carry
        mine = set(topics)
        progress_at = time.monotonic()
        while not self.stop.is_set():
            self.feed.tick()  # (10-04 morning item 5: gaps past their wait become resyncs)
            if time.monotonic() - last_hb >= self.heartbeat_s:
                await ws.send(json.dumps({"topic": "phoenix", "event": "heartbeat", "payload": {}, "ref": self._next_ref()}))
                last_hb = time.monotonic()
            if self._token_due():
                self._kick_refresh()
            if gen != self.token_gen:  # a newer token, minted by any socket: authorize THIS socket's topics
                gen = self.token_gen
                for t in topics:
                    st = self.feed.topics.get(t)
                    if st is not None and st.join_ref is not None:  # joined or join in flight
                        await ws.send(json.dumps({"topic": t, "event": "access_token",
                                                  "payload": {"access_token": self.token["token"]},
                                                  "ref": self._next_ref()}))
                for t in topics:
                    st = self.feed.topics.get(t)
                    if st is not None and st.market_id == "*":  # (the tournament channel: every market)
                        for mid in self.market_ids:
                            self.feed.on_resync(mid)
                    elif st is not None:
                        self.feed.on_resync(st.market_id)  # token refresh requires a resync
            progress_at = await self._upkeep(ws, topics, progress_at)
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=0.2 if self.feed._gapped else 1.0)
            except asyncio.TimeoutError:
                continue
            self.feed.stats.last_rx_ts = time.time()
            msg = json.loads(raw)
            ev = msg.get("event")
            topic = msg.get("topic")
            st = self.feed.topics.get(topic) if topic in mine else None
            if ev == "phx_reply":
                if st is not None:
                    progress_at = time.monotonic()  # the server is working through this socket's joins
                # only the reply to the topic's current join counts: replies to heartbeats, to access_token pushes
                # and to an earlier join of the topic say nothing about it
                if st is not None and st.join_ref is not None and not st.joined and msg.get("ref") == st.join_ref:
                    if (msg.get("payload") or {}).get("status") == "ok":
                        st.joined = True
                        if st.failures:  # back after a failure: what it missed meanwhile needs a refetch
                            self.feed.on_resync(st.market_id)
                        st.failures = 0
                    else:
                        self._join_failed(st, f"join {topic}: {msg.get('payload')}")
            elif ev == "broadcast":
                inner = msg.get("payload") or {}
                name = inner.get("event")
                if st is not None and st.market_id == "*" and name in ("markets_batch", "book_dirty", "market_settled"):
                    # 10-04, the tournament's markets channel: each market's batch through that market's own state
                    body = inner.get("payload") or {}
                    if name == "markets_batch":
                        for e in body.get("markets") or []:
                            mid = str(e.get("marketId"))
                            mt = topic_for(self.tournament_id, mid)
                            if mt not in self.feed.topics:
                                self.feed.add_topic(mt, mid)
                            self.feed.handle(mt, e.get("batch") or {})
                    else:  # a hint (unbatched): resync that market
                        mid = body.get("marketId") or self.ex_to_market.get(str(body.get("exchangeId")))
                        if mid is not None:
                            self.feed.on_resync(str(mid))
                        else:
                            self._unknown(f"hint-without-market/{name}", msg)
                elif name in ("market_batch", "book_dirty", "market_settled"):
                    body = inner.get("payload") or {}
                    if name != "market_batch":  # individual admin/settlement event: resync that market
                        if st:
                            self.feed.on_resync(st.market_id)
                    else:
                        self.feed.handle(topic, body)
                else:
                    self._unknown(f"broadcast/{name}", msg)
            elif ev in ("phx_error", "phx_close"):
                if st is None:
                    raise ConnectionError(f"{ev} on {topic}")
                if msg.get("ref") is not None and msg.get("ref") in st.old_refs:
                    continue  # ends a superseded join of this topic (e.g. one sent again), not the live one
                # the server ended this channel (expired token, channel error): rejoin it and keep the socket
                for mid in (self.market_ids if st.market_id == "*" else [st.market_id]):
                    self.feed.on_resync(mid)
                self._join_failed(st, f"{ev} on {topic}")
            else:
                self._unknown(str(ev), msg)  # e.g. Supabase "system" messages

    async def run(self) -> None:
        if self.tournament_channel and not self.stop.is_set():
            # 10-04: one socket, one channel; back on the per-market channels if it goes quiet for stale_s
            self.feed.stats.mode = "tournament"
            task = asyncio.create_task(self.run_socket(self.market_ids, tournament=True))
            started = time.time()
            try:
                while not self.stop.is_set() and not task.done():
                    await asyncio.sleep(5.0)
                    last = max(self.feed.stats.last_message_ts, started)
                    if time.time() - last > self.stale_s:
                        break
            finally:
                if not task.done():
                    task.cancel()
                    try:
                        await task
                    except (asyncio.CancelledError, Exception):  # noqa: BLE001
                        pass
            if self.stop.is_set():
                return
            self.feed.stats.fallbacks += 1
            self.feed.stats.mode = "per-market"
            log.warning("realtime: the tournament channel is quiet (no market batch for %.0f s) - back on the per-market "
                        "channels", self.stale_s)
            self.feed.topics.pop(tournament_topic(self.tournament_id), None)
        chunks = [self.market_ids[i : i + CHANNELS_PER_SOCKET] for i in range(0, len(self.market_ids), CHANNELS_PER_SOCKET)]
        try:
            await asyncio.gather(*(self.run_socket(c) for c in chunks))
        finally:
            if self._refresh_task is not None and not self._refresh_task.done():
                self._refresh_task.cancel()
