"""Offline checks for acknowledged writes, readback failures and scoped demo reset."""

from types import SimpleNamespace

import pytest

from blackbox.config import settings
from blackbox.datahub import client, reset, writeback
from blackbox.models import (
    GitArtifact,
    IncidentState,
    MetricSnapshot,
    ProposedPatch,
    RepairReview,
    RootCause,
    TestReport as InvariantReport,
)

DATASET = "urn:li:dataset:(urn:li:dataPlatform:duckdb,marts.sales,PROD)"
INCIDENT = "urn:li:incident:demo"
TAG = "urn:li:tag:blackbox-remediated"
OTHER_TAG = "urn:li:tag:other"


class Graph:
    """Mutation response and visible state vary independently."""

    def __init__(self):
        self.calls = []
        self.responses = {}
        self.stale = None
        self.description = "  Human documentation  "
        self.tags = {OTHER_TAG}
        self.incidents = {}

    def get_aspect(self, urn, aspect_type):
        if urn == TAG:
            return SimpleNamespace(description="Human-maintained tag definition")
        return self.incidents.get(urn)

    def get_tags(self, urn):
        assert urn == DATASET
        return SimpleNamespace(tags=[SimpleNamespace(tag=tag) for tag in self.tags])

    def execute_graphql(self, query, variables):
        name = query.split()[1].split("(")[0]
        self.calls.append(name)
        data = variables.get("input")
        if name == "activeIncidents":
            active = [
                {"urn": urn, "title": incident.title}
                for urn, incident in self.incidents.items()
                if incident.status.state == "ACTIVE"
            ]
            start = variables["start"]
            page = {"total": len(active), "incidents": active[start : start + 25]}
            return {"dataset": {"incidents": page}}
        if name == "raiseIncident":
            self.incidents[INCIDENT] = SimpleNamespace(
                title=data["title"],
                description=data["description"],
                entities=data["resourceUrns"],
                status=SimpleNamespace(**data["status"]),
            )
            return self.responses.get(name, {name: INCIDENT})
        if name != self.stale:
            if name == "updateIncidentStatus":
                self.incidents[variables["urn"]].status = SimpleNamespace(**data)
            elif name == "updateDescription":
                self.description = data["description"]
            elif name == "addTags":
                self.tags.update(data["tagUrns"])
            elif name == "removeTag":
                self.tags.remove(data["tagUrn"])
            else:
                raise AssertionError(name)
        return self.responses.get(name, {name: True})


@pytest.fixture
def graph(monkeypatch):
    graph = Graph()
    monkeypatch.setattr(settings, "blackbox_disable_datahub", False)
    monkeypatch.setattr(writeback, "_graph", lambda: graph)
    monkeypatch.setattr(reset, "_graph", lambda: graph)
    monkeypatch.setattr(reset, "TABLES", ["sales"])
    monkeypatch.setattr(reset, "dataset_urn", lambda table: DATASET)
    monkeypatch.setattr(client, "get_dataset", lambda urn: {"description": graph.description})
    return graph


def state():
    return IncidentState(
        report_text="Bad sales.",
        root_cause=RootCause(asset_urn=DATASET, field="amount", summary="Wrong scale", detail="x100"),
        patch=ProposedPatch(file="scale.sql", diff="/ 100", reasoning="restore units"),
        tests_after=InvariantReport(passed=32, total=32, failed=0),
        metric_after=MetricSnapshot(
            kpi_day="2026-08-09", revenue=10.0, expected_revenue=10.0, anomaly_ratio=1.0, status="ok"
        ),
    )


@pytest.fixture
def reviewed(graph):
    incident = state()
    incident.id = "inc_fedcba9876"
    incident.operator = "local-operator"
    incident.writeback = writeback.raise_incident(incident)
    incident.review = RepairReview(
        fingerprint="a" * 64, expires_at="2027-01-01T00:00:00+00:00", publish_pr=False, decision="approved"
    )
    incident.patch.status = "verified"
    graph.calls.clear()
    return incident


@pytest.mark.parametrize("legacy", [False, True])
def test_reviewed_resolution_recognizes_both_marker_formats(graph, reviewed, legacy):
    info = graph.incidents[INCIDENT]
    if legacy:
        info.description = (
            f"Reported symptom: Bad sales.\n\nEvidence (details; see BlackBox incident {reviewed.id})."
        )
    assert writeback.resolve_incident(reviewed).status == "complete"
    assert graph.calls == ["updateIncidentStatus", "updateDescription", "addTags"]


