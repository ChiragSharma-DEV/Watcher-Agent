"""OpenCode CLI executor.

Invokes the REAL OpenCode CLI (``opencode``) with structured instructions
produced by Antigravity. This module never stubs or mocks the CLI. It only
locates the executable, builds a concrete prompt, runs it with an argument
list (never ``shell=True``), and captures the authoritative git diff.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from typing import Any

from .message import CodingInstruction, ExecutionResult
from .safe_commands import (
    find_disallowed_write_paths,
    intent_to_add_untracked,
    redact_secrets,
    truncate,
)


class OpenCodeNotFoundError(RuntimeError):
    """Raised when the OpenCode CLI executable cannot be located."""


class OpenCodeExecutor:
    """Executes coding instructions via the real OpenCode CLI."""

    DEFAULT_COMMAND = "opencode"
    MAX_CORRECTION_CYCLES = 5
    MAX_PROMPT_CHARS = 24000

    def __init__(
        self,
        command: str | None = None,
        working_directory: str | None = None,
        auto_approve: bool = True,
        timeout_seconds: int = 900,
        model: str | None = None,
        standalone: bool = True,
        logger=None,
    ):
        self.working_directory = os.path.abspath(
            os.path.expanduser(working_directory or os.getcwd())
        )
        self.command = self._resolve_command(command)
        self.auto_approve = auto_approve
        self.timeout_seconds = timeout_seconds
        self.model = model or os.environ.get("OPENCODE_MODEL")
        self.standalone = standalone
        self.last_command: list[str] = []
        # Set by the orchestrator to the HEAD captured at run start, so
        # committed work still appears in execution evidence.
        self.baseline_ref: str | None = None
        self._logger = logger or (lambda _msg: None)

    # ------------------------------------------------------------------
    # Resolution
    # ------------------------------------------------------------------
    @staticmethod
    def _native_exe_candidates() -> list[str]:
        candidates: list[str] = []
        appdata = os.environ.get("APPDATA", "")
        if appdata:
            candidates.append(
                os.path.join(
                    appdata,
                    "npm",
                    "node_modules",
                    "@opencode",
                    "cli",
                    "bin",
                    "opencode.exe",
                )
            )
        return candidates

    @staticmethod
    def _resolve_command(command: str | None) -> str:
        """Locate the OpenCode CLI executable.

        Resolution order:
        1. Explicit ``command`` argument.
        2. ``OPENCODE_COMMAND`` environment variable.
        3. Native ``opencode.exe`` under the npm global install location.
        4. ``opencode`` on PATH (preferring the native executable over shims).
        """
        explicit = command or os.environ.get("OPENCODE_COMMAND")
        if explicit:
            if os.path.isfile(explicit):
                real = OpenCodeExecutor._map_shim_to_native(explicit)
                return real or os.path.abspath(explicit)
            resolved = shutil.which(explicit)
            if resolved:
                real = OpenCodeExecutor._map_shim_to_native(resolved)
                return real or resolved
            raise OpenCodeNotFoundError(
                f"Specified OpenCode CLI executable not found: {explicit}"
            )

        for candidate in OpenCodeExecutor._native_exe_candidates():
            if os.path.isfile(candidate):
                return candidate

        for name in ("opencode.exe", "opencode"):
            resolved = shutil.which(name)
            if resolved:
                real = OpenCodeExecutor._map_shim_to_native(resolved)
                return real or resolved

        appdata = os.environ.get("APPDATA", "")
        if appdata:
            for name in ("opencode.cmd", "opencode.ps1"):
                candidate = os.path.join(appdata, "npm", name)
                if os.path.isfile(candidate):
                    real = OpenCodeExecutor._map_shim_to_native(candidate)
                    return real or candidate

        raise OpenCodeNotFoundError(
            "OpenCode CLI executable not found. Install it via: "
            "npm install -g @opencode/cli"
        )

    @staticmethod
    def _map_shim_to_native(path: str) -> str | None:
        """Map an npm ``.cmd``/``.ps1`` shim to the native ``opencode.exe``.

        ``CreateProcess`` cannot reliably execute ``.cmd`` shims when no shell
        is used, so prefer the native binary next to the shim.
        """
        for candidate in OpenCodeExecutor._native_exe_candidates():
            if os.path.isfile(candidate):
                return candidate
        lower = path.lower()
        if lower.endswith((".cmd", ".ps1")):
            for candidate in (
                os.path.join(os.path.dirname(path), "node_modules", "@opencode", "cli", "bin", "opencode.exe"),
                os.path.join(
                    os.path.dirname(path),
                    "..",
                    "node_modules",
                    "@opencode",
                    "cli",
                    "bin",
                    "opencode.exe",
                ),
            ):
                candidate = os.path.abspath(candidate)
                if os.path.isfile(candidate):
                    return candidate
        return None

    def is_available(self) -> bool:
        """Return True if the resolved OpenCode CLI responds to ``--version``."""
        try:
            return self.version() != ""
        except (OSError, RuntimeError, subprocess.SubprocessError):
            return False

    def version(self) -> str:
        """Return the OpenCode CLI version string."""
        result = subprocess.run(
            [self.command, "--version"],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=60,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"OpenCode CLI version check failed: {(result.stderr or '').strip()}"
            )
        return (result.stdout or "").strip()

    def auth_status(self) -> str:
        """Return the OpenCode authentication and provider status."""
        try:
            result = subprocess.run(
                [self.command, "auth", "list"],
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=60,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return f"Auth check failed: {exc}"
        if result.returncode != 0:
            return (
                f"Auth check failed (exit {result.returncode}): "
                f"{(result.stderr or '').strip()}"
            )
        return redact_secrets((result.stdout or "").strip())

    # ------------------------------------------------------------------
    # Execution
    # ------------------------------------------------------------------
    def build_command(self, instruction: CodingInstruction) -> list[str]:
        """Build the real OpenCode CLI argument list for an instruction."""
        prompt = truncate(
            redact_secrets(
                self._build_prompt(instruction, working_directory=self.working_directory)
            ),
            self.MAX_PROMPT_CHARS,
        )
        cmd = [
            self.command,
            "run",
            prompt,
            "--format",
            "json",
        ]
        if self.standalone:
            cmd.append("--standalone")
        if self.auto_approve:
            cmd.append("--auto")
        if self.model:
            cmd.extend(["--model", self.model])
        return cmd

    def execute(self, instruction: CodingInstruction) -> ExecutionResult:
        """Run OpenCode CLI and capture the authoritative implementation diff."""
        wd = os.path.abspath(
            os.path.expanduser(instruction.working_directory or self.working_directory)
        )
        if not os.path.isdir(wd):
            return ExecutionResult(
                instruction_id=instruction.instruction_id,
                success=False,
                exit_code=-1,
                error=f"Target project directory does not exist: {wd}",
            )

        cmd = self.build_command(instruction)
        self.last_command = cmd
        self._logger(
            "[OPENCODE] command: "
            + " ".join(_quote_for_display(part) for part in cmd[:2])
            + " <prompt> --format json"
        )

        before_opencode = self._snapshot_opencode_files(wd)

        stdout_text = ""
        stderr_text = ""
        try:
            proc = subprocess.run(
                cmd,
                cwd=wd,
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                encoding="utf-8",
                errors="replace",
                timeout=self.timeout_seconds,
            )
            stdout_text = proc.stdout or ""
            stderr_text = proc.stderr or ""
            return_code = proc.returncode
        except subprocess.TimeoutExpired as exc:
            stdout_text = _decode(exc.stdout)
            stderr_text = _decode(exc.stderr)
            return ExecutionResult(
                instruction_id=instruction.instruction_id,
                success=False,
                exit_code=-1,
                stdout=redact_secrets(stdout_text),
                stderr=redact_secrets(stderr_text),
                git_diff=self._capture_git_diff(wd, self.baseline_ref),
                error=f"OpenCode CLI timed out after {self.timeout_seconds}s",
            )
        except FileNotFoundError as exc:
            return ExecutionResult(
                instruction_id=instruction.instruction_id,
                success=False,
                exit_code=-1,
                error=f"OpenCode CLI not executable: {exc}",
            )
        except OSError as exc:
            return ExecutionResult(
                instruction_id=instruction.instruction_id,
                success=False,
                exit_code=-1,
                error=f"OpenCode CLI failed to start: {exc}",
            )

        git_diff = self._capture_git_diff(wd, self.baseline_ref)
        parsed = _parse_opencode_output(stdout_text)

        test_results = parsed.get("test_results", "") or ""
        error_msg = parsed.get("error", "") or (
            stderr_text if return_code != 0 else ""
        )
        files_touched = parsed.get("files_touched", []) or []
        files_written = parsed.get("files_written", []) or []

        after_opencode = self._snapshot_opencode_files(wd)
        changed_opencode = sorted(
            rel
            for rel, stamp in after_opencode.items()
            if before_opencode.get(rel) != stamp
        )
        disallowed_paths = sorted(
            set(find_disallowed_write_paths(files_written, wd)) | set(changed_opencode)
        )
        success = return_code == 0
        if disallowed_paths:
            success = False
            guard_msg = (
                "OpenCode wrote or modified disallowed path(s) inside .opencode or "
                f"outside target working directory ({wd}): "
                + ", ".join(disallowed_paths)
                + ". Write code only inside the target working directory."
            )
            error_msg = f"{guard_msg}\n{error_msg}".strip() if error_msg else guard_msg

        return ExecutionResult(
            instruction_id=instruction.instruction_id,
            success=success,
            exit_code=return_code,
            stdout=redact_secrets(stdout_text),
            stderr=redact_secrets(stderr_text),
            git_diff=redact_secrets(git_diff),
            test_results=test_results,
            error=redact_secrets(str(error_msg)),
            files_touched=files_touched,
        )

    @staticmethod
    def _snapshot_opencode_files(working_directory: str) -> dict[str, tuple[int, int]]:
        """Record ``(mtime_ns, size)`` for any existing ``.opencode`` files under ``working_directory``."""
        snapshots: dict[str, tuple[int, int]] = {}
        skip = {".git", "node_modules", "__pycache__", ".venv", "venv"}
        for current, dirs, files in os.walk(working_directory):
            dirs[:] = [d for d in dirs if d not in skip]
            rel_dir = os.path.relpath(current, working_directory).replace("\\", "/")
            dir_parts = [p.lower() for p in rel_dir.split("/") if p and p != "."]
            if ".opencode" in dir_parts:
                for name in files:
                    full = os.path.join(current, name)
                    rel = os.path.relpath(full, working_directory).replace("\\", "/")
                    try:
                        st = os.stat(full)
                        snapshots[rel] = (st.st_mtime_ns, st.st_size)
                    except OSError:
                        snapshots[rel] = (-1, -1)
        return snapshots

    # ------------------------------------------------------------------
    # Git evidence
    # ------------------------------------------------------------------
    @staticmethod
    def _capture_git_diff(
        working_directory: str, baseline_ref: str | None = None
    ) -> str:
        """Capture a diff against the run baseline (or ``HEAD``)."""
        try:
            probe = subprocess.run(
                ["git", "rev-parse", "--is-inside-work-tree"],
                cwd=working_directory,
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=15,
            )
            if probe.returncode != 0 or probe.stdout.strip() != "true":
                return ""
            intent_to_add_untracked(working_directory)
            proc = subprocess.run(
                ["git", "diff", "--relative", baseline_ref or "HEAD"],
                cwd=working_directory,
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
    # Prompt construction
    # ------------------------------------------------------------------
    @staticmethod
    def _build_prompt(
        instruction: CodingInstruction,
        working_directory: str | None = None,
    ) -> str:
        """Build a concrete prompt from Antigravity's instruction."""
        raw_dir = (instruction.working_directory or working_directory or "").strip()
        target_dir = os.path.abspath(os.path.expanduser(raw_dir)) if raw_dir else ""
        lines: list[str] = []
        lines.append("You are the implementation agent (OpenCode).")
        lines.append("")
        if target_dir:
            lines.append(f"Target working directory: {target_dir}")
            lines.append("")
        lines.append(f"Task: {instruction.task}")
        lines.append("")
        lines.append("Expected changes (from Antigravity):")
        lines.append(instruction.expected_changes or "(none specified)")
        lines.append("")
        lines.append("Files to modify:")
        if instruction.files_to_modify:
            for rel in instruction.files_to_modify:
                lines.append(f"  - {rel}")
        else:
            lines.append("  (inspect the project and choose the right files)")
        lines.append("")
        lines.append("Acceptance criteria:")
        if isinstance(instruction.acceptance_criteria, (list, tuple)):
            for criterion in instruction.acceptance_criteria:
                lines.append(f"  - {criterion}")
        else:
            lines.append(instruction.acceptance_criteria or "(none specified)")
        lines.append("")
        if instruction.context:
            lines.append("PROJECT / PLAN CONTEXT:")
            context_text = json.dumps(
                instruction.context, indent=2, sort_keys=True, default=str
            )
            lines.append(truncate(redact_secrets(context_text), 12000))
            lines.append("")
        lines.append("RULES:")
        if target_dir:
            lines.append(
                f"- Work and write ALL files strictly inside this target working directory: {target_dir}"
            )
        else:
            lines.append("- Work and write ALL files strictly inside the current project directory.")
        lines.append(
            "- NEVER create, edit, or write source code or project files inside any "
            "'.opencode' folder (such as ./.opencode or ~/.opencode)."
        )
        lines.append("- Implement real behavior; never replace the requirement with a mock,")
        lines.append("  stub, hardcoded value, or frontend-only shell.")
        lines.append("- Do not modify or delete files outside the target project directory.")
        lines.append("- Run the acceptance tests before finishing.")
        lines.append("")
        lines.append(
            "When finished, report what you changed and the test results. "
            "Do not claim success unless the acceptance tests pass."
        )
        return "\n".join(lines)


