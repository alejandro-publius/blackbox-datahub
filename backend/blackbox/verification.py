"""One acceptance rule for the demo, tracing and offline grading."""

from .models import MetricSnapshot, TestReport

# Pinned alongside the healthy-fixture job in .github/workflows/ci.yml.
# A clean result on a subset of the suite does not verify this pipeline.
EXPECTED_INVARIANTS = 32


def invariants_passed(report: TestReport | None) -> bool:
    return (
        report is not None
        and report.passed == report.total == EXPECTED_INVARIANTS
        and report.failed == 0
        and not report.failures
    )


def repair_passed(report: TestReport | None, metric: MetricSnapshot | None) -> bool:
    return invariants_passed(report) and metric is not None and 0.8 <= metric.anomaly_ratio <= 1.3
