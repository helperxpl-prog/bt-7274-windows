#!/usr/bin/env python3
"""
BT-7274 Windows Standalone Build Script
Compiles BT-7274 into a standalone Windows executable distribution without bundling secrets,
.venv, or cache directories, and without leaving raw .py source files exposed.

Usage:
    python build_windows.py [--compiler nuitka|pyinstaller] [--clean]
"""

from __future__ import annotations

import argparse
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent
BUILD_DIR = ROOT_DIR / "build"
DIST_DIR = ROOT_DIR / "dist"
APP_NAME = "BT-7274"
APP_DIST = DIST_DIR / APP_NAME
ICON_PATH = ROOT_DIR / "config" / "bt-7274.ico"


def log(msg: str):
    print(f"[Build] {msg}", flush=True)


def clean_build_artifacts():
    log("Cleaning previous build artifacts...")
    for d in (BUILD_DIR, DIST_DIR):
        if d.exists():
            shutil.rmtree(d, ignore_errors=True)
    for p in ROOT_DIR.glob("*.spec"):
        try:
            p.unlink()
        except OSError:
            pass


def stage_non_secret_assets(target_dir: Path):
    """
    Copies required data assets (prompts, static html, icons, models) to the distribution
    folder while strictly excluding secrets (api_keys.json), .venv, and cache files.
    """
    log("Staging non-secret application assets...")

    # 1. Config directory
    dist_config = target_dir / "config"
    dist_config.mkdir(parents=True, exist_ok=True)

    src_config = ROOT_DIR / "config"
    for item in src_config.iterdir():
        if item.name in ("api_keys.json", "secrets.enc", ".keystore", "__pycache__"):
            continue
        if item.is_file():
            shutil.copy2(item, dist_config / item.name)

    # Bundled tactile HUD sound cues
    src_sounds = src_config / "sounds"
    if src_sounds.exists():
        dist_sounds = dist_config / "sounds"
        dist_sounds.mkdir(parents=True, exist_ok=True)
        for sfile in src_sounds.iterdir():
            if sfile.is_file():
                shutil.copy2(sfile, dist_sounds / sfile.name)

    # Ensure api_keys.example.json exists in config
    example_cfg = src_config / "api_keys.example.json"
    if example_cfg.exists():
        shutil.copy2(example_cfg, dist_config / "api_keys.example.json")

    # SSL certs for local dashboard
    src_certs = src_config / "certs"
    if src_certs.exists():
        dist_certs = dist_config / "certs"
        dist_certs.mkdir(parents=True, exist_ok=True)
        for cert_file in src_certs.iterdir():
            if cert_file.is_file():
                shutil.copy2(cert_file, dist_certs / cert_file.name)

    # 2. Core & root UI assets
    dist_core = target_dir / "core"
    dist_core.mkdir(parents=True, exist_ok=True)
    for rel in ("core/prompt.txt", "core/face_model.obj"):
        src_f = ROOT_DIR / rel
        if src_f.exists():
            shutil.copy2(src_f, dist_core / src_f.name)

    src_skills = ROOT_DIR / "core" / "skills" / "builtin_skills"
    if src_skills.exists():
        dst_skills = dist_core / "skills" / "builtin_skills"
        shutil.copytree(src_skills, dst_skills, dirs_exist_ok=True)

    face_png = ROOT_DIR / "face.png"
    if face_png.exists():
        shutil.copy2(face_png, target_dir / "face.png")

    # 4. Memory baseline
    dist_mem = target_dir / "memory"
    dist_mem.mkdir(parents=True, exist_ok=True)
    long_term_base = ROOT_DIR / "memory" / "long_term.base.json"
    if long_term_base.exists():
        shutil.copy2(long_term_base, dist_mem / "long_term.base.json")

    # 5. Empty drop-in plugins folder for optional runtime user add-ons
    (target_dir / "plugins").mkdir(parents=True, exist_ok=True)
    (target_dir / "actions").mkdir(parents=True, exist_ok=True)


