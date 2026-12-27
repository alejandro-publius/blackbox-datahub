"""Deterministic warehouse operations. All numbers shown in the UI or cited as
evidence come from here (or DataHub) — never from LLM text."""

from __future__ import annotations

import datetime as dt
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import duckdb

from .config import REPO_ROOT, settings
from .models import DailyPoint, MetricSnapshot, TestFailure, TestReport

_READONLY_RE = re.compile(r"^\s*(select|with|describe|show|explain)\b", re.IGNORECASE)


def _connect() -> duckdb.DuckDBPyConnection:
    con = duckdb.connect(str(settings.warehouse_path), read_only=True)
    # Read-only protects the DB file, NOT the filesystem: without this, a
    # SELECT-prefixed query could still exfiltrate local files via read_csv()/
    # read_text() etc. (found by security review — prompt-injection hardening).
    con.execute("SET enable_external_access=false")
    con.execute("SET lock_configuration=true")
    return con


_EXTERNAL_FN_RE = re.compile(
    r"\b(read_csv|read_csv_auto|read_text|read_blob|read_json|read_json_auto|read_parquet|"
    r"parquet_scan|glob|copy|attach|install|load|getenv)\b",
    re.IGNORECASE,
)


def run_sql(query: str, limit: int = 50) -> dict[str, Any]:
    """Read-only SQL against the demo warehouse."""
    if not _READONLY_RE.match(query):
        raise ValueError("only read-only queries (SELECT/WITH/DESCRIBE/SHOW/EXPLAIN) are allowed")
    if ";" in query.rstrip().rstrip(";"):
        raise ValueError("multiple statements are not allowed")
    if _EXTERNAL_FN_RE.search(query):
        raise ValueError("filesystem/external-access functions are not allowed in warehouse queries")
    with _connect() as con:
        rel = con.sql(query)
        cols = rel.columns
        rows = rel.fetchmany(limit)
    return {
        "columns": cols,
        "rows": [[_json_safe(v) for v in row] for row in rows],
        "row_count_returned": len(rows),
        "truncated_at": limit,
    }


def _json_safe(v: Any) -> Any:
    if isinstance(v, (int, float, str, bool)) or v is None:
        return v
    return str(v)


def profile_column(
    table: str, column: str, segment_by: str | None = None, last_days: int = 14
) -> dict[str, Any]:
    """Per-day stats for a numeric column, optionally segmented (e.g. by payment_processor).

    This is the primary evidence generator: it exposes distribution shifts without
    knowing anything about the specific incident.
    """
    _validate_ident(table)
    _validate_ident(column)
    ts_col = _pick_time_column(table)
    seg_expr = "'all'"
    if segment_by:
        _validate_ident(segment_by)
        seg_expr = segment_by
    q = f"""
        SELECT CAST({ts_col} AS DATE) AS day,
               {seg_expr} AS segment,
               COUNT(*) AS n,
               ROUND(AVG({column}), 4) AS mean,
               ROUND(MEDIAN({column}), 4) AS median,
               ROUND(MIN({column}), 4) AS min,
               ROUND(MAX({column}), 4) AS max,
               ROUND(AVG(CASE WHEN {column} IS NULL THEN 1 ELSE 0 END), 4) AS null_rate
        FROM {table}
        GROUP BY 1, 2
        ORDER BY 1 DESC, 2
    """
    with _connect() as con:
        change = _median_change(con, table, column, ts_col)
        rows = con.sql(q).fetchall()
    cutoff = None
    if change["as_of"] is not None:
        cutoff = dt.date.fromisoformat(change["as_of"]) - dt.timedelta(days=last_days - 1)
    out = []
    for day, seg, n, mean, median, mn, mx, null_rate in rows:
        if day is None or (cutoff is not None and day < cutoff):
            continue
        out.append(
            {
                "day": str(day),
                "segment": seg,
                "n": n,
                "mean": mean,
                "median": median,
                "min": mn,
                "max": mx,
                "null_rate": null_rate,
            }
        )
    return {"table": table, "column": column, "segment_by": segment_by, **change, "days": out}


