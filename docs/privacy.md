# What leaves your machine

[← README](../README.md)

What each part of the router writes on your disk and what it sends, and to whom.

The paths below are those of the default Claude profile, `~/.claude`. Each profile keeps its own folder: a
session started with `CLAUDE_CONFIG_DIR=~/.claude-other` writes to `~/.claude-other/model-router`, and two
profiles on one machine share no decisions, measurements, limits or settings.

- The hooks classify by rules, locally, and call no API, with one exception: after a subagent dies on a
  usage limit, the StopFailure hook sends the word "ok" to that model through `claude -p`, on your
  account, to read the exact reset. It goes to `~/.claude/model-router/limits.json` with the window's use: times
  and numbers, no text. Every decision goes to
  `~/.claude/model-router/hook.jsonl` with a hash of the subagent's prompt, never its text; every measurement goes to `~/.claude/model-router/subagents.jsonl` with numbers, that hash, a
  signature of sixteen numbers (no text) and the project's path, read from the transcript Claude Code
  already keeps on your disk. A project's tuning goes to `~/.claude/model-router/projects/`.
- The status line (`router statusline`) appends to `~/.claude/model-router/usage.jsonl` the numbers Claude Code
  gives it: the session id, the model, the context size and both usage windows with their resets. It keeps, per
  session, the last sample in `usage-state.json`. `router usage` reads
  the transcripts of the profiles it is given to count tokens and keeps nothing; the status line reads the time and
  cache write of the session's last calls from its transcript, for `cache until`, and keeps nothing of it. When Fable is among the models,
  the status line also sends the word "ok" to Fable through `claude -p`, on your account, at most every 30 minutes,
  to read Fable's weekly window into `limits.json`. It also keeps the last reading of the five-hour and seven-day
  windows in `windows.json` (percent used and reset times, nothing else) for the delegation nudge, and `nudges.json`
  holds which session already heard it.
- In a repository that shares counts, the hook adds weekly files to `.claude/model-router/` with counts
  and nothing else: launches and relaunches per kind, risk and cell, and runs and repeats of the agents
  committed in the repository itself. An agent from your profile, a plugin, a link or an untracked file is
  never named there, nor is one whose name has spaces or characters beyond letters, digits, `.`, `_` and `-`. They leave your machine only when you commit and push them.
- In the first session, the hook writes into the profile's `settings.json`, once and only where the key is
  missing, `autoCompactWindow` and `statusLine`, and records which ones it set in
  `~/.claude/model-router/natives.json`. Nothing is sent. `router config --natives off` stops it. The one key it
  ever removes is `env.CLAUDE_CODE_SUBAGENT_MODEL`, which 0.23 wrote, and only while it still holds the router's
  `sonnet`.
- `router plan`, `router stats`, `router cells` and `router doctor` without `--live` call nothing.

## With connectors

Only when you set one up ([Connectors](connectors.md)), and only when you or Claude run `router ask` or
`router delegate`. The hook sends nothing to another provider.

- `router ask` sends the prompt and the files you name (whole or by line range), nothing else. Inside the `router`
  skill it runs without a permission prompt; `router delegate` always asks. Files that look like
  a secret (`.env`, keys, certificates, credentials) and paths outside the repository are refused first.
- `router delegate` gives Codex a worktree: a copy of the repository at `HEAD`. Codex reads what it needs from it,
  and OpenAI receives what it reads. Do not delegate in a repository whose files must not leave your machine.
- `router inventory`, weekly from the session start, lists Gemini's models and asks a few of them "Reply with OK."
  to see which your key can use; it sends nothing of yours. For Codex it only reads the CLI's own model list.
- Gemini gets a key of your own from `GEMINI_API_KEY` or the keychain; the key goes in one header and is never
  written to disk, a log or an error. Codex starts with a clean environment: your other variables are not passed.
- `connectors.jsonl` in the router's state folder keeps numbers and hashes only: the connector, model, tokens, cost,
  time, errors, the check's verdict and a hash of the prompt. Never the prompt, the files or the answer.
- An answer longer than 8000 characters is cut in the chat and kept whole under `~/.claude/model-router/connectors/`.
  A delegation keeps its patch and the check's logs under `delegations/`, and its worktree under `worktrees/`, until
  you apply or discard it, or seven days pass.
