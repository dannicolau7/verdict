"""`verdict migrate`: the same suite on two models, case by case, with one verdict.

Everything here is pure — it takes judged outcomes and returns a report — so the
classification, the statistics and the verdict rule are tested without a network
call or an API key. The orchestration lives in ``verdict.migration.runner``.

The sampling unit is the **case**, not the trial
---------------------------------------------------
Each case runs ``--trials`` times per model. Trials of one case are not
independent observations: they are repeats of the same question, so pooling them
and testing on the pool would overstate how much evidence there is. The headline
pass rate, the significance test and the difference CI therefore use one outcome
per case — the majority of its trials — and the trials are what de-noise that
outcome. The pooled across-all-trials rate is reported too, labelled as such,
because it is the number people expect to see.

Case classification
-------------------
With all trials passing or all failing on both sides, the four states are exact:
unchanged pass, unchanged fail, regression, improvement. If either side both
passed and failed the same case, the case is **flaky** and is reported as flaky,
never as a regression: a case that passed 2 of 3 times on both models has not
changed. A flaky case still counts in the majority outcome, so a 3/3 → 1/3 drop
still moves the pass rate and the significance test; it is simply not presented
as a confirmed per-case regression.

The verdict rule
----------------
``decide()`` turns the numbers into one of three conclusions. Every threshold is
a field of ``MigrationThresholds`` with a default taken from what `verdict diff`
already gates on, so a reviewer can disagree with a number without reading the
implementation. See ``docs/model_migration.md`` for the reasoning behind each.

    do_not_move        a regression on a case at or above ``block_on_severity``,
                       or a drop of at least ``max_pass_rate_drop`` that is
                       significant at ``significance``.
    move_with_caveats  anything else worth naming: a lesser regression, a large
                       but unproven drop, a case that became flaky, too few
                       cases to detect the drop the thresholds allow, or runs
                       that errored.
    safe_to_move       no regression and nothing to name.

Cost is deliberately not part of the decision: the decision is about behaviour.
An unpriced model makes the cost difference unknown, which the report states
plainly in its own section and in the limits, rather than implying a saving.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from verdict.ci.diff import Outcome
from verdict.costs.calculator import compute_cost
from verdict.costs.pricing import is_priced
from verdict.models.schemas import TestPrompt
from verdict.stats.nondeterminism import is_flaky, min_detectable_drop, pass_at_k, pass_hat_k
from verdict.stats.proportions import bootstrap_diff, fisher_exact, wilson_interval

CaseStatus = Literal["unchanged_pass", "unchanged_fail", "regression", "improvement", "flaky"]
Decision = Literal["safe_to_move", "move_with_caveats", "do_not_move"]
Severity = Literal["low", "medium", "high", "critical"]

_SEVERITY_RANK: dict[str, int] = {"low": 0, "medium": 1, "high": 2, "critical": 3}


# ---------------------------------------------------------------------------
# Thresholds — the whole verdict rule is these five numbers
# ---------------------------------------------------------------------------


class MigrationThresholds(BaseModel):
    """The numbers the verdict rule uses. Defaults match `verdict diff`'s gate."""

    model_config = ConfigDict(extra="forbid")

    max_pass_rate_drop: float = Field(
        default=0.05,
        ge=0.0,
        le=1.0,
        description="A case-level pass-rate drop of at least this much is a real "
        "regression when it is also significant (same default as diff's gate).",
    )
    significance: float = Field(
        default=0.05,
        gt=0.0,
        le=1.0,
        description="Fisher's exact (or bootstrap) p below this counts as significant.",
    )
    block_on_severity: Literal["critical", "high", "medium", "low", "none"] = Field(
        default="high",
        description="One confirmed regression on a case at or above this severity "
        "blocks the move whatever the aggregate says. 'none' disables the rule.",
    )
    max_error_rate: float = Field(
        default=0.05,
        ge=0.0,
        le=1.0,
        description="More than this share of runs erroring or going unjudged on "
        "either side makes the comparison worth a caveat.",
    )
    power: float = Field(
        default=0.8,
        gt=0.0,
        lt=1.0,
        description="Power used to work out the smallest drop this many cases could detect.",
    )


# ---------------------------------------------------------------------------
# Input to the analysis — one judged side
# ---------------------------------------------------------------------------


