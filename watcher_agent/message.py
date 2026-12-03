"""Structured message format for Antigravity-to-OpenCode communication.

All messages between Antigravity (orchestrator) and OpenCode CLI (executor)
are serialized as JSON for deterministic, auditable communication.
"""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Any, Optional
import json


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class CodingInstruction:
    """A structured coding instruction sent from Antigravity to OpenCode CLI.

    Attributes:
        instruction_id: Unique identifier for this instruction.
        task: High-level task description.
        files_to_modify: List of file paths expected to be created/modified.
        expected_changes: Description of the expected source-code changes.
        acceptance_criteria: Criteria that must be met for the implementation
            to be considered correct (e.g., test commands, expected behavior).
        working_directory: Directory where OpenCode should execute.
        context: Additional context (requirements, prior diffs, error logs).
        created_at: ISO-8601 timestamp when the instruction was created.
    """

    instruction_id: str
    task: str
    files_to_modify: list[str] = field(default_factory=list)
    expected_changes: str = ""
    acceptance_criteria: str = ""
    working_directory: str = ""
    context: dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=_utc_now)

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2, sort_keys=True, default=str)

    @classmethod
    def from_json(cls, data: str | dict[str, Any]) -> "CodingInstruction":
        if isinstance(data, str):
            data = json.loads(data)
        return cls(**data)


@dataclass
class ExecutionResult:
    """Result returned by OpenCode CLI after executing a coding instruction.

    Attributes:
        instruction_id: The instruction this result corresponds to.
        success: Whether OpenCode reported success.
        exit_code: Process exit code from OpenCode CLI.
        stdout: Standard output captured from OpenCode.
        stderr: Standard error captured from OpenCode.
        git_diff: The actual Git diff produced by the implementation.
        test_results: Output from running acceptance tests (if any).
        files_touched: Files OpenCode reported writing (best-effort evidence).
        error: Human-readable error message, if execution failed.
        completed_at: ISO-8601 timestamp when execution completed.
    """

    instruction_id: str
    success: bool
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    git_diff: str = ""
    test_results: str = ""
    files_touched: list[str] = field(default_factory=list)
    error: str = ""
    completed_at: str = field(default_factory=_utc_now)

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2, sort_keys=True, default=str)

    @classmethod
    def from_json(cls, data: str | dict[str, Any]) -> "ExecutionResult":
        if isinstance(data, str):
            data = json.loads(data)
        return cls(**data)


@dataclass
class ImplementationPlan:
    """Antigravity's implementation plan for a task.

    Attributes:
        plan_id: Unique identifier for this plan.
        task: The task being planned.
        analysis: Antigravity's analysis of the requirements.
        steps: Ordered list of implementation steps.
        files_to_modify: Files that will be created or modified.
        acceptance_criteria: Criteria for accepting the implementation.
        max_correction_cycles: Maximum number of fix cycles allowed.
        created_at: ISO-8601 timestamp.
    """

    plan_id: str
    task: str
    analysis: str = ""
    steps: list[str] = field(default_factory=list)
    files_to_modify: list[str] = field(default_factory=list)
    acceptance_criteria: str = ""
    max_correction_cycles: int = 5
    created_at: str = field(default_factory=_utc_now)

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2, sort_keys=True, default=str)

    @classmethod
    def from_json(cls, data: str | dict[str, Any]) -> "ImplementationPlan":
        if isinstance(data, str):
            data = json.loads(data)
        return cls(**data)


@dataclass
class ReviewDecision:
    """Antigravity's review of an OpenCode execution result.

    Attributes:
        instruction_id: The instruction being reviewed.
        approved: Whether the implementation is approved.
        feedback: Feedback for OpenCode (empty if approved).
        required_fixes: List of specific fixes needed (empty if approved).
        git_diff_reviewed: The Git diff that was reviewed.
        test_results_reviewed: The test results that were reviewed.
    """

    instruction_id: str
    approved: bool
    feedback: str = ""
    required_fixes: list[str] = field(default_factory=list)
    git_diff_reviewed: str = ""
    test_results_reviewed: str = ""

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2, sort_keys=True, default=str)
