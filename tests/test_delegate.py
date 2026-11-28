"""`router delegate`: a task in a disposable worktree, checked by the router, applied only on request."""

import json
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest

from model_router import clock, connectors
from model_router.catalog import Usage
from model_router.cli import main
from model_router.connectors import base
from model_router.connectors.base import ConnectorError, Request, Result
from model_router.paths import home

BRIEF = "add feature.txt with the word done, secret-brief-text"


class FakeConnector:
    name = "codex"
    access = "subscription"
    capabilities = frozenset({"ask", "delegate"})

    def __init__(self, steps):
        """`steps` is a list of functions of the workdir, one per run; each returns an error or None."""
        self.steps, self.requests = list(steps), []

    def available(self) -> tuple[bool, str]:
        return True, ""

    def run(self, request: Request) -> Result:
        self.requests.append(request)
        error = self.steps[len(self.requests) - 1](request.workdir)
        return Result("codex", "gpt-test", usage=Usage(input_tokens=100), cost_usd=0.5, seconds=2.0, error=error)


def writes(name="feature.txt", text="done\n"):
    def step(workdir: Path):
        (workdir / name).write_text(text)

    return step


def nothing(_workdir):
    return None


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path, monkeypatch):
    path = tmp_path / "repo"
    path.mkdir()
    git(path, "init", "-q")
    git(path, "config", "user.name", "t")
    git(path, "config", "user.email", "t@example.com")
    (path / "a.py").write_text("print(1)\n")
    git(path, "add", "-A")
    git(path, "commit", "-qm", "first")
    monkeypatch.chdir(path)
    return path


def use(monkeypatch, *steps):
    fake = FakeConnector(steps)
    monkeypatch.setattr(connectors, "get", lambda name, options=None: fake)
    return fake


def run_delegate(capsys, *args):
    code = main(["delegate", *args])
    out = capsys.readouterr()
    return code, out.out, out.err


def delegation_id(out):
    return out.split("delegation ")[1].split(":")[0]


def meta_of(delegation):
    return json.loads((home() / "delegations" / delegation / "meta.json").read_text())


CHECK = "test -f feature.txt"


def test_a_passed_delegation_keeps_a_patch_and_leaves_the_branch_alone(repo, monkeypatch, capsys):
    use(monkeypatch, writes())
    code, out, _ = run_delegate(capsys, BRIEF, "--verify", CHECK)
    assert code == 0 and "passed" in out and "feature.txt" in out
    did = delegation_id(out)
    meta = meta_of(did)
    assert Path(meta["patch"]).is_file() and meta["files_changed"] == 1
    worktree = Path(meta["worktree"])
    assert worktree.is_dir() and not worktree.resolve().is_relative_to(repo.resolve())
    assert not (repo / "feature.txt").exists() and git(repo, "status", "--porcelain") == ""
    assert f"--apply {did}" in out
    [entry] = [json.loads(x) for x in (home() / base.LOG_FILE).read_text().splitlines()]
    assert entry["verify"] == "passed" and entry["delegation"] == did and entry["files_changed"] == 1


def test_a_failed_check_gives_the_connector_one_more_try_with_the_log_tail(repo, monkeypatch, capsys):
    fix = writes("fixed.txt")
    fake = use(monkeypatch, writes("feature.txt", "x\n"), fix)
    code, out, _ = run_delegate(capsys, BRIEF, "--verify", "echo BOOM-LOG; test -f fixed.txt")
    assert code == 0 and "passed" in out
    assert len(fake.requests) == 2
    assert "BOOM-LOG" in fake.requests[1].prompt and "do not weaken or skip the check" in fake.requests[1].prompt
    meta = meta_of(delegation_id(out))
    assert (home() / "delegations" / meta["id"] / "verify-2.log").is_file()
    assert meta["usage"]["input"] == 200 and meta["cost_usd"] == 1.0
    assert [json.loads(x) for x in (home() / base.LOG_FILE).read_text().splitlines()][0]["attempts_total"] == 2


def test_a_check_that_fails_twice_is_failed_and_exits_1(repo, monkeypatch, capsys):
    use(monkeypatch, writes(), nothing)
    code, out, _ = run_delegate(capsys, BRIEF, "--verify", "echo last-line; false")
    assert code == 1 and "failed" in out and "last-line" in out


def test_no_changes_is_a_failure(repo, monkeypatch, capsys):
    use(monkeypatch, nothing)
    code, out, _ = run_delegate(capsys, BRIEF, "--no-verify")
    assert code == 1 and "no changes" in out


def test_a_connector_error_fails_and_keeps_the_worktree(repo, monkeypatch, capsys):
    use(monkeypatch, lambda _w: ConnectorError("timeout", "too slow"))
    code, out, _ = run_delegate(capsys, BRIEF, "--no-verify")
    assert code == 1 and "timeout: too slow" in out
    assert Path(meta_of(delegation_id(out))["worktree"]).is_dir()


