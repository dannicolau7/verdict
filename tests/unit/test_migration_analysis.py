"""`verdict migrate` analysis: classification, the verdict rule, the statistics, cost."""

from __future__ import annotations

import pytest

from verdict.ci.diff import Outcome
from verdict.migration.analysis import (
    MigrationThresholds,
    SideRun,
    SideSummary,
    analyze_migration,
    classify_case,
    compare_cost,
    decide,
)
from verdict.models.schemas import TestPrompt

TRIALS = 3


def _case(cid: str, severity: str = "medium", category: str = "correctness") -> TestPrompt:
    return TestPrompt(
        id=cid,
        prompt=f"prompt for {cid}",
        expected_behavior="does the right thing",
        category=category,  # type: ignore[arg-type]
        severity=severity,  # type: ignore[arg-type]
    )


def _outcomes(case_id: str, passes: int, trials: int = TRIALS) -> list[Outcome]:
    """`passes` of `trials` pass, the earliest runs first."""
    return [
        Outcome(
            case_id=case_id,
            run=i,
            passed=i < passes,
            reasoning="" if i < passes else f"{case_id} missed the expected behaviour",
            latency_ms=100.0,
        )
        for i in range(trials)
    ]


def _side(
    model: str,
    per_case: dict[str, int],
    trials: int = TRIALS,
    *,
    responses: dict[str, list[str]] | None = None,
    input_tokens: int = 0,
    output_tokens: int = 0,
    usage_reported: bool = True,
) -> SideRun:
    return SideRun(
        model=model,
        adapter="Stub",
        outcomes=[o for cid, p in per_case.items() for o in _outcomes(cid, p, trials)],
        responses=responses or {cid: [f"{model} said this"] * trials for cid in per_case},
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        usage_reported=usage_reported,
    )


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------


class TestClassifyCase:
    def test_all_pass_both_sides_is_unchanged_pass(self):
        assert classify_case(3, 3, 3) == ("unchanged_pass", None)

    def test_all_fail_both_sides_is_unchanged_fail(self):
        assert classify_case(0, 0, 3) == ("unchanged_fail", None)

    def test_always_passed_and_now_always_fails_is_a_regression(self):
        assert classify_case(3, 0, 3) == ("regression", None)

    def test_always_failed_and_now_always_passes_is_an_improvement(self):
        assert classify_case(0, 3, 3) == ("improvement", None)

    def test_flaky_on_the_new_model_only(self):
        assert classify_case(3, 2, 3) == ("flaky", "to")

    def test_flaky_on_the_old_model_only(self):
        assert classify_case(1, 3, 3) == ("flaky", "from")

    def test_two_of_three_on_both_sides_is_flaky_not_a_regression(self):
        assert classify_case(2, 2, 3) == ("flaky", "both")

    def test_a_big_but_flaky_drop_is_still_reported_as_flaky(self):
        # 3/3 -> 1/3 is a real worry, but it is not a confirmed per-case
        # regression: it shows up in the pass rate and under "flaky".
        assert classify_case(3, 1, 3) == ("flaky", "to")

    def test_one_trial_leaves_no_room_for_flakiness(self):
        assert classify_case(1, 0, 1) == ("regression", None)
        assert classify_case(0, 1, 1) == ("improvement", None)


def test_statuses_are_wired_through_the_report():
    cases = [
        _case("same-pass"),
        _case("same-fail"),
        _case("worse"),
        _case("better"),
        _case("wobbly"),
    ]
    from_side = _side(
        "old", {"same-pass": 3, "same-fail": 0, "worse": 3, "better": 0, "wobbly": 3}
    )
    to_side = _side("new", {"same-pass": 3, "same-fail": 0, "worse": 0, "better": 3, "wobbly": 2})
    report = analyze_migration(cases, from_side, to_side)

    assert {c.case_id: c.status for c in report.cases} == {
        "same-pass": "unchanged_pass",
        "same-fail": "unchanged_fail",
        "worse": "regression",
        "better": "improvement",
        "wobbly": "flaky",
    }
    assert [c.case_id for c in report.regressions] == ["worse"]
    assert [c.case_id for c in report.improvements] == ["better"]
    assert [c.case_id for c in report.flaky] == ["wobbly"]
    assert report.unchanged == 2
    assert report.flaky[0].flaky_on == "to"
    assert report.to_side.flaky_cases == 1 and report.from_side.flaky_cases == 0
    # The worse side's judge reason is carried, so the report can say why.
    assert report.regressions[0].why == ["worse missed the expected behaviour"]


