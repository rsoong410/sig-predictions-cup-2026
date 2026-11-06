"""The scoreboard (10-02 three-hour orders, step 2): the figures at the top of the digest, the 07:28 report and the
07:30 push. Read-only. Since the 10-03 morning orders (item 8) the headline is the bankroll at bid, the FV figure beside it:

0. the bankroll at bid for our size (10-03 afternoon item 3, the headline): cash + every position walked down the
   others' resting bids for its full quantity (NO held: the asks, mirrored; shares past the book's depth count 0),
   beside the best-bid figure (every share at the best bid) - our own resting orders taken out of the book; FV is shown
   only as one line, "if prices fell to Kalshi" (afternoon item 5);

1. the bankroll at FV (the engine's own reading when fresh, else cash + positions at FV);
2. the bankroll with the resale stock at its expected exit: every position with a resting close valued at
   p x exit price + (1 - p) x FV instead of FV, p = the share of the past entry-side sweeps (dumps for YES held, buy
   sweeps for NO held; 20k+ shares, the last 36 h of tape) followed within 12 h by an exit-side sweep one tick through
   the exit price (the depth ahead of us);
3. the realized cash profit since launch and over 24 h, from the platform's books: account value - unrealized P&L -
   the 100,000 start.
"""

from __future__ import annotations

import json
import time
from collections import defaultdict

TICK = 0.005
START = 100_000.0
SWEEP_MIN = 20_000.0
HOLD_S = 12 * 3600.0


def _sweeps(con, now: float, exs: set[str]) -> dict[str, dict[str, list[tuple[float, float]]]]:
    from .flow import direction, sweeps

    out: dict[str, dict[str, list]] = defaultdict(lambda: {"buy": [], "dump": []})
    if not exs:
        return out
    ph = ",".join("?" * len(exs))
    by: dict[str, list] = defaultdict(list)
    for ex, ts, px, sz in con.execute(f"SELECT exchange_id, ts, price, size FROM t_trades WHERE ts > ? AND exchange_id "
                                      f"IN ({ph}) ORDER BY exchange_id, ts, trade_id", (now - 36 * 3600.0, *sorted(exs))):
        by[str(ex)].append((float(ts), float(px), float(sz)))
    for ex, prints in by.items():
        for run in sweeps(prints):
            if sum(p[2] for p in run) < SWEEP_MIN:
                continue
            d = direction(run)
            if d > 0:
                out[ex]["buy"].append((run[0][0], max(p[1] for p in run)))
            elif d < 0:
                out[ex]["dump"].append((run[0][0], min(p[1] for p in run)))
    return out


def p_exit(s: dict | None, long_yes: bool, exit_px: float) -> float | None:
    """The share of past entry-side sweeps followed within 12 h by an exit-side sweep one tick through exit_px."""
    if not s:
        return None
    ent, out = (s["dump"], s["buy"]) if long_yes else (s["buy"], s["dump"])
    if not ent:
        return None
    hit = 0
    for te, _ in ent:
        if long_yes:
            hit += any(te < tb <= te + HOLD_S and hi >= exit_px + TICK - 1e-9 for tb, hi in out)
        else:
            hit += any(te < tb <= te + HOLD_S and lo <= exit_px - TICK + 1e-9 for tb, lo in out)
    return hit / len(ent)



def others_books(con, exs: set[str]) -> dict[str, tuple[list, list]]:
    """10-03 afternoon item 3: per exchange, the latest depth's bid and ask ladders (best first) less our own resting
    orders of the latest order snapshot: [(price, shares)] each."""
    own: dict[tuple[str, str, float], float] = defaultdict(float)
    try:
        snap = con.execute("SELECT MAX(ts) FROM order_snapshots").fetchone()[0]
        for e, side, px, q in (con.execute("SELECT exchange_id, side, price, qty FROM order_snapshots WHERE ts=?", (snap,))
                               if snap else []):
            if px is not None:
                own[(str(e), str(side), round(float(px), 3))] += float(q or 0.0)
    except Exception:  # no snapshots table
        pass
    out: dict[str, tuple[list, list]] = {}
    if not exs:
        return out
    ph = ",".join("?" * len(exs))
    for e, bids, asks in con.execute(f"SELECT exchange_id, bids, asks FROM t_book_depth_latest WHERE exchange_id IN ({ph})",
                                     tuple(sorted(exs))):
        e = str(e)
        try:
            b, a = json.loads(bids or "[]"), json.loads(asks or "[]")
        except ValueError:
            continue
        lb = [(float(p), float(q) - own.get((e, "bid", round(float(p), 3)), 0.0)) for p, q in b]
        la = [(float(p), float(q) - own.get((e, "ask", round(float(p), 3)), 0.0)) for p, q in a]
        out[e] = ([x for x in lb if x[1] > 1e-9], [x for x in la if x[1] > 1e-9])
    return out


