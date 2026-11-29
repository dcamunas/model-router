"""`router ask auto` and `router delegate auto`: the connector, model and effort picked from the task's kind and risk.

Like the start table of the Claude subagents, this table is an assumption until real runs correct it:

- A question (`ask`) goes to Gemini, else to Codex. Low and medium risk run on the connector's own model (for Gemini
  gemini-4-hydrogen, which has a free tier); high risk on its strongest listed one (gemini-4-neon). The effort is the
  higher of what the kind needs (a summary little, a review a lot) and what the risk asks.
- A delegated task (`delegate`) is code or agentic work, and goes to Codex with the effort of its risk.
- Critical work is never picked here: it stays in Claude, where a second model can cross-check it.

The models come first from what this account offers, discovered and probed (`inventory.py`); the table below is the
fallback until the first discovery. A connector is a candidate only when config.json sets it up, it is available
(installed, signed in or with its key) and not over its quota. `connectors.<name>.auto_models` in config.json,
`{"low": m, "medium": m, "high": m}`, replaces both for that connector.
"""

from __future__ import annotations

from dataclasses import dataclass

from . import connectors, inventory, limits
from .connectors.base import limited_until

EFFORTS: tuple[str, ...] = ("low", "medium", "high", "xhigh")
ASK_ORDER: tuple[str, ...] = ("gemini", "codex")
DELEGATE_ORDER: tuple[str, ...] = ("codex",)
DELEGATED_KINDS = frozenset({"code", "agentic"})
KIND_EFFORT: dict[str, str] = {
    "classify": "low",
    "extract": "low",
    "summarize": "low",
    "chat": "low",
    "search": "medium",
    "write": "medium",
    "code": "medium",
    "agentic": "medium",
    "review": "high",
    "analysis": "high",
}
RISK_EFFORT: dict[str, str] = {"low": "low", "medium": "medium", "high": "high"}
# None: the connector's own model (its `model` setting, or the CLI's default)
MODELS: dict[str, dict[str, str | None]] = {
    "gemini": {"low": None, "medium": None, "high": "gemini-4-neon"},
    "codex": {"low": None, "medium": None, "high": "gpt-5.6-terra"},
}


class ChoiceError(ValueError):
    """No connector can take the task as asked; the message says why and what to do instead."""


@dataclass(frozen=True)
class Choice:
    """The connector, model (None: its own) and effort picked for a task, and the reason in one line."""

    name: str
    model: str | None
    effort: str
    reason: str


def _ready(name: str) -> tuple[bool, str]:
    """Say whether connector `name` can take work now, and why not when it cannot."""
    if name not in connectors.configured():
        return False, "not set up"
    if name in limits.active():
        return False, "over its quota"
    try:
        ok, why = connectors.get(name).available()
    except Exception as exc:  # noqa: BLE001 - a connector that cannot even load is simply not a candidate
        return False, f"cannot load: {exc}"
    return ok, why or "not available"


def _model(name: str, risk: str) -> str | None:
    """Return the model for `name` at `risk`: config.json's `auto_models` first, then the role this account's
    inventory gives (`inventory.py`), then the table, for a connector not discovered yet.
    """
    own = connectors.settings(name).get("auto_models")
    if isinstance(own, dict) and isinstance(own.get(risk), str):
        return own[risk]
    found = inventory.roles(name)
    if found:
        return found.get(risk)
    return MODELS.get(name, {}).get(risk)


def _own_model(name: str) -> str | None:
    """Return the model a connector runs when none is asked (its `model` setting, or its built-in default)."""
    try:
        own = getattr(connectors.get(name), "model", None) or connectors.settings(name).get("model")
    except Exception:  # noqa: BLE001 - a connector that cannot load has no model to speak of
        return None
    return own if isinstance(own, str) else None


def effort_for(kind: str, risk: str) -> str:
    """Return the higher of the effort the kind needs and the effort the risk asks."""
    wanted = (KIND_EFFORT.get(kind, "medium"), RISK_EFFORT.get(risk, "medium"))
    return max(wanted, key=EFFORTS.index)


def choose(mode: str, kind: str, risk: str) -> Choice:
    """Return the connector, model and effort for a task of `kind` and `risk` in `mode` (ask or delegate).

    Raises:
        ChoiceError: critical risk, a kind the mode does not take, or no connector ready.
    """
    if risk == "critical":
        raise ChoiceError("critical work is not handed out automatically: do it in Claude, with a cross-check")
    if mode == "delegate" and kind not in DELEGATED_KINDS:
        raise ChoiceError(f"a {kind} task is not delegated: use `router ask auto`, or do it in Claude")
    if mode == "ask" and kind == "agentic":
        raise ChoiceError("agentic work is not one question: use `router delegate auto`, or do it in Claude")
    skipped: list[str] = []
    for name in ASK_ORDER if mode == "ask" else DELEGATE_ORDER:
        ok, why = _ready(name)
        model = _model(name, risk) if ok else None
        if ok and model and limited_until(name, model):
            skipped.append(f"{model}: over its quota")  # a per-model quota: the connector's own model may be free
            model = None
        if ok and limited_until(name, _own_model(name)):
            ok, why = False, f"{_own_model(name)} over its quota"
        if not ok:
            skipped.append(f"{name}: {why}")
            continue
        effort = effort_for(kind, risk)
        reason = f"{kind}/{risk} -> {name}/{model or 'its own model'}, effort {effort}"
        return Choice(name, model, effort, reason + (f" ({'; '.join(skipped)})" if skipped else ""))
    raise ChoiceError(f"no connector ready ({'; '.join(skipped)}): do it in Claude")
