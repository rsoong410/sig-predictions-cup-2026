"""Configuration: one TOML file (config.toml, gitignored) mapped onto typed dataclasses.

Every tunable lives here with its default. Secrets (API keys) can come from the
file, a key file, or environment variables so that config.toml itself can stay
secret-free on a VPS.
"""

from __future__ import annotations

import dataclasses
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.toml"

# Hard ceiling from the brief: never more than 1 Kalshi request per second, in any mode.
KALSHI_MAX_RPS = 1.0


class ConfigError(ValueError):
    pass


@dataclass
class GeneralCfg:
    host_role: str = "laptop"  # "laptop" enforces [schedule].blackout; "vps" ignores it
    db_path: str = "data/sigcup.db"
    raw_db_path: str = "data/raw.db"
    raw_retention_days: int = 14
    # 10-08 08:3x orders A46: PRAGMA secure_delete=OFF on the connections each process opens (App.build: sigcup.db, its
    # rate limiter's connection and raw.db) - a deleted row's pages go to the free list without being zeroed (the
    # server's sqlite 3.45.1 zeroes them by default: A30's DROP of rt_shadow zeroed 1.4 GB in one write transaction).
    # Each process takes it at its next start. False = the library's default
    db_secure_delete_off: bool = False
    display_tz: str = "America/Chicago"
    log_level: str = "INFO"


@dataclass
class ScheduleCfg:
    # [start, end] ISO-8601 pairs with offsets. Processes refuse to run inside them on the laptop.
    blackout: list[list[str]] = field(
        default_factory=lambda: [["2026-10-02T02:10:00-05:00", "2026-10-02T10:00:00-05:00"]]
    )


@dataclass
class TournamentRateCfg:
    # Server: 100 reads + 30 writes per minute per key. These per-process shares must sum below it.
    # The sniper's write share counts only once [sniper] live = true (a paper sniper sends no orders); the
    # engine's share then drops from 20 to 14 (engine 14 + tui 6 + sniper 6 = 26, under the key-wide 27).
    reads_per_min: dict[str, float] = field(
        default_factory=lambda: {"observe": 30, "engine": 35, "tui": 7, "tools": 10, "realtime": 8, "sniper": 6}
    )
    writes_per_min: dict[str, float] = field(default_factory=lambda: {"engine": 20, "tui": 6, "sniper": 6})
    global_reads_per_min: float = 90.0
    global_writes_per_min: float = 27.0
    burst: float = 2.0
    # 10-02 add-on item 4e: after any 429, every process's reads are held to this per minute for backoff_s (0 = off)
    backoff_reads_per_min: float = 0.0
    backoff_s: float = 600.0
    # 10-03 early orders item 9: after any 429, writes held to this per minute (key-wide) for backoff_s too. 0 = off
    backoff_writes_per_min: float = 0.0


@dataclass
class TournamentCfg:
    base_url: str = "https://sig.thesuper.market/api/v1"
    api_key: str = ""
    api_key_file: str = ""
    tournament_slug: str = "midterm-elections"
    tournament_id: str = "00000000-0000-0000-0000-000000000000"  # placeholder: set it in config.toml (`python -m sigcup tournaments`)
    public_base_url: str = "https://sig.thesuper.market"
    timeout_s: float = 15.0
    max_retries: int = 4
    ratelimit: TournamentRateCfg = field(default_factory=TournamentRateCfg)

    def resolved_api_key(self) -> str:
        env = os.environ.get("SIGCUP_API_KEY", "").strip()
        if env:
            return env
        if self.api_key_file:
            p = Path(self.api_key_file).expanduser()
            if not p.is_absolute():
                p = PROJECT_ROOT / p
            if p.exists():
                return p.read_text(encoding="utf-8").strip()
        return self.api_key.strip()


@dataclass
class KalshiCfg:
    base_url: str = "https://api.elections.kalshi.com/trade-api/v2"
    key_id: str = ""  # optional; public market data needs no authentication
    private_key_path: str = ""  # optional RSA key for the read-only key; used only to sign GETs
    requests_per_second: float = 1.0
    poll_interval_s: float = 60.0
    election_night_poll_interval_s: float = 5.0
    batch_size: int = 100
    timeout_s: float = 15.0
    discovery_max_pages: int = 120


@dataclass
class TradingCfg:
    live: bool = False  # MASTER SWITCH. false = paper: compute and log every decision, place nothing.
    mode: str = "normal"  # "normal" | "election_night"
    loop_interval_s: float = 10.0
    positions_refresh_s: float = 30.0
    orders_refresh_s: float = 30.0
    # GET /orders is served from a reporting projection that may trail the matching engine: an order
    # the API confirmed open but that is missing from a read this soon after placement still counts.
    fresh_order_grace_s: float = 30.0
    starting_bankroll: float = 100_000.0
    manual_order_ttl_s: float = 120.0  # TUI tickets expire if not filled (no forgotten resting orders)
    max_batch_orders: int = 50  # orders per POST /orders/batch (API max 50); small when the engine is slow
    # 10-02 add-on 4 item 4, packed batches: after every batch of 2+ orders our records are reconciled with
    # GET /orders?status=open; any mismatch -> single orders from then on (kv batch_state) and an alert;
    # batch_orders_after_clean per batch once batch_clean_needed batches were clean; batch_timeout_s per call
    batch_reconcile: bool = False
    batch_orders_after_clean: int = 0
    batch_clean_needed: int = 50
    batch_timeout_s: float = 0.0
    # 10-04 evening decisions item 7. batch_by_role: the loop's quotes go in two batches - the exits (closing orders)
    # first, then the entries - each role in batches of at most batch_role_max orders (the platform works a batch's
    # orders one by one, about 2 s each when busy: 25 orders take about 50 s). Cancels stay single writes: the API has
    # no batch cancel, only a cancel-all by exchange or market. The loop interval is trading.loop_interval_s
    batch_by_role: bool = False
    batch_role_max: int = 25
    # 10-05 evening orders B5: after a mismatch the writer sends single orders; this many seconds after that fallback it
    # returns to batches on its own (each return logged; a new mismatch sends it back to single orders). 0 = it stays in
    # single orders until someone looks (as before)
    batch_single_return_s: float = 0.0
    # 10-07 08:5x orders A35 (A9's profile; B's 10-06 21:15 reading: GET positions 21.4 s and open orders 6.7 s against
    # 1-2 s, loops of 5-9 minutes): the lighter read loop while the platform's API is slow. light_reads_on: the engine
    # reads the median time of the API's last reads (up to 24 within 10 minutes) at the start of each loop; at
    # light_reads_slow_s or more the loop reads less until that median falls under light_reads_fast_s:
    # - positions and the balance every light_positions_s instead of positions_refresh_s - but at once, as now, when a fill
    #   is suspected (an order of ours shrank or vanished, or a placement's outcome is unknown);
    # - the edge check's fills read every light_edge_check_s instead of risk.edge_check_s;
    # - the batch reconcile once a loop, after the loop's last batch, instead of after every batch (a mismatch sends the
    #   writer to single orders from the next loop either way);
    # - no fills top-up for the exit re-size (A33, risk.exit_fill_net_book_s): fill_edges as the edge check booked it.
    # Open orders, the tops and every write stay as they are. Each change of mode is logged; heartbeat light_reads.
    # False = off
    light_reads_on: bool = False
    light_reads_slow_s: float = 5.0
    light_reads_fast_s: float = 2.0
    light_positions_s: float = 120.0
    light_edge_check_s: float = 180.0


@dataclass
class FvCfg:
    mapping_file: str = "data/mapping.csv"
    overrides_file: str = "data/fv_overrides.csv"
    min_mapping_confidence: float = 0.7
    low_conf_spread_pts: float = 10.0  # Kalshi spread above this -> low confidence
    stale_after_s: float = 600.0  # Kalshi quote older than this -> no quoting, wider take threshold


@dataclass
class MakerCfg:
    enabled: bool = True
    s_pts: float = 3.0
    spread_widen_mult: float = 1.0  # add this x Kalshi half-spread to s
    low_conf_widen_pts: float = 2.0
    skew_max_pts: float = 2.0  # inventory skew at a full per-market cap
    requote_fv_move_pts: float = 1.0
    touch_aware: bool = True  # quote one tick inside the competing touch when that is further from FV
    near_touch_ticks: int = 2  # re-quote when we are more than this many ticks off the intended price
    quote_ttl_s: float = 900.0  # expirationDate on every resting quote (dead-man's switch)
    sig_tight_spread_pts: float = 3.0  # "tight" two-sided market
    sig_min_size: float = 500.0  # "large" size on both sides -> treat as SIG, do not make
    min_edge_pts: float = 1.0  # never rest a quote with less than this edge vs FV
    min_quote_notional: float = 25.0  # drop quotes worth less than this (SUSQies at risk)
    max_total_pct: float = 50.0  # all resting quotes together <= this % of bankroll (room left for takes)
    # Ladder (10-01): small quotes deeper in the book, beyond the maker's own (3.5 effective) level,
    # for the sweeps that walk whole books. Level o sits at s_eff + (o - 3.5) pts from FV.
    ladder_enabled: bool = False
    ladder_live: bool = False  # the ladder runs in PAPER only unless this is ALSO true
    ladder_offsets_pts: list = field(default_factory=lambda: [6.0, 10.0, 15.0, 25.0])
    ladder_level_risk: float = 30.0  # SUSQies at risk per level and side (>= min_quote_notional)
    ladder_level_qty: int = 0  # > 0: shares per level and side instead (still capped by risk.size)
    single_level: bool = True  # the maker's own quote at s_eff; false = only the ladder quotes
    ladder_budget_pct: float = 20.0  # the ladder's share of the max_total_pct quote budget (reserved for it)
    ladder_requote_frac: float = 0.2  # re-price a level only when off by more than this x its offset


