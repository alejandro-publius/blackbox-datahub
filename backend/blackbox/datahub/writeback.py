"""Write-side DataHub integration: durable incident + remediation context.

DataHub OSS has no top-level incident(urn:) query (docs/SKILL_VALIDATION.md).
Read the incidentInfo aspect by URN to check the latest visible state and stage.
This cannot verify future persistence or UI indexing. Neither the status check
nor a whole-description write prevents a concurrent edit after the last read.
If a read is unavailable or stale, retain the URN and report a partial write.
"""

from __future__ import annotations

import re

from ..models import IncidentState, Writeback
from ..verification import repair_passed
from .client import _graph

INCIDENT_PREFIX = "[BlackBox] "
INCIDENT_NOTE_MARKER = "Incident history (BlackBox"
REMEDIATED_TAG_URN = "urn:li:tag:blackbox-remediated"
_DESCRIPTION_LIMIT = 9000
# Match only a whole generated block, including its own leading separator.
# Earlier versions used exactly this format. Preserve text after the last line.
_NOTE_BLOCK = re.compile(
    r"\n\n---\n\n### ⚠️ Incident history \(BlackBox inc_[0-9a-f]{10}\)\n\n"
    r"- \*\*Root cause:\*\* [^\r\n]*\n"
    r"- \*\*Field:\*\* `[^`\r\n]*`\n"
    r"- \*\*Resolution:\*\* patched `[^`\r\n]*`"
    r"(?: \(branch `[^`\r\n]*`, commit `[^`\r\n]*`\))?\n"
    r"- \*\*Verification:\*\* [0-9]+/[0-9]+ invariants passed(?=\r?\n|\Z)"
)

_RAISE = """
mutation raiseIncident($input: RaiseIncidentInput!) { raiseIncident(input: $input) }
"""

_UPDATE_STATUS = """
mutation updateIncidentStatus($urn: String!, $input: IncidentStatusInput!) {
  updateIncidentStatus(urn: $urn, input: $input)
}
"""

_ADD_TAGS = """
mutation addTags($input: AddTagsInput!) { addTags(input: $input) }
"""


def _ack(result: dict, mutation: str) -> None:
    """The SDK unwraps GraphQL's data object. Only a literal true acknowledges these mutations."""
    if not isinstance(result, dict) or result.get(mutation) is not True:
        raise RuntimeError(f"DataHub did not acknowledge {mutation}")


def _incident_urn(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"urn:li:incident:[^\s:]+", value):
        raise ValueError("DataHub incident URN missing or invalid")
    return value


def _incident_title(summary: str) -> str:
    return f"{INCIDENT_PREFIX}{summary}"[:200]


def _reviewed_fix_needed(graph, urn: str, state: IncidentState) -> bool:
    """Recheck the reviewed target before closing it. Preserve any other disposition."""
    from datahub.metadata.schema_classes import IncidentInfoClass

    info = graph.get_aspect(_incident_urn(urn), IncidentInfoClass)
    rc = state.root_cause
    if not info or not rc or info.title != _incident_title(rc.summary) or rc.asset_urn not in info.entities:
        raise RuntimeError("cannot confirm the reviewed incident and root-cause asset")
    description = info.description or ""
    marker = f"BlackBox incident {state.id}"
    # Older incidents ended with the marker. Never accept a conflicting leading ID.
    if description.startswith("BlackBox incident "):
        matches = description.startswith(f"{marker}\n\n")
    else:
        matches = description.endswith(f"; see {marker}).")
    if not matches:
        raise RuntimeError("incident marker does not match the reviewed repair")

    status = info.status.state, info.status.stage
    if status == ("RESOLVED", "FIXED"):
        return False  # Retry missing documentation or tag without replacing the status message.
    if status != ("ACTIVE", "INVESTIGATION"):
        raise RuntimeError("incident status changed since diagnosis, leaving it untouched")
    return True


