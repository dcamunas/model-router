"""The models each connector set up offers this account, checked, and the role each plays in `auto`.

Every account is different: a free Gemini key lacks models a paid one has, and a ChatGPT plan lists its own Codex
models. So the router does not trust a fixed list. It asks each connector what it offers, keeps the ones this account
can really use, and gives them their roles:

- Gemini lists its models live. The text models with a known price (`connectors/prices.py`, or config.json's) are
  ranked by output price, the best proxy for capability, and probed with a one-word call from the strongest down and
  the cheapest up until each role has a model that answers. A model whose tier has no quota is held a week, as an
  `ask` would hold it.
- Codex keeps the list of its account in `models_cache.json`; probing it would spend the plan, so its description
  ranks it (fast, easier, simpler: light; balanced, agentic: middle; frontier, complex: strong); a legacy model
  loses every tie.

Roles: `high` is the strongest model that works, `low` the lightest, `medium` the default the user (config.json) or
the provider (Codex's first listed) set when it works, else the upper middle of those that answer. No model name is
written in the code: every role comes from what the account offers. `inventory.json` keeps the result a week; the
session start refreshes it in the background when it is older or one of its models went over its quota, so a session
never waits for it. `connectors.<name>.auto_models` in config.json still replaces any role by hand.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import timedelta
from typing import Any  # Any: decoded JSON (inventory.json, the CLI's model entries)

from . import clock, connectors
from .connectors import prices
from .connectors.base import ConnectorError, limited_until
from .connectors.codex import codex_home, offered_entries
from .paths import home, read_json, replace_file

INVENTORY_FILE = "inventory.json"
NO_DISCOVERY = "MODEL_ROUTER_NO_DISCOVERY"  # "1": never ask the connectors (the tests set it)
MAX_AGE = 7 * 24 * 3600.0  # seconds: a plan rarely changes; a quota hold or `router inventory --refresh` sooner
ROLES: tuple[str, ...] = ("low", "medium", "high")
# Gemini models that do not answer text questions, or are aliases and previews that move under the router's feet
NOT_TEXT = (
    "tts", "image", "lyria", "robotics", "computer-use", "antigravity", "deep-research", "transcribe",
    "banana", "embedding", "omni", "gemma", "preview", "latest", "customtools",
)  # fmt: skip
LIGHT_WORDS = ("fast", "affordable", "easier", "simpler", "mini", "lite")
STRONG_WORDS = ("frontier", "most capable", "complex", "hardest", "deep")
# a probe's answer: answers (True), not on this account (False), or busy now, so unknown (None) and still usable
PROBE_WORKS: dict[str, bool | None] = {"ok": True, "no_quota": False, "missing": False, "busy": None}
PLAN_HOLD = timedelta(days=2)  # a hold longer than this is a tier without quota, not a day spent
PROBES_PER_ROLE = 4  # at most this many models probed from each end before the role is left to the connector


@dataclass(frozen=True)
class Ranked:
    """A model of a connector with its capability rank (higher is stronger) and whether it answers this account."""

    model: str
    rank: float
    works: bool | None = None  # None: not probed (Codex, or a Gemini model no role needed)
    legacy: bool = False  # an older model the provider still lists: it loses every tie, at both ends
    probe: str | None = None  # what its probe said (PROBE_WORKS); a quota hold answers for it without a call


def _gemini() -> tuple[list[Ranked], str | None]:
    """Return Gemini's priced text models ranked and probed for this key, and its own default model."""
    conn = connectors.get("gemini")
    listed = [m for m in conn.models() if not any(word in m for word in NOT_TEXT)]
    priced = sorted(((m, rates[1]) for m in listed if (rates := prices.price("gemini", m)) is not None), key=lambda item: item[1])
    said: dict[str, str] = {}

    def check(model: str) -> bool | None:
        if model not in said:
            held = limited_until("gemini", model)
            if held is not None:  # no call spent on it: a week's hold is its plan, a shorter one a spent day
                said[model] = "no_quota" if held - clock.now() > PLAN_HOLD else "busy"
            else:
                said[model] = conn.probe(model)  # type: ignore[attr-defined]  # Gemini's own method
        return PROBE_WORKS[said[model]]

    def first_working(order: list[tuple[str, float]]) -> None:
        for model, _ in order[:PROBES_PER_ROLE]:
            if check(model):
                return

    first_working(list(reversed(priced)))  # high: the strongest that answers
    first_working(priced)  # low: the cheapest that answers
    own = connectors.settings("gemini").get("model")  # the user's own choice only: Gemini has no default here
    if isinstance(own, str) and own in dict(priced):
        check(own)
    ranked = [Ranked(m, out, PROBE_WORKS.get(said.get(m, "")), probe=said.get(m)) for m, out in priced]
    return ranked, own if isinstance(own, str) else None


