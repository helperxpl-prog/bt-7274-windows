"""
core/vision/point_to_ask.py — Spatial "Point-to-Ask" State Machine & Exact Coordinate Math.

Key guarantees:
  - Explicit activation only (`ARMED` via HUD toggle, hotkey/`--point-to-ask`, or mouse overlay);
    normal pinch-to-drag mouse control is NEVER hijacked while `IDLE`.
  - Zero extra `cv2.VideoCapture` handles — consumes normalized hand coords pushed from the
    existing gesture feed or mouse fallback events.
  - Pure, unit-testable math for mirror (`flip_x`), active-region margin, multi-monitor offsets,
    HiDPI scaling (`devicePixelRatio`), EMA smoothing, micro-move deadzone, and clamping.
  - Bulletproof Wayland fallback (`mss` -> blank check -> `spectacle -b -n -f -o <tmp>` + crop
    with immediate temp-file cleanup -> metadata fallback).
"""
from __future__ import annotations

import base64
import io
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Optional

from core.platform_adapter import (
    ScreenContext,
    WindowRect,
    get_active_window_title,
    is_wayland,
    is_windows,
    read_clipboard_text,
    set_window_exclude_from_capture,
)
from core.vision.screen_capture import compress_pil_image, is_blank_frame

log = logging.getLogger("bt7274.vision.point_to_ask")

MIN_BOX_SIZE_PX = 24
MICRO_MOVE_DEADZONE_PX = 3.0
DEFAULT_MARGIN = 0.08
DEFAULT_ARMED_TIMEOUT_S = 8.0
DEFAULT_HAND_LOST_GRACE_S = 0.40
DEFAULT_COOLDOWN_S = 1.50
DEFAULT_MAX_CROP_DIM = 1280
DEFAULT_JPEG_QUALITY = 82

# ── 3-Finger Point-to-Ask Pinch Tuning Constants (tune here in 5 seconds) ───
PINCH3_MIN_PALM: float = 0.03
PINCH3_ENTER_TI: float = 0.55
PINCH3_ENTER_TM: float = 0.58
PINCH3_ENTER_IM: float = 0.52
PINCH3_RELEASE_TI: float = 0.72   # ~1.30x enter
PINCH3_RELEASE_TM: float = 0.75   # ~1.30x enter
PINCH3_RELEASE_IM: float = 0.68   # ~1.30x enter
CURL_ENTER_RATIO: float = 1.25
CURL_ENTER_RING_MCP: float = 1.05
CURL_ENTER_PINKY_MCP: float = 1.00
CURL_HOLD_RATIO: float = 1.35
CURL_HOLD_RING_MCP: float = 1.15
CURL_HOLD_PINKY_MCP: float = 1.10
FIST_MIN_EXT: float = 0.85
ENTER_DEBOUNCE_FRAMES: int = 3
RELEASE_DEBOUNCE_FRAMES: int = 4
EXIT_COOLDOWN_MS: int = 400
HAND_LOST_GRACE_MS: int = 400


@dataclass(frozen=True)
class Pinch3Config:
    min_palm: float = PINCH3_MIN_PALM
    enter_ti: float = PINCH3_ENTER_TI
    enter_tm: float = PINCH3_ENTER_TM
    enter_im: float = PINCH3_ENTER_IM
    release_ti: float = PINCH3_RELEASE_TI
    release_tm: float = PINCH3_RELEASE_TM
    release_im: float = PINCH3_RELEASE_IM
    curl_enter_ratio: float = CURL_ENTER_RATIO
    curl_enter_ring_mcp: float = CURL_ENTER_RING_MCP
    curl_enter_pinky_mcp: float = CURL_ENTER_PINKY_MCP
    curl_hold_ratio: float = CURL_HOLD_RATIO
    curl_hold_ring_mcp: float = CURL_HOLD_RING_MCP
    curl_hold_pinky_mcp: float = CURL_HOLD_PINKY_MCP
    fist_min_ext: float = FIST_MIN_EXT
    enter_debounce_frames: int = ENTER_DEBOUNCE_FRAMES
    release_debounce_frames: int = RELEASE_DEBOUNCE_FRAMES
    exit_cooldown_ms: int = EXIT_COOLDOWN_MS
    hand_lost_grace_ms: int = HAND_LOST_GRACE_MS


DEFAULT_PINCH3_CONFIG = Pinch3Config()


@dataclass(frozen=True)
class ThreeFingerPinchResult:
    matched: bool
    valid: bool
    palm: float
    d_ti: float
    d_tm: float
    d_im: float
    ring_closed: bool
    pinky_closed: bool
    fist_guard_ok: bool
    centroid: Optional[tuple[float, float]]


@dataclass(frozen=True)
class ArbiterDecision:
    consumed: bool
    preempt_active: bool
    suppress_normal: bool
    state: "PointToAskState"
    rect: Optional["CropRect"] = None
    handedness: Optional[str] = None
    debug_metrics: dict[str, Any] = field(default_factory=dict)


def _lm_xy(lm: Any) -> tuple[float, float]:
    """Read `(x, y)` from a MediaPipe NormalizedLandmark object, dict, or tuple."""
    if isinstance(lm, (tuple, list)):
        return float(lm[0]), float(lm[1])
    if isinstance(lm, dict):
        return float(lm["x"]), float(lm["y"])
    return float(lm.x), float(lm.y)


def to_px(lm: Any, frame_w: int = 1, frame_h: int = 1) -> tuple[float, float]:
    """Convert a MediaPipe landmark to aspect-corrected true pixel coordinates."""
    x, y = _lm_xy(lm)
    return (x * float(max(frame_w, 1)), y * float(max(frame_h, 1)))


