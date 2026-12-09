import ast
import json
import os
import subprocess
import sys
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLUGIN = os.path.join(ROOT, "plugins", "codex-quota-guard")
SCRIPT = os.path.join(PLUGIN, "scripts", "codex_quota.py")
FAKE = os.path.join(ROOT, "tests", "fake_codex.py")
sys.path.insert(0, os.path.dirname(SCRIPT))
import codex_quota as q  # noqa: E402

H = 3600
NOW = float(int(time.time()))
ME, OTHER = "acct-me", "acct-other"
NO_CREATOR = "no-creator"
WEEK = 7 * 24 * H


def iso(at):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(at)) + ".%03dZ" % int(round((at % 1) * 1000))


def snapshot(used, resets, minutes=10080, limit_id="codex", secondary=None):
    return {"limit_id": limit_id, "limit_name": None,
            "primary": {"used_percent": used, "window_minutes": minutes, "resets_at": resets},
            "secondary": secondary, "credits": {"has_credits": False, "unlimited": False, "balance": "0"},
            "plan_type": "pro", "rate_limit_reached_type": None}


def event(at, rate_limits):
    return {"timestamp": iso(at), "type": "event_msg",
            "payload": {"type": "token_count", "info": {"total_token_usage": {}}, "rate_limits": rate_limits}}


class Home:
    def __init__(self, path):
        self.path = str(path)
        self.log = os.path.join(self.path, "fake-codex.log")
        self.limits = None
        self.config({"budgets": {"five_hour": 8, "day": 15, "week": 100}})
        self.login(ME)

    def login(self, account):
        with open(os.path.join(self.path, "auth.json"), "w") as handle:
            json.dump({"auth_mode": "chatgpt", "OPENAI_API_KEY": None,
                       "tokens": {"id_token": "x", "access_token": "x", "refresh_token": "x", "account_id": account}},
                      handle)

    def config(self, config=None):
        path = os.path.join(self.path, "quota-guard", "config.json")
        if config is None:
            os.remove(path)
            return
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as handle:
            json.dump(config, handle)

    def rollout(self, name="a", day=NOW):
        folder = os.path.join(self.path, "sessions", time.strftime("%Y/%m/%d", time.localtime(day)))
        os.makedirs(folder, exist_ok=True)
        return os.path.join(folder, f"rollout-{name}.jsonl")

    def write(self, readings, name="a", day=NOW, partial=None, account=None):
        """readings: (hours before NOW, used, resets_at) or full rate_limits dicts via (hours, dict).
        A new rollout names `account` (default: ME) as its creator; NO_CREATOR writes the session
        meta of an API-key session (account-scoped, no creator)."""
        path = self.rollout(name, day)
        new = not os.path.exists(path)
        with open(path, "a") as handle:
            if new:
                meta = {"id": name, "account_scoped": True}
                if account != NO_CREATOR:
                    meta["creator_account_id"] = account or ME
                handle.write(json.dumps({"timestamp": iso(NOW - 10 * H), "type": "session_meta", "payload": meta}) + "\n")
            for reading in readings:
                limits = reading[1] if isinstance(reading[1], dict) else snapshot(reading[1], reading[2])
                handle.write(json.dumps(event(NOW - reading[0] * H, limits)) + "\n")
            if partial is not None:
                handle.write(json.dumps(event(NOW - partial[0] * H, snapshot(partial[1], partial[2])))[:40])
        return path

    def env(self, **extra):
        env = dict(os.environ, CODEX_HOME=self.path, CODEX_QUOTA_GUARD_NOW=str(NOW),
                   CODEX_QUOTA_GUARD_CODEX=FAKE, FAKE_CODEX_LOG=self.log)
        env.pop("CODEX_QUOTA_GUARD", None)
        env.pop("FAKE_RATE_LIMITS", None)
        if self.limits is not None:
            env["FAKE_RATE_LIMITS"] = json.dumps(self.limits)
        env.update(extra)
        return env

    def hook(self, event_name="UserPromptSubmit", transcript=None, **env):
        payload = {"hook_event_name": event_name, "session_id": "s", "cwd": self.path, "model": "m",
                   "permission_mode": "default", "turn_id": "t", "transcript_path": transcript}
        if event_name == "UserPromptSubmit":
            payload["prompt"] = "hi"
        else:
            payload.update(tool_name="Bash", tool_input={"command": "ls"}, tool_use_id="u")
        done = subprocess.run([sys.executable, SCRIPT, "hook", event_name], input=json.dumps(payload),
                              capture_output=True, text=True, env=self.env(**env), timeout=60)
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout) if done.stdout.strip() else None

    def cli(self, *args, **env):
        return subprocess.run([sys.executable, SCRIPT, *args], capture_output=True, text=True,
                              env=self.env(**env), timeout=60)

    def server_reads(self):
        try:
            with open(self.log) as handle:
                return len(handle.readlines())
        except FileNotFoundError:
            return 0

    def server(self, used, resets, credits=0):
        self.limits = {"rateLimits": {"limitId": "codex", "primary": {"usedPercent": used, "windowDurationMins": 10080,
                                                                     "resetsAt": resets}, "secondary": None},
                       "rateLimitsByLimitId": None, "rateLimitResetCredits": {"availableCount": credits, "credits": None}}


