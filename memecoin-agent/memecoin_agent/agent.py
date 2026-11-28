"""The trading loop: mark positions, run exits, scan for entries, persist."""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from .config import Config
from .data import MarketData, SafetyChecker
from .data.dexscreener import canonical_chain
from .execution import Executor
from .models import ALWAYS_UNCHECKED_CHAINS, UNCHECKED_MAX_USD, TokenSnapshot, TradeRecord, is_unchecked, utcnow
from .portfolio import Portfolio
from .risk import RiskManager
from .strategy import EntryEvaluation, ExitDecision, evaluate_entry, evaluate_exit, launch_reasons, lowcap_reasons

log = logging.getLogger(__name__)

# Lanes priced from a token's most liquid pair whatever it's quoted in: some pump.fun coins only trade
# against another coin. Momentum and launch buys keep to filters.quote_symbols (SOL/USDC) pairs.
ANY_QUOTE_LANES = ("manual", "copy", "longterm")


class Agent:
    def __init__(
        self,
        cfg: Config,
        market: MarketData,
        safety: SafetyChecker,
        executor: Executor,
        portfolio: Portfolio,
        clock: Callable[[], datetime] = utcnow,
        persist: bool = True,
        guard: object | None = None,
        launch_scan: object | None = None,
        analytics: object | None = None,
        profiler: object | None = None,
        route_check: object | None = None,
        multichain: object | None = None,
        copy_tracker: object | None = None,
        longterm: object | None = None,
        chain_safety: object | None = None,
        newscheck: object | None = None,
        scanlog: object | None = None,
        regime: object | None = None,
        history: object | None = None,
        caller: object | None = None,
        kols: object | None = None,
        memeos: object | None = None,
        telemetry: object | None = None,
        lessons: object | None = None,
    ) -> None:
        self.cfg = cfg
        self.market = market
        self.safety = safety
        self.executor = executor
        self.pf = portfolio
        self.risk = RiskManager(cfg.risk)
        self.clock = clock
        self.persist = persist
        # Optional held-position reviewer (LarpCheckGate.review_position): exits on outside verdicts.
        self.guard = guard
        # Launch lane (strategy.launch_reasons): data.wallets.WalletScanner clears each candidate first.
        self.launch_scan = launch_scan
        # analytics.Analytics: per-buy details and after-sale tracking (state/entries.csv, after_exit.csv).
        self.analytics = analytics
        # data.profile.TokenProfiler: tech vs meme, and the fake-chart check, for each candidate.
        self.profiler = profiler
        self.kinds: dict[str, str] = {}  # mint -> "tech" / "meme", for the scanner view
        # data.route.SellRouteCheck: paper-mode honeypot check (live mode's executor does its own).
        self.route_check = route_check
        # Tokens on other chains: data.dexscreener.DexScreenerClient (snapshots_on), plus which chain
        # each non-Solana token lives on (held positions carry their own).
        self.multichain = multichain
        self.chains: dict[str, str] = {}
        self.images: dict[str, str] = {}  # mint -> logo URL from the last snapshot that had one (dashboard)
        # Copy lane (data.copytrade.CopyTracker): low caps bought only when a tracked wallet buys them.
        self.copy_tracker = copy_tracker
        # Long-term lane (data.longterm.LongTermScanner): old, worn-down coins that still trade daily.
        self.longterm = longterm
        # data.evm_safety.ChainSafety: honeypot and tax checks for tokens on other chains.
        self.chain_safety = chain_safety
        # data.newscheck.NewsCheckClient: the story behind each candidate (narrative lane and buy gate).
        self.newscheck = newscheck
        # scanlog.ScanLog: every scanned coin and what it did afterwards (the data to tune the filters on).
        self.scanlog = scanlog
        # edge.MarketRegime (no new automatic entries while the market falls) and edge.ScanHistory (what
        # earlier coins like a candidate did, from the scan log).
        self.regime = regime
        self.history = history
        # lessons.Lessons: remembered bad actors (deployer, site, X account of coins that rugged us) and learned
        # rules from our own losing trades. Only ever skips a coin or makes a buy smaller.
        self.lessons = lessons
        # caller.Caller: every automatic buy posted to Discord as a call, then followed up.
        self.caller = caller
        # data.kols.KolTracker: which known traders bought each coin and how many already sold.
        self.kols = kols
        # data.memeos.MemeosGate: MEME OS X-Ray, the last check before a buy (it costs credits).
        self.memeos = memeos
        # telemetry.Telemetry: every blocked candidate by stage and reason (why the agent isn't buying).
        self.telemetry = telemetry
        self._regime_state: str | None = None
        self._lowcap_first: dict[str, tuple[datetime, float]] = {}  # mint -> when it first qualified, and its price
        self._nc_scan: set[str] = set()  # mints looked up this scan (the per-scan lookup cap)
        self._nc_notes: dict[str, str] = {}  # mint -> the story that qualified it
        self._nc_warned = False
        self._story_discovery_mints: list[str] = []
        self._story_discovery_next = 0.0
        self._story_discovery_running = False
        self._story_discovery_error: Exception | None = None
        self._story_discovery_lock = threading.Lock()
        self._lane_exits: dict[str, Any] = {}
        self.lane_outcomes: deque[dict[str, Any]] = deque(maxlen=100)  # copy / long-term decisions, newest last
        self._lane_last: dict[str, str] = {}  # mint -> last outcome noted (log each change once)
        self._next_longterm: datetime | None = None
        # Prices this agent has seen per candidate over the last 2 hours: catches buying right after a dump.
        self._seen_prices: dict[str, deque[tuple[datetime, float]]] = {}
        self.launch_qualified: dict[str, datetime] = {}  # mint -> when it first qualified
        self._launch_skips: dict[str, str] = {}  # mint -> last rejection logged
        self.ticks = 0
        # State surfaced by the dashboard (memecoin_agent/ui).
        self.entries_paused = False
        self.scan_when_blocked = False  # keep the scanner view fresh even while entries are blocked
        self.last_tick_at: datetime | None = None
        self.last_scan_at: datetime | None = None
        self.last_scan: list[dict] = []
        self.entry_block: str | None = None
        self.recent_trades: deque[TradeRecord] = deque(maxlen=500)
        self.trades_made = 0  # this session; lets listeners (the Telegram bot) find new trades
        self.tick_errors = 0
        self._trades_mirrored = 0

    # -- loop (driven by ui.runner.AgentRunner for both `run` and `ui`) -------------
    def tick(self) -> None:
        now = self.clock()
        try:
            self.executor.sync_cash(self.pf)
            self.risk.start_day(self.pf, now)
            self.risk.prune(self.pf, now)
            self.manage_positions(now)
            if self.analytics is not None:
                try:
                    self.analytics.update(now, self._fetch)
                except Exception as exc:
                    log.warning("After-sale tracking failed: %s", exc)
            if self.kols is not None:
                try:
                    self.kols.poll()
                except Exception as exc:
                    log.warning("KOL feed failed: %s", exc)
            if self.lessons is not None:
                try:
                    self.lessons.tick(now)
                    self.lessons.follow(now, self._lesson_quotes)  # price each skip and buy an hour after it was decided
                except Exception as exc:
                    log.warning("Lessons failed: %s", exc)
            scan_every = 1 if self.cfg.sniper.enabled else self.cfg.agent.scan_every_ticks
            if self.ticks % scan_every == 0:
                self.scan_and_enter(now)
            self._follow_scans(now)
            if self.caller is not None:
                try:
                    self.caller.tick(now, self._fetch)
                except Exception as exc:
                    log.warning("Caller follow-ups failed: %s", exc)
            for lane in (self.enter_copy_signals, self.enter_longterm):  # every tick: copy signals go stale fast
                try:
                    lane(now)
                except Exception as exc:
                    log.warning("%s failed: %s", lane.__name__, exc)
        finally:
            self.ticks += 1
            self.last_tick_at = now
            self.save()

    def save(self) -> None:
        # Mirror new trades for the dashboard; pf.trades is cleared once flushed to CSV.
        if self._trades_mirrored > len(self.pf.trades):  # someone else cleared it
            self._trades_mirrored = 0
        new = self.pf.trades[self._trades_mirrored:]
        self.recent_trades.extend(new)
        self.trades_made += len(new)
        self._trades_mirrored = len(self.pf.trades)
        if not self.persist:
            return
        self.pf.save(self.cfg.agent.state_file)
        self.pf.flush_trades(self.cfg.agent.trades_csv)
        self._trades_mirrored = len(self.pf.trades)

    # -- exits ----------------------------------------------------------------------
    def chain_of(self, mint: str) -> str:
        pos = self.pf.positions.get(mint)
        return canonical_chain(pos.chain if pos is not None else self.chains.get(mint, "solana"))

    def _lesson_quotes(self, chain: str, mints: list[str]) -> dict[str, TokenSnapshot]:
        return self._fetch(mints, saved_chain=chain)

    def _fetch(self, mints: list[str], any_quote: bool = False, *, saved_chain: str | None = None) -> dict[str, TokenSnapshot]:
        """Snapshots for Solana mints from the market (with its discovery wrappers), and for tokens on
        other chains (copy trades, long-term holds, manual trades) from DexScreener directly.
        any_quote, or a held position in ANY_QUOTE_LANES: a Solana token's most liquid pair in any quote."""
        if not mints:
            return {}
        groups: dict[tuple[str, bool], list[str]] = {}
        for m in mints:
            chain, pos = canonical_chain(saved_chain or self.chain_of(m)), self.pf.positions.get(m)
            loose = chain == "solana" and (any_quote or (pos is not None and pos.lane in ANY_QUOTE_LANES))
            groups.setdefault((chain, loose), []).append(m)
        out: dict[str, TokenSnapshot] = {}
        for (chain, loose), group in groups.items():
            try:
                if chain == "solana":
                    if loose and self.multichain is not None:
                        out.update(self.multichain.snapshots_on(chain, group))
                        group = [m for m in group if m not in out]
                    if group:
                        out.update(self.market.snapshots(group))
                elif self.multichain is not None:
                    out.update(self.multichain.snapshots_on(chain, group))
            except Exception as exc:
                log.warning("Market data fetch failed (%s): %s", chain, exc)
        self.note_images(out.values())
        return out

    def note_images(self, snaps: Any) -> None:
        """Remember each token's logo URL so the dashboard can show it."""
        for s in snaps:
            if getattr(s, "image_url", ""):
                self.images[s.mint] = s.image_url
        if len(self.images) > 3000:  # keep held tokens, drop the rest
            self.images = {m: u for m, u in self.images.items() if m in self.pf.positions}

    def exits_for(self, pos: Any) -> Any:
        """Exit settings for a position: exits.lanes overrides for its lane; long-term holds get their own
        stop and profit line and no time stop."""
        cached = self._lane_exits.get(pos.lane)
        if cached is not None:
            return cached
        from dataclasses import replace

        from .config import lane_exits

        e = lane_exits(self.cfg.exits, pos.lane)
        if pos.lane == "longterm":
            lt = self.cfg.longterm
            e = replace(e, style="let_it_run", hard_stop_pct=lt.hard_stop_pct, secure_at_pct=lt.secure_at_pct,
                        dip_watch_pct=None, max_hold_minutes=None, protect_after_pct=None, stall_minutes=None)
        self._lane_exits[pos.lane] = e
        return e

    def manage_positions(self, now: datetime) -> None:
        snaps = self._fetch(list(self.pf.positions))
        for mint, pos in list(self.pf.positions.items()):
            snap = snaps.get(mint)
            if snap is not None:
                self.pf.mark(snap)
            else:
                log.warning("No market data for held token %s", pos.symbol)
            if not pos.managed:
                continue  # a manual trade: only you sell it (dashboard or Telegram)
            if pos.dust:
                # Dust is left alone by the strategy; it only goes if it stops qualifying (or by hand).
                dust_exit = None
                if self.guard is not None:
                    try:
                        dust_exit = self.guard.review_dust(pos)
                    except Exception as exc:
                        log.warning("Dust review failed for %s: %s", pos.symbol, exc)
                if dust_exit:
                    self._sell(mint, dust_exit, snap, now)
                continue
            had_note = pos.review_note
            decision = evaluate_exit(pos, snap, self.exits_for(pos), now, self.cfg.execution.paper_fee_pct)
            if pos.review_note != had_note and not decision:
                log.info("Review %s: %s", pos.symbol, pos.review_note)
            if decision is None and self.guard is not None and pos.chain == "solana":
                try:
                    decision = self.guard.review_position(pos)
                except Exception as exc:  # an outside service must never break exit handling
                    log.warning("Position review failed for %s: %s", pos.symbol, exc)
            if decision:
                self._sell(mint, decision, snap, now)

    def _sell(self, mint: str, decision: ExitDecision, snap: TokenSnapshot | None, now: datetime) -> None:
        pos = self.pf.positions[mint]
        try:
            fill = self.executor.sell(pos, decision.fraction, snap)
        except Exception as exc:
            log.error("SELL %s failed (%s): %s", pos.symbol, decision.reason, exc)
            return
        if decision.tp_level is not None:
            pos.tp_levels_hit.append(decision.tp_level)
        if decision.secure:
            # What's left is house money: no stop loss or time stop, reviewed against its own peak.
            pos.secured_at, pos.runner_peak_usd = now, snap.price_usd if snap else pos.last_price_usd
            pos.next_review_at = now + timedelta(minutes=self.exits_for(pos).runner_review_minutes)
            pos.dip_since = None
            pos.review_note = "initials out; the rest runs"
        # A long-term hold that was sold isn't rebought while the scanner still likes it: a week off.
        cooldown = now + timedelta(days=7) if pos.lane == "longterm" else self.risk.cooldown_until(now)
        realized = self.pf.reduce(mint, decision.fraction, fill, now, decision.reason, cooldown_until=cooldown)
        log.info("SELL %s %.0f%% -> $%.2f | %s | realized %+.2f | equity $%.2f",
                 pos.symbol, decision.fraction * 100, fill.usd_value, decision.reason, realized, self.pf.equity_usd())
        if mint not in self.pf.positions and self.analytics is not None:
            self.analytics.watch(mint, pos.symbol, fill.price_usd, now, decision.reason)
        if mint in self.pf.positions:
            if decision.larp is not None:
                self.pf.positions[mint].larp = decision.larp
            if decision.make_dust:
                self.pf.positions[mint].dust = True
                log.info("Keeping %.0f%% of %s as dust (left alone until closed manually)",
                         (1 - decision.fraction) * 100, pos.symbol)

    def close_position(self, mint: str, reason: str = "manual close") -> bool:
        if mint not in self.pf.positions:
            return False
        self._sell(mint, ExitDecision(1.0, reason), self._fetch([mint]).get(mint), self.clock())
        self.save()
        return mint not in self.pf.positions

    def close_all(self, reason: str = "manual close-all") -> None:
        now = self.clock()
        snaps = self._fetch(list(self.pf.positions))
        for mint in list(self.pf.positions):
            self._sell(mint, ExitDecision(1.0, reason), snaps.get(mint), now)
        self.save()

    # -- entries --------------------------------------------------------------------
    def evaluate_candidates(self, now: datetime) -> list[EntryEvaluation]:
        try:
            discovered = self.market.discover()
        except Exception as exc:
            log.warning("Discovery failed: %s", exc)
            discovered = []
        f = self.cfg.filters
        if self.newscheck is not None:  # coins with a strong story among the newest checks
            if self.cfg.sniper.enabled:
                # The feed's new-token candidates must not wait for a slow NewsCheck latest call.
                stories = self._cached_story_discovery(now)
                limit = self.cfg.agent.max_candidates_per_scan
                story_slots = min(max(1, limit // 10), max(0, limit - 1))
                feed_slots = limit - story_slots
                discovered = [*discovered[:feed_slots], *stories[:story_slots],
                              *discovered[feed_slots:], *stories[story_slots:]]
            else:
                try:
                    discovered = [*self.newscheck.discover(now), *discovered]
                except Exception as exc:
                    self._newscheck_failed(exc)
        chain_of = getattr(self.market, "chain_of", None)
        if chain_of is not None:
            for mint in discovered:
                chain = chain_of(mint)
                if chain:
                    self.chains[mint] = canonical_chain(chain)
        self._nc_scan.clear()
        mints = [m for m in dict.fromkeys([*f.watchlist, *discovered])
                 if m not in f.blacklist and not self.risk.token_blocked(self.pf, m, now)]
        mints = mints[: self.cfg.agent.max_candidates_per_scan]
        evals = []
        snaps = self._fetch(mints)
        if self.regime is not None:
            self.regime.observe(now, list(snaps.values()))
            state = self.regime.risk_off()
            if state != self._regime_state and (state is None) != (self._regime_state is None):
                log.info("Market regime: %s", state or "recovered; automatic entries allowed again")
                if self.caller is not None and hasattr(self.caller, "notice"):
                    try:
                        self.caller.notice(f"Market regime: new entries on hold ({state})" if state
                                           else "Market regime recovered: automatic entries allowed again", warn=bool(state))
                    except Exception as exc:
                        log.warning("Discord regime notice failed: %s", exc)
            self._regime_state = state
        unchecked = {canonical_chain(c) for c in self.cfg.unchecked.chains} if self.cfg.unchecked.enabled else set()
        for s in snaps.values():
            self._remember_price(s, now)
            if s.chain in unchecked or s.chain in ALWAYS_UNCHECKED_CHAINS:
                s.unchecked = True  # paper only, capped, labelled: whatever lane or config comes next
            if s.chain in unchecked:
                evals.append(self._unchecked_lane(s, now))
                continue
            ev = evaluate_entry(s, f, now)
            if self.cfg.sniper.enabled and self._is_pregraduation(s.mint):
                sniper = self._sniper_lane(s, now)
                if sniper is not None:
                    ev = sniper
            else:
                if not ev.passed and self.cfg.launch.enabled:
                    ev = self._launch_lane(ev, now) or ev
                if not ev.passed and self.cfg.lowcap.enabled:
                    ev = self._lowcap_lane(ev, now) or ev
                if not ev.passed and self.newscheck is not None:
                    ev = self._narrative_lane(ev, now) or ev
            evals.append(ev)
        window = timedelta(minutes=self.cfg.launch.buy_window_minutes)
        self.launch_qualified = {m: t for m, t in self.launch_qualified.items() if now - t <= window}
        if len(self._launch_skips) > 2000:
            self._launch_skips.clear()
        if len(self.kinds) > 2000:
            self.kinds.clear()
        if self.cfg.sniper.enabled:
            priority = {"sniper": 2, "launch": 1}
            return sorted(evals, key=lambda e: (e.passed, priority.get(e.lane, 0), e.score), reverse=True)
        priority = {"launch": 3, "lowcap": 2, "narrative": 1, "unchecked": 0}
        return sorted(evals, key=lambda e: (e.passed, priority.get(e.lane, 0), e.score), reverse=True)

    def _cached_story_discovery(self, now: datetime) -> list[str]:
        with self._story_discovery_lock:
            error = self._story_discovery_error
            self._story_discovery_error = None
            mints = list(self._story_discovery_mints)
        if error is not None:
            self._newscheck_failed(error)  # agent thread owns changes to the active safety/discovery client
        if self.newscheck is None:
            return []
        with self._story_discovery_lock:
            refresh = not self._story_discovery_running and time.monotonic() >= self._story_discovery_next
            if refresh:
                self._story_discovery_running = True
        if refresh:
            threading.Thread(target=self._refresh_story_discovery, args=(now,),
                             name="story-discovery", daemon=True).start()
        return mints

    def _refresh_story_discovery(self, now: datetime) -> None:
        client = self.newscheck
        error: Exception | None = None
        try:
            mints = client.discover(now) if client is not None else []
        except Exception as exc:
            error = exc
            mints = None
        with self._story_discovery_lock:
            if mints is not None:
                self._story_discovery_mints = list(mints)
            self._story_discovery_error = error
            self._story_discovery_running = False
            self._story_discovery_next = time.monotonic() + 60.0

    def _launch_lane(self, ev: EntryEvaluation, now: datetime) -> EntryEvaluation | None:
        s, lc = ev.snapshot, self.cfg.launch
        since = self.launch_qualified.get(s.mint)
        if since is not None and now - since > timedelta(minutes=lc.buy_window_minutes):
            since = None  # its buy window has passed; it would have to qualify afresh
        if launch_reasons(s, lc, self.cfg.filters, now, qualified=since is not None):
            return None
        if since is None:
            self.launch_qualified[s.mint] = now
            log.info("Launch lane: %s traded $%.0f in its first %.0fm (liq $%.0f) | %s", s.symbol, s.volume_h1,
                     s.age_minutes(now) or 0, s.liquidity_usd, s.url)
        return EntryEvaluation(snapshot=s, passed=True, score=ev.score, reasons=[], lane="launch")

    def _unchecked_lane(self, s: TokenSnapshot, now: datetime) -> EntryEvaluation:
        """Chains without any safety check (unchecked.chains): size and activity limits only."""
        c = self.cfg.unchecked
        age = s.age_minutes(now)
        reasons = []
        if s.quote_symbol.upper() not in {q.upper() for q in c.quote_symbols}:
            reasons.append(f"quoted in {s.quote_symbol}, not {'/'.join(c.quote_symbols)}")
        if s.price_usd <= 0:
            reasons.append("no price")
        if s.liquidity_usd < c.min_liquidity_usd:
            reasons.append(f"liquidity ${s.liquidity_usd:,.0f} < ${c.min_liquidity_usd:,.0f}")
        if not c.min_market_cap_usd <= s.market_cap_usd <= c.max_market_cap_usd:
            reasons.append(f"market cap ${s.market_cap_usd:,.0f} outside ${c.min_market_cap_usd:,.0f}-${c.max_market_cap_usd:,.0f}")
        if s.volume_h1 < c.min_volume_h1_usd:
            reasons.append(f"1h volume ${s.volume_h1:,.0f} < ${c.min_volume_h1_usd:,.0f}")
        if s.txns_h1 < c.min_txns_h1:
            reasons.append(f"{s.txns_h1} txns in 1h < {c.min_txns_h1}")
        if s.buy_sell_ratio_h1 < c.min_buy_sell_ratio_h1:
            reasons.append(f"buy/sell {s.buy_sell_ratio_h1:.2f} < {c.min_buy_sell_ratio_h1:g}")
        if s.price_change_h1 < c.min_price_change_h1:
            reasons.append(f"1h change {s.price_change_h1:+.0f}% < {c.min_price_change_h1:+g}%")
        if age is not None and age > c.max_age_hours * 60:
            reasons.append(f"older than {c.max_age_hours:g}h")
        score = evaluate_entry(s, self.cfg.filters, now).score
        return EntryEvaluation(snapshot=s, passed=not reasons, score=score, reasons=reasons, lane="unchecked")

    def _unchecked_guard(self, snap: TokenSnapshot, lane: str) -> str | None:
        """Why an unchecked coin may not be bought here (None: it may). Paper only, and only through the unchecked
        lane, so it is never shown as a safety-approved trade. The live executors refuse it again on their own."""
        if not (is_unchecked(snap) or lane == "unchecked"):
            return None
        if self.cfg.execution.mode == "live" or getattr(self.executor, "live", True):
            log.error("Refused UNCHECKED %s (%s): unchecked coins never reach a live executor", snap.symbol, snap.chain)
            return f"refused: {snap.chain} is UNCHECKED (no safety check); unchecked coins are paper-only"
        if lane != "unchecked":
            return f"unsafe: {snap.chain} is UNCHECKED (no safety check); only the unchecked lane may paper-buy it"
        return None

    def _intended_size(self, ev: EntryEvaluation) -> float | None:
        """What the candidate would have been bought for (the lane's cap, before conviction scaling)."""
        try:
            size = self.risk.position_size_usd(self.pf, self.executor.available_usd(self.pf))
        except Exception:
            return None
        cap = {"unchecked": self.cfg.unchecked.position_usd, "sniper": self.cfg.sniper.max_position_usd,
               "lowcap": self.cfg.lowcap.max_position_usd}.get(ev.lane)
        return round(min(size, cap) if cap is not None and size > 0 else size, 2)

    def _block(self, outcomes: dict[str, str], ev: EntryEvaluation, stage: str, reason: str, text: str,
               history: str | None = None, size: float | None = None) -> None:
        """A candidate that won't be bought this scan: its outcome for the scanner, and a telemetry record."""
        outcomes[ev.snapshot.mint] = text
        if self.telemetry is not None:
            s = ev.snapshot
            self.telemetry.block(stage, reason, lane=ev.lane, chain=s.chain, mint=s.mint, symbol=s.symbol, detail=text,
                                 regime_state=self._regime_state, history_verdict=history, score=ev.score,
                                 intended_position_size=size if size is not None else self._intended_size(ev))

    def _safety_stage(self, report: Any) -> tuple[str, str]:
        from .telemetry import slug

        category = getattr(report, "category", "") or ""
        if category.startswith("larpcheck"):
            return "larpcheck", category
        return "safety", category or slug(report.reasons[0] if report.reasons else "", "safety_check")

    def _announce(self, snap: TokenSnapshot, now: datetime, lane: str, why: str | None, size: float, price: float,
                  safety: Any = None, unchecked: bool = False, score: float | None = None) -> None:
        if self.caller is None:
            return
        try:
            self.caller.call(snap, now, lane, why or "", size, price, safety, unchecked, score)
        except Exception as exc:  # a failed post must never undo or block the trade
            log.warning("Discord call for %s failed: %s", snap.symbol, exc)

    def _is_pregraduation(self, mint: str) -> bool:
        check = getattr(self.market, "is_pregraduation", None)
        return bool(check and check(mint))

    def _sniper_lane(self, s: TokenSnapshot, now: datetime) -> EntryEvaluation | None:
        """Entry window for a PumpPortal creation event whose pool has not migrated yet."""
        c, f = self.cfg.sniper, self.cfg.filters
        age = s.age_minutes(now)
        if (s.chain != "solana" or age is None or age < 0 or age > c.max_age_minutes
                or s.quote_symbol.upper() not in {q.upper() for q in f.quote_symbols}
                or s.price_usd <= 0 or s.liquidity_usd < c.min_liquidity_usd
                or not (c.min_market_cap_usd <= s.market_cap_usd <= c.max_market_cap_usd)
                or s.volume_h1 < c.min_volume_h1_usd or s.txns_h1 < c.min_txns_h1
                or s.buy_sell_ratio_h1 < c.min_buy_sell_ratio_h1
                or s.price_change_m5 < c.min_price_change_m5):
            return None
        return EntryEvaluation(snapshot=s, passed=True, score=evaluate_entry(s, f, now).score,
                               reasons=[], lane="sniper")

    def _lowcap_lane(self, ev: EntryEvaluation, now: datetime) -> EntryEvaluation | None:
        """Controlled post-launch entry below the normal momentum market-cap floor."""
        c, f, s = self.cfg.lowcap, self.cfg.filters, ev.snapshot
        if not c.enabled or lowcap_reasons(s, c, f, now):
            self._lowcap_first.pop(s.mint, None)
            return None
        if c.confirm_seconds > 0:
            if len(self._lowcap_first) > 2000:
                self._lowcap_first.clear()
            first = self._lowcap_first.get(s.mint)
            if first is None:
                self._lowcap_first[s.mint] = (now, s.price_usd)
                wait = f"low-cap lane: qualified, confirming for {c.confirm_seconds:g}s"
            elif s.price_usd < first[1] * (1 - c.confirm_max_slip_pct / 100):
                self._lowcap_first[s.mint] = (now, s.price_usd)
                wait = f"low-cap lane: slipped {(1 - s.price_usd / first[1]) * 100:.0f}% while confirming; starting over"
            elif (now - first[0]).total_seconds() < c.confirm_seconds:
                wait = f"low-cap lane: qualified, confirming for {c.confirm_seconds:g}s"
            else:
                wait = ""
            if wait:
                return EntryEvaluation(snapshot=s, passed=False, score=ev.score, reasons=[wait], lane="lowcap")
        return EntryEvaluation(snapshot=s, passed=True, score=ev.score, reasons=[], lane="lowcap")

    def _size_factor(self, ev: EntryEvaluation) -> float:
        """Conviction: the usual size at a high score, less near the lane's minimum (risk.conviction_*)."""
        from .edge import conviction

        r = self.cfg.risk
        floor = {"momentum": self.cfg.filters.min_score, "lowcap": self.cfg.lowcap.min_score}.get(ev.lane)
        if not r.conviction_sizing or floor is None:
            return 1.0
        return conviction(ev.score, floor, r.conviction_full_score, r.conviction_floor)

    # -- narrative lane (NewsCheck) -----------------------------------------------------------------
    def _newscheck_failed(self, exc: Exception) -> None:
        code = getattr(exc, "status", None)
        if code == 401:
            log.warning("NewsCheck rejected the API key: narrative checks are off for this run")
            self.newscheck = None
        elif not self._nc_warned:
            self._nc_warned = True
            log.warning("NewsCheck unavailable (%s); trading without narrative checks until it recovers", exc)

    def _story(self, snap: TokenSnapshot, now: datetime, request: bool = False) -> tuple[str, str] | None:
        """("block" | "strong" | "neutral", why) from the coin's NewsCheck rundown; None: no rundown (or no NewsCheck)."""
        from .data.newscheck import judge

        nc, cfg = self.newscheck, self.cfg.narrative
        if nc is None:
            return None
        if snap.mint not in self._nc_scan and len(self._nc_scan) >= cfg.max_lookups_per_scan:
            return None
        self._nc_scan.add(snap.mint)
        try:
            r = nc.rundown(snap.chain, snap.mint)
            if r is None and request and cfg.max_new_checks_per_day > 0:
                if nc.request_check(snap.chain, snap.mint):
                    log.info("NewsCheck: requested a check for %s", snap.symbol)
        except Exception as exc:
            self._newscheck_failed(exc)
            return None
        self._nc_warned = False
        return None if r is None else judge(cfg, r, now)

    def _narrative_lane(self, ev: EntryEvaluation, now: datetime) -> EntryEvaluation | None:
        """A young, small coin with a strong story passes on looser filters than momentum's."""
        s, c, f = ev.snapshot, self.cfg.narrative, self.cfg.filters
        if not c.enabled or s.chain != "solana" or s.mint in f.blacklist:
            return None
        age = s.age_minutes(now)
        if age is None or not (c.min_age_minutes <= age <= c.max_age_minutes):
            return None
        if (s.quote_symbol.upper() not in {q.upper() for q in f.quote_symbols}
                or s.liquidity_usd < c.min_liquidity_usd or not (c.min_market_cap_usd <= s.market_cap_usd <= c.max_market_cap_usd)
                or s.txns_h1 < c.min_txns_h1 or s.buy_sell_ratio_h1 < c.min_buy_sell_ratio_h1
                or s.buy_sell_ratio_m5 < c.min_buy_sell_ratio_m5 or s.price_change_m5 < c.min_price_change_m5
                or s.price_change_h1 > c.max_price_change_h1):
            return None
        verdict = self._story(s, now, request=True)
        if verdict is None or verdict[0] != "strong":
            return None
        if s.mint not in self._nc_notes:
            log.info("Narrative lane: %s (%.0fm old, mcap $%.0f) | %s | %s", s.symbol, age, s.market_cap_usd,
                     verdict[1], s.url)
        self._nc_notes[s.mint] = verdict[1]
        if len(self._nc_notes) > 2000:
            self._nc_notes.clear()
        return EntryEvaluation(snapshot=s, passed=True, score=ev.score, reasons=[], lane="narrative")

    def _narrative_block(self, snap: TokenSnapshot, now: datetime) -> str | None:
        """Why the coin's story rules it out (None: buy it)."""
        if snap.chain != "solana" or self.newscheck is None or not self.cfg.narrative.enabled:
            return None
        verdict = self._story(snap, now)
        if verdict is None:
            return "narrative: NewsCheck has no rundown for it" if self.cfg.narrative.require_rundown else None
        return f"narrative: {verdict[1]}" if verdict[0] == "block" else None

    def _remember_price(self, s: TokenSnapshot, now: datetime) -> None:
        if s.price_usd <= 0:
            return
        seen = self._seen_prices.setdefault(s.mint, deque(maxlen=720))
        seen.append((now, s.price_usd))
        cutoff = now - timedelta(hours=2)
        while seen and seen[0][0] < cutoff:
            seen.popleft()
        if len(self._seen_prices) > 3000:  # forget coins not seen in the last 2 hours
            self._seen_prices = {m: q for m, q in self._seen_prices.items() if q and q[-1][0] >= cutoff}

    def _dumped(self, s: TokenSnapshot, now: datetime) -> str | None:
        limit = self.cfg.authenticity.max_drawdown_from_high_pct
        seen = self._seen_prices.get(s.mint)
        if limit is None or not self.cfg.authenticity.enabled or not seen or s.price_usd <= 0:
            return None
        high_at, high = max(seen, key=lambda x: x[1])
        drop = (1 - s.price_usd / high) * 100
        if drop > limit:
            return (f"unsafe: just dumped: {drop:.0f}% below the high it hit "
                    f"{(now - high_at).total_seconds() / 60:.0f}m ago (limit {limit:g}%)")
        return None

    def _needs_wallet_scan(self, ev: EntryEvaluation, now: datetime) -> bool:
        if ev.lane == "unchecked":
            return False  # no wallet scanner covers these chains
        if ev.lane in ("launch", "narrative", "sniper"):
            return True
        if ev.lane == "lowcap":
            return ev.snapshot.chain == "solana"
        f, s = self.cfg.filters, ev.snapshot
        age = s.age_minutes(now)
        return (age is not None and age < f.wallet_scan_below_age_minutes) or s.market_cap_usd < f.wallet_scan_below_market_cap_usd

    def _launch_check(self, snap: TokenSnapshot, lane: str = "launch") -> tuple[bool, str]:
        """(ok, note): the wallet scan for a launch-lane or early/small buy. The note is the trade
        journal reason, or why not to buy (yet)."""
        from .data.wallets import SCANNING

        if self.launch_scan is None:
            return False, "skipped: early and launch buys need the live wallet scan"
        qualified = self.launch_qualified.get(snap.mint) if lane == "launch" else None
        rep = self.launch_scan.check(snap.mint, qualified)
        if not rep.ok:
            if rep.reasons == [SCANNING]:
                return False, f"waiting: {SCANNING}"
            why = "; ".join(rep.reasons)
            if self._launch_skips.get(snap.mint) != why:  # once per verdict, not every scan of its window
                self._launch_skips[snap.mint] = why
                log.info("Skip %s (%s): %s", snap.symbol, "launch lane" if lane == "launch" else "wallet scan", why)
            return False, "unsafe: " + why
        res = self.launch_scan.result(snap.mint)
        summary = res.summary() if res else "wallet scan passed"
        return True, (f"launch lane: ${snap.volume_h1:,.0f} volume; {summary}" if lane == "launch"
                      else "low-cap wallet scan passed" if lane == "lowcap"
                      else f"early buy: {summary}")

    def _profile_check(self, snap: TokenSnapshot, now: datetime) -> tuple[Any, str | None]:
        """(profile, why not): tech vs meme, then the fake-chart check. Free; before any paid check."""
        if snap.chain != "solana" or self.profiler is None:
            return None, None
        from .data.profile import authenticity_reasons

        try:
            prof = self.profiler.profile(snap)
        except Exception as exc:  # the profile is extra evidence; never let it break a scan
            log.warning("Token profile failed for %s: %s", snap.symbol, exc)
            return None, None
        self.kinds[snap.mint] = prof.kind
        gate = self.guard
        if gate is not None and hasattr(gate, "kinds"):
            gate.kinds[snap.mint] = prof.kind  # memes get LarpCheck's free lookup only
        if self.cfg.authenticity.enabled:
            fake = authenticity_reasons(snap, prof, self.cfg.authenticity, snap.age_minutes(now))
            if fake:
                why = "; ".join(fake)
                kinds = "|".join(r.split(":")[0] for r in fake)  # numbers drift every scan; log each kind once
                if self._launch_skips.get(snap.mint) != kinds:
                    self._launch_skips[snap.mint] = kinds
                    log.info("Skip %s: looks manipulated: %s", snap.symbol, why)
                return prof, "unsafe: looks manipulated: " + why
        return prof, None

    def _entry_block_reason(self, now: datetime, lane: str = "momentum") -> str | None:
        if self.entries_paused:
            return "paused from the dashboard"
        if self.cfg.agent.kill_switch_file and Path(self.cfg.agent.kill_switch_file).exists():
            return f"kill switch file '{self.cfg.agent.kill_switch_file}' present"
        if lane == "longterm":  # its own slots, and no hourly entry limit
            if self.risk.daily_loss_halted(self.pf, now):
                return self.risk.daily_loss_reason()
            return None
        return self.risk.entry_block_reason(self.pf, now)

    def _set_entry_block(self, block: str | None) -> None:
        # Log transitions only: a block can persist for hours and would otherwise repeat every scan.
        if block != self.entry_block:
            if block:
                log.info("New entries blocked: %s", block)
            else:
                log.info("New entries allowed again")
        self.entry_block = block

    def scan_and_enter(self, now: datetime) -> None:
        self._set_entry_block(self._entry_block_reason(now))
        if self.entry_block:
            evals = self.evaluate_candidates(now) if self.scan_when_blocked else []
            if self.telemetry is not None:
                self.telemetry.begin_scan(len(evals), sum(e.passed for e in evals), entry_block=self.entry_block)
            outcomes: dict[str, str] = {}
            for ev in (e for e in evals if e.passed):
                self._block(outcomes, ev, "risk", "entry_block", f"skipped: new entries blocked: {self.entry_block}")
            self._finish_scan(now, evals, outcomes, record=bool(evals))
            return

        scan_started = time.monotonic()
        evals = self.evaluate_candidates(now)
        passed = [e for e in evals if e.passed]
        log.info("Scan: %d candidates, %d passed filters (discovery and snapshots %.2fs)",
                 len(evals), len(passed), time.monotonic() - scan_started)
        if self.telemetry is not None:
            self.telemetry.begin_scan(len(evals), len(passed))
        outcomes: dict[str, str] = {}  # mint -> what happened after passing filters
        for i, ev in enumerate(passed):
            snap = ev.snapshot
            if block := self._entry_block_reason(now):
                self._set_entry_block(block)
                for rest in passed[i:]:
                    self._block(outcomes, rest, "risk", "entry_block", f"skipped: new entries blocked: {block}")
                break
            if self._regime_state and ev.lane in self.cfg.regime.lanes:
                self._block(outcomes, ev, "regime", "market_falling", f"waiting: {self._regime_state}")
                continue
            # Free checks first (fake chart, then the wallet scan for launches and early or small buys):
            # they spare a LarpCheck credit on manipulated and bundled coins.
            dumped = self._dumped(snap, now)
            if dumped:
                self._block(outcomes, ev, "filters", "just_dumped", dumped)
                continue
            prof, fake = self._profile_check(snap, now)
            if fake:
                self._block(outcomes, ev, "safety", "fake_chart", fake)
                continue
            note = None
            if self._needs_wallet_scan(ev, now):
                ok, note = self._launch_check(snap, ev.lane)
                if not ok:
                    self._block(outcomes, ev, "safety", "wallet_scan", note)
                    continue
            if blocked := self._narrative_block(snap, now):
                self._block(outcomes, ev, "safety", "narrative", blocked)
                log.info("Skip %s: %s", snap.symbol, blocked)
                continue
            if self.kols is not None and (blocked := self.kols.skip_reason(snap.chain, snap.mint)):
                self._block(outcomes, ev, "filters", "kols_sold", blocked)
                log.info("Skip %s: %s", snap.symbol, blocked)
                continue
            if snap.chain != "solana" and self.memeos is not None and (why := self.memeos.block_reason(snap.mint)):
                self._block(outcomes, ev, "safety", "memeos_xray", why)  # Solana runs it inside self.safety
                log.info("Skip %s: %s", snap.symbol, why)
                continue
            if ev.lane == "unchecked":
                if self.cfg.execution.mode == "live":
                    self._block(outcomes, ev, "execution", "paper_only_chain",
                                f"skipped: {snap.chain} has no safety check; paper only")
                    continue
                report = None
            elif snap.chain == "solana":
                report = self.safety.check(snap.mint)
            elif self.cfg.execution.mode == "live":
                self._block(outcomes, ev, "execution", "paper_only_chain",
                            f"skipped: live trading is Solana-only ({snap.chain} needs a chain executor)")
                continue
            elif self.chain_safety is None:
                self._block(outcomes, ev, "safety", "no_honeypot_check", f"unsafe: no honeypot check available on {snap.chain}")
                continue
            else:
                report = self.chain_safety.check(snap.chain, snap.mint)
            if report is not None and not report.ok:
                stage, reason = self._safety_stage(report)
                self._block(outcomes, ev, stage, reason, "unsafe: " + "; ".join(report.reasons))
                log.info("Skip %s: %s", snap.symbol, "; ".join(report.reasons))
                continue
            record, learned, sizing = None, 1.0, ""
            if self.history is not None:
                try:
                    why, learned, record = self.history.judge(snap, ev.lane, now)
                except Exception as exc:  # the track record is extra evidence; never let it break a scan
                    log.warning("Track record failed for %s: %s", snap.symbol, exc)
                    why = None
                if why:
                    reason = "too_many_rugs" if "rugged)" in why else "low_returns"
                    self._block(outcomes, ev, "history", reason, why, history=record.text() if record is not None else None)
                    log.info("Skip %s: %s", snap.symbol, why)
                    continue
            lesson, lesson_note = 1.0, ""
            if self.lessons is not None:
                try:
                    why, lesson, lesson_note = self.lessons.judge(snap, ev.lane, ev.score, now)
                except Exception as exc:  # lessons are extra; never let them break a scan
                    log.warning("Lessons failed for %s: %s", snap.symbol, exc)
                    why, lesson, lesson_note = None, 1.0, ""
                if why:
                    self._block(outcomes, ev, "lessons", lesson_note or "lesson", why)
                    log.info("Skip %s: %s", snap.symbol, why)
                    continue
                lesson = min(lesson, 1.0)  # a lesson can only make a buy smaller
            size = self.risk.position_size_usd(self.pf, self.executor.available_usd(self.pf))
            if size <= 0:
                log.info("Insufficient balance for a minimum-size position")
                for rest in passed[i:]:
                    self._block(outcomes, rest, "risk", "insufficient_balance",
                                "skipped: insufficient balance for a minimum-size position", size=0.0)
                break
            if ev.lane == "unchecked":
                size = round(min(self.cfg.unchecked.position_usd, UNCHECKED_MAX_USD,
                                 self.executor.available_usd(self.pf)), 2)
            elif ev.lane == "sniper":
                size = min(size, self.cfg.sniper.max_position_usd)
            elif ev.lane == "lowcap":
                size = min(size, self.cfg.lowcap.max_position_usd)
                if size < self.cfg.risk.min_position_usd:
                    self._block(outcomes, ev, "risk", "lane_cap_below_minimum",
                                "skipped: low-cap position cap is below the risk minimum", size=size)
                    continue
            # Conviction and the track record scale the lane's size (never above the lane's own cap).
            factor = self._size_factor(ev) * learned
            if abs(factor - 1) > 0.005 and ev.lane != "unchecked":
                cap = {"sniper": self.cfg.sniper.max_position_usd, "lowcap": self.cfg.lowcap.max_position_usd}.get(
                    ev.lane, self.cfg.risk.max_position_usd)
                size = round(min(max(size * factor, self.cfg.risk.min_position_usd), cap,
                                 self.executor.available_usd(self.pf)), 2)
                sizing = f"size x{factor:.2f}" + (f" ({record.text()})" if record is not None else " (score)")
            full_size, halved_by = size, []
            if lesson < 1.0:  # a learned rule shrinks it after every other factor, with no minimum-size bump back up
                size = round(size * lesson, 2)
                halved_by = [x.strip() for x in lesson_note.removeprefix("learned_half").split(",") if x.strip()]
                half = lesson_note.replace("learned_half", "learned rule: half size")
                sizing = f"{sizing} | {half}" if sizing else half
            if self.route_check is not None and snap.chain == "solana" and ev.lane != "sniper" \
                    and (why := self.route_check.check(snap.mint, size)):
                self._block(outcomes, ev, "safety", "honeypot_route", "unsafe: " + why, size=size)
                log.info("Skip %s: %s", snap.symbol, why)
                continue
            if why := self._unchecked_guard(snap, ev.lane):  # the last word before any executor sees the coin
                self._block(outcomes, ev, "execution" if why.startswith("refused") else "safety", "unchecked_guard",
                            why, size=size)
                continue
            preflight = getattr(self.executor, "preflight_pregraduation", self.executor.preflight) \
                if ev.lane == "sniper" else self.executor.preflight
            if reason := preflight(snap, size):
                self._block(outcomes, ev, "execution", "preflight", f"skipped: {reason}", size=size)
                log.info("Skip %s: %s", snap.symbol, reason)
                continue
            try:
                buy_curve = getattr(self.executor, "buy_pregraduation", None) if ev.lane == "sniper" else None
                fill = buy_curve(snap, size) if buy_curve is not None else self.executor.buy(snap, size)
            except Exception as exc:
                self._block(outcomes, ev, "execution", "buy_failed", f"buy failed: {exc}", size=size)
                log.error("BUY %s failed: %s", snap.symbol, exc)
                continue
            if ev.lane == "narrative":
                note = f"narrative: {self._nc_notes.get(snap.mint, 'strong story')}" + (f" | {note}" if note else "")
            elif ev.lane == "sniper":
                note = "Pump.fun bonding-curve entry via PumpPortal" + (f" | {note}" if note else "")
            elif ev.lane == "lowcap":
                note = "low-cap lane" + (f" | {note}" if note else "")
            elif ev.lane == "unchecked":
                note = f"UNCHECKED: no safety check exists for {snap.chain}; paper buy capped at ${size:.0f}"
            if sizing:
                note = f"{note} | {sizing}" if note else sizing
            pos = self.pf.open(snap, fill, now, ev.score, reason=note, lane=ev.lane)
            pos.kind = prof.kind if prof else ""
            if self.analytics is not None:
                verdicts = getattr(self.guard, "last_verdicts", {}) or {}
                self.analytics.log_entry(snap, ev.lane, ev.score, size, fill.price_usd, now, verdicts.get(snap.mint),
                                         kind=pos.kind, holders=prof.holders if prof else None)
            outcomes[snap.mint] = "bought"
            if self.lessons is not None:
                try:
                    # what was actually applied at the fill: the halving rules and the sizes before and after them
                    self.lessons.bought(snap, now, fill.price_usd, rules=halved_by,
                                        full_usd=round(fill.usd_value * full_size / size, 2) if halved_by and size else None,
                                        actual_usd=fill.usd_value)
                except Exception as exc:
                    log.warning("Lessons failed for %s: %s", snap.symbol, exc)
            if self.telemetry is not None:
                self.telemetry.bought(ev.lane)
            self._announce(snap, now, ev.lane, note, size, fill.price_usd, report, unchecked=ev.lane == "unchecked",
                           score=ev.score)
            log.info("BUY %s $%.2f @ %.10g | %s liq $%.0f mcap $%.0f 1h %+.0f%% | %s",
                     snap.symbol, size, fill.price_usd, note or f"score {ev.score:.2f}", snap.liquidity_usd,
                     snap.market_cap_usd, snap.price_change_h1, snap.url)
        self._finish_scan(now, evals, outcomes)

    def _finish_scan(self, now: datetime, evals: list[EntryEvaluation], outcomes: dict[str, str],
                     record: bool = True) -> None:
        if self.telemetry is not None:
            from .scanlog import reason_key
            from .telemetry import key

            for e in evals:
                if not e.passed:
                    self._block(outcomes, e, "filters", key(reason_key("; ".join(e.reasons)), "filters"),
                                "; ".join(e.reasons[:2]))
                    outcomes.pop(e.snapshot.mint, None)  # the scanner shows these by their reasons, not an outcome
            try:
                self.telemetry.end_scan()
            except OSError as exc:
                log.warning("Telemetry save failed: %s", exc)
        if record:
            self._record_scan(now, evals, outcomes)

    # -- copy lane, long-term lane, manual trades ---------------------------------------------------
    def _lane_note(self, now: datetime, lane: str, snap_or_symbol: Any, chain: str, mint: str, outcome: str) -> None:
        symbol = getattr(snap_or_symbol, "symbol", snap_or_symbol) or mint[:8]
        if self._lane_last.get(mint) == outcome:
            for note in self.lane_outcomes:  # same verdict again: refresh it, don't repeat it
                if note["mint"] == mint and note["outcome"] == outcome:
                    note["at"] = now.isoformat()
            return
        self._lane_last[mint] = outcome
        if len(self._lane_last) > 5000:
            self._lane_last = {mint: outcome}
        if self.telemetry is not None and outcome != "bought":
            from .telemetry import classify

            stage, reason = classify(outcome)
            self.telemetry.block(stage, reason, lane=lane, chain=chain, mint=mint, symbol=symbol, detail=outcome,
                                 regime_state=self._regime_state)
        self.lane_outcomes.append({"at": now.isoformat(), "lane": lane, "symbol": symbol, "chain": chain,
                                   "mint": mint, "outcome": outcome})
        if outcome == "bought" or outcome.startswith(("unsafe", "skipped")):
            log.info("%s lane: %s (%s): %s", lane.capitalize(), symbol, chain, outcome)

    def token_checks(self, snap: TokenSnapshot, size: float, now: datetime, lane: str) -> str | None:
        """The checks every non-momentum buy gets, by chain. None: buy it."""
        if lane in ("copy", "longterm") and (knife := self.falling_knife(snap)):
            return f"waiting: {knife}"
        if lane != "manual" and snap.chain in ALWAYS_UNCHECKED_CHAINS | {canonical_chain(c) for c in self.cfg.unchecked.chains}:
            return f"unsafe: {snap.chain} is UNCHECKED (no safety check); only the unchecked lane may paper-buy it"
        if snap.chain != "solana":
            if self.cfg.execution.mode == "live":
                return f"skipped: live trading is Solana-only ({snap.chain} is paper-only)"
            if self.memeos is not None and lane != "manual" and (why := self.memeos.block_reason(snap.mint)):
                return why
            if self.chain_safety is None:
                return f"unsafe: no honeypot check available for {snap.chain}"
            rep = self.chain_safety.check(snap.chain, snap.mint)
            return None if rep.ok else "unsafe: " + "; ".join(rep.reasons)
        if self.profiler is not None:
            try:
                prof = self.profiler.profile(snap)
                flags = [f"honeypot risk: {f}" for f in prof.mint_flags]
                if prof.transfer_fee_pct > self.cfg.authenticity.max_transfer_fee_pct:
                    flags.append(f"honeypot risk: {prof.transfer_fee_pct:g}% transfer fee")
                if flags:
                    return "unsafe: " + "; ".join(flags)
                self.kinds[snap.mint] = prof.kind
                if self.guard is not None and hasattr(self.guard, "kinds"):
                    self.guard.kinds[snap.mint] = prof.kind
            except Exception as exc:
                log.warning("Token profile failed for %s: %s", snap.symbol, exc)
        if lane == "copy":
            age = snap.age_minutes(now)
            f = self.cfg.filters
            if (age is not None and age < f.wallet_scan_below_age_minutes) or snap.market_cap_usd < f.wallet_scan_below_market_cap_usd:
                ok, note = self._launch_check(snap, "copy")
                if not ok:
                    return note
        if lane == "copy" and (blocked := self._narrative_block(snap, now)):
            return blocked
        report = self.safety.check(snap.mint)
        if not report.ok:
            return "unsafe: " + "; ".join(report.reasons)
        if self.route_check is not None and (why := self.route_check.check(snap.mint, size)):
            return "unsafe: " + why
        if reason := self.executor.preflight(snap, size):
            return f"skipped: {reason}"
        return None

    def _open(self, snap: TokenSnapshot, size: float, now: datetime, lane: str, reason: str,
              managed: bool = True) -> Any:
        unchecked = {canonical_chain(c) for c in self.cfg.unchecked.chains}
        if snap.chain in unchecked or snap.chain in ALWAYS_UNCHECKED_CHAINS:
            snap.unchecked = True
        if is_unchecked(snap):
            if self.cfg.execution.mode == "live" or getattr(self.executor, "live", True):
                from .execution import UncheckedLiveError

                raise UncheckedLiveError(f"refused: {snap.chain} is UNCHECKED (no safety check); paper-only")
            reason = f"UNCHECKED: no safety check exists for {snap.chain} | {reason}"
        fill = self.executor.buy(snap, size)
        pos = self.pf.open(snap, fill, now, 0.0, reason=reason, lane=lane, managed=managed)
        pos.kind = self.kinds.get(snap.mint, "")
        if self.analytics is not None and snap.chain == "solana":
            self.analytics.log_entry(snap, lane, 0.0, size, fill.price_usd, now, None, kind=pos.kind)
        log.info("BUY %s (%s, %s lane) $%.2f @ %.10g | %s | liq $%.0f mcap $%.0f | %s", snap.symbol, snap.chain,
                 lane, size, fill.price_usd, reason, snap.liquidity_usd, snap.market_cap_usd, snap.url)
        if lane != "manual":
            if self.telemetry is not None:
                self.telemetry.bought(lane)
            self._announce(snap, now, lane, reason, size, fill.price_usd)
        return pos

    def enter_copy_signals(self, now: datetime) -> None:
        """Copy lane: low caps a tracked wallet just bought (data.copytrade)."""
        tracker = self.copy_tracker
        if tracker is None:
            return
        from .data.dexscreener import GMGN_TO_DEX, norm_address

        cc, f = self.cfg.copy, self.cfg.filters
        pending = []
        for sig in tracker.signals():
            chain = GMGN_TO_DEX.get(sig.chain, sig.chain)
            mint = norm_address(chain, sig.token)
            if self.risk.token_blocked(self.pf, mint, now) or mint in f.blacklist:
                tracker.consume(sig.chain, sig.token)
                continue
            self.chains[mint] = canonical_chain(chain)
            pending.append((sig, chain, mint))
        if not pending:
            return
        if block := self._entry_block_reason(now, "copy"):
            sig, chain, mint = pending[0]
            self._lane_note(now, "copy", sig.symbol, chain, mint, f"waiting: {block}")
            return
        snaps = self._fetch([mint for _, _, mint in pending], any_quote=True)  # one lookup per chain for every signal
        for sig, chain, mint in pending:
            if block := self._entry_block_reason(now, "copy"):
                self._lane_note(now, "copy", sig.symbol, chain, mint, f"waiting: {block}")
                return
            snap = snaps.get(mint)
            if snap is None:
                self._lane_note(now, "copy", sig.symbol, chain, mint, "waiting: no DexScreener pair yet")
                continue
            why = None
            if snap.market_cap_usd >= f.min_market_cap_usd:
                why = f"skipped: not a low cap (${snap.market_cap_usd:,.0f}; the momentum lane judges it)"
            elif snap.market_cap_usd < cc.min_market_cap_usd:
                why = f"skipped: market cap ${snap.market_cap_usd:,.0f} < ${cc.min_market_cap_usd:,.0f}"
            elif snap.liquidity_usd < cc.min_liquidity_usd:
                why = f"skipped: liquidity ${snap.liquidity_usd:,.0f} < ${cc.min_liquidity_usd:,.0f}"
            size = min(cc.position_usd, self.executor.available_usd(self.pf)) if cc.position_usd \
                else self.risk.position_size_usd(self.pf, self.executor.available_usd(self.pf))
            if why is None and size <= 0:
                why = "skipped: not enough cash"
            why = why or self.token_checks(snap, size, now, "copy")
            if why:
                self._lane_note(now, "copy", snap, chain, mint, why)
                if not why.startswith("waiting"):
                    tracker.consume(sig.chain, sig.token)
                continue
            wallets = ", ".join(w[:6] + "…" for w in sig.wallets)
            try:
                self._open(snap, size, now, "copy", f"copy: {len(sig.wallets)} tracked wallet(s) bought "
                                                    f"${sig.usd:,.0f} ({wallets})")
                self._lane_note(now, "copy", snap, chain, mint, "bought")
            except Exception as exc:
                log.error("BUY %s (copy) failed: %s", snap.symbol, exc)
                self._lane_note(now, "copy", snap, chain, mint, f"buy failed: {exc}")
            tracker.consume(sig.chain, sig.token)

    def enter_longterm(self, now: datetime) -> None:
        """Long-term lane: buy qualified coins (data.longterm) while it has free slots."""
        scanner = self.longterm
        if scanner is None or (self._next_longterm is not None and now < self._next_longterm):
            return
        self._next_longterm = now + timedelta(minutes=1)  # its candidates change every few hours, not seconds
        lt = self.cfg.longterm
        held = sum(1 for p in self.pf.positions.values() if p.lane == "longterm")
        for v in scanner.qualified():
            if held >= lt.max_positions:
                return
            if self.risk.token_blocked(self.pf, v.address, now):
                continue
            if block := self._entry_block_reason(now, "longterm"):
                self._lane_note(now, "longterm", v.symbol, v.chain, v.address, f"waiting: {block}")
                return
            self.chains[v.address] = canonical_chain(v.chain)
            snap = self._fetch([v.address], any_quote=True).get(v.address)
            if snap is None:
                continue
            size = min(lt.position_usd, self.executor.available_usd(self.pf))
            why = "skipped: not enough cash" if size < self.cfg.risk.min_position_usd else \
                self.token_checks(snap, size, now, "longterm")
            if why:
                self._lane_note(now, "longterm", snap, v.chain, v.address, why)
                continue
            facts = v.facts
            try:
                self._open(snap, size, now, "longterm",
                           f"long-term: {facts.get('age_days', '?')} days old, {facts.get('below_high_pct', '?')}% below "
                           f"its high, {facts.get('holders', '?')} holders ({facts.get('large_holders', '?')} large), "
                           f"{snap.buys_h24} buys in 24h")
                self._lane_note(now, "longterm", snap, v.chain, v.address, "bought")
                held += 1
            except Exception as exc:
                log.error("BUY %s (long-term) failed: %s", snap.symbol, exc)

    def lookup(self, query: str) -> list[TokenSnapshot]:
        if self.multichain is None or not hasattr(self.multichain, "lookup"):
            raise RuntimeError("Token search isn't available in this mode")
        return self.multichain.lookup(query)

    def snapshot_for(self, chain: str, address: str) -> TokenSnapshot:
        from .data.dexscreener import norm_address

        chain = (chain or "solana").strip().lower()
        mint = norm_address(chain, address)
        if mint not in self.pf.positions:  # a held token keeps the chain it was bought on
            self.chains[mint] = canonical_chain(chain)
        snap = self._fetch([mint], any_quote=True).get(mint)
        if snap is None:
            raise ValueError(f"No market data for that token on {chain}")
        return snap

    def falling_knife(self, snap: TokenSnapshot) -> str | None:
        drop = self.cfg.filters.max_drop_m5_pct
        if drop is not None and snap.price_change_m5 <= -drop:
            return f"falling knife ({snap.price_change_m5:+.0f}% in 5 min)"
        return None

    def jupiter_check(self) -> Any:
        from .data.jupiter_tokens import JupiterTokenSafety

        find = getattr(self.safety, "find", None)
        return self.safety if isinstance(self.safety, JupiterTokenSafety) else (find(JupiterTokenSafety) if find else None)

    def manual_check(self, snap: TokenSnapshot, usd: float) -> list[str]:
        """Warnings for a manual buy (shown, never blocking: it's your call)."""
        knife = [knife] if (knife := self.falling_knife(snap)) else []
        if snap.chain != "solana":
            if self.chain_safety is None:
                return knife + [f"no honeypot check available for {snap.chain}"]
            return knife + list(self.chain_safety.check(snap.chain, snap.mint).reasons)
        warnings: list[str] = knife
        if (jup := self.jupiter_check()) is not None:
            warnings += jup.check(snap.mint).reasons
        if self.profiler is not None:
            try:
                prof = self.profiler.profile(snap)
                warnings += [f"honeypot risk: {f}" for f in prof.mint_flags]
            except Exception:
                pass
        if self.route_check is not None and (why := self.route_check.check(snap.mint, usd)):
            warnings.append(why)
        return warnings

    def manual_buy(self, chain: str, address: str, usd: float, managed: bool, source: str = "dashboard") -> str:
        """Paper-buy any token on any chain DexScreener covers. managed: the agent's exits apply to it;
        otherwise only you sell it."""
        from .data.dexscreener import norm_address

        if self.cfg.execution.mode != "paper":
            raise ValueError("Manual trades are paper-only")
        chain = (chain or "solana").strip().lower()
        mint = norm_address(chain, address)
        if mint in self.pf.positions:
            raise ValueError(f"Already holding {self.pf.positions[mint].symbol}; sell it or switch who trades it")
        if not usd or usd <= 0:
            raise ValueError("Enter an amount in USD")
        if usd > self.executor.available_usd(self.pf):
            raise ValueError(f"Only ${self.executor.available_usd(self.pf):,.2f} of paper cash available")
        if usd > self.cfg.risk.max_position_usd:
            raise ValueError(f"Manual buys are capped at ${self.cfg.risk.max_position_usd:,.2f} by "
                             "risk.max_position_usd")
        now = self.clock()
        snap = self.snapshot_for(chain, mint)
        warnings = self.manual_check(snap, usd)
        who = "the agent trades it" if managed else "you trade it"
        self._open(snap, usd, now, "manual", f"manual buy ({source}; {who})" +
                   (f"; warnings: {'; '.join(warnings)}" if warnings else ""), managed=managed)
        self.save()
        return f"Bought ${usd:,.2f} of {snap.symbol} on {chain}; {who}" + \
            (f". Warnings: {'; '.join(warnings)}" if warnings else "")

    def sell_part(self, mint: str, fraction: float, reason: str) -> bool:
        if mint not in self.pf.positions:
            raise ValueError("No open position for that token")
        if not 0 < fraction <= 1:
            raise ValueError("Sell between 1% and 100%")
        self._sell(mint, ExitDecision(1.0 if fraction >= 0.999 else fraction, reason),
                   self._fetch([mint]).get(mint), self.clock())
        self.save()
        return True

    def set_managed(self, mint: str, managed: bool) -> str:
        pos = self.pf.positions.get(mint)
        if pos is None:
            raise ValueError("No open position for that token")
        pos.managed = bool(managed)
        if managed:  # fresh review timers: the agent picks it up from where it is now
            pos.next_review_at = pos.dip_since = None
        log.info("%s: %s", pos.symbol, "the agent trades it" if managed else "you trade it (no automatic sells)")
        self.save()
        return f"{pos.symbol}: {'the agent trades it' if managed else 'you trade it'}"

    def _follow_scans(self, now: datetime) -> None:
        """Scan log: read the price of logged coins at 15 min, 1 h and 4 h (at most once a minute) and save it."""
        if self.scanlog is None:
            return

        def fetch(mints: list[str]) -> dict[str, TokenSnapshot]:
            for m in mints:  # a coin logged before a restart: its chain is on its row
                chain = (self.scanlog.pending.get(m) or {}).get("chain")
                if chain and m not in self.chains:
                    self.chains[m] = canonical_chain(chain)
            return self._fetch(mints)

        try:
            self.scanlog.follow_up(now.timestamp(), fetch)
        except Exception as exc:
            log.warning("Scan log follow-up failed: %s", exc)

    def _record_scan(self, now: datetime, evals: list[EntryEvaluation], outcomes: dict[str, str]) -> None:
        self.last_scan_at = now
        self.note_images(e.snapshot for e in evals)
        if self.scanlog is not None:
            try:
                extras = {}
                if self.kols is not None:
                    for e in evals:
                        if (k := self.kols.stats(e.snapshot.chain, e.snapshot.mint)) is not None:
                            extras[e.snapshot.mint] = {"kol_bought": k.bought, "kol_sold": k.sold}
                self.scanlog.observe(now.timestamp(), evals, outcomes, self.kinds, extras)
            except Exception as exc:
                log.warning("Scan log failed: %s", exc)
        self.last_scan = [
            {
                "mint": e.snapshot.mint, "symbol": e.snapshot.symbol, "chain": e.snapshot.chain, "url": e.snapshot.url,
                "score": e.score, "passed": e.passed, "reasons": e.reasons, "lane": e.lane,
                "kind": self.kinds.get(e.snapshot.mint),
                "volume_h1": e.snapshot.volume_h1,
                "outcome": outcomes.get(e.snapshot.mint, ""),
                "liquidity_usd": e.snapshot.liquidity_usd, "market_cap_usd": e.snapshot.market_cap_usd,
                "price_change_m5": e.snapshot.price_change_m5, "price_change_h1": e.snapshot.price_change_h1,
                "buy_sell_ratio_h1": e.snapshot.buy_sell_ratio_h1, "age_minutes": e.snapshot.age_minutes(now),
                "has_image": bool(e.snapshot.image_url),
            }
            for e in evals
        ]

