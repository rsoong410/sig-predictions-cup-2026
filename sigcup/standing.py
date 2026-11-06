"""10-05 21:4x orders item A2: the standing two-sided ladder (tag sl:), in the shape of REPORT_LADDER2_10-05's
recommendation. A mixin of Engine: it uses the engine's medians and their hold rule (Engine.mid_centres), the race
guard's count, the admission rule as measured, the bankroll bases, and keeps its own state in kv 'sl'.

a. Markets: the catcher.sl_markets_n with the most 5-minute buckets of sl_burst_lo-sl_burst_hi of their own cash over
   sl_burst_hours (the stored tape, t_trades; ties go to the more cash printed in them), recomputed every
   sl_list_every_s and logged; never a market the touch ladder lists, one of the mid catcher's (10-05 22:2x A8), one
   whose stock has fixed exits (the strategist's or a dump market's) or a no-bid market.
b. Orders, in the cheap contract (YES where the 6-hour median mid is under 0.50, NO where it is over): it buys it at
   sl_levels levels under its median, sl_step_pts apart (YES bids sl:eb<k>@<price>; NO bought by YES offers
   sl:ea<k>@<price>), sl_order_cash an order. It sells only stock it holds: each lot's offer (sl:xa@ / sl:xb@) rests
   at its entry + one step; a market with no stock rests its bids only. No seed purchase.
c. An entry moves only under deploy 168's hold rule (within sl_hold_ticks ticks of its price and a quarter of its
   size it stays). A lot unfilled sl_exit_move_h hours moves its offer to the median of that moment if that is at or
   above its cost; otherwise it stays.
d. Caps at cost, its stock plus its resting entries: sl_market_pct of bankroll (at bid for our size) a market,
   sl_total_pct in all. Tripwire: realized <= -sl_trip_pct of bankroll, or realized + its open stock at bid for our
   size less its cost <= -sl_trip_bid_pct -> its entries stop for good and go, a WARN to the phone; its offers stay.
   Off on election night. Outside the general edge breaker, as the mid catcher.
e. At most sl_new_per_loop new orders a loop.
A level is off, logged, where it would cross an own order, sit inside another play's exit, close another play's stock
at a loss, break the race guard's line, or be refused by the platform (free cash less our resting buys there)."""
from __future__ import annotations

import json
import logging
from collections import defaultdict

from .prices import TICK, ask_price, bid_price
from .strategies.base import PRIORITY_CANCEL, PRIORITY_QUOTE, PRIORITY_URGENT_CANCEL, Intent, MarketState, book_summary

log = logging.getLogger("sigcup.standing")

# other plays' exits (an order of the ladder may not sit in front of one) and the closes the race guard leaves aside
SL_EXIT_PRE = ("unwind", "risk", "touch:x", "news:exit", "news:fast", "bank", "mid:x", "cov:x")
SL_CLOSES_PRE = ("unwind", "touch:x", "risk", "news:exit", "news:fast", "bank:runner", "mid:x", "cov:x", "sl:x")


