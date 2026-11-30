"""What `router config --connector`, `router doctor`, `router stats` and `router usage` say about connectors.

The settings live in config.json under `connectors`; the numbers come from connectors.jsonl, which holds one record
per run (`base.record`) and one `accepted` record per `router delegate --apply` or `--discard`.
"""

from __future__ import annotations

import statistics
from datetime import datetime
from typing import Any  # Any: decoded JSON (config values, log records)

from . import clock, connectors, usage
from .connectors import base
from .connectors.base import Connector, ConnectorError, Request
from .fmt import money, table
from .paths import home, read_config, read_jsonl, write_config

LIVE_TIMEOUT = 60  # seconds `doctor --live` waits for a connector's one-word answer
SECRET_WORDS = ("key", "apikey", "token", "secret", "password")  # a setting named with one of these words is a credential
WHERE_SECRETS_ARE = ("key_env", "keychain_service")  # these name where a key is kept, never the key
LIST_KEYS = ("models", "verify_env")


class ConfigError(ValueError):
    """A `--connector` setting the router refuses; the message says why."""


def _value(key: str, raw: str) -> Any:
    """Return `raw` as the value of setting `key`: a bool, an int, a list for LIST_KEYS, else the text."""
    if key in LIST_KEYS:
        return [part.strip() for part in raw.split(",") if part.strip()]
    if raw.lower() in ("true", "false"):
        return raw.lower() == "true"
    try:
        return int(raw)
    except ValueError:
        return raw


def set_connector(name: str, pairs: list[str]) -> str:
    """Apply `router config --connector NAME` with its `key=value` pairs (or `off`) and return what was done.

    Raises:
        ConfigError: an unknown connector, a pair without `=`, or a key that would hold a secret.
    """
    if name not in connectors.names():
        raise ConfigError(f"unknown connector {name!r}; known: {', '.join(connectors.names())}")
    present = read_config().get("connectors")
    section: dict[str, Any] = dict(present) if isinstance(present, dict) else {}
    if pairs == ["off"]:
        section.pop(name, None)
        write_config(connectors=section or None)
        return f"connector {name}: removed"
    current = dict(section[name]) if isinstance(section.get(name), dict) else {}
    for pair in pairs:
        key, sep, raw = pair.partition("=")
        key = key.strip()
        if not sep or not key:
            raise ConfigError(f"{pair!r} is not key=value")
        if key not in WHERE_SECRETS_ARE and set(key.lower().replace("-", "_").split("_")) & set(SECRET_WORDS):
            raise ConfigError(f"refusing {key!r}: a secret never goes in config.json; keep it in the environment or the keychain")
        if raw.strip().lower() == "none":
            current.pop(key, None)
        else:
            current[key] = _value(key, raw.strip())
    section[name] = current
    write_config(connectors=section)
    return f"connector {name}: {current or 'configured'}"


def apply(name: str | None, pairs: list[str]) -> str | None:
    """Apply the `--connector` part of `router config`, if given, and return what it did.

    Raises:
        ConfigError: see `set_connector`; also settings given without `--connector`.
    """
    if name is not None:
        return set_connector(name, pairs)
    if pairs:
        raise ConfigError("key=value settings go after --connector NAME")
    return None


def config_lines() -> list[str]:
    """Return the connectors section of `router config`, one line per known connector."""
    configured = connectors.configured()
    lines = []
    for name in connectors.names():
        if name in configured:
            shown = ", ".join(f"{k}={v}" for k, v in connectors.settings(name).items())
            lines.append(f"connector {name}: configured" + (f" ({shown})" if shown else ""))
        else:
            lines.append(f"connector {name}: not configured")
    return lines


def _hold(name: str) -> str:
    until = base.limited_until(name)
    return f"; quota held until {clock.local(until)}" if until else ""


def doctor_lines(*, live: bool) -> tuple[list[tuple[bool, str]], list[str]]:
    """Check each configured connector; return the live-call checks (which can fail) and the warning lines.

    A configured connector that is not available is a warning, not a failure. With `live`, each available
    connector answers one minimal `ask`.
    """
    checks: list[tuple[bool, str]] = []
    warnings: list[str] = []
    for name in connectors.configured():
        try:
            connector = connectors.get(name)
            ok, why = connector.available()
        except ConnectorError as exc:
            ok, why, connector = False, str(exc), None
        if not ok or connector is None:
            warnings.append(f"connector {name}: not available ({why}){_hold(name)}")
            continue
        checks.append(
            (True, f"connector {name}: available ({why}){_hold(name)}" if why else f"connector {name}: available{_hold(name)}")
        )
        if live:
            checks.append(_live_check(name, connector))
    return checks, warnings


