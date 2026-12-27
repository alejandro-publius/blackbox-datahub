#!/usr/bin/env bash
# Deterministic, keyless proof path for judges — the same evidence CI runs.
#
# Needs NO Anthropic key, NO live DataHub, NO GitHub token, NO Phoenix, and no
# network beyond the package installs the project already requires. It never
# runs a live agent, never touches a git remote, and never opens a PR.
# Build the healthy fixture away from the current operator's demo.
set -uo pipefail
cd "$(dirname "$0")/.."
work=$(mktemp -d "${TMPDIR:-/tmp}/blackbox-check.XXXXXXXX") || exit 1
trap 'rm -rf -- "$work"' EXIT
export BLACKBOX_TRACING=false BLACKBOX_CREATE_PR=false ANTHROPIC_API_KEY=""
export UV_FROZEN=true NEXT_TELEMETRY_DISABLED=1 PYTEST_ADDOPTS=""
export WAREHOUSE_PATH="$work/data/warehouse/blackbox.duckdb"
export METRIC_SNAPSHOT_PATH="$work/data/warehouse/metric_snapshot.json"
export INCIDENTS_DIR="$work/incidents"

pass=0; fail=0
declare -a LINES
step() { # step <label> <var-with-detail> <status>
  if [ "$3" = "PASS" ]; then pass=$((pass+1)); else fail=$((fail+1)); fi
  LINES+=("$(printf '%-22s %s — %s' "$1" "$3" "$2")")
}

echo "▸ BlackBox judge check — deterministic, no API key required"
echo

# ── 1. backend unit tests ───────────────────────────────────────────────────
# tests/ opens the warehouse read-only, so build the HEALTHY fixture first.
echo "① building the healthy fixture (deterministic, seed-pinned) …"
if uv run python - "$work" <<'PY'
import shutil
import sys
from pathlib import Path
from pipeline.generate_sources import generate
from pipeline.run import build

root = Path(sys.argv[1])
sources, warehouse = root / "data/sources", root / "data/warehouse"
for folder in ("pipeline/baselines", "pipeline/invariants"):
    shutil.copytree(folder, root / folder)
generate("healthy", sources, warehouse)
build(sources, warehouse)
PY
then
  fixture_ok=1
else
  fixture_ok=0
fi

# Use the same per-case and summary validation as repair verification.
# The caller checks the actual pytest exit code before reading the report.
check_report() {
  uv run python - "$1" "$2" <<'PY'
import sys
from blackbox.invariants import all_invariants_passed, read_invariant_report, read_unit_report

if sys.argv[2] == "invariants":
    report = read_invariant_report(sys.argv[1])
    passed = all_invariants_passed(report)
else:
    report = read_unit_report(sys.argv[1])
    passed = report.total > 0 and report.passed == report.total and not report.failures
if not passed:
    for failure in report.failures:
        print(f"{failure.name} {failure.message}", file=sys.stderr)
    sys.exit(f"{report.passed}/{report.total} tests passed. Skips are incomplete.")
print(f"{report.passed}/{report.total}")
PY
}

echo "② backend unit tests …"
if [ "$fixture_ok" = "1" ] \
   && out=$(uv run pytest tests/ -p no:warnings --junitxml="$work/unit.xml" 2>&1) \
   && counts=$(check_report "$work/unit.xml" backend); then
  step "backend:" "$counts tests" PASS
else
  step "backend:" "see output below" FAIL
  printf '%s\n' "${out:-fixture build failed}" | tail -15
fi

# ── 2. invariants on the healthy fixture: must be exactly N/N ───────────────
echo "③ pipeline invariants on the healthy fixture …"
if [ "$fixture_ok" = "1" ] \
   && uv run pytest --rootdir="$work" "$work/pipeline/invariants" -q -p no:warnings --junitxml="$work/inv.xml" \
   && counts=$(check_report "$work/inv.xml" invariants); then
  step "healthy pipeline:" "$counts" PASS
else
  step "healthy pipeline:" "suite did not run clean" FAIL
fi

# ── 3. frontend lint + production build ─────────────────────────────────────
echo "④ frontend lint + production build …"
if [ -d frontend/node_modules ]; then
  if (cd frontend && npm run lint >/dev/null 2>&1 && npm run build >/dev/null 2>&1); then
    step "frontend lint/build:" "clean" PASS
  else
    step "frontend lint/build:" "failed — run 'cd frontend && npm run build'" FAIL
  fi
else
  step "frontend lint/build:" "SKIPPED — run 'cd frontend && npm ci' first" FAIL
fi

# ── 4. no tracked secrets ───────────────────────────────────────────────────
echo "⑤ tracked-secret scan …"
hits=$(git ls-files -z \
  | xargs -0 grep -lE 'sk-ant-api03-[A-Za-z0-9_-]{40,}|-----BEGIN (RSA |OPENSSH |EC )?PRIVATE KEY-----|AKIA[0-9A-Z]{16}' \
    2>/dev/null | grep -v '^scripts/judge_check.sh$' || true)
env_tracked=$(git ls-files | grep -c '^\.env$' || true)
if [ -z "$hits" ] && [ "$env_tracked" = "0" ]; then
  step "secrets:" "none tracked, .env ignored" PASS
else
  step "secrets:" "FOUND: ${hits:-.env is tracked}" FAIL
fi

echo
echo "BLACKBOX JUDGE CHECK"
printf '%s\n' "${LINES[@]}"
echo "No API key, live DataHub, GitHub token or Phoenix used. No remote touched."
echo

if [ "$fail" -gt 0 ]; then
  echo "✗ $fail check(s) failed."
  exit 1
fi
echo "✓ all $pass checks passed."
