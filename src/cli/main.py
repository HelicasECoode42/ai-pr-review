from __future__ import annotations

import json
from enum import Enum
from pathlib import Path

import typer
from rich.console import Console

from src.github.client import GitHubApiError, GitHubClient
from src.utils.config import detect_output_language, get_settings

app = typer.Typer(help="AI assisted GitHub Pull Request review tool.")
commands_app = typer.Typer(help="Local-first and repository setup commands.")
console = Console()


class OutputLanguage(str, Enum):
    EN = "en"
    ZH = "zh"


@commands_app.command("local")
def review_local(
    staged: bool = typer.Option(False, "--staged", help="Force review of the staged diff."),
    base: str | None = typer.Option(None, "--base", help="Base branch/ref for branch diff."),
    output: Path | None = typer.Option(None, "--output", "-o", help="Write the long Markdown report."),
    use_ai: bool = typer.Option(False, "--ai/--no-ai", help="Call the configured model after rule scanning."),
    language: OutputLanguage = typer.Option(OutputLanguage.ZH, "--language"),
) -> None:
    """Review the current repository without requiring a GitHub PR."""
    from datetime import datetime, timezone

    from src.analyzer.risk_rules import collect_signals, reload_rules
    from src.local_review import LocalReviewError, collect_local_diff
    from src.models import PullRequest, ReviewMeta, Severity
    from src.output.json_report import render_json
    from src.output.markdown import render_markdown
    from src.reviewer.engine import build_rule_only_report, review_with_ai
    from src.reviewer.provider import OpenAICompatibleProvider

    try:
        local = collect_local_diff(force_staged=staged, base=base)
    except LocalReviewError as exc:
        console.print(f"[red]Local diff error:[/red] {exc}")
        raise typer.Exit(code=2) from exc
    if not local.files:
        console.print("[green]No changes found for the selected local diff.[/green]")
        raise typer.Exit(code=0)

    yaml_rules = next((path for path in (
        local.root / ".ai-pr-review-rules.yml",
        local.root / ".ai-pr-review-rules.yaml",
    ) if path.is_file()), None)
    reload_rules(str(yaml_rules) if yaml_rules else None)
    findings = collect_signals(local.files)
    pr = PullRequest(
        repo=f"local/{local.root.name}",
        number=1,
        title=f"Local {local.mode} diff",
        body=f"Local-first review from {local.root}",
        base_ref=local.base,
        head_ref="HEAD",
    )
    meta = ReviewMeta(
        reviewed_commit=local.head_sha,
        trigger_event="local",
        updated_at=datetime.now(timezone.utc).isoformat(),
        review_mode=local.mode,
    )
    report = build_rule_only_report(
        pr, local.files, findings,
        language=language.value,
        reviewer_version="local",
        review_meta=meta,
    )
    settings = get_settings()
    if use_ai:
        if not settings.openai_api_key:
            console.print("[yellow]OPENAI_API_KEY is not set; keeping rule-only signals.[/yellow]")
        else:
            provider = OpenAICompatibleProvider(
                api_key=settings.openai_api_key,
                model=settings.review_model,
                base_url=settings.openai_base_url,
                timeout=settings.request_timeout_seconds,
            )
            try:
                report = review_with_ai(
                    pr=pr,
                    files=local.files,
                    findings=findings,
                    provider=provider,
                    max_suggestions=settings.max_suggestions,
                    min_confidence=settings.min_comment_confidence,
                    max_suggestions_per_file=settings.max_suggestions_per_file,
                    language=language.value,
                    review_meta=meta,
                    verify_rule_signals=settings.verify_rule_signals,
                    enable_critic=settings.enable_critic,
                    project_root=local.root,
                )
            finally:
                provider.close()

    confirmed = [item for item in report.suggestions if item.source != "rule_unverified"]
    blocking = any(item.severity in (Severity.CRITICAL, Severity.HIGH) for item in confirmed)
    additions = sum(item.additions for item in local.files)
    deletions = sum(item.deletions for item in local.files)
    console.print("[bold]Local review summary[/bold]")
    console.print(f"Mode: {local.mode}" + (f" ({local.base}...HEAD)" if local.base else ""))
    console.print(f"Changed: {len(local.files)} file(s), +{additions}/-{deletions}")
    console.print(f"Automatic block recommended: {'yes' if blocking else 'no'}")
    console.print(f"Confirmed issues: {len(confirmed)}")
    console.print(f"Unverified risk signals: {len(report.rule_findings)}")
    for finding in report.rule_findings[:5]:
        location = f"{finding.file_path}:{finding.line}" if finding.line else finding.file_path
        console.print(f"  [{finding.severity.value}] {location} - {finding.title}")

    if output:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(render_markdown(report, language=language.value), encoding="utf-8")
        output.with_suffix(".json").write_text(render_json(report), encoding="utf-8")
        console.print(f"[green]Long report:[/green] {output}")
    else:
        console.print("[dim]Use --output report.md to keep the long Markdown/JSON artifacts.[/dim]")


