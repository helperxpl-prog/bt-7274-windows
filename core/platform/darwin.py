"""
core/platform/darwin.py — Native macOS OS Adapter for BT-7274.

Implements the full `PlatformAdapter` contract using native macOS interfaces:
- App Launching: `open -a` + `/Applications` / `~/Applications` / `/System/Applications` bundle lookup
- Window & Clipboard: `osascript` (System Events) + `pbcopy`/`pbpaste` + CoreGraphics (`core.mac_input`)
- System Controls: Focus/DND (`shortcuts` / `defaults` fallback), `osascript` volume/mic,
  `Music`/`Spotify`/`nowplaying-cli` media control, `networksetup` Wi-Fi, `blueutil` Bluetooth,
  `pmset` lock/sleep/power profile, `screencapture` fullscreen/window capture
- Packaging Helpers: `~/Desktop` `.app` bundle + `~/Library/LaunchAgents` autostart
"""
from __future__ import annotations

import logging
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Optional

import psutil

from core.platform.base import (
    ActionResult,
    ActiveWindowInfo,
    PlatformAdapter,
    SystemStats,
    compress_image_bytes,
)

log = logging.getLogger("bt7274.platform.darwin")


class DarwinPlatformAdapter(PlatformAdapter):
    os_name = "darwin"

    def __init__(self) -> None:
        self._dnd_local_state = False

    def _run(
        self,
        cmd: list[str],
        timeout: float = 4.0,
        input_text: Optional[str] = None,
    ) -> tuple[bool, str]:
        try:
            proc = subprocess.run(
                cmd,
                input=input_text,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            out = (proc.stdout or proc.stderr or "").strip()
            return proc.returncode == 0, out
        except Exception as exc:
            return False, str(exc)

    def _osascript(self, script: str, timeout: float = 3.0) -> tuple[bool, str]:
        if not shutil.which("osascript"):
            return False, "osascript unavailable"
        return self._run(["osascript", "-e", script], timeout=timeout)

    def _resolve_app_bundle(self, app_name: str) -> str:
        norm = self.normalize_app_name(app_name)
        q_low = norm.lower().replace(".app", "")
        search_roots = [
            Path("/Applications"),
            Path("/System/Applications"),
            Path("/System/Applications/Utilities"),
            Path.home() / "Applications",
        ]
        for root in search_roots:
            if not root.is_dir():
                continue
            try:
                for entry in root.iterdir():
                    if entry.suffix.lower() == ".app":
                        stem = entry.stem.lower()
                        if stem == q_low or q_low in stem:
                            return str(entry)
            except Exception:
                continue
        return norm

    def capabilities(self) -> dict[str, bool]:
        return {
            "telemetry": True,
            "osascript": shutil.which("osascript") is not None,
            "screencapture": shutil.which("screencapture") is not None,
            "clipboard": shutil.which("pbpaste") is not None,
            "media": shutil.which("nowplaying-cli") is not None or shutil.which("osascript") is not None,
        }

    # ── App Launcher ──────────────────────────────────────────────────────────

    def launch_app(self, app_name: str, confirm_enter: bool = True) -> ActionResult:
        raw = (app_name or "").strip()
        if not raw:
            return ActionResult(False, "No application name specified.")
        if raw.startswith(("http://", "https://")):
            return self.open_url(raw)

        resolved = self._resolve_app_bundle(raw)
        if shutil.which("open"):
            ok, out = self._run(["open", "-a", resolved], timeout=5.0)
            if ok:
                return ActionResult(True, f"Launched {Path(resolved).stem or raw}.")
            # Retry once with original raw name
            if resolved != raw:
                ok2, out2 = self._run(["open", "-a", raw], timeout=5.0)
                if ok2:
                    return ActionResult(True, f"Launched {raw}.")
                return ActionResult(False, f"Could not launch '{raw}': {out2 or out}")
            return ActionResult(False, f"Could not launch '{raw}': {out}")

        if shutil.which(resolved):
            try:
                subprocess.Popen([resolved], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return ActionResult(True, f"Launched {resolved}.")
            except Exception as exc:
                return ActionResult(False, f"Could not launch '{raw}': {exc}")
        return ActionResult(False, f"Application '{raw}' could not be launched.")

    def close_app(self, app_name: str) -> ActionResult:
        raw = (app_name or "").strip()
        if not raw:
            return ActionResult(False, "No application specified.")
        norm = self.normalize_app_name(raw)
        safe = norm.replace('"', "")
        ok, _ = self._osascript(f'tell application "{safe}" to quit')
        if ok:
            return ActionResult(True, f"Closed {norm}.")
        # Fallback to psutil/pkill
        killed = 0
        targets = {raw.lower(), norm.lower()}
        for p in psutil.process_iter(["pid", "name"]):
            pname = str(p.info.get("name") or "").lower()
            if any(t in pname for t in targets):
                try:
                    p.terminate()
                    killed += 1
                except Exception:
                    pass
        return ActionResult(killed > 0, f"Closed {norm}." if killed else f"No running process found for '{raw}'.")

    def focus_app(self, app_name: str) -> ActionResult:
        norm = self.normalize_app_name(app_name).replace('"', "")
        ok, _ = self._osascript(f'tell application "{norm}" to activate')
        if ok:
            return ActionResult(True, f"Focused {norm}.")
        return self.launch_app(app_name)

    # ── Window & Clipboard Context ────────────────────────────────────────────

    def get_active_window(self) -> ActiveWindowInfo:
        script = (
            'tell application "System Events"\n'
            '  set fp to first application process whose frontmost is true\n'
            '  set pname to name of fp\n'
            '  set ppid to unix id of fp\n'
            '  set wtitle to ""\n'
            '  try\n'
            '    set wtitle to name of front window of fp\n'
            '  end try\n'
            '  return pname & "||" & (ppid as string) & "||" & wtitle\n'
            'end tell'
        )
        ok, out = self._osascript(script, timeout=2.0)
        if ok and "||" in out:
            parts = out.split("||", 2)
            app_name = parts[0].strip()
            pid = int(parts[1]) if parts[1].strip().isdigit() else 0
            title = parts[2].strip() if len(parts) > 2 else ""
            return ActiveWindowInfo(
                title=title or app_name,
                app_name=app_name,
                class_name=app_name,
                pid=pid,
                window_id=app_name,
            )
        return ActiveWindowInfo()

    def list_windows(self) -> list[ActiveWindowInfo]:
        script = (
            'tell application "System Events"\n'
            '  set outLines to {}\n'
            '  repeat with p in (every application process whose background only is false)\n'
            '    set pname to name of p\n'
            '    set ppid to unix id of p\n'
            '    set wtitle to pname\n'
            '    try\n'
            '      if (count of windows of p) > 0 then set wtitle to name of front window of p\n'
            '    end try\n'
            '    set end of outLines to (pname & "||" & (ppid as string) & "||" & wtitle)\n'
            '  end repeat\n'
            '  set AppleScript\'s text item delimiters to "\\n"\n'
            '  return outLines as string\n'
            'end tell'
        )
        ok, out = self._osascript(script, timeout=3.0)
        wins: list[ActiveWindowInfo] = []
        if not ok or not out:
            return wins
        for line in out.splitlines():
            parts = line.split("||", 2)
            if len(parts) >= 2:
                app_name = parts[0].strip()
                pid = int(parts[1]) if parts[1].strip().isdigit() else 0
                title = parts[2].strip() if len(parts) > 2 else app_name
                wins.append(
                    ActiveWindowInfo(
                        title=title or app_name,
                        app_name=app_name,
                        class_name=app_name,
                        pid=pid,
                        window_id=app_name,
                    )
                )
        return wins

    def window_action(self, action: str, target: str = "") -> ActionResult:
        act = (action or "focus").strip().lower()
        if act == "list":
            wins = self.list_windows()
            return ActionResult(
                True,
                "Open windows:\n" + "\n".join(f"- {w.app_name}: {w.title}" for w in wins)
                if wins
                else "No open windows detected.",
                data=wins,
            )
        if act == "alt_tab":
            return self.send_keys("cmd", "tab")
        if act == "show_desktop":
            return self.send_keys("f11")

        app_target = (target or "").strip() or self.get_active_window().app_name
        if not app_target:
            return ActionResult(False, "No target window available.")
        safe = self.normalize_app_name(app_target).replace('"', "")

        if act == "focus":
            ok, _ = self._osascript(f'tell application "{safe}" to activate')
            return ActionResult(ok, f"Focused {safe}." if ok else f"Could not focus {safe}.")
        if act == "minimize":
            ok, _ = self._osascript(
                f'tell application "System Events" to tell process "{safe}" to set value of attribute "AXMinimized" of front window to true'
            )
            return ActionResult(ok, f"Minimized {safe}." if ok else f"Could not minimize {safe}.")
        if act == "maximize":
            ok, _ = self._osascript(
                f'tell application "System Events" to tell process "{safe}" to click button 2 of front window'
            )
            return ActionResult(ok, f"Toggled fullscreen/zoom on {safe}." if ok else f"Could not zoom {safe}.")
        if act == "close":
            ok, _ = self._osascript(
                f'tell application "System Events" to tell process "{safe}" to click button 1 of front window'
            )
            return ActionResult(ok, f"Closed {safe} window." if ok else f"Could not close {safe} window.")
        return ActionResult(False, f"Unsupported window action '{act}'.")

    def get_clipboard_text(self) -> str:
        if shutil.which("pbpaste"):
            ok, out = self._run(["pbpaste"], timeout=1.0)
            if ok:
                return out
        try:
            import pyperclip
            return str(pyperclip.paste() or "")
        except Exception:
            return ""

    def set_clipboard_text(self, text: str) -> bool:
        if shutil.which("pbcopy"):
            ok, _ = self._run(["pbcopy"], timeout=1.0, input_text=text or "")
            if ok:
                return True
        try:
            import pyperclip
            pyperclip.copy(text)
            return True
        except Exception:
            return False

    def get_selected_text(self, fallback_to_clipboard: bool = True) -> str:
        prior = self.get_clipboard_text()
        sentinel = f"__BT7274_SEL_{time.monotonic_ns()}__"
        try:
            if self.set_clipboard_text(sentinel):
                self.send_keys("cmd", "c")
                time.sleep(0.12)
                copied = self.get_clipboard_text()
                if copied and copied != sentinel:
                    return copied
        except Exception:
            pass
        finally:
            if prior is not None:
                self.set_clipboard_text(prior)
        return prior if fallback_to_clipboard else ""

    # ── System Controls ───────────────────────────────────────────────────────

    def get_dnd(self) -> Optional[bool]:
        if shutil.which("defaults"):
            ok, out = self._run(
                ["defaults", "-currentHost", "read", "com.apple.notificationcenterui", "doNotDisturb"],
                timeout=1.5,
            )
            if ok and out.strip() in ("0", "1"):
                return out.strip() == "1"
        return self._dnd_local_state

    def set_dnd(self, enabled: bool) -> ActionResult:
        enabled = bool(enabled)
        # Try Apple Shortcuts ("Turn On Focus" / "Turn Off Focus") if user has them
        if shutil.which("shortcuts"):
            shortcut_name = "Turn On Focus" if enabled else "Turn Off Focus"
            ok_list, list_out = self._run(["shortcuts", "list"], timeout=2.0)
            if ok_list and shortcut_name.lower() in list_out.lower():
                ok_s, _ = self._run(["shortcuts", "run", shortcut_name], timeout=4.0)
                if ok_s:
                    self._dnd_local_state = enabled
                    return ActionResult(True, f"Do-Not-Disturb {'enabled' if enabled else 'disabled'} (macOS Shortcuts).")
        self._dnd_local_state = enabled
        return ActionResult(
            True,
            f"In-app alert mute {'enabled' if enabled else 'disabled'} (macOS Focus Shortcut not configured).",
        )

    def media_control(
        self,
        command: str,
        seconds: int = 10,
        value: str = "",
        player: str = "",
        ignore_player: str = "",
        all_players: bool = False,
    ) -> ActionResult:
        cmd = (command or "play-pause").strip().lower().replace("_", "-")
        if cmd == "toggle":
            cmd = "play-pause"

        if shutil.which("nowplaying-cli"):
            if cmd == "play-pause":
                ok, out = self._run(["nowplaying-cli", "togglePlayPause"])
                return ActionResult(ok, "Toggled media playback." if ok else out)
            if cmd in ("play", "pause", "next", "previous"):
                ok, out = self._run(["nowplaying-cli", cmd])
                return ActionResult(ok, f"Executed media {cmd}." if ok else out)
            if cmd == "status":
                ok, out = self._run(["nowplaying-cli", "get", "playbackRate"])
                state = "Playing" if (ok and out.strip() not in ("0", "0.0", "")) else "Paused"
                return ActionResult(ok, f"Playback status: {state}")

        app_name = (player or "").strip() or "Music"
        if app_name.lower() == "browser":
            app_name = "Music"
        ap_cmd = {
            "play-pause": "playpause",
            "play": "play",
            "pause": "pause",
            "next": "next track",
            "previous": "previous track",
            "stop": "stop",
        }.get(cmd)
        if ap_cmd:
            for candidate in (app_name, "Spotify"):
                ok, _ = self._osascript(
                    f'tell application "{candidate}" to if it is running then {ap_cmd}'
                )
                if ok:
                    return ActionResult(True, f"Executed {cmd} on {candidate}.")
        if cmd == "status":
            for candidate in ("Spotify", "Music"):
                ok, out = self._osascript(
                    f'tell application "{candidate}" to if it is running then return (player state as string) & ": " & (name of current track as string)'
                )
                if ok and out:
                    return ActionResult(True, f"Playback status: {out}")
            return ActionResult(False, "No active macOS media player found.")
        return ActionResult(False, f"Unsupported media command '{cmd}' on macOS.")

    def volume_control(self, action: str, value: str = "") -> ActionResult:
        act = (action or "").strip().lower()
        if act == "mute":
            ok, _ = self._osascript("set volume with output muted")
            return ActionResult(ok, "Audio muted." if ok else "Failed to mute.")
        if act == "unmute":
            ok, _ = self._osascript("set volume without output muted")
            return ActionResult(ok, "Audio unmuted." if ok else "Failed to unmute.")
        if act == "get":
            ok, out = self._osascript("output volume of (get volume settings)")
            return ActionResult(ok, f"Volume is {out}%." if ok else "Could not read volume.")
        if act in ("up", "down"):
            delta = 10
            m = re.search(r"\d+", value or "")
            if m:
                delta = int(m.group())
            op = "+" if act == "up" else "-"
            ok, _ = self._osascript(
                f"set cur to output volume of (get volume settings)\nset volume output volume (cur {op} {delta})"
            )
            return ActionResult(ok, f"Adjusted volume {act} {delta}%." if ok else "Volume adjust failed.")
        if act == "set":
            m = re.search(r"\d+", value or "50")
            lvl = max(0, min(100, int(m.group()) if m else 50))
            ok, _ = self._osascript(f"set volume output volume {lvl}")
            return ActionResult(ok, f"Volume set to {lvl}%." if ok else "Volume set failed.")
        return ActionResult(False, f"Unsupported volume action '{action}'.")

    def mic_mute(self, state: str = "toggle") -> ActionResult:
        st = (state or "toggle").strip().lower()
        ok, cur_s = self._osascript("input volume of (get volume settings)")
        cur = int(cur_s) if (ok and cur_s.strip().isdigit()) else 50
        if st == "mute" or (st == "toggle" and cur > 0):
            ok2, _ = self._osascript("set volume input volume 0")
            return ActionResult(ok2, "Microphone muted.")
        ok2, _ = self._osascript("set volume input volume 75")
        return ActionResult(ok2, "Microphone unmuted.")

    def brightness_control(self, action: str, value: Optional[int] = None) -> ActionResult:
        act = (action or "").strip().lower()
        if shutil.which("brightness"):
            if act == "set" and value is not None:
                lvl = max(0.05, min(1.0, float(value) / 100.0))
                ok, _ = self._run(["brightness", f"{lvl:.2f}"])
                return ActionResult(ok, f"Brightness set to {value}%." if ok else "Failed to set brightness.")
        # CoreGraphics brightness keys fallback (144=up, 145=down)
        if act in ("up", "down"):
            code = 144 if act == "up" else 145
            ok, _ = self._osascript(f'tell application "System Events" to key code {code}')
            return ActionResult(ok, f"Adjusted brightness {act}." if ok else "Brightness control requires `brightness` CLI or Accessibility.")
        return ActionResult(False, "Install `brightness` via Homebrew (`brew install brightness`) for exact % control.")

    def power_profile(self, mode: str) -> ActionResult:
        m = (mode or "balanced").strip().lower()
        val = "1" if m in ("power-saver", "saver", "eco", "battery") else "0"
        ok, out = self._run(["pmset", "-a", "lowpowermode", val], timeout=3.0)
        return ActionResult(ok, f"Low Power Mode {'enabled' if val == '1' else 'disabled'}." if ok else f"Power profile change requires admin: {out}")

    def wifi_toggle(self, enabled: bool) -> ActionResult:
        if not shutil.which("networksetup"):
            return ActionResult(False, "networksetup unavailable.")
        ok, ports = self._run(["networksetup", "-listallhardwareports"])
        dev = "en0"
        if ok:
            m = re.search(r"Hardware Port:\s*Wi-Fi\s*\nDevice:\s*(\S+)", ports, re.IGNORECASE)
            if m:
                dev = m.group(1)
        state = "on" if enabled else "off"
        ok2, out = self._run(["networksetup", "-setairportpower", dev, state])
        return ActionResult(ok2, f"Wi-Fi turned {state} ({dev})." if ok2 else f"Wi-Fi toggle failed: {out}")

    def bluetooth_toggle(self, enabled: bool) -> ActionResult:
        if shutil.which("blueutil"):
            ok, out = self._run(["blueutil", "-p", "1" if enabled else "0"])
            return ActionResult(ok, f"Bluetooth {'enabled' if enabled else 'disabled'}." if ok else out)
        return ActionResult(False, "Install `blueutil` (`brew install blueutil`) for macOS Bluetooth toggle.")

    def lock_screen(self) -> ActionResult:
        ok, out = self._run(["pmset", "displaysleepnow"])
        return ActionResult(ok, "Screen locked." if ok else f"Lock failed: {out}")

    def sleep_system(self) -> ActionResult:
        ok, out = self._run(["pmset", "sleepnow"])
        return ActionResult(ok, "Entering sleep mode." if ok else f"Sleep failed: {out}")

    def send_notification(self, title: str, message: str, urgency: str = "normal") -> bool:
        t = (title or "BT-7274").replace('"', '\\"')
        m = (message or "").replace('"', '\\"')
        ok, _ = self._osascript(f'display notification "{m}" with title "{t}"', timeout=2.0)
        return ok

    # ── Screen Capture & Hardware Telemetry ───────────────────────────────────

    def capture_screen(
        self,
        mode: str = "fullscreen",
        out_path: Optional[Path] = None,
    ) -> tuple[bytes, str]:
        m = (mode or "fullscreen").strip().lower()
        tmp = out_path or Path(tempfile.gettempdir()) / f"bt_cap_{time.monotonic_ns()}.png"
        if shutil.which("screencapture"):
            cmd = ["screencapture", "-x"]
            if m == "active":
                # Best-effort front window or fullscreen fallback
                ok, _ = self._run(cmd + [str(tmp)], timeout=5.0)
            else:
                ok, _ = self._run(cmd + [str(tmp)], timeout=5.0)
            if ok and tmp.exists():
                raw = tmp.read_bytes()
                comp, mime = compress_image_bytes(raw, "PNG")
                if out_path is not None and mime == "image/jpeg":
                    out_path.write_bytes(comp)
                elif out_path is None:
                    tmp.unlink(missing_ok=True)
                return comp, mime
        img_bytes, mime = self._capture_mss()
        if out_path is not None and img_bytes:
            out_path.write_bytes(img_bytes)
        return img_bytes, mime

    def get_system_stats(self, include_processes: bool = False) -> SystemStats:
        stats = self.collect_base_stats(include_processes=include_processes)
        # Try Apple Silicon / Intel external osx-cpu-temp / powermetrics if available
        if shutil.which("osx-cpu-temp"):
            ok, out = self._run(["osx-cpu-temp"], timeout=1.0)
            m = re.search(r"([\d.]+)", out or "")
            if ok and m:
                stats.cpu_temp_c = float(m.group(1))
        return stats

    # ── Packaging, Shortcuts & Autostart ──────────────────────────────────────

    def get_desktop_dir(self) -> Path:
        return Path.home() / "Desktop"

    def create_desktop_shortcut(self, script_path: Path, icon_path: Optional[Path] = None) -> ActionResult:
        desktop = self.get_desktop_dir()
        app = desktop / "BT-7274.app"
        mac_dir = app / "Contents" / "MacOS"
        res_dir = app / "Contents" / "Resources"
        mac_dir.mkdir(parents=True, exist_ok=True)
        res_dir.mkdir(exist_ok=True)

        python = Path(sys.executable)
        is_frozen = getattr(sys, "frozen", False)
        launcher = mac_dir / "BT-7274"
        if is_frozen:
            launcher.write_text(f"#!/usr/bin/env bash\nexec \"{python}\" \"$@\"\n", encoding="utf-8")
        else:
            launcher.write_text(
                f"#!/usr/bin/env bash\ncd \"{script_path.parent}\"\nexec \"{python}\" \"{script_path}\" \"$@\"\n",
                encoding="utf-8",
            )
        launcher.chmod(launcher.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)

        plist_data: dict[str, object] = {
            "CFBundleExecutable": "BT-7274",
            "CFBundleIdentifier": "com.bt.assistant",
            "CFBundleName": "BT-7274",
            "CFBundlePackageType": "APPL",
            "CFBundleVersion": "1.0",
        }
        if icon_path and icon_path.exists():
            try:
                import PIL.Image
                icns = res_dir / "AppIcon.icns"
                PIL.Image.open(icon_path).save(icns, format="ICNS")
                plist_data["CFBundleIconFile"] = "AppIcon"
            except Exception:
                pass
        (app / "Contents" / "Info.plist").write_bytes(plistlib.dumps(plist_data))
        return ActionResult(True, f"Created macOS desktop app launcher at {app}")

    def is_autostart_enabled(self) -> bool:
        return (Path.home() / "Library" / "LaunchAgents" / "com.bt.assistant.plist").exists()

    def set_autostart(self, enabled: bool, script_path: Path, assistant_name: str = "BT-7274") -> ActionResult:
        plist_dir = Path.home() / "Library" / "LaunchAgents"
        plist_dir.mkdir(parents=True, exist_ok=True)
        plist = plist_dir / "com.bt.assistant.plist"
        if not enabled:
            plist.unlink(missing_ok=True)
            return ActionResult(True, "macOS auto-start disabled.")
        is_frozen = getattr(sys, "frozen", False)
        prog_args = [str(sys.executable)] if is_frozen else [str(sys.executable), str(script_path)]
        data = {
            "Label": "com.bt.assistant",
            "ProgramArguments": prog_args,
            "RunAtLoad": True,
        }
        plist.write_bytes(plistlib.dumps(data))
        return ActionResult(True, "macOS auto-start enabled (LaunchAgent).")

    # ── Keyboard / Input Automation ───────────────────────────────────────────

    def send_keys(self, *keys: str) -> ActionResult:
        normalized = [k.strip().lower() for k in keys if k and k.strip()]
        if not normalized:
            return ActionResult(False, "No keys provided.")

        # Fast-path common macOS shortcuts using core.mac_input when present
        try:
            from core import mac_input
            if normalized == ["cmd", "tab"]:
                return ActionResult(mac_input.send_command_tab(), "Sent Cmd+Tab.")
        except Exception:
            pass

        mods_map = {
            "cmd": "command down", "command": "command down", "win": "command down", "super": "command down",
            "ctrl": "control down", "control": "control down",
            "alt": "option down", "option": "option down",
            "shift": "shift down",
        }
        key_codes = {"tab": 48, "space": 49, "enter": 36, "return": 36, "esc": 53, "escape": 53, "f11": 103}
        mods = [mods_map[k] for k in normalized if k in mods_map]
        main_keys = [k for k in normalized if k not in mods_map]
        if not main_keys:
            return ActionResult(False, "No main key specified.")
        main = main_keys[-1]
        using = f" using {{{', '.join(mods)}}}" if mods else ""
        if main in key_codes:
            cmd = f'tell application "System Events" to key code {key_codes[main]}{using}'
        else:
            esc = main.replace('"', '\\"')
            cmd = f'tell application "System Events" to keystroke "{esc}"{using}'
        ok, out = self._osascript(cmd, timeout=2.0)
        return ActionResult(ok, f"Sent {'+'.join(normalized)}." if ok else f"send_keys failed: {out}")

    def type_text(self, text: str) -> ActionResult:
        if not text:
            return ActionResult(False, "Empty text.")
        esc = text.replace("\\", "\\\\").replace('"', '\\"')
        ok, out = self._osascript(f'tell application "System Events" to keystroke "{esc}"', timeout=4.0)
        return ActionResult(ok, "Typed text." if ok else f"type_text failed: {out}")

    # ── Native Terminal & Per-Character Live Typing (macOS) ───────────────────

    def detect_terminals(self) -> list[dict[str, str]]:
        cands = [
            ("iTerm2", "iTerm2", "/Applications/iTerm.app"),
            ("Terminal", "Terminal.app", "/System/Applications/Utilities/Terminal.app"),
            ("Terminal", "Terminal.app", "/Applications/Utilities/Terminal.app"),
        ]
        found: list[dict[str, str]] = []
        seen: set[str] = set()
        for tid, label, bundle in cands:
            if tid in seen:
                continue
            if Path(bundle).exists():
                seen.add(tid)
                found.append({"id": tid, "name": label, "bin": bundle})
        if not found:
            found.append({"id": "Terminal", "name": "Terminal.app", "bin": "Terminal"})
        return found

    def get_typing_diagnostics(self) -> dict[str, object]:
        trusted = False
        try:
            from core import mac_input
            trusted = mac_input.is_accessibility_trusted()
        except Exception:
            pass
        if sys.platform != "darwin":
            return {
                "ready": False,
                "backend": "mock_quartz",
                "message": "macOS Quartz live typing only runs on darwin.",
                "setup_hint": "",
            }
        if trusted:
            return {
                "ready": True,
                "backend": "quartz_cgevent",
                "message": "macOS Quartz CGEvent Unicode typing ready (Accessibility trusted).",
                "setup_hint": "",
            }
        return {
            "ready": False,
            "backend": "quartz_blocked",
            "message": "macOS Accessibility permission missing for live keystroke injection.",
            "setup_hint": "Enable BT-7274 in System Settings -> Privacy & Security -> Accessibility.",
        }

    def launch_terminal(
        self,
        working_dir: Optional[str] = None,
        preferred: str = "",
        shell: str = "",
        title: str = "BT-7274 // Ops Terminal",
    ) -> ActionResult:
        cwd = str(Path(working_dir).expanduser()) if working_dir else str(Path.home())
        if not os.path.isdir(cwd):
            cwd = str(Path.home())

        terms = self.detect_terminals()
        app_target = terms[0]["name"] if terms else "Terminal"
        if preferred:
            pref = preferred.strip().lower()
            for t in terms:
                if pref in t["id"].lower() or pref in t["name"].lower():
                    app_target = t["id"]
                    break

        if shutil.which("open"):
            ok, out = self._run(["open", "-a", app_target.replace(".app", ""), cwd], timeout=5.0)
            if ok:
                return ActionResult(
                    True,
                    f"Launched {app_target}.",
                    data={"terminal": app_target, "title": title, "cwd": cwd},
                )
        ok, out = self._osascript(f'tell application "{app_target.replace(".app", "")}" to activate', timeout=4.0)
        return ActionResult(
            ok,
            f"Activated {app_target}." if ok else f"Failed to launch {app_target}: {out}",
            data={"terminal": app_target, "title": title, "cwd": cwd},
        )

    def focus_terminal(self, target_title: str = "", preferred: str = "") -> ActionResult:
        wins = self.list_windows()
        pref_low = (preferred or "").strip().lower()
        term_keys = ["iterm2", "iterm", "terminal"]
        if pref_low:
            term_keys.insert(0, pref_low)

        chosen: Optional[ActiveWindowInfo] = None
        if target_title:
            tq = target_title.strip().lower()
            for w in wins:
                if tq in (w.title or "").lower():
                    chosen = w
                    break

        if chosen is None:
            for w in wins:
                hay = f"{w.app_name} {w.title}".lower()
                if any(k in hay for k in term_keys):
                    chosen = w
                    break

        if chosen is None:
            return ActionResult(False, "No open macOS terminal window found.")

        safe = (chosen.app_name or "Terminal").replace('"', "")
        ok, out = self._osascript(f'tell application "{safe}" to activate', timeout=3.0)
        return ActionResult(ok, f"Focused {safe}." if ok else f"Could not focus {safe}: {out}", data=chosen)

    def type_char(self, ch: str) -> ActionResult:
        if not ch:
            return ActionResult(True, "Empty char.")
        try:
            from core import mac_input
            if ch in ("\n", "\r"):
                if mac_input.send_hotkey(mac_input.KEY_RETURN, 0):
                    return ActionResult(True, "Sent Return.")
            elif ch == "\t":
                if mac_input.send_hotkey(mac_input.KEY_TAB, 0):
                    return ActionResult(True, "Sent Tab.")
            elif mac_input.type_unicode_char(ch):
                return ActionResult(True, "Typed char via Quartz.")
        except Exception as exc:
            log.debug("mac_input type_char fallback: %s", exc)

        if ch in ("\n", "\r"):
            ok, out = self._osascript('tell application "System Events" to key code 36', timeout=1.5)
            return ActionResult(ok, "Sent Return." if ok else out)
        if ch == "\t":
            ok, out = self._osascript('tell application "System Events" to key code 48', timeout=1.5)
            return ActionResult(ok, "Sent Tab." if ok else out)
        esc = ch.replace("\\", "\\\\").replace('"', '\\"')
        ok, out = self._osascript(f'tell application "System Events" to keystroke "{esc}"', timeout=1.5)
        return ActionResult(ok, "Typed char." if ok else f"type_char failed: {out}")

    def release_modifiers(self) -> ActionResult:
        try:
            from core import mac_input
            mac_input.emergency_release()
        except Exception:
            pass
        return ActionResult(True, "Released macOS modifier keys.")

    def open_file_default(self, path: str | Path) -> ActionResult:
        p = Path(path).expanduser().resolve()
        if not p.exists():
            return ActionResult(False, f"File not found: {p}")
        if shutil.which("open"):
            ok, out = self._run(["open", str(p)], timeout=5.0)
            return ActionResult(ok, f"Opened {p.name}." if ok else f"Open failed: {out}")
        return ActionResult(False, "macOS `open` tool unavailable.")

    def reveal_in_folder(self, path: str | Path) -> ActionResult:
        p = Path(path).expanduser().resolve()
        if shutil.which("open"):
            cmd = ["open", "-R", str(p)] if p.is_file() else ["open", str(p if p.is_dir() else p.parent)]
            ok, out = self._run(cmd, timeout=5.0)
            return ActionResult(ok, f"Revealed {p.name} in Finder." if ok else f"Reveal failed: {out}")
        return ActionResult(False, "macOS `open` tool unavailable.")