class SideRun(BaseModel):
    """One model's judged run of the suite, plus what it cost in tokens."""

    model_config = ConfigDict(extra="forbid")

    model: str = Field(..., description="Model id as the endpoint names it.")
    adapter: str = Field(default="", description="Adapter name that ran it.")
    endpoint: str | None = Field(
        default=None, description="Endpoint root for an open model (credentials removed)."
    )
    outcomes: list[Outcome] = Field(default_factory=list, description="One per case per trial.")
    responses: dict[str, list[str]] = Field(
        default_factory=dict, description="case_id -> the response of each trial, in run order."
    )
    input_tokens: int = 0
    output_tokens: int = 0
    usage_reported: bool = Field(
        default=True,
        description="False when any run reported no token usage; the cost is then unknown "
        "even for a model with a price.",
    )


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------


class CostSide(BaseModel):
    """What one model spent. ``cost_usd`` is None when it cannot be known."""

    model_config = ConfigDict(extra="forbid")

    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float | None = None
    cost_per_case_usd: float | None = None
    cost_known: bool = False
    reason_unknown: str | None = None


class CostComparison(BaseModel):
    model_config = ConfigDict(extra="forbid")

    from_side: CostSide
    to_side: CostSide
    delta_usd: float | None = None
    delta_pct: float | None = None
    known: bool = False
    unpriced_models: list[str] = Field(default_factory=list)


class CaseVerdict(BaseModel):
    """One case on both models."""

    model_config = ConfigDict(extra="forbid")

    case_id: str
    prompt: str
    category: str = "correctness"
    severity: str = "medium"
    trials: int = 0
    from_passed: int = 0
    to_passed: int = 0
    from_rate: float = 0.0
    to_rate: float = 0.0
    delta: float = 0.0
    p_value: float | None = Field(
        default=None,
        description="Fisher's exact across this case's trials. Informational only: with "
        "a handful of trials it is almost never significant on its own.",
    )
    status: CaseStatus = "unchanged_pass"
    from_flaky: bool = False
    to_flaky: bool = False
    flaky_on: Literal["from", "to", "both"] | None = None
    from_response: str | None = Field(
        default=None, description="A response from the old model: the first failing trial, else the first."
    )
    to_response: str | None = Field(
        default=None, description="A response from the new model, chosen the same way."
    )
    why: list[str] = Field(
        default_factory=list, description="Up to 3 distinct judge reasons from the failing side."
    )
    expected_behavior: str = ""


class SideSummary(BaseModel):
    """One model's numbers."""

    model_config = ConfigDict(extra="forbid")

    model: str
    adapter: str = ""
    endpoint: str | None = None
    n_cases: int = 0
    cases_passed: int = Field(default=0, description="Cases whose majority of trials passed.")
    pass_rate: float = Field(default=0.0, description="Case-level: cases_passed / n_cases.")
    ci_low: float = 0.0
    ci_high: float = 1.0
    n_runs: int = 0
    runs_passed: int = 0
    trial_pass_rate: float = Field(
        default=0.0, description="Pooled over every trial. Reported, never tested on."
    )
    flaky_cases: int = 0
    pass_at_k: dict[str, float] = Field(default_factory=dict)
    pass_hat_k: dict[str, float] = Field(default_factory=dict)
    errors: int = 0
    judge_errors: int = 0
    mean_latency_ms: float | None = None


class MigrationVerdict(BaseModel):
    """The conclusion, the one-line reason, and everything it rests on."""

    model_config = ConfigDict(extra="forbid")

    decision: Decision
    reason: str
    blockers: list[str] = Field(default_factory=list)
    caveats: list[str] = Field(default_factory=list)
    thresholds: MigrationThresholds = Field(default_factory=MigrationThresholds)