@pytest.fixture
def home(tmp_path):
    return Home(tmp_path)


RESETS = int(NOW + 3 * 24 * H)  # the current week began four days ago


def test_no_usage_lets_everything_through(home):
    assert home.hook() is None
    assert home.hook("PreToolUse") is None
    assert home.server_reads() == 0


def test_budgets_count_weekly_percent_spent_in_sliding_windows(home):
    # 10% before the last day, then 4% between 24h and 5h ago, then 5% in the last 5 hours.
    home.write([(30, 10, RESETS), (20, 14, RESETS), (4, 16, RESETS), (1, 19, RESETS)])
    verdict = q.Guard(home.path).check(NOW, refresh="never")
    used = {w.key: w.used for w in verdict.windows}
    assert used == {"five_hour": 5, "day": 9, "week": 19}
    assert not verdict.blocked
    assert home.hook() is None


def test_the_5_hour_budget_refuses_prompts_and_tools_until_usage_slides_out(home):
    home.write([(30, 8, RESETS), (6, 10, RESETS), (4, 12, RESETS), (1, 19, RESETS)])
    home.server(19, RESETS, credits=2)
    blocked = home.hook()
    assert blocked["decision"] == "block"
    reason = blocked["reason"]
    assert "5-hour budget is used up: 9% of the weekly quota in the last 5 hours (limit 8%)" in reason
    # 12% (4h ago) is above 19 - 8, so the window frees once that reading is 5 hours old.
    assert q.moment(NOW + 1 * H, NOW) in reason
    assert "2 banked resets available" in reason and "CODEX_QUOTA_GUARD=off" in reason
    denied = home.hook("PreToolUse")["hookSpecificOutput"]
    assert denied["hookEventName"] == "PreToolUse" and denied["permissionDecision"] == "deny"
    assert "Do not call any more tools" in denied["permissionDecisionReason"]
    assert home.server_reads() == 1  # the second refusal within a minute reuses the server read


def test_the_day_budget(home):
    home.write([(30, 11, RESETS), (12, 20, RESETS), (8, 26, RESETS)])
    home.server(26, RESETS)
    reason = home.hook()["reason"]
    assert "1-day budget is used up: 15% of the weekly quota in the last 24 hours (limit 15%)" in reason
    assert "5-hour" not in reason
    assert q.moment(NOW + 12 * H, NOW) in reason  # 20% (12h ago) is above 26 - 15


def test_the_week_budget_holds_until_the_official_reset(home):
    home.cli("set", "week=60", "day=off", "five_hour=off")
    home.write([(50, 30, RESETS), (40, 61, RESETS)])
    home.server(61, RESETS)
    reason = home.hook()["reason"]
    assert "weekly budget is used up: 61% of the weekly quota this week (limit 60%)" in reason
    assert q.moment(RESETS, NOW) in reason


def test_a_banked_or_global_reset_is_seen_at_the_server_before_refusing(home):
    home.write([(3, 10, RESETS), (1, 30, RESETS)])
    home.server(30, RESETS)
    assert home.hook()["decision"] == "block"
    assert home.server_reads() == 1
    # The reset happened elsewhere (a banked reset credit, or one for everyone): the week restarts.
    home.server(0, int(NOW + WEEK - 10))
    assert home.hook(CODEX_QUOTA_GUARD_NOW=str(NOW + 30))["decision"] == "block"  # read a moment ago
    assert home.hook(CODEX_QUOTA_GUARD_NOW=str(NOW + 61)) is None
    assert home.server_reads() == 2
    assert home.hook("PreToolUse", CODEX_QUOTA_GUARD_NOW=str(NOW + 62)) is None


