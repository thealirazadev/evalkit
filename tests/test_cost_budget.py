"""--fail-on-cost as a spend cap: the run stops starting cases once the budget is gone."""

from __future__ import annotations

import json
import threading
import xml.etree.ElementTree as ET
from dataclasses import replace

import pytest
from click.testing import CliRunner
from conftest import chat_response

from evalkit.baseline import build_snapshot, diff_against_baseline
from evalkit.cli import cli
from evalkit.config import Config
from evalkit.cost import unpriced_models
from evalkit.provider import build_client
from evalkit.provider import build_client as real_build_client
from evalkit.report_html import build_html
from evalkit.report_json import build_report
from evalkit.report_junit import build_junit
from evalkit.runner import SKIPPED_REASON, exit_code, run_suites
from evalkit.suite import load_suite

PRICING = {"example-model-1": {"input": 3.00, "output": 15.00}}
# 10 prompt + 5 completion tokens at the prices above.
CALL_COST = 10 / 1e6 * 3.00 + 5 / 1e6 * 15.00


def make_config(concurrency=1, pricing=None, judge_model="example-model-1"):
    return Config(
        base_url="https://api.example.com/v1",
        api_key="secret-key",
        default_model="example-model-1",
        cli_model=None,
        judge_model=judge_model,
        concurrency=concurrency,
        timeout_seconds=5,
        cache=True,
        suites_glob="evals/**/*.yaml",
        pricing=PRICING if pricing is None else pricing,
        no_color=True,
        config_path=None,
    )


def suite_yaml(n_cases: int, judge: bool = False) -> str:
    lines = [
        "suite: demo",
        "model: example-model-1",
        'prompt: "Reply about {{topic}}"',
        "cases:",
    ]
    for i in range(n_cases):
        lines += [
            f"  - name: c{i}",
            f"    vars: {{topic: t{i}}}",
            "    assert:",
            "      - type: contains",
            "        value: reply",
        ]
        if judge:
            lines += ["      - type: judge", "        rubric: Be polite."]
    return "\n".join(lines) + "\n"


def _suite(tmp_path, text):
    path = tmp_path / "s.yaml"
    path.write_text(text, encoding="utf-8")
    return load_suite(path, cwd=tmp_path)


def _client(transport_factory, handler=None):
    handler = handler or (lambda req, n: chat_response('{"reply": "ok"}'))
    rec = transport_factory(handler)
    return build_client("https://api.example.com/v1", "secret-key", 5.0, rec.transport), rec


def test_run_stops_starting_cases_once_budget_is_spent(tmp_path, transport_factory):
    client, rec = _client(transport_factory)
    suite = _suite(tmp_path, suite_yaml(5))
    # Two calls fit under the budget; the third pushes spend over it.
    budget = CALL_COST * 2.5
    result = run_suites([suite], make_config(), client, tmp_path / "cache", budget_usd=budget)

    statuses = [c.status for c in result.suites[0].cases]
    assert statuses == ["pass", "pass", "pass", "skipped", "skipped"]
    assert rec.call_count == 3  # nothing was sent for the skipped cases
    skipped = result.suites[0].cases[3]
    assert skipped.error == SKIPPED_REASON
    assert skipped.cost_usd is None and skipped.prompt_tokens is None

    totals = result.totals
    assert (totals.cases, totals.passed, totals.skipped) == (5, 3, 2)
    assert totals.cost_known  # skipped cases consumed nothing and do not make cost partial
    assert totals.cost_usd == pytest.approx(CALL_COST * 3)
    assert exit_code(result) == 1  # a cut-short run never reads as a clean pass


def test_judge_spend_counts_toward_the_budget(tmp_path, transport_factory):
    def handler(request, n):
        body = json.loads(request.content)
        if body["messages"][0]["role"] == "system":
            return chat_response('{"pass": true, "reason": "fine"}')
        return chat_response('{"reply": "ok"}')

    client, rec = _client(transport_factory, handler)
    suite = _suite(tmp_path, suite_yaml(3, judge=True))
    # One case costs a model call plus a judge call; 1.5 calls is over after the first.
    result = run_suites(
        [suite], make_config(), client, tmp_path / "cache", budget_usd=CALL_COST * 1.5
    )
    assert [c.status for c in result.suites[0].cases] == ["pass", "skipped", "skipped"]
    assert rec.call_count == 2


def test_cached_cases_do_not_use_up_the_budget(tmp_path, transport_factory):
    client, rec = _client(transport_factory)
    suite = _suite(tmp_path, suite_yaml(4))
    cache_root = tmp_path / "cache"
    run_suites([suite], make_config(), client, cache_root)
    calls = rec.call_count

    # Fully cached: no money is spent, so a tiny budget skips nothing. The modeled cost
    # still exceeds it, which the CLI turns into exit 1 exactly as before.
    result = run_suites([suite], make_config(), client, cache_root, budget_usd=CALL_COST / 2)
    assert rec.call_count == calls
    assert [c.status for c in result.suites[0].cases] == ["pass"] * 4
    assert result.totals.skipped == 0
    assert result.totals.cost_usd > CALL_COST / 2


def test_no_budget_runs_everything(tmp_path, transport_factory):
    client, rec = _client(transport_factory)
    suite = _suite(tmp_path, suite_yaml(4))
    result = run_suites([suite], make_config(), client, tmp_path / "cache")
    assert result.totals.skipped == 0
    assert rec.call_count == 4


