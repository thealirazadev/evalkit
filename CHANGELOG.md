# Changelog

All notable changes to this project are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

evalkit has not yet been tagged or published; everything below is the initial, in-development
feature set on `main`.

### Added

- Suite setting `bool_format: json` renders bool vars as `true`/`false` in templates. The default
  (`python`) keeps `True`/`False`, so existing prompts and cache entries are unchanged.
- `--verbose` logs each judge call with its model, cache state, and cost (`event=judge`).
- CI on Linux, macOS, and Windows with Python 3.12 and 3.13; coverage gate at 90 percent.
- The full manual checklist was run against a real provider (a small model under test, a larger
  one as judge).

### Changed

- The run summary's `cost` is now the total of model and judge spend, the same total the baseline
  stores and compares, followed by the split (`cost: $0.0026 (model $0.0024 + judge $0.0002)`).
  It used to show model spend alone next to the judge figure, so it did not match the baseline
  section, which now reads `cost (model + judge)`. The HTML report follows the same format; the
  JSON report is unchanged (`cost_usd` and `judge_cost_usd` stay separate).
- The judge prompt is split into a system message (grading instructions and rubric) and a user
  message holding only the response, fenced by a tag derived from the response's SHA-256. Judge
  cache entries written before this change miss once and are refetched.

