"""10-06 18:3x orders item A24: the band (10-04 morning item 1) - the pinned dump markets' stock outside its 25% total
(catcher.cheap_band_pin_outside), and room for one bid a side regardless (catcher.cheap_band_side_room)."""
from conftest import make_fv, make_state
from test_catcher_unwind import _rest
from test_morning_1004 import _band_engine, _q


def _full_band(eng, states, now):
    """B2: a band market (mid 0.26, YES the cheap contract) holding 25,000 at cost - the band's total (25% of 100,000)."""
    b2 = make_state(make_fv(0.22), bids=[(0.24, 5_000)], asks=[(0.28, 5_000)], mid="mB2", ex="B2", position=100_000,
                    avg_cost=0.25)
    b2.race_key = "rB2"
    states["mB2"] = b2
    return b2


def test_a24_pinned_stock_outside_the_band_total(cfg, tmp_path):
    eng, states, now = _band_engine(cfg, tmp_path)
    c = cfg.catcher
    _full_band(eng, states, now)
    out = eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    assert not _q(out, "B") and eng._cheap_cap["band"]["stop"]  # as built: B2's stock fills the total, no band bid
    c.dump_on, c.dump_pin = True, ["B2"]
    out = eng._catchers(states, 100_000.0, False, now + 1, cash=500_000.0)
    assert not _q(out, "B") and eng._band["pinned_out"] == {}  # pinned, the switch off: as built
    c.cheap_band_pin_outside = True
    out = eng._catchers(states, 100_000.0, False, now + 2, cash=500_000.0)
    qb = _q(out, "B")
    assert len(qb) == 1 and abs(qb[0].qty * 0.20 - 8_000) <= 1  # the total is free: B's full 8% market cap
    assert eng._band["pinned_out"] == {"B2": 25_000.0} and eng._band["used"] == 0.0 and not eng._band["trim"]
    assert eng._cheap_cap["band"]["stock"] == {"B2": 25_000.0}  # (the heartbeat still shows its stock)
    assert eng._cheap_cap["band"]["pinned_out"] == {"B2": 25_000.0} and eng._cheap_cap["band"]["used"] == 0.0
    assert not _q(out, "B2")  # B2 keeps its own market cap: 25,000 is over its 8%
    c.dump_on = False  # no dump rule, nothing pinned: as built
    out = eng._catchers(states, 100_000.0, False, now + 3, cash=500_000.0)
    assert not _q(out, "B") and eng._band["pinned_out"] == {}


def test_a24_pinned_entries_outside_the_total_and_the_ladder_share(cfg, tmp_path):
    """A pinned market's resting ladder entries leave the band's total and the ladder's share of it."""
    eng, states, now = _band_engine(cfg, tmp_path)
    c = cfg.catcher
    b2 = _full_band(eng, states, now)
    b2.position = 80_000  # 20,000: under the trim line (20,833)
    _rest(b2, "e1", now - 60, "bid", 0.23, 20_000, 0.22)
    b2.quote_meta["e1"].strategy = "touch:eb0.230"  # 4,600 of ladder entries resting there: past the trim line
    eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    assert eng._band["trim"] is False and eng._band["rest_ex"]["B2"] == 4_600.0
    b2.position = 84_000  # 21,000: trims; 25,000 - 21,000 - 4,600 < 0 - nothing left for B or the ladder
    out = eng._catchers(states, 100_000.0, False, now + 1, cash=500_000.0)
    assert eng._band["trim"] and not _q(out, "B") and eng._band["ladder_left"] == 0.0
    c.dump_on, c.dump_pin, c.cheap_band_pin_outside = True, ["B2"], True
    out = eng._catchers(states, 100_000.0, False, now + 2, cash=500_000.0)
    assert not eng._band["trim"] and eng._band["ladder_left"] == float("inf")
    assert abs(_q(out, "B")[0].qty * 0.20 - 8_000) <= 1


def test_a24_one_bid_a_side_regardless(cfg, tmp_path):
    eng, states, now = _band_engine(cfg, tmp_path)
    c = cfg.catcher
    _full_band(eng, states, now)
    nb = make_state(make_fv(0.78), bids=[(0.72, 5_000)], asks=[(0.76, 5_000)], mid="mNB", ex="NB")  # mid 0.74: NO cheap
    nb.race_key = "rNB"
    b3 = make_state(make_fv(0.22), bids=[(0.24, 5_000)], asks=[(0.28, 5_000)], mid="mB3", ex="B3")  # a second YES market
    b3.race_key = "rB3"
    states.update({"mNB": nb, "mB3": b3})
    reach = {"C": (0.07, 0.15, 6, 6, 0.5, True, 0.5), "B": (0.20, 0.30, 6, 6, 0.5, True, 0.5),
             "B3": (0.20, 0.30, 6, 6, 0.5, True, 0.5), "NB": (0.70, 0.80, 6, 6, 0.5, True, 0.5)}
    eng.cheap_reach = lambda ms, n: reach.get(ms.exchange_id)
    out = eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    assert not _q(out, "B") and not _q(out, "B3") and not _q(out, "NB")  # as built: the total stops every band bid
    cuts = eng._bid_cuts
    assert any(v["by"] == "the band's total" for k, v in cuts.items() if k.startswith("NB|"))
    c.cheap_band_side_room = True
    out = eng._catchers(states, 100_000.0, False, now + 1, cash=500_000.0)
    yes = _q(out, "B") + _q(out, "B3")
    no = _q(out, "NB")
    assert len(yes) == 1 and abs(yes[0].qty * 0.20 - 8_000) <= 1  # one YES bid, at its market cap
    assert len(no) == 1 and no[0].side == "ask" and abs(no[0].qty * (1 - no[0].price) - 8_000) <= 1  # one NO bid
    other = "B3" if yes[0].exchange_id == "B" else "B"
    assert any(v["by"] == "the band's total" for k, v in eng._bid_cuts.items() if k.startswith(other + "|"))
    assert len(_q(out, "C")) == 1  # the old band is not the band's business


def test_a24_free_bid_keeps_other_caps(cfg, tmp_path):
    """The side's free bid is free of the band's total only: the band's market cap still binds it."""
    eng, states, now = _band_engine(cfg, tmp_path)
    c = cfg.catcher
    _full_band(eng, states, now)
    states["mB"].position, states["mB"].avg_cost = 20_000, 0.25  # 5,000 of stock in B: 3,000 of its 8% left
    c.cheap_band_side_room = True
    out = eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    qb = _q(out, "B")
    assert len(qb) == 1 and abs(qb[0].qty * 0.20 - 3_000) <= 1
    assert [v["by"] for k, v in eng._bid_cuts.items() if k.startswith("B|")] == ["the band's market cap"]
