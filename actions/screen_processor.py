"""
Screen & webcam capture for BT vision.

Provides the two capture entry points main.py uses — `_capture_screen()` and
`_capture_camera()` — plus their helpers (compression, camera auto-detection,
config access). main.py grabs a frame here on demand, then injects it into the
main Gemini Live session; there is no separate vision session here.
"""
from __future__ import annotations

import io
import json
import os
import platform
import sys
from pathlib import Path

import numpy as np

from core.platform import get_platform_adapter

try:
    import cv2
    _CV2 = hasattr(cv2, "VideoCapture")
except ImportError:
    _CV2 = False

try:
    import mss
    import mss.tools
    _MSS = True
except ImportError:
    _MSS = False

try:
    import PIL.Image
    _PIL = True
except ImportError:
    _PIL = False


from core.paths import get_api_keys_path, get_project_root

_BASE        = get_project_root()
_CONFIG_PATH = get_api_keys_path()


def _load_config() -> dict:
    try:
        return json.loads(_CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_config_key(key: str, value) -> None:
    try:
        cfg = _load_config()
        cfg[key] = value
        _CONFIG_PATH.write_text(json.dumps(cfg, indent=4), encoding="utf-8")
    except Exception as e:
        print(f"[Vision] ⚠️  Could not save config key '{key}': {e}")


def _get_os() -> str:
    return (platform.system() or "Linux").lower()


_IMG_MAX_W = 1280
_IMG_MAX_H = 720
_JPEG_Q    = 82


def _capture_screen() -> tuple[bytes, str]:
    """Capture screen cross-platform via core.platform adapter."""
    return get_platform_adapter().capture_screen(mode="fullscreen")


def _cv2_backend() -> int:
    """Return the best OpenCV camera backend for the current OS."""
    if not _CV2:
        return 0
    if sys.platform == "darwin" or _get_os() in ("mac", "darwin"):
        return getattr(cv2, "CAP_AVFOUNDATION", cv2.CAP_ANY)
    if sys.platform == "win32" or _get_os() == "windows":
        return getattr(cv2, "CAP_DSHOW", cv2.CAP_ANY)
    return cv2.CAP_ANY


def _probe_camera(index: int, backend: int, warmup: int = 5) -> bool:
    """Probe whether ``index`` is usable via shared CameraManager (never hijacks live camera)."""
    if not _CV2:
        return False
    try:
        from core.camera_manager import get_camera_manager
        mgr = get_camera_manager()
        if index in mgr.get_active_indices():
            return True
        found = mgr.probe_indices(max_indices=max(1, int(index) + 1))
        return any(int(c["index"]) == int(index) for c in found)
    except Exception:
        return False


def _detect_camera_index() -> int:
    try:
        from core.camera_devices import list_cameras
        cams = list_cameras()
        if cams:
            chosen = int(cams[0]["index"])
            print(f"[Vision] ✅ Camera detected via camera_devices at index {chosen} ({cams[0]['name']})")
            _save_config_key("camera_index", chosen)
            return chosen
    except Exception:
        pass

    backend = _cv2_backend()
    print("[Vision] 🔍 Auto-detecting camera...")
    for idx in range(6):
        if _probe_camera(idx, backend):
            print(f"[Vision] ✅ Camera found at index {idx}")
            _save_config_key("camera_index", idx)
            return idx
        print(f"[Vision] ⚠️  Camera index {idx}: no usable frame")

    print("[Vision] ⚠️  No camera found — defaulting to index 0")
    _save_config_key("camera_index", 0)
    return 0


def _get_camera_index() -> int:
    cfg = _load_config()
    if "camera_index" in cfg:
        return int(cfg["camera_index"])
    return _detect_camera_index()


def _capture_camera() -> tuple[bytes, str]:
    """Capture a single JPEG frame via the shared CameraManager.

    Safe to call while Gestures or Live Pilot Feed are running — shares the
    active stream without opening a second VideoCapture or dropping other consumers.
    """
    if not _CV2:
        raise RuntimeError("OpenCV (cv2) is missing or broken. Install: pip install opencv-contrib-python")

    from core.camera_manager import get_camera_manager, STATE_ERROR

    index = _get_camera_index()
    mgr = get_camera_manager()
    consumer = "vision_snapshot"
    frame = None
    try:
        mgr.acquire(consumer, camera_index=index, width=640, height=480, fps=30)
        # If stream is already active, grab the latest frame immediately; otherwise wait for warm-up frame
        _, frame, _ = mgr.wait_for_frame(timeout=5.0, min_frame_id=0, copy=True, consumer_name=consumer)
        if frame is None:
            state, detail = mgr.get_state()
            if state == STATE_ERROR and detail:
                raise RuntimeError(detail)
            raise RuntimeError(detail or f"Camera index {index} returned no frame.")
    finally:
        try:
            mgr.release(consumer)
        except Exception:
            pass

    if _PIL:
        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        img = PIL.Image.fromarray(rgb)
        img.thumbnail((_IMG_MAX_W, _IMG_MAX_H), PIL.Image.BILINEAR)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=_JPEG_Q)
        return buf.getvalue(), "image/jpeg"

    _, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, _JPEG_Q])
    return buf.tobytes(), "image/jpeg"
