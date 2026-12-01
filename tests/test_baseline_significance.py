"""Baseline diff: pass-rate shifts of sampled cases weighed against their sample sizes."""

from __future__ import annotations

import io
import math
from fractions import Fraction
from itertools import product

import pytest
from rich.console import Console

from evalkit.baseline import SIGNIFICANCE_LEVEL, diff_against_baseline, pass_rate_p_value
from evalkit.report_terminal import render_report
from evalkit.runner import CaseResult, RunResult, RunTotals, SuiteResult


def _case(name, status, samples, passed, threshold=1.0):
    return CaseResult(
        suite="demo",
        name=name,
        key=f"demo/{name}",
        model="m",
        status=status,
        samples=samples,
        samples_passed=passed,
        threshold=threshold,
        latency_ms=100,
        cached=False,
        prompt_tokens=1,
        completion_tokens=1,
        cost_usd=0.0,
        judge_cost_usd=0.0,
    )


def _run(cases):
    totals = RunTotals(
        cases=len(cases),
        passed=sum(c.status == "pass" for c in cases),
        failed=sum(c.status == "fail" for c in cases),
        errors=sum(c.status == "error" for c in cases),
        cost_usd=0.0,
        judge_cost_usd=0.0,
        cost_known=True,
        partial_reason=None,
        prompt_tokens=0,
        completion_tokens=0,
        cache_hits=0,
        mean_latency_ms=100.0,
    )
    return RunResult([SuiteResult("demo", "d.yaml", cases)], totals, "2026-12-01T00:00:00Z", 1)


def _baseline(entries):
    cases = {
        f"demo/{name}": {
            "status": status,
            "samples": samples,
            "samples_passed": passed,
            "cost_usd": 0.0,
            "latency_ms": 100,
        }
        for name, status, samples, passed in entries
    }
    return {"version": 1, "created_at": "2026-11-30T00:00:00Z", "cases": cases, "totals": {}}


def _brute_force_lower_tail(base_passed, base_samples, passed, samples):
    """P(current passes <= passed) by enumerating every way to deal out the passes."""
    total, successes = base_samples + samples, base_passed + passed
    outcomes = [
        Fraction(math.comb(samples, x) * math.comb(base_samples, successes - x))
        for x in range(0, samples + 1)
        if 0 <= successes - x <= base_samples
    ]
    hits = [
        Fraction(math.comb(samples, x) * math.comb(base_samples, successes - x))
        for x in range(0, passed + 1)
        if 0 <= successes - x <= base_samples
    ]
    assert sum(outcomes) == math.comb(total, successes)
    return float(sum(hits) / sum(outcomes))


def test_p_value_matches_known_values():
    # 3/3 -> 1/3: a 1 in 5 chance under an unchanged prompt.
    assert pass_rate_p_value(3, 3, 1, 3) == pytest.approx(0.2)
    # A rise is tested on the upper tail and is symmetric here.
    assert pass_rate_p_value(1, 3, 3, 3) == pytest.approx(0.2)
    assert pass_rate_p_value(10, 10, 0, 10) == pytest.approx(1 / math.comb(20, 10))
    assert pass_rate_p_value(2, 4, 1, 2) == 1.0  # same rate
    assert pass_rate_p_value(1, 1, 0, 1) == pytest.approx(0.5)


@pytest.mark.parametrize("base_samples,samples", [(3, 3), (5, 2), (4, 7), (1, 6)])
def test_p_value_matches_brute_force(base_samples, samples):
    for base_passed, passed in product(range(base_samples + 1), range(samples + 1)):
        p = pass_rate_p_value(base_passed, base_samples, passed, samples)
        if passed * base_samples < base_passed * samples:
            expected = _brute_force_lower_tail(base_passed, base_samples, passed, samples)
            assert p == pytest.approx(expected)
        assert 0.0 < p <= 1.0