@dataclass
class CatcherCfg:
    """10-01 pm strategy C(i): far-out resting quotes that only sweeps and fat fingers reach."""
    enabled: bool = False
    live: bool = False  # runs in PAPER only unless this is also true
    # 10-01 15:05 (your decision): the every-market ladder is thinner, two levels a side
    bid_levels: list = field(default_factory=lambda: [0.01, 0.10])
    ask_levels: list = field(default_factory=lambda: [0.99, 0.90])
    inner_edge_pts: float = 20.0  # levels inside the outermost one need more than this edge at FV
    # Levels >= far_edge_pts from FV are capped by CASH AT RISK per race (race_cash_cap_pct of bankroll);
    # closer ones by value at FV (race_cap_pct). Both include what the race holds from catches.
    far_edge_pts: float = 20.0
    race_cash_cap_pct: float = 15.0
    # 10-01 15:50: races where a market's FV is >= certain_fv or <= 1 - certain_fv carry this cash cap instead
    race_cash_cap_certain_pct: float = 30.0
    certain_fv: float = 0.95
    race_cap_pct: float = 10.0  # per race, value at FV of what the near levels could buy, incl. positions
    generic_notional: float = 10_000.0  # ladder levels: sized to a sweep spending this much at our price
    max_level_qty: int = 250_000  # shares in one catcher order (your example: ~190k at 0.08)
    # 10-09 22:0x item 4 (A70 at 1.5x): {exchange: shares} - that market's cheap-side (dump-size) bid's order cap in place of
    # max_level_qty; every other order as before. Empty = off
    max_level_qty_by: dict = field(default_factory=dict)
    # Wall stepping (hot markets): one tick inside the innermost wall of others' orders far from FV
    wall_exchanges: list = field(default_factory=list)
    wall_min_qty: float = 10_000.0  # a "wall": a price level with at least this many shares (ex our own)
    wall_floor_pts: float = 5.0  # 10-01 15:50: in wall markets our level goes no closer to FV than this
    # 10-01 17:2x (your rule 3) / 17:50 (A4): the catchers' resting cash at risk <= free cash, keeping
    # sniper_reserve_pct OF FREE CASH for the sniper (the platform closes orders it cannot fund anyway)
    cap_resting_to_free_cash: bool = True
    # 10-01 17:50 (B6): two-way flow. A wall market whose minor direction has fewer than one_way_rate
    # sweeps (>= flow_min_shares) an hour over flow_hours parks its catches: its race gets
    # one_way_cash_cap_pct; wall cash goes to the markets with the most two-way flow first.
    flow_hours: float = 3.0
    flow_min_shares: float = 1000.0
    one_way_rate: float = 0.5
    one_way_cash_cap_pct: float = 10.0
    # evening restatement B5: any market whose minor direction has >= two_way_cap_rate sweeps an hour also gets
    # wall stepping (added to wall_exchanges for the engine's run, refreshed with the flow)
    # 10-01 21:2x strategist decision 4: markets always in the funded wall set and funded FIRST, as a ladder:
    # {exchange: {side, min_price, cap_pct, levels, deep_share, sweeps, min_sweep_shares}} - `levels` orders from
    # min_price to the furthest price the last `sweeps` sweeps that way reached (>= min_sweep_shares each),
    # deep_share of the cash in the deeper half, within cap_pct of bankroll (cash at risk, its position included)
    always_fund: dict = field(default_factory=dict)
    # 10-01 overnight orders A2b/c: bid walls where the repeated-size seller dumps ({size, tol, named, min_count,
    # hours, lookback_h, cap_pct, max_bid}): `named` markets always (b), others with >= min_count such sweeps in
    # `hours` (c); one bid at the deepest price at least half of its sweeps there reached, >= the wall floor under
    # FV, inside 0.10 - max_bid; cap_pct of bankroll each (its own position included)
    seller_follow: dict = field(default_factory=dict)
    # 10-02 four-day orders item 2: walls rest where the daily fit (tools/wall_fit.py, 07:05 CT, last 24 h) puts
    # them: the distance maximizing edge per share x fill probability, never < wall_floor_pts; thin tape -> the
    # floor. "" = the old rule (one tick inside the front wall)
    wall_fit_file: str = ""
    wall_price_min: float = 0.10  # walls only inside our price limits (B10)
    wall_price_max: float = 0.90
    # item 3: after A2a-d, two-way markets first (sweeps of >= sweep_min_shares both ways within two_way_hours),
    # then by expected edge per unit of cash per hour (the fit); item 1: the release runs only while a wall in a
    # market swept within swept_hours is unfunded
    sweep_min_shares: float = 20_000.0
    two_way_hours: float = 6.0
    swept_hours: float = 2.0
    # item 4: near-certain fades: FV <= fade_fv_lo or >= fade_fv_hi where a sweep reached fade_min_pts+ through FV
    # in the fit's 24 h: one order >= fade_min_pts from FV inside the price limits; caps per market and for the
    # class (% of bankroll, positions included); outside the per-race cap
    fade_fv_lo: float = 0.0  # 0 = off
    fade_fv_hi: float = 1.0
    fade_min_pts: float = 12.0
    fade_cap_pct: float = 10.0
    fade_class_cap_pct: float = 40.0
    # 10-02 four-day orders 6b: cheap-side inventory - where one side has FV <= cheap_fv and a sweep pushed it
    # cheap_min_reach_pts+ above FV in the fit's 24 h: bids for that side at FV + cheap_top_pts or lower,
    # cheap_levels levels, the largest size at the lowest prices; cost <= cheap_market_pct per market and
    # cheap_total_pct in all (% of bankroll, holdings included); funded first (6d). 0 = off
    cheap_fv: float = 0.0
    cheap_min_reach_pts: float = 10.0
    cheap_top_pts: float = 1.0
    cheap_levels: int = 3
    cheap_market_pct: float = 1.0
    cheap_total_pct: float = 5.0
    # 10-02 orders after R1-R4, item 3 (replaces the 6b bids when cheap_flow): in a cheap-side market swept both
    # ways (sweeps of >= sweep_min_shares) within cheap_hours, ONE order for the cheap side where its dumps
    # typically reach (YES: a bid; NO: a YES offer where the YES buy sweeps reach) and its stock offered where its
    # buy sweeps typically reach - the median reach of those sweeps past the FV of the time, re-anchored to the FV
    # now, no FV condition - only when the two are >= cheap_min_spread apart; stock never sold under cost +
    # cheap_min_lock. Open stock at cost <= cheap_total_pct of bankroll and cheap_market_pct per market, the *_hi
    # caps once closed cheap-side round trips realized cheap_raise_realized; no new bids while lots older than
    # cheap_old_h hold more than cheap_old_frac of the total cap. Not in the edge breaker or the release budget
    cheap_flow: bool = False
    cheap_hours: float = 24.0
    cheap_min_spread: float = 0.03
    cheap_min_lock: float = 0.03
    # the automatic raise to 20% / 5% was removed by the 10-02 add-on item 3: these three are ignored (kept so an
    # old config still loads). The total cap is SIGCUP_CHEAP_CAP_PCT in /etc/sigcup/env (tools/env_sync.py ->
    # kv 'env:SIGCUP_CHEAP_CAP_PCT', read each loop), cheap_total_pct when it is not set
    cheap_total_pct_hi: float = 0.0
    cheap_market_pct_hi: float = 0.0
    cheap_raise_realized: float = 0.0
    cheap_old_h: float = 12.0
    cheap_old_frac: float = 0.5
    # 10-02 add-on 4 item 1 (full size): the opening level is the price that maximizes (share of the sweeps on
    # that side reaching it) x (the stock's exit level - it), the exit where the other side's sweeps typically
    # reach (median), >= cheap_min_spread apart ('ev'; 'median' = the item 3 rule). Resting bids
    # cheap_bid_market_pct of bankroll per market (never past the held cap per market), the markets with the
    # most two-way sweeps first, cheap_bid_total_pct in all; the held stock at cost is capped by the total cap
    # (SIGCUP_CHEAP_CAP_PCT) and cheap_market_pct; once it reaches cheap_trim_frac of the total cap, the bids
    # with the least expected value go first until the rest fits under the cap. 0 = the item 3 sizing
    cheap_bid_rule: str = "median"
    cheap_bid_market_pct: float = 0.0
    cheap_bid_total_pct: float = 40.0
    cheap_trim_frac: float = 0.8333
    # 10-02 add-on 4 item 2: per-race cash cap two_way_cash_cap_pct in any race where a market had more than
    # two_way_cap_rate sweeps (>= flow_min_shares) an hour EACH way over the last race_cap_flow_hours of tape (as
    # of its last good coverage, item 9), race_cash_cap_pct elsewhere (no other variant). 0 = the B6 rules
    race_cap_flow_hours: float = 0.0
    # 10-02 add-on 4 item 3: more than funding_fail_max_per_hour funding rejections in an hour drop the resting
    # multiple to resting_cash_fallback first, and to 1x if they go on (0 = straight to 1x)
    resting_cash_fallback: float = 0.0
    # 10-02 add-on 4 item 4, coverage first: every market on the swept lists (swept within swept_hours, both ways
    # within two_way_hours or cheap_hours) gets walls - on the sides its wall fit has - funded right after the
    # named strategies and before more depth anywhere
    coverage_first: bool = False
    # 10-02 before-leaving orders item 2 (cheap_bid_rule 'exit12'): per market the bid and ask maximizing
    # P(the bid fills) x [p x (ask - bid) - (1 - p) x (bid - FV)] (the NO side mirrored), p = the share of past
    # dumps followed within cheap_exit_hours by a buy sweep reaching the ask one tick through (depth ahead); only
    # where the bracket is positive. cheap_keep_exits: a held stock's resting exit stays while it is still valid
    cheap_exit_hours: float = 12.0
    cheap_keep_exits: bool = False
    # item 3: the held cap grows with proof - cheap_cap_base_pct plus cheap_cap_step_pct for every
    # cheap_cap_step_profit of realized cheap-side profit (losses reduce it the same way), between
    # cheap_cap_min_pct and cheap_cap_max_pct; SIGCUP_CHEAP_CAP_PCT stays the ceiling; each step alerted. 0 = off
    cheap_cap_base_pct: float = 0.0
    cheap_cap_step_pct: float = 5.0
    cheap_cap_step_profit: float = 1000.0
    cheap_cap_max_pct: float = 30.0
    cheap_cap_min_pct: float = 5.0
    # 10-02 three-hour orders step 4, flow takes: in the cheap-side markets being bid (exit12 bracket positive),
    # take a resting order at x when p x (ask - x) - (1 - p) x (x - FV) >= flow_take_min_edge a share (p and the
    # ask from the cheap-side fit; NO side mirrored); each take <= flow_take_pct of bankroll, <= flow_take_hour_pct
    # an hour; inside the cheap-side held cap and the per-market cap. 0 = off
    flow_take_min_edge: float = 0.0
    flow_take_pct: float = 1.0
    flow_take_hour_pct: float = 3.0
    # post-report orders item 3 / amendment item 4 (10-02 pm): the proof gate - no new flow takes while the open
    # flow-take stock (lot ledger, at cost) is above flow_take_gate_pct of bankroll, until flow_take_proof_trips
    # profitable round trips have closed (a take whose lots have all closed; positive in total too); then each take
    # <= flow_take_pct_proven and all of them <= flow_take_hour_pct_proven an hour (0 = unchanged). 0 = no gate
    # amendment item 2 (10-02 pm): the brake on results - realized profit of the fast book's round trips (its closes:
    # fill_edges 'unwind:cheap%', locked x shares; old-formula lots' losses left out) over the trailing
    # fast_brake_hours negative -> every fast-book bid sized x fast_brake_factor (alerted); back to full once a later
    # trailing window is positive. 0 = off
    fast_brake_hours: float = 0.0
    fast_brake_factor: float = 0.5
    # 10-03 item 8: the brake fires only below -fast_brake_loss_pct of bankroll (over fast_brake_hours) and lifts after a
    # positive fast_brake_restore_hours. 0 = the 10-02 rule
    fast_brake_loss_pct: float = 0.0
    fast_brake_restore_hours: float = 0.0
    # one book (10-02 pm, replaces item 4 of the post-report orders): round_trip - walls use the round-trip formula in
    # every market swept both ways, at any price level: per side, P(fill) x [p x (exit - entry) + (1 - p) x (FV -
    # entry)] (offers mirrored; Engine.rt_reach), placed only where it is positive and p >= rt_min_p (no wall floor);
    # sized with the cheap side (one set of caps: the bids, the held stock per market and in all); the stock's one close
    # at the bracket's exit (like the cheap side's). slow_book_off - no new wall, ladder, seller or far/near entries
    # (amendment item 3: "no new entries of any kind"); fades stay; existing stock keeps its exits
    round_trip: bool = False
    rt_min_p: float = 0.30
    # 10-03 evening item 2: round trips take no new entries (their stock keeps its exits, the fast exit included); the
    # tuning loop then moves no bid budget (all of it is the cheap side's). False = no round-trip orders
    rt_entries: bool = True
    # 10-03 evening item 3, evidence scales size: in a market with fewer than evidence_min_sweeps sweeps of
    # sweep_min_shares+ buying its cheap contract (YES buy sweeps in a long shot; YES dumps - NO bought - in a near-certain
    # market) over the last evidence_hours of tape, the fast book's stock there is capped at evidence_cap_pct of bankroll
    # at cost: its bids stop adding at that, nothing is sold to get under. 0 = off
    evidence_min_sweeps: int = 0
    evidence_hours: float = 48.0
    evidence_cap_pct: float = 5.0
    # 10-03 night item 4, the entry formula's evidence: sweep_by_ts - the prints at one timestamp in one market are one sweep
    # (one order; its direction from its prices, at one price from the book just before it, else the tick rule) for the
    # entry formula and the evidence count; p_shrink - p = (rebounds + 1) / (cases + 3); evidence_min_cases - fewer
    # independent cases (entry-side sweeps in the formula's window) than this = thin evidence (the 5% cap). 0/false = off
    sweep_by_ts: bool = False
    p_shrink: bool = False
    evidence_min_cases: int = 0
    # 10-03 item 5a: in a market with rebound_min+ independent rebounds over the last evidence_hours of tape (its cheap
    # side's entry sweeps, one timestamp one sweep, each followed within cheap_entry_hours by its own exit-side sweep one
    # tick through the entry formula's exit), the cheap side's bids rest up to rebound_bid_pct of bankroll and its held
    # stock up to rebound_market_pct (the thin-evidence cap still wins). 0 = off. rebound_one_to_one False: every entry
    # sweep followed by any exit sweep through the exit counts (the formula's own count; one exit may confirm several)
    # 10-04 add-on T1: the cheap side's bids funded (and trimmed) by their expected return on cash per hour held (catcher
    # cheap_open: the bracket's profit a share / its cash / the hours, the market's median rebound time) - not per share
    cheap_rank_roch: bool = False
    # 10-04 add-on T5: the NO side's cheap bids (YES offers in near-certain markets) funded before the YES side's, trimmed last
    cheap_no_first: bool = False
    # 10-04 add-on T4: busy windows [["HH:MM", "HH:MM"], ...] CT; from busy_preload_min before each until it ends no new
    # round-trip entries (their bids come off) and a free-cash watch at busy_free_cash_pct of bankroll (alerted under it);
    # inside a window the bank-gains trigger is busy_bank_gain_pct over cost (its normal value outside)
    busy_windows: list = field(default_factory=list)
    busy_preload_min: float = 30.0
    busy_bank_gain_pct: float = 40.0  # (10-04 late afternoon item 1: 0 = the normal bank-gains trigger at all hours)
    busy_free_cash_pct: float = 35.0
    # 10-04 add-on T1, floor bids: YES bids at floor_prices in every market with mid <= floor_mid_lo, NO bids (YES offers at
    # 1 - p) where mid >= floor_mid_hi, each floor_bid_pct of bankroll if filled, no expiry, floor_per_loop new a loop; their
    # stock <= floor_total_pct of bankroll at cost; exits by the cheap-side rules
    floor_on: bool = False
    floor_prices: list = field(default_factory=lambda: [0.005, 0.015])
    floor_bid_pct: float = 0.5
    floor_total_pct: float = 5.0
    floor_mid_lo: float = 0.15
    floor_mid_hi: float = 0.85
    floor_per_loop: int = 4
    # 10-04 morning orders item 4: every floor bid filling at once costs at most floor_all_fill_pct of bankroll - each bid
    # is sized at 90% of an even share of that total over the bids wanted (never over floor_bid_pct); a resting one over
    # its share or under half the size wanted is replaced, floor_resize_per_loop cancels a loop (the largest first; 12 a
    # loop took the engine's write budget and lengthened its loop to 90 s - deploy 148: 2); no new one while the resting
    # ones and it would pass the total. 0 = floor_bid_pct each
    floor_all_fill_pct: float = 0.0
    floor_resize_per_loop: int = 2
    # 10-04 evening decisions item 3. floor_frozen: no new floor bid and no resize; the resting ones stay (no cancel for a
    # market that left its band, a duplicate or a size off its share). Their stock line still cancels them all
    floor_frozen: bool = False
    # 10-06 12:2x orders (deploy 195): floor bids and monster ladders off - no new floor bid or ladder level (the floor bids
    # as frozen; the ladders' closes, their cancel of an order within 0.25 of FV and the tripwire stay while any rests) and
    # their resting orders (floor:*, monster:*; never a ladder close) cancelled off_cancel_per_loop a loop, one order a
    # write, after every other write of the loop (strategies.base.PRIORITY_IDLE); those in a market where the admission rule
    # holds an entry back first, then the largest cash if filled; the count cancelled logged each loop. False = as before
    floor_ladders_off: bool = False
    off_cancel_per_loop: int = 2
    # 10-06 14:2x orders (195 as changed): where every order of ours in a market is a floor bid or a monster level, one
    # per-market cancel-all (one write) in place of single cancels - off_cancel_per_loop counts writes; none in the CT
    # window off_pause_ct ["HH:MM", "HH:MM"] (it may cross midnight; [] = no pause)
    off_cancel_whole: bool = True
    off_pause_ct: list = field(default_factory=list)
    # 10-04 evening decisions item 8: frozen, a floor bid is cancelled only where the platform's admission rule holds an
    # entry back in its market (one a market a loop, the largest first)
    floor_unblock_admission: bool = False
    # 10-04 evening decisions item 2 (prepared; 100 = the rule until now): the highest SIGCUP_CHEAP_CAP_PCT the engine
    # accepts. The cap is a share of the engine's bankroll, which counts stock at Kalshi's price - over 100 lets the
    # cheap side's stock at cost pass that figure. A value past this is ignored (the config's cap applies) and warned
    cheap_cap_env_max: float = 100.0
    # 10-05 orders item 5 (cancel churn): a cheap-side bid or a round-trip order resting within hold_ticks ticks of the
    # level wanted now (the same price under another tag included), its size within hold_size_pct of the size wanted
    # and never more than 10% over a size a cap or the free cash trimmed, stays where it is - no cancel and no new
    # order - until the move is more than hold_ticks ticks or the size is off by hold_size_pct. Not where the order held
    # would close stock worse than FV (cheap_close_guard) or a no-exit sale's hold is in force. The ladder never moves
    # an entry (Engine.touch_ladder); exits and every other cancel are unchanged. 0 = off (every move re-priced)
    hold_ticks: int = 0
    hold_size_pct: float = 25.0
    # 10-05 orders item 7 (dump size): the dump markets are kv 'dump_markets' (tools/dump_markets.py, every 6 h: the
    # markets whose 12 h figure at 5x by the size report's method is +500 or more and comes from 2+ separate dump events
    # 10+ minutes apart, each with its largest dump's measured extra) where the entry formula has dump_min_cases+
    # independent cases. There the cheap-side bid is its ranked size (the bid as every other rule sizes it) plus the
    # extra: the measured extra at the bid's price, at most (dump_mult - 1) x the ranked size. The per-market caps (the
    # bid's, the held stock's, the thin-evidence cap, the band's market cap) limit the ranked size only. The extra, at
    # cost (the dump markets' stock past their bid size + the extras resting): dump_race_pct of bankroll a race,
    # dump_total_pct over all dump markets. The whole bid: the race cap, the total cap and the band's total held
    # strictly (stock + this bid), max_level_qty. Funded from free cash: the extra is outside the resting-cash
    # multiple, never counts as an unfunded bid, and is cut so that with the whole bid filled free cash above the
    # reserve still covers the largest bid of any other market. A list older than dump_stale_h is not used. False = off
    dump_on: bool = False
    dump_mult: float = 5.0
    dump_min_cases: int = 3
    dump_stale_h: float = 13.0
    dump_race_pct: float = 15.0
    dump_total_pct: float = 20.0
    # 10-05 17:2x orders item 13 (deploy 177): markets on the dump list by the strategist's order, whatever the 6-hourly
    # recompute says (or a stale list) - their extra is bounded by dump_mult and the caps alone; the cheap side's gate
    # (item 5) lets them bid YES
    dump_pin: list = field(default_factory=list)
    # 10-06 11:1x orders (deploy 190): in these pinned dump markets, where the entry formula has no bracket (the cheap
    # side's reach within cheap_hours not swept both ways, or its bracket not positive), the cheap side's dump bid rests at
    # the market's median dump reach over dump_pin_reach_h hours instead - the median of how far that contract's dumps
    # went past the FV of their time (a YES-cheap market: the YES dumps under FV; a NO-cheap one: the YES buy sweeps over
    # it), re-anchored to the FV now - sized as every dump-size bid (its ranked size plus the extra, the race cap, the
    # total caps, max_level_qty). Never crossing the book; not where it would close the stock held worse than its FV.
    # Empty = off
    dump_pin_reach: list = field(default_factory=list)
    dump_pin_reach_h: float = 72.0
    # 10-06 12:2x orders (deploy 193): fade entries off - no fade level (catcher:wall-f*) is planned and the ones resting are
    # cancelled; the fade stock keeps its exits (the dead-cash rule's where it applies). False = as before
    fade_entries_off: bool = False
    # 10-05 evening orders B6, dump size's cash rule (as set at 17:28): the extras across all dump markets, at cost, stay at
    # or below free cash above the reserve line - dump_cash_reserve_pct of the bankroll at bid (15: B1's line) - at
    # placement (each extra takes what the extras sized before it left), in place of 7c's one-fill rule (with the whole bid
    # filled, free cash still covers the largest other bid). False = 7c's rule
    dump_cash_total: bool = False
    dump_cash_reserve_pct: float = 0.0
    # 10-09 22:0x item 3 (A54 joins): {exchange: cash} - in these dump markets each of the cheap side's levels is at most
    # this cash (300 a level), the dump extra included; the rest of the sizing as every dump-size bid. A joined market (a
    # key here or in unwind.dump_exit_auto) under 193 or a fixed exit is not on the dump list. Empty = off
    dump_join_level_cash: dict = field(default_factory=dict)
    # 10-05 orders item 6 (the mid catcher, a test of mid_hours from its first loop - kv 'mid'): in each of mid_markets
    # (exchange ids) the centre is the market's own median mid over the last mid_centre_hours, recomputed every
    # mid_centre_every_s. YES bids mid_levels points under the centre and YES offers as far over it (NO bought where we
    # hold no YES), each mid_level_pct of bankroll in cash (mid:e*); a level that is not mid_min_kalshi_pts better than
    # Kalshi's price is left off; the markets of mid_no_offers rest no offer (872: its stock's fixed exits stand in). A
    # fill's stock is the play's own (Engine.mid_book) and rests its exit at the centre in force when it filled (mid:x*),
    # a new order for each new fill. Orders move only under item 5's rule (within mid_hold_ticks ticks and a quarter of
    # the size they stay). While Kalshi's price has moved news_move_pts+ against a side and held (the news take's test,
    # sigcup/news.detect) that side's entries are off; they return when the test no longer holds. Caps at cost: the
    # play's stock in a market + a side's entries <= mid_market_pct of bankroll; its stock in all + an entry <=
    # mid_total_pct. Tripwire: realized <= -mid_trip_pct of bankroll, or realized + open stock at bid for our size less
    # its cost <= -mid_trip_bid_pct (Kalshi's figure of the bankroll) -> entries stopped (sticky) and cancelled,
    # alerted; exits stay. False = off
    mid_on: bool = False
    mid_markets: list = field(default_factory=list)
    mid_no_offers: list = field(default_factory=list)
    mid_levels: list = field(default_factory=lambda: [6.0, 12.0])
    mid_level_pct: float = 2.0
    mid_min_kalshi_pts: float = 3.0
    mid_centre_hours: float = 6.0
    mid_centre_every_s: float = 1800.0
    mid_market_pct: float = 8.0
    mid_total_pct: float = 25.0
    mid_trip_pct: float = 2.0
    mid_trip_bid_pct: float = 3.0
    mid_hours: float = 48.0
    mid_hold_ticks: int = 2
    mid_new_per_loop: int = 8  # new entries a loop (the platform works a batch's orders one by one); exits are not held back
    # 10-05 11:1x orders item 1b: the ladder's backstop flag (kv touch_off bids_off, sticky) set BEFORE this time (ISO) is
    # cleared once - its bids on again, its score kept; a later trip is sticky as before.
    # 10-05 11:15 orders item 7 (deploy 174). mid_close_guard: an entry of the play whose fill would close stock another
    # play holds in that market at a loss (a YES bid over 1 - that NO stock's cost; a YES offer under that YES stock's
    # cost) is left off, logged. touch_sweeper_sizes: the order sizes (within 1%) the ladder's market list counts as the
    # fixed-size sweeper's.
    # 10-05 11:15 orders item 8 (deploy 175), coverage - the shape of research 12's nine cells (kv 'cov'). Markets: every
    # market with cov_burst_cash+ (price x shares) printed inside one cov_burst_s interval in the last cov_burst_hours whose
    # own 6-hour median mid is cov_fav_min or over (a favourite) or cov_long_max or under (a long shot), the mid catcher's
    # markets, the fixed-exit and no-bid markets and cov_exclude aside; recomputed every cov_list_every_s, logged. Orders:
    # a favourite rests YES bids cov_levels points under its centre, a long shot YES offers as far over it (NO bought),
    # cov_level_pct of bankroll each; an order moves only within the hold rule (cov_hold_ticks). A level is off where it
    # would cross or sit inside an own order, or where its fill would close another play's stock at a loss. A fill's exit
    # rests at the centre of its fill and moves to the current centre after each cov_exit_move_h hours unfilled when that
    # is at or above cost; bank gains leave these lots out. Caps at cost cov_market_pct a market, cov_total_pct in all;
    # tripwire -cov_trip_pct realized or -cov_trip_bid_pct at bid for our size: entries stop, the phone is alerted.
    cov_on: bool = False
    cov_levels: list = field(default_factory=lambda: [3.0, 6.0])
    cov_level_pct: float = 2.0
    cov_burst_cash: float = 300000.0
    cov_burst_s: float = 300.0
    cov_burst_hours: float = 72.0
    cov_fav_min: float = 0.65
    cov_long_max: float = 0.35
    cov_list_every_s: float = 21600.0
    cov_exclude: list = field(default_factory=list)
    cov_market_pct: float = 6.0
    cov_total_pct: float = 40.0
    cov_trip_pct: float = 3.0
    cov_trip_bid_pct: float = 4.0
    cov_hold_ticks: int = 2
    cov_new_per_loop: int = 4
    cov_exit_move_h: float = 12.0
    # 10-08 08:5x orders item A49, coverage's second form. cov_fav_only: the favourite side only - no long shot is listed
    # (one on a list from before the switch leaves it at once), so no YES offers over a long shot's median. cov_state_key:
    # the kv key that holds the play's state (start, stopped, the list, the centres, the admission room); its own book
    # reads only the fills from that state's start, so a new key starts the play with no stock, no realized and no
    # tripwire carried from an earlier form (the first form's fills stay where they are, under kv 'cov').
    # False / "cov" = the first form as it was
    cov_fav_only: bool = False
    cov_state_key: str = "cov"
    # 10-08 12:3x orders (A49's kit), coverage's list on A47(a)'s line: with cov_list_cash_lo over 0 the list is every
    # market with that much of its own cash (price x shares) printed in the last cov_list_cash_hours - in place of the
    # cov_burst_cash burst inside one cov_burst_s interval - its class by its 6-hour median as before, the same markets
    # left out, recomputed every cov_list_every_s. 0 = the burst line
    cov_list_cash_lo: float = 0.0
    cov_list_cash_hours: float = 24.0
    # 10-08 12:3x (A49's kit): at most this many of the list's leavers' orders are cancelled a loop, the rest in the next
    # loops - on A47(a)'s line a 6-hourly relist cancelled up to 50 orders in one pass on the tape, past the key's 25 a
    # minute (A47's sl_unlist_cancel_per_loop for coverage). 0 = all at once
    cov_unlist_cancel_per_loop: int = 0
    # 10-08 13:2x orders A55 (A49 for Friday). (a) cov_total_with_entries: the play's resting entries count inside
    # cov_total_pct with its stock - each entry is sized to what is left of the 40% after the stock and the entries sized
    # before it this loop (the list's order: the most cash first), so the cap bounds what can fill, not only what has.
    # (b) cov_cancel_per_loop: at most this many of the play's cancels a loop, at the executor's idle priority (from the
    # writes the loop's other orders leave, as 195's) - the rest wait for the next loop; the largest cash if filled
    # first. The urgent ones (no fresh Kalshi price or centre, a cross), the tripwire's stop and the switch off are not
    # held back. False / 0 = as before
    cov_total_with_entries: bool = False
    cov_cancel_per_loop: int = 0
    # 10-08 13:4x orders, A55 revised - two caps, not one: with cov_rest_pct over 0 the play's resting entries are capped
    # in all at that % of bankroll at bid, sized in the list's order (the most cash first: each entry to what is left of
    # it after the entries before it this loop), separately from its stock's cov_total_pct; each entry still shrinks so
    # that the stock plus it never passes cov_total_pct (stock + an entry, as before). 0 = no cap on what rests
    cov_rest_pct: float = 0.0
    # 10-05 22:2x orders item A12: coverage's two levels from each market's measured reach (sigcup/reach.py) - the
    # cov_reach_pcts percentiles of how far its sweeps of cov_reach_sweep_sh+ shares on the side coverage catches went past
    # the 6-hour median of its prints before them, over cov_burst_hours; floored at cov_reach_min_pts, capped at
    # cov_reach_max_pts, recomputed with the list. A market with under 3 such sweeps keeps cov_levels. False = cov_levels
    cov_levels_reach: bool = False
    cov_reach_pcts: list = field(default_factory=lambda: [50.0, 80.0])
    cov_reach_sweep_sh: float = 20000.0
    cov_reach_min_pts: float = 2.0
    cov_reach_max_pts: float = 10.0
    # 10-06 11:1x orders item A18: coverage's levels in a market with a rule from A17 (docs/REPORT_PASSED_10-06.md;
    # a17_rules {exchange: {"bid": ["pct", q] | ["fixed", pts], "ask": [...]}} - "bid" the dumps' side, "ask" the buys')
    # follow that rule when the last a17_hours hold a17_min_passed+ sweeps (cov_reach_sweep_sh+, sigcup/reach.py) on
    # coverage's side that stopped short of its near level in force: the near level at the rule's level - the q-th
    # percentile of those hours' sweeps' reach past the median, or a fixed offset - clamped to a17_min_pts-a17_max_pts,
    # the far one at the far level in force or a point past the near one, whichever is further; the levels in force
    # otherwise (cov_levels, or A12's when cov_levels_reach is on). Recomputed with the list. False = off
    cov_levels_a17: bool = False
    a17_rules: dict = field(default_factory=dict)
    a17_hours: float = 48.0
    a17_min_passed: int = 3
    a17_min_pts: float = 1.0
    a17_max_pts: float = 10.0
    # 10-05 evening orders B2, coverage's shared race cap: the play's stock at cost + its entries across all the markets of
    # one race (its listed ones and those where it still holds stock) <= cov_market_pct of bankroll together - both legs of
    # a race on the list share it; each market's near level is funded before any far level of the race. False = a cap a
    # market only (as before)
    cov_race_shared: bool = False
    # 10-05 evening orders B3, coverage's admission room: where the platform would refuse a level for admission room and
    # YES bids of the monster ladders (monster:b*) or the floor bids (floor:b*) rest in that market whose cancel would
    # admit it, those are cancelled first (the fewest, the largest first) and the level is placed when they are gone; while
    # coverage keeps an entry wanted there (its kv 'cov' room), the monster ladder and the floor bids place no new YES bid
    # in that market. False = the level is off for admission, nothing cancelled (as before)
    cov_clear_room: bool = False
    mid_close_guard: bool = False
    touch_sweeper_sizes: list = field(default_factory=lambda: [30000.0, 60000.0])
    touch_bids_on_at: str = ""
    # 10-05 13:30 fix (rule C: 945's young stock had offers for 233 of 15,545 shares): an exit level of the ladder that
    # holds an order of ours is topped up with a second order when the young stock not offered is this many shares or
    # more (and 5% of what rests there) - inside the level's size. 0 = off (a level with an order of ours is skipped).
    touch_exit_topup: float = 0.0
    # 10-05 11:15 orders item 5a (deploy 172): a cheap-side bid that lacks cash is cut to the size free cash admits and
    # placed; it is left off - and only then counts as a starved bid for the no-exit rule - when that size is under
    # cut_min_frac of its own (0 = as before: any shortfall starves it).
    cut_min_frac: float = 0.0
    # 10-05 evening orders B1, the cash reserve: while free cash is under cash_reserve_pct of the bankroll at bid for our
    # size (the caps' base, Engine._cap_bank), the cheap side (catcher:wall-c*, a dump-size bid included) and the ladder
    # (touch:e*) place no new bid. What rests stays: a re-size is not sent (the order it would replace keeps resting), and
    # where the cheap side would move a bid - its new bid held - the cancel of its old one on that side is held too.
    # Protective (urgent) cancels, trims and cap cancels still go. Exits, the mid catcher, coverage and every other play
    # are not held. A hold that lasts cash_reserve_alert_s straight is alerted to the phone once ("cash reserve:" WARN);
    # it is not a rule C event. 0 = off
    cash_reserve_pct: float = 0.0
    cash_reserve_alert_s: float = 1800.0
    # 10-06 14:2x orders item A20 (the 186 piece): with the reserve in force it holds only the bids that free cash cut (the
    # sizing's record, Engine._bid_cuts / _ladder_cuts: heartbeat bid_cuts) - a bid the race cap, a per-market cap or the
    # total cap sized is placed - and never a side's last bid: the cheap side's YES bids, its NO bids, the ladder's YES
    # entries and its NO entries each keep one when nothing of that side rests after this loop's cancels. False = every
    # new bid of the cheap side and the ladder is held (B1 as built)
    cash_reserve_cut_only: bool = False
    # 10-05 11:1x orders item 2 ("1077 stays; no new bids there"): the markets where no order that buys YES is placed -
    # no bid of any play, no take; offers and closes are untouched, a bid resting already is left to its own rule.
    no_bid_markets: list = field(default_factory=list)
    # 10-05 17:2x orders item 5, the cheap side only where it has been earning. cheap_yes_gain: its YES bids
    # (catcher:wall-c* bids; the floor's are left as they are) only in the markets of kv 'cheap_allow' (the engine recomputes it every
    # cheap_gain_every_s: the markets whose YES-side cheap lots since cheap_gain_since show a gain, realized plus mark),
    # cheap_yes_markets until that key exists. cheap_no_off: no NO bids (its YES offers). Resting entries elsewhere are
    # cancelled; the stock keeps its exits.
    cheap_yes_gain: bool = False
    cheap_yes_markets: list = field(default_factory=list)
    cheap_gain_since: str = ""
    cheap_gain_every_s: float = 21600.0
    cheap_no_off: bool = False
    # 10-05 evening orders B10, the NO-side floor (from R4): the cheap side refuses a NO entry (catcher:wall-ca*, and the
    # floor's NO bids) whose NO price is more than this many points over Kalshi's NO price (1 - Kalshi's YES mid), and any
    # NO entry while no fresh Kalshi price stands. The NO side comes back (cheap_no_off false) only with it. 0 = off
    cheap_no_kalshi_pts: float = 0.0
    # 10-05 evening orders B7, work-out exits: the cheap side's stock (lots of catcher:wall-c* or floor:* origin) workout_age_h+
    # hours old, in a market where the cheap side has planned no bid on that contract for workout_quiet_s, gets three exits,
    # a third each, workout_pts points better for us than the current bid (YES held: YES asks over the best bid; NO held:
    # YES bids under the best ask), re-set every workout_reset_h hours (kv 'workout'); those shares leave the generic
    # closes. Markets whose exits the strategist fixed (unwind.fixed_exits, 1000) keep their own. False = off
    workout_on: bool = False
    workout_age_h: float = 12.0
    workout_pts: list = field(default_factory=lambda: [1.5, 3.0, 5.0])
    workout_reset_h: float = 6.0
    workout_quiet_s: float = 1800.0
    # 10-08 08:3x orders A44: the work-out exits floored at Kalshi - workout_floor_pts points in the contract held's terms -
    # YES held: no YES ask under FV - pts; NO held: no YES bid over FV + pts (its NO never sold under 1 - FV - pts). Above
    # the floor, B7's own pricing. Without a usable FV (none, or stale) a market's work-out exits wait: no new or re-priced
    # one, and the resting ones stay. 0 = off
    workout_floor_pts: float = 0.0
    # 10-05 evening orders B8, a third floor level (busy report decision 8): in markets with floor3_dumps+ dumps of
    # floor3_min_shares+ shares of the cheap contract reaching under floor3_under in the last floor3_hours (one timestamp
    # one order; YES dumped in a long shot, YES bought over 1 - floor3_under in a near-certain market), a bid one tick over
    # the lowest price those dumps reached (floor3:b* YES bids / floor3:a* YES offers), its stock plus the bid at most
    # floor3_pct of the bankroll at bid a market, the list recomputed every floor3_every_s (kv 'floor3'). Its stock is
    # its own book: each lot exits in halves at one and two ticks under the best bid from before the dump that filled it
    # (unwind:floor3x@*), outside the generic closes. False = off
    floor3_on: bool = False
    floor3_dumps: int = 2
    floor3_min_shares: float = 20000.0
    floor3_under: float = 0.05
    floor3_hours: float = 72.0
    floor3_pct: float = 1.0
    floor3_every_s: float = 1800.0
    floor3_new_per_loop: int = 4
    # 10-05 17:2x orders item 2, option (b): when the flag is cleared by touch_bids_on_at, the score the backstop tests
    # starts at that moment (the score then is kept as its base). touch_old_h: the ladder's lots this many hours old go
    # on the list of stock with no exit expected (heartbeat ladder_old; the no-exit rule does not sell them). 0 = off
    touch_score_from_clear: bool = False
    touch_old_h: float = 0.0
    # 10-09 11:3x orders A66, exit precedence: once the dead-cash rule (193) or B7's work-out exits take a market's held
    # side, that market's side is closed to the standing ladder's and coverage's entries (the ones that buy the contract
    # held) - their resting ones there are cancelled in that loop, none is placed - until the position is flat (or held
    # on the other side). 193 and B7 are unchanged, the touch ladder is untouched, the self-cross guard is unchanged.
    # State in kv 'exit_first'; each closing and opening logged. False = off
    exit_precedence: bool = False
    # 10-05 21:4x orders item A2, the standing two-sided ladder (tag sl:; sigcup/standing.py). Markets: the sl_markets_n
    # with the most 5-minute buckets of sl_burst_lo-sl_burst_hi of their own cash in sl_burst_hours, recomputed every
    # sl_list_every_s; never one the touch ladder lists, one with fixed exits or a no-bid market. In each it buys the
    # cheap contract (YES under a 0.50 median, NO over it) sl_levels levels under that contract's 6-hour median,
    # sl_step_pts apart, sl_order_cash an order; each lot's offer rests at its entry + one step and after each
    # sl_exit_move_h unfilled moves to the median of that moment if that is at or above its cost. No seed purchase.
    # Caps at cost: sl_market_pct of bankroll a market, sl_total_pct in all; tripwire -sl_trip_pct realized or
    # -sl_trip_bid_pct at bid for our size stops its entries (alerted; the offers stay). At most sl_new_per_loop new
    # orders a loop. Off on election night. False = off (its orders cancelled; its stock back to the generic closes)
    sl_on: bool = False
    sl_markets_n: int = 12
    sl_burst_lo: float = 100000.0
    sl_burst_hi: float = 300000.0
    sl_burst_s: float = 300.0
    sl_burst_hours: float = 72.0
    sl_list_every_s: float = 21600.0
    sl_levels: int = 4
    sl_step_pts: float = 2.0
    sl_order_cash: float = 300.0
    sl_market_pct: float = 2.0
    sl_total_pct: float = 15.0
    sl_trip_pct: float = 2.0
    sl_trip_bid_pct: float = 3.0
    sl_hold_ticks: int = 2
    sl_new_per_loop: int = 4
    sl_exit_move_h: float = 12.0
    # 10-08 08:3x orders A47: (a) sl_list_cash_lo over 0 - the list is every market with that much of its own cash (price x
    # shares) printed in the last sl_list_cash_hours, recomputed every sl_list_every_s, with the same markets left out as
    # before (the touch ladder's, fixed exits, the mid catcher's, no-bid) and no count limit (sl_markets_n not read); 0 =
    # the bursts list as built. (c) sl_busy_mult: inside a busy window (catcher.busy_windows) each entry's cash is
    # sl_order_cash x this; 1 = off
    sl_list_cash_lo: float = 0.0
    sl_list_cash_hours: float = 24.0
    sl_busy_mult: float = 1.0
    # 10-08 A47 (B, the strategist's windows: 11:00-17:00 and 22:00-24:00): the windows sl_busy_mult reads, [start, end]
    # CT clock times ("24:00" = midnight); empty = catcher.busy_windows (which other plays read too)
    sl_busy_windows: list = field(default_factory=list)
    # 10-08 A47: at most this many entries of markets that left the list are cancelled a loop (the rest in the next loops) -
    # with (a)'s wide list a 6-hourly recompute can drop many markets at once (27 writes in one loop on the tape); 0 = all
    sl_unlist_cancel_per_loop: int = 0
    # 10-10 07:3x (the strategist's item 1, with the A54 joins): the dump list's markets (Engine.dump_markets: the pinned,
    # the joined, the tape's) are out of the standing ladder - out of its list at each recompute, and every loop their
    # entries go at once (urgent), none placed; their stock keeps its offers. Off: as before (only a market whose stock
    # has dump exits is left out, at the list's recompute)
    sl_exclude_dump: bool = False
    # 10-10 20:0x (the strategist's item 2): the dump list's markets (Engine.dump_markets: the pinned, the joined, the
    # tape's) are out of the touch ladder - out of its list every loop (Engine.touch_list, so rule T reads it too), their
    # ladder entries cancelled at once (urgent) and none placed; their ladder stock keeps its exits and leaves through them.
    # Off: as before (a dump-list market stays on the list by its edge)
    tl_exclude_dump: bool = False
    # 10-11 21:1x A3 (the strategist's), as 10-12 11:0x's basket order (210) sets it: the dump play's hold mode, per
    # market - dump_hold_by {market: target shares} (empty = off). A named market joins the dump list as a hold market:
    # its three exits off, its stock held to resolution (193, B7 and the generic closes never touch it), the catcher's
    # bids out of it and its own walls in (holdplay.hold_walls: three YES bids, resting only, never taking, a third of the
    # remaining target each, re-set every dump_hold_reset_s - at A54's quartile levels, the 6 h median less the quartiles
    # of its own dumps' reaches re-read every dump_hold_a54_h (dump_hold_levels "a54"), or at the best offer less
    # dump_hold_offer_offs ("offer"); unnamed: "a54" with unwind.dump_exit_auto_min+ dumps in dump_hold_a54_days, else
    # "offer"). Caps at cost: a market's stock and bids within dump_hold_cap_pct of the caps' smoothed bid base (raw
    # logged); all hold bids within dump_hold_total_pct of it less the hold stock - the stock at that line stops them all
    # (logged, reported). Its tripwires stop its walls (reported, stock kept): Kalshi under dump_hold_kalshi_frac of its
    # value at its first loop, its YES past dump_hold_yes_line. A66 owns its side; no other play's entry sells that side;
    # its stock enters the -5% line's figure at cost, and at bid under dump_hold_report_frac of its cost in all is
    # reported. dump_hold_clear: markets whose tripwire and first-loop records are cleared. A target of 0: no walls, the
    # stock still held (the rollback)
    dump_hold_by: dict = field(default_factory=dict)
    dump_hold_kalshi_frac: float = 0.5
    dump_hold_yes_line: float = 0.50
    dump_hold_report_frac: float = 0.50
    dump_hold_clear: list = field(default_factory=list)
    dump_hold_cap_pct: float = 25.0
    # 10-12 20:3x item 1 (210c): a market's own cap, {market: % of the caps' smoothed bid base} in place of
    # dump_hold_cap_pct there (1065: 35, so its 800,000 target fits at its wall prices); empty = every market at
    # dump_hold_cap_pct
    dump_hold_cap_pct_by: dict = field(default_factory=dict)
    dump_hold_total_pct: float = 40.0
    dump_hold_levels: dict = field(default_factory=dict)
    # 10-12 12:3x (210a, the anchor): {market: shares a level} - that hold market's walls take the 1077 form, each level
    # at this size (954: 375,000, max_level_qty_by's figure) in place of a third of its target left; the caps as before
    dump_hold_level_qty_by: dict = field(default_factory=dict)
    # 10-12 12:4x (210a item 2): markets whose resting catcher walls count as the dump play's in the free-cash line, beside
    # the dump list's (the strategist's to name)
    dump_hold_fc_also: list = field(default_factory=list)
    # 10-13 08:5x g (213b): the free-cash line and the floor also count, in every market beside those, the resting orders
    # whose tag starts with one of these prefixes - the wall-class entries: "catcher:wall" (the catcher's walls; 1059's
    # 250k @ 0.925 among them) - each that spends cash on a fill, at the cash a fill uses, the market's stock netted
    # against its other orders (its closes) first; the ladders' orders and the hold walls' own stay out. Base and shrink
    # order unchanged. [] = the dump list's markets and dump_hold_fc_also's only (213a)
    dump_hold_fc_walls: list = field(default_factory=list)
    # 10-12 13:2x (210a item 4): the cash floor - this % of the smoothed bid base kept after a full fill of every resting
    # bid; the other hold walls shrink first, the anchors last, as in the free-cash line (20% on 11-01, the 80% step)
    dump_hold_floor_pct: float = 10.0
    # 10-12 14:1x (210b item 2, the shrink order): {market: its least fraction of its full size} - under the free-cash
    # line or the floor the walls that are not anchors shrink in proportion, but a market named here never under its
    # fraction while the others can absorb the cut (1065: a third); then it shrinks too, the anchors last (empty: 210a)
    dump_hold_keep_frac_by: dict = field(default_factory=dict)
    # 10-12 14:3x (210b item 1): a replacement a re-set issued and the executor did not place is issued again every loop
    # while the order it meant to replace (by id) still rests there (off: it waits for the next re-set, 210a)
    dump_hold_retry: bool = False
    # 10-12 20:2x (item 2, 210b's churn line): between re-sets the walls that are not anchors shrink under the free-cash
    # line only once its room has fallen this % of their resting total (at their prices) below the room they were sized
    # at; under it their walls stay as they rest until the hourly re-set (0: every loop, 210a)
    dump_hold_churn_pct: float = 0.0
    # 10-13 08:5x b (213a): the churn line is literal - the four re-place on a move of the room either way, growth
    # included: between re-sets their walls also grow back toward the line's size (each level at most its full size) once
    # the room has risen dump_hold_churn_pct of their resting total over the room they were sized at - a level that grows
    # is re-placed at its new size, one the line had dropped (or one filled since) placed again; the anchors as before (a
    # rise waits for their re-set). False = a rise waits for the re-set (210b2)
    dump_hold_churn_both: bool = False
    # 10-12 20:2x-b and 20:3x item 2 (210d, the step-up on stale hold walls): a hold wall level with no fill for this many
    # hours moves one tick toward the best offer at its next re-set - never at or over the offer, nor at or over the level
    # above it; a fill resets its clock and its steps (back to its base at its next re-set). Its clock runs from its last
    # fill, its last step or its placement. A level is its rank in the market's walls (the nearest the offer first), so
    # its steps ride on its base as the A54 refresh and the hourly re-set to the offer move it; a level re-priced at a
    # re-set is re-placed as one replacement (its old order cancelled with the new one's placement). State in kv
    # 'hold_step' (a restart keeps it). 0: off (210c)
    dump_hold_step_h: float = 0.0
    # the most ticks a level steps over its base (0: no cap but the best offer and the level above)
    dump_hold_step_max: int = 0
    # the clock's start for the walls live when the step-up first runs (ISO with its offset; empty: its first re-set)
    dump_hold_step_from: str = ""
    # {market: ISO time}: that market's bottom level does not step before then (954: its first week, to 10-19 13:54)
    dump_hold_step_exempt_bottom: dict = field(default_factory=dict)
    # 10-13 08:5x e (213a): only a fill of this % or more of its level's size - the size of the wall it filled, as placed
    # (the order's reason: "YES bid N @ p") - resets the level's clock and steps; a smaller one is logged once and changes
    # nothing. A step restarts the clock (210d, as before). 0 = any fill resets (210d)
    dump_hold_step_fill_pct: float = 0.0
    dump_hold_offer_offs: list = field(default_factory=lambda: [0.005, 0.015, 0.025])
    dump_hold_reset_s: float = 3600.0
    dump_hold_a54_days: float = 14.0
    dump_hold_a54_h: float = 12.0
    rebound_min: int = 0
    rebound_bid_pct: float = 12.0
    rebound_market_pct: float = 20.0
    rebound_one_to_one: bool = True
    # 10-03 item 5c, round trips last: new entries only while free cash is above rt_free_cash_pct of bankroll, sized after
    # every cheap-side level and funded after the ladder, from the free cash above that floor (no tuning budget); entries
    # rt_min_edge_pts+ under FV (Kalshi); round-trip stock + bids <= rt_race_pct of bankroll a race. 0 = off
    rt_free_cash_pct: float = 0.0
    rt_min_edge_pts: float = 0.0
    rt_race_pct: float = 0.0
    # 10-04 phase 3: in markets priced rt_mid_lo-rt_mid_hi (the platform's mid; FV where the book is one-sided) that neither
    # the cheap side nor the ladder covers, round trips enter rt_mid_edge_pts+ better than Kalshi (in place of
    # rt_min_edge_pts) with round-trip stock + bids <= rt_mid_market_pct of bankroll a market. 0 = off
    rt_mid_lo: float = 0.15
    rt_mid_hi: float = 0.85
    rt_mid_edge_pts: float = 0.0
    rt_mid_market_pct: float = 0.0
    slow_book_off: bool = False
    # post-report orders item 2 (10-02 pm): exits by expected recovery - fast-book stock from lots opened before
    # cheap_old_formula_before (ISO; the old bid formula), or whose close rested unwind.release_dead_hours without a
    # fill, closes at the price maximizing p x price + (1 - p) x FV (Engine.recovery_px), no cost floor; old lots
    # under 'unwind:cheap-old' (their losses stay out of the brake). False = off
    cheap_recovery_exits: bool = False
    cheap_old_formula_before: str = ""
    # 10-03 early orders item 3 (turnover, 3-hour horizon): fast-book lots younger than fast_lot_hours keep their original
    # exit (the bracket's); older ones - and every recovery_hold_s unfilled - close at the price maximizing p3 x price +
    # (1 - p3) x FV (cheap_exit_hours = 3 for p, entries and exits alike), under 'unwind:cheap-rec' ('unwind:cheap-old'
    # for lots before cheap_old_formula_before); cheap_cost_floor False drops the cost + cheap_min_lock floor. 0 = off
    fast_lot_hours: float = 0.0
    recovery_hold_s: float = 0.0
    cheap_cost_floor: bool = True
    # 10-02 night fix: no cheap-side order where it would close the stock held there at worse than its FV (a YES bid
    # over FV against NO held, a YES offer under FV against YES held) - that stock has its own close
    cheap_close_guard: bool = False
    # the two guards like it (10-02 night): no round-trip order that would close the stock held there (deploy 80); no
    # flow take where we hold the other side (deploy 77). 10-03 doctrine: no protection may keep parked stock from
    # being sold - off from deploy 87 (config)
    rt_close_guard: bool = True
    flow_close_guard: bool = True
    # 10-03 item 2: markets with no fade level (RI Senate R becomes an ordinary fast-book market)
    fade_exclude: list = field(default_factory=list)
    # overnight orders 10-03 Phase 2: monster ladders - in every market with FV <= ladder_fv_lo, YES asks at ladder_asks;
    # FV >= ladder_fv_hi, YES bids at ladder_bids; each level sized so a full fill uses ladder_level_pct of bankroll in
    # cash (doubled per level by the tuning loop, up to ladder_level_pct_max), no expiry; past-monster markets
    # (ladder_first) and thin books first, ladder_new_per_loop placements a loop. On a fill: at once the full size back
    # at the pre-sweep mid (unwind:monster), taking anything within ladder_close_take of it; after ladder_hold_s the
    # stock follows the fast-book exit rule. Ladder stock <= ladder_market_pct a market and ladder_total_pct in all.
    # Outside the general breaker; tripwire: a ladder fill worse than FV -> halt. reserve_pct: free cash kept for
    # these fills (the fast book's resting and each order use only the cash above it). Off while ladder_on false
    ladder_on: bool = False
    ladder_fv_lo: float = 0.05
    ladder_fv_hi: float = 0.95
    ladder_asks: list = field(default_factory=lambda: [0.50, 0.70, 0.85, 0.95])
    ladder_bids: list = field(default_factory=lambda: [0.50, 0.30, 0.15, 0.05])
    ladder_level_pct: float = 1.0
    ladder_level_pct_max: float = 2.0
    ladder_market_pct: float = 5.0
    ladder_total_pct: float = 30.0
    ladder_new_per_loop: int = 12
    ladder_close_take: float = 0.03
    ladder_hold_s: float = 10800.0
    ladder_first: list = field(default_factory=list)
    reserve_pct: float = 0.0
    # overnight orders 10-03 Phase 3: queue priority - in fast-book markets, where the largest resting wall on our side
    # (others' size at one price, ours excluded) sits at or better than our entry price, quote one tick better than that
    # wall, when the round-trip bracket stays positive there and >= qp_min_spread remains both to the exit and to the
    # other side's best price (never crossing the book). Markets the tuning loop reverted (kv 'qp') keep the plain price.
    # Tagged catcher:wall-cq* / wall-rq*. False = off
    queue_priority: bool = False
    qp_min_spread: float = 0.015
    # overnight orders 10-03 Phase 4: near-certain dumps (the round-trip formula has no 0.90 ceiling: it spans the grid).
    # Stock bought deep_pts+ under FV: held cap deep_market_pct a market instead of cheap_market_pct (a fast-book entry or
    # flow take priced deep_pts+ under FV may fill a market's stock to it); a fast lot (cheap side, round trip, flow take,
    # ladder) bought deep_pts+ under the FV of when it opened and open deep_sell_h+ hours without an exit fill is sold
    # into the best bid when that is at or above its cost + deep_sell_lock (NO stock: YES bought back at the best ask at
    # or under 1 - cost - lock) - one level a loop, unwind:cheap-deep. deep_market_pct 0 = off
    # 10-03 morning item 2: the fast book's cap (the env's SIGCUP_CHEAP_CAP_PCT, 90%) counts only the stock bought above
    # FV; the stock bought under FV (a lot's entry under the FV of when it opened) has its own cap, this % of bankroll
    # at cost, with the same trim; an entry priced under FV now counts against it. 0 = one cap for all
    under_fv_cap_pct: float = 0.0
    # 10-03 morning item 1: cheap side first - in the cheap-side markets (FV <= cheap_fv; the NO side at FV >= 1 -
    # cheap_fv) entries use the cheap_entry_hours horizon (12 h; round trips keep cheap_exit_hours); with cheap_first
    # their bids are funded before every other catcher level and not trimmed until the cheap-side stock reaches
    # cheap_trim_floor_pct of bankroll at cost (30%); their stock keeps its original ask cheap_lot_hours (6 h), then
    # closes by expected recovery on the cheap_entry_hours horizon, re-priced every cheap_lot_hours. 0/false = the fast
    # book's common rules
    cheap_first: bool = False
    cheap_entry_hours: float = 0.0
    cheap_trim_floor_pct: float = 0.0
    cheap_lot_hours: float = 0.0
    # 10-03 morning item 3: faster exits for stock bought under FV (cheap side, round trips, flow takes; lot entry under
    # the FV of its opening) - those shares get one close one tick inside the best opposite quote (inside the spread,
    # never crossing) whenever that locks >= fast_exit_lock over their cost; otherwise they keep the reach exit.
    # Re-priced each loop (unwind:cheap-fast). 0 = off
    fast_exit_lock: float = 0.0
    # 10-03 afternoon item 1: the touch layer on the cheap side - in the long-shot (the platform's mid <= touch_mid_lo) and
    # near-certain (mid >= touch_mid_hi) markets, the top touch_markets by edge printed in the last touch_rank_hours plus the
    # fixed-size sweeper's touch_sweeper_top most-hit ones: the cheap contract (YES in long shots, NO in near-certain ones)
    # is bid one tick inside the best bid and offered one tick inside the best ask while the two stay touch_min_gap+
    # apart (else only the side that reduces our stock); touch_size shares a side or touch_cash_pct of bankroll in cash if
    # smaller; offers only sell this layer's stock (never the expensive side); its stock <= touch_market_max shares a
    # market, inside the above-FV cap; re-quoted every loop; its lots with no exit fill in touch_exit_hours take the cheap
    # side's expected-recovery exit. Off while touch_on is false
    # 10-03 afternoon item 5: the cheap side sorted by the platform's own mid (the others' book), not FV: long shot =
    # mid <= cheap_mid_lo (YES cheap), near-certain = mid >= cheap_mid_hi (NO cheap); FV where the book is one-sided
    cheap_by_mid: bool = False
    # 10-03 afternoon item 5: the entry formula's fallback when the exit never comes is what our full size would fetch
    # from the resting book now (Engine.local_values), not FV. False = FV
    local_value: bool = False
    # 10-03 afternoon item 5: Kalshi's price in a race moving kalshi_move_pts+ within an hour cancels our fast-book
    # orders in that race for kalshi_pause_s (alerted). 0 = off
    kalshi_move_pts: float = 0.0
    kalshi_pause_s: float = 1800.0
    cheap_mid_lo: float = 0.15
    cheap_mid_hi: float = 0.85
    # 10-04 morning orders item 1: the cheap side and the ladder widened to where the climbers trade (cheap_mid_lo/hi and
    # touch_mid_lo/hi 0.35 / 0.65). The band: a market whose mid lies past the old limits (over cheap_band_lo, under
    # cheap_band_hi). There the cheap contract's stock at cost (every play's) is capped at cheap_band_market_pct of
    # bankroll a market and cheap_band_total_pct in all: the cheap side's bid, the ladder's entries and the flow takes
    # together only fill a market's room (the ladder keeps cheap_band_ladder_pct of bankroll there for its stock +
    # entries); at cheap_trim_frac of the total the band's bids are cut to what fits, at the cap none (nothing is sold to
    # get under). 0 = no band caps
    cheap_band_lo: float = 0.15
    cheap_band_hi: float = 0.85
    cheap_band_market_pct: float = 0.0
    # 10-10 13:5x (the strategist's item 1, 205d): a market's own band market cap, {exchange: % of bankroll} in place of
    # cheap_band_market_pct there (the room, the touch ladder's band checks, the replay's rule BAND); empty = as before
    cheap_band_market_pct_by: dict = field(default_factory=dict)
    cheap_band_total_pct: float = 0.0
    cheap_band_ladder_pct: float = 3.0
    # 10-06 18:3x orders item A24: the pinned dump markets (dump_pin) outside the band's total - their stock, resting entries
    # and bids do not count in cheap_band_total_pct (each keeps its band market cap and 177/190's own caps); and the band
    # keeps room for one bid a side regardless - the first band bid of the cheap side's YES side and of its NO side each
    # loop is not bound by the band's total (every other cap still binds it). False = the band as built
    cheap_band_pin_outside: bool = False
    cheap_band_side_room: bool = False
    # 10-06 18:3x orders item A25: a ladder entry on the other side of stock we hold (a NO entry - a YES offer - where YES
    # is held; a YES entry where NO is held) is capped at the shares held: it closes, never opens the other side. Such
    # entries are sized to at most the shares held less the ladder's entries resting on that side. Flat or holding the
    # entries' own contract: as before. False = as built
    touch_entry_close_only: bool = False
    # A25's full form (10-06 23:4x, B's 981: 40,583 NO entries resting against 5,952 YES held; its own switch since 10-07
    # A33, as 199 put touch_entry_close_only on with the form as built): with touch_entry_close_only, the ladder's resting
    # entries on that side past the shares held are cancelled too, the farthest from the touch first, in the same loop.
    # False = as built (only new entries are capped)
    touch_entry_trim_resting: bool = False
    # 10-07 13:0x orders A37a (as coverage's 8c): a ladder entry whose fill would close another play's stock (the open lots
    # on the other side not from the ladder) at a loss against that stock's average cost is left off, a resting one is
    # cancelled, and it is logged; at a gain it rests (A25 still caps it at the shares held) and counts as that lot's
    # exit - the ladder's own book is capped at the shares of its contract held, so no ladder lot opens. False = off
    touch_entry_loss_guard: bool = False
    # A25's stricter form (a decision for the strategist): A3 (cap_resting_sells) also counts those entries with the
    # position's other closes, the least important (they shrink or go first), so all our sells on that side together
    # never pass the shares held. The stock's exits resting first then keep the shares: the ladder does not close stock
    # whose own exit offers all of it (1076, 17:02-17:50 replayed closed: nothing sold). False = A3 as built
    touch_entry_in_a3: bool = False
    # 10-04 morning orders item 2, more behind the NO side. cheap_no_raise: in a near-certain market (NO the cheap contract,
    # outside the band) the cheap side's bids rest up to rebound_bid_pct of bankroll and its held stock up to
    # rebound_market_pct without the rebound-count test (the thin-evidence cap still wins). touch_no_first: the ladder
    # ranks its NO-side markets first - first on its list, kept by the governor, their entries placed first, trimmed last
    cheap_no_raise: bool = False
    touch_no_first: bool = False
    # 10-04 evening (my call under the doctrine: late afternoon item 3's rule applied to the ladder). touch_alternate: when
    # the ladder's room (its entries' budget) forces a choice its entries alternate NO-side and YES-side markets by rank -
    # each side has half the room, more only where the other side cannot use its half; a side over its share by
    # touch_alt_slack_pct of the room has its deepest levels in its least active markets trimmed back to it,
    # touch_alt_trim_per_loop cancels a loop. It replaces touch_no_first's order (the list, the governor, the placements)
    touch_alternate: bool = False
    touch_alt_slack_pct: float = 10.0
    touch_alt_trim_per_loop: int = 3
    # 10-04 late afternoon orders item 2, the ladder's accounting. touch_total_stock_only: its total (touch_total_pct)
    # counts its stock only, not its resting entries - under the total its entries are free (stock + entries kept a point
    # under the tripwire's total so a full fill cannot trip it), at the total no new entry goes and the resting ones are
    # trimmed. touch_count_young: a lot older than touch_exit_hours has moved to the cheap side's exit - it leaves the
    # ladder's counts (the total, a market's cap, the tripwires, the band's ladder share) and counts under the cheap
    # side's caps only (they count the whole position)
    touch_total_stock_only: bool = False
    # 10-04 late afternoon orders item 3. cheap_alternate: when any limit forces a choice the cheap side's bids alternate
    # NO and YES by rank (the NO side's best, the YES side's best, the NO side's second ...) - in the sizing, the
    # resting budget, the placements and, reversed, the trims (it replaces cheap_no_first's "NO side first").
    # cheap_side_alert_s: a side with no resting bid for this long is alerted to the phone (0 = off)
    cheap_alternate: bool = False
    # 10-04 late afternoon orders item 4: the cheap side's and the ladder's stock across all legs of one race is at most
    # cheap_race_pct of bankroll at cost (1076 and 1077 together). A race's cheap-side bids, ladder entries and flow takes
    # together only fill its room; nothing is sold to get under. 0 = off
    cheap_race_pct: float = 0.0
    # 10-09 22:0x item 4 (A70 at 1.5x): {exchange: pct} - the race holding one of these markets has this cap in place of
    # cheap_race_pct (the largest where it holds several); every other race as before. Empty = off
    cheap_race_pct_by: dict = field(default_factory=dict)
    cheap_side_alert_s: float = 0.0
    touch_count_young: bool = False
    # 10-04 pm fix: the tuning loop's bid budget for the cheap play (kv 'tune' budget) is a snapshot of 10-03's bids
    # (140% of bankroll) that nothing moves any more (item 5c: round trips draw on no budget). With the NO side funded
    # first it left the YES side's bids nothing from 12:20 on 10-04. True = that budget is not applied: the cheap
    # side's bids are limited by their own caps (a market's bid, the held caps, the band, the resting multiple)
    cheap_budget_off: bool = False
    # 10-03 night item 6: go toward Kalshi moves (replaces the 30-minute pause, kalshi_move_pts 0; sigcup/news.py). Trigger:
    # Kalshi's price in a market moves news_move_pts+ within news_window_s, holds news_hold_s, its spread <= news_spread_pts.
    # Then, while the move is in force (until the platform's mid is within news_converge_pts of Kalshi, at most
    # news_active_h): our orders on the wrong side are cancelled and none placed there (after a rise our YES offers under
    # Kalshi - news_gap_pts, after a fall our YES bids over Kalshi + it); news takes - the others' resting orders
    # news_edge_pts+ better than Kalshi on the side of the move - within news_race_pct of bankroll a race and
    # news_total_pct in all (the takes' stock at cost), one a minute a market; their stock (its own book from its fills)
    # rests one close at Kalshi -/+ news_exit_off_pts, closes at the best quote at or above cost once the platform's mid is
    # within news_converge_pts of Kalshi, and after news_fast_after_h takes the fast-exit rule. Tripwire: its stock over a
    # cap -> halt, alerted. Off while news_on is false
    news_on: bool = False
    # 10-06 19:5x orders (deploy 198): no news take outside election-night mode (Engine.news runs only outside it); the
    # wrong-side guard and the news book's closes (news:exit, news:fast, news:close) go on. False = takes as before
    news_takes_off: bool = False
    news_move_pts: float = 3.0
    news_hold_s: float = 300.0
    news_window_s: float = 3600.0
    news_spread_pts: float = 3.0
    news_gap_pts: float = 2.0
    news_edge_pts: float = 4.0
    news_race_pct: float = 5.0
    news_total_pct: float = 20.0
    news_exit_off_pts: float = 1.0
    news_converge_pts: float = 1.0
    news_fast_after_h: float = 6.0
    news_active_h: float = 6.0
    # 10-03 late decision item 3: the news caps are news_race_pct_new / news_total_pct_new until news_proof_takes takes have
    # closed (their stock all closed by the news closes) with a positive total; then news_race_pct / news_total_pct. 0 = off
    news_race_pct_new: float = 0.0
    news_total_pct_new: float = 0.0
    news_proof_takes: int = 10
    touch_on: bool = False
    touch_mid_lo: float = 0.15
    touch_mid_hi: float = 0.85
    touch_markets: int = 40
    # 10-04 phase 3: markets on the ladder's list whatever their rank, while their mid stays in a band (its rules apply)
    touch_include: list = field(default_factory=list)
    touch_rank_hours: float = 6.0
    touch_sweeper_top: int = 10
    touch_min_gap: float = 0.015
    touch_size: int = 30_000
    touch_cash_pct: float = 3.0
    touch_market_max: int = 60_000
    touch_exit_hours: float = 3.0
    # 10-04 phase 2: with the sniper's fast exits on, the engine places no ladder exits for its lots younger than this
    # (the fast path offers them; kv 'touch_fast' names the fast exits, which also stay while the fills feed has not booked
    # their shares yet). 0 = off
    touch_fast_window_s: float = 0.0
    # 10-03 evening item 1: the touch layer as a standing ladder (touch_ladder; false = the afternoon quotes) - in each of
    # its markets, on the cheap contract: bids at the best bid and the touch_ladder_levels ticks under it, offers from this
    # layer's young stock at the best ask and the ticks over it, never under their cost + one tick; one tick inside the
    # best price only where the spread is touch_inside_ticks+ ticks (else the queue is joined). The orders stand (no
    # expiry): never moved with the best price, levels are added as the range shifts; a level goes only after
    # touch_far_ticks+ ticks from the best price for touch_far_s, on the Kalshi-move pause, when an offer outgrows the
    # stock, or when the layer is off. touch_size shares a level or touch_level_pct of bankroll in cash if smaller; this
    # layer's stock at cost plus its resting bids <= touch_market_pct of bankroll a market, inside the above-FV cap (no new
    # bid while that cap is full); touch_new_per_loop placements a loop at most. Off switch: its realized (the touch play's
    # closed lots since touch_since) negative after touch_off_trips closed round trips -> paused (sticky, kv 'touch_off',
    # alerted); its stock then takes the cheap side's exits
    touch_ladder: bool = False
    touch_ladder_levels: int = 3
    touch_inside_ticks: int = 3
    touch_far_ticks: int = 6
    touch_far_s: float = 3600.0
    touch_level_pct: float = 1.0
    touch_market_pct: float = 5.0
    touch_new_per_loop: int = 20
    touch_off_trips: int = 100  # (the evening off switch: replaced by the score, night item 5 - unused)
    touch_since: str = ""
    # 10-07 (B's loop question, docs/REPORT_LOOP_10-07.md): the ladder's book reads the prices of the other closes (what
    # ladder stock taken by other closes sold at, Engine._close_px) from one read of fill_edges a loop - by market and
    # side, in time order, with sums from each time on - instead of one full scan of the table for each lot (3,993 scans
    # in one loop at 16:00 10-07, about 28 s of the plan's 33). The same prices. False = one query a lot, as before
    touch_close_px_once: bool = False
    # 10-03 night items 1 and 5. The ladder's book is its own: its entry fills matched first-in first-out by its exit
    # fills (fill_edges since touch_since), what remains capped at the shares held (the oldest go first).
    # touch_total_pct: its stock at cost + its resting entries <= this % of bankroll in all (the least active markets'
    # entries trimmed first, touch_trim_per_loop cancels a loop). Tripwire (touch_trip_*): any ladder order that would open
    # the expensive side (its offers past the shares held, an entry for a contract over 0.50), or its stock above
    # touch_trip_market_pct of bankroll in one market or touch_trip_total_pct in all -> the ladder off (sticky, kv
    # 'touch_off', alerted). Score: realized + its open stock at bid for our size - its cost; negative touch_score_hours+
    # after touch_since -> no new entries, its resting ones cancelled (sticky, alerted). touch_loop_max_s: the engine loop
    # kept under it - its average over 85% of it -> 20% fewer markets keep entries (the least active go), under two thirds
    # of it -> 10% more; exits first always. 0 = off
    touch_total_pct: float = 0.0
    touch_trip_market_pct: float = 0.0
    touch_trip_total_pct: float = 0.0
    # 10-11 21:1x (the strategist's pre-commit 2a): the guard - the ladder's young stock plus resting entries kept under
    # this % of the bid base (line 25's cap) - on its own, the tripwire unchanged; 0 = touch_trip_total_pct less a point,
    # as before (34)
    touch_guard_pct: float = 0.0
    touch_score_hours: float = 0.0
    touch_loop_max_s: float = 0.0
    touch_trim_per_loop: int = 12
    # 10-03 late decision items 1-2: the ladder's score values its stock on its own size (its shares alone walked down the
    # others' book). Per-market test (replaces the single switch): in each market its bids stay on while, over the trailing
    # touch_test_hours, its sells are >= touch_test_ratio of its buys in shares, or it holds less than one level's size
    # there; a market that fails takes no new ladder bids for touch_test_pause_h (its resting bids go, its offers stay),
    # then is tested again. Backstop: the own-size score under -touch_score_floor_pct of bankroll -> every new ladder bid
    # paused (sticky, alerted). 0 = off
    touch_test_hours: float = 0.0
    touch_test_ratio: float = 0.30
    touch_test_pause_h: float = 2.0
    # 10-09 12:0x orders A67: the per-market test on the stock held - a market where the ladder holds stock passes while
    # its sells over the trailing touch_test_hours are at least touch_test_ratio of the stock it holds now (its own book,
    # as Engine.ladder_book caps it), whatever it bought and whatever one level's size is; tested at every refresh, no
    # pause: a market that fails takes no new ladder bids (its resting ones trimmed, its offers stay) until it passes
    # again. touch_test_ratio and touch_test_hours as before; touch_test_held_min: a market holding fewer shares than this
    # passes (a remnant of a lot does not stop it; 0 = any share). False = as built (its buys, one level's size, a pause)
    touch_test_held: bool = False
    touch_test_held_min: float = 0.0
    touch_score_floor_pct: float = 0.0
    # 10-05 evening orders B4 (as changed at 17:28). touch_score_own_only: the ladder's score counts only its own exits
    # and its open stock - not the stock other rules closed (ladder_book "dropped") - and the backstop's line
    # (-touch_score_floor_pct of the bankroll at bid; from the clearing when touch_score_from_clear) and the market gate
    # read that score. touch_mkt_score_min: a market whose own-size score is under this figure takes no entries (its
    # resting ones trimmed, its offers stay). touch_stock_market_pct (first form, dropped by the 17:28 orders - keep it
    # 0): in a market whose ladder stock at cost is at or over this % of bankroll, offers only. 0 / False = off
    touch_score_own_only: bool = False
    touch_stock_market_pct: float = 0.0
    touch_mkt_score_min: float = 0.0
    fast_exit_on: bool = False  # 10-03 afternoon item 2: on with a lock of 0 = at or above cost (lock > 0 also turns it on)
    # 10-03 night item 3: closes in the fast book - no FV floor (the 1-pt A4 rule); the close where the sweeps reach locks at
    # least its cost (a close at a loss only from the expected-recovery rule; the fast exit is at or above cost); every
    # buy-back of expensive-side stock (NO held in a long shot, YES held in a near-certain market, by the platform's mid)
    # rests where the dumps reach (the mirror for YES held), floored at cost - its one close (as unwind.exit_at_reach)
    fast_close_at_cost: bool = False
    deep_pts: float = 5.0
    deep_market_pct: float = 0.0
    deep_sell_h: float = 6.0
    deep_sell_lock: float = 0.01
    flow_take_gate_pct: float = 0.0
    flow_take_proof_trips: int = 5
    flow_take_pct_proven: float = 0.0
    flow_take_hour_pct_proven: float = 0.0
    # 10-03 item 6: flow takes off (sticky, alerted) once this many round trips have closed with a negative total. 0 = off
    flow_take_off_trips: int = 0
    # orders after R1-R4, item 4: in a market swept both ways within cheap_hours, take the others' resting orders
    # priced swept_take_pts+ better than FV when the lot's exit level (item 1's reach, item 3's for cheap stock) is
    # >= swept_take_min_lock past the entry; no straddle filter, no free-cash threshold: the per-race cash cap and
    # the free cash (one order fundable alone) bound it; books older than swept_take_book_age_s unused. 0 = off
    swept_take_pts: float = 0.0
    swept_take_min_lock: float = 0.03
    swept_take_book_age_s: float = 120.0
    # 10-02 four-day orders item 18 (funding is checked per order at placement and at fill, nothing reserved):
    # all catcher orders together may rest up to this multiple of free cash, each one fundable on its own; more
    # than funding_fail_max_per_hour funding rejections in an hour -> back to 1x (logged, alerted)
    # 10-02 item 9 (feed outage): windowed tape decisions (swept lists, seller lists) are taken as of the end of the
    # last good coverage until the tape has tape_fresh_min_h of fresh coverage again (0 = always live)
    tape_fresh_min_h: float = 0.0
    resting_cash_multiple: float = 1.0
    funding_fail_max_per_hour: int = 2
    dynamic_walls: bool = True
    # evening restatement B6: a race whose wall markets have >= two_way_cap_rate sweeps an hour EACH way may
    # carry two_way_cash_cap_pct; every other race race_cash_cap_pct (10)
    two_way_cap_rate: float = 1.0
    two_way_cash_cap_pct: float = 30.0
    sniper_reserve_pct: float = 10.0
    wall_notional: float = 100_000.0  # sized to the giant sweeps seen 10-01 (70-100k SUSQies each)
    wall_depth_reads_per_loop: int = 8  # full-depth (200 levels) reads of wall markets, oldest first
    wall_depth_max_age_s: float = 20.0
    cap_excludes_held: bool = False  # true: unwind.hold_qty (legacy carry) does not count toward the race cap
    ttl_s: float = 14400.0  # far from FV: re-placing every 15 min would use the slow write path for nothing
    max_new_per_loop: int = 3  # placements per loop (the platform takes resting orders at 3-16 s each)
    stale_pull_pts: float = 20.0  # on a stale FV, pull only the levels within this of FV (F14)
    min_qty: int = 10


