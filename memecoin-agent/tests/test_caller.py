"""Discord caller, the unchecked-chain (Elysium) lane, and its discovery source."""

from __future__ import annotations

import json
from datetime import timedelta

import httpx
import pytest

from memecoin_agent.agent import Agent
from memecoin_agent.caller import Caller, Describer, DiscordWebhook, describe_from_gmgn
from memecoin_agent.config import CallerConfig, Config, UncheckedConfig
from memecoin_agent.data.unchecked import ChainSearchDiscovery
from memecoin_agent.execution.paper import PaperExecutor
from memecoin_agent.models import SafetyReport
from memecoin_agent.portfolio import Portfolio

from .conftest import NOW, make_snap
from .test_agent import Clock
from .test_multichain_lowcap import ChainGate, MultiDex, MultiMarket, bsc_snap

ELY = "0x" + "e1" * 20


class FakeWebhook:
    def __init__(self):
        self.posts = []

    def post(self, content="", embeds=None, **kw):
        self.posts.append(embeds or [])
        return True


class FakeDescriber:
    def __init__(self, text=None):
        self.text = text

    def describe(self, snap):
        return (self.text, "GMGN") if self.text else (None, "")


def ely_snap(mint=ELY, **kw):
    values = dict(mint=mint, chain="elysium", symbol="ELYCAT", name="Elysium Cat", quote_symbol="HYPE",
                  dex_id="uniswap", market_cap_usd=20_000, liquidity_usd=10_000, volume_h1=5_000,
                  buys_h1=80, sells_h1=40, price_change_h1=12.0, pair_created_at=NOW - timedelta(hours=2),
                  url="https://dexscreener.com/elysium/pair")
    values.update(kw)
    return make_snap(**values)


def make_caller(tmp_path, describer=None, **cfg):
    hook = FakeWebhook()
    return Caller(CallerConfig(enabled=True, **cfg), hook, describer or FakeDescriber(), tmp_path / "calls.json"), hook


# -- the report ---------------------------------------------------------------------------------------------

def test_checked_call_report_has_numbers_checks_and_description(tmp_path):
    caller, hook = make_caller(tmp_path, FakeDescriber("Elon posted about his China trip."))
    snap = make_snap()
    assert caller.call(snap, NOW, "lowcap", "low-cap lane", 25.0, 0.001, SafetyReport(True, 0.9, []))
    embed = hook.posts[0][0]
    assert embed["title"].startswith("CALL · LOW-CAP · $DOGE2") and embed["color"] == 0x2ECC71
    assert "Elon posted" in embed["description"]
    fields = {f["name"]: f["value"] for f in embed["fields"]}
    assert snap.mint in fields["Contract"]
    assert fields["Market cap"] == "$600.00K" and fields["Liquidity"] == "$80.00K"
    assert "Passed every safety check" in fields["Safety"] and "0.90" in fields["Safety"]
    assert fields["Paper buy"].startswith("$25.00")
    assert "gmgn.ai/sol/token/" in fields["Links"]


def test_unchecked_call_is_marked_with_a_warning(tmp_path):
    caller, hook = make_caller(tmp_path)
    caller.call(ely_snap(), NOW, "unchecked", "", 10.0, 0.001, None, unchecked=True)
    embed = hook.posts[0][0]
    assert embed["title"].startswith("UNCHECKED CALL") and embed["color"] == 0xE67E22
    assert "WARNING: UNCHECKED CHAIN (ELYSIUM)" in embed["description"]
    safety = next(f["value"] for f in embed["fields"] if f["name"] == "Safety")
    assert "No honeypot or tax check exists for elysium" in safety and "$10" in safety
    assert "No description found" in embed["description"]


def test_same_coin_is_not_called_twice(tmp_path):
    caller, hook = make_caller(tmp_path)
    assert caller.call(make_snap(), NOW, "lowcap", "", 25, 0.001)
    assert not caller.call(make_snap(), NOW, "lowcap", "", 25, 0.001)
    assert len(hook.posts) == 1


