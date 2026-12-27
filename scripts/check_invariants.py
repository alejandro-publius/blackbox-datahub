"""Return success only for a complete, passing pipeline invariant report."""

import sys

from blackbox.invariants import EXPECTED_INVARIANTS, all_invariants_passed, read_invariant_report


if __name__ == "__main__":
    report = read_invariant_report(sys.argv[1])
    print(f"{report.passed}/{report.total} passed (expected {EXPECTED_INVARIANTS})")
    for failure in report.failures:
        print(f"{failure.name}: {failure.message}", file=sys.stderr)
    sys.exit(0 if all_invariants_passed(report) else 1)