@dataclass
class LotteryCfg:
    """10-01 17:50 (D8): longshot tickets (sigcup/strategies/lottery.py)."""
    enabled: bool = False
    live: bool = False
    max_fv: float = 0.10  # bid only in markets at or below this FV ...
    levels: list = field(default_factory=lambda: [0.005, 0.01])  # ... at these prices (below FV)
    cash_pct: float = 2.0  # resting tickets cost at most this % of free cash (the platform must be able to fund them)
    min_qty: int = 1
    max_new_per_loop: int = 2  # the lowest priority: walls and cycles use the scarce writes first
    pull_fv: float = 0.30  # a resting ticket is pulled only once FV is above this (no longer a longshot)
    fills_refresh_s: float = 120.0  # how often the engine reads the fills to know what the tickets hold
    # evening restatement B9: tickets are placed or refreshed ONLY in one quiet overnight pass (local display_tz)
    window: str = "03:00-05:00"
    window_new_per_loop: int = 8  # inside the window nothing else is busy: place faster
    # 10-01 overnight orders A2d: tickets in the long-shot markets the repeated-size seller hits, all of them
    # together sized at this % of BANKROLL, funded after the walls A2a-c (0 = off)
    seller_bankroll_pct: float = 0.0


@dataclass
class UnwindCfg:
    """10-01 pm strategy C(iv) + D: no fill is held to settlement by default."""
    enabled: bool = False
    live: bool = False
    net_pts: float = 20.0  # take the close at once when it realizes at least this much a share
    half_edge: bool = True  # ... or at least half of the edge captured at fill (FV - cost)
    rest_offset_pts: float = 1.0  # else rest the closing order at FV +/- this
    min_fv: float = 0.10  # resting closes only inside [min_fv, max_fv]; immediate closes at any FV
    max_fv: float = 0.90
    ttl_s: float = 900.0
    hold_markets: list = field(default_factory=list)  # market ids never unwound at all
    # Your legacy carry, {market_id: signed YES qty}: that much is held; anything caught on top of it
    # (same direction) is unwound like any other fill. An opposite-sign position is unwound in full.
    hold_qty: dict = field(default_factory=dict)
    # cost a share of each held quantity (YES cost for a YES long, NO cost for a NO long), so what is
    # caught on top is unwound at ITS cost, not the blend (10-01: RI R legacy NO at 0.97 + catch at 0.94)
    hold_cost: dict = field(default_factory=dict)
    # Your 10-01 17:2x cash rules: when free cash is below cash_floor_pct of bankroll, positions OUTSIDE
    # the wall markets close at ~FV: take any price within floor_take_pts of FV (at most 3 levels), else
    # rest the close at FV (not FV +/- rest_offset_pts). The wall markets keep their cycle closes.
    cash_floor_pct: float = 10.0
    # 10-01 evening restatement (B4): cash never sleeps. A position older than max_hold_s (its oldest open lot)
    # is sold at the best price on the other side, one resting level a clip, never more than
    # max_hold_safety_pts through FV. Exempt: unwind.hold_qty (the Senate-control pair) and lottery fills.
    max_hold_s: float = 0.0  # 0 = off
    max_hold_safety_pts: float = 15.0
    # markets sold at the best levels at once whatever their age (evening A1: the RI Senate position)
    sell_now: list = field(default_factory=list)
    # your 10-01 evening decision 3: no rule sells a lot below FV - global_floor_pts (a NO lot: no YES bought above
    # FV + it). Aged lots get ONE resting offer at max(FV, one tick inside the opposite wall), re-priced only when
    # FV moved, at most once per aged_reprice_s; lots that do not fill stay on the book (parked).
    global_floor_pts: float = 0.0  # 0 = off
    # 10-01 21:2x strategist decision 3: while free cash is under this % of bankroll at FV, every sniper lot gets
    # its exit offer now (no 60-min wait) at FV rounded in our favour, largest first, after the walls (0 = off)
    sniper_exit_free_cash_pct: float = 0.0
    # 10-01 overnight orders A1, controlled release: while free cash < release_free_cash_pct of bankroll and the
    # A2 wall set is not fully funded, sell held shares (any origin, any age) into resting bids at FV -
    # release_max_below_fv_pts or better, smallest giveaway first; the giveaway vs FV of ALL closes together
    # stays <= release_giveaway_budget per rolling hour (so the edge breaker cannot trip). 0 = off
    release_free_cash_pct: float = 0.0
    release_max_below_fv_pts: float = 2.0
    release_giveaway_budget: float = 700.0
    # 10-02 three-hour orders step 3, dead cash: stock not bought by the cheap side whose exit has rested
    # release_dead_hours+ without a fill (held that long, no fill in its market since) may be released down to FV -
    # release_dead_band_pts (others: release_max_below_fv_pts); the hour's budget is release_budget_frac of the
    # realized cash profit (platform books) of the previous release_budget_hours, between release_budget_min and
    # release_budget_max (release_budget_frac 0 = the fixed release_giveaway_budget)
    release_dead_hours: float = 6.0
    release_dead_band_pts: float = 0.0
    release_budget_frac: float = 0.0
    release_budget_hours: float = 3.0
    release_budget_min: float = 1200.0
    release_budget_max: float = 2000.0
    # amendment item 3 (10-02 pm, one book 4e): release_fast - the release runs whenever a fast-book bid is unfunded
    # (not on the free-cash share and the swept walls), for at most the cash the fast book lacks, and sells only the
    # slow book's stock (old wall, swept-take and unknown-origin lots in the lot ledger; never the cheap-side,
    # round-trip, flow-take or sniper stock)
    release_fast: bool = False
    release_min_cash: float = 250.0  # a release take frees at least this much cash (each costs a take and a cancel)
    # 10-03 early orders item 1 (doctrine: all capital in the fast book): liquidate the parked book - every position
    # not on the cheap side whose open lots are not fast-book lots (old walls, swept takes, sniper, unknown origin, the
    # fades incl. the RI band). From liq_start (ISO): at once, take orders closing it at FV - liq_take_pts or better;
    # what is left rests at FV - liq_step_start_pts, one liq_step_pts deeper every liq_step_s down to FV -
    # liq_step_max_pts, taking anything inside the current step; liq_special: per exchange {"take_max": YES price for a
    # NO position's buy-back at once, then a bid where dumps reach}. Stop line: liq_giveaway_stop of giveaway vs FV
    # (all liquidation fills) -> stop, alert. Outside the release budget and the general breaker. liq_sweep_s > 0: the
    # no-parking sweep (item 4) adds parked stock that appears later, every liq_sweep_s
    liq_start: str = ""
    liq_take_pts: float = 6.0
    liq_step_start_pts: float = 2.0
    liq_step_pts: float = 1.0
    liq_step_s: float = 900.0
    liq_step_max_pts: float = 10.0
    liq_giveaway_stop: float = 8000.0
    liq_at_once_s: float = 600.0
    liq_special: dict = field(default_factory=dict)
    liq_sweep_s: float = 0.0
    # 10-03 morning item 4: fast stock with no exit expected (its lots past the exit horizon, no expected-recovery price:
    # p = 0 at every price) - no forced sale: its close rests at FV (noexit_fv_close). While a cheap-side bid is
    # unfunded, it is sold into the book at FV - min(noexit_sell_pts, noexit_value_frac x its value) or better, as much
    # as the cheap side lacks, once a minute a market, inside what is left of the liquidation's liq_giveaway_stop line
    # (its giveaway counts there: unwind:liquidate-noexit). noexit_sell_pts 0 = no sale
    noexit_fv_close: bool = False
    noexit_sell_pts: float = 0.0
    noexit_value_frac: float = 0.25
    # 10-04 evening decisions item 6. noexit_first_bid: the rule sells only as much as the starved bid needs (the
    # best-ranked unfunded cheap-side bid, not the sum of them all), taking first the stock that gives away least (its
    # giveaway against FV for each unit of cash freed). noexit_rebid_h: after it sells in a market the cheap side does
    # not bid that contract there at or above the sale price for this many hours (kv 'noexit_sold'; 0 = off)
    noexit_first_bid: bool = False
    noexit_rebid_h: float = 0.0
    # 10-05 11:15 orders item 5 (deploy 172). noexit_min_cost: the rule sells only at the stock's cost or better (the
    # position's average cost a share). noexit_max_age_h: the shares of lots held this long with no exit expected are
    # never sold by the rule - they are listed for the strategist (heartbeat noexit_old); 0 = no age limit.
    noexit_min_cost: bool = False
    noexit_max_age_h: float = 0.0
    # 10-05 11:15 orders item 6 (deploy 173): bank gains do not apply to lots bought under this price (their side's
    # entry price a share): their shares are outside the sale and outside the trigger, and run to their rebound exit.
    # The rest of the position is tested and sold on its own shares and cost. 0 = every lot counts, as before.
    bank_min_entry: float = 0.0
    # 10-05 11:15 orders item 9 (deploy 176): exits rest through small fills. A cheap-side exit that rests at a price
    # that still stands is re-sized only when the size wanted differs from it by exit_resize_shares shares or
    # exit_resize_pct of it, whichever is larger; a smaller difference goes into a second small order beside it (the
    # second is re-sized as the difference changes; a cut it cannot take re-sizes the exit, as before). 0 = off.
    # exit_handover: the stock's exit covers the ladder's young shares until the ladder's own offer for the same shares
    # rests (research 18); the loop the offer is placed the two may rest together for those shares, the loop after the
    # stock's exit steps back.
    exit_resize_shares: float = 0.0
    exit_resize_pct: float = 5.0
    exit_handover: bool = False
    # 10-13 08:5x a (213, the 900 fix, flag 1): the stock's exit steps back only for the ladder's young shares that the
    # ladder's resting offers (touch:x) cover - exit_handover's coverage without its A3 allowance (A3 stays strict: never
    # more sells than shares held). Whatever took the ladder's offer away (A3, levels under cost, off its list, trims),
    # the shares keep an exit. False = as before: it steps back for every young share
    yield_resting: bool = False
    # 10-05 17:2x orders item 13 (deploy 177): in a dump market each of the cheap side's fills rests three exits, a third
    # of it at its cost x each of these (+11%, +18.5%, +30%: 0.150, 0.160, 0.175 on 0.135) through Engine.fixed_exits.
    # Empty = off
    dump_exit_mults: list = field(default_factory=list)
    # 10-06 11:1x orders (deploy 190): a dump market's own three multipliers in place of dump_exit_mults - {exchange:
    # [m1, m2, m3]} (1074 and 1066: +18.5%, +30%, +44%; 1077 keeps 177's). Empty = dump_exit_mults for every dump market
    dump_exit_mults_by: dict = field(default_factory=dict)
    # 10-09 22:0x item 3 (A54 joins): these dump markets' three exits are their own dumps' quartiles (A54's form): the
    # latest dump_exit_auto_n dumps of dump_exit_auto_shares+ in dump_exit_auto_days with 12 h behind them, each one's
    # highest print within 12 h over its low; the 25th / 50th / 75th percentiles of that gain are the multipliers.
    # Recomputed every dump_exit_auto_h (kv 'dump_exit_auto', logged); under dump_exit_auto_min dumps, dump_exit_mults_by
    # or dump_exit_mults as before. Empty = off
    dump_exit_auto: list = field(default_factory=list)
    dump_exit_auto_h: float = 12.0
    # 10-11 21:3x (the strategist's, with A3): the exits follow the stock - a market that leaves the dump list (its pin
    # removed, the tape's list dropping it) keeps its three exits on the lots the dump play bought while listed, at the
    # multiples in force when it left, until it is flat; leaving stops its entries only. A market 193 or a fixed exit
    # takes is theirs. kv 'dump_kept' (a first loop seeds the listed markets from kv 'dump_exit_auto'). False = as before
    dump_exit_follows_stock: bool = False
    dump_exit_auto_n: int = 50
    dump_exit_auto_min: int = 5
    dump_exit_auto_days: float = 7.0
    dump_exit_auto_shares: float = 20_000.0
    # 10-06 12:2x orders (deploy 193), the dead-cash rule, standing: a position whose exit has not filled in dead_cash_h
    # hours (held that long - its oldest open lot - and no closing fill in that time; dump-size stock under 177 and ticket
    # stock excepted; the plays' own books - the mid catcher's, coverage's, the standing ladder's - aside) rests one exit at
    # cost + 1 tick (its own contract's price, on the grid), sold into the book at once where the book pays that (as
    # Engine.fixed_exits does), and steps one tick toward that contract's best bid every dead_cash_step_h hours until it rests
    # at the best bid; it never crosses. No other close touches it (the ticket gate's). dead_cash_markets join now whatever
    # the test says; dead_cash_auto: every position the test finds joins too. Cap: while the book's positions dead_cash_h+
    # old pass dead_cash_cap_pct of the bankroll at bid at cost, the oldest step every dead_cash_step_fast_h instead.
    # State in kv 'dead_cash'; the heartbeat's dead_cash and locked (the locked-cash line). False = off
    dead_cash_on: bool = False
    dead_cash_auto: bool = True
    dead_cash_markets: list = field(default_factory=list)
    dead_cash_h: float = 24.0
    dead_cash_step_h: float = 2.0
    dead_cash_step_fast_h: float = 1.0
    dead_cash_cap_pct: float = 25.0
    # 10-07 08:5x orders A33, three changes to the rule's book, each off by default:
    # dead_cash_flip_out - a named market whose position changes sides counts as the rule's stock seen out (B, 10-06
    # 17:3x: 1076's ladder entries sold its fade stock and went 3,454 short, and the short rejoined the rule by name): it
    # leaves the rule and is marked done, so it joins again only by the 24 h test.
    dead_cash_flip_out: bool = False
    # dead_cash_dump_h - dump-size stock (a dump market's three exits a fill, 177) is outside the rule only for this many
    # hours after its last exit fill (with none, while its oldest open lot is younger); past them it is a position like any
    # other (named, or by the 24 h test with dead_cash_auto), and the rule's one exit replaces its three. 0 = always
    # outside, as before.
    dead_cash_dump_h: float = 0.0
    # dead_cash_mid_in - the mid catcher's lots are in the rule's scope: the rule and its 24 h test see the position with the
    # mid catcher's stock in it (the other plays' books stay aside), so its exit starts at cost + 1 tick and steps as the
    # rule does; in a market the rule holds, the mid catcher rests no exit of its own and its resting ones are cancelled.
    dead_cash_mid_in: bool = False
    # 10-08 08:3x orders A45: the pinned dump markets' stock in the rule (catcher.dump_pin) steps every dead_cash_pin_step_h
    # hours, and is left out of the cap's acceleration (dead_cash_cap_pct): it is never stepped hourly, nor counted in the
    # total that decides which others are. dead_cash_dump_h_by_market sets a market's own dead_cash_dump_h ({"1074": 72}).
    # 0 / {} = off
    dead_cash_pin_step_h: float = 0.0
    dead_cash_dump_h_by_market: dict = field(default_factory=dict)
    # 10-07 13:0x orders A37b: the plays whose stock is in the rule's scope by its tag - a market holding an open lot (on
    # the side held) whose origin starts with one of these joins the rule as a named market does, whatever its age, and
    # leaves when that stock is gone (the round trips: ["catcher:wall-r"]). Empty = off
    dead_cash_plays: list = field(default_factory=list)
    # 10-07 12:5x orders A36: dead_cash_step_gate - a position in the rule steps toward the best bid only while free cash is
    # under dead_cash_step_cash_pct of the bankroll at bid (the caps' base), or while its value at Kalshi (FV for YES held,
    # 1 - FV for NO) is under its cost; otherwise it rests at cost + 1 tick without stepping (its steps reset; it steps
    # again from there, a full dead_cash_step_h after the gate opens). Its cost: the position's average where the rule
    # holds the whole position, else (another play's stock aside there) the cost the rule recorded when it took it.
    # dead_cash_step_need_both: both conditions must hold instead of either. Each opening and closing is logged
    dead_cash_step_gate: bool = False
    dead_cash_step_cash_pct: float = 30.0
    dead_cash_step_need_both: bool = False
    # 10-07 14:1x orders A38, the buffer on the cash line: with dead_cash_step_cash_close_pct over dead_cash_step_cash_pct
    # the cash condition opens when free cash falls under dead_cash_step_cash_pct of the bankroll at bid and shuts only
    # once it is over dead_cash_step_cash_close_pct (20 and 25: it does not flap on one line). Its state is the book's
    # (kv 'dead_cash' cash_open), each opening and shutting logged once. 0 = the line alone, as A36 built it
    dead_cash_step_cash_close_pct: float = 0.0
    # 10-07 orders A43, the cash condition as A20's record reads it: with dead_cash_step_cash_cut_m over 0 the gate's cash
    # condition holds while a cheap-side bid or a ladder entry was cut by free cash within that many minutes (the sizing's
    # record, Engine._bid_cuts / _ladder_cuts, heartbeat bid_cuts: "by" free cash), in place of the percentage line
    # (dead_cash_step_cash_pct and _close_pct are then not read). The Kalshi condition is unchanged. The last cut's time is
    # the book's (kv 'dead_cash' cut_at, kept at most every 5 minutes while the cuts go on), each opening and shutting
    # logged once (heartbeat dead_cash cash_cond). 0 = the percentage line (A36, with A38's buffer)
    dead_cash_step_cash_cut_m: float = 0.0
    # 10-05 21:5x orders item A7, the ticket book (mechanism only; which markets and which side are the owner's): the
    # stock held in these markets is ticket stock - {exchange: the YES price of its one resting exit, or 0 for none}.
    # It is outside bank gains, the no-exit rule, the liquidation sweep, the recovery re-pricing and the work-out exits
    # (its closes are Engine.fixed_exits' alone); the reports list it (heartbeat tickets). Empty = off
    ticket_markets: dict = field(default_factory=dict)
    # 10-03 evening orders items 5-6, the strategist's orders for single markets. order_sales: [{exchange, min_px}] - the
    # stock there sold into the others' resting bids that fetch min_px or better a share (NO held: the YES asks at 1 -
    # min_px or under), one take a minute at most for order_sale_window_s from the first (unwind:cheap-order); the rest
    # keeps its exit. exit_at_reach: exchanges whose stock's one close rests where the opposite sweeps reach (NO held: the
    # YES bid where the dumps reach - the cheap side's entry level there; YES held: the ask where the buy sweeps reach),
    # past the FV floor (A4), no expected-recovery re-pricing
    order_sales: list = field(default_factory=list)
    order_sale_window_s: float = 600.0
    exit_at_reach: list = field(default_factory=list)
    # 10-05 orders item 6f (872's stock): {exchange: [[YES price, shares], ...]} - the stock held there (the mid catcher's
    # own lots aside) rests these offers and no other close (unwind:fixed*): what is held fills the highest price
    # first (a buy sweep takes the lowest first, so what is left is the higher offers'); NO held: YES bids, the lowest
    # price first. Not re-priced; Kalshi-move cancels (risk:news) and the self-cross and race guards still apply
    fixed_exits: dict = field(default_factory=dict)
    # 10-03 night item 8, bank gains: a fast-book position (cheap side, round trips, flow takes, the touch ladder - and
    # the bank_markets named, whatever opened them, checked first) whose full size walked down the others' resting book
    # fetches bank_gain_pct+ over its cost: every share that fetches cost x (1 + bank_gain_pct) or better is sold into
    # the book (unwind:cheap-bank; our own orders it would meet are cancelled first, a loop ahead), at most one take a
    # minute a market; then its cheap-side entry bid rests where the dumps reach (as an order sale's rebid) for
    # bank_rebid_hours. Checked every loop. 0 = off
    bank_gain_pct: float = 0.0
    # 10-05 orders item 4: the trigger for the cheap side's lots (lot_ledger origin catcher:wall-c* / floor:*); every
    # other fast-book lot (the ladder's, round trips, flow takes) and the bank_markets keep bank_gain_pct. A position
    # holding both triggers at the cost-weighted blend of its lots' triggers. 0 = bank_gain_pct for every lot
    bank_gain_cheap_pct: float = 0.0
    bank_markets: list = field(default_factory=list)
    bank_rebid_hours: float = 24.0
    # 10-04 add-on T2, keep a runner (A/B for bank_runner_hours from its first loop; odd exchange ids): the bank-gains take
    # sells two-thirds, the last third rests (bank:runner) at the 90th percentile of the market's rebound reach over 48 h
    # (2x cost with no data), never under the trigger line; after bank_runner_rest_h unfilled it goes back to the normal exit
    bank_runner: bool = False
    bank_runner_hours: float = 48.0
    bank_runner_rest_h: float = 12.0
    # 10-04 pm fix (Engine.admission): the platform admits a new opening order in a market only up to free cash less the
    # notional of our resting buy orders there - a NO stock's exit (a YES bid for the whole position) counts at its full
    # YES price, so where it is worth more than free cash every new NO buy is answered with no order. admission_dance:
    # where entries were refused that way within admission_refused_s and are worth admission_min_cash, the exit steps
    # aside - cancelled one loop, the entries placed the next, the exit back the loop after - at most once per
    # admission_cooldown_s a market; entries the platform refuses are not sent again for admission_backoff_s
    admission_dance: bool = False
    admission_refused_s: float = 180.0
    admission_backoff_s: float = 600.0
    admission_cooldown_s: float = 1800.0
    admission_min_cash: float = 500.0
    # 10-02 four-day orders item 5: a position a fade opened (FV <= buyback_fv_lo or >= buyback_fv_hi, on the fade
    # side) rests ONE closing order for the full size held at FV or within one tick of it
    buyback_fv_lo: float = 0.0  # 0 = off
    buyback_fv_hi: float = 1.0
    buyback_max_pts: float = 2.0  # 6c: the buy-back bids for the side we are short at FV + this or lower
    # 10-02 orders after R1-R4, item 1: a lot from a wall, a fade or a take closes where the opposite sweeps
    # typically reach (the wall fit's other side) when that locks >= reach_min_lock a share over its entry;
    # else it keeps its current exit. Item 2: such closes do not count in the edge breaker. 0 = off
    reach_min_lock: float = 0.0
    aged_reprice_s: float = 600.0
    # 10-01 17:50 (A2): a parked catch in a one-directional wall market (or listed here) is sold at once
    # into the other side when that realizes at least -parked_exit_pts a share; keep_parked: never
    parked_exit_markets: list = field(default_factory=list)
    keep_parked: list = field(default_factory=list)
    parked_exit_pts: float = 1.0
    floor_take_pts: float = 1.0


