"""Exercise the real build, invariants and Git branch in private local fixtures."""

import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import duckdb
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from blackbox import api, candidate, repair, warehouse
from blackbox.agent import investigator
from blackbox.config import settings
from blackbox.datahub import client as datahub
from blackbox.datahub import writeback
from blackbox.models import IncidentStage, IncidentState, Writeback
from blackbox.store import IncidentStore
from pipeline.generate_sources import generate
from pipeline.run import build, run_transform

FILE = "pipeline/transforms/stg_orders.sql"
ORIGINAL = "CAST(amount AS DOUBLE) AS amount"
FIX = (
    "CASE WHEN payment_processor = 'cloudpay_v2' THEN CAST(amount AS DOUBLE) / 100.0 "
    "ELSE CAST(amount AS DOUBLE) END AS amount"
)


def git(root: Path, *args: str) -> bytes:
    return subprocess.check_output(["git", *args], cwd=root)


@pytest.fixture()
def fixture(tmp_path, monkeypatch):
    return new_checkout(tmp_path, monkeypatch)


def new_checkout(tmp_path, monkeypatch):
    root = tmp_path / "checkout"
    shutil.copytree(
        candidate.REPO_ROOT / "pipeline", root / "pipeline",
        ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", "*.orig"),
    )
    git(root, "init", "--quiet")
    git(root, "config", "user.email", "demo@example.invalid")
    git(root, "config", "user.name", "Local test")
    git(root, "config", "commit.gpgsign", "false")
    git(root, "add", "pipeline")
    git(root, "commit", "-qm", "Local fixture")
    sources, db = root / "data/sources", root / "data/warehouse"
    generate("incident", sources, db)
    build(sources, db)
    monkeypatch.setattr(repair, "REPO_ROOT", root)
    monkeypatch.setattr(candidate, "REPO_ROOT", root)
    monkeypatch.setattr(settings, "transforms_dir", root / "pipeline/transforms")
    monkeypatch.setattr(settings, "metric_snapshot_path", db / "metric_snapshot.json")
    monkeypatch.setattr(settings, "warehouse_path", db / "blackbox.duckdb")
    monkeypatch.setattr(settings, "baselines_dir", root / "pipeline/baselines")
    monkeypatch.setattr(settings, "blackbox_create_pr", False)
    return root


def proposal(root, change=FIX):
    return IncidentState(
        report_text="Revenue looks high",
        metric_before=warehouse.get_metric_snapshot(),
        input_revision=candidate.revision(),
        patch=repair.propose_patch(FILE, (root / FILE).read_text().replace(ORIGINAL, change), "draft"),
    )


def test_verified_bytes_match_proposal_warehouse_and_git(fixture):
    root = fixture
    state = proposal(root)
    before = (root / FILE).read_bytes()
    report, result, ok = candidate.verify_and_install(state)
    assert ok and report.passed == 32
    assert result == warehouse.get_metric_snapshot()
    assert state.metric_before.status == "anomalous" and result.status == "ok"
    patch = state.patch
    patch.status = "verified"
    artifact = repair.make_git_artifact(patch, state.id, "Fix amount units")
    committed = git(root, "show", f"{artifact.commit}:{FILE}")
    assert committed == (root / FILE).read_bytes() == patch.new_content.encode()
    assert git(root, "show", f"HEAD:{FILE}") == before
    assert git(root, "rev-parse", artifact.branch).decode().strip() == artifact.commit
    # An existing fix branch must never be deleted or silently replaced.
    with pytest.raises(subprocess.CalledProcessError):
        repair.make_git_artifact(patch, state.id, "Retry")
    assert git(root, "rev-parse", artifact.branch).decode().strip() == artifact.commit
    assert (root / FILE).with_suffix(".sql.orig").read_bytes() == before
    repair.revert_patch(patch)
    assert (root / FILE).read_bytes() == before


