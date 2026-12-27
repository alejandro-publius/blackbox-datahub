"""A one-use review of a specific incident, evidence set and SQL proposal.

The bearer token identifies the single local demo operator. The fingerprint
identifies what was reviewed, and is safe to show to the reader. It grants
no authority by itself.
"""

import json
from datetime import datetime, timedelta, timezone

from . import candidate, repair
from .agent.evidence import diagnosis_supported
from .config import settings
from .models import IncidentStage, IncidentState, RepairReview, now_iso

REVIEW_WINDOW = timedelta(minutes=15)


def require_diagnosis(state: IncidentState) -> None:
    if not state.operator or settings.blackbox_disable_datahub or not diagnosis_supported(state):
        raise ValueError("a current diagnosis with traceable DataHub and column evidence is required")
    candidate.require_current(state)


def _destination() -> str | None:
    return repair.publication_target() if settings.blackbox_create_pr else None


def _fingerprint(state: IncidentState, expires: str, target: str | None) -> str:
    # Include the evidence and lineage used to justify the action, as well as
    # the operator-visible consequences. Exclude only bookkeeping added later.
    fields = {
        "id", "operator", "report_text", "input_revision", "root_cause", "nodes", "edges",
        "metric_before", "tests_before", "evidence", "patch", "writeback",
    }
    payload = state.model_dump(include=fields, mode="json")
    payload.update(
        expires=expires, publish_pr=settings.blackbox_create_pr, target=target,
        datahub=candidate.datahub_target(), policy=2,
    )
    return repair.digest(json.dumps(payload, sort_keys=True, allow_nan=False).encode())


def request_review(state: IncidentState) -> RepairReview:
    if (
        state.stage != IncidentStage.REPAIR_GENERATED or state.review
        or not state.patch or state.patch.status != "proposed"
    ):
        raise ValueError("expected a new proposal")
    require_diagnosis(state)
    repair.check_patch(state.patch)
    expires = (datetime.now(timezone.utc) + REVIEW_WINDOW).isoformat()
    target = _destination()
    return RepairReview(
        fingerprint=_fingerprint(state, expires, target), expires_at=expires,
        publish_pr=settings.blackbox_create_pr, publish_target=target,
        datahub_target=candidate.datahub_target(),
    )


def require_fresh(state: IncidentState) -> None:
    review = state.review
    if not review or not state.patch or state.stage != IncidentStage.REPAIR_GENERATED:
        raise ValueError("there is no proposal awaiting verification")
    if datetime.now(timezone.utc) >= datetime.fromisoformat(review.expires_at):
        raise ValueError("review expired. Decline this draft and start a new investigation")
    if (
        review.publish_pr != settings.blackbox_create_pr
        or review.publish_target != _destination()
        or review.datahub_target != candidate.datahub_target()
        or review.fingerprint != _fingerprint(state, review.expires_at, review.publish_target)
    ):
        raise ValueError("proposal, evidence or publication settings changed. Start a new investigation")
    require_diagnosis(state)
    repair.check_patch(state.patch)


def decide(state: IncidentState, operator: str, fingerprint: str, approve: bool) -> None:
    review = state.review
    if (
        not operator or operator != state.operator or not review or review.decision != "pending"
        or review.fingerprint != fingerprint or not state.patch or state.patch.status != "proposed"
        or state.stage != IncidentStage.REPAIR_GENERATED
    ):
        raise ValueError("no matching pending review. Refresh the incident")
    if approve:
        require_fresh(state)
        review.decision = "approved"
    else:
        # Declining is safe even after expiry or local edits.
        review.decision = "declined"
        state.patch.status = "rejected"
        state.stage = IncidentStage.DECLINED
        state.final_summary = "Operator declined the proposed repair. No SQL was applied."
    review.decided_at = now_iso()
