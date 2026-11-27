"""The contract every connector keeps: a request, a result, the errors and what each one leads to.

A connector reaches a model of another provider on request, never through the hook: Claude Code's Agent tool runs
Claude models only, so Claude calls `router ask` or `router delegate` from the shell when the `router` skill says so.
Each connector says how it is reached (`access`: `subscription` or `api`, never both and never switched on its own)
and what it can do (`ask`: one answer about the files it is given; `delegate`: a whole task in a working copy).

What goes back to the chat is small on purpose: the chat reads it again on every later turn. A result keeps at most
MAX_RESULT_CHARS of text; the rest stays on disk (`raw_path`). What goes out is small too: only the files named, never
the repository, and never a file that looks like a secret or lies outside the repository.

Every error has one kind, and each kind one consequence:

    invalid      the request is wrong (a file outside the repository, a bad range): fix the request
    unavailable  the CLI or the key is missing: `router doctor` says what to install or set
    auth         signed out, or the key is refused: sign in again
    limited      the quota is spent: kept in limits.json like a Claude limit, until its reset when known
    permission   the provider or its sandbox refused an action: stop, never retry with more access
    timeout      it ran out of time: back to Claude
    bad_output   the answer is not what was asked (no JSON when a schema was given): one more try, then back to Claude
    failed       anything else: back to Claude, with the reason
"""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol  # Any: decoded JSON (schemas, structured answers, log records)

from .. import clock, limits
from ..catalog import Usage
from ..paths import CHILD_ENV, append_jsonl, home, logging_on, read_regular

ACCESS: tuple[str, ...] = ("subscription", "api")
MODES: tuple[str, ...] = ("ask", "delegate")
ERROR_KINDS: tuple[str, ...] = ("invalid", "unavailable", "auth", "limited", "permission", "timeout", "bad_output", "failed")
RETRIED: frozenset[str] = frozenset({"bad_output"})  # the kinds worth one more try with the same request
LOG_FILE = "connectors.jsonl"
MAX_FILE_BYTES = 256 * 1024  # one file sent to a provider
MAX_PACK_BYTES = 1024 * 1024  # all the files of one request together
MAX_RESULT_CHARS = 8000  # the text that goes back to the chat; the rest stays in `raw_path`
DEFAULT_TIMEOUT = 600.0
BRIEF_HASH_CHARS = 16
# Files never sent anywhere, whatever the request names: environment files, keys, certificates, credentials.
SECRET_NAME = re.compile(
    r"(^|/)(\.env(\..*)?|.*\.(pem|key|p12|pfx|keystore|jks|kdbx)|id_(rsa|dsa|ecdsa|ed25519)(\.pub)?|\.netrc|\.npmrc|\.pypirc"
    r"|credentials(\.json)?|secrets?\.(json|ya?ml|toml)|.*\.secret)$",
    re.I,
)
FILE_REF = re.compile(r"^(?P<path>.+?)(?::(?P<start>\d+)(?:-(?P<end>\d+))?)?$")
# The environment a provider's CLI keeps from ours: what it needs to run and find its own login, nothing else.
BASE_ENV: tuple[str, ...] = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TMPDIR", "TERM", "SHELL")


class ConnectorError(Exception):
    """A connector's failure, of one of ERROR_KINDS; `until` is the quota's reset when a `limited` one knows it."""

    def __init__(self, kind: str, message: str, *, until: datetime | None = None, model: str | None = None) -> None:
        if kind not in ERROR_KINDS:
            raise ValueError(f"unknown error kind {kind!r}; known: {', '.join(ERROR_KINDS)}")
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.until = until
        self.model = model  # set when a `limited` quota is one model's, not the whole connector's

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "message": self.message, "until": self.until.isoformat() if self.until else None}


@dataclass(frozen=True)
class FileRef:
    """A file to send, whole or as a range of lines (1-based, both ends included), inside the repository `root`."""

    path: Path
    start: int | None = None
    end: int | None = None

    @property
    def label(self) -> str:
        if self.start is None:
            return str(self.path)
        return f"{self.path}:{self.start}-{self.end}" if self.end is not None else f"{self.path}:{self.start}"


@dataclass(frozen=True)
class Request:
    """One piece of work for a connector. `files` are sent before `prompt`, so a repeated question about the same
    files reuses the provider's prompt cache; `schema` asks for a JSON answer that validates against it.
    """

    prompt: str
    mode: str = "ask"
    system: str | None = None
    files: tuple[FileRef, ...] = ()
    root: Path | None = None  # the repository the files belong to
    schema: dict[str, Any] | None = None
    model: str | None = None
    effort: str | None = None
    workdir: Path | None = None  # where a delegated task runs (a working copy, never the repository itself)
    timeout: float = DEFAULT_TIMEOUT

    def __post_init__(self) -> None:
        if self.mode not in MODES:
            raise ValueError(f"unknown mode {self.mode!r}; known: {', '.join(MODES)}")
        if not self.prompt.strip():
            raise ValueError("empty prompt")


