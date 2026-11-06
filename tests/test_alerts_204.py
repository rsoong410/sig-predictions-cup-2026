"""204 (the strategist's 10-09 19:5x): alerts.py pushes only halts, breakers, services down and tripwires (critical,
never capped), bids-off and off lines and the 07:30 heartbeat (150 a day); a failed push backs off 1-2-4-8-16-30 min
and is dropped 3 h after its first failure; the dry run reads events_log only and writes nothing."""

import io
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import alerts  # noqa: E402

GATE = "touch ladder: 908 offers only - its own-size score -1,234 under -100 (B4)"
TEST = "touch ladder: 908 fails its 2 h sales test - 53 sold against 17,875 bought; bids paused 2 h"


def test_what_is_pushed():
    assert alerts.push_class("x18:1", f"LADDER: {GATE}") is None  # (the old line's form: not pushed)
    assert alerts.push_class("x18:2", "TRIPWIRE: touch ladder tripwire: score -9,000 - the ladder is off") == "critical"
    assert alerts.push_class("x18:3", "BIDS OFF: touch ladder bids off: score -5,000 after 7.0 h") == "capped"
    assert alerts.push_class("x18:4", "OFF: coverage off: its orders go") == "capped"
    for line in ("HALT: trading paused - x", "BREAKER: edge breaker tripped", "DOWN: sigcup-engine is failed for 6 min",
                 "DOWN: engine heartbeat 31 min old (status ok)"):
        assert alerts.push_class("k", line) == "critical"
    assert alerts.push_class("hb:2026-10-10", "07:30 heartbeat: ...") == "capped"
    for line in ("FILLS: fills feed frozen", "CHEAP-SIDE: held stock 41.0% passed 40%", "CASH: free cash under 100",
                 "RATE LIMIT: the platform answered 429", "FEED: the realtime feed is back"):
        assert alerts.push_class("k", line) is None
    assert alerts.x18_kind("mid catcher tripwire: x - its entries are stopped") == "TRIPWIRE"
    assert alerts.x18_kind("touch ladder bids off: y") == "BIDS OFF"


def _db(path, rows):
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE events_log (id INTEGER PRIMARY KEY, ts REAL, level TEXT, msg TEXT, data TEXT)")
    con.execute("CREATE TABLE daily (day TEXT, paused INTEGER, pause_reason TEXT)")
    con.execute("CREATE TABLE heartbeats (process TEXT PRIMARY KEY, ts REAL, status TEXT, detail TEXT)")
    con.executemany("INSERT INTO events_log (ts, level, msg, data) VALUES (?, ?, ?, ?)", rows)
    con.commit()
    con.close()


def test_the_sql_leaves_the_gate_and_test_lines_out(tmp_path):
    t = 1_791_590_400.0
    _db(tmp_path / "s.db", [(t - 60, "INFO", GATE, None), (t - 50, "INFO", TEST, None),
                            (t - 40, "WARN", "touch ladder tripwire: score -9,000 - the ladder is off", None),
                            (t - 30, "WARN", "touch ladder bids off: score -5,000 after 7.0 h (realized +1)", None),
                            (t - 20, "WARN", "standing ladder tripwire: x - its entries are stopped", None),
                            (t - 10, "INFO", "touch ladder: the engine loop averages 3.0 s", None),
                            (t - 5, "WARN", "fills feed frozen 12 min", None)])
    con = sqlite3.connect(str(tmp_path / "s.db"))
    con.row_factory = sqlite3.Row
    got = [r["msg"] for r in con.execute(alerts.X18_SQL, (t - 3600,))]
    assert got == ["touch ladder tripwire: score -9,000 - the ladder is off",
                   "touch ladder bids off: score -5,000 after 7.0 h (realized +1)",
                   "standing ladder tripwire: x - its entries are stopped"]
    old = [r["msg"] for r in con.execute(alerts.OLD_X18_SQL, (t - 3600,))]
    assert GATE in old and TEST in old and len(old) == 5  # (before 204: the gate and test lines were pushed)


