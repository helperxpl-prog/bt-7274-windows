"""
plugins/window_control.py — Cross-platform desktop window management for BT-7274.
"""
from __future__ import annotations

from core.platform import get_platform_adapter

PLUGIN = {
    "name": "window_control",
    "description": (
        "Manages and switches desktop windows across Linux (Wayland/X11) and Windows. "
        "Supports listing open windows, focusing/switching to an app by partial name or title, "
        "Alt+Tab cycling, minimizing, maximizing, toggling fullscreen, closing windows, "
        "and snapping windows to the left or right half of the screen."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": (
                    "One of: 'focus' (switch to window), 'list' (show all open windows), "
                    "'alt_tab' (switch to previous window), 'minimize', 'maximize', "
                    "'fullscreen', 'close', 'snap_left', 'snap_right', or 'show_desktop'."
                ),
            },
            "target": {
                "type": "STRING",
                "description": (
                    "Partial window title or app name (e.g., 'vesktop', 'discord', 'terminal', "
                    "'firefox', 'steam', 'code'). If omitted, applies to the active window."
                ),
            },
        },
        "required": ["action"],
    },
}


def run(parameters: dict, **kwargs) -> str:
    params = parameters or {}
    action = str(params.get("action", "focus")).strip().lower()
    target = str(params.get("target", "")).strip()
    return get_platform_adapter().window_action(action, target=target).message
