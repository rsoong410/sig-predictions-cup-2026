"""Sweeps on the tape, and each market's two-way flow (your 10-01 17:50 B6).

A sweep is a run of prints on one exchange, each within GAP_S of the previous, prices moving one way (tick
rule), with at least two prints or MIN_SWEEP_SHARES shares. Its direction: +1 when the price rose through the
offers (someone bought YES), -1 when it fell through the bids (someone sold YES). A single-print run has no
tick-rule direction and is not counted.

two_way(): sweeps per hour in EACH direction over the last hours on the tape (t_trades, continuous since the
realtime feed went live). The smaller rate is the market's cycle rate: a catch on one side is closed by a sweep
the other way, so a market swept only one way parks its catches.
"""

from __future__ import annotations

from collections import defaultdict

GAP_S = 2.0
MIN_SWEEP_SHARES = 5000


def sweeps(prints: list[tuple[float, float, float]]) -> list[list[tuple[float, float, float]]]:
    """prints: (ts, price, size) for one exchange, sorted by ts. Runs within GAP_S, monotone in price."""
    out: list[list[tuple[float, float, float]]] = []
    run: list[tuple[float, float, float]] = []
    direction = 0
    for p in prints:
        if run and p[0] - run[-1][0] <= GAP_S:
            step = (p[1] > run[-1][1]) - (p[1] < run[-1][1])
            if step == 0 or direction == 0 or step == direction:
                direction = direction or step
                run.append(p)
                continue
        if len(run) >= 2 or (run and run[0][2] >= MIN_SWEEP_SHARES):
            out.append(run)
        run, direction = [p], 0
    if len(run) >= 2 or (run and run[0][2] >= MIN_SWEEP_SHARES):
        out.append(run)
    return out


def direction(run: list[tuple[float, float, float]]) -> int:
    return (run[-1][1] > run[0][1]) - (run[-1][1] < run[0][1])


def two_way(store, now: float, hours: float = 3.0, exchanges=None, min_shares: float = 1000.0) -> dict[str, tuple[float, float, float, float]]:
    """{exchange_id: (buy sweeps/h, sell sweeps/h, buy shares/h, sell shares/h)} over the last `hours` of the
    tape, counting sweeps of at least `min_shares` (two 100-share prints are not a sweep that cycles a catch)."""
    t0 = now - hours * 3600
    by_ex: dict[str, list[tuple[float, float, float]]] = defaultdict(list)
    try:  # (ts <= now: a window held at the tape's last good coverage, item 9, ends there)
        rows = store.query("SELECT exchange_id, ts, price, size FROM t_trades WHERE ts > ? AND ts <= ? "
                           "ORDER BY exchange_id, ts, trade_id", (t0, now))
    except Exception:  # no tape table yet
        return {}
    want = {str(x) for x in exchanges} if exchanges is not None else None
    for r in rows:
        if want is None or r["exchange_id"] in want:
            by_ex[r["exchange_id"]].append((r["ts"], r["price"], float(r["size"])))
    out: dict[str, tuple[float, float, float, float]] = {}
    for ex, prints in by_ex.items():
        b = s = qb = qs = 0.0
        for run in sweeps(prints):
            d = direction(run)
            q = sum(x[2] for x in run)
            if d == 0 or q < min_shares:
                continue
            if d > 0:
                b, qb = b + 1, qb + q
            else:
                s, qs = s + 1, qs + q
        out[ex] = (b / hours, s / hours, qb / hours, qs / hours)
    return out
