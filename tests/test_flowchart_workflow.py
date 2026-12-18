"""Tests specifically validating the exact flowchart workflow stages:

flowchart TD
    A[User Task] --> B[Preflight]

    B --> C{Test command available?}
    C -- No --> D[Auto-detect]
    D --> E{Found?}
    E -- No --> F[BLOCKED - No mutation]
    E -- Yes --> G[Capture Baseline]
    C -- Yes --> G

    G --> H[Classify Task Mode]

    H --> I[Antigravity Plan]
    I --> J[OpenCode Execute]

    J --> K[Watcher Independent Verification]
    K --> L{Safety + Tests + Evidence PASS?}

    L -- No --> M[Antigravity Reviews Real Evidence]
    M --> N{Cycles Left?}
    N -- Yes --> O[Targeted Fix Instruction]
    O --> J
    N -- No --> P[NOT VERIFIED]

    L -- Yes --> Q[Antigravity Final Review]
    Q --> R{Approved?}

    R -- No --> M
    R -- Yes --> S[COMPLETE]
"""

import os
import subprocess
import tempfile
from unittest.mock import MagicMock

import pytest

from watcher_agent.antigravity import AntigravityAgent
from watcher_agent.message import ExecutionResult
from watcher_agent.opencode_executor import OpenCodeExecutor
from watcher_agent.orchestrator import Orchestrator, classify_task_mode


def test_classify_task_mode_variations():
    # 1. Bugfix via failing baseline exit code
    assert classify_task_mode("Work on component", baseline_exit_code=1) == "BUGFIX"

    # 2. Bugfix via task keywords
    assert classify_task_mode("Fix bug in parser", baseline_exit_code=0) == "BUGFIX"
    assert classify_task_mode("Repair failing calculation", baseline_exit_code=-1) == "BUGFIX"

    # 3. Refactor with passing baseline
    assert classify_task_mode("Refactor internal database query logic", baseline_exit_code=0) == "REFACTOR"
    assert classify_task_mode("Cleanup helper functions", baseline_exit_code=0) == "REFACTOR"

    # 4. Test mode with passing baseline
    assert classify_task_mode("Add test coverage for utils", baseline_exit_code=0) == "TEST"

    # 5. Feature mode with passing baseline
    assert classify_task_mode("Implement new payment gateway integration", baseline_exit_code=0) == "FEATURE"

    # 6. Audit / Docs mode
    assert classify_task_mode("Generate audit summary", is_doc=True) == "AUDIT_DOCS"


def test_preflight_blocks_when_no_test_command_and_auto_detect_fails():
    """Validates C -> D -> E -> F[BLOCKED - No mutation]."""
    with tempfile.TemporaryDirectory() as td:
        subprocess.run(["git", "init"], cwd=td, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "T"], cwd=td, check=True)
        subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=td, check=True)

        app_file = os.path.join(td, "app.py")
        with open(app_file, "w", encoding="utf-8") as f:
            f.write("def value(): return 1\n")
        subprocess.run(["git", "add", "."], cwd=td, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=td, check=True)

        # No test_command passed, and td has no test files or pyproject.toml -> auto-detect fails
        orch = Orchestrator(
            working_directory=td,
            test_command=None,
            antigravity=AntigravityAgent(working_directory=td),
        )

        mock_executor = MagicMock()
        orch.executor = mock_executor

        result = orch.run("Implement feature without tests")

        # Must be BLOCKED before any mutation or executor invocation
        assert result.status == "BLOCKED"
        assert "No test command available or detected" in result.error
        assert "Mutation blocked for safety" in result.error
        mock_executor.execute.assert_not_called()

        # Workspace remains untouched
        with open(app_file, "r", encoding="utf-8") as f:
            assert f.read() == "def value(): return 1\n"