def _live_check(name: str, connector: Connector) -> tuple[bool, str]:
    """Ask `connector` one word; a timeout is asked once more, since a provider's latency is erratic (Gemini's
    went from 3 s to over 60 s for the same question) and one slow answer is not a broken connector.
    """
    request = Request("Reply with the word ok.", mode="ask", timeout=LIVE_TIMEOUT)
    result = connector.run(request)
    retried = result.error is not None and result.error.kind == "timeout"
    if retried:
        result = connector.run(request)
    if result.error is not None:
        return False, f"live call (connector {name}): {result.error.kind}: {result.error.message}{' (twice)' if retried else ''}"
    return True, f"live call (connector {name}): ok in {result.seconds:.1f}s{' (after a timeout)' if retried else ''}"


def _tokens(record: dict[str, Any]) -> int:
    usage = record.get("usage")
    return sum(v for v in usage.values() if isinstance(v, int)) if isinstance(usage, dict) else 0


def _is_run(record: dict[str, Any]) -> bool:
    return isinstance(record.get("usage"), dict)


def _row(label: str, model: str, runs: list[dict[str, Any]], decided: list[bool] | None) -> list[object]:
    delegated = [r for r in runs if r.get("delegation")]
    costs = [r["cost_usd"] for r in runs if isinstance(r.get("cost_usd"), int | float)]
    seconds = [float(r["seconds"]) for r in runs if isinstance(r.get("seconds"), int | float)]
    verify = [str(r.get("verify")) for r in delegated]
    return [
        label,
        model,
        len(runs),
        sum(1 for r in runs if r.get("error")),
        f"{verify.count('passed')}/{verify.count('failed')}/{verify.count('unverified')}",
        f"{sum(decided)}/{len(decided)}" if decided else "-",
        f"{sum(_tokens(r) for r in runs):,}",
        money(sum(costs)) if costs else "-",
        f"{statistics.median(seconds):.1f}" if seconds else "-",
    ]


UNNAMED_MODELS = ("?", "default")  # the model column of runs recorded before connectors named their model


def _verdicts_for(verdicts: dict[tuple[str, str | None], list[bool]], connector: str, model: str) -> list[bool] | None:
    """Return the apply/discard verdicts of one model row. A verdict recorded before 0.32 names no model: it counts
    on the connector's model-less row only, never repeated on every row.
    """
    own = verdicts.get((connector, model), [])
    if model in UNNAMED_MODELS:
        own = own + verdicts.get((connector, None), [])
    return own or None


def stats_text() -> str | None:
    """Return the per-connector and model table of `router stats`, or None when connectors.jsonl has no entries."""
    records = read_jsonl(home() / base.LOG_FILE)
    if not records:
        return None
    runs = [r for r in records if _is_run(r)]
    verdicts: dict[tuple[str, str | None], list[bool]] = {}  # by (connector, model); model None: an older record
    for r in records:
        if not _is_run(r) and isinstance(r.get("accepted"), bool):
            verdicts.setdefault((str(r.get("connector")), r.get("model")), []).append(r["accepted"])
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in runs:
        groups.setdefault((str(r.get("connector")), str(r.get("model") or "?")), []).append(r)
    rows = [_row(c, m, g, _verdicts_for(verdicts, c, m)) for (c, m), g in sorted(groups.items())]
    return "Connectors (verify: passed/failed/unverified; accepted: of the delegations decided; tokens: in+out+cache)\n" + table(
        ["connector", "model", "calls", "errors", "verify p/f/u", "accepted", "tokens", "cost USD", "median s"], rows
    )


def usage_split(main: tuple[int, int], sidechains: tuple[int, int], *, since: datetime) -> str:
    """Return the closing section of `router usage`: the period's tokens split between the main chat, the Claude
    subagents and the connectors; `main` and `sidechains` are (calls, tokens).
    """
    cutoff = since.timestamp()
    ran = [r for r in read_jsonl(home() / base.LOG_FILE) if _is_run(r)]
    ran = [r for r in ran if (at := clock.parse_moment(r.get("at"))) is not None and at.timestamp() >= cutoff]
    other = sum(_tokens(r) for r in ran)
    total = main[1] + sidechains[1] + other
    rows = [
        ["main chat", f"{main[0]:,}", usage.tokens(main[1]), _share(main[1], total)],
        ["Claude subagents (sidechains)", f"{sidechains[0]:,}", usage.tokens(sidechains[1]), _share(sidechains[1], total)],
        ["connectors (other providers)", f"{len(ran):,}", usage.tokens(other), _share(other, total)],
    ]
    return "where the period's tokens went (the baseline to measure what delegating saves)\n" + table(
        ["who", "calls", "tokens", "share"], rows
    )


def _share(part: int, total: int) -> str:
    return f"{part / total:.0%}" if total else "-"
