"""`router config --connector`, and the connector lines of `doctor`, `stats` and `usage`, with a fake connector."""

import json
from datetime import timedelta

import pytest

from model_router import clock, connectors
from model_router.catalog import Usage
from model_router.cli import main
from model_router.connectors import base
from model_router.connectors.base import ConnectorError, Result
from model_router.paths import claude_profile, home, read_config, write_config


class Fake:
    name = "codex"
    access = "subscription"
    capabilities = frozenset({"ask"})

    def __init__(self, *, ok=True, error=None):
        self.ok, self.error, self.calls = ok, error, 0

    def available(self):
        return (True, "codex 1.0") if self.ok else (False, "no codex on PATH")

    def run(self, request):
        self.calls += 1
        return Result("codex", "gpt-test", text="ok", seconds=0.5, error=self.error)


def _use(monkeypatch, fake):
    monkeypatch.setattr(connectors, "get", lambda name, options=None: fake)


def test_config_sets_types_and_removes_keys(capsys):
    assert main(["config", "--connector", "codex", "model=gpt-x", "retries=2", "sandbox=true", "models=a, b"]) == 0
    assert read_config()["connectors"]["codex"] == {"model": "gpt-x", "retries": 2, "sandbox": True, "models": ["a", "b"]}
    main(["config", "--connector", "codex", "model=none"])
    assert "model" not in read_config()["connectors"]["codex"]
    assert "connector codex: configured" in capsys.readouterr().out


def test_config_with_no_pairs_configures_and_off_removes():
    main(["config", "--connector", "gemini"])
    assert read_config()["connectors"] == {"gemini": {}}
    assert connectors.configured() == ["gemini"]
    main(["config", "--connector", "gemini", "off"])
    assert connectors.configured() == []


@pytest.mark.parametrize("pair", ["api_key=x", "TOKEN=x", "client_secret=x"])
def test_config_refuses_secrets(pair, capsys):
    assert main(["config", "--connector", "codex", pair]) == 2
    assert "secret never goes in config.json" in capsys.readouterr().err
    assert "connectors" not in read_config()


def test_config_refuses_an_unknown_connector_and_a_bare_pair(capsys):
    with pytest.raises(SystemExit):
        main(["config", "--connector", "nope"])
    assert main(["config", "--connector", "codex", "oops"]) == 2
    assert "key=value" in capsys.readouterr().err


def test_plain_config_shows_connectors(capsys):
    write_config(connectors={"codex": {"model": "m"}})
    main(["config"])
    out = capsys.readouterr().out
    assert "connector codex: configured (model=m)" in out and "connector gemini: not configured" in out


def test_doctor_has_no_connector_lines_when_none_is_configured(capsys):
    main(["doctor"])
    assert "connector" not in capsys.readouterr().out


def test_doctor_reports_available_and_unavailable_connectors(monkeypatch, capsys):
    write_config(connectors={"codex": {}})
    _use(monkeypatch, Fake())
    main(["doctor"])
    assert "ok     connector codex: available (codex 1.0)" in capsys.readouterr().out
    _use(monkeypatch, Fake(ok=False))
    main(["doctor"])
    out = capsys.readouterr().out
    assert "warn   connector codex: not available (no codex on PATH)" in out and "FAIL   connector" not in out


def test_doctor_shows_the_quota_hold(monkeypatch, capsys):
    write_config(connectors={"codex": {}})
    _use(monkeypatch, Fake())
    monkeypatch.setattr(base, "limited_until", lambda name: clock.now() + timedelta(hours=1))
    main(["doctor"])
    assert "quota held until" in capsys.readouterr().out


def test_doctor_live_asks_only_available_connectors(monkeypatch, capsys):
    write_config(connectors={"codex": {}, "gemini": {}})
    fakes = {"codex": Fake(), "gemini": Fake(ok=False)}
    monkeypatch.setattr(connectors, "get", lambda name, options=None: fakes[name])
    main(["doctor", "--live"])
    out = capsys.readouterr().out
    assert fakes["codex"].calls == 1 and fakes["gemini"].calls == 0
    assert "live call (connector codex): ok" in out
    fakes["codex"].error = ConnectorError("limited", "quota")
    assert main(["doctor", "--live"]) == 1
    assert "FAIL   live call (connector codex): limited" in capsys.readouterr().out


def test_doctor_live_asks_again_after_one_timeout(monkeypatch, capsys):
    write_config(connectors={"codex": {}})
    fake = Fake(error=ConnectorError("timeout", "slow"))
    _use(monkeypatch, fake)
    assert main(["doctor", "--live"]) == 1
    assert fake.calls == 2 and "FAIL   live call (connector codex): timeout: slow (twice)" in capsys.readouterr().out

    answers = iter([ConnectorError("timeout", "slow"), None])
    fake = Fake()
    fake.run = lambda request: Result("codex", "gpt-test", text="ok", seconds=0.5, error=next(answers))
    _use(monkeypatch, fake)
    main(["doctor", "--live"])
    assert "ok     live call (connector codex): ok in 0.5s (after a timeout)" in capsys.readouterr().out


