# SIG Predictions Cup 2026: an automated prediction-market trading system

An automated trading system built for the Susquehanna (SIG) Predictions Cup 2026, and run live through it: a
five-week simulated prediction-market tournament on the 2026 U.S. midterm elections, with about 1,800 entrants.
The system priced every market against a real-money reference market, traded through the tournament's API under
hard risk limits, and ran election night and the close on its own.

**Result:** the liquidity-provision strategy was the account's profit center and the system ran the final night and
the close without manual intervention. It finished 37th of ~1,970, up 106.0k SUSQies on a 100k start over 14,995
trades, short of its top-20 target because of one oversized early long-shot position.

Python 3.11+, SQLite (WAL, shared by several processes), httpx, websockets, systemd on a small Linux VPS.

---

## What it was

The SIG Predictions Cup 2026 ran from October 1 to November 4, 2026. Each entrant traded a simulated bankroll in
binary markets: will a party win a given House, Senate or Governor race, or control a chamber? There were 237
markets, and each paid 1.00 or 0 at the result. Prices were probabilities on a 0.005 grid. Trading ran through a
REST API with per-key rate limits, plus a realtime order-book feed. The score was the account's value once the
markets settled.

## How it was run

The system was built and operated with **Claude Code**, as a small team of sessions with written roles:

- **A strategist** made the decisions, on **four daily status cycles**.
- **A hub session** kept the ledger: each cycle's status, every decision and every hand-off.
- **Worker sessions** each had one job: **the engine** (code and tests), **ops** (the server, deploys and the
  numbers), **research**, and **review**.
- **Written pre-commits** governed all of it. Every switch the system might need was written down before it was
  needed, with its test, its threshold, its action, its rollback and who may apply it. Examples are the loss lines
  on election night and the two kill switches at the close. The hub could therefore act alone, and election night
  ran with the strategist away from the keyboard.

Every change to the live engine went through the same gate:

1. A **chained replay** of the engine's planning against the last hour of recorded books and trades
   (`tools/replay_check.py`). Nothing is sent; any rule violation exits non-zero.
2. A **deploy** that backs up the config and the code it replaces, applies the change, checks that the edit landed,
   restarts the engine and logs one line (`deploy/server/deploy_night.sh`).
3. A **timed watch** (15 minutes).
4. A **named rollback**, ready before the deploy (`deploy/server/rollback_d.sh`).

## Strategies

Every tournament market is mapped to the matching [Kalshi](https://kalshi.com) market (same race, same party). Its
fair value is Kalshi's mid, flipped into the tournament market's YES space where needed. Confidence drops when
Kalshi's spread is wide or its quote is stale (`sigcup/fv.py`, `sigcup/mapping.py`). Every strategy below quotes or
trades against that fair value.

- **Liquidity provision: "catcher walls" (the profit center).** Some participants periodically dumped large
  positions by sweeping a whole side of the book. The engine kept resting bids far from fair value, sized to the
  sweeps it had measured, and stepped one tick inside other participants' large resting orders, so a forced
  seller's sweep reached it first. Each catch was then exited on laddered offers at three prices, set from that
  market's own dump history (`sigcup/strategies/catcher.py`, `sigcup/strategies/unwind.py`,
  `tools/sweepers.py`, `tools/wall_fit.py`).
- **Market making and ladders.** Two-sided quotes around fair value, skewed by inventory, plus small resting
  levels deeper in the book (`sigcup/strategies/maker.py`, `ladder.py`, `sigcup/standing.py`).
- **Taking.** The engine lifted offers below fair value minus a threshold and hit bids above fair value plus it. A
  separate realtime **sniper** did the same on every pushed order book, within about a second
  (`sigcup/strategies/taker.py`, `sigcup/sniper.py`).
- **Pairs.** Cross-market arbitrage between the two party markets of one race: buy both YES sides when the offers
  sum to less than 1 by a set margin, and sell both when the bids sum to more than 1 by it. On election night this
  became paired positions around race calls (`sigcup/strategies/pairs.py`).
- **Election night.** A mode switch: Kalshi was polled every 5 seconds and called races were pinned. A results
  pipeline read official state results pages, AP calls on pages it was allowed to read, and its own projection from
  returns. It ran in shadow first, and was rehearsed on synthetic nights and on Brazil's live public count in
  October (`sigcup/strategies/election_night.py`, `sigcup/results/`, `tools/rehearse_results.py`).
- **Long shots.** Small bids at a fraction of fair value in unlikely outcomes (`sigcup/strategies/lottery.py`).
  One early long-shot position was built far larger than its exit could carry, and it is the main lesson below
  (`sigcup/holdplay.py`).

