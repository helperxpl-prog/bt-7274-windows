"""
core/platform/windows.py — Native Windows Platform Adapter.

Uses Win32 APIs (ctypes), Registry (winreg), Start Menu `.lnk`/`.url` discovery,
UWP `shell:AppsFolder`, pycaw audio, WMI thermals/brightness, NVML GPU,
and mss screen capture — zero Linux commands, zero visible console flashes.
"""
from __future__ import annotations

import ctypes
import logging
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, Optional

import psutil

from core.platform.base import (
    ActionResult,
    ActiveWindowInfo,
    PlatformAdapter,
    SystemStats,
    compress_image_bytes,
)

log = logging.getLogger("bt7274.platform.windows")

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

# Win32 SetWindowDisplayAffinity constants
WDA_NONE = 0x00000000
WDA_MONITOR = 0x00000001
WDA_EXCLUDEFROMCAPTURE = 0x00000011

_SENDINPUT_LOCK = threading.Lock()
_U32_LAST_ERR_CACHE = None
_U32_LOCK = threading.Lock()
_SW_HIDE = 0
_SW_SHOWNA = 8


def _get_user32_win32():
    """Return a cached user32 WinDLL configured with use_last_error=True and explicit prototypes."""
    global _U32_LAST_ERR_CACHE
    if sys.platform != "win32":
        return None
    with _U32_LOCK:
        if _U32_LAST_ERR_CACHE is not None:
            return _U32_LAST_ERR_CACHE
        from ctypes import wintypes
        u32 = ctypes.WinDLL("user32", use_last_error=True)  # type: ignore[attr-defined]
        u32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
        u32.SetWindowDisplayAffinity.restype = wintypes.BOOL
        try:
            u32.GetWindowDisplayAffinity.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
            u32.GetWindowDisplayAffinity.restype = wintypes.BOOL
        except AttributeError:
            pass
        _U32_LAST_ERR_CACHE = u32
        return u32


def exclude_window_from_capture(
    window_handle: int,
    exclude: bool = True,
    *,
    user32=None,
) -> tuple[bool, int]:
    """Apply Win32 SetWindowDisplayAffinity to exclude a top-level HWND from screen capture.

    Returns ``(ok, applied_affinity)``. Strictly no-op off Windows (``sys.platform != "win32"``).
    On Windows builds older than 10 2004 (19041) where ``WDA_EXCLUDEFROMCAPTURE`` (0x11) fails,
    falls back cleanly to ``WDA_MONITOR`` (0x01) and logs an actionable warning.
    """
    if sys.platform != "win32" or not window_handle:
        return False, WDA_NONE

    hwnd = int(window_handle)
    target_affinity = WDA_EXCLUDEFROMCAPTURE if exclude else WDA_NONE

    try:
        from ctypes import wintypes
        u32 = user32 if user32 is not None else _get_user32_win32()
        if u32 is None:
            return False, WDA_NONE

        if hasattr(u32, "SetWindowDisplayAffinity") and not hasattr(u32, "assert_called"):
            try:
                fn = u32.SetWindowDisplayAffinity
                if hasattr(fn, "argtypes") and not callable(getattr(fn, "return_value", None)) and type(fn).__name__ not in ("Mock", "MagicMock"):
                    fn.argtypes = [wintypes.HWND, wintypes.DWORD]
                    fn.restype = wintypes.BOOL
            except Exception:
                pass

        if hasattr(ctypes, "set_last_error"):
            ctypes.set_last_error(0)
        ok = bool(u32.SetWindowDisplayAffinity(hwnd, target_affinity))
        if ok:
            # Best-effort read-back verification on real Win32 handles (skip for mocks).
            get_fn = getattr(u32, "GetWindowDisplayAffinity", None)
            if get_fn is not None and type(u32).__name__ not in ("Mock", "MagicMock"):
                try:
                    actual = wintypes.DWORD(0)
                    if bool(get_fn(hwnd, ctypes.byref(actual))) and int(actual.value) != target_affinity:
                        log.warning(
                            "SetWindowDisplayAffinity readback mismatch for HWND=0x%X: expected=0x%X actual=0x%X",
                            hwnd, target_affinity, int(actual.value),
                        )
                        return False, int(actual.value)
                except Exception as rb_exc:
                    log.debug("GetWindowDisplayAffinity readback skipped: %s", rb_exc)
            return True, target_affinity

        err = ctypes.get_last_error() if hasattr(ctypes, "get_last_error") else 0
        log.warning(
            "SetWindowDisplayAffinity(HWND=0x%X, 0x%X) failed (WinError %d).",
            hwnd, target_affinity, err,
        )

        # Fallback: Windows builds older than 10 2004 (19041) reject WDA_EXCLUDEFROMCAPTURE.
        if exclude and target_affinity == WDA_EXCLUDEFROMCAPTURE:
            if hasattr(ctypes, "set_last_error"):
                ctypes.set_last_error(0)
            fb_ok = bool(u32.SetWindowDisplayAffinity(hwnd, WDA_MONITOR))
            if fb_ok:
                log.warning(
                    "Falling back to WDA_MONITOR (0x%X) for HWND=0x%X; upgrade to Windows 10 2004+ for transparent capture exclusion.",
                    WDA_MONITOR, hwnd,
                )
                return False, WDA_MONITOR
            fb_err = ctypes.get_last_error() if hasattr(ctypes, "get_last_error") else 0
            log.warning(
                "WDA_MONITOR fallback also failed for HWND=0x%X (WinError %d); self-capture hide fallback will be used.",
                hwnd, fb_err,
            )
        return False, WDA_NONE
    except Exception as exc:
        log.warning("SetWindowDisplayAffinity unavailable for HWND=0x%X: %s", hwnd, exc)
        return False, WDA_NONE

_WIN_VK: dict[str, int] = {
    "esc": 0x1B, "escape": 0x1B,
    "backspace": 0x08, "tab": 0x09,
    "enter": 0x0D, "return": 0x0D,
    "shift": 0xA0, "leftshift": 0xA0,
    "ctrl": 0xA2, "control": 0xA2, "leftctrl": 0xA2,
    "alt": 0xA4, "leftalt": 0xA4,
    "space": 0x20,
    "pageup": 0x21, "pgup": 0x21,
    "pagedown": 0x22, "pgdn": 0x22,
    "end": 0x23, "home": 0x24,
    "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "delete": 0x2E,
    "win": 0x5B, "meta": 0x5B, "super": 0x5B,
    "f1": 0x70, "f2": 0x71, "f3": 0x72, "f4": 0x73,
    "f5": 0x74, "f6": 0x75, "f7": 0x76, "f8": 0x77,
    "f9": 0x78, "f10": 0x79, "f11": 0x7A, "f12": 0x7B,
    "slash": 0xBF, "/": 0xBF,
    "media_next": 0xB0, "media_prev": 0xB1, "media_stop": 0xB2, "media_play_pause": 0xB3,
    "volume_mute": 0xAD, "volume_down": 0xAE, "volume_up": 0xAF,
}
for _ch in "0123456789abcdefghijklmnopqrstuvwxyz":
    _WIN_VK[_ch] = ord(_ch.upper())

