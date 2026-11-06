"""Election-night rehearsal (overnight orders 10-03 Phase 7; branch only): replay a night through the results prototype.

Input: a JSON-lines scenario, one event a line, in time order:
  {"ts": ..., "kind": "rows", "state": "FL", "source": "fl-sos", "data": [{contest, candidate, party, votes,
   reporting, total}, ...]}                         an official page, flattened (enr.rows)
  {"ts": ..., "kind": "clarity", "state": "IA", "data": [...summary.json contests...]}   (enr.clarity_summary)
  {"ts": ..., "kind": "call", "race": "HOUSE:FL-13", "source": "ap" | "ddhq" | "manual" | "kalshi", "winner": "D"|"R"|null}
  {"ts": ..., "kind": "expected", "race": "HOUSE:FL-13", "total": 345000}   the expected total vote (baseline)
  {"ts": ..., "kind": "mid", "race": "HOUSE:FL-13", "party": "D", "mid": 0.81}   a Kalshi mid (sanity check)
  {"ts": ..., "kind": "truth", "race": "HOUSE:FL-13", "winner": "D"}   (rehearsal only: the race's real outcome)
Every official-page observation is projected (L1); calls and projections go through the consolidator; the output is
each race's level changes with the markets (exchange ids) and the action the election-night strategy would take -
nothing is sent anywhere. --synthetic N writes (and replays) a made-up night for N House races of data/mapping.csv:
counts arriving in batches from each race's poll close, with desks calling 20-90 min after our gates.

    python tools/rehearse_results.py scenario.jsonl
    python tools/rehearse_results.py --synthetic 46 --seed 7 [--write night.jsonl]

10-04 phase 4c: a recorded feed replays AT REAL SPEED (--speed 1; 10 = ten times faster): each event waits its gap in
the recording. Two more event kinds: "page" (an official page as fetched by sigcup/results/poller.py: state, fmt, body)
and "tse" (Brazil's TSE results file: the live rehearsal - sigcup/results/tse.py). --record polls live and writes such a
recording: --tse URL (Brazil's count) or --states GA,NC --fill fill.json (the state pages, the template values from the
2026 test pages). --shadow-log writes what sigcup/news.py would cancel and take on each call (results/shadow.py; with
--db, our orders and the others' books from the engine's database, read-only) - no order is ever sent.
    python tools/rehearse_results.py --record br.jsonl --tse URL --minutes 120 --interval 15
    python tools/rehearse_results.py br.jsonl --speed 1 --shadow-log shadow.jsonl
"""
from __future__ import annotations

import argparse
import json
import random
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import time  # noqa: E402

from sigcup.results import consolidate, enr, poller, project, racemap, tse  # noqa: E402

T0 = 1_793_833_200.0  # 2026-11-03 18:00 CT (19:00 ET)


def synthetic(n: int, seed: int) -> list[dict]:
    """A made-up night: per race a true D share, an expected total, batches of counts from its poll close (the vote
    type shifts later batches by up to 3 pts), Kalshi mids drifting to the winner, and desk calls after our gates."""
    rnd = random.Random(seed)
    races = [r for r in racemap.load().values() if r.office == "H"][:n]
    ev: list[dict] = []
    for r in races:
        true = rnd.gauss(0.5, 0.06)
        total = rnd.randint(250_000, 380_000)
        close = T0 + rnd.choice([0, 3600, 7200]) + rnd.randint(0, 600)
        ev.append({"ts": close - 60, "kind": "expected", "race": r.key, "total": total})
        winner = "D" if true > 0.5 else "R"
        ev.append({"ts": close + 6 * 3600, "kind": "truth", "race": r.key, "winner": winner})
        shift = rnd.uniform(-0.03, 0.03)  # early/mail vs election day
        counted_d = counted_r = 0.0
        batches = rnd.randint(6, 12)
        for k in range(batches):
            share = (k + 1) / batches
            got = total * share - (counted_d + counted_r)
            s = min(0.95, max(0.05, true + (shift if k < batches / 2 else -shift) + rnd.gauss(0, 0.01)))
            counted_d += got * s
            counted_r += got * (1 - s)
            ts = close + 1200 + k * rnd.randint(900, 1800)
            ev.append({"ts": ts, "kind": "rows", "state": r.state, "source": f"{r.state.lower()}-sos", "data": [
                {"contest": f"U.S. Representative in Congress, District {r.district}", "candidate": "Dem Candidate",
                 "party": "DEM", "votes": round(counted_d), "reporting": round(share * 100), "total": 100},
                {"contest": f"U.S. Representative in Congress, District {r.district}", "candidate": "Rep Candidate",
                 "party": "REP", "votes": round(counted_r), "reporting": round(share * 100), "total": 100}]})
            mid = min(0.99, max(0.01, 0.5 + (true - 0.5) * 4 * share))
            ev.append({"ts": ts + 30, "kind": "mid", "race": r.key, "party": "D", "mid": round(mid, 3)})
            ev.append({"ts": ts + 30, "kind": "mid", "race": r.key, "party": "R", "mid": round(1 - mid, 3)})
        if abs(true - 0.5) > 0.015:  # a desk calls the clear races, the AP later
            ev.append({"ts": close + rnd.randint(2400, 5400), "kind": "call", "race": r.key, "source": "ddhq",
                       "winner": winner})
            ev.append({"ts": close + rnd.randint(5400, 9000), "kind": "call", "race": r.key, "source": "ap",
                       "winner": winner})
    return sorted(ev, key=lambda e: e["ts"])


