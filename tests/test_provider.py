"""Provider HTTP layer: request shape, usage capture, retries, and error mapping."""

import json
import logging
from datetime import UTC, datetime

import httpx
import pytest
from conftest import chat_response

from evalkit.errors import ProviderError
from evalkit.provider import (
    MAX_RETRY_DELAY,
    ProviderCallError,
    _backoff,
    _error_detail,
    _retry_after,
    build_client,
    complete_chat,
    sends_key_in_cleartext,
)


def _client(transport_factory, handler):
    rec = transport_factory(handler)
    client = build_client("https://api.example.com/v1", "secret-key", 5.0, rec.transport)
    return client, rec


def test_request_shape_and_bearer_header(transport_factory):
    client, rec = _client(transport_factory, lambda req, n: chat_response("hello"))
    messages = [{"role": "user", "content": "hi"}]
    resp = complete_chat(client, "example-model-1", messages, {"temperature": 0, "max_tokens": 512})
    assert resp.text == "hello"

    sent = rec.requests[0]
    assert sent.method == "POST"
    assert str(sent.url) == "https://api.example.com/v1/chat/completions"
    assert sent.headers["Authorization"] == "Bearer secret-key"
    body = json.loads(sent.content)
    assert body["model"] == "example-model-1"
    assert body["messages"] == messages
    assert body["temperature"] == 0
    assert body["max_tokens"] == 512


def test_usage_captured(transport_factory):
    client, _ = _client(
        transport_factory,
        lambda req, n: chat_response("x", prompt_tokens=123, completion_tokens=45),
    )
    resp = complete_chat(client, "m", [{"role": "user", "content": "hi"}], {})
    assert resp.prompt_tokens == 123
    assert resp.completion_tokens == 45
    assert resp.latency_ms >= 0


def test_negative_usage_is_unknown(transport_factory):
    client, _ = _client(
        transport_factory,
        lambda req, n: chat_response("x", prompt_tokens=-1, completion_tokens=-5),
    )
    resp = complete_chat(client, "m", [{"role": "user", "content": "hi"}], {})
    assert (resp.prompt_tokens, resp.completion_tokens) == (None, None)


def test_missing_usage_tolerated(transport_factory):
    client, _ = _client(transport_factory, lambda req, n: chat_response("x", include_usage=False))
    resp = complete_chat(client, "m", [{"role": "user", "content": "hi"}], {})
    assert resp.prompt_tokens is None
    assert resp.completion_tokens is None
    assert resp.text == "x"


def test_empty_content_is_valid(transport_factory):
    client, _ = _client(transport_factory, lambda req, n: chat_response(""))
    resp = complete_chat(client, "m", [{"role": "user", "content": "hi"}], {})
    assert resp.text == ""


def test_malformed_body_is_call_error(transport_factory):
    client, _ = _client(transport_factory, lambda req, n: httpx.Response(200, json={"nope": 1}))
    with pytest.raises(ProviderCallError) as exc:
        complete_chat(client, "m", [{"role": "user", "content": "hi"}], {})
    assert "malformed" in exc.value.reason


def test_deeply_nested_body_is_call_error(transport_factory):
    deep = httpx.Response(200, text='{"choices": ' + "[" * 100_000)
    client, _ = _client(transport_factory, lambda req, n: deep)
    with pytest.raises(ProviderCallError) as exc:
        complete_chat(client, "m", [{"role": "user", "content": "hi"}], {})
    assert "malformed" in exc.value.reason


def test_deeply_nested_tool_arguments_are_kept_unparsed(transport_factory):
    arguments = "[" * 100_000
    call = {"type": "function", "function": {"name": "f", "arguments": arguments}}
    body = {"choices": [{"message": {"content": None, "tool_calls": [call]}}]}
    client, _ = _client(transport_factory, lambda req, n: httpx.Response(200, json=body))
    resp = complete_chat(client, "m", [{"role": "user", "content": "hi"}], {})
    assert resp.tool_calls == ({"name": "f", "arguments": {"_unparsed": arguments}},)


def test_auth_failure_aborts(transport_factory):
    client, rec = _client(transport_factory, lambda req, n: httpx.Response(401))
    with pytest.raises(ProviderError) as exc:
        complete_chat(client, "m", [{"role": "user", "content": "hi"}], {})
    assert exc.value.message == "API key missing or invalid. Set EVALKIT_API_KEY."
    assert exc.value.exit_code == 2
    assert rec.call_count == 1  # no retries on auth failure


