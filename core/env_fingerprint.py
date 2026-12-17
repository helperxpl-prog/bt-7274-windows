"""
core/env_fingerprint.py — Cross-platform Live System & Environment Fingerprinting.

Collects structured OS, distro, display server, desktop environment, shell,
package-manager, terminal, typing-backend, and working-directory metadata so the
Terminal & Error-Fixing Agent never guesses commands blindly across Linux,
Windows, and macOS. Also pulls active window/clipboard/terminal error context.
"""
from __future__ import annotations

import os
import platform as std_platform
import shutil
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional

_CACHE_LOCK = threading.Lock()
_CACHED_FP: Optional["EnvironmentFingerprint"] = None
_CACHED_AT: float = 0.0
_CACHE_TTL_SECONDS = 30.0


@dataclass
class EnvironmentFingerprint:
    os_name: str = ""             # linux | windows | darwin
    os_version: str = ""
    arch: str = ""
    distro: str = ""
    distro_id: str = ""
    display_server: str = ""      # Wayland | X11 | Win32 | Quartz | Unknown
    desktop_env: str = ""         # KDE | GNOME | Win32 | Aqua | ...
    default_shell: str = ""
    available_shells: list[str] = field(default_factory=list)
    package_managers: list[str] = field(default_factory=list)
    installed_terminals: list[str] = field(default_factory=list)
    typing_backend: str = ""
    typing_ready: bool = False
    typing_diagnostic: str = ""
    cwd: str = ""
    home_dir: str = ""
    python_exe: str = ""
    venv_active: bool = False
    captured_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _read_linux_os_release() -> tuple[str, str]:
    """Parse /etc/os-release into (pretty_name, id)."""
    os_rel = Path("/etc/os-release")
    if not os_rel.exists():
        return "", ""
    pretty = ""
    did = ""
    try:
        for line in os_rel.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or "=" not in line or line.startswith("#"):
                continue
            k, v = line.split("=", 1)
            v = v.strip().strip('"').strip("'")
            if k == "PRETTY_NAME":
                pretty = v
            elif k == "ID":
                did = v.lower()
    except Exception:
        pass
    return pretty, did


def _detect_display_and_de(os_name: str) -> tuple[str, str]:
    if os_name == "windows":
        return "Win32", "Windows Explorer"
    if os_name == "darwin":
        return "Quartz", "macOS Aqua"

    sess = (os.environ.get("XDG_SESSION_TYPE") or "").strip().lower()
    if sess == "wayland" or os.environ.get("WAYLAND_DISPLAY"):
        display = "Wayland"
    elif sess == "x11" or os.environ.get("DISPLAY"):
        display = "X11"
    else:
        display = "Headless/TTY"

    de_raw = (
        os.environ.get("XDG_CURRENT_DESKTOP")
        or os.environ.get("DESKTOP_SESSION")
        or ""
    ).strip()
    if not de_raw and os.environ.get("KDE_FULL_SESSION"):
        de_raw = "KDE"
    return display, de_raw or "Unknown"


def _detect_shells(os_name: str) -> tuple[str, list[str]]:
    if os_name == "windows":
        candidates = ["pwsh", "powershell", "cmd"]
        available = [c for c in candidates if shutil.which(c) or shutil.which(f"{c}.exe")]
        if shutil.which("pwsh") or shutil.which("pwsh.exe"):
            default_sh = "pwsh"
        elif shutil.which("powershell") or shutil.which("powershell.exe"):
            default_sh = "powershell"
        else:
            default_sh = Path(os.environ.get("COMSPEC", "cmd.exe")).stem or "cmd"
        return default_sh, available

    candidates = ["zsh", "bash", "fish", "pwsh", "sh"]
    available = [c for c in candidates if shutil.which(c)]
    env_shell = Path(os.environ.get("SHELL", "")).name if os.environ.get("SHELL") else ""
    if env_shell and env_shell not in available and shutil.which(env_shell):
        available.insert(0, env_shell)
    default_sh = env_shell or ("zsh" if os_name == "darwin" and "zsh" in available else (available[0] if available else "sh"))
    return default_sh, available


def _detect_package_managers(os_name: str) -> list[str]:
    if os_name == "windows":
        cands = ("winget", "choco", "scoop", "pip", "npm", "uv")
    elif os_name == "darwin":
        cands = ("brew", "port", "mas", "pip", "pip3", "npm", "uv")
    else:
        cands = ("pacman", "yay", "paru", "apt", "apt-get", "dnf", "zypper", "apk", "flatpak", "snap", "pip", "npm", "uv")
    found: list[str] = []
    for c in cands:
        if shutil.which(c):
            found.append(c)
    return found


def _probe_platform_terminals_and_typing() -> tuple[list[str], str, bool, str]:
    try:
        from core.platform import get_platform_adapter
        adapter = get_platform_adapter()
        terms: list[str] = []
        if hasattr(adapter, "detect_terminals"):
            terms = [t.get("id", "") for t in adapter.detect_terminals() if t.get("id")]
        if hasattr(adapter, "get_typing_diagnostics"):
            diag = adapter.get_typing_diagnostics()
            return (
                terms,
                str(diag.get("backend") or "unknown"),
                bool(diag.get("ready", False)),
                str(diag.get("message") or ""),
            )
    except Exception as exc:
        return [], "unknown", False, f"Typing diagnostics error: {exc}"
    return [], "unknown", False, "Platform adapter unavailable"


