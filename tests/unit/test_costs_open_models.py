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


def test_a_pre_v0_9_stored_report_with_a_null_cost_still_loads():
    """Reports written before v0.9 used estimated_cost_usd=null for 'unpriced'."""
    report = EvalReport(
        run_id="r", target_system="t", total_tests=0, pass_rate=1.0,
        cost_breakdown={
            "harness": {"input_tokens": 10, "output_tokens": 5, "estimated_cost_usd": None},
            "target": {"input_tokens": 100, "output_tokens": 50, "estimated_cost_usd": 0.001},
            "total_cost_usd": 0.001,
        },
    )
    assert report.cost_breakdown["harness"]["estimated_cost_usd"] is None


def test_a_cost_breakdown_with_a_non_numeric_cost_is_still_refused():
    import pytest

    with pytest.raises(ValueError):
        EvalReport(
            run_id="r", target_system="t", total_tests=0, pass_rate=1.0,
            cost_breakdown={"target": {"estimated_cost_usd": "free"}},
        )


def test_max_cost_guardrail_warns_when_the_run_is_unpriced(caplog):
    from verdict.cli_utils.guardrails import check_guardrails

    report = EvalReport(
        run_id="r", target_system="t", total_tests=0, pass_rate=1.0,
        cost_breakdown={
            "harness": {"estimated_cost_usd": 0.0, "cost_known": False},
            "target": {"estimated_cost_usd": 0.0, "cost_known": False},
            "total_cost_usd": None,
            "unpriced_models": ["qwen3-32b"],
        },
    )
    with caplog.at_level("WARNING"):
        passed, breaches = check_guardrails(report, max_cost_usd=1.0)
    assert (passed, breaches) == (True, [])
    assert "not enforced" in caplog.text
    assert "qwen3-32b" in caplog.text
