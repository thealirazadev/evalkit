"""Per-case execution, result assembly, and run aggregation.

Cases run concurrently through a bounded ``ThreadPoolExecutor`` (sized by ``concurrency``),
and their results are reassembled in suite-file order. Within a case, its ``samples``
(default 1) run in sequence: each renders the prompt, obtains a response (cache or provider),
and evaluates its assertions (deterministic plus judge). The case passes when
``passed / samples >= threshold``; cost sums over samples and latency is the mean of fresh
(non-cached) samples.

With a cost budget, each worker adds a case's fresh spend to a shared tally as the case
finishes, and checks the tally before starting the next one. Once that spend exceeds the
budget, cases that have not started yet are reported as ``skipped`` without any provider
call; cases already in flight finish and are billed, so the overshoot is bounded by the
other cases in flight (at most ``concurrency - 1``). A case served wholly from the cache
spent nothing and does not count toward the stop, though its modeled cost still counts in
the run totals that the budget verdict is judged on.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from evalkit.assertions import evaluate_assertion
from evalkit.cache import CacheEntry, cache_key, read_cache, write_cache
from evalkit.config import DEFAULT_MAX_TOKENS, DEFAULT_TEMPERATURE, Config
from evalkit.cost import case_cost, has_pricing
from evalkit.judge import (
    JUDGE_PARAMS,
    JudgeError,
    build_judge_messages,
    judge_model_for,
    parse_verdict,
)
from evalkit.provider import ProviderCallError, complete_chat
from evalkit.suite import Assertion, Case, Suite, case_key, render_case

logger = logging.getLogger("evalkit")


@dataclass
class Failure:
    """One failed assertion within a case, tagged with its 1-based sample index."""

    assertion: str
    message: str
    sample: int = 1


@dataclass
class CaseResult:
    """The outcome of running one case: status, accounting, and any failures."""

    suite: str
    name: str
    key: str
    model: str
    status: str  # "pass" | "fail" | "error" | "skipped"
    samples: int
    samples_passed: int
    threshold: float
    latency_ms: int
    cached: bool
    prompt_tokens: int | None
    completion_tokens: int | None
    cost_usd: float | None
    judge_cost_usd: float
    judge_model: str | None = None
    judge_cost_known: bool = True
    failures: list[Failure] = field(default_factory=list)
    error: str | None = None
    response_excerpt: str = ""
    # False only for an errored case none of whose samples got a model response; such a
    # case consumed nothing and is left out of the cost-completeness check.
    responded: bool = True


@dataclass
class SuiteResult:
    name: str
    file: str
    cases: list[CaseResult]


@dataclass
class RunTotals:
    cases: int
    passed: int
    failed: int
    errors: int
    cost_usd: float
    judge_cost_usd: float
    cost_known: bool
    partial_reason: str | None
    prompt_tokens: int
    completion_tokens: int
    cache_hits: int
    mean_latency_ms: float
    # Cases never started because the run's fresh spend went over its cost budget.
    skipped: int = 0


@dataclass
class RunResult:
    suites: list[SuiteResult]
    totals: RunTotals
    started_at: str
    duration_ms: int


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _merged_params(suite_params: dict) -> dict:
    params = {"temperature": DEFAULT_TEMPERATURE, "max_tokens": DEFAULT_MAX_TOKENS}
    params.update(suite_params)
    return params


def _build_messages(system: str | None, prompt: str) -> list[dict[str, str]]:
    messages: list[dict[str, str]] = []
    if system is not None:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    return messages


SKIPPED_REASON = "not run: cost budget exceeded"


def _skipped_case(suite: Suite, case: Case, config: Config) -> CaseResult:
    """A case never started because the run's fresh spend passed the budget."""
    return CaseResult(
        suite=suite.name,
        name=case.name,
        key=f"{suite.name}/{case.name}",
        model=config.model_for(suite.model) or "",
        status="skipped",
        samples=case.samples,
        samples_passed=0,
        threshold=case.threshold,
        latency_ms=0,
        cached=False,
        prompt_tokens=None,
        completion_tokens=None,
        cost_usd=None,
        judge_cost_usd=0.0,
        error=SKIPPED_REASON,
        responded=False,
    )


def _fresh_spend(case: CaseResult) -> float:
    """Money a finished case actually spent at the provider (model plus judge).

    A case answered wholly from the cache spent nothing. A partly cached case is charged
    its full modeled cost, erring toward stopping early. Unknown model cost counts as zero.
    """
    if case.cached:
        return 0.0
    return (case.cost_usd or 0.0) + case.judge_cost_usd


