"""Kalshi reader: read-only by construction, batched, never above 1 request/second."""

import json
import re
from pathlib import Path

import httpx
import pytest

from sigcup.config import ConfigError, KalshiCfg, load_config
from sigcup.db import Store, connect
from sigcup.kalshi.reader import KalshiReader, is_race_event
from sigcup.ratelimit import RateLimiter

PKG = Path(__file__).resolve().parent.parent / "sigcup" / "kalshi"


class FakeTime:
    def __init__(self, t=1_801_000_000.0):
        self.t = t

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def test_no_write_code_in_kalshi_package():
    src = "\n".join(p.read_text(encoding="utf-8") for p in PKG.glob("*.py"))
    for pat in (r"\.post\(", r"\.put\(", r"\.delete\(", r"\.patch\(", r'"POST"', r"'POST'", r"/portfolio/orders",
                r"create_order", r"cancel_order"):
        assert not re.search(pat, src), f"forbidden pattern {pat} in sigcup/kalshi"
    assert not hasattr(KalshiReader, "post")


def test_transport_sees_only_gets(tmp_path):
    methods = []

    def handler(req):
        methods.append(req.method)
        return httpx.Response(200, json={"markets": [], "cursor": ""})

    r = KalshiReader(KalshiCfg(), transport=httpx.MockTransport(handler))
    r.fetch_quotes(["A", "B"])
    assert methods == ["GET"]


def test_batching_and_storage(tmp_path):
    calls = []

    def handler(req):
        tickers = req.url.params["tickers"].split(",")
        calls.append(len(tickers))
        return httpx.Response(200, json={"markets": [
            {"ticker": t, "yes_bid_dollars": "0.40", "yes_ask_dollars": "0.42", "status": "active"} for t in tickers],
            "cursor": ""})

    store = Store.open(tmp_path / "k.db")
    ft = FakeTime()
    lim = RateLimiter(connect(tmp_path / "k.db"), clock=ft, sleep=ft.sleep)
    r = KalshiReader(KalshiCfg(batch_size=100), store=store, limiter=lim, transport=httpx.MockTransport(handler), clock=ft)
    q = r.fetch_quotes([f"T{i}" for i in range(250)])
    assert calls == [100, 100, 50] and len(q) == 250
    assert store.one("SELECT COUNT(*) c FROM k_latest")["c"] == 250
    assert ft.t - 1_801_000_000.0 >= 2.0  # three requests -> at least 2 s of spacing at 1 req/s


def test_never_more_than_one_request_per_second(tmp_path):
    ft = FakeTime()
    stamps = []

    def handler(req):
        stamps.append(ft.t)
        return httpx.Response(200, json={"markets": [], "cursor": ""})

    lim = RateLimiter(connect(tmp_path / "k.db"), clock=ft, sleep=ft.sleep)
    r = KalshiReader(KalshiCfg(), limiter=lim, transport=httpx.MockTransport(handler), clock=ft)
    for _ in range(10):
        r.fetch_quotes(["X"])
    gaps = [b - a for a, b in zip(stamps, stamps[1:])]
    assert min(gaps) >= 1.0 - 1e-6


def test_two_readers_share_one_budget(tmp_path):
    ft = FakeTime()
    stamps = []

    def handler(req):
        stamps.append(ft.t)
        return httpx.Response(200, json={"markets": [], "cursor": ""})

    db = tmp_path / "shared.db"
    r1 = KalshiReader(KalshiCfg(), limiter=RateLimiter(connect(db), clock=ft, sleep=ft.sleep),
                      transport=httpx.MockTransport(handler))
    r2 = KalshiReader(KalshiCfg(), limiter=RateLimiter(connect(db), clock=ft, sleep=ft.sleep),
                      transport=httpx.MockTransport(handler))
    for _ in range(4):
        r1.fetch_quotes(["X"])
        r2.fetch_quotes(["Y"])
    gaps = [b - a for a, b in zip(stamps, stamps[1:])]
    assert min(gaps) >= 1.0 - 1e-6


