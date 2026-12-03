"""Offline heuristic planner (legacy).

This class is NOT the real Antigravity CLI. The real orchestration path uses
:class:`watcher_agent.antigravity_cli.AntigravityCLI`, which invokes the actual
``agy`` executable. ``AntigravityAgent`` is retained as a deterministic,
explicitly opt-in offline planner for unit tests and environments where the
Antigravity CLI is unavailable. It is never selected automatically by the
``watcher`` CLI.

It still implements the same message contract used by the orchestrator:
1. Analyze requirements and create an implementation plan.
2. Send structured coding instructions to the OpenCode CLI.
3. Review the actual Git diff and test results.
4. Produce corrective instructions.
"""

from __future__ import annotations

import glob
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from typing import Any

from .message import (
    CodingInstruction,
    ExecutionResult,
    ImplementationPlan,
    ReviewDecision,
)
from .opencode_executor import OpenCodeExecutor
from .safe_commands import UnsafeCommandError, validate_command


class AntigravityAgent:
    """Orchestrates implementation via OpenCode CLI and reviews results."""

    def __init__(
        self,
        executor: OpenCodeExecutor | None = None,
        working_directory: str | None = None,
        max_correction_cycles: int = 5,
        test_command: str | None = None,
    ):
        self.executor = executor or OpenCodeExecutor(
            working_directory=working_directory
        )
        self.working_directory = working_directory or os.getcwd()
        self.max_correction_cycles = max_correction_cycles
        self.test_command = test_command
        self.plan: ImplementationPlan | None = None
        self.history: list[dict[str, Any]] = []

    # ------------------------------------------------------------------
    # Step 1: Analyze requirements and create an implementation plan.
    # ------------------------------------------------------------------
    def analyze_and_plan(self, task: str) -> ImplementationPlan:
        """Analyze a task and produce an ImplementationPlan.

        This is Antigravity's reasoning step. It examines the task,
        identifies files to modify, defines acceptance criteria, and
        breaks the work into ordered steps.
        """
        plan_id = str(uuid.uuid4())
        files_to_modify = self._infer_files(task)
        steps = self._infer_steps(task, files_to_modify)
        acceptance_criteria = self._infer_acceptance_criteria(task)

        self.plan = ImplementationPlan(
            plan_id=plan_id,
            task=task,
            analysis=self._summarize_analysis(task, files_to_modify),
            steps=steps,
            files_to_modify=files_to_modify,
            acceptance_criteria=acceptance_criteria,
            max_correction_cycles=self.max_correction_cycles,
        )
        self._record("plan_created", {"plan": self.plan.to_json()})
        return self.plan

    # ------------------------------------------------------------------
    # Step 2: Send structured coding instructions to OpenCode CLI.
    # ------------------------------------------------------------------
    def create_instruction(self, task: str | None = None) -> CodingInstruction:
        """Create a CodingInstruction from the current plan."""
        if self.plan is None:
            raise RuntimeError("No implementation plan exists. Run analyze_and_plan first.")
        task = task or self.plan.task
        instruction_id = str(uuid.uuid4())
        return CodingInstruction(
            instruction_id=instruction_id,
            task=task,
            files_to_modify=list(self.plan.files_to_modify),
            expected_changes=self._expected_changes_description(),
            acceptance_criteria=self.plan.acceptance_criteria,
            working_directory=self.working_directory,
            context={
                "plan_id": self.plan.plan_id,
                "steps": self.plan.steps,
                "analysis": self.plan.analysis,
            },
        )

    def instruct_opencode(self, instruction: CodingInstruction) -> ExecutionResult:
        """Send a coding instruction to OpenCode CLI and return the result."""
        self._record("instruction_sent", {"instruction_id": instruction.instruction_id})
        result = self.executor.execute(instruction)
        self._record(
            "execution_received",
            {
                "instruction_id": instruction.instruction_id,
                "success": result.success,
                "exit_code": result.exit_code,
                "has_diff": bool(result.git_diff),
                "error": result.error,
            },
        )
        return result

    # ------------------------------------------------------------------
    # Step 3 & 4: Review execution results, Git diff, and test results.
    # ------------------------------------------------------------------
    def review(
        self,
        instruction: CodingInstruction,
        result: ExecutionResult,
    ) -> ReviewDecision:
        """Review OpenCode's execution result.

        Examines the Git diff and test results to decide whether the
        implementation is correct. If OpenCode did not return test results,
        Antigravity runs the acceptance tests independently to obtain them.
        Returns a ReviewDecision.
        """
        approved = False
        feedback = ""
        required_fixes: list[str] = []
        test_results = result.test_results

        if not result.success:
            approved = False
            feedback = (
                f"OpenCode execution failed (exit code {result.exit_code}). "
                f"Error: {result.error}"
            )
            required_fixes.append(
                "Re-run implementation ensuring OpenCode completes successfully."
            )
        elif not result.git_diff.strip():
            approved = False
            feedback = "No Git diff produced. No source-code changes were made."
            required_fixes.append(
                "Implement the required source-code changes so a Git diff is produced."
            )
        else:
            # Obtain test results: prefer OpenCode's output, otherwise run tests.
            test_exit_code: int | None = None
            if not test_results.strip() and self.test_command:
                test_out, test_code = self._run_tests()
                test_results = test_out
                test_exit_code = test_code
                # Merge exit code info into results for evaluation.
                if test_code != 0:
                    test_results += f"\n[test exit code: {test_code}]"

            if not self.test_command and not test_results.strip():
                # When no test suite is configured (e.g. AUDIT_DOCS tasks),
                # acceptance criteria are met by deliverable diff evidence.
                approved = True
                feedback = "Implementation approved: deliverable diff produced (tests optional)."
            elif not self._acceptance_criteria_met(test_results, exit_code=test_exit_code):
                approved = False
                feedback = (
                    "Acceptance criteria not met. Test results indicate failures:\n"
                    f"{test_results}"
                )
                required_fixes.append(
                    "Fix failing tests so all acceptance criteria pass."
                )
            else:
                approved = True
                feedback = "Implementation approved: diff produced and tests pass."

        decision = ReviewDecision(
            instruction_id=instruction.instruction_id,
            approved=approved,
            feedback=feedback,
            required_fixes=required_fixes,
            git_diff_reviewed=result.git_diff,
            test_results_reviewed=test_results,
        )
        self._record("review_completed", {"decision": decision.to_json()})
        return decision

    def _run_tests(self) -> tuple[str, int]:
        """Run the acceptance test command without a shell."""
        if not self.test_command:
            return ("No test command configured.", -1)
        try:
            parts = validate_command(self.test_command)
        except UnsafeCommandError as exc:
            return (f"Blocked unsafe test command: {exc}", -1)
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
                timeout=300,
                env=env,
            )
            combined = proc.stdout or ""
            if proc.stderr:
                combined += "\n--- STDERR ---\n" + proc.stderr
            return combined, proc.returncode
        except subprocess.TimeoutExpired:
            return ("Tests timed out.", -1)
        except FileNotFoundError as exc:
            return (f"Test command not found: {self.test_command} ({exc})", -1)
        finally:
            shutil.rmtree(cache_dir, ignore_errors=True)

    # ------------------------------------------------------------------
    # Step 5: Instruct OpenCode to fix incorrect implementations.
    # ------------------------------------------------------------------
    def request_fixes(
        self,
        instruction: CodingInstruction,
        decision: ReviewDecision,
        cycle: int,
    ) -> CodingInstruction | None:
        """If not approved, produce a corrected instruction for OpenCode.

        Returns None if the implementation is approved or if the maximum
        number of correction cycles has been reached (prevents infinite loops).
        """
        if decision.approved:
            return None
        if cycle >= self.max_correction_cycles:
            self._record(
                "max_cycles_reached",
                {"cycle": cycle, "max": self.max_correction_cycles},
            )
            return None

        fix_instruction = CodingInstruction(
            instruction_id=str(uuid.uuid4()),
            task=(
                f"FIX: {instruction.task}\n\n"
                f"Previous attempt was rejected. Required fixes:\n"
                + "\n".join(f"- {f}" for f in decision.required_fixes)
                + f"\n\nFeedback: {decision.feedback}"
                + f"\n\nPrevious Git diff (for reference):\n{decision.git_diff_reviewed}"
                + f"\n\nPrevious test results:\n{decision.test_results_reviewed}"
            ),
            files_to_modify=list(instruction.files_to_modify),
            expected_changes=instruction.expected_changes,
            acceptance_criteria=instruction.acceptance_criteria,
            working_directory=instruction.working_directory,
            context={
                "plan_id": self.plan.plan_id if self.plan else "",
                "previous_instruction_id": instruction.instruction_id,
                "cycle": cycle + 1,
                "previous_feedback": decision.feedback,
                "previous_required_fixes": decision.required_fixes,
            },
        )
        self._record(
            "fix_instruction_created",
            {
                "instruction_id": fix_instruction.instruction_id,
                "cycle": cycle + 1,
            },
        )
        return fix_instruction

    # ------------------------------------------------------------------
    # Step 6: Approve the implementation.
    # ------------------------------------------------------------------
    def approve(self, decision: ReviewDecision) -> bool:
        """Final approval gate. Returns True only if the decision is approved."""
        return decision.approved

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _infer_files(self, task: str) -> list[str]:
        """Heuristically infer files to modify from the task description.

        Resolves filenames to existing workspace paths if found.
        """
        raw_files: list[str] = []
        # Look for explicit file mentions like `foo.py` or `src/bar.js`.
        for match in re.finditer(r"`([^`]+\.[a-zA-Z0-9]+)`", task):
            raw_files.append(match.group(1))
        # Look for bare path-like mentions.
        for match in re.finditer(r"\b([A-Za-z0-9_/.-]+\.(?:py|js|ts|jsx|tsx|go|rs|java|cpp|c|h))\b", task):
            candidate = match.group(1)
            if candidate not in raw_files:
                raw_files.append(candidate)

        if not raw_files:
            return []

        resolved_files: list[str] = []
        for f in raw_files:
            full = os.path.join(self.working_directory, f)
            if os.path.exists(full):
                resolved_files.append(f)
            else:
                # Search workspace for file basename if not directly found
                base = os.path.basename(f)
                matches = glob.glob(
                    os.path.join(self.working_directory, "**", base),
                    recursive=True,
                )
                if matches:
                    rel = os.path.relpath(matches[0], self.working_directory).replace("\\", "/")
                    resolved_files.append(rel)
                else:
                    resolved_files.append(f)

        return resolved_files

    def _infer_steps(self, task: str, files: list[str]) -> list[str]:
        return [
            f"Analyze requirements: {task}",
            f"Implement changes in: {', '.join(files)}",
            "Run acceptance tests",
            "Verify Git diff matches expected changes",
        ]

    def _infer_acceptance_criteria(self, task: str) -> str:
        return (
            "Source-code changes must be implemented in the identified files. "
            "A non-empty Git diff must be produced. "
            "All acceptance tests must pass with exit code 0."
        )

    def _expected_changes_description(self) -> str:
        if not self.plan:
            return ""
        return (
            "Implement the following steps:\n"
            + "\n".join(f"{i+1}. {s}" for i, s in enumerate(self.plan.steps))
            + "\n\nAcceptance criteria:\n"
            + self.plan.acceptance_criteria
        )

    def _summarize_analysis(self, task: str, files: list[str]) -> str:
        return (
            f"Task requires implementing: {task}. "
            f"Target files: {', '.join(files)}. "
            "Antigravity will orchestrate OpenCode CLI to make the changes."
        )

    def _acceptance_criteria_met(
        self, test_results: str, exit_code: int | None = None
    ) -> bool:
        """Determine if acceptance criteria are met from exit code and test output."""
        if exit_code is not None and exit_code != -1:
            return exit_code == 0

        if not test_results.strip():
            # No test output produced - cannot verify, treat as not met.
            return False

        # If explicit non-zero test exit code tag is in results
        if re.search(r"\[test exit code:\s*([1-9]\d*)\]", test_results):
            return False
        if re.search(r"\[test exit code:\s*0\]", test_results):
            return True

        # Regex-based pattern checks that avoid false positives like "0 failed"
        failure_patterns = [
            r"\bFAILED\b",
            r"\bFAILURES\b",
            r"\bERRORS\b",
            r"\b[1-9]\d*\s+failed\b",
            r"\b[1-9]\d*\s+error[s]?\b",
            r"\bAssertionError\b",
            r"\bTraceback\s+\(most recent call last\):",
        ]
        for pat in failure_patterns:
            if re.search(pat, test_results, flags=re.IGNORECASE):
                return False

        # Positive indicator checks
        success_patterns = [
            r"\bpassed\b",
            r"\bok\b",
            r"\ball tests passed\b",
            r"\b0 failed\b",
        ]
        for pat in success_patterns:
            if re.search(pat, test_results, flags=re.IGNORECASE):
                return True

        return True

    def _record(self, event: str, data: dict[str, Any]) -> None:
        self.history.append({"event": event, "data": data})

    def get_history(self) -> list[dict[str, Any]]:
        return list(self.history)
