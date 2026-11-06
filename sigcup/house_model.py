"""House fair-value model: P(Democrat wins) for each tournament House seat from public ratings and 2024 results.

Paper / logging only (item E10, 10-01). Nothing here trades: tools/house_model_log.py compares the model with the
Kalshi mid where Kalshi's quote is wide and logs the disagreements, so you can decide later whether to quote off it.

Inputs: data/house_inputs.csv, one row per House seat in data/mapping.csv, read 2026-10-01 (source URLs per row):
* cook_rating (as of 2026-09-25), sabato_rating (as of 2026-09-29): Solid / Likely / Lean / Toss-up. Both publishers'
  own pages answer automated reads with a bot challenge, so they were read from 270toWin's mirror tables (which also
  carry the Solid seats) and checked seat by seat against Wikipedia's 2026 House ratings table (same dates): all agree.
* pres_2024_margin: Harris - Trump, % of all votes, on the 2026 lines (The Downballot's district calculations).
* house_2024_margin: (D - R) / all votes cast, from the state results pages on Wikipedia, filled only where the 2026
  lines are the 2024 lines and the race was contested. The 13 seats in AL, CA, FL, TN and TX were redrawn: their 2024
  result is kept in house_2024_margin_old_lines and not used. KY-04 (Massie unopposed) has none.
* incumbent_party: D / R when a sitting member is on the 2026 ballot in the seat, blank for an open seat (Wikipedia's
  2026 House elections page).
Ratings change a few times a week: refresh a cell by hand, with its *_as_of date.

The model, in log-odds (logit) space:

    logit P(D) = mean over raters of logit(RATING_P[rating])                    # what the raters say
               + BETA_PER_PT * clip(lean - typical_lean(ratings), +-DEV_CAP_PTS)  # the 2024 margins, a small tilt

* The ratings carry nearly all the weight: averaging the raters in log-odds means Cook "Lean D" + Sabato "Toss-up"
  gives 0.77, between the two (0.88 and 0.60).
* A rating has a direction and a Republican rating mirrors the Democratic one (Lean R = 1 - 0.88 = 0.12). The
  toss-up has none and is not 50/50: P(Dem) = 0.60 (the owner's 10-02 table). Tilt sits halfway between the toss-up
  and the lean of its own direction in log-odds (Tilt D 0.77, Tilt R 0.31), so the ladder stays monotonic.
* lean = the 2024 presidential margin, averaged (W_PRES) with the 2024 House margin when that House result is
  comparable: same lines, and the member who won it is running again (a departing member's personal vote does not
  carry over to the open seat, e.g. ME-02: Golden won by 0.7 in a Trump+9 seat).
* typical_lean = what a seat with the same ratings looks like this cycle (REF_LEAN_PTS). The raters already
  weighed partisanship against candidates and the national mood, so the margins only say whether this seat is more
  Democratic or more Republican than the seats they put in the same box. With a D-leaning 2026 environment the
  typical toss-up is Trump +5, and is not marked down for that.

All judgement calls are the constants below; tests/test_house_model.py checks the model is monotonic in both the
ratings and the margins and stays strictly inside (0, 1).
"""

from __future__ import annotations

import csv
import math
import re
from dataclasses import dataclass
from pathlib import Path

# ---------------------------------------------------------------------------------------------------------------
# The constants (every judgement call lives here)
# ---------------------------------------------------------------------------------------------------------------

# P(Democrat wins) when a rater puts the seat at this level toward the Democrats; a Republican rating mirrors it
# (P(D) = 1 - the value). The toss-up has no direction: its value is P(D) as it stands.
# 10-02 (the owner's four-day orders, item 14): Solid 0.995, Likely 0.96, Lean 0.88, Toss-up 0.60 for the
# Democrat. The toss-up is no longer symmetric: in this cycle's D-leaning environment the owner puts a toss-up
# at 60/40 for the Democrat.
# History: anchored first on the published record of Cook's ratings (J. E. Campbell, "The Accuracy of the Cook
# Report's Pre-Labor Day Ratings", 2010; 1984-2008: the favoured party won 99.8% of Solid, 94.9% of Likely and 85.7%
# of Lean races, toss-ups about 50/50) at Solid 0.99 / Likely 0.95 / Lean 0.85 / Toss-up 0.50; Solid 0.995 since
# 10-01 21:2x (the tournament grid's last tick).
# "Tilt" (Inside Elections only; no Cook or Sabato rating uses it) is not in this table: it sits halfway between the
# toss-up and the lean of its own direction in log-odds (Rating.logit): Tilt D 0.77, Tilt R 0.31.
GRID_LO, GRID_HI = 0.005, 0.995
RATING_P: dict[str, float] = {"solid": 0.995, "likely": 0.96, "lean": 0.88, "tossup": 0.60}