def test_retry_then_success(transport_factory):
    def handler(req, n):
        return httpx.Response(503) if n < 3 else chat_response("recovered")

    client, rec = _client(transport_factory, handler)
    resp = complete_chat(client, "m", [{"role": "user", "content": "hi"}], {}, sleep=lambda s: None)
    assert resp.text == "recovered"
    assert rec.call_count == 3


def test_retry_exhausted_is_call_error(transport_factory):
    client, rec = _client(transport_factory, lambda req, n: httpx.Response(503))
    with pytest.raises(ProviderCallError) as exc:
        complete_chat(client, "m", [{"role": "user", "content": "hi"}], {}, sleep=lambda s: None)
    assert "503 after 3 attempts" in exc.value.reason
    assert rec.call_count == 3


def test_timeout_retries(transport_factory):
    def handler(req, n):
        raise httpx.ConnectTimeout("slow")

    client, rec = _client(transport_factory, handler)
    with pytest.raises(ProviderCallError) as exc:
        complete_chat(client, "m", [{"role": "user", "content": "hi"}], {}, sleep=lambda s: None)
    assert "timed out" in exc.value.reason
    assert rec.call_count == 3


def test_retry_after_header_honored(transport_factory):
    delays = []

    def handler(req, n):
        return httpx.Response(429, headers={"Retry-After": "7"}) if n < 2 else chat_response("ok")

    client, rec = _client(transport_factory, handler)
    complete_chat(client, "m", [{"role": "user", "content": "hi"}], {}, sleep=delays.append)
    assert delays == [7.0]


def test_non_retryable_client_error(transport_factory):
    client, rec = _client(transport_factory, lambda req, n: httpx.Response(400))
    with pytest.raises(ProviderCallError) as exc:
        complete_chat(client, "m", [{"role": "user", "content": "hi"}], {}, sleep=lambda s: None)
    assert exc.value.reason == "400"
    assert rec.call_count == 1  # 400 is not retried


def test_retry_after_is_capped(transport_factory):
    delays = []

    def handler(req, n):
        return httpx.Response(429, headers={"Retry-After": "3600"}) if n < 2 else chat_response()

    client, _ = _client(transport_factory, handler)
    complete_chat(client, "m", [{"role": "user", "content": "hi"}], {}, sleep=delays.append)
    assert delays == [MAX_RETRY_DELAY]


def test_retry_after_http_date():
    now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    resp = httpx.Response(503, headers={"Retry-After": "Thu, 01 Jan 2026 12:00:12 GMT"})
    assert _retry_after(resp, now=lambda: now) == pytest.approx(12.0)
    # A date in the past means "retry now", never a negative sleep.
    past = httpx.Response(503, headers={"Retry-After": "Thu, 01 Jan 2026 11:00:00 GMT"})
    assert _retry_after(past, now=lambda: now) == 0.0


@pytest.mark.parametrize("raw", ["soon", "", "Thu, 99 Foo 2026"])
def test_unparseable_retry_after_falls_back_to_backoff(raw):
    assert _retry_after(httpx.Response(429, headers={"Retry-After": raw})) is None


def test_backoff_is_jittered_and_bounded(monkeypatch):
    monkeypatch.setattr("evalkit.provider.RETRY_BASE_DELAY", 0.5)
    # Equal jitter: half the exponential step is fixed, half scales with the random draw.
    assert _backoff(1, None, rng=lambda: 0.0) == pytest.approx(0.25)
    assert _backoff(1, None, rng=lambda: 1.0) == pytest.approx(0.5)
    assert _backoff(3, None, rng=lambda: 0.5) == pytest.approx(1.5)
    # Never beyond the cap, however many attempts.
    assert _backoff(20, None, rng=lambda: 1.0) == MAX_RETRY_DELAY
    # Retry-After is used as given (no jitter) up to the cap.
    assert _backoff(1, 2.0, rng=lambda: 0.9) == 2.0


