"""Terminal report layout and monochrome (no escape codes) output."""

import io

from rich.console import Console

from evalkit.report_terminal import ProgressLine, print_liveness, render_report
from evalkit.runner import CaseResult, Failure, RunResult, RunTotals, SuiteResult


def _case(name, status, **over):
    base = dict(
        suite="demo",
        name=name,
        key=f"demo/{name}",
        model="example-model-1",
        status=status,
        samples=1,
        samples_passed=1 if status == "pass" else 0,
        threshold=1.0,
        latency_ms=1200,
        cached=False,
        prompt_tokens=100,
        completion_tokens=50,
        cost_usd=0.0021,
        judge_cost_usd=0.0,
        failures=[],
        error=None,
    )
    base.update(over)
    return CaseResult(**base)


def _run(cases, totals):
    return RunResult(
        suites=[SuiteResult(name="demo", file="evals/demo.yaml", cases=cases)],
        totals=totals,
        started_at="2026-07-18T10:00:00Z",
        duration_ms=6400,
    )


def _totals(**over):
    base = dict(
        cases=3,
        passed=1,
        failed=1,
        errors=1,
        cost_usd=0.0123,
        judge_cost_usd=0.0,
        cost_known=True,
        partial_reason=None,
        prompt_tokens=8412,
        completion_tokens=2306,
        cache_hits=1,
        mean_latency_ms=840.0,
    )
    base.update(over)
    return RunTotals(**base)


def _render(run, **kw):
    buf = io.StringIO()
    console = Console(file=buf, no_color=True, width=100)
    render_report(console, run, **kw)
    return buf.getvalue()


def test_layout_and_no_escape_codes():
    cases = [
        _case("good", "pass", cached=True, cost_usd=0.0008),
        _case(
            "bad",
            "fail",
            failures=[Failure("contains", 'contains: "refund" not found in response')],
        ),
        _case("broke", "error", error="provider: 503 after 3 attempts"),
    ]
    out = _render(_run(cases, _totals()))
    assert "\x1b" not in out  # no ANSI escape codes
    assert "pass  good" in out
    assert "FAIL  bad" in out
    assert "ERROR broke" in out
    assert "cached" in out
    assert 'contains: "refund" not found in response' in out
    assert "provider: 503 after 3 attempts" in out
    assert "summary" in out
    assert "cases: 3" in out
    assert "passed: 1" in out
    assert "cost: $0.0123" in out
    assert "tokens: 8,412 in / 2,306 out" in out
    assert "cache: 1/3 responses from cache" in out
    assert "wall time: 6.4s" in out


def test_partial_cost_warning_and_summary():
    cases = [_case("c", "pass", cost_usd=None)]
    totals = _totals(
        cases=1,
        passed=1,
        failed=0,
        errors=0,
        cost_known=False,
        partial_reason="no pricing for example-model-1",
    )
    out = _render(_run(cases, totals))
    assert "Warning: no pricing for example-model-1" in out
    assert "cost: $0.0123 (partial: no pricing for example-model-1)" in out
    assert "n/a" in out  # the case line shows n/a cost


def test_sample_ratio_shown_when_samples_gt_one():
    passing = _case("p", "pass", samples=3, samples_passed=3)
    failing = _case("f", "fail", samples=3, samples_passed=1, threshold=0.67)
    out = _render(_run([passing, failing], _totals()))
    assert "3/3" in out
    assert "1/3 < 0.67" in out


def test_quiet_hides_passing_cases_but_keeps_summary():
    cases = [_case("good", "pass"), _case("bad", "fail", failures=[Failure("contains", "x")])]
    out = _render(_run(cases, _totals()), quiet=True)
    assert "good" not in out
    assert "FAIL  bad" in out
    assert "summary" in out


def test_liveness_line_off_tty():
    buf = io.StringIO()
    console = Console(file=buf, no_color=True, width=100)  # a file is not a terminal
    print_liveness(console, 14)
    assert buf.getvalue().strip() == "running 14 cases..."


def test_liveness_suppressed_under_quiet():
    buf = io.StringIO()
    console = Console(file=buf, no_color=True, width=100)
    print_liveness(console, 14, quiet=True)
    assert buf.getvalue() == ""


