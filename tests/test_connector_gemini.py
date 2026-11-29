"""Tests of the Gemini connector against a fake opener: no network, no real key."""

import io
import json
import urllib.error
from datetime import timedelta
from pathlib import Path

import pytest

from model_router import connectors, limits
from model_router.connectors import base
from model_router.connectors.base import Request
from model_router.connectors.gemini import GeminiConnector
from model_router.paths import home

KEY = "AIza-test-key-123"  # gitleaks:allow - a made-up key for the fake opener
URL = "https://generativelanguage.googleapis.com/v1beta"


class Reply:
    """What `urlopen` returns: a context manager with `read()`."""

    def __init__(self, payload: dict) -> None:
        self.raw = json.dumps(payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self) -> bytes:
        return self.raw


class Opener:
    """Answer each call with the next item (a payload, or an exception to raise) and keep what was sent."""

    def __init__(self, *items) -> None:
        self.items = list(items)
        self.calls: list[dict] = []

    def __call__(self, req, timeout=None):
        body = json.loads(req.data) if req.data else None
        self.calls.append({"url": req.full_url, "headers": dict(req.header_items()), "body": body, "timeout": timeout})
        item = self.items.pop(0) if len(self.items) > 1 else self.items[0]
        if isinstance(item, Exception):
            raise item
        return Reply(item)


def answer(text="hello", finish="STOP", **extra) -> dict:
    return {
        "candidates": [{"content": {"parts": [{"text": text}]}, "finishReason": finish}],
        "modelVersion": "gemini-4-hydrogen",
        "usageMetadata": {
            "promptTokenCount": 1000,
            "cachedContentTokenCount": 400,
            "candidatesTokenCount": 50,
            "thoughtsTokenCount": 30,
        },
        **extra,
    }


def failure(code: int, status: str, message: str, details=None) -> urllib.error.HTTPError:
    body = json.dumps({"error": {"code": code, "message": message, "status": status, "details": details or []}}).encode()
    return urllib.error.HTTPError(URL, code, message, {}, io.BytesIO(body))  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", KEY)


def connector(*items, settings=None, **kwargs) -> tuple[GeminiConnector, Opener]:
    opener = Opener(*items)
    settings = {"model": "gemini-4-hydrogen", **(settings or {})}  # pinned: these tests are not about discovery
    kwargs.setdefault("sleep", lambda _seconds: None)
    return GeminiConnector(settings, opener=opener, **kwargs), opener


def test_success_maps_text_usage_cost_and_request(state, tmp_path):
    (tmp_path / "a.py").write_text("print(1)\n")
    gem, opener = connector(answer("it prints"))
    request = Request("What does it do?", files=(base.parse_file_ref("a.py", tmp_path),), root=tmp_path, system="Be brief.")
    result = gem.run(request)
    assert result.ok and result.text == "it prints" and result.model == "gemini-4-hydrogen"
    assert (result.usage.input_tokens, result.usage.output_tokens, result.usage.cache_read_tokens) == (600, 80, 400)
    assert result.cost_usd == pytest.approx((600 * 1.5 + 80 * 7.5 + 400 * 0.075) / 1_000_000)
    call = opener.calls[0]
    assert call["url"] == f"{URL}/models/gemini-4-hydrogen:generateContent"
    assert call["headers"]["X-goog-api-key"] == KEY
    prompt = call["body"]["contents"][0]["parts"][0]["text"]
    assert prompt.index("<file") < prompt.index("What does it do?")
    assert call["body"]["systemInstruction"] == {"parts": [{"text": "Be brief."}]}
    assert "thinkingConfig" not in call["body"]["generationConfig"]
    assert call["timeout"] == request.timeout


def test_effort_max_is_xhigh_and_thoughts_are_skipped(state):
    reply = answer()
    reply["candidates"][0]["content"]["parts"] = [{"text": "thinking...", "thought": True}, {"text": "done"}]
    gem, opener = connector(reply)
    result = gem.run(Request("q", effort="max"))
    assert result.text == "done"
    assert opener.calls[0]["body"]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "XHIGH"}


def test_effort_comes_from_settings_when_the_request_has_none(state):
    gem, opener = connector(answer(), settings={"effort": "low"})
    gem.run(Request("q"))
    assert opener.calls[0]["body"]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "LOW"}