def build_with_nuitka() -> bool:
    log("Building standalone Windows executable with Nuitka...")
    try:
        import nuitka  # type: ignore
    except ImportError:
        log("Nuitka is not installed in current Python environment.")
        return False

    cmd = [
        sys.executable,
        "-m",
        "nuitka",
        "--standalone",
        "--assume-yes-for-downloads",
        "--windows-console-mode=disable",
        f"--windows-icon-from-ico={ICON_PATH}",
        f"--output-filename={APP_NAME}.exe",
        f"--output-dir={DIST_DIR}",
        "--include-package=actions",
        "--include-package=core",
        "--include-package=plugins",
        "--include-package=memory",
        "--enable-plugin=pyqt6",
        "--noinclude-pytest-mode=nofollow",
        "--noinclude-unittest-mode=nofollow",
        "--nofollow-import-to=playwright,scipy,torch",
        "--follow-imports",
        str(ROOT_DIR / "main.py"),
    ]

    log(f"Running command: {' '.join(cmd)}")
    result = subprocess.run(cmd)
    if result.returncode != 0:
        log("Nuitka build failed.")
        return False

    # Nuitka creates dist/main.dist -> rename to dist/BT-7274
    nuitka_out = DIST_DIR / "main.dist"
    if nuitka_out.exists():
        if APP_DIST.exists():
            shutil.rmtree(APP_DIST)
        nuitka_out.rename(APP_DIST)

    stage_non_secret_assets(APP_DIST)
    return True


