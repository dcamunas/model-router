"""The Codex connector, against a fake `subprocess.run`: the real CLI is never started."""

import json
import subprocess
from pathlib import Path

import pytest

from model_router import connectors, limits
from model_router.connectors import codex
from model_router.connectors.base import ConnectorError, FileRef, Request, Result
from model_router.connectors.codex import CODEX_VERSION, CodexConnector

SIGNED_OUT = "\n".join(
    [
        '{"type":"thread.started","thread_id":"t1"}',
        '{"type":"turn.started"}',
        '{"type":"error","message":"Reconnecting... 2/5 (unexpected status 401 Unauthorized: Missing bearer or basic '
        'authentication in header, url: wss://api.openai.com/v1/responses)"}',
        '{"type":"turn.failed","error":{"message":"unexpected status 401 Unauthorized: Missing bearer or basic '
        'authentication in header, url: wss://api.openai.com/v1/responses"}}',
    ]
)


def completed(input_tokens: int, cached: int, output: int) -> str:
    usage = {"input_tokens": input_tokens, "cached_input_tokens": cached, "output_tokens": output, "reasoning_output_tokens": 0}
    return json.dumps({"type": "turn.completed", "usage": usage})


def message(text: str) -> str:
    return json.dumps({"type": "item.completed", "item": {"id": "i", "type": "agent_message", "text": text}})


class Fake:
    """Stand in for subprocess.run: record each call, write the `-o` file when asked, answer with what it was given."""

    def __init__(self, stdout: str = "", returncode: int = 0, stderr: str = "", last: str | None = None, raises=None) -> None:
        self.stdout, self.returncode, self.stderr, self.last, self.raises = stdout, returncode, stderr, last, raises
        self.calls: list[dict] = []

    def __call__(self, argv, **kwargs):
        call = {"argv": list(argv), **kwargs}
        if "-C" in argv:
            cwd = Path(argv[argv.index("-C") + 1])
            call["cwd_existed"] = cwd.is_dir()
            call["cwd_entries"] = sorted(p.name for p in cwd.iterdir()) if cwd.is_dir() else []
        if "--output-schema" in argv:
            call["schema"] = json.loads(Path(argv[argv.index("--output-schema") + 1]).read_text())
        self.calls.append(call)
        if self.raises is not None:
            raise self.raises
        if self.last is not None and "-o" in argv:
            Path(argv[argv.index("-o") + 1]).write_text(self.last)
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, self.stderr)


def connector(fake: Fake, **settings) -> CodexConnector:
    return CodexConnector({"command": "codex", **settings}, run=fake, which=lambda name: None)


def err(result: Result) -> ConnectorError:
    assert result.error is not None
    return result.error


def flag(argv: list[str], name: str) -> str:
    return argv[argv.index(name) + 1]


def test_ask_runs_read_only_in_an_empty_directory_with_the_files_inlined(state, tmp_path):
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "app.py").write_text("one\ntwo\n")
    stdout = "\n".join([completed(1000, 400, 20), "not json at all", completed(500, 100, 30)])
    fake = Fake(stdout, last="the answer\n")
    request = Request("What does it do?", files=(FileRef(Path("src/app.py")),), root=repo)

    result = connector(fake).run(request)

    call = fake.calls[0]
    argv = call["argv"]
    assert argv[:3] == ["codex", "exec", "--json"] and argv[-1] == "-"
    assert flag(argv, "-s") == "read-only"
    assert [argv[i + 1] for i, a in enumerate(argv) if a == "--disable"] == ["shell_tool", "unified_exec"]
    cwd = Path(flag(argv, "-C"))
    assert call["cwd_existed"] and call["cwd_entries"] == []
    assert cwd != repo and not cwd.exists()
    assert '<file path="src/app.py">\none\ntwo\n</file>' in call["input"] and call["input"].endswith("What does it do?")
    assert result.ok and result.text == "the answer"
    assert (result.usage.input_tokens, result.usage.output_tokens, result.usage.cache_read_tokens) == (1000, 50, 500)
    assert result.model == "default" and result.cost_usd is None


