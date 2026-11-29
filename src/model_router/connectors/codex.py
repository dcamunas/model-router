"""The Codex connector: OpenAI's models through the `codex` CLI, on a ChatGPT subscription or with an API key.

`ask` gives Codex the files inlined in the prompt and nothing else: it runs in an empty temporary directory, read-only,
with the shell switched off, so it cannot read the repository or the machine. `delegate` runs a whole task in the
working copy the request names, with write access to it only and no network. Either way the CLI is started with a
clean environment (see `base.clean_env`) and approvals off, since nobody is there to answer them.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import tempfile
import time
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any  # Any: decoded JSON (the CLI's events, the request's schema, the structured answer)

from ..catalog import Usage
from . import base, prices
from .base import ConnectorError, Request, Result

MODELS_CACHE = "models_cache.json"  # what the CLI keeps of the models the account offers (checked on 0.172.0)
CODEX_VERSION = "0.172.0"  # the release `npx` fetches when no `codex` is installed
LOGIN_TIMEOUT = 60.0
MAX_MESSAGE_CHARS = 300
EFFORTS = {"max": "xhigh"}  # the router's efforts that Codex names differently
AUTH_HINT = "not signed in: run `codex login` (or `codex login --with-api-key` for access api)"

AUTH_MARKS = ("401", "unauthorized", "not logged in", "login")
LIMIT_MARKS = ("usage limit", "rate limit", "429", "quota")
PERMISSION_MARKS = ("sandbox", "permission denied", "not permitted")


@dataclass
class _Events:
    """What one run's JSONL stream said: tokens spent, what the agent wrote and how it failed, if it did."""

    usage: Usage = field(default_factory=Usage)
    messages: list[str] = field(default_factory=list)
    failed: str | None = None  # the last `turn.failed` message
    error: str | None = None  # the last `error` message that is not a reconnection