def build_with_pyinstaller() -> bool:
    log("Building standalone Windows executable with PyInstaller...")
    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--onedir",
        "--windowed",
        f"--name={APP_NAME}",
        f"--icon={ICON_PATH}",
        f"--distpath={DIST_DIR}",
        f"--workpath={BUILD_DIR}",
        "--collect-all=actions",
        "--collect-all=core",
        "--collect-all=plugins",
        "--collect-all=memory",
        "--collect-all=google.genai",
        "--hidden-import=PyQt6.QtCore",
        "--hidden-import=PyQt6.QtGui",
        "--hidden-import=PyQt6.QtWidgets",
        "--hidden-import=cryptography",
        "--hidden-import=psutil",
        "--hidden-import=mss",
        "--hidden-import=pyperclip",
        "--hidden-import=yaml",
        "--hidden-import=core.skills",
        "--hidden-import=core.skills.models",
        "--hidden-import=core.skills.loader",
        "--hidden-import=core.skills.registry",
        "--hidden-import=core.skills.router",
        "--hidden-import=core.skills.runtime",
        "--hidden-import=core.skills.creator",
        "--hidden-import=PIL",
        "--hidden-import=PIL.Image",
        "--hidden-import=sounddevice",
        "--hidden-import=numpy",
        "--hidden-import=requests",
        "--hidden-import=core.platform",
        "--hidden-import=core.platform.base",
        "--hidden-import=core.platform.windows",
        "--hidden-import=core.platform_adapter",
        "--hidden-import=core.screen_context",
        "--hidden-import=core.os_launcher",
        "--hidden-import=core.persona_beats",
        "--hidden-import=core.self_knowledge",
        "--hidden-import=core.presentation_script",
        "--hidden-import=core.speech_stack",
        "--hidden-import=core.proactive",
        "--hidden-import=core.undo",
        "--hidden-import=core.undo.ledger",
        "--hidden-import=core.context",
        "--hidden-import=core.context.persona_router",
        "--hidden-import=core.audio",
        "--hidden-import=core.audio.ducking_guard",
        "--hidden-import=core.tasks",
        "--hidden-import=core.tasks.mission_control",
        "--hidden-import=core.tools",
        "--hidden-import=core.tools.schemas",
        "--hidden-import=core.tools.router",
        "--hidden-import=core.tools.arduino_tool",
        "--hidden-import=core.tools.arduino_sanity",
        "--hidden-import=core.tools.retry_loop",
        "--hidden-import=core.vision",
        "--hidden-import=core.vision.screen_capture",
        "--hidden-import=core.vision.point_to_ask",
        "--hidden-import=core.vision.selection_overlay",
        "--hidden-import=core.qol",
        "--hidden-import=core.qol.clipboard_copilot",
        "--hidden-import=core.qol.cpu_boost",
        "--hidden-import=core.qol.gaming_mode",
        "--hidden-import=core.ai_router",
        "--hidden-import=core.camera_manager",
        "--hidden-import=core.secrets_store",
        "--hidden-import=core.protocols",
        "--hidden-import=core.sound_cues",
        "--hidden-import=core.subsystem_health",
        "--hidden-import=core.context_router",
        "--hidden-import=core.env_fingerprint",
        "--hidden-import=core.kill_switch",
        "--hidden-import=core.terminal_controller",
        "--hidden-import=core.live_typer",
        "--hidden-import=core.terminal_agent",
        "--hidden-import=core.workspace_safety",
        "--hidden-import=core.workspace_engine",
        "--hidden-import=core.cross_app_bridge",
        "--hidden-import=core.camera_manager",
        "--hidden-import=core.pilot_verifier",
        "--hidden-import=core.media_controller",
        "--hidden-import=core.presence_monitor",
        "--hidden-import=core.memory_engine",
        "--hidden-import=core.intent_router",
        "--hidden-import=sqlite3",
        "--hidden-import=actions.terminal_agent",
        "--hidden-import=actions.workspace_tools",
        "--hidden-import=docx",
        "--hidden-import=pptx",
        "--hidden-import=openpyxl",
        "--hidden-import=PyPDF2",
        "--hidden-import=pdfplumber",
        "--hidden-import=comtypes",
        "--hidden-import=pycaw",
        "--hidden-import=win10toast",
        "--hidden-import=winreg",
        "--hidden-import=wmi",
        "--hidden-import=pywinauto",
        "--hidden-import=win32gui",
        "--hidden-import=win32con",
        "--hidden-import=win32api",
        "--hidden-import=pythoncom",
        "--collect-all=cv2",
        "--collect-all=mediapipe",
    ]

    # Bundle built-in declarative SKILL.md packages (user skills stay in %APPDATA%\BT-7274\skills)
    _builtin_skills_dir = ROOT_DIR / "core" / "skills" / "builtin_skills"
    if _builtin_skills_dir.exists():
        cmd.append(f"--add-data={_builtin_skills_dir}{os.pathsep}core/skills/builtin_skills")

    # Bundle Pilot Lock ONNX models (YuNet face detector + SFace recognizer) for both --onefile and --onedir
    for _model_name in (
        "face_detection_yunet_2023mar.onnx",
        "face_recognition_sface_2021dec.onnx",
    ):
        _model_file = ROOT_DIR / "config" / _model_name
        if _model_file.exists():
            cmd.append(f"--add-data={_model_file}{os.pathsep}config")
        else:
            log(f"WARNING: Pilot Lock model missing: {_model_file}")

    # Ensure OpenCV Haar cascade XML for Auto-Pause presence detection is explicitly bundled
    try:
        import cv2 as _cv2_hc
        _hc_xml = Path(_cv2_hc.data.haarcascades) / "haarcascade_frontalface_default.xml"
        if _hc_xml.exists():
            cmd.append(f"--add-data={_hc_xml}{os.pathsep}cv2/data")
    except Exception:
        pass

    # Collect Windows SMTC (PyWinRT modular packages, or legacy winsdk fallback) if installed
    for _winrt_pkg in (
        "winrt",
        "winrt.windows.media.control",
        "winrt.windows.storage.streams",
        "winrt.windows.foundation",
        "winrt.windows.foundation.collections",
        "winsdk",
    ):
        try:
            __import__(_winrt_pkg)
            if _winrt_pkg in ("winrt", "winsdk"):
                cmd.append(f"--collect-all={_winrt_pkg}")
            else:
                cmd.append(f"--hidden-import={_winrt_pkg}")
        except Exception:
            pass

    # Collect httpx completely for google-genai fallback HTTP client; only collect
    # aiohttp if cleanly installed with ClientConnectorError, otherwise exclude it
    # so PyInstaller never emits a partial namespace folder that breaks google-genai.
    try:
        import httpx as _httpx_chk  # noqa: F401
        cmd.append("--collect-all=httpx")
    except Exception:
        pass
    try:
        import aiohttp as _aio_chk
        if hasattr(_aio_chk, "ClientConnectorError"):
            cmd.append("--collect-all=aiohttp")
        else:
            cmd.append("--exclude-module=aiohttp")
    except Exception:
        cmd.append("--exclude-module=aiohttp")

    # Safely include package metadata ONLY if the package is installed in the current environment
    metadata_candidates = ["google-genai", "tqdm", "regex", "requests", "packaging"]
    for pkg_name in metadata_candidates:
        try:
            import importlib.metadata
            importlib.metadata.distribution(pkg_name)
            cmd.append(f"--copy-metadata={pkg_name}")
        except Exception:
            pass

    cmd.append(str(ROOT_DIR / "main.py"))

    log(f"Running command: {' '.join(cmd)}")
    result = subprocess.run(cmd)
    if result.returncode != 0:
        log("PyInstaller build failed.")
        return False

    stage_non_secret_assets(APP_DIST)
    return True