def held_excess(position: float, held: float) -> float:
    """The part of `position` beyond a held legacy quantity (same direction); all of it otherwise."""
    if held and position * held > 0:
        return 0.0 if abs(position) <= abs(held) + 1e-9 else position - held
    return position


@dataclass
class TakerCfg:
    enabled: bool = True
    t_pts: float = 4.0
    stale_extra_pts: float = 4.0  # stale FV: threshold becomes t + this
    low_conf_extra_pts: float = 2.0
    max_depth_levels: int = 3  # never sweep more than this many price levels
    ioc_ttl_s: float = 10.0  # expiry on take orders so leftovers do not rest
    counterfactual_t_pts: float = 2.0  # also LOG (never send) what the taker would do at this t; 0 = off
    # evening restatement B8: take only mispricings that can be closed near FV - the book must straddle FV: for a
    # buy, the best bid of others within closable_pts under FV; for a sale, the best offer within closable_pts
    # over it (10-01 19:1x: Iowa Gov D traded 6+ pts under Kalshi on both sides; buys there could not be closed)
    closable_pts: float = 0.0  # 0 = off
    # Only take where FV is inside [min_fv, max_fv] (normal mode): no new near-certain carry positions.
    min_fv: float = 0.0
    max_fv: float = 1.0
    # false = the engine's loop takes nothing: the realtime sniper (`sigcup sniper --live`) takes instead,
    # and both taking would double up on the same books. Election night ignores it unless
    # [sniper] election_night = true (the sniper is off that night otherwise, so the engine takes).
    engine_enabled: bool = True


