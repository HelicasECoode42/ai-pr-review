"""PR subagent: extract structured Contract Delta from bounded PR diffs."""
from __future__ import annotations

import json
import re
from difflib import SequenceMatcher

from src.analyzer.context_builder import count_tokens, truncate_to_token_budget
from src.doc_drift.models import ContractChange, ContractDelta
from src.doc_drift.repo_agent import extract_module_summary
from src.models import ChangedFile, FileStatus
from src.reviewer.provider import ReviewModelProvider

_PR_DELTA_SYSTEM = """You are a focused PR contract-delta subagent.
Given a compact diff slice of changed public modules, identify ONLY externally visible
contract changes (public API / CLI flags / config keys / directory paths / default behavior).
Return valid JSON only:
{"changes": [{"kind": "file_path|cli_flag|config_key|symbol|api_route",
  "change_type": "removed|renamed|modified|added", "name": "...", "old_name": null,
  "source_path": "...", "source_line": 1, "evidence_excerpt": "...", "detail": "..."}]}
If there are no external contract changes beyond the diff, return {"changes": []}."""


def _find_line_number(text: str | None, needle: str) -> tuple[int, str]:
    if not text or not needle:
        return 1, ""
    for line_no, line in enumerate(text.splitlines(), 1):
        if needle in line:
            return line_no, line.strip()[:160]
    return 1, ""


def _pair_renames(removed: list[str], added: list[str]) -> tuple[list[tuple[str, str]], list[str], list[str]]:
    """Heuristically pair renamed identifiers (e.g. list_custom_rules -> list_session_custom_rules)."""
    renames: list[tuple[str, str]] = []
    remaining_added = list(added)
    still_removed: list[str] = []

    for old in removed:
        best_match: str | None = None
        best_ratio = 0.0
        for new in remaining_added:
            ratio = SequenceMatcher(None, old.lower(), new.lower()).ratio()
            # Boost when all underscore tokens of old appear in new or vice versa
            old_parts = set(re.split(r"[_-]", old.lower())) - {""}
            new_parts = set(re.split(r"[_-]", new.lower())) - {""}
            if old_parts and new_parts and (old_parts <= new_parts or new_parts <= old_parts):
                ratio = max(ratio, 0.72)
            if ratio > best_ratio:
                best_ratio = ratio
                best_match = new
        if best_match is not None and best_ratio >= 0.65:
            renames.append((old, best_match))
            remaining_added.remove(best_match)
        else:
            still_removed.append(old)
    return renames, still_removed, remaining_added


def _diff_contract_sets(
    kind: str,
    base_items: list[str],
    head_items: list[str],
    source_path: str,
    base_text: str | None,
    head_text: str | None,
) -> list[ContractChange]:
    base_set = set(base_items)
    head_set = set(head_items)
    removed = sorted(base_set - head_set)
    added = sorted(head_set - base_set)
    renames, still_removed, _still_added = _pair_renames(removed, added)

    changes: list[ContractChange] = []
    for old_name, new_name in renames:
        line_no, excerpt = _find_line_number(head_text, new_name)
        changes.append(
            ContractChange(
                kind=kind,  # type: ignore[arg-type]
                change_type="renamed",
                name=new_name,
                old_name=old_name,
                source_path=source_path,
                source_line=line_no,
                evidence_excerpt=excerpt,
                detail=f"{kind} renamed: `{old_name}` -> `{new_name}`",
            )
        )
    for name in still_removed:
        line_no, excerpt = _find_line_number(base_text, name)
        changes.append(
            ContractChange(
                kind=kind,  # type: ignore[arg-type]
                change_type="removed",
                name=name,
                old_name=name,
                source_path=source_path,
                source_line=line_no,
                evidence_excerpt=excerpt,
                detail=f"{kind} removed: `{name}`",
            )
        )
    return changes


