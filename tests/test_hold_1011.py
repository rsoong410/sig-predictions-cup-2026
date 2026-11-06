"""The strategist's 10-11 21:1x A3 and 21:3x: the dump play's hold mode (catcher.dump_hold_by {market: stake_pct}) - its
walls buy as today, its three exits off and its stock held to resolution (no generic close, no 193), its walls stopped at
its stake or by its tripwires (Kalshi under half its value at the first hold fill; its YES past 0.50), no other play's
entry selling its side, its stock in the caps' base at cost - and the exits that follow the stock
(unwind.dump_exit_follows_stock): a market that leaves the dump list keeps its three exits on the dump play's lots until
flat."""
import json

from sigcup import ledger
from sigcup.strategies.base import Intent

from conftest import make_fv, make_state
from test_catcher_unwind import _tq
from test_dump_1005 import _dump_setup

LOTS = (("a", 0.135, 90_000), ("b", 0.14, 30_000))
SIX = [[0.15, 30_000], [0.155, 10_000], [0.16, 30_000], [0.165, 10_000], [0.175, 30_000], [0.18, 10_000]]


def _setup(cfg, tmp_path, pin=("C",)):
    eng, states, now, reach = _dump_setup(cfg, tmp_path, listed=())
    c, u = cfg.catcher, cfg.unwind
    c.dump_pin = list(pin)
    u.dump_exit_mults = [1.11, 1.185, 1.30]
    ledger.ensure(eng.store)
    for lid, e, q in LOTS:
        eng.store.execute("INSERT INTO lot_ledger(lot_id, exchange_id, side, entry, opened_at, q_first, q_now, first_seen, "
                          "last_seen, gone_at, origin, order_id) VALUES(?, 'C', 'YES', ?, ?, ?, ?, ?, ?, NULL, "
                          "'catcher:wall-cb0.135', '')", (lid, e, now - 3600, q, q, now - 3600, now))
    return eng, c, u, now


def _ms(pos=120_000, k=0.12, orders=None, meta=None):
    return make_state(make_fv(k), bids=[(0.13, 10_000)], asks=[(0.145, 10_000)], mid="mC", ex="C", position=pos,
                      avg_cost=0.13625, orders=orders or [], meta=meta or {})


def test_hold_the_thirds_off_and_every_generic_close_goes(cfg, tmp_path):
    eng, c, u, now = _setup(cfg, tmp_path)
    ms = _ms()
    assert eng.dump_exit_levels({"mC": ms}, now) == {"C": SIX}  # (off: the thirds as before)
    c.dump_hold_by = {"C": 10.0}
    lv = eng.dump_exit_levels({"mC": ms}, now + 1)
    assert lv == {"C": []}
    eng._dump_exit_lv = lv
    o1, m1 = _tq("X1", "ask", 0.16, 30_000, "C", "unwind:fixeda0.160")  # (a third resting from before)
    ms2 = _ms(orders=[o1], meta={"X1": m1})
    un = [Intent(strategy="unwind:cheap-rec", market_id="mC", exchange_id="C", kind="quote", side="ask", price=0.15, qty=500)]
    out = eng.fixed_exits({"mC": ms2}, un, {})
    assert not [i for i in out if i.kind == "quote"] and [i.cancel_order_ids for i in out if i.kind == "cancel"] == [["X1"]]
    o2, m2 = _tq("B1", "ask", 0.20, 1_000, "C", "bank:runnera0.200")
    gen = [Intent(strategy="bank:gain", market_id="mC", exchange_id="C", kind="quote", side="ask", price=0.2, qty=100)]
    out = eng.ticket_gate(gen, {"mC": _ms(orders=[o2], meta={"B1": m2})})
    assert [i.kind for i in out] == ["cancel"] and out[0].cancel_order_ids == ["B1"]
    assert "C" in eng.fixed_exit_markets()  # (193, B7, the no-exit sales leave it)
    c.dump_hold_by = {}


