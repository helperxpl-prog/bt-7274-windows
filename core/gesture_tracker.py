"""
core/gesture_tracker.py — BT-7274 Real-Time Webcam Hand Gesture Controller

Low-latency, low-resource hand tracking using OpenCV + MediaPipe Hands.
Runs smoothly on CPU/integrated GPU at ~30 FPS (640x480).
When stopped or standby is active, releases camera completely (0% CPU, /dev/video0 freed).

Gestures:
1. Closed Fist -> Reopen Hand Fully: Show Desktop (Win+D).
2. Closed Fist (held 1.8s): Disable gesture tracking.
3. Thumbs Up (held 0.45s): Play / Pause media (YouTube / system via MPRIS + key K).
4. 4 Fingers Extended (Thumb Folded): Switch windows (Alt+Tab).
5. Pinky Only Extended (held 0.25s): Switch tabs (Ctrl+Tab).
6. Open Palm (held 0.40s): Left click.
7. 2 Fingers Extended (Peace Sign): Vertical mouse scroll (up/down).
8. Pinch (Thumb + 1st Finger): Left click (Hold pinch = Hold Left Mouse Button Down / Drag).
9. 1 Finger Extended (Index Pointer): Silky relative mouse movement with 1-Euro adaptive low-pass filter.
10. 3 Fingers Extended (Index + Middle + Ring) + Horizontal Swipe: Switch Windows (Alt+Tab / Alt+Shift+Tab).
11. Thumb + Pinky Extended (Shaka) + Vertical Motion: System Volume Up/Down (wpctl).
"""

from __future__ import annotations

import collections
import itertools
import logging
import math
import os

log = logging.getLogger("bt7274.gesture_tracker")
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Optional

_GESTURE_LOG = logging.getLogger("bt7274.gestures")

# ── Centralized Single-Hand Gesture Configuration (single source of truth) ──
GESTURE_CONFIG: dict[str, float | int] = {
    # Hand-scale safety floor (palm_size = dist(wrist[0], middle_mcp[9]))
    "min_palm_size": 1e-4,
    "min_palm_size_px": 12.0,
    # Pinch hysteresis band (normalized to palm_size)
    "pinch_enter_ratio": 0.30,
    "pinch_exit_ratio": 0.44,
    "pinch_fast_exit_ratio": 0.58,
    "pinch_ema_alpha": 0.45,
    # Consecutive-frame debounce & fail-safe release
    "pinch_enter_frames": 3,
    "pinch_exit_frames": 3,
    "pinch_drop_grace_frames": 2,  # >2 missing frames => immediate mouse_up & reset to IDLE
    "pinch_stall_timeout_s": 0.35,
    "post_pinch_tab_cooldown_s": 0.35,
    # Cursor EMA smoothing + grab deadzone on entering PINCH_HOLD
    "cursor_ema_alpha": 0.32,
    "cursor_small_delta_px": 6.0,
    "pinch_drag_deadzone_px": 3.0,
    # Global/high-impact gestures (e.g., Show Desktop)
    "global_gesture_frames": 8,
    "global_gesture_cooldown_s": 0.60,
    # Gesture-to-AI state freshness window
    "gesture_state_max_age_s": 1.0,
}

# ── Atomic Gesture-to-AI State Bridge (zero chat spam) ───────────────────────
_GESTURE_STATE_LOCK = threading.Lock()
_GESTURE_STATE: dict[str, object] = {
    "gesture": "IDLE",
    "hand_visible": False,
    "pinch_ratio": 0.0,
    "cursor_xy": [0.0, 0.0],
    "updated_at": 0.0,
}
_VALID_GESTURE_STATES = frozenset({"IDLE", "CURSOR", "PINCH_HOLD", "GLOBAL_GESTURE"})


def update_gesture_state(
    gesture: str,
    *,
    hand_visible: bool,
    pinch_ratio: float = 0.0,
    cursor_xy: Optional[tuple[float, float] | list[float]] = None,
) -> dict[str, object]:
    """Atomically update the shared single-hand gesture snapshot (debug-logged on transition only)."""
    norm_g = gesture if gesture in _VALID_GESTURE_STATES else "IDLE"
    xy = [round(float(cursor_xy[0]), 4), round(float(cursor_xy[1]), 4)] if cursor_xy else [0.0, 0.0]
    now_ts = time.time()
    with _GESTURE_STATE_LOCK:
        prev_g = _GESTURE_STATE["gesture"]
        prev_vis = _GESTURE_STATE["hand_visible"]
        _GESTURE_STATE["gesture"] = norm_g
        _GESTURE_STATE["hand_visible"] = bool(hand_visible)
        _GESTURE_STATE["pinch_ratio"] = round(float(pinch_ratio), 4)
        _GESTURE_STATE["cursor_xy"] = xy
        _GESTURE_STATE["updated_at"] = now_ts
        snap = {
            "gesture": _GESTURE_STATE["gesture"],
            "hand_visible": _GESTURE_STATE["hand_visible"],
            "pinch_ratio": _GESTURE_STATE["pinch_ratio"],
            "cursor_xy": list(_GESTURE_STATE["cursor_xy"]),
            "updated_at": _GESTURE_STATE["updated_at"],
        }
    if norm_g != prev_g or bool(hand_visible) != prev_vis:
        _GESTURE_LOG.debug(
            "Gesture transition: %s(vis=%s) -> %s(vis=%s) pinch_ratio=%.3f",
            prev_g, prev_vis, norm_g, bool(hand_visible), float(pinch_ratio),
        )
    return snap


def get_gesture_state_snapshot() -> dict[str, object]:
    """Return a thread-safe copy of the latest gesture snapshot."""
    with _GESTURE_STATE_LOCK:
        return {
            "gesture": _GESTURE_STATE["gesture"],
            "hand_visible": _GESTURE_STATE["hand_visible"],
            "pinch_ratio": _GESTURE_STATE["pinch_ratio"],
            "cursor_xy": list(_GESTURE_STATE["cursor_xy"]),  # type: ignore[arg-type]
            "updated_at": _GESTURE_STATE["updated_at"],
        }


def format_gesture_state_tag(max_age_s: Optional[float] = None) -> str:
    """Return compact `[GESTURE_STATE: hand=..., state=...]` if snapshot is fresh, else `""`."""
    limit = float(GESTURE_CONFIG["gesture_state_max_age_s"] if max_age_s is None else max_age_s)
    snap = get_gesture_state_snapshot()
    updated = float(snap.get("updated_at") or 0.0)
    if updated <= 0.0 or (time.time() - updated) >= limit:
        return ""
    hand_lbl = "visible" if snap.get("hand_visible") else "hidden"
    return f"[GESTURE_STATE: hand={hand_lbl}, state={snap.get('gesture', 'IDLE')}]"

import cv2
import numpy as np

try:
    import pyautogui
    pyautogui.PAUSE = 0
    pyautogui.FAILSAFE = False
    _HAVE_PYAUTOGUI = True
except Exception:
    pyautogui = None
    _HAVE_PYAUTOGUI = False

# MediaPipe detection: modern Tasks API or legacy solutions API
_HAVE_MEDIAPIPE = False
_USE_TASKS_API = False
_MP_LANDMARKER = None
_MP_HANDS_LEGACY = None

# MediaPipe Hand Joint Connections for Visual Skeleton Rendering
_HAND_CONNECTIONS = (
    # Thumb
    (0, 1), (1, 2), (2, 3), (3, 4),
    # Index
    (0, 5), (5, 6), (6, 7), (7, 8),
    # Middle
    (0, 9), (9, 10), (10, 11), (11, 12),
    # Ring
    (0, 13), (13, 14), (14, 15), (15, 16),
    # Pinky
    (0, 17), (17, 18), (18, 19), (19, 20),
    # Knuckle palm bridges
    (5, 9), (9, 13), (13, 17)
)


class OneEuroFilter:
    """
    Adaptive low-pass filter (Casiez et al., CHI 2012).
    Eliminates high-frequency sensor noise and anatomical micro-tremors when stationary,
    while removing lag and latency during rapid sweeping gestures.
    """
    def __init__(self, t0: float, x0: float, min_cutoff: float = 0.85, beta: float = 0.035, d_cutoff: float = 1.0):
        self.min_cutoff = float(min_cutoff)
        self.beta = float(beta)
        self.d_cutoff = float(d_cutoff)
        self.x_prev = float(x0)
        self.dx_prev = 0.0
        self.t_prev = float(t0)

    def filter(self, t: float, x: float) -> float:
        dt = max(1e-4, t - self.t_prev)
        self.t_prev = t
        a_d = self._alpha(dt, self.d_cutoff)
        dx = (x - self.x_prev) / dt
        dx_hat = a_d * dx + (1.0 - a_d) * self.dx_prev
        self.dx_prev = dx_hat
        cutoff = self.min_cutoff + self.beta * abs(dx_hat)
        a = self._alpha(dt, cutoff)
        x_hat = a * x + (1.0 - a) * self.x_prev
        self.x_prev = x_hat
        return x_hat

    def reset(self, t0: float, x0: float) -> None:
        self.x_prev = float(x0)
        self.dx_prev = 0.0
        self.t_prev = float(t0)

    @staticmethod
    def _alpha(dt: float, cutoff: float) -> float:
        tau = 1.0 / (2.0 * math.pi * cutoff)
        return 1.0 / (1.0 + tau / dt)


try:
    import mediapipe as mp
    if hasattr(mp, "tasks") and hasattr(mp.tasks, "vision"):
        _HAVE_MEDIAPIPE = True
        _USE_TASKS_API = True
    elif hasattr(mp, "solutions") and hasattr(mp.solutions, "hands"):
        _HAVE_MEDIAPIPE = True
        _MP_HANDS_LEGACY = mp.solutions.hands
except Exception:
    _HAVE_MEDIAPIPE = False


def _find_model_path() -> Optional[str]:
    """Find the local bundled hand_landmarker.task. No downloads, no temp-dir guesswork."""
    from core.paths import resource_path
    candidates = [
        resource_path("config/hand_landmarker.task"),
        resource_path("core/hand_landmarker.task"),
        Path(__file__).resolve().parent.parent / "config" / "hand_landmarker.task",
        Path(__file__).resolve().parent / "hand_landmarker.task",
    ]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "config" / "hand_landmarker.task")
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        candidates.append(exe_dir / "config" / "hand_landmarker.task")
        candidates.append(exe_dir / "_internal" / "config" / "hand_landmarker.task")
    for p in candidates:
        try:
            if p.exists() and p.stat().st_size > 1000000:
                return str(p)
        except OSError:
            continue
    return None


# ── Unified 3-Way Gesture Separation Config (single source of truth) ─────────
# Separates POINT_TO_ASK (3-finger pinch), SCROLL (index+middle extended, thumb away),
# and NORMAL_SELECT (1-finger pinch, middle free) with zero overlapping regions.
THREE_WAY_GESTURE_CONFIG: dict[str, float] = {
    "min_palm": 0.03,
    # POINT_TO_ASK (3-finger pinch) — realistic MediaPipe 2D webcam enter thresholds
    "p2a_d_ti_enter": 0.55,
    "p2a_d_tm_enter": 0.58,
    "p2a_d_im_enter": 0.52,
    "p2a_index_ext_min": 0.85,
    "p2a_middle_ext_min": 0.85,
    # POINT_TO_ASK — hold hysteresis (~1.30x enter)
    "p2a_d_ti_hold": 0.72,
    "p2a_d_tm_hold": 0.75,
    "p2a_d_im_hold": 0.68,
    # Ring & pinky curl (rotation-safe, tilt-tolerant)
    "curl_ratio": 1.25,
    "curl_ring_mcp": 1.05,
    "curl_pinky_mcp": 1.00,
    "curl_hold_ratio": 1.35,
    "curl_hold_ring_mcp": 1.15,
    "curl_hold_pinky_mcp": 1.10,
    # SCROLL (index + middle straight, thumb clearly away, ring + pinky closed)
    "scroll_index_ext_min": 1.40,
    "scroll_middle_ext_min": 1.40,
    "scroll_d_ti_min": 0.65,
    "scroll_d_tm_min": 0.68,
    # NORMAL_SELECT (1-finger pinch, middle clearly free/away)
    "select_d_ti_max": 0.42,
    "select_d_tm_free": 0.65,
    "select_d_im_free": 0.58,
    "select_middle_ext_free": 1.40,
    # Post-release lockout (ms)
    "exit_cooldown_ms": 400.0,
}


def explain_p2a_reject(
    features: dict[str, object],
    *,
    holding_p2a: bool = False,
    cfg: dict[str, float] = THREE_WAY_GESTURE_CONFIG,
) -> list[str]:
    """Return exact failing check name(s) for `POINT_TO_ASK` (used by `--point-to-ask-debug`)."""
    if not features.get("valid"):
        palm = float(features.get("palm", 0.0) or 0.0)
        return [f"palm={palm:.3f}<{cfg['min_palm']:.2f}"]
    fails: list[str] = []
    d_ti = float(features["d_ti"])
    d_tm = float(features["d_tm"])
    d_im = float(features["d_im"])
    idx_ext = float(features["index_ext"])
    mid_ext = float(features["middle_ext"])
    rng = bool(features["ring_closed_hold"] if holding_p2a else features["ring_closed"])
    pnk = bool(features["pinky_closed_hold"] if holding_p2a else features["pinky_closed"])
    ti_lim = cfg["p2a_d_ti_hold"] if holding_p2a else cfg["p2a_d_ti_enter"]
    tm_lim = cfg["p2a_d_tm_hold"] if holding_p2a else cfg["p2a_d_tm_enter"]
    im_lim = cfg["p2a_d_im_hold"] if holding_p2a else cfg["p2a_d_im_enter"]
    if d_ti >= ti_lim:
        fails.append(f"d_ti={d_ti:.2f}>={ti_lim:.2f}")
    if d_tm >= tm_lim:
        fails.append(f"d_tm={d_tm:.2f}>={tm_lim:.2f}")
    if d_im >= im_lim:
        fails.append(f"d_im={d_im:.2f}>={im_lim:.2f}")
    if idx_ext < cfg["p2a_index_ext_min"]:
        fails.append(f"index_ext={idx_ext:.2f}<{cfg['p2a_index_ext_min']:.2f}")
    if mid_ext < cfg["p2a_middle_ext_min"]:
        fails.append(f"middle_ext={mid_ext:.2f}<{cfg['p2a_middle_ext_min']:.2f}")
    if not rng:
        fails.append("ring_closed=False")
    if not pnk:
        fails.append("pinky_closed=False")
    return fails


def _pt_px(lm, frame_w: int = 1, frame_h: int = 1) -> tuple[float, float]:
    """Convert normalized MediaPipe landmark to aspect-corrected pixel coordinates."""
    if isinstance(lm, (tuple, list)):
        x, y = float(lm[0]), float(lm[1])
    elif isinstance(lm, dict):
        x, y = float(lm["x"]), float(lm["y"])
    else:
        x, y = float(lm.x), float(lm.y)
    return (x * float(max(frame_w, 1)), y * float(max(frame_h, 1)))


