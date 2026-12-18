"""Unit tests for WatcherAgent independent verification."""

import os
import tempfile
import subprocess
import pytest
from watcher_agent.watcher import (
    WatcherAgent,
    git_head_revision,
    is_documentation_task,
)


def test_watcher_detects_changes_and_passes():
    with tempfile.TemporaryDirectory() as td:
        subprocess.run(["git", "init"], cwd=td, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=td, check=True)
        subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=td, check=True)

        # Baseline file
        p = os.path.join(td, "hello.py")
        with open(p, "w") as f:
            f.write("def hello(): pass\n")
        subprocess.run(["git", "add", "."], cwd=td, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=td, check=True)

        # Make a change
        with open(p, "w") as f:
            f.write("def hello(): return 'world'\n")

        # Configure watcher with a passing test command (e.g. python -c "exit(0)")
        watcher = WatcherAgent(working_directory=td, test_command='python -c "exit(0)"')
        result = watcher.verify(expected_files=["hello.py"])

        assert result.passed is True
        assert "hello.py" in result.files_changed
        assert "return 'world'" in result.git_diff
        assert result.test_exit_code == 0


def test_watcher_fails_on_empty_diff():
    with tempfile.TemporaryDirectory() as td:
        subprocess.run(["git", "init"], cwd=td, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=td, check=True)
        subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=td, check=True)

        p = os.path.join(td, "hello.py")
        with open(p, "w") as f:
            f.write("def hello(): pass\n")
        subprocess.run(["git", "add", "."], cwd=td, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=td, check=True)

        # No modifications made!
        watcher = WatcherAgent(working_directory=td, test_command='python -c "exit(0)"')
        result = watcher.verify()

        assert result.passed is False
        assert any("no changes detected" in err.lower() for err in result.errors)


def test_watcher_fails_on_failing_test():
    with tempfile.TemporaryDirectory() as td:
        subprocess.run(["git", "init"], cwd=td, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=td, check=True)
        subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=td, check=True)

        p = os.path.join(td, "hello.py")
        with open(p, "w") as f:
            f.write("def hello(): pass\n")
        subprocess.run(["git", "add", "."], cwd=td, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=td, check=True)

        # Make a change
        with open(p, "w") as f:
            f.write("def hello(): return 'wrong'\n")

        # Failing test command
        watcher = WatcherAgent(working_directory=td, test_command='python -c "exit(1)"')
        result = watcher.verify()

        assert result.passed is False
        assert result.test_exit_code == 1
        assert any("failed with exit code 1" in err.lower() for err in result.errors)


def _init_repo(td: str) -> None:
    subprocess.run(["git", "init"], cwd=td, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=td, check=True)
    subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=td, check=True)


def test_baseline_keeps_changes_visible_after_agent_commits():
    with tempfile.TemporaryDirectory() as td:
        _init_repo(td)
        path = os.path.join(td, "hello.py")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("def hello(): pass\n")
        subprocess.run(["git", "add", "."], cwd=td, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=td, check=True)

        baseline = git_head_revision(td)
        assert baseline

        # Simulate the coding agent committing its own work.
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("def hello():\n    return 'world'\n")
        subprocess.run(["git", "add", "."], cwd=td, check=True)
        subprocess.run(["git", "commit", "-m", "agent work"], cwd=td, check=True)

        watcher = WatcherAgent(
            working_directory=td,
            test_command='python -c "exit(0)"',
            baseline_ref=baseline,
        )
        result = watcher.verify(expected_files=["hello.py"])

        assert result.passed is True
        assert "hello.py" in result.files_changed
        assert "return 'world'" in result.git_diff
        assert result.evidence["baseline_ref"] == baseline


def test_docs_only_rejected_for_implementation_task():
    with tempfile.TemporaryDirectory() as td:
        _init_repo(td)
        with open(os.path.join(td, "hello.py"), "w", encoding="utf-8") as handle:
            handle.write("def hello(): pass\n")
        subprocess.run(["git", "add", "."], cwd=td, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=td, check=True)
        baseline = git_head_revision(td)

        with open(os.path.join(td, "README.md"), "w", encoding="utf-8") as handle:
            handle.write("# Notes\n\n" + "\n".join(f"Detail line {i}" for i in range(10)) + "\n")

        watcher = WatcherAgent(
            working_directory=td,
            test_command='python -c "exit(0)"',
            baseline_ref=baseline,
        )
        result = watcher.verify(task="implement a real API", allow_docs_only=False)

        assert result.passed is False
        assert any("documentation" in err.lower() for err in result.errors)


