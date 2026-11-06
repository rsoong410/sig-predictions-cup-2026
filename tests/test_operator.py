"""Operator console logic, status report, observe recorder, fixture replay."""

import json

import httpx
import pytest

from sigcup.config import Config
from sigcup.db import Store
from sigcup.demo import build_world
from sigcup.observe import Observer
from sigcup.operator.status import status_text
from sigcup.operator.tui import Console, Ticket, parse_price, parse_qty, to_order
from sigcup.tournament.client import TournamentClient
from sigcup.tournament.replay import RecordingTransport, ReplayTransport


class Clock:
    def __init__(self, t=1_801_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def world(tmp_path):
    clock = Clock()
    cfg = Config()
    cfg.general.db_path = str(tmp_path / "op.db")
    cfg.general.host_role = "vps"
    cfg.fv.mapping_file = str(tmp_path / "mapping.csv")
    cfg.fv.overrides_file = str(tmp_path / "ov.csv")
    cfg.risk.stop_file = str(tmp_path / "STOP")
    cfg.observe.start_at = "2000-01-01T00:00:00+00:00"
    store = Store.open(cfg.general.db_path)
    sim, fair = build_world(store, tmp_path / "mapping.csv", clock=clock)
    client = TournamentClient(cfg.tournament, transport=sim.transport(), api_key="k", sleep=lambda s: None)
    return cfg, store, sim, client, clock, tmp_path


def test_parse_helpers():
    assert parse_qty("2k") == 2000 and parse_qty("1,500") == 1500 and parse_qty("-3") is None and parse_qty("x") is None
    assert parse_price("", 0.55) == 0.55 and parse_price("0.565", None) == 0.565 and parse_price("56.5", None) == 0.565
    assert parse_price("0.567", None) is None  # off the 0.005 grid
    assert parse_price("1.5", None) == 0.015  # > 1 is read as points
    assert parse_price("100", None) is None and parse_price("0", None) is None


def test_observe_cycle_records(world):
    cfg, store, sim, client, clock, tmp = world
    obs = Observer(cfg, store, client, clock=clock)
    rep = obs.cycle()
    assert rep["tops"] == 237 and rep["depth_reads"] == cfg.observe.depth_reads_per_cycle
    assert store.one("SELECT COUNT(*) c FROM t_book_top_latest")["c"] == 237
    assert store.one("SELECT COUNT(*) c FROM t_book_depth_latest")["c"] == cfg.observe.depth_reads_per_cycle
    assert store.one("SELECT COUNT(*) c FROM t_portfolio")["c"] == 1
    hist1 = store.one("SELECT COUNT(*) c FROM t_book_top")["c"]
    clock.t += 30
    obs.cycle()
    # unchanged books do not add history rows (change-only), but depth keeps rotating
    assert store.one("SELECT COUNT(*) c FROM t_book_top")["c"] == hist1
    assert store.one("SELECT COUNT(*) c FROM t_book_depth_latest")["c"] == 2 * cfg.observe.depth_reads_per_cycle
    reads = [c for c in sim.calls if c[0] == "GET"]
    assert all(not c[1].endswith("/orders") or c[0] == "GET" for c in sim.calls)
    assert reads


def test_console_paper_ticket_flow(world):
    cfg, store, sim, client, clock, tmp = world
    Observer(cfg, store, client, clock=clock).cycle()
    con = Console(cfg, store, read_client=client, clock=clock)
    con.refresh(force=True)
    assert len(con.visible) == 237 and not con.live
    # pick a market whose depth is known and that has an ask
    row = next(r for r in con.visible if r.ask is not None and r.ask_size)
    con.sel = con.visible.index(row)
    con.start_ticket("bid")
    con.submit_input("10")
    assert con.input_kind == "price"
    con.submit_input("")  # default = best ask
    assert con.ticket.price == row.ask and "PAPER" in con.msg
    con.submit_input("y")
    assert "PAPER" in con.msg
    assert store.one("SELECT COUNT(*) c FROM intents WHERE strategy='manual'")["c"] == 1
    assert store.one("SELECT COALESCE(SUM(yes_qty),0) q FROM paper_fills WHERE strategy='manual'")["q"] == 10
    assert not [c for c in sim.calls if c[0] != "GET"]  # nothing sent


def test_console_refuses_when_stopped(world):
    cfg, store, sim, client, clock, tmp = world
    con = Console(cfg, store, read_client=client, clock=clock)
    con.refresh(force=True)
    (tmp / "STOP").write_text("x")
    con.start_ticket("bid")
    assert con.ticket is None and "STOP" in con.msg


def test_console_abort_and_bad_input(world):
    cfg, store, sim, client, clock, tmp = world
    con = Console(cfg, store, read_client=client, clock=clock)
    con.refresh(force=True)
    con.start_ticket("ask")
    con.submit_input("abc")
    assert con.input_kind == "qty" and "size" in con.msg
    con.submit_input("5")
    con.submit_input("0.333")
    assert con.input_kind == "price"
    con.submit_input("0.5")
    con.submit_input("n")
    assert con.ticket is None and "aborted" in con.msg


def test_ticket_order_translation(world):
    cfg, store, sim, client, clock, tmp = world
    con = Console(cfg, store, read_client=client, clock=clock)
    con.refresh(force=True)
    t = Ticket(con.visible[0], "ask", qty=7, price=0.6)
    o = to_order(t, "tid")
    assert (o.side, o.action, o.quantity, o.price, o.tournament_id) == ("yes", "sell", 7, 0.6, "tid")
    assert "BUY NO" in t.describe(False)
    assert "YES 0.600 = NO 0.400" in t.describe(False)  # NO tickets spell out both prices
    assert o.expiration is None  # paper tickets: no expiry needed


def _live_console(world):
    cfg, store, sim, client, clock, tmp = world
    cfg.trading.live = True
    Observer(cfg, store, client, clock=clock).cycle()
    wc = TournamentClient(cfg.tournament, transport=sim.transport(), api_key="k", allow_writes=True,
                          sleep=lambda s: None)
    con = Console(cfg, store, read_client=client, write_client=wc, clock=clock)
    con.refresh(force=True)
    row = next(r for r in con.visible if r.ask is not None and r.ask_size and 0.2 < r.ask < 0.8)
    con.sel = con.visible.index(row)
    return con, row


def test_live_ticket_expires_and_big_size_needs_retyping(world):
    cfg, store, sim, client, clock, tmp = world
    con, row = _live_console(world)
    con.start_ticket("bid")
    assert con.ticket.ttl_s == cfg.trading.manual_order_ttl_s
    con.submit_input("100k")  # a typo for 100?
    con.submit_input("")
    assert "PER-MARKET CAP" in con.msg and "type the size 100000" in con.msg
    con.submit_input("y")  # a plain y is NOT enough for a ticket over the cap
    assert "aborted" in con.msg
    assert not [c for c in sim.calls if c[0] == "POST"]
    con.start_ticket("bid")
    con.submit_input("10")
    con.submit_input("")
    assert "expires in" in con.msg
    con.submit_input("y")
    sent = [c for c in sim.calls if c[0] == "POST" and c[1].endswith("/orders")]
    assert sent and sent[-1][2].get("expirationDate")  # live tickets always carry an expiry


def test_live_ticket_through_the_touch_warns_sweep_and_needs_retyping(world):
    cfg, store, sim, client, clock, tmp = world
    con, row = _live_console(world)
    con.start_ticket("bid")
    con.submit_input("10")
    con.submit_input("95")  # meant 9? a BUY far above the ask trades at once, sweeping offers
    assert "WILL SWEEP" in con.msg and "will rest" not in con.msg and "type the size 10" in con.msg
    con.submit_input("y")
    assert "aborted" in con.msg and not [c for c in sim.calls if c[0] == "POST"]
    con.start_ticket("bid")
    con.submit_input("10")
    bid_far_below = max(0.005, round(row.ask - 0.15, 3))
    con.submit_input(f"{bid_far_below}")
    assert "will rest" in con.msg and "WILL SWEEP" not in con.msg and "send? y/N" in con.msg


def test_live_ticket_uncertain_outcome_is_not_called_rejected(world):
    cfg, store, sim, client, clock, tmp = world
    con, row = _live_console(world)

    def boom(req):
        return httpx.Response(503, json={"error": {"code": "SERVICE_UNAVAILABLE", "message": "lost"}})

    con.write_client = TournamentClient(cfg.tournament, transport=httpx.MockTransport(boom), api_key="k",
                                        allow_writes=True, sleep=lambda s: None)
    con.start_ticket("bid")
    con.submit_input("10")
    con.submit_input("")
    con.submit_input("y")
    assert "UNKNOWN OUTCOME" in con.msg and "REJECTED" not in con.msg


def test_live_market_cancel_asks_first(world):
    cfg, store, sim, client, clock, tmp = world
    con, row = _live_console(world)
    con.input_kind = "cancel_market"  # what the `c` key sets in live mode (it asks before cancelling)
    con.submit_input("n")
    assert "aborted" in con.msg and not [c for c in sim.calls if c[0] != "GET"]
    con.input_kind = "cancel_market"
    con.submit_input("y")
    cancels = [c for c in sim.calls if c[0] == "POST" and c[1].endswith("/orders/cancel-all")]
    assert cancels and cancels[-1][2].get("exchangeId") == row.exchange_id  # that market only


def test_cancel_only_client_cannot_place():
    from sigcup.tournament.client import WritesDisabled
    from sigcup.tournament.models import OrderRequest

    calls = []

    def handler(req):
        calls.append((req.method, req.url.path))
        return httpx.Response(200, json={"cancelled": 0, "orderId": 1})

    c = TournamentClient(Config().tournament, transport=httpx.MockTransport(handler), api_key="k", allow_cancels=True,
                         sleep=lambda s: None)
    assert c.cancel_all() == 0 and c.cancel_order("12")  # cancels are allowed
    with pytest.raises(WritesDisabled):
        c.place_order(OrderRequest("1", "yes", "buy", 1, 0.5))
    with pytest.raises(WritesDisabled):
        c._request("POST", "/orders/batch", body={})
    assert [m for m, _ in calls] == ["POST", "DELETE"]


def test_console_builds_and_renders(world):
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    cfg, store, sim, client, clock, tmp = world
    con = Console(cfg, store, read_client=client, clock=clock)
    con.refresh(force=True)
    with create_pipe_input() as inp:
        app = con.build_app(input=inp, output=DummyOutput())
        assert app is not None
        lines = con.table_lines(30)
        assert "Market" in lines[0][1] and len(lines) > 5
        assert "PAPER" in con.header()


def test_status_text(world):
    cfg, store, sim, client, clock, tmp = world
    store.heartbeat("ok", {"bankroll": 1}, process="engine")
    txt = status_text(cfg, store)
    assert "PAPER" in txt and "engine" in txt and "Kalshi" in txt


def test_status_shows_fail_closed_engine(world):
    cfg, store, sim, client, clock, tmp = world
    store.heartbeat("blind", {"positions_known": False, "orders_known": True, "breakers": ["GET /orders"]},
                    process="engine")
    txt = status_text(cfg, store)
    assert "engine FAILING CLOSED: positions unreadable" in txt
    assert "circuit breaker open): GET /orders" in txt


def test_report_after_paper_run(world):
    from sigcup.engine import Engine
    from sigcup.executor import PaperExecutor
    from sigcup.operator.report import report_text

    cfg, store, sim, client, clock, tmp = world
    eng = Engine(cfg, store, client, PaperExecutor(cfg, store, clock=clock), clock=clock, depth_reads_per_loop=12)
    for _ in range(3):
        eng.step()
        clock.t += 10
    store.execute("UPDATE intents SET ts=?", (__import__("time").time(),))
    store.execute("UPDATE paper_fills SET ts=?", (__import__("time").time(),))
    txt = report_text(cfg, store, hours=1)
    assert "taker" in txt and "edge@FV" in txt
    from sigcup.operator.view import View

    v = View(cfg, store)
    bank = v.paper_summary(v.rows(live=False))["bankroll_at_fv"]
    assert bank != 100_000 and f"bankroll multiplier: {bank / 100_000:.4f}x  (paper bankroll@FV {bank:,.2f}" in txt


def test_digest_attributes_live_fills_to_ladder_levels(world):
    """10-01 go-live: the 2-hourly digest splits the platform's fills by the ladder level that placed them."""
    import time as _t

    from sigcup.operator.report import digest_text
    from sigcup.strategies.base import Intent
    from sigcup.executor import record_intent
    from sigcup.tournament.models import OrderRequest

    cfg, store, sim, client, clock, tmp = world
    cfg.trading.live = True
    wc = TournamentClient(cfg.tournament, transport=sim.transport(), api_key="k", allow_writes=True, sleep=lambda s: None)
    ex = sim.markets["166"].exchange_id
    it = Intent(strategy="ladder25", market_id="166", exchange_id=ex, kind="quote", side="ask", price=0.99, qty=10, fv=0.6)
    record_intent(store, it, "live")
    o = wc.place_order(OrderRequest(ex, "yes", "sell", 10, 0.99))
    store.execute("INSERT INTO t_orders(order_id,exchange_id,side,action,price,quantity,open,intent_id) VALUES(?,?,?,?,?,?,?,?)",
                  (str(o.order_id), ex, "yes", "sell", 0.99, 10, 1, it.intent_id))
    sim.submit_other(ex, True, 0.995, 100_000, owner="sweeper")  # someone sweeps every offer, ours at 0.99 too
    store.execute("INSERT INTO intents(intent_id,ts,strategy,market_id,exchange_id,kind,mode,status,result) "
                  "VALUES('x',?, 'taker','166',?,'take','live','rejected','{\"error\": \"MARKET_CLOSED\"}')",
                  (_t.time(), ex))
    txt = digest_text(cfg, store, client, hours=2, now=_t.time() + 1)
    assert "LIVE" in txt and "bankroll multiplier" in txt
    assert "ladder25" in txt and "1 fills" in txt
    assert "rejected/failed/unknown placements: 1" in txt and "429s / rate-limit events: 0" in txt


def test_status_and_report_show_bankroll_multiplier(world):
    from sigcup.operator.report import report_text

    cfg, store, sim, client, clock, tmp = world
    assert "bankroll multiplier: 1.0000x  (paper bankroll@FV 100,000.00 / 100,000)" in status_text(cfg, store)
    assert "bankroll multiplier: 1.0000x" in report_text(cfg, store, hours=1)
    cfg.trading.live = True  # display only: status and report read the DB and send nothing
    assert "bankroll multiplier: -  (no portfolio snapshot yet" in status_text(cfg, store)
    store.execute("INSERT INTO t_portfolio(ts,cash,account_value,holdings_value,unrealized,raw) VALUES(?,?,?,?,?,?)",
                  (clock.t, 102_500.0, 101_000.0, 0.0, 0.0, "{}"))
    line = "bankroll multiplier: 1.0250x  (bankroll@FV 102,500.00 / 100,000)   platform value: 1.0100x (101,000.00)"
    assert line in status_text(cfg, store) and line in report_text(cfg, store, hours=1)


def test_replay_transport_serves_in_order(tmp_path):
    entries = [
        {"method": "GET", "path": "/api/v1/account", "status": 200, "body": {"id": "a", "balance": 1}},
        {"method": "GET", "path": "/api/v1/account", "status": 200, "body": {"id": "a", "balance": 2}},
    ]
    c = TournamentClient(Config().tournament, transport=ReplayTransport(entries), api_key="k")
    assert c.account()["balance"] == 1
    assert c.account()["balance"] == 2
    assert c.account()["balance"] == 2  # last one repeats


def test_recording_transport_round_trip(tmp_path):
    inner = httpx.MockTransport(lambda req: httpx.Response(200, json={"ok": True, "path": req.url.path}))
    out = tmp_path / "rec.json"
    rec = RecordingTransport(inner, out)
    c = TournamentClient(Config().tournament, transport=rec, api_key="k")
    c.account()
    data = json.loads(out.read_text())
    assert data[0]["path"] == "/api/v1/account" and data[0]["body"]["ok"] is True
    replay = TournamentClient(Config().tournament, transport=ReplayTransport.from_file(out), api_key="k")
    assert replay.account()["ok"] is True


def test_console_exits_in_laptop_blackout(world):
    from sigcup.timeutil import parse_iso

    cfg, store, sim, client, clock, tmp = world
    cfg.general.host_role = "laptop"
    clock.t = parse_iso("2026-10-02T03:00:00-05:00").timestamp()
    con = Console(cfg, store, read_client=client, clock=clock)
    with pytest.raises(SystemExit):
        con.refresh(force=True)


def test_sqlite_log_handler(tmp_path):
    import logging

    from sigcup.app import SqliteLogHandler

    store = Store.open(tmp_path / "log.db", process="t")
    lg = logging.getLogger("sigcup.testlog")
    h = SqliteLogHandler(store)
    lg.addHandler(h)
    lg.setLevel(logging.INFO)
    lg.warning("hello %s", "world")
    logging.getLogger("other").warning("not ours")
    lg.removeHandler(h)
    rows = store.query("SELECT level, msg FROM events_log")
    assert [(r["level"], r["msg"]) for r in rows] == [("WARNING", "hello world")]


def test_console_live_refreshes_positions(world):
    from sigcup.tournament.models import OrderRequest

    cfg, store, sim, client, clock, tmp = world
    cfg.trading.live = True
    wc = TournamentClient(cfg.tournament, transport=sim.transport(), api_key="k", allow_writes=True, sleep=lambda s: None)
    ex = sim.markets["153"].exchange_id
    sim.seed_quote(ex, None, 0.60, size=100, owner="sig")
    wc.place_order(OrderRequest(ex, "yes", "buy", 10, 0.60))
    con = Console(cfg, store, read_client=client, write_client=wc, clock=clock)
    con.refresh(force=True)
    row = next(r for r in con.rows if r.market_id == "153")
    assert row.position == 10 and con.live
