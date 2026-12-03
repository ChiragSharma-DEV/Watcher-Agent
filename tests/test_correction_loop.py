"""Integration test demonstrating multi-cycle correction flow:
Rejection -> Feedback & Required Fixes -> Correction -> Approval -> Watcher Verification.
"""

import os
import subprocess
import tempfile
import pytest
from unittest.mock import MagicMock

from watcher_agent.orchestrator import Orchestrator
from watcher_agent.opencode_executor import OpenCodeExecutor
from watcher_agent.message import (
    CodingInstruction,
    ExecutionResult,
    ImplementationPlan,
    ReviewDecision,
)
from watcher_agent.antigravity import AntigravityAgent


def test_multi_cycle_correction_flow():
    with tempfile.TemporaryDirectory() as td:
        subprocess.run(["git", "init"], cwd=td, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Tester"], cwd=td, check=True)
        subprocess.run(["git", "config", "user.email", "tester@example.com"], cwd=td, check=True)

        target_file = os.path.join(td, "core.py")
        with open(target_file, "w") as f:
            f.write("def value():\n    return 0\n")

        subprocess.run(["git", "add", "."], cwd=td, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=td, check=True)

        call_count = 0

        mock_executor = MagicMock()
        mock_executor.version.return_value = "opencode v2.2.5"

        def simulated_opencode_execution(instruction: CodingInstruction):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                # Cycle 1: OpenCode produces a wrong implementation that fails tests
                with open(target_file, "w") as f:
                    f.write("def value():\n    return -1\n")
                diff = OpenCodeExecutor._capture_git_diff(td)
                return ExecutionResult(
                    instruction_id=instruction.instruction_id,
                    success=True,
                    exit_code=0,
                    git_diff=diff,
                    test_results="FAILED: AssertionError: -1 != 42\n[test exit code: 1]",
                )
            else:
                # Cycle 2: OpenCode receives fix instruction and fixes implementation
                with open(target_file, "w") as f:
                    f.write("def value():\n    return 42\n")
                diff = OpenCodeExecutor._capture_git_diff(td)
                return ExecutionResult(
                    instruction_id=instruction.instruction_id,
                    success=True,
                    exit_code=0,
                    git_diff=diff,
                    test_results="1 passed in 0.01s\n[test exit code: 0]",
                )

        mock_executor.execute = simulated_opencode_execution

        test_command = 'python -c "import core; assert core.value() == 42"'
        orch = Orchestrator(
            working_directory=td,
            max_correction_cycles=3,
            test_command=test_command,
            # Unit tests isolate the orchestrator from the real Antigravity CLI.
            antigravity=AntigravityAgent(
                working_directory=td,
                max_correction_cycles=3,
                test_command=test_command,
            ),
        )
        orch.executor = mock_executor
        orch.antigravity.executor = mock_executor

        result = orch.run("Implement value() to return 42 in `core.py`")

        # Invariants:
        # 1. Total cycles used should be 2
        assert result.cycles_used == 2
        # 2. Final decision is approved
        assert result.final_decision is not None
        assert result.final_decision.approved is True
        # 3. History contains both the cycle 1 review rejection and cycle 2 approval
        history_events = [h.get("event") for h in result.history]
        assert "cycle_start" in history_events
        assert history_events.count("cycle_start") == 2
        assert "approved_by_antigravity" in history_events
        assert "watcher_verification" in history_events
        # 4. Final Watcher verification passed independently
        assert result.verification is not None
        assert result.verification.passed is True
        assert "return 42" in result.verification.git_diff
        # 5. Overall success is True
        assert result.success is True


class _AlwaysApprovePlanner:
    """A planner that wrongly approves, used to test Watcher authority."""

    def analyze_and_plan(self, task):
        return ImplementationPlan(
            plan_id="plan-always-approve",
            task=task,
            analysis="modify core.py",
            steps=["change core.value() to return 42"],
            files_to_modify=["core.py"],
            acceptance_criteria="core.value() == 42",
            max_correction_cycles=3,
        )

    def review(self, instruction, execution):
        return ReviewDecision(
            instruction_id=instruction.instruction_id,
            approved=True,
            feedback="Looks fine to me.",
            required_fixes=[],
            git_diff_reviewed=execution.git_diff,
            test_results_reviewed=execution.test_results,
        )


def test_watcher_authority_overrides_premature_antigravity_approval():
    with tempfile.TemporaryDirectory() as td:
        subprocess.run(["git", "init"], cwd=td, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Tester"], cwd=td, check=True)
        subprocess.run(["git", "config", "user.email", "tester@example.com"], cwd=td, check=True)

        target_file = os.path.join(td, "core.py")
        with open(target_file, "w") as f:
            f.write("def value():\n    return 0\n")
        subprocess.run(["git", "add", "."], cwd=td, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=td, check=True)

        call_count = 0
        mock_executor = MagicMock()
        mock_executor.version.return_value = "opencode v2.2.5"

        def simulated_execution(instruction):
            nonlocal call_count
            call_count += 1
            with open(target_file, "w") as f:
                f.write(
                    "def value():\n    return 42\n"
                    if call_count >= 2
                    else "def value():\n    return 0\n"
                )
            return ExecutionResult(
                instruction_id=instruction.instruction_id,
                success=True,
                exit_code=0,
                git_diff=OpenCodeExecutor._capture_git_diff(td),
            )

        mock_executor.execute = simulated_execution
        test_command = 'python -c "import core; assert core.value() == 42"'
        orch = Orchestrator(
            working_directory=td,
            max_correction_cycles=3,
            test_command=test_command,
            antigravity=_AlwaysApprovePlanner(),
        )
        orch.executor = mock_executor

        result = orch.run("Implement value() to return 42 in `core.py`")

        # The Watcher must override the planner's premature approval and force
        # a real second cycle driven by Watcher evidence.
        reviews = [
            h for h in result.history if h.get("event") == "review_completed"
        ]
        assert reviews[0]["approved"] is False
        assert result.cycles_used == 2
        assert result.success is True
        assert result.final_decision is not None
        assert result.final_decision.approved is True
