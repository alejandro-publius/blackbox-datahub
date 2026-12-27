"""Validate the identity and outcome of every expected warehouse check."""

from pathlib import Path
import xml.etree.ElementTree as ET

from .models import TestFailure, TestReport

# The demo is date-pinned. Review this list alongside any intentional changes
# to the invariant suite. A replaced test can leave the total unchanged.
CLASS = "pipeline.invariants.test_invariants"
EXPECTED = frozenset(
    {
        "test_order_id_unique",
        "test_no_null_order_id",
        "test_no_null_amount",
        "test_no_null_order_ts",
        "test_currency_in_known_set",
        "test_processor_in_known_set",
        "test_fct_day_count_matches_order_days",
        "test_stg_row_conservation",
        "test_fct_order_sum_matches_stg",
        "test_no_nonpositive_amounts",
        "test_max_usd_amount_sane",
        "test_aov_median_in_range[2026-08-03]",
        "test_aov_median_in_range[2026-08-04]",
        "test_aov_median_in_range[2026-08-05]",
        "test_aov_median_in_range[2026-08-06]",
        "test_aov_median_in_range[2026-08-07]",
        "test_aov_median_in_range[2026-08-08]",
        "test_aov_median_in_range[2026-08-09]",
        "test_revenue_continuity[2026-08-03]",
        "test_revenue_continuity[2026-08-04]",
        "test_revenue_continuity[2026-08-05]",
        "test_revenue_continuity[2026-08-06]",
        "test_revenue_continuity[2026-08-07]",
        "test_revenue_continuity[2026-08-08]",
        "test_revenue_continuity[2026-08-09]",
        "test_historical_immutability_aggregate",
        "test_historical_spot_day[2026-05-20]",
        "test_historical_spot_day[2026-06-25]",
        "test_historical_spot_day[2026-07-30]",
        "test_fx_rate_coverage",
        "test_fx_rates_positive",
        "test_metric_matches_fct_latest",
    }
)
EXPECTED_INVARIANTS = len(EXPECTED)


def all_invariants_passed(report: TestReport) -> bool:
    """Apply the same completeness check in repairs, evals and CI."""
    return report.total == report.passed == EXPECTED_INVARIANTS and report.failed == 0 and not report.failures


def invalid(reason: str) -> TestReport:
    return TestReport(
        total=0, passed=0, failed=1, failures=[TestFailure(name="pytest", message=reason[:400])]
    )


def read_invariant_report(xml_path: str | Path) -> TestReport:
    """Accept one pytest suite with all its named cases and matching summary."""
    return _read_report(xml_path, require_warehouse=True)


def read_unit_report(xml_path: str | Path) -> TestReport:
    """Validate the backend test run without assuming a fixed number of unit tests."""
    return _read_report(xml_path, require_warehouse=False)


def _read_report(xml_path: str | Path, *, require_warehouse: bool) -> TestReport:
    try:
        root = ET.parse(xml_path).getroot()
    except (ET.ParseError, OSError) as e:
        return invalid(f"Unable to read invariant report: {e}")
    suites = [root] if root.tag == "testsuite" else root.findall("testsuite")
    if root.tag not in ("testsuite", "testsuites") or len(suites) != 1:
        return invalid("Expected a single pytest suite")
    suite = suites[0]
    cases = suite.findall("testcase")
    identities = {(case.get("classname"), case.get("name")) for case in cases}
    if require_warehouse:
        names = {name for cls, name in identities if cls == CLASS}
        if len(cases) != EXPECTED_INVARIANTS or names != EXPECTED:
            missing = ", ".join(sorted(EXPECTED - names))
            return invalid(f"Unexpected invariant set ({len(cases)} rows). Missing: {missing or 'none'}")
    elif not cases or len(identities) != len(cases) or any(not name for _, name in identities):
        return invalid("Missing or duplicate backend test results")
    counts = {"tests": len(cases), "failures": 0, "errors": 0, "skipped": 0}
    failures = []
    for case in cases:
        outcomes = [item for item in case if item.tag in ("failure", "error", "skipped")]
        if len(outcomes) > 1:
            return invalid(f"Conflicting outcomes for {case.get('name')}")
        for outcome in outcomes:
            if outcome.tag == "skipped":
                counts["skipped"] += 1
                continue
            counts[outcome.tag + "s"] += 1
            failures.append(
                TestFailure(
                    name=f"{case.get('classname')}::{case.get('name')}",
                    message=(outcome.get("message") or "")[:400],
                )
            )
    if any(suite.get(key) != str(n) for key, n in counts.items()):
        return invalid("JUnit summary disagrees with individual test outcomes")
    return TestReport(
        total=len(cases),
        passed=len(cases) - len(failures) - counts["skipped"],
        failed=len(failures),
        failures=failures,
    )
