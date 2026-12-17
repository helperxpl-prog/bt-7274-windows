"""
core/screen_glance.py — Cross-Platform Screen Glance & Error Reader for BT-7274.
"""
from __future__ import annotations

import io
import logging
import re
from typing import Optional, Tuple

from core.platform import get_platform_adapter

log = logging.getLogger("bt7274.glance")

try:
    import PIL.Image
    _PIL_OK = True
except ImportError:
    _PIL_OK = False

try:
    import pytesseract
    _TESSERACT_OK = True
except ImportError:
    _TESSERACT_OK = False


def capture_glance_image(active_window_only: bool = True) -> Optional["PIL.Image.Image"]:
    """Capture either active window or full screen cleanly via core.platform."""
    if not _PIL_OK:
        log.warning("PIL not installed; cannot capture image for glance.")
        return None
    try:
        mode = "active" if active_window_only else "fullscreen"
        img_bytes, _ = get_platform_adapter().capture_screen(mode=mode)
        return PIL.Image.open(io.BytesIO(img_bytes)).convert("RGB")
    except Exception as e:
        log.error("Failed to capture glance image: %s", e)
        return None


def extract_screen_text(img: "PIL.Image.Image") -> str:
    """Run OCR on image to extract visible screen text."""
    if not _TESSERACT_OK or img is None:
        return ""
    try:
        text = pytesseract.image_to_string(img, timeout=4.0)
        return text.strip()
    except Exception as e:
        log.warning("Pytesseract OCR extraction error: %s", e)
        return ""


def diagnose_errors_locally(text: str) -> Optional[Tuple[str, str]]:
    """Scan extracted text for identifiable stack traces, errors, and failure patterns."""
    if not text:
        return None

    # 1. Python Exceptions
    py_match = re.search(r"([A-Za-z0-9_]+Error|[A-Za-z0-9_]+Exception):\s*(.*)", text)
    if py_match:
        err_type = py_match.group(1).strip()
        err_msg = py_match.group(2).strip().splitlines()[0] if py_match.group(2) else ""
        if "ModuleNotFoundError" in err_type or "ImportError" in err_type:
            pkg_m = re.search(r"No module named ['\"]?([a-zA-Z0-9_\-]+)['\"]?", err_msg)
            pkg = pkg_m.group(1) if pkg_m else "the missing package"
            return (
                f"Pilot, detected a Python {err_type}: module '{pkg}' is missing. Install it via pip.",
                f"Python {err_type}: {err_msg}\nRecommendation: Run `pip install {pkg}` inside your active virtual environment.",
            )
        if "FileNotFoundError" in err_type:
            return (
                f"Pilot, detected a FileNotFoundError: {err_msg[:60]}.",
                f"Python {err_type}: {err_msg}\nCheck file path existence and working directory.",
            )
        if "SyntaxError" in err_type or "IndentationError" in err_type:
            return (
                f"Pilot, detected a code {err_type}: {err_msg[:60]}.",
                f"Python {err_type}: {err_msg}\nCheck indentation and syntax brackets around the indicated line.",
            )
        return (
            f"Pilot, detected a {err_type}: {err_msg[:75]}.",
            f"Python {err_type}: {err_msg}",
        )

    # 2. Shell / PowerShell Errors
    if "command not found" in text.lower() or "is not recognized as an internal or external command" in text.lower():
        cmd_m = re.search(r"([a-zA-Z0-9_\-]+):\s*command not found", text, re.IGNORECASE)
        cmd = cmd_m.group(1) if cmd_m else "command"
        return (
            f"Pilot, shell indicates '{cmd}' is not recognized on PATH.",
            f"Shell Error: '{cmd}' not found. Verify the binary is installed and present on PATH.",
        )

    if "permission denied" in text.lower() or "access is denied" in text.lower():
        return (
            "Pilot, operation failed due to insufficient permissions.",
            "Permission / Access Denied: Verify file permissions or elevated privileges.",
        )

    # 3. Segmentation faults / Crashes
    if "segmentation fault" in text.lower() or "core dumped" in text.lower():
        return (
            "Pilot, detected a critical Segmentation Fault or process crash in memory.",
            "Crash: Segmentation fault (core dumped). Check memory bounds or native library dependencies.",
        )

    # 4. HTTP / Network Errors
    http_m = re.search(r"\b(400|401|403|404|500|502|503|504)\s+([A-Za-z ]+)\b", text)
    if http_m:
        code, status = http_m.group(1), http_m.group(2).strip()
        return (
            f"Pilot, detected an HTTP {code} {status} network response.",
            f"Network Response: HTTP {code} ({status}). Check credentials, endpoints, or upstream service.",
        )

    # 5. Git Conflicts
    if "conflict" in text.lower() and ("merge conflict" in text.lower() or "automatic merge failed" in text.lower()):
        return (
            "Pilot, Git detected merge conflicts. Resolve conflicting markers before committing.",
            "Git Merge Conflict: Unresolved markers detected.",
        )

    # 6. Pacman / Package Manager Lock
    if "db.lck" in text.lower() or "unable to lock database" in text.lower():
        return (
            "Pilot, package database is locked. Another package manager instance may be active.",
            "Database Lock: Wait for active package operation or inspect /var/lib/pacman/db.lck.",
        )

    return None


def execute_screen_glance(user_query: str = "") -> Tuple[str, str]:
    """Capture screen/window, analyze visible text/errors, and return (speech_response, log_detail)."""
    img = capture_glance_image(active_window_only=True)
    if img is None:
        return "Optic glance failed, Pilot. Unable to capture display buffer.", "ERR: Screen capture failed."

    extracted = extract_screen_text(img)
    if not extracted:
        return (
            "Pilot, display capture complete, but OCR could not extract text (Tesseract may not be installed).",
            "SYS: Screen captured — 0 legible text tokens.",
        )

    diagnosis = diagnose_errors_locally(extracted)
    if diagnosis:
        speech, detail = diagnosis
        return speech, f"OPTIC GLANCE DIAGNOSIS:\n{detail}"

    lines = [l.strip() for l in extracted.splitlines() if l.strip()]
    sample = " ".join(lines[:6])[:180]
    return (
        f"Optic glance complete, Pilot. Display content begins: '{sample}'.",
        f"OPTIC GLANCE RECOGNITION ({len(lines)} lines detected):\n" + "\n".join(lines[:12]),
    )