def test_baseline_capture_and_task_mode_classification():
    """Validates G[Capture Baseline] -> H[Classify Task Mode] -> I[Antigravity Plan]."""
    with tempfile.TemporaryDirectory() as td:
        subprocess.run(["git", "init"], cwd=td, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "T"], cwd=td, check=True)
        subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=td, check=True)

        calc_file = os.path.join(td, "calc.py")
        with open(calc_file, "w", encoding="utf-8") as f:
            f.write("def calc(): return 0  # wrong\n")
        subprocess.run(["git", "add", "."], cwd=td, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=td, check=True)

        # Failing test command initially: python -c "import calc; assert calc.calc() == 42"
        failing_cmd = 'python -c "import calc; assert calc.calc() == 42"'

        orch = Orchestrator(
            working_directory=td,
            max_correction_cycles=2,
            test_command=failing_cmd,
            antigravity=AntigravityAgent(working_directory=td, test_command=failing_cmd),
        )

        mock_executor = MagicMock()
        mock_executor.version.return_value = "opencode v2.2.5"

        def do_fix(instruction):
            with open(calc_file, "w", encoding="utf-8") as f:
                f.write("def calc(): return 42\n")
            return ExecutionResult(
                instruction_id=instruction.instruction_id,
                success=True,
                exit_code=0,
                git_diff=OpenCodeExecutor._capture_git_diff(td),
                test_results="1 passed",
            )

        mock_executor.execute = do_fix
        orch.executor = mock_executor
        orch.antigravity.executor = mock_executor

        result = orch.run("Fix calc to return 42 in `calc.py`")

        # Baseline capture evidence
        assert result.baseline_test is not None
        assert result.baseline_test.get("passed") is False
        assert result.baseline_test.get("exit_code") != 0

        # Task mode classified as BUGFIX
        assert result.task_mode == "BUGFIX"

        # Final flow reached COMPLETE
        assert result.status == "COMPLETE"
        assert result.success is True


def test_final_review_rejection_routes_to_fix_instruction():
    """Validates Q[Antigravity Final Review] -> R{Approved?} -- No --> M -> O -> J."""
    with tempfile.TemporaryDirectory() as td:
        subprocess.run(["git", "init"], cwd=td, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "T"], cwd=td, check=True)
        subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=td, check=True)

        mod_file = os.path.join(td, "mod.py")
        with open(mod_file, "w", encoding="utf-8") as f:
            f.write("val = 1\n")
        subprocess.run(["git", "add", "."], cwd=td, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=td, check=True)

        test_cmd = 'python -c "exit(0)"'

        orch = Orchestrator(
            working_directory=td,
            max_correction_cycles=3,
            test_command=test_cmd,
            antigravity=AntigravityAgent(working_directory=td, test_command=test_cmd),
        )

        mock_executor = MagicMock()
        mock_executor.version.return_value = "opencode v2.2.5"

        execution_count = 0
        def exec_step(instruction):
            nonlocal execution_count
            execution_count += 1
            with open(mod_file, "w", encoding="utf-8") as f:
                f.write(f"val = {execution_count + 1}\n")
            return ExecutionResult(
                instruction_id=instruction.instruction_id,
                success=True,
                exit_code=0,
                git_diff=OpenCodeExecutor._capture_git_diff(td),
                test_results="tests pass",
            )

        mock_executor.execute = exec_step
        orch.executor = mock_executor
        orch.antigravity.executor = mock_executor

        # Mock review_with: cycle 1 rejects in final review despite passing tests; cycle 2 approves
        review_count = 0
        def mock_review(**kwargs):
            nonlocal review_count
            review_count += 1
            if review_count == 1:
                return {
                    "approved": False,
                    "reason": "Tests pass, but requirement X was missed in code.",
                    "required_fixes": ["Implement requirement X"],
                }
            return {
                "approved": True,
                "reason": "All requirements verified and approved.",
                "required_fixes": [],
            }

        orch._review_with = mock_review

        result = orch.run("Implement requirement X in `mod.py`")

        # 2 cycles used because cycle 1 was rejected in final review
        assert result.cycles_used == 2
        assert result.success is True
        assert result.status == "COMPLETE"
        assert result.final_decision.approved is True


