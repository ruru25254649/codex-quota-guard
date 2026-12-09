#!/usr/bin/env python3
"""codex-quota-guard: keep Codex inside shares of the weekly quota that you choose.

Budgets are percentages of the account's weekly Codex quota, checked over three windows: the
official week itself, and sliding 5-hour and 1-day windows that never reach back past the latest
official reset (the natural weekly rollover, a reset for everyone, or a banked reset credit).
All sessions of one Codex home share them. Usage readings come from the home's rollouts (every
model response records the account's rate limits) and, before anything is refused, from the
Codex server itself, so a reset that happened elsewhere is seen at once. Only sessions of the
account the home is logged in to count: a rollout names its creator account, the server does not.

Python 3.9+, standard library only; Linux and macOS.
"""
from __future__ import annotations

# A hook runs before every prompt and tool call of every session, so only what a check needs is
# imported up front (json, which brings re); the CLI, the server read and typing load lazily.
import errno
import fcntl
import json
import os
import re
import sys
import time

if False:  # for type checkers only: annotations are never evaluated (PEP 563)
    from typing import Any, Dict, List, Optional, Tuple
    Reading = List[Any]

VERSION = "0.2.1"

# (config key, span in seconds or None for the official week, label)
WINDOWS = (("five_hour", 5 * 3600, "5-hour"), ("day", 24 * 3600, "1-day"), ("week", None, "weekly"))
DEFAULT_BUDGETS: Dict[str, Optional[float]] = {"five_hour": None, "day": 25, "week": 70}  # None: no limit
HISTORY = 9 * 24 * 3600   # readings and rollouts older than this cannot matter
RESET_SLACK = 120         # resets_at values this close belong to the same week
DROP = 5                  # a fall in used percent beyond this (and to half or less) is a reset
SERVER_EVERY = 60         # least seconds between server reads made to confirm a refusal
SERVER_TIMEOUT = 12       # seconds for one server read; two attempts at most
LOCK_WAIT = 30            # a server read under the lock takes ~1-2 s, at worst ~25 s
OFF_WORDS = ("off", "0", "false", "no", "disable", "disabled")

# A reading: [time, used percent, resets_at or None, window seconds, source "r"/"s", account id or None]
STATE_VERSION = 2
API_KEY = "(api key)"  # the account of an API-key login, which spends no subscription quota


class GuardError(Exception):
    pass


def current_time() -> float:
    forced = os.environ.get("CODEX_QUOTA_GUARD_NOW")
    return float(forced) if forced else time.time()


def codex_home(path: Optional[str] = None) -> str:
    return os.path.abspath(os.path.expanduser(path or os.environ.get("CODEX_HOME") or "~/.codex"))


def logged_in_account(home: str) -> Optional[str]:
    """The ChatGPT account the home is logged in to (`tokens.account_id` of auth.json), API_KEY
    for an API-key login, None when unknown. Nothing else of auth.json is looked at."""
    try:
        with open(os.path.join(home, "auth.json")) as handle:
            auth = json.load(handle)
        tokens, mode = auth.get("tokens"), auth.get("auth_mode")
    except (OSError, ValueError, AttributeError):
        return None
    account = tokens.get("account_id") if isinstance(tokens, dict) else None
    if isinstance(account, str) and account:
        return account
    if isinstance(mode, str) and mode.lower().replace("_", "") == "apikey":
        return API_KEY
    return None


def of_account(readings: List[Reading], account: Optional[str]) -> List[Reading]:
    """The readings of one account. A session counts only when it names its creator account and
    that is `account`: API-key sessions name none. Server readings carry the account asked about;
    none are taken for an API-key login, which spends no subscription quota."""
    return [r for r in readings if r[5] is not None and r[5] == account]


def latest_creator(readings: List[Reading]) -> Optional[str]:
    """The account of the latest session that names one: the best guess for a home whose login
    is not in auth.json (credentials kept in the system keyring)."""
    for reading in reversed(readings):
        if reading[5] is not None and reading[5] != API_KEY:
            return reading[5]
    return None


# ---------------------------------------------------------------- readings

_STAMP = re.compile(r"(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)(\.\d+)?(Z|[+-]\d\d:?\d\d)?$")


