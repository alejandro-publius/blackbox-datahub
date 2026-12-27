"""The investigation loop: Claude drives strategy; deterministic tools produce facts;
the state machine + evidence gates keep it honest."""

from __future__ import annotations

import json
from typing import Any

from anthropic import Anthropic

from .. import candidate, review, tracing, warehouse
from ..config import settings
from ..models import IncidentStage, IncidentState
from ..store import IncidentStore
from ..verification import invariants_passed
from .prompts import SYSTEM_PROMPT
from .tools import TOOL_SCHEMAS, ToolExecutor

MAX_TURNS = 60
MAX_NUDGES = 2

TERMINAL_OK = {
    IncidentStage.WRITEBACK_COMPLETE,
    IncidentStage.VERIFIED,
    IncidentStage.NO_INCIDENT,
}


def run_investigation(
    incident_id: str, store: IncidentStore, pause_before_repair: bool = True
) -> IncidentState:
    """Phase 1: investigate up to a confirmed root cause (or NO_INCIDENT).
    With pause_before_repair=False it continues straight through repair+verify."""
    state = store.get(incident_id)
    if state is None:
        raise ValueError(f"unknown incident {incident_id}")

    executor = ToolExecutor(state, store, allow_repair=not pause_before_repair)

    # Pre-flight deterministic context (before/after story needs a 'before')
    try:
        state.input_revision = candidate.revision()
        state.metric_before = warehouse.get_metric_snapshot()
        state.tests_before = warehouse.run_invariants(candidate.REPO_ROOT)
        candidate.require_current(state)
    except Exception as e:
        state.error = f"warehouse unavailable: {e}"
        state.stage = IncidentStage.FAILED
        store.save(state)
        return state
    store.save(state)

    if pause_before_repair:
        goal = (
            "Investigate until you either confirm the root cause (confirm_root_cause) or conclude "
            "there is no incident. Once confirm_root_cause is ACCEPTED, call finish(...) with your "
            "investigation report — the operator will authorize the repair phase separately."
        )
    else:
        goal = (
            "Investigate, confirm the root cause, repair it, and verify end-to-end. "
            "End with finish(...) only after verification (or declare no incident)."
        )
    messages: list[dict[str, Any]] = [
        {
            "role": "user",
            "content": (
                f"INCIDENT REPORT (from on-call): “{state.report_text}”\n\n"
                f"{goal}\n\nStart by locating the affected asset in DataHub and quantifying the symptom."
            ),
        }
    ]
    return _run_loop(state, store, executor, messages, phase="investigation")


def run_repair_phase(incident_id: str, store: IncidentStore) -> IncidentState:
    """Draft one proposal for a named local operator. Execution is a separate decision."""
    state = store.get(incident_id)
    if state is None:
        raise ValueError(f"unknown incident {incident_id}")
    if state.root_cause is None or state.stage != IncidentStage.ROOT_CAUSE_CONFIRMED:
        raise ValueError("no confirmed root cause — cannot start repair phase")
    review.require_diagnosis(state)

    executor = ToolExecutor(state, store, allow_repair=True)
    rc = state.root_cause
    messages: list[dict[str, Any]] = [
        {
            "role": "user",
            "content": (
                "DRAFT ONLY. The operator will decide after reading the diff.\n\n"
                f"Confirmed root cause: {rc.summary}\nAsset: {rc.asset_urn}\nField: {rc.field}\n"
                f"Detail: {rc.detail}\n\n"
                f"Evidence already collected (ids): {[e.id for e in state.evidence][-20:]}\n\n"
                "Read the relevant transformation source, design the minimal principled fix, and use "
                "propose_repair exactly once. Stop after the proposal. Do not claim it ran."
            ),
        }
    ]
    return _run_loop(state, store, executor, messages, phase="repair")


def run_approved_repair(incident_id: str, store: IncidentStore) -> IncidentState:
    """No model call may intervene between this decision and verification."""
    state = store.get(incident_id)
    if not state or not state.review or state.review.decision != "approved":
        raise ValueError("missing approval")
    try:
        outcome = ToolExecutor(state, store, allow_repair=True).verify_proposal()
        if not outcome["verified"]:
            raise ValueError("candidate failed verification. The working SQL and warehouse are unchanged")
        state.final_summary = outcome["message"]
    except Exception as exc:
        state.error = str(exc)
        if state.patch and state.patch.status in ("proposed", "testing"):
            state.patch.status = "rejected"
        state.stage = IncidentStage.FAILED
    store.save(state)
    _annotate_outcome(state, "verification")
    return state


