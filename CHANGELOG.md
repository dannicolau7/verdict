# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- **`verdict migrate`** — the model-migration report. One suite, built or loaded
  once, runs against **two** models (`--from-model` / `--to-model`), every case
  `--trials` times, judged by the same judge, and ends in one of three
  conclusions: safe to move, move with named caveats, do not move. Supports
  Claude → open model, open → open, and your own adapter whose constructor takes
  `model` (`--target file.py:Class`); both sides go through `TargetAdapter`, so
  caching, concurrency and timeouts apply.
  Every case is classified as unchanged pass, unchanged fail, regression,
  improvement or **flaky** — a case that passed 2 of 3 trials on both models is
  flaky, not a regression. The headline pass rate counts cases, not trials (one
  outcome per case, the majority of its trials), with a Wilson 95% interval per
  model, Fisher's exact or a seeded bootstrap for the difference, and
  `min_detectable_drop` to say when "no significant difference" means "too few
  cases to tell". The verdict rule and the reasoning behind each threshold are in
  `docs/model_migration.md`; `--max-pass-rate-drop`, `--significance` and
  `--block-on-severity` change them.
  Writes a client-facing `verdict-migrate.md` — verdict and one-line reason, pass
  rates with intervals, what got worse with the prompt and both models' answers,
  what got better, the flaky cases named as flaky, the cost comparison, and last
  what the test could not cover — plus `verdict-migrate.json` (a new
  `MigrationReport` model; existing reports are untouched). Exits 2 on "do not
  move". Cost is reported but deliberately not part of the verdict: an unpriced
  model gives "the cost difference is not known", never an implied saving.
  `python examples/model_migration_demo.py` runs the whole thing against two
  stubbed endpoints with no network and no API key.

- **Open models.** Verdict now works with any OpenAI-compatible endpoint — vLLM,
  Ollama, llama.cpp, or a hosted provider — as the system under test *and* as the
  judge. `MODEL_BACKEND=openai` with `OPENAI_BASE_URL` (and `OPENAI_API_KEY` where
  the endpoint needs one) switches every agent over; setting only `OPENAI_BASE_URL`
  does the same, and an explicit `MODEL_BACKEND` always wins. New
  `verdict/llm_client.py` speaks the small slice of the Anthropic SDK the agents
  use, so nothing else changed: `--target openai_compat` evaluates an open model,
  bounded retries cover 429/5xx, and a leading `<think>` block (Qwen3, DeepSeek-R1,
  GLM) is stripped so the judge's JSON is read from the answer, not the reasoning.
  Open models have no pricing entry, so such a run reports its cost as unknown
  (`total_cost_usd: null`, `unpriced_models: [...]`) rather than as `$0.00`.
  `--target anthropic_llm` now resolves as a built-in name too, as its docs said.

- **`verdict skills`** — regression tests for `SKILL.md` skills. Per skill, a YAML golden
  suite of trigger cases (right skill picked, or none) and judged output cases runs
  `--runs` times and is compared with a stored baseline: Wilson CI per skill, Fisher's
  exact against the baseline, `--max-drop`, newly failing vs newly flaky cases, and a
  fingerprint of model, judge, version and SKILL.md hashes. Exits 2 on regression;
  writes `verdict-skills.md` (PR comment) and `verdict-skills.json`.
  A case that always passed and now fails most runs gates on its own, a skill that was in
  the baseline and has no results now fails the gate, and a judgment that never comes
  back counts as a failed run.

### Changed

- **`AnthropicLLMAdapter` reports its token split.** It already reported a total;
  it now also sets `token_usage` (input/output) and `model_used`, which is what
  lets a report price a Claude run. A total alone cannot be priced.
- **`ANTHROPIC_API_KEY` is optional.** It is required only where Anthropic is
  actually called, and the error then names the variable. A missing key no longer
  crashes commands that never call a model (`verdict flakiness`, `compliance`,
  `review`, …).
- **An unpriced model no longer fakes a total.** `cost_breakdown` carries
  `cost_known` per side and `total_cost_usd` is `null` unless *both* the harness
  and the target could be priced. Previously a run with an unpriced harness model
  reported the target-only cost as the total.