@dataclass
class SniperCfg:
    """Realtime sniper (`sigcup sniper`): the taker, run on every pushed order book within ~1 s instead of
    on the engine's 30-90 s REST view. Same thresholds, FV band, depth and caps as [taker] / [risk]."""
    enabled: bool = True  # the process idles (heartbeat "disabled") when false
    live: bool = False  # PAPER unless this AND trading.live are true AND the process runs with --live
    election_night: bool = False  # off in election-night mode unless this is true
    cooldown_s: float = 20.0  # after a take, leave that exchange alone this long or until positions are re-read
    fv_refresh_s: float = 10.0  # FVs from the poller's Kalshi quotes (and a re-check of every held book)
    account_refresh_s: float = 15.0  # positions + open orders (live: API reads under the sniper's read share)
    max_takes_per_min: int = 6  # on top of the write share (tournament.ratelimit.writes_per_min.sniper)
    # 10-01 21:2x strategist decision (walls get cash first): takes that add exposure only while free cash is
    # above min_free_cash_pct of bankroll at FV and (require_walls_full) the engine funded every wall level;
    # open sniper inventory at cost never above max_inventory_pct of bankroll. Closing takes always allowed.
    min_free_cash_pct: float = 0.0  # 0 = off
    require_walls_full: bool = False
    max_inventory_pct: float = 0.0  # 0 = off
    allow_new_takes: bool = True  # 10-02 four-day orders item 6: false = closing takes only
    # 10-04: books from the tournament's markets channel (one channel) instead of one channel a market; a quiet channel
    # (10 min) falls back to the per-market channels in-process (alerted)
    tournament_channel: bool = False
    # 10-04 morning item 5: on a revision gap, hold up to this long for the missing batch before the REST resync (0 = at once)
    gap_wait_s: float = 0.0
    # 10-04 phase 2: the touch ladder's fast exits - on each account read, the shares the ladder's entry orders lost since
    # the last one (at most what the position moved) are offered at once from here (the engine's exit price rule and
    # guards), without waiting for the engine loop; at most fast_exits_per_min placements a minute
    ladder_fast_exits: bool = False
    fast_exits_per_min: int = 6


