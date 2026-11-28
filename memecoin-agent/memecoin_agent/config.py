"""Configuration: typed defaults, overridable from a YAML file."""

from __future__ import annotations

import dataclasses
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


@dataclass
class FilterConfig:
    """Entry filters. A token must pass every one of these to be considered."""

    quote_symbols: list[str] = field(default_factory=lambda: ["SOL", "USDC"])
    min_liquidity_usd: float = 12_000
    max_liquidity_usd: float | None = None
    # The normal momentum lane starts at $150k. The separate lowcap lane can use a tighter, smaller
    # market-cap range with its own position cap and mandatory wallet scan.
    min_market_cap_usd: float = 150_000
    max_market_cap_usd: float = 5_000_000
    min_age_minutes: float = 15  # most Solana rugs happen inside the first hour
    max_age_hours: float = 72
    min_volume_h1_usd: float = 10_000
    min_txns_h1: int = 80
    min_buy_sell_ratio_h1: float = 1.15
    min_buy_sell_ratio_m5: float = 1.0
    min_price_change_m5: float = 0.0
    min_price_change_h1: float = 5.0
    # Skip tokens that have already gone parabolic; chasing these is how you buy the top.
    max_price_change_h1: float = 250.0
    min_volume_to_liquidity_h1: float = 0.3
    # Composite momentum score threshold (0..1).
    min_score: float = 0.55
    # RugCheck: fail closed when the report is unavailable.
    require_rugcheck: bool = True
    max_rugcheck_score: float = 50.0
    reject_danger_risks: bool = True
    min_lp_locked_pct: float | None = None
    blacklist: list[str] = field(default_factory=list)
    # Extra mints to evaluate every scan, in addition to discovered ones.
    watchlist: list[str] = field(default_factory=list)
    # Early or small buys (younger than this, or a market cap under this) must also pass the wallet scan
    # (launch-block bundles, linked wallets, top holders, creator: limits under `launch:`).
    wallet_scan_below_age_minutes: float = 60
    wallet_scan_below_market_cap_usd: float = 50_000
    # Copy and long-term buys wait while the price is down this much over 5 minutes: a market buy into
    # a falling knife fills far below the quote (GMGN's one hard stop). null = off.
    max_drop_m5_pct: float | None = 10.0


@dataclass
class TakeProfitLevel:
    at_pct: float
    sell_fraction: float


@dataclass
class TrailTier:
    above_pct: float  # the runner's peak is at least this far above the entry price
    drawdown_pct: float  # ...then it is sold this far below that peak


@dataclass
class ExitConfig:
    # let_it_run: take the initials and half the profit out once, then let the rest run (the keys
    # from hard_stop_pct down). classic: the older stop loss / take profit levels / trailing stop.
    style: str = "let_it_run"
    # -- let_it_run ---------------------------------------------------------------------------------
    # Sell everything at this loss, checked every tick. Replaying 69 of the agent's real entries on minute
    # candles (`memecoin-agent exitlab`), stops of 25-35% did the same and both 20% and 40-50% did worse.
    hard_stop_pct: float = 30.0
    # A dip this deep starts reviews every dip_review_minutes. At a review, a dip still between
    # dip_watch_pct and dip_hold_max_pct is held if it is consolidating or accumulating; deeper, or
    # still sliding, it sells. Recovered above dip_watch_pct: the watch ends.
    # Only matters with a hard stop deeper than dip_watch_pct (the default stop is tighter, so it is off).
    dip_watch_pct: float | None = None  # null: no dip reviews, only the hard stop
    dip_hold_max_pct: float = 40.0
    dip_review_minutes: float = 30.0
    # Consolidating: since the last review it slipped no more than max_slide and either traded in a
    # range of max_range or buyers outnumbered sellers over the last hour (accumulating).
    consolidation_max_range_pct: float = 25.0
    consolidation_max_slide_pct: float = 10.0
    # Up this much: sell the initial cost plus secure_profit_share of the profit, keep the rest. Replaying
    # the agent's last 42 trades, +25% did best: 24 got their initials out (vs 16 wins before).
    secure_at_pct: float = 25.0
    secure_profit_share: float = 0.5
    # The rest (the runner) is sold in full once it is this far below its highest price since then:
    # runner_trail if set, else runner_drawdown_pct. Checked every runner_review_minutes (0: every tick).
    # No time stop on runners.
    runner_review_minutes: float = 0.0
    runner_drawdown_pct: float = 70.0
    # Instead of the formula above, sell this share of the position at secure_at_pct (null: the formula).
    secure_sell_fraction: float | None = None
    # A runner's allowed fall from its peak, by how far that peak is above entry (empty: runner_drawdown_pct
    # always). A small winner is held on a short leash, a big one gets room to breathe.
    # On the replay a fixed 70% leash was the worst setting tried: it gave most winners back.
    runner_trail: list[TrailTier] = field(default_factory=lambda: [
        TrailTier(above_pct=0.0, drawdown_pct=30.0),
        TrailTier(above_pct=100.0, drawdown_pct=40.0),
        TrailTier(above_pct=300.0, drawdown_pct=50.0),
    ])
    # The runner is sold if it comes back to this gain from entry (null: off). Checked every tick.
    runner_floor_pct: float | None = None
    # One more sale on the way up: at this gain sell runner_take_fraction of the runner (null: off).
    runner_take_at_pct: float | None = 100.0
    runner_take_fraction: float = 0.5
    # Before the initials are out: a position that was up protect_after_pct and falls back to
    # protect_floor_pct is sold near break-even instead of riding down to the stop (null: off).
    protect_after_pct: float | None = None
    protect_floor_pct: float = 1.0
    # Before the initials are out: held stall_minutes without ever being up stall_min_peak_pct = sold; the
    # slot goes to a coin that is moving (null: off).
    stall_minutes: float | None = 30.0
    stall_min_peak_pct: float = 5.0
    # Per-lane overrides of any key in this section, e.g. {lowcap: {hard_stop_pct: 30}}.
    lanes: dict[str, dict[str, Any]] = field(default_factory=dict)
    # -- classic ------------------------------------------------------------------------------------
    stop_loss_pct: float = 25.0
    take_profit_levels: list[TakeProfitLevel] = field(
        default_factory=lambda: [
            TakeProfitLevel(at_pct=50.0, sell_fraction=0.4),
            TakeProfitLevel(at_pct=120.0, sell_fraction=0.5),
        ]
    )
    # Trailing stop arms once the position is up `trailing_activation_pct` from entry,
    # then exits if price falls `trailing_stop_pct` from its peak.
    trailing_activation_pct: float = 30.0
    trailing_stop_pct: float = 20.0
    # -- both ---------------------------------------------------------------------------------------
    # Time stop: sell whatever is still held after this long (12 hours); let_it_run runners are exempt.
    max_hold_minutes: float | None = 720.0
    # A sharp liquidity drop versus entry is the classic rug signature: get out at once.
    liquidity_drop_exit_pct: float = 40.0
    # Liquidity leaving the pool beyond what the price move explains (a pool's liquidity moves with the
    # square root of its price): someone is withdrawing it. let_it_run only; null = off.
    lp_removed_exit_pct: float | None = 25.0


