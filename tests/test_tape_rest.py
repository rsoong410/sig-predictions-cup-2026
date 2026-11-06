"""10-02 add-on item 4: the REST tape while the realtime feed is paused (tools/tape_rest.py)."""

import json
import sys
from pathlib import Path

from sigcup.db import Store

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import tape_rest  # noqa: E402

T0 = 1_801_000_000.0  # the feed's last print: the pause starts here


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


class FakeLimiter:
    def __init__(self):
        self.held = False

    def override(self, name):
        return (50.0, T0 + 9e9) if self.held else None


class FakeClient:
    tournament_id = "T1"
    slug = "cup"

    class _B:
        name = "tsm:abc:reads"

    _key_read_bucket = _B()

    def __init__(self):
        self.limiter = FakeLimiter()
        self.calls = []

    def iso_m(self, t):
        return tape_rest.iso(t).replace(".000000Z", ".000Z")

    def _request(self, method, path, params=None):
        self.calls.append((path, dict(params or {})))
        if path == "/tournaments/cup":
            return {"memberCount": 812, "marketCount": 237, "myBalance": 1.0, "status": "active", "name": "Cup"}
        if path == "/exchanges/A/price-history":
            return {"candles": [{"time": self.iso_m(T0 + 120), "open": 0.4, "high": 0.5, "low": 0.4, "close": 0.45,
                                 "vwap": 0.47, "volume": 8000, "tradeCount": 9},
                                {"time": self.iso_m(T0 + 300), "open": 0.45, "high": 0.45, "low": 0.45, "close": 0.45,
                                 "vwap": 0.45, "volume": 100, "tradeCount": 1}]}
        if path == "/exchanges/B/price-history":
            return {"candles": [{"time": self.iso_m(T0 + 60), "open": 0.2, "high": 0.2, "low": 0.2, "close": 0.2,
                                 "vwap": 0.2, "volume": 300, "tradeCount": 2}]}
        if path == "/exchanges/A/trades":
            if not params.get("cursor"):
                return {"data": [{"id": "10", "createdAt": self.iso_m(T0 + 121), "price": 0.41, "size": 5000, "side": "YES"},
                                 {"id": "11", "createdAt": self.iso_m(T0 + 122), "price": 0.48, "size": 3000, "side": "YES"}],
                        "pagination": {"hasMore": True, "nextCursor": "c2"}}
            return {"data": [{"id": "12", "createdAt": self.iso_m(T0 + 300), "price": 0.45, "size": 100, "side": "NO"}],
                    "pagination": {"hasMore": False, "nextCursor": None}}
        raise AssertionError(path)


def world(tmp_path, *, feed_age=9_999.0, reads=0):
    store = Store.open(str(tmp_path / "t.db"), process="tape")
    store.conn.executescript(tape_rest.SCHEMA)
    for mid, ex in (("mA", "A"), ("mB", "B")):
        store.execute("INSERT INTO t_markets(market_id, exchange_id, title, status) VALUES(?, ?, 'x', 'open')", (mid, ex))
    store.execute("INSERT INTO t_trades VALUES('A', '9', ?, 0.40, 100, NULL, 'mA')", (T0,))  # the feed's last print
    store.execute("INSERT INTO t_trades VALUES('B', '7', ?, 0.30, 100, 'YES', 'mB')", (T0 + 500,))  # a REST row
    store.heartbeat("quiet", {"batch_age_s": feed_age}, process="realtime")
    clock = Clock(T0 + 900)
    store.execute("UPDATE heartbeats SET ts=? WHERE process='realtime'", (clock(),))  # on the test clock
    box = {"reads": reads}
    tape = tape_rest.Tape(store, FakeClient(), "unused", cycle_s=600.0, clock=clock, sleep=clock.sleep,
                          reads_60s=lambda now: box["reads"])
    return store, tape, clock, box


def test_candles_then_trades_of_the_swept_market_then_idle(tmp_path):
    store, tape, clock, _ = world(tmp_path)
    assert tape.step() == "candles A: ok"  # the stalest market first (memberCount read first)
    assert tape.st["start"] == T0  # the pause starts at the feed's last print, not at the REST row
    m = store.one("SELECT member_count, market_count, raw FROM t_members")
    assert m["member_count"] == 812 and "myBalance" not in m["raw"]
    assert tape.step() == "trades A (1 sweep minutes): ok"  # 8,000 shares in a minute: a sweep minute
    rows = store.query("SELECT trade_id, side, market_id FROM t_trades WHERE exchange_id='A' ORDER BY trade_id")
    assert [(r["trade_id"], r["side"], r["market_id"]) for r in rows] == [("10", "YES", "mA"), ("11", "YES", "mA"),
                                                                          ("12", "NO", "mA"), ("9", None, "mA")]
    assert tape.step() == "candles B: ok"
    assert tape.step() == "nothing due"  # B never had a sweep minute: no trades read for it
    assert not [c for c in tape.client.calls if c[0] == "/exchanges/B/trades"]
    clock.t += 700  # a cycle later both are read again (the trades only for a new sweep minute)
    assert tape.step().startswith("candles")
    n = store.one("SELECT COUNT(*) c FROM t_trades")["c"]
    tape.trades("A", "mA", T0, clock())  # read again: the same ids are not printed twice
    assert store.one("SELECT COUNT(*) c FROM t_trades")["c"] == n


def test_reads_only_under_the_budget_and_fifty_after_a_429(tmp_path):
    store, tape, clock, box = world(tmp_path, reads=75)
    assert tape.budget() == 80
    assert tape.step() == "candles A: deferred" and tape.stats["reads"] == 0  # 75 >= 80 - 10: no read
    box["reads"] = 60
    assert tape.step() == "candles A: ok"
    tape.client.limiter.held = True  # any 429: every process held to 50/min for 10 min
    assert tape.budget() == 50
    clock.t += 700
    before = tape.stats["reads"]
    assert tape.step().endswith("deferred") and tape.stats["reads"] == before  # 60 >= 50 - 10


def test_the_pause_is_finished_once_the_feed_flows_again(tmp_path):
    store, tape, clock, _ = world(tmp_path)
    for _ in range(4):
        tape.step()
    store.heartbeat("ok", {"batch_age_s": 5.0}, process="realtime")
    store.execute("UPDATE heartbeats SET ts=? WHERE process='realtime'", (clock(),))
    assert tape.step() == "finished the pause"
    assert "start" not in tape.st and json.loads(store.one("SELECT value FROM kv WHERE key=?",
                                                           (tape_rest.STATE_KEY,))["value"]).get("start") is None
    assert tape.step() == "idle: the feed is flowing"
