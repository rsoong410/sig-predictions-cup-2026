"""Election-night prototype (Phase 7, branch only): every source's latest word on a race -> one call level.

Levels (RESULTS_FEED.md 4): L0 none / disputed; L1 our projection only; L2 one calling source (a desk, a manual call,
or the Kalshi detector); L3 the AP, or two independent sources agreeing; L4 the AP plus one more. A retraction by
any source, or two sources naming different winners, makes the race L0 "disputed" until cleared by hand. Desk-only
calls (L2/L3 without the AP) act only when the Kalshi mid on the called side is >= sanity_mid; L1 never acts here
(shadow). action() gives what the election-night strategy would do: the FV pinned and the sweep limit.

10-04 morning orders item 6 (own_call): the call source is the earlier of an AP call seen on a page we are allowed to read
and our own projection at 99.5% - with own_call the projection is a calling source of its own: alone it makes the race
L2 ("our projection, 99.5%"), with another non-AP source L3; the AP's level is not raised by it. A projection that later
names the other side than a desk makes the race disputed; one that falls back under its gates before any desk called
takes the race back to L0 (logged, not disputed). Everything downstream stays shadow until the rehearsal.
"""
from __future__ import annotations

from dataclasses import dataclass, field

PIN = {2: (0.99, 0.97), 3: (0.99, 0.97), 4: (0.995, 0.98)}  # level -> (FV pinned for the winner, sweep limit)


@dataclass
class CallObs:
    race_key: str
    ts: float
    source: str  # "ap" | "ddhq" | "nbc" ... | "manual" | "kalshi" | "projection"
    winner: str | None  # "D" | "R"; None = this source withdrew its call


@dataclass
class RaceCall:
    race_key: str
    level: int = 0
    winner: str | None = None
    sources: list[str] = field(default_factory=list)
    since: float = 0.0
    disputed: bool = False
    why: str = ""


class Consolidator:
    def __init__(self, sanity_mid: float = 0.50, own_call: bool = False):
        self.sanity_mid = sanity_mid
        self.own_call = own_call  # 10-04 morning item 6: our projection (P >= 99.5%, its gates) is a call source
        self.latest: dict[str, dict[str, CallObs]] = {}
        self.calls: dict[str, RaceCall] = {}
        self.log: list[tuple[float, str, int, str | None, str]] = []  # (ts, race, level, winner, why)

    def clear(self, race_key: str, ts: float) -> RaceCall:
        """The manual `--clear`: a disputed race may be called again (its sources' words so far are dropped)."""
        self.latest.pop(race_key, None)
        rc = self.calls[race_key] = RaceCall(race_key, since=ts, why="cleared by hand")
        self.log.append((ts, race_key, 0, None, rc.why))
        return rc

    def add(self, o: CallObs) -> RaceCall | None:
        """Takes one observation; returns the race's call when its level, winner or dispute changed."""
        prev = self.calls.get(o.race_key) or RaceCall(o.race_key)
        srcs = self.latest.setdefault(o.race_key, {})
        had = srcs.get(o.source)
        srcs[o.source] = o
        if prev.disputed:
            return None  # sticky until cleared by hand
        withdrew = o.winner is None and had is not None and had.winner is not None and o.source != "projection"
        winners = {x.winner for s, x in srcs.items() if x.winner and (s != "projection" or self.own_call)}
        if withdrew or len(winners) > 1:
            rc = RaceCall(o.race_key, 0, None, sorted(srcs), o.ts, True,
                          f"{o.source} withdrew its call" if withdrew else f"sources disagree: {sorted(winners)}")
        else:
            desks = sorted(s for s, x in srcs.items() if x.winner and s != "projection")
            proj = srcs.get("projection")
            own = self.own_call and proj is not None and bool(proj.winner)
            if desks:
                w = next(iter(winners))
                ap = "ap" in desks
                # (own_call: our projection counts as a second source beside a non-AP desk; the AP's level needs a desk)
                lvl = 4 if ap and len(desks) >= 2 else (3 if ap or len(desks) + (1 if own else 0) >= 2 else 2)
                names = desks + (["projection"] if own else [])
                rc = RaceCall(o.race_key, lvl, w, names, prev.since if (prev.level, prev.winner) == (lvl, w) else o.ts,
                              False, f"{'+'.join(names)}")
            elif own:  # item 6: our own projection at 99.5% is the call (shadow until the rehearsal)
                rc = RaceCall(o.race_key, 2, proj.winner, ["projection"],
                              prev.since if (prev.level, prev.winner) == (2, proj.winner) else o.ts, False,
                              "our projection, 99.5% (the call source; shadow until the rehearsal)")
            elif self.own_call and o.source == "projection" and had is not None and had.winner and prev.level == 2:
                rc = RaceCall(o.race_key, 0, None, [], o.ts, False, "our projection fell back under its gates")
            elif proj is not None and proj.winner:
                rc = RaceCall(o.race_key, 1, proj.winner, ["projection"], prev.since if prev.level == 1 else o.ts,
                              False, "our projection only (shadow)")
            else:
                rc = RaceCall(o.race_key, 0, None, [], o.ts, False, "no call")
        changed = (rc.level, rc.winner, rc.disputed) != (prev.level, prev.winner, prev.disputed)
        self.calls[o.race_key] = rc
        if changed:
            self.log.append((o.ts, o.race_key, rc.level, rc.winner, rc.why + (" (DISPUTED)" if rc.disputed else "")))
            return rc
        return None

    def action(self, race_key: str, mids: dict[str, float] | None = None) -> dict | None:
        """What the election-night strategy would do for this race now: {party: (fv, side, limit)} or None. mids:
        party -> the Kalshi mid of that party's contract (the sanity check for calls without the AP)."""
        rc = self.calls.get(race_key)
        if rc is None or rc.disputed or rc.level < 2 or rc.winner is None:
            return None
        if "ap" not in rc.sources and mids is not None and (mids.get(rc.winner) or 0.0) < self.sanity_mid:
            return None  # a mapping or parsing error is likelier than a 50-pt upset: alert, no action
        fv, lim = PIN[rc.level]
        loser = "R" if rc.winner == "D" else "D"
        return {rc.winner: (fv, "buy", lim), loser: (round(1.0 - fv, 3), "sell", round(1.0 - lim, 3))}
