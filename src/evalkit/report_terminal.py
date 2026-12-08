"""Rich terminal output: per-suite case lines, failure details, and the summary block.

All output goes through a single ``Console``. Color is semantic and never the only
signal: statuses are words (``pass``/``FAIL``/``ERROR``), warnings are prefixed
``Warning:``. The summary always prints, even under ``--quiet``.
"""

from __future__ import annotations

import re
from types import TracebackType
from typing import Any

from rich.console import Console
from rich.live import Live
from rich.text import Text

from evalkit.runner import CaseResult, RunResult, RunTotals

_STATUS = {
    "pass": ("pass", "green"),
    "fail": ("FAIL", "red"),
    "error": ("ERROR", "red"),
    "skipped": ("skip", "yellow"),
}


# C0 and C1 control characters except tab and newline. ESC (0x1b) and CSI (0x9b) start
# terminal escape sequences; rich strips only a few controls (BEL, BS, VT, FF, CR) itself.
_CONTROL_CHARS = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def _plain(text: str) -> str:
    """Drop control characters from text that came from a model or a provider.

    Judge reasons and provider error messages are printed to a terminal or CI log; an escape
    sequence in them could clear the screen, retitle the window, or redraw a line to read
    "pass". The HTML and JUnit reports already drop these characters for the same reason.
    """
    return _CONTROL_CHARS.sub("", text)


def _fmt_latency(ms: int) -> str:
    return f"{ms / 1000:.1f}s"


def _fmt_cost(cost: float | None) -> str:
    return f"${cost:.4f}" if cost is not None else "n/a"


def format_total_cost(totals: RunTotals) -> str:
    """The run's spend as the summary prints it: model plus judge, split out when a judge ran.

    The baseline stores and compares the same model-plus-judge total, so the two read alike.
    """
    total = totals.cost_usd + totals.judge_cost_usd
    text = f"cost: ${total:.4f}"
    if totals.judge_cost_usd > 0:
        text += f" (model ${totals.cost_usd:.4f} + judge ${totals.judge_cost_usd:.4f})"
    return text


def _ratio(case: CaseResult) -> str:
    if case.samples <= 1:
        return ""
    marker = "" if case.status == "pass" else f" < {case.threshold:g}"
    return f"{case.samples_passed}/{case.samples}{marker}"


def _case_line(case: CaseResult, name_width: int, ratio_width: int) -> Text:
    label, style = _STATUS[case.status]
    line = Text("  ")
    line.append(f"{label:<5}", style=style)
    line.append(" ")
    line.append(f"{case.name:<{name_width}}")
    if case.status in ("error", "skipped"):
        line.append("  ")
        line.append(_plain(case.error or case.status), style=style)
        return line
    if ratio_width:
        line.append("  ")
        line.append(f"{_ratio(case):<{ratio_width}}")
    line.append(f"  {_fmt_latency(case.latency_ms):>6}")
    line.append(f"  {_fmt_cost(case.cost_usd):>10}")
    if case.cached:
        line.append("   cached", style="dim")
    return line


def _print_suite(console: Console, name: str, file: str, cases: list[CaseResult]) -> None:
    console.print(Text(f"{name}  ({file})", style="bold"), soft_wrap=True)
    name_width = max((len(c.name) for c in cases), default=0)
    ratio_width = max((len(_ratio(c)) for c in cases), default=0)
    for case in cases:
        # soft_wrap keeps long reasons/messages on one line for CI log grepping.
        console.print(_case_line(case, name_width, ratio_width), soft_wrap=True)
        for failure in case.failures:
            suffix = f" (sample {failure.sample})" if case.samples > 1 else ""
            message = _plain(failure.message)
            console.print(Text(f"        {message}{suffix}", style="dim"), soft_wrap=True)
    console.print()


class ProgressLine:
    """A single transient progress line shown on a TTY, cleared before results print.

    Off a TTY or when disabled it is inert. ``update`` is called from the main thread as
    each case completes, so no locking is needed.
    """

    def __init__(self, console: Console, total: int, *, enabled: bool) -> None:
        self.console = console
        self.total = total
        self.enabled = enabled
        self._live: Live | None = None

    def __enter__(self) -> ProgressLine:
        if self.enabled:
            self._live = Live(console=self.console, transient=True, auto_refresh=False)
            self._live.__enter__()
        return self

    def update(self, done: int, key: str) -> None:
        if self._live is not None:
            self._live.update(Text(f"running {done}/{self.total}  {key}"), refresh=True)

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self._live is not None:
            self._live.__exit__(exc_type, exc, tb)


def print_liveness(console: Console, total_cases: int, *, quiet: bool = False) -> None:
    """Off a TTY, print one plain liveness line so CI logs show the run started.

    On a TTY the transient ``ProgressLine`` display replaces this; under ``--quiet``
    nothing prints.
    """
    if quiet or console.is_terminal:
        return
    console.print(f"running {total_cases} cases...")


