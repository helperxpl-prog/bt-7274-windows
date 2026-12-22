"""Lightweight presence-based media auto-pause controller for BT-7274.

Subscribes to the shared ``CameraManager`` as consumer ``"auto_pause"`` at ~1 FPS,
downscales frames to 320x240 grayscale, and runs OpenCV's built-in Haar cascade
face detector (zero extra dependencies, minimal CPU/thermals).

Behavior:
    - 15s debounce before marking user AWAY.
    - When AWAY and active media is Playing: pauses media and sets
      ``paused_by_presence = True`` (never overrides manual user pauses).
    - When PRESENT again (2 consecutive detections): resumes ONLY if
      ``paused_by_presence`` is True, then clears the flag.
    - Releasing/toggling OFF immediately unsubscribes ``"auto_pause"`` so the
      webcam LED turns off when no other consumer needs the camera.
    - Zero chat / activity log spam.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from typing import Callable, Optional

STATUS_OFF = "OFF"
STATUS_PRESENT = "WATCHING · PRESENT"
STATUS_AWAY_PAUSED = "AWAY · PAUSED"
STATUS_NO_CAMERA = "NO CAMERA"

CONSUMER_NAME = "auto_pause"
AWAY_DEBOUNCE_SEC = 15.0
PRESENT_CONFIRM_FRAMES = 2
POLL_INTERVAL_SEC = 1.0


def find_haar_cascade_path(cv2_mod=None) -> str:
    """Locate ``haarcascade_frontalface_default.xml`` across source and PyInstaller bundles."""
    candidates: list[str] = []
    if cv2_mod is not None:
        data_obj = getattr(cv2_mod, "data", None)
        hc_dir = getattr(data_obj, "haarcascades", "") if data_obj is not None else ""
        if hc_dir:
            candidates.append(os.path.join(hc_dir, "haarcascade_frontalface_default.xml"))
    meipass = getattr(sys, "_MEIPASS", "")
    if meipass:
        candidates.append(os.path.join(meipass, "cv2", "data", "haarcascade_frontalface_default.xml"))
    for p in candidates:
        if p and os.path.isfile(p):
            return p
    return ""


class PresenceMonitor:
    """Reference-counted shared-camera presence detector for automatic media pause/resume."""

    def __init__(
        self,
        *,
        away_debounce_sec: float = AWAY_DEBOUNCE_SEC,
        present_confirm_frames: int = PRESENT_CONFIRM_FRAMES,
        poll_interval_sec: float = POLL_INTERVAL_SEC,
        on_status: Optional[Callable[[str], None]] = None,
        camera_manager=None,
        media_controller=None,
        face_detect_fn: Optional[Callable[[object], bool]] = None,
    ):
        self._away_debounce = max(0.05, float(away_debounce_sec))
        self._present_confirm = max(1, int(present_confirm_frames))
        self._poll_interval = max(0.05, float(poll_interval_sec))
        self._on_status = on_status
        self._cam_override = camera_manager
        self._media_override = media_controller
        self._face_detect_override = face_detect_fn

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._enabled = False
        self._status = STATUS_OFF
        self._paused_by_presence = False
        self._away_since: Optional[float] = None
        self._present_streak = 0
        self._cascade = None
        self._cv2 = None

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    @property
    def status(self) -> str:
        with self._lock:
            return self._status

    @property
    def paused_by_presence(self) -> bool:
        with self._lock:
            return self._paused_by_presence

    def set_status_callback(self, cb: Optional[Callable[[str], None]]) -> None:
        with self._lock:
            self._on_status = cb

    def _emit_status(self, new_status: str) -> None:
        with self._lock:
            changed = new_status != self._status
            self._status = new_status
            cb = self._on_status if changed else None
        if callable(cb):
            try:
                cb(new_status)
            except Exception:
                pass

    def _get_cam(self):
        if self._cam_override is not None:
            return self._cam_override
        from core.camera_manager import get_camera_manager
        return get_camera_manager()

    def _get_media(self):
        if self._media_override is not None:
            return self._media_override
        from core.media_controller import get_media_controller
        return get_media_controller()

    def _load_detector(self) -> bool:
        if self._face_detect_override is not None:
            return True
        if self._cascade is not None and self._cv2 is not None:
            return True
        try:
            import cv2  # type: ignore
            path = find_haar_cascade_path(cv2)
            if not path:
                return False
            clf = cv2.CascadeClassifier(path)
            if clf is None or clf.empty():
                return False
            self._cv2 = cv2
            self._cascade = clf
            return True
        except Exception:
            return False

    def _detect_face(self, frame_bgr) -> bool:
        if self._face_detect_override is not None:
            try:
                return bool(self._face_detect_override(frame_bgr))
            except Exception:
                return False
        if self._cv2 is None or self._cascade is None or frame_bgr is None:
            return False
        try:
            cv2 = self._cv2
            small = cv2.resize(frame_bgr, (320, 240), interpolation=cv2.INTER_AREA)
            gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
            faces = self._cascade.detectMultiScale(
                gray,
                scaleFactor=1.18,
                minNeighbors=4,
                minSize=(36, 36),
            )
            return len(faces) > 0
        except Exception:
            return False

    def start(self) -> bool:
        with self._lock:
            if self._enabled:
                return True
            self._enabled = True
            self._paused_by_presence = False
            self._away_since = None
            self._present_streak = 0
            self._stop_event.clear()

        if not self._load_detector():
            with self._lock:
                self._enabled = False
            self._emit_status(STATUS_NO_CAMERA)
            return False

        try:
            cam = self._get_cam()
            if not cam.acquire(CONSUMER_NAME):
                with self._lock:
                    self._enabled = False
                self._emit_status(STATUS_NO_CAMERA)
                return False
        except Exception:
            with self._lock:
                self._enabled = False
            self._emit_status(STATUS_NO_CAMERA)
            return False

        self._emit_status(STATUS_PRESENT)
        t = threading.Thread(target=self._loop, name="bt-auto-pause", daemon=True)
        with self._lock:
            self._thread = t
        t.start()
        return True

    def stop(self) -> None:
        with self._lock:
            was_enabled = self._enabled
            self._enabled = False
            self._paused_by_presence = False
            self._away_since = None
            self._present_streak = 0
            self._stop_event.set()
            t = self._thread
            self._thread = None
        if t is not None and t.is_alive() and t != threading.current_thread():
            try:
                t.join(timeout=1.5)
            except Exception:
                pass
        if was_enabled:
            try:
                self._get_cam().release(CONSUMER_NAME, join_timeout=1.5)
            except Exception:
                pass
        self._emit_status(STATUS_OFF)

    def _process_presence(self, present: bool, now: Optional[float] = None) -> None:
        """Pure state machine update (also directly unit-testable)."""
        ts = time.monotonic() if now is None else float(now)
        if present:
            self._away_since = None
            self._present_streak += 1
            if self._present_streak >= self._present_confirm:
                if self._paused_by_presence:
                    try:
                        media = self._get_media()
                        st = media.get_state()
                        if st.active and not st.is_playing:
                            media.play_pause()
                    except Exception:
                        pass
                    self._paused_by_presence = False
                self._emit_status(STATUS_PRESENT)
            return

        # Absent frame
        self._present_streak = 0
        if self._away_since is None:
            self._away_since = ts
            return
        if (ts - self._away_since) >= self._away_debounce:
            if not self._paused_by_presence:
                try:
                    media = self._get_media()
                    st = media.get_state()
                    # Respect manual pauses: only pause when media is actively Playing
                    if st.active and st.is_playing:
                        if media.play_pause():
                            self._paused_by_presence = True
                except Exception:
                    pass
            self._emit_status(STATUS_AWAY_PAUSED if self._paused_by_presence else STATUS_PRESENT)

    def _loop(self) -> None:
        last_fid = 0
        try:
            cam = self._get_cam()
            while not self._stop_event.is_set():
                try:
                    state, _detail = cam.get_state()
                    if state == "error":
                        self._emit_status(STATUS_NO_CAMERA)
                        self._stop_event.wait(1.0)
                        continue
                    fid, frame, _ts = cam.get_latest_frame(
                        last_frame_id=last_fid,
                        timeout=min(1.5, self._poll_interval + 0.5),
                        copy=False,
                        consumer_name=CONSUMER_NAME,
                    )
                    if frame is not None:
                        last_fid = fid
                        present = self._detect_face(frame)
                        self._process_presence(present)
                except Exception:
                    pass
                self._stop_event.wait(self._poll_interval)
        finally:
            try:
                self._get_cam().release(CONSUMER_NAME, join_timeout=1.0)
            except Exception:
                pass


_singleton_lock = threading.Lock()
_singleton_instance: Optional[PresenceMonitor] = None


def get_presence_monitor() -> PresenceMonitor:
    global _singleton_instance
    if _singleton_instance is None:
        with _singleton_lock:
            if _singleton_instance is None:
                _singleton_instance = PresenceMonitor()
    return _singleton_instance
