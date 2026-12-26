"""
core/screen_context.py — Lightweight, intent-triggered Active Window &
on-demand Screenshot context collector for BT-7274.

Design goals:
  - Fast & non-blocking: caches active window metadata for 0.75s and enforces
    strict <150 ms timeouts on OS subprocess fallbacks.
  - Cross-platform: EndeavourOS KDE Plasma Wayland/X11 and Windows 11.
  - Free-tier friendly: ONLY injects `[ACTIVE_WINDOW: ...]` on referential/deictic
    utterances ("this", "that", "here", "this window", "this tab", "this error",
    "close that"), and ONLY captures an in-memory JPEG screenshot (<=1280px, q=70)
    on explicit visual queries ("what's this error", "read this", "explain this",
    "what's on my screen", "summarize this").
  - Zero pollution: commands like "open Spotify" or "volume up" are untouched.
"""
from __future__ import annotations

import base64
import logging
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Optional

from core.platform_adapter import (
    get_session_type,
    is_wayland,
    is_windows,
)

log = logging.getLogger("bt7274.screen_context")

CACHE_TTL_S = 0.75
SUBPROCESS_TIMEOUT_S = 0.14  # strictly < 150 ms
MAX_RECENT_WINDOWS = 2
DEFAULT_SCREENSHOT_MAX_WIDTH = 1280
DEFAULT_SCREENSHOT_QUALITY = 70

# Exact system instruction rule appended to BT-7274's active prompt
ACTIVE_WINDOW_SYSTEM_RULE = (
    "[ACTIVE WINDOW CONTEXT]\n"
    "When `[ACTIVE_WINDOW: ...]` or an attached screenshot is present, resolve "
    "references like \"this\", \"that\", \"here\", or \"this error\" directly "
    "against the active window and visible content. Do not mention the raw "
    "`[ACTIVE_WINDOW]` tag in your spoken or text reply."
)

# Deictic / referential cues (triggers lightweight [ACTIVE_WINDOW] text tag only)
_DEICTIC_PHRASE_RE = re.compile(
    r"\b("
    r"this\s+(?:window|tab|page|error|bug|code|file|app|screen|message|issue|chart|graph|diagram|video|song|link|line|output|log|terminal|dialog|popup)"
    r"|that\s+(?:window|tab|page|error|bug|code|file|app|screen|message|issue|dialog|popup)"
    r"|current\s+(?:window|tab|page|app|screen|file)"
    r"|what\s+am\s+i\s+looking\s+at"
    r"|what(?:'s|\s+is)\s+on\s+(?:my\s+)?screen"
    r"|close\s+that|minimize\s+that|maximize\s+that|mute\s+that|fix\s+that|read\s+that|explain\s+that|summarize\s+that"
    r"|close\s+this|minimize\s+this|maximize\s+this|mute\s+this|fix\s+this|read\s+this|explain\s+this|summarize\s+this"
    r"|right\s+here|over\s+here"
    r")\b",
    re.IGNORECASE,
)

# Bare demonstrative words ("this", "that", "here") — exclude benign non-screen idioms
_BARE_DEICTIC_RE = re.compile(r"\b(this|that|here)\b", re.IGNORECASE)
_NON_DEICTIC_RE = re.compile(
    r"\b(?:what(?:'s|\s+is)\s+that\s+(?:time|song)|remember\s+that|forget\s+that|that(?:'s|\s+is)\s+(?:all|it|cool|great|fine|nice|good|bad))\b",
    re.IGNORECASE,
)
# Clear standalone commands that should never be polluted with window context
_STANDALONE_CMD_RE = re.compile(
    r"^(?:hey\s+bt\s+|bt\s+)?("
    r"open\s+[a-z0-9_. -]+|launch\s+[a-z0-9_. -]+"
    r"|volume\s+(?:up|down|mute|\d+)|mute|unmute|pause|play|resume|next\s+track|previous\s+track|skip"
    r"|what\s+time(?:\s+is\s+it)?|what(?:'s|\s+is)\s+the\s+weather|hello|hi|hey|thanks|thank\s+you"
    r")[.!?]*$",
    re.IGNORECASE,
)