@dataclass
class PairsCfg:
    enabled: bool = True
    m_pts: float = 2.0
    allow_buy_all_nonexhaustive: bool = False
    ioc_ttl_s: float = 10.0
    max_sets_per_race: int = 100_000
    # Legs do not fill atomically; a leg left alone must not be a bad trade on its own.
    min_leg_edge_pts: float = -1.0


@dataclass
class ElectionNightCfg:
    # 10-05 22:2x orders item A13, the call-to-bid path (sigcup/callbids.py; election-night mode only): a race at
    # call_bid_level in the results status file -> its losing side's openings cancelled, the winner's YES bid at Kalshi
    # less call_bid_pts, call_bid_pct of bankroll each inside free cash, the bids' stock offered at call_exit_px. Off = False
    call_bids_on: bool = False
    call_bid_level: int = 4
    call_bid_pts: list = field(default_factory=lambda: [10.0, 15.0, 25.0])
    call_bid_pct: float = 2.0
    call_exit_px: float = 0.97
    results_status: str = "data/reports/results_status.json"
    t_pts: float = 1.5
    size_cap_pct: float = 15.0
    max_orders_per_min: int = 20
    kalshi_poll_s: float = 5.0
    called_hi: float = 0.95
    called_lo: float = 0.05
    called_confirm_polls: int = 2
    snap_hi: float = 0.99  # already-outside-the-band markets count as called once they reach this
    snap_lo: float = 0.01
    called_fv_hi: float = 0.99
    called_fv_lo: float = 0.01
    sweep_limit_hi: float = 0.97  # after a YES call, buy anything offered up to this price
    sweep_limit_lo: float = 0.03  # after a NO call, sell anything bid down to this price
    loop_interval_s: float = 5.0  # engine loop on election night (normal: trading.loop_interval_s)
    tops_max_age_s: float = 5.0  # engine fetches top of book itself when the shared snapshot is older
    observe_depth_reads: int = 0  # observer leaves the read budget to the engine on election night


