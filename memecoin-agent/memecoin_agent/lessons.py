"""The agent learning from its own mistakes. Read it with `memecoin-agent lessons`.

Three parts, all fed by the files the agent already writes (trades.csv, entries.csv, after_exit.csv, scans.csv):

1. Post-mortems (postmortem): every closed trade that lost money gets one label for what went wrong:

       rug              liquidity pulled, or the trade lost rug_loss_pct or more
       larpcheck flag   sold because LarpCheck flagged it while held
       sold too early   stopped out, then the coin rose 50%+ above our sale within 12 hours
       chased a pump    bought after a big run (+30% in 5 minutes or +200% in the hour)
       slow bleed       the time stop sold it
       stopped out      a plain stop loss
       other            anything else

2. Bad actors (BadActors): when a trade ends as a rug, the coin's deployer wallet, website domain and X account are
   remembered for bad_actor_days, and a new candidate tied to any of them is skipped. Launchpad factories (one
   deployer behind many coins) are never remembered: listed in ignore_deployers, or seen deploying 3+ coins.

3. Learned rules (learn_rules): entry patterns that our losing trades shared, like "up 40%+ in the last 5 minutes"
   or "buy/sell ratio under 1.1". Rules are learned on the older trades: only those that had also closed before the
   newest holdout_share of trades began (an older trade still open then is left out, its outcome came too late).
   Everything about a rule is chosen there: its threshold, skip (its trades averaged below skip_below_pct) or half
   size, which of two overlapping rules stays, and the order. Then each chosen rule meets the validation trades
   once, pass or fail: it is kept only if the trades it matches ALSO lost there. The newest final_share of trades is
   a final period no decision uses: the kept rules are only measured there, the honest estimate of what they do.
   Each period only counts trades that closed before the next one began.

   Many candidate rules are tried, so some will pass by luck: that is why each needs the out-of-sample test, an
   expiry (expiry_days, then it must pass again on the newer data), and a retirement check (the coins a skip rule
   skipped are followed in the scan log; if they did fine, the rule is retired).

Every lesson only skips a coin or makes a buy smaller. None removes, loosens or replaces a safety check.
"""

from __future__ import annotations

import json
import logging
import os
import re
import statistics
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import httpx

from .analytics import RoundTrip, round_trips
from .config import LessonsConfig
from .models import TokenSnapshot

log = logging.getLogger(__name__)

LABELS = ("rug", "larpcheck flag", "sold too early", "chased a pump", "slow bleed", "stopped out", "other")
SOLD_EARLY_PCT = 50.0  # the coin rose this much above our sale price after a losing exit
CHASE_M5, CHASE_H1 = 30.0, 200.0
SHARED_DEPLOYER_COINS = 3  # a deployer seen behind this many coins is a launch service, never a bad actor
# Not a project's own website: social networks, link pages, launchpads and market sites.
NOT_A_SITE = {"x.com", "twitter.com", "t.me", "telegram.me", "telegram.org", "discord.gg", "discord.com",
              "dexscreener.com", "pump.fun", "github.com", "linktr.ee", "youtube.com", "youtu.be", "tiktok.com",
              "instagram.com", "medium.com", "gmgn.ai", "birdeye.so", "solscan.io", "etherscan.io", "bscscan.com",
              "basescan.org", "coingecko.com", "coinmarketcap.com", "reddit.com", "facebook.com", "warpcast.com",
              "larpcheck.app", "rugcheck.xyz", "bubblemaps.io", "jup.ag", "raydium.io", "uniswap.org",
              "heyresearch.xyz", "linkedin.com", "beacons.ai", "bio.link", "carrd.co", "letsbonk.fun"}
NOT_A_HANDLE = {"i", "home", "search", "intent", "share", "hashtag", "explore", "settings"}
GOPLUS_CHAIN = {"ethereum": 1, "bsc": 56, "base": 8453, "arbitrum": 42161, "polygon": 137, "avalanche": 43114,
                "robinhood": 4663}

# Entry features a rule can use: the entries.csv column, how to read it off a live candidate, and which side of a
# threshold is the risky one (">=": high values lost, "<=": low values lost).
FEATURES: dict[str, tuple[Callable[[TokenSnapshot, float, datetime], float | None], tuple[str, ...], str]] = {
    "chg_m5": (lambda s, sc, now: s.price_change_m5, (">=",), "5m price change %"),
    "chg_h1": (lambda s, sc, now: s.price_change_h1, (">=", "<="), "1h price change %"),
    "buy_sell_m5": (lambda s, sc, now: s.buy_sell_ratio_m5, ("<=",), "5m buy/sell ratio"),
    "buy_sell_h1": (lambda s, sc, now: s.buy_sell_ratio_h1, ("<=",), "1h buy/sell ratio"),
    "age_min": (lambda s, sc, now: s.age_minutes(now), ("<=", ">="), "age (minutes)"),
    "liquidity_usd": (lambda s, sc, now: s.liquidity_usd, ("<=",), "liquidity $"),
    "market_cap_usd": (lambda s, sc, now: s.market_cap_usd, ("<=", ">="), "market cap $"),
    "volume_h1": (lambda s, sc, now: s.volume_h1, ("<=", ">="), "1h volume $"),
    "txns_h1": (lambda s, sc, now: float(s.txns_h1), ("<=",), "1h transactions"),
    "score": (lambda s, sc, now: sc, ("<=",), "entry score"),
}
QUANTILES = {">=": (0.67, 0.8), "<=": (0.2, 0.33)}


def _f(v: Any) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x == x else None  # NaN


def _mean(xs: list[float]) -> float:
    return statistics.fmean(xs) if xs else 0.0


