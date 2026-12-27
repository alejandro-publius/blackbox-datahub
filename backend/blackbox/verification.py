"""One acceptance rule for the demo, tracing and offline grading."""

import math

from .invariants import all_invariants_passed
from .models import MetricSnapshot, TestReport


def invariants_passed(report: TestReport | None) -> bool:
    return report is not None and all_invariants_passed(report)


def repair_passed(report: TestReport | None, metric: MetricSnapshot | None) -> bool:
    return (
        invariants_passed(report) and metric is not None and metric.status == "ok"
        and math.isfinite(metric.revenue) and math.isfinite(metric.expected_revenue)
        and metric.revenue > 0 and metric.expected_revenue > 0
        and 0.8 <= metric.anomaly_ratio <= 1.3
        and 0.8 <= metric.revenue / metric.expected_revenue <= 1.3
    )
