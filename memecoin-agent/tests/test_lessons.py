"""The learning layer: post-mortems, bad actors, learned rules (out-of-sample), applying and retiring them."""

from __future__ import annotations

import csv
import random
from datetime import timedelta

import pytest

from memecoin_agent.analytics import AFTER_COLS, ENTRY_COLS, RoundTrip
from memecoin_agent.config import Config, LessonsConfig
from memecoin_agent.lessons import Lessons, Rule, identities, learn_rules, postmortem, split, summarize
from memecoin_agent.portfolio import TRADE_COLUMNS
from memecoin_agent.scanlog import COLS as SCAN_COLS
from memecoin_agent.telemetry import Telemetry

from .conftest import NOW, make_snap
from .test_agent import FakeMarket, FakeSafety, make_agent


def trip(pct, kinds=("stop loss",), entry=None, after=None, hours=0):
    t = NOW + timedelta(hours=hours)
    return RoundTrip("M", "SYM", t, t + timedelta(minutes=30), 20.0, 20.0 * pct / 100, list(kinds),
                     entry or {}, after or {})


def test_postmortem_labels_each_kind_of_loss():
    assert postmortem(trip(+30, ["take profit"])) is None
    assert postmortem(trip(-40, ["liquidity pulled"])) == "rug"
    assert postmortem(trip(-85)) == "rug"
    assert postmortem(trip(-30, ["larpcheck flag"])) == "larpcheck flag"
    assert postmortem(trip(-25, after={"high_pct": "70"})) == "sold too early"
    assert postmortem(trip(-25, entry={"chg_m5": "45", "chg_h1": "20"})) == "chased a pump"
    assert postmortem(trip(-25, entry={"chg_m5": "2", "chg_h1": "250"})) == "chased a pump"
    assert postmortem(trip(-10, ["time stop"])) == "slow bleed"
    assert postmortem(trip(-25, ["stop loss"])) == "stopped out"
    assert postmortem(trip(-5, ["manual close"])) == "other"
    s = summarize([trip(-85), trip(-25), trip(+10, ["take profit"], after={"high_pct": "150"})])
    assert s.losers == 2 and s.by_label["rug"][0] == 1 and s.left_on_table == 1


def test_identities_from_links():
    got = identities(["https://www.Scam-Coin.xyz/home", "https://x.com/ScamDev", "https://twitter.com/i/communities/123",
                      "https://t.me/scam", "https://x.com/i/status/1", "https://dexscreener.com/solana/x",
                      "https://docs.scam-coin.xyz", "https://x.com/search?q=scam"])
    assert ("site", "scam-coin.xyz") in got and ("x", "scamdev") in got and ("x", "community/123") in got
    assert ("site", "docs.scam-coin.xyz") in got
    assert not any(v in ("t.me", "dexscreener.com", "i", "search") for _, v in got)


# -- learned rules ---------------------------------------------------------------------------------------------------
LEARN_END, VALID_END = 44, 64  # 80 trades: learning 0-43, validation 44-63, final 64-79 (defaults 0.25 / 0.2)


def history(n=80, seed=3, chase_loses_in_test=True, stop_at=LEARN_END / 80):
    """Trades whose late-pump entries (5m move >= 40%) lose; the rest win a little. Noise in every other feature.
    chase_loses_in_test=False: from stop_at on (the validation period), the late pumps stop losing."""
    rng = random.Random(seed)
    trips = []
    for i in range(n):
        chase = i % 4 == 0
        in_test = i >= n * stop_at
        loses = chase and (chase_loses_in_test or not in_test)
        pct = rng.uniform(-60, -30) if loses else rng.uniform(-8, 25)
        entry = {"lane": "momentum", "chg_m5": str(rng.uniform(40, 80) if chase else rng.uniform(0, 15)),
                 "chg_h1": str(rng.uniform(0, 100)), "buy_sell_h1": str(rng.uniform(1, 2)),
                 "buy_sell_m5": str(rng.uniform(1, 2)), "age_min": str(rng.uniform(10, 300)),
                 "liquidity_usd": str(rng.uniform(30_000, 200_000)), "market_cap_usd": str(rng.uniform(1e5, 2e6)),
                 "volume_h1": str(rng.uniform(1e4, 1e6)), "txns_h1": str(rng.randint(100, 3000)),
                 "score": str(rng.uniform(0.5, 0.9))}
        trips.append(trip(pct, ["stop loss" if pct < 0 else "take profit"], entry=entry, hours=i))
    return trips