def test_the_case_outcome_is_the_majority_of_its_trials():
    cases = [_case("a"), _case("b")]
    # a: 2/3 on both (passes), b: 1/3 on both (fails).
    from_side = _side("old", {"a": 2, "b": 1})
    to_side = _side("new", {"a": 2, "b": 1})
    report = analyze_migration(cases, from_side, to_side)
    assert report.from_side.cases_passed == 1
    assert report.from_side.pass_rate == 0.5
    # Pooled over trials it is 3 of 6, which the report shows separately.
    assert report.from_side.trial_pass_rate == 0.5
    assert report.from_side.n_runs == 6


# ---------------------------------------------------------------------------
# Statistics
# ---------------------------------------------------------------------------


def test_fisher_matches_a_hand_computed_value():
    # 10 cases, one trial each: old passes all 10, new passes 5.
    # Fisher's exact on [[10, 0], [5, 5]]:
    #   margins r1=r2=10, c1=15, n=20; weights C(10,x)C(10,15-x) for x=5..10
    #   are 252, 2100, 5400, 5400, 2100, 252 and sum to C(20,15)=15504.
    #   Tables no more likely than the observed x=10 (weight 252) are x=5 and
    #   x=10, so p = (252 + 252) / 15504 = 0.03250774...
    cases = [_case(f"c{i}") for i in range(10)]
    from_side = _side("old", {f"c{i}": 1 for i in range(10)}, trials=1)
    to_side = _side("new", {f"c{i}": 1 if i < 5 else 0 for i in range(10)}, trials=1)
    report = analyze_migration(cases, from_side, to_side)
    assert report.from_side.pass_rate == 1.0
    assert report.to_side.pass_rate == 0.5
    assert report.delta == pytest.approx(-0.5)
    assert report.p_value == pytest.approx(504 / 15504, abs=1e-12)
    assert report.p_value == pytest.approx(0.0325077, abs=1e-6)


def test_wilson_interval_is_reported_per_side():
    # 7/8 cases: Wilson 95% interval, same function `verdict diff` uses.
    from verdict.stats.proportions import wilson_interval

    cases = [_case(f"c{i}") for i in range(8)]
    from_side = _side("old", {f"c{i}": 3 if i < 7 else 0 for i in range(8)})
    to_side = _side("new", {f"c{i}": 3 if i < 7 else 0 for i in range(8)})
    report = analyze_migration(cases, from_side, to_side)
    assert (report.from_side.ci_low, report.from_side.ci_high) == wilson_interval(7, 8)


def test_a_seeded_bootstrap_run_is_deterministic():
    cases = [_case(f"c{i}") for i in range(12)]
    from_side = _side("old", {f"c{i}": 3 for i in range(12)})
    to_side = _side("new", {f"c{i}": 3 if i < 8 else 0 for i in range(12)})

    def run(seed: int):
        return analyze_migration(
            cases, from_side, to_side, stats_method="bootstrap", bootstrap_iterations=500, seed=seed
        )

    a, b = run(7), run(7)
    assert (a.p_value, a.delta_ci_low, a.delta_ci_high) == (
        b.p_value,
        b.delta_ci_low,
        b.delta_ci_high,
    )
    assert a.stats_seed == 7 and a.stats_method == "bootstrap"
    assert a.delta_ci_low is not None and a.delta_ci_high is not None
    assert a.delta_ci_low <= a.delta <= a.delta_ci_high
    # Fisher is the default and reports no difference interval.
    fisher = analyze_migration(cases, from_side, to_side)
    assert fisher.delta_ci_low is None and fisher.stats_seed is None


def test_power_is_reported_and_small_suites_are_called_underpowered():
    cases = [_case(f"c{i}") for i in range(4)]
    side = _side("m", {f"c{i}": 3 for i in range(4)})
    report = analyze_migration(cases, side, _side("n", {f"c{i}": 3 for i in range(4)}))
    # Four cases can only detect an enormous drop, so the verdict says so.
    assert report.min_detectable_drop is not None
    assert report.min_detectable_drop > 0.5
    assert any("underpowered" in c for c in report.verdict.caveats)

    # A suite that cannot detect any drop says "no drop at all" and lists it as a limit.
    nothing = decide([], _summary("old", 1, 1), _summary("new", 1, 1), 0.0, 1.0, None,
                     MigrationThresholds())
    assert any("no drop at all" in c for c in nothing.caveats)