def test_overshoot_is_bounded_by_cases_in_flight(tmp_path, transport_factory):
    # Four workers each hold one case at the provider until all four have arrived, so
    # all four are in flight when the first one finishes over budget. Every later case
    # must be skipped without a call.
    gate = threading.Barrier(4, timeout=5)

    def handler(request, n):
        if n <= 4:
            gate.wait()
        return chat_response('{"reply": "ok"}')

    client, rec = _client(transport_factory, handler)
    suite = _suite(tmp_path, suite_yaml(12))
    result = run_suites(
        [suite], make_config(concurrency=4), client, tmp_path / "cache", budget_usd=CALL_COST / 2
    )
    assert rec.call_count == 4
    assert result.totals.passed == 4 and result.totals.skipped == 8


def _budget_run(tmp_path, transport_factory):
    client, _ = _client(transport_factory)
    suite = _suite(tmp_path, suite_yaml(3))
    return run_suites(
        [suite], make_config(), client, tmp_path / "cache", budget_usd=CALL_COST * 1.5
    )


def test_reports_show_skipped_cases(tmp_path, transport_factory):
    result = _budget_run(tmp_path, transport_factory)
    config = make_config()

    report = build_report(result, config)
    assert report["totals"]["skipped"] == 1
    statuses = [c["status"] for c in report["suites"][0]["cases"]]
    assert statuses == ["pass", "pass", "skipped"]

    junit = build_junit(result)
    assert junit.get("skipped") == "1"
    case = junit.find("testsuite/testcase[@name='c2']")
    assert case is not None
    skipped = case.find("skipped")
    assert skipped is not None and skipped.get("message") == SKIPPED_REASON
    assert ET.tostring(junit, encoding="unicode")  # still serializes

    doc = build_html(result, config)
    assert '<td class="st skipped">SKIPPED</td>' in doc
    assert "skipped: 1" in doc
    assert '<span class="badge fail">FAIL</span>' in doc


def test_baseline_diff_lists_skipped_cases_apart(tmp_path, transport_factory):
    client, _ = _client(transport_factory)
    suite = _suite(tmp_path, suite_yaml(3))
    full = run_suites([suite], make_config(), client, tmp_path / "cache")
    baseline = build_snapshot(full, make_config())

    # A fresh cache so the cut-short run really spends money and stops.
    cut = run_suites([suite], make_config(), client, tmp_path / "fresh", budget_usd=CALL_COST * 1.5)
    diff = diff_against_baseline(baseline, cut, "baseline.json")
    assert diff["skipped"] == ["demo/c2"]
    assert diff["regressions"] == [] and diff["removed"] == []
    # The comparison covers only the cases that ran.
    assert diff["baseline_cost_usd"] == pytest.approx(round(CALL_COST * 2, 6))
    assert diff["cost_delta_usd"] == pytest.approx(0.0, abs=1e-9)


def test_unpriced_models_includes_judge_only_when_used(tmp_path):
    plain = _suite(tmp_path, suite_yaml(1))
    config = make_config(judge_model="judge-x")
    assert unpriced_models([plain], config) == []
    judged = replace(plain, cases=_suite(tmp_path, suite_yaml(1, judge=True)).cases)
    assert unpriced_models([judged], config) == ["judge-x"]


# CLI ----------------------------------------------------------------------------------

CONFIG_YAML = """
provider:
  base_url: https://api.example.com/v1
  model: example-model-1
run:
  concurrency: 1
pricing:
  example-model-1: {input: 3.0, output: 15.0}
"""


@pytest.fixture
def project(monkeypatch, tmp_path, transport_factory):
    monkeypatch.chdir(tmp_path)
    for var in ("EVALKIT_BASE_URL", "EVALKIT_MODEL", "EVALKIT_JUDGE_MODEL", "NO_COLOR"):
        monkeypatch.delenv(var, raising=False)
    (tmp_path / "evalkit.yaml").write_text(CONFIG_YAML, encoding="utf-8")
    (tmp_path / "evals").mkdir()
    rec = transport_factory(lambda req, n: chat_response('{"reply": "ok"}'))
    monkeypatch.setattr(
        "evalkit.cli.build_client",
        lambda base_url, api_key, timeout: real_build_client(
            base_url, api_key, timeout, rec.transport
        ),
    )

    def invoke(args, suite=None):
        text = suite if suite is not None else suite_yaml(4)
        (tmp_path / "evals" / "demo.yaml").write_text(text, encoding="utf-8")
        return CliRunner().invoke(cli, args, env={"EVALKIT_API_KEY": "secret-key"})

    invoke.rec = rec
    return invoke


def test_cli_budget_stops_the_run_and_exits_1(project):
    result = project(["run", "--fail-on-cost", str(CALL_COST * 1.5)])
    assert result.exit_code == 1
    assert project.rec.call_count == 2
    assert "stopped early, 2 case(s) not run" in result.output
    assert "skipped: 2" in result.output
    assert SKIPPED_REASON in result.output


def test_cli_unpriced_judge_refuses_before_any_call(project):
    result = project(
        ["run", "--fail-on-cost", "1", "--judge-model", "unpriced-judge"],
        suite=suite_yaml(2, judge=True),
    )
    assert result.exit_code == 2
    assert "Cannot enforce --fail-on-cost: no pricing for unpriced-judge" in result.output
    assert project.rec.call_count == 0


@pytest.mark.parametrize("budget", ["-1", "nan", "inf"])
def test_cli_rejects_a_budget_that_is_not_a_finite_amount(project, budget):
    result = project(["run", "--fail-on-cost", budget])
    assert result.exit_code == 2
    assert "Invalid --fail-on-cost" in result.output
    assert project.rec.call_count == 0