## Risk limits

- **Paper by default.** Trading live needs two independent switches: `trading.live = true` in the config, and
  `--live` on the service. Setting one never starts an automated live engine.
- **Kill switch.** A `STOP` file (`python -m sigcup stop`) cancels every resting order and halts within one loop. A
  daily loss line pauses trading until the next day or a manual resume.
- **Position size.** A per-market cap on capital at risk (5% of bankroll by default, 15% on election night), quarter
  Kelly sizing, a cap on total exposure, a per-race cash-at-risk cap for the catchers, and a maximum order size
  (`sigcup/risk.py`).
- **Rate.** The platform allowed 100 reads and 30 writes per minute per key, and a 429 cost a 60-second penalty.
  Every process draws from shared SQLite token buckets, each with its own share under a key-wide ceiling
  (`sigcup/ratelimit.py`). The Kalshi client is read-only (it has no order code) and is held to 1 request a second.
- **Dead-man's switch.** Every resting quote carries an expiry, and takes expire within seconds.
- **Conduct.** No manipulation, no self-trading, no scraping.
- **Measurement.** The real-world reference price was kept as a column beside the platform's own marks, never as a
  cut. The scoreboard was settled cash (what positions pay at the result), not mark-to-market.
- **Ops alerts.** Halts, breaker trips, services down and free cash at zero go to a phone (`tools/alerts.py`).

## Lessons

What went wrong, and the rule each failure turns into. Ranked, most important first.

