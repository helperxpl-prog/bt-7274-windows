"""
core/context_router.py — Smart Active Context Classifier for BT-7274.

Detects active window title, app/process name, and class via `core.platform`
across Linux (Wayland KDE/Hyprland & X11) and Windows, classifying context:
- TAB: Browser windows
- MEDIA: Video / streaming / audio players
- WIN: Desktop applications & IDEs
- DESKTOP: Desktop shell / idle desktop
"""
from __future__ import annotations

import logging
import time
from typing import Dict, Optional

from core.platform import get_platform_adapter

log = logging.getLogger("bt7274.context")

_BROWSER_IDENTIFIERS = (
    "safari", "firefox", "chromium", "chrome", "google-chrome", "brave", "brave-browser",
    "vivaldi", "zen", "zen-browser", "floorp", "opera", "edge", "microsoft-edge", "msedge",
    "librewolf", "tor", "arc", "epiphany",
)

_MEDIA_IDENTIFIERS = (
    "youtube", "netflix", "twitch", "spotify", "vlc", "mpv", "music", "quicktime",
    "rhythmbox", "audacious", "media player", "soundcloud",
    "bilibili", "disney", "prime video", "hulu", "crunchyroll", "tidal", "deezer", "cider",
)

_CACHED_CONTEXT: Optional[Dict] = None
_LAST_CACHE_TIME: float = 0.0
_CACHE_TTL: float = 0.25


def _check_mpris_playing() -> bool:
    """Check whether any media player reports active playback."""
    try:
        res = get_platform_adapter().media_control("status")
        return bool(res.ok and "playing" in (res.message or "").lower())
    except Exception:
        return False


def get_active_context(force: bool = False) -> Dict:
    """Query active window context through the cross-platform adapter."""
    global _CACHED_CONTEXT, _LAST_CACHE_TIME

    now = time.monotonic()
    if not force and _CACHED_CONTEXT is not None and (now - _LAST_CACHE_TIME < _CACHE_TTL):
        return _CACHED_CONTEXT

    try:
        info = get_platform_adapter().get_active_window()
        cls = (info.class_name or "").lower()
        title = (info.title or "").lower()
        app_name = (info.app_name or "").lower()
        pid = info.pid
    except Exception:
        cls, title, app_name, pid = "", "", "", 0

    hay = f"{cls} {app_name} {title}"
    is_browser = any(b in hay for b in _BROWSER_IDENTIFIERS)
    is_media = any(m in hay for m in _MEDIA_IDENTIFIERS)
    is_desktop = (
        "plasmashell" in cls
        or "kwin" in cls
        or "progman" in cls
        or "workerw" in cls
        or "shell_traywnd" in cls
        or (not cls and not title and not app_name)
    )

    if is_media:
        tag = "MEDIA"
    elif is_browser:
        tag = "TAB"
    elif is_desktop:
        tag = "DESKTOP"
    else:
        tag = "WIN"

    _CACHED_CONTEXT = {
        "class": cls,
        "title": title,
        "app_name": app_name,
        "pid": pid,
        "is_browser": is_browser,
        "is_media": is_media,
        "is_desktop": is_desktop,
        "tag": tag,
    }
    _LAST_CACHE_TIME = now
    return _CACHED_CONTEXT


def get_context_tag() -> str:
    """Return short operational context tag ('TAB', 'MEDIA', 'WIN', 'DESKTOP')."""
    return get_active_context().get("tag", "WIN")


_LAST_EXTERNAL_CTX: Optional[Dict] = None

_TERMINAL_IDENTIFIERS = (
    "konsole", "wt.exe", "windowsterminal", "windows terminal", "powershell",
    "pwsh", "cmd.exe", "kitty", "alacritty", "gnome-terminal", "xfce4-terminal",
    "xterm", "wezterm", "terminal.app", "iterm", "warp", "terminator",
)