# -- 1. post-mortems -----------------------------------------------------------------------------------------------
def postmortem(rt: RoundTrip, rug_loss_pct: float = 80.0) -> str | None:
    """What went wrong with one closed trade (None: it made money, or broke even)."""
    if rt.closed is None or rt.pnl >= 0:
        return None
    kinds = set(rt.kinds)
    if "liquidity pulled" in kinds or rt.pct <= -rug_loss_pct:
        return "rug"
    if "larpcheck flag" in kinds:
        return "larpcheck flag"
    high = _f(rt.after.get("high_pct"))
    if high is not None and high >= SOLD_EARLY_PCT and kinds & {"stop loss", "trailing stop", "time stop", "dip review"}:
        return "sold too early"
    m5, h1 = _f(rt.entry.get("chg_m5")), _f(rt.entry.get("chg_h1"))
    if (m5 is not None and m5 >= CHASE_M5) or (h1 is not None and h1 >= CHASE_H1):
        return "chased a pump"
    if rt.final_kind == "time stop":
        return "slow bleed"
    if rt.final_kind in ("stop loss", "trailing stop"):
        return "stopped out"
    return "other"


def left_on_table(rt: RoundTrip) -> bool:
    """A winning trade sold before the coin doubled again (12h after-sale window)."""
    high = _f(rt.after.get("high_pct"))
    return rt.pnl > 0 and high is not None and high >= 100


@dataclass
class PostmortemSummary:
    trades: int
    losers: int
    by_label: dict[str, tuple[int, float]]  # label -> (count, dollars lost)
    left_on_table: int
    recent: list[tuple[RoundTrip, str]]  # newest losers first

    def lines(self, top: int = 10) -> list[str]:
        out = [f"{self.trades} closed trades, {self.losers} lost money."]
        for label in LABELS:
            n, usd = self.by_label.get(label, (0, 0.0))
            if n:
                out.append(f"  {label:<16} {n:>4}  {usd:>+10.2f}")
        if self.left_on_table:
            out.append(f"  {self.left_on_table} winning trade(s) were sold before the coin doubled again")
        return out


def summarize(trips: list[RoundTrip], rug_loss_pct: float = 80.0) -> PostmortemSummary:
    closed = [r for r in trips if r.closed is not None]
    by: dict[str, list[float]] = {}
    labelled = []
    for r in closed:
        label = postmortem(r, rug_loss_pct)
        if label:
            by.setdefault(label, []).append(r.pnl)
            labelled.append((r, label))
    labelled.sort(key=lambda x: x[0].closed or x[0].opened, reverse=True)
    return PostmortemSummary(len(closed), len(labelled), {k: (len(v), sum(v)) for k, v in by.items()},
                             sum(1 for r in closed if left_on_table(r)), labelled)


# -- 2. bad actors --------------------------------------------------------------------------------------------------
def identities(links: list[str]) -> list[tuple[str, str]]:
    """("site", domain) and ("x", handle) pairs from a coin's website and social links."""
    out: list[tuple[str, str]] = []
    for link in links or []:
        try:
            u = urlparse(link if "://" in link else f"https://{link}")
        except ValueError:
            continue
        host = (u.hostname or "").lower().removeprefix("www.")
        if not host:
            continue
        parts = [p for p in u.path.split("/") if p]
        if host in ("x.com", "twitter.com", "mobile.twitter.com"):
            if len(parts) >= 3 and parts[0] == "i" and parts[1] == "communities":
                out.append(("x", f"community/{parts[2]}"))
            elif parts and parts[0].lower() not in NOT_A_HANDLE and re.fullmatch(r"[A-Za-z0-9_]{1,15}", parts[0]):
                out.append(("x", parts[0].lower()))
        elif host not in NOT_A_SITE and not any(host.endswith("." + d) for d in NOT_A_SITE):
            out.append(("site", host))
    return list(dict.fromkeys(out))


@dataclass
class BadActor:
    kind: str  # "deployer", "site", "x" or "mint"
    value: str
    reason: str
    symbol: str
    mint: str
    at: str  # ISO time it was remembered

    def label(self) -> str:
        what = {"deployer": "deployer", "site": "website", "x": "X account", "mint": "coin"}.get(self.kind, self.kind)
        return f"{what} {self.value}"


class DeployerLookup:
    """Who deployed a coin: RugCheck's report on Solana, GoPlus on EVM chains. Free; None when unknown."""

    def __init__(self, http: httpx.Client | None = None) -> None:
        self.http = http or httpx.Client(timeout=6.0, headers={"Accept": "application/json"})
        self.cache: dict[str, str | None] = {}

    def __call__(self, chain: str, mint: str) -> str | None:
        key = f"{chain}:{mint}"
        if key in self.cache:
            return self.cache[key]
        who: str | None = None
        try:
            if chain == "solana":
                r = self.http.get(f"https://api.rugcheck.xyz/v1/tokens/{mint}/report")
                if r.status_code == 200:
                    who = (r.json() or {}).get("creator")
            elif chain in GOPLUS_CHAIN:
                r = self.http.get(f"https://api.gopluslabs.io/api/v1/token_security/{GOPLUS_CHAIN[chain]}",
                                  params={"contract_addresses": mint})
                if r.status_code == 200:
                    res = ((r.json() or {}).get("result") or {}).get(mint.lower()) or {}
                    who = res.get("creator_address")
        except (httpx.HTTPError, ValueError, AttributeError) as exc:
            log.debug("Deployer lookup for %s failed: %s", mint, exc)
            return None  # not cached: try again next time
        who = str(who).lower() if who and chain != "solana" else (str(who) if who else None)
        self.cache[key] = who
        if len(self.cache) > 20_000:
            self.cache = dict(list(self.cache.items())[-10_000:])
        return who