def _run_loop(
    state: IncidentState,
    store: IncidentStore,
    executor: ToolExecutor,
    messages: list[dict[str, Any]],
    phase: str,
) -> IncidentState:
    transcript_path = store.root / f"{state.id}.transcript.jsonl"

    def log(entry: dict[str, Any]) -> None:
        with transcript_path.open("a") as f:
            f.write(json.dumps({"phase": phase, **entry}, default=str) + "\n")

    client = Anthropic(api_key=settings.anthropic_api_key, max_retries=8)

    nudges = 0
    try:
      with tracing.span(
          f"blackbox.{phase}", kind=tracing.AGENT,
          **{"incident.id": state.id, "incident.phase": phase,
             "incident.report": state.report_text[:200]},
      ):
        for turn in range(MAX_TURNS):
            if executor.finished:
                break
            resp = client.messages.create(
                model=settings.anthropic_model,
                max_tokens=8192,
                system=[{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}],
                tools=TOOL_SCHEMAS,
                messages=messages,
            )
            tool_uses = [b for b in resp.content if b.type == "tool_use"]
            log(
                {
                    "turn": turn,
                    "stop_reason": resp.stop_reason,
                    "text": " ".join(b.text for b in resp.content if b.type == "text")[:2000],
                    "tools": [{"name": t.name, "input_keys": sorted((t.input or {}).keys())} for t in tool_uses],
                    "usage": {"in": resp.usage.input_tokens, "out": resp.usage.output_tokens},  # noqa: E501
                }
            )
            messages.append({"role": "assistant", "content": resp.content})

            if not tool_uses:
                if executor.finished:
                    break
                nudges += 1
                if nudges > MAX_NUDGES:
                    break
                messages.append(
                    {
                        "role": "user",
                        "content": "Continue the investigation with tool calls. When fully done, call finish(...).",
                    }
                )
                continue

            results = []
            for tu in tool_uses:
                # One span per deterministic tool call — this is where the facts
                # come from, so it's what a reader of the trace most wants to see.
                with tracing.span(
                    f"tool.{tu.name}", kind=tracing.TOOL,
                    **{"tool.name": tu.name, "incident.turn": turn,
                       "incident.stage": state.stage.value},
                ) as sp:
                    out = executor.dispatch(tu.name, dict(tu.input or {}))
                    sp.set_attribute("tool.result_chars", len(out))
                    sp.set_attribute("incident.stage_after", state.stage.value)
                    sp.set_attribute("incident.evidence_count", len(state.evidence))
                log({"turn": turn, "tool_result_for": tu.name, "result": out[:1500]})
                results.append({"type": "tool_result", "tool_use_id": tu.id, "content": out})
            messages.append({"role": "user", "content": results})
    except Exception as e:
        state.error = f"{type(e).__name__}: {e}"
        state.stage = IncidentStage.FAILED
        store.save(state)
        log({"fatal": state.error})
        return state

    allowed = set(TERMINAL_OK)
    if state.review and state.review.decision == "pending":
        allowed.add(IncidentStage.REPAIR_GENERATED)
    if not executor.allow_repair:
        # phase 1 with operator pause: a confirmed root cause is a successful stop
        allowed.add(IncidentStage.ROOT_CAUSE_CONFIRMED)
    if state.stage not in allowed and state.stage != IncidentStage.FAILED:
        state.error = state.error or f"{phase} phase ended without reaching a verified terminal state"
        state.stage = IncidentStage.FAILED
    store.save(state)
    _annotate_outcome(state, phase)
    return state


def _annotate_outcome(state: IncidentState, phase: str) -> None:
    """Pin the deterministic outcomes onto the trace: gate result, invariants,
    restored KPI, writeback. These are the facts a reviewer scans for."""
    rc = state.root_cause
    attrs: dict[str, Any] = {
        f"{phase}.final_stage": state.stage.value,
        "incident.root_cause_confirmed": rc is not None,
        "incident.evidence_items": len(state.evidence),
        "incident.hypotheses": len(state.hypotheses),
    }
    if rc is not None:
        attrs["incident.root_cause_asset"] = rc.asset_urn
        attrs["incident.root_cause_field"] = rc.field
    if state.tests_after is not None:
        t = state.tests_after
        attrs["verification.invariants"] = f"{t.passed}/{t.total}"
        attrs["verification.all_passed"] = invariants_passed(t)
    if state.metric_after is not None:
        attrs["verification.kpi_anomaly_ratio"] = round(state.metric_after.anomaly_ratio, 4)
    if state.metric_before is not None:
        attrs["symptom.kpi_anomaly_ratio"] = round(state.metric_before.anomaly_ratio, 4)
    if state.writeback is not None:
        attrs["writeback.status"] = state.writeback.status
        attrs["writeback.incident_urn"] = state.writeback.incident_urn
    if state.git_artifact is not None:
        attrs["repair.branch"] = state.git_artifact.branch
        attrs["repair.pr_url"] = state.git_artifact.pr_url
    tracing.annotate(**attrs)
    tracing.shutdown()  # flush before the worker thread exits
