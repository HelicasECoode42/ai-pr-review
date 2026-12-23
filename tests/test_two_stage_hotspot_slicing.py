"""Unit tests for #49: bounded per-hotspot context slicing in two_stage_review."""
from __future__ import annotations

import json

from src.analyzer.context_builder import (
    build_review_context,
    count_tokens,
    slice_context_for_hotspot,
)
from src.models import ChangedFile, FileStatus, PullRequest
from src.reviewer.two_stage import two_stage_review


def _make_file(name: str, body_prefix: str, hunks: int = 1) -> ChangedFile:
    patch_parts = []
    for idx in range(hunks):
        start = idx * 40 + 1
        lines = [f"@@ -{start},3 +{start},6 @@"]
        lines.append(f" def {body_prefix}_{idx}():")
        for line_i in range(5):
            lines.append(f"+    val_{line_i} = '{body_prefix}_hunk{idx}_line{line_i}'")
        patch_parts.append("\n".join(lines))
    return ChangedFile(
        filename=name,
        status=FileStatus.MODIFIED,
        additions=hunks * 5,
        deletions=0,
        patch="\n".join(patch_parts),
    )


def test_slice_context_for_hotspot_isolates_target_and_respects_budget():
    files = [_make_file(f"src/mod_{i}.py", f"mod_{i}_token", hunks=3) for i in range(10)]
    hotspot = {
        "file_path": "src/mod_3.py",
        "start_line": 42,
        "end_line": 47,
        "reason": "Risky branch in mod_3",
        "risk_category": "correctness",
    }

    sliced = slice_context_for_hotspot(files, hotspot, max_tokens=600)

    assert count_tokens(sliced) <= 600
    assert "## Changed files index (10 files)" in sliced
    # Lightweight 1-line index mentions other files, but never sends their diff bodies.
    assert "- src/mod_0.py (modified):" in sliced
    assert "mod_0_token_hunk0_line0" not in sliced
    assert "mod_9_token_hunk0_line0" not in sliced
    # Target hotspot hunk around line 42..47 (hunk 1, starting at L41) is included first.
    assert "## Hotspot file diff: src/mod_3.py (focus L42-L47)" in sliced
    assert "mod_3_token_hunk1_line0" in sliced


def test_slice_context_for_hotspot_tight_budget_prioritizes_focused_hunk():
    target = _make_file("src/big.py", "big_fn", hunks=6)
    hotspot = {
        "file_path": "src/big.py",
        "start_line": 161,  # hunk 4 starts at L161
        "end_line": 166,
        "reason": "Deep bug in hunk 4",
        "risk_category": "security",
    }

    sliced = slice_context_for_hotspot([target], hotspot, max_tokens=180)

    assert count_tokens(sliced) <= 180
    assert "big_fn_hunk4_line0" in sliced
    assert "omitted" in sliced or "truncated" in sliced


def test_two_stage_review_sends_hotspot_slices_instead_of_full_ctx():
    files = [_make_file(f"src/service_{i}.py", f"svc_{i}_marker", hunks=2) for i in range(12)]
    pr = PullRequest(
        repo="org/demo",
        number=49,
        title="Large multi-file PR",
        base_sha="a" * 40,
        head_sha="b" * 40,
    )
    ctx = build_review_context(pr, files, include_context_pack=False, allow_remote_file_fetch=False)
    hotspots = [
        {
            "file_path": f"src/service_{i}.py",
            "start_line": 1,
            "end_line": 10,
            "reason": f"Check service {i}",
            "risk_category": "correctness",
        }
        for i in range(5)
    ]

    class RecordingProvider:
        def __init__(self):
            self.calls: list[tuple[str, str]] = []

        def complete_json(self, system: str, prompt: str) -> str:
            self.calls.append((system, prompt))
            if len(self.calls) == 1:
                return json.dumps({"hotspots": hotspots})
            return json.dumps({"suggestions": []})

    provider = RecordingProvider()
    result = two_stage_review(
        pr, files, [], provider, review_context=ctx, hotspot_max_tokens=500
    )

    assert result.status == "success"
    assert len(provider.calls) == 6  # 1 triage + 5 deep reviews
    full_ctx_tokens = count_tokens(ctx.text)
    for idx, (_sys, prompt) in enumerate(provider.calls[1:]):
        diff_section = prompt.split("Diff context:\n", 1)[1]
        assert count_tokens(diff_section) <= 500
        assert count_tokens(diff_section) < full_ctx_tokens
        assert f"svc_{idx}_marker_hunk0_line0" in diff_section
        other = (idx + 1) % 12
        assert f"svc_{other}_marker_hunk0_line0" not in diff_section