class _Budget:
    """A run-wide spend tally shared by the workers; a None limit never stops the run."""

    def __init__(self, limit_usd: float | None) -> None:
        self.limit_usd = limit_usd
        self.spent_usd = 0.0
        self._lock = threading.Lock()

    def exceeded(self) -> bool:
        with self._lock:
            return self.limit_usd is not None and self.spent_usd > self.limit_usd

    def charge(self, amount_usd: float) -> None:
        with self._lock:
            before = self.spent_usd
            self.spent_usd += amount_usd
            limit = self.limit_usd
            if limit is not None and before <= limit < self.spent_usd:
                logger.debug(
                    "event=budget spent_usd=%.6f budget_usd=%.6f action=stop",
                    self.spent_usd,
                    limit,
                )


def _run_within_budget(
    suite: Suite,
    case: Case,
    config: Config,
    client: httpx.Client,
    cache_root: Path,
    budget: _Budget,
) -> CaseResult:
    """Run a case unless the budget is already spent, then charge what it cost.

    The check happens in the worker, right before the case would make its first call,
    so no case starts once an earlier one has pushed spend over the budget.
    """
    if budget.exceeded():
        return _skipped_case(suite, case, config)
    result = run_case(suite, case, config, client, cache_root)
    budget.charge(_fresh_spend(result))
    return result


def _error_case(
    suite: Suite, case: Case, model: str, reason: str, samples: list[_Sample]
) -> CaseResult:
    """An errored case that still reports what its samples consumed.

    Samples run to completion even when one of them errors, so every sample that obtained
    a model response was billed. Its tokens and model cost are kept (cost is None when any
    of them cannot be priced), together with all judge spend, so totals and
    ``--fail-on-cost`` see the real spend instead of silently dropping it.
    """
    responded = [s for s in samples if s.responded]
    sample_costs = [s.cost_usd for s in responded]
    cost_usd = sum(c for c in sample_costs if c is not None) if responded else None
    if any(c is None for c in sample_costs):
        cost_usd = None
    fresh = [s.latency_ms for s in responded if not s.cached]
    return CaseResult(
        suite=suite.name,
        name=case.name,
        key=case_key(suite.name, case.name),
        model=model,
        status="error",
        samples=case.samples,
        samples_passed=0,
        threshold=case.threshold,
        latency_ms=int(_mean(fresh)),
        cached=False,
        prompt_tokens=_sum_tokens(s.prompt_tokens for s in responded),
        completion_tokens=_sum_tokens(s.completion_tokens for s in responded),
        cost_usd=cost_usd,
        judge_cost_usd=sum(s.judge_cost for s in samples),
        judge_model=next((s.judge_model for s in samples if s.judge_model), None),
        judge_cost_known=all(s.judge_cost_known for s in samples),
        error=reason,
        responded=bool(responded),
    )


def _judge_call(
    assertion: Assertion,
    response_text: str,
    judge_model: str,
    config: Config,
    client: httpx.Client,
    cache_root: Path,
    sample: int,
) -> tuple[object, float | None, bool]:
    """Return (Verdict, cost, cached). Retry once with a JSON-only nudge; then raise JudgeError.

    A provider failure on either attempt also raises ``JudgeError``, carrying the cost of
    any attempt that already completed so that spend is not dropped.

    The judge call is cached with the same mechanism as the case call. The key embeds the
    base (non-retry) judge messages - the system message carries the rubric and the user
    message the response - so the key changes whenever either does. Cost covers every
    attempt, a discarded unparseable one included, and the cache entry stores the summed
    usage so a cached replay reports the same modeled cost as the fresh run.
    """
    base_system, base_user = (
        m["content"] for m in build_judge_messages(assertion.rubric or "", response_text)
    )
    key = cache_key(config.base_url, judge_model, base_system, base_user, JUDGE_PARAMS, sample)

    entry = read_cache(cache_root, key) if config.cache else None
    if entry is not None:
        verdict = parse_verdict(entry.response_text)
        if verdict is not None:
            cost = case_cost(
                config.pricing, judge_model, entry.prompt_tokens, entry.completion_tokens
            )
            logger.debug("event=judge model=%s cache=hit cost_usd=%s", judge_model, cost)
            return verdict, cost, True

    prompt_tokens: int | None = 0
    completion_tokens: int | None = 0
    for attempt in range(2):
        messages = build_judge_messages(assertion.rubric or "", response_text, retry=attempt == 1)
        try:
            resp = complete_chat(client, judge_model, messages, JUDGE_PARAMS)
        except ProviderCallError as exc:
            spent = case_cost(config.pricing, judge_model, prompt_tokens, completion_tokens)
            raise JudgeError(spent, exc.reason) from exc
        prompt_tokens = _add_tokens(prompt_tokens, resp.prompt_tokens)
        completion_tokens = _add_tokens(completion_tokens, resp.completion_tokens)
        cost = case_cost(config.pricing, judge_model, prompt_tokens, completion_tokens)
        verdict = parse_verdict(resp.text)
        logger.debug(
            "event=judge model=%s cache=miss attempt=%d latency_ms=%d valid=%s cost_usd=%s",
            judge_model,
            attempt + 1,
            resp.latency_ms,
            verdict is not None,
            cost,
        )
        if verdict is not None:
            if config.cache_write:
                write_cache(
                    cache_root,
                    key,
                    CacheEntry(
                        resp.text,
                        prompt_tokens,
                        completion_tokens,
                        resp.latency_ms,
                        _now_iso(),
                        judge_model,
                    ),
                )
            return verdict, cost, False
    raise JudgeError(cost)