# The typical 2024 lean (points, D - R) of a seat with each rating this cycle: medians over all 435 seats, pooling
# Cook (2026-09-25) and Sabato (2026-09-29) ratings, of the same `lean` this model computes (presidential margin on
# the 2026 lines from The Downballot, averaged with the 2024 House margin from 270toWin's district data where that
# member runs again on unchanged lines). Computed 2026-10-01: Solid D +25.3, Likely D +4.2, Lean D 0.0,
# Toss-up -5.1, Lean R -11.4, Likely R -13.3, Solid R -26.4 (rounded here; tilts are interpolated). Revisit only if
# the map of ratings shifts a lot. They must not decrease from R to D (the monotonicity test checks that).
REF_LEAN_PTS: dict[str, float] = {
    "solid_d": 25.0, "likely_d": 4.0, "lean_d": 0.0, "tilt_d": -2.5, "tossup": -5.0,
    "tilt_r": -8.0, "lean_r": -11.0, "likely_r": -13.0, "solid_r": -26.0,
}

# Weight of the presidential margin when a comparable 2024 House margin exists (the rest goes to the House margin:
# it carries the member's own pull, e.g. PA-01 Fitzpatrick +12.8 in a Harris+0.3 seat).
W_PRES = 0.5

# Log-odds per point of lean above the box's typical lean. Between boxes the raters move about 1.6 in log-odds for
# ~5 points of lean (Toss-up at -5 -> Lean D at 0), i.e. ~0.3/pt; inside a box they have already weighed the lean
# against candidates and money, so the model keeps under a tenth of that. A toss-up 10 pts more Republican than the
# typical toss-up: 0.60 -> 0.53.
BETA_PER_PT = 0.03

# Cap on |lean - typical lean| (points): the margins move a seat by at most 0.45 in log-odds. Keeps uncontested or
# lopsided seats (MN-05 Harris+62) from swamping the term; the ratings already place them.
DEV_CAP_PTS = 15.0

LEVELS = ("solid", "likely", "lean", "tilt", "tossup")
_LEVEL_WORDS = {"solid": "solid", "safe": "solid", "likely": "likely", "lean": "lean", "leans": "lean",
                "leaning": "lean", "tilt": "tilt", "tilts": "tilt"}
_PARTY_WORDS = {"d": "D", "dem": "D", "dems": "D", "democrat": "D", "democratic": "D", "democrats": "D",
                "r": "R", "rep": "R", "gop": "R", "republican": "R", "republicans": "R"}


# ---------------------------------------------------------------------------------------------------------------
# Ratings
# ---------------------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Rating:
    level: str  # one of LEVELS
    party: str  # "D" / "R"; "" for a toss-up

    @property
    def key(self) -> str:
        return "tossup" if self.level == "tossup" else f"{self.level}_{self.party.lower()}"

    @property
    def logit(self) -> float:
        """Log-odds of a Democratic win implied by this rating alone: a toss-up is RATING_P['tossup'] (not 50/50
        since 10-02); a directional rating mirrors for the Republicans; a tilt sits halfway between the toss-up and
        the lean of its own direction."""
        if self.level == "tossup":
            return _logit(RATING_P["tossup"])
        if self.level == "tilt":
            return (_logit(RATING_P["tossup"]) + Rating("lean", self.party).logit) / 2.0
        x = _logit(RATING_P[self.level])
        return x if self.party == "D" else -x

    def __str__(self) -> str:
        return "Toss-up" if self.level == "tossup" else f"{self.level.capitalize()} {self.party}"


def parse_rating(text: str | None) -> Rating | None:
    """'Lean D', 'Leans Dem', 'Likely R', 'Safe Republican', 'Solid D', 'Toss-up', 'Tossup' -> Rating; blank -> None.
    Anything else raises ValueError (a typo in the hand-edited CSV should fail loudly, not vanish)."""
    if text is None or not text.strip():
        return None
    t = text.strip().lower()
    if re.fullmatch(r"toss[\s-]*up", t):
        return Rating("tossup", "")
    m = re.fullmatch(r"([a-z]+)[\s-]+([a-z]+)\.?", t)
    if m and m.group(1) in _LEVEL_WORDS and m.group(2) in _PARTY_WORDS:
        return Rating(_LEVEL_WORDS[m.group(1)], _PARTY_WORDS[m.group(2)])
    raise ValueError(f"unrecognised rating {text!r} (expected e.g. 'Lean D', 'Likely R', 'Solid D', 'Toss-up')")


