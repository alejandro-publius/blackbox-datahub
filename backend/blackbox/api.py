"""BlackBox API — serves the command-center frontend.

Run: uv run uvicorn blackbox.api:app --port 8400 --app-dir backend
"""

from __future__ import annotations

import asyncio
import secrets
import subprocess
import threading
from contextlib import asynccontextmanager, contextmanager

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, StrictBool
from sse_starlette.sse import EventSourceResponse

from . import repair, review, tracing, warehouse
from .agent.investigator import run_approved_repair, run_investigation, run_repair_phase
from .agent.tools import infer_layer
from .config import REPO_ROOT, settings
from .models import IncidentStage, IncidentState, LineageEdge, LineageNode
from .store import store


@asynccontextmanager
async def lifespan(app: FastAPI):
    store.bind_loop(asyncio.get_running_loop())
    yield


app = FastAPI(title="BlackBox", version="0.1.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000", "http://127.0.0.1:3000"],
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-BlackBox-Reset"],
)


# ------------------------------------------------------------------ health


@app.get("/api/health")
def health() -> dict:
    warehouse_ready = settings.warehouse_path.exists() and settings.metric_snapshot_path.exists()
    from .datahub import client as dh

    return {
        "status": "ok",
        "warehouse_ready": warehouse_ready,
        "datahub_connected": dh.ping(),
        "anthropic_configured": bool(settings.anthropic_api_key),
    }


# ------------------------------------------------------------------ metrics


@app.get("/api/metrics/snapshot")
def metrics_snapshot() -> dict:
    try:
        return warehouse.get_metric_snapshot().model_dump()
    except FileNotFoundError:
        raise HTTPException(503, "warehouse not built — run `make demo-reset`")


# ------------------------------------------------------------------ lineage


@app.get("/api/lineage/graph")
def lineage_graph() -> dict:
    """The real pipeline graph as DataHub knows it (upstream of the KPI)."""
    from .datahub import client as dh
    from .datahub.ingest import dataset_urn

    if not dh.ping():
        raise HTTPException(503, "DataHub is not reachable — start it with `datahub docker quickstart`")
    metric_urn = dataset_urn("marts.exec_revenue_metric")
    lin = dh.lineage(metric_urn, direction="UPSTREAM", max_hops=4)
    try:
        anomalous = warehouse.get_metric_snapshot().status == "anomalous"
    except Exception:
        anomalous = False
    nodes = []
    for n in lin["nodes"]:
        status = "affected" if (anomalous and n["urn"] == metric_urn) else "healthy"
        nodes.append(
            LineageNode(
                urn=n["urn"], name=n["name"], platform=n.get("platform") or "duckdb",
                layer=infer_layer(n["name"]), status=status,
            ).model_dump()
        )
    edges = [
        LineageEdge(source=e["source"], target=e["target"], columns=e.get("columns") or None).model_dump()
        for e in lin["edges"]
    ]
    return {"nodes": nodes, "edges": edges}


# ---------------------------------------------------------------- incidents


class ReportIn(BaseModel):
    report_text: str = Field(min_length=1, max_length=4000)


class DecisionIn(BaseModel, extra="forbid"):
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    approve: StrictBool


def require_operator(authorization: str | None = Header(default=None)) -> str:
    """One operator on a local workstation. Never embed this token in the frontend."""
    token = settings.blackbox_operator_token.get_secret_value()
    if len(token) < 32 or not token.isascii() or any(c.isspace() for c in token):
        raise HTTPException(503, "Configure BLACKBOX_OPERATOR_TOKEN with at least 32 random ASCII characters")
    if not authorization or not secrets.compare_digest(authorization.encode(), f"Bearer {token}".encode()):
        raise HTTPException(401, "Enter the local operator token", headers={"WWW-Authenticate": "Bearer"})
    return "local-operator"


_fixture_writer = threading.Lock()
_active_incident: str | None = None


@contextmanager
def fixture_writer():
    """Serialize mutations across the single demo fixture, including worker lifetime."""
    if not _fixture_writer.acquire(blocking=False):
        raise HTTPException(409, "Another operation is using the demo. Wait until it finishes")
    started = False

    def launch(fn, state: IncidentState, **kwargs):
        global _active_incident
        nonlocal started
        work = _traced(fn, state.id, store, **kwargs)

        def run():
            global _active_incident
            try:
                work()
            except Exception as exc:
                state.stage = IncidentStage.FAILED
                state.error = str(exc)
                store.save(state)
            finally:
                _active_incident = None
                _fixture_writer.release()

        try:
            _active_incident = state.id
            threading.Thread(target=run, daemon=True, name=f"{fn.__name__}-{state.id}").start()
            started = True
        except RuntimeError as exc:
            _active_incident = None
            state.stage = IncidentStage.FAILED
            state.error = "Could not start the worker"
            store.save(state)
            raise HTTPException(503, state.error) from exc

    try:
        yield launch
    finally:
        if not started:
            _fixture_writer.release()


def _owned(incident_id: str, operator: str) -> IncidentState:
    state = store.get(incident_id)
    if state is None:
        raise HTTPException(404, "Unknown incident")
    if state.operator != operator:
        raise HTTPException(409, "This incident is read-only. Start a new investigation")
    return state


def _traced(fn, *args, **kwargs):
    """Run a background investigation inside the caller's trace.

    The work happens on a worker thread, so without carrying the OTel context
    across the boundary its spans would land in a separate, orphaned trace
    instead of the one incident timeline we want to show. No-op when tracing
    is off.
    """
    token = tracing.capture_context()

    def _run() -> None:
        with tracing.continue_context(token):
            fn(*args, **kwargs)

    return _run


