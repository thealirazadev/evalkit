"""The deterministic assertion implementations.

Each assertion runs against the provider response text and returns ``(passed, message)``
where ``message`` is ``None`` on success and a specific one-line reason on failure.
Assertions are pure string/JSON logic with no network access; the ``judge`` assertion
lives in ``judge.py``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any

import jsonschema

from evalkit.suite import Assertion

AssertionResult = tuple[bool, str | None]
Handler = Callable[[Assertion, str], AssertionResult]

_HANDLERS: dict[str, Handler] = {}

# A Markdown fenced block: ```json (or any/no language tag) then the content up to the
# closing fence. Non-greedy so the first block wins; DOTALL so the body may span lines.
_FENCED_RE = re.compile(r"```[a-zA-Z0-9_+-]*[ \t]*\r?\n(.*?)```", re.DOTALL)


def _maybe_extract_fenced(assertion: Assertion, response: str) -> str:
    """When opted in, return the first fenced block's contents; otherwise the response as-is.

    Opt-in only (``extract_fenced``); with no fenced block the original response is returned
    so strict parsing still applies. Default behavior is unchanged.
    """
    if not assertion.extract_fenced:
        return response
    match = _FENCED_RE.search(response)
    return match.group(1).strip() if match else response


def _register(atype: str) -> Callable[[Handler], Handler]:
    def wrap(func: Handler) -> Handler:
        _HANDLERS[atype] = func
        return func

    return wrap


@_register("contains")
def _contains(assertion: Assertion, response: str) -> AssertionResult:
    value = str(assertion.value)
    if value in response:
        return True, None
    return False, f'contains: "{value}" not found in response'


@_register("not_contains")
def _not_contains(assertion: Assertion, response: str) -> AssertionResult:
    value = str(assertion.value)
    if value not in response:
        return True, None
    return False, f'not_contains: "{value}" found in response'


@_register("equals")
def _equals(assertion: Assertion, response: str) -> AssertionResult:
    value = str(assertion.value)
    if response.strip() == value:
        return True, None
    return False, f'equals: response does not equal "{value}"'


@_register("regex")
def _regex(assertion: Assertion, response: str) -> AssertionResult:
    # Compiled at load time in suite.py, so it is always present and valid here.
    assert assertion.compiled is not None
    if assertion.compiled.search(response):
        return True, None
    return False, f"regex: /{assertion.pattern}/ did not match response"


# A model stuck in a loop can emit thousands of "[" in a row. json and jsonschema raise
# RecursionError on that, which is not a ValueError and would end the whole run, so it fails
# just this assertion instead.
_TOO_DEEP = "response JSON is nested too deeply to check"


@_register("json_valid")
def _json_valid(assertion: Assertion, response: str) -> AssertionResult:
    text = _maybe_extract_fenced(assertion, response)
    try:
        json.loads(text)
    except (ValueError, TypeError):
        return False, "json_valid: response is not valid JSON"
    except RecursionError:
        return False, f"json_valid: {_TOO_DEEP}"
    return True, None


@_register("json_schema")
def _json_schema(assertion: Assertion, response: str) -> AssertionResult:
    text = _maybe_extract_fenced(assertion, response)
    try:
        instance = json.loads(text)
    except (ValueError, TypeError):
        return False, "json_schema: response is not valid JSON"
    except RecursionError:
        return False, f"json_schema: {_TOO_DEEP}"
    validator = jsonschema.Draft202012Validator(assertion.schema)
    try:
        error = next(iter(validator.iter_errors(instance)), None)
    except RecursionError:
        return False, f"json_schema: {_TOO_DEEP}"
    if error is None:
        return True, None
    return False, f"json_schema: {error.message}"


@_register("max_length")
def _max_length(assertion: Assertion, response: str) -> AssertionResult:
    limit = int(assertion.value)
    if len(response) <= limit:
        return True, None
    return False, f"max_length: response length {len(response)} exceeds {limit}"


ToolCalls = list[dict[str, Any]] | tuple[dict[str, Any], ...]


def _calls_named(tool_calls: ToolCalls, name: str) -> list[dict[str, Any]]:
    return [call for call in tool_calls if call.get("name") == name]


def _called_names(tool_calls: ToolCalls) -> str:
    return ", ".join(str(call.get("name")) for call in tool_calls) or "none"


def _same(expected: Any, actual: Any) -> bool:
    """JSON equality: like ``==`` except that a boolean only equals a boolean.

    Python treats ``True == 1`` and ``False == 0``, so plain ``==`` would let an expected
    ``true`` match a call that sent ``1``. Lists and objects compare element by element.
    """
    if isinstance(expected, bool) or isinstance(actual, bool):
        return type(expected) is type(actual) and expected == actual
    if isinstance(expected, list):
        return (
            isinstance(actual, list)
            and len(expected) == len(actual)
            and all(_same(e, a) for e, a in zip(expected, actual, strict=True))
        )
    if isinstance(expected, dict):
        return (
            isinstance(actual, dict)
            and expected.keys() == actual.keys()
            and all(_same(value, actual[key]) for key, value in expected.items())
        )
    return bool(expected == actual)


def _subset(expected: Any, actual: Any) -> bool:
    """True when every key in ``expected`` is in ``actual`` with a matching value (recursively)."""
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(
            key in actual and _subset(value, actual[key]) for key, value in expected.items()
        )
    return _same(expected, actual)


def _evaluate_tool_assertion(assertion: Assertion, tool_calls: ToolCalls) -> AssertionResult:
    name = str(assertion.value)
    matches = _calls_named(tool_calls, name)
    if assertion.type == "tool_called":
        if matches:
            return True, None
        return False, f"expected a call to {name}, called: {_called_names(tool_calls)}"
    if assertion.type == "tool_not_called":
        if not matches:
            return True, None
        return False, f"{name} must not be called, but was called {len(matches)} time(s)"
    if any(_subset(assertion.args, call.get("arguments")) for call in matches):
        return True, None
    if not matches:
        return False, f"expected a call to {name}, called: {_called_names(tool_calls)}"
    seen = json.dumps(matches[0].get("arguments"), sort_keys=True)[:120]
    return False, f"{name} was called without arguments matching {assertion.args}; got {seen}"


def evaluate_assertion(
    assertion: Assertion, response: str, tool_calls: ToolCalls = ()
) -> AssertionResult:
    """Evaluate one deterministic assertion against the response text and tool calls."""
    if assertion.type.startswith("tool_"):
        return _evaluate_tool_assertion(assertion, tool_calls)
    handler = _HANDLERS.get(assertion.type)
    if handler is None:
        raise ValueError(f"no deterministic handler for assertion type {assertion.type!r}")
    return handler(assertion, response)