def test_a_failed_server_read_is_retried_once(home):
    home.write([(1, 30, RESETS)])
    assert home.hook()["decision"] == "block"
    assert home.server_reads() == 2


def test_windows_never_reach_back_past_a_reset(home):
    new_resets = int(NOW - 2 * H + WEEK)  # a reset two hours ago started a new week
    home.write([(20, 40, RESETS), (3, 50, RESETS), (1.5, 1, new_resets), (0.5, 6, new_resets)])
    verdict = q.Guard(home.path).check(NOW, refresh="never")
    assert {w.key: w.used for w in verdict.windows} == {"five_hour": 6, "day": 6, "week": 6}
    assert verdict.week.start == new_resets - WEEK


def test_a_sharp_fall_without_a_new_reset_time_is_a_reset(home):
    home.write([(10, 40, RESETS), (3, 45, RESETS), (2, 0, RESETS), (1, 3, RESETS)])
    verdict = q.Guard(home.path).check(NOW, refresh="never")
    assert {w.key: w.used for w in verdict.windows} == {"five_hour": 3, "day": 3, "week": 3}


def test_late_or_out_of_order_readings_do_not_look_like_resets(home):
    # Two sessions: one wrote an older reading after the other's newer one.
    home.write([(5.5, 20, RESETS), (2, 27, RESETS), (1.9, 23, RESETS)], name="a")
    # A reading from the previous week, recorded late.
    home.write([(1.5, 80, RESETS - WEEK)], name="b")
    verdict = q.Guard(home.path).check(NOW, refresh="never")
    assert {w.key: w.used for w in verdict.windows} == {"five_hour": 7, "day": 27, "week": 27}


def test_an_ended_week_starts_fresh(home):
    home.write([(30, 10, int(NOW - H)), (2, 99, int(NOW - H))])
    assert home.hook() is None
    assert home.server_reads() == 0


def test_readings_are_shared_by_every_session_and_read_incrementally(home):
    first = home.write([(4, 10, RESETS)], name="one")
    second = home.write([(3, 12, RESETS)], name="two", partial=(2, 40, RESETS))
    guard = q.Guard(home.path)
    verdict = guard.check(NOW, refresh="never")
    assert verdict.week.used == 12  # the half-written line waits
    state = json.load(open(guard.state_path))
    assert set(state["files"]) == {first, second}
    with open(second, "a") as handle:  # finish the line: now it counts
        handle.write(json.dumps(event(NOW - 2 * H, snapshot(40, RESETS)))[40:] + "\n")
    assert guard.check(NOW, refresh="never").week.used == 40


def test_the_sessions_own_transcript_counts_even_outside_recent_folders(home):
    old = home.write([(2, 30, RESETS)], name="resumed", day=NOW - 20 * 24 * H)
    assert q.Guard(home.path).check(NOW, refresh="never").week is None
    assert home.hook(transcript=old, CODEX_QUOTA_GUARD_NOW=str(NOW)) is not None  # 30% in 5 hours > 8%


def test_other_limits_and_short_windows_are_ignored_and_weekly_secondary_is_used(home):
    plus = snapshot(70, int(NOW + H), minutes=300, secondary={"used_percent": 12, "window_minutes": 10080, "resets_at": RESETS})
    spark = snapshot(90, RESETS, limit_id="codex_bengalfox")
    home.write([(1, plus), (0.5, spark)])
    verdict = q.Guard(home.path).check(NOW, refresh="never")
    assert verdict.week.used == 12 and verdict.week.resets_at == RESETS


def test_only_the_logged_in_accounts_usage_counts(home):
    home.write([(2, 10, RESETS)], name="mine")
    other_resets = int(NOW + 5 * 24 * H)
    home.write([(1, 60, other_resets), (0.5, 64, other_resets)], name="theirs", account=OTHER)
    verdict = q.Guard(home.path).check(NOW, refresh="never")
    assert verdict.week.used == 10 and verdict.week.resets_at == RESETS
    assert "Sessions not of this account (other accounts, API keys), not counted: 1" in home.cli("status").stdout
    # Before refusing, the guard asks the server, which answers for the logged-in account.
    home.server(12, RESETS)
    assert home.hook()["decision"] == "block"  # 12% in the last 5 hours
    assert q.Guard(home.path).check(NOW, refresh="never").week.used == 12
    # Log in to the other account: its sessions count, and the server reading taken for ours does not.
    home.login(OTHER)
    verdict = q.Guard(home.path).check(NOW, refresh="never")
    assert verdict.week.used == 64 and verdict.week.resets_at == other_resets
    assert verdict.credits is None