def test_hold_its_target_cap_line_and_tripwires_stop_its_bids_and_keep_its_stock(cfg, tmp_path):
    eng, c, u, now = _setup(cfg, tmp_path)  # (C holds 120,000 YES at 0.13625: 16,350 at cost)
    c.dump_hold_by = {"C": 450_000}  # (210: a target in shares)
    eng._cap_bank, eng._cap_base_hb = 100_000.0, {"bid": 99_000.0}
    assert eng.hold_step({"mC": _ms()}, now) == set()  # (16,350 under its cap 25,000 and the line 40,000)
    st = eng.hold_state()
    assert st["first"]["C"]["kalshi"] == 0.12  # (Kalshi at its first loop)
    hb = eng._hold_hb["markets"]["C"]
    assert hb["target"] == 450_000 and hb["held"] == 120_000 and hb["left"] == 330_000
    assert hb["cap"] == 25_000.0 and hb["cap_raw"] == 24_750.0 and hb["cost"] == 16_350.0
    assert eng._hold_hb["line"] == {"pct": 40.0, "at": 40_000.0, "raw": 39_600.0, "hit": False}
    c.dump_hold_cap_pct = 15.0  # (its cap: 16,350 at 15,000)
    assert eng.hold_step({"mC": _ms()}, now + 1) == {"C"} and eng._hold_stop[1] == {"C": "cap"}
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'hold mode: C its stock at cost 16,350 reaches its cap 15,000%'")
    c.dump_hold_cap_pct, c.dump_hold_total_pct = 25.0, 15.0  # (the global line: every hold bid stops)
    assert eng.hold_step({"mC": _ms()}, now + 2) == {"C"} and eng._hold_stop[1] == {"C": "line"}
    assert eng.store.query("SELECT 1 x FROM events_log WHERE level='WARN' AND msg LIKE 'hold mode: the global line%'")
    c.dump_hold_total_pct = 40.0
    c.dump_hold_by = {"C": 100_000}  # (its target reached: 120,000 held)
    eng._dump_c = None
    assert eng.hold_step({"mC": _ms()}, now + 3) == {"C"} and eng._hold_stop[1] == {"C": "target"}
    c.dump_hold_by = {"C": 450_000}
    eng._dump_c = None
    assert eng.hold_step({"mC": _ms(k=0.05)}, now + 4) == {"C"}  # (Kalshi 0.05 under half of 0.12)
    assert "under 0.5 of its 0.1200" in st["tripped"]["C"]["why"]
    assert eng.hold_step({"mC": _ms(k=0.12)}, now + 5) == {"C"}  # (sticky)
    c.dump_hold_clear = ["C"]
    assert eng.hold_step({"mC": _ms(k=0.12)}, now + 6) == set() and "C" not in st["tripped"]
    c.dump_hold_clear = []
    assert eng.hold_step({"mC": _ms(k=0.55)}, now + 7) == {"C"} and "past 0.5" in st["tripped"]["C"]["why"]
    assert eng.store.query("SELECT 1 x FROM events_log WHERE level='WARN' AND msg LIKE 'hold mode tripwire: C - its YES 0.5500%'")
    c.dump_hold_by = {}


def test_hold_gate_the_catchers_bids_out_and_no_other_play_sells_its_side(cfg, tmp_path):
    eng, c, u, now = _setup(cfg, tmp_path)
    c.dump_hold_by = {"C": 450_000}
    eng._cap_bank, eng._cap_base_hb = 100_000.0, {"bid": 100_000.0}
    w1, mw = _tq("W1", "bid", 0.12, 5_000, "C", "catcher:wall-cb0.120")
    t1, mt = _tq("T1", "ask", 0.20, 1_000, "C", "touch:ea0.200")
    x1, mx = _tq("TX", "ask", 0.18, 1_000, "C", "touch:xa0.180")
    h1, mh = _tq("H1", "bid", 0.11, 5_000, "C", "hold:wall-b0.110")
    ms = _ms(orders=[w1, t1, x1, h1], meta={"W1": mw, "T1": mt, "TX": mx, "H1": mh})
    its = [Intent(strategy="catcher:wall-cb0.115", market_id="mC", exchange_id="C", kind="quote", side="bid", price=0.115, qty=100),
           Intent(strategy="floor3:a0.250", market_id="mC", exchange_id="C", kind="quote", side="ask", price=0.25, qty=100),
           Intent(strategy="touch:xa0.185", market_id="mC", exchange_id="C", kind="quote", side="ask", price=0.185, qty=100),
           Intent(strategy="hold:wall-b0.105", market_id="mC", exchange_id="C", kind="quote", side="bid", price=0.105, qty=100)]
    out = eng.hold_gate(its, {"mC": ms}, now)
    # (another play's own-stock exit and its own walls stay; the catcher's bids and the others' entries go)
    assert [i.strategy for i in out if i.kind == "quote"] == ["touch:xa0.185", "hold:wall-b0.105"]
    assert sorted(x for i in out if i.kind == "cancel" for x in i.cancel_order_ids) == ["T1", "W1"]
    # no stock yet: the same - YES is the side its walls buy, and A66 owns it
    ms0 = _ms(pos=0, orders=[w1, t1], meta={"W1": mw, "T1": mt})
    out = eng.hold_gate(its[:2], {"mC": ms0}, now + 1)
    assert [i for i in out if i.kind == "quote"] == []
    assert sorted(x for i in out if i.kind == "cancel" for x in i.cancel_order_ids) == ["T1", "W1"]
    assert eng.hold_sides({"mC": ms0}, now + 1) == {"C": "YES"}
    c.dump_hold_by = {}


