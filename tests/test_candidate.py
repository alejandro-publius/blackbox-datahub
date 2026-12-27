"""Exercise the real build, invariants and Git branch in private local fixtures."""

import shutil
import subprocess
from pathlib import Path

import duckdb
import pytest

from blackbox import candidate, repair, warehouse
from blackbox.config import settings
from blackbox.models import IncidentState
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


@pytest.mark.parametrize("change", ["csv", "other_sql", "baseline", "metric", "draft", "base"])
def test_old_proposals_cannot_authorize_a_new_fixture(fixture, change):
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