def test_baseline_section_rendered():
    baseline = {
        "created_at": "2026-07-01T10:00:00Z",
        "totals": {"cost_usd": 0.0312, "mean_latency_ms": 840.0},
    }
    diff = {
        "path": ".evalkit/baseline.json",
        "regressions": ["demo/bad"],
        "fixed": [],
        "new": ["demo/added"],
        "removed": [],
        "cost_delta_usd": -0.0014,
        "mean_latency_delta_ms": 280.0,
    }
    out = _render(_run([_case("bad", "fail")], _totals()), baseline=baseline, diff=diff)
    assert "baseline  (.evalkit/baseline.json, created 2026-07-01)" in out
    assert "regressions: demo/bad" in out
    assert "fixed: none" in out
    assert "new: 1   removed: 0" in out
    assert "cost (model + judge):  $0.0312 -> $0.0298" in out
    assert "mean latency:  840ms -> 1120ms" in out


def test_baseline_section_shows_fixed_cases():
    baseline = {
        "created_at": "2026-07-01T10:00:00Z",
        "totals": {"cost_usd": 0.03, "mean_latency_ms": 800.0},
    }
    diff = {
        "path": ".evalkit/baseline.json",
        "regressions": [],
        "fixed": ["demo/was-broken"],
        "new": [],
        "removed": [],
        "cost_delta_usd": 0.0,
        "mean_latency_delta_ms": 0.0,
    }
    out = _render(_run([_case("was-broken", "pass")], _totals()), baseline=baseline, diff=diff)
    assert "fixed: demo/was-broken" in out


def test_progress_line_on_terminal():
    buf = io.StringIO()
    console = Console(file=buf, force_terminal=True, width=80)
    with ProgressLine(console, 2, enabled=True) as progress:
        progress.update(1, "demo/one")
    out = buf.getvalue()
    assert "running 1/2  demo/one" in out


def test_progress_line_inert_when_disabled():
    buf = io.StringIO()
    console = Console(file=buf, force_terminal=True, width=80)
    with ProgressLine(console, 2, enabled=False) as progress:
        progress.update(1, "demo/one")
    assert buf.getvalue() == ""


def test_baseline_section_clean_shows_none():
    baseline = {"created_at": "2026-07-01", "totals": {"cost_usd": 0.03, "mean_latency_ms": 800.0}}
    diff = {
        "path": "b.json",
        "regressions": [],
        "fixed": [],
        "new": [],
        "removed": [],
        "cost_delta_usd": 0.0,
        "mean_latency_delta_ms": 0.0,
    }
    out = _render(_run([_case("ok", "pass")], _totals()), baseline=baseline, diff=diff)
    assert "regressions: none" in out


def test_control_sequences_from_model_output_are_not_sent_to_the_terminal():
    # Judge reasons and provider error messages are model or server output. An escape
    # sequence in them could clear the screen, retitle the window, or forge a "pass" line in
    # the developer's terminal or CI log, so control characters are dropped before printing.
    hostile = "bad\x1b[2J\x1b]0;title\x07 \x9b31mred\rpass"
    cases = [
        _case("judged", "fail", failures=[Failure("judge", f"judge: {hostile}")]),
        _case("broken", "error", error=f"provider: 500: {hostile}"),
    ]
    out = _render(_run(cases, _totals(cases=2, passed=0, failed=1, errors=1)))
    for char in ("\x1b", "\x07", "\x9b", "\r"):
        assert char not in out
    assert "judge: bad[2J]0;title 31mredpass" in out
    assert "provider: 500: bad[2J]0;title 31mredpass" in out


def test_summary_cost_includes_judge_spend_like_the_baseline():
    # The baseline stores model plus judge spend, so the summary total must add them too.
    out = _render(_run([_case("c", "pass")], _totals(cost_usd=0.0024, judge_cost_usd=0.0002)))
    assert "cost: $0.0026 (model $0.0024 + judge $0.0002)" in out


def test_summary_cost_without_judge_spend_is_the_model_cost():
    out = _render(_run([_case("c", "pass")], _totals(cost_usd=0.0024)))
    assert "cost: $0.0024   tokens:" in out
    assert "judge" not in out


def test_partial_cost_still_shows_the_judge_split():
    totals = _totals(
        cost_usd=0.0010,
        judge_cost_usd=0.0005,
        cost_known=False,
        partial_reason="no pricing for example-model-1",
    )
    out = _render(_run([_case("c", "pass", cost_usd=None)], totals))
    assert (
        "cost: $0.0015 (model $0.0010 + judge $0.0005) (partial: no pricing for example-model-1)"
        in out
    )
