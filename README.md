# BlackBox

**[Grand Prize, Build with DataHub 2026](https://datahub.com/blog/meet-the-winners-of-build-with-datahub-the-agent-hackathon/)** · [Devpost](https://devpost.com/software/project-blackbox)

BlackBox investigates why a revenue metric changed, proposes a SQL repair and asks an operator to review it. In the [original synthetic incident](examples/sample-incident/incident_state.json), a provider sent cents where the warehouse expected dollars. The [agent’s repair](https://github.com/alejandro-publius/blackbox-datahub/pull/1) brought daily revenue from **$2,737,323.50** to **$27,373.23**. Passing checks rose from **25/32 to 32/32**.

**Could a wrong repair pass the same tests?** The new provider handles every order after the migration. A repair that uses only the date passes all 32 checks too. When the test varies date and provider independently, the date rule gets **6 of 12** orders right. The provider rule gets **12 of 12**. [Run the comparison](docs/OPERATOR_REVIEW.md) or [compare the original trials with and without DataHub](#what-changed-without-datahub).

[![CI](https://github.com/alejandro-publius/blackbox-datahub/actions/workflows/ci.yml/badge.svg)](https://github.com/alejandro-publius/blackbox-datahub/actions/workflows/ci.yml)
[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](pyproject.toml)
[![DataHub OSS](https://img.shields.io/badge/DataHub-OSS%20v1.7.0-1890ff)](https://datahubproject.io/)
[![MCP Server](https://img.shields.io/badge/DataHub-MCP%20Server-6f42c1)](https://docs.datahub.com/docs/features/feature-guides/mcp)

## Try it without credentials

Use a clean Git checkout, [uv](https://docs.astral.sh/uv/) and Python 3.11 or 3.12. This path uses real DuckDB, pytest and local Git with scripted model decisions and recorded DataHub responses.

```sh
uv sync --frozen --python 3.12
uv run --frozen pytest tests/test_processor_probe.py tests/test_decision_replay.py
uv run --frozen pytest tests/test_candidate.py tests/test_review.py
```

For the complete local check, install Node 22 or newer and run the following.

```sh
make setup
make judge-check
# Optional browser checks with Playwright Chromium
uv run --frozen playwright install chromium
make e2e
```

`make judge-check` builds a separate healthy fixture, runs backend tests and all 32 invariants, lints and builds the frontend, and checks tracked files for credential patterns. It leaves the current demo data in place. `make e2e` needs free ports 3000 and 8400. To use an existing Chromium binary, set `BLACKBOX_CHROMIUM` to its path. These checks do not call a live model, update DataHub or publish a pull request.

The [report reader](backend/blackbox/invariants.py) compares the 32 expected test names, their individual outcomes and the JUnit totals. Substituting another passing test cannot hide a missing check. Review the names when changing the pinned dates or suite. This verifies the reported identities, while the test implementations still need code review.

## How the operator decides

The on-call report might be as short as *“Revenue just jumped roughly 100×. Is this real?”* Claude chooses which metadata to inspect, what to query and which hypothesis to test. The application checks specific claims before allowing an action.

| Decision | Evidence required | If it is missing |
|---|---|---|
| Accept a diagnosis | Anomalous KPI, cited DataHub asset on the traversed graph and an unusual measurement on that same field and day | Continue investigating or report an unresolved case |
| Clear the report | Normal preflight, all 32 invariants and current baseline evidence without contradictory baseline measurements | Withhold the all-clear |
| Try a change | Local operator token, pending proposal and a matching, unexpired review of the SQL, evidence, inputs and destination | Require a new investigation or allow decline |
| Install | Rebuild in a temporary fixture, pass every invariant and restore a healthy KPI on the same day within 0.8× to 1.3× expected | Keep the candidate out of the working fixture |
| Record a resolution | Single-file Git commit and confirmed DataHub incident status, note and tag | Distinguish the local result from an incomplete external record |

**Review the scope of the SQL.** The new [crossed-order check](evals/processor_probe.py) runs in the evaluation harness. The application still uses its 32 invariants and KPI check. The operator can reject a patch even if the original fixture would pass. The [review guide](docs/OPERATOR_REVIEW.md) covers false positives, stale evidence, partial recovery and remaining limits.

## Run the interactive demo

Use synthetic data in a dedicated local checkout. The live investigation uses an Anthropic API key and can incur charges. It needs Docker with at least 8 GB RAM, the DataHub CLI (`uv tool install acryl-datahub`), Git with a local author configured, Node, and uv.

```sh
git clone https://github.com/alejandro-publius/blackbox-datahub
cd blackbox-datahub
make setup
cp .env.example .env        # for a fresh checkout only
make demo-reset             # build the seeded fixture first
make datahub-up             # DataHub OSS v1.7.0
make datahub-setup          # create the local token and ingest demo metadata
```

The [setup helper](backend/blackbox/datahub/quickstart.py) is for a disposable localhost Quickstart on ports 8080 and 9002. It creates a month-long token with the demo credentials and updates the local `.env`. It leaves existing CLI profiles alone. An exported DataHub token or conflicting destination stops setup.

In the ignored `.env` file, configure `ANTHROPIC_API_KEY` and set `BLACKBOX_OPERATOR_TOKEN` to a random value generated locally with `python -c "import secrets; print(secrets.token_urlsafe(32))"`. Keep `BLACKBOX_CREATE_PR=false`. Keep secrets out of `NEXT_PUBLIC_*`.

Run `make demo-run` and open <http://127.0.0.1:3000>. Choose **Investigate Incident**, enter the local token when asked, then choose **Draft repair** once there is a supported diagnosis. Inspect the SQL and select **Decline** or **Approve and verify**. The token is kept in page memory. Reloading a pending review requires entering it again.

- Starting the investigation can create a DataHub incident. Approval governs the SQL repair. A passing repair modifies the local demo files, creates a local branch and requests resolution in DataHub. Publishing to GitHub is a separate opt-in described in the [review guide](docs/OPERATOR_REVIEW.md).
- The HTTP API assumes one process and a trusted local workstation. Reads and event streams are unauthenticated. Keep both services on loopback. Protect incident JSON and transcripts, which may contain query results or model outputs.
- `uv run --frozen python scripts/vertical_slice.py` offers terminal review. `--unattended` explicitly permits local repair and DataHub updates without review and requires publication off. Run one workflow per checkout at a time.
- Dashboard reset removes generated DataHub notes and tags, closes matching active demo incidents and clears local incident records. Catalog seeding is a separate setup step that can overwrite editable metadata. Use a dedicated demo catalog. An interrupted dashboard reset keeps previous records read-only until a successful retry. `make demo-reset` resets local demo files and incident records only. Both keep existing Git branches and refuse unrecognized SQL edits.

## Architecture

```mermaid
flowchart LR
    U["Operator"] -->|"Report"| A["FastAPI + dashboard"]
    A --> M["Claude investigation"]
    M --> T["Read-only tools"]
    T --> D["DataHub lineage and contracts"]
    T --> W["DuckDB profiles and baselines"]
    D --> C{"Citations match the asset, field and day?"}
    W --> C
    C -->|"Supported diagnosis"| I["Raise DataHub incident"]
    C -->|"Draft requested"| P["SQL proposal"]
    P --> R{"Operator reviews the diff"}
    R -->|"Decline"| X["No SQL applied"]
    R -->|"Approve"| B["Temporary rebuild"]
    B -->|"32 checks and KPI pass"| G["Install and commit verified bytes"]
    G --> H["Read back DataHub resolution, note and tag"]
    G -.->|"Opt-in only"| PR["GitHub PR"]
```

[Investigation tools](backend/blackbox/agent/tools.py) record structured facts from the warehouse and metadata graph. [Evidence checks](backend/blackbox/agent/evidence.py) establish support for a hypothesis. They cannot establish causation. [Operator review](backend/blackbox/review.py) binds one decision to a specific proposal. [Candidate verification](backend/blackbox/candidate.py) checks inputs before and after testing, then installs the tested bytes. The [Git integration](backend/blackbox/repair.py) verifies the committed file against those bytes.

### How DataHub is used

The default install uses the MCP server and a GraphQL fallback. Both read one graph. Each item records its transport. Column lineage comes from graph aspects. When creating an incident, the app checks the returned incident ID. During resolution it reads back the status, note and tag. Other writers can still change the record afterward.

| Integration | Role |
|---|---|
| [Official MCP server](backend/blackbox/datahub/mcp_bridge.py) | Discover datasets and walk upstream through table lineage |
| [GraphQL and aspect reads](backend/blackbox/datahub/client.py) | Read schema contracts and fine-grained column lineage |
| [Python SDK ingestion](backend/blackbox/datahub/ingest.py) | Send schemas, contract descriptions, ownership, tags, SQL and lineage |
| [Writeback](backend/blackbox/datahub/writeback.py) and [reset](backend/blackbox/datahub/reset.py) | Track incident state, remediation notes and tags, and preserve unrelated history |

The reader runs `mcp-server-datahub==0.8.0` via `uvx` in a temporary directory. Its dependencies resolve separately from the project lock. It receives the configured GMS connection and runtime settings. The bridge allows search, entity lookup and lineage reads. The [embedded Agent Context Kit adapter](backend/blackbox/datahub/context_kit.py) remains available for compatible environments. Its published SDK pin conflicts with the SDK in this lock, so the default install omits the kit. [Transport tests](tests/test_context_kit.py) cover fallback and a simulated kit.

Related upstream work includes [a DataHub incident investigation skill](https://github.com/datahub-project/datahub-skills/pull/133) and [a quickstart troubleshooting guide](https://github.com/datahub-project/datahub/pull/19046).

### Evals

The [evaluation guide](evals/README.md) covers a seeded incident, a healthy control, a known bad repair, a DataHub ablation and repeated trials. Checks are computed from tool results, saved state, real SQL and Git. The harness counts graded, skipped and errored trials separately. Live evaluations run unattended and can change the demo warehouse and DataHub. Use a disposable checkout and a dedicated demo instance.

### Observability

Optional [Phoenix](https://github.com/Arize-ai/phoenix) tracing links the model and tool calls within each phase to incident outcomes. Start the collector with `uv run --frozen --extra tracing phoenix serve`. In another shell, run `BLACKBOX_TRACING=true make demo-run UV="uv run --frozen --extra tracing"`. Treat traces as sensitive. Review the [tracing hooks](backend/blackbox/tracing.py) and [tests](tests/test_tracing.py) before enabling them.

## Original hackathon run

The screenshots, [11-check evaluation](evals/results/run_0007.json), [sample transcript and patch](examples/sample-incident/), and [agent-created PR #1](https://github.com/alejandro-publius/blackbox-datahub/pull/1) document the original autonomous workflow. They are separate historical artifacts. Their results predate operator review and the crossed-order grader.

![Root cause confirmed](docs/screenshots/03-rootcause.png)

<p align="center">
  <img src="docs/screenshots/01-intake.png" alt="Command center with the anomalous KPI" width="49%">
  <img src="docs/screenshots/02-investigation.png" alt="Live investigation over DataHub lineage" width="49%">
</p>
<p align="center">
  <img src="docs/screenshots/04-resolved.png" alt="Verified repair with before/after KPI and diff" width="49%">
  <img src="docs/screenshots/05-datahub-incident.png" alt="Real incident raised in DataHub" width="49%">
</p>

### What changed without DataHub?

[Run 0007](evals/results/run_0007.json) tested the same synthetic incident once in each configuration.

| Configuration | Found the cause | Tool calls | Turns | Final stage |
|---|---|---:|---:|---|
| DataHub enabled | Yes | 24 | 13 | `WRITEBACK_COMPLETE` |
| DataHub disabled | Yes | 32 | 17 | `VERIFIED` |

With `BLACKBOX_DISABLE_DATAHUB=true`, the agent could read all five transforms. The harness relaxed the citation requirement and disabled writeback. One pair with different evidence requirements cannot establish how often DataHub helps or how it affects cost on a larger warehouse.

The original [architecture](docs/ARCHITECTURE.md), [acceptance checklist](docs/ACCEPTANCE.md), [demo script](docs/DEMO_SCRIPT.md), [rubric review](docs/JUDGE_SCORECARD.md) and [Figma designs](https://www.figma.com/design/8wzbrWC5OTte3iUgh66XOp) describe the submission. Use the [operator guide](docs/OPERATOR_REVIEW.md) for current behavior.

## License

[Apache-2.0](LICENSE)
