"""HTTP and decision checks. No live services, filesystem changes or models."""

import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from blackbox import api, candidate, repair, review
from blackbox.agent.tools import ToolExecutor
from blackbox.config import settings
from blackbox.models import IncidentStage, IncidentState, ProposedPatch
from blackbox.store import IncidentStore

TOKEN = "offline-demo-only-" * 3
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture()
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(api, "store", IncidentStore(tmp_path))
    monkeypatch.setattr(settings, "blackbox_operator_token", SecretStr(TOKEN))
    monkeypatch.setattr(settings, "anthropic_api_key", "local")
    monkeypatch.setattr(settings, "blackbox_disable_datahub", False)
    monkeypatch.setattr(settings, "blackbox_create_pr", False)
    with TestClient(api.app) as http:
        yield http


@pytest.mark.parametrize(("path", "body"), [
    ("/api/incidents", {"report_text": "test"}),
    ("/api/incidents/inc_test/repair", None),
    ("/api/incidents/inc_test/decision", {"approve": True, "fingerprint": "a" * 64}),
    ("/api/demo/reset", None),
])
def test_authentication_precedes_incident_access_and_writes(client, path, body, monkeypatch):
    assert client.post(path, json=body).status_code == 401
    assert client.post(path, json=body, headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.post(path, json=body, params={"token": TOKEN}).status_code == 401
    assert client.get("/api/incidents").json() == []
    for bad in ("", "short", " " * 32):
        monkeypatch.setattr(settings, "blackbox_operator_token", SecretStr(bad))
        response = client.post(path, json=body, headers=AUTH)
        assert response.status_code == 503 and TOKEN not in response.text
    assert api.store.list_ids() == []


def test_only_one_writer_until_background_thread_finishes(client, monkeypatch):
    started = threading.Event()
    resume = threading.Event()

    def worker(incident_id, store, **kwargs):
        started.set()
        assert resume.wait(5)

    monkeypatch.setattr(api, "run_investigation", worker)
    try:
        response = client.post("/api/incidents", json={"report_text": "first"}, headers=AUTH)
        assert response.status_code == 200 and started.wait(2)
        assert client.get("/api/incidents").json()[0]["resumable"] is True
        assert client.post("/api/demo/reset", headers=AUTH).status_code == 409
        assert client.post("/api/incidents", json={"report_text": "second"}, headers=AUTH).status_code == 409
        assert len(client.get("/api/incidents").json()) == 1
    finally:
        resume.set()
        assert api._fixture_writer.acquire(timeout=5)
        api._fixture_writer.release()
    assert client.get("/api/incidents").json()[0]["resumable"] is False


@pytest.fixture()
def draft(client, monkeypatch):
    monkeypatch.setattr(review, "diagnosis_supported", lambda state: True)
    monkeypatch.setattr(candidate, "require_current", lambda state: None)
    monkeypatch.setattr(repair, "check_patch", lambda patch: b"draft")
    state = IncidentState(
        report_text="Check revenue", operator="local-operator", input_revision="initial",
        stage=IncidentStage.REPAIR_GENERATED,
        patch=ProposedPatch(file="pipeline/transforms/stg_orders.sql", diff="+draft", reasoning="test"),
        root_cause={"asset_urn": "demo", "field": "amount", "summary": "units", "detail": "", "evidence_ids": []},
    )
    state.review = review.request_review(state)
    api.store.save(state)
    return state


def decision(client, state, **fields):
    payload = {"fingerprint": state.review.fingerprint, "approve": True, **fields}
    return client.post(f"/api/incidents/{state.id}/decision", json=payload, headers=AUTH)


def test_decline_survives_reload_and_never_executes(client, draft):
    assert client.get("/api/incidents").json()[0]["resumable"] is True
    assert decision(client, draft, approve=False).status_code == 200
    saved = IncidentStore(api.store.root).get(draft.id)
    assert saved.stage == IncidentStage.DECLINED and saved.patch.status == "rejected"
    assert saved.review.decision == "declined" and saved.review.decided_at
    assert not saved.metric_after and not saved.tests_after and not saved.git_artifact
    assert decision(client, saved).status_code == 409
    assert not saved.can_advance_to(IncidentStage.REPAIR_TESTING)


@pytest.mark.parametrize("change", [
    "other", "expiry", "incident", "evidence", "proposal", "publication", "gms", "old_draft",
])
def test_approval_is_bound_to_the_reviewed_state(client, draft, change, monkeypatch):
    fingerprint = draft.review.fingerprint
    if change == "other":
        fingerprint = "0" * 64
    elif change == "expiry":
        draft.review.expires_at = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    elif change == "incident":
        draft.operator = "other-operator"
    elif change == "evidence":
        draft.root_cause.evidence_ids.append("different")
    elif change == "proposal":
        draft.patch.diff += "changed"
    elif change == "gms":
        assert not draft.review.publish_pr
        monkeypatch.setattr(settings, "datahub_gms_url", "https://elsewhere.invalid/gms")
    elif change == "old_draft":
        draft.review.datahub_target = None
    else:
        monkeypatch.setattr(settings, "blackbox_create_pr", True)
    response = decision(client, draft, fingerprint=fingerprint)
    assert response.status_code == 409 and draft.review.decision == "pending"
    assert draft.stage == IncidentStage.REPAIR_GENERATED and draft.patch.status == "proposed"
    assert draft.git_artifact is None
    if change == "expiry":
        assert "expired" in response.json()["detail"]
    if change in ("expiry", "gms", "old_draft"):
        assert decision(client, draft, approve=False).status_code == 200


def test_datahub_destination_excludes_tokens_and_custom_paths(monkeypatch):
    monkeypatch.setattr(settings, "datahub_gms_token", "credential-for-gms")
    monkeypatch.setattr(settings, "datahub_gms_url", "https://datahub.invalid:8000/gms")
    assert candidate.datahub_target() == "https://datahub.invalid:8000/gms"
    monkeypatch.setattr(settings, "datahub_gms_url", "https://datahub.invalid/internal-route")
    assert "internal-route" not in candidate.datahub_target()
    for url in ("https://user:private@datahub.invalid", "https://datahub.invalid/?token=private"):
        monkeypatch.setattr(settings, "datahub_gms_url", url)
        with pytest.raises(ValueError, match="configure credentials separately") as error:
            candidate.datahub_target()
        assert "private" not in str(error.value)


def test_only_an_explicit_decision_can_authorize_work(client, draft):
    assert decision(client, draft, approve="true").status_code == 422
    assert decision(client, draft, new_content="different").status_code == 422
    assert decision(client, draft, approve=1).status_code == 422
    executor = ToolExecutor(draft, api.store, allow_repair=True)
    assert "error" in executor.dispatch("verify_proposal", {})
    assert "error" in executor.dispatch("propose_repair", {})
    with pytest.raises(ValueError, match="review"):
        executor.verify_proposal()
    assert draft.review.decision == "pending"


def test_historical_incidents_are_read_only(client):
    old = IncidentState(report_text="archived", stage=IncidentStage.ROOT_CAUSE_CONFIRMED)
    api.store.save(old)
    assert client.get(f"/api/incidents/{old.id}").status_code == 200
    assert client.get("/api/incidents").json()[0]["resumable"] is False
    assert client.post(f"/api/incidents/{old.id}/repair", headers=AUTH).status_code == 409


@pytest.mark.parametrize("stage", [IncidentStage.REPORTED, IncidentStage.REPAIR_TESTING])
def test_interrupted_background_work_is_not_presented_as_live(client, stage):
    state = IncidentState(report_text="demo", stage=stage, operator="local-operator")
    api.store.save(state)
    assert client.get("/api/incidents").json()[0]["resumable"] is False


@pytest.mark.parametrize("fault", ["timeout", "failed_build", "datahub", "stale_metadata"])
def test_partial_reset_retains_records_and_marks_stale_ui(client, draft, monkeypatch, fault):
    from blackbox.datahub import ingest, reset

    calls = []
    verified = IncidentState(report_text="previous repair", operator="local-operator",
                             stage=IncidentStage.VERIFIED)
    api.store.save(verified)
    assert all(row["resumable"] for row in client.get("/api/incidents").json())

    def rebuild(command, **kwargs):
        calls.append(command)
        if fault == "timeout":
            raise subprocess.TimeoutExpired(command, 300)
        if fault == "failed_build" and len(calls) == 2:
            raise subprocess.CalledProcessError(1, command, stderr="sensitive diagnostics")
        return subprocess.CompletedProcess(command, 0)

    def scrub():
        if fault == "datahub":
            raise RuntimeError("sensitive diagnostics")
        return {}

    monkeypatch.setattr(repair, "restore_demo_transform", lambda store: None)
    monkeypatch.setattr(api.subprocess, "run", rebuild)
    monkeypatch.setattr(reset, "reset_blackbox_state", scrub)
    monkeypatch.setattr(ingest, "ingest", lambda: pytest.fail("reset must not upsert dataset metadata"))
    monkeypatch.setattr(reset, "contamination_report", lambda: ["stale"])
    response = client.post("/api/demo/reset", headers=AUTH)
    assert response.status_code == (500 if fault in ("timeout", "failed_build") else 503)
    assert response.headers["X-BlackBox-Reset"] == "partial"
    assert "sensitive diagnostics" not in response.text
    assert len(calls) == (1 if fault == "timeout" else 2)
    # The new fixture can have the same bytes as the one used to request
    # this draft. Even after a restart it must not inherit the old approval.
    monkeypatch.setattr(api, "store", IncidentStore(api.store.root))
    assert api.store.get(draft.id).review.decision == "pending"
    assert client.get(f"/api/incidents/{verified.id}").json()["stage"] == "VERIFIED"
    assert not any(row["resumable"] for row in client.get("/api/incidents").json())
    for url in ("/api/metrics/snapshot", "/api/lineage/graph"):
        response = client.get(url)
        assert response.status_code == 503 and response.headers["X-BlackBox-Reset"] == "partial"
    assert decision(client, draft).status_code == 503
    assert client.post("/api/incidents", json={"report_text": "investigate"}, headers=AUTH).status_code == 503
    assert api.store.get(draft.id).review.decision == "pending"

    # Retrying through the same endpoint restores access after cleanup.
    monkeypatch.setattr(api.subprocess, "run", lambda *a, **k: None)
    monkeypatch.setattr(reset, "reset_blackbox_state", lambda: {})
    monkeypatch.setattr(reset, "contamination_report", lambda: [])
    assert client.post("/api/demo/reset", headers=AUTH).status_code == 200
    assert client.get("/api/incidents").json() == []
    assert decision(client, draft).status_code == 404


def test_refusing_unknown_edits_does_not_retire_a_review(client, draft, monkeypatch):
    def refused(store):
        raise ValueError("preserve edits")

    monkeypatch.setattr(repair, "restore_demo_transform", refused)
    response = client.post("/api/demo/reset", headers=AUTH)
    assert response.status_code == 409 and "X-BlackBox-Reset" not in response.headers
    assert client.get("/api/incidents").json()[0]["resumable"]
    assert decision(client, draft, approve=False).status_code == 200


@pytest.mark.parametrize("args, expected", [
    ([], ("local-cli", True)), (["--pause"], ("local-cli", True)), (["--unattended"], (None, False)),
])
def test_terminal_reviews_by_default(tmp_path, monkeypatch, args, expected):
    from scripts import vertical_slice

    calls = []

    def investigate(incident_id, store, *, pause_before_repair):
        incident = store.get(incident_id)
        calls.append((incident.operator, pause_before_repair))
        return incident

    monkeypatch.setattr(sys, "argv", ["vertical_slice", *args])
    monkeypatch.setattr(settings, "blackbox_create_pr", False)
    monkeypatch.setattr(vertical_slice, "IncidentStore", lambda: IncidentStore(tmp_path))
    monkeypatch.setattr(vertical_slice, "run_investigation", investigate)
    vertical_slice.main()
    assert calls == [expected]


def test_unattended_terminal_rejects_publication_before_starting(tmp_path, monkeypatch):
    from scripts import vertical_slice

    monkeypatch.setattr(sys, "argv", ["vertical_slice", "--unattended"])
    monkeypatch.setattr(settings, "blackbox_create_pr", True)
    monkeypatch.setattr(vertical_slice, "IncidentStore", lambda: pytest.fail("unexpected incident"))
    with pytest.raises(SystemExit) as stopped:
        vertical_slice.main()
    assert stopped.value.code == 2
