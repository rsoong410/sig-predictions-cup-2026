"""Command line: `python -m sigcup <command>` (or `sigcup <command>` once installed).

  init                 create config.toml from config.example.toml, create data/
  check                pre-flight: config, key, tournament id, mapping coverage, Kalshi (reads only) -> READY?
  selftest             every read endpoint once with the real key; verifies our parsers (reads only)
  canary               LIVE only: 2 one-share orders at 0.005/0.995 (unfillable), read back, cancel -> answers U2/U6/U13
  tournaments          list tournaments visible to the key (find slug/id)
  kalshi discover      crawl Kalshi's open events for the 2026 race/control markets (~70 GETs at <=1/s)
  kalshi poll          poll quotes for mapped tickers (60 s; 5 s with --election-night)
  map                  build data/mapping.csv (tournament market -> Kalshi ticker), keeps hand edits
  fv                   print the fair-value table
  observe              recorder: books every 30 s, leaderboard every 5 min (from observe.start_at)
  run                  strategy engine (paper unless trading.live = true; --paper forces paper)
  sniper               realtime taker: takes mispriced pushed books within ~1 s (paper unless --live, see sniper.py)
  realtime             OPTIONAL websocket book feed into the shared cache (unverified against live server)
  tui                  operator console
  status               bankroll, open orders, paper P&L, Kalshi staleness, loop health
  report               intents by strategy/status and paper fills marked at current FV
  stop | resume        create/remove the STOP kill-switch file (resume also clears today's loss pause)
  paper-demo           end-to-end paper run on recorded fixtures against the simulator
  record-fixtures      record real API responses (read-only calls) for regression tests
  prune-raw            delete raw API logs older than general.raw_retention_days
"""

from __future__ import annotations

import argparse
import json
import logging
import shutil
import sys
import time
from pathlib import Path

from .config import PROJECT_ROOT, Config, ConfigError, load_config, validate

log = logging.getLogger("sigcup")


def _cfg(args) -> Config:
    cfg = load_config(args.config)
    if getattr(args, "election_night", False):
        cfg.trading.mode = "election_night"
    return cfg


def _app(cfg: Config, process: str):
    from .app import App

    return App.build(cfg, process)


def _need_key(cfg: Config) -> None:
    if not cfg.tournament.resolved_api_key():
        sys.exit("No tournament API key. Put it in config.toml [tournament].api_key, a file named in "
                 "[tournament].api_key_file, or the SIGCUP_API_KEY environment variable.")


# ---------------------------------------------------------------------- commands
def cmd_init(args) -> None:
    dst = Path(args.config) if args.config else PROJECT_ROOT / "config.toml"
    src = PROJECT_ROOT / "config.example.toml"
    if dst.exists():
        print(f"{dst} already exists; not touching it")
    else:
        shutil.copyfile(src, dst)
        print(f"created {dst} (LIVE is false). Edit [tournament].api_key next.")
    (PROJECT_ROOT / "data").mkdir(exist_ok=True)
    cfg = load_config(dst)
    _app(cfg, "tools")
    print(f"database ready: {cfg.path(cfg.general.db_path)}")


def cmd_check(args) -> None:
    """Pre-flight: config, key, tournament id, mapping coverage, Kalshi, STOP/blackout. Reads only."""
    from .engine import check_blackout
    from .mapping import coverage, read_mapping
    from .risk import RiskManager

    cfg = _cfg(args)
    problems: list[str] = []
    for w in validate(cfg):
        print("WARN:", w)
    key = cfg.tournament.resolved_api_key()
    print(f"config: {cfg.source_path or '(defaults; no config.toml)'}")
    print(f"LIVE: {cfg.trading.live}   mode: {cfg.trading.mode}   host_role: {cfg.general.host_role}")
    if cfg.trading.live:
        print("!! LIVE is true: TUI tickets and canary send REAL orders. The engine stays paper unless "
              "started with `run --live`. Set it back to false when you're done.")
    print(f"tournament key: {'set (' + key[:4] + '...' + key[-2:] + ')' if key else 'MISSING'}")
    if not key:
        problems.append("no tournament API key")
    app = _app(cfg, "tools")
    if key:
        c = app.tournament()
        try:
            acct = c.account()
            print(f"account: {acct.get('username')} balance={acct.get('balance')}")
            t = c.tournament()
            print(f"tournament: {t.get('name')} slug={t.get('slug')} id={t.get('id')} status={t.get('status')} "
                  f"myBalance={t.get('myBalance')} pendingEnrolment={t.get('isPendingEnrolment')}")
            if cfg.tournament.tournament_id and t.get("id") != cfg.tournament.tournament_id:
                print(f"!! config tournament_id {cfg.tournament.tournament_id} != API id {t.get('id')}: update config.toml")
                problems.append("tournament_id mismatch")
        except Exception as e:
            print(f"tournament API check FAILED: {e}")
            problems.append(f"tournament API: {e}")
    k = app.kalshi()
    try:
        q = k.fetch_quotes(["CONTROLH-2026-D"])
        qq = q.get("CONTROLH-2026-D")
        print(f"Kalshi OK: CONTROLH-2026-D bid {qq.yes_bid} ask {qq.yes_ask} [{k.auth_note}]" if qq else "Kalshi: no quote returned")
        if not qq:
            problems.append("Kalshi returned no quote")
    except Exception as e:
        print(f"Kalshi check FAILED: {e}")
        problems.append(f"Kalshi: {e}")
    rows = read_mapping(cfg.path(cfg.fv.mapping_file))
    if rows:
        cov = coverage(rows, cfg.fv.min_mapping_confidence)
        print(f"mapping: {cov['markets']} rows, {cov['matched']} usable, {cov['below_threshold']} below threshold, "
              f"{cov['unmatched']} unmatched")
        if cov["below_threshold"] or cov["unmatched"]:
            print("   (fine to trade; those markets are skipped until you edit data/mapping.csv)")
    else:
        problems.append("no data/mapping.csv (run: python -m sigcup map)")
    if RiskManager(cfg).stop_requested():
        print("STOP file present: order activity is halted (python -m sigcup resume)")
    if check_blackout(cfg)[0]:
        problems.append("inside a laptop blackout window")
    print("READY" if not problems else "NOT READY: " + "; ".join(problems))


