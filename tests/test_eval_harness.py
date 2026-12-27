"""Exercise evaluation isolation without touching the application's warehouse or services."""

from __future__ import annotations

import json
import os
import signal
import subprocess
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace

import pytest

from blackbox.config import Settings, settings
from blackbox.datahub import client, reset
from evals import harness, run_evals, run_one
from evals.scenarios import SCENARIOS

OFFLINE = "bad_repair_rejected"
REPEAT = "positive_incident_repeat"


def _no_call(*args, **kwargs):
    pytest.fail("unexpected external call, worker launch, or destructive operation")


@pytest.fixture
def fixture_repo(tmp_path, monkeypatch):
    """Real Git state in a disposable repo. No pipeline, credentials or DataHub."""
    transforms = tmp_path / "pipeline" / "transforms"
    transforms.mkdir(parents=True)
    sql = transforms / "orders.sql"
    sql.write_text("select 1\n")
    (tmp_path / ".gitignore").write_text("*.orig\n")

    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    git("add", ".")
    git(
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "--no-gpg-sign",
        "-qm",
        "fixture",
    )
    monkeypatch.setattr(harness, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(harness, "TRANSFORMS_DIR", transforms)
    monkeypatch.setattr(harness, "INCIDENTS_DIR", tmp_path / "data" / "incidents")
    monkeypatch.setattr(run_evals, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(run_evals, "RESULTS_DIR", tmp_path / "results")
    monkeypatch.setattr(settings, "anthropic_api_key", "")
    monkeypatch.setattr(settings, "blackbox_create_pr", False)
    monkeypatch.setattr(settings, "blackbox_disable_datahub", False)
    monkeypatch.setattr(client, "ping", _no_call)
    monkeypatch.setattr(reset, "reset_blackbox_state", _no_call)
    monkeypatch.setattr(reset, "contamination_report", _no_call)
    invoke, pipeline = harness._run, []

    def run_local(cmd):
        if cmd[0] == "git":
            return invoke(cmd)
        assert cmd[:4] == ["uv", "run", "--frozen", "python"]
        pipeline.append(cmd[4:])

    monkeypatch.setattr(harness, "_run", run_local)
    return SimpleNamespace(root=tmp_path, sql=sql, git=git, pipeline=pipeline)


def _passing(_):
    return harness.Outcome(checks={"ok": True})


@pytest.mark.parametrize("name", [OFFLINE, "datahub_ablation"])
def test_offline_reset_and_restore_never_contact_datahub(fixture_repo, monkeypatch, name):
    monkeypatch.setattr(settings, "anthropic_api_key", "test-placeholder")
    monkeypatch.setattr(settings, "blackbox_disable_datahub", True)
    incident = harness.INCIDENTS_DIR / "inc_unrelated.json"
    incident.parent.mkdir(parents=True)
    incident.write_text("leave this alone")
    scenario = replace(SCENARIOS[name], runner=_passing)
    assert harness.run_scenario(scenario).status == "passed"
    assert len(fixture_repo.pipeline) == 4
    assert incident.read_text() == "leave this alone"


@pytest.mark.parametrize("change", ["staged", "unstaged", "untracked", "backup"])
def test_local_transform_edits_survive_every_entrypoint(fixture_repo, monkeypatch, change):
    path = fixture_repo.sql
    if change == "untracked":
        path = path.with_name("new.sql")
    if change == "backup":
        path = path.with_suffix(".sql.orig")
    path.write_text("user work")
    if change == "staged":
        fixture_repo.git("add", ".")

    scenario = replace(SCENARIOS[OFFLINE], runner=_no_call)
    result = harness.run_scenario(scenario)
    assert result.status.startswith("error: fixture reset failed")
    monkeypatch.setattr(run_evals, "_worker_exit", _no_call)
    assert run_evals.main(["--scenarios", OFFLINE]) == 1
    assert path.read_text() == "user work"
    assert not fixture_repo.pipeline


def test_missing_prerequisites_skip_before_setup(fixture_repo, monkeypatch):
    scenario = replace(SCENARIOS[REPEAT], runner=_no_call)
    assert harness.run_scenario(scenario).status.startswith("skipped: ANTHROPIC_API_KEY")
    monkeypatch.setattr(settings, "anthropic_api_key", "test-placeholder")
    monkeypatch.setattr(settings, "blackbox_disable_datahub", True)
    assert harness.run_scenario(scenario).status.startswith("skipped: DataHub disabled")
    assert not fixture_repo.pipeline


def test_contaminated_live_arm_is_an_error(fixture_repo, monkeypatch):
    monkeypatch.setattr(settings, "anthropic_api_key", "test-placeholder")
    monkeypatch.setattr(client, "ping", lambda: True)
    monkeypatch.setattr(reset, "reset_blackbox_state", lambda: None)
    monkeypatch.setattr(reset, "contamination_report", lambda: ["old incident"])
    scenario = replace(SCENARIOS[REPEAT], runner=_no_call)
    result = harness.run_scenario(scenario)
    assert result.status.startswith("error: fixture reset failed: DataHub contamination")


def test_cleanup_error_overrides_a_pass_and_retains_checks(fixture_repo, monkeypatch):
    def broken_restore(**kwargs):
        raise OSError("warehouse unavailable")

    monkeypatch.setattr(harness, "restore_environment", broken_restore)
    result = harness.run_scenario(replace(SCENARIOS[OFFLINE], runner=_passing))
    assert result.status.startswith("error: fixture cleanup failed")
    assert result.details["status_before_cleanup"] == "passed"
    assert result.checks == {"ok": True}


def test_crash_recovery_only_removes_changes_after_a_clean_start(fixture_repo, monkeypatch):
    monkeypatch.setenv("BLACKBOX_CREATE_PR", "true")

    def timeout(cmd, env, timeout):
        assert env["BLACKBOX_CREATE_PR"] == "false"
        assert env["BLACKBOX_DISABLE_DATAHUB"] == "true"
        fixture_repo.sql.write_text("trial patch")
        fixture_repo.sql.with_suffix(".sql.orig").write_text("select 1\n")
        raise subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(run_evals, "_worker_exit", timeout)
    result = run_evals._run_one(OFFLINE, 1, True, fixture_repo.root / "result.json", 2)
    assert result["status"].startswith("error: timeout")
    assert harness.git_transforms_unchanged()
    assert fixture_repo.sql.read_text() == "select 1\n"


@pytest.mark.skipif(os.name != "posix", reason="POSIX process group behavior")
def test_timeout_stops_the_entire_worker_group_before_recovery(fixture_repo, monkeypatch):
    stopped = []

    def wait(timeout):
        raise subprocess.TimeoutExpired("worker", timeout)

    def launch(cmd, *, cwd, env, start_new_session):
        assert cwd == fixture_repo.root and start_new_session
        return nullcontext(SimpleNamespace(pid=101, wait=wait))

    monkeypatch.setattr(subprocess, "Popen", launch)
    monkeypatch.setattr(os, "killpg", lambda group, sig: stopped.append((group, sig)))
    with pytest.raises(subprocess.TimeoutExpired):
        run_evals._worker_exit(["worker"], {}, 2)
    assert stopped == [(101, signal.SIGKILL)]


@pytest.mark.parametrize("checks", [{}, {"ok": "false"}, {"ok": False}])
def test_worker_cannot_claim_a_pass_without_passing_checks(fixture_repo, monkeypatch, checks):
    out = fixture_repo.root / "result.json"

    def invalid_worker(*args):
        out.write_text(json.dumps({"scenario": OFFLINE, "trial": 1, "status": "passed", "checks": checks}))
        return 0

    monkeypatch.setattr(run_evals, "_worker_exit", invalid_worker)
    result = run_evals._run_one(OFFLINE, 1, True, out, 2)
    assert result["status"].startswith("error: reported status disagrees")
    assert result["incident_id"] is None


def test_worker_overrides_publication_and_isolates_its_store(fixture_repo, monkeypatch):
    out = fixture_repo.root / "result.json"
    monkeypatch.setenv("BLACKBOX_CREATE_PR", "true")
    monkeypatch.setenv("BLACKBOX_DISABLE_DATAHUB", "false")
    monkeypatch.setenv("INCIDENTS_DIR", str(fixture_repo.root / "unrelated"))
    original = harness.run_scenario

    def run(scenario):
        worker = Settings(_env_file=None)
        assert not worker.blackbox_create_pr
        assert worker.blackbox_disable_datahub
        assert worker.incidents_dir == harness.INCIDENTS_DIR == out.with_suffix(".incidents")
        return original(replace(scenario, runner=_passing))

    monkeypatch.setattr(harness, "run_scenario", run)
    assert run_one.main([OFFLINE, "--out", str(out)]) == 0
    assert json.loads(out.read_text())["disable_datahub"] is True


def test_preloaded_publication_setting_blocks_direct_execution(fixture_repo, monkeypatch):
    monkeypatch.setattr(settings, "blackbox_create_pr", True)
    result = harness.run_scenario(replace(SCENARIOS[OFFLINE], runner=_no_call))
    assert result.status.startswith("error: precondition check failed")
    assert not fixture_repo.pipeline


@pytest.mark.parametrize("args", [["--scenarios", " , "], ["--trials", "0"], ["--timeout", "-2"]])
def test_invalid_plan_launches_nothing(tmp_path, monkeypatch, args):
    monkeypatch.setattr(run_evals, "RESULTS_DIR", tmp_path / "results")
    monkeypatch.setattr(run_evals, "_run_one", _no_call)
    assert run_evals.main(args) == 2
    assert not run_evals.RESULTS_DIR.exists()


def test_only_archive_matching_evidence_and_only_count_graded_trials(tmp_path, monkeypatch):
    statuses = ["passed", "skipped: no key", "error: worker crashed", "failed"]
    monkeypatch.setattr(run_evals, "RESULTS_DIR", tmp_path / "results")

    def trial(name, index, disable, out, timeout):
        folder = harness.trial_incidents(out)
        folder.mkdir()
        for incident_id in ("inc_own", "inc_stale"):
            (folder / f"{incident_id}.json").write_text(json.dumps({"id": incident_id}))
            (folder / f"{incident_id}.transcript.jsonl").write_text("{}\n")
        return {
            "scenario": name,
            "status": statuses[index - 1],
            "trial": index,
            "incident_id": "inc_own",
            "details": {},
        }

    monkeypatch.setattr(run_evals, "_run_one", trial)
    args = ["--scenarios", REPEAT, "--trials", "4"]
    assert run_evals.main(args) == 1
    results = run_evals.RESULTS_DIR
    payload = json.loads((results / "run_0001.json").read_text())
    assert payload["consistency"] == {
        "trials": 4,
        "passed": 1,
        "failed": 1,
        "skipped": 1,
        "errors": 1,
        "graded": 2,
        "pass_rate": 0.5,
    }
    assert "1/2 graded trials passed" in (results / "latest.md").read_text()
    archive = results / "artifacts" / "run_0001"
    assert {p.name for p in archive.iterdir()} == {f"{REPEAT}_t1", f"{REPEAT}_t4"}
    for directory in archive.iterdir():
        assert {p.name for p in directory.iterdir()} == {"inc_own.json", "inc_own.transcript.jsonl"}

    statuses[:] = ["skipped: no key"] * 4
    assert run_evals.main(args) == 1
    summary = json.loads((results / "run_0002.json").read_text())["consistency"]
    assert summary["graded"] == 0 and summary["pass_rate"] is None
    assert "no graded trials" in (results / "latest.md").read_text()
    assert not (results / "artifacts" / "run_0002").exists()


def test_bad_record_does_not_become_evidence(tmp_path, monkeypatch):
    monkeypatch.setattr(run_evals, "RESULTS_DIR", tmp_path / "results")
    (tmp_path / "inc_this.json").write_text('{"id":"inc_other"}')
    result = {"scenario": REPEAT, "trial": 1, "status": "passed", "incident_id": "inc_this"}
    with pytest.raises(ValueError, match="record ID"):
        run_evals._archive_incident_artifacts(1, result, tmp_path)
    assert not run_evals.RESULTS_DIR.exists()
