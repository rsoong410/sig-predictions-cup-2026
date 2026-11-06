"""Fills feed outage (10-02 17:23 CT: GET /portfolio/fills froze, GET /orders stayed live): our fills rebuilt from our
own orders (own_fills) stand in for the feed in the edge breaker."""

from datetime import datetime, timezone

from sigcup.db import Store
from sigcup.engine import Engine
from sigcup.executor import LiveExecutor, yes_fill_price
from sigcup.strategies.base import Intent

from conftest import make_order

NOW = 1_801_000_000.0


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


class Client:
    tournament_id = "t"
    allow_writes = True
    allow_cancels = True

    def __init__(self, feed):
        self.feed = feed

    def fills(self, limit=100, max_pages=1):
        return list(self.feed)


def live_engine(cfg, tmp_path, feed=()):
    cfg.trading.live = True
    cfg.risk.stop_file = str(tmp_path / "STOP")
    store = Store.open(str(tmp_path / "f.db"), process="engine")
    c = Client(feed)
    eng = Engine(cfg, store, client=c, executor=LiveExecutor(cfg, store, c, clock=lambda: NOW), clock=lambda: NOW)
    return eng, store


def test_yes_fill_price_reads_either_side_of_the_book():
    assert yes_fill_price(0.095, True, 0.075) == 0.075  # a buy improved
    assert yes_fill_price(0.095, True, 0.905) == 0.095  # booked as a sale of NO at 0.905
    assert yes_fill_price(0.855, False, 0.145) == 0.855  # a sale of YES booked as a buy of NO
    assert yes_fill_price(0.855, False, 0.86) == 0.86
    assert yes_fill_price(0.5, False, 0.48) == 0.52
    assert yes_fill_price(0.855, False, 0.429) == 0.855  # a mix of both books: the limit
    assert yes_fill_price(0.4, True, None) == 0.4


def test_trade_on_arrival_is_recorded_from_the_result(cfg, tmp_path):
    eng, store = live_engine(cfg, tmp_path)
    it = Intent(strategy="taker:flow", market_id="1", exchange_id="840", kind="take", side="ask", price=0.855, qty=5699)
    eng.executor._remember_orders(it, {"orderId": 77, "open": True, "remainingQuantity": -2556, "quantityTraded": 3143,
                                       "totalCost": 428.785, "fillPrice": 0.145})
    r = store.one("SELECT * FROM own_fills")
    assert r["fill_id"] == "rc:77:arrival" and r["side"] == "sell" and r["qty"] == 3143
    assert abs(r["price"] - (1 - 428.785 / 3143)) < 1e-6  # 0.8636 a YES share


def test_resting_fills_need_the_position_to_move(cfg, tmp_path):
    """Shrunk -> the difference; vanished without our cancel, before expiry -> in full; each confirmed only when the
    position moved its way by half its size or more; our cancels and expiries are no fills."""
    eng, store = live_engine(cfg, tmp_path)
    prev = [make_order("A", "bid", 0.40, 1000, ex="857"), make_order("B", "ask", 0.60, 500, ex="858"),
            make_order("C", "bid", 0.30, 1000, ex="859"), make_order("D", "bid", 0.20, 800, ex="860"),
            make_order("E", "ask", 0.70, 900, ex="861")]
    prev[3].expiration = iso(NOW - 5)
    store.execute("INSERT INTO t_orders(order_id, exchange_id, side, action, price, quantity, open) "
                  "VALUES('C','859','yes','buy',0.30,1000,0)")  # our cancel
    cur = [make_order("A", "bid", 0.40, 600, ex="857")]
    eng._pos_after_orders = ({}, NOW - 30)
    assert eng._own_maker_fills(prev, {}, {}, cur, NOW) == 3  # A (400), B (500), E (900) are candidates
    eng._live_positions = {"857": (400.0, 0.4), "858": (-500.0, 0.4)}  # E's market did not move: no fill
    assert eng._confirm_own_fills() == 2
    rows = {r["fill_id"]: r for r in store.query("SELECT * FROM own_fills")}
    assert set(rows) == {"rc:A:600", "rc:B:0"}
    assert rows["rc:A:600"]["side"] == "buy" and rows["rc:A:600"]["qty"] == 400 and rows["rc:A:600"]["price"] == 0.40
    assert rows["rc:B:0"]["side"] == "sell" and rows["rc:B:0"]["qty"] == 500