class StandingLadderMixin:
    """Engine's standing two-sided ladder (10-05 21:4x item A2). See the module's docstring."""

    def sl_state(self) -> dict:
        st = self.__dict__.get("_sl_st")
        if st is None:
            try:
                row = self.store.one("SELECT value FROM kv WHERE key='sl'")
                st = json.loads(row["value"]) if row and row["value"] else {}
            except Exception:  # noqa: BLE001
                st = {}
            self._sl_st = st
        return st

    def _sl_save(self, st: dict, now: float) -> None:
        try:
            self.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('sl', ?, ?)", (json.dumps(st), now))
        except Exception as e:  # noqa: BLE001 - kept in memory
            log.warning("standing ladder state: %s", e)

    def sl_bursts(self, now: float) -> dict[str, tuple[int, float]]:
        """a: exchange -> (the 5-minute buckets (sl_burst_s) over sl_burst_hours in which it printed sl_burst_lo or more
        and under sl_burst_hi of its own cash (price x shares), the cash printed in them), from the stored tape (t_trades)."""
        c = self.cfg.catcher
        w = max(1.0, float(c.sl_burst_s))
        rows = self.store.query("SELECT exchange_id, CAST(ts / ? AS INTEGER) b, SUM(price * size) v FROM t_trades WHERE ts > ? "
                                "AND ts <= ? GROUP BY exchange_id, b", (w, now - c.sl_burst_hours * 3600.0, now))
        out: dict[str, list] = defaultdict(lambda: [0, 0.0])
        for r in rows:
            v = float(r["v"] or 0.0)
            if c.sl_burst_lo - 1e-6 <= v < c.sl_burst_hi:
                out[str(r["exchange_id"])][0] += 1
                out[str(r["exchange_id"])][1] += v
        return {ex: (int(n), round(v, 2)) for ex, (n, v) in out.items()}

    def sl_busy_in(self, now: float) -> bool:
        """10-08 A47 (c): inside one of catcher.sl_busy_windows ([start, end] CT clock times; "24:00" = midnight; an end at
        or before its start runs past midnight), or with none listed inside catcher.busy_windows (Engine.busy_state)."""
        wins = self.cfg.catcher.sl_busy_windows
        if not wins:
            return self.busy_state(now)[0] == "in"
        from datetime import datetime as _dt
        from zoneinfo import ZoneInfo

        t = _dt.fromtimestamp(now, ZoneInfo("America/Chicago"))
        m = t.hour * 60 + t.minute + t.second / 60.0
        for w in wins:
            try:
                a = int(str(w[0])[:2]) * 60 + int(str(w[0])[3:5])
                b = int(str(w[1])[:2]) * 60 + int(str(w[1])[3:5])
            except (ValueError, IndexError, TypeError):
                continue
            span = (b - a) % 1440 or 1440
            if (m - a) % 1440 < span:
                return True
        return False

    def sl_cash(self, now: float) -> dict[str, tuple[int, float]]:
        """10-08 A47 (a): exchange -> (0, its own cash printed in the last sl_list_cash_hours) for the markets at or over
        sl_list_cash_lo, from the stored tape (t_trades); the shape of sl_bursts."""
        c = self.cfg.catcher
        rows = self.store.query("SELECT exchange_id, SUM(price * size) v FROM t_trades WHERE ts > ? AND ts <= ? "
                                "GROUP BY exchange_id", (now - float(c.sl_list_cash_hours) * 3600.0, now))
        return {str(r["exchange_id"]): (0, round(float(r["v"] or 0.0), 2)) for r in rows
                if float(r["v"] or 0.0) >= float(c.sl_list_cash_lo) - 1e-6}

    def sl_list(self, states: dict[str, MarketState], st: dict, now: float) -> tuple[dict[str, dict], bool]:
        """a: the markets -> {exchange: {bursts, median, c: the cheap contract}}; recomputed every sl_list_every_s and
        logged (kv 'sl': 'list', 'list_log'). -> (the list, changed)."""
        c = self.cfg.catcher
        cur = st.get("list")
        # 10-11 21:1x (the strategist's pre-commit 2b): a list saved under the other form - A47's cash list against A2's
        # bursts list (sl_list_cash_lo) - is recomputed now, not at its next recompute, so the kit and its rollback take
        # at once (a list saved before this had its form only in its entries' cash)
        form = "cash" if float(c.sl_list_cash_lo or 0.0) > 0 else "bursts"
        if cur is not None:
            was_form = cur.get("form") or ("cash" if any("cash" in (d or {}) for d in (cur.get("markets") or {}).values())
                                           else "bursts")
            if was_form != form:
                cur = dict(cur, at=-1e18)
                if self.__dict__.get("_sl_form_said") != (was_form, form):  # (logged once a change)
                    self._sl_form_said = (was_form, form)
                    self.store.log("INFO", f"standing ladder list: saved as the {was_form} list, the config's is the {form} "
                                           "list - recomputed now (10-11 21:1x 2b)")
        if cur is not None and 0 <= now - float(cur.get("at") or 0.0) < c.sl_list_every_s:
            return cur.get("markets") or {}, False
        if 0 <= now - float(self.__dict__.get("_sl_list_fail") or 0.0) < 300.0:
            return (cur or {}).get("markets") or {}, False
        try:
            touch = set((self.touch_list(states, now) or {}).keys()) if (c.touch_on and c.touch_ladder) else set()
        except Exception:  # noqa: BLE001 - no list of the ladder's: none of its markets is known, the play waits
            log.warning("standing ladder list: the touch ladder's list could not be read")
            self._sl_list_fail = now
            return (cur or {}).get("markets") or {}, False
        fixed = ({str(k_) for k_ in (self.cfg.unwind.fixed_exits or {})}
                 | {str(k_) for k_ in (self.__dict__.get("_dump_exit_lv") or {})})
        mid = {str(x) for x in (c.mid_markets or [])}  # (10-05 22:2x A8: nor the mid catcher's markets)
        dmp = set(self.dump_markets(now)) if getattr(c, "sl_exclude_dump", False) else set()  # (10-10 07:3x: nor the dump list)
        out_of = {str(x) for x in touch} | fixed | mid | {str(x) for x in (c.no_bid_markets or [])} | dmp
        tracked = {ms.exchange_id for ms in states.values()}
        wide = float(c.sl_list_cash_lo or 0.0) > 0  # (10-08 A47 (a): every market with that much cash, no count limit)
        try:
            counts = self.sl_cash(now) if wide else self.sl_bursts(now)
        except Exception as e:  # noqa: BLE001 - no tape: the list in force stays; tried again in 5 minutes
            log.warning("standing ladder list: %s", e)
            self._sl_list_fail = now
            return (cur or {}).get("markets") or {}, False
        mk: dict[str, dict] = {}
        left: dict[str, str] = {}
        for ex, (n, v_) in sorted(counts.items(), key=lambda kv: (-kv[1][0], -kv[1][1], kv[0])):  # (ties: the more cash)
            if len(mk) >= int(c.sl_markets_n) and not wide:
                break
            if ex in out_of or ex not in tracked:
                left[ex] = ("the touch ladder's" if ex in touch else "fixed exits" if ex in fixed
                            else "the mid catcher's" if ex in mid else "the dump list's" if ex in dmp
                            else "no-bid" if ex in out_of else "not tracked")
                continue
            m = self.mid_median(ex, now)
            if m is None:
                left[ex] = "no median"
                continue
            mk[ex] = {"bursts": int(n), "median": round(m[0], 5), "c": "YES" if m[0] < 0.5 else "NO"}
            if wide:
                mk[ex]["cash"] = v_
        was = set((cur or {}).get("markets") or {})
        st["list"] = {"at": now, "markets": mk, "form": "cash" if wide else "bursts"}
        lg = st.setdefault("list_log", [])
        lg.append({"at": now, "markets": {ex: d["bursts"] for ex, d in mk.items()}})
        del lg[:-40]
        self.store.log("INFO", (f"standing ladder list (10-08 A47a): {len(mk)} markets with {c.sl_list_cash_lo:,.0f}+ of their "
                                f"own cash in {c.sl_list_cash_hours:g} h: "
                                + ", ".join(f"{ex} {d.get('cash', 0):,.0f} ({d['c']} {d['median']:.3f})" for ex, d in mk.items())
                                if wide else
                                f"standing ladder list (10-05 21:4x A2a): {len(mk)} markets with the most 5-minute buckets of "
                                f"{c.sl_burst_lo:,.0f}-{c.sl_burst_hi:,.0f} of their own cash in {c.sl_burst_hours:g} h: "
                                + ", ".join(f"{ex} {d['bursts']} ({d['c']} {d['median']:.3f})" for ex, d in mk.items()))
                               + (f"; new {sorted(set(mk) - was)}, gone {sorted(was - set(mk))}" if cur is not None else "")
                               + (f"; passed over: {left}" if left else ""), n=len(mk))
        return mk, True

    def sl_book(self, states: dict[str, MarketState], now: float) -> dict:
        """c: the play's own book from its fills (fill_edges 'sl:e*' entries, 'sl:x*' exits) in time order, as
        Engine.cov_book: an exit's fill closes the lots whose offer was its order's price first, then first in, first
        out; what is left of an entry opens a lot whose offer is its entry + one step (the YES price on the grid). After
        every sl_exit_move_h hours unfilled a lot's offer moves to the median of that moment if that is at or above its
        cost. The stock is capped at the shares held now, the oldest leaving first. -> {"stock": {(exchange, side):
        {total, cost, oldest, by_exit, moved}}, "q", "realized", "realized_ex", "entries", "exits", "levels",
        "trips" (an exit's fills), "lots_open"}. Once a loop."""
        cache = self.__dict__.get("_sl_book_c")
        if cache is not None and cache[0] == now:
            return cache[1]
        c = self.cfg.catcher
        lots: dict[tuple[str, str], list[list[float]]] = defaultdict(list)  # [ts, shares, cost a share, offer at its fill]
        real: dict[str, float] = defaultdict(float)
        lvl: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
        n_e = n_x = 0
        rows: list = []
        st = self.sl_state() if c.sl_on else {}
        clog = st.get("centre_log") or {}
        step = float(c.sl_step_pts) / 100.0
        if c.sl_on:
            try:
                rows = self.store.query("SELECT ts, exchange_id, side, price, qty, rule FROM fill_edges WHERE rule LIKE 'sl:%' "
                                        "ORDER BY ts")
            except Exception as e:  # noqa: BLE001 - no reading: no stock of its own this loop (the generic closes cover it)
                log.warning("standing ladder book: %s", e)
                rows = []
        move_s = max(0.0, float(c.sl_exit_move_h)) * 3600.0

        def exit_at(lot: list[float], ex: str, sd: str, t: float) -> float:
            x = lot[3]
            if move_s <= 0:
                return x
            k_ = 1
            while lot[0] + k_ * move_s <= t + 1e-6:
                ce_k = self._mid_centre_at(clog.get(ex) or [], lot[0] + k_ * move_s, None)
                if ce_k is not None:
                    nx = round(ask_price(round(ce_k, 6)) if sd == "YES" else bid_price(round(ce_k, 6)), 3)
                    if (nx if sd == "YES" else 1.0 - nx) >= lot[2] - 1e-9:
                        x = nx
                k_ += 1
            return x

        for r in rows:
            name = (str(r["rule"]).split(":") + ["", ""])[1].split(" ")[0]
            tag = name[:1]
            buy = str(r["side"]) == "buy"
            px, q, ts, ex = float(r["price"]), float(r["qty"] or 0.0), float(r["ts"]), str(r["exchange_id"])
            if q <= 0 or tag not in ("e", "x"):
                continue
            n_e += tag == "e"
            n_x += tag == "x"
            if tag == "e":
                lvl[ex][name.split("@")[0]] += q
            k_close = (ex, "NO" if buy else "YES")
            cpx = (1.0 - px) if buy else px
            left = q
            order = lots[k_close]
            if tag == "x":
                try:
                    p_tag = float(name.split("@")[1])
                except (IndexError, ValueError):
                    p_tag = px
                order = sorted(order, key=lambda x: (abs(exit_at(x, ex, k_close[1], ts) - p_tag) > 1e-9, x[0]))
            for lot in order:
                if left <= 1e-9:
                    break
                take = min(lot[1], left)
                real[ex] += take * (cpx - lot[2])
                lot[1] -= take
                left -= take
            lots[k_close] = [x for x in lots[k_close] if x[1] > 1e-9]
            if left > 1e-9 and tag == "e":
                # its offer: the entry + one step, in the contract bought (YES bought at px: offered at px + step; NO
                # bought by a YES offer at px, at a cost of 1 - px: bought back as YES at px - step)
                x_px = round(ask_price(round(px + step, 6)) if buy else bid_price(round(px - step, 6)), 3)
                lots[(ex, "YES" if buy else "NO")].append([ts, left, px if buy else 1.0 - px, x_px])
        by_ex = {ms.exchange_id: ms for ms in states.values()}
        stock: dict[tuple[str, str], dict] = {}
        qn: dict[str, float] = defaultdict(float)
        n_open = 0
        for k, ls in lots.items():
            ex, sd = k
            ms = by_ex.get(ex)
            pos = float(ms.position) if ms is not None else 0.0
            held = max(0.0, pos if sd == "YES" else -pos)
            over = max(0.0, sum(x[1] for x in ls) - held)
            for x in ls:  # (A3: never more than the shares held - the oldest leave first)
                if over <= 1e-9:
                    break
                tk = min(x[1], over)
                x[1] -= tk
                over -= tk
            ls = [x for x in ls if x[1] > 1e-9]
            if ls:
                tot = sum(x[1] for x in ls)
                by_exit: dict[float, float] = defaultdict(float)
                moved = 0.0
                for x in ls:
                    x_now = exit_at(x, ex, sd, now)
                    by_exit[round(x_now, 3)] += x[1]
                    moved += x[1] if abs(x_now - x[3]) > 1e-9 else 0.0
                stock[k] = {"total": tot, "cost": sum(x[1] * x[2] for x in ls), "oldest": min(x[0] for x in ls),
                            "by_exit": dict(by_exit), "moved": moved}
                qn[ex] += tot if sd == "YES" else -tot
                n_open += len(ls)
        out = {"stock": stock, "q": dict(qn), "realized": sum(real.values()), "realized_ex": dict(real), "entries": n_e,
               "exits": n_x, "levels": {ex: dict(v) for ex, v in lvl.items()}, "lots_open": n_open}
        self._sl_book_c = (now, out)
        return out

    def standing_ladder(self, states: dict[str, MarketState], bankroll: float, cash: float | None, now: float,
                        pending: list[Intent] | None = None) -> list[Intent]:
        """10-05 21:4x orders item A2 (catcher.sl_on): see the module's docstring. -> intents (entries, offers, cancels)."""
        c = self.cfg.catcher
        out: list[Intent] = []

        def mine_of(ms: MarketState) -> list:
            return [od for od in ms.open_orders if od.open and od.yes_price is not None
                    and (m := ms.quote_meta.get(od.order_id)) is not None and m.strategy.startswith("sl:")]

        def cancel(ms: MarketState, orders: list, why: str, urgent: bool = False) -> None:
            if orders:
                out.append(Intent(strategy="sl:cancel", market_id=ms.market_id, exchange_id=ms.exchange_id, fv=ms.fv.fv,
                                  kind="cancel", cancel_order_ids=[od.order_id for od in orders],
                                  priority=PRIORITY_URGENT_CANCEL if urgent else PRIORITY_CANCEL, reason=why))

        if not c.sl_on or self.cfg.is_election_night:
            for ms in states.values():
                cancel(ms, mine_of(ms), "standing ladder off: its orders go, its stock takes the generic closes")
            self._sl_hb = None
            return out
        st = self.sl_state()
        changed = False
        step = float(c.sl_step_pts) / 100.0
        n_lv = max(0, int(c.sl_levels))
        if not st.get("start"):
            st["start"] = now
            changed = True
            self.store.log("INFO", f"standing ladder (10-05 21:4x A2): the play starts - in each of its markets the cheap contract "
                                   f"bought {n_lv} levels under its 6 h median, {c.sl_step_pts:g} pts apart, {c.sl_order_cash:,.0f} an "
                                   f"order; each lot offered at its entry + {c.sl_step_pts:g} pts; no seed purchase")
        listed, ch = self.sl_list(states, st, now)
        changed = changed or ch
        dmp_now = set(self.dump_markets(now)) if getattr(c, "sl_exclude_dump", False) else set()  # (10-10 07:3x)
        book = self.sl_book(states, now)
        held_only = sorted({ex for (ex, _sd) in book["stock"]} - set(listed))
        markets = list(listed) + held_only
        centres, ch = self.mid_centres(markets, st, now, who="standing ladder", keep=1500, dedup=True)
        if ch:
            changed = True
            self._sl_book_c = None  # (a lot's offer reads the medians' log)
            book = self.sl_book(states, now)
        stock = book["stock"]
        bank = max(0.0, bankroll)
        kb = max(0.0, self.safety_bank(float(self.__dict__.get("_kalshi_bank") or bankroll)))
        by_ex = {ms.exchange_id: ms for ms in states.values()}
        tot_cost = sum(float(d["cost"]) for d in stock.values())
        open_val = sum(self.own_size_value(by_ex.get(ex), sd, float(d["total"])) for (ex, sd), d in stock.items())
        pnl_bid = book["realized"] + open_val - tot_cost
        trip, trip_b = -kb * c.sl_trip_pct / 100.0, -kb * c.sl_trip_bid_pct / 100.0
        if not st.get("stopped") and kb > 0:
            why_t = None
            if c.sl_trip_pct > 0 and book["realized"] <= trip - 1e-9:
                why_t = f"realized {book['realized']:+,.0f} at or under -{c.sl_trip_pct:g}% of bankroll ({trip:,.0f})"
            elif c.sl_trip_bid_pct > 0 and pnl_bid <= trip_b - 1e-9:
                why_t = (f"at bid for our size {pnl_bid:+,.0f} (realized {book['realized']:+,.0f}, open stock {open_val:,.0f} "
                         f"against a cost of {tot_cost:,.0f}) at or under -{c.sl_trip_bid_pct:g}% of bankroll ({trip_b:,.0f})")
            if why_t:
                st["stopped"] = {"at": now, "realized": round(book["realized"], 2), "at_bid": round(pnl_bid, 2), "why": why_t}
                changed = True
                self.store.log("WARN", f"standing ladder tripwire: {why_t} - its entries are stopped and cancelled; its offers "
                                       "stay (10-05 21:4x A2d)", realized=round(book["realized"], 2), at_bid=round(pnl_bid, 2))
        entries_on = not st.get("stopped")
        mkt_cap = bank * c.sl_market_pct / 100.0
        tot_cap = bank * c.sl_total_pct / 100.0
        one = max(0.0, float(self.__dict__.get("_one_order", cash if cash is not None else 0.0) or 0.0))
        min_q = max(1, int(self.cfg.risk.min_order_qty))
        hold = max(0, int(c.sl_hold_ticks)) * TICK + 1e-9
        busy_x = float(c.sl_busy_mult or 1.0)  # 10-08 A47 (c): each entry's cash x sl_busy_mult inside a busy window
        order_cash = float(c.sl_order_cash) * (busy_x if (busy_x != 1.0 and self.sl_busy_in(now)) else 1.0)
        rk = self.cfg.risk
        legs_of: dict[str, list[MarketState]] = defaultdict(list)
        for ms in states.values():
            if ms.race_key:
                legs_of[ms.race_key].append(ms)

        def race_others(ms: MarketState, side: str) -> float | None:
            tot, n = 0.0, 0
            for leg in legs_of.get(ms.race_key or "", []):
                if leg.market_id == ms.market_id:
                    continue
                best = None
                for od in leg.open_orders:
                    if not (od.open and od.yes_price is not None) or ("bid" if od.is_yes_bid else "ask") != side:
                        continue
                    stg = leg.quote_meta[od.order_id].strategy if od.order_id in leg.quote_meta else None
                    if rk.race_closes_exempt and stg and stg.startswith(SL_CLOSES_PRE) and (
                            (side == "ask" and leg.position > 1e-9) or (side == "bid" and leg.position < -1e-9)):
                        continue
                    p = float(od.yes_price)
                    best = p if best is None else (max(best, p) if side == "bid" else min(best, p))
                if best is not None:
                    tot += best
                    n += 1
            return tot if n else None

        pend: dict[str, list[tuple[bool, float, bool]]] = defaultdict(list)
        pend_buys: dict[str, float] = defaultdict(float)
        for i_p in pending or []:
            if i_p.kind == "quote" and i_p.price is not None and i_p.side in ("bid", "ask") \
                    and not (i_p.strategy or "").startswith("sl:"):
                pend[i_p.market_id].append((i_p.side == "bid", float(i_p.price), (i_p.strategy or "").startswith(SL_EXIT_PRE)))
                if i_p.side == "bid":
                    pend_buys[i_p.market_id] += float(i_p.qty or 0) * float(i_p.price)
        said: dict = self.__dict__.setdefault("_sl_off_said", {})
        off_now: dict[str, str] = {}
        hb_m: dict[str, dict] = {}
        ent_cash = 0.0
        n_rest = {"bid": 0, "ask": 0}
        new_left = max(0, int(c.sl_new_per_loop))
        unl_left = int(c.sl_unlist_cancel_per_loop) if int(c.sl_unlist_cancel_per_loop or 0) > 0 else None  # (A47)
        n_wait = 0
        n_new = 0
        for ms in states.values():
            if ms.exchange_id not in markets:
                gone_ = mine_of(ms)
                if unl_left is not None and gone_:  # (10-08 A47: the list's leavers, sl_unlist_cancel_per_loop a loop)
                    n_all = len(gone_)
                    gone_ = gone_[:max(0, unl_left)]
                    unl_left -= len(gone_)
                    cancel(ms, gone_, "standing ladder: not one of its markets"
                           + ("; the rest in the next loops (A47)" if len(gone_) < n_all else ""))
                    continue
                cancel(ms, gone_, "standing ladder: not one of its markets")
        for ex in markets:
            ms = by_ex.get(ex)
            if ms is None:
                continue
            d_l = listed.get(ex)
            mine = mine_of(ms)
            mine_ids = {od.order_id for od in mine}
            ents = [od for od in mine if ms.quote_meta[od.order_id].strategy.startswith("sl:e")]
            ent_ids = {od.order_id for od in ents}
            exits = {"YES": [od for od in mine if ms.quote_meta[od.order_id].strategy.startswith("sl:x") and not od.is_yes_bid],
                     "NO": [od for od in mine if ms.quote_meta[od.order_id].strategy.startswith("sl:x") and od.is_yes_bid]}
            k = self.kalshi_now(ms)
            ce = centres.get(ex)
            o = ms.others
            info: dict = {"c": None if d_l is None else d_l["c"], "median": None if ce is None else round(ce, 4),
                          "kalshi": None if k is None else round(k, 4), "levels": {},
                          "stock": {sd: [round(float(d["total"])), round(float(d["cost"]), 2)] for sd in ("YES", "NO")
                                    if (d := stock.get((ex, sd))) is not None}}
            hb_m[ex] = info
            # b/c. its offers: each lot at its entry + one step (or its 12 h move); never more than the shares held
            for sd in ("YES", "NO"):
                have_x = exits[sd]
                dd = stock.get((ex, sd))
                long_yes = sd == "YES"
                want_x = {p: int(q + 1e-6) for p, q in ((dd or {}).get("by_exit") or {}).items() if int(q + 1e-6) >= min_q}
                tagged: dict[float, list] = defaultdict(list)
                stray = []
                for od in have_x:
                    try:
                        p_tag = round(float(ms.quote_meta[od.order_id].strategy.split("@")[1]), 3)
                    except (IndexError, ValueError):
                        p_tag = None
                    (tagged[p_tag] if p_tag in want_x else stray).append(od)
                if ms.status != "open":
                    continue
                cancel(ms, stray, "standing ladder: this stock is gone or its offer has moved - the old offer goes")
                for p, w in sorted(want_x.items()):
                    px = p
                    if o is not None:  # never crossing the others' book: one tick off it
                        if long_yes and o.best_bid is not None and px <= o.best_bid + 1e-9:
                            px = round(o.best_bid + TICK, 3)
                        elif not long_yes and o.best_ask is not None and px >= o.best_ask - 1e-9:
                            px = round(o.best_ask - TICK, 3)
                    if not (0.005 - 1e-9 <= px <= 0.995 + 1e-9):
                        continue
                    good = [od for od in tagged.get(p, []) if abs(od.yes_price - px) <= hold]
                    gone = [od for od in tagged.get(p, []) if od not in good]
                    covered = sum(od.quantity for od in good)
                    for od in sorted(good, key=lambda d: -d.quantity):  # past the stock: the largest first
                        if covered <= w + 0.5:
                            break
                        gone.append(od)
                        covered -= od.quantity
                    rest = w - int(covered + 1e-6)
                    info.setdefault("offers", {}).setdefault(sd, []).append([p, w, int(covered)])
                    if rest >= min_q:
                        n_new += 1
                        out.append(Intent(strategy=f"sl:x{'a' if long_yes else 'b'}@{p:.3f}", market_id=ms.market_id,
                                          exchange_id=ex, fv=ms.fv.fv, fv_detail=ms.fv.as_dict(), book=book_summary(ms.book),
                                          kind="quote", side="ask" if long_yes else "bid", price=px, qty=rest, ttl_s=0.0,
                                          priority=PRIORITY_QUOTE - 1, cancel_order_ids=[od.order_id for od in gone],
                                          reason=(f"standing ladder offer (10-05 21:4x A2): {rest:,} {sd} at {p:.3f}, its lots' "
                                                  f"entry + one step or its {c.sl_exit_move_h:g} h move ({w:,} to offer there, "
                                                  f"{int(covered):,} resting)"
                                                  + (f"; resting at {px:.3f}, one tick off the book" if abs(px - p) > 1e-9 else ""))))
                    else:
                        cancel(ms, gone, "standing ladder: an offer off its price or past its stock")
            if d_l is None:
                take = ents if unl_left is None else ents[:max(0, unl_left)]
                if unl_left is not None:  # (10-08 A47: the list's leavers' entries, sl_unlist_cancel_per_loop a loop)
                    unl_left -= len(take)
                cancel(ms, take, "standing ladder: not on its list now (its stock keeps its offers)"
                       + ("; the rest in the next loops (A47)" if len(take) < len(ents) else ""))
                info["off"] = "not on the list now"
                continue
            if ms.status != "open" or k is None or ce is None or not ms.fv.has_fv or ms.fv.stale:
                cancel(ms, ents, "standing ladder: no fresh Kalshi price or no median here (or the market is not open)", urgent=True)
                info["off"] = ("no median" if ce is None else "no Kalshi price") if ms.status == "open" else f"market {ms.status}"
                continue
            if dmp_now and ex in dmp_now:  # 10-10 07:3x (catcher.sl_exclude_dump): a dump-list market, every loop
                cancel(ms, ents, "standing ladder: on the dump list (sl_exclude_dump) - its entries go, its stock keeps its "
                                 "offers", urgent=True)
                info["off"] = "on the dump list"
                continue
            # b. the entries: the cheap contract bought under its median, nearest first
            side = "bid" if d_l["c"] == "YES" else "ask"
            if (self.__dict__.get("_exit_first") or {}).get(ex) == ("YES" if side == "bid" else "NO"):  # 10-09 A66
                cancel(ms, ents, "standing ladder: the dead-cash rule's or B7's exit holds this side (A66) - no entries "
                                 "here until the position is flat", urgent=True)
                info["off"] = "an exit holds this side (A66)"
                continue
            own_net = (float((stock.get((ex, "YES")) or {}).get("total", 0.0))
                       - float((stock.get((ex, "NO")) or {}).get("total", 0.0)))
            oth = float(ms.position or 0.0) - own_net
            rest_o = [od for od in ms.open_orders if od.open and od.yes_price is not None and od.order_id not in ent_ids]
            opp = [float(od.yes_price) for od in rest_o if od.is_yes_bid != (side == "bid")]
            same = [float(od.yes_price) for od in rest_o if od.is_yes_bid == (side == "bid") and od.order_id not in mine_ids
                    and ((qm_ := ms.quote_meta.get(od.order_id)) is None or str(qm_.strategy or "").startswith(SL_EXIT_PRE))]
            opp += [p_ for is_b, p_, _x in pend.get(ms.market_id, []) if is_b != (side == "bid")]
            same += [p_ for is_b, p_, is_x in pend.get(ms.market_id, []) if is_b == (side == "bid") and is_x]
            oc = None
            if (side == "bid" and oth < -0.5) or (side == "ask" and oth > 0.5):
                oc = self.other_cost(ex, "NO" if oth < 0 else "YES", ("sl:",),
                                     float(ms.avg_cost) if ms.avg_cost is not None else None)
            ob_r = race_others(ms, side)

            def check(px_: float) -> tuple[str, str] | None:
                if side == "bid":
                    if opp and px_ >= min(opp) - 1e-9:
                        return "cross", f"would cross an own offer at {min(opp):.3f}"
                    if same and px_ > min(same) + 1e-9:
                        return "inside", f"would sit inside an own exit bid at {min(same):.3f}"
                    if oth < -0.5 and (oc is None or 1.0 - px_ < oc - 1e-9):
                        return "loss", (f"its fill would close {abs(oth):,.0f} NO another play holds (cost "
                                        f"{'unknown' if oc is None else f'{oc:.4f}'}) at a loss")
                    if rk.race_bid_sum_max and ob_r is not None and px_ + ob_r > rk.race_bid_sum_max + 1e-9:
                        return "race", (f"with our bids on the race's other legs ({ob_r:.3f}) it would break the race "
                                        f"guard's {rk.race_bid_sum_max:g}")
                else:
                    if opp and px_ <= max(opp) + 1e-9:
                        return "cross", f"would cross an own bid at {max(opp):.3f}"
                    if same and px_ < max(same) - 1e-9:
                        return "inside", f"would sit inside an own exit offer at {max(same):.3f}"
                    if oth > 0.5 and (oc is None or px_ < oc - 1e-9):
                        return "loss", (f"its fill would close {abs(oth):,.0f} YES another play holds (cost "
                                        f"{'unknown' if oc is None else f'{oc:.4f}'}) at a loss")
                    if rk.race_ask_sum_min and ob_r is not None and px_ + ob_r < rk.race_ask_sum_min - 1e-9:
                        return "race", (f"with our offers on the race's other legs ({ob_r:.3f}) it would break the race "
                                        f"guard's {rk.race_ask_sum_min:g}")
                return None

            s_mkt = sum(float((stock.get((ex, sd_)) or {}).get("cost", 0.0)) for sd_ in ("YES", "NO"))
            room_side = mkt_cap - s_mkt
            bids_here = sum(float(od.quantity) * float(od.yes_price) for od in ms.open_orders
                            if od.open and od.yes_price is not None and od.is_yes_bid) + pend_buys.get(ms.market_id, 0.0)
            labs_now = {f"{'b' if side == 'bid' else 'a'}{k_}" for k_ in range(1, n_lv + 1)}
            cancel(ms, [od for od in ents if ms.quote_meta[od.order_id].strategy[4:].split("@")[0] not in labs_now],
                   "standing ladder: not one of its levels on this side now")
            for k_ in range(1, n_lv + 1):
                lab = f"{'b' if side == 'bid' else 'a'}{k_}"
                have = [od for od in ents if ms.quote_meta[od.order_id].strategy.startswith(f"sl:e{lab}@")]
                px = (bid_price(round(ce - k_ * step, 6)) if side == "bid" else ask_price(round(ce + k_ * step, 6)))
                if o is not None:  # never crossing the others' book: one tick off it
                    if side == "bid" and o.best_ask is not None and px >= o.best_ask - 1e-9:
                        px = round(o.best_ask - TICK, 3)
                    elif side == "ask" and o.best_bid is not None and px <= o.best_bid + 1e-9:
                        px = round(o.best_bid + TICK, 3)
                px = round(px, 3)
                cp = px if side == "bid" else 1.0 - px
                why: tuple[str, str] | None = None
                if not entries_on:
                    why = ("stopped", "stopped by its tripwire")
                elif not (0.005 - 1e-9 <= px <= 0.995 + 1e-9):
                    why = ("grid", "no price on the grid")
                else:
                    why = check(px)
                room = min(order_cash, room_side, tot_cap - tot_cost - ent_cash, one)
                q = int(max(0.0, room) / max(cp, 0.005) + 1e-6) if why is None else 0
                keep = None
                if why is None and q >= min_q and q * cp >= 25.0:
                    keep = next((od for od in have if abs(od.yes_price - px) <= hold and abs(od.quantity - q) < 0.25 * q
                                 and od.quantity <= 1.1 * q + 0.5 and check(float(od.yes_price)) is None), None)
                    buys_o = bids_here - sum(float(od.quantity) * float(od.yes_price) for od in have if od.is_yes_bid)
                    if keep is None and cash is not None and cash - buys_o < q * cp - 1.0:
                        why = ("admission", f"would be refused by the platform: free cash {cash:,.0f} less our resting buys there "
                                            f"{buys_o:,.0f} is under its {q * cp:,.0f}")
                        q = 0
                kc = f"{ex}:{lab}"
                if why is not None and why[0] in ("cross", "inside", "loss", "race", "admission"):
                    off_now[kc] = why[0]
                    if now - float(said.get((kc, why[0]), 0.0)) >= 1800.0:
                        said[(kc, why[0])] = now
                        self.store.log("INFO", f"standing ladder level off: {ex} {'bid' if side == 'bid' else 'offer'} level {k_} "
                                               f"({k_ * c.sl_step_pts:g} pts {'under' if side == 'bid' else 'over'} its median "
                                               f"{ce:.4f}) = {px:.3f} {why[1]}", exchange=ex, lvl=lab, why=why[0])
                if q < min_q or q * cp < 25.0:
                    cancel(ms, have, "standing ladder: " + (why[1] if why is not None else "no room under its caps or no cash"),
                           urgent=why is not None and why[0] == "cross")
                    info["levels"][lab] = "off: " + (why[0] if why is not None else "caps or cash")
                    continue
                if keep is not None:
                    cancel(ms, [od for od in have if od is not keep], "standing ladder: a second order on this level")
                    used = keep.quantity * (keep.yes_price if side == "bid" else 1.0 - keep.yes_price)
                    info["levels"][lab] = [round(keep.yes_price, 3), int(keep.quantity)]
                else:
                    used = q * cp
                    info["levels"][lab] = [px, q]
                    if new_left <= 0:  # (e: placed in a later loop)
                        n_wait += 1
                        info.setdefault("waiting", []).append(lab)
                        room_side -= used
                        ent_cash += used
                        continue
                    new_left -= 1
                    n_new += 1
                    out.append(Intent(strategy=f"sl:e{lab}@{px:.3f}", market_id=ms.market_id, exchange_id=ex, fv=ms.fv.fv,
                                      fv_detail=ms.fv.as_dict(), book=book_summary(ms.book), kind="quote", side=side,
                                      price=px, qty=q, ttl_s=0.0, priority=PRIORITY_QUOTE,
                                      cancel_order_ids=[od.order_id for od in have],
                                      reason=(f"standing ladder (10-05 21:4x A2): {'YES bought' if side == 'bid' else 'NO bought'} "
                                              f"level {k_}, {k_ * c.sl_step_pts:g} pts under the contract's median ({ce:.4f} "
                                              f"YES), {q:,} sh = {q * cp:,.0f}; Kalshi {k:.3f}")))
                    if side == "bid":
                        bids_here += q * px
                room_side -= used
                ent_cash += used
                n_rest[side] += 1
        if changed:
            self._sl_save(st, now)
        lst = st.get("list") or {}
        self._sl_hb = {"start": st.get("start"), "stopped": st.get("stopped"), "list_at": lst.get("at"),
                       "list_next": None if lst.get("at") is None else float(lst["at"]) + c.sl_list_every_s,
                       "n_markets": len(listed), "markets": hb_m, "stock_cost": round(tot_cost, 2),
                       "stock_at_bid": round(open_val, 2), "at_bid": round(pnl_bid, 2), "entries_cash": round(ent_cash, 2),
                       "entries": dict(n_rest), "waiting": n_wait, "new_this_loop": n_new,
                       "realized": round(book["realized"], 2),
                       "realized_ex": {k_: round(v, 2) for k_, v in book["realized_ex"].items()},
                       "fills": [book["entries"], book["exits"]], "fills_by_level": book["levels"],
                       "lots_open": book["lots_open"], "off": off_now, "trip_lines": [round(trip, 2), round(trip_b, 2)],
                       "caps": [c.sl_order_cash, c.sl_market_pct, c.sl_total_pct]}
        return out
