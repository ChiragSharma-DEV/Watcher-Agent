"""Project context collection for Antigravity planning and review.

Collects a bounded, secret-redacted snapshot of the target project:
- directory structure
- key configuration / documentation files
- relevant source and test files
- git branch/status/diff
- detected stack and test/build commands
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from typing import Any, Sequence

from .safe_commands import (
    detect_build_command,
    detect_test_command,
    intent_to_add_untracked,
    redact_secrets,
    truncate,
)

SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "env",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    ".nox",
    ".next",
    ".nuxt",
    "dist",
    "build",
    "target",
    "coverage",
    ".idea",
    ".vscode",
    ".watcher",
    "watcher_artifacts",
}

KEY_BASENAMES = {
    "readme.md",
    "readme",
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "requirements.txt",
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "tsconfig.json",
    "go.mod",
    "cargo.toml",
    "pom.xml",
    "build.gradle",
    "dockerfile",
    "docker-compose.yml",
    "docker-compose.yaml",
    "makefile",
    ".env.example",
}

SOURCE_EXTENSIONS = {
    ".py",
    ".js",
    ".jsx",
    ".ts",
    ".tsx",
    ".go",
    ".rs",
    ".java",
    ".kt",
    ".cs",
    ".rb",
    ".php",
    ".c",
    ".cc",
    ".cpp",
    ".h",
    ".hpp",
    ".swift",
    ".dart",
    ".sql",
    ".vue",
    ".svelte",
    ".html",
    ".css",
}
TEST_MARKERS = ("test_", "_test.", ".test.", ".spec.", "tests/", "spec/")

# Files the user explicitly names in the task (for example an audit document)
# must be included even when their extension is not normally collected.
REFERENCED_FILE_RE = re.compile(
    r"([\w][\w./\\-]*\.(?:md|markdown|rst|txt|py|pyi|ts|tsx|js|jsx|mjs|cjs|"
    r"json|ya?ml|toml|sql|java|kt|go|rs|rb|php|cs|c|cc|cpp|h|hpp|html|css|"
    r"scss|vue|svelte|sh|ps1|bat))",
    re.IGNORECASE,
)
_OUTLINE_RE = re.compile(
    r"^\s{0,4}(?:#{1,4}\s+.+|[-*+]\s*\[[ xX]\]\s*.+|"
    r"[-*+]\s*(?:phase|patch|action|status|done|missing|todo|fixme|"
    r"complete|pending|verified|remaining)\b.+)$",
    re.IGNORECASE,
)
REFERENCED_FILE_HEAD_CHARS = 12000
REFERENCED_OUTLINE_CHARS = 6000



@dataclass
class ProjectContext:
    """A bounded snapshot of the target project."""

    root: str
    task: str
    tree: list[str] = field(default_factory=list)
    key_files: dict[str, str] = field(default_factory=dict)
    test_files: list[str] = field(default_factory=list)
    source_files: list[str] = field(default_factory=list)
    git_branch: str = ""
    git_status: str = ""
    git_diff: str = ""
    is_git_repo: bool = False
    stack: list[str] = field(default_factory=list)
    test_command: list[str] | None = None
    build_command: list[str] | None = None
    total_files: int = 0
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "root": self.root,
            "task": self.task,
            "tree": self.tree,
            "key_files": self.key_files,
            "test_files": self.test_files,
            "source_files": self.source_files,
            "git_branch": self.git_branch,
            "git_status": self.git_status,
            "git_diff": self.git_diff,
            "is_git_repo": self.is_git_repo,
            "stack": self.stack,
            "test_command": self.test_command,
            "build_command": self.build_command,
            "total_files": self.total_files,
            "notes": self.notes,
        }

    def to_prompt(self, max_chars: int = 22000) -> str:
        """Render the context as a bounded, redacted prompt section.

        The most important content (task-referenced/key files) is placed
        before the directory tree and git diff so truncation keeps it.
        """
        payload = {
            "project_root": self.root,
            "is_git_repo": self.is_git_repo,
            "git_branch": self.git_branch,
            "git_status": self.git_status,
            "detected_stack": self.stack,
            "test_command": self.test_command,
            "build_command": self.build_command,
            "notes": self.notes,
            "key_files": self.key_files,
            "test_files": self.test_files,
            "source_files": self.source_files,
            "git_diff": self.git_diff,
            "directory_tree": self.tree[:150],
        }
        text = redact_secrets(
            json.dumps(payload, indent=2, sort_keys=False, ensure_ascii=False)
        )
        return truncate(text, max_chars)


def _run_git(root: str, args: list[str]) -> tuple[str, int]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=root,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        return proc.stdout or "", proc.returncode
    except (OSError, subprocess.SubprocessError):
        return "", -1


def _safe_read(path: str, limit: int = 6000) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return truncate(redact_secrets(handle.read()), limit)
    except OSError:
        return ""


def _walk(root: str, max_entries: int = 400, max_depth: int = 4) -> list[str]:
    entries: list[str] = []
    root = os.path.abspath(root)
    for current, dirs, files in os.walk(root):
        depth = os.path.relpath(current, root).count(os.sep)
        dirs[:] = sorted(
            d for d in dirs if d.lower() not in SKIP_DIRS and not d.startswith(".git")
        )
        if depth >= max_depth:
            dirs[:] = []
        for name in sorted(files):
            rel = os.path.relpath(os.path.join(current, name), root).replace("\\", "/")
            entries.append(rel)
            if len(entries) >= max_entries:
                return entries
    return entries


def _task_referenced_paths(task: str, entries: Sequence[str]) -> list[str]:
    """Find files explicitly named in the task and present in the project."""
    lowered = {entry.lower(): entry for entry in entries}
    by_basename: dict[str, list[str]] = {}
    for entry in entries:
        by_basename.setdefault(os.path.basename(entry).lower(), []).append(entry)

    found: list[str] = []
    seen: set[str] = set()
    for match in REFERENCED_FILE_RE.finditer(task or ""):
        token = match.group(1).replace("\\", "/").lstrip("./")
        candidate = lowered.get(token.lower())
        if candidate is None:
            matches = by_basename.get(os.path.basename(token).lower(), [])
            if matches:
                candidate = min(matches, key=len)
        if candidate and candidate.lower() not in seen:
            seen.add(candidate.lower())
            found.append(candidate)
    return found


def _document_outline(path: str, max_chars: int = REFERENCED_OUTLINE_CHARS) -> str:
    """Extract headings and status/checklist lines from a long document."""
    lines: list[str] = []
    used = 0
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                stripped = line.rstrip()
                if not stripped or not _OUTLINE_RE.match(stripped):
                    continue
                lines.append(stripped)
                used += len(stripped) + 1
                if used >= max_chars:
                    break
    except OSError:
        return ""
    return truncate("\n".join(lines), max_chars)


def _read_referenced_file(
    root: str,
    rel: str,
    head_chars: int = REFERENCED_FILE_HEAD_CHARS,
) -> str:
    """Read a task-referenced file, adding an outline for large documents."""
    path = os.path.join(root, rel)
    text = _safe_read(path, head_chars)
    try:
        size = os.path.getsize(path)
    except OSError:
        size = 0
    if size <= head_chars or not rel.lower().endswith((".md", ".markdown", ".rst")):
        return text
    outline = _document_outline(path)
    if not outline:
        return text
    return (
        text
        + "\n\n--- DOCUMENT OUTLINE (headings and status lines beyond excerpt) ---\n"
        + outline
    )


def collect_context(
    project_root: str,
    task: str,
    max_key_files: int = 8,
    max_source_files: int = 20,
    max_file_chars: int = 6000,
) -> ProjectContext:
    """Collect a bounded project snapshot for Antigravity."""
    root = os.path.abspath(os.path.expanduser(project_root))
    if not os.path.isdir(root):
        raise NotADirectoryError(f"Target project directory does not exist: {root}")

    ctx = ProjectContext(root=root, task=task)
    entries = _walk(root)
    ctx.tree = entries
    ctx.total_files = len(entries)

    is_repo_out, repo_code = _run_git(root, ["rev-parse", "--is-inside-work-tree"])
    ctx.is_git_repo = repo_code == 0 and is_repo_out.strip() == "true"

    if ctx.is_git_repo:
        ctx.git_branch, _ = _run_git(root, ["rev-parse", "--abbrev-ref", "HEAD"])
        ctx.git_branch = ctx.git_branch.strip()
        status, _ = _run_git(root, ["status", "--short"])
        ctx.git_status = truncate(redact_secrets(status), 4000)
        diff, _ = _run_git(root, ["diff", "HEAD"])
        ctx.git_diff = truncate(redact_secrets(diff), 12000)
        if any(
            name.endswith((".py", ".js", ".ts", ".go", ".rs", ".java"))
            for name in entries
        ):
            intent_to_add_untracked(root)
            diff, _ = _run_git(root, ["diff", "HEAD"])
            ctx.git_diff = truncate(redact_secrets(diff), 12000)
    else:
        ctx.notes.append(
            "Target project is not a git repository; git-based diff evidence "
            "will be reported as NOT VERIFIED."
        )

    low_task = task.lower()
    task_tokens = {
        token
        for token in re.findall(r"[a-zA-Z0-9_]{3,}", low_task)
        if token
        not in {
            "the",
            "and",
            "for",
            "with",
            "add",
            "implement",
            "create",
            "make",
            "this",
            "that",
            "real",
        }
    }

    key_names: list[str] = []
    source_names: list[str] = []
    test_names: list[str] = []
    for rel in entries:
        lower = rel.lower()
        base = os.path.basename(lower)
        ext = os.path.splitext(lower)[1]
        if base in KEY_BASENAMES:
            key_names.append(rel)
        if any(marker in lower for marker in TEST_MARKERS):
            test_names.append(rel)
        elif ext in SOURCE_EXTENSIONS:
            source_names.append(rel)

    # Prefer source files relevant to the task, then remaining source files.
    def relevance(rel: str) -> tuple[int, int]:
        lower = rel.lower()
        score = sum(1 for token in task_tokens if token in lower)
        return (-score, len(rel))

    source_names.sort(key=relevance)
    test_names.sort(key=relevance)
    key_names.sort(key=lambda r: (os.path.basename(r.lower()) not in KEY_BASENAMES, len(r)))

    # Task-referenced files take priority over generic key/source files; this
    # is what makes tasks like "verify PROJECT_PRODUCTION_AUDIT.md" possible.
    referenced = _task_referenced_paths(task, entries)
    for rel in referenced:
        ctx.key_files[rel] = _read_referenced_file(root, rel)
    if referenced:
        ctx.notes.append(
            "Task-referenced file(s) included in context: " + ", ".join(referenced)
        )

    for rel in key_names[:max_key_files]:
        ctx.key_files.setdefault(rel, _safe_read(os.path.join(root, rel), max_file_chars))
    for rel in source_names[:max_source_files]:
        ctx.key_files.setdefault(rel, _safe_read(os.path.join(root, rel), max_file_chars))
    for rel in test_names[:max_source_files]:
        ctx.key_files.setdefault(rel, _safe_read(os.path.join(root, rel), max_file_chars))

    ctx.source_files = source_names[:max_source_files]
    ctx.test_files = test_names[:max_source_files]

    # Stack detection.
    stack: set[str] = set()
    joined = " ".join(entries).lower()
    if "pyproject.toml" in joined or "requirements.txt" in joined or ".py" in joined:
        stack.add("python")
    if "package.json" in joined:
        stack.add("node")
    if "tsconfig.json" in joined:
        stack.add("typescript")
    if "go.mod" in joined:
        stack.add("go")
    if "cargo.toml" in joined:
        stack.add("rust")
    if "pom.xml" in joined or "build.gradle" in joined:
        stack.add("java")
    if "dockerfile" in joined:
        stack.add("docker")
    ctx.stack = sorted(stack)

    ctx.test_command = detect_test_command(root)
    ctx.build_command = detect_build_command(root)
    if not ctx.test_command:
        ctx.notes.append("No test command could be detected for the project.")
    return ctx
