"""Repair engine: applies LLM-planned fixes as real file changes, verifies them by
re-executing the pipeline + invariant suite, and produces a real git artifact
(optionally published as a real GitHub pull request).

The LLM proposes the full new content of a transform; the diff is computed
deterministically here (difflib), so the displayed patch is always the patch
that actually ran. Likewise the PR body is rendered from the recorded
IncidentState only — every number in it is a number some tool actually produced.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import re
import subprocess
import tempfile
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Any

from .config import REPO_ROOT, settings
from .models import GitArtifact, IncidentStage, IncidentState, MetricSnapshot, ProposedPatch, TestReport
from . import warehouse
from .verification import repair_passed


def _resolve_transform(file_rel: str) -> Path:
    path = REPO_ROOT / file_rel
    if (
        not re.fullmatch(r"pipeline/transforms/[A-Za-z0-9_]+\.sql", file_rel)
        or path.parent != settings.transforms_dir or path.resolve() != path
    ):
        raise ValueError(f"repairs may only modify pipeline transforms, got {file_rel!r}")
    if not path.is_file():
        raise FileNotFoundError(file_rel)
    return path


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def git_head() -> str:
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, text=True).strip()


def propose_patch(file_rel: str, new_content: str, reasoning: str) -> ProposedPatch:
    path = _resolve_transform(file_rel)
    original = path.read_bytes()
    old = original.decode("utf-8")
    new_content = new_content.replace("\r\n", "\n")
    if len(new_content.encode()) > 64 * 1024 or any(
        c not in "\t\n" and unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") for c in new_content
    ):
        raise ValueError("use a reviewable SQL file under 64 KiB without hidden control characters")
    if not new_content.endswith("\n"):
        new_content += "\n"
    diff = "".join(
        difflib.unified_diff(
            old.splitlines(keepends=True),
            new_content.splitlines(keepends=True),
            fromfile=f"a/{file_rel}",
            tofile=f"b/{file_rel}",
        )
    )
    if not diff:
        raise ValueError("proposed content is identical to the current file")
    return ProposedPatch(
        file=file_rel, diff=diff, reasoning=reasoning, new_content=new_content,
        before_sha256=digest(original), after_sha256=digest(new_content.encode()), base_commit=git_head(),
    )


def check_patch(patch: ProposedPatch) -> bytes:
    """Recompute the diff against the current file, including unchanged context."""
    if patch.new_content is None:
        raise ValueError("this proposal predates reviewable repairs")
    fresh = propose_patch(patch.file, patch.new_content, patch.reasoning)
    if fresh != patch.model_copy(update={"status": "proposed"}):
        raise ValueError("the SQL, proposal or base revision changed since the draft")
    return patch.new_content.encode()


def require_installed(patch: ProposedPatch) -> None:
    if (
        patch.new_content is None or digest(patch.new_content.encode()) != patch.after_sha256
        or _resolve_transform(patch.file).read_bytes() != patch.new_content.encode()
        or git_head() != patch.base_commit
    ):
        raise ValueError("the current file or base revision differs from the verified repair")


def apply_patch(patch: ProposedPatch, new_content: str) -> None:
    path = _resolve_transform(patch.file)
    candidate = check_patch(patch)
    if new_content != patch.new_content and new_content + "\n" != patch.new_content:
        raise ValueError("content differs from the proposed repair")
    backup = path.with_suffix(".sql.orig")
    original = path.read_bytes()
    if digest(original) != patch.before_sha256:
        raise ValueError("the source changed before installation")
    with backup.open("xb") as output:
        output.write(original)
    try:
        replace_file(path, candidate, original)
    except Exception:
        backup.unlink()
        raise
    patch.status = "applied"


def replace_file(path: Path, data: bytes, expected: bytes) -> None:
    """Replace a complete file in one step. Refuse edits since the last read."""
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as draft:
        temp = Path(draft.name)
        draft.write(data)
    try:
        temp.chmod(path.stat().st_mode & 0o777)
        if path.is_symlink() or path.read_bytes() != expected:
            raise ValueError(f"{path.name} changed during verification")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def revert_patch(patch: ProposedPatch) -> None:
    path = _resolve_transform(patch.file)
    backup = path.with_suffix(".sql.orig")
    require_installed(patch)
    if backup.is_symlink() or not backup.is_file() or digest(backup.read_bytes()) != patch.before_sha256:
        raise ValueError("missing or changed backup, leaving the transform untouched")
    backup.replace(path)
    patch.status = "rejected"


def restore_demo_transform(store) -> None:
    """Only undo a recorded installation whose bytes and backup still match."""
    status = subprocess.check_output(
        ["git", "status", "--porcelain", "--untracked-files=all", "--", "pipeline/transforms"],
        cwd=REPO_ROOT, text=True,
    ).splitlines()
    backups = list(settings.transforms_dir.glob("*.sql.orig"))
    if not status and not backups:
        return
    for incident_id in store.list_ids():
        state = store.get(incident_id)
        patch = state.patch if state else None
        if not patch or patch.status not in ("testing", "applied", "verified") or not patch.after_sha256:
            continue
        if backups != [REPO_ROOT / f"{patch.file}.orig"]:
            continue
        # A global Git ignore rule may hide the .orig backup.
        if [s for s in status if s != f"?? {patch.file}.orig"] != [f" M {patch.file}"]:
            continue
        if digest(_resolve_transform(patch.file).read_bytes()) == patch.after_sha256:
            revert_patch(patch.model_copy())
            return
    raise ValueError("Unrecognized transform edits or backups. Preserve or commit them before resetting")


def verify_repair() -> tuple[TestReport, MetricSnapshot, bool]:
    """Rebuild the warehouse with the patched transform, run the full invariant
    suite, and recompute the KPI. Success = all tests pass AND KPI back in range.

    Verification checks every named invariant and the pytest completion status.
    A missing, substituted or skipped invariant withholds approval."""
    build = warehouse.rebuild_warehouse()
    if not build["ok"]:
        report = TestReport(total=0, passed=0, failed=1, failures=[])
        snapshot = warehouse.get_metric_snapshot()
        return report, snapshot, False
    report = warehouse.run_invariants()
    snapshot = warehouse.get_metric_snapshot()
    return report, snapshot, repair_passed(report, snapshot)


def make_git_artifact(patch: ProposedPatch, incident_id: str, summary: str) -> GitArtifact:
    """Commit the verified fix on a dedicated branch via a temporary worktree so the
    main working tree (and any concurrent work) is never disturbed."""
    if patch.status != "verified" or not patch.new_content or not patch.base_commit:
        raise ValueError("only verified proposals with recorded content can be committed")
    require_installed(patch)
    candidate = patch.new_content.encode()
    branch = f"blackbox/fix-{incident_id}"
    with tempfile.TemporaryDirectory(prefix="blackbox-fix-") as wt:
        subprocess.run(
            ["git", "worktree", "add", "--detach", wt, patch.base_commit],
            cwd=REPO_ROOT, check=True, capture_output=True,
        )
        try:
            dst = Path(wt) / patch.file
            if dst.is_symlink() or digest(dst.read_bytes()) != patch.before_sha256:
                raise ValueError("the proposed diff does not match the Git base")
            dst.write_bytes(candidate)
            subprocess.run(["git", "add", patch.file], cwd=wt, check=True, capture_output=True)
            msg = (
                f"fix: {summary}\n\n"
                f"Automated repair by BlackBox for incident {incident_id}.\n"
                f"Verified: pipeline invariant suite green, KPI restored to baseline range.\n"
            )
            subprocess.run(["git", "commit", "-m", msg], cwd=wt, check=True, capture_output=True)
            sha = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=wt, check=True, capture_output=True, text=True
            ).stdout.strip()
            committed = subprocess.check_output(["git", "show", f"{sha}:{patch.file}"], cwd=wt)
            paths = subprocess.check_output(
                ["git", "diff", "--name-only", patch.base_commit, sha], cwd=wt, text=True
            ).splitlines()
            if committed != candidate or paths != [patch.file]:
                raise ValueError("the Git commit differs from the verified candidate")
            require_installed(patch)
            subprocess.run(["git", "branch", branch, sha], cwd=wt, check=True, capture_output=True)
            stat = subprocess.run(
                ["git", "show", "--stat", "--oneline", "HEAD"],
                cwd=wt, check=True, capture_output=True, text=True,
            ).stdout.strip()
        finally:
            subprocess.run(
                ["git", "worktree", "remove", "--force", wt], cwd=REPO_ROOT, capture_output=True
            )
    return GitArtifact(branch=branch, commit=sha, diff_stat=stat)


# ---------------------------------------------------------------------------
# Autonomous pull request
#
# Hard safety rules (see tests/test_repair_pr.py):
#   * OFF by default — settings.blackbox_create_pr / BLACKBOX_CREATE_PR.
#   * Only ever runs AFTER verification succeeded; it can never gate or change it.
#   * Only branches named blackbox/fix-* may be pushed, and only to `origin`.
#   * Every failure is swallowed and reported, never raised.
# ---------------------------------------------------------------------------

FIX_BRANCH_PREFIX = "blackbox/fix-"
PR_TITLE_PREFIX = "fix(pipeline): "
PR_TITLE_MAX = 72


def _run(cmd: list[str], timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=REPO_ROOT, capture_output=True, text=True, timeout=timeout)


def _num(v: Any, nd: int = 2) -> str:
    if isinstance(v, bool) or v is None:
        return "n/a"
    if isinstance(v, (int, float)):
        return f"{v:,.{nd}f}"
    return str(v)


def _md_table(headers: list[str], rows: list[list[str]]) -> str:
    out = ["| " + " | ".join(headers) + " |", "|" + "|".join(["---"] * len(headers)) + "|"]
    out += ["| " + " | ".join(r) + " |" for r in rows]
    return "\n".join(out)


def build_pr_title(state: IncidentState) -> str:
    """`fix(pipeline): <root cause>` truncated on a word boundary to <= 72 chars."""
    summary = " ".join((state.root_cause.summary if state.root_cause else "").split())
    if not summary:
        summary = f"verified repair for incident {state.id}"
    budget = PR_TITLE_MAX - len(PR_TITLE_PREFIX)
    if len(summary) > budget:
        cut = summary[: budget - 3]
        if " " in cut[1:]:
            cut = cut[: cut.rfind(" ")]
        summary = cut.rstrip(" ,.;:-—") + "..."
    return PR_TITLE_PREFIX + summary


def _cited_evidence(state: IncidentState) -> list:
    ids = state.root_cause.evidence_ids if state.root_cause else []
    items = [state.evidence_by_id(i) for i in ids]
    return [e for e in items if e is not None]


def _quantitative_block(ev) -> str | None:
    """Render one cited profile / baseline_comparison evidence item as real numbers.

    Reads only `ev.data` — the raw payload the deterministic tool produced.
    """
    data = ev.data
    if not isinstance(data, dict):
        return None
    head = f"**{ev.title}** (`{ev.id}`)"

    if isinstance(data.get("comparisons"), list) and data["comparisons"]:
        rows = []
        for c in data["comparisons"][:8]:
            rows.append(
                [
                    str(c.get("day", "")),
                    _num(c.get("revenue_usd")),
                    _num(c.get("baseline_revenue_usd")),
                    _num(c.get("revenue_ratio"), 3) + "x",
                    _num(c.get("aov_median_usd")),
                    _num(c.get("baseline_aov_median_usd")),
                    f"{c.get('order_count')} / {c.get('baseline_order_count')}",
                ]
            )
        table = _md_table(
            ["day", "revenue", "baseline revenue", "ratio", "AOV median", "baseline AOV",
             "orders / baseline"],
            rows,
        )
        src = data.get("baseline_source")
        tail = f"\n\nBaseline source: `{src}`" if src else ""
        return f"{head}\n\n{table}{tail}"

    if isinstance(data.get("days"), list) and data["days"]:
        rows = [
            [
                str(d.get("day", "")),
                str(d.get("segment", "")),
                str(d.get("n", "")),
                _num(d.get("mean"), 4),
                _num(d.get("median"), 4),
                _num(d.get("min"), 4),
                _num(d.get("max"), 4),
                _num(d.get("null_rate"), 4),
            ]
            for d in data["days"][:10]
        ]
        table = _md_table(
            ["day", "segment", "rows", "mean", "median", "min", "max", "null rate"], rows
        )
        subject = f"`{data.get('table')}.{data.get('column')}`"
        seg = data.get("segment_by")
        subject += f" segmented by `{seg}`" if seg else ""
        return f"{head}\n\n{subject}\n\n{table}"

    if "anomaly_ratio" in data:
        return (
            f"{head}\n\n"
            f"KPI day `{data.get('kpi_day')}`: revenue **{_num(data.get('revenue'))}** vs expected "
            f"**{_num(data.get('expected_revenue'))}** → anomaly ratio "
            f"**{_num(data.get('anomaly_ratio'), 4)}x** (`{data.get('status')}`)."
        )
    return None


def _verified_run(state: IncidentState) -> bool:
    return bool(
        state.stage in (IncidentStage.VERIFIED, IncidentStage.WRITEBACK_COMPLETE)
        and state.patch and state.patch.status == "verified"
        and state.metric_before and state.metric_after
        and state.metric_before.kpi_day == state.metric_after.kpi_day
        and repair_passed(state.tests_after, state.metric_after)
    )


def build_pr_body(state: IncidentState) -> str:
    """Render the PR description as a genuine review artifact.

    Every figure comes out of the recorded IncidentState (evidence payloads, test
    reports, metric snapshots, the difflib patch). Nothing is invented here: fields
    that were never recorded are reported as missing rather than filled in.
    """
    rc = state.root_cause
    cited = _cited_evidence(state)
    parts: list[str] = []

    # 1 — disclosure -------------------------------------------------------
    approval = (
        "A local operator approved this draft for verification and GitHub publication."
        if state.operator and state.review and state.review.decision == "approved"
        and state.review.publish_pr and state.review.publish_target
        else "No operator approval for GitHub publication is recorded."
    )
    proposal = (
        "**BlackBox, an autonomous agent, proposed the SQL.**"
        if state.patch else "No SQL proposal is recorded."
    )
    verification = (
        "The local pipeline rebuilt the warehouse and verified the change."
        if _verified_run(state) else "The record lacks a complete passing verification."
    )
    parts.append(
        "## Repair authorship and review\n\n"
        f"{proposal} {approval} {verification}\n\n"
        "This is a deterministic synthetic demo fixture. Review the evidence, SQL and test results "
        "below. Passing the named invariants cannot establish that the rule works on unseen orders."
    )

    # 2 — root cause -------------------------------------------------------
    if rc is not None:
        parts.append(
            "## Root cause\n\n"
            f"{rc.summary}\n\n"
            + _md_table(
                ["", ""],
                [
                    ["**Blamed asset**", f"`{rc.asset_urn}`"],
                    ["**Blamed field**", f"`{rc.field}`"],
                    ["**Cited evidence**", f"{len(rc.evidence_ids)} item(s)"],
                ],
            )
        )
    else:
        parts.append("## Root cause\n\nNo confirmed root cause was recorded for this incident.")

    # 3 — DataHub evidence summary ----------------------------------------
    counts = Counter(e.source for e in state.evidence)
    by_source = ", ".join(f"`{s}` × {n}" for s, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))
    lines = [
        "## DataHub evidence",
        "",
        f"{len(state.evidence)} evidence item(s) recorded by deterministic tool code — "
        f"{by_source or 'none'}.",
        "",
        "Cited lineage / metadata evidence:",
        "",
    ]
    dh = [e for e in cited if e.kind in ("lineage", "metadata")]
    if dh:
        lines += [f"- `{e.id}` **{e.title}** — {e.detail or e.kind} _(source: {e.source})_" for e in dh]
    else:
        lines.append("- none cited")
    parts.append("\n".join(lines))

    # 4 — quantitative proof ----------------------------------------------
    blocks = [b for b in (_quantitative_block(e) for e in cited
                          if e.kind in ("profile", "baseline_comparison")) if b]
    parts.append(
        "## Quantitative proof\n\n"
        + ("\n\n".join(blocks) if blocks else "No quantitative evidence was cited for this incident.")
    )

    # 5 — the diff ---------------------------------------------------------
    if state.patch is not None:
        parts.append(
            f"## The fix — `{state.patch.file}`\n\n"
            f"{state.patch.reasoning}\n\n"
            "```diff\n" + state.patch.diff.rstrip("\n") + "\n```"
        )
    else:
        parts.append("## The fix\n\nNo patch was recorded for this incident.")

    # 6 — before / after KPI ----------------------------------------------
    def _kpi_row(label: str, m: MetricSnapshot | None) -> list[str]:
        if m is None:
            return [label, "n/a", "n/a", "n/a", "n/a"]
        return [label, m.kpi_day, _num(m.revenue), _num(m.expected_revenue),
                f"**{_num(m.anomaly_ratio, 4)}x** ({m.status})"]

    parts.append(
        "## Verification — KPI before / after\n\n"
        + _md_table(
            ["", "KPI day", "revenue", "expected revenue", "anomaly ratio"],
            [_kpi_row("**before**", state.metric_before), _kpi_row("**after**", state.metric_after)],
        )
        + "\n\nAcceptance band for the anomaly ratio is [0.8, 1.3]; the repair is only marked "
        "verified when the KPI lands inside it."
    )

    # 7 — invariants -------------------------------------------------------
    after, before = state.tests_after, state.tests_before
    inv = ["## Verification — pipeline invariants", ""]
    if after is not None:
        inv.append(f"**{after.passed}/{after.total} passed** after the repair "
                   f"({after.failed} failing).")
    else:
        inv.append("No post-repair invariant run was recorded.")
    if before is not None:
        inv.append("")
        inv.append(f"For comparison, before the repair: {before.passed}/{before.total} passed "
                   f"({before.failed} failing).")
        if before.failures:
            inv.append("")
            inv += [f"- `{f.name}` — {' '.join((f.message or '').split())[:160]}"
                    for f in before.failures[:8]]
    parts.append("\n".join(inv))

    # 8 — provenance footer ------------------------------------------------
    git = state.git_artifact
    stage = getattr(state.stage, "value", state.stage)
    provenance = f"Incident `{state.id}` · stage `{stage}`"
    if git is not None:
        provenance += f" · branch `{git.branch}` · commit `{git.commit[:10]}`"
    parts.append(
        "---\n\n"
        + provenance
        + "\n\nGenerated by BlackBox — autonomous data incident response on DataHub."
    )

    return "\n\n".join(parts) + "\n"


# ------------------------------------------------------------------ publish


_OID = re.compile(r"[a-f0-9]{40}|[a-f0-9]{64}")
_GITHUB_ORIGIN = re.compile(
    r"(?:https://(?:[^/?#@\s\\]+@)?github\.com/|git@github\.com:|ssh://git@github\.com/)"
    r"([a-z0-9][a-z0-9-]{0,38})/([a-z0-9_.-]+?)(?:\.git)?/?",
    re.IGNORECASE | re.ASCII,
)


def _local_git(*args: str) -> str | None:
    """Only accept a single line. Git pushes to *all* configured push URLs."""
    result = _run(["git", *args], timeout=15)
    lines = result.stdout.splitlines()
    return lines[0] if result.returncode == 0 and len(lines) == 1 else None


def publication_target() -> str | None:
    """Resolve owner/name:base from local Git metadata only, excluding any URL credentials."""
    if not settings.blackbox_create_pr:
        return None
    try:
        origin = _GITHUB_ORIGIN.fullmatch(_local_git("remote", "get-url", "--push", "--all", "origin") or "")
        if not origin or origin[2] in (".", "..", ".git"):
            return None
        ref = _local_git("symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")
        prefix = "refs/remotes/origin/"
        if not ref or not ref.startswith(prefix):
            return None
        base = ref[len(prefix):]
        if (
            not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]*", base)
            or ".." in base or base.endswith(".") or base == "HEAD"
            or any(not part or part.startswith(".") or part.endswith(".lock") for part in base.split("/"))
        ):
            return None
        head = _local_git("rev-parse", "--verify", "HEAD")
        if not head or not _OID.fullmatch(head) or _local_git("rev-parse", "--verify", ref) != head:
            return None
        return f"{origin[1]}/{origin[2]}:{base}"
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _gh_ready() -> bool:
    try:
        return _run(["gh", "auth", "status", "--hostname", "github.com"], timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _confirmed_pr(
    artifact: GitArtifact, repo: str, base: str, base_commit: str, reported_url: str,
) -> str | None:
    """A successful create or a matching branch name alone does not prove which PR is open."""
    view = _run([
        "gh", "pr", "view", artifact.branch, "--repo", f"github.com/{repo}",
        "--json", "url,state,isCrossRepository,headRefName,headRefOid,baseRefName,baseRefOid",
    ])
    if view.returncode != 0:
        return None
    pr = json.loads(view.stdout)
    if not isinstance(pr, dict):
        return None
    url = pr.get("url")
    if (
        pr.get("state") != "OPEN" or pr.get("isCrossRepository") is not False
        or pr.get("headRefName") != artifact.branch or pr.get("headRefOid") != artifact.commit
        or pr.get("baseRefName") != base or pr.get("baseRefOid") != base_commit
        or not isinstance(url, str)
        or not re.fullmatch(rf"https://github\.com/{re.escape(repo)}/pull/[1-9][0-9]*", url, re.I | re.ASCII)
        or (reported_url and reported_url != url)
    ):
        return None
    return url


def try_create_pr(
    artifact: GitArtifact, title: str, body: str, *,
    approved_target: str | None = None, approved_base: str | None = None,
) -> dict[str, Any]:
    """Push the fix branch to `origin` and open a PR via `gh`.

    A successful push is recorded separately, even when PR creation or verification fails.
    """
    branch = artifact.branch
    if not re.fullmatch(r"blackbox/fix-[a-zA-Z0-9_-]+", branch):
        return {"status": "failed", "url": None,
                "detail": f"refusing to push {branch!r}: only {FIX_BRANCH_PREFIX}* branches may be pushed"}
    if not settings.blackbox_create_pr:
        return {"status": "disabled", "url": None, "detail": "PR publication disabled"}
    if not approved_target or not approved_base:
        return {"status": "skipped", "url": None, "detail": "No approved publication target and base"}
    remotes = _run(["git", "remote"], timeout=15)
    if remotes.returncode != 0 or "origin" not in remotes.stdout.split():
        return {"status": "skipped", "url": None, "detail": "no `origin` remote configured"}
    if not _gh_ready():
        return {"status": "skipped", "url": None,
                "detail": "`gh auth status` failed (GitHub CLI missing or not authenticated)"}

    if not _OID.fullmatch(artifact.commit):
        return {"status": "failed", "url": None, "detail": "missing a full verified commit id"}
    # Verification can take time. Recheck the checkout *after* CLI preflight.
    target = publication_target()
    if target != approved_target:
        return {"status": "skipped", "url": None, "detail": "GitHub origin or base unavailable or changed"}
    repo, base = target.split(":", 1)
    head = _local_git("rev-parse", "--verify", "HEAD")
    if (
        not head or not _OID.fullmatch(head) or base == branch
        or head != approved_base
    ):
        return {"status": "skipped", "url": None, "detail": "repair base unavailable or changed"}
    refspec = f"{artifact.commit}:refs/heads/{branch}"
    push = _run(
        ["git", "push", "origin", "--no-follow-tags", "--recurse-submodules=no", refspec], timeout=120,
    )
    if push.returncode != 0:
        # Git and gh diagnostics can include credentials. Never copy them into incident evidence.
        return {"status": "failed", "url": None, "detail": f"git push failed (exit {push.returncode})"}

    try:
        with tempfile.TemporaryDirectory(prefix="blackbox-pr-") as directory:
            body_file = Path(directory) / "body.md"
            body_file.write_text(body, encoding="utf-8")
            pr = _run([
                "gh", "pr", "create", "--repo", f"github.com/{repo}", "--base", base,
                "--head", branch, "--title", title, "--body-file", str(body_file),
            ], timeout=90)
        # A rerun can find a PR already open. Confirm it against the same criteria.
        reported = pr.stdout.strip().splitlines() if pr.returncode == 0 else []
        url = _confirmed_pr(artifact, repo, base, head, reported[-1] if reported else "")
    except Exception as exc:
        return {"status": "failed", "pushed": True, "url": None,
                "detail": f"Branch pushed. PR could not be confirmed ({type(exc).__name__})."}
    if not url:
        return {"status": "failed", "pushed": True, "url": None,
                "detail": "Branch pushed. No matching open pull request could be confirmed."}
    return {"status": "created", "pushed": True, "url": url,
            "detail": f"Branch pushed. Open pull request confirmed for {branch} against {target}."}


def publish_repair_pr(state: IncidentState, artifact: GitArtifact) -> dict[str, Any]:
    """Opt-in, best-effort publication of a VERIFIED repair as a real GitHub PR.

    Never raises, never mutates anything but `artifact.pr_url`, and does no work at
    all (not even a subprocess) unless BLACKBOX_CREATE_PR is true — so the demo and
    the evals behave exactly as they did before this existed.
    """
    if not settings.blackbox_create_pr:
        return {
            "status": "disabled", "url": None, "branch": artifact.branch, "pushed": False,
            "title": "PR publication disabled",
            "detail": "BLACKBOX_CREATE_PR is false — the verified fix stays on the local branch.",
        }
    # A previous attempt may have recorded a PR which is now closed or has a different head.
    artifact.pr_url = None
    patch = state.patch
    if not patch or not _verified_run(state):
        return {
            "status": "skipped", "url": None, "branch": artifact.branch, "pushed": False,
            "title": "PR publication skipped", "detail": "Only verified repairs can be published.",
        }
    review = state.review
    if (
        not state.operator or not review or review.decision != "approved"
        or not review.publish_pr or not (review.publish_target or "").strip() or not patch.base_commit
        or state.git_artifact != artifact or artifact.branch != f"{FIX_BRANCH_PREFIX}{state.id}"
    ):
        return {
            "status": "skipped", "url": None, "branch": artifact.branch, "pushed": False,
            "title": "PR publication skipped",
            "detail": "This verified artifact and its publication destination need operator approval.",
        }
    approved_target = review.publish_target
    try:
        title = build_pr_title(state)
        body = build_pr_body(state)
    except Exception as e:  # a malformed state must not cost us the verified repair
        return {
            "status": "failed", "url": None, "branch": artifact.branch, "title": "PR body build failed",
            "detail": f"Could not render the PR ({type(e).__name__})", "pushed": False,
        }
    try:
        res = try_create_pr(
            artifact, title, body, approved_target=approved_target, approved_base=patch.base_commit,
        )
    except Exception as e:  # subprocess timeout / missing binary / anything else
        res = {"status": "failed", "url": None,
               "detail": f"Branch push not confirmed ({type(e).__name__}). Check origin before retrying."}

    status = res.get("status", "failed")
    url = res.get("url")
    if status == "created" and url:
        artifact.pr_url = url
    evidence_title = {
        "created": f"Open pull request confirmed: {url}",
        "skipped": "PR publication skipped",
    }.get(status, "Branch pushed, PR unconfirmed" if res.get("pushed") else "PR publication failed")
    return {
        "status": status, "url": url, "branch": artifact.branch, "title": evidence_title,
        "pushed": res.get("pushed", False),
        "detail": res.get("detail", ""), "pr_title": title, "body_chars": len(body),
        "body_preview": body[:500],
    }
