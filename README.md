# codex-quota-guard

Keep Codex within shares of the weekly quota that you choose, so the week's quota is not gone
before the week is.

Budgets are percentages of the account's weekly Codex quota:

| Window | Default | Counts |
|---|---|---|
| 5-hour | none | weekly quota used in the last 5 hours (sliding) |
| 1-day | 25% | weekly quota used in the last 24 hours (sliding) |
| week | 70% | the official week's usage, so a reserve is kept |

- **One budget per Codex home, not per session.** Every session of a home (`$CODEX_HOME`, by
  default `~/.codex`) counts against the same budgets: the TUI, `codex exec`, and app-server
  clients such as codex-subagent. They share one state file under a file lock.
- **Only the logged-in account counts.** The guard judges the usage of the account the home is
  logged in to (`tokens.account_id` in `auth.json`; of the rest only `auth_mode` is looked at). A
  session counts only when its rollout names that account as its creator
  (`creator_account_id`): sessions of other accounts and API-key sessions, which name no creator,
  are left out. An API-key login spends no subscription quota and is never limited. Without a
  login in `auth.json` (credentials in the system keyring), the latest session's account
  counts. The server's usage report names no account, but it is always the logged-in one's.
- **Windows follow the official resets.** The week is Codex's own (it ends at the reset time Codex
  reports), and the 5-hour and 1-day windows never reach back past the latest official reset. That
  covers the weekly rollover, a reset for everyone, and a banked reset credit
  (`account/rateLimitResetCredit/consume`). A reset shows as a new reset time, or as usage
  falling sharply.
- **Nothing is refused on stale numbers.** Before it refuses a prompt or a tool call, the guard
  asks the Codex server for current usage, at most once a minute. So a reset made elsewhere
  unblocks the next prompt.

Usage comes from the home's rollouts: every model response records the account's rate limits, so
the guard reads them as they appear and keeps only the readings that matter. When a budget is used
up:

- **`UserPromptSubmit` blocks the prompt.** It says which budget is used up, when usage frees up,
  and how many banked resets are left.
- **`PreToolUse` refuses tool calls in a running turn.** It tells the agent to end its turn,
  because Codex hooks cannot end a turn themselves.

## Install

Linux or macOS, Python 3.9+ as `python3` (the system one will do), and a Codex with plugin
hooks (tested with 0.174):

```bash
git clone https://github.com/ruru25254649/codex-quota-guard ~/src/codex-quota-guard
codex plugin marketplace add ~/src/codex-quota-guard
codex plugin add codex-quota-guard@codex-quota-guard
ln -s ~/src/codex-quota-guard/bin/codex-quota ~/.local/bin/codex-quota   # the CLI, optional
```

Then trust the two hooks in Codex with `/hooks`. Codex runs no plugin hook you have not
trusted. To guard another Codex home, run the two `codex plugin` commands with
`CODEX_HOME=<that home>` set.

## Use

```bash
codex-quota status              # usage against each budget
codex-quota status --refresh    # ask the Codex server first
codex-quota set five_hour=8 day=20 week=90
codex-quota set five_hour=off   # no 5-hour limit (the default)
codex-quota off                 # stop enforcing; `on` to resume
CODEX_QUOTA_GUARD=off codex     # one session without the guard
```

`--home DIR` picks a Codex home. The settings live in `$CODEX_HOME/quota-guard/config.json` and
the readings in `state.json` next to it.

## Cost

Every prompt and tool call of every session runs the hook, so it is kept small. A check takes
about 25 ms, nearly all of it Python starting up. The check itself is a fraction of a
millisecond: it reads only what the rollouts gained since the last check, imports only `json`,
loads cached bytecode, and writes its state only when something changed. Asking the server
(about 1.5 s) happens only before refusing, at most once a minute.

## Limits

- Codex reports usage in whole percents, so budgets are checked to the percent.
- Usage counts once a response reports it. The request that crosses a budget still finishes; the
  next tool call or prompt is refused.
- Only the weekly window of the `codex` limit is guarded. On plans that also have an official
  5-hour window, Codex enforces that one as usual.
