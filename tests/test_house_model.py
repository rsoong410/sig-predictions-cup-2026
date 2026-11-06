"""House fair-value model (sigcup/house_model.py): paper only."""

import itertools

import pytest

from sigcup import house_model as hm
from sigcup.house_model import Rating, SeatInputs, estimate, load_inputs, parse_rating

NOW = 1_790_000_000.0
# every rating a rater can give, from most Republican to most Democratic
LADDER = [Rating("solid", "R"), Rating("likely", "R"), Rating("lean", "R"), Rating("tilt", "R"), Rating("tossup", ""),
          Rating("tilt", "D"), Rating("lean", "D"), Rating("likely", "D"), Rating("solid", "D")]
MARGINS = [-100.0, -40.0, -26.0, -15.0, -9.5, -5.0, -1.0, 0.0, 0.3, 4.0, 12.0, 25.0, 61.9, 100.0]


def p(cook, sabato, pres=None, house=None, inc=""):
    return estimate(SeatInputs("HOUSE:XX-01", cook, sabato, pres, house, inc)).p_dem


# ------------------------------------------------------------------------------------------------- the model
def test_parse_rating_variants():
    assert parse_rating("Lean D") == Rating("lean", "D") == parse_rating("Leans Dem") == parse_rating("lean democratic")
    assert parse_rating("Safe R") == Rating("solid", "R") == parse_rating("Solid Republican")
    assert parse_rating("Toss-up") == parse_rating("Tossup") == parse_rating("toss up") == Rating("tossup", "")
    assert parse_rating("") is None and parse_rating(None) is None
    with pytest.raises(ValueError):
        parse_rating("Lean Purple")
    with pytest.raises(ValueError):
        parse_rating("Probably D")


def test_ratings_alone_give_the_table():
    # the owner's 10-02 table (item 14): P(Dem) for a rating toward the Democrats; a Republican rating mirrors it
    assert hm.RATING_P == {"solid": 0.995, "likely": 0.96, "lean": 0.88, "tossup": 0.60}
    assert p(Rating("lean", "D"), None) == pytest.approx(hm.RATING_P["lean"])
    assert p(Rating("likely", "R"), Rating("likely", "R")) == pytest.approx(1 - hm.RATING_P["likely"])
    assert p(Rating("solid", "R"), None) == pytest.approx(1 - hm.RATING_P["solid"])
    # the toss-up has no direction and is not 50/50 any more: P(Dem) = 0.60
    assert p(Rating("tossup", ""), Rating("tossup", "")) == pytest.approx(0.60)
    # two raters average in log-odds: Lean D + Toss-up sits between them, Lean D + Lean R is a coin flip
    assert hm.RATING_P["tossup"] < p(Rating("lean", "D"), Rating("tossup", "")) < hm.RATING_P["lean"]
    assert p(Rating("lean", "D"), Rating("lean", "R")) == pytest.approx(0.5)
    assert estimate(SeatInputs("HOUSE:XX-01")) is None  # no rating, no model value


def test_tilt_sits_halfway_between_tossup_and_lean_on_each_side():
    lg = hm._logit
    tilt_d, tilt_r = Rating("tilt", "D").logit, Rating("tilt", "R").logit
    assert tilt_d == pytest.approx((lg(hm.RATING_P["tossup"]) + lg(hm.RATING_P["lean"])) / 2)
    assert tilt_r == pytest.approx((lg(hm.RATING_P["tossup"]) - lg(hm.RATING_P["lean"])) / 2)
    assert p(Rating("tilt", "D"), None) == pytest.approx(0.768, abs=0.001)
    assert p(Rating("tilt", "R"), None) == pytest.approx(0.311, abs=0.001)
    # strictly between the toss-up and the lean of its own direction
    assert 1 - hm.RATING_P["lean"] < p(Rating("tilt", "R"), None) < hm.RATING_P["tossup"]
    assert hm.RATING_P["tossup"] < p(Rating("tilt", "D"), None) < hm.RATING_P["lean"]
    # the toss-up's asymmetry: a rating and its mirror no longer sum to 1 around it
    assert Rating("tossup", "").logit > 0 and abs(tilt_d) != pytest.approx(abs(tilt_r))