def _add_tokens(total: int | None, count: int | None) -> int | None:
    """Sum token counts across attempts; unknown on any attempt makes the total unknown."""
    if total is None or count is None:
        return None
    return total + count


@dataclass
class _Eval:
    """Outcome of evaluating one case's assertions (deterministic plus judge)."""

    failures: list[Failure]
    judge_cost: float
    judge_cost_known: bool
    judge_model: str | None
    judge_cached: bool
    error: str | None


def _evaluate(
    case: Case,
    text: str,
    config: Config,
    client: httpx.Client,
    cache_root: Path,
    sample: int,
    tool_calls: list[dict[str, Any]] | None = None,
) -> _Eval:
    """Evaluate all assertions for one sample. A non-None ``error`` means the case is an error."""
    failures: list[Failure] = []
    judge_cost = 0.0
    judge_cost_known = True
    judge_model: str | None = None
    judge_cached = True
    label = sample + 1
    for assertion in case.assertions:
        if assertion.type == "judge":
            judge_model = judge_model_for(config)
            try:
                verdict, cost, cached = _judge_call(
                    assertion, text, judge_model, config, client, cache_root, sample
                )
            except JudgeError as exc:
                if exc.cost is None:
                    judge_cost_known = False
                else:
                    judge_cost += exc.cost
                return _Eval(
                    failures,
                    judge_cost,
                    judge_cost_known,
                    judge_model,
                    False,
                    f"judge: {exc.reason}",
                )
            judge_cached = judge_cached and cached
            if cost is None:
                judge_cost_known = False
            else:
                judge_cost += cost
            if not verdict.passed:
                failures.append(Failure("judge", f"judge: {verdict.reason}", sample=label))
        else:
            passed, message = evaluate_assertion(assertion, text, tool_calls or [])
            if not passed:
                failures.append(Failure(assertion.type, message, sample=label))
    return _Eval(failures, judge_cost, judge_cost_known, judge_model, judge_cached, None)


@dataclass
class _Sample:
    """The outcome of one sample of a case.

    ``responded`` is True when a model response was obtained (fresh or cached), i.e. when
    the sample has real token usage and spend even if it later errored in the judge.
    """

    passed: bool
    failures: list[Failure]
    cached: bool
    latency_ms: int
    prompt_tokens: int | None
    completion_tokens: int | None
    cost_usd: float | None
    judge_cost: float
    judge_cost_known: bool
    judge_model: str | None
    error: str | None
    text: str = ""
    responded: bool = True


def _mean(values: list[int]) -> float:
    return sum(values) / len(values) if values else 0.0


def _meets_threshold(passed: int, samples: int, threshold: float) -> bool:
    """True when the passing fraction meets the threshold.

    The fraction is rounded to two decimals so a threshold written to two decimals is met
    by its intended ratio (2/3 = 0.6667 rounds to 0.67, meeting ``threshold: 0.67``). The
    threshold itself is compared unrounded: rounding it too would let a stricter bar like
    0.674 be met by 0.6667 (both round to 0.67), a false pass. A threshold of 1.0 means
    every sample, so it is never met by a ratio that only rounds up to 1 (250/251).
    """
    if threshold >= 1:
        return passed == samples
    return round(passed / samples, 2) >= threshold