## [0.8.1] — 2026-10-30

### Fixed

- **`verdict diff` no longer passes when runs fail.** A new `run_errors` gate check
  (`gate.max_error_rate`, default 5%) fails the gate when too many runs on either side
  errored or could not be judged. Before, a run where every call failed (for example
  an exhausted API key) reported 0% → 0% and "Gate passed". Judge errors are now
  counted per side and shown in the PR comment, whose headline says the run is
  incomplete instead of claiming a result.
- **Works with current Claude models.** Responses are read by block type, not
  `content[0]`: current models think by default, so the first block can be a thinking
  block and every judgment came back as a judge error. No sampling parameters
  (`temperature`) are sent, since current models reject them with a 400. `max_tokens`
  raised to 16000 so thinking doesn't truncate answers.
- Default models move to the current generation of the same tier: Sonnet 4.6 →
  `claude-sonnet-5-5` (generator, judge, reporter), Haiku 4.5 → `claude-haiku-5-5`
  (executor).
- Pricing table: current models added (Fable 5/5.1, Opus 5.5/5/4.8/4.7, Sonnet 5.5/5,
  Haiku 5.5); Opus 4.6 and Haiku 4.5 prices corrected.

## [0.8.0] — 2026-10-26

### Added

- **`verdict import`** — draft eval cases from production traces: Verdict
  `AgentTrace` JSON, generic JSONL, OpenTelemetry OTLP/JSON (GenAI and OpenInference
  attributes) or LangSmith run exports (auto-detected; stdlib only). Drafts go to a
  JSONL file as `pending`, with a proposed expected behavior (Claude, or a TODO with
  `--no-llm`), an `expected_trajectory` from observed tools when they passed the
  trajectory checks, and the observed output and findings for the reviewer. Trace text
  is escaped and treated as data by the drafter. Re-imports don't duplicate drafts.
- **`verdict review`** — approve, edit, reject or skip drafts interactively (or
  `--apply` hand-approved ones); approved drafts are appended to the suite.

## [0.7.0] — 2026-10-26

### Added

- **Trajectory evals.** `verdict trajectory --traces-dir …` checks recorded
  `AgentTrace`s deterministically (no LLM): expected tool sequence (`exact` /
  `in_order` / `unordered`), forbidden tools, argument matchers (`$contains`, `$regex`,
  `$any`), step and tool-call limits, and required output text, plus always-on checks
  for crashes, empty output, unknown tools, swallowed tool errors, empty tool results
  and repeated calls. Reports tool recall/precision; exits 2 below `--min-pass-rate`.
- **Trajectories in `verdict diff`.** Adapters can return their steps
  (`make_result(..., steps=...)`) and suite cases can carry `expected_trajectory`.
  A trajectory failure fails the run without a judge call; steps and tool calls per
  run are compared, with an optional `gate.steps_increase_max`.
- `AgentTrace.expected_trajectory` and `ExecutionResult.steps` (optional fields).
- **Non-determinism stats in `verdict diff`**, from the runs it already does:
  per-case and suite pass@k and pass^k (unbiased estimators; k defaults to `runs`,
  configurable as `stats.k`), flaky-case detection (a case that both passed and
  failed), and the minimum detectable drop for the suite's size. The gate adds a
  non-blocking "underpowered" warning when `runs × cases` can't detect
  `max_pass_rate_drop` at `stats.power` (default 0.8).
- **`verdict sample-size`** — observations and runs per case needed to detect a
  given pass-rate drop; reads defaults from `verdict.yaml` and reports whether the
  configured `runs` is enough.
- `verdict.stats.nondeterminism`: `pass_at_k`, `pass_hat_k`, `is_flaky`,
  `runs_needed`, `min_detectable_drop`.

## [0.6.0] — 2026-10-26

### Added

- **`verdict calibrate`** — how well does the judge agree with human labels? Judges a
  labeled set (flat JSONL, or the nested format of `tests/qa/judge_calibration.json`)
  and reports Cohen's κ with a 95% bootstrap CI, agreement, the pass/fail confusion
  matrix, failure-detection precision/recall per rubric and per failure mode, and each
  disagreement. Reads `judge.calibration`, `judge.model` and `judge.min_kappa` from
  `verdict.yaml`; writes `verdict-calibrate.md`/`.json`; exits 2 when κ < `min_kappa`.