def walk_value(q: float, bids: list, asks: list) -> float:
    """What q shares fetch walking the resting book now: YES held (q > 0) sold down the bids, NO held (q < 0) mirrored
    down the asks (a NO share fetches 1 - the YES ask it is bought back at); past the depth: 0."""
    left, got = abs(q), 0.0
    for p, n in (bids if q > 0 else asks):
        take = min(left, n)
        got += take * (p if q > 0 else 1.0 - p)
        left -= take
        if left <= 1e-9:
            break
    return got


def others_tops(con, exs: set[str]) -> dict[str, tuple[float | None, float | None]]:
    """10-03 morning item 8: per exchange, the best bid and ask in the latest depth less our own resting orders (the
    latest order snapshot): what we could sell into / buy from now. The top of book where no depth is stored."""
    own: dict[tuple[str, str, float], float] = defaultdict(float)
    try:
        snap = con.execute("SELECT MAX(ts) FROM order_snapshots").fetchone()[0]
        for e, side, px, q in (con.execute("SELECT exchange_id, side, price, qty FROM order_snapshots WHERE ts=?", (snap,))
                               if snap else []):
            if px is not None:
                own[(str(e), str(side), round(float(px), 3))] += float(q or 0.0)
    except Exception:  # no snapshots table
        pass
    out: dict[str, tuple[float | None, float | None]] = {}
    if not exs:
        return out
    ph = ",".join("?" * len(exs))
    for e, bids, asks in con.execute(f"SELECT exchange_id, bids, asks FROM t_book_depth_latest WHERE exchange_id IN ({ph})",
                                     tuple(sorted(exs))):
        e = str(e)
        try:
            b = json.loads(bids or "[]")
            a = json.loads(asks or "[]")
        except ValueError:
            continue
        bb = next((float(p) for p, q in b if float(q) - own.get((e, "bid", round(float(p), 3)), 0.0) > 1e-9), None)
        ba = next((float(p) for p, q in a if float(q) - own.get((e, "ask", round(float(p), 3)), 0.0) > 1e-9), None)
        out[e] = (bb, ba)
    for e, bb, ba in con.execute(f"SELECT exchange_id, best_bid, best_ask FROM t_book_top_latest WHERE exchange_id IN ({ph})",
                                 tuple(sorted(exs))):
        out.setdefault(str(e), (bb, ba))
    return out


STALE_DEPTH_S, STALE_DEPTH_MARKETS = 60.0, 50  # (10-10 13:5x item 3: stale depth, as B's guard and risk.stale_depth_* read it)


def stale_depth(con, now: float | None = None) -> int:
    """10-10 13:5x item 3: how many markets' latest depth is older than STALE_DEPTH_S (the book feed silent) - on that
    many, the walk is unreliable (a position whose stale depth no longer matches its top counts 0)."""
    now = time.time() if now is None else now
    try:
        return int(con.execute("SELECT COUNT(*) FROM t_book_depth_latest WHERE ts < ?", (now - STALE_DEPTH_S,)).fetchone()[0])
    except Exception:  # noqa: BLE001 - no depth table
        return 0


def bankroll_top(con) -> tuple[float | None, float | None]:
    """10-10 13:5x item 3: (bankroll at the top of book, its stock part) - cash + every position at the best bid (YES) or
    1 - the best ask (NO) of the latest top-of-book read (t_book_top_latest: REST, fresh while the depth feed is silent),
    our own orders included, as B's guard reads it; no price: 0."""
    p = con.execute("SELECT cash FROM t_portfolio WHERE cash IS NOT NULL ORDER BY ts DESC LIMIT 1").fetchone()
    pos_ts = con.execute("SELECT MAX(ts) FROM t_positions").fetchone()[0]
    if p is None or not pos_ts:
        return None, None
    pos = {str(e): float(q or 0.0) for e, q in con.execute("SELECT exchange_id, quantity FROM t_positions WHERE ts=?",
                                                            (pos_ts,)) if abs(float(q or 0.0)) > 1e-9}
    tops = {str(e): (bb, ba) for e, bb, ba in con.execute("SELECT exchange_id, best_bid, best_ask FROM t_book_top_latest")}
    stock = 0.0
    for e, q in pos.items():
        bb, ba = tops.get(e, (None, None))
        if q > 0 and bb is not None:
            stock += q * float(bb)
        elif q < 0 and ba is not None:
            stock += -q * (1.0 - float(ba))
    return float(p[0] or 0.0) + stock, stock


