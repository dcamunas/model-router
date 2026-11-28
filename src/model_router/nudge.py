"""Tell Claude to hand delegable work to the other providers while the account's windows still have room.

A connector saves Claude quota only before the limit: once the account's window is spent, the chat stops too. The
status line command keeps the last reading of the five-hour and seven-day windows in `windows.json` (state, not a
log: one small object, rewritten only when a value moves). When a window passes the threshold (`router config
--delegate-at`, 70 percent by default), the session context and the next prompts say so, once per ten points per
window and reset, and only when a connector is set up and not over its quota.
"""

from __future__ import annotations

import json
import time
from typing import Any  # Any: decoded JSON (config.json, the state files)

from . import connectors, limits
from .paths import home, locked, read_config, read_json, replace_file

WINDOWS_FILE = "windows.json"
NUDGES_FILE = "nudges.json"
DEFAULT_THRESHOLD = 70.0  # percent of a window used
BAND = 10.0  # a nudge again only when the window climbs into the next band of this many points
STALE_SECONDS = 3600.0  # an older reading says nothing: the windows may have moved or reset since
KEEP_SESSIONS = 50  # the nudges remembered, newest sessions first
WINDOWS = {"five_hour": "five-hour", "seven_day": "seven-day"}
USES = {
    "gemini": "`router ask gemini` for questions about files you name",
    "codex": "`router delegate codex --verify CMD` for a defined coding task with a check",
}


def keep_windows(five_hour: float | None, five_resets: int | None, seven_day: float | None, seven_resets: int | None) -> None:
    """Keep the last reading of the account's windows, rewriting the file only when a value changed."""
    if five_hour is None and seven_day is None:
        return
    path = home() / WINDOWS_FILE
    reading = {
        "five_hour": five_hour,
        "five_hour_resets": five_resets,
        "seven_day": seven_day,
        "seven_day_resets": seven_resets,
    }
    old = read_json(path)
    if {k: old.get(k) for k in reading} == reading and time.time() - float(old.get("at") or 0) < STALE_SECONDS / 2:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    replace_file(path, json.dumps({**reading, "at": time.time()}) + "\n")


def threshold() -> float | None:
    """Return the percent at which a window asks to delegate, or None when `router config --delegate-at off`."""
    value = read_config().get("delegate_at", DEFAULT_THRESHOLD)
    if value is False:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return DEFAULT_THRESHOLD


def _ready() -> list[str]:
    """Return the connectors set up and not over their quota."""
    held = limits.active()
    return [name for name in connectors.configured() if name not in held]


def _over(now: float, limit: float) -> list[tuple[str, float, int | None]]:
    """Return the windows of a fresh reading at or above `limit`, as (name, percent, reset epoch)."""
    reading = read_json(home() / WINDOWS_FILE)
    if now - float(reading.get("at") or 0) > STALE_SECONDS:
        return []
    out = []
    for name in WINDOWS:
        used, resets = reading.get(name), reading.get(f"{name}_resets")
        if not isinstance(used, (int, float)) or used < limit:
            continue
        if isinstance(resets, int) and resets <= now:
            continue  # the window reset after the reading
        out.append((name, float(used), resets if isinstance(resets, int) else None))
    return out


def _sentence(over: list[tuple[str, float, int | None]], ready: list[str]) -> str:
    def when(resets: int | None) -> str:
        return f", resets {time.strftime('%H:%M', time.localtime(resets))}" if resets else ""

    windows = "; ".join(f"the {WINDOWS[name]} window is at {used:.0f}%{when(resets)}" for name, used, resets in over)
    uses = "; ".join(USES.get(name, f"`router ask {name}`") for name in ready)
    return (
        f" Usage: {windows}. Hand what is delegable to the other providers now, before the limit stops this chat: "
        f"{uses} (or `auto` with --kind and --risk). Keep here what needs this conversation."
    )


def context(session: str, *, now: float | None = None) -> str:
    """Return the sentence that asks Claude to delegate, or nothing; said once per band per window for `session`."""
    limit = threshold() if connectors.delegation() != "off" else None
    ready = _ready() if limit is not None else []
    if not ready or limit is None:
        return ""
    moment = time.time() if now is None else now
    over = _over(moment, limit)
    if not over:
        return ""
    marks = {name: f"{int(used // BAND)}@{resets}" for name, used, resets in over}
    path = home() / NUDGES_FILE
    with locked(path):
        state = read_json(path)
        found = state.get("sessions")
        sessions: dict[str, Any] = found if isinstance(found, dict) else {}
        entry = sessions.get(session)
        said: dict[str, Any] = entry if isinstance(entry, dict) else {}
        if all(said.get(name) == mark for name, mark in marks.items()):
            return ""
        sessions[session] = {**said, **marks, "at": moment}
        kept = sorted(sessions.items(), key=lambda kv: float(kv[1].get("at") or 0), reverse=True)[:KEEP_SESSIONS]
        replace_file(path, json.dumps({"sessions": dict(kept)}) + "\n")
    return _sentence(over, ready)
