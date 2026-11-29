"""The Gemini connector: one answer about the files it is given, through the Gemini API with a key of the user's own.

Only `ask` is offered (with or without a JSON schema); a whole delegated task needs a working copy, which is codex's job.
The key comes from the environment (`GEMINI_API_KEY`) or, on macOS, from the keychain; it goes out in one header and is
never stored, logged or put in an error message. Settings, under `connectors.gemini` in config.json:

    model              the model to ask (default: the `medium` role `router inventory` finds for this key)
    base_url           the API root, for a proxy or a test server
    key_env            the environment variable that holds the key (default GEMINI_API_KEY)
    keychain_service   the macOS keychain item that holds it (default gemini-api-key)
    max_output_tokens  the cap on one answer, thinking included (default 8192)
    effort             low, medium, high, xhigh or max; left out, the model decides how long to think
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import timedelta
from typing import Any  # Any: decoded JSON (the request body, the provider's answer and error)

from .. import clock
from ..catalog import Usage
from . import base, prices
from .base import ConnectorError, Request, Result

DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_KEY_ENV = "GEMINI_API_KEY"
DEFAULT_KEYCHAIN_SERVICE = "gemini-api-key"
DEFAULT_MAX_OUTPUT_TOKENS = 8192
KEYCHAIN_TIMEOUT = 10.0
LIST_TIMEOUT = 30.0
PAGE_SIZE = 1000
CUT_NOTE = "\n[cut at the output limit]"
# Gemini 4 models do not accept MINIMAL, so the lowest level is LOW.
THINKING_LEVELS: dict[str, str] = {"low": "LOW", "medium": "MEDIUM", "high": "HIGH", "xhigh": "XHIGH", "max": "XHIGH"}
BLOCKED_FINISHES: frozenset[str] = frozenset(
    {"SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "IMAGE_SAFETY", "IMAGE_PROHIBITED_CONTENT"}
)
RETRY_DELAY = re.compile(r"^(\d+(?:\.\d+)?)s$")
PROBE_BODY: dict[str, Any] = {  # Any: the JSON body
    "contents": [{"role": "user", "parts": [{"text": "Reply with OK."}]}],
    "generationConfig": {"maxOutputTokens": 16},
}
PROBE_TIMEOUT = 20.0
HTTP_KINDS: dict[int, str] = {
    400: "invalid",
    401: "auth",
    403: "auth",
    402: "limited",
    404: "invalid",
    408: "timeout",
    429: "limited",
    502: "unavailable",
    503: "unavailable",
    504: "unavailable",
}
TRANSIENT: frozenset[int] = frozenset({500, 502, 503, 504})  # tried once more after RETRY_WAIT: "high demand" passes
RETRY_WAIT = 3.0
NO_FREE_QUOTA = "limit: 0"
NO_QUOTA_HOLD = timedelta(days=7)  # a 429 that names a zero limit: the model has no quota at all on this key's tier
HTTP_TOO_MANY = 429
KEY_HINT = f'set {DEFAULT_KEY_ENV} or add the key to the macOS keychain as "{DEFAULT_KEYCHAIN_SERVICE}"'


def read_keychain(service: str) -> str | None:
    """Return the generic password of `service` from the macOS keychain, or None when it cannot be read."""
    try:
        done = subprocess.run(
            ["security", "find-generic-password", "-s", service, "-w"],
            capture_output=True,
            text=True,
            timeout=KEYCHAIN_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    key = done.stdout.strip()
    return key if done.returncode == 0 and key else None


def retry_after(details: Any) -> timedelta | None:  # Any: the `details` list of a decoded error body
    """Return the wait a RetryInfo entry asks for ("37s"), or None when there is none."""
    for item in details if isinstance(details, list) else []:
        if not isinstance(item, dict) or not str(item.get("@type", "")).endswith("RetryInfo"):
            continue
        found = RETRY_DELAY.match(str(item.get("retryDelay", "")))
        if found:
            return timedelta(seconds=float(found[1]))
    return None


def http_error(exc: urllib.error.HTTPError, key: str) -> ConnectorError:
    """Map an HTTP error of the API to a ConnectorError whose message never holds `key`."""
    try:
        body = json.loads(exc.read().decode("utf-8", "replace"))
        detail = body["error"] if isinstance(body, dict) else {}
    except (ValueError, KeyError, OSError):
        detail = {}
    detail = detail if isinstance(detail, dict) else {}
    text = str(detail.get("message") or exc.reason or "no message").replace(key, "***")
    code = exc.code
    kind = HTTP_KINDS.get(code, "failed")
    until = None
    if code == HTTP_TOO_MANY:
        delay = retry_after(detail.get("details"))
        until = clock.now() + delay if delay is not None else None
    return ConnectorError(kind, f"Gemini answered {code}: {text}", until=until)


def transport_error(exc: OSError) -> ConnectorError:
    """Map a failure to reach the API (no network, a refused connection, a timeout) to a ConnectorError."""
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if isinstance(exc, TimeoutError) or isinstance(reason, TimeoutError):
        return ConnectorError("timeout", "Gemini did not answer in time")
    return ConnectorError("unavailable", f"Gemini cannot be reached: {type(reason).__name__}")


def tokens(meta: dict[str, Any], name: str) -> int:  # Any: the decoded usageMetadata
    """Return one token count of the provider's usage metadata, 0 when it is missing."""
    value = meta.get(name)
    return value if isinstance(value, int) else 0


