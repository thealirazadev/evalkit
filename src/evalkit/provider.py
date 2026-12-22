"""httpx wrapper: one chat call, retries, error mapping, usage capture.

The only module that touches the network. The client is built from a transport so
tests inject ``httpx.MockTransport`` and never open a real connection. The API key is
set once as a Bearer header on the client and is never logged.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import random
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

from evalkit.errors import ProviderError

logger = logging.getLogger("evalkit")

CHAT_PATH = "/chat/completions"
DEFAULT_MAX_ATTEMPTS = 3
RETRY_BASE_DELAY = 0.5
# Upper bound on any single wait between attempts. A server may send a Retry-After of an
# hour; honoring it verbatim would park a worker (and a CI job) for that long.
MAX_RETRY_DELAY = 30.0
AUTH_STATUS = frozenset({401, 403})
# 408 Request Timeout and 429 Too Many Requests are transient by definition; so is any 5xx.
RETRYABLE_CLIENT_STATUS = frozenset({408, 429})
# Longest provider error message carried into a case's error reason.
MAX_DETAIL_CHARS = 200
AUTH_MESSAGE = "API key missing or invalid. Set EVALKIT_API_KEY."


class ProviderCallError(Exception):
    """A per-case provider failure (not auth). Carries a short reason for the case error."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class ProviderResponse:
    """A parsed provider response: message text, token usage, and measured latency."""

    text: str
    prompt_tokens: int | None
    completion_tokens: int | None
    latency_ms: int
    tool_calls: tuple[dict[str, Any], ...] = ()


def _is_loopback(host: str) -> bool:
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def sends_key_in_cleartext(base_url: str) -> bool:
    """True when ``base_url`` is plain http to a non-loopback host.

    A Bearer token over http can be read by anything on the path. Loopback is exempt:
    a local model server (or a local proxy) on http://localhost is a normal setup and
    the key never leaves the machine.
    """
    parts = urlsplit(base_url)
    if parts.scheme.lower() != "http":
        return False
    return not _is_loopback((parts.hostname or "").lower())


def build_client(
    base_url: str,
    api_key: str | None,
    timeout_seconds: float,
    transport: httpx.BaseTransport | None = None,
) -> httpx.Client:
    """Build the HTTP client with the Bearer header and timeout applied once."""
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
        if sends_key_in_cleartext(base_url):
            logger.warning(
                "Warning: the provider base URL uses plain http to %s, so the API key is "
                "sent unencrypted on every request. Use an https URL.",
                urlsplit(base_url).hostname,
            )
    return httpx.Client(
        base_url=base_url,
        headers=headers,
        timeout=timeout_seconds,
        transport=transport,
    )


def _int_or_none(value: object) -> int | None:
    """A token count, or None when it is not a non-negative integer.

    A negative count would price the call below zero, and the cache refuses to read one
    back, so every rerun of that case would miss the cache and pay the provider again.
    """
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


# A JSON body can spell half of a surrogate pair ("\\ud83d" with its partner cut off). Python
# decodes it to a lone surrogate, which cannot be encoded as UTF-8, so the cache write, the
# reports, and the terminal would all fail on it; it is replaced the way a decoder would.
_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


def _clean(value: Any) -> Any:
    """``value`` with every lone surrogate in its strings (keys too) replaced by U+FFFD."""
    if isinstance(value, str):
        return _LONE_SURROGATE.sub("\ufffd", value)
    if isinstance(value, list):
        return [_clean(item) for item in value]
    if isinstance(value, dict):
        return {_clean(key): _clean(item) for key, item in value.items()}
    return value


def _parse_success(resp: httpx.Response, latency_ms: int) -> ProviderResponse:
    try:
        data = resp.json()
    except (ValueError, RecursionError) as exc:  # RecursionError: nesting too deep to decode
        raise ProviderCallError("malformed provider response") from exc
    try:
        message = data["choices"][0]["message"]
        text = message.get("content")
    except (KeyError, IndexError, TypeError, AttributeError) as exc:
        raise ProviderCallError("malformed provider response") from exc
    # A reply that only calls tools has no text content.
    text = "" if text is None else text
    if not isinstance(text, str):
        raise ProviderCallError("malformed provider response")
    tool_calls = _parse_tool_calls(message.get("tool_calls"))
    usage = data.get("usage") or {}
    if not isinstance(usage, dict):
        usage = {}
    return ProviderResponse(
        text=_clean(text),
        prompt_tokens=_int_or_none(usage.get("prompt_tokens")),
        completion_tokens=_int_or_none(usage.get("completion_tokens")),
        latency_ms=latency_ms,
        tool_calls=tuple(_clean(call) for call in tool_calls),
    )


