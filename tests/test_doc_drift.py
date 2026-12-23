"""Unit tests for Issue #50: persistent repo_map/doc_index + mechanical doc-drift engine."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from src.analyzer.context_builder import count_tokens
from src.analyzer.repository_context import GitSnapshot
from src.doc_drift import (
    build_minimal_patch_plans,
    build_or_update_doc_index,
    build_or_update_repo_map,
    extract_contract_delta,
    generate_mechanical_patch,
    generate_minimal_patches,
    generate_verified_patches,
    load_state,
    match_doc_drift,
    render_compact_repo_map,
    save_state,
    scan_live_doc_drift,
    trace_live_drift_origin,
    verify_patch_applies,
    write_upstream_pr_bundle,
)
from src.evaluation.reviewbench import parse_diff


def _git(root: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(root), *args],
        text=True,
        stderr=subprocess.PIPE,
    ).strip()


def _init_sample_repo(root: Path) -> tuple[str, str]:
    _git(root, "init")
    _git(root, "config", "user.email", "test@example.invalid")
    _git(root, "config", "user.name", "Test")

    (root / "src").mkdir()
    (root / "src" / "cli.py").write_text(
        'import os\n\n'
        'def run_scan(flag="--strict-mode", limit=10):\n'
        '    key = os.getenv("AI_REVIEW_API_KEY")\n'
        '    return flag, limit, key\n',
        encoding="utf-8",
    )
    (root / "src" / "legacy.py").write_text(
        "def old_helper():\n    return 1\n",
        encoding="utf-8",
    )
    (root / "README.md").write_text(
        "# Demo Repo\n\n"
        "## Usage\n"
        "Run `run_scan` with `--strict-mode` and set `AI_REVIEW_API_KEY`.\n"
        "See `src/legacy.py` for helper implementation.\n\n"
        "## Unrelated Section\n"
        + ("Filler paragraph explaining design goals.\n" * 40),
        encoding="utf-8",
    )
    _git(root, "add", ".")
    _git(root, "commit", "-m", "base")
    base = _git(root, "rev-parse", "HEAD")

    # PR changes: rename run_scan -> run_project_scan, remove --strict-mode -> --strict-check,
    # delete src/legacy.py, WITHOUT updating README.md
    (root / "src" / "cli.py").write_text(
        'import os\n\n'
        'def run_project_scan(flag="--strict-check", limit=20):\n'
        '    key = os.getenv("AI_REVIEW_API_KEY")\n'
        '    return flag, limit, key\n',
        encoding="utf-8",
    )
    (root / "src" / "legacy.py").unlink()
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "rename cli entry and drop legacy helper")
    head = _git(root, "rev-parse", "HEAD")
    return base, head


def test_repo_map_and_doc_index_incremental_update_and_persistence(tmp_path):
    base, head = _init_sample_repo(tmp_path)

    # Full build at base
    _git(tmp_path, "checkout", "-q", base)
    rm_base, rm_stats_full = build_or_update_repo_map(tmp_path, commit_sha=base)
    di_base, di_stats_full = build_or_update_doc_index(tmp_path, rm_base, commit_sha=base)
    assert rm_stats_full["mode"] == "full"
    assert di_stats_full["mode"] == "full"
    assert count_tokens(render_compact_repo_map(rm_base, max_tokens=1800)) <= 1800
    assert "run_scan" in rm_base.modules["src/cli.py"].exports
    assert "--strict-mode" in rm_base.modules["src/cli.py"].cli_flags
    assert "AI_REVIEW_API_KEY" in rm_base.modules["src/cli.py"].config_keys

    # Persist to .ai-review/ and reload
    rm_path, di_path = save_state(tmp_path, rm_base, di_base)
    assert rm_path.name == "repo_map.json"
    assert di_path.name == "doc_index.json"
    loaded_rm, loaded_di = load_state(tmp_path)
    assert loaded_rm is not None and loaded_di is not None
    assert loaded_rm.commit_sha == base

    # Incremental update at head: src/cli.py reparsed, src/legacy.py removed, README reused
    _git(tmp_path, "checkout", "-q", head)
    rm_head, rm_stats_inc = build_or_update_repo_map(
        tmp_path, commit_sha=head, existing=loaded_rm
    )
    di_head, di_stats_inc = build_or_update_doc_index(
        tmp_path, rm_head, commit_sha=head, existing=loaded_di
    )
    assert rm_stats_inc["mode"] == "incremental"
    assert rm_stats_inc["files_reparsed"] == 1
    assert rm_stats_inc["files_removed"] == 1
    assert "src/legacy.py" not in rm_head.modules
    assert "run_project_scan" in rm_head.modules["src/cli.py"].exports
    assert di_stats_inc["docs_reused"] == 1
    assert di_stats_inc["docs_reparsed"] == 0


def test_mechanical_doc_drift_locks_lines_and_generates_minimal_patch(tmp_path):
    base, head = _init_sample_repo(tmp_path)

    # Index docs at base
    _git(tmp_path, "checkout", "-q", base)
    rm_base, _ = build_or_update_repo_map(tmp_path, commit_sha=base)
    di_base, _ = build_or_update_doc_index(tmp_path, rm_base, commit_sha=base)
    _git(tmp_path, "checkout", "-q", head)

    diff_text = _git(tmp_path, "diff", "-M", base, head)
    files = parse_diff(diff_text)
    snapshot = GitSnapshot(tmp_path, base, head)

    delta = extract_contract_delta(base, head, files, snapshot)
    assert delta.prompt_tokens == 0  # deterministic extraction uses 0 LLM tokens

    findings = match_doc_drift(delta, di_base, head_snapshot=snapshot)
    refs_found = {(f.kind, f.ref_value, f.doc_path, f.doc_line) for f in findings}
    assert ("symbol", "run_scan", "README.md", 4) in refs_found
    assert ("cli_flag", "--strict-mode", "README.md", 4) in refs_found
    assert ("file_path", "src/legacy.py", "README.md", 5) in refs_found

    plans = build_minimal_patch_plans(findings, tmp_path, head_snapshot=snapshot, context_lines=2)
    assert len(plans) == 1
    plan = plans[0]
    assert plan.doc_path == "README.md"
    # Patch prompt contains only the impacted paragraph, NOT the 40-line unrelated section.
    assert plan.end_line <= 10
    assert "Unrelated Section" not in plan.patch_prompt

    class FakePatchProvider:
        def __init__(self):
            self.calls = 0

        def complete_json(self, system: str, prompt: str) -> str:
            self.calls += 1
            return json.dumps({
                "unified_diff": (
                    "--- a/README.md\n+++ b/README.md\n"
                    "@@ -4,2 +4,1 @@\n"
                    "-Run `run_scan` with `--strict-mode` and set `AI_REVIEW_API_KEY`.\n"
                    "-See `src/legacy.py` for helper implementation.\n"
                    "+Run `run_project_scan` with `--strict-check` and set `AI_REVIEW_API_KEY`.\n"
                ),
                "citations": ["src/cli.py:3"],
            })

    provider = FakePatchProvider()
    generate_minimal_patches(plans, provider)
    assert provider.calls == 1
    assert plan.patch_valid is True


def test_zero_drift_exits_with_zero_llm_calls(tmp_path):
    base, head = _init_sample_repo(tmp_path)
    _git(tmp_path, "checkout", "-q", head)
    rm_head, _ = build_or_update_repo_map(tmp_path, commit_sha=head)
    di_head, _ = build_or_update_doc_index(tmp_path, rm_head, commit_sha=head)

    # Make an internal refactor commit that does not break any documented contract
    (tmp_path / "src" / "cli.py").write_text(
        'import os\n\n'
        'def _internal_helper():\n    return True\n\n'
        'def run_project_scan(flag="--strict-check", limit=20):\n'
        '    key = os.getenv("AI_REVIEW_API_KEY")\n'
        '    return flag, limit, key, _internal_helper()\n',
        encoding="utf-8",
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "internal helper only")
    new_head = _git(tmp_path, "rev-parse", "HEAD")

    files = parse_diff(_git(tmp_path, "diff", "-M", head, new_head))
    snapshot = GitSnapshot(tmp_path, head, new_head)
    delta = extract_contract_delta(head, new_head, files, snapshot)
    findings = match_doc_drift(delta, di_head, head_snapshot=snapshot)
    plans = build_minimal_patch_plans(findings, tmp_path, head_snapshot=snapshot)

    class FailIfCalledProvider:
        def complete_json(self, system: str, prompt: str) -> str:
            raise AssertionError("No LLM call should occur when there is no doc drift")

    assert findings == []
    assert plans == []
    generate_minimal_patches(plans, FailIfCalledProvider())


def test_live_doc_drift_scan_detects_missing_file_reference(tmp_path):
    _base, head = _init_sample_repo(tmp_path)
    _git(tmp_path, "checkout", "-q", head)
    rm_head, _ = build_or_update_repo_map(tmp_path, commit_sha=head)
    di_head, _ = build_or_update_doc_index(tmp_path, rm_head, commit_sha=head)

    live = scan_live_doc_drift(tmp_path, rm_head, di_head)
    assert any(f.doc_path == "README.md" and f.ref_value == "src/legacy.py" for f in live)


def test_updated_rename_migration_note_and_reexports_produce_zero_false_positives(tmp_path):
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "test@example.invalid")
    _git(tmp_path, "config", "user.name", "Test")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "mod.py").write_text(
        "def list_custom_rules():\n    return []\n\ndef keep_exported():\n    return 1\n",
        encoding="utf-8",
    )
    (tmp_path / "README.md").write_text(
        "# Docs\nUse `list_custom_rules` and `keep_exported`.\n"
        "Manifest at `.claude-plugin/plugin.json`.\n",
        encoding="utf-8",
    )
    (tmp_path / ".claude-plugin").mkdir()
    (tmp_path / ".claude-plugin" / "plugin.json").write_text("{}\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "base")
    base = _git(tmp_path, "rev-parse", "HEAD")

    rm_base, _ = build_or_update_repo_map(tmp_path, commit_sha=base)
    di_base, _ = build_or_update_doc_index(tmp_path, rm_base, commit_sha=base)

    # Split keep_exported into submodule + re-export, rename list_custom_rules, move plugin.json,
    # and update README with both new path and migration note ("renamed from ...").
    (tmp_path / "src" / "sub.py").write_text("def keep_exported():\n    return 1\n", encoding="utf-8")
    (tmp_path / "src" / "mod.py").write_text(
        "from src.sub import keep_exported\n\ndef list_session_custom_rules():\n    return []\n",
        encoding="utf-8",
    )
    (tmp_path / "plugin" / ".claude-plugin").mkdir(parents=True)
    (tmp_path / "plugin" / ".claude-plugin" / "plugin.json").write_text("{}\n", encoding="utf-8")
    (tmp_path / ".claude-plugin" / "plugin.json").unlink()
    (tmp_path / "README.md").write_text(
        "# Docs\nUse `list_session_custom_rules` (renamed from `list_custom_rules`) and `keep_exported`.\n"
        "Manifest at `plugin/.claude-plugin/plugin.json`.\n",
        encoding="utf-8",
    )
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-m", "rename with updated docs and re-export")
    head = _git(tmp_path, "rev-parse", "HEAD")

    files = parse_diff(_git(tmp_path, "diff", "-M", base, head))
    snapshot = GitSnapshot(tmp_path, base, head)
    delta = extract_contract_delta(base, head, files, snapshot)
    # Re-exported symbol must not appear as removed.
    assert not any(c.name == "keep_exported" and c.change_type == "removed" for c in delta.changes)
    # Updated README lines (both substring-nested path and migration note) must not trigger drift.
    findings = match_doc_drift(delta, di_base, head_snapshot=snapshot)
    assert findings == []


def test_phase3_mechanical_patch_traces_rename_applies_cleanly_and_writes_pr_bundle(tmp_path):
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "test@example.invalid")
    _git(tmp_path, "config", "user.name", "Test")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "launch_server.py").write_text(
        "def start_server():\n    return 'ok'\n", encoding="utf-8"
    )
    (tmp_path / "README.md").write_text(
        "# Project\n\n"
        "## Quickstart\n"
        "Start the service via `scripts/launch_server.py`.\n\n"
        "## License\nMIT\n",
        encoding="utf-8",
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "initial")

    # Rename file without updating README.md
    (tmp_path / "scripts" / "serve").mkdir()
    _git(tmp_path, "mv", "scripts/launch_server.py", "scripts/serve/launch_server.py")
    _git(tmp_path, "commit", "-m", "refactor: move launch_server into scripts/serve/")
    head = _git(tmp_path, "rev-parse", "HEAD")

    rm, _ = build_or_update_repo_map(tmp_path, commit_sha=head)
    di, _ = build_or_update_doc_index(tmp_path, rm, commit_sha=head)
    live = scan_live_doc_drift(tmp_path, rm, di)
    assert len(live) == 1

    traced = [trace_live_drift_origin(tmp_path, f, all_paths=rm.all_paths) for f in live]
    assert traced[0].change.change_type == "renamed"
    assert traced[0].change.name == "scripts/serve/launch_server.py"

    plans = build_minimal_patch_plans(traced, tmp_path, context_lines=2)
    assert len(plans) == 1
    assert generate_mechanical_patch(plans[0], tmp_path) is True
    assert plans[0].patch_mode == "mechanical"
    assert plans[0].prompt_tokens == 0
    assert plans[0].patch_valid is True
    assert plans[0].applies_cleanly is True

    # Verify raw git apply --check succeeds and PR bundle contains patch + evidence table.
    applies, err = verify_patch_applies(plans[0].generated_patch or "", tmp_path)
    assert applies is True and err is None

    bundle_dir = tmp_path / "pr-bundle"
    patch_path, body_path = write_upstream_pr_bundle(bundle_dir, "demo/repo", head, plans)
    patch_text = patch_path.read_text(encoding="utf-8")
    body_text = body_path.read_text(encoding="utf-8")
    assert "-Start the service via `scripts/launch_server.py`." in patch_text
    assert "+Start the service via `scripts/serve/launch_server.py`." in patch_text
    assert "README.md:4" in body_text
    assert "scripts/serve/launch_server.py" in body_text


def test_phase3_hybrid_verified_patches_falls_back_to_llm_only_for_non_renames(tmp_path):
    base, head = _init_sample_repo(tmp_path)
    _git(tmp_path, "checkout", "-q", base)
    rm_base, _ = build_or_update_repo_map(tmp_path, commit_sha=base)
    di_base, _ = build_or_update_doc_index(tmp_path, rm_base, commit_sha=base)
    _git(tmp_path, "checkout", "-q", head)

    files = parse_diff(_git(tmp_path, "diff", "-M", base, head))
    snapshot = GitSnapshot(tmp_path, base, head)
    delta = extract_contract_delta(base, head, files, snapshot)
    findings = match_doc_drift(delta, di_base, head_snapshot=snapshot)
    plans = build_minimal_patch_plans(findings, tmp_path, head_snapshot=snapshot, context_lines=2)

    # Plan includes both renames AND a file deletion (`src/legacy.py`), so mechanical
    # rename-only patching defers to the bounded LLM provider and verifies git apply.
    class FakeLLM:
        def __init__(self):
            self.calls = 0

        def complete_json(self, system: str, prompt: str) -> str:
            self.calls += 1
            return json.dumps({
                "unified_diff": (
                    "--- a/README.md\n+++ b/README.md\n"
                    "@@ -3,4 +3,3 @@\n"
                    " ## Usage\n"
                    "-Run `run_scan` with `--strict-mode` and set `AI_REVIEW_API_KEY`.\n"
                    "-See `src/legacy.py` for helper implementation.\n"
                    "+Run `run_project_scan` with `--strict-check` and set `AI_REVIEW_API_KEY`.\n"
                    " \n"
                ),
                "citations": ["src/cli.py:3"],
            })

    llm = FakeLLM()
    generate_verified_patches(plans, tmp_path, provider=llm)
    assert llm.calls == 1
    assert plans[0].patch_mode == "llm"
    assert plans[0].patch_valid is True
    assert plans[0].applies_cleanly is True


def test_phase3_relative_markdown_link_relocation_patches_cleanly_on_shallow_repo(tmp_path):
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "test@example.invalid")
    _git(tmp_path, "config", "user.name", "Test")
    (tmp_path / "docs" / "cookbook").mkdir(parents=True)
    (tmp_path / "docs" / "other_platforms").mkdir(parents=True)
    (tmp_path / "docs" / "other_platforms" / "installation_npu.md").write_text(
        "# Ascend NPU\n", encoding="utf-8"
    )
    (tmp_path / "docs" / "cookbook" / "fun_asr.md").write_text(
        "# FunASR\n\n### Ascend NPU\n"
        "Follow [NPU guide](../get_started/installation_npu.md) to install.\n",
        encoding="utf-8",
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "shallow snapshot with stale relative link")
    head = _git(tmp_path, "rev-parse", "HEAD")

    rm, _ = build_or_update_repo_map(tmp_path, commit_sha=head)
    di, _ = build_or_update_doc_index(tmp_path, rm, commit_sha=head)
    live = scan_live_doc_drift(tmp_path, rm, di)
    traced = [trace_live_drift_origin(tmp_path, f, all_paths=rm.all_paths) for f in live]
    assert len(traced) == 1
    assert traced[0].change.change_type == "renamed"
    assert traced[0].change.name == "docs/other_platforms/installation_npu.md"

    plans = build_minimal_patch_plans(traced, tmp_path, context_lines=2)
    generate_verified_patches(plans, tmp_path)
    assert plans[0].patch_mode == "mechanical"
    assert plans[0].patch_valid is True
    assert plans[0].applies_cleanly is True
    assert "../other_platforms/installation_npu.md" in (plans[0].generated_patch or "")


def test_phase3_skips_generic_basename_relocation_and_historical_warning_lines(tmp_path):
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "test@example.invalid")
    _git(tmp_path, "config", "user.name", "Test")
    (tmp_path / "pkg" / "other").mkdir(parents=True)
    (tmp_path / "pkg" / "other" / "cache.py").write_text("X = 1\n", encoding="utf-8")
    (tmp_path / "docs" / "other_platforms").mkdir(parents=True)
    (tmp_path / "docs" / "other_platforms" / "installation_npu.md").write_text("# NPU\n", encoding="utf-8")
    (tmp_path / "docs" / "notes.md").write_text(
        "# Notes\n"
        "Old links to `docs/get_started/installation_npu.md` are broken.\n"
        "Also see `pkg/legacy/cache.py`.\n",
        encoding="utf-8",
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "notes with historical warning and generic basename")
    head = _git(tmp_path, "rev-parse", "HEAD")

    rm, _ = build_or_update_repo_map(tmp_path, commit_sha=head)
    di, _ = build_or_update_doc_index(tmp_path, rm, commit_sha=head)
    live = scan_live_doc_drift(tmp_path, rm, di)
    traced = [trace_live_drift_origin(tmp_path, f, all_paths=rm.all_paths) for f in live]

    # Generic basename `cache.py` must NOT be auto-remapped without git rename proof.
    cache_finding = next(f for f in traced if f.ref_value == "pkg/legacy/cache.py")
    assert cache_finding.change.change_type == "removed"

    # Historical warning line ("are broken") must NOT be mechanically rewritten.
    npu_findings = [f for f in traced if f.ref_value == "docs/get_started/installation_npu.md"]
    plans = build_minimal_patch_plans(npu_findings, tmp_path, context_lines=1)
    assert generate_mechanical_patch(plans[0], tmp_path) is False
