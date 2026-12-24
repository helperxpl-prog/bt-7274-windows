"""
core/undo — Unified Undo package for BT-7274.

Combines:
  1. Legacy in-memory callable undo stack (`push_undo`, `undo_last`, `history`,
     `peek`, `can_undo`, `clear`, `MAX_DEPTH`) — previously in `core/undo.py`,
     preserved directly here so the `core/undo/` package never shadows it in
     either source checkouts or PyInstaller frozen bundles.
  2. Atomic ring-buffer Undo Ledger ("Time-Machine") from `core.undo.ledger`.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Callable

from core.undo.ledger import (
    DEFAULT_MAX_BYTES,
    DEFAULT_MAX_ENTRIES,
    UndoEntry,
    UndoLedger,
    UndoResult,
    UndoSummary,
    get_default_ledger,
)

# ── Legacy in-memory undo stack (backwards-compatible with actions/ & core/) ─
MAX_DEPTH = 10


@dataclass
class _Entry:
    label: str
    undo: Callable[[], str]
    at: float = field(default_factory=time.monotonic)


_stack: list[_Entry] = []
_lock = threading.Lock()


def push_undo(label: str, undo_fn: Callable[[], str]) -> None:
    """Record that `label` just happened and `undo_fn()` reverses it."""
    if not callable(undo_fn):
        return
    try:
        with _lock:
            _stack.append(_Entry(label=str(label)[:120], undo=undo_fn))
            while len(_stack) > MAX_DEPTH:
                _stack.pop(0)
    except Exception as exc:  # pragma: no cover
        print(f"[Undo] push failed: {exc}")


def can_undo() -> bool:
    with _lock:
        return bool(_stack)


def peek() -> str:
    """Label of the operation that `undo_last()` would reverse, or ''."""
    with _lock:
        return _stack[-1].label if _stack else ""


def history() -> list[str]:
    """Most recent first — used by the UI panel and the `undo` tool's list mode."""
    with _lock:
        return [e.label for e in reversed(_stack)]


def undo_last() -> str:
    """Reverse the most recent reversible operation on the callable undo stack."""
    with _lock:
        entry = _stack.pop() if _stack else None

    if entry is None:
        return (
            "There is nothing to undo. I only track things I changed myself — "
            "files I moved or wrote, and settings I adjusted."
        )

    try:
        detail = entry.undo() or ""
    except Exception as exc:
        return f"Could not undo '{entry.label}': {exc}"

    return f"Undone: {entry.label}." + (f" {detail}" if detail else "")


def clear() -> None:
    """Forget the stack on shutdown."""
    with _lock:
        _stack.clear()


__all__ = [
    # Atomic Undo Ledger
    "DEFAULT_MAX_BYTES",
    "DEFAULT_MAX_ENTRIES",
    "UndoEntry",
    "UndoLedger",
    "UndoResult",
    "UndoSummary",
    "get_default_ledger",
    # Legacy callable undo stack
    "MAX_DEPTH",
    "can_undo",
    "clear",
    "history",
    "peek",
    "push_undo",
    "undo_last",
]
