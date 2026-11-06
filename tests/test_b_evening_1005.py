"""The strategist's orders of 10-05 evening for session B (DECISIONS_B): B1 the cash reserve, B2 coverage's shared race
cap, B3 coverage's admission, B4 the ladder's new lines, B5 the batch writer's return, B6 dump size's cash rule."""
import json

from sigcup.strategies.base import PRIORITY_CANCEL, PRIORITY_URGENT_CANCEL, Intent

from conftest import make_fv, make_state
from test_catcher_unwind import _tq, engine0

NOW = 1_801_000_000.0


def _q(strategy, ex, side, px, q, cancels=None):
    return Intent(strategy=strategy, market_id="m" + ex, exchange_id=ex, kind="quote", side=side, price=px, qty=q,
                  cancel_order_ids=list(cancels or []))


def _c(strategy, ex, ids, urgent=False):
    return Intent(strategy=strategy, market_id="m" + ex, exchange_id=ex, kind="cancel", cancel_order_ids=list(ids),
                  priority=PRIORITY_URGENT_CANCEL if urgent else PRIORITY_CANCEL)


def _reserve_engine(cfg, tmp_path, base=100_000.0):
    cfg.catcher.cash_reserve_pct, cfg.catcher.cash_reserve_alert_s = 15.0, 1800.0
    eng = engine0(cfg, tmp_path)
    eng._cap_bank = base
    return eng


# ------------------------------------------------------------------------------------------------ B1 the cash reserve
def test_b1_under_the_line_the_cheap_side_and_the_ladder_place_no_new_bid_and_the_others_go(cfg, tmp_path):
    eng = _reserve_engine(cfg, tmp_path)
    ob, mb = _tq("C1", "bid", 0.10, 50_000, "A", "catcher:wall-cb0.100")
    a = make_state(make_fv(0.08), bids=[(0.09, 1_000)], asks=[(0.12, 1_000)], mid="mA", ex="A", orders=[ob], meta={"C1": mb})
    states = {"mA": a}
    ins = [_q("catcher:wall-cb0.090", "A", "bid", 0.09, 40_000),        # the cheap side moves its YES bid a level
           _c("catcher:wall-cb0.100", "A", ["C1"]),                     # ... its old order's routine cancel
           _q("catcher:wall-ca0.920", "B", "ask", 0.92, 10_000),        # a NO-side bid (a YES offer)
           _q("touch:eb0.050", "B", "bid", 0.05, 1_000),                # a ladder entry
           _q("touch:xa0.060", "B", "ask", 0.06, 1_000),                # a ladder exit: not held
           _q("unwind:cheap", "A", "ask", 0.15, 5_000),                 # an exit: not held
           _q("mid:eb0.420", "D", "bid", 0.42, 1_000),                  # the mid catcher: not held
           _q("cov:eb03@0.870", "F", "bid", 0.87, 1_000),               # coverage: not held
           _q("catcher:wall-rb0.300", "R", "bid", 0.30, 1_000)]         # a round trip: not named, not held
    out = eng.cash_reserve(ins, states, 14_000.0, NOW)                  # 14,000 < 15% of 100,000
    tags = [i.strategy for i in out]
    assert tags == ["touch:xa0.060", "unwind:cheap", "mid:eb0.420", "cov:eb03@0.870", "catcher:wall-rb0.300"]
    hb = eng._reserve_hb
    assert hb["in_force"] and hb["held"] == 3 and hb["held_cancels"] == 1 and hb["line"] == 15_000.0
    assert hb["markets"] == ["A", "B"]
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'cash reserve: free cash 14,000 under 15%%'")
    assert len(eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'cash reserve: held %'")) == 2  # one a market
    # over the line: nothing held
    eng2 = _reserve_engine(cfg, tmp_path / "b")
    out2 = eng2.cash_reserve(list(ins), states, 15_001.0, NOW)
    assert len(out2) == len(ins) and not eng2._reserve_hb["in_force"]


def test_b1_what_rests_stays_a_resize_is_not_sent_and_protective_and_cap_cancels_go(cfg, tmp_path):
    eng = _reserve_engine(cfg, tmp_path)
    o1, m1 = _tq("C1", "bid", 0.10, 50_000, "A", "catcher:wall-cb0.100")
    o2, m2 = _tq("C2", "ask", 0.90, 20_000, "A", "catcher:wall-ca0.900")
    a = make_state(make_fv(0.08), bids=[(0.09, 1_000)], asks=[(0.12, 1_000)], mid="mA", ex="A", orders=[o1, o2],
                   meta={"C1": m1, "C2": m2})
    ins = [_q("catcher:wall-cb0.100", "A", "bid", 0.10, 30_000, cancels=["C1"]),  # a re-size: dropped whole
           _c("catcher:wall-ca0.900", "A", ["C2"]),                               # the NO side's cap cancel: no new NO bid
           _c("catcher:wall-cb0.100", "A", ["C1"], urgent=True)]                  # an urgent cancel always goes
    out = eng.cash_reserve(ins, {"mA": a}, 1_000.0, NOW)
    assert [(i.kind, i.cancel_order_ids, i.priority) for i in out] == [
        ("cancel", ["C2"], PRIORITY_CANCEL), ("cancel", ["C1"], PRIORITY_URGENT_CANCEL)]


def test_b1_a_hold_of_thirty_minutes_is_alerted_once_and_its_end_logged(cfg, tmp_path):
    eng = _reserve_engine(cfg, tmp_path)
    a = make_state(make_fv(0.08), bids=[(0.09, 1_000)], asks=[(0.12, 1_000)], mid="mA", ex="A")

    def run(t, cash):
        return eng.cash_reserve([_q("catcher:wall-cb0.090", "A", "bid", 0.09, 40_000)], {"mA": a}, cash, t)

    run(NOW, 10_000.0)
    run(NOW + 600, 10_000.0)
    run(NOW + 1_700, 10_000.0)
    assert not eng.store.query("SELECT 1 x FROM events_log WHERE level='WARN' AND msg LIKE 'cash reserve:%'")
    run(NOW + 1_800, 10_000.0)
    run(NOW + 2_400, 10_000.0)
    w = eng.store.query("SELECT msg FROM events_log WHERE level='WARN' AND msg LIKE 'cash reserve:%'")
    assert len(w) == 1 and "30 min straight" in w[0]["msg"] and "4 bids held" in w[0]["msg"]
    st = json.loads(eng.store.one("SELECT value FROM kv WHERE key='cash_reserve'")["value"])
    assert st["since"] == NOW and st["alerted"] and st["held_n"] == 5
    out = run(NOW + 3_000, 20_000.0)  # back over the line: the bid goes, the spell is closed
    assert [i.strategy for i in out] == ["catcher:wall-cb0.090"]
    st = json.loads(eng.store.one("SELECT value FROM kv WHERE key='cash_reserve'")["value"])
    assert "since" not in st and st["last"]["held_n"] == 5 and st["last"]["until"] == NOW + 3_000
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'cash reserve: free cash 20,000 back over the line%'")
    # a new spell after that starts its own clock (a restart reads the spell from kv)
    eng.__dict__.pop("_reserve_st", None)
    run(NOW + 4_000, 10_000.0)
    run(NOW + 5_000, 10_000.0)
    assert len(eng.store.query("SELECT 1 x FROM events_log WHERE level='WARN' AND msg LIKE 'cash reserve:%'")) == 1
    run(NOW + 5_800, 10_000.0)
    assert len(eng.store.query("SELECT 1 x FROM events_log WHERE level='WARN' AND msg LIKE 'cash reserve:%'")) == 2


def test_b1_off_or_no_cash_reading_holds_nothing(cfg, tmp_path):
    eng = engine0(cfg, tmp_path)
    eng._cap_bank = 100_000.0
    ins = [_q("catcher:wall-cb0.090", "A", "bid", 0.09, 40_000)]
    assert eng.cash_reserve(ins, {}, 1_000.0, NOW) == ins and eng._reserve_hb is None  # pct 0: off
    cfg.catcher.cash_reserve_pct = 15.0
    assert eng.cash_reserve(ins, {}, None, NOW) == ins


def test_b1_the_reserve_warning_is_not_pushed_after_204():
    """204 (the strategist's 10-09 19:5x) supersedes B1's phone filter: only halts, breakers, services down, tripwires,
    bids-off and off lines are pushed; the cash reserve warning stays in events_log."""
    import pathlib
    import sys

    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "tools"))
    import alerts

    assert "cash reserve" not in alerts.X18_SQL and "(msg LIKE 'cash reserve:%' AND level='WARN')" in alerts.OLD_X18_SQL
    assert alerts.push_class("x18:1", "CASH RESERVE: cash reserve: under 5% (WARN)") is None


