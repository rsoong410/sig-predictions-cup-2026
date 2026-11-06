"""The strategist's orders of 10-05 21:4x, item A1: the race guard's lines stay (0.98 on a race's YES bids, 1.02 on its
offers); with risk.race_keep_priority it keeps first the dump-size bid, then coverage's, then the mid catcher's, then the
rest by edge per cash at FV, and logs each order it holds back with the one it kept."""
import json

from sigcup.strategies.base import Intent

from test_catcher_unwind import _tq, engine0
from test_d175_1005 import _st

NOW = 1_801_000_000.0


def _eng(cfg, tmp_path, dump=("L7",)):
    cfg.risk.race_bid_sum_max, cfg.risk.race_ask_sum_min, cfg.risk.race_closes_exempt = 0.98, 1.02, True
    cfg.catcher.dump_on = True
    eng = engine0(cfg, tmp_path)
    eng.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('dump_markets', ?, ?)",
                      (json.dumps({"ts": eng.clock(), "markets": {ex: {"extra": 100_000} for ex in dump}}), eng.clock()))
    return eng


def _ri(eng_fv_long=0.009):
    """Today's SEN:RI: 1076 (the favourite) rests the catcher's fade bid at 0.860 and coverage's at 0.840 and 0.810;
    1077 (here L7, on the dump list) gets the cheap side's dump-size bid at 0.145."""
    f1, m1 = _tq("FB", "bid", 0.86, 9_653, "F6", "catcher:wall-fb0.860")
    c3, mc3 = _tq("C3", "bid", 0.84, 3_308, "F6", "cov:eb03@0.840")
    c6, mc6 = _tq("C6", "bid", 0.81, 3_431, "F6", "cov:eb06@0.810")
    fav = _st("F6", k=0.99, bids=[(0.95, 1_000)], asks=[(0.995, 1_000)], orders=[f1, c3, c6],
              meta={"FB": m1, "C3": mc3, "C6": mc6}, race="SEN:RI")
    ls = _st("L7", k=eng_fv_long, bids=[(0.14, 1_000)], asks=[(0.16, 1_000)], race="SEN:RI")
    dump = Intent(strategy="catcher:wall-cb0.145", market_id="mL7", exchange_id="L7", kind="quote", side="bid", price=0.145,
                  qty=146_836, fv=eng_fv_long)
    return {"mF6": fav, "mL7": ls}, dump


def test_a1_off_the_present_order_holds_back_the_dump_bid(cfg, tmp_path):
    eng = _eng(cfg, tmp_path)
    states, dump = _ri()
    out = eng.race_sum_guard([dump], states)
    # as tonight: 0.860 + 0.145 = 1.005 - the least edge per cash goes, the dump-size bid (FV 0.009); 1076 keeps its bids
    assert [i for i in out if i.kind == "quote"] == [] and not [i for i in out if i.kind == "cancel"]
    assert not eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'race guard (10-05 21:4x A1)%'")


def test_a1_on_the_dump_bid_is_kept_the_fade_bid_and_the_near_coverage_bid_come_off(cfg, tmp_path):
    eng = _eng(cfg, tmp_path)
    cfg.risk.race_keep_priority = True
    states, dump = _ri()
    out = eng.race_sum_guard([dump], states)
    assert dump in out  # the dump-size bid rests
    gone = sorted(oid for i in out if i.kind == "cancel" for oid in i.cancel_order_ids)
    # the fade bid (the rest) goes first; then 0.840 + 0.145 = 0.985 is still past 0.98 and coverage yields to the dump
    # bid; coverage's 0.810 stays (0.955)
    assert gone == ["C3", "FB"]
    msgs = [r["msg"] for r in eng.store.query("SELECT msg FROM events_log WHERE msg LIKE 'race guard (10-05 21:4x A1)%' ORDER BY id")]
    assert len(msgs) == 2
    assert "cancelled F6 catcher:wall-fb0.860 0.860 (edge per cash); kept L7 catcher:wall-cb0.145 0.145" in msgs[0]
    assert "cancelled F6 cov:eb03@0.840 0.840 (coverage); kept L7 catcher:wall-cb0.145 0.145" in msgs[1]
    # logged once per order and race, not every loop
    eng.race_sum_guard([dump], states)
    assert len(eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'race guard (10-05 21:4x A1)%'")) == 2
    # a market off the dump list: its cheap-side bid is "the rest" and goes on its edge per cash, as before
    eng2 = _eng(cfg, tmp_path / "b", dump=())
    states2, dump2 = _ri()
    out2 = eng2.race_sum_guard([dump2], states2)
    assert dump2 not in out2 and not [i for i in out2 if i.kind == "cancel"]


def test_a1_coverage_before_the_mid_catcher_before_the_rest(cfg, tmp_path):
    eng = _eng(cfg, tmp_path, dump=())
    cfg.risk.race_keep_priority = True
    # two legs: the mid catcher's bid 0.55 in A, coverage's 0.50 in B (1.05 past 0.98): the mid catcher's goes
    om, mm = _tq("M1", "bid", 0.55, 5_000, "A", "mid:eb03@0.550")
    a = _st("A", k=0.60, bids=[(0.50, 100)], asks=[(0.62, 100)], orders=[om], meta={"M1": mm}, race="GOV:XX")
    cov = Intent(strategy="cov:eb03@0.500", market_id="mB", exchange_id="B", kind="quote", side="bid", price=0.50, qty=1_000,
                 fv=0.40)
    b = _st("B", k=0.40, bids=[(0.38, 100)], asks=[(0.42, 100)], race="GOV:XX")
    out = eng.race_sum_guard([cov], {"mA": a, "mB": b})
    assert cov in out and [i.cancel_order_ids for i in out if i.kind == "cancel"] == [["M1"]]
    # off: coverage yields first, whatever the edge
    cfg.risk.race_keep_priority = False
    out = eng.race_sum_guard([cov], {"mA": a, "mB": b})
    assert cov not in out and not [i for i in out if i.kind == "cancel"]
    # on: the mid catcher is kept over a round trip with the better edge per cash
    cfg.risk.race_keep_priority = True
    rt = Intent(strategy="catcher:wall-rb0.500", market_id="mB", exchange_id="B", kind="quote", side="bid", price=0.50,
                qty=1_000, fv=0.60)
    b2 = _st("B", k=0.60, bids=[(0.48, 100)], asks=[(0.62, 100)], race="GOV:XX")  # +20% at FV: the better edge, "the rest"
    out = eng.race_sum_guard([rt], {"mA": a, "mB": b2})
    assert rt not in out and not [i for i in out if i.kind == "cancel"]
    cfg.risk.race_keep_priority = False  # the present rule: the least edge per cash goes - the mid catcher's (+9%)
    out = eng.race_sum_guard([rt], {"mA": a, "mB": b2})
    assert rt in out and [i.cancel_order_ids for i in out if i.kind == "cancel"] == [["M1"]]