@dataclass
class RiskCfg:
    market_cap_pct: float = 5.0
    # 10-04 evening decisions item 5. cap_base_bid: every position cap reads the bankroll at bid for our size - cash
    # plus each position walked down the others' resting orders (our own excluded; past the depth 0, as the headline
    # figure) - not the figure at Kalshi's prices. The safety rules keep that figure: the daily-loss pause, the brake,
    # the edge breaker, the flow tripwire, the ladder's tripwires and score switch (and a ladder market's cap stays a
    # point under its tripwire). cap_base_ema: the weight of the newest reading in the smoothed base (a thin book must
    # not jerk the caps)
    cap_base_bid: bool = False
    cap_base_ema: float = 0.3
    # 10-05 11:1x orders item 1a (it reverses the 10-04 order that safety rules keep their bases): every line that is a
    # percentage of bankroll reads the bankroll at bid for our size - the caps' base above - not the bankroll at Kalshi's
    # prices: the cash floor and the sniper-exit cash line, the release's cash line, the flow takes' tripwire, the brake,
    # the ladder's tripwires and backstop, the mid catcher's tripwires. The daily-loss pause keeps its own valuation.
    safety_base_bid: bool = False
    # 10-10 13:5x item 3 (the strategist): cap_base_top_when_stale - the caps' base and the heartbeat's at-bid figure
    # (cap_base.bid) fall back to the top of book - every position at the best bid (YES) or 1 - the best ask (NO), ours
    # included, as B's guard reads it - whenever the depth is older than stale_depth_s on stale_depth_markets or more open
    # markets (the book feed silent: a position whose stale depth no longer matches its top counts 0 on the walk). Logged
    # with both figures when it starts (then every 5 minutes) and when it ends; heartbeat cap_base.stale. The smoothing is
    # unchanged. Off: the walk down the depth always, as before
    cap_base_top_when_stale: bool = False
    stale_depth_s: float = 60.0
    stale_depth_markets: int = 50
    kelly_fraction: float = 0.25
    max_daily_loss_pct: float = 5.0  # of start-of-day bankroll; breach pauses all new orders
    # 10-01 19:17: one inconsistent reading paused everything; a breach must be seen again >= this later
    daily_loss_confirm_s: float = 30.0
    # your 10-01 evening decision 2b: execution-edge breaker. Edge at fill = (FV - price) x shares for buys,
    # (price - FV) x shares for sells, FV at the fill. If the rolling edge_window_s sum drops below edge_breaker,
    # cancel everything and halt (the daily pause), logging the offending fills. It never sells. 0 = off.
    edge_breaker: float = 0.0
    # 10-11 21:1x (the strategist's item 1, kit 208): a platform 5xx to the fail-closed tournament-wide cancel-all (open
    # orders unreadable, or a pause) is tried again cancel_all_5xx_retries times, cancel_all_retry_s apart, each try
    # logged; where every try is refused with a 5xx while the orders are unreadable, the engine halts as the breaker does
    # (the day's pause, a breaker-trip line: HALT and BREAKER pushed) and tries the cancel-all each loop until it is
    # confirmed. No rule changes. 0 = as before (one try a loop, the next loop again)
    cancel_all_5xx_retries: int = 0
    cancel_all_retry_s: float = 10.0
    # 10-02 before-leaving orders item 1: the daily-loss pause's readings (the day's opening one and every live one)
    # value the cheap-side stock at cost, not at FV (its loss is bounded by the cost cap; at FV it could trip the
    # pause and cancel its own exits). Reports keep the bankroll at true FV
    cheap_at_cost_for_pause: bool = False
    # 10-02 add-on item 2, race-sum guard: within one race, our own resting YES bids across its party legs sum to
    # <= race_bid_sum_max and our own resting YES offers to >= race_ask_sum_min (public arbitrage bots hit every
    # leg at once when a race's best bids sum to 1.005+). 0 = off
    race_bid_sum_max: float = 0.0
    race_ask_sum_min: float = 0.0
    # 10-03 night item 2: the race guard counts only orders that open or add to a position; closes of stock we hold
    # (offers from YES held, buy-backs for NO held: unwind*, the ladder's exits, risk) are neither counted nor dropped
    race_closes_exempt: bool = False
    # 10-05 21:4x orders item A1: which order the race guard holds back when it must choose (its lines unchanged). On:
    # it keeps first the dump-size bid (the cheap side's entry in a market on the dump list), then coverage's, then the
    # mid catcher's, then the rest by the present rule (the least edge per cash at FV goes first); each order held back
    # is logged with the one kept. False = the present order (coverage goes first, then the least edge per cash)
    race_keep_priority: bool = False
    edge_window_s: float = 3600.0
    edge_check_s: float = 60.0
    edge_breaker_since: str = ""  # ISO time: fills before it are not counted (the breaker's activation)
    # fills feed outage (10-02 17:23 CT: GET /portfolio/fills froze, GET /orders stayed live): the feed counts as frozen
    # while our own fills rebuilt from our orders (own_fills) run this many seconds past its newest; those then feed
    # the edge breaker (and everything that reads fill_edges). 0 = off
    fills_stale_s: float = 600.0
    # 10-07 08:5x orders A33 (B's 1027 at 03:37: a re-placed ladder exit of 2,134 went out sized from a position read
    # before two 558-share fills and sold 1,116 past the stock; the executor's fill check reads the platform's fills feed,
    # which missed 30 of the 32 fills that fill_edges holds). exit_fill_net: every close the executor places (A3's closes:
    # unwind*, the ladder's exits, the plays' own exits) is re-sized from the position as read net of the closing fills
    # booked in fill_edges since that read (fills from exit_fill_net_margin_s before it): the market's new closes shrink by
    # that many shares, the least important first (A3's order), and one left under min_order_qty goes (what it replaced
    # is cancelled anyway). The booking is topped up first - one read of the newest 100 fills into fill_edges, as the
    # edge check books them - at most once each exit_fill_net_book_s (0 = no top-up: fill_edges as last booked). False = off
    exit_fill_net: bool = False
    exit_fill_net_book_s: float = 10.0
    exit_fill_net_margin_s: float = 2.0
    # 10-07 08:5x orders A33 (B's 995 at 05:37-05:54: the self-cross guard held a re-priced exit back and still cancelled
    # the 0.150 exit it replaced, leaving 0.7-1.1k of 7.0k in exits for 17 minutes). self_cross_keep: a quote the guard
    # holds back no longer cancels the order it would replace - as a held-back take already keeps the room A3 made for
    # it - unless that order is larger than the quote (the loop's caps sized the quote): that one is cancelled as before.
    # False = off
    self_cross_keep: bool = False
    # 10-13 08:5x a (213, the 900 fix, flag 2): A3 keeps the ladder's exit over unwind's stand-in. The stand-in - the
    # closes unwind places for a market's stock itself (unwind, unwind:cheap*, :buyback, :reach; unwind:aged already 16)
    # - ranks over the ladder's exits (touch:x, 5) in A3's order (and A33's re-size): with both resting over the shares
    # held, unwind's ask goes and the ladder's stays; and a new ladder exit takes its room from those resting asks before
    # it is cut. unwind:exit (3), unwind:release (1) and the engine's named exits under the unwind tag (the strategist's
    # fixed exits - 10-05 item 6f -, floor3x, monster, liquidate, workout) keep their place over the ladder's, as before.
    # False = as before (unwind's closes rank 4 under the ladder's 5; new orders cut first)
    a3_ladder_exit_kept: bool = False
    # 10-03 early orders item 5: the flow takes leave the general breaker for their own tripwire - their fills over the
    # last hour (fill record) above their hourly limit + flow_tripwire_pts of bankroll -> halt (pause for the day)
    # and alert. 0 = off (flow takes stay in the general breaker)
    flow_tripwire_pts: float = 0.0
    max_order_qty: int = 50_000
    min_order_qty: int = 1
    stop_file: str = "STOP"
    cancel_all_on_stop: bool = True
    day_boundary_tz: str = "America/Chicago"
    max_total_exposure_pct: float = 100.0  # sum over markets of worst-case loss
    # 10-01 17:50 (A4): the portfolio budget is the free cash (less what resting orders would use), not a share
    # of bankroll: positions are already paid for, and the platform refuses or closes what it cannot fund
    budget_from_free_cash: bool = True