def _quote_for_display(token: str) -> str:
    if not token or any(ch.isspace() for ch in token):
        return f'"{token}"'
    return token


def _decode(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value or "")


def _parse_opencode_output(stdout_text: str) -> dict[str, Any]:
    """Parse OpenCode JSON/JSONL output and extract text, errors, writes.

    Handles:
    1. JSON Lines emitted by ``opencode run --format json``.
    2. A single JSON object.
    3. Plain text with an embedded JSON block.
    """
    text = (stdout_text or "").strip()
    if not text:
        return {}

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    text_chunks: list[str] = []
    tool_errors: list[str] = []
    files_touched: list[str] = []
    files_written: list[str] = []
    read_only_tools = {
        "read",
        "glob",
        "grep",
        "list",
        "ls",
        "find",
        "view",
        "webfetch",
        "websearch",
        "todoread",
        "question",
    }

    for line in lines:
        if not (line.startswith("{") and line.endswith("}")):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        obj_type = obj.get("type", "")
        part = obj.get("part", {})
        if obj_type == "text" and isinstance(part, dict):
            chunk = part.get("text", "")
            if chunk:
                text_chunks.append(str(chunk))
        elif obj_type == "tool_use" and isinstance(part, dict):
            tool_name = str(part.get("tool", "") or "").strip().lower()
            state = part.get("state", {}) if isinstance(part.get("state"), dict) else {}
            if state.get("status") == "error":
                tool_errors.append(str(state.get("error", "")))
            tool_input = state.get("input", {}) if isinstance(state.get("input"), dict) else {}
            for key in ("filePath", "file_path", "path"):
                value = tool_input.get(key)
                if isinstance(value, str) and value:
                    files_touched.append(value)
                    if tool_name not in read_only_tools:
                        files_written.append(value)
        elif obj_type == "error":
            tool_errors.append(str(obj.get("error", "")))

    combined_text = "\n".join(text_chunks).strip()
    parsed: dict[str, Any] = {}

    for source in (combined_text, text):
        start = source.find("{")
        end = source.rfind("}")
        if start != -1 and end != -1 and end > start:
            try:
                candidate = json.loads(source[start : end + 1])
            except ValueError:
                continue
            if isinstance(candidate, dict):
                parsed = candidate
                break

    if not parsed:
        if combined_text:
            parsed["assistant_text"] = combined_text
    if tool_errors and "error" not in parsed:
        parsed["error"] = "; ".join(err for err in tool_errors if err)
    if files_touched:
        parsed["files_touched"] = sorted(set(files_touched))
    if files_written:
        parsed["files_written"] = sorted(set(files_written))
    return parsed