def usage_of(data: dict[str, Any]) -> Usage:  # Any: the decoded answer
    """Return the billed usage of an answer: thinking counts as output, cached tokens are not billed as input."""
    meta = data.get("usageMetadata")
    meta = meta if isinstance(meta, dict) else {}
    cached = tokens(meta, "cachedContentTokenCount")
    return Usage(
        input_tokens=max(tokens(meta, "promptTokenCount") - cached, 0),
        output_tokens=tokens(meta, "candidatesTokenCount") + tokens(meta, "thoughtsTokenCount"),
        cache_read_tokens=cached,
    )


def answer_text(candidate: dict[str, Any]) -> str:  # Any: a decoded candidate
    """Return the text of a candidate without the model's thought summaries."""
    content = candidate.get("content")
    parts = content.get("parts") if isinstance(content, dict) else None
    texts = [p["text"] for p in parts or [] if isinstance(p, dict) and not p.get("thought") and isinstance(p.get("text"), str)]
    return "".join(texts)


def _discovered() -> str:
    """Return the model this key's inventory gives the `medium` role, discovering it the first time.

    Raises:
        ConnectorError: `invalid` when no model of the key answers.
    """
    from .. import inventory  # here, not at the top: the inventory imports the connectors

    model = inventory.role("gemini", "medium")
    if model is None:
        raise ConnectorError("invalid", "no Gemini model answers this key: `router inventory --refresh` says why")
    return model