@dataclass
class ObserveCfg:
    start_at: str = "2026-10-01T11:00:00-05:00"
    book_interval_s: float = 30.0
    leaderboard_interval_s: float = 300.0
    portfolio_interval_s: float = 300.0
    market_refresh_s: float = 1800.0
    depth: int = 20
    depth_reads_per_cycle: int = 10  # 3 tops + 10 depth per 30 s cycle ~= 26 reads/min (share 30)
    leaderboard_pages: int = 1
    # 10-08 22:1x orders A60 (A59's trims): the tape's candle cycle in minutes (tools/tape_rest.py; its --cycle-min, when
    # given, wins) - each market's 1-minute candles read again every tape_cycle_min, a market with a sweep minute every
    # half of it. 10 = as built
    tape_cycle_min: float = 10.0
    # 10-04: the realtime process's books from the tournament's markets channel (one channel) instead of one a market; a
    # quiet channel (10 min) falls back to the per-market channels in-process (alerted)
    rt_tournament_channel: bool = False
    # 10-04 morning item 5: on a revision gap, hold up to this long for the missing batch before the REST resync (0 = at once)
    rt_gap_wait_s: float = 0.0


@dataclass
class Config:
    general: GeneralCfg = field(default_factory=GeneralCfg)
    schedule: ScheduleCfg = field(default_factory=ScheduleCfg)
    tournament: TournamentCfg = field(default_factory=TournamentCfg)
    kalshi: KalshiCfg = field(default_factory=KalshiCfg)
    trading: TradingCfg = field(default_factory=TradingCfg)
    fv: FvCfg = field(default_factory=FvCfg)
    maker: MakerCfg = field(default_factory=MakerCfg)
    catcher: CatcherCfg = field(default_factory=CatcherCfg)
    unwind: UnwindCfg = field(default_factory=UnwindCfg)
    lottery: LotteryCfg = field(default_factory=LotteryCfg)
    taker: TakerCfg = field(default_factory=TakerCfg)
    sniper: SniperCfg = field(default_factory=SniperCfg)
    pairs: PairsCfg = field(default_factory=PairsCfg)
    election_night: ElectionNightCfg = field(default_factory=ElectionNightCfg)
    risk: RiskCfg = field(default_factory=RiskCfg)
    observe: ObserveCfg = field(default_factory=ObserveCfg)
    source_path: str = ""

    def path(self, rel: str) -> Path:
        """Resolve a config path relative to the project root."""
        p = Path(rel).expanduser()
        return p if p.is_absolute() else PROJECT_ROOT / p

    @property
    def is_election_night(self) -> bool:
        return self.trading.mode == "election_night"


def _build(cls: type, data: dict[str, Any], where: str) -> Any:
    kwargs: dict[str, Any] = {}
    known = {f.name: f for f in dataclasses.fields(cls)}
    for key, value in data.items():
        if key not in known:
            raise ConfigError(f"unknown config key [{where}].{key}")
        f = known[key]
        default = f.default_factory() if f.default_factory is not dataclasses.MISSING else f.default  # type: ignore[misc]
        if dataclasses.is_dataclass(default) and isinstance(value, dict):
            kwargs[key] = _build(type(default), value, f"{where}.{key}")
        else:
            kwargs[key] = value
    return cls(**kwargs)


def write_shares_in_use(cfg: Config) -> dict[str, float]:
    """The write shares that can actually be spent. A paper sniper places nothing (its only write is one realtime
    token every 3 h), so its share counts once [sniper] live = true: the defaults stay valid, and switching the
    sniper live forces the engine's share down to make room (DECISIONS #145)."""
    shares = dict(cfg.tournament.ratelimit.writes_per_min)
    if not cfg.sniper.live:
        shares.pop("sniper", None)
    return shares


def validate(cfg: Config) -> list[str]:
    """Raise on hard violations; return soft warnings."""
    warnings: list[str] = []
    if cfg.kalshi.requests_per_second > KALSHI_MAX_RPS:
        raise ConfigError(
            f"kalshi.requests_per_second={cfg.kalshi.requests_per_second} exceeds the hard cap of {KALSHI_MAX_RPS}"
        )
    if cfg.kalshi.requests_per_second <= 0:
        raise ConfigError("kalshi.requests_per_second must be > 0")
    if cfg.trading.mode not in ("normal", "election_night"):
        raise ConfigError(f"trading.mode must be 'normal' or 'election_night', got {cfg.trading.mode!r}")
    if cfg.general.host_role not in ("laptop", "vps"):
        raise ConfigError("general.host_role must be 'laptop' or 'vps'")
    rl = cfg.tournament.ratelimit
    # every read also takes a token from the key-wide bucket, so that bucket is the guarantee: the per-process shares
    # may sum above the server limit (10-02 add-on item 4: the tape's share), the key-wide budget may not
    if rl.global_reads_per_min > 100:
        raise ConfigError("tournament.ratelimit.global_reads_per_min exceeds the server limit of 100/min")
    if sum(rl.reads_per_min.values()) > 100 and rl.global_reads_per_min >= 100:
        raise ConfigError("tournament.ratelimit.reads_per_min shares exceed the server limit of 100/min")
    writes = write_shares_in_use(cfg)
    if sum(writes.values()) > 30:
        hint = (" ([sniper] live = true counts the sniper's share: lower the engine's to 14)"
                if "sniper" in writes else "")
        raise ConfigError(f"tournament.ratelimit.writes_per_min shares exceed the server limit of 30/min{hint}")
    if cfg.sniper.live:
        if sum(writes.values()) > rl.global_writes_per_min:
            warnings.append(f"write shares sum to {sum(writes.values()):g}/min with the sniper live, above the key-wide "
                            f"{rl.global_writes_per_min:g}: processes will wait on each other (set engine = 14)")
        if cfg.taker.engine_enabled:
            warnings.append("[sniper] live = true but [taker] engine_enabled = true: the engine would take the same "
                            "books, so `sniper --live` refuses to start")
    defaults = Config()
    for sect, name in (("maker", "s_pts"), ("taker", "t_pts"), ("pairs", "m_pts"), ("risk", "market_cap_pct")):
        v, d = getattr(getattr(cfg, sect), name), getattr(getattr(defaults, sect), name)
        if v != d:
            warnings.append(f"[{sect}].{name}={v} differs from the brief's default {d}")
    if cfg.trading.live:
        warnings.append("LIVE=true: orders WILL be sent to the tournament")
    return warnings


def load_config(path: str | os.PathLike[str] | None = None, *, overrides: dict[str, Any] | None = None) -> Config:
    """Load config.toml (or `path`). A missing file yields pure defaults (paper mode)."""
    p = Path(path) if path else Path(os.environ.get("SIGCUP_CONFIG", DEFAULT_CONFIG_PATH))
    data: dict[str, Any] = {}
    if p.exists():
        with open(p, "rb") as fh:
            data = tomllib.load(fh)
    if overrides:
        data = _deep_merge(data, overrides)
    cfg = _build(Config, data, "root")
    cfg.source_path = str(p) if p.exists() else ""
    validate(cfg)
    return cfg


def _deep_merge(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    out = dict(a)
    for k, v in b.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out
