"""Connectors to models of other providers, reached on request (`router ask`, `router delegate`), never by the hook.

The registry maps a name to the module and class that implement it, imported only when used, so a connector that
is not configured costs nothing. A new provider is one module with a class that keeps the `base.Connector` contract
and one line in FACTORIES; the CLI, the log, the limits and `router doctor` take it as it is.

Settings live under `connectors` in config.json, per connector (`router config --connector NAME key=value`):

    {"connectors": {"gemini": {"model": "gemini-4-hydrogen"}, "codex": {"command": "codex", "model": "gpt-6.1-terra"}}}

A connector is configured when its name is there; `configured()` lists them, in the order of FACTORIES.
"""

from __future__ import annotations

import importlib
from typing import Any  # Any: a connector's settings, decoded JSON from config.json

from ..paths import read_config
from .base import Connector, ConnectorError

# name -> "module:Class", relative to this package
FACTORIES: dict[str, str] = {
    "gemini": "gemini:GeminiConnector",
    "codex": "codex:CodexConnector",
}


DELEGATION_MODES: tuple[str, ...] = ("proactive", "nudge", "off")
DEFAULT_DELEGATION = "proactive"


def delegation() -> str:
    """Return how Claude is told about the connectors set up (`router config --delegation`): `proactive`, use them
    first for the work that fits, since they spend no Claude quota; `nudge`, only when an account window runs high;
    `off`, never.
    """
    value = read_config().get("delegation", DEFAULT_DELEGATION)
    return value if value in DELEGATION_MODES else DEFAULT_DELEGATION


def names() -> list[str]:
    """Return every connector this router knows, configured or not."""
    return list(FACTORIES)


def settings(name: str) -> dict[str, Any]:
    """Return the settings of connector `name` in config.json, or an empty dict."""
    value = (read_config().get("connectors") or {}).get(name)
    return dict(value) if isinstance(value, dict) else {}


def configured() -> list[str]:
    """Return the connectors config.json sets up, in the order of FACTORIES."""
    present = read_config().get("connectors") or {}
    return [name for name in FACTORIES if isinstance(present, dict) and name in present]


def get(name: str, options: dict[str, Any] | None = None) -> Connector:
    """Return connector `name` built with its settings (config.json, then `options` on top).

    Raises:
        ConnectorError: `invalid` for a name this router does not know; `unavailable` when its module cannot load.
    """
    target = FACTORIES.get(name)
    if target is None:
        raise ConnectorError("invalid", f"unknown connector {name!r}; known: {', '.join(FACTORIES)}")
    module_name, _, class_name = target.partition(":")
    try:
        module = importlib.import_module(f"{__name__}.{module_name}")
    except ImportError as exc:
        raise ConnectorError("unavailable", f"connector {name} cannot load: {exc}") from exc
    return getattr(module, class_name)({**settings(name), **(options or {})})
