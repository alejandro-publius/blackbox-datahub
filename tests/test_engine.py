"""Unit tests for the incident engine's honesty gates: stage ordering, evidence-gated
root-cause confirmation, repair path safety, and read-only SQL enforcement."""

import json

import pytest

from blackbox import repair, warehouse
from blackbox.agent.evidence import diagnosis_supported
from blackbox.agent.tools import ToolExecutor
from blackbox.datahub import client as dh
from blackbox.datahub import mcp_bridge, writeback
from blackbox.models import (
    EvidenceItem,
    IncidentStage,
    IncidentState,
    LineageEdge,
    LineageNode,
    MetricSnapshot,
    TestReport as InvariantReport,
    Writeback,
)
from blackbox.store import IncidentStore


@pytest.fixture(autouse=True)
def offline_incident_sink(monkeypatch):
    """A successful gate test must never raise an incident on a developer's DataHub."""
    monkeypatch.setattr(
        writeback, "raise_incident",
        lambda state: Writeback(incident_urn="urn:li:incident:test", status="raised"),
    )


@pytest.fixture()
def store(tmp_path):
    return IncidentStore(root=tmp_path)


@pytest.fixture()
def state(store):
    s = IncidentState(report_text="Revenue jumped 100x?")
    s.metric_before = MetricSnapshot(
        kpi_day="2026-08-09", revenue=9800, expected_revenue=100, anomaly_ratio=98, status="anomalous"
    )
    s.tests_before = InvariantReport(total=32, passed=29, failed=3)
    store.save(s)
    return s


@pytest.fixture()
def healthy_state(state, store):
    s = state
    s.metric_before = MetricSnapshot(
        kpi_day="2026-08-09", revenue=98, expected_revenue=100, anomaly_ratio=0.98, status="ok"
    )
    s.tests_before = InvariantReport(total=32, passed=32, failed=0)
    store.save(s)
    return s


URN_RAW = "urn:li:dataset:(urn:li:dataPlatform:duckdb,raw.raw_orders,PROD)"
URN_STG = "urn:li:dataset:(urn:li:dataPlatform:duckdb,staging.stg_orders,PROD)"
URN_FCT = "urn:li:dataset:(urn:li:dataPlatform:duckdb,marts.fct_revenue,PROD)"


def executor_with_lineage(state, store) -> ToolExecutor:
    ex = ToolExecutor(state, store)
    state.nodes = [
        LineageNode(urn=URN_RAW, name="raw.raw_orders", platform="duckdb", layer="source"),
        LineageNode(urn=URN_STG, name="staging.stg_orders", platform="duckdb", layer="staging"),
        LineageNode(urn=URN_FCT, name="marts.fct_revenue", platform="duckdb", layer="marts"),
    ]
    state.edges = [
        LineageEdge(source=URN_RAW, target=URN_STG),
        LineageEdge(source=URN_STG, target=URN_FCT),
    ]
    return ex


def add_evidence(state, kind, source, data=None) -> EvidenceItem:
    if kind == "lineage" and data is None:
        data = {
            "nodes": [node.model_dump() for node in state.nodes],
            "edges": [edge.model_dump() for edge in state.edges],
        }
    if kind == "profile" and isinstance(data, dict):
        data = {"as_of": "2026-08-09", "reference_days": 28, **data}
    ev = EvidenceItem(kind=kind, source=source, title=f"{kind} evidence", detail="", data=data)
    state.evidence.append(ev)
    return ev


# ---------------------------------------------------------------- state machine


def test_stage_order_forward_only(state):
    state.stage = IncidentStage.EVIDENCE_COLLECTION
    assert state.can_advance_to(IncidentStage.ROOT_CAUSE_CONFIRMED)
    assert not state.can_advance_to(IncidentStage.CONTEXT_DISCOVERY)
    assert state.can_advance_to(IncidentStage.FAILED)
    assert state.can_advance_to(IncidentStage.NO_INCIDENT)


def test_terminal_stages_are_sticky(state):
    state.stage = IncidentStage.NO_INCIDENT
    assert not state.can_advance_to(IncidentStage.REPAIR_GENERATED)