# Explicit visual inspection cues (triggers on-demand compressed JPEG screenshot)
_VISUAL_RE = re.compile(
    r"\b("
    r"what(?:'s|\s+is)\s+(?:this|that)\s+(?:error|bug|issue|message|popup|dialog|warning|graph|chart|diagram|code|image|picture)"
    r"|what(?:'s|\s+is)\s+on\s+(?:my\s+)?screen"
    r"|what\s+am\s+i\s+looking\s+at"
    r"|read\s+(?:this|that)(?:\s+(?:error|page|screen|text|line|output|log|message))?"
    r"|explain\s+(?:this|that)(?:\s+(?:error|bug|code|graph|chart|diagram|output|screen|page|line))?"
    r"|summarize\s+(?:this|that)(?:\s+(?:page|screen|window|article|doc|document|error|text|output|tab))?"
    r"|look\s+at\s+(?:this|that|my\s+screen)"
    r"|fix\s+(?:this|that)\s+(?:error|bug|code|issue)"
    r"|debug\s+(?:this|that)"
    r"|analyze\s+(?:this|that|my\s+screen)"
    r"|describe\s+(?:this|that|my\s+screen)"
    r"|screenshot|capture\s+(?:my\s+)?screen"
    r")\b",
    re.IGNORECASE,
)


@dataclass
class WindowContextSnapshot:
    app_name: str = ""
    title: str = ""
    recent_titles: list[str] = field(default_factory=list)
    session_type: str = "unknown"

    @property
    def is_empty(self) -> bool:
        return not (self.app_name or self.title)

    def format_tag(self) -> str:
        """Return compact `[ACTIVE_WINDOW: App — "Title"]` tag, or `""` if empty."""
        if self.is_empty:
            return ""
        clean_app = " ".join((self.app_name or "").split())[:48]
        clean_title = " ".join((self.title or "").split())[:96]
        if clean_app and clean_title and clean_title.lower() != clean_app.lower():
            core = f'{clean_app} — "{clean_title}"'
        else:
            core = clean_app or clean_title
        if self.recent_titles:
            rec = ", ".join(self.recent_titles[:MAX_RECENT_WINDOWS])
            return f"[ACTIVE_WINDOW: {core} | RECENT: {rec}]"
        return f"[ACTIVE_WINDOW: {core}]"


@dataclass
class EnrichedContext:
    text: str
    window_tag: str = ""
    snapshot: Optional[WindowContextSnapshot] = None
    image_bytes: Optional[bytes] = None
    image_mime: str = "image/jpeg"
    used_window_context: bool = False
    used_screenshot: bool = False


def needs_window_context(utterance: str) -> bool:
    """True when the utterance contains a demonstrative/referential cue."""
    raw = " ".join((utterance or "").strip().split())
    if not raw:
        return False
    if _STANDALONE_CMD_RE.match(raw):
        return False
    if _DEICTIC_PHRASE_RE.search(raw):
        return True
    if _NON_DEICTIC_RE.search(raw):
        return False
    if _BARE_DEICTIC_RE.search(raw):
        return True
    return False


def needs_visual_screenshot(utterance: str) -> bool:
    """True ONLY when the utterance genuinely asks to inspect visual content on screen."""
    raw = " ".join((utterance or "").strip().split())
    if not raw or _STANDALONE_CMD_RE.match(raw):
        return False
    return bool(_VISUAL_RE.search(raw))