def test_a_failed_push_backs_off_and_is_dropped_after_3_h(tmp_path, monkeypatch):
    monkeypatch.setattr(alerts, "LOG", tmp_path / "alerts.log")
    tries = []

    def fail(line, pri):
        tries.append(line)
        return "URLError"

    st, t0 = {}, 1_791_590_400.0
    ev = [("x18:7", "TRIPWIRE: touch ladder tripwire: x", "high")]
    alerts.send_events(ev, st, t0, {"x18:7"}, post_fn=fail)
    assert len(tries) == 1 and st["retry"]["x18:7"] == [1, t0 + 60, t0]
    waits = []
    while "x18:7" in st["retry"]:
        nxt = st["retry"]["x18:7"][1]
        n = len(tries)
        alerts.send_events(ev, st, nxt - 1, {"x18:7"}, post_fn=fail)  # (not due yet: not tried)
        assert len(tries) == n
        if "x18:7" not in st["retry"]:
            break
        alerts.send_events(ev, st, nxt, {"x18:7"}, post_fn=fail)
        assert len(tries) == n + 1
        if "x18:7" in st["retry"]:
            waits.append(round((st["retry"]["x18:7"][1] - nxt) / 60))
    assert waits == [2, 4, 8, 16, 30, 30, 30, 30, 30]
    assert st["dropped"]["x18:7"] - t0 >= 3 * 3600 and len(tries) == 10
    log = (tmp_path / "alerts.log").read_text(encoding="utf-8")
    assert "(push failed: URLError; backing off 1 min, try 1; dropped 3 h after its first failure)" in log
    assert "(push failed: URLError; backing off 30 min, try 10; dropped 3 h after its first failure)" in log
    assert "(push dropped: 10 tries failed over 3 h; TRIPWIRE: touch ladder tripwire: x)" in log
    alerts.send_events(ev, st, t0 + 4 * 3600, {"x18:7"}, post_fn=lambda line, pri: tries.append(line))
    assert len(tries) == 10 and "x18:7" not in st["sent"]  # (dropped stays dropped while it stands)
    alerts.send_events([], st, t0 + 5 * 3600, set(), post_fn=fail)
    assert st["dropped"] == {} and st["sent"] == {} and st["retry"] == {}


def test_one_failure_a_run_critical_first(tmp_path, monkeypatch):
    monkeypatch.setattr(alerts, "LOG", tmp_path / "alerts.log")
    tries = []
    st, t0 = {}, 1_791_590_400.0
    ev = [("x18:8", "BIDS OFF: touch ladder bids off: y", "high"), ("x18:7", "TRIPWIRE: touch ladder tripwire: x", "high")]
    alerts.send_events(ev, st, t0, {"x18:7", "x18:8"}, post_fn=lambda line, pri: tries.append(line) or "URLError")
    assert tries == ["TRIPWIRE: touch ladder tripwire: x"] and list(st["retry"]) == ["x18:7"]
    alerts.send_events(ev, st, t0 + 30, {"x18:7", "x18:8"}, post_fn=lambda line, pri: tries.append(line))
    assert tries[-1] == "BIDS OFF: touch ladder bids off: y" and "x18:8" in st["sent"]  # (the tripwire backs off)
    alerts.send_events(ev, st, t0 + 60, {"x18:7", "x18:8"}, post_fn=lambda line, pri: tries.append(line))
    assert tries[-1].startswith("TRIPWIRE") and "x18:7" in st["sent"] and st["retry"] == {}


def test_the_daily_cap_on_non_critical_pushes(tmp_path, monkeypatch):
    monkeypatch.setattr(alerts, "LOG", tmp_path / "alerts.log")
    sent = []
    st, t = {}, 1_791_590_400.0  # 10-10 00:00 UTC
    ev = [(f"x18:{i}", f"BIDS OFF: touch ladder bids off: {i}", "high") for i in range(160)]
    ev.append(("x18:999", "TRIPWIRE: coverage tripwire: x", "high"))
    alerts.send_events(ev, st, t + 60, {k for k, _l, _p in ev}, post_fn=lambda line, pri: sent.append(line))
    assert len(sent) == alerts.DAY_CAP + 1 and sent[0].startswith("TRIPWIRE")
    assert st["day"] == {"d": "2026-10-10", "critical": 1, "capped": 150}
    log = (tmp_path / "alerts.log").read_text(encoding="utf-8")
    assert log.count("(not pushed: the day's 150 non-critical pushes are used;") == 10
    assert "(pushed today since 19:00 CT: 151 - critical 1, non-critical 150 of 150)" in log
    ev2 = [("down:sigcup-engine", "DOWN: sigcup-engine is failed for 6 min", "high"), ("x18:1000", "OFF: coverage off: z", "high")]
    alerts.send_events(ev2, st, t + 120, {k for k, _l, _p in ev2}, post_fn=lambda line, pri: sent.append(line))
    assert sent[-1].startswith("DOWN") and st["day"]["critical"] == 2  # critical: never capped
    assert "x18:1000" in st["sent"] and sent[-1].startswith("DOWN")  # (over the cap: logged, not pushed, not retried)
    ev3 = [("x18:1001", "OFF: coverage off: w", "high")]
    alerts.send_events(ev3, st, t + 86400, {"x18:1001"}, post_fn=lambda line, pri: sent.append(line))
    assert sent[-1] == "OFF: coverage off: w" and st["day"] == {"d": "2026-10-11", "critical": 0, "capped": 1}


