"""Repository master agent: incremental repo_map.json and doc_index.json maintenance."""
from __future__ import annotations

import ast
import hashlib
import json
import re
import subprocess
from pathlib import Path

from src.analyzer.context_builder import count_tokens, truncate_to_token_budget
from src.doc_drift.models import DocIndex, DocReference, RepoMap, RepoModuleSummary

_IGNORED_DIRS = {
    ".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", "dist", "build", "coverage", ".ai-review",
    "reports", ".pre-commit-home", "vscode-extension",
}
_SOURCE_EXTS = {
    ".py": "python",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
}
_DOC_EXCLUDE_PREFIXES = ("docs/archive/", "reports/", "node_modules/", ".git/")
_DOC_EXCLUDE_NAMES = {"CHANGELOG.md", "LICENSE.md", "CODE_OF_CONDUCT.md"}

# Patterns for deterministic contract extraction
_CLI_FLAG_RE = re.compile(r"(?<![A-Za-z0-9_])(--[a-z][a-z0-9-]{2,})\b")
_ENV_KEY_RE = re.compile(r"\b([A-Z][A-Z0-9]+_[A-Z0-9_]{2,})\b")
_PY_ROUTE_RE = re.compile(
    r"@\w+\.(?:get|post|put|delete|patch|api_route)\(\s*['\"](/[^'\"]+)['\"]"
)
_TS_EXPORT_FN_RE = re.compile(
    r"^\s*export\s+(?:default\s+)?(?:async\s+)?(?:function|class|interface|type|const|let|enum)\s+([A-Za-z_][A-Za-z0-9_]*)",
    re.MULTILINE,
)
_MCP_TOOL_RE = re.compile(
    r"""(?:server\.tool|registerTool)\(\s*['"]([a-z][a-z0-9_]{3,})['"]"""
    r"""|\bname\s*:\s*['"]([a-z][a-z0-9_]{3,})['"]""",
)
_TS_ENV_RE = re.compile(r"process\.env\.([A-Z][A-Z0-9_]{3,})")
_TS_ROUTE_RE = re.compile(
    r"""\b(?:app|router)\.(?:get|post|put|delete|patch)\(\s*['"](/[^'"]+)['"]"""
)

# Patterns for Markdown documentation reference extraction
_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_MD_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)#\s]+)(?:#[^)\s]*)?\)")
_BACKTICK_RE = re.compile(r"`([^`\n]{2,120})`")
_PATH_LIKE_RE = re.compile(
    r"^(?:\./)?([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\.[A-Za-z][A-Za-z0-9]{0,6}|"
    r"(?:src|scripts|docs|tests|plugin|tools|config)/[A-Za-z0-9_./-]+)$"
)
_KNOWN_FILE_EXTS = {
    ".py", ".pyi", ".md", ".mdx", ".rst", ".txt", ".json", ".yaml", ".yml",
    ".toml", ".ini", ".cfg", ".sh", ".bash", ".zsh", ".ps1", ".ts", ".tsx",
    ".js", ".jsx", ".mjs", ".cjs", ".go", ".rs", ".c", ".cc", ".cpp", ".h",
    ".hpp", ".cu", ".cuh", ".java", ".kt", ".swift", ".rb", ".php", ".sql",
    ".html", ".css", ".scss", ".xml", ".csv", ".env", ".proto", ".dockerfile",
}
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{3,}$")
_DOC_ROUTE_RE = re.compile(r"(?<![A-Za-z0-9_])(/(?:api|v[0-9]+)/[A-Za-z0-9_/{}-]+)")

_COMMON_STOP_SYMBOLS = {
    "true", "false", "null", "none", "main", "init", "test", "tests", "name",
    "path", "file", "files", "data", "type", "value", "error", "status", "result",
    "config", "options", "index", "model", "models", "client", "server", "default",
    "return", "async", "await", "import", "export", "const", "class", "function",
    "string", "number", "boolean", "object", "array", "record", "list", "dict",
    "json", "yaml", "markdown", "python", "node", "bash", "shell", "output",
    "input", "title", "body", "line", "lines", "summary", "report", "review",
    "build", "start", "stop", "check", "update", "create", "delete", "read",
    "write", "parse", "render", "format", "load", "save", "count", "score",
    "version", "schema", "context", "budget", "token", "tokens", "prompt",
}
_GENERIC_CLI_FLAGS = {
    "--help", "--version", "--quiet", "--verbose", "--debug", "--force",
    "--all", "--json", "--yaml", "--check", "--fix", "--dry-run", "--yes",
    "--save", "--save-dev", "--global", "--no-verify", "--stat", "--oneline",
}


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:16]