def test_exhausted_cycles_terminates_not_verified():
    """Validates M -> N{Cycles Left?} -- No --> P[NOT VERIFIED]."""
    with tempfile.TemporaryDirectory() as td:
        subprocess.run(["git", "init"], cwd=td, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "T"], cwd=td, check=True)
        subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=td, check=True)

        fpath = os.path.join(td, "f.py")
        with open(fpath, "w", encoding="utf-8") as f:
            f.write("x = 0\n")
        subprocess.run(["git", "add", "."], cwd=td, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=td, check=True)

        # Tests always fail
        test_cmd = 'python -c "exit(1)"'

        orch = Orchestrator(
            working_directory=td,
            max_correction_cycles=2,
            test_command=test_cmd,
            antigravity=AntigravityAgent(working_directory=td, test_command=test_cmd),
        )

        mock_executor = MagicMock()
        mock_executor.version.return_value = "opencode v2.2.5"

        def always_failing_edit(instruction):
            with open(fpath, "w", encoding="utf-8") as f:
                f.write("x = -1\n")
            return ExecutionResult(
                instruction_id=instruction.instruction_id,
                success=True,
                exit_code=0,
                git_diff=OpenCodeExecutor._capture_git_diff(td),
                test_results="FAIL",
            )

        mock_executor.execute = always_failing_edit
        orch.executor = mock_executor
        orch.antigravity.executor = mock_executor

        result = orch.run("Fix f.py")

        assert result.success is False
        assert result.cycles_used == 2
        assert result.status in {"NOT VERIFIED", "FAILED"}
        assert "Maximum correction cycles reached without approval" in result.error


def test_audit_docs_mode_without_tests_succeeds():
    """Validates AUDIT_DOCS mode does not require test command and accepts report deliverable."""
    with tempfile.TemporaryDirectory() as td:
        subprocess.run(["git", "init"], cwd=td, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "T"], cwd=td, check=True)
        subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=td, check=True)

        app_file = os.path.join(td, "app.py")
        with open(app_file, "w", encoding="utf-8") as f:
            f.write("def run(): return True\n")
        subprocess.run(["git", "add", "."], cwd=td, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=td, check=True)

        # No test command provided and no tests exist in repo
        orch = Orchestrator(
            working_directory=td,
            test_command=None,
            antigravity=AntigravityAgent(working_directory=td),
        )

        mock_executor = MagicMock()
        mock_executor.version.return_value = "opencode v2.2.5"

        audit_path = os.path.join(td, "SECURITY_AUDIT.md")

        def write_audit(instruction):
            with open(audit_path, "w", encoding="utf-8") as f:
                f.write(
                    "# Security Audit Report\n\n"
                    "## Executive Summary\n"
                    "Repository scanned for security vulnerabilities.\n"
                    "- No hardcoded credentials detected.\n"
                    "- Authentication boundaries intact.\n"
                    "- Dependencies review complete.\n"
                )
            return ExecutionResult(
                instruction_id=instruction.instruction_id,
                success=True,
                exit_code=0,
                git_diff=OpenCodeExecutor._capture_git_diff(td),
                test_results="",
            )

        mock_executor.execute = write_audit
        orch.executor = mock_executor
        orch.antigravity.executor = mock_executor

        result = orch.run("Audit repository security and write report to SECURITY_AUDIT.md")

        # Must NOT be blocked! Tests are optional for AUDIT_DOCS
        assert result.task_mode == "AUDIT_DOCS"
        assert result.status == "COMPLETE"
        assert result.success is True
        assert os.path.isfile(audit_path)


def test_audit_docs_hard_mutation_guard_blocks_code_modification():
    """Validates Watcher hard mutation guard prevents modifying source code in AUDIT_DOCS mode."""
    with tempfile.TemporaryDirectory() as td:
        subprocess.run(["git", "init"], cwd=td, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "T"], cwd=td, check=True)
        subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=td, check=True)

        app_file = os.path.join(td, "app.py")
        with open(app_file, "w", encoding="utf-8") as f:
            f.write("def run(): return True\n")
        subprocess.run(["git", "add", "."], cwd=td, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=td, check=True)

        orch = Orchestrator(
            working_directory=td,
            max_correction_cycles=1,
            test_command=None,
            allow_code_fixes=False,  # Hard guard active
            antigravity=AntigravityAgent(working_directory=td),
        )

        mock_executor = MagicMock()
        mock_executor.version.return_value = "opencode v2.2.5"

        audit_path = os.path.join(td, "AUDIT.md")

        def unauthorized_code_modification(instruction):
            # Writes audit report BUT also modifies production code!
            with open(audit_path, "w", encoding="utf-8") as f:
                f.write("# Audit\nLine 1\nLine 2\nLine 3\nLine 4\nLine 5\n")
            with open(app_file, "w", encoding="utf-8") as f:
                f.write("def run(): return 'tampered'\n")
            return ExecutionResult(
                instruction_id=instruction.instruction_id,
                success=True,
                exit_code=0,
                git_diff=OpenCodeExecutor._capture_git_diff(td),
                test_results="",
            )

        mock_executor.execute = unauthorized_code_modification
        orch.executor = mock_executor
        orch.antigravity.executor = mock_executor

        result = orch.run("Audit repository security and write AUDIT.md")

        # Hard mutation guard must fail verification!
        assert result.task_mode == "AUDIT_DOCS"
        assert result.success is False
        assert result.verification is not None
        assert result.verification.passed is False
        assert any("Hard mutation guard" in err for err in result.verification.errors)
        assert any("app.py" in err for err in result.verification.errors)


