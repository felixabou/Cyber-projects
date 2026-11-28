"""Discord caller: every automatic buy is posted as a call with a full report, then followed up.

- A call: the coin, its numbers, the checks it passed (or an UNCHECKED warning), why it was picked, a
  description when one is found, and the paper buy that was made at the same moment.
- Follow-ups at caller.follow_up_minutes after each call: the move since the call and the best seen so far.
- A daily recap of the last 24 hours of calls.

Posts go to a Discord webhook whose URL comes from an environment variable. Failures are logged and never stop
the agent; error messages never include the webhook URL.
"""

from __future__ import annotations

import json
import logging
import statistics
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

import httpx

from .config import CallerConfig
from .facts import GMGN_CHAIN, FactGatherer, TokenFacts, bubblemaps_url, judge
from .models import SafetyReport, TokenSnapshot, is_unchecked

log = logging.getLogger(__name__)

GREEN, ORANGE, BLUE, GREY = 0x2ECC71, 0xE67E22, 0x3498DB, 0x95A5A6
MAX_TRIES = 5  # a call Discord keeps refusing is dropped after this many posts (the log says why)
RETRIES_PER_TICK = 2  # failed calls re-posted per tick at most, so a Discord outage can't hold up the trading loop
RETRY_TIMEOUT_S = 5.0  # a re-post waits this long for Discord at most
RETRY_BASE_S, RETRY_MAX_S = 30.0, 600.0  # wait before the next attempt: 30s, 60s, 120s... up to 10 minutes,
# or longer when Discord says so (its retry_after on a 429)
DESCRIPTION_KEYS = ("description", "intro", "introduction", "summary", "narrative", "desc")
DEX_PROFILE_FEEDS = ("/token-profiles/latest/v1", "/token-boosts/latest/v1", "/token-boosts/top/v1")
LANE_LABEL = {"launch": "LAUNCH", "sniper": "SNIPE", "lowcap": "LOW-CAP", "momentum": "MOMENTUM",
              "narrative": "NARRATIVE", "copy": "COPY", "longterm": "LONG-TERM", "unchecked": "UNCHECKED"}


def _usd(v: float | None) -> str:
    if v is None:
        return "?"
    for unit, size in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if abs(v) >= size:
            return f"${v / size:.2f}{unit}"
    return f"${v:,.0f}"


def _pct(v: float | None) -> str:
    return "?" if v is None else f"{v:+.1f}%"


def _cut(text: str, n: int) -> str:
    return text if len(text) <= n else text[: n - 1] + "…"


def describe_from_gmgn(info: Any) -> str | None:
    """A description from a GMGN token-info answer, wherever it keeps one (top level or one level down)."""
    if not isinstance(info, dict):
        return None
    for d in (info, *(v for v in info.values() if isinstance(v, dict))):
        for k in DESCRIPTION_KEYS:
            v = d.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
    return None


