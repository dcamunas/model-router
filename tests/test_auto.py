"""`auto`: the connector, model and effort picked from the kind and risk, only among connectors ready now."""

from datetime import timedelta

import pytest

from model_router import auto, clock, connectors, limits
from model_router.catalog import Usage
from model_router.cli import main
from model_router.connectors.base import Result
from model_router.paths import write_config


class Fake:
    access = "api"
    capabilities = frozenset({"ask", "schema"})

    def __init__(self, name, ok=True):
        self.name, self.ok, self.requests = name, ok, []

    def available(self):
        return self.ok, "" if self.ok else "no key"

    def run(self, request):
        self.requests.append(request)
        return Result(self.name, request.model or "own", text="the answer", usage=Usage(input_tokens=5))


@pytest.fixture
def fakes(state, monkeypatch):
    made = {"gemini": Fake("gemini"), "codex": Fake("codex")}
    made["codex"].capabilities = frozenset({"ask", "delegate", "schema"})
    monkeypatch.setattr(connectors, "get", lambda name, options=None: made[name])
    write_config(connectors={"gemini": {}, "codex": {}})
    return made


def test_effort_is_the_higher_of_kind_and_risk():
    assert auto.effort_for("summarize", "low") == "low"
    assert auto.effort_for("summarize", "high") == "high"
    assert auto.effort_for("review", "low") == "high"


def test_ask_goes_to_gemini_with_the_strong_model_only_at_high_risk(fakes):
    low = auto.choose("ask", "extract", "low")
    assert (low.name, low.model, low.effort) == ("gemini", None, "low")
    high = auto.choose("ask", "analysis", "high")
    assert (high.name, high.model, high.effort) == ("gemini", "gemini-4-neon", "high")


def test_ask_falls_back_to_codex_and_says_why(fakes):
    fakes["gemini"].ok = False
    choice = auto.choose("ask", "summarize", "medium")
    assert choice.name == "codex" and "gemini: no key" in choice.reason


def test_a_held_quota_or_nothing_set_up_leaves_it_to_claude(fakes):
    limits.record_failure("codex", limits.Probe("rejected", until=clock.now() + timedelta(hours=1), window="codex"))
    with pytest.raises(auto.ChoiceError, match="do it in Claude"):
        auto.choose("delegate", "code", "medium")
    write_config(connectors=None)
    with pytest.raises(auto.ChoiceError, match="not set up"):
        auto.choose("ask", "search", "low")


@pytest.mark.parametrize(
    ("mode", "kind", "risk"), [("ask", "review", "critical"), ("delegate", "summarize", "low"), ("ask", "agentic", "low")]
)
def test_what_auto_never_hands_out(fakes, mode, kind, risk):
    with pytest.raises(auto.ChoiceError):
        auto.choose(mode, kind, risk)


def test_auto_models_in_config_replace_the_table(fakes):
    write_config(connectors={"gemini": {"auto_models": {"high": "gemini-4-argon"}}, "codex": {}})
    assert auto.choose("ask", "review", "high").model == "gemini-4-argon"


def test_router_ask_auto_runs_the_choice_and_says_it(fakes, capsys):
    assert main(["ask", "auto", "What does it do?", "--kind", "analysis", "--risk", "high"]) == 0
    out = capsys.readouterr()
    assert "the answer" in out.out and "router: auto: analysis/high -> gemini/gemini-4-neon, effort high" in out.err
    [request] = fakes["gemini"].requests
    assert request.model == "gemini-4-neon" and request.effort == "high"


def test_router_ask_auto_keeps_what_the_user_set_and_needs_kind_and_risk(fakes, capsys):
    assert main(["ask", "auto", "q", "--kind", "extract", "--risk", "low", "--effort", "medium"]) == 0
    assert fakes["gemini"].requests[0].effort == "medium"
    assert main(["ask", "auto", "q"]) == 2
    assert "needs --kind and --risk" in capsys.readouterr().err
