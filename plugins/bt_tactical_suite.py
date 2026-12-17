#!/usr/bin/env python3
"""
BT-7274 Tactical Desktop Suite (Cross-Platform: Linux Wayland/X11 & Windows).
Routes all OS interactions cleanly through `core.platform`.
"""
from __future__ import annotations

import os
import json
import re
import shutil
import threading
import time
import urllib.parse
import webbrowser
from datetime import date, datetime
from pathlib import Path

from core.paths import get_user_data_dir
from core.platform import get_platform_adapter


def _telemetry() -> str:
    adapter = get_platform_adapter()
    stats = adapter.get_system_stats(include_processes=False)
    report: list[str] = [
        f"CPU: {stats.cpu_percent:.0f}%",
        f"RAM: {stats.ram_used_gb:.1f}/{stats.ram_total_gb:.1f} GB ({stats.ram_percent:.0f}%)",
    ]
    if stats.battery_percent is not None:
        st = "Charging" if stats.battery_plugged else "Discharging"
        report.append(f"Battery: {stats.battery_percent:.0f}% ({st})")
    if stats.cpu_temp_c is not None:
        report.append(f"CPU Temp: {stats.cpu_temp_c:.0f}°C")
    if stats.gpu_percent is not None:
        temp_part = f" @ {stats.gpu_temp_c:.0f}°C" if stats.gpu_temp_c is not None else ""
        report.append(f"GPU: {stats.gpu_percent:.0f}%{temp_part}")
    return " | ".join(report) if report else "All chassis systems nominal."


def _workout_tracker(mode: str, note: str = "") -> str:
    state_file = get_user_data_dir() / "bt_workout_state.json"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    today_str = date.today().isoformat()
    data = {"last_workout": "", "history": []}
    if state_file.exists():
        try:
            data = json.loads(state_file.read_text(encoding="utf-8"))
        except Exception:
            pass

    if mode.strip().lower() == "log":
        data["last_workout"] = today_str
        data["history"].append({"date": today_str, "notes": note or "Calisthenics session"})
        state_file.write_text(json.dumps(data, indent=2), encoding="utf-8")
        return f"Workout logged for {today_str}. Tomorrow is a rest day, Pilot."

    if datetime.now().hour >= 23:
        return "Curfew active (past 23:00). Stand down and get sleep recovery."

    last = data.get("last_workout", "")
    if not last:
        return "No session logged yet. Today is cleared for training: incline push-ups, chair dips, backpack curls, planks."
    days = (date.today() - date.fromisoformat(last)).days
    if days == 0:
        return "Training already completed today. Focus on hydration and protein."
    if days == 1:
        return f"Last session was yesterday ({last}). Today is your 1-day rest cycle."
    return f"Recovery complete ({days} days since {last}). Today is a training day, Pilot."


PLUGIN = {
    "name": "bt_tactical_suite",
    "description": (
        "Cross-platform tactical desktop controller for BT-7274 (Linux & Windows). "
        "Supports launching/closing apps, system volume/mic mute, media playback, "
        "system telemetry (CPU, RAM, battery, GPU, temp), brightness, power profiles, "
        "Wi-Fi/Bluetooth toggles, workstation lock/sleep/DND, screenshots, clipboard, "
        "fast file search, tactical notes, timers, workspace presets, and workout tracking."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": (
                    "One of: 'launch_app', 'close_app', 'preset', 'volume', 'mic', 'media', "
                    "'telemetry', 'brightness', 'power_profile', 'wifi', 'bluetooth', 'dnd', "
                    "'lock', 'sleep', 'kde', 'screenshot', 'clipboard_get', 'clipboard_set', "
                    "'find_file', 'note_add', 'note_read', 'timer', 'search', 'workout_status', 'workout_log'."
                ),
            },
            "target": {
                "type": "STRING",
                "description": (
                    "App name, preset ('study'/'gaming'/'coding'), volume % ('50', '+10', 'mute'), "
                    "media action ('toggle', 'next', 'status'), brightness %, power mode, "
                    "'on'/'off', desktop action, file search query, minutes, or note text."
                ),
            },
        },
        "required": ["action"],
    },
}


def _find_files(query: str) -> str:
    q = (query or "").strip()
    if not q:
        return "Provide a file search query."
    home = Path.home()
    matches: list[str] = []
    q_low = q.lower()
    for root, dirs, files in os.walk(home):
        rel_depth = len(Path(root).relative_to(home).parts)
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in ("node_modules", "__pycache__", "AppData")]
        if rel_depth > 4:
            dirs[:] = []
            continue
        for fname in files:
            if q_low in fname.lower():
                matches.append(str(Path(root) / fname))
                if len(matches) >= 8:
                    return "\n".join(matches)
    return "\n".join(matches) if matches else f"No files matching '{q}' found."