@commands_app.command("pr")
def review_pr_url(
    url: str = typer.Argument(..., help="GitHub Pull Request URL."),
    output: Path | None = typer.Option(None, "--output", "-o"),
    use_ai: bool = typer.Option(True, "--ai/--no-ai"),
    agent_mode: str = typer.Option("auto", "--agent-mode"),
) -> None:
    """Review a PR directly from its GitHub URL."""
    from src.local_review import LocalReviewError, parse_pr_url

    try:
        repo, number = parse_pr_url(url)
    except LocalReviewError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=2) from exc
    cmd_args = [repo, str(number), "--agent-mode", agent_mode]
    if output is not None:
        cmd_args.extend(["--output", str(output)])
    cmd_args.append("--ai" if use_ai else "--no-ai")
    from typer.main import get_command

    get_command(app).main(args=cmd_args, standalone_mode=False)


def _warn_step_summary_failure(report, exc: Exception) -> str:
    """Surface a failed step-summary write instead of dropping it silently.

    A missing step summary makes CI look as if the tool reported nothing while
    the run believes it succeeded, so the reason goes to both the console and,
    when a report exists, its audit trail.
    """
    message = f"Could not write the GitHub step summary: {type(exc).__name__}: {exc}"
    console.print(f"[yellow]{message}[/yellow]")
    if report is not None:
        report.analysis_warnings = [*report.analysis_warnings, message]
    return message


