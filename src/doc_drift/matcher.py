"""Mechanical doc-drift verification and minimal paragraph-level patch planning."""
from __future__ import annotations

import json
import re
from collections import defaultdict
from pathlib import Path

from src.analyzer.context_builder import count_tokens
from src.doc_drift.models import (
    ContractChange,
    ContractDelta,
    DocIndex,
    DocPatchPlan,
    DriftFinding,
    RepoMap,
)
from src.reviewer.provider import ReviewModelProvider

_MINIMAL_PATCH_SYSTEM = """You are a precision documentation-drift editor.
Update ONLY the exact lines inside the provided documentation excerpt that are contradicted
by the verified source-code contract changes.
NEVER rewrite unrelated paragraphs or entire files.
Return valid JSON only:
{"unified_diff": "--- a/<doc>\\n+++ b/<doc>\\n@@ ... @@\\n...", "citations": ["source_path:line"]}"""

_HUNK_LINE_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)
_MD_HEADING_LINE_RE = re.compile(r"^\s*#{1,6}\s+")
_TEMPLATE_PATH_RE = re.compile(
    r"(?:v?X\.|/[A-Z]/|[A-Z]\.[A-Z]|\.local\.|<|>|\{|\}|path/to|your-|example)",
)


def _contains_standalone(line: str, needle: str) -> bool:
    if not needle:
        return False
    pattern = re.compile(rf"(?<![A-Za-z0-9_./-]){re.escape(needle)}(?![A-Za-z0-9_./-])")
    return bool(pattern.search(line))


def _line_still_has_ref(
    text: str | None,
    line_no: int,
    value: str,
    *,
    renamed_to: str | None = None,
) -> bool:
    if text is None:
        return True
    lines = text.splitlines()
    if not (1 <= line_no <= len(lines)):
        return False
    head_line = lines[line_no - 1]
    if renamed_to and _contains_standalone(head_line, renamed_to):
        # Line already mentions the new name (either updated directly or a migration note
        # such as "renamed from `old`").
        return False
    return _contains_standalone(head_line, value)


def match_doc_drift(
    delta: ContractDelta,
    doc_index: DocIndex,
    *,
    head_snapshot=None,
    include_modified: bool = False,
) -> list[DriftFinding]:
    """Mechanically cross-check ContractDelta against doc_index to lock affected doc lines.

    By default only emits high-precision mechanical hits (`removed` / `renamed`).
    Set `include_modified=True` to also emit `needs_review` hits for changed signatures.
    """
    findings: list[DriftFinding] = []
    seen: set[tuple[str, int, str, str]] = set()

    for change in delta.changes:
        if change.change_type == "added":
            continue
        if change.change_type == "modified" and not include_modified:
            continue

        lookup_key = change.old_name or change.name
        if not lookup_key:
            continue
        matched_refs = doc_index.lookup(change.kind, lookup_key)
        for ref in matched_refs:
            # Verify whether the PR already updated this doc line on HEAD.
            already_updated = False
            if head_snapshot is not None:
                head_doc = head_snapshot.read(ref.doc_path, "head")
                renamed_to = change.name if change.change_type == "renamed" else None
                if head_doc is not None and not _line_still_has_ref(
                    head_doc, ref.line, lookup_key, renamed_to=renamed_to
                ):
                    already_updated = True
            if already_updated:
                continue

            dedup_key = (ref.doc_path, ref.line, change.kind, lookup_key)
            if dedup_key in seen:
                continue
            seen.add(dedup_key)

            findings.append(
                DriftFinding(
                    doc_path=ref.doc_path,
                    doc_line=ref.line,
                    section_heading=ref.section_heading,
                    doc_excerpt=ref.line_text,
                    kind=change.kind,
                    ref_value=lookup_key,
                    change=change,
                    confidence="mechanical" if change.change_type in ("removed", "renamed") else "needs_review",
                    already_updated_in_pr=False,
                )
            )

    return sorted(findings, key=lambda f: (f.doc_path, f.doc_line, f.ref_value))


def scan_live_doc_drift(repo_root: Path, repo_map: RepoMap, doc_index: DocIndex) -> list[DriftFinding]:
    """Audit current HEAD docs against repo_map for live broken file paths and missing exports."""
    existing_paths = set(repo_map.all_paths)
    existing_dirs = {
        "/".join(Path(p).parts[:i])
        for p in existing_paths
        for i in range(1, len(Path(p).parts))
    }
    findings: list[DriftFinding] = []
    seen: set[tuple[str, int, str]] = set()

    for ref in doc_index.references:
        if ref.kind == "file_path":
            # Only flag explicit repo-rooted paths that do not exist as file or directory on HEAD
            target = ref.value
            if target in existing_paths or target in existing_dirs:
                continue
            if (repo_root / target).exists():
                continue
            # Also resolve short relative references like `analyzer/review_plan.py` -> `src/...`
            if any(p.endswith("/" + target) for p in existing_paths):
                continue
            # Filter out obvious template placeholders, git branch patterns, and gitignored local files
            if _TEMPLATE_PATH_RE.search(target):
                continue
            key = (ref.doc_path, ref.line, target)
            if key in seen:
                continue
            seen.add(key)
            findings.append(
                DriftFinding(
                    doc_path=ref.doc_path,
                    doc_line=ref.line,
                    section_heading=ref.section_heading,
                    doc_excerpt=ref.line_text,
                    kind="file_path",
                    ref_value=target,
                    change=ContractChange(
                        kind="file_path",
                        change_type="removed",
                        name=target,
                        old_name=target,
                        source_path=target,
                        source_line=1,
                        evidence_excerpt=f"path `{target}` does not exist at HEAD {repo_map.commit_sha[:12]}",
                        detail=f"referenced path `{target}` is missing in repository HEAD",
                    ),
                    confidence="mechanical",
                )
            )

    return sorted(findings, key=lambda f: (f.doc_path, f.doc_line, f.ref_value))