def test_the_dry_run_counts_and_writes_nothing(tmp_path, monkeypatch):
    t = 1_791_590_400.0
    rows = [(t - 3600 * h - m, "INFO", GATE.replace("908", str(900 + m)), None) for h in range(24) for m in range(9)]
    rows += [(t - 7200, "WARN", "touch ladder tripwire: score -9,000 - the ladder is off", None),
             (t - 7000, "WARN", "mid catcher tripwire: y - its entries are stopped", None),
             (t - 5000, "WARN", "touch ladder bids off: score -5,000 after 7.0 h", None),
             (t - 4000, "WARN", "edge breaker tripped: z", None),
             (t - 90000, "WARN", "touch ladder tripwire: older than the window", None)]
    _db(tmp_path / "s.db", rows)
    monkeypatch.setattr(alerts, "DB", str(tmp_path / "s.db"))
    monkeypatch.setattr(alerts, "LOG", tmp_path / "alerts.log")
    monkeypatch.setattr(alerts, "STATE", tmp_path / "alerts_state.json")
    monkeypatch.setattr(alerts, "SERVICES", [])
    out = io.StringIO()
    res = alerts.dry_run(24.0, t=t, out=out)
    assert res["critical"] == 3 and res["pushed"] == 5  # 2 tripwires, the breaker; bids off; one 07:30 heartbeat
    assert res["old"] == 24 * 9 + 2 + 1 + 1  # (before 204: every gate line, the ladder's tripwire and bids off, the breaker)
    txt = out.getvalue()
    assert "pushes as built (204): 5 - critical 3, non-critical 2" in txt
    assert "touch ladder: # offers only - its own-size score # under # (B#)" in txt.replace("-#", "#")
    assert not (tmp_path / "alerts.log").exists() and not (tmp_path / "alerts_state.json").exists()


def test_main_pushes_the_tripwire_not_the_gate_lines(tmp_path, monkeypatch):
    import json
    import time as _t

    t = _t.time()
    _db(tmp_path / "s.db", [(t - 120, "INFO", GATE, None), (t - 60, "WARN", "coverage tripwire: x - its entries are stopped", None)])
    con = sqlite3.connect(str(tmp_path / "s.db"))
    con.execute("CREATE TABLE t_portfolio (ts REAL, cash REAL, account_value REAL)")
    con.commit()
    con.close()
    monkeypatch.setattr(alerts, "DB", str(tmp_path / "s.db"))
    monkeypatch.setattr(alerts, "LOG", tmp_path / "alerts.log")
    monkeypatch.setattr(alerts, "STATE", tmp_path / "alerts_state.json")
    monkeypatch.setattr(alerts, "SERVICES", [])
    monkeypatch.delenv("SIGCUP_PUSH_TOPIC", raising=False)
    assert alerts.main() == 0
    log = (tmp_path / "alerts.log").read_text(encoding="utf-8")
    assert "TRIPWIRE: coverage tripwire: x" in log and "offers only" not in log
    st = json.loads((tmp_path / "alerts_state.json").read_text(encoding="utf-8"))
    assert st["day"]["critical"] == 1 and any(k.startswith("x18:") for k in st["sent"])
    assert alerts.main() == 0  # (sent once)
    assert (tmp_path / "alerts.log").read_text(encoding="utf-8").count("TRIPWIRE: coverage tripwire: x") == 1


def test_post_stays_true_false_for_push_send(tmp_path, monkeypatch, capsys):
    """B's /tmp/push_send.sh (its own and the rule C guard's pushes) runs `print("sent" if alerts.post(<text>) else
    "failed")`: post() stays True / False and logs its own failure line, as before 204; send_events uses push()."""
    import urllib.error

    monkeypatch.setattr(alerts, "LOG", tmp_path / "alerts.log")
    monkeypatch.setenv("SIGCUP_PUSH_TOPIC", "https://example.invalid/topic")

    class Ok:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def boom(req, timeout=10):
        raise urllib.error.URLError("blocked")

    monkeypatch.setattr(alerts.urllib.request, "urlopen", lambda req, timeout=10: Ok())
    print("sent" if alerts.post("[B] status, first half") else "failed")
    assert alerts.push("x") is None
    monkeypatch.setattr(alerts.urllib.request, "urlopen", boom)
    print("sent" if alerts.post("[B] status, second half") else "failed")
    assert alerts.push("y") == "URLError"
    assert capsys.readouterr().out.split() == ["sent", "failed"]
    log = (tmp_path / "alerts.log").read_text(encoding="utf-8")
    assert log.count("(push failed: URLError; retried next minute)") == 1  # (post's own line; push() leaves it to send_events)
    monkeypatch.delenv("SIGCUP_PUSH_TOPIC")
    assert alerts.post("no topic: logged only") is True