def _sum_tokens(values: object) -> int | None:
    counts = [v for v in values if v is not None]
    return sum(counts) if counts else None


def _run_sample(
    suite: Suite,
    case: Case,
    config: Config,
    client: httpx.Client,
    cache_root: Path,
    model: str,
    system: str | None,
    prompt: str,
    params: dict,
    sample: int,
) -> _Sample:
    """Run one sample: obtain the response (cache or provider) and evaluate its assertions."""
    key = cache_key(config.base_url, model, system, prompt, params, sample)
    entry = read_cache(cache_root, key) if config.cache else None
    if entry is not None:
        text = entry.response_text
        tool_calls = entry.tool_calls
        prompt_tokens, completion_tokens, latency_ms = (
            entry.prompt_tokens,
            entry.completion_tokens,
            entry.latency_ms,
        )
        cached = True
    else:
        try:
            resp = complete_chat(client, model, _build_messages(system, prompt), params)
        except ProviderCallError as exc:
            return _Sample(
                False,
                [],
                False,
                0,
                None,
                None,
                None,
                0.0,
                True,
                None,
                f"provider: {exc.reason}",
                responded=False,
            )
        tool_calls = list(resp.tool_calls)
        text, prompt_tokens, completion_tokens, latency_ms = (
            resp.text,
            resp.prompt_tokens,
            resp.completion_tokens,
            resp.latency_ms,
        )
        cached = False
        if config.cache_write:
            write_cache(
                cache_root,
                key,
                CacheEntry(
                    text,
                    prompt_tokens,
                    completion_tokens,
                    latency_ms,
                    _now_iso(),
                    model,
                    tool_calls=tool_calls,
                ),
            )

    ev = _evaluate(case, text, config, client, cache_root, sample, tool_calls)
    cost = case_cost(config.pricing, model, prompt_tokens, completion_tokens)
    logger.debug(
        "event=sample suite=%s case=%s sample=%d cache=%s latency_ms=%d "
        "prompt_tokens=%s completion_tokens=%s cost_usd=%s",
        suite.name,
        case.name,
        sample + 1,
        "hit" if cached else "miss",
        latency_ms,
        prompt_tokens,
        completion_tokens,
        cost,
    )
    return _Sample(
        passed=ev.error is None and not ev.failures,
        failures=ev.failures,
        cached=cached and ev.judge_cached,
        latency_ms=latency_ms,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        cost_usd=cost,
        judge_cost=ev.judge_cost,
        judge_cost_known=ev.judge_cost_known,
        judge_model=ev.judge_model,
        error=ev.error,
        text=text,
    )


def run_case(
    suite: Suite, case: Case, config: Config, client: httpx.Client, cache_root: Path
) -> CaseResult:
    """Execute a case over its ``samples`` and combine them against the pass threshold."""
    model = config.model_for(suite.model) or ""
    system, prompt = render_case(suite, case)
    params = _merged_params(suite.params)

    samples = [
        _run_sample(suite, case, config, client, cache_root, model, system, prompt, params, s)
        for s in range(case.samples)
    ]

    error = next((s.error for s in samples if s.error is not None), None)
    if error is not None:
        return _error_case(suite, case, model, error, samples)
    judge_cost = sum(s.judge_cost for s in samples)

    passed = sum(s.passed for s in samples)
    status = "pass" if _meets_threshold(passed, case.samples, case.threshold) else "fail"
    failures = [] if status == "pass" else [f for s in samples for f in s.failures]

    fresh_latencies = [s.latency_ms for s in samples if not s.cached]
    all_latencies = [s.latency_ms for s in samples]
    latency_ms = int(_mean(fresh_latencies if fresh_latencies else all_latencies))

    sample_costs = [s.cost_usd for s in samples]
    cost_usd = sum(sample_costs) if all(c is not None for c in sample_costs) else None

    return CaseResult(
        suite=suite.name,
        name=case.name,
        key=case_key(suite.name, case.name),
        model=model,
        status=status,
        samples=case.samples,
        samples_passed=passed,
        threshold=case.threshold,
        latency_ms=latency_ms,
        cached=all(s.cached for s in samples),
        prompt_tokens=_sum_tokens(s.prompt_tokens for s in samples),
        completion_tokens=_sum_tokens(s.completion_tokens for s in samples),
        cost_usd=cost_usd,
        judge_cost_usd=judge_cost,
        judge_model=next((s.judge_model for s in samples if s.judge_model), None),
        judge_cost_known=all(s.judge_cost_known for s in samples),
        failures=failures,
        response_excerpt=samples[0].text[:300] if samples else "",
    )


