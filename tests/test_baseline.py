"""Baseline snapshot build/write/load and the regression diff."""

import json

import pytest

from evalkit.baseline import (
    BASELINE_VERSION,
    build_snapshot,
    diff_against_baseline,
    load_baseline,
    write_baseline,
)
from evalkit.config import Config
from evalkit.errors import BaselineError
from evalkit.runner import CaseResult, RunResult, RunTotals, SuiteResult


def _config():
    return Config(
        base_url="u",
        api_key="k",
        default_model="example-model-1",
        cli_model=None,
        judge_model="example-model-1",
        concurrency=4,
        timeout_seconds=5,
        cache=True,
        suites_glob="x",
        pricing={},
        no_color=True,
        config_path=None,
    )


def _case(name, status, cost=0.001, latency=800, samples=1, samples_passed=1):
    return CaseResult(
        suite="demo",
        name=name,
        key=f"demo/{name}",
        model="example-model-1",
        status=status,
        samples=samples,
        samples_passed=samples_passed,
        threshold=1.0,
        latency_ms=latency,
        cached=False,
        prompt_tokens=100,
        completion_tokens=50,
        cost_usd=cost,
        judge_cost_usd=0.0,
    )


def _run(cases, cost=0.002, mean_latency=800.0):
    totals = RunTotals(
        cases=len(cases),
        passed=sum(c.status == "pass" for c in cases),
        failed=sum(c.status == "fail" for c in cases),
        errors=sum(c.status == "error" for c in cases),
        cost_usd=cost,
        judge_cost_usd=0.0,
        cost_known=True,
        partial_reason=None,
        prompt_tokens=0,
        completion_tokens=0,
        cache_hits=0,
        mean_latency_ms=mean_latency,
    )
    return RunResult(
        suites=[SuiteResult(name="demo", file="evals/demo.yaml", cases=cases)],
        totals=totals,
        started_at="2026-07-18T10:00:00Z",
        duration_ms=1000,
    )


def test_snapshot_shape_and_no_response_text():
    run = _run([_case("a", "pass"), _case("b", "pass")])
    snap = build_snapshot(run, _config())
    assert snap["version"] == BASELINE_VERSION
    assert set(snap["cases"]) == {"demo/a", "demo/b"}
    entry = snap["cases"]["demo/a"]
    assert entry["status"] == "pass"
    assert "cost_usd" in entry and "latency_ms" in entry
    # No response text is stored anywhere.
    assert "response" not in json.dumps(snap)
    assert snap["totals"]["cases"] == 2


def test_write_and_load_round_trip(tmp_path):
    run = _run([_case("a", "pass")])
    path = tmp_path / ".evalkit" / "baseline.json"
    write_baseline(run, _config(), str(path))
    loaded = load_baseline(str(path))
    assert loaded["cases"]["demo/a"]["status"] == "pass"


def test_load_missing_returns_none(tmp_path):
    assert load_baseline(str(tmp_path / "nope.json")) is None


def test_corrupt_baseline_raises(tmp_path):
    path = tmp_path / "b.json"
    path.write_text("{ not json", encoding="utf-8")
    with pytest.raises(BaselineError) as exc:
        load_baseline(str(path))
    assert exc.value.exit_code == 2
    assert "run 'evalkit baseline' to recreate" in exc.value.message


def test_version_mismatch_raises(tmp_path):
    path = tmp_path / "b.json"
    path.write_text('{"version": 99, "cases": {}}', encoding="utf-8")
    with pytest.raises(BaselineError):
        load_baseline(str(path))


def test_diff_categories_and_deltas(tmp_path):
    baseline_run = _run(
        [_case("keep", "pass"), _case("gone", "pass")], cost=0.0300, mean_latency=800.0
    )
    baseline = build_snapshot(baseline_run, _config())

    current = _run(
        [_case("keep", "fail"), _case("added", "pass")], cost=0.0280, mean_latency=1000.0
    )
    diff = diff_against_baseline(baseline, current, ".evalkit/baseline.json")
    assert diff["regressions"] == ["demo/keep"]
    assert diff["new"] == ["demo/added"]
    assert diff["removed"] == ["demo/gone"]
    assert diff["fixed"] == []
    assert diff["cost_delta_usd"] == round(0.0280 - 0.0300, 6)
    assert diff["mean_latency_delta_ms"] == 200.0


