"""First end-to-end vertical slice, run directly against the engine (no UI):
broken KPI -> investigate -> root cause -> repair -> verify -> writeback.

Run: uv run --frozen python scripts/vertical_slice.py [--unattended]
"""

import argparse
import json

from blackbox import review
from blackbox.agent.investigator import run_approved_repair, run_investigation, run_repair_phase
from blackbox.config import settings
from blackbox.models import IncidentStage, IncidentState
from blackbox.store import IncidentStore


def main() -> None:
    ap = argparse.ArgumentParser()
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--pause", action="store_true", help="review the SQL before applying it (default)")
    mode.add_argument(
        "--unattended", action="store_true",
        help="allow automatic local repair and DataHub updates in a disposable demo. No GitHub publication",
    )
    ap.add_argument(
        "--report",
        default="Revenue just jumped roughly 100x on the executive dashboard. Is this real?",
    )
    args = ap.parse_args()
    if args.unattended and settings.blackbox_create_pr:
        ap.error("Set BLACKBOX_CREATE_PR=false for an unattended run")

    store = IncidentStore()
    state = IncidentState(report_text=args.report, operator=None if args.unattended else "local-cli")
    store.save(state)
    print("incident:", state.id, flush=True)

    final = run_investigation(state.id, store, pause_before_repair=not args.unattended)
    if not args.unattended and final.stage == IncidentStage.ROOT_CAUSE_CONFIRMED:
        print("Generating a draft for review", flush=True)
        final = run_repair_phase(state.id, store)
        if final.review and final.patch:
            print("Diagnosis:", final.root_cause.summary)
            print("Asset:", final.root_cause.asset_urn, "Field:", final.root_cause.field)
            print("Base:", final.patch.base_commit, "Expires:", final.review.expires_at)
            print(final.patch.diff)
            print("A passing repair will be installed and committed locally.")
            print("Request DataHub resolution at", final.review.datahub_target)
            if final.review.publish_pr and final.review.publish_target:
                print("Also push a branch and request a GitHub PR against", final.review.publish_target)
            try:
                approved = input("Apply if all checks pass? Type approve to proceed: ") == "approve"
            except (EOFError, KeyboardInterrupt):
                approved = False
            review.decide(final, "local-cli", final.review.fingerprint, approved)
            store.save(final)
            if approved:
                final = run_approved_repair(state.id, store)

    print("\n=== FINAL ===")
    print("stage:", final.stage.value)
    if final.root_cause:
        print("root_cause.summary:", final.root_cause.summary)
        print("root_cause.asset:", final.root_cause.asset_urn)
        print("root_cause.field:", final.root_cause.field)
    print("patch:", final.patch.file if final.patch else None, final.patch.status if final.patch else "")
    if final.tests_after:
        print(f"tests_after: {final.tests_after.passed}/{final.tests_after.total}")
    if final.metric_before and final.metric_after:
        print(
            f"KPI: {final.metric_before.revenue:,.0f} ({final.metric_before.anomaly_ratio:.1f}x) -> "
            f"{final.metric_after.revenue:,.0f} ({final.metric_after.anomaly_ratio:.2f}x)"
        )
    print("git:", json.dumps(final.git_artifact.model_dump()) if final.git_artifact else None)
    print("writeback:", json.dumps(final.writeback.model_dump()) if final.writeback else None)
    print("hypotheses:", [(h.description[:60], h.status) for h in final.hypotheses])
    print("evidence count:", len(final.evidence), "by source:",
          {s: sum(1 for e in final.evidence if e.source == s) for s in {e.source for e in final.evidence}})
    print("error:", final.error)
    print("\nsummary:\n", (final.final_summary or "")[:2000])


if __name__ == "__main__":
    main()
