"""Real Antigravity -> OpenCode -> Watcher orchestration loop.

The real flow is:

    collect project evidence
        -> REAL Antigravity CLI (agy) plans
        -> REAL OpenCode CLI implements
        -> Watcher independently verifies
        -> if verification or Antigravity review fails:
               REAL Antigravity CLI reviews the evidence
               -> REAL OpenCode CLI applies the correction
               -> Watcher verifies again

No subprocess, planner, or verification stage is faked here. The legacy
heuristic planner can only be selected explicitly via ``antigravity=`` (used
by unit tests), never by the ``watcher`` CLI.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Sequence

from .antigravity import AntigravityAgent
from .antigravity_cli import AntigravityCLI, AntigravityNotFoundError, AntigravityPlanningError
from .message import CodingInstruction, ExecutionResult, ImplementationPlan, ReviewDecision
from .opencode_executor import OpenCodeExecutor, OpenCodeNotFoundError
from .project_context import ProjectContext, collect_context
from .safe_commands import display_command, redact_secrets, truncate
from .watcher import (
    VerificationResult,
    WatcherAgent,
    detect_backend_signals,
    git_head_revision,
    is_documentation_task,
)


@dataclass
class OrchestrationState:
    """Explicit state machine states for Watcher Agent orchestration."""

    INIT = "INIT"
    PREFLIGHT = "PREFLIGHT"
    CLASSIFIED = "CLASSIFIED"
    BASELINE_CAPTURED = "BASELINE_CAPTURED"
    PLANNED = "PLANNED"
    EXECUTING = "EXECUTING"
    VERIFYING = "VERIFYING"
    REVIEWING = "REVIEWING"
    CORRECTING = "CORRECTING"
    COMPLETE = "COMPLETE"
    BLOCKED = "BLOCKED"
    NOT_VERIFIED = "NOT_VERIFIED"
    FAILED = "FAILED"


@dataclass
class OrchestrationResult:
    """Outcome of the full Antigravity -> OpenCode -> Watcher workflow."""

    success: bool
    task: str
    status: str = "FAILED"  # COMPLETE | FAILED | NOT VERIFIED | BLOCKED | DRY RUN | PLANNED
    state: str = OrchestrationState.INIT
    task_mode: str = ""
    baseline_test: dict[str, Any] = field(default_factory=dict)
    plan: ImplementationPlan | None = None
    plan_data: dict[str, Any] | None = None
    final_decision: ReviewDecision | None = None
    final_review: dict[str, Any] | None = None
    final_execution: ExecutionResult | None = None
    verification: VerificationResult | None = None
    cycles_used: int = 0
    history: list[dict[str, Any]] = field(default_factory=list)
    transitions: list[dict[str, Any]] = field(default_factory=list)
    error: str = ""
    artifacts_dir: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "success": self.success,
            "status": self.status,
            "state": self.state,
            "task": self.task,
            "task_mode": self.task_mode,
            "baseline_test": self.baseline_test,
            "plan": asdict(self.plan) if self.plan else None,
            "plan_data": self.plan_data,
            "final_decision": (
                asdict(self.final_decision) if self.final_decision else None
            ),
            "final_review": self.final_review,
            "cycles_used": self.cycles_used,
            "verification": (
                self.verification.to_dict() if self.verification else None
            ),
            "error": self.error,
            "artifacts_dir": self.artifacts_dir,
            "history": self.history,
            "transitions": self.transitions,
        }


def classify_task_mode(
    task: str,
    baseline_exit_code: int = -1,
    is_doc: bool = False,
) -> str:
    """Classify the task mode based on requirements and baseline test state.

    Flowchart Stage: H[Classify Task Mode]

    Modes:
      - 'AUDIT_DOCS': Documentation, audit, or report task (no code mutation expected).
      - 'BUGFIX': Baseline tests fail (exit != 0) or task explicitly targets a bug/fix.
      - 'REFACTOR': Baseline tests pass and task specifies refactoring/cleanup.
      - 'TEST': Baseline tests pass and task targets adding/improving tests.
      - 'FEATURE': Baseline tests pass (or new project) and task adds new capability.
    """
    if is_doc or is_documentation_task(task, []):
        return "AUDIT_DOCS"

    t = task.lower()
    has_bug_keywords = any(
        re.search(rf"\b{w}\b", t)
        for w in [
            "fix",
            "fixes",
            "fixed",
            "bug",
            "bugs",
            "broken",
            "repair",
            "failing",
            "patch",
            "error",
            "issue",
            "crash",
            "regression",
        ]
    )

    if baseline_exit_code != 0 and baseline_exit_code != -1:
        return "BUGFIX"

    if has_bug_keywords:
        return "BUGFIX"

    if any(
        re.search(rf"\b{w}\b", t)
        for w in [
            "refactor",
            "cleanup",
            "reorganize",
            "simplify",
            "clean",
            "optimize",
            "restructure",
        ]
    ):
        return "REFACTOR"

    if any(
        re.search(rf"\b{w}\b", t)
        for w in ["test", "tests", "coverage", "spec", "specs", "unittest"]
    ):
        return "TEST"

    return "FEATURE"


class Orchestrator:
    """Coordinates the real Antigravity CLI, OpenCode CLI, and Watcher."""

    def __init__(
        self,
        working_directory: str | None = None,
        max_correction_cycles: int = 3,
        test_command: str | Sequence[str] | None = None,
        build_command: str | Sequence[str] | None = None,
        opencode_command: str | None = None,
        antigravity_command: str | None = None,
        model: str | None = None,
        opencode_model: str | None = None,
        antigravity_model: str | None = None,
        standalone: bool = True,
        dry_run: bool = False,
        antigravity: Any | None = None,
        artifacts_dir: str | None = None,
        logger: Callable[[str], None] | None = None,
        opencode_timeout: int = 900,
        antigravity_timeout: int = 900,
        allow_docs_only: bool | None = None,
        allow_code_fixes: bool = False,
    ):
        self.working_directory = os.path.abspath(
            os.path.expanduser(working_directory or os.getcwd())
        )
        if not os.path.isdir(self.working_directory):
            raise NotADirectoryError(
                f"Target project directory does not exist: {self.working_directory}"
            )
        if not 1 <= int(max_correction_cycles) <= 20:
            raise ValueError("max_correction_cycles must be between 1 and 20")
        self.max_correction_cycles = int(max_correction_cycles)
        self.dry_run = dry_run
        self.model = model
        self.opencode_model = opencode_model or model
        self.antigravity_model = antigravity_model or model
        self.standalone = standalone
        self.build_command = build_command
        self._log = logger or print
        self._started = time.monotonic()
        self.artifacts_dir = artifacts_dir or os.path.join(
            tempfile.gettempdir(), "watcher-agent", uuid.uuid4().hex[:12]
        )

        self._opencode_command = opencode_command
        self._antigravity_command = antigravity_command
        self._opencode_timeout = opencode_timeout
        self._antigravity_timeout = antigravity_timeout
        self._executor_error = ""
        self._antigravity_client: AntigravityCLI | None = None

        try:
            self.executor: OpenCodeExecutor | None = OpenCodeExecutor(
                command=opencode_command,
                working_directory=self.working_directory,
                model=self.opencode_model,
                standalone=standalone,
                timeout_seconds=opencode_timeout,
                logger=self._log,
            )
        except OpenCodeNotFoundError as exc:
            self.executor = None
            self._executor_error = str(exc)

        # ``antigravity`` is an explicit offline-planner injection point. The
        # default (None) means the real Antigravity CLI is used.
        self.antigravity: Any = antigravity
        self._planner_mode = "real" if antigravity is None else "offline"
        # None = auto-detect from the task/plan; True/False force the policy.
        self.allow_docs_only = allow_docs_only
        self.allow_code_fixes = bool(allow_code_fixes)

        self.watcher = WatcherAgent(
            working_directory=self.working_directory,
            test_command=test_command,
            build_command=build_command,
        )

    def _transition(
        self,
        result: OrchestrationResult,
        to_state: str,
        reason: str = "",
    ) -> None:
        """Record an explicit state transition in the result and logs."""
        from_state = result.state
        result.state = to_state
        entry = {
            "from": from_state,
            "to": to_state,
            "reason": reason,
            "timestamp": time.time(),
        }
        result.transitions.append(entry)
        suffix = f": {reason}" if reason else ""
        self._log(f"[STATE] {from_state} -> {to_state}{suffix}")
        result.history.append({"event": "state_transition", **entry})

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def run(self, task: str) -> OrchestrationResult:
        """Run the full real workflow for a task."""
        result = OrchestrationResult(
            success=False, task=task, artifacts_dir=self.artifacts_dir
        )
        self._log("=" * 62)
        self._log("WATCHER AGENT - REAL ORCHESTRATION")
        self._log("=" * 62)
        self._log(f"[WATCHER] Target project: {self.working_directory}")
        self._log(f"[WATCHER] Max cycles: {self.max_correction_cycles}")

        self._transition(
            result,
            OrchestrationState.PREFLIGHT,
            "Validating execution environment and context",
        )

        if self.executor is None and not self.dry_run:
            result.status = "BLOCKED"
            result.error = self._executor_error or "OpenCode CLI not available"
            self._log(f"[WATCHER] BLOCKED: {result.error}")
            result.history.append({"event": "opencode_missing", "error": result.error})
            self._transition(result, OrchestrationState.BLOCKED, result.error)
            return result

        try:
            context = collect_context(self.working_directory, task)
        except (OSError, NotADirectoryError) as exc:
            result.status = "BLOCKED"
            result.error = f"Could not collect project context: {exc}"
            self._transition(result, OrchestrationState.BLOCKED, result.error)
            return result

        if self.dry_run:
            return self._dry_run(task, context, result)

        # Resolve the real Antigravity CLI before doing any work.
        try:
            planner = self._resolve_planner()
        except AntigravityNotFoundError as exc:
            result.status = "BLOCKED"
            result.error = str(exc)
            self._log(f"[WATCHER] BLOCKED: {result.error}")
            result.history.append({"event": "antigravity_missing", "error": result.error})
            self._transition(result, OrchestrationState.BLOCKED, result.error)
            return result

        self._ensure_artifacts_dir()
        if self.executor is not None:
            try:
                version = self.executor.version()
                self._log(f"[OPENCODE] CLI verified: {version}")
                result.history.append({"event": "opencode_verified", "version": version})
            except Exception as exc:  # noqa: BLE001
                result.status = "BLOCKED"
                result.error = f"OpenCode CLI version check failed: {exc}"
                self._log(f"[WATCHER] BLOCKED: {result.error}")
                self._transition(result, OrchestrationState.BLOCKED, result.error)
                return result

        # ---------------- H[Classify Task Mode] ----------------
        is_doc_task = bool(self.allow_docs_only) or is_documentation_task(task, [])
        task_mode = classify_task_mode(
            task=task,
            baseline_exit_code=-1,
            is_doc=is_doc_task,
        )
        result.task_mode = task_mode
        self._transition(
            result,
            OrchestrationState.CLASSIFIED,
            f"Task classified as {task_mode} (allow_code_fixes={self.allow_code_fixes})",
        )
        self._log(f"[WATCHER] Task mode classified: {task_mode}")
        result.history.append({"event": "task_mode_classified", "mode": task_mode})
        context.notes.append(f"Task mode classified as: {task_mode}")

        # Determine verification requirements based on task mode
        test_cmd = self.watcher.test_command
        if not test_cmd:
            detected = self.watcher._detect_test_command()
            if detected:
                self.watcher.test_command = detected
                test_cmd = detected
                self._log(f"[WATCHER] Auto-detected test command: {display_command(detected)}")

        if task_mode == "AUDIT_DOCS":
            # For AUDIT_DOCS, tests are optional.
            if test_cmd:
                self._log(
                    f"[WATCHER] AUDIT_DOCS mode: test suite available ({display_command(test_cmd)}); "
                    "tests are optional."
                )
            else:
                self._log(
                    "[WATCHER] AUDIT_DOCS mode: no test suite detected; "
                    "tests are optional for audit/report deliverables."
                )
            if not self.allow_code_fixes:
                self._log(
                    "[WATCHER] Hard mutation guard active: production code/dependency "
                    "modifications prohibited."
                )
        else:
            # Code tasks (FEATURE, BUGFIX, REFACTOR, TEST): tests are mandatory!
            if not test_cmd:
                result.status = "BLOCKED"
                result.error = "No test command available or detected. Mutation blocked for safety."
                self._log(f"[WATCHER] BLOCKED: {result.error}")
                result.history.append({"event": "test_command_missing", "error": result.error})
                self._transition(result, OrchestrationState.BLOCKED, result.error)
                return result

        # ---------------- G[Capture Baseline] ----------------
        self._transition(
            result,
            OrchestrationState.BASELINE_CAPTURED,
            "Capturing git revision and baseline test results",
        )
        baseline_ref = git_head_revision(self.working_directory)
        self.watcher.baseline_ref = baseline_ref
        if self.executor is not None:
            self.executor.baseline_ref = baseline_ref
        if baseline_ref:
            self._log(f"[WATCHER] Baseline revision: {baseline_ref}")
            result.history.append({"event": "baseline", "revision": baseline_ref})
        else:
            self._log(
                "[WATCHER] No git baseline (HEAD unavailable); diffs fall back "
                "to the working tree."
            )

        baseline_test_info: dict[str, Any] = {}
        if test_cmd:
            self._log(f"[WATCHER] Capturing baseline tests ({display_command(test_cmd)})...")
            base_out, base_code, _ = self.watcher.capture_baseline_tests(timeout=120)
            baseline_test_info = {
                "command": list(test_cmd),
                "exit_code": base_code,
                "passed": base_code == 0,
                "output": truncate(base_out, 2000),
            }
            status_str = "PASS" if base_code == 0 else f"FAIL (exit {base_code})"
            self._log(f"[WATCHER] Baseline test status: {status_str}")
            result.baseline_test = baseline_test_info
            result.history.append({"event": "baseline_tests", **baseline_test_info})
            context.notes.append(
                f"Baseline test status: {'PASS' if base_code == 0 else 'FAIL'} (exit {base_code})"
            )
            if base_code != 0 and task_mode != "AUDIT_DOCS":
                task_mode = "BUGFIX"
                result.task_mode = task_mode
                context.notes.append("Refined task mode to BUGFIX due to failing baseline tests.")

        # ---------------- Antigravity planning ----------------
        self._transition(
            result,
            OrchestrationState.PLANNED,
            "Requesting implementation plan from Antigravity",
        )
        plan_data: dict[str, Any] = {}
        try:
            self._log("[ANTIGRAVITY] Planning task...")
            plan_data = self._plan_with(planner, task, context)
            self._log(
                "[ANTIGRAVITY] Plan complete. "
                f"files={plan_data.get('files_to_modify', [])}"
            )
        except (AntigravityNotFoundError, AntigravityPlanningError, RuntimeError) as exc:
            result.status = "BLOCKED"
            result.error = f"Antigravity planning failed: {exc}"
            self._log(f"[WATCHER] BLOCKED: {result.error}")
            result.history.append({"event": "antigravity_plan_failed", "error": result.error})
            self._transition(result, OrchestrationState.BLOCKED, result.error)
            return result

        plan = self._to_plan(task, plan_data)
        result.plan = plan
        result.plan_data = plan_data
        self._save_artifact("plan.json", plan_data)
        result.history.append(
            {"event": "plan_created", "plan_id": plan.plan_id, "planner": self._planner_mode}
        )

        instruction = self._make_instruction(task, plan_data, plan.plan_id)
        # Only the USER TASK drives the backend-evidence requirement.
        backend_signals = detect_backend_signals(task)
        require_backend = bool(backend_signals)
        if require_backend:
            self._log(
                "[WATCHER] Backend evidence required for: "
                + ", ".join(backend_signals[:8])
            )

        if self.allow_docs_only is None:
            allow_docs_only = is_documentation_task(
                task, plan.files_to_modify
            )
        else:
            allow_docs_only = bool(self.allow_docs_only)
        if allow_docs_only:
            self._log(
                "[WATCHER] Documentation/audit deliverable detected: "
                "substantive documentation-only changes are accepted."
            )

        previous_reviews: list[dict[str, Any]] = []
        verification: VerificationResult | None = None
        decision: ReviewDecision | None = None
        review_data: dict[str, Any] | None = None
        execution: ExecutionResult | None = None

        for cycle in range(1, self.max_correction_cycles + 1):
            result.cycles_used = cycle
            self._banner(cycle)
            result.history.append({"event": "cycle_start", "cycle": cycle})

            if cycle > 1:
                self._transition(
                    result,
                    OrchestrationState.CORRECTING,
                    f"Cycle {cycle}: Preparing correction instruction",
                )

            stage = "Executing Antigravity instructions" if cycle == 1 else "Applying correction"
            self._log(f"[OPENCODE] {stage}...")
            self._transition(
                result,
                OrchestrationState.EXECUTING,
                f"Cycle {cycle}: OpenCode executing {instruction.instruction_id}",
            )
            execution = self.executor.execute(instruction) if self.executor else None
            if execution is None:
                result.status = "BLOCKED"
                result.error = "OpenCode CLI not available"
                self._transition(result, OrchestrationState.BLOCKED, result.error)
                break
            result.final_execution = execution
            self._log(
                "[OPENCODE] Finished. "
                f"exit={execution.exit_code} success={execution.success} "
                f"diff_lines={len(execution.git_diff.splitlines())}"
            )
            if execution.error:
                self._log(f"[OPENCODE] Error: {truncate(execution.error, 400)}")
            self._save_artifact(
                f"cycle-{cycle}-execution.json",
                {
                    "instruction": asdict(instruction),
                    "exit_code": execution.exit_code,
                    "success": execution.success,
                    "error": execution.error,
                    "files_touched": execution.files_touched,
                    "git_diff": truncate(execution.git_diff, 30000),
                },
            )
            result.history.append(
                {
                    "event": "execution_received",
                    "cycle": cycle,
                    "instruction_id": instruction.instruction_id,
                    "success": execution.success,
                    "exit_code": execution.exit_code,
                }
            )

            # -------- Independent Watcher verification --------
            self._log("[WATCHER] Running verification")
            self._transition(
                result,
                OrchestrationState.VERIFYING,
                f"Cycle {cycle}: Watcher independently verifying implementation",
            )
            verification = self.watcher.verify(
                expected_files=plan.files_to_modify or None,
                task=task,
                require_backend=require_backend,
                allow_docs_only=allow_docs_only,
                allow_code_fixes=self.allow_code_fixes,
                task_mode=result.task_mode,
            )
            result.verification = verification
            if verification.passed:
                self._log(
                    f"[WATCHER] PASSED ({verification.status}); "
                    f"{len(verification.files_changed)} file(s) changed"
                )
            else:
                reason = (
                    verification.errors[0]
                    if verification.errors
                    else (verification.not_verified[0] if verification.not_verified else "unknown")
                )
                self._log(f"[WATCHER] {verification.status}: {reason}")
            result.history.append(
                {
                    "event": "watcher_verification",
                    "cycle": cycle,
                    "passed": verification.passed,
                    "status": verification.status,
                    "test_exit_code": verification.test_exit_code,
                    "errors": list(verification.errors),
                    "not_verified": list(verification.not_verified),
                }
            )
            self._save_artifact(f"cycle-{cycle}-verification.json", verification.to_dict())

            # -------- L{Safety + Tests + Evidence PASS?} --------
            self._transition(
                result,
                OrchestrationState.REVIEWING,
                f"Cycle {cycle}: Antigravity reviewing evidence (Watcher status: {verification.status})",
            )
            review_data: dict[str, Any] | None = None
            if verification.passed:
                # Q[Antigravity Final Review]
                self._log("[ANTIGRAVITY] Final Review of verified evidence...")
                try:
                    review_data = self._review_with(
                        planner=planner,
                        task=task,
                        plan_data=plan_data,
                        execution=execution,
                        verification=verification,
                        instruction=instruction,
                        cycle=cycle,
                        previous_reviews=previous_reviews,
                    )
                except (AntigravityNotFoundError, AntigravityPlanningError, RuntimeError) as exc:
                    result.status = "BLOCKED"
                    result.error = f"Antigravity review failed: {exc}"
                    self._log(f"[WATCHER] BLOCKED: {result.error}")
                    result.history.append(
                        {"event": "antigravity_review_failed", "cycle": cycle, "error": result.error}
                    )
                    self._transition(result, OrchestrationState.BLOCKED, result.error)
                    break

                approved = bool(review_data.get("approved"))
                # R{Approved?}
                if approved and execution.success:
                    # S[COMPLETE]
                    result.success = True
                    result.status = "COMPLETE"
                    decision = ReviewDecision(
                        instruction_id=instruction.instruction_id,
                        approved=True,
                        feedback=str(review_data.get("reason", "Approved in final review")),
                        required_fixes=[],
                        git_diff_reviewed=execution.git_diff,
                        test_results_reviewed=verification.test_output,
                    )
                    result.final_decision = decision
                    result.final_review = review_data
                    previous_reviews.append(review_data)
                    self._log("[ANTIGRAVITY] Final Review APPROVED. Workflow COMPLETE.")
                    self._save_artifact(f"cycle-{cycle}-review.json", review_data)
                    result.history.append(
                        {
                            "event": "review_completed",
                            "cycle": cycle,
                            "approved": True,
                            "feedback": decision.feedback,
                        }
                    )
                    result.history.append({"event": "approved_by_antigravity", "cycle": cycle})
                    self._transition(
                        result,
                        OrchestrationState.COMPLETE,
                        f"Cycle {cycle}: Verified and approved by Antigravity",
                    )
                    break
                else:
                    # R -- No --> M[Antigravity Reviews Real Evidence]
                    self._log("[ANTIGRAVITY] Final Review REJECTED despite passing tests. Routing to failure review...")

            # M[Antigravity Reviews Real Evidence]
            if review_data is None:
                self._log("[ANTIGRAVITY] Reviewing real failure evidence...")
                try:
                    review_data = self._review_with(
                        planner=planner,
                        task=task,
                        plan_data=plan_data,
                        execution=execution,
                        verification=verification,
                        instruction=instruction,
                        cycle=cycle,
                        previous_reviews=previous_reviews,
                    )
                except (AntigravityNotFoundError, AntigravityPlanningError, RuntimeError) as exc:
                    result.status = "BLOCKED"
                    result.error = f"Antigravity review failed: {exc}"
                    self._log(f"[WATCHER] BLOCKED: {result.error}")
                    result.history.append(
                        {"event": "antigravity_review_failed", "cycle": cycle, "error": result.error}
                    )
                    self._transition(result, OrchestrationState.BLOCKED, result.error)
                    break

            # The Watcher is authoritative. Antigravity cannot approve an
            # implementation that failed independent verification.
            if not verification.passed and review_data.get("approved"):
                review_data["approved"] = False
                review_data["reason"] = (
                    "Watcher verdict is authoritative: "
                    + (verification.errors[0] if verification.errors else verification.status)
                    + ". Previous Antigravity reason: "
                    + str(review_data.get("reason", ""))
                )
                review_data.setdefault("required_fixes", [])
                self._log(
                    "[ANTIGRAVITY] Approval overridden: Watcher verification "
                    "did not pass."
                )

            decision = ReviewDecision(
                instruction_id=instruction.instruction_id,
                approved=False,
                feedback=str(review_data.get("reason", "")),
                required_fixes=list(review_data.get("required_fixes", []) or []),
                git_diff_reviewed=execution.git_diff,
                test_results_reviewed=verification.test_output,
            )
            result.final_decision = decision
            result.final_review = review_data
            previous_reviews.append(review_data)
            self._log(
                f"[ANTIGRAVITY] Review complete. approved=False "
                f"reason={truncate(str(review_data.get('reason', '')), 240)}"
            )
            self._save_artifact(f"cycle-{cycle}-review.json", review_data)
            result.history.append(
                {
                    "event": "review_completed",
                    "cycle": cycle,
                    "approved": False,
                    "feedback": decision.feedback,
                }
            )

            # N{Cycles Left?}
            if cycle >= self.max_correction_cycles:
                # N -- No --> P[NOT VERIFIED]
                terminal_status = (
                    "NOT VERIFIED" if verification.status == "NOT VERIFIED" else "FAILED"
                )
                result.status = terminal_status
                result.error = "Maximum correction cycles reached without approval"
                target_state = (
                    OrchestrationState.NOT_VERIFIED
                    if terminal_status == "NOT VERIFIED"
                    else OrchestrationState.FAILED
                )
                self._transition(result, target_state, result.error)
                self._log(f"[WATCHER] {result.status}: {result.error}")
                result.history.append(
                    {"event": "max_correction_cycles_reached", "cycle": cycle}
                )
                break

            # N -- Yes --> O[Targeted Fix Instruction] --> J[OpenCode Execute]
            self._log(
                f"[ANTIGRAVITY] Targeted correction requested for cycle {cycle + 1}: "
                f"{len(decision.required_fixes)} fix(es)"
            )
            instruction = self._correction_instruction(
                cycle, result, review_data, plan_data, decision
            )

        if verification is not None and not result.success:
            if result.status not in {"BLOCKED", "COMPLETE"}:
                result.status = (
                    "NOT VERIFIED" if verification.status == "NOT VERIFIED" else "FAILED"
                )
                target_state = (
                    OrchestrationState.NOT_VERIFIED
                    if result.status == "NOT VERIFIED"
                    else OrchestrationState.FAILED
                )
                if result.state != target_state:
                    self._transition(result, target_state, result.error or "Verification failed")

        self._log("=" * 62)
        self._log(
            f"[WATCHER] Result: {result.status} | success={result.success} | "
            f"cycles={result.cycles_used} | artifacts={self.artifacts_dir}"
        )
        self._log(f"[WATCHER] Duration: {time.monotonic() - self._started:.1f}s")
        self._log("=" * 62)
        return result

    def plan_only(self, task: str) -> OrchestrationResult:
        """Ask the real Antigravity CLI for a plan without executing anything."""
        result = OrchestrationResult(
            success=False, task=task, artifacts_dir=self.artifacts_dir
        )
        self._log(f"[WATCHER] Target project: {self.working_directory}")
        self._transition(
            result, OrchestrationState.PREFLIGHT, "Validating context and planner"
        )
        try:
            context = collect_context(self.working_directory, task)
            planner = self._resolve_planner()
            self._transition(
                result, OrchestrationState.PLANNED, "Requesting plan from Antigravity"
            )
            self._log("[ANTIGRAVITY] Planning task...")
            plan_data = self._plan_with(planner, task, context)
            self._log("[ANTIGRAVITY] Plan complete.")
        except (AntigravityNotFoundError, AntigravityPlanningError, OSError) as exc:
            result.status = "BLOCKED"
            result.error = str(exc)
            self._log(f"[WATCHER] BLOCKED: {exc}")
            self._transition(result, OrchestrationState.BLOCKED, result.error)
            return result
        result.plan_data = plan_data
        result.plan = self._to_plan(task, plan_data)
        result.status = "PLANNED"
        self._ensure_artifacts_dir()
        self._save_artifact("plan.json", plan_data)
        return result

    # ------------------------------------------------------------------
    # Planner adapters
    # ------------------------------------------------------------------
    def _resolve_planner(self) -> Any:
        if self._planner_mode == "offline" and self.antigravity is not None:
            return self.antigravity
        if self._antigravity_client is None:
            self._antigravity_client = AntigravityCLI(
                command=self._antigravity_command,
                working_directory=self.working_directory,
                model=self.antigravity_model,
                timeout_seconds=self._antigravity_timeout,
                logger=self._log,
            )
        return self._antigravity_client

    def _plan_with(self, planner: Any, task: str, context: ProjectContext) -> dict[str, Any]:
        if isinstance(planner, AntigravityCLI):
            return planner.plan(task, context)
        # Offline heuristic planner (explicitly injected only).
        plan = planner.analyze_and_plan(task)
        return {
            "plan_id": plan.plan_id,
            "analysis": plan.analysis,
            "files_to_modify": list(plan.files_to_modify),
            "steps": list(plan.steps),
            "acceptance_criteria": [plan.acceptance_criteria],
            "backend_requirements": detect_backend_signals(task),
            "mock_risks": [],
            "opencode_instruction": "\n".join(
                f"{index}. {step}" for index, step in enumerate(plan.steps, start=1)
            ),
            "test_command": "",
            "_offline_planner": True,
        }

    def _review_with(
        self,
        planner: Any,
        task: str,
        plan_data: dict[str, Any],
        execution: ExecutionResult,
        verification: VerificationResult,
        instruction: CodingInstruction,
        cycle: int,
        previous_reviews: list[dict[str, Any]],
    ) -> dict[str, Any]:
        if isinstance(planner, AntigravityCLI):
            return planner.review(
                task=task,
                plan=plan_data,
                git_diff=verification.git_diff,
                test_command=verification.evidence.get("test_command"),
                test_output=verification.test_output,
                watcher_status=verification.status,
                watcher_findings=list(verification.errors) + list(verification.not_verified),
                cycle=cycle,
                previous_reviews=previous_reviews,
            )
        # Offline heuristic planner (explicitly injected only).
        if not getattr(planner, "plan", None):
            planner.analyze_and_plan(task)
        decision = planner.review(instruction, execution)
        return {
            "approved": decision.approved,
            "reason": decision.feedback,
            "failed_criteria": [],
            "mock_or_incomplete_findings": [],
            "required_fixes": list(decision.required_fixes),
            "opencode_instruction": "\n".join(decision.required_fixes),
            "_offline_planner": True,
        }

    # ------------------------------------------------------------------
    # Instruction construction
    # ------------------------------------------------------------------
    def _make_instruction(
        self, task: str, plan_data: dict[str, Any], plan_id: str
    ) -> CodingInstruction:
        return CodingInstruction(
            instruction_id=str(uuid.uuid4()),
            task=task,
            files_to_modify=list(plan_data.get("files_to_modify", []) or []),
            expected_changes=str(plan_data.get("opencode_instruction", "")),
            acceptance_criteria="\n".join(
                str(item) for item in plan_data.get("acceptance_criteria", []) or []
            ),
            working_directory=self.working_directory,
            context={
                "plan_id": plan_id,
                "analysis": plan_data.get("analysis", ""),
                "steps": plan_data.get("steps", []),
                "backend_requirements": plan_data.get("backend_requirements", []),
                "mock_risks": plan_data.get("mock_risks", []),
            },
        )

    def _correction_instruction(
        self,
        cycle: int,
        result: OrchestrationResult,
        review_data: dict[str, Any],
        plan_data: dict[str, Any],
        decision: ReviewDecision,
    ) -> CodingInstruction:
        fixes = list(review_data.get("required_fixes", []) or [])
        instruction_text = str(review_data.get("opencode_instruction", "") or "")
        verification = result.verification
        previous = result.final_execution
        watcher_evidence = list(verification.errors if verification else [])
        watcher_evidence.extend(verification.not_verified if verification else [])
        if verification and verification.test_output:
            watcher_evidence.append(
                "Acceptance test output:\n"
                + truncate(verification.test_output, 6000)
            )
        # If Antigravity approved but the Watcher failed (or returned no
        # fixes), the correction must still be driven by the real Watcher
        # evidence rather than sending an empty instruction.
        if not fixes:
            fixes = [
                f"Watcher evidence: {item}"
                for item in (verification.errors if verification else [])
            ] or [
                "Make the Watcher acceptance test command pass; inspect the "
                "acceptance test output above for the exact expected behavior."
            ]
        if not instruction_text:
            instruction_text = "\n".join(f"- {fix}" for fix in fixes)
        task_text = (
            f"FIX (cycle {cycle}): {result.task}\n\n"
            "The Watcher rejected the previous implementation with this evidence:\n"
            + "\n".join(f"- {item}" for item in watcher_evidence)
            + "\n\nAntigravity's review:\n"
            + str(review_data.get("reason", ""))
            + "\n\nRequired fixes:\n"
            + "\n".join(f"- {fix}" for fix in fixes)
            + "\n\nImplementation instructions:\n"
            + instruction_text
            + "\n\nPrevious diff:\n"
            + truncate((previous.git_diff if previous else ""), 12000)
        )
        self._log(
            f"[ANTIGRAVITY] Correction requested for cycle {cycle + 1}: "
            f"{len(fixes)} fix(es)"
        )
        return CodingInstruction(
            instruction_id=str(uuid.uuid4()),
            task=task_text,
            files_to_modify=list(plan_data.get("files_to_modify", []) or []),
            expected_changes=instruction_text or "\n".join(fixes),
            acceptance_criteria="\n".join(
                str(item) for item in plan_data.get("acceptance_criteria", []) or []
            ),
            working_directory=self.working_directory,
            context={
                "plan_id": result.plan.plan_id if result.plan else "",
                "cycle": cycle + 1,
                "previous_instruction_id": decision.instruction_id,
                "previous_feedback": decision.feedback,
                "previous_required_fixes": fixes,
                "watcher_status": verification.status if verification else "unknown",
            },
        )

    # ------------------------------------------------------------------
    # Result / plan helpers
    # ------------------------------------------------------------------
    def _to_plan(self, task: str, plan_data: dict[str, Any]) -> ImplementationPlan:
        return ImplementationPlan(
            plan_id=str(
                (plan_data.get("_antigravity") or {}).get("conversation_id")
                or plan_data.get("plan_id")
                or uuid.uuid4()
            ),
            task=task,
            analysis=str(plan_data.get("analysis", "")),
            steps=[str(step) for step in plan_data.get("steps", []) or []],
            files_to_modify=[
                str(item) for item in plan_data.get("files_to_modify", []) or []
            ],
            acceptance_criteria="\n".join(
                str(item) for item in plan_data.get("acceptance_criteria", []) or []
            ),
            max_correction_cycles=self.max_correction_cycles,
        )

    # ------------------------------------------------------------------
    # Dry run
    # ------------------------------------------------------------------
    def _dry_run(
        self, task: str, context: ProjectContext, result: OrchestrationResult
    ) -> OrchestrationResult:
        from .antigravity_cli import build_plan_prompt

        self._log("")
        self._log("=== DRY RUN (no CLIs executed, no files modified) ===")
        try:
            planner = self._resolve_planner()
        except AntigravityNotFoundError:
            planner = None
        if isinstance(planner, AntigravityCLI):
            prompt = build_plan_prompt(task, context)
            cmd = planner.build_command(prompt)
            self._log("[ANTIGRAVITY] Would run:")
            self._log("  " + " ".join(_display(part) for part in cmd[:2]) + " <plan prompt> ...")
        else:
            self._log("[ANTIGRAVITY] Real CLI not available; would fail unless configured.")
        if self.executor is not None:
            self._log("[OPENCODE] Would run:")
            standalone_flag = " --standalone" if self.standalone else ""
            self._log(
                "  " + " ".join(_display(part) for part in [self.executor.command, "run"])
                + f" <antigravity instruction> --format json{standalone_flag} --auto"
            )
        else:
            self._log(f"[OPENCODE] Not available: {self._executor_error}")
        try:
            test_cmd = self.watcher.test_command
            from .safe_commands import display_command

            self._log(
                "[WATCHER] Would verify with test command: "
                + (display_command(test_cmd) if test_cmd else "NONE DETECTED")
            )
        except Exception:  # noqa: BLE001
            pass
        self._log(
            f"[WATCHER] Target project: {self.working_directory} | "
            f"git repo: {context.is_git_repo} | stack: {context.stack}"
        )
        self._log("=== END DRY RUN ===")
        result.status = "DRY RUN"
        result.error = ""
        result.history.append({"event": "dry_run", "target": self.working_directory})
        self._transition(result, OrchestrationState.COMPLETE, "Dry run finished")
        return result

    # ------------------------------------------------------------------
    # Artifacts / logging
    # ------------------------------------------------------------------
    def _ensure_artifacts_dir(self) -> None:
        try:
            os.makedirs(self.artifacts_dir, exist_ok=True)
        except OSError:
            self.artifacts_dir = tempfile.mkdtemp(prefix="watcher-artifacts-")

    def _save_artifact(self, name: str, payload: Any) -> None:
        try:
            self._ensure_artifacts_dir()
            path = os.path.join(self.artifacts_dir, name)
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, indent=2, sort_keys=True, default=str)
        except OSError as exc:
            self._log(f"[WATCHER] Could not write artifact {name}: {exc}")

    def _banner(self, cycle: int) -> None:
        self._log("==============================")
        self._log(f"CYCLE {cycle}")
        self._log("==============================")

    def _log_redacted(self, message: str) -> None:
        self._log(redact_secrets(message))


def _display(token: str) -> str:
    if not token or any(ch.isspace() for ch in token):
        return f'"{token}"'
    return token