# -- follow-ups and recap -----------------------------------------------------------------------------------

def test_follow_ups_post_once_each_and_survive_a_restart(tmp_path):
    caller, hook = make_caller(tmp_path, recap_hour_utc=None)
    caller.call(make_snap(), NOW, "lowcap", "", 25, 0.001)
    up = make_snap(price_usd=0.0015, market_cap_usd=900_000)
    fetch = lambda mints: {up.mint: up}

    caller.tick(NOW + timedelta(minutes=10), fetch)
    assert len(hook.posts) == 1
    caller.tick(NOW + timedelta(minutes=16), fetch)
    assert len(hook.posts) == 2 and "+50.0%" in hook.posts[1][0]["title"] and "15m" in hook.posts[1][0]["title"]
    caller.tick(NOW + timedelta(minutes=17), fetch)
    assert len(hook.posts) == 2

    again, hook2 = make_caller(tmp_path, recap_hour_utc=None)
    again.tick(NOW + timedelta(minutes=61), fetch)
    assert len(hook2.posts) == 1 and "1h" in hook2.posts[0][0]["title"]


def test_follow_up_with_no_price_says_so(tmp_path):
    caller, hook = make_caller(tmp_path, recap_hour_utc=None)
    caller.call(make_snap(), NOW, "lowcap", "", 25, 0.001)
    caller.tick(NOW + timedelta(minutes=16), lambda mints: {})
    assert "No price found" in hook.posts[1][0]["description"]


def test_daily_recap_runs_once_at_its_hour(tmp_path):
    caller, hook = make_caller(tmp_path, recap_hour_utc=13, follow_up_minutes=[60])
    caller.call(make_snap(), NOW, "lowcap", "", 25, 0.001)
    up = make_snap(price_usd=0.002)
    caller.tick(NOW.replace(hour=13, minute=5), lambda m: {up.mint: up})
    recap = [p for p in hook.posts if p and p[0]["title"].startswith("Daily recap")]
    assert len(recap) == 1 and "Calls: **1**" in recap[0][0]["description"] and "doubled: **1**" in recap[0][0]["description"]
    caller.tick(NOW.replace(hour=13, minute=30), lambda m: {up.mint: up})
    assert len([p for p in hook.posts if p and p[0]["title"].startswith("Daily recap")]) == 1


# -- webhook and descriptions -------------------------------------------------------------------------------

def test_webhook_retries_once_on_rate_limit_and_hides_the_url(caplog):
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(429, json={"retry_after": 0.1}) if len(seen) == 1 else httpx.Response(204)

    hook = DiscordWebhook("https://discord.com/api/webhooks/1/SECRET", http=httpx.Client(transport=httpx.MockTransport(handler)),
                          sleep=lambda s: None)
    assert hook.post(embeds=[{"title": "x"}])
    assert len(seen) == 2 and seen[0]["allowed_mentions"] == {"parse": []}

    def boom(request):
        raise httpx.ConnectError("cannot reach https://discord.com/api/webhooks/1/SECRET")

    bad = DiscordWebhook("https://discord.com/api/webhooks/1/SECRET", http=httpx.Client(transport=httpx.MockTransport(boom)))
    assert not bad.post(embeds=[{"title": "x"}])
    assert "SECRET" not in caplog.text


def test_description_from_gmgn_top_level_or_nested():
    assert describe_from_gmgn({"description": " hi "}) == "hi"
    assert describe_from_gmgn({"link": {"intro": "nested"}}) == "nested"
    assert describe_from_gmgn({"symbol": "X"}) is None
    assert describe_from_gmgn(None) is None


