"""Deprecated module alias for :mod:`watcher_agent.cli`.

The user-facing command is ``watcher``. This alias exists only for backwards
compatibility with older imports/tests; it does not install an ``agy`` script.
"""

from __future__ import annotations

from .cli import build_parser, main

__all__ = ["build_parser", "main"]

if __name__ == "__main__":
    raise SystemExit(main())