def test_schema_parses_the_json_answer(state):
    schema = {"type": "object"}
    gem, opener = connector(answer('{"ok": true}'))
    result = gem.run(Request("q", schema=schema))
    assert result.parsed == {"ok": True}
    config = opener.calls[0]["body"]["generationConfig"]
    assert config["responseMimeType"] == "application/json" and config["responseJsonSchema"] == schema


def test_schema_with_invalid_json_twice_is_bad_output(state):
    gem, opener = connector(answer("not json"))
    result = gem.run(Request("q", schema={"type": "object"}))
    assert result.error is not None and result.error.kind == "bad_output"
    assert result.attempts == 2 and len(opener.calls) == 2


def test_auth_errors(state):
    gem, _ = connector(failure(401, "UNAUTHENTICATED", f"bad key {KEY}"))
    result = gem.run(Request("q"))
    assert result.error is not None and result.error.kind == "auth"
    assert KEY not in result.error.message


def test_rate_limit_with_retry_info_is_kept_until_its_reset(state):
    details = [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "30s"}]
    gem, _ = connector(failure(429, "RESOURCE_EXHAUSTED", "quota", details))
    before = base.clock.now()
    result = gem.run(Request("q"))
    assert result.error is not None and result.error.kind == "limited" and result.error.until is not None
    assert timedelta(seconds=25) < result.error.until - before < timedelta(seconds=40)
    held = limits.active()
    assert "gemini/gemini-4-hydrogen" in held and "gemini" not in held  # Gemini counts per model


def test_a_model_without_quota_on_the_tier_holds_that_model_only(state):
    gem, _ = connector(failure(429, "RESOURCE_EXHAUSTED", "Quota exceeded ... limit: 0, model: gemini-4-carbon"))
    result = gem.run(Request("q", model="gemini-4-carbon"))
    assert result.error is not None and "no quota for this model on this key's tier" in result.error.message
    held = base.limited_until("gemini", "gemini-4-carbon")
    assert held is not None and held - base.clock.now() > timedelta(days=6) and base.limited_until("gemini") is None


def test_high_demand_is_tried_once_more(state):
    waits = []
    gem, opener = connector(failure(503, "UNAVAILABLE", "high demand"), answer("fine"), sleep=waits.append)
    result = gem.run(Request("q"))
    assert result.ok and result.text == "fine" and waits == [3.0]


def test_rate_limit_without_retry_info_has_no_reset(state):
    gem, _ = connector(failure(429, "RESOURCE_EXHAUSTED", "quota"))
    result = gem.run(Request("q"))
    assert result.error is not None and result.error.kind == "limited" and result.error.until is None


@pytest.mark.parametrize(
    ("code", "kind"),
    [
        (400, "invalid"),
        (403, "auth"),
        (402, "limited"),
        (408, "timeout"),
        (404, "invalid"),
        (500, "failed"),
        (503, "unavailable"),
    ],
)
def test_http_codes_map_to_kinds(state, code, kind):
    gem, _ = connector(failure(code, "X", "boom"), failure(code, "X", "boom"))  # a transient one is tried twice
    result = gem.run(Request("q"))
    assert result.error is not None and result.error.kind == kind


@pytest.mark.parametrize(
    ("exc", "kind"),
    [
        (TimeoutError("slow"), "timeout"),
        (TimeoutError("slow"), "timeout"),
        (urllib.error.URLError(TimeoutError("slow")), "timeout"),
        (urllib.error.URLError("no route"), "unavailable"),
        (ConnectionRefusedError("no"), "unavailable"),
    ],
)
def test_transport_failures(state, exc, kind):
    gem, _ = connector(exc)
    result = gem.run(Request("q"))
    assert result.error is not None and result.error.kind == kind


def test_blocked_prompt_and_blocked_answer_are_permission_errors(state):
    gem, _ = connector({"promptFeedback": {"blockReason": "SAFETY"}})
    result = gem.run(Request("q"))
    assert result.error is not None and result.error.kind == "permission" and "SAFETY" in result.error.message
    gem, _ = connector(answer("", finish="RECITATION"))
    assert gem.run(Request("q")).error.kind == "permission"  # type: ignore[union-attr]


