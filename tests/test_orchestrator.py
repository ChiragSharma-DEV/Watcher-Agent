"""Unit tests for Orchestrator flow and agy CLI parsing."""

import os
import subprocess
import tempfile
import pytest
from unittest.mock import MagicMock
from watcher_agent.orchestrator import Orchestrator, OrchestrationResult
from watcher_agent.opencode_executor import OpenCodeExecutor
from watcher_agent.message import ExecutionResult
from watcher_agent.antigravity import AntigravityAgent
from watcher_agent.cli import build_parser, main


def test_orchestrator_initialization():
    orch = Orchestrator(working_directory=os.getcwd(), max_correction_cycles=3)
    assert orch.max_correction_cycles == 3
    # Default mode is the REAL Antigravity CLI (resolved lazily at run time).
    assert orch._planner_mode == "real"
    assert orch.watcher is not None


def test_orchestrator_cycle_termination_on_approval():
    with tempfile.TemporaryDirectory() as td:
        subprocess.run(["git", "init"], cwd=td, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=td, check=True)
        subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=td, check=True)

        fpath = os.path.join(td, "main.py")
        with open(fpath, "w") as f:
            f.write("# baseline\n")
        subprocess.run(["git", "add", "."], cwd=td, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=td, check=True)

        orch = Orchestrator(
            working_directory=td,
            max_correction_cycles=3,
            test_command='python -c "exit(0)"',
            # Unit tests isolate the orchestrator from the real Antigravity CLI.
            antigravity=AntigravityAgent(
                working_directory=td,
                max_correction_cycles=3,
                test_command='python -c "exit(0)"',
            ),
        )

        # Mock the executor to simulate a successful first-cycle implementation
        mock_executor = MagicMock()
        def fake_execute(instruction):
            with open(fpath, "w") as f:
                f.write("def run(): return 42\n")
            return ExecutionResult(
                instruction_id=instruction.instruction_id,
                success=True,
                exit_code=0,
                git_diff=OpenCodeExecutor._capture_git_diff(td),
                test_results="1 passed",
            )
        mock_executor.version.return_value = "opencode v2.2.5"
        mock_executor.execute = fake_execute
        orch.executor = mock_executor
        orch.antigravity.executor = mock_executor

        result = orch.run("Implement run() returning 42 in `main.py`")

        assert result.success is True
        assert result.cycles_used == 1
        assert result.final_decision.approved is True
        assert result.verification.passed is True


def test_agy_cli_parser_plan():
    parser = build_parser()
    args = parser.parse_args(["plan", "Implement feature in `foo.py`"])
    assert args.command == "plan"
    assert args.task == "Implement feature in `foo.py`"


def test_agy_cli_parser_doctor():
    parser = build_parser()
    args = parser.parse_args(["doctor"])
    assert args.command == "doctor"


def test_agy_cli_parser_run():
    parser = build_parser()
    args = parser.parse_args(["run", "Do task", "--max-cycles", "4", "--standalone"])
    assert args.command == "run"
    assert args.task == "Do task"
    assert args.max_cycles == 4
    assert args.standalone is True
