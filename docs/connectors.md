# Connectors: Gemini and Codex

[← README](../README.md)

Models of other providers, which Claude calls through the `router` command. The hook never uses them. Jump to [Gemini](#gemini),
[Codex](#codex), [Delegating a task](#delegating-a-task) or [Set up](#set-up).

## What they are and why

Claude Code's Agent tool runs Claude models only. A connector is how the router reaches another provider
anyway: Claude calls `router ask` or `router delegate` from the shell, when the `router` skill says so ("Other
providers") and the session context names the connector. The hook never routes a subagent to one.

What it saves is Claude quota and this chat's context: the work and its reading happen elsewhere, and only a short
answer comes back (at most 8000 characters; a longer one stays on disk). It helps **before** a usage limit, not
after. When the account's limit is spent, the chat stops too, and no connector brings it back.

A connector is off until you set it up ([Set up](#set-up)). With none set up, the session context says nothing
about them and costs nothing.

### When Claude uses them: `router config --delegation`

| Mode | The session context tells Claude |
|---|---|
| `proactive` (default) | use them **first** for the work that fits, since they spend no Claude quota: questions about long files, several files or logs it can name (a short file is cheaper to read itself), at low or medium risk (`router ask auto`), and well-defined coding tasks with a check, at low or medium risk (`router delegate auto`); keep in Claude what is high or critical risk, needs the conversation or exploring the repository, or what `auto` refuses |
| `nudge` | they exist, on request only; and, when a window of the account passes `--delegate-at`, to hand them what is delegable |
| `off` | nothing, and no nudge |

The sentence costs about 150 tokens per session, only while a connector is set up. What comes of it is measured:
every call and delegation goes to `connectors.jsonl` (its check, whether you applied it), and `router stats` shows it.

| Connector | Does | Reached through | Billed |
|---|---|---|---|
| `gemini` | `ask` | the Gemini API, with a key of your own | API, at list price |
| `codex` | `ask`, `delegate` | the `codex` CLI | your ChatGPT plan, or an API key |

## Gemini

`router ask gemini "<question>" --files src/a.py:10-80`

- **Key.** From `GEMINI_API_KEY`, else on macOS from the keychain item `gemini-api-key`. The settings `key_env` and
  `keychain_service` rename those two places. The key goes out in one request header and is never stored, logged
  or put in an error message.
- **Model.** None is fixed: by default the `medium` role [`router inventory`](#each-accounts-models-router-inventory)
  finds for your key, discovered the first time it is needed. `--model` or the `model` setting pins one.
- **Only `ask`.** `router delegate gemini` is refused: a delegated task needs a working copy, which is Codex's job.
- **Schema.** `--schema FILE` asks for JSON that validates against it, and the answer is printed as JSON. An answer
  that is not JSON is retried once.
- **Effort.** `--effort` (or the `effort` setting) becomes the model's `thinkingLevel`: `low` to `LOW`, `medium` to
  `MEDIUM`, `high` to `HIGH`, `xhigh` and `max` to `XHIGH`. Without one the model decides how long to think.
- **Output.** At most 8192 tokens per answer, thinking included (`max_output_tokens` in config.json changes it). A
  cut answer says so; a cut answer with a schema is `bad_output`.
- **Errors.** HTTP 400 and 404 (a model that does not exist) are `invalid`; 401 and 403 are `auth`; 402 and 429
  are `limited`, with the reset when the provider says how long to wait; 408 and a slow answer are `timeout`; 500,
  502, 503 and 504 ("high demand") are tried once more after three seconds, then 502 to 504 are `unavailable`; no
  network is `unavailable`; a prompt or answer the provider blocks is `permission`. Anything else is `failed`.
- **Quotas are per model.** Gemini counts each model apart, so a 429 holds that model only (`gemini/<model>` in
  `limits.json`) and leaves the others free. On the free tier some models have no quota at all (`limit: 0`, at the
  time of writing gemini-4-neon, gemini-4-carbon and gemini-4-argon); the error says so, and that model is held a
  week rather than until the daily reset, since the plan, not the day, is what lacks it. After a plan change,
  `router limits --forget gemini/<model>` releases it.

Google AI Plus and Antigravity sign-ins are **not** used. Their terms forbid third-party tools, so the router
reaches Gemini only through the API.

## Codex

`router ask codex "<question>" --files ...` and `router delegate codex --verify "<check>" "<brief>"`

- **The CLI.** The `codex` command if it is installed, else `npx -y @openai/codex@0.172.0`. The `command` setting
  names another one.
- **Access.** It is either a subscription or an API key, never both, and the router never switches on its own.
  `access=subscription` (the default) uses your ChatGPT sign-in (`codex login`): work spends the plan's quota and
  has no cost in dollars. `access=api` uses `CODEX_API_KEY` (`codex login --with-api-key`), billed separately
  at list price.
- **Models.** The ones the account offers, read from the list the CLI keeps (`models_cache.json` in `CODEX_HOME`,
  without the models it hides), first the one it puts first; `models` in the settings replaces the list. A request
  without a model runs on `model` from the settings, else on that first model, and names it, so the result and the
  log say which model did the work.
- **`ask`.** The files are inlined in the prompt. Codex runs in an empty temporary directory, read-only, with the
  shell off, so it cannot read the repository or the machine.
- **`delegate`.** See below.
- **Environment.** The CLI starts with a clean environment: `PATH`, `HOME` and a few more, `CODEX_HOME`, and
  `CODEX_API_KEY` only with `access=api`. No other variable of yours crosses over.
- **Errors.** Read from the CLI's own failure message: sign-in problems are `auth`, quota wording is `limited`,
  sandbox refusals are `permission`, a timeout is `timeout`, a missing CLI is `unavailable`.

## Delegating a task

`router delegate codex --verify "uv run pytest -q" "<brief>"` hands a whole, fully defined task to Codex, with a
check that proves it. Steps:

1. **Worktree.** The router creates a detached git worktree from `HEAD`, outside the repository, under
   `~/.claude/model-router/worktrees/`. Uncommitted changes are not in it, and the command warns when there are
   any.
2. **Work.** Codex runs there with write access to that worktree only and no network.
3. **Check.** The router runs `--verify` in the worktree, not Codex, and with a clean environment: only the usual
   few variables plus those named in the `verify_env` setting. The check runs code Codex wrote, so your keys stay
   out of it. `--verify-timeout` (900 s by default) bounds it. `--no-verify` goes without a check; one of the two
   is required.
4. **One retry.** If the check fails, Codex gets a second try with the last 3000 characters of the check's output.
   Then the check runs again. The result is `passed`, `failed` or, with `--no-verify`, `unverified`.
5. **Patch.** The change against the base commit is kept as a patch, with its stat. No change is `failed`. Caches
   and builds that tests leave behind (`__pycache__`, `*.pyc`, `.pytest_cache`, `node_modules`, `.venv`, ...) never
   enter it, nor anything else the check left untracked, even in a repository that does not ignore them.
6. **You decide.** `--list` shows this repository's delegations. `--diff ID` prints the patch (clipped; the
   file's path when it is cut). `--apply ID` applies it to the working tree and drops the worktree: it never
   commits. `--discard ID` drops it. `--apply` takes only `passed` and `unverified` delegations; `--force` also
   takes a `failed` one. When `HEAD` has moved since the base, the patch is applied three-way and a conflict stops it.

A task with `--risk critical` is refused unless you pass `--allow-critical`. A delegation nobody applied or
discarded expires after seven days and its worktree is removed.

The worktree is treated as untrusted, because Codex can write anything in it. Git runs there with no hooks, no
fsmonitor and no external diff program, and only while the worktree's `.git` link is the one git wrote. If the link
changed, nothing of that delegation is kept. A delegation id must look like `20261127T101500-a1b2c3`.

## Set up

Nothing is on until `router config --connector NAME` names it.

```bash
# Gemini: the key is in GEMINI_API_KEY or the keychain, not here; no model: the inventory picks per role
router config --connector gemini effort=medium

# Codex on a ChatGPT plan: its models come from the plan; model=<name> pins one
router config --connector codex

# Codex with an API key, and the variables the --verify check may keep
router config --connector codex access=api verify_env=UV_CACHE_DIR

router config --connector codex            # configure it as it is
router config --connector codex effort=none   # none removes a key
router config --connector codex off        # remove the connector
```

- A setting named with the word `key`, `apikey`, `token`, `secret` or `password` (`api_key`, `client_secret`) is
  refused: a secret never goes in config.json. `max_output_tokens` is fine, and so are the two settings that only say
  where a key is kept (`key_env`, `keychain_service`).
- `models` and `verify_env` take comma lists. A number or `true`/`false` is stored as such.
- `prices` overrides or adds a model's price in config.json under the connector, by hand:
  `{"connectors": {"gemini": {"prices": {"gemini-4-neon": [3.0, 15.0, 0.15]}}}}`, in USD per million tokens as input,
  output and cached input.

### Prices

Gemini costs come from a table copied from the provider's pricing page on 27/11/2026; Codex costs, only with
`access=api`, from an OpenAI table of the same date. They are list prices. A model that is not in the table, and
not in `prices`, has **no cost**: the router shows none rather than a guess. Work on a subscription has no cost
either; it spends the plan's quota, which `router stats` counts in runs.

## Let the router pick: `auto`

`auto` in place of a connector's name picks the connector, its model and the effort from the task's kind and risk,
among the connectors ready now: set up, available (installed, signed in or with its key) and not over their quota.

```bash
router ask auto --kind analysis --risk high "Is this retry loop safe?" --files src/retry.py
router delegate auto --risk medium --verify "uv run pytest -q" "Add a --dry-run flag to the export command"
```

| Task | Connector | Model | Effort |
|---|---|---|---|
| `ask`, low risk | Gemini, else Codex | the connector's `low` role | the higher of the kind's and the risk's |
| `ask`, medium risk | Gemini, else Codex | its `medium` role | as above |
| `ask`, high risk | Gemini, else Codex | its `high` role | as above |
| `delegate` (kind code or agentic) | Codex | its role for the risk | the risk's |
| critical, or nothing ready | none: it refuses, and the work stays in Claude | | |

### Each account's models: `router inventory`

The roles come from what **your** account offers, not from a fixed list: a free Gemini key lacks models a paid one
has, and each ChatGPT plan lists its own Codex models. The session start checks it in the background once a week,
or sooner when a role's model goes over its quota, and never makes the session wait:

- **Gemini** lists its models live. The text models with a known price are ranked by output price, the closest
  proxy for capability, and probed with a one-word call ("Reply with OK.", no file, no prompt of yours) from the
  strongest down and the cheapest up, until each end has a model that answers. A tier with no quota is held a week;
  a model busy at that moment stays usable.
- **Codex** keeps its account's list in `models_cache.json`. Probing it would spend the plan, so its description
  ranks it: fast, easier or simpler is light; balanced or agentic, the middle; frontier or complex, strong. A
  legacy model loses every tie.
- **Roles**: `high` is the strongest model that works, `low` the lightest, `medium` the connector's own default
  when it works, else the one in between.

```
$ router inventory
gemini (checked 29/11/2026 12:12): low gemini-3.1-flash-lite · medium gemini-4-hydrogen · high gemini-4-hydrogen
gemini-4-hydrogen       7.5  answers
gemini-4-neon            15  no quota on this account
codex (checked 29/11/2026 12:12): low gpt-6-luna · medium gpt-6-luna · high gpt-5.6-terra
```

`router inventory --refresh` checks now, after a plan change. No model name is written in the router's code: the
first time a role is needed and there is no inventory yet, it is discovered then (about twenty seconds, once). A
Gemini model with no price in `connectors/prices.py` is not ranked: add it with `connectors.gemini.prices` in
config.json. The example above is one free key's result; yours will differ.

The kind's effort: low for classify, extract, summarize and chat; medium for search, write, code and agentic; high
for review and analysis. A `--model` or `--effort` you pass wins over the table. The choice is said on stderr
(`router: auto: analysis/high -> gemini/gemini-4-hydrogen, effort high`). `connectors.<name>.auto_models` in
config.json, `{"low": "...", "medium": "...", "high": "..."}`, replaces the roles for that connector.

When a role's model is over its quota, `auto` takes the next free role of the account (medium, then high, then low)
in the same call, and the choice says which were held. When every model of a connector is held, it goes to the next
connector, and to Claude when none is left. The next session start discovers the roles again.

The ranking is an assumption (price and description stand for capability), like the Claude start table, until
real runs correct it.

Inside the `router` skill, `router ask` runs without a permission prompt (the skill's `allowed-tools`); `router
delegate` always asks, since Codex sees the whole worktree.

## Before the limit: the nudge

A connector saves Claude quota only while there is quota left. The status line command keeps the last reading of the
account's five-hour and seven-day windows in `windows.json`. When one passes the threshold (70% by default), the
router tells Claude, at the start of a session and on the next prompt, to hand what is delegable to the connectors
that are set up and not over their quota, and to keep in the chat what needs it. It says so once per ten points
per window and reset, so a window at 72% speaks once and again at 80%, not on every prompt.

It needs the status line (the router's, which the plugin sets up where none is set) and at least one connector set
up; without either it says nothing. A reading older than an hour says nothing either.

```bash
router config --delegate-at 60     # ask earlier
router config --delegate-at off    # never ask
```

## What the commands show

- `router doctor` has one line per configured connector: `connector gemini: available`, or a warning
  `not available (what to set)`. A spent quota adds `; quota held until <time>`. `--live` makes each available
  connector answer one `ask` (60 s), asked once more if it times out, because provider latency is erratic.
- `router stats` ends with a table per connector and model: calls, errors, checks passed/failed/unverified,
  delegations accepted of those decided (per model since 0.32; an older verdict counts on the model-less row),
  tokens, cost and median seconds.
- `router usage` ends with where the period's tokens went: main chat, Claude subagents and connectors, as shares.
  It is the baseline to see what delegating saves.
- A connector's spent quota is kept in `limits.json` under its own name, apart from the Claude models' limits, and
  the session context names it as over its quota. The router refuses a call to it until the reset.

## Verified, and not yet

Checked on 28/11/2026 against `codex-cli 0.172.0` on a ChatGPT sign-in, and against Codex's configuration reference:

- `approval_policy="never"`, `model_reasoning_effort` and `sandbox_workspace_write.network_access=false` are
  accepted: the CLI validates its configuration, and an unknown value stops it with "unknown variant";
- `ask` answers in about five seconds; each call carries about 12K tokens of Codex's own instructions, mostly
  read from cache;
- a delegated task: the change, the router's check, the retry that reads the check's tail (it found a requirement
  the brief left out), the patch and `--apply` (the working tree and the index change, never a commit);
- `output_tokens` already holds the reasoning tokens (`reasoning_output_tokens` is a part of it), so the router
  counts `output_tokens` alone;
- signed out, `ask` and `delegate` end in `auth`, `router doctor` says how to sign in, and `auto` skips Codex.

Not verified yet: the wording of Codex's usage-limit message, which decides when a failure counts as `limited`
(a failure that does not match stays `failed`, and the router goes on offering Codex).

Gemini was checked live on a free key on the same day: see the CHANGELOG for what the first runs changed.
