"""`router delegate`: a whole coding task handed to another provider's connector, in a disposable worktree.

The connector works in a detached git worktree outside the repository, started from HEAD. The router itself runs the
check (`--verify`), gives the connector one more try with the log's tail when it fails, and keeps the change as a patch.
Nothing reaches the user's branch until `apply`, and even then only the working tree changes: never a commit.

State lives in `<home>/delegations/<id>/`: `meta.json` (never the brief, only its hash), `changes.patch` and the
`verify-N.log` files. The worktree is at `<home>/worktrees/<id>`.
"""

from __future__ import annotations

import json
import re
import secrets
import shutil
import subprocess
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any  # Any: decoded JSON (meta.json)

from . import clock, connectors
from .catalog import Usage
from .connectors import base
from .connectors.base import Connector, ConnectorError, Request, Result
from .paths import append_jsonl, home, logging_on, read_json, replace_file

DEFAULT_CONNECTOR = "codex"
DEFAULT_VERIFY_TIMEOUT = 900.0
EXPIRES_AFTER = timedelta(days=7)
RISKS: tuple[str, ...] = ("low", "medium", "high", "critical")
APPLIABLE = ("passed", "unverified")
OPEN_STATUSES = ("running", "passed", "failed", "unverified")  # never applied nor discarded: the ones that expire
TAIL_FOR_RETRY = 3000  # characters of the check's output the connector sees on its second try
TAIL_SHOWN_LINES = 20
STAT_SHOWN_LINES = 40
GIT_FAILURE = "git failed"
# Caches and builds that tests and tools leave in the worktree, the connector's own runs included: never part of the
# patch, whatever the repository ignores. Git pathspecs, so no setting of the user's repository changes.
ARTIFACTS: tuple[str, ...] = (
    "__pycache__",
    "*.pyc",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "node_modules",
    ".venv",
    "*.egg-info",
    ".DS_Store",
)
STAGE: tuple[str, ...] = (
    "add",
    "-A",
    "--",
    ".",
    *(f":(exclude,glob){pattern}" for name in ARTIFACTS for pattern in (f"**/{name}", f"**/{name}/**")),
)
DELEGATION_ID = re.compile(r"^\d{8}T\d{6}-[0-9a-f]{6}$")
# The connector can write anything in its worktree, the `.gitattributes` and the `.git` link included: git commands
# run there by the router never start a hook, an fsmonitor or an external diff or textconv program it could plant.
SAFE_GIT = ("-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-c", "diff.external=")


class DelegateError(ValueError):
    """A delegate command that cannot run as asked; the CLI prints the message and exits with 2."""


@dataclass
class Delegation:
    """What a delegated run left: its `meta` (what meta.json keeps), the check's output tail and warnings to print."""

    meta: dict[str, Any]  # Any: the JSON that meta.json keeps
    tail: str = ""
    warnings: list[str] = field(default_factory=list)

    @property
    def id(self) -> str:
        return str(self.meta["id"])

    @property
    def status(self) -> str:
        return str(self.meta["status"])


# ---- git and state -----------------------------------------------------------------------------------------------


