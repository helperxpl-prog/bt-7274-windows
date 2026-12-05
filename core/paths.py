"""
core/paths.py — Centralized asset, .env, and user-data path resolution for BT-7274 (Windows).

Read-only bundled assets (UI icons, prompts, 3D meshes, MediaPipe models,
static web dashboard files, default templates) are resolved via `resource_path(relative_path)`
which checks `sys._MEIPASS` first (PyInstaller frozen builds), then `Path(sys.executable).parent`,
and falls back to the repository root in development mode.
"""
from __future__ import annotations

import os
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
    """Resolve a read-only bundled asset path across dev mode and PyInstaller."""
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
    """Return the per-user writable BT-7274 data directory (%APPDATA%\\BT-7274 on Windows)."""
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming")))
        cfg_dir = base / "BT-7274"
    elif sys.platform == "darwin":
        cfg_dir = Path.home() / "Library" / "Application Support" / "BT-7274"
    else:
        cfg_dir = Path.home() / ".config" / "bt-7274"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    return cfg_dir


def get_env_path() -> Path:
    return get_user_config_dir() / ".env"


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
    """Load .env from user config, executable directory, _MEIPASS, and cwd. Idempotent."""
    global _INITIALIZED
    if _INITIALIZED:
        return
    _INITIALIZED = True

    try:
        user_env = get_env_path()
        if not user_env.exists():
            user_env.write_text(
                "# BT-7274 User Environment Configuration\n"
                "# You can set GEMINI_API_KEY, LLM_URL, LLM_MODEL, LLM_PROVIDER here.\n"
                "# GEMINI_API_KEY=\n",
                encoding="utf-8",
            )

        candidates: list[Path] = [user_env]
        if getattr(sys, "frozen", False):
            exe_dir = Path(sys.executable).resolve().parent
            candidates.append(exe_dir / ".env")
            meipass = getattr(sys, "_MEIPASS", None)
            if meipass:
                candidates.append(Path(meipass) / ".env")
        else:
            candidates.append(Path(__file__).resolve().parent.parent / ".env")
        candidates.append(Path.cwd() / ".env")

        seen: set[Path] = set()
        for c in candidates:
            resolved = c.resolve()
            if resolved not in seen:
                seen.add(resolved)
                _load_dotenv_file(resolved)
    except Exception as e:
        print(f"[INFO] User config initialization notice: {e}")
