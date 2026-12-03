"""Tests for project context collection (structure, git, redaction)."""

import os
import subprocess

from watcher_agent.project_context import collect_context


def _git(td: str, *args: str) -> None:
    subprocess.run(["git", *args], cwd=td, check=True, capture_output=True)


def _make_project(td: str) -> None:
    _git(td, "init")
    _git(td, "config", "user.name", "Test")
    _git(td, "config", "user.email", "test@test.com")
    os.makedirs(os.path.join(td, "src"))
    os.makedirs(os.path.join(td, "tests"))
    with open(os.path.join(td, "README.md"), "w", encoding="utf-8") as f:
        f.write("# Demo\n")
    with open(os.path.join(td, "src", "service.py"), "w", encoding="utf-8") as f:
        f.write("def value():\n    return 1\n")
    with open(os.path.join(td, "tests", "test_service.py"), "w", encoding="utf-8") as f:
        f.write("def test_value():\n    assert True\n")
    with open(os.path.join(td, ".env"), "w", encoding="utf-8") as f:
        f.write("API_KEY=supersecret123\n")
    with open(os.path.join(td, "pyproject.toml"), "w", encoding="utf-8") as f:
        f.write("[tool.pytest.ini_options]\n")
    _git(td, "add", ".")
    _git(td, "commit", "-m", "init")


def test_collect_context_structure_and_git(tmp_path):
    _make_project(str(tmp_path))
    ctx = collect_context(str(tmp_path), "Add service persistence for `src/service.py`")

    assert ctx.root == str(tmp_path)
    assert ctx.is_git_repo is True
    assert "src/service.py" in ctx.source_files
    assert "tests/test_service.py" in ctx.test_files
    assert "README.md" in ctx.key_files
    assert ctx.test_command == ["python", "-m", "pytest", "-q"]
    assert "python" in ctx.stack
    assert ctx.tree


def test_collect_context_redacts_secrets(tmp_path):
    _make_project(str(tmp_path))
    ctx = collect_context(str(tmp_path), "Work on the backend")
    prompt = ctx.to_prompt()
    assert "supersecret123" not in prompt
    # .env is not a key file, so the secret must not leak through any source file.
    for content in ctx.key_files.values():
        assert "supersecret123" not in content


def test_collect_context_rejects_missing_directory():
    try:
        collect_context("Z:/definitely/not/here", "task")
    except NotADirectoryError:
        pass
    else:  # pragma: no cover
        raise AssertionError("expected NotADirectoryError")


def test_task_referenced_audit_file_is_included(tmp_path):
    _make_project(str(tmp_path))
    audit = tmp_path / "PROJECT_PRODUCTION_AUDIT.md"
    audit.write_text(
        "# Project Audit\n\n## Phase 1: Backend\n- [x] done item\n- [ ] pending item\n",
        encoding="utf-8",
    )

    ctx = collect_context(
        str(tmp_path), "verify PROJECT_PRODUCTION_AUDIT.md actions"
    )

    assert "PROJECT_PRODUCTION_AUDIT.md" in ctx.key_files
    assert "Phase 1" in ctx.key_files["PROJECT_PRODUCTION_AUDIT.md"]
    assert any("Task-referenced" in note for note in ctx.notes)
    prompt = ctx.to_prompt()
    assert "PROJECT_PRODUCTION_AUDIT.md" in prompt
    assert "pending item" in prompt


def test_large_referenced_markdown_is_bounded(tmp_path):
    _make_project(str(tmp_path))
    audit = tmp_path / "BIG_AUDIT.md"
    audit.write_text(
        "# Big Audit\n" + ("filler line\n" * 30000) + "## Phase 99\n- [ ] final item\n",
        encoding="utf-8",
    )

    ctx = collect_context(str(tmp_path), "check BIG_AUDIT.md")
    content = ctx.key_files["BIG_AUDIT.md"]

    assert len(content) < 20000
    assert "DOCUMENT OUTLINE" in content
    assert "Phase 99" in content
    # The rendered prompt must stay within the context budget.
    assert len(ctx.to_prompt()) <= 22500