def cmd_selftest(args) -> None:
    """Every read endpoint once with the real key; checks our parsers understand the answers. Reads only."""
    cfg = _cfg(args)
    _need_key(cfg)
    app = _app(cfg, "tools")
    c = app.tournament()
    results: list[tuple[str, bool, str]] = []

    def step(name, fn):
        try:
            out = fn()
            results.append((name, True, out))
        except Exception as e:  # report and keep going
            results.append((name, False, f"{type(e).__name__}: {e}"))
        ok, msg = results[-1][1], results[-1][2]
        print(f"{'OK  ' if ok else 'FAIL'} {name:<28} {msg}", flush=True)

    ctx: dict = {}
    step("GET /account", lambda: f"user={c.account().get('username')}")
    step("GET /tournaments/{slug}", lambda: (lambda t: f"id={t.get('id')} balance={t.get('myBalance')} "
                                            f"pending={t.get('isPendingEnrolment')}")(c.tournament()))

    def markets():
        ms = c.list_markets(status="open")
        ctx["markets"] = ms
        bad = [m.market_id for m in ms if not m.exchange_id]
        return f"{len(ms)} open markets, first '{ms[0].title[:50]}' ex={ms[0].exchange_id}" + (f" NO-EXCHANGE {bad[:3]}" if bad else "")

    step("GET /markets (paged)", markets)
    ms = ctx.get("markets") or []
    ex_ids = [m.exchange_id for m in ms]

    def prices():
        tops = c.bulk_prices(ex_ids[:100])
        two = sum(1 for t in tops.values() if t.best_bid is not None and t.best_ask is not None)
        ctx["tops"] = tops
        return f"{len(tops)} tops, {two} two-sided"

    step("GET /exchanges/prices", prices)
    if ms:
        m0 = next((m for m in ms if (ctx.get("tops") or {}).get(m.exchange_id) and ctx["tops"][m.exchange_id].best_bid),
                  ms[0])
        step("GET /markets/{id}/orderbook", lambda: (lambda b: f"market {m0.market_id}: bid {b[0].best_bid} "
                                                     f"({b[0].best_bid_size}) ask {b[0].best_ask} ({b[0].best_ask_size}) "
                                                     f"asOf={b[0].as_of_seq}")(c.market_orderbook(m0.market_id)))
        step("GET /exchanges/{id}/orderbook", lambda: f"levels {len(c.exchange_orderbook(m0.exchange_id).bids)} bids")
        step("GET /exchanges/{id}/trades", lambda: f"{len(c.trades(m0.exchange_id, limit=5))} recent trades")
        step("GET /relationships", lambda: f"{len(c.relationships(m0.market_id))} relationships on market {m0.market_id}")
    step("GET /orders (open)", lambda: f"{len(c.open_orders())} open orders")
    step("GET .../portfolio/positions", lambda: f"{len(c.positions())} positions")
    step("GET .../portfolio/pnl", lambda: f"account value {c.pnl().get('totalAccountValue')}")
    step("GET /portfolio/fills", lambda: f"{len(c.fills(limit=50, max_pages=1))} fills")
    step("GET .../leaderboard", lambda: (lambda d: f"{len(d.get('leaderboard') or [])} rows, myRank={d.get('myRank')}, "
                                         f"total={d.get('total')}")(c.leaderboard(limit=10)))
    step("GET /relationships/constraints", lambda: f"{(c.constraint_violations() or {}).get('violationsCount')} violations")
    fails = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(fails)}/{len(results)} OK"
          + ("" if not fails else " (403s on portfolio endpoints are expected until your first trade enrols you)"))


