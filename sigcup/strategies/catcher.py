"""Extreme catchers (10-01 pm strategy, C(i)) and wall stepping (your decisions 10-01 15:05).

Levels, per market (each its own strategy tag, so fills are attributed per level):
* Generic ladder, every market, both sides: bids at catcher.bid_levels and offers at catcher.ask_levels
  (two each since 15:05: 0.01 / 0.10 and 0.99 / 0.90). The outermost level needs only the normal minimum
  edge; the inner one is quoted only while its edge at FV exceeds catcher.inner_edge_pts (20).
* Wall stepping, catcher.wall_exchanges only (the hot markets): when another participant rests a large
  order (a level of >= catcher.wall_min_qty shares, ex our own) at least catcher.far_edge_pts (20) from
  FV, our level goes one tick (0.005) inside the innermost such wall, so a sweep reaches us first. If
  they step inside us, the next loop re-steps; never inside the floor (20 pts of edge at FV). Tag
  "catcher:wall-a" / "catcher:wall-b" (the price moves with the wall).

Sizing (plan in Engine._catchers, per race):
* A level at least far_edge_pts from FV is sized to a sweep: catcher.wall_notional (walls) or
  catcher.generic_notional SUSQies of the sweeper's money at our price (a sweep buying YES pays p a
  share; one selling YES pays 1 - p), capped per race by CASH AT RISK: catcher.race_cash_cap_pct (15%)
  of bankroll, minus the cost of what the race already holds from catches (your legacy carry excluded
  when catcher.cap_excludes_held). Walls are funded first, then the ladder splits what is left.
* A level closer than far_edge_pts keeps the 10%-at-FV cap (catcher.race_cap_pct).
* Placement is throttled (catcher.max_new_per_loop: the platform takes resting orders at 3-16 s each):
  wall markets first, then by how often each market was swept (extreme prints on the tape).

A level whose edge fell below its threshold is pulled (urgently when below the minimum edge). On a stale
FV only the levels within catcher.stale_pull_pts of FV are pulled (F14). Off on election night.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..config import Config
from ..prices import TICK, ask_price, bid_price, pts
from .base import PRIORITY_CANCEL, PRIORITY_QUOTE, PRIORITY_URGENT_CANCEL, Intent, MarketState, book_summary

NAME = "catcher"
PRIORITY_CATCHER = PRIORITY_QUOTE + 10  # after the maker's and the ladder's quotes
PRIORITY_WALL = PRIORITY_QUOTE + 5  # wall steps before the generic ladder


def tag(side: str, price: float) -> str:
    return f"{NAME}:{'b' if side == 'bid' else 'a'}{price:.3f}"


def wall_tag(side: str) -> str:
    return f"{NAME}:wall-{'b' if side == 'bid' else 'a'}"


def sweeper_px(side: str, p: float) -> float:
    """What a sweep pays a share when it fills our level: buying YES at our offer, or selling YES into our
    bid (= buying NO at 1 - p)."""
    return p if side == "ask" else 1.0 - p


def cash_px(side: str, p: float) -> float:
    """Our cash at risk a share if the level fills: a YES bought at p, or a NO bought at 1 - p."""
    return p if side == "bid" else 1.0 - p


@dataclass
class Level:
    tag: str
    side: str
    price: float
    edge: float  # at FV, in price units
    kind: str  # "wall" | "far" | "near"
    want: int = 0  # shares the sweep sizing asks for (before the race cap)
    qty: int = 0  # final size after the race caps
    note: str = ""
    trimmed: bool = False  # cut to fit the free cash (rule 3): the resting order may not exceed it
    first: bool = False  # 21:2x decision 4: an always-funded ladder level (funded before every other wall)
    weight: float = 0.0  # its share of that ladder's cash
    rank: tuple = (4, 0.0)  # overnight A2 funding order: (group, order) - a RI R, b named seller, c seller, e the rest
    fade: bool = False  # four-day item 4: a near-certain fade (its own caps, outside the race cap)
    epch: float = 0.0  # expected edge per unit of cash per hour (the wall fit), for the wall order (item 3)
    ev: float = 0.0  # add-on 4 item 1: a cheap-side order's expected value per share (sweeps x share reaching x spread)
    roch: float | None = None  # 10-04 add-on T1: a cheap-side order's expected return on cash per hour held
    no_hold: bool = False  # 10-05 item 5: a resting order near this level is not held for it (a no-exit sale's hold here)
    dump_cash: float = 0.0  # 10-05 item 7: the cash of a dump-size bid past its ranked size - the extra (its own caps)
    cut: dict | None = None  # 10-06 14:2x A20: what cut this bid and the amounts (Engine: heartbeat bid_cuts)


HOLD_FAMILIES = (NAME + ":wall-c", NAME + ":wall-r")  # 10-05 item 5: the cheap side's bids and the round trips


def mine(ms: MarketState) -> dict[str, list]:
    out: dict[str, list] = {}
    for o in ms.open_orders:
        m = ms.quote_meta.get(o.order_id)
        if o.open and m is not None and m.strategy.startswith(NAME + ":"):
            out.setdefault(m.strategy, []).append(o)
    return out


def wanted_levels(ms: MarketState, cfg: Config) -> list[tuple[str, float, float]]:
    """(side, price, edge) of every generic ladder level to quote now, outermost first per side."""
    c = cfg.catcher
    fv = ms.fv.fv
    assert fv is not None
    out = []
    for side, levels in (("bid", sorted(c.bid_levels)), ("ask", sorted(c.ask_levels, reverse=True))):
        for k, p in enumerate(levels):
            edge = (fv - p) if side == "bid" else (p - fv)
            need = cfg.maker.min_edge_pts if k == 0 else c.inner_edge_pts
            if edge * 100 > need + 1e-9 or (k == 0 and edge * 100 >= need - 1e-9):
                out.append((side, p, edge))
    return out


def wall_target(ms: MarketState, cfg: Config, side: str, our_px: float | None = None) -> tuple[float, str] | None:
    """(our price, why) for the wall level on `side`: one tick inside the innermost level of OTHERS' orders
    with >= wall_min_qty shares, but never closer to FV than catcher.wall_floor_pts (5 pts since 10-01 15:50):
    when the front of the war is inside the floor we sit AT the floor and wait (your 15:50 rule 4).
    Sticky and inward-only: a resting wall order (our_px) still ahead of every wall stays where it is (its
    queue position), also when the book shows no wall right now."""
    c = cfg.catcher
    fv = ms.fv.fv
    assert fv is not None
    book = ms.book_ex_own or ms.book  # others' orders only: our own wall must not be stepped inside
    floor = pts(c.wall_floor_pts)
    ask = side == "ask"
    if (fv + floor > 0.995 + 1e-9) if ask else (fv - floor < 0.005 - 1e-9):
        return None  # no price on this side clears the floor (the grid ends at 0.005 / 0.995)
    lim = ask_price(fv + floor) if ask else bid_price(fv - floor)
    ok_ours = our_px is not None and ((our_px >= lim - 1e-9) if ask else (our_px <= lim + 1e-9))
    lv_side = (book.asks if ask else book.bids) if book is not None else []
    walls = [lv for lv in lv_side if lv.quantity >= c.wall_min_qty]
    if not walls:
        return (our_px, "holding: no wall in view") if ok_ours else None
    w = min(walls, key=lambda lv: lv.price) if ask else max(walls, key=lambda lv: lv.price)
    if ok_ours and ((our_px <= w.price + 1e-9) if ask else (our_px >= w.price - 1e-9)):
        return our_px, f"ahead of a {w.quantity:,.0f}-share wall at {w.price:.3f}"
    px = max(lim, round(w.price - TICK, 3)) if ask else min(lim, round(w.price + TICK, 3))
    if not (0.005 - 1e-9 <= px <= 0.995 + 1e-9):
        return (our_px, "holding") if ok_ours else None
    if abs(px - lim) < 1e-9 and ((w.price < lim - 1e-9) if ask else (w.price > lim + 1e-9)):
        return px, f"at the {c.wall_floor_pts:g}-pt floor: the front ({w.quantity:,.0f} at {w.price:.3f}) is inside it"
    return px, f"one tick inside a {w.quantity:,.0f}-share wall at {w.price:.3f}"


def always_ladder(ms: MarketState, cfg: Config, spec: dict, reach: float | None) -> list[Level]:
    """21:2x strategist decision 4 (RI Senate R): a ladder of resting orders on spec['side'] from spec['min_price']
    (never inside the wall floor) to `reach`, the furthest price the last sweeps that way reached; the deeper half
    (further from FV) carries spec['deep_share'] of the cash. Tagged as walls (write priority B7); sizes later."""
    c = cfg.catcher
    fv = ms.fv.fv
    assert fv is not None
    side = str(spec.get("side", "ask"))
    ask = side == "ask"
    floor = pts(c.wall_floor_pts)
    if spec.get("groups"):
        return _grouped_ladder(ms, cfg, spec, side, fv, floor)
    n = max(1, int(spec.get("levels", 6)))
    deep_share = min(1.0, max(0.0, float(spec.get("deep_share", 2.0 / 3.0))))
    if ask:
        lo = max(float(spec.get("min_price", 0.11)), ask_price(fv + floor))
        hi = min(0.995, max(lo, reach if reach is not None else lo))
    else:
        lo = min(float(spec.get("max_price", 0.89)), bid_price(fv - floor))
        hi = max(0.005, min(lo, reach if reach is not None else lo))
    mid = (lo + hi) / 2.0
    n_deep = (n + 1) // 2
    n_shallow = n - n_deep
    shallow = [lo + (mid - lo) * k / n_shallow for k in range(n_shallow)] if n_shallow else []
    deep = [mid + (hi - mid) * k / max(1, n_deep - 1) for k in range(n_deep)] if n_deep else []
    rnd = ask_price if ask else bid_price
    w_sh = (1.0 - deep_share) / len(shallow) if shallow else 0.0
    w_dp = deep_share / len(deep) if deep else 0.0
    if not shallow:
        w_dp = 1.0 / len(deep)
    if not deep:
        w_sh = 1.0 / len(shallow)
    weights: dict[float, float] = {}
    for prices, w in ((shallow, w_sh), (deep, w_dp)):
        for p in prices:
            q = round(rnd(p), 3)
            if (ask and lo - 1e-9 <= q <= hi + 1e-9) or (not ask and hi - 1e-9 <= q <= lo + 1e-9):
                weights[q] = weights.get(q, 0.0) + w
    others = ms.others
    out = []
    for p, w in sorted(weights.items()):
        if others is not None and ((ask and others.best_bid is not None and p <= others.best_bid + 1e-9)
                                   or (not ask and others.best_ask is not None and p >= others.best_ask - 1e-9)):
            continue  # never cross the book
        edge = (p - fv) if ask else (fv - p)
        out.append(Level(f"{NAME}:wall-l{'a' if ask else 'b'}{p:.3f}", side, p, edge, "wall", want=10**9,
                         note=f"always-funded ladder {lo:.3f}-{hi:.3f}", first=True, weight=w, rank=(0, -edge)))
    tot = sum(lv.weight for lv in out)
    for lv in out:
        lv.weight = lv.weight / tot if tot else 0.0
    return out


def _grouped_ladder(ms: MarketState, cfg: Config, spec: dict, side: str, fv: float, floor: float) -> list[Level]:
    """Overnight orders A2a (RI Senate R): price bands funded in order, deepest of each band first: spec['groups'] =
    [[lo, hi, n], ...] (0.15-0.21 x 4 first, then 0.22-0.30 x 3). Equal cash per level; never inside the wall floor,
    never crossing the book."""
    ask = side == "ask"
    rnd = ask_price if ask else bid_price
    lim = ask_price(fv + floor) if ask else bid_price(fv - floor)
    others = ms.others
    out: list[Level] = []
    k = 0
    for g in spec.get("groups") or []:
        lo, hi, n = float(g[0]), float(g[1]), max(1, int(g[2]))
        prices = sorted({round(rnd(lo + (hi - lo) * j / max(1, n - 1)), 3) for j in range(n)}, reverse=ask)
        for p in prices:  # deepest first
            if (ask and p < lim - 1e-9) or (not ask and p > lim + 1e-9):
                continue  # inside the wall floor
            if others is not None and ((ask and others.best_bid is not None and p <= others.best_bid + 1e-9)
                                       or (not ask and others.best_ask is not None and p >= others.best_ask - 1e-9)):
                continue  # never cross the book
            edge = (p - fv) if ask else (fv - p)
            out.append(Level(f"{NAME}:wall-l{'a' if ask else 'b'}{p:.3f}", side, p, edge, "wall", want=10**9,
                             note=f"always-funded band {lo:.3f}-{hi:.3f}", first=True, weight=1.0, rank=(0, k)))
            k += 1
    for lv in out:
        lv.weight = 1.0 / len(out)
    return out


def seller_level(ms: MarketState, cfg: Config, reaches: list[float], *, max_bid: float = 0.90,
                 min_bid: float = 0.10, rank: tuple = (2, 0.0)) -> Level | None:
    """Overnight orders A2b/c: one bid wall where the repeated-size seller dumps: at the deepest price at least half
    of its sweeps here reached, never closer than the wall floor under FV, inside min_bid - max_bid (B10: nothing
    bought above 0.90 or below 0.10 for carry), and only where a sweep actually reached that price."""
    fv = ms.fv.fv
    if fv is None or not reaches:
        return None
    floor = pts(cfg.catcher.wall_floor_pts)
    rs = sorted(reaches)  # deepest first
    half = rs[(len(rs) + 1) // 2 - 1]  # at least half of the sweeps reached this price or deeper
    px = min(round(half, 3), bid_price(fv - floor), max_bid)
    if px < min_bid - 1e-9 or rs[0] > px + 1e-9:
        return None  # outside our price limits, or no sweep ever reached it
    others = ms.others
    if others is not None and others.best_ask is not None and px >= others.best_ask - 1e-9:
        return None
    return Level(f"{NAME}:wall-sb{px:.3f}", "bid", px, fv - px, "wall", want=10**9, first=True, weight=1.0,
                 rank=rank, note=f"seller-following: {len(rs)} sweeps reached {rs[0]:.3f}-{rs[-1]:.3f}")


def usable(ms: MarketState, cfg: Config, live: bool) -> bool:
    c = cfg.catcher
    return (c.enabled and (c.live or not live) and not cfg.is_election_night and ms.status == "open"
            and ms.fv.has_fv and not ms.fv.stale)


def fit_target(ms: MarketState, cfg: Config, side: str, fs: dict | None,
               floor_pts: float) -> tuple[float, str, float] | None:
    """Four-day orders item 2: the wall price on `side` from the daily fit (tools/wall_fit.py): the distance from FV
    that maximizes edge per share x fill probability, never closer than floor_pts (5; 12 for a fade); a thin tape
    (or no sweep at all) -> the floor. Inside our price limits (0.10-0.90), never crossing the book.
    -> (price, why, expected edge per unit of cash per hour) or None."""
    c = cfg.catcher
    fv = ms.fv.fv
    assert fv is not None
    ask = side == "ask"
    fade = floor_pts > c.wall_floor_pts + 1e-9
    key, pk, nk, tk = ("fade_pts", "fade_p", "fade_n", "fade_thin") if fade else ("pts", "p", "n", "thin")
    d, p, why = floor_pts, 0.0, f"the {floor_pts:g}-pt floor (thin tape)"
    if fs:
        p = float(fs.get(pk) or 0.0)
        if not fs.get(tk) and fs.get(key) is not None and float(fs[key]) >= floor_pts - 1e-9:
            d = float(fs[key])
            why = f"fit {d:g} pts: fill p/h {p:.2f} from {fs.get(nk)} sweeps"
    # 6a: the price limit only forbids buying the expensive side for carry: a bid (buying YES) pays at most
    # wall_price_max; an offer (selling YES = buying NO at 1 - p) asks at least wall_price_min
    room = ((0.995 - fv) if ask else (fv - 0.005)) * 100
    if room < floor_pts - 1e-9:
        return None  # the grid ends before the floor
    d = min(d, room)
    px = round(ask_price(fv + d / 100) if ask else bid_price(fv - d / 100), 3)
    px = max(px, c.wall_price_min) if ask else min(px, c.wall_price_max)
    if not (0.005 - 1e-9 <= px <= 0.995 + 1e-9):
        return None
    if (ask and px < fv + floor_pts / 100 - 1e-9) or (not ask and px > fv - floor_pts / 100 + 1e-9):
        return None
    others = ms.others
    if others is not None and ((ask and others.best_bid is not None and px <= others.best_bid + 1e-9)
                               or (not ask and others.best_ask is not None and px >= others.best_ask - 1e-9)):
        return None  # never cross the book
    return px, why, (abs(px - fv) * p) / max(cash_px(side, px), 0.005)


def fade_level(ms: MarketState, cfg: Config, fs: dict | None) -> Level | None:
    """Four-day orders item 4: in a near-certain market (FV <= fade_fv_lo or >= fade_fv_hi) where a sweep reached
    fade_min_pts+ through FV in the fit's window, ONE order >= fade_min_pts from FV on that side (offers above a
    long shot, bids under a favourite), placed by the fit, inside the price limits."""
    c = cfg.catcher
    fv = ms.fv.fv
    if fv is None or not (c.fade_fv_lo > 0 or c.fade_fv_hi < 1):
        return None
    side = "ask" if fv <= c.fade_fv_lo + 1e-9 else ("bid" if fv >= c.fade_fv_hi - 1e-9 else None)
    f = (fs or {}).get(side) if side else None
    if side is None or not f or float(f.get("max_reach") or 0.0) < c.fade_min_pts - 1e-9:
        return None
    t = fit_target(ms, cfg, side, f, c.fade_min_pts)
    if t is None:
        return None
    px, why, epch = t
    edge = (px - fv) if side == "ask" else (fv - px)
    return Level(f"{NAME}:wall-f{'a' if side == 'ask' else 'b'}{px:.3f}", side, px, edge, "wall", want=10**9,
                 note=f"near-certain fade: {why}; reached {float(f.get('max_reach')):.0f} pts", fade=True, epch=epch)


def cheap_side(ms: MarketState, cfg: Config) -> str | None:
    """6b: 'bid' when YES is the cheap side (FV <= cheap_fv: we buy YES), 'ask' when NO is (FV >= 1 - cheap_fv: we
    buy NO = sell YES near FV), else None."""
    c = cfg.catcher
    fv = ms.fv.fv
    if not c.cheap_fv or fv is None:
        return None
    o = ms.others
    if c.cheap_by_mid and o is not None and o.best_bid is not None and o.best_ask is not None:
        # 10-03 afternoon item 5: the platform's own mid (the others' book) sorts the cheap side: long shot = mid <=
        # cheap_mid_lo, near-certain = mid >= cheap_mid_hi (FV only where the book is one-sided)
        mid = (o.best_bid + o.best_ask) / 2.0
        if mid <= c.cheap_mid_lo + 1e-9:
            return "bid"
        if mid >= c.cheap_mid_hi - 1e-9:
            return "ask"
        return None
    if fv <= c.cheap_fv + 1e-9:
        return "bid"
    if fv >= 1.0 - c.cheap_fv - 1e-9:
        return "ask"
    return None


def cheap_bids(ms: MarketState, cfg: Config, fit: dict | None) -> list[Level]:
    """Four-day orders 6b: in a market whose cheap side a sweep pushed cheap_min_reach_pts+ above FV in the fit's
    window, bids for the cheap side at FV + cheap_top_pts or lower: cheap_levels levels a tick apart, weights 1..n
    with the largest size at the lowest price (for the NO side: the highest YES offer). Sizes come later (caps)."""
    c = cfg.catcher
    side = cheap_side(ms, cfg)
    if side is None:
        return []
    fv = ms.fv.fv
    reach_side = "ask" if side == "bid" else "bid"  # the sweeps that pushed the cheap side up
    f = (fit or {}).get(reach_side)
    if not f or float(f.get("max_reach") or 0.0) < c.cheap_min_reach_pts - 1e-9:
        return []
    top = c.cheap_top_pts / 100.0
    n = max(1, int(c.cheap_levels))
    if side == "bid":
        prices = [round(bid_price(fv + top) - k * TICK, 3) for k in range(n)]
        prices = [p for p in prices if p >= 0.005 - 1e-9]
    else:
        prices = [round(ask_price(fv - top) + k * TICK, 3) for k in range(n)]
        prices = [p for p in prices if p <= 0.995 + 1e-9]
    others = ms.others
    out = []
    for k, p in enumerate(prices):
        if others is not None and ((side == "bid" and others.best_ask is not None and p >= others.best_ask - 1e-9)
                                   or (side == "ask" and others.best_bid is not None and p <= others.best_bid + 1e-9)):
            continue  # never cross the book
        edge = (fv - p) if side == "bid" else (p - fv)
        out.append(Level(f"{NAME}:wall-c{'b' if side == 'bid' else 'a'}{p:.3f}", side, p, edge, "wall", want=10**9,
                         note="cheap-side inventory (6b)", first=True, weight=float(k + 1), rank=(-1, float(k))))
    tot = sum(lv.weight for lv in out)
    for lv in out:
        lv.weight = lv.weight / tot if tot else 0.0
    return out


def queue_priority(ms: MarketState, cfg: Config, side: str, px: float, exit_px: float, p_exit: float | None,
                   fv: float) -> tuple[float, str] | None:
    """Overnight orders 10-03 Phase 3: where the largest resting wall on our side (others' size at one price, our own
    orders excluded) sits at or better than our entry price px, one tick better than that wall - when the round-trip
    bracket stays positive there (p x (exit - entry) - (1 - p) x (entry - FV) for a YES bid; an offer mirrored) and at
    least catcher.qp_min_spread remains both to the exit and to the other side's best price. Needs the book's depth (a
    top-only view does not show the walls). -> (new price, why) or None = keep px."""
    c = cfg.catcher
    others = ms.others
    if others is None or p_exit is None or "top-only" in (others.source or ""):
        return None
    bid = side == "bid"
    levels = others.bids if bid else others.asks
    if not levels:
        return None
    wall = max(levels, key=lambda lv: lv.quantity)  # the largest resting wall on our side
    if (bid and wall.price < px - 1e-9) or (not bid and wall.price > px + 1e-9):
        return None  # it sits behind our price: we are ahead of it already
    new = round(wall.price + TICK, 3) if bid else round(wall.price - TICK, 3)
    if not (0.005 - 1e-9 <= new <= 0.995 + 1e-9):
        return None
    sp = c.qp_min_spread - 1e-9
    to_exit = (exit_px - new) if bid else (new - exit_px)
    opp = others.best_ask if bid else others.best_bid
    to_opp = None if opp is None else ((opp - new) if bid else (new - opp))
    if to_exit < sp or (to_opp is not None and to_opp < sp):
        return None
    br = p_exit * to_exit - (1.0 - p_exit) * ((new - fv) if bid else (fv - new))
    if br <= 1e-12:
        return None
    return new, f"queue priority: one tick better than a {wall.quantity:,.0f}-share wall at {wall.price:.3f} (was {px:.3f})"


def cheap_open(ms: MarketState, cfg: Config, reach: tuple | None, qp: bool = False) -> list[Level]:
    """Orders after R1-R4, item 3 (replaces the 6b bids): ONE order for the cheap side where that side's sellers
    typically reach - YES cheap (FV <= cheap_fv): a YES bid where the dumps reach; NO cheap (FV >= 1 - cheap_fv): a
    YES offer (= a NO bid) where the YES buy sweeps reach - only when the market was swept both ways lately and the
    two levels are >= cheap_min_spread apart. No FV condition. Never crossing the book; sized later (the cost caps).
    reach: Engine.cheap_reach = (dump level, buy-sweep level, dumps, buy sweeps) on the YES book, or None."""
    c = cfg.catcher
    side = cheap_side(ms, cfg)
    fv = ms.fv.fv
    if side is None or reach is None or fv is None:
        return []
    bid, ask, n_dump, n_buy = reach[:4]
    p_open = reach[4] if len(reach) > 4 else None  # add-on 4: the share of that side's sweeps reaching the level
    if len(reach) > 5 and not reach[5]:
        return []  # before-leaving item 2: no bid where the bracket is not positive
    p_exit = reach[6] if len(reach) > 6 else None
    if ask - bid < c.cheap_min_spread - 1e-9:
        return []
    px = bid if side == "bid" else ask
    others = ms.others
    if others is not None:  # never cross the book: rest one tick inside it
        if side == "bid" and others.best_ask is not None and px >= others.best_ask - 1e-9:
            px = round(others.best_ask - TICK, 3)
        elif side == "ask" and others.best_bid is not None and px <= others.best_bid + 1e-9:
            px = round(others.best_bid + TICK, 3)
    if not (0.005 - 1e-9 <= px <= 0.995 + 1e-9):
        return []
    q = queue_priority(ms, cfg, side, px, ask if side == "bid" else bid, p_exit, fv) if qp else None
    if q is not None:  # overnight Phase 3: one tick better than the largest wall at or better than our price
        px = q[0]
    edge = (fv - px) if side == "bid" else (px - fv)
    cost = px if side == "bid" else 1.0 - px
    score = min(n_dump, n_buy) * (ask - bid) / max(cost, 0.005)  # round trips a day x spread per unit of cost
    if p_open is not None and p_exit is not None:  # before-leaving item 2: the exit may never come
        loss = (bid - fv) if side == "bid" else (fv - ask)
        ev = (n_dump if side == "bid" else n_buy) * p_open * (p_exit * (ask - bid) - (1.0 - p_exit) * loss)
        rank = (-1, -float(min(n_dump, n_buy)), -ev)
    elif p_open is not None:  # add-on 4: the most two-way sweeps first, then the expected value
        ev = (n_dump if side == "bid" else n_buy) * p_open * (ask - bid)
        rank = (-1, -float(min(n_dump, n_buy)), -ev)
    else:
        ev, rank = score, (-1, -score)
    roch = None
    if c.cheap_rank_roch and p_exit is not None:
        # 10-04 add-on T1: funded by the expected return on cash per hour held, not the profit per share - a round trip's
        # expected profit a share over its cash, over the hours it holds the cash: the market's median rebound time when
        # the exit comes (reach[7]), the entry horizon when it does not
        hold_h = float(c.cheap_entry_hours or c.cheap_exit_hours or 12.0)
        h_reb = float(reach[7]) if (len(reach) > 7 and reach[7] is not None) else hold_h
        hours = max(0.25, p_exit * h_reb + (1.0 - p_exit) * hold_h)
        loss = (bid - fv) if side == "bid" else (fv - ask)
        roch = (p_exit * (ask - bid) - (1.0 - p_exit) * loss) / max(cost, 0.005) / hours
        rank = (-1, -roch)
    return [Level(f"{NAME}:wall-c{'q' if q else ''}{'b' if side == 'bid' else 'a'}{px:.3f}", side, px, edge, "wall",
                  want=10**9,
                  note=(f"cheap-side inventory (item 3): {'dumps' if side == 'bid' else 'buy sweeps'} reach "
                        f"{bid if side == 'bid' else ask:.3f}" + (f" ({p_open:.0%} of them)" if p_open is not None else "")
                        + f", the stock's exit {ask if side == 'bid' else bid:.3f}" + (f"; {q[1]}" if q else "")),
                  first=True, weight=1.0, rank=rank, ev=ev, roch=roch)]


def rt_open(ms: MarketState, cfg: Config, reach: tuple | None, side: str, qp: bool = False,
            min_edge_pts: float | None = None) -> list[Level]:
    """One book 4b (10-02 pm): ONE round-trip order on this side of a market swept both ways, at any price level -
    a YES bid where P(fill) x [p x (exit - entry) + (1 - p) x (FV - entry)] is best (Engine.rt_reach's side tuple),
    offers mirrored; only where that is positive and p >= catcher.rt_min_p; no wall floor. Never crossing the book;
    sized with the cheap side (rank -1: the fast book's caps). reach: (bid, ask, dumps, buy sweeps, P(fill), ok, p)."""
    c = cfg.catcher
    fv = ms.fv.fv
    if fv is None or reach is None or len(reach) < 7 or not reach[5] or reach[6] is None:
        return []
    bid, ask, n_dump, n_buy, p_open, _ok, p_exit = reach[:7]
    if p_exit < c.rt_min_p - 1e-9 or ask - bid < c.cheap_min_spread - 1e-9:
        return []
    px = bid if side == "bid" else ask
    others = ms.others
    if others is not None:  # never cross the book: rest one tick inside it
        if side == "bid" and others.best_ask is not None and px >= others.best_ask - 1e-9:
            px = round(others.best_ask - TICK, 3)
        elif side == "ask" and others.best_bid is not None and px <= others.best_bid + 1e-9:
            px = round(others.best_bid + TICK, 3)
    if not (0.005 - 1e-9 <= px <= 0.995 + 1e-9):
        return []
    q = queue_priority(ms, cfg, side, px, ask if side == "bid" else bid, p_exit, fv) if qp else None

    me = c.rt_min_edge_pts if min_edge_pts is None else min_edge_pts  # (10-04 phase 3: 3 pts in the mid-priced markets)

    def under(p: float) -> bool:  # 10-03 item 5c: an entry rt_min_edge_pts+ under FV (Kalshi)
        return not me or ((fv - p) if side == "bid" else (p - fv)) >= me / 100.0 - 1e-9

    if q is not None and not under(q[0]):
        q = None  # (the queue-priority tick would cost the edge: the bracket's own price)
    if q is not None:  # overnight Phase 3: one tick better than the largest wall at or better than our price
        px = q[0]
    if not under(px):
        return []
    edge = (fv - px) if side == "bid" else (px - fv)
    loss = (bid - fv) if side == "bid" else (fv - ask)
    ev = (n_dump if side == "bid" else n_buy) * float(p_open or 0.0) * (p_exit * (ask - bid) - (1.0 - p_exit) * loss)
    return [Level(f"{NAME}:wall-r{'q' if q else ''}{'b' if side == 'bid' else 'a'}{px:.3f}", side, px, edge, "wall",
                  want=10**9,
                  note=(f"round trip (one book): {'dumps' if side == 'bid' else 'buy sweeps'} reach "
                        f"{bid if side == 'bid' else ask:.3f} ({float(p_open or 0.0):.0%} of them), exit "
                        f"{ask if side == 'bid' else bid:.3f} reached after {p_exit:.0%}" + (f"; {q[1]}" if q else "")),
                  first=True, weight=1.0, rank=(-1, -float(min(n_dump, n_buy)), -ev), ev=ev)]


def plan_levels(ms: MarketState, cfg: Config, *, wall: bool, fit: dict | None = None) -> list[Level]:
    """Every level this market should carry now, with the sweep-sized `want` (race caps come later). fit: the wall
    fit for this market (four-day item 2; {} = no sweep data -> the floor), None = the old wall rule."""
    c = cfg.catcher
    fv = ms.fv.fv
    assert fv is not None
    far = pts(c.far_edge_pts)
    out: list[Level] = []
    if wall and fit is not None:
        for side in ("bid", "ask"):
            t = fit_target(ms, cfg, side, fit.get(side), c.wall_floor_pts)
            if t is None:
                continue
            px, why, epch = t
            edge = (fv - px) if side == "bid" else (px - fv)
            out.append(Level(wall_tag(side), side, px, edge, "wall",
                             want=int(c.wall_notional / max(sweeper_px(side, px), 0.005)), note=why, epch=epch))
    elif wall:
        have = mine(ms)
        for side in ("bid", "ask"):
            ours = have.get(wall_tag(side), [])
            t = wall_target(ms, cfg, side, ours[0].yes_price if len(ours) == 1 else None)
            if t is None:
                continue
            px, why = t
            edge = (fv - px) if side == "bid" else (px - fv)
            out.append(Level(wall_tag(side), side, px, edge, "wall",
                             want=int(c.wall_notional / max(sweeper_px(side, px), 0.005)), note=why))
    walled = {lv.side for lv in out}
    for side, p, edge in wanted_levels(ms, cfg):
        if side in walled:
            continue  # concentrate (15:05): a wall level replaces the ladder on its side (the extremes are queued deep)
        kind = "far" if edge >= far - 1e-9 else "near"
        out.append(Level(tag(side, p), side, p, edge, kind,
                         want=int(c.generic_notional / max(sweeper_px(side, p), 0.005))))
    return out


def held_orders(ms: MarketState, cfg: Config, want: dict[str, Level], have: dict[str, list], min_q: float) -> dict[str, Level]:
    """10-05 orders item 5 (cancel churn): {resting order's tag: the wanted level it stands in for}. A cheap-side bid or
    a round-trip order of ours whose own level is no longer wanted stays for the wanted level of its family and side
    that has no order of its own, when it rests within catcher.hold_ticks ticks of it and its size is within
    hold_size_pct of the size wanted (never more than 10% over a trimmed size): no cancel and no new order until the
    move is larger or the size is off. Never an order that would close the stock held here worse than its FV
    (cheap_close_guard), never for a level marked no_hold."""
    c = cfg.catcher
    out: dict[str, Level] = {}
    if c.hold_ticks <= 0:
        return out
    f = ms.fv.fv
    for lv in sorted(want.values(), key=lambda v: (v.rank, -v.edge)):
        fam = next((p for p in HOLD_FAMILIES if lv.tag.startswith(p)), None)
        if fam is None or lv.no_hold or lv.qty < min_q or have.get(lv.tag):
            continue
        for t, orders in have.items():
            wl = want.get(t)
            if t in out or not t.startswith(fam) or len(orders) != 1 or (wl is not None and wl.qty >= min_q):
                continue
            o = orders[0]
            if o.yes_price is None or o.is_yes_bid != (lv.side == "bid"):
                continue
            if abs(o.yes_price - lv.price) > c.hold_ticks * TICK + 1e-9:
                continue
            if abs(o.quantity - lv.qty) >= c.hold_size_pct / 100.0 * lv.qty - 1e-9 \
                    or (lv.trimmed and o.quantity > 1.1 * lv.qty + 1e-9):
                continue
            if lv.dump_cash > 0 and o.quantity < 0.9 * lv.qty - 1e-9:
                continue  # (10-05 item 7: a dump-size bid rests at its size)
            if c.cheap_close_guard and f is not None and (
                    (o.is_yes_bid and ms.position < -1e-9 and o.yes_price > f + 1e-9)
                    or (not o.is_yes_bid and ms.position > 1e-9 and o.yes_price < f - 1e-9)):
                continue
            out[t] = lv
            break
    return out


def generate(ms: MarketState, cfg: Config, levels: list[Level], *, live: bool, budget_left: list[int],
             held_out: list | None = None) -> list[Intent]:
    """Orders for the planned levels (sizes final): keep what rests at the right price and size (its queue
    position), re-step or re-size the rest, pull what is no longer wanted. budget_left: [new orders this
    loop may still place], shared across markets (the placement throttle). held_out: the orders held this loop
    (10-05 item 5) are appended as (exchange, resting tag, its price, its size, wanted tag, wanted price, wanted size)."""
    c = cfg.catcher
    have = mine(ms)
    fv = ms.fv
    base = dict(market_id=ms.market_id, exchange_id=ms.exchange_id, fv=fv.fv, fv_detail=fv.as_dict(),
                book=book_summary(ms.book))

    def cancel(orders: list, reason: str, urgent: bool, strategy: str = NAME) -> list[Intent]:
        if not orders:
            return []
        return [Intent(strategy=strategy, kind="cancel", cancel_order_ids=[o.order_id for o in orders], reason=reason,
                       priority=PRIORITY_URGENT_CANCEL if urgent else PRIORITY_CANCEL, **base)]

    every = [o for v in have.values() for o in v]
    if not c.enabled or (live and not c.live):
        return cancel(every, "catchers off" if not c.enabled else "catchers are paper-only", urgent=False)
    if cfg.is_election_night or ms.status != "open":
        return cancel(every, "election night" if cfg.is_election_night else f"market {ms.status}", urgent=True)
    if not fv.has_fv:
        return cancel(every, "no FV", urgent=True)
    if fv.stale:
        near = [o for o in every if o.yes_price is not None and abs(o.yes_price - fv.fv) * 100 <= c.stale_pull_pts + 1e-9]
        return cancel(near, f"Kalshi quote stale: pull levels within {c.stale_pull_pts:g} pts of FV", urgent=True)

    min_q = max(cfg.risk.min_order_qty, c.min_qty)
    want = {lv.tag: lv for lv in levels}
    intents: list[Intent] = []
    def edge_pts(o) -> float:
        if o.yes_price is None:
            return 0.0
        return ((fv.fv - o.yes_price) if o.is_yes_bid else (o.yes_price - fv.fv)) * 100

    held = held_orders(ms, cfg, want, have, min_q)  # 10-05 item 5: one or two ticks off its level, about its size
    stood_in = {id(v) for v in held.values()}
    if held_out is not None:
        held_out += [(ms.exchange_id, t, have[t][0].yes_price, have[t][0].quantity, v.tag, v.price, v.qty)
                     for t, v in held.items()]
    # 10-05 item 7 (170a): a dump-size level with no order of its own takes over the order of its family and side that
    # rests within hold_ticks of it and is not held (its size is off by a tenth): the old order goes with the new
    # one's write - while the placement throttle keeps the new one back, the old one stays on the book
    swap: dict[str, Level] = {}
    for lv in (want.values() if c.hold_ticks > 0 else ()):
        fam = next((p for p in HOLD_FAMILIES if lv.tag.startswith(p)), None)
        if fam is None or lv.dump_cash <= 0 or lv.qty < min_q or id(lv) in stood_in or have.get(lv.tag):
            continue
        for t, orders in have.items():
            wl = want.get(t)
            if t in held or t in swap or not t.startswith(fam) or (wl is not None and wl.qty >= min_q):
                continue
            if all(o.yes_price is not None and o.is_yes_bid == (lv.side == "bid")
                   and abs(o.yes_price - lv.price) <= c.hold_ticks * TICK + 1e-9 for o in orders):
                swap[t] = lv
                break
    for t, orders in have.items():
        if t in held or t in swap:
            continue  # (it stands in for the level wanted now, or goes with that level's own write: no cancel here)
        lv = want.get(t)
        if lv is None and all(edge_pts(o) > c.inner_edge_pts + 1e-9 for o in orders):
            continue  # a level we no longer place (thinner ladder, a wall took its side) that is still far: it
            # expires on its own (ttl) - cancelling it would spend the scarce writes the walls need
        if lv is None or lv.qty < min_q:
            edge_bad = any(edge_pts(o) < cfg.maker.min_edge_pts for o in orders)
            why = ((f"no room ({lv.cut['by']})" if getattr(lv, "cut", None) and lv.cut.get("by") else "no room (race cap or free cash)")
                   if lv is not None else "edge at FV below its threshold / no wall")  # (10-06 A20: the cap that cut it)
            intents.append(cancel(orders, f"{t}: {why}", urgent=edge_bad, strategy=t)[0])
    for lv in sorted(want.values(), key=lambda v: (v.rank, v.kind != "wall", -v.edge)):
        if lv.qty < min_q or id(lv) in stood_in:
            continue  # (item 5: a resting order within two ticks stands in for it - no new order)
        existing = have.get(lv.tag, []) + [o for t, v in swap.items() if v is lv for o in have[t]]
        top = (1.1 if lv.trimmed else 1.5) * lv.qty + 1e-9  # trimmed to the free cash: at most 10% over it
        # (10-05 item 7: a dump-size bid rests at its size - an order short of a tenth of it is placed again; any other
        # wall keeps an order from half its size up, for its queue position)
        low = (0.9 if lv.dump_cash > 0 else 0.5) * lv.qty - 1e-9
        right = [o for o in existing if o.yes_price is not None and abs(o.yes_price - lv.price) < 1e-9
                 and o.quantity <= top and (lv.kind != "wall" or o.quantity >= low)]
        if right:
            # resting at the right price and about the right size: keep it (and its queue position). Any other
            # order on this level (left over across an engine restart, 10-01 15:5x) goes at once: it is over
            # the race cap.
            extra = [o for o in existing if o is not right[0]]
            if extra:
                intents += cancel(extra, f"{lv.tag}: duplicate order(s) on this level", urgent=True, strategy=lv.tag)
            continue
        if budget_left[0] <= 0:
            continue  # placement throttle: the next loops place the rest
        budget_left[0] -= 1
        what = "re-step" if existing and lv.kind == "wall" else ("re-size" if existing else "place")
        intents.append(Intent(strategy=lv.tag, kind="quote", side=lv.side, price=lv.price, qty=lv.qty, ttl_s=c.ttl_s,
                              priority=PRIORITY_WALL if lv.kind == "wall" else PRIORITY_CATCHER,
                              reason=f"{lv.tag} {what}: {lv.price:.3f}, edge {lv.edge * 100:.0f} pts at FV {fv.fv:.3f}, "
                                     f"{lv.qty:,} sh, cash at risk {lv.qty * cash_px(lv.side, lv.price):,.0f}"
                                     + (f" ({lv.note})" if lv.note else ""),
                              cancel_order_ids=[o.order_id for o in existing], **base))
    return intents
