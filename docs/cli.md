# Command line and library

[← README](../README.md)

The `router` command and the Python modules other packages import. Jump to [Commands](#commands) or
[As a library](#as-a-library).

## Commands

```bash
# Where the router would start a task, at no cost
router plan "Review this SQL migration script before it goes to production"
#   classification: review / high  (rule 'review'; risk: high-risk keyword)
#   start: opus/medium  -> Claude Code {'model': 'opus', 'effort': 'medium'}
#     - table review x high -> opus/medium

# Only model/effort, for the frontmatter of a Claude Code agent
router plan "classify these tickets" --claude-code
#   model: haiku
#   effort: low

# The options of a workflow agent() call; no text needed when kind and risk are given
router plan --kind search --risk low --workflow
#   {model: 'haiku', effort: 'medium'}

# Advice for the agents whose model and effort are fixed by hand, in this repository
router agents

# Models over their usage limit and the exact moment each resets; --check asks now (a refused question is free)
router limits --check fable

# The hook's decisions and what each measured subagent spent
router stats

# The seven-day window day by day and, once the status line has seen 20 rises of it, which weighting of tokens
# the window follows
router usage --days 7

# The status line command: reads the JSON Claude Code sends on stdin, prints one line, keeps a sample
router statusline

# The models it may use, the judge for critical reviews on the chat's model, the read-only agent, the native
# settings the hook writes once into settings.json
router config --models haiku,sonnet,opus --judge opus/xhigh --lean on --natives on

# The effort no start cell goes below (low by default; medium or high raise every lower start on its own model)
router config --min-effort medium

# Let the router pick the connector, model and effort from the kind and risk (critical, or none ready: refused)
router ask auto --kind summarize --risk low "Summarise the changes" --files CHANGELOG.md
router delegate auto --risk medium --verify "uv run pytest -q" "Add a --dry-run flag"

# The models each connector offers this account, checked, and the role each plays in auto (--refresh: check now)
router inventory --refresh

# Release one hold (a Claude model, a connector, or one model of a connector), as `router limits` lists it
router limits --forget gemini/gemini-4-neon

# When Claude uses the connectors: proactive (default: first for the work that fits), nudge (near a limit), off
router config --delegation nudge

# When a window of the account passes this percent, ask Claude to hand delegable work to the connectors (70 by
# default; off never asks)
router config --delegate-at 60

# The other profiles signed in to the same account, which `router usage` reads too
router config --usage-profiles ~/.claude-other

# Other providers, on request ([Connectors](connectors.md)): a question about the files you name
router ask gemini "Which of these functions is never called?" --files src/a.py:10-80 src/b.py
router ask codex "Summarise this module" --files src/a.py --schema answer.json --effort high --json
#   router: gemini/gemini-4-hydrogen · 5312 tokens · $0.0121 · 6.4s   (on stderr)

# A whole task in a disposable worktree from HEAD; the router runs the check, one retry with its log
router delegate codex --verify "uv run pytest -q" "Add a --json flag to the export command"
router delegate --list            # this repository's delegations
router delegate --diff ID         # print the patch
router delegate --apply ID        # apply it to the working tree, never a commit (--force: a failed one too)
router delegate --discard ID      # drop it and its worktree
#   --no-verify goes without a check; --risk critical needs --allow-critical; --verify-timeout SECONDS

# Set a connector up, change a setting, or take it away; a key, token or secret is refused
router config --connector gemini effort=medium   # model=<name> pins one; else the inventory's roles
router config --connector codex off

# Is everything in place: claude, the plugin and its Python, the settings, limits, floors and state
router doctor                # inside Claude Code: /model-router:doctor
```

`router ask` prints the answer on stdout and a line with model, tokens, cost and time on stderr. The prompt is an
argument, or `-` or nothing to read stdin. Its exit code is 2 when the request is wrong, the connector is missing
or signed out, and 1 for any other failure.

`router doctor` adds a line per configured connector (available or not, and until when its quota is held);
`--live` also makes each answer one `ask`. `router stats` ends with a table of calls, errors, checks, accepted
delegations, tokens, cost and median time per connector and model. `router usage` ends with the period's tokens
split between the main chat, the Claude subagents and the connectors.

Exit codes: 0 when the command did its job, 1 when a check of `router doctor` failed, 2 when the command could
not run, with one line on stderr saying why.

`router doctor --live` and `router limits --check` are the only commands that call Claude (the status line runs
the second one in the background for Fable's weekly window). They do it through
`claude -p` on the Claude profile in use (`CLAUDE_CONFIG_DIR`, else `~/.claude`), so a work profile never spends
a personal account's quota. `router doctor` names the profile.

## As a library

The router has no Python API. Its modules are internal and can change in any release.