class Describer:
    """Token descriptions: GMGN token info first (when a client is given), then DexScreener's profile and boost
    feeds, which carry the description projects write for their DexScreener page."""

    def __init__(self, gmgn: Any = None, http: httpx.Client | None = None, refresh_s: float = 120.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.gmgn = gmgn
        self.http = http or httpx.Client(timeout=10.0, headers={"Accept": "application/json"})
        self.refresh_s, self.clock = refresh_s, clock
        self._dex: dict[tuple[str, str], str] = {}
        self._next = 0.0

    def _refresh_dex(self) -> None:
        if self.clock() < self._next:
            return
        self._next = self.clock() + self.refresh_s
        for path in DEX_PROFILE_FEEDS:
            try:
                resp = self.http.get(f"https://api.dexscreener.com{path}")
                resp.raise_for_status()
                rows = resp.json()
            except (httpx.HTTPError, ValueError) as exc:
                log.debug("DexScreener %s unavailable: %s", path, exc)
                continue
            for r in rows if isinstance(rows, list) else []:
                desc = r.get("description") if isinstance(r, dict) else None
                if isinstance(desc, str) and desc.strip() and r.get("tokenAddress"):
                    self._dex[(str(r.get("chainId")), str(r["tokenAddress"]).lower())] = desc.strip()
        if len(self._dex) > 5000:
            self._dex = dict(list(self._dex.items())[-2000:])

    def describe(self, snap: TokenSnapshot) -> tuple[str | None, str]:
        """(description, where it came from)."""
        chain = GMGN_CHAIN.get(snap.chain)
        if self.gmgn is not None and chain:
            try:
                if text := describe_from_gmgn(self.gmgn.info(snap.mint, chain=chain)):
                    return text, "GMGN"
            except Exception as exc:  # a description is extra; never let it stop a call
                log.debug("GMGN info for %s failed: %s", snap.symbol, exc)
        self._refresh_dex()
        text = self._dex.get((snap.chain, snap.mint.lower()))
        return (text, "DexScreener") if text else (None, "")


def clean(obj: Any) -> Any:
    """An embed without empty values: Discord refuses null or blank fields, so they are left out."""
    if isinstance(obj, dict):
        out = {k: clean(v) for k, v in obj.items() if v is not None and v != ""}
        return {k: v for k, v in out.items() if v not in ({}, [])}
    if isinstance(obj, list):
        return [clean(v) for v in obj if v is not None]
    return obj


class DiscordWebhook:
    def __init__(self, url: str, username: str = "Memecoin Caller", http: httpx.Client | None = None,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.url, self.username, self.sleep = url, username, sleep
        self.http = http or httpx.Client(timeout=10.0)
        self.last_error = ""
        self.retry_after: float | None = None  # seconds Discord asked us to wait (429), from the last post

    def post(self, content: str = "", embeds: list[dict] | None = None, wait_on_limit: bool = True,
             timeout: float | None = None) -> bool:
        """Post a message. wait_on_limit: on a 429, sleep Discord's retry_after (up to 5s) and try once more;
        without it, give up at once and leave the wait in retry_after for the caller to schedule."""
        payload = {"username": self.username, "embeds": [clean(e) for e in (embeds or [])[:10]],
                   "allowed_mentions": {"parse": []}}
        if content:
            payload["content"] = content[:2000]
        self.last_error, self.retry_after = "", None
        for attempt in range(2):
            try:
                resp = self.http.post(self.url, json=payload, **({"timeout": timeout} if timeout else {}))
            except httpx.HTTPError as exc:
                log.warning("Discord post failed (%s)", type(exc).__name__)
                return False
            if resp.status_code == 429:
                try:
                    wait = float(resp.json().get("retry_after", 1.0))
                except (ValueError, AttributeError):
                    wait = 1.0
                self.retry_after = wait
                if attempt == 0 and wait_on_limit:
                    self.sleep(min(max(wait, 0.5), 5.0))
                    continue
                self.last_error = f"rate limited (retry after {wait:g}s)"
                log.warning("Discord post rate limited: retry after %gs", wait)
                return False
            if resp.status_code >= 400:
                # Discord's reply names the field it refused; it never contains the webhook URL.
                self.last_error = f"HTTP {resp.status_code}: {resp.text[:300]}"
                log.warning("Discord post rejected: %s", self.last_error)
                return False
            return True
        self.last_error = "rate limited twice"
        return False


@dataclass
class Call:
    mint: str
    symbol: str
    chain: str
    called_at: str
    entry_price: float
    mcap0: float
    lane: str
    unchecked: bool = False
    done: list[float] = field(default_factory=list)
    moves: dict[str, float] = field(default_factory=dict)  # minutes after the call -> % move
    peak_pct: float = 0.0


class Caller:
    def __init__(self, cfg: CallerConfig, webhook: DiscordWebhook, describer: Describer | None = None,
                 state_path: str | Path | None = None, facts: FactGatherer | None = None) -> None:
        self.cfg, self.webhook, self.describer, self.facts = cfg, webhook, describer, facts
        self.telemetry: Any = None  # telemetry.Telemetry, for the recap's "blocked by regime / history" counts
        self.state_path = Path(state_path or cfg.state_file)
        self.calls: list[Call] = []
        # Calls Discord didn't take yet: {"embed", "tries", "symbol", "next_at"} (next_at: epoch seconds of the next
        # attempt). A few are re-posted each tick, each once its wait is over; saved after every attempt.
        self.unsent: list[dict] = []
        self.last_recap: str | None = None
        self._load()

    # -- state ------------------------------------------------------------------------------------
    def _load(self) -> None:
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            self.calls = [Call(**c) for c in data.get("calls", [])]
            self.unsent = [u for u in data.get("unsent", []) if isinstance(u, dict) and u.get("embed")]
            self.last_recap = data.get("last_recap")
        except (OSError, ValueError, TypeError):
            self.calls = []

    def _save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(json.dumps({"calls": [asdict(c) for c in self.calls], "unsent": self.unsent,
                                               "last_recap": self.last_recap}, indent=1), encoding="utf-8")

    # -- the call ---------------------------------------------------------------------------------
    def report(self, snap: TokenSnapshot, now: datetime, lane: str, why: str, size_usd: float, price: float,
               safety: SafetyReport | None, unchecked: bool, description: str | None, source: str,
               facts: TokenFacts | None = None, score: float | None = None) -> dict:
        f = facts or TokenFacts()
        age = snap.age_minutes(now)
        age_text = "?" if age is None else (f"{age:.0f}m" if age < 120 else f"{age / 60:.1f}h")
        ratio = snap.buy_sell_ratio_h1
        links = [f"[DexScreener]({snap.url})"] if snap.url else []
        if gmgn := GMGN_CHAIN.get(snap.chain):
            links.append(f"[GMGN](https://gmgn.ai/{gmgn}/token/{snap.mint})")
        bubble = bubblemaps_url(snap.chain, snap.mint)
        links.append(f"[Bubblemaps]({bubble})" if bubble else f"Bubblemaps: not available on {snap.chain}")
        if f.larp:
            links.append(f"[LarpCheck]({f.larp['url']})")
        links.append(f"[MEME OS X-Ray](https://memeos.world/xray/{snap.mint})")
        links += [f"[link]({u})" for u in snap.links[:4]]

        if unchecked:
            checks = (f"**UNCHECKED.** No honeypot or tax check exists for {snap.chain}. This coin may be impossible "
                      f"to sell. Paper buy capped at ${size_usd:.0f}.")
        elif safety is not None:
            checks = f"Passed every safety check the agent runs on {snap.chain}"
            if safety.score is not None:
                checks += f" (score {safety.score:.2f})"
        elif lane == "test":
            checks = "TEST call: no trade was made, so no buy checks ran"
        else:
            checks = "Passed the lane's checks"

        body = []
        if unchecked:
            body.append(f"**WARNING: UNCHECKED CHAIN ({snap.chain.upper()}).** No safety check was run.")
        body.append(_cut(description, 1000) if description else "_No description found._")
        if description and source:
            body.append(f"_Description: {source}_")

        risk = [x for x in (
            f"Holders {f.holders:,.0f}" if f.holders is not None else None,
            f"Top 10 {f.top10_pct:.0f}%" if f.top10_pct is not None else None,
            f"Dev {f.dev_pct:.1f}%" if f.dev_pct is not None else None,
            f"Bundlers {f.bundlers_pct:.0f}%" if f.bundlers_pct is not None else None,
            f"Snipers {f.snipers:.0f}" if f.snipers is not None else None,
            f"Insiders {f.insiders_pct:.0f}%" if f.insiders_pct is not None else None,
            f"Fresh wallets {f.fresh_pct:.0f}%" if f.fresh_pct is not None else None,
            f"LP locked {f.lp_locked_pct:.0f}%" if f.lp_locked_pct is not None else None,
            f"Organic {f.organic_score:.0f}/100" if f.organic_score is not None else None,
            f"Creator's past launches {f.creator_launches:.0f}" if f.creator_launches is not None else None,
        ) if x]
        momentum = None
        if f.m15_pct is not None:
            momentum = f"15m {_pct(f.m15_pct)} · vol {_usd(f.vol15)}"
            if f.vol15_prev:
                momentum += f" ({f.vol15 / f.vol15_prev:.1f}x prev 15m)"
        kol = None
        if f.kols is not None:
            names = ", ".join(f"{n} {m:.0f}m ago" for n, m in f.kols.names[:4])
            kol = f"{f.kols.bought} bought · {f.kols.sold} already sold" + (f" ({names})" if names else "")
        elif f.kol_holders is not None:
            kol = f"{f.kol_holders:.0f} known traders holding" + (
                f", {f.smart_holders:.0f} smart-money wallets" if f.smart_holders is not None else "")
        larp = None
        if f.larp:
            sc = f" {f.larp['score']:g}/100" if f.larp.get("score") is not None else ""
            stamp = f", coin {f.larp['coin_stamp']}" if f.larp.get("coin_stamp") else ""
            larp = f"[{f.larp['verdict']}{sc}{stamp}]({f.larp['url']})" + (f": {f.larp['summary']}" if f.larp.get("summary") else "")
        memeos = []
        if f.xray is not None:
            x = f.xray
            sc = f" {x.score:g}/100" if x.score is not None else ""
            memeos.append(f"[X-Ray {x.verdict}{sc}]({x.url})")
            if x.flags:
                memeos.append("flags: " + ", ".join(fl.replace("_", " ") for fl in x.flags[:6]))
            auth = [f"{k} {v}" for k, v in (("mint", x.mint_authority), ("freeze", x.freeze_authority)) if v]
            if auth:
                memeos.append(", ".join(auth))
        if f.bundle is not None and f.bundle.linked_supply_pct is not None:
            b = f.bundle
            memeos.append(f"linked wallets hold {b.linked_supply_pct:.0f}% ({b.clusters} funder cluster"
                          f"{'s' if b.clusters != 1 else ''}" + (f", biggest {b.biggest_wallets} wallets" if b.biggest_wallets else "") + ")")
        hey = None
        if f.hey:
            h = f.hey
            parts = [f"[{h['status']}]({h['url']})"]
            if h["measured"] and h["ships_30d"] is not None:
                if h["meaningful_30d"] is None:  # not reported: say what is known, never a made-up zero
                    parts.append(f"{h['ships_30d']:.0f} ships in 30d")
                else:
                    parts.append(f"{h['meaningful_30d']:.0f} meaningful of {h['ships_30d']:.0f} ships in 30d")
            if h["commits_30d"] is not None:
                parts.append(f"{h['commits_30d']:.0f} commits in 30d")
            if h["last_ship"]:
                parts.append(f"last ship {h['last_ship']}")
            if not h["measured"]:
                parts.append("building not measured (no repo or feed linked)")
            parts.append("verified builder" if h["verified_builder"] else "builder not verified")
            parts.append("project names this token" if h["token_verified"] else "project hasn't tied this token to itself")
            hey = " · ".join(parts)
        best, worst = judge(snap, f, age, unchecked)

        fields = [
            {"name": "Contract", "value": f"`{snap.mint}`", "inline": False},
            {"name": "Chain / DEX", "value": f"{snap.chain} / {snap.dex_id or '?'} ({snap.quote_symbol} pair)", "inline": True},
            {"name": "Market cap", "value": _usd(snap.market_cap_usd), "inline": True},
            {"name": "Liquidity", "value": _usd(snap.liquidity_usd), "inline": True},
            {"name": "Age", "value": age_text, "inline": True},
            {"name": "Volume 5m / 1h", "value": f"{_usd(snap.volume_m5)} / {_usd(snap.volume_h1)}", "inline": True},
            {"name": "Txns 1h", "value": f"{snap.buys_h1} buys / {snap.sells_h1} sells ({ratio:.2f}x)", "inline": True},
            {"name": "Price change", "value": f"5m {_pct(snap.price_change_m5)} | 1h {_pct(snap.price_change_h1)} | "
                                              f"6h {_pct(snap.price_change_h6)}", "inline": False},
            *([{"name": "Momentum", "value": momentum, "inline": False}] if momentum else []),
            *([{"name": "Holders & risk", "value": _cut(" · ".join(risk), 1024), "inline": False}] if risk else []),
            *([{"name": "Known traders (KOLs)", "value": _cut(kol, 1024), "inline": False}] if kol else []),
            {"name": "Safety", "value": _cut(checks, 1024), "inline": False},
            *([{"name": "LarpCheck", "value": _cut(larp, 1024), "inline": False}] if larp else []),
            *([{"name": "MEME OS", "value": _cut(" · ".join(memeos), 1024), "inline": False}] if memeos else []),
            *([{"name": "Building (HEY Research)", "value": _cut(hey, 1024), "inline": False}] if hey else []),
            {"name": "Best", "value": _cut("\n".join(f"• {b}" for b in best) or "• nothing stands out", 1024), "inline": True},
            {"name": "Worst", "value": _cut("\n".join(f"• {w}" for w in worst) or "• nothing major found", 1024), "inline": True},
            {"name": "Why it was called", "value": _cut(why or f"{lane} lane", 1024), "inline": False},
            {"name": "Paper buy", "value": "none (test call)" if lane == "test" else f"${size_usd:.2f} at ${price:.10g}",
             "inline": True},
        ]
        if links:
            fields.append({"name": "Links", "value": _cut(" | ".join(links), 1024), "inline": False})
        tags = [LANE_LABEL.get(lane, lane.upper())]
        if not unchecked and ((age is not None and age < 30) or snap.liquidity_usd < 15_000):
            tags.append("VOLATILE")
        head = "UNCHECKED CALL" if unchecked else "CALL"
        title = " · ".join([head, *(t for t in tags if t != "UNCHECKED"), f"${snap.symbol}"])
        if score is not None:
            title += f" · {max(0, min(10, round(score * 10)))}/10"
        if snap.name:
            body.insert(0, f"**{snap.name}** · {age_text} old")
        embed = {"title": _cut(title, 256), "url": snap.url or None, "description": _cut("\n\n".join(body), 2000),
                 "color": ORANGE if unchecked else GREEN, "fields": fields,
                 "footer": {"text": "Paper trade. Not financial advice."}, "timestamp": now.isoformat()}
        # Discord refuses an embed over 6,000 characters in all: the description gives way first.
        size = len(embed["title"]) + len(embed["footer"]["text"]) + sum(len(x["name"]) + len(x["value"]) for x in fields)
        if size + len(embed["description"]) > 5900:
            embed["description"] = _cut(embed["description"], max(100, 5900 - size))
        return embed

    def call(self, snap: TokenSnapshot, now: datetime, lane: str, why: str, size_usd: float, price: float,
             safety: SafetyReport | None = None, unchecked: bool = False, score: float | None = None) -> bool:
        if any(c.mint == snap.mint and c.chain == snap.chain for c in self.calls):
            return False  # already called and still being followed
        unchecked = unchecked or lane == "unchecked" or is_unchecked(snap)  # never shown as safety-approved
        try:  # descriptions and facts are extras: a failure there must never cost the call itself
            description, source = (None, "")
            if self.cfg.describe and self.describer is not None:
                description, source = self.describer.describe(snap)
            facts = self.facts.gather(snap) if self.facts is not None else None
            embed = self.report(snap, now, lane, why, size_usd, price, safety, unchecked, description, source,
                                facts, score)
        except Exception as exc:
            log.warning("Full call report for %s failed (%s: %s); posting a basic call", snap.symbol,
                        type(exc).__name__, exc)
            embed = self.report(snap, now, lane, why, size_usd, price, safety, unchecked, None, "", None, score)
        self.calls.append(Call(snap.mint, snap.symbol, snap.chain, now.isoformat(), price, snap.market_cap_usd,
                               lane, unchecked))
        ok = self.webhook.post(embeds=[embed])
        if ok:
            log.info("Called %s (%s) on Discord", snap.symbol, snap.chain)
        else:
            self.unsent.append({"embed": embed, "tries": 1, "symbol": snap.symbol,
                                "next_at": now.timestamp() + self._wait(1)})
            log.warning("Discord call for %s not sent (%s); retrying on the next ticks", snap.symbol,
                        getattr(self.webhook, "last_error", "") or "no reply")
        self._save()
        return ok

    def _wait(self, tries: int) -> float:
        """Seconds before the next attempt: doubling from RETRY_BASE_S, or Discord's retry_after if longer."""
        backoff = min(RETRY_BASE_S * 2 ** (tries - 1), RETRY_MAX_S)
        asked = getattr(self.webhook, "retry_after", None)
        return max(backoff, float(asked)) if isinstance(asked, (int, float)) else backoff

    def _retry_unsent(self, now: datetime) -> None:
        """Re-post at most RETRIES_PER_TICK waiting calls whose wait is over; save after every attempt, so a
        restart never loses a try and a call is never posted more than MAX_TRIES times."""
        t = now.timestamp()
        due = [u for u in self.unsent if float(u.get("next_at") or 0) <= t][:RETRIES_PER_TICK]
        for u in due:
            ok = self.webhook.post(embeds=[u["embed"]], wait_on_limit=False, timeout=RETRY_TIMEOUT_S)
            if ok:
                log.info("Called %s on Discord (retry %d)", u.get("symbol", "?"), u["tries"])
                self.unsent.remove(u)
            else:
                u["tries"] = int(u.get("tries", 1)) + 1
                if u["tries"] >= MAX_TRIES:
                    log.error("Discord call for %s dropped after %d tries: %s", u.get("symbol", "?"), u["tries"],
                              getattr(self.webhook, "last_error", "") or "no reply")
                    self.unsent.remove(u)
                else:
                    u["next_at"] = t + self._wait(u["tries"])
            self._save()

    # -- follow-ups and recap ---------------------------------------------------------------------
    def tick(self, now: datetime, fetch: Callable[[list[str]], dict[str, TokenSnapshot]]) -> None:
        self._retry_unsent(now)
        due: list[tuple[Call, float]] = []
        for c in self.calls:
            age = (now - datetime.fromisoformat(c.called_at)).total_seconds() / 60
            for m in map(float, self.cfg.follow_up_minutes):
                if age >= m and m not in c.done:
                    due.append((c, m))
        if due:
            snaps = fetch(list(dict.fromkeys(c.mint for c, _ in due)))
            embeds = []
            for c, m in due:
                c.done.append(m)
                s = snaps.get(c.mint)
                if s is None or s.price_usd <= 0 or c.entry_price <= 0:
                    embeds.append({"title": f"{c.symbol}: {self._label(m)} follow-up", "color": GREY,
                                   "description": "No price found (pool gone or delisted)."})
                    continue
                pct = (s.price_usd / c.entry_price - 1) * 100
                c.moves[str(m)] = round(pct, 2)
                c.peak_pct = max(c.peak_pct, pct)
                embeds.append({
                    "title": f"{c.symbol}: {_pct(pct)} {self._label(m)} after the call", "url": s.url or None,
                    "color": GREEN if pct >= 0 else ORANGE,
                    "description": f"Market cap {_usd(c.mcap0)} -> {_usd(s.market_cap_usd)} | liquidity "
                                   f"{_usd(s.liquidity_usd)} | best of the checks so far {_pct(c.peak_pct)}"
                                   + (" | UNCHECKED chain" if c.unchecked else "")})
            for i in range(0, len(embeds), 10):
                self.webhook.post(embeds=embeds[i : i + 10])
            self._save()
        self._recap(now)
        self._prune(now)

    @staticmethod
    def _label(minutes: float) -> str:
        return f"{minutes:g}m" if minutes < 60 else f"{minutes / 60:g}h"

    def _recap(self, now: datetime) -> None:
        h = self.cfg.recap_hour_utc
        today = now.date().isoformat()
        if h is None or now.hour != h or self.last_recap == today:
            return
        self.last_recap = today
        since = now - timedelta(hours=24)
        day = [c for c in self.calls if datetime.fromisoformat(c.called_at) >= since]
        if not day:
            self.webhook.post(embeds=[{"title": "Daily recap: no calls in the last 24h", "color": BLUE,
                                       "description": "\n".join(self._blocked_lines()) or None}])
            self._save()
            return
        key = str(60.0) if any("60.0" in c.moves for c in day) else None
        hour = [c.moves[key] for c in day if key and key in c.moves]
        best = max(day, key=lambda c: c.peak_pct)
        lines = [f"Calls: **{len(day)}** ({sum(c.unchecked for c in day)} unchecked)",
                 f"Up 50%+ at a check: **{sum(c.peak_pct >= 50 for c in day)}** | doubled: "
                 f"**{sum(c.peak_pct >= 100 for c in day)}**"]
        if hour:
            lines.append(f"1h after the call: median {_pct(statistics.median(hour))}, "
                         f"{sum(x > 0 for x in hour)} of {len(hour)} up")
        lines.append(f"Best: {best.symbol} ({best.chain}) {_pct(best.peak_pct)}")
        lines += self._blocked_lines()
        self.webhook.post(embeds=[{"title": "Daily recap: last 24h of calls", "color": BLUE,
                                   "description": "\n".join(lines), "timestamp": now.isoformat()}])
        self._save()

    def _blocked_lines(self) -> list[str]:
        if self.telemetry is None:
            return []
        try:
            regime, history = self.telemetry.count("regime", 24), self.telemetry.count("history", 24)
        except OSError:
            return []
        return [f"Blocked in the last 24h: market regime **{regime}** · track record **{history}**"]

    def notice(self, text: str, warn: bool = False) -> bool:
        """A one-line status post (e.g. the market regime pausing or resuming entries)."""
        return self.webhook.post(embeds=[{"description": text[:2000], "color": ORANGE if warn else BLUE}])

    def _prune(self, now: datetime) -> None:
        keep_for = timedelta(minutes=max(self.cfg.follow_up_minutes, default=0)) + timedelta(hours=26)
        before = len(self.calls)
        self.calls = [c for c in self.calls if now - datetime.fromisoformat(c.called_at) <= keep_for]
        if len(self.calls) != before:
            self._save()

