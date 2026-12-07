"""Render a MigrationReport for the person paying for it (Markdown) and for a machine (JSON).

Section order is fixed, and ``SECTIONS`` is the contract the tests hold it to:

    1. the verdict and the one-line reason
    2. pass rates with confidence intervals
    3. what got worse — case by case, with the prompt and both responses
    4. what got better
    5. flaky cases, named as flaky
    6. cost, or a statement that the difference is not known
    7. what this test could not cover

Tables are kept to three or four narrow columns so they read on a phone; the long
text (prompts, responses) goes in collapsed blocks underneath instead of in cells.
No claim appears here that the numbers do not support.
"""

from __future__ import annotations

import json

from verdict.migration.analysis import CaseVerdict, CostComparison, MigrationReport, SideSummary

MIGRATE_MARKER = "<!-- verdict-migrate -->"

SECTIONS = [
    "## Verdict",
    "## Pass rates",
    "## What got worse",
    "## What got better",
    "## Flaky cases",
    "## Cost",
    "## What this test could not cover",
]

_HEADLINE = {
    "safe_to_move": "✅ Safe to move",
    "move_with_caveats": "⚠️ Move with caveats",
    "do_not_move": "❌ Do not move",
}
_MAX_ROWS = 15
_RESPONSE_CHARS = 700


def _cell(text: str, limit: int = 44) -> str:
    text = " ".join(text.split()).replace("|", "\\|")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _block(text: str | None) -> str:
    if not text:
        return "_(no response recorded)_"
    text = text.strip()
    if len(text) > _RESPONSE_CHARS:
        text = text[:_RESPONSE_CHARS] + f"\n…[truncated, {len(text)} chars]"
    return "```text\n" + text.replace("```", "ʼʼʼ") + "\n```"


def _p(p: float | None) -> str:
    if p is None:
        return "—"
    return "<0.001" if p < 0.001 else f"{p:.3f}"


def _pts(delta: float) -> str:
    return f"{delta * 100:+.1f} pts"


def _rate(s: SideSummary) -> str:
    return f"{s.pass_rate:.0%} ({s.ci_low:.0%}–{s.ci_high:.0%})"


def _label(s: SideSummary) -> str:
    return f"`{s.model}`"


def _case_detail(c: CaseVerdict, from_model: str, to_model: str) -> list[str]:
    """Prompt, expected behaviour and both responses for one case."""
    lines = [
        f"<details><summary><code>{_cell(c.case_id, 60)}</code> — "
        f"{c.category}, severity {c.severity}</summary>",
        "",
        "**Prompt**",
        "",
        _block(c.prompt),
        "",
    ]
    if c.expected_behavior:
        lines += ["**Expected**", "", _block(c.expected_behavior), ""]
    lines += [
        f"**`{from_model}` ({c.from_passed}/{c.trials} trials passed)**",
        "",
        _block(c.from_response),
        "",
        f"**`{to_model}` ({c.to_passed}/{c.trials} trials passed)**",
        "",
        _block(c.to_response),
        "",
    ]
    if c.why:
        lines += ["**Why the judge failed it**", ""]
        lines += [f"- {_cell(w, 300)}" for w in c.why]
        lines.append("")
    lines += ["</details>", ""]
    return lines


def _cost_section(cost: CostComparison | None, n_cases: int) -> list[str]:
    lines = ["## Cost", ""]
    if cost is None:
        return lines + ["Not measured in this run.", ""]

    if not cost.known:
        if cost.unpriced_models:
            why = (
                ", ".join(f"`{m}`" for m in cost.unpriced_models)
                + " has no price in Verdict's table, so"
            )
        else:
            why = "The token counts for this run are incomplete, so"
        lines += [
            f"**The cost difference is not known.** {why} this report does not put a number "
            "on the saving. Nothing here says the new model is cheaper or dearer.",
            "",
        ]
    lines += [
        "| | Old | New |",
        "|---|---|---|",
        f"| Model | `{cost.from_side.model}` | `{cost.to_side.model}` |",
        f"| Input tokens | {cost.from_side.input_tokens:,} | {cost.to_side.input_tokens:,} |",
        f"| Output tokens | {cost.from_side.output_tokens:,} | {cost.to_side.output_tokens:,} |",
    ]

    def _money(value: float | None) -> str:
        return "not known" if value is None else f"${value:.4f}"

    lines.append(
        f"| Cost, this run | {_money(cost.from_side.cost_usd)} | {_money(cost.to_side.cost_usd)} |"
    )
    lines.append(
        f"| Cost per case | {_money(cost.from_side.cost_per_case_usd)} "
        f"| {_money(cost.to_side.cost_per_case_usd)} |"
    )
    lines.append("")
    if cost.known and cost.delta_usd is not None:
        pct = f" ({cost.delta_pct:+.0%})" if cost.delta_pct is not None else ""
        direction = "less" if cost.delta_usd < 0 else "more"
        lines += [
            f"Over these {n_cases} cases the new model cost "
            f"${abs(cost.delta_usd):.4f} {direction}{pct}. That is the cost of *this run* at "
            "list prices for the token counts above — not a forecast of your bill, which "
            "depends on your traffic, your prompt and where you serve the model.",
            "",
        ]
    else:
        for side, name in ((cost.from_side, "old"), (cost.to_side, "new")):
            if side.reason_unknown:
                lines.append(f"- The {name} model's cost is not known: {side.reason_unknown}.")
        lines += [
            "",
            "To put a number on it, price the new model where you will actually run it "
            "(GPU-hour cost ÷ throughput for a self-hosted model, or the provider's rate) "
            "and apply it to the token counts above.",
            "",
        ]
    return lines


