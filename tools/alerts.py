"""Phone alerts (the owner's four-day orders, item 8), run every minute by sigcup-alerts.timer on the VPS.

One line per event, POSTed to the owner's push topic (SIGCUP_PUSH_TOPIC in /etc/sigcup/env: the full URL of a
topic on a push service that takes a plain-text POST); without a topic the lines only go to data/reports/alerts.log. Events:
  * a halt: the day's daily-loss pause, the execution-edge breaker, the STOP file
  * a service (engine, sniper, realtime, observe, kalshi) not active for 5+ minutes, or its heartbeat stale
    (engine 30+ min: loops are slow when the API is; the others 5+ min)
  * free cash at (near) zero for 2+ hours
  * a heartbeat line at 07:30 CT every day (bankroll at FV, free cash, status)
Each event is sent once (state in data/alerts_state.json) and again only after it cleared. Reads the DB read-only;
the only network call is the POST to the owner's own topic. No keys, no personal data in the lines.

204 (the strategist's 10-09 19:5x): only halts, breakers, services down and the plays' tripwires (critical, never
capped), the touch ladder's bids-off and a play's off line, and the 07:30 heartbeat (non-critical, 150 a day) are
pushed; no per-market gate or test lines. A failed push backs off 1-2-4-8-16-30 min (one failure a run) and is dropped
3 h after its first failure, logged. `--dry-run [--hours 24]`: the pushes over the last 24 h of events_log, read-only -
nothing pushed, nothing written (alerts.log and alerts_state.json untouched).
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent if "__file__" in globals() else Path.cwd()  # (204: `python -` too)
DB = os.environ.get("SIGCUP_DB", str(ROOT / "data" / "sigcup.db"))
STATE = ROOT / "data" / "alerts_state.json"
LOG = ROOT / "data" / "reports" / "alerts.log"
SERVICES = ["sigcup-engine", "sigcup-sniper", "sigcup-realtime", "sigcup-observe", "sigcup-kalshi"]
STALE_S = {"engine": 1800, "sniper": 300, "realtime": 300}
CT = timezone(timedelta(hours=-5))  # CDT (October); the heartbeat hour is checked in CT

# 204: what is pushed, the back-off, the daily cap
BACKOFF_MIN = (1, 2, 4, 8, 16, 30)  # minutes after the 1st, 2nd, ... failure (30 from the 6th)
DROP_AFTER_S = 3 * 3600  # a push still failing 3 h after its first failure is dropped
DAY_CAP = 150  # non-critical pushes a day (the push service's day, 00:00 UTC = 19:00 CT); critical lines are never capped
CRITICAL = ("HALT", "BREAKER", "DOWN", "TRIPWIRE")
BREAKER_SQL = ("SELECT id, ts, msg, data FROM events_log WHERE ts > ? AND (msg LIKE 'edge breaker%' "
               "OR msg LIKE '%breaker%trip%' OR msg LIKE 'daily loss limit hit%') ORDER BY id")
X18_SQL = ("SELECT id, ts, msg, data FROM events_log WHERE ts > ? AND (msg LIKE '%tripwire:%' OR "
           "msg LIKE 'touch ladder bids off%' OR msg LIKE 'touch ladder off (%' OR msg LIKE 'touch ladder off:%' OR "
           "msg LIKE 'touch layer off%' OR msg LIKE 'mid catcher off:%' OR msg LIKE 'coverage off:%' OR "
           "msg LIKE 'standing ladder off:%') ORDER BY id")
OLD_X18_SQL = ("SELECT id, ts, msg, data FROM events_log WHERE ts > ? AND (msg LIKE 'item 18:%' OR "  # (before 204)
               "msg LIKE 'cheap-side cap:%' OR msg LIKE 'fills feed %' OR msg LIKE 'fast-book brake%' OR "
               "msg LIKE 'flow takes proven%' OR (msg LIKE 'liquidation%' AND level='WARN') OR msg LIKE 'ladder fill%' OR "
               "msg LIKE 'tuning:%' OR msg LIKE 'kalshi move:%' OR msg LIKE 'touch layer off%' OR "
               "(msg LIKE 'touch ladder%' AND msg NOT LIKE 'touch ladder: the engine loop averages%') OR "
               "(msg LIKE 'bank gains%' AND msg NOT LIKE 'bank gains held%') OR "
               "msg LIKE 'realtime: the tournament channel%' OR "
               "msg LIKE 'cheap side: no % bids resting%' OR "
               "msg LIKE 'mid catcher tripwire%' OR (msg LIKE 'dump markets: the list is%' AND level='WARN') OR "
               "(msg LIKE 'packed batches:%' AND level='WARN') OR "
               "(msg LIKE 'cash reserve:%' AND level='WARN')) ORDER BY id")


def now_ct(t: float) -> datetime:
    return datetime.fromtimestamp(t, CT)


def day_key(t: float) -> str:
    """204: the cap's day is the push service's own (UTC), 19:00-19:00 CT."""
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d")


def x18_kind(msg: str) -> str:
    return "TRIPWIRE" if "tripwire:" in msg else "BIDS OFF" if msg.startswith("touch ladder bids off") else "OFF"


def push_class(k: str, line: str) -> str | None:
    """204: 'critical' (never capped), 'capped' (DAY_CAP a day) or None (not pushed: in events_log only)."""
    if line.startswith(CRITICAL):
        return "critical"
    if line.startswith(("BIDS OFF:", "OFF:")) or k.startswith("hb:"):
        return "capped"
    return None


def note(line: str) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def _send(line: str, priority: str) -> str | None:
    """The POST to the owner's topic: None when sent (or no topic configured: logged only), else the error's name."""
    topic = os.environ.get("SIGCUP_PUSH_TOPIC", "").strip()
    if not topic:
        return None
    url = topic if topic.startswith("http") else f"https://{topic}"
    req = urllib.request.Request(url, data=line.encode("utf-8"), method="POST",
                                 headers={"Title": "SIG Cup", "Priority": priority})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return None if 200 <= r.status < 300 else f"HTTP {r.status}"
    except Exception as e:  # noqa: BLE001 - the caller logs it
        return type(e).__name__


def post(line: str, priority: str = "default") -> bool:
    """True when sent, as before 204: /tmp/push_send.sh (B's and the rule C guard's pushes) prints "sent" or "failed" on
    it. The line and a failure are logged here."""
    note(f"{now_ct(time.time()):%m-%d %H:%M} CT {line}")
    err = _send(line, priority)
    if err is not None:
        note(f"  (push failed: {err}; retried next minute)")
    return err is None


def push(line: str, priority: str = "default") -> str | None:
    """204, send_events' own: the line logged; None when sent, else the error's name (send_events logs the back-off)."""
    note(f"{now_ct(time.time()):%m-%d %H:%M} CT {line}")
    return _send(line, priority)


def send_events(events, st: dict, t: float, active: set, head: str | None = None, post_fn=None) -> None:
    """204: critical lines first. A non-critical line once the day's DAY_CAP are used is logged, not pushed. A failed
    push backs off BACKOFF_MIN (one failure a run: the rest wait for the next run) and is dropped DROP_AFTER_S after its
    first failure; both logged. Then forget what cleared (so it is sent again if it comes back)."""
    post_fn = post_fn or push
    sent = st.setdefault("sent", {})  # event key -> when sent
    retry = st.setdefault("retry", {})  # event key -> [failures, next try, first failure]
    dropped = st.setdefault("dropped", {})  # event key -> when dropped (not tried again while it stands)
    day = st.get("day") or {}
    if day.get("d") != day_key(t):
        day = {"d": day_key(t), "critical": 0, "capped": 0}
    st["day"] = day
    failed = False
    for k, line, pri in sorted(events, key=lambda e: push_class(e[0], e[1]) != "critical"):
        cls = push_class(k, line)
        if cls is None or k in sent or k in dropped:
            continue
        rt = retry.get(k)
        if rt and t - rt[2] >= DROP_AFTER_S:
            dropped[k] = t
            retry.pop(k, None)
            note(f"{now_ct(t):%m-%d %H:%M} CT   (push dropped: {rt[0]} tries failed over 3 h; {line[:160]})")
            continue
        if failed or (rt and t < rt[1]):
            continue  # backing off, or a push failed this run already: the rest wait for the next run
        if cls == "capped" and day["capped"] >= DAY_CAP:
            sent[k] = t
            note(f"{now_ct(t):%m-%d %H:%M} CT   (not pushed: the day's {DAY_CAP} non-critical pushes are used; "
                 f"{line[:160]})")
            continue
        err = post_fn((head + line) if (head and not k.startswith("hb:")) else line, pri)
        if err is None:
            sent[k] = t
            retry.pop(k, None)
            day[cls] += 1
            note(f"  (pushed today since 19:00 CT: {day['critical'] + day['capped']} - critical {day['critical']}, "
                 f"non-critical {day['capped']} of {DAY_CAP})")
        else:
            n = (rt[0] if rt else 0) + 1
            wait = BACKOFF_MIN[min(n, len(BACKOFF_MIN)) - 1]
            retry[k] = [n, t + wait * 60, rt[2] if rt else t]
            failed = True
            note(f"  (push failed: {err}; backing off {wait} min, try {n}; dropped 3 h after its first failure)")
    for k in list(sent):
        if not k.startswith("hb:") and k not in active:
            del sent[k]
        elif k.startswith("hb:") and t - sent[k] > 3 * 86400:
            del sent[k]
    for k in list(retry):
        if k not in active:
            note(f"{now_ct(t):%m-%d %H:%M} CT   (push dropped: {k} cleared after {retry[k][0]} failed tries)")
            del retry[k]
    for k in list(dropped):
        if k not in active:
            del dropped[k]


def cheap_held_lines(held_pct, armed: dict, cc: dict | None = None, levels=(40, 60)) -> list[str]:
    """Add-on 4 item 6 / amendment item 5 (10-02 pm): one line each time the fast-book held stock (% of bankroll at
    cost, the engine heartbeat's cheap_cap.held_pct) passes 40% and 60% (were 15% and 25%); a level re-arms once the
    stock is 2 points below it."""
    out = []
    if held_pct is None:
        return out
    for lvl in levels:
        k = str(lvl)
        if held_pct >= lvl and not armed.get(k):
            armed[k] = True
            tot = (cc or {}).get("total_pct")
            out.append(f"CHEAP-SIDE: held stock {held_pct:.1f}% of bankroll at cost passed {lvl}% (cap "
                       f"{tot if tot is not None else '?'}%"
                       + (f", bids trimmed from {float(tot) * 5 / 6:.1f}%)" if tot is not None else ")"))
        elif held_pct < lvl - 2 and armed.get(k):
            armed[k] = False
    return out


def report_top_lines(path) -> list[str]:
    """Before-leaving item 4: the numbered lines of the report's "Top lines" block, markdown stripped."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return []
    out, on = [], False
    for ln in text.splitlines():
        if ln.startswith("## "):
            if on:
                break
            on = ln.startswith("## Top lines")
            continue
        s = ln.strip()
        num = s.split(" ", 1)[0]
        if on and num.endswith(".") and num[:-1].isdigit():  # "N. ..." lines only
            out.append(s.replace("**", "")[:320])
    return out


def morning_push(top: list[str], cc: dict | None, halted: list[str], stat: str) -> str:
    """Before-leaving item 4: the 07:30 push - the report's top lines, the cheap-side stock at cost and at FV,
    anything halted."""
    cc = cc or {}
    if cc.get("inventory_cost") is not None:
        fvv = cc.get("inventory_fv")
        cheap = (f"Cheap-side stock: at cost {cc['inventory_cost']:,.0f}, at FV "
                 + (f"{fvv:,.0f}" if fvv is not None else "n/a") + f" (held cap {cc.get('total_pct')}%)")
    else:
        cheap = "Cheap-side stock: not reported"
    if any(t.startswith(("8. Cheap-side stock", "Cheap-side stock at cost")) for t in top):
        cheap = None  # the report's top line 8 says it already (10-03 night decision item 3: the morning line does)
    return "\n".join(["07:30 SIG Cup"] + top + ([cheap] if cheap else []) + [
        ("Halted: " + "; ".join(halted)) if halted else f"Nothing halted ({stat})."])


def main() -> int:
    t = time.time()
    try:
        st = json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        st = {}
    sent = st.setdefault("sent", {})  # event key -> when sent
    since = st.setdefault("since", {})  # condition key -> since when it holds
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA query_only = ON")
    events: list[tuple[str, str, str]] = []  # (key, line, priority)
    active: set[str] = set()

    # halts: the daily-loss pause (or the breaker's pause_today), the STOP file
    day = now_ct(t).strftime("%Y-%m-%d")
    r = con.execute("SELECT pause_reason FROM daily WHERE day=? AND paused=1", (f"{day}:live",)).fetchone()
    if r:
        k = f"halt:{day}:{(r['pause_reason'] or '')[:60]}"
        active.add(k)
        events.append((k, f"HALT: trading paused - {r['pause_reason'] or 'paused'}", "urgent"))
    for row in con.execute(BREAKER_SQL, (t - 3 * 3600,)):
        k = f"brk:{row['id']}"
        active.add(k)
        events.append((k, f"BREAKER: {row['msg']} {(row['data'] or '')[:120]}", "urgent"))
    # 204: the plays' tripwires, the touch ladder's bids-off and a play's off line only (no per-market gate or test lines;
    # the fills, cheap-side, flow, tuning, Kalshi-move, bank-gains and the other item 18 lines stay in events_log)
    for row in con.execute(X18_SQL, (t - 3 * 3600,)):
        k = f"x18:{row['id']}"
        active.add(k)
        mg = row["msg"] or ""
        events.append((k, f"{x18_kind(mg)}: {mg} {(row['data'] or '')[:100]}", "high"))
    if (ROOT / "STOP").exists():
        active.add("stop")
        events.append(("stop", "HALT: the STOP file is set (sigcup-stop); nothing trades", "urgent"))

    # services: systemd state and heartbeats
    for svc in SERVICES:
        try:
            state = subprocess.run(["systemctl", "is-active", svc], capture_output=True, text=True, timeout=10).stdout.strip()
        except Exception:
            state = "unknown"
        k = f"down:{svc}"
        if state != "active":
            since.setdefault(k, t)
            if t - since[k] >= 300:
                active.add(k)
                events.append((k, f"DOWN: {svc} is {state} for {int((t - since[k]) / 60)} min", "high"))
        else:
            since.pop(k, None)
    for row in con.execute("SELECT process, ts, status FROM heartbeats WHERE process IN ('engine','sniper','realtime')"):
        age = t - (row["ts"] or 0)
        k = f"stale:{row['process']}"
        if age >= STALE_S[row["process"]]:
            active.add(k)
            events.append((k, f"DOWN: {row['process']} heartbeat {int(age / 60)} min old (status {row['status']})", "high"))

    # add-on 4 item 6: the cheap-side held stock passing 15% and 25% of bankroll
    eh = con.execute("SELECT detail FROM heartbeats WHERE process='engine'").fetchone()
    try:
        cc = (json.loads(eh["detail"] or "{}") or {}).get("cheap_cap") if eh else None
    except ValueError:
        cc = None
    for line in cheap_held_lines((cc or {}).get("held_pct"), st.setdefault("cheap_held", {}), cc):
        k = f"cheapheld:{int(t)}:{line[40:60]}"
        active.add(k)
        events.append((k, line, "high"))

    # item 9: one line when the realtime feed comes back after a pause (batches flowing again)
    rt = con.execute("SELECT detail FROM heartbeats WHERE process='realtime'").fetchone()
    try:
        rtd = json.loads(rt["detail"] or "{}") if rt else {}
    except ValueError:
        rtd = {}
    ba = rtd.get("batch_age_s")
    flowing = ba is not None and float(ba) < 120
    was = st.get("feed_flowing")
    if was is False and flowing:
        out_min = int((t - float(st.get("feed_quiet_since") or t)) / 60)
        events.append((f"feedback:{int(t)}", f"FEED: the realtime feed is back (batches flowing again after ~{out_min} min)",
                       "default"))
        active.add(f"feedback:{int(t)}")
    if not flowing and (was is None or was):
        st["feed_quiet_since"] = t
    st["feed_flowing"] = flowing

    # add-on item 4e: the platform answered 429 -> one line (every process's reads are held to 50/min for 10 min)
    try:
        rc = sqlite3.connect(f"file:{Path(DB).with_name('raw.db')}?mode=ro", uri=True, timeout=5)
        r429 = rc.execute("SELECT MAX(ts), COUNT(*) FROM api_raw WHERE status=429 AND service != 'kalshi' AND ts > ?",
                          (t - 900,)).fetchone()
        rc.close()
    except Exception:
        r429 = None
    if r429 and r429[0] and float(r429[0]) > float(st.get("last_429") or 0.0):
        k = f"429:{int(r429[0])}"
        active.add(k)
        events.append((k, f"RATE LIMIT: the platform answered 429 ({r429[1]} in 15 min, last {now_ct(r429[0]):%H:%M} CT); "
                          f"all our reads held to 50/min until {now_ct(float(r429[0]) + 600):%H:%M} CT", "high"))
        st["last_429"] = float(r429[0])

    # free cash at (near) zero for 2+ hours
    rows = con.execute("SELECT cash FROM t_portfolio WHERE ts > ? ORDER BY ts", (t - 2 * 3600,)).fetchall()
    first = con.execute("SELECT MIN(ts) m FROM t_portfolio").fetchone()["m"]
    if rows and first is not None and first < t - 2 * 3600 and all((x["cash"] or 0.0) < 100.0 for x in rows):
        active.add("cash0")
        events.append(("cash0", f"CASH: free cash under 100 for 2+ hours (now {rows[-1]['cash'] or 0:,.0f})", "high"))

    # the daily heartbeat at 07:30 CT
    nct = now_ct(t)
    hb_key = f"hb:{nct:%Y-%m-%d}"
    if (nct.hour, nct.minute) >= (7, 30) and hb_key not in sent:
        e = con.execute("SELECT status, detail, ts FROM heartbeats WHERE process='engine'").fetchone()
        d = json.loads(e["detail"] or "{}") if e else {}
        bank, cash = d.get("bankroll"), d.get("cash")
        stat = ", ".join(f"{x['process']} {x['status']}" for x in
                         con.execute("SELECT process, status FROM heartbeats WHERE process IN ('engine','sniper','realtime') ORDER BY process"))
        line = (f"07:30 heartbeat: bankroll@FV {bank:,.0f} ({bank / 100000:.3f}x), free cash {cash:,.0f}; {stat}; "
                f"report: data/reports/overnight_{nct:%Y-%m-%d}.md") if bank is not None else f"07:30 heartbeat: {stat}"
        # before-leaving item 4: the morning push - the report's top lines, the cheap-side stock, anything halted
        top = report_top_lines(ROOT / "data" / "reports" / f"overnight_{nct:%Y-%m-%d}.md")
        try:  # 10-02 three-hour orders step 2: the scoreboard first
            sys.path.insert(0, str(ROOT))
            from sigcup import scoreboard

            top = scoreboard.lines(scoreboard.compute(con, t)) + top
            try:  # 10-03 night decision item 3: the cheap side, the Kalshi line, bank gains
                from sigcup import night_report

                top = top[:3] + [night_report.morning_line(con, t)] + top[3:]
            except Exception as e:  # noqa: BLE001 - the scoreboard stays
                top = top[:3] + [f"Cheap-side stock / Kalshi worst case / bank gains: n/a ({type(e).__name__})"] + top[3:]
        except Exception as e:  # noqa: BLE001 - the push goes out anyway
            top = [f"Scoreboard: n/a ({type(e).__name__})"] + top
        halted = [ln for _k, ln, _p in events if ln.startswith(("HALT", "DOWN", "BREAKER"))]
        extra = ROOT / "data" / "reports" / "push_extra.txt"  # overnight 10-03: the overnight report's top lines
        try:
            if extra.exists() and t - extra.stat().st_mtime < 3 * 3600:
                top = top + [ln.rstrip() for ln in extra.read_text(encoding="utf-8").splitlines() if ln.strip()][:10]
        except OSError:
            pass
        if len(top) > 3:
            line = morning_push(top, d.get("cheap_cap"), halted, stat)
        events.append((hb_key, line, "default"))
        active.add(hb_key)

    # send what is new; forget what cleared (so it is sent again if it comes back)
    head = None
    if any(k not in sent and not k.startswith("hb:") and push_class(k, ln) is not None for k, ln, _p in events):
        try:  # 10-03 morning item 8: every push carries the bankroll at bid, the FV figure beside it
            sys.path.insert(0, str(ROOT))
            from sigcup import scoreboard

            bb = scoreboard.bankroll_bid(con)[0]
            bs = scoreboard.bankroll_size(con)[0]  # 10-03 afternoon item 3: the headline, at bid for our size
            e = con.execute("SELECT detail FROM heartbeats WHERE process='engine'").fetchone()
            fvb = (json.loads(e["detail"] or "{}") if e else {}).get("bankroll")
            sv = con.execute("SELECT account_value FROM t_portfolio WHERE account_value IS NOT NULL ORDER BY ts DESC "
                             "LIMIT 1").fetchone()  # 10-03 night item 9: SIG's own figure beside ours
            sig = f" | SIG {float(sv[0]):,.0f}" if sv and sv[0] is not None else ""
            head = (f"[bankroll at bid for our size {bs:,.0f} | best bid {bb:,.0f} | if Kalshi {fvb:,.0f}{sig}] "
                    if None not in (bs, bb, fvb) else None)
        except Exception:  # noqa: BLE001 - the push goes out anyway
            head = None
    send_events(events, st, t, active, head)
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st), encoding="utf-8")
    os.replace(tmp, STATE)
    return 0