def test_describer_falls_back_to_dexscreener_profiles():
    def handler(request):
        if request.url.path == "/token-profiles/latest/v1":
            return httpx.Response(200, json=[{"chainId": "solana", "tokenAddress": "MINT1", "description": "From Dex"}])
        return httpx.Response(200, json=[])

    class NoDesc:
        def info(self, mint, chain):
            return {"symbol": "X"}

    d = Describer(NoDesc(), http=httpx.Client(transport=httpx.MockTransport(handler)))
    assert d.describe(make_snap()) == ("From Dex", "DexScreener")


# -- the unchecked (Elysium) lane ---------------------------------------------------------------------------

def make_agent(snaps, mode="paper"):
    cfg = Config()
    cfg.lowcap.confirm_seconds = 0
    cfg.execution.mode = mode
    cfg.agent.kill_switch_file = ""
    hook = FakeWebhook()
    caller = Caller(CallerConfig(enabled=True, recap_hour_utc=None), hook, FakeDescriber(), state_path=None)
    caller.state_path = caller.state_path.parent / f"calls_test_{id(caller)}.json"
    gate = ChainGate()
    agent = Agent(cfg, MultiMarket(snaps), safety=ChainGate(), executor=PaperExecutor(cfg.execution),
                  portfolio=Portfolio(cash_usd=1_000), clock=Clock(), persist=False,
                  multichain=MultiDex(snaps), chain_safety=gate, caller=caller)
    return agent, hook, gate, caller


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


def test_elysium_coin_is_paper_bought_for_10_and_called_unchecked(isolated):
    agent, hook, gate, _ = make_agent([ely_snap()])
    agent.scan_and_enter(NOW)
    pos = agent.pf.positions[ELY]
    assert pos.lane == "unchecked" and pos.chain == "elysium"
    assert pos.initial_cost_usd == pytest.approx(10.0)
    assert "UNCHECKED" in agent.pf.trades[-1].reason
    assert gate.calls == []  # no safety check is pretended for it
    assert hook.posts and hook.posts[0][0]["title"].startswith("UNCHECKED CALL")


def test_elysium_coin_is_never_bought_in_live_mode(isolated):
    agent, hook, _, _ = make_agent([ely_snap()], mode="live")
    agent.scan_and_enter(NOW)
    assert not agent.pf.positions and not hook.posts
    assert agent.last_scan[0]["outcome"] == "skipped: elysium has no safety check; paper only"


def test_elysium_lane_keeps_its_size_and_activity_limits(isolated):
    agent, hook, _, _ = make_agent([ely_snap(liquidity_usd=500), ely_snap("0x" + "e2" * 20, quote_symbol="PEPE")])
    agent.scan_and_enter(NOW)
    assert not agent.pf.positions
    reasons = {x["mint"]: "; ".join(x["reasons"]) for x in agent.last_scan}
    assert "liquidity" in reasons[ELY] and "quoted in PEPE" in reasons["0x" + "e2" * 20]


def test_checked_chains_still_run_their_safety_check_and_get_called(isolated):
    agent, hook, gate, _ = make_agent([bsc_snap()])
    agent.scan_and_enter(NOW)
    assert gate.calls and agent.pf.positions
    assert hook.posts[0][0]["title"].startswith("CALL · LOW-CAP")


def test_a_failed_discord_post_does_not_undo_the_buy(isolated):
    agent, hook, _, caller = make_agent([ely_snap()])
    caller.webhook.post = lambda **kw: (_ for _ in ()).throw(RuntimeError("down"))
    agent.scan_and_enter(NOW)
    assert ELY in agent.pf.positions


# -- discovery ----------------------------------------------------------------------------------------------

