import json
from datetime import timedelta
from pathlib import Path

import pytest

from model_router import connectors, limits
from model_router.catalog import Usage
from model_router.connectors import base, prices
from model_router.connectors.base import ConnectorError, FileRef, Request, Result
from model_router.paths import CHILD_ENV, home, write_config


@pytest.fixture
def repo(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("one\ntwo\nthree\nfour\n")
    (tmp_path / ".env").write_text("TOKEN=x\n")
    (tmp_path / "keys").mkdir()
    (tmp_path / "keys" / "deploy.pem").write_text("-----BEGIN-----\n")
    return tmp_path


def test_file_ref_parses_ranges_inside_the_repository(repo):
    assert base.parse_file_ref("src/app.py", repo) == FileRef(Path("src/app.py"))
    assert base.parse_file_ref("src/app.py:2-3", repo).label == "src/app.py:2-3"
    assert base.parse_file_ref(str(repo / "src/app.py") + ":2", repo).label == "src/app.py:2"


@pytest.mark.parametrize("ref", ["../outside.py", "src/missing.py", "src/app.py:3-2", "src/app.py:0"])
def test_file_ref_refuses_what_is_not_a_file_of_the_repository(repo, ref):
    with pytest.raises(ConnectorError) as err:
        base.parse_file_ref(ref, repo)
    assert err.value.kind == "invalid"


@pytest.mark.parametrize("ref", [".env", "keys/deploy.pem"])
def test_secrets_are_never_sent(repo, ref):
    with pytest.raises(ConnectorError) as err:
        base.parse_file_ref(ref, repo)
    assert err.value.kind == "permission"


def test_pack_puts_files_first_cut_to_their_range(repo):
    request = Request("What does it do?", files=(base.parse_file_ref("src/app.py:2-3", repo),), root=repo)
    text = base.compose(request)
    assert text.startswith('<file path="src/app.py:2-3">\ntwo\nthree\n</file>')
    assert text.endswith("What does it do?")


def test_pack_refuses_too_much(repo, monkeypatch):
    monkeypatch.setattr(base, "MAX_PACK_BYTES", 5)
    with pytest.raises(ConnectorError) as err:
        base.pack_files([FileRef(Path("src/app.py"))], repo)
    assert err.value.kind == "invalid"


def test_long_answers_stay_on_disk(state):
    text, path = base.clip("x" * (base.MAX_RESULT_CHARS + 10), name="gemini")
    assert path is not None and path.read_text() == "x" * (base.MAX_RESULT_CHARS + 10)
    assert len(text) < base.MAX_RESULT_CHARS + 400 and str(path) in text
    assert base.clip("short", name="gemini") == ("short", None)


def test_clean_env_carries_no_other_keys(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "secret")
    monkeypatch.setenv("GEMINI_API_KEY", "g")
    env = base.clean_env(keep=["GEMINI_API_KEY"])
    assert "ANTHROPIC_API_KEY" not in env and env["GEMINI_API_KEY"] == "g" and env[CHILD_ENV] == "1"


def test_attempt_retries_bad_output_once_and_keeps_a_spent_quota(state):
    calls = []

    def bad() -> Result:
        calls.append(1)
        return Result("codex", "m", error=ConnectorError("bad_output", "no JSON"), seconds=1.0)

    result = base.attempt("codex", bad)
    assert len(calls) == 2 and result.attempts == 2 and result.seconds == 2.0

    until = base.clock.now() + timedelta(hours=2)
    base.attempt("codex", lambda: Result("codex", "m", error=ConnectorError("limited", "quota", until=until)))
    assert limits.active()["codex"].until == until
    assert base.limited_until("codex") == until


def test_permission_errors_are_not_retried():
    calls = []

    def refused() -> Result:
        calls.append(1)
        return Result("codex", "m", error=ConnectorError("permission", "sandbox"))

    assert not base.attempt("codex", refused).ok and len(calls) == 1


def test_record_keeps_numbers_and_hashes_only(state):
    request = Request("secret plan for the payments table", files=(FileRef(Path("a.py")),))
    result = Result("gemini", "gemini-4-hydrogen", text="the answer", usage=Usage(10, 5, 2, 0), cost_usd=0.001)
    base.record(result, request, access="api", project="/repo")
    line = (home() / base.LOG_FILE).read_text()
    entry = json.loads(line)
    assert entry["connector"] == "gemini" and entry["files"] == 1 and entry["usage"]["cache_read"] == 2
    assert "secret plan" not in line and "the answer" not in line


def test_unknown_error_kinds_are_refused():
    with pytest.raises(ValueError):
        ConnectorError("oops", "x")


def test_registry_knows_its_connectors_and_reads_their_settings(state):
    assert connectors.names() == ["gemini", "codex"]
    assert connectors.configured() == []
    write_config(connectors={"codex": {"command": "codex"}})
    assert connectors.configured() == ["codex"] and connectors.settings("codex") == {"command": "codex"}
    with pytest.raises(ConnectorError) as err:
        connectors.get("nope")
    assert err.value.kind == "invalid"


def test_prices_come_from_config_first_and_unknown_models_have_no_cost(state):
    usage = Usage(input_tokens=1_000_000, output_tokens=1_000_000, cache_read_tokens=1_000_000)
    assert prices.cost("gemini", "gemini-4-hydrogen", usage) == pytest.approx(1.5 + 7.5 + 0.075)
    assert prices.cost("gemini", "gemini-9-future", usage) is None
    write_config(connectors={"gemini": {"prices": {"gemini-9-future": [1, 2, 0.5]}}})
    assert prices.cost("gemini", "gemini-9-future", usage) == pytest.approx(3.5)


def test_forget_drops_one_hold_and_leaves_the_rest(state):
    until = base.clock.now() + timedelta(hours=2)
    limits.record_failure("gemini", limits.Probe("rejected", until=until, window="gemini"))
    limits.record_failure("codex", limits.Probe("rejected", until=until, window="codex"))
    assert limits.forget("gemini") and not limits.forget("gemini")
    assert "gemini" not in limits.active() and "codex" in limits.active()


def test_router_limits_forget_releases_one_hold(state, capsys):
    from model_router.cli import main

    until = base.clock.now() + timedelta(days=7)
    limits.record_failure("gemini/gemini-4-neon", limits.Probe("rejected", until=until, window="gemini/gemini-4-neon"))
    assert main(["limits", "--forget", "gemini/gemini-4-neon"]) == 0
    assert "released" in capsys.readouterr().out and not limits.active()
