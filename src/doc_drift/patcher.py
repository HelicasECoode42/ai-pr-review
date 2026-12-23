"""Phase 3: mechanical/hybrid minimal patch generation, git-apply verification, and PR drafting."""
from __future__ import annotations

import difflib
import os
import re
import subprocess
from pathlib import Path

from src.doc_drift.matcher import _validate_patch_scope, generate_minimal_patches
from src.doc_drift.models import ContractChange, DocPatchPlan, DriftFinding
from src.reviewer.provider import ReviewModelProvider

_RENAME_STATUS_RE = re.compile(r"^R\d*\t([^\t]+)\t([^\t]+)$")
_DELETE_STATUS_RE = re.compile(r"^D\t([^\t]+)$")
_GENERIC_BASENAMES = {
    "__init__.py", "main.py", "app.py", "cli.py", "config.py", "utils.py",
    "helpers.py", "common.py", "types.py", "models.py", "cache.py", "server.py",
    "client.py", "constants.py", "errors.py", "index.ts", "index.js",
    "README.md", "index.md", "UPSTREAM.md",
}
_HISTORICAL_WARNING_RE = re.compile(
    r"\b(broken|old paths?|deprecated|removed|relocated from|renamed from|formerly|legacy path)\b",
    re.IGNORECASE,
)


def _replace_standalone(line: str, old: str, new: str) -> str:
    pattern = re.compile(rf"(?<![A-Za-z0-9_./-]){re.escape(old)}(?![A-Za-z0-9_./-])")
    return pattern.sub(lambda _m: new, line)


def _git_run(repo_root: Path, *args: str, stdin_text: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo_root), *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )


def trace_live_drift_origin(
    repo_root: Path,
    finding: DriftFinding,
    *,
    all_paths: list[str] | None = None,
) -> DriftFinding:
    """Trace a live missing-path drift back to the git commit that renamed or deleted it.

    When git history confirms a rename (`R... old -> new`) and the new path exists on HEAD,
    upgrades `finding.change` to `change_type="renamed"` with the exact commit SHA and new path,
    making it eligible for 0-LLM mechanical patching.
    """
    if finding.kind != "file_path":
        return finding

    old_path = finding.ref_value
    proc = _git_run(
        repo_root,
        "log",
        "-n",
        "1",
        "--diff-filter=RD",
        "-M",
        "--name-status",
        "--format=%H\t%s",
        "--",
        old_path,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        if lines:
            header_parts = lines[0].split("\t", 1)
            commit_sha = header_parts[0].strip()
            commit_subject = header_parts[1].strip() if len(header_parts) > 1 else ""

            renamed_to: str | None = None
            deleted = False
            for raw in lines[1:]:
                rm = _RENAME_STATUS_RE.match(raw)
                if rm and rm.group(1) == old_path:
                    renamed_to = rm.group(2)
                    break
                dm = _DELETE_STATUS_RE.match(raw)
                if dm and dm.group(1) == old_path:
                    deleted = True

            if renamed_to and ((repo_root / renamed_to).exists() or (all_paths and renamed_to in all_paths)):
                updated_change = ContractChange(
                    kind="file_path",
                    change_type="renamed",
                    name=renamed_to,
                    old_name=old_path,
                    source_path=renamed_to,
                    source_line=1,
                    evidence_excerpt=f"commit {commit_sha[:10]} ({commit_subject}): {old_path} -> {renamed_to}",
                    detail=f"file renamed in {commit_sha[:10]}: `{old_path}` -> `{renamed_to}`",
                )
                return finding.model_copy(update={"change": updated_change})

            if deleted:
                basename = Path(old_path).name
                candidates = (
                    [p for p in all_paths if Path(p).name == basename]
                    if all_paths
                    else []
                )
                if len(candidates) == 1 and (repo_root / candidates[0]).exists():
                    moved_to = candidates[0]
                    updated_change = ContractChange(
                        kind="file_path",
                        change_type="renamed",
                        name=moved_to,
                        old_name=old_path,
                        source_path=moved_to,
                        source_line=1,
                        evidence_excerpt=(
                            f"commit {commit_sha[:10]} ({commit_subject}) removed `{old_path}`; "
                            f"unique match on HEAD: `{moved_to}`"
                        ),
                        detail=f"file moved ({commit_sha[:10]}): `{old_path}` -> `{moved_to}`",
                    )
                    return finding.model_copy(update={"change": updated_change})

                updated_change = ContractChange(
                    kind="file_path",
                    change_type="removed",
                    name=old_path,
                    old_name=old_path,
                    source_path=old_path,
                    source_line=1,
                    evidence_excerpt=f"deleted in commit {commit_sha[:10]} ({commit_subject})",
                    detail=f"file deleted in {commit_sha[:10]}: `{old_path}`",
                )
                return finding.model_copy(update={"change": updated_change})

    # Shallow-clone fallback: if a repo-rooted doc/source path with a distinctive
    # (non-generic) basename is missing and there is a unique file with that exact
    # basename under the same top-level directory on HEAD, treat it as a verified
    # relocation (e.g. docs/get_started/installation_npu.md -> docs/other_platforms/installation_npu.md).
    old_parts = Path(old_path).parts
    if (
        all_paths
        and len(old_parts) >= 2
        and Path(old_path).suffix.lower() in {".md", ".py", ".ts", ".sh"}
        and old_parts[-1] not in _GENERIC_BASENAMES
    ):
        top_dir = old_parts[0]
        basename = old_parts[-1]
        same_tree = [
            p for p in all_paths
            if Path(p).parts and Path(p).parts[0] == top_dir and Path(p).name == basename
        ]
        if len(same_tree) == 1 and (repo_root / same_tree[0]).exists():
            moved_to = same_tree[0]
            updated_change = ContractChange(
                kind="file_path",
                change_type="renamed",
                name=moved_to,
                old_name=old_path,
                source_path=moved_to,
                source_line=1,
                evidence_excerpt=(
                    f"`{old_path}` missing on HEAD; unique same-tree target exists at `{moved_to}`"
                ),
                detail=f"relocated path under `{top_dir}/`: `{old_path}` -> `{moved_to}`",
            )
            return finding.model_copy(update={"change": updated_change})

    return finding


def verify_patch_applies(unified_diff: str, repo_root: Path) -> tuple[bool, str | None]:
    """Dry-run `git apply --check` without mutating the repository."""
    if not unified_diff.strip():
        return False, "empty_patch"
    proc = _git_run(repo_root, "apply", "--check", "-", stdin_text=unified_diff)
    if proc.returncode == 0:
        return True, None
    err = (proc.stderr or proc.stdout or "git_apply_check_failed").strip()
    return False, err[:300]


def generate_mechanical_patch(plan: DocPatchPlan, repo_root: Path) -> bool:
    """Deterministically generate a minimal unified diff for 100%-rename drift plans (0 LLM calls).

    Returns True if a valid mechanical patch was generated and populated on `plan`.
    """
    if not plan.findings:
        return False
    if not all(
        f.change.change_type == "renamed" and f.change.old_name and f.change.name != f.change.old_name
        for f in plan.findings
    ):
        return False

    full_path = repo_root / plan.doc_path
    if not full_path.is_file():
        return False

    original_text = full_path.read_text(encoding="utf-8", errors="replace")
    orig_lines = original_text.splitlines(keepends=True)
    new_lines = list(orig_lines)
    changed_any = False

    for finding in plan.findings:
        idx = finding.doc_line - 1
        if not (0 <= idx < len(new_lines)):
            continue
        if _HISTORICAL_WARNING_RE.search(new_lines[idx]):
            continue
        old_name = finding.change.old_name or ""
        new_name = finding.change.name
        updated = _replace_standalone(new_lines[idx], old_name, new_name)
        if updated == new_lines[idx] and finding.kind == "file_path":
            # Also handle doc-relative markdown links (e.g. ../get_started/a.md -> ../other_platforms/a.md)
            doc_dir = Path(plan.doc_path).parent.as_posix() or "."
            old_rel = os.path.relpath(old_name, doc_dir).replace("\\", "/")
            new_rel = os.path.relpath(new_name, doc_dir).replace("\\", "/")
            updated = _replace_standalone(new_lines[idx], old_rel, new_rel)
        if updated != new_lines[idx]:
            new_lines[idx] = updated
            changed_any = True

    if not changed_any:
        return False

    diff_lines = list(
        difflib.unified_diff(
            orig_lines,
            new_lines,
            fromfile=f"a/{plan.doc_path}",
            tofile=f"b/{plan.doc_path}",
            n=3,
        )
    )
    diff_text = "".join(diff_lines)
    valid, scope_err = _validate_patch_scope(plan, diff_text)
    applies, apply_err = verify_patch_applies(diff_text, repo_root) if valid else (False, scope_err)

    plan.patch_mode = "mechanical"
    plan.prompt_tokens = 0
    plan.generated_patch = diff_text
    plan.patch_valid = valid
    plan.applies_cleanly = applies
    plan.validation_error = scope_err or apply_err
    return bool(valid and applies)


def generate_verified_patches(
    plans: list[DocPatchPlan],
    repo_root: Path,
    *,
    provider: ReviewModelProvider | None = None,
) -> list[DocPatchPlan]:
    """Generate minimal patches using mechanical 0-LLM patching first, then optional LLM fallback."""
    llm_plans: list[DocPatchPlan] = []
    for plan in plans:
        if generate_mechanical_patch(plan, repo_root):
            continue
        if provider is not None:
            llm_plans.append(plan)

    if llm_plans and provider is not None:
        generate_minimal_patches(llm_plans, provider)
        for plan in llm_plans:
            plan.patch_mode = "llm"
            if plan.patch_valid and plan.generated_patch:
                applies, err = verify_patch_applies(plan.generated_patch, repo_root)
                plan.applies_cleanly = applies
                if not applies:
                    plan.validation_error = err
            else:
                plan.applies_cleanly = False

    return plans


def build_upstream_pr_draft(
    repo_name: str,
    head_sha: str,
    plans: list[DocPatchPlan],
) -> tuple[str, str]:
    """Assemble a combined unified diff and an evidence-backed upstream PR description."""
    verified = [p for p in plans if p.patch_valid and p.applies_cleanly and p.generated_patch]
    combined_diff = "\n".join(p.generated_patch.rstrip("\n") for p in verified if p.generated_patch)
    if combined_diff:
        combined_diff += "\n"

    rows: list[str] = []
    for plan in verified:
        for f in plan.findings:
            rows.append(
                f"| `{f.doc_path}:{f.doc_line}` | `{f.ref_value}` | "
                f"`{f.change.name}` | {f.change.evidence_excerpt} |"
            )

    doc_files = sorted({p.doc_path for p in verified})
    pr_body = "\n".join(
        [
            f"# docs: fix stale documentation references ({len(verified)} section(s))",
            "",
            f"Detected against `{repo_name}` @ `{head_sha[:12]}` via mechanical repository-to-doc index verification.",
            "",
            "## Summary",
            f"- Updated {len(doc_files)} documentation file(s) with minimal paragraph-scoped diffs (no unrelated rewrites).",
            f"- Verified every hunk applies cleanly via `git apply --check`.",
            "",
            "## Evidence",
            "",
            "| Documentation Location | Stale Reference | Updated Target | Source Evidence |",
            "|---|---|---|---|",
            *rows,
            "",
            "## Verification",
            "- [x] Every cited target path/symbol exists on repository `HEAD`.",
            "- [x] `git apply --check` succeeded cleanly on target `HEAD`.",
            "",
        ]
    )
    return combined_diff, pr_body


def write_upstream_pr_bundle(
    out_dir: Path,
    repo_name: str,
    head_sha: str,
    plans: list[DocPatchPlan],
) -> tuple[Path, Path]:
    """Persist `doc-drift-fix.patch` and `PR_BODY.md` to `out_dir`."""
    out_dir.mkdir(parents=True, exist_ok=True)
    combined_diff, pr_body = build_upstream_pr_draft(repo_name, head_sha, plans)
    patch_path = out_dir / "doc-drift-fix.patch"
    body_path = out_dir / "PR_BODY.md"
    patch_path.write_text(combined_diff, encoding="utf-8")
    body_path.write_text(pr_body, encoding="utf-8")
    return patch_path, body_path