@dataclass
class RiskConfig:
    starting_balance_usd: float = 1_000.0
    position_size_pct: float = 5.0
    max_position_usd: float = 100.0
    min_position_usd: float = 10.0
    max_open_positions: int = 20  # dust doesn't count
    max_daily_loss_pct: float = 15.0
    max_daily_loss_usd: float | None = None  # a fixed dollar limit instead of the percentage
    token_cooldown_minutes: float = 180.0
    max_entries_per_hour: int = 6
    # Size by conviction: a candidate at its lane's minimum score gets conviction_floor of the usual size,
    # one at conviction_full_score or above gets all of it (momentum and low-cap lanes; the others have no
    # score threshold).
    conviction_sizing: bool = True
    conviction_floor: float = 0.6
    conviction_full_score: float = 0.75


@dataclass
class ExecutionConfig:
    mode: str = "paper"  # "paper" or "live"
    slippage_bps: int = 300
    # Paper mode: flat per-swap cost (DEX fee + priority fee) and a price-impact model.
    paper_fee_pct: float = 0.5
    paper_price_impact: bool = True
    # Seconds between deciding and a real fill landing. Paper fills move against you by the coin's
    # 5-minute move scaled to this delay, so fast movers cost what they would live. 0 = off.
    paper_latency_s: float = 6.0
    rpc_url: str = "https://api.mainnet-beta.solana.com"
    jupiter_base_url: str = "https://lite-api.jup.ag/swap/v1"
    jupiter_api_key: str | None = None
    priority_fee_max_lamports: int = 500_000
    min_sol_reserve: float = 0.05
    confirm_timeout_s: float = 60.0
    # Live mode honeypot guard: quote buy then sell back; refuse if the round trip loses more.
    max_roundtrip_loss_pct: float = 12.0


@dataclass
class AgentConfig:
    tick_seconds: float = 10.0  # exits are checked every tick
    scan_every_ticks: int = 2  # discovery scan every 20s
    max_candidates_per_scan: int = 250
    state_file: str = "state/state.json"
    trades_csv: str = "state/trades.csv"
    log_file: str | None = "state/agent.log"
    # Scan-everything data log: every coin scanned, its features, why it was rejected or skipped, and what its
    # price and liquidity did 15 min, 1 h and 4 h later (state/scans.csv). `memecoin-agent scans` reads it.
    scan_log: bool = True
    scan_log_file: str | None = "state/scans.csv"
    # Why candidates were blocked, by stage and reason (state/rejections.jsonl, state/telemetry.json);
    # `memecoin-agent blocked` reads it. A coin blocked again for the same reason within the window adds no row.
    telemetry: bool = True
    telemetry_dedupe_minutes: float = 60.0
    # If this file exists the agent opens no new positions (exits still run).
    kill_switch_file: str = "STOP"


@dataclass
class FeedConfig:
    """Real-time launch feed (PumpPortal websocket) merged into discovery."""

    # Pump.fun graduations: tokens that just got a real AMM pool. Low volume, high signal.
    pumpportal_migrations: bool = True
    # Every new pump.fun token (thousands a day, mostly still on the bonding curve).
    # Only useful if you loosen the liquidity/age filters to trade bonding-curve tokens.
    pumpportal_new_tokens: bool = False
    pumpportal_url: str = "wss://pumpportal.fun/api/data"
    # Mints are kept until older than filters.max_age_hours, or evicted once their
    # pool is clearly dead (30+ min after the event) so they stop using scan budget.
    # Lower this if you enable new_tokens to trade bonding-curve tokens.
    evict_below_liquidity_usd: float = 5_000.0
    max_buffered_mints: int = 2_000
    buffer_file: str | None = "state/feed.json"


@dataclass
class RecorderConfig:
    dir: str = "recordings"
    interval_s: float = 30.0
    discover_every_ticks: int = 2
    # Keep sampling each discovered token this long, so backtests see what happened after entry.
    track_hours: float = 12.0
    max_tracked: int = 400
    record_safety: bool = True
    # Record from inside `run`/`ui`, sharing the agent's data clients and launch-feed connection.
    record_while_trading: bool = False


@dataclass
class LarpCheckConfig:
    """LarpCheck (larpcheck.app) verdicts as a last gate before a buy, after the filters and RugCheck."""

    enabled: bool = True
    url: str = "https://larpcheck.app/mcp"
    # The LARPCHECK_API_KEY environment variable wins over this file.
    api_key_file: str | None = "~/.config/larpcheck/api_key"
    # LarpCheck charges credits to start a check and to open someone else's full report. Off: neither ever happens,
    # whatever on_unchecked, max_checks_per_day and max_report_opens_per_day say; only the free lookups run (a bad
    # verdict someone else got still blocks a buy and sells a held coin; Discord calls still show it).
    spend_credits: bool = False
    reject_verdicts: list[str] = field(default_factory=lambda: ["LARP", "LIKELY LARP", "SCAM"])
    # Coin stamps are OK / NEUTRAL / SKETCHY / RIGGED (how fair the coin is for a buyer).
    reject_coin_stamps: list[str] = field(default_factory=lambda: ["RIGGED"])
    min_coin_score: float | None = None
    # What happens when LarpCheck has no verdict to give: it is down, has no key, has no credits, has never
    # checked the coin, or a check it started hasn't finished. Chosen separately for paper and live trading:
    #   strict:   no buy
    #   fallback: the other safety checks (MEME OS, RugCheck, Jupiter, GMGN, the honeypot test) decide
    # A bad verdict (reject_verdicts / reject_coin_stamps) blocks the coin under both.
    paper_policy: str = "fallback"
    live_policy: str = "fallback"  # strict only makes sense with spend_credits on: few coins have a verdict otherwise
    # A coin nobody has checked yet: "check" (start one, spending a daily credit; buy only once it passes or,
    # under fallback, once the check is unavailable), "reject" (never buy it), or "allow" (start nothing; the
    # policy above decides).
    on_unchecked: str = "check"
    max_checks_per_day: int = 4
    # How long to hold off a buy while a check is running; after that the policy decides.
    pending_max_minutes: float = 5.0
    # Held coins: re-read LarpCheck's verdict every few minutes (free); when it flags one, read the
    # reasoning and sell. Coins rated one of dust_verdicts sell exit_sell_fraction and keep the rest
    # as dust; any other flagged coin (LARP, SCAM, RIGGED on another verdict) sells in full.
    exit_on_flag: bool = True
    exit_verdicts: list[str] = field(default_factory=lambda: ["LIKELY LARP", "LARP", "SCAM"])
    exit_coin_stamps: list[str] = field(default_factory=lambda: ["RIGGED"])
    dust_verdicts: list[str] = field(default_factory=lambda: ["LIKELY LARP", "LIKELY REAL"])
    # ...and only if the coin stamp is one of these and no check has ever stamped it RIGGED.
    dust_coin_stamps: list[str] = field(default_factory=lambda: ["OK"])
    exit_sell_fraction: float = 0.8
    # A held coin rated one of dust_verdicts whose LarpCheck view then changes (a new check, or a
    # different verdict or coin stamp) is sold the same way.
    sell_on_change: bool = True
    held_recheck_minutes: float = 5.0
    # Opening a full report of a check someone else ran costs a credit on the free plan.
    max_report_opens_per_day: int = 1
    # Memes (classify): "lookup" = only LarpCheck's free lookup: a bad verdict someone else got still
    # blocks the buy, but no verdict is required, no check is started and no credit is spent.
    # "full" = same rules as tech tokens. "off" = LarpCheck isn't consulted for memes at all.
    # Under strict, a meme with no verdict is not bought either ("off" leaves memes out of LarpCheck entirely).
    memes: str = "lookup"