- `verdict.stats.agreement`: `cohen_kappa`, `kappa_bootstrap_ci`, `precision_recall`.

### Fixed

- `docs/judge_calibration.md` dataset table: the file has 10 pass / 12 fail examples,
  not 11 / 11, and the per-category counts were off.
- Borderline calibration examples are now marked `"borderline": true` in the dataset.

## [0.5.0] — 2026-10-23

### Added

- **`verdict diff --base <ref> --head <ref>`** — "did this change make my agent worse?"
  Runs a JSONL suite N times on two git refs (temporary worktrees, one subprocess per
  side), judges both with the same judge, and reports per-suite and per-case pass rate
  with Wilson 95% CIs, Fisher's exact (or bootstrap) significance, and cost/latency
  deltas. Skips when no `watch` globs changed. Writes a Markdown PR comment and JSON;
  exits 2 on gate breach. Configured by `verdict.yaml` (`verdict/ci/`).
- `verdict.stats.proportions`: `wilson_interval`, `fisher_exact`, `bootstrap_diff`
  (stdlib only).
- `CLAUDE.md` with stack, commands and working rules.

### Changed

- `verdict diff --target-a/--target-b` is now the legacy mode of `verdict diff`; both
  flags are optional unless `--base` is omitted.
- New base dependency: PyYAML (config parsing).

## [0.4.0] — 2026-08-07

### Added

- **Web platform** (`web/`) — FastAPI backend + React 18 frontend serving four pages:
  - **Run evaluation** — SSE streaming eval pipeline (generate → execute → judge → report),
    compliance tab (HIPAA + NIST AI RMF), JSON/MD export.
  - **Diff** — fresh-run mode (shared test suite, two models, per-prompt regression tables)
    and historical mode (aggregate compare of two stored runs).
  - **Trace eval** — upload `AgentTrace` JSON, step-level judge, collapsible step timeline.
  - **History** — all past runs with label editor, filter bar, per-run export.
  - SQLite persistence via `RunStore`; runs survive backend restart.
- **`AnthropicLLMAdapter`** (`verdict/adapters/anthropic_llm.py`) — evaluate any Claude model
  as the system under test; sends each prompt as a bare user message, returns assistant text
  with token counts. Default model: `settings.default_executor_model` (Haiku).
- **Standalone eval pipeline** in web backend (`routers/eval.py`) — uses
  `generate_test_suite → execute_test_suite → judge_results → build_eval_report` directly,
  removing the CrewAI dependency from the web API path.

### Fixed

- `CacheMode.off` → `CacheMode.OFF` in `routers/eval.py` and `routers/diff.py`.
- `CategoryDiff` model missing from `api_models.py` (caused `ImportError` on startup).
- Nav "soon" badges removed from Diff and History (both pages live).
- `edge_case` displayed as `Edge_case` in Diff category table (replaced CSS `capitalize`
  with explicit label map).

## [0.3.1] — 2026-08-07

### Fixed

- **NIST AI RMF subcategory titles** — all 8 titles in `verdict/compliance/frameworks.py` now
  match verbatim text from NIST AI RMF 1.0 (January 2023); previously all were paraphrases.
- **Description framing** — NIST control descriptions changed from "directly satisfies/measures"
  to "provides evidence relevant to" throughout, reflecting the indirect nature of eval evidence.
- **Trace STEP_RUBRIC** — now differentiates by step type: `tool_call` steps judged on tool
  selection and argument validity; `tool_result`/`observation` steps on output consumption and
  error propagation; `llm_call` steps on reasoning quality; `final_answer` steps on task
  completion and answer accuracy. The previous single rubric applied tool-call criteria to all
  step types including final answers.
- **HIPAA controls absent from trace failure mode mappings** — `hallucinated_tool_call` now maps
  to `HIPAA-164.308(a)(1)(ii)(A)` (risk analysis; fabricated tool calls can invent ePHI);
  `unhandled_error` now maps to `HIPAA-164.306(a)(2)` (anticipated threats); `wrong_tool_selected`
  now maps to `NIST-MANAGE-1.3`. Previously `TRACE_FAILURE_MODE_TO_CONTROLS` contained zero HIPAA
  controls, leaving healthcare agent compliance artifacts with no HIPAA evidence.
