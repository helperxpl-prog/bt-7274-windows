"""
core/terminal_controller.py — Cross-platform native terminal detection, launch, and focus controller.

Prioritizes:
- Linux: Konsole on KDE Plasma, with fallbacks (kitty, alacritty, wezterm, gnome-terminal, xfce4-terminal, xterm).
- Windows: Windows Terminal (`wt.exe`) + PowerShell (`pwsh` / `powershell.exe`), fallback `cmd.exe`.
- macOS: `Terminal.app` / `iTerm2` cleanly via native OS bridge.
"""
from __future__ import annotations

import logging
import time
from typing import Optional

from core.kill_switch import KillSwitch, get_kill_switch
from core.platform import get_platform_adapter
from core.platform.base import ActionResult, ActiveWindowInfo

log = logging.getLogger("bt7274.terminal_controller")

DEDICATED_TERMINAL_TITLE = "BT-7274 // Ops Terminal"

TERMINAL_HINTS = (
    "konsole",
    "kitty",
    "alacritty",
    "wezterm",
    "gnome-terminal",
    "xfce4-terminal",
    "tilix",
    "xterm",
    "windowsterminal",
    "windows terminal",
    "cascadia",
    "consolewindowclass",
    "powershell",
    "pwsh",
    "cmd.exe",
    "iterm",
    "terminal",
)


def is_terminal_window(win: Optional[ActiveWindowInfo]) -> bool:
    if win is None:
        return False
    hay = f"{win.title} {win.app_name} {win.class_name}".lower()
    if DEDICATED_TERMINAL_TITLE.lower() in hay:
        return True
    return any(tok in hay for tok in TERMINAL_HINTS)


class TerminalController:
    """High-level coordinator around PlatformAdapter terminal lifecycle helpers."""

    def __init__(self, preferred_terminal: str = "") -> None:
        self._preferred_terminal = (preferred_terminal or "").strip()

    @property
    def preferred_terminal(self) -> str:
        if self._preferred_terminal:
            return self._preferred_terminal
        try:
            from memory.config_manager import get_terminal_config
            return str(get_terminal_config().get("preferred_terminal") or "")
        except Exception:
            return ""

    def detect_installed(self) -> list[dict[str, str]]:
        return get_platform_adapter().detect_terminals()

    def ensure_terminal_ready(
        self,
        session_mode: str = "auto",
        working_dir: Optional[str] = None,
        preferred: str = "",
        title: str = DEDICATED_TERMINAL_TITLE,
        kill_switch: Optional[KillSwitch] = None,
        timeout_s: float = 2.5,
    ) -> ActionResult:
        """Focus an existing terminal or launch a dedicated session and wait cleanly for focus."""
        ks = kill_switch or get_kill_switch()
        adapter = get_platform_adapter()
        pref = (preferred or self.preferred_terminal).strip()
        mode = (session_mode or "auto").strip().lower()

        if ks.is_triggered():
            return ActionResult(False, "Aborted before focusing terminal.")

        # Check if already focused inside a terminal (unless user explicitly requested dedicated window)
        if mode != "dedicated":
            try:
                cur = adapter.get_active_window()
                if is_terminal_window(cur):
                    return ActionResult(True, f"Active terminal ready: {cur.display_label}", data={"window": cur})
            except Exception:
                pass

            # Focus dedicated session first if present, else any open terminal window
            if mode == "auto":
                foc = adapter.focus_terminal(target_title=title, preferred=pref)
                if not foc.ok:
                    foc = adapter.focus_terminal(target_title="", preferred=pref)
                if foc.ok:
                    self._wait_focus_settle(adapter, timeout_s=min(1.0, timeout_s), kill_switch=ks)
                    return foc
            elif mode == "existing":
                foc = adapter.focus_terminal(target_title="", preferred=pref)
                if foc.ok:
                    self._wait_focus_settle(adapter, timeout_s=min(1.0, timeout_s), kill_switch=ks)
                    return foc

        # No open terminal found or dedicated session requested -> launch fresh terminal window
        launched = adapter.launch_terminal(
            working_dir=working_dir,
            preferred=pref,
            title=title,
        )
        if not launched.ok:
            return launched

        # Give newly spawned OS terminal window time to appear & acquire focus
        deadline = time.monotonic() + max(0.6, timeout_s)
        while time.monotonic() < deadline:
            if ks.wait_abortable(0.15):
                return ActionResult(False, "Terminal startup aborted by Pilot.")
            try:
                cur = adapter.get_active_window()
                if is_terminal_window(cur):
                    return ActionResult(
                        True,
                        f"Terminal launched and focused: {cur.display_label}",
                        data=launched.data,
                    )
            except Exception:
                pass
            adapter.focus_terminal(target_title=title, preferred=pref)

        # Even if Wayland/window-list probe cannot verify active window title, wait settle cleanly
        return ActionResult(
            True,
            launched.message or "Terminal launched.",
            data=launched.data,
        )

    def _wait_focus_settle(
        self,
        adapter,
        timeout_s: float,
        kill_switch: KillSwitch,
    ) -> None:
        deadline = time.monotonic() + max(0.15, timeout_s)
        while time.monotonic() < deadline:
            try:
                if is_terminal_window(adapter.get_active_window()):
                    kill_switch.wait_abortable(0.10)
                    return
            except Exception:
                pass
            if kill_switch.wait_abortable(0.10):
                return

    def send_ctrl_c(self, preferred: str = "", title: str = "") -> ActionResult:
        """Focus the active terminal and send Ctrl+C to interrupt a running command."""
        adapter = get_platform_adapter()
        adapter.focus_terminal(target_title=title or DEDICATED_TERMINAL_TITLE, preferred=preferred or self.preferred_terminal)
        time.sleep(0.08)
        return adapter.send_keys("ctrl", "c")