# ------------------------------------------------------------------------------------------------ B2 coverage's race cap
def test_b2_both_markets_of_a_race_share_the_cap_near_levels_first(cfg, tmp_path):
    from test_d175_1005 import NOW as CNOW, _cov_engine, _st

    def run(shared, sub):
        cfg.catcher.cov_race_shared = shared
        eng = _cov_engine(cfg, tmp_path / sub, listed={"F1": "fav", "L1": "long"})
        states = {"mF1": _st("F1", race="r1"), "mL1": _st("L1", race="r1")}
        out = eng.coverage(states, 100_000.0, 50_000.0, CNOW)
        return eng, {i.strategy: i for i in out if i.kind == "quote" and i.strategy.startswith("cov:e")}

    _, q = run(False, "a")
    assert set(q) == {"cov:eb03@0.870", "cov:eb06@0.840", "cov:ea03@0.230", "cov:ea06@0.260"}  # 6% a market each
    eng, q = run(True, "b")
    # 6% of 100,000 for the race: F1's near level, then its far one only with room left after L1's near level
    assert set(q) == {"cov:eb03@0.870", "cov:eb06@0.840", "cov:ea03@0.230"}
    cash = sum(i.qty * (i.price if i.side == "bid" else 1.0 - i.price) for i in q.values())
    assert 5_950 <= cash <= 6_000
    assert eng._cov_hb["markets"]["L1"]["levels"]["a06"].startswith("off")
    assert eng._cov_hb["race_shared"] and eng._cov_hb["markets"]["L1"]["race"][0] == "r1"


def test_b2_a_race_with_one_market_listed_keeps_its_own_cap_and_held_stock_counts(cfg, tmp_path):
    from test_d175_1005 import NOW as CNOW, _cfill, _cov_engine, _set_centre, _st

    cfg.catcher.cov_race_shared = True
    eng = _cov_engine(cfg, tmp_path, listed={"F1": "fav"}, centre={"F1": 0.90, "L1": 0.20})
    # L1 (the same race) is off the list but holds coverage stock bought at 0.77 a NO share: 3,080 at cost
    _cfill(eng, "L1", CNOW - 600, "sell", 0.23, 4_000, "cov:ea03@0.230")
    _set_centre(eng, "L1", 0.20, CNOW - 3_600)
    states = {"mF1": _st("F1", race="r1"), "mL1": _st("L1", race="r1", position=-4_000.0, avg_cost=0.77)}
    out = eng.coverage(states, 100_000.0, 50_000.0, CNOW)
    q = {i.strategy: i for i in out if i.kind == "quote" and i.strategy.startswith("cov:e")}
    cash = sum(i.qty * i.price for i in q.values())
    assert cash <= 6_000 - 3_080 + 5 and "cov:eb03@0.870" in q  # the race's room less L1's stock


