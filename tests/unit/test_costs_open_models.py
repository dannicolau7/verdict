"""An unpriced model must read as unknown cost, never as $0.00 and never as a crash."""

from __future__ import annotations

from verdict.costs.calculator import compute_cost, compute_run_costs
from verdict.costs.pricing import is_priced
from verdict.models.schemas import EvalReport, ExecutionResult


def _result(model: str | None) -> ExecutionResult:
    r = ExecutionResult(prompt_id="p1", response="x", latency_ms=1)
    r.token_usage = {"input_tokens": 100, "output_tokens": 50}
    r.model_used = model
    return r


def test_open_model_is_not_in_the_pricing_table():
    assert not is_priced("qwen3-32b")
    assert not is_priced("llama-3.3-70b-instruct")
    assert compute_cost({"input_tokens": 10, "output_tokens": 10}, "qwen3-32b") is None


def test_known_model_still_priced():
    assert is_priced("claude-sonnet-5-5")
    assert compute_cost({"input_tokens": 1_000_000, "output_tokens": 0}, "claude-sonnet-5-5") == 2.0


def test_unpriced_target_is_flagged_and_total_is_unknown():
    cb = compute_run_costs([_result("qwen3-32b")], {}, {})
    assert cb["target"]["cost_known"] is False
    assert cb["target"]["estimated_cost_usd"] == 0.0
    assert cb["total_cost_usd"] is None
    assert cb["unpriced_models"] == ["qwen3-32b"]


def test_unpriced_judge_is_flagged():
    cb = compute_run_costs(
        [_result("claude-sonnet-5-5")],
        {"judge": {"input_tokens": 10, "output_tokens": 5}},
        {"judge": "qwen3-32b"},
    )
    assert cb["harness"]["cost_known"] is False
    assert cb["target"]["cost_known"] is True
    assert cb["total_cost_usd"] is None
    assert cb["unpriced_models"] == ["qwen3-32b"]


def test_all_priced_run_reports_a_total():
    cb = compute_run_costs(
        [_result("claude-sonnet-5-5")],
        {"judge": {"input_tokens": 1_000_000, "output_tokens": 0}},
        {"judge": "claude-sonnet-5-5"},
    )
    assert cb["harness"]["cost_known"] is True
    assert cb["target"]["cost_known"] is True
    assert cb["total_cost_usd"] == 2.0007


def test_a_report_with_an_unpriced_model_still_validates():
    """The cost_breakdown shape stays loadable, so the run is not lost."""
    cb = compute_run_costs([_result("qwen3-32b")], {}, {})
    report = EvalReport(
        run_id="r1",
        target_system="OpenAICompat",
        total_tests=0,
        pass_rate=1.0,
        cost_breakdown=cb,
    )
    assert report.cost_breakdown is not None
    assert report.cost_breakdown["total_cost_usd"] is None