@pytest.mark.parametrize("change", ["missing", "title", "asset", "marker", "legacy", "resolved", "active"])
def test_reviewed_resolution_leaves_changed_or_unavailable_incidents_untouched(graph, reviewed, change):
    info = graph.incidents[INCIDENT]
    if change == "missing":
        graph.incidents.clear()
    elif change == "title":
        info.title = "[BlackBox] A different diagnosis"
    elif change == "asset":
        info.entities = ["elsewhere"]
    elif change == "marker":
        info.description = (
            f"BlackBox incident inc_0123456789\n\nMistake; see BlackBox incident {reviewed.id})."
        )
    elif change == "legacy":
        info.description = (
            "Reported symptom: Bad sales.\n\nEvidence (details; see BlackBox incident inc_0123456789)."
        )
    elif change == "resolved":
        info.status = SimpleNamespace(state="RESOLVED", stage="NO_ACTION_REQUIRED")
    else:
        info.status = SimpleNamespace(state="ACTIVE", stage="TRIAGE")
    result = writeback.resolve_incident(reviewed)
    assert result.status == "partial" and result.incident_urn == INCIDENT
    assert not graph.calls


def test_already_fixed_retry_completes_missing_docs_without_overwriting_status(graph, reviewed):
    info = graph.incidents[INCIDENT]
    info.status = SimpleNamespace(state="RESOLVED", stage="FIXED", message="Reviewed by the on-call team")
    assert writeback.resolve_incident(reviewed).status == "complete"
    assert graph.calls == ["updateDescription", "addTags"]
    assert info.status.message == "Reviewed by the on-call team"


def test_reviewed_resolution_still_checks_the_result_after_an_active_pre_read(graph, reviewed):
    graph.stale = "updateIncidentStatus"
    result = writeback.resolve_incident(reviewed)
    assert result.status == "partial" and result.incident_urn == INCIDENT
    assert graph.calls == ["updateIncidentStatus"]


@pytest.mark.parametrize("decision", [None, "pending", "declined"])
def test_operator_resolution_requires_approval_before_any_mutation(graph, reviewed, decision):
    reviewed.writeback = None
    if decision is None:
        reviewed.review = None
    else:
        reviewed.review.decision = decision
    assert writeback.resolve_incident(reviewed).status == "failed"
    assert not graph.calls


@pytest.mark.parametrize("reply", [{}, {"raiseIncident": None}, {"raiseIncident": DATASET}])
def test_raise_requires_an_incident_urn(graph, reply):
    graph.responses["raiseIncident"] = reply
    with pytest.raises(ValueError, match="URN"):
        writeback.resolve_incident(state())
    assert graph.calls == ["raiseIncident"]


@pytest.mark.parametrize("mutation", ["updateIncidentStatus", "updateDescription", "addTags"])
@pytest.mark.parametrize("failure", ["empty", "false", "nonboolean", "stale"])
def test_missing_ack_or_stale_readback_preserves_the_incident(graph, mutation, failure):
    if failure == "stale":
        graph.stale = mutation
    else:
        graph.responses[mutation] = {"empty": {}, "false": {mutation: False}, "nonboolean": {mutation: 1}}[
            failure
        ]
    incident = state()
    result = writeback.resolve_incident(incident)
    assert result.status == "partial"
    assert result.incident_urn == incident.writeback.incident_urn == INCIDENT
    if mutation == "updateIncidentStatus":
        assert graph.calls == ["raiseIncident", mutation]


@pytest.mark.parametrize("status", [None, SimpleNamespace(state="RESOLVED", stage="NO_ACTION_REQUIRED")])
def test_missing_or_wrong_resolution_does_not_authorize_a_repair_note(graph, monkeypatch, status):
    info = SimpleNamespace(status=status) if status else None
    monkeypatch.setattr(graph, "get_aspect", lambda urn, aspect_type: info)
    result = writeback.resolve_incident(state())
    assert result.status == "partial" and result.incident_urn == INCIDENT
    assert graph.calls == ["raiseIncident", "updateIncidentStatus"]


@pytest.mark.parametrize("disabled", [True, False])
def test_cannot_record_resolution_when_disabled_or_unverified(graph, monkeypatch, disabled):
    incident = state()
    incident.writeback = writeback.raise_incident(incident)
    if disabled:
        monkeypatch.setattr(settings, "blackbox_disable_datahub", True)
    else:
        incident.tests_after = InvariantReport(total=1, passed=1, failed=0)
    result = writeback.resolve_incident(incident)
    assert result.status == "partial" and result.incident_urn == INCIDENT
    assert graph.calls == ["raiseIncident"]


def test_overflow_never_discards_human_text_or_writes_a_partial_note(graph):
    graph.description = original = "A" * 8999
    result = writeback.resolve_incident(state())
    assert result.status == "partial" and "docs note FAILED" in result.detail
    assert graph.description == original and "updateDescription" not in graph.calls