def extract_gesture_features(
    landmarks,
    frame_w: int = 1,
    frame_h: int = 1,
    cfg: dict[str, float] = THREE_WAY_GESTURE_CONFIG,
) -> dict[str, object]:
    """Compute ONE aspect-corrected pixel-space feature vector shared across P2A, SCROLL, and NORMAL_SELECT."""
    if landmarks is None or len(landmarks) < 21:
        return {"valid": False, "palm": 0.0, "palm_px": 0.0}

    fw = int(max(frame_w, 1))
    fh = int(max(frame_h, 1))
    p0 = _pt_px(landmarks[0], fw, fh)
    p4 = _pt_px(landmarks[4], fw, fh)
    p8 = _pt_px(landmarks[8], fw, fh)
    p9 = _pt_px(landmarks[9], fw, fh)
    p12 = _pt_px(landmarks[12], fw, fh)
    p13 = _pt_px(landmarks[13], fw, fh)
    p14 = _pt_px(landmarks[14], fw, fh)
    p16 = _pt_px(landmarks[16], fw, fh)
    p17 = _pt_px(landmarks[17], fw, fh)
    p18 = _pt_px(landmarks[18], fw, fh)
    p20 = _pt_px(landmarks[20], fw, fh)

    n0 = _pt_px(landmarks[0], 1, 1)
    n9 = _pt_px(landmarks[9], 1, 1)
    palm_norm = math.hypot(n0[0] - n9[0], n0[1] - n9[1])
    palm_px = math.hypot(p0[0] - p9[0], p0[1] - p9[1])
    if palm_norm < float(cfg["min_palm"]) or (fw > 1 and fh > 1 and palm_px < 12.0) or palm_px <= 1e-6:
        return {"valid": False, "palm": palm_norm, "palm_px": palm_px}

    d_ti = math.hypot(p4[0] - p8[0], p4[1] - p8[1]) / palm_px
    d_tm = math.hypot(p4[0] - p12[0], p4[1] - p12[1]) / palm_px
    d_im = math.hypot(p8[0] - p12[0], p8[1] - p12[1]) / palm_px
    index_ext = math.hypot(p8[0] - p0[0], p8[1] - p0[1]) / palm_px
    middle_ext = math.hypot(p12[0] - p0[0], p12[1] - p0[1]) / palm_px

    ring_closed = (
        math.hypot(p16[0] - p0[0], p16[1] - p0[1]) < math.hypot(p14[0] - p0[0], p14[1] - p0[1]) * cfg["curl_ratio"]
    ) or (math.hypot(p16[0] - p13[0], p16[1] - p13[1]) / palm_px < cfg["curl_ring_mcp"])
    pinky_closed = (
        math.hypot(p20[0] - p0[0], p20[1] - p0[1]) < math.hypot(p18[0] - p0[0], p18[1] - p0[1]) * cfg["curl_ratio"]
    ) or (math.hypot(p20[0] - p17[0], p20[1] - p17[1]) / palm_px < cfg["curl_pinky_mcp"])

    ring_closed_hold = (
        math.hypot(p16[0] - p0[0], p16[1] - p0[1]) < math.hypot(p14[0] - p0[0], p14[1] - p0[1]) * cfg["curl_hold_ratio"]
    ) or (math.hypot(p16[0] - p13[0], p16[1] - p13[1]) / palm_px < cfg["curl_hold_ring_mcp"])
    pinky_closed_hold = (
        math.hypot(p20[0] - p0[0], p20[1] - p0[1]) < math.hypot(p18[0] - p0[0], p18[1] - p0[1]) * cfg["curl_hold_ratio"]
    ) or (math.hypot(p20[0] - p17[0], p20[1] - p17[1]) / palm_px < cfg["curl_hold_pinky_mcp"])

    return {
        "valid": True,
        "palm": palm_norm,
        "palm_px": palm_px,
        "d_ti": d_ti,
        "d_tm": d_tm,
        "d_im": d_im,
        "index_ext": index_ext,
        "middle_ext": middle_ext,
        "ring_closed": bool(ring_closed),
        "pinky_closed": bool(pinky_closed),
        "ring_closed_hold": bool(ring_closed_hold),
        "pinky_closed_hold": bool(pinky_closed_hold),
    }


def classify_primary_gesture(
    features: dict[str, object],
    *,
    holding_p2a: bool = False,
    cfg: dict[str, float] = THREE_WAY_GESTURE_CONFIG,
) -> str:
    """Mutually exclusive 3-way classifier returning ONLY one of:
    `'POINT_TO_ASK' | 'SCROLL' | 'NORMAL_SELECT' | 'NONE'`.
    """
    if not features.get("valid"):
        return "NONE"

    d_ti = float(features["d_ti"])
    d_tm = float(features["d_tm"])
    d_im = float(features["d_im"])
    index_ext = float(features["index_ext"])
    middle_ext = float(features["middle_ext"])
    ring_closed = bool(features["ring_closed_hold"] if holding_p2a else features["ring_closed"])
    pinky_closed = bool(features["pinky_closed_hold"] if holding_p2a else features["pinky_closed"])

    # 1. POINT_TO_ASK (3-finger pinch) — highest priority with hysteresis
    ti_lim = cfg["p2a_d_ti_hold"] if holding_p2a else cfg["p2a_d_ti_enter"]
    tm_lim = cfg["p2a_d_tm_hold"] if holding_p2a else cfg["p2a_d_tm_enter"]
    im_lim = cfg["p2a_d_im_hold"] if holding_p2a else cfg["p2a_d_im_enter"]
    if (
        d_ti < ti_lim
        and d_tm < tm_lim
        and d_im < im_lim
        and ring_closed
        and pinky_closed
        and index_ext >= cfg["p2a_index_ext_min"]
        and middle_ext >= cfg["p2a_middle_ext_min"]
    ):
        return "POINT_TO_ASK"

    # 2. SCROLL — index & middle extended straight, thumb clearly AWAY, ring & pinky closed
    if (
        index_ext >= cfg["scroll_index_ext_min"]
        and middle_ext >= cfg["scroll_middle_ext_min"]
        and d_ti > cfg["scroll_d_ti_min"]
        and d_tm > cfg["scroll_d_tm_min"]
        and ring_closed
        and pinky_closed
    ):
        return "SCROLL"

    # 3. NORMAL_SELECT (1-finger pinch) — middle finger clearly free/away from pinch
    if (
        d_ti < cfg["select_d_ti_max"]
        and (
            d_tm > cfg["select_d_tm_free"]
            or d_im > cfg["select_d_im_free"]
            or middle_ext >= cfg["select_middle_ext_free"]
        )
    ):
        return "NORMAL_SELECT"

    return "NONE"


GESTURE_PROFILES = {
    "precision": {
        "name": "PRECISION",
        "min_cutoff": 0.12,
        "beta": 0.008,
        "sens_base": 1.10,
        "sens_max": 2.0,
        "scroll_threshold": 0.016,
        "scroll_cooldown": 0.06,
        "hold_mult": 1.25,
        "flick_threshold": 0.10,
    },
    "balanced": {
        "name": "BALANCED",
        "min_cutoff": 0.22,
        "beta": 0.014,
        "sens_base": 1.65,
        "sens_max": 2.8,
        "scroll_threshold": 0.010,
        "scroll_cooldown": 0.04,
        "hold_mult": 1.00,
        "flick_threshold": 0.08,
    },
    "snap": {
        "name": "SNAP/FLICK",
        "min_cutoff": 0.40,
        "beta": 0.035,
        "sens_base": 2.40,
        "sens_max": 3.6,
        "scroll_threshold": 0.008,
        "scroll_cooldown": 0.025,
        "hold_mult": 0.75,
        "flick_threshold": 0.05,
    },
}