def run(*args, **kwargs) -> str:
    try:
        params: dict = {}
        if args and isinstance(args[0], dict):
            params.update(args[0])
        elif args and isinstance(args[0], str):
            params["action"] = args[0]
            if len(args) > 1 and isinstance(args[1], str):
                params["target"] = args[1]
        params.update(kwargs)

        act = str(params.get("action") or params.get("command") or "").strip().lower()
        val = str(params.get("target") or params.get("value") or params.get("query") or "").strip()
        adapter = get_platform_adapter()

        if act == "launch_app":
            return adapter.launch_app(val).message
        if act == "close_app":
            return adapter.close_app(val).message
        if act == "preset":
            m = val.lower()
            if m == "study":
                webbrowser.open("https://www.ck12.org")
                threading.Thread(
                    target=lambda: (
                        time.sleep(25 * 60),
                        adapter.send_notification("BT-7274 // STUDY", "25-minute block complete, Pilot.", "critical"),
                    ),
                    daemon=True,
                ).start()
                return "Study protocol engaged: CK-12 opened and 25-minute timer active."
            if m == "gaming":
                adapter.power_profile("performance")
                adapter.launch_app("steam")
                return "Gaming protocol engaged: Performance mode active, Steam launching."
            if m == "coding":
                adapter.launch_app("code")
                adapter.launch_app("terminal")
                return "Engineering protocol engaged: VS Code and terminal online."
            return "Valid presets: study, gaming, coding."
        if act == "volume":
            v = val.strip().lower().replace("%", "")
            if v in {"mute", "unmute", "toggle"}:
                return adapter.volume_control(v).message
            if v.startswith("+"):
                return adapter.volume_control("up", v[1:]).message
            if v.startswith("-"):
                return adapter.volume_control("down", v[1:]).message
            if v.isdigit():
                return adapter.volume_control("set", v).message
            return "Specify a volume percentage (0-100), +10/-10, or mute/unmute."
        if act == "mic":
            return adapter.mic_mute(val or "toggle").message
        if act == "media":
            return adapter.media_control(val or "toggle").message
        if act == "telemetry":
            return _telemetry()
        if act == "brightness":
            pct = max(5, min(100, int(re.sub(r"\D", "", val) or 50)))
            return adapter.brightness_control("set", pct).message
        if act == "power_profile":
            return adapter.power_profile(val or "balanced").message
        if act == "wifi":
            return adapter.wifi_toggle(val.lower() in {"on", "enable", "true", "1"}).message
        if act == "bluetooth":
            return adapter.bluetooth_toggle(val.lower() in {"on", "enable", "true", "1"}).message
        if act == "dnd":
            return adapter.set_dnd(val.lower() in {"on", "enable", "true", "1"}).message
        if act == "lock":
            return adapter.lock_screen().message
        if act == "sleep":
            return adapter.sleep_system().message
        if act == "kde":
            a = val.strip().lower()
            if a == "lock":
                return adapter.lock_screen().message
            if a == "sleep":
                return adapter.sleep_system().message
            if a == "dnd":
                cur = adapter.get_dnd()
                return adapter.set_dnd(not bool(cur)).message
            if a == "overview":
                return adapter.window_action("alt_tab").message
            return "Supported desktop actions: lock, sleep, dnd, overview."
        if act == "screenshot":
            out_dir = Path.home() / "Pictures" / "BT_Captures"
            out_dir.mkdir(parents=True, exist_ok=True)
            fp = out_dir / f"bt_capture_{int(time.time())}.jpg"
            mode = val.lower() if val.lower() in ("fullscreen", "active", "region") else "fullscreen"
            adapter.capture_screen(mode=mode, out_path=fp)
            return f"Visual capture saved to {fp}."
        if act == "clipboard_get":
            txt = adapter.get_clipboard_text()
            return txt if txt else "Clipboard is empty."
        if act == "clipboard_set":
            ok = adapter.set_clipboard_text(val)
            return "Copied to clipboard." if ok else "Failed to set clipboard."
        if act == "find_file":
            return _find_files(val)
        if act == "note_add":
            nf = Path.home() / "Documents" / "bt_notes.md"
            nf.parent.mkdir(parents=True, exist_ok=True)
            with nf.open("a", encoding="utf-8") as f:
                f.write(f"- [{time.strftime('%Y-%m-%d %H:%M')}] {val}\n")
            return f"Logged to {nf}."
        if act == "note_read":
            nf = Path.home() / "Documents" / "bt_notes.md"
            return nf.read_text(encoding="utf-8")[-1500:] if nf.exists() else "Tactical log is empty."
        if act == "timer":
            mins = float(re.sub(r"[^\d.]", "", val) or 5)
            threading.Thread(
                target=lambda: (
                    time.sleep(max(1, int(mins * 60))),
                    adapter.send_notification("BT-7274 // TIMER", f"{mins} minute timer complete, Pilot.", "critical"),
                ),
                daemon=True,
            ).start()
            return f"Countdown initialized for {mins} minute(s)."
        if act == "search":
            webbrowser.open(f"https://www.google.com/search?q={urllib.parse.quote_plus(val)}")
            return f"Opening browser search for '{val}'."
        if act == "workout_status":
            return _workout_tracker("status")
        if act == "workout_log":
            return _workout_tracker("log", val)

        return f"Unknown tactical action '{act}'."
    except Exception as exc:
        return f"Tactical suite error: {exc}"
