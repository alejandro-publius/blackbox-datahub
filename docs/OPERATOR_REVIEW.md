# Reviewing an agent's SQL repair

A reviewer sees a plausible explanation and a patch that turns a red dashboard green. Which assumption did the patch actually fix?

In the demo, every order after one date also uses a new payment provider. Both of these rules restore the recorded revenue.

- Divide amounts by 100 for the new provider.
- Divide amounts by 100 on and after the migration date.

The second rule would reduce a correctly encoded legacy order by 99% if that provider were used after the migration. A reviewer who checks only the last three days of revenue cannot distinguish the two rules on the original data.

## Run the distinction locally

Use a clean clone with Git and [uv](https://docs.astral.sh/uv/). These tests build disposable DuckDB fixtures. They need no API key, Docker, DataHub or GitHub credentials.

```sh
uv sync --frozen --python 3.12
uv run --frozen pytest tests/test_processor_probe.py -v
uv run --frozen pytest tests/test_decision_replay.py tests/test_review.py tests/test_candidate.py
```

The [paired regression](../tests/test_processor_probe.py) executes two different SQL proposals through the real pipeline. Its separate [evaluation](../evals/processor_probe.py) crosses two dates, three processors and two raw values. Each order has a unique ID. The expected amount depends on the processor alone.

| Repair | Original invariants | Last three daily baselines | Crossed orders correct |
|---|---:|---:|---:|
| Uses the provider | 32 of 32 | Within 1% | 12 of 12 |
| Uses the date, names the provider in a comment | 32 of 32 | Within 1% | 6 of 12 |

A raw value of 725 represents $7.25 for the affected provider and $725 for the others. Both values must work on either date. Checking the added lines for a provider name would give the comment credit. The grader now checks the output by order ID and rejects missing, extra or duplicated orders.

**Scope matters.** These are constructed USD orders and a known unit conversion. They show a failure mode of this fixture. They do not estimate the accuracy of a live model, validate arbitrary transformations or establish what happened to a real customer. The crossed cases are evaluator-only. A date-only change can still pass the application’s 32 checks. The operator must inspect the scope before approving.

## What to inspect in the dashboard

1. **Check the source.** The model selects a path through DataHub. Look at the reported asset, field and individual evidence items. Different DataHub transports read the same graph. They do not independently corroborate the claim.
2. **Compare the measurement.** The diagnosis requires an anomalous preflight KPI and a profile of that same field on the KPI date. The profile compares the daily median to 28 daily medians from days −35 through −8. A ratio outside [2/3, 1.5] is supporting evidence. Inspect segments too. A small subgroup can disappear in the overall median, and an unusual value can have several explanations.
3. **Check the repair.** Select **Draft repair**. Read the diff and expand **Full SQL and review record**. Would the SQL behave correctly for a legacy order tomorrow and an affected order yesterday? Is there a row type, currency or status the change would accidentally touch?
4. **Check where the result goes.** Approval authorizes a local verification run, installation on success, a local Git commit and an attempt to update DataHub. When GitHub publication is enabled and available, the dialog also names the target. Decline if the evidence, SQL or destination is wrong.
5. **Check the final record.** Read the verification result, local commit, DataHub status and GitHub result separately. A locally verified change can have a partial external record. An unconfirmed PR can still leave a branch on the remote.

## What each step can change

| Action | Effects and controls |
|---|---|
| Start investigation | Uses the configured model, may incur API charges, reads the warehouse and DataHub, and saves a local transcript. An accepted diagnosis attempts to open a DataHub incident before repair review. |
| Request a draft | A second model phase proposes a single SQL transform. The server recomputes its diff and records the evidence, fixture revision, Git base, DataHub and optional GitHub destinations and 15-minute expiry. |
| Decline | Records `DECLINED`. No repair is executed and no resolution is sent. The operator can still decline an expired draft. |
| Approve | Consumes the matching pending review. The controller checks current inputs again before running the saved bytes. There is no new model turn between approval and testing. An intervening edit requires a new investigation. |
| Verify and install | Builds a temporary warehouse from captured CSVs and SQL, with external DuckDB access disabled after import. Success requires all 32 distinct checks, a consistent pytest exit, the same KPI day, a healthy status and ratios in [0.8, 1.3]. A passing change replaces the working transform and warehouse files. |
| Record | A temporary Git worktree produces a single-file commit on `blackbox/fix-<incident>`. A Git failure withholds DataHub resolution. The original DataHub incident ID is retained when available. An optional GitHub PR is tracked separately. |
| Resolve | For a reviewed repair, check the incident ID, marker, asset and disposition. Confirm status, the generated history note and the tag by reading them back. A failed or inconsistent read leaves the update incomplete. |

## Operating limits and recovery

- Use one API process, one trusted operator and a dedicated local demo. HTTP POSTs require `Authorization: Bearer <token>`. Reads, event streams and local records are accessible without the token. Keep ports private. The dashboard keeps the token in memory for this tab. A review ID identifies the draft and grants no access on its own.
- The local code, Git configuration and machine are trusted. Input digests detect changes. They do not authenticate the operator or lock out an external editor. DuckDB restrictions and a temporary build directory limit effects but do not provide full operating-system isolation. Use only the synthetic fixture.
- Installation is atomic per file. A later failure triggers a guarded rollback. If another edit prevents recovery, inspect `git status`, the incident JSON, the transform and its `.sql.orig` backup. Preserve human edits before rebuilding. Do not run the API, CLI and evals against the same checkout concurrently.
- A reset is a separate write. The dashboard restores only a recognized demo edit, regenerates the incident fixture, closes matching active demo incidents and removes generated history and tags. It checks for leftover notes before clearing local records. Initial setup seeds the catalog and can overwrite human descriptions, ownership and tags. Keep setup separate and use a dedicated catalog.
- A partial reset hides stale metrics and suspends new investigations and decisions, including after a restart. Inspect the local files, preserved records and DataHub. A manually edited note with a BlackBox marker needs human review. Preserve the edit and resolve the marker before retrying **Reset Demo**. The local `make demo-reset` rebuilds files and clears records, so avoid it during recovery. It cannot clear an interrupted dashboard reset. Both reset paths retain Git branches and leave PRs open.
- Keep `BLACKBOX_CREATE_PR=false` unless you intend to publish. A reviewed PR requires a matching GitHub `origin`, its local default tracking ref at the reviewed base, and authenticated `gh`. The app verifies the open PR’s repository, head and base after pushing. A new remote commit or interrupted connection can make confirmation fail. Inspect the remote before retrying.
- Check the DataHub endpoint before approval. Custom paths have a short identifier so the display can omit the path. Changing the configured URL invalidates earlier drafts. Keep credentials in the separate token setting. The URL check cannot detect a change of tenant behind the same address.
- A DataHub readback describes what was visible at that time. Concurrent edits can still intervene. Git, the warehouse and DataHub do not share a transaction. A process interruption may require manual reconciliation.

## Regression map

| Question | Offline check |
|---|---|
| Can an unrelated outlier justify a diagnosis? | [Evidence checks](../tests/test_engine.py) and [both fixture modes](../tests/test_decision_replay.py) |
| Can an old or repeated approval run? | [Review API](../tests/test_review.py) and [browser flows](../tests/e2e_review.py) |
| Are the tested, installed and committed bytes identical? | [Candidate and interruption tests](../tests/test_candidate.py) |
| Can a different or skipped test count as a pass? | [Expected case names](../tests/test_invariant_reports.py) and [completion claims](../tests/test_completion_claims.py) |
| Can a missing record look complete? | [DataHub history](../tests/test_datahub_history.py) and [GitHub publication](../tests/test_repair_pr.py) |
| What can the DataHub helper see? | [Local setup checks](../tests/test_quickstart.py), [SDK metadata and a local MCP subprocess](../tests/test_metadata_contracts.py) |
| Are failed and skipped trials distinguished? | [Harness lifecycle](../tests/test_eval_harness.py) and [evaluation guide](../evals/README.md) |