def test_bad_patch_never_touches_live_warehouse_or_sql(fixture):
    state = proposal(fixture, "CAST(amount AS DOUBLE) / 100.0 AS amount")
    report, _, ok = candidate.verify_and_install(state)
    assert not ok and report.failed > 0 and any("historical" in f.name for f in report.failures)
    assert candidate.revision() == state.input_revision
    assert not (fixture / FILE).with_suffix(".sql.orig").exists()


def test_broken_candidate_has_no_post_repair_snapshot(fixture):
    state = proposal(fixture, "missing_input AS amount")
    report, snapshot, ok = candidate.verify_and_install(state)
    assert not ok and snapshot is None and report.failures[0].name == "build"
    assert candidate.revision() == state.input_revision
    assert not (fixture / FILE).with_suffix(".sql.orig").exists()


@pytest.mark.parametrize("edit", [False, True])
def test_interrupted_install_restores_owned_files_and_preserves_edits(fixture, monkeypatch, edit):
    state = proposal(fixture)
    replace = repair.replace_file
    original = (fixture / FILE).read_bytes()
    db_before = settings.warehouse_path.read_bytes()
    metric_before = settings.metric_snapshot_path.read_bytes()

    def interrupt(path, data, expected):
        if path == settings.metric_snapshot_path:
            if edit:
                (fixture / FILE).write_bytes(b"-- operator edit\n")
            raise OSError("test write interrupted")
        replace(path, data, expected)

    monkeypatch.setattr(repair, "replace_file", interrupt)
    with pytest.raises(RuntimeError if edit else OSError, match="Incomplete recovery" if edit else "interrupted"):
        candidate.verify_and_install(state)
    assert settings.warehouse_path.read_bytes() == db_before
    assert settings.metric_snapshot_path.read_bytes() == metric_before
    assert (fixture / FILE).read_bytes() == (b"-- operator edit\n" if edit else original)
    assert (fixture / FILE).with_suffix(".sql.orig").exists() is edit


@pytest.mark.parametrize("change", ["csv", "other_sql", "baseline", "metric", "draft", "base", "gms"])
def test_old_proposals_cannot_authorize_a_new_fixture(fixture, change, monkeypatch):
    state = proposal(fixture)
    paths = {
        "csv": "data/sources/raw_orders.csv",
        "other_sql": "pipeline/transforms/stg_customers.sql",
        "baseline": "pipeline/baselines/daily_revenue_baseline.json",
        "metric": "data/warehouse/metric_snapshot.json",
    }
    if change in paths:
        path = fixture / paths[change]
        path.write_bytes(path.read_bytes() + b"\n")
    elif change == "draft":
        state.patch.new_content += "-- added later\n"
    elif change == "gms":
        monkeypatch.setattr(settings, "datahub_gms_url", "https://other.invalid/gms")
    else:
        git(fixture, "commit", "--allow-empty", "-qm", "Changed base")
    with pytest.raises(ValueError, match="changed|local changes"):
        candidate.verify_and_install(state)
    assert (fixture / FILE).read_bytes() == git(fixture, "show", f"HEAD:{FILE}")


def test_editor_save_during_tests_aborts_install(fixture, monkeypatch):
    state = proposal(fixture)
    original = warehouse.run_invariants
    edited = (fixture / FILE).read_bytes() + b"-- edited locally\n"

    def edit(root):
        report = original(root)
        (fixture / FILE).write_bytes(edited)
        return report

    monkeypatch.setattr(warehouse, "run_invariants", edit)
    with pytest.raises(ValueError, match="local changes"):
        candidate.verify_and_install(state)
    assert (fixture / FILE).read_bytes() == edited
    assert warehouse.get_metric_snapshot() == state.metric_before


def test_edited_sql_after_checks_is_neither_committed_nor_overwritten(fixture):
    patch = proposal(fixture).patch
    repair.apply_patch(patch, patch.new_content)
    patch.status = "verified"
    edited = patch.new_content + "-- human change\n"
    (fixture / FILE).write_text(edited)
    with pytest.raises(ValueError, match="differs"):
        repair.make_git_artifact(patch, "inc_demo", "fix")
    with pytest.raises(ValueError, match="differs"):
        repair.revert_patch(patch)
    assert (fixture / FILE).read_text() == edited
    assert not git(fixture, "branch", "--list", "blackbox/fix-*")