# ------------------------------------------------------------------------------------------------ B3 coverage's admission room
def test_b3_monster_and_floor_bids_go_first_then_the_level(cfg, tmp_path):
    from test_d175_1005 import NOW as CNOW, _cov_engine, _st

    cfg.catcher.cov_clear_room = True
    eng = _cov_engine(cfg, tmp_path, listed={"F1": "fav"})
    om, mm = _tq("M1", "bid", 0.50, 10_000, "F1", "monster:b0.50")      # 5,000 of resting buys
    of, mf = _tq("FL", "bid", 0.30, 2_000, "F1", "monster:b0.30")       # 600
    ou, mu = _tq("U1", "ask", 0.95, 1_000, "F1", "unwind:exit")          # an offer: not a buy, never taken
    ms = _st("F1", orders=[om, of, ou], meta={"M1": mm, "FL": mf, "U1": mu})
    out = eng.coverage({"mF1": ms}, 100_000.0, 6_000.0, CNOW)          # 6,000 free less 5,600 of buys < 2,000
    room = [i for i in out if i.strategy == "cov:room"]
    assert len(room) == 1 and room[0].cancel_order_ids == ["M1"] and room[0].priority == PRIORITY_CANCEL  # the fewest
    assert not [i for i in out if i.kind == "quote" and i.strategy.startswith("cov:e")]  # the level waits for the cancel
    assert eng.cov_room_markets() == {"F1"} and eng._cov_hb["off"]["F1:b03"] == "room"
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'coverage (B3): F1 b03 would be refused%'")
    # the next loop: the monster bid is gone - the level goes; the room is kept while coverage wants an entry there
    ms2 = _st("F1", orders=[of, ou], meta={"FL": mf, "U1": mu})
    out2 = eng.coverage({"mF1": ms2}, 100_000.0, 6_000.0, CNOW + 30)
    q2 = [i for i in out2 if i.kind == "quote" and i.strategy.startswith("cov:e")]
    assert [i.strategy for i in q2][:1] == ["cov:eb03@0.870"]
    assert eng.cov_room_markets() == {"F1"}


def test_b3_nothing_is_cancelled_when_their_cancel_would_not_admit_the_level_or_when_off(cfg, tmp_path):
    from test_d175_1005 import NOW as CNOW, _cov_engine, _st

    cfg.catcher.cov_clear_room = True
    eng = _cov_engine(cfg, tmp_path, listed={"F1": "fav"})
    om, mm = _tq("M1", "bid", 0.05, 2_000, "F1", "monster:b0.05")       # 100 of buys
    ox, mx = _tq("X1", "bid", 0.88, 10_000, "F1", "unwind:exit")         # 8,800: an exit's buys, not ours to cancel
    ms = _st("F1", orders=[om, ox], meta={"M1": mm, "X1": mx})
    out = eng.coverage({"mF1": ms}, 100_000.0, 9_000.0, CNOW)          # 9,000 less 8,900: cancelling 100 is not enough
    assert not [i for i in out if i.strategy == "cov:room"] and eng.cov_room_markets() == set()
    assert eng._cov_hb["off"].get("F1:b03") == "admission"
    cfg.catcher.cov_clear_room = False
    eng2 = _cov_engine(cfg, tmp_path / "off", listed={"F1": "fav"})
    om2, mm2 = _tq("M2", "bid", 0.50, 10_000, "F1", "monster:b0.50")
    out2 = eng2.coverage({"mF1": _st("F1", orders=[om2], meta={"M2": mm2})}, 100_000.0, 6_000.0, CNOW)
    assert not [i for i in out2 if i.strategy == "cov:room"] and eng2.cov_room_markets() == set()


def test_b3_the_monster_ladder_and_the_floor_bids_place_no_yes_bid_where_coverage_took_the_room(cfg, tmp_path):
    from test_d175_1005 import NOW as CNOW, _cov_engine, _st

    c = cfg.catcher
    c.cov_clear_room, c.ladder_on = True, True
    eng = _cov_engine(cfg, tmp_path, listed={"F1": "fav"})
    f2 = _st("F2", k=0.96, bids=[(0.94, 1_000)], asks=[(0.98, 1_000)])
    lad = eng.ladders({"mF2": f2}, 100_000.0, CNOW)
    assert [i.strategy for i in lad if i.kind == "quote" and i.side == "bid"][:1] == ["monster:b0.50"]
    eng.cov_state().setdefault("room", {})["F2"] = {"at": CNOW, "seen": CNOW, "level": "b03", "cancelled": 1}
    assert not [i for i in eng.ladders({"mF2": f2}, 100_000.0, CNOW + 30) if i.kind == "quote" and i.side == "bid"]
    # thirty minutes with no coverage entry wanted there: the room is freed
    eng.coverage({"mF2": f2}, 100_000.0, 50_000.0, CNOW + 1_900)
    assert eng.cov_room_markets() == set()
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'coverage (B3): F2 - no entry of coverage wanted%'")


