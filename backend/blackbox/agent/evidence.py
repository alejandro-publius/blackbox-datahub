"""Checks on structured warehouse and DataHub facts, independent of agent prose."""

import math
from typing import Any

from ..models import EvidenceItem, IncidentState
from ..verification import invariants_passed

ANOMALY_RATIO_THRESHOLD = 1.5


def _finite(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _normal(value: Any) -> bool:
    return _finite(value) and 1 / ANOMALY_RATIO_THRESHOLD <= value <= ANOMALY_RATIO_THRESHOLD


def _same_identifier(value: Any, expected: str) -> bool:
    return isinstance(value, str) and bool(expected.strip()) and value.casefold() == expected.casefold()


def _names_asset(item: EvidenceItem, urn: str) -> bool:
    if item.source != "datahub" or not isinstance(item.data, dict):
        return False
    if item.kind == "metadata":
        return item.data.get("urn") == urn
    if item.kind == "lineage":
        # Older results echo the requested root even when DataHub found
        # nothing. Require a relationship involving this asset in this
        # citation. An isolated dataset can still be cited via metadata.
        nodes = item.data.get("nodes")
        edges = item.data.get("edges")
        if not isinstance(nodes, list) or not isinstance(edges, list):
            return False
        observed = [
            node["urn"] for node in nodes
            if isinstance(node, dict) and isinstance(node.get("urn"), str) and node["urn"]
        ]
        for edge in edges:
            if not isinstance(edge, dict):
                continue
            source, target = edge.get("source"), edge.get("target")
            if source != target and urn in (source, target) and source in observed and target in observed:
                return True
    return False


def confirmation_problems(
    state: IncidentState, cited: list[EvidenceItem], asset_urn: str, field: str, *, require_datahub: bool
) -> list[str]:
    """A KPI anomaly by itself says nothing about which upstream field changed."""
    problems = []
    snapshot = state.metric_before
    if (
        snapshot is None or snapshot.status != "anomalous"
        or not _finite(snapshot.anomaly_ratio) or _normal(snapshot.anomaly_ratio)
    ):
        problems.append("the initial KPI does not establish an incident")
    if require_datahub:
        if state.node(asset_urn) is None:
            problems.append(f"{asset_urn} is not in the traversed lineage graph")
        if not any(_names_asset(item, asset_urn) for item in cited):
            problems.append(f"cite DataHub lineage or dataset metadata for {asset_urn}")

    table = asset_urn.split(",")[-2] if "," in asset_urn else asset_urn
    profiles = [
        item.data for item in cited
        if item.source == "warehouse" and item.kind == "profile" and isinstance(item.data, dict)
        and _same_identifier(item.data.get("table"), table)
        and _same_identifier(item.data.get("column"), field)
    ]
    if not profiles:
        problems.append(f"no quantitative profile for {table!r} and field {field!r}")
    # The same measurement must establish the field, day and anomaly. Joining
    # all cited JSON together would let an unrelated outlier supply the ratio.
    if not any(
        snapshot is not None and data.get("as_of") == snapshot.kpi_day
        and data.get("reference_days") == 28
        and _finite(data.get("median_ratio"))
        and not _normal(data["median_ratio"])
        for data in profiles
    ):
        problems.append("no anomaly measured on this column for the current KPI day")
    return problems


def diagnosis_supported(state: IncidentState, *, require_datahub: bool = True) -> bool:
    """Recheck persisted evidence before grading or acting on a diagnosis."""
    rc = state.root_cause
    if rc is None:
        return False
    cited = []
    for item_id in rc.evidence_ids:
        item = state.evidence_by_id(item_id)
        if item is None:
            return False
        cited.append(item)
    return not confirmation_problems(state, cited, rc.asset_urn, rc.field, require_datahub=require_datahub)


def _normal_baseline(data: Any, day: str) -> bool:
    """Accept the metric snapshot or a populated daily comparison through the KPI day."""
    if not isinstance(data, dict):
        return False
    if "comparisons" not in data:
        return data.get("kpi_day") == day and data.get("status") == "ok" and _normal(data.get("anomaly_ratio"))
    rows = data["comparisons"]
    return (
        isinstance(rows, list) and bool(rows)
        and all(
            isinstance(row, dict) and row.get("day")
            and _normal(row.get("revenue_ratio")) and _normal(row.get("aov_ratio"))
            for row in rows
        )
        and rows[0]["day"] == day
    )


def all_clear_problem(state: IncidentState, cited: list[EvidenceItem]) -> str | None:
    if state.root_cause or state.patch:
        return "cannot clear an incident after diagnosis or repair"
    snapshot = state.metric_before
    if not snapshot or snapshot.status != "ok" or not _normal(snapshot.anomaly_ratio):
        return "initial KPI is missing or anomalous"
    if not invariants_passed(state.tests_before):
        return "initial invariant checks failed or are incomplete"
    if not any(item.kind == "baseline_comparison" and item.source == "warehouse" for item in cited):
        return "cite get_metric_history or compare_to_baseline showing normal ranges"
    # Check the entire recorded baseline history. Omitting an inconvenient
    # measurement from the citation list cannot erase a contradiction.
    for item in state.evidence:
        if item.source == "warehouse" and item.kind == "baseline_comparison":
            if not _normal_baseline(item.data, snapshot.kpi_day):
                return f"baseline {item.id} is anomalous, stale or incomplete"
    for item in cited:
        if item.kind == "profile":
            if (
                not isinstance(item.data, dict) or item.data.get("as_of") != snapshot.kpi_day
                or item.data.get("reference_days") != 28 or not _normal(item.data.get("median_ratio"))
            ):
                return f"cited profile {item.id} is anomalous or incomplete"
    return None
