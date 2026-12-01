"""Baseline snapshot write/load and diff against the current run.

The baseline stores only statuses, sample ratios, cost, and latency (no response text),
so it is safe to commit. ``evalkit run`` loads it when present and reports which cases
flipped plus cost and latency deltas; the diff never changes the exit code by itself.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from evalkit import __version__
from evalkit.config import Config
from evalkit.errors import BaselineError, ReportError
from evalkit.runner import RunResult

BASELINE_VERSION = 1


def _case_cost(cost_usd: float | None, judge_cost_usd: float) -> float | None:
    return None if cost_usd is None else round(cost_usd + judge_cost_usd, 6)


def build_snapshot(run: RunResult, config: Config) -> dict[str, Any]:
    """Build the baseline snapshot dict for a run (no response text is stored)."""
    cases = {
        case.key: {
            "status": case.status,
            "samples": case.samples,
            "samples_passed": case.samples_passed,
            "cost_usd": _case_cost(case.cost_usd, case.judge_cost_usd),
            "latency_ms": case.latency_ms,
        }
        for suite in run.suites
        for case in suite.cases
    }
    totals = run.totals
    return {
        "version": BASELINE_VERSION,
        "created_at": run.started_at,
        "evalkit_version": __version__,
        "model": config.model_for(None),
        "cases": cases,
        "totals": {
            "cases": totals.cases,
            "cost_usd": round(totals.cost_usd + totals.judge_cost_usd, 6),
            "mean_latency_ms": round(totals.mean_latency_ms, 1),
        },
    }


def write_baseline(run: RunResult, config: Config, path: str) -> None:
    """Write the baseline snapshot to ``path``; an I/O failure is a ReportError (exit 2)."""
    snapshot = build_snapshot(run, config)
    target = Path(path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(snapshot, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        raise ReportError(f"Cannot write baseline {path}: {exc.strerror or exc}") from exc


def load_baseline(path: str) -> dict[str, Any] | None:
    """Load the baseline snapshot, or None if the file does not exist.

    A corrupt or version-mismatched file raises ``BaselineError`` (exit 2) rather than
    silently misreading it.
    """
    target = Path(path)
    if not target.exists():
        return None
    unreadable = f"Baseline {path} is unreadable; run 'evalkit baseline' to recreate."
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BaselineError(unreadable) from exc
    if not isinstance(data, dict) or data.get("version") != BASELINE_VERSION:
        raise BaselineError(unreadable)
    return data


def _scoped_totals(base_cases: dict[str, Any], keys: list[str]) -> tuple[float, float]:
    """Cost and mean latency of just ``keys`` in the baseline, mirroring the run totals.

    Cost sums the per-case cost (model plus judge); a case stored with unknown cost adds
    nothing. Mean latency averages the non-errored cases, as the run totals do.
    """
    entries = [base_cases[key] for key in keys if isinstance(base_cases.get(key), dict)]
    cost = sum(float(e.get("cost_usd") or 0.0) for e in entries)
    latencies = [float(e.get("latency_ms") or 0) for e in entries if e.get("status") != "error"]
    mean_latency = sum(latencies) / len(latencies) if latencies else 0.0
    return round(cost, 6), round(mean_latency, 1)


def diff_against_baseline(
    baseline: dict[str, Any], run: RunResult, path: str, pattern: str | None = None
) -> dict[str, Any]:
    """Compare a run to the baseline: flipped cases and cost/latency deltas.

    ``pattern`` is the run's ``-k`` filter. A filtered run only ran the cases whose key
    contains it, so only those baseline cases are in scope: the rest are not reported as
    removed, and the cost/latency comparison uses the in-scope baseline cases rather than
    the stored totals for the whole suite set.

    Cases the run skipped (cut off by the cost budget) have no outcome, so they are listed
    under ``skipped`` instead of counting as regressions or removals, and they are left out
    of the cost/latency comparison in the same way as cases outside a ``-k`` filter.
    """
    all_base_cases = baseline.get("cases", {})
    if not isinstance(all_base_cases, dict):
        all_base_cases = {}
    if pattern:
        base_cases = {k: v for k, v in all_base_cases.items() if pattern in k}
    else:
        base_cases = all_base_cases
    ran = [case for suite in run.suites for case in suite.cases]
    skipped = {case.key for case in ran if case.status == "skipped"}
    current = {case.key: case for case in ran if case.key not in skipped}

    regressions, fixed, new = [], [], []
    for key, case in current.items():
        base = base_cases.get(key)
        if base is None:
            new.append(key)
        elif base.get("status") == "pass" and case.status != "pass":
            regressions.append(key)
        elif base.get("status") != "pass" and case.status == "pass":
            fixed.append(key)
    removed = [key for key in base_cases if key not in current and key not in skipped]

    if pattern or skipped:
        in_scope = [key for key in base_cases if key not in skipped]
        base_cost, base_latency = _scoped_totals(base_cases, in_scope)
    else:
        base_totals = baseline.get("totals", {})
        base_cost = base_totals.get("cost_usd", 0.0)
        base_latency = base_totals.get("mean_latency_ms", 0.0)
    current_cost = run.totals.cost_usd + run.totals.judge_cost_usd
    current_latency = run.totals.mean_latency_ms
    return {
        "path": path,
        "filter": pattern or None,
        "regressions": sorted(regressions),
        "fixed": sorted(fixed),
        "new": sorted(new),
        "removed": sorted(removed),
        "skipped": sorted(skipped),
        "baseline_cost_usd": base_cost,
        "baseline_mean_latency_ms": base_latency,
        "cost_delta_usd": round(current_cost - base_cost, 6),
        "mean_latency_delta_ms": round(current_latency - base_latency, 1),
    }