def _dist2d(a: tuple[float, float], b: tuple[float, float]) -> float:
    return ((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2) ** 0.5


@dataclass(frozen=True)
class HandFeatures:
    """Single canonical aspect-corrected pixel-space feature vector per hand frame."""
    valid: bool
    frame_w: int
    frame_h: int
    palm_px: float
    palm_norm: float
    d_ti: float
    d_tm: float
    d_im: float
    index_ext: float
    middle_ext: float
    ring_closed: bool
    pinky_closed: bool
    ring_closed_hold: bool
    pinky_closed_hold: bool
    centroid: Optional[tuple[float, float]] = None


def compute_hand_features(
    landmarks: Any,
    frame_w: int = 640,
    frame_h: int = 480,
    *,
    config: Pinch3Config = DEFAULT_PINCH3_CONFIG,
) -> HandFeatures:
    """Compute aspect-corrected pixel-space distances so 16:9 webcams never distort X vs Y."""
    fw = int(max(frame_w, 1))
    fh = int(max(frame_h, 1))
    if landmarks is None or len(landmarks) < 21:
        return HandFeatures(False, fw, fh, 0.0, 0.0, 99.0, 99.0, 99.0, 0.0, 0.0, False, False, False, False, None)

    p0 = to_px(landmarks[0], fw, fh)    # wrist
    p4 = to_px(landmarks[4], fw, fh)    # thumb tip
    p8 = to_px(landmarks[8], fw, fh)    # index tip
    p9 = to_px(landmarks[9], fw, fh)    # middle MCP
    p12 = to_px(landmarks[12], fw, fh)  # middle tip
    p13 = to_px(landmarks[13], fw, fh)  # ring MCP
    p14 = to_px(landmarks[14], fw, fh)  # ring PIP
    p16 = to_px(landmarks[16], fw, fh)  # ring tip
    p17 = to_px(landmarks[17], fw, fh)  # pinky MCP
    p18 = to_px(landmarks[18], fw, fh)  # pinky PIP
    p20 = to_px(landmarks[20], fw, fh)  # pinky tip

    # Normalized palm check guards against degenerate / ultra-distant hands regardless of resolution
    n0 = _lm_xy(landmarks[0])
    n9 = _lm_xy(landmarks[9])
    palm_norm = _dist2d(n0, n9)
    palm_px = _dist2d(p0, p9)

    # When frame_w == frame_h == 1 (unitless legacy tests), rely on palm_norm only
    too_small = (palm_norm < config.min_palm) or (fw > 1 and fh > 1 and palm_px < 12.0)
    if too_small or palm_px <= 1e-6:
        return HandFeatures(False, fw, fh, palm_px, palm_norm, 99.0, 99.0, 99.0, 0.0, 0.0, False, False, False, False, None)

    d_ti = _dist2d(p4, p8) / palm_px
    d_tm = _dist2d(p4, p12) / palm_px
    d_im = _dist2d(p8, p12) / palm_px
    index_ext = _dist2d(p8, p0) / palm_px
    middle_ext = _dist2d(p12, p0) / palm_px

    # Dual curl test (wrist ratio OR MCP-to-tip ratio) so hand tilt never flips closed false
    ring_closed = (_dist2d(p16, p0) < _dist2d(p14, p0) * config.curl_enter_ratio) or (
        (_dist2d(p16, p13) / palm_px) < config.curl_enter_ring_mcp
    )
    pinky_closed = (_dist2d(p20, p0) < _dist2d(p18, p0) * config.curl_enter_ratio) or (
        (_dist2d(p20, p17) / palm_px) < config.curl_enter_pinky_mcp
    )
    ring_closed_hold = (_dist2d(p16, p0) < _dist2d(p14, p0) * config.curl_hold_ratio) or (
        (_dist2d(p16, p13) / palm_px) < config.curl_hold_ring_mcp
    )
    pinky_closed_hold = (_dist2d(p20, p0) < _dist2d(p18, p0) * config.curl_hold_ratio) or (
        (_dist2d(p20, p17) / palm_px) < config.curl_hold_pinky_mcp
    )

    # Return centroid in normalized [0..1] space for monitor mapping
    n4 = _lm_xy(landmarks[4])
    n8 = _lm_xy(landmarks[8])
    n12 = _lm_xy(landmarks[12])
    centroid = ((n4[0] + n8[0] + n12[0]) / 3.0, (n4[1] + n8[1] + n12[1]) / 3.0)

    return HandFeatures(
        valid=True,
        frame_w=fw,
        frame_h=fh,
        palm_px=palm_px,
        palm_norm=palm_norm,
        d_ti=d_ti,
        d_tm=d_tm,
        d_im=d_im,
        index_ext=index_ext,
        middle_ext=middle_ext,
        ring_closed=bool(ring_closed),
        pinky_closed=bool(pinky_closed),
        ring_closed_hold=bool(ring_closed_hold),
        pinky_closed_hold=bool(pinky_closed_hold),
        centroid=centroid,
    )


def is_three_finger_pinch(
    landmarks: Any,
    *,
    holding: bool = False,
    frame_w: int = 1,
    frame_h: int = 1,
    config: Pinch3Config = DEFAULT_PINCH3_CONFIG,
) -> ThreeFingerPinchResult:
    """Scale-, tilt-, and aspect-ratio-invariant 3-finger pinch classifier.

    Pass real `(frame_w, frame_h)` (e.g. `1280, 720`) so 16:9 webcams never distort X vs Y.
    """
    feats = compute_hand_features(landmarks, frame_w=frame_w, frame_h=frame_h, config=config)
    if not feats.valid:
        return ThreeFingerPinchResult(False, False, feats.palm_norm, 99.0, 99.0, 99.0, False, False, False, None)

    if holding:
        pinch_ok = (feats.d_ti < config.release_ti) and (feats.d_tm < config.release_tm) and (feats.d_im < config.release_im)
        ring_ok = feats.ring_closed_hold
        pinky_ok = feats.pinky_closed_hold
    else:
        pinch_ok = (feats.d_ti < config.enter_ti) and (feats.d_tm < config.enter_tm) and (feats.d_im < config.enter_im)
        ring_ok = feats.ring_closed
        pinky_ok = feats.pinky_closed

    fist_guard_ok = (feats.index_ext >= config.fist_min_ext) and (feats.middle_ext >= config.fist_min_ext)
    matched = bool(pinch_ok and ring_ok and pinky_ok and fist_guard_ok)
    return ThreeFingerPinchResult(
        matched=matched,
        valid=True,
        palm=feats.palm_norm,
        d_ti=feats.d_ti,
        d_tm=feats.d_tm,
        d_im=feats.d_im,
        ring_closed=ring_ok,
        pinky_closed=pinky_ok,
        fist_guard_ok=fist_guard_ok,
        centroid=feats.centroid,
    )


class PointToAskState(str, Enum):
    IDLE = "IDLE"
    ARMED = "ARMED"
    ANCHORED = "ANCHORED"
    RESIZING = "RESIZING"
    CAPTURING = "CAPTURING"
    DISPATCHING = "DISPATCHING"
    COOLDOWN = "COOLDOWN"


@dataclass(frozen=True)
class MonitorBounds:
    left: int
    top: int
    width: int
    height: int


@dataclass(frozen=True)
class CropRect:
    x: int
    y: int
    width: int
    height: int

    def as_mss_region(self) -> dict[str, int]:
        return {"left": self.x, "top": self.y, "width": self.width, "height": self.height}

    def as_pil_box(self, origin_x: int = 0, origin_y: int = 0) -> tuple[int, int, int, int]:
        return (
            self.x - origin_x,
            self.y - origin_y,
            self.x - origin_x + self.width,
            self.y - origin_y + self.height,
        )


@dataclass
class PointToAskResult:
    ok: bool
    rect: Optional[CropRect]
    context: ScreenContext
    response: str = ""
    latency_ms: float = 0.0
    debug_info: dict[str, Any] = field(default_factory=dict)


# ── Pure Coordinate, Mirror, Margin, DPI & Clamp Math ────────────────────────

def apply_mirror_and_margin(
    nx: float,
    ny: float,
    *,
    flip_x: bool = True,
    margin: float = DEFAULT_MARGIN,
) -> tuple[float, float]:
    """Apply optional horizontal camera mirror flip and active-region margin, clamped to [0, 1]."""
    x = (1.0 - float(nx)) if flip_x else float(nx)
    y = float(ny)
    m = max(0.0, min(0.45, float(margin)))
    span = 1.0 - 2.0 * m
    if span > 0.0:
        x = (x - m) / span
        y = (y - m) / span
    return (max(0.0, min(1.0, x)), max(0.0, min(1.0, y)))


def map_normalized_to_physical(
    nx: float,
    ny: float,
    monitor: MonitorBounds,
    *,
    dpr: float = 1.0,
    flip_x: bool = False,
    margin: float = 0.0,
) -> tuple[int, int]:
    """Map normalized [0..1] coords onto physical pixels inside `monitor` (multi-monitor + DPI safe)."""
    cx, cy = apply_mirror_and_margin(nx, ny, flip_x=flip_x, margin=margin)
    scale = max(0.5, float(dpr))
    px = int(round(monitor.left + cx * (monitor.width * scale)))
    py = int(round(monitor.top + cy * (monitor.height * scale)))
    return px, py


def logical_to_physical_rect(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    *,
    dpr: float = 1.0,
    monitor_left: int = 0,
    monitor_top: int = 0,
) -> tuple[int, int, int, int]:
    """Convert overlay logical coordinates to exact physical capture pixels."""
    scale = max(0.5, float(dpr))
    px1 = int(round(monitor_left + (x1 - monitor_left) * scale))
    py1 = int(round(monitor_top + (y1 - monitor_top) * scale))
    px2 = int(round(monitor_left + (x2 - monitor_left) * scale))
    py2 = int(round(monitor_top + (y2 - monitor_top) * scale))
    return px1, py1, px2, py2


def normalize_and_clamp_rect(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    bounds: MonitorBounds,
    *,
    min_size: int = MIN_BOX_SIZE_PX,
) -> Optional[CropRect]:
    """Normalize any drag direction, clamp to monitor bounds, and reject degenerate boxes."""
    lx = min(float(x1), float(x2))
    rx = max(float(x1), float(x2))
    ty = min(float(y1), float(y2))
    by = max(float(y1), float(y2))

    min_x = float(bounds.left)
    min_y = float(bounds.top)
    max_x = float(bounds.left + bounds.width)
    max_y = float(bounds.top + bounds.height)

    lx = max(min_x, min(max_x, lx))
    rx = max(min_x, min(max_x, rx))
    ty = max(min_y, min(max_y, ty))
    by = max(min_y, min(max_y, by))

    w = int(round(rx - lx))
    h = int(round(by - ty))
    if w < int(min_size) or h < int(min_size):
        return None
    return CropRect(int(round(lx)), int(round(ty)), w, h)


class EMASmoother:
    """Exponential moving average smoother with micro-movement deadzone."""

    def __init__(self, alpha: float = 0.35, deadzone_px: float = MICRO_MOVE_DEADZONE_PX) -> None:
        self.alpha = max(0.05, min(1.0, float(alpha)))
        self.deadzone = max(0.0, float(deadzone_px))
        self._x: Optional[float] = None
        self._y: Optional[float] = None

    def reset(self) -> None:
        self._x = None
        self._y = None

    def update(self, x: float, y: float) -> tuple[float, float]:
        if self._x is None or self._y is None:
            self._x, self._y = float(x), float(y)
            return self._x, self._y
        dx = float(x) - self._x
        dy = float(y) - self._y
        if (dx * dx + dy * dy) < (self.deadzone * self.deadzone):
            return self._x, self._y
        self._x = self._x + self.alpha * dx
        self._y = self._y + self.alpha * dy
        return self._x, self._y


def _compress_crop_no_upscale(img: Any, max_dim: int = DEFAULT_MAX_CROP_DIM, quality: int = DEFAULT_JPEG_QUALITY) -> tuple[str, str, int, int]:
    """Encode cropped image to JPEG in memory; downscale > max_dim without upscaling tiny crops."""
    from PIL import Image

    rgb = img.convert("RGB")
    w, h = rgb.size
    if max(w, h) > max_dim:
        rgb.thumbnail((max_dim, max_dim), Image.Resampling.BILINEAR)
        w, h = rgb.size
    buf = io.BytesIO()
    rgb.save(buf, format="JPEG", quality=max(50, min(95, int(quality))), optimize=True)
    return base64.b64encode(buf.getvalue()).decode("ascii"), "image/jpeg", int(w), int(h)


def _grab_region_mss(rect: CropRect) -> Any:
    import mss
    from PIL import Image

    with mss.mss() as sct:
        shot = sct.grab(rect.as_mss_region())
        return Image.frombytes("RGB", shot.size, shot.rgb)


def _grab_fullscreen_spectacle_and_crop(rect: CropRect, monitor: MonitorBounds) -> Optional[Any]:
    """Wayland KDE Plasma fallback: capture fullscreen with spectacle, crop in memory, delete tmp immediately."""
    spectacle = shutil.which("spectacle")
    if not spectacle:
        return None
    from PIL import Image

    tmp_path = ""
    try:
        fd, tmp_path = tempfile.mkstemp(prefix="bt7274_p2a_", suffix=".png")
        os.close(fd)
        proc = subprocess.run(
            [spectacle, "-b", "-n", "-f", "-o", tmp_path],
            shell=False,
            capture_output=True,
            text=True,
            timeout=4.0,
            check=False,
        )
        if proc.returncode != 0 or not os.path.exists(tmp_path) or os.path.getsize(tmp_path) < 100:
            return None
        full = Image.open(io.BytesIO(open(tmp_path, "rb").read())).convert("RGB")
        left, top, right, bottom = rect.as_pil_box(monitor.left, monitor.top)
        left = max(0, min(full.width - 1, left))
        top = max(0, min(full.height - 1, top))
        right = max(left + 1, min(full.width, right))
        bottom = max(top + 1, min(full.height, bottom))
        return full.crop((left, top, right, bottom))
    except Exception as exc:
        log.debug("spectacle region crop fallback failed softly: %s", exc)
        return None
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


# ── Point-to-Ask State Machine ───────────────────────────────────────────────

class PointToAskController:
    """Thread-safe FSM orchestrating Spatial Point-to-Ask with zero pinch-drag conflict."""

    def __init__(
        self,
        *,
        monitor: Optional[MonitorBounds] = None,
        dpr: float = 1.0,
        flip_x: bool = True,
        margin: float = DEFAULT_MARGIN,
        armed_timeout_s: float = DEFAULT_ARMED_TIMEOUT_S,
        hand_lost_grace_s: float = DEFAULT_HAND_LOST_GRACE_S,
        cooldown_s: float = DEFAULT_COOLDOWN_S,
        pinch3_config: Pinch3Config = DEFAULT_PINCH3_CONFIG,
        debug: bool = False,
        clock_fn: Callable[[], float] = time.monotonic,
        mss_grab_fn: Optional[Callable[[CropRect], Any]] = None,
        spectacle_grab_fn: Optional[Callable[[CropRect, MonitorBounds], Optional[Any]]] = None,
        overlay_hide_fn: Optional[Callable[[], None]] = None,
        overlay_restore_fn: Optional[Callable[[], None]] = None,
        exclude_fn: Optional[Callable[[int, bool], bool]] = None,
        self_hwnd: Optional[int] = None,
        vision_dispatch_fn: Optional[Callable[[ScreenContext, CropRect], str]] = None,
        wayland_override: Optional[bool] = None,
        on_state_change: Optional[Callable[[PointToAskState, Optional[CropRect]], None]] = None,
    ) -> None:
        self.monitor = monitor or MonitorBounds(0, 0, 1920, 1080)
        self.dpr = max(0.5, float(dpr))
        self.flip_x = bool(flip_x)
        self.margin = float(margin)
        self.armed_timeout_s = float(armed_timeout_s)
        self.hand_lost_grace_s = float(hand_lost_grace_s)
        self.cooldown_s = float(cooldown_s)
        self.pinch3_config = pinch3_config
        self.debug = bool(debug)
        self._clock = clock_fn
        self._mss_grab = mss_grab_fn or _grab_region_mss
        self._spec_grab = spectacle_grab_fn or _grab_fullscreen_spectacle_and_crop
        self._hide_fn = overlay_hide_fn
        self._restore_fn = overlay_restore_fn
        self._exclude_fn = exclude_fn or set_window_exclude_from_capture
        self._self_hwnd = self_hwnd
        self._vision_fn = vision_dispatch_fn
        self._wayland_override = wayland_override
        self._on_state_change = on_state_change

        self._lock = threading.Lock()
        self._state = PointToAskState.IDLE
        self._armed_at = 0.0
        self._cooldown_until = 0.0
        self._hand_lost_at: Optional[float] = None
        self._anchor: Optional[tuple[float, float]] = None
        self._current_rect: Optional[CropRect] = None
        self._smoother = EMASmoother()
        # 3-finger pinch arbiter state
        self._enter_streak: int = 0
        self._release_streak: int = 0
        self._active_handedness: Optional[str] = None
        self._exit_cooldown_until: float = 0.0
        self._need_clean_frame: bool = False

    @property
    def state(self) -> PointToAskState:
        with self._lock:
            if self._state == PointToAskState.COOLDOWN and self._clock() >= self._cooldown_until:
                self._state = PointToAskState.IDLE
            return self._state

    @property
    def current_rect(self) -> Optional[CropRect]:
        with self._lock:
            return self._current_rect

    @property
    def is_idle(self) -> bool:
        return self.state == PointToAskState.IDLE

    def _set_state(self, new_state: PointToAskState, rect: Optional[CropRect] = None) -> None:
        self._state = new_state
        self._current_rect = rect
        if self._on_state_change is not None:
            try:
                self._on_state_change(new_state, rect)
            except Exception:
                pass

    def arm(self) -> bool:
        """Explicitly enter `ARMED` mode (ignored if already active or in cooldown)."""
        with self._lock:
            now = self._clock()
            if self._state == PointToAskState.COOLDOWN and now >= self._cooldown_until:
                self._state = PointToAskState.IDLE
            if self._state != PointToAskState.IDLE:
                return False
            self._armed_at = now
            self._anchor = None
            self._hand_lost_at = None
            self._smoother.reset()
            self._set_state(PointToAskState.ARMED, None)
            return True

    def _enter_exit_cooldown_locked(self, now: float) -> None:
        self._exit_cooldown_until = now + (float(self.pinch3_config.exit_cooldown_ms) / 1000.0)
        self._need_clean_frame = True
        self._enter_streak = 0
        self._release_streak = 0
        self._active_handedness = None

    def is_exit_cooldown_active(self) -> bool:
        with self._lock:
            return self._clock() < self._exit_cooldown_until

    def cancel(self, reason: str = "cancelled") -> bool:
        """Cancel cleanly from any pre-capture state, return to `IDLE`, and enter exit cooldown."""
        with self._lock:
            if self._state in (PointToAskState.IDLE, PointToAskState.CAPTURING, PointToAskState.DISPATCHING):
                return False
            if self.debug:
                log.info("PointToAsk cancelled (%s) from %s", reason, self._state.value)
            self._anchor = None
            self._hand_lost_at = None
            self._smoother.reset()
            self._enter_exit_cooldown_locked(self._clock())
            self._set_state(PointToAskState.IDLE, None)
            if self._hide_fn:
                try:
                    self._hide_fn()
                except Exception:
                    pass
            return True

    def on_three_finger_frame(
        self,
        landmarks: Any,
        *,
        handedness: Optional[str] = None,
        frame_w: int = 1,
        frame_h: int = 1,
    ) -> ArbiterDecision:
        """Central per-frame arbiter for 3-finger Point-to-Ask pinch.

        Enforces:
          - Asymmetric debounce (`enter_debounce_frames=4`, `release_debounce_frames=4`)
          - Multi-hand ID continuity (`_active_handedness` locked once `ANCHORED`)
          - Clean pre-emption flag (`preempt_active=True` on transition into `ANCHORED`)
          - Post-release/cancel exit refractory cooldown (`400 ms`) + 1 clean frame before
            normal 1-finger click/drag/scroll gestures resume.
        """
        cfg = self.pinch3_config
        target_rect: Optional[CropRect] = None
        decision: Optional[ArbiterDecision] = None

        with self._lock:
            now = self._clock()
            if self._state == PointToAskState.COOLDOWN and now >= self._cooldown_until:
                self._set_state(PointToAskState.IDLE, None)

            is_holding = self._state in (PointToAskState.ANCHORED, PointToAskState.RESIZING)
            pose = is_three_finger_pinch(
                landmarks,
                holding=is_holding,
                frame_w=frame_w,
                frame_h=frame_h,
                config=cfg,
            )

            # While holding a crop box, lock strictly to the initiating hand (multi-hand safe).
            if is_holding and self._active_handedness and handedness and handedness != self._active_handedness:
                dbg = self._build_arbiter_debug(pose, True, True)
                return ArbiterDecision(
                    consumed=True,
                    preempt_active=False,
                    suppress_normal=True,
                    state=self._state,
                    rect=self._current_rect,
                    handedness=self._active_handedness,
                    debug_metrics=dbg,
                )

            # Post-release exit refractory cooldown: suppress normal 1-finger clicks so
            # momentary thumb+index proximity on release never causes a phantom click.
            if self._state in (PointToAskState.IDLE, PointToAskState.COOLDOWN):
                cd_active = now < self._exit_cooldown_until
                if not pose.matched:
                    self._enter_streak = 0
                    if self._need_clean_frame and pose.valid:
                        # Clear once thumb-index separates OR once exit cooldown has safely elapsed
                        p4 = _lm_xy(landmarks[4])
                        p8 = _lm_xy(landmarks[8])
                        if (_dist2d(p4, p8) / max(pose.palm, 1e-6)) > (cfg.release_ti * 0.85) or not cd_active:
                            self._need_clean_frame = False
                elif not cd_active:
                    # User deliberately re-formed a 3-finger pinch after cooldown elapsed
                    self._need_clean_frame = False
                if cd_active or self._need_clean_frame:
                    dbg = self._build_arbiter_debug(pose, cd_active, True)
                    return ArbiterDecision(
                        consumed=False,
                        preempt_active=False,
                        suppress_normal=True,
                        state=self._state,
                        rect=None,
                        handedness=handedness,
                        debug_metrics=dbg,
                    )

                if self._state == PointToAskState.COOLDOWN:
                    dbg = self._build_arbiter_debug(pose, True, False)
                    return ArbiterDecision(
                        consumed=False,
                        preempt_active=False,
                        suppress_normal=False,
                        state=self._state,
                        debug_metrics=dbg,
                    )

                # IDLE: require `enter_debounce_frames` consecutive matching frames
                if pose.matched and pose.centroid is not None:
                    self._enter_streak += 1
                    if self._enter_streak >= cfg.enter_debounce_frames:
                        self._enter_streak = 0
                        self._release_streak = 0
                        self._hand_lost_at = None
                        self._active_handedness = handedness
                        px, py = map_normalized_to_physical(
                            pose.centroid[0],
                            pose.centroid[1],
                            self.monitor,
                            dpr=self.dpr,
                            flip_x=self.flip_x,
                            margin=self.margin,
                        )
                        self._smoother.reset()
                        sx, sy = self._smoother.update(px, py)
                        self._anchor = (sx, sy)
                        self._set_state(PointToAskState.ANCHORED, None)
                        dbg = self._build_arbiter_debug(pose, False, True)
                        return ArbiterDecision(
                            consumed=True,
                            preempt_active=True,
                            suppress_normal=True,
                            state=PointToAskState.ANCHORED,
                            rect=None,
                            handedness=self._active_handedness,
                            debug_metrics=dbg,
                        )
                    # Detecting (frames 1..N-1): suppress normal click/drag during ramp-up
                    dbg = self._build_arbiter_debug(pose, False, True)
                    return ArbiterDecision(
                        consumed=False,
                        preempt_active=False,
                        suppress_normal=True,
                        state=self._state,
                        handedness=handedness,
                        debug_metrics=dbg,
                    )
                else:
                    self._enter_streak = 0
                    dbg = self._build_arbiter_debug(pose, False, False)
                    return ArbiterDecision(
                        consumed=False,
                        preempt_active=False,
                        suppress_normal=False,
                        state=self._state,
                        handedness=handedness,
                        debug_metrics=dbg,
                    )

            # ARMED (via HUD toggle / hotkey): allow immediate 3-finger pinch anchor
            if self._state == PointToAskState.ARMED:
                if (now - self._armed_at) > self.armed_timeout_s:
                    self._enter_exit_cooldown_locked(now)
                    self._set_state(PointToAskState.IDLE, None)
                    return ArbiterDecision(False, False, True, PointToAskState.IDLE)
                if pose.matched and pose.centroid is not None:
                    self._enter_streak += 1
                    if self._enter_streak >= cfg.enter_debounce_frames:
                        self._enter_streak = 0
                        self._release_streak = 0
                        self._active_handedness = handedness
                        px, py = map_normalized_to_physical(
                            pose.centroid[0],
                            pose.centroid[1],
                            self.monitor,
                            dpr=self.dpr,
                            flip_x=self.flip_x,
                            margin=self.margin,
                        )
                        self._smoother.reset()
                        sx, sy = self._smoother.update(px, py)
                        self._anchor = (sx, sy)
                        self._set_state(PointToAskState.ANCHORED, None)
                        return ArbiterDecision(
                            True, True, True, PointToAskState.ANCHORED, None, self._active_handedness,
                            self._build_arbiter_debug(pose, False, True),
                        )
                else:
                    self._enter_streak = 0
                return ArbiterDecision(
                    False, False, True, PointToAskState.ARMED, None, handedness,
                    self._build_arbiter_debug(pose, False, True),
                )

            # ANCHORED / RESIZING: track centroid with release debounce
            if is_holding:
                self._hand_lost_at = None
                if pose.matched and pose.centroid is not None:
                    self._release_streak = 0
                    px, py = map_normalized_to_physical(
                        pose.centroid[0],
                        pose.centroid[1],
                        self.monitor,
                        dpr=self.dpr,
                        flip_x=self.flip_x,
                        margin=self.margin,
                    )
                    sx, sy = self._smoother.update(px, py)
                    assert self._anchor is not None
                    rect = normalize_and_clamp_rect(
                        self._anchor[0], self._anchor[1], sx, sy, self.monitor, min_size=MIN_BOX_SIZE_PX
                    )
                    self._set_state(PointToAskState.RESIZING, rect)
                    return ArbiterDecision(
                        True, False, True, PointToAskState.RESIZING, rect, self._active_handedness,
                        self._build_arbiter_debug(pose, False, True),
                    )
                else:
                    self._release_streak += 1
                    if self._release_streak < cfg.release_debounce_frames:
                        # Flicker protection: freeze box across 1..N-1 bad frames
                        return ArbiterDecision(
                            True, False, True, self._state, self._current_rect, self._active_handedness,
                            self._build_arbiter_debug(pose, False, True),
                        )
                    # Confirmed release
                    final_rect = self._current_rect
                    self._anchor = None
                    if final_rect is None:
                        self._enter_exit_cooldown_locked(now)
                        self._set_state(PointToAskState.IDLE, None)
                        return ArbiterDecision(
                            True, False, True, PointToAskState.IDLE, None, None,
                            self._build_arbiter_debug(pose, True, True),
                        )
                    self._enter_exit_cooldown_locked(now)
                    self._set_state(PointToAskState.CAPTURING, final_rect)
                    target_rect = final_rect
                    decision = ArbiterDecision(
                        True, False, True, PointToAskState.CAPTURING, final_rect, None,
                        self._build_arbiter_debug(pose, True, True),
                    )
            else:
                return ArbiterDecision(
                    True, False, True, self._state, self._current_rect, self._active_handedness,
                    self._build_arbiter_debug(pose, False, True),
                )

        if target_rect is not None:
            self.capture_and_dispatch(target_rect)
        assert decision is not None
        return decision

    def _build_arbiter_debug(
        self, pose: ThreeFingerPinchResult, cooldown_active: bool, suppressed: bool
    ) -> dict[str, Any]:
        info = {
            "palm": round(pose.palm, 4),
            "d_ti": round(pose.d_ti, 3),
            "d_tm": round(pose.d_tm, 3),
            "d_im": round(pose.d_im, 3),
            "ring_closed": pose.ring_closed,
            "pinky_closed": pose.pinky_closed,
            "fist_guard_ok": pose.fist_guard_ok,
            "fsm_state": self._state.value,
            "cooldown_active": cooldown_active,
            "suppressed_gestures": suppressed,
        }
        if self.debug:
            log.info("PointToAsk arbiter: %s", info)
        return info

    def on_pinch_event(self, nx: float, ny: float, *, is_pinching: bool) -> bool:
        """Process a hand-tracking point when Point-to-Ask is explicitly active.

        Returns `True` if Point-to-Ask consumed the event; returns `False` when `IDLE`
        so normal pinch-to-drag mouse control stays 100% untouched.
        """
        with self._lock:
            now = self._clock()
            if self._state == PointToAskState.COOLDOWN:
                if now >= self._cooldown_until:
                    self._state = PointToAskState.IDLE
                return False
            if self._state == PointToAskState.IDLE:
                return False
            if self._state == PointToAskState.ARMED and (now - self._armed_at) > self.armed_timeout_s:
                self._set_state(PointToAskState.IDLE, None)
                return False

            px, py = map_normalized_to_physical(
                nx,
                ny,
                self.monitor,
                dpr=self.dpr,
                flip_x=self.flip_x,
                margin=self.margin,
            )
            sx, sy = self._smoother.update(px, py)
            self._hand_lost_at = None

            if self._state == PointToAskState.ARMED and is_pinching:
                self._anchor = (sx, sy)
                self._set_state(PointToAskState.ANCHORED, None)
                return True

            if self._state in (PointToAskState.ANCHORED, PointToAskState.RESIZING):
                assert self._anchor is not None
                rect = normalize_and_clamp_rect(
                    self._anchor[0], self._anchor[1], sx, sy, self.monitor, min_size=MIN_BOX_SIZE_PX
                )
                if is_pinching:
                    self._set_state(PointToAskState.RESIZING, rect)
                    return True
                # Pinch released -> capture once if valid, else cancel cleanly
                if rect is None:
                    self._anchor = None
                    self._set_state(PointToAskState.IDLE, None)
                    return True
                self._set_state(PointToAskState.CAPTURING, rect)
                target_rect = rect
            else:
                return False

        # Outside lock: execute capture + dispatch
        self.capture_and_dispatch(target_rect)
        return True

    def on_mouse_drag(self, x1: float, y1: float, x2: float, y2: float) -> Optional[PointToAskResult]:
        """Fallback mouse selection using logical overlay coordinates (scaled by DPR)."""
        px1, py1, px2, py2 = logical_to_physical_rect(
            x1, y1, x2, y2,
            dpr=self.dpr,
            monitor_left=self.monitor.left,
            monitor_top=self.monitor.top,
        )
        rect = normalize_and_clamp_rect(px1, py1, px2, py2, self.monitor, min_size=MIN_BOX_SIZE_PX)
        if rect is None:
            self.cancel("box_too_small")
            return None
        with self._lock:
            now = self._clock()
            if self._state == PointToAskState.COOLDOWN and now < self._cooldown_until:
                return None
            self._set_state(PointToAskState.CAPTURING, rect)
        return self.capture_and_dispatch(rect)

    def on_hand_lost(self) -> bool:
        """Hold last valid box for `hand_lost_grace_s` (400ms); cancel cleanly afterwards."""
        with self._lock:
            if self._state not in (PointToAskState.ANCHORED, PointToAskState.RESIZING):
                return False
            now = self._clock()
            if self._hand_lost_at is None:
                self._hand_lost_at = now
                return False
            if (now - self._hand_lost_at) >= (float(self.pinch3_config.hand_lost_grace_ms) / 1000.0):
                self._anchor = None
                self._hand_lost_at = None
                self._enter_exit_cooldown_locked(now)
                self._set_state(PointToAskState.IDLE, None)
                return True
            return False

    def tick_timeout(self) -> bool:
        """Check armed inactivity timeout (8s) and cooldown expiry."""
        with self._lock:
            now = self._clock()
            if self._state == PointToAskState.COOLDOWN and now >= self._cooldown_until:
                self._set_state(PointToAskState.IDLE, None)
                return True
            if self._state == PointToAskState.ARMED and (now - self._armed_at) >= self.armed_timeout_s:
                self._anchor = None
                self._set_state(PointToAskState.IDLE, None)
                return True
            return False

    def capture_and_dispatch(self, rect: CropRect) -> PointToAskResult:
        """Hide/exclude overlay, capture exact crop in memory, encode JPEG, and dispatch."""
        t0 = self._clock()
        warnings: list[str] = []
        wayland = is_wayland() if self._wayland_override is None else bool(self._wayland_override)
        used_wda = False
        did_hide = False
        img = None
        source_mode = "metadata_fallback"

        try:
            if self._self_hwnd and (is_windows() or self._exclude_fn is not None):
                try:
                    used_wda = bool(self._exclude_fn(int(self._self_hwnd), True))
                except Exception as exc:
                    warnings.append(f"exclude_fn error: {exc}")

            if self._hide_fn is not None:
                try:
                    self._hide_fn()
                    did_hide = True
                    time.sleep(0.04)
                except Exception as exc:
                    warnings.append(f"overlay hide error: {exc}")

            try:
                cand = self._mss_grab(rect)
                if cand is not None and not is_blank_frame(cand):
                    img = cand
                    source_mode = "mss"
                elif cand is not None:
                    warnings.append("mss returned a blank/black frame.")
            except Exception as exc:
                warnings.append(f"mss region grab failed: {exc}")

            if img is None and wayland:
                try:
                    spec_img = self._spec_grab(rect, self.monitor)
                    if spec_img is not None and not is_blank_frame(spec_img):
                        img = spec_img
                        source_mode = "spectacle"
                    else:
                        warnings.append("spectacle fallback unavailable or blank.")
                except Exception as exc:
                    warnings.append(f"spectacle fallback failed: {exc}")
        finally:
            if did_hide and self._restore_fn is not None:
                try:
                    self._restore_fn()
                except Exception as exc:
                    warnings.append(f"overlay restore error: {exc}")
            if used_wda and self._self_hwnd:
                try:
                    self._exclude_fn(int(self._self_hwnd), False)
                except Exception as exc:
                    warnings.append(f"exclude restore error: {exc}")

        if img is not None:
            b64, mime, w, h = _compress_crop_no_upscale(img)
            raw_bytes_len = len(base64.b64decode(b64))
            if self.debug:
                print(
                    f"[P2A_CAPTURE] source={source_mode} bbox=({rect.x},{rect.y},{rect.width},{rect.height}) "
                    f"out_px=({w},{h}) bytes={raw_bytes_len}",
                    flush=True,
                )
                try:
                    Path("/tmp/p2a_last_crop.jpg").write_bytes(base64.b64decode(b64))
                except Exception:
                    pass
            ctx = ScreenContext(
                window_title=get_active_window_title(),
                image_b64=b64,
                image_mime=mime,
                clipboard_text=read_clipboard_text(),
                source_mode=source_mode,
                width=w,
                height=h,
                warnings=warnings,
            )
        else:
            if self.debug:
                print(
                    f"[P2A_CAPTURE] source=metadata_fallback bbox=({rect.x},{rect.y},{rect.width},{rect.height}) "
                    f"out_px=(0,0) bytes=0 warnings={warnings}",
                    flush=True,
                )
            ctx = ScreenContext(
                window_title=get_active_window_title(),
                image_b64=None,
                image_mime=None,
                clipboard_text=read_clipboard_text(),
                source_mode="metadata_fallback",
                width=0,
                height=0,
                warnings=warnings,
            )

        with self._lock:
            self._set_state(PointToAskState.DISPATCHING, rect)

        reply = ""
        if self._vision_fn is not None:
            try:
                reply = str(self._vision_fn(ctx, rect) or "")
            except Exception as exc:
                ctx.warnings.append(f"vision dispatch failed: {exc}")

        latency_ms = round((self._clock() - t0) * 1000.0, 2)
        dbg = {
            "rect": {"x": rect.x, "y": rect.y, "w": rect.width, "h": rect.height},
            "dpr": self.dpr,
            "flip_x": self.flip_x,
            "backend": source_mode,
            "latency_ms": latency_ms,
        }
        if self.debug:
            log.info("PointToAsk debug: %s", dbg)

        with self._lock:
            self._anchor = None
            self._cooldown_until = self._clock() + self.cooldown_s
            self._set_state(PointToAskState.COOLDOWN, None)

        return PointToAskResult(
            ok=True,
            rect=rect,
            context=ctx,
            response=reply,
            latency_ms=latency_ms,
            debug_info=dbg,
        )


__all__ = [
    "CURL_ENTER_PINKY_MCP",
    "CURL_ENTER_RATIO",
    "CURL_ENTER_RING_MCP",
    "CURL_HOLD_PINKY_MCP",
    "CURL_HOLD_RATIO",
    "CURL_HOLD_RING_MCP",
    "DEFAULT_ARMED_TIMEOUT_S",
    "DEFAULT_COOLDOWN_S",
    "DEFAULT_HAND_LOST_GRACE_S",
    "DEFAULT_JPEG_QUALITY",
    "DEFAULT_MARGIN",
    "DEFAULT_MAX_CROP_DIM",
    "DEFAULT_PINCH3_CONFIG",
    "ENTER_DEBOUNCE_FRAMES",
    "EXIT_COOLDOWN_MS",
    "FIST_MIN_EXT",
    "HAND_LOST_GRACE_MS",
    "MICRO_MOVE_DEADZONE_PX",
    "MIN_BOX_SIZE_PX",
    "PINCH3_ENTER_IM",
    "PINCH3_ENTER_TI",
    "PINCH3_ENTER_TM",
    "PINCH3_MIN_PALM",
    "PINCH3_RELEASE_IM",
    "PINCH3_RELEASE_TI",
    "PINCH3_RELEASE_TM",
    "RELEASE_DEBOUNCE_FRAMES",
    "ArbiterDecision",
    "CropRect",
    "EMASmoother",
    "HandFeatures",
    "MonitorBounds",
    "Pinch3Config",
    "PointToAskController",
    "PointToAskResult",
    "PointToAskState",
    "ThreeFingerPinchResult",
    "apply_mirror_and_margin",
    "compute_hand_features",
    "is_three_finger_pinch",
    "logical_to_physical_rect",
    "map_normalized_to_physical",
    "normalize_and_clamp_rect",
    "to_px",
]