def replay(events: list[dict], pcfg: project.ProjCfg | None = None, speed: float | None = None, shadow=None,
           sleep=time.sleep, own_call: bool = False) -> dict:
    """speed: replay at real speed (1.0) or faster - each event waits its gap in the recording (10-04 phase 4c);
    shadow: a results.shadow.ShadowNews told of every call level change (it logs, it never sends)."""
    races = racemap.load()
    con = consolidate.Consolidator(own_call=own_call)  # (10-04 morning item 6: our projection at 99.5% as a call source)
    prev_ts = None
    _add = con.add

    def add(o):
        rc = _add(o)
        if rc is not None and shadow is not None:
            shadow.on_call(rc, o.ts)
        return rc

    con.add = add  # type: ignore[method-assign]
    expected: dict[str, float] = {}
    mids: dict[str, dict[str, float]] = {}
    truth: dict[str, str] = {}
    first_l1: dict[str, tuple[float, float]] = {}  # race -> (ts, share counted) at our first call
    acted: dict[str, tuple[float, int, dict]] = {}
    for e in events:
        if speed and prev_ts is not None and e.get("ts") is not None and e["ts"] > prev_ts:
            sleep((e["ts"] - prev_ts) / speed)
        if e.get("ts") is not None:
            prev_ts = e["ts"]
        k = e["kind"]
        obs = []
        if k == "expected":
            expected[e["race"]] = float(e["total"])
        elif k == "mid":
            mids.setdefault(e["race"], {})[e["party"]] = float(e["mid"])
        elif k == "truth":
            truth[e["race"]] = e["winner"]
        elif k == "call":
            con.add(consolidate.CallObs(e["race"], e["ts"], e["source"], e.get("winner")))
        elif k == "rows":
            obs = enr.rows(e["state"], e["data"], e["ts"], e.get("source", "state"))
        elif k == "clarity":
            obs = enr.clarity_summary(e["state"], e["data"], e["ts"])
        elif k == "page":  # (10-04: an official page as the poller fetched it)
            obs = poller.parse(poller.Source(e["state"], e.get("url", ""), e["fmt"], "00:00"), e["body"].encode("utf-8"), e["ts"])
        elif k == "tse":  # (10-04: Brazil's count, the live rehearsal)
            o = tse.tse_obs(e["body"], e["ts"])
            obs = [o] if o is not None else []
        for o in obs:
            p = project.project(o, expected.get(o.race_key), pcfg)
            m = mids.get(o.race_key) or {}
            sane = p.leader is not None and (m.get(p.leader) is None or m[p.leader] >= 0.60)  # the Kalshi check (0.60)
            if p.call and sane and o.race_key not in first_l1:
                first_l1[o.race_key] = (o.ts, p.counted_share)
            con.add(consolidate.CallObs(o.race_key, o.ts, "projection", p.leader if (p.call and sane) else None))
        rk = e.get("race") or (obs[0].race_key if obs else None)
        if rk:
            a = con.action(rk, mids.get(rk))
            if a and rk not in acted:
                acted[rk] = (e["ts"], con.calls[rk].level, a)
    wrong = [r for r, (ts, sh) in first_l1.items() if truth.get(r) and con.latest[r]["projection"].winner
             not in (None, truth[r]) or (truth.get(r) and con.calls.get(r) and con.calls[r].winner not in (None, truth[r]))]
    return {"races": races, "con": con, "first_l1": first_l1, "acted": acted, "truth": truth, "wrong": wrong}