def test_edge_breaker_reads_rebuilt_fills_while_the_feed_is_frozen(cfg, tmp_path):
    cfg.risk.edge_breaker = -3000.0
    frozen = [{"id": 1, "orderId": 1, "exchangeId": "857", "marketId": "168", "price": 0.8, "quantity": 10,
               "side": "yes", "filledAt": iso(NOW - 5 * 3600)}]
    eng, store = live_engine(cfg, tmp_path, frozen)
    store.execute("INSERT INTO t_markets(market_id, exchange_id) VALUES('168', '857')")
    store.execute("INSERT INTO fv_log(ts, market_id, fv) VALUES(?,?,?)", (NOW - 6 * 3600, "168", 0.845))
    store.execute("INSERT INTO t_orders(order_id, exchange_id, side, action, price, quantity, open) "
                  "VALUES('9','857','yes','sell',0.745,40000,1)")
    store.execute("INSERT INTO own_fills VALUES('rc:9:0', ?, '857', 'sell', 0.745, 40000, '9', 'maker')", (NOW - 120,))
    why = eng.edge_breaker(NOW)
    assert "edge breaker" in why  # 40,000 sold 10 pts under FV: -4,000 in the hour
    assert store.one("SELECT COUNT(*) c FROM fill_edges WHERE fill_id='rc:9:0'")["c"] == 1
    assert store.one("SELECT COUNT(*) c FROM events_log WHERE msg LIKE 'fills feed frozen%'")["c"] == 1
    assert eng._fills_stale and eng._new_fills() is None  # every market may have moved


def test_breaker_split_flow_takes_have_their_own_tripwire(cfg, tmp_path):
    """10-03 item 5: flow takes leave the general breaker (-1,500) and trip their own wire above their hourly limit
    + 2 pts of bankroll (fill record)."""
    cfg.risk.edge_breaker, cfg.risk.flow_tripwire_pts = -1500.0, 2.0
    cfg.catcher.flow_take_hour_pct = 3.0
    eng, store = live_engine(cfg, tmp_path, [])
    store.execute("CREATE TABLE IF NOT EXISTS fill_edges (fill_id TEXT PRIMARY KEY, ts REAL, exchange_id TEXT, "
                  "market_id TEXT, side TEXT, price REAL, qty REAL, fv REAL, edge REAL, rule TEXT, locked REAL)")
    eng._last_bankroll = 100_000.0
    ins = "INSERT INTO fill_edges(fill_id, ts, exchange_id, market_id, side, price, qty, fv, edge, rule) VALUES(?,?,?,?,?,?,?,?,?,?)"
    # flow takes 4,000 over FV (would trip -1,500) but only 4,000 of spend (< 5% = 3% + 2): no trip
    store.execute(ins, ("f1", NOW - 600, "840", "m", "sell", 0.855, 4_000 / 0.145, 0.917, -1_700.0, "taker:flow: x"))
    store.execute(ins, ("r1", NOW - 500, "960", "m", "buy", 0.455, 40_000, 0.405, -2_000.0, "unwind:release: x"))  # retired release: out of the breaker
    assert eng.edge_breaker(NOW) == ""
    # 6,000 of flow-take fills in the hour (> 5,000): the tripwire halts
    store.execute(ins, ("f2", NOW - 300, "870", "m", "buy", 0.095, 2_000 / 0.095, 0.06, -70.0, "taker:flow: x"))
    eng._edge_checked = 0.0
    why = eng.edge_breaker(NOW + 1)
    assert "flow-take tripwire" in why and "breaker trip" in why
    assert store.one("SELECT paused FROM daily WHERE paused=1")["paused"] == 1


