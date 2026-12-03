# memecoin-agent

[![CI](https://github.com/felixabou/Cyber-projects/actions/workflows/ci.yml/badge.svg)](https://github.com/felixabou/Cyber-projects/actions/workflows/ci.yml)

An automated trading agent for memecoins. Its main lane finds new Solana tokens on
DexScreener, screens out obvious rugs, enters tokens with real liquidity and steady buy
pressure, takes its initial stake out early and lets the rest run. Separate lanes handle
controlled low-cap entries, pre-graduation snipes, tracked-wallet copies, and long-term
holds across the chains GMGN and DexScreener cover. The **copy lane** buys low caps only
when tracked wallets buy them, and the **long-term lane** holds old, worn-down coins that still trade
daily. You can also **paper-trade any token yourself** from the dashboard. It **paper trades
by default**. Live trading goes through Jupiter (Solana only) and has to be switched on explicitly.

> **Read this first.** Most memecoins go to zero, and most automated memecoin
> strategies lose money once fees, slippage, MEV and rugs are counted. This is a
> framework with sensible guardrails, not a proven edge. Paper trade for at least
> a week of live market data before risking anything. If you go live, use a
> dedicated hot wallet that holds only what you can afford to lose.

## How it works

Each tick (10s by default):

1. **Mark & exit.** Re-price every open position and apply the exit rules ([details](#exits-take-the-initials-out-let-the-rest-run)):
   - **Liquidity pulled.** Liquidity falls ≥40% below its level at entry, which is the classic rug signature. Sell everything at once.
   - **Initials out at +25%.** Sell the initial cost plus half the profit; the rest becomes a runner.
   - **Runner.** Checked every 30 minutes; sold only once it is 70% below its highest price since then. No time stop.
   - **Hard stop at −50%**, every tick. A dip past −30% starts 30-minute reviews: held while it consolidates between −30% and −40%, sold if it keeps sliding or is deeper than −40% at a review.
   - **Time stop.** Exit after 12 hours (`max_hold_minutes: 720`) if the initials never came out.
2. **Scan & enter** (every 2nd tick, so every 20s):
   - Discover mints from PumpPortal launch/migration events, DexScreener feeds, and your `watchlist`. The optional sniper profile subscribes to new-token events, before migration.
     - DexScreener's latest-profiles and boost feeds.
     - Your `watchlist`.
   - Keep tokens that pass every filter:
     - liquidity, market cap and pair-age windows;
     - 1h volume, transaction count and volume/liquidity turnover;
     - buy/sell ratio over 5m and 1h;
     - positive 5m/1h momentum, but not already parabolic (>250% in 1h).
   - Low caps below the normal $150k floor use the controlled [`lowcap:` lane](#low-cap-lane), or the copy lane when a tracked wallet buys them.
   - Rank the survivors by a 0–1 momentum score.
   - Run RugCheck on each one. A danger-level risk (live mint or freeze authority, unlocked LP, concentrated holders…) or a high risk score rejects the token. If RugCheck can't be reached, the token is rejected.
   - **Live only:** quote the buy, then quote selling the tokens straight back. Skip the token if that round trip loses more than 12%. This catches honeypots and thin routes.
   - Size the position: 5% of equity, capped at $100.
3. **Risk limits:**
   - at most 20 open positions (runners, long-term holds, manual trades and LarpCheck dust don't count);
   - at most 6 entries per hour;
   - a 3-hour cooldown per token after an exit;
   - new entries stop for the rest of the day once realized plus unrealized losses reach 15% of the day's starting equity;
   - a kill-switch file (`touch STOP`) stops new entries, while exits keep running.

In normal scans, DexScreener's independent discovery requests and token batches run concurrently.
This reduces time spent waiting for market data while keeping the same number of API requests
and the same token order. The safety checks and order execution still run before a buy.

Every parameter is in [`config.example.yaml`](config.example.yaml).

## Quick start

```bash
cd memecoin-agent
python -m venv .venv && source .venv/bin/activate
pip install -e '.[dev]'

memecoin-agent ui --synthetic --record   # try everything offline on a simulated market
cp config.example.yaml config.yaml
memecoin-agent -c config.yaml --record   # paper trade + record data + dashboard, one process
```

The bare command opens the dashboard (`memecoin-agent` is short for
`memecoin-agent ui`). One process runs the whole session:

```
                ┌──────────────── memecoin-agent (ui | run) ────────────────┐
 PumpPortal ws ─┤► launch feed ─┐                                          │
 DexScreener  ──┤► market data ─┼─► agent: exits → scan → RugCheck → buy ──┼─► paper fills / Jupiter swaps
 RugCheck     ──┤►──────────────┘        │                                 │
                │                 recorder (--record) ──► recordings/ ─────┼─► backtests (dashboard or CLI)
                │                 dashboard (ui only) ◄── views / controls │
                └───────────────────────────────────────────────────────────┘
```

- The trading loop, launch feed, recorder and dashboard share one set of data connections. The recorder samples right after each trading tick, inside the idle time, so it never delays an exit.
- `run` is the same engine without the web server. Use it on a server you only SSH into.
- A lock file stops a second trading process from starting on the same `state/`. That would double every order. A running dashboard therefore also blocks `close-all`; use its **Close all** button instead.

Other commands:

```bash
memecoin-agent -c config.yaml run --record   # same session, headless
memecoin-agent -c config.yaml status         # equity, PnL, open positions (read-only, safe anytime)
memecoin-agent -c config.yaml scan --safety  # what would it buy right now? (no trading)
memecoin-agent -c config.yaml backtest       # replay recordings (also in the dashboard)
memecoin-agent -c config.yaml record         # record only, without trading
memecoin-agent demo                          # synthetic market, text summary
```

State is written to `state/state.json` and every fill is appended to
`state/trades.csv`. Restarting picks up where the agent left off, including the
launch-feed buffer (`state/feed.json`) and the equity chart (`state/equity.csv`).

The `demo` market is synthetic and favourable by construction. It checks that
the plumbing and risk rules work. Its PnL tells you **nothing** about real
performance.

## Tests

```
pip install -e ".[dev]"
python -m pytest -q                                                           # the whole suite, offline
python -X warn_default_encoding -m pytest -q -W error::EncodingWarning        # also fail on any file opened without an encoding
pip install pytest-socket && python -m pytest -q --allow-hosts=127.0.0.1,localhost,::1   # prove no test touches the network
```

No test needs an API key, a wallet, an RPC endpoint or a Discord webhook: every outside service is mocked. GitHub
Actions (`.github/workflows/ci.yml`) runs the suite on every pull request and every push to main, on Linux and
Windows with Python 3.10 and 3.12 (Windows keeps its cp1252 default, so a file opened without an encoding fails the
build), plus an offline job with all outbound connections blocked and a syntax check of the dashboard script. Test
results and coverage are uploaded as artifacts. No lint or type checker is configured yet.

## GMGN: discovery and safety

With a [GMGN](https://gmgn.ai) API key the agent gets two more things. It only calls GMGN's read-only data endpoints; nothing here trades through GMGN.

- **Discovery:** GMGN's trending Solana tokens, refreshed every 2 minutes. They're pre-filtered on GMGN's side to the agent's own liquidity, market-cap and age window, and exclude wash-traded and non-renounced tokens. They're scanned after the pump.fun graduations and before DexScreener's lists. Prices still come from DexScreener, so filters, recordings and backtests use one data source.
- **Safety check:** runs after RugCheck and before LarpCheck, so a GMGN reject spends no LarpCheck credit. A token is skipped if any of these is true:

  | GMGN data | Skipped when |
  |---|---|
  | rug ratio | above 30% |
  | wash trading | detected |
  | top 10 holders | hold more than 35% |
  | dev team / creator | hold more than 10% |
  | suspected insiders | hold more than 15% |
  | bundler / insider trading volume | above 30% |
  | sell tax | above 10% |

  On top of those hard limits runs **GMGN's own pre-buy checklist** (from its official
  [gmgn-skills](https://github.com/GMGNAI/gmgn-skills)): soft warnings that are each tolerable alone,
  where two or more refuse the buy. The warnings are:
  - top 10 holding over 50%;
  - the creator holding over 5%;
  - insider ("rat") traders over 15% of volume;
  - entrapment traders over 30%;
  - bot traders over 60%;
  - bundler wallets over 5% of holders;
  - fresh wallets over 30%;
  - fewer than 200 holders.

  GMGN's trader-profile items caught coins that its holder checks let through.

  Optional rules, off by default: fresh-wallet share, serial deployers, and a minimum smart-money holder count. All are in the `gmgn:` section of the config.

  **Rate limits, as GMGN's docs require:**
  - When GMGN bans the key, every GMGN call stops until the ban's `reset_at`. Each call made during a ban extends it, up to 5 minutes.
  - A route the plan can't serve (`PLAN_UPGRADE_REQUIRED`) is never called again that run.

**Setup** (on the machine that runs the agent; GMGN ties each key to a key pair made there):
1. `npx gmgn-cli config` prints a link. Open it and create the API key. Read-only access is enough.
2. `npx gmgn-cli config --apply <your key>` saves it to `~/.config/gmgn/.env`, which the agent reads. Or set `GMGN_API_KEY`.

Without a key the agent runs exactly as before. If GMGN is down or rate-limited, the other checks decide (`fail_closed: true` skips the buy instead), and discovery keeps the last trending list.

## Why isn't it buying? (`memecoin-agent blocked`)

Every candidate that isn't bought is recorded with the stage that stopped it and a machine-readable reason, in
`state/rejections.jsonl`: `lane`, `chain`, `mint`, `rejection_stage`, `rejection_reason`, `regime_state`,
`history_verdict`, `score` and `intended_position_size`. The stages, in the order a candidate meets them:

| Stage | What stopped it |
|---|---|
| `discovery` | no candidates at all this scan |
| `filters` | the entry filters (market cap, liquidity, age, volume...), a recent dump, most KOL buyers already out |
| `safety` | RugCheck, Jupiter, GMGN, MEME OS, the wallet scan, the honeypot round trip, chain checks |
| `larpcheck` | a bad LarpCheck verdict, or no verdict under the strict policy |
| `regime` | the market-regime gate (market falling) |
| `history` | the scan-log track record |
| `lessons` | the agent's own lessons: a remembered bad actor, or a learned rule (`memecoin-agent lessons`) |
| `risk` | entries paused or limited (kill switch, daily loss, positions, entries per hour, balance, lane cap) |
| `execution` | paper-only chains in live mode, preflight refusals, failed buys |

```
memecoin-agent blocked              # the last 24 hours: by stage, by lane, top reasons, regime and history blocks
memecoin-agent blocked --hours 6
memecoin-agent blocked --reset      # zero the totals (the log itself is kept)
```

The same coin blocked for the same reason again within `agent.telemetry_dedupe_minutes` (60) adds no row, so the file
records decisions rather than one line per scan. Totals since the last reset survive restarts (`state/telemetry.json`).
The dashboard shows the last scan by stage and the regime and track-record blocks since the last reset; Discord gets a
notice when the market regime pauses or resumes entries, and the daily recap counts both. Only a buy counts as a buy:
a blocked candidate never shows up as a trade. This is observability only; no threshold changed.

## Scan log: data to tune the filters on

Every coin the agent scans (not just the ones it buys) is written to `state/scans.csv` when it has been followed for
4 hours: its features when first seen (age, market cap, liquidity, volume, buy/sell ratio, score), whether it passed the
filters, why it was rejected or skipped, and what the price and liquidity did 15 minutes, 1 hour and 4 hours later, the
best and worst it got, and whether it rugged (liquidity down 80% or the coin gone). Pending coins are saved in
`state/scans_pending.json`, so a restart loses nothing. (Until this version the follow-up step never ran, so the file
stayed empty; it fills from now on.)

`memecoin-agent scans` prints what the data says: how coins did by what the agent did with them, **which filter blocks the
most coins that later ran** (high "runners" on a rejection reason means that filter costs winners), which let rugs
through, and results by age, market cap, liquidity, score and buy/sell ratio. It needs about a day to fill in. Tune the
filters on this, not on a few dozen trades. Turn it off with `agent.scan_log: false`.

## Narrative lane (NewsCheck)

[NewsCheck](https://newscheck.app) reads X, the chain, the coin's site and the news, and writes why a coin is moving.
The agent reads the rundown of every candidate it is about to buy:

- **Gate:** a coin rated `RED FLAG` / `DEV EXIT`, or whose legit-or-larp verdict is `LARP` / `LIKELY LARP` / `SCAM`
  (or scores under `narrative.min_legit_score`), is not bought, whatever its chart says.
- **Early entry:** a coin 3-120 minutes old, $10K-$400K market cap, with a strong story (`VIRAL POST`, `META`,
  `NARRATIVE`, `PRODUCT`, `KOL PUSH`, `LISTING`, `REAL NEWS`) at 50%+ confidence is bought on looser filters than
  momentum's (the "narrative" lane). It still passes the wallet scan, RugCheck, Jupiter, GMGN and LarpCheck checks.
- **Discovery:** the newest checks anyone ran (free) are added to the scan, so coins people are researching are seen early.

Setup: make a free key at newscheck.app/developers, then set `NEWSCHECK_API_KEY` or save it to
`~/.config/newscheck/api_key`. Without a key the lane is off.

The free plan reads existing rundowns only (30 calls a minute). A brand new coin usually has none yet, so it
isn't blocked, but it doesn't get the early entry either. A paid plan ($49 for 150 checks a month) lets the agent
request checks itself: set `narrative.max_new_checks_per_day`.

## Pre-graduation sniper lane (opt-in)

`config.sniper.example.yaml` enables PumpPortal new-token events and looks for qualifying Pump.fun
snapshots while their create event is still current and before a migration event has been seen. In
paper mode, fills use the normal price-impact simulation. In live mode, buys use PumpPortal's Local
Transaction API with `pool: pump`, are signed by the configured local wallet, and are submitted through
the configured Solana RPC. Sells for these positions use PumpPortal's `auto` pool routing so they can
continue after migration. PumpPortal currently lists a 0.5% Local API fee per trade, before network
and Pump.fun fees; see its [fee page](https://pumpportal.fun/fees/).

This lane still requires the configured market filters and agent safety checks, including the early
wallet scan. If a required check has no report, it may wait or reject the entry; the bot does not buy
just because a token appeared on the feed. That makes it a pre-graduation entry path, not a guaranteed
first-block fill. Five-second scanning and the small per-position cap are set only in the opt-in preset.
With this preset enabled, fresh feed launches enter the scan ahead of older graduations. Slower
DexScreener/GMGN and NewsCheck discovery refresh in the background, while eligible older launches
rotate through the capped scan. Snapshot lookup, wallet checks, safety checks and order confirmation
still take time; these changes improve discovery and queue latency, not guaranteed fill time.
Backtests need recordings that include Pump.fun curve snapshots, the `pregraduation` marker,
RugCheck reports and the point-in-time wallet scans the recorder collects for plausible
curve candidates. Unknown scans block replay entries. If DexScreener has not indexed a
bonding-curve pair, there is no price snapshot to assess that coin. Old recordings
cannot evaluate this lane accurately; LarpCheck, GMGN, profile and live transaction
checks are not replayed, so paper results still differ from live execution.

A Pump.fun token is tradable on its bonding curve from creation. The lane targets that curve before
graduation to PumpSwap; it cannot buy before the token itself exists.

## Launch lane

A second way in, next to the momentum filters: a token whose pool trades **$400k or more within
its first 30 minutes** is bought, skipping the momentum filters (minimum age, the "too extended"
cap and so on), once a **wallet scan** clears it. The usual RugCheck, GMGN and LarpCheck checks
still run after the scan.

**The wallet scan** uses two free sources, no API keys:

1. **The blockchain** (your `execution.rpc_url`). The agent walks the token's transactions back to
   its very first block. That gives the real launch time (for a pump.fun coin, its creation, not its
   later move to PumpSwap) and every wallet that bought in that block: the creator's own buy plus
   anything bundled with it, including bundles that pack several wallets into one transaction.
   It then checks what those wallets still hold.
2. **RugCheck's full report:** clusters of wallets linked by transfers (its "insider networks"),
   holders it flags as insiders, the creator's balance, rug flags, and the top holders with pools
   and lockers labelled.

The launch is skipped if any of these is true:

| Check | Default limit |
|---|---|
| Launched more than 30 minutes before it reached $400k (true launch time, from the chain) | 30 min |
| Wallets that bought in the launch block took, or still hold, more than this share of supply | 30% |
| Linked or insider wallets hold more than | 30% |
| Top 10 holders, pools and lockers left out, hold more than | 35% |
| The creator still holds more than | 10% |
| RugCheck marks it rugged, or the creator has a history of rugged tokens | any |
| Falling more than 20% in the last 5 minutes | −20% |

A bundle that already sold still counts: on a launch where bundles took most of the supply and then
sold, the early "volume" was mostly them selling to later buyers. With GMGN configured, its
bundler, insider and sniper checks apply on top.

A scan takes 10–60 seconds on the free public Solana RPC, so it runs in the background and never
delays an exit. Meanwhile the Scanner tab shows "Waiting: wallet scan running" next to a **Launch**
tag. A qualified launch stays buyable for 15 minutes while its scan and LarpCheck finish. Each buy
records the scan in the trade journal and the Telegram alert, e.g. *launch lane: $437,737 volume;
bundles hold 0.0% (6.6% bought in the launch block by 1 wallet), linked wallets 0.0%, top 10 2.8%,
creator 0.0%*.

All of it is under `launch:` in [`config.example.yaml`](config.example.yaml); `enabled: false` turns
it off. A paid RPC (Helius, QuickNode…) in `execution.rpc_url` makes scans faster. Solscan's API needs
a paid key, so the scan doesn't use it. Replay needs a recorded wallet scan for each early
entry; the recorder currently captures these only for plausible pre-graduation candidates.

## Tech vs meme, and fake charts

**Tech or meme.** Each token that passes the filters is labelled from its name, its description
(from its metadata file) and its links. **Tech** is a launchpad, AI agent, app, protocol, lab,
terminal, DEX, and so on. Any product signal counts: a word like that in the name or description,
a GitHub repo, a docs site, or an `.app`/`.tech`/`.ai` website. Anything else is a **meme**.
- **Tech tokens** get the full LarpCheck gate: a bad verdict blocks the buy, the policy decides when there's
  none (with `spend_credits: true`, a check is started first, one of your daily credits), and an exit if
  LarpCheck flags it while held.
- **Memes** get LarpCheck's free lookup only (`larpcheck.memes: lookup`). If someone already checked
  the coin and it came back LARP, SCAM or RIGGED, it isn't bought (or is sold if held). Otherwise it
  needs no verdict, and no check is started or report opened, so memes never cost a credit.

The label shows as a **Tech** or **Meme** tag in the Scanner, is stored with each position and in
`state/entries.csv`, and `report` splits results by it. On a live sample it labelled launchpads
(RAYPAD, 1EDGE, LAUNCH, pump.fun's own token), AI agents, labs, networks and terminals as tech, and
cat, dog and joke coins as memes.

**Fake-chart check.** Every candidate is checked for faked activity before anything paid runs,
using DexScreener's numbers and RugCheck's holder count:

| Signal | Real active tokens (live sample) | Wash-traded ones | Limit |
|---|---|---|---|
| 24h volume ÷ liquidity, per hour of the pool's life | under ~20× | 57–200× | 50× |
| 24h volume per holder | ~$400 or less | $1,200–7,700 | $1,500 |
| Last hour's trades per holder | ~4 | 11+ | 8 |
| Holders | hundreds+ | | at least 100 |
| RugCheck "High holder correlation" (wallets moving together) | | | reject |

On that sample it rejected the five wash-traded tokens (ANT, TIT, WIFBTC, and the MUSK2028/ELON2028
twins), DOAS (correlated holders) and a 66-holder copycat, and none of the real ones. GMGN's wash-trading
flag, bundler and insider checks run later in the chain as before.

**Earlier and smaller.** The filters now start at 15 minutes old, $20k market cap and $12k liquidity
(was 20 minutes, $50k, $25k). Anything younger than 60 minutes or under $50k market cap must also pass the
[wallet scan](#launch-lane) (launch-block bundles, linked wallets, top 10 holders, creator holdings),
on top of the fake-chart check. A backtest needs a recorded wallet scan for each early buy;
the recorder currently captures them only for plausible pre-graduation candidates.

## Exits: take the initials out, let the rest run on a leash

Most coins the agent buys end far below their entry within hours, and a good share of them run 2-8x first.
So the exits bank the stake early, cut losers at a fixed loss, and let a small piece ride on a trailing
leash that widens as the gain grows:

| Stage | Rule (defaults) |
|---|---|
| Down 30% | Sell everything, at once. |
| 30 minutes held, never up 5% | Sell: no follow-through. The slot goes to a coin that is moving. |
| Up 25% | Sell the initial cost plus half the profit (about 90% of the position). The rest is house money: a runner. |
| Runner up 100% | Sell half of the runner, once. |
| Runner | Its peak is tracked every tick. Sold when it is 30% below that peak; 40% once the peak is 100% above entry; 50% once it is 300% above. No time stop. |
| Liquidity | Sold at once if the pool is 40% below its size at entry, or if 25% of it is missing beyond what the price move explains (a pool's liquidity moves with the square root of its price, so a price fall alone is not a pull). |

These settings come from replaying the agent's own entries (69 buys, Oct 22 to Nov 5) on 1-minute candles
with the production exit code. Per entry, after fees and 1% slippage:

| Exit settings | Average | Without the best 3 | Wins |
|---|---|---|---|
| These defaults | −0.8% | −2.8% | 49% |
| Before (50% stop with dip reviews, 70% runner leash checked every 30 minutes) | −5.0% | −7.3% | 61% |

The difference is +4.2 points per entry; resampling the 69 entries puts it between 0 and +8.4, so it is
likely but not proven. What the replay showed clearly: a 70% leash gives most winners back; stops between
25% and 35% do the same and both 20% and 40-50% do worse; selling a position "near break-even" after a
+15% peak (`protect_after_pct`) made things worse and stays off. No exit setting made those entries
profitable: one in nine went to −90% or worse inside a candle or two, which only entry selection and
position size can address.

Run it on your own trades before changing a setting:

```bash
memecoin-agent -c config.yaml exitlab                                   # state/trades.csv, your settings vs the old ones
memecoin-agent -c config.yaml exitlab --set exits.hard_stop_pct=35 --set "exits.stall_minutes=45,exits.stall_min_peak_pct=8"
```

It downloads minute candles from GeckoTerminal (free, about 5 seconds per entry, cached in
`state/candles`). It cannot see liquidity or buy pressure, so read it as a comparison between settings,
not a forecast. Every number is under `exits:` in [`config.example.yaml`](config.example.yaml);
`exits.lanes` overrides any of them for one lane (`{lowcap: {hard_stop_pct: 35}}`), and `style: classic`
brings back the old stop loss, take-profit levels and trailing stop. If your `config.yaml` sets
`hard_stop_pct`, `dip_watch_pct` or `runner_drawdown_pct`, those lines still win over the new defaults.

## More coins to look at: trending discovery

DexScreener's discovery lists are coins that paid for a profile or a boost, and the launch feed is
pump.fun graduations: without a GMGN key that is about 70 coins. The agent now also reads Jupiter's
top-trending, top-traded and top-organic-score lists (5 minutes and 1 hour) and GeckoTerminal's trending
Solana pools: free, no key, one list per scan in turn. Coins outside the agent's market-cap and age window,
or with a live mint or freeze authority, are dropped before they use scan budget. Everything found this
way goes through the same filters and safety checks as any other coin. Settings under `discovery:`.

## Market regime: no new buys into a falling market

On every scan the agent measures what share of the scanned Solana coins are up over the last hour, and
SOL's own move. While under 25% of at least 30 coins are up, or SOL is down 4% or more in an hour, the
momentum, launch, low-cap, narrative and sniper lanes open nothing new (the scanner shows
`waiting: market falling: ...`). Exits, copy trades, long-term holds and manual trades are not affected.
Settings under `regime:`.

## Track record: the agent learns from its own scan log

Before a buy, the agent looks up what earlier coins like the candidate did in `state/scans.csv`: first
the coins that passed the same lane (30 or more finished rows), else coins of the same size, age and buy
pressure (100 or more). A group in which more than half rugged, or that averaged below −20% after an
hour, is skipped. Otherwise the group's average 1-hour return scales the position between 0.6x and 1.25x
(never above the lane's cap). It says nothing until the log has enough rows, which takes a day or two.
Positions are also sized by score: a candidate at its lane's minimum score gets 60% of the usual size
(`risk.conviction_*`). Settings under `learning:`.

## Lessons: the agent learns from its own mistakes (`memecoin-agent lessons`)

The track record above is about groups of coins. Lessons are about **our own trades**, and they work in three ways:

1. **Post-mortems.** Every closed trade that lost money gets one label:

   | Label | What happened |
   |---|---|
   | rug | liquidity pulled, or the trade lost 80%+ (`lessons.rug_loss_pct`) |
   | larpcheck flag | sold because LarpCheck flagged it while held |
   | sold too early | stopped out, then the coin rose 50%+ above our sale within 12 hours |
   | chased a pump | bought after +30% in 5 minutes or +200% in the hour |
   | slow bleed | the time stop sold it |
   | stopped out | a plain stop loss |

2. **Bad actors.** When a trade ends as a rug, the coin's deployer wallet (RugCheck on Solana, GoPlus on EVM chains,
   both free), its website and its X account are remembered for 90 days. Any new coin tied to one of them is skipped
   at the `lessons` stage. Launchpad factories are never remembered, because blocking one would block every coin it
   launches: they're listed in `lessons.ignore_deployers` (Pons is there by default), or detected after deploying 3+
   coins we saw. To clear one that was blocked by mistake: `memecoin-agent lessons --forget ruggy.fun`.

3. **Learned rules.** The learner looks for an entry pattern our losing trades shared, for example "up 13%+ in the
   last 5 minutes" or "1h buy/sell ratio under 1.1". It tries each feature at a few thresholds, for all lanes and
   per lane. Your trades are split by time into three periods:

   | Period | Share | Used for |
   |---|---|---|
   | Learning | the oldest ~55% | choosing each rule: its threshold, skip or half size, which of two overlapping rules stays, the order |
   | Validation | the next 25% (`holdout_share`) | one pass/fail test per chosen rule: the trades it matches must **also have lost** (at least 4 of them) |
   | Final | the newest 20% (`final_share`) | **no decision at all**: the rules that passed are only measured there |

   A trade only counts in a period if it **closed** strictly before the next period's first trade opened; one still
   open then, or closing at that same moment, is left out (its result can't be shown to have come first) and the
   report says how many. A rule must also match at least 8 learning trades,
   never more than 40% of them, and be at least 10 points worse than the rest. Nothing is learned before 60 finished
   trades with entry data.

   An all-lanes rule replaces a lane rule only if it also passed and covers the lane rule's whole range with an
   action at least as strict (skip covers half size); a lane rule with its own threshold or action stays.

   Validation filters rules, and several rules share it, so the ones that pass tend to look better there than they
   are. The final period is a fairer estimate, but it still comes from the same past trades. **The numbers to trust
   most are "since switched on"**: once a rule is on, what it does is frozen (renewing it keeps its threshold and
   action), and the report scores it on what it actually did after it switched on. Each decision is recorded when
   it happens: a halved buy with the rules that halved it and its size before and after (taken from the fill), a
   skip with its moment and price, and every buy with its fill price. An hour after each decision the coin is priced
   again. For a half-size rule the report shows the dollars halving saved or cost on the trades it really halved (a
   trade bought at full size, for example while `auto_apply` is off, is never credited). For a skip rule it shows
   the skipped coins' return in the hour after the skip, from the skip's own price, next to the coins bought
   meanwhile, measured the same way an hour after each buy. A coin skipped again on later scans counts once, and a
   coin without a quote fetched 60 to 65 minutes after the decision is counted as missed. Missing quotes are retried
   during that window. Earlier records without a quote timestamp are excluded from hourly averages. A combined line covers all the rules that are on,
   each trade or coin counted once. Retiring a skip rule uses the same records.

   A rule that passed validation switches on by itself (`lessons.auto_apply`, in paper and live); the final period
   doesn't decide that either. It **skips** matching coins when its learning trades averaged below −15%, and
   **halves** their size otherwise. At most 3 rules are on at a time. Each
   expires after 14 days. Renewal requires another validation pass and at least `min_matched_test` newly measured
   decisions since activation or the last renewal (four by default). Skipped coins must have lost value on average
   over the next hour, or halving must have saved money on closed trades. With too few outcomes, the rule switches
   to observation only. Its hypothetical matches appear separately in the report and never change order sizes.
   Existing rules without a saved evaluation cutoff also switch to observation at expiry. A skip rule is retired early
   when the coins it skipped (followed in the scan log) averaged +5% or better in their first hour.

Several rules share the validation test (the report says how many), so one can pass by luck. That's why every rule has an expiry, a
retirement check and the report shows both its in-sample and its out-of-sample numbers. **Lessons only ever skip a
coin or make a buy smaller; they never remove or loosen a safety check.** Turn learned rules off with
`lessons.auto_apply: false` (they're then shown only), or everything with `lessons.enabled: false`.

`memecoin-agent lessons` prints the post-mortems, the remembered bad actors and the rules, learning from the latest
trades without changing the running agent's file. With the Discord caller on, the same report is posted every Monday
at 01:00 UTC ("What I learned this week", `lessons.weekly_post_*`). Everything is kept in `state/lessons.json`.

## Low-cap lane

The default configuration includes a controlled post-launch low-cap lane for tokens on every chain
DexScreener can discover, including BSC/BNB (the internal id is `bsc`). It accepts market caps between
$25k and $150k, waits until a pool is at least 20 minutes old, requires $15k liquidity, $15k in 1-hour
volume, 100 transactions, buy pressure, and a non-parabolic chart. Each low-cap entry is capped at $25
and counts toward the normal six entries per hour and daily loss limits. Set `lowcap.chains` to an
explicit list if you do not want wildcard discovery.

Solana low-cap candidates must pass the wallet scan before the paid or external safety checks. They then go
through the same profile and fake-chart checks, RugCheck, Jupiter token checks, GMGN checks when configured,
LarpCheck, sell-back route check, and executor preflight as the other automated lanes. EVM/other-chain
candidates use the chain-specific GMGN or GoPlus honeypot/tax check (GoPlus, free, covers Ethereum, BSC, Base,
Arbitrum, Polygon, Optimism, Avalanche and Robinhood Chain); a missing verdict fails closed. The
paper executor can model every discovered chain. Live execution remains explicitly Solana-only until a
chain executor is configured, so a BSC candidate is skipped rather than risking a wrong-chain swap.
Change the thresholds or set `lowcap.enabled: false` in your config to turn this lane off.

Three more rules keep it out of the worst entries: no buy at the top of a 5-minute spike (over +40%),
none when the last 5 minutes carry under 3% of the hour's volume (it is fading), and a confirmation step:
the coin must still qualify 30 seconds after it first did, without having slipped more than 8%.

The low-cap lane is deliberately separate from momentum: a token below the normal market-cap floor does
not bypass safety checks just because it has activity. The pre-graduation sniper and tracked-wallet copy
lanes remain separate entry paths with their own limits.

## Copy lane: low caps only when tracked wallets buy

The historical agent data showed weaker results from unrestricted low-cap entries, so the normal momentum
and launch lanes still stop at `filters.min_market_cap_usd` ($150k). The controlled low-cap lane above
handles ordinary small-cap candidates; this copy lane remains the stricter path that requires a wallet
worth following:

- **Finding wallets** (every 6 hours, on `copy.chains`: Solana, BSC, Base, Ethereum, Robinhood):
  addresses from GMGN's smart-money and KOL trade feeds and the top traders of each chain's trending
  tokens, kept only if, over 30 days, their win rate is **between 10% and 30%**, the wallet was first
  funded **over 2 months ago**, they have **taken real losses** (3+ losing trades), they still trade
  (10+ trades) and the wins outweigh the losses (`min_pnl: 0`; `null` turns that off). Up to 15 per
  chain. Add your own under `copy.wallets` (`chain:address`).

  A wallet must also be **copyable at all**: under 4,000 trades in 30 days (faster is bot pace), at
  least a minute's average hold, and no more than 30% of its round trips sold within 5 seconds of the
  buy. These come from GMGN's copy-tradeability score: by the time a copy lands, a wallet that fast
  has already sold, and the copy is its exit liquidity. Win rate and hold time are read where GMGN's
  live responses put them (`pnl_stat`).
- **Copying**: a tracked wallet's **buy** of a token between $5k and $150k market cap. Activity is read
  as buys only, so tokens **sent** to the wallet never count, and a token the wallet **created** is
  skipped. The signal is good for 10 minutes.
- **Checks before the buy**: Solana coins get the token-settings check, the wallet scan, RugCheck,
  GMGN, LarpCheck and the sell-back quote; other chains get GMGN's (or GoPlus's) honeypot and tax
  check. Other chains are paper-only.

It needs a GMGN API key. Without one the copy lane is off; the separate low-cap lane does not require GMGN,
but still fails closed on the wallet scan and the configured safety checks.

## Long-term lane

Coins **over a year old** that wore down gradually, still trade every day and still have big holders:

- far below their high (60%+), lower than one to three months ago, no single-day drop over 40% in the
  last month, not down more than 35% this week, traded on 25+ of the last 30 days;
- $20k+ liquidity, $50k–$10M market cap, $2k+ daily volume and 25+ buys a day;
- 300+ holders, 5+ of them holding $1,000 or more.

Candidates are your `longterm.watchlist` (`chain:address`; these skip the age rule) plus, with a GMGN
key, each chain's year-old tokens ranked by 24h volume. Rescanned every 6 hours. Each buy is $50, up
to 5 holds, outside the 20 trading slots. Exits: initials and half the profit out at 2x, the rest
runs (70% from its peak, checked every 30 minutes), hard stop at −50%, no time stop; a sold coin
isn't rebought for a week.

Example: ROBINCAT, PFWA and MEME on Robinhood Chain are 49–89 days old, so they only qualify from the
watchlist. On Oct 28 all three passed every other rule (PFWA only just: 31% down that week).

## Paper-trade any token yourself

The dashboard's **Trade** tab: paste a contract address from any chain (or search a name), pick the
token, enter an amount and buy it with paper cash. The **Agent trades it** switch decides who sells:
on, the agent's exits apply; off, the agent never sells it and you do. Every open position has the
same switch, plus **25% / 50% / Sell all** buttons. **Check safety** runs the honeypot checks first
(warnings only; it's your call). From Telegram: `/buy ADDRESS USD [chain] [manual]`,
`/sell SYMBOL 50`, `/agent SYMBOL on|off`. Manual trades are paper-only, do not use a trading slot,
and each buy is capped at `risk.max_position_usd`.

## Rug and honeypot guards

Added after a run of bad buys. Each one blocks a pattern that showed up on real charts:

| Guard | What it blocks | Example |
|---|---|---|
| **Sell-back check** | A coin that can't be sold back, or loses over 12% on a buy-then-sell round trip. Every paper buy is quoted on Jupiter first (quotes only, no wallet). Live trading always did this. | honeypots, taxes, dead routes |
| **Token settings** | A live mint or freeze authority, a permanent delegate, an active transfer hook, a pausable token, frozen-by-default accounts, or a transfer fee over 5%. These are the honeypot tricks on Solana; pump.fun coins have none of them. | freeze-authority honeypots |
| **Bot spam** | An average trade under $12 over the last hour (200+ trades). Real coins averaged $17 or more; bot-run ones $1–6. | "Robinhood": 16,803 trades for $90k ($5 each) |
| **Already ran** | Up more than 500% in 6 hours: a late chase, or a pump being painted. | "TREMP": +1,856% in 6h with a calm +9% hour |
| **Painted chart** | Under a day old, price rising, but an hour's volume under 2% of the market cap (real young coins traded 2.5% or more). Bots walking the price up on no real buying. | TREMP's smooth climb on about $8k an hour |
| **Just dumped** | More than 50% below the high the agent itself saw in the last 2 hours. | Robinhood's dev-dump candle |
| **First hour** | Minimum age back to 15 minutes, and anything under 60 minutes old (or under $50k market cap) must pass the wallet scan. | Research on 6.4 million Solana memecoins found most show rug-pull traits within an hour of launch. |
| **Coin factory** | A creator who has minted 1,000+ coins (Jupiter's free token data; most real devs launch 1–5), on a coin with under 2,000 holders. Some factory coins do find a real crowd (DJT: 71k holders from a 1,146-coin creator), so those pass. | the 🖖 coin's creator: 179,773 coins |
| **Bot volume** | Jupiter's organic score under 20/100 on a coin over an hour old with $20k+ of hourly volume. Fresh coins sit at 0 until Jupiter scores them, so they aren't judged on it. In a live sample, all 4 coins past an hour with a 0 score fell 33–100% within 20 minutes. | "LeTwerk": $677k an hour, score 0, then −99% |
| **Shell** | A market cap of $1M+ held by fewer than 100 wallets. | "Wanted": $1.4M across 38 holders |
| **Wash trading** | 24h volume far above what the pool explains (over 15x below $100k of liquidity, 12x below $1M, 30x above) among fewer than 150 holders. | |
| **Falling knife** | A copy or long-term buy waits while the price is down 10%+ over 5 minutes; a manual buy gets a warning. | |

These run alongside the fake-chart checks, wallet scan, RugCheck, GMGN and LarpCheck. All of them
are free and run before any LarpCheck credit is spent. Every limit is under `authenticity:` and
`honeypot:` in [`config.example.yaml`](config.example.yaml). No scanner catches everything: a quote
can pass on a token whose transfer code blocks the real sale (that's what the token-settings check is
for), and a determined dev can still rug a clean-looking coin.

## LarpCheck gate

The last check before any buy is [LarpCheck](https://larpcheck.app). It investigates a coin's story (site, X account, claims) and its holders, and gives two verdicts:

- a story verdict: REAL … LIKELY LARP / LARP / SCAM;
- a coin stamp: OK / NEUTRAL / SKETCHY / **RIGGED**, a call on how fair the coin is for a buyer.

These catch what market data and RugCheck's summary miss. In the first live paper session, both tokens the agent bought had already been stamped RIGGED (linked wallets held 82% of supply; a 230-wallet farm held 30%). One dumped 99% three minutes after the buy. RugCheck had passed both.

- **Where it runs:** first among the safety checks, on tokens that passed every filter, so a few lookups a day. Looking up existing verdicts is free.
- **No credits by default** (`larpcheck.spend_credits: false`). LarpCheck charges a credit to start a check and to open someone else's full report, so by default the agent does neither, whatever `on_unchecked`, `max_checks_per_day` and `max_report_opens_per_day` say. It only reads verdicts someone else already got, for free: a bad one still blocks the buy and sells a held coin, and Discord calls still show it. Set `spend_credits: true` if you have credits again.
- **What it blocks:** a story verdict of LARP, LIKELY LARP or SCAM, or a RIGGED stamp (configurable). Bad verdicts block even when out of date: a rigged holder base stays rigged.
- **If a check is running:** the buy waits for the verdict (up to `pending_max_minutes`).
- **When LarpCheck has no verdict to give**, a policy decides, set separately for paper and live trading:

  | Setting | Default | No verdict means |
  |---|---|---|
  | `larpcheck.paper_policy` | `fallback` | the other safety checks (MEME OS, RugCheck, Jupiter, GMGN, the honeypot test) decide |
  | `larpcheck.live_policy` | `fallback` | the same; `strict` (no buy) only makes sense with `spend_credits: true`, since few coins have a verdict otherwise |

  "No verdict" covers six distinct cases, each with its own machine-readable reason (`SafetyReport.category`): an explicit bad verdict (`larpcheck_bad_verdict`, blocked under both policies), no verdict yet (`larpcheck_no_verdict`), an outage (`larpcheck_outage`), no API key (`larpcheck_no_key`), credits used up (`larpcheck_no_credits`), and a check that is still running (`larpcheck_pending`: the buy waits up to `pending_max_minutes`) or didn't finish in time (`larpcheck_timeout`). A bad verdict seen earlier keeps blocking a coin even while LarpCheck is down. Under `strict`, a meme with no verdict isn't bought either (`memes: off` leaves memes out of LarpCheck).
- **Counters** in the log and on the dashboard: `larpcheck_rejected`, `larpcheck_unavailable`, `larpcheck_fallback_allowed`, `larpcheck_pending`.
- **A coin nobody has checked**: with `spend_credits: true`, it gets a check started (`on_unchecked: check`), spending one of your daily credits (`max_checks_per_day`); `reject` never buys one, `allow` starts nothing and leaves it to the policy. With `spend_credits: false` (the default) nothing is started and the policy decides.
- **Older config files**: `require_verdict`, `fail_closed`, `on_no_credits` and `on_unavailable` are read and translated with a warning; they can only make the paper policy stricter.
- **Exits never depend on LarpCheck.**
- **In the dashboard:** the Scanner shows blocked coins as *Unsafe: larpcheck …* with an **evidence** link to the check's page. Coins it couldn't get a verdict for show as *No LarpCheck verdict: …*.

Create an API key at https://larpcheck.app/me. Provide it as `LARPCHECK_API_KEY`, or in `~/.config/larpcheck/api_key`. Without a key, the free lookups don't run either and the other checks decide (fallback); under a `strict` policy no positions open. Exits still run.

**Held coins.** LarpCheck keeps watching after a buy. Every 5 minutes it re-reads the verdict of each coin held (free). When a coin is flagged, the agent first reads LarpCheck's reasoning: the summary, the claim and whether it held up, each risk finding with its evidence, and what would change the picture. Then it sells:

| LarpCheck's view of a held coin | Action |
|---|---|
| LARP or SCAM | sell 100% |
| stamped RIGGED (any verdict) | sell 100% |
| LIKELY LARP stamped NEUTRAL or SKETCHY | sell 100% |
| LIKELY LARP stamped **OK**, and **never stamped RIGGED** in any check | sell 80%, keep 20% as dust |
| LIKELY LARP or LIKELY REAL and **anything changes** (a new check, a different verdict or coin stamp) | 80% + 20% dust if it's still LIKELY, stamped OK and never RIGGED; otherwise 100% |
| REAL / PARTLY REAL / UNCLEAR, or LIKELY REAL unchanged, and not RIGGED | hold |

- **Dust** gets no stop loss, take-profit or time stop, and it doesn't use one of the open-position slots. It's sold when you close it (the dashboard's **Close**, or **Close all**), or when it stops qualifying: a later check stamps it RIGGED or anything other than OK, or its verdict is no longer LIKELY LARP/LIKELY REAL. That's re-checked every 5 minutes, for free.
- **Where to read why:** the dashboard's positions table shows each coin's LarpCheck verdict, and the panel under it lays out why a coin was flagged. The trade journal records the verdict too.
- **Full reports:** they're open for checks you ran. For someone else's check, opening it costs a credit: only with `spend_credits: true` (`max_report_opens_per_day`); otherwise the agent uses the free headline and stamp line.
- **A held coin bought before it was checked** gets one check started for it, with `spend_credits: true` only.

The recorder keeps to RugCheck, so backtests don't replay LarpCheck verdicts yet.

## Learning from your trades

Besides `state/trades.csv`, the agent now writes two files that turn trades into lessons:

- `state/entries.csv`: one row per buy with the token's numbers at that moment: lane (momentum or launch), score, liquidity, market cap, age, volume, buy/sell ratios, 1h and 5m change, LarpCheck verdict and coin stamp.
- `state/after_exit.csv`: after a position is fully sold, the coin is watched for 12 hours. Its highest and lowest price versus the sale price are written when the window ends. This is how you see "it went up after we sold".

```bash
memecoin-agent -c config.yaml report                                  # state/trades.csv (all time)
memecoin-agent -c config.yaml report --trades trades_last_24h_to_*.csv  # or a downloaded slice
```

The report ends with an **edge check** per lane: is the profit real, or luck? It shows:
- the 90% range of the average trade, resampled a whole day at a time (trades on one day share that day's market);
- the profit without the three best trades;
- a verdict: too early (under 30 trades or 5 days), losing, unclear, fragile (it's the best trades), promising, or real (profitable without the best 3, over a week and 100+ trades).

Use that last line before trusting any lane with real money.

The report shows win rate, average result and profit for each way a trade ended (stop loss, trailing stop, time stop, take profit, LarpCheck flag, liquidity pulled, manual), and, for trades bought after this update, by lane, liquidity, token age, 1h change at entry, score and LarpCheck verdict. The "after the sale" table shows, per exit kind, the average high and low in the next 12 hours and the share of coins that rose more than 50%. Use it to see whether the stop loss is too tight or the hold too short, and which kinds of tokens lose. Below about 30 trades per row it's an anecdote, not a pattern.

## Dashboard

`memecoin-agent -c config.yaml ui` runs the same trading loop as `run`, plus a
local web dashboard at <http://127.0.0.1:8787>. It opens in your browser
automatically; `--no-browser` and `--port` change that.

![Dashboard overview](docs/dashboard.png)

- **Overview**:
  - equity, today's PnL, realized and unrealized PnL, cash and session win rate;
  - an equity chart (1H / 24H / 7D / All) with a hover readout and a table view;
  - open positions, with each token's logo (from DexScreener; a letter badge when there is none), its exit plan, liquidity change since entry and LarpCheck verdict; click a row for its actions (the **Agent** switch, sell 25%, 50% or all);
  - how close you are to each risk limit;
  - live activity: the latest buys, sells, scans and warnings from the log;
  - recent trades.
- **Scanner**: every token from the last scan, with its score, key metrics and verdict. The verdict is *Bought*, *Passed filters*, *Unsafe: …* (the RugCheck reason) or the exact filters it failed. This is the place to tune your filters.
- **Trades**: the trade journal, with transaction links in live mode, and downloads: this session's trades, the last 1–24 hours, or all of them.
- **Activity**: the agent's log, live, filterable to trades or to warnings.
- **Backtest**: pick a recording, enter `section.key=value` overrides, and get the report, equity curve, exit breakdown and every round trip. It runs on a copy of the config and never touches the live agent.
- **Settings**: the active config, read-only, with API keys masked.

Header controls:

- **Pause entries** stops new buys; exits keep running.
- **Close all** sells everything, after a confirmation.
- **Scan now** runs a scan immediately.

The dashboard reflects the live process, so stopping `ui` stops trading. Equity
history is saved to `state/equity.csv`, so the chart survives restarts.

**Security.** The dashboard can sell your positions, so:

- It listens on 127.0.0.1 only.
- Every API call needs a random per-session token that only the served page holds. Other websites can't trigger actions or read your data.
- Local mode without a password rejects unexpected Host headers (blocking DNS-rebinding attacks).
- Other sites can't embed it in a frame (blocking clickjacking).

To reach it from another device, set `MEMECOIN_UI_PASSWORD` and pass `--host 0.0.0.0`. It refuses to bind publicly without a password. Put it behind HTTPS (for example, an SSH tunnel or a reverse proxy) before exposing it beyond your LAN.

### Share a read-only website with friends

The dashboard also serves a separate view at `/share`. Friends can see percentage returns,
open token symbols, trade counts, and recent buy/sell activity. It does not expose cash,
position amounts, wallet details, configuration, logs, downloads, or trading controls.
Sharing is off until `MEMECOIN_SHARE_PASSWORD` is set. Use a different, long password from
`MEMECOIN_UI_PASSWORD`; the owner password still grants full control at `/`.

For a website reachable on the internet, run the existing Docker Compose setup on a server
with a domain pointed at it and ports 80/443 available. Set `DOMAIN`, `MEMECOIN_UI_PASSWORD`,
and `MEMECOIN_SHARE_PASSWORD` in `.env`, then run `docker compose up -d --build`.
Caddy serves HTTPS; give friends `https://your-domain/share` and the share password.
Keep the owner password private. Running a separate copy on the server starts a separate
portfolio; the site reflects the agent running there. A local `ui` run can show the friend
view at `http://127.0.0.1:8787/share` before you deploy.
The server's default config is a paper trader without the sniper lane; to use the faster
sniper scan there, copy the `agent`, `feeds`, and `sniper` settings from
`config.sniper.example.yaml` into `deploy/server.yaml` and redeploy.

## Trade files

Every fill is appended to one file, `state/trades.csv`, as it happens: all trades, for all time.
Download the part you want, whenever you want:

| What | Dashboard (**Trades** tab) | Telegram |
|---|---|---|
| This session's trades (since the agent started) | **This session's trades** | `/csv session` |
| The last 1 to 24 hours | **Last** [hours] **Download** | `/csv 6` (any number from 1 to 24) |
| Every trade | **All trades** | `/csv` or `/csv all` |

- Files are named for what they hold, e.g. `trades_last_6h_to_2026-10-28_1500_UTC.csv`.
- Columns: time (UTC), side, mint, symbol, token amount, USD value, price, fee, reason, realized PnL,
  transaction signature (live mode).
- The hourly files in `exports/` are gone; an old `exports/` folder can be deleted.

## Telegram bot

The agent can report to a Telegram chat and take commands from it: trade alerts as they happen,
trade downloads, and control from your phone.

**Set up** (once):

1. In Telegram, open **@BotFather**, send `/newbot`, pick a name and a username ending in `bot`.
   It replies with a bot token. Treat it like a password.
2. Give the agent the token: the `TELEGRAM_BOT_TOKEN` environment variable, or put it in
   `~/.config/memecoin-agent/telegram_token`.
3. Start the agent and send your bot any message. Until you're on its allowed list it answers only
   with your chat id. Set `TELEGRAM_CHAT_ID` to that number (several: comma-separated), or list it
   under `telegram.allowed_chat_ids`, and restart. The bot says "Agent started" in your chat.

**Commands:**

| Command | What it does |
|---|---|
| `/status` | Equity, today's PnL, positions used, whether entries are open, LarpCheck checks left |
| `/positions` | Each open position: value, PnL, time held, LarpCheck verdict, chart link |
| `/trades` | The last 10 trades |
| `/csv`, `/csv session`, `/csv 6` | Trades as a CSV file: all of them, this session's, or the last 1–24 hours |
| `/pause`, `/resume` | Stop or allow new buys (exits always keep running) |
| `/scan` | Scan for entries now |
| `/close SYMBOL` | Sell one position (the mint address works too) |
| `/closeall yes` | Sell everything, dust included |
| `/buy ADDRESS USD [chain] [manual]` | Paper-buy any token, e.g. `/buy 0xded8…79cc 50 robinhood`; add `manual` if only you should sell it |
| `/sell SYMBOL 50` | Sell part of a position (a percentage) |
| `/agent SYMBOL on\|off` | Whether the agent's exits apply to a position |

**Safety:**

- Only allowed chats can use the bot; anyone else is told their own chat id and nothing more.
- Commands sent while the agent was off are dropped on start, so an old `/closeall` never fires later.
- `telegram.allow_controls: false` turns the bot into reports only.
- Messages are plain text, so token names from the market can't format or fake anything.
- The bot token never appears in logs.
- If Telegram is down or rejects the token, the agent keeps trading without it.

One bot token belongs to one running agent. If two copies use the same token (say, your PC and a server), only one
of them gets each command. The log then warns that another program is reading the bot's messages.

## Discord calls

Every automatic buy is posted to a Discord channel as a call, at the moment the paper buy is made:

- the coin, its contract, chain and DEX, market cap, liquidity, age, volume, buy/sell counts and price changes;
- the safety result (or an UNCHECKED warning), why it was picked, and the paper buy's size and price;
- a description when one is found: GMGN's token info first, then the project's own DexScreener profile;
- links to DexScreener, GMGN and the project's website and socials.

Each call also carries, where the data exists:

- a score out of 10 and a label (LOW-CAP, LAUNCH, VOLATILE...);
- the last 15 minutes' move and volume against the 15 minutes before (GeckoTerminal);
- holders, top-10 share, dev, bundlers, snipers, insiders, fresh wallets and creator history (GMGN), holders and
  organic score (Jupiter), and how much of the pool is locked or burned (RugCheck);
- known traders (KOLs): how many bought, who and when, and how many already sold (GMGN's KOL feed);
- LarpCheck's verdict with a link, only when someone already checked the coin (lookups spend no credits);
- a Bubblemaps link (Solana, Ethereum, BSC, Base, Arbitrum, Polygon, Avalanche, Tron and a few more);
- Robinhood Chain coins: a **Building (HEY Research)** line from [HEY Research Lab](https://heyresearch.xyz) (free, no
  key): whether the project is shipping, its counted ships and commits in the last 30 days, its last ship, whether the
  builder is verified and whether the project itself names this token's contract. It is shown, never used to buy or
  skip a coin. Turn it off with `caller.hey_research: false`;
- a short Best / Worst list.

The KOL counts are also written to the scan log (`kol_bought`, `kol_sold`), and `memecoin-agent scans` compares coins
most of whose KOL buyers already sold with the rest. Set `kols.skip_sold_share` (e.g. 0.75) only once that
comparison shows those coins doing worse.

### MEME OS

Safety checks run in this order on every coin the agent would buy: LarpCheck, MEME OS X-Ray, then RugCheck,
Jupiter and GMGN (and the honeypot round trip). When MEME OS is out of credits or down, it passes the coin on and the
original checks decide; LarpCheck does the same (`paper_policy` and `live_policy`: `fallback`). The original checks
always run.

With a MEME OS key (`MEMEOS_API_KEY`), each candidate gets an X-Ray report (5 credits). A verdict in
`memeos.reject_verdicts` (HIGH RISK and worse) skips the coin; CAUTION does not, since X-Ray gives every new, thin
coin CAUTION at most. Discord calls show the verdict, score, flags and authorities with a link to the report, and
the share of supply held by wallets funded from the same source (bundle check, 35 credits), read only while
`bundle_min_credits` (500) or more are left so a small balance such as the free checks goes to the buy checks.
When the balance can't pay for another X-Ray, or MEME OS answers 402, X-Ray switches off for the day.

When LarpCheck has no verdict to give (no credits, no key, down, unchecked, or a check that didn't finish), the other
safety checks decide (`larpcheck.paper_policy` and `live_policy`: `fallback`); a bad verdict LarpCheck already has
blocks a coin either way.

Follow-ups at 15 minutes, 1 hour and 4 hours show the move since the call, and a daily recap (00:00 UTC) shows
the last 24 hours: how many calls, how many went up 50% or doubled, the median after an hour, and the best.

Set it up: in the Discord channel, **Edit Channel -> Integrations -> Webhooks -> New Webhook -> Copy Webhook URL**.
Put it in the `DISCORD_WEBHOOK_URL` environment variable (or `.env` on the cloud server), never in the config, and
set `caller.enabled: true`. Anyone with the URL can post to the channel.

**Not seeing calls?** Run `memecoin-agent -c config.yaml callertest`. It posts one TEST call for a live coin through the
same report and data sources the agent uses (with your keys; MEME OS only with `--with-memeos`, since it spends
credits) and prints Discord's answer. In the agent's log, "Called SYMBOL on Discord" means a call went out; "Discord
post rejected: HTTP 400: ..." shows Discord's own reason. A call Discord doesn't take is retried on the next ticks (up
to 5 times, kept across restarts), and if the full report can't be built (a data source failing), a basic call with
the coin, contract, links and paper buy goes out instead.

### Chains without a safety check (Elysium)

No honeypot or tax checker covers Elysium, so its coins skip the safety step. They are found through DexScreener's
search, qualify on their own size and activity limits (`unchecked:` in the config; these coins are much smaller
than the other lanes allow), are paper-bought at a fixed $10, and are called as **UNCHECKED** with a warning that
they may be impossible to sell. They are never bought in live mode.

That guarantee doesn't rest on one check or on the config:

- **Explicit marker.** Coins on an unchecked chain carry `unchecked = True` on their snapshot, and their positions the
  `unchecked` lane. Elysium is also listed in the code (`ALWAYS_UNCHECKED_CHAINS`), so removing it from
  `unchecked.chains` or disabling the lane doesn't make its coins look checked: they are refused instead.
- **The agent** refuses an unchecked coin right before any executor sees it: in live mode, on any executor that
  reports itself live, or through any lane other than the unchecked lane (so it can't appear as a safety-approved
  trade). The copy and long-term lanes refuse unchecked chains too.
- **Every live executor** (Jupiter, PumpPortal) refuses to buy an unchecked coin, or anything off Solana, on its own,
  whatever the caller or the config says. Sells are never blocked, so an exit always works.
- **Paper buys are capped**: `unchecked.position_usd` (default $10) can't be set above $25, and the paper executor
  refuses anything larger. Trades are labelled UNCHECKED in the trade log, the dashboard and Discord, and reported as
  their own lane in `memecoin-agent report`.

## Run it 24/7 in the cloud

To keep paper trading while your computer is off, run the agent on a server. The
[`Dockerfile`](Dockerfile) packages it for that:

- It runs the web dashboard (`ui`) with [`deploy/server.yaml`](deploy/server.yaml), which is paper mode with the default strategy.
- Everything it keeps is written to `/data/state/`: portfolio, `trades.csv` (every trade), equity curve.
- Keys come from environment variables; see [`.env.example`](.env.example).
- It shuts down cleanly when the host stops or redeploys it, saving its state first.

The Docker Compose setup serves the owner dashboard and optional friend page through Caddy over HTTPS.
Set separate `MEMECOIN_UI_PASSWORD` and `MEMECOIN_SHARE_PASSWORD` values in `.env` before exposing it.

**Railway** (no command line needed):

1. Sign in at railway.com with GitHub. Create a project with **Deploy from GitHub repo** and pick this repository.
2. In the service's settings, set **Root Directory** to `memecoin-agent` and the branch to deploy.
   Railway finds the Dockerfile.
3. Under **Variables**, add `MEMECOIN_UI_PASSWORD`, `TELEGRAM_BOT_TOKEN`, `LARPCHECK_API_KEY`
   and, optionally, `GMGN_API_KEY`. If you enable a public domain and want the friend page,
   also add a different `MEMECOIN_SHARE_PASSWORD`.
4. Add a **Volume** to the service with mount path `/data`. Without it, every deploy starts a new paper wallet.
5. Deploy. Message your bot, add the chat id it replies with as `TELEGRAM_CHAT_ID`, and redeploy.

The service needs no public domain if you use only Telegram; the bot polls outward.
For a friend-accessible website use HTTPS on a domain and keep the owner password private.

**Any Linux VPS with Docker:**

```bash
git clone <this repo> && cd <repo>/memecoin-agent
cp .env.example .env && nano .env      # fill in the keys
docker compose up -d --build           # restarts by itself after crashes and reboots
docker compose logs -f                 # watch it
```

The server keeps its own paper portfolio, separate from your PC's. Two more things are shared between the copies:

- **LarpCheck's daily checks** come from the same key, so they're shared.
- **A Telegram bot token** belongs to one copy. Stop the agent on your PC, or give it its own bot.

To change the strategy on the server, copy settings from `config.example.yaml` into `deploy/server.yaml` and redeploy.

## Going live

Before you do, run `memecoin-agent -c config.yaml report` and read the edge check at the end: paper
results only count as an edge once they're profitable without the three best trades, over a week and
100+ trades. Paper fills already charge fees, price impact and the drift a real order suffers while it
lands (`execution.paper_latency_s`), but expect live to do somewhat worse: failed transactions,
priority fees and MEV aren't modelled.

1. `pip install -e '.[live]'` (adds `solders` for transaction signing).
2. Create a fresh wallet just for the bot, fund it with SOL, and export its key:
   - `SOLANA_PRIVATE_KEY`: a base58 string (Phantom export) or a JSON byte array, **or**
   - `SOLANA_KEYPAIR_PATH`: path to a `solana-keygen` JSON file.
3. In `config.yaml`:
   - set `execution.mode: live`;
   - set `execution.rpc_url` to a private RPC (Helius, Triton, QuickNode…). The public endpoint is rate-limited and slow.
4. `MEMECOIN_AGENT_CONFIRM_LIVE=yes memecoin-agent -c config.yaml run`

In live mode:

- Buys spend SOL. Cash is read from the wallet balance every tick, and `min_sol_reserve` (0.05 SOL) is always left for fees.
- Each swap is quoted by Jupiter, signed locally (the key never leaves the machine) and sent through your RPC.
- Fills are measured from on-chain balance changes, not from the quote.
- `memecoin-agent -c config.yaml close-all` sells everything immediately.

Known live-mode limitations:

- If a buy times out and lands later, the tokens sit in the wallet without being tracked. Check the wallet if you see `did not change ... balance` errors.
- The `status` command's "return vs start" figure compares against `starting_balance_usd`, not your real deposit.
- The launch feed only sees graduations that happen while the agent (or recorder) is running. Downtime leaves gaps, which DexScreener's feeds partly cover.

## Exit validation out of sample (`exitlab --validate`)

`memecoin-agent exitlab` replays your past entries under different exit settings. Choosing the best of those on the
same trades overfits, so `--validate` checks exits the way a forecast should be checked:

- **Chronological split**: training, validation and an optional final holdout (`--split 0.6,0.2,0.2`). Entries in an
  earlier period whose replay window reaches into the next one are dropped (`--purge-hours`, default the horizon), so
  no candle is used twice. The best strategy is picked on the training period only, and its out-of-sample rank shown.
- **Baselines**: your current exits, the previous defaults (50% stop, 70% leash), a fixed stop / take-profit
  (`--fixed-stop 30 --fixed-take 100`) and buy-and-hold to the horizon.
- **Frictions**: entry and exit latency (`--entry-latency 10 --exit-latency 10` seconds), slippage per side
  (`--slippage 1`), the paper fee per side, exit orders that fail and are decided again (`--fail-rate 0.05`), fills
  capped at a share of each candle's volume so a large sale takes several candles (`--max-volume-share 0.2`), partial
  exits, and a horizon (`--horizon 30` hours) after which what is left is sold at the last price.
- **Metrics per period**: net return (cost-weighted), win rate, median and average return with a 90% bootstrap
  interval, maximum drawdown (cumulative, in % of one stake), profit factor, worst trade, trades and time held. Each
  period is labelled IN-SAMPLE or OUT-OF-SAMPLE; periods under 30 trades carry a small-sample warning and under 10
  a "too few to judge" one.

Limits: minute candles hold no order book, so slippage and the volume cap are assumptions, not measurements; each
minute is replayed open, low, high, close; liquidity pulls aren't in the candles; and with a few dozen trades the
intervals are wide. On the 68 cached entries from October and November, the fixed 30%/100% baseline led on the
training period and finished level with the current exits out of sample (-12.4% and -12.8% net on the 14-trade
holdout), inside the noise. A strategy that only wins in-sample has shown nothing. The agent's live exits are not
changed by any of this.

## Backtesting

Backtests replay recorded market data through the production agent, strategy,
risk rules and paper fill model. So first, record. The easiest
way is to record while you paper trade: pass `--record`, set
`recorder.record_while_trading: true`, or click **Start recording** on the
dashboard's Backtest tab. To record without trading, use the standalone recorder:

```bash
memecoin-agent -c config.yaml record              # runs until Ctrl-C; --hours N to stop
```

The recorder polls discovery (DexScreener plus the launch feed) every 30 seconds.
It samples every discovered token for 12 hours, so a backtest sees what happened
after an entry, including for tokens your current filters would skip. It also
stores each token's RugCheck verdict and, when the sniper lane is enabled,
point-in-time wallet measurements for qualifying curve candidates. Output goes to gzipped hourly files in
`recordings/`. Run it on an always-on machine for a few days: hours of data are
noise.

Then replay it, changing parameters freely:

```bash
memecoin-agent -c config.yaml backtest
memecoin-agent -c config.yaml backtest --set filters.min_score=0.65 --set exits.stop_loss_pct=15
memecoin-agent backtest recordings/ --trades-out bt_trades.csv
```

```
Backtest 2026-01-01 00:00 -> 2026-01-01 23:59 UTC (24.0h, 283,215 records)
  Return          +93.50%   ($1,000.00 -> $1,934.99)
  Max drawdown    16.43%
  Round trips     68  (open at end: 0)
  Win rate        60.3%   avg win +55.9%   avg loss -32.1%
  Profit factor   2.58
  ...
  Exits           trailing stop: 31, stop loss: 22, time stop: 7, end of backtest: 5, liquidity pulled: 3
```

(That output is from the *synthetic* market, `record --synthetic`. Synthetic
sessions always write to `recordings-synthetic/`, so they never mix with real data. Use it to try the
workflow offline; its numbers mean nothing.)

**How faithful the replay is.** At simulated time T the agent sees only data
recorded at or before T:

- Discovery returns what discovery returned at the last recorded poll.
- A token that stopped being sampled looks unavailable, as it would live.
- Tokens with no recorded RugCheck verdict are rejected, as live (fail closed). `--assume-safe` overrides this.
- Early curve entries require a recent recorded wallet scan. Missing or stale scans block the buy.
- Open positions are sold at the last price when the replay ends. `--keep-open` leaves them open instead.

**What a backtest can't capture:**

- Price moves between 30-second samples. Stops fill at the next sample, which flatters them on fast dumps and rugs.
- Real slippage, MEV sandwiches and failed transactions.
- Your own buys moving the price. The fill model includes x*y=k price impact, but not other traders reacting.
- Tokens discovered 12h+ before they'd have been bought (outside `track_hours`).
- External profile, LarpCheck, GMGN and live transaction checks; these can reject an entry that replay accepts.
- New Pump.fun coins without a DexScreener curve-pair snapshot, including any price moves before indexing.

Treat backtest results as scenario estimates. Be wary of tuning parameters until one
recording looks great: hold some days back and check the result holds on them.

## Layout

```
memecoin_agent/
  agent.py           trading loop
  strategy.py        entry filters, momentum score, exit rules
  risk.py            sizing, exposure caps, daily loss halt, cooldowns
  portfolio.py       ledger, JSON state, CSV journal
  data/dexscreener.py, data/rugcheck.py
  data/gmgn.py       GMGN trending discovery + safety check (read-only API)
  data/larpcheck.py  LarpCheck pre-buy gate and held-coin reviews
  data/wallets.py    wallet scan (launch lane, early/small buys): launch-block bundles + RugCheck holders
  data/profile.py    tech vs meme, fake-chart and honeypot-settings checks (RugCheck report + metadata)
  data/route.py      sell-back check: Jupiter buy and sell quotes before a paper buy
  data/pumpportal.py real-time pump.fun graduation/launch websocket feed
  data/copytrade.py  copy lane: finds and vets wallets on GMGN, turns their buys into signals
  data/longterm.py   long-term lane: year-old, worn-down coins that still trade daily
  data/chain_safety.py   honeypot/tax checks for other chains (GMGN, GoPlus)
  data/trending.py   extra discovery: Jupiter and GeckoTerminal live lists
  edge.py            market regime gate, scan-log track record, conviction sizing
  lessons.py         post-mortems, bad-actor memory, learned rules (out-of-sample), `lessons`
  exitlab.py         replay past entries on minute candles under different exit settings
  scanlog.py         scan-everything log and its report
  execution/paper.py     simulated fills (fees + x*y=k price impact)
  execution/jupiter.py   live swaps; execution/solana_rpc.py
  recording.py       market-data recorder (gzipped JSONL)
  backtest.py        point-in-time replay + performance report
  simulation.py      offline synthetic market for demo/tests
  ui/runner.py       the session engine for run + ui: agent loop, recorder, controls, views
  export.py          trade downloads: this session, the last 1-24 hours, or all (slices of trades.csv)
  analytics.py       entry details, after-sale tracking, `report`
  telegram_bot.py    Telegram alerts, trade downloads and commands (Bot API long polling)
  statelock.py       one trader per state/ directory
  ui/server.py       stdlib HTTP server + auth; ui/static/ is the page (vanilla JS, no build)
tests/               pytest suite (HTTP and RPC mocked; real tx signing)
deploy/server.yaml   config for the Docker image (Dockerfile, docker-compose.yml)
```

Run the tests with `pytest`.