def _parse_tool_calls(raw: object) -> tuple[dict[str, Any], ...]:
    """Normalize OpenAI-style tool calls to ``{"name", "arguments"}`` with parsed arguments."""
    if not isinstance(raw, list):
        return ()
    calls = []
    for item in raw:
        function = item.get("function") if isinstance(item, dict) else None
        if not isinstance(function, dict) or not isinstance(function.get("name"), str):
            raise ProviderCallError("malformed tool call in provider response")
        calls.append({"name": function["name"], "arguments": _parse_arguments(function)})
    return tuple(calls)


def _parse_arguments(function: dict[str, Any]) -> Any:
    """A tool call's arguments as a value: decoded from the usual JSON string, taken as is when
    the server already sent an object, and otherwise kept under ``_unparsed`` for the report.
    """
    raw = function.get("arguments") or "{}"
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except (ValueError, RecursionError):
            pass
    return {"_unparsed": raw}


def _retry_after(resp: httpx.Response, now: Callable[[], datetime] | None = None) -> float | None:
    """Seconds the server asked us to wait, from delta-seconds or an HTTP-date Retry-After."""
    raw = resp.headers.get("Retry-After")
    if raw is None:
        return None
    raw = raw.strip()
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError):
        return None
    if when.tzinfo is None:  # RFC 9110 dates are GMT; tolerate a missing zone.
        when = when.replace(tzinfo=UTC)
    current = now() if now is not None else datetime.now(UTC)
    return max(0.0, (when - current).total_seconds())


def _backoff(
    attempt: int, retry_after: float | None, rng: Callable[[], float] = random.random
) -> float:
    """Delay before the next attempt, never longer than ``MAX_RETRY_DELAY``.

    A server-provided Retry-After is honored as given (capped). Otherwise the delay is
    exponential with "equal jitter": half the exponential step is fixed and half is random,
    so concurrent workers that hit the same 429 do not all retry in the same instant.
    """
    if retry_after is not None:
        return min(retry_after, MAX_RETRY_DELAY)
    step = RETRY_BASE_DELAY * (2 ** (attempt - 1))
    return min(step / 2 + rng() * step / 2, MAX_RETRY_DELAY)


def _error_detail(resp: httpx.Response) -> str:
    """A short, single-line error message from the provider's error body, or ''.

    Understands the common ``{"error": {"message": ...}}`` shape plus a bare ``error`` or
    ``message`` string. Never includes request data; auth failures do not reach here.
    """
    try:
        data = resp.json()
    except ValueError:
        return ""
    message: object = None
    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict):
            message = error.get("message")
        elif isinstance(error, str):
            message = error
        if message is None:
            message = data.get("message")
    if not isinstance(message, str):
        return ""
    line = " ".join(message.split())
    if len(line) > MAX_DETAIL_CHARS:
        line = line[: MAX_DETAIL_CHARS - 3] + "..."
    return line


def _status_reason(resp: httpx.Response) -> str:
    detail = _error_detail(resp)
    return f"{resp.status_code}: {detail}" if detail else str(resp.status_code)


def complete_chat(
    client: httpx.Client,
    model: str,
    messages: list[dict[str, str]],
    params: dict[str, object],
    *,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    sleep: Callable[[float], None] = time.sleep,
    rng: Callable[[], float] = random.random,
) -> ProviderResponse:
    """Send one chat-completions request, retrying transient failures.

    401/403 raise ``ProviderError`` and abort the whole run. 408, 429, 5xx, timeouts, and
    connection errors retry up to ``max_attempts`` with jittered exponential backoff
    (honoring ``Retry-After``, capped at ``MAX_RETRY_DELAY``); if still failing, a
    ``ProviderCallError`` marks just this case. Other 4xx fail the case at once. Either
    way the reason carries the provider's own error message when it sent one.
    """
    body = {"model": model, "messages": messages, **params}
    reason = "unknown provider error"
    for attempt in range(1, max_attempts + 1):
        retry_after: float | None = None
        start = time.perf_counter()
        try:
            resp = client.post(CHAT_PATH, json=body)
        except httpx.TimeoutException:
            reason = "request timed out"
        except httpx.RequestError as exc:
            reason = f"connection error ({type(exc).__name__})"
        else:
            status = resp.status_code
            # Only the status and attempt are logged, never the Authorization header.
            logger.debug("event=request status_code=%d attempt=%d", status, attempt)
            if status in AUTH_STATUS:
                raise ProviderError(AUTH_MESSAGE)
            if 200 <= status < 300:
                latency_ms = int((time.perf_counter() - start) * 1000)
                return _parse_success(resp, latency_ms)
            if status in RETRYABLE_CLIENT_STATUS or status >= 500:
                reason = _status_reason(resp)
                retry_after = _retry_after(resp)
            else:
                # Non-retryable client error (e.g. 400): fail this case immediately.
                raise ProviderCallError(_status_reason(resp))

        if attempt < max_attempts:
            sleep(_backoff(attempt, retry_after, rng))

    raise ProviderCallError(f"{reason} after {max_attempts} attempts")