def dry_run(hours: float = 24.0, t: float | None = None, out=None) -> dict:
    """204: the pushes over the last `hours` of events_log as built, beside the old filter's. Read-only: the DB opened
    mode=ro with query_only; no push, nothing written (alerts.log and data/alerts_state.json untouched). Halts, services
    down and stale heartbeats come from the live state each minute, not events_log: shown as they stand now."""
    import re
    from collections import Counter

    t = time.time() if t is None else t
    out = out or sys.stdout
    since = t - hours * 3600
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA query_only = ON")
    lines = [(r["ts"], f"brk:{r['id']}", f"BREAKER: {r['msg']}") for r in con.execute(BREAKER_SQL, (since,))]
    lines += [(r["ts"], f"x18:{r['id']}", f"{x18_kind(r['msg'] or '')}: {r['msg']}") for r in con.execute(X18_SQL, (since,))]
    d = now_ct(since).replace(hour=7, minute=30, second=0, microsecond=0)
    while d.timestamp() <= t:  # the 07:30 heartbeat, once a CT day
        if d.timestamp() > since:
            lines.append((d.timestamp(), f"hb:{d:%Y-%m-%d}", "07:30 heartbeat"))
        d += timedelta(days=1)
    lines.sort()
    days: dict = {}
    pushed, capped = [], []
    for ts, k, line in lines:
        cls = push_class(k, line) or "capped"
        dd = days.setdefault(day_key(ts), {"critical": 0, "capped": 0})
        if cls == "capped" and dd["capped"] >= DAY_CAP:
            capped.append((ts, line))
            continue
        dd[cls] += 1
        pushed.append((ts, cls, line))
    old = [r for r in con.execute(BREAKER_SQL, (since,))] + [r for r in con.execute(OLD_X18_SQL, (since,))]
    new_ids = {int(k[4:]) for _ts, k, _l in lines if k.startswith("x18:")}
    gone = Counter(re.sub(r"[-+]?[\d,.]+", "#", r["msg"] or "")[:72] for r in con.execute(OLD_X18_SQL, (since,))
                   if r["id"] not in new_ids)
    w = out.write
    w(f"204 dry run, events_log {now_ct(since):%m-%d %H:%M} - {now_ct(t):%m-%d %H:%M} CT ({hours:g} h), read-only: "
      "nothing pushed, alerts.log and alerts_state.json untouched\n")
    n_crit = sum(1 for p in pushed if p[1] == "critical")
    w(f"pushes as built (204): {len(pushed)} - critical {n_crit}, non-critical {len(pushed) - n_crit}; "
      f"over the {DAY_CAP} cap, not pushed: {len(capped)}\n")
    w(f"pushes before 204 from the same rows (the old filter, plus the heartbeat): "
      f"{len(old) + sum(1 for x in lines if x[1].startswith('hb:'))}\n")
    w("every line pushed (critical first):\n")
    for ts, cls, line in sorted(pushed, key=lambda p: (p[1] != "critical", p[0])):
        w(f"  {now_ct(ts):%m-%d %H:%M} CT {cls:<8} {line[:150]}\n")
    w("no longer pushed, by kind (the old filter's rows):\n")
    for kind, n in gone.most_common(25):
        w(f"  {n:>5}  {kind}\n")
    r = con.execute("SELECT pause_reason FROM daily WHERE day=? AND paused=1", (f"{now_ct(t):%Y-%m-%d}:live",)).fetchone()
    stale = [f"{x['process']} {int((t - (x['ts'] or 0)) / 60)} min" for x in
             con.execute("SELECT process, ts FROM heartbeats WHERE process IN ('engine','sniper','realtime')")
             if t - (x["ts"] or 0) >= STALE_S[x["process"]]]
    svc = []
    for s in SERVICES:
        try:
            svc.append(f"{s} {subprocess.run(['systemctl', 'is-active', s], capture_output=True, text=True, timeout=10).stdout.strip()}")
        except Exception:  # noqa: BLE001 - no systemctl here
            svc.append(f"{s} n/a")
    w(f"live state now (critical, pushed when it starts): halt {r['pause_reason'] if r else 'none'}; STOP file "
      f"{'set' if (ROOT / 'STOP').exists() else 'not set'}; stale heartbeats {', '.join(stale) or 'none'}; "
      f"services {'; '.join(svc)}\n")
    con.close()
    return {"pushed": len(pushed), "critical": n_crit, "capped_out": len(capped), "old": len(old), "lines": pushed}


if __name__ == "__main__":
    if "--dry-run" in sys.argv:
        hrs = float(sys.argv[sys.argv.index("--hours") + 1]) if "--hours" in sys.argv else 24.0
        dry_run(hrs)
        sys.exit(0)
    sys.exit(main())
