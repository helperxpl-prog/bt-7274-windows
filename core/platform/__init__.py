"""
core/platform/__init__.py — Cross-platform OS adapter factory for BT-7274.
"""
from __future__ import annotations

import platform
import threading
from typing import Optional

from core.platform.base import ActionResult, ActiveWindowInfo, PlatformAdapter, ProcessInfo, SystemStats

_LOCK = threading.Lock()
_ADAPTER: Optional[PlatformAdapter] = None


def create_platform_adapter(os_override: Optional[str] = None) -> PlatformAdapter:
    target = (os_override or platform.system() or "Linux").strip().lower()
    if target in ("windows", "win32"):
        from core.platform.windows import WindowsPlatformAdapter
        return WindowsPlatformAdapter()
    if target in ("darwin", "macos", "mac"):
        from core.platform.darwin import DarwinPlatformAdapter
        return DarwinPlatformAdapter()
    from core.platform.linux import LinuxPlatformAdapter
    return LinuxPlatformAdapter()


def get_platform_adapter() -> PlatformAdapter:
    global _ADAPTER
    with _LOCK:
        if _ADAPTER is None:
            _ADAPTER = create_platform_adapter()
        return _ADAPTER


def set_platform_adapter(adapter: Optional[PlatformAdapter]) -> None:
    """Override the active platform adapter (primarily for unit tests)."""
    global _ADAPTER
    with _LOCK:
        _ADAPTER = adapter


__all__ = [
    "ActionResult",
    "ActiveWindowInfo",
    "PlatformAdapter",
    "ProcessInfo",
    "SystemStats",
    "create_platform_adapter",
    "get_platform_adapter",
    "set_platform_adapter",
]
