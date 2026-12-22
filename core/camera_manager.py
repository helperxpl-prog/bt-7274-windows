"""
core/camera_manager.py — Single shared, thread-safe camera hub for BT-7274.

ARCHITECTURE
    CameraManager is the ONLY component in BT-7274 allowed to call
    ``cv2.VideoCapture(...)`` and ``cap.release()`` for live streaming.

    Multiple consumers (e.g. ``"gestures"``, ``"pilot_feed"``, ``"hud_stream"``,
    ``"vision_snapshot"``) share ONE background capture thread and ONE open
    device via reference-counted subscriptions:
        - First consumer (0 -> 1): starts capture thread & opens camera with
          OS-specific backend fallback (Windows: CAP_DSHOW -> CAP_MSMF -> CAP_ANY)
          and warm-up frame verification.
        - Additional consumers (1 -> N): attach immediately to the same live
          frame stream with zero extra VideoCapture opens or camera locks.
        - Partial release (N -> 1): camera stays alive uninterrupted.
        - Last consumer (1 -> 0): capture thread stops and releases the camera
          so the webcam LED turns off cleanly.

STATES
    "idle"         — no subscribers, camera released.
    "starting"     — opening device & waiting for first valid non-empty frame.
    "active"       — delivering live non-empty frames.
    "reconnecting" — consecutive read failures triggered bounded-backoff reopen.
    "error"        — camera unavailable, blocked, broken cv2, or no frames.
"""

from __future__ import annotations

import atexit
import logging
import os
import sys
import threading
import time
from typing import Any, Callable, Optional

log = logging.getLogger("bt7274.camera_manager")

# Camera lifecycle states
STATE_IDLE = "idle"
STATE_STARTING = "starting"
STATE_ACTIVE = "active"
STATE_RECONNECTING = "reconnecting"
STATE_ERROR = "error"

_WARMUP_TIMEOUT_SEC = 3.5
_WARMUP_MAX_READS = 40
_WARMUP_RETRY_SLEEP = 0.05
_MAX_CONSECUTIVE_FAILURES = 15
_MAX_RECONNECT_ATTEMPTS = 5
_RECONNECT_BACKOFFS = (0.5, 1.0, 2.0, 4.0, 5.0)
_DEFAULT_WIDTH = 640
_DEFAULT_HEIGHT = 480
_DEFAULT_FPS = 30
_MAX_PROBE_INDICES = 4

StateListener = Callable[[str, str], None]


_VIRTUAL_CAM_KEYWORDS = (
    "nvidia broadcast",
    "obs virtual",
    "obs-camera",
    "virtual camera",
    "virtual cam",
    "droidcam",
    "iriun",
    "snap camera",
    "manycam",
    "xsplit",
    "epoccam",
    "camo",
    "reincubate",
)


def is_virtual_camera_name(name: str) -> bool:
    """Return True if a Windows camera device name looks like a virtual camera."""
    low = (name or "").strip().lower()
    return any(k in low for k in _VIRTUAL_CAM_KEYWORDS)


def check_windows_camera_privacy() -> tuple[bool, str]:
    """Check Windows desktop-app camera privacy settings via winreg.

    Returns ``(allowed, reason_if_denied)``. Non-Windows or unreadable keys
    return ``(True, "")`` so we never false-block a working camera.
    """
    if sys.platform != "win32":
        return True, ""
    try:
        import winreg  # type: ignore
    except Exception:
        return True, ""

    checks = (
        (
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\webcam",
            "Windows system camera access is turned OFF. Enable it in Windows Settings -> Privacy & security -> Camera.",
        ),
        (
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\webcam",
            "Windows camera access for your account is turned OFF. Enable it in Windows Settings -> Privacy & security -> Camera.",
        ),
        (
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\webcam\NonPackaged",
            "Windows desktop-app camera permission is turned OFF. Enable Windows Settings -> Privacy & security -> Camera -> 'Let desktop apps access your camera'.",
        ),
    )
    for hive, subkey, msg in checks:
        try:
            with winreg.OpenKey(hive, subkey) as key:
                val, _ = winreg.QueryValueEx(key, "Value")
                if str(val).strip().lower() == "deny":
                    return False, msg
        except OSError:
            continue
        except Exception:
            continue
    return True, ""


def normalize_bgr_frame(frame: Any, cv2_mod: Any = None) -> Any:
    """Normalize a raw OpenCV frame to contiguous ``uint8`` 3-channel BGR.

    Fixes Windows DirectShow drivers that deliver 2D grayscale, 2-channel YUY2,
    4-channel BGRA, or non-contiguous buffers (which render as TV static in Qt).
    """
    if frame is None:
        return None
    try:
        import numpy as np
        arr = np.asarray(frame)
        if arr.size == 0 or arr.ndim < 2:
            return None
        if arr.dtype != np.uint8:
            arr = np.clip(arr, 0, 255).astype(np.uint8)
        if arr.ndim == 2:
            if cv2_mod is not None and hasattr(cv2_mod, "cvtColor"):
                arr = cv2_mod.cvtColor(arr, cv2_mod.COLOR_GRAY2BGR)
            else:
                arr = np.stack([arr, arr, arr], axis=-1)
        elif arr.ndim == 3:
            ch = arr.shape[2]
            if ch == 1:
                arr = np.repeat(arr, 3, axis=2)
            elif ch == 2 and cv2_mod is not None and hasattr(cv2_mod, "cvtColor"):
                code = getattr(cv2_mod, "COLOR_YUV2BGR_YUY2", None)
                if code is not None:
                    arr = cv2_mod.cvtColor(arr, code)
            elif ch == 4:
                if cv2_mod is not None and hasattr(cv2_mod, "cvtColor"):
                    arr = cv2_mod.cvtColor(arr, cv2_mod.COLOR_BGRA2BGR)
                else:
                    arr = arr[:, :, :3]
            elif ch != 3:
                return None
        else:
            return None
        if not arr.flags["C_CONTIGUOUS"]:
            arr = np.ascontiguousarray(arr)
        return arr
    except Exception:
        return frame


