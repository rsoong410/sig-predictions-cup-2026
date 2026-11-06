import pytest

from sigcup.config import FvCfg
from sigcup.fv import Override, compute_fv, load_overrides
from sigcup.kalshi.reader import KQuote, parse_market_quote
from sigcup.mapping import MappingRow

NOW = 1_800_000_000.0


def q(bid, ask, ts=NOW - 30, last=None, status="active", result=None):
    return KQuote("K-1", ts, bid, ask, 100, 100, last, 0, 0, status, result)


def row(flip=0, conf=1.0):
    return MappingRow("1", "t", kalshi_ticker="K-1", confidence=conf, side_flip=flip)


def test_mid():
    fv = compute_fv("1", row(), q(0.58, 0.62), FvCfg(), now=NOW)
    assert fv.fv == pytest.approx(0.60) and fv.confidence == "high" and not fv.stale
    assert fv.spread == pytest.approx(0.04) and fv.age_s == pytest.approx(30)


def test_flip():
    fv = compute_fv("1", row(flip=1), q(0.58, 0.62), FvCfg(), now=NOW)
    assert fv.fv == pytest.approx(0.40)
    assert fv.bid == pytest.approx(0.38) and fv.ask == pytest.approx(0.42)


def test_wide_spread_low_conf():
    fv = compute_fv("1", row(), q(0.40, 0.55), FvCfg(), now=NOW)
    assert fv.confidence == "low" and "wide_spread" in fv.flags
    fv = compute_fv("1", row(), q(0.40, 0.50), FvCfg(), now=NOW)  # exactly 10 pts is not > 10
    assert fv.confidence == "high"


def test_stale_after_10_min():
    fv = compute_fv("1", row(), q(0.58, 0.62, ts=NOW - 601), FvCfg(), now=NOW)
    assert fv.stale and fv.fv == pytest.approx(0.60)
    assert not compute_fv("1", row(), q(0.58, 0.62, ts=NOW - 599), FvCfg(), now=NOW).stale


def test_no_mapping_no_fv():
    fv = compute_fv("1", None, q(0.58, 0.62), FvCfg(), now=NOW)
    assert fv.fv is None and not fv.has_fv and "no_mapping" in fv.flags


def test_no_quote():
    fv = compute_fv("1", row(), None, FvCfg(), now=NOW)
    assert not fv.has_fv and "no_quote" in fv.flags


def test_one_sided_is_low_conf():
    fv = compute_fv("1", row(), q(0.97, None), FvCfg(), now=NOW)
    assert fv.fv == pytest.approx(0.97) and fv.confidence == "low" and "one_sided" in fv.flags
    fv = compute_fv("1", row(), q(0.97, None, last=0.985), FvCfg(), now=NOW)
    assert fv.fv == pytest.approx(0.985)


def test_mapping_confidence_below_090_is_low_conf():
    assert compute_fv("1", row(conf=0.85), q(0.58, 0.62), FvCfg(), now=NOW).confidence == "low"


def test_settled_pins():
    fv = compute_fv("1", row(), q(None, None, result="yes"), FvCfg(), now=NOW)
    assert fv.fv == 1.0 and fv.source == "settled"
    fv = compute_fv("1", row(flip=1), q(None, None, result="yes"), FvCfg(), now=NOW)
    assert fv.fv == 0.0


def test_override_wins_and_expires(tmp_path):
    ov = Override("1", 0.33, "low", NOW + 10)
    fv = compute_fv("1", None, None, FvCfg(), now=NOW, override=ov)
    assert fv.fv == 0.33 and fv.source == "override" and fv.confidence == "low"
    expired = Override("1", 0.33, "low", NOW - 10)
    assert compute_fv("1", None, None, FvCfg(), now=NOW, override=expired).fv is None


def test_override_file(tmp_path):
    p = tmp_path / "ov.csv"
    p.write_text("tournament_id,fv,confidence,expires_at,note\n151,91.5,high,,chamber\n152,0.085,low,2030-01-01T00:00:00Z,x\n",
                 encoding="utf-8")
    ov = load_overrides(p)
    assert ov["151"].fv == pytest.approx(0.915) and ov["152"].confidence == "low" and ov["152"].expires_at


def test_parse_kalshi_dollar_fields():
    m = {"ticker": "X", "yes_bid_dollars": "0.9410", "yes_ask_dollars": "0.9450", "yes_bid_size_fp": "2488.80",
         "yes_ask_size_fp": "22407.95", "last_price_dollars": "0.9460", "status": "active", "result": "",
         "yes_bid": None, "yes_ask": None}
    k = parse_market_quote(m, NOW)
    assert k.yes_bid == pytest.approx(0.941) and k.yes_ask == pytest.approx(0.945) and k.result is None
    assert k.bid_size == pytest.approx(2488.8)


def test_parse_kalshi_empty_sides():
    k = parse_market_quote({"ticker": "X", "yes_bid_dollars": "0.0000", "yes_ask_dollars": "1.0000"}, NOW)
    assert k.yes_bid is None and k.yes_ask is None
    k = parse_market_quote({"ticker": "X", "yes_bid": 41, "yes_ask": 45}, NOW)  # legacy cents
    assert k.yes_bid == pytest.approx(0.41)
