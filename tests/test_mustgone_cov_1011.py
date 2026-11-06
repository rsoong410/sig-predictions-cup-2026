"""The strategist's 10-11 11:0x item 1: coverage's level-over-its-cash line ("CV <market> cov:eb0x@<px> <cash> over X% of
bankroll") is a "must be gone" kind for tools/replay_check.py --chain. 206 (cov_level_pct 0) leaves coverage's resting
bids for its own cancels, 4 a loop; the 10 bids of B's 02:3x pre-replay clear by loop 4 (--chain 4) and leave 2 at
--chain 3."""
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import replay_check as rc  # noqa: E402

LV = "CV {} cov:eb0{}@{} {} over 0% of bankroll"


def test_mustgone_cov_the_level_line_is_must_be_gone_and_coverage_s_other_lines_are_not():
    for line in (LV.format("850", 3, "0.920", "3,467"), LV.format("1068", 6, "0.890", "3,467"),
                 "CV 973 cov:ea03@0.180 1,250 over 2% of bankroll", "CV 865 cov:eb03@0.905 12 over 2.5% of bankroll"):
        assert rc.must_gone(line), line
    for line in ("CV 973 cov:eb03@0.150 at 0.150, not 3 pts from its centre 0.1800 (0.150)",
                 "CV 973 cov:eb03@0.150 bid: the wrong side for a favourite", "CV 973 cov:eb03@0.150: not one of its levels",
                 "CV 973 cov:eb03@0.150 without a centre or a Kalshi price",
                 "CV 973 cov:eb03@0.150 at 0.150 crosses an own order (0.140)",
                 "CV 973 cov:eb03@0.150 at 0.150 sits inside an own exit (0.140)",
                 "CV 973 exit cov:xa0.200 1,000 @ 0.200 past its stock (500) or worse",
                 "CV the list differs from the tape's: the engine's ['1'] against ['2']"):
        assert not rc.must_gone(line), line
    # the same level whatever its cash; another level or market is another line
    assert rc.line_key(LV.format("850", 3, "0.920", "3,467")) == rc.line_key(LV.format("850", 3, "0.920", "3,512"))
    assert rc.line_key(LV.format("850", 3, "0.920", "3,467")) != rc.line_key(LV.format("850", 6, "0.890", "3,467"))
    assert rc.line_key(LV.format("850", 3, "0.920", "3,467")) != rc.line_key(LV.format("1068", 3, "0.920", "3,467"))


def test_mustgone_cov_ten_bids_cancelled_four_a_loop_clear_by_loop_four_and_two_are_left_at_three():
    bids = [LV.format(ex, lv, px, "3,467") for ex in ("850", "1068", "865", "1076", "878") for lv, px in ((3, "0.920"), (6, "0.890"))]
    loops = [bids[4:], bids[8:], []]  # (loops 2, 3 and 4: coverage's cancels take 4 a loop)
    out, n = rc.chain_verdict(bids, loops)  # --chain 4
    assert n == Counter(gone=10) and all(x.startswith("gone on loop") and "(pacing)" in x for x in out)
    assert sum(x.startswith("gone on loop 4") for x in out) == 2
    out, n = rc.chain_verdict(bids, loops[:2])  # --chain 3
    assert n == Counter(gone=8, still=2)
    assert [x for x in out if x.startswith("still there")] == [f"still there after 3 loops: {b}" for b in bids[8:]]
    # a level the engine places again each loop (a new entry over its line) is still there after the chain
    out, n = rc.chain_verdict(bids[:1], [bids[:1]] * 3)
    assert n == Counter(still=1)