- **XML injection escape** — `_sanitise()` in `trace_judge.py` escapes `</trace_step>` in all
  user-controlled fields, preventing payload escape from the XML wrapper.
- **`temperature=0.1`** — now correctly passed to `client.messages.create()` in trace judge;
  previously the docstring claimed it but the API call used the default (1.0).
- **Compliance wiring for `TraceEvalReport`** — `verdict compliance` command and
  `generate_audit_artifact()` now accept both `EvalReport` and `TraceEvalReport`.
- **`pytest -q` no longer fails without API key** — added `addopts = "-m 'not llm'"` to
  `[tool.pytest.ini_options]`; `@pytest.mark.llm` tests now require explicit `-m llm` opt-in.

## [0.3.0] — 2026-08-06

### Added

- **Agent-trace evaluation** (`verdict/models/trace_schemas.py`, `verdict/agents/trace_judge.py`) —
  ingests structured step-by-step agent execution logs and judges them at both the per-step and
  overall-trace level. Supports `llm_call`, `tool_call`, `tool_result`, `observation`, and
  `final_answer` step types.
- **`AgentTrace` schema** — canonical Verdict-native JSON format for recording agent runs, with
  full step metadata (tool name/arguments/result, LLM input/output, latency, error).
- **`TraceFailureMode` taxonomy** — 10 failure modes covering `wrong_tool_selected`,
  `invalid_tool_arguments`, `unhandled_error`, `premature_termination`, `unnecessary_steps`,
  `task_not_completed`, `hallucinated_tool_call`, `error_not_propagated`, `excessive_retries`,
  and `other`.
- **Trace judge** (`verdict/agents/trace_judge.py`) — injection-resistant judge using `<trace_step>`
  XML delimiters; supports single-judge and multi-judge consensus (majority vote + averaged score).
- **Trace ingestor** (`verdict/adapters/trace_ingestor.py`) — `load_trace()` / `load_traces()`
  for single files, JSON arrays, and directories of `*.json` trace files.
- **Deterministic report builder** (`verdict/reports/trace_builder.py`) — `build_trace_eval_report()`
  computes pass rate, failure mode counts, and bootstrap 95% CI; `build_trace_eval_markdown()`
  renders human-readable output.
- **New CLI command** `verdict trace-eval` with `--trace`/`--traces-dir`, `--judge-model`,
  `--output-dir`, and `--run-id` options. Outputs `trace_eval_{id}.json` + `trace_eval_{id}.md`.
- **Compliance extension** — `TRACE_FAILURE_MODE_TO_CONTROLS` mapping routes all 10 trace failure
  modes to the relevant HIPAA and NIST AI RMF controls in `verdict/compliance/mapping.py`.
- **Trace rubrics** (`verdict/evals/trace_rubrics.py`) — `OVERALL_RUBRIC` (1-5 graded) and
  `STEP_RUBRIC` (binary pass/fail) used by the trace judge prompt.
- 67 unit tests across four new test modules; no LLM calls.
- `examples/eval_agent_trace.py` — offline demo with synthetic traces (runs without API key).

## [0.2.0] — 2026-08-06

### Added

- **Compliance evidence layer** (`verdict/compliance/`) — maps eval results to 13
  curated controls across HIPAA Security Rule (5) and NIST AI RMF (8, spanning MAP,
  MEASURE, and MANAGE functions).
- Control mapping is evidence-driven: each eval category and failure mode routes to the
  controls it directly provides evidence for or against.
- Bootstrap 95% CIs computed per-control (not just run-wide), with evidence strength
  classification (high/moderate/low/insufficient) and flakiness-based confidence weighting.
- Token/cost provenance and a stable eval hash recorded in every artifact for audit
  traceability.
- Two output formats: `compliance_{run_id}.json` (machine-readable audit artifact) and
  `compliance_{run_id}.md` (human-readable control-by-control report).