class MigrationReport(BaseModel):
    """The deliverable: one suite, two models, one verdict.

    A new model, so nothing stored by an earlier version of Verdict changes shape.
    Every field other than the two sides and the verdict has a default, so a report
    written by an older version of this model still loads.
    """

    model_config = ConfigDict(extra="forbid")

    report_type: Literal["model_migration"] = "model_migration"
    report_version: int = Field(default=1, description="Bumped only on a breaking change.")
    run_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))
    verdict_version: str | None = None

    from_side: SideSummary
    to_side: SideSummary
    verdict: MigrationVerdict

    n_cases: int = 0
    trials: int = 0
    suite_source: str = Field(
        default="generated", description="'generated' or 'file:<path>' — both sides ran it."
    )
    judge_model: str | None = None

    delta: float = Field(default=0.0, description="to_side.pass_rate - from_side.pass_rate.")
    p_value: float = 1.0
    delta_ci_low: float | None = None
    delta_ci_high: float | None = None
    stats_method: Literal["fisher", "bootstrap"] = "fisher"
    stats_seed: int | None = None
    min_detectable_drop: float | None = None

    cases: list[CaseVerdict] = Field(default_factory=list)
    cost: CostComparison | None = None
    limits: list[str] = Field(default_factory=list)

    @property
    def regressions(self) -> list[CaseVerdict]:
        return [c for c in self.cases if c.status == "regression"]

    @property
    def improvements(self) -> list[CaseVerdict]:
        return [c for c in self.cases if c.status == "improvement"]

    @property
    def flaky(self) -> list[CaseVerdict]:
        return [c for c in self.cases if c.status == "flaky"]

    @property
    def unchanged(self) -> int:
        return sum(1 for c in self.cases if c.status.startswith("unchanged"))


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------


def classify_case(from_passed: int, to_passed: int, trials: int) -> tuple[CaseStatus, str | None]:
    """Classify one case from its pass counts. Returns (status, flaky_on).

    A case that both passed and failed on either model is flaky, and flaky wins:
    with three trials, 2/3 on both sides is not a regression. Only a case that was
    all-pass on one model and all-fail on the other is called a regression or an
    improvement.
    """
    if trials <= 0:
        return "unchanged_fail", None
    from_flaky = is_flaky(trials, from_passed)
    to_flaky = is_flaky(trials, to_passed)
    if from_flaky or to_flaky:
        side = "both" if from_flaky and to_flaky else ("from" if from_flaky else "to")
        return "flaky", side
    if from_passed == trials and to_passed == trials:
        return "unchanged_pass", None
    if from_passed == 0 and to_passed == 0:
        return "unchanged_fail", None
    if from_passed == trials and to_passed == 0:
        return "regression", None
    return "improvement", None


def _majority_passed(passed: int, trials: int) -> bool:
    """One outcome per case: did more than half its trials pass?

    With an even number of trials a tie counts as a failure — the conservative
    reading, and the one a buyer would want.
    """
    return trials > 0 and passed * 2 > trials


def _pick_response(responses: list[str], outcomes: list[Outcome]) -> str | None:
    """A response to show: the first failing trial's, else the first trial's."""
    if not responses:
        return None
    for o in outcomes:
        if not o.passed and 0 <= o.run < len(responses):
            return responses[o.run]
    return responses[0]


def _reasons(outcomes: list[Outcome], limit: int = 3) -> list[str]:
    out: list[str] = []
    for o in outcomes:
        if o.passed:
            continue
        why = o.error or o.reasoning
        if why and why not in out:
            out.append(why)
        if len(out) == limit:
            break
    return out


# ---------------------------------------------------------------------------
# Cost
# ---------------------------------------------------------------------------


def _cost_side(side: SideRun, n_cases: int) -> CostSide:
    usage = {"input_tokens": side.input_tokens, "output_tokens": side.output_tokens}
    cost = compute_cost(usage, side.model) if side.usage_reported else None
    reason: str | None = None
    if not side.usage_reported:
        reason = f"`{side.model}` did not report token usage for every run"
    elif cost is None:
        reason = (
            f"`{side.model}` has no entry in Verdict's pricing table — an open model's "
            "price depends on where it runs"
        )
    return CostSide(
        model=side.model,
        input_tokens=side.input_tokens,
        output_tokens=side.output_tokens,
        cost_usd=cost,
        cost_per_case_usd=round(cost / n_cases, 8) if cost is not None and n_cases else None,
        cost_known=cost is not None,
        reason_unknown=reason,
    )


def compare_cost(from_side: SideRun, to_side: SideRun, n_cases: int) -> CostComparison:
    """Per-model cost for this run, or a statement that it is not known.

    Never returns a number for an unpriced model: a migration pitched on saving
    money must not report an unknown cost as a saving.
    """
    a, b = _cost_side(from_side, n_cases), _cost_side(to_side, n_cases)
    known = a.cost_known and b.cost_known
    delta: float | None = None
    pct: float | None = None
    if known and a.cost_usd is not None and b.cost_usd is not None:
        delta = round(b.cost_usd - a.cost_usd, 8)
        if a.cost_usd:
            pct = delta / a.cost_usd
    # Only models the pricing table does not cover; a model whose usage went
    # unreported is not "unpriced", and its own reason says what happened.
    unpriced = sorted({s.model for s in (a, b) if not is_priced(s.model)})
    return CostComparison(
        from_side=a, to_side=b, delta_usd=delta, delta_pct=pct, known=known, unpriced_models=unpriced
    )