def _git(repo: Path | str, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    """Run `git -C repo args` and return it; with `check`, a failure raises DelegateError with its last stderr line."""
    done = subprocess.run(  # noqa: S603 - fixed argv, no shell
        ["git", *SAFE_GIT, "-C", str(repo), *args],  # noqa: S607
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="surrogateescape",
        check=False,
    )
    if check and done.returncode != 0:
        lines = (done.stderr or done.stdout).strip().splitlines()
        raise DelegateError(lines[-1] if lines else GIT_FAILURE)
    return done


def _state(delegation_id: str) -> Path:
    return home() / "delegations" / delegation_id


def _worktree(delegation_id: str) -> Path:
    return home() / "worktrees" / delegation_id


def _save(meta: dict[str, Any]) -> None:
    folder = _state(str(meta["id"]))
    folder.mkdir(parents=True, exist_ok=True)
    replace_file(folder / "meta.json", json.dumps(meta, indent=2, ensure_ascii=False) + "\n")


def _all() -> list[dict[str, Any]]:
    """Return the meta of every delegation on this machine, newest first."""
    folder = home() / "delegations"
    metas = [read_json(p / "meta.json") for p in folder.iterdir()] if folder.is_dir() else []
    return sorted((m for m in metas if m.get("id")), key=lambda m: str(m.get("created")), reverse=True)


def _remove_worktree(meta: dict[str, Any]) -> None:
    """Remove a delegation's worktree, through git when its repository is still there, and the folder anyway."""
    path = Path(str(meta.get("worktree") or ""))
    project = Path(str(meta.get("project") or ""))
    if project.is_dir():
        _git(project, "worktree", "remove", "--force", str(path), check=False)
    if meta.get("worktree") and path.exists():
        shutil.rmtree(path, ignore_errors=True)


def _log_decision(meta: dict[str, Any], *, accepted: bool) -> None:
    if logging_on():
        append_jsonl(
            home() / base.LOG_FILE,
            {
                "at": clock.now().isoformat(timespec="seconds"),
                "delegation": meta["id"],
                "connector": meta["connector"],
                "model": meta.get("model"),
                "accepted": accepted,
            },
        )


def housekeeping(repo: Path | str) -> None:
    """Prune the repository's stale worktree records and expire the delegations older than a week never applied."""
    _git(repo, "worktree", "prune", check=False)
    limit = clock.now() - EXPIRES_AFTER
    for meta in _all():
        created = clock.parse_moment(meta.get("created"))
        if meta.get("status") in OPEN_STATUSES and created is not None and created < limit:
            _remove_worktree(meta)
            meta["status"] = "expired"
            _save(meta)


def _worktree_git(meta: dict[str, Any], *args: str) -> subprocess.CompletedProcess[str]:
    """Run git in a delegation's worktree after checking that its `.git` link is still the one git wrote.

    Raises:
        DelegateError: the link was changed (it could point git at a config the connector wrote), or git failed.
    """
    worktree = Path(str(meta["worktree"]))
    link = worktree / ".git"
    if link.is_symlink() or not link.is_file() or link.read_text(encoding="utf-8", errors="replace") != meta.get("gitlink"):
        raise DelegateError(f"the worktree's .git link was changed during the task; nothing of it is kept ({worktree})")
    return _git(worktree, *args)


def _find(repo: Path | str, delegation_id: str) -> dict[str, Any]:
    if not DELEGATION_ID.match(delegation_id):
        raise DelegateError(f"{delegation_id!r} is not a delegation id (`router delegate --list`)")
    meta = read_json(_state(delegation_id) / "meta.json")
    if not meta or meta.get("project") != str(repo):
        raise DelegateError(f"no delegation {delegation_id!r} in this repository (`router delegate --list`)")
    return meta


# ---- run ---------------------------------------------------------------------------------------------------------


def _preflight(name: str, *, verify: str | None, no_verify: bool, risk: str | None, allow_critical: bool) -> Connector:
    """Check the options and the connector before anything is created, and return the connector."""
    if verify is None and not no_verify:
        raise DelegateError('pass --verify "CMD" (the check that proves the change), or --no-verify to go without one')
    if verify is not None and no_verify:
        raise DelegateError("--verify and --no-verify exclude each other")
    if risk == "critical" and not allow_critical:
        raise DelegateError("a critical task is not delegated without a cross-check: do it in Claude, or pass --allow-critical")
    try:
        connector = connectors.get(name)
    except ConnectorError as exc:
        raise DelegateError(exc.message) from exc
    if "delegate" not in connector.capabilities:
        raise DelegateError(f"{name} cannot take a delegated task")
    until = base.limited_until(name)
    if until is not None:
        raise DelegateError(f"{name} is over its quota until {clock.local(until)}")
    return connector


def _combine(first: Result, second: Result | None) -> Result:
    """Return one Result that sums the usage, cost and time of both runs and keeps the last one's outcome."""
    if second is None:
        return first
    costs = [c for c in (first.cost_usd, second.cost_usd) if c is not None]
    return Result(
        connector=second.connector,
        model=second.model,
        usage=first.usage + second.usage,
        cost_usd=sum(costs) if costs else None,
        seconds=first.seconds + second.seconds,
        error=second.error,
        attempts=first.attempts + second.attempts,
    )


def _check(command: str, worktree: Path, timeout: float, log: Path, env: dict[str, str]) -> tuple[bool, str]:
    """Run the user's check in the worktree, keep its output in `log`, and say whether it passed.

    It runs code the connector wrote, so it gets the clean environment (`base.clean_env`), not ours with its keys.
    """
    try:
        done = subprocess.run(  # noqa: S602 - the user's own --verify command
            command, shell=True, cwd=worktree, capture_output=True, text=True, timeout=timeout, check=False, env=env
        )
        output, ok = (done.stdout or "") + (done.stderr or ""), done.returncode == 0
    except subprocess.TimeoutExpired as exc:
        partial = [p.decode("utf-8", "replace") if isinstance(p, bytes) else (p or "") for p in (exc.stdout, exc.stderr)]
        output, ok = "".join(partial) + f"\n[the check timed out after {timeout:g} s]", False
    log.write_text(output, encoding="utf-8")
    return ok, output


def _checked(meta: dict[str, Any], command: str, timeout: float, log: Path, env: dict[str, str]) -> tuple[bool, str]:
    """Stage what the connector changed, run the check, then drop what the check left behind (caches, builds), so the
    patch holds the connector's work only. Files the repository ignores stay, as a later check may reuse them.
    """
    _worktree_git(meta, *STAGE)
    result = _check(command, Path(str(meta["worktree"])), timeout, log, env)
    _worktree_git(meta, "clean", "-fd")
    return result


def _retry_prompt(brief: str, command: str, output: str) -> str:
    return (
        f"{brief}\n\nThe check `{command}` failed after your change. Its output ends with:\n"
        f"```\n{output[-TAIL_FOR_RETRY:]}\n```\n"
        "Fix the cause; do not weaken or skip the check."
    )


@dataclass
class _Run:
    """The state of one delegation while it runs."""

    connector: Connector
    request: Request
    meta: dict[str, Any]
    result: Result
    env: dict[str, str] = field(default_factory=dict)  # what the check runs with
    runs: int = 1
    tail: str = ""


def _work_and_verify(run: _Run, brief: str, command: str | None, verify_timeout: float) -> None:
    """Run the connector, then the check, and once more the connector with the check's tail when it failed."""
    state = _state(str(run.meta["id"]))
    run.result = run.connector.run(run.request)
    if run.result.error is not None:
        run.meta["status"], run.meta["reason"] = "failed", f"{run.result.error.kind}: {run.result.error.message}"
        return
    if command is None:
        run.meta["status"] = "unverified"
        return
    worktree = Path(str(run.meta["worktree"]))
    ok, output = _checked(run.meta, command, verify_timeout, state / "verify-1.log", run.env)
    if not ok:
        retry = Request(
            _retry_prompt(brief, command, output),
            mode="delegate",
            workdir=worktree,
            model=run.request.model,
            effort=run.request.effort,
            timeout=run.request.timeout,
        )
        run.result, run.runs = _combine(run.result, run.connector.run(retry)), 2
        if run.result.error is not None:
            run.meta["status"], run.meta["reason"] = "failed", f"{run.result.error.kind}: {run.result.error.message}"
            return
        ok, output = _checked(run.meta, command, verify_timeout, state / "verify-2.log", run.env)
    run.tail = "" if ok else "\n".join(output.rstrip().splitlines()[-TAIL_SHOWN_LINES:])
    run.meta["status"] = "passed" if ok else "failed"
    if not ok:
        run.meta["reason"] = f"the check `{command}` fails"


def _keep_patch(meta: dict[str, Any]) -> None:
    """Save the worktree's change against the base commit as a patch, with its stat; no change makes it `failed`."""
    base_commit = str(meta["base"])
    diff = ("diff", "--cached", "--no-ext-diff", "--no-textconv")
    _worktree_git(meta, *STAGE)
    patch = _worktree_git(meta, *diff, "--binary", base_commit).stdout
    path = _state(str(meta["id"])) / "changes.patch"
    path.write_text(patch, encoding="utf-8", errors="surrogateescape")
    meta["patch"] = str(path)
    meta["stat"] = _worktree_git(meta, *diff, "--stat", base_commit).stdout.strip()
    meta["files_changed"] = len(_worktree_git(meta, *diff, "--numstat", base_commit).stdout.splitlines())
    if not patch.strip():
        meta["status"], meta["reason"] = "failed", "no changes"


def start(
    repo: str,
    brief: str,
    *,
    name: str = DEFAULT_CONNECTOR,
    verify: str | None = None,
    no_verify: bool = False,
    risk: str | None = None,
    allow_critical: bool = False,
    model: str | None = None,
    effort: str | None = None,
    timeout: float | None = None,
    verify_timeout: float = DEFAULT_VERIFY_TIMEOUT,
) -> Delegation:
    """Hand `brief` to connector `name` in a new worktree of `repo`, check it, and keep the change as a patch.

    Raises:
        DelegateError: the options are wrong, the connector cannot take the task or is over its quota, or git failed.
    """
    if not brief.strip():
        raise DelegateError("no brief given")
    connector = _preflight(name, verify=verify, no_verify=no_verify, risk=risk, allow_critical=allow_critical)
    housekeeping(repo)
    warnings = []
    if _git(repo, "status", "--porcelain").stdout.strip():
        warnings.append("uncommitted changes are not in the working copy: it starts from HEAD")
    delegation_id = f"{clock.now().strftime('%Y%m%dT%H%M%S')}-{secrets.token_hex(3)}"
    worktree = _worktree(delegation_id)
    worktree.parent.mkdir(parents=True, exist_ok=True)
    base_commit = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "worktree", "add", "--detach", str(worktree), "HEAD")
    meta: dict[str, Any] = {
        "id": delegation_id,
        "project": repo,
        "connector": name,
        "model": model,
        "base": base_commit,
        "worktree": str(worktree),
        "status": "running",
        "reason": None,
        "created": clock.now().isoformat(timespec="seconds"),
        "verify": verify,
        "risk": risk,
        "patch": None,
        "stat": "",
        "brief_hash": base.brief_hash(brief),
        "gitlink": (worktree / ".git").read_text(encoding="utf-8"),
    }
    _save(meta)
    request = Request(
        brief, mode="delegate", workdir=worktree, model=model, effort=effort, timeout=timeout or base.DEFAULT_TIMEOUT
    )
    env = base.clean_env(keep=connectors.settings(name).get("verify_env") or ())
    run = _Run(connector, request, meta, Result(name, model or ""), env)
    tampered = False
    try:
        _work_and_verify(run, brief, verify, verify_timeout)
    except DelegateError as exc:  # a tampered worktree, or git failing there: nothing of it is kept
        meta["status"], meta["reason"], tampered = "failed", str(exc), True
    if run.result.error is None and not tampered:
        try:
            _keep_patch(meta)
        except DelegateError as exc:  # a tampered worktree, or git failing there: nothing of it is applied
            meta["status"], meta["reason"] = "failed", str(exc)
    meta.update(model=run.result.model or model, usage=run.result.usage.to_dict(), cost_usd=run.result.cost_usd)
    _save(meta)
    base.record(
        run.result,
        request,
        access=connector.access,
        project=repo,
        verify=str(meta["status"]),
        extra={"delegation": delegation_id, "files_changed": meta.get("files_changed", 0), "attempts_total": run.runs},
    )
    return Delegation(meta, run.tail, warnings)


