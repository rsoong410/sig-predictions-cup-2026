"""Fair value: Kalshi mid, mapped into the tournament market's YES space.

Rules (from the brief):
* FV = Kalshi mid. Kalshi spread > 10 pts -> low confidence.
* Quote older than 10 min -> stale: the maker does not quote; the taker needs a wider threshold.
* No mapping -> no FV -> the market is skipped entirely.
* A manual override file supplies FV for Freeform/unmatched markets (or forces one).
Additional conservative flags (DECISIONS.md): one-sided Kalshi book and mapping
confidence < 0.9 also mark low confidence; a settled Kalshi market pins FV to 0/1.
"""

from __future__ import annotations

import csv
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import FvCfg
from .kalshi.reader import KQuote
from .mapping import MappingRow
from .prices import pts
from .timeutil import parse_iso


@dataclass
class FairValue:
    market_id: str
    fv: float | None
    bid: float | None = None  # Kalshi YES bid in tournament-YES space
    ask: float | None = None
    spread: float | None = None
    age_s: float | None = None
    confidence: str = "none"  # high | low | none
    stale: bool = False
    source: str = "none"  # kalshi | override | called | settled | none
    kalshi_ticker: str | None = None
    side_flip: bool = False
    flags: list[str] = field(default_factory=list)

    @property
    def has_fv(self) -> bool:
        return self.fv is not None and self.source != "none"

    @property
    def low_conf(self) -> bool:
        return self.confidence != "high"

    def as_dict(self) -> dict[str, Any]:
        return {
            "fv": self.fv,
            "bid": self.bid,
            "ask": self.ask,
            "spread": self.spread,
            "age_s": None if self.age_s is None else round(self.age_s, 1),
            "confidence": self.confidence,
            "stale": self.stale,
            "source": self.source,
            "kalshi_ticker": self.kalshi_ticker,
            "side_flip": self.side_flip,
            "flags": self.flags,
        }


@dataclass
class Override:
    market_id: str
    fv: float
    confidence: str = "high"
    expires_at: float | None = None
    note: str = ""


def load_overrides(path: str | Path) -> dict[str, Override]:
    """CSV: tournament_id, fv (0-1, or 0-100 meaning percent), confidence, expires_at (ISO, optional), note."""
    p = Path(path)
    if not p.exists():
        return {}
    out: dict[str, Override] = {}
    with open(p, newline="", encoding="utf-8") as fh:
        for d in csv.DictReader(fh):
            mid = (d.get("tournament_id") or "").strip()
            raw = (d.get("fv") or "").strip()
            if not mid or not raw or mid.startswith("#"):
                continue
            v = float(raw)
            if v > 1.0:
                v /= 100.0
            exp = parse_iso((d.get("expires_at") or "").strip() or None)
            conf = (d.get("confidence") or "high").strip().lower() or "high"
            out[mid] = Override(mid, min(max(v, 0.0), 1.0), conf if conf in ("high", "low") else "low",
                                exp.timestamp() if exp else None, (d.get("note") or "").strip())
    return out


def compute_fv(
    market_id: str,
    mapping: MappingRow | None,
    quote: KQuote | None,
    cfg: FvCfg,
    *,
    now: float | None = None,
    override: Override | None = None,
) -> FairValue:
    now = time.time() if now is None else now
    if override is not None and (override.expires_at is None or override.expires_at > now):
        return FairValue(market_id, override.fv, confidence=override.confidence, source="override",
                         age_s=0.0, flags=["override"] + ([override.note] if override.note else []))
    if mapping is None or not mapping.kalshi_ticker:
        return FairValue(market_id, None, flags=["no_mapping"])
    flip = bool(mapping.side_flip)
    fv = FairValue(market_id, None, kalshi_ticker=mapping.kalshi_ticker, side_flip=flip)
    if quote is None:
        fv.flags.append("no_quote")
        return fv

    fv.age_s = max(0.0, now - quote.ts)
    fv.stale = fv.age_s > cfg.stale_after_s

    # Settled on Kalshi -> pin.
    if quote.result in ("yes", "no"):
        v = 1.0 if quote.result == "yes" else 0.0
        fv.fv = 1.0 - v if flip else v
        fv.confidence, fv.source = "high", "settled"
        fv.flags.append(f"kalshi_result_{quote.result}")
        return fv

    bid, ask = quote.yes_bid, quote.yes_ask
    if flip:
        bid, ask = (None if ask is None else 1.0 - ask), (None if bid is None else 1.0 - bid)
    fv.bid, fv.ask = bid, ask
    low = False
    if bid is not None and ask is not None:
        fv.fv = (bid + ask) / 2.0
        fv.spread = ask - bid
        if fv.spread > pts(cfg.low_conf_spread_pts) + 1e-9:
            low = True
            fv.flags.append("wide_spread")
    else:
        last = quote.last
        if last is not None and flip:
            last = 1.0 - last
        one = bid if bid is not None else ask
        if one is None and last is None:
            fv.flags.append("empty_book")
            return fv
        if one is not None and last is not None:
            # last is only plausible if it is on the right side of the only quote
            ok = (bid is not None and last >= bid) or (ask is not None and last <= ask)
            fv.fv = last if ok else one
        else:
            fv.fv = one if one is not None else last
        low = True
        fv.flags.append("one_sided")
    if isinstance(mapping.confidence, float) and mapping.confidence < 0.9:
        low = True
        fv.flags.append("mapping_conf")
    if quote.status not in (None, "active", "open"):
        low = True
        fv.flags.append(f"kalshi_status_{quote.status}")
    if fv.stale:
        fv.flags.append("stale")
    fv.confidence = "low" if low else "high"
    fv.source = "kalshi"
    return fv