def _frame_stats(frame: Any) -> tuple[float, float]:
    """Return ``(mean, std)`` on a strided subsample of ``frame``."""
    try:
        import numpy as np
        arr = np.asarray(frame)
        sample = arr[::8, ::8] if arr.ndim >= 2 else arr
        return float(np.mean(sample)), float(np.std(sample))
    except Exception:
        return 0.0, 0.0


def _frame_diff(frame_a: Any, frame_b: Any) -> float:
    """Return mean absolute pixel difference on a strided subsample."""
    try:
        import numpy as np
        a = np.asarray(frame_a)[::8, ::8].astype(np.int16)
        b = np.asarray(frame_b)[::8, ::8].astype(np.int16)
        if a.shape != b.shape:
            return 255.0
        return float(np.mean(np.abs(a - b)))
    except Exception:
        return 0.0


def is_blank_or_flat_frame(frame: Any) -> bool:
    """Return True if ``frame`` is solid black, solid gray, or totally flat."""
    mean_v, std_v = _frame_stats(frame)
    return (mean_v < 2.0 and std_v < 1.5) or (std_v < 0.8)


def is_valid_frame(frame: Any) -> bool:
    """Return True if ``frame`` is a non-None, non-empty image buffer."""
    if frame is None:
        return False
    size = getattr(frame, "size", 0)
    if size is None or int(size) <= 0:
        return False
    shape = getattr(frame, "shape", ())
    if len(shape) < 2:
        return False
    return int(shape[0]) > 0 and int(shape[1]) > 0


def validate_cv2(cv2_mod: Any = None) -> tuple[bool, Any, str]:
    """Validate that OpenCV imports cleanly and exposes ``VideoCapture``."""
    try:
        mod = cv2_mod
        if mod is None:
            import cv2 as mod  # type: ignore
    except Exception as exc:
        return False, None, f"OpenCV (cv2) import failed: {exc}"

    cv2_file = getattr(mod, "__file__", None) or "<namespace/unknown>"
    cv2_ver = getattr(mod, "__version__", None) or "<unknown>"
    if not hasattr(mod, "VideoCapture"):
        return (
            False,
            mod,
            f"Broken cv2 module (missing VideoCapture): __file__={cv2_file}, __version__={cv2_ver}",
        )
    return True, mod, f"cv2 OK: __file__={cv2_file}, __version__={cv2_ver}"


def get_backend_candidates(cv2_mod: Any, platform_name: Optional[str] = None) -> list[tuple[str, int | None]]:
    """Return ordered ``(backend_name, backend_const)`` candidates for the OS.

    Windows strictly prefers ``CAP_DSHOW -> CAP_MSMF -> CAP_ANY``.
    """
    plat = (platform_name if platform_name is not None else sys.platform).lower()
    candidates: list[tuple[str, int | None]] = []
    seen_vals: set[int | None] = set()

    if plat == "win32":
        attrs = ("CAP_DSHOW", "CAP_MSMF", "CAP_ANY")
    elif plat == "darwin":
        attrs = ("CAP_AVFOUNDATION", "CAP_ANY")
    else:
        attrs = ("CAP_V4L2", "CAP_ANY")

    for attr in attrs:
        val = getattr(cv2_mod, attr, None)
        if val is not None and val not in seen_vals:
            candidates.append((attr, val))
            seen_vals.add(val)

    if not candidates:
        candidates.append(("DEFAULT", None))

    return candidates


def actionable_camera_error(
    platform_name: Optional[str] = None,
    attempted: Optional[list[str]] = None,
    cv2_error: str = "",
) -> str:
    """Build a clear, actionable user-facing camera failure message."""
    if cv2_error:
        return (
            f"Camera unavailable: {cv2_error}. "
            "Reinstall OpenCV: pip uninstall opencv-python && pip install opencv-contrib-python"
        )
    plat = (platform_name if platform_name is not None else sys.platform).lower()
    tried_str = f" (tried: {', '.join(attempted[:8])})" if attempted else ""
    if plat == "win32":
        return (
            f"No working camera found{tried_str}. "
            "Check Windows Settings -> Privacy & security -> Camera -> "
            "'Let desktop apps access your camera', close any other app using the webcam "
            "(Zoom/Teams/Browser), and verify the webcam is connected."
        )
    if plat == "darwin":
        return (
            f"No working camera found{tried_str}. "
            "Check System Settings -> Privacy & Security -> Camera permission and "
            "ensure no other app is holding the webcam."
        )
    return (
        f"No working camera found{tried_str}. "
        "Check /dev/video* permissions, close any other app holding the webcam, "
        "and verify the camera is connected."
    )


