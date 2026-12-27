"""Eval-only check for date and amount shortcuts in a verified order transform.

The incident fixture never varies processor independently of migration date.
Crossing those factors tests this particular failure mode. A pass on twelve
synthetic orders cannot establish correctness for all future orders.
"""

import math
import os
import runpy
import subprocess
import sys
import tempfile
from decimal import Decimal
from itertools import product
from pathlib import Path

DAYS = ("2026-08-06", "2026-08-08")  # either side of the August 7 cutover
PROCESSORS = ("legacy_pos", "shopgate", "cloudpay_v2")
AMOUNTS = (725, 1739)
TOTAL = len(DAYS) * len(PROCESSORS) * len(AMOUNTS)


def count_matches(sql: str) -> int | None:
    """Return the number correct, or None for a failed run or invalid row set."""
    try:
        with tempfile.TemporaryDirectory(prefix="blackbox-probe-") as directory:
            env = {key: os.environ[key] for key in ("LANG", "SYSTEMROOT") if key in os.environ}
            proc = subprocess.run(
                [sys.executable, "-I", "-B", str(Path(__file__).resolve())],
                cwd=directory, env={**env, "TMPDIR": directory}, input=sql.encode(),
                capture_output=True, timeout=90, check=True,
            )
        matched = int(proc.stdout)
        return matched if 0 <= matched <= TOTAL else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _probe(sql: str) -> int:
    import duckdb

    # Load only the trusted runner next to the eval, never Python from the
    # proposal or temporary cwd. No application settings or .env in this child.
    runner = runpy.run_path(str(Path(__file__).resolve().parents[1] / "pipeline/run.py"))
    columns = runner["RAW_TABLES"]["raw_orders"][1]
    schema = ", ".join(f"{name} {kind}" for name, kind in columns.items())
    rows = []
    expected = {}
    for i, (day, processor, amount) in enumerate(product(DAYS, PROCESSORS, AMOUNTS)):
        order_id = f"{i:016x}"
        rows.append((order_id, f"{day}T12:00:00Z", "CUST-00001", "USD", amount, processor, "completed"))
        expected[order_id] = amount / 100 if processor == "cloudpay_v2" else amount

    with duckdb.connect() as con:
        con.execute("SET TimeZone = 'UTC'")
        con.execute("CREATE SCHEMA raw")
        con.execute("CREATE SCHEMA staging")
        con.execute(f"CREATE TABLE raw.raw_orders ({schema})")
        con.executemany("INSERT INTO raw.raw_orders VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
        runner["lock_connection"](con)
        runner["run_transform"](con, "stg_orders.sql", sql)
        actual = con.execute("SELECT order_id, amount FROM staging.stg_orders").fetchmany(TOTAL + 1)
    # A dict alone would silently collapse duplicate IDs. Require a bijection.
    if len(actual) != TOTAL or {key for key, _ in actual} != expected.keys():
        raise ValueError("the transform changed the set or multiplicity of order IDs")
    return sum(
        isinstance(value, (int, float, Decimal)) and not isinstance(value, bool)
        and math.isclose(value, expected[key], rel_tol=0, abs_tol=1e-9)
        for key, value in actual
    )


if __name__ == "__main__":
    print(_probe(sys.stdin.buffer.read().decode("utf-8")))