def test_filtered_diff_only_compares_cases_in_scope():
    baseline = build_snapshot(
        _run(
            [
                _case("refund-a", "pass", cost=0.010, latency=1000),
                _case("refund-b", "pass", cost=0.020, latency=3000),
                _case("shipping", "pass", cost=0.500, latency=9000),
            ],
            cost=0.530,
            mean_latency=4333.3,
        ),
        _config(),
    )
    current = _run(
        [_case("refund-a", "fail"), _case("refund-b", "pass")], cost=0.033, mean_latency=2500.0
    )
    diff = diff_against_baseline(baseline, current, "b.json", pattern="refund")

    assert diff["filter"] == "refund"
    assert diff["regressions"] == ["demo/refund-a"]
    # The case the filter excluded did not disappear; it simply was not run.
    assert diff["removed"] == []
    assert diff["new"] == []
    # Deltas compare against the two in-scope baseline cases, not the whole stored run.
    assert diff["baseline_cost_usd"] == 0.030
    assert diff["baseline_mean_latency_ms"] == 2000.0
    assert diff["cost_delta_usd"] == round(0.033 - 0.030, 6)
    assert diff["mean_latency_delta_ms"] == 500.0


def test_filtered_diff_still_reports_in_scope_removals_and_additions():
    baseline = build_snapshot(
        _run([_case("refund-old", "pass"), _case("shipping", "pass")]), _config()
    )
    current = _run([_case("refund-new", "pass")])
    diff = diff_against_baseline(baseline, current, "b.json", pattern="refund")
    assert diff["removed"] == ["demo/refund-old"]
    assert diff["new"] == ["demo/refund-new"]


def test_filtered_diff_tolerates_unknown_case_cost():
    baseline = build_snapshot(
        _run([_case("a", "pass", cost=None), _case("b", "pass", cost=0.004)]), _config()
    )
    current = _run([_case("a", "pass"), _case("b", "pass")], cost=0.002)
    diff = diff_against_baseline(baseline, current, "b.json", pattern="demo/")
    assert diff["baseline_cost_usd"] == 0.004


def test_unfiltered_diff_uses_stored_totals():
    baseline = build_snapshot(_run([_case("a", "pass")], cost=0.25, mean_latency=700.0), _config())
    diff = diff_against_baseline(baseline, _run([_case("a", "pass")]), "b.json")
    assert diff["filter"] is None
    assert diff["baseline_cost_usd"] == 0.25
    assert diff["baseline_mean_latency_ms"] == 700.0


@pytest.mark.parametrize(
    "body",
    [
        {"cases": ["demo/ok"]},
        {"cases": {"demo/ok": "pass"}},
        {"cases": {"demo/ok": {"status": 1}}},
        {"cases": {"demo/ok": {"status": "pass", "cost_usd": "cheap"}}},
        {"cases": {"demo/ok": {"status": "pass", "latency_ms": True}}},
        {"cases": {}, "totals": []},
        {"cases": {}, "totals": {"cost_usd": "0.1"}},
    ],
)
def test_baseline_with_a_malformed_body_raises(tmp_path, body):
    # A hand-edited or merge-damaged baseline used to crash the diff with "Unexpected error"
    # (exit 1, read by CI as failing cases), or with a non-mapping "cases" report every case
    # as new and hide every regression.
    path = tmp_path / "b.json"
    path.write_text(json.dumps({"version": BASELINE_VERSION, **body}), encoding="utf-8")
    with pytest.raises(BaselineError) as exc:
        load_baseline(str(path))
    assert exc.value.exit_code == 2


def test_baseline_written_by_evalkit_still_loads(tmp_path):
    path = tmp_path / "b.json"
    run = _run([_case("ok", "pass"), _case("bad", "fail", cost=None)], cost=0.01)
    write_baseline(run, _config(), str(path))
    assert load_baseline(str(path))["cases"]["demo/bad"]["cost_usd"] is None