def _median_change(con: duckdb.DuckDBPyConnection, table: str, column: str, ts_col: str) -> dict:
    """Compare like with like on the profiled column, before any segmentation.

    Use the same reference days as the executive KPI (days -35 through -8).
    The model can change the display window or split the rows into groups,
    but neither choice changes the reference used to authorize a diagnosis.
    Identifiers are validated by profile_column.
    """
    day, current, reference, count = con.execute(f"""
        WITH daily AS (
            SELECT CAST({ts_col} AS DATE) AS day, MEDIAN({column}) AS value
            FROM {table} GROUP BY 1
        ), latest AS (SELECT MAX(day) AS last_day FROM daily)
        SELECT MAX(last_day),
               MAX(value) FILTER (WHERE day = last_day),
               MEDIAN(value) FILTER (WHERE day BETWEEN last_day - 35 AND last_day - 8),
               COUNT(value) FILTER (WHERE day BETWEEN last_day - 35 AND last_day - 8)
        FROM daily CROSS JOIN latest
    """).fetchone()
    ratio = None
    if (
        count == 28 and current is not None and reference is not None
        and math.isfinite(reference) and reference > 0
    ):
        candidate = current / reference
        if math.isfinite(candidate):
            ratio = candidate
    return {
        "as_of": str(day) if day is not None else None,
        "daily_median": current,
        "reference_daily_median": reference,
        "reference_days": count,
        "median_ratio": ratio,
    }


def compare_to_baseline(last_days: int = 10) -> dict[str, Any]:
    """Compare current daily revenue/AOV against the committed healthy baselines."""
    baseline_path = settings.baselines_dir / "daily_revenue_baseline.json"
    baseline = {r["day"]: r for r in json.loads(baseline_path.read_text())}
    with _connect() as con:
        rows = con.sql(
            "SELECT CAST(day AS DATE) AS day, revenue_usd, order_count, aov_median_usd "
            "FROM marts.fct_revenue ORDER BY day DESC LIMIT ?",
            params=[last_days],
        ).fetchall()
    comparisons = []
    for day, revenue, n, aov in rows:
        b = baseline.get(str(day))
        comparisons.append(
            {
                "day": str(day),
                "revenue_usd": round(revenue, 2),
                "baseline_revenue_usd": round(b["revenue_usd"], 2) if b else None,
                "revenue_ratio": round(revenue / b["revenue_usd"], 3) if b and b["revenue_usd"] else None,
                "aov_median_usd": round(aov, 2),
                "baseline_aov_median_usd": round(b["aov_median_usd"], 2) if b else None,
                "aov_ratio": round(aov / b["aov_median_usd"], 3) if b and b["aov_median_usd"] else None,
                "order_count": n,
                "baseline_order_count": b["order_count"] if b else None,
            }
        )
    return {"comparisons": comparisons, "baseline_source": str(baseline_path.relative_to(REPO_ROOT))}


def get_metric_snapshot(root: Path | None = None) -> MetricSnapshot:
    metric = settings.metric_snapshot_path if root is None else root / "data/warehouse/metric_snapshot.json"
    raw = json.loads(metric.read_text())
    baselines = settings.baselines_dir if root is None else root / "pipeline/baselines"
    baseline_path = baselines / "daily_revenue_baseline.json"
    baseline = {}
    if baseline_path.exists():
        baseline = {r["day"]: r["revenue_usd"] for r in json.loads(baseline_path.read_text())}
    daily = [
        DailyPoint(day=d["day"], revenue_usd=d["revenue_usd"], baseline=baseline.get(d["day"]))
        for d in raw.get("daily", [])
    ]
    ratio = raw["anomaly_ratio"]
    return MetricSnapshot(
        kpi_day=raw["kpi_day"],
        revenue=raw["revenue"],
        expected_revenue=raw["expected_revenue"],
        anomaly_ratio=ratio,
        status="anomalous" if (ratio > 1.5 or ratio < 0.6) else "ok",
        daily=daily,
    )


def read_transform(name: str) -> dict[str, str]:
    """Read a transformation's SQL source (path-safe)."""
    fname = Path(name).name
    if not fname.endswith(".sql"):
        fname += ".sql"
    path = settings.transforms_dir / fname
    if not path.exists():
        available = sorted(p.name for p in settings.transforms_dir.glob("*.sql"))
        raise FileNotFoundError(f"unknown transform {fname!r}; available: {available}")
    return {"file": str(path.relative_to(REPO_ROOT)), "sql": path.read_text()}