def test_chain_search_keeps_pairs_on_the_chain_quoted_in_hype():
    pairs = [
        {"chainId": "elysium", "baseToken": {"address": "0xAAA" + "0" * 37}, "quoteToken": {"symbol": "HYPE"}},
        {"chainId": "elysium", "baseToken": {"address": "0xBBB" + "0" * 37}, "quoteToken": {"symbol": "PEPE"}},
        {"chainId": "base", "baseToken": {"address": "0xCCC" + "0" * 37}, "quoteToken": {"symbol": "WETH"}},
    ]
    calls = []

    def handler(request):
        calls.append(request.url.params["q"])
        return httpx.Response(200, json={"pairs": pairs})

    t = [0.0]
    d = ChainSearchDiscovery(UncheckedConfig(), http=httpx.Client(transport=httpx.MockTransport(handler)), clock=lambda: t[0])
    found = d.discover()
    assert found == ["0xaaa" + "0" * 37] and d.chain_of(found[0]) == "elysium"
    d.discover()
    assert calls == ["elysium"]  # not again before discover_every_s
    t[0] = 1_000
    d.discover()
    assert calls == ["elysium", "elysium"]



# -- calls are never lost --------------------------------------------------------------------------------------

def test_a_failing_report_still_posts_a_basic_call(tmp_path):
    class Broken:
        def gather(self, snap):
            raise RuntimeError("facts source exploded")

    caller, hook = make_caller(tmp_path)
    caller.facts = Broken()
    assert caller.call(make_snap(), NOW, "lowcap", "low-cap lane", 25, 0.001)
    fields = {f["name"]: f["value"] for f in hook.posts[0][0]["fields"]}
    assert make_snap().mint in fields["Contract"] and fields["Paper buy"].startswith("$25.00")


def test_bundle_without_a_linked_share_does_not_break_the_report():
    from memecoin_agent.data.memeos import Bundle
    from memecoin_agent.facts import TokenFacts, judge

    best, worst = judge(make_snap(), TokenFacts(bundle=Bundle(None, 0, None, None)), age_min=30)
    assert not any("linked" in w for w in worst)


def test_webhook_drops_empty_values_and_keeps_discords_reason(caplog):
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(400, json={"embeds": ["0"], "message": "Invalid Form Body"})

    hook = DiscordWebhook("https://discord.com/api/webhooks/1/SECRET", http=httpx.Client(transport=httpx.MockTransport(handler)))
    assert not hook.post(embeds=[{"title": "x", "url": None, "description": "", "fields": []}])
    assert seen[0]["embeds"] == [{"title": "x"}] and "content" not in seen[0]
    assert "Invalid Form Body" in hook.last_error and "Invalid Form Body" in caplog.text and "SECRET" not in caplog.text


class Flaky:
    def __init__(self, fail_times, retry_after=None):
        self.fail_times, self.posts, self.last_error, self.retry_after = fail_times, [], "", retry_after
        self.kw = []

    def post(self, content="", embeds=None, **kw):
        self.kw.append(kw)
        if self.fail_times > 0:
            self.fail_times -= 1
            self.last_error = "HTTP 500: oops"
            return False
        self.posts.append(embeds)
        return True


def test_a_refused_call_is_retried_and_survives_a_restart(tmp_path):
    hook = Flaky(fail_times=2)
    caller = Caller(CallerConfig(enabled=True, recap_hour_utc=None), hook, FakeDescriber(), tmp_path / "c.json")
    assert not caller.call(make_snap(), NOW, "lowcap", "", 25, 0.001)
    assert len(caller.unsent) == 1
    again = Caller(CallerConfig(enabled=True, recap_hour_utc=None), hook, FakeDescriber(), tmp_path / "c.json")
    assert len(again.unsent) == 1  # kept across a restart
    again.tick(NOW, lambda m: {})  # its 30s wait isn't over: nothing posted
    assert len(hook.kw) == 1
    again.tick(NOW + timedelta(seconds=31), lambda m: {})  # second failure
    again.tick(NOW + timedelta(seconds=32), lambda m: {})  # waits 60s now
    again.tick(NOW + timedelta(seconds=95), lambda m: {})  # goes through
    assert not again.unsent and hook.posts and hook.posts[0][0]["title"].startswith("CALL")
    assert hook.kw[-1] == {"wait_on_limit": False, "timeout": 5.0}  # a re-post never sleeps on a rate limit


