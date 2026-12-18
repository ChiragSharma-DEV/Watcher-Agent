"""Unit tests for safe command handling and secret redaction."""

import os
import tempfile

import pytest

from watcher_agent.safe_commands import (
    UnsafeCommandError,
    detect_build_command,
    detect_test_command,
    display_command,
    find_disallowed_write_paths,
    intent_to_add_untracked,
    is_generated_path,
    is_opencode_internal_path,
    is_path_within_directory,
    map_windows_node_shim,
    redact_secrets,
    resolve_executable_args,
    split_command,
    validate_command,
)


def test_split_command_preserves_quoted_python_code():
    parts = split_command('python -c "import core; assert core.value() == 42"')
    assert parts == ["python", "-c", "import core; assert core.value() == 42"]


def test_validate_command_allows_code_with_semicolons_inside_argument():
    parts = validate_command('python -c "import core; assert core.value() == 42"')
    assert parts[0] == "python"
    assert "assert" in parts[2]


def test_split_command_preserves_windows_backslash_paths():
    parts = split_command(r"python -m pytest C:\Users\me\project\tests -q")
    assert parts == ["python", "-m", "pytest", r"C:\Users\me\project\tests", "-q"]


def test_split_command_preserves_quoted_windows_path_with_spaces():
    parts = split_command(
        'python -m pytest "C:\\Users\\me\\my project\\tests" -q'
    )
    assert parts == [
        "python",
        "-m",
        "pytest",
        "C:\\Users\\me\\my project\\tests",
        "-q",
    ]


def test_validate_command_allows_external_acceptance_path():
    parts = validate_command(
        r"python -m pytest C:\Users\me\project\tests -q"
    )
    assert parts[-2].endswith("tests")


def test_validate_command_rejects_shell_chaining():
    with pytest.raises(UnsafeCommandError):
        validate_command('python -c "exit(0)" && rm -rf /')


def test_validate_command_rejects_destructive_program():
    with pytest.raises(UnsafeCommandError):
        validate_command("rm -rf build")


def test_validate_command_rejects_non_allowlisted_program():
    with pytest.raises(UnsafeCommandError):
        validate_command("curl https://example.com")


def test_validate_command_rejects_destructive_git():
    with pytest.raises(UnsafeCommandError):
        validate_command("git reset --hard")
    with pytest.raises(UnsafeCommandError):
        validate_command("git clean -fdx")


def test_validate_command_allows_readonly_git():
    assert validate_command("git status --short") == ["git", "status", "--short"]


def test_detect_test_command_for_python_project():
    with tempfile.TemporaryDirectory() as td:
        os.makedirs(os.path.join(td, "tests"))
        with open(os.path.join(td, "pyproject.toml"), "w", encoding="utf-8") as f:
            f.write("[tool.pytest.ini_options]\n")
        with open(os.path.join(td, "tests", "test_app.py"), "w", encoding="utf-8") as f:
            f.write("def test_ok():\n    assert True\n")
        assert detect_test_command(td) == ["python", "-m", "pytest", "-q"]


def test_detect_build_command_for_node_project():
    with tempfile.TemporaryDirectory() as td:
        with open(os.path.join(td, "package.json"), "w", encoding="utf-8") as f:
            f.write('{"scripts": {"build": "tsc", "test": "jest"}}')
        assert detect_build_command(td) == ["npm", "run", "build"]


def test_display_command_round_trip():
    assert display_command('python -c "import core; assert core.value() == 42"')


def test_generated_paths_are_excluded_from_evidence():
    assert is_generated_path("src/__pycache__/ledger.cpython-311.pyc")
    assert is_generated_path("node_modules/pkg/index.js")
    assert is_generated_path("dist/app.js")
    assert is_generated_path("coverage.log")
    assert not is_generated_path("src/ledger.py")
    assert not is_generated_path("tests/test_ledger.py")