def test_small_sample_regression_is_low_confidence():
    baseline = _baseline([("flaky", "pass", 3, 3)])
    run = _run([_case("flaky", "fail", 3, 1)])
    diff = diff_against_baseline(baseline, run, "b.json")
    assert diff["regressions"] == ["demo/flaky"]
    assert diff["low_confidence"] == ["demo/flaky"]
    assert diff["pass_rates"] == [
        {
            "case": "demo/flaky",
            "baseline_passed": 3,
            "baseline_samples": 3,
            "passed": 1,
            "samples": 3,
            "p_value": 0.2,
            "significant": False,
        }
    ]


def test_large_sample_regression_is_significant():
    baseline = _baseline([("real", "pass", 20, 20)])
    run = _run([_case("real", "fail", 20, 8)])
    diff = diff_against_baseline(baseline, run, "b.json")
    assert diff["regressions"] == ["demo/real"]
    assert diff["low_confidence"] == []
    assert diff["pass_rates"][0]["p_value"] < SIGNIFICANCE_LEVEL
    assert diff["pass_rates"][0]["significant"] is True


def test_significant_drop_behind_a_passing_status_is_degraded():
    # 20/20 -> 15/20 still clears a 0.75 threshold, so the status-only diff is silent.
    baseline = _baseline([("drift", "pass", 20, 20), ("wobble", "pass", 10, 10)])
    run = _run(
        [
            _case("drift", "pass", 20, 15, threshold=0.75),
            _case("wobble", "pass", 10, 9, threshold=0.75),
        ]
    )
    diff = diff_against_baseline(baseline, run, "b.json")
    assert diff["regressions"] == []
    assert diff["degraded"] == ["demo/drift"]  # 10/10 -> 9/10 is noise, not degradation
    assert [e["case"] for e in diff["pass_rates"]] == ["demo/drift", "demo/wobble"]


def test_low_confidence_fix_is_flagged_too():
    baseline = _baseline([("fixed", "fail", 3, 1)])
    run = _run([_case("fixed", "pass", 3, 3)])
    diff = diff_against_baseline(baseline, run, "b.json")
    assert diff["fixed"] == ["demo/fixed"]
    assert diff["low_confidence"] == ["demo/fixed"]


def test_single_sample_and_errored_cases_are_not_scored():
    baseline = _baseline(
        [
            ("single", "pass", 1, 1),
            ("broken", "pass", 3, 3),
            ("was-error", "error", 3, 0),
            ("bad-entry", "pass", "3", 3),
        ]
    )
    run = _run(
        [
            _case("single", "fail", 1, 0),
            _case("broken", "error", 3, 0),
            _case("was-error", "pass", 3, 3),
            _case("bad-entry", "fail", 3, 0),
        ]
    )
    diff = diff_against_baseline(baseline, run, "b.json")
    assert diff["pass_rates"] == []
    assert diff["low_confidence"] == [] and diff["degraded"] == []


def test_filtered_diff_scores_only_cases_in_scope():
    baseline = _baseline([("refund", "pass", 3, 3), ("other", "pass", 3, 3)])
    run = _run([_case("refund", "fail", 3, 1)])
    diff = diff_against_baseline(baseline, run, "b.json", pattern="refund")
    assert [e["case"] for e in diff["pass_rates"]] == ["demo/refund"]


def test_terminal_shows_counts_p_value_and_degraded_cases():
    baseline = _baseline([("flaky", "pass", 3, 3), ("drift", "pass", 20, 20)])
    run = _run(
        [
            _case("flaky", "fail", 3, 1),
            _case("drift", "pass", 20, 15, threshold=0.75),
        ]
    )
    diff = diff_against_baseline(baseline, run, "b.json")
    out = io.StringIO()
    console = Console(file=out, no_color=True, width=200)
    render_report(console, run, baseline=baseline, diff=diff)
    text = out.getvalue()
    assert "demo/flaky  3/3 -> 1/3  p=0.2  low confidence" in text
    assert "degraded: demo/drift" in text
    assert "demo/drift  20/20 -> 15/20  p=0.024" in text