_WIN_EXTENDED_VKS = {
    0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2E,
    0x5B, 0x5C, 0xAD, 0xAE, 0xAF, 0xB0, 0xB1, 0xB2, 0xB3,
}


class WindowsPlatformAdapter(PlatformAdapter):
    """Unified Windows adapter for BT-7274."""

    os_name = "windows"

    def __init__(self) -> None:
        self._dnd_prev_toast: Optional[int] = None
        self._dnd_local_state: Optional[bool] = None
        self._nvml_lib = None
        self._nvml_failed = False
        self._wmi_failed = False
        self._wda_excluded_hwnds: dict[int, int] = {}
        self._capture_hide_cb: Optional[Callable[[], list[int] | bool]] = None
        self._capture_restore_cb: Optional[Callable[[], None]] = None
        self._capture_hide_lock = threading.Lock()

    def _run(self, cmd: list[str], timeout: float = 5.0) -> tuple[bool, str]:
        try:
            kw: dict = {"capture_output": True, "text": True, "timeout": timeout, "check": False}
            if sys.platform == "win32":
                kw["creationflags"] = _CREATE_NO_WINDOW
            res = subprocess.run(cmd, **kw)
            out = (res.stdout or res.stderr or "").strip()
            return res.returncode == 0, out
        except FileNotFoundError:
            return False, f"Missing binary: {cmd[0]}"
        except subprocess.TimeoutExpired:
            return False, f"Command timed out: {' '.join(cmd)}"
        except Exception as exc:
            return False, str(exc)

    def _run_ps(self, script: str, timeout: float = 8.0) -> tuple[bool, str]:
        return self._run(
            ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
            timeout=timeout,
        )

    def capabilities(self) -> dict[str, bool]:
        caps = {"telemetry": True, "win32": sys.platform == "win32"}
        for mod in ("pycaw", "wmi", "win32com", "win10toast"):
            try:
                __import__(mod)
                caps[mod] = True
            except Exception:
                caps[mod] = False
        caps["powershell"] = bool(shutil.which("powershell"))
        return caps

    # ── App Launcher ──────────────────────────────────────────────────────────

    def _find_start_menu_shortcut(self, query: str) -> Optional[str]:
        q = (query or "").strip().lower()
        if q.endswith(".exe"):
            q = q[:-4]
        if not q:
            return None

        roots: list[str] = []
        for env_key in ("ProgramData", "APPDATA"):
            base = os.environ.get(env_key)
            if base:
                roots.append(os.path.join(base, "Microsoft", "Windows", "Start Menu", "Programs"))

        exact: list[str] = []
        prefix: list[str] = []
        substr: list[str] = []
        for root_dir in roots:
            if not root_dir or not os.path.isdir(root_dir):
                continue
            for cur_root, _, files in os.walk(root_dir):
                for fname in files:
                    low = fname.lower()
                    if not low.endswith((".lnk", ".url")):
                        continue
                    stem = os.path.splitext(low)[0]
                    if "uninstall" in stem:
                        continue
                    full_path = os.path.join(cur_root, fname)
                    if stem == q:
                        exact.append(full_path)
                    elif stem.startswith(q):
                        prefix.append(full_path)
                    elif q in stem:
                        substr.append(full_path)

        for bucket in (exact, prefix, substr):
            if bucket:
                bucket.sort(key=lambda p: len(os.path.basename(p)))
                return bucket[0]
        return None

    def _lookup_registry_app_path(self, app_name: str) -> Optional[str]:
        try:
            import winreg
            candidates = [app_name]
            if not app_name.lower().endswith(".exe"):
                candidates.append(f"{app_name}.exe")
            subkey_tpl = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{}"
            for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
                for cand in candidates:
                    try:
                        with winreg.OpenKey(hive, subkey_tpl.format(cand)) as key:
                            val, _ = winreg.QueryValueEx(key, "")
                            if val:
                                cleaned = os.path.expandvars(str(val).strip().strip('"'))
                                if os.path.exists(cleaned):
                                    return cleaned
                    except OSError:
                        continue
        except Exception:
            pass
        return None

    def _launch_uwp_app(self, app_name: str) -> bool:
        q = (app_name or "").strip()
        if not q:
            return False
        safe_q = q.replace("'", "''")
        ps_script = (
            f"$m = Get-StartApps | Where-Object {{ $_.Name -like '*{safe_q}*' }} | "
            "Select-Object -First 1 -ExpandProperty AppID; if ($m) { Write-Output $m }"
        )
        ok, out = self._run_ps(ps_script, timeout=6.0)
        app_id = out.splitlines()[0].strip() if ok and out else ""
        if app_id:
            try:
                subprocess.Popen(
                    ["explorer.exe", f"shell:AppsFolder\\{app_id}"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=_CREATE_NO_WINDOW if sys.platform == "win32" else 0,
                )
                return True
            except Exception:
                pass
        return False

    def _startfile(self, target: str) -> bool:
        if hasattr(os, "startfile"):
            os.startfile(target)  # type: ignore[attr-defined]
            return True
        return False

    def launch_app(self, app_name: str, confirm_enter: bool = True) -> ActionResult:
        raw = (app_name or "").strip()
        if not raw:
            return ActionResult(False, "No application name provided.")
        if raw.startswith(("http://", "https://", "www.")):
            return self.open_url(raw)

        normalized = self.normalize_app_name(raw)
        candidates = [normalized] if normalized.lower() == raw.lower() else [normalized, raw]

        for cand in candidates:
            # 1. Windows URI schemes (ms-settings:, ms-teams:, etc.)
            if ":" in cand and not Path(cand).drive:
                try:
                    if self._startfile(cand):
                        return ActionResult(True, f"Opened {raw} ({cand}).")
                except Exception:
                    pass

            # 2. Direct path or binary on PATH
            parts = shlex.split(cand, posix=False)
            exe_head = parts[0].strip('"') if parts else cand
            binary = shutil.which(exe_head) or (exe_head if os.path.exists(exe_head) else None)
            if binary:
                try:
                    kw: dict = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
                    if sys.platform == "win32":
                        kw["creationflags"] = _CREATE_NO_WINDOW
                    subprocess.Popen([binary, *parts[1:]], **kw)
                    return ActionResult(True, f"Launched {raw}.")
                except Exception:
                    pass

            # 3. Registry App Paths
            reg_path = self._lookup_registry_app_path(exe_head)
            if reg_path:
                try:
                    kw = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
                    if sys.platform == "win32":
                        kw["creationflags"] = _CREATE_NO_WINDOW
                    subprocess.Popen([reg_path], **kw)
                    return ActionResult(True, f"Launched {raw} via Registry App Paths.")
                except Exception:
                    pass

            # 4. Start Menu (.lnk / .url)
            lnk = self._find_start_menu_shortcut(cand)
            if lnk:
                try:
                    if self._startfile(lnk):
                        return ActionResult(True, f"Launched {raw} via Start Menu shortcut.")
                except Exception:
                    pass

            # 5. Direct shell execute fallback (os.startfile)
            try:
                if self._startfile(cand):
                    return ActionResult(True, f"Launched {raw}.")
            except Exception:
                pass

            # 6. UWP / Microsoft Store apps via Get-StartApps
            if self._launch_uwp_app(cand):
                return ActionResult(True, f"Launched {raw} (Store/UWP).")

        return ActionResult(False, f"Could not find or launch '{raw}' on Windows.")

    def close_app(self, app_name: str) -> ActionResult:
        target = (app_name or "").strip().lower()
        if not target:
            return ActionResult(False, "No application name provided.")
        norm = self.normalize_app_name(target).split()[0].lower()
        stem = norm[:-4] if norm.endswith(".exe") else norm
        own_pid = os.getpid()
        killed = 0
        for proc in psutil.process_iter(["pid", "name"]):
            try:
                pid = int(proc.info.get("pid") or 0)
                if pid <= 0 or pid == own_pid:
                    continue
                pname = str(proc.info.get("name") or "").lower()
                if "bt-7274" in pname:
                    continue
                if stem in pname or target in pname:
                    proc.terminate()
                    killed += 1
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        if killed:
            return ActionResult(True, f"Terminated {killed} process(es) matching '{app_name}'.")
        exe = norm if norm.endswith(".exe") else f"{norm}.exe"
        ok, _ = self._run(["taskkill", "/IM", exe, "/F"])
        return ActionResult(ok, f"Target process '{app_name}' terminated." if ok else f"No active process matching '{app_name}'.")

    def focus_app(self, app_name: str) -> ActionResult:
        return self.window_action("focus", target=app_name)

    # ── Window & Clipboard Context ────────────────────────────────────────────

    def _user32(self):
        return ctypes.windll.user32  # type: ignore[attr-defined]

    def get_active_window(self) -> ActiveWindowInfo:
        try:
            u32 = self._user32()
            hwnd = u32.GetForegroundWindow()
            if not hwnd:
                return ActiveWindowInfo()
            length = u32.GetWindowTextLengthW(hwnd)
            title = ""
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                u32.GetWindowTextW(hwnd, buf, length + 1)
                title = buf.value.strip()
            cbuf = ctypes.create_unicode_buffer(256)
            u32.GetClassNameW(hwnd, cbuf, 256)
            cls = cbuf.value.strip()
            pid_c = ctypes.c_ulong(0)
            u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_c))
            pid = int(pid_c.value or 0)
            app_name = ""
            if pid > 0:
                try:
                    app_name = psutil.Process(pid).name()
                except Exception:
                    app_name = cls
            return ActiveWindowInfo(
                title=title,
                app_name=app_name or cls,
                class_name=cls,
                pid=pid,
                window_id=str(int(hwnd)),
            )
        except Exception:
            return ActiveWindowInfo()

    def list_windows(self) -> list[ActiveWindowInfo]:
        results: list[ActiveWindowInfo] = []
        try:
            u32 = self._user32()

            def _cb(hwnd, _):
                if u32.IsWindowVisible(hwnd):
                    length = u32.GetWindowTextLengthW(hwnd)
                    if length > 0:
                        tbuf = ctypes.create_unicode_buffer(length + 1)
                        u32.GetWindowTextW(hwnd, tbuf, length + 1)
                        title = tbuf.value.strip()
                        if title:
                            cbuf = ctypes.create_unicode_buffer(256)
                            u32.GetClassNameW(hwnd, cbuf, 256)
                            pid_c = ctypes.c_ulong(0)
                            u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_c))
                            pid = int(pid_c.value or 0)
                            app_name = ""
                            if pid > 0:
                                try:
                                    app_name = psutil.Process(pid).name()
                                except Exception:
                                    pass
                            results.append(
                                ActiveWindowInfo(
                                    title=title,
                                    app_name=app_name or cbuf.value.strip(),
                                    class_name=cbuf.value.strip(),
                                    pid=pid,
                                    window_id=str(int(hwnd)),
                                )
                            )
                return True

            WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
            u32.EnumWindows(WNDENUMPROC(_cb), 0)
        except Exception:
            pass
        return results

    def _focus_hwnd(self, hwnd: int) -> bool:
        try:
            u32 = self._user32()
            k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            if u32.IsIconic(hwnd):
                u32.ShowWindow(hwnd, 9)  # SW_RESTORE
            fg = u32.GetForegroundWindow()
            fg_tid = u32.GetWindowThreadProcessId(fg, None) if fg else 0
            cur_tid = k32.GetCurrentThreadId()
            attached = False
            if fg_tid and fg_tid != cur_tid:
                attached = bool(u32.AttachThreadInput(cur_tid, fg_tid, True))
            try:
                u32.BringWindowToTop(hwnd)
                u32.SetForegroundWindow(hwnd)
            finally:
                if attached:
                    u32.AttachThreadInput(cur_tid, fg_tid, False)
            time.sleep(0.15)
            return True
        except Exception:
            return False

    def _find_window(self, target: str) -> Optional[ActiveWindowInfo]:
        q = (target or "").strip().lower()
        if not q:
            return None
        norm = self.normalize_app_name(q).split()[0].lower()
        syns = {q, norm}
        if "discord" in q or "vesktop" in q:
            syns.update(("discord", "vesktop"))
        if "browser" in q:
            syns.update(("chrome", "msedge", "firefox", "brave", "zen"))
        if "terminal" in q or "console" in q:
            syns.update(("windows terminal", "powershell", "cmd", "wt"))
        for win in self.list_windows():
            hay = f"{win.title} {win.app_name} {win.class_name}".lower()
            if any(s in hay for s in syns):
                return win
        return None

    def window_action(self, action: str, target: str = "") -> ActionResult:
        act = (action or "focus").strip().lower()

        if act == "list":
            wins = self.list_windows()
            if not wins:
                return ActionResult(True, "No open windows detected.", data=[])
            return ActionResult(True, "Open windows:\n" + "\n".join(f"- {w.title}" for w in wins), data=wins)

        if act == "alt_tab":
            return self.send_keys("alt", "tab")

        if act == "show_desktop":
            return self.send_keys("win", "d")

        win = self._find_window(target) if target else self.get_active_window()
        if win is None or not win.window_id:
            return ActionResult(False, f"No open window matching '{target}' found." if target else "No active window.")

        hwnd = int(win.window_id)
        title = win.title or target or "window"
        u32 = self._user32()

        if act == "focus":
            ok = self._focus_hwnd(hwnd)
            return ActionResult(ok, f"Focused '{title}'." if ok else f"Failed to focus '{title}'.")
        if act == "minimize":
            u32.ShowWindow(hwnd, 6)  # SW_MINIMIZE
            return ActionResult(True, f"Minimized '{title}'.")
        if act == "maximize":
            self._focus_hwnd(hwnd)
            u32.ShowWindow(hwnd, 3)  # SW_MAXIMIZE
            return ActionResult(True, f"Maximized '{title}'.")
        if act == "close":
            u32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
            return ActionResult(True, f"Closed '{title}'.")

        self._focus_hwnd(hwnd)
        key_map = {
            "fullscreen": ("f11",),
            "snap_left": ("win", "left"),
            "snap_right": ("win", "right"),
        }
        if act in key_map:
            res = self.send_keys(*key_map[act])
            return ActionResult(res.ok, f"Executed '{act}' on '{title}'." if res.ok else res.message)
        return ActionResult(False, f"Unsupported window action '{act}'.")

    def get_clipboard_text(self) -> str:
        try:
            import pyperclip
            val = pyperclip.paste()
            if val is not None:
                return str(val)
        except Exception:
            pass
        ok, out = self._run_ps("Get-Clipboard -Raw", timeout=2.0)
        return out if ok else ""

    def set_clipboard_text(self, text: str) -> bool:
        try:
            import pyperclip
            pyperclip.copy(text)
            return True
        except Exception:
            pass
        safe = (text or "").replace("'", "''")
        ok, _ = self._run_ps(f"Set-Clipboard -Value '{safe}'", timeout=2.0)
        return ok

    def get_selected_text(self, fallback_to_clipboard: bool = True) -> str:
        # Preserve current clipboard, trigger Ctrl+C on active selection if requested,
        # read result, and restore prior clipboard cleanly if selection produced new text.
        prior = self.get_clipboard_text()
        sentinel = f"__BT7274_SEL_PROBE_{time.monotonic_ns()}__"
        try:
            if self.set_clipboard_text(sentinel):
                self.send_keys("ctrl", "c")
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
        try:
            import winreg
            key_path = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Notifications\Settings"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_READ) as k:
                val, _ = winreg.QueryValueEx(k, "NOC_GLOBAL_SETTING_TOASTS_ENABLED")
                return int(val) == 0
        except Exception:
            return self._dnd_local_state

    def set_dnd(self, enabled: bool) -> ActionResult:
        enabled = bool(enabled)
        try:
            import winreg
            key_path = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Notifications\Settings"
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key_path) as k:
                if self._dnd_prev_toast is None and enabled:
                    try:
                        prev, _ = winreg.QueryValueEx(k, "NOC_GLOBAL_SETTING_TOASTS_ENABLED")
                        self._dnd_prev_toast = int(prev)
                    except OSError:
                        self._dnd_prev_toast = 1
                target_val = 0 if enabled else (self._dnd_prev_toast if self._dnd_prev_toast is not None else 1)
                winreg.SetValueEx(k, "NOC_GLOBAL_SETTING_TOASTS_ENABLED", 0, winreg.REG_DWORD, int(target_val))
                self._dnd_local_state = enabled
                return ActionResult(True, f"Windows Focus/DND toast suppression {'enabled' if enabled else 'disabled'}.")
        except Exception as exc:
            self._dnd_local_state = enabled
            return ActionResult(True, f"In-app alert mute {'enabled' if enabled else 'disabled'} ({exc}).")

    def media_control(
        self,
        command: str,
        seconds: int = 10,
        value: str = "",
        player: str = "",
        ignore_player: str = "",
        all_players: bool = False,
    ) -> ActionResult:
        cmd = (command or "play-pause").strip().lower()
        if cmd == "toggle":
            cmd = "play-pause"
        vk_map = {
            "play": "media_play_pause",
            "pause": "media_play_pause",
            "play-pause": "media_play_pause",
            "next": "media_next",
            "previous": "media_prev",
            "stop": "media_stop",
        }
        if cmd in vk_map:
            res = self.send_keys(vk_map[cmd])
            return ActionResult(res.ok, f"Executed Windows media '{cmd}'." if res.ok else res.message)

        if cmd in ("status", "metadata"):
            ps = (
                "Add-Type -AssemblyName System.Runtime.WindowsRuntime; "
                "$mgr = [Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager,Windows.Media.Control,ContentType=WindowsRuntime]::RequestAsync().GetAwaiter().GetResult(); "
                "$s = $mgr.GetCurrentSession(); "
                "if ($s) { $p = $s.TryGetMediaPropertiesAsync().GetAwaiter().GetResult(); $i = $s.GetPlaybackInfo(); "
                "Write-Output ($i.PlaybackStatus.ToString() + ': ' + $p.Artist + ' - ' + $p.Title) }"
            )
            ok, out = self._run_ps(ps, timeout=4.0)
            return ActionResult(ok and bool(out), out if (ok and out) else "No active Windows media session.")

        if cmd == "forward":
            return self.send_keys("l")
        if cmd == "backward":
            return self.send_keys("j")
        return ActionResult(False, f"Unsupported Windows media command: {cmd}")

    def volume_control(self, action: str, value: str = "") -> ActionResult:
        act = (action or "get").strip().lower()
        val = (value or "").strip().replace("%", "")

        try:
            from comtypes import CLSCTX_ALL
            from ctypes import POINTER, cast
            from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume

            devices = AudioUtilities.GetSpeakers()
            interface = devices.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
            ep = cast(interface, POINTER(IAudioEndpointVolume))

            if act == "get":
                scalar = float(ep.GetMasterVolumeLevelScalar())
                pct = max(0, min(100, round(scalar * 100)))
                return ActionResult(True, f"System volume: {pct}%", data=pct)
            if act == "mute":
                ep.SetMute(1, None)
                return ActionResult(True, "Master audio muted.")
            if act == "unmute":
                ep.SetMute(0, None)
                return ActionResult(True, "Master audio unmuted.")
            if act == "toggle":
                cur = int(ep.GetMute())
                ep.SetMute(0 if cur else 1, None)
                return ActionResult(True, "Audio mute toggled.")
            if act in ("up", "down"):
                step = (int(val) if val.isdigit() else 5) / 100.0
                cur = float(ep.GetMasterVolumeLevelScalar())
                nxt = max(0.0, min(1.0, cur + step if act == "up" else cur - step))
                ep.SetMasterVolumeLevelScalar(nxt, None)
                return ActionResult(True, f"System volume set to {round(nxt * 100)}%.")
            if act == "set" and val.isdigit():
                pct = max(0, min(100, int(val)))
                ep.SetMasterVolumeLevelScalar(pct / 100.0, None)
                return ActionResult(True, f"System volume set to {pct}%.")
        except Exception:
            pass

        # Virtual-key fallback
        if act in ("mute", "unmute", "toggle"):
            return self.send_keys("volume_mute")
        if act == "up":
            steps = max(1, (int(val) if val.isdigit() else 6) // 2)
            for _ in range(steps):
                self.send_keys("volume_up")
            return ActionResult(True, "Increased volume.")
        if act == "down":
            steps = max(1, (int(val) if val.isdigit() else 6) // 2)
            for _ in range(steps):
                self.send_keys("volume_down")
            return ActionResult(True, "Decreased volume.")
        return ActionResult(False, "Volume control requires pycaw on Windows.")

    def mic_mute(self, state: str = "toggle") -> ActionResult:
        try:
            from comtypes import CLSCTX_ALL
            from ctypes import POINTER, cast
            from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume

            mic = AudioUtilities.GetMicrophone()
            if mic is not None:
                interface = mic.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
                ep = cast(interface, POINTER(IAudioEndpointVolume))
                s = (state or "toggle").strip().lower()
                if s == "mute":
                    ep.SetMute(1, None)
                elif s == "unmute":
                    ep.SetMute(0, None)
                else:
                    ep.SetMute(0 if ep.GetMute() else 1, None)
                return ActionResult(True, f"Microphone set to {s}.")
        except Exception as exc:
            return ActionResult(False, f"Microphone mute error: {exc}")
        return ActionResult(False, "No default microphone endpoint found.")

    def brightness_control(self, action: str, value: Optional[int] = None) -> ActionResult:
        act = (action or "get").strip().lower()
        if act == "get":
            ok, out = self._run_ps(
                "(Get-WmiObject -Namespace root/wmi -Class WmiMonitorBrightness).CurrentBrightness",
                timeout=4.0,
            )
            if ok and out.strip().isdigit():
                pct = max(0, min(100, int(out.strip())))
                return ActionResult(True, f"Brightness: {pct}%", data=pct)
            return ActionResult(False, "Monitor brightness WMI unavailable.")
        if act == "set" and value is not None:
            pct = max(0, min(100, int(value)))
            ok, out = self._run_ps(
                f"(Get-WmiObject -Namespace root/wmi -Class WmiMonitorBrightnessMethods).WmiSetBrightness(1, {pct})",
                timeout=4.0,
            )
            return ActionResult(ok, f"Display brightness set to {pct}%." if ok else out)
        if act in ("up", "down"):
            step = value or 10
            op = "+" if act == "up" else "-"
            fn = "Min(100," if act == "up" else "Max(0,"
            ok, out = self._run_ps(
                f"(Get-WmiObject -Namespace root/wmi -Class WmiMonitorBrightnessMethods)"
                f".WmiSetBrightness(1, [math]::{fn} "
                f"(Get-WmiObject -Namespace root/wmi -Class WmiMonitorBrightness).CurrentBrightness {op} {step}))",
                timeout=4.0,
            )
            return ActionResult(ok, f"Brightness {'+' if act == 'up' else '-'}{step}%." if ok else out)
        return ActionResult(False, f"Unsupported brightness action: {act}")

    def power_profile(self, mode: str) -> ActionResult:
        guids = {
            "balanced": "381b4222-f694-41f0-9685-ff5bb260df2e",
            "performance": "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c",
            "power-saver": "a1841308-3541-4fab-bc81-f71556f20b4a",
        }
        p = mode.lower() if mode.lower() in guids else "balanced"
        ok, out = self._run(["powercfg", "/setactive", guids[p]])
        return ActionResult(ok, f"Windows power plan set to {p}." if ok else f"Power plan error: {out}")

    def wifi_toggle(self, enabled: bool) -> ActionResult:
        verb = "Enable-NetAdapter" if enabled else "Disable-NetAdapter"
        ps = (
            "$a = Get-NetAdapter | Where-Object {$_.PhysicalMediaType -eq 'Native 802.11' "
            "-or $_.Name -like '*Wi-Fi*' -or $_.Name -like '*Wireless*'} | Select-Object -First 1; "
            f"if ($a) {{ {verb} -Name $a.Name -Confirm:$false }} else {{ throw 'No Wi-Fi adapter found' }}"
        )
        ok, out = self._run_ps(ps, timeout=8.0)
        return ActionResult(ok, f"Wi-Fi turned {'on' if enabled else 'off'}." if ok else f"Wi-Fi error: {out}")

    def bluetooth_toggle(self, enabled: bool) -> ActionResult:
        state_val = "On" if enabled else "Off"
        ps = (
            "Add-Type -AssemblyName System.Runtime.WindowsRuntime; "
            "[Windows.Devices.Radios.Radio,Windows.System.Devices,ContentType=WindowsRuntime] | Out-Null; "
            "$radios = [Windows.Devices.Radios.Radio]::GetRadiosAsync().GetAwaiter().GetResult(); "
            "$bt = $radios | Where-Object { $_.Kind -eq 'Bluetooth' } | Select-Object -First 1; "
            f"if ($bt) {{ $bt.SetStateAsync('{state_val}').GetAwaiter().GetResult() | Out-Null }} else {{ exit 1 }}"
        )
        ok, _ = self._run_ps(ps, timeout=8.0)
        if ok:
            return ActionResult(True, f"Bluetooth turned {'on' if enabled else 'off'}.")
        try:
            self._startfile("ms-settings:bluetooth")
            return ActionResult(True, "Opened Windows Bluetooth settings.")
        except Exception as exc:
            return ActionResult(False, f"Bluetooth toggle failed: {exc}")

    def lock_screen(self) -> ActionResult:
        try:
            self._user32().LockWorkStation()
            return ActionResult(True, "Workstation locked.")
        except Exception as exc:
            return ActionResult(False, f"Lock failed: {exc}")

    def sleep_system(self) -> ActionResult:
        try:
            ctypes.windll.powrprof.SetSuspendState(0, 1, 0)  # type: ignore[attr-defined]
            return ActionResult(True, "Entering sleep.")
        except Exception as exc:
            return ActionResult(False, f"Sleep failed: {exc}")

    def send_notification(self, title: str, message: str, urgency: str = "normal") -> bool:
        try:
            from win10toast import ToastNotifier  # type: ignore
            ToastNotifier().show_toast(title, message, duration=5, threaded=True)
            return True
        except Exception:
            pass
        safe_t = title.replace("'", "''")
        safe_m = message.replace("'", "''")
        ps = (
            "[Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,ContentType=WindowsRuntime] | Out-Null;"
            "[Windows.Data.Xml.Dom.XmlDocument,Windows.Data.Xml.Dom.XmlDocument,ContentType=WindowsRuntime] | Out-Null;"
            "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument;"
            f"$xml.LoadXml('<toast><visual><binding template=\"ToastText02\"><text id=\"1\">{safe_t}</text><text id=\"2\">{safe_m}</text></binding></visual></toast>');"
            "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml);"
            "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('BT-7274').Show($toast)"
        )
        ok, _ = self._run_ps(ps, timeout=4.0)
        return ok

    # ── Screen Capture ────────────────────────────────────────────────────────

    def register_capture_visibility_hooks(
        self,
        hide_cb: Optional[Callable[[], list[int] | bool]],
        restore_cb: Optional[Callable[[], None]],
    ) -> None:
        """Register callbacks to temporarily hide/restore BT windows during fallback captures."""
        self._capture_hide_cb = hide_cb
        self._capture_restore_cb = restore_cb

    def set_window_exclude_from_capture(self, window_handle: int, exclude: bool = True) -> bool:
        """Apply Win32 WDA_EXCLUDEFROMCAPTURE (Win10 2004+) so BT-7274 never appears in screenshots."""
        if sys.platform != "win32" or not window_handle:
            return False
        hwnd = int(window_handle)
        cand_u32 = self._user32()
        # Use cached WinDLL("user32", use_last_error=True) on real Windows, while preserving
        # mocked self._user32() overrides used by unit tests.
        use_override = type(cand_u32).__name__ in ("Mock", "MagicMock")
        ok, applied = exclude_window_from_capture(hwnd, exclude=exclude, user32=cand_u32 if use_override else None)
        if exclude:
            self._wda_excluded_hwnds[hwnd] = applied
        else:
            self._wda_excluded_hwnds.pop(hwnd, None)
        return ok

    def _has_active_capture_exclusion(self) -> bool:
        """Return True iff every tracked BT window has WDA_EXCLUDEFROMCAPTURE applied."""
        if not self._wda_excluded_hwnds:
            return False
        return all(aff == WDA_EXCLUDEFROMCAPTURE for aff in self._wda_excluded_hwnds.values())

    def _hide_tracked_windows_for_capture(self) -> tuple[bool, list[int]]:
        """Temporarily hide BT window(s) if WDA_EXCLUDEFROMCAPTURE is not active."""
        used_cb = False
        hidden_hwnds: list[int] = []
        if self._capture_hide_cb is not None:
            try:
                res = self._capture_hide_cb()
                used_cb = bool(res)
            except Exception as exc:
                log.warning("Capture hide callback failed: %s", exc)
        if not used_cb and sys.platform == "win32" and self._wda_excluded_hwnds:
            try:
                u32 = self._user32()
                for hwnd in list(self._wda_excluded_hwnds.keys()):
                    try:
                        if u32.IsWindow(hwnd) and u32.IsWindowVisible(hwnd):
                            u32.ShowWindow(hwnd, _SW_HIDE)
                            hidden_hwnds.append(hwnd)
                    except Exception:
                        continue
            except Exception as exc:
                log.warning("Fallback Win32 hide for capture failed: %s", exc)
        return used_cb, hidden_hwnds

    def _restore_tracked_windows_after_capture(self, used_cb: bool, hidden_hwnds: list[int]) -> None:
        if used_cb and self._capture_restore_cb is not None:
            try:
                self._capture_restore_cb()
            except Exception as exc:
                log.warning("Capture restore callback failed: %s", exc)
        if hidden_hwnds and sys.platform == "win32":
            try:
                u32 = self._user32()
                for hwnd in hidden_hwnds:
                    try:
                        u32.ShowWindow(hwnd, _SW_SHOWNA)
                    except Exception:
                        continue
            except Exception as exc:
                log.warning("Fallback Win32 restore after capture failed: %s", exc)

    def capture_screen(
        self,
        mode: str = "fullscreen",
        out_path: Optional[Path] = None,
    ) -> tuple[bytes, str]:
        m = (mode or "fullscreen").strip().lower()
        bbox = None
        mon_pt: Optional[tuple[int, int]] = None
        if sys.platform == "win32":
            try:
                from ctypes import wintypes
                u32 = self._user32()
                if m == "active":
                    hwnd = u32.GetForegroundWindow()
                    if hwnd:
                        rect = wintypes.RECT()
                        if u32.GetWindowRect(hwnd, ctypes.byref(rect)):
                            w = rect.right - rect.left
                            h = rect.bottom - rect.top
                            if w > 50 and h > 50:
                                bbox = (rect.left, rect.top, w, h)
                else:
                    pt = wintypes.POINT()
                    if u32.GetCursorPos(ctypes.byref(pt)):
                        mon_pt = (int(pt.x), int(pt.y))
            except Exception:
                bbox = None

        need_hide_fallback = (sys.platform == "win32" and not self._has_active_capture_exclusion())
        if need_hide_fallback:
            with self._capture_hide_lock:
                used_cb, hidden_hwnds = self._hide_tracked_windows_for_capture()
                try:
                    if used_cb or hidden_hwnds:
                        # Allow Windows DWM compositor to repaint without BT's window.
                        time.sleep(0.08)
                    img_bytes, mime = self._capture_mss(bbox=bbox, monitor_at_point=mon_pt)
                finally:
                    self._restore_tracked_windows_after_capture(used_cb, hidden_hwnds)
        else:
            img_bytes, mime = self._capture_mss(bbox=bbox, monitor_at_point=mon_pt)

        if out_path is not None:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(img_bytes)
        return img_bytes, mime

    # ── Telemetry ─────────────────────────────────────────────────────────────

    def _read_cpu_temp(self) -> Optional[float]:
        try:
            temps = psutil.sensors_temperatures()
            for entries in temps.values():
                if entries:
                    return float(entries[0].current)
        except Exception:
            pass
        if not self._wmi_failed and sys.platform == "win32":
            com_init = False
            pythoncom_mod = None
            try:
                try:
                    import pythoncom  # type: ignore
                    pythoncom.CoInitialize()
                    pythoncom_mod = pythoncom
                    com_init = True
                except Exception:
                    pass
                import wmi  # type: ignore
                conn = wmi.WMI(namespace="root/wmi")
                tz = conn.MSAcpi_ThermalZoneTemperature()
                if tz:
                    return float((tz[0].CurrentTemperature / 10.0) - 273.15)
            except Exception:
                self._wmi_failed = True
            finally:
                if com_init and pythoncom_mod is not None:
                    try:
                        pythoncom_mod.CoUninitialize()
                    except Exception:
                        pass
        return None

    def _read_nvidia_gpu(self) -> tuple[Optional[float], Optional[float], Optional[float], Optional[float]]:
        try:
            import pynvml  # type: ignore
            pynvml.nvmlInit()
            h = pynvml.nvmlDeviceGetHandleByIndex(0)
            util = float(pynvml.nvmlDeviceGetUtilizationRates(h).gpu)
            temp = float(pynvml.nvmlDeviceGetTemperature(h, pynvml.NVML_TEMPERATURE_GPU))
            mem = pynvml.nvmlDeviceGetMemoryInfo(h)
            return util, temp, mem.used / (1024 * 1024), mem.total / (1024 * 1024)
        except Exception:
            pass

        if not self._nvml_failed and sys.platform == "win32":
            try:
                class _Util(ctypes.Structure):
                    _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]
                if self._nvml_lib is None:
                    for dll in ("nvml", r"C:\Windows\System32\nvml.dll"):
                        try:
                            lib = ctypes.WinDLL(dll)  # type: ignore[attr-defined]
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
        if sys.platform == "win32":
            try:
                from ctypes import wintypes

                class _GUID(ctypes.Structure):
                    _fields_ = [
                        ("Data1", wintypes.DWORD),
                        ("Data2", wintypes.WORD),
                        ("Data3", wintypes.WORD),
                        ("Data4", ctypes.c_ubyte * 8),
                    ]

                fid = _GUID(0xB4BFCC3A, 0xDB2C, 0x424C, (ctypes.c_ubyte * 8)(0xB0, 0x29, 0x7F, 0xE9, 0x9A, 0x87, 0xC6, 0x41))
                buf = ctypes.c_wchar_p()
                if ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(fid), 0, None, ctypes.byref(buf)) == 0:  # type: ignore[attr-defined]
                    p = Path(buf.value)
                    ctypes.windll.ole32.CoTaskMemFree(buf)  # type: ignore[attr-defined]
                    if p.is_dir():
                        return p
            except Exception:
                pass
            try:
                import winreg
                with winreg.OpenKey(
                    winreg.HKEY_CURRENT_USER,
                    r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
                ) as key:
                    val, _ = winreg.QueryValueEx(key, "Desktop")
                p = Path(os.path.expandvars(val))
                if p.is_dir():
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
            if is_frozen:
                target = str(python)
                args = ""
                work_dir = str(python.parent)
            else:
                pythonw = python.parent / "pythonw.exe"
                target = str(pythonw if pythonw.exists() else python)
                args = str(script_path)
                work_dir = str(script_path.parent)
            lnk = str(desktop / "BT-7274.lnk")
            icon_loc = str(icon_path) if (icon_path and icon_path.exists()) else f"{target},0"

            try:
                from win32com.client import Dispatch  # type: ignore
                sh = Dispatch("WScript.Shell")
                sc = sh.CreateShortCut(lnk)
                sc.TargetPath = target
                sc.Arguments = f'"{args}"' if args else ""
                sc.WorkingDirectory = work_dir
                sc.Description = "BT-7274 Vanguard AI Assistant"
                sc.IconLocation = icon_loc
                sc.save()
                return ActionResult(True, f"Desktop shortcut created at {lnk}.")
            except ImportError:
                pass

            vbs = "\n".join([
                'Set ws = CreateObject("WScript.Shell")',
                f'Set sc = ws.CreateShortcut("{lnk}")',
                f'sc.TargetPath = "{target}"',
                f'sc.Arguments = "{args}"',
                f'sc.WorkingDirectory = "{work_dir}"',
                'sc.Description = "BT-7274 Vanguard AI Assistant"',
                f'sc.IconLocation = "{icon_loc}"',
                "sc.Save",
            ])
            fd, tmp = tempfile.mkstemp(suffix=".vbs")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(vbs)
                proc = subprocess.Popen(
                    ["wscript.exe", "/nologo", tmp],
                    creationflags=subprocess.DETACHED_PROCESS | _CREATE_NO_WINDOW if sys.platform == "win32" else 0,
                )
                proc.wait(timeout=10)
            finally:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
            return ActionResult(True, f"Desktop shortcut created at {lnk}.")
        except Exception as exc:
            return ActionResult(False, f"Desktop shortcut failed: {exc}")

    def is_autostart_enabled(self) -> bool:
        try:
            import winreg
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Run",
                0,
                winreg.KEY_READ,
            ) as key:
                winreg.QueryValueEx(key, "BT_AI")
                return True
        except Exception:
            return False

    def set_autostart(self, enabled: bool, script_path: Path, assistant_name: str = "BT-7274") -> ActionResult:
        try:
            import winreg
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Run",
                0,
                winreg.KEY_ALL_ACCESS,
            ) as reg:
                if not enabled:
                    try:
                        winreg.DeleteValue(reg, "BT_AI")
                    except FileNotFoundError:
                        pass
                    return ActionResult(True, "Auto-start disabled.")
                is_frozen = getattr(sys, "frozen", False)
                if is_frozen:
                    run_cmd = f'"{sys.executable}"'
                else:
                    pythonw = Path(sys.executable).parent / "pythonw.exe"
                    exe = str(pythonw if pythonw.exists() else sys.executable)
                    run_cmd = f'"{exe}" "{script_path}"'
                winreg.SetValueEx(reg, "BT_AI", 0, winreg.REG_SZ, run_cmd)
                return ActionResult(True, "Auto-start enabled.")
        except Exception as exc:
            return ActionResult(False, f"Auto-start failed: {exc}")

    # ── Input Automation ──────────────────────────────────────────────────────

    def _win32_send_inputs(self, inputs_list: list[tuple[int, int, int]]) -> None:
        from ctypes import wintypes

        class KEYBDINPUT(ctypes.Structure):
            _fields_ = [
                ("wVk", wintypes.WORD),
                ("wScan", wintypes.WORD),
                ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
            ]

        class _INPUT_UNION(ctypes.Union):
            _fields_ = [("ki", KEYBDINPUT), ("padding", ctypes.c_byte * 32)]

        class INPUT(ctypes.Structure):
            _fields_ = [("type", wintypes.DWORD), ("union", _INPUT_UNION)]

        arr = (INPUT * len(inputs_list))()
        for i, (vk, scan, flags) in enumerate(inputs_list):
            arr[i].type = 1  # INPUT_KEYBOARD
            arr[i].union.ki = KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags, time=0, dwExtraInfo=None)
        with _SENDINPUT_LOCK:
            u32 = _get_user32_win32() or self._user32()
            sent = u32.SendInput(len(inputs_list), arr, ctypes.sizeof(INPUT))
        if sent != len(inputs_list):
            err = ctypes.get_last_error() if hasattr(ctypes, "get_last_error") else 0
            raise RuntimeError(f"SendInput sent {sent}/{len(inputs_list)} events (WinError {err})")

    def send_keys(self, *keys: str) -> ActionResult:
        flat: list[str] = []
        for k in keys:
            if isinstance(k, str) and "+" in k and k.strip() != "+":
                flat.extend(p.strip().lower() for p in k.split("+") if p.strip())
            else:
                flat.append(str(k).strip().lower())
        if not flat:
            return ActionResult(False, "No keys provided.")

        vks: list[int] = []
        for k in flat:
            if k in _WIN_VK:
                vks.append(_WIN_VK[k])
            elif k.isdigit():
                vks.append(int(k))
            else:
                vks = []
                break

        if vks and sys.platform == "win32":
            try:
                KEYEVENTF_EXTENDEDKEY = 0x0001
                KEYEVENTF_KEYUP = 0x0002
                events: list[tuple[int, int, int]] = []
                for vk in vks:
                    ext = KEYEVENTF_EXTENDEDKEY if vk in _WIN_EXTENDED_VKS else 0
                    events.append((vk, 0, ext))
                for vk in reversed(vks):
                    ext = KEYEVENTF_EXTENDEDKEY if vk in _WIN_EXTENDED_VKS else 0
                    events.append((vk, 0, ext | KEYEVENTF_KEYUP))
                self._win32_send_inputs(events)
                return ActionResult(True, f"Sent keys: {'+'.join(flat)}")
            except Exception:
                pass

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
        if sys.platform == "win32":
            try:
                KEYEVENTF_UNICODE = 0x0004
                KEYEVENTF_KEYUP = 0x0002
                events: list[tuple[int, int, int]] = []
                for ch in text:
                    code = ord(ch)
                    events.append((0, code, KEYEVENTF_UNICODE))
                    events.append((0, code, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP))
                    if len(events) >= 64:
                        self._win32_send_inputs(events)
                        events.clear()
                if events:
                    self._win32_send_inputs(events)
                return ActionResult(True, f"Typed {len(text)} chars.")
            except Exception:
                pass
        try:
            import pyautogui
            pyautogui.write(text, interval=0.002)
            return ActionResult(True, f"Typed {len(text)} chars.")
        except Exception as exc:
            return ActionResult(False, f"type_text failed: {exc}")

    # ── Native Terminal & Per-Character Live Typing (Win32) ───────────────────

    def detect_terminals(self) -> list[dict[str, str]]:
        cands = [
            ("wt", "Windows Terminal", "wt.exe"),
            ("pwsh", "PowerShell 7+", "pwsh.exe"),
            ("powershell", "Windows PowerShell", "powershell.exe"),
            ("cmd", "Command Prompt", "cmd.exe"),
        ]
        found: list[dict[str, str]] = []
        for tid, label, exe in cands:
            path = shutil.which(tid) or shutil.which(exe)
            if path:
                found.append({"id": tid, "name": label, "bin": path})
        return found

    def get_typing_diagnostics(self) -> dict[str, object]:
        ready = (sys.platform == "win32")
        return {
            "ready": ready,
            "backend": "win32_sendinput" if ready else "mock_win32",
            "message": (
                "Windows Win32 SendInput (KEYEVENTF_UNICODE) ready."
                if ready
                else "Windows SendInput only executes on win32."
            ),
            "setup_hint": "",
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
            pref = preferred.strip().lower().replace(".exe", "")
            pref_bin = shutil.which(pref) or shutil.which(f"{pref}.exe")
            if pref_bin:
                terms = [{"id": pref, "name": pref, "bin": pref_bin}] + [t for t in terms if t["id"] != pref]

        if not terms:
            return ActionResult(False, "No Windows terminal binary found (wt.exe, pwsh.exe, powershell.exe, cmd.exe).")

        chosen = terms[0]
        tid = chosen["id"]
        tbin = chosen["bin"]
        shell_bin = (
            shutil.which("pwsh") or shutil.which("powershell") or "powershell.exe"
            if not shell else shell
        )

        if tid == "wt":
            cmd = [tbin, "-w", "0", "nt", "--title", title, "-d", cwd]
            if shell_bin:
                cmd.append(shell_bin)
        elif tid in ("pwsh", "powershell"):
            cmd = [tbin, "-NoExit"]
        else:
            cmd = [tbin, "/K"]

        try:
            proc = subprocess.Popen(cmd, cwd=cwd)
            return ActionResult(
                True,
                f"Launched {chosen['name']} (PID {proc.pid}).",
                data={"pid": proc.pid, "terminal": tid, "title": title, "cwd": cwd},
            )
        except Exception as exc:
            return ActionResult(False, f"Failed to launch {tid}: {exc}")

    def focus_terminal(self, target_title: str = "", preferred: str = "") -> ActionResult:
        wins = self.list_windows()
        term_keys = ["windows terminal", "windowsterminal", "cascadia", "pwsh", "powershell", "cmd.exe", "consolewindowclass", "bt-7274 // ops terminal"]
        if preferred:
            term_keys.insert(0, preferred.strip().lower())

        chosen: Optional[ActiveWindowInfo] = None
        if target_title:
            tq = target_title.strip().lower()
            for w in wins:
                if tq in (w.title or "").lower():
                    chosen = w
                    break

        if chosen is None:
            for w in wins:
                hay = f"{w.title} {w.app_name} {w.class_name}".lower()
                if any(k in hay for k in term_keys):
                    chosen = w
                    break

        if chosen is None or not chosen.window_id:
            return ActionResult(False, "No open Windows terminal found.")

        ok = self._focus_hwnd(int(chosen.window_id))
        return ActionResult(
            ok,
            f"Focused '{chosen.title}'." if ok else f"Could not focus '{chosen.title}'.",
            data=chosen,
        )

    def type_char(self, ch: str) -> ActionResult:
        if not ch:
            return ActionResult(True, "Empty char.")
        if ch in ("\n", "\r"):
            if sys.platform == "win32":
                try:
                    KEYEVENTF_KEYUP = 0x0002
                    self._win32_send_inputs([(0x0D, 0, 0), (0x0D, 0, KEYEVENTF_KEYUP)])
                    return ActionResult(True, "Sent Enter.")
                except Exception as exc:
                    return ActionResult(False, f"SendInput Enter failed: {exc}")
            return self.send_keys("enter")

        if ch == "\t":
            if sys.platform == "win32":
                try:
                    KEYEVENTF_KEYUP = 0x0002
                    self._win32_send_inputs([(0x09, 0, 0), (0x09, 0, KEYEVENTF_KEYUP)])
                    return ActionResult(True, "Sent Tab.")
                except Exception as exc:
                    return ActionResult(False, f"SendInput Tab failed: {exc}")
            return self.send_keys("tab")

        if sys.platform == "win32":
            try:
                KEYEVENTF_UNICODE = 0x0004
                KEYEVENTF_KEYUP = 0x0002
                raw = ch.encode("utf-16-le")
                events: list[tuple[int, int, int]] = []
                for idx in range(0, len(raw), 2):
                    code_unit = int.from_bytes(raw[idx:idx + 2], "little")
                    events.append((0, code_unit, KEYEVENTF_UNICODE))
                    events.append((0, code_unit, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP))
                self._win32_send_inputs(events)
                return ActionResult(True, "Typed char.")
            except Exception as exc:
                return ActionResult(False, f"Win32 SendInput unicode failed: {exc}")

        return ActionResult(False, "Win32 SendInput unavailable off Windows.")

    def release_modifiers(self) -> ActionResult:
        if sys.platform == "win32":
            try:
                KEYEVENTF_EXTENDEDKEY = 0x0001
                KEYEVENTF_KEYUP = 0x0002
                mod_vks = [
                    (0x10, 0), (0xA0, 0), (0xA1, 0),
                    (0x11, 0), (0xA2, 0), (0xA3, KEYEVENTF_EXTENDEDKEY),
                    (0x12, 0), (0xA4, 0), (0xA5, KEYEVENTF_EXTENDEDKEY),
                    (0x5B, KEYEVENTF_EXTENDEDKEY), (0x5C, KEYEVENTF_EXTENDEDKEY),
                ]
                events = [(vk, 0, flags | KEYEVENTF_KEYUP) for vk, flags in mod_vks]
                self._win32_send_inputs(events)
                return ActionResult(True, "Released Windows modifier keys.")
            except Exception as exc:
                return ActionResult(False, f"release_modifiers failed: {exc}")
        return ActionResult(True, "Modifiers released.")

    def open_file_default(self, path: str | Path) -> ActionResult:
        p = Path(path).expanduser().resolve()
        if not p.exists():
            return ActionResult(False, f"File not found: {p}")
        if sys.platform == "win32" and self._startfile(str(p)):
            return ActionResult(True, f"Opened {p.name}.")
        return ActionResult(False, f"Could not open {p.name} on Windows.")

    def reveal_in_folder(self, path: str | Path) -> ActionResult:
        p = Path(path).expanduser().resolve()
        explorer = shutil.which("explorer") or "explorer.exe"
        try:
            if p.is_file():
                subprocess.Popen([explorer, f"/select,{p}"])
                return ActionResult(True, f"Revealed {p.name} in File Explorer.")
            target_dir = p if p.is_dir() else p.parent
            subprocess.Popen([explorer, str(target_dir)])
            return ActionResult(True, f"Opened {target_dir} in File Explorer.")
        except Exception as exc:
            return ActionResult(False, f"Failed revealing in Explorer: {exc}")