# ---------------------------------------------------------------------------
# The verdict rule
# ---------------------------------------------------------------------------


def _blocking_severity(severity: str, block_on: str) -> bool:
    if block_on == "none":
        return False
    return _SEVERITY_RANK.get(severity, 0) >= _SEVERITY_RANK.get(block_on, 2)


def _pts(x: float) -> str:
    return f"{x * 100:+.1f} pts"


def decide(
    cases: list[CaseVerdict],
    from_side: SideSummary,
    to_side: SideSummary,
    delta: float,
    p_value: float,
    mdd: float | None,
    thresholds: MigrationThresholds,
) -> MigrationVerdict:
    """Apply the rule in this module's docstring. Pure, and the only place it lives."""
    t = thresholds
    regressions = [c for c in cases if c.status == "regression"]
    severe = [c for c in regressions if _blocking_severity(c.severity, t.block_on_severity)]
    blocked_ids = {c.case_id for c in severe}
    lesser = [c for c in regressions if c.case_id not in blocked_ids]
    newly_flaky = [c for c in cases if c.status == "flaky" and c.to_flaky and not c.from_flaky]
    big_drop = delta <= -t.max_pass_rate_drop
    significant = p_value < t.significance

    blockers: list[str] = []
    if severe:
        names = ", ".join(f"`{c.case_id}` ({c.severity})" for c in severe[:5])
        more = f" and {len(severe) - 5} more" if len(severe) > 5 else ""
        blockers.append(
            f"{len(severe)} case(s) at severity {t.block_on_severity} or above passed on "
            f"`{from_side.model}` every trial and failed on `{to_side.model}` every trial: "
            f"{names}{more}"
        )
    if big_drop and significant:
        blockers.append(
            f"pass rate fell {_pts(delta)} ({from_side.pass_rate:.0%} → {to_side.pass_rate:.0%}), "
            f"p={p_value:.3g} < {t.significance:g}: more than the {t.max_pass_rate_drop:.0%} "
            "this report treats as noise, and unlikely to be chance"
        )

    caveats: list[str] = []
    if lesser:
        caveats.append(
            f"{len(lesser)} case(s) below severity {t.block_on_severity} regressed: "
            + ", ".join(f"`{c.case_id}` ({c.severity})" for c in lesser[:5])
        )
    if big_drop and not significant:
        caveats.append(
            f"pass rate fell {_pts(delta)} but p={p_value:.3g} ≥ {t.significance:g}: a drop this "
            "large could be real, and this suite is too small to tell"
        )
    if newly_flaky:
        caveats.append(
            f"{len(newly_flaky)} case(s) are stable on `{from_side.model}` and flaky on "
            f"`{to_side.model}`: " + ", ".join(f"`{c.case_id}`" for c in newly_flaky[:5])
        )
    if mdd is None or mdd > t.max_pass_rate_drop:
        reach = "no drop at all" if mdd is None else f"only drops of {mdd:.0%} or more"
        caveats.append(
            f"underpowered: {from_side.n_cases} cases can detect {reach} at {t.power:.0%} "
            f"power, but the rule above treats a {t.max_pass_rate_drop:.0%} drop as real. "
            '"No significant difference" here is not evidence of no difference — add cases '
            "(see `verdict sample-size`)"
        )
    for label, side in (("old", from_side), ("new", to_side)):
        broken = side.errors + side.judge_errors
        if side.n_runs and broken / side.n_runs > t.max_error_rate:
            caveats.append(
                f"{broken} of {side.n_runs} runs on the {label} model (`{side.model}`) errored "
                f"or could not be judged (more than {t.max_error_rate:.0%}): the comparison is "
                "weaker than it looks"
            )

    if blockers:
        decision: Decision = "do_not_move"
        reason = blockers[0]
    elif caveats:
        decision = "move_with_caveats"
        reason = (
            f"no blocking regression — pass rate {from_side.pass_rate:.0%} → "
            f"{to_side.pass_rate:.0%} ({_pts(delta)}, p={p_value:.3g}) — but "
            f"{len(caveats)} caveat(s) below"
        )
    else:
        decision = "safe_to_move"
        reason = (
            f"no case got worse and the pass rate held: {from_side.pass_rate:.0%} → "
            f"{to_side.pass_rate:.0%} ({_pts(delta)}, p={p_value:.3g})"
        )
    return MigrationVerdict(
        decision=decision, reason=reason, blockers=blockers, caveats=caveats, thresholds=t
    )


# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------


def _summary(side: SideRun, cases: list[TestPrompt], per_case: list[tuple[int, int]]) -> SideSummary:
    """per_case: (passed, trials) per case, in ``cases`` order."""
    n_cases = len(cases)
    cases_passed = sum(1 for p, t in per_case if _majority_passed(p, t))
    lo, hi = wilson_interval(cases_passed, n_cases)
    n_runs = len(side.outcomes)
    runs_passed = sum(1 for o in side.outcomes if o.passed)
    ks = sorted({t for _, t in per_case if t >= 1})
    at_k: dict[str, float] = {}
    hat_k: dict[str, float] = {}
    for k in ks:
        usable = [(p, t) for p, t in per_case if t >= k]
        if usable:
            at_k[str(k)] = sum(pass_at_k(t, p, k) for p, t in usable) / len(usable)
            hat_k[str(k)] = sum(pass_hat_k(t, p, k) for p, t in usable) / len(usable)
    return SideSummary(
        model=side.model,
        adapter=side.adapter,
        endpoint=side.endpoint,
        n_cases=n_cases,
        cases_passed=cases_passed,
        pass_rate=cases_passed / n_cases if n_cases else 0.0,
        ci_low=lo,
        ci_high=hi,
        n_runs=n_runs,
        runs_passed=runs_passed,
        trial_pass_rate=runs_passed / n_runs if n_runs else 0.0,
        flaky_cases=sum(1 for p, t in per_case if is_flaky(t, p)),
        pass_at_k=at_k,
        pass_hat_k=hat_k,
        errors=sum(1 for o in side.outcomes if o.error),
        judge_errors=sum(1 for o in side.outcomes if o.judge_error),
        mean_latency_ms=(
            sum(o.latency_ms for o in side.outcomes) / n_runs if n_runs else None
        ),
    )


def _limits(
    report_cases: list[CaseVerdict],
    trials: int,
    suite_source: str,
    judge_model: str | None,
    cost: CostComparison,
    mdd: float | None,
) -> list[str]:
    """What this test could not cover. Always non-empty: every eval has limits."""
    categories = sorted({c.category for c in report_cases})
    limits = [
        f"**Coverage.** {len(report_cases)} cases across {', '.join(categories) or 'no'} "
        f"categories, from {'a suite you supplied' if suite_source.startswith('file:') else 'a generated suite'}. "
        "Anything your users do that is not in those cases was not tested: long "
        "conversations, your real traffic mix, tool and API failures, other languages, "
        "and load.",
        f"**Trials.** {trials} trial(s) per case per model. A model that fails one "
        f"request in {max(trials * 4, 20)} can pass every trial here.",
        "**The judge is a model.** Pass and fail come from an LLM judge reading each "
        "response against the case's expected behaviour, so the judge has its own error "
        "rate. `verdict calibrate` measures it against human labels; until you have run "
        "that on this suite, treat the pass rates as the judge's opinion, consistently "
        "applied to both models.",
        "**Same prompt both sides.** Each model saw the suite unchanged. A model that "
        "does worse here might do better with a prompt written for it, and this report "
        "does not test that.",
    ]
    if judge_model:
        limits.append(
            f"**One judge.** All judging used `{judge_model}`, which is fair between the "
            "two models but inherits that model's blind spots."
        )
    if not cost.known:
        limits.append(
            "**Cost.** Not comparable here — see the cost section. This report says nothing "
            "about serving cost, latency under load, or the cost of running the new model "
            "yourself."
        )
    if mdd is None:
        limits.append(
            "**Statistical power.** This suite is too small to detect any pass-rate drop at "
            "the usual confidence. Treat the aggregate as a description of these cases, not "
            "as a measurement of the models."
        )
    return limits