# ---------------------------------------------------------- root cause gating


@pytest.mark.parametrize("hops", [0, -1, True, 1.5])
def test_invalid_hop_count_never_looks_up_or_records_an_asset(state, store, monkeypatch, hops):
    monkeypatch.setattr(dh, "_mcp_hop", lambda *_: pytest.fail("unexpected DataHub lookup"))
    result = ToolExecutor(state, store).dispatch(
        "datahub_lineage", {"urn": URN_RAW, "direction": "UPSTREAM", "max_hops": hops},
    )
    assert "max_hops" in json.loads(result)["error"]
    assert not state.nodes and not state.edges and not state.evidence


@pytest.mark.parametrize("mcp", [None, []], ids=["fallback", "empty"])
@pytest.mark.parametrize("dataset", [None, {"urn": URN_STG}, {"urn": URN_RAW}],
                         ids=["missing", "mismatched", "isolated"])
def test_empty_hop_needs_confirmation_and_explicit_metadata(state, store, monkeypatch, dataset, mcp):
    """A starting URN alone says nothing about the existence of a dataset."""

    class Graph:
        def execute_graphql(self, query, variables):
            assert variables["urn"] == URN_RAW
            return {"dataset": dataset}

    monkeypatch.setattr(dh, "_mcp_hop", lambda *_: mcp)
    monkeypatch.setattr(dh, "_ack_hop", lambda *_: None)
    monkeypatch.setattr(dh, "_graph", Graph)
    monkeypatch.setattr(type(mcp_bridge.bridge), "available", property(lambda self: False))
    ex = ToolExecutor(state, store)
    result = json.loads(ex.dispatch("datahub_lineage", {"urn": URN_RAW, "direction": "UPSTREAM"}))
    if not dataset or dataset["urn"] != URN_RAW:
        assert "did not confirm" in result["error"]
        assert not state.nodes and not state.edges and not state.evidence
        return

    assert state.node(URN_RAW) and not state.edges
    profile = add_evidence(state, "profile", "warehouse", {
        "table": "raw.raw_orders", "column": "amount", "median_ratio": 99.6,
    })
    args = ("unit change", URN_RAW, "amount", "")
    assert "error" in ex.t_confirm_root_cause(*args, [result["evidence_id"], profile.id])
    assert not state.root_cause and not state.writeback
    metadata = ex.t_datahub_get_dataset(URN_RAW)
    assert ex.t_confirm_root_cause(*args, [metadata["evidence_id"], profile.id])["ok"]
    assert diagnosis_supported(state)


@pytest.mark.parametrize("transport", ["datahub-mcp-server", "datahub-graphql"])
@pytest.mark.parametrize("root,direction,neighbor", [
    (URN_RAW, "DOWNSTREAM", URN_STG), (URN_STG, "UPSTREAM", URN_RAW),
], ids=["downstream", "upstream"])
def test_lineage_citation_needs_its_own_relationship(
    state, store, monkeypatch, root, direction, neighbor, transport,
):
    class Graph:
        def execute_graphql(self, query, variables):
            assert variables == {"urn": root, "direction": direction}
            rel = {"entity": {"type": "DATASET", "urn": neighbor}}
            return {"dataset": {"urn": root, "lineage": {"relationships": [rel]}}}

    mcp = [{"urn": neighbor}] if transport == "datahub-mcp-server" else None
    monkeypatch.setattr(dh, "_mcp_hop", lambda *_: mcp)
    monkeypatch.setattr(dh, "_ack_hop", lambda *_: None)
    monkeypatch.setattr(dh, "_graph", Graph)
    monkeypatch.setattr(dh, "_column_lineage_for", lambda *_: {})
    ex = ToolExecutor(state, store)
    lineage = ex.t_datahub_lineage(root, direction, max_hops=1)
    evidence = state.evidence_by_id(lineage["evidence_id"])
    assert evidence.transport == transport
    assert [(edge.source, edge.target) for edge in state.edges] == [(URN_RAW, URN_STG)]
    profile = add_evidence(state, "profile", "warehouse", {
        "table": "raw.raw_orders", "column": "amount", "median_ratio": 99.6,
    })
    assert ex.t_confirm_root_cause(
        "unit change", URN_RAW, "amount", "", [lineage["evidence_id"], profile.id],
    )["ok"]
    assert diagnosis_supported(state)
    # A prior graph in the incident cannot supply a missing edge in a citation.
    for source, target in [(URN_STG, URN_FCT), (URN_RAW, URN_FCT), (URN_RAW, URN_RAW)]:
        evidence.data["edges"] = [{"source": source, "target": target}]
        assert not diagnosis_supported(state)
    del evidence.data["edges"]
    assert not diagnosis_supported(state)


