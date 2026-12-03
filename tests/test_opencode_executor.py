"""Unit tests for OpenCodeExecutor."""

import os
import tempfile
import subprocess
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
