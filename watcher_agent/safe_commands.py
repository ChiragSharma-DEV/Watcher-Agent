"""Safe subprocess command handling, detection, and secret redaction.

Rules enforced here:
- Never use ``shell=True``.
- Commands are tokenised into argument lists.
- Shell operators are rejected outright.
- Only an allowlist of well-known build/test/package managers may run.
- Destructive git / filesystem operations are rejected.
- Secrets are redacted before anything is logged or persisted.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
from typing import Sequence


class UnsafeCommandError(ValueError):
    """Raised when a command is not safe to execute without a shell."""


# Programs that may be used as acceptance/build commands.
ALLOWED_PROGRAMS: frozenset[str] = frozenset(
    {
        "python",
        "python3",
        "py",
        "pytest",
        "tox",
        "nox",
        "coverage",
        "pip",
        "pip3",
        "uv",
        "poetry",
        "hatch",
        "ruff",
        "mypy",
        "black",
        "node",
        "npm",
        "npx",
        "pnpm",
        "yarn",
        "bun",
        "deno",
        "vitest",
        "jest",
        "mocha",
        "playwright",
        "tsc",
        "eslint",
        "prettier",
        "go",
        "cargo",
        "rustc",
        "dotnet",
        "mvn",
        "gradle",
        "gradlew",
        "make",
        "cmake",
        "ctest",
        "php",
        "composer",
        "ruby",
        "rake",
        "bundle",
        "swift",
        "dart",
        "flutter",
    }
)

# Git subcommands that are read-only / safe for evidence collection.
SAFE_GIT_SUBCOMMANDS: frozenset[str] = frozenset(
    {
        "status",
        "diff",
        "log",
        "show",
        "rev-parse",
        "ls-files",
        "add",
        "branch",
        "remote",
        "describe",
        "config",
        "check-ignore",
    }
)

# Git operations that mutate or destroy history/working tree.
DANGEROUS_GIT_ARGS: tuple[tuple[str, ...], ...] = (
    ("reset", "--hard"),
    ("clean", "-fd"),
    ("clean", "-fdx"),
    ("clean", "-xdf"),
    ("checkout", "--"),
    ("push", "--force"),
    ("push", "-f"),
    ("rebase", "-i"),
    ("filter-branch",),
    ("update-ref", "-d"),
)

DANGEROUS_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"(^|\s)rm\s+-[a-z]*[rf]",
        r"(^|\s)rmdir\s+/s",
        r"(^|\s)del\s+/[fq]",
        r"(^|\s)format\s+[a-z]:",
        r"(^|\s)diskpart\b",
        r"(^|\s)shutdown\b",
        r"(^|\s)mkfs\b",
        r"(^|\s)dd\s+if=",
        r"(^|\s)chmod\s+777\s+/",
        r"(^|\s)(sudo|runas)\b",
        r"(^|\s)powershell\b.*\b(remove-item|rm)\b",
        r"(^|\s)cmd(\.exe)?\s+/c\b",
        r"(^|\s)invoke-expression\b",
        r"(^|\s)iex\b",
        r"(^|\s)curl\b.*\|\s*(sh|bash)",
        r"(^|\s)wget\b.*\|\s*(sh|bash)",
        r">\s*/dev/sd",
        r"(^|\s)drop\s+database\b",
    )
)

_SHELL_OPERATOR_RE = re.compile(r"[;&|<>\n\r]|\$\(|`")
_QUOTED_RE = re.compile(r'"[^"]*"|\'[^\']*\'')

_GENERATED_DIRS = (
    "__pycache__",
    "node_modules",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    ".nox",
    ".venv",
    "venv",
    "dist",
    "build",
    "target",
    ".next",
    ".nuxt",
    ".watcher",
)
_GENERATED_FILE_RE = re.compile(
    r"\.(pyc|pyo|pyd|class|o|obj|so|dll|dylib|log|tmp|temp|swp|swo|lock)$",
    re.IGNORECASE,
)


def is_generated_path(path: str) -> bool:
    """Return True for build caches/artifacts that are not implementation evidence."""
    normalized = str(path).replace("\\", "/").strip("/")
    parts = normalized.split("/")
    if any(part.lower() in _GENERATED_DIRS for part in parts[:-1]):
        return True
    if parts and parts[-1].lower() in _GENERATED_DIRS:
        return True
    return bool(_GENERATED_FILE_RE.search(normalized))


def is_opencode_internal_path(path: str) -> bool:
    """Return True if ``path`` targets any ``.opencode`` directory."""
    normalized = str(path).replace("\\", "/").strip("/")
    if not normalized:
        return False
    parts = [part.lower() for part in normalized.split("/") if part]
    return ".opencode" in parts


def is_path_within_directory(path: str, working_directory: str) -> bool:
    """Return True if ``path`` resolves inside ``working_directory``."""
    raw = str(path or "").strip()
    if not raw:
        return True
    base = os.path.abspath(os.path.expanduser(working_directory))
    expanded = os.path.expanduser(raw)
    if os.path.isabs(expanded):
        candidate = os.path.abspath(expanded)
    else:
        candidate = os.path.abspath(os.path.join(base, expanded))
    try:
        common = os.path.commonpath([os.path.normcase(base), os.path.normcase(candidate)])
    except ValueError:
        return False
    return common == os.path.normcase(base)


def find_disallowed_write_paths(
    paths: Sequence[str], working_directory: str
) -> list[str]:
    """Return paths that write inside ``.opencode`` or escape ``working_directory``."""
    disallowed: set[str] = set()
    for path in paths:
        item = str(path or "").strip()
        if not item:
            continue
        if is_opencode_internal_path(item) or not is_path_within_directory(
            item, working_directory
        ):
            disallowed.add(item.replace("\\", "/"))
    return sorted(disallowed)


def intent_to_add_untracked(root: str, timeout: int = 30) -> list[str]:
    """Mark non-generated untracked files intent-to-add so diffs include them.

    Returns the list of files that were marked. Generated caches/artifacts
    (``__pycache__``, ``.pyc``, ``node_modules``, ...) are deliberately
    excluded so they never pollute implementation evidence.
    """
    try:
        proc = subprocess.run(
            ["git", "ls-files", "--others", "--exclude-standard"],
            cwd=root,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    files = [
        name.strip()
        for name in (proc.stdout or "").splitlines()
        if name.strip() and not is_generated_path(name.strip())
    ]
    for start in range(0, len(files), 100):
        chunk = files[start : start + 100]
        try:
            subprocess.run(
                ["git", "add", "-N", "--", *chunk],
                cwd=root,
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=timeout,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    return files


def _strip_quoted(text: str) -> str:
    """Remove quoted segments so operators inside arguments are allowed."""
    return _QUOTED_RE.sub(" ", text)


def _strip_wrapping_quotes(token: str) -> str:
    """Remove one layer of matching surrounding quotes from a token."""
    if len(token) >= 2 and token[0] == token[-1] and token[0] in {"'", '"'}:
        return token[1:-1]
    return token


def split_command(command: str | Sequence[str]) -> list[str]:
    """Split a command string into an argument list without a shell.

    On Windows ``shlex`` must run in non-POSIX mode: POSIX mode treats
    backslashes as escapes, so a path such as
    ``C:\\Users\\me\\tests`` becomes ``C:Usersmetests``. Non-POSIX mode keeps
    backslashes and returns quoted tokens verbatim, so one layer of matching
    quotes is stripped afterwards.
    """
    if isinstance(command, (list, tuple)):
        parts = [str(p) for p in command]
    else:
        text = str(command).strip()
        if not text:
            raise UnsafeCommandError("Empty command.")
        if os.name == "nt":
            parts = [
                _strip_wrapping_quotes(token)
                for token in shlex.split(text, posix=False)
            ]
        else:
            parts = shlex.split(text, posix=True)
    if not parts:
        raise UnsafeCommandError("Empty command.")
    return parts


def _program_name(token: str) -> str:
    base = os.path.basename(token).lower()
    for suffix in (".exe", ".cmd", ".bat", ".ps1"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
    return base


# Windows npm-family CLIs are ``.cmd``/``.ps1`` shims that ``CreateProcess``
# cannot launch without a shell. Map them to the underlying Node entry point so
# the no-shell guarantee is preserved while still running the real tool.
_NODE_SHIM_ENTRYPOINTS: dict[str, tuple[str, ...]] = {
    "npm": ("node_modules", "npm", "bin", "npm-cli.js"),
    "npx": ("node_modules", "npm", "bin", "npx-cli.js"),
    "yarn": ("node_modules", "yarn", "bin", "yarn.js"),
    "pnpm": ("node_modules", "pnpm", "bin", "pnpm.cjs"),
}


def _node_binary_near(directory: str) -> str | None:
    """Return ``node.exe`` beside a shim, or the first ``node`` on PATH."""
    candidate = os.path.join(directory, "node.exe")
    if os.path.isfile(candidate):
        return candidate
    return shutil.which("node")


def map_windows_node_shim(
    program: str, args: Sequence[str]
) -> list[str] | None:
    """Translate a known Node package-manager shim to ``node <cli.js> ...``.

    Returns ``None`` when the program is not a known Node shim or its
    entry point cannot be located (for example a broken install).
    """
    entrypoint = _NODE_SHIM_ENTRYPOINTS.get(_program_name(program))
    if entrypoint is None:
        return None
    shim_dir = os.path.dirname(os.path.abspath(program))
    cli = os.path.normpath(os.path.join(shim_dir, *entrypoint))
    if not os.path.isfile(cli):
        return None
    node = _node_binary_near(shim_dir)
    if not node:
        return None
    return [node, cli, *[str(arg) for arg in args]]


def resolve_executable_args(command: str | Sequence[str]) -> list[str]:
    """Resolve a validated command to a directly executable argument list.

    On Windows, tokens such as ``npm`` resolve to ``.cmd`` shims that
    ``subprocess`` cannot execute without ``shell=True``. Known Node package
    managers are mapped to ``node <cli.js>`` instead. Every other command is
    returned unchanged so a missing tool fails loudly rather than silently
    falling back to a shell.
    """
    parts = [str(part) for part in command]
    if os.name != "nt" or not parts:
        return parts
    program = parts[0]
    if os.path.isfile(program):
        resolved = os.path.abspath(program)
    else:
        resolved = shutil.which(program)
    if not resolved:
        return parts
    if os.path.basename(resolved).lower().endswith((".exe", ".com")):
        return [resolved, *parts[1:]]
    mapped = map_windows_node_shim(resolved, parts[1:])
    if mapped:
        return mapped
    return [resolved, *parts[1:]]


def validate_command(command: str | Sequence[str]) -> list[str]:
    """Validate a command and return its argument list.

    Raises:
        UnsafeCommandError: if shell operators, destructive operations,
            or non-allowlisted programs are present.
    """
    text = command if isinstance(command, str) else None
    if text is not None and _SHELL_OPERATOR_RE.search(_strip_quoted(text)):
        raise UnsafeCommandError(
            f"Shell operators are not permitted in commands: {text!r}"
        )

    parts = split_command(command)
    raw = " ".join(parts)
    program = _program_name(parts[0])

    if program == "git":
        sub = parts[1] if len(parts) > 1 else ""
        if sub not in SAFE_GIT_SUBCOMMANDS:
            raise UnsafeCommandError(
                f"Git subcommand {sub!r} is not on the safe allowlist."
            )
        joined = " ".join(parts[1:]).lower()
        for dangerous in DANGEROUS_GIT_ARGS:
            if all(token in joined for token in dangerous):
                raise UnsafeCommandError(
                    f"Destructive git operation blocked: {' '.join(dangerous)}"
                )
        return parts

    if program not in ALLOWED_PROGRAMS:
        raise UnsafeCommandError(
            f"Program {program!r} is not on the command allowlist."
        )

    for pattern in DANGEROUS_PATTERNS:
        if pattern.search(raw):
            raise UnsafeCommandError(f"Destructive command blocked: {raw!r}")
    return parts


def display_command(command: str | Sequence[str]) -> str:
    """Return a copy-pasteable command string without executing anything."""
    try:
        return shlex.join(split_command(command))
    except UnsafeCommandError:
        return str(command)


# ----------------------------------------------------------------------
# Detection helpers
# ----------------------------------------------------------------------
def _read_json(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def detect_test_command(project_dir: str) -> list[str] | None:
    """Detect a sensible acceptance-test command for the project."""
    root = os.path.abspath(project_dir)
    has_python_marker = any(
        os.path.isfile(os.path.join(root, name))
        for name in ("pyproject.toml", "pytest.ini", "tox.ini", "setup.cfg", "setup.py")
    )
    tests_dir = os.path.join(root, "tests")
    has_test_files = os.path.isdir(tests_dir) or any(
        name.startswith("test_") and name.endswith(".py")
        for name in _safe_listdir(root)
    )
    if has_python_marker and has_test_files:
        return ["python", "-m", "pytest", "-q"]
    if has_test_files and any(
        name.endswith(".py") for name in _safe_listdir(root)
    ):
        return ["python", "-m", "pytest", "-q"]

    package_json = os.path.join(root, "package.json")
    if os.path.isfile(package_json):
        scripts = _read_json(package_json).get("scripts", {})
        test_script = scripts.get("test") if isinstance(scripts, dict) else None
        if isinstance(test_script, str) and test_script.strip():
            if "no test specified" not in test_script.lower():
                return ["npm", "test"]

    if os.path.isfile(os.path.join(root, "go.mod")):
        return ["go", "test", "./..."]
    if os.path.isfile(os.path.join(root, "Cargo.toml")):
        return ["cargo", "test"]
    if os.path.isfile(os.path.join(root, "Makefile")):
        try:
            with open(os.path.join(root, "Makefile"), "r", encoding="utf-8") as handle:
                text = handle.read()
            if re.search(r"^test\s*:", text, re.MULTILINE):
                return ["make", "test"]
        except OSError:
            pass
    return None


def detect_build_command(project_dir: str) -> list[str] | None:
    """Detect an optional build command for the project."""
    root = os.path.abspath(project_dir)
    package_json = os.path.join(root, "package.json")
    if os.path.isfile(package_json):
        scripts = _read_json(package_json).get("scripts", {})
        build_script = scripts.get("build") if isinstance(scripts, dict) else None
        if isinstance(build_script, str) and build_script.strip():
            return ["npm", "run", "build"]
    if os.path.isfile(os.path.join(root, "Cargo.toml")):
        return ["cargo", "build"]
    if os.path.isfile(os.path.join(root, "go.mod")):
        return ["go", "build", "./..."]
    return None


def _safe_listdir(path: str) -> list[str]:
    try:
        return sorted(os.listdir(path))
    except OSError:
        return []


# ----------------------------------------------------------------------
# Secret redaction
# ----------------------------------------------------------------------
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Order matters: specific token formats first, generic key=value last.
    (
        re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{8,}"),
        "Bearer ***REDACTED***",
    ),
    (
        re.compile(
            r"-----BEGIN (?:RSA |EC |OPENSSH |PGP )?PRIVATE KEY-----.*?"
            r"-----END (?:RSA |EC |OPENSSH |PGP )?PRIVATE KEY-----",
            re.DOTALL,
        ),
        "***REDACTED PRIVATE KEY***",
    ),
    (
        re.compile(r"(?i)(mongodb(?:\+srv)?|postgres(?:ql)?|mysql|redis)://[^\s\"']+"),
        r"\1://***REDACTED***",
    ),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|secret|token|password|passwd|pwd|authorization)"
            r"\s*[:=]\s*([\"']?)([^\s\"',;]{3,})\2"
        ),
        r"\1=***REDACTED***",
    ),
)


def redact_secrets(text: str) -> str:
    """Redact credentials from arbitrary text before logging/persisting."""
    if not text:
        return ""
    redacted = text
    for pattern, replacement in _SECRET_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    return redacted


def truncate(text: str, limit: int, marker: str = "\n... [truncated]") -> str:
    """Truncate text to a maximum length, keeping the beginning."""
    if limit <= 0 or len(text) <= limit:
        return text
    return text[:limit] + marker
