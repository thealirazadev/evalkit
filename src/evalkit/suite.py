"""Suite discovery, YAML load, validation, and {{variable}} rendering.

A suite is one YAML document: a prompt template plus a list of cases, each carrying
variable values and assertions. Validation is strict and happens before any provider
call, so a bad suite fails fast with a one-line, file-named message (exit 2).
"""

from __future__ import annotations

import glob as globlib
import logging
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import jsonschema
import yaml

from evalkit.errors import SuiteError

logger = logging.getLogger("evalkit")

KNOWN_ASSERTIONS = frozenset(
    {
        "contains",
        "not_contains",
        "regex",
        "equals",
        "json_valid",
        "json_schema",
        "max_length",
        "judge",
        "tool_called",
        "tool_not_called",
        "tool_args",
    }
)

# Request fields evalkit fills itself, with the suite field to use instead. Params are
# spread into the request after them, so allowing these keys would make the provider answer a
# different model or conversation than the one reported, cached, and priced.
RESERVED_PARAMS = {"model": "'model'", "messages": "'system' and 'prompt'"}

# A template variable: {{ name }} where name is a Python-identifier-like token.
VARIABLE_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")

_SCALAR_TYPES = (str, int, float, bool)

# How a bool var renders in a template. "python" (the default) keeps str() output, True/False,
# so existing prompts and their cache entries stay byte-identical; "json" gives true/false.
BOOL_FORMATS = ("python", "json")


@dataclass(frozen=True)
class Assertion:
    """A single assertion. Only the fields relevant to ``type`` are populated."""

    type: str
    value: Any = None
    pattern: str | None = None
    compiled: re.Pattern[str] | None = None
    schema: dict[str, Any] | None = None
    rubric: str | None = None
    extract_fenced: bool = False
    args: dict[str, Any] | None = None


@dataclass(frozen=True)
class Case:
    """One test case: variable values plus the assertions its response must satisfy."""

    name: str
    vars: dict[str, Any]
    assertions: tuple[Assertion, ...]
    samples: int = 1
    threshold: float = 1.0


@dataclass(frozen=True)
class Suite:
    """A loaded, validated suite ready to run."""

    name: str
    file: str
    description: str | None
    model: str | None
    params: dict[str, Any]
    system_template: str | None
    prompt_template: str
    cases: tuple[Case, ...]
    bool_format: str = "python"


def case_key(suite_name: str, case_name: str) -> str:
    """The ``suite/case`` key that identifies a case in baselines, reports, and ``-k``."""
    return f"{suite_name}/{case_name}"


def ensure_unique_keys(suites: Sequence[Suite]) -> None:
    """Reject a suite set where two cases would share a ``suite/case`` key.

    Baselines, the baseline diff, and the reports index cases by that key, so a collision
    makes one case silently stand in for the other: a regression in one file can be masked
    by the passing twin in another. Suite names must therefore be unique per run, and a
    ``/`` inside a name must not let two different suite/case pairs spell the same key.
    """
    suite_files: dict[str, str] = {}
    for suite in suites:
        first = suite_files.setdefault(suite.name, suite.file)
        if first != suite.file:
            raise SuiteError(
                f'Duplicate suite name "{suite.name}" in {first} and {suite.file}; '
                "suite names must be unique per run"
            )
    owners: dict[str, str] = {}
    for suite in suites:
        for case in suite.cases:
            key = case_key(suite.name, case.name)
            first = owners.setdefault(key, suite.file)
            if first != suite.file:
                raise SuiteError(
                    f'Case key "{key}" is produced by both {first} and {suite.file}; '
                    "rename a suite or case so every suite/case key is unique"
                )


