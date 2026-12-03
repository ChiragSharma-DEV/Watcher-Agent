"""Tests for the real Antigravity CLI wrapper (no real CLI execution)."""

import json
import os
import subprocess

import pytest

from watcher_agent.antigravity_cli import (
    MAX_PROMPT_CHARS,
    WINDOWS_COMMAND_LINE_LIMIT,
    AntigravityCLI,
    AntigravityNotFoundError,
    AntigravityResult,
    build_plan_prompt,
    build_review_prompt,
    extract_json_object,
    fit_prompt,
    parse_agy_output,
)
from watcher_agent.project_context import ProjectContext


def test_parse_agy_json_output_with_embedded_plan():
    plan = {
        "analysis": "needs backend",
        "files_to_modify": ["src/db.py"],
        "steps": ["write db"],
        "acceptance_criteria": ["tests pass"],
        "backend_requirements": ["sqlite"],
        "mock_risks": ["mock db"],
        "opencode_instruction": "implement sqlite persistence",
    }
    raw = json.dumps(
        {
            "conversation_id": "abc-123",
            "status": "SUCCESS",
            "response": json.dumps(plan),
        }
    )
    parsed = parse_agy_output(raw)
    assert parsed["status"] == "SUCCESS"
    assert parsed["structured"]["files_to_modify"] == ["src/db.py"]


def test_parse_agy_output_with_log_noise():
    raw = (
        "some log line\n"
        '{"conversation_id":"c1","status":"SUCCESS","response":"PONG"}\n'
    )
    parsed = parse_agy_output(raw)
    assert parsed["response"] == "PONG"


def test_extract_json_object_finds_last_object():
    text = 'prefix {"a": 1} middle {"b": 2} suffix'
    assert extract_json_object(text) == {"b": 2}


def test_build_plan_prompt_contains_task_and_context():
    ctx = ProjectContext(root="/tmp/demo", task="Add auth")
    prompt = build_plan_prompt("Add real auth", ctx)
    assert "Add real auth" in prompt
    assert "/tmp/demo" in prompt
    assert "opencode_instruction" in prompt
    assert "mock" in prompt.lower()
    # Antigravity must not attempt tool calls in print/plan mode: a denied
    # command produces an empty response and blocks orchestration.
    assert "Do not use any tools" in prompt
    assert "Do not run commands" in prompt


def test_build_review_prompt_contains_evidence():
    prompt = build_review_prompt(
        task="Add persistence",
        plan={"steps": ["persist"]},
        git_diff="+json.dump(data, f)",
        test_command=["python", "-m", "pytest", "-q"],
        test_output="1 passed",
        watcher_status="PASS",
        watcher_findings=[],
        cycle=2,
        previous_reviews=[{"approved": False}],
    )
    assert "Add persistence" in prompt
    assert "json.dump" in prompt
    assert "1 passed" in prompt
    assert "cycle" in prompt.lower()
    assert "Do not use any tools" in prompt
    assert "WATCHER AUTHORITY" in prompt


def test_watcher_agy_shim_is_rejected(tmp_path):
    shim = tmp_path / "agy.exe"
    shim.write_bytes(b"stub")
    (tmp_path / "watcher.exe").write_bytes(b"stub")
    assert AntigravityCLI._looks_like_watcher_shim(str(shim)) is True
    assert AntigravityCLI._validate_candidate(str(shim)) is False


def test_explicit_missing_antigravity_command_raises():
    with pytest.raises(AntigravityNotFoundError):
        AntigravityCLI._resolve_command("definitely-not-agy-xyz-12345")


def test_build_command_is_argument_list_not_shell():
    cli = object.__new__(AntigravityCLI)
    cli.command = "C:/fake/agy.exe"
    cli.working_directory = "C:/project"
    cli.model = None
    cli.mode = "plan"
    cli.timeout_seconds = 120
    cmd = cli.build_command("prompt text")
    assert isinstance(cmd, list)
    assert cmd[0].endswith("agy.exe")
    assert "--print" in cmd
    assert "--output-format" in cmd
    assert "prompt text" in cmd
    assert "--add-dir" in cmd


def test_fit_prompt_preserves_head_and_tail():
    prompt = "HEAD\n" + ("x" * 50000) + "\nTAIL"
    fitted = fit_prompt(prompt, max_chars=5000)
    assert len(fitted) <= 5000
    assert fitted.startswith("HEAD")
    assert fitted.endswith("TAIL")
    assert "truncated" in fitted


def test_build_command_stays_under_windows_limit():
    cli = object.__new__(AntigravityCLI)
    cli.command = "C:/fake/agy.exe"
    cli.working_directory = "C:/project"
    cli.model = None
    cli.mode = "plan"
    cli.timeout_seconds = 900
    cmd = cli.build_command("x" * 60000)
    # The prompt argument must fit the OS limit on its own, and the joined
    # command line must stay under the real CreateProcess limit.
    assert len(cmd[2]) <= MAX_PROMPT_CHARS
    assert len(subprocess.list2cmdline(cmd)) < WINDOWS_COMMAND_LINE_LIMIT


def test_plan_prompt_for_large_context_stays_bounded():
    ctx = ProjectContext(root="/tmp/demo", task="verify AUDIT.md")
    ctx.key_files["AUDIT.md"] = "# Audit\n" + ("line\n" * 30000)
    prompt = build_plan_prompt("verify AUDIT.md", ctx)
    fitted = fit_prompt(prompt)
    assert len(fitted) <= MAX_PROMPT_CHARS
    assert "opencode_instruction" in fitted
    assert "Do not use any tools" in fitted


def test_request_structured_retries_transient_empty_response(monkeypatch):
    cli = object.__new__(AntigravityCLI)
    cli.max_attempts = 3
    cli._logger = lambda _msg: None
    responses = [
        AntigravityResult(success=True, exit_code=0, response_text=""),
        AntigravityResult(
            success=True, exit_code=0, response_text='{"approved": true, "reason": "ok"}'
        ),
    ]
    monkeypatch.setattr(cli, "run_prompt", lambda prompt: responses.pop(0))
    decision, raw = cli._request_structured("prompt", "review")
    assert decision["approved"] is True
    assert raw.success is True
    assert responses == []


def test_request_structured_fails_after_attempts(monkeypatch):
    from watcher_agent.antigravity_cli import AntigravityPlanningError

    cli = object.__new__(AntigravityCLI)
    cli.max_attempts = 2
    cli._logger = lambda _msg: None
    monkeypatch.setattr(
        cli,
        "run_prompt",
        lambda prompt: AntigravityResult(success=True, exit_code=0, response_text=""),
    )
    with pytest.raises(AntigravityPlanningError):
        cli._request_structured("prompt", "planning")


def test_pyproject_does_not_install_agy_script():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, "pyproject.toml"), "r", encoding="utf-8") as f:
        text = f.read()
    scripts = text.split("[project.scripts]", 1)[1].split("[", 1)[0]
    assert "watcher =" in scripts
    assert "agy =" not in scripts
