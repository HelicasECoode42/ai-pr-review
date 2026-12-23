"""Structured models for persistent repo maps, doc indexes, and contract deltas."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

RefKind = Literal["file_path", "cli_flag", "config_key", "symbol", "api_route"]
ChangeType = Literal["removed", "renamed", "modified", "added"]
DriftConfidence = Literal["mechanical", "needs_review"]


class RepoModuleSummary(BaseModel):
    path: str
    language: str
    exports: list[str] = Field(default_factory=list)
    export_signatures: dict[str, str] = Field(default_factory=dict)
    cli_flags: list[str] = Field(default_factory=list)
    config_keys: list[str] = Field(default_factory=list)
    api_routes: list[str] = Field(default_factory=list)


class RepoMap(BaseModel):
    schema_version: str = "repo-map-v1"
    commit_sha: str = ""
    base_commit_sha: str = ""
    file_hashes: dict[str, str] = Field(default_factory=dict)
    all_paths: list[str] = Field(default_factory=list)
    modules: dict[str, RepoModuleSummary] = Field(default_factory=dict)
    estimated_tokens: int = 0


class DocReference(BaseModel):
    doc_path: str
    line: int
    section_heading: str = ""
    kind: RefKind
    value: str
    line_text: str = ""


class DocIndex(BaseModel):
    schema_version: str = "doc-index-v1"
    commit_sha: str = ""
    file_hashes: dict[str, str] = Field(default_factory=dict)
    doc_paths: list[str] = Field(default_factory=list)
    references: list[DocReference] = Field(default_factory=list)

    def lookup(self, kind: RefKind, value: str) -> list[DocReference]:
        target = value.strip()
        return [ref for ref in self.references if ref.kind == kind and ref.value == target]


class ContractChange(BaseModel):
    kind: RefKind
    change_type: ChangeType
    name: str
    old_name: str | None = None
    source_path: str
    source_line: int = 1
    evidence_excerpt: str = ""
    detail: str = ""


class ContractDelta(BaseModel):
    base_sha: str = ""
    head_sha: str = ""
    unit_count: int = 0
    changes: list[ContractChange] = Field(default_factory=list)
    llm_enriched: bool = False
    prompt_tokens: int = 0


class DriftFinding(BaseModel):
    doc_path: str
    doc_line: int
    section_heading: str = ""
    doc_excerpt: str = ""
    kind: RefKind
    ref_value: str
    change: ContractChange
    confidence: DriftConfidence = "mechanical"
    already_updated_in_pr: bool = False


class DocPatchPlan(BaseModel):
    doc_path: str
    start_line: int
    end_line: int
    section_heading: str = ""
    findings: list[DriftFinding] = Field(default_factory=list)
    source_evidence: list[str] = Field(default_factory=list)
    patch_prompt: str = ""
    prompt_tokens: int = 0
    patch_mode: Literal["uninitialized", "mechanical", "llm"] = "uninitialized"
    generated_patch: str | None = None
    patch_valid: bool | None = None
    applies_cleanly: bool | None = None
    validation_error: str | None = None
