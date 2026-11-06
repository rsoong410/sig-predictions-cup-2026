"""The strategist's 10-11 21:1x item 1 (kit 208): a platform 5xx to the fail-closed tournament-wide cancel-all is tried
again 3 times, 10 s apart, each try logged; where every try is refused with a 5xx while the open orders are unreadable,
the engine halts as the breaker does (the day's pause and a breaker-trip line). No rule changes; 0 retries = as before."""
import types

from sigcup.config import Config
from sigcup.db import Store
from sigcup.executor import LiveExecutor
from sigcup.tournament.client import ApiError

NOW = 1_801_000_000.0


class _Client:
    allow_writes = True

    def __init__(self, fails, status=500):
        self.fails, self.status, self.calls = fails, status, 0

    def cancel_all(self, attempts=2, retries=1, **kw):
        self.calls += 1
        if self.calls <= self.fails:
            raise ApiError(self.status, "INTERNAL_ERROR", "boom")
        return 7


def _ex(tmp_path, client, retries=3):
    cfg = Config()
    cfg.general.db_path = str(tmp_path / "x.db")
    cfg.trading.live = True
    cfg.risk.cancel_all_5xx_retries, cfg.risk.cancel_all_retry_s = retries, 10.0
    store = Store.open(cfg.general.db_path, process="engine")
    ex = LiveExecutor(cfg, store, client, clock=lambda: NOW)
    slept: list[float] = []
    ex.sleep_fn = slept.append
    return ex, store, slept


def _lines(store, level):
    return [r["msg"] for r in store.query("SELECT msg FROM events_log WHERE level=? ORDER BY id", (level,))]


def test_fix208_four_5xx_tries_ten_seconds_apart_each_logged(tmp_path):
    cl = _Client(fails=99)
    ex, store, slept = _ex(tmp_path, cl)
    assert ex.cancel_everything() is False and ex.cancel_all_5xx is True
    assert cl.calls == 4 and slept == [10.0, 10.0, 10.0]
    assert _lines(store, "ERROR") == [
        "tournament-wide cancel-all failed (208: try 1 of 4; again in 10 s)",
        "tournament-wide cancel-all failed (208: try 2 of 4; again in 10 s)",
        "tournament-wide cancel-all failed (208: try 3 of 4; again in 10 s)",
        "tournament-wide cancel-all failed (208: try 4 of 4)"]


def test_fix208_confirmed_on_a_retry_and_no_retry_on_a_non_5xx(tmp_path):
    cl = _Client(fails=2)
    ex, store, slept = _ex(tmp_path, cl)
    assert ex.cancel_everything() is True and ex.cancel_all_5xx is False and slept == [10.0, 10.0]
    assert "cancel-all (tournament-wide) confirmed" in _lines(store, "WARN")
    cl2 = _Client(fails=99, status=429)
    ex2, store2, slept2 = _ex(tmp_path / "b", cl2)
    assert ex2.cancel_everything() is False and ex2.cancel_all_5xx is False and cl2.calls == 1 and slept2 == []


def test_fix208_off_is_as_before(tmp_path):
    cl = _Client(fails=99)
    ex, store, slept = _ex(tmp_path, cl, retries=0)
    assert ex.cancel_everything() is False and ex.cancel_all_5xx is False and cl.calls == 1 and slept == []
    assert _lines(store, "ERROR") == ["tournament-wide cancel-all failed"]
    assert Config().risk.cancel_all_5xx_retries == 0 and Config().risk.cancel_all_retry_s == 10.0


def test_fix208_the_engine_halts_as_the_breaker_does_when_every_try_is_refused(tmp_path):
    from sigcup.engine import Engine

    cfg = Config()
    cfg.risk.cancel_all_5xx_retries = 3
    logs, paused = [], []
    store = types.SimpleNamespace(log=lambda lvl, msg, **k: logs.append((lvl, msg)))
    risk = types.SimpleNamespace(pause_today=lambda why, now, mode: paused.append((why, now, mode)))

    def eng(ok, five):
        ex = types.SimpleNamespace(cancel_everything=lambda: ok, cancel_all_5xx=five)
        return types.SimpleNamespace(executor=ex, _blind_cancelled=False, store=store, risk=risk, cfg=cfg, mode="live")

    e = eng(False, True)
    Engine._blind_cancel(e, NOW)
    assert paused and paused[0][0].startswith("cancel-all breaker (208): the fail-closed tournament-wide cancel-all was "
                                              "refused with a 5xx 4 times, 10 s apart") and paused[0][1:] == (NOW, "live")
    assert logs[-1][0] == "ERROR" and logs[-1][1].endswith("- breaker trip") and not e._blind_cancelled
    import re  # (the alerts tool's BREAKER_SQL: msg LIKE '%breaker%trip%')
    assert re.search("breaker.*trip", logs[-1][1])
    # confirmed: as before, no halt
    paused.clear()
    e2 = eng(True, False)
    Engine._blind_cancel(e2, NOW)
    assert e2._blind_cancelled and not paused and logs[-1] == ("WARN", "orders unreadable: cancelled everything until they can be read")
    # refused, but not every try a 5xx (or 208 off): as before - tried again next loop, no halt
    e3 = eng(False, False)
    Engine._blind_cancel(e3, NOW)
    assert not paused and not e3._blind_cancelled
