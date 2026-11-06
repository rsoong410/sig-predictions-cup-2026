"""CLI selftest and canary against the simulator (transport injected into the app's client factory)."""

import argparse
import time

import pytest

from sigcup import cli
from sigcup.app import App
from sigcup.tournament.client import TournamentClient
from sigcup.tournament.sim import ME, SimExchange


@pytest.fixture
def sim_app(tmp_path, monkeypatch):
    sim = SimExchange()
    for i in range(5):
        sim.add_market(str(100 + i), str(500 + i), f"Will the Democratic Party win the S{i} Senate?")
        sim.seed_quote(str(500 + i), 0.45, 0.55, size=100, owner="sig")
    cfgp = tmp_path / "c.toml"
    cfgp.write_text(
        f'[general]\nhost_role = "vps"\ndb_path = "{(tmp_path / "x.db").as_posix()}"\nraw_db_path = "{(tmp_path / "r.db").as_posix()}"\n'
        f'[tournament]\napi_key = "k"\n[risk]\nstop_file = "{(tmp_path / "STOP").as_posix()}"\n'
        f'[fv]\nmapping_file = "{(tmp_path / "m.csv").as_posix()}"\n',
        encoding="utf-8")

    def tournament(self, *, allow_writes=False, allow_cancels=False, transport=None):
        if allow_writes and not self.cfg.trading.live:
            raise RuntimeError("refusing")
        return TournamentClient(self.cfg.tournament, process=self.process, allow_writes=allow_writes,
                                allow_cancels=allow_cancels, transport=sim.transport(),
                                sleep=lambda s: None)

    monkeypatch.setattr(App, "tournament", tournament)
    return sim, cfgp, tmp_path


def test_selftest_runs_every_read(sim_app, capsys):
    sim, cfgp, _ = sim_app
    cli.main(["--config", str(cfgp), "selftest"])
    out = capsys.readouterr().out
    assert "OK   GET /markets (paged)" in out and "5 open markets" in out
    assert "FAIL" not in out
    assert all(c[0] == "GET" for c in sim.calls)


def test_canary_requires_live(sim_app):
    sim, cfgp, _ = sim_app
    with pytest.raises(SystemExit):
        cli.main(["--config", str(cfgp), "canary", "--yes"])
    assert not [c for c in sim.calls if c[0] != "GET"]


def _placed(sim):
    return [c for c in sim.calls if c[0] == "POST" and not c[1].endswith("/orders/cancel-all")]


def test_run_stays_paper_when_live_is_on_without_flag(sim_app, capsys):
    sim, cfgp, tmp = sim_app
    cfgp.write_text(cfgp.read_text(encoding="utf-8") + '[trading]\nlive = true\n', encoding="utf-8")
    cli.main(["--config", str(cfgp), "run", "--once"])
    out = capsys.readouterr().out
    assert "engine stays PAPER" in out and '"mode": "paper"' in out
    assert not _placed(sim)


def test_run_live_flag_needs_live_config(sim_app):
    sim, cfgp, tmp = sim_app
    with pytest.raises(SystemExit):
        cli.main(["--config", str(cfgp), "run", "--live", "--once"])
    assert not _placed(sim)


def test_run_live_needs_both(sim_app, capsys):
    sim, cfgp, tmp = sim_app
    cfgp.write_text(cfgp.read_text(encoding="utf-8") + '[trading]\nlive = true\n', encoding="utf-8")
    cli.main(["--config", str(cfgp), "run", "--live", "--once"])
    assert '"mode": "live"' in capsys.readouterr().out


def _resting_order(sim, cfgp):
    from sigcup.config import load_config
    from sigcup.tournament.models import OrderRequest

    cfg = load_config(cfgp)
    w = TournamentClient(cfg.tournament, allow_writes=True, transport=sim.transport(), sleep=lambda s: None)
    return w.place_order(OrderRequest("500", "yes", "buy", 3, 0.10))


def test_stop_cancels_live_orders_even_with_live_off(sim_app, capsys):
    sim, cfgp, tmp = sim_app
    _resting_order(sim, cfgp)  # e.g. left over from a manual trade, LIVE since switched back off
    assert [o for o in sim.orders.values() if o.owner == ME and o.open]
    cli.main(["--config", str(cfgp), "stop", "--reason", "test"])
    assert "1 order(s) cancelled" in capsys.readouterr().out
    assert not [o for o in sim.orders.values() if o.owner == ME and o.open]
    assert (tmp / "STOP").exists()


def test_cancel_command_one_market(sim_app, capsys):
    sim, cfgp, tmp = sim_app
    _resting_order(sim, cfgp)
    cli.main(["--config", str(cfgp), "cancel", "--market", "100"])
    assert "cancelled 1 order(s) in market 100" in capsys.readouterr().out
    assert not [o for o in sim.orders.values() if o.owner == ME and o.open]


def test_check_warns_when_live_is_on(sim_app, capsys, monkeypatch):
    sim, cfgp, tmp = sim_app

    class NoKalshi:  # `check` polls one Kalshi ticker: never touch the network in tests
        def fetch_quotes(self, tickers):
            return {}

    monkeypatch.setattr(App, "kalshi", lambda self, transport=None: NoKalshi())
    cfgp.write_text(cfgp.read_text(encoding="utf-8") + '[trading]\nlive = true\n', encoding="utf-8")
    cli.main(["--config", str(cfgp), "check"])
    assert "!! LIVE is true" in capsys.readouterr().out


def test_canary_places_reads_back_and_cancels(sim_app, capsys):
    sim, cfgp, tmp = sim_app
    cfgp.write_text(cfgp.read_text(encoding="utf-8") + '[trading]\nlive = true\n', encoding="utf-8")
    cli.main(["--config", str(cfgp), "canary", "--yes"])
    out = capsys.readouterr().out
    assert "resting orders" in out and "U13" in out and "still open: 0" in out
    assert "U15: our resting orders appeared" in out  # the simulator has no projection lag
    assert not [o for o in sim.orders.values() if o.owner == ME and o.open]
    assert sim.positions == {} or all(v == 0 for v in sim.positions.values())