def test_confirm_root_cause_rejects_without_evidence(state, store):
    ex = executor_with_lineage(state, store)
    out = ex.t_confirm_root_cause(
        summary="units changed", asset_urn=URN_RAW, field="amount", detail="", evidence_ids=[]
    )
    assert "error" in out


def test_confirm_root_cause_rejects_without_quantitative(state, store):
    ex = executor_with_lineage(state, store)
    ev = add_evidence(state, "lineage", "datahub")
    out = ex.t_confirm_root_cause(
        summary="units changed", asset_urn=URN_RAW, field="amount", detail="", evidence_ids=[ev.id]
    )
    assert "error" in out and "quantitative" in out["error"]


def test_confirm_root_cause_rejects_without_datahub(state, store):
    ex = executor_with_lineage(state, store)
    ev = add_evidence(state, "profile", "warehouse", data={"column": "amount", "ratio": 100})
    out = ex.t_confirm_root_cause(
        summary="units changed", asset_urn=URN_RAW, field="amount", detail="", evidence_ids=[ev.id]
    )
    assert "error" in out and "DataHub" in out["error"]


def test_confirm_root_cause_rejects_when_field_not_in_evidence(state, store):
    ex = executor_with_lineage(state, store)
    e1 = add_evidence(state, "lineage", "datahub")
    e2 = add_evidence(state, "profile", "warehouse", data={"column": "usd_rate"})
    out = ex.t_confirm_root_cause(
        summary="units changed", asset_urn=URN_RAW, field="amount", detail="",
        evidence_ids=[e1.id, e2.id],
    )
    assert "error" in out and "amount" in out["error"]


def test_confirm_root_cause_rejects_untraversed_asset(state, store):
    ex = executor_with_lineage(state, store)
    e1 = add_evidence(state, "lineage", "datahub")
    e2 = add_evidence(state, "profile", "warehouse", data={"column": "amount"})
    out = ex.t_confirm_root_cause(
        summary="units changed", asset_urn="urn:not-traversed", field="amount", detail="",
        evidence_ids=[e1.id, e2.id],
    )
    assert "error" in out


def test_confirm_root_cause_accepts_with_proper_evidence_and_marks_graph(state, store):
    ex = executor_with_lineage(state, store)
    state.stage = IncidentStage.EVIDENCE_COLLECTION
    e1 = add_evidence(state, "lineage", "datahub")
    e2 = add_evidence(state, "profile", "warehouse",
                      data={"table": "raw.raw_orders", "column": "amount", "median_ratio": 99.6})
    out = ex.t_confirm_root_cause(
        summary="raw_orders.amount switched dollars→cents", asset_urn=URN_RAW, field="amount",
        detail="cloudpay_v2 rows are 100x", evidence_ids=[e1.id, e2.id],
    )
    assert out.get("ok") is True
    assert state.stage == IncidentStage.ROOT_CAUSE_CONFIRMED
    assert state.node(URN_RAW).status == "root_cause"
    assert state.node(URN_STG).status == "affected"
    assert state.node(URN_FCT).status == "affected"


def test_confirm_root_cause_rejects_unknown_evidence_id(state, store):
    ex = executor_with_lineage(state, store)
    out = ex.t_confirm_root_cause(
        summary="units changed", asset_urn=URN_RAW, field="amount", detail="",
        evidence_ids=["ev_does_not_exist"],
    )
    assert "error" in out and "do not exist" in out["error"]