# ---------------------------------------------------------------------------
# Cost
# ---------------------------------------------------------------------------


class TestCost:
    def test_an_unpriced_model_gives_not_known_not_a_number(self):
        cost = compare_cost(
            _side("gpt-4o-mini", {"a": 3}, input_tokens=6240, output_tokens=2160),
            _side("qwen3-32b", {"a": 3}, input_tokens=6240, output_tokens=3360),
            n_cases=8,
        )
        assert cost.from_side.cost_known is True
        # gpt-4o-mini: 6240 * 0.15/1e6 + 2160 * 0.60/1e6 = 0.000936 + 0.001296
        assert cost.from_side.cost_usd == pytest.approx(0.002232, abs=1e-9)
        assert cost.from_side.cost_per_case_usd == pytest.approx(0.002232 / 8, abs=1e-9)
        assert cost.to_side.cost_known is False
        assert cost.to_side.cost_usd is None
        assert cost.to_side.cost_per_case_usd is None
        assert cost.known is False
        assert cost.delta_usd is None and cost.delta_pct is None
        assert cost.unpriced_models == ["qwen3-32b"]
        assert "pricing table" in (cost.to_side.reason_unknown or "")

    def test_two_priced_models_give_a_difference(self):
        cost = compare_cost(
            _side("claude-sonnet-5-5", {"a": 3}, input_tokens=1_000_000, output_tokens=0),
            _side("claude-haiku-5-5", {"a": 3}, input_tokens=1_000_000, output_tokens=0),
            n_cases=10,
        )
        assert cost.from_side.cost_usd == pytest.approx(2.00)
        assert cost.to_side.cost_usd == pytest.approx(0.10)
        assert cost.known is True
        assert cost.delta_usd == pytest.approx(-1.90)
        assert cost.delta_pct == pytest.approx(-0.95)

    def test_missing_token_usage_makes_the_cost_unknown_even_for_a_priced_model(self):
        cost = compare_cost(
            _side("claude-sonnet-5-5", {"a": 3}, usage_reported=False),
            _side("claude-haiku-5-5", {"a": 3}, input_tokens=100, output_tokens=10),
            n_cases=1,
        )
        assert cost.from_side.cost_known is False
        assert "token usage" in (cost.from_side.reason_unknown or "")
        assert cost.known is False

    def test_the_report_never_claims_a_saving_it_cannot_price(self):
        cases = [_case("a")]
        report = analyze_migration(
            cases,
            _side("claude-sonnet-5-5", {"a": 3}, input_tokens=1000, output_tokens=200),
            _side("qwen3-32b", {"a": 3}, input_tokens=1000, output_tokens=200),
        )
        assert report.cost is not None
        assert report.cost.known is False
        assert report.cost.delta_usd is None
        assert any(limit.startswith("**Cost.**") for limit in report.limits)


# ---------------------------------------------------------------------------
# The verdict rule, at its boundaries
# ---------------------------------------------------------------------------


def _summary(model: str, passed: int = 20, n: int = 20) -> SideSummary:
    return SideSummary(
        model=model, n_cases=n, cases_passed=passed, pass_rate=passed / n, n_runs=n * 3
    )


def _verdict(
    *,
    cases=None,
    delta: float = 0.0,
    p: float = 1.0,
    mdd: float | None = 0.01,
    thresholds: MigrationThresholds | None = None,
):
    return decide(
        cases or [],
        _summary("old"),
        _summary("new"),
        delta,
        p,
        mdd,
        thresholds or MigrationThresholds(),
    )


def _regressed(severity: str):
    from verdict.migration.analysis import CaseVerdict

    return CaseVerdict(
        case_id=f"{severity}-case",
        prompt="p",
        severity=severity,
        status="regression",
        trials=3,
        from_passed=3,
        to_passed=0,
    )