def test_substantive_docs_only_accepted_for_audit_task():
    with tempfile.TemporaryDirectory() as td:
        _init_repo(td)
        with open(os.path.join(td, "hello.py"), "w", encoding="utf-8") as handle:
            handle.write("def hello(): pass\n")
        subprocess.run(["git", "add", "."], cwd=td, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=td, check=True)
        baseline = git_head_revision(td)

        with open(os.path.join(td, "AUDIT_VERIFICATION_REPORT.md"), "w", encoding="utf-8") as handle:
            handle.write(
                "# Audit verification report\n\n"
                + "\n".join(f"- Verified audit item {i} with file evidence" for i in range(10))
                + "\n"
            )

        task = "verify which patches are done in AUDIT.md"
        assert is_documentation_task(task, ["AUDIT_VERIFICATION_REPORT.md"])

        watcher = WatcherAgent(
            working_directory=td,
            test_command='python -c "exit(0)"',
            baseline_ref=baseline,
        )
        result = watcher.verify(
            task=task,
            expected_files=["AUDIT_VERIFICATION_REPORT.md"],
            allow_docs_only=True,
        )

        assert result.passed is True
        assert result.evidence["docs_only"] is True
        assert result.evidence["docs_allowed"] is True


def test_trivial_docs_only_change_is_not_accepted():
    with tempfile.TemporaryDirectory() as td:
        _init_repo(td)
        with open(os.path.join(td, "hello.py"), "w", encoding="utf-8") as handle:
            handle.write("def hello(): pass\n")
        subprocess.run(["git", "add", "."], cwd=td, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=td, check=True)
        baseline = git_head_revision(td)

        with open(os.path.join(td, "REPORT.md"), "w", encoding="utf-8") as handle:
            handle.write("# Report\n")

        watcher = WatcherAgent(
            working_directory=td,
            test_command='python -c "exit(0)"',
            baseline_ref=baseline,
        )
        result = watcher.verify(task="audit REPORT.md", allow_docs_only=True)

        assert result.passed is False
        assert result.evidence["docs_allowed"] is False


def test_is_documentation_task_requires_doc_plan():
    assert is_documentation_task("write the audit report", ["REPORT.md"])
    assert not is_documentation_task("write the audit report", ["src/service.py"])
    assert not is_documentation_task("fix the login bug", ["README.md"])


def test_watcher_rejects_changes_inside_opencode_directory():
    with tempfile.TemporaryDirectory() as td:
        _init_repo(td)
        with open(os.path.join(td, "app.py"), "w", encoding="utf-8") as handle:
            handle.write("def run(): return 1\n")
        subprocess.run(["git", "add", "."], cwd=td, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=td, check=True)

        oc_dir = os.path.join(td, ".opencode")
        os.makedirs(oc_dir, exist_ok=True)
        with open(os.path.join(oc_dir, "generated.py"), "w", encoding="utf-8") as handle:
            handle.write("def leaked(): return 99\n")

        watcher = WatcherAgent(working_directory=td, test_command='python -c "exit(0)"')
        result = watcher.verify()

        assert result.passed is False
        assert ".opencode/generated.py" in result.evidence["opencode_paths"]
        assert any(".opencode" in err for err in result.errors)


def test_watcher_verify_subdirectory_scopes_git_diff_to_cwd():
    with tempfile.TemporaryDirectory() as td:
        _init_repo(td)
        sub = os.path.join(td, "sub")
        os.makedirs(sub)
        with open(os.path.join(td, "root.py"), "w", encoding="utf-8") as handle:
            handle.write("root = 1\n")
        with open(os.path.join(sub, "mod.py"), "w", encoding="utf-8") as handle:
            handle.write("val = 1\n")
        subprocess.run(["git", "add", "."], cwd=td, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=td, check=True)

        # Modify both root.py and sub/mod.py; Watcher pointed at sub/ must only see mod.py.
        with open(os.path.join(td, "root.py"), "w", encoding="utf-8") as handle:
            handle.write("root = 2\n")
        with open(os.path.join(sub, "mod.py"), "w", encoding="utf-8") as handle:
            handle.write("val = 2\n")

        watcher = WatcherAgent(working_directory=sub, test_command='python -c "exit(0)"')
        result = watcher.verify(expected_files=["mod.py"])

        assert result.passed is True
        assert result.files_changed == ["mod.py"]
