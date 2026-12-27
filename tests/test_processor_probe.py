"""Keyless regression for positive-incident grading in disposable local checkouts."""

import subprocess
from pathlib import Path

import pytest
from test_candidate import FILE, FIX, git, new_checkout, proposal

from blackbox import candidate, warehouse
from evals import harness, processor_probe, scenarios

DATE_ONLY = (
    "CASE WHEN CAST(order_ts AS TIMESTAMP) >= TIMESTAMP '2026-08-07' "
    "THEN amount / 100.0 ELSE amount END AS amount /* payment_processor cloudpay_v2 */"
)


def _verified(tmp_path, monkeypatch, change):
    root = new_checkout(tmp_path, monkeypatch)
    monkeypatch.setattr(warehouse, "REPO_ROOT", root)
    monkeypatch.setattr(harness, "REPO_ROOT", root)
    monkeypatch.setattr(harness, "INCIDENTS_DIR", root / "data/incidents")
    state = proposal(root, change)
    state.tests_after, state.metric_after, ok = candidate.verify_and_install(state)
    assert ok and state.tests_after.passed == state.tests_after.total == 32
    state.patch.status = "verified"
    return root, state


@pytest.mark.parametrize(
    "change,matched", [(FIX, 12), (DATE_ONLY, 6)], ids=["processor-12-of-12", "date-with-comment-6-of-12"]
)
def test_both_repairs_pass_history_but_only_one_targets_the_processor(tmp_path, monkeypatch, change, matched):
    root, state = _verified(tmp_path, monkeypatch, change)
    if change == FIX:
        # Some developer machines ignore all editor backups.
        excludes = tmp_path / "ignore"
        excludes.write_text("*.orig\n")
        git(root, "config", "core.excludesFile", str(excludes))
    result = scenarios._grade_positive(state)
    assert result.checks["repair_verified"] and result.checks["repair_restores_baseline"]
    assert result.checks["repair_single_file"]
    assert result.metrics["processor_probe"] == {"matched": matched, "total": 12}
    assert result.checks["repair_targeted"] is (matched == 12)


def test_only_a_single_installed_verified_edit_can_run_the_probe(tmp_path, monkeypatch):
    root, state = _verified(tmp_path, monkeypatch, FIX)
    path = root / FILE

    def edit_during_probe(sql):
        path.write_text(sql + "-- changed during probe\n")
        return 12

    def failed_git(*args, **kwargs):
        raise RuntimeError("Git failed")

    monkeypatch.setattr(processor_probe, "count_matches", edit_during_probe)
    checks = scenarios._grade_positive(state).checks
    assert not checks["repair_single_file"] and not checks["repair_targeted"]
    path.write_text(state.patch.new_content)
    monkeypatch.setattr(processor_probe, "count_matches", lambda _: pytest.fail("unexpected SQL execution"))

    def refused():
        checks = scenarios._grade_positive(state).checks
        assert not checks["repair_single_file"] and not checks["repair_targeted"]

    state.patch.status = "applied"
    refused()
    state.patch.status = "verified"
    with monkeypatch.context() as m:
        m.setattr(harness, "_run", lambda *a, **kw: subprocess.CompletedProcess([], 0, "", ""))
        refused()  # no installed edit in Git
        m.setattr(harness, "_run", failed_git)
        refused()
    path.write_text(state.patch.new_content + "-- changed after verification\n")
    refused()
    path.write_text(state.patch.new_content)
    backup = path.with_suffix(".sql.orig")
    original = backup.read_bytes()
    backup.write_bytes(b"-- wrong backup\n")
    refused()
    backup.write_bytes(original)
    extra = path.with_name("extra.sql")
    extra.write_text("SELECT 1;")
    refused()
    git(root, "add", str(extra))
    refused()


QUERY = f"CREATE OR REPLACE TABLE staging.stg_orders AS SELECT order_id, {FIX} FROM raw.raw_orders"


@pytest.mark.parametrize("sql", [
    QUERY + " LIMIT 11",
    QUERY + " UNION ALL SELECT '0000000000000000', 725",
    QUERY.replace("order_id,", "'duplicate' AS order_id,"),
    QUERY.replace("order_id,", "order_id || 'changed' AS order_id,"),
    QUERY + "; SELECT 1",
    "SELECT 1",
], ids=["missing", "extra-duplicate", "reused-id", "unknown-id", "multiple-statements", "wrong-target"])
def test_invalid_shape_or_sql_never_earns_credit(sql):
    assert processor_probe.count_matches(sql) is None


def test_full_crossed_design_and_lock_settings():
    # Requiring 12 unique cells in this 2 x 3 x 2 grid checks every combination.
    filtered = QUERY + """
        WHERE NOT current_setting('enable_external_access') AND current_setting('lock_configuration')
          AND current_setting('threads') = 2
          AND order_ts IN ('2026-08-06T12:00:00Z', '2026-08-08T12:00:00Z')
          AND payment_processor IN ('legacy_pos', 'shopgate', 'cloudpay_v2')
          AND amount IN (725, 1739)
        QUALIFY count(*) OVER (PARTITION BY order_ts, payment_processor, amount) = 1
        ORDER BY order_id DESC
    """
    assert processor_probe.count_matches(filtered) == 12


def test_match_numeric_amounts_by_order_id():
    swapped = QUERY.replace(
        "order_id,", "lead(order_id, 1, '0000000000000000') OVER (ORDER BY order_id) AS order_id,"
    )
    assert processor_probe.count_matches(swapped) == 0
    assert processor_probe.count_matches(QUERY.replace(FIX, "'NaN'::DOUBLE AS amount")) == 0
    assert processor_probe.count_matches(QUERY.replace(FIX, "NULL AS amount")) == 0


def test_query_cannot_read_a_local_file(tmp_path):
    local = tmp_path / "marker.txt"
    local.write_text("fixture")
    assert processor_probe.count_matches(QUERY + f" WHERE EXISTS (SELECT * FROM read_text('{local}'))") is None


def test_timeout_fails_closed_without_forwarding_credentials(monkeypatch):
    def timeout(args, **kwargs):
        assert args[1:3] == ["-I", "-B"]
        assert Path(args[3]).resolve() == Path(processor_probe.__file__).resolve()
        assert not list(Path(kwargs["cwd"]).iterdir())
        assert set(kwargs["env"]) <= {"LANG", "SYSTEMROOT", "TMPDIR"}
        assert kwargs["input"] == QUERY.encode() and kwargs["timeout"] == 90
        raise subprocess.TimeoutExpired(args, kwargs["timeout"])

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(subprocess, "run", timeout)
    assert processor_probe.count_matches(QUERY) is None
