"""Repository-level persistent knowledge & PR doc-drift detection (#50).

Architecture:
- Repo master agent (`repo_agent.py`): incrementally maintains compact
  `.ai-review/repo_map.json` and `.ai-review/doc_index.json` by commit SHA.
- PR subagent (`pr_subagent.py`): extracts structured `ContractDelta` from
  bounded PR changes (deterministic first, optional bounded LLM enrichment).
- Mechanical matcher & minimal patch planner (`matcher.py`): locks affected
  documentation line numbers deterministically, exits with 0 LLM calls when
  no drift exists, and scopes patch prompts to only the impacted paragraph.
"""
from __future__ import annotations

from src.doc_drift.matcher import (
    build_minimal_patch_plans,
    generate_minimal_patches,
    match_doc_drift,
    scan_live_doc_drift,
)
from src.doc_drift.models import (
    ContractChange,
    ContractDelta,
    DocIndex,
    DocPatchPlan,
    DocReference,
    DriftFinding,
    RepoMap,
    RepoModuleSummary,
)
from src.doc_drift.patcher import (
    build_upstream_pr_draft,
    generate_mechanical_patch,
    generate_verified_patches,
    trace_live_drift_origin,
    verify_patch_applies,
    write_upstream_pr_bundle,
)
from src.doc_drift.pr_subagent import extract_contract_delta
from src.doc_drift.repo_agent import (
    build_or_update_doc_index,
    build_or_update_repo_map,
    load_state,
    render_compact_repo_map,
    save_state,
)

__all__ = [
    "ContractChange",
    "ContractDelta",
    "DocIndex",
    "DocPatchPlan",
    "DocReference",
    "DriftFinding",
    "RepoMap",
    "RepoModuleSummary",
    "build_minimal_patch_plans",
    "build_or_update_doc_index",
    "build_or_update_repo_map",
    "build_upstream_pr_draft",
    "extract_contract_delta",
    "generate_mechanical_patch",
    "generate_minimal_patches",
    "generate_verified_patches",
    "load_state",
    "match_doc_drift",
    "render_compact_repo_map",
    "save_state",
    "scan_live_doc_drift",
    "trace_live_drift_origin",
    "verify_patch_applies",
    "write_upstream_pr_bundle",
]