def test_text_falls_back_to_the_last_agent_message(state):
    result = connector(Fake("\n".join([message("first"), message("second"), completed(1, 0, 1)]))).run(Request("q"))
    assert result.text == "second"


def test_delegate_runs_in_the_working_copy_with_the_shell(state, tmp_path):
    fake = Fake(completed(10, 0, 5), last="done")
    result = connector(fake).run(Request("fix it", mode="delegate", workdir=tmp_path))
    argv = fake.calls[0]["argv"]
    assert result.ok and flag(argv, "-s") == "workspace-write" and Path(flag(argv, "-C")) == tmp_path
    assert "--disable" not in argv and "sandbox_workspace_write.network_access=false" in argv
    assert fake.calls[0]["input"] == "fix it" and tmp_path.exists()


@pytest.mark.parametrize("workdir", [None, "missing"])
def test_delegate_needs_an_existing_working_copy(state, tmp_path, workdir):
    fake = Fake()
    request = Request("fix it", mode="delegate", workdir=tmp_path / workdir if workdir else None)
    result = connector(fake).run(request)
    assert result.error and result.error.kind == "invalid" and "working copy" in result.error.message and not fake.calls


def test_model_and_effort_come_from_the_request_then_the_settings(state):
    fake = Fake(completed(1, 0, 1), last="x")
    connector(fake, model="gpt-6-luna", effort="low").run(Request("q", model="gpt-6.1-sol", effort="max"))
    connector(fake, model="gpt-6-luna", effort="low").run(Request("q"))
    first, second = (c["argv"] for c in fake.calls)
    assert flag(first, "-m") == "gpt-6.1-sol" and 'model_reasoning_effort="xhigh"' in first
    assert flag(second, "-m") == "gpt-6-luna" and 'model_reasoning_effort="low"' in second
    assert 'approval_policy="never"' in first
    bare = Fake(completed(1, 0, 1), last="x")
    assert connector(bare).run(Request("q")).model == "default" and "-m" not in bare.calls[0]["argv"]


def test_a_schema_is_handed_over_and_the_answer_parsed(state):
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}}
    fake = Fake(completed(1, 0, 1), last='{"ok": true}')
    result = connector(fake).run(Request("q", schema=schema))
    assert fake.calls[0]["schema"] == schema and result.parsed == {"ok": True} and result.ok


def test_an_answer_that_is_not_json_is_tried_twice_then_bad_output(state):
    fake = Fake(completed(1, 0, 1), last="sorry, no JSON")
    result = connector(fake).run(Request("q", schema={"type": "object"}))
    assert result.error and result.error.kind == "bad_output" and result.attempts == 2 and len(fake.calls) == 2


def test_signed_out_stream_is_an_auth_error(state):
    result = connector(Fake(SIGNED_OUT, returncode=1)).run(Request("q"))
    assert result.error and result.error.kind == "auth" and "401" in result.error.message


def test_a_spent_quota_is_limited_and_kept(state):
    stdout = '{"type":"turn.failed","error":{"message":"You have hit your usage limit. Try again later."}}'
    result = connector(Fake(stdout, returncode=1)).run(Request("q"))
    assert result.error and result.error.kind == "limited" and result.error.until is None
    assert "codex" in limits.active()


def test_a_refused_action_is_permission_and_the_rest_is_failed(state):
    denied = '{"type":"turn.failed","error":{"message":"sandbox denied the write"}}'
    assert err(connector(Fake(denied, returncode=1)).run(Request("q"))).kind == "permission"
    broken = connector(Fake("", returncode=2, stderr="boom\n" + "x" * 500)).run(Request("q"))
    assert err(broken).kind == "failed" and len(err(broken).message) == 300
    last_line = connector(Fake("", returncode=2, stderr="first\nsecond")).run(Request("q"))
    assert err(last_line).message == "second"


def test_timeout_and_a_missing_command(state):
    expired = subprocess.TimeoutExpired("codex", 5)
    assert err(connector(Fake(raises=expired)).run(Request("q", timeout=5))).kind == "timeout"
    assert err(connector(Fake(raises=FileNotFoundError("codex"))).run(Request("q"))).kind == "unavailable"
    nothing = CodexConnector({}, run=Fake(), which=lambda name: None)
    assert err(nothing.run(Request("q"))).kind == "unavailable"