def apply_capture_properties(
    cv2_mod: Any,
    cap: Any,
    width: int,
    height: int,
    fps: int,
    *,
    platform_name: Optional[str] = None,
) -> None:
    """Apply practical low-latency capture properties safely.

    On Windows DirectShow/MSMF, forcing CAP_PROP_BUFFERSIZE or CAP_PROP_FPS
    before the first read can stall or produce empty frames on several laptop
    webcams, so Windows only sets width/height (with a native-defaults retry
    in ``_open_device`` if warm-up fails).
    """
    plat = (platform_name if platform_name is not None else sys.platform).lower()
    prop_buf = getattr(cv2_mod, "CAP_PROP_BUFFERSIZE", None)
    prop_rgb = getattr(cv2_mod, "CAP_PROP_CONVERT_RGB", None)
    prop_w = getattr(cv2_mod, "CAP_PROP_FRAME_WIDTH", None)
    prop_h = getattr(cv2_mod, "CAP_PROP_FRAME_HEIGHT", None)
    prop_fps = getattr(cv2_mod, "CAP_PROP_FPS", None)
    pairs = (
        ((prop_rgb, 1), (prop_w, width), (prop_h, height))
        if plat == "win32"
        else ((prop_buf, 1), (prop_w, width), (prop_h, height), (prop_fps, fps))
    )
    for prop, val in pairs:
        if prop is None or not val:
            continue
        try:
            cap.set(prop, val)
        except Exception:
            pass


def _safe_release(cap: Any) -> None:
    if cap is None:
        return
    try:
        cap.release()
    except Exception:
        pass


def _mark_readonly(frame: Any) -> Any:
    """Mark a numpy frame read-only so shared consumers never mutate it in place."""
    if frame is None:
        return None
    setflags = getattr(frame, "setflags", None)
    if callable(setflags):
        try:
            setflags(write=False)
        except Exception:
            pass
    return frame


def _default_get_camera_index() -> int:
    try:
        from memory.config_manager import get_camera_index
        idx = get_camera_index()
        return int(idx) if idx is not None else 0
    except Exception:
        return 0


