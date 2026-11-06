"""10-11 21:1x orders (the strategist's A3; DECISIONS_STRAT, the 21:1x block): the dump play's hold mode, per market
(catcher.dump_hold_by {market: target shares} since 10-12 11:0x, the basket order 210; empty = off). A mixin of Engine;
its own state in kv 'hold'. 210: the hold markets join the dump list and have their own walls (hold_walls, at the
end of this file); the A3 text below stands where 210 does not change it.

a. A hold market is a dump-list market named in dump_hold_by. Its walls buy as today (A54's levels, 205b's 300-a-level
   form, or a max_level_qty_by wall where named). Its three exits (dump_exit_levels' thirds) are off: Engine.dump_exit_levels
   gives it no level, so Engine.fixed_exits rests none and drops every generic close there; the ticket gate drops the
   closes added after it (the no-exit and order sales, bank gains and runners, the release). Its stock is held to
   resolution, on purpose: 193 never touches it (a market with dump exit levels is outside the dead-cash rule), nor B7.
b. Its stake: stake_pct of the caps' smoothed bid base (Engine._cap_bank; the raw reading beside it). Its walls stop
   when its stock at cost reaches the stake (logged with the figures, kv 'hold' stake).
c. Its own tripwires, each logged with the figures (kv 'hold' tripped; the heartbeat), the walls stopped, the stock kept:
   Kalshi's YES for the market under dump_hold_kalshi_frac (half) of its value at the first hold fill (recorded when the
   hold first holds stock: kv 'hold' first); its YES past dump_hold_yes_line (0.50; Kalshi when fresh).
d. A66 owns its side (the side its stock is on: Engine.plan adds it to the closed sides), and no other play enters it -
   the hold gate drops other plays' entries that sell that side (the cheap NO side's, the house play's, A68's) and
   cancels such orders resting there; the other plays' exits of their own stock stay. 205e and 207 take the ladders out
   (a dump-list market); coverage is off (206).
e. The -5% at-bid line: hold stock enters the caps' base at cost (Engine.cap_base; the raw walk logged beside it). A
   separate line - hold stock at bid under dump_hold_report_frac (50%) of its cost in aggregate - is reported (WARN, once
   a crossing; the heartbeat), not acted on."""
from __future__ import annotations

import json
import logging
import math
import re

from .strategies.base import PRIORITY_URGENT_CANCEL, Intent, MarketState

log = logging.getLogger("sigcup.holdplay")

OWN_EXITS = ("touch:x", "sl:x", "cov:x", "mid:x", "news:exit", "news:fast", "call:x", "house:x", "lift:x")
WALL_TAG = "hold:wall-b"  # (10-12 210: the hold markets' own walls - YES bids, tagged by price)


