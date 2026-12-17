"""
plugins/vesktop_messenger.py — Cross-platform Discord/Vesktop messenger plugin.
"""
from __future__ import annotations

import time

from core.platform import get_platform_adapter

PLUGIN = {
    "name": "vesktop_messenger",
    "description": (
        "Focuses or launches Discord/Vesktop across Linux and Windows, navigates to a friend's "
        "DM or channel via Quick Switcher (or types into the active chat), and sends or drafts a message."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "recipient": {
                "type": "STRING",
                "description": (
                    "Friend's username, display name, or channel name (e.g., '@user' or '#general'). "
                    "Leave empty or set to 'current' if the chat is already open."
                ),
            },
            "message": {
                "type": "STRING",
                "description": "The exact message text to type into Discord/Vesktop.",
            },
            "auto_send": {
                "type": "BOOLEAN",
                "description": "True to press Enter and send immediately; False to leave staged.",
            },
        },
        "required": ["message"],
    },
}

ALIASES = {
    "senetix": "@senetixgaming",
    "senetixgaming": "@senetixgaming",
}


def _ensure_discord_focused(adapter) -> tuple[bool, str]:
    res = adapter.window_action("focus", target="discord")
    if res.ok:
        return True, res.message
    launch_res = adapter.launch_app("discord")
    if not launch_res.ok:
        return False, launch_res.message
    for _ in range(16):
        time.sleep(0.5)
        f_res = adapter.window_action("focus", target="discord")
        if f_res.ok:
            return True, f_res.message
    return False, "Launched Discord/Vesktop, but window did not appear in time."


def run(parameters: dict, **kwargs) -> str:
    params = parameters or {}
    raw_recipient = str(params.get("recipient", "")).strip()
    message = str(params.get("message", "")).strip()
    auto_send = bool(params.get("auto_send", True))

    if not message:
        return "No message content provided, Pilot."

    adapter = get_platform_adapter()
    try:
        ok, info = _ensure_discord_focused(adapter)
        if not ok:
            return info

        adapter.send_keys("escape")
        time.sleep(0.12)

        use_quick_switcher = raw_recipient and raw_recipient.lower() not in ("current", "here", "this", "active")
        if use_quick_switcher:
            target = ALIASES.get(raw_recipient.lower(), raw_recipient)
            if not target.startswith(("@", "#", "!")):
                target = f"@{target}"
            adapter.send_keys("ctrl", "k")
            time.sleep(0.25)
            adapter.send_keys("ctrl", "a")
            adapter.send_keys("backspace")
            time.sleep(0.08)
            adapter.type_text(target)
            time.sleep(0.30)
            adapter.send_keys("enter")
            time.sleep(0.35)

        adapter.type_text(message)
        if auto_send:
            time.sleep(0.10)
            adapter.send_keys("enter")
            return f"Sent to {raw_recipient or 'active chat'} on Discord/Vesktop, Pilot."
        return f"Staged message for {raw_recipient or 'active chat'} in Discord/Vesktop."
    except Exception as exc:
        return f"Discord/Vesktop comms error: {exc}"