def cmd_canary(args) -> None:
    """LIVE-only: two 1-share orders at unfillable prices, read back, cancel. Resolves MECHANICS U2/U6/U13/U15."""
    from .prices import MAX_PRICE, MIN_PRICE
    from .risk import RiskManager
    from .timeutil import expiry_iso
    from .tournament.models import OrderRequest

    cfg = _cfg(args)
    _need_key(cfg)
    if not cfg.trading.live:
        sys.exit("canary sends 2 real (unfillable) orders: set trading.live = true first (you can set it back after)")
    if RiskManager(cfg).stop_requested():
        sys.exit("STOP file present")
    if not args.yes and input("Place 2 one-share orders at 0.005 / 0.995 (cannot realistically fill)? type YES: ") != "YES":
        sys.exit("aborted")
    app = _app(cfg, "tui")
    r = app.tournament()
    w = app.tournament(allow_writes=True)
    ms = r.list_markets(status="open")
    tops = r.bulk_prices([m.exchange_id for m in ms[:100]])
    pick = next((m for m in ms if (t := tops.get(m.exchange_id)) and t.best_bid and t.best_ask
                 and 0.2 < (t.best_bid + t.best_ask) / 2 < 0.8), None)
    if pick is None:
        sys.exit("no suitable two-sided market found")
    print(f"market [{pick.market_id}] {pick.title} (exchange {pick.exchange_id})")
    bal0 = r.tournament().get("myBalance")
    reqs = [OrderRequest(pick.exchange_id, "yes", "buy", 1, MIN_PRICE, expiry_iso(120)),
            OrderRequest(pick.exchange_id, "yes", "sell", 1, MAX_PRICE, expiry_iso(120))]
    t_place = time.time()
    res = w.place_batch(reqs, idempotency_key=f"sigcup-canary-{int(time.time())}")
    print("placement results:", json.dumps(res, default=str)[:600])
    placed = {str((x.get("data") or {}).get("orderId")) for x in res if x.get("ok") and (x.get("data") or {}).get("open")}
    oo = []
    for _ in range(5):  # U15: GET /orders is a reporting projection that may trail the engine
        oo = [o for o in r.open_orders() if o.exchange_id == pick.exchange_id]
        if placed <= {o.order_id for o in oo}:
            break
        time.sleep(2)
    seen = placed <= {o.order_id for o in oo}
    print(f"U15: our resting orders {'appeared' if seen else 'had NOT appeared'} in GET /orders after "
          f"{time.time() - t_place:.1f} s (the bot treats just-placed orders as resting for "
          f"{cfg.trading.fresh_order_grace_s:.0f} s; raise trading.fresh_order_grace_s if this is close)")
    for o in oo:
        print(f"  open order {o.order_id}: side={o.side} action={o.action} priceLimit={o.price_limit} qty={o.quantity} "
              f"expires={o.expiration}  -> our YES view: {'bid' if o.is_yes_bid else 'ask'} @ {o.yes_price}")
    bal1 = r.tournament().get("myBalance")
    print(f"balance before {bal0} -> with 2 resting orders {bal1}  "
          f"(U2: {'resting orders DO reserve cash' if bal0 != bal1 else 'resting orders do NOT reserve cash'})")
    sell = next((o for o in oo if not o.is_yes_bid), None)
    if sell is not None:
        print(f"U13: our 'sell YES @ 0.995' is reported as side={sell.side} action={sell.action} priceLimit={sell.price_limit} "
              f"({'side-relative' if abs((sell.price_limit or 0) - 0.005) < 1e-9 else 'YES-normalized or other'})")
    n = w.cancel_all(exchange_id=pick.exchange_id)
    left = [o for o in r.open_orders() if o.exchange_id == pick.exchange_id]
    print(f"cancel-all on that exchange: cancelled {n}; still open: {len(left)}")
    print("U6: expirationDate was accepted" if res and all(x.get("ok") for x in res) else "U6: see placement results above")
    app.store.log("INFO", "canary run", market=pick.market_id, results=res, balance_before=bal0, balance_after=bal1)


def cmd_tournaments(args) -> None:
    cfg = _cfg(args)
    _need_key(cfg)
    for t in _app(cfg, "tools").tournament().tournaments():
        print(f"{t.get('slug'):<28} {t.get('id')}  {t.get('status'):<8} {t.get('name')}  myBalance={t.get('myBalance')}")


def cmd_kalshi(args) -> None:
    cfg = _cfg(args)
    app = _app(cfg, "kalshi")
    reader = app.kalshi()
    if args.kalshi_cmd == "discover":
        evs = reader.discover(progress=lambda s: print(s, flush=True))
        print(f"stored {len(evs)} race events, {sum(len(e.get('markets') or []) for e in evs)} markets")
        if args.export:
            Path(args.export).write_text(json.dumps(evs), encoding="utf-8")
            print(f"exported to {args.export}")
    elif args.kalshi_cmd == "poll":
        from .kalshi.poller import run_poller

        if args.election_night:
            cfg.trading.mode = "election_night"
        print(f"polling Kalshi every {args.interval or (cfg.election_night.kalshi_poll_s if cfg.is_election_night else cfg.kalshi.poll_interval_s)} s "
              f"(<= {min(cfg.kalshi.requests_per_second, 1.0)} req/s shared). Ctrl-C to stop.")
        run_poller(cfg, app.store, reader, once=args.once, interval=args.interval)
    elif args.kalshi_cmd == "search":
        words = [w.lower() for w in args.words]
        rows = app.store.query("SELECT m.ticker, m.title, m.yes_sub_title, e.title AS et, l.yes_bid, l.yes_ask "
                               "FROM k_markets m LEFT JOIN k_events e ON e.event_ticker = m.event_ticker "
                               "LEFT JOIN k_latest l ON l.ticker = m.ticker")
        hits = [r for r in rows if all(w in f"{r['ticker']} {r['title']} {r['yes_sub_title']} {r['et']}".lower() for w in words)]
        if not rows:
            print("no Kalshi markets in the DB yet: run `python -m sigcup kalshi discover` (or `map`) first")
        for r in hits[:40]:
            q = "" if r["yes_bid"] is None and r["yes_ask"] is None else f"  bid {r['yes_bid']} ask {r['yes_ask']}"
            print(f"{r['ticker']:<30} {r['et'] or '':<34} {r['title'][:55]:<55} [{r['yes_sub_title']}]{q}")
        print(f"{len(hits)} match(es)")


def _load_events_for_mapping(cfg: Config, app, source: str) -> list[dict]:
    from .demo import load_kalshi_events

    if source == "fixture":
        return load_kalshi_events()
    if source == "auto":
        row = app.store.one("SELECT MAX(updated_at) t FROM k_events")
        if row and row["t"] and time.time() - row["t"] > 12 * 3600:
            print("stored Kalshi events are > 12 h old: re-running discovery (~70 requests at <= 1/s) ...")
            source = "discover"
    evs = app.kalshi().load_events() if source in ("db", "auto") else []
    if not evs and source in ("auto", "discover"):
        print("no Kalshi events in the DB: running discovery (~70 requests at <= 1/s) ...")
        evs = app.kalshi().discover(progress=lambda s: None)
    if not evs and source == "auto":
        print("discovery returned nothing; falling back to the recorded fixture")
        evs = load_kalshi_events()
    return evs