def extract_contract_delta(
    base_sha: str,
    head_sha: str,
    files: list[ChangedFile],
    snapshot,
    *,
    provider: ReviewModelProvider | None = None,
    max_unit_tokens: int = 1800,
) -> ContractDelta:
    """Extract structured Contract Delta from a PR's changed files.

    Runs 100% deterministically first (0 LLM tokens). If `provider` is given,
    optionally enriches with bounded local-slice LLM analysis for semantic
    default-behavior changes.
    """
    changes: list[ContractChange] = []
    # Track all exports/flags/keys present on HEAD across the PR so moving a symbol
    # between modules during a refactor is not misreported as a removal.
    pr_head_exports: set[str] = set()
    pr_head_flags: set[str] = set()
    pr_head_config: set[str] = set()
    pr_head_routes: set[str] = set()
    per_file_summaries: list[tuple[ChangedFile, str | None, str | None, object, object]] = []

    for changed in files:
        base_path = changed.previous_filename or changed.filename
        base_text = snapshot.read(base_path, "base") if snapshot is not None else None
        head_text = snapshot.read(changed.filename, "head") if snapshot is not None else None
        base_mod = extract_module_summary(base_path, base_text) if base_text else None
        head_mod = extract_module_summary(changed.filename, head_text) if head_text else None
        per_file_summaries.append((changed, base_text, head_text, base_mod, head_mod))
        if head_mod is not None:
            pr_head_exports.update(head_mod.exports)
            pr_head_flags.update(head_mod.cli_flags)
            pr_head_config.update(head_mod.config_keys)
            pr_head_routes.update(head_mod.api_routes)

    for changed, base_text, head_text, base_mod, head_mod in per_file_summaries:
        status = (
            changed.status.value if isinstance(changed.status, FileStatus) else str(changed.status)
        )
        # 1) File path removals and renames
        if status == "removed":
            changes.append(
                ContractChange(
                    kind="file_path",
                    change_type="removed",
                    name=changed.filename,
                    old_name=changed.filename,
                    source_path=changed.filename,
                    source_line=1,
                    evidence_excerpt=f"deleted file: {changed.filename}",
                    detail=f"file removed: `{changed.filename}`",
                )
            )
        elif status == "renamed" and changed.previous_filename and changed.previous_filename != changed.filename:
            changes.append(
                ContractChange(
                    kind="file_path",
                    change_type="renamed",
                    name=changed.filename,
                    old_name=changed.previous_filename,
                    source_path=changed.filename,
                    source_line=1,
                    evidence_excerpt=f"renamed: {changed.previous_filename} -> {changed.filename}",
                    detail=f"file renamed: `{changed.previous_filename}` -> `{changed.filename}`",
                )
            )

        if base_mod is None and head_mod is None:
            continue

        changes.extend(
            c for c in _diff_contract_sets(
                "symbol",
                base_mod.exports if base_mod else [],
                head_mod.exports if head_mod else [],
                changed.filename,
                base_text,
                head_text,
            )
            if not (c.change_type == "removed" and c.name in pr_head_exports)
        )
        changes.extend(
            c for c in _diff_contract_sets(
                "cli_flag",
                base_mod.cli_flags if base_mod else [],
                head_mod.cli_flags if head_mod else [],
                changed.filename,
                base_text,
                head_text,
            )
            if not (c.change_type == "removed" and c.name in pr_head_flags)
        )
        changes.extend(
            c for c in _diff_contract_sets(
                "config_key",
                base_mod.config_keys if base_mod else [],
                head_mod.config_keys if head_mod else [],
                changed.filename,
                base_text,
                head_text,
            )
            if not (c.change_type == "removed" and c.name in pr_head_config)
        )
        changes.extend(
            c for c in _diff_contract_sets(
                "api_route",
                base_mod.api_routes if base_mod else [],
                head_mod.api_routes if head_mod else [],
                changed.filename,
                base_text,
                head_text,
            )
            if not (c.change_type == "removed" and c.name in pr_head_routes)
        )

        # Signature/default-value changes on surviving Python exports
        if base_mod and head_mod:
            for sym in sorted(set(base_mod.export_signatures) & set(head_mod.export_signatures)):
                old_sig = base_mod.export_signatures[sym]
                new_sig = head_mod.export_signatures[sym]
                if old_sig != new_sig:
                    line_no, excerpt = _find_line_number(head_text, f"def {sym}")
                    changes.append(
                        ContractChange(
                            kind="symbol",
                            change_type="modified",
                            name=sym,
                            old_name=sym,
                            source_path=changed.filename,
                            source_line=line_no,
                            evidence_excerpt=excerpt,
                            detail=f"signature changed: `{sym}{old_sig}` -> `{sym}{new_sig}`",
                        )
                    )

    prompt_tokens = 0
    llm_enriched = False
    if provider is not None:
        public_patches = [
            f"### {f.filename}\n{f.patch}"
            for f in files
            if f.patch and not f.filename.lower().endswith(".md")
        ]
        if public_patches:
            slice_text, _, _ = truncate_to_token_budget("\n\n".join(public_patches), max_unit_tokens)
            user_prompt = f"Extract external contract changes from this bounded PR slice:\n\n{slice_text}"
            prompt_tokens = count_tokens(_PR_DELTA_SYSTEM + "\n" + user_prompt)
            raw = provider.complete_json(_PR_DELTA_SYSTEM, user_prompt)
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and isinstance(parsed.get("changes"), list):
                existing_keys = {(c.kind, c.change_type, c.old_name or c.name) for c in changes}
                for item in parsed["changes"]:
                    if not isinstance(item, dict):
                        continue
                    try:
                        c = ContractChange.model_validate(item)
                    except Exception:
                        continue
                    key = (c.kind, c.change_type, c.old_name or c.name)
                    if key not in existing_keys:
                        changes.append(c)
                        existing_keys.add(key)
                llm_enriched = True

    return ContractDelta(
        base_sha=base_sha,
        head_sha=head_sha,
        unit_count=max(1, len([f for f in files if f.patch])) if files else 0,
        changes=changes,
        llm_enriched=llm_enriched,
        prompt_tokens=prompt_tokens,
    )