def timegm(year: int, month: int, day: int, hour: int, minute: int, second: int) -> int:
    """calendar.timegm without importing calendar: days from the civil date (H. Hinnant)."""
    year -= month <= 2
    era = year // 400
    of_era = year - era * 400
    of_year = (153 * (month + (-3 if month > 2 else 9)) + 2) // 5 + day - 1
    days = era * 146097 + of_era * 365 + of_era // 4 - of_era // 100 + of_year - 719468
    return days * 86400 + hour * 3600 + minute * 60 + second


def parse_time(text: Any) -> Optional[float]:
    match = _STAMP.match(text) if isinstance(text, str) else None
    if not match:
        return None
    fields = [int(g) for g in match.groups()[:6]]
    seconds = timegm(*fields)
    seconds += float(match.group(7) or 0)
    zone = match.group(8)
    if zone and zone != "Z":
        digits = zone[1:].replace(":", "")
        offset = int(digits[:2]) * 3600 + int(digits[2:]) * 60
        seconds -= offset if zone[0] == "+" else -offset
    return seconds


def weekly(snapshot: Any) -> Optional[Tuple[float, Optional[int], int]]:
    """(used percent, resets_at, window seconds) of a rate-limit snapshot's weekly window.

    Takes rollout (snake_case) and app-server (camelCase) snapshots alike; only the `codex` limit
    counts, and only a window longer than a day (the weekly one; a 5-hour window is ignored).
    """
    if not isinstance(snapshot, dict):
        return None
    if snapshot.get("limit_id", snapshot.get("limitId")) not in (None, "codex"):
        return None
    best = None
    for key in ("primary", "secondary"):
        window = snapshot.get(key)
        if not isinstance(window, dict):
            continue
        minutes = window.get("window_minutes", window.get("windowDurationMins"))
        used = window.get("used_percent", window.get("usedPercent"))
        resets = window.get("resets_at", window.get("resetsAt"))
        if not isinstance(minutes, (int, float)) or not isinstance(used, (int, float)):
            continue
        if best is None or minutes * 60 > best[2]:
            best = (float(used), int(resets) if isinstance(resets, (int, float)) else None, int(minutes * 60))
    if best is None or best[2] <= 24 * 3600:
        return None
    return best


class Week:
    """One official week: from its start (or the reset that began it) to `resets_at`."""

    def __init__(self, start: float, resets_at: Optional[int], window: int):
        self.start = start
        self.resets_at = resets_at
        self.window = window
        self.points: List[Tuple[float, float, Reading]] = []  # (time, running max used, reading)

    @property
    def used(self) -> float:
        return self.points[-1][1] if self.points else 0.0

    def used_at(self, moment: float) -> float:
        if moment < self.start:
            return 0.0
        found = 0.0
        for at, used, _ in self.points:
            if at > moment:
                break
            found = used
        return found


def weeks(readings: List[Reading]) -> List[Week]:
    """Split readings into official weeks. A new week begins when `resets_at` moves later (the
    natural rollover, a reset for everyone, a banked reset) or usage falls sharply; readings
    from an earlier week recorded late are dropped. Within a week usage only grows."""
    found: List[Week] = []
    for reading in sorted(readings, key=lambda r: r[0]):
        at, used, resets, window = reading[0], float(reading[1]), reading[2], int(reading[3])
        week = found[-1] if found else None
        if week and resets is not None and week.resets_at is not None and resets < week.resets_at - RESET_SLACK:
            continue
        new = week is None
        if week is not None:
            if resets is not None and week.resets_at is not None and resets > week.resets_at + RESET_SLACK:
                new = True
            elif used + DROP < week.used and used <= week.used / 2:
                new = True
        if new:
            start = float(resets - window) if resets is not None else at
            if week is not None and week.points:
                start = max(start, week.points[-1][0])
            week = Week(min(start, at), resets, window)
            found.append(week)
        assert week is not None
        if week.resets_at is None and resets is not None:
            week.resets_at = resets
        if not week.points or used > week.used:
            week.points.append((at, used, reading))
    return found


def compact(readings: List[Reading], now: float) -> List[Reading]:
    """Keep only the readings that matter, account by account: each week's first reading and
    every rise in usage."""
    accounts: Dict[Optional[str], List[Reading]] = {}
    for reading in readings:
        if reading[0] >= now - HISTORY:
            accounts.setdefault(reading[5], []).append(reading)
    kept = [point[2] for group in accounts.values() for week in weeks(group) for point in week.points]
    return sorted(kept, key=lambda r: r[0])