def cmd_map(args) -> None:
    from .mapping import auto_map, coverage, merge_mappings, read_mapping, write_mapping
    from .marketdata import MarketData

    cfg = _cfg(args)
    app = _app(cfg, "tools")
    source = args.markets
    markets = []
    if source in ("auto", "api") and cfg.tournament.resolved_api_key():
        c = app.tournament()
        markets = c.list_markets(status="open")
        MarketData(app.store, c).save_markets(markets)
        print(f"tournament markets from API: {len(markets)}")
    if not markets and source in ("auto", "public"):
        from .tournament.public import fetch_public_markets, public_row_to_market

        rows, meta = fetch_public_markets(cfg.tournament.public_base_url)
        markets = [public_row_to_market(r) for r in rows]
        MarketData(app.store).save_markets(markets)
        print(f"tournament markets from the public site: {len(markets)} (tournament {meta.get('effectiveTournamentId')})")
    if not markets:
        from .demo import load_public_markets

        markets = load_public_markets()
        print(f"tournament markets from the recorded fixture: {len(markets)}")
    events = _load_events_for_mapping(cfg, app, args.kalshi)
    auto = auto_map(markets, events)
    out = Path(args.out) if args.out else cfg.path(cfg.fv.mapping_file)
    merged, notes = merge_mappings(auto, read_mapping(out), force=args.force)
    write_mapping(out, merged)
    cov = coverage(merged, cfg.fv.min_mapping_confidence)
    print(f"wrote {out}")
    print(f"coverage: {cov['markets']} markets | matched >= {cfg.fv.min_mapping_confidence}: {cov['matched']} | "
          f"below threshold (verify): {cov['below_threshold']} | unmatched (fill by hand): {cov['unmatched']}")
    for n in notes:
        print("  ", n)
    for r in merged:
        if not r.kalshi_ticker or (isinstance(r.confidence, float) and r.confidence < 0.9):
            print(f"  REVIEW {r.tournament_id:>4} {r.title[:60]:<60} -> {r.kalshi_ticker or '(none)'} "
                  f"conf={r.confidence} {r.notes}")


def cmd_fv(args) -> None:
    from .operator.view import View

    cfg = _cfg(args)
    app = _app(cfg, "tools")
    rows = View(cfg, app.store).rows()
    rows.sort(key=lambda r: -(abs(r.gap_pts) if r.gap_pts is not None else -1) if args.sort == "gap" else r.race_key)
    print(f"{'ID':>4} {'Market':<22} {'Kalshi':<24} {'FV':>6} {'Conf':<5} {'Age':>6} {'T.bid':>6} {'T.ask':>6} {'Gap':>6} flags")
    for r in rows:
        f = r.fv
        if not args.all and f.fv is None:
            continue
        print(f"{r.market_id:>4} {r.short[:22]:<22} {str(f.kalshi_ticker or f.source)[:24]:<24} "
              f"{'-' if f.fv is None else f'{f.fv:.3f}':>6} {f.confidence:<5} {'-' if f.age_s is None else f'{f.age_s:.0f}s':>6} "
              f"{'-' if r.bid is None else f'{r.bid:.3f}':>6} {'-' if r.ask is None else f'{r.ask:.3f}':>6} "
              f"{'-' if r.gap_pts is None else f'{r.gap_pts:+.1f}':>6} {','.join(f.flags)}")


def cmd_observe(args) -> None:
    from .observe import Observer

    cfg = _cfg(args)
    _need_key(cfg)
    if args.now:
        cfg.observe.start_at = "2000-01-01T00:00:00+00:00"
    app = _app(cfg, "observe")
    obs = Observer(cfg, app.store, app.tournament())
    print(f"observe: books every {cfg.observe.book_interval_s:.0f}s, leaderboard every {cfg.observe.leaderboard_interval_s:.0f}s, "
          f"starting {cfg.observe.start_at}. Ctrl-C to stop.")
    obs.run_forever(max_cycles=args.cycles)


def cmd_run(args) -> None:
    from .engine import Engine
    from .executor import LiveExecutor, PaperExecutor

    cfg = _cfg(args)
    _need_key(cfg)
    # The ENGINE trades live only with BOTH trading.live = true AND --live. DAY1 has you set LIVE for
    # a manual TUI trade or the canary; a forgotten flag must never start an automated live engine.
    if args.live and not cfg.trading.live:
        sys.exit("run --live needs trading.live = true in config.toml")
    paper = args.paper or not (args.live and cfg.trading.live)
    if paper and cfg.trading.live and not args.paper:
        print("note: trading.live = true (manual/canary orders are real) but the engine stays PAPER: add --live")
    app = _app(cfg, "engine")
    client = app.tournament()
    if paper:
        executor = PaperExecutor(cfg, app.store)
        banner = "PAPER MODE: every decision is computed and logged; NO orders are sent."
    else:
        executor = LiveExecutor(cfg, app.store, app.tournament(allow_writes=True))
        banner = "LIVE MODE: orders WILL be sent to the tournament. Create a file named STOP to halt."
    print("=" * len(banner) + "\n" + banner + "\n" + "=" * len(banner))
    app.store.log("WARN" if not paper else "INFO", "engine start", mode="paper" if paper else "live",
                  trading_mode=cfg.trading.mode)
    eng = Engine(cfg, app.store, client, executor, kalshi=app.kalshi())
    if args.once:
        print(json.dumps(eng.step(), indent=1, default=str))
    else:
        import signal

        def _stop(signum, frame):  # systemd stop / deploy restart: finish the request in flight, then exit
            eng.stopping = True
            executor.stopping = True
            app.store.log("WARN", "engine stop requested (signal): no new writes; exiting after this loop")

        signal.signal(signal.SIGTERM, _stop)
        eng.run_forever(max_loops=args.loops)