def test_no_candidates_fail(state):
    gem, _ = connector({"candidates": []})
    assert gem.run(Request("q")).error.kind == "failed"  # type: ignore[union-attr]


def test_cut_answer_keeps_its_text_with_a_note_unless_a_schema_was_asked(state):
    gem, _ = connector(answer("half an ans", finish="MAX_TOKENS"))
    result = gem.run(Request("q"))
    assert result.ok and result.text == "half an ans\n[cut at the output limit]"
    assert gem.run(Request("q", schema={"type": "object"})).error.kind == "bad_output"  # type: ignore[union-attr]


def test_long_answers_are_clipped_to_disk(state):
    gem, _ = connector(answer("x" * (base.MAX_RESULT_CHARS + 5)))
    result = gem.run(Request("q"))
    assert result.raw_path is not None and Path(result.raw_path).is_file()


def test_delegate_is_refused(state):
    gem, opener = connector(answer())
    result = gem.run(Request("q", mode="delegate"))
    assert result.error is not None and result.error.kind == "invalid" and "codex" in result.error.message
    assert opener.calls == []


def test_no_key_is_unavailable(state, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY")
    gem, opener = connector(answer(), keychain=lambda service: None)
    ok, hint = gem.available()
    assert ok is False and "GEMINI_API_KEY" in hint and "gemini-api-key" in hint
    result = gem.run(Request("q"))
    assert result.error is not None and result.error.kind == "unavailable" and opener.calls == []


def test_key_from_the_keychain_never_leaks(state, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY")
    monkeypatch.setattr("sys.platform", "darwin")
    asked = []

    def keychain(service: str) -> str:
        asked.append(service)
        return KEY

    gem, opener = connector(answer(), keychain=keychain)
    assert gem.available()[0] is True
    request = Request("q")
    result = gem.run(request)
    assert asked[-1] == "gemini-api-key" and opener.calls[0]["headers"]["X-goog-api-key"] == KEY
    base.record(result, request, access="api", project=None)
    assert KEY not in json.dumps(result.to_dict())
    assert KEY not in (home() / base.LOG_FILE).read_text()


def test_models_follow_pages_and_keep_only_those_that_generate(state):
    first = {
        "models": [
            {"name": "models/gemini-4-neon", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/embed-1", "supportedGenerationMethods": ["embedContent"]},
        ],
        "nextPageToken": "next",
    }
    second = {"models": [{"name": "models/gemini-4-hydrogen", "supportedGenerationMethods": ["generateContent", "countTokens"]}]}
    gem, opener = connector(first, second)
    assert gem.models() == ["gemini-4-hydrogen", "gemini-4-neon"]
    assert "pageSize=1000" in opener.calls[0]["url"] and "pageToken=next" in opener.calls[1]["url"]
    assert opener.calls[0]["headers"]["X-goog-api-key"] == KEY


def test_models_error_is_raised(state):
    gem, _ = connector(failure(403, "PERMISSION_DENIED", "no"))
    with pytest.raises(base.ConnectorError) as err:
        gem.models()
    assert err.value.kind == "auth"


def test_registry_builds_the_connector(state):
    built = connectors.get("gemini", {"model": "gemini-4-neon"})
    assert isinstance(built, GeminiConnector) and built.model == "gemini-4-neon"
    assert built.name == "gemini" and built.access == "api" and built.capabilities == {"ask", "schema"}


def test_probe_tells_what_this_key_can_use():
    assert connector(answer())[0].probe("gemini-4-hydrogen") == "ok"
    zero = failure(429, "RESOURCE_EXHAUSTED", "Quota exceeded ... limit: 0, model: gemini-4-neon")
    assert connector(zero)[0].probe("gemini-4-neon") == "no_quota"
    assert base.limited_until("gemini", "gemini-4-neon") is not None  # held, as an ask would hold it
    assert connector(failure(404, "NOT_FOUND", "no longer available"))[0].probe("gemini-2.5-flash") == "missing"
    assert connector(failure(429, "RESOURCE_EXHAUSTED", "per minute"))[0].probe("gemini-3.6-flash") == "busy"
    with pytest.raises(base.ConnectorError):
        connector(failure(403, "PERMISSION_DENIED", "bad key"))[0].probe("gemini-4-hydrogen")