def _git_output(repo_root: Path, *args: str) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), *args],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return proc.stdout.strip() if proc.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def _iter_repo_files(repo_root: Path) -> list[str]:
    """List repository files deterministically (uses git ls-files when available)."""
    listed = _git_output(repo_root, "ls-files")
    if listed is not None:
        paths = []
        for raw in listed.splitlines():
            rel = raw.strip()
            if not rel:
                continue
            parts = Path(rel).parts
            if any(part in _IGNORED_DIRS for part in parts):
                continue
            if (repo_root / rel).is_file():
                paths.append(rel)
        return sorted(set(paths))

    paths = []
    for path in repo_root.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(repo_root).as_posix()
        if any(part in _IGNORED_DIRS for part in path.relative_to(repo_root).parts):
            continue
        paths.append(rel)
    return sorted(paths)


def _changed_files_between(repo_root: Path, base_sha: str, head_sha: str) -> set[str] | None:
    if not base_sha or not head_sha or base_sha == head_sha:
        return set() if base_sha == head_sha and base_sha else None
    out = _git_output(repo_root, "diff", "--name-only", base_sha, head_sha)
    if out is None:
        return None
    return {line.strip() for line in out.splitlines() if line.strip()}


def _format_py_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    args = node.args
    parts: list[str] = []
    positional = [*args.posonlyargs, *args.args]
    num_defaults = len(args.defaults)
    default_offset = len(positional) - num_defaults
    for i, arg in enumerate(positional):
        if i >= default_offset:
            default_node = args.defaults[i - default_offset]
            parts.append(f"{arg.arg}={ast.unparse(default_node)}")
        else:
            parts.append(arg.arg)
    if args.vararg:
        parts.append(f"*{args.vararg.arg}")
    for arg, default_node in zip(args.kwonlyargs, args.kw_defaults):
        if default_node is not None:
            parts.append(f"{arg.arg}={ast.unparse(default_node)}")
        else:
            parts.append(arg.arg)
    if args.kwarg:
        parts.append(f"**{args.kwarg.arg}")
    return f"({', '.join(parts)})"


def extract_module_summary(rel_path: str, text: str) -> RepoModuleSummary | None:
    """Deterministically extract public contracts from a single source file."""
    suffix = Path(rel_path).suffix.lower()
    language = _SOURCE_EXTS.get(suffix)
    if language is None:
        return None

    exports: list[str] = []
    export_signatures: dict[str, str] = {}
    cli_flags: set[str] = set()
    config_keys: set[str] = set()
    api_routes: set[str] = set()

    if language == "python":
        try:
            tree = ast.parse(text)
        except SyntaxError:
            tree = None
        if tree is not None:
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if not node.name.startswith("_"):
                        exports.append(node.name)
                        export_signatures[node.name] = _format_py_signature(node)
                elif isinstance(node, ast.ClassDef) and not node.name.startswith("_"):
                    exports.append(node.name)
                    # Capture Pydantic/Settings fields as config keys if class looks like Settings/Config
                    if "setting" in node.name.lower() or "config" in node.name.lower():
                        for child in node.body:
                            if isinstance(child, ast.AnnAssign) and isinstance(child.target, ast.Name):
                                if not child.target.id.startswith("_"):
                                    config_keys.add(child.target.id)
                                    config_keys.add(child.target.id.upper())
                elif isinstance(node, ast.Assign):
                    for target in node.targets:
                        if (
                            isinstance(target, ast.Name)
                            and target.id == "__all__"
                            and isinstance(node.value, (ast.List, ast.Tuple))
                        ):
                            for elt in node.value.elts:
                                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                                    exports.append(elt.value)
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    val = node.value
                    if val.startswith("--") and _CLI_FLAG_RE.fullmatch(val):
                        cli_flags.add(val)
                elif isinstance(node, ast.Call):
                    # os.getenv("KEY") / os.environ.get("KEY")
                    if (
                        isinstance(node.func, ast.Attribute)
                        and node.func.attr in {"getenv", "get"}
                        and node.args
                        and isinstance(node.args[0], ast.Constant)
                        and isinstance(node.args[0].value, str)
                        and _ENV_KEY_RE.fullmatch(node.args[0].value)
                    ):
                        config_keys.add(node.args[0].value)
        api_routes.update(_PY_ROUTE_RE.findall(text))
    else:
        # TypeScript / JavaScript
        for match in _TS_EXPORT_FN_RE.finditer(text):
            name = match.group(1)
            if name not in exports:
                exports.append(name)
        for match in _MCP_TOOL_RE.finditer(text):
            tool_name = match.group(1) or match.group(2)
            if tool_name and "_" in tool_name and tool_name not in exports:
                exports.append(tool_name)
        for flag in _CLI_FLAG_RE.findall(text):
            if flag not in _GENERIC_CLI_FLAGS:
                cli_flags.add(flag)
        config_keys.update(_TS_ENV_RE.findall(text))
        api_routes.update(_TS_ROUTE_RE.findall(text))

    return RepoModuleSummary(
        path=rel_path,
        language=language,
        exports=sorted(set(exports)),
        export_signatures=export_signatures,
        cli_flags=sorted(cli_flags - _GENERIC_CLI_FLAGS),
        config_keys=sorted(config_keys),
        api_routes=sorted(api_routes),
    )