# -- 3. learned rules -----------------------------------------------------------------------------------------------
@dataclass
class Rule:
    feature: str
    op: str  # ">=" or "<="
    threshold: float
    lane: str = "*"  # "*" = every lane
    action: str = "half"  # "skip" or "half"
    train_n: int = 0
    train_avg: float = 0.0  # matched trades' average % (learning set, in-sample)
    train_rest: float = 0.0  # the other trades' average %
    train_lost: float = 0.0  # dollars the learning set's matched trades lost (how rules are chosen and ranked)
    test_n: int = 0
    test_avg: float = 0.0  # matched trades' average % on the held-out newest trades (out-of-sample)
    test_rest: float = 0.0
    test_saved: float = 0.0  # dollars the validation matches lost (the pass/fail test; never used to choose)
    final_n: int | None = None  # the final period, used for no decision: None until measured
    final_avg: float = 0.0
    final_rest: float = 0.0
    final_lost: float = 0.0
    status: str = "candidate"  # candidate / active / observing / retired
    activated_at: str | None = None
    expires_at: str | None = None
    retired_why: str = ""
    evaluated_at: str | None = None

    @property
    def id(self) -> str:
        return f"{self.lane}:{self.feature}{self.op}{self.threshold:g}"

    def describe(self) -> str:
        name = FEATURES[self.feature][2] if self.feature in FEATURES else self.feature
        lane = "" if self.lane == "*" else f" ({self.lane} lane)"
        return f"{name} {'at least' if self.op == '>=' else 'at most'} {self.threshold:g}{lane}"

    def covers(self, other: "Rule") -> bool:
        """This rule already does everything `other` does: same feature and direction, its lane (or every lane),
        a range that contains other's whole range, and an action at least as strict (skip covers half size)."""
        if (self.feature, self.op) != (other.feature, other.op) or self.lane not in ("*", other.lane):
            return False
        wider = self.threshold <= other.threshold if self.op == ">=" else self.threshold >= other.threshold
        return wider and (self.action == "skip" or other.action == "half")

    def matches_row(self, row: dict[str, Any], lane: str) -> bool:
        if self.lane != "*" and lane != self.lane:
            return False
        v = _f(row.get(self.feature))
        return v is not None and (v >= self.threshold if self.op == ">=" else v <= self.threshold)

    def matches(self, snap: TokenSnapshot, lane: str, score: float, now: datetime) -> bool:
        if self.lane != "*" and lane != self.lane or self.feature not in FEATURES:
            return False
        try:
            v = _f(FEATURES[self.feature][0](snap, score, now))
        except Exception:
            return False
        return v is not None and (v >= self.threshold if self.op == ">=" else v <= self.threshold)

    def stats_text(self) -> str:
        text = (f"learning {self.train_n} trades avg {self.train_avg:+.1f}% vs {self.train_rest:+.1f}% for the rest "
                f"(IN-SAMPLE); validation {self.test_n} trades avg {self.test_avg:+.1f}% vs {self.test_rest:+.1f}% "
                f"(passed, ${-self.test_saved:,.2f} lost)")
        if self.final_n is None:
            return text
        if not self.final_n:
            return text + "; final period: no matching trades yet"
        return text + (f"; final period {self.final_n} trades avg {self.final_avg:+.1f}% vs {self.final_rest:+.1f}% "
                       f"(UNTOUCHED, ${-self.final_lost:,.2f} lost)")


def _threshold(values: list[float], q: float) -> float:
    v = sorted(values)
    x = v[min(len(v) - 1, max(0, int(round(q * (len(v) - 1)))))]
    return float(f"{x:.3g}")  # a readable number


@dataclass
class Periods:
    """Trades split by time: learning (oldest), validation (next), final (newest, untouched by any decision)."""
    learn: list[RoundTrip]
    validate: list[RoundTrip]
    final: list[RoundTrip]
    purged_learn: int = 0  # learning trades left out: still open when validation began
    purged_validate: int = 0  # validation trades left out: still open when the final period began


def split(trips: list[RoundTrip], validation_share: float, final_share: float = 0.0) -> Periods:
    """The newest final_share of trades by open time is the final period; the validation_share before it, the
    validation period; the rest, the learning period. A trade must also have CLOSED before the next period's first
    trade opened, or it is left out: its result was only known during the later period."""
    usable = sorted(trips, key=lambda r: r.opened)
    n = len(usable)
    f_cut = n - int(round(n * final_share))
    v_cut = f_cut - int(round(n * validation_share))
    learn, validate, final = usable[:v_cut], usable[v_cut:f_cut], usable[f_cut:]

    def before(trades: list[RoundTrip], nxt: list[RoundTrip]) -> list[RoundTrip]:
        if not nxt:
            return trades
        start = nxt[0].opened
        # Strictly before: an exit journalled at the same tick as the next period's first entry can't be shown to
        # have been known first, so it is left out.
        return [r for r in trades if r.closed is not None and r.closed < start]

    kept_learn, kept_validate = before(learn, validate or final), before(validate, final)
    return Periods(kept_learn, kept_validate, final, len(learn) - len(kept_learn), len(validate) - len(kept_validate))


