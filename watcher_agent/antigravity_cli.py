"""Real Antigravity CLI integration (``agy``).

Antigravity is the primary reasoning agent. This module invokes the real
Antigravity executable in non-interactive print mode, captures its JSON
response, and turns it into structured planning/review decisions.

It deliberately avoids the Watcher's own installed console script: the
Watcher command is ``watcher`` and any ``agy`` shim that belongs to this
package is rejected during executable resolution.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

from .project_context import ProjectContext
from .safe_commands import redact_secrets, truncate


# Windows CreateProcess limits the *entire* command line to 32,767 characters.
# ``agy`` only accepts the prompt as an argument (it has no prompt-file or
# stdin prompt mode), so the prompt must stay comfortably below that limit.
WINDOWS_COMMAND_LINE_LIMIT = 32767
MAX_PROMPT_CHARS = 28000 if os.name == "nt" else 200000
_TRUNCATION_MARKER = (
    "\n\n[... {removed} characters of project context were truncated to fit "
    "the operating system command-line limit ...]\n\n"
)


def fit_prompt(prompt: str, max_chars: int | None = None) -> str:
    """Bound a prompt so it can be passed as a Windows command-line argument.

    The head (task and instructions) and the tail (JSON schema and the
    no-tools rules) are preserved; the middle of the context is truncated.
    """
    limit = MAX_PROMPT_CHARS if max_chars is None else max_chars
    if limit <= 0 or len(prompt) <= limit:
        return prompt
    removed = len(prompt) - limit
    marker = _TRUNCATION_MARKER.format(removed=removed)
    budget = limit - len(marker)
    if budget <= 0:
        return prompt[:limit]
    head = budget * 45 // 100
    tail = budget - head
    return prompt[:head] + marker + prompt[-tail:]


class AntigravityNotFoundError(RuntimeError):
    """Raised when the real Antigravity CLI cannot be located or validated."""


@dataclass
class AntigravityResult:
    """Raw and parsed output from one Antigravity invocation."""

    success: bool
    exit_code: int
    command: list[str] = field(default_factory=list)
    stdout: str = ""
    stderr: str = ""
    response_text: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    duration_seconds: float = 0.0
    error: str = ""


# ----------------------------------------------------------------------
# Parsing helpers
# ----------------------------------------------------------------------
def extract_json_object(text: str) -> dict[str, Any] | None:
    """Extract the last complete JSON object embedded in text."""
    if not text:
        return None
    candidates: list[str] = []
    decoder = json.JSONDecoder()
    index = 0
    while index < len(text):
        start = text.find("{", index)
        if start == -1:
            break
        try:
            obj, end = decoder.raw_decode(text[start:])
        except ValueError:
            index = start + 1
            continue
        if isinstance(obj, dict):
            candidates.append(text[start : start + end])
        index = start + end
    if not candidates:
        return None
    try:
        return json.loads(candidates[-1])
    except ValueError:
        return None


def parse_agy_output(stdout: str) -> dict[str, Any]:
    """Parse ``agy --output-format json`` output into a dict.

    Antigravity emits a single JSON object with ``response``,
    ``status``, ``conversation_id``, and usage information. It may be
    preceded by unrelated log lines.
    """
    text = (stdout or "").strip()
    if not text:
        return {}
    payload: dict[str, Any] = {}
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict) and (
            "response" in obj or "status" in obj or "conversation_id" in obj
        ):
            payload = obj
            break
    if not payload:
        payload = extract_json_object(text) or {}
    response = payload.get("response", "")
    if isinstance(response, str):
        embedded = extract_json_object(response)
        if embedded:
            payload.setdefault("structured", embedded)
    return payload


# ----------------------------------------------------------------------
# Prompts
# ----------------------------------------------------------------------
PLAN_SCHEMA_HINT = """{
  "analysis": "concise analysis of the project and the requested task",
  "files_to_modify": ["relative/path.py"],
  "steps": ["ordered implementation step"],
  "acceptance_criteria": ["objective, testable criterion"],
  "backend_requirements": ["backend/data/auth/persistence requirements, or empty"],
  "mock_risks": ["ways a fake/mock/front-end-only implementation could sneak in"],
  "test_command": "shell-free command list as a string, e.g. python -m pytest -q",
  "opencode_instruction": "complete, concrete instructions for the OpenCode CLI implementation agent"
}"""

REVIEW_SCHEMA_HINT = """{
  "approved": false,
  "reason": "why the evidence does or does not satisfy the task",
  "failed_criteria": ["criterion that is still not met"],
  "mock_or_incomplete_findings": ["specific evidence of mocks, stubs, or front-end-only work"],
  "required_fixes": ["concrete fix the implementation agent must apply"],
  "opencode_instruction": "complete concrete correction instructions for the OpenCode CLI"
}"""


def build_plan_prompt(task: str, context: ProjectContext) -> str:
    """Build Antigravity's planning prompt with real project context."""
    return (
        "You are Antigravity, the reasoning and orchestration agent in a "
        "three-part system: Antigravity -> OpenCode (implementation) -> "
        "independent Watcher verification.\n\n"
        "Analyze the project and the user's task, then produce a concrete "
        "implementation plan that will be handed to the OpenCode CLI.\n"
        "All files to modify MUST live inside the target project root; never plan "
        "or instruct writes inside any '.opencode' directory.\n"
        "Do not implement anything yourself. Do not claim success. "
        "Pay special attention to preventing mock-only, stub-only, or "
        "frontend-only solutions when the task requires real backend logic.\n\n"
        f"USER TASK:\n{task}\n\n"
        f"PROJECT CONTEXT:\n{context.to_prompt()}\n\n"
        "Respond with ONE JSON object and nothing else, matching this shape:\n"
        f"{PLAN_SCHEMA_HINT}\n\n"
        "IMPORTANT: Do not use any tools. Do not run commands. Do not modify "
        "files. Do not attempt to inspect the project further. All required "
        "context is included above. Return ONLY the JSON object as plain "
        "assistant text.\n"
    )


