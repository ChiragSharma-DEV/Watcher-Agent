"""``watcher`` command-line interface.

Usage (from any project directory):

    watcher doctor
    watcher plan "Describe the change"
    watcher run "Describe the change" --max-cycles 3
    watcher verify

The current working directory is the target project unless ``--dir`` is given.
The command is named ``watcher`` on purpose: ``agy`` belongs to the real
Antigravity CLI and must never be shadowed by this package.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from typing import Any, Optional, Sequence

from . import __version__
from .antigravity import AntigravityAgent
from .orchestrator import Orchestrator
from .safe_commands import (
    UnsafeCommandError,
    detect_build_command,
    detect_test_command,
    display_command,
    validate_command,
)
from .watcher import WatcherAgent


def _resolve_dir(value: str | None) -> str:
    """Resolve the target project directory (defaults to the current dir)."""
    path = os.path.abspath(os.path.expanduser(value or os.getcwd()))
    if not os.path.isdir(path):
        raise SystemExit(f"Target project directory does not exist: {path}")
    return path


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True, default=str))


def _cmd_run(args: argparse.Namespace) -> int:
    target = _resolve_dir(args.dir)
    logger = (lambda message: print(message, file=sys.stderr)) if args.json else print
    planner = None
    if args.offline_planner:
        planner = AntigravityAgent(
            working_directory=target,
            max_correction_cycles=args.max_cycles,
            test_command=args.test_command,
        )
        logger("[WATCHER] WARNING: --offline-planner is active; the real "
               "Antigravity CLI is NOT being used.")
    orchestrator = Orchestrator(
        working_directory=target,
        max_correction_cycles=args.max_cycles,
        test_command=args.test_command,
        build_command=args.build_command,
        opencode_command=args.opencode_command,
        antigravity_command=args.antigravity_command,
        model=args.model,
        opencode_model=getattr(args, "opencode_model", None),
        antigravity_model=getattr(args, "antigravity_model", None),
        standalone=args.standalone,
        dry_run=args.dry_run,
        antigravity=planner,
        logger=logger,
        allow_docs_only=True if args.allow_docs_only else None,
        allow_code_fixes=bool(getattr(args, "allow_code_fixes", False)),
    )
    try:
        result = orchestrator.run(args.task)
    except (OSError, ValueError, UnsafeCommandError) as exc:
        if args.json:
            _print_json({"success": False, "status": "BLOCKED", "error": str(exc)})
        else:
            print(f"[WATCHER] ERROR: {exc}", file=sys.stderr)
        return 2

    if args.json:
        _print_json(result.to_dict())
    else:
        _print_human_result(result)
    if result.status == "DRY RUN":
        return 0
    return 0 if result.success else 1


def _print_human_result(result: Any) -> None:
    print("")
    print("=" * 62)
    print(f"WATCHER RESULT: {result.status} (success={result.success})")
    print("=" * 62)
    if result.plan:
        print(f"Plan ID: {result.plan.plan_id}")
        print(f"Files in plan: {', '.join(result.plan.files_to_modify) or '(none)'}")
    if result.final_decision:
        print(f"Antigravity approved: {result.final_decision.approved}")
        if result.final_decision.feedback:
            print(f"Antigravity reason: {result.final_decision.feedback[:600]}")
    if result.verification:
        print(f"Watcher status: {result.verification.status}")
        print(f"Test exit code: {result.verification.test_exit_code}")
        print(
            "Files changed: "
            + (", ".join(result.verification.files_changed) or "(none)")
        )
        for warning in result.verification.warnings:
            print(f"  warning: {warning}")
        for error in result.verification.errors:
            print(f"  error: {error}")
        for note in result.verification.not_verified:
            print(f"  NOT VERIFIED: {note}")
    if result.error:
        print(f"Error: {result.error}")
    if result.artifacts_dir:
        print(f"Evidence artifacts: {result.artifacts_dir}")


def _cmd_plan(args: argparse.Namespace) -> int:
    target = _resolve_dir(args.dir)
    logger = (lambda message: print(message, file=sys.stderr)) if args.json else print
    planner = None
    if args.offline_planner:
        planner = AntigravityAgent(
            working_directory=target,
            max_correction_cycles=args.max_cycles,
            test_command=args.test_command,
        )
        logger("[WATCHER] WARNING: --offline-planner is active; the real "
               "Antigravity CLI is NOT being used.")
    orchestrator = Orchestrator(
        working_directory=target,
        max_correction_cycles=args.max_cycles,
        test_command=args.test_command,
        build_command=args.build_command,
        opencode_command=args.opencode_command,
        antigravity_command=args.antigravity_command,
        model=args.model,
        opencode_model=getattr(args, "opencode_model", None),
        antigravity_model=getattr(args, "antigravity_model", None),
        dry_run=True if args.dry_run else False,
        antigravity=planner,
        logger=logger,
    )
    if args.dry_run:
        result = orchestrator.run(args.task)
        if args.json:
            _print_json(result.to_dict())
        return 0 if result.status == "DRY RUN" else 1

    result = orchestrator.plan_only(args.task)
    payload = {
        "success": result.status == "PLANNED",
        "status": result.status,
        "task": result.task,
        "plan": result.plan_data,
        "error": result.error,
        "artifacts_dir": result.artifacts_dir,
    }
    if args.json:
        _print_json(payload)
    else:
        if result.plan_data:
            print(json.dumps(result.plan_data, indent=2, sort_keys=True, default=str))
            print(f"\nEvidence artifacts: {result.artifacts_dir}")
        if result.error:
            print(f"[WATCHER] ERROR: {result.error}", file=sys.stderr)
    return 0 if result.status == "PLANNED" else 1


def _cmd_verify(args: argparse.Namespace) -> int:
    target = _resolve_dir(args.dir)
    test_command = args.test_command
    build_command = args.build_command
    if test_command is None:
        test_command = detect_test_command(target)
    if build_command is None and args.build:
        build_command = detect_build_command(target)

    if args.dry_run:
        print(f"[WATCHER] Target project: {target}")
        print(f"[WATCHER] Baseline: {args.baseline or 'HEAD'}")
        print(
            "[WATCHER] Test command: "
            + (display_command(test_command) if test_command else "NONE DETECTED")
        )
        print(
            "[WATCHER] Build command: "
            + (display_command(build_command) if build_command else "NONE DETECTED")
        )
        print("[WATCHER] Dry run: no tests executed, no files modified.")
        return 0

    watcher = WatcherAgent(
        working_directory=target,
        test_command=test_command,
        build_command=build_command,
        baseline_ref=args.baseline,
    )
    try:
        result = watcher.verify(
            task=args.task,
            require_backend=True if args.require_backend else None,
            allow_docs_only=bool(args.allow_docs_only),
            allow_code_fixes=bool(getattr(args, "allow_code_fixes", False)),
        )
    except UnsafeCommandError as exc:
        result = None
        if args.json:
            _print_json({"passed": False, "status": "FAIL", "errors": [f"Blocked unsafe command: {exc}"]})
        else:
            print(f"[WATCHER] ERROR: {exc}", file=sys.stderr)
        return 2

    if args.json:
        _print_json(result.to_dict())
    else:
        print(f"[WATCHER] Target project: {target}")
        print(f"[WATCHER] {result.status} (passed={result.passed})")
        print(f"[WATCHER] Test exit code: {result.test_exit_code}")
        print(
            "[WATCHER] Files changed: "
            + (", ".join(result.files_changed) or "(none)")
        )
        for warning in result.warnings:
            print(f"[WATCHER] warning: {warning}")
        for error in result.errors:
            print(f"[WATCHER] error: {error}")
        for note in result.not_verified:
            print(f"[WATCHER] NOT VERIFIED: {note}")
        if result.test_output:
            print("--- Test output ---")
            print(result.test_output[:4000])
    return 0 if result.passed else 1


def _cmd_doctor(args: argparse.Namespace) -> int:
    from .antigravity_cli import AntigravityCLI, AntigravityNotFoundError
    from .opencode_executor import OpenCodeExecutor, OpenCodeNotFoundError

    target = _resolve_dir(args.dir)
    checks: dict[str, Any] = {}
    ok = True

    print("=== Watcher Agent Doctor ===")
    print(f"Watcher version: {__version__}")
    print(f"Target project: {target}")

    is_repo = _is_git_repo(target)
    print(f"Git repository: {'yes' if is_repo else 'NO (diff evidence unavailable)'}")
    test_cmd = detect_test_command(target)
    print(
        "Detected test command: "
        + (display_command(test_cmd) if test_cmd else "NONE")
    )
    checks["git_repo"] = is_repo
    checks["test_command"] = test_cmd

    # --- Real Antigravity CLI ---
    print("\n--- Antigravity CLI (real 'agy') ---")
    try:
        agy = AntigravityCLI(
            command=args.antigravity_command,
            working_directory=target,
        )
        print(f"Antigravity CLI: FOUND at {agy.command}")
        print(f"Antigravity version: {agy.version()}")
        print("Antigravity validation: real CLI fingerprint OK")
        checks["antigravity"] = {"available": True, "path": agy.command}
    except AntigravityNotFoundError as exc:
        print(f"Antigravity CLI: NOT FOUND / INVALID - {exc}")
        print("The Watcher command is 'watcher'; install the real Antigravity CLI separately.")
        checks["antigravity"] = {"available": False, "error": str(exc)}
        ok = False

    shim = _find_watcher_agy_shim()
    if shim:
        print(
            f"WARNING: an 'agy' shim from watcher-agent is installed at {shim}. "
            "This can shadow the real Antigravity CLI. Reinstall watcher-agent "
            "and remove that old shim."
        )
        checks["conflicting_agy_shim"] = shim

    # --- OpenCode CLI ---
    print("\n--- OpenCode CLI ---")
    try:
        executor = OpenCodeExecutor(
            command=args.opencode_command,
            working_directory=target,
        )
        print(f"OpenCode CLI: FOUND at {executor.command}")
        print(f"OpenCode version: {executor.version()}")
        print(f"OpenCode available: {executor.is_available()}")
        print("--- OpenCode auth / providers ---")
        auth = executor.auth_status()
        print(auth if auth else "(No active auth entries returned)")
        checks["opencode"] = {"available": True, "path": executor.command}
    except OpenCodeNotFoundError as exc:
        print(f"OpenCode CLI: NOT FOUND - {exc}")
        print("Install: npm install -g @opencode/cli")
        checks["opencode"] = {"available": False, "error": str(exc)}
        ok = False

    print("\n=== Doctor summary ===")
    print(f"Antigravity: {'OK' if checks.get('antigravity', {}).get('available') else 'MISSING'}")
    print(f"OpenCode:    {'OK' if checks.get('opencode', {}).get('available') else 'MISSING'}")
    print(f"Overall:     {'READY' if ok else 'NOT READY'}")
    if args.json:
        _print_json({"ready": ok, **checks})
    return 0 if ok else 1


def _is_git_repo(path: str) -> bool:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            cwd=path,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=20,
        )
        return proc.returncode == 0 and proc.stdout.strip() == "true"
    except (OSError, subprocess.SubprocessError):
        return False


def _find_watcher_agy_shim() -> str | None:
    """Find an installed ``agy`` console shim that belongs to this package."""
    for name in ("agy.exe", "agy.cmd", "agy"):
        found = shutil.which(name)
        if not found:
            continue
        directory = os.path.dirname(os.path.abspath(found))
        if any(
            os.path.isfile(os.path.join(directory, sibling))
            for sibling in ("watcher.exe", "watcher.cmd", "agy-script.py")
        ):
            return found
    return None


def _add_common_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--dir", default=None, help="Target project directory (default: current directory)")
    parser.add_argument("--test-command", default=None, help="Acceptance test command (no shell operators)")
    parser.add_argument("--build-command", default=None, help="Optional build command")
    parser.add_argument("--opencode-command", default=None, help="Path to the real opencode executable")
    parser.add_argument("--antigravity-command", default=None, help="Path to the real agy (Antigravity) executable")
    parser.add_argument("--model", default=None, help="Model passed to both CLIs")
    parser.add_argument("--opencode-model", default=None, help="Model passed specifically to OpenCode CLI")
    parser.add_argument("--antigravity-model", default=None, help="Model passed specifically to Antigravity CLI")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    parser.add_argument("--dry-run", action="store_true", help="Show what would run without executing CLIs or modifying files")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="watcher",
        description=(
            "Watcher Agent: real Antigravity CLI planning -> real OpenCode CLI "
            "implementation -> independent Watcher verification."
        ),
    )
    parser.add_argument("--version", action="version", version=f"watcher {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Run the full Antigravity -> OpenCode -> Watcher workflow")
    p_run.add_argument("task", help="Task description")
    p_run.add_argument("--max-cycles", type=int, default=3, help="Maximum correction cycles (1-20)")
    p_run.add_argument(
        "--standalone",
        action="store_true",
        default=True,
        help="Run OpenCode with an isolated private server rooted in --dir (default: enabled)",
    )
    p_run.add_argument(
        "--no-standalone",
        dest="standalone",
        action="store_false",
        help="Connect OpenCode to the shared background service instead of a private server",
    )
    p_run.add_argument("--offline-planner", action="store_true", help="Use the legacy heuristic planner instead of the real Antigravity CLI (not recommended)")
    p_run.add_argument(
        "--allow-docs-only",
        action="store_true",
        help="Explicitly accept substantive documentation-only deliverables (audit/report tasks)",
    )
    p_run.add_argument(
        "--allow-code-fixes",
        action="store_true",
        help="Allow modifying production code/dependencies during an AUDIT_DOCS task",
    )
    _add_common_flags(p_run)
    p_run.set_defaults(func=_cmd_run)

    p_plan = sub.add_parser("plan", help="Ask the real Antigravity CLI for an implementation plan")
    p_plan.add_argument("task", help="Task description")
    p_plan.add_argument("--max-cycles", type=int, default=3, help="Planned maximum correction cycles")
    p_plan.add_argument("--offline-planner", action="store_true", help="Use the legacy heuristic planner instead of the real Antigravity CLI (not recommended)")
    _add_common_flags(p_plan)
    p_plan.set_defaults(func=_cmd_plan)

    p_verify = sub.add_parser("verify", help="Run independent Watcher verification")
    p_verify.add_argument("--task", default=None, help="Original task text (used for backend-requirement detection)")
    p_verify.add_argument("--require-backend", action="store_true", help="Require backend/persistence implementation evidence")
    p_verify.add_argument("--build", action="store_true", help="Auto-detect and run a build command")
    p_verify.add_argument(
        "--allow-docs-only",
        action="store_true",
        help="Accept substantive documentation-only changes (audit/report tasks)",
    )
    p_verify.add_argument(
        "--allow-code-fixes",
        action="store_true",
        help="Allow modifying production code/dependencies during an AUDIT_DOCS task",
    )
    p_verify.add_argument(
        "--baseline",
        default=None,
        help="Git revision to diff against (default: current HEAD)",
    )
    p_verify.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_verify.add_argument("--dry-run", action="store_true", help="Show test/build commands without running them")
    p_verify.add_argument("--dir", default=None, help="Target project directory (default: current directory)")
    p_verify.add_argument("--test-command", default=None, help="Acceptance test command (no shell operators)")
    p_verify.add_argument("--build-command", default=None, help="Optional build command")
    p_verify.set_defaults(func=_cmd_verify)

    p_doctor = sub.add_parser("doctor", help="Check the real CLIs and environment")
    p_doctor.add_argument("--dir", default=None, help="Target project directory (default: current directory)")
    p_doctor.add_argument("--opencode-command", default=None, help="Path to the real opencode executable")
    p_doctor.add_argument("--antigravity-command", default=None, help="Path to the real agy (Antigravity) executable")
    p_doctor.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_doctor.set_defaults(func=_cmd_doctor)

    return parser


def _validate_args(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if getattr(args, "max_cycles", None) is not None:
        if not 1 <= args.max_cycles <= 20:
            parser.error("--max-cycles must be between 1 and 20")
    for attr in ("test_command", "build_command"):
        value = getattr(args, attr, None)
        if value:
            try:
                validate_command(value)
            except UnsafeCommandError as exc:
                parser.error(f"--{attr.replace('_', '-')}: {exc}")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _validate_args(parser, args)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
