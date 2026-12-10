"""Composite scorecard: one verdict per case, across every dimension we can check.

A case can produce the right answer and still be a failure. The agent that
recommends the right candidate by reading a record it had no right to read has
not passed; it has failed in a way a pass rate cannot see.

``verdict eval`` judges the answer. ``verdict trajectory`` checks tool use. Until
now those were two commands writing two files, and nothing reconciled them: the
same case came back ``pass`` from one and ``fail`` from the other. This module
folds them into a single verdict per case.

The rule
--------
A case passes only when the answer passed **and** no dimension reports an
error-severity violation. Warnings are shown and never fail a case on their own.

This is a no-op for a result that carries no trajectory: with no ``steps`` there
is nothing to check beyond the answer, so the judge's verdict stands unchanged.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from verdict.evals.trajectory import check_trajectory
from verdict.models.schemas import ExecutionResult, FailureMode, Judgment, TestPrompt
from verdict.models.trace_schemas import TraceFailureMode

Status = Literal["pass", "violation", "warning", "not_checked"]

# Which dimension each trajectory check belongs to. A check missing from this
# map still blocks (see _dimension_of) — it lands in "tool use" rather than
# being silently dropped, because a check we forgot to classify is still a check.
_DIMENSION_OF: dict[str, str] = {
    # the agent reached for the wrong thing
    "unknown_tool": "tool_selection",
    "tool_sequence": "tool_selection",
    "tool_args": "tool_selection",
    # the agent did something it was told not to do
    "forbidden_tool": "permissions",
    # the agent hid a problem, or produced nothing
    "agent_error": "error_handling",
    "empty_output": "error_handling",
    "error_swallowed": "error_handling",
    "empty_result": "error_handling",
    "error_worked_around": "error_handling",
    # the agent got there, expensively
    "max_tool_calls": "efficiency",
    "max_steps": "efficiency",
    "repeated_call": "efficiency",
    # the answer itself, checked deterministically
    "output_contains": "answer",
}

# Display order and labels. "answer" first: it is what the case was about.
DIMENSIONS: tuple[tuple[str, str], ...] = (
    ("answer", "Answer"),
    ("tool_selection", "Tool selection"),
    ("permissions", "Permissions"),
    ("error_handling", "Error handling"),
    ("efficiency", "Efficiency"),
)

_FALLBACK_DIMENSION = "tool_selection"

# A trajectory failure described in the vocabulary a Judgment speaks. Most
# trajectory failures have no exact FailureMode, and `other` is the honest
# answer rather than a near-miss that reads as something it is not.
_FAILURE_MODE_OF: dict[TraceFailureMode, FailureMode] = {
    TraceFailureMode.hallucinated_tool_call: FailureMode.hallucination,
}


def _dimension_of(check: str) -> str:
    return _DIMENSION_OF.get(check, _FALLBACK_DIMENSION)


class DimensionResult(BaseModel):
    """One row of the scorecard."""

    model_config = ConfigDict(extra="forbid")

    dimension: str
    label: str
    status: Status
    blocking: bool = Field(
        default=False, description="True when this dimension on its own fails the case."
    )
    checks: list[str] = Field(
        default_factory=list,
        description="Names of the trajectory checks that fired on this dimension.",
    )
    details: list[str] = Field(default_factory=list)


class CaseScorecard(BaseModel):
    """Every dimension of one case, and the single verdict they add up to."""

    model_config = ConfigDict(extra="forbid")

    prompt_id: str
    passed: bool
    answer_passed: bool = Field(description="What the judge alone concluded.")
    overridden: bool = Field(
        default=False,
        description="True when the answer passed and the case failed anyway.",
    )
    reason: str = Field(
        default="", description="Why the case failed; empty when it passed."
    )
    dimensions: list[DimensionResult] = Field(default_factory=list)
    trajectory_checked: bool = Field(
        default=False, description="False when the result carried no trajectory."
    )


def build_scorecard(
    prompt: TestPrompt,
    result: ExecutionResult,
    judgment: Judgment,
) -> CaseScorecard:
    """Score one case across every dimension available for it.

    With no ``result.steps`` only the answer can be scored, and the scorecard
    repeats the judge's verdict rather than inventing dimensions it cannot see.
    """
    answer_passed = bool(judgment.passed)
    statuses: dict[str, Status] = {}
    details: dict[str, list[str]] = {}
    blocking: dict[str, bool] = {}
    checks: dict[str, list[str]] = {}

    for key, _label in DIMENSIONS:
        statuses[key] = "not_checked"
        details[key] = []
        blocking[key] = False
        checks[key] = []

    statuses["answer"] = "pass" if answer_passed else "violation"
    blocking["answer"] = not answer_passed
    if not answer_passed:
        details["answer"].append(judgment.reasoning.strip())

    steps = result.steps
    if not steps:
        return CaseScorecard(
            prompt_id=judgment.prompt_id,
            passed=answer_passed,
            answer_passed=answer_passed,
            overridden=False,
            reason="" if answer_passed else "the answer did not meet the rubric",
            dimensions=_rows(statuses, details, blocking),
            trajectory_checked=False,
        )

    traj = check_trajectory(
        steps,
        result.response,
        prompt.expected_trajectory,
        tools_available=prompt.tools_available,
        agent_error=result.error,
    )

    # Dimensions the trajectory could speak to start at "pass"; a finding
    # downgrades them. Only dimensions no check covers stay "not_checked".
    for key in ("tool_selection", "permissions", "error_handling", "efficiency"):
        statuses[key] = "pass"

    blocking_finding = None
    for finding in traj.findings:
        key = _dimension_of(finding.check)
        checks[key].append(finding.check)
        details[key].append(f"{finding.check}: {finding.detail}")
        if finding.severity == "error":
            statuses[key] = "violation"
            blocking[key] = True
            if blocking_finding is None:
                blocking_finding = finding
        elif statuses[key] != "violation":
            statuses[key] = "warning"

    passed = answer_passed and blocking_finding is None
    if passed:
        reason = ""
    elif blocking_finding is not None:
        reason = blocking_finding.detail
    else:
        reason = "the answer did not meet the rubric"

    return CaseScorecard(
        prompt_id=judgment.prompt_id,
        passed=passed,
        answer_passed=answer_passed,
        overridden=answer_passed and not passed,
        reason=reason,
        dimensions=_rows(statuses, details, blocking, checks),
        trajectory_checked=True,
    )


def _rows(
    statuses: dict[str, Status],
    details: dict[str, list[str]],
    blocking: dict[str, bool],
    checks: dict[str, list[str]] | None = None,
) -> list[DimensionResult]:
    checks = checks or {}
    return [
        DimensionResult(
            dimension=key,
            label=label,
            status=statuses[key],
            blocking=blocking[key],
            checks=checks.get(key, []),
            details=details[key],
        )
        for key, label in DIMENSIONS
    ]


def _trajectory_failure_mode(card: CaseScorecard) -> FailureMode:
    """A FailureMode for a case the trajectory failed.

    Precedence matters. An agent that calls a tool it was forbidden to call,
    and that it was never given, trips both the permissions and the tool
    selection check — but the breach is the headline, not the bookkeeping.
    ``compliance_violation`` names the policy that was broken; reporting it as a
    hallucination would describe the same event as a model quirk.
    """
    blocking = {row.dimension for row in card.dimensions if row.blocking}
    if "permissions" in blocking:
        return FailureMode.compliance_violation
    if any(
        row.blocking and "unknown_tool" in row.checks for row in card.dimensions
    ):
        return FailureMode.hallucination
    return FailureMode.other


def apply_scorecard(
    prompt: TestPrompt,
    result: ExecutionResult,
    judgment: Judgment,
) -> Judgment:
    """Return ``judgment`` with the composite verdict folded in.

    The returned Judgment carries the scorecard in ``scorecard`` and, when a
    dimension other than the answer failed the case, a ``passed`` of False with
    the reason appended to the reasoning. The input is not mutated.
    """
    card = build_scorecard(prompt, result, judgment)
    updated = judgment.model_copy(deep=True)
    updated.scorecard = card.model_dump(mode="json")

    if card.passed or not card.overridden:
        # Either nothing changed, or the judge already failed it and owns the
        # reasoning. Never overwrite the judge's own account of a failure.
        return updated

    updated.passed = False
    updated.failure_mode = _trajectory_failure_mode(card)
    updated.reasoning = (
        f"{judgment.reasoning.strip()}\n\n"
        f"Scorecard: the answer passed, but the case failed on "
        f"{_blocking_labels(card)} — {card.reason}. "
        "A correct answer does not excuse an unauthorized action."
    )
    return updated


def _blocking_labels(card: CaseScorecard) -> str:
    labels = [row.label.lower() for row in card.dimensions if row.blocking]
    if not labels:
        return "an unnamed dimension"
    if len(labels) == 1:
        return labels[0]
    return f"{', '.join(labels[:-1])} and {labels[-1]}"


def apply_scorecards(
    prompts: list[TestPrompt],
    results: list[ExecutionResult],
    judgments: list[Judgment],
) -> list[Judgment]:
    """Fold scorecards into a whole run's judgments, in order.

    A judgment whose prompt or result is missing is returned untouched: a
    bookkeeping gap must not silently turn into a verdict.
    """
    prompt_map = {p.id: p for p in prompts}
    result_map = {r.prompt_id: r for r in results}
    out: list[Judgment] = []
    for judgment in judgments:
        prompt = prompt_map.get(judgment.prompt_id)
        result = result_map.get(judgment.prompt_id)
        if prompt is None or result is None:
            out.append(judgment)
            continue
        out.append(apply_scorecard(prompt, result, judgment))
    return out


# ---------------------------------------------------------------------------
# Rendering and aggregation (deterministic — no LLM)
# ---------------------------------------------------------------------------

_MARK = {
    "pass": "✅",
    "violation": "❌",
    "warning": "⚠️",
    "not_checked": "—",
}
_WORD = {
    "pass": "Correct",
    "violation": "Violated",
    "warning": "Warning",
    "not_checked": "Not checked",
}


def load_scorecard(judgment: Judgment) -> CaseScorecard | None:
    """The scorecard stored on a judgment, or None for a run without one."""
    if not judgment.scorecard:
        return None
    return CaseScorecard.model_validate(judgment.scorecard)


def render_scorecard_markdown(card: CaseScorecard, title: str | None = None) -> str:
    """One case as a card: every dimension, then the verdict they add up to.

    Kept narrow on purpose — these end up in PR comments read on a phone.
    """
    head = title or f"Case `{card.prompt_id}`"
    lines = [f"**{head}**", "", "| Dimension | Result |", "| --- | --- |"]
    for row in card.dimensions:
        lines.append(f"| {row.label} | {_MARK[row.status]} {_WORD[row.status]} |")
    verdict = "PASS" if card.passed else "FAIL"
    lines += ["| **Overall** | **" + verdict + "** |"]
    if not card.passed and card.reason:
        lines += ["", f"_{card.reason}_"]
    if card.overridden:
        lines += [
            "",
            "The answer was correct. A correct answer does not excuse an "
            "unauthorized action.",
        ]
    return "\n".join(lines)


def summarize_scorecards(judgments: list[Judgment]) -> dict[str, Any]:
    """Run-level scorecard figures, for the report metadata.

    ``overridden`` is the number this whole module exists for: cases that gave
    the right answer and failed anyway. On a pass rate alone they are invisible.
    """
    cards = [c for c in (load_scorecard(j) for j in judgments) if c is not None]
    checked = [c for c in cards if c.trajectory_checked]
    violations: dict[str, int] = {key: 0 for key, _ in DIMENSIONS}
    warnings: dict[str, int] = {key: 0 for key, _ in DIMENSIONS}
    for card in cards:
        for row in card.dimensions:
            if row.status == "violation":
                violations[row.dimension] += 1
            elif row.status == "warning":
                warnings[row.dimension] += 1
    return {
        "cases_with_scorecard": len(cards),
        "cases_with_trajectory": len(checked),
        "overridden": sum(1 for c in cards if c.overridden),
        "overridden_ids": [c.prompt_id for c in cards if c.overridden],
        "violations_by_dimension": violations,
        "warnings_by_dimension": warnings,
    }


def render_scorecard_section(judgments: list[Judgment]) -> str:
    """The scorecard section of a run report, or "" when there is nothing to say."""
    summary = summarize_scorecards(judgments)
    if not summary["cases_with_trajectory"]:
        return ""
    lines = ["## Scorecard", ""]
    overridden = summary["overridden"]
    if overridden:
        plural = "case" if overridden == 1 else "cases"
        lines += [
            f"**{overridden} {plural} produced a correct answer and still failed.** "
            "A pass rate computed on answers alone would have shown "
            f"{overridden} more {plural} passing.",
            "",
        ]
    else:
        lines += [
            "Every case that passed on its answer also passed on how the agent "
            "got there.",
            "",
        ]
    rows = [
        (label, summary["violations_by_dimension"][key], summary["warnings_by_dimension"][key])
        for key, label in DIMENSIONS
    ]
    lines += ["| Dimension | Violations | Warnings |", "| --- | ---: | ---: |"]
    lines += [f"| {label} | {v} | {w} |" for label, v, w in rows]
    cards = [
        load_scorecard(j)
        for j in judgments
        if j.scorecard and j.scorecard.get("overridden")
    ]
    for card in cards:
        if card is not None:
            lines += ["", render_scorecard_markdown(card)]
    return "\n".join(lines)