def collect_env_fingerprint(
    refresh: bool = False,
    cwd: Optional[str] = None,
) -> EnvironmentFingerprint:
    """Collect (or return cached) cross-platform environment fingerprint."""
    global _CACHED_FP, _CACHED_AT
    now = time.monotonic()
    resolved_cwd = str(Path(cwd).expanduser()) if cwd else os.getcwd()

    if not refresh and cwd is None:
        with _CACHE_LOCK:
            if _CACHED_FP is not None and (now - _CACHED_AT) < _CACHE_TTL_SECONDS:
                return _CACHED_FP

    sys_name = std_platform.system().lower()
    if sys_name == "windows" or sys.platform == "win32":
        os_name = "windows"
    elif sys_name == "darwin" or sys.platform == "darwin":
        os_name = "darwin"
    else:
        os_name = "linux"

    os_ver = f"{std_platform.system()} {std_platform.release()}".strip()
    distro, distro_id = _read_linux_os_release() if os_name == "linux" else (os_ver, os_name)
    display_server, desktop_env = _detect_display_and_de(os_name)
    default_shell, available_shells = _detect_shells(os_name)
    pkg_mgrs = _detect_package_managers(os_name)
    terms, typing_backend, typing_ready, typing_diag = _probe_platform_terminals_and_typing()

    venv_active = bool(os.environ.get("VIRTUAL_ENV") or os.environ.get("CONDA_PREFIX") or (sys.prefix != sys.base_prefix))
    fp = EnvironmentFingerprint(
        os_name=os_name,
        os_version=os_ver,
        arch=std_platform.machine() or "unknown",
        distro=distro or os_ver,
        distro_id=distro_id or os_name,
        display_server=display_server,
        desktop_env=desktop_env,
        default_shell=default_shell,
        available_shells=available_shells,
        package_managers=pkg_mgrs,
        installed_terminals=terms,
        typing_backend=typing_backend,
        typing_ready=typing_ready,
        typing_diagnostic=typing_diag,
        cwd=resolved_cwd,
        home_dir=str(Path.home()),
        python_exe=sys.executable,
        venv_active=venv_active,
        captured_at=time.time(),
    )

    if cwd is None:
        with _CACHE_LOCK:
            _CACHED_FP = fp
            _CACHED_AT = now
    return fp


def pull_error_context(
    explicit_error: str = "",
    last_terminal_output: str = "",
    include_active_window: bool = True,
) -> dict[str, str]:
    """Gather available error text from user prompt, active window/selection, or recent output."""
    win_title = ""
    selected_or_clip = ""
    if include_active_window:
        try:
            from core.context_router import get_last_external_context
            cached = get_last_external_context()
            if isinstance(cached, dict):
                win_title = str(cached.get("display_label") or cached.get("title") or "").strip()
                selected_or_clip = str(cached.get("text") or "").strip()
        except Exception:
            pass
        if not selected_or_clip:
            try:
                from core.platform import get_platform_adapter
                adapter = get_platform_adapter()
                if not win_title:
                    win_title = adapter.get_active_window().display_label
                # Avoid reading huge clipboard dumps unless concise
                clip = adapter.get_selected_text(fallback_to_clipboard=True)
                if clip:
                    selected_or_clip = clip[:3500]
            except Exception:
                pass

    return {
        "explicit_error": (explicit_error or "").strip()[:4000],
        "active_window": win_title[:240],
        "selection_or_clipboard": selected_or_clip[:3500],
        "last_terminal_output": (last_terminal_output or "").strip()[:4000],
    }


def format_env_prompt(
    fp: Optional[EnvironmentFingerprint] = None,
    error_ctx: Optional[dict[str, str]] = None,
) -> str:
    """Format environment fingerprint + error context cleanly for AI system/task prompts."""
    info = fp or collect_env_fingerprint()
    lines = [
        "[LIVE SYSTEM ENVIRONMENT]",
        f"- OS: {info.os_name} ({info.os_version}, arch={info.arch})",
        f"- Distro / Build: {info.distro} (id={info.distro_id})",
        f"- Display Server / DE: {info.display_server} / {info.desktop_env}",
        f"- Active/Default Shell: {info.default_shell} (available: {', '.join(info.available_shells) or 'none'})",
        f"- Package Managers: {', '.join(info.package_managers) or 'none detected'}",
        f"- Installed Terminals: {', '.join(info.installed_terminals) or 'none detected'}",
        f"- Live-Typing Backend: {info.typing_backend} ({'READY' if info.typing_ready else 'UNAVAILABLE/BLOCKED'} — {info.typing_diagnostic})",
        f"- Current Working Directory: {info.cwd}",
    ]
    if error_ctx:
        if error_ctx.get("active_window"):
            lines.append(f"- Active Window Context: {error_ctx['active_window']}")
        if error_ctx.get("explicit_error"):
            lines.append(f"- Reported Error / Issue:\n{error_ctx['explicit_error']}")
        if error_ctx.get("last_terminal_output"):
            lines.append(f"- Recent Terminal Output:\n{error_ctx['last_terminal_output']}")
        if error_ctx.get("selection_or_clipboard"):
            lines.append(f"- Captured Selection/Clipboard:\n{error_ctx['selection_or_clipboard']}")
    return "\n".join(lines)