def discover_suites(paths: Sequence[str], glob: str, cwd: Path) -> list[Path]:
    """Resolve suite file paths from explicit args or the config glob (deterministic order)."""
    found: list[Path] = []
    if paths:
        for raw in paths:
            path = Path(raw)
            if not path.is_absolute():
                path = cwd / path
            if path.is_dir():
                for pattern in ("*.yaml", "*.yml"):
                    found.extend(path.rglob(pattern))
            elif path.is_file():
                found.append(path)
            else:
                raise SuiteError(f"Suite path not found: {raw}")
    else:
        pattern = str(cwd / glob)
        found = [Path(m) for m in globlib.glob(pattern, recursive=True) if Path(m).is_file()]

    unique = sorted({p.resolve() for p in found})
    if not unique:
        raise SuiteError("No suite files found. Pass paths or set 'suites' in evalkit.yaml.")
    return unique


def _display_path(path: Path, cwd: Path) -> str:
    try:
        return os.path.relpath(path, cwd)
    except ValueError:
        return str(path)


def _first_line(text: str) -> str:
    return text.strip().splitlines()[0] if text.strip() else text


def _read_yaml(path: Path, file: str) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SuiteError(f"Invalid suite {file}: {exc.strerror or exc}") from exc
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        reason = _first_line(str(getattr(exc, "problem", None) or exc))
        raise SuiteError(f"Invalid suite {file}: {reason}") from exc
    if data is None:
        raise SuiteError(f"Invalid suite {file}: file is empty")
    if not isinstance(data, Mapping):
        raise SuiteError(f"Invalid suite {file}: top level must be a mapping")
    return dict(data)