def is_self_window(win, ignore_titles: tuple[str, ...] = ("bt-7274", "srs //")) -> bool:
    """Return True if `win` belongs to BT-7274 itself (checked by PID and title/class)."""
    import os
    if win is None:
        return False
    try:
        if int(getattr(win, "pid", 0) or 0) == os.getpid():
            return True
    except Exception:
        pass
    title_l = (getattr(win, "title", "") or "").lower()
    cls_l = (getattr(win, "class_name", "") or "").lower()
    return any(tok in title_l or tok in cls_l for tok in ignore_titles)


def is_terminal_window(win) -> bool:
    """Detect whether `win` (or dict context) is a terminal emulator / shell window."""
    if win is None:
        return False
    if isinstance(win, dict):
        hay = " ".join(str(win.get(k) or "") for k in ("title", "app_name", "class_name")).lower()
    else:
        hay = " ".join(str(getattr(win, k, "") or "") for k in ("title", "app_name", "class_name")).lower()
    return any(tok in hay for tok in _TERMINAL_IDENTIFIERS)


def _read_selected_text_safely(adapter) -> str:
    """Read selected text without permanently clobbering the user's clipboard."""
    saved_clip = None
    try:
        saved_clip = adapter.get_clipboard_text()
    except Exception:
        saved_clip = None
    selected = ""
    try:
        selected = adapter.get_selected_text(fallback_to_clipboard=False)
    except Exception:
        selected = ""
    if not selected:
        try:
            selected = saved_clip if saved_clip is not None else adapter.get_clipboard_text()
        except Exception:
            selected = ""
    else:
        # Restore prior clipboard only if a probe altered it
        if saved_clip is not None:
            try:
                cur_clip = adapter.get_clipboard_text()
                if cur_clip != saved_clip:
                    adapter.set_clipboard_text(saved_clip)
            except Exception:
                pass
    return (selected or "").strip()


def snapshot_external_context(ignore_titles: tuple[str, ...] = ("bt-7274", "srs //")) -> Dict:
    """
    Capture the current active external window + highlighted/clipboard text.
    Never returns BT-7274's own window (checked by PID and title/class).
    """
    global _LAST_EXTERNAL_CTX
    adapter = get_platform_adapter()
    win = adapter.get_active_window()
    is_self = is_self_window(win, ignore_titles=ignore_titles)

    if not is_self and (win.title or win.app_name):
        _LAST_EXTERNAL_CTX = {
            "title": win.title,
            "app_name": win.app_name,
            "class_name": win.class_name,
            "pid": int(win.pid or 0),
            "display_label": win.display_label,
        }
    base = dict(_LAST_EXTERNAL_CTX or {
        "title": "" if is_self else win.title,
        "app_name": "" if is_self else win.app_name,
        "class_name": "" if is_self else win.class_name,
        "pid": 0 if is_self else int(win.pid or 0),
        "display_label": "Desktop" if is_self else win.display_label,
    })

    base["text"] = _read_selected_text_safely(adapter)
    base["captured_at"] = time.time()
    return base


def get_last_external_context() -> Optional[Dict]:
    """Return last recorded non-BT window context (without touching clipboard)."""
    return dict(_LAST_EXTERNAL_CTX) if isinstance(_LAST_EXTERNAL_CTX, dict) else None


def update_external_context_cache(ignore_titles: tuple[str, ...] = ("bt-7274", "srs //")) -> None:
    """Refresh cached external window whenever a non-BT window is active."""
    global _LAST_EXTERNAL_CTX
    try:
        win = get_platform_adapter().get_active_window()
        if (win.title or win.app_name) and not is_self_window(win, ignore_titles=ignore_titles):
            _LAST_EXTERNAL_CTX = {
                "title": win.title,
                "app_name": win.app_name,
                "class_name": win.class_name,
                "pid": int(win.pid or 0),
                "display_label": win.display_label,
            }
    except Exception:
        pass
