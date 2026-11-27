"""`router ask`: the command around a connector, with a fake one so nothing reaches a provider."""

import json
import subprocess

import pytest

from model_router import clock, connectors
from model_router.catalog import Usage
from model_router.cli import main
from model_router.connectors import base
from model_router.connectors.base import ConnectorError, Request, Result
from model_router.paths import home


class FakeConnector:
    name = "codex"
    access = "subscription"
    capabilities = frozenset({"ask", "schema"})

    def __init__(self, *, error=None, parsed=None):
        self.error, self.parsed, self.requests = error, parsed, []

    def run(self, request: Request) -> Result:
        self.requests.append(request)
        return Result(
            "codex",
            "gpt-test",
            text="the answer",
            parsed=self.parsed,
            usage=Usage(input_tokens=10, output_tokens=5),
            seconds=1.5,
            error=self.error,
        )


@pytest.fixture
def repo(tmp_path, monkeypatch):
    path = tmp_path / "repo"
    path.mkdir()
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    (path / "a.py").write_text("print(1)\n")
    monkeypatch.chdir(path)
    return path


def use(monkeypatch, connector):
    monkeypatch.setattr(connectors, "get", lambda name, options=None: connector)
    return connector


def records():
    path = home() / base.LOG_FILE
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_ask_prints_the_text_and_a_summary_and_records_the_run(repo, monkeypatch, capsys):
    fake = use(monkeypatch, FakeConnector())
    assert main(["ask", "codex", "what is this?", "--files", "a.py:1-1", "--model", "m1"]) == 0
    out = capsys.readouterr()
    assert out.out.strip() == "the answer"
    assert "router: codex/gpt-test · 15 tokens · subscription · 1.5s" in out.err
    assert fake.requests[0].files[0].label == "a.py:1-1" and fake.requests[0].model == "m1"
    [entry] = records()
    assert entry["mode"] == "ask" and entry["files"] == 1 and entry["project"] == str(repo.resolve())


def test_ask_reads_the_prompt_from_stdin(repo, monkeypatch, capsys):
    fake = use(monkeypatch, FakeConnector())
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO("from stdin"))
    assert main(["ask", "codex", "-"]) == 0
    assert fake.requests[0].prompt == "from stdin"


def test_ask_with_a_schema_prints_the_parsed_json(repo, monkeypatch, capsys):
    use(monkeypatch, FakeConnector(parsed={"ok": True}))
    (repo / "s.json").write_text('{"type": "object"}')
    assert main(["ask", "codex", "q", "--schema", "s.json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True}


def test_ask_json_prints_the_result(repo, monkeypatch, capsys):
    use(monkeypatch, FakeConnector())
    assert main(["ask", "codex", "q", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["model"] == "gpt-test"


def test_ask_refuses_a_bad_schema_file(repo, monkeypatch, capsys):
    use(monkeypatch, FakeConnector())
    assert main(["ask", "codex", "q", "--schema", "missing.json"]) == 2
    assert "cannot read the schema" in capsys.readouterr().err


def test_ask_never_sends_a_secret_file(repo, monkeypatch, capsys):
    fake = use(monkeypatch, FakeConnector())
    (repo / ".env").write_text("KEY=1\n")
    assert main(["ask", "codex", "q", "--files", ".env"]) == 2
    assert "looks like a secret" in capsys.readouterr().err and not fake.requests


@pytest.mark.parametrize(("kind", "code"), [("invalid", 2), ("auth", 2), ("timeout", 1), ("failed", 1)])
def test_ask_error_exit_codes(repo, monkeypatch, capsys, kind, code):
    use(monkeypatch, FakeConnector(error=ConnectorError(kind, "nope")))
    assert main(["ask", "codex", "q"]) == code
    assert f"router: codex failed ({kind}): nope" in capsys.readouterr().err
    assert records()[0]["error"] == kind


def test_ask_when_the_quota_is_held(repo, monkeypatch, capsys):
    fake = use(monkeypatch, FakeConnector())
    base.note_limit("codex", ConnectorError("limited", "spent", until=clock.now().replace(year=clock.now().year + 1)))
    assert main(["ask", "codex", "q"]) == 2
    assert "codex is over its quota until" in capsys.readouterr().err and not fake.requests


def test_ask_needs_the_ask_capability(repo, monkeypatch, capsys):
    fake = FakeConnector()
    fake.capabilities = frozenset({"delegate"})
    use(monkeypatch, fake)
    assert main(["ask", "codex", "q"]) == 2
    assert "cannot ask" in capsys.readouterr().err
