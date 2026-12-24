"""
core/context/persona_router.py — Per-App Dynamic Personas & Tool Filtering.

Classifies the focused window (cached 1.5s) into:
  - `code_ide`: concise diffs, compiler/pinout focus, arduino/screen/undo tools
  - `terminal`: exact one-liners (`pacman`/`yay` on EndeavourOS, PowerShell on Windows)
  - `gaming_fullscreen`: hard-blocks non-critical TTS/popups; allows only RTX 3050 thermal/VRAM alerts
  - `browser_reading`: concise summarizer/explainer tone, minimal toolset
  - `default`: balanced BT-7274 persona + full enabled toolset

Respects manual user "Pin Persona" override.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

from core.platform_adapter import ActiveWindowInfo, get_active_window_info


@dataclass(frozen=True)
class PersonaProfile:
    name: str
    system_prompt_hint: str
    allowed_tools: tuple[str, ...]
    allow_tts: bool = True
    allow_popups: bool = True
    allow_critical_thermal_alerts: bool = True


PERSONA_PROFILES: dict[str, PersonaProfile] = {
    "code_ide": PersonaProfile(
        name="code_ide",
        system_prompt_hint=(
            "Context: Code/IDE. Give concise diffs, exact line fixes, compiler diagnostics, "
            "and hardware pinout notes without fluff."
        ),
        allowed_tools=(
            "arduino_list_boards",
            "arduino_compile_and_upload",
            "capture_active_screen",
            "undo_last_action",
            "get_system_thermals",
        ),
        allow_tts=True,
        allow_popups=True,
    ),
    "terminal": PersonaProfile(
        name="terminal",
        system_prompt_hint=(
            "Context: Terminal. Provide exact copy-pasteable one-liners with flags "
            "(pacman/yay on EndeavourOS Linux, PowerShell on Windows) and explicitly flag destructive commands."
        ),
        allowed_tools=(
            "capture_active_screen",
            "undo_last_action",
            "get_system_thermals",
            "run_gaming_mode",
        ),
        allow_tts=True,
        allow_popups=True,
    ),
    "gaming_fullscreen": PersonaProfile(
        name="gaming_fullscreen",
        system_prompt_hint=(
            "Context: Fullscreen Gaming. Stay silent unless asked. Only emit critical RTX 3050 "
            "thermal (>=85C) or VRAM (>=90% of 4GB) warnings."
        ),
        allowed_tools=("get_system_thermals", "run_gaming_mode"),
        allow_tts=False,
        allow_popups=False,
        allow_critical_thermal_alerts=True,
    ),
    "browser_reading": PersonaProfile(
        name="browser_reading",
        system_prompt_hint=(
            "Context: Browser/Reading. Act as a crisp summarizer and explainer; "
            "avoid unsolicited tool calls."
        ),
        allowed_tools=("capture_active_screen", "get_system_thermals"),
        allow_tts=True,
        allow_popups=True,
    ),
    "default": PersonaProfile(
        name="default",
        system_prompt_hint="Context: Desktop. Balanced BT-7274 Vanguard tactical assistant.",
        allowed_tools=(
            "arduino_list_boards",
            "arduino_compile_and_upload",
            "capture_active_screen",
            "get_system_thermals",
            "run_gaming_mode",
            "undo_last_action",
        ),
        allow_tts=True,
        allow_popups=True,
    ),
}

_IDE_KEYS = (
    "code", "vscode", "visual studio code", "antigravity", "pycharm",
    "arduino ide", "arduino-ide", "neovim", "nvim", "zed", "cursor",
    "intellij", "clion", "kate", "sublime",
)
_TERM_KEYS = (
    "konsole", "alacritty", "kitty", "wezterm", "windows terminal",
    "windowsterminal", "powershell", "pwsh", "cmd.exe", "gnome-terminal",
    "xterm", "fish", "zsh", "bash",
)
_GAME_KEYS = (
    "steam", "proton", "gamescope", "roblox", "sober", "euro truck",
    "ets2", "subnautica", "titanfall", "minecraft", "cyberpunk", "valorant",
    "cs2", "dota", "elden ring", "lutris", "heroic",
)
_BROWSER_KEYS = (
    "firefox", "zen", "chrome", "chromium", "brave", "msedge", "edge",
    "vivaldi", "opera", "safari",
)


def classify_window_persona(
    app_name: str = "",
    class_name: str = "",
    title: str = "",
    *,
    is_fullscreen: bool = False,
) -> str:
    hay = f"{app_name} {class_name} {title}".lower()
    if any(k in hay for k in _GAME_KEYS):
        return "gaming_fullscreen"
    if is_fullscreen and not any(k in hay for k in (*_IDE_KEYS, *_TERM_KEYS, *_BROWSER_KEYS)):
        return "gaming_fullscreen"
    if any(k in hay for k in _IDE_KEYS):
        return "code_ide"
    if any(k in hay for k in _TERM_KEYS):
        return "terminal"
    if any(k in hay for k in _BROWSER_KEYS):
        return "browser_reading"
    return "default"


class PersonaRouter:
    """Cached, pin-aware dynamic persona selector."""

    def __init__(
        self,
        *,
        cache_ttl_s: float = 1.5,
        window_fn: Optional[Callable[[], ActiveWindowInfo]] = None,
        fullscreen_fn: Optional[Callable[[], bool]] = None,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl = max(0.0, float(cache_ttl_s))
        self._window_fn = window_fn or get_active_window_info
        self._fullscreen_fn = fullscreen_fn or (lambda: False)
        self._clock = clock_fn
        self._pinned: Optional[str] = None
        self._cached_profile: Optional[PersonaProfile] = None
        self._cached_at: float = -1e9
        self._lock = threading.Lock()

    def pin_persona(self, persona_name: Optional[str]) -> bool:
        """Manually pin a persona (or pass None to restore automatic switching)."""
        with self._lock:
            if persona_name is None or persona_name == "":
                self._pinned = None
                self._cached_profile = None
                return True
            key = persona_name.strip().lower()
            if key not in PERSONA_PROFILES:
                return False
            self._pinned = key
            self._cached_profile = PERSONA_PROFILES[key]
            self._cached_at = self._clock()
            return True

    @property
    def pinned_persona(self) -> Optional[str]:
        with self._lock:
            return self._pinned

    def get_active_persona(self, *, force_refresh: bool = False) -> PersonaProfile:
        with self._lock:
            if self._pinned is not None:
                return PERSONA_PROFILES[self._pinned]
            now = self._clock()
            if not force_refresh and self._cached_profile is not None and (now - self._cached_at) < self._ttl:
                return self._cached_profile

        try:
            win = self._window_fn()
            fs = bool(self._fullscreen_fn())
            name = classify_window_persona(
                app_name=win.app_name,
                class_name=win.class_name,
                title=win.title,
                is_fullscreen=fs,
            )
        except Exception:
            name = "default"

        profile = PERSONA_PROFILES.get(name, PERSONA_PROFILES["default"])
        with self._lock:
            if self._pinned is None:
                self._cached_profile = profile
                self._cached_at = self._clock()
            return PERSONA_PROFILES[self._pinned] if self._pinned else profile

    def should_allow_tts(self, *, is_critical_thermal: bool = False) -> bool:
        p = self.get_active_persona()
        if is_critical_thermal and p.allow_critical_thermal_alerts:
            return True
        return p.allow_tts

    def should_allow_popup(self, *, is_critical_thermal: bool = False) -> bool:
        p = self.get_active_persona()
        if is_critical_thermal and p.allow_critical_thermal_alerts:
            return True
        return p.allow_popups

    def filter_tools(self, tool_names: list[str]) -> list[str]:
        allowed = set(self.get_active_persona().allowed_tools)
        return [t for t in tool_names if t in allowed]


_ROUTER_LOCK = threading.Lock()
_DEFAULT_ROUTER: Optional[PersonaRouter] = None


def get_persona_router() -> PersonaRouter:
    global _DEFAULT_ROUTER
    with _ROUTER_LOCK:
        if _DEFAULT_ROUTER is None:
            _DEFAULT_ROUTER = PersonaRouter()
        return _DEFAULT_ROUTER


__all__ = [
    "PERSONA_PROFILES",
    "PersonaProfile",
    "PersonaRouter",
    "classify_window_persona",
    "get_persona_router",
]
