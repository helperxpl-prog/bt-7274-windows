"""
core/platform/base.py — Cross-Platform OS Abstraction Layer contract.

All OS-specific behaviors (app launching, active window/process discovery,
clipboard & text selection, Do-Not-Disturb, media playback, volume/brightness,
power profiles, notifications, screen capture, system telemetry, autostart,
desktop shortcuts, and keyboard/input automation) are routed through a
`PlatformAdapter` implementation selected at runtime (`linux` or `windows`,
with a safe fallback adapter for macOS/other POSIX).
"""
from __future__ import annotations

import io
import os
import shutil
import subprocess
import time
import webbrowser
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

import psutil


@dataclass
class ActionResult:
    ok: bool
    message: str
    detail: str = ""
    data: Any = None

    def __bool__(self) -> bool:
        return bool(self.ok)


@dataclass
class ActiveWindowInfo:
    title: str = ""
    app_name: str = ""
    class_name: str = ""
    pid: int = 0
    window_id: str = ""

    @property
    def display_label(self) -> str:
        app = (self.app_name or self.class_name or "").strip()
        title = (self.title or "").strip()
        if app and title and app.lower() not in title.lower():
            return f"{app} — {title}"
        return title or app or "Desktop"


@dataclass
class ProcessInfo:
    pid: int
    name: str
    cpu_percent: float = 0.0
    memory_percent: float = 0.0
    memory_mb: float = 0.0


