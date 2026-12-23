#!/usr/bin/env python3
"""Offline PR replay & live doc-drift audit for Issue #50.

Evaluates the Repo Master Agent + PR Contract-Delta Subagent architecture on
the last N commits/PRs of a real local git repository without making external
LLM calls, comparing:
- Naive per-PR baseline tokens (full PR diff + all project docs sent per PR)
- Persistent repo_map + doc_index + mechanical drift gating + minimal patch prompt
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.analyzer.context_builder import count_tokens
from src.analyzer.repository_context import GitSnapshot
from src.doc_drift import (
    build_minimal_patch_plans,
    build_or_update_doc_index,
    build_or_update_repo_map,
    extract_contract_delta,
    generate_verified_patches,
    match_doc_drift,
    scan_live_doc_drift,
    trace_live_drift_origin,
    write_upstream_pr_bundle,
)
from src.evaluation.reviewbench import parse_diff


def _git(repo_root: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(repo_root), *args],
        text=True,
        stderr=subprocess.DEVNULL,
    ).strip()


def _recent_commits(repo_root: Path, limit: int) -> list[tuple[str, str, str]]:
    """Return [(parent_sha, commit_sha, subject), ...] oldest-first for last N commits."""
    raw = _git(repo_root, "log", f"-n{limit}", "--format=%P\t%H\t%s")
    items: list[tuple[str, str, str]] = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        parents, sha, subject = (line.split("\t", 2) + ["", "", ""])[:3]
        parent = parents.split()[0] if parents.strip() else ""
        if parent:
            items.append((parent, sha, subject))
    items.reverse()
    return items


def _docs_tokens_at_commit(repo_root: Path, sha: str, doc_paths: list[str]) -> int:
    total = 0
    for path in doc_paths:
        try:
            content = _git(repo_root, "show", f"{sha}:{path}")
        except subprocess.CalledProcessError:
            continue
        total += count_tokens(content)
    return total


def replay_repository(
    repo_root: Path,
    limit: int = 20,
    *,
    trace_live: bool = False,
    emit_pr_bundle: Path | None = None,
) -> dict:
    commits = _recent_commits(repo_root, limit)
    # Build current HEAD repo_map and doc_index (working tree) for baseline doc inventory + live audit
    head_sha = _git(repo_root, "rev-parse", "HEAD")
    head_repo_map, rm_stats = build_or_update_repo_map(repo_root, commit_sha=head_sha)
    head_doc_index, di_stats = build_or_update_doc_index(
        repo_root, head_repo_map, commit_sha=head_sha
    )
    all_docs_tokens = _docs_tokens_at_commit(repo_root, head_sha, head_doc_index.doc_paths)

    pr_results: list[dict] = []
    baseline_total_tokens = 0
    new_arch_total_tokens = 0
    zero_llm_prs = 0
    drift_prs = 0
    total_findings = 0

    for parent_sha, commit_sha, subject in commits:
        try:
            diff_text = _git(repo_root, "diff", "-M", parent_sha, commit_sha)
        except subprocess.CalledProcessError:
            continue
        files = parse_diff(diff_text)
        snapshot = GitSnapshot(repo_root, parent_sha, commit_sha)

        # Build doc_index as of `parent_sha` using snapshot-backed doc texts for accurate historical replay
        parent_docs_refs = []
        from src.doc_drift.repo_agent import _extract_doc_references

        known_symbols = {
            sym for mod in head_repo_map.modules.values() for sym in mod.exports if len(sym) >= 4
        }
        known_cfg = {key for mod in head_repo_map.modules.values() for key in mod.config_keys}
        for doc_rel in head_doc_index.doc_paths:
            doc_text = snapshot.read(doc_rel, "base")
            if doc_text:
                parent_docs_refs.extend(
                    _extract_doc_references(doc_rel, doc_text, known_symbols, known_cfg)
                )
        from src.doc_drift.models import DocIndex

        parent_doc_index = DocIndex(
            commit_sha=parent_sha,
            doc_paths=head_doc_index.doc_paths,
            references=parent_docs_refs,
        )

        delta = extract_contract_delta(parent_sha, commit_sha, files, snapshot)
        findings = match_doc_drift(delta, parent_doc_index, head_snapshot=snapshot)
        plans = build_minimal_patch_plans(findings, repo_root, head_snapshot=snapshot)

        # Baseline naive cost: sending PR diff + all repo docs per PR
        diff_tokens = count_tokens(diff_text)
        naive_tokens = diff_tokens + all_docs_tokens
        # New arch cost: 0 LLM tokens when no drift; otherwise minimal paragraph patch prompt(s)
        patch_tokens = sum(p.prompt_tokens for p in plans)

        baseline_total_tokens += naive_tokens
        new_arch_total_tokens += patch_tokens
        if not plans:
            zero_llm_prs += 1
        else:
            drift_prs += 1
            total_findings += len(findings)

        pr_results.append(
            {
                "commit": commit_sha[:8],
                "subject": subject,
                "changed_files": len(files),
                "contract_changes": len(delta.changes),
                "drift_findings": len(findings),
                "patch_plans": len(plans),
                "naive_tokens": naive_tokens,
                "new_arch_tokens": patch_tokens,
                "samples": [
                    {
                        "doc": f"{f.doc_path}:{f.doc_line}",
                        "kind": f.kind,
                        "ref": f.ref_value,
                        "detail": f.change.detail,
                        "source": f"{f.change.source_path}:{f.change.source_line}",
                    }
                    for f in findings[:5]
                ],
            }
        )

    live_findings = scan_live_doc_drift(repo_root, head_repo_map, head_doc_index)
    traced_live: list = []
    verified_live_plans: list = []
    if trace_live or emit_pr_bundle is not None:
        # Cache git-log origin lookup per unique ref_value to avoid repeated subprocesses
        trace_cache: dict[tuple[str, str], object] = {}
        for f in live_findings:
            key = (f.kind, f.ref_value)
            if key not in trace_cache:
                traced_item = trace_live_drift_origin(
                    repo_root, f, all_paths=head_repo_map.all_paths
                )
                trace_cache[key] = traced_item.change
            traced_live.append(f.model_copy(update={"change": trace_cache[key]}))
        actionable_renames = [f for f in traced_live if f.change.change_type == "renamed"]
        if actionable_renames:
            live_plans = build_minimal_patch_plans(actionable_renames, repo_root, context_lines=4)
            generate_verified_patches(live_plans, repo_root)
            verified_live_plans = [
                p for p in live_plans if p.patch_valid and p.applies_cleanly
            ]
            if emit_pr_bundle is not None and verified_live_plans:
                write_upstream_pr_bundle(
                    emit_pr_bundle,
                    repo_root.name,
                    head_sha,
                    verified_live_plans,
                )

    n = len(pr_results) or 1
    avg_naive = round(baseline_total_tokens / n, 1)
    avg_new = round(new_arch_total_tokens / n, 1)
    reduction = (
        round((1.0 - new_arch_total_tokens / baseline_total_tokens) * 100.0, 2)
        if baseline_total_tokens > 0
        else 0.0
    )

    return {
        "repo": str(repo_root),
        "head_sha": head_sha[:12],
        "repo_map_stats": rm_stats,
        "doc_index_stats": di_stats,
        "all_docs_tokens": all_docs_tokens,
        "prs_replayed": len(pr_results),
        "zero_llm_prs": zero_llm_prs,
        "zero_llm_rate": round(zero_llm_prs / n, 4),
        "drift_prs": drift_prs,
        "total_drift_findings": total_findings,
        "avg_naive_tokens_per_pr": avg_naive,
        "avg_new_arch_tokens_per_pr": avg_new,
        "token_reduction_pct": reduction,
        "live_head_drift_count": len(live_findings),
        "live_head_traced_renames": sum(
            1 for f in traced_live if f.change.change_type == "renamed"
        ),
        "live_head_verified_patches": len(verified_live_plans),
        "live_head_verified_patch_samples": [
            {
                "doc_path": p.doc_path,
                "lines": f"{p.start_line}-{p.end_line}",
                "patch_mode": p.patch_mode,
                "applies_cleanly": p.applies_cleanly,
                "evidence": p.source_evidence,
            }
            for p in verified_live_plans[:10]
        ],
        "live_head_drift_samples": [
            {
                "doc": f"{f.doc_path}:{f.doc_line}",
                "section": f.section_heading,
                "missing_path": f.ref_value,
                "line_text": f.doc_excerpt,
            }
            for f in live_findings[:15]
        ],
        "per_pr": pr_results,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path, help="Path to a local git repository")
    parser.add_argument("--limit", type=int, default=20, help="Number of recent commits to replay")
    parser.add_argument("--json-out", type=Path, default=None, help="Optional JSON output file")
    parser.add_argument(
        "--trace-live",
        action="store_true",
        help="Trace live HEAD missing-path drifts to their git rename/delete commits and verify patches",
    )
    parser.add_argument(
        "--emit-pr-bundle",
        type=Path,
        default=None,
        help="Write verified upstream doc-drift-fix.patch and PR_BODY.md to this directory",
    )
    args = parser.parse_args(argv)

    result = replay_repository(
        args.repo.resolve(),
        limit=args.limit,
        trace_live=args.trace_live,
        emit_pr_bundle=args.emit_pr_bundle,
    )
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(
            json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
