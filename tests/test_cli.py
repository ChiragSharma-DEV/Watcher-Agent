"""Tests for the watcher CLI surface and dry-run safety."""

import os
import subprocess
import sys

import pytest

from watcher_agent.cli import build_parser, main


def test_parser_program_is_watcher():
    parser = build_parser()
    assert parser.prog == "watcher"


def test_parser_run_defaults_to_current_directory():
    parser = build_parser()
    args = parser.parse_args(["run", "Do task"])
    assert args.command == "run"
    assert args.dir is None
    assert args.max_cycles == 3
    assert args.dry_run is False
    assert args.standalone is True


def test_parser_no_standalone_flag():
    parser = build_parser()
    args = parser.parse_args(["run", "Do task", "--no-standalone"])
    assert args.standalone is False


def test_cli_defaults_to_caller_cwd(tmp_path, monkeypatch):
    from watcher_agent.cli import _resolve_dir

    monkeypatch.chdir(tmp_path)
    assert _resolve_dir(None) == str(tmp_path.resolve())


def test_parser_supports_required_flags():
    parser = build_parser()
    args = parser.parse_args(
        [
            "run",
            "Do task",
            "--dir",
            "my-project",
            "--max-cycles",
            "4",
            "--test-command",
            "python -m pytest -q",
            "--opencode-command",
            "C:/tools/opencode.exe",
            "--antigravity-command",
            "C:/tools/agy.exe",
            "--model",
            "provider/model",
            "--dry-run",
            "--standalone",
        ]
    )
    assert args.dir == "my-project"
    assert args.max_cycles == 4
    assert args.test_command == "python -m pytest -q"
    assert args.opencode_command == "C:/tools/opencode.exe"
    assert args.antigravity_command == "C:/tools/agy.exe"
    assert args.model == "provider/model"
    assert args.dry_run is True
    assert args.standalone is True


def test_parser_plan_and_verify_flags():
    parser = build_parser()
    plan = parser.parse_args(["plan", "Do task", "--dir", "proj"])
    verify = parser.parse_args(["verify", "--dir", "proj", "--require-backend", "--json"])
    assert plan.command == "plan"
    assert plan.dir == "proj"
    assert verify.require_backend is True
    assert verify.json is True


def test_max_cycles_validation_exits():
    with pytest.raises(SystemExit):
        main(["run", "Do task", "--max-cycles", "99"])
    with pytest.raises(SystemExit):
        main(["run", "Do task", "--max-cycles", "0"])


def test_unsafe_test_command_is_rejected_by_parser():
    with pytest.raises(SystemExit):
        main(["run", "Do task", "--test-command", "rm -rf build"])


def test_verify_dry_run_does_not_execute(tmp_path):
    td = str(tmp_path)
    subprocess.run(["git", "init"], cwd=td, check=True, capture_output=True)
    assert main(["verify", "--dir", td, "--dry-run", "--test-command", 'python -c "exit(1)"']) == 0


def test_run_dry_run_does_not_modify_project(tmp_path):
    td = str(tmp_path)
    subprocess.run(["git", "init"], cwd=td, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=td, check=True)
    subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=td, check=True)
    with open(os.path.join(td, "app.py"), "w", encoding="utf-8") as f:
        f.write("def value():\n    return 1\n")
    subprocess.run(["git", "add", "."], cwd=td, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=td, check=True)

    rc = main(
        [
            "run",
            "Add real backend persistence",
            "--dir",
            td,
            "--dry-run",
            "--opencode-command",
            sys.executable,
        ]
    )
    assert rc == 0
    status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=td, capture_output=True, text=True, check=True
    )
    assert status.stdout.strip() == ""