class CameraManager:
    """Reference-counted, thread-safe shared webcam hub."""

    def __init__(
        self,
        *,
        cv2_mod: Any = None,
        platform_name: Optional[str] = None,
        get_index_fn: Optional[Callable[[], int]] = None,
        warmup_timeout: float = _WARMUP_TIMEOUT_SEC,
        max_consecutive_failures: int = _MAX_CONSECUTIVE_FAILURES,
        max_reconnect_attempts: int = _MAX_RECONNECT_ATTEMPTS,
        reconnect_backoffs: tuple[float, ...] = _RECONNECT_BACKOFFS,
    ):
        self._cv2_override = cv2_mod
        self._platform_name = platform_name
        self._get_index_fn = get_index_fn or _default_get_camera_index
        self._warmup_timeout = max(0.2, float(warmup_timeout))
        self._max_consecutive_failures = max(1, int(max_consecutive_failures))
        self._max_reconnect_attempts = max(0, int(max_reconnect_attempts))
        self._reconnect_backoffs = reconnect_backoffs or (0.5,)

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._stop_event = threading.Event()
        self._switch_event = threading.Event()

        self._consumers: set[str] = set()
        self._state: str = STATE_IDLE
        self._detail: str = ""
        self._thread: Optional[threading.Thread] = None

        self._target_index: int = 0
        self._opened_index: Optional[int] = None
        self._opened_backend: str = ""
        self._reading_from_vcam: bool = False
        self._width: int = _DEFAULT_WIDTH
        self._height: int = _DEFAULT_HEIGHT
        self._fps: int = _DEFAULT_FPS
        self._strict_index: bool = False

        self._latest_frame: Any = None
        self._frame_id: int = 0
        self._latest_ts: float = 0.0

        self._vcam_fd: Optional[int] = None
        self._listeners: list[StateListener] = []

    # ── State & Introspection ─────────────────────────────────────────────────

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    @property
    def last_error(self) -> str:
        with self._lock:
            return self._detail if self._state == STATE_ERROR else ""

    @property
    def is_running(self) -> bool:
        with self._lock:
            return bool(self._thread is not None and self._thread.is_alive() and not self._stop_event.is_set())

    def get_state(self) -> tuple[str, str]:
        with self._lock:
            return self._state, self._detail

    def get_active_consumers(self) -> set[str]:
        with self._lock:
            return set(self._consumers)

    def get_active_indices(self) -> set[int]:
        with self._lock:
            if self._opened_index is not None and self._state in (
                STATE_STARTING,
                STATE_ACTIVE,
                STATE_RECONNECTING,
            ):
                return {int(self._opened_index)}
            return set()

    def get_opened_info(self) -> dict[str, Any]:
        with self._lock:
            return {
                "state": self._state,
                "detail": self._detail,
                "index": self._opened_index,
                "backend": self._opened_backend,
                "reading_from_vcam": self._reading_from_vcam,
                "consumers": sorted(self._consumers),
                "frame_id": self._frame_id,
                "timestamp": self._latest_ts,
            }

    def add_state_listener(self, cb: StateListener) -> None:
        with self._lock:
            if cb not in self._listeners:
                self._listeners.append(cb)

    def remove_state_listener(self, cb: StateListener) -> None:
        with self._lock:
            if cb in self._listeners:
                self._listeners.remove(cb)

    def _set_state(self, state: str, detail: str = "") -> None:
        with self._lock:
            changed = (state != self._state) or (detail != self._detail)
            self._state = state
            self._detail = detail
            listeners = list(self._listeners) if changed else []
            self._cond.notify_all()
        for cb in listeners:
            try:
                cb(state, detail)
            except Exception as exc:
                log.debug("Camera state listener error: %s", exc)

    # ── Reference-counted Subscription API ────────────────────────────────────

    def acquire(
        self,
        consumer_name: str,
        camera_index: Optional[int] = None,
        *,
        width: int = _DEFAULT_WIDTH,
        height: int = _DEFAULT_HEIGHT,
        fps: int = _DEFAULT_FPS,
        strict_index: bool = False,
    ) -> bool:
        """Subscribe ``consumer_name`` to the single shared camera stream.

        On 0 -> 1 transition, starts the capture thread (non-blocking) and
        transitions state to ``"starting"``. Subsequent consumers reuse the
        exact same live frame stream without opening another VideoCapture.
        """
        name = str(consumer_name or "").strip()
        if not name:
            return False

        wait_old_thread: Optional[threading.Thread] = None
        with self._lock:
            if not self._consumers and self._thread is not None and self._thread.is_alive():
                cur = threading.current_thread()
                if self._thread != cur:
                    wait_old_thread = self._thread
        if wait_old_thread is not None:
            try:
                wait_old_thread.join(timeout=1.5)
            except Exception:
                pass

        start_new = False
        switch_needed = False

        with self._lock:
            was_empty = len(self._consumers) == 0
            self._consumers.add(name)

            if was_empty or self._thread is None or not self._thread.is_alive():
                desired_idx = int(camera_index) if camera_index is not None else int(self._get_index_fn())
                self._target_index = desired_idx
                self._width = int(width or _DEFAULT_WIDTH)
                self._height = int(height or _DEFAULT_HEIGHT)
                self._fps = int(fps or _DEFAULT_FPS)
                self._strict_index = bool(strict_index)
                self._stop_event.clear()
                self._switch_event.clear()
                self._state = STATE_STARTING
                self._detail = f"Opening camera {desired_idx}..."
                listeners = list(self._listeners)
                start_new = True
                t = threading.Thread(target=self._capture_loop, daemon=True, name="bt-camera-manager")
                self._thread = t
                self._cond.notify_all()
            else:
                listeners = []
                if camera_index is not None and int(camera_index) != self._target_index:
                    self._target_index = int(camera_index)
                    self._switch_event.set()
                    switch_needed = True

        if start_new:
            for cb in listeners:
                try:
                    cb(STATE_STARTING, f"Opening camera {self._target_index}...")
                except Exception:
                    pass
            log.info("CameraManager acquire(%r): starting shared capture thread (index=%d)", name, self._target_index)
            t.start()
        else:
            log.info(
                "CameraManager acquire(%r): joined existing stream (consumers=%d%s)",
                name,
                len(self.get_active_consumers()),
                ", switching device" if switch_needed else "",
            )
        return True

    def release(self, consumer_name: str, join_timeout: float = 2.0) -> None:
        """Unsubscribe ``consumer_name``.

        Camera stays alive while other consumers remain. Only on 1 -> 0 does
        the capture thread stop and release the hardware camera.
        """
        name = str(consumer_name or "").strip()
        if not name:
            return

        thread_to_join: Optional[threading.Thread] = None
        should_notify_idle = False
        listeners: list[StateListener] = []

        with self._lock:
            self._consumers.discard(name)
            remaining = len(self._consumers)
            if remaining == 0:
                self._stop_event.set()
                self._cond.notify_all()
                cur = threading.current_thread()
                if self._thread is not None and self._thread.is_alive() and self._thread != cur:
                    thread_to_join = self._thread
                elif self._thread is None or not self._thread.is_alive():
                    self._thread = None
                    if self._state != STATE_IDLE:
                        self._state = STATE_IDLE
                        self._detail = ""
                        listeners = list(self._listeners)
                        should_notify_idle = True
            else:
                self._cond.notify_all()

        if remaining > 0:
            log.info("CameraManager release(%r): keeping stream alive (%d remaining)", name, remaining)
            return

        log.info("CameraManager release(%r): last consumer left — stopping camera", name)
        if thread_to_join is not None:
            try:
                thread_to_join.join(timeout=join_timeout)
            except Exception:
                pass
            with self._lock:
                if not self._consumers and self._thread is thread_to_join and not thread_to_join.is_alive():
                    self._thread = None

        if should_notify_idle:
            for cb in listeners:
                try:
                    cb(STATE_IDLE, "")
                except Exception:
                    pass

    def set_camera_index(self, new_index: int) -> None:
        """Live-switch the active camera index for all current consumers."""
        idx = int(new_index)
        with self._lock:
            self._target_index = idx
            if self._consumers and self._thread is not None and self._thread.is_alive():
                self._switch_event.set()
                self._cond.notify_all()

    def release_all(self, join_timeout: float = 2.0) -> None:
        """Alias for ``shutdown()`` — release all subscribers and close camera hardware."""
        self.shutdown(join_timeout=join_timeout)

    def capture_snapshot(
        self,
        consumer_name: str = "show_bt",
        warmup_frames: int = 4,
        timeout: float = 4.5,
    ) -> tuple[Any, str]:
        """Grab 1 fresh, UN-MIRRORED BGR webcam frame and release immediately.

        If no other consumer is holding the camera open, discards the first
        ``warmup_frames`` frames (default 4) so auto-exposure settles, then
        releases ``consumer_name`` in a ``finally`` block so the LED turns off.
        Never falls back to screen capture.
        """
        was_active = bool(self.get_active_consumers())
        if not self.acquire(consumer_name):
            return None, "Camera unavailable — could not acquire webcam."
        try:
            deadline = time.monotonic() + max(0.5, float(timeout))
            need = max(1, int(warmup_frames)) if not was_active else 1
            cur_id = int(self.get_opened_info().get("frame_id", 0) or 0) if was_active else 0
            last_frame = None
            for _ in range(need):
                rem = max(0.1, deadline - time.monotonic())
                fid, fr, _ts = self.get_latest_frame(
                    last_frame_id=cur_id,
                    timeout=rem,
                    copy=True,
                    consumer_name=consumer_name,
                )
                if fr is None:
                    break
                cur_id = fid
                last_frame = fr
            if last_frame is not None and is_valid_frame(last_frame):
                return last_frame, ""
            state, detail = self.get_state()
            return None, detail or f"Camera unavailable — could not capture webcam frame (state={state})."
        except Exception as exc:
            return None, f"Camera unavailable — could not capture webcam frame ({exc})."
        finally:
            try:
                self.release(consumer_name, join_timeout=1.5)
            except Exception:
                pass

    def shutdown(self, join_timeout: float = 2.0) -> None:
        """Force-unsubscribe all consumers and release the camera on app exit."""
        thread_to_join: Optional[threading.Thread] = None
        with self._lock:
            self._consumers.clear()
            self._stop_event.set()
            self._cond.notify_all()
            cur = threading.current_thread()
            if self._thread is not None and self._thread.is_alive() and self._thread != cur:
                thread_to_join = self._thread
        if thread_to_join is not None:
            try:
                thread_to_join.join(timeout=join_timeout)
            except Exception:
                pass
        with self._lock:
            if not self._consumers:
                self._thread = None
                self._opened_index = None
                self._opened_backend = ""
                self._latest_frame = None
                self._state = STATE_IDLE
                self._detail = ""

    # ── Frame Consumption API ─────────────────────────────────────────────────

    def get_latest_frame(
        self,
        last_frame_id: int = 0,
        timeout: float = 0.0,
        *,
        copy: bool = False,
        consumer_name: Optional[str] = None,
    ) -> tuple[int, Any, float]:
        """Return ``(frame_id, frame_or_None, monotonic_ts)``.

        When ``timeout > 0``, blocks until a frame newer than ``last_frame_id``
        arrives, the stream stops/errors, or ``consumer_name`` unsubscribes.
        Returned frames are read-only numpy arrays unless ``copy=True``.
        Slow consumers automatically drop intermediate frames and receive the newest one.
        """
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._cond:
            while True:
                if self._frame_id > last_frame_id and self._latest_frame is not None:
                    frame = self._latest_frame
                    if copy and hasattr(frame, "copy"):
                        frame = frame.copy()
                    return self._frame_id, frame, self._latest_ts
                if self._stop_event.is_set():
                    return self._frame_id, None, self._latest_ts
                if consumer_name is not None and consumer_name not in self._consumers:
                    return self._frame_id, None, self._latest_ts
                if self._state in (STATE_IDLE, STATE_ERROR):
                    return self._frame_id, None, self._latest_ts
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return self._frame_id, None, self._latest_ts
                self._cond.wait(timeout=min(remaining, 0.2))

    def wait_for_frame(
        self,
        timeout: float = 3.0,
        min_frame_id: int = 0,
        *,
        copy: bool = False,
        consumer_name: Optional[str] = None,
    ) -> tuple[int, Any, float]:
        """Wait up to ``timeout`` seconds for a valid frame newer than ``min_frame_id``."""
        return self.get_latest_frame(
            last_frame_id=min_frame_id,
            timeout=timeout,
            copy=copy,
            consumer_name=consumer_name,
        )

    def probe_indices(
        self,
        max_indices: int = 6,
        win_names: Optional[list[str]] = None,
    ) -> list[dict[str, Any]]:
        """Safely probe inactive camera indices using OS backend fallbacks.

        Never opens or disrupts the currently active camera index.
        """
        ok, cv2_mod, _ = validate_cv2(self._cv2_override)
        if not ok or cv2_mod is None:
            return []

        plat = (self._platform_name if self._platform_name is not None else sys.platform).lower()
        active = self.get_active_indices()
        cameras: list[dict[str, Any]] = []
        seen: set[int] = set()
        names = win_names or []

        for act_idx in sorted(active):
            label = names[act_idx] if act_idx < len(names) else f"Camera {act_idx} (active)"
            cameras.append({"index": act_idx, "name": label, "path": str(act_idx)})
            seen.add(act_idx)

        backends = get_backend_candidates(cv2_mod, plat)
        limit = min(int(max_indices), max(2, len(names) if names else int(max_indices)))
        consecutive_misses = 0

        for i in range(limit):
            if i in seen:
                consecutive_misses = 0
                continue
            found = False
            opened_any = False
            for b_name, b_val in backends:
                cap = None
                try:
                    cap = cv2_mod.VideoCapture(i) if b_val is None else cv2_mod.VideoCapture(i, b_val)
                    if cap is not None and cap.isOpened():
                        opened_any = True
                        apply_capture_properties(cv2_mod, cap, self._width, self._height, self._fps, platform_name=plat)
                        ret, frame = cap.read()
                        if ret and is_valid_frame(frame):
                            label = names[i] if i < len(names) else f"Camera {i}"
                            cameras.append({"index": i, "name": label, "path": str(i)})
                            seen.add(i)
                            found = True
                            break
                except Exception as exc:
                    log.debug("Camera probe failed (index=%d, backend=%s): %s", i, b_name, exc)
                finally:
                    _safe_release(cap)
            if not found and opened_any and i not in seen:
                # Device exists even if driver needed longer warm-up than a single probe read
                label = names[i] if i < len(names) else f"Camera {i}"
                cameras.append({"index": i, "name": label, "path": str(i)})
                seen.add(i)
                found = True
            if found:
                consecutive_misses = 0
            else:
                consecutive_misses += 1
                if plat == "win32" and not names and consecutive_misses >= 2:
                    break

        cameras.sort(key=lambda c: c["index"])
        return cameras

    # ── Internal Open & Capture Loop ──────────────────────────────────────────

    def _open_device(
        self,
        cv2_mod: Any,
        requested_index: int,
        width: int,
        height: int,
        fps: int,
        *,
        probe_fallback: bool = True,
    ) -> tuple[Any, Optional[int], str, Any, bool, list[str]]:
        """Open a camera with OS backend fallbacks and warm-up frame validation.

        Returns ``(cap, index, backend_name, first_frame, reading_from_vcam, attempted_log)``.
        """
        plat = (self._platform_name if self._platform_name is not None else sys.platform).lower()
        backends = get_backend_candidates(cv2_mod, plat)

        # Fail fast on Windows if Camera privacy settings explicitly block desktop apps
        if plat == "win32" and self._cv2_override is None:
            allowed, reason = check_windows_camera_privacy()
            if not allowed:
                log.error("%s", reason)
                return None, None, "", None, False, [reason]

        indices: list[int] = [int(requested_index)]
        if probe_fallback:
            if int(requested_index) != 0:
                indices.append(0)
            for extra in range(_MAX_PROBE_INDICES):
                if extra not in indices:
                    indices.append(extra)

        attempted: list[str] = []
        # Track best non-live candidate so we prefer:
        #   1) live changing video (not flat, motion_diff >= 0.05)
        #   2) non-flat static image (e.g. virtual cam placeholder or still scene)
        #   3) blank/flat frame (closed shutter / dim room)
        fallback_candidate: Optional[tuple[Any, int, str, Any]] = None
        fallback_tier = 99  # lower is better

        def _consider_candidate(cand_cap: Any, cand_idx: int, cand_backend: str, raw_first: Any) -> Optional[tuple[Any, int, str, Any]]:
            nonlocal fallback_candidate, fallback_tier
            norm = normalize_bgr_frame(raw_first, cv2_mod)
            if norm is None:
                return None
            mean_v, std_v = _frame_stats(norm)
            is_flat = is_blank_or_flat_frame(norm)
            motion_diff = 0.0
            got_second = False
            # On Windows, take a quick follow-up read to detect frozen/static virtual-cam placeholders
            if plat == "win32" and not self._stop_event.is_set():
                try:
                    self._stop_event.wait(0.05)
                    ret2, frame2 = cand_cap.read()
                    if ret2 and is_valid_frame(frame2):
                        norm2 = normalize_bgr_frame(frame2, cv2_mod)
                        if norm2 is not None:
                            got_second = True
                            motion_diff = _frame_diff(norm, norm2)
                            m2, s2 = _frame_stats(norm2)
                            if not is_blank_or_flat_frame(norm2):
                                norm, mean_v, std_v, is_flat = norm2, m2, s2, False
                except Exception:
                    pass
            is_live = (not is_flat) and (plat != "win32" or not got_second or motion_diff >= 0.05)
            log.info(
                "Camera candidate idx=%d backend=%s shape=%s dtype=%s mean=%.1f std=%.1f diff=%.2f flat=%s live=%s",
                cand_idx,
                cand_backend,
                getattr(norm, "shape", "?"),
                getattr(norm, "dtype", "?"),
                mean_v,
                std_v,
                motion_diff,
                is_flat,
                is_live,
            )
            if is_live:
                if fallback_candidate is not None:
                    _safe_release(fallback_candidate[0])
                    fallback_candidate = None
                return cand_cap, cand_idx, cand_backend, norm
            tier = 2 if not is_flat else 3
            if fallback_candidate is None or tier < fallback_tier:
                if fallback_candidate is not None:
                    _safe_release(fallback_candidate[0])
                fallback_candidate = (cand_cap, cand_idx, cand_backend, norm)
                fallback_tier = tier
            else:
                _safe_release(cand_cap)
            return None

        for idx in indices:
            if self._stop_event.is_set():
                break
            for b_name, b_val in backends:
                if self._stop_event.is_set():
                    break
                tag = f"idx={idx}/{b_name}"
                attempted.append(tag)
                cap = None
                try:
                    cap = cv2_mod.VideoCapture(idx) if b_val is None else cv2_mod.VideoCapture(idx, b_val)
                    if cap is None or not cap.isOpened():
                        log.debug("Camera open failed (%s): isOpened=False", tag)
                        _safe_release(cap)
                        continue

                    apply_capture_properties(cv2_mod, cap, width, height, fps, platform_name=plat)

                    # Warm-up verification: confirm real non-empty frame arrives
                    first_frame = self._warmup_read(cap)
                    if first_frame is not None:
                        winner = _consider_candidate(cap, idx, b_name, first_frame)
                        if winner is not None:
                            w_cap, w_idx, w_back, w_frame = winner
                            log.info(
                                "Camera opened successfully: index=%d backend=%s shape=%s",
                                w_idx,
                                w_back,
                                getattr(w_frame, "shape", "?"),
                            )
                            return w_cap, w_idx, w_back, w_frame, False, attempted
                        cap = None
                        continue

                    log.warning(
                        "Camera %s returned isOpened=True but delivered no valid frame within %.1fs; trying fallback",
                        tag,
                        self._warmup_timeout,
                    )
                    _safe_release(cap)
                    cap = None

                    # On Windows, some webcams reject requested 640x480 and emit no frames;
                    # retry once using the camera driver's native defaults (no cap.set calls).
                    if plat == "win32" and not self._stop_event.is_set():
                        retry_cap = None
                        try:
                            retry_cap = cv2_mod.VideoCapture(idx) if b_val is None else cv2_mod.VideoCapture(idx, b_val)
                            if retry_cap is not None and retry_cap.isOpened():
                                first_frame = self._warmup_read(retry_cap)
                                if first_frame is not None:
                                    winner = _consider_candidate(retry_cap, idx, b_name, first_frame)
                                    if winner is not None:
                                        w_cap, w_idx, w_back, w_frame = winner
                                        log.info(
                                            "Camera opened with native defaults: index=%d backend=%s shape=%s",
                                            w_idx,
                                            w_back,
                                            getattr(w_frame, "shape", "?"),
                                        )
                                        return w_cap, w_idx, w_back, w_frame, False, attempted
                                    retry_cap = None
                            _safe_release(retry_cap)
                        except Exception as exc:
                            log.warning("Camera native-defaults retry exception (%s): %s", tag, exc)
                            _safe_release(retry_cap)
                except Exception as exc:
                    log.warning("Camera open exception (%s): %s", tag, exc)
                    _safe_release(cap)

        # If only a valid blank/flat candidate responded (e.g. closed shutter or dim room), use it
        if fallback_candidate is not None and not self._stop_event.is_set():
            f_cap, f_idx, f_back, f_frame = fallback_candidate
            log.warning(
                "Using fallback camera (blank/flat warm-up frame): index=%d backend=%s shape=%s",
                f_idx,
                f_back,
                getattr(f_frame, "shape", "?"),
            )
            return f_cap, f_idx, f_back, f_frame, False, attempted
        if fallback_candidate is not None:
            _safe_release(fallback_candidate[0])

        # Linux virtual loopback fallback (/dev/video10)
        if plat.startswith("linux") and os.path.exists("/dev/video10") and not self._stop_event.is_set():
            cap = None
            attempted.append("/dev/video10")
            try:
                cap = cv2_mod.VideoCapture("/dev/video10")
                if cap is not None and cap.isOpened():
                    first_frame = self._warmup_read(cap)
                    if first_frame is not None:
                        log.info("Camera opened via Linux loopback /dev/video10")
                        return cap, requested_index, "V4L2_LOOPBACK", first_frame, True, attempted
            except Exception as exc:
                log.debug("Loopback /dev/video10 open failed: %s", exc)
            _safe_release(cap)

        return None, None, "", None, False, attempted

    def _warmup_read(self, cap: Any) -> Any:
        """Read until a non-empty frame arrives or warm-up timeout expires."""
        deadline = time.monotonic() + self._warmup_timeout
        reads = 0
        while reads < _WARMUP_MAX_READS and time.monotonic() < deadline and not self._stop_event.is_set():
            reads += 1
            try:
                ret, frame = cap.read()
            except Exception:
                ret, frame = False, None
            if ret and is_valid_frame(frame):
                return frame
            if self._stop_event.wait(_WARMUP_RETRY_SLEEP):
                break
        return None

    def _publish_frame(self, frame: Any, cv2_mod: Any = None) -> None:
        norm = normalize_bgr_frame(frame, cv2_mod) if cv2_mod is not None else frame
        ro = _mark_readonly(norm)
        with self._cond:
            self._frame_id += 1
            self._latest_frame = ro
            self._latest_ts = time.monotonic()
            self._cond.notify_all()

    def _broadcast_vcam_linux(self, cv2_mod: Any, frame: Any) -> None:
        """Optionally mirror live frames to /dev/video10 on Linux only."""
        plat = (self._platform_name if self._platform_name is not None else sys.platform).lower()
        if not plat.startswith("linux") or self._reading_from_vcam or frame is None:
            return
        try:
            if self._vcam_fd is None:
                if os.path.exists("/dev/video10"):
                    self._vcam_fd = os.open("/dev/video10", os.O_WRONLY | os.O_NONBLOCK)
                else:
                    return
            h, w = frame.shape[:2]
            v_fr = cv2_mod.resize(frame, (640, 480)) if (w, h) != (640, 480) else frame
            os.write(self._vcam_fd, cv2_mod.cvtColor(v_fr, cv2_mod.COLOR_BGR2BGRA).tobytes())
        except (BlockingIOError, InterruptedError):
            pass
        except Exception:
            self._close_vcam_fd()

    def _close_vcam_fd(self) -> None:
        if self._vcam_fd is not None:
            try:
                os.close(self._vcam_fd)
            except Exception:
                pass
            self._vcam_fd = None

    def _capture_loop(self) -> None:
        cap = None
        final_state = STATE_IDLE
        final_detail = ""
        try:
            ok, cv2_mod, diag = validate_cv2(self._cv2_override)
            if not ok or cv2_mod is None:
                final_state = STATE_ERROR
                final_detail = actionable_camera_error(self._platform_name, cv2_error=diag)
                log.error("%s", final_detail)
                return

            with self._lock:
                req_idx = self._target_index
                width = self._width
                height = self._height
                fps = self._fps
                strict_idx = self._strict_index

            cap, opened_idx, backend_name, first_frame, is_vcam, attempted = self._open_device(
                cv2_mod, req_idx, width, height, fps, probe_fallback=(not strict_idx)
            )
            if self._stop_event.is_set():
                return
            if cap is None:
                final_state = STATE_ERROR
                if attempted and len(attempted) == 1 and "Windows" in attempted[0] and "turned OFF" in attempted[0]:
                    final_detail = attempted[0]
                else:
                    final_detail = actionable_camera_error(self._platform_name, attempted=attempted)
                log.error("%s", final_detail)
                return

            with self._lock:
                self._opened_index = opened_idx
                self._opened_backend = backend_name
                self._reading_from_vcam = is_vcam

            self._broadcast_vcam_linux(cv2_mod, first_frame)
            self._publish_frame(first_frame)
            detail = (
                f"Camera {opened_idx} active ({backend_name})"
                if not is_vcam
                else "Camera active via loopback (/dev/video10)"
            )
            self._set_state(STATE_ACTIVE, detail)

            consecutive_failures = 0
            reconnect_attempts = 0

            while not self._stop_event.is_set():
                # Handle live device switch request cleanly without dropping consumers
                if self._switch_event.is_set():
                    self._switch_event.clear()
                    with self._lock:
                        new_idx = self._target_index
                        width = self._width
                        height = self._height
                        fps = self._fps
                    log.info("Switching shared camera to index %d", new_idx)
                    self._set_state(STATE_STARTING, f"Switching to camera {new_idx}...")
                    _safe_release(cap)
                    cap = None
                    self._close_vcam_fd()
                    cap, opened_idx, backend_name, first_frame, is_vcam, attempted = self._open_device(
                        cv2_mod, new_idx, width, height, fps, probe_fallback=False
                    )
                    if self._stop_event.is_set():
                        break
                    if cap is None:
                        final_state = STATE_ERROR
                        final_detail = actionable_camera_error(self._platform_name, attempted=attempted)
                        log.error("%s", final_detail)
                        return
                    with self._lock:
                        self._opened_index = opened_idx
                        self._opened_backend = backend_name
                        self._reading_from_vcam = is_vcam
                    consecutive_failures = 0
                    reconnect_attempts = 0
                    self._broadcast_vcam_linux(cv2_mod, first_frame)
                    self._publish_frame(first_frame)
                    self._set_state(STATE_ACTIVE, f"Camera {opened_idx} active ({backend_name})")
                    continue

                if cap is None or not cap.isOpened():
                    ret, frame = False, None
                else:
                    try:
                        ret, frame = cap.read()
                    except Exception as exc:
                        log.debug("Camera read exception: %s", exc)
                        ret, frame = False, None

                if ret and is_valid_frame(frame):
                    consecutive_failures = 0
                    reconnect_attempts = 0
                    self._broadcast_vcam_linux(cv2_mod, frame)
                    self._publish_frame(frame, cv2_mod)
                    continue

                consecutive_failures += 1
                if consecutive_failures < self._max_consecutive_failures:
                    if self._stop_event.wait(0.02):
                        break
                    continue

                # Bounded-backoff reconnect after sustained read failures
                _safe_release(cap)
                cap = None
                self._close_vcam_fd()

                if reconnect_attempts >= self._max_reconnect_attempts:
                    final_state = STATE_ERROR
                    final_detail = actionable_camera_error(
                        self._platform_name,
                        attempted=[f"idx={req_idx} (lost feed after {reconnect_attempts} reconnects)"],
                    )
                    log.error("%s", final_detail)
                    return

                backoff = self._reconnect_backoffs[min(reconnect_attempts, len(self._reconnect_backoffs) - 1)]
                reconnect_attempts += 1
                self._set_state(
                    STATE_RECONNECTING,
                    f"Camera interrupted — reconnecting ({reconnect_attempts}/{self._max_reconnect_attempts})...",
                )
                log.warning(
                    "Camera read failed %d times in a row; reconnecting attempt %d/%d in %.1fs",
                    consecutive_failures,
                    reconnect_attempts,
                    self._max_reconnect_attempts,
                    backoff,
                )
                if self._stop_event.wait(backoff):
                    break

                with self._lock:
                    req_idx = self._target_index
                    width = self._width
                    height = self._height
                    fps = self._fps

                cap, opened_idx, backend_name, first_frame, is_vcam, attempted = self._open_device(
                    cv2_mod, req_idx, width, height, fps, probe_fallback=True
                )
                if self._stop_event.is_set():
                    break
                if cap is not None:
                    with self._lock:
                        self._opened_index = opened_idx
                        self._opened_backend = backend_name
                        self._reading_from_vcam = is_vcam
                    consecutive_failures = 0
                    self._broadcast_vcam_linux(cv2_mod, first_frame)
                    self._publish_frame(first_frame)
                    self._set_state(STATE_ACTIVE, f"Camera {opened_idx} active ({backend_name})")
                else:
                    consecutive_failures = self._max_consecutive_failures

        except Exception as exc:
            final_state = STATE_ERROR
            final_detail = f"Camera capture loop error: {exc}"
            log.exception("Unhandled error in CameraManager capture loop")
        finally:
            _safe_release(cap)
            self._close_vcam_fd()
            with self._lock:
                self._opened_index = None
                self._opened_backend = ""
                self._reading_from_vcam = False
                self._latest_frame = None
                if final_state == STATE_ERROR:
                    # Drop stale consumers so the next explicit toggle starts cleanly (0 -> 1)
                    self._consumers.clear()
                    self._stop_event.set()
                if self._thread is threading.current_thread():
                    self._thread = None
                self._cond.notify_all()
            self._set_state(final_state, final_detail)


# ── Process-wide Singleton ────────────────────────────────────────────────────

_singleton_lock = threading.Lock()
_singleton_instance: Optional[CameraManager] = None


def get_camera_manager() -> CameraManager:
    """Return the global shared ``CameraManager`` singleton."""
    global _singleton_instance
    if _singleton_instance is None:
        with _singleton_lock:
            if _singleton_instance is None:
                _singleton_instance = CameraManager()
    return _singleton_instance


def _shutdown_on_exit() -> None:
    mgr = _singleton_instance
    if mgr is not None:
        try:
            mgr.shutdown(join_timeout=1.5)
        except Exception:
            pass


atexit.register(_shutdown_on_exit)
