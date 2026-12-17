"""
plugins/media_control.py — Cross-platform media & audio controller for BT-7274.
"""
from __future__ import annotations

import time

from core.platform import get_platform_adapter

PLUGIN = {
    "name": "media_control",
    "description": (
        "Cross-platform media and audio controller (Linux & Windows). "
        "Controls focused browser YouTube/HTML5 video tabs directly via keyboard shortcuts, "
        "background media players (Spotify, VLC, mpv, Windows Media), and master system volume."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "command": {
                "type": "STRING",
                "description": (
                    "Action to perform: 'pause', 'play', 'play-pause', 'next', 'previous', 'stop', "
                    "'forward', 'backward', 'seek', 'open', 'shuffle', 'loop', 'status', 'metadata', "
                    "'list-players', 'player-volume', 'system-volume', 'volume-up', 'volume-down', or 'mute'."
                ),
            },
            "seconds": {
                "type": "INTEGER",
                "description": "Seconds to seek for 'forward'/'backward' (default 10), or exact timestamp in seconds for 'seek'.",
            },
            "value": {
                "type": "STRING",
                "description": (
                    "Extra argument: URL/file path for 'open'; 'on'/'off'/'toggle' for 'shuffle'; "
                    "'none'/'track'/'playlist' for 'loop'; percentage 0-100 for 'player-volume'/'system-volume'; "
                    "or metadata key ('title', 'artist', 'album', 'url') for 'metadata'."
                ),
            },
            "player": {
                "type": "STRING",
                "description": "Target a specific app (e.g., 'spotify', 'vlc', 'mpv') or 'browser'.",
            },
            "ignore_player": {
                "type": "STRING",
                "description": "Ignore a specific player (e.g., 'vesktop').",
            },
            "all_players": {
                "type": "BOOLEAN",
                "description": "If True, applies the command to ALL active players.",
            },
        },
        "required": ["command"],
    },
}

BROWSERS = ("zen", "firefox", "brave", "chromium", "chrome", "msedge", "edge", "floorp", "vivaldi")


def _control_focused_browser_tab(adapter, cmd: str, seconds: int, title: str) -> tuple[bool, str]:
    is_youtube = "youtube" in title.lower()
    time.sleep(0.12)

    if cmd in ("pause", "play", "play-pause"):
        key = "k" if is_youtube else "space"
        res = adapter.send_keys(key)
        return res.ok, f"Sent '{cmd}' directly to active tab: '{title}'."
    if cmd == "next":
        res = adapter.send_keys("shift", "n")
        return res.ok, f"Skipped to next video in '{title}'."
    if cmd == "previous":
        res = adapter.send_keys("shift", "p")
        return res.ok, f"Went to previous video in '{title}'."
    if cmd == "forward":
        steps = max(1, round(seconds / 10)) if is_youtube else max(1, round(seconds / 5))
        key = "l" if is_youtube else "right"
        for _ in range(steps):
            adapter.send_keys(key)
            time.sleep(0.05)
        return True, f"Fast-forwarded ~{seconds}s in '{title}'."
    if cmd == "backward":
        steps = max(1, round(seconds / 10)) if is_youtube else max(1, round(seconds / 5))
        key = "j" if is_youtube else "left"
        for _ in range(steps):
            adapter.send_keys(key)
            time.sleep(0.05)
        return True, f"Rewound ~{seconds}s in '{title}'."
    return False, ""


def run(parameters: dict, **kwargs) -> str:
    params = parameters or {}
    cmd = str(params.get("command", "pause")).strip().lower()
    seconds = int(params.get("seconds", 10))
    value = str(params.get("value", "")).strip()
    player = str(params.get("player", "")).strip()
    ignore_player = str(params.get("ignore_player", "")).strip()
    all_players = bool(params.get("all_players", False))

    adapter = get_platform_adapter()

    # 1. System volume controls
    if cmd == "mute":
        state = {"1": "mute", "0": "unmute", "toggle": "toggle"}.get(value, "toggle")
        return adapter.volume_control(state).message
    if cmd == "volume-up":
        return adapter.volume_control("up", value or "5").message
    if cmd == "volume-down":
        return adapter.volume_control("down", value or "5").message
    if cmd == "system-volume":
        if not value:
            return adapter.volume_control("get").message
        return adapter.volume_control("set", value).message

    # 2. Active browser tab fast path
    if not all_players and (not player or player.lower() in ("browser", *BROWSERS, "youtube")):
        win = adapter.get_active_window()
        hay = f"{win.title} {win.app_name} {win.class_name}".lower()
        if any(b in hay for b in BROWSERS) or "youtube" in hay:
            if cmd in ("pause", "play", "play-pause", "next", "previous", "forward", "backward"):
                handled, msg = _control_focused_browser_tab(adapter, cmd, seconds, win.title or win.app_name)
                if handled:
                    return msg

    # 3. OS media session adapter
    res = adapter.media_control(
        cmd,
        seconds=seconds,
        value=value,
        player=player,
        ignore_player=ignore_player,
        all_players=all_players,
    )
    return res.message
