"""Rehearsal of the DAY1 morning sequence through the real CLI entry point.

The tournament API is the simulator with the 237 real markets and SIG's real pre-open books; Kalshi
is a fake GET-only API serving the recorded quotes. Nothing touches the network, and a paper morning
must not write anything to the exchange.
"""

import httpx
import pytest

from sigcup import cli
from sigcup.app import App
from sigcup.demo import load_kalshi_events, load_public_markets, seed_from_snapshot
from sigcup.kalshi.reader import KalshiReader
from sigcup.tournament.client import TournamentClient
from sigcup.tournament.sim import SimExchange


@pytest.fixture
def morning(tmp_path, monkeypatch):
    sim = SimExchange()
    for m in load_public_markets():
        sim.add_market(m.market_id, m.exchange_id, m.title, m.category)
    seed_from_snapshot(sim)
    events = load_kalshi_events()
    k_markets = {m["ticker"]: m for e in events for m in e.get("markets") or []}
    kalshi_calls = []

    def kalshi_handler(req: httpx.Request) -> httpx.Response:
        kalshi_calls.append((req.method, req.url.path))
        assert req.method == "GET", "Kalshi is read-only"
        if req.url.path.endswith("/markets"):
            tickers = (req.url.params.get("tickers") or "").split(",")
            return httpx.Response(200, json={"markets": [k_markets[t] for t in tickers if t in k_markets], "cursor": ""})
        return httpx.Response(404, json={"error": "not in this fake"})

    cfgp = tmp_path / "config.toml"
    cfgp.write_text(
        "[general]\nhost_role = \"vps\"\n"
        f"db_path = \"{(tmp_path / 'sigcup.db').as_posix()}\"\nraw_db_path = \"{(tmp_path / 'raw.db').as_posix()}\"\n"
        "[tournament]\napi_key = \"test-key\"\n"
        f"[risk]\nstop_file = \"{(tmp_path / 'STOP').as_posix()}\"\n"
        f"[fv]\nmapping_file = \"{(tmp_path / 'mapping.csv').as_posix()}\"\n"
        f"overrides_file = \"{(tmp_path / 'overrides.csv').as_posix()}\"\n",
        encoding="utf-8")

    def tournament(self, *, allow_writes=False, allow_cancels=False, transport=None):
        if allow_writes and not self.cfg.trading.live:
            raise RuntimeError("refusing to build a write-enabled tournament client while trading.live = false")
        return TournamentClient(self.cfg.tournament, process=self.process, allow_writes=allow_writes,
                                allow_cancels=allow_cancels, transport=sim.transport(),
                                sleep=lambda s: None)

    def kalshi(self, transport=None):
        if "kalshi" not in self._clients:
            self._clients["kalshi"] = KalshiReader(self.cfg.kalshi, store=self.store,
                                                   transport=httpx.MockTransport(kalshi_handler))
        return self._clients["kalshi"]

    monkeypatch.setattr(App, "tournament", tournament)
    monkeypatch.setattr(App, "kalshi", kalshi)
    return sim, cfgp, tmp_path, kalshi_calls


def _run(cfgp, capsys, *args):
    cli.main(["--config", str(cfgp), *args])
    return capsys.readouterr().out


def test_day1_morning_sequence(morning, capsys):
    sim, cfgp, tmp, kalshi_calls = morning

    out = _run(cfgp, capsys, "map", "--markets", "api", "--kalshi", "fixture")  # 10:45
    assert "tournament markets from API: 237" in out and "coverage: 237 markets" in out
    assert "REVIEW  191" in out  # RI Governor independent: the one row that needs the user

    out = _run(cfgp, capsys, "check")  # 10:42 (re-run after map)
    assert "READY" in out and "NOT READY" not in out, out

    out = _run(cfgp, capsys, "selftest")
    assert "FAIL" not in out.replace("FAILS", "")

    _run(cfgp, capsys, "kalshi", "poll", "--once")  # 10:50 terminal 1
    assert kalshi_calls and all(m == "GET" for m, _ in kalshi_calls)

    out = _run(cfgp, capsys, "observe", "--now", "--cycles", "1")  # 10:50 terminal 2 (pre-open snapshot)
    assert "observe:" in out

    out = _run(cfgp, capsys, "fv")  # 10:55
    assert "Sen DE" in out

    out = _run(cfgp, capsys, "run", "--paper", "--once")  # 12:00
    assert '"mode": "paper"' in out

    out = _run(cfgp, capsys, "status")
    assert "mode: PAPER" in out and "engine" in out and "!! engine FAILING CLOSED" not in out

    out = _run(cfgp, capsys, "report")
    assert "intents" in out

    _run(cfgp, capsys, "stop", "--reason", "rehearsal")
    assert "STOP file present" in _run(cfgp, capsys, "status")
    _run(cfgp, capsys, "resume")
    assert "STOP file present" not in _run(cfgp, capsys, "status")

    writes = [c for c in sim.calls if c[0] != "GET"]
    placements = [c for c in writes if c[0] == "POST" and not c[1].endswith("/orders/cancel-all")]
    assert not placements, "a paper morning must not place anything on the exchange"
    assert [c[1] for c in writes] == ["/api/v1/orders/cancel-all"]  # only `stop`'s cancel-all (cancels only)