def test_flow_tripwire_reads_the_proven_limit_after_a_restart(cfg, tmp_path):
    """10-03 02:38 CT: a fresh engine (no cached proof) used the unproven 3% limit and tripped on 8,289 of legitimate
    fills; the wire reads the sticky proof record (kv flow_proof) itself."""
    import json as _j

    cfg.risk.edge_breaker, cfg.risk.flow_tripwire_pts = -1500.0, 2.0
    c = cfg.catcher
    c.flow_take_hour_pct, c.flow_take_gate_pct, c.flow_take_hour_pct_proven = 3.0, 10.0, 10.0
    eng, store = live_engine(cfg, tmp_path, [])
    store.execute("CREATE TABLE IF NOT EXISTS fill_edges (fill_id TEXT PRIMARY KEY, ts REAL, exchange_id TEXT, "
                  "market_id TEXT, side TEXT, price REAL, qty REAL, fv REAL, edge REAL, rule TEXT, locked REAL)")
    store.execute("INSERT INTO kv(key, value, updated_at) VALUES('flow_proof', ?, ?)", (_j.dumps({"proven": True}), NOW))
    store.execute("INSERT INTO fill_edges(fill_id, ts, exchange_id, market_id, side, price, qty, fv, edge, rule) VALUES"
                  "('f', ?, '840', 'm', 'sell', 0.855, ?, 0.917, -500.0, 'taker:flow: x')", (NOW - 600, 8_289 / 0.145))
    eng._last_bankroll = 116_000.0
    assert eng.flow_tripwire(NOW) == ""  # 8,289 < 12% of 116,000
    assert eng._flow_tw["line"] == round(116_000.0 * 0.12)


def test_lagging_feed_stays_frozen_until_it_catches_up(cfg, tmp_path):
    """Hysteresis: once frozen, the feed counts as live again only within 60 s of our own newest fill (a feed 8 min
    behind is still frozen, not 'live' because the market went quiet)."""
    eng, store = live_engine(cfg, tmp_path)
    store.execute("INSERT INTO own_fills VALUES('rc:1:0', ?, '857', 'buy', 0.80, 100, '1', 'maker')", (NOW - 300,))
    assert eng.fills_feed(NOW - 3600, NOW)["stale"]  # 55 min behind: frozen
    assert eng.fills_feed(NOW - 300 - 480, NOW + 60)["stale"]  # 8 min behind: still frozen
    assert not eng.fills_feed(NOW - 300 - 30, NOW + 120)["stale"]  # 30 s behind: live again
    assert not eng.fills_feed(NOW - 300 - 480, NOW + 180)["stale"]  # live: frozen only past 10 min


def test_feed_back_live_skips_what_was_rebuilt(cfg, tmp_path):
    cfg.risk.edge_breaker = -3000.0
    feed = [{"id": 1, "orderId": 1, "exchangeId": "857", "marketId": "168", "price": 0.8, "quantity": 10,
             "side": "yes", "filledAt": iso(NOW - 5 * 3600)}]
    eng, store = live_engine(cfg, tmp_path, feed)
    store.execute("INSERT INTO t_markets(market_id, exchange_id) VALUES('168', '857')")
    store.execute("INSERT INTO fv_log(ts, market_id, fv) VALUES(?,?,?)", (NOW - 6 * 3600, "168", 0.845))
    store.execute("INSERT INTO own_fills VALUES('rc:9:0', ?, '857', 'buy', 0.80, 100, '9', 'maker')", (NOW - 300,))
    eng.edge_breaker(NOW)
    assert eng._fills_stale
    # the feed catches up: the fill rebuilt as rc:9:0 comes back under its platform id (skipped) plus a new one
    eng.client.feed = [{"id": 2, "orderId": 9, "exchangeId": "857", "marketId": "168", "price": 0.8, "quantity": 100,
                        "side": "yes", "filledAt": iso(NOW - 310)},
                       {"id": 3, "orderId": 5, "exchangeId": "857", "marketId": "168", "price": 0.81, "quantity": 50,
                        "side": "yes", "filledAt": iso(NOW - 10)}]
    eng._edge_checked = 0.0
    eng.edge_breaker(NOW + 1)
    assert not eng._fills_stale
    ids = {r["fill_id"] for r in store.query("SELECT fill_id FROM fill_edges")}
    assert "rc:9:0" in ids and "3" in ids and "2" not in ids