@dataclass
class SystemStats:
    cpu_percent: float = 0.0
    ram_percent: float = 0.0
    ram_used_gb: float = 0.0
    ram_total_gb: float = 0.0
    battery_percent: Optional[float] = None
    battery_plugged: Optional[bool] = None
    cpu_temp_c: Optional[float] = None
    gpu_percent: Optional[float] = None
    gpu_temp_c: Optional[float] = None
    gpu_mem_used_mb: Optional[float] = None
    gpu_mem_total_mb: Optional[float] = None
    uptime_seconds: float = 0.0
    process_count: int = 0
    net_mb_s: float = 0.0
    top_processes: list[ProcessInfo] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        h = int(self.uptime_seconds // 3600)
        m = int((self.uptime_seconds % 3600) // 60)
        return {
            "cpu_percent": round(self.cpu_percent, 1),
            "ram_percent": round(self.ram_percent, 1),
            "ram_used_gb": round(self.ram_used_gb, 1),
            "ram_total_gb": round(self.ram_total_gb, 1),
            "battery_percent": round(self.battery_percent, 1) if self.battery_percent is not None else None,
            "battery_plugged": self.battery_plugged,
            "cpu_temp_c": round(self.cpu_temp_c, 1) if self.cpu_temp_c is not None else None,
            "gpu_percent": round(self.gpu_percent, 1) if self.gpu_percent is not None else None,
            "gpu_temp_c": round(self.gpu_temp_c, 1) if self.gpu_temp_c is not None else None,
            "uptime": f"{h}h {m}m",
            "process_count": self.process_count,
            "net_mb_s": round(self.net_mb_s, 2),
        }


# Canonical cross-platform app alias mapping
APP_ALIASES: dict[str, dict[str, str]] = {
    "chrome":             {"windows": "chrome",             "linux": "google-chrome",    "darwin": "Google Chrome"},
    "google chrome":      {"windows": "chrome",             "linux": "google-chrome",    "darwin": "Google Chrome"},
    "firefox":            {"windows": "firefox",            "linux": "firefox",          "darwin": "Firefox"},
    "edge":               {"windows": "msedge",             "linux": "microsoft-edge",   "darwin": "Microsoft Edge"},
    "brave":              {"windows": "brave",              "linux": "brave-browser",    "darwin": "Brave Browser"},
    "zen":                {"windows": "zen",                "linux": "zen-browser",      "darwin": "zen"},
    "zen browser":        {"windows": "zen",                "linux": "zen-browser",      "darwin": "zen"},
    "opera":              {"windows": "opera",              "linux": "opera",            "darwin": "Opera"},
    "browser":            {"windows": "msedge",             "linux": "firefox",          "darwin": "Safari"},
    "whatsapp":           {"windows": "WhatsApp",           "linux": "whatsapp",         "darwin": "WhatsApp"},
    "telegram":           {"windows": "Telegram",           "linux": "telegram",         "darwin": "Telegram"},
    "discord":            {"windows": "Discord",            "linux": "vesktop",          "darwin": "Discord"},
    "vesktop":            {"windows": "Discord",            "linux": "vesktop",          "darwin": "Discord"},
    "slack":              {"windows": "Slack",              "linux": "slack",            "darwin": "Slack"},
    "zoom":               {"windows": "Zoom",               "linux": "zoom",             "darwin": "zoom.us"},
    "teams":              {"windows": "ms-teams:",          "linux": "teams",            "darwin": "Microsoft Teams"},
    "signal":             {"windows": "Signal",             "linux": "signal-desktop",   "darwin": "Signal"},
    "spotify":            {"windows": "Spotify",            "linux": "spotify",          "darwin": "Spotify"},
    "vlc":                {"windows": "vlc",                "linux": "vlc",              "darwin": "VLC"},
    "vscode":             {"windows": "code",               "linux": "code",             "darwin": "Visual Studio Code"},
    "visual studio code": {"windows": "code",               "linux": "code",             "darwin": "Visual Studio Code"},
    "code":               {"windows": "code",               "linux": "code",             "darwin": "Visual Studio Code"},
    "terminal":           {"windows": "wt",                 "linux": "konsole",          "darwin": "Terminal"},
    "konsole":            {"windows": "wt",                 "linux": "konsole",          "darwin": "Terminal"},
    "cmd":                {"windows": "cmd.exe",            "linux": "bash",             "darwin": "Terminal"},
    "powershell":         {"windows": "powershell.exe",     "linux": "pwsh",             "darwin": "Terminal"},
    "postman":            {"windows": "Postman",            "linux": "postman",          "darwin": "Postman"},
    "figma":              {"windows": "Figma",              "linux": "figma",            "darwin": "Figma"},
    "blender":            {"windows": "blender",            "linux": "blender",          "darwin": "Blender"},
    "word":               {"windows": "winword",            "linux": "libreoffice --writer", "darwin": "Microsoft Word"},
    "excel":              {"windows": "excel",              "linux": "libreoffice --calc",   "darwin": "Microsoft Excel"},
    "powerpoint":         {"windows": "powerpnt",           "linux": "libreoffice --impress", "darwin": "Microsoft PowerPoint"},
    "libreoffice":        {"windows": "soffice",            "linux": "libreoffice",      "darwin": "LibreOffice"},
    "notepad":            {"windows": "notepad.exe",        "linux": "kate",             "darwin": "TextEdit"},
    "textedit":           {"windows": "notepad.exe",        "linux": "gedit",            "darwin": "TextEdit"},
    "explorer":           {"windows": "explorer.exe",       "linux": "dolphin",          "darwin": "Finder"},
    "file explorer":      {"windows": "explorer.exe",       "linux": "dolphin",          "darwin": "Finder"},
    "files":              {"windows": "explorer.exe",       "linux": "dolphin",          "darwin": "Finder"},
    "dolphin":            {"windows": "explorer.exe",       "linux": "dolphin",          "darwin": "Finder"},
    "task manager":       {"windows": "taskmgr.exe",        "linux": "plasma-systemmonitor", "darwin": "Activity Monitor"},
    "system monitor":     {"windows": "taskmgr.exe",        "linux": "plasma-systemmonitor", "darwin": "Activity Monitor"},
    "monitor":            {"windows": "taskmgr.exe",        "linux": "plasma-systemmonitor", "darwin": "Activity Monitor"},
    "settings":           {"windows": "ms-settings:",       "linux": "systemsettings",   "darwin": "System Settings"},
    "system settings":    {"windows": "ms-settings:",       "linux": "systemsettings",   "darwin": "System Settings"},
    "calculator":         {"windows": "calc.exe",           "linux": "kcalc",            "darwin": "Calculator"},
    "notion":             {"windows": "Notion",             "linux": "notion",           "darwin": "Notion"},
    "obsidian":           {"windows": "Obsidian",           "linux": "obsidian",         "darwin": "Obsidian"},
    "steam":              {"windows": "steam",              "linux": "steam",            "darwin": "Steam"},
}


def compress_image_bytes(
    img_bytes: bytes,
    source_format: str = "PNG",
    max_w: int = 1920,
    max_h: int = 1080,
    jpeg_quality: int = 85,
) -> tuple[bytes, str]:
    """Compress raw image bytes to JPEG for efficient multimodal transport."""
    try:
        import PIL.Image

        img = PIL.Image.open(io.BytesIO(img_bytes)).convert("RGB")
        img.thumbnail((max_w, max_h), PIL.Image.BILINEAR)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=jpeg_quality, optimize=False)
        return buf.getvalue(), "image/jpeg"
    except Exception:
        return img_bytes, f"image/{source_format.lower()}"


def prune_capture_files(captures_dir: Path, keep_max: int = 10) -> int:
    """Keep only the newest `keep_max` temporary capture files in `captures_dir`."""
    try:
        if not captures_dir.exists():
            return 0
        files = sorted(
            (p for p in captures_dir.iterdir() if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp")),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        removed = 0
        for stale in files[max(1, int(keep_max)):]:
            try:
                stale.unlink(missing_ok=True)
                removed += 1
            except OSError:
                pass
        return removed
    except Exception:
        return 0


class PlatformAdapter(ABC):
    """Unified OS abstraction interface for BT-7274."""

    os_name: str = "unknown"

    def normalize_app_name(self, raw: str) -> str:
        key = (raw or "").strip().lower()
        if key in APP_ALIASES:
            return APP_ALIASES[key].get(self.os_name, raw)
        for alias_key, os_map in APP_ALIASES.items():
            if len(alias_key) >= 4 and (alias_key == key or alias_key in key):
                return os_map.get(self.os_name, raw)
        return raw

    def open_url(self, url: str) -> ActionResult:
        target = (url or "").strip()
        if not target:
            return ActionResult(False, "Empty URL.")
        if not target.startswith(("http://", "https://", "file://")):
            target = f"https://{target}"
        try:
            webbrowser.open(target)
            return ActionResult(True, f"Opened URL {target} in default browser.")
        except Exception as exc:
            return ActionResult(False, f"Failed to open URL {target}: {exc}")

    def launch_app_group(self, apps: list[str]) -> list[ActionResult]:
        results: list[ActionResult] = []
        for app in apps:
            name = (app or "").strip()
            if not name:
                continue
            if name.startswith(("http://", "https://")):
                results.append(self.open_url(name))
            else:
                results.append(self.launch_app(name, confirm_enter=True))
        return results

    def collect_base_stats(self, include_processes: bool = False) -> SystemStats:
        """Collect OS-agnostic base metrics via psutil without blocking UI."""
        cpu = psutil.cpu_percent(interval=None)
        vm = psutil.virtual_memory()
        bat_pct: Optional[float] = None
        bat_plug: Optional[bool] = None
        try:
            bat = psutil.sensors_battery()
            if bat is not None:
                bat_pct = float(bat.percent)
                bat_plug = bool(bat.power_plugged)
        except Exception:
            pass

        uptime_secs = 0.0
        try:
            uptime_secs = max(0.0, time.time() - psutil.boot_time())
        except Exception:
            pass

        proc_count = 0
        try:
            proc_count = len(psutil.pids())
        except Exception:
            pass

        top_procs: list[ProcessInfo] = []
        if include_processes:
            try:
                own_pid = os.getpid()
                for proc in psutil.process_iter(["pid", "name", "cpu_percent", "memory_percent", "memory_info"]):
                    info = proc.info
                    pid = int(info.get("pid") or 0)
                    if pid <= 0 or pid == own_pid:
                        continue
                    pname = str(info.get("name") or "")
                    if pname.lower() in ("system idle process", "idle", "system", ""):
                        continue
                    cpu_p = float(info.get("cpu_percent") or 0.0)
                    mem_p = float(info.get("memory_percent") or 0.0)
                    mem_info = info.get("memory_info")
                    mem_mb = (mem_info.rss / (1024 * 1024)) if mem_info else 0.0
                    if cpu_p >= 5.0 or mem_p >= 5.0:
                        top_procs.append(
                            ProcessInfo(
                                pid=pid,
                                name=pname,
                                cpu_percent=cpu_p,
                                memory_percent=mem_p,
                                memory_mb=mem_mb,
                            )
                        )
                top_procs.sort(key=lambda p: (p.cpu_percent, p.memory_percent), reverse=True)
                top_procs = top_procs[:8]
            except Exception:
                pass

        return SystemStats(
            cpu_percent=float(cpu),
            ram_percent=float(vm.percent),
            ram_used_gb=vm.used / (1024 ** 3),
            ram_total_gb=vm.total / (1024 ** 3),
            battery_percent=bat_pct,
            battery_plugged=bat_plug,
            uptime_seconds=uptime_secs,
            process_count=proc_count,
            top_processes=top_procs,
        )

    def _capture_mss(
        self,
        bbox: Optional[tuple[int, int, int, int]] = None,
        monitor_at_point: Optional[tuple[int, int]] = None,
    ) -> tuple[bytes, str]:
        """Cross-platform multi-monitor screen capture fallback using mss."""
        import mss
        import mss.tools

        with mss.mss() as sct:
            if bbox is not None:
                left, top, width, height = bbox
                region = {
                    "left": int(left),
                    "top": int(top),
                    "width": max(1, int(width)),
                    "height": max(1, int(height)),
                }
                shot = sct.grab(region)
            else:
                monitors = sct.monitors
                target = monitors[1] if len(monitors) > 1 else monitors[0]
                if monitor_at_point is not None and len(monitors) > 1:
                    px, py = int(monitor_at_point[0]), int(monitor_at_point[1])
                    for mon in monitors[1:]:
                        ml = int(mon.get("left", 0))
                        mt = int(mon.get("top", 0))
                        mw = int(mon.get("width", 0))
                        mh = int(mon.get("height", 0))
                        if ml <= px < ml + mw and mt <= py < mt + mh:
                            target = mon
                            break
                shot = sct.grab(target)
            png = mss.tools.to_png(shot.rgb, shot.size)
        return compress_image_bytes(png, "PNG")

    def set_window_exclude_from_capture(self, window_handle: int, exclude: bool = True) -> bool:
        """Exclude app window from OS screen capture buffers where supported (e.g. Win32 WDA)."""
        return False

    def capabilities(self) -> dict[str, bool]:
        """Report detected capability availability for health diagnostics."""
        return {"telemetry": True}

    # ── Smart Terminal & Live Character Input Defaults ────────────────────────

    def detect_terminals(self) -> list[dict[str, str]]:
        """Return detected native terminals ordered by platform priority."""
        return []

    def get_typing_diagnostics(self) -> dict[str, Any]:
        """Inspect native OS character-by-character input injection readiness."""
        return {
            "ready": False,
            "backend": "none",
            "message": f"No live character injection backend detected for {self.os_name}.",
            "setup_hint": "",
        }

    def launch_terminal(
        self,
        working_dir: Optional[str] = None,
        preferred: str = "",
        shell: str = "",
        title: str = "BT-7274 // Ops Terminal",
    ) -> ActionResult:
        """Open a visible native OS terminal window cleanly."""
        return ActionResult(False, f"launch_terminal not implemented for {self.os_name}.")

    def focus_terminal(
        self,
        target_title: str = "",
        preferred: str = "",
    ) -> ActionResult:
        """Focus an existing native terminal window matching title or terminal class."""
        return ActionResult(False, f"focus_terminal not implemented for {self.os_name}.")

    def type_char(self, ch: str) -> ActionResult:
        """Type a single character natively via OS keyboard events (never touches clipboard)."""
        if not ch:
            return ActionResult(True, "No-op.")
        if ch in ("\n", "\r"):
            return self.send_keys("enter")
        if ch == "\t":
            return self.send_keys("tab")
        return self.type_text(ch)

    def release_modifiers(self) -> ActionResult:
        """Release any stuck modifier keys immediately (emergency kill switch)."""
        return ActionResult(True, "Modifiers released.")

    def open_file_default(self, path: str | Path) -> ActionResult:
        """Open a file with the OS default application (Explorer/Finder/XDG/KDE)."""
        return ActionResult(False, f"open_file_default not implemented for {self.os_name}.")

    def reveal_in_folder(self, path: str | Path) -> ActionResult:
        """Reveal/highlight a file in the OS file manager (Dolphin/Explorer/Finder)."""
        return ActionResult(False, f"reveal_in_folder not implemented for {self.os_name}.")

    @abstractmethod
    def launch_app(self, app_name: str, confirm_enter: bool = True) -> ActionResult:
        ...

    @abstractmethod
    def close_app(self, app_name: str) -> ActionResult:
        ...

    @abstractmethod
    def focus_app(self, app_name: str) -> ActionResult:
        ...

    @abstractmethod
    def get_active_window(self) -> ActiveWindowInfo:
        ...

    @abstractmethod
    def list_windows(self) -> list[ActiveWindowInfo]:
        ...

    @abstractmethod
    def window_action(self, action: str, target: str = "") -> ActionResult:
        ...

    @abstractmethod
    def get_clipboard_text(self) -> str:
        ...

    @abstractmethod
    def set_clipboard_text(self, text: str) -> bool:
        ...

    @abstractmethod
    def get_selected_text(self, fallback_to_clipboard: bool = True) -> str:
        ...

    @abstractmethod
    def set_dnd(self, enabled: bool) -> ActionResult:
        ...

    @abstractmethod
    def get_dnd(self) -> Optional[bool]:
        ...

    @abstractmethod
    def media_control(
        self,
        command: str,
        seconds: int = 10,
        value: str = "",
        player: str = "",
        ignore_player: str = "",
        all_players: bool = False,
    ) -> ActionResult:
        ...

    @abstractmethod
    def volume_control(self, action: str, value: str = "") -> ActionResult:
        ...

    @abstractmethod
    def mic_mute(self, state: str = "toggle") -> ActionResult:
        ...

    @abstractmethod
    def brightness_control(self, action: str, value: Optional[int] = None) -> ActionResult:
        ...

    @abstractmethod
    def power_profile(self, mode: str) -> ActionResult:
        ...

    @abstractmethod
    def wifi_toggle(self, enabled: bool) -> ActionResult:
        ...

    @abstractmethod
    def bluetooth_toggle(self, enabled: bool) -> ActionResult:
        ...

    @abstractmethod
    def lock_screen(self) -> ActionResult:
        ...

    @abstractmethod
    def sleep_system(self) -> ActionResult:
        ...

    @abstractmethod
    def send_notification(self, title: str, message: str, urgency: str = "normal") -> bool:
        ...

    @abstractmethod
    def capture_screen(
        self,
        mode: str = "fullscreen",
        out_path: Optional[Path] = None,
    ) -> tuple[bytes, str]:
        ...

    @abstractmethod
    def get_system_stats(self, include_processes: bool = False) -> SystemStats:
        ...

    @abstractmethod
    def get_desktop_dir(self) -> Path:
        ...

    @abstractmethod
    def create_desktop_shortcut(self, script_path: Path, icon_path: Optional[Path] = None) -> ActionResult:
        ...

    @abstractmethod
    def is_autostart_enabled(self) -> bool:
        ...

    @abstractmethod
    def set_autostart(self, enabled: bool, script_path: Path, assistant_name: str = "BT-7274") -> ActionResult:
        ...

    @abstractmethod
    def send_keys(self, *keys: str) -> ActionResult:
        ...

    @abstractmethod
    def type_text(self, text: str) -> ActionResult:
        ...
