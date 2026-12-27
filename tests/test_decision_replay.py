"""Exercise both sides of the decision with real DuckDB measurements.

These are tests of deterministic tool calls on a synthetic pipeline. The
archived runs supply the traversed lineage and preflight reports. The original
profiles predate the comparison rule and are re-measured from scratch.
"""

from pathlib import Path

import pytest

from blackbox import warehouse
from blackbox.agent.evidence import diagnosis_supported
from blackbox.agent.tools import ToolExecutor
from blackbox.config import settings
from blackbox.datahub import writeback
from blackbox.models import IncidentStage, IncidentState, Writeback
from blackbox.store import IncidentStore
from pipeline.generate_sources import generate
from pipeline.run import build

ARTIFACTS = Path(__file__).resolve().parents[1] / "evals/results/artifacts"
INCIDENT = ARTIFACTS / "run_0007/positive_incident_t1/inc_f8ca59e61c.json"
HEALTHY = ARTIFACTS / "run_0009/control_no_incident_t1/inc_d12741d077.json"


@pytest.mark.parametrize("mode", ["healthy", "incident"])
def test_two_decisions_on_the_same_source_column(mode, tmp_path, monkeypatch):
    sources, db = tmp_path / "sources", tmp_path / "warehouse"
    generate(mode, sources, db)
    build(sources, db)
    monkeypatch.setattr(settings, "warehouse_path", db / "blackbox.duckdb")
    monkeypatch.setattr(settings, "metric_snapshot_path", db / "metric_snapshot.json")
    monkeypatch.setattr(settings, "blackbox_disable_datahub", False)
    writes = []

    def record_only(state):
        writes.append(state.id)
        return Writeback(status="raised", incident_urn="urn:li:incident:test")

    monkeypatch.setattr(writeback, "raise_incident", record_only)
    archive = INCIDENT if mode == "incident" else HEALTHY
    recorded = IncidentState.model_validate_json(archive.read_text())
    lineage = next(e for e in recorded.evidence if e.kind == "lineage")
    # Start before diagnosis. Do not reuse a verdict, patch, or post-repair measurement.
    state = IncidentState(
        report_text=recorded.report_text,
        nodes=[node.model_copy(update={"status": "investigating"}) for node in recorded.nodes],
        edges=recorded.edges,
        evidence=[lineage],
        metric_before=warehouse.get_metric_snapshot(),
        tests_before=recorded.tests_before,
    )
    assert state.metric_before.anomaly_ratio == recorded.metric_before.anomaly_ratio
    executor = ToolExecutor(state, IncidentStore(tmp_path / "incidents"), allow_repair=False)
    baseline = executor.t_compare_to_baseline(last_days=10)
    profile = executor.t_profile_column("raw.raw_orders", "amount", segment_by="payment_processor")
    unsegmented = warehouse.profile_column("raw.raw_orders", "amount", last_days=1)
    assert profile["reference_days"] == 28
    assert profile["median_ratio"] == unsegmented["median_ratio"]
    urn = next(n.urn for n in state.nodes if n.name == "raw.raw_orders")
    citations = [lineage.id, profile["evidence_id"], baseline["evidence_id"]]

    if mode == "healthy":
        assert 0.9 < profile["median_ratio"] < 1.1
        assert "error" in executor.t_confirm_root_cause("unit change", urn, "amount", "", citations)
        assert executor.t_declare_no_incident("in range", citations)["ok"]
        assert state.stage == IncidentStage.NO_INCIDENT
        assert writes == []
    else:
        assert profile["median_ratio"] > 90
        assert "error" in executor.t_declare_no_incident("in range", citations)
        assert executor.t_confirm_root_cause("unit change", urn, "amount", "", citations)["ok"]
        assert state.stage == IncidentStage.ROOT_CAUSE_CONFIRMED
        assert writes == [state.id]
        assert diagnosis_supported(state)
        state.root_cause.evidence_ids.remove(profile["evidence_id"])
        assert not diagnosis_supported(state)
    assert state.patch is None
