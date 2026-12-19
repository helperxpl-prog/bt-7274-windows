"""
core/paths.py — Centralized Windows asset and user-data path resolution for BT-7274.

Read-only bundled assets (UI icons, prompts, 3D meshes, MediaPipe models,
static web dashboard files, default templates) are resolved via:
    resource_path(relative_path)
which checks `sys._MEIPASS` first (PyInstaller frozen builds) and falls back
to the project root (development mode).

All user-writable files (API keys, `.env`, settings, memory, logs, caches,
runtime certs/plugins) live under `%APPDATA%\\BT-7274\\` on Windows (created
automatically on first launch) so the application never fails with
`PermissionError` or `FileNotFoundError` when installed under Program Files.
"""
from __future__ import annotations

import json
import os
import platform
import shutil
import sys
from pathlib import Path


def get_project_root() -> Path:
    """Return the read-only bundle root (sys._MEIPASS when frozen, else repo root)."""
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass)
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def resource_path(relative_path: str | Path) -> Path:
    """
    Resolve a read-only bundled asset path.

    Checks `sys._MEIPASS` first when running as a PyInstaller frozen build,
    then falls back to the executable directory (if frozen) or project root
    (development mode).
    """
    rel_str = str(relative_path).replace("\\", "/").lstrip("/")
    rel = Path(rel_str)

    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidate = Path(meipass) / rel
            if candidate.exists():
                return candidate
        exe_candidate = Path(sys.executable).resolve().parent / rel
        if exe_candidate.exists():
            return exe_candidate
        if meipass:
            return Path(meipass) / rel
        return exe_candidate

    return Path(__file__).resolve().parent.parent / rel