def test_sessions_that_name_no_creator_never_count(home):
    # API-key sessions are account-scoped but name no creator account.
    home.write([(1, 3, RESETS)], name="mine")
    home.write([(0.8, 90, RESETS), (0.5, 95, RESETS)], name="api", account=NO_CREATOR)
    assert q.Guard(home.path).check(NOW, refresh="never").week.used == 3
    assert home.hook() is None
    assert "not counted: 1" in home.cli("status").stdout
    os.remove(os.path.join(home.path, "auth.json"))
    assert q.Guard(home.path).check(NOW, refresh="never").week.used == 3


def test_an_api_key_login_spends_no_quota_and_is_never_limited(home):
    home.write([(1, 30, RESETS)], name="mine")
    home.write([(0.5, 95, RESETS)], name="api", account=NO_CREATOR)
    with open(os.path.join(home.path, "auth.json"), "w") as handle:
        json.dump({"auth_mode": "apikey", "OPENAI_API_KEY": "sk-test", "tokens": None}, handle)
    home.server(30, RESETS)
    assert home.hook() is None and home.hook("PreToolUse") is None
    out = home.cli("status", "--refresh").stdout
    assert "Logged in with an API key" in out and "not counted: 2" in out
    assert home.server_reads() == 0


def test_without_a_login_in_auth_json_the_latest_sessions_account_counts(home):
    # Credentials kept in the system keyring leave no auth.json.
    os.remove(os.path.join(home.path, "auth.json"))
    assert "nothing counted" in home.cli("status").stdout
    home.write([(3, 20, RESETS)], name="mine")
    other_resets = int(NOW + 5 * 24 * H)
    home.write([(2, 50, other_resets)], name="theirs", account=OTHER)
    home.write([(1, 70, RESETS)], name="api", account=NO_CREATOR)
    verdict = q.Guard(home.path).check(NOW, refresh="never")
    assert verdict.week.used == 50 and verdict.week.resets_at == other_resets
    home.write([(0.5, 25, RESETS)], name="mine-again")
    assert q.Guard(home.path).check(NOW, refresh="never").week.used == 25
    assert "counting the account of the latest session" in home.cli("status").stdout


def test_a_failing_server_read_keeps_the_local_verdict(home):
    home.write([(1, 30, RESETS)])
    blocked = home.hook()
    assert blocked["decision"] == "block"
    assert home.cli("status").stdout.count("used up") == 2  # 5-hour and 1-day


def test_switches(home):
    home.write([(1, 30, RESETS)])
    assert home.hook(CODEX_QUOTA_GUARD="off") is None
    out = home.cli("off")
    assert out.returncode == 0 and ": OFF" in out.stdout
    assert home.hook() is None
    home.cli("on")
    assert home.hook() is not None
    home.cli("set", "5h=40", "1d=40%")
    assert home.hook() is None
    assert json.load(open(os.path.join(home.path, "quota-guard", "config.json")))["budgets"] == \
        {"five_hour": 40, "day": 40, "week": 100}
    bad = home.cli("set", "hour=3")
    assert bad.returncode == 1 and "five_hour=N" in bad.stderr
    assert home.cli("set", "day=150").returncode == 1
    home.cli("set", "day=0", "week=off")
    assert json.load(open(os.path.join(home.path, "quota-guard", "config.json")))["budgets"] == \
        {"five_hour": 40, "day": None, "week": None}
    assert "no limit: 1-day, weekly" in home.cli("status").stdout


def test_status_can_ask_the_server(home):
    home.server(37, RESETS, credits=1)
    out = home.cli("status", "--refresh")
    assert out.returncode == 0, out.stderr
    assert "Weekly quota: 37% used" in out.stdout and "Banked resets available: 1" in out.stdout
    assert home.server_reads() == 1
    assert home.cli("status").stdout.count("used up") == 2  # 37% arrived just now: 5-hour and day


