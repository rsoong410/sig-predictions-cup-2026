"""The strategist's orders of 10-07 08:5x, item A35 (A9's profile; B's 10-06 21:15 reading of a slow API): the lighter
read loop while the platform's API is slow - built and off (trading.light_reads_on), for a later tarball, not 201."""
import json
import time

import httpx

from sigcup.tournament.client import TournamentClient

from test_batches import Clock, quotes, state, world  # noqa: F401 - the simulated platform (fixture)
from test_catcher_unwind import engine0
from test_review_regressions import live_engine, run
from test_review_regressions import world as rworld  # noqa: F401


class _Reads:
    """a client stand-in: only the reads' timings"""

    def __init__(self, secs):
        now = time.time()
        self.read_lat = [(now - 5 * (len(secs) - k), s) for k, s in enumerate(secs)]


def test_a35_the_mode_follows_the_apis_read_times_with_hysteresis(cfg, tmp_path):
    eng = engine0(cfg, tmp_path)
    eng.client = _Reads([21.4, 6.7, 9.8, 19.2])  # B's 10-06 21:1x readings
    assert eng.light_reads_check(1.0) is False and eng._light_hb is None  # off by default: never light
    t = cfg.trading
    t.light_reads_on = True
    assert eng.light_reads_check(2.0) is True and eng.executor.light_reads is True
    assert eng.store.query("SELECT 1 x FROM events_log WHERE level='WARN' AND msg LIKE 'the lighter read loop is on (A35)%'")
    eng.client = _Reads([3.0, 3.0, 3.0])  # under the 5 s that turned it on, over the 2 s that turns it off: it stays
    assert eng.light_reads_check(3.0) is True and eng._light_hb["since"] == 2.0
    eng.client = _Reads([0.6, 0.4, 0.5, 0.7])
    assert eng.light_reads_check(4.0) is False
    assert eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'the lighter read loop is off (A35)%'")
    eng.client = _Reads([30.0, 30.0])  # fewer than three reads: no verdict, the mode stays
    assert eng.light_reads_check(5.0) is False
    old = [(time.time() - 3600, 20.0)] * 5  # an hour old: not read
    eng.client = _Reads([])
    eng.client.read_lat = old
    assert eng.light_reads_check(6.0) is False


def test_a35_the_client_keeps_its_last_64_read_times(world):  # noqa: F811
    cfg, store, sim, clock = world
    c = TournamentClient(cfg.tournament, transport=sim.transport(), api_key="k", sleep=lambda s: None)
    for _ in range(70):
        c.open_orders()
    assert len(c.read_lat) == 64 and all(s >= 0 for _t, s in c.read_lat)


def test_a35_positions_are_read_less_often_unless_a_fill_is_suspected(rworld):  # noqa: F811
    cfg, store, sim, clock, tmp = rworld
    reads = {}
    for light in (False, True):
        cfg.trading.light_reads_on = light
        eng = live_engine(cfg, store, sim, clock)
        n = [0]
        inner = eng.client.positions

        def counted(*a, _inner=inner, **k):
            n[0] += 1
            return _inner(*a, **k)

        eng.client.positions = counted
        if light:  # (the sim answers at once: the mode is set as a slow API would set it)
            eng.light_reads_check = lambda now, e=eng: (setattr(e, "_light", True), True)[1]
        run(eng, clock, 4, dt=40)  # four loops 40 s apart
        reads[light] = n[0]
    # each positions read is two GET /positions (the consistent snapshot); off: every loop (40 s > 30 s); light: every
    # 120 s - the first loop and the fourth
    assert reads == {False: 8, True: 4}, reads


def test_a35_one_batch_reconcile_a_loop_in_the_lighter_read_loop(world):  # noqa: F811
    cfg, store, sim, clock = world
    for light, want in ((False, 3), (True, 1)):
        inner = sim.transport()
        gets = []

        def handler(req, _inner=inner, _gets=gets):
            if req.method == "GET" and req.url.path.endswith("/orders"):
                _gets.append(1)
            return _inner.handle_request(req)

        wc = TournamentClient(cfg.tournament, transport=httpx.MockTransport(handler), api_key="k", allow_writes=True,
                              sleep=lambda s: None)
        from sigcup.executor import LiveExecutor

        ex = LiveExecutor(cfg, store, wc, clock=clock)
        ex.writes_per_loop = lambda: 20
        ex.light_reads = light
        cfg.trading.max_batch_orders = 2
        ex.execute(quotes(sim, 6, [0.01, 0.02, 0.03, 0.04, 0.05, 0.06]), {}, f"l{light}")
        assert len(gets) == want, (light, len(gets))  # three batches of two: three reads, or one at the loop's end
        assert state(store).get("mode") != "single"  # clean either way
        clock.t += 60
    assert json.dumps(state(store))
