"""One-screen operator console.

    sigcup tui

Every market with tournament bid/ask (sizes when depth is known), FV, confidence, gap
(best edge available right now vs FV, in points), our position and open orders, Kalshi age.

Keys
  Up/Down PgUp/PgDn  move        /  filter (Enter applies, empty clears)
  s  cycle sort (gap, race, position, title)
  b  BUY YES  on the selected market: type size, Enter; type limit or Enter for the best ask; y to send
  n  BUY NO   (= sell YES): size, limit (default best bid), confirm
  c  cancel our orders in this market      C  cancel ALL our orders (confirm)
  d  refresh this market's depth now        r  refresh all tops now
  q  quit                                   Esc  abort the current ticket

Orders are live only when trading.live = true AND no STOP file exists; otherwise they go
to the paper ledger (marked MANUAL) so you can rehearse with the same keys.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Callable

from ..config import Config
from ..db import Store
from ..executor import PaperExecutor
from ..prices import on_grid
from ..risk import RiskManager
from ..strategies.base import Intent, MarketState, PRIORITY_TAKE
from ..timeutil import expiry_iso, fmt_local, iso_utc
from ..tournament.client import ApiError, InFlight, StatusUnknown, TournamentClient, WritesDisabled
from ..tournament.models import Book, Level, OrderRequest
from .view import Row, View

SORTS = ("gap", "race", "position", "title")


@dataclass
class Ticket:
    row: Row
    side: str  # bid = buy YES, ask = sell YES (buy NO)
    qty: int | None = None
    price: float | None = None
    stage: str = "qty"  # qty -> price -> confirm
    cap: float | None = None  # per-market cap (SUSQies) for the size warning
    ttl_s: float | None = None  # live tickets expire after this many seconds
    confirm_word: str = "y"  # a ticket over the cap must be confirmed by retyping its size

    def default_price(self) -> float | None:
        return self.row.ask if self.side == "bid" else self.row.bid

    def sweep_pts(self) -> float | None:
        """How far the limit goes THROUGH the touch (it trades at once, sweeping the book up to it)."""
        touch = self.default_price()
        if touch is None or self.price is None:
            return None
        d = (self.price - touch) if self.side == "bid" else (touch - self.price)
        return d if d > 0 else 0.0

    def rest_pts(self) -> float | None:
        """How far the limit sits BEHIND the touch (it rests)."""
        touch = self.default_price()
        if touch is None or self.price is None:
            return None
        d = (touch - self.price) if self.side == "bid" else (self.price - touch)
        return d if d > 0 else 0.0

    def cost(self) -> float | None:
        if self.qty and self.price is not None:
            return self.qty * (self.price if self.side == "bid" else 1 - self.price)
        return None

    def describe(self, live: bool) -> str:
        if self.side == "bid":
            what, px = "BUY YES", f"{self.price:.3f}"
        else:  # prices are YES prices; spell out what the NO costs
            what, px = "BUY NO (sell YES)", f"YES {self.price:.3f} = NO {1 - self.price:.3f}"
        fv = self.row.fv.fv
        warn = ""
        if fv is not None and self.price is not None:
            e = (fv - self.price) if self.side == "bid" else (self.price - fv)
            warn = f"  edge vs FV {fv:.3f}: {e * 100:+.1f} pts"
            if e < -0.05:
                warn += "  !! WORSE THAN FV BY >5 PTS"
        sweep = self.sweep_pts()
        if sweep is not None and sweep > 0.10 + 1e-9:
            far = "offers up to" if self.side == "bid" else "bids down to"
            warn += f"  !! {sweep * 100:.0f} PTS THROUGH THE TOUCH: WILL SWEEP {far} {self.price:.3f} NOW"
        elif self.rest_pts() is not None and self.rest_pts() > 0.10 + 1e-9:
            warn += f"  !! {self.rest_pts() * 100:.0f} PTS AWAY FROM THE TOUCH {self.default_price():.3f}: it will rest"
        cost = self.cost()
        if cost is not None and self.cap is not None and cost > self.cap:
            warn += f"  !! COST {cost:,.0f} > PER-MARKET CAP {self.cap:,.0f}"
        exp = f"  expires in {self.ttl_s:.0f}s if unfilled" if (live and self.ttl_s) else ""
        return (f"{'LIVE' if live else 'PAPER'} {what} {self.qty} @ {px} on [{self.row.market_id}] "
                f"{self.row.short}  cost~{(cost or 0):,.0f}{warn}{exp}")


def parse_qty(text: str) -> int | None:
    t = text.strip().replace(",", "").lower()
    if not t:
        return None
    mult = 1
    if t.endswith("k"):
        mult, t = 1000, t[:-1]
    try:
        q = int(float(t) * mult)
    except ValueError:
        return None
    return q if q > 0 else None


def parse_price(text: str, default: float | None) -> float | None:
    t = text.strip()
    if not t:
        return default
    try:
        p = float(t)
    except ValueError:
        return None
    if p > 1:  # typed in cents/points
        p /= 100
    p = round(p, 3)
    return p if on_grid(p) else None


def to_order(ticket: Ticket, tournament_id: str | None) -> OrderRequest:
    assert ticket.qty and ticket.price is not None
    exp = expiry_iso(ticket.ttl_s) if ticket.ttl_s else None  # a forgotten ticket must not rest for days
    return OrderRequest(ticket.row.exchange_id, "yes", "buy" if ticket.side == "bid" else "sell", int(ticket.qty),
                        ticket.price, expiration=exp, tournament_id=tournament_id)


class Console:
    def __init__(
        self,
        cfg: Config,
        store: Store,
        *,
        read_client: TournamentClient | None = None,
        write_client: TournamentClient | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.cfg = cfg
        self.store = store
        self.read_client = read_client
        self.write_client = write_client
        self.clock = clock
        self.view = View(cfg, store, clock=clock)
        self.risk = RiskManager(cfg, store)
        self.rows: list[Row] = []
        self.visible: list[Row] = []
        self.sel = 0
        self.sort = "gap"
        self.filter = ""
        self.msg = "q quit | b buy YES | n buy NO | c cancel mkt | / filter | s sort"
        self.ticket: Ticket | None = None
        self.input_kind: str | None = None  # qty | price | confirm | filter | cancel_all
        self.last_rows = 0.0
        self.last_tops = 0.0
        self.last_positions = 0.0
        self.app = None
        self.input = None

    # ------------------------------------------------------------------ data
    @property
    def live(self) -> bool:
        return bool(self.cfg.trading.live and self.write_client is not None and self.write_client.allow_writes)

    def refresh(self, force: bool = False) -> None:
        now = self.clock()
        from ..engine import check_blackout

        if check_blackout(self.cfg, now)[0]:  # laptop blackout: nothing of ours runs
            self.msg = "laptop blackout window: console exiting"
            if self.app is not None and self.app.is_running:
                self.app.exit()
            else:
                raise SystemExit("laptop blackout window (see [schedule].blackout): exiting")
            return
        if self.read_client is not None and (force or now - self.last_tops > 20):
            try:
                ids = [r.exchange_id for r in self.rows] or [m.exchange_id for m in self.view.md.load_markets()]
                if ids:
                    from ..marketdata import MarketData

                    MarketData(self.store, self.read_client, clock=self.clock).tops(ids, max_age=0 if force else 20)
                self.last_tops = now
            except Exception as e:
                self.msg = f"tops refresh failed: {e}"
        if self.cfg.trading.live and self.read_client is not None and (force or now - self.last_positions > 30):
            # live: keep our own positions fresh (observe only snapshots them every 5 minutes)
            try:
                import json as _json

                pos = self.read_client.positions()
                self.store.executemany(
                    "INSERT INTO t_positions(ts,exchange_id,market_id,quantity,avg_cost,current_price,raw) VALUES(?,?,?,?,?,?,?)",
                    [(now, p.exchange_id, p.market_id, p.quantity, p.avg_cost, p.current_price, _json.dumps(p.raw)) for p in pos]
                    or [(now, "", "", 0.0, None, None, "{}")],
                )
            except Exception as e:
                self.msg = f"positions refresh failed: {e}"
            self.last_positions = now
        if force or now - self.last_rows > 3:
            self.rows = self.view.rows(self.cfg.trading.live)
            self.last_rows = now
        self.apply_view()

    def apply_view(self) -> None:
        rows = self.rows
        if self.filter:
            f = self.filter.lower()
            rows = [r for r in rows if f in r.short.lower() or f in r.title.lower() or f == r.market_id]
        key = {
            "gap": lambda r: (-(r.gap_pts if r.gap_pts is not None else -999), r.race_key),
            "race": lambda r: (r.race_key, r.party),
            "position": lambda r: (-abs(r.position), r.race_key),
            "title": lambda r: r.title,
        }[self.sort]
        self.visible = sorted(rows, key=key)
        self.sel = max(0, min(self.sel, len(self.visible) - 1))

    def selected(self) -> Row | None:
        return self.visible[self.sel] if self.visible else None

    # ------------------------------------------------------------------ actions
    def start_ticket(self, side: str) -> None:
        r = self.selected()
        if r is None:
            return
        if self.risk.stop_requested():
            self.msg = "STOP file present: order activity halted (sigcup resume)"
            return
        self.ticket = Ticket(r, side, cap=self.risk.market_cap(self.cfg.trading.starting_bankroll),
                             ttl_s=self.cfg.trading.manual_order_ttl_s if self.live else None)
        self.input_kind = "qty"
        self.msg = f"{'BUY YES' if side == 'bid' else 'BUY NO'} {r.short}: size? (e.g. 500 or 2k)  Esc aborts"

    def submit_input(self, text: str) -> None:
        kind = self.input_kind
        if kind == "filter":
            self.filter = text.strip()
            self.input_kind = None
            self.apply_view()
            return
        if kind in ("cancel_all", "cancel_market"):
            self.input_kind = None
            if text.strip().lower() == "y":
                self.cancel(all_markets=kind == "cancel_all")
            else:
                self.msg = "cancel aborted"
            return
        t = self.ticket
        if t is None:
            self.input_kind = None
            return
        if kind == "qty":
            q = parse_qty(text)
            if q is None:
                self.msg = "size? positive number (e.g. 500, 2k). Esc aborts"
                return
            t.qty, t.stage, self.input_kind = q, "price", "price"
            d = t.default_price()
            if t.side == "bid":
                self.msg = f"limit price? Enter = best ask {'-' if d is None else f'{d:.3f}'} (0.005 grid; 55 = 0.55)"
            else:
                self.msg = (f"limit price IN YES TERMS (you pay 1 - p per NO share)? Enter = best YES bid "
                            f"{'-' if d is None else f'{d:.3f}'} (0.005 grid; 55 = 0.55)")
        elif kind == "price":
            p = parse_price(text, t.default_price())
            if p is None:
                self.msg = "price must be on the 0.005 grid between 0.005 and 0.995 (or Enter for the touch)"
                return
            t.price, t.stage, self.input_kind = p, "confirm", "confirm"
            big = t.cost() is not None and t.cap is not None and t.cost() > t.cap
            sweeps = (t.sweep_pts() or 0) > 0.10 + 1e-9  # e.g. 95 typed for 9: it would sweep the book
            big = big or sweeps
            t.confirm_word = str(t.qty) if big else "y"
            self.msg = t.describe(self.live) + (f"   type the size {t.qty} to send" if big else "   send? y/N")
        elif kind == "confirm":
            self.input_kind = None
            if text.strip().lower() != t.confirm_word.lower():
                self.msg = "ticket aborted"
                self.ticket = None
                return
            self.send(t)
            self.ticket = None

    def send(self, t: Ticket) -> None:
        if self.risk.stop_requested():
            self.msg = "STOP file present: not sent"
            return
        if self.live:
            try:
                assert self.write_client is not None
                res = self.write_client.place_order(to_order(t, self.write_client.tournament_id))
                self.msg = (f"SENT order {res.order_id}: traded {res.quantity_traded:g} @ "
                            f"{res.fill_price if res.fill_price is not None else '-'}; resting={res.open}"
                            + (f" ({res.terminal_reason})" if res.terminal_reason else ""))
                self.store.log("INFO", "manual order", ticket=t.describe(True), result=res.raw)
                if res.open and res.order_id is not None:
                    # Recorded so the engine knows a manual order may rest before its next GET /orders
                    # (its tournament-wide cancel shortcut then stands down), with our YES-space price.
                    now = self.clock()
                    self.store.execute(
                        "INSERT OR REPLACE INTO t_orders(order_id,exchange_id,side,action,price,quantity,open,"
                        "created_at,expiration,intent_id,raw,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (str(res.order_id), t.row.exchange_id, "yes", "buy" if t.side == "bid" else "sell", t.price,
                         res.remaining if res.remaining is not None else t.qty, 1, iso_utc(now), None, None,
                         json.dumps({"manual": True}), now))
            except (ApiError, WritesDisabled) as e:
                if isinstance(e, (StatusUnknown, InFlight)) or getattr(e, "maybe_processed", False) or \
                        (isinstance(e, ApiError) and (e.status == 0 or e.status >= 500)):
                    self.msg = (f"UNKNOWN OUTCOME: the order may exist ({e}). Check open orders before retrying; "
                                f"it expires in {t.ttl_s or 0:.0f}s anyway")
                else:
                    self.msg = f"REJECTED: {e}"
                self.store.log("WARN", "manual order failed", ticket=t.describe(True), error=str(e))
        else:
            px = PaperExecutor(self.cfg, self.store, clock=self.clock)
            r = t.row
            depth = self.view.md.latest_depth().get(r.exchange_id)
            book = px.adjust_book(depth) if depth else Book(r.exchange_id, r.market_id,
                                                           [Level(r.bid, r.bid_size or 0)] if r.bid else [],
                                                           [Level(r.ask, r.ask_size or 0)] if r.ask else [])
            ms = MarketState(r.market_id, r.exchange_id, r.title, r.fv, book=book, book_ex_own=book, position=r.position)
            it = Intent(strategy="manual", market_id=r.market_id, exchange_id=r.exchange_id, kind="take", side=t.side,
                        price=t.price, qty=int(t.qty or 0), ttl_s=None, priority=PRIORITY_TAKE, fv=r.fv.fv,
                        fv_detail=r.fv.as_dict(), reason="manual ticket (paper)")
            px.execute([it], {r.market_id: ms}, "manual")
            self.msg = f"PAPER: {it.status} ({t.describe(False)})"
        self.refresh(force=True)

    def cancel(self, all_markets: bool = False) -> None:
        r = self.selected()
        if self.live:
            try:
                assert self.write_client is not None
                n = self.write_client.cancel_all() if all_markets else self.write_client.cancel_all(exchange_id=r.exchange_id)
                self.msg = f"cancelled {n} order(s)"
            except (ApiError, WritesDisabled) as e:
                self.msg = f"cancel failed: {e}"
        else:
            if all_markets:
                n = self.store.execute("UPDATE paper_orders SET status='cancelled' WHERE status='open'").rowcount
            else:
                n = self.store.execute("UPDATE paper_orders SET status='cancelled' WHERE status='open' AND exchange_id=?",
                                       (r.exchange_id,)).rowcount if r else 0
            self.msg = f"PAPER: cancelled {n} order(s)"
        self.refresh(force=True)

    def refresh_depth(self) -> None:
        r = self.selected()
        if r is None or self.read_client is None:
            self.msg = "no API key: depth refresh unavailable"
            return
        try:
            from ..marketdata import MarketData

            MarketData(self.store, self.read_client, clock=self.clock).fetch_depth(r.market_id, depth=self.cfg.observe.depth)
            self.msg = f"depth refreshed for {r.short}"
        except Exception as e:
            self.msg = f"depth refresh failed: {e}"
        self.refresh(force=True)

    # ------------------------------------------------------------------ rendering
    def header(self) -> str:
        mode = "LIVE" if self.live else "PAPER"
        stop = "  !! STOP FILE PRESENT" if self.risk.stop_requested() else ""
        k = self.view.kalshi_staleness()
        kage = f"{k['newest_age_s']:.0f}s" if k.get("tickers") else "none"
        if self.cfg.trading.live:
            s = self.view.live_summary(self.rows)
            money = f"bankroll@FV {s.get('bankroll_at_fv') or '-'}"
        else:
            s = self.view.paper_summary(self.rows)
            money = f"paper bankroll@FV {s['bankroll_at_fv']:,.0f} (P&L {s['pnl']:+,.0f})"
        return (f" SIG Cup console  {fmt_local(self.clock())} CT | {mode} | {self.cfg.trading.mode} | {money} | "
                f"Kalshi newest {kage} | sort={self.sort} filter={self.filter or '-'}{stop}")

    def table_lines(self, height: int = 40) -> list[tuple[str, str]]:
        hdr = f"{'ID':>4} {'Market':<22}{'Pos':>8} {'Bid':>6}{'(sz)':>7} {'Ask':>6}{'(sz)':>7} {'FV':>6} {'Cf':>2} {'Gap':>6} {'Kage':>5} {'Ord':>3}"
        out = [("class:hdr", hdr + "\n")]
        n = max(5, height - 4)
        start = max(0, min(self.sel - n // 2, max(0, len(self.visible) - n)))
        for i, r in enumerate(self.visible[start : start + n], start):
            fv = r.fv
            fvs = "  -   " if fv.fv is None else f"{fv.fv:6.3f}"
            cf = {"high": "H", "low": "L"}.get(fv.confidence, "-") + ("S" if fv.stale else "")
            gap = "   -  " if r.gap_pts is None else f"{r.gap_pts:+6.1f}"
            kage = "-" if fv.age_s is None else (f"{fv.age_s:.0f}s" if fv.age_s < 600 else f"{fv.age_s / 60:.0f}m")
            bsz = "" if r.bid_size is None else f"({r.bid_size:,.0f})"
            asz = "" if r.ask_size is None else f"({r.ask_size:,.0f})"
            line = (f"{r.market_id:>4} {r.short[:22]:<22}{r.position:>8,.0f} "
                    f"{'-' if r.bid is None else f'{r.bid:.3f}':>6}{bsz[:7]:>7} "
                    f"{'-' if r.ask is None else f'{r.ask:.3f}':>6}{asz[:7]:>7} {fvs} {cf:>2} {gap} {kage:>5} {r.open_orders or '':>3}")
            style = "class:sel" if i == self.sel else ("class:opp" if (r.gap_pts or 0) > 0 else "")
            out.append((style, line + "\n"))
        if not self.visible:
            out.append(("", "  (no markets: run `sigcup map` and start `sigcup observe` / `sigcup kalshi poll`)\n"))
        return out

    # ------------------------------------------------------------------ app
    def build_app(self, **app_kwargs):
        from prompt_toolkit.application import Application
        from prompt_toolkit.filters import Condition
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.layout import HSplit, Layout, Window
        from prompt_toolkit.layout.controls import FormattedTextControl
        from prompt_toolkit.styles import Style
        from prompt_toolkit.widgets import TextArea

        browsing = Condition(lambda: self.input_kind is None)
        typing = Condition(lambda: self.input_kind is not None)

        def accept(buff) -> bool:
            self.submit_input(buff.text)
            if self.input_kind is None and self.app is not None:
                self.app.layout.focus(table)
            return False

        self.input = TextArea(height=1, multiline=False, prompt="> ", accept_handler=accept)
        header = Window(FormattedTextControl(lambda: [("class:title", self.header())]), height=1)

        def table_text():
            self.refresh()
            h = self.app.output.get_size().rows if self.app is not None else 40
            return self.table_lines(h - 3)

        table = Window(FormattedTextControl(table_text, focusable=True), wrap_lines=False)
        status = Window(FormattedTextControl(lambda: [("class:msg", " " + self.msg)]), height=1)
        kb = KeyBindings()

        @kb.add("q", filter=browsing)
        def _(e):
            e.app.exit()

        @kb.add("up", filter=browsing)
        def _(e):
            self.sel = max(0, self.sel - 1)

        @kb.add("down", filter=browsing)
        def _(e):
            self.sel = min(len(self.visible) - 1, self.sel + 1)

        @kb.add("pageup", filter=browsing)
        def _(e):
            self.sel = max(0, self.sel - 20)

        @kb.add("pagedown", filter=browsing)
        def _(e):
            self.sel = min(len(self.visible) - 1, self.sel + 20)

        def begin(kind_msg: str, kind: str):
            self.input_kind = kind
            self.msg = kind_msg
            self.app.layout.focus(self.input)

        @kb.add("b", filter=browsing)
        def _(e):
            self.start_ticket("bid")
            if self.ticket:
                self.app.layout.focus(self.input)

        @kb.add("n", filter=browsing)
        def _(e):
            self.start_ticket("ask")
            if self.ticket:
                self.app.layout.focus(self.input)

        @kb.add("/", filter=browsing)
        def _(e):
            begin("filter text (Enter applies, empty clears)", "filter")

        @kb.add("s", filter=browsing)
        def _(e):
            self.sort = SORTS[(SORTS.index(self.sort) + 1) % len(SORTS)]
            self.apply_view()

        @kb.add("c", filter=browsing)
        def _(e):
            if self.live:  # live: it takes the engine's quotes in that market down too
                begin("cancel ALL our orders in this market (engine quotes too)? y/N", "cancel_market")
            else:
                self.cancel(all_markets=False)

        @kb.add("C", filter=browsing)
        def _(e):
            begin("cancel ALL our orders? y/N", "cancel_all")

        @kb.add("d", filter=browsing)
        def _(e):
            self.refresh_depth()

        @kb.add("r", filter=browsing)
        def _(e):
            self.refresh(force=True)
            self.msg = "refreshed"

        @kb.add("escape", filter=typing)
        def _(e):
            self.input_kind = None
            self.ticket = None
            self.msg = "aborted"
            self.input.text = ""
            self.app.layout.focus(table)

        style = Style.from_dict({"title": "reverse bold", "hdr": "bold underline", "sel": "reverse",
                                 "opp": "ansigreen", "msg": "ansiyellow"})
        root = HSplit([header, table, status, self.input])
        self.app = Application(layout=Layout(root, focused_element=table), key_bindings=kb, full_screen=True,
                               style=style, refresh_interval=2.0, **app_kwargs)
        return self.app

    def run(self) -> None:
        self.refresh(force=True)
        self.build_app().run()