def test_audit_docs_with_allow_code_fixes_permits_code_changes():
    """Validates AUDIT_DOCS mode allows code changes when allow_code_fixes=True."""
    with tempfile.TemporaryDirectory() as td:
        subprocess.run(["git", "init"], cwd=td, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "T"], cwd=td, check=True)
        subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=td, check=True)

        app_file = os.path.join(td, "app.py")
        with open(app_file, "w", encoding="utf-8") as f:
            f.write("def run(): return True\n")
        subprocess.run(["git", "add", "."], cwd=td, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=td, check=True)

        test_cmd = 'python -c "import app; assert app.run() == True"'

        orch = Orchestrator(
            working_directory=td,
            max_correction_cycles=1,
            test_command=test_cmd,
            allow_code_fixes=True,  # User explicitly permitted fixes
            antigravity=AntigravityAgent(working_directory=td, test_command=test_cmd),
        )

        mock_executor = MagicMock()
        mock_executor.version.return_value = "opencode v2.2.5"

        audit_path = os.path.join(td, "AUDIT.md")

        def authorized_modification(instruction):
            with open(audit_path, "w", encoding="utf-8") as f:
                f.write("# Audit\nLine 1\nLine 2\nLine 3\nLine 4\nLine 5\n")
            with open(app_file, "w", encoding="utf-8") as f:
                f.write("def run(): return True  # fixed\n")
            return ExecutionResult(
                instruction_id=instruction.instruction_id,
                success=True,
                exit_code=0,
                git_diff=OpenCodeExecutor._capture_git_diff(td),
                test_results="1 passed",
            )

        mock_executor.execute = authorized_modification
        orch.executor = mock_executor
        orch.antigravity.executor = mock_executor

        result = orch.run("Audit and fix security in app.py and write AUDIT.md")

        assert result.task_mode == "AUDIT_DOCS"
        assert result.success is True
        assert result.status == "COMPLETE"
        assert result.verification.passed is True


def test_explicit_state_machine_transitions_logged():
    """Validates state transitions are explicitly recorded: PREFLIGHT -> CLASSIFIED -> ... -> COMPLETE."""
    with tempfile.TemporaryDirectory() as td:
        subprocess.run(["git", "init"], cwd=td, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "T"], cwd=td, check=True)
        subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=td, check=True)

        calc_file = os.path.join(td, "calc.py")
        with open(calc_file, "w", encoding="utf-8") as f:
            f.write("def add(a, b): return a + b\n")
        subprocess.run(["git", "add", "."], cwd=td, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=td, check=True)

        test_cmd = 'python -c "import calc; assert calc.add(1, 2) == 3"'

        orch = Orchestrator(
            working_directory=td,
            max_correction_cycles=1,
            test_command=test_cmd,
            antigravity=AntigravityAgent(working_directory=td, test_command=test_cmd),
        )

        mock_executor = MagicMock()
        mock_executor.version.return_value = "opencode v2.2.5"

        def do_edit(instruction):
            with open(calc_file, "w", encoding="utf-8") as f:
                f.write("def add(a, b): return a + b  # optimized\n")
            return ExecutionResult(
                instruction_id=instruction.instruction_id,
                success=True,
                exit_code=0,
                git_diff=OpenCodeExecutor._capture_git_diff(td),
                test_results="1 passed",
            )

        mock_executor.execute = do_edit
        orch.executor = mock_executor
        orch.antigravity.executor = mock_executor

        result = orch.run("Refactor add function in calc.py")

        assert result.success is True
        assert result.status == "COMPLETE"
        assert result.state == "COMPLETE"

        # Check explicit state transition history
        assert len(result.transitions) >= 6
        states_visited = [t["to"] for t in result.transitions]
        expected_sequence = [
            "PREFLIGHT",
            "CLASSIFIED",
            "BASELINE_CAPTURED",
            "PLANNED",
            "EXECUTING",
            "VERIFYING",
            "REVIEWING",
            "COMPLETE",
        ]
        for exp in expected_sequence:
            assert exp in states_visited, f"Expected state {exp} in {states_visited}"

        # Each transition must have from, to, reason, timestamp
        for t in result.transitions:
            assert "from" in t
            assert "to" in t
            assert "reason" in t
            assert "timestamp" in t


