"use client";

import { useEffect, useRef, useState } from "react";
import { FileDiff, X } from "lucide-react";
import { DiffView } from "@/components/DiffView";
import { Button } from "@/components/ui/button";
import type { IncidentState, ProposedPatch, RepairReview } from "@/lib/types";

function ReviewEvidence({ incident }: { incident: IncidentState }) {
  const cause = incident.root_cause;
  if (!cause) return null;
  const asset = incident.nodes.find((n) => n.urn === cause.asset_urn)?.name;
  const cited = incident.evidence.filter((e) => cause.evidence_ids.includes(e.id));
  const profiles = cited.flatMap((item) => {
    if (item.source !== "warehouse" || item.kind !== "profile" ||
        !item.data || typeof item.data !== "object") return [];
    const data = item.data as Record<string, unknown>;
    if (typeof data.table !== "string" || typeof data.column !== "string" ||
        data.table.toLowerCase() !== asset?.toLowerCase() ||
        data.column.toLowerCase() !== cause.field.toLowerCase() ||
        data.as_of !== incident.metric_before?.kpi_day || data.reference_days !== 28 ||
        typeof data.median_ratio !== "number") return [];
    return [{ id: item.id, ratio: data.median_ratio }];
  });
  const day = incident.metric_before?.kpi_day;
  return (
    <section className="space-y-1 rounded-md border border-zinc-700 bg-zinc-950/60 p-3 text-sm break-words">
      <p className="text-xs text-zinc-400">Evidence for the diagnosis · {day}</p>
      <p className="font-mono break-all text-sky-300">{asset ?? cause.asset_urn}.{cause.field}</p>
      {profiles.length > 0 ? (
        <p className="text-zinc-200">
          The column median was {profiles[0].ratio.toFixed(2)}× the median of 28 reference days.
        </p>
      ) : (
        <p className="text-amber-300">Check the cited profiles in the incident before approving.</p>
      )}
      <p className="text-xs leading-relaxed text-zinc-400">
        This comparison covers all rows. It cannot establish which group caused the change.
        Check the scope of the SQL below.
      </p>
      <p className="text-xs text-zinc-400">
        {incident.writeback?.incident_urn
          ? "Declining leaves the DataHub incident untouched."
          : "No incident ID was confirmed. A local repair may still leave DataHub incomplete."}
      </p>
    </section>
  );
}

export function RepairReviewDialog({
  incident, patch, review, busy, error, onDecide, onDismiss,
}: {
  incident: IncidentState;
  patch: ProposedPatch;
  review: RepairReview;
  busy: boolean;
  error: string | null;
  onDecide: (approve: boolean) => void;
  onDismiss: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const expires = Date.parse(review.expires_at);
  const [expired, setExpired] = useState(() => !(expires > Date.now()));
  useEffect(() => {
    const modal = dialog.current;
    modal?.showModal();
    const timer = window.setTimeout(() => setExpired(true), Math.max(0, expires - Date.now()));
    return () => {
      window.clearTimeout(timer);
      modal?.close();
    };
  }, [expires]);

  return (
    <dialog
      ref={dialog}
      aria-labelledby="review-heading"
      onCancel={onDismiss}
      className="m-auto max-h-[92dvh] w-[min(50rem,95vw)] overflow-y-auto rounded-xl border border-zinc-700 bg-zinc-900 text-zinc-100 shadow-2xl backdrop:bg-black/65"
    >
      <header className="flex items-center justify-between gap-3 border-b border-zinc-800 px-5 py-4">
        <h2 id="review-heading" className="flex items-center gap-2 text-lg font-semibold">
          <FileDiff className="size-5 text-amber-400" /> Review SQL repair
        </h2>
        <Button variant="ghost" size="icon-sm" onClick={onDismiss} aria-label="Inspect incident">
          <X />
        </Button>
      </header>
      <section className="space-y-4 p-5">
        <ReviewEvidence incident={incident} />
        <div>
          <p className="text-xs font-medium tracking-wider text-zinc-400 uppercase">
            Proposed by the agent
          </p>
          <p className="mt-1 break-words text-sm leading-relaxed">{patch.reasoning}</p>
        </div>
        <DiffView file={patch.file} diff={patch.diff} />
        <details className="rounded-md border border-zinc-700 px-3 py-2 font-mono text-xs text-zinc-300">
          <summary className="cursor-pointer text-zinc-200">Full SQL and review record</summary>
          <pre className="mt-3 overflow-auto pb-2">{patch.new_content}</pre>
          <dl className="mt-3 grid grid-cols-[auto_1fr] gap-x-3 gap-y-2 text-[11px] break-all">
            <dt>Incident</dt><dd>{incident.id}</dd>
            <dt>Git base</dt><dd>{patch.base_commit}</dd>
            <dt>SQL SHA-256</dt><dd>{patch.after_sha256}</dd>
            <dt>Review ID</dt><dd>{review.fingerprint}</dd>
          </dl>
        </details>
        <p className="text-sm leading-relaxed text-zinc-300">
          Approval tests this draft in a separate warehouse. Only after all 32 checks pass and the
          KPI returns to range will BlackBox install the repair, commit it locally and request a
          DataHub update at <strong className="break-all">{review.datahub_target ?? "an unrecorded destination (request a new draft)"}</strong>.{" "}
          {review.publish_pr && review.publish_target ? (
            <strong className="break-all text-amber-300">
              It will also push a branch and request a GitHub PR against {review.publish_target}.
            </strong>
          ) : review.publish_pr
            ? "No GitHub destination was confirmed. Publication will be skipped."
            : "GitHub publication is off."}
        </p>
        {error && <p role="alert" className="text-sm text-red-300">{error}</p>}
      </section>
      <footer className="flex flex-wrap items-center justify-between gap-3 border-t border-zinc-700 px-5 py-4">
        <span className="text-xs text-zinc-400" role="status">
          {expired ? "Review expired. Decline and investigate again."
            : `Review by ${new Date(expires).toLocaleTimeString()}`}
        </span>
        <div className="flex flex-wrap gap-2">
          <Button variant="outline" disabled={busy} onClick={() => onDecide(false)}
            className="border-zinc-600 bg-zinc-900 text-zinc-200 hover:bg-zinc-800">Decline</Button>
          <Button disabled={busy || expired} onClick={() => onDecide(true)}
            className="bg-amber-400 text-zinc-950 hover:bg-amber-300">Approve and verify</Button>
        </div>
      </footer>
    </dialog>
  );
}
