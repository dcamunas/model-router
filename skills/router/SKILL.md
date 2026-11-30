---
name: router
description: Check and relaunch subagent work by risk with the model router (`router` on the command line). The hook already picks model and effort on its own; use this skill when the user says "use the router", "verify this", "make it cheap but verified", or when a subtask is high or critical risk and a second subagent has to check it.
allowed-tools: Bash(router ask:*)
---

# The model router inside Claude Code

What already happens on its own: a `PreToolUse` hook on the Agent tool sets `model` and `effort`
on every general-purpose subagent you launch without `model`, from the kind and the risk of the
task. Declare both on the first line of the subagent's prompt, as `kind: review, risk: high`. A value
ends the line or is followed by a comma or a full stop, and only the first two lines count, so material
pasted below never sets the risk. A declared value beats what the hook infers from the text, and
`critical` is never inferred, only declared. The risk is the damage a wrong result does (low: you read it and can redo
it; medium: used without a second read; high: money, customers, production, legal, deletions,
publishing; critical: high and hard to detect), and only you know what the result is for.

Reading work goes to a read-only agent with Read, Grep, Glob, WebFetch and WebSearch only: no edits,
no shell, no MCP, and a fraction of the context per turn. Say it on the first line of every subagent's
prompt: `access: read` for work that only reads, `access: write` for anything that edits, saves, runs
commands or uses MCP tools. Only `access: read` on the first line, a line of declarations only, sends a
subagent to the read-only agent; the hook never guesses it from the wording, which is not safe.
If the read-only agent answers that it cannot do the task, relaunch with `access: write`. What every
subagent spent is measured when it ends: `router stats`. When a subagent's result is not good enough,
relaunch the same task higher (set `model`, or more effort) rather than rephrasing it: the router reads
that as a fail of its first choice and, after a few in the same repository, starts that kind of task
higher there (`router project` shows it). Keep the declaration line the same when you relaunch, apart
from `access`: a relaunch counts only for the same kind and risk.
What this skill adds is the rest of the loop: check by risk and relaunch higher on failure.

## When not to launch a subagent

A subagent costs two steps before it does anything: writing the brief and reading its answer, and it
starts with none of this conversation. Do the work yourself when:

- you would do it in two or three steps;
- it depends on what was said here and does not fit in a brief of a few lines.

Delegate what makes you read a lot (sweeps, logs, long files) and returns a conclusion, and work that
runs while you do something else.

## Workflows

The hook does not see the agents a workflow script spawns: they run on the session's model and effort
unless the script names them. Measured, they show in `router stats` all the same. Give every `agent()`
call its own options from the router, by the kind and risk of that stage:

```bash
router plan --kind search --risk low --workflow     # {model: 'haiku', effort: 'medium'}
```

## When to step in yourself

- Do not set `model` on the Agent unless the user asks for it or the task is high risk. If you set
  it, the hook keeps it, unless that model is over its usage limit: then the launch is refused with
  the time it resets, and a launch without `model` goes to an available one.
- Agents defined in `.claude/agents/*.md` with a `model` of their own do not go through the hook: their
  frontmatter rules. One with no model, or `model: inherit`, gets its model from the hook and keeps its type.
  `router agents` says, from what they spent and how often they were repeated, which look too high or too
  low; the change is the user's.
- High or critical risk (production, money, customers, deletions, legal): follow the steps below. The
  hook does not do this part.
- A repository can raise the risk from what its briefs say, in `.claude/model-router.json` (its risk
  floors), never lower it; `router project` lists the rules and how often each fired.
- A model over its usage limit is refused until its reset, which the session context and `router limits`
  give; launch without `model` and the hook picks an available one.

The plugin brings the `router` command; until the first session has built its environment it says
"not ready yet", and after that `router doctor` explains anything that fails.

## Steps for a subtask with risk

1. Plan, at no cost:

   ```bash
   router plan "<the subtask in one sentence>" --kind <kind> --risk <risk>
   ```

   Kinds: classify, extract, summarize, search, chat, write, code, review, analysis, agentic
   (research counts as search, writing as write, summary / extraction / classification as their verbs).
   Risks: low, medium, high, critical. It prints the classification and the start cell.

2. Launch the subagent with the `model` and `effort` of the start cell and the full brief.

3. Check by risk, never with the subagent that did the work:
   - low or medium: accept.
   - high: check the result against the brief yourself, or with a test (run it, validate the JSON).
   - critical: launch **another** subagent without `model`, first line `kind: review, risk: critical`,
     fresh context, with the brief and the result, and ask it for `passed / reason / issues`. The hook
     keeps it off the chat's model.