def learn_rules(trips: list[RoundTrip], cfg: LessonsConfig) -> tuple[list[Rule], str]:
    """Rules that held up out-of-sample, best (by the learning period) first, and a one-line note on the data.

    Three periods by time. Learning: everything about a rule is chosen there (threshold, skip or half size, which of
    two overlapping rules stays, the order). Validation: each chosen rule is tested once, pass or fail; only rules
    that pass can switch on. Final: the newest trades, used for no decision at all; the passed rules' numbers there
    are the estimate to trust, since validation itself filtered rules (several share it, so some passes are luck)."""
    usable = [r for r in trips if r.closed is not None and r.cost > 0 and r.entry]
    if len(usable) < cfg.min_trades:
        return [], f"watching: {len(usable)} finished trades with entry data, rules start at {cfg.min_trades}"
    p = split(usable, cfg.holdout_share, cfg.final_share)
    train = p.learn
    lanes = ["*"] + sorted({r.entry.get("lane") or "" for r in train} - {""})
    chosen: dict[tuple[str, str], Rule] = {}
    for lane in lanes:
        tr = [r for r in train if lane == "*" or r.entry.get("lane") == lane]
        if len(tr) < cfg.min_matched_train * 2:
            continue
        if lane != "*" and len(tr) == len(train):
            continue  # every learning trade is in this lane: the all-lanes rules already say it
        for feat, (_, ops, _) in FEATURES.items():
            vals = [v for v in (_f(r.entry.get(feat)) for r in tr) if v is not None]
            if len(vals) < cfg.min_matched_train * 2:
                continue
            for op in ops:
                for q in QUANTILES[op]:
                    rule = Rule(feat, op, _threshold(vals, q), lane)
                    if _learn(rule, tr, cfg):  # the learning period's verdict only
                        key = (lane, feat)
                        if key not in chosen or rule.train_lost < chosen[key].train_lost:
                            chosen[key] = rule
    tested = sorted(chosen.values(), key=lambda r: r.train_lost)  # most money the learning matches lost first
    in_lane = lambda r, trades: [t for t in trades if r.lane == "*" or t.entry.get("lane") == r.lane]  # noqa: E731
    passed = [r for r in tested if _holdout(r, in_lane(r, p.validate), cfg)]
    # A lane rule adds nothing only when a rule that also PASSED covers its whole range with an action at least as
    # strict; a rule with a different threshold or action, or whose global counterpart failed, stays.
    passed = [r for r in passed if not any(o is not r and o.lane == "*" and r.lane != "*" and o.covers(r) for o in passed)]
    for r in passed if p.final else []:  # the final period: measured, never used to decide anything
        _final(r, in_lane(r, p.final))
    left = []
    if p.purged_learn:
        left.append(f"{p.purged_learn} learning trade(s) still open when validation began")
    if p.purged_validate:
        left.append(f"{p.purged_validate} validation trade(s) still open when the final period began")
    note = (f"{len(usable)} finished trades: learned on the oldest {len(p.learn)}, validated on the next "
            f"{len(p.validate)}, final untouched period {len(p.final)}"
            + (f" (left out: {'; '.join(left)})" if left else "")
            + f". {len(tested)} rule(s) validated, {len(passed)} passed. " + _final_summary(passed, p.final))
    return passed, note


def _final(rule: Rule, final: list[RoundTrip]) -> None:
    lane_of = lambda r: r.entry.get("lane") or ""  # noqa: E731
    m = [r for r in final if rule.matches_row(r.entry, lane_of(r))]
    rest = [r for r in final if r not in m]
    rule.final_n, rule.final_avg, rule.final_rest = len(m), _mean([r.pct for r in m]), _mean([r.pct for r in rest])
    rule.final_lost = sum(r.pnl for r in m)


def _final_summary(rules: list[Rule], final: list[RoundTrip]) -> str:
    """What the passed rules, all together, would have caught in the final period (one trade counted once)."""
    if not final:
        return "No final period (lessons.final_share: 0)."
    if not rules:
        return f"Final period: {len(final)} trades, no rule to measure."
    lane_of = lambda r: r.entry.get("lane") or ""  # noqa: E731
    hit = [t for t in final if any(r.matches_row(t.entry, lane_of(t)) for r in rules)]
    rest = [t for t in final if t not in hit]
    if not hit:
        return f"Final period ({len(final)} trades, untouched): the passed rules matched none of them, so no estimate yet."
    return (f"Final period ({len(final)} trades, untouched): the passed rules matched {len(hit)}, which averaged "
            f"{_mean([t.pct for t in hit]):+.1f}% (${sum(t.pnl for t in hit):+,.2f}) vs {_mean([t.pct for t in rest]):+.1f}% "
            f"for the other {len(rest)}" + (" (too few to say much)" if len(hit) < 5 else "") + ".")


def _learn(rule: Rule, train: list[RoundTrip], cfg: LessonsConfig) -> bool:
    """Does the rule pick out losing trades in the learning set? Fills its learning stats and action."""
    lane_of = lambda r: r.entry.get("lane") or ""  # noqa: E731
    m = [r for r in train if rule.matches_row(r.entry, lane_of(r))]
    rest = [r for r in train if r not in m]
    if len(m) < cfg.min_matched_train or len(m) > cfg.max_match_share * len(train) or not rest:
        return False
    avg_m, avg_rest = _mean([r.pct for r in m]), _mean([r.pct for r in rest])
    if avg_m >= 0 or avg_m > avg_rest - cfg.min_gap_pct:
        return False
    rule.train_n, rule.train_avg, rule.train_rest = len(m), avg_m, avg_rest
    rule.train_lost = sum(r.pnl for r in m)
    rule.action = "skip" if avg_m <= cfg.skip_below_pct else "half"
    return True


def _holdout(rule: Rule, test: list[RoundTrip], cfg: LessonsConfig) -> bool:
    """One pass/fail test on the held-out trades. Nothing about the rule is changed by it except its reported stats."""
    lane_of = lambda r: r.entry.get("lane") or ""  # noqa: E731
    mt = [r for r in test if rule.matches_row(r.entry, lane_of(r))]
    rest_t = [r for r in test if r not in mt]
    rule.test_n = len(mt)
    rule.test_avg, rule.test_rest, rule.test_saved = _mean([r.pct for r in mt]), _mean([r.pct for r in rest_t]), \
        sum(r.pnl for r in mt)
    if len(mt) < cfg.min_matched_test:
        return False
    return rule.test_avg < 0 and (not rest_t or rule.test_avg < rule.test_rest) and rule.test_saved < 0


# -- the live object --------------------------------------------------------------------------------------------------
def _iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).isoformat()