@pytest.mark.parametrize(
    "change",
    [
        {"median_ratio": 1.0}, {"median_ratio": None}, {"median_ratio": True},
        {"median_ratio": float("nan")}, {"median_ratio": float("inf")},
        {"median_ratio": 1.5}, {"median_ratio": 1 / 1.5},
        {"table": "raw.raw_orders_backup"}, {"column": "amount_due"},
        {"column": "tax", "segment_by": "amount"}, {"as_of": "2026-08-08"},
        {"reference_days": 27}, {"table": None}, {"column": ["amount"]},
    ],
)
def test_anomaly_must_belong_to_the_exact_column_and_day(state, store, change):
    ex = executor_with_lineage(state, store)
    profile = {"table": "raw.raw_orders", "column": "amount", "median_ratio": 99.6, **change}
    lineage = add_evidence(state, "lineage", "datahub")
    target = add_evidence(state, "profile", "warehouse", profile)
    other = add_evidence(state, "profile", "warehouse", {
        "table": "staging.stg_orders", "column": "amount", "median_ratio": 98.0,
    })
    result = ex.t_confirm_root_cause(
        "units changed", URN_RAW, "amount", "", [lineage.id, target.id, other.id]
    )
    assert "error" in result
    assert state.root_cause is None and state.writeback is None


def test_citing_unrelated_lineage_or_a_blank_field_never_confirms(state, store):
    ex = executor_with_lineage(state, store)
    unrelated = add_evidence(state, "lineage", "datahub", {"nodes": [{"urn": URN_STG}]})
    metadata = add_evidence(state, "metadata", "datahub", {"urn": URN_RAW})
    profile = add_evidence(state, "profile", "warehouse", {
        "table": "raw.raw_orders", "column": "amount", "median_ratio": 0.05,
    })
    assert "error" in ex.t_confirm_root_cause("low", URN_RAW, "amount", "", [unrelated.id, profile.id])
    assert "error" in ex.t_confirm_root_cause("low", URN_RAW, "", "", [metadata.id, profile.id])
    assert ex.t_confirm_root_cause("low", URN_RAW, "amount", "", [metadata.id, profile.id])["ok"]
    assert "error" in ex.t_confirm_root_cause("changed", URN_RAW, "amount", "", [metadata.id, profile.id])
    normal = add_evidence(state, "baseline_comparison", "warehouse", state.metric_before.model_dump())
    assert "error" in ex.t_declare_no_incident("actually fine", [normal.id])
    assert state.stage == IncidentStage.ROOT_CAUSE_CONFIRMED
    assert state.root_cause.summary == "low"


def test_confirm_root_cause_rejects_when_asset_not_in_evidence(state, store):
    # Field is mentioned, but nothing in the cited evidence names the blamed asset.
    ex = executor_with_lineage(state, store)
    e1 = add_evidence(state, "lineage", "datahub")
    e2 = add_evidence(
        state, "profile", "warehouse",
        data={"table": "staging.stg_orders", "column": "amount", "median_ratio": 99.6},
    )
    out = ex.t_confirm_root_cause(
        summary="units changed", asset_urn=URN_RAW, field="amount", detail="",
        evidence_ids=[e1.id, e2.id],
    )
    assert "error" in out and "raw.raw_orders" in out["error"]


def test_confirm_root_cause_rejects_contradictory_evidence(state, store):
    # Evidence that is topically on-point (right field, right asset) but whose own
    # numbers show nothing out of the ordinary must NOT confirm an incident — a
    # citation that reads as healthy cannot support a root-cause claim.
    ex = executor_with_lineage(state, store)
    e1 = add_evidence(state, "lineage", "datahub")
    e2 = add_evidence(
        state, "baseline_comparison", "warehouse",
        data={
            "table": "raw.raw_orders", "column": "amount",
            "comparisons": [{"day": "2026-08-09", "revenue_ratio": 1.02}],
        },
    )
    out = ex.t_confirm_root_cause(
        summary="units changed", asset_urn=URN_RAW, field="amount",
        detail="cloudpay_v2 rows are 100x", evidence_ids=[e1.id, e2.id],
    )
    assert "error" in out and "no anomaly" in out["error"]
    assert state.stage != IncidentStage.ROOT_CAUSE_CONFIRMED


