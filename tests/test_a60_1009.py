"""The strategist's orders of 10-08 22:1x, item A60 (A59's trims): observe's depth reads off (observe.depth_reads_per_cycle
0), its tops every 45 s (observe.book_interval_s), the tape's cycle 2 h (observe.tape_cycle_min, tools/tape_rest.py) -
and the engine still taking the observer's tops as its own (Engine.tops_max_age)."""
import sys
from pathlib import Path

from sigcup.marketdata import MarketData
from sigcup.observe import Observer
from test_operator import world  # noqa: F401 (the simulated tournament)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import tape_rest  # noqa: E402
from test_tape_rest import FakeClient  # noqa: E402
from test_tape_rest import world as tape_world  # noqa: E402


def _gets(sim, n0, part):
    return [c for c in sim.calls[n0:] if c[0] == "GET" and part in str(c[1])]


def test_a60_observe_without_depth_reads_reads_and_records_the_tops_only(world):  # noqa: F811
    cfg, store, sim, client, clock, tmp = world
    cfg.observe.depth_reads_per_cycle = 0
    obs = Observer(cfg, store, client, clock=clock)
    rep = obs.cycle()
    assert rep["tops"] == 237 and rep["depth_reads"] == 0
    assert store.one("SELECT COUNT(*) c FROM t_book_depth_latest")["c"] == 0
    assert store.one("SELECT COUNT(*) c FROM t_book_top_latest")["c"] == 237
    clock.t += 45
    n0 = len(sim.calls)
    obs.cycle()  # (no market list, leaderboard or portfolio due 45 s on): the 3 bulk tops reads and nothing else
    gets = [c for c in sim.calls[n0:] if c[0] == "GET"]
    assert len(gets) == 3 and len(_gets(sim, n0, "/exchanges/prices")) == 3
    assert not _gets(sim, 0, "/orderbook")
    # as built (4 a cycle) the same cycle reads 4 books more
    cfg.observe.depth_reads_per_cycle = 4
    clock.t += 45
    n0 = len(sim.calls)
    obs.cycle()
    assert len(_gets(sim, n0, "/orderbook")) == 4


def test_a60_observe_cycles_every_45_s(world):  # noqa: F811
    cfg, store, sim, client, clock, tmp = world
    cfg.observe.book_interval_s, cfg.observe.depth_reads_per_cycle = 45.0, 0
    sleeps = []

    def sleep(s):
        sleeps.append(s)
        clock.t += s

    Observer(cfg, store, client, clock=clock).run_forever(sleep=sleep, max_cycles=3)
    assert sleeps == [45.0, 45.0]  # (no sleep after the last cycle)


def test_a60_the_engine_reuses_the_observers_tops_up_to_its_interval_plus_10_s(world, tmp_path):  # noqa: F811
    from test_catcher_unwind import engine0

    cfg, store, sim, client, clock, tmp = world
    eng = engine0(cfg, tmp_path / "e")
    cfg.trading.loop_interval_s, cfg.observe.book_interval_s = 10.0, 30.0
    assert eng.tops_max_age() == 30.0  # as built at the defaults (the paper fills read a fresh top's last price)
    cfg.trading.loop_interval_s, cfg.observe.book_interval_s = 25.0, 30.0
    assert eng.tops_max_age() == 50.0  # as before: two loops
    cfg.observe.book_interval_s = 45.0
    assert eng.tops_max_age() == 55.0
    cfg.trading.loop_interval_s = 20.0
    assert eng.tops_max_age() == 55.0  # (two loops alone would be 40: every tops read would have been the engine's)
    cfg.trading.mode = "election_night"
    assert eng.tops_max_age() == cfg.election_night.tops_max_age_s
    cfg.trading.mode = "paper"
    # the shared snapshot 52 s old: reused at 55 s, read again at the old 50 s
    Observer(cfg, store, client, clock=clock).cycle()
    ex_ids = [r["exchange_id"] for r in store.query("SELECT exchange_id FROM t_book_top_latest")]
    clock.t += 52
    md = MarketData(store, client, clock=clock)
    n0 = len(sim.calls)
    assert len(md.tops(ex_ids, max_age=55.0)) == 237 and not _gets(sim, n0, "/exchanges/prices")
    md.tops(ex_ids, max_age=50.0)
    assert len(_gets(sim, n0, "/exchanges/prices")) == 3


def test_a60_the_tapes_cycle_comes_from_config_unless_its_flag_is_given():
    from sigcup.config import Config

    cfg = Config()
    assert tape_rest.cycle_minutes(None, cfg) == 10.0  # as built
    cfg.observe.tape_cycle_min = 120.0
    assert tape_rest.cycle_minutes(None, cfg) == 120.0
    assert tape_rest.cycle_minutes(10.0, cfg) == 10.0  # (the flag, when given, wins)


def test_a60_at_a_2_h_cycle_a_market_is_read_again_after_2_h_a_swept_one_after_1_h(tmp_path):
    store, _t, clock, _box = tape_world(tmp_path)
    tape = tape_rest.Tape(store, FakeClient(), "unused", cycle_s=7200.0, clock=clock, sleep=clock.sleep,
                          reads_60s=lambda now: 0)
    assert tape.step() == "candles A: ok"
    assert tape.step() == "trades A (1 sweep minutes): ok"  # (the sweep minute: its trades, as before)
    assert tape.step() == "candles B: ok"
    assert tape.step() == "nothing due"
    clock.t += 3599
    assert tape.step() == "nothing due"
    clock.t += 2  # an hour: the market with a sweep minute again (half the cycle)
    assert tape.step() == "candles A: ok" and tape.step() == "nothing due"
    clock.t += 3600  # two hours: the other one too, the stalest first
    assert tape.step() == "candles B: ok"