class GestureTracker:
    CONSUMER_NAME = "gestures"
    _INSTANCE_COUNTER = itertools.count(1)

    def __init__(
        self,
        camera_index: int = 0,
        on_feedback: Optional[Callable[[str], None]] = None,
        on_swipe: Optional[Callable[[str], None]] = None,
        on_pan: Optional[Callable[[float, float], None]] = None,
        on_finger_pointer: Optional[Callable[[float, float, str], None]] = None,
        on_frame: Optional[Callable[[np.ndarray], None]] = None,
        on_log: Optional[Callable[[str], None]] = None,
        on_disable: Optional[Callable[[], None]] = None,
        on_state: Optional[Callable[[str, str], None]] = None,
        camera_manager=None,
        strict_index: bool = False,
        pilot_lock: bool = True,
        point_to_ask=None,
    ):
        self.camera_index = camera_index
        self._strict_index = bool(strict_index)
        # Pilot Lock: only the first verified face can trigger gestures (RAM-only embedding).
        self._pilot_enabled: bool = bool(pilot_lock)
        self._pilot = None
        self._p2a = point_to_ask
        self._current_profile: str = "balanced"
        self.on_feedback = on_feedback
        self.on_swipe = on_swipe
        self.on_pan = on_pan
        self.on_finger_pointer = on_finger_pointer
        self.on_frame = on_frame
        self.on_log = on_log
        self.on_disable = on_disable
        self.on_state = on_state
        self._camera_mgr = camera_manager
        self._consumer_name: str = f"gestures-{next(self._INSTANCE_COUNTER)}"
        self._camera_state: str = "idle"
        self._camera_detail: str = ""
        self._state_listener = None
        self._error_emitted: bool = False

        self._running = False
        self._thread: Optional[threading.Thread] = None

        # Screen size for cursor mapping
        self._screen_w = 1920
        self._screen_h = 1080
        if _HAVE_PYAUTOGUI:
            try:
                sz = pyautogui.size()
                self._screen_w = sz.width
                self._screen_h = sz.height
            except Exception:
                pass

        # Exponential moving average (EMA) smoothing state for cursor (from GESTURE_CONFIG)
        self._smooth_x: Optional[float] = None
        self._smooth_y: Optional[float] = None
        self._alpha = float(GESTURE_CONFIG["cursor_ema_alpha"])
        self._dead_zone = 0.0055  # normalized coordinate dead-zone threshold
        self._pinch_drag_origin_xy: Optional[tuple[float, float]] = None
        self._pinch_drag_armed: bool = False

        # Gesture cooldowns & debounce timers
        self._last_click_time = 0.0
        self._click_cooldown = 0.50
        self._is_pinching: bool = False
        self._is_mouse_down: bool = False
        self._pinch_consec_frames: int = 0
        self._pinch_exit_frames: int = 0
        self._live_hud_state: str = "IDLE"
        self._live_d48_raw: float = 0.0
        self._live_d48: float = 0.0
        self._d48_ema: Optional[float] = None
        self._no_hand_frames: int = 0
        self._mouse_backend_err: str = ""
        self._kwin_window_move: bool = False
        self._alt_drag_active: bool = False
        self._win_drag_hwnd: int = 0
        self._win_drag_origin: Optional[tuple[int, int]] = None
        self._win_drag_anchor: Optional[tuple[float, float]] = None
        # Normalized pinch vs. fist/open-palm thresholds (all sourced from GESTURE_CONFIG)
        self.PINCH_EMA_ALPHA: float = float(GESTURE_CONFIG["pinch_ema_alpha"])
        self.PINCH_ENTER_THRESHOLD: float = float(GESTURE_CONFIG["pinch_enter_ratio"])
        self.PINCH_EXIT_THRESHOLD: float = float(GESTURE_CONFIG["pinch_exit_ratio"])
        self.PINCH_FAST_EXIT_THRESHOLD: float = float(GESTURE_CONFIG["pinch_fast_exit_ratio"])
        self.PINCH_ENTER_FRAMES: int = int(GESTURE_CONFIG["pinch_enter_frames"])
        self.PINCH_EXIT_FRAMES: int = int(GESTURE_CONFIG["pinch_exit_frames"])
        self.PINCH_DROP_GRACE_FRAMES: int = int(GESTURE_CONFIG["pinch_drop_grace_frames"])
        self.PINCH_STALL_TIMEOUT_S: float = float(GESTURE_CONFIG["pinch_stall_timeout_s"])
        self.POST_PINCH_TAB_COOLDOWN: float = float(GESTURE_CONFIG["post_pinch_tab_cooldown_s"])
        self._pinch_tab_cooldown_until: float = 0.0
        self._last_hand_frame_t: float = 0.0
        self._open_palm_start_time: Optional[float] = None
        self._open_palm_hold_duration = 0.40

        self._last_media_time = 0.0
        self._media_cooldown = 0.85
        self._palm_hold_start = 0.0

        self._last_track_time = 0.0
        self._track_cooldown = 0.50
        self._last_3f_x: Optional[float] = None
        self._last_3f_y: Optional[float] = None
        self._last_3f_time = 0.0

        self._last_vol_time = 0.0
        self._vol_cooldown = 0.18
        self._last_shaka_y: Optional[float] = None

        self._prev_scroll_y: Optional[float] = None
        self._last_scroll_time = 0.0
        self._2f_pts: list[tuple[float, float, float]] = []
        self._last_swipe_time: float = 0.0
        self._2f_grace_frames: int = 0

        # Relative mouse cursor tracking state with 1-Euro adaptive low-pass filter
        self._filter_x: Optional[OneEuroFilter] = None
        self._filter_y: Optional[OneEuroFilter] = None
        self._prev_filt_x: Optional[float] = None
        self._prev_filt_y: Optional[float] = None
        self._sub_px_x: float = 0.0
        self._sub_px_y: float = 0.0
        self._smooth_dx: float = 0.0
        self._smooth_dy: float = 0.0
        self._pointer_lost_frames: int = 0
        self._prev_point_x: Optional[float] = None
        self._prev_point_y: Optional[float] = None

        # Thumbs up & closed fist timers
        self._last_thumbs_time = 0.0
        self._thumbs_cooldown = 0.65
        self._thumbs_start_time: Optional[float] = None
        self._thumbs_hold_duration = 0.30
        self._thumbs_grace_frames: int = 0
        self._last_tab_time = 0.0
        self._tab_cooldown = 0.55
        self._tab_start_time: Optional[float] = None
        self._tab_hold_duration = 0.35
        self._last_ctrl_tab_time = 0.0
        self._ctrl_tab_cooldown = 0.60
        self._pinky_hold_start: Optional[float] = None
        self._pinky_hold_duration: float = 0.25
        self._pinky_grace_frames: int = 0
        self._fist_start_time: Optional[float] = None
        self._fist_hold_duration = 1.80
        self._fist_grace_frames: int = 0
        self._fist_seen_frames: int = 0
        self._fist_armed: bool = False
        self._fist_armed_t: float = 0.0
        self._last_desktop_time: float = 0.0
        self._desktop_cooldown: float = float(GESTURE_CONFIG["global_gesture_cooldown_s"])
        self._hold_progress: float = 0.0
        self._hold_label: str = ""
        self._detected_gesture_name: str = "SEARCHING"

        # Context-adaptive active window tracking
        self._3f_grace_frames: int = 0
        self._cached_ctx: dict = {"class": "", "title": "", "is_browser": False, "is_media": False, "tag": "DESKTOP"}
        self._last_ctx_time: float = 0.0

        # Frame tracking state for shared CameraManager subscription
        self._last_frame_id: int = 0

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def pilot_lock_enabled(self) -> bool:
        return bool(self._pilot_enabled)

    def set_pilot_lock(self, enabled: bool) -> None:
        """Turn Pilot Lock on or off while gestures run. Off lets any hand control gestures."""
        enabled = bool(enabled)
        if enabled == self._pilot_enabled:
            return
        self._pilot_enabled = enabled
        if not enabled:
            self._stop_pilot()
            self._pilot = None
            self._trigger_feedback("◈ PILOT LOCK: OFF")
        else:
            # Created on the gesture thread on the next frame (no UI-thread model load).
            self._trigger_feedback("◈ PILOT LOCK: ON — LOOK AT CAMERA")

    def reset_pilot(self) -> None:
        """Forget the locked Pilot. The next clear, steady face locks again."""
        pv = self._pilot
        if pv is not None:
            try:
                pv.reset_pilot()
            except Exception:
                pass
            self._trigger_feedback("◈ PILOT LOCK RESET — LOOK AT CAMERA")
            self._on_no_hand()

    def _stop_pilot(self) -> None:
        """Stop the Pilot Lock face worker thread (used on gesture tracker stop)."""
        pv = self._pilot
        if pv is not None:
            try:
                pv.stop()
            except Exception:
                pass

    def _ensure_pilot(self) -> None:
        if not self._pilot_enabled or self._pilot is not None:
            return
        try:
            from core.pilot_verifier import PilotVerifier
            self._pilot = PilotVerifier(on_event=self._trigger_feedback)
            # The verifier prints one console warning itself when it cannot start.
        except Exception as exc:
            self._pilot = None
            print(f"[PilotLock] Disabled: {exc}", flush=True)

    def _pilot_gate(self, frame: np.ndarray, landmarks) -> bool:
        """Verify the Pilot and bind the hand to the Pilot. True when a gesture may fire.

        `frame` is the already-mirrored frame (cv2.flip done once, before both face
        detection and hand tracking). Face box and hand points are both in pixels
        of this same frame.
        """
        if not self._pilot_enabled:
            return True
        if self._pilot is None:
            self._ensure_pilot()
        pv = self._pilot
        if pv is None or not getattr(pv, "available", False):
            return True
        points = None
        if landmarks is not None:
            try:
                fh, fw = frame.shape[:2]
                points = []
                for idx in (0, 9):  # wrist and middle knuckle (palm)
                    if idx < len(landmarks):
                        lm = landmarks[idx]
                        points.append((float(lm.x) * fw, float(lm.y) * fh))
                if not points:
                    points = None
            except Exception:
                points = None
        try:
            return bool(pv.process(frame, hand_points=points))
        except Exception:
            return True

    def _pilot_blocked_text(self) -> str:
        pv = self._pilot
        if pv is None:
            return "PILOT LOCK"
        try:
            return pv.gesture_blocked_reason() or "PILOT LOCK"
        except Exception:
            return "PILOT LOCK"

    @property
    def camera_state(self) -> str:
        return self._camera_state

    @property
    def camera_detail(self) -> str:
        return self._camera_detail

    def _get_cam_manager(self):
        if self._camera_mgr is None:
            from core.camera_manager import get_camera_manager
            self._camera_mgr = get_camera_manager()
        return self._camera_mgr

    def _emit_state(self, state: str, detail: str = "") -> None:
        self._camera_state = state
        self._camera_detail = detail
        if self.on_state:
            try:
                self.on_state(state, detail)
            except Exception:
                pass

    def get_profile(self) -> str:
        return getattr(self, "_current_profile", "balanced")

    def set_profile(self, profile: str) -> bool:
        p = (profile or "").strip().lower()
        if p in GESTURE_PROFILES:
            self._current_profile = p
            self._filter_x = None
            self._filter_y = None
            prof_name = GESTURE_PROFILES[p]["name"]
            self._trigger_feedback(f"◈ GESTURE PROFILE: {prof_name} 🎯")
            return True
        return False

    def cycle_profile(self) -> str:
        keys = list(GESTURE_PROFILES.keys())
        cur = self.get_profile()
        idx = keys.index(cur) if cur in keys else 0
        next_p = keys[(idx + 1) % len(keys)]
        self.set_profile(next_p)
        return next_p

    def emergency_release(self) -> None:
        """Emergency kill-switch: release any held mouse buttons, clear pinch, release modifiers."""
        self._release_pinch()
        if getattr(self, "_is_mouse_down", False):
            self._is_mouse_down = False
            self._send_mouse_up()
        if sys.platform == "darwin":
            try:
                from core.mac_input import emergency_release as mac_release
                mac_release()
            except Exception:
                pass
        elif sys.platform != "win32":
            try:
                subprocess.run(["ydotool", "key", "125:0", "29:0", "56:0", "42:0"], check=False, timeout=0.15)
            except Exception:
                pass
            if shutil.which("xdotool"):
                try:
                    subprocess.run(["xdotool", "keyup", "Super", "Control", "Alt", "Shift"], check=False, timeout=0.15)
                except Exception:
                    pass
        self._filter_x = None
        self._filter_y = None
        self._sub_px_x = 0.0
        self._sub_px_y = 0.0
        self._smooth_dx = 0.0
        self._smooth_dy = 0.0

    def _trigger_feedback(self, text: str) -> None:
        if self.on_feedback:
            try:
                self.on_feedback(text)
            except Exception:
                pass

    def _send_relative_move(self, dx: int, dy: int) -> None:
        """Move cursor relative to current position (Windows native Win32 + macOS CoreGraphics + Wayland ydotool + X11 xdotool + PyAutoGUI fallback)."""
        if sys.platform == "win32":
            try:
                import ctypes
                ctypes.windll.user32.mouse_event(0x0001, int(dx), int(dy), 0, 0)
                return
            except Exception:
                pass
            if _HAVE_PYAUTOGUI:
                try:
                    pyautogui.moveRel(dx, dy, _pause=False)
                except Exception:
                    pass
            return

        if sys.platform == "darwin":
            try:
                from core.mac_input import send_relative_move as mac_move
                if mac_move(dx, dy):
                    return
            except Exception:
                pass
            if _HAVE_PYAUTOGUI:
                try:
                    pyautogui.moveRel(dx, dy, _pause=False)
                except Exception:
                    pass
            return

        # 1. Wayland ydotool
        try:
            res = subprocess.run(
                ["ydotool", "mousemove", "--", str(dx), str(dy)],
                capture_output=True,
                timeout=0.15,
            )
            if res.returncode == 0:
                return
        except Exception:
            pass

        # 2. X11 xdotool fallback
        if shutil.which("xdotool"):
            try:
                res = subprocess.run(
                    ["xdotool", "mousemove_relative", "--", str(dx), str(dy)],
                    capture_output=True,
                    timeout=0.15,
                )
                if res.returncode == 0:
                    return
            except Exception:
                pass

        # 3. PyAutoGUI fallback
        if _HAVE_PYAUTOGUI:
            try:
                pyautogui.moveRel(dx, dy, _pause=False)
            except Exception:
                pass

    def _update_relative_cursor(self, now: float, raw_px: float, raw_py: float) -> None:
        """Update 1-Euro filtered cursor position and move mouse relatively using profile parameters."""
        prof = GESTURE_PROFILES.get(getattr(self, "_current_profile", "balanced"), GESTURE_PROFILES["balanced"])
        min_cutoff = prof.get("min_cutoff", 0.22)
        beta = prof.get("beta", 0.014)
        sens_base = prof.get("sens_base", 1.65)
        sens_max = prof.get("sens_max", 2.8)

        if self._filter_x is None or self._prev_filt_x is None:
            self._filter_x = OneEuroFilter(now, raw_px, min_cutoff=min_cutoff, beta=beta, d_cutoff=1.0)
            self._filter_y = OneEuroFilter(now, raw_py, min_cutoff=min_cutoff, beta=beta, d_cutoff=1.0)
            self._prev_filt_x = raw_px
            self._prev_filt_y = raw_py
            self._sub_px_x = 0.0
            self._sub_px_y = 0.0
            self._smooth_dx = 0.0
            self._smooth_dy = 0.0
        else:
            filt_px = self._filter_x.filter(now, raw_px)
            filt_py = self._filter_y.filter(now, raw_py)

            dx = filt_px - self._prev_filt_x
            dy = filt_py - self._prev_filt_y
            self._prev_filt_x = filt_px
            self._prev_filt_y = filt_py

            mag = math.hypot(dx, dy)
            dead_zone = 0.0010
            if mag < dead_zone:
                scale = (mag / dead_zone) ** 2.0
                effective_mag = mag * scale
            else:
                effective_mag = mag

            if effective_mag > 1e-6:
                ux = dx / mag
                uy = dy / mag

                speed_gain = min(sens_max, 1.15 + (effective_mag * 35.0) ** 1.1)
                sens = sens_base * speed_gain

                target_dx = ux * effective_mag * sens * self._screen_w
                target_dy = uy * effective_mag * sens * self._screen_h

                # Adaptive EMA smoothing: alpha=0.32 baseline, stronger damping on tiny deltas
                base_alpha = float(GESTURE_CONFIG["cursor_ema_alpha"])
                small_px = float(GESTURE_CONFIG["cursor_small_delta_px"])
                delta_px = math.hypot(target_dx, target_dy)
                ema_alpha = base_alpha * 0.55 if delta_px < small_px else base_alpha
                self._smooth_dx = self._smooth_dx * (1.0 - ema_alpha) + target_dx * ema_alpha
                self._smooth_dy = self._smooth_dy * (1.0 - ema_alpha) + target_dy * ema_alpha

                move_x = self._smooth_dx + self._sub_px_x
                move_y = self._smooth_dy + self._sub_px_y

                step_x = int(move_x)
                step_y = int(move_y)
                self._sub_px_x = move_x - step_x
                self._sub_px_y = move_y - step_y

                if step_x != 0 or step_y != 0:
                    self._send_relative_move(step_x, step_y)

    def _send_left_click(self) -> None:
        """Trigger Left Click (Windows native Win32 + macOS CoreGraphics + Wayland ydotool + X11 xdotool + PyAutoGUI fallback)."""
        if sys.platform == "win32":
            try:
                import ctypes
                ctypes.windll.user32.mouse_event(0x0002 | 0x0004, 0, 0, 0, 0)
                return
            except Exception:
                pass
            if _HAVE_PYAUTOGUI:
                try:
                    pyautogui.click(button="left", _pause=False)
                except Exception:
                    pass
            return

        if sys.platform == "darwin":
            try:
                from core.mac_input import send_left_click as mac_click
                if mac_click():
                    return
            except Exception:
                pass
            if _HAVE_PYAUTOGUI:
                try:
                    pyautogui.click(button="left", _pause=False)
                except Exception:
                    pass
            return

        # 1. Wayland ydotool
        try:
            res = subprocess.run(
                ["ydotool", "click", "0xC0"],
                capture_output=True,
                timeout=0.15,
            )
            if res.returncode == 0:
                return
        except Exception:
            pass

        # 2. X11 xdotool fallback
        if shutil.which("xdotool"):
            try:
                res = subprocess.run(["xdotool", "click", "1"], capture_output=True, timeout=0.15)
                if res.returncode == 0:
                    return
            except Exception:
                pass

        # 3. PyAutoGUI fallback
        if _HAVE_PYAUTOGUI:
            try:
                pyautogui.click(button="left", _pause=False)
            except Exception:
                pass

    def _send_mouse_down(self) -> None:
        """Press and hold Left Mouse Button down (Windows native Win32 + macOS CoreGraphics + Wayland ydotool + X11 xdotool + PyAutoGUI fallback)."""
        if sys.platform == "win32":
            try:
                import ctypes
                ctypes.windll.user32.mouse_event(0x0002, 0, 0, 0, 0)
                return
            except Exception:
                pass
            if _HAVE_PYAUTOGUI:
                try:
                    pyautogui.mouseDown(button="left", _pause=False)
                except Exception:
                    pass
            return

        if sys.platform == "darwin":
            try:
                from core.mac_input import send_mouse_down as mac_down
                if mac_down():
                    return
            except Exception:
                pass
            if _HAVE_PYAUTOGUI:
                try:
                    pyautogui.mouseDown(button="left", _pause=False)
                except Exception:
                    pass
            return

        # 1. Wayland ydotool (--next-delay 0 eliminates internal 25ms sleep)
        try:
            res = subprocess.run(
                ["ydotool", "click", "--next-delay", "0", "0x40"],
                capture_output=True,
                timeout=0.15,
            )
            if res.returncode == 0:
                self._mouse_backend_err = ""
                return
        except Exception:
            pass

        # 2. X11 xdotool fallback
        if shutil.which("xdotool"):
            try:
                res = subprocess.run(["xdotool", "mousedown", "1"], capture_output=True, timeout=0.15)
                if res.returncode == 0:
                    self._mouse_backend_err = ""
                    return
            except Exception:
                pass

        # 3. PyAutoGUI fallback
        if _HAVE_PYAUTOGUI:
            try:
                pyautogui.mouseDown(button="left", _pause=False)
                self._mouse_backend_err = ""
                return
            except Exception:
                pass
        self._mouse_backend_err = "Mouse drag backend unavailable (check ydotoold/uinput)"

    def _send_mouse_up(self) -> None:
        """Release Left Mouse Button (Windows native Win32 + macOS CoreGraphics + Wayland ydotool + X11 xdotool + PyAutoGUI fallback)."""
        if sys.platform == "win32":
            try:
                import ctypes
                ctypes.windll.user32.mouse_event(0x0004, 0, 0, 0, 0)
                return
            except Exception:
                pass
            if _HAVE_PYAUTOGUI:
                try:
                    pyautogui.mouseUp(button="left", _pause=False)
                except Exception:
                    pass
            return

        if sys.platform == "darwin":
            try:
                from core.mac_input import send_mouse_up as mac_up
                if mac_up():
                    return
            except Exception:
                pass
            if _HAVE_PYAUTOGUI:
                try:
                    pyautogui.mouseUp(button="left", _pause=False)
                except Exception:
                    pass
            return

        # 1. Wayland ydotool (--next-delay 0 eliminates internal 25ms sleep)
        try:
            res = subprocess.run(
                ["ydotool", "click", "--next-delay", "0", "0x80"],
                capture_output=True,
                timeout=0.15,
            )
            if res.returncode == 0:
                return
        except Exception:
            pass

        # 2. X11 xdotool fallback
        if shutil.which("xdotool"):
            try:
                res = subprocess.run(["xdotool", "mouseup", "1"], capture_output=True, timeout=0.15)
                if res.returncode == 0:
                    return
            except Exception:
                pass

        # 3. PyAutoGUI fallback
        if _HAVE_PYAUTOGUI:
            try:
                pyautogui.mouseUp(button="left", _pause=False)
            except Exception:
                pass

    @staticmethod
    def _ydotool_env() -> Optional[dict]:
        if sys.platform in ("win32", "darwin"):
            return None
        if os.environ.get("YDOTOOL_SOCKET"):
            return None
        try:
            sock = f"/run/user/{os.getuid()}/.ydotool_socket"
            if os.path.exists(sock):
                env = dict(os.environ)
                env["YDOTOOL_SOCKET"] = sock
                return env
        except Exception:
            pass
        return None

    def _start_window_drag(self, anchor_x: float, anchor_y: float) -> None:
        """Start dragging the currently focused window (not just clicking under the cursor)."""
        if sys.platform == "win32":
            try:
                import ctypes
                from ctypes import wintypes
                user32 = ctypes.windll.user32
                hwnd = int(user32.GetForegroundWindow() or 0)
                if hwnd:
                    cls_buf = ctypes.create_unicode_buffer(128)
                    user32.GetClassNameW(hwnd, cls_buf, 128)
                    if cls_buf.value not in ("Shell_TrayWnd", "Progman", "WorkerW", "NotifyIconOverflowWindow"):
                        rect = wintypes.RECT()
                        if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                            self._win_drag_hwnd = hwnd
                            self._win_drag_origin = (int(rect.left), int(rect.top))
                            self._win_drag_anchor = (float(anchor_x), float(anchor_y))
                            self._mouse_backend_err = ""
                            return
            except Exception:
                pass
            self._send_mouse_down()
            return

        if sys.platform == "darwin":
            self._send_mouse_down()
            return

        if shutil.which("qdbus6"):
            try:
                res = subprocess.run(
                    ["qdbus6", "org.kde.kglobalaccel", "/component/kwin", "invokeShortcut", "Window Move"],
                    capture_output=True,
                    timeout=0.20,
                )
                if res.returncode == 0:
                    self._kwin_window_move = True
                    self._mouse_backend_err = ""
                    return
            except Exception:
                pass

        try:
            subprocess.run(
                ["ydotool", "key", "56:1"],
                capture_output=True,
                timeout=0.15,
                env=self._ydotool_env(),
            )
            res = subprocess.run(
                ["ydotool", "click", "--next-delay", "0", "0x40"],
                capture_output=True,
                timeout=0.15,
                env=self._ydotool_env(),
            )
            if res.returncode == 0:
                self._alt_drag_active = True
                self._mouse_backend_err = ""
                return
        except Exception:
            pass
        self._send_mouse_down()

    def _update_window_drag(self, now: float, anchor_x: float, anchor_y: float) -> None:
        """Move the currently active window smoothly while pinching (with 3 px entry deadzone)."""
        dz_px = float(GESTURE_CONFIG["pinch_drag_deadzone_px"])
        cur_px_x = anchor_x * float(max(self._screen_w, 1))
        cur_px_y = anchor_y * float(max(self._screen_h, 1))
        if self._pinch_drag_origin_xy is None:
            self._pinch_drag_origin_xy = (cur_px_x, cur_px_y)
            self._pinch_drag_armed = False
            return
        if not self._pinch_drag_armed:
            moved = math.hypot(
                cur_px_x - self._pinch_drag_origin_xy[0],
                cur_px_y - self._pinch_drag_origin_xy[1],
            )
            if moved < dz_px:
                return
            self._pinch_drag_armed = True

        if sys.platform == "win32" and getattr(self, "_win_drag_hwnd", 0) and self._win_drag_origin and self._win_drag_anchor:
            try:
                import ctypes
                prof = GESTURE_PROFILES.get(getattr(self, "_current_profile", "balanced"), GESTURE_PROFILES["balanced"])
                sens = float(prof.get("sens_base", 1.65)) * 1.15
                dx = int((anchor_x - self._win_drag_anchor[0]) * sens * self._screen_w)
                dy = int((anchor_y - self._win_drag_anchor[1]) * sens * self._screen_h)
                ox, oy = self._win_drag_origin
                ctypes.windll.user32.SetWindowPos(self._win_drag_hwnd, None, ox + dx, oy + dy, 0, 0, 0x0015)
                return
            except Exception:
                pass
        self._update_relative_cursor(now, anchor_x, anchor_y)

    def _end_window_drag(self) -> None:
        """Cleanly drop/confirm active window drag on release or emergency stop."""
        if getattr(self, "_win_drag_hwnd", 0):
            self._win_drag_hwnd = 0
            self._win_drag_origin = None
            self._win_drag_anchor = None
            return
        if getattr(self, "_kwin_window_move", False):
            self._kwin_window_move = False
            try:
                subprocess.run(
                    ["ydotool", "click", "--next-delay", "0", "0xC0"],
                    capture_output=True,
                    timeout=0.15,
                    env=self._ydotool_env(),
                )
            except Exception:
                pass
            return
        if getattr(self, "_alt_drag_active", False):
            self._alt_drag_active = False
            self._send_mouse_up()
            try:
                subprocess.run(
                    ["ydotool", "key", "56:0"],
                    capture_output=True,
                    timeout=0.15,
                    env=self._ydotool_env(),
                )
            except Exception:
                pass
            return
        self._send_mouse_up()

    def _release_pinch(self) -> None:
        """Release pinch state and guarantee held window drag / left mouse button is released instantaneously."""
        was_down = bool(self._is_mouse_down)
        was_pinching = bool(self._is_pinching)
        self._is_pinching = False
        self._pinch_consec_frames = 0
        self._pinch_exit_frames = 0
        self._pinch_drag_origin_xy = None
        self._pinch_drag_armed = False
        if was_down:
            self._is_mouse_down = False
            self._filter_x = None
            self._filter_y = None
            self._prev_filt_x = None
            self._prev_filt_y = None
            self._sub_px_x = 0.0
            self._sub_px_y = 0.0
            self._smooth_dx = 0.0
            self._smooth_dy = 0.0
            try:
                self._end_window_drag()
            except Exception:
                pass
        if was_pinching or was_down:
            # Post-pinch suppression strictly on tab switching & open-palm so finger un-curl never misfires
            self._pinch_tab_cooldown_until = time.monotonic() + self.POST_PINCH_TAB_COOLDOWN
            self._tab_start_time = None
            self._pinky_hold_start = None
            self._pinky_grace_frames = 0
            self._open_palm_start_time = None
        if was_pinching or was_down or "PINCH" in getattr(self, "_live_hud_state", ""):
            self._live_hud_state = "OPEN" if self._live_d48 > self.PINCH_EXIT_THRESHOLD else "IDLE"

    def _send_alt_tab(self) -> None:
        """Trigger Alt+Tab application/window switch (Windows native + macOS Command+Tab + KDE Plasma 6 KWin DBus + Wayland ydotool + PyAutoGUI fallback)."""
        if sys.platform == "win32":
            if _HAVE_PYAUTOGUI:
                try:
                    pyautogui.hotkey("alt", "tab", _pause=False)
                except Exception:
                    pass
            return

        if sys.platform == "darwin":
            try:
                from core.mac_input import send_command_tab
                if send_command_tab():
                    return
            except Exception:
                pass
            if _HAVE_PYAUTOGUI:
                try:
                    pyautogui.hotkey("command", "tab", _pause=False)
                except Exception:
                    pass
            return

        # 1. Native KDE Plasma 6 Wayland shortcut via KWin (instant, direct compositor window switch)
        try:
            res = subprocess.run(
                ["qdbus6", "org.kde.kglobalaccel", "/component/kwin", "invokeShortcut", "Walk Through Windows"],
                capture_output=True,
                timeout=0.15,
            )
            if res.returncode == 0:
                return
        except Exception:
            pass

        # 2. Native Wayland ydotool: Alt down (56:1), Tab down (15:1), Tab up (15:0), Alt up (56:0)
        try:
            res = subprocess.run(
                ["ydotool", "key", "56:1", "15:1", "15:0", "56:0"],
                capture_output=True,
                timeout=0.15,
            )
            if res.returncode == 0:
                return
        except Exception:
            pass

        # 3. PyAutoGUI fallback
        if _HAVE_PYAUTOGUI:
            try:
                pyautogui.hotkey("alt", "tab", _pause=False)
            except Exception:
                pass

    _send_switch_window = _send_alt_tab

    def _send_alt_shift_tab(self) -> None:
        """Trigger Alt+Shift+Tab application/window switch reverse (Windows native + KDE Plasma 6 KWin DBus + Wayland ydotool + PyAutoGUI fallback)."""
        if sys.platform == "win32":
            if _HAVE_PYAUTOGUI:
                try:
                    pyautogui.hotkey("alt", "shift", "tab", _pause=False)
                except Exception:
                    pass
            return

        # 1. Native KDE Plasma 6 Wayland shortcut via KWin
        try:
            res = subprocess.run(
                ["qdbus6", "org.kde.kglobalaccel", "/component/kwin", "invokeShortcut", "Walk Through Windows (Reverse)"],
                capture_output=True,
                timeout=0.15,
            )
            if res.returncode == 0:
                return
        except Exception:
            pass

        # 2. Native Wayland ydotool: Alt down (56:1), Shift down (42:1), Tab down (15:1), Tab up (15:0), Shift up (42:0), Alt up (56:0)
        try:
            res = subprocess.run(
                ["ydotool", "key", "56:1", "42:1", "15:1", "15:0", "42:0", "56:0"],
                capture_output=True,
                timeout=0.15,
            )
            if res.returncode == 0:
                return
        except Exception:
            pass

        # 3. PyAutoGUI fallback
        if _HAVE_PYAUTOGUI:
            try:
                pyautogui.hotkey("alt", "shift", "tab", _pause=False)
            except Exception:
                pass

    _send_switch_window_prev = _send_alt_shift_tab

    def _send_show_desktop(self) -> None:
        """Trigger Win+D (Show Desktop) across Windows, KDE Plasma 6 Wayland, X11, and PyAutoGUI."""
        if sys.platform == "win32":
            try:
                import ctypes
                user32 = ctypes.windll.user32
                VK_LWIN = 0x5B
                VK_D = 0x44
                KEYEVENTF_KEYUP = 0x0002
                user32.keybd_event(VK_LWIN, 0, 0, 0)
                user32.keybd_event(VK_D, 0, 0, 0)
                user32.keybd_event(VK_D, 0, KEYEVENTF_KEYUP, 0)
                user32.keybd_event(VK_LWIN, 0, KEYEVENTF_KEYUP, 0)
                return
            except Exception:
                pass
            if _HAVE_PYAUTOGUI:
                try:
                    pyautogui.hotkey("win", "d", _pause=False)
                except Exception:
                    pass
            return

        if sys.platform == "darwin":
            try:
                subprocess.run(
                    ["osascript", "-e", 'tell application "System Events" to key code 103'],
                    check=False,
                    timeout=0.25,
                )
                return
            except Exception:
                pass
            if _HAVE_PYAUTOGUI:
                try:
                    pyautogui.hotkey("f11", _pause=False)
                except Exception:
                    pass
            return

        # 0. Hyprland Wayland compositor support
        desktop_env = os.environ.get("XDG_CURRENT_DESKTOP", "").lower()
        if "hyprland" in desktop_env or os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
            try:
                res = subprocess.run(
                    ["hyprctl", "dispatch", "togglespecialworkspace"],
                    capture_output=True,
                    timeout=0.15,
                )
                if res.returncode == 0:
                    return
            except Exception:
                pass

        # 1. Native KDE Plasma 6 Wayland DBus (EndeavourOS / Arch / Fedora / Ubuntu KDE)
        try:
            res = subprocess.run(
                ["qdbus6", "org.kde.kglobalaccel", "/component/kwin", "invokeShortcut", "Show Desktop"],
                capture_output=True,
                timeout=0.15,
            )
            if res.returncode == 0:
                return
        except Exception:
            pass

        try:
            res = subprocess.run(
                ["qdbus", "org.kde.kglobalaccel", "/component/kwin", "invokeShortcut", "Show Desktop"],
                capture_output=True,
                timeout=0.15,
            )
            if res.returncode == 0:
                return
        except Exception:
            pass

        # 2. Native Wayland ydotool (Super: 125, D: 32)
        try:
            res = subprocess.run(
                ["ydotool", "key", "125:1", "32:1", "32:0", "125:0"],
                capture_output=True,
                timeout=0.15,
            )
            if res.returncode == 0:
                return
        except Exception:
            pass

        # 3. X11 xdotool
        try:
            res = subprocess.run(
                ["xdotool", "key", "super+d"],
                capture_output=True,
                timeout=0.15,
            )
            if res.returncode == 0:
                return
        except Exception:
            pass

        # 4. PyAutoGUI fallback
        if _HAVE_PYAUTOGUI:
            try:
                pyautogui.hotkey("super", "d", _pause=False)
            except Exception:
                try:
                    pyautogui.hotkey("win", "d", _pause=False)
                except Exception:
                    pass

    def _send_ctrl_tab(self) -> None:
        """Trigger Ctrl+Tab browser/app tab switch (Windows native + macOS Command+Shift+] + Wayland ydotool + PyAutoGUI fallback)."""
        if sys.platform == "win32":
            if _HAVE_PYAUTOGUI:
                try:
                    pyautogui.hotkey("ctrl", "tab", _pause=False)
                except Exception:
                    pass
            return

        if sys.platform == "darwin":
            try:
                from core.mac_input import send_tab_switch
                if send_tab_switch(forward=True):
                    return
            except Exception:
                pass
            if _HAVE_PYAUTOGUI:
                try:
                    pyautogui.hotkey("command", "shift", "]", _pause=False)
                except Exception:
                    pass
            return

        # 1. Native Wayland ydotool: Ctrl down (29:1), Tab down (15:1), Tab up (15:0), Ctrl up (29:0)
        try:
            res = subprocess.run(
                ["ydotool", "key", "29:1", "15:1", "15:0", "29:0"],
                capture_output=True,
                timeout=0.15,
            )
            if res.returncode == 0:
                return
        except Exception:
            pass

        # 2. PyAutoGUI fallback
        if _HAVE_PYAUTOGUI:
            try:
                pyautogui.hotkey("ctrl", "tab", _pause=False)
            except Exception:
                pass

    _send_switch_tab = _send_ctrl_tab

    def _send_ctrl_shift_tab(self) -> None:
        """Trigger Ctrl+Shift+Tab browser/app tab switch reverse (Windows + macOS Command+Shift+[ + Wayland ydotool + PyAutoGUI)."""
        if sys.platform == "win32":
            if _HAVE_PYAUTOGUI:
                try:
                    pyautogui.hotkey("ctrl", "shift", "tab", _pause=False)
                except Exception:
                    pass
            return

        if sys.platform == "darwin":
            try:
                from core.mac_input import send_tab_switch
                if send_tab_switch(forward=False):
                    return
            except Exception:
                pass
            if _HAVE_PYAUTOGUI:
                try:
                    pyautogui.hotkey("command", "shift", "[", _pause=False)
                except Exception:
                    pass
            return

        # 1. Native Wayland ydotool: Ctrl down (29:1), Shift down (42:1), Tab down (15:1), Tab up (15:0), Shift up (42:0), Ctrl up (29:0)
        try:
            res = subprocess.run(
                ["ydotool", "key", "29:1", "42:1", "15:1", "15:0", "42:0", "29:0"],
                capture_output=True,
                timeout=0.15,
            )
            if res.returncode == 0:
                return
        except Exception:
            pass

        # 2. PyAutoGUI fallback
        if _HAVE_PYAUTOGUI:
            try:
                pyautogui.hotkey("ctrl", "shift", "tab", _pause=False)
            except Exception:
                pass

    _send_switch_tab_prev = _send_ctrl_shift_tab

    def _get_active_context(self) -> dict:
        """Detect active focused window context (delegating to core.context_router with local fallback)."""
        try:
            from core.context_router import get_active_context
            return get_active_context()
        except Exception:
            pass

        now = time.monotonic()
        if hasattr(self, "_cached_ctx") and (now - getattr(self, "_last_ctx_time", 0.0) < 0.30):
            return self._cached_ctx

        cls, title = "", ""
        if sys.platform == "win32":
            try:
                import ctypes
                hwnd = ctypes.windll.user32.GetForegroundWindow()
                if hwnd:
                    length = ctypes.windll.user32.GetWindowTextLengthW(hwnd)
                    if length > 0:
                        buf = ctypes.create_unicode_buffer(length + 1)
                        ctypes.windll.user32.GetWindowTextW(hwnd, buf, length + 1)
                        title = buf.value.lower()
                    class_buf = ctypes.create_unicode_buffer(256)
                    ctypes.windll.user32.GetClassNameW(hwnd, class_buf, 256)
                    cls = class_buf.value.lower()
            except Exception:
                pass
        # 1. KDE Plasma 6 Wayland (kdotool)
        elif shutil.which("kdotool"):
            try:
                w_id = subprocess.check_output(["kdotool", "getactivewindow"], timeout=0.10).decode().strip()
                if w_id:
                    cls = subprocess.check_output(["kdotool", "getwindowclassname", w_id], timeout=0.10).decode().strip().lower()
                    title = subprocess.check_output(["kdotool", "getwindowname", w_id], timeout=0.10).decode().strip().lower()
            except Exception:
                pass
        # 2. Hyprland Wayland (hyprctl)
        elif shutil.which("hyprctl"):
            try:
                out = subprocess.check_output(["hyprctl", "activewindow", "-j"], timeout=0.10).decode()
                import json
                data = json.loads(out)
                cls = data.get("class", "").lower()
                title = data.get("title", "").lower()
            except Exception:
                pass
        # 3. X11 fallback (xdotool)
        elif shutil.which("xdotool"):
            try:
                w_id = subprocess.check_output(["xdotool", "getactivewindow"], timeout=0.10).decode().strip()
                if w_id:
                    title = subprocess.check_output(["xdotool", "getwindowname", w_id], timeout=0.10).decode().strip().lower()
                    try:
                        cls = subprocess.check_output(["xdotool", "getwindowclassname", w_id], timeout=0.10).decode().strip().lower()
                    except Exception:
                        pass
            except Exception:
                pass

        is_browser = any(b in cls or b in title for b in ("firefox", "chromium", "chrome", "brave", "vivaldi", "zen", "opera", "edge", "librewolf", "tor", "arc"))
        is_media = any(m in title or m in cls for m in ("youtube", "netflix", "twitch", "spotify", "vlc", "mpv", "media player", "soundcloud", "bilibili"))
        tag = "MEDIA" if is_media else ("BROWSER" if is_browser else "DESKTOP")

        self._cached_ctx = {
            "class": cls,
            "title": title,
            "is_browser": is_browser,
            "is_media": is_media,
            "tag": tag,
        }
        self._last_ctx_time = now
        return self._cached_ctx

    def _send_next_video(self) -> None:
        """Advance to next video/track (Windows native + macOS Music/Spotify + playerctl next + hardware multimedia KEY_NEXTSONG 163 + YouTube Shift+N)."""
        if sys.platform == "win32":
            if _HAVE_PYAUTOGUI:
                try:
                    pyautogui.press("nexttrack", _pause=False)
                except Exception:
                    pass
                try:
                    pyautogui.hotkey("shift", "n", _pause=False)
                except Exception:
                    pass
            return

        if sys.platform == "darwin":
            try:
                from core.mac_input import send_media_control
                if send_media_control("next"):
                    return
            except Exception:
                pass
            if _HAVE_PYAUTOGUI:
                try:
                    pyautogui.hotkey("shift", "n", _pause=False)
                except Exception:
                    pass
            return

        # 1. MPRIS playerctl next
        try:
            subprocess.run(["playerctl", "next"], check=False, timeout=0.15)
        except Exception:
            pass

        # 2. Linux evdev hardware multimedia key KEY_NEXTSONG (163) via ydotool
        try:
            subprocess.run(["ydotool", "key", "-d", "20", "163:1", "163:0"], check=False, timeout=0.15)
        except Exception:
            pass

        # 3. YouTube web next video shortcut (Shift+N: key 42 + 49 with 25ms delay)
        try:
            subprocess.run(["ydotool", "key", "-d", "25", "42:1", "49:1", "49:0", "42:0"], check=False, timeout=0.20)
        except Exception:
            pass

        # 4. PyAutoGUI fallbacks
        if _HAVE_PYAUTOGUI:
            try:
                pyautogui.hotkey("shift", "n", _pause=False)
            except Exception:
                pass
            try:
                pyautogui.press("nexttrack", _pause=False)
            except Exception:
                pass

    def _send_prev_video(self) -> None:
        """Return to previous video/track (Windows native + macOS Music/Spotify + playerctl previous + hardware multimedia KEY_PREVIOUSSONG 165 + YouTube Shift+P)."""
        if sys.platform == "win32":
            if _HAVE_PYAUTOGUI:
                try:
                    pyautogui.press("prevtrack", _pause=False)
                except Exception:
                    pass
                try:
                    pyautogui.hotkey("shift", "p", _pause=False)
                except Exception:
                    pass
            return

        if sys.platform == "darwin":
            try:
                from core.mac_input import send_media_control
                if send_media_control("previous"):
                    return
            except Exception:
                pass
            if _HAVE_PYAUTOGUI:
                try:
                    pyautogui.hotkey("shift", "p", _pause=False)
                except Exception:
                    pass
            return

        # 1. MPRIS playerctl previous
        try:
            subprocess.run(["playerctl", "previous"], check=False, timeout=0.15)
        except Exception:
            pass

        # 2. Linux evdev hardware multimedia key KEY_PREVIOUSSONG (165) via ydotool
        try:
            subprocess.run(["ydotool", "key", "-d", "20", "165:1", "165:0"], check=False, timeout=0.15)
        except Exception:
            pass

        # 3. YouTube web prev video shortcut (Shift+P: key 42 + 25 with 25ms delay)
        try:
            subprocess.run(["ydotool", "key", "-d", "25", "42:1", "25:1", "25:0", "42:0"], check=False, timeout=0.20)
        except Exception:
            pass

        # 4. PyAutoGUI fallbacks
        if _HAVE_PYAUTOGUI:
            try:
                pyautogui.hotkey("shift", "p", _pause=False)
            except Exception:
                pass
            try:
                pyautogui.press("prevtrack", _pause=False)
            except Exception:
                pass

    def _send_scroll(self, direction: int) -> None:
        """Trigger mouse wheel scroll (Windows native Win32 + macOS CoreGraphics + Wayland ydotool + X11 xdotool + PyAutoGUI fallback)."""
        if sys.platform == "win32":
            try:
                import ctypes
                delta = 120 if direction > 0 else -120
                ctypes.windll.user32.mouse_event(0x0800, 0, 0, delta, 0)
                return
            except Exception:
                pass
            if _HAVE_PYAUTOGUI:
                try:
                    pyautogui.scroll(140 if direction > 0 else -140, _pause=False)
                except Exception:
                    pass
            return

        if sys.platform == "darwin":
            try:
                from core.mac_input import send_scroll as mac_scroll
                if mac_scroll(direction):
                    return
            except Exception:
                pass
            if _HAVE_PYAUTOGUI:
                try:
                    pyautogui.scroll(140 if direction > 0 else -140, _pause=False)
                except Exception:
                    pass
            return

        wheel_y = 1 if direction > 0 else -1
        # 1. Native Wayland ydotool (use `--` so negative wheel_y is never parsed as a flag)
        try:
            env = self._ydotool_env()
            res = subprocess.run(
                ["ydotool", "mousemove", "-w", "--", "0", str(wheel_y)],
                capture_output=True,
                timeout=0.15,
                env=env,
            )
            if res.returncode == 0:
                _GESTURE_LOG.debug("Scroll emitted via ydotool: wheel_y=%d", wheel_y)
                return
            _GESTURE_LOG.debug(
                "ydotool scroll failed (rc=%s): %s",
                res.returncode,
                (res.stderr or b"").decode("utf-8", errors="ignore").strip()[:120],
            )
        except Exception as exc:
            _GESTURE_LOG.debug("ydotool scroll error: %s", exc)

        # 2. X11 xdotool fallback (button 4 = up, button 5 = down)
        if shutil.which("xdotool"):
            btn = "4" if direction > 0 else "5"
            try:
                res = subprocess.run(["xdotool", "click", btn], capture_output=True, timeout=0.15)
                if res.returncode == 0:
                    _GESTURE_LOG.debug("Scroll emitted via xdotool: btn=%s", btn)
                    return
                _GESTURE_LOG.debug("xdotool scroll failed (rc=%s)", res.returncode)
            except Exception as exc:
                _GESTURE_LOG.debug("xdotool scroll error: %s", exc)

        # 3. PyAutoGUI fallback
        if _HAVE_PYAUTOGUI:
            try:
                amt = 140 if direction > 0 else -140
                pyautogui.scroll(amt, _pause=False)
                _GESTURE_LOG.debug("Scroll emitted via pyautogui: amt=%d", amt)
            except Exception as exc:
                _GESTURE_LOG.debug("pyautogui scroll error: %s", exc)

    def _send_play_pause(self) -> None:
        """Toggle media playback (YouTube, Spotify, etc.) via MPRIS and/or key synthetic fallback."""
        if sys.platform == "win32":
            if _HAVE_PYAUTOGUI:
                try:
                    pyautogui.press("playpause", _pause=False)
                except Exception:
                    pass
                try:
                    pyautogui.press("k", _pause=False)
                except Exception:
                    pass
            return

        if sys.platform == "darwin":
            try:
                from core.mac_input import send_media_control
                if send_media_control("playpause"):
                    return
            except Exception:
                pass
            if _HAVE_PYAUTOGUI:
                try:
                    pyautogui.press("playpause", _pause=False)
                except Exception:
                    pass
                try:
                    pyautogui.press("k", _pause=False)
                except Exception:
                    pass
            return

        handled = False
        try:
            res = subprocess.run(
                ["playerctl", "play-pause"],
                check=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=0.25,
            )
            if res.returncode == 0:
                handled = True
        except Exception:
            pass

        if not handled:
            # 1. Hardware Media Play/Pause (KEY_PLAYPAUSE = 164)
            try:
                subprocess.run(["ydotool", "key", "164:1", "164:0"], check=False, timeout=0.15)
            except Exception:
                pass

            # 2. Universal YouTube play/pause shortcut 'k' (KEY_K = 37)
            # NEVER send Space (KEY_SPACE=57) — Space opens focused links (e.g. YouTube Mixes) and scrolls!
            try:
                subprocess.run(["ydotool", "key", "37:1", "37:0"], check=False, timeout=0.15)
            except Exception:
                pass

            if _HAVE_PYAUTOGUI:
                try:
                    pyautogui.press("k", _pause=False)
                except Exception:
                    pass

    def _broadcast_vcam_frame(self, frame) -> None:
        """Deprecated no-op: Linux /dev/video10 mirroring is handled inside CameraManager."""
        return

    def start(self) -> bool:
        if self._running:
            return True

        if sys.platform == "darwin":
            try:
                from core.mac_input import is_accessibility_trusted
                if not is_accessibility_trusted():
                    if self.on_log:
                        self.on_log("WARN: macOS Accessibility permissions required for mouse & keyboard control. Enable in System Settings -> Privacy & Security -> Accessibility.")
            except Exception:
                pass

        from core.camera_manager import validate_cv2
        ok_cv2, _, cv2_diag = validate_cv2(cv2)
        if not ok_cv2:
            msg = (
                f"Broken OpenCV (cv2) module ({cv2_diag}). "
                "Reinstall single package: pip uninstall opencv-python && pip install opencv-contrib-python"
            )
            if self.on_log:
                self.on_log(f"ERR: {msg}")
            self._emit_state("error", msg)
            return False

        if not _HAVE_MEDIAPIPE:
            msg = "MediaPipe is not available for gesture tracking."
            if self.on_log:
                self.on_log(f"ERR: {msg}")
            self._emit_state("error", msg)
            return False

        if _USE_TASKS_API and not _find_model_path():
            msg = "hand_landmarker.task model file not found in config/."
            if self.on_log:
                self.on_log(f"ERR: {msg}")
            self._emit_state("error", msg)
            return False

        mgr = self._get_cam_manager()
        self._last_frame_id = 0
        self._error_emitted = False
        self._running = True
        self._emit_state("starting", f"Opening camera {self.camera_index}...")

        if self._state_listener is None:
            def _on_cam_state(state: str, detail: str) -> None:
                if not self._running and state not in ("idle", "error"):
                    return
                if state == "error":
                    self._running = False
                    if not self._error_emitted:
                        self._error_emitted = True
                        self._emit_state("error", detail)
                    return
                if state in ("starting", "active", "reconnecting"):
                    self._emit_state(state, detail)
            self._state_listener = _on_cam_state
        mgr.add_state_listener(self._state_listener)

        ok = mgr.acquire(
            self._consumer_name,
            camera_index=self.camera_index,
            width=640,
            height=480,
            fps=30,
            strict_index=self._strict_index,
        )
        if not ok:
            mgr.remove_state_listener(self._state_listener)
            self._running = False
            msg = "Failed to subscribe to shared CameraManager."
            if self.on_log:
                self.on_log(f"ERR: {msg}")
            self._emit_state("error", msg)
            return False

        self._thread = threading.Thread(
            target=self._worker_loop,
            daemon=True,
            name="bt-gesture-tracker",
        )
        self._thread.start()
        return True

    def stop(self) -> None:
        self._running = False
        self.emergency_release()
        mgr = self._camera_mgr
        if mgr is not None:
            try:
                if self._state_listener is not None:
                    mgr.remove_state_listener(self._state_listener)
            except Exception:
                pass
            try:
                mgr.release(self._consumer_name)
            except Exception:
                pass
        cur = threading.current_thread()
        if self._thread and self._thread.is_alive() and self._thread != cur:
            try:
                self._thread.join(timeout=0.6)
            except Exception:
                pass
        self._thread = None
        self._stop_pilot()
        self._emit_state("idle", "")
        self._smooth_x = None
        self._smooth_y = None
        self._smooth_dx = 0.0
        self._smooth_dy = 0.0
        self._pointer_lost_frames = 0
        self._prev_point_x = None
        self._prev_point_y = None
        self._filter_x = None
        self._filter_y = None
        self._release_pinch()
        self._fist_start_time = None
        self._fist_grace_frames = 0
        self._fist_armed = False
        self._fist_seen_frames = 0
        self._thumbs_start_time = None
        self._tab_start_time = None
        self._pinky_hold_start = None
        self._pinky_grace_frames = 0
        self._open_palm_start_time = None
        self._hold_progress = 0.0
        self._hold_label = ""

    def _next_frame(self, timeout: float = 0.25) -> Optional[np.ndarray]:
        """Pull newest frame from shared CameraManager without busy-waiting.

        Returns None on transient wait timeout or stops the loop on camera error.
        """
        mgr = self._get_cam_manager()
        fid, frame, _ts = mgr.get_latest_frame(
            last_frame_id=self._last_frame_id,
            timeout=timeout,
            copy=False,
            consumer_name=self._consumer_name,
        )
        if frame is not None:
            self._last_frame_id = fid
            if self._camera_state != "active":
                info = mgr.get_opened_info()
                detail = info.get("detail") or f"Camera {self.camera_index} active"
                self._emit_state("active", detail)
            return frame
        state, detail = mgr.get_state()
        if state == "error":
            self._running = False
            if not self._error_emitted:
                self._error_emitted = True
                err_txt = detail or "Camera failed to deliver frames."
                if self.on_log:
                    self.on_log(f"ERR: {err_txt}")
                self._emit_state("error", err_txt)
        elif state == "idle" and self._running:
            self._running = False
            if not self._error_emitted:
                self._error_emitted = True
                err_txt = "Camera stream closed unexpectedly."
                if self.on_log:
                    self.on_log(f"ERR: {err_txt}")
                self._emit_state("error", err_txt)
        return None

    def _worker_loop(self) -> None:
        mgr = self._get_cam_manager()
        self._ensure_pilot()
        try:
            if _USE_TASKS_API:
                self._run_tasks_loop()
            elif _MP_HANDS_LEGACY:
                self._run_legacy_loop()
            else:
                self._running = False
                self._emit_state("error", "MediaPipe hand tracker unavailable.")
        except Exception as e:
            cv2_file = getattr(cv2, "__file__", None) or "<namespace/unknown>"
            cv2_ver = getattr(cv2, "__version__", None) or "<unknown>"
            msg = f"Gesture tracker loop failed: {e} (cv2={cv2_ver}, path={cv2_file})"
            if self.on_log:
                self.on_log(f"ERR: {msg}")
            self._emit_state("error", msg)
        finally:
            self._running = False
            try:
                if self._state_listener is not None:
                    mgr.remove_state_listener(self._state_listener)
            except Exception:
                pass
            try:
                mgr.release(self._consumer_name)
            except Exception:
                pass
            self._release_pinch()
            self._stop_pilot()
            self._thread = None

    def _run_tasks_loop(self) -> None:
        import mediapipe as mp
        from mediapipe.tasks import python
        from mediapipe.tasks.python import vision

        model_path = _find_model_path()
        if not model_path:
            msg = "hand_landmarker.task model file not found in config/."
            if self.on_log:
                self.on_log(f"ERR: {msg}")
            self._emit_state("error", msg)
            return

        try:
            # Prefer model_asset_buffer so Windows paths with spaces/Unicode or PyInstaller
            # frozen directories never fail inside MediaPipe's C++ file loader.
            model_bytes = Path(model_path).read_bytes()
            base_options = python.BaseOptions(model_asset_buffer=model_bytes)
            log.info("Loaded hand_landmarker.task via model_asset_buffer (%d bytes) from %s", len(model_bytes), model_path)
        except Exception as buf_exc:
            log.warning("model_asset_buffer failed (%s); falling back to model_asset_path=%s", buf_exc, model_path)
            base_options = python.BaseOptions(model_asset_path=model_path)
        options = vision.HandLandmarkerOptions(
            base_options=base_options,
            running_mode=vision.RunningMode.IMAGE,
            num_hands=1,
            min_hand_detection_confidence=0.50,
            min_tracking_confidence=0.50,
        )
        try:
            detector = vision.HandLandmarker.create_from_options(options)
            log.info("MediaPipe HandLandmarker initialized successfully.")
        except Exception as e:
            msg = f"Failed to initialize HandLandmarker detector: {e}"
            log.error("%s", msg)
            if self.on_log:
                self.on_log(f"ERR: {msg}")
            self._emit_state("error", msg)
            return

        from core.camera_manager import normalize_bgr_frame
        detect_errors = 0
        logged_first_frame = False
        try:
            while self._running:
                frame = self._next_frame(timeout=0.08 if (self._is_mouse_down or self._is_pinching) else 0.25)
                if frame is None:
                    if self._is_mouse_down or self._is_pinching:
                        self._no_hand_frames += 1
                        if self._no_hand_frames >= self.PINCH_DROP_GRACE_FRAMES:
                            self._on_no_hand()
                    continue

                frame = normalize_bgr_frame(frame, cv2)
                if frame is None:
                    if self._is_mouse_down or self._is_pinching:
                        self._no_hand_frames += 1
                        if self._no_hand_frames >= self.PINCH_DROP_GRACE_FRAMES:
                            self._on_no_hand()
                    continue
                if not logged_first_frame:
                    logged_first_frame = True
                    log.info(
                        "GestureTracker received first frame: shape=%s dtype=%s mean=%.1f std=%.1f",
                        getattr(frame, "shape", "?"),
                        getattr(frame, "dtype", "?"),
                        float(np.mean(frame[::8, ::8])),
                        float(np.std(frame[::8, ::8])),
                    )

                # cv2.flip returns a new writable buffer — never mutates shared CameraManager frame
                frame = cv2.flip(frame, 1)
                rgb = np.ascontiguousarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB), dtype=np.uint8)
                mp_image = mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb)

                try:
                    detection_result = detector.detect(mp_image)
                    detect_errors = 0
                    landmarks = detection_result.hand_landmarks[0] if detection_result.hand_landmarks else None
                    handedness = None
                    try:
                        h_list = getattr(detection_result, "handedness", None)
                        if h_list and h_list[0]:
                            handedness = getattr(h_list[0][0], "category_name", None)
                    except Exception:
                        handedness = None
                    allowed = self._pilot_gate(frame, landmarks)
                    if landmarks is not None and allowed:
                        fh, fw = frame.shape[:2]
                        self._process_hand_landmarks(landmarks, frame_width=fw, frame_height=fh, handedness=handedness)
                        annotated = self._render_annotated_frame(
                            frame, landmarks, self._detected_gesture_name, self._hold_progress, self._hold_label
                        )
                    elif landmarks is not None and not allowed:
                        # Hand belongs to someone else or Pilot is not verified: block and release safely.
                        self._on_no_hand()
                        annotated = self._render_annotated_frame(frame, None, self._pilot_blocked_text(), 0.0, "")
                    else:
                        if self._is_mouse_down or self._is_pinching:
                            self._no_hand_frames += 1
                            if self._no_hand_frames > self.PINCH_DROP_GRACE_FRAMES:
                                self._on_no_hand()
                        else:
                            self._on_no_hand()
                        annotated = self._render_annotated_frame(frame, None, "SEARCHING FOR HAND...", 0.0, "")

                    if self._pilot is not None:
                        try:
                            self._pilot.draw_overlay(annotated)
                        except Exception:
                            pass

                    if self.on_frame:
                        try:
                            self.on_frame(annotated)
                        except Exception:
                            pass
                except Exception as exc:
                    detect_errors += 1
                    if detect_errors == 1 or detect_errors % 30 == 0:
                        log.error("Gesture frame processing failed (%dx): %s", detect_errors, exc)
                        if self.on_log:
                            self.on_log(f"ERR: Gesture frame processing failed ({detect_errors}x): {exc}")
                    time.sleep(0.01)
                    continue
        finally:
            try:
                detector.close()
            except Exception:
                pass

    def _run_legacy_loop(self) -> None:
        try:
            hands = _MP_HANDS_LEGACY.Hands(
                static_image_mode=False,
                max_num_hands=1,
                min_detection_confidence=0.50,
                min_tracking_confidence=0.50,
            )
        except Exception as e:
            msg = f"Failed to initialize MediaPipe Hands: {e}"
            if self.on_log:
                self.on_log(f"ERR: {msg}")
            self._emit_state("error", msg)
            return

        detect_errors = 0
        try:
            while self._running:
                frame = self._next_frame(timeout=0.08 if (self._is_mouse_down or self._is_pinching) else 0.25)
                if frame is None:
                    if self._is_mouse_down or self._is_pinching:
                        self._no_hand_frames += 1
                        if self._no_hand_frames >= self.PINCH_DROP_GRACE_FRAMES:
                            self._on_no_hand()
                    continue

                # cv2.flip returns a new writable buffer — never mutates shared CameraManager frame
                frame = cv2.flip(frame, 1)
                rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)

                try:
                    res = hands.process(rgb)
                    detect_errors = 0
                    landmarks = res.multi_hand_landmarks[0].landmark if res.multi_hand_landmarks else None
                    handedness = None
                    try:
                        mh = getattr(res, "multi_handedness", None)
                        if mh and mh[0].classification:
                            handedness = mh[0].classification[0].label
                    except Exception:
                        handedness = None
                    allowed = self._pilot_gate(frame, landmarks)
                    if landmarks is not None and allowed:
                        fh, fw = frame.shape[:2]
                        self._process_hand_landmarks(landmarks, frame_width=fw, frame_height=fh, handedness=handedness)
                        annotated = self._render_annotated_frame(
                            frame, landmarks, self._detected_gesture_name, self._hold_progress, self._hold_label
                        )
                    elif landmarks is not None and not allowed:
                        # Hand belongs to someone else or Pilot is not verified: block and release safely.
                        self._on_no_hand()
                        annotated = self._render_annotated_frame(frame, None, self._pilot_blocked_text(), 0.0, "")
                    else:
                        if self._is_mouse_down or self._is_pinching:
                            self._no_hand_frames += 1
                            if self._no_hand_frames > self.PINCH_DROP_GRACE_FRAMES:
                                self._on_no_hand()
                        else:
                            self._on_no_hand()
                        annotated = self._render_annotated_frame(frame, None, "SEARCHING FOR HAND...", 0.0, "")

                    if self._pilot is not None:
                        try:
                            self._pilot.draw_overlay(annotated)
                        except Exception:
                            pass

                    if self.on_frame:
                        try:
                            self.on_frame(annotated)
                        except Exception:
                            pass
                except Exception as exc:
                    detect_errors += 1
                    if detect_errors == 1 or detect_errors % 30 == 0:
                        if self.on_log:
                            self.on_log(f"ERR: Gesture frame processing failed ({detect_errors}x): {exc}")
                    time.sleep(0.01)
                    continue
        finally:
            try:
                hands.close()
            except Exception:
                pass

    def _render_annotated_frame(
        self, frame: np.ndarray, landmarks, gesture_text: str, hold_progress: float = 0.0, hold_label: str = ""
    ) -> np.ndarray:
        """Render glowing cyan hand skeleton and tactical HUD feedback badge on video feed."""
        annotated = frame.copy()
        h, w = frame.shape[:2]

        if landmarks is not None:
            # Map normalized coords to pixel coordinates
            pts = []
            for lm in landmarks:
                px = max(0, min(w - 1, int(lm.x * w)))
                py = max(0, min(h - 1, int(lm.y * h)))
                pts.append((px, py))

            # Draw bones (cyan)
            for i1, i2 in _HAND_CONNECTIONS:
                if i1 < len(pts) and i2 < len(pts):
                    cv2.line(annotated, pts[i1], pts[i2], (255, 230, 0), 2, cv2.LINE_AA)

            # Draw joints
            for idx, pt in enumerate(pts):
                if idx in (4, 8, 12, 16, 20):  # Fingertips (amber/orange tactical marker)
                    cv2.circle(annotated, pt, 5, (0, 140, 255), -1, cv2.LINE_AA)
                    cv2.circle(annotated, pt, 7, (0, 230, 255), 1, cv2.LINE_AA)
                elif idx == 0:  # Wrist base
                    cv2.circle(annotated, pt, 5, (255, 200, 0), -1, cv2.LINE_AA)
                else:  # Finger joint
                    cv2.circle(annotated, pt, 3, (255, 230, 0), -1, cv2.LINE_AA)

            # Draw tactical pinch targeting reticle when user pinches thumb + index
            if self._is_pinching and len(pts) > 8:
                mx = (pts[4][0] + pts[8][0]) // 2
                my = (pts[4][1] + pts[8][1]) // 2
                reticle_col = (0, 255, 136) if self._is_mouse_down else (0, 255, 255)
                cv2.line(annotated, pts[4], pts[8], reticle_col, 2, cv2.LINE_AA)
                cv2.circle(annotated, (mx, my), 11, reticle_col, 2, cv2.LINE_AA)
                cv2.circle(annotated, (mx, my), 4, reticle_col, -1, cv2.LINE_AA)
                reticle_lbl = "PINCH [DRAG]" if self._is_mouse_down else "PINCH"
                cv2.putText(annotated, reticle_lbl, (mx + 15, my + 5),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.44, reticle_col, 1, cv2.LINE_AA)

        # Tactical HUD Header Banner (semi-transparent dark bar)
        banner_h = 28
        cv2.rectangle(annotated, (0, 0), (w, banner_h), (8, 14, 20), -1)
        cv2.line(annotated, (0, banner_h), (w, banner_h), (255, 230, 0), 1)

        ctx = self._get_active_context()
        tag = ctx.get("tag", "SYS")
        prof_name = GESTURE_PROFILES.get(getattr(self, "_current_profile", "balanced"), {}).get("name", "BALANCED")

        if hold_progress > 0.05 and hold_label:
            pct = int(min(1.0, hold_progress) * 100)
            txt = f"[{tag} | {prof_name}] {hold_label}: {pct}%"
            # Visual transition from alert amber to confirmation cyan
            bar_color = (0, 165, 255) if pct < 85 else (0, 255, 255)
            cv2.putText(annotated, txt, (8, 18), cv2.FONT_HERSHEY_SIMPLEX, 0.44, bar_color, 1, cv2.LINE_AA)
            bar_w = int((w - 16) * min(1.0, hold_progress))
            cv2.rectangle(annotated, (8, 22), (8 + bar_w, 25), bar_color, -1)
        else:
            color = (255, 230, 0) if landmarks is not None else (140, 160, 180)
            txt = f"AI: [{tag} | {prof_name}] {gesture_text}"
            cv2.putText(annotated, txt, (8, 18), cv2.FONT_HERSHEY_SIMPLEX, 0.44, color, 1, cv2.LINE_AA)

        # Compact state + raw/smooth d48 + MOUSE: DOWN/UP + pinch exit counter + tab-cooldown pill on Live HUD overlay ONLY
        mouse_down = bool(getattr(self, "_is_mouse_down", False))
        mouse_lbl = "DOWN" if mouse_down else "UP"
        exit_cnt = int(getattr(self, "_pinch_exit_frames", 0))
        drop_cnt = int(getattr(self, "_no_hand_frames", 0))
        cd_rem = max(0.0, float(getattr(self, "_pinch_tab_cooldown_until", 0.0)) - time.monotonic())
        cd_sfx = f"  CD:{cd_rem:.2f}s" if cd_rem > 0.01 else ""
        if landmarks is not None:
            hud_st = getattr(self, "_live_hud_state", "IDLE")
            d48_raw_val = float(getattr(self, "_live_d48_raw", 0.0))
            d48_val = float(getattr(self, "_live_d48", 0.0))
            pill_txt = (
                f"{hud_st}  raw={d48_raw_val:.2f} smooth={d48_val:.2f}  "
                f"MOUSE: {mouse_lbl}  exit={exit_cnt}/{self.PINCH_EXIT_FRAMES}{cd_sfx}"
            )
            st_col = (0, 255, 136) if mouse_down else ((0, 140, 255) if hud_st in ("FIST", "TAB") else (255, 230, 0))
        else:
            drop_sfx = f" ({drop_cnt}/{self.PINCH_DROP_GRACE_FRAMES})" if mouse_down else ""
            pill_txt = f"NO HAND{drop_sfx}  MOUSE: {mouse_lbl}  exit={exit_cnt}/{self.PINCH_EXIT_FRAMES}{cd_sfx}"
            st_col = (0, 255, 136) if mouse_down else (140, 160, 180)
        (tw, _th), _bl = cv2.getTextSize(pill_txt, cv2.FONT_HERSHEY_SIMPLEX, 0.37, 1)
        pill_x2 = min(w - 6, 16 + tw + 6)
        cv2.rectangle(annotated, (6, h - 24), (pill_x2, h - 6), (8, 14, 20), -1)
        cv2.rectangle(annotated, (6, h - 24), (pill_x2, h - 6), st_col, 1)
        cv2.putText(annotated, pill_txt, (11, h - 11), cv2.FONT_HERSHEY_SIMPLEX, 0.37, st_col, 1, cv2.LINE_AA)
        m_err = getattr(self, "_mouse_backend_err", "")
        if m_err:
            cv2.putText(annotated, m_err[:44], (8, h - 30), cv2.FONT_HERSHEY_SIMPLEX, 0.34, (80, 90, 255), 1, cv2.LINE_AA)

        return annotated

    def _preempt_for_point_to_ask(self) -> None:
        """Cleanly release any active gesture before Point-to-Ask takes exclusive ownership."""
        self._release_pinch()
        if getattr(self, "_is_mouse_down", False):
            self._is_mouse_down = False
            self._send_mouse_up()
        self._pinch_consec_frames = 0
        self._pinch_exit_frames = 0
        self._filter_x = None
        self._filter_y = None
        self._prev_filt_x = None
        self._prev_filt_y = None
        self._sub_px_x = 0.0
        self._sub_px_y = 0.0
        self._smooth_dx = 0.0
        self._smooth_dy = 0.0
        self._prev_scroll_y = None
        self._2f_grace_frames = 0
        self._3f_grace_frames = 0
        self._last_3f_x = None
        self._last_3f_y = None
        self._last_shaka_y = None
        self._tab_start_time = None
        self._pinky_hold_start = None
        self._pinky_grace_frames = 0
        self._thumbs_start_time = None
        self._thumbs_grace_frames = 0
        self._open_palm_start_time = None
        self._fist_start_time = None
        self._fist_grace_frames = 0
        self._fist_seen_frames = 0
        self._fist_armed = False

    def _on_no_hand(self) -> None:
        if getattr(self, "_p2a", None) is not None:
            try:
                self._p2a.on_hand_lost()
            except Exception:
                pass
        self._filter_x = None
        self._filter_y = None
        self._prev_filt_x = None
        self._prev_filt_y = None
        self._sub_px_x = 0.0
        self._sub_px_y = 0.0
        self._smooth_dx = 0.0
        self._smooth_dy = 0.0
        self._pointer_lost_frames = 0
        self._prev_point_x = None
        self._prev_point_y = None
        self._release_pinch()
        self._no_hand_frames = 0
        self._d48_ema = None
        self._live_hud_state = "IDLE"
        self._live_d48_raw = 0.0
        self._live_d48 = 0.0
        self._open_palm_start_time = None
        self._tab_start_time = None
        self._pinky_hold_start = None
        self._pinky_grace_frames = 0
        self._2f_grace_frames = 0
        self._3f_grace_frames = 0
        self._thumbs_grace_frames = 0
        self._palm_hold_start = 0.0
        self._prev_scroll_y = None
        self._last_3f_x = None
        self._last_3f_y = None
        self._last_shaka_y = None
        self._thumbs_start_time = None
        self._fist_start_time = None
        self._fist_grace_frames = 0
        if (time.monotonic() - getattr(self, '_fist_armed_t', 0.0)) > 1.0:
            self._fist_armed = False
            self._fist_seen_frames = 0
        self._hold_progress = 0.0
        self._hold_label = ""
        self._detected_gesture_name = "SEARCHING"
        update_gesture_state("IDLE", hand_visible=False, pinch_ratio=0.0, cursor_xy=[0.0, 0.0])

    def _process_hand_landmarks(self, lms, frame_width: int = 640, frame_height: int = 480, handedness: Optional[str] = None) -> None:
        """
        Evaluate landmarks and dispatch clean, non-conflicting gestures.
        Converts normalized landmarks to true 2D pixel coordinates (never using z-axis).
        Landmark indices:
          0: Wrist
          4: Thumb tip, 2: Thumb MCP
          8: Index tip, 6: Index PIP, 5: Index MCP
          12: Middle tip, 10: Middle PIP, 9: Middle MCP
          16: Ring tip, 14: Ring PIP, 13: Ring MCP
          20: Pinky tip, 18: Pinky PIP, 17: Pinky MCP
        """
        now = time.monotonic()

        # Reset per-frame hold progress
        self._hold_progress = 0.0
        self._hold_label = ""

        # Normalized coordinates
        wrist = lms[0]
        thumb_tip, thumb_ip, thumb_mcp = lms[4], lms[3], lms[2]
        idx_tip, idx_pip, idx_mcp = lms[8], lms[6], lms[5]
        mid_tip, mid_pip, mid_mcp = lms[12], lms[10], lms[9]
        rng_tip, rng_pip, rng_mcp = lms[16], lms[14], lms[13]
        pnk_tip, pnk_pip, pnk_mcp = lms[20], lms[18], lms[17]

        # True 2D pixel coordinates (no Z-axis noise, no aspect-ratio distortion)
        fw = float(max(frame_width, 1))
        fh = float(max(frame_height, 1))

        def px_pt(lm) -> tuple[float, float]:
            return (lm.x * fw, lm.y * fh)

        def dist_px(p1, p2) -> float:
            x1, y1 = px_pt(p1)
            x2, y2 = px_pt(p2)
            return math.hypot(x1 - x2, y1 - y2)

        def dist(p1, p2) -> float:
            return math.hypot(p1.x - p2.x, p1.y - p2.y)

        # Scale-invariant 2D pixel palm reference (wrist [0] to middle MCP [9])
        palm_size_px = dist_px(wrist, mid_mcp)
        palm_size = dist(wrist, mid_mcp)
        if palm_size < float(GESTURE_CONFIG["min_palm_size"]) or palm_size_px < float(GESTURE_CONFIG["min_palm_size_px"]):
            if self._is_mouse_down or self._is_pinching:
                self._no_hand_frames += 1
                if self._no_hand_frames > self.PINCH_DROP_GRACE_FRAMES:
                    self._on_no_hand()
                    self._detected_gesture_name = "SEARCHING"
                else:
                    self._live_hud_state = f"NO HAND ({self._no_hand_frames}/{self.PINCH_DROP_GRACE_FRAMES})"
                    self._detected_gesture_name = "PINCH: HOLD (GRACE)"
            else:
                self._on_no_hand()
                self._detected_gesture_name = "SEARCHING"
            return
        self._no_hand_frames = 0

        self._last_hand_frame_t = now

        _feats = extract_gesture_features(lms, frame_w=frame_width, frame_h=frame_height)
        _p2a_holding = False
        if getattr(self, "_p2a", None) is not None:
            try:
                _p2a_holding = self._p2a.state.value in ("ANCHORED", "RESIZING")
            except Exception:
                _p2a_holding = False
        _winner = classify_primary_gesture(_feats, holding_p2a=_p2a_holding)
        if getattr(self, "_p2a", None) is not None and getattr(self._p2a, "debug", False):
            last_dbg = getattr(self, "_p2a_dbg_last_t", 0.0)
            if (now - last_dbg) >= 0.25:
                self._p2a_dbg_last_t = now
                if _feats.get("valid"):
                    fails = explain_p2a_reject(_feats, holding_p2a=_p2a_holding)
                    fail_str = f" FAIL: {', '.join(fails)}" if fails else " OK"
                    print(f"[P2A-DBG] winner={_winner} palm={float(_feats['palm']):.3f} d_ti={float(_feats['d_ti']):.2f} d_tm={float(_feats['d_tm']):.2f} d_im={float(_feats['d_im']):.2f} idx_ext={float(_feats['index_ext']):.2f} mid_ext={float(_feats['middle_ext']):.2f} rng={_feats['ring_closed']} pnk={_feats['pinky_closed']}{fail_str}", flush=True)
                else:
                    print(f"[P2A-DBG] DROPPED palm={float(_feats.get('palm', 0.0)):.3f}<{THREE_WAY_GESTURE_CONFIG['min_palm']:.2f}", flush=True)
        if getattr(self, "_p2a", None) is not None:
            decision = self._p2a.on_three_finger_frame(lms, handedness=handedness, frame_w=frame_width, frame_h=frame_height)
            if decision.preempt_active:
                self._preempt_for_point_to_ask()
            if decision.consumed or decision.suppress_normal:
                self._live_hud_state = "P2A" if decision.consumed else "P2A WAIT"
                self._detected_gesture_name = f"POINT-TO-ASK [{decision.state.value}]"
                return
        if _winner == "POINT_TO_ASK":
            self._prev_scroll_y = None
            self._2f_grace_frames = 0
            self._pinch_consec_frames = 0
            return

        # Hand-scale normalization (wrist #0 -> middle_mcp #9) in true 2D pixel space
        # Fast EMA (0.45 * raw + 0.55 * prev) eliminates single-frame MediaPipe jitter; reset only when hand is lost.
        hand_scale_px = max(palm_size_px, 1.0)
        pinch_dist_px = dist_px(thumb_tip, idx_tip)
        d48_raw = pinch_dist_px / hand_scale_px
        alpha = self.PINCH_EMA_ALPHA
        if self._d48_ema is None:
            self._d48_ema = d48_raw
        else:
            self._d48_ema = alpha * d48_raw + (1.0 - alpha) * self._d48_ema
        d48 = self._d48_ema
        self._live_d48_raw = d48_raw
        self._live_d48 = d48

        # Remaining fingers (middle #12, ring #16, pinky #20) extension check relative to wrist.
        # Pure rotation-invariant radial distance (NO raw Y-comparison, which falsely marks curled
        # closed-fist fingertips as extended under slight camera tilt/foreshortening!).
        mid_not_curled = dist_px(wrist, mid_tip) > dist_px(wrist, mid_pip) * 1.05
        rng_not_curled = dist_px(wrist, rng_tip) > dist_px(wrist, rng_pip) * 1.05
        pnk_not_curled = dist_px(wrist, pnk_tip) > dist_px(wrist, pnk_pip) * 1.05
        other_extended_count = int(mid_not_curled) + int(rng_not_curled) + int(pnk_not_curled)

        # Allow both classic open-hand/OK-sign pinch (>=2 other fingers relaxed) AND
        # pointer-mode pinch (index extended past PIP/MCP while mid/ring/pinky curled).
        # Both closed fists and Thumbs Up fail cleanly because the index tip is curled inside palm.
        open_pinch_ok = other_extended_count >= 2
        pointer_pinch_ok = (
            (not open_pinch_ok)
            and (dist_px(wrist, idx_tip) > dist_px(wrist, idx_pip) * 1.08)
            and (dist_px(idx_tip, idx_mcp) > palm_size_px * 0.68)
        )
        pinch_fingers_ok = (_winner == "NORMAL_SELECT") and (open_pinch_ok or pointer_pinch_ok)

        # ── PRIORITY 1: PINCH (LEFT-CLICK HOLD & DRAG) — EVALUATED BEFORE FIST ─
        # Enter: smooth_d48 < PINCH_ENTER_THRESHOLD (0.32) AND >=2 of middle/ring/pinky not curled for 2 frames.
        # Exit:  smooth_d48 > PINCH_EXIT_THRESHOLD (0.45) for PINCH_EXIT_FRAMES (3) consecutive frames
        #        (~0.10-0.13s at 30 FPS). No 1-frame bypass so jitter spikes never drop a drag.
        # While is_pinching == True, cursor keeps updating every frame and ALL other gestures are blocked.
        pinch_edge_waiting = False
        if self._is_pinching:
            if d48 > self.PINCH_EXIT_THRESHOLD:
                self._pinch_exit_frames += 1
                if self._pinch_exit_frames >= self.PINCH_EXIT_FRAMES:
                    self._release_pinch()
                    is_pinched = False
                else:
                    pinch_edge_waiting = True
                    is_pinched = True
            else:
                self._pinch_exit_frames = 0
                is_pinched = True
        else:
            if pinch_fingers_ok and d48 < self.PINCH_ENTER_THRESHOLD:
                self._pinch_consec_frames += 1
                if self._pinch_consec_frames >= self.PINCH_ENTER_FRAMES:
                    is_pinched = True
                else:
                    # Prevent lower-priority handlers (e.g. pointing) from wiping pinch counter on frame 1
                    self._live_hud_state = "PINCH?"
                    self._detected_gesture_name = "PINCH: DETECTING"
                    return
            else:
                self._pinch_consec_frames = 0
                is_pinched = False

        if is_pinched:
            self._live_hud_state = "PINCH?" if pinch_edge_waiting else "PINCH [DRAG]"
            self._detected_gesture_name = "PINCH: RELEASING" if pinch_edge_waiting else "PINCH [DRAG]"
            self._prev_scroll_y = None
            self._2f_grace_frames = 0
            self._tab_start_time = None
            self._pinky_hold_start = None
            self._pinky_grace_frames = 0
            self._thumbs_start_time = None
            self._thumbs_grace_frames = 0
            self._3f_grace_frames = 0
            self._open_palm_start_time = None
            self._fist_start_time = None
            self._fist_grace_frames = 0
            self._fist_seen_frames = 0
            self._fist_armed = False
            self._last_3f_x = None
            self._last_3f_y = None
            self._last_shaka_y = None

            if not self._is_pinching:
                self._is_pinching = True
                self._pinch_exit_frames = 0
                self._last_click_time = now
                # Reset relative cursor filter on enter so drag starts smoothly with zero jump
                self._filter_x = None
                self._filter_y = None
                self._prev_filt_x = None
                self._prev_filt_y = None
                self._sub_px_x = 0.0
                self._sub_px_y = 0.0
                self._smooth_dx = 0.0
                self._smooth_dy = 0.0
                if not self._is_mouse_down:
                    self._is_mouse_down = True
                    try:
                        self._start_window_drag(mid_mcp.x, mid_mcp.y)
                    except Exception:
                        pass

            # Drag the currently active window smoothly while pinching
            self._update_window_drag(now, mid_mcp.x, mid_mcp.y)
            update_gesture_state(
                "PINCH_HOLD",
                hand_visible=True,
                pinch_ratio=d48,
                cursor_xy=[mid_mcp.x, mid_mcp.y],
            )

            if self.on_finger_pointer:
                try:
                    self.on_finger_pointer(mid_mcp.x, mid_mcp.y, "drag")
                except Exception:
                    pass
            return

        # Reset HUD state for non-pinch branches so stale labels (e.g. PINCH?/FIST/TAB) never persist
        self._live_hud_state = "IDLE"
        update_gesture_state(
            "CURSOR" if idx_tip is not None else "IDLE",
            hand_visible=True,
            pinch_ratio=d48,
            cursor_xy=[idx_tip.x, idx_tip.y],
        )

        # Block CLOSED_HAND / FIST and scroll whenever reaching for a pinch with relaxed/open fingers
        near_pinch = open_pinch_ok and (d48 < self.PINCH_FAST_EXIT_THRESHOLD)

        # Scale- and rotation-invariant curling & extension tests
        # A finger is curled if its tip is tucked close to MCP/palm and its radial distance from wrist is <= PIP
        def is_extended(tip, pip, mcp, ratio=1.12) -> bool:
            return (dist(tip, wrist) > dist(pip, wrist) * ratio) and (dist(tip, mcp) > palm_size * 0.65)

        # A finger is curled if it is folded inward toward palm/MCP or retracted radially
        def is_curled(tip, pip, mcp) -> bool:
            return (dist(tip, mcp) < palm_size * 0.75) or (dist(tip, wrist) <= dist(pip, wrist) * 1.06)

        idx_curled = is_curled(idx_tip, idx_pip, idx_mcp)
        mid_curled = is_curled(mid_tip, mid_pip, mid_mcp)
        rng_curled = is_curled(rng_tip, rng_pip, rng_mcp)
        pnk_curled = is_curled(pnk_tip, pnk_pip, pnk_mcp)

        idx_ext = is_extended(idx_tip, idx_pip, idx_mcp, 1.10)
        mid_ext = is_extended(mid_tip, mid_pip, mid_mcp, 1.10)
        rng_ext = is_extended(rng_tip, rng_pip, rng_mcp, 1.08)   # Natural biomechanical tolerance for ring finger
        pnk_ext = is_extended(pnk_tip, pnk_pip, pnk_mcp, 1.08)

        # Count how many of the 4 fingers are curled into palm
        curled_count = sum([idx_curled, mid_curled, rng_curled, pnk_curled])
        no_fingers_ext = (not idx_ext and not mid_ext and not rng_ext and not pnk_ext)
        four_main_ext = idx_ext and mid_ext and rng_ext and pnk_ext

        # Thumb extension tests:
        # 1. Thumb extended away from palm center
        thumb_ext = (dist(thumb_tip, mid_mcp) > palm_size * 0.58) and (dist(thumb_tip, thumb_mcp) > palm_size * 0.45)

        # 2. Thumb pointing high UP into the air (Thumbs Up gesture)
        thumb_is_up = (
            thumb_ext and
            (thumb_tip.y < idx_mcp.y - palm_size * 0.20) and
            (thumb_tip.y < thumb_mcp.y - palm_size * 0.30)
        )

        # 3. Strict Thumb Tucked / Closed against knuckles & palm (Closed Fist)
        # Distance from thumb tip (landmark 4) to index MCP (5) or middle MCP (9) or index PIP (6)
        # must be small relative to hand scale (palm_size), AND thumb is not pointing up, AND thumb is not extended
        thumb_fist_closed = (
            not thumb_is_up and not thumb_ext and (
                dist(thumb_tip, idx_mcp) < palm_size * 0.55 or
                dist(thumb_tip, mid_mcp) < palm_size * 0.60 or
                dist(thumb_tip, idx_pip) < palm_size * 0.55
            )
        )

        # ── GESTURE 0A: CLOSED FIST -> ARM SHOW DESKTOP (WIN+D) / HOLD TO DISABLE ──
        # Strict: ALL 4 fingers curled + no fingers extended + thumb strictly closed against knuckles/palm
        # Disabled whenever reaching to pinch with extended middle/ring.
        # Strict CLOSED_HAND / FIST: ALL 4 fingers (index #8, middle #12, ring #16, pinky #20)
        # must be curled into the palm (tips closer to wrist/palm than PIP joints).
        # Suppressed whenever pinching or near_pinch with >=2 relaxed/open fingers.
        all_four_curled_strict = (
            dist_px(wrist, idx_tip) < dist_px(wrist, idx_pip) * 1.05
            and dist_px(wrist, mid_tip) < dist_px(wrist, mid_pip) * 1.05
            and dist_px(wrist, rng_tip) < dist_px(wrist, rng_pip) * 1.05
            and dist_px(wrist, pnk_tip) < dist_px(wrist, pnk_pip) * 1.05
        )
        is_closed_fist = (
            (not self._is_pinching)
            and (not near_pinch)
            and (other_extended_count < 2)
            and all_four_curled_strict
            and no_fingers_ext
            and (curled_count == 4)
            and thumb_fist_closed
        )
        if near_pinch or self._is_pinching:
            self._fist_start_time = None
            self._fist_grace_frames = 0
            self._fist_seen_frames = 0
            self._fist_armed = False

        if is_closed_fist:
            self._live_hud_state = "FIST"
            self._detected_gesture_name = "CLOSED FIST"
            self._fist_grace_frames = 5  # Allow up to 5 frames (~160ms) of camera/landmark noise
            self._prev_scroll_y = None
            self._2f_grace_frames = 0
            self._3f_grace_frames = 0
            self._thumbs_start_time = None
            self._thumbs_grace_frames = 0
            self._tab_start_time = None
            self._pinky_hold_start = None
            self._pinky_grace_frames = 0
            self._open_palm_start_time = None
            self._last_3f_x = None
            self._last_3f_y = None
            self._last_shaka_y = None
            self._release_pinch()

            if self._fist_start_time is None:
                self._fist_start_time = now
            elapsed = now - self._fist_start_time

            self._fist_seen_frames = getattr(self, '_fist_seen_frames', 0) + 1
            if elapsed >= 0.25 and self._fist_seen_frames >= int(GESTURE_CONFIG["global_gesture_frames"]):  # 8 consecutive frames
                self._fist_armed = True
                self._fist_armed_t = now

            self._hold_progress = min(1.0, elapsed / self._fist_hold_duration)
            pct = int(self._hold_progress * 100)
            self._hold_label = "FIST ARMED: REOPEN FOR DESKTOP" if self._fist_armed else "HOLDING CLOSED FIST"

            if 0.08 <= elapsed < self._fist_hold_duration:
                if self._fist_armed:
                    self._trigger_feedback(f"◈ FIST ARMED — REOPEN FOR DESKTOP (HOLD TO DISABLE {pct}%) ✊")
                else:
                    self._trigger_feedback(f"◈ CLOSING FIST ({pct}%) ✊")
            elif elapsed >= self._fist_hold_duration:
                self._fist_start_time = None
                self._fist_grace_frames = 0
                self._fist_armed = False
                self._fist_seen_frames = 0
                self._trigger_feedback("◈ GESTURE: CLOSED FIST -> GESTURES OFF ✊")
                self._running = False
                if self.on_disable:
                    try:
                        self.on_disable()
                    except Exception:
                        pass
                return
            return
        else:
            # Strict Clean State Machine: Transition from CLOSED_FIST -> fully extended OPEN_HAND
            # Both all 4 fingers AND the thumb must be extended! If thumb is tucked or closed, REJECT.
            is_strict_open_hand = four_main_ext and thumb_ext

            if getattr(self, '_fist_armed', False):
                if is_strict_open_hand:
                    if (now - getattr(self, '_fist_armed_t', 0.0)) <= 1.20:
                        if (now - getattr(self, '_last_desktop_time', 0.0)) > getattr(self, '_desktop_cooldown', 1.20):
                            self._last_desktop_time = now
                            self._fist_armed = False
                            self._fist_seen_frames = 0
                            self._fist_start_time = None
                            self._fist_grace_frames = 0
                            self._open_palm_start_time = None
                            self._send_show_desktop()
                            update_gesture_state(
                                "GLOBAL_GESTURE",
                                hand_visible=True,
                                pinch_ratio=d48,
                                cursor_xy=[mid_mcp.x, mid_mcp.y],
                            )
                            self._trigger_feedback("◈ GESTURE: FIST -> OPEN -> SHOW DESKTOP (WIN+D) 🖥️")
                            self._detected_gesture_name = "SHOW DESKTOP (WIN+D) 🖥️"
                            return
                    self._fist_armed = False
                    self._fist_seen_frames = 0
                elif (now - getattr(self, '_fist_armed_t', 0.0)) > 1.20:
                    self._fist_armed = False
                    self._fist_seen_frames = 0

            # If not reopening, check grace frames before dropping the fist hold timer
            if getattr(self, '_fist_grace_frames', 0) > 0 and self._fist_start_time is not None:
                self._fist_grace_frames -= 1
                elapsed = now - self._fist_start_time
                self._hold_progress = min(1.0, elapsed / self._fist_hold_duration)
                pct = int(self._hold_progress * 100)
                self._hold_label = "FIST ARMED: REOPEN FOR DESKTOP" if getattr(self, '_fist_armed', False) else "HOLDING CLOSED FIST"
                self._detected_gesture_name = "CLOSED FIST"
                if elapsed >= self._fist_hold_duration:
                    self._fist_start_time = None
                    self._fist_grace_frames = 0
                    self._fist_armed = False
                    self._fist_seen_frames = 0
                    self._trigger_feedback("◈ GESTURE: CLOSED FIST -> GESTURES OFF ✊")
                    self._running = False
                    if self.on_disable:
                        try:
                            self.on_disable()
                        except Exception:
                            pass
                    return
                return
            else:
                self._fist_start_time = None
                self._fist_grace_frames = 0
                self._fist_seen_frames = 0

        # ── GESTURE 0B: THUMBS UP -> PAUSE / UNPAUSE MEDIA (ROBUST & ADAPTIVE) ──
        # Index, Middle, Ring, Pinky are curled/not extended into a fist,
        # Thumb is extended UP!
        four_fingers_fist = no_fingers_ext and (curled_count >= 3) and pnk_curled
        is_thumbs_up = (not near_pinch) and four_fingers_fist and thumb_is_up and not thumb_fist_closed

        if is_thumbs_up:
            self._live_hud_state = "THUMBS"
            self._thumbs_grace_frames = 4  # Allow 4 frames of tracking jitter
            self._2f_grace_frames = 0
            self._3f_grace_frames = 0
            self._tab_start_time = None
            self._pinky_hold_start = None
            self._pinky_grace_frames = 0
            self._open_palm_start_time = None
            self._prev_scroll_y = None
            self._last_3f_x = None
            self._last_3f_y = None
            self._last_shaka_y = None
            self._release_pinch()

            if self._thumbs_start_time is None:
                self._thumbs_start_time = now
            elapsed = now - self._thumbs_start_time
            self._hold_progress = min(1.0, elapsed / self._thumbs_hold_duration)
            self._hold_label = "HOLD THUMBS UP (PLAY/PAUSE)"
            self._detected_gesture_name = "HOLDING THUMBS UP"

            if 0.08 <= elapsed < self._thumbs_hold_duration:
                self._trigger_feedback("◈ HOLD THUMBS UP TO PLAY/PAUSE...")
            elif elapsed >= self._thumbs_hold_duration:
                if (now - self._last_thumbs_time) > self._thumbs_cooldown:
                    self._last_thumbs_time = now
                    self._send_play_pause()
                    self._trigger_feedback("◈ GESTURE: THUMBS UP -> PLAY / PAUSE ⏯")
                self._thumbs_start_time = None
                self._thumbs_grace_frames = 0
            return
        else:
            if getattr(self, "_thumbs_grace_frames", 0) > 0:
                self._thumbs_grace_frames -= 1
                if self._thumbs_start_time is not None:
                    elapsed = now - self._thumbs_start_time
                    self._hold_progress = min(1.0, elapsed / self._thumbs_hold_duration)
                    self._hold_label = "HOLD THUMBS UP (PLAY/PAUSE)"
                    self._detected_gesture_name = "HOLDING THUMBS UP"
                    return
            else:
                self._thumbs_start_time = None

        # Check if four main fingers (Index, Middle, Ring, Pinky) are all extended
        four_main_ext = idx_ext and mid_ext and rng_ext and pnk_ext

        # Distinct Thumb States for 4 Fingers vs 5 Fingers with strict deadband isolation:
        # A. Thumb Tucked (4 Fingers / Alt+Tab):
        # Tip is tucked inward against palm / base of knuckles, not spread out
        thumb_is_tucked = (
            (dist(thumb_tip, idx_mcp) < palm_size * 0.38 or dist(thumb_tip, mid_mcp) < palm_size * 0.48 or dist(thumb_tip, idx_pip) < palm_size * 0.45)
            and dist(thumb_tip, wrist) < palm_size * 1.05
            and dist(thumb_tip, mid_mcp) < palm_size * 0.55
        )

        # B. Thumb Spread (5 Fingers / Open Palm Click):
        # Tip is stretched far outward away from knuckles, palm center, and index finger
        thumb_is_spread = (
            dist(thumb_tip, mid_mcp) > palm_size * 0.70 and
            dist(thumb_tip, idx_mcp) > palm_size * 0.52 and
            dist(thumb_tip, wrist) > palm_size * 0.80
        )

        # Hard mutual exclusion: block CHANGE TAB / tab switching while pinching, thumb+index touching
        # (unless index+middle+ring are tightly curled into a genuine pinky-only pose),
        # OR during the 300ms post-pinch cooldown so natural finger un-curl never switches tabs.
        pinch_pose_guard = (d48 < self.PINCH_EXIT_THRESHOLD) and ((not idx_curled) or (other_extended_count >= 2))
        suppress_tab = (
            self._is_pinching
            or pinch_pose_guard
            or (now < getattr(self, "_pinch_tab_cooldown_until", 0.0))
        )

        # ── GESTURE 1A: 4 FINGERS EXTENDED (THUMB TUCKED) -> ALT+TAB SWITCH WINDOWS ─
        # All 4 fingers open EXCEPT thumb (Index, Middle, Ring, Pinky extended, Thumb curled against palm)
        is_4fingers_switch = (not suppress_tab) and four_main_ext and thumb_is_tucked and not thumb_is_spread
        if is_4fingers_switch:
            self._live_hud_state = "WIN"
            self._detected_gesture_name = "4 FINGERS (SWITCH WINDOWS) 🪟"
            self._prev_scroll_y = None
            self._2f_grace_frames = 0
            self._3f_grace_frames = 0
            self._pinky_hold_start = None
            self._pinky_grace_frames = 0
            self._last_3f_x = None
            self._last_3f_y = None
            self._last_shaka_y = None
            self._release_pinch()
            self._open_palm_start_time = None

            if self._tab_start_time is None:
                self._tab_start_time = now
            elapsed = now - self._tab_start_time
            self._hold_progress = min(1.0, elapsed / self._tab_hold_duration)
            self._hold_label = "HOLD 4 FINGERS (SWITCH WINDOWS)"

            if 0.10 <= elapsed < self._tab_hold_duration:
                self._trigger_feedback("◈ HOLD 4 FINGERS TO SWITCH WINDOWS...")
            elif elapsed >= self._tab_hold_duration:
                if (now - self._last_ctrl_tab_time) > self._ctrl_tab_cooldown:
                    self._last_ctrl_tab_time = now
                    self._send_alt_tab()
                    self._trigger_feedback("◈ GESTURE: 4 FINGERS -> SWITCH WINDOWS (Alt+Tab) 🪟")
                self._tab_start_time = None
            return
        else:
            self._tab_start_time = None

        # ── GESTURE 1B: PINKY ONLY -> CHANGE TAB (Ctrl+Tab) ─────────────────
        # Strictly requires pinky extended while index, middle, ring are ALL curled AND
        # thumb is NOT extended (hard-isolated from Shaka volume), AND hard-blocked while
        # pinching, near pinch-exit, or during post-pinch cooldown.
        thumb_not_extended_pinky = (not thumb_ext) and (dist(thumb_tip, mid_mcp) < palm_size * 0.58)
        is_pinky_only_raw = (
            (not suppress_tab)
            and pnk_ext
            and idx_curled
            and mid_curled
            and rng_curled
            and thumb_not_extended_pinky
        )
        if suppress_tab:
            self._pinky_grace_frames = 0
            self._pinky_hold_start = None
            is_pinky_only = False
        elif is_pinky_only_raw:
            self._pinky_grace_frames = 2
            is_pinky_only = True
        elif getattr(self, "_pinky_grace_frames", 0) > 0:
            self._pinky_grace_frames -= 1
            is_pinky_only = True
        else:
            is_pinky_only = False

        if is_pinky_only:
            self._live_hud_state = "TAB"
            self._detected_gesture_name = "PINKY (CHANGE TAB) 📑"
            self._prev_scroll_y = None
            self._2f_grace_frames = 0
            self._3f_grace_frames = 0
            self._last_3f_x = None
            self._last_3f_y = None
            self._last_shaka_y = None
            self._tab_start_time = None
            self._open_palm_start_time = None

            if self._pinky_hold_start is None:
                self._pinky_hold_start = now
            elapsed = now - self._pinky_hold_start
            self._hold_progress = min(1.0, elapsed / self._pinky_hold_duration)
            self._hold_label = "HOLD PINKY (CHANGE TAB)"

            if 0.08 <= elapsed < self._pinky_hold_duration:
                self._trigger_feedback("◈ HOLD PINKY TO CHANGE TAB...")
            elif elapsed >= self._pinky_hold_duration:
                if (now - self._last_ctrl_tab_time) > self._ctrl_tab_cooldown:
                    self._last_ctrl_tab_time = now
                    self._send_ctrl_tab()
                    self._trigger_feedback("◈ GESTURE: PINKY -> CHANGE TAB (Ctrl+Tab) 📑")
                self._pinky_hold_start = None
                self._pinky_grace_frames = 0
            return
        else:
            self._pinky_hold_start = None

        # ── GESTURE 1C: FULLY OPEN PALM (HELD 0.40s) -> CONTEXT-ADAPTIVE ────
        # All 5 fingers extended AND thumb clearly far from index tip.
        # Hard-blocked while pinching, near pinch (d48 < 0.62), or during post-pinch cooldown
        # so pinching or releasing a drag can NEVER falsely trigger Open Palm Click.
        suppress_open_palm = (
            self._is_pinching
            or near_pinch
            or (d48 < self.PINCH_FAST_EXIT_THRESHOLD)
            or (now < getattr(self, "_pinch_tab_cooldown_until", 0.0))
        )
        is_fully_open = (not suppress_open_palm) and four_main_ext and thumb_is_spread and not thumb_is_tucked
        if is_fully_open:
            self._live_hud_state = "OPEN"
            ctx = self._get_active_context()
            is_media_mode = ctx.get("is_media", False)
            act_label = "PLAY/PAUSE" if is_media_mode else "CLICK"
            self._detected_gesture_name = f"OPEN PALM ({act_label})"
            self._prev_scroll_y = None
            self._last_3f_x = None
            self._last_3f_y = None
            self._last_shaka_y = None
            self._release_pinch()
            self._tab_start_time = None

            if self._open_palm_start_time is None:
                self._open_palm_start_time = now
            elapsed = now - self._open_palm_start_time
            self._hold_progress = min(1.0, elapsed / self._open_palm_hold_duration)
            self._hold_label = f"HOLD OPEN PALM ({act_label})"

            if 0.10 <= elapsed < self._open_palm_hold_duration:
                self._trigger_feedback(f"◈ HOLD OPEN PALM TO {act_label}...")
            elif elapsed >= self._open_palm_hold_duration:
                if is_media_mode:
                    if (now - self._last_media_time) > self._media_cooldown:
                        self._last_media_time = now
                        self._send_play_pause()
                        self._trigger_feedback("◈ GESTURE [MEDIA]: OPEN PALM -> PLAY / PAUSE ⏯")
                else:
                    if (now - self._last_click_time) > self._click_cooldown:
                        self._last_click_time = now
                        self._send_left_click()
                        self._trigger_feedback("◈ GESTURE: OPEN PALM CLICK 🖐")
                self._open_palm_start_time = None
            return
        else:
            self._open_palm_start_time = None

        # Deadband buffer: Four fingers extended but thumb in transition (neither clearly tucked nor spread)
        if four_main_ext:
            self._detected_gesture_name = "HAND TRANSITION (4/5 FINGERS)"
            self._prev_scroll_y = None
            self._last_3f_x = None
            self._last_3f_y = None
            self._last_shaka_y = None
            self._release_pinch()
            self._tab_start_time = None
            self._open_palm_start_time = None
            return

        # ── GESTURE 2: TWO-FINGER GESTURE (VERTICAL MOUSE SCROLL) ───────────────
        if near_pinch or _winner != "SCROLL":
            self._2f_grace_frames = 0
            self._prev_scroll_y = None
            is_2fingers = False
        else:
            self._2f_grace_frames = 3
            is_2fingers = True

        if is_2fingers:
            self._live_hud_state = "SCROLL"
            self._detected_gesture_name = "TWO FINGERS (SCROLL)"
            self._3f_grace_frames = 0
            self._last_3f_x = None
            self._last_3f_y = None
            self._last_shaka_y = None
            self._release_pinch()

            prof = GESTURE_PROFILES.get(getattr(self, "_current_profile", "balanced"), GESTURE_PROFILES["balanced"])
            scroll_thresh = prof.get("scroll_threshold", 0.012)
            scroll_cool = prof.get("scroll_cooldown", 0.04)

            curr_y = (idx_tip.y + mid_tip.y) / 2.0

            # Vertical Motion Detection (Up / Down -> MOUSE SCROLL)
            # MediaPipe Y increases downward: dy > +thresh => fingers moved DOWN => scroll(-1).
            if self._prev_scroll_y is not None:
                dy = curr_y - self._prev_scroll_y
                if dy < -scroll_thresh:
                    if now - self._last_scroll_time > scroll_cool:
                        _GESTURE_LOG.debug(
                            "Scroll eval: state=%s dy=%.4f thresh=%.4f emit=UP(+1)",
                            self._live_hud_state, dy, scroll_thresh,
                        )
                        self._send_scroll(1)
                        self._last_scroll_time = now
                        self._trigger_feedback("◈ GESTURE: SCROLL UP ▲")
                    self._prev_scroll_y = curr_y
                elif dy > scroll_thresh:
                    if now - self._last_scroll_time > scroll_cool:
                        _GESTURE_LOG.debug(
                            "Scroll eval: state=%s dy=%.4f thresh=%.4f emit=DOWN(-1)",
                            self._live_hud_state, dy, scroll_thresh,
                        )
                        self._send_scroll(-1)
                        self._last_scroll_time = now
                        self._trigger_feedback("◈ GESTURE: SCROLL DOWN ▼")
                    self._prev_scroll_y = curr_y
                else:
                    self._prev_scroll_y = self._prev_scroll_y * 0.85 + curr_y * 0.15
            else:
                self._prev_scroll_y = curr_y
            return
        else:
            self._2f_grace_frames = 0
            self._prev_scroll_y = None

        # ── GESTURE 3: POINTER MODE (RELATIVE MOUSE MOVEMENT) ───────────────
        # Index finger extended, Middle + Ring + Pinky curled
        is_pointing = (not near_pinch) and idx_ext and mid_curled and rng_curled and pnk_curled
        if is_pointing:
            self._live_hud_state = "POINTER"
            self._release_pinch()
            self._pointer_lost_frames = 0
            self._prev_scroll_y = None
            self._last_3f_x = None
            self._last_3f_y = None
            self._last_shaka_y = None

            self._detected_gesture_name = "TRACKING"

            # Stable palm anchor (landmark 9 / middle MCP) prevents cursor dip when reaching to pinch
            self._update_relative_cursor(now, mid_mcp.x, mid_mcp.y)

            if self.on_finger_pointer:
                try:
                    self.on_finger_pointer(mid_mcp.x, mid_mcp.y, "move")
                except Exception:
                    pass
            return
        else:
            # Grace persistence buffer: keep filter alive across transient frame losses
            self._pointer_lost_frames += 1
            if self._pointer_lost_frames >= 8:
                self._filter_x = None
                self._filter_y = None
                self._prev_filt_x = None
                self._prev_filt_y = None
                self._sub_px_x = 0.0
                self._sub_px_y = 0.0
                self._smooth_dx = 0.0
                self._smooth_dy = 0.0

        # ── GESTURE 4: 3 FINGERS + HORIZONTAL SWIPE (CONTEXT-ADAPTIVE) ───────
        # Index + Middle + Ring extended, Pinky CURLED, Thumb NOT extended
        is_3fingers_raw = (
            idx_ext and mid_ext and rng_ext and
            not pnk_ext and (pnk_curled or dist(pnk_tip, pnk_mcp) < palm_size * 0.85) and
            not thumb_ext
        )
        if is_3fingers_raw:
            self._3f_grace_frames = 4
        elif getattr(self, "_3f_grace_frames", 0) > 0:
            self._3f_grace_frames -= 1

        is_3fingers = is_3fingers_raw or (getattr(self, "_3f_grace_frames", 0) > 0 and self._last_3f_x is not None)

        if is_3fingers:
            self._live_hud_state = "3F SWIPE"
            ctx = self._get_active_context()
            tag = ctx.get("tag", "WIN")
            self._detected_gesture_name = f"3 FINGERS [{tag}] (SWIPE)"
            self._release_pinch()
            curr_x = mid_mcp.x
            curr_y = mid_mcp.y
            if self._last_3f_x is not None and (now - self._last_3f_time < 0.50):
                dx = curr_x - self._last_3f_x
                dy = curr_y - (self._last_3f_y if self._last_3f_y is not None else curr_y)
                dt = max(0.01, now - self._last_3f_time)
                vel_x = dx / dt

                prof = GESTURE_PROFILES.get(getattr(self, "_current_profile", "balanced"), GESTURE_PROFILES["balanced"])
                flick_thresh = prof.get("flick_threshold", 0.08)

                if (now - self._last_track_time) > self._track_cooldown:
                    # Require lateral displacement >= flick_thresh and horizontal dominance (|dx| > |dy| * 1.2)
                    if abs(dx) > flick_thresh and abs(dx) > abs(dy) * 1.2:
                        if dx > flick_thresh or vel_x > 0.60:
                            self._last_track_time = now
                            if tag == "MEDIA" or ctx.get("is_media"):
                                self._send_next_video()
                                self._trigger_feedback("◈ GESTURE [MEDIA]: NEXT TRACK ⏭")
                            elif tag == "TAB" or ctx.get("is_browser"):
                                self._send_ctrl_tab()
                                self._trigger_feedback("◈ GESTURE [TAB]: NEXT TAB (Ctrl+Tab) 📑")
                            else:
                                self._send_alt_tab()
                                self._trigger_feedback("◈ GESTURE [WIN]: SWITCH WINDOW (Alt+Tab) 🪟")
                            if self.on_swipe:
                                try:
                                    self.on_swipe("right")
                                except Exception:
                                    pass
                            self._last_3f_x = None
                            self._last_3f_y = None
                            self._3f_grace_frames = 0
                            return
                        elif dx < -flick_thresh or vel_x < -0.60:
                            self._last_track_time = now
                            if tag == "MEDIA" or ctx.get("is_media"):
                                self._send_prev_video()
                                self._trigger_feedback("◈ GESTURE [MEDIA]: PREV TRACK ⏮")
                            elif tag == "TAB" or ctx.get("is_browser"):
                                self._send_ctrl_shift_tab()
                                self._trigger_feedback("◈ GESTURE [TAB]: PREV TAB (Ctrl+Shift+Tab) 📑")
                            else:
                                self._send_alt_shift_tab()
                                self._trigger_feedback("◈ GESTURE [WIN]: PREV WINDOW (Alt+Shift+Tab) 🪟")
                            if self.on_swipe:
                                try:
                                    self.on_swipe("left")
                                except Exception:
                                    pass
                            self._last_3f_x = None
                            self._last_3f_y = None
                            self._3f_grace_frames = 0
                            return

            self._last_3f_x = curr_x
            self._last_3f_y = curr_y
            self._last_3f_time = now
            return
        else:
            self._last_3f_x = None
            self._last_3f_y = None

        # ── GESTURE 5: SHAKA / HANG LOOSE (PIPEWIRE VOLUME UP / DOWN) ────────
        # Thumb + Pinky extended, Index + Middle + Ring curled
        is_shaka = (not near_pinch) and thumb_ext and pnk_ext and idx_curled and mid_curled and rng_curled
        if is_shaka:
            self._live_hud_state = "SHAKA"
            self._detected_gesture_name = "SHAKA (VOLUME)"
            self._release_pinch()
            curr_y = mid_mcp.y
            if self._last_shaka_y is not None:
                dy = curr_y - self._last_shaka_y
                if (now - self._last_vol_time) > self._vol_cooldown:
                    # Upward motion (dy < 0) -> Volume UP
                    if dy < -0.018:
                        self._last_vol_time = now
                        if sys.platform == "win32":
                            if _HAVE_PYAUTOGUI:
                                try:
                                    pyautogui.press("volumeup", _pause=False)
                                except Exception:
                                    pass
                        else:
                            try:
                                subprocess.run(
                                    ["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", "5%+"],
                                    check=False
                                )
                            except Exception:
                                pass
                        self._trigger_feedback("◈ GESTURE: VOLUME 5%+ 🔊")
                        self._last_shaka_y = curr_y
                    # Downward motion (dy > 0) -> Volume DOWN
                    elif dy > 0.018:
                        self._last_vol_time = now
                        if sys.platform == "win32":
                            if _HAVE_PYAUTOGUI:
                                try:
                                    pyautogui.press("volumedown", _pause=False)
                                except Exception:
                                    pass
                        else:
                            try:
                                subprocess.run(
                                    ["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", "5%-"],
                                    check=False
                                )
                            except Exception:
                                pass
                        self._trigger_feedback("◈ GESTURE: VOLUME 5%- 🔉")
                        self._last_shaka_y = curr_y
            else:
                self._last_shaka_y = curr_y
            return
        else:
            self._last_shaka_y = None

        self._live_hud_state = "IDLE"
        self._detected_gesture_name = "HAND DETECTED"