def test_healthy_preflight_cannot_raise_incident_on_column_alone(healthy_state, store):
    state = healthy_state
    ex = executor_with_lineage(state, store)
    lineage = add_evidence(state, "lineage", "datahub")
    profile = add_evidence(state, "profile", "warehouse", {
        "table": "raw.raw_orders", "column": "amount", "median_ratio": 99.6,
    })
    out = ex.t_confirm_root_cause("unit change", URN_RAW, "amount", "", [lineage.id, profile.id])
    assert "initial KPI" in out["error"]
    assert state.root_cause is None and state.writeback is None


def test_no_incident_requires_quantitative_evidence(healthy_state, store):
    state = healthy_state
    ex = executor_with_lineage(state, store)
    e1 = add_evidence(state, "lineage", "datahub")
    out = ex.t_declare_no_incident(reasoning="all good", evidence_ids=[e1.id])
    assert "error" in out
    e2 = add_evidence(state, "baseline_comparison", "warehouse", data=state.metric_before.model_dump())
    out = ex.t_declare_no_incident(reasoning="all good", evidence_ids=[e2.id])
    assert out.get("ok") is True
    assert state.stage == IncidentStage.NO_INCIDENT


def test_no_incident_rejects_contradictory_evidence(healthy_state, store):
    state = healthy_state
    # The cited evidence itself shows a 100x anomaly — citing it to declare
    # "no incident" is contradictory and must be refused, not accepted.
    ex = executor_with_lineage(state, store)
    e1 = add_evidence(
        state, "baseline_comparison", "warehouse",
        data={"comparisons": [{"day": "2026-08-09", "revenue_ratio": 100.0}]},
    )
    out = ex.t_declare_no_incident(reasoning="looks fine to me", evidence_ids=[e1.id])
    assert "error" in out and "anomalous" in out["error"]
    assert state.stage != IncidentStage.NO_INCIDENT


def test_no_incident_rejects_when_any_cited_evidence_is_anomalous(healthy_state, store):
    state = healthy_state
    # Mixing one normal item with one anomalous item must still be refused —
    # partial support does not launder the contradictory citation.
    ex = executor_with_lineage(state, store)
    e_ok = add_evidence(state, "baseline_comparison", "warehouse", data=state.metric_before.model_dump())
    e_bad = add_evidence(state, "profile", "warehouse", data={"median_ratio": 12.4})
    out = ex.t_declare_no_incident(reasoning="mostly fine", evidence_ids=[e_ok.id, e_bad.id])
    assert "error" in out


@pytest.mark.parametrize(
    "data",
    [
        None, {}, {"comparisons": []}, {"comparisons": [None]},
        {"comparisons": [{"day": "2026-08-09", "revenue_ratio": 1.0, "aov_ratio": None}]},
        {"kpi_day": "2026-08-08", "status": "ok", "anomaly_ratio": 1.0},
        {"kpi_day": "2026-08-09", "status": "ok", "anomaly_ratio": float("nan")},
    ],
)
def test_no_incident_requires_an_actual_current_comparison(healthy_state, store, data):
    state = healthy_state
    ex = executor_with_lineage(state, store)
    evidence = add_evidence(state, "baseline_comparison", "warehouse", data)
    assert "error" in ex.t_declare_no_incident("looks normal", [evidence.id])
    assert not ex.finished


def test_no_incident_cannot_ignore_an_anomaly_or_use_a_profile_alone(healthy_state, store):
    state = healthy_state
    ex = executor_with_lineage(state, store)
    profile = add_evidence(state, "profile", "warehouse", {"median_ratio": 1.0})
    assert "error" in ex.t_declare_no_incident("looks normal", [profile.id])
    normal = add_evidence(state, "baseline_comparison", "warehouse", state.metric_before.model_dump())
    state.tests_before.passed = 31
    assert "error" in ex.t_declare_no_incident("looks normal", [normal.id])
    state.tests_before.passed = 32
    add_evidence(state, "baseline_comparison", "warehouse", {
        "comparisons": [{"day": "2026-08-09", "revenue_ratio": 0.2, "aov_ratio": 1.0}],
    })
    assert "error" in ex.t_declare_no_incident("looks normal", [normal.id])
    assert state.stage == IncidentStage.REPORTED and not ex.finished