def analyze_migration(
    cases: list[TestPrompt],
    from_side: SideRun,
    to_side: SideRun,
    thresholds: MigrationThresholds | None = None,
    *,
    stats_method: Literal["fisher", "bootstrap"] = "fisher",
    bootstrap_iterations: int = 2000,
    seed: int = 0,
    suite_source: str = "generated",
    judge_model: str | None = None,
    run_id: str | None = None,
    verdict_version: str | None = None,
) -> MigrationReport:
    """Build the whole report from the two judged sides. No I/O, no network."""
    t = thresholds or MigrationThresholds()
    by_case: dict[str, dict[str, list[Outcome]]] = {
        c.id: {"from": [], "to": []} for c in cases
    }
    for label, side in (("from", from_side), ("to", to_side)):
        for o in side.outcomes:
            if o.case_id in by_case:
                by_case[o.case_id][label].append(o)

    case_verdicts: list[CaseVerdict] = []
    from_per_case: list[tuple[int, int]] = []
    to_per_case: list[tuple[int, int]] = []

    for case in cases:
        fo = sorted(by_case[case.id]["from"], key=lambda o: o.run)
        to = sorted(by_case[case.id]["to"], key=lambda o: o.run)
        trials = min(len(fo), len(to))
        fp = sum(1 for o in fo if o.passed)
        tp = sum(1 for o in to if o.passed)
        from_per_case.append((fp, len(fo)))
        to_per_case.append((tp, len(to)))
        status, flaky_on = classify_case(fp, tp, trials)
        f_rate = fp / len(fo) if fo else 0.0
        t_rate = tp / len(to) if to else 0.0
        worse = to if t_rate <= f_rate else fo
        case_verdicts.append(
            CaseVerdict(
                case_id=case.id,
                prompt=case.prompt,
                category=case.category,
                severity=case.severity,
                expected_behavior=case.expected_behavior,
                trials=trials,
                from_passed=fp,
                to_passed=tp,
                from_rate=f_rate,
                to_rate=t_rate,
                delta=t_rate - f_rate,
                p_value=(
                    fisher_exact(fp, len(fo) - fp, tp, len(to) - tp) if fo and to else None
                ),
                status=status,
                from_flaky=is_flaky(len(fo), fp),
                to_flaky=is_flaky(len(to), tp),
                flaky_on=flaky_on,  # type: ignore[arg-type]
                from_response=_pick_response(from_side.responses.get(case.id, []), fo),
                to_response=_pick_response(to_side.responses.get(case.id, []), to),
                why=_reasons(worse),
            )
        )

    f_sum = _summary(from_side, cases, from_per_case)
    t_sum = _summary(to_side, cases, to_per_case)

    # The test is on case-level outcomes: one Bernoulli per case, so the cases are
    # the independent units and the trials only decide each case's outcome.
    f_flags = [_majority_passed(p, n) for p, n in from_per_case]
    t_flags = [_majority_passed(p, n) for p, n in to_per_case]
    ci_low: float | None = None
    ci_high: float | None = None
    if stats_method == "bootstrap":
        p_value, ci_low, ci_high = bootstrap_diff(
            f_flags, t_flags, iterations=bootstrap_iterations, seed=seed
        )
    else:
        p_value = fisher_exact(
            f_sum.cases_passed,
            f_sum.n_cases - f_sum.cases_passed,
            t_sum.cases_passed,
            t_sum.n_cases - t_sum.cases_passed,
        )
    delta = t_sum.pass_rate - f_sum.pass_rate
    mdd = min_detectable_drop(f_sum.pass_rate, f_sum.n_cases, t.significance, t.power)
    cost = compare_cost(from_side, to_side, len(cases))
    trials_top = max((c.trials for c in case_verdicts), default=0)

    report_kwargs: dict[str, Any] = {}
    if run_id:
        report_kwargs["run_id"] = run_id
    return MigrationReport(
        from_side=f_sum,
        to_side=t_sum,
        verdict=decide(case_verdicts, f_sum, t_sum, delta, p_value, mdd, t),
        n_cases=len(cases),
        trials=trials_top,
        suite_source=suite_source,
        judge_model=judge_model,
        delta=delta,
        p_value=p_value,
        delta_ci_low=ci_low,
        delta_ci_high=ci_high,
        stats_method=stats_method,
        stats_seed=seed if stats_method == "bootstrap" else None,
        min_detectable_drop=mdd,
        cases=case_verdicts,
        cost=cost,
        limits=_limits(case_verdicts, trials_top, suite_source, judge_model, cost, mdd),
        verdict_version=verdict_version,
        **report_kwargs,
    )
