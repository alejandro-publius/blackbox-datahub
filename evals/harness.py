"""Eval harness: environment reset, fail-fast preconditions, scenario execution.

Design notes
------------
* All ``blackbox`` imports are deferred into functions. ``blackbox.config.settings``
  is a module-level pydantic-settings singleton, so the process environment
  (e.g. BLACKBOX_DISABLE_DATAHUB) must be finalized *before* the first blackbox
  import. ``evals.run_one`` sets env vars before running a scenario.
* The harness NEVER fakes a result: if a precondition fails, the scenario result
  is ``skipped: <reason>`` and nothing is executed or graded.
* Scenarios share the warehouse / transforms on disk, so they must run
  sequentially (the orchestrator enforces this).
"""

from __future__ import annotations

import dataclasses
import subprocess
import time
import traceback
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # avoid import cycles at runtime; scenarios imports harness
    from .scenarios import Scenario

REPO_ROOT = Path(__file__).resolve().parents[1]
TRANSFORMS_DIR = REPO_ROOT / "pipeline" / "transforms"
INCIDENTS_DIR = REPO_ROOT / "data" / "incidents"


# ---------------------------------------------------------------------------
# Result containers
# ---------------------------------------------------------------------------
@dataclasses.dataclass
class Outcome:
    """What a scenario runner reports back: graded checks + supporting context."""

    checks: dict[str, bool] = dataclasses.field(default_factory=dict)
    metrics: dict[str, Any] = dataclasses.field(default_factory=dict)
    notes: list[str] = dataclasses.field(default_factory=list)
    details: dict[str, Any] = dataclasses.field(default_factory=dict)
    incident_id: str | None = None
    # An incomplete trial can still have useful turn counts and a failure record.
    ungraded_error: str | None = None


@dataclasses.dataclass
class ScenarioResult:
    scenario: str
    status: str  # "passed" | "failed" | "skipped: <reason>" | "error: <what>"
    checks: dict[str, bool]
    metrics: dict[str, Any]
    notes: list[str]
    details: dict[str, Any]
    incident_id: str | None
    wall_time_s: float

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


