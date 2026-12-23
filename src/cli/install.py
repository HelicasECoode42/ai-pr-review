"""One-command installer for adding ai-pr-review's reusable GitHub Actions workflow to any repo."""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
from dataclasses import dataclass, field

DEFAULT_REVIEWER_REPO = "HelicasECoode42/ai-pr-review"
WORKFLOW_PATH = ".github/workflows/ai-pr-review.yml"
INSTALL_BRANCH = "chore/enable-ai-pr-review"

_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_GITHUB_URL_RE = re.compile(
    r"^https?://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)
_HEX_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")


class InstallError(RuntimeError):
    """Raised when one-command installation cannot proceed safely."""


@dataclass
class InstallResult:
    repo: str
    default_branch: str
    reviewer_ref: str
    workflow_path: str
    mode: str  # "dry_run" | "pr" | "direct"
    workflow_yaml: str
    pr_url: str | None = None
    secrets_configured: list[str] = field(default_factory=list)
    secrets_skipped: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def normalize_repo_slug(raw: str) -> str:
    """Accept either `OWNER/REPO` or `https://github.com/OWNER/REPO`."""
    value = raw.strip()
    match = _GITHUB_URL_RE.match(value)
    if match:
        return f"{match.group(1)}/{match.group(2)}"
    if _REPO_SLUG_RE.match(value):
        return value
    raise InstallError(
        f"Invalid repository '{raw}'. Expected OWNER/REPO or https://github.com/OWNER/REPO."
    )


def _run_gh(args: list[str], *, input_text: str | None = None, timeout: int = 30) -> str:
    try:
        proc = subprocess.run(
            ["gh", *args],
            input=input_text,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise InstallError(
            "GitHub CLI (`gh`) is required for one-command install. Install it and run `gh auth login`."
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise InstallError(f"gh command timed out: gh {' '.join(args[:3])}") from exc

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        raise InstallError(f"gh {' '.join(args[:3])} failed: {detail}")
    return proc.stdout.strip()


def resolve_reviewer_ref(reviewer_repo: str = DEFAULT_REVIEWER_REPO) -> str:
    """Resolve the current commit SHA of the trusted reviewer repo's main branch."""
    sha = _run_gh(["api", f"repos/{reviewer_repo}/commits/main", "--jq", ".sha"]).strip()
    if not _HEX_SHA_RE.match(sha):
        raise InstallError(f"Unexpected reviewer SHA from {reviewer_repo}: {sha!r}")
    return sha


def render_workflow_yaml(
    *,
    reviewer_repo: str = DEFAULT_REVIEWER_REPO,
    reviewer_ref: str,
    language: str = "auto",
    post_inline: bool = False,
    max_suggestions: int = 20,
    include_optional_secrets: bool = True,
) -> str:
    """Render a minimal caller workflow targeting `ai-pr-review-reusable.yml`."""
    secret_lines = ["      OPENAI_API_KEY: ${{ secrets.OPENAI_API_KEY }}"]
    if include_optional_secrets:
        secret_lines.extend([
            "      OPENAI_BASE_URL: ${{ secrets.OPENAI_BASE_URL }}",
            "      REVIEW_MODEL: ${{ secrets.REVIEW_MODEL }}",
        ])

    return "\n".join([
        "name: AI PR Review",
        "",
        "on:",
        "  pull_request:",
        "    types: [opened, synchronize, reopened]",
        "",
        "permissions:",
        "  contents: read",
        "  pull-requests: write",
        "",
        "jobs:",
        "  review:",
        f"    uses: {reviewer_repo}/.github/workflows/ai-pr-review-reusable.yml@{reviewer_ref}",
        "    with:",
        f"      reviewer_ref: {reviewer_ref}",
        f"      language: {language}",
        f"      post_inline: {'true' if post_inline else 'false'}",
        f"      max_suggestions: {max_suggestions}",
        "    secrets:",
        *secret_lines,
        "",
    ])


def _get_repo_meta(repo: str) -> tuple[str, bool]:
    raw = _run_gh(["api", f"repos/{repo}"])
    data = json.loads(raw)
    default_branch = str(data.get("default_branch") or "main")
    can_push = bool((data.get("permissions") or {}).get("push", False))
    return default_branch, can_push


def _get_existing_file_sha(repo: str, path: str, branch: str) -> str | None:
    try:
        proc = subprocess.run(
            ["gh", "api", f"repos/{repo}/contents/{path}?ref={branch}", "--jq", ".sha"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip()
    return None


def _ensure_branch(repo: str, base_branch: str, new_branch: str) -> None:
    base_sha = _run_gh(["api", f"repos/{repo}/git/ref/heads/{base_branch}", "--jq", ".object.sha"])
    exists = subprocess.run(
        ["gh", "api", f"repos/{repo}/git/ref/heads/{new_branch}"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if exists.returncode == 0:
        # Update existing install branch to latest base so re-running stays clean
        _run_gh([
            "api", "--method", "PATCH", f"repos/{repo}/git/refs/heads/{new_branch}",
            "-f", f"sha={base_sha}",
            "-F", "force=true",
        ])
    else:
        _run_gh([
            "api", "--method", "POST", f"repos/{repo}/git/refs",
            "-f", f"ref=refs/heads/{new_branch}",
            "-f", f"sha={base_sha}",
        ])


def _put_workflow_file(repo: str, branch: str, content: str, message: str) -> None:
    existing_sha = _get_existing_file_sha(repo, WORKFLOW_PATH, branch)
    encoded = base64.b64encode(content.encode("utf-8")).decode("ascii")
    payload: dict[str, object] = {
        "message": message,
        "content": encoded,
        "branch": branch,
    }
    if existing_sha:
        payload["sha"] = existing_sha
    _run_gh(
        ["api", "--method", "PUT", f"repos/{repo}/contents/{WORKFLOW_PATH}", "--input", "-"],
        input_text=json.dumps(payload),
    )


def _configure_secrets(
    repo: str,
    secrets_map: dict[str, str],
) -> tuple[list[str], list[str]]:
    configured: list[str] = []
    skipped: list[str] = []
    for key in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "REVIEW_MODEL", "CRITIC_MODEL"):
        value = secrets_map.get(key, "").strip()
        if not value:
            if key == "OPENAI_API_KEY":
                skipped.append(key)
            continue
        _run_gh(["secret", "set", key, "-R", repo], input_text=value)
        configured.append(key)
    return configured, skipped


def install_to_repo(
    target_repo: str,
    *,
    reviewer_repo: str = DEFAULT_REVIEWER_REPO,
    reviewer_ref: str | None = None,
    language: str = "auto",
    post_inline: bool = False,
    max_suggestions: int = 20,
    direct: bool = False,
    dry_run: bool = False,
    set_secrets: bool = True,
    secrets_env: dict[str, str] | None = None,
) -> InstallResult:
    """Install ai-pr-review GitHub Actions workflow (and optional secrets) into `target_repo`."""
    repo = normalize_repo_slug(target_repo)
    resolved_ref = (reviewer_ref or "").strip() or resolve_reviewer_ref(reviewer_repo)
    workflow_yaml = render_workflow_yaml(
        reviewer_repo=reviewer_repo,
        reviewer_ref=resolved_ref,
        language=language,
        post_inline=post_inline,
        max_suggestions=max_suggestions,
    )

    if dry_run:
        return InstallResult(
            repo=repo,
            default_branch="main",
            reviewer_ref=resolved_ref,
            workflow_path=WORKFLOW_PATH,
            mode="dry_run",
            workflow_yaml=workflow_yaml,
        )

    default_branch, can_push = _get_repo_meta(repo)
    if not can_push:
        raise InstallError(
            f"You do not have push permission on '{repo}'. "
            f"Ask a maintainer to run this command, or use `ai-pr-review pr https://github.com/{repo}/pull/<N>` locally."
        )

    warnings: list[str] = []
    configured_secrets: list[str] = []
    skipped_secrets: list[str] = []
    if set_secrets:
        env_source = dict(os.environ) if secrets_env is None else secrets_env
        configured_secrets, skipped_secrets = _configure_secrets(repo, env_source)
        if "OPENAI_API_KEY" in skipped_secrets:
            warnings.append(
                f"OPENAI_API_KEY was not set in your environment; run "
                f"`gh secret set OPENAI_API_KEY -R {repo}` before opening a PR."
            )

    commit_msg = f"ci: enable ai-pr-review workflow (@{resolved_ref[:12]})"
    if direct:
        _put_workflow_file(repo, default_branch, workflow_yaml, commit_msg)
        return InstallResult(
            repo=repo,
            default_branch=default_branch,
            reviewer_ref=resolved_ref,
            workflow_path=WORKFLOW_PATH,
            mode="direct",
            workflow_yaml=workflow_yaml,
            secrets_configured=configured_secrets,
            secrets_skipped=skipped_secrets,
            warnings=warnings,
        )

    _ensure_branch(repo, default_branch, INSTALL_BRANCH)
    _put_workflow_file(repo, INSTALL_BRANCH, workflow_yaml, commit_msg)
    pr_body = (
        "Enables automated PR reviews via "
        f"`{reviewer_repo}/.github/workflows/ai-pr-review-reusable.yml@{resolved_ref}`.\n\n"
        "- Pinned to an exact commit SHA (no moving branch execution).\n"
        "- Uses this repository's `OPENAI_API_KEY` secret.\n"
        f"- Initial mode: `post_inline: {'true' if post_inline else 'false'}`.\n"
    )
    existing_pr = subprocess.run(
        [
            "gh", "pr", "list", "-R", repo, "--head", INSTALL_BRANCH,
            "--state", "open", "--json", "url", "--jq", ".[0].url // empty",
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    pr_url = existing_pr.stdout.strip() if existing_pr.returncode == 0 else ""
    if not pr_url:
        pr_url = _run_gh([
            "pr", "create",
            "-R", repo,
            "--base", default_branch,
            "--head", INSTALL_BRANCH,
            "--title", "ci: enable AI PR Review workflow",
            "--body", pr_body,
        ])

    return InstallResult(
        repo=repo,
        default_branch=default_branch,
        reviewer_ref=resolved_ref,
        workflow_path=WORKFLOW_PATH,
        mode="pr",
        workflow_yaml=workflow_yaml,
        pr_url=pr_url,
        secrets_configured=configured_secrets,
        secrets_skipped=skipped_secrets,
        warnings=warnings,
    )