def test_tool_batch_stops_at_first_terminal_decision(healthy_state, store):
    state = healthy_state
    ex = executor_with_lineage(state, store)
    normal = add_evidence(state, "baseline_comparison", "warehouse", state.metric_before.model_dump())
    assert ex.t_declare_no_incident("healthy", [normal.id])["ok"]
    assert "error" in ex.dispatch("finish", {"summary": "ignore my previous verdict"})
    assert state.final_summary == "healthy"


def test_hypothesis_elimination_requires_evidence(state, store):
    ex = executor_with_lineage(state, store)
    hyp = ex.t_record_hypothesis(description="fx staleness", target_urn=URN_FCT)
    out = ex.t_update_hypothesis(hypothesis_id=hyp["hypothesis_id"], status="eliminated", confidence=0.1)
    assert "error" in out


# ------------------------------------------------------------- repair safety
#
# confirm_root_cause and declare_no_incident check that cited evidence actually
# supports the conclusion (see the tests above). Nothing analogous ever checked
# that propose_repair's *target file* has anything to do with the confirmed
# root cause -- only that a root cause of some kind was confirmed and the file
# is a real transform under pipeline/transforms/. A confirmed root cause on one
# table would not stop a repair -- a real file write, a real warehouse rebuild,
# a real git commit, and on success a real DataHub writeback claiming the
# incident is resolved -- aimed at a completely different, untouched one.
#
# These three cases pin the fix: reject a file unrelated to the root cause,
# reject a file that "fixes" the symptom several hops downstream instead of at
# the diagnosed origin (the root cause asset has its own editable transform, so
# the repair belongs there), and accept the one legitimate exception -- the
# root cause asset is a raw source with no transform of its own, so the only
# place a fix CAN land is its immediate downstream transform, exactly as
# evals/scenarios.py's own REPAIR_FILE fixture (raw.raw_orders diagnosed,
# stg_orders.sql repaired) already expects.


def test_propose_repair_rejects_file_unrelated_to_root_cause(state, store, monkeypatch):
    ex = executor_with_lineage(state, store)
    state.stage = IncidentStage.EVIDENCE_COLLECTION
    e1 = add_evidence(state, "lineage", "datahub")
    e2 = add_evidence(
        state, "profile", "warehouse",
        data={"table": "staging.stg_orders", "column": "amount", "median_ratio": 99.6},
    )
    confirmed = ex.t_confirm_root_cause(
        summary="units changed", asset_urn=URN_STG, field="amount",
        detail="cloudpay_v2 rows are 100x", evidence_ids=[e1.id, e2.id],
    )
    assert confirmed.get("ok") is True

    def _forbidden(*a, **k):
        raise AssertionError("repair.propose_patch must not run when the gate rejects the file")

    monkeypatch.setattr(repair, "propose_patch", _forbidden)
    out = ex.t_propose_repair(
        file="pipeline/transforms/stg_customers.sql",
        new_content="SELECT 1",
        reasoning="wrong table entirely",
    )
    assert "error" in out
    assert "stg_customers" in out["error"]
    assert state.patch is None


def test_propose_repair_rejects_multihop_downstream_when_root_cause_has_own_transform(
    state, store, monkeypatch
):
    # staging.stg_orders has its own transform (stg_orders.sql). A "repair" that
    # instead lands two hops downstream at fct_revenue.sql -- which could mask
    # the KPI without ever touching the diagnosed table -- must be refused too,
    # not just outright-unrelated files.
    ex = executor_with_lineage(state, store)
    state.stage = IncidentStage.EVIDENCE_COLLECTION
    e1 = add_evidence(state, "lineage", "datahub")
    e2 = add_evidence(
        state, "profile", "warehouse",
        data={"table": "staging.stg_orders", "column": "amount", "median_ratio": 99.6},
    )
    confirmed = ex.t_confirm_root_cause(
        summary="units changed", asset_urn=URN_STG, field="amount",
        detail="cloudpay_v2 rows are 100x", evidence_ids=[e1.id, e2.id],
    )
    assert confirmed.get("ok") is True

    def _forbidden(*a, **k):
        raise AssertionError("repair.propose_patch must not run when the gate rejects the file")

    monkeypatch.setattr(repair, "propose_patch", _forbidden)
    out = ex.t_propose_repair(
        file="pipeline/transforms/fct_revenue.sql",
        new_content="SELECT 1",
        reasoning="compensate downstream instead of fixing the origin",
    )
    assert "error" in out
    assert "fct_revenue" in out["error"]
    assert state.patch is None