def _require_str(value: Any, file: str, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SuiteError(f"Invalid suite {file}: '{field_name}' must be a non-empty string")
    return value


def _extract_fenced_flag(raw: Mapping[str, Any], file: str, where: str) -> bool:
    """Read the opt-in ``extract_fenced`` flag for a JSON assertion; default False."""
    value = raw.get("extract_fenced", False)
    if not isinstance(value, bool):
        raise SuiteError(f"Invalid suite {file}: {where}: 'extract_fenced' must be a boolean")
    return value


def _parse_assertion(raw: Any, file: str, case_name: str) -> Assertion:
    where = f'case "{case_name}"'
    if not isinstance(raw, Mapping) or "type" not in raw:
        raise SuiteError(f"Invalid suite {file}: {where}: each assertion needs a 'type'")
    atype = raw["type"]
    if atype not in KNOWN_ASSERTIONS:
        raise SuiteError(f'Invalid suite {file}: {where}: unknown assertion type "{atype}"')

    if atype in ("contains", "not_contains", "equals"):
        if "value" not in raw:
            raise SuiteError(f"Invalid suite {file}: {where}: {atype} requires 'value'")
        value = raw["value"]
        # YAML turns unquoted true/yes/no into a bool and an empty value into null; str() would
        # then look for "True" or "None", which is never what the suite author meant.
        if not isinstance(value, str | int | float) or isinstance(value, bool):
            raise SuiteError(
                f"Invalid suite {file}: {where}: {atype} 'value' must be text or a number "
                '(quote it, e.g. value: "true")'
            )
        return Assertion(type=atype, value=str(value))

    if atype == "regex":
        if "pattern" not in raw:
            raise SuiteError(f"Invalid suite {file}: {where}: regex requires 'pattern'")
        pattern = raw["pattern"]
        if not isinstance(pattern, str):
            raise SuiteError(f"Invalid suite {file}: {where}: regex 'pattern' must be a string")
        try:
            compiled = re.compile(pattern)
        except re.error as exc:
            raise SuiteError(
                f"Invalid suite {file}: {where}: invalid regex '{pattern}': {exc}"
            ) from exc
        return Assertion(type=atype, pattern=pattern, compiled=compiled)

    if atype == "json_valid":
        return Assertion(type=atype, extract_fenced=_extract_fenced_flag(raw, file, where))

    if atype == "json_schema":
        schema = raw.get("schema")
        if not isinstance(schema, Mapping):
            raise SuiteError(f"Invalid suite {file}: {where}: json_schema requires a 'schema' map")
        schema = dict(schema)
        # Check the schema against its meta-schema now, so a malformed schema fails at load
        # (exit 2) like a bad regex, not with an opaque error mid-run when it first validates.
        try:
            jsonschema.Draft202012Validator.check_schema(schema)
        except jsonschema.exceptions.SchemaError as exc:
            reason = str(exc).splitlines()[0]
            raise SuiteError(
                f"Invalid suite {file}: {where}: invalid json_schema: {reason}"
            ) from exc
        return Assertion(
            type=atype,
            schema=schema,
            extract_fenced=_extract_fenced_flag(raw, file, where),
        )

    if atype == "max_length":
        value = raw.get("value")
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise SuiteError(
                f"Invalid suite {file}: {where}: max_length 'value' must be a non-negative integer"
            )
        return Assertion(type=atype, value=value)

    if atype in ("tool_called", "tool_not_called", "tool_args"):
        name = raw.get("value")
        if not isinstance(name, str) or not name.strip():
            raise SuiteError(f"Invalid suite {file}: {where}: {atype} 'value' must be a tool name")
        if atype != "tool_args":
            return Assertion(type=atype, value=name)
        args = raw.get("args")
        if not isinstance(args, Mapping) or not args:
            raise SuiteError(f"Invalid suite {file}: {where}: tool_args requires an 'args' map")
        return Assertion(type=atype, value=name, args=dict(args))

    # judge
    rubric = raw.get("rubric")
    if not isinstance(rubric, str) or not rubric.strip():
        raise SuiteError(f"Invalid suite {file}: {where}: judge requires a non-empty 'rubric'")
    return Assertion(type=atype, rubric=rubric)


def _validate_samples(value: Any, file: str, context: str) -> int:
    """Validate a ``samples`` value (integer >= 1); ``context`` names the case, or is empty."""
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise SuiteError(f"Invalid suite {file}: {context}'samples' must be an integer >= 1")
    return value


def _validate_threshold(value: Any, file: str, context: str) -> float:
    """Validate a ``threshold`` (number in (0, 1]); ``context`` names the case, or is empty."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise SuiteError(f"Invalid suite {file}: {context}'threshold' must be a number")
    if not 0 < value <= 1:
        raise SuiteError(f"Invalid suite {file}: {context}'threshold' must be in (0, 1]")
    return float(value)


def _parse_case(
    raw: Any, file: str, seen: set[str], default_samples: int, default_threshold: float
) -> Case:
    if not isinstance(raw, Mapping):
        raise SuiteError(f"Invalid suite {file}: each case must be a mapping")
    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        raise SuiteError(f"Invalid suite {file}: a case is missing 'name'")
    if name in seen:
        raise SuiteError(f'Invalid suite {file}: duplicate case name "{name}"')
    seen.add(name)

    where = f'case "{name}"'
    variables = raw.get("vars") or {}
    if not isinstance(variables, Mapping):
        raise SuiteError(f"Invalid suite {file}: {where}: 'vars' must be a mapping")
    for key, val in variables.items():
        if not isinstance(val, _SCALAR_TYPES):
            raise SuiteError(
                f"Invalid suite {file}: {where}: var '{key}' must be a string, number, or bool"
            )

    asserts_raw = raw.get("assert")
    if not isinstance(asserts_raw, Sequence) or isinstance(asserts_raw, str) or not asserts_raw:
        raise SuiteError(f"Invalid suite {file}: {where}: 'assert' must be a non-empty list")
    assertions = tuple(_parse_assertion(a, file, name) for a in asserts_raw)

    context = f"{where}: "
    samples = _validate_samples(raw.get("samples", default_samples), file, context)
    threshold = _validate_threshold(raw.get("threshold", default_threshold), file, context)

    return Case(
        name=name,
        vars=dict(variables),
        assertions=assertions,
        samples=samples,
        threshold=threshold,
    )


def load_suite(path: Path, cwd: Path | None = None) -> Suite:
    """Load and validate one suite file, returning a ready-to-run ``Suite``."""
    cwd = cwd or Path.cwd()
    file = _display_path(path, cwd)
    data = _read_yaml(path, file)

    name = _require_str(data.get("suite"), file, "suite")
    prompt = _require_str(data.get("prompt"), file, "prompt")

    description = data.get("description")
    if description is not None and not isinstance(description, str):
        raise SuiteError(f"Invalid suite {file}: 'description' must be a string")

    model = data.get("model")
    if model is not None and not isinstance(model, str):
        raise SuiteError(f"Invalid suite {file}: 'model' must be a string")

    system = data.get("system")
    if system is not None and not isinstance(system, str):
        raise SuiteError(f"Invalid suite {file}: 'system' must be a string")

    params = data.get("params") or {}
    if not isinstance(params, Mapping):
        raise SuiteError(f"Invalid suite {file}: 'params' must be a mapping")
    for reserved in RESERVED_PARAMS:
        if reserved in params:
            raise SuiteError(
                f"Invalid suite {file}: 'params' may not set '{reserved}'; "
                f"evalkit builds it (use the suite's {RESERVED_PARAMS[reserved]} instead)"
            )

    bool_format = data.get("bool_format", "python")
    if not isinstance(bool_format, str) or bool_format not in BOOL_FORMATS:
        raise SuiteError(f"Invalid suite {file}: 'bool_format' must be 'python' or 'json'")

    cases_raw = data.get("cases")
    if not isinstance(cases_raw, Sequence) or isinstance(cases_raw, str) or not cases_raw:
        raise SuiteError(f"Invalid suite {file}: 'cases' must be a non-empty list")

    # Suite-level defaults each case inherits unless it sets its own.
    default_samples = _validate_samples(data.get("samples", 1), file, "")
    default_threshold = _validate_threshold(data.get("threshold", 1.0), file, "")

    seen: set[str] = set()
    cases = tuple(_parse_case(c, file, seen, default_samples, default_threshold) for c in cases_raw)

    suite = Suite(
        name=name,
        file=file,
        description=description,
        model=model,
        params=dict(params),
        system_template=system,
        prompt_template=prompt,
        cases=cases,
        bool_format=bool_format,
    )

    # Render every case now so an undefined {{variable}} fails validation before any call.
    used = referenced_variables(prompt) | referenced_variables(system or "")
    for case in cases:
        render_case(suite, case)
        unused = sorted(str(var) for var in case.vars if var not in used)
        if unused:
            # Often a template edit that dropped a {{var}}; not an error, so only --verbose says so.
            logger.debug(
                "event=unused_vars suite=%s case=%s vars=%s", name, case.name, ",".join(unused)
            )
    return suite


def referenced_variables(template: str) -> set[str]:
    """Return the set of {{variable}} names referenced in a template."""
    return set(VARIABLE_RE.findall(template))


def render_template(
    template: str,
    variables: Mapping[str, Any],
    *,
    file: str,
    case_name: str,
    bool_format: str = "python",
) -> str:
    """Substitute {{name}} tokens from ``variables``; unknown names are a load-time error.

    Only ``{{name}}`` (optionally spaced) with an identifier-like name is a variable;
    anything else is left verbatim. Values render with ``str()``, except that a bool renders
    as ``true``/``false`` when ``bool_format`` is ``"json"``.
    """

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in variables:
            raise SuiteError(f"Suite {file}, case {case_name}: undefined variable {{{{{name}}}}}")
        value = variables[name]
        if bool_format == "json" and isinstance(value, bool):
            return "true" if value else "false"
        return str(value)

    return VARIABLE_RE.sub(replace, template)


def render_case(suite: Suite, case: Case) -> tuple[str | None, str]:
    """Render (system, prompt) for a case, raising on any undefined variable."""
    options = {"file": suite.file, "case_name": case.name, "bool_format": suite.bool_format}
    system = (
        render_template(suite.system_template, case.vars, **options)
        if suite.system_template is not None
        else None
    )
    prompt = render_template(suite.prompt_template, case.vars, **options)
    return system, prompt
