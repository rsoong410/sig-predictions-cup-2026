import pytest

from sigcup.config import Config, ConfigError, load_config, validate
from sigcup.db import connect
from sigcup.engine import check_blackout
from sigcup.ratelimit import Bucket, RateLimiter
from sigcup.timeutil import parse_iso


class FakeTime:
    def __init__(self, t=1_000.0):
        self.t = t

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def test_bucket_refill(tmp_path):
    ft = FakeTime()
    rl = RateLimiter(connect(tmp_path / "r.db"), clock=ft, sleep=ft.sleep)
    b = Bucket.per_minute("x", 60, capacity=1)
    for _ in range(3):
        rl.acquire([b])
    assert ft.t - 1000 >= 2.0 - 1e-6


def test_all_buckets_must_have_tokens(tmp_path):
    ft = FakeTime()
    rl = RateLimiter(connect(tmp_path / "r.db"), clock=ft, sleep=ft.sleep)
    proc = Bucket.per_minute("p", 600, capacity=10)
    key = Bucket.per_minute("k", 60, capacity=1)
    rl.acquire([proc, key])
    rl.acquire([proc, key])  # key bucket empty -> wait ~1 s
    assert ft.t - 1000 >= 1.0 - 1e-6


def test_penalty_blocks_everyone(tmp_path):
    ft = FakeTime()
    db = tmp_path / "r.db"
    a = RateLimiter(connect(db), clock=ft, sleep=ft.sleep)
    b = RateLimiter(connect(db), clock=ft, sleep=ft.sleep)
    bucket = Bucket.per_minute("tsm:abc:reads", 90, 2)
    a.penalize(bucket.name, 60)
    b.acquire([bucket])
    assert ft.t - 1000 >= 60


def test_max_wait_raises(tmp_path):
    ft = FakeTime()
    rl = RateLimiter(connect(tmp_path / "r.db"), clock=ft, sleep=ft.sleep)
    rl.penalize("z", 100)
    with pytest.raises(TimeoutError):
        rl.acquire([Bucket("z", 1, 1)], max_wait=5)


def test_example_config_is_valid():
    from sigcup.config import PROJECT_ROOT

    cfg = load_config(PROJECT_ROOT / "config.example.toml")
    assert cfg.trading.live is False
    assert cfg.maker.s_pts == 3 and cfg.taker.t_pts == 4 and cfg.pairs.m_pts == 2 and cfg.risk.market_cap_pct == 5


def test_unknown_key_rejected(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text("[maker]\nspread = 3\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(p)


def test_read_shares_cannot_exceed_server_limit(tmp_path):
    # 10-02 add-on item 4: the key-wide bucket is the guarantee - shares may sum above 100 under a key-wide <= 100
    p = tmp_path / "c.toml"
    rl = "[tournament.ratelimit]\nreads_per_min = { observe = 80, engine = 40 }\n"
    p.write_text(rl + "global_reads_per_min = 80.0\n", encoding="utf-8")
    assert load_config(p).tournament.ratelimit.global_reads_per_min == 80.0
    p.write_text("[tournament.ratelimit]\nglobal_reads_per_min = 120.0\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(p)
    p.write_text(rl + "global_reads_per_min = 100.0\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(p)


def test_override_holds_every_process_lower_for_a_while(tmp_path):
    ft = FakeTime()
    db = tmp_path / "r.db"
    a = RateLimiter(connect(db), clock=ft, sleep=ft.sleep)
    b = RateLimiter(connect(db), clock=ft, sleep=ft.sleep)
    bucket = Bucket.per_minute("tsm:abc:reads", 90, 1)
    a.set_override(bucket.name, 50, 600)  # after a 429 (add-on item 4e)
    assert b.override(bucket.name) == (50.0, 1_600.0)
    t0 = ft.t
    for _ in range(6):
        b.acquire([bucket])
    assert ft.t - t0 >= 5 * 60 / 50 - 0.05  # 50/min, not 90/min
    ft.t += 600
    assert b.override(bucket.name) is None
    t1 = ft.t
    for _ in range(6):
        b.acquire([bucket])
    assert ft.t - t1 <= 5 * 60 / 90 + 0.05  # back to 90/min


def test_warnings_for_changed_brief_defaults_and_live():
    c = Config()
    c.maker.s_pts = 2
    c.trading.live = True
    w = validate(c)
    assert any("s_pts" in x for x in w) and any("LIVE" in x for x in w)


def test_missing_config_file_means_paper_defaults(tmp_path):
    cfg = load_config(tmp_path / "nope.toml")
    assert cfg.trading.live is False and cfg.source_path == ""


def test_api_key_from_env(monkeypatch):
    c = Config()
    monkeypatch.setenv("SIGCUP_API_KEY", "envkey")
    assert c.tournament.resolved_api_key() == "envkey"


def test_blackout_only_on_laptop_with_lead():
    c = Config()
    start = parse_iso("2026-10-02T02:10:00-05:00").timestamp()
    assert check_blackout(c, start + 60)[0] is True
    assert check_blackout(c, start - 200)[0] is True  # 5-minute lead
    assert check_blackout(c, start - 400)[0] is False
    end = parse_iso("2026-10-02T10:00:00-05:00").timestamp()
    assert check_blackout(c, end + 1)[0] is False
    c.general.host_role = "vps"
    assert check_blackout(c, start + 60)[0] is False