- Provider retries: waits are capped at 30 seconds, `Retry-After` also accepts an HTTP-date,
  backoff without `Retry-After` is jittered, and 408 is retried like 429. A case's provider error
  now includes the provider's own error message (for example `404: The model 'x' does not
  exist.`) rather than only the status code.

### Fixed

- A provider response holding half of a surrogate pair (a JSON `\ud83d` escape with its partner
  cut off) has it replaced with U+FFFD. It used to crash the run when the response was cached
  or reported, since such text cannot be written as UTF-8.
- A negative token count from the provider is treated as unknown usage instead of pricing the
  call below zero and making its cache entry unreadable.
- A response nested thousands of levels deep (a model stuck repeating `[`) fails its `json_valid`
  or `json_schema` assertion. It used to raise `RecursionError` and end the whole run; a provider
  body or judge reply nested that deep is now a malformed response or an unparseable verdict.
- `threshold: 1.0` requires every sample to pass. With 201 or more samples, one failure used to
  round up to a 1.00 pass ratio and meet it.
- `evalkit run` reads the baseline before the first provider call, so a corrupt baseline exits
  2 without spending anything (it used to fail only after the whole run).
- A run filtered with `-k` no longer reports every baseline case outside the filter as removed,
  and its cost and latency deltas compare against the matching baseline cases rather than the
  whole stored run. The JSON diff gains `filter`, `baseline_cost_usd`, and
  `baseline_mean_latency_ms`.
- A `Retry-After` of minutes or hours no longer stalls a worker for that long, and concurrent
  workers no longer retry a shared 429 in lockstep.
- Errored cases keep the tokens and model cost of every sample that got a response, plus all
  judge spend (including an attempt made before a judge provider failure), so totals and
  `--fail-on-cost` no longer under-count runs that hit an error. An unpriced model or judge on an
  errored case now marks the run's cost partial.
- A 2xx response other than 200 is treated as success instead of a client error.
- Judge prompt injection: a response under test can no longer pose as rubric text or plant a
  verdict that steers the judge. Replies that contain several disagreeing verdicts, or a
  non-string `reason`, are treated as unparseable rather than resolved to the first object.
- Judge cost counts every attempt, including an unparseable verdict that triggered the JSON-only
  retry, and a cached replay reports the same judge cost as the fresh run.
- `--verbose` no longer prints `error detail: None` for errors that carry no detail.
- `run.cache: false` in `evalkit.yaml` now stops cache writes as well as reads, so responses no
  longer land in `.evalkit/cache/` in plaintext when the config says the cache is off.
  `--no-cache` keeps its meaning: skip reads for one run, still write.
- Two writes of the same cache entry at once (two cases with the same request, or two runs
  sharing a cache) can no longer leave a half-written entry: each write stages its bytes in its
  own temp file. `evalkit cache clear` also removes temp files left by an interrupted write.
- Error messages print user input literally: a bad regex such as `[a-z]+(` is quoted as written
  instead of losing `[a-z]` to terminal styling, and a `[/x]` in a case name no longer crashes the
  error handler.
- A provider that sends tool-call arguments as a JSON object instead of a JSON string no longer
  ends the run with "Unexpected error"; the object is used as the arguments.
- `tool_args` no longer treats booleans as numbers: an expected `true` used to match a call that
  sent `1`, and `false` matched `0`.
- The terminal report drops control characters from judge reasons and provider error messages,
  so an escape sequence in model output can no longer clear the screen or rewrite lines in a
  terminal or CI log.
- A suite whose `params` set `model` or `messages` is rejected at load. Those keys used to
  replace the request's own fields, so the provider answered a different model or prompt than the
  one reported, cached, and priced.
- A baseline file that is valid JSON but malformed (a case entry that is not an object, a
  non-numeric cost, a `cases` list) is reported as unreadable (exit 2). It used to end the run
  with "Unexpected error" (exit 1), or, for a `cases` list, report every case as new and hide
  every regression.
- `--verbose` now prints the note for case vars that no template uses (`event=unused_vars`), as
  the suite spec already described. A template edit that dropped a `{{var}}` used to go
  unnoticed while the case kept passing without that input.
- `contains`, `not_contains`, and `equals` refuse an unquoted `true`/`false`/`yes`/`no` or an empty
  `value` at load. YAML read these as a boolean or null, so the assertion looked for `True` or
  `None`; quote the value instead.

### Initial feature set

- `evalkit run` command: discovers YAML suites (explicit paths or the config glob), renders each
  case's `{{variable}}` template, calls the LLM provider API, evaluates assertions, and reports
  pass/fail with per-case latency and cost.
- Deterministic assertions: `contains`, `not_contains`, `equals`, `regex`, `json_valid`,
  `json_schema`, and `max_length`, each with a specific one-line failure message.
- `judge` assertion: a separately configured judge model returns a pass/fail verdict with a reason;
  its cost is tracked separately, and an unparseable verdict (after one JSON-only retry) is an error,
  not a failure.
- Tool-call assertions for testing agents: `tool_called`, `tool_not_called`, and `tool_args`
  (recursive subset match on arguments). Tool calls are parsed from OpenAI-style responses and
  stored in the cache alongside the response text.
- Opt-in `extract_fenced` on `json_valid` / `json_schema` to pull JSON out of a Markdown code fence
  before validating; the strict default is unchanged.
- N-sample execution with a pass `threshold`, and suite-level `samples` / `threshold` defaults that
  a case may override.
- On-disk response cache under `.evalkit/cache/`, keyed by a hash of the request identity (base URL,
  model, rendered system/prompt, params, and sample index) so unchanged suites re-run with no
  provider calls. Corrupt entries self-heal as a miss.
- `evalkit cache clear` with an optional `--older-than` age filter (`s`, `m`, `h`, `d`, `w`).
- `evalkit baseline`: stores a known-good snapshot (statuses, sample ratios, cost, latency - no
  response text) and refuses to store a failing run; `--allow-failures` records a failing baseline so
  a later fix shows up as `fixed`. `evalkit run` diffs against the baseline when present.
- Cost accounting from a per-model price table, with `--fail-on-cost` to exit `1` over budget and
  exit `2` when the budget cannot be honestly enforced.
- Reports: a rich terminal summary, `--json` (machine-readable), `--junit` (JUnit XML for CI
  test-report UIs, sanitized of characters XML 1.0 forbids), and `--html` (a single self-contained
  HTML summary with inline CSS and no external requests, escaped the same way and deterministic for
  a given run).
- CLI ergonomics: `-k` case filter, `--concurrency`, `--model` / `--judge-model` overrides,
  `--no-cache`, `--no-color` (and `NO_COLOR`), `--quiet` / `--verbose`, and a TTY progress line.
- Configuration resolved once with the precedence defaults < `evalkit.yaml` < environment < flags;
  the API key comes only from the environment and is never logged or persisted.
- Exit-code contract for CI: `0` all passed, `1` failures or over-budget, `2` config/suite/provider
  errors, `130` on Ctrl-C, with `2` beating `1` beating `0`.

[Unreleased]: https://github.com/thealirazadev/evalkit/commits/main
