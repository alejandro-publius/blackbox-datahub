"""Tool layer for the investigator: deterministic implementations + anthropic tool
schemas + the evidence-gated state machine.

Every fact-producing tool automatically records an EvidenceItem carrying the raw
result, and returns its evidence_id to the model for citation. Workflow tools
(hypotheses, root cause, no-incident, repair) validate their inputs against the
recorded evidence before allowing stage transitions.
"""

from __future__ import annotations

import json
from typing import Any

from .. import candidate, repair, review, warehouse
from ..models import (
    EvidenceItem,
    Hypothesis,
    IncidentStage,
    IncidentState,
    Writeback,
)
from ..store import IncidentStore
from .evidence import ANOMALY_RATIO_THRESHOLD, all_clear_problem, confirmation_problems

MAX_RESULT_CHARS = 9000

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "name": "datahub_search",
        "description": "Search the DataHub metadata graph for datasets/metrics by name or business meaning. Returns urns, names, descriptions.",
        "input_schema": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    },
    {
        "name": "datahub_get_dataset",
        "description": "Fetch full DataHub context for a dataset urn: description, schema fields with documented meanings (the data contract), ownership, tags, custom properties.",
        "input_schema": {
            "type": "object",
            "properties": {"urn": {"type": "string"}},
            "required": ["urn"],
        },
    },
    {
        "name": "datahub_lineage",
        "description": "Traverse the DataHub lineage graph from an asset. Returns upstream/downstream nodes and edges (with column-level mappings where available).",
        "input_schema": {
            "type": "object",
            "properties": {
                "urn": {"type": "string"},
                "direction": {"type": "string", "enum": ["UPSTREAM", "DOWNSTREAM"]},
                "max_hops": {"type": "integer", "minimum": 1, "default": 3},
            },
            "required": ["urn", "direction"],
        },
    },
    {
        "name": "get_metric_history",
        "description": "Current value + 90-day daily history of the reported business metric, with healthy baseline overlay.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "compare_to_baseline",
        "description": "Compare recent daily revenue / median order value / order counts against the committed healthy baseline. Shows exactly when and how much metrics diverged.",
        "input_schema": {
            "type": "object",
            "properties": {"last_days": {"type": "integer", "default": 10}},
        },
    },
    {
        "name": "profile_column",
        "description": "Daily stats for one numeric column on a schema-qualified table. median_ratio compares the latest unsegmented median with the median of 28 daily medians (days -35 to -8). Segments and last_days affect only the displayed rows.",
        "input_schema": {
            "type": "object",
            "properties": {
                "table": {"type": "string"},
                "column": {"type": "string"},
                "segment_by": {"type": "string"},
                "last_days": {"type": "integer", "default": 14},
            },
            "required": ["table", "column"],
        },
    },
    {
        "name": "run_sql",
        "description": "Run a single read-only SQL query (DuckDB) against the warehouse. Use for targeted checks the other tools don't cover.",
        "input_schema": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    },
    {
        "name": "list_transforms",
        "description": "List the pipeline's SQL transformation files.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "read_transform",
        "description": "Read the SQL source of one pipeline transformation.",
        "input_schema": {
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
        },
    },
    {
        "name": "run_invariants",
        "description": "Run the pipeline's full data-quality invariant test suite against the current warehouse; returns pass/fail per test.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "record_hypothesis",
        "description": "Register a candidate explanation to investigate. target_urn = the DataHub urn of the suspected asset.",
        "input_schema": {
            "type": "object",
            "properties": {
                "description": {"type": "string"},
                "target_urn": {"type": "string"},
            },
            "required": ["description", "target_urn"],
        },
    },
    {
        "name": "update_hypothesis",
        "description": "Update a hypothesis after gathering evidence. Eliminating or confirming REQUIRES citing evidence_ids returned by fact tools.",
        "input_schema": {
            "type": "object",
            "properties": {
                "hypothesis_id": {"type": "string"},
                "status": {"type": "string", "enum": ["investigating", "eliminated", "confirmed"]},
                "confidence": {"type": "number"},
                "evidence_ids": {"type": "array", "items": {"type": "string"}},
                "note": {"type": "string"},
            },
            "required": ["hypothesis_id", "status", "confidence"],
        },
    },
    {
        "name": "confirm_root_cause",
        "description": "Declare the confirmed root cause. asset_urn must be the MOST UPSTREAM asset where the defect enters the pipeline (the true origin, not where it becomes visible). Cite a DataHub dataset or lineage result naming the asset and a profile_column result for its exact field showing an anomalous median_ratio on the KPI day.",
        "input_schema": {
            "type": "object",
            "properties": {
                "summary": {"type": "string", "description": "One dramatic, precise sentence."},
                "asset_urn": {"type": "string"},
                "field": {"type": "string"},
                "detail": {"type": "string", "description": "Full explanation with magnitudes and onset."},
                "evidence_ids": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["summary", "asset_urn", "field", "detail", "evidence_ids"],
        },
    },
    {
        "name": "declare_no_incident",
        "description": "Conclude the reported symptom is NOT a data incident. Cite get_metric_history or compare_to_baseline. The initial KPI, invariant suite and recorded baseline comparisons must support the all-clear.",
        "input_schema": {
            "type": "object",
            "properties": {
                "reasoning": {"type": "string"},
                "evidence_ids": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["reasoning", "evidence_ids"],
        },
    },
    {
        "name": "propose_repair",
        "description": "Propose one complete SQL transform. Use one CREATE OR REPLACE TABLE statement targeting the original table. The operator reviews the diff before execution in the web app. Automated evaluations test the proposal directly.",
        "input_schema": {
            "type": "object",
            "properties": {
                "file": {"type": "string", "description": "Repo-relative path, e.g. pipeline/transforms/stg_orders.sql"},
                "new_content": {"type": "string"},
                "reasoning": {"type": "string"},
            },
            "required": ["file", "new_content", "reasoning"],
        },
    },
    {
        "name": "finish",
        "description": "End the investigation with a final report (symptom → lineage → evidence → root cause → repair → verification), citing evidence ids.",
        "input_schema": {
            "type": "object",
            "properties": {"summary": {"type": "string"}},
            "required": ["summary"],
        },
    },
]


LAYER_BY_PREFIX = [
    ("raw_", "source"),
    ("stg_", "staging"),
    ("fct_", "marts"),
    ("dim_", "marts"),
    ("exec_", "metric"),
]


def infer_layer(name: str) -> str:
    n = name.lower().split(".")[-1]
    for prefix, layer in LAYER_BY_PREFIX:
        if n.startswith(prefix):
            return layer
    if "metric" in n or "dashboard" in n:
        return "metric"
    return "marts"


class ToolExecutor:
    def __init__(self, state: IncidentState, store: IncidentStore, allow_repair: bool = True):
        self.state = state
        self.store = store
        self.allow_repair = allow_repair
        self.finished = False

    # ------------------------------------------------------------------ utils

    def _save(self) -> None:
        self.store.save(self.state)

    def _advance(self, target: IncidentStage) -> None:
        if self.state.can_advance_to(target):
            self.state.stage = target

    # Default transport per evidence source; DataHub facts override this with the
    # concrete transport the client actually used (MCP server / ACK / GraphQL).
    _DEFAULT_TRANSPORT = {
        "warehouse": "duckdb",
        "pipeline": "pytest",
        "git": "git",
        "agent": "agent",
    }

    def _record(
        self,
        kind: str,
        source: str,
        title: str,
        detail: str,
        data: Any,
        transport: str | None = None,
    ) -> EvidenceItem:
        if transport is None:
            # DataHub clients report the transport they used as `via` on the payload.
            if isinstance(data, dict) and isinstance(data.get("via"), str):
                transport = data["via"]
            else:
                transport = self._DEFAULT_TRANSPORT.get(source)
        ev = EvidenceItem(
            kind=kind, source=source, title=title, detail=detail, data=data, transport=transport
        )
        self.state.evidence.append(ev)
        return ev

    def _set_node_status(self, urn: str, status: str, only_if: set[str] | None = None) -> None:
        node = self.state.node(urn)
        if node and (only_if is None or node.status in only_if):
            node.status = status  # type: ignore[assignment]

    def _downstream_of(self, urn: str) -> list[str]:
        out, frontier = [], [urn]
        while frontier:
            cur = frontier.pop()
            for e in self.state.edges:
                if e.source == cur and e.target not in out:
                    out.append(e.target)
                    frontier.append(e.target)
        return out

    @staticmethod
    def _table_stem(urn: str) -> str:
        """The bare table name a transform file is named after, e.g. the urn
        `...,staging.stg_orders,PROD)` -> `stg_orders`. Same split used to derive
        `asset_name` in t_confirm_root_cause, one step further (drop the layer
        prefix DataHub reports, e.g. `staging.`)."""
        name = urn.split(",")[-2] if "," in urn else urn
        return name.rsplit(".", 1)[-1].strip("()").lower()

    def _repair_target_mismatch(self, file: str) -> str | None:
        """None when `file` is the confirmed root cause's own transform, or —
        only when that asset has no transform of its own, i.e. it is a raw/source
        table nothing can edit directly — one of its immediate downstream
        transforms in the traversed lineage graph. Otherwise a message explaining
        the mismatch.

        This is evidence-grounded: it reads only the lineage graph the
        investigation actually traversed (`state.edges`) and the transforms
        actually on disk, never a claim the model made. Without it, nothing
        connects the file `propose_repair` patches to the asset `confirm_root_cause`
        blamed — a confirmed root cause on one table would not stop a repair (a
        real file write, a real warehouse rebuild, a real git commit, and on
        success a real DataHub writeback claiming the incident is resolved) aimed
        at a completely different, untouched one.
        """
        from pathlib import Path

        from .. import warehouse

        rc = self.state.root_cause
        assert rc is not None
        stem = Path(file).stem.lower()
        rc_stem = self._table_stem(rc.asset_urn)
        # Owner-confirmed: every transform file is named for the table it produces, dbt adapter included.
        if stem == rc_stem:
            return None
        if f"{rc_stem}.sql" in warehouse.list_transforms():
            return (
                f"{file!r} does not match the confirmed root cause's own transform "
                f"({rc_stem}.sql) — that asset has an editable transform, so the "
                "repair belongs there, not in a different file"
            )
        neighbor_stems = {
            self._table_stem(e.target) for e in self.state.edges if e.source == rc.asset_urn
        }
        if stem in neighbor_stems:
            return None
        return (
            f"{file!r} does not correspond to the confirmed root cause "
            f"({rc.asset_urn}, which has no transform of its own) or any of its "
            f"immediate downstream transforms in the traversed lineage "
            f"({sorted(neighbor_stems) or 'none traversed from it yet'}) — propose "
            "a repair at the diagnosed origin, not an unrelated or several-hops-"
            "downstream file"
        )

    def _result(self, payload: Any) -> str:
        s = json.dumps(payload, default=str)
        if len(s) > MAX_RESULT_CHARS:
            s = s[: MAX_RESULT_CHARS] + '... [truncated]"}'
        return s

    # --------------------------------------------------------------- dispatch

    def dispatch(self, name: str, args: dict[str, Any]) -> str:
        if self.finished or self.state.review or self.state.stage in (
            IncidentStage.FAILED, IncidentStage.NO_INCIDENT, IncidentStage.DECLINED
        ):
            return self._result({"error": "this investigation has ended"})
        try:
            handler = getattr(self, f"t_{name}", None)
            if handler is None:
                return self._result({"error": f"unknown tool {name}"})
            out = handler(**args)
            self._save()
            return self._result(out)
        except Exception as e:  # surface tool errors to the model, keep investigating
            self._save()
            return self._result({"error": f"{type(e).__name__}: {e}"})

    # ---------------------------------------------------------- DataHub tools

    def _datahub_disabled(self) -> dict | None:
        from ..config import settings

        if settings.blackbox_disable_datahub:
            return {"error": "DataHub is unavailable (metadata service unreachable)"}
        return None

    def t_datahub_search(self, query: str) -> Any:
        if err := self._datahub_disabled():
            return err
        from ..datahub import client as dh

        res = dh.search(query)
        self._advance(IncidentStage.CONTEXT_DISCOVERY)
        # search returns a list; the transport is reported per-hit
        via = next((r.get("via") for r in res if isinstance(r, dict) and r.get("via")), None)
        ev = self._record(
            "metadata", "datahub", f"DataHub search: “{query}”",
            f"{len(res)} entities matched", res, transport=via,
        )
        return {"evidence_id": ev.id, "results": res}

    def t_datahub_get_dataset(self, urn: str) -> Any:
        if err := self._datahub_disabled():
            return err
        from ..datahub import client as dh

        res = dh.get_dataset(urn)
        self._advance(IncidentStage.CONTEXT_DISCOVERY)
        ev = self._record(
            "metadata", "datahub", f"DataHub context: {res.get('name', urn)}",
            "schema + contract + ownership retrieved", res,
        )
        return {"evidence_id": ev.id, "dataset": res}

    def t_datahub_lineage(self, urn: str, direction: str, max_hops: int = 3) -> Any:
        if err := self._datahub_disabled():
            return err
        from ..datahub import client as dh

        res = dh.lineage(urn, direction=direction, max_hops=max_hops)
        # merge into the incident's graph view
        known = {n.urn for n in self.state.nodes}
        for n in res["nodes"]:
            if n["urn"] not in known:
                from ..models import LineageNode

                self.state.nodes.append(
                    LineageNode(
                        urn=n["urn"], name=n["name"],
                        platform=n.get("platform", "duckdb"),
                        layer=infer_layer(n["name"]), status="investigating",
                    )
                )
                known.add(n["urn"])
        known_edges = {(e.source, e.target) for e in self.state.edges}
        for e in res["edges"]:
            if (e["source"], e["target"]) not in known_edges:
                from ..models import ColumnMapping, LineageEdge

                cols = [ColumnMapping(**c) for c in e.get("columns", [])] or None
                self.state.edges.append(LineageEdge(source=e["source"], target=e["target"], columns=cols))
        self._advance(IncidentStage.LINEAGE_TRAVERSAL)
        ev = self._record(
            "lineage", "datahub", f"Lineage {direction.lower()} of {urn.split(',')[-2] if ',' in urn else urn}",
            f"{len(res['nodes'])} nodes / {len(res['edges'])} edges from DataHub",
            res,
        )
        return {"evidence_id": ev.id, "lineage": res}

    # -------------------------------------------------------- warehouse tools

    def t_get_metric_history(self) -> Any:
        snap = warehouse.get_metric_snapshot()
        ev = self._record(
            "baseline_comparison", "warehouse", "Metric history vs baseline",
            f"KPI {snap.kpi_day}: {snap.revenue:,.0f} vs expected {snap.expected_revenue:,.0f} "
            f"(ratio {snap.anomaly_ratio:.1f}x)",
            snap.model_dump(),
        )
        return {"evidence_id": ev.id, "metric": snap.model_dump()}

    def t_compare_to_baseline(self, last_days: int = 10) -> Any:
        res = warehouse.compare_to_baseline(last_days=last_days)
        anomalous = [
            c["day"] for c in res["comparisons"]
            if c["revenue_ratio"] is not None
            and not 1 / ANOMALY_RATIO_THRESHOLD <= c["revenue_ratio"] <= ANOMALY_RATIO_THRESHOLD
        ]
        ev = self._record(
            "baseline_comparison", "warehouse", f"Baseline comparison (last {last_days} days)",
            f"days outside normal revenue range: {anomalous or 'none'}", res,
        )
        self._maybe_evidence_stage()
        return {"evidence_id": ev.id, **res}

    def t_profile_column(
        self, table: str, column: str, segment_by: str | None = None, last_days: int = 14
    ) -> Any:
        res = warehouse.profile_column(table, column, segment_by=segment_by, last_days=last_days)
        seg = f" by {segment_by}" if segment_by else ""
        ev = self._record(
            "profile", "warehouse", f"Profile {table}.{column}{seg}",
            f"{len(res['days'])} day×segment rows", res,
        )
        self._maybe_evidence_stage()
        return {"evidence_id": ev.id, **res}

    def t_run_sql(self, query: str) -> Any:
        res = warehouse.run_sql(query)
        ev = self._record("sql", "warehouse", "Ad-hoc SQL", query.strip()[:200], res)
        self._maybe_evidence_stage()
        return {"evidence_id": ev.id, **res}

    def t_list_transforms(self) -> Any:
        return {"transforms": warehouse.list_transforms()}

    def t_read_transform(self, name: str) -> Any:
        res = warehouse.read_transform(name)
        ev = self._record("sql", "pipeline", f"Transform source: {res['file']}", "read", res)
        return {"evidence_id": ev.id, **res}

    def t_run_invariants(self) -> Any:
        report = warehouse.run_invariants()
        ev = self._record(
            "test", "pipeline", "Invariant suite",
            f"{report.passed}/{report.total} passed", report.model_dump(),
        )
        if self.state.tests_before is None:
            self.state.tests_before = report
        return {"evidence_id": ev.id, **report.model_dump()}

    def _maybe_evidence_stage(self) -> None:
        if self.state.hypotheses:
            self._advance(IncidentStage.EVIDENCE_COLLECTION)

    # --------------------------------------------------------- workflow tools

    def t_record_hypothesis(self, description: str, target_urn: str) -> Any:
        hyp = Hypothesis(description=description, target_urn=target_urn, status="proposed")
        self.state.hypotheses.append(hyp)
        self._advance(IncidentStage.HYPOTHESIS_GENERATION)
        self._set_node_status(target_urn, "suspicious", only_if={"healthy", "investigating"})
        return {"hypothesis_id": hyp.id}

    def t_update_hypothesis(
        self,
        hypothesis_id: str,
        status: str,
        confidence: float,
        evidence_ids: list[str] | None = None,
        note: str = "",
    ) -> Any:
        hyp = next((h for h in self.state.hypotheses if h.id == hypothesis_id), None)
        if hyp is None:
            return {"error": f"unknown hypothesis {hypothesis_id}"}
        evidence_ids = evidence_ids or []
        if status in ("eliminated", "confirmed"):
            missing = [e for e in evidence_ids if not self.state.evidence_by_id(e)]
            if not evidence_ids or missing:
                return {
                    "error": "eliminating/confirming a hypothesis requires valid evidence_ids "
                    f"(missing: {missing or 'none provided'})"
                }
        hyp.status = status  # type: ignore[assignment]
        hyp.confidence = max(0.0, min(1.0, confidence))
        hyp.evidence_ids = list(dict.fromkeys(hyp.evidence_ids + evidence_ids))
        if status == "eliminated":
            others = [h for h in self.state.hypotheses if h.target_urn == hyp.target_urn and h.id != hyp.id]
            if not any(o.status in ("proposed", "investigating", "confirmed") for o in others):
                self._set_node_status(hyp.target_urn, "healthy", only_if={"suspicious", "investigating"})
        if status == "investigating":
            self._set_node_status(hyp.target_urn, "suspicious", only_if={"healthy", "investigating"})
        return {"ok": True, "hypothesis": hyp.model_dump()}

    def t_confirm_root_cause(
        self, summary: str, asset_urn: str, field: str, detail: str, evidence_ids: list[str]
    ) -> Any:
        from ..config import settings

        cited = [self.state.evidence_by_id(e) for e in evidence_ids]
        if any(c is None for c in cited):
            return {"error": "one or more evidence_ids do not exist"}
        if self.state.root_cause is not None or not self.state.can_advance_to(IncidentStage.ROOT_CAUSE_CONFIRMED):
            return {"error": "cannot replace a confirmed or terminal diagnosis"}
        problems = confirmation_problems(
            self.state, cited, asset_urn, field, require_datahub=not settings.blackbox_disable_datahub
        )
        if problems:
            return {"error": "root cause NOT accepted: " + "; ".join(problems)}
        if self.state.input_revision:
            candidate.require_current(self.state)
        from ..models import RootCause

        self.state.root_cause = RootCause(
            summary=summary, asset_urn=asset_urn, field=field, detail=detail, evidence_ids=evidence_ids
        )
        self._advance(IncidentStage.ROOT_CAUSE_CONFIRMED)
        self._set_node_status(asset_urn, "root_cause")
        for urn in self._downstream_of(asset_urn):
            self._set_node_status(urn, "affected", only_if={"healthy", "investigating", "suspicious"})
        for h in self.state.hypotheses:
            if h.target_urn == asset_urn and h.status != "eliminated":
                h.status = "confirmed"
                h.confidence = max(h.confidence, 0.95)
        # DataHub records the supported diagnosis. The repair still needs review.
        try:
            from ..datahub import writeback as wb_mod

            wb = wb_mod.raise_incident(self.state)
            self.state.writeback = wb
            self._record("writeback", "datahub", "DataHub acknowledged the incident", wb.detail, wb.model_dump())
        except Exception as e:
            self._record("writeback", "datahub", "DataHub incident raise failed", str(e), None)
        return {"ok": True, "message": "root cause accepted with machine-checked evidence"}

    def t_declare_no_incident(self, reasoning: str, evidence_ids: list[str]) -> Any:
        cited = [self.state.evidence_by_id(e) for e in evidence_ids]
        if any(c is None for c in cited) or not cited:
            return {"error": "declare_no_incident requires valid evidence_ids"}
        if problem := all_clear_problem(self.state, cited):
            return {"error": f"declare_no_incident NOT accepted: {problem}"}
        if self.state.input_revision:
            candidate.require_current(self.state)
        self.state.stage = IncidentStage.NO_INCIDENT
        self.state.final_summary = reasoning
        for n in self.state.nodes:
            if n.status in ("investigating", "suspicious"):
                n.status = "healthy"
        self.finished = True
        return {"ok": True}

    def t_propose_repair(self, file: str, new_content: str, reasoning: str) -> Any:
        if self.state.review:
            return {"error": "a proposal is already recorded for this incident"}
        if self.state.root_cause is None:
            return {"error": "confirm_root_cause before proposing a repair"}
        if self.state.stage not in (
            IncidentStage.ROOT_CAUSE_CONFIRMED, IncidentStage.REPAIR_GENERATED, IncidentStage.REPAIR_TESTING
        ):
            return {"error": "cannot propose a repair after a terminal decision"}
        if not self.allow_repair:
            return {
                "error": "repair phase not yet authorized by the operator — summarize the confirmed "
                "root cause with finish(...); the repair will be launched as a separate phase"
            }
        mismatch = self._repair_target_mismatch(file)
        if mismatch:
            return {"error": "repair NOT accepted: " + mismatch}
        patch = repair.propose_patch(file, new_content, reasoning)
        self.state.patch = patch
        self._advance(IncidentStage.REPAIR_GENERATED)
        self._record("patch", "git", f"Patch proposed: {file}", reasoning[:300], {"diff": patch.diff})
        if self.state.operator:
            self.state.review = review.request_review(self.state)
            self.finished = True
            self._save()
            return {"review_required": True, "message": "draft saved. No SQL has been applied"}
        self._save()

        return self.verify_proposal()

    def verify_proposal(self) -> Any:
        """Execute the recorded candidate. Only the controller can call this method."""
        patch = self.state.patch
        if not self.allow_repair or self.state.root_cause is None or not patch or patch.status != "proposed":
            raise ValueError("verification requires a pending proposal")
        if self.state.operator or self.state.review:
            if not self.state.review or self.state.review.decision != "approved":
                raise ValueError("review the proposal before verification")
            review.require_fresh(self.state)
        if mismatch := self._repair_target_mismatch(patch.file):
            raise ValueError(mismatch)
        self._advance(IncidentStage.REPAIR_TESTING)
        self.state.final_summary = None
        patch.status = "testing"
        self._save()

        report, snapshot, ok = candidate.verify_and_install(self.state)
        self.state.tests_after = report
        self.state.metric_after = snapshot
        if snapshot is None:
            patch.status = "rejected"
            self._record(
                "test", "pipeline", "Candidate build failed", "No post-repair KPI was produced.",
                {"tests": report.model_dump(), "metric": None},
            )
            return {"verified": False, "tests": report.model_dump(), "message": "build failed"}
        self._record(
            "test", "pipeline", "Post-repair verification",
            f"{report.passed}/{report.total} tests passed; KPI ratio {snapshot.anomaly_ratio:.2f}x",
            {"tests": report.model_dump(), "metric": snapshot.model_dump()},
        )
        if not ok:
            patch.status = "rejected"
            # The attempted candidate stayed in a temporary fixture. Its KPI
            # belongs to the evidence above, never to the live dashboard.
            self.state.metric_after = None
            return {
                "verified": False,
                "tests": report.model_dump(),
                "kpi_anomaly_ratio": snapshot.anomaly_ratio,
                "message": "verification FAILED — analyze the failures and propose a better repair",
            }

        patch.status = "verified"
        self._advance(IncidentStage.VERIFIED)
        rc_urn = self.state.root_cause.asset_urn
        self._set_node_status(rc_urn, "repaired")
        for urn in self._downstream_of(rc_urn):
            self._set_node_status(urn, "healthy", only_if={"affected", "suspicious", "investigating"})
        self._save()
        # real git artifact
        try:
            artifact = repair.make_git_artifact(
                patch, self.state.id, self.state.root_cause.summary[:70]
            )
            self.state.git_artifact = artifact
            self._record(
                "patch", "git", f"Fix committed on branch {artifact.branch}",
                artifact.diff_stat, artifact.model_dump(),
            )
        except Exception as e:
            self._record("patch", "git", "Git artifact creation failed", str(e), None)
        self._save()
        # Optional, opt-in (BLACKBOX_CREATE_PR): publish the verified fix as a real
        # GitHub PR. This runs strictly AFTER verification and is fully isolated —
        # any failure becomes an evidence item and the incident stays VERIFIED.
        if self.state.git_artifact is not None:
            try:
                pr = repair.publish_repair_pr(self.state, self.state.git_artifact)
                if pr.get("status") != "disabled":
                    self._record("patch", "git", pr["title"], pr["detail"], pr)
            except Exception as e:  # defence in depth: publish_repair_pr never raises
                self._record(
                    "patch", "git", "PR publication failed", f"{type(e).__name__}: {e}", None
                )
            self._save()
        # durable writeback into DataHub
        try:
            from ..datahub import writeback

            if not self.state.git_artifact:
                raise ValueError("The repair passed locally, but Git did not record it. DataHub update withheld.")
            if self.state.review:
                repair.require_installed(patch)
            wb = writeback.resolve_incident(self.state)
        except Exception as e:
            old = self.state.writeback
            wb = Writeback(incident_urn=old.incident_urn if old else None, status="partial", detail=str(e))
        self.state.writeback = wb
        self._record("writeback", "datahub", "DataHub writeback", wb.detail, wb.model_dump())
        if wb.status == "complete" and wb.incident_urn:
            self._advance(IncidentStage.WRITEBACK_COMPLETE)
        message = (
            "The verified repair was committed and the DataHub update was confirmed."
            if self.state.stage == IncidentStage.WRITEBACK_COMPLETE
            else "The local repair passed verification. The DataHub update is incomplete."
        )
        if self.state.review:
            self.state.final_summary = message
        self._save()
        return {
            "verified": True,
            "tests": report.model_dump(),
            "kpi_anomaly_ratio": snapshot.anomaly_ratio,
            "git": self.state.git_artifact.model_dump() if self.state.git_artifact else None,
            "writeback": self.state.writeback.model_dump() if self.state.writeback else None,
            "message": message,
        }

    def t_finish(self, summary: str) -> Any:
        self.state.final_summary = summary
        self.finished = True
        return {"ok": True}
