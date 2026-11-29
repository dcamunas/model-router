"""Routing policy: which cell starts a task. Everything is a table you can read and edit, and a project's tuning
(`projects.py`) moves a start cell where its subagents keep failing. A critical review that would run on the chat's
own model moves to the judge cell (the strongest available model at its recommended effort unless configured) on another model, so
the check stays a cross-check between models. The judge does not have to outrank the worker: it has to be
independent and good enough, and it never thinks above `xhigh`.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any  # Any: a tuning file's decoded JSON (`projects.load_tuning`)

from . import limits
from .catalog import (
    AUTO_EFFORTS,
    EFFORTS,
    MODELS,
    Cell,
    available_models,
    lattice,
    listed_models,
    nearest_effort,
    parse_cell,
    resolve_model,
    unknown_listed,
    worker_cell,
)
from .paths import read_config
from .task import Task

# Start cell by kind x risk. Read: "classification at medium risk starts on Haiku at medium effort".
START: dict[str, dict[str, str]] = {
    "classify": {"low": "haiku/low", "medium": "haiku/medium", "high": "sonnet/low", "critical": "sonnet/medium"},
    "extract": {"low": "haiku/medium", "medium": "sonnet/low", "high": "sonnet/medium", "critical": "opus/low"},
    "summarize": {"low": "haiku/medium", "medium": "sonnet/low", "high": "sonnet/medium", "critical": "opus/low"},
    "search": {"low": "haiku/medium", "medium": "sonnet/low", "high": "sonnet/medium", "critical": "opus/low"},
    "chat": {"low": "sonnet/low", "medium": "sonnet/low", "high": "sonnet/medium", "critical": "opus/low"},
    "write": {"low": "sonnet/low", "medium": "sonnet/medium", "high": "opus/low", "critical": "opus/medium"},
    "code": {"low": "sonnet/medium", "medium": "opus/low", "high": "opus/medium", "critical": "opus/high"},
    "review": {"low": "opus/low", "medium": "opus/low", "high": "opus/medium", "critical": "opus/high"},
    "analysis": {"low": "sonnet/medium", "medium": "opus/low", "high": "opus/medium", "critical": "fable/low"},
    "agentic": {"low": "opus/medium", "medium": "opus/high", "high": "fable/low", "critical": "fable/high"},
    "unknown": {"low": "sonnet/low", "medium": "sonnet/medium", "high": "opus/low", "critical": "opus/high"},
}
# A task never starts below this capability, whatever a project's tuning says.
FLOOR: dict[str, str] = {"high": "sonnet/low", "critical": "opus/medium"}
# The effort no start goes below unless `router config --min-effort` raises it: the table's own choices.
DEFAULT_MIN_EFFORT = "low"
# How much checking each risk calls for; a review at `full` gets the cross-check of the hook (`hook._cross_review`).
VERIFY_BY_RISK: dict[str, str] = {"low": "none", "medium": "none", "high": "light", "critical": "full"}

# The cross-check judge is the most capable model the user has available, at the effort its provider recommends (the
# catalogue's `default_effort`: Opus medium, Fable high), unless `judge` in config.json names one. No model or effort
# is fixed here: an account with a stronger model gets it, one without gets the best it has. Nothing measured a judge
# at a higher effort doing better, and on the bench of 21/10/2026 Opus at low and at medium solved the same share.
JUDGE_MAX_EFFORT = "xhigh"  # a judge reads and decides; thinking above this on a verdict is cost, not accuracy


@dataclass
class Plan:
    """What the router does with one task: the cell it starts on, plus the reasons `router plan` prints."""

    start: Cell
    rationale: list[str] = field(default_factory=list)


def _at(model: str, effort: str) -> Cell:
    """Return `model` at `effort`, or at the nearest effort its door accepts: a cell that names an effort the door
    ignores would be priced and recorded as something other than what is sent.
    """
    return Cell(model, nearest_effort(effort, MODELS[model].efforts))


def _by_tier(cells: list[Cell]) -> list[str]:
    """Return the models of `cells`, once each, by tier, then by name, so that the choice never depends on set order."""
    return sorted({c.model for c in cells}, key=lambda m: (MODELS[m].tier, m))


def _cap_effort(cell: Cell) -> Cell:
    capped = EFFORTS[min(cell.effort_rank, EFFORTS.index(JUDGE_MAX_EFFORT))]
    return _at(cell.model, capped)


def models_note() -> str | None:
    """Return the note a plan carries when the models setting names models the catalogue does not know (a typo, an
    older version's model), or None when every name is known.
    """
    unknown = unknown_listed()
    if not unknown:
        return None
    if len(unknown) == len(listed_models()):
        return (
            f"the models setting lists no model this router knows ({', '.join(unknown)}): every Claude model "
            "is used; `router config --models` fixes it"
        )
    return f"the models setting names models this router does not know, ignored: {', '.join(unknown)}"


def default_judge_cell(models: Iterable[str] | None = None) -> Cell:
    """Return the strongest model among `models` (the available ones when None) at its recommended effort, capped at
    JUDGE_MAX_EFFORT, whatever the settings say. A model over its usage limit is not among the available ones, so
    the judge steps down to the next until its window resets.
    """
    avail = [resolve_model(m) for m in (available_models() if models is None else models)]
    if not avail:
        avail = list(MODELS)
    top = max(avail, key=lambda m: (MODELS[m].tier, m))
    return _cap_effort(_at(top, MODELS[top].default_effort))


def default_judge(models: Iterable[str] | None = None) -> Cell:
    """Return the configured judge cell: `judge` in config.json, else the strongest available model;
    its effort is capped at JUDGE_MAX_EFFORT and its model replaced by the nearest one in `models` (the
    available models when None) when this installation lacks it.

    Raises:
        UnknownModelError: the configured model is not in the catalogue.
        ValueError: the configured effort does not exist.
    """
    raw = read_config().get("judge")
    if not raw:
        return default_judge_cell(models)
    return _cap_effort(worker_cell(parse_cell(str(raw)), models))


def _full_judge(worker: Cell, *, judge: Cell, cells: list[Cell]) -> Cell:
    """Return `judge` when the worker is on another model; else the next model up at low effort, else the model
    below at the judge's effort, else the strongest other cell of the worker's model up to JUDGE_MAX_EFFORT, else the
    worker's own.
    """
    if worker.model != judge.model:
        return judge
    models = _by_tier(cells)
    above = [m for m in models if MODELS[m].tier > worker.tier]
    if above:
        return _at(above[0], "low")
    below = [m for m in models if MODELS[m].tier < worker.tier]
    if below:  # the highest tier below
        return _at(max(below, key=lambda m: MODELS[m].tier), judge.effort)
    # one model only: independence comes from another cell, the strongest a judge may use (a judge's own effort, the
    # model's recommended one, would leave a weaker check than the worker's)
    top = EFFORTS.index(JUDGE_MAX_EFFORT)
    same = [c for c in cells if c.model == worker.model and c != worker and c.effort_rank <= top]
    if not same:
        return _cap_effort(worker)
    return max(same, key=lambda c: c.effort_rank)


def choose_verifier(worker: Cell, *, cells: list[Cell], judge: Cell | None = None) -> Cell:
    """Return the judge that cross-checks `worker`: `judge` (the configured one when None) in a fresh context;
    when the worker is on the judge's model, so that the check stays a cross-check between models, the next model
    up at low effort, else the model below at the judge's effort, else another cell of that model at or under the
    judge's effort, else the worker's own cell.
    """
    judge = _cap_effort(judge) if judge else default_judge({c.model for c in cells})
    return _full_judge(worker, judge=judge, cells=cells)


def configured_min_effort() -> str:
    """Return the effort no start goes below: `min_effort` in config.json when it is one the router chooses on
    its own, else DEFAULT_MIN_EFFORT.
    """
    value = str(read_config().get("min_effort") or DEFAULT_MIN_EFFORT).lower()
    return value if value in AUTO_EFFORTS else DEFAULT_MIN_EFFORT


class Policy:
    """The default policy: the START table, the risk floors, a project's tuning, a minimum effort (`min_effort`, else
    the configured one) and a fixed judge (`judge`, else the configured one) for the cross-check.
    """

    def __init__(
        self,
        *,
        cells: list[Cell] | None = None,
        judge: Cell | None = None,
        tuning: dict[str, Any] | None = None,  # Any: a tuning file's decoded JSON (`projects.load_tuning`)
        min_effort: str | None = None,
    ) -> None:
        self.cells = cells or lattice()
        self.tuning = tuning or {}  # a project's own start cells (`projects.py`), on top of the table
        self.min_effort = min_effort if min_effort in AUTO_EFFORTS else configured_min_effort()
        self.models = sorted({c.model for c in self.cells}, key=lambda m: MODELS[m].tier)
        self.notes: list[str] = []
        note = models_note()
        if note:
            self.notes.append(note)
        try:
            self.judge = _cap_effort(worker_cell(judge, self.models)) if judge else default_judge(self.models)
        except ValueError as exc:  # a typo, or a model this version does not know
            self.judge = default_judge_cell(self.models)
            self.notes.append(
                f"judge setting cannot be used ({exc}): {self.judge} instead; `router config --judge` "
                f"sets another, `router doctor` shows it"
            )

    def _available(self, cell: Cell, rationale: list[str]) -> Cell:
        """Replace a cell whose model this installation lacks with the one `worker_cell` picks, and a cell at an
        effort the router never chooses (`max`, from a tuning) with the same model at the top of
        AUTO_EFFORTS, and say so.
        """
        near = worker_cell(cell, self.models)
        if near != cell:
            held = limits.active().get(cell.spec.short)
            why = f"over its usage limit until {held.when()}" if held else "not available"
            rationale.append(f"{cell.spec.short} {why}: {cell} -> {near}")
        if near.effort not in AUTO_EFFORTS:
            capped = _at(near.model, AUTO_EFFORTS[-1])
            rationale.append(f"{near}: the router never chooses {near.effort} effort -> {capped}")
            near = capped
        return near

    def plan(self, task: Task) -> Plan:
        """Plan `task`: start cell from the table, risk floor and the project's tuning, with the reasons."""
        kind = task.kind if task.kind in START else "unknown"
        risk = task.risk
        start = parse_cell(START[kind][risk])
        rationale = [f"table {kind} x {risk} -> {start}"]
        start = self._available(start, rationale)
        rationale += self.notes
        floor = FLOOR.get(risk)
        if floor:
            floor_cell = self._available(parse_cell(floor), [])
            if start.capability < floor_cell.capability:
                rationale.append(f"risk floor {risk}: {start} -> {floor_cell}")
                start = floor_cell
        start = self._tuned(kind, risk, start=start, rationale=rationale)
        start = self._at_least(start, rationale)
        return Plan(start, rationale)

    def _at_least(self, start: Cell, rationale: list[str]) -> Cell:
        """Raise `start` to the minimum effort on its own model when it is below, and say so."""
        if start.effort_rank >= EFFORTS.index(self.min_effort):
            return start
        raised = _at(start.model, self.min_effort)
        rationale.append(f"minimum effort {self.min_effort}: {start} -> {raised}")
        return raised

    def _tuned(self, kind: str, risk: str, *, start: Cell, rationale: list[str]) -> Cell:
        """Apply the project's tuning (`projects.py`) to the start the table and the floors gave: its cell stands in
        for `start` only while `start` is still the cell it replaced; a tuning whose base no longer comes out (the
        table or the models changed) is ignored and said so.
        """
        entry = (self.tuning.get("start") or {}).get(kind, {}).get(risk)
        if not isinstance(entry, dict) or not entry.get("cell"):
            return start
        name = self.tuning.get("name", "this project")
        if entry.get("base") and entry["base"] != start.label:
            rationale.append(f"tuning for {name} ignored: it replaced {entry['base']}, the start is now {start}")
            return start
        try:
            wanted = parse_cell(str(entry["cell"]))
        except ValueError:
            return start
        tuned = self._available(wanted, rationale)
        if tuned != wanted and tuned.capability < start.capability:
            # its model is not available here, and what stands in is weaker than the start: a raise would undo
            # itself, a cheaper start would go further down than anyone weighed
            rationale.append(f"tuning for {name} ignored: {wanted} would run as {tuned}")
            return start
        floor = FLOOR.get(risk)
        if floor and tuned.capability < self._available(parse_cell(floor), []).capability:
            rationale.append(f"tuning for {name} ignored: {tuned} is below the {risk} floor")
            return start
        rationale.append(f"tuned for {name}: starts on {tuned} instead of {start}")
        return tuned

    def verifier_for(self, worker: Cell) -> Cell:
        """Return the cell that cross-checks `worker` (see `choose_verifier`)."""
        return choose_verifier(worker, cells=self.cells, judge=self.judge)