def _write_failure_report(
    output: Path | None,
    *,
    repo: str,
    pr_number: int,
    title: str,
    detail: str,
    markdown: str,
) -> None:
    if output:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(markdown, encoding="utf-8")
        payload = {
            "pr": {
                "repo": repo,
                "number": pr_number,
                "title": title,
                "body": None,
                "author": None,
                "base_ref": None,
                "head_ref": None,
                "head_sha": None,
                "html_url": None,
            },
            "files": [],
            "summary": detail,
            "risk_level": "low",
            "rule_findings": [],
            "suggestions": [],
            "used_ai": False,
            "ai_failure_reason": detail,
            "analysis_warnings": [detail],
            "context_truncated": False,
            "hidden_suggestions_count": 0,
            "skipped_context_files": [],
            "hidden_rule_findings_count": 0,
            "reviewer_version": "pr-branch",
            "execution_status": "degraded",
            "degradation_reason": detail,
            "report_confidence": "failed",
            "completeness": [
                {
                    "item": "GitHub PR fetch",
                    "status": "failed",
                    "detail": detail,
                }
            ],
            "pr_syntax_check_ok": True,
            "review_meta": {},
            "fix_tracking": [],
        }
        output.with_suffix(".json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        console.print(f"[green]Failure report written to[/green] {output}")
        console.print(f"[green]Failure JSON sidecar written to[/green] {output.with_suffix('.json')}")
    else:
        console.print(markdown)


@app.command()
def analyze(
    repo: str = typer.Argument(..., help="GitHub repository, for example owner/repo."),
    pr_number: int = typer.Argument(..., help="Pull Request number."),
    output: Path | None = typer.Option(None, "--output", "-o", help="Write report to file."),
    report_format: str = typer.Option("markdown", "--format", help="markdown or json."),
    use_ai: bool = typer.Option(True, "--ai/--no-ai", help="Call AI model for review."),
    two_stage: bool = typer.Option(
        False, "--two-stage",
        help="Force explicit legacy/control two-stage review (primary deep review uses grounded/unit path).",
    ),
    review_mode: str = typer.Option(
        "full_pr", "--review-mode",
        help="Review mode: full_pr or incremental (only new changes since last review).",
    ),
    reviewer_version: str = typer.Option(
        "pr-branch",
        "--reviewer-version",
        help="Reviewer runtime label, for example pr-branch or main-fallback.",
    ),
    execution_status: str = typer.Option(
        "success",
        "--execution-status",
        help="Execution status label: success or degraded.",
    ),
    degradation_reason: str | None = typer.Option(
        None,
        "--degradation-reason",
        help="Reason shown when the reviewer runs in degraded/fallback mode.",
    ),
    report_confidence: str = typer.Option(
        "normal",
        "--report-confidence",
        help="Report confidence label: normal, fallback, partial, or failed.",
    ),
    pr_syntax_ok: bool = typer.Option(
        True,
        "--pr-syntax-ok/--pr-syntax-fail",
        help="Whether the PR head branch passed syntax check.",
    ),
    reviewed_commit: str | None = typer.Option(
        None,
        "--reviewed-commit",
        help="Commit SHA that this review targets.",
    ),
    trigger_event: str | None = typer.Option(
        None,
        "--trigger-event",
        help="Event that triggered the review (push / issue_comment / workflow_dispatch).",
    ),
    workflow_run_url: str | None = typer.Option(
        None,
        "--workflow-run-url",
        help="URL to the GitHub Actions workflow run.",
    ),
    language: OutputLanguage | None = typer.Option(
        None,
        "--language",
        help="Output language (auto-detected from PR if not set).",
    ),
    agent_mode: str = typer.Option(
        "auto",
        "--agent-mode",
        help=(
            "Orchestration: auto (default; picks rule_only/one_shot_ai/two_stage from the diff), "
            "rule_only, one_shot_ai, two_stage, or off (legacy single-pass path)."
        ),
    ),
) -> None:
    settings = get_settings()
    # Local CLI usage should recover from a stale .env token by preferring the
    # authenticated gh CLI token when one is available. CI usually has no gh
    # login and therefore keeps its injected GITHUB_TOKEN.
    try:
        from src.local_review import load_gh_token
        gh_token = load_gh_token()
        if gh_token:
            settings = settings.model_copy(update={"github_token": gh_token})
    except (FileNotFoundError, OSError, TimeoutError):
        pass
    console.print(f"[bold]Fetching PR[/bold] {repo}#{pr_number}")

    # ── Agent Runner path ──────────────────────────────────
    if agent_mode != "off":
        from src.agent.runner import ReviewAgentRequest, ReviewAgentRunner

        lang_value = language.value if language else None
        runner = ReviewAgentRunner(settings)
        # Preserve the legacy flag while making it effective on the default
        # Agent route. Explicit --agent-mode off remains the legacy escape hatch.
        effective_agent_mode = "two_stage" if two_stage else agent_mode
        result = runner.run(ReviewAgentRequest(
            repo=repo,
            pr_number=pr_number,
            language=lang_value,
            use_ai=use_ai,
            agent_mode=effective_agent_mode,
            review_mode=review_mode,
            reviewer_version=reviewer_version,
            execution_status=execution_status,
            degradation_reason=degradation_reason,
            report_confidence=report_confidence,
            pr_syntax_ok=pr_syntax_ok,
            reviewed_commit=reviewed_commit,
            trigger_event=trigger_event,
            workflow_run_url=workflow_run_url,
        ))

        report = result.report
        content = (
            result.json_report if report_format.lower() == "json"
            else result.markdown
        )
        if report_format.lower() == "json":
            content = json.dumps(result.json_report, ensure_ascii=False, indent=2)

        if output:
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(content, encoding="utf-8")
            console.print(f"[green]Report written to[/green] {output}")
            # JSON sidecar: write legacy report.json + agent trace sidecar
            json_path = output.with_suffix(".json")
            sidecar_payload = {
                "report": result.json_report,
                "agent": result.agent_sidecar,
            }
            json_path.write_text(
                json.dumps(sidecar_payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            console.print(f"[green]JSON sidecar (report + agent trace) written to[/green] {json_path}")
        else:
            console.print(content)

        if result.agent_sidecar.get("warnings"):
            for w in result.agent_sidecar["warnings"]:
                console.print(f"[yellow]{w}[/yellow]")

        raise typer.Exit(code=0)

    # ── Legacy path (agent_mode == "off") ──────────────────
    pr = None
    files = []

    try:
        with GitHubClient(settings.github_token, timeout=settings.request_timeout_seconds) as github:
            pr = github.get_pull_request(repo, pr_number)
            files = github.get_changed_files(repo, pr_number)

            # Incremental mode: only review changes since last reviewed commit
            if review_mode == "incremental" and reviewed_commit and pr.head_sha:
                if reviewed_commit != pr.head_sha:
                    short_prev = reviewed_commit[:7]
                    short_head = pr.head_sha[:7]
                    console.print(
                        f"[dim]Incremental mode: diff {short_prev}..{short_head}[/dim]"
                    )
                    try:
                        incremental_files = github.get_compare(
                            repo, reviewed_commit, pr.head_sha,
                        )
                        if incremental_files:
                            files = incremental_files
                            console.print(
                                f"[green]Incremental: {len(files)} changed file(s)[/green]"
                            )
                        else:
                            console.print(
                                "[yellow]Incremental diff empty; reviewing full PR[/yellow]"
                            )
                    except GitHubApiError:
                        console.print(
                            "[yellow]Compare API failed; falling back to full PR diff[/yellow]"
                        )
                else:
                    console.print("[green]No new changes since last review[/green]")
                    raise typer.Exit(code=0)

            if language is None:
                detected = detect_output_language(pr.title or "", pr.body or "")
                language = OutputLanguage(detected)
                console.print(f"[dim]Language auto-detected: {detected}[/dim]")
    except GitHubApiError as exc:
        # Don't fail the whole process for CI: emit a minimal failure report
        console.print(f"[red]GitHub API error: {exc}[/red]")
        detail = f"Failed to fetch PR {repo}#{pr_number} from GitHub API: {exc}"
        content = (
            f"# Analysis Failed\n\n"
            f"{detail}\n\n"
            "No analysis was performed.\n"
        )
        _write_failure_report(
            output,
            repo=repo,
            pr_number=pr_number,
            title="Analysis Failed",
            detail=detail,
            markdown=content,
        )
        # Write short failure summary to GitHub Actions UI if available
        try:
            from src.utils.actions import write_step_summary
            summary = (
                f"**Reason:** GitHub API error\n\n```\n{exc}\n```\n"
                f"**PR:** {repo}#{pr_number}\n"
            )
            write_step_summary(summary)
        except Exception as exc:
            # Do not raise during reporting, but do not hide it either.
            _warn_step_summary_failure(None, exc)
        # Return success exit so CI can still archive artifact produced
        raise typer.Exit(code=0)

    # Lazy imports and safe runtime handling: if analyzer/reviewer code is broken (e.g. PR modified tool),
    # catch errors and emit a diagnostics report instead of crashing the workflow.
    try:
        # Local imports to avoid import-time failures when modules are broken
        from src.analyzer.risk_rules import scan_signals
        from src.output.json_report import render_json
        from src.output.markdown import render_markdown
        from src.models import ReviewMeta
        from src.reviewer.engine import build_rule_only_report
        from datetime import datetime, timezone
    except Exception as exc:
        console.print(f"[red]Runtime import error in analyzer/reviewer modules: {exc}[/red]")
        detail = f"Runtime import error in analyzer/reviewer modules: {exc}"
        # Build a minimal diagnostic report including PR metadata to help debugging
        parts = ["# Analysis Failed", "", "The review tool encountered an internal error during startup.", ""]
        parts.append(f"Error: {exc}")
        if pr:
            parts.append("")
            parts.append("## Pull Request")
            parts.append(f"Repo: {pr.repo}")
            parts.append(f"Number: {pr.number}")
            parts.append(f"Title: {pr.title}")
            parts.append(f"Author: {pr.author}")
            parts.append("")
            parts.append("## Changed files")
            for f in files:
                try:
                    parts.append(f"- {f.filename} +{f.additions}/-{f.deletions}")
                except Exception as exc:
                    # Keep one line per changed file so the failure report does
                    # not quietly understate how much changed.
                    parts.append(f"- <unreadable changed file: {type(exc).__name__}>")
        parts.append("")
        parts.append("Please check the repository changes that might have modified the review tool code.\n")
        content = "\n".join(parts)
        _write_failure_report(
            output,
            repo=repo,
            pr_number=pr_number if pr is None else pr.number,
            title=pr.title if pr else "Analysis Failed",
            detail=detail,
            markdown=content,
        )
        # Write import failure summary to Actions step summary
        try:
            from src.utils.actions import write_step_summary
            summary = (
                f"**Reason:** Runtime import error in analyzer/reviewer modules\n\n```\n{exc}\n```\n"
                f"**PR:** {repo}#{pr_number if pr is None else pr.number}\n"
            )
            write_step_summary(summary)
        except Exception as exc:
            _warn_step_summary_failure(None, exc)
        raise typer.Exit(code=0)

    # Safe execution path
    try:
        from src.analyzer.repository_context import GitHubSnapshot
        with GitHubClient(
            settings.github_token, timeout=settings.request_timeout_seconds,
        ) as evidence_client:
            snapshot = None
            if pr.base_sha and pr.head_sha:
                snapshot = GitHubSnapshot(
                    evidence_client, pr.repo, pr.base_sha, pr.head_sha,
                    [f.filename for f in files],
                )
            scan = scan_signals(files, snapshot=snapshot)
            findings = list(scan.findings)
            analyzer_warnings = list(scan.warnings)
            report = build_rule_only_report(
                pr,
                files,
                findings,
                language=language.value,
                reviewer_version=reviewer_version,
                execution_status=execution_status,
                degradation_reason=degradation_reason,
                report_confidence=report_confidence,
                pr_syntax_ok=pr_syntax_ok,
                review_meta=ReviewMeta(
                    reviewed_commit=reviewed_commit,
                    trigger_event=trigger_event,
                    workflow_run_url=workflow_run_url,
                    updated_at=datetime.now(timezone.utc).isoformat(),
                    review_mode=review_mode,
                ),
                gh_client=evidence_client,
                analyzer_warnings=analyzer_warnings,
            )

            if use_ai:
                if not settings.openai_api_key:
                    console.print("[yellow]OPENAI_API_KEY is not set; falling back to rule-only report.[/yellow]")
                    try:
                        from src.utils.actions import write_step_summary
                        write_step_summary(
                            "## AI Review - Skipped\n\n**Reason:** OPENAI_API_KEY not set; falling back to rule-only report.\n"
                        )
                    except Exception as exc:
                        _warn_step_summary_failure(None, exc)
                else:
                    from src.application.review import ReviewApplication
                    report = ReviewApplication(settings).review(
                        pr=pr,
                        files=files,
                        findings=findings,
                        language=language.value,
                        reviewer_version=reviewer_version,
                        execution_status=execution_status,
                        degradation_reason=degradation_reason,
                        report_confidence=report_confidence,
                        pr_syntax_ok=pr_syntax_ok,
                        review_meta=ReviewMeta(
                            reviewed_commit=reviewed_commit,
                            trigger_event=trigger_event,
                            workflow_run_url=workflow_run_url,
                            updated_at=datetime.now(timezone.utc).isoformat(),
                            review_mode=review_mode,
                        ),
                        two_stage=two_stage,
                        gh_client=evidence_client,
                        repository_snapshot=snapshot,
                        analyzer_warnings=analyzer_warnings,
                    )

        if agent_mode == "off":
            report.metrics.update({
                "requested_mode": "off",
                "effective_mode": "legacy_two_stage" if two_stage else "legacy",
                "strategy_reason": "Explicit legacy compatibility mode",
            })

        # ── FixTracking: compare against previous review ─────────
        try:
            with GitHubClient(
                settings.github_token, timeout=settings.request_timeout_seconds,
            ) as gh:
                comments = gh.get_issue_comments(repo, pr_number)
                prev_summary = None
                for c in comments:
                    if (
                        c.get("user", {}).get("login") == "github-actions[bot]"
                        and "<!-- ai-pr-review-bot -->" in (c.get("body") or "")
                    ):
                        prev_summary = c["body"]
                        break

                if prev_summary:
                    from src.reviewer.fix_tracker import build_fix_tracking
                    report.fix_tracking = build_fix_tracking(
                        report.suggestions, prev_summary,
                    )
                    console.print(
                        f"[dim]FixTracking: {len(report.fix_tracking)} "
                        f"previous suggestion(s) tracked[/dim]"
                    )
        except Exception as exc:
            console.print(f"[dim]FixTracking skipped: {exc}[/dim]")

        # After report generation, write an Actions step summary with any notable failures/warnings
        try:
            from src.utils.actions import write_step_summary
            summary_lines: list[str] = []
            if getattr(report, 'ai_failure_reason', None):
                summary_lines.append('## AI Review - Failure (fallback to rule-only)')
                summary_lines.append('**Reason:** ' + str(report.ai_failure_reason))
            if getattr(report, 'analysis_warnings', None):
                summary_lines.append('\n## Analysis Warnings')
                for w in (report.analysis_warnings or [])[:10]:
                    summary_lines.append('- ' + str(w))
            if getattr(report, 'context_truncated', False):
                summary_lines.append('\n**Context truncated:** yes')
            if getattr(report, 'skipped_context_files', None):
                skipped = getattr(report, 'skipped_context_files') or []
                if skipped:
                    names = ', '.join(s.file_path for s in skipped[:10])
                    summary_lines.append('\n**Skipped files:** ' + names)
            summary_lines.append('\n**AI used:** ' + ('yes' if getattr(report, 'used_ai', False) else 'no'))
            if summary_lines:
                write_step_summary('\n'.join(summary_lines) + '\n')
        except Exception as exc:
            _warn_step_summary_failure(report, exc)

        if report.ai_failure_reason:
            console.print(
                f"[yellow]AI review skipped: {report.ai_failure_reason}[/yellow]"
            )
        if report.analysis_warnings:
            for warning in report.analysis_warnings:
                console.print(f"[dim]{warning}[/dim]")

        content = (
            render_json(report)
            if report_format.lower() == "json"
            else render_markdown(report, language=language.value)
        )
        if output:
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(content, encoding="utf-8")
            console.print(f"[green]Report written to[/green] {output}")
            # Stage 16: also write JSON sidecar for CI review-comment automation.
            json_path = output.with_suffix(".json")
            json_path.write_text(render_json(report), encoding="utf-8")
            console.print(f"[green]JSON sidecar written to[/green] {json_path}")
        else:
            console.print(content)
    except Exception as exc:
        # Catch unexpected runtime errors during analysis and produce a diagnostic report.
        console.print(f"[red]Analysis runtime error: {exc}[/red]")
        detail = f"Unexpected runtime error during analysis: {exc}"
        parts = ["# Analysis Failed", "", "An unexpected error occurred during analysis.", ""]
        parts.append(f"Error: {exc}")
        parts.append("")
        parts.append("This likely indicates the PR modified the review tool code. Please inspect changes.")
        content = "\n".join(parts)
        _write_failure_report(
            output,
            repo=repo,
            pr_number=pr_number if pr is None else pr.number,
            title=pr.title if pr else "Analysis Failed",
            detail=detail,
            markdown=content,
        )
        # Write runtime analysis failure to Actions step summary
        try:
            from src.utils.actions import write_step_summary
            summary = (
                f"**Reason:** Unexpected runtime error during analysis\n\n```\n{exc}\n```\n"
                f"**PR:** {repo}#{pr_number}\n"
            )
            write_step_summary(summary)
        except Exception as exc:
            _warn_step_summary_failure(None, exc)
        # Do not fail CI.
        raise typer.Exit(code=0)


@commands_app.command("install")
def install_workflow(
    repo: str = typer.Argument(..., help="Target repo (OWNER/REPO or GitHub URL)."),
    language: str = typer.Option("auto", "--language", help="Review language: auto, zh, or en."),
    post_inline: bool = typer.Option(False, "--post-inline", help="Enable inline review comments."),
    max_suggestions: int = typer.Option(20, "--max-suggestions", help="Max suggestions per PR."),
    reviewer_ref: str | None = typer.Option(
        None, "--reviewer-ref", help="Pin specific ai-pr-review commit SHA/tag (default: latest main)."
    ),
    direct: bool = typer.Option(False, "--direct", help="Commit directly to default branch instead of opening a PR."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Print workflow YAML without modifying the repo."),
    no_secrets: bool = typer.Option(False, "--no-secrets", help="Skip forwarding OPENAI_* env vars to repo secrets."),
) -> None:
    """One-command install of ai-pr-review GitHub Actions into another repository."""
    from src.cli.install import InstallError, install_to_repo

    try:
        result = install_to_repo(
            repo,
            reviewer_ref=reviewer_ref,
            language=language,
            post_inline=post_inline,
            max_suggestions=max_suggestions,
            direct=direct,
            dry_run=dry_run,
            set_secrets=not no_secrets,
        )
    except InstallError as exc:
        console.print(f"[red]Install failed:[/red] {exc}")
        raise typer.Exit(code=2) from exc

    if result.mode == "dry_run":
        console.print(f"[bold]Dry run for {result.repo}[/bold] (pinned @{result.reviewer_ref[:12]})")
        console.print(f"Target file: {result.workflow_path}\n")
        console.print(result.workflow_yaml, markup=False, soft_wrap=True)
        return

    console.print(f"[green]Installed[/green] {result.workflow_path} in [bold]{result.repo}[/bold] (@{result.reviewer_ref[:12]})")
    if result.pr_url:
        console.print(f"PR: {result.pr_url}")
    if result.secrets_configured:
        console.print(f"Secrets configured: {', '.join(result.secrets_configured)}")
    for warning in result.warnings:
        console.print(f"[yellow]Note:[/yellow] {warning}")


_SUBCOMMANDS = frozenset({"local", "pr", "install"})


def main(argv: list[str] | None = None) -> None:
    """Dispatch `local`/`pr` subcommands while keeping `OWNER/REPO PR_NUMBER` intact."""
    import sys

    args = sys.argv[1:] if argv is None else list(argv)
    if args and args[0] in _SUBCOMMANDS:
        commands_app(args=args)
    else:
        app(args=args)


if __name__ == "__main__":
    main()
