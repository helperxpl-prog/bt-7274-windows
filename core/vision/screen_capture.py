"""
core/vision/screen_capture.py — In-memory active-window capture ("Eyes") for BT-7274.

Features:
  - Fast `mss` active-window bounding-box capture (zero disk writes; `io.BytesIO` only)
  - BT-7274 self-window exclusion:
      * Windows: `SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)` with hide/restore fallback
      * Linux: temporary hide/restore callback guaranteed inside `try...finally`
  - Pillow resize (longest edge <= 1280px) & JPEG compression (quality 78-82)
  - KDE Plasma Wayland fallback: blank/black frame or `mss` error -> `spectacle -b -n -a -o <tmp>`
    (deleted immediately in `finally`) -> active window title + clipboard text metadata fallback
"""
from __future__ import annotations

import base64
import io
import logging
import os
import shutil
import subprocess
import tempfile
import time
from typing import Callable, Optional

from core.platform_adapter import (
    ScreenContext,
    WindowRect,
    get_active_window_rect,
    get_active_window_title,
    is_wayland,
    is_windows,
    read_clipboard_text,
    set_window_exclude_from_capture,
)

log = logging.getLogger("bt7274.vision.screen_capture")

DEFAULT_MAX_DIM = 1280
DEFAULT_JPEG_QUALITY = 80


def is_blank_frame(img: "object") -> bool:
    """Detect solid-black / empty frames returned by XWayland/mss on native Wayland windows."""
    try:
        extrema = img.convert("RGB").getextrema()  # type: ignore[attr-defined]
        # Each channel is (min, max); if max <= 2 for all RGB channels, treat as blank/black.
        return all(high <= 2 for (_low, high) in extrema)
    except Exception:
        return False


def compress_pil_image(
    img: "object",
    max_dim: int = DEFAULT_MAX_DIM,
    jpeg_quality: int = DEFAULT_JPEG_QUALITY,
) -> tuple[str, str, int, int]:
    """Resize longest edge to <= `max_dim` and encode as compact JPEG in memory."""
    from PIL import Image

    rgb = img.convert("RGB")  # type: ignore[attr-defined]
    w, h = rgb.size
    eff_max = max(64, int(max_dim))
    if max(w, h) > eff_max:
        rgb.thumbnail((eff_max, eff_max), Image.Resampling.BILINEAR)
        w, h = rgb.size

    quality = max(50, min(95, int(jpeg_quality)))
    buf = io.BytesIO()
    rgb.save(buf, format="JPEG", quality=quality, optimize=True)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return b64, "image/jpeg", int(w), int(h)


def _grab_with_mss(rect: Optional[WindowRect] = None) -> "object":
    import mss
    from PIL import Image

    with mss.mss() as sct:
        if rect is not None:
            region = rect.as_mss_region()
        else:
            monitors = sct.monitors
            region = monitors[1] if len(monitors) > 1 else monitors[0]
        shot = sct.grab(region)
        return Image.frombytes("RGB", shot.size, shot.rgb)