def test_config_rejects_more_than_1_rps(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text("[kalshi]\nrequests_per_second = 2.0\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(p)


def test_reader_clamps_rps_even_if_config_bypassed():
    r = KalshiReader(KalshiCfg(requests_per_second=5.0))
    assert r.bucket.rate_per_s == 1.0


def test_missing_key_file_falls_back_to_public_reads(tmp_path, monkeypatch):
    """10-01: a Windows key path pushed to the VPS must not crash-loop the poller; market data is public."""
    pytest.importorskip("cryptography")  # the optional kalshi-auth extra; without it the note names the missing module
    monkeypatch.delenv("SIGCUP_KALSHI_PRIVATE_KEY_PATH", raising=False)
    store = Store.open(tmp_path / "k.db")
    r = KalshiReader(KalshiCfg(key_id="kid", private_key_path=r"C:\nowhere\key.pem"), store=store)
    assert r.signer is None and r.auth_note == "public (key NOT loaded: FileNotFoundError)"
    assert store.one("SELECT COUNT(*) c FROM events_log WHERE msg LIKE 'Kalshi key not loaded%'")["c"] == 1


def test_key_path_env_overrides_config(tmp_path, monkeypatch):
    pytest.importorskip("cryptography")
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    pem = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    (tmp_path / "k.pem").write_bytes(pem)
    monkeypatch.setenv("SIGCUP_KALSHI_PRIVATE_KEY_PATH", str(tmp_path / "k.pem"))
    r = KalshiReader(KalshiCfg(key_id="kid", private_key_path=r"C:\laptop\path.pem"))
    assert r.signer is not None and r.auth_note == "signed with the read-only key"
    assert sorted(r.signer.headers("/trade-api/v2/markets")) == [
        "KALSHI-ACCESS-KEY", "KALSHI-ACCESS-SIGNATURE", "KALSHI-ACCESS-TIMESTAMP"]


def _ev(ticker, series, sub, rules="", cat="Elections"):
    return {"event_ticker": ticker, "series_ticker": series, "sub_title": sub, "category": cat,
            "markets": [{"rules_primary": rules}]}


def test_race_event_cycle_logic():
    assert is_race_event(_ev("SENATENC-26", "SENATENC", "In 2026"))
    assert not is_race_event(_ev("SENATENC-28", "SENATENC", "In 2028"))
    assert is_race_event(_ev("GOVPARTYKS-27", "GOVPARTYKS", "In 2027", "inaugurated ... pursuant to the 2026 election"))
    assert not is_race_event(_ev("GOVPARTYKY-27", "GOVPARTYKY", "In 2027", "pursuant to the 2027 election"))
    assert is_race_event(_ev("GOVPARTYNH-28", "GOVPARTYNH", "In 2026"))
    assert is_race_event(_ev("KXSENATELA-26NOV", "KXSENATELA", "In 2026"))
    assert is_race_event(_ev("CONTROLH-2026", "CONTROLH", "In 2026"))
    assert not is_race_event(_ev("KXMIDTERMMOV-KSGOVR", "KXMIDTERMMOV", "x"))
    assert not is_race_event(_ev("SENATENC-26", "SENATENC", "In 2026", cat="Sports"))


def test_discovery_follows_cursor_and_filters(tmp_path):
    pages = [
        {"events": [_ev("SENATENC-26", "SENATENC", "In 2026"), _ev("FOO-26", "FOO", "x")], "cursor": "c2"},
        {"events": [_ev("CONTROLS-2026", "CONTROLS", "In 2026")], "cursor": ""},
    ]
    seen = []

    def handler(req):
        seen.append(req.url.params.get("cursor"))
        return httpx.Response(200, json=pages[len(seen) - 1])

    store = Store.open(tmp_path / "d.db")
    r = KalshiReader(KalshiCfg(requests_per_second=1.0), store=store, transport=httpx.MockTransport(handler))
    r._last_request = -10
    evs = r.discover()
    assert [e["event_ticker"] for e in evs] == ["SENATENC-26", "CONTROLS-2026"]
    assert seen == [None, "c2"]
    assert store.one("SELECT COUNT(*) c FROM k_events")["c"] == 2


def test_quote_history_is_change_only(tmp_path):
    from sigcup.kalshi.reader import KQuote

    store = Store.open(tmp_path / "h.db")
    r = KalshiReader(KalshiCfg(), store=store)
    t = 1_801_000_000.0
    for i in range(5):  # unchanged quotes, one minute apart
        r.store_quotes([KQuote("X", t + 60 * i, 0.40, 0.42, 1, 1, 0.41, 0, 0, "active", None)])
    assert store.one("SELECT COUNT(*) c FROM k_quotes")["c"] == 1
    assert store.one("SELECT ts FROM k_latest WHERE ticker='X'")["ts"] == t + 240  # latest always updated
    r.store_quotes([KQuote("X", t + 300, 0.41, 0.43, 1, 1, 0.42, 0, 0, "active", None)])  # change
    r.store_quotes([KQuote("X", t + 960, 0.41, 0.43, 1, 1, 0.42, 0, 0, "active", None)])  # 10-min heartbeat
    assert store.one("SELECT COUNT(*) c FROM k_quotes")["c"] == 3
