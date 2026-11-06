"""The strategist's 13:0x (10-08): A35's lighter read loop acting at normal speed too - kit deploy/staged/a35n
(light_reads_slow_s = light_reads_fast_s = 0): on from the first loop with three reads, and no flapping at any median."""
import random

from test_a35_1007 import _Reads
from test_catcher_unwind import engine0


def test_a35n_at_zero_thresholds_the_light_loop_comes_on_at_normal_speed_and_never_flaps(cfg, tmp_path):
    eng = engine0(cfg, tmp_path)
    t = cfg.trading
    t.light_reads_on, t.light_reads_slow_s, t.light_reads_fast_s, t.light_positions_s = True, 0.0, 0.0, 30.0
    eng.client = _Reads([0.2] * 24)  # a normal-speed API: a 0.2 s median
    assert eng.light_reads_check(1.0) is True and eng.executor.light_reads is True
    rnd = random.Random(7)
    states = []
    for k in range(50):  # loops with medians between 0.1 and 0.3 s, and some with too few reads to judge
        n = rnd.choice([0, 2, 5, 24])
        eng.client = _Reads([round(rnd.uniform(0.1, 0.3), 3) for _ in range(n)])
        states.append(eng.light_reads_check(2.0 + k))
    assert all(states)  # on every loop
    assert len(eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'the lighter read loop is on (A35)%'")) == 1
    assert not eng.store.query("SELECT 1 x FROM events_log WHERE msg LIKE 'the lighter read loop is off (A35)%'")
    assert eng._light_hb["since"] == 1.0
    # as built (5 s on, 2 s off) the same API never turns it on
    eng2 = engine0(cfg, tmp_path / "b")
    t.light_reads_slow_s, t.light_reads_fast_s = 5.0, 2.0
    eng2.client = _Reads([0.2] * 24)
    assert eng2.light_reads_check(1.0) is False