def _set_status(graph, urn: str, stage: str, message: str) -> None:
    from datahub.metadata.schema_classes import IncidentInfoClass

    result = graph.execute_graphql(
        _UPDATE_STATUS,
        variables={
            "urn": _incident_urn(urn),
            "input": {"state": "RESOLVED", "stage": stage, "message": message[:900]},
        },
    )
    _ack(result, "updateIncidentStatus")
    info = graph.get_aspect(urn, IncidentInfoClass)
    if not info or info.status.state != "RESOLVED" or info.status.stage != stage:
        raise RuntimeError(f"incident readback did not confirm RESOLVED/{stage}")


def raise_incident(state: IncidentState) -> Writeback:
    """Raise a real ACTIVE incident in DataHub on the root-cause + affected assets."""
    from ..config import settings

    if settings.blackbox_disable_datahub:
        raise RuntimeError("DataHub is unavailable (metadata service unreachable)")
    rc = state.root_cause
    if rc is None:
        raise ValueError("no confirmed root cause")
    affected = [n.urn for n in state.nodes if n.status in ("affected", "root_cause")]
    resource_urns = list(dict.fromkeys([rc.asset_urn] + affected))
    description = (
        f"BlackBox incident {state.id}\n\n"
        f"Reported symptom: {state.report_text}\n\n"
        f"Root cause: {rc.summary}\n\n{rc.detail}\n\n"
        f"Blamed field: {rc.field}\n"
        f"Evidence items collected: {len(state.evidence)} "
        "(lineage + profiles + baseline comparisons)."
    )
    res = _graph().execute_graphql(
        _RAISE,
        variables={
            "input": {
                "type": "OPERATIONAL",
                "title": _incident_title(rc.summary),
                "description": description[:4500],
                "resourceUrns": resource_urns,
                "priority": "CRITICAL",
                "status": {
                    "state": "ACTIVE",
                    "stage": "INVESTIGATION",
                    "message": "BlackBox recorded a diagnosis with supporting evidence. Repair is pending.",
                },
            }
        },
    )
    incident_urn = _incident_urn(res.get("raiseIncident") if isinstance(res, dict) else None)
    return Writeback(
        incident_urn=incident_urn,
        status="raised",
        detail=f"DataHub acknowledged an ACTIVE incident request on {len(resource_urns)} asset(s)",
    )


def resolve_incident(state: IncidentState) -> Writeback:
    """Mark the DataHub incident RESOLVED/FIXED with the full remediation record,
    and leave durable context on the root-cause dataset."""
    from ..config import settings

    wb = state.writeback
    blocked = None
    if settings.blackbox_disable_datahub:
        blocked = "DataHub is disabled"
    elif (state.operator or state.review) and (not state.review or state.review.decision != "approved"):
        blocked = "Operator approval is missing"
    elif not repair_passed(state.tests_after, state.metric_after):
        blocked = "Repair is unverified"
    if blocked:
        urn = wb.incident_urn if wb else None
        return Writeback(
            incident_urn=urn,
            status="partial" if urn else "failed",
            detail=blocked,
        )
    if wb is None or not wb.incident_urn:
        wb = raise_incident(state)
        state.writeback = wb  # keep the urn even if a later step fails

    tests = state.tests_after
    metric = state.metric_after
    git = state.git_artifact
    message_parts = [
        "Repair verified by BlackBox.",
        f"Patch: {state.patch.file}" if state.patch else None,
        f"Tests: {tests.passed}/{tests.total} passed" if tests else None,
        f"KPI restored: anomaly ratio {metric.anomaly_ratio:.2f}x (target ~1.0x)" if metric else None,
        f"Fix branch: {git.branch} @ {git.commit[:10]}" if git else None,
    ]
    message = " | ".join(p for p in message_parts if p)
    try:
        graph = _graph()
        if state.review is None or _reviewed_fix_needed(graph, wb.incident_urn, state):
            _set_status(graph, wb.incident_urn, "FIXED", message)
    except Exception as e:
        return Writeback(
            incident_urn=wb.incident_urn,
            status="partial",
            detail=f"incident status update unconfirmed: {e}",
        )

    # Institutional memory on the root-cause dataset. A failure here must not undo
    # the status update above, but it does mean the writeback is not complete:
    # report "partial" so the incident stays VERIFIED instead of advancing to
    # WRITEBACK_COMPLETE with the docs note or tag missing.
    extras = []
    failed = []
    try:
        _append_incident_note(state)
        extras.append("remediation note confirmed in dataset docs")
    except Exception as e:
        failed.append(f"docs note FAILED ({type(e).__name__}: {e})")
    try:
        _tag_remediated(state)
        extras.append("tagged blackbox-remediated")
    except Exception as e:
        failed.append(f"tag FAILED ({type(e).__name__}: {e})")

    return Writeback(
        incident_urn=wb.incident_urn,
        status="partial" if failed else "complete",
        detail=f"Incident RESOLVED (FIXED) in DataHub — {message}. " + "; ".join(extras + failed),
    )