def _fast_query_windows_win32() -> tuple[str, str]:
    """Instant Win32 foreground window lookup via ctypes (no subprocess)."""
    import ctypes

    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return "", ""
    length = user32.GetWindowTextLengthW(hwnd)
    title = ""
    if length > 0:
        buf = ctypes.create_unicode_buffer(min(length + 1, 512))
        user32.GetWindowTextW(hwnd, buf, len(buf))
        title = buf.value.strip()

    app_name = ""
    try:
        pid = ctypes.c_ulong(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value:
            import psutil

            app_name = psutil.Process(int(pid.value)).name()
    except Exception:
        pass
    return app_name, title


def _fast_query_linux_wayland() -> tuple[str, str]:
    """Fast <150 ms KDE Plasma Wayland active window query (kdotool if installed)."""
    kdotool = shutil.which("kdotool")
    if not kdotool:
        return "", ""
    try:
        wid_p = subprocess.run(
            [kdotool, "getactivewindow"],
            shell=False,
            capture_output=True,
            text=True,
            timeout=SUBPROCESS_TIMEOUT_S,
            check=False,
        )
        wid = (wid_p.stdout or "").strip()
        if wid_p.returncode != 0 or not wid:
            return "", ""
        name_p = subprocess.run(
            [kdotool, "getwindowname", wid],
            shell=False,
            capture_output=True,
            text=True,
            timeout=SUBPROCESS_TIMEOUT_S,
            check=False,
        )
        cls_p = subprocess.run(
            [kdotool, "getwindowclassname", wid],
            shell=False,
            capture_output=True,
            text=True,
            timeout=SUBPROCESS_TIMEOUT_S,
            check=False,
        )
        title = (name_p.stdout or "").strip() if name_p.returncode == 0 else ""
        cls_name = (cls_p.stdout or "").strip() if cls_p.returncode == 0 else ""
        return cls_name, title
    except Exception as exc:
        log.debug("Wayland kdotool query failed softly: %s", exc)
        return "", ""


def _fast_query_linux_x11() -> tuple[str, str]:
    """Fast <150 ms Linux X11 active window query via xdotool."""
    xdotool = shutil.which("xdotool")
    if not xdotool:
        return "", ""
    try:
        p = subprocess.run(
            [xdotool, "getactivewindow", "getwindowname"],
            shell=False,
            capture_output=True,
            text=True,
            timeout=SUBPROCESS_TIMEOUT_S,
            check=False,
        )
        title = (p.stdout or "").strip() if p.returncode == 0 else ""
        app_name = ""
        cls_p = subprocess.run(
            [xdotool, "getactivewindow", "getwindowclassname"],
            shell=False,
            capture_output=True,
            text=True,
            timeout=SUBPROCESS_TIMEOUT_S,
            check=False,
        )
        if cls_p.returncode == 0:
            app_name = (cls_p.stdout or "").strip()
        return app_name, title
    except Exception as exc:
        log.debug("X11 xdotool query failed softly: %s", exc)
        return "", ""


def _default_probe() -> tuple[str, str]:
    """Platform-dispatched fast active-window probe (never raises)."""
    try:
        if is_windows():
            return _fast_query_windows_win32()
        if is_wayland():
            app, title = _fast_query_linux_wayland()
            if app or title:
                return app, title
            # Fallback to existing platform_adapter (e.g. cached KWin/XWayland info)
            from core.platform_adapter import get_active_window_info

            info = get_active_window_info()
            return (info.app_name or info.class_name or "").strip(), (info.title or "").strip()
        if get_session_type() == "linux-x11":
            return _fast_query_linux_x11()
        from core.platform_adapter import get_active_window_info

        info = get_active_window_info()
        return (info.app_name or info.class_name or "").strip(), (info.title or "").strip()
    except Exception as exc:
        log.debug("Active window probe failed softly: %s", exc)
        return "", ""


class ScreenContextCollector:
    """Thread-safe, TTL-cached active window collector with recent-window history."""

    def __init__(
        self,
        *,
        cache_ttl_s: float = CACHE_TTL_S,
        probe_fn: Optional[Callable[[], tuple[str, str]]] = None,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl = max(0.0, float(cache_ttl_s))
        self._probe_fn = probe_fn or _default_probe
        self._clock = clock_fn
        self._lock = threading.Lock()
        self._cached: Optional[WindowContextSnapshot] = None
        self._cached_at: float = -1e9
        self._recent: deque[str] = deque(maxlen=MAX_RECENT_WINDOWS + 2)

    def get_snapshot(self, *, force_refresh: bool = False) -> WindowContextSnapshot:
        now = self._clock()
        with self._lock:
            if not force_refresh and self._cached is not None and (now - self._cached_at) < self._ttl:
                return self._cached

        try:
            app_name, title = self._probe_fn()
        except Exception as exc:
            log.debug("ScreenContextCollector probe error: %s", exc)
            app_name, title = "", ""

        clean_app = " ".join((app_name or "").split())[:64]
        clean_title = " ".join((title or "").split())[:120]
        label = clean_title or clean_app

        # Skip BT-7274's own HUD when updating recent history
        is_self = "bt-7274" in f"{clean_app} {clean_title}".lower()

        with self._lock:
            recent_out = [
                r for r in self._recent
                if r.lower() != (clean_title or clean_app).lower()
            ][:MAX_RECENT_WINDOWS]
            if label and not is_self:
                try:
                    self._recent.remove(label)
                except ValueError:
                    pass
                self._recent.appendleft(label)
            snap = WindowContextSnapshot(
                app_name=clean_app,
                title=clean_title,
                recent_titles=recent_out,
                session_type=get_session_type(),
            )
            self._cached = snap
            self._cached_at = self._clock()
            return snap

    def reset_cache(self) -> None:
        with self._lock:
            self._cached = None
            self._cached_at = -1e9
            self._recent.clear()


_DEFAULT_COLLECTOR = ScreenContextCollector()


def get_window_context_snapshot(*, force_refresh: bool = False) -> WindowContextSnapshot:
    return _DEFAULT_COLLECTOR.get_snapshot(force_refresh=force_refresh)


def capture_visual_context_bytes(
    *,
    max_width: int = DEFAULT_SCREENSHOT_MAX_WIDTH,
    jpeg_quality: int = DEFAULT_SCREENSHOT_QUALITY,
    capture_fn: Optional[Callable[..., object]] = None,
) -> Optional[tuple[bytes, str]]:
    """Capture an in-memory compressed JPEG screenshot of the active window (never raises)."""
    try:
        fn = capture_fn
        if fn is None:
            from core.vision.screen_capture import capture_active_screen

            fn = capture_active_screen
        ctx = fn(
            include_clipboard=False,
            max_dim=max_width,
            jpeg_quality=jpeg_quality,
        )
        b64 = getattr(ctx, "image_b64", None)
        mime = getattr(ctx, "image_mime", None) or "image/jpeg"
        if not b64:
            return None
        return base64.b64decode(b64), str(mime)
    except Exception as exc:
        log.debug("On-demand visual context capture failed softly: %s", exc)
        return None


def enrich_command_with_screen_context(
    text: str,
    *,
    has_existing_context: bool = False,
    has_existing_image: bool = False,
    collector: Optional[ScreenContextCollector] = None,
    screenshot_fn: Optional[Callable[[], Optional[tuple[bytes, str]]]] = None,
) -> EnrichedContext:
    """Conditionally enrich referential utterances with `[ACTIVE_WINDOW]` and optional JPEG.

    Non-referential commands (e.g., "open Spotify", "volume up") are returned unchanged.
    """
    raw = (text or "").strip()
    if not raw:
        return EnrichedContext(text=raw)

    want_window = (not has_existing_context) and needs_window_context(raw)
    want_visual = (not has_existing_image) and needs_visual_screenshot(raw)

    if not want_window and not want_visual:
        return EnrichedContext(text=raw)

    col = collector or _DEFAULT_COLLECTOR
    snap = col.get_snapshot()
    tag = snap.format_tag() if want_window else ""

    img_bytes: Optional[bytes] = None
    img_mime = "image/jpeg"
    if want_visual:
        cap = (screenshot_fn or capture_visual_context_bytes)()
        if cap is not None:
            img_bytes, img_mime = cap

    enriched = f"{tag}\n\n{raw}" if tag else raw
    return EnrichedContext(
        text=enriched,
        window_tag=tag,
        snapshot=snap,
        image_bytes=img_bytes,
        image_mime=img_mime,
        used_window_context=bool(tag),
        used_screenshot=bool(img_bytes),
    )


__all__ = [
    "ACTIVE_WINDOW_SYSTEM_RULE",
    "CACHE_TTL_S",
    "DEFAULT_SCREENSHOT_MAX_WIDTH",
    "DEFAULT_SCREENSHOT_QUALITY",
    "SUBPROCESS_TIMEOUT_S",
    "EnrichedContext",
    "ScreenContextCollector",
    "WindowContextSnapshot",
    "capture_visual_context_bytes",
    "enrich_command_with_screen_context",
    "get_window_context_snapshot",
    "needs_visual_screenshot",
    "needs_window_context",
]