def sanitize_distribution():
    """Ensure no exposed top-level app .py files or secrets leaked into the distribution.

    IMPORTANT: Never delete .py files inside PyInstaller's ``_internal/`` directory!
    Packages like ``cv2`` (``__init__.py``, ``config.py``, ``config-3.py``,
    ``load_config_py3.py``), ``aiohttp``, and ``mediapipe`` require their runtime
    ``.py`` files on disk inside ``_internal/``; removing them turns ``cv2`` into an
    empty namespace package lacking ``VideoCapture``.
    """
    log("Verifying distribution hygiene...")
    internal_dir = (APP_DIST / "_internal").resolve()
    leaked_py = []
    for p in APP_DIST.rglob("*.py"):
        try:
            p.resolve().relative_to(internal_dir)
            continue
        except ValueError:
            leaked_py.append(p)

    for p in leaked_py:
        try:
            p.unlink()
        except OSError:
            pass

    for req_rel in (
        Path("_internal") / "cv2" / "__init__.py",
        Path("_internal") / "cv2" / "config.py",
    ):
        req_path = APP_DIST / req_rel
        if internal_dir.exists() and not req_path.exists():
            log(f"WARNING: Required OpenCV runtime file missing: {req_path}")

    # Check that OpenCV video I/O backend DLLs (MSMF/FFmpeg) are bundled inside _internal/
    if internal_dir.exists():
        videoio_dlls = sorted(p.name for p in internal_dir.rglob("opencv_videoio_*.dll"))
        if videoio_dlls:
            log(f"Verified OpenCV video I/O backends: {', '.join(videoio_dlls)}")
        else:
            log(
                "WARNING: No opencv_videoio_*.dll found in _internal/. "
                "Verify opencv-contrib-python is installed cleanly and --collect-all=cv2 is active."
            )

    landmarker_model = APP_DIST / "config" / "hand_landmarker.task"
    if not landmarker_model.exists():
        log(f"WARNING: Gesture tracking model missing from dist: {landmarker_model}")

    for pilot_model_name in (
        "face_detection_yunet_2023mar.onnx",
        "face_recognition_sface_2021dec.onnx",
    ):
        pilot_model = APP_DIST / "config" / pilot_model_name
        if pilot_model.exists():
            log(f"Verified Pilot Lock model: {pilot_model_name}")
        else:
            log(f"WARNING: Pilot Lock model missing from dist: {pilot_model}")

    for secret_name in ("api_keys.json", "secrets.enc", ".keystore", "long_term.json"):
        for leaked in APP_DIST.rglob(secret_name):
            log(f"WARNING: {secret_name} found in dist ({leaked})! Removing immediately.")
            try:
                leaked.unlink()
            except OSError:
                pass

    exe_file = APP_DIST / f"{APP_NAME}.exe"
    if not exe_file.exists():
        # Fallback check if main.exe was produced
        main_exe = APP_DIST / "main.exe"
        if main_exe.exists():
            main_exe.rename(exe_file)

    if not exe_file.exists():
        raise FileNotFoundError(f"Expected executable not found at {exe_file}")

    log(f"Distribution successfully verified at: {APP_DIST}")
    log(f"Executable: {exe_file}")


def main():
    parser = argparse.ArgumentParser(description="Build BT-7274 standalone Windows distribution.")
    parser.add_argument("--compiler", choices=["pyinstaller", "nuitka", "auto"], default="pyinstaller",
                        help="Compiler to use (defaults to pyinstaller)")
    parser.add_argument("--clean", action="store_true", help="Clean build directories before starting")
    args = parser.parse_args()

    clean_build_artifacts()

    compiler = args.compiler
    if compiler == "auto":
        compiler = "pyinstaller"

    log(f"Selected compiler: {compiler}")

    success = False
    if compiler == "nuitka":
        success = build_with_nuitka()
        if not success:
            log("Attempting fallback to PyInstaller...")
            clean_build_artifacts()
            success = build_with_pyinstaller()
    else:
        success = build_with_pyinstaller()

    if not success:
        log("Build failed.")
        sys.exit(1)

    sanitize_distribution()
    log("Build process complete.")


if __name__ == "__main__":
    main()
