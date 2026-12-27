"""Orchestrator CLI for the BlackBox eval suite.

Runs scenarios SEQUENTIALLY (they share the warehouse + pipeline/transforms on
disk — never parallelize), each in its own ``uv run python -m evals.run_one``
subprocess so env/state isolation is guaranteed. Aggregates to
evals/results/run_<seq>.json + evals/results/latest.md and prints the table.

Usage:
    uv run python -m evals.run_evals [--scenarios a,b,c] [--trials N] [--timeout SECONDS]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from evals import harness

REPO_ROOT = Path(__file__).resolve().parents[1]
RESULTS_DIR = Path(__file__).resolve().parent / "results"

DEFAULT_SCENARIOS = [
    "bad_repair_rejected",
    "positive_incident",
    "control_no_incident",
    "datahub_ablation",
    "positive_incident_repeat",
]


def _next_run_number() -> int:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    seq = 0
    for p in [*RESULTS_DIR.glob("run_*.json"), *RESULTS_DIR.glob("artifacts/run_*")]:
        m = re.fullmatch(r"run_(\d+)", p.stem)
        if m:
            seq = max(seq, int(m.group(1)))
    return seq + 1


def _worker_exit(cmd: list[str], env: dict[str, str], timeout: int) -> int:
    """Stop the worker's descendants too, before attempting to restore the fixture."""
    with subprocess.Popen(cmd, cwd=REPO_ROOT, env=env, start_new_session=os.name == "posix") as worker:
        try:
            return worker.wait(timeout=timeout)
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            if os.name == "posix":
                try:
                    os.killpg(worker.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            else:
                worker.kill()
            raise


def _run_one(name: str, trial: int, disable_datahub: bool, out_path: Path, timeout: int) -> dict:
    """Spawn one scenario subprocess and read back its JSON result."""
    cmd = [
        "uv", "run", "--frozen", "python", "-m", "evals.run_one",
        name, "--out", str(out_path), "--trial", str(trial),
    ]
    env = os.environ.copy()
    env["BLACKBOX_CREATE_PR"] = "false"
    if disable_datahub:
        # run_one also sets this itself before importing blackbox; injecting it
        # into the subprocess env as well is defense in depth.
        cmd.append("--disable-datahub")
        env["BLACKBOX_DISABLE_DATAHUB"] = "true"

    def synthetic(status: str) -> dict:
        return {
            "scenario": name,
            "status": status,
            "checks": {},
            "metrics": {},
            "notes": [],
            "details": {},
            "incident_id": None,
            "wall_time_s": None,
            "trial": trial,
            "disable_datahub": disable_datahub,
        }

    # Only a worker that started with clean transforms can trigger crash recovery.
    try:
        if not harness.git_transforms_unchanged():
            return synthetic("error: refusing to overwrite local changes in pipeline/transforms/")
    except Exception as exc:
        return synthetic(f"error: could not check transforms: {exc}")
    if out_path.exists():
        return synthetic("error: worker output already exists")
    incidents = harness.trial_incidents(out_path)
    if incidents.exists() or incidents.is_symlink():
        return synthetic("error: worker evidence directory already exists")

    def interrupted(reason: str) -> dict:
        try:
            if harness.fixture_marker(incidents).is_file() or not harness.git_transforms_unchanged():
                # The parent recovers only local state. It cannot confirm which
                # external writes an interrupted live worker completed.
                if not disable_datahub:
                    reason += " (DataHub cleanup unconfirmed)"
                harness.restore_environment(incidents=incidents)
        except Exception as exc:
            reason += f" (fixture cleanup failed: {exc})"
        return synthetic(f"error: {reason}")

    try:
        exit_code = _worker_exit(cmd, env, timeout)
    except subprocess.TimeoutExpired:
        return interrupted(f"timeout after {timeout}s")
    except KeyboardInterrupt:
        interrupted("worker interrupted")
        raise
    except OSError as exc:
        return synthetic(f"error: could not start run_one: {exc}")
    if not out_path.is_file() or exit_code not in (0, 1):
        return interrupted(f"run_one exited rc={exit_code} without a usable result")
    try:
        result = json.loads(out_path.read_text())
    except (OSError, ValueError) as exc:
        return interrupted(f"invalid worker output: {exc}")
    if not isinstance(result, dict) or result.get("scenario") != name or result.get("trial") != trial:
        return interrupted("worker result does not match the requested scenario and trial")
    status = result.get("status")
    if not isinstance(status, str) or not (
        status in ("passed", "failed") or status.startswith(("error:", "skipped:"))
    ):
        return interrupted("invalid worker status")
    if status in ("passed", "failed") and harness.grade_checks(result.get("checks", {})) != status:
        return interrupted("reported status disagrees with the trial checks")
    if exit_code and status == "passed":
        return interrupted(f"run_one exited rc={exit_code} after reporting a pass")
    return result


def _archive_incident_artifacts(run_seq: int, result: dict, source: Path) -> None:
    """Archive only the incident named by a completed, graded trial."""
    incident_id = result.get("incident_id")
    if result["status"] not in ("passed", "failed") or incident_id is None:
        return
    if not isinstance(incident_id, str) or not re.fullmatch(r"inc_[A-Za-z0-9_-]+", incident_id):
        raise ValueError("invalid incident ID")
    record = source / f"{incident_id}.json"
    transcript = source / f"{incident_id}.transcript.jsonl"
    if source.is_symlink() or record.is_symlink() or transcript.is_symlink():
        raise ValueError("refusing to archive linked incident evidence")
    state = json.loads(record.read_text())
    if not isinstance(state, dict) or state.get("id") != incident_id:
        raise ValueError("incident record ID does not match the trial")
    label = f"{result['scenario']}_t{result['trial']}"
    dst = RESULTS_DIR / "artifacts" / f"run_{run_seq:04d}" / label
    dst.mkdir(parents=True, exist_ok=False)
    shutil.copy2(record, dst / record.name)
    if transcript.is_file():
        shutil.copy2(transcript, dst / transcript.name)


def _consistency(results: list[dict]) -> dict | None:
    repeat = [r["status"] for r in results if r["scenario"] == "positive_incident_repeat"]
    if not repeat:
        return None
    passed, failed = repeat.count("passed"), repeat.count("failed")
    graded = passed + failed
    skipped = sum(s.startswith("skipped:") for s in repeat)
    return {
        "trials": len(repeat),
        "graded": graded,
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "errors": len(repeat) - graded - skipped,
        "pass_rate": passed / graded if graded else None,
    }


def _consistency_line(stats: dict) -> str:
    score = f"{stats['passed']}/{stats['graded']} graded trials passed" if stats["graded"] else "no graded trials"
    return (
        f"positive_incident_repeat consistency: {score} "
        f"({stats['trials']} requested, {stats['skipped']} skipped, {stats['errors']} errors)"
    )


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------
def _checks_cell(checks: dict[str, bool]) -> str:
    if not checks:
        return "—"
    return " ".join(f"{k} {'✓' if v else '✗'}" for k, v in checks.items())


def _notes_cell(result: dict) -> str:
    notes = list(result.get("notes") or [])
    if result.get("wall_time_s") is not None:
        notes.append(f"{result['wall_time_s']}s")
    text = "; ".join(notes)
    return (text[:220] + "…") if len(text) > 220 else (text or "—")


def _row_name(result: dict, trials: int) -> str:
    name = result["scenario"]
    if trials > 1 and name == "positive_incident_repeat":
        name = f"{name} #{result.get('trial', 1)}"
    return name


def _render_table(results: list[dict], trials: int) -> str:
    header = "| scenario | status | key checks | notes |\n|---|---|---|---|"
    rows = [
        f"| {_row_name(r, trials)} | {r['status']} | {_checks_cell(r.get('checks') or {})} "
        f"| {_notes_cell(r)} |"
        for r in results
    ]
    return "\n".join([header, *rows])


def _render_markdown(run_seq: int, results: list[dict], trials: int, started: str, finished: str) -> str:
    lines = [
        f"# BlackBox eval run {run_seq}",
        "",
        f"- started: {started}",
        f"- finished: {finished}",
        f"- full results: `evals/results/run_{run_seq:04d}.json`",
        "",
        _render_table(results, trials),
        "",
    ]
    if stats := _consistency(results):
        lines.extend([_consistency_line(stats), ""])
    # Per-scenario details worth human eyes (diffs, failing invariants).
    for r in results:
        details = r.get("details") or {}
        interesting = {
            k: details.get(k)
            for k in ("failing_tests", "immutability_failures", "root_cause", "final_summary")
            if details.get(k)
        }
        if not interesting and not details.get("patch_diff"):
            continue
        lines.append(f"## {_row_name(r, trials)} — {r['status']}")
        for k, v in interesting.items():
            lines.append(f"- **{k}**: `{json.dumps(v, default=str)[:600]}`")
        if details.get("patch_diff"):
            lines += ["", "```diff", str(details["patch_diff"]).rstrip(), "```", ""]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m evals.run_evals")
    parser.add_argument(
        "--scenarios",
        default=",".join(DEFAULT_SCENARIOS),
        help=f"comma-separated scenario names (default: {','.join(DEFAULT_SCENARIOS)})",
    )
    parser.add_argument(
        "--trials", type=int, default=1,
        help="number of trials for positive_incident_repeat (default: 1)",
    )
    parser.add_argument(
        "--timeout", type=int, default=3600,
        help="per-scenario subprocess timeout in seconds (default: 3600)",
    )
    args = parser.parse_args(argv)

    # scenarios.py defers all blackbox imports, so this is safe pre-env-setup
    # and also outside `uv run` (metadata only).
    from evals.scenarios import SCENARIOS

    names = [n.strip() for n in args.scenarios.split(",") if n.strip()]
    if not names or len(names) != len(set(names)):
        print("provide at least one scenario and list each once", file=sys.stderr)
        return 2
    if args.trials < 1 or args.timeout < 1:
        print("--trials and --timeout must be positive", file=sys.stderr)
        return 2
    unknown = [n for n in names if n not in SCENARIOS]
    if unknown:
        print(f"unknown scenario(s): {unknown}; known: {sorted(SCENARIOS)}", file=sys.stderr)
        return 2

    run_seq = _next_run_number()
    started = datetime.now(timezone.utc).isoformat()
    results: list[dict] = []

    for name in names:  # SEQUENTIAL by design — scenarios share warehouse/transforms
        scenario = SCENARIOS[name]
        trials = args.trials if name == "positive_incident_repeat" else 1
        for trial in range(1, trials + 1):
            label = f"{name}" + (f" (trial {trial}/{trials})" if trials > 1 else "")
            print(f"=== running {label} ===", flush=True)
            # A fresh output path cannot accidentally replay an interrupted run.
            with tempfile.TemporaryDirectory(dir=RESULTS_DIR, prefix=".trial-") as work:
                tmp = Path(work) / "result.json"
                offline = scenario.disable_datahub or not scenario.requires_datahub
                result = _run_one(name, trial, offline, tmp, args.timeout)
                try:
                    _archive_incident_artifacts(run_seq, result, harness.trial_incidents(tmp))
                except (OSError, ValueError) as exc:
                    result.setdefault("details", {})["status_before_archive"] = result["status"]
                    result["status"] = f"error: incident archive failed: {exc}"
            results.append(result)
            print(f"=== {label}: {result['status']} ===\n", flush=True)

    finished = datetime.now(timezone.utc).isoformat()
    consistency = _consistency(results)

    payload = {
        "run": run_seq,
        "started_at": started,
        "finished_at": finished,
        "scenarios_requested": names,
        "trials": args.trials,
        "consistency": consistency,
        "results": results,
    }
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    run_path = RESULTS_DIR / f"run_{run_seq:04d}.json"
    run_path.write_text(json.dumps(payload, indent=2, default=str) + "\n")
    (RESULTS_DIR / "latest.md").write_text(
        _render_markdown(run_seq, results, args.trials, started, finished)
    )

    print(_render_table(results, args.trials))
    if consistency:
        print("\n" + _consistency_line(consistency))
    print(f"\nwrote {run_path} and {RESULTS_DIR / 'latest.md'}")

    bad = [r for r in results if r["status"].startswith(("failed", "error"))]
    return 1 if bad or not any(r["status"] == "passed" for r in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