@app.post("/api/incidents")
def create_incident(body: ReportIn, operator: str = Depends(require_operator)) -> dict:
    if not settings.anthropic_api_key:
        raise HTTPException(503, "ANTHROPIC_API_KEY is not configured — set it in .env")
    if not body.report_text.strip():
        raise HTTPException(422, "Enter an incident report")
    if settings.blackbox_disable_datahub:
        raise HTTPException(503, "The DataHub ablation is available only in the evaluation harness")
    with fixture_writer() as launch:
        state = IncidentState(report_text=body.report_text.strip(), operator=operator)
        store.save(state)
        launch(run_investigation, state, pause_before_repair=True)
    return {"incident_id": state.id}


@app.get("/api/incidents")
def list_incidents() -> list[dict]:
    out = []
    for iid in store.list_ids():
        s = store.get(iid)
        if s:
            # CLI and historical records are inspectable, but not resumable
            # by the local web operator. A process restart loses its workers.
            waiting = (
                s.stage == IncidentStage.ROOT_CAUSE_CONFIRMED
                or (s.stage == IncidentStage.REPAIR_GENERATED and s.review is not None
                    and s.review.decision == "pending")
                or s.stage == IncidentStage.VERIFIED
            )
            out.append({
                "id": s.id, "stage": s.stage, "report_text": s.report_text, "created_at": s.created_at,
                "resumable": s.operator == "local-operator" and (waiting or s.id == _active_incident),
            })
    return sorted(out, key=lambda x: x["created_at"], reverse=True)


@app.get("/api/incidents/{incident_id}")
def get_incident(incident_id: str) -> dict:
    state = store.get(incident_id)
    if state is None:
        raise HTTPException(404, "unknown incident")
    return state.model_dump()


@app.post("/api/incidents/{incident_id}/repair")
def start_repair(incident_id: str, operator: str = Depends(require_operator)) -> dict:
    """Draft a repair. This endpoint never authorizes its execution."""
    with fixture_writer() as launch:
        state = _owned(incident_id, operator)
        if state.stage != IncidentStage.ROOT_CAUSE_CONFIRMED or state.patch:
            raise HTTPException(409, "A new draft requires a confirmed diagnosis")
        try:
            review.require_diagnosis(state)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        launch(run_repair_phase, state)
    return {"ok": True}


@app.post("/api/incidents/{incident_id}/decision")
def decide_repair(incident_id: str, body: DecisionIn, operator: str = Depends(require_operator)) -> dict:
    with fixture_writer() as launch:
        state = _owned(incident_id, operator)
        try:
            review.decide(state, operator, body.fingerprint, body.approve)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        store.save(state)
        if body.approve:
            launch(run_approved_repair, state)
    return {"ok": True}


@app.get("/api/incidents/{incident_id}/events")
async def incident_events(incident_id: str) -> EventSourceResponse:
    state = store.get(incident_id)
    if state is None:
        raise HTTPException(404, "unknown incident")
    queue = store.subscribe(incident_id)

    async def gen():
        try:
            yield {"event": "state", "data": state.model_dump_json()}
            while True:
                try:
                    payload = await asyncio.wait_for(queue.get(), timeout=15)
                    yield {"event": "state", "data": payload}
                except asyncio.TimeoutError:
                    yield {"event": "ping", "data": "{}"}
        finally:
            store.unsubscribe(incident_id, queue)

    return EventSourceResponse(gen())


# --------------------------------------------------------------------- demo


@app.post("/api/demo/reset", dependencies=[Depends(require_operator)])
def demo_reset() -> dict:
    """Reset the demo without overwriting edits or dropping Git history."""
    with fixture_writer():
        if settings.blackbox_disable_datahub:
            raise HTTPException(503, "Enable DataHub before resetting the web demo")
        try:
            repair.restore_demo_transform(store)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return _reset_fixture()


def _reset_fixture() -> dict:
    steps: list[str] = []
    steps.append("transforms restored")
    # 2. regenerate incident-mode sources + rebuild warehouse
    for cmd in (
        ["uv", "run", "--frozen", "python", "pipeline/generate_sources.py", "--mode", "incident"],
        ["uv", "run", "--frozen", "python", "pipeline/run.py"],
    ):
        try:
            subprocess.run(cmd, cwd=REPO_ROOT, capture_output=True, text=True, timeout=300, check=True)
        except (OSError, subprocess.SubprocessError) as exc:
            # The transform may have been restored and files partly regenerated.
            # Keep the incident ledger and never reflect process output to the browser.
            raise HTTPException(
                500, f"Fixture reset interrupted ({type(exc).__name__}). Check the local files before retrying.",
                headers={"X-BlackBox-Reset": "partial"},
            ) from exc
    steps.append("incident data regenerated + warehouse rebuilt")
    # Keep local fix branches. Only report a complete reset if metadata was refreshed.
    try:
        from .datahub.reset import contamination_report, reset_blackbox_state

        scrub = reset_blackbox_state()
        steps.append(f"DataHub scrubbed: {scrub}")
        from .datahub import ingest as dh_ingest

        dh_ingest.ingest()
        if contamination_report():
            raise RuntimeError("BlackBox history remains on a dataset")
        steps.append("DataHub metadata re-synced")
    except Exception as e:
        raise HTTPException(
            503, f"Fixture rebuilt but DataHub reset failed ({type(e).__name__}). "
            "Check the metadata before a new investigation.",
            headers={"X-BlackBox-Reset": "partial"},
        ) from e
    n = store.clear_all()
    steps.append(f"{n} incident record(s) cleared")
    return {"ok": True, "steps": steps}