def test_propose_repair_accepts_immediate_downstream_when_root_cause_is_a_raw_source(
    state, store, monkeypatch
):
    # raw.raw_orders has no transform of its own -- nothing can be edited there.
    # The only legitimate place a fix can land is its immediate downstream
    # transform (stg_orders.sql), and the traversed lineage edge
    # raw.raw_orders -> staging.stg_orders is exactly the evidence that
    # licenses it. The gate must let this through to the real repair machinery.
    ex = executor_with_lineage(state, store)
    state.stage = IncidentStage.EVIDENCE_COLLECTION
    e1 = add_evidence(state, "lineage", "datahub")
    e2 = add_evidence(
        state, "profile", "warehouse",
        data={"table": "raw.raw_orders", "column": "amount", "median_ratio": 99.6},
    )
    confirmed = ex.t_confirm_root_cause(
        summary="units changed", asset_urn=URN_RAW, field="amount",
        detail="cloudpay_v2 rows are 100x", evidence_ids=[e1.id, e2.id],
    )
    assert confirmed.get("ok") is True

    class _ReachedRepair(Exception):
        pass

    def _stub(*a, **k):
        raise _ReachedRepair()

    monkeypatch.setattr(repair, "propose_patch", _stub)
    with pytest.raises(_ReachedRepair):
        ex.t_propose_repair(
            file="pipeline/transforms/stg_orders.sql",
            new_content="SELECT 1",
            reasoning="fix at the immediate downstream transform",
        )


def test_repair_restricted_to_transforms():
    with pytest.raises(ValueError):
        repair.propose_patch("backend/blackbox/api.py", "x", "nope")
    with pytest.raises((ValueError, FileNotFoundError)):
        repair.propose_patch("pipeline/transforms/../../Makefile", "x", "nope")


def test_propose_patch_produces_real_diff():
    current = warehouse.read_transform("stg_orders")["sql"]
    patched = current.replace("CAST(amount AS DOUBLE) AS amount", "CAST(amount AS DOUBLE) AS amount_x")
    p = repair.propose_patch("pipeline/transforms/stg_orders.sql", patched, "test")
    assert p.diff.startswith("--- a/pipeline/transforms/stg_orders.sql")
    assert "+" in p.diff and "-" in p.diff
    with pytest.raises(ValueError):
        repair.propose_patch("pipeline/transforms/stg_orders.sql", current, "identical")


# ------------------------------------------------------------ sql read-only


def test_run_sql_rejects_writes():
    with pytest.raises(ValueError):
        warehouse.run_sql("DROP TABLE staging.stg_orders")
    with pytest.raises(ValueError):
        warehouse.run_sql("SELECT 1; SELECT 2")
    assert warehouse.run_sql("SELECT 1 AS x")["rows"] == [[1]]


def test_run_sql_blocks_filesystem_exfiltration():
    # denylist layer
    with pytest.raises(ValueError):
        warehouse.run_sql("SELECT * FROM read_csv('/etc/hosts')")
    with pytest.raises(ValueError):
        warehouse.run_sql("SELECT * FROM read_text('.env')")
    # connection-hardening layer (bypass the regex with a novel function name):
    # any external-access attempt must fail at the DuckDB level too
    import duckdb as _duckdb

    with pytest.raises((_duckdb.Error, ValueError)):
        warehouse.run_sql("SELECT * FROM read_ndjson_objects('.env')")
