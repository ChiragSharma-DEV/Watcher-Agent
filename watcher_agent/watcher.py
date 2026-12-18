"""Watcher Agent - independent, evidence-based verification.

The Watcher never trusts Antigravity or OpenCode claims. It collects its own
evidence: git diff, changed files, test execution, optional build execution,
and anti-mock / backend implementation checks. If something cannot be
verified it reports ``NOT VERIFIED`` instead of success.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from typing import Any, Sequence

from .safe_commands import (
    UnsafeCommandError,
    detect_build_command,
    detect_test_command,
    display_command,
    intent_to_add_untracked,
    is_generated_path,
    is_opencode_internal_path,
    redact_secrets,
    resolve_executable_args,
    split_command,
    truncate,
    validate_command,
)

FRONTEND_EXTENSIONS = {
    ".html",
    ".css",
    ".scss",
    ".sass",
    ".less",
    ".jsx",
    ".tsx",
    ".vue",
    ".svelte",
}
DOC_EXTENSIONS = {".md", ".rst", ".txt", ".adoc"}
TEST_PATH_RE = re.compile(
    r"(^|/)(tests?|__tests__|spec)/|(^|/)(test_[^/]+|[^/]+_test\.[^/]+|"
    r"[^/]+\.(test|spec)\.[^/]+)$",
    re.IGNORECASE,
)

BACKEND_SIGNAL_RE = re.compile(
    r"\b(api|backend|back-end|database|db|sql|sqlite|postgres(?:ql)?|mysql|"
    r"mongo(?:db)?|redis|orm|persistence|persist(?:ent|ence)?|storage|"
    r"authentication|authorization|auth|login|session|server|endpoint|"
    r"rest|graphql|grpc|microservice|integration|queue|worker)\b",
    re.IGNORECASE,
)

BACKEND_EVIDENCE_RE = re.compile(
    r"(sqlite3|psycopg|sqlalchemy|pymongo|redis|motor|"
    r"CREATE\s+TABLE|INSERT\s+INTO|SELECT\s+.+\s+FROM|UPDATE\s+\w+\s+SET|"
    r"json\.dump|json\.loads?|pickle\.dump|shelve|"
    r"open\s*\([^)]*[\"'](?:w|a|wb|ab|r\+|w\+)[\"']|"
    r"\.write_text\s*\(|\.write_bytes\s*\(|os\.replace\s*\(|"
    r"tempfile\.NamedTemporaryFile|"
    r"fastapi|flask|django|starlette|aiohttp|tornado|"
    r"http\.server|BaseHTTPRequestHandler|uvicorn|gunicorn|"
    r"express|fastify|koa|nest(?:js)?|prisma|mongoose|sequelize|typeorm|"
    r"knex|jsonwebtoken|bcrypt|argon2|passport|express-session|"
    r"fs\.(?:writeFile|appendFile|createWriteStream)|"
    r"next/server|route\.ts|"
    r"net/http|database/sql|gin-gonic|labstack/echo|gorm\.io|"
    r"axum|actix-web|sqlx|diesel|"
    r"springframework|jakarta\.|javax\.persistence|jdbc|hibernate|"
    r"Microsoft\.AspNetCore|Microsoft\.EntityFramework|Microsoft\.Data\.Sqlite|"
    r"hashlib|hmac|jwt\.|secrets\.token|"
    r"\.commit\s*\(|\.execute\s*\()",
    re.IGNORECASE,
)

MOCK_RE = re.compile(
    r"(unittest\.mock|from\s+mock\s+import|MagicMock|Mock\s*\(|"
    r"monkeypatch|mocker\.|jest\.mock|vi\.mock|sinon\.(?:stub|mock|fake)|"
    r"testdouble|@patch\b|patch\s*\()",
    re.IGNORECASE,
)

INCOMPLETE_RE = re.compile(
    r"(NotImplementedError|\bTODO\b|\bFIXME\b|\bPLACEHOLDER\b|"
    r"\bstub\b|\bfake\b|\bdummy\b|not\s+implemented|"
    r"coming\s+soon|hardcoded|in-memory\s+only)",
    re.IGNORECASE,
)

# Added lines that look like documentation/comment/import noise.
NOISE_LINE_RE = re.compile(
    r"^\s*(#|//|/\*|\*|<!--|-->|import\s|from\s|require\s*\(|"
    r"[\{\}\[\]\(\),;]+$|$)"
)

ASSERTION_RE = re.compile(r"^\s*(assert|expect|self\.assert|pytest\.raises|should)\b")
BUILD_VERIFY_TIMEOUT = 600

# Tasks that legitimately deliver documentation (audits, verification reports)
# may produce a docs-only diff. Implementation tasks may not.
DOC_TASK_RE = re.compile(
    r"\b(audit|verif(?:y|ication)|report|document(?:ation)?|readme|"
    r"changelog|write[- ]?up)\b",
    re.IGNORECASE,
)


def git_head_revision(working_directory: str, timeout: int = 30) -> str | None:
    """Return the current ``HEAD`` SHA, or None when it cannot be read."""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=working_directory,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    revision = (proc.stdout or "").strip()
    return revision if proc.returncode == 0 and revision else None


def is_documentation_task(
    task: str, expected_files: Sequence[str] | None = None
) -> bool:
    """Return True when the task is an audit/report task.

    A docs-only diff is only acceptable when the task explicitly asks for
    documentation *and* every planned file is a document. Otherwise the
    normal anti-docs-only rule applies.
    """
    if not task or not DOC_TASK_RE.search(task):
        return False
    files = [str(f) for f in (expected_files or []) if f]
    if not files:
        return True
    return all(
        os.path.splitext(f)[1].lower() in DOC_EXTENSIONS for f in files
    )



@dataclass
class VerificationResult:
    """Result of independent Watcher verification."""

    passed: bool
    status: str = "FAIL"  # PASS | FAIL | NOT VERIFIED
    git_diff: str = ""
    test_output: str = ""
    test_exit_code: int = -1
    files_changed: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    not_verified: list[str] = field(default_factory=list)
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "status": self.status,
            "git_diff": self.git_diff,
            "test_output": self.test_output,
            "test_exit_code": self.test_exit_code,
            "files_changed": self.files_changed,
            "errors": self.errors,
            "warnings": self.warnings,
            "not_verified": self.not_verified,
            "evidence": self.evidence,
        }


class WatcherAgent:
    """Independently verifies the final implementation."""

    def __init__(
        self,
        working_directory: str | None = None,
        test_command: str | Sequence[str] | None = None,
        build_command: str | Sequence[str] | None = None,
        timeout_seconds: int = 300,
        baseline_ref: str | None = None,
    ):
        self.working_directory = os.path.abspath(
            os.path.expanduser(working_directory or os.getcwd())
        )
        self.timeout_seconds = timeout_seconds
        # Diffing against the HEAD captured at orchestration start keeps
        # changes visible even when the coding agent commits its own work.
        self.baseline_ref = baseline_ref
        if test_command is None:
            detected = detect_test_command(self.working_directory)
            self.test_command: list[str] | None = detected
        else:
            self.test_command = split_command(test_command)
        if build_command is None:
            self.build_command: list[str] | None = None
        else:
            self.build_command = split_command(build_command)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def verify(
        self,
        expected_files: list[str] | None = None,
        task: str | None = None,
        require_backend: bool | None = None,
        build_command: str | Sequence[str] | None = None,
        timeout_seconds: int | None = None,
        allow_docs_only: bool = False,
        allow_code_fixes: bool = False,
        task_mode: str | None = None,
    ) -> VerificationResult:
        """Run independent verification and return evidence-backed status."""
        result = VerificationResult(passed=False)
        root = self.working_directory
        if not os.path.isdir(root):
            result.status = "NOT VERIFIED"
            result.errors.append(f"Target project directory does not exist: {root}")
            return result

        timeout = timeout_seconds or self.timeout_seconds
        is_repo, git_notes = self._prepare_git(result)
        if not is_repo:
            result.not_verified.append(
                "Target is not a git repository, so diff-based evidence is unavailable."
            )
            result.errors.extend(git_notes)

        # Diff against the orchestration baseline when available. Using the
        # moving ``HEAD`` would hide work as soon as the coding agent commits.
        baseline = self.baseline_ref or "HEAD"
        result.evidence["baseline_ref"] = baseline

        # Step 1: capture diff and changed files.
        diff = self._run_git(["diff", "--relative", baseline])
        staged = "" if self.baseline_ref else self._run_git(["diff", "--relative", "--cached"])
        untracked = self._run_git(["ls-files", "--others", "--exclude-standard"])
        full_diff = (staged + "\n" + diff).strip()
        result.git_diff = redact_secrets(full_diff)

        changed = set()
        name_sources = [self._run_git(["diff", "--relative", "--name-only", baseline]), untracked]
        if not self.baseline_ref:
            name_sources.append(self._run_git(["diff", "--relative", "--cached", "--name-only"]))
        for block in name_sources:
            for line in block.splitlines():
                name = line.strip()
                if name and not is_generated_path(name):
                    changed.add(name.replace("\\", "/"))
        result.files_changed = sorted(changed)

        # Step 2: expected-file bookkeeping (informational).
        if expected_files:
            missing = [
                f
                for f in expected_files
                if f.replace("\\", "/") not in result.files_changed
                and not any(
                    f.replace("\\", "/") in c for c in result.files_changed
                )
            ]
            if missing:
                result.warnings.append(
                    f"Note: expected files not changed: {', '.join(missing)}"
                )

        # Step 3: run acceptance tests independently (no shell).
        test_out, test_code, test_cmd = self._run_tests(timeout)
        result.test_output = redact_secrets(test_out)
        result.test_exit_code = test_code
        result.evidence["test_command"] = test_cmd
        result.evidence["test_command_display"] = (
            display_command(test_cmd) if test_cmd else None
        )

        # Step 4: anti-mock / backend evidence checks.
        backend_signals = detect_backend_signals(task or "")
        if require_backend is True and not backend_signals:
            backend_signals = ["explicit backend requirement"]
        result.evidence["existing_backend_files"] = self._find_existing_backend_files()
        analysis = self._analyze_changes(
            result=result,
            backend_signals=backend_signals,
            require_backend=require_backend,
            expected_files=expected_files,
            allow_docs_only=allow_docs_only,
            allow_code_fixes=allow_code_fixes,
            task_mode=task_mode,
        )

        # Step 5: optional build verification.
        build_cmd = None
        if build_command is not None:
            build_cmd = split_command(build_command)
        elif self.build_command:
            build_cmd = self.build_command
        if build_cmd:
            build_out, build_code = self._run_safe(build_cmd, timeout)
            result.evidence["build_command"] = build_cmd
            result.evidence["build_output"] = truncate(redact_secrets(build_out), 8000)
            if build_code != 0:
                result.errors.append(f"Build failed with exit code {build_code}")
                analysis["blockers"] = True

        # Step 6: decide status.
        if not result.files_changed and not result.git_diff:
            result.errors.append("No Git diff produced - no changes detected")
            analysis["blockers"] = True

        is_audit = (task_mode == "AUDIT_DOCS") or (allow_docs_only and not allow_code_fixes)
        if test_cmd is None:
            if is_audit and analysis["docs_allowed"]:
                result.warnings.append(
                    "No test command configured; verified via documentation/audit evidence."
                )
            else:
                result.not_verified.append("No test command configured or detected.")
                analysis["blockers"] = True
        elif test_code != 0:
            if (
                is_audit
                and analysis["docs_allowed"]
                and not analysis["source_changed"]
                and not allow_code_fixes
            ):
                result.warnings.append(
                    f"Repository tests failed with exit code {test_code}; recorded as audit evidence."
                )
            else:
                result.errors.append(f"Tests failed with exit code {test_code}")
                analysis["blockers"] = True

        backend_missing = bool(backend_signals) and not analysis["backend_evidence"]
        if backend_missing:
            result.not_verified.append(
                "Backend requirement detected, but no backend/service/persistence "
                "implementation evidence was found in the changed source files. "
                "A frontend-only or mock-only implementation is NOT VERIFIED."
            )

        if analysis["test_only"]:
            result.errors.append(
                "Only test files were changed; the implementation itself is missing."
            )
            analysis["blockers"] = True

        if analysis["mock_only"]:
            result.errors.append(
                "Mock/stub-only implementation detected in changed source files."
            )
            analysis["blockers"] = True

        if analysis["frontend_only"] and backend_signals:
            result.errors.append(
                "Only frontend files were changed, but the task requires backend "
                "logic; this is a frontend-only implementation."
            )
            analysis["blockers"] = True

        if analysis["docs_only"] and not analysis["docs_allowed"]:
            result.errors.append(
                "Only documentation/configuration files were changed; no "
                "implementation was detected."
            )
            analysis["blockers"] = True
        elif analysis["docs_only"]:
            result.warnings.append(
                "Documentation-only deliverable accepted: the task is an "
                "audit/report task and the documentation change is substantive."
            )

        if analysis["incomplete"] and not analysis["substantive"]:
            result.errors.append(
                "Changed source contains only placeholders/NotImplementedError "
                "with no substantive implementation."
            )
            analysis["blockers"] = True

        if not is_repo:
            result.status = "NOT VERIFIED"
            result.passed = False
        elif result.not_verified:
            result.status = "NOT VERIFIED"
            result.passed = False
        elif analysis["blockers"] or result.errors:
            result.status = "FAIL"
            result.passed = False
        else:
            result.status = "PASS"
            result.passed = True

        result.evidence.update(
            {
                "is_git_repo": is_repo,
                "backend_signals": backend_signals,
                "backend_evidence": analysis["backend_evidence"][:10],
                "test_only": analysis["test_only"],
                "mock_only": analysis["mock_only"],
                "mock_findings": analysis["mock_findings"][:10],
                "incomplete_findings": analysis["incomplete_findings"][:10],
                "changed_files": result.files_changed,
                "frontend_only": analysis["frontend_only"],
                "docs_only": analysis["docs_only"],
                "docs_allowed": analysis["docs_allowed"],
                "docs_added_lines": analysis["docs_added_lines"],
                "substantive_added_lines": analysis["substantive"],
                "prohibited_files": analysis.get("prohibited_files", []),
                "opencode_paths": analysis.get("opencode_paths", []),
                "hard_mutation_guard_passed": not bool(analysis.get("prohibited_files")),
            }
        )
        return result

    # ------------------------------------------------------------------
    # Git helpers
    # ------------------------------------------------------------------
    def _prepare_git(self, result: VerificationResult) -> tuple[bool, list[str]]:
        notes: list[str] = []
        probe = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            cwd=self.working_directory,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=30,
        ) if self._git_available() else None
        if not probe or probe.returncode != 0 or probe.stdout.strip() != "true":
            return False, notes
        # Intent-to-add makes new source files visible in `git diff HEAD`,
        # while excluding generated caches/artifacts from evidence.
        intent_to_add_untracked(self.working_directory)
        return True, notes

    @staticmethod
    def _git_available() -> bool:
        try:
            return bool(subprocess.run(
                ["git", "--version"],
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=15,
            ).returncode == 0)
        except (OSError, subprocess.SubprocessError):
            return False

    def _run_git(self, args: list[str]) -> str:
        try:
            proc = subprocess.run(
                ["git", *args],
                cwd=self.working_directory,
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
            return proc.stdout or ""
        except (OSError, subprocess.SubprocessError):
            return ""

    # ------------------------------------------------------------------
    # Test / build execution
    # ------------------------------------------------------------------
    def _run_tests(self, timeout: int) -> tuple[str, int, list[str] | None]:
        if not self.test_command:
            return ("No test command configured.", -1, None)
        output, code = self._run_safe(self.test_command, timeout)
        return output, code, list(self.test_command)

    def _run_safe(self, command: Sequence[str], timeout: int) -> tuple[str, int]:
        try:
            parts = validate_command(list(command))
        except UnsafeCommandError as exc:
            return (f"Blocked unsafe command: {exc}", -1)

        original_program = parts[0]
        parts = resolve_executable_args(parts)

        # Isolate Python bytecode caches for the verification subprocess.
        # Without this, a source file rewritten with the same size inside the
        # same mtime second can be executed from a stale .pyc, producing a
        # false failure. It also keeps __pycache__ out of the target project.
        cache_dir = tempfile.mkdtemp(prefix="watcher-pycache-")
        env = os.environ.copy()
        env["PYTHONPYCACHEPREFIX"] = cache_dir
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        try:
            proc = subprocess.run(
                parts,
                cwd=self.working_directory,
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                env=env,
            )
        except subprocess.TimeoutExpired:
            return (f"Command timed out after {timeout}s: {display_command(parts)}", -1)
        except FileNotFoundError:
            return (f"Command not found: {parts[0]} (from {original_program!r})", -1)
        except OSError as exc:
            return (
                f"Command failed to start: {exc} "
                f"(resolved {original_program!r} -> {display_command(parts)})",
                -1,
            )
        finally:
            shutil.rmtree(cache_dir, ignore_errors=True)
        combined = proc.stdout or ""
        if proc.stderr:
            combined += "\n--- STDERR ---\n" + proc.stderr
        return (combined, proc.returncode)

    # ------------------------------------------------------------------
    # Anti-mock / backend evidence analysis
    # ------------------------------------------------------------------
    def _analyze_changes(
        self,
        result: VerificationResult,
        backend_signals: list[str],
        require_backend: bool | None,
        expected_files: list[str] | None,
        allow_docs_only: bool = False,
        allow_code_fixes: bool = False,
        task_mode: str | None = None,
    ) -> dict[str, Any]:
        root = self.working_directory
        changed = result.files_changed
        source_changed = [
            f
            for f in changed
            if not TEST_PATH_RE.search(f)
            and os.path.splitext(f)[1].lower()
            not in DOC_EXTENSIONS | {".json", ".toml", ".yaml", ".yml", ".lock", ".cfg", ".ini", ""}
        ]
        test_changed = [f for f in changed if TEST_PATH_RE.search(f)]
        docs_only = bool(changed) and all(
            os.path.splitext(f)[1].lower() in DOC_EXTENSIONS for f in changed
        )
        test_only = bool(changed) and not source_changed and bool(test_changed)

        # Hard mutation guard:
        # If task_mode == "AUDIT_DOCS" or (allow_docs_only and not allow_code_fixes):
        # By default (unless allow_code_fixes=True), modifying production source,
        # tests, or dependencies is strictly prohibited.
        is_audit_mode = (task_mode == "AUDIT_DOCS") or (allow_docs_only and not allow_code_fixes)
        prohibited_files: list[str] = []
        if is_audit_mode and not allow_code_fixes:
            prohibited_files = [
                f for f in changed
                if os.path.splitext(f)[1].lower() not in DOC_EXTENSIONS
            ]
            if prohibited_files:
                result.errors.append(
                    f"Hard mutation guard: {task_mode or 'AUDIT_DOCS'} mode modified "
                    f"production/dependency file(s): {', '.join(sorted(prohibited_files))}. "
                    "Production code mutation is prohibited during audit tasks unless "
                    "--allow-code-fixes is specified."
                )

        opencode_paths = [f for f in changed if is_opencode_internal_path(f)]
        if opencode_paths:
            result.errors.append(
                "Disallowed write inside .opencode directory: "
                + ", ".join(sorted(opencode_paths))
                + f". Code must be written directly inside {root}."
            )

        frontend_changed = [
            f for f in source_changed if os.path.splitext(f)[1].lower() in FRONTEND_EXTENSIONS
        ]
        frontend_only = bool(source_changed) and len(frontend_changed) == len(source_changed)

        added_lines = [
            line[1:]
            for line in result.git_diff.splitlines()
            if line.startswith("+") and not line.startswith("+++")
        ]
        substantive = [
            line
            for line in added_lines
            if len(line.strip()) >= 3 and not NOISE_LINE_RE.match(line)
        ]
        substantive = [line for line in substantive if not ASSERTION_RE.match(line)]

        # Documentation lines (headings/tables/prose) are legitimate content;
        # require a real amount of new text before accepting a docs-only diff.
        docs_added_lines = sum(
            1 for line in added_lines if len(line.strip()) >= 10
        )
        docs_allowed = bool(
            docs_only and allow_docs_only and docs_added_lines >= 5
        )

        mock_findings: list[str] = []
        incomplete_findings: list[str] = []
        backend_evidence: list[str] = []

        for rel in source_changed:
            full = os.path.join(root, rel)
            content = self._read_file(full)
            if MOCK_RE.search(content):
                for match in MOCK_RE.finditer(content):
                    mock_findings.append(f"{rel}: {match.group(0)}")
            if INCOMPLETE_RE.search(content):
                for match in INCOMPLETE_RE.finditer(content):
                    incomplete_findings.append(f"{rel}: {match.group(0)}")
            if BACKEND_EVIDENCE_RE.search(content):
                for match in BACKEND_EVIDENCE_RE.finditer(content):
                    backend_evidence.append(f"{rel}: {match.group(0)}")

        # Also inspect added diff lines for backend evidence in new code.
        added_blob = "\n".join(added_lines)
        if BACKEND_EVIDENCE_RE.search(added_blob):
            for match in BACKEND_EVIDENCE_RE.finditer(added_blob):
                backend_evidence.append(f"diff: {match.group(0)}")

        # If backend work is requested, check whether an existing backend module
        # is imported/called by the changed source (integration evidence).
        if backend_signals and not backend_evidence:
            for rel in source_changed:
                content = self._read_file(os.path.join(root, rel))
                for helper in (result.evidence.get("existing_backend_files") or []):
                    stem = os.path.splitext(helper)[0].replace("/", ".").replace("\\", ".")
                    if stem and stem.split(".")[-1] in content:
                        backend_evidence.append(
                            f"{rel}: integrates existing backend module {helper}"
                        )

        mock_only = bool(source_changed) and bool(mock_findings) and not backend_evidence
        if mock_only and substantive:
            # Mock usage can coexist with real code; only call it mock-only when
            # the added lines are dominated by mock scaffolding.
            real_lines = [
                line for line in substantive if not MOCK_RE.search(line)
            ]
            mock_only = len(real_lines) < 3 and not backend_evidence

        blockers = bool(
            test_only
            or (docs_only and not docs_allowed)
            or (mock_only and not backend_evidence)
            or (frontend_only and bool(backend_signals))
            or bool(prohibited_files)
            or bool(opencode_paths)
        )

        return {
            "source_changed": source_changed,
            "test_changed": test_changed,
            "test_only": test_only,
            "docs_only": docs_only,
            "docs_allowed": docs_allowed,
            "docs_added_lines": docs_added_lines,
            "frontend_only": frontend_only,
            "mock_findings": mock_findings,
            "incomplete_findings": incomplete_findings,
            "backend_evidence": backend_evidence,
            "mock_only": mock_only,
            "incomplete": bool(incomplete_findings),
            "substantive": substantive,
            "prohibited_files": prohibited_files,
            "opencode_paths": opencode_paths,
            "blockers": blockers,
        }

    def _find_existing_backend_files(self, max_files: int = 200) -> list[str]:
        """Find pre-existing source files that look like backend implementations."""
        root = self.working_directory
        skip = {
            ".git",
            "node_modules",
            "__pycache__",
            ".venv",
            "venv",
            "dist",
            "build",
            "target",
            ".pytest_cache",
        }
        found: list[str] = []
        scanned = 0
        for current, dirs, files in os.walk(root):
            dirs[:] = sorted(d for d in dirs if d not in skip)
            for name in sorted(files):
                if os.path.splitext(name)[1].lower() not in {
                    ".py",
                    ".js",
                    ".ts",
                    ".go",
                    ".rs",
                    ".java",
                    ".cs",
                    ".rb",
                    ".php",
                    ".sql",
                }:
                    continue
                rel = os.path.relpath(os.path.join(current, name), root).replace("\\", "/")
                if TEST_PATH_RE.search(rel):
                    continue
                scanned += 1
                if scanned > max_files:
                    return found
                if BACKEND_EVIDENCE_RE.search(self._read_file(os.path.join(current, name))):
                    found.append(rel)
        return found

    @staticmethod
    def _read_file(path: str, limit: int = 400_000) -> str:
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                return handle.read(limit)
        except OSError:
            return ""

    def _detect_test_command(self) -> list[str] | None:
        """Backwards-compatible helper returning the detected test command."""
        return detect_test_command(self.working_directory)

    def capture_baseline_tests(self, timeout: int = 120) -> tuple[str, int, list[str] | None]:
        """Capture baseline test run before any mutations occur.

        Flowchart Stage: G[Capture Baseline]
        """
        return self._run_tests(timeout=timeout)


def detect_backend_signals(text: str) -> list[str]:
    """Return backend-related requirement terms found in task/plan text."""
    if not text:
        return []
    found = {match.group(0).lower() for match in BACKEND_SIGNAL_RE.finditer(text)}
    return sorted(found)