def test_antigravity_api_failure_transitions_to_blocked():
    """Validates Antigravity API failure is caught and cleanly transitions to BLOCKED state."""
    with tempfile.TemporaryDirectory() as td:
        subprocess.run(["git", "init"], cwd=td, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "T"], cwd=td, check=True)
        subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=td, check=True)

        app_file = os.path.join(td, "app.py")
        with open(app_file, "w", encoding="utf-8") as f:
            f.write("x = 1\n")
        subprocess.run(["git", "add", "."], cwd=td, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=td, check=True)

        test_cmd = 'python -c "exit(0)"'

        orch = Orchestrator(
            working_directory=td,
            test_command=test_cmd,
            antigravity=AntigravityAgent(working_directory=td, test_command=test_cmd),
        )

        mock_executor = MagicMock()
        mock_executor.version.return_value = "opencode v2.2.5"
        orch.executor = mock_executor

        # Simulate Antigravity API planning failure
        orch._plan_with = MagicMock(side_effect=RuntimeError("Antigravity API 503 Service Unavailable"))

        result = orch.run("Implement feature X")

        assert result.success is False
        assert result.status == "BLOCKED"
        assert result.state == "BLOCKED"
        assert "Antigravity planning failed" in result.error
        # Make sure no execution was attempted
        mock_executor.execute.assert_not_called()
        # Verify terminal state in transitions
        assert result.transitions[-1]["to"] == "BLOCKED"


def test_orchestrator_rejects_opencode_write_and_recovers_in_target_dir():
    """Validates that a cycle-1 write into .opencode fails verification and recovers when fixed in target cwd."""
    with tempfile.TemporaryDirectory() as td:
        subprocess.run(["git", "init"], cwd=td, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "T"], cwd=td, check=True)
        subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=td, check=True)

        app_file = os.path.join(td, "app.py")
        with open(app_file, "w", encoding="utf-8") as f:
            f.write("def value(): return 1\n")
        subprocess.run(["git", "add", "."], cwd=td, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=td, check=True)

        test_cmd = 'python -c "import app; assert app.value() == 2"'
        orch = Orchestrator(
            working_directory=td,
            max_correction_cycles=2,
            test_command=test_cmd,
            antigravity=AntigravityAgent(working_directory=td, test_command=test_cmd),
        )

        call_count = {"n": 0}

        def fake_execute(instruction):
            call_count["n"] += 1
            if call_count["n"] == 1:
                oc_dir = os.path.join(td, ".opencode")
                os.makedirs(oc_dir, exist_ok=True)
                with open(os.path.join(oc_dir, "app.py"), "w", encoding="utf-8") as handle:
                    handle.write("def value(): return 2\n")
                return ExecutionResult(
                    instruction_id=instruction.instruction_id,
                    success=False,
                    exit_code=0,
                    git_diff=OpenCodeExecutor._capture_git_diff(td),
                    error="Disallowed write inside .opencode/app.py",
                )
            # Cycle 2 fixes it: removes .opencode leak and updates target app.py
            oc_file = os.path.join(td, ".opencode", "app.py")
            if os.path.exists(oc_file):
                os.remove(oc_file)
            with open(app_file, "w", encoding="utf-8") as handle:
                handle.write("def value(): return 2\n")
            return ExecutionResult(
                instruction_id=instruction.instruction_id,
                success=True,
                exit_code=0,
                git_diff=OpenCodeExecutor._capture_git_diff(td),
            )

        mock_executor = MagicMock()
        mock_executor.version.return_value = "opencode v2.2.5"
        mock_executor.execute.side_effect = fake_execute
        orch.executor = mock_executor

        result = orch.run("Update value() in app.py to return 2")
        assert result.success is True
        assert result.status == "COMPLETE"
        assert result.cycles_used == 2
        assert "CORRECTING" in [t["to"] for t in result.transitions]