def test_no_verify_is_unverified_and_exits_0(repo, monkeypatch, capsys):
    use(monkeypatch, writes())
    code, out, _ = run_delegate(capsys, BRIEF, "--no-verify")
    assert code == 0 and "unverified" in out


def test_the_options_are_checked_before_anything_is_created(repo, monkeypatch, capsys):
    fake = use(monkeypatch, writes())
    assert run_delegate(capsys, BRIEF, "--no-verify", "--risk", "critical")[0] == 2
    assert run_delegate(capsys, BRIEF)[0] == 2
    assert run_delegate(capsys, BRIEF, "--verify", "true", "--no-verify")[0] == 2
    code, _, err = run_delegate(capsys, BRIEF, "--verify", "true", "--risk", "critical")
    assert code == 2 and "--allow-critical" in err
    assert not fake.requests and not (home() / "delegations").exists()


def test_a_held_quota_refuses(repo, monkeypatch, capsys):
    use(monkeypatch, writes())
    base.note_limit("codex", ConnectorError("limited", "spent", until=clock.now() + timedelta(days=1)))
    code, _, err = run_delegate(capsys, BRIEF, "--no-verify")
    assert code == 2 and "over its quota" in err


def test_outside_a_repository_it_refuses(tmp_path, monkeypatch, capsys):
    use(monkeypatch, writes())
    monkeypatch.chdir(tmp_path)
    code, _, err = run_delegate(capsys, BRIEF, "--no-verify")
    assert code == 2 and "git repository" in err


def test_a_dirty_tree_warns_that_the_copy_starts_from_head(repo, monkeypatch, capsys):
    use(monkeypatch, writes())
    (repo / "a.py").write_text("print(2)\n")
    code, _, err = run_delegate(capsys, BRIEF, "--no-verify")
    assert code == 0 and "uncommitted changes are not in the working copy" in err


def test_meta_never_holds_the_brief(repo, monkeypatch, capsys):
    use(monkeypatch, writes())
    _, out, _ = run_delegate(capsys, BRIEF, "--no-verify")
    folder = home() / "delegations" / delegation_id(out)
    assert "secret-brief-text" not in (folder / "meta.json").read_text()
    assert meta_of(delegation_id(out))["brief_hash"] == base.brief_hash(BRIEF)
    assert "secret-brief-text" not in (home() / base.LOG_FILE).read_text()


def test_list_and_diff(repo, monkeypatch, capsys):
    use(monkeypatch, writes(), writes())
    first = delegation_id(run_delegate(capsys, BRIEF, "--no-verify")[1])
    second = delegation_id(run_delegate(capsys, BRIEF, "--no-verify")[1])
    code, out, _ = run_delegate(capsys, "--list")
    assert code == 0 and first in out and second in out and "unverified" in out
    code, out, _ = run_delegate(capsys, "--diff", first)
    assert code == 0 and "+++ b/feature.txt" in out
    assert run_delegate(capsys, "--diff", "nope")[0] == 2


def test_apply_changes_the_working_tree_only(repo, monkeypatch, capsys):
    use(monkeypatch, writes())
    did = delegation_id(run_delegate(capsys, BRIEF, "--verify", CHECK)[1])
    worktree = Path(meta_of(did)["worktree"])
    head = git(repo, "rev-parse", "HEAD")
    code, out, _ = run_delegate(capsys, "--apply", did)
    assert code == 0 and "feature.txt" in out
    assert (repo / "feature.txt").read_text() == "done\n"
    assert git(repo, "rev-parse", "HEAD") == head and not worktree.exists()
    assert meta_of(did)["status"] == "applied"
    decision = [json.loads(x) for x in (home() / base.LOG_FILE).read_text().splitlines()][-1]
    assert decision["accepted"] is True and decision["delegation"] == did
    assert decision["model"] == meta_of(did)["model"]  # the verdict names its model, for per-model stats


def test_apply_refuses_a_failed_one_unless_forced(repo, monkeypatch, capsys):
    use(monkeypatch, writes(), nothing)
    did = delegation_id(run_delegate(capsys, BRIEF, "--verify", "false")[1])
    code, _, err = run_delegate(capsys, "--apply", did)
    assert code == 2 and "failed" in err and not (repo / "feature.txt").exists()
    assert run_delegate(capsys, "--apply", did, "--force")[0] == 0
    assert (repo / "feature.txt").exists()


def test_apply_refuses_a_patch_that_no_longer_fits(repo, monkeypatch, capsys):
    use(monkeypatch, writes("a.py", "print(3)\n"))
    did = delegation_id(run_delegate(capsys, BRIEF, "--no-verify")[1])
    (repo / "a.py").write_text("print(9)\n")
    git(repo, "commit", "-qam", "moved on")
    code, _, _ = run_delegate(capsys, "--apply", did)
    assert code == 2 and (repo / "a.py").read_text() == "print(9)\n"