@dataclass
class GmgnConfig:
    """GMGN OpenAPI (gmgn.ai): extra token discovery (trending) and a pre-buy safety check.
    Read-only data endpoints only need the API key; nothing here trades."""

    enabled: bool = True
    host: str = "https://openapi.gmgn.ai"
    # The GMGN_API_KEY environment variable wins; otherwise a GMGN_API_KEY=... line in this file
    # (the file `gmgn-cli config --apply` writes).
    api_key_file: str | None = "~/.config/gmgn/.env"

    discovery: bool = True
    trending_interval: str = "1h"  # 1m / 5m / 1h / 6h / 24h
    trending_limit: int = 100
    trending_order_by: str = "volume"
    # Server-side tags; GMGN's SOL defaults are renounced + frozen, sent explicitly here.
    trending_filters: list[str] = field(default_factory=lambda: ["renounced", "frozen", "not_wash_trading"])
    discover_every_s: float = 120.0
    # GMGN chain names used for trending discovery. DexScreener profile/boost discovery also
    # covers these chains without a GMGN key; unsupported safety sources fail closed later.
    discovery_chains: list[str] = field(default_factory=lambda: [
        "sol", "bsc", "base", "eth", "arbitrum", "polygon", "optimism", "avalanche",
        "monad", "robinhood", "hyperevm", "tron"])

    safety: bool = True
    max_rug_ratio: float | None = 0.3
    reject_wash_trading: bool = True
    max_top10_holder_rate: float | None = 0.35
    max_dev_team_hold_rate: float | None = 0.10
    max_creator_hold_rate: float | None = 0.10
    max_insider_hold_rate: float | None = 0.15
    max_bundler_rate: float | None = 0.30
    max_rat_trader_rate: float | None = 0.30
    max_sell_tax: float | None = 0.10
    max_fresh_wallet_rate: float | None = None
    max_creator_launches: int | None = None  # creator's previous launches (serial deployers)
    min_smart_wallets: int = 0  # require this many smart-money holders (0 = off)
    # GMGN's own pre-buy checklist (gmgn-skills gmgn-token-buy): soft warnings that are each
    # tolerable alone; a buy is refused once more than max_warnings of them fire (GMGN refuses at
    # two). null = off.
    max_warnings: int | None = 1
    warn_top10_holder_rate: float = 0.50
    warn_creator_hold_rate: float = 0.05
    warn_rat_trader_rate: float = 0.15  # insider ("rat") traders' share of volume
    warn_entrapment_rate: float = 0.30  # entrapment traders' share of volume
    warn_bot_degen_rate: float = 0.60
    warn_bundler_wallet_share: float = 0.05  # bundler wallets / holders
    warn_fresh_wallet_rate: float = 0.30
    warn_min_holders: int = 200
    # GMGN unreachable / rate limited: false = the other checks decide, true = skip the buy.
    fail_closed: bool = False
    # Your plan's rate (free 5, Plus 20, Pro 50): the agent, copy tracker and long-term scanner share it.
    rate_per_s: float = 5.0


@dataclass
class JupiterConfig:
    """Pre-buy check on Jupiter's free token data (Solana): coin factories, bot volume, shells and
    wash trading. See data/jupiter_tokens.py. null / 0 turns a rule off."""

    enabled: bool = True
    max_dev_mints: int | None = 1000  # the creator's coin count; most real devs launch 1-5
    factory_max_holders: int = 2000  # ...ruling out only coins that haven't found a crowd yet
    # Organic score (0-100, Jupiter's share of real, non-bot trading), judged only on coins old and
    # busy enough to have one: Jupiter leaves fresh coins at 0 until it scores them.
    min_organic_score: float | None = 20
    organic_min_age_hours: float = 1.0  # live: 4 of 4 unscored coins past an hour fell 33-100% in 20 min
    organic_min_volume_1h_usd: float = 20_000
    # Farmed volume on young coins: Jupiter's organic (non-bot) share of the last 24h of buying, and the share of
    # traders it counts as organic buyers. Live sample: the lowest of 31 trending coins under 48h old were 1.8% and
    # 0.59%; a bot-farmed coin bought on 16 Nov showed 0.09% and 0.05% (5 organic buyers among 9,148 traders)
    # while passing every rug check. Old coins are left out: arbitrage bots make most of their volume.
    min_organic_buy_share_pct: float | None = 0.5
    min_organic_buyer_share_pct: float | None = 0.2
    organic_share_max_age_hours: float = 48.0
    organic_share_min_buy_volume_usd: float = 20_000
    organic_buyers_min_traders: int = 2_000
    # Holders leaving: the holder count fell this much (%) over the last hour (null = off).
    max_holder_drop_1h_pct: float | None = 5.0
    shell_min_market_cap_usd: float = 1_000_000
    shell_max_holders: int = 100
    wash_max_holders: int = 150  # 24h turnover beyond GMGN's band among fewer holders = wash


@dataclass
class NarrativeConfig:
    """Narrative lane and gate (NewsCheck, newscheck.app; see data/newscheck.py). Needs a NewsCheck API key
    (free; NEWSCHECK_API_KEY or api_key_file). Every candidate's rundown is read (free plan: existing
    rundowns only); a coin with a strong story and a clean legit-or-larp verdict is bought while young and
    small, past the momentum filters. Coins the rundown calls RED FLAG / DEV EXIT / LARP are never bought."""

    enabled: bool = True
    api_key_file: str | None = "~/.config/newscheck/api_key"
    calls_per_minute: int = 24  # the free plan allows 30
    ttl_s: float = 600.0  # how long a rundown is reused
    miss_ttl_s: float = 120.0  # how long "nobody has checked it" is reused
    feed_limit: int = 50  # newest checks read as a discovery feed
    max_lookups_per_scan: int = 12
    # Stories that justify an early entry, and ones that rule a coin out.
    strong_catalysts: list[str] = field(default_factory=lambda: [
        "REAL NEWS", "PRODUCT", "LISTING", "VIRAL POST", "META", "NARRATIVE", "KOL PUSH"])
    block_catalysts: list[str] = field(default_factory=lambda: ["RED FLAG", "DEV EXIT"])
    block_verdicts: list[str] = field(default_factory=lambda: ["LARP", "LIKELY LARP", "SCAM"])
    min_confidence: int = 50
    min_legit_score: int = 35
    max_rundown_age_hours: float = 24.0
    require_rundown: bool = False  # true: buy nothing NewsCheck hasn't covered
    # Paid plans only: request a check for the best young coins that have no rundown yet (0 = never).
    max_new_checks_per_day: int = 0
    # -- the early-entry filters (looser than `filters:`; a story is the reason to buy) --------------
    min_age_minutes: float = 3.0
    max_age_minutes: float = 120.0
    min_liquidity_usd: float = 8_000.0
    min_market_cap_usd: float = 10_000.0
    max_market_cap_usd: float = 400_000.0
    min_txns_h1: int = 30
    min_buy_sell_ratio_h1: float = 1.1
    min_buy_sell_ratio_m5: float = 0.9
    min_price_change_m5: float = -8.0
    max_price_change_h1: float = 600.0