4. On failure, relaunch the task one step up (set `model`, or more effort) with the reason for the
   failure in the brief and the same declaration line. Stop when it passes, or when the cost is not
   worth it.

5. In the final message say which cell solved it and how many attempts it took.

## Plan strong, execute cheap

For work that is large or ambiguous, where the cost is in deciding what to build and not in typing it, split
it in two launches. Nothing new is needed: the start table already puts analysis on the strongest model the
account has and code on a cheaper one.

1. Plan: a subagent with first line `kind: analysis, risk: high, access: read`, the goal and the files or
   constraints it needs. Ask for a plan another agent could follow without this conversation: files to touch,
   the steps in order, the check that proves each, and what not to do. Read-only, so it also carries little
   context.
2. Execute: a subagent per independent step, first line `kind: code, risk: low`, with the plan's step pasted
   in whole. That is the efficient cell (sonnet/medium on a default account); at `risk: medium` the table
   moves code up (opus/low), so use it only for a step that really needs it. `router plan --kind code --risk low`
   shows the cell on this account. `router delegate auto` can take a step that has a check.
3. If a step fails its check twice, go back to the plan with the reason, not to a third attempt.

Skip it when the task is small or clear: the plan costs a brief and a reading, and a cheap model told what to
do is only cheaper when what to do was the hard part. It never replaces the review of a critical result.

## When you are stuck

The hook cannot see that you are struggling: no automatic step raises the chat's model. After two failed
attempts at the same problem, ask for a second opinion before a third. If an `advisor` tool is attached to
this session, call it: it sees the whole conversation, which a brief never carries. Without one, launch a
subagent with first line `kind: analysis, risk: high, access: read`, the problem, what you tried and why it
failed. That lands on the strongest model the account has, in a fresh context, for the price of one brief.

## Verifying your own design

You, the main chat, have no automatic verifier or escalation: no hook can change your model. When
the design is yours and it touches production, money, customers or deletions:

1. Launch a general-purpose subagent **without `model`** whose first line is `kind: review, risk: critical`,
   with the brief, the full design and the request for `passed / reason / issues`.
2. The hook sends it to a model other than yours (for example, with the chat on Opus, the review runs on
   fable/low). You will see "cross-checked against the chat" in the notice.
3. If it fails, fix the design and repeat once; if it fails again, tell the user before running
   anything.

## Other providers

Only when the session context names them (they are set up in config.json), and only through the
command line: the Agent tool runs Claude models alone. They spend no Claude quota, so with
`router config --delegation proactive` (the default) use them **first** for the work that fits, not only
near a usage limit; with `nudge` only when the context says a window runs high; with `off` never.

- `router ask auto --kind summarize --risk low "<question>" --files src/a.py:10-80 [--schema f.json]`: a
  question about long files, several files or logs you can name, where reading them yourself costs far more
  than the answer (extract, summarise, classify, a second opinion on a design); a short file, or a part grep
  finds, is cheaper to read yourself. Check what comes back against the files before you rely on it. Only those
  files leave the machine; secrets and paths outside the repository are refused. The answer comes back clipped.
- `router delegate auto --risk medium --verify "<test command>" "<brief>"`: a whole coding task that is
  fully defined and has a check that proves it (tests, a type check, a build). Codex works in a disposable
  worktree from HEAD, the router runs the check and gives one retry with its log. Then read `--diff ID`;
  `--apply ID` puts the change in the working tree, never in a commit; `--discard ID` drops it.

`auto` picks the connector, its model and the effort from the kind and risk, among the connectors ready now,
and says its choice on stderr; `router ask gemini` or `router delegate codex` names one instead. `router ask`
runs without a permission prompt; `router delegate` always asks, since Codex sees the whole repository.

Do it yourself, or with a Claude subagent, when the risk is high or critical, the task needs this
conversation or exploring the repository (an `ask` sees only the files named), it has no check that proves
it, it touches secrets or production, or `auto` refuses. A second opinion from another provider adds to a
critical review by Claude, never replaces it. After two failed checks on the same task, do not relaunch it a
third time: rethink the plan or the brief, which is where it is usually wrong.

## Rules

- A test beats any judge. If there are tests, the verdict is "they pass or they don't".
- Do not change cells inside one subagent conversation: the cache is per model.
- The hook's decisions are kept in `<profile>/model-router/hook.jsonl`; `router stats` summarises them.