class GeminiConnector:
    """Ask Gemini models through the API, with a key from the environment or the macOS keychain."""

    name = "gemini"
    access = "api"
    capabilities = frozenset({"ask", "schema"})

    def __init__(
        self,
        settings: dict[str, Any],  # Any: decoded config.json
        *,
        opener: Callable[..., Any] = urllib.request.urlopen,  # Any: what urlopen returns, a context manager with read()
        keychain: Callable[[str], str | None] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """Keep the settings; `opener` and `keychain` are replaced in tests."""
        self.model: str | None = settings.get("model") or None  # None: the role this account's inventory gives
        self.base_url: str = str(settings.get("base_url") or DEFAULT_BASE_URL).rstrip("/")
        self.key_env: str = settings.get("key_env") or DEFAULT_KEY_ENV
        self.keychain_service: str = settings.get("keychain_service") or DEFAULT_KEYCHAIN_SERVICE
        self.max_output_tokens: int = int(settings.get("max_output_tokens") or DEFAULT_MAX_OUTPUT_TOKENS)
        self.effort: str | None = settings.get("effort") or None
        self._opener = opener
        self._keychain = keychain or read_keychain
        self._sleep = sleep

    def api_key(self) -> str | None:
        """Return the key from the environment, else from the macOS keychain, else None. It is never kept."""
        key = os.environ.get(self.key_env, "").strip()
        if key:
            return key
        if sys.platform == "darwin":
            return self._keychain(self.keychain_service)
        return None

    def available(self) -> tuple[bool, str]:
        """Say whether a key is found, and where to put one when not."""
        if self.api_key():
            return True, ""
        return False, f'set {self.key_env} or add the key to the macOS keychain as "{self.keychain_service}"'

    def models(self) -> list[str]:
        """Return the models that can generate content, sorted, asked live page by page.

        Raises:
            ConnectorError: `unavailable` without a key; the provider's own mapping when the call fails.
        """
        key = self.api_key()
        if key is None:
            raise ConnectorError("unavailable", KEY_HINT)
        found: set[str] = set()
        token = ""
        while True:
            query = {"pageSize": PAGE_SIZE, **({"pageToken": token} if token else {})}
            page = self._call(f"{self.base_url}/models?{urllib.parse.urlencode(query)}", None, key, LIST_TIMEOUT)
            for entry in page.get("models") or []:
                if isinstance(entry, dict) and "generateContent" in (entry.get("supportedGenerationMethods") or []):
                    found.add(str(entry.get("name", "")).removeprefix("models/"))
            token = str(page.get("nextPageToken") or "")
            if not token:
                return sorted(found - {""})

    def probe(self, model: str) -> str:
        """Ask `model` for one word to learn whether this key can use it: `ok`; `no_quota`, its tier has none (held a
        week, as an `ask` would); `missing`, not offered to this key; `busy`, spent for now or down, so it may work
        later. A probe is not logged as a run: it is not work.

        Raises:
            ConnectorError: no key, or the key itself refused (`auth`).
        """
        key = self.api_key()
        if key is None:
            raise ConnectorError("unavailable", KEY_HINT)
        url = f"{self.base_url}/models/{urllib.parse.quote(model, safe='')}:generateContent"
        try:
            self._call(url, PROBE_BODY, key, PROBE_TIMEOUT)
        except ConnectorError as exc:
            if exc.kind == "limited" and NO_FREE_QUOTA in exc.message:
                base.note_limit(self.name, ConnectorError("limited", exc.message, until=clock.now() + NO_QUOTA_HOLD, model=model))
                return "no_quota"
            if exc.kind == "invalid":
                return "missing"
            if exc.kind in ("limited", "unavailable", "timeout", "failed"):
                return "busy"
            raise
        return "ok"

    def run(self, request: Request) -> Result:
        """Ask the model and return its answer, or the error in the Result."""
        return base.attempt(self.name, lambda: self._once(request))

    # ---- one call ------------------------------------------------------------------------------------------------

    def _once(self, request: Request) -> Result:
        """Make one call and turn whatever happens into a Result."""
        started = time.monotonic()
        model = request.model or self.model or ""
        try:
            model = model or _discovered()
            result = self._ask(request, model)
        except ConnectorError as exc:
            result = Result(self.name, model or "?", error=exc)
        result.seconds = time.monotonic() - started
        return result

    def _ask(self, request: Request, model: str) -> Result:
        """Send `request` and read the answer; raise ConnectorError for every way it can go wrong."""
        if request.mode != "ask":
            raise ConnectorError("invalid", "gemini answers questions; delegate needs codex")
        key = self.api_key()
        if key is None:
            raise ConnectorError("unavailable", KEY_HINT)
        body = self._body(request, base.compose(request))
        url = f"{self.base_url}/models/{urllib.parse.quote(model, safe='')}:generateContent"
        try:
            data = self._call(url, body, key, request.timeout)
        except ConnectorError as exc:
            if exc.kind != "limited":
                raise
            # Gemini counts quotas per model: this one is spent, the others may not be
            if NO_FREE_QUOTA not in exc.message:
                raise ConnectorError("limited", exc.message, until=exc.until, model=model) from None
            # a zero limit is the plan, not a spent day: kept for a week, not retried at every daily reset
            note = (
                " (no quota for this model on this key's tier; held a week,"
                f" `router limits --forget gemini/{model}` after a plan change)"
            )
            raise ConnectorError("limited", exc.message + note, until=clock.now() + NO_QUOTA_HOLD, model=model) from None
        return self._read(data, request, model)

    def _body(self, request: Request, text: str) -> dict[str, Any]:  # Any: the JSON body
        """Return the generateContent body: files and question as one user turn, then the settings of the answer."""
        config: dict[str, Any] = {"maxOutputTokens": self.max_output_tokens}
        if request.schema is not None:
            config["responseMimeType"] = "application/json"
            config["responseJsonSchema"] = request.schema
        effort = (request.effort or self.effort or "").lower()
        if effort:
            level = THINKING_LEVELS.get(effort)
            if level is None:
                raise ConnectorError("invalid", f"unknown effort {effort!r}; known: {', '.join(THINKING_LEVELS)}")
            config["thinkingConfig"] = {"thinkingLevel": level}
        body: dict[str, Any] = {"contents": [{"role": "user", "parts": [{"text": text}]}], "generationConfig": config}
        if request.system:
            body["systemInstruction"] = {"parts": [{"text": request.system}]}
        return body

    def _call(self, url: str, body: dict[str, Any] | None, key: str, timeout: float) -> dict[str, Any]:
        """POST `body` (GET without one) to `url` and return the decoded JSON, or raise the mapped ConnectorError."""
        payload = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"x-goog-api-key": key, "Content-Type": "application/json"}
        req = urllib.request.Request(url, data=payload, headers=headers, method="POST" if payload is not None else "GET")
        raw = self._send(req, key, timeout)
        try:
            data = json.loads(raw)
        except ValueError:
            raise ConnectorError("failed", "Gemini answered something that is not JSON") from None
        if not isinstance(data, dict):
            raise ConnectorError("failed", "Gemini answered something unexpected")
        return data

    def _send(self, req: urllib.request.Request, key: str, timeout: float) -> bytes:
        """Send `req` and return the body, once more after RETRY_WAIT on a transient server error."""
        for tries_left in (1, 0):
            try:
                with self._opener(req, timeout=timeout) as response:
                    return response.read()
            except urllib.error.HTTPError as exc:
                if exc.code in TRANSIENT and tries_left:
                    self._sleep(RETRY_WAIT)
                    continue
                raise http_error(exc, key) from None
            except OSError as exc:
                raise transport_error(exc) from None
        raise ConnectorError("failed", "Gemini gave no answer")  # not reached: the last try returns or raises

    def _read(self, data: dict[str, Any], request: Request, requested: str) -> Result:
        """Turn the provider's answer into a Result: block, cut, JSON and clip checks, then usage and cost."""
        feedback = data.get("promptFeedback")
        reason = feedback.get("blockReason") if isinstance(feedback, dict) else None
        if reason:
            raise ConnectorError("permission", f"the provider blocked it: {reason}")
        candidates = data.get("candidates")
        if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
            raise ConnectorError("failed", "Gemini gave no answer")
        finish = str(candidates[0].get("finishReason") or "")
        if finish in BLOCKED_FINISHES:
            raise ConnectorError("permission", f"the provider blocked it: {finish}")
        text = answer_text(candidates[0])
        cut = finish == "MAX_TOKENS"
        if cut and request.schema is not None:
            raise ConnectorError("bad_output", "the answer was cut at the output limit before the JSON was complete")
        parsed = self._parse(text) if request.schema is not None else None
        if not text.strip():
            raise ConnectorError("failed", f"Gemini gave an empty answer (finish: {finish or 'none'})")
        shown, raw_path = base.clip(text + (CUT_NOTE if cut else ""), name=self.name)
        model = str(data.get("modelVersion") or requested)
        usage = usage_of(data)
        return Result(
            self.name,
            model,
            text=shown,
            parsed=parsed,
            usage=usage,
            # modelVersion may carry a suffix the price table does not list: the requested model's price then
            cost_usd=prices.cost(self.name, model, usage) or prices.cost(self.name, requested, usage),
            raw_path=raw_path,
        )

    @staticmethod
    def _parse(text: str) -> Any:  # Any: the JSON the schema asked for
        """Return the JSON of an answer given a schema, or raise `bad_output`."""
        try:
            return json.loads(text)
        except ValueError:
            raise ConnectorError("bad_output", "the answer is not JSON although a schema was given") from None