# ---- what the user does with a delegation ------------------------------------------------------------------------


def render(delegation: Delegation) -> str:
    """Return the short text `router delegate` prints, which goes back into Claude's context."""
    meta = delegation.meta
    usage = Usage(**{f"{k}_tokens": v for k, v in (meta.get("usage") or {}).items()})
    cost = meta.get("cost_usd")
    lines = [f"delegation {delegation.id}: {delegation.status} ({meta['connector']}/{meta.get('model') or '?'})"]
    if meta.get("reason"):
        lines.append(f"reason: {meta['reason']}")
    stat = str(meta.get("stat") or "").splitlines()
    if stat:
        lines += stat[:STAT_SHOWN_LINES] + (
            [f"[... {len(stat) - STAT_SHOWN_LINES} more lines]"] if len(stat) > STAT_SHOWN_LINES else []
        )
    if delegation.tail:
        lines += ["the check ends with:", delegation.tail]
    if meta.get("patch"):
        lines.append(f"patch: {meta['patch']}")
    lines.append(f"{usage.total} tokens · {'$' + format(cost, '.4f') if cost is not None else 'subscription'}")
    lines.append(f"next: router delegate --diff {delegation.id} | --apply {delegation.id} | --discard {delegation.id}")
    return "\n".join(lines)