@dataclass
class ClassifyConfig:
    """Tech or meme, from the token's name, description and links (data/profile.py). Tech tokens
    (launchpads, AI agents, apps, protocols...) get the full LarpCheck gate; see larpcheck.memes."""

    enabled: bool = True
    extra_tech_words: list[str] = field(default_factory=list)  # added to the built-in list


@dataclass
class AuthenticityConfig:
    """Fake-chart check on every candidate, before any paid check: wash trading and bot churn, from
    DexScreener's numbers and RugCheck's holder count. Limits measured on live tokens: real active
    coins stayed under ~20x liquidity an hour and ~$400 of volume per holder; wash-traded ones ran
    50-200x and $1,000-8,000."""

    enabled: bool = True
    max_turnover_per_hour: float = 50.0  # 24h volume / liquidity, per hour of the pool's life (1-24h)
    max_volume_per_holder_usd: float = 1_500.0  # 24h volume / current holders
    max_trades_per_holder_h1: float = 8.0  # last hour's trades / current holders
    min_holders: int = 100
    reject_holder_correlation: bool = True  # RugCheck's "High holder correlation": wallets moving together
    # Bots spamming tiny trades to fake activity: real coins averaged $17+ a trade on the live sample,
    # the bot-run ones $4-5 (last hour, once it has 200+ trades).
    min_avg_trade_usd: float = 12.0
    # Already ran: a coin up this much in 6h is a late chase (or a pump being painted). null = off.
    max_price_change_h6: float | None = 500.0
    # Painted chart: a coin under a day old whose price rises while an hour's volume is under this share
    # of its market cap (real young coins traded 2.5%+ of their cap an hour on the sample). null = off.
    min_volume_to_mcap_h1: float | None = 0.02
    # Just dumped: the price the agent itself saw over the last 2 hours fell this far from its high.
    max_drawdown_from_high_pct: float | None = 50.0
    # Honeypot settings on the token itself (RugCheck's report): live mint or freeze authority, a
    # permanent delegate, a transfer hook, non-transferable or frozen-by-default accounts.
    reject_honeypot_mint: bool = True
    max_transfer_fee_pct: float = 5.0


@dataclass
class HoneypotConfig:
    """Before a paper buy, ask Jupiter to quote the buy and then selling it straight back (quotes only,
    no wallet). No sell route, or a round trip losing more than execution.max_roundtrip_loss_pct,
    means no buy. Live mode always does this in the executor."""

    sell_route_check: bool = True
    fail_closed: bool = True  # Jupiter unreachable: skip the buy


@dataclass
class LaunchConfig:
    """Launch lane: a token that trades $400k+ within its first 30 minutes is bought without the
    momentum filters, once a wallet scan clears it. RugCheck, GMGN and LarpCheck still apply."""

    enabled: bool = True
    max_age_minutes: float = 30.0
    min_volume_usd: float = 400_000.0
    min_liquidity_usd: float = 15_000.0
    # Skip a launch that is crashing right now (5-minute price change below this); null = off.
    min_price_change_m5: float | None = -20.0
    # A launch that qualified stays buyable this long while its wallet scan and LarpCheck finish.
    buy_window_minutes: float = 15.0
    # Wallet scan: the chain (execution.rpc_url) back to the launch block, plus RugCheck's holder report.
    # % of supply the wallets that bought in the launch block (bundles, plus the creator's own buy) took
    # then, or still hold now: the higher of the two must stay at or under this.
    max_bundle_pct: float = 30.0
    max_cluster_pct: float = 30.0  # % held by linked wallets (RugCheck insider networks / insider holders)
    max_creator_pct: float = 10.0
    max_top10_pct: float = 35.0  # top 10 holders, pools and lockers left out
    max_signature_pages: int = 150  # 1,000 transactions a page when walking back to the launch


@dataclass
class SniperConfig:
    """Opt-in, capped lane for Pump.fun tokens that are still trading on the bonding curve."""

    enabled: bool = False
    max_age_minutes: float = 15.0
    min_liquidity_usd: float = 5_000.0
    min_market_cap_usd: float = 5_000.0
    max_market_cap_usd: float = 500_000.0
    min_volume_h1_usd: float = 1_000.0
    min_txns_h1: int = 10
    min_buy_sell_ratio_h1: float = 1.0
    min_price_change_m5: float = -15.0
    max_position_usd: float = 25.0


@dataclass
class LowCapConfig:
    """Controlled post-launch lane for small Solana tokens below the momentum floor.

    Low-cap entries are intentionally narrower than the normal lane: the token must
    have aged past the first minutes, show usable liquidity and activity, and pass
    the wallet scan before the usual safety gates run.
    """

    enabled: bool = True
    # ``*`` follows every chain returned by DexScreener. Unsupported chains still fail closed at
    # ChainSafety (no honeypot/tax verdict = no buy), so broad discovery does not weaken the guard.
    chains: list[str] = field(default_factory=lambda: ["*"])
    quote_symbols: list[str] = field(default_factory=lambda: [
        "SOL", "USDC", "USDT", "WBNB", "BNB", "WETH", "ETH", "BUSD", "DAI"])
    min_age_minutes: float = 20.0
    max_age_minutes: float = 360.0
    min_market_cap_usd: float = 25_000.0
    max_market_cap_usd: float = 150_000.0
    min_liquidity_usd: float = 15_000.0
    min_volume_h1_usd: float = 15_000.0
    min_txns_h1: int = 100
    min_buy_sell_ratio_h1: float = 1.10
    min_buy_sell_ratio_m5: float = 0.95
    min_price_change_m5: float = -5.0
    min_price_change_h1: float = 0.0
    max_price_change_h1: float = 150.0
    min_volume_to_liquidity_h1: float = 0.50
    min_score: float = 0.35
    max_position_usd: float = 25.0
    # Don't buy the top of a 5-minute spike (null = off).
    max_price_change_m5: float | None = 40.0
    # Still trading now: the last 5 minutes carry at least this share of the hour's volume (an even hour is
    # 8%). null = off.
    min_volume_m5_share: float | None = 0.03
    # Confirmation: bought only when it still qualifies this many seconds after it first did, without having
    # slipped more than confirm_max_slip_pct since. 0 = buy on first sight.
    confirm_seconds: float = 30.0
    confirm_max_slip_pct: float = 8.0


@dataclass
class DiscoveryConfig:
    """Extra discovery (data/trending.py): Jupiter's and GeckoTerminal's live lists of what is trading now.
    Free, no key. Coins outside market cap min_market_cap_usd..filters.max_market_cap_usd are dropped."""

    enabled: bool = True
    jupiter_lists: list[str] = field(default_factory=lambda: [
        "toporganicscore/5m", "toptrending/5m", "toptraded/5m", "toporganicscore/1h", "toptrending/1h"])
    gecko_durations: list[str] = field(default_factory=lambda: ["5m", "1h"])
    per_list: int = 100
    refresh_s: float = 120.0  # one full round; the lists are refreshed one at a time across it
    min_market_cap_usd: float = 10_000.0
    min_liquidity_usd: float = 5_000.0


