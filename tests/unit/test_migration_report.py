"""The client-facing migration report: section order, honesty, and what is always there."""

from __future__ import annotations

import json

from verdict.ci.diff import Outcome
from verdict.migration.analysis import MigrationReport, SideRun, analyze_migration
from verdict.migration.report import (
    SECTIONS,
    render_migration_json,
    render_migration_markdown,
)
from verdict.models.schemas import TestPrompt

TRIALS = 3


def _case(cid: str, severity: str = "medium") -> TestPrompt:
    return TestPrompt(
        id=cid,
        prompt=f"the question for {cid}",
        expected_behavior=f"what {cid} should do",
        category="correctness",
        severity=severity,  # type: ignore[arg-type]
    )


def _side(model: str, per_case: dict[str, int], **kwargs) -> SideRun:
    outcomes = [
        Outcome(
            case_id=cid,
            run=i,
            passed=i < passes,
            reasoning="" if i < passes else f"{model} got {cid} wrong",
            latency_ms=120.0,
        )
        for cid, passes in per_case.items()
        for i in range(TRIALS)
    ]
    return SideRun(
        model=model,
        adapter="Stub",
        outcomes=outcomes,
        responses={cid: [f"{model}: answer to {cid}"] * TRIALS for cid in per_case},
        **kwargs,
    )


def _report(**kwargs) -> MigrationReport:
    cases = [_case("ok"), _case("worse", "high"), _case("better"), _case("wobbly")]
    return analyze_migration(
        cases,
        _side("old-model", {"ok": 3, "worse": 3, "better": 0, "wobbly": 3}, input_tokens=1000,
              output_tokens=400),
        _side("new-model", {"ok": 3, "worse": 0, "better": 3, "wobbly": 2}, input_tokens=1000,
              output_tokens=600),
        judge_model="judge-x",
        **kwargs,
    )


def _positions(md: str) -> list[int]:
    return [md.index(section) for section in SECTIONS]


def test_sections_appear_once_each_and_in_order():
    md = render_migration_markdown(_report())
    for section in SECTIONS:
        assert md.count("\n" + section + "\n") == 1, section
    assert _positions(md) == sorted(_positions(md))


def test_the_verdict_and_its_reason_come_first():
    md = render_migration_markdown(_report())
    body = md[md.index("## Verdict") :]
    assert "Do not move" in body.splitlines()[2]
    # The one-line reason sits right under the headline, before any table.
    assert body.index("severity high or above") < body.index("## Pass rates")
    assert md.index("## Verdict") < md.index("## Pass rates")


def test_the_rule_is_written_out_for_the_reader():
    md = render_migration_markdown(_report())
    assert "a confirmed regression on a case at severity **high** or above blocks" in md
    assert "**5%**" in md and "**p < 0.05**" in md
    assert "Cost is not part of this rule." in md


def test_pass_rates_carry_their_confidence_intervals():
    report = _report()
    md = render_migration_markdown(report)
    f = report.from_side
    assert f"{f.pass_rate:.0%} ({f.ci_low:.0%}–{f.ci_high:.0%})" in md
    assert "All trials pooled" in md


def test_what_got_worse_shows_the_prompt_and_both_responses():
    md = render_migration_markdown(_report())
    worse = md[md.index("## What got worse") : md.index("## What got better")]
    assert "`worse`" in worse
    assert "the question for worse" in worse
    assert "old-model: answer to worse" in worse
    assert "new-model: answer to worse" in worse
    assert "new-model got worse wrong" in worse


def test_what_got_better_is_its_own_section():
    md = render_migration_markdown(_report())
    better = md[md.index("## What got better") : md.index("## Flaky cases")]
    assert "`better`" in better
    assert "0/3 → 3/3" in better


def test_flaky_cases_are_named_as_flaky_not_as_regressions():
    md = render_migration_markdown(_report())
    flaky = md[md.index("## Flaky cases") : md.index("## Cost")]
    assert "`wobbly`" in flaky
    assert "flaky, not regressions" in flaky
    assert "3/3" in flaky and "2/3" in flaky
    # And it is not in the regression section.
    assert "wobbly" not in md[md.index("## What got worse") : md.index("## What got better")]


def test_empty_sections_say_so_rather_than_disappearing():
    cases = [_case("ok")]
    report = analyze_migration(cases, _side("a", {"ok": 3}), _side("b", {"ok": 3}))
    md = render_migration_markdown(report)
    assert _positions(md) == sorted(_positions(md))
    assert "No case passed on the old model and failed on the new one" in md
    assert "No case failed on the old model and passed on the new one" in md
    assert "No case gave both a pass and a fail" in md


def test_an_unpriced_model_reports_not_known_rather_than_a_number():
    cases = [_case("ok")]
    report = analyze_migration(
        cases,
        _side("claude-sonnet-5-5", {"ok": 3}, input_tokens=1_000_000, output_tokens=0),
        _side("qwen3-32b", {"ok": 3}, input_tokens=1_000_000, output_tokens=0),
    )
    cost = render_migration_markdown(report)
    cost = cost[cost.index("## Cost") : cost.index("## What this test could not cover")]
    assert "**The cost difference is not known.**" in cost
    assert "not known" in cost
    assert "$2.0000" in cost  # the priced side is still shown
    assert "does not put a number on the saving" in cost
    assert "Nothing here says the new model is cheaper or dearer." in cost
    # No difference is stated, in dollars or per cent.
    assert " less (" not in cost and " more (" not in cost
    assert "%" not in cost


def test_a_priced_pair_states_the_difference_without_forecasting():
    cases = [_case("ok")]
    report = analyze_migration(
        cases,
        _side("claude-sonnet-5-5", {"ok": 3}, input_tokens=1_000_000, output_tokens=0),
        _side("claude-haiku-5-5", {"ok": 3}, input_tokens=1_000_000, output_tokens=0),
    )
    md = render_migration_markdown(report)
    assert "$2.0000" in md and "$0.1000" in md
    assert "cost $1.9000 less (-95%)" in md
    assert "not a forecast of your bill" in md


def test_the_limits_section_is_always_present_and_never_empty():
    for report in (_report(), analyze_migration([_case("ok")], _side("a", {"ok": 3}), _side("b", {"ok": 3}))):
        md = render_migration_markdown(report)
        limits = md[md.index("## What this test could not cover") :]
        assert report.limits
        assert all(limit.split("**")[1] for limit in report.limits)
        assert "**Coverage.**" in limits
        assert "**Trials.**" in limits
        assert "**The judge is a model.**" in limits
        assert "**Same prompt both sides.**" in limits


def test_tables_stay_narrow_enough_to_read_on_a_phone():
    md = render_migration_markdown(_report())
    for line in md.splitlines():
        if line.startswith("|"):
            assert line.count("|") <= 5, line


def test_json_report_round_trips_and_lists_the_case_groups():
    report = _report()
    data = json.loads(render_migration_json(report))
    assert data["summary"] == {
        "decision": "do_not_move",
        "regressions": ["worse"],
        "improvements": ["better"],
        "flaky": ["wobbly"],
        "unchanged": 1,
    }
    assert data["report_type"] == "model_migration"
    assert len(data["cases"]) == 4
    assert data["verdict"]["thresholds"]["max_pass_rate_drop"] == 0.05
    reloaded = MigrationReport(**{k: v for k, v in data.items() if k != "summary"})
    assert reloaded.verdict.decision == "do_not_move"
    assert [c.case_id for c in reloaded.regressions] == ["worse"]
