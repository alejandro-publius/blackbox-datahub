"""Check one SQL proposal in a fresh copy of the demo before installing it.

This demo serializes writers in one API process. The hashes detect local drift.
They are not signatures or a lock against other programs editing the checkout.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from . import repair, warehouse
from .config import REPO_ROOT, settings
from .models import IncidentState, MetricSnapshot, TestFailure, TestReport
from .verification import repair_passed

_INPUTS = (
    "pipeline/run.py", "pipeline/transforms/*.sql", "pipeline/invariants/*.py",
    "pipeline/baselines/*.json", "data/sources/*.csv",
)
_OUTPUTS = ("data/warehouse/blackbox.duckdb", "data/warehouse/metric_snapshot.json")


def _read_inputs() -> dict[str, bytes]:
    if (
        settings.transforms_dir != REPO_ROOT / "pipeline/transforms"
        or settings.baselines_dir != REPO_ROOT / "pipeline/baselines"
        or settings.warehouse_path != REPO_ROOT / _OUTPUTS[0]
        or settings.metric_snapshot_path != REPO_ROOT / _OUTPUTS[1]
    ):
        raise ValueError("the demo must investigate and repair the same project fixture")
    # Pipeline files are also the base for the eventual Git commit. A commit
    # containing only the proposed SQL must not rely on an uncommitted helper.
    changed = subprocess.check_output(
        ["git", "status", "--porcelain", "--untracked-files=all", "--", "pipeline"],
        cwd=REPO_ROOT,
    )
    if changed:
        raise ValueError("pipeline has local changes or backups. Review them before investigating")
    if (REPO_ROOT / "data/warehouse/blackbox.duckdb.wal").exists():
        raise ValueError("warehouse has a pending write")
    files = {}
    for pattern in (*_INPUTS, *_OUTPUTS):
        paths = list(REPO_ROOT.glob(pattern))
        if not paths:
            raise ValueError(f"missing fixture input {pattern}")
        for path in paths:
            if path.resolve() != path or not path.is_file():
                raise ValueError(f"expected a regular input file for {pattern}")
            files[path.relative_to(REPO_ROOT).as_posix()] = path.read_bytes()
    return files


def datahub_target() -> str:
    """Identify the destination without displaying tokens or custom path contents."""
    raw = settings.datahub_gms_url
    try:
        parsed = urlsplit(raw)
        host, port = parsed.hostname, parsed.port
    except ValueError:
        raise ValueError("invalid DataHub endpoint") from None
    if (
        parsed.scheme not in ("http", "https") or not host or parsed.username is not None
        or parsed.query or parsed.fragment or any(c.isspace() for c in raw)
    ):
        raise ValueError("use an HTTP(S) DataHub endpoint and configure credentials separately")
    host = f"[{host}]" if ":" in host else host
    origin = f"{parsed.scheme}://{host}" + (f":{port}" if port is not None else "")
    path = parsed.path.rstrip("/")
    if path in ("", "/gms"):
        return origin + path
    # The full endpoint is bound in revision(). Show only a label for custom routes.
    return f"{origin} (path ID {repair.digest(path.encode())[:12]})"


def revision(files: dict[str, bytes] | None = None) -> str:
    """Bind the source, actual inputs, warehouse and metadata destination."""
    if files is None:
        files = _read_inputs()
    manifest = {name: repair.digest(data) for name, data in files.items()}
    manifest["HEAD"] = repair.git_head()
    datahub_target()  # refuse embedded credentials before computing the revision
    manifest["DATAHUB_GMS_URL"] = repair.digest(settings.datahub_gms_url.encode())
    return repair.digest(json.dumps(manifest, sort_keys=True).encode())


def require_current(state: IncidentState) -> dict[str, bytes]:
    files = _read_inputs()
    if not state.input_revision or revision(files) != state.input_revision:
        raise ValueError("the fixture or code changed, or DataHub moved. Start a new investigation")
    return files


def verify_and_install(
    state: IncidentState, *, install: bool = True
) -> tuple[TestReport, MetricSnapshot | None, bool]:
    """Test the captured candidate, then copy exactly those outputs on success."""
    patch = state.patch
    if patch is None or not patch.new_content or not state.metric_before:
        raise ValueError("missing proposed SQL or preflight metric")
    files = require_current(state)
    sql = repair.check_patch(patch)
    if patch.file not in files or repair.digest(files[patch.file]) != patch.before_sha256:
        raise ValueError("the candidate targets a different file")

    with tempfile.TemporaryDirectory(prefix="blackbox-check-") as directory:
        root = Path(directory)
        for name, content in files.items():
            if name in _OUTPUTS:
                continue
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(sql if name == patch.file else content)
        build = warehouse.rebuild_warehouse(root)
        if not build["ok"]:
            failure = TestFailure(name="build", message=build["stderr"][-500:])
            report = TestReport(total=0, passed=0, failed=1, failures=[failure])
            return report, None, False
        report = warehouse.run_invariants(root)
        metric = warehouse.get_metric_snapshot(root)
        if not repair_passed(report, metric) or metric.kpi_day != state.metric_before.kpi_day:
            return report, metric, False
        if (root / patch.file).read_bytes() != sql:
            raise ValueError("the tested SQL changed during verification")
        require_current(state)
        if not install:
            return report, metric, True
        repair.apply_patch(patch, patch.new_content)
        installed = {}
        try:
            for name in _OUTPUTS:
                data = (root / name).read_bytes()
                repair.replace_file(REPO_ROOT / name, data, files[name])
                installed[name] = data
            repair.require_installed(patch)
        except Exception as exc:
            errors = []
            for name, data in installed.items():
                try:
                    repair.replace_file(REPO_ROOT / name, files[name], data)
                except Exception as rollback:
                    errors.append(f"{name}: {rollback}")
            try:
                repair.revert_patch(patch)
            except Exception as rollback:
                errors.append(f"{patch.file}: {rollback}")
            if errors:
                raise RuntimeError("Incomplete recovery. Review local files. " + " ".join(errors)) from exc
            raise
        return report, metric, True