def render_compact_repo_map(repo_map: RepoMap, max_tokens: int = 1800) -> str:
    """Render a compact ~1-2k token summary of module boundaries and public contracts."""
    lines = [
        f"# Repo Map ({repo_map.commit_sha[:12] or 'working-tree'}) — {len(repo_map.modules)} modules",
    ]
    for path in sorted(repo_map.modules):
        mod = repo_map.modules[path]
        parts: list[str] = []
        if mod.exports:
            shown = ", ".join(mod.exports[:8])
            if len(mod.exports) > 8:
                shown += f" (+{len(mod.exports) - 8})"
            parts.append(f"exports=[{shown}]")
        if mod.cli_flags:
            parts.append(f"flags=[{', '.join(mod.cli_flags[:6])}]")
        if mod.config_keys:
            parts.append(f"cfg=[{', '.join(mod.config_keys[:6])}]")
        if mod.api_routes:
            parts.append(f"routes=[{', '.join(mod.api_routes[:4])}]")
        if parts:
            lines.append(f"- {path}: " + "; ".join(parts))
    rendered, _, _ = truncate_to_token_budget("\n".join(lines), max_tokens)
    return rendered


def build_or_update_repo_map(
    repo_root: Path,
    *,
    commit_sha: str | None = None,
    existing: RepoMap | None = None,
) -> tuple[RepoMap, dict]:
    """Build or incrementally update `.ai-review/repo_map.json`."""
    resolved_sha = commit_sha or _git_output(repo_root, "rev-parse", "HEAD") or ""
    all_paths = _iter_repo_files(repo_root)
    source_paths = [p for p in all_paths if Path(p).suffix.lower() in _SOURCE_EXTS]
    source_set = set(source_paths)

    git_changed = (
        _changed_files_between(repo_root, existing.commit_sha, resolved_sha)
        if existing and existing.commit_sha and resolved_sha
        else None
    )

    modules: dict[str, RepoModuleSummary] = {}
    file_hashes: dict[str, str] = {}
    reparsed = 0
    reused = 0

    for rel in source_paths:
        if (
            existing is not None
            and git_changed is not None
            and rel not in git_changed
            and rel in existing.file_hashes
        ):
            file_hashes[rel] = existing.file_hashes[rel]
            if rel in existing.modules:
                modules[rel] = existing.modules[rel]
            reused += 1
            continue

        try:
            text = (repo_root / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        digest = _sha256_text(text)
        if (
            existing is not None
            and existing.file_hashes.get(rel) == digest
            and rel in existing.file_hashes
        ):
            file_hashes[rel] = digest
            if rel in existing.modules:
                modules[rel] = existing.modules[rel]
            reused += 1
            continue

        summary = extract_module_summary(rel, text)
        file_hashes[rel] = digest
        if summary is not None and (
            summary.exports or summary.cli_flags or summary.config_keys or summary.api_routes
        ):
            modules[rel] = summary
        reparsed += 1

    # Drop removed files automatically since we iterate `source_paths`
    removed = (
        len(set(existing.file_hashes) - source_set) if existing is not None else 0
    )

    repo_map = RepoMap(
        commit_sha=resolved_sha,
        base_commit_sha=existing.commit_sha if existing else "",
        file_hashes=file_hashes,
        all_paths=all_paths,
        modules=modules,
    )
    repo_map.estimated_tokens = count_tokens(render_compact_repo_map(repo_map))
    stats = {
        "mode": "incremental" if existing is not None else "full",
        "files_reparsed": reparsed,
        "files_reused": reused,
        "files_removed": removed,
        "modules_indexed": len(modules),
        "compact_tokens": repo_map.estimated_tokens,
    }
    return repo_map, stats


def _is_indexed_doc(rel: str) -> bool:
    if not rel.lower().endswith(".md"):
        return False
    if any(rel.startswith(prefix) for prefix in _DOC_EXCLUDE_PREFIXES):
        return False
    if Path(rel).name in _DOC_EXCLUDE_NAMES:
        return False
    return True


def _normalize_doc_path_ref(raw: str, doc_rel: str) -> str | None:
    cleaned = raw.strip().strip("'\"")
    if not cleaned or cleaned.startswith(("http://", "https://", "mailto:", "#")):
        return None
    if cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if cleaned.startswith("../"):
        # Resolve relative to doc parent when possible
        parent = Path(doc_rel).parent
        try:
            resolved = (parent / cleaned).as_posix()
            parts: list[str] = []
            for part in resolved.split("/"):
                if part in ("", "."):
                    continue
                if part == "..":
                    if not parts:
                        return None
                    parts.pop()
                else:
                    parts.append(part)
            cleaned = "/".join(parts)
        except ValueError:
            return None
    cleaned = cleaned.rstrip("/")
    if not cleaned or " " in cleaned or "*" in cleaned:
        return None
    if _PATH_LIKE_RE.match(cleaned):
        suffix = Path(cleaned).suffix.lower()
        # Reject model IDs / dotted identifiers (e.g. Qwen/Qwen3-ASR-1.7B, foo/bar-v1.5)
        if suffix and suffix not in _KNOWN_FILE_EXTS:
            return None
        return cleaned
    return None


def _extract_doc_references(
    doc_rel: str,
    text: str,
    known_symbols: set[str],
    known_config_keys: set[str],
) -> list[DocReference]:
    refs: list[DocReference] = []
    seen_line_keys: set[tuple[int, str, str]] = set()
    heading = Path(doc_rel).name
    in_fence = False

    def add_ref(line_no: int, kind: str, value: str, line_text: str) -> None:
        key = (line_no, kind, value)
        if key in seen_line_keys:
            return
        seen_line_keys.add(key)
        refs.append(
            DocReference(
                doc_path=doc_rel,
                line=line_no,
                section_heading=heading,
                kind=kind,  # type: ignore[arg-type]
                value=value,
                line_text=line_text.strip()[:200],
            )
        )

    for line_no, raw_line in enumerate(text.splitlines(), 1):
        stripped = raw_line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if not in_fence:
            h_match = _MD_HEADING_RE.match(stripped)
            if h_match:
                heading = h_match.group(2).strip()
                continue

        # 1) Markdown links -> file_path
        if not in_fence:
            for link_target in _MD_LINK_RE.findall(raw_line):
                norm = _normalize_doc_path_ref(link_target, doc_rel)
                if norm:
                    add_ref(line_no, "file_path", norm, raw_line)

        # 2) Backticked tokens -> file_path / cli_flag / config_key / symbol
        for token in _BACKTICK_RE.findall(raw_line):
            tok = token.strip()
            norm_path = _normalize_doc_path_ref(tok, doc_rel)
            if norm_path:
                add_ref(line_no, "file_path", norm_path, raw_line)
                continue
            for flag in _CLI_FLAG_RE.findall(tok):
                if flag not in _GENERIC_CLI_FLAGS:
                    add_ref(line_no, "cli_flag", flag, raw_line)
            if tok in known_config_keys or _ENV_KEY_RE.fullmatch(tok):
                add_ref(line_no, "config_key", tok, raw_line)
                continue
            base_ident = tok.split("(", 1)[0].strip()
            if _IDENT_RE.fullmatch(base_ident) and base_ident.lower() not in _COMMON_STOP_SYMBOLS:
                if base_ident in known_symbols or ("_" in base_ident and base_ident.islower()):
                    add_ref(line_no, "symbol", base_ident, raw_line)

        # 3) CLI flags & env keys & API routes inside fenced code blocks or plain text
        for flag in _CLI_FLAG_RE.findall(raw_line):
            if flag not in _GENERIC_CLI_FLAGS:
                add_ref(line_no, "cli_flag", flag, raw_line)
        for env_key in _ENV_KEY_RE.findall(raw_line):
            if env_key in known_config_keys:
                add_ref(line_no, "config_key", env_key, raw_line)
        for route in _DOC_ROUTE_RE.findall(raw_line):
            add_ref(line_no, "api_route", route, raw_line)

    return refs


def build_or_update_doc_index(
    repo_root: Path,
    repo_map: RepoMap,
    *,
    commit_sha: str | None = None,
    existing: DocIndex | None = None,
) -> tuple[DocIndex, dict]:
    """Build or incrementally update `.ai-review/doc_index.json`."""
    resolved_sha = commit_sha or repo_map.commit_sha or _git_output(repo_root, "rev-parse", "HEAD") or ""
    all_paths = repo_map.all_paths or _iter_repo_files(repo_root)
    doc_paths = [p for p in all_paths if _is_indexed_doc(p)]

    known_symbols = {
        sym for mod in repo_map.modules.values() for sym in mod.exports
        if len(sym) >= 4 and sym.lower() not in _COMMON_STOP_SYMBOLS
    }
    known_config_keys = {
        key for mod in repo_map.modules.values() for key in mod.config_keys
    }

    existing_by_doc: dict[str, list[DocReference]] = {}
    if existing is not None:
        for ref in existing.references:
            existing_by_doc.setdefault(ref.doc_path, []).append(ref)

    file_hashes: dict[str, str] = {}
    references: list[DocReference] = []
    reparsed = 0
    reused = 0

    for doc_rel in doc_paths:
        try:
            text = (repo_root / doc_rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        digest = _sha256_text(text)
        file_hashes[doc_rel] = digest
        if existing is not None and existing.file_hashes.get(doc_rel) == digest:
            references.extend(existing_by_doc.get(doc_rel, ()))
            reused += 1
            continue
        references.extend(_extract_doc_references(doc_rel, text, known_symbols, known_config_keys))
        reparsed += 1

    index = DocIndex(
        commit_sha=resolved_sha,
        file_hashes=file_hashes,
        doc_paths=doc_paths,
        references=references,
    )
    stats = {
        "mode": "incremental" if existing is not None else "full",
        "docs_indexed": len(doc_paths),
        "docs_reparsed": reparsed,
        "docs_reused": reused,
        "references_total": len(references),
    }
    return index, stats


def save_state(repo_root: Path, repo_map: RepoMap, doc_index: DocIndex) -> tuple[Path, Path]:
    state_dir = repo_root / ".ai-review"
    state_dir.mkdir(parents=True, exist_ok=True)
    repo_map_path = state_dir / "repo_map.json"
    doc_index_path = state_dir / "doc_index.json"
    repo_map_path.write_text(
        json.dumps(repo_map.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    doc_index_path.write_text(
        json.dumps(doc_index.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return repo_map_path, doc_index_path


def load_state(repo_root: Path) -> tuple[RepoMap | None, DocIndex | None]:
    state_dir = repo_root / ".ai-review"
    rm_path = state_dir / "repo_map.json"
    di_path = state_dir / "doc_index.json"
    repo_map = (
        RepoMap.model_validate_json(rm_path.read_text(encoding="utf-8"))
        if rm_path.is_file()
        else None
    )
    doc_index = (
        DocIndex.model_validate_json(di_path.read_text(encoding="utf-8"))
        if di_path.is_file()
        else None
    )
    return repo_map, doc_index