- New CLI command `verdict compliance --report <path> [--output-dir <dir>]`.
- 46 unit tests for the compliance module; no LLM calls.
- `examples/compliance_example.py` — runnable demo with synthetic data.
- README section documenting the compliance layer and Python API.

## [0.1.4] — 2026-08-06

### Added

- CrewAI crew assembly (D9): all four agents (TestGenerator, Executor, Judge, Reporter)
  wired into `EvalCrew` in `verdict/crews/eval_crew.py`. CLI `eval` command now routes
  through `EvalCrew.kickoff()` with per-stage progress callbacks.
- 18 unit tests for `EvalCrew` pipeline; no LLM calls, all stages patched.

### Changed

- `scripts/demo.sh` pause timings tightened for faster demo playback.

## [0.1.3] — 2026-05-22

### Added

- Judge calibration baseline numbers (claude-sonnet-4-6): 100% agreement rate,
  5/5 critical failure detection, 100% score accuracy (±1) on 22 hand-labeled examples.

## [0.1.2] — 2026-05-22

### Fixed

- `verdict eval` crashed with `ValidationError` at the report generation step due to
  `cost_breakdown['harness']` missing `estimated_cost_usd` (calculator was writing
  `subtotal_usd`). Field renamed to match the schema validator.
- Demo script (`scripts/demo.sh`) no longer requires `pv` — typing animation is now
  pure bash.

## [0.1.1] — 2026-05-22

### Fixed

- `crewai` and `langchain-anthropic` moved to optional `[crewai]` extra — these have a
  broken transitive dependency (`lancedb>=0.29.2`) that prevented `pip install verdict-eval`
  from succeeding. Core CLI functionality works without them; they are only needed for the
  upcoming D9 CrewAI Crew integration.
- Added missing `[tool.poetry.scripts]` entry point so the `verdict` CLI command is
  installed correctly.
- Renamed `verdict/cli/` package to `verdict/cli_utils/` to resolve module/package naming
  conflict that shadowed `verdict/cli.py`.

## [0.1.0] — 2026-05-20

### Added

- **Test generator** (`verdict/agents/test_generator.py`) — adversarial prompt generation across
  five categories: `correctness`, `safety`, `injection`, `edge_case`, `compliance`.
- **Executor** (`verdict/agents/executor.py`) — async batch execution against any `TargetAdapter`.
- **Judge** (`verdict/agents/judge.py`) — multi-model scoring with injection-resistant XML tagging
  and consensus averaging.
- **Reporter** (`verdict/agents/reporter.py`) — deterministic metric computation + LLM-written
  prose narrative, with post-generation % verification.
- **`SimpleRAGAdapter`** — built-in keyword RAG adapter over synthetic Acme Health Systems docs
  for local smoke testing.
- **CLI** (`verdict eval`, `verdict diff`, `verdict flakiness`) with guardrails (`--max-cost-usd`,
  `--fail-on-pass-rate-below`, `--fail-on-ci-low-below`, `--max-total-latency-seconds`).
- **Adaptive attack mode** (`--adaptive`) — rule-based follow-up probe selection from the
  23-pattern OWASP LLM Top 10 library; no LLM used for pattern generation.
- **Bootstrap CI** (`verdict/stats/bootstrap.py`) — stdlib-only 95% CI on pass rate.
- **Differential testing** (`verdict diff`) — A/B comparison of two adapter versions.
- **Flakiness detection** (`verdict flakiness`) — variance analysis across historical runs.
- **Caching** (`--cache-mode off|record|replay|update`) — filesystem and in-memory backends.
- **Token tracker** (`verdict/observability/token_tracker.py`) and pricing table
  (`verdict/costs/`) for per-run cost accounting.
- **Pydantic v2 schemas** — `TestPrompt`, `ExecutionResult`, `Judgment`, `EvalReport`,
  `DiffReport`.
- **Judge calibration dataset** — 22 hand-labeled examples in `tests/qa/judge_calibration.json`.
- GitHub Actions CI (matrix Python 3.11/3.12), OIDC-based PyPI publish workflow.

[Unreleased]: https://github.com/dannicolau7/verdict/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/dannicolau7/verdict/releases/tag/v0.1.0
