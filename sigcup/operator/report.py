"""`sigcup report`: what the strategies did and would have made (paper or live intents).

Paper P&L per strategy is marked at the current FV: for each paper fill, value at FV minus
cost. That is the honest "edge captured" measure before settlement.
"""

from __future__ import annotations

import time
from collections import defaultdict

from ..config import Config
from ..db import Store
from .view import View, multiplier_line


def counterfactual_lines(store: Store, since: float) -> list[str]:
    """Logged-only alternatives (e.g. the taker at t = 2), collapsed into episodes: one per market, side
    and price while it keeps showing up loop after loop. Markout: FV 10 min later vs the price."""
    rows = store.query("SELECT * FROM counterfactuals WHERE ts > ? ORDER BY name, market_id, side, price, ts", (since,))
    if not rows:
        return []
    eps: list[dict] = []
    for r in rows:
        key = (r["name"], r["market_id"], r["side"], r["price"])
        if eps and eps[-1]["key"] == key and r["ts"] - eps[-1]["last"] <= 90:
            eps[-1]["last"] = r["ts"]
            eps[-1]["loops"] += 1
        else:
            eps.append({"key": key, "first": r["ts"], "last": r["ts"], "loops": 1, "r": r})
    out = []
    for name in sorted({e["key"][0] for e in eps}):
        es = [e for e in eps if e["key"][0] == name]
        edge = sum((e["r"]["edge_pts"] or 0) / 100 * e["r"]["qty"] for e in es)
        mo, n_mo = 0.0, 0
        for e in es:
            r = e["r"]
            later = store.one("SELECT fv FROM fv_log WHERE market_id=? AND ts>=? ORDER BY ts LIMIT 1",
                              (r["market_id"], e["first"] + 600))
            if later and later["fv"] is not None and r["price"] is not None:
                mo += ((later["fv"] - r["price"]) if r["side"] == "bid" else (r["price"] - later["fv"])) * r["qty"]
                n_mo += 1
        durs = sorted(e["last"] - e["first"] for e in es)
        low = sum(1 for e in es if e["r"]["fv_conf"] == "low")
        out.append(f"counterfactual {name} (logged, never sent): {len(es)} opportunities in "
                   f"{len({e['key'][1] for e in es})} markets; avg edge "
                   f"{sum(e['r']['edge_pts'] or 0 for e in es) / len(es):.1f} pts; edge x size at FV {edge:+,.0f}; "
                   f"markout 10 min {mo:+,.0f} ({n_mo} measured); lasted median {durs[len(durs) // 2]:.0f} s; "
                   f"low-conf FV {low}")
    return out


def digest_text(cfg: Config, store: Store, client, hours: float = 2.0, now: float | None = None) -> str:
    """The 2-hourly live report: multiplier, fills by strategy/ladder level (from GET /portfolio/fills,
    joined to the intent that placed each order), taker activity, rejects and 429s, open orders, health."""
    from ..timeutil import fmt_local, parse_iso

    now = time.time() if now is None else now
    since = now - hours * 3600
    v = View(cfg, store, clock=lambda: now)
    live = cfg.trading.live
    rows = v.rows(live=live)
    s = v.live_summary(rows) if live else v.paper_summary(rows)
    fv_by_ex = {r.exchange_id: r.fv.fv for r in rows if r.fv.fv is not None}
    lines = [f"SIG Cup digest, last {hours:g} h ({fmt_local(since)} -> {fmt_local(now)} CT), {'LIVE' if live else 'PAPER'}",
             multiplier_line(s, cfg.trading.starting_bankroll, live)]
    # fills (the platform's record), attributed to the strategy / ladder level that placed the order
    try:
        fills = [f for f in client.fills(limit=200, max_pages=5)
                 if (t := parse_iso(f.get("createdAt") or f.get("filledAt"))) is not None and t.timestamp() >= since]
    except Exception as e:  # the report must not die with the API
        fills, lines = [], lines + [f"fills: unreadable ({e})"]
    by: dict[str, dict[str, float]] = defaultdict(lambda: {"n": 0, "sh": 0.0, "edge0": 0.0, "edge": 0.0})
    for f in fills:
        r = store.one("SELECT o.action, i.strategy, i.fv FROM t_orders o LEFT JOIN intents i ON i.intent_id=o.intent_id "
                      "WHERE o.order_id=?", (str(f.get("orderId")),))
        strat = (r["strategy"] if r and r["strategy"] else "manual/unknown")
        q = float(f.get("quantity") or 0)
        px = float(f.get("price") or 0)
        sgn = 1 if (r and r["action"] == "sell") else -1  # YES sold: + (price - FV); bought: + (FV - price)
        b = by[strat]
        b["n"] += 1
        b["sh"] += q
        if r and r["fv"] is not None:
            b["edge0"] += sgn * (px - r["fv"]) * q
        cur = fv_by_ex.get(str(f.get("exchangeId")))
        if cur is not None and r:
            b["edge"] += sgn * (px - cur) * q
    if fills:
        lines.append(f"fills: {len(fills)} ({sum(b['sh'] for b in by.values()):,.0f} sh); edge vs FV at decision / now:")
        for k in sorted(by, key=lambda k: (not k.startswith("ladder"), -float(k[6:] or 0) if k.startswith("ladder") else 0, k)):
            b = by[k]
            lines.append(f"  {k:<15} {b['n']:>4} fills {b['sh']:>8,.0f} sh   {b['edge0']:>+9,.1f} / {b['edge']:>+9,.1f}")
    else:
        lines.append("fills: none in the window")
    ints = store.query("SELECT strategy, kind, status, COUNT(*) n FROM intents WHERE ts > ? AND mode = ? "
                       "GROUP BY strategy, kind, status", (since, "live" if live else "paper"))
    takes = [r for r in ints if r["kind"] == "take"]
    if takes:
        lines.append("taker orders: " + ", ".join(f"{r['strategy']} {r['status']} {r['n']}" for r in takes))
    bad = store.query("SELECT status, result FROM intents WHERE ts > ? AND status IN ('rejected','failed','unknown')",
                      (since,))
    lines.append(f"rejected/failed/unknown placements: {len(bad)}"
                 + ("; e.g. " + "; ".join(str(r["result"])[:100] for r in bad[:3]) if bad else ""))
    rl = store.one("SELECT COUNT(*) c FROM events_log WHERE ts > ? AND (msg LIKE '%429%' OR data LIKE '%429%' "
                   "OR data LIKE '%RATE_LIMIT%' OR msg LIKE '%rate limit%')", (since,))["c"]
    errs = store.query("SELECT level, msg, COUNT(*) n FROM events_log WHERE ts > ? AND level IN ('WARN','ERROR') "
                       "GROUP BY level, msg ORDER BY n DESC LIMIT 5", (since,))
    lines.append(f"429s / rate-limit events: {rl}")
    if errs:
        lines.append("warnings: " + "; ".join(f"{r['level']} x{r['n']} {r['msg'][:70]}" for r in errs))
    oo = store.query("SELECT i.strategy, COUNT(*) n FROM t_orders o LEFT JOIN intents i ON i.intent_id=o.intent_id "
                     "WHERE o.open=1 GROUP BY i.strategy") if live else \
        store.query("SELECT strategy, COUNT(*) n FROM paper_orders WHERE status='open' GROUP BY strategy")
    lines.append("open orders: " + (", ".join(f"{r['strategy'] or '?'} {r['n']}" for r in oo) or "none"))
    for hb in v.heartbeats():
        d = hb.get("detail") if isinstance(hb.get("detail"), dict) else {}
        lines.append(f"  {hb['process']:<8} {hb['status']:<7} {hb['age_s']:>5.0f}s ago"
                     + (f"  breakers={d.get('breakers')}" if d.get("breakers") else "")
                     + ("  <-- STALE" if hb["age_s"] > 180 else ""))
    paused = store.query("SELECT day, pause_reason FROM daily WHERE paused=1 ORDER BY day DESC LIMIT 1")
    if paused:
        lines.append(f"!! PAUSED {paused[0]['day']}: {paused[0]['pause_reason']}")
    from ..risk import RiskManager

    if RiskManager(cfg).stop_requested():
        lines.append("!! STOP file present: trading halted")
    return "\n".join(lines)