def test_intent_to_add_excludes_generated_files(tmp_path):
    import subprocess

    td = str(tmp_path)
    subprocess.run(["git", "init"], cwd=td, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=td, check=True)
    subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=td, check=True)
    with open(os.path.join(td, "tracked.py"), "w", encoding="utf-8") as f:
        f.write("x = 1\n")
    subprocess.run(["git", "add", "."], cwd=td, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=td, check=True)

    os.makedirs(os.path.join(td, "src"), exist_ok=True)
    os.makedirs(os.path.join(td, "src", "__pycache__"), exist_ok=True)
    with open(os.path.join(td, "src", "new.py"), "w", encoding="utf-8") as f:
        f.write("y = 2\n")
    with open(
        os.path.join(td, "src", "__pycache__", "new.cpython-311.pyc"), "wb"
    ) as f:
        f.write(b"\x00\x01")

    marked = intent_to_add_untracked(td)
    assert "src/new.py" in marked
    assert all("__pycache__" not in name for name in marked)
    diff = subprocess.run(
        ["git", "diff", "HEAD"], cwd=td, capture_output=True, text=True, check=True
    ).stdout
    assert "src/new.py" in diff
    assert "__pycache__" not in diff


def test_map_windows_node_shim_maps_npm_to_node_cli(tmp_path):
    tmp = str(tmp_path)
    (tmp_path / "node_modules" / "npm" / "bin").mkdir(parents=True)
    (tmp_path / "node.exe").write_bytes(b"")
    cli = tmp_path / "node_modules" / "npm" / "bin" / "npm-cli.js"
    cli.write_text("// npm cli\n", encoding="utf-8")
    shim = tmp_path / "npm.cmd"
    shim.write_text("@ECHO OFF\n", encoding="utf-8")

    mapped = map_windows_node_shim(str(shim), ["run", "build"])

    assert mapped == [str(tmp_path / "node.exe"), str(cli), "run", "build"]


def test_map_windows_node_shim_returns_none_for_unknown_program(tmp_path):
    shim = tmp_path / "mvn.cmd"
    shim.write_text("@ECHO OFF\n", encoding="utf-8")
    assert map_windows_node_shim(str(shim), ["test"]) is None


@pytest.mark.skipif(os.name != "nt", reason="Windows shim resolution only")
def test_resolve_executable_args_maps_npm_shim(tmp_path):
    (tmp_path / "node_modules" / "npm" / "bin").mkdir(parents=True)
    (tmp_path / "node.exe").write_bytes(b"")
    cli = tmp_path / "node_modules" / "npm" / "bin" / "npm-cli.js"
    cli.write_text("// npm cli\n", encoding="utf-8")
    shim = tmp_path / "npm.cmd"
    shim.write_text("@ECHO OFF\n", encoding="utf-8")

    resolved = resolve_executable_args([str(shim), "run", "build"])

    assert resolved[0] == str(tmp_path / "node.exe")
    assert resolved[1] == str(cli)
    assert resolved[2:] == ["run", "build"]


def test_redact_secrets():
    text = (
        "API_KEY=supersecret123\n"
        "password: hunter2\n"
        "Authorization: Bearer abcdefghijklmnop\n"
        "postgres://user:pass@host/db\n"
    )
    cleaned = redact_secrets(text)
    assert "supersecret123" not in cleaned
    assert "hunter2" not in cleaned
    assert "abcdefghijklmnop" not in cleaned
    assert "user:pass" not in cleaned
    assert "***REDACTED***" in cleaned


def test_is_opencode_internal_path():
    assert is_opencode_internal_path(".opencode/config.json")
    assert is_opencode_internal_path(r"sub\.opencode\generated.py")
    assert is_opencode_internal_path(r"C:\Users\me\.OPENCODE\plan\notes.md")
    assert not is_opencode_internal_path("src/opencode_helper.py")
    assert not is_opencode_internal_path("my.opencode_backup/app.py")
    assert not is_opencode_internal_path("")


def test_is_path_within_directory(tmp_path):
    project = tmp_path / "project"
    sibling = tmp_path / "project_other"
    project.mkdir()
    sibling.mkdir()

    assert is_path_within_directory("src/app.py", str(project))
    assert is_path_within_directory(str(project / "src" / "app.py"), str(project))
    assert not is_path_within_directory("../project_other/leak.py", str(project))
    assert not is_path_within_directory(str(sibling / "leak.py"), str(project))


def test_find_disallowed_write_paths(tmp_path):
    project = tmp_path / "workspace"
    project.mkdir()
    outside = tmp_path / "outside.py"
    paths = [
        "src/valid.py",
        r".opencode\bad.py",
        "nested/.opencode/tool.js",
        str(outside),
        str(project / "tests" / "test_valid.py"),
    ]
    assert find_disallowed_write_paths(paths, str(project)) == sorted(
        [
            ".opencode/bad.py",
            "nested/.opencode/tool.js",
            str(outside).replace("\\", "/"),
        ]
    )
