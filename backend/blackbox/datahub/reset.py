"""Clear generated BlackBox context from demo datasets before a fresh run.

Preserve unrecognized text, including notes with a changed format. Leave their
markers visible to the eval contamination check. A failed read or unconfirmed
write interrupts the reset so callers cannot mistake it for a clean slate.
"""

from __future__ import annotations

import re

from .client import _graph
from .ingest import TABLES, dataset_urn
from .writeback import (
    INCIDENT_NOTE_MARKER,
    INCIDENT_PREFIX,
    REMEDIATED_TAG_URN,
    _ack,
    _has_tag,
    _incident_urn,
    _NOTE_BLOCK,
    _set_status,
    _write_description,
)

_REMOVE_TAG = """
mutation removeTag($input: TagAssociationInput!) { removeTag(input: $input) }
"""

_ACTIVE_INCIDENTS = """
query activeIncidents($urn: String!, $start: Int!) {
  dataset(urn: $urn) {
    incidents(state: ACTIVE, start: $start, count: 25) {
      total
      incidents { urn title }
    }
  }
}
"""


def _resolve_demo_incidents(graph, dataset: str) -> int:
    from datahub.metadata.schema_classes import IncidentInfoClass

    # Collect before resolving. Closing a row changes the offsets in the ACTIVE list.
    rows = []
    while True:
        result = graph.execute_graphql(_ACTIVE_INCIDENTS, variables={"urn": dataset, "start": len(rows)})
        page = result["dataset"]["incidents"]
        rows.extend(page["incidents"])
        if len(rows) >= page["total"]:
            break
        if not page["incidents"]:
            raise RuntimeError("incomplete active incident listing")

    resolved = 0
    for row in rows:
        if not (row.get("title") or "").startswith(INCIDENT_PREFIX):
            continue
        urn = _incident_urn(row["urn"])
        info = graph.get_aspect(urn, IncidentInfoClass)
        # Check both the association and the app-generated ID marker. Older
        # versions put this marker in the final line of the description.
        if (
            not info
            or info.status.state != "ACTIVE"
            or dataset not in info.entities
            or info.title != row["title"]
            or not re.search(
                r"\ABlackBox incident inc_[0-9a-f]{10}\n\n|; see BlackBox incident inc_[0-9a-f]{10}\)\.\Z",
                info.description or "",
            )
        ):
            continue
        _set_status(graph, urn, "NO_ACTION_REQUIRED", "Superseded demo run — reset by BlackBox demo-reset.")
        resolved += 1
    return resolved


def reset_blackbox_state(resolve_incidents: bool = True) -> dict:
    """Remove generated notes and the exact remediation tag from demo datasets."""
    from .client import get_dataset

    graph = _graph()
    notes_cleared = tags_removed = incidents_resolved = 0
    for table in TABLES:
        urn = dataset_urn(table)
        desc = get_dataset(urn)["description"] or ""
        clean = _NOTE_BLOCK.sub("", desc)
        if clean != desc:
            _write_description(graph, urn, clean)
            notes_cleared += 1

        if _has_tag(graph, urn):
            result = graph.execute_graphql(
                _REMOVE_TAG, variables={"input": {"tagUrn": REMEDIATED_TAG_URN, "resourceUrn": urn}}
            )
            _ack(result, "removeTag")
            if _has_tag(graph, urn):
                raise RuntimeError("remediation tag still present on readback")
            tags_removed += 1

        if resolve_incidents:
            incidents_resolved += _resolve_demo_incidents(graph, urn)

    return {
        "notes_cleared": notes_cleared,
        "tags_removed": tags_removed,
        "incidents_resolved": incidents_resolved,
    }


def contamination_report() -> list[str]:
    """Demo datasets with possible history leaks. Propagate unavailable reads."""
    from .client import get_dataset

    return [
        table
        for table in TABLES
        if INCIDENT_NOTE_MARKER in (get_dataset(dataset_urn(table))["description"] or "")
    ]