# ------------------------------------------------------------------------------------------------ B6 dump size's cash rule
def test_b6_the_extras_together_stay_within_free_cash_at_placement_in_place_of_the_one_fill_rule(cfg, tmp_path):
    from test_dump_1005 import _cash, _dump_setup

    eng, states, now, reach = _dump_setup(cfg, tmp_path, cash=26_000.0)
    out = eng._catchers(states, 100_000.0, False, now, cash=26_000.0)
    assert abs(_cash(out, "C") - 18_000) <= 1  # 7c: filled, free cash must still cover R1's 8,000
    cfg.catcher.dump_cash_total = True
    out = eng._catchers(states, 100_000.0, False, now + 1, cash=26_000.0)
    assert abs(_cash(out, "C") - 22_000) <= 1 and abs(_cash(out, "R1") - 8_000) <= 1  # the whole 14,000 extra fits in 26,000
    assert eng._dump_hb["bids"]["C"]["bound"] == "the extra"
    out = eng._catchers(states, 100_000.0, False, now + 2, cash=12_000.0)
    hb = eng._dump_hb
    assert hb["past_ranked"] <= 12_000 + 1  # the extras within the 12,000 of free cash
    assert abs(_cash(out, "C") - 8_000 - hb["past_ranked"]) <= 1


def test_b6_two_dump_markets_share_free_cash_for_their_extras(cfg, tmp_path):
    from test_dump_1005 import _dump_setup

    eng, states, now, reach = _dump_setup(cfg, tmp_path, cash=30_000.0, extra=400_000, listed=("C", "R1"))
    c = cfg.catcher
    c.dump_race_pct, c.dump_total_pct, c.cheap_race_pct, c.dump_cash_total = 100.0, 100.0, 100.0, True
    eng._catchers(states, 100_000.0, False, now, cash=30_000.0)
    bids = eng._dump_hb["bids"]
    extras = sum(float(b["past_ranked"]) for b in bids.values())  # (the extra as funded)
    assert len(bids) == 2 and extras <= 30_000 + 2  # each wants 28,000 of extra: together they keep to free cash
    assert sorted(b["bound"] for b in bids.values()) == ["the extra", "the extras' total within free cash (B6)"]


# ------------------------------------------------------------------------------------------------ B4 the ladder
def _gate_setup(cfg, tmp_path, q, px_bid):
    from test_catcher_unwind import _ladder_engine, _lfill

    eng = _ladder_engine(cfg, tmp_path)
    c = cfg.catcher
    c.touch_count_young, c.touch_trim_per_loop = False, 10
    eng.touch_list = lambda st, n: {"Y": "bid"}
    if q:
        _lfill(eng, "Y", NOW - 600, "buy", 0.06, q, "touch:eb0.060")
    o, m = _tq("YE", "bid", 0.05, 5_000, "Y", "touch:eb0.050")  # a resting entry
    states = {"mY": make_state(make_fv(0.05), bids=[(px_bid, 1_000)], asks=[(0.075, 1_000)], mid="mY", ex="Y",
                               position=float(q), avg_cost=0.06 if q else None, orders=[o], meta={"YE": m})}
    return eng, c, states


def test_b4_offers_only_in_a_market_whose_stock_is_at_one_and_a_half_percent(cfg, tmp_path):
    eng, c, states = _gate_setup(cfg, tmp_path / "a", 30_000, 0.06)  # 1,800 at cost
    c.touch_stock_market_pct = 1.5
    out = eng.touch_layer(states, 100_000.0, NOW)
    assert not [i for i in out if i.kind == "quote" and i.strategy.startswith("touch:e")]
    assert ["YE"] == [x for i in out if i.kind == "cancel" for x in i.cancel_order_ids]  # its resting entry trimmed
    assert eng._touch_state["gated"]["Y"].startswith("its stock 1,800 at or over 1.5%")
    assert [i for i in out if i.kind == "quote" and i.strategy.startswith("touch:x")]  # its offers stay
    eng2, c2, states2 = _gate_setup(cfg, tmp_path / "b", 20_000, 0.06)  # 1,200 at cost: under the line
    out2 = eng2.touch_layer(states2, 100_000.0, NOW)
    assert [i for i in out2 if i.kind == "quote" and i.strategy.startswith("touch:e")] and not eng2._touch_state["gated"]


def test_b4_a_market_with_an_own_score_under_minus_1000_is_off(cfg, tmp_path):
    eng, c, states = _gate_setup(cfg, tmp_path / "a", 20_000, 0.01)  # 1,200 at cost worth 10 on its own size: -1,190
    c.touch_mkt_score_min = -1000.0
    out = eng.touch_layer(states, 100_000.0, NOW)
    assert not [i for i in out if i.kind == "quote" and i.strategy.startswith("touch:e")]
    assert eng._touch_state["gated"]["Y"].startswith("its own-size score -1,190 under -1,000")
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'touch ladder: Y offers only - its own-size score%'")
    c.touch_mkt_score_min = 0.0
    eng._ladder_book_c = None
    out = eng.touch_layer(states, 100_000.0, NOW + 60)
    assert [i for i in out if i.kind == "quote" and i.strategy.startswith("touch:e")]


def _own_engine(cfg, tmp_path, sub):
    from test_catcher_unwind import _ladder_engine, _lfill

    eng = _ladder_engine(cfg, tmp_path / sub)
    eng.touch_list = lambda states, n: {"A": "bid"}
    _lfill(eng, "A", NOW - 7200, "buy", 0.10, 100_000, "touch:eb0.100")  # the ladder bought 100,000 at 0.10
    _lfill(eng, "A", NOW - 3600, "sell", 0.05, 60_000, "unwind:cheap")  # another rule sold 60,000 of it at 0.05
    return eng