def test_concurrent_retries_do_not_share_one_delay(transport_factory, monkeypatch):
    monkeypatch.setattr("evalkit.provider.RETRY_BASE_DELAY", 0.5)
    draws = iter([0.1, 0.9])
    delays = []

    def handler(req, n):
        return httpx.Response(503) if n < 3 else chat_response()

    client, _ = _client(transport_factory, handler)
    complete_chat(
        client,
        "m",
        [{"role": "user", "content": "hi"}],
        {},
        sleep=delays.append,
        rng=lambda: next(draws),
    )
    assert delays == [pytest.approx(0.275), pytest.approx(0.95)]


def test_408_is_retried(transport_factory):
    def handler(req, n):
        return httpx.Response(408) if n < 2 else chat_response("ok")

    client, rec = _client(transport_factory, handler)
    resp = complete_chat(client, "m", [{"role": "user", "content": "hi"}], {}, sleep=lambda s: None)
    assert resp.text == "ok"
    assert rec.call_count == 2


def test_client_error_reason_carries_the_provider_message(transport_factory):
    body = {"error": {"message": "The model `nope` does not exist.\n", "type": "invalid"}}
    client, rec = _client(transport_factory, lambda req, n: httpx.Response(404, json=body))
    with pytest.raises(ProviderCallError) as exc:
        complete_chat(client, "nope", [{"role": "user", "content": "hi"}], {})
    assert exc.value.reason == "404: The model `nope` does not exist."
    assert rec.call_count == 1


def test_exhausted_retry_reason_carries_the_provider_message(transport_factory):
    body = {"error": "Rate limit reached for requests"}
    client, _ = _client(transport_factory, lambda req, n: httpx.Response(429, json=body))
    with pytest.raises(ProviderCallError) as exc:
        complete_chat(client, "m", [{"role": "user", "content": "hi"}], {}, sleep=lambda s: None)
    assert exc.value.reason == "429: Rate limit reached for requests after 3 attempts"


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"message": "bad   request\n\tbody"}, "bad request body"),
        ({"error": {"message": 5}}, ""),
        ({"error": {"code": "x"}}, ""),
        (["not", "a", "dict"], ""),
        ({"error": {"message": "x" * 500}}, "x" * 197 + "..."),
    ],
)
def test_error_detail_shapes(body, expected):
    assert _error_detail(httpx.Response(400, json=body)) == expected


def test_error_detail_tolerates_non_json_body():
    assert _error_detail(httpx.Response(502, text="<html>Bad gateway</html>")) == ""


def test_any_2xx_is_success(transport_factory):
    def handler(req, n):
        return httpx.Response(201, json={"choices": [{"message": {"content": "made"}}]})

    client, rec = _client(transport_factory, handler)
    resp = complete_chat(client, "m", [{"role": "user", "content": "hi"}], {})
    assert resp.text == "made"
    assert rec.call_count == 1


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://api.example.com/v1", True),
        ("HTTP://api.example.com/v1", True),
        ("http://10.0.0.5:8000/v1", True),
        ("https://api.example.com/v1", False),
        ("http://localhost:11434/v1", False),
        ("http://models.localhost/v1", False),
        ("http://127.0.0.1:8000/v1", False),
        ("http://127.8.9.10/v1", False),
        ("http://[::1]:8000/v1", False),
    ],
)
def test_sends_key_in_cleartext(url, expected):
    assert sends_key_in_cleartext(url) is expected


@pytest.fixture
def evalkit_caplog(caplog, monkeypatch):
    # configure_logging (run by CLI tests) stops propagation; caplog needs it here.
    monkeypatch.setattr(logging.getLogger("evalkit"), "propagate", True)
    return caplog


def test_plain_http_with_a_key_warns_without_leaking_it(evalkit_caplog):
    caplog = evalkit_caplog
    with caplog.at_level(logging.WARNING, logger="evalkit"):
        build_client("http://api.example.com/v1", "secret-key", 5.0)
    assert len(caplog.records) == 1
    message = caplog.records[0].getMessage()
    assert "plain http to api.example.com" in message
    assert "secret-key" not in message


@pytest.mark.parametrize(
    ("url", "key"),
    [
        ("https://api.example.com/v1", "secret-key"),
        ("http://localhost:8000/v1", "secret-key"),
        ("http://api.example.com/v1", None),
    ],
)
def test_no_cleartext_warning_when_safe_or_keyless(evalkit_caplog, url, key):
    caplog = evalkit_caplog
    with caplog.at_level(logging.WARNING, logger="evalkit"):
        build_client(url, key, 5.0)
    assert caplog.records == []