def _aggregate(suite_results: list[SuiteResult], config: Config) -> RunTotals:
    cases = [c for sr in suite_results for c in sr.cases]
    # Every case that consumed tokens, errored ones included, counts toward cost
    # completeness: an errored case's spend is real and is part of the totals.
    billed = [c for c in cases if c.responded]

    missing_pricing = sorted(
        {c.model for c in billed if not has_pricing(config.pricing, c.model)}
        | {
            c.judge_model
            for c in billed
            if c.judge_model and not has_pricing(config.pricing, c.judge_model)
        }
    )
    missing_usage = any(
        c.cost_usd is None and has_pricing(config.pricing, c.model) for c in billed
    ) or any(
        not c.judge_cost_known and c.judge_model and has_pricing(config.pricing, c.judge_model)
        for c in billed
    )
    cost_known = not missing_pricing and not missing_usage
    partial_reason = None
    if missing_pricing:
        partial_reason = f"no pricing for {missing_pricing[0]}"
    elif missing_usage:
        partial_reason = "missing token usage"

    latencies = [c.latency_ms for c in cases if c.status not in ("error", "skipped")]
    return RunTotals(
        cases=len(cases),
        passed=sum(c.status == "pass" for c in cases),
        failed=sum(c.status == "fail" for c in cases),
        errors=sum(c.status == "error" for c in cases),
        cost_usd=sum(c.cost_usd or 0.0 for c in cases),
        judge_cost_usd=sum(c.judge_cost_usd for c in cases),
        cost_known=cost_known,
        partial_reason=partial_reason,
        prompt_tokens=sum(c.prompt_tokens or 0 for c in cases),
        completion_tokens=sum(c.completion_tokens or 0 for c in cases),
        cache_hits=sum(c.cached for c in cases),
        mean_latency_ms=(sum(latencies) / len(latencies)) if latencies else 0.0,
        skipped=sum(c.status == "skipped" for c in cases),
    )


def exit_code(run: RunResult) -> int:
    """Map run outcomes to an exit code. Precedence: 2 (errors) beats 1 (failures) beats 0.

    Skipped cases count as 1: they were cut off by the cost budget, so the run did not
    show that they pass.
    """
    if run.totals.errors:
        return 2
    if run.totals.failed or run.totals.skipped:
        return 1
    return 0


def run_suites(
    suites: list[Suite],
    config: Config,
    client: httpx.Client,
    cache_root: Path,
    progress: Callable[[int, str], None] | None = None,
    budget_usd: float | None = None,
) -> RunResult:
    """Run all cases through a bounded worker pool; results render in suite-file order.

    With ``budget_usd`` set, the run stops dispatching once the spend of finished cases
    exceeds it: cases not yet started are reported as ``skipped`` and make no calls.
    """
    start = time.perf_counter()
    started_at = _now_iso()

    tasks = [
        (si, ci, suite, case)
        for si, suite in enumerate(suites)
        for ci, case in enumerate(suite.cases)
    ]
    results: dict[tuple[int, int], CaseResult] = {}
    executor = ThreadPoolExecutor(max_workers=max(1, config.concurrency))
    try:
        budget = _Budget(budget_usd)
        futures: dict[Future[CaseResult], tuple[int, int]] = {
            executor.submit(_run_within_budget, suite, case, config, client, cache_root, budget): (
                si,
                ci,
            )
            for si, ci, suite, case in tasks
        }
        done = 0
        for future in as_completed(futures):
            result = future.result()
            results[futures[future]] = result
            done += 1
            if progress is not None:
                progress(done, result.key)
    finally:
        # cancel_futures drops not-yet-started tasks so Ctrl-C returns promptly.
        executor.shutdown(wait=False, cancel_futures=True)

    suite_results = [
        SuiteResult(
            name=suite.name,
            file=suite.file,
            cases=[results[(si, ci)] for ci in range(len(suite.cases))],
        )
        for si, suite in enumerate(suites)
    ]
    totals = _aggregate(suite_results, config)
    duration_ms = int((time.perf_counter() - start) * 1000)
    return RunResult(suite_results, totals, started_at, duration_ms)