def cmd_sniper(args) -> None:
    """Realtime taker (sigcup/sniper.py). Live needs trading.live, [sniper] live, [taker] engine_enabled = false AND
    --live: a `live = true` left over from a manual trade must never start an automated live taker."""
    from .sniper import live_problems, run_sniper

    cfg = _cfg(args)
    _need_key(cfg)
    if args.live and live_problems(cfg):
        sys.exit("sniper --live refused: " + "; ".join(live_problems(cfg)))
    live = bool(args.live)
    if not live and cfg.trading.live and cfg.sniper.live:
        print("note: trading.live and [sniper] live are true but the sniper stays PAPER: add --live")
    rl = cfg.tournament.ratelimit
    missing = [name for name, shares in (("reads_per_min", rl.reads_per_min), ("writes_per_min", rl.writes_per_min))
               if "sniper" not in shares]
    if missing:
        print(f"note: config.toml lists [tournament.ratelimit] {' and '.join(missing)} without the sniper: it gets "
              f"the fallback share (5 reads, 1 write a minute). Add sniper = 6 (see config.example.toml).")
    if live:
        banner = "SNIPER LIVE MODE: takes WILL be sent to the tournament. Create a file named STOP to halt."
    else:
        banner = "SNIPER PAPER MODE: every take is computed and logged (strategy 'sniper'); NO orders are sent."
    print("=" * len(banner) + "\n" + banner + "\n" + "=" * len(banner))
    app = _app(cfg, "sniper")
    app.store.log("WARN" if live else "INFO", "sniper start", mode="live" if live else "paper",
                  trading_mode=cfg.trading.mode)
    run_sniper(cfg, app, live=live)


def shadow_sink(store):
    """Validation mode: record each pushed book (with its arrival time) in rt_shadow, not the trading cache."""
    def sink(b) -> None:
        store.execute("INSERT INTO rt_shadow(ts,exchange_id,market_id,as_of_seq,as_of_at,bids,asks) VALUES(?,?,?,?,?,?,?)",
                      (time.time(), b.exchange_id, b.market_id, b.as_of_seq, b.as_of_at,
                       json.dumps([[lv.price, lv.quantity] for lv in b.bids]),
                       json.dumps([[lv.price, lv.quantity] for lv in b.asks])))
    return sink


TAPE_DDL = """
CREATE TABLE IF NOT EXISTS t_trades (
    exchange_id TEXT, trade_id TEXT, ts REAL, price REAL, size INTEGER, side TEXT, market_id TEXT,
    PRIMARY KEY (exchange_id, trade_id)
);
CREATE INDEX IF NOT EXISTS ix_trades_ts ON t_trades(exchange_id, ts);
"""


def tape_sink(store):
    """Pushed trades -> t_trades (the same table and ids as tools/maker_replay.py's REST tape). Tolerant
    of field names: the realtime trade carries the REST trade's id and a sequence (API reference)."""
    from .timeutil import parse_iso

    store.conn.executescript(TAPE_DDL)
    seen = {"logged": False}

    def sink(market_id, trades) -> None:
        rows = []
        for t in trades:
            try:
                ex, tid, px = t.get("exchangeId"), t.get("id"), t.get("price")
                size = t.get("size", t.get("quantity"))
                if ex is None or tid is None or px is None or size is None:
                    continue
                at = parse_iso(t.get("createdAt") or t.get("executedAt") or t.get("at") or "")
                rows.append((str(ex), str(tid), at.timestamp() if at else time.time(), float(px), int(abs(float(size))),
                             t.get("side") or t.get("takerSide"), market_id))
            except Exception:  # one odd trade must not stop the feed
                continue
        if rows:
            store.executemany("INSERT OR IGNORE INTO t_trades(exchange_id,trade_id,ts,price,size,side,market_id) "
                              "VALUES(?,?,?,?,?,?,?)", rows)
        if trades and not seen["logged"]:
            seen["logged"] = True  # one raw sample, to check the field names against the REST tape
            store.log("INFO", "realtime trade sample", trade=trades[0], stored=len(rows))
    return sink


