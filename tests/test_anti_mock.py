"""Evidence-based anti-mock / anti-frontend-only verification tests."""

import os
import subprocess

import pytest

from watcher_agent.watcher import WatcherAgent, detect_backend_signals


def _git(td, *args):
    subprocess.run(["git", *args], cwd=td, check=True, capture_output=True)


def _init_repo(td, files):
    _git(td, "init")
    _git(td, "config", "user.name", "Test")
    _git(td, "config", "user.email", "test@test.com")
    for rel, content in files.items():
        path = os.path.join(td, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True) if os.path.dirname(path) else None
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
    _git(td, "add", ".")
    _git(td, "commit", "-m", "init")


def _write(td, rel, content):
    path = os.path.join(td, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True) if os.path.dirname(path) else None
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)


def test_detect_backend_signals():
    signals = detect_backend_signals(
        "Implement real authentication with database persistence and a REST API"
    )
    assert "authentication" in signals
    assert "database" in signals
    assert "persistence" in signals
    assert "api" in signals


def test_frontend_only_change_for_backend_task_is_not_verified(tmp_path):
    td = str(tmp_path)
    _init_repo(td, {"web/app.jsx": "export const App = () => null;\n"})
    _write(td, "web/app.jsx", "export const App = () => <div>done</div>;\n")

    watcher = WatcherAgent(td, test_command='python -c "exit(0)"')
    result = watcher.verify(task="Add real backend authentication and database persistence")

    assert result.passed is False
    assert result.status in {"FAIL", "NOT VERIFIED"}
    assert result.evidence["frontend_only"] is True
    assert any("backend" in note.lower() for note in result.not_verified + result.errors)


def test_test_only_change_is_rejected(tmp_path):
    td = str(tmp_path)
    _init_repo(
        td,
        {
            "src/service.py": "def value():\n    return 0\n",
            "tests/test_service.py": "def test_value():\n    assert True\n",
        },
    )
    _write(td, "tests/test_service.py", "def test_value():\n    assert False is False\n")

    watcher = WatcherAgent(td, test_command='python -c "exit(0)"')
    result = watcher.verify(task="Implement value() backend logic")

    assert result.passed is False
    assert result.evidence["test_only"] is True
    assert any("test files" in error.lower() for error in result.errors)


def test_mock_only_source_change_is_rejected(tmp_path):
    td = str(tmp_path)
    _init_repo(
        td,
        {
            "src/service.py": "def value():\n    return 0\n",
            "tests/test_service.py": "def test_value():\n    assert True\n",
        },
    )
    _write(
        td,
        "src/service.py",
        "from unittest.mock import MagicMock\n\n"
        "def value():\n"
        "    db = MagicMock()\n"
        "    db.query.return_value = 42\n"
        "    return db.query()\n",
    )

    watcher = WatcherAgent(td, test_command='python -c "exit(0)"')
    result = watcher.verify(task="Implement real database query in the backend service")

    assert result.passed is False
    assert result.evidence["mock_only"] is True
    assert any("mock" in error.lower() for error in result.errors)


def test_real_persistence_implementation_passes(tmp_path):
    td = str(tmp_path)
    _init_repo(
        td,
        {
            "src/store.py": "class Store:\n    def total(self):\n        return 0\n",
            "tests/test_store.py": "def test_total():\n    assert True\n",
        },
    )
    _write(
        td,
        "src/store.py",
        "import json\n"
        "from pathlib import Path\n\n"
        "class Store:\n"
        "    def __init__(self, path):\n"
        "        self.path = Path(path)\n\n"
        "    def add(self, amount):\n"
        "        data = []\n"
        "        if self.path.exists():\n"
        "            data = json.loads(self.path.read_text())\n"
        "        data.append(amount)\n"
        "        self.path.write_text(json.dumps(data))\n\n"
        "    def total(self):\n"
        "        if not self.path.exists():\n"
        "            return 0\n"
        "        return sum(json.loads(self.path.read_text()))\n",
    )

    test_cmd = (
        'python -c "from src.store import Store; '
        "s=Store('data.json'); s.add(5); s.add(7); "
        'assert Store(\'data.json\').total() == 12"'
    )
    watcher = WatcherAgent(td, test_command=test_cmd)
    result = watcher.verify(
        task="Implement real database persistence for the store backend",
        require_backend=True,
    )

    assert result.passed is True, result.errors + result.not_verified
    assert result.status == "PASS"
    assert result.evidence["backend_evidence"]
    assert result.test_exit_code == 0