def get_user_config_dir() -> Path:
    """Return the user-writable Windows config directory (`%APPDATA%\\BT-7274\\`)."""
    base = Path(os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming"))
    cfg_dir = base / "BT-7274"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    return cfg_dir


def get_user_data_dir() -> Path:
    """Return the user-writable Windows data directory (`%LOCALAPPDATA%\\BT-7274\\`)."""
    base = Path(
        os.environ.get("LOCALAPPDATA")
        or os.environ.get("APPDATA")
        or str(Path.home() / "AppData" / "Local")
    )
    data_dir = base / "BT-7274"
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


def get_api_keys_path() -> Path:
    return get_user_config_dir() / "api_keys.json"


def get_secrets_path() -> Path:
    return get_user_config_dir() / "secrets.enc"


def get_keystore_path() -> Path:
    return get_user_config_dir() / ".keystore"


def get_env_path() -> Path:
    return get_user_config_dir() / ".env"


def get_memory_dir() -> Path:
    d = get_user_config_dir() / "memory"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_memory_path() -> Path:
    return get_memory_dir() / "long_term.json"


def get_memory_db_path() -> Path:
    """Windows persistent SQLite memory database path (`%APPDATA%\\BT-7274\\memory.db`)."""
    base = Path(os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming"))
    d = base / "BT-7274"
    d.mkdir(parents=True, exist_ok=True)
    return d / "memory.db"


def get_captures_dir() -> Path:
    """Return rolling temporary capture directory under user data dir."""
    d = get_user_data_dir() / "captures"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_logs_dir() -> Path:
    d = get_user_config_dir() / "logs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_cache_dir() -> Path:
    d = get_user_config_dir() / "cache"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_plugins_dir() -> Path:
    d = get_user_config_dir() / "plugins"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_certs_dir() -> Path:
    d = get_user_config_dir() / "certs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_sounds_dir() -> Path:
    return resource_path("config/sounds")


def get_voices_dir() -> Path:
    d = get_user_data_dir() / "voices"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_reminders_dir() -> Path:
    d = get_user_data_dir() / "reminders"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_backups_dir() -> Path:
    """Return the Windows backups directory (`%APPDATA%\\BT-7274\\backups\\`)."""
    d = get_user_config_dir() / "backups"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_default_workspace_dir() -> Path:
    """Default folder for created documents/projects when no directory is specified."""
    docs = Path.home() / "Documents"
    desk = Path.home() / "Desktop"
    base = docs if docs.is_dir() else (desk if desk.is_dir() else Path.home())
    out = base / "BT-7274"
    out.mkdir(parents=True, exist_ok=True)
    return out


def enforce_private_file_permissions(path: Path) -> None:
    """No-op permission helper on Windows (ACL-managed %APPDATA%)."""
    return None


def _load_dotenv_file(env_path: Path) -> None:
    """Parse key=value pairs from a .env file into os.environ without overwriting."""
    if not env_path.exists():
        return
    try:
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and val and key not in os.environ:
                os.environ[key] = val
    except Exception:
        pass


_INITIALIZED = False


def ensure_user_config_initialized() -> None:
    """
    Ensure `%APPDATA%\\BT-7274\\` and default config templates exist on first launch.
    Safe and idempotent; never raises.
    """
    global _INITIALIZED
    if _INITIALIZED:
        return
    _INITIALIZED = True

    try:
        cfg_dir = get_user_config_dir()
        get_logs_dir()
        get_cache_dir()
        get_memory_dir()
        get_plugins_dir()

        # 1. Seed .env template if missing, then load it
        env_path = get_env_path()
        if not env_path.exists():
            env_path.write_text(
                "# BT-7274 User Environment Configuration\n"
                "# You can optionally set GEMINI_API_KEY here or in the BT-7274 Setup UI.\n"
                "# GEMINI_API_KEY=\n",
                encoding="utf-8",
            )
        _load_dotenv_file(env_path)

        # 2. Seed api_keys.json if missing
        api_keys_path = get_api_keys_path()
        if not api_keys_path.exists():
            # In dev mode, migrate existing repo config/api_keys.json if it has a key
            dev_cfg = Path(__file__).resolve().parent.parent / "config" / "api_keys.json"
            if not getattr(sys, "frozen", False) and dev_cfg.exists():
                try:
                    shutil.copy2(dev_cfg, api_keys_path)
                except Exception:
                    pass

            if not api_keys_path.exists():
                example_cfg = resource_path("config/api_keys.example.json")
                data: dict = {}
                if example_cfg.exists():
                    try:
                        data = json.loads(example_cfg.read_text(encoding="utf-8"))
                    except Exception:
                        data = {}
                data.setdefault("gemini_api_key", "")
                data["os_system"] = platform.system() or "Windows"
                data.setdefault("assistant_name", "BT-7274")
                data.setdefault("user_name", "Pilot")
                data.setdefault("voice_name", "Charon")
                data.setdefault("hud_style", "face")
                api_keys_path.write_text(json.dumps(data, indent=4), encoding="utf-8")
                enforce_private_file_permissions(api_keys_path)

        # 3. Seed long_term.json from base template if missing
        mem_path = get_memory_path()
        if not mem_path.exists():
            dev_mem = Path(__file__).resolve().parent.parent / "memory" / "long_term.json"
            if not getattr(sys, "frozen", False) and dev_mem.exists():
                try:
                    shutil.copy2(dev_mem, mem_path)
                except Exception:
                    pass
            if not mem_path.exists():
                base_mem = resource_path("memory/long_term.base.json")
                if base_mem.exists():
                    try:
                        shutil.copy2(base_mem, mem_path)
                    except Exception:
                        pass
    except Exception as e:
        print(f"[INFO] User config initialization notice: {e}")


def check_optional_integrations() -> dict[str, bool]:
    """Probe optional Windows COM/WMI/audio hardware and system utilities."""
    status: dict[str, bool] = {}
    for mod in ("pycaw", "comtypes", "win32api", "wmi"):
        try:
            __import__(mod)
            status[mod] = True
        except Exception:
            status[mod] = False
    status["piper"] = bool(shutil.which("piper") or shutil.which("piper.exe"))
    try:
        import sounddevice as sd
        devs = sd.query_devices()
        status["microphone"] = any(d.get("max_input_channels", 0) > 0 for d in devs)
    except Exception:
        status["microphone"] = False
    return status
