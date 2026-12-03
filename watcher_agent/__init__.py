"""Watcher Agent - real Antigravity -> OpenCode -> Watcher orchestration.

Roles:
- Antigravity CLI (``agy``): primary reasoning, planning, and evidence review.
- OpenCode CLI (``opencode``): implementation executor.
- Watcher: independent, evidence-based verification gate.

The user-facing command is ``watcher`` (never ``agy``).
"""

__version__ = "0.2.0"

from .message import CodingInstruction, ExecutionResult, ImplementationPlan, ReviewDecision
from .watcher import VerificationResult, WatcherAgent

__all__ = [
    "__version__",
    "CodingInstruction",
    "ExecutionResult",
    "ImplementationPlan",
    "ReviewDecision",
    "VerificationResult",
    "WatcherAgent",
]