class CodexConnector:
    """Reach OpenAI models through `codex exec`; `ask` and `delegate`, with an optional JSON schema for the answer."""

    name = "codex"
    capabilities = frozenset({"ask", "delegate", "schema"})

    def __init__(
        self,
        settings: dict[str, Any],
        *,
        run: Any = subprocess.run,  # Any: injectable stand-in for subprocess.run, so tests never start the CLI
        which: Any = shutil.which,
    ) -> None:
        """Read `settings`: command, model, effort, access (subscription or api), models, timeout.

        Raises:
            ValueError: `access` is neither `subscription` nor `api`.
        """
        access = settings.get("access", "subscription")
        if access not in base.ACCESS:
            raise ValueError(f"unknown access {access!r}; known: {', '.join(base.ACCESS)}")
        self.access: str = access
        self.settings = settings
        self._run = run
        self._which = which

    # ---- the CLI ---------------------------------------------------------------------------------------------------

    def command(self) -> list[str] | None:
        """Return the argv prefix that starts Codex: the configured command, `codex`, or `npx` with the pinned version."""
        configured = self.settings.get("command")
        if configured:
            return shlex.split(str(configured))
        if self._which("codex"):
            return ["codex"]
        if self._which("npx"):
            return ["npx", "-y", f"@openai/codex@{CODEX_VERSION}"]
        return None

    def available(self) -> tuple[bool, str]:
        """Say whether Codex is installed and signed in, and what to do when it is not."""
        command = self.command()
        if command is None:
            return False, "codex not found: install it, or set connectors.codex.command"
        try:
            done = self._run([*command, "login", "status"], capture_output=True, text=True, timeout=LOGIN_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, f"codex login status failed: {exc}"
        if done.returncode == 0:
            lines = (done.stdout or "").strip().splitlines()
            return True, lines[0] if lines else "signed in"
        return False, AUTH_HINT

    def models(self) -> list[str]:
        """Return the models this account can pick, first the one Codex puts first: `connectors.codex.models` when
        set, else the list the CLI keeps of what the account offers (`models_cache.json` in CODEX_HOME), without the
        models it hides.

        Raises:
            ConnectorError: `unavailable` when neither says.
        """
        listed = self.settings.get("models")
        if listed:
            return [str(m) for m in listed]
        offered = offered_models(codex_home())
        if offered:
            return offered
        raise ConnectorError("unavailable", "no list of models yet: run codex once, or set connectors.codex.models")

    @property
    def model(self) -> str | None:
        """Return the model a request without one runs on: the `model` setting, else the first model offered."""
        configured = self.settings.get("model")
        if configured:
            return str(configured)
        offered = offered_models(codex_home())
        return offered[0] if offered else None

    # ---- a request -------------------------------------------------------------------------------------------------

    def run(self, request: Request) -> Result:
        """Do the work of `request`, once more when the answer was not valid JSON; the error stays in the Result."""
        return base.attempt(self.name, lambda: self._once(request))

    def _once(self, request: Request) -> Result:
        """Run Codex one time and turn whatever happens into a Result."""
        started = time.monotonic()
        model = request.model or self.model  # named, so the result and the log say which model did the work
        try:
            result = self._execute(request, model)
        except ConnectorError as exc:
            result = Result(self.name, model or "default", error=exc)
        result.seconds = time.monotonic() - started
        return result

    def _execute(self, request: Request, model: str | None) -> Result:
        """Prepare the directories and the prompt, start the CLI and read its outcome."""
        command = self.command()
        if command is None:
            raise ConnectorError("unavailable", "codex not found: install it, or set connectors.codex.command")
        workdir = request.workdir
        if request.mode == "delegate" and (workdir is None or not workdir.is_dir()):
            raise ConnectorError("invalid", "delegate needs a working copy")
        prompt = request.prompt if request.mode == "delegate" else base.compose(request)
        with ExitStack() as stack:
            scratch = Path(tempfile.mkdtemp(prefix="router-codex-"))
            stack.callback(shutil.rmtree, scratch, True)
            if request.mode == "ask":
                workdir = Path(tempfile.mkdtemp(prefix="router-codex-cwd-"))
                stack.callback(shutil.rmtree, workdir, True)
            assert workdir is not None  # noqa: S101  # set above for both modes
            last = scratch / "last-message.txt"
            argv = self._argv(command, request, workdir, last, scratch, model)
            events = self._launch(argv, prompt, request.timeout)
            text = last.read_text(encoding="utf-8") if last.is_file() else ""
        return self._result(request, model, events, text.strip())

    def _argv(
        self, command: list[str], request: Request, workdir: Path, last: Path, scratch: Path, model: str | None
    ) -> list[str]:
        """Return the whole command line of one `codex exec`, the prompt being read from stdin (`-`)."""
        argv = [*command, "exec", "--json", "--ephemeral", "--skip-git-repo-check", "--color", "never"]
        argv += ["-c", 'approval_policy="never"', "-o", str(last), "-C", str(workdir)]  # approval_policy: not verified
        if request.mode == "ask":
            argv += ["-s", "read-only", "--disable", "shell_tool", "--disable", "unified_exec"]
        else:
            argv += ["-s", "workspace-write", "-c", "sandbox_workspace_write.network_access=false"]  # key: not verified
        if model:
            argv += ["-m", model]
        effort = request.effort or self.settings.get("effort")
        if effort:
            argv += ["-c", f'model_reasoning_effort="{EFFORTS.get(effort, effort)}"']  # key and values: not verified
        if request.schema is not None:
            schema = scratch / "schema.json"
            schema.write_text(json.dumps(request.schema), encoding="utf-8")
            argv += ["--output-schema", str(schema)]
        return [*argv, "-"]

    def _launch(self, argv: list[str], prompt: str, timeout: float) -> _Events:
        """Start the CLI with the prompt on stdin and return its events, or raise the ConnectorError of how it ended."""
        keep = ["CODEX_HOME", *(["CODEX_API_KEY"] if self.access == "api" else [])]
        try:
            done = self._run(
                argv, input=prompt, capture_output=True, text=True, timeout=timeout, env=base.clean_env(keep=keep), check=False
            )
        except subprocess.TimeoutExpired as exc:
            raise ConnectorError("timeout", f"codex took more than {timeout:g} seconds") from exc
        except OSError as exc:  # FileNotFoundError: the command is gone
            raise ConnectorError("unavailable", f"codex cannot start: {exc}") from exc
        events = _parse_events(done.stdout or "")
        if events.failed is not None or done.returncode != 0:
            stderr = (done.stderr or "").strip().splitlines()
            message = events.failed or events.error or (stderr[-1] if stderr else f"codex exited with {done.returncode}")
            raise _classify(message)
        return events

    def _result(self, request: Request, model: str | None, events: _Events, text: str) -> Result:
        """Build the Result of a run that ended well: the answer, parsed when a schema was given, and its cost."""
        text = text or (events.messages[-1].strip() if events.messages else "")
        parsed: Any = None  # Any: the model's JSON answer
        if request.schema is not None:
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ConnectorError("bad_output", f"the answer is not JSON: {exc}") from exc
        shown, raw_path = base.clip(text, name=self.name)
        cost = prices.cost("openai", model, events.usage) if self.access == "api" and model else None
        return Result(
            self.name, model or "default", text=shown, parsed=parsed, usage=events.usage, cost_usd=cost, raw_path=raw_path
        )


def codex_home() -> Path:
    """Return the folder the CLI keeps its sign-in and caches in: CODEX_HOME, else ~/.codex."""
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def offered_models(home: Path) -> list[str]:
    """Return the models the CLI lists for this account, in its own order (`priority`), without the hidden ones;
    empty when it has not fetched the list yet or the file is not the shape known.
    """
    return [str(m["slug"]) for m in offered_entries(home)]


def offered_entries(home: Path) -> list[dict[str, Any]]:
    """Return the CLI's entries of the models it lists for this account (slug, description...), in its own order."""
    try:
        data = json.loads((home / MODELS_CACHE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    entries = data.get("models") if isinstance(data, dict) else None
    shown = [m for m in entries or [] if isinstance(m, dict) and m.get("visibility") == "list" and m.get("slug")]

    def priority(entry: dict[str, Any]) -> int:
        value = entry.get("priority")
        return value if isinstance(value, int) else 99

    return sorted(shown, key=priority)


def _parse_events(stdout: str) -> _Events:
    """Read the JSONL stream line by line, skipping what is not JSON, and sum up what it says."""
    events = _Events()
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            _take(events, event)
    return events


def _take(events: _Events, event: dict[str, Any]) -> None:
    """Add one decoded event to `events`."""
    kind = event.get("type")
    if kind == "turn.completed":
        events.usage += _usage(event.get("usage") or {})
    elif kind == "turn.failed":
        events.failed = str((event.get("error") or {}).get("message") or "the turn failed")
    elif kind == "error":
        message = str(event.get("message") or "")
        if message and not message.startswith("Reconnecting"):  # transient: the CLI is still trying
            events.error = message
    elif kind == "item.completed":
        item = event.get("item") or {}
        if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
            events.messages.append(item["text"])


def _usage(raw: dict[str, Any]) -> Usage:
    """Return one turn's tokens: cached input apart from the rest, output as given (reasoning counted or not: unverified)."""
    cached = int(raw.get("cached_input_tokens") or 0)
    return Usage(
        input_tokens=max(int(raw.get("input_tokens") or 0) - cached, 0),
        output_tokens=int(raw.get("output_tokens") or 0),
        cache_read_tokens=cached,
    )


def _classify(message: str) -> ConnectorError:
    """Return the ConnectorError a failure message means; the usage-limit wording is not verified."""
    lowered = message.lower()
    if any(mark in lowered for mark in AUTH_MARKS):
        return ConnectorError("auth", f"codex is not signed in or its key is refused: {message[:MAX_MESSAGE_CHARS]}")
    if any(mark in lowered for mark in LIMIT_MARKS):
        return ConnectorError("limited", message[:MAX_MESSAGE_CHARS])
    if any(mark in lowered for mark in PERMISSION_MARKS):
        return ConnectorError("permission", message[:MAX_MESSAGE_CHARS])
    return ConnectorError("failed", message[:MAX_MESSAGE_CHARS])