def test_hold_stock_enters_the_caps_base_at_cost_and_the_report_line(cfg, tmp_path):
    eng, c, u, now = _setup(cfg, tmp_path)
    c.dump_hold_by = {"C": 50.0}
    ms = make_state(make_fv(0.12), bids=[(0.03, 200_000)], asks=[(0.145, 10_000)], mid="mC", ex="C", position=120_000,
                    avg_cost=0.13625)
    adj, cost, at_bid = eng.hold_base_adjust({"mC": ms}, now)
    assert round(cost, 6) == 16_350.0 and round(at_bid, 6) == 3_600.0 and round(adj, 6) == 12_750.0  # (0.03 at bid, 0.13625 at cost)
    cfg.risk.cap_base_bid = True
    base = eng.cap_base({"mC": ms}, 150_000.0, 50_000.0, now)
    hb = eng._cap_base_hb
    # (the -5% line's figure takes the hold stock at cost; the caps' base stays on the walk)
    assert hb["bid_raw"] == 53_600.0 and hb["bid"] == 66_350.0 and hb["hold_cost"] == 16_350.0 and base == 53_600.0
    eng.hold_step({"mC": ms}, now)
    assert eng._hold_hb["under_report"] is True  # (3,600 at bid under 50% of 16,350: reported, not acted on)
    assert eng.store.query("SELECT 1 x FROM events_log WHERE level='WARN' AND msg LIKE 'hold mode: the hold stock at bid 3,600 is under 50%%'")
    c.dump_hold_by = {}


def test_exits_follow_the_stock_off_the_list_until_flat(cfg, tmp_path):
    eng, c, u, now = _setup(cfg, tmp_path)
    ms = _ms()
    # off: a market that leaves the list loses its thirds (B's 207e finding)
    assert eng.dump_exit_levels({"mC": ms}, now) == {"C": SIX}
    c.dump_pin = []
    eng._dump_c = None
    assert eng.dump_exit_levels({"mC": ms}, now + 1) == {}
    # on: the thirds stay, at the multiples in force when it left; a lot bought after it left is not the dump play's
    u.dump_exit_follows_stock = True
    c.dump_pin = ["C"]
    eng._dump_c = None
    assert eng.dump_exit_levels({"mC": ms}, now + 2) == {"C": SIX}
    u.dump_exit_mults_by = {}
    c.dump_pin = []
    eng._dump_c = None
    u.dump_exit_mults = [1.5, 1.6, 1.7]  # (changed after it left: its own three stand)
    eng.store.execute("INSERT INTO lot_ledger(lot_id, exchange_id, side, entry, opened_at, q_first, q_now, first_seen, last_seen, "
                      "gone_at, origin, order_id) VALUES('z', 'C', 'YES', 0.10, ?, 9000, 9000, ?, ?, NULL, 'catcher:wall-cb0.100', '')",
                      (now + 10, now + 10, now + 10))
    assert eng.dump_exit_levels({"mC": ms}, now + 3) == {"C": SIX}
    assert eng._dump_kept_hb["C"]["mults"] == [1.11, 1.185, 1.3]
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'dump exits (21:3x): C left the dump list%'")
    assert eng.dump_exit_levels({"mC": ms}, now + 20) == {"C": SIX}  # (the lot bought at now + 10 is not counted)
    # flat: no longer kept
    assert eng.dump_exit_levels({"mC": _ms(pos=0)}, now + 30) == {}
    assert "C" not in (eng._dump_kept_hb or {})
    u.dump_exit_follows_stock = False
    u.dump_exit_mults = [1.11, 1.185, 1.30]


