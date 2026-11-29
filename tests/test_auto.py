"""`auto`: the connector, model and effort picked from the kind and risk, only among connectors ready now."""

import json
from datetime import timedelta

import pytest

from model_router import auto, clock, connectors, inventory, limits
from model_router.catalog import Usage
from model_router.cli import main
from model_router.connectors.base import Result
from model_router.paths import home, write_config

STRONG = {"gemini": "gemini-4-neon", "codex": "gpt-5.6-terra"}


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
    # a made-up account's inventory: a strong model for high risk, the connector's own below
    inventory_file = home() / inventory.INVENTORY_FILE
    inventory_file.parent.mkdir(parents=True, exist_ok=True)
    inventory_file.write_text(json.dumps({n: {"at": 1.0, "roles": {"high": STRONG[n]}} for n in STRONG}))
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


def test_a_spent_strong_model_falls_back_to_the_connectors_own(fakes):
    fakes["gemini"].model = "pinned-by-the-user"  # a `model` setting: the connector's own, free
    until = clock.now() + timedelta(hours=8)
    limits.record_failure("gemini/gemini-4-neon", limits.Probe("rejected", until=until, window="gemini/gemini-4-neon"))
    choice = auto.choose("ask", "analysis", "high")
    assert (choice.name, choice.model) == ("gemini", None) and "gemini-4-neon: over its quota" in choice.reason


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


def test_router_ask_auto_falls_back_in_the_same_call_when_the_strong_model_is_spent(fakes, capsys):
    from model_router.connectors.base import ConnectorError

    gemini = fakes["gemini"]

    def run(request):
        gemini.requests.append(request)
        if request.model == "gemini-4-neon":
            return Result("gemini", "gemini-4-neon", error=ConnectorError("limited", "limit: 0", model="gemini-4-neon"))
        return Result("gemini", "gemini-4-hydrogen", text="the answer")

    gemini.run = run
    assert main(["ask", "auto", "q", "--kind", "analysis", "--risk", "high"]) == 0
    out = capsys.readouterr()
    assert "the answer" in out.out and "gemini-4-neon is over its quota; asking gemini's own model" in out.err
    assert [r.model for r in gemini.requests] == ["gemini-4-neon", None]


def test_a_held_role_moves_to_another_free_role_of_the_account(fakes):
    until = clock.now() + timedelta(hours=1)
    roles = {"low": "g-lite", "medium": "g-mid", "high": "g-top"}
    (home() / inventory.INVENTORY_FILE).write_text(json.dumps({"gemini": {"at": 1.0, "roles": roles}}))
    limits.record_failure("gemini/g-top", limits.Probe("rejected", until=until, window="gemini/g-top"))
    choice = auto.choose("ask", "analysis", "high")
    assert (choice.name, choice.model) == ("gemini", "g-mid") and "g-top: over its quota" in choice.reason
    for model in ("g-mid", "g-lite"):
        limits.record_failure(f"gemini/{model}", limits.Probe("rejected", until=until, window=f"gemini/{model}"))
    choice = auto.choose("ask", "analysis", "high")  # every Gemini model held: Codex instead
    assert choice.name == "codex" and "every model of this account over its quota" in choice.reason