# ---------------------------------------------------------------------------------------------------------------
# Seats and the model
# ---------------------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class SeatInputs:
    race_key: str  # HOUSE:PA-10 (mapping.csv's race_key)
    cook: Rating | None = None
    sabato: Rating | None = None
    pres_margin: float | None = None  # 2024 presidential, D - R points, on the 2026 lines
    house_margin: float | None = None  # 2024 House, D - R points; only where the 2026 lines are the 2024 lines
    incumbent_party: str = ""  # "D"/"R": a sitting member is on the 2026 ballot here; "" = open seat

    @property
    def ratings(self) -> list[Rating]:
        return [r for r in (self.cook, self.sabato) if r is not None]


@dataclass(frozen=True)
class SeatEstimate:
    race_key: str
    p_dem: float
    rating_logit: float  # mean of the raters' log-odds
    ref_lean: float  # typical lean of a seat with these ratings (points)
    lean: float | None  # this seat's lean (points); None = no margins, no tilt
    tilt: float  # log-odds added by the margins
    used_house: bool  # the 2024 House margin went into `lean`

    @property
    def p_rating(self) -> float:
        """What the ratings alone say."""
        return _sigmoid(self.rating_logit)


def seat_lean(seat: SeatInputs) -> tuple[float | None, bool]:
    """(lean in points D - R, whether the House margin was used). The 2024 House margin counts only when the member
    who won it is on the ballot again (house_margin is filled only for unchanged lines)."""
    use_house = seat.house_margin is not None and seat.incumbent_party in ("D", "R")
    if seat.pres_margin is None:
        return (seat.house_margin, True) if use_house else (None, False)
    if use_house:
        return W_PRES * seat.pres_margin + (1.0 - W_PRES) * seat.house_margin, True  # type: ignore[operator]
    return seat.pres_margin, False


def estimate(seat: SeatInputs) -> SeatEstimate | None:
    """The model's estimate, with its parts; None when the seat has no rating at all (no model value)."""
    ratings = seat.ratings
    if not ratings:
        return None
    base = sum(r.logit for r in ratings) / len(ratings)
    ref = sum(REF_LEAN_PTS[r.key] for r in ratings) / len(ratings)
    lean, used_house = seat_lean(seat)
    tilt = 0.0 if lean is None else BETA_PER_PT * max(-DEV_CAP_PTS, min(DEV_CAP_PTS, lean - ref))
    # inside the tournament's price grid (0.005-0.995): with Solid at 0.995 (10-01 21:2x) a Solid seat tilted
    # further would leave it
    p = min(GRID_HI, max(GRID_LO, _sigmoid(base + tilt)))
    return SeatEstimate(seat.race_key, p, base, ref, lean, tilt, used_house)


def p_dem(seat: SeatInputs) -> float | None:
    e = estimate(seat)
    return None if e is None else e.p_dem


def market_p(p_democrat: float, party: str) -> float:
    """The model's price for a tournament market's YES: the Democratic market is P(D), the Republican one 1 - P(D)
    (third-party chances are taken as nil in these 46 seats)."""
    if party == "D":
        return p_democrat
    if party == "R":
        return 1.0 - p_democrat
    raise ValueError(f"no House model price for party {party!r}")


# ---------------------------------------------------------------------------------------------------------------
# data/house_inputs.csv
# ---------------------------------------------------------------------------------------------------------------
def _num(v: str | None, what: str, where: str) -> float | None:
    v = (v or "").strip()
    if not v:
        return None
    try:
        return float(v)
    except ValueError:
        raise ValueError(f"{where}: {what} {v!r} is not a number") from None


def load_inputs(path: str | Path) -> dict[str, SeatInputs]:
    """race_key -> SeatInputs. Blank cells are gaps (the model works with what is there); malformed ones raise."""
    out: dict[str, SeatInputs] = {}
    with open(path, newline="", encoding="utf-8") as fh:
        for i, d in enumerate(csv.DictReader(fh), start=2):
            key = (d.get("race_key") or "").strip()
            if not key or key.startswith("#"):
                continue
            where = f"{Path(path).name} line {i} ({key})"
            try:
                cook, sabato = parse_rating(d.get("cook_rating")), parse_rating(d.get("sabato_rating"))
            except ValueError as e:
                raise ValueError(f"{where}: {e}") from None
            inc = (d.get("incumbent_party") or "").strip().upper()
            if inc not in ("", "D", "R"):
                raise ValueError(f"{where}: incumbent_party {inc!r} must be D, R or blank")
            if key in out:
                raise ValueError(f"{where}: duplicate race_key")
            out[key] = SeatInputs(key, cook, sabato, _num(d.get("pres_2024_margin"), "pres_2024_margin", where),
                                  _num(d.get("house_2024_margin"), "house_2024_margin", where), inc)
    return out


def _logit(p: float) -> float:
    return math.log(p / (1.0 - p))


def _sigmoid(x: float) -> float:
    return 1.0 / (1.0 + math.exp(-x))
