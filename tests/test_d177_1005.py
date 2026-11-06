"""The strategist's orders of 10-05 17:2x, item 13 (deploy 177): dump size returns with 1077 pinned to the list whatever
the recompute says, its bid up to the 25% race cap, and each fill's stock rests three exits, a third each, at cost
+11%, +18.5% and +30%."""
from sigcup import ledger

from conftest import make_fv, make_state
from test_dump_1005 import _cash, _dump_setup


def test_d177_a_pinned_market_bids_dump_size_whatever_the_list_says(cfg, tmp_path):
    eng, states, now, reach = _dump_setup(cfg, tmp_path, listed=())  # the recompute lists nothing
    c = cfg.catcher
    out = eng._catchers(states, 100_000.0, False, now, cash=500_000.0)
    assert abs(_cash(out, "C") - 8_000) <= 1  # not on the list: its ranked size
    c.dump_pin, c.dump_race_pct, c.dump_total_pct = ["C"], 25.0, 25.0
    eng._dump_c = None
    out = eng._catchers(states, 100_000.0, False, now + 1, cash=500_000.0)
    assert abs(_cash(out, "C") - 25_000) <= 1  # 5x the ranked size would be 40,000: the 25% race cap holds it at 25,000
    assert "C" in eng.dump_markets(now + 1) and eng.dump_markets(now + 1)["C"].get("pinned")
    # the cheap side's gate (item 5) lets a pinned market bid YES
    c.cheap_yes_gain, c.cheap_yes_markets = True, ["Z"]
    eng._cheap_allow_c = None
    assert "C" in eng.cheap_allow(now + 2)
    c.dump_on = False
    eng._cheap_allow_c = None
    assert "C" not in eng.cheap_allow(now + 3) and eng.dump_markets(now + 100) == {}


def test_d177_each_fill_rests_three_exits_at_cost_plus_11_18_5_and_30(cfg, tmp_path):
    eng, states, now, reach = _dump_setup(cfg, tmp_path, listed=())
    c, u = cfg.catcher, cfg.unwind
    c.dump_pin = ["C"]
    ledger.ensure(eng.store)
    for lid, e, q in (("a", 0.135, 90_000), ("b", 0.14, 30_000)):
        eng.store.execute("INSERT INTO lot_ledger(lot_id, exchange_id, side, entry, opened_at, q_first, q_now, first_seen, "
                          "last_seen, gone_at, origin, order_id) VALUES(?, 'C', 'YES', ?, ?, ?, ?, ?, ?, NULL, "
                          "'catcher:wall-cb0.135', '')", (lid, e, now - 3600, q, q, now - 3600, now))
    eng.store.execute("INSERT INTO lot_ledger(lot_id, exchange_id, side, entry, opened_at, q_first, q_now, first_seen, last_seen, "
                      "gone_at, origin, order_id) VALUES('t', 'C', 'YES', 0.13, ?, 5000, 5000, ?, ?, NULL, 'touch:eb0.130', '')",
                      (now - 3600, now - 3600, now))  # the ladder's lot: not the dump stock
    ms = make_state(make_fv(0.12), bids=[(0.13, 10_000)], asks=[(0.145, 10_000)], mid="mC", ex="C", position=120_000,
                    avg_cost=0.13625)
    assert eng.dump_exit_levels({"mC": ms}, now) == {}  # the multiples not set: off
    u.dump_exit_mults = [1.11, 1.185, 1.30]
    lv = eng.dump_exit_levels({"mC": ms}, now)
    # 0.135: 0.150, 0.160, 0.175 (30,000 each); 0.14: 0.155, 0.165, 0.180 (10,000 each)
    assert lv == {"C": [[0.15, 30_000], [0.155, 10_000], [0.16, 30_000], [0.165, 10_000], [0.175, 30_000], [0.18, 10_000]]}
    eng._dump_exit_lv = lv
    out = eng.fixed_exits({"mC": ms}, [], {})
    got = sorted((i.price, i.qty) for i in out if i.kind == "quote")
    assert got == [(0.15, 30_000), (0.155, 10_000), (0.16, 30_000), (0.165, 10_000), (0.175, 30_000), (0.18, 10_000)]
    assert all(i.side == "ask" and i.strategy.startswith("unwind:fixeda") for i in out if i.kind == "quote")
    # a third sold at the near levels: what is held stays on the far ones
    ms2 = make_state(make_fv(0.12), bids=[(0.13, 10_000)], asks=[(0.145, 10_000)], mid="mC", ex="C", position=80_000,
                     avg_cost=0.13625)
    got = sorted((i.price, i.qty) for i in eng.fixed_exits({"mC": ms2}, [], {}) if i.kind == "quote")
    assert got == [(0.16, 30_000), (0.165, 10_000), (0.175, 30_000), (0.18, 10_000)]
    # the no-exit rule and coverage leave a market with these exits alone
    assert "C" in (eng.__dict__.get("_dump_exit_lv") or {})
