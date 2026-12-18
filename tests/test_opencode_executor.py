"""Unit tests for OpenCodeExecutor."""

import os
import subprocess
import tempfile
from unittest.mock import patch

import pytest
from watcher_agent.opencode_executor import (
    OpenCodeExecutor,
    OpenCodeNotFoundError,
    _parse_opencode_output,
)
from watcher_agent.message import CodingInstruction


def test_parse_opencode_output_jsonl():
    raw_jsonl = (
        '{"type":"step_start","timestamp":100}\n'
        '{"type":"text","part":{"type":"text","text":"Done with task."}}\n'
        '{"type":"step_finish","part":{"reason":"stop"}}\n'
    )
    parsed = _parse_opencode_output(raw_jsonl)
    assert parsed.get("assistant_text") == "Done with task."


def test_parse_opencode_output_embedded_json():
    raw = (
        'Here is the result:\n'
        '{"success": true, "test_results": "2 passed", "error": null}\n'
    )
    parsed = _parse_opencode_output(raw)
    assert parsed.get("success") is True
    assert parsed.get("test_results") == "2 passed"


def test_parse_opencode_output_tool_errors():
    raw = (
        '{"type":"step_start"}\n'
        '{"type":"tool_use","part":{"state":{"status":"error","error":"File not found"}}}\n'
        '{"type":"step_finish"}\n'
    )
    parsed = _parse_opencode_output(raw)
    assert "File not found" in parsed.get("error", "")


def test_build_prompt():
    instr = CodingInstruction(
        instruction_id="inst-1",
        task="Implement greet()",
        files_to_modify=["src/greet.py"],
        expected_changes="Return 'hello'",
        acceptance_criteria="test_greet passes",
    )
    prompt = OpenCodeExecutor._build_prompt(instr)
    assert "Task: Implement greet()" in prompt
    assert "src/greet.py" in prompt
    assert "Return 'hello'" in prompt


def test_opencode_not_found():
    with pytest.raises(OpenCodeNotFoundError):
        OpenCodeExecutor._resolve_command("nonexistent_binary_xyz_12345")


def test_capture_git_diff_in_temp_repo():
    with tempfile.TemporaryDirectory() as td:
        subprocess.run(["git", "init"], cwd=td, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=td, check=True)
        subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=td, check=True)

        fpath = os.path.join(td, "file.txt")
        with open(fpath, "w") as f:
            f.write("v1\n")
        subprocess.run(["git", "add", "."], cwd=td, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=td, check=True)

        # Modify file
        with open(fpath, "w") as f:
            f.write("v2\n")

        diff = OpenCodeExecutor._capture_git_diff(td)
        assert "+v2" in diff
        assert "-v1" in diff


def test_build_command_defaults_to_standalone_isolation(tmp_path):
    exe = tmp_path / "opencode.exe"
    exe.write_text("", encoding="utf-8")
    executor = OpenCodeExecutor(command=str(exe), working_directory=str(tmp_path))
    instr = CodingInstruction(instruction_id="inst-2", task="Edit app.py")
    cmd = executor.build_command(instr)
    assert "--standalone" in cmd
    assert str(tmp_path.resolve()) in cmd[2]

    shared_executor = OpenCodeExecutor(
        command=str(exe), working_directory=str(tmp_path), standalone=False
    )
    assert "--standalone" not in shared_executor.build_command(instr)


def test_build_prompt_targets_directory_and_forbids_opencode(tmp_path):
    instr = CodingInstruction(
        instruction_id="inst-3",
        task="Implement module",
        working_directory=str(tmp_path),
    )
    prompt = OpenCodeExecutor._build_prompt(instr)
    assert f"Target working directory: {os.path.abspath(str(tmp_path))}" in prompt
    assert ".opencode" in prompt


def test_execute_blocks_opencode_and_escape_writes_and_allows_cwd_writes(tmp_path):
    wd = tmp_path / "project"
    wd.mkdir()
    subprocess.run(["git", "init"], cwd=str(wd), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=str(wd), check=True)
    subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=str(wd), check=True)
    (wd / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(wd), check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(wd), check=True, capture_output=True)

    exe = tmp_path / "opencode.exe"
    exe.write_text("", encoding="utf-8")
    executor = OpenCodeExecutor(command=str(exe), working_directory=str(wd))
    instr = CodingInstruction(
        instruction_id="inst-4",
        task="Update app.py",
        working_directory=str(wd),
    )

    # 1. Writing into .opencode inside wd must fail even if exit code is 0.
    def fake_write_opencode(*_args, **kwargs):
        cwd = kwargs["cwd"]
        oc_dir = os.path.join(cwd, ".opencode")
        os.makedirs(oc_dir, exist_ok=True)
        with open(os.path.join(oc_dir, "leaked.py"), "w", encoding="utf-8") as handle:
            handle.write("leak = True\n")
        return subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout='{"type":"tool_use","part":{"tool":"write","state":{"status":"completed","input":{"filePath":".opencode/leaked.py"}}}}\n',
            stderr="",
        )

    with patch("watcher_agent.opencode_executor.subprocess.run", side_effect=fake_write_opencode):
        bad_res = executor.execute(instr)
    assert bad_res.success is False
    assert ".opencode/leaked.py" in bad_res.error

    # Clean up .opencode before testing normal caller-directory write + read of ~/.opencode
    os.remove(os.path.join(str(wd), ".opencode", "leaked.py"))
    os.rmdir(os.path.join(str(wd), ".opencode"))

    def fake_write_in_cwd(*_args, **kwargs):
        cwd = kwargs["cwd"]
        with open(os.path.join(cwd, "app.py"), "w", encoding="utf-8") as handle:
            handle.write("x = 2\n")
        # Read-only access to ~/.opencode must NOT fail, while write to app.py succeeds.
        stdout = (
            '{"type":"tool_use","part":{"tool":"read","state":{"status":"completed","input":{"filePath":"C:/Users/chira/.opencode/config.json"}}}}\n'
            '{"type":"tool_use","part":{"tool":"write","state":{"status":"completed","input":{"filePath":"app.py"}}}}\n'
        )
        return subprocess.CompletedProcess(args=[], returncode=0, stdout=stdout, stderr="")

    with patch("watcher_agent.opencode_executor.subprocess.run", side_effect=fake_write_in_cwd):
        ok_res = executor.execute(instr)
    assert ok_res.success is True
    assert ok_res.error == ""
    assert not os.path.exists(os.path.join(str(wd), ".opencode"))