def test_a_call_discord_keeps_refusing_is_dropped_with_a_reason(tmp_path, caplog):
    from memecoin_agent.caller import MAX_TRIES

    hook = Flaky(fail_times=100)
    caller = Caller(CallerConfig(enabled=True, recap_hour_utc=None), hook, FakeDescriber(), tmp_path / "c.json")
    caller.call(make_snap(), NOW, "lowcap", "", 25, 0.001)
    for i in range(MAX_TRIES + 3):
        caller.tick(NOW + timedelta(hours=i + 1), lambda m: {})
    assert not caller.unsent and "dropped after" in caplog.text and "HTTP 500: oops" in caplog.text
    assert 1 + sum(k == {"wait_on_limit": False, "timeout": 5.0} for k in hook.kw) == MAX_TRIES  # never more


def test_every_failed_retry_is_saved_so_restarts_never_add_tries(tmp_path):
    from memecoin_agent.caller import MAX_TRIES

    hook = Flaky(fail_times=100)
    path = tmp_path / "c.json"
    cfg = CallerConfig(enabled=True, recap_hour_utc=None)
    Caller(cfg, hook, FakeDescriber(), path).call(make_snap(), NOW, "lowcap", "", 25, 0.001)
    t = NOW
    for expected in range(2, MAX_TRIES + 2):  # a restart before every attempt
        t += timedelta(hours=1)
        c = Caller(cfg, hook, FakeDescriber(), path)
        c.tick(t, lambda m: {})
        on_disk = Caller(cfg, hook, FakeDescriber(), path).unsent
        if expected < MAX_TRIES:
            assert on_disk[0]["tries"] == expected  # in memory and on disk agree after each attempt
        else:
            assert on_disk == []
    assert 1 + sum(k == {"wait_on_limit": False, "timeout": 5.0} for k in hook.kw) == MAX_TRIES  # follow-ups aside


def test_a_discord_outage_only_costs_a_few_posts_per_tick(tmp_path):
    from memecoin_agent.caller import RETRIES_PER_TICK

    hook = Flaky(fail_times=100)
    caller = Caller(CallerConfig(enabled=True, recap_hour_utc=None), hook, FakeDescriber(), tmp_path / "c.json")
    for i in range(6):
        caller.call(make_snap(mint=f"M{i}", symbol=f"S{i}"), NOW, "lowcap", "", 25, 0.001)
    hook.kw.clear()
    caller.tick(NOW + timedelta(minutes=5), lambda m: {})
    assert len(hook.kw) == RETRIES_PER_TICK and len(caller.unsent) == 6


def test_a_rate_limited_retry_waits_as_long_as_discord_asks(tmp_path):
    hook = Flaky(fail_times=2, retry_after=900.0)
    caller = Caller(CallerConfig(enabled=True, recap_hour_utc=None), hook, FakeDescriber(), tmp_path / "c.json")
    caller.call(make_snap(), NOW, "lowcap", "", 25, 0.001)
    assert caller.unsent[0]["next_at"] == NOW.timestamp() + 900  # longer than the 30s backoff
    caller.tick(NOW + timedelta(seconds=60), lambda m: {})
    assert len(hook.kw) == 1  # still waiting


def test_webhook_gives_up_on_a_rate_limit_without_sleeping_when_asked():
    slept, seen = [], []

    def handler(request):
        seen.append(request)
        return httpx.Response(429, json={"retry_after": 12.5})

    hook = DiscordWebhook("https://discord.com/api/webhooks/1/SECRET", sleep=slept.append,
                          http=httpx.Client(transport=httpx.MockTransport(handler)))
    assert not hook.post(embeds=[{"title": "x"}], wait_on_limit=False)
    assert slept == [] and len(seen) == 1 and hook.retry_after == 12.5 and "rate limited" in hook.last_error
    assert not hook.post(embeds=[{"title": "x"}])  # a first call still waits once, then tries again
    assert slept == [5.0] and len(seen) == 3
