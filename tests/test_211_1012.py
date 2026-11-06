"""The strategist's 10-12 12:3x item 2 (211, the 1072 join fix): a join 193 holds left the dump list (join_blocked), so 209's
unwind.dead_cash_dump_h_by_market 0 never reached it and 193 kept it by its other ways (1072 until its 10:56 fill). With
the fix a market whose dump hours are off is not blocked by 193's record: it stays on the list, its dump stock rests its
thirds outside 193, and a fixed exit or a ticket still blocks it."""
from test_hold_1011 import SIX, _ms, _setup


def test_211_a_join_193_had_stays_on_the_list_where_its_dump_hours_are_off(cfg, tmp_path):
    eng, c, u, now = _setup(cfg, tmp_path, pin=("C",))
    c.dump_join_level_cash = {"C": 300.0}
    eng._dead_cash = {"C": [[0.13, 10**9]]}  # (193 had it)
    eng._dump_c = None
    assert "C" in eng.join_blocked() and "C" not in eng.dump_markets(now)  # (as before: off the list while 193 holds it)
    u.dead_cash_dump_h_by_market = {"C": 0.0}  # (209: 193 off it)
    eng._dump_c = None
    assert "C" not in eng.join_blocked() and "C" in eng.dump_markets(now + 1)
    assert eng.dump_exit_levels({"mC": _ms()}, now + 1) == {"C": SIX}  # (its dump stock rests its thirds)
    u.dead_cash_dump_h_by_market = {"C": 48.0}  # (dump hours on: 193's record blocks it, as before)
    eng._dump_c = None
    assert "C" in eng.join_blocked() and "C" not in eng.dump_markets(now + 2)
    u.dead_cash_dump_h_by_market = {"C": 0.0}
    u.fixed_exits = {"C": [[0.3, 1_000]]}  # (a fixed exit still blocks it)
    eng._dump_c = None
    assert "C" in eng.join_blocked() and "C" not in eng.dump_markets(now + 3)
    u.fixed_exits, u.dead_cash_dump_h_by_market, c.dump_join_level_cash = {}, {}, {}


def test_211_the_first_loop_reads_193s_kv_record_and_lets_an_off_join_stay(cfg, tmp_path):
    import json

    eng, c, u, now = _setup(cfg, tmp_path, pin=("C",))
    c.dump_join_level_cash = {"C": 300.0}
    u.dead_cash_dump_h_by_market = {"C": 0.0}
    eng.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('dead_cash', ?, ?)",
                      (json.dumps({"mk": {"C": {"side": "YES", "px": 0.115}}}), now))
    eng.__dict__.pop("_dead_cash", None)  # (a first loop: no record in memory - kv's is read)
    eng._dump_c = None
    assert "C" not in eng.join_blocked() and "C" in eng.dump_markets(now)
    u.dead_cash_dump_h_by_market, c.dump_join_level_cash = {}, {}