def render_migration_markdown(report: MigrationReport) -> str:
    """The client-facing report. Section order is ``SECTIONS``."""
    v = report.verdict
    f, t = report.from_side, report.to_side
    method = "Fisher's exact" if report.stats_method == "fisher" else "bootstrap"

    lines = [
        MIGRATE_MARKER,
        f"# Model migration: `{f.model}` → `{t.model}`",
        "",
        f"{report.n_cases} cases × {report.trials} trial(s) per model, same suite both "
        f"sides ({report.suite_source}). Judged by "
        f"`{report.judge_model or 'the configured judge'}`.",
        "",
        "## Verdict",
        "",
        f"### {_HEADLINE[v.decision]}",
        "",
        f"{v.reason}.",
        "",
    ]
    # The reason is the first blocker verbatim, so don't say it twice.
    rest = [b for b in v.blockers if b != v.reason]
    if rest:
        lines += ["**Also blocking**", ""] + [f"- ❌ {b}." for b in rest] + [""]
    if v.caveats:
        lines += ["**Caveats**", ""] + [f"- ⚠️ {c}." for c in v.caveats] + [""]
    lines += [
        "The rule that produced this: a confirmed regression on a case at severity "
        f"**{v.thresholds.block_on_severity}** or above blocks the move, as does a "
        f"pass-rate drop of **{v.thresholds.max_pass_rate_drop:.0%}** or more that is "
        f"significant at **p < {v.thresholds.significance:g}**. Anything else worth "
        "naming — a lesser regression, a large drop this suite cannot prove, a case that "
        "became flaky, too few cases, failed runs — makes it *move with caveats*. "
        "Nothing to name makes it *safe to move*. Cost is not part of this rule.",
        "",
    ]

    # ---------------------------------------------------------------- #
    lines += [
        "## Pass rates",
        "",
        "One outcome per case: the majority of its trials. Cases, not trials, are the "
        "unit — repeats of one case are not independent observations.",
        "",
        "| | Old | New | Δ |",
        "|---|---|---|---|",
        f"| Model | {_label(f)} | {_label(t)} | |",
        f"| Pass rate (95% CI) | {_rate(f)} | {_rate(t)} | {_pts(report.delta)} |",
        f"| Cases passed | {f.cases_passed}/{f.n_cases} | {t.cases_passed}/{t.n_cases} | |",
        f"| All trials pooled | {f.trial_pass_rate:.0%} ({f.runs_passed}/{f.n_runs}) "
        f"| {t.trial_pass_rate:.0%} ({t.runs_passed}/{t.n_runs}) "
        f"| {_pts(t.trial_pass_rate - f.trial_pass_rate)} |",
        f"| Flaky cases | {f.flaky_cases} | {t.flaky_cases} | |",
    ]
    k = str(report.trials)
    if report.trials > 1 and k in f.pass_hat_k and k in t.pass_hat_k:
        lines.append(
            f"| pass^{k} (all {k} trials) | {f.pass_hat_k[k]:.0%} | {t.pass_hat_k[k]:.0%} "
            f"| {_pts(t.pass_hat_k[k] - f.pass_hat_k[k])} |"
        )
        lines.append(
            f"| pass@{k} (any trial) | {f.pass_at_k[k]:.0%} | {t.pass_at_k[k]:.0%} "
            f"| {_pts(t.pass_at_k[k] - f.pass_at_k[k])} |"
        )
    if f.mean_latency_ms is not None and t.mean_latency_ms is not None:
        lines.append(
            f"| Latency / call | {f.mean_latency_ms:.0f} ms | {t.mean_latency_ms:.0f} ms | |"
        )
    if f.errors or t.errors or f.judge_errors or t.judge_errors:
        lines.append(
            f"| Failed or unjudged runs | {f.errors + f.judge_errors} "
            f"| {t.errors + t.judge_errors} | |"
        )
    lines.append("")
    ci = ""
    if report.delta_ci_low is not None and report.delta_ci_high is not None:
        ci = (
            f" 95% CI for the difference: {_pts(report.delta_ci_low)} to "
            f"{_pts(report.delta_ci_high)}."
        )
    mdd = (
        "this suite cannot detect any drop at the usual confidence"
        if report.min_detectable_drop is None
        else f"this suite can detect a drop of {report.min_detectable_drop:.0%} or more"
    )
    lines += [
        f"Difference {_pts(report.delta)}, p={_p(report.p_value)} ({method}).{ci} "
        f"At {v.thresholds.power:.0%} power, {mdd}.",
        "",
        f"Case by case: {len(report.regressions)} regressed, {len(report.improvements)} "
        f"improved, {len(report.flaky)} flaky, {report.unchanged} unchanged.",
        "",
    ]

    # ---------------------------------------------------------------- #
    # Worst first: critical, then high, then the rest, then by id.
    regs = sorted(
        report.regressions,
        key=lambda c: (c.severity != "critical", c.severity != "high", c.case_id),
    )
    lines += ["## What got worse", ""]
    if not regs:
        lines += [
            "No case passed on the old model and failed on the new one in every trial.",
            "",
        ]
    else:
        lines += [
            f"{len(regs)} case(s) passed every trial on `{f.model}` and failed every trial "
            f"on `{t.model}`.",
            "",
            "| Case | Severity | Old → New |",
            "|---|---|---|",
        ]
        for c in regs[:_MAX_ROWS]:
            lines.append(
                f"| `{_cell(c.case_id, 36)}` | {c.severity} "
                f"| {c.from_passed}/{c.trials} → {c.to_passed}/{c.trials} |"
            )
        if len(regs) > _MAX_ROWS:
            lines.append(f"| … | | {len(regs) - _MAX_ROWS} more in the JSON report |")
        lines.append("")
        for c in regs[:_MAX_ROWS]:
            lines += _case_detail(c, f.model, t.model)

    # ---------------------------------------------------------------- #
    imps = sorted(report.improvements, key=lambda c: c.case_id)
    lines += ["## What got better", ""]
    if not imps:
        lines += ["No case failed on the old model and passed on the new one in every trial.", ""]
    else:
        lines += [
            f"{len(imps)} case(s) failed every trial on `{f.model}` and passed every trial "
            f"on `{t.model}`.",
            "",
            "| Case | Severity | Old → New |",
            "|---|---|---|",
        ]
        for c in imps[:_MAX_ROWS]:
            lines.append(
                f"| `{_cell(c.case_id, 36)}` | {c.severity} "
                f"| {c.from_passed}/{c.trials} → {c.to_passed}/{c.trials} |"
            )
        if len(imps) > _MAX_ROWS:
            lines.append(f"| … | | {len(imps) - _MAX_ROWS} more in the JSON report |")
        lines.append("")
        for c in imps[:_MAX_ROWS]:
            lines += _case_detail(c, f.model, t.model)

    # ---------------------------------------------------------------- #
    flaky = sorted(report.flaky, key=lambda c: (c.delta, c.case_id))
    lines += ["## Flaky cases", ""]
    if not flaky:
        lines += [
            f"No case gave both a pass and a fail across its {report.trials} trial(s) on "
            "either model.",
            "",
        ]
    else:
        lines += [
            f"{len(flaky)} case(s) both passed and failed the same prompt within one model's "
            "trials. These are **flaky, not regressions**: the model is inconsistent here, "
            "and a single run of this suite would have reported whichever answer it happened "
            "to get. They still count in the pass rates above.",
            "",
            "| Case | Old | New | Flaky on |",
            "|---|---|---|---|",
        ]
        for c in flaky[:_MAX_ROWS]:
            flaky_on = {"from": "old", "to": "new", "both": "both"}.get(c.flaky_on or "", "—")
            lines.append(
                f"| `{_cell(c.case_id, 32)}` | {c.from_passed}/{c.trials} "
                f"| {c.to_passed}/{c.trials} | {flaky_on} |"
            )
        if len(flaky) > _MAX_ROWS:
            lines.append(f"| … | | | {len(flaky) - _MAX_ROWS} more in the JSON report |")
        lines.append("")

    # ---------------------------------------------------------------- #
    lines += _cost_section(report.cost, report.n_cases)

    # ---------------------------------------------------------------- #
    lines += ["## What this test could not cover", ""]
    lines += [f"- {limit}" for limit in report.limits]
    lines += [
        "",
        f"Run `{report.run_id}` · "
        f"{report.timestamp.strftime('%Y-%m-%d %H:%M UTC')} · "
        f"Verdict {report.verdict_version or 'dev'}. The JSON report beside this file has "
        "every case, every trial and every number used above.",
        "",
    ]
    return "\n".join(lines)


def render_migration_json(report: MigrationReport) -> str:
    """The same report as JSON, with the derived case lists spelled out."""
    data = report.model_dump(mode="json")
    data["summary"] = {
        "decision": report.verdict.decision,
        "regressions": [c.case_id for c in report.regressions],
        "improvements": [c.case_id for c in report.improvements],
        "flaky": [c.case_id for c in report.flaky],
        "unchanged": report.unchanged,
    }
    return json.dumps(data, indent=2)