def bankroll_size(con) -> tuple[float | None, float | None]:
    """10-03 afternoon item 3: (bankroll at bid for our size, its stock part) - cash + every position walked down the
    others' resting bids for its full quantity."""
    p = con.execute("SELECT cash FROM t_portfolio WHERE cash IS NOT NULL ORDER BY ts DESC LIMIT 1").fetchone()
    pos_ts = con.execute("SELECT MAX(ts) FROM t_positions").fetchone()[0]
    if p is None or not pos_ts:
        return None, None
    pos = {str(e): float(q or 0.0) for e, q in con.execute("SELECT exchange_id, quantity FROM t_positions WHERE ts=?",
                                                            (pos_ts,)) if abs(float(q or 0.0)) > 1e-9}
    books = others_books(con, set(pos))
    stock = sum(walk_value(q, *books.get(e, ([], []))) for e, q in pos.items())
    return float(p[0] or 0.0) + stock, stock


def bankroll_bid(con) -> tuple[float | None, float | None, float | None]:
    """10-03 morning item 8: (bankroll at bid, its stock part, cash) - cash (the latest portfolio read) + every position
    at the current best bid for our side (no bid: worth 0 here)."""
    p = con.execute("SELECT cash FROM t_portfolio WHERE cash IS NOT NULL ORDER BY ts DESC LIMIT 1").fetchone()
    pos_ts = con.execute("SELECT MAX(ts) FROM t_positions").fetchone()[0]
    if p is None or not pos_ts:
        return None, None, None
    pos = {str(e): float(q or 0.0) for e, q in con.execute("SELECT exchange_id, quantity FROM t_positions WHERE ts=?",
                                                            (pos_ts,)) if abs(float(q or 0.0)) > 1e-9}
    tops = others_tops(con, set(pos))
    stock = 0.0
    for e, q in pos.items():
        bb, ba = tops.get(e, (None, None))
        if q > 0 and bb is not None:
            stock += q * float(bb)
        elif q < 0 and ba is not None:
            stock += -q * (1.0 - float(ba))
    cash = float(p[0] or 0.0)
    return cash + stock, stock, cash