def test_learns_the_losing_pattern_and_tests_it_on_trades_it_never_saw():
    rules, note = learn_rules(history(), LessonsConfig())
    assert rules, note
    best = rules[0]
    assert best.feature == "chg_m5" and best.op == ">=" and 10 <= best.threshold <= 80
    assert best.test_n >= 4 and best.test_avg < -15 and best.action == "skip"
    assert "IN-SAMPLE" in best.stats_text() and "UNTOUCHED" in best.stats_text()
    assert "learned on the oldest 44, validated on the next 20, final untouched period 16" in note
    assert "left out" not in note and "passed." in note and "Final period (16 trades, untouched)" in note


def test_a_pattern_that_stops_losing_on_the_newest_trades_is_not_learned():
    rules, _ = learn_rules(history(chase_loses_in_test=False), LessonsConfig())
    assert not any(r.feature == "chg_m5" for r in rules)


def test_too_few_trades_means_watching():
    rules, note = learn_rules(history(n=20), LessonsConfig())
    assert rules == [] and note.startswith("watching: 20 finished trades")


# -- the live object ---------------------------------------------------------------------------------------------------
def write_files(tmp_path, trades):
    """trades: (mint, symbol, pct, exit reason, entry dict, hours) -> trades.csv + entries.csv in tmp_path."""
    with (tmp_path / "trades.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=TRADE_COLUMNS)
        w.writeheader()
        for mint, sym, pct, reason, _, h in trades:
            t = NOW + timedelta(hours=h)
            w.writerow({"time": t.isoformat(), "side": "buy", "mint": mint, "symbol": sym, "token_amount": 100,
                        "usd_value": 20, "price_usd": 0.2, "fee_usd": 0, "reason": "", "realized_pnl_usd": 0})
            w.writerow({"time": (t + timedelta(minutes=20)).isoformat(), "side": "sell", "mint": mint, "symbol": sym,
                        "token_amount": 100, "usd_value": 20 + 20 * pct / 100, "price_usd": 0.2, "fee_usd": 0,
                        "reason": reason, "realized_pnl_usd": 20 * pct / 100})
    with (tmp_path / "entries.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=ENTRY_COLS, extrasaction="ignore")
        w.writeheader()
        for mint, sym, _, _, entry, h in trades:
            w.writerow({"time": (NOW + timedelta(hours=h)).isoformat(), "mint": mint, "symbol": sym, **entry})
    with (tmp_path / "after_exit.csv").open("w", newline="", encoding="utf-8") as fh:
        csv.DictWriter(fh, fieldnames=AFTER_COLS).writeheader()


def lessons(tmp_path, deployers=None, **cfg):
    c = LessonsConfig(file=str(tmp_path / "lessons.json"), **cfg)
    who = deployers or {}
    return Lessons(c, tmp_path / "trades.csv", tmp_path, tmp_path / "scans.csv",
                   deployer=lambda chain, mint: who.get(mint))


def test_a_rug_remembers_its_deployer_site_and_x_account_and_blocks_their_next_coin(tmp_path):
    write_files(tmp_path, [("RUG1", "RUGGY", -95, "liquidity pulled (95% below entry)", {"lane": "momentum"}, 0)])
    ls = lessons(tmp_path, deployers={"RUG1": "DevWallet1", "NEW1": "DevWallet1", "NEW2": "OtherDev"})
    ls.bought(make_snap(mint="RUG1", symbol="RUGGY", links=["https://ruggy.fun", "https://x.com/RuggyDev"]))
    ls.relearn(NOW + timedelta(hours=1))
    kinds = {(a.kind, a.value) for a in ls.actors.values()}
    assert {("mint", "RUG1"), ("site", "ruggy.fun"), ("x", "ruggydev"), ("deployer", "DevWallet1")} <= kinds

    again = lessons(tmp_path, deployers={"NEW1": "DevWallet1", "NEW2": "OtherDev"})  # survives a restart
    why, factor, reason = again.judge(make_snap(mint="NEW1", links=["https://brand-new.xyz"]), "momentum", 0.7, NOW)
    assert why.startswith("skipped: lesson learned, deployer DevWallet1 was behind RUGGY") and reason == "bad_actor"
    why, _, _ = again.judge(make_snap(mint="NEW2", links=["https://x.com/ruggydev"]), "momentum", 0.7, NOW)
    assert "X account ruggydev" in why
    assert again.judge(make_snap(mint="NEW3", links=["https://fine.xyz"]), "momentum", 0.7, NOW) == (None, 1.0, "")
    assert again.forget("ruggydev") == 1 and again.judge(
        make_snap(mint="NEW2", links=["https://x.com/ruggydev"]), "momentum", 0.7, NOW)[0] is None
    # forgotten after bad_actor_days
    old = lessons(tmp_path, bad_actor_days=30)
    old.relearn(NOW + timedelta(days=31))
    assert not old.actors


def test_a_launchpad_deployer_is_never_remembered(tmp_path):
    write_files(tmp_path, [("RUG1", "R1", -90, "stop loss", {}, 0), ("RUG2", "R2", -90, "stop loss", {}, 1)])
    pons = "0x3711cea4feade896c913c68f01eda97cb06d1a42"
    ls = lessons(tmp_path, deployers={"RUG1": pons, "RUG2": "Factory"})
    for m in ("RUG1", "RUG2"):
        ls.bought(make_snap(mint=m))
    for m in ("A", "B", "C"):  # the same factory behind three other coins: a launch service
        ls.deployer_coins.setdefault("Factory", []).append(m)
    ls.relearn(NOW + timedelta(hours=2))
    assert not any(a.kind == "deployer" for a in ls.actors.values())
    assert {a.value for a in ls.actors.values()} == {"RUG1", "RUG2"}  # the coins themselves are still remembered


def test_winners_and_small_losses_teach_nothing_about_bad_actors(tmp_path):
    write_files(tmp_path, [("W", "WIN", 40, "take profit 1", {}, 0), ("L", "LOSS", -30, "stop loss", {}, 1)])
    ls = lessons(tmp_path, deployers={"W": "Dev1", "L": "Dev2"})
    ls.relearn(NOW + timedelta(hours=2))
    assert not ls.actors


def _rule_files(tmp_path, n=80):
    rows = []
    for i, rt in enumerate(history(n)):
        reason = "stop loss" if rt.pnl < 0 else "take profit 1"
        rows.append((f"M{i}", f"S{i}", rt.pct, reason, rt.entry, i))
    write_files(tmp_path, rows)


def test_a_learned_rule_switches_on_skips_matching_coins_and_expires(tmp_path):
    _rule_files(tmp_path)
    ls = lessons(tmp_path)
    ls.relearn(NOW + timedelta(days=4))
    active = [r for r in ls.rules if r.status == "active"]
    assert active and active[0].feature == "chg_m5"
    hot, calm = make_snap(price_change_m5=70.0), make_snap(price_change_m5=3.0)
    why, _, reason = ls.judge(hot, "momentum", 0.7, NOW)
    assert why.startswith(f"skipped: learned rule {active[0].id}:") and reason == "learned_rule"
    assert ls.judge(calm, "momentum", 0.7, NOW)[0] is None
    assert lessons(tmp_path, auto_apply=False).judge(hot, "momentum", 0.7, NOW)[0] is None  # shown only

    # Replaying the unchanged history never renews it. Matches are now observation-only.
    later = NOW + timedelta(days=19)
    ls.relearn(later)
    ls = lessons(tmp_path)
    assert next(r for r in ls.rules if r.id == active[0].id).status == "observing"
    assert ls.judge(hot, "momentum", 0.7, later) == (None, 1.0, "")
    assert ls.decisions[-1]["kind"] == "shadow"
    ls.relearn(later + timedelta(days=20))
    assert all(r.status != "active" for r in ls.rules if r.id == active[0].id)



def test_a_half_size_rule_never_blocks_and_never_grows_a_buy(tmp_path):
    ls = lessons(tmp_path)
    ls.rules = [Rule("chg_m5", ">=", 40, action="half", status="active", expires_at=(NOW + timedelta(days=9)).isoformat())]
    why, factor, note = ls.judge(make_snap(price_change_m5=55.0), "momentum", 0.7, NOW)
    assert why is None and factor == 0.5 and note.startswith("learned_half")
    assert ls.judge(make_snap(price_change_m5=5.0), "momentum", 0.7, NOW) == (None, 1.0, "")
    lane_rule = Rule("chg_m5", ">=", 40, lane="lowcap", action="skip", status="active")
    ls.rules = [lane_rule]
    assert ls.judge(make_snap(price_change_m5=55.0), "momentum", 0.7, NOW)[0] is None  # another lane's rule


def test_a_skip_rule_is_retired_when_the_coins_it_skipped_did_fine(tmp_path):
    ls = lessons(tmp_path)
    rule = Rule("chg_m5", ">=", 40, action="skip", status="active", activated_at=NOW.isoformat(),
                expires_at=(NOW + timedelta(days=9)).isoformat())
    ls.rules = [rule]
    for i in range(12):  # skipped at $1.00, each worth $1.30 an hour later
        ls.judge(make_snap(mint=f"X{i}", price_usd=1.0, price_change_m5=60.0), "momentum", 0.7, NOW + timedelta(minutes=i))
    for i in range(12):
        at = NOW + timedelta(hours=1, minutes=i)
        ls.follow(at, lambda chain, mints: {m: make_snap(mint=m, price_usd=1.3, fetched_at=at) for m in mints})
    write_files(tmp_path, [])
    ls.relearn(NOW + timedelta(hours=2))
    assert rule.status == "retired" and "averaged +30.0% in the hour after it skipped them" in rule.retired_why


def test_weekly_post_goes_out_once_at_its_hour(tmp_path):
    write_files(tmp_path, [("RUG1", "RUGGY", -95, "liquidity pulled", {}, 0)])
    posts = []
    ls = lessons(tmp_path)
    ls.poster = lambda e: posts.append(e) or True
    monday = NOW - timedelta(days=NOW.weekday())
    ls.tick(monday.replace(hour=1, minute=0))
    ls.tick(monday.replace(hour=1, minute=30))
    ls.tick(monday.replace(hour=2))
    assert len(posts) == 1 and posts[0]["title"] == "What I learned this week"
    assert "rug" in posts[0]["description"] and "only skip or shrink" in posts[0]["description"]


def test_the_agent_skips_on_a_lesson_and_halves_on_a_rule(tmp_path):
    cfg = Config()
    cfg.agent.trades_csv = str(tmp_path / "trades.csv")
    market = FakeMarket([make_snap(mint="BAD", links=["https://x.com/ruggydev"]), make_snap(mint="HOT", price_change_m5=60.0)])
    agent, _ = make_agent(market, FakeSafety(), cfg=cfg, tmp_path=tmp_path)
    ls = lessons(tmp_path)
    ls.remember("OLD", "RUGGY", "liquidity pulled", NOW, ["https://x.com/RuggyDev"])
    ls.rules = [Rule("chg_m5", ">=", 40, action="half", status="active")]
    agent.lessons, agent.telemetry = ls, Telemetry(tmp_path)
    base = agent.risk.position_size_usd(agent.pf, agent.executor.available_usd(agent.pf))
    agent.scan_and_enter(NOW)
    assert "BAD" not in agent.pf.positions and "HOT" in agent.pf.positions
    assert agent.pf.positions["HOT"].cost_basis_usd <= base * 0.5 + 0.01
    buy = next(t for t in agent.pf.trades if t.mint == "HOT" and t.side == "buy")
    assert "learned rule: half size" in buy.reason
    assert agent.telemetry.last_scan["by_stage"]["lessons"] == 1
    assert "HOT" in ls.watched  # who is behind a bought coin is kept, in case it rugs


def test_lessons_config_is_validated():
    for bad in ({"holdout_share": 0}, {"min_trades": 5}, {"skip_below_pct": 5}, {"weekly_post_hour_utc": 24},
                {"holdout_share": 0.4, "final_share": 0.4}, {"final_share": -0.1}):
        cfg = Config()
        for k, v in bad.items():
            setattr(cfg.lessons, k, v)
        with pytest.raises(ValueError):
            cfg.validate()
    Config().validate()


def test_one_rule_per_pattern_when_every_trade_is_in_one_lane():
    rules, _ = learn_rules(history(), LessonsConfig())
    assert [r.lane for r in rules if r.feature == "chg_m5"] == ["*"]


def test_the_lessons_command_reports_without_writing_the_agents_file(tmp_path, capsys):
    from memecoin_agent import cli

    _rule_files(tmp_path)
    cfg = tmp_path / "config.yaml"
    cfg.write_text(f"agent:\n  state_file: {tmp_path / 'state.json'}\n  trades_csv: {tmp_path / 'trades.csv'}\n"
                   f"  scan_log_file: {tmp_path / 'scans.csv'}\nlessons:\n  file: {tmp_path / 'lessons.json'}\n",
                   encoding="utf-8")
    cli.main(["-c", str(cfg), "lessons"])
    out = capsys.readouterr().out
    assert "What went wrong" in out and "Learned rules: 1 on" in out and "UNTOUCHED" in out
    assert not (tmp_path / "lessons.json").exists()



def test_trades_still_open_when_the_next_period_begins_are_left_out():
    trips = history(80)
    late_learn, late_valid = trips[40], trips[60]  # each closes a day later: inside the next period
    late_learn.closed = late_learn.opened + timedelta(days=1)
    late_valid.closed = late_valid.opened + timedelta(days=1)
    p = split(trips, 0.25, 0.2)
    assert (p.purged_learn, p.purged_validate) == (1, 1) and len(p.final) == 16
    assert late_learn not in p.learn and late_valid not in p.validate
    assert all(r.closed <= p.validate[0].opened for r in p.learn)
    assert all(r.closed <= p.final[0].opened for r in p.validate)
    _, note = learn_rules(trips, LessonsConfig())
    assert "1 learning trade(s) still open when validation began" in note
    assert "1 validation trade(s) still open when the final period began" in note


def test_the_final_period_decides_nothing():
    """Whatever happens in the final period, the same rules pass with the same action and validation numbers; only
    the final-period numbers change."""
    base, _ = learn_rules(history(80), LessonsConfig())
    flipped = history(80)
    for r in flipped[VALID_END:]:
        r.pnl = -r.pnl  # winners lose, losers win
    moved, note = learn_rules(flipped, LessonsConfig())
    same = lambda rs: [(r.id, r.action, r.train_n, r.test_n, round(r.test_saved, 6)) for r in rs]  # noqa: E731
    assert same(base) == same(moved) and base
    assert base[0].final_n == moved[0].final_n and base[0].final_lost < 0 < moved[0].final_lost


def test_without_a_final_period_the_note_says_so():
    rules, note = learn_rules(history(80), LessonsConfig(final_share=0.0))
    assert rules and "final untouched period 0" in note and "No final period" in note
    assert "final period" not in rules[0].stats_text()


def test_the_held_out_trades_never_choose_a_rule_or_its_action():
    """Held-out trades that would favour another threshold (mid-sized pumps won there, only the biggest lost) must
    not move the rule the learning trades chose: the old learner picked 43.4 here instead of 12.9."""
    base, _ = learn_rules(history(80), LessonsConfig())
    shifted = history(80)
    for r in shifted[LEARN_END:]:
        if 13 <= float(r.entry["chg_m5"]) < 50:
            r.pnl = 0.3 * r.cost
    moved, _ = learn_rules(shifted, LessonsConfig())
    pick = lambda rs: [(r.id, r.action, r.train_n, round(r.train_lost, 6)) for r in rs if r.feature == "chg_m5"]  # noqa: E731
    assert pick(base) and pick(moved) in ([], pick(base))  # the same rule, or dropped by its one pass/fail test


def test_action_comes_from_the_learning_trades_not_the_holdout():
    trips = history(80)
    cut = int(round(80 * 0.7))
    for r in trips[:LEARN_END]:  # learning-period losers lose only a little: average around -12%, so half size
        if r.pnl < 0:
            r.pnl = -0.12 * r.cost
    rules, _ = learn_rules(trips, LessonsConfig())
    chg = [r for r in rules if r.feature == "chg_m5"]
    assert chg and chg[0].action == "half" and chg[0].test_avg < -15  # the held-out -30%+ losses didn't make it skip


# -- overlapping rules, the boundary tie, frozen rules scored on new trades -------------------------------------------

def two_lanes(n=160, seed=5):
    """Two lanes. Low-cap late pumps (5m >= 40%) lose all along; momentum late pumps lose while learning, then win
    big from validation on. So an all-lanes rule fails validation and only the low-cap rule should survive."""
    rng = random.Random(seed)
    trips = []
    for i in range(n):
        lane = "lowcap" if i % 2 else "momentum"
        chase = i % 3 == 0
        later = i >= n * 0.55
        if chase and (lane == "lowcap" or not later):
            pct = rng.uniform(-60, -30)
        elif chase:
            pct = rng.uniform(60, 120)
        else:
            pct = rng.uniform(-8, 25)
        entry = {"lane": lane, "chg_m5": str(rng.uniform(40, 80) if chase else rng.uniform(0, 15))}
        trips.append(trip(pct, ["stop loss" if pct < 0 else "take profit"], entry=entry, hours=i))
    return trips


def test_a_lane_rule_survives_when_the_all_lanes_rule_fails_validation():
    rules, note = learn_rules(two_lanes(), LessonsConfig())
    chg = [(r.lane, r.feature) for r in rules if r.feature == "chg_m5"]
    assert ("lowcap", "chg_m5") in chg and ("*", "chg_m5") not in chg, note


def test_covers_needs_the_whole_range_and_an_action_at_least_as_strict():
    g_half_80 = Rule("chg_m5", ">=", 80, "*", "half")
    lane_skip_40 = Rule("chg_m5", ">=", 40, "lowcap", "skip")
    assert not g_half_80.covers(lane_skip_40)  # narrower range and a weaker action: different trades, keep both
    assert Rule("chg_m5", ">=", 30, "*", "skip").covers(lane_skip_40)
    assert not Rule("chg_m5", ">=", 30, "*", "half").covers(lane_skip_40)  # wide enough, but only halves
    assert Rule("chg_m5", ">=", 30, "*", "skip").covers(Rule("chg_m5", ">=", 40, "lowcap", "half"))
    assert not Rule("chg_m5", ">=", 30, "momentum", "skip").covers(lane_skip_40)  # another lane
    assert Rule("buy_sell_h1", "<=", 1.2, "*", "skip").covers(Rule("buy_sell_h1", "<=", 1.0, "*", "skip"))
    assert not Rule("buy_sell_h1", "<=", 1.0, "*", "skip").covers(Rule("buy_sell_h1", "<=", 1.2, "*", "skip"))
    assert not Rule("chg_m5", "<=", 80, "*", "skip").covers(Rule("chg_m5", ">=", 80, "*", "skip"))


def test_an_active_rule_only_blocks_candidates_it_fully_covers(tmp_path):
    ls = lessons(tmp_path)
    ls.rules = [Rule("chg_m5", ">=", 80, "*", "half", status="active", activated_at=NOW.isoformat(),
                     expires_at=(NOW + timedelta(days=9)).isoformat())]
    ls.candidates = [Rule("chg_m5", ">=", 40, "lowcap", "skip"), Rule("chg_m5", ">=", 90, "*", "half")]
    ls._update_rules(NOW, [])
    on = {r.id for r in ls.rules if r.status == "active"}
    assert "lowcap:chg_m5>=40" in on and "*:chg_m5>=90" not in on  # the second does nothing the active rule doesn't


def test_an_exit_at_the_same_tick_as_the_next_periods_first_entry_is_left_out():
    trips = history(80)
    p0 = split(trips, 0.25, 0.2)
    tie = trips[LEARN_END - 1]
    tie.closed = p0.validate[0].opened  # exit and entry share a timestamp: can't show which was known first
    p = split(trips, 0.25, 0.2)
    assert tie not in p.learn and p.purged_learn == 1


def test_a_renewed_rule_keeps_its_action(tmp_path):
    _rule_files(tmp_path)
    ls = lessons(tmp_path)
    ls.relearn(NOW + timedelta(days=4))
    rule = next(r for r in ls.rules if r.status == "active")
    rule.action = "half"
    fresh = []
    for i in range(ls.cfg.min_matched_test):
        t = trip(-20, hours=100 + i)
        _halved(ls, t.mint, 100 + i, rules=[rule.id])
        fresh.append(t)
    ls.candidates = [Rule(rule.feature, rule.op, rule.threshold, rule.lane, "skip")]
    ls._update_rules(NOW + timedelta(days=19), fresh)
    renewed = next(r for r in ls.rules if r.id == rule.id)
    assert renewed.status == "active" and renewed.action == "half"
    ls.save()
    ls = lessons(tmp_path)
    ls.relearn(NOW + timedelta(days=34))
    assert next(r for r in ls.rules if r.id == rule.id).status == "observing"



def _halved(ls, mint, hours, full=40.0, actual=20.0, rules=("*:chg_m5>=40",)):
    ls.bought(make_snap(mint=mint, price_usd=1.0), NOW + timedelta(hours=hours), 1.0, rules=list(rules),
              full_usd=full, actual_usd=actual)


def test_frozen_rules_are_scored_on_what_they_actually_did(tmp_path):
    on = NOW + timedelta(hours=10)
    write_files(tmp_path, [  # every trade here was bought at $20
        ("OLD", "OLD", -50, "stop loss", {"lane": "momentum", "chg_m5": "60"}, 0),
        ("A", "A", -40, "stop loss", {"lane": "momentum", "chg_m5": "55"}, 12),
        ("B", "B", -20, "stop loss", {"lane": "momentum", "chg_m5": "70"}, 13),
        ("C", "C", 30, "take profit 1", {"lane": "momentum", "chg_m5": "5"}, 14)])
    half = Rule("chg_m5", ">=", 40, "*", "half", status="active", activated_at=on.isoformat(),
                expires_at=(on + timedelta(days=14)).isoformat())
    skip = Rule("buy_sell_h1", "<=", 1.1, "*", "skip", status="active", activated_at=on.isoformat(),
                expires_at=(on + timedelta(days=14)).isoformat())
    ls = lessons(tmp_path)
    ls.rules = [half, skip]
    _halved(ls, "A", 12)  # A and B were halved ($40 -> $20); OLD was bought before the rule, C at full size
    _halved(ls, "B", 13)
    ls.bought(make_snap(mint="C", price_usd=1.0), NOW + timedelta(hours=14), 1.0, actual_usd=20.0)
    for i, mint in enumerate(("S1", "S2")):  # skipped at $1.00
        ls.judge(make_snap(mint=mint, price_usd=1.0, buys_h1=400, sells_h1=500, price_change_m5=1.0), "momentum", 0.7,
                 on + timedelta(hours=1 + i))
    prices = {"S1": 0.7, "S2": 0.9, "C": 1.12}
    for hour in range(12, 16):
        at = NOW + timedelta(hours=hour)
        ls.follow(at, lambda chain, ms: {m: make_snap(mint=m, price_usd=prices[m], fetched_at=at) for m in ms if m in prices})
    text = "\n".join(ls.report(NOW + timedelta(days=1)))
    # A lost $8 and B $4 at half size: full size would have lost $16 and $8, so halving saved $12
    assert "since switched on: 2 trades bought at half size averaged -30.0%; halving saved $12.00 (too few" in text
    assert ("since switched on: 2 skipped coins averaged -20.0% in the hour after the skip vs +12.0% for the 1 coins "
            "bought meanwhile") in text
    assert "all together: half-size rules: 2 closed trades, halving saved $12.00; skip rules: 2 coins skipped" in text


def test_a_full_size_trade_is_never_credited_to_a_halving_rule(tmp_path):
    """auto_apply switched off while a rule is on: matching trades are bought at full size, so no halving happened
    and none can be credited, however much they lost."""
    on = NOW
    write_files(tmp_path, [("A", "A", -100, "stop loss", {"lane": "momentum", "chg_m5": "55"}, 1)])
    ls = lessons(tmp_path, auto_apply=False)
    ls.rules = [Rule("chg_m5", ">=", 40, "*", "half", status="active", activated_at=on.isoformat(),
                     expires_at=(on + timedelta(days=14)).isoformat())]
    why, factor, _ = ls.judge(make_snap(mint="A", price_change_m5=55.0), "momentum", 0.7, on)
    assert why is None and factor == 1.0
    ls.bought(make_snap(mint="A"), NOW + timedelta(hours=1), 1.0, actual_usd=20.0)  # what the agent records: no rules
    text = "\n".join(ls.report(NOW + timedelta(days=1)))
    assert "no halved trade closed yet" in text and "halving saved" not in text


def test_a_skip_is_measured_from_its_own_moment_and_counted_once(tmp_path):
    ls = lessons(tmp_path)
    rule = Rule("chg_m5", ">=", 40, "*", "skip", status="active", activated_at=(NOW + timedelta(minutes=30)).isoformat())
    ls.rules = [rule]
    ten_fifty = NOW + timedelta(minutes=50)
    for minutes, price in ((50, 2.0), (55, 2.2), (70, 2.5)):  # skipped at 10:50 at $2.00, then seen again
        ls.judge(make_snap(mint="X", price_usd=price, price_change_m5=60.0), "momentum", 0.7, NOW + timedelta(minutes=minutes))
    skips = [d for d in ls.decisions if d["kind"] == "skip"]
    assert len(skips) == 1 and skips[0]["at"] == ten_fifty.isoformat() and skips[0]["price"] == 2.0
    assert ls.follow(NOW + timedelta(minutes=100), lambda chain, ms: {}) == 0  # not an hour after the skip yet
    at = NOW + timedelta(minutes=111)
    ls.follow(at, lambda chain, ms: {m: make_snap(mint=m, price_usd=1.0, fetched_at=at) for m in ms})
    assert skips[0]["ret_1h"] == -50.0  # $2.00 at the skip -> $1.00 an hour later, nothing from before 10:50
    ls2 = lessons(tmp_path)
    ls2.rules = [rule]
    ls2.judge(make_snap(mint="Y", price_change_m5=60.0), "momentum", 0.7, NOW + timedelta(hours=3))
    ls2.follow(NOW + timedelta(hours=5), lambda chain, ms: pytest.fail("expired decisions must not request a quote"))
    y = next(d for d in ls2.decisions if d["mint"] == "Y")
    assert y["missed_1h"] and y["ret_1h"] is None


def test_the_agent_records_what_it_actually_applied_at_the_fill(tmp_path):
    cfg = Config()
    cfg.agent.trades_csv = str(tmp_path / "trades.csv")
    market = FakeMarket([make_snap(mint="HOT", price_change_m5=60.0), make_snap(mint="CALM", price_change_m5=2.0),
                         make_snap(mint="SKIPME", volume_h1=99_000, price_change_m5=2.0)])
    agent, _ = make_agent(market, FakeSafety(), cfg=cfg, tmp_path=tmp_path)
    ls = lessons(tmp_path)
    ls.rules = [Rule("chg_m5", ">=", 40, action="half", status="active", activated_at=NOW.isoformat()),
                Rule("volume_h1", ">=", 95_000, action="skip", status="active", activated_at=NOW.isoformat())]
    agent.lessons = ls
    agent.scan_and_enter(NOW)
    buys = {d["mint"]: d for d in ls.decisions if d["kind"] == "buy"}
    hot_fill = next(t for t in agent.pf.trades if t.mint == "HOT" and t.side == "buy")
    assert buys["HOT"]["rules"] == ["*:chg_m5>=40"] and buys["HOT"]["actual_usd"] == hot_fill.usd_value
    assert abs(buys["HOT"]["full_usd"] - 2 * hot_fill.usd_value) < 0.02
    assert buys["CALM"]["rules"] == [] and buys["CALM"]["full_usd"] is None
    assert [d["mint"] for d in ls.decisions if d["kind"] == "skip"] == ["SKIPME"]


def test_missing_or_stale_quote_retries_after_restart(tmp_path):
    ls = lessons(tmp_path)
    _halved(ls, "A", 0)
    target = NOW + timedelta(hours=1)
    ls.follow(target, lambda chain, _: {})
    ls = lessons(tmp_path)
    ls.follow(target + timedelta(minutes=1), lambda chain, _: {"A": make_snap(price_usd=3, fetched_at=NOW)})
    assert ls.decisions[0]["ret_1h"] is None
    end = target + timedelta(minutes=5)
    ls.follow(end, lambda chain, _: {"A": make_snap(price_usd=1.2, fetched_at=end)})
    assert lessons(tmp_path).decisions[0]["observed_at"] == end.isoformat()
    assert ls.decisions[0]["ret_1h"] == 20


def test_delayed_quote_cannot_be_counted_as_hourly(tmp_path):
    ls = lessons(tmp_path)
    _halved(ls, "A", 0)
    target = NOW + timedelta(hours=1)
    late = NOW + timedelta(hours=8)
    ls.follow(target, lambda chain, _: {"A": make_snap(price_usd=2, fetched_at=late)})
    ls.follow(late, lambda chain, _: pytest.fail("window expired"))
    decision = lessons(tmp_path).decisions[0]
    assert decision["missed_1h"] and decision["ret_1h"] is None


def test_halving_matches_exact_reentry(tmp_path):
    ls = lessons(tmp_path)
    first = trip(-50)
    first.closed = NOW + timedelta(seconds=20)
    second = trip(25, hours=1 / 60)
    _halved(ls, "M", 1 / 60)
    assert ls._halving(ls.decisions, [first, second]) == (1, -5, [25])
    assert ls._halving(ls.decisions, [first]) == (0, 0, [])

def test_old_hourly_observations_are_preserved_but_excluded(tmp_path):
    ls = lessons(tmp_path)
    _halved(ls, "A", 0)
    ls.decisions[0].update(ret_1h=100, gone=False)
    ls.save()
    ls = lessons(tmp_path)
    ls.follow(NOW + timedelta(hours=8), lambda chain, _: pytest.fail("expired observation"))
    d = lessons(tmp_path).decisions[0]
    assert d["unverified_ret_1h"] == 100 and d["missed_1h"]
    assert d["ret_1h"] is None and ls._bought_since(NOW) == []

def test_pending_base_skip_uses_saved_chain_after_restart(tmp_path):
    from unittest.mock import Mock

    ls = lessons(tmp_path)
    rule = Rule("chg_m5", ">=", 40, action="skip", status="active")
    ls.rules = [rule]
    mint = "0x" + "12" * 20
    ls.judge(make_snap(mint=mint, chain="base", price_usd=1, price_change_m5=50), "momentum", 0.7, NOW)
    agent, _ = make_agent(FakeMarket([]), tmp_path=tmp_path)
    agent.lessons = lessons(tmp_path)
    at = NOW + timedelta(hours=1)
    agent.multichain = Mock()
    agent.multichain.snapshots_on.return_value = {mint: make_snap(mint=mint, chain="base", price_usd=2, fetched_at=at)}
    assert agent.chain_of(mint) == "solana"
    agent.lessons.follow(at, agent._lesson_quotes)
    agent.multichain.snapshots_on.assert_called_once_with("base", [mint])
    assert lessons(tmp_path).decisions[0]["ret_1h"] == 100


@pytest.mark.parametrize(("price", "status"), [(0.7, "active"), (1.02, "retired")])
def test_skip_renewal_requires_fresh_losses(tmp_path, price, status):
    _rule_files(tmp_path)
    ls = lessons(tmp_path)
    ls.relearn(NOW + timedelta(days=4))
    rule = next(r for r in ls.rules if r.status == "active")
    decision_at = NOW + timedelta(days=5)
    for i in range(ls.cfg.min_matched_test):
        ls.judge(make_snap(mint=f"S{i}", price_change_m5=70, price_usd=1), "momentum", 0.7, decision_at)
    target = decision_at + timedelta(hours=1)
    ls.follow(target, lambda chain, ms: {m: make_snap(mint=m, price_usd=price, fetched_at=target) for m in ms})
    ls.relearn(NOW + timedelta(days=19))
    rule = next(r for r in ls.rules if r.id == rule.id)
    assert rule.status == status