def test_exits_follow_the_stock_seeded_from_the_joins_own_three_on_a_first_loop(cfg, tmp_path):
    # (1069's case: its join lines removed before the first loop of this code - kv dump_exit_auto holds its own three)
    eng, c, u, now = _setup(cfg, tmp_path, pin=())
    u.dump_exit_follows_stock = True
    eng.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('dump_exit_auto', ?, ?)",
                      (json.dumps({"C": {"at": now - 600, "mults": [1.333, 1.471, 1.562], "n": 6}}), now))
    lv = eng.dump_exit_levels({"mC": _ms()}, now)
    assert sorted(p for p, _n in lv["C"]) == [0.18, 0.185, 0.2, 0.205, 0.21, 0.22]  # (0.135 and 0.14 x 1.333 / 1.471 / 1.562)
    assert eng._dump_kept_hb["C"]["mults"] == [1.333, 1.471, 1.562]
    # a fixed exit takes it: theirs
    cfg.unwind.fixed_exits = {"C": [[0.3, 1_000]]}
    assert "C" not in eng.dump_exit_levels({"mC": _ms()}, now + 1)
    cfg.unwind.fixed_exits = {}
    u.dump_exit_follows_stock = False


def test_exits_follow_the_stock_seeded_from_a_join_with_no_three_of_its_own(cfg, tmp_path):
    # (1069 at 21:23: its own three re-read as none - under the minimum - so its exits were the configured ones)
    eng, c, u, now = _setup(cfg, tmp_path, pin=())
    u.dump_exit_follows_stock = True
    eng.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('dump_exit_auto', ?, ?)",
                      (json.dumps({"C": {"at": now - 600, "mults": None, "n": 0}}), now))
    assert eng.dump_exit_levels({"mC": _ms()}, now) == {"C": SIX}  # (the configured 1.11 / 1.185 / 1.30)
    u.dump_exit_follows_stock = False


def test_a_hold_market_stays_on_the_list_though_193_had_it(cfg, tmp_path):
    eng, c, u, now = _setup(cfg, tmp_path, pin=("C",))
    c.dump_join_level_cash = {"C": 300.0}
    eng._dead_cash = {"C": [[0.13, 10**9]]}  # (193 had it: a join under 193 leaves the list)
    eng._dump_c = None
    assert "C" not in eng.dump_markets(now)
    c.dump_hold_by = {"C": 10.0}
    eng._dump_c = None
    assert "C" in eng.dump_markets(now + 1) and eng.hold_markets(now + 1) == {"C": 10.0}
    cfg.unwind.fixed_exits = {"C": [[0.3, 1_000]]}  # (the strategist's fixed exit still takes it)
    eng._dump_c = None
    assert "C" not in eng.dump_markets(now + 2)
    cfg.unwind.fixed_exits, c.dump_hold_by, c.dump_join_level_cash = {}, {}, {}


def test_193_never_takes_hold_stock_by_its_hours_or_its_name(cfg, tmp_path):
    from test_a44_a45_1008 import _pin, _px
    from test_b_evening_1005 import NOW
    cfg.catcher.dump_on = True
    eng, st = _pin(cfg, tmp_path / "off")
    assert _px(eng, st, NOW) == {"1074": 0.13, "X1": 0.405}  # (off: 50 h with no exit fill past its 48 - 193 takes it)
    assert eng._dead_hb["dump_in"] == ["1074"]
    cfg.catcher.dump_hold_by = {"1074": 10.0}
    eng, st = _pin(cfg, tmp_path / "on")
    assert eng.hold_markets(NOW) == {"1074": 10.0}
    assert _px(eng, st, NOW) == {"X1": 0.405} and eng._dead_hb["dump_in"] == []  # (hold stock: 193 never; the rest as before)
    cfg.unwind.dead_cash_markets = ["1074"]  # (named as well: still not)
    assert "1074" not in _px(eng, st, NOW + 60)
    cfg.catcher.dump_hold_by, cfg.unwind.dead_cash_markets = {}, []