def test_retry_and_reset_preserve_other_text_and_tags(graph):
    incident = state()
    incident.git_artifact = GitArtifact(branch="fix/sales", commit="1234567890ab", diff_stat="1 file")
    graph.description = before = f"  See BlackBox {incident.id} in the audit log.  "
    assert writeback.resolve_incident(incident).status == "complete"
    assert graph.tags == {OTHER_TAG, TAG}
    assert "32/32 invariants passed" in graph.description
    middle = "\n\nHuman edit after first note  "
    graph.description += middle
    assert writeback.resolve_incident(incident).status == "complete"
    assert graph.calls.count("updateDescription") == graph.calls.count("addTags") == 1
    assert graph.calls.count("raiseIncident") == 1
    writeback._append_incident_note(state())
    after = "\n\n### Additional context\nRetain this too.  "
    graph.description += after
    assert reset.contamination_report() == ["sales"]
    assert reset.reset_blackbox_state() == {"notes_cleared": 1, "tags_removed": 1, "incidents_resolved": 0}
    assert graph.description == before + middle + after
    assert graph.tags == {OTHER_TAG}
    assert reset.contamination_report() == []
    assert not any(reset.reset_blackbox_state().values())


def test_an_edited_note_is_neither_overwritten_nor_silently_scrubbed(graph):
    incident = state()
    writeback._append_incident_note(incident)
    graph.description = edited = graph.description.replace("patched", "manually corrected")
    assert writeback.resolve_incident(incident).status == "partial"
    assert reset.reset_blackbox_state()["notes_cleared"] == 0
    assert graph.description == edited
    assert reset.contamination_report() == ["sales"]


@pytest.mark.parametrize("edited", [False, True])
def test_dashboard_reset_preserves_human_metadata_through_the_last_step(graph, tmp_path, monkeypatch, edited):
    from fastapi.testclient import TestClient
    from pydantic import SecretStr

    from blackbox import api, repair
    from blackbox.datahub import ingest
    from blackbox.store import IncidentStore

    original = graph.description
    incident = state()
    assert writeback.resolve_incident(incident).status == "complete"
    if edited:
        graph.description = graph.description.replace("patched", "manually corrected")
    suffix = "\n\nUpdated by the on-call engineer.  "
    graph.description += suffix
    before = graph.description

    # Simulate the side effect of seeding all aspects from the demo catalog.
    def overwrite():
        graph.description = "Original seed description"
        graph.tags.clear()

    token = "offline-only-" * 3
    monkeypatch.setattr(settings, "blackbox_operator_token", SecretStr(token))
    monkeypatch.setattr(api, "store", IncidentStore(tmp_path))
    api.store.save(incident)
    monkeypatch.setattr(repair, "restore_demo_transform", lambda store: None)
    monkeypatch.setattr(api.subprocess, "run", lambda *a, **k: None)
    monkeypatch.setattr(ingest, "ingest", overwrite)
    with TestClient(api.app) as http:
        response = http.post("/api/demo/reset", headers={"Authorization": f"Bearer {token}"})
    assert graph.description == (before if edited else original + suffix)
    assert graph.tags == {OTHER_TAG}
    assert response.status_code == (503 if edited else 200)
    assert bool(api.store.get(incident.id)) is edited


def test_reset_only_closes_matching_demo_incidents_including_legacy_format(graph):
    writeback.raise_incident(state())
    own = graph.incidents[INCIDENT]
    for i in range(25):
        graph.incidents[f"urn:li:incident:human-{i}"] = SimpleNamespace(
            title="Manual", description=own.description, entities=[DATASET], status=own.status
        )
    graph.incidents["urn:li:incident:similar"] = SimpleNamespace(
        title=own.title, description="Human-owned", entities=[DATASET], status=own.status
    )
    graph.incidents["urn:li:incident:other"] = SimpleNamespace(
        title=own.title, description=own.description, entities=["elsewhere"], status=own.status
    )
    legacy = graph.incidents["urn:li:incident:legacy"] = SimpleNamespace(
        title=own.title,
        description="...; see BlackBox incident inc_0123456789).",
        entities=[DATASET],
        status=own.status,
    )
    assert reset.reset_blackbox_state(resolve_incidents=False)["incidents_resolved"] == 0
    assert reset.reset_blackbox_state()["incidents_resolved"] == 2
    assert own.status.stage == legacy.status.stage == "NO_ACTION_REQUIRED"
    assert graph.calls.count("updateIncidentStatus") == 2


@pytest.mark.parametrize("stale", [False, True])
def test_reset_requires_tag_removal_confirmation(graph, stale):
    graph.tags.add(TAG)
    if stale:
        graph.stale = "removeTag"
    else:
        graph.responses["removeTag"] = {"removeTag": False}
    with pytest.raises(RuntimeError):
        reset.reset_blackbox_state()


def test_unavailable_description_is_not_a_clean_eval(graph, monkeypatch):
    def unavailable(urn):
        raise RuntimeError("read unavailable")

    monkeypatch.setattr(client, "get_dataset", unavailable)
    with pytest.raises(RuntimeError, match="unavailable"):
        reset.contamination_report()
    with pytest.raises(RuntimeError, match="unavailable"):
        reset.reset_blackbox_state()