@dataclass
class Result:
    """What a connector gave back. `text` is clipped to MAX_RESULT_CHARS; `raw_path` holds the whole answer when it
    was longer. `cost_usd` is None when the work ran on a subscription or the model has no known price.
    """

    connector: str
    model: str
    text: str = ""
    parsed: Any = None  # the JSON answer when the request had a schema
    usage: Usage = field(default_factory=Usage)
    cost_usd: float | None = None
    seconds: float = 0.0
    error: ConnectorError | None = None
    raw_path: Path | None = None
    attempts: int = 1

    @property
    def ok(self) -> bool:
        return self.error is None

    def to_dict(self) -> dict[str, Any]:
        return {
            "connector": self.connector,
            "model": self.model,
            "ok": self.ok,
            "text": self.text,
            "parsed": self.parsed,
            "usage": self.usage.to_dict(),
            "cost_usd": self.cost_usd,
            "seconds": round(self.seconds, 2),
            "error": self.error.to_dict() if self.error else None,
            "raw_path": str(self.raw_path) if self.raw_path else None,
            "attempts": self.attempts,
        }


class Connector(Protocol):
    """What the router needs from a connector. `run` never raises a ConnectorError: it returns it in the Result."""

    name: str
    access: str
    capabilities: frozenset[str]

    def available(self) -> tuple[bool, str]:
        """Say whether the connector can run now (its CLI or key is there), and why not."""
        ...

    def models(self) -> list[str]:
        """Return the models the provider offers now, asked live; raise ConnectorError when it cannot say."""
        ...

    def run(self, request: Request) -> Result:
        """Do the work of `request` and return what came back, the error included."""
        ...


# ---- files -------------------------------------------------------------------------------------------------------


def parse_file_ref(text: str, root: Path) -> FileRef:
    """Parse `path`, `path:10` or `path:10-80` (relative to `root`, or absolute inside it) into a FileRef.

    Raises:
        ConnectorError: `invalid` for a bad range, a file outside `root`, a missing file; `permission` for a file that
            looks like a secret.
    """
    m = FILE_REF.match(text.strip())
    if not m:
        raise ConnectorError("invalid", f"not a file reference: {text!r}")
    start = int(m["start"]) if m["start"] else None
    end = int(m["end"]) if m["end"] else None
    if (start is not None and start < 1) or (end is not None and start is not None and end < start):
        raise ConnectorError("invalid", f"bad line range in {text!r}")
    base = root.resolve()
    path = (base / m["path"]).resolve()
    if not path.is_relative_to(base):
        raise ConnectorError("invalid", f"{m['path']} is outside the repository")
    relative = path.relative_to(base)
    if SECRET_NAME.search(relative.as_posix()):
        raise ConnectorError("permission", f"{relative} looks like a secret: it is never sent")
    if not path.is_file():
        raise ConnectorError("invalid", f"{relative} is not a file")
    return FileRef(relative, start, end)


def pack_files(refs: Iterable[FileRef], root: Path) -> str:
    """Return the files as tagged blocks, in the order given, each whole or cut to its range.

    Raises:
        ConnectorError: `invalid` when a file cannot be read as text, or one file or all of them together are over
            MAX_FILE_BYTES / MAX_PACK_BYTES (name a range instead).
    """
    blocks: list[str] = []
    total = 0
    for ref in refs:
        raw = read_regular(root / ref.path, MAX_FILE_BYTES)
        if raw is None:
            raise ConnectorError("invalid", f"{ref.path} cannot be sent: not a regular file, or over {MAX_FILE_BYTES} bytes")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ConnectorError("invalid", f"{ref.path} is not UTF-8 text") from exc
        if ref.start is not None:
            lines = text.splitlines(keepends=True)
            text = "".join(lines[ref.start - 1 : ref.end if ref.end is not None else ref.start])
        total += len(text.encode("utf-8"))
        if total > MAX_PACK_BYTES:
            raise ConnectorError("invalid", f"the files are over {MAX_PACK_BYTES} bytes together: name ranges instead")
        blocks.append(f'<file path="{ref.label}">\n{text}{"" if text.endswith(chr(10)) else chr(10)}</file>')
    return "\n".join(blocks)