@dataclass
class RegimeConfig:
    """Market regime (edge.MarketRegime): while the market itself is falling, the automatic lanes listed in
    `lanes` open nothing new. Exits, copy trades, long-term holds and manual trades are not affected."""

    enabled: bool = True
    window_minutes: float = 15.0
    min_volume_h1_usd: float = 5_000.0  # coins counted for breadth
    min_coins: int = 30  # fewer coins in a scan: breadth isn't judged
    min_breadth: float | None = 0.25  # share of scanned coins up over the last hour (null = off)
    max_sol_drop_h1_pct: float | None = 4.0  # SOL's own fall over the last hour (null = off)
    lanes: list[str] = field(default_factory=lambda: ["momentum", "launch", "lowcap", "narrative", "sniper"])


@dataclass
class LearningConfig:
    """Track record (edge.ScanHistory): the agent's own scan log (agent.scan_log_file) says what earlier coins
    like a candidate did. Silent until a group has enough finished rows (a row takes 4 hours to finish)."""

    enabled: bool = True
    reload_minutes: float = 30.0
    max_rows: int = 20_000  # newest rows used
    min_lane_samples: int = 30  # coins that passed the same lane
    min_band_samples: int = 100  # else: coins of the same size, age and buy pressure
    max_rug_rate: float | None = 0.5  # skip a group in which more than this share rugged (null = off)
    min_avg_ret_1h: float | None = -20.0  # skip a group whose average 1h return was below this (null = off)
    # Position size: a group averaging +scale_ret_1h% an hour gets max_size_factor, one at -scale_ret_1h%
    # gets min_size_factor, straight line in between.
    scale_ret_1h: float = 20.0
    min_size_factor: float = 0.6
    max_size_factor: float = 1.25


@dataclass
class LessonsConfig:
    """The agent learning from its own mistakes (lessons.Lessons; read it with `memecoin-agent lessons`).

    - Post-mortems: every closed losing trade gets a label (rug, LarpCheck flag, sold too early, chased a pump,
      slow bleed, stopped out).
    - Bad actors: the deployer wallet, website and X account of a coin that rugged us are remembered, and new coins
      tied to any of them are skipped.
    - Learned rules: entry patterns our losing trades shared, learned on older trades and kept only when they also
      lose on the newest trades the learner never saw (used once, pass or fail; older trades still open when those
      began are left out of learning). An active rule can only skip a coin or halve its size; it
      expires after expiry_days unless it still holds up, and is retired early when the coins it skipped did well.

    Nothing here removes or loosens a check."""

    enabled: bool = True
    file: str = "state/lessons.json"
    block_bad_actors: bool = True
    bad_actor_days: float = 90.0  # a remembered deployer, site or X account is forgotten after this
    rug_loss_pct: float = 80.0  # a closed trade losing this much (or exited as "liquidity pulled") counts as a rug
    resolve_deployer: bool = True  # look up each candidate's deployer (RugCheck on Solana, GoPlus on EVM chains)
    # Shared deployers (launchpad factories) are never remembered: blocking one would block every coin it launches.
    ignore_deployers: list[str] = field(default_factory=lambda: ["0x3711cea4feade896c913c68f01eda97cb06d1a42"])
    learn_rules: bool = True
    auto_apply: bool = True  # validated rules switch on by themselves (paper and live); false: shown only
    relearn_hours: float = 6.0
    min_trades: int = 60  # finished trades with entry data before any rule is learned
    # Trades by time: learning (the oldest), validation (holdout_share: each rule's one pass/fail test), final
    # (final_share, the newest: used for no decision, only to measure the rules that passed). 0 = no final period.
    holdout_share: float = 0.25
    final_share: float = 0.2
    min_matched_train: int = 8
    min_matched_test: int = 4
    max_match_share: float = 0.4  # a rule may not match more than this share of trades (it would stop trading)
    min_gap_pct: float = 10.0  # matched trades must average this many points worse than the rest (learning set)
    skip_below_pct: float = -15.0  # matched learning trades averaging below this: skip; otherwise half size
    max_active: int = 3
    expiry_days: float = 14.0
    retire_min_skipped: int = 10  # retire a skip rule once this many coins it skipped are measured...
    retire_avg_ret_1h: float = 5.0  # ...and they averaged at least this 1h return (they did fine)
    weekly_post: bool = True  # "what I learned" to Discord (needs the caller's webhook)
    weekly_post_weekday: int = 0  # Monday
    weekly_post_hour_utc: int = 1


@dataclass
class ExportConfig:
    """No longer used: the hourly trade files are gone. Every trade is in agent.trades_csv, and the
    dashboard and Telegram download this session's, the last 1-24 hours' or all of them. Kept so
    config files that still have an export: section load."""

    enabled: bool = True
    dir: str = "exports"
    every_minutes: int = 60


@dataclass
class TelegramConfig:
    """Telegram bot: trade alerts, trade downloads (/csv) and remote control from your phone.
    On whenever a bot token is configured (TELEGRAM_BOT_TOKEN, or token_file)."""

    enabled: bool = True
    token_file: str | None = "~/.config/memecoin-agent/telegram_token"
    # Only these chats can use the bot; the TELEGRAM_CHAT_ID environment variable (comma-separated)
    # adds to the list. Message the bot from a chat that isn't listed and it replies with its id.
    allowed_chat_ids: list[int] = field(default_factory=list)
    notify_trades: bool = True
    send_exports: bool = True  # no longer used (there are no hourly files); /csv downloads trades
    # /pause, /resume, /scan, /close and /closeall. Off = the bot only reports.
    allow_controls: bool = True


@dataclass
class CopyConfig:
    """Copy lane: low caps (under filters.min_market_cap_usd) are bought only when a tracked wallet
    buys them, on any chain GMGN covers. Needs a GMGN API key. Other chains are paper-only."""

    enabled: bool = True
    chains: list[str] = field(default_factory=lambda: ["sol", "bsc", "base", "eth", "robinhood"])  # GMGN names
    # Which wallets. Found in GMGN's smart-money and KOL trade feeds and among the top traders of
    # trending tokens, then vetted on their last 30 days:
    min_win_rate: float = 0.10
    max_win_rate: float = 0.30
    min_wallet_age_days: float = 60  # first funded at least this long ago
    min_losing_trades: int = 3  # has taken losses, not a 100%-hit insider wallet
    min_trades_30d: int = 10  # still active
    min_pnl: float | None = 0.0  # 30-day realized profit / cost: wins must outweigh the losses (null = off)
    # Copyable at all (GMGN's copy-tradeability score): a wallet that sells within seconds or trades at
    # bot pace has already exited by the time a copy lands. null / 0 = off.
    max_trades_30d: int | None = 4000  # ~1,000 a week is bot pace
    min_avg_hold_s: float = 60
    max_fast_flip_rate: float | None = 0.30  # share of round trips sold within 5 s (one activity call per wallet)
    max_wallets_per_chain: int = 15
    refresh_hours: float = 6.0
    wallets: list[str] = field(default_factory=list)  # always tracked: "chain:address" (plain address = sol)
    # Which buys: a real buy (not a transfer in, not the wallet's own launch) of a low cap.
    min_market_cap_usd: float = 5_000
    min_liquidity_usd: float = 5_000
    min_wallet_buy_usd: float = 50
    max_signal_age_minutes: float = 10
    min_wallets: int = 1  # tracked wallets that must have bought it
    poll_seconds: float = 3.0  # one wallet's activity per poll, within GMGN's rate budget
    position_usd: float | None = None  # null: the usual risk sizing
    state_file: str = "state/copy_wallets.json"
    fail_closed: bool = True  # no honeypot/tax check available on that chain: skip the buy