def _codex_ranked(entry: dict[str, Any]) -> Ranked:
    """Rank a Codex model from its description: light 1, middle 2, strong 3; `legacy` in it marks an older model."""
    text = f"{entry.get('description') or ''} {entry.get('slug')}".lower()
    rank = 3.0 if any(w in text for w in STRONG_WORDS) else 1.0 if any(w in text for w in LIGHT_WORDS) else 2.0
    return Ranked(str(entry["slug"]), rank, legacy="legacy" in text)


def _codex() -> tuple[list[Ranked], str | None]:
    """Return the models Codex lists for this account, ranked by their description, and its default (the first)."""
    entries = offered_entries(codex_home())
    ranked = [_codex_ranked(e) for e in entries]
    own = connectors.settings("codex").get("model")
    return ranked, own if isinstance(own, str) else (ranked[0].model if ranked else None)


DISCOVER = {"gemini": _gemini, "codex": _codex}


def assign(ranked: list[Ranked], own: str | None) -> dict[str, str]:
    """Give each role a model among those that work (or were not probed): high the strongest, low the lightest,
    medium the default the user or the provider set when it is usable, else the upper middle of the models seen to
    answer (of all usable ones when none was probed). A tie goes to the current model over a legacy one, then to the
    one listed first. No model name is fixed here: all come from the account.
    """
    usable = [r for r in ranked if r.works is not False]
    if not usable:
        return {}
    high = min(range(len(usable)), key=lambda i: (-usable[i].rank, usable[i].legacy, i))
    low = min(range(len(usable)), key=lambda i: (usable[i].rank, usable[i].legacy, i))
    seen = [r for r in usable if r.works] or usable
    middle = sorted(seen, key=lambda r: r.rank)[len(seen) // 2]
    medium = own if own in [r.model for r in usable] else middle.model
    return {"low": usable[low].model, "medium": medium, "high": usable[high].model}


def discover(name: str) -> dict[str, Any]:
    """Ask connector `name` what it offers this account and return its inventory entry (models, roles, when)."""
    ranked, own = DISCOVER[name]()
    roles = assign(ranked, own)
    return {
        "at": time.time(),
        "models": [{"model": r.model, "rank": r.rank, "works": r.works, "legacy": r.legacy, "probe": r.probe} for r in ranked],
        "default": own,
        "roles": roles,
        "held": sorted({m for m in roles.values() if limited_until(name, m)}),
    }


def refresh(names: list[str] | None = None) -> dict[str, Any]:
    """Discover every connector set up (or `names`), keep the result in inventory.json and return it. A connector that
    cannot answer now keeps its last entry, with the error.
    """
    path = home() / INVENTORY_FILE
    state = read_json(path)
    for name in names or [n for n in connectors.configured() if n in DISCOVER]:
        try:
            state[name] = discover(name)
        except (ConnectorError, OSError, ValueError) as exc:
            state[name] = {**(state.get(name) or {}), "error": str(exc), "at": time.time()}
    path.parent.mkdir(parents=True, exist_ok=True)
    replace_file(path, json.dumps(state, indent=1) + "\n")
    return state


def role(name: str, risk: str) -> str | None:
    """Return connector `name`'s model for `risk`, discovering this account's models first when none is kept yet."""
    found = roles(name)
    if not found and name in DISCOVER and os.environ.get(NO_DISCOVERY) != "1":
        refresh([name])
        found = roles(name)
    return found.get(risk)


def roles(name: str) -> dict[str, str]:
    """Return the roles inventory.json gives connector `name`'s models, or nothing before its first discovery."""
    found = (read_json(home() / INVENTORY_FILE).get(name) or {}).get("roles")
    return {k: v for k, v in found.items() if k in ROLES and isinstance(v, str)} if isinstance(found, dict) else {}


def stale(now: float | None = None) -> list[str]:
    """Return the connectors set up whose inventory is missing, older than MAX_AGE, or has a role that went over its
    quota after it was discovered (one already held then would come out the same, at every session start).
    """
    moment = time.time() if now is None else now
    state = read_json(home() / INVENTORY_FILE)
    out = []
    for name in (n for n in connectors.configured() if n in DISCOVER):
        entry = state.get(name) or {}
        age = moment - float(entry.get("at") or 0)
        known = set(entry.get("held") or [])  # held when it was discovered: discovering again would find the same
        held = any(limited_until(name, m) and m not in known for m in (entry.get("roles") or {}).values() if isinstance(m, str))
        if age > MAX_AGE or held:
            out.append(name)
    return out


def refresh_in_background() -> bool:
    """Start `router inventory --refresh` detached when an inventory is stale, so the session start never waits for
    the network; return whether one started.
    """
    names = stale()
    if not names or os.environ.get(NO_DISCOVERY) == "1":
        return False
    try:
        subprocess.Popen(  # noqa: S603 - our own module, fixed arguments
            [sys.executable, "-m", "model_router.cli", "inventory", "--refresh"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return False
    return True