@pytest.mark.parametrize("sql", [
    "SELECT 1", "CREATE OR REPLACE TABLE staging.stg_customers AS SELECT 1",
    "CREATE OR REPLACE TABLE staging.stg_orders AS SELECT 1; SELECT 2",
])
def test_transform_must_build_its_one_declared_table(sql):
    with duckdb.connect() as con, pytest.raises(ValueError, match="must contain one"):
        run_transform(con, "stg_orders.sql", sql)


def test_execution_settings_are_locked_after_trusted_imports(tmp_path, monkeypatch):
    from pipeline import run

    checks = []
    execute = run.run_transform

    def inspect(con, name, sql):
        checks.append(con.execute(
            "SELECT current_setting('enable_external_access'), current_setting('lock_configuration')"
        ).fetchone())
        execute(con, name, sql)

    monkeypatch.setattr(run, "run_transform", inspect)
    sources, db = tmp_path / "sources", tmp_path / "db"
    generate("healthy", sources, db)
    build(sources, db)
    assert checks == [(False, True)] * len(run.TRANSFORM_ORDER)


def scripted_service(fixture, monkeypatch):
    """Replace only external services. Also used by the optional browser tests."""
    store = IncidentStore(fixture / "data/incidents")
    monkeypatch.setattr(api, "store", store)
    monkeypatch.setattr(settings, "anthropic_api_key", "offline")
    monkeypatch.setattr(settings, "blackbox_disable_datahub", False)
    token = "local-test-" * 4
    monkeypatch.setattr(settings, "blackbox_operator_token", SecretStr(token))
    archive = Path(__file__).resolve().parents[1] / (
        "evals/results/artifacts/run_0007/positive_incident_t1/inc_f8ca59e61c.json"
    )
    old = IncidentState.model_validate_json(archive.read_text())
    graph = next(e.data for e in old.evidence if e.kind == "lineage")
    monkeypatch.setattr(datahub, "ping", lambda: True)
    monkeypatch.setattr(datahub, "lineage", lambda *args, **kwargs: graph)
    monkeypatch.setattr(writeback, "raise_incident", lambda state: Writeback(
        incident_urn="urn:li:incident:local", status="raised"
    ))
    resolved = []

    def record_resolution(state):
        resolved.append(state.git_artifact.commit)
        return Writeback(incident_urn="urn:li:incident:local", status="complete")

    monkeypatch.setattr(writeback, "resolve_incident", record_resolution)
    calls = []
    original = (fixture / FILE).read_text()

    def model_turn(**kwargs):
        state = store.latest()
        steps = [
            ("datahub_lineage", {"urn": "metric", "direction": "UPSTREAM"}),
            ("profile_column", {"table": "raw.raw_orders", "column": "amount"}),
            ("confirm_root_cause", {
                "asset_urn": next(n.urn for n in old.nodes if n.name == "raw.raw_orders"),
                "field": "amount", "evidence_ids": [e.id for e in state.evidence],
                "summary": "Unit mismatch", "detail": "Synthetic test",
            }),
            ("finish", {"summary": "Investigated"}),
            ("read_transform", {"name": "stg_orders"}),
            ("propose_repair", {
                "file": FILE, "new_content": original.replace(ORIGINAL, FIX), "reasoning": "Test units"
            }),
        ]
        name, args = steps[len(calls)]
        calls.append(name)
        tool = SimpleNamespace(type="tool_use", name=name, input=args, id=f"tool{len(calls)}")
        return SimpleNamespace(content=[tool], stop_reason="tool_use", usage=SimpleNamespace(input_tokens=1, output_tokens=1))

    monkeypatch.setattr(investigator, "Anthropic", lambda **kw: SimpleNamespace(
        messages=SimpleNamespace(create=model_turn)
    ))
    return SimpleNamespace(store=store, token=token, resolved=resolved, calls=calls, original=original)


