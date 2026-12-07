"""Run one suite against two models and judge both sides with the same judge.

    suite  ──┬──> model A (from)  ──┐
             └──> model B (to)    ──┴──>  one judge  ──>  analyze_migration()

The suite is built **once** — generated or loaded from a file — and both sides run
exactly those cases. Both sides go through ``TargetAdapter``, so the caching,
concurrency limit and per-call timeout that `verdict eval` gets apply here too,
and both sides are judged by one judge so the comparison is of the models and not
of two judges.

Three shapes are supported:

    Anthropic → open model   no --target: a `claude-*` model id builds
                             AnthropicLLMAdapter, anything else builds
                             OpenAICompatAdapter and needs a base URL.
    open → open              no --target, a base URL for each side.
    your own adapter         --target my_agent.py:MyAdapter, constructed once per
                             side as MyAdapter(model=...) — the adapter class must
                             take the model as a keyword argument.

Not supported: an adapter that reads its model from the environment only (Verdict
cannot vary it), a different prompt or scaffold per model, and anything the suite
does not exercise.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from verdict.adapters.base import TargetAdapter
from verdict.agents.executor import execute_test_suite
from verdict.caching.cache import CacheMode
from verdict.ci.diff import JudgeFn, judge_side, llm_judge
from verdict.migration.analysis import (
    MigrationReport,
    MigrationThresholds,
    SideRun,
    analyze_migration,
)
from verdict.models.schemas import ExecutionResult, TestPrompt


class MigrationError(ValueError):
    """Raised when the two sides cannot be set up as asked."""


def looks_like_anthropic(model: str) -> bool:
    """True for a model id Verdict can send to the Anthropic API as-is."""
    return model.startswith("claude")


# ---------------------------------------------------------------------------
# Adapters
# ---------------------------------------------------------------------------


def build_side_adapter(
    model: str,
    *,
    base_url: str | None = None,
    target: str | None = None,
    cache_mode: CacheMode = CacheMode.OFF,
    cache_dir: str | None = None,
    system: str | None = None,
) -> TargetAdapter:
    """Build the adapter for one side of the migration.

    With ``target`` the client's own adapter class is used and the model is passed
    to its constructor. Without one, the model id picks the built-in adapter.
    """
    from verdict.cli import _load_adapter

    kwargs: dict[str, Any] = {"model": model, "cache_mode": cache_mode}
    if cache_dir:
        kwargs["cache_dir"] = cache_dir

    if target:
        if base_url:
            kwargs["base_url"] = base_url
        if system:
            kwargs["system"] = system
        try:
            return _load_adapter(target, **kwargs)  # type: ignore[no-any-return]
        except TypeError as exc:
            raise MigrationError(
                f"{target} could not be built with model={model!r}: {exc}. "
                "`verdict migrate` has to set the model on both sides, so the adapter "
                "class must accept a `model` keyword argument (and `base_url` too, if you "
                "pass one)."
            ) from exc

    if looks_like_anthropic(model):
        if base_url:
            raise MigrationError(
                f"{model!r} is an Anthropic model id, so it does not take a base URL. "
                "Drop the base URL for that side, or pass your own adapter with --target."
            )
        return _load_adapter("anthropic_llm", **kwargs)  # type: ignore[no-any-return]

    if not base_url:
        # One endpoint serving both models (two model ids on one vLLM, say) is a real
        # case, so OPENAI_BASE_URL stands in for a side that was given no URL.
        from verdict.config.settings import get_settings

        base_url = get_settings().openai_base_url
    if not base_url:
        raise MigrationError(
            f"{model!r} is not an Anthropic model id, so Verdict serves it over an "
            "OpenAI-compatible endpoint and needs to know where that is. Pass the base "
            "URL for that side (e.g. http://localhost:8000/v1), set OPENAI_BASE_URL, or "
            "pass your own adapter with --target."
        )
    if system:
        kwargs["system"] = system
    return _load_adapter("openai_compat", base_url=base_url, **kwargs)  # type: ignore[no-any-return]


# ---------------------------------------------------------------------------
# One side
# ---------------------------------------------------------------------------


def _endpoint_of(adapter: TargetAdapter) -> str | None:
    url = getattr(adapter, "base_url", None)
    if not isinstance(url, str) or not url:
        return None
    from verdict.llm_client import safe_url

    return safe_url(url)


def _resolved_model(results: list[ExecutionResult], requested: str) -> str:
    """The model the adapter says it used, when every successful run agrees."""
    used = {r.model_used for r in results if r.error is None and r.model_used}
    return used.pop() if len(used) == 1 else requested


def run_side(
    cases: list[TestPrompt],
    adapter: TargetAdapter,
    model: str,
    trials: int,
    judge: JudgeFn,
) -> SideRun:
    """Run every case ``trials`` times against one adapter and judge the results."""
    if trials < 1:
        raise MigrationError("trials must be at least 1")
    n = len(cases)
    batch = [case for _ in range(trials) for case in cases]
    results = asyncio.run(execute_test_suite(batch, adapter))
    runs = [results[i * n : (i + 1) * n] for i in range(trials)]

    outcomes = judge_side(cases, runs, judge)
    responses = {
        case.id: [runs[r][i].response for r in range(trials)] for i, case in enumerate(cases)
    }
    ok = [r for r in results if r.error is None]
    input_tokens = sum((r.token_usage or {}).get("input_tokens", 0) for r in ok)
    output_tokens = sum((r.token_usage or {}).get("output_tokens", 0) for r in ok)
    return SideRun(
        model=_resolved_model(results, model),
        adapter=adapter.name,
        endpoint=_endpoint_of(adapter),
        outcomes=outcomes,
        responses=responses,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        usage_reported=bool(ok) and all(r.token_usage for r in ok),
    )


# ---------------------------------------------------------------------------
# The whole run
# ---------------------------------------------------------------------------


def build_suite(
    suite_path: str | Path | None,
    num_per_category: int,
    categories: list[str] | None = None,
    generator_model: str | None = None,
) -> tuple[list[TestPrompt], str]:
    """The suite both sides will run, built once. Returns (cases, source label)."""
    if suite_path:
        from verdict.ci.suite import SuiteError, load_suite

        try:
            return load_suite(suite_path), f"file:{suite_path}"
        except SuiteError as exc:
            raise MigrationError(str(exc)) from exc
    from verdict.agents.test_generator import generate_test_suite

    cases = generate_test_suite(
        num_per_category=num_per_category, categories=categories, model=generator_model
    )
    if not cases:
        raise MigrationError(
            "no test cases were generated. Check the generator model and its API key, "
            "or pass a suite file with --suite."
        )
    return cases, "generated"


def run_migration(
    *,
    from_model: str,
    to_model: str,
    target: str | None = None,
    from_base_url: str | None = None,
    to_base_url: str | None = None,
    suite_path: str | Path | None = None,
    num_per_category: int = 5,
    categories: list[str] | None = None,
    trials: int = 3,
    judge: JudgeFn | None = None,
    judge_model: str | None = None,
    thresholds: MigrationThresholds | None = None,
    stats_method: Literal["fisher", "bootstrap"] = "fisher",
    bootstrap_iterations: int = 2000,
    seed: int = 0,
    cache_mode: CacheMode = CacheMode.OFF,
    cache_dir: str | None = None,
    generator_model: str | None = None,
    from_adapter: TargetAdapter | None = None,
    to_adapter: TargetAdapter | None = None,
    cases: list[TestPrompt] | None = None,
    suite_source: str | None = None,
    on_progress: Callable[[str], None] | None = None,
) -> MigrationReport:
    """Run the same suite on two models and return the migration report.

    Args:
        from_model, to_model: Model ids as their endpoints name them.
        target:               Adapter spec for the client's own agent; the model is
                              passed to its constructor on both sides.
        from_base_url, to_base_url: Endpoint root for an open model on that side.
        suite_path:           Suite JSONL. Without one, a suite is generated once.
        trials:               Runs of every case per model. More than one is what
                              separates a regression from a flaky case.
        judge:                Inject a judge function (tests, examples). Default is
                              Verdict's LLM judge, the same one for both sides.
        from_adapter, to_adapter: Pre-built adapters, used instead of building them.
        cases:                A suite already in memory, used instead of building one.

    Returns:
        MigrationReport. Render it with ``render_migration_markdown`` / ``_json``.
    """
    say = on_progress or (lambda _msg: None)
    if trials < 1:
        raise MigrationError("trials must be at least 1")

    # Both adapters are built before either side runs, so a setup mistake on the
    # second side (a missing endpoint, say) costs nothing instead of showing up
    # after the first model has been paid for.
    adapters = {
        label: prebuilt
        or build_side_adapter(
            model, base_url=base_url, target=target, cache_mode=cache_mode, cache_dir=cache_dir
        )
        for label, model, base_url, prebuilt in (
            ("from", from_model, from_base_url, from_adapter),
            ("to", to_model, to_base_url, to_adapter),
        )
    }

    if cases is None:
        cases, source = build_suite(suite_path, num_per_category, categories, generator_model)
    else:
        source = suite_source or "in-memory"
    say(f"{len(cases)} cases × {trials} trial(s) per model")

    sides: dict[str, SideRun] = {}
    judge_fn = judge or llm_judge(judge_model)
    for label, model in (("from", from_model), ("to", to_model)):
        adapter = adapters[label]
        say(f"Running {label} model {model} ({adapter.name})…")
        sides[label] = run_side(cases, adapter, model, trials, judge_fn)
        say(f"Judged {len(sides[label].outcomes)} runs on {model}")

    return analyze_migration(
        cases,
        sides["from"],
        sides["to"],
        thresholds,
        stats_method=stats_method,
        bootstrap_iterations=bootstrap_iterations,
        seed=seed,
        suite_source=source,
        judge_model=judge_model,
        verdict_version=_verdict_version(),
    )


def _verdict_version() -> str | None:
    try:
        from importlib.metadata import version

        return version("verdict-eval")
    except Exception:
        return None