def _own_state(bids):
    return make_state(make_fv(0.03), bids=bids, asks=[(0.11, 1_000)], mid="mA", ex="A", position=40_000, avg_cost=0.10)


def test_b4_the_ladders_score_counts_its_own_exits_and_open_stock_only(cfg, tmp_path):
    c = cfg.catcher
    c.touch_score_floor_pct, c.touch_score_hours = 5.0, 0.0
    eng = _own_engine(cfg, tmp_path, "a")
    eng.touch_layer({"mA": _own_state([(0.08, 100_000)])}, 60_000.0, NOW)
    st = eng._touch_kv()
    # -3,000 the other rule's sale + -800 on the 40,000 still held (worth 3,200): under -5% of 60,000 (-3,000)
    assert st.get("bids_off") and st["score"] == -3800.0 and st["score_own"] == -800.0
    c.touch_score_own_only = True
    eng = _own_engine(cfg, tmp_path, "b")
    eng.touch_layer({"mA": _own_state([(0.08, 100_000)])}, 60_000.0, NOW)
    st = eng._touch_kv()
    assert not st.get("bids_off") and st["score_own"] == -800.0 and st["score"] == -3800.0
    assert eng._touch_state["score_own"] == -800.0 and eng._touch_state["dropped"] == -3000.0
    assert eng._touch_state["own_only"] is True


def test_b4_from_the_clearing_the_line_reads_the_own_score_less_its_value_then(cfg, tmp_path):
    from datetime import datetime, timezone

    c = cfg.catcher
    c.touch_score_floor_pct, c.touch_score_hours, c.touch_score_own_only, c.touch_score_from_clear = 5.0, 0.0, True, True
    eng = _own_engine(cfg, tmp_path, "a")
    eng._touch_kv_save({"bids_off": True, "at": NOW - 3600, "why": "own-size score under -5%", "score": -9000.0}, NOW - 3600)
    c.touch_bids_on_at = datetime.fromtimestamp(NOW - 600, timezone.utc).isoformat()
    eng.touch_layer({"mA": _own_state([(0.08, 100_000)])}, 60_000.0, NOW)
    st = eng._touch_kv()
    assert not st.get("bids_off") and st["score_base_own"] == -800.0 and st["score_base"] == -3800.0
    assert st["score_since"] == 0.0
    eng._touch_score_at, eng._ladder_book_c = 0.0, None
    eng.touch_layer({"mA": _own_state([(0.005, 20_000)])}, 60_000.0, NOW + 400)  # held now worth 100: own -3,900, -3,100 since
    st = eng._touch_kv()
    assert st.get("bids_off") and "its own exits and open stock" in st["why"] and "since the clearing" in st["why"]


def test_b4_a_clearing_older_than_the_switch_takes_its_own_base_at_the_first_check(cfg, tmp_path):
    c = cfg.catcher
    c.touch_score_floor_pct, c.touch_score_hours, c.touch_score_own_only, c.touch_score_from_clear = 5.0, 0.0, True, True
    eng = _own_engine(cfg, tmp_path, "a")
    eng._touch_kv_save({"bids_off": False, "cleared": NOW - 3600, "score_base": -9000.0, "score_base_pos": -9000.0,
                        "score_base_at": NOW - 3600}, NOW - 3600)  # cleared by 171c's code: no own-score base
    eng.touch_layer({"mA": _own_state([(0.08, 100_000)])}, 60_000.0, NOW)
    st = eng._touch_kv()
    assert not st.get("bids_off") and st["score_base_own"] == -800.0 and st["score_base_own_at"] == NOW
    assert st["score_since"] == 0.0
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'touch ladder: the backstop reads its own exits%'")


def test_b4_the_market_gate_reads_the_own_score(cfg, tmp_path):
    c = cfg.catcher
    c.touch_mkt_score_min, c.touch_count_young, c.touch_trim_per_loop = -1000.0, False, 10
    eng = _own_engine(cfg, tmp_path, "a")
    states = {"mA": _own_state([(0.08, 100_000)])}
    eng.touch_layer(states, 1_000_000.0, NOW)  # the whole score -3,800: gated
    assert "A" in eng._touch_state["gated"]
    c.touch_score_own_only = True
    eng2 = _own_engine(cfg, tmp_path, "b")
    eng2.touch_layer(states, 1_000_000.0, NOW)  # its own score -800: not gated
    assert "A" not in eng2._touch_state["gated"]


def test_b6_the_extras_keep_to_free_cash_above_the_reserve_line(cfg, tmp_path):
    from test_dump_1005 import _cash, _dump_setup

    eng, states, now, reach = _dump_setup(cfg, tmp_path, cash=26_000.0)
    c = cfg.catcher
    c.dump_cash_total, c.dump_cash_reserve_pct = True, 15.0  # the line: 15% of 100,000 = 15,000
    out = eng._catchers(states, 100_000.0, False, now, cash=26_000.0)
    hb = eng._dump_hb
    assert abs(hb["past_ranked"] - 11_000) <= 1  # 26,000 - 15,000: the extra keeps the line free
    assert abs(_cash(out, "C") - 19_000) <= 1 and hb["bids"]["C"]["bound"] == "the extras' total within free cash (B6)"
    out = eng._catchers(states, 100_000.0, False, now + 1, cash=14_000.0)  # under the line: no extra at all
    assert eng._dump_hb["bids"] == {} and abs(_cash(out, "C") - 8_000) <= 1