def cmd_realtime(args) -> None:
    """Optional websocket book feed -> shared cache (see sigcup/tournament/realtime.py)."""
    import asyncio
    import collections

    from .marketdata import MarketData
    from .tournament.realtime import BookFeed, RealtimeClient

    cfg = _cfg(args)
    _need_key(cfg)
    app = _app(cfg, "realtime")
    client = app.tournament()
    md = MarketData(app.store, client)
    markets = [m for m in md.refresh_markets(cfg.observe.market_refresh_s) if m.status == "open"]
    pending: collections.OrderedDict[str, None] = collections.OrderedDict()
    sink = shadow_sink(app.store) if args.shadow else (lambda b: md.record_depth([b], source="rt"))
    feed = BookFeed(sink, lambda mid: pending.setdefault(mid, None), gap_wait_s=cfg.observe.rt_gap_wait_s)
    # 10-01 15:50: every market_batch also carries trades[] (same ids as GET /exchanges/{id}/trades): keep
    # them in t_trades, the continuous tape behind the sweep scores and the sweepers' cash estimate.
    trade_sink = tape_sink(app.store)
    _handle = feed.handle

    def handle(topic, batch):
        _handle(topic, batch)
        if batch.get("trades"):
            st = feed.topics.get(topic)
            trade_sink(st.market_id if st else None, batch["trades"])

    feed.handle = handle  # type: ignore[method-assign]
    rt = RealtimeClient(client.realtime_token, client.tournament_id or cfg.tournament.tournament_id,
                        [m.market_id for m in markets], feed, tournament_channel=cfg.observe.rt_tournament_channel,
                        ex_to_market={str(m.exchange_id): str(m.market_id) for m in markets if m.exchange_id})

    async def resync_worker():
        while True:
            if pending:
                mid, _ = pending.popitem(last=False)
                try:
                    await asyncio.to_thread(md.fetch_depth, mid, cfg.observe.depth)  # rate-limited (realtime share)
                except Exception as e:
                    log.warning("resync %s failed: %s", mid, e)
            else:
                await asyncio.sleep(1.0)

    from .engine import BlackoutExit, check_blackout

    started = time.time()

    async def health():
        while True:
            if check_blackout(cfg)[0]:
                app.store.log("WARN", "laptop blackout window: realtime exiting")
                raise BlackoutExit("laptop blackout window: exiting")
            s = feed.stats
            # quiet: no market batch for 10 min, counted from the start when none came at all (10-02 11:16 restart:
            # 237 joined, 0 batches, and the heartbeat said "ok")
            app.store.heartbeat("ok" if time.time() - (s.last_message_ts or started) < 600 else "quiet", {
                "batches": s.batches, "books": s.books_applied, "gaps": s.gaps, "resync_queue": len(pending),
                "mode": s.mode, "fallbacks": s.fallbacks, "joined": sum(1 for t in feed.topics.values() if t.joined),
                "gap_wait_s": feed.gap_wait_s, "gap_waits": s.gap_waits, "gap_filled": s.gap_filled, "resyncs": s.resyncs,
                "reconnects": s.reconnects, "joined": sum(1 for t in feed.topics.values() if t.joined),
                "topics": len(feed.topics), "join_failures": s.join_failures, "rejoins": s.rejoins,
                "token_refreshes": s.token_refreshes, "unknown_events": dict(s.unknown_events),
                "rx_age_s": round(time.time() - s.last_rx_ts, 1) if s.last_rx_ts else None,
                "batch_age_s": round(time.time() - s.last_message_ts, 1) if s.last_message_ts else None,
                "last_error": s.errors[-1] if s.errors else None}, process="realtime")
            await asyncio.sleep(10)

    async def main():
        await asyncio.gather(rt.run(), resync_worker(), health())

    print(f"realtime: subscribing to {len(markets)} market channels "
          f"({'SHADOW: books -> rt_shadow only' if args.shadow else 'books -> shared cache'}). Ctrl-C to stop.")
    asyncio.run(main())


def cmd_tui(args) -> None:
    from .operator.tui import Console

    cfg = _cfg(args)
    app = _app(cfg, "tui")
    key = cfg.tournament.resolved_api_key()
    read = app.tournament() if key else None
    write = app.tournament(allow_writes=True) if (key and cfg.trading.live) else None
    Console(cfg, app.store, read_client=read, write_client=write).run()


def cmd_status(args) -> None:
    from .operator.status import status_text

    cfg = _cfg(args)
    print(status_text(cfg, _app(cfg, "tools").store))


def cmd_report(args) -> None:
    from .operator.report import report_text

    cfg = _cfg(args)
    print(report_text(cfg, _app(cfg, "tools").store, hours=args.hours))


def cmd_digest(args) -> None:
    """The 2-hourly live report; with --save DIR also written to DIR/digest_<time>.txt and DIR/latest.txt."""
    from .operator.report import digest_text

    cfg = _cfg(args)
    app = _app(cfg, "tools")
    txt = digest_text(cfg, app.store, app.tournament(), hours=args.hours)
    try:  # 10-02 three-hour orders step 2: the scoreboard on top
        from . import night_report as _nr  # 10-03 night decision item 3: the cheap side, the Kalshi line, bank gains
        from . import scoreboard

        try:
            ml = [_nr.morning_line(app.store.conn)]
        except Exception as e:  # noqa: BLE001 - one line must not lose the scoreboard
            ml = [f"Cheap-side stock / Kalshi worst case / bank gains: n/a ({type(e).__name__})"]
        txt = "\n".join(["SCOREBOARD"] + scoreboard.lines(scoreboard.compute(app.store.conn)) + ml + [""]) + "\n" + txt
    except Exception as e:  # noqa: BLE001 - the digest goes out anyway
        txt = f"SCOREBOARD: n/a ({type(e).__name__}: {e})\n\n" + txt
    try:  # 10-03 morning item 8: P&L by play (6 h and 24 h), right after the scoreboard; afternoon item 4 after it
        from . import afternoon_report, evening_report, night_report, pnl_play

        head, _, rest = txt.partition("\n\n")
        txt = (head + "\n\n" + "\n".join(pnl_play.lines(app.store.conn)) + "\n\n"
               + "\n".join(night_report.sections(app.store.conn)) + "\n\n"  # 10-03 night items 7 and 9
               + "\n".join(evening_report.sections(app.store.conn)) + "\n\n"  # 10-03 evening item 7
               + "\n".join(afternoon_report.sections(app.store.conn)) + "\n\n" + rest)
    except Exception as e:  # noqa: BLE001 - the digest goes out anyway
        txt = txt.replace("\n\n", f"\n\nP&L BY PLAY: n/a ({type(e).__name__}: {e})\n\n", 1)
    try:  # post-report orders item 5 a-e, one book 4g (10-02 pm): the fast book's sections, after the scoreboard
        from . import fastbook_report

        head, _, rest = txt.partition("\n\n")
        txt = head + "\n\n" + "\n".join(fastbook_report.sections(app.store.conn, cfg=cfg)) + "\n\n" + rest
    except Exception as e:  # noqa: BLE001
        txt += f"\n\nFAST BOOK: n/a ({type(e).__name__}: {e})"
    print(txt)
    if args.save:
        d = Path(args.save)
        d.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M")
        (d / f"digest_{stamp}.txt").write_text(txt + "\n", encoding="utf-8")
        (d / "latest.txt").write_text(txt + "\n", encoding="utf-8")


