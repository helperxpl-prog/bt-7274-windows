"""
core/platform/linux.py — Linux Platform Adapter (Wayland KDE/Hyprland/GNOME & X11).
"""
from __future__ import annotations

import glob
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Optional

import psutil

from core.platform.base import (
    APP_ALIASES,
    ActionResult,
    ActiveWindowInfo,
    PlatformAdapter,
    SystemStats,
    compress_image_bytes,
)

log = logging.getLogger("bt7274.platform.linux")

_TERMINAL_FALLBACKS = (
    "konsole",
    "kitty",
    "alacritty",
    "wezterm",
    "gnome-terminal",
    "xfce4-terminal",
    "tilix",
    "x-terminal-emulator",
    "xterm",
)

# Linux evdev keycodes (input-event-codes.h) for ydotool
_EVDEV_KEYS: dict[str, int] = {
    "esc": 1, "escape": 1,
    "1": 2, "2": 3, "3": 4, "4": 5, "5": 6, "6": 7, "7": 8, "8": 9, "9": 10, "0": 11,
    "backspace": 14, "tab": 15,
    "enter": 28, "return": 28,
    "ctrl": 29, "control": 29, "leftctrl": 29,
    "shift": 42, "leftshift": 42,
    "alt": 56, "leftalt": 56,
    "space": 57,
    "slash": 53, "/": 53,
    "f11": 87,
    "home": 102, "up": 103, "pageup": 104, "pgup": 104,
    "left": 105, "right": 106, "end": 107, "down": 108,
    "pagedown": 109, "pgdn": 109, "delete": 111,
    "meta": 125, "super": 125, "win": 125,
    "q": 16, "w": 17, "e": 18, "r": 19, "t": 20, "y": 21, "u": 22, "i": 23, "o": 24, "p": 25,
    "a": 30, "s": 31, "d": 32, "f": 33, "g": 34, "h": 35, "j": 36, "k": 37, "l": 38,
    "z": 44, "x": 45, "c": 46, "v": 47, "b": 48, "n": 49, "m": 50,
}

_XDOTOOL_KEYS: dict[str, str] = {
    "esc": "Escape", "escape": "Escape",
    "backspace": "BackSpace", "tab": "Tab",
    "enter": "Return", "return": "Return",
    "ctrl": "Control_L", "control": "Control_L", "leftctrl": "Control_L",
    "shift": "Shift_L", "leftshift": "Shift_L",
    "alt": "Alt_L", "leftalt": "Alt_L",
    "space": "space", "slash": "slash", "/": "slash",
    "f11": "F11",
    "home": "Home", "up": "Up", "pageup": "Prior", "pgup": "Prior",
    "left": "Left", "right": "Right", "end": "End", "down": "Down",
    "pagedown": "Next", "pgdn": "Next", "delete": "Delete",
    "meta": "Super_L", "super": "Super_L", "win": "Super_L",
}