_UPDATE_DESCRIPTION = """
mutation updateDescription($input: DescriptionUpdateInput!) { updateDescription(input: $input) }
"""


def _write_description(graph, urn: str, description: str) -> None:
    from .client import get_dataset

    if len(description) > _DESCRIPTION_LIMIT:
        raise ValueError("description would exceed the limit, leaving it untouched")
    result = graph.execute_graphql(
        _UPDATE_DESCRIPTION, variables={"input": {"resourceUrn": urn, "description": description}}
    )
    _ack(result, "updateDescription")
    if (get_dataset(urn)["description"] or "") != description:
        raise RuntimeError("dataset description did not match on readback")


def _append_incident_note(state: IncidentState) -> None:
    from .client import get_dataset

    rc = state.root_cause
    if rc is None or state.tests_after is None:
        raise ValueError("missing root cause or verification report")
    current = get_dataset(rc.asset_urn)
    existing = current["description"] or ""
    git = state.git_artifact
    # One line per field keeps the generated block distinguishable from adjacent human text.
    header = f"\n\n---\n\n### ⚠️ {INCIDENT_NOTE_MARKER} {state.id})\n\n"
    note = (
        header + f"- **Root cause:** {' '.join(rc.summary.splitlines())}\n"
        f"- **Field:** `{rc.field}`\n"
        f"- **Resolution:** patched `{state.patch.file if state.patch else 'n/a'}`"
        + (f" (branch `{git.branch}`, commit `{git.commit[:10]}`)" if git else "")
        + "\n"
        f"- **Verification:** {state.tests_after.passed}/{state.tests_after.total} invariants passed"
    )
    if not _NOTE_BLOCK.fullmatch(note):
        raise ValueError("cannot safely delimit the incident note")
    if any(block.group() == note for block in _NOTE_BLOCK.finditer(existing)):
        return
    if header in existing:
        raise ValueError("existing incident note differs, leaving it untouched")
    _write_description(_graph(), rc.asset_urn, existing + note)


def _has_tag(graph, urn: str) -> bool:
    tags = graph.get_tags(urn)
    return tags is not None and any(item.tag == REMEDIATED_TAG_URN for item in tags.tags)


def _tag_remediated(state: IncidentState) -> None:
    import datahub.metadata.schema_classes as models
    from datahub.emitter.mcp import MetadataChangeProposalWrapper

    rc = state.root_cause
    if rc is None:
        raise ValueError("missing root cause")
    graph = _graph()
    if _has_tag(graph, rc.asset_urn):
        return
    if graph.get_aspect(REMEDIATED_TAG_URN, models.TagPropertiesClass) is None:
        graph.emit(
            MetadataChangeProposalWrapper(
                entityUrn=REMEDIATED_TAG_URN,
                aspect=models.TagPropertiesClass(
                    name="blackbox-remediated",
                    description="Asset was involved in an incident remediated by BlackBox.",
                ),
            )
        )
    result = graph.execute_graphql(
        _ADD_TAGS,
        variables={"input": {"tagUrns": [REMEDIATED_TAG_URN], "resourceUrn": rc.asset_urn}},
    )
    _ack(result, "addTags")
    if not _has_tag(graph, rc.asset_urn):
        raise RuntimeError("remediation tag missing on readback")