@dataclass
class LongTermConfig:
    """Long-term lane: coins over a year old that wore down gradually but still trade every day, with
    big holders still in. Bought with their own budget and slots; held without a time stop."""

    enabled: bool = True
    chains: list[str] = field(default_factory=lambda: ["solana", "ethereum", "bsc", "base", "robinhood"])
    watchlist: list[str] = field(default_factory=list)  # "chain:address"; the age rule doesn't apply to these
    discovery: bool = True  # GMGN: tokens over min_age_days old, ranked by 24h volume (needs a GMGN key)
    rescan_hours: float = 6.0
    min_age_days: float = 365
    min_liquidity_usd: float = 20_000
    min_market_cap_usd: float = 50_000
    max_market_cap_usd: float = 10_000_000
    min_volume_h24_usd: float = 2_000
    min_buys_h24: int = 25  # still gets daily buys
    min_active_days: int = 25  # of the last 30 daily candles, days with trading
    min_drawdown_from_high_pct: float = 60  # worn down: this far below its high
    max_daily_drop_pct: float = 40  # gradual: no single day in the last month fell more than this
    max_drop_7d_pct: float = 35  # bottoming: not still sliding hard this week
    min_holders: int = 300
    min_large_holders: int = 5  # holders with at least large_holder_usd (pools left out)
    large_holder_usd: float = 1_000
    position_usd: float = 50
    max_positions: int = 5
    hard_stop_pct: float = 50
    secure_at_pct: float = 100  # initials + half the profit out at 2x; the rest runs


@dataclass
class CallerConfig:
    """Calls to Discord: every automatic buy is posted as a call with a full report, then followed up.

    The webhook URL is read from the `webhook_env` environment variable, never from this file."""

    enabled: bool = False
    webhook_env: str = "DISCORD_WEBHOOK_URL"
    username: str = "Memecoin Caller"
    follow_up_minutes: list[float] = field(default_factory=lambda: [15, 60, 240])
    recap_hour_utc: int | None = 0  # daily recap of the last 24h of calls at this UTC hour (null = off)
    describe: bool = True  # look up a description (GMGN token info, then DexScreener's profile)
    hey_research: bool = True  # Robinhood Chain calls: HEY Research Lab's building activity (free, report only)
    state_file: str = "state/calls.json"


@dataclass
class MemeosConfig:
    """MEME OS (memeos.world) developer API. Key: the MEMEOS_API_KEY environment variable or api_key_file.
    X-Ray (5 credits) is one of the first safety checks, after LarpCheck; bundle clusters (35 credits) are read for
    Discord calls. When X-Ray is out of credits or unreachable, the other safety checks decide."""

    enabled: bool = True
    api_key_env: str = "MEMEOS_API_KEY"
    api_key_file: str | None = "~/.config/memeos/api_key"
    base_url: str = "https://memeos.world"
    xray: bool = True
    # X-Ray caps new, thin coins at CAUTION (no red flag is not proof of safety), so CAUTION never blocks.
    reject_verdicts: list[str] = field(default_factory=lambda: ["HIGH RISK", "SCAM", "RUG", "DANGER", "CRITICAL"])
    min_score: float | None = None  # e.g. 40: also skip scores in X-Ray's red band (under 40)
    reject_flags: list[str] = field(default_factory=list)  # X-Ray flag names that skip a coin, e.g. bundled_supply
    max_xray_per_day: int = 100  # 500 credits
    cache_minutes: float = 30.0
    bundle_on_calls: bool = True
    max_bundle_per_day: int = 10  # 350 credits
    # Bundle reads only while at least this many credits are left, so a small balance (the free checks) goes to
    # the buy checks rather than to the reports.
    bundle_min_credits: float = 500


@dataclass
class KolConfig:
    """Known traders (GMGN's KOL feed, needs a GMGN key): who bought each coin and how many already sold. Shown
    in Discord calls and logged in the scan log (kol_bought, kol_sold) so the skip rule can be tested before use."""

    enabled: bool = True
    chains: list[str] = field(default_factory=lambda: ["sol", "bsc", "base"])  # GMGN chain names
    poll_every_s: float = 60.0
    max_age_hours: float = 24.0
    # Skip a coin when at least skip_min_kols KOLs bought it and this share of them already sold (null = off:
    # turn it on once `memecoin-agent scans` shows those coins doing worse).
    skip_sold_share: float | None = None
    skip_min_kols: int = 3


@dataclass
class UncheckedConfig:
    """Chains no honeypot or tax checker covers (Elysium). Coins there are found, called with an UNCHECKED
    warning and paper-bought at a small fixed size; never bought in live mode. Size limits are its own,
    since these chains' coins are much smaller than the other lanes allow."""

    enabled: bool = True
    chains: list[str] = field(default_factory=lambda: ["elysium"])
    position_usd: float = 10.0
    quote_symbols: list[str] = field(default_factory=lambda: ["HYPE", "WHYPE", "USDC", "USDT", "USDT0"])
    discover_every_s: float = 120.0
    min_liquidity_usd: float = 3_000.0
    min_market_cap_usd: float = 3_000.0
    max_market_cap_usd: float = 500_000.0
    min_volume_h1_usd: float = 1_000.0
    min_txns_h1: int = 20
    min_buy_sell_ratio_h1: float = 1.0
    min_price_change_h1: float = -10.0
    max_age_hours: float = 72.0


@dataclass
class WatchConfig:
    """Read-only watchers (`memecoin-agent --watch`): alerts only, never trades. Off until enabled."""

    enabled: bool = False
    rpc_env: str = "ROBINHOOD_RPC_URL"  # the RPC URL is read from this environment variable, never from this file
    interval_s: float = 10.0
    alerts_file: str = "state/watch_alerts.csv"
    state_file: str = "state/watch_state.json"
    approvals: list[dict[str, Any]] = field(default_factory=list)  # {name, contract, getter, tokens}
    approval_events: list[dict[str, Any]] = field(default_factory=list)  # {name, contract, lookback_blocks}
    statics_repos: list[dict[str, Any]] = field(default_factory=list)  # {repo, path_prefix?, recent_hours?}
    statics_interval_s: float = 300.0
    github_token_env: str = "GITHUB_TOKEN"  # optional: raises GitHub's rate limit; read from the environment only