# ---------------------------------------------------------------- verdicts

class Window:
    def __init__(self, key: str, label: str, budget: float, used: float, frees_at: Optional[float]):
        self.key, self.label, self.budget, self.used, self.frees_at = key, label, budget, used, frees_at

    @property
    def exceeded(self) -> bool:
        return self.used >= self.budget


class Verdict:
    def __init__(self, windows: List[Window], week: Optional[Week], last_reading: Optional[float]):
        self.windows = windows
        self.week = week
        self.last_reading = last_reading
        self.credits: Optional[int] = None
        self.server_error: Optional[str] = None
        self.other_sessions = 0
        self.account: Optional[str] = None
        self.inferred = False

    @property
    def exceeded(self) -> List[Window]:
        return [w for w in self.windows if w.exceeded]

    @property
    def blocked(self) -> bool:
        return bool(self.exceeded)

    @property
    def frees_at(self) -> Optional[float]:
        times = [w.frees_at for w in self.exceeded]
        return None if None in times or not times else max(t for t in times if t is not None)


def evaluate(readings: List[Reading], budgets: Dict[str, Any], now: float, account: Optional[str]) -> Verdict:
    readings = of_account(readings, account)
    found = weeks(readings)
    week = found[-1] if found else None
    if week is not None and week.resets_at is not None and now >= week.resets_at:
        week = None  # that week is over; the next one starts with the next request
    windows = []
    for key, span, label in WINDOWS:
        budget = budgets.get(key)
        if not budget:
            continue
        if week is None:
            windows.append(Window(key, label, budget, 0.0, None))
            continue
        if span is None:
            windows.append(Window(key, label, budget, week.used, week.resets_at))
            continue
        used = week.used - week.used_at(now - span)
        frees_at = None
        for at, total, _ in week.points:
            if total > week.used - budget:
                frees_at = at + span
                break
        if frees_at is not None and week.resets_at is not None:
            frees_at = min(frees_at, float(week.resets_at))
        windows.append(Window(key, label, budget, used, frees_at))
    last = max((r[0] for r in readings), default=None)
    return Verdict(windows, week, last)


def number(value: float) -> str:
    return f"{value:.0f}" if float(value).is_integer() else f"{value:.1f}"


def clock(at: Optional[float], now: float) -> str:
    if at is None:
        return "unknown"
    if time.localtime(at)[:3] == time.localtime(now)[:3]:
        return time.strftime("%H:%M", time.localtime(at))
    return time.strftime("%a %m-%d %H:%M", time.localtime(at))


def moment(at: Optional[float], now: float) -> str:
    return "when the week resets" if at is None else "at " + clock(at, now)


def spent(window: Window) -> str:
    where = "this week" if window.key == "week" else f"in the last {'5 hours' if window.key == 'five_hour' else '24 hours'}"
    return f"{number(window.used)}% of the weekly quota {where} (limit {number(window.budget)}%)"


def user_message(verdict: Verdict, home: str, now: float) -> str:
    parts = [f"the {w.label} budget is used up: {spent(w)}" for w in verdict.exceeded]
    text = f"Codex quota guard ({home}): " + "; ".join(parts) + f". Usage frees up {moment(verdict.frees_at, now)}."
    if verdict.week is not None and not any(w.key == "week" for w in verdict.exceeded):
        text += f" Weekly quota {number(verdict.week.used)}% used, resets {moment(verdict.week.resets_at, now)}."
    if verdict.credits:
        text += f" {verdict.credits} banked reset{'s' if verdict.credits != 1 else ''} available."
    text += " To go on anyway: `codex-quota set day=N` (or five_hour/week), `codex-quota off`, or run Codex with CODEX_QUOTA_GUARD=off."
    return text


def agent_message(verdict: Verdict, now: float) -> str:
    parts = [f"the {w.label} budget ({spent(w)})" for w in verdict.exceeded]
    return ("Codex quota guard: " + "; ".join(parts) + " is used up for this Codex account. Do not call any more "
            "tools. End your turn now and tell the user the quota guard stopped you; usage frees up "
            f"{moment(verdict.frees_at, now)}.")