1. **Size every long shot to its exit, not its thesis.** The one large loss was a long-shot position accumulated
   for a scenario that the plan retired halfway through. The position was never re-cut, and the last of it never
   found a bid above its cost. Rule: no YES under 0.10 above 5% of the bankroll at cost without a replayed sell path (that
   market's own fill history for the exits) in hand first, and when the goal changes, the positions are re-cut the
   same day.
2. **The score is settled cash.** Run the "settled at the reference market's result" figure from day 1, beside the
   board, and use it in every status and every decision. Here it started in week four.
3. **Build the earner first.** The liquidity-provision play made the money but launched after the exotic plays. It
   should be day 1's deploy in every market, sized by observed dump depth. New plays wait on its numbers.
4. **One owner per position.** On election night, positions opened by one rule were closed by another against a
   price that was moving toward the call. A lot opened by rule X is closed only by rule X, or by a named hand-off.
5. **A race "call" is a data-feed event, not a price.** A price of 0.97 is not a call. If the feed has no calls,
   adding to a race is off.
6. **Reconcile fills to positions every day,** market by market, and treat a frozen fills feed as a halt condition
   for the plays that depend on it.
7. **No cash goes out the door before the record keeping is live.** The first day traded before the fills feed
   existed.
8. **Keep the honest-odds habit:** values at the bid and at cost side by side, the reference market as a column,
   never the board's marks alone.
9. **Ops floors are rules, not advice.** Memory, disk, free cash and alerts each get a pre-commit (test, threshold,
   action, rollback, who) before launch.
10. **Keep the structure.** The hub, the four cycles, the pre-commits and the replay / watch / rollback gate are why
    the final night ran clean with no one at the keyboard.

## The code

```
sigcup/                 the engine (python -m sigcup <command>)
  engine.py             the strategy loop: state -> fair values -> strategies -> intents -> executor
  executor.py           paper executor (default) and live executor (batched writes, per-loop write budget)
  strategies/           maker, taker, pairs, ladder, catcher, unwind, lottery, election night
  sniper.py             realtime taker on pushed order books
  risk.py ratelimit.py  sizing, caps, daily loss pause, kill switch; cross-process token buckets
  fv.py mapping.py      Kalshi-anchored fair value; tournament market -> Kalshi market matching
  kalshi/               read-only Kalshi market-data reader and poller
  tournament/           API client, models, realtime feed, record/replay, and an in-memory exchange simulator
  results/              election-night results pipeline (official pages, AP calls, own projection, consolidation)
  operator/             status, report and a one-screen terminal console
  observe.py db.py      the recorder; shared SQLite state
tests/                  ~990 offline tests (the network is blocked in every test)
tools/                  the operational tools kept (below)
deploy/                 systemd units, the VPS installer, and the deploy / rollback scripts
config.example.toml     every setting, with its default and what it does
```

### The tools, and why each stays

The original repository held several hundred one-off scripts. These are the ones a reader would actually use:

| Tool | Why it stays |
|---|---|
| `replay_check.py` | The pre-deploy gate: replays the engine's planning over recorded data (`--chain N` chains steps) and fails on any rule violation. |
| `tape_rest.py` | Records the trade tape (`sigcup-tape.service`); replays and sweep measurements run on it. |
| `tape_backfill.py` | Fills gaps in the tape after feed outages (`sigcup-tape-backfill.timer`), so replay data stays whole. |
| `sweepers.py` | Measures forced sellers: their sweeps, what they lose, what they have left. This is the measurement that found the profit center. |
| `wall_fit.py` | Fits where each market's catcher walls should rest from the last 24 h of sweeps; the engine reads it via `catcher.wall_fit_file`. |
| `news_moves.py` | Measures how stale resting orders get after a reference-market move: the case for the sniper, measured before it was built. |
| `flags.py` | Flags orphans, duplicate orders, 429s, closures the platform made and missed sweeps (`sigcup-flags.timer`). |
| `alerts.py` | Phone alerts: halts, breaker trips, services down, free cash at zero (`sigcup-alerts.timer`). |
| `env_sync.py` | Applies owner settings from the root-only env file without a restart (`sigcup-envsync.path`), which is how a pre-committed switch is flipped live. |
| `tune.py` | The bounded tuning loop: adjusts ladder sizes only inside configured limits, and logs every change. |
| `rehearse_results.py` | Replays a synthetic or recorded election night through the results pipeline, which is how the night was rehearsed. |

Docstrings across the code cite dated orders and internal write-ups (for example "10-05 orders item A3", or a
`docs/` report). Those are the project's working records and are not part of this repository.

## Run it

The tournament closed on 2026-11-04 and its API is no longer live. Commands that talk to the platform need a new
venue: `sigcup/tournament/client.py` is the one place to adapt. Kalshi's public market data needs no key.

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt    # includes cryptography, which signs Kalshi reads when a key is set
pytest                             # offline; see "Tests" below

python -m sigcup init              # config.toml from config.example.toml (config.toml is gitignored)
python -m sigcup check             # pre-flight: config, key, tournament id, mapping, Kalshi -> READY?
python -m sigcup kalshi discover   # find the reference markets
python -m sigcup map               # build data/mapping.csv (tournament market -> Kalshi ticker)
python -m sigcup kalshi poll       # keep reference prices fresh
python -m sigcup observe           # the recorder: order books every 30 s, the account, the board
python -m sigcup run               # the engine: PAPER unless trading.live = true and --live
python -m sigcup status            # or: python -m sigcup tui
python -m sigcup stop --reason "..."   # kill switch (resume: python -m sigcup resume)
```

The API key goes in `config.toml`, in a file it names, or in `SIGCUP_API_KEY`; never in the repository.

**Tests.** The whole suite runs offline: 832 pass. 157 tests need platform data that is not in this repository,
and they skip without it:

- **151 need the recorded captures in `tests/fixtures/`** (the platform's market list and pre-open books, and
  Kalshi's race events), from which they build a simulated tournament. They are in `test_review_regressions.py`,
  `test_sniper.py`, `test_operator.py`, `test_mapping.py`, `test_e2e_paper.py`, `test_sig_targeting.py`,
  `test_fast_exits.py`, `test_batches.py` and `test_election_night_e2e.py`, plus a few in `test_ladder.py`,
  `test_catcher_unwind.py`, `test_a60_1009.py`, `test_a35_1007.py`, `test_b195_1006.py`, `test_a33_1007.py` and
  `test_morning_rehearsal.py`.
- **6 need the market map, `data/mapping.csv`**: in `test_results_calls.py`, `test_results_proto.py` and
  `test_results_night.py`.

To run them, put your own captures in `tests/fixtures/` (the three files `sigcup/demo.py` loads) and build
`data/mapping.csv` with `python -m sigcup map`.

**On a server** (Ubuntu 24.04 or Debian 12):

```bash
bash deploy/push_to_vps.sh user@your-host     # copies the project and runs deploy/install.sh there
sudo bash deploy/install.sh --enable-engine   # services as user sigcup in /opt/sigcup; runs the tests first
```

Secrets live in a root-only env file on the server, read by systemd. The installer enables the recorder, the
Kalshi poller, the digests and the flags check. The engine and the sniper are installed off, and stay in paper mode
until both live switches are set.

## Not in this repository

- Platform and market data: order books, the trade tape, databases, fills, CSVs, the market map and the recorded
  test captures.
- The competition's orders, trades, balances and leaderboard. SIG's rules make those its "Competition Data", so the
  result above is one sentence, not a table.
- The project's ledgers, status reports, staged deploy kits and one-off operations scripts.
- Any other participant's information.

## License

MIT; see [LICENSE](LICENSE).

This is a personal project. It is not affiliated with or endorsed by Susquehanna International Group.