def cmd_stop(args) -> None:
    from .risk import RiskManager

    cfg = _cfg(args)
    p = RiskManager(cfg).stop_path()
    p.write_text(f"stopped {time.ctime()} {args.reason or ''}\n", encoding="utf-8")
    print(f"created {p}: engine halts within one loop; TUI refuses orders")
    # Also cancel every resting order right now (a cancel-only client works with LIVE=false too), so a
    # STOP works even when no live engine is running, e.g. after a manual trade.
    if cfg.tournament.resolved_api_key():
        try:
            # operator share ("tui", 6 writes/min), few retries: a kill switch must not crawl
            n = _app(cfg, "tui").tournament(allow_cancels=True).cancel_all(attempts=2, retries=1)
            print(f"cancel-all (tournament-wide): {n} order(s) cancelled")
        except Exception as e:  # noqa: BLE001
            print(f"!! cancel-all FAILED ({e}); a live engine retries it every loop; or run `sigcup cancel --all`")


def cmd_cancel(args) -> None:
    """Cancel our resting orders (one market, or all). Works with LIVE=false: cancels only."""
    cfg = _cfg(args)
    _need_key(cfg)
    if not args.all and not args.market:
        sys.exit("say which: --market <market id> or --all")
    c = _app(cfg, "tui").tournament(allow_cancels=True)  # the operator's write share
    n = c.cancel_all(market_id=args.market, attempts=2, retries=1) if args.market else c.cancel_all(attempts=2, retries=1)
    print(f"cancelled {n} order(s)" + (f" in market {args.market}" if args.market else " (tournament-wide)"))


def cmd_resume(args) -> None:
    from .risk import RiskManager

    cfg = _cfg(args)
    app = _app(cfg, "tools")
    r = RiskManager(cfg, app.store)
    if r.stop_path().exists():
        r.stop_path().unlink()
        print(f"removed {r.stop_path()}")
    r.resume_today()
    print("cleared today's daily-loss pause (if any)")


def cmd_paper_demo(args) -> None:
    import tempfile

    from .db import Store
    from .demo import build_world
    from .engine import Engine
    from .executor import PaperExecutor
    from .tournament.client import TournamentClient

    tmp = Path(tempfile.mkdtemp(prefix="sigcup-demo-"))
    cfg = Config()
    cfg.general.db_path = str(tmp / "demo.db")
    cfg.general.host_role = "vps"
    cfg.fv.mapping_file = str(tmp / "mapping.csv")
    cfg.fv.overrides_file = str(tmp / "none.csv")
    cfg.risk.stop_file = str(tmp / "STOP")

    class Clock:
        t = time.time()

        def __call__(self):
            return self.t

    import random

    from .operator.report import report_text

    clock = Clock()
    store = Store.open(cfg.general.db_path, process="demo")
    sim, _ = build_world(store, tmp / "mapping.csv", clock=clock, books=args.books)
    client = TournamentClient(cfg.tournament, transport=sim.transport(), api_key="demo", sleep=lambda s: None)
    eng = Engine(cfg, store, client, PaperExecutor(cfg, store, clock=clock), clock=clock, depth_reads_per_loop=12)
    rng = random.Random(1)
    exchanges = sorted(sim.by_exchange)
    for i in range(args.loops):
        rep = eng.step()
        clock.t += cfg.trading.loop_interval_s
        # simulated students: small market orders on random markets (they hit SIG's quotes in the sim;
        # paper quotes inside SIG's would have been hit first -> trade-tape paper fills)
        for _ in range(args.flow):
            sim.submit_other(rng.choice(exchanges), rng.random() < 0.5, None, rng.randint(10, 150))
        print(f"loop {i:>2}: bankroll {rep['bankroll']:>11,.2f}  intents {rep['intents']:>3} {rep['by_kind']}")
    print(f"\nsimulator received {sum(1 for c in sim.calls if c[0] != 'GET')} order writes (paper mode => 0)")
    print(f"demo database: {cfg.general.db_path}\n")
    store.execute("UPDATE intents SET ts=?", (time.time(),))
    store.execute("UPDATE paper_fills SET ts=?", (time.time(),))
    print(report_text(cfg, store, hours=1))


def cmd_record(args) -> None:
    import httpx

    from .tournament.client import TournamentClient
    from .tournament.replay import RecordingTransport

    cfg = _cfg(args)
    _need_key(cfg)
    out = Path(args.out)
    tr = RecordingTransport(httpx.HTTPTransport(), out)
    app = _app(cfg, "tools")
    c = TournamentClient(cfg.tournament, process="tools", limiter=app.limiter, raw=app.raw, transport=tr)
    c.account()
    c.tournament()
    ms = c.list_markets()
    c.bulk_prices([m.exchange_id for m in ms])
    for m in ms[:3]:
        c.market_orderbook(m.market_id)
    c.open_orders()
    c.leaderboard()
    try:
        c.positions()
    except Exception as e:
        print("positions:", e)
    print(f"recorded {len(tr.entries)} responses to {out} (contains your username/balances; do not publish)")


