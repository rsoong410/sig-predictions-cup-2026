"""`sigcup status`: bankroll, open orders, paper P&L, Kalshi staleness, loop health."""

from __future__ import annotations

import time

from ..config import Config
from ..db import Store
from ..risk import RiskManager
from ..timeutil import fmt_local
from .view import View, multiplier_line


def _age(s: float | None) -> str:
    if s is None:
        return "-"
    if s < 120:
        return f"{s:.0f}s"
    if s < 7200:
        return f"{s / 60:.0f}m"
    return f"{s / 3600:.1f}h"


def status_text(cfg: Config, store: Store) -> str:
    v = View(cfg, store)
    rows = v.rows()
    lines = []
    live = cfg.trading.live
    lines.append(f"SIG Cup status  {fmt_local(time.time())} CT   mode: {'LIVE' if live else 'PAPER'}   "
                 f"trading.mode: {cfg.trading.mode}   config: {cfg.source_path or '(defaults)'}")
    risk = RiskManager(cfg, store)
    if risk.stop_requested():
        lines.append(f"!! STOP file present ({risk.stop_path()}): all order activity halted")
    paused = store.query("SELECT day, pause_reason FROM daily WHERE paused=1 ORDER BY day DESC LIMIT 3")
    for p in paused:
        lines.append(f"!! paused {p['day']}: {p['pause_reason']}")
    for hb in v.heartbeats():
        d = hb.get("detail") if isinstance(hb.get("detail"), dict) else {}
        if hb["process"] == "engine" and hb["status"] == "blind":
            what = [n for n, k in (("positions", d.get("positions_known")), ("open orders", d.get("orders_known")))
                    if k is False]
            lines.append(f"!! engine FAILING CLOSED: {' and '.join(what) or 'account state'} unreadable "
                         f"({_age(hb['age_s'])} ago): no new orders; maker quotes pulled")
        if hb["process"] == "engine" and d.get("breakers"):
            lines.append(f"!! API endpoints failing (circuit breaker open): {', '.join(d['breakers'])}")
    s = v.live_summary(rows) if live else v.paper_summary(rows)
    lines.append(multiplier_line(s, cfg.trading.starting_bankroll, live))
    if live:
        lines.append(f"bankroll@FV: {s.get('bankroll_at_fv')}  cash: {s.get('cash')}  platform value: "
                     f"{s.get('account_value_platform')}  open orders: {s.get('open_orders')}  {s.get('note', '')}")
    else:
        lines.append(f"paper bankroll@FV: {s['bankroll_at_fv']:,.2f}  paper P&L: {s['pnl']:+,.2f}  "
                     f"platform-style cash: {s['platform_cash']:,.2f}  open paper orders: {s['open_orders']}  fills: {s['fills']}")
    k = v.kalshi_staleness()
    if k.get("tickers"):
        lines.append(f"Kalshi: {k['tickers']} tickers, newest {_age(k['newest_age_s'])}, oldest {_age(k['oldest_age_s'])}, "
                     f"stale(>{cfg.fv.stale_after_s:.0f}s): {k['stale']}")
    else:
        lines.append("Kalshi: no quotes yet (run `sigcup kalshi poll`)")
    with_fv = sum(1 for r in rows if r.fv.has_fv)
    lines.append(f"markets: {len(rows)}  with FV: {with_fv}  low-conf: {sum(1 for r in rows if r.fv.has_fv and r.fv.low_conf)}"
                 f"  stale FV: {sum(1 for r in rows if r.fv.stale)}  positions: {sum(1 for r in rows if r.position)}")
    lb = v.leaderboard()
    if lb and lb.get("total"):
        mine = f"my rank {lb['my_rank']} of {lb['total']}" if lb.get("my_rank") else \
            f"not ranked yet ({lb['total']} ranked; you need one trade)"
        lines.append(f"leaderboard: {mine} ({_age(lb['age_s'])} ago); top: "
                     + ", ".join(f"#{t['rank']} {t['username']} {(t['pnl'] or 0):+,.0f}" for t in lb["top"][:3]))
    elif lb:
        lines.append(f"leaderboard: empty so far ({_age(lb['age_s'])} ago)")
    lines.append("loops:")
    for hb in v.heartbeats():
        d = hb.get("detail") or {}
        brief = ""
        if isinstance(d, dict):
            keys = [k for k in ("bankroll", "intents", "by_kind", "tickers", "quotes", "tops", "depth_reads", "error", "why",
                                "starts_in_s", "interval_s", "mode", "books_seen", "takes_sent", "skipped", "last_error")
                    if k in d and (k != "mode" or hb["process"] == "sniper")]
            brief = " ".join(f"{k}={d[k]}" for k in keys)
        flag = "" if hb["age_s"] < 180 else "  <-- STALE"
        lines.append(f"  {hb['process']:<8} {hb['status']:<8} {_age(hb['age_s']):>6} ago  pid {hb['pid']} on {hb['host']}  {brief}{flag}")
    recent = store.query("SELECT ts, process, level, msg FROM events_log WHERE level IN ('WARN','ERROR') ORDER BY ts DESC LIMIT 5")
    if recent:
        lines.append("recent warnings:")
        for r in recent:
            lines.append(f"  {fmt_local(r['ts'])} {r['process']} {r['level']}: {r['msg']}")
    ints = store.query("SELECT strategy, kind, COUNT(*) c FROM intents WHERE ts > ? GROUP BY strategy, kind", (time.time() - 3600,))
    if ints:
        lines.append("intents last hour: " + ", ".join(f"{r['strategy']}/{r['kind']}={r['c']}" for r in ints))
    opp = sorted((r for r in rows if r.gap_pts is not None and r.gap_pts > 0), key=lambda r: -r.gap_pts)[:5]
    if opp:
        lines.append("largest gaps now (FV vs touch): " + ", ".join(f"{r.short} {r.gap_pts:+.1f}pt" for r in opp))
    return "\n".join(lines)