def build_review_prompt(
    task: str,
    plan: dict[str, Any],
    git_diff: str,
    test_command: Sequence[str] | None,
    test_output: str,
    watcher_status: str,
    watcher_findings: Sequence[str],
    cycle: int,
    previous_reviews: Sequence[dict[str, Any]] = (),
) -> str:
    """Build Antigravity's evidence-based failure review prompt."""
    evidence = {
        "task": task,
        "plan": plan,
        "cycle": cycle,
        "watcher_status": watcher_status,
        "watcher_findings": list(watcher_findings),
        "test_command": list(test_command) if test_command else None,
        "test_output": truncate(redact_secrets(test_output), 12000),
        "git_diff": truncate(redact_secrets(git_diff), 20000),
        "previous_reviews": list(previous_reviews)[-3:],
    }
    return (
        "You are Antigravity, the reasoning and orchestration agent reviewing "
        "an implementation produced by the OpenCode CLI and independently "
        "verified by the Watcher Agent.\n\n"
        "Analyze the ACTUAL evidence. Decide whether the task is genuinely "
        "complete. Reject mock-only, stub-only, test-only, or frontend-only "
        "work when the task requires real backend logic. If the implementation "
        "is not complete, produce a precise correction instruction for OpenCode.\n\n"
        "WATCHER AUTHORITY: The Watcher runs the acceptance tests itself. If "
        "watcher_status is not 'PASS', you MUST set approved=false and provide "
        "at least one concrete required_fix based on watcher_findings and "
        "test_output. Never dismiss a Watcher failure as a false positive; the "
        "Watcher's evidence is authoritative.\n\n"
        f"EVIDENCE:\n{json.dumps(evidence, indent=2, default=str)}\n\n"
        "Respond with ONE JSON object and nothing else, matching this shape:\n"
        f"{REVIEW_SCHEMA_HINT}\n\n"
        "IMPORTANT: Do not use any tools. Do not run commands. Do not modify "
        "files. Do not attempt to inspect the project further. All required "
        "evidence is included above. Return ONLY the JSON object as plain "
        "assistant text.\n"
    )


