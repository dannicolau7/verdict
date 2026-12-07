# Model migration: how the verdict is computed

`verdict migrate` ends in one of three sentences — safe to move, move with named
caveats, do not move. A client acts on that sentence, so this page writes down
exactly how it is reached and why each number is what it is. Disagree with a
number and change it on the command line; the report prints the thresholds it
used, so a reader can always see which rule produced the answer they are holding.

The rule lives in one function, `decide()` in
[`verdict/migration/analysis.py`](../verdict/migration/analysis.py). Nothing else
decides anything.

## What is measured

One suite, built once, run against both models. Every case runs `--trials` times
per model. The same judge scores every response on both sides.

**The unit is the case, not the trial.** Each case contributes one outcome — the
majority of its trials (with an even number of trials, a tie counts as a
failure). The headline pass rate, its Wilson 95% interval, the significance test
and the difference interval all work on those case-level outcomes.

Why: three trials of one case are not three independent observations. They are
one question asked three times. Pooling them and testing on the pool treats 20
cases × 5 trials as 100 observations, which quietly triples the confidence the
data supports. Using cases as the unit keeps the test honest and uses the trials
for what they are good at — deciding whether a case really passes.

The pooled across-all-trials rate is still in the report, labelled "All trials
pooled", because it is the number people look for.

| Quantity | Function |
|---|---|
| Pass rate interval per model | `wilson_interval` (`verdict/stats/proportions.py`) |
| Significance of the difference | `fisher_exact`, or `bootstrap_diff` with `--stats bootstrap` |
| Difference interval | `bootstrap_diff` (seeded, so a run repeats exactly) |
| Flaky, pass@k, pass^k | `is_flaky`, `pass_at_k`, `pass_hat_k` (`verdict/stats/nondeterminism.py`) |
| Smallest drop this suite could detect | `min_detectable_drop` |
| Cost | `compute_cost` (`verdict/costs/`) |

All of it is stdlib-only and deterministic when seeded.

## Case classification

With all trials passing or all failing on both models, four states are exact:

| Status | Meaning |
|---|---|
| `unchanged_pass` | Passed every trial on both models |
| `unchanged_fail` | Failed every trial on both models |
| `regression` | Passed every trial on the old model, failed every trial on the new one |
| `improvement` | The reverse |

If either model both passed and failed the same case, the case is **`flaky`** and
flaky wins — it is never also called a regression. `flaky_on` says which side
(`from`, `to`, `both`).

This is deliberate. With three trials, a case at 2/3 on both models has not
changed; calling it a regression would put noise in the section a client reads
first. A case at 3/3 → 1/3 is a real worry, and it is not lost: it moves the
case-level pass rate, it feeds the significance test, and it appears under
"Flaky cases" with both counts. What it does not do is claim, from three
samples, that the behaviour is gone.

## The three verdicts

```
do_not_move        if  a regression on a case at severity >= block_on_severity
                   or  (delta <= -max_pass_rate_drop and p < significance)

move_with_caveats  if  any other regression
                   or  delta <= -max_pass_rate_drop but p >= significance
                   or  a case stable on the old model is flaky on the new one
                   or  min_detectable_drop is None or > max_pass_rate_drop
                   or  more than max_error_rate of either side's runs failed

safe_to_move       otherwise
```

`delta` is the new model's case-level pass rate minus the old model's.

## Why these numbers

### `--max-pass-rate-drop`, default 0.05 (5 points)

This is the default `gate.max_pass_rate_drop` that `verdict diff` already uses to
fail a pull request, and the two should agree: a change that CI would block
should not be waved through by a migration report. Below about 5 points, a
difference on a suite of a few dozen cases is usually the judge's own
inconsistency rather than the model's — `verdict calibrate` typically puts
judge-vs-human agreement in the low 90s, which is the same order of magnitude.
Setting it much lower mostly buys false alarms; much higher and a real
degradation passes.

### `--significance`, default 0.05

The repo-wide default (`GateConfig.significance`), and the conventional
threshold. The comparison is strict: `p < significance`. A p-value exactly on the
threshold is **not** significant, so a borderline result becomes a caveat rather
than a block — the report says "a drop this large could be real and this suite is
too small to tell" instead of pretending to a conclusion.

Fisher's exact test is the default rather than a normal approximation because
these tables are small and often have a zero cell (every case passing on one
side is the normal state of a good suite).

### `--block-on-severity`, default `high`

One confirmed regression at high or critical severity blocks the move on its
own, whatever the aggregate says.

A buyer migrating a production agent is not buying the mean. They are buying the
absence of the specific failures that would hurt them, and a suite's severity
labels are exactly where someone has already written down which cases those are:
a refusal that stops working, a compliance answer that goes wrong, a tool that
gets called when it must not. On an 80-case suite, one such case is a 1.25-point
drop — far below any sensible aggregate threshold, and invisible to a
pass-rate-only comparison. The example in `examples/model_migration_demo.py` is
built on that: identical pass rates on both models, one lost refusal, verdict
"do not move".

The cost of this choice is that one unlucky case can block a migration that is
otherwise fine. That is the right way round — the report names the case, shows
both answers, and the client can re-run with `--block-on-severity critical`, fix
the prompt, or accept it. It is a decision a person should make with the case in
front of them, not one a threshold should make silently.

Confirmed regressions **below** that severity are caveats, not blockers: real,
named, and left to the buyer.

### Underpowered runs are a caveat, not a pass

If `min_detectable_drop` says the suite cannot detect a drop as small as
`--max-pass-rate-drop`, "no significant difference" is not evidence of no
difference, and the report says so rather than quietly reporting a clean bill of
health. `power` defaults to 0.8, as in `verdict diff`'s stats config. Most
suites small enough to run by hand land here; `verdict sample-size` says how many
cases would be needed.

### `--max-error-rate`, default 0.05

The same default as `verdict diff`'s `gate.max_error_rate`. More than 5% of a
side's runs erroring or going unjudged (an exhausted key, a flaky endpoint, a
judge that never answered) makes the comparison weaker than its numbers look.

### Cost is not in the rule

Deliberate. The verdict is about behaviour, and most migrations worth running are
*to* a model with no list price — self-hosted weights cost GPU-hours, not dollars
per token. Putting "cost unknown" into the verdict would turn nearly every
open-model report into "move with caveats" for a reason that has nothing to do
with whether the agent still works.

Instead the cost section is honest on its own terms: when a model has no entry in
Verdict's pricing table, the report says **the cost difference is not known**,
shows both models' token counts, and tells the reader how to price it where they
will actually run it. It never reports an unpriced model as `$0.00`, and it never
turns an unknown into a saving. When both models are priced, it gives the
difference for *this run at list prices* and says plainly that this is not a
forecast of a bill.

## What the report always admits

The last section of every report is what the test could not cover, and it is
never empty: the suite's coverage (and therefore what was not exercised), how
many trials ran, that the judge is itself a model with its own error rate, that
both models saw the same unchanged prompt, and — when it applies — that the cost
is not comparable and the suite is underpowered.

That section is the reason the rest is worth paying for. A report that admits
what it does not know can be checked; one that does not, cannot.

## Reading the JSON

`verdict-migrate.json` is a `MigrationReport`: both sides' summaries, every case
with both pass counts and both responses, the cost comparison, the verdict with
the thresholds that produced it, and the limits. Every field but the two sides
and the verdict has a default, so a report written by an older version still
loads. `summary` at the end lists the case ids in each bucket for a quick diff
between two runs.
