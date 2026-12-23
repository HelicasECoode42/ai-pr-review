"""Unit tests for the one-command `ai-pr-review install` workflow installer."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from src.cli.install import (
    DEFAULT_REVIEWER_REPO,
    WORKFLOW_PATH,
    InstallError,
    install_to_repo,
    normalize_repo_slug,
    render_workflow_yaml,
)
from src.cli.main import commands_app


def test_normalize_repo_slug_accepts_slug_and_github_url():
    assert normalize_repo_slug("starsrc/Bowl") == "starsrc/Bowl"
    assert normalize_repo_slug("https://github.com/starsrc/Bowl") == "starsrc/Bowl"
    assert normalize_repo_slug("https://github.com/starsrc/Bowl.git/") == "starsrc/Bowl"
    with pytest.raises(InstallError):
        normalize_repo_slug("not-a-repo")


def test_render_workflow_yaml_pins_sha_and_sets_options():
    sha = "1b6d5b9" + "0" * 33
    rendered = render_workflow_yaml(
        reviewer_ref=sha,
        language="zh",
        post_inline=True,
        max_suggestions=12,
    )
    assert f"{DEFAULT_REVIEWER_REPO}/.github/workflows/ai-pr-review-reusable.yml@{sha}" in rendered
    assert f"reviewer_ref: {sha}" in rendered
    assert "language: zh" in rendered
    assert "post_inline: true" in rendered
    assert "max_suggestions: 12" in rendered
    assert "OPENAI_API_KEY: ${{ secrets.OPENAI_API_KEY }}" in rendered


def test_install_dry_run_makes_no_mutations():
    result = install_to_repo(
        "https://github.com/org/demo",
        reviewer_ref="abcdef1234567890",
        dry_run=True,
    )
    assert result.mode == "dry_run"
    assert result.repo == "org/demo"
    assert result.workflow_path == WORKFLOW_PATH
    assert "abcdef1234567890" in result.workflow_yaml


def test_install_pr_mode_sets_secrets_creates_branch_and_opens_pr(monkeypatch):
    calls: list[tuple[list[str], str | None]] = []

    def fake_run(cmd, input=None, capture_output=True, text=True, timeout=30, check=False):
        calls.append((cmd, input))
        if cmd[:3] == ["gh", "api", "repos/org/demo"] and "--method" not in cmd:
            return subprocess.CompletedProcess(
                cmd, 0,
                stdout=json.dumps({"default_branch": "main", "permissions": {"push": True}}),
                stderr="",
            )
        if cmd[:3] == ["gh", "api", "repos/org/demo/git/ref/heads/main"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="deadbeef" * 5, stderr="")
        if cmd[:3] == ["gh", "api", "repos/org/demo/git/ref/heads/chore/enable-ai-pr-review"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Not Found")
        if cmd[:3] == ["gh", "api", "repos/org/demo/contents/.github/workflows/ai-pr-review.yml?ref=chore/enable-ai-pr-review"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Not Found")
        if cmd[:3] == ["gh", "pr", "list"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:3] == ["gh", "pr", "create"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="https://github.com/org/demo/pull/99\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr("src.cli.install.subprocess.run", fake_run)

    result = install_to_repo(
        "org/demo",
        reviewer_ref="1b6d5b9abcde",
        secrets_env={"OPENAI_API_KEY": "sk-test-secret", "REVIEW_MODEL": "deepseek-chat"},
    )
    assert result.mode == "pr"
    assert result.pr_url == "https://github.com/org/demo/pull/99"
    assert result.secrets_configured == ["OPENAI_API_KEY", "REVIEW_MODEL"]
    assert result.secrets_skipped == []
    # Secret values must be passed via stdin, never argv
    secret_cmds = [cmd for cmd, _ in calls if cmd[:3] == ["gh", "secret", "set"]]
    assert all("sk-test-secret" not in " ".join(cmd) for cmd in secret_cmds)


def test_install_rejects_repo_without_push_permission(monkeypatch):
    def fake_run(cmd, **_kwargs):
        return subprocess.CompletedProcess(
            cmd, 0,
            stdout=json.dumps({"default_branch": "main", "permissions": {"push": False}}),
            stderr="",
        )

    monkeypatch.setattr("src.cli.install.subprocess.run", fake_run)
    with pytest.raises(InstallError, match="push permission"):
        install_to_repo("starsrc/Bowl", reviewer_ref="1b6d5b9abcde")


def test_cli_install_dry_run_command():
    result = CliRunner().invoke(
        commands_app,
        ["install", "org/demo", "--reviewer-ref", "1b6d5b9abcde", "--dry-run"],
    )
    assert result.exit_code == 0, result.output
    assert "Dry run for org/demo" in result.output
    assert "ai-pr-review-reusable.yml@1b6d5b9abcde" in result.output