def test_rating_ladder_is_strictly_increasing_in_log_odds():
    xs = [r.logit for r in LADDER]
    assert all(a < b for a, b in zip(xs, xs[1:])), xs
    # the toss-up sits above 0 (D-leaning) but below every Democratic rating, above every Republican one
    i = LADDER.index(Rating("tossup", ""))
    assert xs[i - 1] < 0 < xs[i] < xs[i + 1]


@pytest.mark.parametrize("inc", ["", "R"])
@pytest.mark.parametrize("pres", [None] + MARGINS)
def test_monotonic_in_rating(pres, inc):
    house = None if pres is None else pres - 7.0
    # both raters move together
    ps = [p(r, r, pres, house, inc) for r in LADDER]
    assert all(a < b for a, b in zip(ps, ps[1:])), ps
    # one rater moves, the other holds any rating
    for fixed in LADDER:
        ps = [p(fixed, r, pres, house, inc) for r in LADDER]
        assert all(a < b for a, b in zip(ps, ps[1:])), (fixed, ps)


@pytest.mark.parametrize("cook,sabato", list(itertools.product(LADDER, [None, LADDER[1], LADDER[4], LADDER[7]])))
def test_monotonic_in_margin(cook, sabato):
    grid = [x / 2 for x in range(-120, 121)]  # -60 .. +60 pts
    pres_only = [p(cook, sabato, m) for m in grid]
    assert all(a <= b for a, b in zip(pres_only, pres_only[1:]))
    assert pres_only[-1] > pres_only[0]  # the margin does move the price
    # inside the cap the slope is strictly positive
    e = estimate(SeatInputs("HOUSE:XX-01", cook, sabato, 0.0))
    inside = [m for m in grid if abs(m - e.ref_lean) < hm.DEV_CAP_PTS - 0.5]
    vals = [p(cook, sabato, m) for m in inside]
    # (flat only where clipped to the price grid: Solid is 0.995 since 10-01 21:2x)
    assert all(a < b or (a == b and a in (hm.GRID_LO, hm.GRID_HI)) for a, b in zip(vals, vals[1:]))
    # the 2024 House margin counts (upward) when the member who won it runs again...
    with_inc = [p(cook, sabato, 0.0, m, "R") for m in grid]
    assert all(a <= b for a, b in zip(with_inc, with_inc[1:]))
    # ...and not at all in an open seat
    assert len({p(cook, sabato, 0.0, m, "") for m in grid}) == 1


def test_probabilities_strictly_inside_0_1():
    for cook, sab in itertools.product(LADDER + [None], LADDER + [None]):
        for pres, house, inc in itertools.product([None, -100.0, 0.0, 100.0], [None, -100.0, 100.0], ["", "D", "R"]):
            e = estimate(SeatInputs("HOUSE:XX-01", cook, sab, pres, house, inc))
            if e is None:
                assert cook is None and sab is None
                continue
            assert 0.0 < e.p_dem < 1.0
            assert 0.005 <= e.p_dem <= 0.995  # inside the tournament's price grid, too
            assert abs(e.tilt) <= hm.BETA_PER_PT * hm.DEV_CAP_PTS + 1e-12


def test_reference_lean_rises_from_r_to_d():
    refs = [hm.REF_LEAN_PTS[r.key] for r in LADDER]
    assert refs == sorted(refs)


def test_market_price_for_each_party():
    assert hm.market_p(0.3, "D") == pytest.approx(0.3) and hm.market_p(0.3, "R") == pytest.approx(0.7)
    with pytest.raises(ValueError):
        hm.market_p(0.3, "I")


def test_load_inputs_rejects_typos(tmp_path):
    f = tmp_path / "in.csv"
    f.write_text("race_key,cook_rating,sabato_rating,pres_2024_margin,house_2024_margin,incumbent_party\n"
                 "HOUSE:XX-01,Lean D,Leans Dem,-3.1,,\n", encoding="utf-8")
    assert load_inputs(f)["HOUSE:XX-01"].sabato == Rating("lean", "D")
    f.write_text("race_key,cook_rating,sabato_rating,pres_2024_margin,house_2024_margin,incumbent_party\n"
                 "HOUSE:XX-01,Lean Dee,,-3.1,,\n", encoding="utf-8")
    with pytest.raises(ValueError, match="line 2"):
        load_inputs(f)