def test_only_the_needed_keys_reach_the_cli(state, monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_HOME"):
        monkeypatch.setenv(name, "v")
    fake = Fake(completed(1, 0, 1), last="x")
    connector(fake).run(Request("q"))
    connector(fake, access="api").run(Request("q"))
    subscription, api = (c["env"] for c in fake.calls)
    assert "ANTHROPIC_API_KEY" not in subscription and "OPENAI_API_KEY" not in api
    assert "CODEX_API_KEY" not in subscription and api["CODEX_API_KEY"] == "v"
    assert subscription["CODEX_HOME"] == "v"


def test_the_command_is_resolved_in_order():
    def has(*found: str):
        return lambda name: name if name in found else None

    assert CodexConnector({"command": "/opt/bin/codex --x"}, which=has("codex")).command() == ["/opt/bin/codex", "--x"]
    assert CodexConnector({}, which=has("codex", "npx")).command() == ["codex"]
    assert CodexConnector({}, which=has("npx")).command() == ["npx", "-y", f"@openai/codex@{CODEX_VERSION}"]
    assert CodexConnector({}, which=has()).command() is None


def test_available_reports_the_login(state):
    out = Fake("Logged in using ChatGPT\nmore", returncode=0)
    assert connector(out).available() == (True, "Logged in using ChatGPT")
    assert out.calls[0]["argv"] == ["codex", "login", "status"] and out.calls[0]["timeout"] == 60
    ok, why = connector(Fake("Not logged in", returncode=1)).available()
    assert not ok and "codex login" in why
    assert connector(Fake(raises=FileNotFoundError("codex"))).available()[0] is False
    assert connector(Fake(raises=subprocess.TimeoutExpired("codex", 60))).available()[0] is False
    assert CodexConnector({}, which=lambda name: None).available() == (
        False,
        "codex not found: install it, or set connectors.codex.command",
    )


def test_models_come_from_the_settings_only():
    assert CodexConnector({"models": ["gpt-6.1-sol"]}).models() == ["gpt-6.1-sol"]
    with pytest.raises(codex.ConnectorError) as err:
        CodexConnector({}).models()
    assert err.value.kind == "unavailable"


def test_cost_only_with_api_access_and_a_priced_model(state):
    stdout = completed(1_000_000, 0, 1_000_000)
    subscription = connector(Fake(stdout, last="x"), model="gpt-6.1-terra").run(Request("q"))
    assert subscription.cost_usd is None
    api = connector(Fake(stdout, last="x"), access="api", model="gpt-6.1-terra").run(Request("q"))
    assert api.cost_usd == pytest.approx(6.0)
    unnamed = connector(Fake(stdout, last="x"), access="api").run(Request("q"))
    assert unnamed.cost_usd is None


def test_unknown_access_is_refused():
    with pytest.raises(ValueError):
        CodexConnector({"access": "free"})


def test_the_registry_builds_it(state):
    built = connectors.get("codex", {"command": "codex"})
    assert isinstance(built, CodexConnector) and built.name == "codex" and built.access == "subscription"
    assert built.capabilities == {"ask", "delegate", "schema"}


def test_models_come_from_the_clis_list_of_the_account_without_the_hidden_ones(monkeypatch, tmp_path):
    import json as _json
    import os

    entries = [
        {"slug": "gpt-reserve", "visibility": "hide", "priority": 1},
        {"slug": "gpt-5.6-terra", "visibility": "list", "priority": 3},
        {"slug": "gpt-6-luna", "visibility": "list", "priority": 2},
    ]
    (Path(os.environ["CODEX_HOME"]) / "models_cache.json").write_text(_json.dumps({"models": entries}))
    connector = CodexConnector({})
    assert connector.models() == ["gpt-6-luna", "gpt-5.6-terra"] and connector.model == "gpt-6-luna"
    assert CodexConnector({"model": "gpt-5.6-luna"}).model == "gpt-5.6-luna"