def report(res: dict) -> list[str]:
    races, con, first_l1, acted, truth = res["races"], res["con"], res["first_l1"], res["acted"], res["truth"]
    out = ["time CT  race          level winner  markets (D / R)   why"]
    for ts, rk, lvl, w, why in con.log:
        r = races.get(rk)
        mk = f"{r.markets.get('D')} / {r.markets.get('R')}" if r else "unmapped"
        hh = int(((ts - 5 * 3600) % 86400) // 3600)
        mm = int(((ts - 5 * 3600) % 3600) // 60)
        out.append(f"{hh:02d}:{mm:02d}    {rk:13s} L{lvl}    {w or '-':6s}  {mk:16s}  {why}")
    shares = [sh for _, sh in first_l1.values()]
    lead = [acted[r][0] - first_l1[r][0] for r in first_l1 if r in acted]
    out += ["", f"races with returns: {len({rk for _, rk, *_ in con.log})}; our projection called {len(first_l1)} "
                f"(median {statistics.median(shares):.0%} counted)" if shares else "our projection called none",
            f"acted on (L2+ with the sanity check): {len(acted)}; first action minus our projection's call: median "
            f"{statistics.median(lead) / 60:+.0f} min (positive = the projection came first)" if lead
            else f"acted on: {len(acted)}",
            f"wrong calls vs the truth: {len(res['wrong'])} {res['wrong'][:5]}" if truth else "no truth rows (live data)"]
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("scenario", nargs="?")
    ap.add_argument("--synthetic", type=int, default=0)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--write", default=None)
    ap.add_argument("--quiet", action="store_true", help="the summary only")
    ap.add_argument("--speed", type=float, default=0.0, help="replay at real speed (1) or N times faster; 0 = at once")
    ap.add_argument("--record", default=None, help="poll live and write the recording here")
    ap.add_argument("--tse", default=None, help="--record: Brazil's TSE results file URL")
    ap.add_argument("--states", default="", help="--record: state pages to poll (GA,NC,...)")
    ap.add_argument("--fill", default=None, help="--record: JSON of each state's template values")
    ap.add_argument("--minutes", type=float, default=60.0)
    ap.add_argument("--interval", type=float, default=15.0)
    ap.add_argument("--shadow-log", default=None, help="write what news.py would cancel and take on each call")
    ap.add_argument("--db", default=None, help="--shadow-log: our orders and the books from this database (read-only)")
    ap.add_argument("--own-call", action="store_true", help="our projection at 99.5% is a call source (morning item 6)")
    a = ap.parse_args(argv)
    if a.record:
        return record(a)
    if a.synthetic:
        events = synthetic(a.synthetic, a.seed)
        if a.write:
            Path(a.write).write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    elif a.scenario:
        events = [json.loads(ln) for ln in open(a.scenario, encoding="utf-8") if ln.strip()]
    else:
        ap.error("a scenario file or --synthetic N")
    shadow = None
    if a.shadow_log:
        from sigcup.results import shadow as sh

        if a.db:
            import sqlite3

            con = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)
            rm, bk, od = sh.from_db(con)
        else:
            rm = lambda k: (racemap.load().get(k).markets if racemap.load().get(k) else {})  # noqa: E731
            bk, od = (lambda ex: ([], [])), (lambda ex: [])
        shadow = sh.ShadowNews(rm, bk, od, a.shadow_log)
    lines = report(replay(events, speed=a.speed or None, shadow=shadow, own_call=a.own_call))
    print("\n".join(lines[-3:] if a.quiet else lines))
    return 0


def record(a) -> int:
    """Poll live (Brazil's TSE file, or the state pages) and write a recording the replay reads (10-04 phase 4c)."""
    out = Path(a.record)
    t_end = time.time() + a.minutes * 60.0
    if a.tse:
        import httpx

        etag = ""
        n = 0
        while time.time() < t_end:
            h = {"User-Agent": "sigcup-rehearsal/1.0"}
            if etag:
                h["If-None-Match"] = etag
            try:
                r = httpx.get(a.tse, headers=h, timeout=20.0)
                if r.status_code == 200:
                    etag = r.headers.get("etag", "")
                    with open(out, "a", encoding="utf-8") as fh:
                        fh.write(json.dumps({"ts": time.time(), "kind": "tse", "body": r.text}) + "\n")
                    n += 1
            except Exception as e:  # noqa: BLE001 - the next interval tries again
                print(f"fetch failed: {type(e).__name__}: {e}", flush=True)
            time.sleep(max(1.0, a.interval))
        print(f"recorded {n} changed files to {out}")
        return 0
    fill = json.loads(Path(a.fill).read_text(encoding="utf-8")) if a.fill else {}
    states = {s.strip().upper() for s in a.states.split(",") if s.strip()}
    srcs = [s for s in poller.STATES if s.state in states]
    for s in srcs:
        s.interval_s = max(s.interval_s, a.interval)
    pl = poller.Poller(srcs, fill, record=out)
    while time.time() < t_end:
        pl.poll_once()
        time.sleep(1.0)
    print(f"recorded to {out}: {json.dumps(pl.stats)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