def _grab_with_spectacle(timeout: float = 4.0) -> Optional["object"]:
    """KDE Plasma Wayland fallback using `spectacle -b -n -a -o <tmp>`, deleted immediately."""
    spectacle = shutil.which("spectacle")
    if not spectacle:
        return None
    from PIL import Image

    tmp_path = ""
    try:
        fd, tmp_path = tempfile.mkstemp(prefix="bt7274_eyes_", suffix=".png")
        os.close(fd)
        proc = subprocess.run(
            [spectacle, "-b", "-n", "-a", "-o", tmp_path],
            shell=False,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if proc.returncode != 0 or not os.path.exists(tmp_path) or os.path.getsize(tmp_path) < 100:
            return None
        raw = open(tmp_path, "rb").read()
        return Image.open(io.BytesIO(raw)).convert("RGB")
    except Exception as exc:
        log.debug("spectacle capture fallback failed softly: %s", exc)
        return None
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def capture_active_screen(
    *,
    include_clipboard: bool = True,
    max_dim: int = DEFAULT_MAX_DIM,
    jpeg_quality: int = DEFAULT_JPEG_QUALITY,
    self_hwnd: Optional[int] = None,
    hide_fn: Optional[Callable[[], None]] = None,
    restore_fn: Optional[Callable[[], None]] = None,
    exclude_fn: Optional[Callable[[int, bool], bool]] = None,
    mss_grab_fn: Optional[Callable[[Optional[WindowRect]], object]] = None,
    spectacle_grab_fn: Optional[Callable[[], Optional[object]]] = None,
    wayland_override: Optional[bool] = None,
    window_title_override: Optional[str] = None,
    clipboard_override: Optional[str] = None,
) -> ScreenContext:
    """Capture active window in memory with self-exclusion and graceful Wayland fallback."""
    warnings: list[str] = []
    wayland = is_wayland() if wayland_override is None else bool(wayland_override)
    title = window_title_override if window_title_override is not None else get_active_window_title()
    clipboard = (
        clipboard_override
        if clipboard_override is not None
        else (read_clipboard_text() if include_clipboard else "")
    )

    excl = exclude_fn or set_window_exclude_from_capture
    used_wda = False
    did_hide = False
    img = None
    source_mode = "metadata_fallback"

    try:
        # Step 1: Exclude BT-7274's own window before capturing
        if self_hwnd and (is_windows() or exclude_fn is not None):
            try:
                used_wda = bool(excl(int(self_hwnd), True))
            except Exception as exc:
                warnings.append(f"Window exclusion hook failed: {exc}")
                used_wda = False

        if not used_wda and hide_fn is not None:
            try:
                hide_fn()
                did_hide = True
                time.sleep(0.05)
            except Exception as exc:
                warnings.append(f"Self-hide hook failed: {exc}")

        # Step 2: Fast mss active-window capture
        grabber = mss_grab_fn or _grab_with_mss
        rect = get_active_window_rect()
        try:
            candidate = grabber(rect)
            if candidate is not None and not is_blank_frame(candidate):
                img = candidate
                source_mode = "mss"
            elif candidate is not None:
                warnings.append("mss returned a blank/black frame (common on Wayland).")
        except Exception as exc:
            warnings.append(f"mss capture failed: {exc}")

        # Step 3: Wayland KDE Plasma fallback via spectacle
        if img is None and wayland:
            spec_fn = spectacle_grab_fn or _grab_with_spectacle
            try:
                spec_img = spec_fn()
                if spec_img is not None and not is_blank_frame(spec_img):
                    img = spec_img
                    source_mode = "spectacle"
                else:
                    warnings.append("spectacle fallback unavailable or returned blank frame.")
            except Exception as exc:
                warnings.append(f"spectacle fallback failed: {exc}")

    finally:
        # Always restore BT-7274's window visibility / affinity even if capture raises
        if did_hide and restore_fn is not None:
            try:
                restore_fn()
            except Exception as exc:
                warnings.append(f"Self-restore hook failed: {exc}")
        if used_wda and self_hwnd:
            try:
                excl(int(self_hwnd), False)
            except Exception as exc:
                warnings.append(f"Window affinity restore failed: {exc}")

    if img is not None:
        try:
            b64, mime, w, h = compress_pil_image(img, max_dim=max_dim, jpeg_quality=jpeg_quality)
            return ScreenContext(
                window_title=title,
                image_b64=b64,
                image_mime=mime,
                clipboard_text=clipboard,
                source_mode=source_mode,
                width=w,
                height=h,
                warnings=warnings,
            )
        except Exception as exc:
            warnings.append(f"Image compression failed: {exc}")

    # Step 4: Clean metadata fallback (window title + clipboard text)
    if not warnings:
        warnings.append("No visual frame captured; returning window title + clipboard metadata.")
    return ScreenContext(
        window_title=title,
        image_b64=None,
        image_mime=None,
        clipboard_text=clipboard,
        source_mode="metadata_fallback",
        width=0,
        height=0,
        warnings=warnings,
    )


__all__ = [
    "DEFAULT_JPEG_QUALITY",
    "DEFAULT_MAX_DIM",
    "capture_active_screen",
    "compress_pil_image",
    "is_blank_frame",
]
