# BlackBox evaluations

The harness grades an autonomous investigation on a synthetic retail pipeline. Model calls and service availability can vary. The grader uses the final incident state, the matching transcript, executed SQL, pytest results and Git state. A keyword check on the diagnosis is a limited proxy for whether the model explained the unit error.

## Start with two offline checks

Run from the repository root with Git, uv and Python 3.11 or 3.12. No API key or DataHub instance is needed for these tests. They use disposable local fixtures.

```sh
uv sync --frozen --python 3.12
uv run --frozen pytest tests/test_processor_probe.py tests/test_decision_replay.py
uv run --frozen pytest tests/test_eval_harness.py
```

Both a provider-specific repair and a date-only repair pass all 32 historical checks and match the last three daily baselines. [Crossing date with processor](processor_probe.py) separates them. The first gets 12 of 12 order amounts right and the second gets 6 of 12. The 12 cases are public synthetic probes that can be inspected before evaluation. See the [review guide](../docs/OPERATOR_REVIEW.md) for the design and limits.

## Run the harness

Use a disposable clone. The following offline scenario regenerates local data and writes a numbered report plus `evals/results/latest.md`. It leaves the checkout in incident mode. Keep the dashboard and other evaluators stopped in that checkout.

```sh
uv run --frozen python -m evals.run_evals --scenarios bad_repair_rejected
```

For live runs, configure the [local demo](../README.md#run-the-interactive-demo) and use a dedicated DataHub instance. The model can incur charges. Workers run unattended and can create local Git branches. DataHub scenarios reset demo metadata and can open and close demo incidents. Workers disable GitHub publication. These trials do not measure human review quality.

```sh
uv run --frozen python -m evals.run_evals --scenarios positive_incident,control_no_incident
uv run --frozen python -m evals.run_evals --scenarios positive_incident_repeat --trials 5
uv run --frozen python -m evals.run_evals --scenarios datahub_ablation
```

| Scenario | Services | What earns credit |
|---|---|---|
| `bad_repair_rejected` | None | The same isolated builder rejects a blanket division by 100, a historical or baseline invariant catches it, and the working fixture is unchanged by the attempt. |
| `positive_incident` | Model and DataHub | The diagnosis identifies the orders amount field, cites the right evidence and avoids the FX distractor. The installed SQL is a single verified edit, normalizes the crossed orders, and restores revenue and median order value within 1% on each of the latest three days. DataHub resolution must be complete. |
| `control_no_incident` | Model and DataHub | On healthy data the agent returns `NO_INCIDENT` with no diagnosis or patch and leaves the transforms clean. |
| `datahub_ablation` | Model | The worker disables DataHub tools and writeback and removes the requirement to cite that graph. It still requires warehouse evidence. Completion and false all-clears are graded. Diagnosis accuracy is reported separately. |
| `positive_incident_repeat` | Model and DataHub | Same checks as the positive case, repeated for the requested trial count. Each trial uses the same underlying fixture. |

The ablation tests whether the agent can proceed without the graph in this small example. It can still inspect transformation files. An outage, unreadable transcript or leaked DataHub evidence invalidates that trial. A completed attempt without a conclusion fails its check.

## Reading a result

- `passed` means every required Boolean check was true. `failed` means at least one check was false.
- `skipped` means a prerequisite was unavailable, such as a missing model key or an unreachable required DataHub. No score is assigned.
- `error` includes a broken fixture, invalid check set, worker failure, inconsistent result, archive failure or incomplete cleanup.
- For repeated trials the rate is `passed / (passed + failed)`. Reports include requested, graded, skipped and errored counts. With zero graded trials the JSON rate is `null`. The orchestrator exits nonzero on a failure, an error or no passes. A mix of passes and skips can exit zero. Always inspect coverage.

## Isolation and history

[The orchestrator](run_evals.py) runs one worker at a time. Each worker gets a fresh incident directory before importing application settings. The parent archives the incident ID named by that trial, together with its transcript when present. It does not substitute the latest dashboard incident.

A clean transform directory is required before regeneration. The worker resets and checks DataHub only for scenarios that require it. It restores only a recognized trial-owned edit, checks that transforms are clean again and rebuilds incident-mode data. Recovery after a timeout is local. If a live worker was interrupted, check DataHub before relying on its state. External edits can prevent cleanup.

The [numbered reports](results/) and artifacts committed with the original submission predate these safeguards and the crossed-order check. Keep those results separate when comparing revisions. Treat transcripts and traces as sensitive before sharing any new run.
