"""The delegation nudge: said while a window is high, once per band, and only with a connector ready."""

import json
import time
from datetime import timedelta

import pytest

from model_router import clock, limits, nudge
from model_router.cli import main
from model_router.hook import handle
from model_router.paths import home, read_config, write_config


def reading(five=None, seven=None, *, age=0.0, resets=None):
    now = time.time()
    nudge.keep_windows(five, resets or int(now + 3600), seven, resets or int(now + 86400))
    path = home() / nudge.WINDOWS_FILE
    data = json.loads(path.read_text())
    data["at"] = now - age
    path.write_text(json.dumps(data))


def prompt(session="s1"):
    out = handle({"hook_event_name": "UserPromptSubmit", "session_id": session, "prompt": "go on"})
    return out["hookSpecificOutput"]["additionalContext"] if out else ""


@pytest.fixture
def codex(state):
    write_config(connectors={"codex": {}})


def test_silent_below_the_threshold_and_without_connectors(state):
    reading(five=90)
    assert prompt() == ""  # no connector set up: nowhere to delegate
    write_config(connectors={"codex": {}})
    reading(five=50, seven=60)
    assert prompt() == ""


def test_said_once_per_band_and_again_when_the_window_climbs(codex):
    reading(five=72)
    first = prompt()
    assert "five-hour window is at 72%" in first and "router delegate codex" in first and "gemini" not in first
    assert prompt() == ""  # same band, same session
    assert "72%" in prompt("s2")  # another session hears it once too
    reading(five=79)
    assert prompt() == ""
    reading(five=81)
    assert "81%" in prompt()


def test_a_stale_reading_or_a_held_connector_says_nothing(codex):
    reading(five=95, age=2 * nudge.STALE_SECONDS)
    assert prompt() == ""
    reading(seven=88)
    limits.record_failure("codex", limits.Probe("rejected", until=clock.now() + timedelta(hours=1), window="codex"))
    assert prompt() == ""


def test_session_start_carries_it_too(codex):
    reading(seven=75)
    out = handle({"hook_event_name": "SessionStart", "source": "startup", "session_id": "s9"})
    assert out is not None
    assert "seven-day window is at 75%" in out["hookSpecificOutput"]["additionalContext"]
    assert prompt("s9") == ""  # already said at the start


def test_the_threshold_is_set_or_switched_off(codex, capsys):
    assert main(["config", "--delegate-at", "50"]) == 0 and read_config()["delegate_at"] == 50
    reading(five=55)
    assert "55%" in prompt()
    assert main(["config", "--delegate-at", "off"]) == 0
    reading(five=99)
    assert prompt("s3") == ""
    assert main(["config", "--delegate-at", "70"]) == 0 and "delegate_at" not in read_config()
    assert main(["config", "--delegate-at", "150"]) == 2


def test_the_status_line_keeps_the_last_reading(state, monkeypatch, capsys):
    payload = {"rate_limits": {"five_hour": {"used_percentage": 64, "resets_at": int(time.time()) + 600}}}
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(payload)))
    assert main(["statusline"]) == 0
    assert json.loads((home() / nudge.WINDOWS_FILE).read_text())["five_hour"] == 64


def test_delegation_off_silences_the_nudge_too(codex, capsys):
    assert main(["config", "--delegation", "off"]) == 0 and read_config()["delegation"] == "off"
    reading(five=95)
    assert prompt() == ""
    assert main(["config", "--delegation", "proactive"]) == 0 and "delegation" not in read_config()
    assert "95%" in prompt()