def listing(repo: str) -> str:
    """Return this repository's delegations, newest first, one per line."""
    housekeeping(repo)
    rows = [m for m in _all() if m.get("project") == repo]
    if not rows:
        return "no delegations"
    return "\n".join(
        f"{m['id']}  {m.get('status', '?'):<10}  {m.get('connector', '?'):<8}  {m.get('created', '')}  "
        f"{m.get('files_changed', 0)} files"
        for m in rows
    )


def diff(repo: str, delegation_id: str) -> str:
    """Return a delegation's patch, clipped to what goes back into the chat (the file's path when it is cut)."""
    housekeeping(repo)
    meta = _find(repo, delegation_id)
    path = Path(str(meta.get("patch") or ""))
    if not meta.get("patch") or not path.is_file():
        raise DelegateError(f"delegation {delegation_id} has no patch")
    text, _ = base.clip(path.read_text(encoding="utf-8", errors="replace"), name=f"delegation-{delegation_id}")
    return text


def apply(repo: str, delegation_id: str, *, force: bool = False) -> str:
    """Apply a delegation's patch to the repository's working tree (never a commit), drop its worktree and return the
    diff stat of the repository.

    Raises:
        DelegateError: the delegation is not one to apply, or the patch does not fit the repository.
    """
    housekeeping(repo)
    meta = _find(repo, delegation_id)
    if meta.get("status") not in APPLIABLE and not (force and meta.get("status") == "failed"):
        raise DelegateError(f"delegation {delegation_id} is {meta.get('status')}: only a passed or unverified one is applied")
    patch = Path(str(meta.get("patch") or ""))
    if not meta.get("patch") or not patch.is_file() or not patch.read_text(encoding="utf-8", errors="replace").strip():
        raise DelegateError(f"delegation {delegation_id} has no changes to apply")
    if _git(repo, "rev-parse", "HEAD").stdout.strip() != meta["base"]:
        checked = _git(repo, "apply", "--check", "--3way", str(patch))  # a conflict is reported but exits 0
        if "conflict" in (checked.stderr + checked.stdout).lower():
            raise DelegateError(f"the patch conflicts with what changed in the repository since {str(meta['base'])[:8]}")
    _git(repo, "apply", "--3way", str(patch))
    _remove_worktree(meta)
    meta["status"] = "applied"
    _save(meta)
    _log_decision(meta, accepted=True)
    return _git(repo, "diff", "--stat", "HEAD").stdout.strip()


def discard(repo: str, delegation_id: str) -> None:
    """Drop a delegation's worktree and mark it discarded."""
    housekeeping(repo)
    meta = _find(repo, delegation_id)
    _remove_worktree(meta)
    meta["status"] = "discarded"
    _save(meta)
    _log_decision(meta, accepted=False)