def test_defaults_limit_the_day_to_25_and_the_week_to_70_percent(home):
    home.config(None)
    assert q.Guard(home.path).config()["budgets"] == {"five_hour": None, "day": 25, "week": 70}
    home.write([(30, 40, RESETS), (4, 60, RESETS), (1, 64, RESETS)])  # 24% in a day, 24% in 5 hours
    assert home.hook() is None
    assert "no limit: 5-hour" in home.cli("status").stdout
    home.write([(0.5, 65, RESETS)], name="b")
    reason = home.hook()["reason"]
    assert "1-day budget is used up: 25% of the weekly quota in the last 24 hours (limit 25%)" in reason
    home.write([(0.2, 71, RESETS)], name="c")
    reason = home.hook(CODEX_QUOTA_GUARD_NOW=str(NOW + 61))["reason"]
    assert "weekly budget is used up: 71% of the weekly quota this week (limit 70%)" in reason


def test_a_broken_guard_never_breaks_codex(home):
    with open(os.path.join(home.path, "quota-guard", "config.json"), "w") as handle:
        handle.write("{not json")
    assert "could not check usage" in home.hook()["systemMessage"]
    assert home.hook("PreToolUse") is None


def test_the_plugin_hook_command_runs_the_bundled_script(home):
    hooks = json.load(open(os.path.join(PLUGIN, "hooks", "hooks.json")))["hooks"]
    assert set(hooks) == {"UserPromptSubmit", "PreToolUse"}
    command = hooks["UserPromptSubmit"][0]["hooks"][0]["command"]
    home.write([(1, 30, RESETS)])
    payload = json.dumps({"hook_event_name": "UserPromptSubmit", "transcript_path": None})
    env = home.env(CLAUDE_PLUGIN_ROOT=PLUGIN, PATH="/usr/bin:/bin")
    done = subprocess.run(["sh", "-c", command], input=payload, capture_output=True, text=True, env=env, timeout=60)
    assert json.loads(done.stdout)["decision"] == "block"
    env.pop("CLAUDE_PLUGIN_ROOT")
    done = subprocess.run(["sh", "-c", command], input=payload, capture_output=True, text=True, env=env, timeout=60)
    assert done.returncode == 0 and done.stdout == ""  # nowhere to find the guard: stay out of the way


def test_runs_on_python_3_9():
    with open(SCRIPT) as handle:
        ast.parse(handle.read(), feature_version=(3, 9))


def test_parse_time():
    assert q.parse_time("2026-12-08T13:34:52.832Z") == pytest.approx(1796736892.832)
    assert q.parse_time("2026-12-08T22:34:52+09:00") == 1796736892
    assert q.parse_time("yesterday") is None


def test_timegm_matches_the_calendar_module():
    import calendar
    import random
    rng = random.Random(7)
    for _ in range(2000):
        fields = (rng.randint(1970, 2200), rng.randint(1, 12), rng.randint(1, 28), rng.randint(0, 23),
                  rng.randint(0, 59), rng.randint(0, 59))
        assert q.timegm(*fields) == calendar.timegm(fields + (0, 0, 0))
    for year in (2000, 2024, 2100):
        assert q.timegm(year, 2, 29 if year != 2100 else 28, 12, 0, 0) == calendar.timegm((year, 2, 29 if year != 2100 else 28, 12, 0, 0, 0, 0, 0))
        assert q.timegm(year, 3, 1, 0, 0, 0) == calendar.timegm((year, 3, 1, 0, 0, 0, 0, 0, 0))


def test_a_hook_loads_only_what_a_check_needs_and_writes_only_changes(home):
    home.write([(1, 3, RESETS)])
    code = ("import sys; sys.path.insert(0, %r); sys.argv = ['codex-quota', 'hook', 'PreToolUse']\n"
            "import codex_quota; codex_quota.main()\n"
            "heavy = [m for m in ('argparse', 'typing', 'calendar', 'subprocess', 'selectors', 'shutil') if m in sys.modules]\n"
            "sys.stderr.write(','.join(heavy))" % os.path.dirname(SCRIPT))
    run = lambda: subprocess.run([sys.executable, "-I", "-S", "-c", code], input="{}", capture_output=True,
                                 text=True, env=home.env(), timeout=60)
    done = run()
    assert done.returncode == 0 and done.stdout == "" and done.stderr == ""
    state = os.path.join(home.path, "quota-guard", "state.json")
    before = os.stat(state)
    assert run().stderr == ""
    after = os.stat(state)
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)  # nothing new: no write
    home.write([(0.5, 4, RESETS)], name="b")
    run()
    assert os.stat(state).st_ino != before.st_ino  # a new reading: written (replaced)
