"""
core/platform_adapter.py — Unified facade over BT-7274's `core/platform/` package.

Reuses the existing OS-specific adapters (`linux`, `windows`, `darwin`) without
duplicating Win32/Linux implementations, and adds safe session-type detection,
active-window rectangle lookup, and screen-context dataclasses used by the
upgraded Tools, Vision ("Eyes"), and QoL modules.
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Any, Optional

from core.platform import ActiveWindowInfo, PlatformAdapter, get_platform_adapter

log = logging.getLogger("bt7274.platform_adapter")


@dataclass
class WindowRect:
    left: int
    top: int
    width: int
    height: int

    def as_mss_region(self) -> dict[str, int]:
        return {
            "left": int(self.left),
            "top": int(self.top),
            "width": max(1, int(self.width)),
            "height": max(1, int(self.height)),
        }


@dataclass
class ScreenContext:
    window_title: str = ""
    image_b64: Optional[str] = None
    image_mime: Optional[str] = None
    clipboard_text: str = ""
    source_mode: str = "metadata_fallback"  # "mss" | "spectacle" | "metadata_fallback"
    width: int = 0
    height: int = 0
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "window_title": self.window_title,
            "image_b64": self.image_b64,
            "image_mime": self.image_mime,
            "clipboard_text": self.clipboard_text,
            "source_mode": self.source_mode,
            "width": self.width,
            "height": self.height,
            "warnings": list(self.warnings),
        }


def get_session_type() -> str:
    """Return canonical OS/session label: win32 | linux-wayland | linux-x11 | darwin | unknown."""
    plat = sys.platform
    if plat == "win32":
        return "win32"
    if plat == "darwin":
        return "darwin"
    if plat.startswith("linux"):
        xdg = os.environ.get("XDG_SESSION_TYPE", "").strip().lower()
        if xdg == "wayland" or os.environ.get("WAYLAND_DISPLAY"):
            return "linux-wayland"
        if xdg == "x11" or os.environ.get("DISPLAY"):
            return "linux-x11"
        return "linux-unknown"
    return "unknown"


def is_wayland() -> bool:
    return get_session_type() == "linux-wayland"


def is_windows() -> bool:
    return sys.platform == "win32"


def is_linux() -> bool:
    return sys.platform.startswith("linux")


def get_adapter() -> PlatformAdapter:
    return get_platform_adapter()


def get_active_window_info() -> ActiveWindowInfo:
    try:
        return get_platform_adapter().get_active_window()
    except Exception as exc:
        log.debug("get_active_window failed softly: %s", exc)
        return ActiveWindowInfo()


def get_active_window_title() -> str:
    info = get_active_window_info()
    return (info.title or info.display_label or "").strip()


def get_active_window_rect() -> Optional[WindowRect]:
    """Return active window bounding box where supported without lagging."""
    session = get_session_type()

    if session == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32  # type: ignore[attr-defined]
            hwnd = user32.GetForegroundWindow()
            if not hwnd:
                return None
            rect = wintypes.RECT()
            if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                return None
            width = int(rect.right - rect.left)
            height = int(rect.bottom - rect.top)
            if width <= 20 or height <= 20:
                return None
            return WindowRect(int(rect.left), int(rect.top), width, height)
        except Exception as exc:
            log.debug("Win32 GetWindowRect failed softly: %s", exc)
            return None

    if session == "linux-x11":
        xdotool = shutil.which("xdotool")
        if not xdotool:
            return None
        try:
            wid_proc = subprocess.run(
                [xdotool, "getactivewindow"],
                shell=False,
                capture_output=True,
                text=True,
                timeout=0.5,
                check=False,
            )
            wid = (wid_proc.stdout or "").strip()
            if wid_proc.returncode != 0 or not wid:
                return None
            geom_proc = subprocess.run(
                [xdotool, "getwindowgeometry", "--shell", wid],
                shell=False,
                capture_output=True,
                text=True,
                timeout=0.5,
                check=False,
            )
            if geom_proc.returncode != 0:
                return None
            vals: dict[str, int] = {}
            for line in (geom_proc.stdout or "").splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    if v.strip().lstrip("-").isdigit():
                        vals[k.strip().upper()] = int(v.strip())
            if {"X", "Y", "WIDTH", "HEIGHT"}.issubset(vals):
                if vals["WIDTH"] > 20 and vals["HEIGHT"] > 20:
                    return WindowRect(vals["X"], vals["Y"], vals["WIDTH"], vals["HEIGHT"])
        except Exception as exc:
            log.debug("X11 active window geometry failed softly: %s", exc)
        return None

    # On Linux Wayland compositors (including KDE Plasma), X11 window rects
    # are generally unavailable or unreliable for native Wayland surfaces.
    if session == "linux-wayland":
        kdotool = shutil.which("kdotool")
        if kdotool:
            try:
                wid_proc = subprocess.run(
                    [kdotool, "getactivewindow"],
                    shell=False,
                    capture_output=True,
                    text=True,
                    timeout=0.35,
                    check=False,
                )
                wid = (wid_proc.stdout or "").strip()
                if wid_proc.returncode == 0 and wid:
                    geom_proc = subprocess.run(
                        [kdotool, "getwindowgeometry", "--shell", wid],
                        shell=False,
                        capture_output=True,
                        text=True,
                        timeout=0.35,
                        check=False,
                    )
                    if geom_proc.returncode == 0:
                        vals = {}
                        for line in (geom_proc.stdout or "").splitlines():
                            if "=" in line:
                                k, v = line.split("=", 1)
                                if v.strip().lstrip("-").isdigit():
                                    vals[k.strip().upper()] = int(v.strip())
                        if {"X", "Y", "WIDTH", "HEIGHT"}.issubset(vals):
                            if vals["WIDTH"] > 20 and vals["HEIGHT"] > 20:
                                return WindowRect(vals["X"], vals["Y"], vals["WIDTH"], vals["HEIGHT"])
            except Exception as exc:
                log.debug("kdotool geometry lookup failed softly: %s", exc)
        return None

    return None


def read_clipboard_text() -> str:
    """Cross-platform clipboard read (wl-paste / xclip / pyperclip / Win32)."""
    try:
        return get_platform_adapter().get_clipboard_text() or ""
    except Exception as exc:
        log.debug("Adapter clipboard read failed softly: %s", exc)
    # Minimal last-resort fallbacks strictly guarded by platform
    if is_wayland() and shutil.which("wl-paste"):
        try:
            proc = subprocess.run(
                ["wl-paste", "--no-newline"],
                shell=False,
                capture_output=True,
                text=True,
                timeout=0.6,
                check=False,
            )
            if proc.returncode == 0:
                return proc.stdout or ""
        except Exception:
            pass
    try:
        import pyperclip
        return pyperclip.paste() or ""
    except Exception:
        return ""


def write_clipboard_text(text: str) -> bool:
    try:
        return bool(get_platform_adapter().set_clipboard_text(text))
    except Exception as exc:
        log.debug("Adapter clipboard write failed softly: %s", exc)
    try:
        import pyperclip
        pyperclip.copy(text)
        return True
    except Exception:
        return False


def send_notification(title: str, message: str, urgency: str = "normal") -> bool:
    try:
        return bool(get_platform_adapter().send_notification(title, message, urgency=urgency))
    except Exception as exc:
        log.debug("Notification failed softly: %s", exc)
        return False


def set_window_exclude_from_capture(window_handle: int, exclude: bool = True) -> bool:
    """Apply capture exclusion on supported platforms (Win32 WDA_EXCLUDEFROMCAPTURE)."""
    if not is_windows() or not window_handle:
        return False
    try:
        return bool(get_platform_adapter().set_window_exclude_from_capture(int(window_handle), exclude=exclude))
    except Exception as exc:
        log.debug("set_window_exclude_from_capture failed softly: %s", exc)
        return False


__all__ = [
    "ActiveWindowInfo",
    "ScreenContext",
    "WindowRect",
    "get_active_window_info",
    "get_active_window_rect",
    "get_active_window_title",
    "get_adapter",
    "get_session_type",
    "is_linux",
    "is_wayland",
    "is_windows",
    "read_clipboard_text",
    "send_notification",
    "set_window_exclude_from_capture",
    "write_clipboard_text",
]