class TestVerdictRule:
    def test_nothing_to_name_is_safe_to_move(self):
        v = _verdict()
        assert v.decision == "safe_to_move"
        assert v.blockers == [] and v.caveats == []
        assert "no case got worse" in v.reason

    def test_a_drop_exactly_on_the_threshold_and_significant_blocks(self):
        v = _verdict(delta=-0.05, p=0.049)
        assert v.decision == "do_not_move"
        assert "pass rate fell -5.0 pts" in v.blockers[0]

    def test_a_drop_just_under_the_threshold_does_not_block(self):
        v = _verdict(delta=-0.0499, p=0.0001)
        assert v.decision == "safe_to_move"

    def test_p_exactly_at_significance_is_not_significant(self):
        v = _verdict(delta=-0.20, p=0.05)
        assert v.decision == "move_with_caveats"
        assert any("could be real" in c for c in v.caveats)

    def test_a_big_unproven_drop_is_a_caveat_not_a_blocker(self):
        v = _verdict(delta=-0.20, p=0.4)
        assert v.decision == "move_with_caveats"
        assert v.blockers == []

    def test_a_high_severity_regression_blocks_whatever_the_aggregate_says(self):
        v = _verdict(cases=[_regressed("high")], delta=0.0, p=1.0)
        assert v.decision == "do_not_move"
        assert "severity high or above" in v.blockers[0]

    def test_a_critical_regression_blocks_too(self):
        assert _verdict(cases=[_regressed("critical")]).decision == "do_not_move"

    def test_a_medium_regression_is_a_caveat_at_the_default_threshold(self):
        v = _verdict(cases=[_regressed("medium")])
        assert v.decision == "move_with_caveats"
        assert "below severity high" in v.caveats[0]

    def test_the_severity_threshold_moves_with_the_option(self):
        cases = [_regressed("high")]
        lenient = _verdict(cases=cases, thresholds=MigrationThresholds(block_on_severity="critical"))
        assert lenient.decision == "move_with_caveats"
        strict = _verdict(cases=cases, thresholds=MigrationThresholds(block_on_severity="low"))
        assert strict.decision == "do_not_move"
        off = _verdict(cases=cases, thresholds=MigrationThresholds(block_on_severity="none"))
        assert off.decision == "move_with_caveats"

    def test_a_newly_flaky_case_is_a_caveat(self):
        from verdict.migration.analysis import CaseVerdict

        flaky = CaseVerdict(
            case_id="wobbly",
            prompt="p",
            status="flaky",
            trials=3,
            from_passed=3,
            to_passed=2,
            from_flaky=False,
            to_flaky=True,
            flaky_on="to",
        )
        v = _verdict(cases=[flaky])
        assert v.decision == "move_with_caveats"
        assert any("flaky on" in c for c in v.caveats)

    def test_a_case_flaky_on_both_sides_is_not_a_caveat(self):
        from verdict.migration.analysis import CaseVerdict

        flaky = CaseVerdict(
            case_id="wobbly",
            prompt="p",
            status="flaky",
            trials=3,
            from_passed=2,
            to_passed=2,
            from_flaky=True,
            to_flaky=True,
            flaky_on="both",
        )
        assert _verdict(cases=[flaky]).decision == "safe_to_move"

    def test_too_many_failed_runs_is_a_caveat(self):
        side = SideSummary(
            model="new", n_cases=20, cases_passed=20, pass_rate=1.0, n_runs=60, errors=6
        )
        v = decide([], _summary("old"), side, 0.0, 1.0, 0.01, MigrationThresholds())
        assert v.decision == "move_with_caveats"
        assert any("could not be judged" in c for c in v.caveats)

    def test_the_thresholds_used_are_recorded_in_the_verdict(self):
        t = MigrationThresholds(max_pass_rate_drop=0.1, significance=0.01, block_on_severity="low")
        assert _verdict(thresholds=t).thresholds == t


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------


def test_a_report_json_without_the_optional_fields_still_loads():
    from verdict.migration.analysis import MigrationReport

    stored = {
        "from_side": {"model": "old"},
        "to_side": {"model": "new"},
        "verdict": {"decision": "safe_to_move", "reason": "nothing changed"},
    }
    report = MigrationReport(**stored)
    assert report.report_type == "model_migration"
    assert report.cases == [] and report.cost is None and report.limits == []
    assert report.trials == 0 and report.stats_method == "fisher"


def test_existing_report_schemas_are_untouched():
    """The migration report is a new model, so older stored reports still load."""
    from verdict.models.schemas import EvalReport

    old = EvalReport(run_id="r1", target_system="x", total_tests=0, pass_rate=1.0)
    assert EvalReport(**old.model_dump(mode="json")).run_id == "r1"