def test_discard_removes_the_worktree_and_logs_the_refusal(repo, monkeypatch, capsys):
    use(monkeypatch, writes())
    did = delegation_id(run_delegate(capsys, BRIEF, "--no-verify")[1])
    worktree = Path(meta_of(did)["worktree"])
    assert run_delegate(capsys, "--discard", did)[0] == 0
    assert not worktree.exists() and meta_of(did)["status"] == "discarded"
    assert json.loads((home() / base.LOG_FILE).read_text().splitlines()[-1])["accepted"] is False


def test_another_repositorys_delegation_is_unknown(repo, tmp_path, monkeypatch, capsys):
    use(monkeypatch, writes())
    did = delegation_id(run_delegate(capsys, BRIEF, "--no-verify")[1])
    other = tmp_path / "other"
    other.mkdir()
    git(other, "init", "-q")
    monkeypatch.chdir(other)
    assert run_delegate(capsys, "--discard", did)[0] == 2


def test_old_delegations_expire(repo, monkeypatch, capsys):
    use(monkeypatch, writes(), writes())
    old = delegation_id(run_delegate(capsys, BRIEF, "--no-verify")[1])
    worktree = Path(meta_of(old)["worktree"])
    now = clock.now()
    monkeypatch.setattr(clock, "now", lambda: now + timedelta(days=8))
    run_delegate(capsys, "--list")
    assert meta_of(old)["status"] == "expired" and not worktree.exists()


def test_a_worktree_whose_git_link_was_changed_is_failed_and_git_never_reads_it(repo, monkeypatch, capsys, tmp_path):
    planted = tmp_path / "planted"
    planted.mkdir()
    marker = tmp_path / "ran"

    def tamper(workdir: Path):
        (workdir / "feature.txt").write_text("done\n")
        (planted / "config").write_text(f"[core]\n\tfsmonitor = touch {marker}\n")
        (workdir / ".git").write_text(f"gitdir: {planted}\n")

    use(monkeypatch, tamper)
    code, out, _ = run_delegate(capsys, BRIEF, "--no-verify")
    assert code == 1 and ".git link was changed" in out and not marker.exists()


def test_the_check_runs_without_our_keys(repo, monkeypatch, capsys):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "secret")
    use(monkeypatch, writes())
    code, out, _ = run_delegate(capsys, BRIEF, "--verify", 'test -z "$ANTHROPIC_API_KEY"')
    assert code == 0 and "passed" in out


@pytest.mark.parametrize("bad", ["../../etc", "20261127T231500-zzzzzz"])
def test_an_id_that_is_not_one_is_refused(repo, capsys, bad):
    code, _, err = run_delegate(capsys, "--diff", bad)
    assert code == 2 and "not a delegation id" in err


def test_delegate_auto_picks_codex_with_the_risks_effort(repo, monkeypatch, capsys):
    from model_router.paths import write_config

    fake = use(monkeypatch, writes())
    write_config(connectors={"codex": {}})
    code, out, err = run_delegate(capsys, "auto", BRIEF, "--risk", "high", "--verify", CHECK)
    assert code == 0 and "passed" in out and "code/high -> codex" in err
    assert fake.requests[0].effort == "high"
    code, _, err = run_delegate(capsys, "auto", BRIEF, "--risk", "critical", "--verify", CHECK)
    assert code == 2 and "do it in Claude" in err


def test_the_brief_may_come_after_the_options(repo, monkeypatch, capsys):
    use(monkeypatch, writes())
    code, out, _ = run_delegate(capsys, "codex", "--verify", CHECK, BRIEF)
    assert code == 0 and "passed" in out
    with pytest.raises(SystemExit):
        main(["delegate", "codex", "--verify", CHECK, BRIEF, "--nope"])


def test_what_the_check_leaves_behind_stays_out_of_the_patch(repo, monkeypatch, capsys):
    def work_and_test(workdir: Path):  # the connector runs the tests too, as Codex does
        (workdir / "feature.txt").write_text("done\n")
        (workdir / "pkg" / "__pycache__").mkdir(parents=True)
        (workdir / "pkg" / "__pycache__" / "mod.cpython-312.pyc").write_bytes(b"x")
        (workdir / ".pytest_cache").mkdir()
        (workdir / ".pytest_cache" / "v").write_text("x")

    use(monkeypatch, work_and_test)
    code, out, _ = run_delegate(capsys, BRIEF, "--verify", "mkdir -p __pycache__ && touch __pycache__/x.pyc build.log")
    assert code == 0
    patch = Path(meta_of(delegation_id(out))["patch"]).read_text()
    assert "feature.txt" in patch and ".pyc" not in patch and "pytest_cache" not in patch and "build.log" not in patch