# ---------------------------------------------------------------- server

def find_codex() -> str:
    import shutil
    candidates = [os.environ.get("CODEX_QUOTA_GUARD_CODEX"), shutil.which("codex"), "~/.local/bin/codex",
                  "/opt/homebrew/bin/codex", "/usr/local/bin/codex"]
    for candidate in candidates:
        if candidate:
            path = os.path.expanduser(candidate)
            if os.path.isfile(path) and os.access(path, os.X_OK):
                return path
    raise GuardError("the codex command was not found (set CODEX_QUOTA_GUARD_CODEX)")


def read_server_once(codex: str, home: str, timeout: float) -> Dict[str, Any]:
    import selectors
    import subprocess
    process = subprocess.Popen([codex, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, env=dict(os.environ, CODEX_HOME=home))
    assert process.stdin is not None and process.stdout is not None
    try:
        requests = [
            {"id": 1, "method": "initialize",
             "params": {"clientInfo": {"name": "codex-quota-guard", "title": None, "version": VERSION}}},
            {"method": "initialized"},
            {"id": 2, "method": "account/rateLimits/read", "params": {"excludeResetCreditDetails": True}},
        ]
        process.stdin.write("".join(json.dumps(r) + "\n" for r in requests).encode())
        process.stdin.flush()
        deadline = time.monotonic() + timeout
        selector = selectors.DefaultSelector()
        selector.register(process.stdout, selectors.EVENT_READ)
        buffered = b""
        while True:
            left = deadline - time.monotonic()
            if left <= 0 or not selector.select(left):
                raise GuardError("the Codex server did not report usage in time")
            chunk = os.read(process.stdout.fileno(), 65536)
            if not chunk:
                raise GuardError("the Codex app-server exited before reporting usage")
            buffered += chunk
            while b"\n" in buffered:
                line, buffered = buffered.split(b"\n", 1)
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if isinstance(message, dict) and message.get("id") == 2:
                    if "error" in message:
                        error = message["error"]
                        raise GuardError(f"the Codex server refused the usage read: {error.get('message', error) if isinstance(error, dict) else error}")
                    result = message.get("result")
                    if not isinstance(result, dict):
                        raise GuardError("the Codex server sent no usage")
                    return result
    finally:
        try:
            process.stdin.close()
        except OSError:
            pass
        process.terminate()
        try:
            process.wait(3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def read_server(home: str) -> Dict[str, Any]:
    codex = find_codex()
    error: Optional[Exception] = None
    for attempt in range(2):
        try:
            return read_server_once(codex, home, SERVER_TIMEOUT)
        except (GuardError, OSError) as failure:
            error = failure
            if attempt == 0:
                time.sleep(1)
    raise GuardError(str(error))


# ---------------------------------------------------------------- the guard

class Locked:
    def __init__(self, path: str):
        self.path = path
        self.fd = -1

    def __enter__(self) -> "Locked":
        self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        deadline = time.monotonic() + LOCK_WAIT
        while True:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except OSError as failure:
                if failure.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                    os.close(self.fd)
                    raise
                if time.monotonic() > deadline:
                    os.close(self.fd)
                    raise GuardError("the quota-guard state stayed locked")
                time.sleep(0.05)

    def __exit__(self, *_: Any) -> None:
        os.close(self.fd)


class Guard:
    def __init__(self, home: str):
        self.home = home
        self.dir = os.path.join(home, "quota-guard")
        self.config_path = os.path.join(self.dir, "config.json")
        self.state_path = os.path.join(self.dir, "state.json")

    # config
    def config(self) -> Dict[str, Any]:
        try:
            with open(self.config_path) as handle:
                stored = json.load(handle)
        except FileNotFoundError:
            stored = {}
        except ValueError as failure:
            raise GuardError(f"{self.config_path} is not valid JSON: {failure}")
        budgets = dict(DEFAULT_BUDGETS)
        budgets.update({k: v for k, v in (stored.get("budgets") or {}).items() if k in DEFAULT_BUDGETS})
        return {"enabled": stored.get("enabled", True) is not False, "budgets": budgets}

    def save_config(self, config: Dict[str, Any]) -> None:
        os.makedirs(self.dir, exist_ok=True)
        self._write(self.config_path, config)

    # state
    def _load_state(self) -> Dict[str, Any]:
        try:
            with open(self.state_path) as handle:
                state = json.load(handle)
            if isinstance(state, dict) and state.get("version") == STATE_VERSION:
                return state
        except (FileNotFoundError, ValueError):
            pass
        return {"version": STATE_VERSION, "files": {}, "readings": [], "server": {}}

    def _write(self, path: str, data: Dict[str, Any]) -> None:
        temporary = f"{path}.{os.getpid()}.tmp"
        with open(temporary, "w") as handle:
            json.dump(data, handle, indent=1)
            handle.write("\n")
        os.replace(temporary, path)

    def _rollouts(self, state: Dict[str, Any], now: float, transcript: Optional[str]) -> List[str]:
        root = os.path.join(self.home, "sessions")
        oldest = time.strftime("%Y%m%d", time.localtime(now - HISTORY))
        found = set()

        def numbered(path: str) -> List[str]:
            try:
                return sorted(name for name in os.listdir(path) if name.isdigit())
            except OSError:
                return []

        for year in numbered(root):
            if year < oldest[:4]:
                continue
            for month in numbered(os.path.join(root, year)):
                if year + month.zfill(2) < oldest[:6]:
                    continue
                for day in numbered(os.path.join(root, year, month)):
                    if year + month.zfill(2) + day.zfill(2) < oldest:
                        continue
                    folder = os.path.join(root, year, month, day)
                    try:
                        names = os.listdir(folder)
                    except OSError:
                        continue
                    found.update(os.path.join(folder, n) for n in names
                                 if n.startswith("rollout-") and n.endswith(".jsonl"))
        found.update(state["files"])
        if transcript and os.path.isfile(transcript):
            found.add(os.path.abspath(transcript))
        return sorted(found)

    def _ingest(self, state: Dict[str, Any], now: float, transcript: Optional[str]) -> bool:
        """Read what the rollouts gained since last time; tell whether the state changed."""
        files: Dict[str, Dict[str, Any]] = state["files"]
        fresh: List[Reading] = []
        changed = False
        for path in self._rollouts(state, now, transcript):
            try:
                info = os.stat(path)
            except OSError:
                changed |= files.pop(path, None) is not None
                continue
            if info.st_mtime < now - HISTORY:
                changed |= files.pop(path, None) is not None
                continue
            record = files.get(path) or {}
            offset, account = int(record.get("offset", 0)), record.get("account")
            if record.get("inode") != info.st_ino or info.st_size < offset:
                offset, account = 0, None
            if info.st_size == offset and path in files:
                continue
            try:
                with open(path, "rb") as handle:
                    handle.seek(offset)
                    for line in handle:
                        if not line.endswith(b"\n"):
                            break  # still being written; read it next time
                        offset += len(line)
                        if b'"session_meta"' in line:
                            account = self._creator(line, account)
                        elif b'"token_count"' in line and b'"rate_limits"' in line:
                            reading = self._reading(line, account)
                            if reading is not None:
                                fresh.append(reading)
            except OSError:
                continue
            updated = {"offset": offset, "inode": info.st_ino, "account": account}
            if updated != record:
                files[path] = updated
                changed = True
        readings = compact(state["readings"] + fresh, now)
        if readings != state["readings"]:
            state["readings"] = readings
            changed = True
        return changed

    @staticmethod
    def _creator(line: bytes, account: Optional[str]) -> Optional[str]:
        """The account a session belongs to: `creator_account_id` of its `session_meta` line, or
        None (API-key sessions name no creator)."""
        try:
            event = json.loads(line)
        except ValueError:
            return account
        payload = event.get("payload") if isinstance(event, dict) else None
        if not isinstance(payload, dict) or event.get("type") != "session_meta":
            return account
        creator = payload.get("creator_account_id")
        return creator if isinstance(creator, str) and creator else None

    @staticmethod
    def _reading(line: bytes, account: Optional[str]) -> Optional[Reading]:
        try:
            event = json.loads(line)
        except ValueError:
            return None
        payload = event.get("payload") if isinstance(event, dict) else None
        if not isinstance(payload, dict) or payload.get("type") != "token_count":
            return None
        window = weekly(payload.get("rate_limits"))
        at = parse_time(event.get("timestamp"))
        if window is None or at is None:
            return None
        return [at, window[0], window[1], window[2], "r", account]

    def _ask_server(self, state: Dict[str, Any], now: float, account: Optional[str]) -> Tuple[Optional[int], Optional[str]]:
        server = state.setdefault("server", {})
        server.update(at=now, account=account, credits=None)
        try:
            result = read_server(self.home)
        except GuardError as failure:
            server.update(ok=False, error=str(failure))
            return None, str(failure)
        by_id = result.get("rateLimitsByLimitId") or {}
        snapshot = by_id.get("codex") if isinstance(by_id, dict) and by_id.get("codex") else result.get("rateLimits")
        window = weekly(snapshot)
        credits = (result.get("rateLimitResetCredits") or {}).get("availableCount")
        credits = credits if isinstance(credits, int) else None
        server.update(ok=True, error=None, credits=credits)
        if window is None:
            server["error"] = "the Codex server reported no weekly limit for this account"
            return credits, server["error"]
        reading = [now, window[0], window[1], window[2], "s", account]
        state["readings"] = compact(state["readings"] + [reading], now)
        return credits, None

    def check(self, now: float, transcript: Optional[str] = None, refresh: str = "if-blocked") -> Verdict:
        """Read new usage and judge it. `refresh`: "if-blocked" asks the server before refusing
        (at most once a minute), "always" asks it now, "never" stays local."""
        budgets = self.config()["budgets"]
        account = logged_in_account(self.home)
        os.makedirs(self.dir, exist_ok=True)
        with Locked(os.path.join(self.dir, "lock")):
            state = self._load_state()
            changed = self._ingest(state, now, transcript)
            inferred = account is None
            if inferred:
                account = latest_creator(state["readings"])
            verdict = evaluate(state["readings"], budgets, now, account)
            server = state.get("server") or {}
            credits = server.get("credits") if server.get("account") == account else None
            error = None
            due = now - float(server.get("at") or 0) >= SERVER_EVERY
            if account != API_KEY and (refresh == "always" or (refresh == "if-blocked" and verdict.blocked and due)):
                credits, error = self._ask_server(state, now, account)
                verdict = evaluate(state["readings"], budgets, now, account)
                changed = True
            if changed or not os.path.exists(self.state_path):
                self._write(self.state_path, state)
        verdict.credits = credits
        verdict.server_error = error
        verdict.account, verdict.inferred = account, inferred
        verdict.other_sessions = sum(1 for record in state["files"].values()
                                     if record.get("account") is None or record.get("account") != account)
        return verdict

    def status(self, now: float, refresh: bool) -> str:
        config = self.config()
        verdict = self.check(now, refresh="always" if refresh else "never")
        lines = [f"Codex quota guard for {self.home}: {'on' if config['enabled'] else 'OFF'}"]
        if os.environ.get("CODEX_QUOTA_GUARD", "").lower() in OFF_WORDS:
            lines.append("  (CODEX_QUOTA_GUARD=off in this environment: hooks started from here do not check)")
        week = verdict.week
        if verdict.account == API_KEY:
            lines.append("Logged in with an API key: no subscription quota is spent, so nothing is limited")
        elif verdict.inferred:
            lines.append("No login in auth.json: counting the account of the latest session"
                         if verdict.account else "No login in auth.json and no session names an account: nothing counted")
        elif week is None:
            lines.append("Weekly quota: no usage recorded in the current week")
        else:
            lines.append(f"Weekly quota: {number(week.used)}% used; week began "
                         f"{clock(week.start, now)}, resets {clock(week.resets_at, now)}")
        lines.append("  window   used  limit")
        for window in verdict.windows:
            state = ""
            if window.exceeded:
                state = f"  used up, frees up {moment(window.frees_at, now)}"
            lines.append(f"  {window.label:<7} {number(window.used):>4}%  {number(window.budget):>4}%{state}")
        unused = [label for key, _, label in WINDOWS if not config["budgets"].get(key)]
        if unused:
            lines.append(f"  no limit: {', '.join(unused)}")
        if verdict.last_reading is not None:
            lines.append(f"Last usage reading {clock(verdict.last_reading, now)}")
        if verdict.other_sessions:
            lines.append(f"Sessions not of this account (other accounts, API keys), not counted: {verdict.other_sessions}")
        if verdict.credits:
            lines.append(f"Banked resets available: {verdict.credits}")
        if verdict.server_error:
            lines.append(f"Server read failed: {verdict.server_error}")
        return "\n".join(lines)


# ---------------------------------------------------------------- hooks and CLI

def run_hook(event: str, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if os.environ.get("CODEX_QUOTA_GUARD", "").lower() in OFF_WORDS:
        return None
    guard = Guard(codex_home())
    if not guard.config()["enabled"]:
        return None
    now = current_time()
    transcript = payload.get("transcript_path") if isinstance(payload.get("transcript_path"), str) else None
    verdict = guard.check(now, transcript)
    if not verdict.blocked:
        return None
    if event == "UserPromptSubmit":
        return {"decision": "block", "reason": user_message(verdict, guard.home, now)}
    if event == "PreToolUse":
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                       "permissionDecisionReason": agent_message(verdict, now)}}
    return None


def hook_main(event: str) -> int:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        payload = {}
    try:
        output = run_hook(event, payload if isinstance(payload, dict) else {})
    except Exception as failure:  # never let a guard failure break Codex
        output = None
        if event == "UserPromptSubmit":
            output = {"systemMessage": f"codex-quota-guard could not check usage ({failure}); not enforced for this prompt."}
    if output:
        sys.stdout.write(json.dumps(output) + "\n")
    return 0


def parse_budget(text: str) -> Tuple[str, Optional[float]]:
    key, sep, value = text.partition("=")
    key = key.strip().replace("-", "_").replace("5h", "five_hour").replace("1d", "day").replace("7d", "week")
    if not sep or key not in DEFAULT_BUDGETS:
        raise GuardError(f"expected five_hour=N, day=N or week=N, not {text!r}")
    value = value.strip().rstrip("%")
    if value.lower() in OFF_WORDS + ("none",):
        return key, None
    try:
        amount = float(value)
    except ValueError:
        raise GuardError(f"not a percentage: {text!r}")
    if not 0 < amount <= 100:
        raise GuardError(f"a budget is a percentage of the weekly quota, above 0 and at most 100: {text!r}")
    return key, int(amount) if amount.is_integer() else amount


def main(argv: Optional[List[str]] = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) == 2 and argv[0] == "hook" and argv[1] in ("UserPromptSubmit", "PreToolUse"):
        return hook_main(argv[1])  # the hot path: no argparse
    import argparse
    parser = argparse.ArgumentParser(
        prog="codex-quota",
        description="Keep Codex within shares of the weekly quota: sliding 5-hour and 1-day windows "
                    "and the official week, for all sessions of a Codex home.")
    parser.add_argument("--home", help="Codex home (default: $CODEX_HOME or ~/.codex)")
    parser.add_argument("--version", action="version", version=VERSION)
    commands = parser.add_subparsers(dest="command")
    status = commands.add_parser("status", help="show usage against each budget (default)")
    status.add_argument("--refresh", action="store_true", help="ask the Codex server for current usage first")
    budgets = commands.add_parser("set", help="set budgets, in percent of the weekly quota")
    budgets.add_argument("budgets", nargs="+", metavar="WINDOW=PERCENT",
                         help="five_hour=8, day=15, week=100; `off` removes a window's limit")
    commands.add_parser("on", help="enforce the budgets")
    commands.add_parser("off", help="stop enforcing (usage is still read)")
    hook = commands.add_parser("hook", help="run as a Codex hook (reads the hook input on stdin)")
    hook.add_argument("event", choices=["UserPromptSubmit", "PreToolUse"])
    args = parser.parse_args(argv)

    if args.command == "hook":
        return hook_main(args.event)
    guard = Guard(codex_home(args.home))
    try:
        if not os.path.isdir(guard.home):
            raise GuardError(f"no Codex home at {guard.home}")
        if args.command in ("on", "off", "set"):
            config = guard.config()
            if args.command == "set":
                for text in args.budgets:
                    key, value = parse_budget(text)
                    config["budgets"][key] = value
            else:
                config["enabled"] = args.command == "on"
            guard.save_config(config)
        print(guard.status(current_time(), refresh=bool(getattr(args, "refresh", False))))
    except GuardError as failure:
        print(f"codex-quota: {failure}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