# ------------------------------------------------------------------------------------------------ B10 the NO-side floor
def test_b10_a_no_entry_more_than_three_points_over_kalshis_no_price_is_refused(cfg, tmp_path):
    from sigcup.fv import FairValue

    eng = engine0(cfg, tmp_path)
    cfg.catcher.cheap_no_kalshi_pts = 3.0

    def st(bid, ask, stale=False):
        ms = make_state(make_fv(0.90), bids=[(0.85, 1_000)], asks=[(0.95, 1_000)], mid="mN", ex="N")
        ms.fv = FairValue("mN", 0.90, bid=bid, ask=ask, stale=stale)
        return ms

    ms = st(0.89, 0.91)  # Kalshi YES mid 0.90: its NO price 0.10
    assert not eng.no_floor_refuses(ms, 0.880, NOW)  # NO bought at 0.12: 2 pts over - placed
    assert not eng.no_floor_refuses(ms, 0.870, NOW)  # 3 pts over: placed (more than 3 is refused)
    assert eng.no_floor_refuses(ms, 0.865, NOW)  # 3.5 pts over: refused
    assert eng.no_floor_refuses(st(0.89, 0.91, stale=True), 0.90, NOW)  # no fresh Kalshi price: refused
    assert eng._no_floor_hb["refused"] == {"N": 2}
    assert len(eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'cheap side NO floor (B10): N%'")) == 1  # once a market
    ins = [_q("catcher:wall-ca0.865", "N", "ask", 0.865, 1_000), _q("catcher:wall-cqa0.880", "N", "ask", 0.88, 1_000),
           _q("floor:a0.860", "N", "ask", 0.86, 1_000), _q("catcher:wall-cb0.050", "N", "bid", 0.05, 1_000),
           _q("unwind:cheap", "N", "ask", 0.80, 1_000)]
    out = eng.no_floor(ins, {"mN": ms}, NOW + 1)
    assert [i.strategy for i in out] == ["catcher:wall-cqa0.880", "catcher:wall-cb0.050", "unwind:cheap"]
    cfg.catcher.cheap_no_kalshi_pts = 0.0  # off: nothing refused
    assert eng.no_floor(ins, {"mN": ms}, NOW + 2) == ins


# ------------------------------------------------------------------------------------------------ B7 work-out exits
def _wlot(eng, lid, ex, side, entry, q, opened, origin="catcher:wall-cb0.050"):
    from sigcup import ledger

    ledger.ensure(eng.store)
    eng.store.execute("INSERT INTO lot_ledger(lot_id, exchange_id, side, entry, opened_at, q_first, q_now, first_seen, "
                      "last_seen, gone_at, origin, order_id) VALUES(?, ?, ?, ?, ?, ?, ?, 0, 0, NULL, ?, 'o')",
                      (lid, ex, side, entry, opened, q, q, origin))


def _wsetup(cfg, tmp_path):
    cfg.catcher.workout_on = True
    eng = engine0(cfg, tmp_path)
    _wlot(eng, "L1", "W", "YES", 0.05, 20_000, NOW - 13 * 3600)  # 12 h+ old
    _wlot(eng, "L2", "W", "YES", 0.05, 10_000, NOW - 3600)  # young
    _wlot(eng, "L3", "W", "YES", 0.05, 9_000, NOW - 20 * 3600, origin="touch:eb0.050")  # not the cheap side's
    eng._cheap_bids_now = set()  # the last catcher pass planned no cheap bid anywhere
    return eng


def _wstate(ex="W", position=30_000, bids=None, asks=None, orders=(), meta=None):
    return make_state(make_fv(0.05), bids=bids or [(0.04, 50_000)], asks=asks or [(0.06, 50_000)], mid="m" + ex, ex=ex,
                      position=position, avg_cost=0.05, orders=list(orders), meta=meta or {})


def test_b7_old_cheap_stock_where_the_cheap_side_no_longer_bids_gets_three_exits(cfg, tmp_path):
    eng = _wsetup(cfg, tmp_path)
    states = {"mW": _wstate()}
    # (10-06 A16: the quiet clock starts at the cheap side's last bid in the order snapshots - one rests at NOW)
    eng.store.conn.execute("CREATE TABLE IF NOT EXISTS order_snapshots (ts REAL, order_id TEXT, exchange_id TEXT, side TEXT, "
                           "price REAL, qty REAL, strategy TEXT)")
    eng.store.conn.execute("INSERT INTO order_snapshots VALUES(?, 'c', 'W', 'bid', 0.04, 9000, 'catcher:wall-cb0.040')", (NOW,))
    assert eng.workout_book(states, NOW) == {}  # quiet for 30 minutes first
    book = eng.workout_book(states, NOW + 1_800)
    assert book == {"W": {"side": "YES", "q": 20_000, "quiet_since": NOW}}
    out = eng.workout(states, NOW + 1_800, book)
    q = [(i.strategy, i.side, i.price, i.qty) for i in out if i.kind == "quote"]
    assert q == [("unwind:workout1@0.055", "ask", 0.055, 6_666), ("unwind:workout2@0.070", "ask", 0.07, 6_666),
                 ("unwind:workout3@0.090", "ask", 0.09, 6_668)]  # 1.5, 3 and 5 points over the 0.040 bid
    hb = eng._workout_hb["W"]
    assert hb["levels"] == [0.055, 0.07, 0.09] and hb["ref"] == 0.04
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'work-out exits (B7): W 20,000 YES%'")
    # resting at their prices: nothing moves; the bid moves within 6 hours: the prices stand
    od, meta = [], {}
    for i in out:
        o, m = _tq("o" + i.strategy[-5:], i.side, i.price, i.qty, "W", i.strategy)
        od.append(o)
        meta[o.order_id] = m
    states = {"mW": _wstate(bids=[(0.06, 50_000)], asks=[(0.08, 50_000)], orders=od, meta=meta)}
    out = eng.workout(states, NOW + 3_600, eng.workout_book(states, NOW + 3_600))
    q = [(i.strategy, i.price) for i in out if i.kind == "quote"]
    assert q == [("unwind:workout1@0.065", 0.065)]  # only the first: the bid passed it, it rests a tick over the bid
    # six hours on: re-set from the bid then
    out = eng.workout(states, NOW + 1_800 + 6 * 3600, eng.workout_book(states, NOW + 1_800 + 6 * 3600))
    assert [i.price for i in out if i.kind == "quote"] == [0.075, 0.09, 0.11]


def test_b7_the_work_out_ends_where_the_cheap_side_bids_again_and_fixed_exits_keep_their_own(cfg, tmp_path):
    eng = _wsetup(cfg, tmp_path)
    o, m = _tq("X1", "ask", 0.055, 6_666, "W", "unwind:workout1@0.055")
    states = {"mW": _wstate(orders=[o], meta={"X1": m})}
    eng.workout_book(states, NOW)
    eng._cheap_bids_now = {("W", "YES")}  # the cheap side bids there again
    book = eng.workout_book(states, NOW + 1_800)
    assert book == {}
    out = eng.workout(states, NOW + 1_800, book)
    assert [x for i in out if i.kind == "cancel" for x in i.cancel_order_ids] == ["X1"]
    cfg.unwind.fixed_exits = {"W": [[0.10, 5_000]]}  # 1000's case: its own exits
    eng._cheap_bids_now = set()
    eng.workout_book(states, NOW + 2_000)
    assert eng.workout_book(states, NOW + 4_000) == {}


def test_b7_no_stock_rests_yes_bids_under_the_ask(cfg, tmp_path):
    cfg.catcher.workout_on = True
    eng = engine0(cfg, tmp_path)
    _wlot(eng, "N1", "N", "NO", 0.90, 12_000, NOW - 13 * 3600, origin="catcher:wall-ca0.100")
    eng._cheap_bids_now = set()
    states = {"mN": make_state(make_fv(0.10), bids=[(0.08, 50_000)], asks=[(0.12, 50_000)], mid="mN", ex="N",
                               position=-12_000, avg_cost=0.90)}
    eng.workout_book(states, NOW)
    book = eng.workout_book(states, NOW + 1_800)
    out = eng.workout(states, NOW + 1_800, book)
    assert [(i.side, i.price, i.qty) for i in out if i.kind == "quote"] == [
        ("bid", 0.105, 4_000), ("bid", 0.09, 4_000), ("bid", 0.07, 4_000)]  # NO sold 1.5, 3, 5 pts over its bid 0.88


# ------------------------------------------------------------------------------------------------ B8 the third floor level
def _f3engine(cfg, tmp_path):
    c = cfg.catcher
    c.floor3_on, c.sweep_by_ts, c.sweep_min_shares = True, True, 20_000.0
    eng = engine0(cfg, tmp_path)
    eng.store.conn.execute("CREATE TABLE IF NOT EXISTS t_trades (exchange_id TEXT, trade_id TEXT, ts REAL, price REAL, "
                           "size REAL, side TEXT, market_id TEXT)")
    eng.store.conn.execute("CREATE TABLE IF NOT EXISTS fill_edges (fill_id TEXT PRIMARY KEY, ts REAL, exchange_id TEXT, "
                           "market_id TEXT, side TEXT, price REAL, qty REAL, fv REAL, edge REAL, rule TEXT, locked REAL)")
    return eng


def _dump(eng, ex, ts, prices, size):
    n = eng.store.one("SELECT COUNT(*) n FROM t_trades")["n"]
    eng.store.conn.executemany("INSERT INTO t_trades(exchange_id, trade_id, ts, price, size) VALUES(?, ?, ?, ?, ?)",
                               [(ex, f"t{n + k:06d}", ts, p, size) for k, p in enumerate(prices)])


def test_b8_two_dumps_under_five_cents_put_a_bid_one_tick_over_their_low(cfg, tmp_path):
    eng = _f3engine(cfg, tmp_path)
    _dump(eng, "L", NOW - 30 * 3600, [0.045, 0.035, 0.025], 10_000)  # 30,000 walked down to 0.025
    _dump(eng, "L", NOW - 5 * 3600, [0.040, 0.030], 12_000)  # 24,000 down to 0.030
    _dump(eng, "M", NOW - 5 * 3600, [0.040, 0.030], 12_000)  # one dump only: not listed
    _dump(eng, "H", NOW - 20 * 3600, [0.960, 0.975], 15_000)  # YES bought to 0.975: NO dumped to 0.025
    _dump(eng, "H", NOW - 2 * 3600, [0.965, 0.980], 15_000)  # NO to 0.020
    _dump(eng, "L", NOW - 80 * 3600, [0.04, 0.01], 20_000)  # older than 72 h: not read
    lst = eng.floor3_list(NOW)
    assert lst == {"L": {"side": "YES", "n": 2, "low": 0.025, "px": 0.03}, "H": {"side": "NO", "n": 2, "low": 0.02, "px": 0.025}}
    states = {"mL": make_state(make_fv(0.04), bids=[(0.035, 5_000)], asks=[(0.05, 5_000)], mid="mL", ex="L"),
              "mH": make_state(make_fv(0.96), bids=[(0.95, 5_000)], asks=[(0.965, 5_000)], mid="mH", ex="H")}
    out = eng.floor3(states, 100_000.0, NOW)
    q = {i.exchange_id: (i.strategy, i.side, i.price, i.qty) for i in out if i.kind == "quote"}
    assert q["L"] == ("floor3:b0.030", "bid", 0.03, int(1_000 / 0.03))  # 1% of 100,000
    assert q["H"] == ("floor3:a0.975", "ask", 0.975, int(1_000 / 0.025))  # NO bought at 0.025
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'third floor (B8): 2 markets%'")


def test_b8_its_stock_exits_in_halves_under_the_bid_from_before_the_dump(cfg, tmp_path):
    eng = _f3engine(cfg, tmp_path)
    eng.store.execute("INSERT INTO t_book_top(ts, exchange_id, market_id, best_bid, best_ask) VALUES(?, 'L', 'mL', 0.045, 0.05)",
                      (NOW - 700,))  # the book before the dump
    eng.store.execute("INSERT INTO fill_edges(fill_id, ts, exchange_id, side, price, qty, rule) VALUES('f1', ?, 'L', 'buy', 0.03, "
                      "20000, 'floor3:b0.030')", (NOW - 600,))
    eng._floor3_st = {"at": NOW, "markets": {}}  # (its list is empty now: the bid comes off, the stock keeps its exits)
    states = {"mL": make_state(make_fv(0.03), bids=[(0.02, 5_000)], asks=[(0.035, 5_000)], mid="mL", ex="L", position=20_000,
                               avg_cost=0.03)}
    out = eng.floor3(states, 100_000.0, NOW)
    q = sorted((i.strategy, i.side, i.price, i.qty) for i in out if i.kind == "quote")
    assert q == [("unwind:floor3x@0.035", "ask", 0.035, 10_000), ("unwind:floor3x@0.040", "ask", 0.04, 10_000)]
    assert eng.floor3_book(states, NOW)["q"] == {"L": 20_000.0}
    # its exit filled 10,000: the other half rests on
    eng.store.execute("INSERT INTO fill_edges(fill_id, ts, exchange_id, side, price, qty, rule) VALUES('f2', ?, 'L', 'sell', 0.04, "
                      "10000, 'unwind:floor3x@0.040')", (NOW - 100,))
    eng._floor3_book_c = None
    states["mL"].position = 10_000
    bk = eng.floor3_book(states, NOW + 1)
    assert bk["q"] == {"L": 10_000.0} and bk["stock"][("L", "YES")][0][3] == 0.045
    cfg.catcher.floor3_on = False  # off: its orders go, the stock takes the generic closes
    o, m = _tq("F1", "ask", 0.035, 10_000, "L", "unwind:floor3x@0.035")
    states["mL"] = make_state(make_fv(0.03), bids=[(0.02, 5_000)], asks=[(0.035, 5_000)], mid="mL", ex="L", position=10_000,
                              avg_cost=0.03, orders=[o], meta={"F1": m})
    out = eng.floor3(states, 100_000.0, NOW + 2)
    assert [x for i in out if i.kind == "cancel" for x in i.cancel_order_ids] == ["F1"]


def test_b7_a_dump_market_keeps_its_own_three_exits(cfg, tmp_path):
    eng = _wsetup(cfg, tmp_path)
    eng.dump_exit_levels = lambda states, now: {"W": [[0.15, 6_000]]}  # 177: the dump market's exits a fill
    states = {"mW": _wstate()}
    eng.workout_book(states, NOW)
    assert eng.workout_book(states, NOW + 1_800) == {}
    eng.dump_exit_levels = lambda states, now: {}
    eng.workout_book(states, NOW + 1_900)
    assert eng.workout_book(states, NOW + 3_800) != {}


def test_b2_the_coverage_list_is_computed_again_when_the_markets_it_leaves_out_change(cfg, tmp_path):
    from test_d175_1005 import NOW as CNOW, _cov_engine, _st

    eng = _cov_engine(cfg, tmp_path, centre={"F1": 0.90, "F2": 0.80})
    eng.store.conn.execute("CREATE TABLE IF NOT EXISTS t_trades (exchange_id TEXT, trade_id TEXT, ts REAL, price REAL, "
                           "size REAL, side TEXT, market_id TEXT)")
    eng.store.conn.executemany("INSERT INTO t_trades(exchange_id, trade_id, ts, price, size) VALUES(?, ?, ?, ?, ?)",
                               [("F1", "t1", CNOW - 9_000, 0.90, 400_000), ("F2", "t2", CNOW - 9_000, 0.80, 400_000)])
    states = {"mF1": _st("F1", k=0.9), "mF2": _st("F2", k=0.8)}
    cfg.catcher.cov_exclude = ["F2"]
    st = eng.cov_state()
    mk, ch = eng.cov_list(states, st, CNOW)
    assert ch and set(mk) == {"F1"} and st["list"]["out"] == ["F2"]
    assert eng.cov_list(states, st, CNOW + 600) == (mk, False)  # nothing changed: the list stands
    cfg.catcher.cov_exclude = []  # (182: F2 back)
    mk2, ch2 = eng.cov_list(states, st, CNOW + 1_200)
    assert ch2 and set(mk2) == {"F1", "F2"}
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'coverage list (B2): the markets it leaves out changed%'")
    st["list"].pop("out")  # a list from before this code: computed again once
    mk3, ch3 = eng.cov_list(states, st, CNOW + 1_800)
    assert ch3 and st["list"]["out"] == []
