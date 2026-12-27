"""One acceptance rule for the demo, tracing and offline grading."""

import math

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
    return (
        invariants_passed(report) and metric is not None and metric.status == "ok"
        and math.isfinite(metric.revenue) and math.isfinite(metric.expected_revenue)
        and metric.revenue > 0 and metric.expected_revenue > 0
        and 0.8 <= metric.anomaly_ratio <= 1.3
        and 0.8 <= metric.revenue / metric.expected_revenue <= 1.3
    )