def _pct(old: float, new: float) -> str:
    if not old:
        return "(n/a)"
    return f"({(new - old) / old * 100:+.1f}%)"


def _print_rate_details(console: Console, diff: dict[str, Any], keys: list[str]) -> None:
    """Under a list of flipped cases, show each sampled case's pass counts and p-value."""
    rates = {e["case"]: e for e in diff.get("pass_rates", [])}
    low = set(diff.get("low_confidence", []))
    for key in keys:
        entry = rates.get(key)
        if entry is None:
            continue
        line = Text(
            f"    {key}  {entry['baseline_passed']}/{entry['baseline_samples']} -> "
            f"{entry['passed']}/{entry['samples']}  p={entry['p_value']:.2g}",
            style="dim",
        )
        if key in low:
            line.append("  low confidence: within sampling noise, add samples to confirm")
        console.print(line, soft_wrap=True)


def _print_baseline_section(
    console: Console, baseline: dict[str, Any], diff: dict[str, Any]
) -> None:
    created = str(baseline.get("created_at", ""))[:10]
    scope = f", -k {diff['filter']}" if diff.get("filter") else ""
    console.print(Text(f"baseline  ({diff['path']}, created {created}{scope})", style="bold"))

    regressions = diff["regressions"]
    line = Text("  regressions: ")
    if regressions:
        line.append(", ".join(regressions), style="red")
    else:
        line.append("none", style="green")
    console.print(line)
    _print_rate_details(console, diff, regressions)
    degraded = diff.get("degraded", [])
    if degraded:
        degraded_line = Text("  degraded: ")
        degraded_line.append(", ".join(degraded), style="yellow")
        degraded_line.append("  (still passing, but the pass rate fell significantly)")
        console.print(degraded_line, soft_wrap=True)
        _print_rate_details(console, diff, degraded)

    fixed = diff["fixed"]
    fixed_line = Text("  fixed: ")
    if fixed:
        fixed_line.append(", ".join(fixed), style="green")
    else:
        fixed_line.append("none", style="dim")
    console.print(fixed_line)
    _print_rate_details(console, diff, fixed)

    not_run = f"   not run: {len(diff['skipped'])}" if diff.get("skipped") else ""
    console.print(f"  new: {len(diff['new'])}   removed: {len(diff['removed'])}{not_run}")

    # The diff names its comparison basis (scoped to -k when filtered); fall back to the
    # stored totals for a diff built without it.
    base_totals = baseline.get("totals", {})
    old_cost = diff.get("baseline_cost_usd", base_totals.get("cost_usd", 0.0))
    new_cost = old_cost + diff["cost_delta_usd"]
    cost_change = f"${old_cost:.4f} -> ${new_cost:.4f}  {_pct(old_cost, new_cost)}"
    console.print(f"  cost (model + judge):  {cost_change}")

    old_lat = diff.get("baseline_mean_latency_ms", base_totals.get("mean_latency_ms", 0.0))
    new_lat = old_lat + diff["mean_latency_delta_ms"]
    console.print(f"  mean latency:  {old_lat:.0f}ms -> {new_lat:.0f}ms  {_pct(old_lat, new_lat)}")
    console.print()


def render_report(
    console: Console,
    run: RunResult,
    *,
    baseline: dict[str, Any] | None = None,
    diff: dict[str, Any] | None = None,
    quiet: bool = False,
) -> None:
    """Render the full run report: per-suite lines, baseline section, and the summary block."""
    for suite in run.suites:
        cases = suite.cases if not quiet else [c for c in suite.cases if c.status != "pass"]
        if not cases:
            continue
        _print_suite(console, suite.name, suite.file, cases)

    if baseline is not None and diff is not None:
        _print_baseline_section(console, baseline, diff)

    totals = run.totals
    if not totals.cost_known and totals.partial_reason:
        console.print(Text(f"Warning: {totals.partial_reason}", style="yellow"))

    console.print("summary")
    counts = Text("  cases: ")
    counts.append(str(totals.cases))
    counts.append("   passed: ")
    counts.append(str(totals.passed), style="green" if totals.passed else None)
    counts.append("   failed: ")
    counts.append(str(totals.failed), style="red" if totals.failed else None)
    counts.append("   errors: ")
    counts.append(str(totals.errors), style="red" if totals.errors else None)
    if totals.skipped:
        counts.append("   skipped: ")
        counts.append(str(totals.skipped), style="yellow")
    console.print(counts)

    cost_part = format_total_cost(totals)
    if not totals.cost_known and totals.partial_reason:
        cost_part += f" (partial: {totals.partial_reason})"
    tokens = f"tokens: {totals.prompt_tokens:,} in / {totals.completion_tokens:,} out"
    console.print(f"  {cost_part}   {tokens}")
    console.print(f"  cache: {totals.cache_hits}/{totals.cases} responses from cache")
    console.print(f"  wall time: {run.duration_ms / 1000:.1f}s")