def _parse(s: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(s) if s else None
    except ValueError:
        return None


class Lessons:
    """Bad-actor blocking and learned rules for the buy path, plus the weekly report. Never raises into a scan."""

    def __init__(self, cfg: LessonsConfig, trades_csv: str | Path, state_dir: str | Path,
                 scan_log: str | Path | None = None, deployer: Callable[[str, str], str | None] | None = None,
                 poster: Callable[[dict], bool] | None = None, read_only: bool = False) -> None:
        self.cfg = cfg
        self.read_only = read_only  # `memecoin-agent lessons`: report without touching the running agent's file
        self.trades_csv, self.dir = Path(trades_csv), Path(state_dir)
        self.scan_log = Path(scan_log) if scan_log else None
        self.path = Path(cfg.file)
        self.deployer = deployer
        self.poster = poster
        self.actors: dict[str, BadActor] = {}  # "kind:value" -> actor
        self.rules: list[Rule] = []  # active and retired (candidates are recomputed)
        self.candidates: list[Rule] = []
        self.note = ""
        self.deployer_coins: dict[str, list[str]] = {}  # deployer -> mints seen (shared deployers are not bad actors)
        self.watched: dict[str, dict[str, Any]] = {}  # mint -> what we know of a held coin, for when it rugs
        self.handled: set[str] = set()  # round trips already judged ("mint@opened")
        # What lessons actually did, recorded when it happened, and the hour after: {"kind": "skip" / "buy", "rules":
        # rule ids applied (a buy's halving rules; empty = full size), "mint", "symbol", "at", "price" (at the decision),
        # "full_usd" / "actual_usd" (a buy), "ret_1h" (price an hour after the decision vs then; None until measured),
        # "observed_at" (quote time) or "missed_1h" (window expired)}. The "since switched on" report and rule retirement read only these.
        self.decisions: list[dict[str, Any]] = []
        self.last_learn: str | None = None
        self.last_post: str | None = None
        self._load()

    # persistence
    def _load(self) -> None:
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        for a in d.get("bad_actors", []):
            try:
                actor = BadActor(**a)
                self.actors[f"{actor.kind}:{actor.value}"] = actor
            except TypeError:
                continue
        for r in d.get("rules", []):
            try:
                self.rules.append(Rule(**r))
            except TypeError:
                continue
        self.deployer_coins = {k: list(v) for k, v in (d.get("deployer_coins") or {}).items()}
        self.watched = dict(d.get("watched") or {})
        self.handled = set(d.get("handled") or [])
        self.decisions = [x for x in d.get("decisions") or [] if isinstance(x, dict)]
        for decision in self.decisions:
            # Old observations have no verifiable quote time. Preserve their values for audit.
            decision.pop("gone", None)
            if decision.get("ret_1h") is not None and not decision.get("observed_at"):
                decision["unverified_ret_1h"] = decision["ret_1h"]
                decision["ret_1h"] = None
        self.last_learn, self.last_post = d.get("last_learn"), d.get("last_post")

    def save(self) -> None:
        if self.read_only:
            return
        d = {"bad_actors": [asdict(a) for a in self.actors.values()], "rules": [asdict(r) for r in self.rules],
             "deployer_coins": {k: v[-20:] for k, v in list(self.deployer_coins.items())[-5000:]},
             "watched": self.watched, "handled": sorted(self.handled)[-5000:], "decisions": self.decisions[-5000:],
             "last_learn": self.last_learn, "last_post": self.last_post}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(d, indent=1), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError as exc:
            log.warning("Could not save %s: %s", self.path, exc)

    def trips(self) -> list[RoundTrip]:
        return round_trips(self.trades_csv, self.dir / "entries.csv", self.dir / "after_exit.csv")

    # bad actors
    def _deployer_of(self, snap: TokenSnapshot) -> str | None:
        if not self.cfg.resolve_deployer or self.deployer is None:
            return None
        who = self.deployer(snap.chain, snap.mint)
        if who:
            seen = self.deployer_coins.setdefault(who, [])
            if snap.mint not in seen:
                seen.append(snap.mint)
        return who

    def _shared(self, deployer: str) -> bool:
        ignored = {d.lower() for d in self.cfg.ignore_deployers}
        return deployer.lower() in ignored or len(self.deployer_coins.get(deployer, [])) >= SHARED_DEPLOYER_COINS

    def bought(self, snap: TokenSnapshot, now: datetime | None = None, price: float | None = None,
               rules: list[str] | tuple[str, ...] = (), full_usd: float | None = None,
               actual_usd: float | None = None) -> None:
        """A coin we just bought: who is behind it (in case it rugs), and the buy as it was filled: the halving rules
        actually applied (none: full size), the size before and after them, and the fill price and time."""
        if not self.cfg.enabled:
            return
        if now is not None:
            self.decisions.append({"kind": "buy", "rules": list(rules), "mint": snap.mint, "symbol": snap.symbol,
                                   "chain": snap.chain, "at": _iso(now), "price": price or snap.price_usd,
                                   "full_usd": full_usd, "actual_usd": actual_usd, "ret_1h": None})
        try:
            who = self._deployer_of(snap)
        except Exception as exc:
            log.debug("Deployer lookup failed for %s: %s", snap.symbol, exc)
            who = None
        self.watched[snap.mint] = {"symbol": snap.symbol, "chain": snap.chain, "links": list(snap.links or []),
                                   "deployer": who}
        self.save()

    def remember(self, mint: str, symbol: str, reason: str, now: datetime, links: list[str] | None = None,
                 deployer: str | None = None) -> list[BadActor]:
        """Remember a rugged coin's deployer, website and X account. Returns what was added."""
        added = []
        items = [("mint", mint)] + identities(links or [])
        if deployer and not self._shared(deployer):
            items.append(("deployer", deployer))
        elif deployer:
            log.info("Not remembering deployer %s of %s: it launches many coins (a launchpad)", deployer, symbol)
        for kind, value in items:
            key = f"{kind}:{value}"
            if key not in self.actors:
                self.actors[key] = BadActor(kind, value, reason, symbol, mint, _iso(now))
                added.append(self.actors[key])
        if added:
            log.warning("Lesson: %s rugged (%s); remembering %s", symbol, reason,
                        ", ".join(a.label() for a in added if a.kind != "mint") or "the coin")
        self.save()
        return added

    def forget(self, value: str) -> int:
        """Drop remembered bad actors whose value matches (e.g. a wrongly blocked website)."""
        v = value.strip().lower()
        keys = [k for k, a in self.actors.items() if a.value.lower() == v or a.mint.lower() == v]
        for k in keys:
            del self.actors[k]
        if keys:
            self.save()
        return len(keys)

    def _prune(self, now: datetime) -> None:
        cut = now - timedelta(days=self.cfg.bad_actor_days)
        old = [k for k, a in self.actors.items() if (_parse(a.at) or now) < cut]
        for k in old:
            del self.actors[k]

    def bad_actor(self, snap: TokenSnapshot) -> BadActor | None:
        if not self.cfg.enabled or not self.cfg.block_bad_actors or not self.actors:
            return None
        hit = self.actors.get(f"mint:{snap.mint}")
        for kind, value in identities(snap.links):
            hit = hit or self.actors.get(f"{kind}:{value}")
        if hit is None and any(a.kind == "deployer" for a in self.actors.values()):
            who = self._deployer_of(snap)
            if who and not self._shared(who):
                hit = self.actors.get(f"deployer:{who}")
        return hit

    # the buy path
    def judge(self, snap: TokenSnapshot, lane: str, score: float, now: datetime) -> tuple[str | None, float, str]:
        """(why to skip or None, size factor <= 1, telemetry reason) for a candidate that passed every check."""
        if not self.cfg.enabled:
            return None, 1.0, ""
        actor = self.bad_actor(snap)
        if actor is not None:
            return (f"skipped: lesson learned, {actor.label()} was behind {actor.symbol}, which rugged us "
                    f"({actor.reason})"), 1.0, "bad_actor"
        if not self.cfg.auto_apply:
            return None, 1.0, ""
        factor, halves = 1.0, []
        for r in self.rules:
            if r.status == "observing" and r.matches(snap, lane, score, now):
                self._record_skip(r, snap, now, kind="shadow")
        for r in self.rules:
            expiry = _parse(r.expires_at)
            if r.status != "active" or (expiry and now >= expiry) or not r.matches(snap, lane, score, now):
                continue
            if r.action == "skip":
                self._record_skip(r, snap, now)
                return f"skipped: learned rule {r.id}: {r.describe()} lost before ({r.stats_text()})", 1.0, "learned_rule"
            factor, halves = 0.5, halves + [r.id]
        return None, factor, ("learned_half " + ", ".join(halves)) if halves else ""

    def _record_skip(self, rule: Rule, snap: TokenSnapshot, now: datetime, kind: str = "skip") -> None:
        """The moment a rule skipped a coin, and its price then. The same coin skipped by the same rule again on later
        scans (within a day) is the same decision, not a new one."""
        cut = now - timedelta(days=1)
        for d in reversed(self.decisions):
            at = _parse(d.get("at"))
            if at is not None and at < cut:
                break
            if (d.get("kind") == kind and d.get("mint") == snap.mint and d.get("chain") == snap.chain
                    and rule.id in d.get("rules", [])):
                return
        self.decisions.append({"kind": kind, "rules": [rule.id], "mint": snap.mint, "symbol": snap.symbol,
                               "chain": snap.chain, "at": _iso(now), "price": snap.price_usd, "ret_1h": None})
        self.save()

    def follow(self, now: datetime, fetch: Callable[[str, list[str]], dict[str, TokenSnapshot]], limit: int = 50) -> int:
        """Sample a current quote between 60 and 65 minutes after the decision."""
        due = []
        changed = False
        window = timedelta(minutes=5)
        for d in self.decisions:
            if d.get("ret_1h") is not None or d.get("missed_1h"):
                continue
            at = _parse(d.get("at"))
            if at is None:
                continue
            target = at + timedelta(hours=1)
            if now > target + window:
                d["missed_1h"] = True
                changed = True
            elif now >= target:
                due.append((d, target))

        # Missing quotes must not monopolize a limited batch.
        due.sort(key=lambda item: item[0].get("last_attempt_at", ""))
        batch = due[:limit]
        groups: dict[str, list[tuple[dict[str, Any], datetime]]] = {}
        for d, target in batch:
            groups.setdefault(d.get("chain") or "solana", []).append((d, target))
        for chain, group in groups.items():
            snaps = fetch(chain, list(dict.fromkeys(d["mint"] for d, _ in group)))
            for d, target in group:
                d["last_attempt_at"] = _iso(now)
                snap = snaps.get(d["mint"])
                price = _f(d.get("price"))
                if (snap and price and price > 0 and snap.price_usd > 0
                        and target <= snap.fetched_at <= target + window):
                    d["observed_at"] = _iso(snap.fetched_at)
                    d["ret_1h"] = round((snap.price_usd / price - 1) * 100, 2)
        if batch or changed:
            self.save()
        return len(batch)

    # learning
    def tick(self, now: datetime) -> None:
        """Judge newly closed trades, relearn rules when due, and post the weekly report when due."""
        if not self.cfg.enabled:
            return
        due = _parse(self.last_learn)
        if due is None or now - due >= timedelta(hours=self.cfg.relearn_hours):
            self.relearn(now)
        self._weekly(now)

    def relearn(self, now: datetime) -> None:
        trips = self.trips()
        self._judge_closed(trips, now)
        self._prune(now)
        if self.cfg.learn_rules:
            self.candidates, self.note = learn_rules(trips, self.cfg)
            self._update_rules(now, trips)
        self.last_learn = _iso(now)
        self.save()

    def _judge_closed(self, trips: list[RoundTrip], now: datetime) -> None:
        for rt in trips:
            key = f"{rt.mint}@{rt.opened.isoformat()}"
            if rt.closed is None or key in self.handled:
                continue
            self.handled.add(key)
            if postmortem(rt, self.cfg.rug_loss_pct) == "rug":
                info = self.watched.get(rt.mint, {})
                why = "liquidity pulled" if "liquidity pulled" in rt.kinds else f"lost {abs(rt.pct):.0f}%"
                self.remember(rt.mint, rt.symbol, why, now, info.get("links"), info.get("deployer"))
            self.watched.pop(rt.mint, None)

    def _update_rules(self, now: datetime, trips: list[RoundTrip]) -> None:
        valid = {r.id: r for r in self.candidates}
        for r in self.rules:
            if r.status != "active":
                continue
            if why := self._retire_reason(r):
                r.status, r.retired_why = "retired", why
                log.warning("Lesson retired: %s (%s)", r.describe(), why)
            elif (_parse(r.expires_at) or now) <= now:
                count, helpful = self._renewal_evidence(r, trips)
                if count < self.cfg.min_matched_test:
                    r.status = "observing"
                    r.retired_why = f"expired with {count} fresh measured outcomes; tracking hypothetical matches only"
                elif helpful and r.id in valid:
                    fresh = valid[r.id]  # same feature, direction, threshold and lane (the id)
                    fresh.action = r.action  # frozen while on: renewal refreshes the numbers, not what the rule does
                    fresh.status, fresh.activated_at = "active", r.activated_at
                    fresh.evaluated_at = _iso(now)
                    fresh.expires_at = _iso(now + timedelta(days=self.cfg.expiry_days))
                    self.rules[self.rules.index(r)] = fresh
                else:
                    r.status, r.retired_why = "retired", "expired and no longer holds up on the newer trades"
        if not self.cfg.auto_apply:
            return
        active = [r for r in self.rules if r.status == "active"]
        inactive = {r.id for r in self.rules if r.status != "active"}
        for c in self.candidates:
            if len(active) >= self.cfg.max_active:
                break
            # Nothing an active rule already does: same rule, or one it fully covers (range and action).
            if c.id in inactive or any(a.id == c.id or a.covers(c) for a in active):
                continue
            c.status, c.activated_at = "active", _iso(now)
            c.evaluated_at = _iso(now)
            c.expires_at = _iso(now + timedelta(days=self.cfg.expiry_days))
            self.rules.append(c)
            active.append(c)
            log.warning("Lesson learned, rule on: %s -> %s (%s)", c.describe(),
                        "skip" if c.action == "skip" else "half size", c.stats_text())

    def _renewal_evidence(self, rule: Rule, trips: list[RoundTrip]) -> tuple[int, bool]:
        # Older state did not record the last renewal. Start a fresh observation period conservatively.
        cutoff = _parse(rule.evaluated_at)
        if cutoff is None:
            return 0, False
        kind = "skip" if rule.action == "skip" else "buy"
        fresh = [d for d in self._decided(kind, [rule]) if _parse(d["at"]) >= cutoff]
        if kind == "skip":
            returns = [d["ret_1h"] for d in fresh if d.get("observed_at") and d.get("ret_1h") is not None]
            return len(returns), bool(returns and _mean(returns) < 0)
        count, saved, _ = self._halving(fresh, trips)
        return count, saved > 0

    def _retire_reason(self, rule: Rule) -> str | None:
        """A skip rule whose skipped coins did fine in the hour after it skipped them is retired."""
        if rule.action != "skip":
            return None
        rets = [d["ret_1h"] for d in self._decided("skip", [rule]) if d.get("ret_1h") is not None]
        if len(rets) >= self.cfg.retire_min_skipped and _mean(rets) >= self.cfg.retire_avg_ret_1h:
            return f"the {len(rets)} coins it skipped averaged {_mean(rets):+.1f}% in the hour after it skipped them"
        return None

    # the report
    def report(self, now: datetime) -> list[str]:
        trips = self.trips()
        s = summarize(trips, self.cfg.rug_loss_pct)
        out = ["What went wrong (closed losing trades):"] + s.lines()
        for rt, label in s.recent[:5]:
            out.append(f"  - {rt.symbol}: {label}, {rt.pct:+.0f}% (${rt.pnl:+.2f}), {rt.opened:%Y-%m-%d %H:%M}")
        out.append("")
        actors = [a for a in self.actors.values() if a.kind != "mint"]
        out.append(f"Remembered bad actors: {len(actors)} (plus {len(self.actors) - len(actors)} rugged coin(s))")
        for a in sorted(actors, key=lambda a: a.at, reverse=True)[:10]:
            out.append(f"  - {a.label()}: behind {a.symbol} ({a.reason}), {a.at[:10]}")
        out.append("")
        active = [r for r in self.rules if r.status == "active"]
        out.append(f"Learned rules: {len(active)} on" + ("" if self.cfg.auto_apply else " (auto_apply is off: shown only)"))
        for r in active:
            out.append(f"  ON  {'skip' if r.action == 'skip' else 'half size'}: {r.describe()} until "
                       f"{(r.expires_at or '')[:10]}; {r.stats_text()}")
            out.append(f"      since switched on: {self._since_on(r, trips)}")
        if active:
            out.append(f"  Since switched on, all together: {self._since_on_all(active, trips)}")
        for r in [r for r in self.rules if r.status == "observing"]:
            observed = [d["ret_1h"] for d in self._decided("shadow", [r]) if d.get("ret_1h") is not None]
            out.append(f"  OBSERVING {r.describe()}: {len(observed)} hypothetical matches measured"
                       + (f", average one-hour return {_mean(observed):+.1f}%" if observed else ""))
        for r in [r for r in self.rules if r.status == "retired"][-5:]:
            out.append(f"  OFF {r.describe()}: {r.retired_why}")
        waiting = [c for c in self.candidates if c.id not in {r.id for r in self.rules}]
        for c in waiting[:3]:
            out.append(f"  passed, not on (max {self.cfg.max_active} on): {c.describe()}; {c.stats_text()}")
        out.append(f"  {self.note or 'not learned yet'}")
        out.append("Each rule is chosen on the oldest trades and must pass once on the next ones (validation), which "
                   "screens rules and flatters the ones it keeps. The final period and, best of all, the 'since "
                   "switched on' numbers (a frozen rule on trades made after it switched on) measure what it really "
                   "does. Each rule expires unless it keeps holding up. Lessons only skip or shrink buys.")
        return out

    # -- scoring frozen rules on what they actually did after they switched on -------------------------------------
    def _decided(self, kind: str, rules: list[Rule]) -> list[dict[str, Any]]:
        """Recorded decisions of this kind that applied any of these rules, after that rule switched on."""
        since = {r.id: _parse(r.activated_at) for r in rules}
        out = []
        for d in self.decisions:
            at = _parse(d.get("at"))
            if d.get("kind") != kind or at is None:
                continue
            if any(rid in since and since[rid] is not None and at >= since[rid] for rid in d.get("rules", [])):
                out.append(d)
        return out

    @staticmethod
    def _trip_for(d: dict[str, Any], trips: list[RoundTrip]) -> RoundTrip | None:
        at = _parse(d.get("at"))
        for t in trips:
            if t.mint == d.get("mint") and t.opened == at:
                return t
        return None

    def _halving(self, decisions: list[dict[str, Any]], trips: list[RoundTrip]) -> tuple[int, float, list[float]]:
        """(closed trades, dollars halving saved (negative: cost), their % results) from recorded halved buys: the
        full-size result is the actual one scaled by full_usd / actual_usd."""
        n, saved, pcts = 0, 0.0, []
        for d in decisions:
            t = self._trip_for(d, trips)
            full, actual = _f(d.get("full_usd")), _f(d.get("actual_usd"))
            if t is None or t.closed is None or not full or not actual or full <= actual:
                continue
            n, pcts = n + 1, pcts + [t.pct]
            saved += t.pnl * (1 - full / actual)  # a $20 loss at half size: full size would have lost $40, saved $20
        return n, saved, pcts

    def _bought_since(self, since: datetime) -> list[float]:
        return [d["ret_1h"] for d in self.decisions if d.get("kind") == "buy" and d.get("ret_1h") is not None
                and (_parse(d.get("at")) or since) >= since]

    def _since_on(self, rule: Rule, trips: list[RoundTrip]) -> str:
        """A frozen rule scored on what it actually did after it switched on, which no learning used."""
        since = _parse(rule.activated_at)
        if since is None:
            return "not measured"
        if rule.action == "half":
            n, saved, pcts = self._halving(self._decided("buy", [rule]), trips)
            if not n:
                return "no halved trade closed yet"
            return (f"{n} trades bought at half size averaged {_mean(pcts):+.1f}%; halving "
                    f"{'saved' if saved >= 0 else 'cost'} ${abs(saved):,.2f}" + (" (too few to say much)" if n < 5 else ""))
        skips = self._decided("skip", [rule])
        rets = [d["ret_1h"] for d in skips if d.get("ret_1h") is not None]
        missed = sum(1 for d in skips if d.get("missed_1h"))
        if not rets:
            return ("no skipped coin measured yet (each is priced an hour after the skip)"
                    + (f"; {missed} missed the one-hour quote window" if missed else ""))
        bought = self._bought_since(since)
        return (f"{len(rets)} skipped coins averaged {_mean(rets):+.1f}% in the hour after the skip vs "
                f"{_mean(bought):+.1f}% for the {len(bought)} coins bought meanwhile (an hour after each buy)"
                + (f"; {missed} missed the one-hour quote window" if missed else "")
                + (" (too few to say much)" if len(rets) < 10 else ""))

    def _since_on_all(self, rules: list[Rule], trips: list[RoundTrip]) -> str:
        """The active rules' combined effect, from what they actually did, each trade or coin counted once."""
        starts = [t for t in (_parse(r.activated_at) for r in rules) if t is not None]
        if not starts:
            return "not measured"
        parts = []
        halves = [r for r in rules if r.action == "half"]
        if halves:
            n, saved, _ = self._halving(self._decided("buy", halves), trips)  # one record per buy: counted once
            parts.append(f"half-size rules: {n} closed trades, halving {'saved' if saved >= 0 else 'cost'} ${abs(saved):,.2f}"
                         if n else "half-size rules: no halved trade closed yet")
        skips = [r for r in rules if r.action == "skip"]
        if skips:
            seen: dict[str, float] = {}
            for d in self._decided("skip", skips):
                if d.get("ret_1h") is not None:
                    seen.setdefault(d["mint"], d["ret_1h"])  # a coin two rules skipped counts once
            bought = self._bought_since(min(starts))
            parts.append(f"skip rules: {len(seen)} coins skipped, {_mean(list(seen.values())):+.1f}% the hour after vs "
                         f"{_mean(bought):+.1f}% for coins bought" if seen else "skip rules: nothing measured yet")
        return "; ".join(parts)

    def _weekly(self, now: datetime) -> None:
        if not self.cfg.weekly_post or self.poster is None:
            return
        if now.weekday() != self.cfg.weekly_post_weekday or now.hour != self.cfg.weekly_post_hour_utc:
            return
        week = now.strftime("%G-W%V")
        if self.last_post == week:
            return
        lines = self.report(now)
        text = "\n".join(lines)
        embed = {"title": "What I learned this week", "description": text[:4000], "color": 0x5865F2,
                 "footer": {"text": "Lessons only skip or shrink buys; they never loosen a safety check."}}
        try:
            if self.poster(embed):
                self.last_post = week
                self.save()
        except Exception as exc:
            log.warning("Weekly lessons post failed: %s", exc)