@dataclass
class Config:
    filters: FilterConfig = field(default_factory=FilterConfig)
    exits: ExitConfig = field(default_factory=ExitConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    execution: ExecutionConfig = field(default_factory=ExecutionConfig)
    agent: AgentConfig = field(default_factory=AgentConfig)
    feeds: FeedConfig = field(default_factory=FeedConfig)
    recorder: RecorderConfig = field(default_factory=RecorderConfig)
    larpcheck: LarpCheckConfig = field(default_factory=LarpCheckConfig)
    gmgn: GmgnConfig = field(default_factory=GmgnConfig)
    jupiter: JupiterConfig = field(default_factory=JupiterConfig)
    narrative: NarrativeConfig = field(default_factory=NarrativeConfig)
    classify: ClassifyConfig = field(default_factory=ClassifyConfig)
    authenticity: AuthenticityConfig = field(default_factory=AuthenticityConfig)
    honeypot: HoneypotConfig = field(default_factory=HoneypotConfig)
    launch: LaunchConfig = field(default_factory=LaunchConfig)
    export: ExportConfig = field(default_factory=ExportConfig)
    telegram: TelegramConfig = field(default_factory=TelegramConfig)
    copy: CopyConfig = field(default_factory=CopyConfig)
    longterm: LongTermConfig = field(default_factory=LongTermConfig)
    sniper: SniperConfig = field(default_factory=SniperConfig)
    lowcap: LowCapConfig = field(default_factory=LowCapConfig)
    regime: RegimeConfig = field(default_factory=RegimeConfig)
    discovery: DiscoveryConfig = field(default_factory=DiscoveryConfig)
    learning: LearningConfig = field(default_factory=LearningConfig)
    lessons: LessonsConfig = field(default_factory=LessonsConfig)
    watch: WatchConfig = field(default_factory=WatchConfig)
    caller: CallerConfig = field(default_factory=CallerConfig)
    unchecked: UncheckedConfig = field(default_factory=UncheckedConfig)
    kols: KolConfig = field(default_factory=KolConfig)
    memeos: MemeosConfig = field(default_factory=MemeosConfig)

    def validate(self) -> None:
        if any(m <= 0 for m in self.caller.follow_up_minutes):
            raise ValueError("caller.follow_up_minutes must all be > 0")
        if self.caller.recap_hour_utc is not None and not 0 <= self.caller.recap_hour_utc <= 23:
            raise ValueError("caller.recap_hour_utc must be 0-23 or null")
        if self.memeos.max_xray_per_day < 0 or self.memeos.max_bundle_per_day < 0:
            raise ValueError("memeos.max_xray_per_day and memeos.max_bundle_per_day must be >= 0")
        if self.kols.skip_sold_share is not None and not 0 < self.kols.skip_sold_share <= 1:
            raise ValueError("kols.skip_sold_share must be in (0, 1] or null")
        from .models import UNCHECKED_MAX_USD

        if not 0 < self.unchecked.position_usd <= UNCHECKED_MAX_USD:
            raise ValueError(f"unchecked.position_usd must be > 0 and at most ${UNCHECKED_MAX_USD:g} (a hard limit)")
        if self.watch.interval_s <= 0:
            raise ValueError("watch.interval_s must be > 0")
        for t in self.watch.approvals:
            if set(t) != {"name", "contract", "getter", "tokens"}:
                raise ValueError("each watch.approvals entry needs exactly: name, contract, getter, tokens")
        if self.watch.statics_interval_s < 60:
            raise ValueError("watch.statics_interval_s must be at least 60 (GitHub's unauthenticated limit)")
        for r in self.watch.statics_repos:
            if "repo" not in r or not set(r) <= {"repo", "path_prefix", "recent_hours"}:
                raise ValueError("each watch.statics_repos entry needs repo, and may set path_prefix or recent_hours")
        for e in self.watch.approval_events:
            if not set(e) <= {"name", "contract", "lookback_blocks"} or "contract" not in e or "name" not in e:
                raise ValueError("each watch.approval_events entry needs name and contract, and may set lookback_blocks")
        if self.execution.mode not in ("paper", "live"):
            raise ValueError(f"execution.mode must be 'paper' or 'live', got {self.execution.mode!r}")
        e = self.exits
        if e.style not in ("let_it_run", "classic"):
            raise ValueError("exits.style must be 'let_it_run' or 'classic'")
        if not 0 < e.hard_stop_pct <= 100 or not 0 < e.runner_drawdown_pct <= 100:
            raise ValueError("exits.hard_stop_pct and exits.runner_drawdown_pct must be between 0 and 100")
        if e.secure_at_pct <= 0 or not 0 <= e.secure_profit_share <= 1:
            raise ValueError("exits.secure_at_pct must be > 0 and exits.secure_profit_share between 0 and 1")
        if e.dip_watch_pct is not None and not 0 < e.dip_watch_pct <= e.dip_hold_max_pct:
            raise ValueError("exits.dip_watch_pct must be > 0 and no deeper than exits.dip_hold_max_pct")
        if e.dip_review_minutes <= 0 or e.runner_review_minutes < 0:
            raise ValueError("exits.dip_review_minutes must be > 0 and exits.runner_review_minutes >= 0")
        if e.secure_sell_fraction is not None and not 0 < e.secure_sell_fraction <= 1:
            raise ValueError("exits.secure_sell_fraction must be in (0, 1]")
        if any(not 0 < t.drawdown_pct <= 100 for t in e.runner_trail):
            raise ValueError("exits.runner_trail[].drawdown_pct must be between 0 and 100")
        for lane in e.lanes or {}:
            lane_exits(e, lane)  # raises on an unknown key
        if not 0 <= self.copy.min_win_rate <= self.copy.max_win_rate <= 1:
            raise ValueError("copy.min_win_rate and copy.max_win_rate are ratios: 0 <= min <= max <= 1")
        if not 0 < self.exits.stop_loss_pct < 100:
            raise ValueError("exits.stop_loss_pct must be between 0 and 100")
        if not 0 < self.exits.trailing_stop_pct < 100:
            raise ValueError("exits.trailing_stop_pct must be between 0 and 100")
        for lvl in self.exits.take_profit_levels:
            if not 0 < lvl.sell_fraction <= 1:
                raise ValueError("take_profit_levels[].sell_fraction must be in (0, 1]")
        if self.risk.max_open_positions < 1:
            raise ValueError("risk.max_open_positions must be >= 1")
        if self.risk.min_position_usd > self.risk.max_position_usd:
            raise ValueError("risk.min_position_usd cannot exceed risk.max_position_usd")
        if self.agent.scan_every_ticks < 1:
            raise ValueError("agent.scan_every_ticks must be >= 1")
        if self.gmgn.trending_interval not in ("1m", "5m", "1h", "6h", "24h"):
            raise ValueError("gmgn.trending_interval must be 1m, 5m, 1h, 6h or 24h")
        if not 0 < self.larpcheck.exit_sell_fraction <= 1:
            raise ValueError("larpcheck.exit_sell_fraction must be in (0, 1]")
        if self.larpcheck.on_unchecked not in ("allow", "check", "reject"):
            raise ValueError("larpcheck.on_unchecked must be 'allow', 'check' or 'reject'")
        for key in ("paper_policy", "live_policy"):
            if getattr(self.larpcheck, key) not in ("strict", "fallback"):
                raise ValueError(f"larpcheck.{key} must be 'strict' or 'fallback'")
        if self.recorder.interval_s <= 0 or self.recorder.discover_every_ticks < 1:
            raise ValueError("recorder.interval_s must be > 0 and recorder.discover_every_ticks >= 1")
        if self.larpcheck.memes not in ("lookup", "full", "off"):
            raise ValueError("larpcheck.memes must be 'lookup', 'full' or 'off'")
        if self.launch.max_age_minutes <= 0 or self.launch.buy_window_minutes < 0:
            raise ValueError("launch.max_age_minutes must be > 0 and launch.buy_window_minutes >= 0")
        if self.launch.max_signature_pages < 1:
            raise ValueError("launch.max_signature_pages must be >= 1")
        if self.sniper.enabled and not self.feeds.pumpportal_new_tokens:
            raise ValueError("sniper.enabled requires feeds.pumpportal_new_tokens: true")
        if self.sniper.max_age_minutes <= 0 or self.sniper.max_position_usd <= 0:
            raise ValueError("sniper.max_age_minutes and sniper.max_position_usd must be > 0")
        if self.sniper.min_market_cap_usd > self.sniper.max_market_cap_usd:
            raise ValueError("sniper.min_market_cap_usd cannot exceed sniper.max_market_cap_usd")
        lc = self.lowcap
        if not lc.min_age_minutes <= lc.max_age_minutes:
            raise ValueError("lowcap.min_age_minutes cannot exceed lowcap.max_age_minutes")
        if lc.min_market_cap_usd > lc.max_market_cap_usd:
            raise ValueError("lowcap.min_market_cap_usd cannot exceed lowcap.max_market_cap_usd")
        if lc.max_position_usd <= 0 or lc.min_score < 0 or lc.min_score > 1:
            raise ValueError("lowcap.max_position_usd must be > 0 and lowcap.min_score must be between 0 and 1")
        if not 0 < self.risk.conviction_floor <= 1:
            raise ValueError("risk.conviction_floor must be in (0, 1]")
        lg = self.learning
        if not 0 < lg.min_size_factor <= 1 <= lg.max_size_factor:
            raise ValueError("learning.min_size_factor must be in (0, 1] and learning.max_size_factor >= 1")
        if not lc.chains:
            raise ValueError("lowcap.chains must contain at least one chain")
        ls = self.lessons
        if not 0 < ls.holdout_share < 1 or not 0 <= ls.final_share < 1 or ls.holdout_share + ls.final_share > 0.7:
            raise ValueError("lessons.holdout_share must be in (0, 1), final_share in [0, 1), and together at most 0.7 "
                             "(the learning period needs the rest)")
        if not 0 < ls.max_match_share <= 1:
            raise ValueError("lessons.max_match_share must be in (0, 1]")
        if ls.min_trades < 10 or ls.min_matched_train < 3 or ls.min_matched_test < 2 or ls.max_active < 0:
            raise ValueError("lessons.min_trades >= 10, min_matched_train >= 3, min_matched_test >= 2, max_active >= 0")
        if ls.skip_below_pct > 0 or ls.min_gap_pct < 0 or ls.expiry_days <= 0 or ls.relearn_hours <= 0:
            raise ValueError("lessons.skip_below_pct must be <= 0, min_gap_pct >= 0, expiry_days and relearn_hours > 0")
        if not 0 <= ls.weekly_post_weekday <= 6 or not 0 <= ls.weekly_post_hour_utc <= 23:
            raise ValueError("lessons.weekly_post_weekday must be 0-6 and weekly_post_hour_utc 0-23")


_SECTIONS: dict[str, type] = {
    "filters": FilterConfig,
    "exits": ExitConfig,
    "risk": RiskConfig,
    "execution": ExecutionConfig,
    "agent": AgentConfig,
    "feeds": FeedConfig,
    "recorder": RecorderConfig,
    "larpcheck": LarpCheckConfig,
    "gmgn": GmgnConfig,
    "jupiter": JupiterConfig,
    "narrative": NarrativeConfig,
    "classify": ClassifyConfig,
    "authenticity": AuthenticityConfig,
    "honeypot": HoneypotConfig,
    "launch": LaunchConfig,
    "export": ExportConfig,
    "telegram": TelegramConfig,
    "copy": CopyConfig,
    "longterm": LongTermConfig,
    "sniper": SniperConfig,
    "lowcap": LowCapConfig,
    "watch": WatchConfig,
    "caller": CallerConfig,
    "unchecked": UncheckedConfig,
    "kols": KolConfig,
    "memeos": MemeosConfig,
    "regime": RegimeConfig,
    "discovery": DiscoveryConfig,
    "learning": LearningConfig,
    "lessons": LessonsConfig,
}


def _build_section(cls: type, data: dict[str, Any], name: str) -> Any:
    if cls is LarpCheckConfig:
        data = migrate_larpcheck(data)
    known = {f.name for f in dataclasses.fields(cls)}
    unknown = set(data) - known
    if unknown:
        raise ValueError(f"Unknown config key(s) under '{name}': {', '.join(sorted(unknown))}")
    if cls is ExitConfig:
        data = build_exit_data(data)
    return cls(**data)


# LarpCheck settings replaced by paper_policy / live_policy. Read from older config files so they still load; they
# can only make the paper policy stricter, never looser (live is strict by default either way).
LARPCHECK_LEGACY = ("require_verdict", "fail_closed", "on_no_credits", "on_unavailable")


def migrate_larpcheck(data: dict[str, Any]) -> dict[str, Any]:
    old = {k: data[k] for k in LARPCHECK_LEGACY if k in data}
    if not old:
        return data
    data = {k: v for k, v in data.items() if k not in LARPCHECK_LEGACY}
    stricter = (old.get("fail_closed") is True or old.get("on_no_credits") == "reject"
                or old.get("on_unavailable") == "reject")
    if stricter and "paper_policy" not in data:
        data["paper_policy"] = "strict"
    logging.getLogger(__name__).warning(
        "larpcheck: %s replaced by paper_policy / live_policy (now %s / %s); remove the old key(s) from your config",
        ", ".join(sorted(old)), data.get("paper_policy", "fallback"), data.get("live_policy", "strict"))
    return data


def build_exit_data(data: dict[str, Any]) -> dict[str, Any]:
    data = dict(data)
    if "take_profit_levels" in data:
        data["take_profit_levels"] = [l if isinstance(l, TakeProfitLevel) else TakeProfitLevel(**l)
                                      for l in data["take_profit_levels"] or []]
    if "runner_trail" in data:
        data["runner_trail"] = [t if isinstance(t, TrailTier) else TrailTier(**t) for t in data["runner_trail"] or []]
    return data


def lane_exits(e: ExitConfig, lane: str) -> ExitConfig:
    """exits with exits.lanes[lane] applied on top."""
    over = (e.lanes or {}).get(lane)
    if not over:
        return e
    known = {f.name for f in dataclasses.fields(ExitConfig)} - {"lanes"}
    unknown = set(over) - known
    if unknown:
        raise ValueError(f"Unknown key(s) under exits.lanes.{lane}: {', '.join(sorted(unknown))}")
    return dataclasses.replace(e, **build_exit_data(over))


def apply_override(cfg: Config, assignment: str) -> None:
    """Apply a `section.key=value` override (value parsed as YAML), e.g. `filters.min_score=0.6`."""
    dotted, sep, raw_value = assignment.partition("=")
    section, _, key = dotted.strip().partition(".")
    if not sep or section not in _SECTIONS or not key:
        raise ValueError(f"Override must look like section.key=value, got {assignment!r}")
    current = dataclasses.asdict(getattr(cfg, section))
    if key not in current:
        raise ValueError(f"Unknown config key '{section}.{key}'")
    current[key] = yaml.safe_load(raw_value)
    setattr(cfg, section, _build_section(_SECTIONS[section], current, section))
    cfg.validate()


def load_config(path: str | Path | None) -> Config:
    if path is None:
        cfg = Config()
    else:
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8-sig")) or {}
        if not isinstance(raw, dict):
            raise ValueError("Config file must contain a mapping at the top level")
        unknown = set(raw) - set(_SECTIONS)
        if unknown:
            raise ValueError(f"Unknown config section(s): {', '.join(sorted(unknown))}")
        cfg = Config(**{name: _build_section(cls, raw.get(name) or {}, name) for name, cls in _SECTIONS.items()})
    cfg.validate()
    return cfg