def report_text(cfg: Config, store: Store, hours: float = 24.0) -> str:
    since = time.time() - hours * 3600
    v = View(cfg, store)
    rows = v.rows(live=False)
    fv_by_ex = {r.exchange_id: r.fv.fv for r in rows if r.fv.fv is not None}
    title = {r.exchange_id: r.short for r in rows}
    lines = [f"Report (last {hours:g} h)"]
    live = cfg.trading.live
    s = v.live_summary(v.rows(live=True)) if live else v.paper_summary(rows)
    lines.append(multiplier_line(s, cfg.trading.starting_bankroll, live))

    ints = store.query(
        "SELECT strategy, kind, mode, status, COUNT(*) n FROM intents WHERE ts > ? GROUP BY strategy, kind, mode, status "
        "ORDER BY strategy, kind", (since,))
    lines.append("intents:")
    for r in ints:
        lines.append(f"  {r['mode']:<5} {r['strategy']:<15} {r['kind']:<6} {r['status']:<14} {r['n']:>6}")

    fills = store.query("SELECT * FROM paper_fills WHERE ts > ? ORDER BY ts", (since,))
    by_strat: dict[str, dict[str, float]] = defaultdict(lambda: {"fills": 0, "shares": 0.0, "cost": 0.0, "edge": 0.0})
    by_mkt: dict[str, float] = defaultdict(float)
    for f in fills:
        fv = fv_by_ex.get(f["exchange_id"])
        s = by_strat[f["strategy"] or "?"]
        s["fills"] += 1
        s["shares"] += abs(f["yes_qty"])
        s["cost"] += abs(f["yes_qty"]) * (f["price"] if f["yes_qty"] > 0 else 1 - f["price"])
        if fv is not None:
            e = f["yes_qty"] * (fv - f["price"])  # value at FV minus cost, in YES-space convention
            s["edge"] += e
            by_mkt[f["exchange_id"]] += e
    if fills:
        lines.append("paper fills marked at current FV:")
        for k, s in sorted(by_strat.items(), key=lambda kv: -kv[1]["edge"]):
            lines.append(f"  {k:<15} fills {s['fills']:>5}  shares {s['shares']:>10,.0f}  cost {s['cost']:>11,.0f}  "
                         f"edge@FV {s['edge']:>+10,.2f}")
        best = sorted(by_mkt.items(), key=lambda kv: -abs(kv[1]))[:8]
        lines.append("  biggest markets: " + ", ".join(f"{title.get(ex, ex)} {e:+,.0f}" for ex, e in best))
    else:
        lines.append("paper fills: none in window")

    lines += counterfactual_lines(store, since)

    rej = store.query("SELECT result FROM intents WHERE ts > ? AND status IN ('rejected','failed') LIMIT 5", (since,))
    if rej:
        lines.append("recent rejections (live):")
        for r in rej:
            lines.append(f"  {str(r['result'])[:160]}")
    return "\n".join(lines)