class HoldMixin:
    """Engine's hold mode (10-11 21:1x A3). See the module's docstring."""

    def hold_state(self) -> dict:
        st = self.__dict__.get("_hold_st")
        if st is None:
            try:
                row = self.store.one("SELECT value FROM kv WHERE key='hold'")
                st = json.loads(row["value"]) if row and row["value"] else {}
            except Exception:  # noqa: BLE001
                st = {}
            self._hold_st = st
        return st

    def _hold_step_state(self) -> dict:
        """210d's state, {market: {"levels": [...], "read": the last read of its fills}} (kv 'hold_step')"""
        st = self.__dict__.get("_hold_step_st")
        if st is None:
            try:
                row = self.store.one("SELECT value FROM kv WHERE key='hold_step'")
                st = json.loads(row["value"]) if row and row["value"] else {}
            except Exception:  # noqa: BLE001
                st = {}
            self._hold_step_st = st
        return st

    def _hold_step_save(self, st: dict, now: float) -> None:
        try:
            self.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('hold_step', ?, ?)",
                               (json.dumps(st), now))
        except Exception as e:  # noqa: BLE001 - kept in memory
            log.warning("hold step state: %s", e)

    def _hold_save(self, st: dict, now: float) -> None:
        try:
            self.store.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES('hold', ?, ?)", (json.dumps(st), now))
        except Exception as e:  # noqa: BLE001 - kept in memory
            log.warning("hold state: %s", e)

    def hold_markets(self, now: float) -> dict[str, float]:
        """a: {exchange: target shares} - the markets named in catcher.dump_hold_by, on the dump list (they join it as hold
        markets - Engine.dump_markets; the strategist's fixed exits and tickets keep theirs off it) (none = off)."""
        by = {str(k): float(v) for k, v in (getattr(self.cfg.catcher, "dump_hold_by", None) or {}).items()}
        if not by:
            return {}
        dm = set(self.dump_markets(now) or {})
        return {ex: q for ex, q in by.items() if ex in dm}

    @staticmethod
    def _walk(ms: MarketState, q: float) -> float:
        """a position's value walked down the others' book (Engine.bid_bankroll's own way): YES held sold down the bids, NO
        held bought back up the asks; past the depth 0; no book: Kalshi's price"""
        o = ms.others
        f = ms.fv.fv if (ms.fv is not None and ms.fv.fv is not None) else 0.5
        if o is None:
            return abs(q) * (f if q > 0 else 1.0 - f)
        left, got = abs(q), 0.0
        for lv in (o.bids if q > 0 else o.asks):
            n = min(left, float(lv.quantity))
            if n <= 0:
                continue
            got += n * (float(lv.price) if q > 0 else 1.0 - float(lv.price))
            left -= n
            if left <= 1e-9:
                break
        return got

    @staticmethod
    def _top(ms: MarketState, q: float) -> float:
        o = ms.others
        px = None if o is None else (o.best_bid if q > 0 else o.best_ask)
        if px is None:
            f = ms.fv.fv if (ms.fv is not None and ms.fv.fv is not None) else 0.5
            return abs(q) * (f if q > 0 else 1.0 - f)
        return abs(q) * (float(px) if q > 0 else 1.0 - float(px))

    def hold_book(self, states: dict[str, MarketState], now: float, top: bool = False) -> dict[str, dict]:
        """{exchange: {side, q, cost, at_bid}} - the stock held in each hold market (its position, at its average cost),
        at bid for our size (the walk, or the top of book with top=True)."""
        out: dict[str, dict] = {}
        hm = self.hold_markets(now)
        if not hm:
            return out
        for ms in states.values():
            ex = ms.exchange_id
            q = float(ms.position or 0.0)
            if ex not in hm or abs(q) < 1.0:
                continue
            ac = float(ms.avg_cost) if ms.avg_cost is not None else None
            cost = abs(q) * ac if ac is not None else None
            out[ex] = {"side": "YES" if q > 0 else "NO", "q": q, "cost": cost,
                       "at_bid": self._top(ms, q) if top else self._walk(ms, q)}
        return out

    def hold_base_adjust(self, states: dict[str, MarketState], now: float, top: bool = False) -> tuple[float, float, float]:
        """e: (what the caps' base gains with the hold stock at cost in place of at bid, its cost, its value at bid)."""
        hb = self.hold_book(states, now, top=top)
        cost = sum(float(d["cost"]) for d in hb.values() if d["cost"] is not None)
        at_bid = sum(float(d["at_bid"]) for d in hb.values() if d["cost"] is not None)
        return cost - at_bid, cost, at_bid

    def hold_yes(self, ms: MarketState) -> float | None:
        """c: the market's YES - Kalshi's when fresh, else None"""
        if ms.fv is None or not ms.fv.has_fv or ms.fv.stale:
            return None
        k_ = self.kalshi_now(ms) if hasattr(self, "kalshi_now") else None
        return float(k_) if k_ is not None else (float(ms.fv.fv) if ms.fv.fv is not None else None)

    def hold_step(self, states: dict[str, MarketState], now: float) -> set[str]:
        """b/c/e: each hold market's stops this loop -> the markets whose bids stop, the reason in _hold_stop: its tripwires
        (sticky: Kalshi under half its first-loop value, its YES past the line), its target reached, its cap (its stock at
        cost at dump_hold_cap_pct of the caps' smoothed bid base), the global line (the hold stock at cost at
        dump_hold_total_pct of it: every hold market). Once a loop (cached by the clock). kv 'hold'; heartbeat."""
        c = self.cfg.catcher
        hm = self.hold_markets(now)
        if not hm:
            self._hold_hb = None
            self._hold_stop = (now, {})
            return set()
        cached = self.__dict__.get("_hold_stop")
        if cached is not None and cached[0] == now and self.__dict__.get("_hold_hb") is not None:
            return set(cached[1])
        st = self.hold_state()
        changed = False
        first: dict = st.setdefault("first", {})
        tripped: dict = st.setdefault("tripped", {})
        capped: dict = st.setdefault("capped", {})
        for ex in [str(x) for x in (getattr(c, "dump_hold_clear", None) or [])]:  # (the strategist's: records cleared)
            if ex in tripped or ex in first or ex in capped:
                for d_ in (tripped, first, capped):
                    d_.pop(ex, None)
                changed = True
                self.store.log("INFO", f"hold mode: {ex} its tripwire and first-loop records cleared (dump_hold_clear)",
                               exchange=ex)
        base = float(self.__dict__.get("_cap_bank") or 0.0)
        cb_ = self.__dict__.get("_cap_base_hb") or {}
        raw = float(cb_.get("bid_raw") or cb_.get("bid") or 0.0)
        cap_pct, tot_pct = float(c.dump_hold_cap_pct), float(c.dump_hold_total_pct)
        cap_by = {str(k_): float(v_) for k_, v_ in (getattr(c, "dump_hold_cap_pct_by", None) or {}).items()}  # (210c)
        book = self.hold_book(states, now)
        by_ex = {ms.exchange_id: ms for ms in states.values()}
        tc = sum(float(d["cost"]) for d in book.values() if d["cost"] is not None)
        tb = sum(float(d["at_bid"]) for d in book.values() if d["cost"] is not None)
        line = base * tot_pct / 100.0
        line_hit = base > 0 and tc >= line - 1e-6
        if line_hit != bool(st.get("line")):  # (the global line: every hold bid stops - logged, reported)
            st["line"] = line_hit
            changed = True
            self.store.log("WARN" if line_hit else "INFO",
                           (f"hold mode: the global line - the hold stock at cost {tc:,.0f} is at {tot_pct:g}% of the smoothed "
                            f"bid base {base:,.0f} ({line:,.0f}; raw {raw * tot_pct / 100.0:,.0f}) - every hold bid stops, "
                            "the stock kept") if line_hit else
                           f"hold mode: the hold stock at cost {tc:,.0f} is back under the global line {line:,.0f} "
                           f"({tot_pct:g}% of the smoothed bid base) - the hold bids resume")
        stop: dict[str, str] = {}
        hb_m: dict[str, dict] = {}
        for ex, target in sorted(hm.items()):
            ms = by_ex.get(ex)
            d = book.get(ex)
            q = float(d["q"]) if d is not None else 0.0
            held = q if q > 0 else 0.0
            cost = float((d or {}).get("cost") or 0.0)
            cap_pct_ = cap_by.get(ex, cap_pct)  # (20:3x item 1, 210c: its own cap where dump_hold_cap_pct_by names it)
            cap = base * cap_pct_ / 100.0
            y_ = self.hold_yes(ms) if ms is not None else None
            info = {"target": round(target), "held": round(held), "left": round(max(0.0, target - held)),
                    "cap_pct": cap_pct_, "cap": round(cap, 2), "cap_raw": round(raw * cap_pct_ / 100.0, 2),
                    "cost": round(cost, 2), "at_bid": round(float((d or {}).get("at_bid") or 0.0), 2),
                    "yes": None if y_ is None else round(y_, 4)}
            hb_m[ex] = info
            if ex not in first and y_ is not None:  # (its first loop as a hold market: Kalshi's value recorded)
                first[ex] = {"at": now, "kalshi": round(y_, 4), "q": round(held)}
                changed = True
                self.store.log("INFO", f"hold mode: {ex} Kalshi at its first loop {y_:.4f} (its tripwire under "
                                       f"{float(c.dump_hold_kalshi_frac) * y_:.4f}); {held:,.0f} YES held", exchange=ex)
            # c. the tripwires: Kalshi under half its first-loop value; the YES past the line
            if ex not in tripped and y_ is not None:
                why = None
                k0 = float((first.get(ex) or {}).get("kalshi") or 0.0)
                if k0 > 0 and y_ < float(c.dump_hold_kalshi_frac) * k0 - 1e-9:
                    why = f"Kalshi {y_:.4f} under {float(c.dump_hold_kalshi_frac):g} of its {k0:.4f} at its first loop"
                elif y_ > float(c.dump_hold_yes_line) + 1e-9:
                    why = f"its YES {y_:.4f} past {float(c.dump_hold_yes_line):g}"
                if why:
                    tripped[ex] = {"at": now, "why": why, "yes": round(y_, 4), "kalshi_first": k0 or None,
                                   "q": round(held), "cost": round(cost, 2)}
                    changed = True
                    self.store.log("WARN", f"hold mode tripwire: {ex} - {why}: its bids stop, its stock kept "
                                           f"({held:,.0f} shares at cost {cost:,.0f}, at bid {info['at_bid']:,.0f})",
                                   exchange=ex, yes=round(y_, 4))
            why_s = None
            if ex in tripped:
                why_s = "tripped"
            elif target <= 0.5 or held >= target - 0.5:
                why_s = "target"
            elif base <= 0:
                why_s = "no base yet"
            elif cost >= cap - 1e-6:
                why_s = "cap"
            elif line_hit:
                why_s = "line"
            if (why_s == "cap") != (ex in capped):  # (b. its cap: logged at each crossing)
                changed = True
                if why_s == "cap":
                    capped[ex] = {"at": now, "cost": round(cost, 2), "cap": round(cap, 2), "base": round(base, 2),
                                  "raw": round(raw, 2)}
                    self.store.log("INFO", f"hold mode: {ex} its stock at cost {cost:,.0f} reaches its cap {cap:,.0f} "
                                           f"({cap_pct_:g}% of the smoothed bid base {base:,.0f}; raw {raw * cap_pct_ / 100.0:,.0f})"
                                           " - its bids stop", exchange=ex)
                else:
                    capped.pop(ex, None)
                    self.store.log("INFO", f"hold mode: {ex} its stock at cost {cost:,.0f} is under its cap {cap:,.0f} "
                                           "again", exchange=ex)
            if why_s:
                stop[ex] = why_s
            info["stopped"] = why_s
        # e. the report line: hold stock at bid under the fraction of its cost, in aggregate (reported, not acted on)
        under = tc > 0 and tb < float(c.dump_hold_report_frac) * tc - 1e-6
        if under != bool(st.get("under")):
            st["under"] = under
            changed = True
            self.store.log("WARN" if under else "INFO",
                           (f"hold mode: the hold stock at bid {tb:,.0f} is under {float(c.dump_hold_report_frac):.0%} of its "
                            f"cost {tc:,.0f} in aggregate (reported, not acted on)") if under else
                           f"hold mode: the hold stock at bid {tb:,.0f} is back over {float(c.dump_hold_report_frac):.0%} of its "
                           f"cost {tc:,.0f}")
        if changed:
            self._hold_save(st, now)
        self._hold_hb = {"markets": hb_m, "stopped": dict(stop), "tripped": dict(tripped), "cost": round(tc, 2),
                         "at_bid": round(tb, 2), "under_report": under, "base": round(base, 2), "raw": round(raw, 2),
                         "line": {"pct": tot_pct, "at": round(line, 2), "raw": round(raw * tot_pct / 100.0, 2),
                                  "hit": line_hit}}
        self._hold_stop = (now, dict(stop))
        return set(stop)

    def hold_sides(self, states: dict[str, MarketState], now: float) -> dict[str, str]:
        """d: A66 owns each hold market's YES (the side its walls buy, 210: the strategist's YES holds): no entry of
        coverage's or the standing ladder's there."""
        hm = self.hold_markets(now)
        if not hm:
            return {}
        return {ex: "YES" for ex in hm}  # (210: YES holds - a little NO stock there is closed by its walls' first fills)

    def hold_gate(self, intents: list[Intent], states: dict[str, MarketState], now: float) -> list[Intent]:
        """d: in a hold market the catcher's bids on the side held go (its own walls buy there - Engine.hold_walls), and so
        does another play's entry that sells that side (the cheap NO side's, the house play's, A68's), with or without stock
        yet - new ones dropped, resting ones cancelled; the other plays' exits of their own stock stay. Each logged once a
        market every 30 min."""
        hm = self.hold_markets(now)
        if not hm:
            return intents
        self.hold_step(states, now)

        def buys_side(i_side: str | None, held: str) -> bool:  # (a YES bid buys YES; a YES offer buys NO)
            return (i_side == "bid") == (held == "YES")

        def drop(i: Intent) -> bool:
            ex = i.exchange_id
            if ex not in hm or i.kind not in ("quote", "take"):
                return False
            s = str(i.strategy or "")
            if s.startswith(WALL_TAG):
                return False  # (its own walls)
            held = "YES"  # (210: YES holds - the side its walls buy)
            if s.startswith("catcher:") and buys_side(i.side, held):
                return True  # (210: the catcher's bids are out of a hold market - its own walls buy there)
            if not buys_side(i.side, held) and not s.startswith(OWN_EXITS) and not s.startswith(("unwind:fixed", "risk")):
                return True  # (another play's entry that would sell the side held)
            return False

        out = [i for i in intents if not drop(i)]
        dropped = len(intents) - len(out)
        have = {oid for i in out if i.kind == "cancel" for oid in (i.cancel_order_ids or [])}
        said: dict = self.__dict__.setdefault("_hold_gate_said", {})
        by_ex = {ms.exchange_id: ms for ms in states.values()}
        n_c = 0
        for ex in hm:
            ms = by_ex.get(ex)
            if ms is None:
                continue
            ids = []
            for od in ms.open_orders:
                m = ms.quote_meta.get(od.order_id)
                if not od.open or od.order_id in have or m is None:
                    continue
                pseudo = Intent(strategy=m.strategy, market_id=ms.market_id, exchange_id=ex, kind="quote",
                                side="bid" if od.is_yes_bid else "ask", price=od.yes_price, qty=od.quantity)
                if drop(pseudo):
                    ids.append(od.order_id)
            if ids:
                n_c += len(ids)
                out.append(Intent(strategy="hold:gate", market_id=ms.market_id, exchange_id=ex, fv=ms.fv.fv, kind="cancel",
                                  cancel_order_ids=ids, priority=PRIORITY_URGENT_CANCEL,
                                  reason="hold mode: its own walls buy here, and no other play sells the side held - "
                                         "the order goes"))
            if ids and now - float(said.get(ex, 0.0)) >= 1800.0:
                said[ex] = now
                self.store.log("INFO", f"hold mode: {ex} - {len(ids)} orders cancelled (the catcher's bids, or another "
                                       "play's entries selling the side held)", exchange=ex)
        hb = self.__dict__.get("_hold_hb")
        if isinstance(hb, dict):
            hb["gate"] = {"dropped": dropped, "cancelled": n_c}
        return out

    # ------------------------------------------------------------------ 10-12 11:0x (210): the hold markets' own walls
    def hold_a54(self, ex: str, now: float) -> dict:
        """A54's quartile depths for one market (A54's case, as R's basket report counts it - tools/busy_extra.orders): its
        own dumps - an order (one timestamp's prints) whose direction is its own price path, else the tick rule against
        the print before it, else the last known direction, a sell of unwind.dump_exit_auto_shares+ with 3+ prints in the
        6 h before it - in catcher.dump_hold_a54_days, the latest unwind.dump_exit_auto_n; each one's reach, the 6 h median
        of the prints before it less its low (positive); the 25th / 50th / 75th percentiles -> {"at", "q": [q25, q50, q75]
        (None under unwind.dump_exit_auto_min dumps), "n"}. Re-read every catcher.dump_hold_a54_h."""
        import bisect
        import statistics

        c, u = self.cfg.catcher, self.cfg.unwind
        cache: dict = self.__dict__.setdefault("_hold_a54_c", {})
        e = cache.get(ex)
        if e and 0 <= now - float(e["at"]) < float(c.dump_hold_a54_h) * 3600.0:
            return e
        t0 = now - float(c.dump_hold_a54_days) * 86400.0
        try:
            rows = self.store.query("SELECT ts, price, size FROM t_trades WHERE exchange_id=? AND ts > ? AND ts <= ? "
                                    "ORDER BY ts, trade_id", (ex, t0 - 6 * 3600.0, now))
        except Exception:  # noqa: BLE001
            rows = []
        prints = [(float(r["ts"]), float(r["price"]), float(r["size"] or 0.0)) for r in rows if r["price"] is not None]
        ts_ = [p_[0] for p_ in prints]
        reaches: list[float] = []
        prev, last_d, k, n = None, 0, 0, len(prints)
        while k < n:  # (the orders: one timestamp's prints; their direction as busy_extra.orders gives it)
            j = k
            while j + 1 < n and prints[j + 1][0] == prints[k][0]:
                j += 1
            grp = prints[k:j + 1]
            k = j + 1
            d = (grp[-1][1] > grp[0][1]) - (grp[-1][1] < grp[0][1])
            if d == 0 and prev is not None:
                d = (grp[0][1] > prev) - (grp[0][1] < prev)
            if d == 0:
                d = last_d
            last_d = d or last_d
            prev = grp[-1][1]
            t, low = grp[0][0], min(p_[1] for p_ in grp)
            if d >= 0 or sum(p_[2] for p_ in grp) < float(u.dump_exit_auto_shares) - 1e-6 or t <= t0 or low <= 0:
                continue
            before = [p_[1] for p_ in prints[bisect.bisect_left(ts_, t - 6 * 3600.0):bisect.bisect_left(ts_, t)]]
            if len(before) < 3:
                continue
            r = statistics.median(before) - low
            if r > 0:
                reaches.append(r)
        reaches = reaches[-max(1, int(u.dump_exit_auto_n)):]
        qv = None
        if len(reaches) >= max(1, int(u.dump_exit_auto_min)):
            g = sorted(reaches)

            def q_(p_: float) -> float:
                k_ = (len(g) - 1) * p_
                f_, c_ = int(k_), min(int(k_) + 1, len(g) - 1)
                return g[f_] + (g[c_] - g[f_]) * (k_ - f_)

            qv = [round(q_(p_), 4) for p_ in (0.25, 0.5, 0.75)]
        e = {"at": now, "q": qv, "n": len(reaches)}
        cache[ex] = e
        self.store.log("INFO", (f"hold walls (210): {ex} A54's depths {qv[0]:.4f} / {qv[1]:.4f} / {qv[2]:.4f} - the quartiles "
                                f"of its latest {len(reaches)} dumps' reaches under their 6 h medians")
                       if qv else (f"hold walls (210): {ex} has {len(reaches)} dumps in {float(c.dump_hold_a54_days):g} days "
                                   f"(under {int(u.dump_exit_auto_min)}) - no A54 depths"), exchange=ex)
        return e

    def hold_median6h(self, ex: str, now: float) -> float | None:
        """A54's anchor: the median of the market's prints in the 6 h to now (under 3: its last 3 prints')"""
        import statistics

        try:
            px = [float(r["price"]) for r in self.store.query(
                "SELECT price FROM t_trades WHERE exchange_id=? AND ts > ? AND ts <= ?", (ex, now - 6 * 3600.0, now))
                  if r["price"] is not None]
            if len(px) < 3:
                px = [float(r["price"]) for r in self.store.query(
                    "SELECT price FROM t_trades WHERE exchange_id=? AND ts <= ? ORDER BY ts DESC LIMIT 3", (ex, now))
                      if r["price"] is not None]
        except Exception:  # noqa: BLE001
            return None
        return float(statistics.median(px)) if px else None

    def hold_levels(self, ms: MarketState, now: float) -> tuple[str, float | None, list[float], str]:
        """a hold market's three YES bid prices now -> (form, anchor, prices, note): "a54" - the 6 h median less A54's
        three depths (the 25th percentile the nearest); "offer" - the best offer (the others' book) less
        catcher.dump_hold_offer_offs. catcher.dump_hold_levels names a market's form; unnamed, "a54" where it has the
        dumps, else "offer"; "a54" short of dumps or prints falls back to "offer" (noted). Never at or over the best offer
        (one tick under it), never under the grid's floor."""
        from .prices import MIN_PRICE, TICK

        c = self.cfg.catcher
        ex = ms.exchange_id
        form = str((getattr(c, "dump_hold_levels", None) or {}).get(ex) or "")
        o = ms.others
        ask = float(o.best_ask) if (o is not None and o.best_ask is not None) else None
        note = ""
        anchor, pxs = None, []
        if form != "offer":
            a54 = self.hold_a54(ex, now)
            med = self.hold_median6h(ex, now) if a54["q"] else None
            if a54["q"] and med is not None:
                form, anchor = "a54", med
                pxs = [round(int((med - d_) / TICK + 1e-9) * TICK, 3) for d_ in a54["q"]]
            else:
                if form == "a54":
                    note = (f"A54 short: {a54['n']} dumps in {float(c.dump_hold_a54_days):g} days" if not a54["q"]
                            else "A54 short: no prints") + " - the offer form"
                form = "offer"
        if form == "offer":
            if ask is None:
                return form, None, [], (note + "; " if note else "") + "no offer to price from"
            anchor = ask
            pxs = [round(round((ask - float(off)) / TICK) * TICK, 3) for off in (c.dump_hold_offer_offs or [])]
        out = []
        for p_ in pxs:
            if ask is not None and p_ > ask - TICK + 1e-9:
                p_ = round(ask - TICK, 3)  # (resting only: one tick under the best offer at most)
            if p_ >= MIN_PRICE - 1e-9:
                out.append(round(p_, 3))
        return form, anchor, out, note

    def hold_fc_dump_walls(self, states: dict[str, MarketState], now: float) -> float:
        """210a item 2 (12:4x) as 13:2x-c reads it: the dump play's resting walls in cash - in the dump-list markets that are
        not hold markets (1077's, the joins') and catcher.dump_hold_fc_also's (1066), every resting order that spends cash
        on a fill, whatever its label, at the cash a fill uses (a YES bid at its price, an offer that buys NO at one less
        it); an order that returns cash - an offer of the YES held, a bid against the NO held (a fixed exit) - is out
        (Engine.allocate's netting). 10-13 08:5x g (213b, catcher.dump_hold_fc_walls): beside them, in every other market,
        the resting orders whose tag starts with one of those prefixes (the wall-class entries: "catcher:wall" - the
        catcher's walls, 1059's 250k @ 0.925 among them), each that spends cash on a fill, at the cash a fill uses; the
        market's stock nets against its other orders first (its closes), then against the walls; the ladders' orders and the
        hold walls' own stay out. Per market in Engine._hold_fc_walls_by"""
        from .risk import share_cost

        c = self.cfg.catcher
        dm = set(self.dump_markets(now) or {}) - set(self.hold_markets(now))
        dm |= {str(x) for x in (getattr(c, "dump_hold_fc_also", None) or [])}
        tot = 0.0
        for ms in states.values():
            if ms.exchange_id not in dm:
                continue
            left_long = max(0.0, float(ms.position or 0.0))
            left_short = max(0.0, -float(ms.position or 0.0))
            for od in ms.open_orders:
                if not od.open or od.yes_price is None:
                    continue
                if str(getattr(ms.quote_meta.get(od.order_id), "strategy", "") or "").startswith(WALL_TAG):
                    continue
                if od.is_yes_bid:
                    red = min(float(od.quantity), left_short)
                    left_short -= red
                else:
                    red = min(float(od.quantity), left_long)
                    left_long -= red
                tot += (float(od.quantity) - red) * share_cost("bid" if od.is_yes_bid else "ask", float(od.yes_price))
        pre = tuple(str(x) for x in (getattr(c, "dump_hold_fc_walls", None) or []) if str(x))
        by: dict[str, float] = {}
        for ms in states.values() if pre else ():
            if ms.exchange_id in dm:
                continue  # (counted above, whatever its label)
            tag = {od.order_id: str(getattr(ms.quote_meta.get(od.order_id), "strategy", "") or "") for od in ms.open_orders}
            walls = [od for od in ms.open_orders if od.open and od.yes_price is not None and tag[od.order_id].startswith(pre)
                     and not tag[od.order_id].startswith(WALL_TAG)]
            if not walls:
                continue
            left_long = max(0.0, float(ms.position or 0.0))
            left_short = max(0.0, -float(ms.position or 0.0))
            for od in ms.open_orders:  # (its other orders - its closes - take its stock first)
                if not od.open or od.yes_price is None or any(od is w_ for w_ in walls):
                    continue
                if od.is_yes_bid:
                    left_short -= min(float(od.quantity), left_short)
                else:
                    left_long -= min(float(od.quantity), left_long)
            amt = 0.0
            for od in walls:
                if od.is_yes_bid:
                    red = min(float(od.quantity), left_short)
                    left_short -= red
                else:
                    red = min(float(od.quantity), left_long)
                    left_long -= red
                amt += (float(od.quantity) - red) * share_cost("bid" if od.is_yes_bid else "ask", float(od.yes_price))
            if amt > 0:
                by[ms.exchange_id] = amt
        self._hold_fc_walls_by = by
        return tot + sum(by.values())

    @staticmethod
    def hold_shrink(room: float, full: dict[str, float], keep: dict[str, float]) -> tuple[float, dict[str, float]]:
        """10-12 14:1x item 2 (210b), the shrink order under the free-cash line and the floor, for the walls that are not
        anchors: room = what the line leaves them after the anchors whole; full = {market: its walls at full size, at
        their prices}; keep = {market: its least fraction} (catcher.dump_hold_keep_frac_by - 1065, a third). They shrink
        in proportion, one k (210a), but a market never under its least while the others can absorb the cut; with less
        room than the kept parts, those share it in proportion to them and the others go. Returns (the common k, {market:
        its k})"""
        if sum(full.values()) <= room + 1e-6:
            return 1.0, {ex: 1.0 for ex in full}
        kf = {ex: min(1.0, max(0.0, float(keep.get(ex) or 0.0))) for ex in full}
        kept = sum(kf[ex] * f for ex, f in full.items())
        if room <= kept + 1e-9:
            return 0.0, {ex: (kf[ex] * max(0.0, room) / kept if kept > 0 else 0.0) for ex in full}
        fixed = sorted((ex for ex in full if kf[ex] > 0), key=lambda ex: (kf[ex], ex))
        while True:
            free = sum(f for ex, f in full.items() if ex not in fixed)
            k = (room - sum(kf[ex] * full[ex] for ex in fixed)) / free if free > 0 else None
            if fixed and (k is None or kf[fixed[0]] <= k):
                fixed = fixed[1:]  # (the least keep at or under the common k: it shares the k - one at a time)
                continue
            k = min(1.0, max(0.0, float(k or 0.0)))
            return k, {ex: (kf[ex] if ex in fixed else k) for ex in full}

    @staticmethod
    def hold_step_up(st: dict | None, bases: list[float], ask: float | None, now: float, fills: list, hours: float,
                     max_ticks: int, bottom_from: float | None, clock_from: float, rested: list | None = None,
                     tick: float = 0.005, fill_min_pct: float = 0.0) -> tuple[dict, list[float], list[str]]:
        """10-12 20:2x-b and 20:3x item 2 (210d), one market's levels at its re-set (pure; the replay's tape cell runs it
        too): a hold wall level with no fill for `hours` steps one tick toward the best offer, never at or over it; a fill
        resets its clock and its steps. st: its state {"levels": [{"base", "price", "steps", "since", "fill", "said"}]}
        (None: the first run - each level's clock from clock_from, the walls live then); bases: the re-set's base prices,
        distinct, the nearest the offer first; ask: the best offer now (None: none); fills: [(ts, its price as placed,
        qty)] on its walls since the last read; bottom_from: its bottom level steps only from then (None: no exemption);
        rested: for each level of st, whether it had a wall since the last re-set (None: unknown, as if it had) - one the
        free-cash line left without a wall restarts its clock, as a placement. A level is its rank (the nearest the offer
        first), so its steps ride on its base as the A54 refresh and the hourly re-set to the offer move it. Its clock runs
        from its last fill, its last step or its placement; at this re-set a level whose clock has run `hours` steps one
        tick when one tick more stays under the best offer and under the level above (and within max_ticks over its base;
        0: no cap), and its clock restarts. Its price: its base plus its steps, under the best offer and the level above,
        never under its base. fill_min_pct (10-13 08:5x e, 213a; dump_hold_step_fill_pct): a fill resets its level only if
        it is that % or more of the size of the wall it filled (a fill's 4th item, as placed; a fill without one counts);
        a smaller one is logged once (its level's "sm": the newest such fill's time) and changes nothing.
        -> (the state, the prices - one a base, in order -, the lines to log)"""
        from .timeutil import fmt_local

        def ct(t_: float | None) -> str:
            return fmt_local(t_)[:11] if t_ else "-"

        logs: list[str] = []
        old = list((st or {}).get("levels") or [])
        lv: list[dict] = []
        for i, b in enumerate(bases):
            d = dict(old[i]) if i < len(old) else {"steps": 0, "since": clock_from if st is None else now, "fill": None,
                                                    "price": None, "said": None}
            if rested is not None and i < len(old) and i < len(rested) and not rested[i]:
                d["since"], d["said"] = now, None  # (no wall since its last re-set: its clock from its next placement)
            d["base"] = round(float(b), 3)
            lv.append(d)
        # the fills: each to the level whose price it was placed at (else the nearest); one after its clock's start
        # restarts it and resets its steps (back to its base at this re-set)
        hit: dict[int, list] = {}
        small: dict[int, list] = {}  # (213a: the fills under fill_min_pct of their wall - level -> [n, shares, largest, size])
        ref = [float(d["price"] if d.get("price") is not None else d["base"]) for d in lv]
        for f_ in sorted(fills, key=lambda f_: float(f_[0])):
            ts_, p_, q_ = f_[0], f_[1], f_[2]
            size_ = f_[3] if len(f_) > 3 else None
            if not lv:
                break
            k = next((i for i, r in enumerate(ref) if abs(r - float(p_)) < 1e-9), None)
            if k is None:
                k = min(range(len(lv)), key=lambda i: (round(abs(ref[i] - float(p_)), 6), i))  # (a tie: the level above)
            d = lv[k]
            if float(ts_) <= float(d["since"]) + 1e-9:
                continue  # (at or before its clock's start: counted already, or before its last step)
            if fill_min_pct > 0 and size_ and float(q_) < fill_min_pct / 100.0 * float(size_) - 1e-9:
                if float(ts_) > float(d.get("sm") or 0.0) + 1e-9:  # (a re-read of the same fill is logged once)
                    e_ = small.setdefault(k, [0, 0.0, 0.0, float(size_)])
                    e_[0] += 1
                    e_[1] += float(q_)
                    e_[2] = max(e_[2], float(q_))
                    e_[3] = float(size_)
                    d["sm"] = float(ts_)
                continue  # (213a: under fill_min_pct of its wall - its clock and steps as they are)
            e = hit.setdefault(k, [0, 0.0, int(d["steps"])])
            e[0] += 1
            e[1] += float(q_)
            d["since"], d["fill"], d["steps"], d["said"] = float(ts_), float(ts_), 0, None
        for k, (n_, q_, mx_, sz_) in sorted(small.items()):
            logs.append(f"level {k + 1} ({ref[k]:.3f}): {n_} fill(s) under {fill_min_pct:g}% of its wall, {q_:,.0f} shares (the "
                        f"largest {mx_:,.0f} of {sz_:,.0f}) - its clock and steps as they are (213a)")
        for k, (n_, q_, s_) in sorted(hit.items()):
            d = lv[k]
            logs.append(f"level {k + 1} ({ref[k]:.3f}): {n_} fill(s), {q_:,.0f} shares, the last at {ct(d['fill'])} - its "
                        f"clock restarts" + (f" and its {s_} step(s) over its base reset: back to {d['base']:.3f}" if s_ else ""))
        out: list[float] = []
        for i, d in enumerate(lv):
            b = d["base"]
            caps = ([(round(float(ask) - tick, 3), f"the best offer {float(ask):.3f}")] if ask is not None else []) + (
                [(round(out[i - 1] - tick, 3), f"the level above at {out[i - 1]:.3f}")] if i > 0 else [])
            cap, why = min(caps) if caps else (None, "")
            was = round(b + d["steps"] * tick, 3) if cap is None else max(b, min(round(b + d["steps"] * tick, 3), cap))
            age = now - float(d["since"])
            if hours > 0 and age >= hours * 3600.0 - 1e-6:
                if bottom_from is not None and i == len(lv) - 1 and now < bottom_from - 1e-6:
                    if d.get("said") != "exempt":
                        d["said"] = "exempt"
                        logs.append(f"level {i + 1} ({was:.3f}, the bottom): no fill on it for {age / 3600:.0f} h, exempt "
                                    f"until {ct(bottom_from)}")
                elif max_ticks > 0 and int(d["steps"]) >= max_ticks:
                    if d.get("said") != "max":
                        d["said"] = "max"
                        logs.append(f"level {i + 1} ({was:.3f}): no fill on it for {age / 3600:.0f} h, at its most - "
                                    f"{max_ticks} tick(s) over its base {b:.3f}")
                else:
                    nxt = round(b + (int(d["steps"]) + 1) * tick, 3)
                    if cap is None or nxt <= cap + 1e-9:
                        logs.append(f"level {i + 1}: {was:.3f} -> {nxt:.3f} - no fill on it for {age / 3600:.0f} h (its "
                                    f"clock from {ct(d['since'])}): one tick toward the best offer "
                                    + (f"{float(ask):.3f}" if ask is not None else "(none)")
                                    + f" (its base {b:.3f}, {int(d['steps']) + 1} tick(s) over it)")
                        d["steps"], d["since"], d["said"] = int(d["steps"]) + 1, now, None
                    elif d.get("said") != "cap":
                        d["said"] = "cap"
                        logs.append(f"level {i + 1} ({was:.3f}): no fill on it for {age / 3600:.0f} h, but one tick more "
                                    f"({nxt:.3f}) would be at or over {why}: it stays")
            p = round(b + int(d["steps"]) * tick, 3)
            if cap is not None:
                p = max(b, min(p, cap))
            d["price"] = p
            out.append(p)
        return {"levels": lv}, out, logs

    def _hold_step_reset(self, ex: str, ms: MarketState, full: dict, now: float,
                         w_old: dict | None) -> tuple[dict, dict, list]:
        """210d at a market's re-set: its levels' steps (hold_step_up) on its base prices, with the fills on its walls since
        the last read (fill_edges, each at its order's own price from its tag) and its state in kv 'hold_step' -> (its full
        levels at their prices, {new price: its level's old price} for a level 210d re-priced - its steps changed: a step,
        or a fill's reset (a base move alone is 210c's: the new price placed, the old one's order a stray) -, the
        heartbeat's levels)"""
        from .prices import TICK
        from .timeutil import parse_iso

        def ts_of(s_) -> float | None:
            try:
                d_ = parse_iso(str(s_)) if s_ else None
            except ValueError:
                d_ = None
            return d_.timestamp() if d_ else None

        c = self.cfg.catcher
        allst = self._hold_step_state()
        st = allst.get(ex)
        bases = sorted(full, reverse=True)
        t_from = ts_of(getattr(c, "dump_hold_step_from", "")) or now
        b_from = ts_of((getattr(c, "dump_hold_step_exempt_bottom", None) or {}).get(ex))
        t_read = (float(st.get("read") or 0.0) - 900.0) if st else t_from  # (a fill booked late: read again, counted once)
        fills = []
        try:
            for r in self.store.query("SELECT ts, price, qty, rule FROM fill_edges WHERE exchange_id=? AND ts > ? AND "
                                      "side='buy' AND rule LIKE ? ORDER BY ts", (ex, t_read, WALL_TAG + "%")):
                tag = str(r["rule"] or "").split(": ", 1)[0]
                try:
                    p_ = float(tag[len(WALL_TAG):])
                except ValueError:
                    p_ = float(r["price"] or 0.0)
                m_ = re.search(r"YES bid ([\d,]+) @", str(r["rule"] or ""))  # (213a: its wall's size, as placed)
                fills.append((float(r["ts"]), p_, float(r["qty"] or 0.0), float(m_.group(1).replace(",", "")) if m_ else None))
        except Exception as e:  # noqa: BLE001 - none counted at this re-set
            log.warning("hold walls (210d): %s fills unread: %s", ex, e)
        # (its levels' prices and steps at the last re-set; the first run's: its bases - the walls rest there, as 210c placed
        # them -, so a level that steps at once replaces its base's order)
        prev = [d.get("price") for d in st.get("levels") or []] if st else list(bases)
        prev_n = [int(d.get("steps") or 0) for d in st.get("levels") or []] if st else [0] * len(bases)
        had = (w_old or {}).get("had")
        rested = None if had is None else [p_ is not None and any(abs(float(p_) - h_) < 1e-9 for h_ in had) for p_ in prev]
        o = ms.others
        ask = float(o.best_ask) if (o is not None and o.best_ask is not None) else None
        new, prices, logs = self.hold_step_up(st, bases, ask, now, fills, float(c.dump_hold_step_h),
                                              int(getattr(c, "dump_hold_step_max", 0) or 0), b_from, t_from, rested, TICK,
                                              float(getattr(c, "dump_hold_step_fill_pct", 0.0) or 0.0))
        new["read"] = now
        allst[ex] = new
        self._hold_step_save(allst, now)
        for ln in logs:
            self.store.log("INFO", f"hold walls (210d): {ex} {ln}", exchange=ex)
        moved = {p_: float(prev[i]) for i, (p_, d) in enumerate(zip(prices, new["levels"]))
                 if i < len(prev) and prev[i] is not None and abs(float(prev[i]) - p_) > 1e-9
                 and int(d["steps"]) != prev_n[i]}
        return ({p_: full[b_] for b_, p_ in zip(bases, prices)}, moved,
                [[p_, d["base"], int(d["steps"]), round(float(d["since"]), 1)] for p_, d in zip(prices, new["levels"])])

    def hold_walls(self, states: dict[str, MarketState], now: float, cash: float | None = None) -> list[Intent]:
        """10-12 11:0x (210), as 12:3x / 12:4x amend it (210a): the hold markets' own walls - three YES bids each, resting
        only (never at or over the best offer: no take), at full size: a third of the remaining target a level, or
        catcher.dump_hold_level_qty_by's size where it names the market (954: 375,000 - the 1077 form, the anchor). Re-set
        every catcher.dump_hold_reset_s (prices and sizes; between re-sets a level that filled or went waits for the next
        one, one never placed is placed). A market's bids stop (Engine.hold_step) at its tripwires, its target, its band
        cap (its stock at cost at dump_hold_cap_pct of the smoothed bid base) or the 40% line (the hold stock at cost) -
        its walls cancelled at once; fills past a line are kept. The free-cash line (210a item 2), checked every loop:
        the resting hold walls at their prices within free cash (the platform's balance, raw) less the dump play's
        resting walls (hold_fc_dump_walls) - over it the other markets' walls shrink in proportion first, the anchors
        (dump_hold_level_qty_by's) last; under it again they restore at the next re-set; logged with both figures at each
        change. 14:1x item 2 (210b): a market in dump_hold_keep_frac_by (1065: a third) never shrinks under that fraction of
        its full size while the other walls can absorb the cut (hold_shrink) - empty, 210a's order exactly. 14:3x item 1
        (210b, catcher.dump_hold_retry): a replacement its re-set issued and the executor did not place (its write budget,
        a cancel not done) is issued again every loop while the order resting at that level is the exact one the re-set
        meant to replace (by order id) - a new wall partly filled since still waits for its re-set. Election night, no FV,
        or a market not open: its walls go (as the catcher's). Each re-set logs the market's line; heartbeat hold.walls
        and hold.fc."""
        from .strategies.base import PRIORITY_CANCEL, PRIORITY_QUOTE, book_summary

        c = self.cfg.catcher
        hm = self.hold_markets(now)
        st_w: dict = self.__dict__.setdefault("_hold_walls_st", {})
        by_ex = {ms.exchange_id: ms for ms in states.values()}
        out: list[Intent] = []

        def mine(ms: MarketState) -> list:
            return [od for od in ms.open_orders if od.open and (m_ := ms.quote_meta.get(od.order_id)) is not None
                    and str(m_.strategy or "").startswith(WALL_TAG)]

        def cancel(ms: MarketState, ods: list, why: str, urgent: bool) -> None:
            if ods:
                out.append(Intent(strategy="hold:walls", market_id=ms.market_id, exchange_id=ms.exchange_id, fv=ms.fv.fv,
                                  kind="cancel", cancel_order_ids=[od.order_id for od in ods],
                                  priority=PRIORITY_URGENT_CANCEL if urgent else PRIORITY_CANCEL,
                                  reason=f"hold walls (210): {why}"))

        for ms in states.values():  # (a market no longer held: its walls go)
            if ms.exchange_id not in hm:
                st_w.pop(ms.exchange_id, None)
                cancel(ms, mine(ms), "not a hold market now", urgent=False)
        if not hm:
            self._hold_walls_hb = None
            return out
        self.hold_step(states, now)
        stop = dict((self.__dict__.get("_hold_stop") or (now, {}))[1])
        hb = self.__dict__.get("_hold_hb") or {}
        info_m = hb.get("markets") or {}
        reset = max(60.0, float(c.dump_hold_reset_s))
        min_q = max(1.0, float(self.cfg.risk.min_order_qty))
        anchors = {str(x) for x in (getattr(c, "dump_hold_level_qty_by", None) or {})}
        for ex in sorted(hm):  # (election night, no FV, a market not open: as the catcher, its walls go)
            ms = by_ex.get(ex)
            if ms is None:
                continue
            why = ("election night" if self.cfg.is_election_night else f"market {ms.status}" if ms.status != "open"
                   else "no FV" if not ms.fv.has_fv else None)
            if why:
                stop.setdefault(ex, why)
        # 1. the plans due a re-set: prices, and the full size a level (a third of the target left, or its own size)
        step_h = float(getattr(c, "dump_hold_step_h", 0.0) or 0.0)
        due = [ex for ex in sorted(hm) if ex not in stop and ex in by_ex and not by_ex[ex].fv.stale
               and (ex not in st_w or now - float(st_w[ex]["at"]) >= reset - 1e-6)]
        for ex in due:
            ms = by_ex[ex]
            inf = info_m.get(ex) or {}
            form, anchor, pxs, note = self.hold_levels(ms, now)
            per = (getattr(c, "dump_hold_level_qty_by", None) or {}).get(ex)  # (210a: the 1077 form, its own size a level)
            per = float(per) if per else float(inf.get("left") or 0.0) / 3.0
            full: dict[float, int] = {}
            for p_ in pxs:
                full[p_] = full.get(p_, 0) + int(per)
            moved: dict = {}
            step_hb = None
            if step_h > 0 and full:  # (20:2x-b / 20:3x item 2, 210d: the step-up on stale levels)
                full, moved, step_hb = self._hold_step_reset(ex, ms, full, now, st_w.get(ex))
            full = {p_: q_ for p_, q_ in full.items() if q_ >= min_q and q_ * p_ >= 25.0}
            st_w[ex] = {"at": now, "form": form, "anchor": anchor, "full": full, "lv": dict(full), "seen": set(), "retry": {},
                        "note": note, "moved": moved, "step": step_hb, "had": set()}
        # 2. the free-cash line (every loop): the resting hold walls within free cash less the dump play's resting walls
        live_ex = [ex for ex in sorted(hm) if ex not in stop and ex in st_w]
        full_a = sum(p_ * q_ for ex in live_ex if ex in anchors for p_, q_ in st_w[ex]["full"].items())
        full_n = sum(p_ * q_ for ex in live_ex if ex not in anchors for p_, q_ in st_w[ex]["full"].items())
        keep_live = {ex: min(1.0, float(v)) for ex, v in ((str(x), y) for x, y in
                                                          (getattr(c, "dump_hold_keep_frac_by", None) or {}).items())
                     if ex in live_ex and ex not in anchors and float(v or 0.0) > 0}
        fc = None
        if cash is not None:
            dump_w = self.hold_fc_dump_walls(states, now)
            line_fc = max(0.0, float(cash) - dump_w)
            # 13:2x item 4 as 13:2x-b reads it, the cash floor: dump_hold_floor_pct of the smoothed bid base (raw logged) kept
            # after a full fill of every resting bid of the free-cash line's set - the hold walls and the dump play's walls
            # (the ladders' bids out): the hold walls within free cash less the dump play's resting walls less the floor
            floor_pct = float(getattr(c, "dump_hold_floor_pct", 0.0) or 0.0)
            base_f, raw_f = float(hb.get("base") or 0.0), float(hb.get("raw") or 0.0)
            floor = base_f * floor_pct / 100.0
            line_floor = max(0.0, float(cash) - dump_w - floor) if floor_pct > 0 else None
            line = min(line_fc, line_floor) if line_floor is not None else line_fc
            bound = "the floor" if (line_floor is not None and line_floor < line_fc - 1e-6) else "free cash"
            k_by: dict[str, float] = {}  # (210b: a market kept over the common k)
            if full_a + full_n <= line + 1e-6:
                k_n = k_a = 1.0
            elif full_a <= line + 1e-6:
                k_a, k_n = 1.0, max(0.0, (line - full_a) / full_n) if full_n > 0 else 1.0
                if keep_live:  # (210b: the shrink order - a market kept at its least, the others absorbing the cut)
                    k_n, k_by = self.hold_shrink(line - full_a, {ex: sum(p_ * q_ for p_, q_ in st_w[ex]["full"].items())
                                                                 for ex in live_ex if ex not in anchors}, keep_live)
            else:
                k_a, k_n = (line / full_a if full_a > 0 else 1.0), 0.0
            kept_over = tuple(sorted(ex for ex in keep_live if k_by.get(ex, k_n) > k_n + 1e-9))
            binding = k_n < 1.0 - 1e-9 or k_a < 1.0 - 1e-9
            wby = dict(self.__dict__.get("_hold_fc_walls_by") or {})  # (213b: the wall-class entries beyond the dump list)
            wtxt = ("" if not wby else " (of which the catcher's walls beyond the dump list " + ", ".join(
                f"{ex_} {v_:,.0f}" for ex_, v_ in sorted(wby.items(), key=lambda kv: -kv[1])) + ", 213b)")
            fc = {"free_cash": round(float(cash), 2), "dump_walls": round(dump_w, 2), "line_fc": round(line_fc, 2),
                  "floor_pct": floor_pct, "floor": round(floor, 2), "floor_raw": round(raw_f * floor_pct / 100.0, 2),
                  "line_floor": None if line_floor is None else round(line_floor, 2),
                  "line": round(line, 2), "bound": bound, "hold_full": round(full_a + full_n, 2),
                  "k_others": round(k_n, 4), "k_anchor": round(k_a, 4), "binding": binding}
            if wby:
                fc["walls_by"] = {ex_: round(v_, 2) for ex_, v_ in sorted(wby.items())}
            if keep_live:
                fc["k_keep"] = {ex: round(k_by.get(ex, k_n), 4) for ex in sorted(keep_live)}
                fc["keep_frac"] = {ex: round(keep_live[ex], 4) for ex in sorted(keep_live)}
            was = self.__dict__.get("_hold_fc_binding")
            if (was is None or bool(was) != binding or (binding and self.__dict__.get("_hold_fc_bound") != bound)
                    or (binding and self.__dict__.get("_hold_fc_kept", ()) != kept_over)
                    or self.__dict__.get("_hold_fc_wset", ()) != tuple(sorted(wby))):
                self._hold_fc_binding = binding
                self._hold_fc_bound = bound
                self._hold_fc_kept = kept_over
                self._hold_fc_wset = tuple(sorted(wby))
                self.store.log("WARN" if binding else "INFO",
                               f"hold walls (210a): the free-cash line {'binds' if binding else 'is clear'}"
                               + (f" ({bound})" if binding else "") + f" - free cash {float(cash):,.0f} less the dump "
                               f"play's resting walls {dump_w:,.0f}{wtxt} = {line_fc:,.0f}"
                               + ("" if line_floor is None else
                                  f"; the floor: free cash less the dump play's walls {dump_w:,.0f} less {floor_pct:g}% of the "
                                  f"smoothed bid base {base_f:,.0f} ({floor:,.0f}; raw {raw_f * floor_pct / 100.0:,.0f}) = "
                                  f"{line_floor:,.0f}")
                               + f"; the hold walls at full size {full_a + full_n:,.0f} (the anchor {full_a:,.0f})"
                               + (f" - the others shrink x{k_n:.3f}" + "".join(
                                   f", {ex} kept at x{k_by[ex]:.3f} (210b: its least x{keep_live[ex]:.3f} of its full "
                                   f"size)" for ex in kept_over) + f", the anchor x{k_a:.3f}" if binding else "")
                               + ("" if binding else " (they restore at their next re-set)"))
            # 20:2x item 2 (210b's churn line): between re-sets the walls that are not anchors shrink only once the line's
            # room for them (what it leaves after the anchors whole) has fallen dump_hold_churn_pct of their resting total
            # (at their prices) below the room they were sized at; under that their walls stay as they rest
            churn = float(getattr(c, "dump_hold_churn_pct", 0.0) or 0.0)
            # (10-13 08:5x b, 213a, dump_hold_churn_both: the line is literal - the four re-place on a move of the room either
            # way, growth included: between re-sets their walls also grow to the line's size once the room has risen that
            # much over the room they were sized at; the anchors as before, restored at their re-set)
            both = churn > 0 and bool(getattr(c, "dump_hold_churn_both", False))
            room_n = max(0.0, line - full_a)
            rest_n = (sum(float(od.quantity) * float(od.yes_price or 0.0) for ex in live_ex if ex not in anchors and ex in by_ex
                          for od in mine(by_ex[ex])) if churn > 0 else 0.0)
            band_c = churn / 100.0 * rest_n
            held_c: list[str] = []
            for ex in live_ex:
                w = st_w[ex]
                k_ = k_a if ex in anchors else k_by.get(ex, k_n)
                kf_ = keep_live.get(ex, 0.0)
                fresh = abs(float(w["at"]) - now) < 1e-9
                grow = both and ex not in anchors and w.get("room_ref") is not None
                lv_: dict = {}
                for p_, q_ in w["full"].items():
                    allow = int(q_ * k_)
                    if kf_ > 0 and k_ >= kf_ - 1e-12:  # (210b: never under its least - a third of 183,333 is 61,111)
                        allow = max(allow, math.ceil(q_ * kf_ - 1e-6))
                    allow = allow if (allow >= min_q and allow * p_ >= 25.0) else 0
                    # (a re-set takes the line's size; between re-sets a size only shrinks - it restores at the next one)
                    lv_[p_] = allow if (fresh or grow) else min(int(w["lv"].get(p_, 0)), allow)
                lv_ = {p_: q_ for p_, q_ in lv_.items() if q_ > 0}
                if churn > 0 and ex not in anchors:
                    ref = w.get("room_ref")
                    if fresh or ref is None:
                        w["room_ref"] = room_n
                    elif lv_ != w["lv"]:
                        mv_ = abs(float(ref) - room_n) if both else float(ref) - room_n
                        if mv_ < band_c - 1e-9:
                            held_c.append(ex)
                            continue  # (under the churn line: its walls stay as they rest, to the room's move or its re-set)
                        up_ = room_n > float(ref)
                        self.store.log("INFO", f"hold walls ({'213a' if both else '210b'}): {ex} re-sized between re-sets - "
                                               f"the line's room for the walls that are not anchors {room_n:,.0f} "
                                               f"{'rose' if up_ else 'fell'} {abs(float(ref) - room_n):,.0f} from "
                                               f"{float(ref):,.0f}, its size's ({churn:g}% of their resting walls "
                                               f"{rest_n:,.0f} is {band_c:,.0f})", exchange=ex)
                        w["room_ref"] = room_n
                        if both:  # (213a: the levels that grow are placed or re-placed at their new size - section 3)
                            g_ = w.setdefault("grow", set())
                            g_.update(f"{WALL_TAG}{p_:.3f}" for p_, q_ in lv_.items() if q_ > int(w["lv"].get(p_, 0)) + 0.5)
                            g_.difference_update(f"{WALL_TAG}{p_:.3f}" for p_, q_ in lv_.items()
                                                 if q_ < int(w["lv"].get(p_, 0)) - 0.5)
                w["lv"] = lv_
            if churn > 0:
                fc["churn"] = {"pct": churn, "both": both, "room": round(room_n, 2), "rest": round(rest_n, 2),
                               "band": round(band_c, 2), "held": held_c, "ref": {ex: round(float(st_w[ex]["room_ref"]), 2) for ex in live_ex
                                                       if st_w[ex].get("room_ref") is not None}}
                if tuple(held_c) != self.__dict__.get("_hold_churn_held", ()):
                    self._hold_churn_held = tuple(held_c)
                    if held_c:
                        self.store.log("INFO", f"hold walls ({'213a' if both else '210b'}): {', '.join(held_c)} - the line's "
                                               f"room for the walls that are not anchors {room_n:,.0f} is "
                                               + ("off" if both else "under") + " the room they were sized at ("
                                               + ", ".join(f"{float(st_w[ex]['room_ref']):,.0f}" for ex in held_c)
                                               + f") by less than {churn:g}% of their resting walls {rest_n:,.0f} "
                                               f"({band_c:,.0f}): their walls stay as they rest until it "
                                               + ("moves" if both else "falls") + " that far or their re-set (the churn line)")
        self._hold_fc_hb = fc
        for ex in live_ex:  # (210d: the levels that had a wall since their re-set - a level without one restarts its clock)
            st_w[ex].setdefault("had", set()).update(p_ for p_, q_ in st_w[ex]["lv"].items() if q_ > 0)
        for ex in due:  # (each re-set's line: its levels and every line it answers to)
            if ex not in st_w:
                continue
            w, inf = st_w[ex], info_m.get(ex) or {}
            anc = ("no anchor" if w["anchor"] is None else
                   f"the 6 h median {w['anchor']:.4f} less A54's depths" if w["form"] == "a54" else
                   f"the best offer {w['anchor']:.3f} less " + "/".join(f"{float(x):g}" for x in (c.dump_hold_offer_offs or [])))
            line = hb.get("line") or {}
            self.store.log("INFO", f"hold walls (210): {ex} re-set ({w['form']}: {anc}"
                                   + (f"; {w['note']}" if w["note"] else "") + ") - YES bids "
                                   + (", ".join(f"{q_:,} @ {p_:.3f}" for p_, q_ in sorted(w["lv"].items(), reverse=True)) or "none")
                                   + (f" (full {', '.join(f'{q_:,}' for _p, q_ in sorted(w['full'].items(), reverse=True))})"
                                      if w["lv"] != w["full"] else "")
                                   + f"; target {int(inf.get('target') or 0):,}, held {int(inf.get('held') or 0):,}, left "
                                   f"{int(inf.get('left') or 0):,}; its band cap {float(inf.get('cap') or 0):,.0f} "
                                   f"({float(inf.get('cap_pct') or c.dump_hold_cap_pct):g}% of the smoothed bid base "
                                   f"{float(hb.get('base') or 0):,.0f}; "
                                   f"raw {float(inf.get('cap_raw') or 0):,.0f}), its stock at cost {float(inf.get('cost') or 0):,.0f}; "
                                   f"the 40% line {float(line.get('at') or 0):,.0f} ({float(c.dump_hold_total_pct):g}%, stock "
                                   f"only) against the hold stock {float(hb.get('cost') or 0):,.0f}"
                                   + ("" if fc is None else f"; the free-cash line {fc['line_fc']:,.0f} (free cash "
                                      f"{fc['free_cash']:,.0f} less the dump play's walls {fc['dump_walls']:,.0f})"
                                      + ("" if fc["line_floor"] is None else f", the floor's {fc['line_floor']:,.0f} ("
                                         f"{fc['floor_pct']:g}%: {fc['floor']:,.0f}, raw {fc['floor_raw']:,.0f})")
                                      + f" against the hold walls {fc['hold_full']:,.0f}"), exchange=ex)
        # 3. the orders: keep what rests at a level, place what was never placed, re-place at a re-set what is off and at
        # any loop what rests over its (shrunk) size
        for ex in sorted(hm):
            ms = by_ex.get(ex)
            if ms is None:
                continue
            have = mine(ms)
            if ex in stop:
                st_w.pop(ex, None)
                cancel(ms, have, f"its bids stop ({stop[ex]})", urgent=stop[ex] in ("tripped", "line", "election night", "no FV"))
                continue
            w = st_w.get(ex)
            if w is None:
                continue  # (no plan yet: an FV stale at its first re-set - what rests stays)
            fresh = abs(float(w["at"]) - now) < 1e-9
            o = ms.others
            ask = float(o.best_ask) if (o is not None and o.best_ask is not None) else None
            by_tag: dict[str, list] = {}
            for od in have:
                by_tag.setdefault(str(ms.quote_meta[od.order_id].strategy), []).append(od)
            tags = {}
            retry = w.setdefault("retry", {})  # (210b, 14:3x item 1: a level -> the orders its re-set meant to replace)
            retry_on = bool(getattr(c, "dump_hold_retry", False))
            moved = w.get("moved") or {}  # (210d: a level its step or a fill's reset re-priced - its old order replaced)
            want = {f"{WALL_TAG}{p_:.3f}" for p_ in w["lv"]}
            grow = w.setdefault("grow", set())  # (213a: the levels the churn line grew between re-sets, to place at their size)
            grow.intersection_update(want)
            linked: set = set()
            # (210d: such a level with nothing at its new price takes over the orders at an old price of those levels that
            # is no longer wanted - one replacement, so no level goes empty; top down, so where adjacent levels step
            # together, each onto the old price of the one above, the top takes the bottom's old price)
            free = [f"{WALL_TAG}{p_:.3f}" for p_ in sorted(set(moved.values()), reverse=True)
                    if f"{WALL_TAG}{p_:.3f}" not in want and by_tag.get(f"{WALL_TAG}{p_:.3f}")]
            for p_, q_ in sorted(w["lv"].items(), reverse=True):
                tag = f"{WALL_TAG}{p_:.3f}"
                tags[tag] = (p_, q_)
                rest = by_tag.get(tag, [])
                again = False
                if rest:
                    w["seen"].add(tag)
                    off = (len(rest) > 1 or abs(float(rest[0].yes_price or 0) - p_) > 1e-9
                           or abs(float(rest[0].quantity) - q_) > 0.02 * q_ + 0.5)  # (a re-set: 2% off is re-placed)
                    over = float(rest[0].quantity) > 1.02 * q_ + 0.5  # (any loop: 2% over its line's size is re-placed)
                    if fresh:
                        if off and retry_on:
                            retry[tag] = {str(od.order_id) for od in rest}
                        else:
                            retry.pop(tag, None)
                    elif tag in retry:
                        # (the re-set's replacement not placed - the budget, a cancel not done: the very order it meant
                        # to replace still rests there, so it is issued again; anything else ends the retry)
                        again = bool(off and retry_on and all(str(od.order_id) in retry[tag] for od in rest))
                        if not again:
                            retry.pop(tag, None)
                        elif tag not in w.setdefault("retry_said", set()):
                            w["retry_said"].add(tag)
                            self.store.log("INFO", f"hold walls (210b): {ex} {p_:.3f} - its re-set's replacement was not "
                                                   f"placed (order {', '.join(sorted(retry[tag]))} still rests at "
                                                   f"{int(sum(float(od.quantity) for od in rest)):,}): issued again each "
                                                   f"loop until it is", exchange=ex)
                    under = tag in grow and float(rest[0].quantity) < 0.98 * q_ - 0.5 and len(rest) == 1
                    if tag in grow and not under:
                        grow.discard(tag)  # (213a: resting at its new size - done)
                    if not ((fresh and off) or over or again or under):
                        continue  # (resting at its level: kept, its queue place too)
                else:
                    retry.pop(tag, None)
                    if tag in w["seen"] and tag not in grow:
                        continue  # (filled or gone since its re-set: placed again at the next one)
                if ask is not None and p_ > ask - 1e-9:
                    continue  # (never at or over the best offer: it would take)
                if ms.fv.stale:
                    continue  # (Kalshi stale: nothing new)
                link, from_ = [], ""
                if not rest and p_ in moved and free:
                    t_old = free.pop(0)
                    link = [od for od in by_tag[t_old] if od.order_id not in linked]
                    linked.update(od.order_id for od in link)
                    if abs(float(t_old[len(WALL_TAG):]) - moved[p_]) > 1e-9:
                        from_ = f", in place of the order at {t_old[len(WALL_TAG):]}"
                how = (f"its level re-priced from {moved[p_]:.3f} (210d{from_})" if link else
                       "grown (213a: the room rose)" if (tag in grow and not fresh) else "placed" if not rest else
                       "retried (210b: its re-set missed it)" if (again and not fresh) else "re-set")
                grow.discard(tag)  # (issued once; a replacement the executor misses waits for the re-set, as 210a's)
                out.append(Intent(strategy=tag, market_id=ms.market_id, exchange_id=ex, fv=ms.fv.fv,
                                  fv_detail=ms.fv.as_dict(), book=book_summary(ms.book), kind="quote", side="bid",
                                  price=p_, qty=int(q_), ttl_s=0.0, priority=PRIORITY_QUOTE + 11,
                                  cancel_order_ids=[od.order_id for od in rest + link],
                                  reason=f"hold walls (210): {ex} YES bid {int(q_):,} @ {p_:.3f} ({w['form']}; "
                                         f"{how}; resting only, the best offer "
                                         + ("none" if ask is None else f"{ask:.3f}") + ")"))
            stray = [od for t_, ods in by_tag.items() if t_ not in tags for od in ods if od.order_id not in linked]
            cancel(ms, stray, "a level no longer wanted (its re-set, or the free-cash line)", urgent=False)
        self._hold_walls_hb = {ex: {"form": w["form"], "anchor": None if w["anchor"] is None else round(float(w["anchor"]), 4),
                                    "at": w["at"], "levels": [[p_, q_] for p_, q_ in sorted(w["lv"].items(), reverse=True)],
                                    "full": [[p_, q_] for p_, q_ in sorted(w["full"].items(), reverse=True)],
                                    "note": w["note"] or None,
                                    "retry": sorted(t_[len(WALL_TAG):] for t_ in (w.get("retry") or {})) or None,
                                    "steps": w.get("step")}
                               for ex, w in st_w.items() if ex in hm}
        if isinstance(self.__dict__.get("_hold_hb"), dict):
            self._hold_hb["walls"] = self._hold_walls_hb
            self._hold_hb["fc"] = self._hold_fc_hb
        return out