# ----------------------------------------------------------------------
# CLI wrapper
# ----------------------------------------------------------------------
class AntigravityCLI:
    """Invoke the real Antigravity CLI in non-interactive print mode."""

    DEFAULT_TIMEOUT_SECONDS = 900
    OUTPUT_FORMAT = "json"

    def __init__(
        self,
        command: str | None = None,
        working_directory: str | None = None,
        model: str | None = None,
        mode: str = "plan",
        timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
        max_attempts: int = 3,
        logger: Callable[[str], None] | None = None,
    ):
        self.working_directory = os.path.abspath(
            os.path.expanduser(working_directory or os.getcwd())
        )
        self.model = model
        self.mode = mode
        self.timeout_seconds = timeout_seconds
        self.max_attempts = max_attempts
        self._logger = logger or (lambda _msg: None)
        self.command = self._resolve_command(command)
        self.last_command: list[str] = []

    # ------------------------------------------------------------------
    # Resolution
    # ------------------------------------------------------------------
    @staticmethod
    def _looks_like_watcher_shim(path: str) -> bool:
        """Detect the Watcher package's own ``agy`` console shim.

        The Watcher installs ``watcher.exe``; older versions also installed
        an ``agy.exe`` shim that shadowed the real Antigravity CLI. A real
        Antigravity install is a single large native binary, so any ``agy``
        next to a ``watcher`` launcher or ``agy-script.py`` is rejected.
        """
        directory = os.path.dirname(os.path.abspath(path))
        for sibling in (
            "watcher.exe",
            "watcher-script.py",
            "watcher.py",
            "agy-script.py",
            "agy-script.pyw",
        ):
            if os.path.isfile(os.path.join(directory, sibling)):
                return True
        return False

    @classmethod
    def _validate_candidate(cls, path: str) -> bool:
        """Fingerprint a candidate by checking its ``--help`` output."""
        if not path or not os.path.isfile(path):
            return False
        if cls._looks_like_watcher_shim(path):
            return False
        try:
            proc = subprocess.run(
                [path, "--help"],
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                encoding="utf-8",
                errors="replace",
                timeout=45,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        help_text = f"{proc.stdout}\n{proc.stderr}".lower()
        fingerprints = ("--output-format", "--print", "--prompt")
        return sum(1 for token in fingerprints if token in help_text) >= 2

    @classmethod
    def _candidate_paths(cls, explicit: str | None) -> list[str]:
        candidates: list[str] = []
        if explicit:
            candidates.append(explicit)
        env_cmd = os.environ.get("ANTIGRAVITY_COMMAND")
        if env_cmd:
            candidates.append(env_cmd)

        local_appdata = os.environ.get("LOCALAPPDATA", "")
        if local_appdata:
            candidates.append(os.path.join(local_appdata, "agy", "bin", "agy.exe"))
        userprofile = os.environ.get("USERPROFILE", "")
        if userprofile:
            candidates.append(os.path.join(userprofile, ".local", "bin", "agy.exe"))

        for name in ("agy.exe", "agy"):
            found = shutil.which(name)
            if found:
                candidates.append(found)
        return candidates

    @classmethod
    def _resolve_command(cls, command: str | None) -> str:
        """Locate and validate the REAL Antigravity CLI executable."""
        if command:
            resolved = command if os.path.isfile(command) else (shutil.which(command) or "")
            if not resolved or not cls._validate_candidate(resolved):
                raise AntigravityNotFoundError(
                    f"Specified Antigravity CLI could not be validated as the real "
                    f"'agy' executable: {command}. The Watcher command is 'watcher'; "
                    "do not point --antigravity-command at it."
                )
            return resolved

        seen: set[str] = set()
        for candidate in cls._candidate_paths(None):
            if not candidate:
                continue
            resolved = candidate
            if not os.path.isfile(resolved):
                resolved = shutil.which(candidate) or ""
            if not resolved:
                continue
            key = os.path.normcase(os.path.abspath(resolved))
            if key in seen:
                continue
            seen.add(key)
            if cls._validate_candidate(resolved):
                return resolved
        raise AntigravityNotFoundError(
            "Real Antigravity CLI ('agy') not found or not valid. Install "
            "Antigravity, or pass --antigravity-command / set "
            "ANTIGRAVITY_COMMAND. Any 'agy' shim installed by watcher-agent is "
            "rejected on purpose."
        )

    def is_available(self) -> bool:
        return bool(self.command) and self._validate_candidate(self.command)

    def version(self) -> str:
        for flag in ("--version", "-v"):
            try:
                proc = subprocess.run(
                    [self.command, flag],
                    capture_output=True,
                    text=True,
                    stdin=subprocess.DEVNULL,
                    timeout=45,
                )
                text = (proc.stdout or proc.stderr or "").strip()
                if proc.returncode == 0 and text:
                    return text.splitlines()[0]
            except (OSError, subprocess.SubprocessError):
                continue
        return "unknown"

    # ------------------------------------------------------------------
    # Execution
    # ------------------------------------------------------------------
    def build_command(self, prompt: str, timeout_seconds: int | None = None) -> list[str]:
        timeout = timeout_seconds or self.timeout_seconds
        prompt = fit_prompt(prompt)
        cmd = [
            self.command,
            "--print",
            prompt,
            "--output-format",
            self.OUTPUT_FORMAT,
            "--print-timeout",
            f"{timeout}s",
            "--add-dir",
            self.working_directory,
            "--mode",
            self.mode,
        ]
        if self.model:
            cmd.extend(["--model", self.model])
        # Final safety net: the joined Windows command line must stay under
        # the OS limit even if the executable/working-directory paths are long.
        if os.name == "nt":
            joined_length = len(subprocess.list2cmdline(cmd))
            if joined_length > WINDOWS_COMMAND_LINE_LIMIT:
                excess = joined_length - WINDOWS_COMMAND_LINE_LIMIT + 512
                cmd[2] = fit_prompt(prompt, max(1024, len(prompt) - excess))
        return cmd

    def run_prompt(
        self,
        prompt: str,
        timeout_seconds: int | None = None,
    ) -> AntigravityResult:
        """Run Antigravity with a prompt and return parsed output."""
        cmd = self.build_command(prompt, timeout_seconds)
        self.last_command = cmd
        timeout = timeout_seconds or self.timeout_seconds
        started = time.monotonic()
        try:
            proc = subprocess.run(
                cmd,
                cwd=self.working_directory,
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            return AntigravityResult(
                success=False,
                exit_code=-1,
                command=cmd,
                stdout=_decode(exc.stdout),
                stderr=_decode(exc.stderr),
                duration_seconds=time.monotonic() - started,
                error=f"Antigravity CLI timed out after {timeout}s",
            )
        except OSError as exc:
            return AntigravityResult(
                success=False,
                exit_code=-1,
                command=cmd,
                duration_seconds=time.monotonic() - started,
                error=f"Antigravity CLI failed to start: {exc}",
            )

        stdout = redact_secrets(proc.stdout or "")
        stderr = redact_secrets(proc.stderr or "")
        payload = parse_agy_output(stdout)
        status = str(payload.get("status", "")).upper()
        response = str(payload.get("response", "") or payload.get("result", "") or "")
        success = proc.returncode == 0 and status in {"", "SUCCESS", "OK"}
        error = ""
        if not success:
            error = (
                stderr.strip()
                or str(payload.get("error", ""))
                or f"Antigravity exited with code {proc.returncode} (status={status or 'unknown'})"
            )
        return AntigravityResult(
            success=success,
            exit_code=proc.returncode,
            command=cmd,
            stdout=stdout,
            stderr=stderr,
            response_text=response,
            data=payload,
            duration_seconds=time.monotonic() - started,
            error=error,
        )

    # ------------------------------------------------------------------
    # High-level operations
    # ------------------------------------------------------------------
    def _request_structured(
        self, prompt: str, operation: str
    ) -> tuple[dict[str, Any], AntigravityResult]:
        """Run Antigravity and require a structured JSON object response.

        The CLI can occasionally return ``status=SUCCESS`` with an empty
        response (transient model/transport issue). Retry a bounded number of
        times instead of blocking the whole orchestration.
        """
        last_error = ""
        attempts = max(1, int(self.max_attempts))
        for attempt in range(1, attempts + 1):
            raw = self.run_prompt(prompt)
            if not raw.success:
                last_error = raw.error or "unknown Antigravity failure"
            else:
                structured = raw.data.get("structured")
                if not isinstance(structured, dict):
                    structured = extract_json_object(raw.response_text)
                if structured:
                    return structured, raw
                last_error = (
                    "empty or unparseable response "
                    f"(stdout={len(raw.stdout)} chars, response={len(raw.response_text)} chars)"
                )
            if attempt < attempts:
                self._logger(
                    f"[ANTIGRAVITY] {operation} attempt {attempt} failed ({last_error}); retrying..."
                )
                time.sleep(3)
        raise AntigravityPlanningError(
            f"Antigravity {operation} failed after {attempts} attempt(s): {last_error}. "
            f"Raw output tail: {truncate(raw.stdout, 1200) if 'raw' in locals() else '(none)'}"
        )

    def plan(self, task: str, context: ProjectContext) -> dict[str, Any]:
        """Ask Antigravity for a structured implementation plan."""
        prompt = build_plan_prompt(task, context)
        structured, raw = self._request_structured(prompt, "planning")
        plan = dict(structured)
        plan.setdefault("analysis", "")
        plan.setdefault("files_to_modify", [])
        plan.setdefault("steps", [])
        plan.setdefault("acceptance_criteria", [])
        plan.setdefault("backend_requirements", [])
        plan.setdefault("mock_risks", [])
        plan.setdefault("opencode_instruction", "")
        plan["_antigravity"] = {
            "command": raw.command[0] if raw.command else self.command,
            "exit_code": raw.exit_code,
            "duration_seconds": round(raw.duration_seconds, 2),
            "conversation_id": raw.data.get("conversation_id", ""),
        }
        if not plan["opencode_instruction"]:
            plan["opencode_instruction"] = (
                "Implement the task using the plan steps:\n"
                + "\n".join(f"- {step}" for step in plan["steps"])
            )
        return plan

    def review(
        self,
        *,
        task: str,
        plan: dict[str, Any],
        git_diff: str,
        test_command: Sequence[str] | None,
        test_output: str,
        watcher_status: str,
        watcher_findings: Sequence[str],
        cycle: int,
        previous_reviews: Sequence[dict[str, Any]] = (),
    ) -> dict[str, Any]:
        """Ask Antigravity to review implementation evidence and decide."""
        prompt = build_review_prompt(
            task=task,
            plan=plan,
            git_diff=git_diff,
            test_command=test_command,
            test_output=test_output,
            watcher_status=watcher_status,
            watcher_findings=watcher_findings,
            cycle=cycle,
            previous_reviews=previous_reviews,
        )
        structured, raw = self._request_structured(prompt, "review")
        decision = dict(structured)
        decision.setdefault("approved", False)
        decision.setdefault("reason", "")
        decision.setdefault("failed_criteria", [])
        decision.setdefault("mock_or_incomplete_findings", [])
        decision.setdefault("required_fixes", [])
        decision.setdefault("opencode_instruction", "")
        decision["_antigravity"] = {
            "command": raw.command[0] if raw.command else self.command,
            "exit_code": raw.exit_code,
            "duration_seconds": round(raw.duration_seconds, 2),
            "conversation_id": raw.data.get("conversation_id", ""),
        }
        return decision


class AntigravityPlanningError(RuntimeError):
    """Raised when Antigravity fails to return a usable plan or review."""


def _decode(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value or "")