def compute(con, now: float | None = None, top_when_stale: bool | None = None) -> dict:
    """`top_when_stale` (10-10 13:5x item 3; None = env SIGCUP_ATBID_TOP_WHEN_STALE set to 1): with the depth older than
    60 s on 50+ markets the headline is the top-of-book figure; flagged either way (stale_depth, stale_top)."""
    now = time.time() if now is None else now
    if top_when_stale is None:
        import os

        top_when_stale = os.environ.get("SIGCUP_ATBID_TOP_WHEN_STALE", "") == "1"
    out: dict = {"now": now}
    bank = None
    r = con.execute("SELECT ts, detail FROM heartbeats WHERE process='engine'").fetchone()
    if r is not None and now - float(r[0] or 0.0) < 900:
        try:
            bank = (json.loads(r[1] or "{}") or {}).get("bankroll")
        except ValueError:
            bank = None
    pos_ts = con.execute("SELECT MAX(ts) FROM t_positions").fetchone()[0]
    positions = {str(e): (float(q or 0.0), ac) for e, q, ac in con.execute(
        "SELECT exchange_id, quantity, avg_cost FROM t_positions WHERE ts=?", (pos_ts,))} if pos_ts else {}
    mids = {str(e): m for e, m in con.execute("SELECT exchange_id, market_id FROM t_markets")}
    fv = {m: float(f) for m, f in con.execute(
        "SELECT f.market_id, f.fv FROM fv_log f JOIN (SELECT market_id, MAX(ts) t FROM fv_log WHERE fv IS NOT NULL "
        "GROUP BY market_id) l ON l.market_id=f.market_id AND l.t=f.ts")}
    if bank is None:
        p = con.execute("SELECT cash FROM t_portfolio ORDER BY ts DESC LIMIT 1").fetchone()
        if p is not None:
            bank = float(p[0] or 0.0) + sum((q * fv[mids[e]] if q > 0 else -q * (1.0 - fv[mids[e]]))
                                            for e, (q, _) in positions.items() if mids.get(e) in fv)
    out["bankroll_fv"] = bank
    try:  # 10-03 morning item 8: the best-bid figure
        out["bankroll_bid"], out["stock_bid"], out["cash"] = bankroll_bid(con)
    except Exception:  # noqa: BLE001 - no book tables
        out["bankroll_bid"] = out["stock_bid"] = out["cash"] = None
    try:  # 10-03 afternoon item 3: the headline - at bid for our size
        out["bankroll_size"], out["stock_size"] = bankroll_size(con)
    except Exception:  # noqa: BLE001
        out["bankroll_size"] = out["stock_size"] = None
    # 10-10 13:5x item 3: with the depth older than 60 s on 50+ markets the walk is unreliable - the top-of-book figure is
    # the headline when asked (the walk kept beside it), and the stale count is flagged either way
    out["stale_depth"] = stale_depth(con, now)
    out["bankroll_size_walk"], out["stale_top"] = out["bankroll_size"], False
    try:
        out["bankroll_top"], out["stock_top"] = bankroll_top(con)
    except Exception:  # noqa: BLE001 - no top-of-book table
        out["bankroll_top"] = out["stock_top"] = None
    if top_when_stale and out["stale_depth"] >= STALE_DEPTH_MARKETS and out["bankroll_top"] is not None:
        out["bankroll_size"], out["stock_size"], out["stale_top"] = out["bankroll_top"], out["stock_top"], True
    try:
        snap = con.execute("SELECT MAX(ts) FROM order_snapshots").fetchone()[0]
    except Exception:  # no snapshots table (tools/flags.py makes it)
        snap = None
    exits: dict[str, list] = defaultdict(list)
    if snap:
        for e, side, px, strat in con.execute("SELECT exchange_id, side, price, strategy FROM order_snapshots WHERE ts=?",
                                              (snap,)):
            if (strat or "").startswith(("unwind", "risk")) and px is not None:
                exits[str(e)].append((side, float(px)))
    stock = []
    for e, (q, _ac) in positions.items():
        f = fv.get(mids.get(e))
        if f is None or abs(q) < 1e-9:
            continue
        xs = [px for s, px in exits.get(e, []) if s == ("ask" if q > 0 else "bid")]
        if xs:
            stock.append((e, q, f, min(xs) if q > 0 else max(xs)))
    try:
        sw = _sweeps(con, now, {e for e, *_ in stock})
    except Exception:  # no tape table
        sw = {}
    adj = pw = cw = 0.0
    n = 0
    for e, q, f, x in stock:
        p = p_exit(sw.get(e), q > 0, x)
        if p is None:
            continue
        adj += abs(q) * (p * (x - f) if q > 0 else p * (f - x))
        c = abs(q) * (f if q > 0 else 1.0 - f)
        pw += c * p
        cw += c
        n += 1
    out["bankroll_exit"] = None if bank is None else bank + adj
    out["resale_n"], out["resale_p"] = n, (pw / cw if cw else None)

    def realized_at(t: float):
        row = con.execute("SELECT ts, account_value, unrealized FROM t_portfolio WHERE ts <= ? AND account_value IS NOT "
                          "NULL AND unrealized IS NOT NULL ORDER BY ts DESC LIMIT 1", (t,)).fetchone()
        return None if row is None else (float(row[1]) - float(row[2]) - START, float(row[0]))

    rn, r24 = realized_at(now), realized_at(now - 86400.0)
    out["realized_launch"] = rn[0] if rn else None
    out["realized_24h"] = (rn[0] - r24[0]) if (rn and r24) else None
    # 10-03 night item 9: SIG's own account value (the site's figure: cash + each position at its price), as last read
    sv = con.execute("SELECT ts, account_value FROM t_portfolio WHERE account_value IS NOT NULL ORDER BY ts DESC LIMIT 1").fetchone()
    out["sig_value"] = float(sv[1]) if sv else None
    out["sig_value_ts"] = float(sv[0]) if sv else None
    return out


def lines(sb: dict) -> list[str]:
    """10-03 afternoon items 3 and 5: the headline is the bankroll at bid for our size, beside the best-bid figure; FV
    only as one line, "if prices fell to Kalshi"; then the realized cash."""
    def m(v, sign=False):
        return "n/a" if v is None else (f"{v:+,.0f}" if sign else f"{v:,.0f}")

    n_st = int(sb.get("stale_depth") or 0)  # (10-10 13:5x item 3: the stale-depth flag, and the top-of-book headline)
    stale = ("" if n_st < STALE_DEPTH_MARKETS else
             (f" | DEPTH STALE on {n_st} markets: the headline is the top-of-book figure (the walk read {m(sb.get('bankroll_size_walk'))})"
              if sb.get("stale_top") else f" | DEPTH STALE on {n_st} markets: the walk may undercount (top of book {m(sb.get('bankroll_top'))})"))
    return [f"Bankroll at bid for our size: {m(sb.get('bankroll_size'))} (cash {m(sb.get('cash'))} + stock walked down the "
            f"resting bids {m(sb.get('stock_size'))}) | at the best bid: {m(sb.get('bankroll_bid'))} | SIG's account value: "
            f"{m(sb.get('sig_value'))}" + stale,
            f"If prices fell to Kalshi: {m(sb.get('bankroll_fv'))}",
            f"Realized cash profit: {m(sb.get('realized_launch'), True)} since launch, {m(sb.get('realized_24h'), True)} "
            "over 24 h (platform books: account value - unrealized - 100,000)"]