def test_doctor_live_does_not_ask_again_after_another_error(monkeypatch):
    write_config(connectors={"codex": {}})
    fake = Fake(error=ConnectorError("limited", "quota"))
    _use(monkeypatch, fake)
    main(["doctor", "--live"])
    assert fake.calls == 1


def test_doctor_warns_when_a_connector_cannot_load(monkeypatch, capsys):
    write_config(connectors={"codex": {}})

    def boom(name, options=None):
        raise ConnectorError("unavailable", "cannot load")

    monkeypatch.setattr(connectors, "get", boom)
    main(["doctor"])
    assert "warn   connector codex: not available" in capsys.readouterr().out


def _log(*records):
    home().mkdir(parents=True, exist_ok=True)
    (home() / base.LOG_FILE).write_text("".join(json.dumps(r) + "\n" for r in records))


def _run(at, **over):
    return {
        "at": at.isoformat(),
        "connector": "codex",
        "model": "gpt-x",
        "usage": Usage(input_tokens=100, output_tokens=50).to_dict(),
        "cost_usd": 0.5,
        "seconds": 2.0,
        "error": None,
        "verify": None,
        **over,
    }


def test_stats_without_a_connector_log_prints_no_table(capsys):
    main(["stats"])
    assert "Connectors" not in capsys.readouterr().out


def test_stats_tables_connectors(capsys):
    now = clock.now()
    _log(
        _run(now, delegation="d1", verify="passed"),
        _run(now, delegation="d2", verify="failed", cost_usd=None, seconds=4.0),
        _run(now, error="failed", seconds=3.0),
        {"at": now.isoformat(), "delegation": "d1", "connector": "codex", "model": "gpt-x", "accepted": True},
        {"at": now.isoformat(), "delegation": "d2", "connector": "codex", "model": "gpt-x", "accepted": False},
        _run(now, model="gpt-y"),
        {"at": now.isoformat(), "delegation": "d3", "connector": "codex", "model": "gpt-y", "accepted": True},
        _run(now, model="default"),
        {"at": now.isoformat(), "delegation": "d0", "connector": "codex", "accepted": False},  # before 0.32: no model
    )
    main(["stats"])
    rows = {ln.split()[1]: ln.split() for ln in capsys.readouterr().out.splitlines() if ln.startswith("codex")}
    assert rows["gpt-x"] == ["codex", "gpt-x", "3", "1", "1/1/0", "1/2", "450", "$1.00", "3.0"]
    assert rows["gpt-y"][5] == "1/1" and rows["default"][5] == "0/1"  # each model its own verdicts


def test_stats_shows_a_dash_when_no_cost_is_known(capsys):
    _log(_run(clock.now(), cost_usd=None))
    main(["stats"])
    line = next(ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("codex"))
    assert line.split()[-2] == "-"


def _transcript(name, entries):
    path = claude_profile() / "projects" / "p" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(e) + "\n" for e in entries))


def _call(uid, *, side):
    return {
        "timestamp": clock.now().isoformat(),
        "isSidechain": side,
        "uuid": uid,
        "message": {
            "role": "assistant",
            "id": uid,
            "model": "claude-opus-5-5",
            "usage": {"input_tokens": 100, "output_tokens": 100},
        },
    }


def test_usage_splits_chat_subagents_and_connectors(capsys):
    _transcript("a.jsonl", [_call("m1", side=False), _call("m2", side=True)])
    _log(_run(clock.now()), _run(clock.now() - timedelta(days=30)))
    main(["usage"])
    out = capsys.readouterr().out
    assert "the baseline to measure what delegating saves" in out
    rows = {ln.split("  ")[0].strip(): ln for ln in out.splitlines()}
    assert "200" in rows["main chat"] and "200" in rows["Claude subagents (sidechains)"]
    assert "150" in rows["connectors (other providers)"] and "1" in rows["connectors (other providers)"].split()


def test_config_takes_where_a_key_is_kept(state):
    assert (
        main(
            ["config", "--connector", "gemini", "key_env=MY_GEMINI_KEY", "keychain_service=gemini-work", "max_output_tokens=4096"]
        )
        == 0
    )
    assert connectors.settings("gemini") == {
        "key_env": "MY_GEMINI_KEY",
        "keychain_service": "gemini-work",
        "max_output_tokens": 4096,
    }