# ---------------------------------------------------------------------------
# Environment reset / restore
# ---------------------------------------------------------------------------
def _run(cmd: list[str], timeout: int = 600) -> subprocess.CompletedProcess:
    proc = subprocess.run(cmd, cwd=REPO_ROOT, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(
            f"{' '.join(cmd)} failed (rc={proc.returncode}): "
            f"{(proc.stderr or proc.stdout)[-800:]}"
        )
    return proc


def trial_incidents(result_path: Path) -> Path:
    """Keep each worker's evidence beside its output, separate from the live app."""
    return result_path.absolute().with_suffix(".incidents")


def fixture_marker(incidents: Path) -> Path:
    """A worker may change generated data even when it never changes SQL."""
    return incidents / ".fixture-in-progress"


def git_transforms_unchanged() -> bool:
    """Check the index, worktree, new files and even ignored repair backups."""
    status = _run([
        "git", "status", "--porcelain", "--untracked-files=all", "--ignored", "--",
        "pipeline/transforms/",
    ])
    return not status.stdout and not any(TRANSFORMS_DIR.glob("*.sql.orig"))


def _rebuild(mode: str, *, datahub: bool) -> None:
    _run(["uv", "run", "--frozen", "python", "pipeline/generate_sources.py", "--mode", mode])
    _run(["uv", "run", "--frozen", "python", "pipeline/run.py"])
    if not datahub:
        return

    # Prior incident notes give away the answer. Only the live DataHub arm
    # needs this guard. Even a health check would break the ablation.
    from blackbox.config import settings

    if settings.blackbox_disable_datahub:
        raise RuntimeError("DataHub disabled during live fixture reset")
    from blackbox.datahub import client
    from blackbox.datahub.reset import contamination_report, reset_blackbox_state

    reset_blackbox_state()
    dirty = contamination_report()
    if dirty:
        raise RuntimeError(f"DataHub contamination: BlackBox incident notes still present on {dirty}")
    if not client.ping():
        raise RuntimeError("DataHub became unreachable during reset")


def reset_environment(mode: str, *, datahub: bool = False) -> None:
    """Never discard work to obtain a clean baseline or clear the app's incidents."""
    if mode not in ("incident", "healthy"):
        raise ValueError(f"unknown fixture mode {mode!r}")
    if not git_transforms_unchanged():
        raise RuntimeError("pipeline/transforms/ has local changes or backups, refusing to overwrite")
    # Signal ownership only after preflight, immediately before regeneration.
    # The orchestrator can still see this marker if it has to kill the worker.
    marker = fixture_marker(INCIDENTS_DIR)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch(exist_ok=False)
    try:
        _rebuild(mode, datahub=datahub)
    except Exception as setup:
        # Setup may have built a healthy warehouse before a DataHub check failed.
        # Restore only local data. Never repeat a failed or contaminated remote reset.
        try:
            if not git_transforms_unchanged():
                # No proposal can have been installed during setup.
                raise RuntimeError("transform edits appeared during setup, preserving them")
            _rebuild("incident", datahub=False)
            marker.unlink(missing_ok=True)
        except Exception as cleanup:
            raise RuntimeError(f"{setup} (fixture cleanup failed: {cleanup})") from setup
        raise


def restore_environment(*, datahub: bool = False, incidents: Path | None = None) -> None:
    """Only the worker's own recorded installation can be rolled back."""
    if not git_transforms_unchanged():
        from blackbox.repair import restore_demo_transform
        from blackbox.store import IncidentStore

        restore_demo_transform(IncidentStore(incidents or INCIDENTS_DIR))
        if not git_transforms_unchanged():
            raise RuntimeError("unexpected changes remain in pipeline/transforms/")
    _rebuild("incident", datahub=datahub)
    fixture_marker(incidents or INCIDENTS_DIR).unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Fail-fast preconditions
# ---------------------------------------------------------------------------
def check_preconditions(scenario: "Scenario") -> str | None:
    """Only unavailable prerequisites are skips. Configuration errors are fatal."""
    from blackbox.config import settings

    # A caller may already have imported the settings singleton before entering
    # the worker. Never run an evaluation with publication enabled.
    if settings.blackbox_create_pr:
        raise RuntimeError("evaluations require BLACKBOX_CREATE_PR=false")
    if scenario.requires_llm and not settings.anthropic_api_key:
        return "ANTHROPIC_API_KEY missing"
    if scenario.requires_datahub:
        if scenario.disable_datahub or settings.blackbox_disable_datahub:
            return "DataHub disabled for a scenario requiring it"
        from blackbox.datahub import client

        if not client.ping():
            return f"DataHub GMS unreachable at {settings.datahub_gms_url}"
    return None


# ---------------------------------------------------------------------------
# Scenario execution
# ---------------------------------------------------------------------------
def grade_checks(checks: dict[str, bool]) -> str:
    if not checks:
        return "error: scenario produced no checks"
    if not isinstance(checks, dict) or not all(isinstance(v, bool) for v in checks.values()):
        return "error: scenario produced invalid checks"
    return "passed" if all(checks.values()) else "failed"


def run_scenario(scenario: "Scenario") -> ScenarioResult:
    t0 = time.monotonic()

    def finish(status: str, outcome: Outcome) -> ScenarioResult:
        return ScenarioResult(
            scenario=scenario.name,
            status=status,
            checks=outcome.checks,
            metrics=outcome.metrics,
            notes=outcome.notes,
            details=outcome.details,
            incident_id=outcome.incident_id,
            wall_time_s=round(time.monotonic() - t0, 2),
        )

    try:
        reason = check_preconditions(scenario)
    except Exception as e:
        return finish(f"error: precondition check failed: {e}", Outcome())
    if reason is not None:
        return finish(f"skipped: {reason}", Outcome(notes=[f"precondition failed: {reason}"]))

    try:
        reset_environment(scenario.mode, datahub=scenario.requires_datahub)
    except Exception as e:
        return finish(f"error: fixture reset failed: {e}", Outcome())

    outcome = Outcome()
    status = "error: scenario interrupted"
    try:
        reported = scenario.runner(scenario)
        if not isinstance(reported, Outcome):
            raise TypeError("scenario did not return an Outcome")
        outcome = reported
        status = (
            f"error: {outcome.ungraded_error}" if outcome.ungraded_error else grade_checks(outcome.checks)
        )
    except Exception as e:
        outcome.details["traceback"] = traceback.format_exc()[-4000:]
        status = f"error: {type(e).__name__}: {e}"
    finally:
        try:
            restore_environment(datahub=scenario.requires_datahub)
        except Exception as e:
            outcome.details["status_before_cleanup"] = status
            status = f"error: fixture cleanup failed: {e}"
    return finish(status, outcome)