def cmd_prune(args) -> None:
    cfg = _cfg(args)
    app = _app(cfg, "tools")
    n = app.raw.prune(cfg.general.raw_retention_days)
    print(f"pruned {n} raw rows older than {cfg.general.raw_retention_days} days")


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="sigcup", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", default=None, help="config file (default: ./config.toml or $SIGCUP_CONFIG)")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", default=argparse.SUPPRESS, help="config file (also accepted before the command)")
    sub = p.add_subparsers(dest="cmd", required=True)
    _add = sub.add_parser

    def add_parser(name, **kw):
        return _add(name, parents=[common], **kw)

    sub.add_parser = add_parser  # type: ignore[method-assign]
    sub.add_parser("init").set_defaults(fn=cmd_init)
    sub.add_parser("check").set_defaults(fn=cmd_check)
    sub.add_parser("selftest").set_defaults(fn=cmd_selftest)
    cn = sub.add_parser("canary")
    cn.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    cn.set_defaults(fn=cmd_canary)
    sub.add_parser("tournaments").set_defaults(fn=cmd_tournaments)
    k = sub.add_parser("kalshi")
    ks = k.add_subparsers(dest="kalshi_cmd", required=True)
    kd = ks.add_parser("discover", parents=[common])
    kd.add_argument("--export", default=None, help="also write the events JSON here")
    kq = ks.add_parser("search", parents=[common], help="find Kalshi tickers by words (local DB, no API calls)")
    kq.add_argument("words", nargs="+")
    kp = ks.add_parser("poll", parents=[common])
    kp.add_argument("--once", action="store_true")
    kp.add_argument("--election-night", action="store_true")
    kp.add_argument("--interval", type=float, default=None, help="override seconds between polls")
    k.set_defaults(fn=cmd_kalshi)
    m = sub.add_parser("map")
    m.add_argument("--markets", choices=["auto", "api", "public", "fixture"], default="auto")
    m.add_argument("--kalshi", choices=["auto", "db", "discover", "fixture"], default="auto")
    m.add_argument("--force", action="store_true", help="overwrite hand edits with the auto result")
    m.add_argument("--out", default=None)
    m.set_defaults(fn=cmd_map)
    f = sub.add_parser("fv")
    f.add_argument("--all", action="store_true")
    f.add_argument("--sort", choices=["gap", "race"], default="gap")
    f.set_defaults(fn=cmd_fv)
    o = sub.add_parser("observe")
    o.add_argument("--now", action="store_true", help="ignore observe.start_at and start immediately")
    o.add_argument("--cycles", type=int, default=None)
    o.set_defaults(fn=cmd_observe)
    r = sub.add_parser("run")
    r.add_argument("--paper", action="store_true", help="force paper mode (the default unless --live)")
    r.add_argument("--live", action="store_true", help="trade live; also needs trading.live = true in config.toml")
    r.add_argument("--once", action="store_true")
    r.add_argument("--loops", type=int, default=None)
    r.add_argument("--election-night", action="store_true")
    r.set_defaults(fn=cmd_run)
    sn = sub.add_parser("sniper", help="realtime taker: takes mispriced pushed books within ~1 s (paper unless --live)")
    sn.add_argument("--live", action="store_true",
                    help="send takes; also needs trading.live, [sniper] live and [taker] engine_enabled = false")
    sn.add_argument("--election-night", action="store_true",
                    help="election-night mode (the sniper is off that night unless [sniper] election_night = true)")
    sn.set_defaults(fn=cmd_sniper)
    rtp = sub.add_parser("realtime")
    rtp.add_argument("--shadow", action="store_true",
                     help="validation: write books to table rt_shadow only (the engine never sees them)")
    rtp.set_defaults(fn=cmd_realtime)
    t = sub.add_parser("tui")
    t.add_argument("--election-night", action="store_true")
    t.set_defaults(fn=cmd_tui)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    rp = sub.add_parser("report")
    rp.add_argument("--hours", type=float, default=24.0)
    rp.set_defaults(fn=cmd_report)
    dg = sub.add_parser("digest", help="live report: multiplier, fills by ladder level, rejects, 429s")
    dg.add_argument("--hours", type=float, default=2.0)
    dg.add_argument("--save", default="", help="also write DIR/digest_<time>.txt and DIR/latest.txt")
    dg.set_defaults(fn=cmd_digest)
    s = sub.add_parser("stop")
    s.add_argument("--reason", default="")
    s.set_defaults(fn=cmd_stop)
    cx = sub.add_parser("cancel", help="cancel our resting orders (works with LIVE=false)")
    cx.add_argument("--market", default=None, help="market id (see `sigcup fv`)")
    cx.add_argument("--all", action="store_true", help="every market")
    cx.set_defaults(fn=cmd_cancel)
    sub.add_parser("resume").set_defaults(fn=cmd_resume)
    d = sub.add_parser("paper-demo")
    d.add_argument("--loops", type=int, default=10)
    d.add_argument("--books", choices=["snapshot", "synthetic"], default="snapshot",
                   help="snapshot = real pre-open SIG books captured 2026-10-01 + a few student mistakes")
    d.add_argument("--flow", type=int, default=20, help="simulated student market orders per loop")
    d.set_defaults(fn=cmd_paper_demo)
    rf = sub.add_parser("record-fixtures")
    rf.add_argument("--out", default="tests/fixtures/live/recorded.json")
    rf.set_defaults(fn=cmd_record)
    sub.add_parser("prune-raw").set_defaults(fn=cmd_prune)
    args = p.parse_args(argv)
    try:
        args.fn(args)
    except ConfigError as e:
        sys.exit(f"config error: {e}")
    except KeyboardInterrupt:
        print("\ninterrupted")


if __name__ == "__main__":
    main()
