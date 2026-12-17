"""
actions/protocol_control.py — Tool declaration for switching Protocol Modes (1/2/3)
and controlling the built-in Pomodoro timer.
"""
from __future__ import annotations

from core.protocols import get_protocol_manager


def protocol_control(parameters: dict, player=None, **kwargs) -> str:
    params = parameters or {}
    action = str(params.get("action", "set_mode")).strip().lower()
    mode = params.get("mode")
    pm = get_protocol_manager()

    if action in ("set_mode", "switch", "mode"):
        if mode is None:
            label = "Focus Mode" if pm.is_focus_mode else "Normal Mode"
            return f"Currently in {label}."
        msg = pm.set_mode(mode)
        if player and hasattr(player, "set_protocol_mode"):
            player.set_protocol_mode(pm.mode)
        return msg
    if action in ("focus", "focus_on"):
        msg = pm.set_mode(2)
        if player and hasattr(player, "set_protocol_mode"):
            player.set_protocol_mode(2)
        return msg
    if action in ("normal", "focus_off"):
        msg = pm.set_mode(1)
        if player and hasattr(player, "set_protocol_mode"):
            player.set_protocol_mode(1)
        return msg
    if action == "start_pomodoro":
        return pm.start_pomodoro()
    if action == "pause_pomodoro":
        return pm.pause_pomodoro()
    if action == "stop_pomodoro":
        return pm.stop_pomodoro()
    if action == "status":
        label = "Focus Mode" if pm.is_focus_mode else "Normal Mode"
        pomo = pm.pomodoro
        return f"{label} active. Pomodoro: {pomo.phase} ({pomo.formatted})."
    return f"Unknown mode control action: {action}"


TOOL = {
    "name": "protocol_control",
    "description": (
        "Switch between Normal Mode (standard assistant) and Focus Mode "
        "(enables Do-Not-Disturb, Pomodoro timer, and concise distraction-free AI responses), "
        "or control the Pomodoro timer."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": "One of: 'focus', 'normal', 'set_mode', 'start_pomodoro', 'pause_pomodoro', 'stop_pomodoro', 'status'.",
            },
            "mode": {
                "type": "INTEGER",
                "description": "1 = Normal Mode, 2 = Focus Mode (when action is 'set_mode').",
            },
        },
        "required": ["action"],
    },
    "handler": protocol_control,
}