def compose(request: Request) -> str:
    """Return the text a provider receives: the files first (stable, so the provider's cache can reuse them), then the
    task, then the JSON instruction when the request has a schema.
    """
    parts = []
    if request.files:
        parts.append(pack_files(request.files, request.root or Path.cwd()))
    parts.append(request.prompt.strip())
    return "\n\n".join(parts)


# ---- results -----------------------------------------------------------------------------------------------------


def clip(text: str, *, name: str) -> tuple[str, Path | None]:
    """Return `text` cut to MAX_RESULT_CHARS, and the file that keeps the whole of it when it was cut."""
    if len(text) <= MAX_RESULT_CHARS:
        return text, None
    folder = home() / "connectors"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{clock.now().strftime('%Y%m%dT%H%M%S')}-{name}-{brief_hash(text)[:8]}.txt"
    path.write_text(text, encoding="utf-8")
    note = f"\n[... cut at {MAX_RESULT_CHARS} of {len(text)} characters; the whole answer is in {path}]"
    return text[:MAX_RESULT_CHARS] + note, path


def brief_hash(text: str) -> str:
    """Return the short hash that tells two requests apart in the log without keeping their text."""
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()[:BRIEF_HASH_CHARS]


def clean_env(keep: Iterable[str] = (), extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return the environment a provider's CLI runs with: BASE_ENV and the names in `keep` from ours, `extra` on top,
    and CHILD_ENV so the router's own hooks leave the run alone. No other variable, so no other key, crosses over.
    """
    names = set(BASE_ENV) | set(keep)
    env = {k: v for k, v in os.environ.items() if k in names}
    env.update(extra or {})
    env[CHILD_ENV] = "1"
    return env


def attempt(name: str, run_once: Callable[[], Result]) -> Result:
    """Run `run_once`, once more when it fails with a kind in RETRIED, and keep a spent quota in limits.json. Each
    connector's `run` goes through here, so every connector retries and records limits the same way.
    """
    result = run_once()
    if result.error is not None and result.error.kind in RETRIED:
        seconds = result.seconds
        result = run_once()
        result.attempts, result.seconds = 2, result.seconds + seconds
    note_limit(name, result.error)
    return result


def limit_key(name: str, model: str | None = None) -> str:
    """Return the key a quota is kept under in limits.json: the connector's name, or `name/model` for one model's."""
    return f"{name}/{model}" if model else name


def connector_of(key: str) -> str:
    """Return the connector a limits.json key belongs to (`gemini/gemini-4-carbon` -> `gemini`)."""
    return key.split("/", 1)[0]


def note_limit(name: str, error: ConnectorError | None) -> None:
    """Keep a spent quota in limits.json until its reset (or for a short while when the reset is unknown), as the
    router keeps a Claude model's: under the connector's name, or under `name/model` when it is one model's quota
    (a provider that counts per model, as Gemini does, leaves the other models free).
    """
    if error is None or error.kind != "limited":
        return
    key = limit_key(name, error.model)
    status = "rejected" if error.until is not None else "unknown"
    limits.record_failure(key, limits.Probe(status, until=error.until, window=key))


def limited_until(name: str, model: str | None = None) -> datetime | None:
    """Return until when a connector's quota is spent (the whole connector's, or `model`'s when given), or None."""
    held = limits.active()
    for key in (name, limit_key(name, model) if model else None):
        found = held.get(key) if key else None
        if found is not None:
            return found.until or found.seen
    return None


def record(
    result: Result,
    request: Request,
    *,
    access: str,
    project: str | None,
    verify: str | None = None,
    accepted: bool | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Append what one connector run spent and how it ended to connectors.jsonl, numbers and hashes only (never the
    prompt, the files or the answer), and return the record. MODEL_ROUTER_HOOK_LOG=0 keeps it off the disk.
    """
    entry: dict[str, Any] = {
        "at": clock.now().isoformat(timespec="seconds"),
        "project": project,
        "connector": result.connector,
        "access": access,
        "mode": request.mode,
        "model": result.model,
        "usage": result.usage.to_dict(),
        "cost_usd": round(result.cost_usd, 6) if result.cost_usd is not None else None,
        "seconds": round(result.seconds, 2),
        "attempts": result.attempts,
        "files": len(request.files),
        "verify": verify,  # passed / failed / none, for a delegated task
        "accepted": accepted,
        "error": result.error.kind if result.error else None,
        "brief_hash": brief_hash(request.prompt),
        **(extra or {}),
    }
    if logging_on():
        append_jsonl(home() / LOG_FILE, entry)
    return entry
