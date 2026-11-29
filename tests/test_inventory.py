"""Tests of the per-account model inventory: discovery, roles, staleness and its use by `auto`."""

import json
import os
import time

from model_router import auto, inventory
from model_router.inventory import Ranked, assign
from model_router.paths import home, write_config


class FakeGemini:
    model = "gemini-4-hydrogen"

    def __init__(self, listed, works):
        self.listed, self.works, self.probed = listed, works, []
        self.busy_models: set[str] = set()

    def models(self):
        return self.listed

    def probe(self, model):
        self.probed.append(model)
        return "ok" if model in self.works else "busy" if model in self.busy_models else "no_quota"

    def available(self):
        return True, ""


def test_assign_gives_each_role_a_model_that_works():
    ranked = [Ranked("lite", 1.5, True), Ranked("mid", 7.5, True), Ranked("top", 15.0, False), Ranked("big", 10.0, None)]
    assert assign(ranked, "mid") == {"low": "lite", "medium": "mid", "high": "big"}
    assert assign(ranked, "gone")["medium"] in {"mid", "big"}  # no usable default: the one in between
    assert assign([Ranked("x", 1.0, False)], None) == {}


def test_gemini_discovery_probes_from_both_ends_and_skips_non_text(monkeypatch):
    listed = ["gemini-4-neon", "gemini-4-hydrogen", "gemini-3.1-flash-lite", "gemini-3.8-flash-tts", "gemini-pro-latest"]
    fake = FakeGemini(listed, works={"gemini-4-hydrogen", "gemini-3.1-flash-lite"})
    monkeypatch.setattr(inventory.connectors, "get", lambda name: fake)
    entry = inventory.discover("gemini")
    assert entry["roles"] == {"low": "gemini-3.1-flash-lite", "medium": "gemini-4-hydrogen", "high": "gemini-4-hydrogen"}
    assert "gemini-3.8-flash-tts" not in fake.probed and "gemini-pro-latest" not in fake.probed
    assert fake.probed[0] == "gemini-4-neon"  # the strongest first, then down to one that answers


def test_codex_ranks_its_account_models_by_description(monkeypatch):
    models = [
        {"slug": "gpt-reserve", "visibility": "hide", "priority": 1, "description": "hidden"},
        {"slug": "gpt-6-luna", "visibility": "list", "priority": 2, "description": "Fast and affordable model for easier tasks."},
        {
            "slug": "gpt-5.6-terra",
            "visibility": "list",
            "priority": 3,
            "description": "Legacy balanced model for agentic coding.",
        },
        {"slug": "gpt-5.6-luna", "visibility": "list", "priority": 4, "description": "Legacy fast model for simpler tasks."},
    ]
    (inventory.codex_home() / "models_cache.json").write_text(json.dumps({"models": models}))
    entry = inventory.discover("codex")
    assert entry["roles"] == {"low": "gpt-6-luna", "medium": "gpt-6-luna", "high": "gpt-5.6-terra"}
    assert "gpt-reserve" not in [m["model"] for m in entry["models"]]


def test_auto_takes_the_discovered_roles_before_the_table(monkeypatch):
    write_config(connectors={"gemini": {}})
    both = {"gemini-4-hydrogen", "gemini-3.6-flash"}
    monkeypatch.setattr(inventory.connectors, "get", lambda name: FakeGemini(sorted(both), both))
    assert auto.choose("ask", "summarize", "high").model == auto.MODELS["gemini"]["high"]  # not discovered: the table
    inventory.refresh()
    assert auto.choose("ask", "summarize", "high").model == "gemini-4-hydrogen"  # neon is not on this account
    assert auto.choose("ask", "summarize", "low").model == "gemini-3.6-flash"


def test_stale_when_old_missing_or_a_role_is_held(monkeypatch):
    write_config(connectors={"gemini": {}})
    assert inventory.stale() == ["gemini"]  # never discovered
    path = home() / inventory.INVENTORY_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"gemini": {"at": time.time(), "roles": {"high": "gemini-4-hydrogen"}}}))
    assert inventory.stale() == []
    assert inventory.stale(now=time.time() + inventory.MAX_AGE + 1) == ["gemini"]
    inventory.connectors.get("gemini")  # loads
    from model_router.connectors import base

    base.note_limit("gemini", base.ConnectorError("limited", "spent", until=None, model="gemini-4-hydrogen"))
    assert inventory.stale() == ["gemini"]  # a role over its quota: discover again


def test_a_failed_refresh_keeps_the_last_roles(monkeypatch):
    write_config(connectors={"gemini": {}})
    path = home() / inventory.INVENTORY_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"gemini": {"at": 1.0, "roles": {"low": "a", "medium": "a", "high": "b"}}}))

    def broken(name):
        raise OSError("offline")

    monkeypatch.setattr(inventory.connectors, "get", broken)
    state = inventory.refresh()
    assert state["gemini"]["roles"]["high"] == "b" and "offline" in state["gemini"]["error"]


def test_no_background_discovery_when_disabled():
    write_config(connectors={"gemini": {}})
    assert os.environ["MODEL_ROUTER_NO_DISCOVERY"] == "1"
    assert inventory.refresh_in_background() is False


def test_a_busy_model_keeps_its_role_and_a_held_one_costs_no_call(monkeypatch):
    from datetime import timedelta

    from model_router import clock
    from model_router.connectors import base

    base.note_limit(
        "gemini", base.ConnectorError("limited", "limit: 0", until=clock.now() + timedelta(days=7), model="gemini-4-neon")
    )
    fake = FakeGemini(["gemini-4-neon", "gemini-4-hydrogen", "gemini-3.1-flash-lite"], works={"gemini-3.1-flash-lite"})
    fake.busy_models = {"gemini-4-hydrogen"}  # a 429 per minute: it may answer in a moment
    monkeypatch.setattr(inventory.connectors, "get", lambda name: fake)
    entry = inventory.discover("gemini")
    assert "gemini-4-neon" not in fake.probed  # held a week: its plan, no call spent
    assert entry["roles"]["high"] == "gemini-4-hydrogen"  # busy is unknown, not missing