def build_minimal_patch_plans(
    findings: list[DriftFinding],
    repo_root: Path,
    *,
    head_snapshot=None,
    context_lines: int = 6,
) -> list[DocPatchPlan]:
    """Group active drift findings into minimal paragraph-level patch prompts.

    Returns an empty list when `findings` is empty (enabling 0-LLM-call exit).
    """
    if not findings:
        return []

    grouped: dict[tuple[str, str], list[DriftFinding]] = defaultdict(list)
    for finding in findings:
        if finding.already_updated_in_pr:
            continue
        grouped[(finding.doc_path, finding.section_heading)].append(finding)

    plans: list[DocPatchPlan] = []
    for (doc_path, section_heading), group in sorted(grouped.items()):
        text = head_snapshot.read(doc_path, "head") if head_snapshot is not None else None
        if text is None:
            full_path = repo_root / doc_path
            text = full_path.read_text(encoding="utf-8", errors="replace") if full_path.is_file() else ""
        lines = text.splitlines()
        min_line = min(f.doc_line for f in group)
        max_line = max(f.doc_line for f in group)
        start_line = max(1, min_line - context_lines)
        end_line = min(len(lines), max_line + context_lines) if lines else max_line
        # Clamp window to stay inside the current Markdown section (never bleed into next heading).
        if lines:
            for ln in range(min_line - 1, start_line - 1, -1):
                if _MD_HEADING_LINE_RE.match(lines[ln - 1]):
                    start_line = ln
                    break
            for ln in range(max_line + 1, end_line + 1):
                if _MD_HEADING_LINE_RE.match(lines[ln - 1]):
                    end_line = ln - 1
                    break

        numbered_doc = "\n".join(
            f"{ln}: {lines[ln - 1]}" for ln in range(start_line, end_line + 1)
        )
        evidence_lines = [
            f"- [{f.change.kind}:{f.change.change_type}] {f.change.detail} "
            f"(source: {f.change.source_path}:{f.change.source_line} | `{f.change.evidence_excerpt}`)"
            for f in group
        ]
        prompt = (
            f"## Affected documentation excerpt: {doc_path} (section: {section_heading}, "
            f"lines {start_line}-{end_line})\n"
            f"```markdown\n{numbered_doc}\n```\n\n"
            f"## Verified source contract changes\n"
            + "\n".join(evidence_lines)
            + "\n\nGenerate the minimal unified diff updating ONLY the affected lines above."
        )
        plans.append(
            DocPatchPlan(
                doc_path=doc_path,
                start_line=start_line,
                end_line=end_line,
                section_heading=section_heading,
                findings=group,
                source_evidence=evidence_lines,
                patch_prompt=prompt,
                prompt_tokens=count_tokens(_MINIMAL_PATCH_SYSTEM + "\n" + prompt),
            )
        )

    return plans


def _validate_patch_scope(plan: DocPatchPlan, unified_diff: str) -> tuple[bool, str | None]:
    if not unified_diff.strip():
        return False, "empty_patch"
    lines = unified_diff.splitlines()
    found_hunk = False
    changed_any = False
    cur_old_line = 0
    in_hunk = False

    for line in lines:
        m = _HUNK_LINE_RE.match(line)
        if m:
            found_hunk = True
            in_hunk = True
            cur_old_line = int(m.group(1))
            continue
        if not in_hunk:
            continue
        if line.startswith(("--- ", "+++ ")):
            in_hunk = False
            continue
        if line.startswith("-"):
            changed_any = True
            if not (plan.start_line <= cur_old_line <= plan.end_line):
                return False, f"patch_outside_allowed_window:line_{cur_old_line}"
            cur_old_line += 1
        elif line.startswith("+"):
            changed_any = True
            # Insertion adjacent to allowed window (allowing insertion right after end_line)
            if not (plan.start_line <= cur_old_line <= plan.end_line + 1):
                return False, f"patch_outside_allowed_window:insert_at_{cur_old_line}"
        elif line.startswith(" "):
            cur_old_line += 1

    if not found_hunk:
        return False, "missing_hunk_header"
    if not changed_any:
        return False, "no_changed_lines_in_patch"
    return True, None


def generate_minimal_patches(
    plans: list[DocPatchPlan],
    provider: ReviewModelProvider,
) -> list[DocPatchPlan]:
    """Generate and scope-validate minimal doc patches; 0 provider calls if plans is empty."""
    for plan in plans:
        raw = provider.complete_json(_MINIMAL_PATCH_SYSTEM, plan.patch_prompt)
        parsed = json.loads(raw)
        diff_text = str(parsed.get("unified_diff") or "") if isinstance(parsed, dict) else ""
        valid, err = _validate_patch_scope(plan, diff_text)
        plan.generated_patch = diff_text
        plan.patch_valid = valid
        plan.validation_error = err
    return plans