class LinuxPlatformAdapter(PlatformAdapter):
    """Unified Linux adapter supporting Wayland (KDE/Hyprland/GNOME) & X11."""

    os_name = "linux"

    def __init__(self) -> None:
        self._dnd_inhibit_cookie: Optional[int] = None
        self._dnd_dbus_iface = None
        self._dnd_local_state: Optional[bool] = None
        self._nvml_lib = None
        self._nvml_failed = False

    def _run(
        self,
        cmd: list[str],
        timeout: float = 3.0,
        input_text: Optional[str] = None,
        env: Optional[dict] = None,
    ) -> tuple[bool, str]:
        try:
            res = subprocess.run(
                cmd,
                input=input_text,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=env,
                check=False,
            )
            out = (res.stdout or res.stderr or "").strip()
            return res.returncode == 0, out
        except FileNotFoundError:
            return False, f"Missing binary: {cmd[0]}"
        except subprocess.TimeoutExpired:
            return False, f"Command timed out: {' '.join(cmd)}"
        except Exception as exc:
            return False, str(exc)

    def _ydotool_env(self) -> dict[str, str]:
        env = os.environ.copy()
        if "YDOTOOL_SOCKET" not in env:
            uid = os.getuid() if hasattr(os, "getuid") else 1000
            xdg_rt = env.get("XDG_RUNTIME_DIR", f"/run/user/{uid}")
            for cand in (f"{xdg_rt}/.ydotool_socket", f"/run/user/{uid}/.ydotool_socket", "/tmp/.ydotool_socket"):
                if os.path.exists(cand):
                    env["YDOTOOL_SOCKET"] = cand
                    break
        return env

    def _is_wayland(self) -> bool:
        return (
            os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland"
            or bool(os.environ.get("WAYLAND_DISPLAY"))
        )

    def _is_kde(self) -> bool:
        de = os.environ.get("XDG_CURRENT_DESKTOP", "").lower()
        return "kde" in de or "plasma" in de or bool(shutil.which("kdotool"))

    def capabilities(self) -> dict[str, bool]:
        return {
            "telemetry": True,
            "wayland": self._is_wayland(),
            "kde": self._is_kde(),
            "launcher_krunner": bool(shutil.which("krunner") or shutil.which("qdbus6") or shutil.which("qdbus")),
            "window_kdotool": bool(shutil.which("kdotool")),
            "window_hyprctl": bool(shutil.which("hyprctl")),
            "window_x11": bool(shutil.which("xdotool") or shutil.which("wmctrl")),
            "input_ydotool": bool(shutil.which("ydotool")),
            "media_playerctl": bool(shutil.which("playerctl")),
            "audio_wpctl": bool(shutil.which("wpctl") or shutil.which("pactl")),
            "capture_spectacle": bool(shutil.which("spectacle")),
            "capture_grim": bool(shutil.which("grim")),
            "clipboard_wayland": bool(shutil.which("wl-paste") and shutil.which("wl-copy")),
            "clipboard_x11": bool(shutil.which("xclip") or shutil.which("xsel")),
            "notify": bool(shutil.which("notify-send")),
        }

    # ── App Launcher ──────────────────────────────────────────────────────────

    def _clean_krunner_query(self, raw: str) -> str:
        q = (raw or "").strip().strip('"\'`').replace("%", "").strip()
        low = q.lower()
        if low in APP_ALIASES:
            linux_target = APP_ALIASES[low].get("linux", "")
            if linux_target and not linux_target.startswith("http"):
                return linux_target.replace("--", "")
        return q

    def _launch_via_krunner(self, app_name: str, confirm_enter: bool = True) -> ActionResult:
        query = self._clean_krunner_query(app_name)
        if not query:
            return ActionResult(False, "Empty query for KRunner.")
        qdbus_bin = shutil.which("qdbus6") or shutil.which("qdbus")
        krunner_bin = shutil.which("krunner")
        if not qdbus_bin and not krunner_bin:
            return ActionResult(False, "KRunner unavailable.")

        opened = False
        if qdbus_bin:
            ok, _ = self._run([qdbus_bin, "org.kde.krunner", "/App", "org.kde.krunner.App.query", query], timeout=2.0)
            opened = ok
        if not opened and krunner_bin:
            try:
                subprocess.Popen(
                    [krunner_bin, query],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                opened = True
            except Exception as exc:
                return ActionResult(False, f"KRunner launch failed: {exc}")

        if not opened:
            return ActionResult(False, "Failed to query KRunner.")
        if not confirm_enter:
            return ActionResult(True, f"Opened KRunner search for '{query}'.")

        time.sleep(0.25)
        if shutil.which("kdotool"):
            ok, out = self._run(["kdotool", "search", "--class", "krunner"], timeout=0.3)
            if ok and out:
                wid = out.splitlines()[0].strip()
                if wid:
                    self._run(["kdotool", "windowactivate", wid], timeout=0.25)

        res = self.send_keys("enter")
        if not res.ok:
            return ActionResult(False, f"Failed to confirm KRunner launch: {res.message}")
        time.sleep(0.2)
        return ActionResult(True, f"Launched '{query}' via KRunner.")

    def _launch_via_xdg_or_binary(self, app_name: str) -> ActionResult:
        q = (app_name or "").strip().lower()
        normalized = self.normalize_app_name(app_name)
        norm_low = normalized.strip().lower()

        if q in ("terminal", "x-terminal-emulator", "gnome-terminal", "konsole", "console"):
            for term in _TERMINAL_FALLBACKS:
                if shutil.which(term):
                    try:
                        subprocess.Popen(
                            [term],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            start_new_session=True,
                        )
                        return ActionResult(True, f"Opened terminal ({term}).")
                    except Exception:
                        continue

        # Flatpak match
        if shutil.which("flatpak"):
            ok, out = self._run(["flatpak", "list", "--app", "--columns=name,application"], timeout=3.0)
            if ok and out:
                exact_fp, partial_fp = None, None
                for line in out.splitlines():
                    parts = line.split("\t")
                    if len(parts) >= 2:
                        fp_name, fp_id = parts[0].strip().lower(), parts[1].strip()
                        if q in (fp_name, fp_id.lower()) or fp_id.lower().endswith("." + q):
                            exact_fp = fp_id
                            break
                        if q in fp_name and partial_fp is None:
                            partial_fp = fp_id
                chosen_fp = exact_fp or partial_fp
                if chosen_fp:
                    subprocess.Popen(
                        ["flatpak", "run", chosen_fp],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                    return ActionResult(True, f"Launched Flatpak app ({chosen_fp}).")

        # .desktop scan across XDG directories
        xdg_dirs = [os.path.join(d, "applications") for d in os.environ.get("XDG_DATA_DIRS", "").split(":") if d]
        search_dirs = list(dict.fromkeys([
            os.path.expanduser("~/.local/share/applications"),
            os.path.expanduser("~/.local/share/flatpak/exports/share/applications"),
            "/var/lib/flatpak/exports/share/applications",
            "/usr/share/applications",
            "/usr/local/share/applications",
            *xdg_dirs,
        ]))
        queries = [q] + ([norm_low] if norm_low and norm_low != q else [])
        exact_id = partial_id = exact_path = partial_path = None
        for d in search_dirs:
            if not os.path.isdir(d):
                continue
            for path in glob.glob(os.path.join(d, "*.desktop")):
                did = os.path.basename(path)
                stem = did[:-8].lower()
                if any(cand == stem or stem.endswith("." + cand) for cand in queries):
                    exact_id, exact_path = did, path
                    break
                try:
                    with open(path, "r", encoding="utf-8", errors="ignore") as f:
                        for line in f:
                            if line.startswith("Name="):
                                title = line.split("=", 1)[1].strip().lower()
                                if any(cand == title for cand in queries):
                                    exact_id, exact_path = did, path
                                elif any(cand in title for cand in queries) and partial_id is None:
                                    partial_id, partial_path = did, path
                                break
                except OSError:
                    continue
            if exact_id:
                break

        chosen_id = exact_id or partial_id
        chosen_path = exact_path or partial_path
        if chosen_id:
            for cmd in (["gtk-launch", chosen_id], ["kioclient", "exec", chosen_id]):
                if shutil.which(cmd[0]):
                    try:
                        subprocess.Popen(
                            cmd,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            start_new_session=True,
                        )
                        return ActionResult(True, f"Launched desktop application ({chosen_id}).")
                    except Exception:
                        continue
            if chosen_path and os.path.exists(chosen_path):
                try:
                    with open(chosen_path, "r", encoding="utf-8", errors="ignore") as f:
                        for line in f:
                            if line.startswith("Exec="):
                                raw_exec = line.split("=", 1)[1].strip()
                                clean_exec = re.sub(r"%[a-zA-Z]", "", raw_exec).strip()
                                if clean_exec:
                                    subprocess.Popen(
                                        shlex.split(clean_exec),
                                        stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL,
                                        start_new_session=True,
                                    )
                                    return ActionResult(True, f"Launched application ({chosen_id}).")
                                break
                except Exception:
                    pass

        # Direct binary on PATH (supports command with flags like "libreoffice --writer")
        for cand in (normalized, app_name, q, q.replace(" ", "-"), q.replace(" ", "_")):
            parts = shlex.split(cand) if cand else []
            if not parts:
                continue
            binary = shutil.which(parts[0])
            if binary:
                try:
                    subprocess.Popen(
                        [binary, *parts[1:]],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                    return ActionResult(True, f"Launched binary ({binary}).")
                except Exception:
                    continue

        return ActionResult(False, f"Could not find or launch '{app_name}' on Linux.")

    def launch_app(self, app_name: str, confirm_enter: bool = True) -> ActionResult:
        q = (app_name or "").strip()
        if not q:
            return ActionResult(False, "No application name provided.")
        if q.startswith(("http://", "https://", "www.")):
            return self.open_url(q)

        # Prefer direct XDG/binary launch first (fast, headless-safe, works across DEs);
        # fall back to KRunner on KDE when direct desktop/binary lookup misses.
        res = self._launch_via_xdg_or_binary(q)
        if res.ok:
            return res

        if self._is_kde() and (shutil.which("krunner") or shutil.which("qdbus6") or shutil.which("qdbus")):
            k_res = self._launch_via_krunner(q, confirm_enter=confirm_enter)
            if k_res.ok:
                return k_res
            return k_res

        return res

    def close_app(self, app_name: str) -> ActionResult:
        target = (app_name or "").strip().lower()
        if not target:
            return ActionResult(False, "No application name provided.")
        normalized = self.normalize_app_name(target).split()[0].lower()
        candidates = {target, normalized}
        if target == "discord":
            candidates.add("vesktop")

        own_pid = os.getpid()
        killed = 0
        for proc in psutil.process_iter(["pid", "name", "cmdline"]):
            try:
                pid = int(proc.info.get("pid") or 0)
                if pid <= 0 or pid == own_pid:
                    continue
                pname = str(proc.info.get("name") or "").lower()
                cmdline = " ".join(proc.info.get("cmdline") or []).lower()
                if "bt-7274" in cmdline or "main.py" in cmdline:
                    continue
                if any(c in pname or (len(c) >= 4 and c in cmdline) for c in candidates):
                    proc.terminate()
                    killed += 1
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        if killed:
            return ActionResult(True, f"Terminated {killed} process(es) matching '{app_name}'.")
        return ActionResult(False, f"No active process matching '{app_name}'.")

    def focus_app(self, app_name: str) -> ActionResult:
        return self.window_action("focus", target=app_name)

    # ── Window & Clipboard Context ────────────────────────────────────────────

    def _pid_proc_name(self, pid: int) -> str:
        if pid <= 0:
            return ""
        try:
            return psutil.Process(pid).name()
        except Exception:
            return ""

    def get_active_window(self) -> ActiveWindowInfo:
        # 1. KDE Plasma Wayland (kdotool)
        if shutil.which("kdotool"):
            ok, wid = self._run(["kdotool", "getactivewindow"], timeout=0.25)
            wid = wid.strip() if ok else ""
            if wid:
                _, cls = self._run(["kdotool", "getwindowclassname", wid], timeout=0.2)
                _, title = self._run(["kdotool", "getwindowname", wid], timeout=0.2)
                ok_p, pid_s = self._run(["kdotool", "getwindowpid", wid], timeout=0.2)
                pid = int(pid_s) if ok_p and pid_s.isdigit() else 0
                app = self._pid_proc_name(pid) or cls
                return ActiveWindowInfo(
                    title=title,
                    app_name=app,
                    class_name=cls,
                    pid=pid,
                    window_id=wid,
                )

        # 2. Hyprland (hyprctl)
        if shutil.which("hyprctl"):
            ok, out = self._run(["hyprctl", "activewindow", "-j"], timeout=0.25)
            if ok and out:
                try:
                    data = json.loads(out)
                    pid = int(data.get("pid") or 0)
                    cls = str(data.get("class") or "")
                    return ActiveWindowInfo(
                        title=str(data.get("title") or ""),
                        app_name=self._pid_proc_name(pid) or cls,
                        class_name=cls,
                        pid=pid,
                        window_id=str(data.get("address") or ""),
                    )
                except Exception:
                    pass

        # 3. X11 (xdotool)
        if shutil.which("xdotool"):
            ok, wid = self._run(["xdotool", "getactivewindow"], timeout=0.25)
            wid = wid.strip() if ok else ""
            if wid:
                _, title = self._run(["xdotool", "getwindowname", wid], timeout=0.2)
                _, cls = self._run(["xdotool", "getwindowclassname", wid], timeout=0.2)
                ok_p, pid_s = self._run(["xdotool", "getwindowpid", wid], timeout=0.2)
                pid = int(pid_s) if ok_p and pid_s.isdigit() else 0
                return ActiveWindowInfo(
                    title=title,
                    app_name=self._pid_proc_name(pid) or cls,
                    class_name=cls,
                    pid=pid,
                    window_id=wid,
                )

        return ActiveWindowInfo()

    def list_windows(self) -> list[ActiveWindowInfo]:
        windows: list[ActiveWindowInfo] = []
        if shutil.which("kdotool"):
            ok, out = self._run(["kdotool", "search", "--name", ".*"], timeout=0.6)
            if ok and out:
                for wid in out.splitlines():
                    wid = wid.strip()
                    if not wid:
                        continue
                    t_ok, title = self._run(["kdotool", "getwindowname", wid], timeout=0.2)
                    if not t_ok or not title:
                        continue
                    _, cls = self._run(["kdotool", "getwindowclassname", wid], timeout=0.2)
                    windows.append(ActiveWindowInfo(title=title, app_name=cls, class_name=cls, window_id=wid))
                return windows

        if shutil.which("hyprctl"):
            ok, out = self._run(["hyprctl", "clients", "-j"], timeout=0.5)
            if ok and out:
                try:
                    for item in json.loads(out):
                        title = str(item.get("title") or "")
                        if title:
                            cls = str(item.get("class") or "")
                            pid = int(item.get("pid") or 0)
                            windows.append(
                                ActiveWindowInfo(
                                    title=title,
                                    app_name=self._pid_proc_name(pid) or cls,
                                    class_name=cls,
                                    pid=pid,
                                    window_id=str(item.get("address") or ""),
                                )
                            )
                    return windows
                except Exception:
                    pass

        if shutil.which("wmctrl"):
            ok, out = self._run(["wmctrl", "-l", "-x"], timeout=0.5)
            if ok and out:
                for line in out.splitlines():
                    parts = line.split(None, 4)
                    if len(parts) >= 5:
                        windows.append(
                            ActiveWindowInfo(
                                title=parts[4].strip(),
                                app_name=parts[2].strip(),
                                class_name=parts[2].strip(),
                                window_id=parts[0].strip(),
                            )
                        )
        return windows

    def _find_window(self, target: str) -> Optional[ActiveWindowInfo]:
        q = (target or "").strip().lower()
        if not q:
            return None
        norm = self.normalize_app_name(q).split()[0].lower()
        syns = {q, norm}
        if "discord" in q or "vesktop" in q:
            syns.update(("vesktop", "discord"))
        if "browser" in q or "web" in q:
            syns.update(("firefox", "zen", "chrome", "chromium", "brave", "vivaldi"))
        if "terminal" in q or "console" in q:
            syns.update(("konsole", "kitty", "alacritty", "terminal", "xterm"))

        for win in self.list_windows():
            hay_title = win.title.lower()
            hay_cls = win.class_name.lower()
            if any(s in hay_cls or (len(s) >= 3 and s in hay_title) for s in syns):
                return win
        return None

    def window_action(self, action: str, target: str = "") -> ActionResult:
        act = (action or "focus").strip().lower()

        if act == "list":
            wins = self.list_windows()
            if not wins:
                return ActionResult(True, "No active desktop windows detected.", data=[])
            lines = "\n".join(f"- {w.title}" for w in wins)
            return ActionResult(True, f"Open windows:\n{lines}", data=wins)

        if act == "alt_tab":
            res = self.send_keys("alt", "tab")
            return ActionResult(res.ok, "Switched to previous window." if res.ok else res.message)

        if act == "show_desktop":
            qdbus = shutil.which("qdbus6") or shutil.which("qdbus")
            if qdbus:
                ok, _ = self._run([qdbus, "org.kde.kglobalaccel", "/component/kwin", "invokeShortcut", "Show Desktop"])
                if ok:
                    return ActionResult(True, "Toggled desktop view.")
            res = self.send_keys("meta", "d")
            return ActionResult(res.ok, "Toggled desktop view." if res.ok else res.message)

        win: Optional[ActiveWindowInfo] = None
        if target:
            win = self._find_window(target)
            if win is None:
                return ActionResult(False, f"No open window matching '{target}' found.")
        else:
            win = self.get_active_window()
            if not win.window_id and not win.title:
                return ActionResult(False, "Could not detect active window.")

        wid = win.window_id
        title = win.title or target or "window"

        # Native kdotool path
        if shutil.which("kdotool") and wid:
            if act == "focus":
                ok, err = self._run(["kdotool", "windowactivate", wid], timeout=0.5)
                return ActionResult(ok, f"Focused '{title}'." if ok else f"Focus failed: {err}")
            if act == "minimize":
                ok, err = self._run(["kdotool", "windowminimize", wid], timeout=0.5)
                return ActionResult(ok, f"Minimized '{title}'." if ok else f"Minimize failed: {err}")
            if act == "close":
                ok, err = self._run(["kdotool", "windowclose", wid], timeout=0.5)
                return ActionResult(ok, f"Closed '{title}'." if ok else f"Close failed: {err}")
            self._run(["kdotool", "windowactivate", wid], timeout=0.5)

        # X11 wmctrl / xdotool path
        elif shutil.which("wmctrl") and wid:
            if act == "focus":
                ok, err = self._run(["wmctrl", "-i", "-a", wid], timeout=0.5)
                return ActionResult(ok, f"Focused '{title}'." if ok else f"Focus failed: {err}")
            if act == "close":
                ok, err = self._run(["wmctrl", "-i", "-c", wid], timeout=0.5)
                return ActionResult(ok, f"Closed '{title}'." if ok else f"Close failed: {err}")
            self._run(["wmctrl", "-i", "-a", wid], timeout=0.5)
        elif shutil.which("xdotool") and wid:
            if act == "focus":
                ok, err = self._run(["xdotool", "windowactivate", wid], timeout=0.5)
                return ActionResult(ok, f"Focused '{title}'." if ok else f"Focus failed: {err}")
            if act == "minimize":
                ok, err = self._run(["xdotool", "windowminimize", wid], timeout=0.5)
                return ActionResult(ok, f"Minimized '{title}'." if ok else f"Minimize failed: {err}")

        # Shortcut-driven state actions (maximize, fullscreen, snap_left, snap_right)
        key_map = {
            "maximize": ("meta", "pageup"),
            "fullscreen": ("f11",),
            "snap_left": ("meta", "left"),
            "snap_right": ("meta", "right"),
        }
        if act in key_map:
            res = self.send_keys(*key_map[act])
            return ActionResult(res.ok, f"Executed '{act}' on '{title}'." if res.ok else res.message)

        return ActionResult(False, f"Unsupported or unavailable window action '{act}'.")

    def get_clipboard_text(self) -> str:
        if self._is_wayland() and shutil.which("wl-paste"):
            ok, out = self._run(["wl-paste", "--no-newline"], timeout=0.6)
            if ok:
                return out
        if shutil.which("xclip"):
            ok, out = self._run(["xclip", "-o", "-selection", "clipboard"], timeout=0.6)
            if ok:
                return out
        if shutil.which("xsel"):
            ok, out = self._run(["xsel", "--clipboard", "--output"], timeout=0.6)
            if ok:
                return out
        try:
            import pyperclip
            return pyperclip.paste() or ""
        except Exception:
            return ""

    def set_clipboard_text(self, text: str) -> bool:
        if self._is_wayland() and shutil.which("wl-copy"):
            ok, _ = self._run(["wl-copy", "--type", "text/plain;charset=utf-8"], timeout=1.0, input_text=text)
            if ok:
                return True
        if shutil.which("xclip"):
            ok, _ = self._run(["xclip", "-selection", "clipboard"], timeout=1.0, input_text=text)
            if ok:
                return True
        if shutil.which("xsel"):
            ok, _ = self._run(["xsel", "--clipboard", "--input"], timeout=1.0, input_text=text)
            if ok:
                return True
        try:
            import pyperclip
            pyperclip.copy(text)
            return True
        except Exception:
            return False

    def get_selected_text(self, fallback_to_clipboard: bool = True) -> str:
        # 1. Wayland primary selection
        if self._is_wayland() and shutil.which("wl-paste"):
            ok, out = self._run(["wl-paste", "--primary", "--no-newline"], timeout=0.5)
            if ok and out.strip():
                return out
        # 2. X11 primary selection
        if shutil.which("xclip"):
            ok, out = self._run(["xclip", "-o", "-selection", "primary"], timeout=0.5)
            if ok and out.strip():
                return out
        if shutil.which("xsel"):
            ok, out = self._run(["xsel", "--primary", "--output"], timeout=0.5)
            if ok and out.strip():
                return out
        return self.get_clipboard_text() if fallback_to_clipboard else ""

    # ── System Controls ───────────────────────────────────────────────────────

    def get_dnd(self) -> Optional[bool]:
        if self._dnd_inhibit_cookie is not None:
            return True
        try:
            from PyQt6 import QtDBus
            bus = QtDBus.QDBusConnection.sessionBus()
            if bus.isConnected():
                iface = QtDBus.QDBusInterface(
                    "org.freedesktop.Notifications",
                    "/org/freedesktop/Notifications",
                    "org.freedesktop.DBus.Properties",
                    bus,
                )
                reply = iface.call("Get", "org.freedesktop.Notifications", "Inhibited")
                args = reply.arguments()
                if args:
                    val = args[0]
                    if hasattr(val, "variant"):
                        val = val.variant()
                    return bool(val)
        except Exception:
            pass
        if shutil.which("gsettings"):
            ok, out = self._run(["gsettings", "get", "org.gnome.desktop.notifications", "show-banners"], timeout=0.5)
            if ok and out in ("true", "false"):
                return out == "false"
        if shutil.which("dunstctl"):
            ok, out = self._run(["dunstctl", "is-paused"], timeout=0.4)
            if ok and out in ("true", "false"):
                return out == "true"
        return self._dnd_local_state

    def set_dnd(self, enabled: bool) -> ActionResult:
        enabled = bool(enabled)
        # 1. Persistent in-process D-Bus Inhibition (Freedesktop / KDE Plasma)
        try:
            from PyQt6 import QtDBus
            bus = QtDBus.QDBusConnection.sessionBus()
            if bus.isConnected():
                iface = QtDBus.QDBusInterface(
                    "org.freedesktop.Notifications",
                    "/org/freedesktop/Notifications",
                    "org.freedesktop.Notifications",
                    bus,
                )
                if iface.isValid():
                    self._dnd_dbus_iface = iface
                    if enabled:
                        if self._dnd_inhibit_cookie is None:
                            reply = iface.call("Inhibit", "bt-7274", "BT-7274 Protocol 2 Focus Mode", {})
                            args = reply.arguments()
                            if args and isinstance(args[0], int):
                                self._dnd_inhibit_cookie = args[0]
                                self._dnd_local_state = True
                                return ActionResult(True, "Do-Not-Disturb enabled (Freedesktop D-Bus).")
                    else:
                        if self._dnd_inhibit_cookie is not None:
                            iface.call("UnInhibit", int(self._dnd_inhibit_cookie))
                            self._dnd_inhibit_cookie = None
                            self._dnd_local_state = False
                            return ActionResult(True, "Do-Not-Disturb disabled (Freedesktop D-Bus).")
        except Exception:
            pass

        # 2. KDE Plasma toggle shortcut when state differs
        qdbus = shutil.which("qdbus6") or shutil.which("qdbus")
        if qdbus and self._is_kde():
            cur = self.get_dnd()
            if cur is None or cur != enabled:
                ok, out = self._run([qdbus, "org.kde.kglobalaccel", "/component/plasmashell", "invokeShortcut", "toggle do not disturb"])
                if ok:
                    self._dnd_local_state = enabled
                    return ActionResult(True, f"Do-Not-Disturb {'enabled' if enabled else 'disabled'} (KDE Plasma).")

        # 3. GNOME
        if shutil.which("gsettings"):
            ok, _ = self._run(
                ["gsettings", "set", "org.gnome.desktop.notifications", "show-banners", "false" if enabled else "true"]
            )
            if ok:
                self._dnd_local_state = enabled
                return ActionResult(True, f"Do-Not-Disturb {'enabled' if enabled else 'disabled'} (GNOME).")

        # 4. Dunst / Mako / XFCE
        if shutil.which("dunstctl"):
            ok, _ = self._run(["dunstctl", "set-paused", "true" if enabled else "false"])
            if ok:
                self._dnd_local_state = enabled
                return ActionResult(True, f"Do-Not-Disturb {'enabled' if enabled else 'disabled'} (Dunst).")
        if shutil.which("makoctl"):
            flag = "-a" if enabled else "-r"
            ok, _ = self._run(["makoctl", "mode", flag, "do-not-disturb"])
            if ok:
                self._dnd_local_state = enabled
                return ActionResult(True, f"Do-Not-Disturb {'enabled' if enabled else 'disabled'} (Mako).")

        self._dnd_local_state = enabled
        return ActionResult(True, f"In-app alert mute {'enabled' if enabled else 'disabled'} (DE DND unavailable).")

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
        if not shutil.which("playerctl"):
            return ActionResult(False, "playerctl not installed on Linux.")

        if cmd == "list-players":
            ok, out = self._run(["playerctl", "-l"])
            return ActionResult(ok, f"Active players:\n{out}" if (ok and out) else "No MPRIS players running.")

        base = ["playerctl"]
        if all_players:
            base.append("-a")
        if player and player.lower() != "browser":
            base += ["-p", player]
        if ignore_player:
            base += ["-i", ignore_player]

        if cmd == "status":
            ok, out = self._run(base + ["status"])
            return ActionResult(ok, f"Playback status: {out}" if ok else f"Media status failed: {out}")
        if cmd == "metadata":
            if value:
                key = "xesam:url" if value == "url" else value
                ok, out = self._run(base + ["metadata", key])
                return ActionResult(ok, f"{value}: {out}" if ok else f"Metadata lookup failed: {out}")
            fmt = "{{playerName}} [{{status}}]: {{artist}} - {{title}}"
            ok, out = self._run(base + ["metadata", "--format", fmt])
            return ActionResult(ok, out if ok else f"No track metadata: {out}")
        if cmd in ("pause", "play", "play-pause", "next", "previous", "stop"):
            ok, out = self._run(base + [cmd])
            return ActionResult(ok, f"Executed {cmd}." if ok else f"Media control failed: {out}")
        if cmd == "forward":
            ok, out = self._run(base + ["position", f"{seconds}+"])
            return ActionResult(ok, f"Fast-forwarded {seconds}s." if ok else f"Seek failed: {out}")
        if cmd == "backward":
            ok, out = self._run(base + ["position", f"{seconds}-"])
            return ActionResult(ok, f"Rewound {seconds}s." if ok else f"Seek failed: {out}")
        if cmd == "seek":
            ok, out = self._run(base + ["position", str(max(0, seconds))])
            return ActionResult(ok, f"Jumped to {seconds}s." if ok else f"Seek failed: {out}")
        if cmd == "open":
            ok, out = self._run(base + ["open", value])
            return ActionResult(ok, f"Opened '{value}'." if ok else f"Open failed: {out}")
        if cmd == "shuffle":
            mode = value.capitalize() if value.lower() in ("on", "off", "toggle") else "Toggle"
            ok, out = self._run(base + ["shuffle", mode])
            return ActionResult(ok, f"Shuffle set to {mode}." if ok else f"Shuffle failed: {out}")
        if cmd == "loop":
            mode = value.capitalize() if value.lower() in ("none", "track", "playlist") else "Track"
            ok, out = self._run(base + ["loop", mode])
            return ActionResult(ok, f"Loop mode set to {mode}." if ok else f"Loop failed: {out}")
        if cmd == "player-volume":
            if not value:
                ok, out = self._run(base + ["volume"])
                return ActionResult(ok, f"Player volume: {float(out) * 100:.0f}%" if ok else f"Volume failed: {out}")
            lvl = max(0.0, min(1.0, float(value.replace("%", "")) / 100.0))
            ok, out = self._run(base + ["volume", f"{lvl:.2f}"])
            return ActionResult(ok, f"Player volume set to {int(lvl * 100)}%." if ok else f"Volume failed: {out}")
        return ActionResult(False, f"Unsupported media command: {cmd}")

    def volume_control(self, action: str, value: str = "") -> ActionResult:
        act = (action or "get").strip().lower()
        val = (value or "").strip().replace("%", "")

        if shutil.which("wpctl"):
            sink = "@DEFAULT_AUDIO_SINK@"
            if act == "get":
                ok, out = self._run(["wpctl", "get-volume", sink])
                if ok:
                    m = re.search(r"([0-9.]+)", out)
                    pct = int(round(float(m.group(1)) * 100)) if m else 0
                    return ActionResult(True, f"System volume: {pct}%", data=pct)
                return ActionResult(False, out)
            if act in ("mute", "unmute", "toggle"):
                flag = {"mute": "1", "unmute": "0", "toggle": "toggle"}[act]
                ok, out = self._run(["wpctl", "set-mute", sink, flag])
                return ActionResult(ok, f"Audio {act}." if ok else out)
            if act == "up":
                step = int(val) if val.isdigit() else 5
                ok, out = self._run(["wpctl", "set-volume", "-l", "1.0", sink, f"{step}%+"])
                return ActionResult(ok, f"Volume increased by {step}%." if ok else out)
            if act == "down":
                step = int(val) if val.isdigit() else 5
                ok, out = self._run(["wpctl", "set-volume", sink, f"{step}%-"])
                return ActionResult(ok, f"Volume decreased by {step}%." if ok else out)
            if act == "set" and val.lstrip("+-").isdigit():
                pct = max(0, min(100, int(val)))
                ok, out = self._run(["wpctl", "set-volume", "-l", "1.0", sink, f"{pct}%"])
                return ActionResult(ok, f"System volume set to {pct}%." if ok else out)

        if shutil.which("pactl"):
            sink = "@DEFAULT_SINK@"
            if act == "get":
                ok, out = self._run(["pactl", "get-sink-volume", sink])
                m = re.search(r"(\d+)%", out)
                pct = int(m.group(1)) if m else None
                return ActionResult(pct is not None, f"System volume: {pct}%", data=pct)
            if act in ("mute", "unmute", "toggle"):
                flag = {"mute": "1", "unmute": "0", "toggle": "toggle"}[act]
                ok, out = self._run(["pactl", "set-sink-mute", sink, flag])
                return ActionResult(ok, f"Audio {act}." if ok else out)
            if act == "up":
                step = int(val) if val.isdigit() else 5
                ok, out = self._run(["pactl", "set-sink-volume", sink, f"+{step}%"])
                return ActionResult(ok, f"Volume increased by {step}%." if ok else out)
            if act == "down":
                step = int(val) if val.isdigit() else 5
                ok, out = self._run(["pactl", "set-sink-volume", sink, f"-{step}%"])
                return ActionResult(ok, f"Volume decreased by {step}%." if ok else out)
            if act == "set" and val.isdigit():
                pct = max(0, min(100, int(val)))
                ok, out = self._run(["pactl", "set-sink-volume", sink, f"{pct}%"])
                return ActionResult(ok, f"System volume set to {pct}%." if ok else out)

        return ActionResult(False, "Neither wpctl nor pactl is available for volume control.")

    def mic_mute(self, state: str = "toggle") -> ActionResult:
        s = (state or "toggle").strip().lower()
        flag = {"mute": "1", "unmute": "0", "toggle": "toggle"}.get(s, "toggle")
        if shutil.which("wpctl"):
            ok, out = self._run(["wpctl", "set-mute", "@DEFAULT_AUDIO_SOURCE@", flag])
            return ActionResult(ok, f"Microphone set to {s}." if ok else out)
        if shutil.which("pactl"):
            ok, out = self._run(["pactl", "set-source-mute", "@DEFAULT_SOURCE@", flag])
            return ActionResult(ok, f"Microphone set to {s}." if ok else out)
        return ActionResult(False, "Neither wpctl nor pactl is available for microphone control.")

    def brightness_control(self, action: str, value: Optional[int] = None) -> ActionResult:
        act = (action or "get").strip().lower()
        if not shutil.which("brightnessctl"):
            return ActionResult(False, "brightnessctl not installed.")
        if act == "get":
            ok1, cur_s = self._run(["brightnessctl", "get"])
            ok2, max_s = self._run(["brightnessctl", "max"])
            if ok1 and ok2 and cur_s.isdigit() and max_s.isdigit() and int(max_s) > 0:
                pct = max(0, min(100, round(int(cur_s) * 100 / int(max_s))))
                return ActionResult(True, f"Brightness: {pct}%", data=pct)
            return ActionResult(False, "Could not read brightness.")
        if act == "up":
            step = value or 10
            ok, out = self._run(["brightnessctl", "set", f"+{step}%"])
            return ActionResult(ok, f"Brightness +{step}%." if ok else out)
        if act == "down":
            step = value or 10
            ok, out = self._run(["brightnessctl", "set", f"{step}%-"])
            return ActionResult(ok, f"Brightness -{step}%." if ok else out)
        if act == "set" and value is not None:
            pct = max(1, min(100, int(value)))
            ok, out = self._run(["brightnessctl", "set", f"{pct}%"])
            return ActionResult(ok, f"Display brightness set to {pct}%." if ok else out)
        return ActionResult(False, f"Unsupported brightness action: {act}")

    def power_profile(self, mode: str) -> ActionResult:
        p = mode.lower() if mode.lower() in {"performance", "balanced", "power-saver"} else "balanced"
        if not shutil.which("powerprofilesctl"):
            return ActionResult(False, "powerprofilesctl not installed.")
        ok, out = self._run(["powerprofilesctl", "set", p])
        return ActionResult(ok, f"Power profile set to {p}." if ok else out)

    def wifi_toggle(self, enabled: bool) -> ActionResult:
        if not shutil.which("nmcli"):
            return ActionResult(False, "nmcli not installed.")
        s = "on" if enabled else "off"
        ok, out = self._run(["nmcli", "radio", "wifi", s])
        return ActionResult(ok, f"Wi-Fi turned {s}." if ok else out)

    def bluetooth_toggle(self, enabled: bool) -> ActionResult:
        if not shutil.which("bluetoothctl"):
            return ActionResult(False, "bluetoothctl not installed.")
        s = "on" if enabled else "off"
        ok, out = self._run(["bluetoothctl", "power", s])
        return ActionResult(ok, f"Bluetooth turned {s}." if ok else out)

    def lock_screen(self) -> ActionResult:
        if shutil.which("loginctl"):
            ok, out = self._run(["loginctl", "lock-session"])
            return ActionResult(ok, "Workstation locked." if ok else out)
        return ActionResult(False, "loginctl not available.")

    def sleep_system(self) -> ActionResult:
        if shutil.which("systemctl"):
            ok, out = self._run(["systemctl", "suspend"])
            return ActionResult(ok, "Entering suspend." if ok else out)
        return ActionResult(False, "systemctl not available.")

    def send_notification(self, title: str, message: str, urgency: str = "normal") -> bool:
        if shutil.which("notify-send"):
            u = urgency if urgency in ("low", "normal", "critical") else "normal"
            ok, _ = self._run(["notify-send", "-u", u, title, message], timeout=2.0)
            return ok
        return False

    # ── Screen Capture ────────────────────────────────────────────────────────

    def capture_screen(
        self,
        mode: str = "fullscreen",
        out_path: Optional[Path] = None,
    ) -> tuple[bytes, str]:
        m = (mode or "fullscreen").strip().lower()
        tmp_path: Optional[str] = None
        try:
            if out_path is not None:
                out_path.parent.mkdir(parents=True, exist_ok=True)
                target = str(out_path)
            else:
                with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
                    tmp_path = tf.name
                target = tmp_path

            # 1. KDE Spectacle (Wayland & X11)
            if shutil.which("spectacle"):
                flag = {"active": "-a", "region": "-r"}.get(m, "-f")
                ok, _ = self._run(["spectacle", "-b", "-n", flag, "-o", target], timeout=15.0 if m == "region" else 4.0)
                if (not ok or not os.path.exists(target) or os.path.getsize(target) < 500) and m == "active":
                    ok, _ = self._run(["spectacle", "-b", "-n", "-f", "-o", target], timeout=4.0)
                if ok and os.path.exists(target) and os.path.getsize(target) >= 500:
                    data = Path(target).read_bytes()
                    return compress_image_bytes(data, "PNG")

            # 2. Wayland grim (+ slurp for region)
            if shutil.which("grim"):
                cmd = ["grim"]
                if m == "region" and shutil.which("slurp"):
                    ok_s, geom = self._run(["slurp"], timeout=20.0)
                    if ok_s and geom.strip():
                        cmd += ["-g", geom.strip()]
                cmd.append(target)
                ok, _ = self._run(cmd, timeout=4.0)
                if ok and os.path.exists(target) and os.path.getsize(target) >= 500:
                    data = Path(target).read_bytes()
                    return compress_image_bytes(data, "PNG")

            # 3. MSS fallback (X11 / XWayland)
            return self._capture_mss()
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    # ── Telemetry ─────────────────────────────────────────────────────────────

    def _read_cpu_temp(self) -> Optional[float]:
        try:
            temps = psutil.sensors_temperatures()
            for key in ("coretemp", "k10temp", "cpu_thermal", "acpitz", "cpu-thermal", "zenpower", "it8688"):
                if key in temps and temps[key]:
                    return float(temps[key][0].current)
            for entries in temps.values():
                if entries:
                    return float(entries[0].current)
        except Exception:
            pass
        return None

    def _read_nvidia_gpu(self) -> tuple[Optional[float], Optional[float], Optional[float], Optional[float]]:
        try:
            import warnings
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", FutureWarning)
                import pynvml  # type: ignore
            pynvml.nvmlInit()
            h = pynvml.nvmlDeviceGetHandleByIndex(0)
            util = float(pynvml.nvmlDeviceGetUtilizationRates(h).gpu)
            temp = float(pynvml.nvmlDeviceGetTemperature(h, pynvml.NVML_TEMPERATURE_GPU))
            mem = pynvml.nvmlDeviceGetMemoryInfo(h)
            return util, temp, mem.used / (1024 * 1024), mem.total / (1024 * 1024)
        except Exception:
            pass

        if not self._nvml_failed:
            try:
                import ctypes
                class _Util(ctypes.Structure):
                    _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]
                if self._nvml_lib is None:
                    for lib_name in ("libnvidia-ml.so.1", "libnvidia-ml.so"):
                        try:
                            lib = ctypes.CDLL(lib_name)
                            lib.nvmlInit_v2()
                            self._nvml_lib = lib
                            break
                        except Exception:
                            continue
                if self._nvml_lib is None:
                    self._nvml_failed = True
                else:
                    dev = ctypes.c_void_p()
                    self._nvml_lib.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(dev))
                    u = _Util()
                    self._nvml_lib.nvmlDeviceGetUtilizationRates(dev, ctypes.byref(u))
                    return float(u.gpu), None, None, None
            except Exception:
                self._nvml_failed = True

        if shutil.which("nvidia-smi"):
            ok, out = self._run(
                ["nvidia-smi", "--query-gpu=utilization.gpu,temperature.gpu,memory.used,memory.total", "--format=csv,noheader,nounits"],
                timeout=0.8,
            )
            if ok and out:
                try:
                    parts = [float(x.strip()) for x in out.splitlines()[0].split(",")]
                    if len(parts) >= 4:
                        return parts[0], parts[1], parts[2], parts[3]
                except Exception:
                    pass
        return None, None, None, None

    def get_system_stats(self, include_processes: bool = False) -> SystemStats:
        stats = self.collect_base_stats(include_processes=include_processes)
        stats.cpu_temp_c = self._read_cpu_temp()
        gpu_u, gpu_t, gpu_mu, gpu_mt = self._read_nvidia_gpu()
        stats.gpu_percent = gpu_u
        stats.gpu_temp_c = gpu_t
        stats.gpu_mem_used_mb = gpu_mu
        stats.gpu_mem_total_mb = gpu_mt
        return stats

    # ── Desktop / Autostart ───────────────────────────────────────────────────

    def get_desktop_dir(self) -> Path:
        home = Path.home()
        if shutil.which("xdg-user-dir"):
            ok, out = self._run(["xdg-user-dir", "DESKTOP"], timeout=2.0)
            if ok and out:
                p = Path(out.strip())
                if p != home and p.is_dir():
                    return p
        try:
            cfg = home / ".config" / "user-dirs.dirs"
            if cfg.exists():
                for line in cfg.read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    if line.startswith("XDG_DESKTOP_DIR"):
                        val = line.split("=", 1)[1].strip().strip('"')
                        p = Path(val.replace("$HOME", str(home)))
                        if p != home and p.is_dir():
                            return p
        except Exception:
            pass
        return home / "Desktop"

    def create_desktop_shortcut(self, script_path: Path, icon_path: Optional[Path] = None) -> ActionResult:
        try:
            desktop = self.get_desktop_dir()
            desktop.mkdir(parents=True, exist_ok=True)
            is_frozen = getattr(sys, "frozen", False)
            python = Path(sys.executable)
            exec_line = f'"{python}"' if is_frozen else f'"{python}" "{script_path}"'
            work_dir = python.parent if is_frozen else script_path.parent
            icon_line = f"Icon={icon_path}\n" if (icon_path and icon_path.exists()) else ""
            desk = desktop / "BT-7274.desktop"
            desk.write_text(
                "[Desktop Entry]\n"
                "Version=1.0\n"
                "Name=BT-7274\n"
                "GenericName=Vanguard-Class AI Assistant\n"
                f"Exec={exec_line}\n"
                f"Path={work_dir}\n"
                "Type=Application\n"
                "Terminal=false\n"
                "StartupNotify=true\n"
                "StartupWMClass=bt-7274\n"
                "Categories=Utility;\n"
                + icon_line,
                encoding="utf-8",
            )
            desk.chmod(desk.stat().st_mode | 0o755)
            return ActionResult(True, f"Desktop shortcut created at {desk}.")
        except Exception as exc:
            return ActionResult(False, f"Desktop shortcut failed: {exc}")

    def is_autostart_enabled(self) -> bool:
        return (Path.home() / ".config" / "autostart" / "bt-7274.desktop").exists()

    def set_autostart(self, enabled: bool, script_path: Path, assistant_name: str = "BT-7274") -> ActionResult:
        try:
            desk_dir = Path.home() / ".config" / "autostart"
            desk_dir.mkdir(parents=True, exist_ok=True)
            desk = desk_dir / "bt-7274.desktop"
            if not enabled:
                desk.unlink(missing_ok=True)
                return ActionResult(True, "Auto-start disabled.")
            is_frozen = getattr(sys, "frozen", False)
            exec_line = f'"{sys.executable}"' if is_frozen else f'"{sys.executable}" "{script_path}"'
            desk.write_text(
                "[Desktop Entry]\n"
                f"Name={assistant_name}\n"
                f"Exec={exec_line}\n"
                "Type=Application\nTerminal=false\n"
                "X-GNOME-Autostart-enabled=true\n",
                encoding="utf-8",
            )
            return ActionResult(True, "Auto-start enabled.")
        except Exception as exc:
            return ActionResult(False, f"Auto-start failed: {exc}")

    # ── Input Automation ──────────────────────────────────────────────────────

    def send_keys(self, *keys: str) -> ActionResult:
        flat: list[str] = []
        for k in keys:
            if isinstance(k, str) and "+" in k and k.strip() != "+":
                flat.extend(p.strip().lower() for p in k.split("+") if p.strip())
            else:
                flat.append(str(k).strip().lower())
        if not flat:
            return ActionResult(False, "No keys provided.")

        if shutil.which("ydotool"):
            codes: list[int] = []
            for k in flat:
                if k in _EVDEV_KEYS:
                    codes.append(_EVDEV_KEYS[k])
                elif k.isdigit():
                    codes.append(int(k))
            if len(codes) == len(flat):
                seq = [f"{c}:1" for c in codes] + [f"{c}:0" for c in reversed(codes)]
                ok, out = self._run(["ydotool", "key", *seq], timeout=2.5, env=self._ydotool_env())
                if ok:
                    return ActionResult(True, f"Sent keys: {'+'.join(flat)}")

        if shutil.which("xdotool"):
            xkeys = [_XDOTOOL_KEYS.get(k, k) for k in flat]
            ok, out = self._run(["xdotool", "key", "+".join(xkeys)], timeout=2.5)
            if ok:
                return ActionResult(True, f"Sent keys via xdotool: {'+'.join(flat)}")

        try:
            import pyautogui
            if len(flat) == 1:
                pyautogui.press(flat[0])
            else:
                pyautogui.hotkey(*flat)
            return ActionResult(True, f"Sent keys via pyautogui: {'+'.join(flat)}")
        except Exception as exc:
            return ActionResult(False, f"Failed to send keys {'+'.join(flat)}: {exc}")

    def type_text(self, text: str) -> ActionResult:
        if not text:
            return ActionResult(True, "Empty text.")
        if shutil.which("ydotool"):
            clean = "".join(ch for ch in text if ch.isascii() and ch.isprintable())
            if clean:
                ok, _ = self._run(["ydotool", "type", "-d", "1", "-H", "1", "--", clean], timeout=5.0, env=self._ydotool_env())
                if ok:
                    return ActionResult(True, f"Typed {len(clean)} chars.")
        if shutil.which("xdotool"):
            ok, _ = self._run(["xdotool", "type", "--delay", "1", "--", text], timeout=5.0)
            if ok:
                return ActionResult(True, f"Typed {len(text)} chars.")
        try:
            import pyautogui
            pyautogui.write(text, interval=0.002)
            return ActionResult(True, f"Typed {len(text)} chars.")
        except Exception as exc:
            return ActionResult(False, f"type_text failed: {exc}")

    # ── Native Terminal & Per-Character Live Typing (Wayland/X11) ─────────────

    def _ydotool_socket_path(self) -> Optional[str]:
        env = self._ydotool_env()
        cand = env.get("YDOTOOL_SOCKET")
        if cand and os.path.exists(cand):
            return cand
        return None

    def _ydotool_daemon_alive(self) -> tuple[bool, str]:
        if not shutil.which("ydotool"):
            return False, "ydotool binary not found in PATH"
        sock_path = self._ydotool_socket_path()
        if not sock_path:
            uid = os.getuid() if hasattr(os, "getuid") else 1000
            return False, (
                f"ydotoold socket not found (checked YDOTOOL_SOCKET /run/user/{uid}/.ydotool_socket)"
            )
        import socket as _sock
        for st in (getattr(_sock, "SOCK_DGRAM", 2), getattr(_sock, "SOCK_STREAM", 1)):
            s = None
            try:
                s = _sock.socket(_sock.AF_UNIX, st)
                s.settimeout(0.25)
                s.connect(sock_path)
                return True, f"ydotoold active ({sock_path})"
            except OSError as exc:
                last_err = exc
            finally:
                if s is not None:
                    try:
                        s.close()
                    except Exception:
                        pass
        return False, f"ydotool socket unreachable ({sock_path}: {last_err})"

    def detect_terminals(self) -> list[dict[str, str]]:
        cands = list(_TERMINAL_FALLBACKS)
        # Prioritize konsole on Plasma KDE; prioritize kitty/alacritty if not KDE and present
        if not self._is_kde() and shutil.which("konsole") is None:
            cands = [c for c in cands if c != "konsole"]
        found: list[dict[str, str]] = []
        seen: set[str] = set()
        for tid in cands:
            if tid in seen:
                continue
            path = shutil.which(tid)
            if path:
                seen.add(tid)
                found.append({"id": tid, "name": tid, "bin": path})
        return found

    def get_typing_diagnostics(self) -> dict[str, object]:
        is_wl = self._is_wayland()
        is_kde = self._is_kde()
        y_ok, y_msg = self._ydotool_daemon_alive()
        has_wtype = bool(shutil.which("wtype"))
        has_xdotool = bool(shutil.which("xdotool")) and bool(os.environ.get("DISPLAY"))

        if is_wl:
            if y_ok:
                return {
                    "ready": True,
                    "backend": "ydotool",
                    "message": f"Wayland live typing ready ({y_msg}).",
                    "setup_hint": "",
                }
            # On wlroots compositors (Hyprland/Sway) wtype works; KDE KWin rejects wtype virtual keyboard
            if has_wtype and not is_kde:
                return {
                    "ready": True,
                    "backend": "wtype",
                    "message": "Wayland live typing ready via wtype.",
                    "setup_hint": "",
                }
            if has_xdotool and not is_kde:
                return {
                    "ready": True,
                    "backend": "xdotool",
                    "message": "XWayland xdotool fallback available (native Wayland apps may ignore).",
                    "setup_hint": "For full Wayland typing support: enable ydotoold (sudo systemctl enable --now ydotool).",
                }
            return {
                "ready": False,
                "backend": "hud_fallback",
                "message": f"Wayland input injection unavailable ({y_msg}). Using safe interactive HUD mode.",
                "setup_hint": (
                    "One-time Wayland live-typing setup:\n"
                    "1. Install ydotool (e.g. sudo pacman -S ydotool)\n"
                    "2. Enable daemon: systemctl --user enable --now ydotool (or sudo systemctl enable --now ydotool)\n"
                    "3. Ensure /dev/uinput access (add user to 'input' group + udev rule if needed)."
                ),
            }

        # X11 session
        if has_xdotool:
            return {
                "ready": True,
                "backend": "xdotool",
                "message": "X11 live typing ready via xdotool.",
                "setup_hint": "",
            }
        if y_ok:
            return {
                "ready": True,
                "backend": "ydotool",
                "message": f"Live typing ready ({y_msg}).",
                "setup_hint": "",
            }
        return {
            "ready": False,
            "backend": "hud_fallback",
            "message": "Install xdotool (X11) or start ydotoold for live character typing. Using safe HUD mode.",
            "setup_hint": "Install xdotool (e.g. sudo pacman -S xdotool / sudo apt install xdotool) or enable ydotool.",
        }

    def launch_terminal(
        self,
        working_dir: Optional[str] = None,
        preferred: str = "",
        shell: str = "",
        title: str = "BT-7274 // Ops Terminal",
    ) -> ActionResult:
        cwd = str(Path(working_dir).expanduser()) if working_dir else os.getcwd()
        if not os.path.isdir(cwd):
            cwd = str(Path.home())

        terms = self.detect_terminals()
        if preferred:
            pref = preferred.strip().lower()
            pref_bin = shutil.which(pref)
            if pref_bin:
                terms = [{"id": pref, "name": pref, "bin": pref_bin}] + [t for t in terms if t["id"] != pref]

        if not terms:
            return ActionResult(False, "No terminal emulator found on Linux (checked konsole, kitty, alacritty, gnome-terminal, xterm).")

        chosen = terms[0]
        tid = chosen["id"]
        tbin = chosen["bin"]

        if tid == "konsole":
            cmd = [tbin, "--workdir", cwd, "-p", f"tabtitle={title}"]
        elif tid == "kitty":
            cmd = [tbin, "--directory", cwd, "--title", title]
        elif tid == "alacritty":
            cmd = [tbin, "--working-directory", cwd, "--title", title]
        elif tid == "wezterm":
            cmd = [tbin, "start", "--cwd", cwd]
        elif tid in ("gnome-terminal", "xfce4-terminal", "tilix"):
            cmd = [tbin, f"--working-directory={cwd}", f"--title={title}"]
        elif tid == "xterm":
            cmd = [tbin, "-T", title]
        else:
            cmd = [tbin]

        try:
            proc = subprocess.Popen(
                cmd,
                cwd=cwd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return ActionResult(
                True,
                f"Launched {tid} (PID {proc.pid}).",
                data={"pid": proc.pid, "terminal": tid, "title": title, "cwd": cwd},
            )
        except Exception as exc:
            return ActionResult(False, f"Failed to launch {tid}: {exc}")

    def focus_terminal(self, target_title: str = "", preferred: str = "") -> ActionResult:
        wins = self.list_windows()
        term_names = list(_TERMINAL_FALLBACKS) + ["terminal", "console"]
        if preferred:
            term_names.insert(0, preferred.strip().lower())

        chosen: Optional[ActiveWindowInfo] = None
        if target_title:
            tq = target_title.strip().lower()
            for w in wins:
                if tq in (w.title or "").lower():
                    chosen = w
                    break

        if chosen is None:
            for w in wins:
                hay = f"{w.app_name} {w.class_name} {w.title}".lower()
                if any(tn in hay for tn in term_names):
                    chosen = w
                    break

        if chosen is None:
            return ActionResult(False, "No open terminal window found.")

        wid = chosen.window_id
        title = chosen.title or chosen.app_name or "terminal"
        if shutil.which("kdotool") and wid:
            ok, err = self._run(["kdotool", "windowactivate", wid], timeout=0.6)
            if ok:
                return ActionResult(True, f"Focused terminal '{title}'.", data=chosen)
        if shutil.which("hyprctl") and wid:
            ok, err = self._run(["hyprctl", "dispatch", "focuswindow", f"address:{wid}"], timeout=0.6)
            if ok:
                return ActionResult(True, f"Focused terminal '{title}'.", data=chosen)
        if shutil.which("wmctrl") and wid:
            ok, err = self._run(["wmctrl", "-i", "-a", wid], timeout=0.6)
            if ok:
                return ActionResult(True, f"Focused terminal '{title}'.", data=chosen)
        if shutil.which("xdotool") and wid:
            ok, err = self._run(["xdotool", "windowactivate", wid], timeout=0.6)
            if ok:
                return ActionResult(True, f"Focused terminal '{title}'.", data=chosen)

        return ActionResult(False, f"Found terminal '{title}' but window activation tool unavailable.")

    def type_char(self, ch: str) -> ActionResult:
        if not ch:
            return ActionResult(True, "Empty char.")

        y_ok, _ = self._ydotool_daemon_alive()
        env = self._ydotool_env() if y_ok else None

        if ch in ("\n", "\r"):
            if y_ok:
                ok, out = self._run(["ydotool", "key", "28:1", "28:0"], timeout=1.5, env=env)
                if ok:
                    return ActionResult(True, "Sent Enter.")
            if shutil.which("wtype") and self._is_wayland() and not self._is_kde():
                ok, out = self._run(["wtype", "-k", "Return"], timeout=1.5)
                if ok:
                    return ActionResult(True, "Sent Enter.")
            if shutil.which("xdotool") and os.environ.get("DISPLAY"):
                ok, out = self._run(["xdotool", "key", "--clearmodifiers", "Return"], timeout=1.5)
                if ok:
                    return ActionResult(True, "Sent Enter.")
            return ActionResult(False, "Unable to inject Enter key.")

        if ch == "\t":
            if y_ok:
                ok, out = self._run(["ydotool", "key", "15:1", "15:0"], timeout=1.5, env=env)
                if ok:
                    return ActionResult(True, "Sent Tab.")
            if shutil.which("wtype") and self._is_wayland() and not self._is_kde():
                ok, out = self._run(["wtype", "-k", "Tab"], timeout=1.5)
                if ok:
                    return ActionResult(True, "Sent Tab.")
            if shutil.which("xdotool") and os.environ.get("DISPLAY"):
                ok, out = self._run(["xdotool", "key", "--clearmodifiers", "Tab"], timeout=1.5)
                if ok:
                    return ActionResult(True, "Sent Tab.")
            return ActionResult(False, "Unable to inject Tab key.")

        if ch == " ":
            if y_ok:
                ok, out = self._run(["ydotool", "key", "57:1", "57:0"], timeout=1.5, env=env)
                if ok:
                    return ActionResult(True, "Typed space.")

        if y_ok and ch.isascii() and ch.isprintable():
            # -e 0 disables C-style backslash escaping so '\' stays literal
            ok, out = self._run(["ydotool", "type", "-e", "0", "-d", "0", "-H", "1", "--", ch], timeout=1.5, env=env)
            if ok:
                return ActionResult(True, "Typed char.")

        if shutil.which("wtype") and self._is_wayland() and not self._is_kde():
            ok, out = self._run(["wtype", "--", ch], timeout=1.5)
            if ok:
                return ActionResult(True, "Typed char via wtype.")

        if shutil.which("xdotool") and os.environ.get("DISPLAY"):
            ok, out = self._run(["xdotool", "type", "--clearmodifiers", "--delay", "0", "--", ch], timeout=1.5)
            if ok:
                return ActionResult(True, "Typed char via xdotool.")

        return ActionResult(False, "Live character injection blocked or unsupported on active compositor.")

    def release_modifiers(self) -> ActionResult:
        y_ok, _ = self._ydotool_daemon_alive()
        if y_ok:
            # Release LShift(42), RShift(54), LCtrl(29), RCtrl(97), LAlt(56), RAlt(100), LMeta(125), RMeta(126)
            self._run(
                ["ydotool", "key", "42:0", "54:0", "29:0", "97:0", "56:0", "100:0", "125:0", "126:0"],
                timeout=1.0,
                env=self._ydotool_env(),
            )
        if shutil.which("xdotool") and os.environ.get("DISPLAY"):
            self._run(
                ["xdotool", "keyup", "Shift_L", "Shift_R", "Control_L", "Control_R", "Alt_L", "Alt_R", "Super_L", "Super_R"],
                timeout=1.0,
            )
        return ActionResult(True, "Modifiers released.")

    def open_file_default(self, path: str | Path) -> ActionResult:
        p = Path(path).expanduser().resolve()
        if not p.exists():
            return ActionResult(False, f"File not found: {p}")
        for opener in ("kde-open", "xdg-open", "gio"):
            b = shutil.which(opener)
            if b:
                cmd = [b, "open", str(p)] if opener == "gio" else [b, str(p)]
                try:
                    subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
                    return ActionResult(True, f"Opened {p.name} with {opener}.")
                except Exception as exc:
                    return ActionResult(False, f"Failed opening {p.name}: {exc}")
        return ActionResult(False, "No Linux desktop file opener found (xdg-open / kde-open).")

    def reveal_in_folder(self, path: str | Path) -> ActionResult:
        p = Path(path).expanduser().resolve()
        target = p if p.exists() else p.parent
        uri = target.as_uri()
        # 1. Standard FreeDesktop FileManager1 DBus ShowItems (highlights exact file in Dolphin/Nautilus/Thunar)
        for bus in ("qdbus6", "qdbus"):
            b = shutil.which(bus)
            if b and target.is_file():
                ok, _ = self._run(
                    [b, "org.freedesktop.FileManager1", "/org/freedesktop/FileManager1", "org.freedesktop.FileManager1.ShowItems", uri, ""],
                    timeout=1.5,
                )
                if ok:
                    return ActionResult(True, f"Revealed {target.name} in file manager.")
        if shutil.which("gdbus") and target.is_file():
            ok, _ = self._run(
                [
                    "gdbus", "call", "--session",
                    "--dest", "org.freedesktop.FileManager1",
                    "--object-path", "/org/freedesktop/FileManager1",
                    "--method", "org.freedesktop.FileManager1.ShowItems",
                    f"['{uri}']", "",
                ],
                timeout=1.5,
            )
            if ok:
                return ActionResult(True, f"Revealed {target.name} in file manager.")

        # 2. Direct file manager `--select`
        for fm, flag in (("dolphin", "--select"), ("nautilus", "--select"), ("nemo", "--no-desktop")):
            fb = shutil.which(fm)
            if fb:
                try:
                    subprocess.Popen([fb, flag, str(target)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
                    return ActionResult(True, f"Revealed {target.name} in {fm}.")
                except Exception:
                    pass

        # 3. Fallback: open parent directory
        parent = target if target.is_dir() else target.parent
        return self.open_file_default(parent)