def list_transforms() -> list[str]:
    return sorted(p.name for p in settings.transforms_dir.glob("*.sql"))


def _run_pipeline(root: Path, args: list[str], timeout: int) -> subprocess.CompletedProcess:
    # The build and invariants need DuckDB and pytest, never API keys, .env,
    # provider credentials, ambient pytest addopts or third-party test plugins.
    env = {key: os.environ[key] for key in ("PATH", "LANG", "SYSTEMROOT", "TMPDIR") if key in os.environ}
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    return subprocess.run(
        [sys.executable, "-I", "-B", *args], cwd=root, env=env,
        capture_output=True, text=True, timeout=timeout,
    )


def rebuild_warehouse(root: Path = REPO_ROOT) -> dict[str, Any]:
    """Build from the transforms and CSVs in the supplied fixture."""
    proc = _run_pipeline(root, ["pipeline/run.py"], timeout=90)
    return {"ok": proc.returncode == 0, "stdout": proc.stdout[-2000:], "stderr": proc.stderr[-2000:]}


def run_invariants(root: Path = REPO_ROOT) -> TestReport:
    """Run the pipeline invariant suite; parse structured results from junit xml."""
    with tempfile.TemporaryDirectory(prefix="blackbox-invariants-") as tmp:
        xml_path = Path(tmp) / "invariants.xml"
        proc = _run_pipeline(
            root, ["-m", "pytest", "-p", "no:cacheprovider", "pipeline/invariants", "-q", f"--junitxml={xml_path}"],
            timeout=120,
        )
        try:
            return _invariant_report(ET.parse(xml_path).getroot(), proc.returncode)
        except (OSError, ET.ParseError, ValueError, KeyError) as exc:
            return TestReport(
                total=0, passed=0, failed=1,
                failures=[TestFailure(name="pytest", message=f"{exc}: {proc.stderr[-500:]}")],
            )


def _invariant_report(root: ET.Element, returncode: int) -> TestReport:
    """Check the pytest exit code and individual cases against its single summary."""
    suites = [root] if root.tag == "testsuite" else root.findall("testsuite")
    if len(suites) != 1:
        raise ValueError("expected a single pytest suite")
    suite = suites[0]
    cases = suite.findall("testcase")
    total = int(suite.attrib["tests"])
    names = {(case.get("classname"), case.attrib["name"]) for case in cases}
    if not total or total != len(cases) or total != len(names):
        raise ValueError("missing or duplicate invariant results")
    counts = {}
    for outcome, attr in (("failure", "failures"), ("error", "errors"), ("skipped", "skipped")):
        counts[attr] = sum(case.find(outcome) is not None for case in cases)
        if counts[attr] != int(suite.attrib[attr]):
            raise ValueError(f"inconsistent pytest {attr} count")
    failed = counts["failures"] + counts["errors"]
    if returncode != (1 if failed else 0):
        raise ValueError(f"pytest exit code {returncode} inconsistent with report")
    failures = []
    for case in cases:
        for bad in list(case.iter("failure")) + list(case.iter("error")):
            failures.append(
                TestFailure(
                    name=f"{case.get('classname', '')}::{case.get('name', '')}",
                    message=(bad.get("message") or "")[:400],
                )
            )
    return TestReport(total=total, passed=total - failed - counts["skipped"], failed=failed, failures=failures)


# -- helpers ------------------------------------------------------------------

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")


def _validate_ident(ident: str) -> None:
    if not _IDENT_RE.match(ident):
        raise ValueError(f"invalid identifier: {ident!r}")


_TIME_COLUMNS = ["order_ts", "day", "date", "created_at", "rate_date"]


def _pick_time_column(table: str) -> str:
    with _connect() as con:
        cols = [r[0] for r in con.sql(f"DESCRIBE {table}").fetchall()]
    for c in _TIME_COLUMNS:
        if c in cols:
            return c
    raise ValueError(f"no known time column in {table}; columns={cols}")