@pytest.mark.parametrize("failure", [None, "git", "writeback"])
def test_web_draft_approval_and_reset_on_private_repository(fixture, monkeypatch, failure):
    """Use the real agent loop and database with scripted model calls and a local DataHub sink."""
    demo = scripted_service(fixture, monkeypatch)
    store, token, calls = demo.store, demo.token, demo.calls
    resolved, original = demo.resolved, demo.original
    headers = {"Authorization": f"Bearer {demo.token}"}

    def wait_for_writer():
        assert api._fixture_writer.acquire(timeout=60)
        api._fixture_writer.release()

    def fail_git(*args):
        raise RuntimeError("local commit failed")

    def fail_writeback(state):
        # A restart during the DataHub request must still show the verified commit.
        recorded = IncidentStore(store.root).get(state.id)
        assert recorded.git_artifact == state.git_artifact
        assert recorded.stage == IncidentStage.VERIFIED
        assert recorded.writeback.incident_urn == "urn:li:incident:local"
        raise RuntimeError("resolution unavailable")

    if failure == "git":
        monkeypatch.setattr(repair, "make_git_artifact", fail_git)
    elif failure == "writeback":
        monkeypatch.setattr(writeback, "resolve_incident", fail_writeback)

    with TestClient(api.app, headers=headers) as client:
        created = client.post("/api/incidents", json={"report_text": "Revenue looks high"})
        assert created.status_code == 200
        incident_id = created.json()["incident_id"]
        url = f"/api/incidents/{incident_id}"
        wait_for_writer()
        assert store.latest().stage == IncidentStage.ROOT_CAUSE_CONFIRMED, store.latest().error
        assert store.latest().tests_before.total == 32
        assert store.latest().tests_before.failed > 0
        assert client.post(url + "/repair").status_code == 200
        wait_for_writer()
        draft = client.get(url).json()
        assert draft["stage"] == "REPAIR_GENERATED", draft["error"]
        assert FIX in draft["patch"]["diff"] and draft["review"]["decision"] == "pending"
        assert not resolved and not draft["tests_after"] and not draft["git_artifact"]
        assert (fixture / FILE).read_text() == original
        assert token not in str(draft)
        assert client.post(url + "/repair").status_code == 409
        approval = {"fingerprint": draft["review"]["fingerprint"], "approve": True}
        assert client.post(url + "/decision", json=approval).status_code == 200
        assert client.post(url + "/decision", json=approval).status_code == 409
        wait_for_writer()
        final = client.get(url).json()
        assert final["review"]["decision"] == "approved" and final["review"]["decided_at"]
        assert final["tests_after"]["passed"] == 32 and final["metric_after"]["status"] == "ok"
        assert len(calls) == 6
        if failure:
            assert final["stage"] == "VERIFIED"
            assert final["writeback"]["status"] == "partial"
            assert final["writeback"]["incident_urn"] == "urn:li:incident:local"
            assert "incomplete" in final["final_summary"] and not resolved
            assert (final["git_artifact"] is None) == (failure == "git")
            expected = "Git did not record" if failure == "git" else "resolution unavailable"
            assert expected in final["writeback"]["detail"]
            return
        assert final["stage"] == "WRITEBACK_COMPLETE", final["error"]
        assert resolved == [final["git_artifact"]["commit"]]
        assert git(fixture, "show", f"{resolved[0]}:{FILE}").decode() == draft["patch"]["new_content"]

        # Test the local reset step without calling DataHub.
        monkeypatch.setattr(api, "_reset_fixture", lambda: {"ok": True})
        installed = (fixture / FILE).read_text()
        (fixture / FILE).write_text(installed + "-- local work\n")
        assert client.post("/api/demo/reset").status_code == 409
        assert (fixture / FILE).read_text().endswith("-- local work\n")
        (fixture / FILE).write_text(installed)
        assert client.post("/api/demo/reset").status_code == 200
        assert (fixture / FILE).read_text() == original
        assert git(fixture, "rev-parse", final["git_artifact"]["branch"]).decode().strip() == resolved[0]
