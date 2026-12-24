from __future__ import annotations

import json
import math
import os
import platform
import random
import re
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path

import psutil

if platform.system() == "Windows":
    _WIN_HIDE: dict = {"creationflags": subprocess.CREATE_NO_WINDOW}
else:
    _WIN_HIDE: dict = {}

from PyQt6.QtCore import (
    QEasingCurve, QLineF, QMimeData, QObject, QParallelAnimationGroup, QPointF,
    QPropertyAnimation, QRect, QRectF, QSize, Qt, QTimer, QUrl, pyqtSignal,
)
from PyQt6.QtGui import (
    QAction, QBrush, QColor, QConicalGradient, QCursor, QDragEnterEvent, QDropEvent, QFont,
    QFontDatabase, QGuiApplication, QIcon, QImage, QKeySequence, QLinearGradient, QPainter, QPainterPath,
    QPen, QPixmap, QRadialGradient, QShortcut,
)
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QFileDialog, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QMainWindow, QMenu, QMessageBox, QPushButton, QScrollArea,
    QSizePolicy, QSpinBox, QSplitter, QStackedWidget, QSystemTrayIcon, QTextEdit, QVBoxLayout,
    QWidget, QProgressBar,
)

try:
    from core.avatar import HoloAvatar
except Exception:      # pragma: no cover — HUD must never die over cosmetics
    HoloAvatar = None

try:
    from core.gesture_tracker import GestureTracker
except Exception:
    GestureTracker = None


from core.paths import (
    ensure_user_config_initialized,
    get_api_keys_path,
    get_project_root,
    get_user_config_dir,
    resource_path,
)

ensure_user_config_initialized()

BASE_DIR   = get_project_root()
CONFIG_DIR = get_user_config_dir()
API_FILE   = get_api_keys_path()


def _read_full_config() -> dict:
    """Read api_keys.json config dict. Returns {} on any error."""
    try:
        return json.loads(API_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


# Single source of truth for the release name — the window title, the header
# badge and the readme must never disagree again.
APP_VERSION  = "SRS // BT-7274 — MARK LV"
APP_PROTOCOL = "ONLINE"

_DEFAULT_W, _DEFAULT_H = 1024, 762
_MIN_W,     _MIN_H     = 880,  640
_LEFT_W  = 180
_RIGHT_W = 308

_OS = platform.system()  # "Windows" | "Darwin" | "Linux"


class C:
    BG        = "#010810"
    PANEL     = "#020d18"
    PANEL2    = "#031220"
    BORDER    = "#10344c"
    BORDER_B  = "#144460"
    BORDER_A  = "#00e5ff"
    PRI       = "#00e5ff"
    PRI_DIM   = "#009bb3"
    PRI_GHO   = "#001a24"
    ACC       = "#ff9900"
    ACC2      = "#ffaa00"
    PURPLE    = "#a855f7"
    GREEN     = "#00ff88"
    GREEN_D   = "#00bb55"
    RED       = "#ff1744"
    MUTED_C   = "#ff7b00"
    TEXT      = "#e0f7fc"
    TEXT_DIM  = "#4a788c"
    TEXT_MED  = "#6ba3b8"
    WHITE     = "#ffffff"
    DARK      = "#01070e"
    BAR_BG    = "#041522"


# Keys tied to the accent colour — status colours (ACC, GREEN, RED…) stay fixed
_HUE_LINKED = (
    "BG", "PANEL", "PANEL2", "BORDER", "BORDER_B", "BORDER_A",
    "PRI", "PRI_DIM", "PRI_GHO", "TEXT", "TEXT_DIM", "TEXT_MED",
    "WHITE", "DARK", "BAR_BG",
)
_PALETTE_DEFAULTS: dict[str, str] = {k: getattr(C, k) for k in _HUE_LINKED}

DEFAULT_UI_COLOR = _PALETTE_DEFAULTS["PRI"]


def apply_ui_accent(accent_hex: str) -> bool:
    """
    Re-derives the whole teal-family palette from the chosen accent colour
    (hue shift — brightness/saturation ratios are preserved, design stays intact).
    Painted elements (HUD, waveform, metrics) pick up the new colour on the next
    frame; stylesheet-based panels pick it up when they are rebuilt.
    """
    import colorsys

    accent_hex = (accent_hex or "").strip().lower()
    if not (accent_hex.startswith("#") and len(accent_hex) == 7):
        return False
    try:
        int(accent_hex[1:], 16)
    except ValueError:
        return False

    def _hsv(h: str) -> tuple[float, float, float]:
        r = int(h[1:3], 16) / 255
        g = int(h[3:5], 16) / 255
        b = int(h[5:7], 16) / 255
        return colorsys.rgb_to_hsv(r, g, b)

    base_h            = _hsv(_PALETTE_DEFAULTS["PRI"])[0]
    acc_h, acc_s, _av = _hsv(accent_hex)
    dh   = acc_h - base_h
    grey = acc_s < 0.08   # near-grey accent → the whole theme is desaturated

    for key, hex0 in _PALETTE_DEFAULTS.items():
        h, s, v = _hsv(hex0)
        if grey:
            s *= 0.15
        r, g, b = colorsys.hsv_to_rgb((h + dh) % 1.0, s, v)
        setattr(C, key, "#{:02x}{:02x}{:02x}".format(
            int(r * 255 + 0.5), int(g * 255 + 0.5), int(b * 255 + 0.5)))
    return True


def current_palette() -> dict[str, str]:
    """A snapshot of the accent-linked colours currently on class C."""
    return {k: getattr(C, k) for k in _HUE_LINKED}


def retheme_all_widgets(old: dict[str, str], new: dict[str, str]) -> None:
    """
    LIVE full theme change. Replaces the old palette colours with the new ones
    in EVERY widget's stylesheet across the app and repaints them. This way the
    colour change applies INSTANTLY across the whole interface — panels, buttons,
    borders included — not just the painted elements. No restart needed.
    """
    mapping = {old[k].lower(): new[k].lower()
               for k in old if old[k].lower() != new.get(k, old[k]).lower()}
    if not mapping:
        return
    app = QApplication.instance()
    if app is None:
        return
    for w in app.allWidgets():
        try:
            ss = w.styleSheet()
            if ss:
                s2 = ss
                for o, n in mapping.items():
                    if o in s2:
                        s2 = s2.replace(o, n)
                if s2 != ss:
                    w.setStyleSheet(s2)
            w.update()
        except Exception:
            pass


def qcol(h: str, a: int = 255) -> QColor:
    c = QColor(h); c.setAlpha(a); return c


def _play_bt_hologram_sound():
    """Play tactile BT HUD open sound cue cross-platform (no-op if disabled)."""
    try:
        from core.sound_cues import play_cue
        play_cue("hud_open")
    except Exception:
        pass


def _play_bt_transition_sound():
    """Play tactile BT protocol / transition sound cue cross-platform."""
    try:
        from core.sound_cues import play_cue
        play_cue("protocol_switch")
    except Exception:
        pass



# ── Windows GPU via NVML DLL (no subprocess, no console window) ──────────────
_nvml_lib: object = None   # cached ctypes DLL
_nvml_ok:  object = None   # None=untested, True=works, False=unavailable


def _nvml_gpu_windows() -> float:
    """Return NVIDIA GPU utilisation % using nvml.dll directly — zero subprocess."""
    global _nvml_lib, _nvml_ok
    if _nvml_ok is False:
        return -1.0
    try:
        import ctypes

        class _Util(ctypes.Structure):
            _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]

        if _nvml_lib is None:
            for dll_name in ("nvml", r"C:\Windows\System32\nvml.dll"):
                try:
                    lib = ctypes.WinDLL(dll_name)
                    lib.nvmlInit_v2()
                    _nvml_lib = lib
                    break
                except Exception:
                    continue

        if _nvml_lib is None:
            import pynvml  # type: ignore
            pynvml.nvmlInit()
            h = pynvml.nvmlDeviceGetHandleByIndex(0)
            _nvml_ok = True
            return float(pynvml.nvmlDeviceGetUtilizationRates(h).gpu)

        dev = ctypes.c_void_p()
        _nvml_lib.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(dev))
        util = _Util()
        _nvml_lib.nvmlDeviceGetUtilizationRates(dev, ctypes.byref(util))
        _nvml_ok = True
        return float(util.gpu)
    except Exception:
        _nvml_ok = False
        return -1.0


class _SysMetrics:
    def __init__(self):
        self.cpu  = 0.0
        self.mem  = 0.0
        self.net  = 0.0   
        self.gpu  = -1.0  
        self.tmp  = -1.0  
        self._lock = threading.Lock()
        self._last_net = psutil.net_io_counters()
        self._last_net_t = time.time()
        self._running = True
        self._thread: threading.Thread | None = None
        # Probe caches — GPU (NVML) and temperature (WMI) are the expensive
        # queries; initialise their handles once and reuse them instead of
        # rebuilding a connection on every poll.
        self._slow_tick = 0            # gpu/temp refreshed every 3rd cycle
        self._pynvml    = None         # cached pynvml module + device handle
        self._pynvml_h  = None
        self._pynvml_ok = None         # None=untested, False=unavailable here
        self._nv_unix   = None         # cached (lib, dev) for Linux/macOS NVML
        self._wmi_conn  = None         # cached WMI connection (creating one is slow)
        self._wmi_ok    = None         # None=untested, False=unavailable here
        if os.environ.get("BT_DISABLE_BG_METRICS") != "1" and os.environ.get("QT_QPA_PLATFORM", "").lower() != "offscreen":
            self.ensure_started()

    def ensure_started(self) -> None:
        if os.environ.get("BT_DISABLE_BG_METRICS") == "1":
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True, name="bt-sysmetrics")
        self._thread.start()

    def stop(self) -> None:
        self._running = False

    def _loop(self):
        while self._running:
            try:
                self._update()
            except Exception:
                pass
            time.sleep(2.0)

    def _update(self):
        cpu = psutil.cpu_percent(interval=None)
        mem = psutil.virtual_memory().percent

        nc  = psutil.net_io_counters()
        now = time.time()
        dt  = now - self._last_net_t
        if dt > 0:
            sent = (nc.bytes_sent - self._last_net.bytes_sent) / dt
            recv = (nc.bytes_recv - self._last_net.bytes_recv) / dt
            net  = (sent + recv) / (1024 * 1024)
        else:
            net = 0.0
        self._last_net   = nc
        self._last_net_t = now

        self._slow_tick = (self._slow_tick + 1) % 3
        if self._slow_tick == 1:
            try:
                from core.platform import get_platform_adapter
                stats = get_platform_adapter().get_system_stats()
                gpu = float(stats.gpu_percent) if stats.gpu_percent is not None else -1.0
                tmp = float(stats.cpu_temp_c) if stats.cpu_temp_c is not None else -1.0
            except Exception:
                gpu = -1.0
                tmp = -1.0
        else:
            gpu = self.gpu
            tmp = self.tmp

        with self._lock:
            self.cpu = cpu
            self.mem = mem
            self.net = net
            self.gpu = gpu
            self.tmp = tmp

    def _get_gpu(self) -> float:
        try:
            from core.platform import get_platform_adapter
            val = get_platform_adapter().get_system_stats().gpu_percent
            return float(val) if val is not None else -1.0
        except Exception:
            return -1.0

    def _get_temp(self) -> float:
        try:
            from core.platform import get_platform_adapter
            val = get_platform_adapter().get_system_stats().cpu_temp_c
            return float(val) if val is not None else -1.0
        except Exception:
            return -1.0

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "cpu": self.cpu,
                "mem": self.mem,
                "net": self.net,
                "gpu": self.gpu,
                "tmp": self.tmp,
            }


_metrics = _SysMetrics()

class HudCanvas(QWidget):
    def __init__(self, face_path: str, assistant_name: str = "J.A.R.V.I.S", parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self.setMinimumSize(300, 300)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        self.muted    = False
        self.speaking = False
        self.state    = "INITIALISING"
        self._assistant_name = assistant_name

        # The holographic head that fills the HUD. If it could not be imported
        # we fall back to the old glowing core so the panel is never empty.
        # Permanent BT-7274 Titan Optical Eye (animated human face completely removed)
        self._avatar = None
        self.hud_style = "core"
        self._core_phase = 0.0
        self._eye_rot = 0.0
        self._eye_rot_vel = 0.0

        # Vanguard Titan Optic Autofocus & Collimator Servo Dynamics
        self._servo_angle: float = 0.0
        self._target_servo_angle: float = 0.0
        self._servo_vel: float = 0.0
        self._next_autofocus_t: float = 0.0

        self._tick       = 0
        self._scale      = 1.0
        self._tgt_scale  = 1.0
        self._halo       = 55.0
        self._tgt_halo   = 55.0
        self._last_t     = time.time()
        self._step_t     = time.time()
        self._blink      = True
        self._blink_tick = 0

        # Rescaled-face cache: the smooth rescale is expensive, so we keep the
        # last result and only rebuild it when the (quantised) size changes.

        # Static grid-dot layer, pre-rendered once per size/theme into a pixmap
        # so paintEvent blits it in one call instead of thousands of drawPoint()s.
        self._grid_cache: QPixmap | None = None
        self._grid_key = None
        # Repaint throttle counter (idle frames drop to ~20 Hz — see _step()).
        self._paint_tick = 0

        # Live audio reactivity: _live_amp is written from the audio threads
        # (0.0–1.0), _amp_disp is the smoothed value the paint code reads.
        self._live_amp  = 0.0
        self._amp_disp  = 0.0
        # (frames, start_time, hop) posted by the playback thread — see
        # push_visemes(). None means "no schedule; use the plain level".
        self._visemes = None
        self._vis_i = None        # first schedule frame not yet handed to the mouth
        self._base_scale = 1.0    # slow "breathing" target; amp is added per-frame
        self._base_halo  = 55.0

        # Hand Gesture Tracking State
        self.gesture_scale = 1.0
        self.gesture_banner_text = ""
        self.gesture_banner_alpha = 0.0

        # Finger Pointer Tracking State
        self._finger_pos: tuple[float, float] | None = None
        self._finger_action: str | None = None

        # Floating Holographic News & Intel Cards
        self.floating_news: list[dict] = []
        self._drag_card: dict | None = None
        self._drag_offset: tuple[float, float] = (0.0, 0.0)
        self._drag_start_pos: tuple[float, float] | None = None
        self._target_drag_x: float = 0.0
        self._target_drag_y: float = 0.0
        self._over_open: bool = False
        self._over_trash: bool = False
        self.on_card_click = None
        self.on_card_open_fullscreen = None

        self._bg_pix = None
        bg_path = resource_path("config/chassis_backdrop.png")
        if bg_path.exists():
            self._bg_pix = QPixmap(str(bg_path))
        self._logo_pix = None  # Rendered sharply as transparent vector SRS emblem in paintEvent

        # Low-Power Standby / Sleep Mode & Eye Dynamics
        self.sleeping: bool = False
        self._eye_openness: float = 1.0
        self._eye_target: float = 1.0
        self._eye_blink: float = 1.0
        self._eye_gaze_x: float = 0.0
        self._eye_gaze_y: float = 0.0
        self._target_gaze_x: float = 0.0
        self._target_gaze_y: float = 0.0
        self._next_saccade_t: float = 0.0
        self._blink_start_t: float = 0.0
        self._next_blink_t: float = 0.0
        self._close_start_t: float | None = None
        self._wake_start_t: float | None = None
        self._close_duration: float = 0.28
        self._wake_duration: float = 0.25
        self.on_wake_clicked = None

        self.setMouseTracking(True)
        self._mouse_pos: tuple[float, float] | None = None

        self._tmr = QTimer(self)
        self._tmr.timeout.connect(self._step)
        self._tmr.start(16)

    def resizeEvent(self, event):
        super().resizeEvent(event)

    def set_floating_news(self, items: list[dict]) -> None:
        """Position holographic floating news boxes on left and right of HUD."""
        self.floating_news = []
        W, H = max(400, self.width()), max(300, self.height())
        card_w, card_h = 165.0, 72.0
        for i, it in enumerate(items[:6]):
            side = "left" if i % 2 == 0 else "right"
            row = i // 2
            if side == "left":
                x = 16.0
                y = 55.0 + row * 82.0
            else:
                x = max(16.0, float(W - card_w - 16.0))
                y = 55.0 + row * 82.0
            title = it.get("title", f"News #{i+1}")
            body = it.get("body", "")
            self.floating_news.append({
                "id": i,
                "title": title,
                "body": body,
                "x": x,
                "y": y,
                "w": card_w,
                "h": card_h,
                "side": side,
            })
        _play_bt_hologram_sound()
        self.show_gesture_feedback(f"◈ {len(self.floating_news)} NEWS WIDGETS SPAWNED")
        self.update()

    def mousePressEvent(self, event):
        if self.sleeping:
            if callable(self.on_wake_clicked):
                self.on_wake_clicked()
            return
        pos = event.position() if hasattr(event, 'position') else event.pos()
        px, py = pos.x(), pos.y()
        W, H = self.width(), self.height()

        # Trash Can Zone Click (Bottom-Right) - Click to clear all floating intel cards
        if self.floating_news and px >= W - 148 and H - 110 <= py <= H - 60:
            self.floating_news.clear()
            self._over_trash = False
            self._drag_card = None
            _play_bt_hologram_sound()
            self.show_gesture_feedback("◈ INTEL DISPOSED IN TRASH 🗑️")
            self.update()
            return

        for card in reversed(self.floating_news):
            rx, ry, rw, rh = card['x'], card['y'], card['w'], card['h']
            if rx <= px <= rx + rw and ry <= py <= ry + rh:
                if px >= rx + rw - 22 and py <= ry + 22:
                    self.floating_news.remove(card)
                    _play_bt_hologram_sound()
                    self.show_gesture_feedback("◈ NEWS CARD CLOSED ✕")
                    self.update()
                    return
                self._drag_card = card
                self._drag_start_pos = (px, py)
                self._drag_offset = (px - rx, py - ry)
                self._target_drag_x = card['x']
                self._target_drag_y = card['y']
                self._over_open = False
                self._over_trash = False
                self.update()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        pos = event.position() if hasattr(event, 'position') else event.pos()
        px, py = pos.x(), pos.y()
        self._mouse_pos = (px, py)
        if self._drag_card:
            W, H = self.width(), self.height()
            self._target_drag_x = max(4.0, min(W - self._drag_card['w'] - 4.0, px - self._drag_offset[0]))
            self._target_drag_y = max(4.0, min(H - self._drag_card['h'] - 4.0, py - self._drag_offset[1]))
            self._over_open = (px <= 165 and H - 110 <= py <= H - 60)
            self._over_trash = (px >= W - 148 and H - 110 <= py <= H - 60)
            self.update()
            return
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self._mouse_pos = None
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event):
        pos = event.position() if hasattr(event, 'position') else event.pos()
        px, py = pos.x(), pos.y()
        if self._drag_card:
            card = self._drag_card
            self._drag_card = None
            W, H = self.width(), self.height()
            if px <= 165 and H - 110 <= py <= H - 60:
                _play_bt_transition_sound()
                self.show_gesture_feedback("◈ EXPANDED FULLSCREEN 📂")
                if callable(getattr(self, 'on_card_open_fullscreen', None)):
                    self.on_card_open_fullscreen(card)
                self._over_open = False
                self._over_trash = False
                self.update()
                return
            elif px >= W - 148 and H - 110 <= py <= H - 60:
                if card in self.floating_news:
                    self.floating_news.remove(card)
                _play_bt_hologram_sound()
                self.show_gesture_feedback("◈ DISPOSED IN TRASH 🗑️")
                self._over_open = False
                self._over_trash = False
                self.update()
                return
            self._over_open = False
            self._over_trash = False
            if self._drag_start_pos:
                dist = math.hypot(px - self._drag_start_pos[0], py - self._drag_start_pos[1])
                if dist < 6.0:
                    _play_bt_hologram_sound()
                    if callable(getattr(self, 'on_card_click', None)):
                        self.on_card_click(card)
            self.update()
            return
        super().mouseReleaseEvent(event)

    def on_camera_finger_pointer(self, norm_x: float, norm_y: float, action: str) -> None:
        """
        Handle camera fingertip pointer events:
        - 'pick' (Index + Thumb Pinch 🤏): Smoothly grab & drag floating news cards.
        - 'release': Drops dragged card; expands if over OPEN ZONE, deletes if in TRASH ZONE.
        """
        W, H = max(400, self.width()), max(300, self.height())
        px = max(0.0, min(float(W), float(norm_x * W)))
        py = max(0.0, min(float(H), float(norm_y * H)))

        if action == "release":
            if self._drag_card:
                card = self._drag_card
                self._drag_card = None
                if px <= 165 and H - 110 <= py <= H - 60:
                    _play_bt_transition_sound()
                    self.show_gesture_feedback("◈ EXPANDED FULLSCREEN 📂")
                    if callable(getattr(self, 'on_card_open_fullscreen', None)):
                        self.on_card_open_fullscreen(card)
                elif px >= W - 148 and H - 110 <= py <= H - 60:
                    if card in self.floating_news:
                        self.floating_news.remove(card)
                    _play_bt_hologram_sound()
                    self.show_gesture_feedback("◈ DISPOSED IN TRASH 🗑️")
                self._over_open = False
                self._over_trash = False
            self._finger_pos = None
            self._finger_action = None
            self.update()
            return

        self._finger_pos = (px, py)
        self._finger_action = action

        if action == "pick":
            # Index + Thumb Pinch Pick (Smooth LERP Target)
            if not self._drag_card:
                for card in reversed(self.floating_news):
                    rx, ry, rw, rh = card['x'], card['y'], card['w'], card['h']
                    if rx - 20 <= px <= rx + rw + 20 and ry - 20 <= py <= ry + rh + 20:
                        self._drag_card = card
                        self._drag_offset = (px - rx, py - ry)
                        self._target_drag_x = card['x']
                        self._target_drag_y = card['y']
                        self._over_open = False
                        self._over_trash = False
                        break
            if self._drag_card:
                self._target_drag_x = max(4.0, min(W - self._drag_card['w'] - 4.0, px - self._drag_offset[0]))
                self._target_drag_y = max(4.0, min(H - self._drag_card['h'] - 4.0, py - self._drag_offset[1]))
                self._over_open = (px <= 165 and H - 110 <= py <= H - 60)
                self._over_trash = (px >= W - 148 and H - 110 <= py <= H - 60)

        self.update()

    def set_gesture_scale(self, scale: float) -> None:
        """Dynamically zoom the 3D Hologram / Arc Reactor with 2-hand gesture."""
        self.gesture_scale = max(0.45, min(2.8, float(scale)))
        self.update()

    def show_gesture_feedback(self, text: str) -> None:
        """Display glowing HUD holographic feedback on gesture action."""
        self.gesture_banner_text = text
        self.gesture_banner_alpha = 1.0
        self.update()

    def set_sleep_mode(self, sleeping: bool) -> None:
        """Toggle low-power standby mode on the HUD canvas with smooth Vanguard Titan eye animation."""
        self.sleeping = bool(sleeping)
        now = time.time()
        if self.sleeping:
            self.state = "STANDBY"
            self._eye_target = 0.0
            self._close_start_t = now
            self._wake_start_t = None
            self._close_duration = 0.65  # Smooth cinematic 3-point shutter close (~650ms)
            self._tmr.setInterval(16)   # 60 Hz smooth animation
        else:
            if self.state in ("STANDBY", "SLEEPING"):
                self.state = "LISTENING"
            self._eye_target = 1.0
            self._wake_start_t = now
            self._close_start_t = None
            self._wake_duration = 0.50   # Power-up aperture expansion (~500ms)
            self._tmr.setInterval(16)   # 60 Hz active rate
        self.update()

    def glance(self, dx: float, dy: float, hold: float = 1.1) -> None:
        """Ask the avatar to look somewhere for a moment (see HoloAvatar.glance)."""
        try:
            if self._avatar is not None:
                self._avatar.glance(dx, dy, hold)
        except Exception:
            pass

    def push_visemes(self, frames, hop: float, at: float) -> None:
        """Thread-safe: hand over a schedule of (level, openness, width) frames.

        The playback thread writes up to 200 ms of audio in one go, so a single
        averaged level would only move the mouth five times a second — enough to
        flap, nowhere near enough to articulate. It instead posts the whole
        slice's worth of 20 ms frames here and `_step()` plays them out against
        the wall clock, in step with the audio going to the speakers.

        `at` is the wall-clock time this batch will *begin to sound*, which the
        caller tracks as a playback cursor. It is not the time of the call, and
        the difference is the whole point: `stream.write` returns once the buffer
        accepts the samples, so consecutive batches are handed over far faster
        than they play. Anchoring each one to "now" made every batch start while
        its predecessor was still sounding, so each schedule replaced the last
        after a couple of frames and the mouth only ever played the opening
        instant of every 200 ms — the reason it did not match the words.

        Successive batches are therefore *appended* into one continuous
        timeline, not swapped in. A paragraph is one schedule; the mouth stops
        falling into a gap at every chunk boundary and having to climb back out.
        """
        try:
            if not frames:
                return
            hop = max(1e-3, float(hop))
            at = float(at)
            new = list(frames)
            cur = self._visemes
            if cur is not None:
                old, t0, ohop = cur
                if abs(ohop - hop) < 1e-6:
                    # Where in the existing timeline does this batch land?
                    i = int(round((at - t0) / hop))
                    if 0 <= i <= len(old) + 1:
                        # Continues (or slightly overlaps) what is already
                        # queued: extend rather than restart. Drop whatever has
                        # already been played so the list cannot grow without
                        # bound over a long reply.
                        merged = old[:i] + new
                        played = int((time.time() - t0) / hop) - 2
                        if played > 60:
                            merged = merged[played:]
                            t0 += played * hop
                            if self._vis_i is not None:
                                self._vis_i = max(0, self._vis_i - played)
                        self._visemes = (merged, t0, hop)
                        return
            self._visemes = (new, at, hop)
            self._vis_i = None
        except Exception:
            pass

    def set_audio_level(self, level: float) -> None:
        """Thread-safe entry point for the audio threads. Stores the louder of
        the incoming level and the current value so brief gaps between chunks
        don't make the waveform stutter; _step() decays it back down."""
        try:
            lv = float(level)
        except (TypeError, ValueError):
            return
        if lv < 0.0:
            lv = 0.0
        elif lv > 1.0:
            lv = 1.0
        if lv > self._live_amp:
            self._live_amp = lv

    def _make_grid(self, W: int, H: int) -> QPixmap:
        """Pre-render the static grid-dot background into a transparent pixmap so
        paintEvent can blit it once per frame instead of running a nested
        drawPoint() loop across the whole widget every 16 ms."""
        pm = QPixmap(max(1, W), max(1, H))
        pm.fill(Qt.GlobalColor.transparent)
        gp = QPainter(pm)
        gp.setPen(QPen(qcol(C.PRI_GHO), 1))
        for x in range(0, W, 48):
            for y in range(0, H, 48):
                gp.drawPoint(x, y)
        gp.end()
        return pm

    def _step(self):
        # ── Smooth Cinematic Eye Standby Close / Wake Animation ───────────────
        now = time.time()
        animating_eye = False
        if self.sleeping:
            if getattr(self, '_close_start_t', None) is not None:
                dt_close = now - self._close_start_t
                dur = getattr(self, '_close_duration', 0.65)
                if dt_close < dur:
                    phase = dt_close / dur
                    self._eye_openness = max(0.0, 0.5 * (1.0 + math.cos(phase * math.pi)))
                    animating_eye = True
                else:
                    self._eye_openness = 0.0
                    self._close_start_t = None
                    self._tmr.setInterval(200)  # ~5 FPS low-power standby breathing
            else:
                self._eye_openness = 0.0
        else:
            if getattr(self, '_wake_start_t', None) is not None:
                dt_wake = now - self._wake_start_t
                dur = getattr(self, '_wake_duration', 0.50)
                if dt_wake < dur:
                    phase = dt_wake / dur
                    self._eye_openness = min(1.0, 0.5 * (1.0 - math.cos(phase * math.pi)))
                    animating_eye = True
                else:
                    self._eye_openness = 1.0
                    self._wake_start_t = None
                    self._tmr.setInterval(16)  # 60 FPS
            else:
                self._eye_openness = 1.0

        if self.sleeping and not animating_eye:
            self._tick += 1
            if getattr(self, '_servo_angle', None) is not None:
                self._servo_angle = (self._servo_angle + 0.08) % 360.0
            if self._on_screen():
                self.update()
            return

        self._tick += 1

        # ── Live audio reactivity ────────────────────────────────────────────
        # A viseme schedule, if one is playing, gives both the level and the
        # mouth shape for this exact instant; otherwise fall back to the peak
        # level the audio threads pushed in.
        v_open = v_wide = v_level = None
        v_seq = None
        sched = self._visemes
        if sched is not None:
            frames, t0, hop = sched
            i = int((now - t0) / hop)
            if 0 <= i < len(frames):
                # Hand over *every* frame since the last tick, not just the one
                # under the cursor. This timer runs at 60 Hz but the paint is
                # throttled and the machine may be busy, so a tick can span two
                # or three 20 ms frames — and a consonant closure is only two
                # frames long. Sampling one and discarding the rest is how the
                # closures between words went missing.
                j = self._vis_i if self._vis_i is not None else i
                v_seq = frames[max(0, j):i + 1]
                self._vis_i = max(j, i + 1)
                v_level, v_open, v_wide = frames[i]
                if v_seq:
                    peak = max(f[0] for f in v_seq)
                    if peak > self._live_amp:
                        self._live_amp = peak
            elif i >= len(frames):
                self._visemes = None        # schedule spent
                self._vis_i = None

        # Audio threads push peaks into _live_amp; decay it toward silence so
        # gaps between chunks fade out instead of freezing, then smooth it.
        self._live_amp *= 0.86
        self._amp_disp += (self._live_amp - self._amp_disp) * 0.45
        amp = self._amp_disp

        # ── BT-7274 Titan Optic Lifelike Eye Dynamics ─────────────────────────
        if not self.sleeping:
            # 1. Periodic mechanical sensor shutter flutter/blink (every 8-14s)
            if now >= getattr(self, '_next_blink_t', 0.0):
                self._blink_start_t = now
                self._next_blink_t = now + random.uniform(8.0, 14.0)

            blink_dt = now - getattr(self, '_blink_start_t', 0.0)
            if 0.0 <= blink_dt < 0.20:
                # Smooth V-curve closure down to 0.08 and snap back
                blink_phase = math.sin(blink_dt / 0.20 * math.pi)
                self._eye_blink = 1.0 - 0.90 * blink_phase
            else:
                self._eye_blink = 1.0

            # 2. Gaze Targeting: Pilot cursor glance tracking + vocoder micro-tremors when speaking
            if getattr(self, '_mouse_pos', None) is not None:
                mx, my = self._mouse_pos
                W, H = self.width(), self.height()
                cx = W / 2.0
                eye_cy = H * 0.43
                mdx = (mx - cx) / max(1.0, W * 0.4)
                mdy = (my - eye_cy) / max(1.0, H * 0.4)
                base_gx = max(-5.0, min(5.0, mdx * 5.0))
                base_gy = max(-4.0, min(4.0, mdy * 4.0))
            else:
                base_gx = 0.0
                base_gy = 0.0

            if self.speaking or amp > 0.04:
                self._target_gaze_x = base_gx + math.sin(now * 38.0) * amp * 1.6
                self._target_gaze_y = base_gy + math.cos(now * 32.0) * amp * 1.3
            else:
                self._target_gaze_x = base_gx
                self._target_gaze_y = base_gy

            # Smooth mechanical servo damping
            self._eye_gaze_x += (self._target_gaze_x - self._eye_gaze_x) * 0.20
            self._eye_gaze_y += (self._target_gaze_y - self._eye_gaze_y) * 0.20
        else:
            self._eye_blink = 1.0
            self._eye_gaze_x = 0.0
            self._eye_gaze_y = 0.0

        # The avatar animates off the very same smoothed level the waveform
        # uses — one audio source, so the mouth can never drift out of sync.
        dt = now - self._step_t
        self._step_t = now

        # Smooth LERP interpolation for dragged news card
        if self._drag_card:
            self._drag_card['x'] += (self._target_drag_x - self._drag_card['x']) * 0.40
            self._drag_card['y'] += (self._target_drag_y - self._drag_card['y']) * 0.40
        # Integrated phase & Vanguard Titan Optic Servo Dynamics
        self._core_phase += min(0.10, max(0.0, dt))
        if not self.sleeping:
            # Discrete stepped autofocus adjustments (Titanfall 2 Vanguard mechanics)
            if now >= self._next_autofocus_t:
                if self.speaking or amp > 0.05:
                    step_delay = random.uniform(0.6, 1.8)
                    delta_choices = (-45.0, -30.0, 30.0, 45.0, 60.0, -60.0)
                elif self.state in ("THINKING", "PROCESSING"):
                    step_delay = random.uniform(0.5, 1.2)
                    delta_choices = (-90.0, -45.0, 45.0, 90.0)
                else:
                    step_delay = random.uniform(3.5, 6.5)
                    delta_choices = (-30.0, 30.0, -45.0, 45.0, 0.0)
                self._next_autofocus_t = now + step_delay
                self._target_servo_angle = (self._target_servo_angle + random.choice(delta_choices)) % 360.0

            # Spring-damper robotic servo physics (quick snap, mechanical damping to rest)
            diff = (self._target_servo_angle - self._servo_angle)
            diff = (diff + 180.0) % 360.0 - 180.0  # shortest angular path
            spring_k = 38.0 if (self.speaking or self.state in ("THINKING", "PROCESSING")) else 24.0
            damping = 0.70
            self._servo_vel += (diff * spring_k) * dt
            self._servo_vel *= (damping ** (dt * 60.0))
            self._servo_angle = (self._servo_angle + self._servo_vel * dt) % 360.0

            # Vocoder audio jitter when BT is speaking
            if self.speaking or amp > 0.04:
                self._servo_angle += random.uniform(-0.6, 0.6) * amp
            self._eye_rot = self._servo_angle
        else:
            self._servo_vel *= 0.85

        if self.gesture_banner_alpha > 0.0:
            self.gesture_banner_alpha = max(0.0, self.gesture_banner_alpha - dt * 0.55)

        # Core breathing base target, lifted by the level.
        if now - self._last_t > (0.12 if self.speaking else 0.5):
            if self.speaking:
                self._base_scale = 1.03
                self._base_halo  = 122.0
            elif self.muted:
                self._base_scale = random.uniform(0.998, 1.002)
                self._base_halo  = random.uniform(15, 28)
            else:
                self._base_scale = random.uniform(1.001, 1.008)
                self._base_halo  = random.uniform(48, 68)
            self._last_t = now

        if self.muted:
            self._tgt_scale, self._tgt_halo = self._base_scale, self._base_halo
        elif self.speaking:
            self._tgt_scale = self._base_scale + amp * 0.13
            self._tgt_halo  = self._base_halo  + amp * 95.0
        else:
            self._tgt_scale = self._base_scale + amp * 0.06
            self._tgt_halo  = self._base_halo  + amp * 75.0

        sp = 0.38 if self.speaking else (0.30 if amp > 0.02 else 0.15)
        self._scale += (self._tgt_scale - self._scale) * sp
        self._halo  += (self._tgt_halo  - self._halo)  * sp

        self._blink_tick += 1
        if self._blink_tick >= 38:
            self._blink = not self._blink
            self._blink_tick = 0
            _blinked = True
        else:
            _blinked = False

        # Repaint throttling — advancing the animation state above is cheap at
        # 60 Hz, but the paint is heavy. Active (speaking, audio, thinking) runs
        # at ~30 Hz, which is the frame rate animation has used for talking
        # characters forever and is indistinguishable here; idle drops to ~20 Hz
        # so a sleeping HUD stops pinning a CPU core. The visuals stay smooth
        # either way because the animation state keeps stepping at 60 Hz.
        self._paint_tick = (self._paint_tick + 1) % 6
        active = (self.speaking or amp > 0.02
                  or self.state in ("THINKING", "PROCESSING"))
        if _blinked or (self._paint_tick % 2 == 0 if active
                        else self._paint_tick % 3 == 0):
            # Nothing is on screen when the window is hidden or minimised, so
            # rendering the avatar into it is pure waste — and this app is meant
            # to sit running all day. The animation state above keeps stepping,
            # so it picks up mid-motion instead of snapping when you come back.
            if self._on_screen():
                self.update()

    def _on_screen(self) -> bool:
        """True only when this canvas can actually be seen by the user."""
        try:
            if not self.isVisible():
                return False
            win = self.window()
            return not (win.isMinimized() or win.isHidden())
        except Exception:
            return True      # never let a visibility check stop the HUD drawing

    # ── reactor core ─────────────────────────────────────────────────────────
    # The centrepiece for anyone who did not want a face looking back at them.
    # Built from the same budget as the head — software QPainter, no GPU — and
    # from the same principle: everything on it means something. The rings turn
    # at a rate the state sets, the spectrum ring is the real audio level, and
    # the core brightens with the voice. Nothing here is decoration that moves
    # for its own sake, which is what made the old glowing orb feel dead.



    def paintEvent(self, _):
        p = QPainter(self)
        if not p.isActive():      # device not ready (e.g. 0-size during layout) — skip cleanly
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        W, H = self.width(), self.height()
        cx = W / 2.0
        eye_cy = H * 0.43

        # 1. Background fill & faint blueprint wireframe
        p.fillRect(self.rect(), qcol("#020912"))
        if getattr(self, "_bg_pix", None) and not self._bg_pix.isNull():
            p.setOpacity(0.55)
            p.drawPixmap(self.rect(), self._bg_pix)
            p.setOpacity(1.0)

        # 2. Outer cyber border
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(qcol("#144460"), 1.5))
        p.drawRoundedRect(QRectF(1, 1, W - 2, H - 2), 10, 10)

        # 3. Top Header Bar: CHASSIS: BT-7274 // VANGUARD-CLASS   ///
        p.setPen(QPen(qcol("#00e5ff"), 1.2))
        p.drawLine(QPointF(12, 14), QPointF(18, 14))
        p.drawLine(QPointF(12, 14), QPointF(12, 22))
        p.drawLine(QPointF(W - 12, 14), QPointF(W - 18, 14))
        p.drawLine(QPointF(W - 12, 14), QPointF(W - 12, 22))

        hdr_rect = QRectF(18, 10, 240, 22)
        p.setPen(QPen(qcol("#1a5b80"), 1.2))
        p.setBrush(QBrush(qcol("#041624")))
        p.drawRoundedRect(hdr_rect, 4, 4)
        p.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        p.setPen(QPen(qcol("#00e5ff"), 1))
        p.drawText(hdr_rect, Qt.AlignmentFlag.AlignCenter, "CHASSIS: BT-7274 // VANGUARD-CLASS")

        # Diagonal accent notches ///
        nx = 275
        p.setPen(QPen(qcol("#00e5ff"), 2.2))
        for k in range(3):
            p.drawLine(QPointF(nx + k * 8, 26), QPointF(nx + k * 8 + 6, 14))

        # 4. Central Optic Core & 4 Crosshairs
        r = min(W * 0.38, H * 0.38) * self.gesture_scale
        servo_ang = getattr(self, '_servo_angle', 0.0)
        eye_open = getattr(self, '_eye_openness', 1.0)
        now = time.time()

        # Standby dormant breathing reactor pulse (period ~3.5s)
        standby_breath = 0.65 + 0.35 * math.sin(now * 1.8)

        # Dynamic Primary HUD Color: blends from Electric Cyan (#00e5ff) to Titan Standby Amber (#ffaa00)
        c_r = int(0 * eye_open + 255 * (1.0 - eye_open))
        c_g = int(229 * eye_open + 170 * (1.0 - eye_open))
        c_b = int(255 * eye_open + 0 * (1.0 - eye_open))
        hud_pri = QColor(c_r, c_g, c_b)

        # Reticle opacity dimming in standby
        reticle_dim = 0.40 + 0.60 * eye_open

        # Cardinal Crosshairs
        ch_dist = r * 1.13
        p.setPen(QPen(QColor(c_r, c_g, c_b, int(255 * reticle_dim)), 1.5))
        for ang in (0, 90, 180, 270):
            rad = math.radians(ang)
            px = cx + math.cos(rad) * ch_dist
            py = eye_cy + math.sin(rad) * ch_dist
            p.drawLine(QPointF(px - 5, py), QPointF(px + 5, py))
            p.drawLine(QPointF(px, py - 5), QPointF(px, py + 5))

        # Outermost Segmented Arc Ring (dimmed in standby)
        p.setPen(QPen(QColor(c_r, c_g, c_b, int(230 * reticle_dim)), 2.2))
        for a_deg in (15, 105, 195, 285):
            p.drawArc(QRectF(cx - r, eye_cy - r, r * 2, r * 2), int(a_deg * 16), int(60 * 16))

        # Outer Thin Guide Ring
        p.setPen(QPen(QColor(c_r, c_g, c_b, int(90 * reticle_dim)), 1.0))
        r_guide = r * 0.93
        p.drawEllipse(QRectF(cx - r_guide, eye_cy - r_guide, r_guide * 2, r_guide * 2))

        # Main Concentric Dial with Tick Marks
        r_dial = r * 0.81
        p.setPen(QPen(QColor(c_r, c_g, c_b, int(220 * reticle_dim)), 1.4))
        p.drawEllipse(QRectF(cx - r_dial, eye_cy - r_dial, r_dial * 2, r_dial * 2))

        for ti in range(72):
            deg = ti * 5 + servo_ang * (0.3 if not self.sleeping else 0.08)
            trad = math.radians(deg)
            is_cardinal = (ti % 18 == 0)
            is_major = (ti % 6 == 0)
            if is_cardinal:
                p.setPen(QPen(QColor(c_r, c_g, c_b, int(255 * reticle_dim)), 3.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                p.drawLine(QPointF(cx + math.cos(trad) * (r_dial - 13), eye_cy + math.sin(trad) * (r_dial - 13)),
                           QPointF(cx + math.cos(trad) * r_dial, eye_cy + math.sin(trad) * r_dial))
            elif is_major:
                p.setPen(QPen(QColor(c_r, c_g, c_b, int(200 * reticle_dim)), 1.8))
                p.drawLine(QPointF(cx + math.cos(trad) * (r_dial - 8), eye_cy + math.sin(trad) * (r_dial - 8)),
                           QPointF(cx + math.cos(trad) * r_dial, eye_cy + math.sin(trad) * r_dial))
            else:
                p.setPen(QPen(QColor(c_r, c_g, c_b, int(150 * reticle_dim)), 1.0))
                p.drawLine(QPointF(cx + math.cos(trad) * (r_dial - 5), eye_cy + math.sin(trad) * (r_dial - 5)),
                           QPointF(cx + math.cos(trad) * r_dial, eye_cy + math.sin(trad) * r_dial))

        # Inner dashed ring
        r_inner_ring = r * 0.66
        p.setPen(QPen(QColor(c_r, c_g, c_b, int(160 * reticle_dim)), 1.2, Qt.PenStyle.DashLine))
        p.drawEllipse(QRectF(cx - r_inner_ring, eye_cy - r_inner_ring, r_inner_ring * 2, r_inner_ring * 2))

        # Aperture Outer Bezel
        r_out = r * 0.56
        p.setPen(QPen(QColor(c_r, c_g, c_b, int(220 * reticle_dim)), 1.8))
        p.setBrush(QBrush(QColor("#020f1c")))
        p.drawEllipse(QRectF(cx - r_out, eye_cy - r_out, r_out * 2, r_out * 2))

        # Central Eye Housing (Dark 3D sphere bezel)
        r_housing = r * 0.35
        g_house = QRadialGradient(cx - 8, eye_cy - 8, r_housing)
        g_house.setColorAt(0.0, QColor("#041d34"))
        g_house.setColorAt(0.7, QColor("#021222"))
        g_house.setColorAt(1.0, QColor("#010a14"))
        p.setBrush(QBrush(g_house))
        p.setPen(QPen(QColor(c_r, c_g, c_b, int(150 * reticle_dim)), 1.5))
        p.drawEllipse(QRectF(cx - r_housing, eye_cy - r_housing, r_housing * 2, r_housing * 2))

        # Voice-Reactive Talking Modulation (Speech Amplitude & Phoneme Tremor)
        amp = self._amp_disp
        is_talking = (self.speaking and not self.sleeping) or (amp > 0.025 and not self.sleeping)
        speech_amp = amp if is_talking else 0.0
        if self.speaking and not self.sleeping:
            synth_mod = 0.14 + 0.10 * math.sin(now * 18.0) + 0.06 * math.cos(now * 28.0)
            speech_amp = max(speech_amp, synth_mod)

        # ── 3-Blade Mechanical Triangular Aperture Shutter & Optical Core ──
        # Shutter well radius matches the recessed housing
        r_shutter = r * 0.35
        shutter_circle = QPainterPath()
        shutter_circle.addEllipse(QRectF(cx - r_shutter, eye_cy - r_shutter, r_shutter * 2, r_shutter * 2))

        # Kinematic 3-Blade Triangular Aperture Calculation:
        # Open (eye_open = 1.0): Blades retracted outside perimeter (d >= r_shutter * 1.15)
        # Standby (eye_open = 0.0): Blades meet at central vertex (d = 0.0)
        twist_deg = (1.0 - eye_open) * 35.0
        d = r_shutter * 1.15 * eye_open

        # 3 vertices of the triangular aperture opening at 120° offsets
        v_pts = []
        for vi in range(3):
            v_ang = math.radians(vi * 120.0 - 90.0 + twist_deg)
            vx = cx + math.cos(v_ang) * (2.0 * d)
            vy = eye_cy + math.sin(v_ang) * (2.0 * d)
            v_pts.append(QPointF(vx, vy))

        tri_path = QPainterPath()
        tri_path.moveTo(v_pts[0])
        tri_path.lineTo(v_pts[1])
        tri_path.lineTo(v_pts[2])
        tri_path.closeSubpath()

        # A. LENS (Rendered inside the triangular aperture when open or transitioning)
        if eye_open > 0.001:
            aperture_path = shutter_circle.intersected(tri_path) if eye_open < 0.99 else shutter_circle
            p.save()
            p.setClipPath(aperture_path)

            # Organic optic focal breathing (continuous gentle focal dilation)
            idle_focal_breath = 0.038 * math.sin(now * 2.1) if not self.sleeping else 0.0

            # Power-up optic bloom flash when waking from standby
            wake_flash = 0.0
            if getattr(self, '_wake_start_t', None) is not None:
                w_dt = now - self._wake_start_t
                if 0.10 <= w_dt <= 0.50:
                    w_phase = (w_dt - 0.10) / 0.40
                    wake_flash = math.sin(w_phase * math.pi) * 0.50

            speech_pulse = speech_amp * 0.22 + idle_focal_breath + wake_flash * 0.20
            r_lens = r_shutter * (1.0 + speech_pulse * 0.35)
            g_lens = QRadialGradient(cx, eye_cy, r_lens)
            w_bloom = min(0.38, 0.14 + speech_amp * 0.14 + wake_flash * 0.18)
            g_lens.setColorAt(0.00, QColor("#ffffff"))
            g_lens.setColorAt(w_bloom, QColor(int(212 * eye_open + 255 * (1 - eye_open)),
                                           int(250 * eye_open + 230 * (1 - eye_open)),
                                           int(255 * eye_open + 180 * (1 - eye_open))))
            g_lens.setColorAt(0.35, QColor(c_r, c_g, c_b))
            g_lens.setColorAt(0.65, QColor(int(0 * eye_open + 200 * (1 - eye_open)),
                                           int(119 * eye_open + 80 * (1 - eye_open)),
                                           int(221 * eye_open + 0 * (1 - eye_open))))
            g_lens.setColorAt(0.90, QColor(int(0 * eye_open + 100 * (1 - eye_open)),
                                           int(51 * eye_open + 30 * (1 - eye_open)),
                                           int(119 * eye_open + 0 * (1 - eye_open))))
            g_lens.setColorAt(1.00, QColor("#001833"))
            p.setBrush(QBrush(g_lens))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawEllipse(QRectF(cx - r_lens, eye_cy - r_lens, r_lens * 2, r_lens * 2))

            # Sapphire Retainer Ring (pulses with voice modulation & idle breathing)
            r_inner_neon = r_shutter * 0.60 * (1.0 + speech_amp * 0.12 + idle_focal_breath * 0.3)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor(c_r, c_g, c_b, int(min(255, 200 * eye_open + speech_amp * 55))), 1.5))
            p.drawEllipse(QRectF(cx - r_inner_neon, eye_cy - r_inner_neon, r_inner_neon * 2, r_inner_neon * 2))

            # Pupil Diode Hotspot coordinate
            gx = getattr(self, '_eye_gaze_x', 0.0) * eye_open
            gy = getattr(self, '_eye_gaze_y', 0.0) * eye_open
            if is_talking:
                gx += math.sin(now * 48.0) * speech_amp * 2.2
                gy += math.cos(now * 40.0) * speech_amp * 1.6

            # Acoustic Resonance Shockwaves (Titanfall 2 Voice Wavefronts radiating in lens)
            if speech_amp > 0.02 and eye_open > 0.10:
                for wave_i in range(3):
                    wave_phase = (now * 2.8 + wave_i * 0.33) % 1.0
                    wave_r = r_shutter * 0.15 + wave_phase * (r_inner_neon - r_shutter * 0.15)
                    wave_alpha = int(min(255, (1.0 - wave_phase) * speech_amp * 210 * eye_open))
                    if wave_alpha > 5:
                        p.setPen(QPen(QColor(0, 229, 255, wave_alpha), 1.4))
                        p.setBrush(Qt.BrushStyle.NoBrush)
                        p.drawEllipse(QRectF(cx + gx - wave_r, eye_cy + gy - wave_r, wave_r * 2.0, wave_r * 2.0))

            # Inner Laser Collimator Ring
            r_collim = r_shutter * 0.36
            p.setPen(QPen(QColor(166, 247, 255, int(180 * eye_open)), 1.2))
            p.drawEllipse(QRectF(cx - r_collim, eye_cy - r_collim, r_collim * 2, r_collim * 2))

            # 6 Rotating Collimator Micro-Prism Marks (Vanguard Optic Stepper Accents)
            for pi in range(6):
                p_ang = math.radians(pi * 60.0 - servo_ang * 0.6)
                px1 = cx + math.cos(p_ang) * (r_collim - 3.5)
                py1 = eye_cy + math.sin(p_ang) * (r_collim - 3.5)
                px2 = cx + math.cos(p_ang) * (r_collim + 3.5)
                py2 = eye_cy + math.sin(p_ang) * (r_collim + 3.5)
                p.setPen(QPen(QColor(166, 247, 255, int(170 * eye_open)), 1.3))
                p.drawLine(QPointF(px1, py1), QPointF(px2, py2))

            # Dark pupil ring
            r_pup_ring = r_shutter * (0.16 + 0.08 * eye_open)
            p.setPen(QPen(QColor(0, 51, 102), 1.3))
            p.setBrush(QBrush(QColor("#001830")))
            p.drawEllipse(QRectF(cx - r_pup_ring, eye_cy - r_pup_ring, r_pup_ring * 2, r_pup_ring * 2))

            # Pupil Diode Hotspot
            r_diode = r_shutter * (0.12 + 0.04 * eye_open) * (1.0 + speech_amp * 0.85)
            g_diode = QRadialGradient(cx + gx, eye_cy + gy, r_diode)
            g_diode.setColorAt(0.0, QColor("#ffffff"))
            g_diode.setColorAt(0.55, QColor("#e0fcff"))
            g_diode.setColorAt(1.0, QColor(0, 229, 255, 0))
            p.setBrush(QBrush(g_diode))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawEllipse(QRectF(cx + gx - r_diode, eye_cy + gy - r_diode, r_diode * 2, r_diode * 2))

            # Horizontal Anamorphic Optic Lens Flare (Signature Titanfall 2 Lens Beam)
            if eye_open > 0.15:
                flare_w = r_shutter * (1.45 + speech_amp * 1.3 + wake_flash * 1.1)
                flare_h = max(2.5, 3.8 + speech_amp * 7.0 + wake_flash * 7.5)
                g_flare = QLinearGradient(cx + gx - flare_w, eye_cy + gy, cx + gx + flare_w, eye_cy + gy)
                fl_alpha = int(min(255, (115 + speech_amp * 135 + wake_flash * 135) * eye_open))
                g_flare.setColorAt(0.00, QColor(0, 229, 255, 0))
                g_flare.setColorAt(0.35, QColor(0, 229, 255, int(fl_alpha * 0.40)))
                g_flare.setColorAt(0.50, QColor(255, 255, 255, fl_alpha))
                g_flare.setColorAt(0.65, QColor(0, 229, 255, int(fl_alpha * 0.40)))
                g_flare.setColorAt(1.00, QColor(0, 229, 255, 0))
                p.setBrush(QBrush(g_flare))
                p.setPen(Qt.PenStyle.NoPen)
                p.drawEllipse(QRectF(cx + gx - flare_w, eye_cy + gy - flare_h / 2.0, flare_w * 2.0, flare_h))

            # Thinking / Processing diagnostic scanner arc
            if self.state in ("THINKING", "PROCESSING") and not self.sleeping:
                scan_ang = (now * 280.0) % 360.0
                p.setPen(QPen(QColor(255, 170, 0, 220), 2.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                p.drawArc(QRectF(cx - r_shutter, eye_cy - r_shutter, r_shutter * 2, r_shutter * 2), int(scan_ang * 16), int(45 * 16))

            # Specular Arc Glint (Dynamic shimmer with eye movement)
            if eye_open > 0.15:
                spec_alpha = int(230 * eye_open)
                spec_shimmer = math.sin(now * 3.0) * 4.0
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.setPen(QPen(QColor(255, 255, 255, spec_alpha), 2.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                p.drawArc(QRectF(cx - r_inner_neon, eye_cy - r_inner_neon, r_inner_neon * 2, r_inner_neon * 2), int((105 + spec_shimmer) * 16), int(55 * 16))
                p.setPen(QPen(QColor(0, 229, 255, int(140 * eye_open)), 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                p.drawArc(QRectF(cx - r_shutter * 0.82, eye_cy - r_shutter * 0.82, r_shutter * 1.64, r_shutter * 1.64), int(290 * 16), int(35 * 16))

            p.restore()

        # B. TITANIUM SHUTTER BLADES (3 Mechanical plates closing over the lens)
        if eye_open < 0.99:
            shutter_blades = shutter_circle.subtracted(tri_path) if eye_open > 0.001 else shutter_circle
            p.save()
            p.setClipPath(shutter_blades)

            # Titanium plate metallic surface
            g_titan = QRadialGradient(cx, eye_cy, r_shutter)
            g_titan.setColorAt(0.00, QColor(24, 34, 48, 255))
            g_titan.setColorAt(0.70, QColor(14, 22, 32, 255))
            g_titan.setColorAt(1.00, QColor(8, 12, 18, 255))
            p.setBrush(QBrush(g_titan))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawEllipse(QRectF(cx - r_shutter, eye_cy - r_shutter, r_shutter * 2, r_shutter * 2))

            # Concentric stress relief micro-groove on the plates
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor(36, 50, 68, 200), 1.2))
            p.drawEllipse(QRectF(cx - r_shutter * 0.72, eye_cy - r_shutter * 0.72, r_shutter * 1.44, r_shutter * 1.44))

            p.restore()

            p.save()
            p.setClipPath(shutter_circle)
            if eye_open > 0.001:
                # 3 leading beveled blade edges
                p.setPen(QPen(QColor(8, 14, 22), 3.0))
                p.drawLine(v_pts[0], v_pts[1])
                p.drawLine(v_pts[1], v_pts[2])
                p.drawLine(v_pts[2], v_pts[0])

                # Chamfer reflection highlight on the leading blade edges
                p.setPen(QPen(QColor(0, 229, 255, int(180 * (1.0 - eye_open))), 1.6))
                p.drawLine(v_pts[0], v_pts[1])
                p.drawLine(v_pts[1], v_pts[2])
                p.drawLine(v_pts[2], v_pts[0])

                # Seams between the 3 overlapping plates radiating from triangle vertices to rim
                for vi in range(3):
                    v_ang = math.radians(vi * 120.0 - 90.0 + twist_deg)
                    vx = cx + math.cos(v_ang) * (2.0 * d)
                    vy = eye_cy + math.sin(v_ang) * (2.0 * d)
                    rx = cx + math.cos(v_ang) * r_shutter
                    ry = eye_cy + math.sin(v_ang) * r_shutter
                    p.setPen(QPen(QColor(6, 10, 16), 2.5))
                    p.drawLine(QPointF(vx, vy), QPointF(rx, ry))
                    p.setPen(QPen(QColor(40, 60, 80), 1.2))
                    p.drawLine(QPointF(vx, vy), QPointF(rx, ry))
            else:
                # Fully Closed: 3 radial armor seams meeting at the central vertex at 120°
                for vi in range(3):
                    v_ang = math.radians(vi * 120.0 - 90.0 + twist_deg)
                    rx = cx + math.cos(v_ang) * r_shutter
                    ry = eye_cy + math.sin(v_ang) * r_shutter
                    # Deep seam groove
                    p.setPen(QPen(QColor(4, 8, 12), 3.0))
                    p.drawLine(QPointF(cx, eye_cy), QPointF(rx, ry))
                    # Machined bevel edge
                    p.setPen(QPen(QColor(46, 68, 92), 1.2))
                    p.drawLine(QPointF(cx, eye_cy), QPointF(rx, ry))

                # Central 3-Point Mechanical Locking Hub
                hub_r = r_shutter * 0.22
                g_hub = QRadialGradient(cx, eye_cy, hub_r)
                g_hub.setColorAt(0.00, QColor(32, 46, 64))
                g_hub.setColorAt(0.75, QColor(16, 24, 34))
                g_hub.setColorAt(1.00, QColor(10, 14, 20))
                p.setBrush(QBrush(g_hub))
                p.setPen(QPen(QColor(60, 85, 115), 1.5))
                p.drawEllipse(QRectF(cx - hub_r, eye_cy - hub_r, hub_r * 2, hub_r * 2))

                # 3-point bolt accents on locking hub
                for bi in range(3):
                    bang = math.radians(bi * 120.0 - 30.0 + twist_deg)
                    bx = cx + math.cos(bang) * (hub_r * 0.65)
                    by = eye_cy + math.sin(bang) * (hub_r * 0.65)
                    p.setBrush(QBrush(QColor(8, 12, 16)))
                    p.setPen(QPen(QColor(50, 70, 95), 1.0))
                    p.drawEllipse(QRectF(bx - 2, by - 2, 4, 4))

                # Standby Low-Power Amber Beacon (Breathing core pulse)
                ember_r = hub_r * 0.40
                br = standby_breath
                g_ember = QRadialGradient(cx, eye_cy, ember_r)
                g_ember.setColorAt(0.0, QColor(255, 235, 190, int(240 * br)))
                g_ember.setColorAt(0.5, QColor(255, 170, 0, int(180 * br)))
                g_ember.setColorAt(1.0, QColor(180, 70, 0, 0))
                p.setBrush(QBrush(g_ember))
                p.setPen(Qt.PenStyle.NoPen)
                p.drawEllipse(QRectF(cx - ember_r, eye_cy - ember_r, ember_r * 2, ember_r * 2))

            p.restore()

        # Retaining Bezel Ring around the shutter housing
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(hud_pri, 1.8 if eye_open > 0.05 else 1.2))
        p.drawEllipse(QRectF(cx - r_shutter, eye_cy - r_shutter, r_shutter * 2, r_shutter * 2))

        # Standby Radar Scanline Sweep (only active during standby)
        if self.sleeping:
            scan_phase = (now * 0.35) % 1.0  # sweeps down every ~2.8s
            scan_y = eye_cy - r * 0.9 + scan_phase * (r * 1.8)
            dy = abs(scan_y - eye_cy)
            if dy < r * 0.9:
                scan_half_w = math.sqrt((r * 0.9)**2 - dy**2)
                scan_grad = QLinearGradient(cx - scan_half_w, scan_y, cx + scan_half_w, scan_y)
                scan_grad.setColorAt(0.0, QColor(255, 170, 0, 0))
                scan_grad.setColorAt(0.5, QColor(255, 180, 0, int(70 * standby_breath)))
                scan_grad.setColorAt(1.0, QColor(255, 170, 0, 0))
                p.setPen(QPen(QBrush(scan_grad), 1.8))
                p.drawLine(QPointF(cx - scan_half_w, scan_y), QPointF(cx + scan_half_w, scan_y))

        # ── Holographic Hand Gesture Banner ──
        if self.gesture_banner_alpha > 0.02 and self.gesture_banner_text:
            p.save()
            gb_col = qcol(C.PRI, int(min(1.0, self.gesture_banner_alpha) * 255))
            gb_bg = qcol(C.PANEL2, int(min(1.0, self.gesture_banner_alpha) * 220))
            p.setPen(QPen(gb_col, 1.2))
            p.setBrush(QBrush(gb_bg))
            gb_rect = QRectF(cx - 150, 18, 300, 28)
            p.drawRoundedRect(gb_rect, 6, 6)
            p.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
            p.drawText(gb_rect, Qt.AlignmentFlag.AlignCenter, self.gesture_banner_text)
            p.restore()

        # ── Floating Holographic News & Intel Cards ──
        if self.floating_news:
            p.save()
            for card in self.floating_news:
                cx_c, cy_c, cw_c, ch_c = card['x'], card['y'], card['w'], card['h']
                is_dragged = (card == self._drag_card)
                card_rect = QRectF(cx_c, cy_c, cw_c, ch_c)
                p.setBrush(QBrush(qcol(C.PANEL, 215 if not is_dragged else 245)))
                p.setPen(QPen(qcol(C.PRI if is_dragged else C.BORDER_B, 220), 1.4 if not is_dragged else 2.0))
                p.drawRoundedRect(card_rect, 5, 5)

                # Corner brackets
                p.setPen(QPen(qcol(C.PRI, 255), 1.8))
                m = 4
                p.drawLine(QLineF(cx_c, cy_c + m, cx_c, cy_c))
                p.drawLine(QLineF(cx_c, cy_c, cx_c + m, cy_c))
                p.drawLine(QLineF(cx_c + cw_c - m, cy_c, cx_c + cw_c, cy_c))
                p.drawLine(QLineF(cx_c + cw_c, cy_c, cx_c + cw_c, cy_c + m))

                # Category Badge
                p.setFont(QFont("Courier New", 7, QFont.Weight.Bold))
                p.setPen(QPen(qcol(C.PRI_DIM, 255), 1))
                p.drawText(QRectF(cx_c + 7, cy_c + 4, cw_c - 26, 12), Qt.AlignmentFlag.AlignLeft, "◈ INTEL")

                # Close / Trash Button '✕'
                p.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
                p.setPen(QPen(qcol(C.RED, 220), 1))
                p.drawText(QRectF(cx_c + cw_c - 16, cy_c + 3, 12, 12), Qt.AlignmentFlag.AlignCenter, "✕")

                p.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
                p.setPen(QPen(qcol(C.WHITE, 240), 1))
                fm = p.fontMetrics()
                elided = fm.elidedText(card['title'], Qt.TextElideMode.ElideRight, int(cw_c - 14))
                p.drawText(QRectF(cx_c + 7, cy_c + 18, cw_c - 14, 34), Qt.TextFlag.TextWordWrap, elided)

            # ── Draw Dustbin / Trash Can Zone (Bottom-Right) ──
            trash_rect = QRectF(W - 148, H - 105, 134, 34)
            is_over_tr = getattr(self, '_over_trash', False)
            p.setBrush(QBrush(qcol(C.RED if is_over_tr else C.PANEL2, 160 if not is_over_tr else 235)))
            p.setPen(QPen(qcol(C.RED if is_over_tr else C.BORDER_B, 255 if is_over_tr else 180),
                          2.0 if is_over_tr else 1.2,
                          Qt.PenStyle.SolidLine if is_over_tr else Qt.PenStyle.DashLine))
            p.drawRoundedRect(trash_rect, 6, 6)
            p.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
            p.setPen(QPen(qcol(C.WHITE if is_over_tr else C.TEXT_DIM, 255), 1))
            p.drawText(trash_rect, Qt.AlignmentFlag.AlignCenter, "🗑️ DROP TO DELETE" if is_over_tr else "🗑️ TRASH ZONE")

            # ── Draw Open / Expand Zone (Bottom-Left) when dragging ──
            if self._drag_card is not None:
                open_rect = QRectF(16, H - 105, 140, 34)
                is_over_op = getattr(self, '_over_open', False)
                p.setBrush(QBrush(qcol(C.PRI if is_over_op else C.PANEL2, 160 if not is_over_op else 235)))
                p.setPen(QPen(qcol(C.PRI if is_over_op else C.BORDER_B, 255 if is_over_op else 180),
                              2.0 if is_over_op else 1.2,
                              Qt.PenStyle.SolidLine if is_over_op else Qt.PenStyle.DashLine))
                p.drawRoundedRect(open_rect, 6, 6)
                p.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
                p.setPen(QPen(qcol(C.WHITE if is_over_op else C.TEXT_DIM, 255), 1))
                p.drawText(open_rect, Qt.AlignmentFlag.AlignCenter, "📂 DROP TO EXPAND" if is_over_op else "📂 OPEN ZONE")
            p.restore()

        # ── Holographic Fingertip Cursor ──
        if getattr(self, '_finger_pos', None) is not None:
            fx, fy = self._finger_pos
            p.save()
            p.setPen(QPen(qcol("#00e5ff"), 1.4))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(QPointF(fx, fy), 10, 10)
            p.drawEllipse(QPointF(fx, fy), 3, 3)
            p.drawLine(QLineF(fx - 16, fy, fx - 5, fy))
            p.drawLine(QLineF(fx + 5, fy, fx + 16, fy))
            p.drawLine(QLineF(fx, fy - 16, fx, fy - 5))
            p.drawLine(QLineF(fx, fy + 5, fx, fy + 16))
            p.restore()

        # 5. Symmetrical Audio Waveforms & Status Pill
        sy = eye_cy + r + 36
        pill_w, pill_h = 150, 30
        pill_rect = QRectF(cx - pill_w / 2.0, sy - pill_h / 2.0, pill_w, pill_h)

        if self.muted:
            txt, col = "MUTED", qcol(C.MUTED_C)
        elif self.speaking:
            spk_alpha = int(210 + 45 * math.sin(now * 10.0))
            txt, col = "SPEAKING", QColor(0, 229, 255, spk_alpha)
        elif self.sleeping or self.state == "STANDBY":
            sb_alpha = int(180 + 75 * math.sin(now * 2.5))
            txt, col = "STANDBY", QColor(255, 170, 0, sb_alpha)
        elif self.state == "THINKING":
            txt, col = "THINKING", qcol(C.ACC2)
        elif self.state == "PROCESSING":
            txt, col = "PROCESSING", qcol(C.ACC2)
        elif self.state in ("LISTENING", "INITIALISING"):
            txt, col = "LISTENING", qcol(C.GREEN)
        else:
            txt, col = self.state.upper(), qcol(C.PRI)

        p.setBrush(QBrush(qcol("#031824")))
        p.setPen(QPen(col, 1.6))
        p.drawRoundedRect(pill_rect, 15, 15)

        # Dot
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(col))
        p.drawEllipse(QPointF(cx - 45, sy), 5, 5)

        # Text
        p.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
        p.setPen(QPen(col, 1))
        p.drawText(QRectF(cx - 35, sy - 14, 100, 28), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, txt)

        # Flanking Waveforms (only appear when real sound / audio is detected or talking)
        wave_amp = max(self._amp_disp, speech_amp if self.speaking else 0.0)
        if wave_amp > 0.025:
            p.setPen(Qt.PenStyle.NoPen)
            n_bars, bw, gap = 11, 4, 3
            boosted = min(1.0, (wave_amp - 0.02) * 2.8)
            for i in range(n_bars):
                bx_l = cx - 85 - (n_bars - i) * (bw + gap)
                bx_r = cx + 85 + i * (bw + gap)
                arch = math.sin((i + 1) / (n_bars + 1.0) * math.pi)
                bar_jitter = 0.85 + 0.15 * math.sin(now * 20.0 + i * 0.8)
                hgt = int(max(3, boosted * 26.0 * (0.5 + 0.5 * arch) * bar_jitter))
                p.setBrush(QBrush(QColor("#00e5ff")))
                p.drawRoundedRect(QRectF(bx_l, sy - hgt / 2.0, bw, hgt), 1.5, 1.5)
                p.drawRoundedRect(QRectF(bx_r, sy - hgt / 2.0, bw, hgt), 1.5, 1.5)

        # 6. Bottom Protocols (Left)
        p.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        p.setPen(QPen(qcol(C.ACC2), 1))
        prot_y = H - 58
        p.drawText(QRectF(22, prot_y, 300, 16), Qt.AlignmentFlag.AlignLeft, ">> PROTOCOL 1: LINK TO PILOT")
        p.drawText(QRectF(22, prot_y + 16, 300, 16), Qt.AlignmentFlag.AlignLeft, ">> PROTOCOL 2: UPHOLD THE MISSION")
        p.drawText(QRectF(22, prot_y + 32, 300, 16), Qt.AlignmentFlag.AlignLeft, ">> PROTOCOL 3: PROTECT THE PILOT")

        # 7. Bottom Right Authentic SRS Geometric Triangle-Chevron Emblem (strictly transparent vector)
        _srs_sz = 66.0
        _render_srs_emblem(p, QRectF(float(W) - _srs_sz - 18.0, float(H) - _srs_sz - 16.0, _srs_sz, _srs_sz))

        p.end()   # end deterministically so the backing store never flushes an active painter


class NetSparkline(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(22)
        self._history = deque([12.0, 18.0, 10.0, 25.0, 48.0, 32.0, 16.0, 20.0, 40.0, 68.0, 50.0, 34.0, 26.0, 42.0, 30.0, 18.0, 14.0, 22.0, 40.0, 32.0], maxlen=24)

    def add_point(self, val: float):
        self._history.append(float(val))
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        if not p.isActive():
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        W, H = self.width(), self.height()
        if len(self._history) < 2:
            return
        vals = list(self._history)
        max_v = max(max(vals), 1.0)
        step = W / (len(vals) - 1)
        path = QPainterPath()
        path.moveTo(0, H - (vals[0] / max_v) * (H - 5) - 2)
        for i in range(1, len(vals)):
            x = i * step
            y = H - (vals[i] / max_v) * (H - 5) - 2
            path.lineTo(x, y)

        fill_path = QPainterPath(path)
        fill_path.lineTo(W, H)
        fill_path.lineTo(0, H)
        fill_path.closeSubpath()
        grad = QLinearGradient(0, 0, 0, H)
        grad.setColorAt(0.0, QColor(0, 229, 255, 65))
        grad.setColorAt(1.0, QColor(0, 229, 255, 5))
        p.fillPath(fill_path, grad)

        p.setPen(QPen(QColor("#00e5ff"), 1.8))
        p.drawPath(path)
        p.end()


class MetricIcon(QWidget):
    def __init__(self, kind: str, is_red: bool = False, has_box: bool = True, parent=None):
        super().__init__(parent)
        self.setFixedSize(18, 18)
        self.kind = kind
        self.is_red = is_red
        self.has_box = has_box

    def paintEvent(self, _):
        p = QPainter(self)
        if not p.isActive(): return
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        if self.has_box:
            if self.is_red:
                p.setBrush(QBrush(QColor("#280a14")))
                p.setPen(QPen(QColor("#551224"), 1))
            else:
                p.setBrush(QBrush(QColor("#082030")))
                p.setPen(QPen(QColor("#124866"), 1))
            p.drawRoundedRect(QRectF(0.5, 0.5, 17, 17), 3, 3)

        fg = QColor("#ff3366") if self.is_red else QColor("#00e5ff")
        p.setPen(QPen(fg, 1.2))

        if self.kind == "CPU":
            p.drawRect(QRectF(5, 5, 8, 8))
            p.drawLine(QPointF(6.5, 2), QPointF(6.5, 5))
            p.drawLine(QPointF(11.5, 2), QPointF(11.5, 5))
            p.drawLine(QPointF(6.5, 13), QPointF(6.5, 16))
            p.drawLine(QPointF(11.5, 13), QPointF(11.5, 16))
            p.drawLine(QPointF(2, 6.5), QPointF(5, 6.5))
            p.drawLine(QPointF(2, 11.5), QPointF(5, 11.5))
            p.drawLine(QPointF(13, 6.5), QPointF(16, 6.5))
            p.drawLine(QPointF(13, 11.5), QPointF(16, 11.5))
        elif self.kind == "RAM":
            p.drawRect(QRectF(3, 5, 12, 8))
            p.drawRect(QRectF(5, 7, 2.5, 4))
            p.drawRect(QRectF(10.5, 7, 2.5, 4))
            p.drawLine(QPointF(4, 13), QPointF(4, 14.5))
            p.drawLine(QPointF(7, 13), QPointF(7, 14.5))
            p.drawLine(QPointF(11, 13), QPointF(11, 14.5))
            p.drawLine(QPointF(14, 13), QPointF(14, 14.5))
        elif self.kind == "NET":
            p.drawLine(QPointF(6, 14), QPointF(6, 4))
            p.drawLine(QPointF(4, 6), QPointF(6, 4))
            p.drawLine(QPointF(8, 6), QPointF(6, 4))
            p.drawLine(QPointF(12, 4), QPointF(12, 14))
            p.drawLine(QPointF(10, 12), QPointF(12, 14))
            p.drawLine(QPointF(14, 12), QPointF(12, 14))
        elif self.kind == "GPU":
            p.drawRect(QRectF(3, 4, 12, 8))
            p.drawLine(QPointF(9, 12), QPointF(9, 14))
            p.drawLine(QPointF(6, 14), QPointF(12, 14))
        elif self.kind == "TEMP":
            p.drawRoundedRect(QRectF(7.5, 3, 3, 8), 1.5, 1.5)
            p.drawEllipse(QRectF(6, 9.5, 6, 6))
            p.setBrush(QBrush(fg))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawEllipse(QRectF(7.5, 11, 3, 3))
            p.drawRect(QRectF(8.2, 6, 1.6, 5))
        elif self.kind == "UPTIME":
            p.drawEllipse(QRectF(3.5, 4.5, 11, 11))
            p.drawLine(QPointF(9, 2), QPointF(9, 4.5))
            p.drawLine(QPointF(9, 10), QPointF(9, 6.5))
            p.drawLine(QPointF(9, 10), QPointF(12, 10))
        elif self.kind == "SYS_MONITOR":
            p.setBrush(QBrush(fg))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawRoundedRect(QRectF(1, 8, 3.5, 7), 1, 1)
            p.drawRoundedRect(QRectF(6.5, 2, 3.5, 13), 1, 1)
            p.drawRoundedRect(QRectF(12, 5, 3.5, 10), 1, 1)
        elif self.kind == "LOG":
            p.setBrush(QBrush(fg))
            p.drawEllipse(QRectF(1.5, 3.5, 2.5, 2.5))
            p.drawLine(QPointF(6, 4.5), QPointF(15, 4.5))
            p.drawEllipse(QRectF(1.5, 7.5, 2.5, 2.5))
            p.drawLine(QPointF(6, 8.5), QPointF(15, 8.5))
            p.drawEllipse(QRectF(1.5, 11.5, 2.5, 2.5))
            p.drawLine(QPointF(6, 12.5), QPointF(15, 12.5))
        elif self.kind == "CLOUD_UPLOAD":
            p.setBrush(Qt.BrushStyle.NoBrush)
            cp = QPainterPath()
            cp.moveTo(4, 13)
            cp.arcTo(QRectF(1, 7, 7, 7), 210, -180)
            cp.arcTo(QRectF(5, 3, 8, 8), 160, -170)
            cp.arcTo(QRectF(10, 6, 7, 7), 130, -170)
            cp.lineTo(4, 13)
            p.drawPath(cp)
            p.drawLine(QPointF(9, 14), QPointF(9, 8))
            p.drawLine(QPointF(6.5, 10.5), QPointF(9, 8))
            p.drawLine(QPointF(11.5, 10.5), QPointF(9, 8))
        elif self.kind == "COMMAND_INPUT":
            p.drawLine(QPointF(2, 4), QPointF(6, 8))
            p.drawLine(QPointF(6, 8), QPointF(2, 12))
            p.drawLine(QPointF(8, 12), QPointF(14, 12))
        p.end()


class SysMetricRow(QWidget):
    def __init__(self, label: str, icon_kind: str, bar_color: str, val_color: str = "#ffaa00", is_red_icon: bool = False, has_bar: bool = True, parent=None):
        super().__init__(parent)
        self._bar_color = bar_color
        self._pct = 0.0
        self._has_bar = has_bar

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 1, 0, 1)
        lay.setSpacing(2)

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(6)

        ic_box = MetricIcon(icon_kind, is_red=is_red_icon)
        top.addWidget(ic_box)

        lbl = QLabel(label)
        lbl.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        lbl.setStyleSheet("color: #e0f7fc; background: transparent;")
        top.addWidget(lbl)
        top.addStretch()

        self._val_lbl = QLabel("0%")
        self._val_lbl.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        self._val_lbl.setStyleSheet(f"color: {val_color}; background: transparent;")
        top.addWidget(self._val_lbl)
        lay.addLayout(top)

        if has_bar:
            self._pbar = QProgressBar()
            self._pbar.setFixedHeight(4)
            self._pbar.setTextVisible(False)
            self._pbar.setRange(0, 100)
            self._pbar.setValue(0)
            self._pbar.setStyleSheet(f"""
                QProgressBar {{ background: #041522; border: none; border-radius: 2px; }}
                QProgressBar::chunk {{ background: {bar_color}; border-radius: 2px; }}
            """)
            lay.addWidget(self._pbar)
        else:
            self._pbar = None

    def set_value(self, pct: float, text: str):
        self._pct = max(0.0, min(100.0, float(pct)))
        self._val_lbl.setText(text)
        if self._pbar is not None:
            self._pbar.setValue(int(self._pct))


class SysMonitorCard(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setStyleSheet("""
            QWidget#SysCard {
                background: #020d18;
                border: 1.5px solid #144460;
                border-radius: 8px;
            }
        """)
        self.setObjectName("SysCard")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(5)

        # Header: SYS MONITOR (clean vector icon)
        hdr = QHBoxLayout()
        h_icon = MetricIcon("SYS_MONITOR", has_box=False)
        hdr.addWidget(h_icon)
        h_lbl = QLabel("SYS MONITOR")
        h_lbl.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        h_lbl.setStyleSheet("color: #00e5ff; background: transparent; letter-spacing: 1px;")
        hdr.addWidget(h_lbl)
        hdr.addStretch()
        lay.addLayout(hdr)

        sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet("color: #10344c; margin: 0 0 2px 0;")
        lay.addWidget(sep)

        # CPU
        self.cpu_row = SysMetricRow("CPU", "CPU", "#00e5ff", "#ffaa00")
        self.cpu_row.set_value(12, "12%")
        lay.addWidget(self.cpu_row)

        # RAM
        self.ram_row = SysMetricRow("RAM", "RAM", "#a855f7", "#ffaa00")
        self.ram_row.set_value(58, "58%")
        lay.addWidget(self.ram_row)

        # NET with Sparkline
        net_top = QHBoxLayout()
        net_top.setSpacing(6)
        n_ic = MetricIcon("NET")
        net_top.addWidget(n_ic)
        n_lbl = QLabel("NET")
        n_lbl.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        n_lbl.setStyleSheet("color: #e0f7fc; background: transparent;")
        net_top.addWidget(n_lbl)
        net_top.addStretch()
        self.net_val_lbl = QLabel("403KB/s")
        self.net_val_lbl.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        self.net_val_lbl.setStyleSheet("color: #00e5ff; background: transparent;")
        net_top.addWidget(self.net_val_lbl)
        lay.addLayout(net_top)

        self.sparkline = NetSparkline()
        lay.addWidget(self.sparkline)

        # GPU (no progress bar, matching reference)
        self.gpu_row = SysMetricRow("GPU", "GPU", "#00e5ff", "#00e5ff", has_bar=False)
        self.gpu_row.set_value(0, "0%")
        lay.addWidget(self.gpu_row)

        # TEMP
        self.temp_row = SysMetricRow("TEMP", "TEMP", "#ff8800", "#ffaa00", is_red_icon=True)
        self.temp_row.set_value(77, "77°C")
        lay.addWidget(self.temp_row)

        # UPTIME (clean dedicated row)
        up_box = QHBoxLayout()
        up_box.setSpacing(6)
        up_ic = MetricIcon("UPTIME")
        up_box.addWidget(up_ic)

        u_lbl = QLabel("UPTIME")
        u_lbl.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        u_lbl.setStyleSheet("color: #4a788c; background: transparent;")
        up_box.addWidget(u_lbl)
        up_box.addStretch()

        self.uptime_clock = QLabel("00:00")
        self.uptime_clock.setMinimumHeight(20)
        self.uptime_clock.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.uptime_clock.setFont(QFont("Courier New", 11, QFont.Weight.Bold))
        self.uptime_clock.setStyleSheet("color: #00e5ff; background: transparent; padding: 1px 0;")
        up_box.addWidget(self.uptime_clock)
        lay.addLayout(up_box)

        # PING / PROCS (separate non-overlapping row with tabular monospace font)
        ping_row = QHBoxLayout()
        ping_row.setContentsMargins(24, 0, 0, 0)
        ping_row.setSpacing(4)
        self.ping_lbl = QLabel("PING  --")
        self.ping_lbl.setMinimumHeight(16)
        self.ping_lbl.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        self.ping_lbl.setStyleSheet("color: #5a8fa8; background: transparent; padding: 1px 0;")
        ping_row.addWidget(self.ping_lbl)
        ping_row.addStretch()
        lay.addLayout(ping_row)

        # Dynamic OS pill
        os_pill = QWidget()
        os_pill.setFixedHeight(24)
        os_pill.setStyleSheet("background: #041624; border: 1px solid #12425e; border-radius: 4px;")
        op_lay = QHBoxLayout(os_pill)
        op_lay.setContentsMargins(6, 0, 6, 0)
        op_lay.setSpacing(6)
        os_icon_lbl = QLabel("🪟")
        os_name = "WINDOWS"
        os_icon_lbl.setStyleSheet("background: transparent;")
        op_lay.addWidget(os_icon_lbl)

        os_txt = QLabel(f'<span style="color: #6da2be;">OS</span>  <span style="color: #ffaa00;">{os_name}</span>')
        os_txt.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        os_txt.setStyleSheet("background: transparent;")
        op_lay.addWidget(os_txt)
        op_lay.addStretch()
        lay.addWidget(os_pill)


def _fmt_media_time(seconds: float) -> str:
    try:
        total = max(0, int(seconds))
    except Exception:
        return "--:--"
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


class _ElidedLabel(QWidget):
    """Single-line elided text widget that never overflows narrow layouts."""

    def __init__(self, text: str = "", color: str = "#ffffff", font: QFont | None = None,
                 height: int = 16, parent=None):
        super().__init__(parent)
        self._text = text
        self._color = QColor(color)
        self._font = font if font is not None else QFont("Segoe UI", 8)
        self.setMinimumWidth(0)
        self.setFixedHeight(height)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setToolTip(text)

    def set_text(self, text: str, color: str | None = None, tooltip: str | None = None) -> None:
        self._text = text or ""
        if color is not None:
            self._color = QColor(color)
        self.setToolTip(self._text if tooltip is None else tooltip)
        self.update()

    def text(self) -> str:
        return self._text

    def paintEvent(self, _):
        if not self._text:
            return
        p = QPainter(self)
        if not p.isActive():
            return
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        p.setFont(self._font)
        p.setPen(self._color)
        fm = p.fontMetrics()
        elided = fm.elidedText(self._text, Qt.TextElideMode.ElideRight, max(0, self.width()))
        p.drawText(self.rect(), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, elided)
        p.end()


class _AlbumArtWidget(QWidget):
    """48x48 rounded square showing live artwork or a crisp vector music-note placeholder."""

    def __init__(self, size: int = 48, parent=None):
        super().__init__(parent)
        self._size = size
        self._pixmap: QPixmap | None = None
        self._art_key: str = ""
        self._active: bool = False
        self._playing: bool = False
        self.setFixedSize(size, size)

    def set_artwork(self, art_bytes: bytes | None, art_key: str, active: bool, playing: bool) -> None:
        self._active = active
        self._playing = playing
        if not art_bytes:
            self._pixmap = None
            self._art_key = ""
            self.update()
            return
        if art_key and art_key == self._art_key and self._pixmap is not None:
            self.update()
            return
        img = QImage()
        if img.loadFromData(art_bytes) and not img.isNull():
            w, h = img.width(), img.height()
            side = min(w, h)
            x = (w - side) // 2
            y = (h - side) // 2
            cropped = img.copy(x, y, side, side)
            dpr = max(1.0, float(self.devicePixelRatioF()))
            target = int(round(self._size * dpr))
            scaled = cropped.scaled(
                target, target,
                Qt.AspectRatioMode.IgnoreAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            pix = QPixmap.fromImage(scaled)
            pix.setDevicePixelRatio(dpr)
            self._pixmap = pix
            self._art_key = art_key
        else:
            self._pixmap = None
            self._art_key = ""
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        if not p.isActive():
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        rect = QRectF(0.5, 0.5, self._size - 1.0, self._size - 1.0)
        clip = QPainterPath()
        clip.addRoundedRect(rect, 6.0, 6.0)

        p.save()
        p.setClipPath(clip)
        if self._pixmap is not None:
            p.drawPixmap(QPointF(0.0, 0.0), self._pixmap)
        else:
            bg = QLinearGradient(0, 0, self._size, self._size)
            bg.setColorAt(0.0, QColor(4, 28, 44))
            bg.setColorAt(1.0, QColor(2, 16, 28))
            p.fillRect(self.rect(), bg)

            accent = QColor("#00e5ff" if self._playing else ("#4c9bb5" if self._active else "#2f6b82"))
            wave_col = QColor(0, 229, 255, 48 if self._playing else 26)
            p.setPen(QPen(wave_col, 1.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            cy = self._size / 2.0
            for i, bh in enumerate((6.0, 12.0, 8.0, 14.0, 7.0)):
                bx = 9.0 + i * 7.5
                p.drawLine(QPointF(bx, cy - bh / 2.0), QPointF(bx, cy + bh / 2.0))

            p.setPen(QPen(accent, 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            p.setBrush(QBrush(accent))
            p.drawEllipse(QRectF(13.0, 27.5, 8.0, 6.0))
            p.drawEllipse(QRectF(26.5, 25.0, 8.0, 6.0))
            p.setBrush(Qt.BrushStyle.NoBrush)
            note_path = QPainterPath()
            note_path.moveTo(20.5, 30.0)
            note_path.lineTo(20.5, 16.0)
            note_path.lineTo(34.0, 13.5)
            note_path.lineTo(34.0, 27.5)
            p.drawPath(note_path)
            p.setPen(QPen(accent, 2.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawLine(QPointF(20.5, 18.8), QPointF(34.0, 16.3))
        p.restore()

        border_col = QColor(0, 229, 255, 115 if self._playing else 65)
        p.setPen(QPen(border_col, 1.0))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(rect, 6.0, 6.0)
        p.end()


class _EqualizerBars(QWidget):
    """Lightweight 3-bar cyan equalizer indicator (animates only when playing)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(12, 10)
        self._playing = False
        self._phase = 0

    def set_playing(self, playing: bool) -> None:
        if self._playing != playing:
            self._playing = playing
            self.update()

    def step(self) -> None:
        if self._playing:
            self._phase = (self._phase + 1) % 6
            self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        if not p.isActive():
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self._playing:
            patterns = (
                (0.45, 0.95, 0.60),
                (0.85, 0.50, 0.90),
                (0.55, 0.80, 0.35),
                (0.95, 0.65, 0.80),
                (0.40, 1.00, 0.50),
                (0.75, 0.40, 0.95),
            )
            heights = patterns[self._phase]
            col = QColor("#00ff88")
        else:
            heights = (0.30, 0.30, 0.30)
            col = QColor(90, 143, 168, 120)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(col))
        h = self.height()
        for i, ratio in enumerate(heights):
            bh = max(2.0, h * ratio)
            p.drawRoundedRect(QRectF(i * 4.0, h - bh, 2.4, bh), 1.0, 1.0)
        p.end()


class _MediaSeekBar(QWidget):
    """4px sleek horizontal progress bar with glowing hover thumb and click/drag seek."""

    seek_requested = pyqtSignal(float)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(14)
        self.setMouseTracking(True)
        self._ratio: float = 0.0
        self._duration: float = 0.0
        self._seekable: bool = False
        self._hovered: bool = False
        self._dragging: bool = False
        self._playing: bool = False

    def set_progress(self, position: float, duration: float, seekable: bool, playing: bool) -> None:
        self._duration = max(0.0, float(duration))
        self._seekable = bool(seekable and self._duration > 0.0)
        self._playing = bool(playing)
        self.setCursor(Qt.CursorShape.PointingHandCursor if self._seekable else Qt.CursorShape.ArrowCursor)
        if not self._dragging:
            if self._duration > 0.0:
                self._ratio = max(0.0, min(1.0, float(position) / self._duration))
            else:
                self._ratio = 1.0 if (playing and duration <= 0.0) else 0.0
            self.update()

    def _x_to_ratio(self, x: float) -> float:
        pad = 5.0
        usable = max(1.0, self.width() - pad * 2.0)
        return max(0.0, min(1.0, (x - pad) / usable))

    def enterEvent(self, e):
        self._hovered = True
        self.update()
        super().enterEvent(e)

    def leaveEvent(self, e):
        self._hovered = False
        self.update()
        super().leaveEvent(e)

    def mousePressEvent(self, e):
        if self._seekable and e.button() == Qt.MouseButton.LeftButton:
            self._dragging = True
            self._ratio = self._x_to_ratio(e.position().x())
            self.update()
            e.accept()
            return
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e):
        if self._dragging and self._seekable:
            self._ratio = self._x_to_ratio(e.position().x())
            self.update()
            e.accept()
            return
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        if self._dragging and e.button() == Qt.MouseButton.LeftButton:
            self._dragging = False
            self._ratio = self._x_to_ratio(e.position().x())
            self.update()
            if self._seekable and self._duration > 0.0:
                self.seek_requested.emit(self._ratio * self._duration)
            e.accept()
            return
        super().mouseReleaseEvent(e)

    def paintEvent(self, _):
        p = QPainter(self)
        if not p.isActive():
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        pad = 5.0
        track_h = 4.0
        w = max(1.0, self.width() - pad * 2.0)
        y = (self.height() - track_h) / 2.0

        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(QColor(0, 229, 255, 36)))
        p.drawRoundedRect(QRectF(pad, y, w, track_h), 2.0, 2.0)

        fill_w = w * self._ratio
        if fill_w > 0.5:
            grad = QLinearGradient(pad, 0, pad + w, 0)
            if self._playing:
                grad.setColorAt(0.0, QColor("#00b8d4"))
                grad.setColorAt(1.0, QColor("#00ff88"))
            else:
                grad.setColorAt(0.0, QColor(0, 229, 255, 160))
                grad.setColorAt(1.0, QColor(0, 229, 255, 220))
            p.setBrush(QBrush(grad))
            p.drawRoundedRect(QRectF(pad, y, fill_w, track_h), 2.0, 2.0)

        if self._seekable and (self._hovered or self._dragging):
            cx = pad + fill_w
            cy = self.height() / 2.0
            p.setBrush(QBrush(QColor(0, 229, 255, 75)))
            p.drawEllipse(QPointF(cx, cy), 6.5, 6.5)
            p.setBrush(QBrush(QColor("#ffffff")))
            p.setPen(QPen(QColor("#00e5ff"), 1.5))
            p.drawEllipse(QPointF(cx, cy), 4.0, 4.0)
        p.end()


class _MediaIconButton(QPushButton):
    """Crisp vector media control button with >=32x32 hitbox and cyan/green hover glow."""

    def __init__(self, kind: str, size: int = 32, primary: bool = False, parent=None):
        super().__init__(parent)
        self._kind = kind  # "prev" | "next" | "play" | "pause" | "vol" | "muted"
        self._primary = primary
        self._playing_glow = False
        self._hovered = False
        self._pressed = False
        self.setFixedSize(size, size)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFlat(True)
        self.setStyleSheet("QPushButton { background: transparent; border: none; }")

    def set_kind(self, kind: str, playing_glow: bool = False) -> None:
        self._kind = kind
        self._playing_glow = playing_glow
        self.update()

    def enterEvent(self, e):
        self._hovered = True
        self.update()
        super().enterEvent(e)

    def leaveEvent(self, e):
        self._hovered = False
        self._pressed = False
        self.update()
        super().leaveEvent(e)

    def mousePressEvent(self, e):
        self._pressed = True
        self.update()
        super().mousePressEvent(e)

    def mouseReleaseEvent(self, e):
        self._pressed = False
        self.update()
        super().mouseReleaseEvent(e)

    def paintEvent(self, _):
        p = QPainter(self)
        if not p.isActive():
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        enabled = self.isEnabled()
        cx = self.width() / 2.0
        cy = self.height() / 2.0
        r = min(self.width(), self.height()) / 2.0 - 1.5

        if self._primary:
            if not enabled:
                bg = QColor(8, 28, 42, 160)
                border = QColor(0, 229, 255, 50)
                fg = QColor(90, 143, 168, 125)
            elif self._playing_glow:
                bg = QColor(0, 255, 136, 55 if self._hovered else 38)
                border = QColor("#00ff88" if not self._pressed else "#00e5ff")
                fg = QColor("#ffffff")
            else:
                bg = QColor(0, 229, 255, 62 if self._hovered else 36)
                border = QColor("#00e5ff")
                fg = QColor("#ffffff")
            if enabled and self._hovered:
                glow = QColor(0, 255, 136, 42) if self._playing_glow else QColor(0, 229, 255, 48)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QBrush(glow))
                p.drawEllipse(QPointF(cx, cy), r + 1.5, r + 1.5)
            p.setBrush(QBrush(bg))
            p.setPen(QPen(border, 1.4))
            p.drawEllipse(QPointF(cx, cy), r - 0.5, r - 0.5)
        else:
            if enabled and self._hovered:
                p.setBrush(QBrush(QColor(0, 229, 255, 38 if self._pressed else 26)))
                p.setPen(QPen(QColor(0, 229, 255, 95), 1.0))
                p.drawEllipse(QPointF(cx, cy), r - 1.5, r - 1.5)
            fg = QColor("#00e5ff" if self._hovered else "#cceff8") if enabled else QColor(90, 143, 168, 100)

        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(fg))

        if self._kind == "play":
            tri = QPainterPath()
            tri.moveTo(cx - 4.0, cy - 6.0)
            tri.lineTo(cx + 6.5, cy)
            tri.lineTo(cx - 4.0, cy + 6.0)
            tri.closeSubpath()
            p.drawPath(tri)
        elif self._kind == "pause":
            p.drawRoundedRect(QRectF(cx - 5.2, cy - 5.8, 3.6, 11.6), 1.2, 1.2)
            p.drawRoundedRect(QRectF(cx + 1.6, cy - 5.8, 3.6, 11.6), 1.2, 1.2)
        elif self._kind == "prev":
            p.drawRoundedRect(QRectF(cx - 6.2, cy - 5.0, 2.0, 10.0), 0.8, 0.8)
            tri = QPainterPath()
            tri.moveTo(cx + 5.5, cy - 5.2)
            tri.lineTo(cx - 2.6, cy)
            tri.lineTo(cx + 5.5, cy + 5.2)
            tri.closeSubpath()
            p.drawPath(tri)
        elif self._kind == "next":
            p.drawRoundedRect(QRectF(cx + 4.2, cy - 5.0, 2.0, 10.0), 0.8, 0.8)
            tri = QPainterPath()
            tri.moveTo(cx - 5.5, cy - 5.2)
            tri.lineTo(cx + 2.6, cy)
            tri.lineTo(cx - 5.5, cy + 5.2)
            tri.closeSubpath()
            p.drawPath(tri)
        elif self._kind in ("vol", "muted"):
            spk = QPainterPath()
            spk.moveTo(cx - 6.0, cy - 2.2)
            spk.lineTo(cx - 3.0, cy - 2.2)
            spk.lineTo(cx + 0.6, cy - 5.2)
            spk.lineTo(cx + 0.6, cy + 5.2)
            spk.lineTo(cx - 3.0, cy + 2.2)
            spk.lineTo(cx - 6.0, cy + 2.2)
            spk.closeSubpath()
            p.drawPath(spk)
            p.setBrush(Qt.BrushStyle.NoBrush)
            if self._kind == "muted":
                p.setPen(QPen(QColor("#ff6b81" if enabled else fg), 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                p.drawLine(QPointF(cx + 2.5, cy - 2.5), QPointF(cx + 6.5, cy + 2.5))
                p.drawLine(QPointF(cx + 6.5, cy - 2.5), QPointF(cx + 2.5, cy + 2.5))
            else:
                p.setPen(QPen(fg, 1.3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                p.drawArc(QRectF(cx - 0.8, cy - 3.4, 4.4, 6.8), -55 * 16, 110 * 16)
                p.drawArc(QRectF(cx - 0.5, cy - 5.4, 7.2, 10.8), -55 * 16, 110 * 16)
        p.end()


class MediaPlayerCard(QWidget):
    """Live cross-platform OS media player HUD card replacing the 4 static status cards."""

    _state_sig = pyqtSignal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("MediaPlayerCard")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet("""
            QWidget#MediaPlayerCard {
                background: #020d18;
                border: 1px solid rgba(0, 229, 255, 0.36);
                border-radius: 8px;
            }
        """)
        self.setFixedHeight(148)

        self._ctrl = None
        try:
            from core.media_controller import get_media_controller
            self._ctrl = get_media_controller()
            self._ctrl.set_art_loaded_callback(lambda: self._request_poll(force=True))
        except Exception:
            self._ctrl = None

        self._polling_active = False
        self._poll_inflight = False
        self._last_state = None
        self._display_pos = 0.0
        self._muted = False
        self._saved_vol = 0.8

        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 9, 8, 9)
        lay.setSpacing(5)

        # ── Top Row: 48x48 album art + track details ────────────────────────
        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(8)

        self._art = _AlbumArtWidget(size=48)
        top.addWidget(self._art, 0, Qt.AlignmentFlag.AlignVCenter)

        info_col = QWidget()
        info_col.setMinimumWidth(0)
        info_col.setFixedHeight(52)
        info_col.setStyleSheet("background: transparent; border: none;")
        ic_lay = QVBoxLayout(info_col)
        ic_lay.setContentsMargins(0, 0, 0, 0)
        ic_lay.setSpacing(2)

        self._title_lbl = _ElidedLabel(
            "Nothing playing",
            color="#b8dce8",
            font=QFont("Segoe UI", 8, QFont.Weight.Bold),
            height=16,
        )
        ic_lay.addWidget(self._title_lbl)

        self._artist_lbl = _ElidedLabel(
            "",
            color="#7da8bc",
            font=QFont("Segoe UI", 7),
            height=14,
        )
        ic_lay.addWidget(self._artist_lbl)

        self._idle_hint = QLabel("Play audio in any app to control it here")
        self._idle_hint.setWordWrap(True)
        self._idle_hint.setFont(QFont("Segoe UI", 6))
        self._idle_hint.setStyleSheet("color: #5a8fa8; background: transparent; border: none;")
        self._idle_hint.setFixedHeight(28)
        self._idle_hint.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self._idle_hint.setToolTip("Play audio in any app to control it here")
        ic_lay.addWidget(self._idle_hint)

        self._src_row = QWidget()
        self._src_row.setStyleSheet("background: transparent; border: none;")
        self._src_row.setFixedHeight(16)
        sr_lay = QHBoxLayout(self._src_row)
        sr_lay.setContentsMargins(0, 0, 0, 0)
        sr_lay.setSpacing(5)

        self._src_badge = QLabel("")
        self._src_badge.setFont(QFont("Segoe UI", 6, QFont.Weight.Bold))
        self._src_badge.setStyleSheet("""
            QLabel {
                color: #00e5ff;
                background: rgba(0, 229, 255, 0.12);
                border: 1px solid rgba(0, 229, 255, 0.34);
                border-radius: 6px;
                padding: 0px 5px;
            }
        """)
        self._src_badge.setFixedHeight(15)
        self._src_badge.setMaximumWidth(86)
        sr_lay.addWidget(self._src_badge)

        self._eq = _EqualizerBars()
        sr_lay.addWidget(self._eq)
        sr_lay.addStretch()
        self._src_row.setVisible(False)
        ic_lay.addWidget(self._src_row)

        ic_lay.addStretch()
        top.addWidget(info_col, 1)
        lay.addLayout(top)

        # ── Middle Row: Seekable 4px progress bar + monospace timestamps ────
        mid = QVBoxLayout()
        mid.setContentsMargins(0, 0, 0, 0)
        mid.setSpacing(1)

        self._seek_bar = _MediaSeekBar()
        self._seek_bar.seek_requested.connect(self._on_seek)
        mid.addWidget(self._seek_bar)

        ts_row = QHBoxLayout()
        ts_row.setContentsMargins(2, 0, 2, 0)
        ts_row.setSpacing(0)
        self._pos_lbl = QLabel("--:--")
        self._pos_lbl.setFont(QFont("Courier New", 7))
        self._pos_lbl.setFixedHeight(14)
        self._pos_lbl.setStyleSheet("color: #6ba3b8; background: transparent; border: none;")
        self._dur_lbl = QLabel("--:--")
        self._dur_lbl.setFont(QFont("Courier New", 7))
        self._dur_lbl.setFixedHeight(14)
        self._dur_lbl.setStyleSheet("color: #6ba3b8; background: transparent; border: none;")
        self._dur_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        ts_row.addWidget(self._pos_lbl)
        ts_row.addStretch()
        ts_row.addWidget(self._dur_lbl)
        mid.addLayout(ts_row)
        lay.addLayout(mid)

        # ── Bottom Row: Centered prev / play-pause / next + mute toggle ─────
        ctrl_row = QHBoxLayout()
        ctrl_row.setContentsMargins(0, 0, 0, 0)
        ctrl_row.setSpacing(4)
        ctrl_row.addStretch()

        self._prev_btn = _MediaIconButton("prev", size=32)
        self._prev_btn.setToolTip("Previous track")
        self._prev_btn.clicked.connect(lambda: self._run_action("prev"))
        ctrl_row.addWidget(self._prev_btn)

        self._play_btn = _MediaIconButton("play", size=36, primary=True)
        self._play_btn.setToolTip("Play / Pause")
        self._play_btn.clicked.connect(lambda: self._run_action("play_pause"))
        ctrl_row.addWidget(self._play_btn)

        self._next_btn = _MediaIconButton("next", size=32)
        self._next_btn.setToolTip("Next track")
        self._next_btn.clicked.connect(lambda: self._run_action("next"))
        ctrl_row.addWidget(self._next_btn)

        self._vol_btn = _MediaIconButton("vol", size=32)
        self._vol_btn.setToolTip("Mute / Unmute (scroll to adjust volume)")
        self._vol_btn.clicked.connect(self._on_toggle_mute)
        self._vol_btn.installEventFilter(self)
        ctrl_row.addWidget(self._vol_btn)

        ctrl_row.addStretch()
        lay.addLayout(ctrl_row)

        # ── Background poll signal & lightweight timers ─────────────────────
        self._state_sig.connect(self._apply_state)

        self._poll_tmr = QTimer(self)
        self._poll_tmr.setInterval(2500)
        self._poll_tmr.timeout.connect(self._request_poll)

        self._tick_tmr = QTimer(self)
        self._tick_tmr.setInterval(1000)
        self._tick_tmr.timeout.connect(self._on_local_tick)

        self._eq_tmr = QTimer(self)
        self._eq_tmr.setInterval(220)
        self._eq_tmr.timeout.connect(self._eq.step)

        self._apply_idle()

    def eventFilter(self, obj, event):
        if obj is self._vol_btn and event.type() == event.Type.Wheel:
            if self._ctrl and self._last_state and self._last_state.active and self._last_state.volume is not None:
                delta = 0.05 if event.angleDelta().y() > 0 else -0.05
                new_vol = max(0.0, min(1.0, float(self._last_state.volume) + delta))
                self._muted = (new_vol <= 0.01)
                if new_vol > 0.01:
                    self._saved_vol = new_vol
                self._last_state.volume = new_vol
                self._vol_btn.set_kind("muted" if self._muted else "vol")
                self._vol_btn.setToolTip(f"Volume: {int(round(new_vol * 100))}% (click to mute, scroll to adjust)")
                threading.Thread(target=self._ctrl.set_volume, args=(new_vol,), daemon=True).start()
                return True
        return super().eventFilter(obj, event)

    def start_polling(self) -> None:
        if self._polling_active:
            return
        self._polling_active = True
        self._poll_tmr.start()
        self._tick_tmr.start()
        if self._last_state and self._last_state.is_playing:
            self._eq_tmr.start()
        self._request_poll()

    def stop_polling(self) -> None:
        self._polling_active = False
        self._poll_tmr.stop()
        self._tick_tmr.stop()
        self._eq_tmr.stop()

    def showEvent(self, event):
        super().showEvent(event)
        self.start_polling()

    def hideEvent(self, event):
        self.stop_polling()
        super().hideEvent(event)

    def _request_poll(self, force: bool = False) -> None:
        if self._ctrl is None or (self._poll_inflight and not force):
            return
        self._poll_inflight = True

        def _worker():
            try:
                st = self._ctrl.get_state()
                self._state_sig.emit(st)
            except Exception:
                pass
            finally:
                self._poll_inflight = False

        threading.Thread(target=_worker, name="bt-media-poll", daemon=True).start()

    def _run_action(self, action: str) -> None:
        if self._ctrl is None:
            return

        def _do():
            try:
                if action == "play_pause":
                    self._ctrl.play_pause()
                elif action == "next":
                    self._ctrl.next_track()
                elif action == "prev":
                    self._ctrl.previous_track()
                time.sleep(0.18)
                st = self._ctrl.get_state()
                self._state_sig.emit(st)
            except Exception:
                pass

        threading.Thread(target=_do, name="bt-media-cmd", daemon=True).start()

    def _on_seek(self, pos_sec: float) -> None:
        if self._ctrl is None:
            return
        self._display_pos = max(0.0, float(pos_sec))
        self._pos_lbl.setText(_fmt_media_time(self._display_pos))

        def _do():
            try:
                self._ctrl.seek(pos_sec)
                time.sleep(0.15)
                st = self._ctrl.get_state()
                self._state_sig.emit(st)
            except Exception:
                pass

        threading.Thread(target=_do, name="bt-media-seek", daemon=True).start()

    def _on_toggle_mute(self) -> None:
        if self._ctrl is None or not self._last_state or not self._last_state.active:
            return
        if self._muted:
            target = max(0.1, self._saved_vol)
            self._muted = False
        else:
            cur = self._last_state.volume if self._last_state.volume is not None else 0.8
            if cur > 0.05:
                self._saved_vol = cur
            target = 0.0
            self._muted = True
        self._last_state.volume = target
        self._vol_btn.set_kind("muted" if self._muted else "vol")
        pct = int(round(target * 100))
        self._vol_btn.setToolTip(f"Volume: {pct}% (click to {'unmute' if self._muted else 'mute'}, scroll to adjust)")
        threading.Thread(target=self._ctrl.set_volume, args=(target,), daemon=True).start()

    def _on_local_tick(self) -> None:
        st = self._last_state
        if not st or not st.active or not st.is_playing or st.is_live:
            return
        if st.duration_sec > 0:
            self._display_pos = min(st.duration_sec, self._display_pos + 1.0)
            self._pos_lbl.setText(_fmt_media_time(self._display_pos))
            self._seek_bar.set_progress(self._display_pos, st.duration_sec, st.can_seek, st.is_playing)
        else:
            self._display_pos += 1.0
            self._pos_lbl.setText(_fmt_media_time(self._display_pos))

    def _apply_idle(self) -> None:
        self._art.set_artwork(None, "", active=False, playing=False)
        self._title_lbl.set_text("Nothing playing", color="#b8dce8", tooltip="Nothing playing")
        self._artist_lbl.setVisible(False)
        self._src_row.setVisible(False)
        self._idle_hint.setVisible(True)
        self._eq.set_playing(False)
        self._eq_tmr.stop()
        self._pos_lbl.setText("--:--")
        self._dur_lbl.setText("--:--")
        self._dur_lbl.setStyleSheet("color: #6ba3b8; background: transparent; border: none;")
        self._seek_bar.set_progress(0.0, 0.0, False, False)
        self._prev_btn.setEnabled(False)
        self._play_btn.setEnabled(False)
        self._play_btn.set_kind("play", playing_glow=False)
        self._next_btn.setEnabled(False)
        self._vol_btn.setEnabled(False)
        self._vol_btn.set_kind("vol")

    def apply_state(self, st) -> None:
        """Public wrapper for updating displayed MediaState (also used by tests)."""
        self._apply_state(st)

    def _apply_state(self, st) -> None:
        self._last_state = st
        if st is None or not getattr(st, "active", False):
            self._apply_idle()
            return

        title = (st.title or "Unknown track").strip()
        artist = (st.artist or "").strip()
        source = (st.source_app or "Media").strip()

        self._idle_hint.setVisible(False)
        self._artist_lbl.setVisible(True)
        self._src_row.setVisible(True)

        self._art.set_artwork(st.art_bytes, st.art_url or "", active=True, playing=st.is_playing)
        self._title_lbl.set_text(title, color="#ffffff", tooltip=title)
        artist_display = artist if artist else (st.album or source)
        self._artist_lbl.set_text(artist_display, color="#7da8bc", tooltip=artist_display)

        fm = self._src_badge.fontMetrics()
        badge_txt = fm.elidedText(source, Qt.TextElideMode.ElideRight, 72)
        self._src_badge.setText(badge_txt)
        self._src_badge.setToolTip(f"Playing via {source}" if st.is_playing else f"Paused in {source}")

        self._eq.set_playing(st.is_playing)
        if st.is_playing and self._polling_active:
            if not self._eq_tmr.isActive():
                self._eq_tmr.start()
        else:
            self._eq_tmr.stop()

        self._display_pos = max(0.0, float(st.position_sec or 0.0))
        if st.is_live or st.duration_sec <= 0:
            self._pos_lbl.setText(_fmt_media_time(self._display_pos) if self._display_pos > 0 else "--:--")
            self._dur_lbl.setText("LIVE" if st.is_live else "--:--")
            self._dur_lbl.setStyleSheet(
                "color: #00ff88; font-weight: bold; background: transparent; border: none;"
                if st.is_live else "color: #6ba3b8; background: transparent; border: none;"
            )
            self._seek_bar.set_progress(0.0, 0.0, False, st.is_playing)
        else:
            self._pos_lbl.setText(_fmt_media_time(self._display_pos))
            self._dur_lbl.setText(_fmt_media_time(st.duration_sec))
            self._dur_lbl.setStyleSheet("color: #6ba3b8; background: transparent; border: none;")
            self._seek_bar.set_progress(self._display_pos, st.duration_sec, st.can_seek, st.is_playing)

        self._prev_btn.setEnabled(bool(st.can_previous))
        self._play_btn.setEnabled(bool(st.can_play_pause))
        self._play_btn.set_kind("pause" if st.is_playing else "play", playing_glow=st.is_playing)
        self._play_btn.setToolTip("Pause" if st.is_playing else "Play")
        self._next_btn.setEnabled(bool(st.can_next))

        if st.volume is not None:
            self._vol_btn.setEnabled(True)
            is_muted = float(st.volume) <= 0.01
            self._muted = is_muted
            if not is_muted:
                self._saved_vol = float(st.volume)
            self._vol_btn.set_kind("muted" if is_muted else "vol")
            pct = int(round(float(st.volume) * 100))
            self._vol_btn.setToolTip(f"Volume: {pct}% (click to {'unmute' if is_muted else 'mute'}, scroll to adjust)")
        else:
            self._vol_btn.setEnabled(True)
            self._vol_btn.set_kind("muted" if self._muted else "vol")
            self._vol_btn.setToolTip("Mute / Unmute system audio")


_SHOW_BT_DEFAULT_PROMPT = "Describe what I'm showing you clearly and concisely."
_SHOW_BT_HOTKEY = "Ctrl+Shift+B"


class _EyeCamIcon(QWidget):
    """Crisp vector camera/eye icon painted with antialiasing."""

    def __init__(self, size: int = 16, color: str = "#00e5ff", parent=None):
        super().__init__(parent)
        self._size = size
        self._color = QColor(color)
        self.setFixedSize(size, size)

    def paintEvent(self, _):
        p = QPainter(self)
        if not p.isActive():
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        s = float(self._size)
        p.setPen(QPen(self._color, 1.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        p.setBrush(Qt.BrushStyle.NoBrush)
        # Eye outline
        eye = QPainterPath()
        eye.moveTo(1.5, s / 2.0)
        eye.quadTo(s / 2.0, 1.8, s - 1.5, s / 2.0)
        eye.quadTo(s / 2.0, s - 1.8, 1.5, s / 2.0)
        p.drawPath(eye)
        # Lens ring + pupil
        p.drawEllipse(QPointF(s / 2.0, s / 2.0), s * 0.19, s * 0.19)
        p.setBrush(QBrush(self._color))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(QPointF(s / 2.0, s / 2.0), s * 0.08, s * 0.08)
        p.end()


class _PillToggle(QPushButton):
    """Compact sleek ON/OFF pill toggle matching BT-7274's dark-cyan theme."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setCheckable(True)
        self.setFixedSize(38, 20)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFlat(True)
        self.setStyleSheet("QPushButton { background: transparent; border: none; }")

    def paintEvent(self, _):
        p = QPainter(self)
        if not p.isActive():
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        on = self.isChecked()
        rect = QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)
        if on:
            p.setBrush(QBrush(QColor(0, 255, 136, 48)))
            p.setPen(QPen(QColor("#00ff88"), 1.2))
            knob_col = QColor("#00ff88")
            kx = self.width() - 16.0
        else:
            p.setBrush(QBrush(QColor(4, 22, 36, 220)))
            p.setPen(QPen(QColor(0, 229, 255, 70), 1.0))
            knob_col = QColor("#6ba3b8")
            kx = 3.5
        p.drawRoundedRect(rect, 9.5, 9.5)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(knob_col))
        p.drawEllipse(QRectF(kx, 3.5, 13.0, 13.0))
        p.end()


class ShowBTPreviewDialog(QWidget):
    """Compact dark-cyan confirmation overlay for a single Show BT webcam snapshot."""

    send_requested = pyqtSignal(bytes, str, str)  # (jpg_bytes, mime, prompt)
    cancelled = pyqtSignal()

    def __init__(self, jpg_bytes: bytes, parent=None):
        super().__init__(parent)
        self._jpg_bytes = jpg_bytes
        self.setObjectName("ShowBTOverlay")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet("""
            QWidget#ShowBTOverlay {
                background: #020d18;
                border: 1px solid rgba(0, 229, 255, 0.55);
                border-radius: 10px;
            }
        """)
        self.setFixedSize(296, 304)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(8)

        hdr = QHBoxLayout()
        hdr.setSpacing(6)
        hdr.addWidget(_EyeCamIcon(15, "#00e5ff"))
        t = QLabel("SHOW BT — SNAPSHOT")
        t.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        t.setStyleSheet("color: #00e5ff; background: transparent; border: none; letter-spacing: 0.8px;")
        hdr.addWidget(t)
        src_badge = QLabel("WEBCAM")
        src_badge.setFont(QFont("Courier New", 6, QFont.Weight.Bold))
        src_badge.setFixedHeight(16)
        src_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        src_badge.setStyleSheet("""
            QLabel {
                color: #00ff88;
                background: rgba(0, 255, 136, 0.14);
                border: 1px solid rgba(0, 255, 136, 0.48);
                border-radius: 3px;
                padding: 0 4px;
            }
        """)
        hdr.addWidget(src_badge)
        hdr.addStretch()
        x_btn = QPushButton("✕")
        x_btn.setFixedSize(20, 20)
        x_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        x_btn.setStyleSheet("QPushButton { background: transparent; color: #6ba3b8; border: none; font-weight: bold; } QPushButton:hover { color: #ff6b81; }")
        x_btn.clicked.connect(self._on_cancel)
        hdr.addWidget(x_btn)
        lay.addLayout(hdr)

        img_lbl = QLabel()
        img_lbl.setFixedSize(272, 172)
        img_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        img_lbl.setStyleSheet("background: #01070e; border: 1px solid rgba(0, 229, 255, 0.28); border-radius: 6px;")
        img = QImage()
        if img.loadFromData(jpg_bytes) and not img.isNull():
            pix = QPixmap.fromImage(img).scaled(
                270, 170,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            img_lbl.setPixmap(pix)
        else:
            img_lbl.setText("Preview unavailable")
        lay.addWidget(img_lbl)

        self._prompt_in = QLineEdit()
        self._prompt_in.setPlaceholderText(_SHOW_BT_DEFAULT_PROMPT)
        self._prompt_in.setFixedHeight(28)
        self._prompt_in.setFont(QFont("Segoe UI", 8))
        self._prompt_in.setStyleSheet("""
            QLineEdit {
                background: #010a14; color: #e0f7fc;
                border: 1px solid rgba(0, 229, 255, 0.35); border-radius: 5px;
                padding: 2px 8px;
            }
            QLineEdit:focus { border: 1px solid #00e5ff; }
        """)
        self._prompt_in.returnPressed.connect(self._on_send)
        lay.addWidget(self._prompt_in)

        note = QLabel("Un-mirrored IRL webcam · camera released · Enter to send")
        note.setFont(QFont("Segoe UI", 6))
        note.setStyleSheet("color: #5a8fa8; background: transparent; border: none;")
        lay.addWidget(note)

        btns = QHBoxLayout()
        btns.setSpacing(6)
        cancel_btn = QPushButton("CANCEL")
        cancel_btn.setFixedHeight(28)
        cancel_btn.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        cancel_btn.setStyleSheet("""
            QPushButton { background: transparent; color: #88c0d0; border: 1px solid rgba(0, 229, 255, 0.28); border-radius: 5px; }
            QPushButton:hover { background: rgba(255, 255, 255, 0.05); color: #ffffff; }
        """)
        cancel_btn.clicked.connect(self._on_cancel)
        btns.addWidget(cancel_btn, 1)

        send_btn = QPushButton("SEND TO BT")
        send_btn.setFixedHeight(28)
        send_btn.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        send_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        send_btn.setStyleSheet("""
            QPushButton { background: rgba(0, 229, 255, 0.20); color: #ffffff; border: 1px solid #00e5ff; border-radius: 5px; }
            QPushButton:hover { background: rgba(0, 229, 255, 0.34); }
        """)
        send_btn.clicked.connect(self._on_send)
        btns.addWidget(send_btn, 2)
        lay.addLayout(btns)

    def focus_input(self) -> None:
        self._prompt_in.setFocus(Qt.FocusReason.ShortcutFocusReason)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self._on_cancel()
            return
        super().keyPressEvent(event)

    def _on_send(self) -> None:
        prompt = self._prompt_in.text().strip() or _SHOW_BT_DEFAULT_PROMPT
        self.send_requested.emit(self._jpg_bytes, "image/jpeg", prompt)
        self.hide()
        self.deleteLater()

    def _on_cancel(self) -> None:
        self.cancelled.emit()
        self.hide()
        self.deleteLater()


class _LiveHudIcon(QWidget):
    """Crisp vector video/radar icon painted with antialiasing."""

    def __init__(self, size: int = 15, color: str = "#00e5ff", parent=None):
        super().__init__(parent)
        self._size = size
        self._color = QColor(color)
        self.setFixedSize(size, size)

    def paintEvent(self, _):
        p = QPainter(self)
        if not p.isActive():
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        s = float(self._size)
        p.setPen(QPen(self._color, 1.35, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(QRectF(1.2, s * 0.24, s * 0.62, s * 0.52), 2.0, 2.0)
        lens = QPainterPath()
        lens.moveTo(s * 0.74, s * 0.40)
        lens.lineTo(s - 1.2, s * 0.25)
        lens.lineTo(s - 1.2, s * 0.75)
        lens.lineTo(s * 0.74, s * 0.60)
        lens.closeSubpath()
        p.drawPath(lens)
        p.end()


class VisionControlsCard(QWidget):
    """Compact dark-cyan VISION CONTROLS card placed directly below the Media Player."""

    show_bt_clicked = pyqtSignal()
    live_hud_clicked = pyqtSignal()
    auto_pause_toggled = pyqtSignal(bool)
    pilot_lock_toggled = pyqtSignal(bool)
    _status_sig = pyqtSignal(str)
    _live_hud_sig = pyqtSignal(str, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("VisionControlsCard")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet("""
            QWidget#VisionControlsCard {
                background: #020d18;
                border: 1px solid rgba(0, 229, 255, 0.36);
                border-radius: 8px;
            }
        """)
        self.setFixedHeight(178)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 7, 8, 7)
        lay.setSpacing(6)

        # Header
        hdr = QHBoxLayout()
        hdr.setContentsMargins(0, 0, 0, 0)
        hdr.setSpacing(5)
        hdr.addWidget(_EyeCamIcon(13, "#00e5ff"))
        h_lbl = QLabel("VISION CONTROLS")
        h_lbl.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        h_lbl.setStyleSheet("color: #00e5ff; background: transparent; border: none; letter-spacing: 0.7px;")
        hdr.addWidget(h_lbl)
        hdr.addStretch()
        lay.addLayout(hdr)

        # LIVE HUD toggle button (top of Vision Controls)
        self._live_hud_btn = QPushButton()
        self._live_hud_btn.setFixedHeight(30)
        self._live_hud_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._live_hud_btn.setToolTip("Open / close mirrored Live Camera HUD (shares camera with Gestures, Auto-Pause & Show BT)")
        self._live_hud_btn.setStyleSheet("""
            QPushButton {
                background: rgba(4, 22, 36, 190);
                border: 1px solid rgba(0, 229, 255, 0.32);
                border-radius: 6px;
            }
            QPushButton:hover {
                background: rgba(0, 229, 255, 0.16);
                border-color: #00e5ff;
            }
            QPushButton:pressed {
                background: rgba(0, 255, 136, 0.20);
                border-color: #00ff88;
            }
        """)
        lh_lay = QHBoxLayout(self._live_hud_btn)
        lh_lay.setContentsMargins(8, 0, 6, 0)
        lh_lay.setSpacing(6)
        lh_icon = _LiveHudIcon(15, "#88c0d0")
        lh_icon.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        lh_lay.addWidget(lh_icon)
        lh_txt = QLabel("LIVE HUD")
        lh_txt.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        lh_txt.setStyleSheet("color: #cceff8; background: transparent; border: none; letter-spacing: 0.6px;")
        lh_txt.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        lh_lay.addWidget(lh_txt)
        lh_lay.addStretch()
        self._live_hud_pill = QLabel("OFF")
        self._live_hud_pill.setFont(QFont("Courier New", 6, QFont.Weight.Bold))
        self._live_hud_pill.setFixedHeight(18)
        self._live_hud_pill.setMinimumWidth(36)
        self._live_hud_pill.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._live_hud_pill.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        lh_lay.addWidget(self._live_hud_pill, 0, Qt.AlignmentFlag.AlignVCenter)
        self._live_hud_btn.clicked.connect(self.live_hud_clicked.emit)
        lay.addWidget(self._live_hud_btn)

        # Prominent SHOW BT button + hotkey pill (middle)
        self._show_btn = QPushButton()
        self._show_btn.setFixedHeight(32)
        self._show_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._show_btn.setToolTip(f"Snap 1 un-mirrored IRL webcam frame to show BT ({_SHOW_BT_HOTKEY})")
        self._show_btn.setStyleSheet("""
            QPushButton {
                background: rgba(0, 229, 255, 0.14);
                border: 1px solid rgba(0, 229, 255, 0.50);
                border-radius: 6px;
            }
            QPushButton:hover {
                background: rgba(0, 229, 255, 0.25);
                border-color: #00e5ff;
            }
            QPushButton:pressed {
                background: rgba(0, 255, 136, 0.22);
                border-color: #00ff88;
            }
            QPushButton:disabled {
                background: rgba(4, 22, 36, 180);
                border-color: rgba(0, 229, 255, 0.18);
            }
        """)
        sb_lay = QHBoxLayout(self._show_btn)
        sb_lay.setContentsMargins(8, 0, 6, 0)
        sb_lay.setSpacing(6)
        sb_lay.addWidget(_EyeCamIcon(15, "#ffffff"))
        sb_txt = QLabel("SHOW BT")
        sb_txt.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        sb_txt.setStyleSheet("color: #ffffff; background: transparent; border: none; letter-spacing: 0.6px;")
        self._show_btn_txt = sb_txt
        sb_lay.addWidget(sb_txt)
        sb_lay.addStretch()
        hk_pill = QLabel("^⇧B")
        hk_pill.setFont(QFont("Courier New", 6, QFont.Weight.Bold))
        hk_pill.setStyleSheet("""
            QLabel {
                color: #00e5ff;
                background: rgba(1, 10, 20, 200);
                border: 1px solid rgba(0, 229, 255, 0.35);
                border-radius: 4px;
                padding: 1px 4px;
            }
        """)
        hk_pill.setFixedHeight(18)
        hk_pill.setAlignment(Qt.AlignmentFlag.AlignCenter)
        hk_pill.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        sb_txt.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        sb_lay.addWidget(hk_pill, 0, Qt.AlignmentFlag.AlignVCenter)
        self._show_btn.clicked.connect(self.show_bt_clicked.emit)
        lay.addWidget(self._show_btn)

        # AUTO-PAUSE toggle row
        ap_row = QHBoxLayout()
        ap_row.setContentsMargins(1, 0, 0, 0)
        ap_row.setSpacing(6)

        ap_txt_col = QWidget()
        ap_txt_col.setMinimumWidth(0)
        ap_txt_col.setStyleSheet("background: transparent; border: none;")
        at_lay = QVBoxLayout(ap_txt_col)
        at_lay.setContentsMargins(0, 0, 0, 0)
        at_lay.setSpacing(0)

        ap_title = QLabel("AUTO-PAUSE")
        ap_title.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        ap_title.setStyleSheet("color: #cceff8; background: transparent; border: none;")
        at_lay.addWidget(ap_title)

        self._ap_status = _ElidedLabel("OFF", color="#5a8fa8", font=QFont("Segoe UI", 6, QFont.Weight.Bold), height=13)
        at_lay.addWidget(self._ap_status)
        ap_row.addWidget(ap_txt_col, 1)

        self._ap_toggle = _PillToggle()
        self._ap_toggle.setToolTip("Auto-pause playing media when you step away (~15s debounce)")
        self._ap_toggle.toggled.connect(self.auto_pause_toggled.emit)
        ap_row.addWidget(self._ap_toggle, 0, Qt.AlignmentFlag.AlignVCenter)
        lay.addLayout(ap_row)

        # PILOT LOCK toggle row
        pl_row = QHBoxLayout()
        pl_row.setContentsMargins(1, 0, 0, 0)
        pl_row.setSpacing(6)

        pl_txt_col = QWidget()
        pl_txt_col.setMinimumWidth(0)
        pl_txt_col.setStyleSheet("background: transparent; border: none;")
        pt_lay = QVBoxLayout(pl_txt_col)
        pt_lay.setContentsMargins(0, 0, 0, 0)
        pt_lay.setSpacing(0)

        pl_title = QLabel("PILOT LOCK")
        pl_title.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        pl_title.setStyleSheet("color: #cceff8; background: transparent; border: none;")
        pt_lay.addWidget(pl_title)

        self._pl_status = QLabel("ON")
        self._pl_status.setFont(QFont("Segoe UI", 6, QFont.Weight.Bold))
        self._pl_status.setStyleSheet("color: #00ff88; background: transparent; border: none;")
        pt_lay.addWidget(self._pl_status)
        pl_row.addWidget(pl_txt_col, 1)

        self._pl_toggle = _PillToggle()
        self._pl_toggle.setToolTip(
            "Pilot Lock: only the first locked face can use hand gestures.\n"
            "Turn off to let any hand control gestures."
        )
        self._pl_toggle.setChecked(True)
        self._pl_toggle.toggled.connect(self._on_pilot_lock_toggle)
        pl_row.addWidget(self._pl_toggle, 0, Qt.AlignmentFlag.AlignVCenter)
        lay.addLayout(pl_row)

        self._status_sig.connect(self._apply_status)
        self._live_hud_sig.connect(self._apply_live_hud_state)
        self._apply_live_hud_state("OFF", "")

    def set_busy(self, busy: bool, label: str = "") -> None:
        self._show_btn.setEnabled(not busy)
        if hasattr(self, "_show_btn_txt"):
            self._show_btn_txt.setText(label if label else ("CAPTURING..." if busy else "SHOW BT"))

    def set_show_bt_status(self, label: str) -> None:
        if hasattr(self, "_show_btn_txt"):
            self._show_btn_txt.setText(label or "SHOW BT")

    def _on_pilot_lock_toggle(self, checked: bool) -> None:
        self._apply_pilot_lock_label(bool(checked))
        self.pilot_lock_toggled.emit(bool(checked))

    def _apply_pilot_lock_label(self, enabled: bool) -> None:
        if enabled:
            self._pl_status.setText("ON")
            self._pl_status.setStyleSheet("color: #00ff88; background: transparent; border: none;")
        else:
            self._pl_status.setText("OFF")
            self._pl_status.setStyleSheet("color: #5a8fa8; background: transparent; border: none;")

    def set_pilot_lock_state(self, enabled: bool, emit: bool = False) -> None:
        """Update the Pilot Lock toggle without feedback loops."""
        enabled = bool(enabled)
        self._pl_toggle.blockSignals(True)
        self._pl_toggle.setChecked(enabled)
        self._pl_toggle.blockSignals(False)
        self._apply_pilot_lock_label(enabled)
        if emit:
            self.pilot_lock_toggled.emit(enabled)

    def pilot_lock_enabled(self) -> bool:
        return bool(self._pl_toggle.isChecked())

    def set_live_hud_state(self, state: str, tooltip: str = "") -> None:
        self._live_hud_sig.emit(state or "OFF", tooltip or "")

    def _apply_live_hud_state(self, state: str, tooltip: str) -> None:
        up = (state or "OFF").upper()
        if up == "ON":
            self._live_hud_pill.setText("ON")
            self._live_hud_pill.setStyleSheet("""
                QLabel {
                    color: #00ff88;
                    background: rgba(0, 255, 136, 0.16);
                    border: 1px solid #00ff88;
                    border-radius: 4px;
                    padding: 1px 5px;
                }
            """)
            self._live_hud_btn.setStyleSheet("""
                QPushButton {
                    background: rgba(0, 255, 136, 0.12);
                    border: 1px solid rgba(0, 255, 136, 0.65);
                    border-radius: 6px;
                }
                QPushButton:hover { background: rgba(0, 255, 136, 0.22); border-color: #00ff88; }
            """)
        elif up == "NO CAM":
            self._live_hud_pill.setText("NO CAM")
            self._live_hud_pill.setStyleSheet("""
                QLabel {
                    color: #ff6b81;
                    background: rgba(255, 77, 109, 0.18);
                    border: 1px solid rgba(255, 107, 129, 0.70);
                    border-radius: 4px;
                    padding: 1px 5px;
                }
            """)
            self._live_hud_btn.setStyleSheet("""
                QPushButton {
                    background: rgba(45, 12, 18, 190);
                    border: 1px solid rgba(255, 107, 129, 0.55);
                    border-radius: 6px;
                }
                QPushButton:hover { background: rgba(65, 16, 24, 210); border-color: #ff6b81; }
            """)
        else:
            self._live_hud_pill.setText("OFF")
            self._live_hud_pill.setStyleSheet("""
                QLabel {
                    color: #6ba3b8;
                    background: rgba(1, 10, 20, 200);
                    border: 1px solid rgba(0, 229, 255, 0.28);
                    border-radius: 4px;
                    padding: 1px 5px;
                }
            """)
            self._live_hud_btn.setStyleSheet("""
                QPushButton {
                    background: rgba(4, 22, 36, 190);
                    border: 1px solid rgba(0, 229, 255, 0.32);
                    border-radius: 6px;
                }
                QPushButton:hover { background: rgba(0, 229, 255, 0.16); border-color: #00e5ff; }
            """)
        if tooltip:
            self._live_hud_btn.setToolTip(tooltip)
        else:
            self._live_hud_btn.setToolTip("Open / close mirrored Live Camera HUD (shares camera with Gestures, Auto-Pause & Show BT)")

    def set_busy(self, busy: bool) -> None:
        self._show_btn.setEnabled(not busy)

    def set_status(self, text: str) -> None:
        self._status_sig.emit(text or "OFF")

    def _apply_status(self, text: str) -> None:
        up = (text or "OFF").upper()
        if "AWAY" in up:
            col = "#ffaa00"
        elif "PRESENT" in up or "WATCHING" in up:
            col = "#00ff88"
        elif "NO CAMERA" in up or "ERR" in up:
            col = "#ff6b81"
        else:
            col = "#5a8fa8"
        self._ap_status.set_text(text or "OFF", color=col, tooltip=text or "OFF")
        if up in ("OFF", "NO CAMERA") and self._ap_toggle.isChecked():
            self._ap_toggle.blockSignals(True)
            self._ap_toggle.setChecked(False)
            self._ap_toggle.blockSignals(False)



# ── Authentic Titanfall SRS Geometric Triangle-Chevron Emblem (Transparent Vector) ──
SRS_EMBLEM_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 256 256" width="256" height="256" fill="none">
  <defs>
    <linearGradient id="srsBlade" x1="28" y1="26" x2="228" y2="218" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#e8fcff"/>
      <stop offset="32%" stop-color="#00e5ff"/>
      <stop offset="100%" stop-color="#009bb3"/>
    </linearGradient>
    <linearGradient id="srsChevron" x1="128" y1="86" x2="128" y2="218" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#ffffff"/>
      <stop offset="55%" stop-color="#8bf3ff"/>
      <stop offset="100%" stop-color="#00d8f5"/>
    </linearGradient>
    <linearGradient id="srsBar" x1="60" y1="196" x2="196" y2="216" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#00bcd4"/>
      <stop offset="50%" stop-color="#00e5ff"/>
      <stop offset="100%" stop-color="#009bb3"/>
    </linearGradient>
  </defs>
  <polygon points="108,34 10,218 16,218 114,34" fill="#00e5ff" fill-opacity="0.78"/>
  <polygon points="148,34 246,218 240,218 142,34" fill="#00e5ff" fill-opacity="0.78"/>
  <polygon points="118,24 125,24 125,84 53,218 24,218" fill="url(#srsBlade)"/>
  <polygon points="138,24 131,24 131,84 203,218 232,218" fill="url(#srsBlade)"/>
  <polygon points="73,196 116,196 105,218 61,218" fill="url(#srsBar)"/>
  <polygon points="183,196 140,196 151,218 195,218" fill="url(#srsBar)"/>
  <polygon points="128,100 172,182 150,182 128,140 106,182 84,182" fill="url(#srsChevron)"/>
  <polygon points="128,156 141,182 115,182" fill="#ffffff" fill-opacity="0.96"/>
  <polygon points="128,192 138,207 128,218 118,207" fill="#e8fcff" fill-opacity="0.94"/>
</svg>"""

_SRS_SVG_RENDERER = None
_SRS_SVG_CHECKED = False


def _get_srs_svg_renderer():
    global _SRS_SVG_RENDERER, _SRS_SVG_CHECKED
    if not _SRS_SVG_CHECKED:
        _SRS_SVG_CHECKED = True
        try:
            from PyQt6.QtCore import QByteArray
            from PyQt6.QtSvg import QSvgRenderer
            r = QSvgRenderer(QByteArray(SRS_EMBLEM_SVG.encode("utf-8")))
            if r.isValid():
                _SRS_SVG_RENDERER = r
        except Exception:
            _SRS_SVG_RENDERER = None
    return _SRS_SVG_RENDERER


def _render_srs_emblem(p: QPainter, rect: QRectF) -> None:
    """Render the strictly transparent Titanfall SRS geometric triangle-chevron emblem."""
    renderer = _get_srs_svg_renderer()
    if renderer is not None:
        renderer.render(p, rect)
        return
    # Pure QPainter vector fallback matching SRS_EMBLEM_SVG exactly (zero QtSvg dependency)
    from PyQt6.QtGui import QPolygonF
    sx = rect.width() / 256.0
    sy = rect.height() / 256.0
    ox, oy = rect.x(), rect.y()

    def poly(pts):
        return QPolygonF([QPointF(ox + x * sx, oy + y * sy) for x, y in pts])

    p.save()
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.setPen(Qt.PenStyle.NoPen)

    g_blade = QLinearGradient(ox + 28 * sx, oy + 26 * sy, ox + 228 * sx, oy + 218 * sy)
    g_blade.setColorAt(0.0, QColor("#e8fcff"))
    g_blade.setColorAt(0.32, QColor("#00e5ff"))
    g_blade.setColorAt(1.0, QColor("#009bb3"))

    g_chev = QLinearGradient(ox + 128 * sx, oy + 86 * sy, ox + 128 * sx, oy + 218 * sy)
    g_chev.setColorAt(0.0, QColor("#ffffff"))
    g_chev.setColorAt(0.55, QColor("#8bf3ff"))
    g_chev.setColorAt(1.0, QColor("#00d8f5"))

    g_bar = QLinearGradient(ox + 60 * sx, oy + 196 * sy, ox + 196 * sx, oy + 216 * sy)
    g_bar.setColorAt(0.0, QColor("#00bcd4"))
    g_bar.setColorAt(0.5, QColor("#00e5ff"))
    g_bar.setColorAt(1.0, QColor("#009bb3"))

    p.setBrush(QBrush(QColor(0, 229, 255, 199)))
    p.drawPolygon(poly([(108, 34), (10, 218), (16, 218), (114, 34)]))
    p.drawPolygon(poly([(148, 34), (246, 218), (240, 218), (142, 34)]))

    p.setBrush(QBrush(g_blade))
    p.drawPolygon(poly([(118, 24), (125, 24), (125, 84), (53, 218), (24, 218)]))
    p.drawPolygon(poly([(138, 24), (131, 24), (131, 84), (203, 218), (232, 218)]))

    p.setBrush(QBrush(g_bar))
    p.drawPolygon(poly([(73, 196), (116, 196), (105, 218), (61, 218)]))
    p.drawPolygon(poly([(183, 196), (140, 196), (151, 218), (195, 218)]))

    p.setBrush(QBrush(g_chev))
    p.drawPolygon(poly([(128, 100), (172, 182), (150, 182), (128, 140), (106, 182), (84, 182)]))

    p.setBrush(QBrush(QColor(255, 255, 255, 245)))
    p.drawPolygon(poly([(128, 156), (141, 182), (115, 182)]))

    p.setBrush(QBrush(QColor(232, 252, 255, 240)))
    p.drawPolygon(poly([(128, 192), (138, 207), (128, 218), (118, 207)]))
    p.restore()


class _SrsEmblemWidget(QWidget):
    """Crisp vector SRS triangle-chevron emblem with strictly transparent background."""

    def __init__(self, size: int = 22, parent=None):
        super().__init__(parent)
        self._size = int(size)
        self.setFixedSize(self._size, self._size)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setStyleSheet("background: transparent; border: none;")

    def paintEvent(self, _):
        p = QPainter(self)
        if not p.isActive():
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        s = float(min(self.width(), self.height()))
        _render_srs_emblem(p, QRectF(0.0, 0.0, s, s))
        p.end()


class CustomTitleBar(QWidget):
    def __init__(self, title="SRS // BT-7274 — ONLINE", parent=None):
        super().__init__(parent)
        self.setFixedHeight(30)
        self.setStyleSheet("background: #01070e; border-bottom: 1px solid #0c2434;")
        self._parent = parent
        self._dragging = False
        self._drag_pos = None

        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 0, 10, 0)
        lay.setSpacing(8)

        srs_emblem = _SrsEmblemWidget(22)
        lay.addWidget(srs_emblem)

        t_lbl = QLabel(title)
        t_lbl.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        t_lbl.setStyleSheet("color: #ffffff; background: transparent; letter-spacing: 1px;")
        lay.addWidget(t_lbl)
        lay.addStretch()

        b_css = "QPushButton { background: transparent; color: #88c0d0; border: none; font-size: 13px; font-weight: bold; width: 28px; height: 22px; } QPushButton:hover { background: #12344a; color: #00e5ff; }"
        self.min_btn = QPushButton("—")
        self.min_btn.setStyleSheet(b_css)
        self.min_btn.clicked.connect(lambda: parent.showMinimized() if parent else None)
        lay.addWidget(self.min_btn)

        self.max_btn = QPushButton("□")
        self.max_btn.setStyleSheet(b_css)
        self.max_btn.clicked.connect(self._toggle_max)
        lay.addWidget(self.max_btn)

        c_css = "QPushButton { background: transparent; color: #ff6b6b; border: none; font-size: 13px; font-weight: bold; width: 28px; height: 22px; } QPushButton:hover { background: #991b1b; color: #ffffff; }"
        self.close_btn = QPushButton("✕")
        self.close_btn.setStyleSheet(c_css)
        self.close_btn.clicked.connect(lambda: parent.close() if parent else None)
        lay.addWidget(self.close_btn)

    def _toggle_max(self):
        if not self._parent: return
        if self._parent.isMaximized():
            self._parent.showNormal()
        else:
            self._parent.showMaximized()

    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton and self._parent:
            self._dragging = True
            self._drag_pos = e.globalPosition().toPoint() - self._parent.frameGeometry().topLeft()
            e.accept()

    def mouseMoveEvent(self, e):
        if self._dragging and self._parent and self._drag_pos:
            self._parent.move(e.globalPosition().toPoint() - self._drag_pos)
            e.accept()

    def mouseReleaseEvent(self, e):
        self._dragging = False
        e.accept()

    def mouseDoubleClickEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            self._toggle_max()
            e.accept()


class FooterBracket(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(160, 16)
        self.setStyleSheet("background: transparent;")

    def paintEvent(self, _):
        p = QPainter(self)
        if not p.isActive():
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        W, H = self.width(), self.height()
        pen = QPen(qcol("#144460"), 1.5)
        p.setPen(pen)
        p.drawLine(QPointF(4, 2), QPointF(20, H - 4))
        p.drawLine(QPointF(20, H - 4), QPointF(W - 20, H - 4))
        p.drawLine(QPointF(W - 20, H - 4), QPointF(W - 4, 2))

        p.setPen(QPen(qcol("#00e5ff"), 2.2))
        p.drawLine(QPointF(W / 2.0 - 26, H - 4), QPointF(W / 2.0 + 26, H - 4))
        p.end()


class MetricBar(QWidget):

    def __init__(self, label: str, color: str = C.PRI, parent=None):
        super().__init__(parent)
        self._label = label
        self._color = color
        self._value = 0.0       # 0–100
        self._text  = "--"
        self.setFixedHeight(30)
        self.setMinimumWidth(80)

    def set_value(self, pct: float, text: str):
        v = max(0.0, min(100.0, pct))
        if v == self._value and text == self._text:
            return          # unchanged — skip the repaint
        self._value = v
        self._text  = text
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        if not p.isActive():
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        W, H = self.width(), self.height()

        p.setBrush(QBrush(qcol(C.PANEL2)))
        p.setPen(QPen(qcol(C.BORDER_A), 1))
        p.drawRoundedRect(QRectF(1, 1, W - 2, H - 2), 4, 4)

        bar_h   = 3
        bar_y   = H - bar_h - 4
        bar_w   = W - 12
        bar_x   = 6
        fill_w  = int(bar_w * self._value / 100)

        p.setBrush(QBrush(qcol(C.BAR_BG)))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawRoundedRect(QRectF(bar_x, bar_y, bar_w, bar_h), 2, 2)

        if self._value > 85:
            bar_col = qcol(C.RED)
        elif self._value > 65:
            bar_col = qcol(C.ACC)
        else:
            bar_col = qcol(self._color)

        if fill_w > 0:
            p.setBrush(QBrush(bar_col))
            p.drawRoundedRect(QRectF(bar_x, bar_y, fill_w, bar_h), 2, 2)

        p.setFont(QFont("Courier New", 7, QFont.Weight.Bold))
        p.setPen(QPen(qcol(C.TEXT_DIM), 1))
        p.drawText(QRectF(8, 2, 50, 14), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, self._label)

        p.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        p.setPen(QPen(bar_col if self._text != "--" else qcol(C.TEXT_DIM), 1))
        p.drawText(QRectF(0, 1, W - 6, 16), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, self._text)

        p.end()

class LogWidget(QTextEdit):
    _sig = pyqtSignal(str)
    _stream_start_sig = pyqtSignal(str, int)
    _stream_chunk_sig = pyqtSignal(str, int)
    _stream_end_sig   = pyqtSignal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setReadOnly(True)
        # Cap scrollback so an hours-long session can't grow the document
        # without bound — keeps memory flat and every insert cheap. Oldest
        # lines drop off the top automatically.
        self.document().setMaximumBlockCount(600)
        self.setFont(QFont("Courier New", 9))
        self.setStyleSheet(f"""
            QTextEdit {{
                background: {C.PANEL};
                color: {C.TEXT};
                border: 1px solid {C.BORDER};
                border-radius: 4px;
                padding: 6px;
                selection-background-color: {C.PRI_GHO};
            }}
            QScrollBar:vertical {{
                background: {C.BG};
                width: 8px;
                border: none;
            }}
            QScrollBar::handle:vertical {{
                background: {C.BORDER_B};
                border-radius: 4px;
                min-height: 20px;
            }}
        """)
        self._queue: list[str] = []
        self._typing  = False
        self._streaming_active = False
        self._stream_seq = 0
        self._active_stream_id = 0
        self._text    = ""
        self._pos     = 0
        self._tag     = "sys"
        self._ai_name_lc = "bt"       # updated when assistant name changes
        self._tmr = QTimer(self)
        self._tmr.timeout.connect(self._step)
        self._sig.connect(self._enqueue)
        self._stream_start_sig.connect(self._on_stream_start)
        self._stream_chunk_sig.connect(self._on_stream_chunk)
        self._stream_end_sig.connect(self._on_stream_end)

    def start_stream(self, prefix: str = "BT-7274: ", stream_id: int | None = None) -> int:
        if stream_id is None:
            self._stream_seq += 1
            sid = self._stream_seq
        else:
            sid = int(stream_id)
            if sid > self._stream_seq:
                self._stream_seq = sid
        self._stream_start_sig.emit(prefix, sid)
        return sid

    def append_stream_chunk(self, chunk: str, stream_id: int | None = None):
        if chunk:
            sid = self._stream_seq if stream_id is None else int(stream_id)
            self._stream_chunk_sig.emit(chunk, sid)

    def end_stream(self, stream_id: int | None = None):
        sid = self._stream_seq if stream_id is None else int(stream_id)
        self._stream_end_sig.emit(sid)

    def _on_stream_start(self, prefix: str, stream_id: int):
        # Ignore stale starts superseded by a newer stream ID.
        if stream_id < self._active_stream_id:
            return
        if self._typing:
            self._tmr.stop()
            cur = self.textCursor()
            cur.movePosition(cur.MoveOperation.End)
            cur.insertText(self._text[self._pos:] + "\n")
            self.setTextCursor(cur)
            self._typing = False
        elif self._streaming_active:
            cur = self.textCursor()
            cur.movePosition(cur.MoveOperation.End)
            cur.insertText("\n")
            self.setTextCursor(cur)
        self._active_stream_id = stream_id
        self._streaming_active = True
        cur = self.textCursor()
        cur.movePosition(cur.MoveOperation.End)
        fmt = cur.charFormat()
        fmt.setForeground(QBrush(qcol(C.PRI)))
        cur.insertText(prefix, fmt)
        self.setTextCursor(cur)
        self.ensureCursorVisible()

    def _on_stream_chunk(self, chunk: str, stream_id: int):
        if not self._streaming_active or stream_id != self._active_stream_id:
            return
        cur = self.textCursor()
        cur.movePosition(cur.MoveOperation.End)
        fmt = cur.charFormat()
        fmt.setForeground(QBrush(qcol(C.PRI)))
        cur.insertText(chunk, fmt)
        self.setTextCursor(cur)
        self.ensureCursorVisible()

    def _on_stream_end(self, stream_id: int):
        if self._streaming_active and stream_id == self._active_stream_id:
            self._streaming_active = False
            cur = self.textCursor()
            cur.movePosition(cur.MoveOperation.End)
            cur.insertText("\n")
            self.setTextCursor(cur)
            self.ensureCursorVisible()
            if not self._typing and self._queue:
                QTimer.singleShot(20, self._next)

    def append_log(self, text: str):
        self._sig.emit(text)

    def _enqueue(self, text: str):
        self._queue.append(text)
        if not self._typing and not self._streaming_active:
            self._next()

    def _next(self):
        if not self._queue:
            self._typing = False
            return
        self._typing = True
        self._text   = self._queue.pop(0)
        self._pos    = 0
        tl = self._text.lower()
        _ai_pfx = f"{self._ai_name_lc}:"
        if   tl.startswith("you:"):                                                    self._tag = "you"
        elif tl.startswith(_ai_pfx) or tl.startswith("bt:") or tl.startswith("bt:"): self._tag = "ai"
        elif tl.startswith("file:"):                             self._tag = "file"
        elif "err" in tl:                                        self._tag = "err"
        else:                                                    self._tag = "sys"
        self._tmr.start(6)

    def _step(self):
        if self._pos < len(self._text):
            ch  = self._text[self._pos]
            cur = self.textCursor()
            fmt = cur.charFormat()
            col = {
                "you":  qcol(C.WHITE),
                "ai":   qcol(C.PRI),
                "err":  qcol(C.RED),
                "file": qcol(C.GREEN),
                # SYS lines are the bulk of the log. Amber fought the cyan HUD
                # and, being a fixed status colour rather than a hue-linked one,
                # stayed amber even after the accent picker retinted everything
                # else. TEXT_MED follows the theme and drops the contrast to a
                # level you can read past.
                "sys":  qcol(C.TEXT_MED),
            }.get(self._tag, qcol(C.TEXT))
            fmt.setForeground(QBrush(col))
            cur.movePosition(cur.MoveOperation.End)
            cur.insertText(ch, fmt)
            self.setTextCursor(cur)
            self.ensureCursorVisible()
            self._pos += 1
        else:
            self._tmr.stop()
            cur = self.textCursor()
            cur.movePosition(cur.MoveOperation.End)
            cur.insertText("\n")
            self.setTextCursor(cur)
            self.ensureCursorVisible()
            QTimer.singleShot(20, self._next)

_FILE_ICONS = {
    "image":   ("🖼", "#00d4ff"), "video":   ("🎬", "#ff6b00"),
    "audio":   ("🎵", "#cc44ff"), "pdf":     ("📄", "#ff4444"),
    "word":    ("📝", "#4488ff"), "excel":   ("📊", "#44bb44"),
    "code":    ("💻", "#ffcc00"), "archive": ("📦", "#ff8844"),
    "pptx":    ("📊", "#ff6622"), "text":    ("📃", "#aaaaaa"),
    "data":    ("🔧", "#88ddff"), "unknown": ("📎", "#888888"),
}
_EXT_TO_CAT = {
    **dict.fromkeys(["jpg","jpeg","png","gif","webp","bmp","tiff","svg","ico"], "image"),
    **dict.fromkeys(["mp4","avi","mov","mkv","wmv","flv","webm","m4v"],         "video"),
    **dict.fromkeys(["mp3","wav","ogg","m4a","aac","flac","wma","opus"],        "audio"),
    **dict.fromkeys(["pdf"],                                                     "pdf"),
    **dict.fromkeys(["doc","docx"],                                              "word"),
    **dict.fromkeys(["xls","xlsx","ods"],                                        "excel"),
    **dict.fromkeys(["ppt","pptx"],                                              "pptx"),
    **dict.fromkeys(["py","js","ts","jsx","tsx","html","css","java","c","cpp",
                     "cs","go","rs","rb","php","swift","kt","sh","sql","lua"],   "code"),
    **dict.fromkeys(["zip","rar","tar","gz","7z","bz2","xz"],                   "archive"),
    **dict.fromkeys(["txt","md","rst","log"],                                    "text"),
    **dict.fromkeys(["csv","tsv","json","xml"],                                  "data"),
}

def _file_category(path: Path) -> str:
    return _EXT_TO_CAT.get(path.suffix.lower().lstrip("."), "unknown")

def _fmt_size(size: int) -> str:
    if   size < 1024:    return f"{size} B"
    elif size < 1024**2: return f"{size/1024:.1f} KB"
    elif size < 1024**3: return f"{size/1024**2:.1f} MB"
    else:                return f"{size/1024**3:.1f} GB"


class FileDropZone(QWidget):
    file_selected = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(70)
        self._current_file: str | None = None
        self._hovering  = False
        self._drag_over = False
        self._dash_offset = 0.0
        self._anim_tmr = QTimer(self)
        self._anim_tmr.timeout.connect(self._animate)
        self._anim_tmr.start(40)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self._canvas = _DropCanvas(self)
        layout.addWidget(self._canvas)

    def _animate(self):
        # The marching-ants dashed border is only meaningful while the user is
        # hovering or dragging a file over the zone. When idle, skip the repaint
        # entirely instead of redrawing the whole zone 25×/s forever — that idle
        # repaint held the GIL and stole time from the audio/response threads.
        if not (self._hovering or self._drag_over):
            return
        self._dash_offset = (self._dash_offset + 0.8) % 20
        self._canvas.update()

    def dragEnterEvent(self, e: QDragEnterEvent):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()
            self._drag_over = True; self._canvas.update()

    def dragLeaveEvent(self, e):
        self._drag_over = False; self._canvas.update()

    def dropEvent(self, e: QDropEvent):
        self._drag_over = False
        urls = e.mimeData().urls()
        if urls:
            path = urls[0].toLocalFile()
            if Path(path).is_file():
                self._set_file(path)
        self._canvas.update()

    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            self._browse()

    def enterEvent(self, e):
        self._hovering = True; self._canvas.update()

    def leaveEvent(self, e):
        self._hovering = False; self._canvas.update()

    def current_file(self) -> str | None:
        return self._current_file

    def clear_file(self):
        self._current_file = None; self._canvas.update()

    def _browse(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select a file for BT-7274", str(Path.home()),
            "All Files (*.*);;"
            "Images (*.jpg *.jpeg *.png *.gif *.webp *.bmp *.svg);;"
            "Documents (*.pdf *.docx *.txt *.md *.pptx);;"
            "Data (*.csv *.xlsx *.json *.xml);;"
            "Code (*.py *.js *.ts *.html *.css *.java *.cpp *.go);;"
            "Audio (*.mp3 *.wav *.ogg *.m4a *.aac *.flac);;"
            "Video (*.mp4 *.avi *.mov *.mkv *.wmv *.webm);;"
            "Archives (*.zip *.rar *.tar *.gz *.7z)",
        )
        if path:
            self._set_file(path)

    def _set_file(self, path: str):
        self._current_file = path
        self._canvas.update()
        self.file_selected.emit(path)


class _DropCanvas(QWidget):
    def __init__(self, zone: FileDropZone):
        super().__init__(zone)
        self._z = zone

    def paintEvent(self, _):
        p = QPainter(self)
        if not p.isActive():
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        z    = self._z
        W, H = self.width(), self.height()
        pad  = 6
        rect = QRectF(pad, pad, W - pad * 2, H - pad * 2)

        bg_col = qcol("#001a24" if z._drag_over else ("#001218" if z._hovering else C.PANEL))
        p.setBrush(QBrush(bg_col)); p.setPen(Qt.PenStyle.NoPen)
        p.drawRoundedRect(rect, 6, 6)

        if z._current_file:   border_col = qcol(C.GREEN, 200)
        elif z._drag_over:    border_col = qcol(C.PRI, 230)
        elif z._hovering:     border_col = qcol(C.BORDER_B, 200)
        else:                 border_col = qcol(C.BORDER, 160)

        pen = QPen(border_col, 1.5, Qt.PenStyle.DashLine)
        pen.setDashOffset(z._dash_offset)
        p.setPen(pen); p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(rect, 6, 6)

        if z._current_file:   self._paint_file(p, W, H)
        elif z._drag_over:    self._paint_drag_over(p, W, H)
        else:                 self._paint_idle(p, W, H, z._hovering)

        p.end()

    def _paint_idle(self, p, W, H, hover):
        cx, cy = W / 2.0, H / 2.0
        p.save()
        p.setPen(QPen(qcol(C.PRI if hover else C.PRI_DIM), 1.6))
        p.setBrush(Qt.BrushStyle.NoBrush)
        cp = QPainterPath()
        ccx, ccy = cx, cy - 12
        cp.moveTo(ccx - 9, ccy + 5)
        cp.arcTo(QRectF(ccx - 14, ccy - 2, 9, 9), 210, -180)
        cp.arcTo(QRectF(ccx - 9, ccy - 8, 12, 12), 160, -170)
        cp.arcTo(QRectF(ccx + 1, ccy - 4, 10, 10), 130, -170)
        cp.lineTo(ccx - 9, ccy + 5)
        p.drawPath(cp)
        p.drawLine(QPointF(ccx, ccy + 5), QPointF(ccx, ccy - 2))
        p.drawLine(QPointF(ccx - 3.5, ccy + 1.5), QPointF(ccx, ccy - 2))
        p.drawLine(QPointF(ccx + 3.5, ccy + 1.5), QPointF(ccx, ccy - 2))
        p.restore()

        p.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        p.setPen(QPen(qcol(C.WHITE if hover else "#e0f7fc"), 1))
        p.drawText(QRectF(0, cy + 1, W, 14), Qt.AlignmentFlag.AlignCenter,
                   "Drop file here or click to browse")

        p.setFont(QFont("Segoe UI", 6))
        p.setPen(QPen(qcol(C.TEXT_MED), 1))
        p.drawText(QRectF(0, cy + 15, W, 12), Qt.AlignmentFlag.AlignCenter,
                   "Images • Audio • Video • Docs • Code")

    def _paint_drag_over(self, p, W, H):
        cx, cy = W / 2.0, H / 2.0
        p.setFont(QFont("Segoe UI Emoji", 16) if _OS == "Windows" else QFont("Segoe UI", 16))
        p.setPen(QPen(qcol(C.PRI), 1))
        p.drawText(QRectF(0, cy - 22, W, 24), Qt.AlignmentFlag.AlignCenter, "⬇")
        p.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        p.setPen(QPen(qcol(C.PRI), 1))
        p.drawText(QRectF(0, cy + 4, W, 14), Qt.AlignmentFlag.AlignCenter, "Release to load")

    def _paint_file(self, p, W, H):
        path = Path(self._z._current_file)
        cat  = _file_category(path)
        icon, icon_col = _FILE_ICONS.get(cat, _FILE_ICONS["unknown"])
        size_str = _fmt_size(path.stat().st_size)
        ext_str  = path.suffix.upper().lstrip(".") or "FILE"

        block_x, block_w = 10, 50
        p.setFont(QFont("Segoe UI Emoji", 16) if _OS == "Windows" else QFont("Arial", 16))
        p.setPen(QPen(qcol(icon_col), 1))
        p.drawText(QRectF(block_x, 0, block_w, H), Qt.AlignmentFlag.AlignCenter, icon)

        tx = block_x + block_w + 6
        tw = W - tx - 38

        p.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        p.setPen(QPen(qcol(C.WHITE), 1))
        name = path.name if len(path.name) <= 34 else path.name[:31] + "..."
        p.drawText(QRectF(tx, H * 0.12, tw, 16),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, name)

        p.setFont(QFont("Courier New", 7))
        p.setPen(QPen(qcol(C.TEXT_DIM), 1))
        p.drawText(QRectF(tx, H * 0.12 + 16, tw, 14),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   f"{ext_str}  ·  {size_str}")

        p.setFont(QFont("Courier New", 6))
        p.setPen(QPen(qcol("#1e5c6a"), 1))
        par = str(path.parent)
        if len(par) > 42: par = "…" + par[-41:]
        p.drawText(QRectF(tx, H * 0.18 + 34, tw, 12),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, par)

        p.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        p.setPen(QPen(qcol(C.RED, 180), 1))
        p.drawText(QRectF(W - 34, 0, 28, H), Qt.AlignmentFlag.AlignCenter, "✕")

    def mousePressEvent(self, e):
        z = self._z
        if z._current_file and e.pos().x() > self.width() - 34:
            z.clear_file()
        else:
            z.mousePressEvent(e)


class _CameraPreview(QWidget):
    """Floating overlay that briefly shows what the camera captured."""

    _W, _H = 244, 188

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            _CameraPreview {{
                background: rgba(0, 6, 10, 242);
                border: 1px solid {C.PRI};
                border-radius: 6px;
            }}
        """)
        self.setFixedWidth(self._W)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 5, 6, 6)
        lay.setSpacing(4)

        hdr = QHBoxLayout()
        title = QLabel("◈  VISUAL INPUT")
        title.setFont(QFont("Courier New", 7, QFont.Weight.Bold))
        title.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        hdr.addWidget(title)
        hdr.addStretch()
        close_btn = QPushButton("✕")
        close_btn.setFixedSize(16, 16)
        close_btn.setFont(QFont("Courier New", 8))
        close_btn.setStyleSheet(
            f"color: {C.TEXT_DIM}; background: transparent; border: none;"
        )
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.clicked.connect(self.hide)
        hdr.addWidget(close_btn)
        lay.addLayout(hdr)

        self._img_lbl = QLabel()
        self._img_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._img_lbl.setStyleSheet("background: transparent;")
        lay.addWidget(self._img_lbl)

        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.hide)

        self.hide()

    def show_frame(self, img_bytes: bytes) -> None:
        px = QPixmap()
        px.loadFromData(img_bytes)
        if not px.isNull():
            max_w = self._W - 12
            scaled = px.scaled(
                max_w, 160,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            self._img_lbl.setPixmap(scaled)
            self._img_lbl.setFixedSize(scaled.width(), scaled.height())
            self.adjustSize()
        self.show()
        self.raise_()
        self._timer.start(6_000)   # auto-dismiss after 6 s


class WebcamPIPOverlay(QWidget):
    """
    Tactical Titanfall 2 PIP & Live Gesture Action HUD Overlay.
    Floats at the top center of the screen, staying on top of ALL windows across the desktop,
    providing real-time optical hand tracking telemetry and live action badges.
    """
    _W, _H = 260, 225

    def __init__(self, parent=None):
        super().__init__(None)  # Top-level floating window that stays on top across all apps
        self.setWindowTitle("BT_GESTURE_OVERLAY")
        self.setObjectName("WebcamPIPOverlay")
        self.setWindowFlags(
            Qt.WindowType.Window |
            Qt.WindowType.FramelessWindowHint |
            Qt.WindowType.WindowStaysOnTopHint |
            Qt.WindowType.Tool
        )
        if sys.platform != "win32":
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_AlwaysStackOnTop, True)
        self.setWindowOpacity(0.80)
        self.setStyleSheet(f"""
            WebcamPIPOverlay {{
                background: rgba(4, 10, 18, 175);
                border: 1px solid rgba(0, 229, 255, 0.55);
                border-radius: 8px;
            }}
        """)
        self.setFixedSize(self._W, self._H)
        self._user_dragged = False
        self._drag_pos = None
        self._wda_hwnd = 0

        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 5, 6, 6)
        lay.setSpacing(4)

        # Header bar
        hdr = QHBoxLayout()
        hdr.setContentsMargins(0, 0, 0, 0)
        hdr.setSpacing(4)

        self.on_closed = None

        dot = QLabel("●")
        dot.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        dot.setStyleSheet("color: #00ff88; background: transparent;")
        hdr.addWidget(dot)

        title = QLabel("PILOT OPTIC // GESTURE HUD  ⋮⋮")
        title.setFont(QFont("Courier New", 7, QFont.Weight.Bold))
        title.setStyleSheet(f"color: {C.PRI}; background: transparent; letter-spacing: 1px;")
        title.setToolTip("Click and drag anywhere to move. Mouse wheel to adjust opacity.")
        hdr.addWidget(title)
        hdr.addStretch()

        close_btn = QPushButton("✕")
        close_btn.setFixedSize(16, 16)
        close_btn.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        close_btn.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent; border: none;")
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.clicked.connect(self._on_close_clicked)
        hdr.addWidget(close_btn)
        lay.addLayout(hdr)

        # Live Action & Gesture Status Badge (Always visible on top of all windows)
        self._action_lbl = QLabel("AI: [ GESTURE MONITOR ACTIVE ]")
        self._action_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._action_lbl.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        self._action_lbl.setStyleSheet("""
            QLabel {
                background: rgba(0, 24, 38, 140);
                border: 1px solid rgba(0, 229, 255, 0.50);
                border-radius: 3px;
                color: #00e5ff;
                padding: 2px 4px;
                letter-spacing: 0.5px;
            }
        """)
        self._action_lbl.setFixedHeight(22)
        lay.addWidget(self._action_lbl)

        # Video feed label (semi-transparent backdrop for hand landmarks & video)
        self._feed_lbl = QLabel()
        self._feed_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._feed_lbl.setStyleSheet("background: rgba(0, 8, 16, 80); border: 1px solid rgba(0, 229, 255, 0.25); border-radius: 4px;")
        self._feed_lbl.setFixedSize(self._W - 12, self._H - 60)
        lay.addWidget(self._feed_lbl)

        # Make every part of the overlay draggable with size-all cursor
        self.setCursor(Qt.CursorShape.SizeAllCursor)
        for w in (self._feed_lbl, self._action_lbl, title, dot):
            w.mousePressEvent = self.mousePressEvent
            w.mouseMoveEvent = self.mouseMoveEvent
            w.mouseReleaseEvent = self.mouseReleaseEvent
            w.setCursor(Qt.CursorShape.SizeAllCursor)

        self.hide()

    def show_feedback(self, text: str) -> None:
        """Update live tactical gesture action text with bright visual flash."""
        self._action_lbl.setText(text)
        if any(k in text for k in ("GESTURE:", "CLICK", "TAB", "PLAY", "NEXT", "PREV", "VOL", "HOLD")):
            self._action_lbl.setStyleSheet("""
                QLabel {
                    background: rgba(45, 32, 0, 180);
                    border: 1px solid #ffcc00;
                    border-radius: 3px;
                    color: #ffcc00;
                    padding: 2px 4px;
                    letter-spacing: 0.5px;
                    font-weight: bold;
                }
            """)
            QTimer.singleShot(2600, self._reset_action_style)
        else:
            self._reset_action_style()

    def _reset_action_style(self) -> None:
        self._action_lbl.setStyleSheet("""
            QLabel {
                background: rgba(0, 24, 38, 140);
                border: 1px solid rgba(0, 229, 255, 0.50);
                border-radius: 3px;
                color: #00e5ff;
                padding: 2px 4px;
                letter-spacing: 0.5px;
            }
        """)

    def _apply_capture_exclusion(self, force: bool = False) -> None:
        if sys.platform != "win32" or not self.isVisible():
            return
        try:
            hwnd = int(self.winId())
        except Exception:
            return
        if not hwnd or (not force and hwnd == getattr(self, "_wda_hwnd", 0)):
            return
        try:
            from core.platform import get_platform_adapter
            if get_platform_adapter().set_window_exclude_from_capture(hwnd, True):
                self._wda_hwnd = hwnd
        except Exception:
            pass

    def _ensure_kwin_top_rule(self, x: int, y: int) -> None:
        """On KDE Plasma 6 Wayland, pin BT_GESTURE_OVERLAY startup position at top-center, always above all windows, ~20% transparent."""
        if sys.platform != "linux":
            return
        if os.environ.get("XDG_SESSION_TYPE", "").lower() != "wayland":
            return
        try:
            import configparser
            import shutil
            if not shutil.which("qdbus6"):
                return
            cfg_p = Path.home() / ".config" / "kwinrulesrc"
            cfg = configparser.RawConfigParser()
            cfg.optionxform = str
            if cfg_p.exists():
                cfg.read(str(cfg_p), encoding="utf-8")
            sec = "bt-7274-live-hud"
            if not cfg.has_section("General"):
                cfg.add_section("General")
            rules_raw = cfg.get("General", "rules", fallback="").strip()
            rules = [r.strip() for r in rules_raw.split(",") if r.strip()]
            if sec not in rules:
                rules.append(sec)
                cfg.set("General", "rules", ",".join(rules))
                cfg.set("General", "count", str(len(rules)))
            if not cfg.has_section(sec):
                cfg.add_section(sec)
            desired = {
                "Description": "BT-7274 Live HUD (Top-Center, Always On Top, 20% Transparent)",
                "title": "BT_GESTURE_OVERLAY",
                "titlematch": "1",
                "types": "1",
                "above": "true",
                "aboverule": "2",
                "position": f"{int(x)},{int(y)}",
                "positionrule": "3",
                "noborder": "true",
                "noborderrule": "2",
                "skiptaskbar": "true",
                "skiptaskbarrule": "2",
                "skippager": "true",
                "skippagerrule": "2",
                "skipswitcher": "true",
                "skipswitcherrule": "2",
                "acceptfocus": "false",
                "acceptfocusrule": "2",
                "opacityactive": "80",
                "opacityactiverule": "2",
                "opacityinactive": "80",
                "opacityinactiverule": "2",
            }
            changed = False
            for k, v in desired.items():
                if cfg.get(sec, k, fallback=None) != v:
                    cfg.set(sec, k, v)
                    changed = True
            if changed:
                cfg_p.parent.mkdir(parents=True, exist_ok=True)
                with open(cfg_p, "w", encoding="utf-8") as fh:
                    cfg.write(fh, space_around_delimiters=False)
                subprocess.run(
                    ["qdbus6", "org.kde.KWin", "/KWin", "reconfigure"],
                    capture_output=True,
                    timeout=0.35,
                )
        except Exception:
            pass

    def _apply_topmost_win32(self, x: int, y: int, w: int, h: int) -> None:
        if sys.platform != "win32" or not self.isVisible():
            return
        try:
            import ctypes
            hwnd = int(self.winId())
            if hwnd:
                # HWND_TOPMOST (-1), SWP_NOACTIVATE (0x0010)
                ctypes.windll.user32.SetWindowPos(hwnd, -1, int(x), int(y), int(w), int(h), 0x0010)
        except Exception:
            pass

    def showEvent(self, event):
        super().showEvent(event)
        self._apply_capture_exclusion(force=True)
        if sys.platform == "win32":
            geo = self.geometry()
            QTimer.singleShot(0, lambda: self._apply_capture_exclusion(force=False))
            QTimer.singleShot(0, lambda g=geo: self._apply_topmost_win32(g.x(), g.y(), g.width(), g.height()))

    _LIVE_HUD_MIN_INTERVAL = 1.0 / 22.0  # Cap Live HUD repaints at ~22 FPS (20-24 FPS thermal target)

    def _on_close_clicked(self):
        if callable(self.on_closed):
            self.on_closed()
        else:
            self.hide()

    def closeEvent(self, event):
        if callable(self.on_closed) and not getattr(self, "_suppress_close_cb", False):
            self._suppress_close_cb = True
            try:
                self.on_closed()
            finally:
                self._suppress_close_cb = False
        super().closeEvent(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self._on_close_clicked()
            event.accept()
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._user_dragged = True
            wh = self.windowHandle()
            if wh and hasattr(wh, "startSystemMove"):
                try:
                    if wh.startSystemMove():
                        event.accept()
                        return
                except Exception:
                    pass
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()

    def mouseMoveEvent(self, event):
        if event.buttons() == Qt.MouseButton.LeftButton and getattr(self, '_drag_pos', None) is not None:
            self.move(event.globalPosition().toPoint() - self._drag_pos)
            self._user_dragged = True
            event.accept()

    def mouseReleaseEvent(self, event):
        self._drag_pos = None
        event.accept()

    def wheelEvent(self, event):
        # Adjust transparency on mouse scroll (0.25 to 1.0)
        delta = event.angleDelta().y() / 1200.0
        new_op = max(0.25, min(1.0, self.windowOpacity() + delta))
        self.setWindowOpacity(new_op)
        event.accept()

    def update_frame(self, frame_bgr) -> None:
        """Render a BGR numpy frame into the feed label cleanly capped at ~22 FPS (zero stride/static bugs)."""
        try:
            if frame_bgr is None or not self.isVisible() or self.isMinimized():
                return
            now = time.monotonic()
            if (now - getattr(self, "_last_paint_ts", 0.0)) < self._LIVE_HUD_MIN_INTERVAL:
                return
            self._last_paint_ts = now
            import numpy as _np
            try:
                import cv2 as _cv2
            except Exception:
                _cv2 = None
            from core.camera_manager import normalize_bgr_frame
            norm = normalize_bgr_frame(frame_bgr, _cv2)
            if norm is None:
                return
            if _cv2 is not None:
                rgb = _cv2.cvtColor(norm, _cv2.COLOR_BGR2RGB)
            else:
                rgb = norm[:, :, ::-1]
            rgb = _np.ascontiguousarray(rgb, dtype=_np.uint8)
            h, w, ch = rgb.shape
            if ch != 3 or h <= 0 or w <= 0:
                return
            # Own bytes via .tobytes() + explicit w*3 stride so PyQt6 never reads stale/strided memory
            buf = rgb.tobytes()
            qimg = QImage(buf, w, h, w * 3, QImage.Format.Format_RGB888).copy()
            pix = QPixmap.fromImage(qimg).scaled(
                self._feed_lbl.width(),
                self._feed_lbl.height(),
                Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                Qt.TransformationMode.FastTransformation
            )
            self._feed_lbl.setPixmap(pix)
        except Exception as exc:
            print(f"[PiP] Frame render error: {exc}")

    def show_camera_status(self, message: str, is_error: bool = False) -> None:
        """Display camera lifecycle or actionable error state inside the PiP feed."""
        self.show_feedback(message[:42])
        if is_error:
            self._feed_lbl.clear()
            self._feed_lbl.setWordWrap(True)
            self._feed_lbl.setText(message)
            self._feed_lbl.setStyleSheet(
                "background: rgba(32, 6, 6, 180); border: 1px solid #ff5555; "
                "border-radius: 4px; color: #ff8888; padding: 6px; font-size: 9px;"
            )
        else:
            self._feed_lbl.setStyleSheet(
                "background: rgba(0, 8, 16, 80); border: 1px solid rgba(0, 229, 255, 0.25); "
                "border-radius: 4px;"
            )

    def update_pixmap(self, pix: QPixmap) -> None:
        try:
            scaled = pix.scaled(
                self._feed_lbl.width(),
                self._feed_lbl.height(),
                Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                Qt.TransformationMode.FastTransformation
            )
            self._feed_lbl.setPixmap(scaled)
        except Exception:
            pass


class SetupOverlay(QWidget):
    """Zero-friction first-launch onboarding wizard with local server discovery & connection test."""

    done = pyqtSignal(object)  # emits dict with provider/model/base_url/api_key/os_system/live_voice
    _scan_done_sig = pyqtSignal(object)
    _test_done_sig = pyqtSignal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            SetupOverlay {{
                background: rgba(1, 10, 18, 248);
                border: 1.5px solid {C.BORDER_A};
                border-radius: 8px;
            }}
        """)

        self._sel_os = {"darwin": "mac", "windows": "windows"}.get(_OS.lower(), "linux")
        self._scan_results: list[dict] = []

        from memory.config_manager import AI_PROVIDERS, PROVIDER_DEFAULTS, get_ai_config
        cur_ai = get_ai_config()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 16, 24, 16)
        layout.setSpacing(7)

        def _lbl(txt, font_size=9, bold=False, color=C.PRI,
                 align=Qt.AlignmentFlag.AlignCenter):
            w = QLabel(txt)
            w.setAlignment(align)
            w.setFont(QFont("Segoe UI", font_size,
                            QFont.Weight.Bold if bold else QFont.Weight.Normal))
            w.setStyleSheet(f"color: {color}; background: transparent;")
            return w

        layout.addWidget(_lbl("◈  BT-7274 NEURAL LINK ONBOARDING", 12, True))
        layout.addWidget(_lbl("Choose a local LLM or cloud provider — zero .env editing required.", 8, color=C.PRI_DIM))

        sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"background: {C.BORDER};"); sep.setFixedHeight(1)
        layout.addWidget(sep)

        # ── Local Server Discovery Bar ──
        scan_row = QHBoxLayout(); scan_row.setSpacing(6)
        self._scan_lbl = _lbl("Scanning local LLM servers (Ollama :11434, LM Studio :1234)...", 8,
                              color="#ffaa00", align=Qt.AlignmentFlag.AlignLeft)
        scan_row.addWidget(self._scan_lbl, 1)
        rescan_btn = QPushButton("↻ RESCAN LOCAL")
        rescan_btn.setFixedHeight(22)
        rescan_btn.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        rescan_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        rescan_btn.setStyleSheet(f"""
            QPushButton {{ background: #011320; color: {C.PRI}; border: 1px solid {C.BORDER_B}; border-radius: 3px; padding: 0 8px; }}
            QPushButton:hover {{ border-color: {C.PRI}; }}
        """)
        rescan_btn.clicked.connect(self._start_scan)
        scan_row.addWidget(rescan_btn)
        layout.addLayout(scan_row)

        self._local_chips_row = QHBoxLayout(); self._local_chips_row.setSpacing(6)
        layout.addLayout(self._local_chips_row)

        # ── Provider Selector ──
        layout.addWidget(_lbl("AI BACKEND PROVIDER", 8, True, C.TEXT_DIM, Qt.AlignmentFlag.AlignLeft))
        self._provider_combo = QComboBox()
        self._provider_combo.setFixedHeight(30)
        self._provider_combo.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
        self._provider_combo.setStyleSheet("""
            QComboBox { background: #010e1a; color: #ffffff; border: 1px solid #144460; border-radius: 4px; padding: 2px 8px; }
            QComboBox QAbstractItemView { background: #021220; color: #00e5ff; selection-background-color: #06304c; }
        """)
        for p_key in AI_PROVIDERS:
            meta = PROVIDER_DEFAULTS[p_key]
            self._provider_combo.addItem(meta["label"], p_key)
        layout.addWidget(self._provider_combo)

        # ── Model + Base URL ──
        mb_row = QHBoxLayout(); mb_row.setSpacing(8)
        m_col = QVBoxLayout(); m_col.setSpacing(2)
        m_col.addWidget(_lbl("MODEL", 7, True, C.TEXT_DIM, Qt.AlignmentFlag.AlignLeft))
        self._model_combo = QComboBox()
        self._model_combo.setEditable(True)
        self._model_combo.setFixedHeight(28)
        self._model_combo.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        self._model_combo.setStyleSheet("""
            QComboBox { background: #010e1a; color: #ffffff; border: 1px solid #144460; border-radius: 4px; padding: 2px 6px; }
            QComboBox QAbstractItemView { background: #021220; color: #00e5ff; }
        """)
        m_col.addWidget(self._model_combo)
        mb_row.addLayout(m_col, 1)

        u_col = QVBoxLayout(); u_col.setSpacing(2)
        u_col.addWidget(_lbl("BASE URL / ENDPOINT", 7, True, C.TEXT_DIM, Qt.AlignmentFlag.AlignLeft))
        self._url_input = QLineEdit()
        self._url_input.setFixedHeight(28)
        self._url_input.setFont(QFont("Segoe UI", 8))
        self._url_input.setStyleSheet(f"QLineEdit {{ background: #010e1a; color: {C.TEXT}; border: 1px solid {C.BORDER_B}; border-radius: 4px; padding: 2px 8px; }}")
        u_col.addWidget(self._url_input)
        mb_row.addLayout(u_col, 1)
        layout.addLayout(mb_row)

        # ── API Key + Test Connection ──
        key_hdr = QHBoxLayout(); key_hdr.setSpacing(6)
        self._key_title_lbl = _lbl("API KEY", 7, True, C.TEXT_DIM, Qt.AlignmentFlag.AlignLeft)
        key_hdr.addWidget(self._key_title_lbl)
        key_hdr.addStretch()
        self._studio_link = QLabel('<a href="https://aistudio.google.com/app/apikey" style="color: #00d4ff; text-decoration: none; font-weight: bold;">🔑 Get Gemini Key ↗</a>')
        self._studio_link.setFont(QFont("Segoe UI", 8))
        self._studio_link.setOpenExternalLinks(True)
        self._studio_link.setStyleSheet("background: transparent;")
        key_hdr.addWidget(self._studio_link)
        layout.addLayout(key_hdr)

        key_row = QHBoxLayout(); key_row.setSpacing(6)
        self._key_input = QLineEdit()
        self._key_input.setEchoMode(QLineEdit.EchoMode.Password)
        self._key_input.setPlaceholderText("Paste API key (optional for Ollama / LM Studio)")
        self._key_input.setFixedHeight(30)
        self._key_input.setStyleSheet(f"""
            QLineEdit {{ background: #010e1a; color: {C.TEXT}; border: 1px solid {C.BORDER_B}; border-radius: 4px; padding: 4px 8px; }}
            QLineEdit:focus {{ border: 1px solid {C.PRI}; }}
        """)
        key_row.addWidget(self._key_input, 1)

        self._test_btn = QPushButton("▸ TEST CONNECTION")
        self._test_btn.setFixedHeight(30)
        self._test_btn.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        self._test_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._test_btn.setStyleSheet(f"""
            QPushButton {{ background: rgba(0, 229, 255, 0.12); color: {C.PRI}; border: 1px solid {C.PRI}; border-radius: 4px; padding: 0 10px; }}
            QPushButton:hover {{ background: rgba(0, 229, 255, 0.25); }}
        """)
        self._test_btn.clicked.connect(self._run_test_connection)
        key_row.addWidget(self._test_btn)
        layout.addLayout(key_row)

        self._diag_lbl = _lbl("Local servers can run offline; cloud APIs require a key.", 8,
                              color=C.TEXT_DIM, align=Qt.AlignmentFlag.AlignLeft)
        self._diag_lbl.setWordWrap(True)
        layout.addWidget(self._diag_lbl)

        self._live_voice_chk = QCheckBox("Enable Gemini Live Bidirectional Audio (when using Gemini)")
        self._live_voice_chk.setChecked(bool(cur_ai.get("live_voice_enabled", True)))
        self._live_voice_chk.setFont(QFont("Segoe UI", 8))
        self._live_voice_chk.setStyleSheet(f"QCheckBox {{ color: {C.TEXT}; background: transparent; }}")
        layout.addWidget(self._live_voice_chk)

        # ── Submit ──
        det_label = {"windows": "Windows", "mac": "macOS", "linux": "Linux"}.get(self._sel_os, "Linux")
        layout.addWidget(_lbl(f"Host OS Detected: {det_label}  (100% Native Adapter Active)", 7,
                              color="#00ff88", align=Qt.AlignmentFlag.AlignLeft))

        init_btn = QPushButton("▸  INITIALISE BT-7274 SYSTEMS")
        init_btn.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
        init_btn.setFixedHeight(34)
        init_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        init_btn.setStyleSheet(f"""
            QPushButton {{ background: rgba(0, 255, 136, 0.14); color: #00ff88; border: 1.5px solid #00ff88; border-radius: 4px; letter-spacing: 1px; }}
            QPushButton:hover {{ background: rgba(0, 255, 136, 0.28); }}
        """)
        init_btn.clicked.connect(self._submit)
        layout.addWidget(init_btn)

        self._scan_done_sig.connect(self._on_scan_finished)
        self._test_done_sig.connect(self._on_test_finished)
        self._provider_combo.currentIndexChanged.connect(self._on_provider_changed)

        idx = self._provider_combo.findData(cur_ai.get("provider", "gemini"))
        if idx >= 0:
            self._provider_combo.setCurrentIndex(idx)
        self._on_provider_changed()
        if cur_ai.get("model"):
            self._model_combo.setCurrentText(cur_ai["model"])
        if cur_ai.get("base_url"):
            self._url_input.setText(cur_ai["base_url"])
        if cur_ai.get("api_key"):
            self._key_input.setText(cur_ai["api_key"])

        self._start_scan()

    def _on_provider_changed(self):
        from memory.config_manager import GEMINI_MODEL_PRESETS, PROVIDER_DEFAULTS, get_provider_api_key
        p = self._provider_combo.currentData() or "gemini"
        meta = PROVIDER_DEFAULTS.get(p, PROVIDER_DEFAULTS["gemini"])
        self._url_input.setText(meta.get("base_url", ""))
        self._model_combo.clear()
        if p == "gemini":
            for gm in GEMINI_MODEL_PRESETS:
                self._model_combo.addItem(gm)
            self._model_combo.setCurrentText(meta.get("model", ""))
        else:
            self._model_combo.addItem(meta.get("model", ""))
        for srv in self._scan_results:
            if srv.get("provider") == p and (srv.get("online") or srv.get("reachable")):
                for m in srv.get("models", []):
                    if self._model_combo.findText(m) < 0:
                        self._model_combo.addItem(m)
                if srv.get("models"):
                    self._model_combo.setCurrentText(srv["models"][0])
        needs_key = meta.get("needs_key", True)
        self._key_title_lbl.setText("API KEY (REQUIRED)" if needs_key else "API KEY (OPTIONAL FOR LOCAL)")
        self._studio_link.setVisible(p == "gemini")
        self._live_voice_chk.setVisible(p == "gemini")
        saved_key = get_provider_api_key(p)
        if saved_key:
            self._key_input.setText(saved_key)
        else:
            self._key_input.clear()

    def _start_scan(self):
        self._scan_lbl.setText("Scanning http://localhost:11434 & :1234 ...")
        def _worker():
            try:
                from core.ai_router import scan_local_llm_servers
                res = scan_local_llm_servers(timeout=0.8)
            except Exception:
                res = []
            self._scan_done_sig.emit(res)
        threading.Thread(target=_worker, daemon=True, name="bt-local-scan").start()

    def _on_scan_finished(self, results: list[dict]):
        self._scan_results = results or []
        while self._local_chips_row.count():
            item = self._local_chips_row.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        found = [r for r in self._scan_results if r.get("online") or r.get("reachable")]
        if not found:
            self._scan_lbl.setText("No local servers active (:11434 / :1234). Configure cloud or start Ollama/LM Studio.")
            self._scan_lbl.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
            return

        summary = " • ".join(f"{r.get('name', r.get('label', r['provider']))} ({len(r.get('models', []))} models)" for r in found)
        self._scan_lbl.setText(f"● Detected local LLMs: {summary}")
        self._scan_lbl.setStyleSheet("color: #00ff88; background: transparent;")

        for srv in found:
            prov = srv["provider"]
            models = srv.get("models") or [""]
            srv_lbl = srv.get("name") or srv.get("label") or prov
            btn = QPushButton(f"Use {srv_lbl}: {models[0] or 'ready'}")
            btn.setFixedHeight(24)
            btn.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setStyleSheet("QPushButton { background: rgba(0,255,136,0.12); color: #00ff88; border: 1px solid #00ff88; border-radius: 3px; padding: 0 8px; }")
            btn.clicked.connect(lambda _=False, s=srv: self._select_scanned(s))
            self._local_chips_row.addWidget(btn)

    def _select_scanned(self, srv: dict):
        idx = self._provider_combo.findData(srv["provider"])
        if idx >= 0:
            self._provider_combo.setCurrentIndex(idx)
        self._url_input.setText(srv.get("url") or srv.get("base_url") or "")
        self._model_combo.clear()
        for m in srv.get("models", []):
            self._model_combo.addItem(m)
        if srv.get("models"):
            self._model_combo.setCurrentText(srv["models"][0])
        srv_lbl = srv.get("name") or srv.get("label") or srv.get("provider", "local")
        self._diag_lbl.setText(f"● Selected {srv_lbl} ({srv.get('latency_ms', 0)} ms) — ready to test or initialise.")
        self._diag_lbl.setStyleSheet("color: #00ff88; background: transparent;")

    def _run_test_connection(self):
        from memory.config_manager import _clean_api_key, get_provider_api_key
        p = self._provider_combo.currentData() or "gemini"
        model = self._model_combo.currentText().strip()
        url = self._url_input.text().strip()
        key = _clean_api_key(self._key_input.text())
        if not key:
            key = get_provider_api_key(p)
        else:
            self._key_input.setText(key)
        self._test_btn.setEnabled(False)
        self._diag_lbl.setText("Testing connection...")
        self._diag_lbl.setStyleSheet("color: #ffaa00; background: transparent;")

        def _worker():
            from core.ai_router import test_provider_connection
            res = test_provider_connection(p, base_url=url, model=model, api_key=key, timeout=8.0)
            self._test_done_sig.emit(res)
        threading.Thread(target=_worker, daemon=True, name="bt-test-conn").start()

    def _on_test_finished(self, res):
        self._test_btn.setEnabled(True)
        if getattr(res, "ok", False):
            self._diag_lbl.setText(f"● {res.message}")
            self._diag_lbl.setStyleSheet("color: #00ff88; background: transparent;")
            for m in getattr(res, "models", [])[:15]:
                if self._model_combo.findText(m) < 0:
                    self._model_combo.addItem(m)
        else:
            msg = getattr(res, "diagnostic", "") or getattr(res, "message", "Connection failed.")
            self._diag_lbl.setText(f"✕ {msg}")
            self._diag_lbl.setStyleSheet("color: #ff4d6d; background: transparent;")

    def _submit(self):
        from memory.config_manager import PROVIDER_DEFAULTS, _clean_api_key, get_provider_api_key
        p = self._provider_combo.currentData() or "gemini"
        meta = PROVIDER_DEFAULTS.get(p, PROVIDER_DEFAULTS["gemini"])
        key = _clean_api_key(self._key_input.text()) or get_provider_api_key(p)
        model = self._model_combo.currentText().strip()
        url = self._url_input.text().strip() or meta.get("base_url", "")

        if meta.get("needs_key") and not key and not (p == "openai_compatible" and "localhost" in url):
            self._diag_lbl.setText("✕ Cloud provider requires an API key (or choose Ollama / LM Studio for offline).")
            self._diag_lbl.setStyleSheet("color: #ff4d6d; background: transparent;")
            self._key_input.setFocus()
            return

        self.done.emit({
            "provider": p,
            "model": model or meta.get("model", ""),
            "base_url": url,
            "api_key": key,
            "os_system": self._sel_os,
            "live_voice": bool(self._live_voice_chk.isChecked()),
        })


class HueWheel(QWidget):
    """
    Circular colour picker. The user drags the handle (small white circle)
    around the wheel to choose from ALL hues. The filled circle in the centre
    is a live preview of the selected colour.
    """

    hue_picked    = pyqtSignal(str)   # while dragging (live)
    hue_committed = pyqtSignal(str)   # when the handle is released

    _RING = 16   # ring thickness (px)

    def __init__(self, initial_hex: str = DEFAULT_UI_COLOR, parent=None):
        super().__init__(parent)
        self.setFixedSize(148, 148)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._hue  = 0.53
        self._drag = False
        self.set_color(initial_hex)

    # ── API ──────────────────────────────────────────────────────────────────
    def color(self) -> str:
        return QColor.fromHsvF(self._hue, 1.0, 1.0).name()

    def set_color(self, hex_str: str):
        c = QColor((hex_str or "").strip())
        if c.isValid() and c.hsvHueF() >= 0:
            self._hue = c.hsvHueF()
            self.update()

    # ── geometry helpers ─────────────────────────────────────────────────────
    def _ring_rect(self) -> QRectF:
        m = self._RING / 2 + 3
        return QRectF(self.rect()).adjusted(m, m, -m, -m)

    def _hue_from_pos(self, pos: QPointF) -> float:
        c  = QRectF(self.rect()).center()
        dx = pos.x() - c.x()
        dy = c.y() - pos.y()          # screen y goes down — flip to math axis
        ang = math.atan2(dy, dx)      # [-π, π], counter-clockwise
        return (ang / (2 * math.pi)) % 1.0

    # ── drawing ──────────────────────────────────────────────────────────────
    def paintEvent(self, _):
        p = QPainter(self)
        if not p.isActive():
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect   = self._ring_rect()
        center = rect.center()

        grad = QConicalGradient(center, 0)
        for i in range(0, 361, 20):
            grad.setColorAt(i / 360.0, QColor.fromHsvF((i % 360) / 360.0, 1.0, 1.0))
        p.setPen(QPen(QBrush(grad), self._RING))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(rect)

        # centre preview circle
        preview = QColor.fromHsvF(self._hue, 1.0, 1.0)
        inner   = rect.adjusted(30, 30, -30, -30)
        p.setPen(QPen(qcol(C.BORDER_B), 1))
        p.setBrush(QBrush(preview))
        p.drawEllipse(inner)

        # draggable handle
        r   = rect.width() / 2
        ang = self._hue * 2 * math.pi
        hx  = center.x() + r * math.cos(ang)
        hy  = center.y() - r * math.sin(ang)
        p.setPen(QPen(QColor("#00060a"), 2))
        p.setBrush(QBrush(QColor("#ffffff")))
        p.drawEllipse(QPointF(hx, hy), 7.5, 7.5)
        p.end()

    # ── fare ─────────────────────────────────────────────────────────────────
    def mousePressEvent(self, e):
        self._drag = True
        self._hue  = self._hue_from_pos(e.position())
        self.update()
        self.hue_picked.emit(self.color())

    def mouseMoveEvent(self, e):
        if self._drag:
            self._hue = self._hue_from_pos(e.position())
            self.update()
            self.hue_picked.emit(self.color())

    def mouseReleaseEvent(self, e):
        if self._drag:
            self._drag = False
            self.hue_committed.emit(self.color())


class CustomizeOverlay(QWidget):
    """Vanguard-Class Titan Cockpit HUD Settings Modal."""

    saved = pyqtSignal(str, str, str, str)   # assistant_name, user_name, ui_color, voice
    _ai_scan_sig = pyqtSignal(object)
    _ai_test_sig = pyqtSignal(object)
    _cam_list_sig = pyqtSignal(object)
    _OW, _OH = 660, 620

    def __init__(self, assistant_name="BT-7274", user_name="",
                 ui_color=DEFAULT_UI_COLOR, voice="", pip_enabled=False, gestures_enabled=False,
                 wake_enabled=False, ptt_enabled=False, autostart_enabled=False, brief_enabled=False,
                 parent=None):
        super().__init__(parent)
        self.setFixedSize(self._OW, self._OH)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet("""
            CustomizeOverlay {
                background: #010a14;
                border: 1.5px solid #00e5ff;
                border-radius: 8px;
            }
        """)

        # Callbacks
        self.on_preview = None
        self.on_pip_toggled = None
        self.on_gesture_toggled = None
        self.on_camera_changed = None
        self.on_audio_devices = None
        self.on_camera_dialog = None
        self.on_memory = None
        self.on_plugins = None
        self.on_plugin_settings = None
        self.on_remote = None
        self.on_fullscreen = None
        self.on_shortcut = None
        self.on_autostart = None
        self.on_wake_toggle = None
        self.on_ptt_toggle = None
        self.on_brief_toggle = None
        self.on_backend_changed = None
        self.on_voice_output_toggled = None
        self.on_sound_cues_toggled = None
        self.on_hotkey_changed = None
        self.on_protocol_selected = None
        self.on_terminal_config_changed = None

        self._pip_enabled = pip_enabled
        self._gestures_enabled = gestures_enabled
        self._wake_enabled = wake_enabled
        self._ptt_enabled = ptt_enabled
        self._autostart_enabled = autostart_enabled
        self._brief_enabled = brief_enabled
        self._alive = True
        self._ai_scan_running = False
        self._cam_scan_running = False
        self._ai_scanned_once = False
        self._cam_loaded_once = False
        self._mem_loaded_once = False
        self._skills_loaded_once = False
        self.on_visibility_changed = None

        main_lay = QVBoxLayout(self)
        main_lay.setContentsMargins(18, 14, 18, 14)
        main_lay.setSpacing(10)

        # ── Header ────────────────────────────────────────────────────────────
        hdr = QHBoxLayout()
        hdr_info = QVBoxLayout()
        hdr_info.setSpacing(2)

        t_row = QHBoxLayout()
        t_row.setSpacing(6)
        gear_lbl = QLabel("⚙")
        gear_lbl.setFont(QFont("Segoe UI", 12))
        gear_lbl.setStyleSheet("color: #00e5ff; background: transparent;")
        t_row.addWidget(gear_lbl)

        title_lbl = QLabel("TITAN CONFIGURATION // VANGUARD-CLASS")
        title_lbl.setFont(QFont("Segoe UI", 11, QFont.Weight.Bold))
        title_lbl.setStyleSheet("color: #ffffff; background: transparent; letter-spacing: 1.5px;")
        t_row.addWidget(title_lbl)
        t_row.addStretch()
        hdr_info.addLayout(t_row)

        sub_lbl = QLabel("SRS PROTOCOL LINK // HARDWARE TELEMETRY")
        sub_lbl.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        sub_lbl.setStyleSheet("color: #ffaa00; background: transparent; letter-spacing: 1px;")
        hdr_info.addWidget(sub_lbl)
        hdr.addLayout(hdr_info)

        hdr.addStretch()
        close_btn = QPushButton("✕")
        close_btn.setFixedSize(26, 26)
        close_btn.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setStyleSheet("""
            QPushButton {
                background: #021220; color: #5a8fa8;
                border: 1px solid #144460; border-radius: 4px;
            }
            QPushButton:hover { color: #ff3366; border-color: #ff3366; background: rgba(255, 51, 102, 0.12); }
        """)
        close_btn.clicked.connect(self._cancel)
        hdr.addWidget(close_btn)
        main_lay.addLayout(hdr)

        sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
        sep.setFixedHeight(1)
        sep.setStyleSheet("background: #0d3046;")
        main_lay.addWidget(sep)

        # ── Tab Navigation Bar ────────────────────────────────────────────────
        tab_row = QHBoxLayout()
        tab_row.setSpacing(6)
        self._tab_btns: list[QPushButton] = []
        tabs_def = [
            ("◈ IDENTITY", 0),
            ("◈ AI BACKEND", 1),
            ("◈ VOICE && TTS", 2),
            ("◈ FOCUS && HOTKEY", 3),
            ("◈ SENSORS", 4),
            ("◈ SYSTEM", 5),
            ("◈ MEMORY", 6),
            ("◈ SKILLS", 7),
        ]
        for label, idx in tabs_def:
            tb = QPushButton(label)
            tb.setFixedHeight(28)
            tb.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
            tb.setCursor(Qt.CursorShape.PointingHandCursor)
            tb.clicked.connect(lambda _=False, i=idx: self._switch_tab(i))
            self._tab_btns.append(tb)
            tab_row.addWidget(tb)
        main_lay.addLayout(tab_row)

        # ── Stacked Tab Container (scrollable on smaller screens) ────────────
        self._stack = QStackedWidget()
        self._stack.setStyleSheet("background: transparent;")
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setStyleSheet("""
            QScrollArea { background: transparent; border: none; }
            QScrollBar:vertical { background: #010a14; width: 6px; border: none; }
            QScrollBar::handle:vertical { background: #144460; border-radius: 3px; min-height: 20px; }
        """)
        scroll.setWidget(self._stack)
        main_lay.addWidget(scroll, 1)

        # Build each tab
        self._build_tab_identity(assistant_name, user_name, ui_color)
        self._build_tab_ai_backend()
        self._build_tab_voice(voice)
        self._build_tab_protocols()
        self._build_tab_sensors()
        self._build_tab_subsystems()
        self._build_tab_memory()
        self._build_tab_skills()

        self._switch_tab(0)

        # ── Footer Action Bar ─────────────────────────────────────────────────
        sep2 = QFrame(); sep2.setFrameShape(QFrame.Shape.HLine)
        sep2.setFixedHeight(1)
        sep2.setStyleSheet("background: #0d3046;")
        main_lay.addWidget(sep2)

        bot_row = QHBoxLayout()
        stat_lbl = QLabel("● NEURAL LINK // READY")
        stat_lbl.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        stat_lbl.setStyleSheet("color: #00ff88; background: transparent; letter-spacing: 0.8px;")
        bot_row.addWidget(stat_lbl)
        bot_row.addStretch()

        apply_btn = QPushButton("▸  APPLY CONFIGURATION")
        apply_btn.setFixedSize(175, 32)
        apply_btn.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        apply_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        apply_btn.setStyleSheet("""
            QPushButton {
                background: rgba(0, 229, 255, 0.15); color: #00e5ff;
                border: 1.5px solid #00e5ff; border-radius: 4px;
                letter-spacing: 0.8px;
            }
            QPushButton:hover { background: #00e5ff; color: #000000; }
        """)
        apply_btn.clicked.connect(self._save)
        bot_row.addWidget(apply_btn)

        cancel_btn = QPushButton("CANCEL")
        cancel_btn.setFixedSize(85, 32)
        cancel_btn.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        cancel_btn.setStyleSheet("""
            QPushButton {
                background: #021220; color: #5a8fa8;
                border: 1px solid #144460; border-radius: 4px;
            }
            QPushButton:hover { color: #ffffff; border-color: #5a8fa8; }
        """)
        cancel_btn.clicked.connect(self._cancel)
        bot_row.addWidget(cancel_btn)
        main_lay.addLayout(bot_row)

    def paintEvent(self, e):
        super().paintEvent(e)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        W, H = self.width(), self.height()
        # High-tech HUD corner brackets
        p.setPen(QPen(QColor("#00e5ff"), 1.8))
        bl = 14
        # TL
        p.drawLine(QPointF(4, 4 + bl), QPointF(4, 4))
        p.drawLine(QPointF(4, 4), QPointF(4 + bl, 4))
        # TR
        p.drawLine(QPointF(W - 4 - bl, 4), QPointF(W - 4, 4))
        p.drawLine(QPointF(W - 4, 4), QPointF(W - 4, 4 + bl))
        # BL
        p.drawLine(QPointF(4, H - 4 - bl), QPointF(4, H - 4))
        p.drawLine(QPointF(4, H - 4), QPointF(4 + bl, H - 4))
        # BR
        p.drawLine(QPointF(W - 4 - bl, H - 4), QPointF(W - 4, H - 4))
        p.drawLine(QPointF(W - 4, H - 4), QPointF(W - 4, H - 4 - bl))
        p.end()

    def showEvent(self, e):
        super().showEvent(e)
        self._alive = True
        if callable(self.on_visibility_changed):
            try:
                self.on_visibility_changed(True)
            except Exception:
                pass

    def hideEvent(self, e):
        if callable(self.on_visibility_changed):
            try:
                self.on_visibility_changed(False)
            except Exception:
                pass
        super().hideEvent(e)

    def closeEvent(self, e):
        self._alive = False
        if callable(self.on_visibility_changed):
            try:
                self.on_visibility_changed(False)
            except Exception:
                pass
        super().closeEvent(e)

    def refresh_quick_state(
        self,
        *,
        pip_enabled: bool,
        gestures_enabled: bool,
        wake_enabled: bool,
        ptt_enabled: bool,
        autostart_enabled: bool,
        brief_enabled: bool,
    ) -> None:
        """Refresh lightweight toggle states when reusing the existing Settings overlay."""
        self._pip_enabled = pip_enabled
        self._gestures_enabled = gestures_enabled
        self._wake_enabled = wake_enabled
        self._ptt_enabled = ptt_enabled
        self._autostart_enabled = autostart_enabled
        self._brief_enabled = brief_enabled
        if hasattr(self, "_pip_chk"):
            self._pip_chk.setText("📷  FEED: " + ("ON" if pip_enabled else "OFF"))
            self._update_toggle_btn(self._pip_chk, pip_enabled)
        if hasattr(self, "_gesture_chk"):
            self._gesture_chk.setText("🖐  GESTURES: " + ("ON" if gestures_enabled else "OFF"))
            self._update_toggle_btn(self._gesture_chk, gestures_enabled)
        if hasattr(self, "_wake_chk"):
            self._wake_chk.setText("🎙  WAKE WORD: " + ("ON" if wake_enabled else "OFF"))
            self._update_toggle_btn(self._wake_chk, wake_enabled)
        if hasattr(self, "_ptt_chk"):
            self._ptt_chk.setText("🔘  PTT: " + ("ON" if ptt_enabled else "OFF"))
            self._update_toggle_btn(self._ptt_chk, ptt_enabled)
        if hasattr(self, "_brief_chk"):
            self._brief_chk.setText("☀  BRIEF: " + ("ON" if brief_enabled else "OFF"))
            self._update_toggle_btn(self._brief_chk, brief_enabled)
        if hasattr(self, "_auto_btn"):
            self._auto_btn.setText("◉  AUTO-START: " + ("ON" if autostart_enabled else "OFF"))
            self._update_toggle_btn(self._auto_btn, autostart_enabled)

    def _switch_tab(self, idx: int):
        self._stack.setCurrentIndex(idx)
        for i, btn in enumerate(self._tab_btns):
            if i == idx:
                btn.setStyleSheet("""
                    QPushButton {
                        background: rgba(0, 229, 255, 0.16); color: #00e5ff;
                        border: 1.5px solid #00e5ff; border-radius: 4px;
                        letter-spacing: 0.5px;
                    }
                """)
            else:
                btn.setStyleSheet("""
                    QPushButton {
                        background: #010a12; color: #5a8fa8;
                        border: 1px solid #0e283c; border-radius: 4px;
                        letter-spacing: 0.5px;
                    }
                    QPushButton:hover { color: #00e5ff; border-color: #00e5ff; background: rgba(0, 229, 255, 0.06); }
                """)
        # Lazy-load heavy tabs off the initial Settings open path.
        if idx == 1 and not self._ai_scanned_once:
            self._ai_start_scan(force=False)
        elif idx == 4 and not self._cam_loaded_once:
            self._populate_cam_combo(force=True, async_probe=True)
        elif idx == 6 and not self._mem_loaded_once:
            self._mem_loaded_once = True
            self._refresh_memory_list()
        elif idx == 7 and not self._skills_loaded_once:
            self._skills_loaded_once = True
            self._refresh_skills_list()

    def _lbl(self, txt, fs=8, bold=True, color="#5a8fa8", align=Qt.AlignmentFlag.AlignLeft):
        w = QLabel(txt)
        w.setAlignment(align)
        w.setFont(QFont("Segoe UI", fs, QFont.Weight.Bold if bold else QFont.Weight.DemiBold))
        w.setStyleSheet(f"color: {color}; background: transparent; letter-spacing: 0.5px;")
        return w

    def _input_style(self):
        return ("QLineEdit { background: #010e1a; color: #ffffff; "
                "border: 1px solid #144460; border-radius: 4px; padding: 4px 8px; font-weight: bold; font-family: 'Segoe UI'; font-size: 11px; } "
                "QLineEdit:focus { border: 1.5px solid #00e5ff; background: #021424; }")

    # ── TAB 1: IDENTITY & THEMES ──────────────────────────────────────────────
    def _build_tab_identity(self, assistant_name: str, user_name: str, ui_color: str):
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(4, 6, 4, 6)
        lay.setSpacing(8)

        # Names row
        names_row = QHBoxLayout()
        names_row.setSpacing(12)

        # Assistant name
        an_box = QVBoxLayout()
        an_box.setSpacing(3)
        an_box.addWidget(self._lbl("TITAN CHASSIS CALL SIGN", 8))
        self._name_input = QLineEdit(assistant_name)
        self._name_input.setFixedHeight(30)
        self._name_input.setStyleSheet(self._input_style())
        an_box.addWidget(self._name_input)
        names_row.addLayout(an_box)

        # Pilot name
        pn_box = QVBoxLayout()
        pn_box.setSpacing(3)
        pn_box.addWidget(self._lbl("PILOT CALL SIGN", 8))
        self._user_input = QLineEdit(user_name)
        self._user_input.setPlaceholderText("e.g. Jack Cooper / Sir")
        self._user_input.setFixedHeight(30)
        self._user_input.setStyleSheet(self._input_style())
        pn_box.addWidget(self._user_input)
        names_row.addLayout(pn_box)
        lay.addLayout(names_row)

        # Preset Themes
        lay.addWidget(self._lbl("HUD THEME OPTICAL PRESETS", 8))
        th_row = QHBoxLayout()
        th_row.setSpacing(6)
        presets = [
            ("🤖 BT-7274 (CYAN)", "#00e5ff"),
            ("🔴 ULTRON (RED)", "#ff1744"),
            ("🟢 MATRIX (GREEN)", "#00ff88"),
            ("🟠 VANGUARD (AMBER)", "#ffaa00"),
        ]
        for p_label, p_hex in presets:
            pb = QPushButton(p_label)
            pb.setFixedHeight(28)
            pb.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
            pb.setCursor(Qt.CursorShape.PointingHandCursor)
            pb.setStyleSheet(f"""
                QPushButton {{
                    background: #010e1a; color: {p_hex};
                    border: 1px solid {p_hex}66; border-radius: 4px;
                }}
                QPushButton:hover {{ background: {p_hex}22; border-color: {p_hex}; }}
            """)
            pb.clicked.connect(lambda _=False, hx=p_hex: self._set_color(hx))
            th_row.addWidget(pb)
        lay.addLayout(th_row)

        # Color Wheel & Custom Hex
        clr_hdr = QHBoxLayout()
        clr_hdr.addWidget(self._lbl("CUSTOM HUD ACCENT OPTICS", 8))
        clr_hdr.addStretch()
        df_btn = QPushButton("RESET DEFAULT")
        df_btn.setFixedSize(92, 20)
        df_btn.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        df_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        df_btn.setStyleSheet("""
            QPushButton {
                background: transparent; color: #5a8fa8;
                border: 1px solid #144460; border-radius: 3px;
            }
            QPushButton:hover { color: #00e5ff; border-color: #00e5ff; }
        """)
        df_btn.clicked.connect(lambda: self._set_color(DEFAULT_UI_COLOR))
        clr_hdr.addWidget(df_btn)
        lay.addLayout(clr_hdr)

        self._initial_color = (ui_color or DEFAULT_UI_COLOR).strip().lower()
        self._sel_color     = self._initial_color
        self._wheel = HueWheel(self._sel_color)
        wheel_row = QHBoxLayout()
        wheel_row.addStretch(); wheel_row.addWidget(self._wheel); wheel_row.addStretch()
        lay.addLayout(wheel_row)
        self._wheel.hue_picked.connect(self._on_wheel_pick)
        self._wheel.hue_committed.connect(self._on_wheel_commit)

        self._hex_input = QLineEdit(self._sel_color)
        self._hex_input.setPlaceholderText("#00e5ff   (custom hex code)")
        self._hex_input.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
        self._hex_input.setFixedHeight(28)
        self._hex_input.setStyleSheet(self._input_style())
        self._hex_input.textEdited.connect(self._on_hex_edited)
        lay.addWidget(self._hex_input)

        lay.addStretch()
        self._stack.addWidget(page)

    # ── TAB 2: AI BACKEND ROUTER ─────────────────────────────────────────────
    def _build_tab_ai_backend(self):
        from memory.config_manager import AI_PROVIDERS, PROVIDER_DEFAULTS, get_ai_config
        cur_ai = get_ai_config()
        self._orig_ai_cfg = dict(cur_ai)
        self._ai_scan_results: list[dict] = []

        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(4, 6, 4, 6)
        lay.setSpacing(7)

        scan_hdr = QHBoxLayout()
        self._ai_scan_lbl = self._lbl("LOCAL LLM DISCOVERY (OLLAMA :11434 / LM STUDIO :1234)", 8)
        scan_hdr.addWidget(self._ai_scan_lbl, 1)
        scan_btn = QPushButton("↻ SCAN LOCAL")
        scan_btn.setFixedHeight(22)
        scan_btn.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        scan_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        scan_btn.setStyleSheet("QPushButton { background: #011320; color: #00e5ff; border: 1px solid #144460; border-radius: 3px; padding: 0 8px; }")
        scan_btn.clicked.connect(lambda: self._ai_start_scan(force=True))
        scan_hdr.addWidget(scan_btn)
        lay.addLayout(scan_hdr)

        self._ai_chips_row = QHBoxLayout(); self._ai_chips_row.setSpacing(6)
        lay.addLayout(self._ai_chips_row)

        lay.addWidget(self._lbl("ACTIVE AI PROVIDER", 8))
        self._ai_provider_combo = QComboBox()
        self._ai_provider_combo.setFixedHeight(30)
        self._ai_provider_combo.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
        self._ai_provider_combo.setStyleSheet("""
            QComboBox { background: #010e1a; color: #ffffff; border: 1px solid #144460; border-radius: 4px; padding: 2px 8px; }
            QComboBox QAbstractItemView { background: #021220; color: #00e5ff; }
        """)
        for p_key in AI_PROVIDERS:
            self._ai_provider_combo.addItem(PROVIDER_DEFAULTS[p_key]["label"], p_key)
        lay.addWidget(self._ai_provider_combo)

        row2 = QHBoxLayout(); row2.setSpacing(8)
        mc = QVBoxLayout(); mc.setSpacing(2)
        mc.addWidget(self._lbl("MODEL IDENTIFIER", 7))
        self._ai_model_combo = QComboBox()
        self._ai_model_combo.setEditable(True)
        self._ai_model_combo.setFixedHeight(28)
        self._ai_model_combo.setStyleSheet("QComboBox { background: #010e1a; color: #ffffff; border: 1px solid #144460; border-radius: 4px; padding: 2px 6px; }")
        mc.addWidget(self._ai_model_combo)
        row2.addLayout(mc, 1)

        uc = QVBoxLayout(); uc.setSpacing(2)
        uc.addWidget(self._lbl("ENDPOINT BASE URL", 7))
        self._ai_url_input = QLineEdit()
        self._ai_url_input.setFixedHeight(28)
        self._ai_url_input.setStyleSheet(self._input_style())
        uc.addWidget(self._ai_url_input)
        row2.addLayout(uc, 1)
        lay.addLayout(row2)

        lay.addWidget(self._lbl("API KEY (ENCRYPTED LOCAL STORAGE — BLANK KEEPS EXISTING)", 7))
        k_row = QHBoxLayout(); k_row.setSpacing(6)
        self._ai_key_input = QLineEdit()
        self._ai_key_input.setEchoMode(QLineEdit.EchoMode.Password)
        self._ai_key_input.setPlaceholderText("Paste API key or leave blank for Ollama / LM Studio")
        self._ai_key_input.setFixedHeight(28)
        self._ai_key_input.setStyleSheet(self._input_style())
        k_row.addWidget(self._ai_key_input, 1)

        self._ai_test_btn = QPushButton("▸ TEST CONNECTION")
        self._ai_test_btn.setFixedHeight(28)
        self._ai_test_btn.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        self._ai_test_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._ai_test_btn.setStyleSheet("QPushButton { background: rgba(0,229,255,0.14); color: #00e5ff; border: 1px solid #00e5ff; border-radius: 4px; padding: 0 10px; }")
        self._ai_test_btn.clicked.connect(self._ai_run_test)
        k_row.addWidget(self._ai_test_btn)
        lay.addLayout(k_row)

        self._ai_diag_lbl = self._lbl("Select a provider & test connectivity before applying.", 8, color="#5a8fa8")
        self._ai_diag_lbl.setWordWrap(True)
        lay.addWidget(self._ai_diag_lbl)

        self._ai_live_chk = QCheckBox("Use Gemini Live bidirectional voice stream (when Gemini provider active)")
        self._ai_live_chk.setChecked(bool(cur_ai.get("live_voice_enabled", True)))
        self._ai_live_chk.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        self._ai_live_chk.setStyleSheet("QCheckBox { color: #d0f4fc; background: transparent; }")
        lay.addWidget(self._ai_live_chk)

        lay.addStretch()
        self._stack.addWidget(page)

        self._ai_scan_sig.connect(self._ai_on_scan_done)
        self._ai_test_sig.connect(self._ai_on_test_done)
        self._ai_provider_combo.currentIndexChanged.connect(self._ai_on_provider_pick)

        idx = self._ai_provider_combo.findData(cur_ai.get("provider", "gemini"))
        if idx >= 0:
            self._ai_provider_combo.setCurrentIndex(idx)
        self._ai_on_provider_pick()
        if cur_ai.get("model"):
            self._ai_model_combo.setCurrentText(cur_ai["model"])
        if cur_ai.get("base_url"):
            self._ai_url_input.setText(cur_ai["base_url"])
        if cur_ai.get("api_key"):
            self._ai_key_input.setText(cur_ai["api_key"])
        # Defer local LLM network scan until the AI Backend tab is opened (or Scan clicked).

    def _ai_on_provider_pick(self):
        from memory.config_manager import GEMINI_MODEL_PRESETS, PROVIDER_DEFAULTS, get_provider_api_key
        p = self._ai_provider_combo.currentData() or "gemini"
        meta = PROVIDER_DEFAULTS.get(p, PROVIDER_DEFAULTS["gemini"])
        self._ai_url_input.setText(meta.get("base_url", ""))
        self._ai_model_combo.clear()
        if p == "gemini":
            for gm in GEMINI_MODEL_PRESETS:
                self._ai_model_combo.addItem(gm)
            self._ai_model_combo.setCurrentText(meta.get("model", ""))
        else:
            self._ai_model_combo.addItem(meta.get("model", ""))
        for srv in self._ai_scan_results:
            if srv.get("provider") == p and (srv.get("online") or srv.get("reachable")):
                for m in srv.get("models", []):
                    if self._ai_model_combo.findText(m) < 0:
                        self._ai_model_combo.addItem(m)
                if srv.get("models"):
                    self._ai_model_combo.setCurrentText(srv["models"][0])
        self._ai_live_chk.setVisible(p == "gemini")
        k = get_provider_api_key(p)
        if k:
            self._ai_key_input.setText(k)
        else:
            self._ai_key_input.clear()

    def _ai_start_scan(self, force: bool = False):
        if getattr(self, "_ai_scan_running", False):
            return
        self._ai_scan_running = True
        self._ai_scanned_once = True
        self._ai_scan_lbl.setText("LOCAL LLM DISCOVERY: Checking :11434 / :1234...")

        def _w():
            try:
                from core.ai_router import scan_local_llm_servers
                res = scan_local_llm_servers(timeout=0.8, force_refresh=force)
            except Exception:
                res = []
            if getattr(self, "_alive", False):
                try:
                    self._ai_scan_sig.emit(res)
                except RuntimeError:
                    pass
        threading.Thread(target=_w, daemon=True, name="bt-settings-llm-scan").start()

    def _ai_on_scan_done(self, results: list[dict]):
        self._ai_scan_running = False
        self._ai_scan_results = results or []
        while self._ai_chips_row.count():
            it = self._ai_chips_row.takeAt(0)
            if it.widget():
                it.widget().deleteLater()
        found = [r for r in self._ai_scan_results if r.get("online") or r.get("reachable")]
        if not found:
            self._ai_scan_lbl.setText("LOCAL LLM DISCOVERY: None detected on :11434 / :1234")
            return
        self._ai_scan_lbl.setText("● LOCAL SERVERS ONLINE — CLICK TO SELECT:")
        for srv in found:
            models = srv.get("models") or [""]
            srv_lbl = srv.get("name") or srv.get("label") or srv["provider"]
            btn = QPushButton(f"{srv_lbl} ({models[0] or 'ready'})")
            btn.setFixedHeight(22)
            btn.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
            btn.setStyleSheet("QPushButton { background: rgba(0,255,136,0.12); color: #00ff88; border: 1px solid #00ff88; border-radius: 3px; padding: 0 8px; }")
            btn.clicked.connect(lambda _=False, s=srv: self._ai_pick_local(s))
            self._ai_chips_row.addWidget(btn)

    def _ai_pick_local(self, srv: dict):
        idx = self._ai_provider_combo.findData(srv["provider"])
        if idx >= 0:
            self._ai_provider_combo.setCurrentIndex(idx)
        self._ai_url_input.setText(srv.get("url") or srv.get("base_url") or "")
        self._ai_model_combo.clear()
        for m in srv.get("models", []):
            self._ai_model_combo.addItem(m)
        if srv.get("models"):
            self._ai_model_combo.setCurrentText(srv["models"][0])

    def _ai_run_test(self):
        from memory.config_manager import _clean_api_key, get_provider_api_key
        p = self._ai_provider_combo.currentData() or "gemini"
        model = self._ai_model_combo.currentText().strip()
        url = self._ai_url_input.text().strip()
        key = _clean_api_key(self._ai_key_input.text())
        if not key:
            key = get_provider_api_key(p)
        else:
            self._ai_key_input.setText(key)
        self._ai_test_btn.setEnabled(False)
        self._ai_diag_lbl.setText("Testing endpoint...")
        self._ai_diag_lbl.setStyleSheet("color: #ffaa00; background: transparent;")
        def _w():
            from core.ai_router import test_provider_connection
            self._ai_test_sig.emit(test_provider_connection(p, base_url=url, model=model, api_key=key, timeout=8.0))
        threading.Thread(target=_w, daemon=True).start()

    def _ai_on_test_done(self, res):
        self._ai_test_btn.setEnabled(True)
        if getattr(res, "ok", False):
            self._ai_diag_lbl.setText(f"● {res.message}")
            self._ai_diag_lbl.setStyleSheet("color: #00ff88; background: transparent;")
            for m in getattr(res, "models", [])[:15]:
                if self._ai_model_combo.findText(m) < 0:
                    self._ai_model_combo.addItem(m)
        else:
            msg = getattr(res, "diagnostic", "") or getattr(res, "message", "Connection error.")
            self._ai_diag_lbl.setText(f"✕ {msg}")
            self._ai_diag_lbl.setStyleSheet("color: #ff4d6d; background: transparent;")

    # ── TAB 3: VOICE & AUDIO ─────────────────────────────────────────────────
    def _build_tab_voice(self, voice: str):
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(4, 6, 4, 6)
        lay.setSpacing(6)

        from memory.config_manager import (
            AVAILABLE_VOICES, DEFAULT_VOICE, get_tts_engine,
            get_elevenlabs_config, get_fish_audio_config,
            get_voice_output_enabled, get_sound_cues_enabled, get_piper_model_path,
        )

        tog_row = QHBoxLayout(); tog_row.setSpacing(8)
        self._voice_out_btn = self._toggle_row(
            "🔊  OFFLINE VOICE OUTPUT (TTS)", get_voice_output_enabled(), self._on_voice_out_click
        )
        tog_row.addWidget(self._voice_out_btn)
        self._cues_btn = self._toggle_row(
            "♪  TACTILE HUD SOUND CUES", get_sound_cues_enabled(), self._on_cues_click
        )
        tog_row.addWidget(self._cues_btn)
        lay.addLayout(tog_row)

        lay.addWidget(self._lbl("SYNTHETIC NEURAL VOICE ENGINE", 8))
        self._sel_engine = get_tts_engine()
        self._engine_btns: dict[str, QPushButton] = {}
        eng_row1 = QHBoxLayout(); eng_row1.setSpacing(5)
        eng_row2 = QHBoxLayout(); eng_row2.setSpacing(5)
        for idx_e, (e_key, e_label) in enumerate([
            ("gemini_live", "⚡ Gemini Live"),
            ("local_auto", "🔊 Local Auto"),
            ("piper", "🦜 Piper Offline"),
            ("os_tts", "🗣 OS Native TTS"),
            ("elevenlabs", "🎙 ElevenLabs"),
            ("fish_audio", "🐟 Fish Audio"),
        ]):
            eb = QPushButton(e_label)
            eb.setFixedHeight(26)
            eb.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
            eb.setCursor(Qt.CursorShape.PointingHandCursor)
            eb.clicked.connect(lambda _=False, k=e_key: self._on_engine_pick(k))
            self._engine_btns[e_key] = eb
            (eng_row1 if idx_e < 3 else eng_row2).addWidget(eb)
        lay.addLayout(eng_row1)
        lay.addLayout(eng_row2)

        # Local / Piper container
        self._piper_cont = QWidget()
        self._piper_cont.setStyleSheet("background: transparent;")
        pip_lay = QVBoxLayout(self._piper_cont)
        pip_lay.setContentsMargins(0, 2, 0, 2)
        pip_lay.setSpacing(4)
        pip_lay.addWidget(self._lbl("LOCAL PIPER MODEL (.ONNX) — FALLS BACK TO OS TTS / TEXT", 7))
        pip_row = QHBoxLayout(); pip_row.setSpacing(6)
        self._piper_path_input = QLineEdit(get_piper_model_path())
        self._piper_path_input.setPlaceholderText("Optional path to voice.onnx (leave blank for auto-scan / OS TTS)")
        self._piper_path_input.setFixedHeight(26)
        self._piper_path_input.setStyleSheet(self._input_style())
        pip_row.addWidget(self._piper_path_input, 1)
        pip_browse = QPushButton("BROWSE")
        pip_browse.setFixedHeight(26)
        pip_browse.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        pip_browse.setStyleSheet("QPushButton { background: #011320; color: #00e5ff; border: 1px solid #144460; border-radius: 3px; padding: 0 8px; }")
        pip_browse.clicked.connect(self._browse_piper_model)
        pip_row.addWidget(pip_browse)
        pip_lay.addLayout(pip_row)
        lay.addWidget(self._piper_cont)

        # Gemini Voices container
        self._gemini_cont = QWidget()
        self._gemini_cont.setStyleSheet("background: transparent;")
        gem_lay = QVBoxLayout(self._gemini_cont)
        gem_lay.setContentsMargins(0, 4, 0, 4)
        gem_lay.setSpacing(4)
        gem_lay.addWidget(self._lbl("GEMINI LIVE VOICE PERSONALITY", 8))
        self._sel_voice = (voice or DEFAULT_VOICE)
        if self._sel_voice not in AVAILABLE_VOICES:
            self._sel_voice = DEFAULT_VOICE
        self._voice_btns: dict[str, QPushButton] = {}
        v_row = QHBoxLayout(); v_row.setSpacing(4)
        for _v in AVAILABLE_VOICES:
            b = QPushButton(_v)
            b.setCheckable(True)
            b.setFixedHeight(28)
            b.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _=False, name=_v: self._on_voice_pick(name))
            self._voice_btns[_v] = b
            v_row.addWidget(b)
        gem_lay.addLayout(v_row)
        lay.addWidget(self._gemini_cont)

        # ElevenLabs container
        el_cfg = get_elevenlabs_config()
        self._eleven_cont = QWidget()
        self._eleven_cont.setStyleSheet("background: transparent;")
        el_lay = QVBoxLayout(self._eleven_cont)
        el_lay.setContentsMargins(0, 4, 0, 4)
        el_lay.setSpacing(4)
        el_hdr = QHBoxLayout()
        el_hdr.addWidget(self._lbl("ELEVENLABS CREDENTIALS & VOICE ID", 8))
        el_hdr.addStretch()
        el_link = QLabel('<a href="https://elevenlabs.io" style="color: #00e5ff; text-decoration: none; font-weight: bold; font-size: 10px;">Get Key ↗</a>')
        el_link.setOpenExternalLinks(True)
        el_hdr.addWidget(el_link)
        el_lay.addLayout(el_hdr)

        self._eleven_key_input = QLineEdit(el_cfg.get("api_key", ""))
        self._eleven_key_input.setEchoMode(QLineEdit.EchoMode.Password)
        self._eleven_key_input.setPlaceholderText("ElevenLabs API Key (sk_...)")
        self._eleven_key_input.setFixedHeight(28)
        self._eleven_key_input.setStyleSheet(self._input_style())
        el_lay.addWidget(self._eleven_key_input)

        self._eleven_voice_input = QLineEdit(el_cfg.get("voice_id", ""))
        self._eleven_voice_input.setPlaceholderText("Voice Model ID (e.g. pNInz6obpgDQGcFmaJgB)")
        self._eleven_voice_input.setFixedHeight(28)
        self._eleven_voice_input.setStyleSheet(self._input_style())
        el_lay.addWidget(self._eleven_voice_input)
        lay.addWidget(self._eleven_cont)

        # Fish Audio container
        fish_cfg = get_fish_audio_config()
        self._fish_cont = QWidget()
        self._fish_cont.setStyleSheet("background: transparent;")
        fish_lay = QVBoxLayout(self._fish_cont)
        fish_lay.setContentsMargins(0, 4, 0, 4)
        fish_lay.setSpacing(4)
        fish_hdr = QHBoxLayout()
        fish_hdr.addWidget(self._lbl("FISH AUDIO CREDENTIALS & REFERENCE ID", 8))
        fish_hdr.addStretch()
        fish_link = QLabel('<a href="https://fish.audio" style="color: #00e5ff; text-decoration: none; font-weight: bold; font-size: 10px;">Get Key ↗</a>')
        fish_link.setOpenExternalLinks(True)
        fish_hdr.addWidget(fish_link)
        fish_lay.addLayout(fish_hdr)

        self._fish_key_input = QLineEdit(fish_cfg.get("api_key", ""))
        self._fish_key_input.setEchoMode(QLineEdit.EchoMode.Password)
        self._fish_key_input.setPlaceholderText("Fish Audio API Key")
        self._fish_key_input.setFixedHeight(28)
        self._fish_key_input.setStyleSheet(self._input_style())
        fish_lay.addWidget(self._fish_key_input)

        self._fish_voice_input = QLineEdit(fish_cfg.get("voice_id", ""))
        self._fish_voice_input.setPlaceholderText("Voice Reference Model ID")
        self._fish_voice_input.setFixedHeight(28)
        self._fish_voice_input.setStyleSheet(self._input_style())
        fish_lay.addWidget(self._fish_voice_input)
        lay.addWidget(self._fish_cont)

        self._refresh_engine_ui()
        self._refresh_voice_btns()

        # Audio Hardware
        lay.addSpacing(6)
        lay.addWidget(self._lbl("HARDWARE AUDIO ROUTING", 8))
        self._audio_hw_btn = QPushButton("🎧  CONFIGURE AUDIO DEVICES (INPUT && OUTPUT)")
        self._audio_hw_btn.setFixedHeight(32)
        self._audio_hw_btn.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        self._audio_hw_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._audio_hw_btn.setStyleSheet("""
            QPushButton {
                background: #010e1a; color: #00e5ff;
                border: 1px solid #144460; border-radius: 4px; padding: 0 12px;
                text-align: left;
            }
            QPushButton:hover { background: rgba(0, 229, 255, 0.12); border-color: #00e5ff; }
        """)
        self._audio_hw_btn.clicked.connect(self._trigger_audio_devices)
        lay.addWidget(self._audio_hw_btn)

        lay.addStretch()
        self._stack.addWidget(page)

    def _browse_piper_model(self):
        path, _ = QFileDialog.getOpenFileName(self, "Select Piper Voice Model", "", "ONNX Models (*.onnx);;All Files (*)")
        if path:
            self._piper_path_input.setText(path)

    def _on_voice_out_click(self):
        on = not self._voice_out_btn.property("active")
        self._update_toggle_btn(self._voice_out_btn, on)
        from memory.config_manager import save_voice_output_enabled
        save_voice_output_enabled(on)
        if callable(getattr(self, "on_voice_output_toggled", None)):
            self.on_voice_output_toggled(on)

    def _on_cues_click(self):
        on = not self._cues_btn.property("active")
        self._update_toggle_btn(self._cues_btn, on)
        from memory.config_manager import save_sound_cues_enabled
        save_sound_cues_enabled(on)
        if callable(getattr(self, "on_sound_cues_toggled", None)):
            self.on_sound_cues_toggled(on)

    def _trigger_audio_devices(self):
        if callable(getattr(self, 'on_audio_devices', None)):
            self.on_audio_devices()

    # ── TAB 4: FOCUS MODE & HOTKEY ───────────────────────────────────────────
    def _build_tab_protocols(self):
        from memory.config_manager import get_global_hotkey, get_protocol_config, get_protocol_mode
        pcfg = get_protocol_config()
        self._sel_proto_mode = 2 if get_protocol_mode() == 2 else 1

        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(4, 6, 4, 6)
        lay.setSpacing(8)

        lay.addWidget(self._lbl("ASSISTANT OPERATING MODE", 8))
        p_row = QHBoxLayout(); p_row.setSpacing(8)
        self._proto_btns: dict[int, QPushButton] = {}
        for m, lbl_txt in [
            (1, "●  NORMAL MODE  (Standard)"),
            (2, "🎯  FOCUS MODE  (DND + Pomodoro + Concise AI)"),
        ]:
            b = QPushButton(lbl_txt)
            b.setFixedHeight(32)
            b.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _=False, mode=m: self._pick_proto_mode(mode))
            self._proto_btns[m] = b
            p_row.addWidget(b)
        lay.addLayout(p_row)
        self._refresh_proto_btns()

        p2_row = QHBoxLayout(); p2_row.setSpacing(8)
        p2_row.addWidget(self._lbl("Focus Timer (min):", 7))
        self._pom_spin = QSpinBox(); self._pom_spin.setRange(5, 180)
        self._pom_spin.setValue(int(pcfg.get("pomodoro_work_min", 25)))
        self._pom_spin.setFixedHeight(26)
        self._pom_spin.setStyleSheet("QSpinBox { background: #010e1a; color: #ffffff; border: 1px solid #144460; border-radius: 3px; padding: 2px 6px; }")
        p2_row.addWidget(self._pom_spin)

        self._p2_dnd_chk = QCheckBox("Enable OS Do-Not-Disturb in Focus Mode")
        self._p2_dnd_chk.setChecked(bool(pcfg.get("protocol2_enable_dnd", True)))
        self._p2_dnd_chk.setFont(QFont("Segoe UI", 8))
        self._p2_dnd_chk.setStyleSheet("QCheckBox { color: #d0f4fc; background: transparent; }")
        p2_row.addWidget(self._p2_dnd_chk, 1)
        lay.addLayout(p2_row)

        lay.addWidget(self._lbl("OPTIONAL FOCUS APPS TO LAUNCH (COMMA SEPARATED — BLANK FOR NONE)", 7))
        self._focus_apps_input = QLineEdit(", ".join(pcfg.get("protocol2_apps") or []))
        self._focus_apps_input.setPlaceholderText("Optional: e.g. code, obsidian (leave blank to launch nothing)")
        self._focus_apps_input.setFixedHeight(28)
        self._focus_apps_input.setStyleSheet(self._input_style())
        lay.addWidget(self._focus_apps_input)

        lay.addWidget(self._lbl("BACKGROUND SYSTEM GUARD THRESHOLDS", 7))
        g_row = QHBoxLayout(); g_row.setSpacing(6)
        def _spin(val, lo, hi, sfx):
            sp = QSpinBox(); sp.setRange(lo, hi); sp.setValue(int(val)); sp.setSuffix(sfx)
            sp.setFixedHeight(26)
            sp.setStyleSheet("QSpinBox { background: #010e1a; color: #ffffff; border: 1px solid #144460; border-radius: 3px; padding: 2px 4px; }")
            return sp
        self._guard_cpu_spin = _spin(pcfg.get("protocol3_runaway_cpu_pct", 85), 50, 100, "% CPU")
        self._guard_ram_spin = _spin(pcfg.get("protocol3_ram_pct", 88), 50, 100, "% RAM")
        self._guard_tmp_spin = _spin(pcfg.get("protocol3_cpu_temp_c", 85), 55, 110, "°C")
        self._guard_brk_spin = _spin(pcfg.get("protocol3_break_min", 60), 10, 240, "m break")
        for sp in (self._guard_cpu_spin, self._guard_ram_spin, self._guard_tmp_spin, self._guard_brk_spin):
            g_row.addWidget(sp)
        lay.addLayout(g_row)

        from core.hotkey import DEFAULT_GLOBAL_HOTKEY
        lay.addWidget(self._lbl(f"GLOBAL HUD HOTKEY CHORD (DEFAULT: {DEFAULT_GLOBAL_HOTKEY})", 7))
        self._hotkey_input = QLineEdit(get_global_hotkey())
        self._hotkey_input.setPlaceholderText(DEFAULT_GLOBAL_HOTKEY)
        self._hotkey_input.setFixedHeight(28)
        self._hotkey_input.setStyleSheet(self._input_style())
        lay.addWidget(self._hotkey_input)

        # Smart Terminal, Live Typing & Emergency Stop Settings
        from memory.config_manager import DEFAULT_KILL_HOTKEY, get_terminal_config
        tcfg = get_terminal_config()
        lay.addSpacing(4)
        lay.addWidget(self._lbl("SMART TERMINAL & LIVE TYPING (CHARACTER-BY-CHARACTER)", 8))

        t1_row = QHBoxLayout(); t1_row.setSpacing(6)
        t1_row.addWidget(self._lbl("Preferred Terminal:", 7))
        self._term_pref_input = QLineEdit(tcfg.get("preferred_terminal", ""))
        self._term_pref_input.setPlaceholderText("Auto (wt / powershell / cmd)")
        self._term_pref_input.setFixedHeight(26)
        self._term_pref_input.setStyleSheet(self._input_style())
        t1_row.addWidget(self._term_pref_input, 1)

        t1_row.addWidget(self._lbl("Delay (ms):", 7))
        self._term_min_spin = _spin(tcfg.get("char_delay_min_ms", 15), 5, 200, "ms")
        self._term_max_spin = _spin(tcfg.get("char_delay_max_ms", 25), 5, 250, "ms")
        t1_row.addWidget(self._term_min_spin)
        t1_row.addWidget(self._term_max_spin)
        lay.addLayout(t1_row)

        t1b_row = QHBoxLayout(); t1b_row.setSpacing(8)
        self._code_indent_chk = QCheckBox("Code-safe auto-indent (prevent IDE double-indent)")
        self._code_indent_chk.setChecked(bool(tcfg.get("code_safe_indent", False)))
        self._code_indent_chk.setStyleSheet("color: #88c0d0; font-size: 9px; background: transparent;")
        t1b_row.addWidget(self._code_indent_chk, 1)
        t1b_row.addWidget(self._lbl("Capture Settle:", 7))
        self._cap_settle_spin = _spin(tcfg.get("capture_settle_ms", 220), 80, 1000, "ms")
        t1b_row.addWidget(self._cap_settle_spin)
        lay.addLayout(t1b_row)

        t2_row = QHBoxLayout(); t2_row.setSpacing(6)
        t2_row.addWidget(self._lbl("Tier 2 Enter Policy:", 7))
        self._term_enter_combo = QComboBox()
        self._term_enter_combo.setFixedHeight(26)
        self._term_enter_combo.setStyleSheet(self._input_style())
        self._term_enter_combo.addItem("Hold before Enter (Manual — Safe)", "hold")
        self._term_enter_combo.addItem("2s Cancelable Countdown before Enter", "countdown")
        ent_idx = 1 if tcfg.get("tier2_enter_mode") == "countdown" else 0
        self._term_enter_combo.setCurrentIndex(ent_idx)
        t2_row.addWidget(self._term_enter_combo, 1)

        t2_row.addWidget(self._lbl("Abort Chord:", 7))
        self._term_kill_input = QLineEdit(tcfg.get("kill_hotkey", DEFAULT_KILL_HOTKEY))
        self._term_kill_input.setPlaceholderText(DEFAULT_KILL_HOTKEY)
        self._term_kill_input.setFixedHeight(26)
        self._term_kill_input.setStyleSheet(self._input_style())
        t2_row.addWidget(self._term_kill_input)
        lay.addLayout(t2_row)

        diag_row = QHBoxLayout(); diag_row.setSpacing(6)
        self._term_diag_lbl = QLabel("")
        self._term_diag_lbl.setWordWrap(True)
        self._term_diag_lbl.setFont(QFont("Segoe UI", 7))
        self._term_diag_lbl.setStyleSheet("color: #88c0d0; background: transparent;")
        diag_row.addWidget(self._term_diag_lbl, 1)
        chk_btn = QPushButton("Re-check Input")
        chk_btn.setFixedHeight(24)
        chk_btn.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        chk_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        chk_btn.setStyleSheet("QPushButton { background: #010e1a; color: #00e5ff; border: 1px solid #144460; border-radius: 3px; padding: 0 8px; }")
        chk_btn.clicked.connect(self._refresh_terminal_input_diag)
        diag_row.addWidget(chk_btn)
        lay.addLayout(diag_row)
        self._refresh_terminal_input_diag()

        from memory.config_manager import get_workspace_output_dir
        lay.addSpacing(4)
        lay.addWidget(self._lbl("DEFAULT WORKSPACE & DOCUMENT OUTPUT FOLDER", 7))
        self._workspace_dir_input = QLineEdit(str(get_workspace_output_dir()))
        self._workspace_dir_input.setFixedHeight(26)
        self._workspace_dir_input.setStyleSheet(self._input_style())
        lay.addWidget(self._workspace_dir_input)

        lay.addStretch()
        self._stack.addWidget(page)

    def _refresh_terminal_input_diag(self):
        if not hasattr(self, "_term_diag_lbl"):
            return
        try:
            from core.platform import get_platform_adapter
            diag = get_platform_adapter().get_typing_diagnostics()
            ok = bool(diag.get("ready", False))
            color = "#00ff88" if ok else "#ffaa00"
            msg = str(diag.get("message") or "")
            hint = str(diag.get("setup_hint") or "")
            self._term_diag_lbl.setStyleSheet(f"color: {color}; background: transparent;")
            self._term_diag_lbl.setText(f"{msg}" + (f"\n{hint}" if hint and not ok else ""))
        except Exception as exc:
            self._term_diag_lbl.setStyleSheet("color: #ff4d6d; background: transparent;")
            self._term_diag_lbl.setText(f"Diagnostic check failed: {exc}")

    def _pick_proto_mode(self, mode: int):
        self._sel_proto_mode = 2 if mode == 2 else 1
        self._refresh_proto_btns()

    def _refresh_proto_btns(self):
        for m, b in self._proto_btns.items():
            on = (m == self._sel_proto_mode)
            accent = "#ffaa00" if m == 2 else "#00e5ff"
            bg = "rgba(255,170,0,0.18)" if m == 2 else "rgba(0,229,255,0.18)"
            b.setStyleSheet(
                f"QPushButton {{ background: {bg}; color: {accent}; border: 1.5px solid {accent}; border-radius: 4px; font-weight: bold; }}"
                if on else
                "QPushButton { background: #010e1a; color: #5a8fa8; border: 1px solid #144460; border-radius: 4px; }"
            )

    # ── TAB 3: SENSORS & VISION ──────────────────────────────────────────────
    def _build_tab_sensors(self):
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(4, 6, 4, 6)
        lay.setSpacing(8)

        # Camera Device selector
        cam_hdr = QHBoxLayout()
        cam_hdr.addWidget(self._lbl("OPTICAL SENSOR HARDWARE (CAMERA DEVICE)", 8))
        cam_hdr.addStretch()
        cam_ref_btn = QPushButton("↻ REFRESH")
        cam_ref_btn.setFixedSize(76, 20)
        cam_ref_btn.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        cam_ref_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        cam_ref_btn.setStyleSheet("""
            QPushButton { background: transparent; color: #5a8fa8;
                border: 1px solid #144460; border-radius: 3px; }
            QPushButton:hover { color: #00e5ff; border-color: #00e5ff; }
        """)
        cam_ref_btn.clicked.connect(lambda: self._populate_cam_combo(force=True, async_probe=True))
        cam_hdr.addWidget(cam_ref_btn)
        lay.addLayout(cam_hdr)

        self._cam_combo = QComboBox()
        self._cam_combo.setFont(QFont("Segoe UI", 9))
        self._cam_combo.setFixedHeight(30)
        self._cam_combo.setStyleSheet("""
            QComboBox { background: #010e1a; color: #ffffff;
                border: 1px solid #144460; border-radius: 4px; padding: 2px 8px; }
            QComboBox:hover { border-color: #00e5ff; }
            QComboBox QAbstractItemView { background: #010e1a; color: #ffffff;
                selection-background-color: rgba(0, 229, 255, 0.25); border: 1px solid #144460; }
        """)
        lay.addWidget(self._cam_combo)
        self._cam_list_sig.connect(self._on_cam_list_loaded)
        # Non-blocking: render saved/cached entry immediately; probe only when tab opens or Refresh is clicked.
        self._populate_cam_combo(force=False, async_probe=False)

        # Vision toggles row
        lay.addSpacing(4)
        lay.addWidget(self._lbl("VISION & GESTURE TELEMETRY", 8))

        # Gesture preview overlay is strictly passive (renders annotated GestureTracker frames; no separate camera stream).
        # Standalone Pilot Live Feed toggle removed so Gestures always have exclusive, conflict-free camera access.

        # Gestures Toggle
        gest_row = QHBoxLayout()
        gest_row.addWidget(self._lbl("VISION HAND GESTURE CONTROL", 8, color="#8bb0c0"))
        gest_row.addStretch()
        self._gesture_chk = QPushButton("🖐  GESTURES: " + ("ON" if self._gestures_enabled else "OFF"))
        self._gesture_chk.setFixedHeight(26)
        self._gesture_chk.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        self._gesture_chk.setCursor(Qt.CursorShape.PointingHandCursor)
        self._gesture_chk.setCheckable(True)
        self._gesture_chk.setChecked(self._gestures_enabled)
        self._update_toggle_btn(self._gesture_chk, self._gestures_enabled)
        self._gesture_chk.clicked.connect(self._on_gesture_clicked)
        gest_row.addWidget(self._gesture_chk)
        lay.addLayout(gest_row)

        # Audio Sensor Controls
        lay.addSpacing(6)
        lay.addWidget(self._lbl("VOICE LINK & INPUT TRIGGERS", 8))

        # Wake Word Toggle
        wake_row = QHBoxLayout()
        wake_row.addWidget(self._lbl("WAKE WORD DETECTION (OPENWAKEWORD)", 8, color="#8bb0c0"))
        wake_row.addStretch()
        self._wake_chk = QPushButton("🎙  WAKE WORD: " + ("ON" if self._wake_enabled else "OFF"))
        self._wake_chk.setFixedHeight(26)
        self._wake_chk.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        self._wake_chk.setCursor(Qt.CursorShape.PointingHandCursor)
        self._wake_chk.setCheckable(True)
        self._wake_chk.setChecked(self._wake_enabled)
        self._update_toggle_btn(self._wake_chk, self._wake_enabled)
        self._wake_chk.clicked.connect(self._on_wake_clicked)
        wake_row.addWidget(self._wake_chk)
        lay.addLayout(wake_row)

        # Push to Talk
        ptt_row = QHBoxLayout()
        ptt_row.addWidget(self._lbl("PUSH-TO-TALK MODE (PTT)", 8, color="#8bb0c0"))
        ptt_row.addStretch()
        self._ptt_chk = QPushButton("🔘  PTT: " + ("ON" if self._ptt_enabled else "OFF"))
        self._ptt_chk.setFixedHeight(26)
        self._ptt_chk.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        self._ptt_chk.setCursor(Qt.CursorShape.PointingHandCursor)
        self._ptt_chk.setCheckable(True)
        self._ptt_chk.setChecked(self._ptt_enabled)
        self._update_toggle_btn(self._ptt_chk, self._ptt_enabled)
        self._ptt_chk.clicked.connect(self._on_ptt_clicked)
        ptt_row.addWidget(self._ptt_chk)
        lay.addLayout(ptt_row)

        # Morning Brief
        brf_row = QHBoxLayout()
        brf_row.addWidget(self._lbl("MORNING PROTOCOL SITREP BRIEF", 8, color="#8bb0c0"))
        brf_row.addStretch()
        self._brief_chk = QPushButton("☀  BRIEF: " + ("ON" if self._brief_enabled else "OFF"))
        self._brief_chk.setFixedHeight(26)
        self._brief_chk.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        self._brief_chk.setCursor(Qt.CursorShape.PointingHandCursor)
        self._brief_chk.setCheckable(True)
        self._brief_chk.setChecked(self._brief_enabled)
        self._update_toggle_btn(self._brief_chk, self._brief_enabled)
        self._brief_chk.clicked.connect(self._on_brief_clicked)
        brf_row.addWidget(self._brief_chk)
        lay.addLayout(brf_row)

        lay.addStretch()
        self._stack.addWidget(page)

    # ── TAB 4: TITAN SUBSYSTEMS ──────────────────────────────────────────────
    def _build_tab_subsystems(self):
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(4, 6, 4, 6)
        lay.setSpacing(8)

        lay.addWidget(self._lbl("NEURAL CORE & MEMORY MATRIX", 8))
        mem_btn = QPushButton("🧠  OPEN TITAN MEMORY DATABASE")
        mem_btn.setFixedHeight(30)
        mem_btn.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        mem_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        mem_btn.setStyleSheet("""
            QPushButton {
                background: #010e1a; color: #00e5ff;
                border: 1px solid #144460; border-radius: 4px; padding: 0 12px;
                text-align: left;
            }
            QPushButton:hover { background: rgba(0, 229, 255, 0.12); border-color: #00e5ff; }
        """)
        mem_btn.clicked.connect(lambda: self.on_memory() if callable(self.on_memory) else None)
        lay.addWidget(mem_btn)

        lay.addSpacing(4)
        lay.addWidget(self._lbl("TITAN MODULAR EXTENSION PLUGINS", 8))
        plg_row = QHBoxLayout()
        plg_row.setSpacing(8)
        plg_btn = QPushButton("🧩  MANAGE PLUGINS")
        plg_btn.setFixedHeight(30)
        plg_btn.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        plg_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        plg_btn.setStyleSheet("""
            QPushButton {
                background: #010e1a; color: #00e5ff;
                border: 1px solid #144460; border-radius: 4px;
            }
            QPushButton:hover { background: rgba(0, 229, 255, 0.12); border-color: #00e5ff; }
        """)
        plg_btn.clicked.connect(lambda: self.on_plugins() if callable(self.on_plugins) else None)
        plg_row.addWidget(plg_btn)

        plg_set_btn = QPushButton("⚙  PLUGIN SETTINGS")
        plg_set_btn.setFixedHeight(30)
        plg_set_btn.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        plg_set_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        plg_set_btn.setStyleSheet("""
            QPushButton {
                background: #010e1a; color: #00e5ff;
                border: 1px solid #144460; border-radius: 4px;
            }
            QPushButton:hover { background: rgba(0, 229, 255, 0.12); border-color: #00e5ff; }
        """)
        plg_set_btn.clicked.connect(lambda: self.on_plugin_settings() if callable(self.on_plugin_settings) else None)
        plg_row.addWidget(plg_set_btn)
        lay.addLayout(plg_row)

        lay.addSpacing(4)
        lay.addWidget(self._lbl("DISPLAY", 8))

        fs_btn = QPushButton("⛶  TOGGLE FULLSCREEN HUD  [F11]")
        fs_btn.setFixedHeight(30)
        fs_btn.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        fs_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        fs_btn.setStyleSheet("""
            QPushButton {
                background: #010e1a; color: #00e5ff;
                border: 1px solid #144460; border-radius: 4px; padding: 0 12px;
                text-align: left;
            }
            QPushButton:hover { background: rgba(0, 229, 255, 0.12); border-color: #00e5ff; }
        """)
        fs_btn.clicked.connect(lambda: self.on_fullscreen() if callable(self.on_fullscreen) else None)
        lay.addWidget(fs_btn)

        lay.addSpacing(4)
        lay.addWidget(self._lbl("SYSTEM INTEGRATION", 8))
        sys_row = QHBoxLayout()
        sys_row.setSpacing(8)
        sc_btn = QPushButton("⊞  DESKTOP SHORTCUT")
        sc_btn.setFixedHeight(30)
        sc_btn.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        sc_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        sc_btn.setStyleSheet("""
            QPushButton {
                background: #010e1a; color: #5a8fa8;
                border: 1px solid #144460; border-radius: 4px;
            }
            QPushButton:hover { color: #00e5ff; border-color: #00e5ff; }
        """)
        sc_btn.clicked.connect(lambda: self.on_shortcut() if callable(self.on_shortcut) else None)
        sys_row.addWidget(sc_btn)

        self._auto_btn = QPushButton("◉  AUTO-START: " + ("ON" if self._autostart_enabled else "OFF"))
        self._auto_btn.setFixedHeight(30)
        self._auto_btn.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        self._auto_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._update_toggle_btn(self._auto_btn, self._autostart_enabled)
        self._auto_btn.clicked.connect(self._on_autostart_clicked)
        sys_row.addWidget(self._auto_btn)
        lay.addLayout(sys_row)

        lay.addStretch()
        self._stack.addWidget(page)

    def _build_tab_memory(self):
        page = QWidget(); page.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(page); lay.setContentsMargins(4, 4, 4, 4); lay.setSpacing(8)

        lay.addWidget(self._lbl("SEAMLESS STRUCTURED MEMORY (SQLITE + FTS5)", 9, color="#00e5ff"))
        filter_row = QHBoxLayout(); filter_row.setSpacing(6)
        self._mem_search = QLineEdit()
        self._mem_search.setPlaceholderText("Search memories...")
        self._mem_search.setFixedHeight(26)
        self._mem_search.setStyleSheet(self._input_style())
        self._mem_search.textChanged.connect(self._refresh_memory_list)
        filter_row.addWidget(self._mem_search, 1)

        self._mem_cat_filter = QComboBox()
        self._mem_cat_filter.setFixedHeight(26)
        self._mem_cat_filter.setStyleSheet(self._input_style())
        for label, pfx in (
            ("All", ""),
            ("Profile", "profile/"),
            ("Preferences", "preferences/"),
            ("Projects", "projects/"),
            ("Setup", "setup/"),
            ("Topics", "topics/"),
            ("Rules", "rules/"),
        ):
            self._mem_cat_filter.addItem(label, pfx)
        self._mem_cat_filter.currentIndexChanged.connect(self._refresh_memory_list)
        filter_row.addWidget(self._mem_cat_filter)

        self._mem_wipe_armed = False
        self._mem_wipe_btn = QPushButton("Wipe All")
        self._mem_wipe_btn.setFixedHeight(26)
        self._mem_wipe_btn.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        self._mem_wipe_btn.setStyleSheet("QPushButton { background: rgba(255,51,102,0.12); color: #ff6688; border: 1px solid #ff3366; border-radius: 3px; padding: 0 8px; }")
        self._mem_wipe_btn.clicked.connect(self._on_wipe_memories_clicked)
        filter_row.addWidget(self._mem_wipe_btn)
        lay.addLayout(filter_row)

        add_row = QHBoxLayout(); add_row.setSpacing(6)
        self._mem_add_input = QLineEdit()
        self._mem_add_input.setPlaceholderText("Add a pinned memory fact (secrets auto-blocked)...")
        self._mem_add_input.setFixedHeight(26)
        self._mem_add_input.setStyleSheet(self._input_style())
        add_row.addWidget(self._mem_add_input, 1)
        self._mem_add_cat = QComboBox()
        self._mem_add_cat.setFixedHeight(26)
        self._mem_add_cat.setStyleSheet(self._input_style())
        for label, target_id in (
            ("Preferences", "preferences/style"),
            ("Profile", "profile/main"),
            ("Project", "projects/active"),
            ("Setup", "setup/os"),
            ("Topic", "topics/general"),
            ("Never Do", "rules/never_do"),
        ):
            self._mem_add_cat.addItem(label, target_id)
        add_row.addWidget(self._mem_add_cat)
        add_btn = QPushButton("+ Pin")
        add_btn.setFixedHeight(26)
        add_btn.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        add_btn.setStyleSheet("QPushButton { background: rgba(0,255,136,0.12); color: #00ff88; border: 1px solid #00ff88; border-radius: 3px; padding: 0 8px; }")
        add_btn.clicked.connect(self._on_add_memory_clicked)
        add_row.addWidget(add_btn)
        lay.addLayout(add_row)

        self._mem_status_lbl = QLabel("")
        self._mem_status_lbl.setFont(QFont("Segoe UI", 7))
        self._mem_status_lbl.setStyleSheet("color: #88c0d0; background: transparent;")
        lay.addWidget(self._mem_status_lbl)

        self._mem_list_container = QVBoxLayout()
        self._mem_list_container.setSpacing(4)
        lay.addLayout(self._mem_list_container)
        lay.addStretch()
        self._stack.addWidget(page)
        # Defer SQLite memory query until the Memory tab is opened.

    # ── TAB 8: SKILLS MANAGER (lazy-loaded) ───────────────────────────────────
    def _build_tab_skills(self):
        page = QWidget()
        page.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(6, 8, 6, 8)
        lay.setSpacing(6)

        top = QHBoxLayout()
        top.setSpacing(6)
        self._skills_search = QLineEdit()
        self._skills_search.setPlaceholderText("Filter skills by name or description...")
        self._skills_search.setStyleSheet(self._input_style())
        self._skills_search.textChanged.connect(lambda _t: self._refresh_skills_list())
        top.addWidget(self._skills_search, 1)

        def _sbtn(text: str) -> QPushButton:
            b = QPushButton(text)
            b.setFixedHeight(26)
            b.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setStyleSheet(
                "QPushButton { background: #010e1a; color: #00e5ff; border: 1px solid #144460; "
                "border-radius: 4px; padding: 0 8px; } "
                "QPushButton:hover { border-color: #00e5ff; background: rgba(0,229,255,0.12); }"
            )
            return b

        reload_btn = _sbtn("↻ RELOAD")
        reload_btn.clicked.connect(self._on_skills_reload_clicked)
        top.addWidget(reload_btn)

        open_btn = _sbtn("📂 FOLDER")
        open_btn.clicked.connect(self._on_skills_open_folder_clicked)
        top.addWidget(open_btn)

        new_btn = _sbtn("+ TEMPLATE")
        new_btn.clicked.connect(self._on_skills_new_template_clicked)
        top.addWidget(new_btn)
        lay.addLayout(top)

        self._skills_status_lbl = QLabel("Open this tab to manage built-in and custom SKILL.md packages.")
        self._skills_status_lbl.setFont(QFont("Segoe UI", 7))
        self._skills_status_lbl.setStyleSheet("color: #88c0d0; background: transparent;")
        lay.addWidget(self._skills_status_lbl)

        self._skills_list_container = QVBoxLayout()
        self._skills_list_container.setSpacing(5)
        lay.addLayout(self._skills_list_container)
        lay.addStretch()
        self._stack.addWidget(page)

    def _on_skills_reload_clicked(self):
        try:
            from core.skills.registry import get_default_registry
            n = get_default_registry().reload()
            self._skills_status_lbl.setText(f"Reloaded {n} skill(s).")
            self._refresh_skills_list()
        except Exception as exc:
            self._skills_status_lbl.setText(f"Reload failed: {exc}")

    def _on_skills_open_folder_clicked(self):
        try:
            from core.skills.loader import get_user_skills_dir
            import subprocess as _sp
            folder = get_user_skills_dir()
            if sys.platform == "win32":
                os.startfile(str(folder))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                _sp.Popen(["open", str(folder)])
            else:
                _sp.Popen(["xdg-open", str(folder)])
            self._skills_status_lbl.setText(f"Opened user skills folder: {folder}")
        except Exception as exc:
            self._skills_status_lbl.setText(f"Could not open folder: {exc}")

    def _on_skills_new_template_clicked(self):
        try:
            from core.skills.creator import scaffold_skill_template
            res = scaffold_skill_template("custom_skill")
            if res.get("ok"):
                self._skills_status_lbl.setText(f"Created template: {res.get('path')}")
                self._refresh_skills_list()
            else:
                self._skills_status_lbl.setText(f"Template error: {res.get('error')}")
        except Exception as exc:
            self._skills_status_lbl.setText(f"Template error: {exc}")

    def _refresh_skills_list(self):
        if not hasattr(self, "_skills_list_container"):
            return
        while self._skills_list_container.count():
            it = self._skills_list_container.takeAt(0)
            if it.widget():
                it.widget().deleteLater()
            elif it.layout():
                while it.layout().count():
                    sub = it.layout().takeAt(0)
                    if sub.widget():
                        sub.widget().deleteLater()
        try:
            from core.skills.registry import get_default_registry
            reg = get_default_registry()
            items = reg.list_all(include_invalid=True)
        except Exception as exc:
            lbl = QLabel(f"Skills registry unavailable: {exc}")
            lbl.setStyleSheet("color: #ff6688; background: transparent;")
            self._skills_list_container.addWidget(lbl)
            return

        q = self._skills_search.text().strip().lower() if hasattr(self, "_skills_search") else ""
        shown = 0
        for pkg in items:
            hay = f"{pkg.name} {pkg.metadata.display_name} {pkg.metadata.description}".lower()
            if q and q not in hay:
                continue
            shown += 1
            card = QFrame()
            card.setStyleSheet("QFrame { background: #010d18; border: 1px solid #0f3249; border-radius: 4px; }")
            cl = QHBoxLayout(card)
            cl.setContentsMargins(8, 6, 8, 6)
            cl.setSpacing(6)

            info = QVBoxLayout()
            info.setSpacing(2)
            t_lbl = QLabel(f"{pkg.metadata.display_name}  ({pkg.name})")
            t_lbl.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
            t_lbl.setStyleSheet("color: #e0f7fc; border: none; background: transparent;")
            info.addWidget(t_lbl)
            d_txt = pkg.error if pkg.status.value == "INVALID" else (pkg.metadata.description or pkg.error)
            d_lbl = QLabel(d_txt[:150])
            d_lbl.setWordWrap(True)
            d_lbl.setFont(QFont("Segoe UI", 7))
            d_lbl.setStyleSheet(f"color: {'#ff8888' if pkg.status.value == 'INVALID' else '#88c0d0'}; border: none; background: transparent;")
            info.addWidget(d_lbl)
            cl.addLayout(info, 1)

            src_map = {"builtin": "BUILT-IN", "user": "USER", "user_override": "OVERRIDE"}
            src_pill = QLabel(src_map.get(pkg.source, pkg.source.upper()))
            src_pill.setFont(QFont("Segoe UI", 6, QFont.Weight.Bold))
            src_pill.setStyleSheet("color: #ffaa00; border: 1px solid #664400; border-radius: 3px; padding: 2px 4px; background: rgba(255,170,0,0.08);")
            cl.addWidget(src_pill)

            st_val = pkg.display_status
            st_col = {"READY": "#00ff88", "DISABLED": "#5a8fa8", "OS N/A": "#ffaa00", "MISSING BIN": "#ff9944", "INVALID": "#ff4466"}.get(st_val, "#88c0d0")
            st_pill = QLabel(st_val)
            st_pill.setFont(QFont("Segoe UI", 6, QFont.Weight.Bold))
            st_pill.setStyleSheet(f"color: {st_col}; border: 1px solid {st_col}; border-radius: 3px; padding: 2px 4px; background: transparent;")
            cl.addWidget(st_pill)

            tog = QPushButton("ON" if pkg.enabled else "OFF")
            tog.setFixedSize(40, 22)
            tog.setFont(QFont("Segoe UI", 6, QFont.Weight.Bold))
            tog.setCursor(Qt.CursorShape.PointingHandCursor)
            tog.setEnabled(pkg.status.value != "INVALID")
            tog.setStyleSheet(
                f"QPushButton {{ background: {'rgba(0,229,255,0.16)' if pkg.enabled else '#010a12'}; "
                f"color: {'#00e5ff' if pkg.enabled else '#5a8fa8'}; "
                f"border: 1px solid {'#00e5ff' if pkg.enabled else '#144460'}; border-radius: 3px; }}"
            )
            tog.clicked.connect(lambda _=False, nm=pkg.name, cur=pkg.enabled: (reg.set_enabled(nm, not cur), self._refresh_skills_list()))
            cl.addWidget(tog)
            self._skills_list_container.addWidget(card)

        if shown == 0:
            empty = QLabel("No skills match your filter.")
            empty.setStyleSheet("color: #5a8fa8; font-size: 9px; background: transparent;")
            self._skills_list_container.addWidget(empty)

    def _on_add_memory_clicked(self):
        txt = self._mem_add_input.text().strip()
        if not txt:
            return
        target_id = self._mem_add_cat.currentData() or "preferences/style"
        try:
            from core.memory_engine import get_memory_engine
            rec, status = get_memory_engine().upsert_memory(target_id, txt, pinned=True)
            if rec is None:
                self._mem_status_lbl.setText(f"Rejected: {status.replace('rejected:', '')}")
            else:
                self._mem_add_input.clear()
                self._mem_status_lbl.setText(f"{'Updated' if status == 'updated' else 'Pinned'} [{rec.memory_id}]: {rec.description[:60]}")
                self._refresh_memory_list()
        except Exception as exc:
            self._mem_status_lbl.setText(f"Memory error: {exc}")

    def _on_wipe_memories_clicked(self):
        if not self._mem_wipe_armed:
            self._mem_wipe_armed = True
            self._mem_wipe_btn.setText("Confirm Wipe?")
            return
        self._mem_wipe_armed = False
        self._mem_wipe_btn.setText("Wipe All")
        try:
            from core.memory_engine import get_memory_engine
            n = get_memory_engine().wipe_all_memories()
            self._mem_status_lbl.setText(f"Cleared {n} memories & recent context.")
            self._refresh_memory_list()
        except Exception as exc:
            self._mem_status_lbl.setText(f"Wipe failed: {exc}")

    def _refresh_memory_list(self):
        if not hasattr(self, "_mem_list_container"):
            return
        while self._mem_list_container.count():
            it = self._mem_list_container.takeAt(0)
            if it.widget():
                it.widget().deleteLater()
            elif it.layout():
                while it.layout().count():
                    sub = it.layout().takeAt(0)
                    if sub.widget():
                        sub.widget().deleteLater()
        try:
            from core.memory_engine import get_memory_engine
            eng = get_memory_engine()
            q = self._mem_search.text().strip() if hasattr(self, "_mem_search") else ""
            pfx = self._mem_cat_filter.currentData() if hasattr(self, "_mem_cat_filter") else ""
            recs = eng.search_memories(q, prefix=pfx or "", limit=40)
        except Exception as exc:
            lbl = QLabel(f"Memory DB unavailable: {exc}")
            lbl.setStyleSheet("color: #ff6688; background: transparent;")
            self._mem_list_container.addWidget(lbl)
            return

        if not recs:
            lbl = QLabel("No memories saved yet. Say 'Remember that ...' or add one above.")
            lbl.setStyleSheet("color: #5a8fa8; font-size: 9px; background: transparent;")
            self._mem_list_container.addWidget(lbl)
            return

        for rec in recs:
            row = QHBoxLayout(); row.setSpacing(6)
            pin_btn = QPushButton("★" if rec.pinned else "☆")
            pin_btn.setFixedSize(22, 22)
            pin_btn.setToolTip("Pin / Unpin memory")
            pin_btn.setStyleSheet(
                f"QPushButton {{ background: transparent; color: {'#ffaa00' if rec.pinned else '#5a8fa8'}; border: 1px solid #144460; border-radius: 3px; }}"
            )
            pin_btn.clicked.connect(lambda _=False, mid=rec.memory_id, p=rec.pinned: (eng.set_pinned(mid, not p), self._refresh_memory_list()))
            row.addWidget(pin_btn)

            id_lbl = QLabel(rec.memory_id)
            id_lbl.setFixedWidth(132)
            id_lbl.setToolTip(rec.description or rec.memory_id)
            id_lbl.setFont(QFont("Segoe UI", 6, QFont.Weight.Bold))
            id_lbl.setStyleSheet("color: #00e5ff; background: rgba(0,229,255,0.08); border-radius: 2px; padding: 2px 4px;")
            row.addWidget(id_lbl)

            txt_lbl = QLabel(rec.content)
            txt_lbl.setWordWrap(True)
            txt_lbl.setFont(QFont("Segoe UI", 8))
            txt_lbl.setStyleSheet("color: #d8f4ff; background: transparent;")
            row.addWidget(txt_lbl, 1)

            del_btn = QPushButton("✕")
            del_btn.setFixedSize(22, 22)
            del_btn.setStyleSheet("QPushButton { background: transparent; color: #ff6688; border: 1px solid #442233; border-radius: 3px; }")
            del_btn.clicked.connect(lambda _=False, mid=rec.memory_id: (eng.delete_memory(mid), self._refresh_memory_list()))
            row.addWidget(del_btn)
            self._mem_list_container.addLayout(row)

    def _toggle_row(self, label: str, active: bool, slot) -> QPushButton:
        btn = QPushButton(f"{label}: {'ON' if active else 'OFF'}")
        btn.setFixedHeight(26)
        btn.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setProperty("base_label", label)
        self._update_toggle_btn(btn, active)
        btn.clicked.connect(slot)
        return btn

    def _update_toggle_btn(self, btn: QPushButton, state: bool):
        btn.setProperty("active", bool(state))
        base = btn.property("base_label")
        if base:
            btn.setText(f"{base}: {'ON' if state else 'OFF'}")
        if state:
            btn.setStyleSheet("""
                QPushButton {
                    background: rgba(0, 255, 136, 0.12); color: #00ff88;
                    border: 1.5px solid #00ff88; border-radius: 4px; padding: 0 10px;
                }
                QPushButton:hover { background: rgba(0, 255, 136, 0.22); }
            """)
        else:
            btn.setStyleSheet("""
                QPushButton {
                    background: #010e1a; color: #5a8fa8;
                    border: 1px solid #144460; border-radius: 4px; padding: 0 10px;
                }
                QPushButton:hover { color: #00e5ff; border-color: #00e5ff; }
            """)

    def _on_pip_clicked(self):
        self._pip_enabled = self._pip_chk.isChecked()
        self._pip_chk.setText("📷  FEED: " + ("ON" if self._pip_enabled else "OFF"))
        self._update_toggle_btn(self._pip_chk, self._pip_enabled)
        if callable(getattr(self, 'on_pip_toggled', None)):
            self.on_pip_toggled(self._pip_enabled)

    def _on_gesture_clicked(self):
        self._gestures_enabled = self._gesture_chk.isChecked()
        self._gesture_chk.setText("🖐  GESTURES: " + ("ON" if self._gestures_enabled else "OFF"))
        self._update_toggle_btn(self._gesture_chk, self._gestures_enabled)
        if callable(getattr(self, 'on_gesture_toggled', None)):
            self.on_gesture_toggled(self._gestures_enabled)

    def _on_wake_clicked(self):
        self._wake_enabled = self._wake_chk.isChecked()
        self._wake_chk.setText("🎙  WAKE WORD: " + ("ON" if self._wake_enabled else "OFF"))
        self._update_toggle_btn(self._wake_chk, self._wake_enabled)
        if callable(getattr(self, 'on_wake_toggle', None)):
            self.on_wake_toggle()

    def _on_ptt_clicked(self):
        self._ptt_enabled = self._ptt_chk.isChecked()
        self._ptt_chk.setText("🔘  PTT: " + ("ON" if self._ptt_enabled else "OFF"))
        self._update_toggle_btn(self._ptt_chk, self._ptt_enabled)
        if callable(getattr(self, 'on_ptt_toggle', None)):
            self.on_ptt_toggle()

    def _on_brief_clicked(self):
        self._brief_enabled = self._brief_chk.isChecked()
        self._brief_chk.setText("☀  BRIEF: " + ("ON" if self._brief_enabled else "OFF"))
        self._update_toggle_btn(self._brief_chk, self._brief_enabled)
        if callable(getattr(self, 'on_brief_toggle', None)):
            self.on_brief_toggle()

    def _on_autostart_clicked(self):
        self._autostart_enabled = not self._autostart_enabled
        self._auto_btn.setText("◉  AUTO-START: " + ("ON" if self._autostart_enabled else "OFF"))
        self._update_toggle_btn(self._auto_btn, self._autostart_enabled)
        if callable(getattr(self, 'on_autostart', None)):
            self.on_autostart()

    # ── Engine & Voice ────────────────────────────────────────────────────────
    def _on_engine_pick(self, engine_key: str):
        self._sel_engine = engine_key
        self._refresh_engine_ui()

    def _refresh_engine_ui(self):
        for k, btn in self._engine_btns.items():
            on = (k == self._sel_engine)
            if on:
                btn.setStyleSheet("""
                    QPushButton { background: rgba(0, 229, 255, 0.16); color: #00e5ff;
                        border: 1.5px solid #00e5ff; border-radius: 4px; font-weight: bold; }
                """)
            else:
                btn.setStyleSheet("""
                    QPushButton { background: #010e1a; color: #5a8fa8;
                        border: 1px solid #144460; border-radius: 4px; }
                    QPushButton:hover { color: #00e5ff; border-color: #00e5ff; }
                """)
        self._gemini_cont.setVisible(self._sel_engine == "gemini_live")
        if hasattr(self, "_piper_cont"):
            self._piper_cont.setVisible(self._sel_engine in ("local_auto", "piper", "os_tts"))
        self._eleven_cont.setVisible(self._sel_engine == "elevenlabs")
        self._fish_cont.setVisible(self._sel_engine == "fish_audio")

    def _on_voice_pick(self, name: str):
        self._sel_voice = name
        self._refresh_voice_btns()

    def _refresh_voice_btns(self):
        for name, b in self._voice_btns.items():
            on = (name == self._sel_voice)
            b.setChecked(on)
            if on:
                b.setStyleSheet("""
                    QPushButton { background: rgba(0, 229, 255, 0.20); color: #00e5ff;
                        border: 1.5px solid #00e5ff; border-radius: 4px; font-weight: bold; }
                """)
            else:
                b.setStyleSheet("""
                    QPushButton { background: #010e1a; color: #5a8fa8;
                        border: 1px solid #144460; border-radius: 4px; }
                    QPushButton:hover { color: #00e5ff; border-color: #00e5ff; }
                """)

    # ── Color Wheel ───────────────────────────────────────────────────────────
    def _set_color(self, hx: str, update_wheel: bool = True, preview: bool = True):
        self._sel_color = hx.strip().lower()
        self._hex_input.blockSignals(True)
        self._hex_input.setText(self._sel_color)
        self._hex_input.blockSignals(False)
        if update_wheel:
            self._wheel.set_color(self._sel_color)
        if preview and self.on_preview:
            self.on_preview(self._sel_color)

    def _on_wheel_pick(self, hx: str):
        self._sel_color = hx
        self._hex_input.blockSignals(True)
        self._hex_input.setText(hx)
        self._hex_input.blockSignals(False)

    def _on_wheel_commit(self, hx: str):
        self._set_color(hx, update_wheel=False)

    def _on_hex_edited(self, text: str):
        t = text.strip().lower()
        if t.startswith("#") and len(t) == 7:
            try:
                int(t[1:], 16)
            except ValueError:
                return
            self._set_color(t, update_wheel=True, preview=True)

    # ── Camera Combo ──────────────────────────────────────────────────────────
    def _populate_cam_combo(self, force: bool = False, async_probe: bool = True):
        try:
            from core.camera_devices import get_cached_cameras
            from memory.config_manager import get_camera_index
            cur_idx = get_camera_index()
        except Exception:
            cur_idx = 0
            get_cached_cameras = lambda: None

        cached = None if force else get_cached_cameras()
        if cached is not None:
            self._on_cam_list_loaded(cached)
            return

        # Populate a fast non-blocking placeholder while probing in the background.
        self._cam_combo.clear()
        label = "Default Camera (0)" if cur_idx == 0 else f"Camera {cur_idx} (this session)"
        self._cam_combo.addItem(label, cur_idx)
        self._cam_combo.setCurrentIndex(0)

        if not async_probe or getattr(self, "_cam_scan_running", False):
            return
        self._cam_scan_running = True
        self._cam_loaded_once = True

        def _worker():
            cams: list[dict] = []
            try:
                from core.camera_devices import list_cameras
                cams = list_cameras(force_refresh=force)
            except Exception:
                cams = []
            if getattr(self, "_alive", False):
                try:
                    self._cam_list_sig.emit(cams)
                except RuntimeError:
                    pass

        threading.Thread(target=_worker, daemon=True, name="bt-settings-cam-scan").start()

    def _on_cam_list_loaded(self, cams: list[dict]):
        self._cam_scan_running = False
        try:
            from memory.config_manager import get_camera_index
            cur_idx = get_camera_index()
            self._cam_combo.clear()
            found_match = False
            for c in (cams or []):
                self._cam_combo.addItem(c["name"], c["index"])
                if cur_idx is not None and c["index"] == cur_idx:
                    self._cam_combo.setCurrentIndex(self._cam_combo.count() - 1)
                    found_match = True
            if not found_match and self._cam_combo.count() > 0:
                self._cam_combo.setCurrentIndex(0)
        except Exception:
            if self._cam_combo.count() == 0:
                self._cam_combo.addItem("Default Camera (0)", 0)

    def _cancel(self):
        if self.on_preview and self._sel_color != self._initial_color:
            self.on_preview(self._initial_color)
        self.hide()

    def _save(self):
        try:
            from memory.config_manager import (
                save_ai_config, save_tts_engine, save_elevenlabs_config, save_fish_audio_config,
                get_camera_index, save_camera_index, save_piper_model_path,
                save_protocol_config, save_global_hotkey, get_global_hotkey,
            )
            name = self._name_input.text().strip() or "BT-7274"
            user = self._user_input.text().strip()

            save_tts_engine(self._sel_engine)
            if hasattr(self, "_piper_path_input"):
                save_piper_model_path(self._piper_path_input.text().strip())
            if self._sel_engine == "elevenlabs":
                save_elevenlabs_config(
                    self._eleven_key_input.text().strip(),
                    self._eleven_voice_input.text().strip(),
                )
            elif self._sel_engine == "fish_audio":
                save_fish_audio_config(
                    self._fish_key_input.text().strip(),
                    self._fish_voice_input.text().strip(),
                )

            if hasattr(self, "_focus_apps_input"):
                apps = [a.strip() for a in self._focus_apps_input.text().split(",") if a.strip()]
                save_protocol_config({
                    "protocol2_apps": apps,
                    "pomodoro_work_min": self._pom_spin.value(),
                    "protocol2_enable_dnd": bool(self._p2_dnd_chk.isChecked()),
                    "protocol3_runaway_cpu_pct": float(self._guard_cpu_spin.value()),
                    "protocol3_ram_pct": float(self._guard_ram_spin.value()),
                    "protocol3_cpu_temp_c": float(self._guard_tmp_spin.value()),
                    "protocol3_break_min": self._guard_brk_spin.value(),
                })
                try:
                    from core.protocols import get_protocol_manager
                    get_protocol_manager().reload_config()
                except Exception:
                    pass
                if callable(getattr(self, "on_protocol_selected", None)):
                    self.on_protocol_selected(self._sel_proto_mode)

            if hasattr(self, "_ai_provider_combo"):
                new_p = self._ai_provider_combo.currentData() or "gemini"
                new_m = self._ai_model_combo.currentText().strip()
                new_u = self._ai_url_input.text().strip()
                new_k = self._ai_key_input.text().strip()
                new_live = bool(self._ai_live_chk.isChecked())
                orig = getattr(self, "_orig_ai_cfg", {})
                changed = (
                    new_p != orig.get("provider")
                    or new_m != orig.get("model")
                    or new_u != orig.get("base_url")
                    or new_k != (orig.get("api_key") or "")
                    or new_live != bool(orig.get("live_voice_enabled", True))
                )
                save_ai_config(
                    provider=new_p,
                    model=new_m,
                    base_url=new_u,
                    api_key=new_k if new_k else None,
                    live_voice_enabled=new_live,
                )
                if changed and callable(getattr(self, "on_backend_changed", None)):
                    self.on_backend_changed()

            if hasattr(self, "_hotkey_input"):
                from core.hotkey import DEFAULT_GLOBAL_HOTKEY
                hk = self._hotkey_input.text().strip() or DEFAULT_GLOBAL_HOTKEY
                if hk != get_global_hotkey():
                    save_global_hotkey(hk)
                    if callable(getattr(self, "on_hotkey_changed", None)):
                        self.on_hotkey_changed(hk)

            if hasattr(self, "_term_pref_input"):
                from memory.config_manager import DEFAULT_KILL_HOTKEY, save_terminal_config
                lo_ms = int(self._term_min_spin.value())
                hi_ms = max(lo_ms, int(self._term_max_spin.value()))
                kill_hk = self._term_kill_input.text().strip() or DEFAULT_KILL_HOTKEY
                save_terminal_config({
                    "preferred_terminal": self._term_pref_input.text().strip(),
                    "char_delay_min_ms": lo_ms,
                    "char_delay_max_ms": hi_ms,
                    "tier2_enter_mode": self._term_enter_combo.currentData() or "hold",
                    "kill_hotkey": kill_hk,
                    "code_safe_indent": bool(self._code_indent_chk.isChecked()) if hasattr(self, "_code_indent_chk") else False,
                    "capture_settle_ms": int(self._cap_settle_spin.value()) if hasattr(self, "_cap_settle_spin") else 220,
                })
                if callable(getattr(self, "on_terminal_config_changed", None)):
                    self.on_terminal_config_changed(kill_hk)

            if hasattr(self, "_workspace_dir_input"):
                from memory.config_manager import save_workspace_output_dir
                save_workspace_output_dir(self._workspace_dir_input.text().strip())

            cur_cam = self._cam_combo.currentData()
            if cur_cam is not None:
                cur_cam = int(cur_cam)
                if cur_cam != get_camera_index():
                    save_camera_index(cur_cam)
                    if callable(getattr(self, 'on_camera_changed', None)):
                        self.on_camera_changed(cur_cam)

            self.saved.emit(name, user, self._sel_color or DEFAULT_UI_COLOR, self._sel_voice)
        except Exception as e:
            print(f"Error saving: {e}")
        self.hide()


class PluginManagerOverlay(QWidget):
    """Floating overlay — lists discovered plugins with per-plugin ON/OFF toggles."""

    _OW = 420

    def __init__(self, plugins: list[dict], parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            PluginManagerOverlay {{
                background: rgba(0, 6, 10, 245);
                border: 1px solid {C.BORDER_B};
                border-radius: 6px;
            }}
        """)
        self.setFixedWidth(self._OW)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 16, 20, 16)
        lay.setSpacing(6)

        hdr = QLabel("🧩  PLUGIN MANAGER")
        hdr.setFont(QFont("Courier New", 12, QFont.Weight.Bold))
        hdr.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        lay.addWidget(hdr)
        sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {C.BORDER}; margin: 2px 0;")
        lay.addWidget(sep)

        if not plugins:
            empty = QLabel("No plugins found in /plugins.")
            empty.setFont(QFont("Courier New", 8))
            empty.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
            lay.addWidget(empty)

        for p in plugins:
            lay.addLayout(self._build_row(p))

        lay.addSpacing(4)
        close_btn = QPushButton("CLOSE")
        close_btn.setFixedHeight(30)
        close_btn.setFont(QFont("Courier New", 9))
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 3px;
            }}
            QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
        """)
        close_btn.clicked.connect(self.hide)
        lay.addWidget(close_btn)
        self.adjustSize()

    def _build_row(self, p: dict) -> QHBoxLayout:
        row = QHBoxLayout(); row.setSpacing(6)

        label_text = p["name"] if p["valid"] else f"{p['name']}  (⚠ {p['file']})"
        lbl = QLabel(label_text)
        lbl.setFont(QFont("Courier New", 8))
        lbl.setStyleSheet(f"color: {C.TEXT if p['valid'] else C.TEXT_DIM}; background: transparent;")
        lbl.setToolTip(p["description"] if p["valid"] else p["error"])
        lbl.setWordWrap(False)
        row.addWidget(lbl, stretch=1)

        btn = QPushButton()
        btn.setFixedSize(72, 24)
        btn.setFont(QFont("Courier New", 7, QFont.Weight.Bold))
        if not p["valid"]:
            btn.setText("BROKEN")
            btn.setEnabled(False)
            btn.setStyleSheet(f"""
                QPushButton {{
                    background: transparent; color: {C.TEXT_DIM};
                    border: 1px solid {C.BORDER}; border-radius: 3px;
                }}
            """)
        else:
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self._style_toggle(btn, p["enabled"])
            btn.clicked.connect(lambda _, name=p["name"], b=btn: self._toggle(name, b))
        row.addWidget(btn)
        return row

    def _style_toggle(self, btn: QPushButton, enabled: bool):
        if enabled:
            btn.setText("ON")
            btn.setStyleSheet(f"""
                QPushButton {{
                    background: #001a08; color: {C.GREEN};
                    border: 1px solid {C.GREEN_D}; border-radius: 3px;
                }}
                QPushButton:hover {{ background: #002010; }}
            """)
        else:
            btn.setText("OFF")
            btn.setStyleSheet(f"""
                QPushButton {{
                    background: transparent; color: {C.TEXT_DIM};
                    border: 1px solid {C.BORDER}; border-radius: 3px;
                }}
                QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
            """)

    def _toggle(self, name: str, btn: QPushButton):
        from memory.config_manager import get_plugin_enabled, save_plugin_enabled
        new_val = not get_plugin_enabled(name)
        save_plugin_enabled(name, new_val)
        self._style_toggle(btn, new_val)


class _HudOverlay(QWidget):
    """Base for the floating panels placed by hand over the HUD.

    They are children of the central widget but sit in no layout, so Qt never
    invalidates the region they occupy when they hide or shrink: the HUD keeps
    painting around them and their last frame stays on screen as a ghost. Any
    overlay positioned with _centre_overlay needs this."""

    def hideEvent(self, e):
        p = self.parentWidget()
        if p is not None:
            # Repaint exactly what we were covering, before we stop covering it.
            p.update(self.geometry())
        super().hideEvent(e)

    def closeEvent(self, e):
        p = self.parentWidget()
        if p is not None:
            p.update(self.geometry())
        super().closeEvent(e)


class ConfirmBanner(_HudOverlay):
    """The gate in front of an action that cannot be taken back.

    The old confirmation was a tool parameter the model filled in itself, which
    means it confirmed its own shutdown requests. This is the interface asking,
    and the answer travels from a human finger to core/confirm.py without the
    model in the loop. Nothing blocks while it is up: the assistant keeps
    talking, so this costs no latency — unlike the old gate, which spent two
    tool round trips on every power command."""

    answered = pyqtSignal(bool)
    _OW = 430

    def __init__(self, title: str, detail: str, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            ConfirmBanner {{
                background: rgba(14, 3, 0, 250);
                border: 1px solid {C.ACC};
                border-radius: 6px;
            }}
        """)
        is_multiline_diff = bool(detail and ("\n" in detail or len(detail) > 160))
        self.setFixedWidth(510 if is_multiline_diff else self._OW)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 16, 20, 16)
        lay.setSpacing(8)

        hdr = QLabel("⚠  DRY-RUN PREVIEW — CONFIRM" if is_multiline_diff else "⚠  CONFIRM")
        hdr.setFont(QFont("Courier New", 11, QFont.Weight.Bold))
        hdr.setStyleSheet(f"color: {C.ACC}; background: transparent;")
        lay.addWidget(hdr)

        ttl = QLabel(title)
        ttl.setWordWrap(True)
        ttl.setFont(QFont("Courier New", 10, QFont.Weight.Bold))
        ttl.setStyleSheet(f"color: {C.TEXT}; background: transparent;")
        lay.addWidget(ttl)

        if detail:
            if is_multiline_diff:
                diff_view = QTextEdit()
                diff_view.setReadOnly(True)
                diff_view.setPlainText(detail)
                diff_view.setFont(QFont("Courier New", 8))
                diff_view.setFixedHeight(min(200, max(90, 20 + 16 * detail.count("\n"))))
                diff_view.setStyleSheet(
                    f"QTextEdit {{ background: #01070e; color: {C.TEXT}; "
                    f"border: 1px solid {C.BORDER}; border-radius: 4px; padding: 6px; }}"
                )
                lay.addWidget(diff_view)
            else:
                dtl = QLabel(detail)
                dtl.setWordWrap(True)
                dtl.setFont(QFont("Courier New", 8))
                dtl.setStyleSheet(f"color: {C.TEXT_MED}; background: transparent;")
                lay.addWidget(dtl)

        row = QHBoxLayout(); row.setSpacing(8)

        yes = QPushButton("▸  CONFIRM")
        yes.setFixedHeight(32)
        yes.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        yes.setCursor(Qt.CursorShape.PointingHandCursor)
        yes.setStyleSheet(f"""
            QPushButton {{ background: transparent; color: {C.ACC};
                border: 1px solid {C.ACC}; border-radius: 3px; }}
            QPushButton:hover {{ background: rgba(255,107,0,40); }}
        """)
        yes.clicked.connect(lambda: self.answered.emit(True))
        row.addWidget(yes)

        no = QPushButton("CANCEL")
        no.setFixedHeight(32)
        no.setFont(QFont("Courier New", 9))
        no.setCursor(Qt.CursorShape.PointingHandCursor)
        no.setStyleSheet(f"""
            QPushButton {{ background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 3px; }}
            QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
        """)
        no.clicked.connect(lambda: self.answered.emit(False))
        row.addWidget(no)
        lay.addLayout(row)

        # Default focus on CANCEL: if someone hits Enter without reading, the
        # safe answer wins.
        no.setDefault(True)
        no.setFocus()


class AudioDeviceOverlay(_HudOverlay):
    """Choose which microphone BT listens to and which speakers it uses.

    Both audio streams used to open with no `device=` at all, so they always
    took the OS default — which on Windows moves by itself the moment a headset
    is plugged in. 'BT can't hear me' is usually 'BT is listening to the
    webcam'."""

    picked = pyqtSignal()      # emitted after Apply, when something changed
    _devices_sig = pyqtSignal(object)
    _OW = 460

    def __init__(self, parent=None):
        super().__init__(parent)
        from core.audio_devices import DEFAULT_LABEL, get_cached_devices, prefetch
        from memory.config_manager import get_input_device, get_output_device

        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            AudioDeviceOverlay {{
                background: rgba(0, 6, 10, 245);
                border: 1px solid {C.BORDER_B};
                border-radius: 6px;
            }}
        """)
        self.setFixedWidth(self._OW)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 16, 20, 16)
        lay.setSpacing(6)

        hdr = QLabel("🎧  AUDIO DEVICES")
        hdr.setFont(QFont("Courier New", 12, QFont.Weight.Bold))
        hdr.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        lay.addWidget(hdr)

        sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {C.BORDER}; margin: 2px 0;")
        lay.addWidget(sep)

        _combo_css = (
            f"QComboBox {{ background: #000d12; color: {C.TEXT}; "
            f"border: 1px solid {C.BORDER}; border-radius: 3px; padding: 4px 8px; }}"
            f"QComboBox:hover {{ border-color: {C.BORDER_B}; }}"
            f"QComboBox QAbstractItemView {{ background: #000d12; color: {C.TEXT}; "
            f"selection-background-color: {C.PRI_GHO}; border: 1px solid {C.BORDER}; }}"
        )

        def _row(label: str, kind: str, current: str) -> QComboBox:
            cap = QLabel(label)
            cap.setFont(QFont("Courier New", 8))
            cap.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
            lay.addWidget(cap)

            box = QComboBox()
            box.setFont(QFont("Courier New", 9))
            box.setFixedHeight(30)
            box.setStyleSheet(_combo_css)
            # Never block the Qt thread on sounddevice enumeration. Serve from cache
            # immediately, and populate asynchronously if the cache is still cold.
            box.addItem(DEFAULT_LABEL, "")
            cached = get_cached_devices(kind)
            if cached is not None:
                for name in cached:
                    box.addItem(name, name)
            idx = box.findData(current) if current else 0
            box.setCurrentIndex(idx if idx >= 0 else 0)
            if current and idx < 0:
                box.addItem(f"{current}  (not connected)" if cached is not None else current, current)
                box.setCurrentIndex(box.count() - 1)
            lay.addWidget(box)
            return box

        self._in_box  = _row("MICROPHONE — what BT-7274 hears you with",
                             "input", get_input_device())
        lay.addSpacing(4)
        self._out_box = _row("SPEAKERS — what BT-7274 talks through",
                             "output", get_output_device())
        self._devices_sig.connect(self._on_devices_loaded)
        if get_cached_devices("input") is None or get_cached_devices("output") is None:
            prefetch(on_done=lambda data: self._devices_sig.emit(data))

        note = QLabel("Applying reconnects the session. Your conversation is kept.")
        note.setWordWrap(True)
        note.setFont(QFont("Courier New", 7))
        note.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
        lay.addSpacing(6)
        lay.addWidget(note)

        row = QHBoxLayout(); row.setSpacing(8)
        ok = QPushButton("▸  APPLY")
        ok.setFixedHeight(32)
        ok.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        ok.setCursor(Qt.CursorShape.PointingHandCursor)
        ok.setStyleSheet(f"""
            QPushButton {{ background: transparent; color: {C.PRI};
                border: 1px solid {C.PRI_DIM}; border-radius: 3px; }}
            QPushButton:hover {{ background: {C.PRI_GHO}; border-color: {C.PRI}; }}
        """)
        ok.clicked.connect(self._apply)
        row.addWidget(ok)

        cancel = QPushButton("CLOSE")
        cancel.setFixedHeight(32)
        cancel.setFont(QFont("Courier New", 9))
        cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        cancel.setStyleSheet(f"""
            QPushButton {{ background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 3px; }}
            QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
        """)
        cancel.clicked.connect(self.hide)
        row.addWidget(cancel)
        lay.addLayout(row)

    def _on_devices_loaded(self, data: dict):
        from core.audio_devices import DEFAULT_LABEL
        from memory.config_manager import get_input_device, get_output_device
        for box, kind, current in (
            (self._in_box, "input", get_input_device()),
            (self._out_box, "output", get_output_device()),
        ):
            selected = box.currentData() if box.count() else current
            box.clear()
            box.addItem(DEFAULT_LABEL, "")
            for name in (data or {}).get(kind, []):
                box.addItem(name, name)
            target = selected if selected is not None else current
            idx = box.findData(target) if target else 0
            box.setCurrentIndex(idx if idx >= 0 else 0)
            if target and idx < 0:
                box.addItem(f"{target}  (not connected)", target)
                box.setCurrentIndex(box.count() - 1)

    def _apply(self):
        from memory.config_manager import (
            get_input_device, get_output_device,
            save_input_device, save_output_device,
        )
        new_in  = self._in_box.currentData()  or ""
        new_out = self._out_box.currentData() or ""
        changed = (new_in != get_input_device()) or (new_out != get_output_device())
        save_input_device(new_in)
        save_output_device(new_out)
        self.hide()
        # Only rebuild the session if something actually moved — a no-op Apply
        # should not cost a reconnect.
        if changed:
            self.picked.emit()


class CameraDeviceOverlay(_HudOverlay):
    """Choose which camera BT-7274 uses for vision, PiP feed, and gesture tracking."""

    picked = pyqtSignal(int)      # emitted after Apply, when camera changed
    _cams_sig = pyqtSignal(object)
    _OW = 460

    def __init__(self, parent=None):
        super().__init__(parent)

        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            CameraDeviceOverlay {{
                background: rgba(0, 6, 10, 245);
                border: 1px solid {C.BORDER_B};
                border-radius: 6px;
            }}
        """)
        self.setFixedWidth(self._OW)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 16, 20, 16)
        lay.setSpacing(6)

        hdr = QLabel("📹  CAMERA DEVICE")
        hdr.setFont(QFont("Courier New", 12, QFont.Weight.Bold))
        hdr.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        lay.addWidget(hdr)

        sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {C.BORDER}; margin: 2px 0;")
        lay.addWidget(sep)

        cap_row = QHBoxLayout()
        cap_lbl = QLabel("PRIMARY WEBCAM — vision, PiP feed, and gesture tracking")
        cap_lbl.setFont(QFont("Courier New", 8))
        cap_lbl.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
        cap_row.addWidget(cap_lbl)
        cap_row.addStretch()

        ref_btn = QPushButton("↻ REFRESH")
        ref_btn.setFixedSize(68, 20)
        ref_btn.setFont(QFont("Courier New", 7, QFont.Weight.Bold))
        ref_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        ref_btn.setStyleSheet(f"""
            QPushButton {{ background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 3px; }}
            QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
        """)
        ref_btn.clicked.connect(lambda: self._refresh_list(True))
        cap_row.addWidget(ref_btn)
        lay.addLayout(cap_row)

        _combo_css = (
            f"QComboBox {{ background: #000d12; color: {C.TEXT}; "
            f"border: 1px solid {C.BORDER}; border-radius: 3px; padding: 4px 8px; }}"
            f"QComboBox:hover {{ border-color: {C.BORDER_B}; }}"
            f"QComboBox QAbstractItemView {{ background: #000d12; color: {C.TEXT}; "
            f"selection-background-color: {C.PRI_GHO}; border: 1px solid {C.BORDER}; }}"
        )
        self._cam_box = QComboBox()
        self._cam_box.setFont(QFont("Courier New", 9))
        self._cam_box.setFixedHeight(30)
        self._cam_box.setStyleSheet(_combo_css)
        lay.addWidget(self._cam_box)

        self._cam_scan_running = False
        self._cams_sig.connect(self._on_cams_loaded)
        self._refresh_list(True)

        note = QLabel("Applying live-switches the active camera feed and gesture tracker.")
        note.setWordWrap(True)
        note.setFont(QFont("Courier New", 7))
        note.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
        lay.addSpacing(6)
        lay.addWidget(note)

        row = QHBoxLayout(); row.setSpacing(8)
        ok = QPushButton("▸  APPLY")
        ok.setFixedHeight(32)
        ok.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        ok.setCursor(Qt.CursorShape.PointingHandCursor)
        ok.setStyleSheet(f"""
            QPushButton {{ background: transparent; color: {C.PRI};
                border: 1px solid {C.PRI_DIM}; border-radius: 3px; }}
            QPushButton:hover {{ background: {C.PRI_GHO}; border-color: {C.PRI}; }}
        """)
        ok.clicked.connect(self._apply)
        row.addWidget(ok)

        cancel = QPushButton("CLOSE")
        cancel.setFixedHeight(32)
        cancel.setFont(QFont("Courier New", 9))
        cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        cancel.setStyleSheet(f"""
            QPushButton {{ background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 3px; }}
            QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
        """)
        cancel.clicked.connect(self.hide)
        row.addWidget(cancel)
        lay.addLayout(row)

    def _refresh_list(self, force: bool = False):
        from core.camera_devices import get_cached_cameras
        from memory.config_manager import get_camera_index
        cur_idx = get_camera_index()
        cached = None if force else get_cached_cameras()
        if cached is not None:
            self._on_cams_loaded(cached)
            return
        self._cam_box.clear()
        if cur_idx is not None:
            self._cam_box.addItem(f"Camera {cur_idx} (this session)", cur_idx)
        else:
            self._cam_box.addItem("Scanning available cameras...", None)
        self._cam_box.setCurrentIndex(0)
        if self._cam_scan_running:
            return
        self._cam_scan_running = True

        def _worker():
            cams: list[dict] = []
            try:
                from core.camera_devices import list_cameras
                cams = list_cameras(force_refresh=force)
            except Exception:
                cams = []
            try:
                self._cams_sig.emit(cams)
            except RuntimeError:
                pass

        threading.Thread(target=_worker, daemon=True, name="bt-cam-overlay-scan").start()

    def _on_cams_loaded(self, cams: list[dict]):
        self._cam_scan_running = False
        from memory.config_manager import get_camera_index
        cur_idx = get_camera_index()
        self._cam_box.clear()
        found_match = False
        for c in (cams or []):
            self._cam_box.addItem(c["name"], c["index"])
            if cur_idx is not None and c["index"] == cur_idx:
                self._cam_box.setCurrentIndex(self._cam_box.count() - 1)
                found_match = True
        if not found_match and self._cam_box.count() > 0:
            self._cam_box.setCurrentIndex(0)

    def _apply(self):
        from memory.config_manager import save_camera_index
        selected = self._cam_box.currentData()
        if selected is None:
            return
        selected = int(selected)
        save_camera_index(selected)
        self.hide()
        self.picked.emit(selected)



class MemoryOverlay(_HudOverlay):
    """Everything BT has stored about you, and when it learned it.

    Memory used to be a 2200-character store that deleted its oldest entries
    when full and mentioned it only on stdout. The cap is gone; this panel is
    the other half of that change — a memory you cannot inspect is a memory you
    cannot trust, and 'delete' has to be something the person can do."""

    _OW = 520

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            MemoryOverlay {{
                background: rgba(0, 6, 10, 246);
                border: 1px solid {C.BORDER_B};
                border-radius: 6px;
            }}
        """)
        self.setFixedWidth(self._OW)

        self._lay = QVBoxLayout(self)
        self._lay.setContentsMargins(20, 16, 20, 16)
        self._lay.setSpacing(5)
        self._rebuild()

    def _clear_layout(self):
        """Take every item out of the layout and detach it from the widget tree
        in this call.

        deleteLater() on its own is not enough: it queues destruction for the
        next event-loop pass, and until then the old rows are still children of
        this widget and still paint — which is what drew half of the previous
        panel over the new one. setParent(None) removes them from the tree now;
        deleteLater() then frees them safely."""
        while self._lay.count():
            item = self._lay.takeAt(0)
            w = item.widget()
            if w is not None:
                # hide() stops it painting in this frame; deleteLater() frees it
                # safely afterwards. setParent(None) would also stop the paint,
                # but it turns the widget into a top-level window for the moment
                # between the two calls, which is not something to leave lying
                # around inside a click handler.
                w.hide()
                w.deleteLater()
                continue
            sub = item.layout()
            if sub is not None:
                while sub.count():
                    si = sub.takeAt(0)
                    sw = si.widget()
                    if sw is not None:
                        sw.hide()
                        sw.deleteLater()
                sub.deleteLater()

    def _settle(self, before):
        """Size the panel to its content, re-centre it, and repaint what the old
        size covered.

        The re-size has to happen here rather than at the end of _rebuild
        because Qt has not polished the freshly-created children at that point,
        so the size hint it would read is the empty-layout one. Measured: a
        first adjustSize() returned 32 px for a panel whose content needed 155,
        and a second call — after the same widgets had been through the event
        loop — returned 155. So this runs twice: once now, once on the next
        turn, from _rebuild.

        The re-centre and the repaint are needed because the overlay is placed
        by hand and is in no layout: shrinking it leaves it off-centre and
        leaves its former pixels on screen, since nothing tells the parent that
        region changed. The repaint has to cover the union of the old and new
        rectangles."""
        self._lay.invalidate()
        self._lay.activate()
        self.updateGeometry()
        self.adjustSize()

        p = self.parentWidget()
        if p is None:
            self.update()
            return
        self.move(max(0, (p.width()  - self.width())  // 2),
                  max(0, (p.height() - self.height()) // 2))
        p.update(before.united(self.geometry()))
        self.update()

    def _rebuild(self):
        before = self.geometry()
        self._clear_layout()

        from memory.memory_manager import all_entries_for_ui

        rows = all_entries_for_ui()

        hdr_row = QHBoxLayout(); hdr_row.setSpacing(6)
        hdr = QLabel("🧠  WHAT BT-7274 REMEMBERS")
        hdr.setFont(QFont("Courier New", 12, QFont.Weight.Bold))
        hdr.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        hdr_row.addWidget(hdr, 1)

        if rows:
            hdr_wipe = QPushButton("🗑  WIPE")
            hdr_wipe.setFixedSize(72, 22)
            hdr_wipe.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
            hdr_wipe.setCursor(Qt.CursorShape.PointingHandCursor)
            hdr_wipe.setToolTip("Clear all stored personal info & memory facts")
            hdr_wipe.setStyleSheet(f"""
                QPushButton {{ background: rgba(255, 23, 68, 0.12); color: {C.RED};
                    border: 1px solid {C.RED}; border-radius: 3px; }}
                QPushButton:hover {{ background: rgba(255, 23, 68, 0.28); color: {C.WHITE}; }}
            """)
            hdr_wipe.clicked.connect(self._wipe_all)
            hdr_row.addWidget(hdr_wipe)

        self._lay.addLayout(hdr_row)

        sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {C.BORDER}; margin: 2px 0;")
        self._lay.addWidget(sep)

        cap = QLabel(f"{len(rows)} stored facts — newest first. "
                     f"Nothing here is sent anywhere; it lives in "
                     f"memory/long_term.json on this machine.")
        cap.setWordWrap(True)
        cap.setFont(QFont("Courier New", 7))
        cap.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
        self._lay.addWidget(cap)

        if not rows:
            empty = QLabel("Nothing stored yet.")
            empty.setFont(QFont("Courier New", 9))
            empty.setStyleSheet(f"color: {C.TEXT_MED}; background: transparent;")
            self._lay.addWidget(empty)
        else:
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFixedHeight(min(420, 34 * len(rows) + 10))
            scroll.setStyleSheet(
                f"QScrollArea {{ border: 1px solid {C.BORDER}; border-radius: 3px; "
                f"background: transparent; }}"
            )
            inner = QWidget()
            ilay  = QVBoxLayout(inner)
            ilay.setContentsMargins(6, 6, 6, 6)
            ilay.setSpacing(3)

            for r in rows:
                line = QHBoxLayout(); line.setSpacing(6)
                txt = QLabel(f"<b>{r['key'].replace('_', ' ')}</b> "
                             f"<span style='color:{C.TEXT_MED}'>— {r['value']}</span>")
                txt.setWordWrap(True)
                txt.setFont(QFont("Courier New", 8))
                txt.setStyleSheet(f"color: {C.TEXT}; background: transparent;")
                line.addWidget(txt, 1)

                meta = QLabel(f"{r['category'][:4]} · {r['updated'] or '—'}")
                meta.setFont(QFont("Courier New", 7))
                meta.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
                line.addWidget(meta)

                rm = QPushButton("✕")
                rm.setFixedSize(20, 20)
                rm.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
                rm.setCursor(Qt.CursorShape.PointingHandCursor)
                rm.setToolTip("Forget this")
                rm.setStyleSheet(f"""
                    QPushButton {{ background: transparent; color: {C.TEXT_DIM};
                        border: 1px solid {C.BORDER}; border-radius: 3px; }}
                    QPushButton:hover {{ color: {C.RED}; border-color: {C.RED}; }}
                """)
                rm.clicked.connect(
                    lambda _=False, c=r["category"], k=r["key"]: self._forget(c, k))
                line.addWidget(rm)

                holder = QWidget()
                holder.setLayout(line)
                ilay.addWidget(holder)

            ilay.addStretch()
            scroll.setWidget(inner)
            self._lay.addWidget(scroll)

        btn_row = QHBoxLayout(); btn_row.setSpacing(8)
        if rows:
            wipe = QPushButton("🗑  WIPE ALL MEMORY")
            wipe.setFixedHeight(30)
            wipe.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
            wipe.setCursor(Qt.CursorShape.PointingHandCursor)
            wipe.setToolTip("Clear all stored personal info & memory facts")
            wipe.setStyleSheet(f"""
                QPushButton {{ background: rgba(255, 23, 68, 0.12); color: {C.RED};
                    border: 1px solid {C.RED}; border-radius: 3px; }}
                QPushButton:hover {{ background: rgba(255, 23, 68, 0.28); color: {C.WHITE}; }}
            """)
            wipe.clicked.connect(self._wipe_all)
            btn_row.addWidget(wipe)

        close = QPushButton("CLOSE")
        close.setFixedHeight(30)
        close.setFont(QFont("Courier New", 9))
        close.setCursor(Qt.CursorShape.PointingHandCursor)
        close.setStyleSheet(f"""
            QPushButton {{ background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 3px; }}
            QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
        """)
        close.clicked.connect(self.hide)
        btn_row.addWidget(close)
        self._lay.addLayout(btn_row)

        self._settle(before)
        # …and again once Qt has polished the new children, because the size
        # hint is not final until then. Harmless when the first pass already
        # got it right: _settle is idempotent.
        QTimer.singleShot(0, lambda g=before: self._settle(g))

    def _wipe_all(self):
        try:
            from memory.memory_manager import save_memory, _empty_memory
            save_memory(_empty_memory())
        except Exception:
            pass
        QTimer.singleShot(0, self._rebuild)

    def _forget(self, category: str, key: str):
        from memory.memory_manager import forget
        forget(key, category)
        # Rebuild on the NEXT event-loop turn, not inside this click handler.
        # The rebuild destroys the very ✕ button that emitted this signal, and
        # Qt is entitled to touch the sender after a slot returns; tearing it
        # down mid-emission is how a widget ends up half-alive on screen.
        QTimer.singleShot(0, self._rebuild)


class ClipboardPanel(QWidget):
    """Disabled: clipboard detection popup removed to keep PROTOCOL lines unobstructed."""

    action_requested = pyqtSignal(str)
    _W, _H = 0, 0

    def __init__(self, parent=None):
        super().__init__(parent)
        self.hide()

    def show_clipboard(self, text: str):
        pass


class PluginSettingsOverlay(QWidget):
    """Floating overlay — renders per-plugin settings forms.

    Fully generic: it iterates the settings schemas a plugin declared via its
    PLUGIN_SETTINGS constant (delivered by PluginRegistry.settings_schemas) and
    builds a form for each. It knows NOTHING about any specific plugin, so the
    core stays clean and plugins remain pure drop-in — install a plugin that
    declares fields (e.g. the 3D-printer suite) and its section appears here;
    install none and this panel simply says there's nothing to configure.
    """

    _test_done = pyqtSignal(str, bool, str)   # namespace, ok, message
    _OW = 460

    def __init__(self, sections: list[dict], parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            PluginSettingsOverlay {{
                background: rgba(0, 6, 10, 245);
                border: 1px solid {C.BORDER_B};
                border-radius: 6px;
            }}
        """)
        self._sections = sections or []
        self._widgets: dict[tuple, object] = {}    # (namespace, key) -> input widget
        self._types:   dict[tuple, str]    = {}     # (namespace, key) -> field type
        self._status_labels: dict[str, QLabel] = {} # namespace -> status QLabel
        self._test_done.connect(self._on_test_done)

        self._fs = (f"QLineEdit {{ background: #000d12; color: {C.TEXT}; "
                    f"border: 1px solid {C.BORDER}; border-radius: 3px; padding: 4px 8px; }}"
                    f"QLineEdit:focus {{ border: 1px solid {C.PRI}; }}")

        root = QVBoxLayout(self)
        root.setContentsMargins(22, 16, 22, 16)
        root.setSpacing(8)

        root.addWidget(self._lbl("⚙  PLUGIN SETTINGS", 12, True))
        sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {C.BORDER}; margin: 2px 0;")
        root.addWidget(sep)

        if not self._sections:
            root.addWidget(self._lbl(
                "No configurable plugins are installed.\nDrop a plugin that needs "
                "settings (like the 3D-printer suite) into the plugins folder and "
                "it will show up here.", 9, color=C.TEXT_DIM))
        else:
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.Shape.NoFrame)
            scroll.setStyleSheet("QScrollArea { background: transparent; }")
            inner = QWidget()
            inner.setStyleSheet("background: transparent;")
            form = QVBoxLayout(inner)
            form.setContentsMargins(0, 0, 6, 0)
            form.setSpacing(6)
            for sec in self._sections:
                self._build_section(form, sec)
            form.addStretch(1)
            scroll.setWidget(inner)
            root.addWidget(scroll, 1)

        # ── bottom buttons ───────────────────────────────────────────────────
        btn_row = QHBoxLayout(); btn_row.setSpacing(8)
        if self._sections:
            save_btn = QPushButton("▸  SAVE")
            save_btn.setFixedHeight(34)
            save_btn.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
            save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            save_btn.setStyleSheet(f"""
                QPushButton {{ background: transparent; color: {C.PRI};
                    border: 1px solid {C.PRI_DIM}; border-radius: 3px; }}
                QPushButton:hover {{ background: {C.PRI_GHO}; border: 1px solid {C.PRI}; }}
            """)
            save_btn.clicked.connect(self._save_all)
            btn_row.addWidget(save_btn)

        close_btn = QPushButton("CLOSE")
        close_btn.setFixedHeight(34)
        close_btn.setFont(QFont("Courier New", 9))
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setStyleSheet(f"""
            QPushButton {{ background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 3px; }}
            QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
        """)
        close_btn.clicked.connect(self.hide)
        btn_row.addWidget(close_btn)
        root.addLayout(btn_row)

    # ── helpers ───────────────────────────────────────────────────────────────
    def _lbl(self, txt, fs=9, bold=False, color=C.PRI,
             align=Qt.AlignmentFlag.AlignLeft):
        w = QLabel(txt); w.setAlignment(align); w.setWordWrap(True)
        w.setFont(QFont("Courier New", fs,
                        QFont.Weight.Bold if bold else QFont.Weight.Normal))
        w.setStyleSheet(f"color: {color}; background: transparent;")
        return w

    def _build_section(self, form: QVBoxLayout, sec: dict):
        ns     = sec.get("namespace") or sec.get("plugin") or "plugin"
        title  = sec.get("title") or ns
        fields = sec.get("fields") or []
        values = sec.get("values") or {}

        form.addSpacing(4)
        form.addWidget(self._lbl(title, 10, True, C.PRI))

        for field in fields:
            if not isinstance(field, dict) or not field.get("key"):
                continue
            key   = field["key"]
            ftype = (field.get("type") or "text").lower()
            label = field.get("label") or key
            default = field.get("default")
            stored  = values.get(key, default)

            form.addWidget(self._lbl(label.upper(), 8, color=C.TEXT_DIM))

            if ftype == "choice":
                w = QComboBox()
                w.addItems([str(o) for o in field.get("options", [])])
                w.setFont(QFont("Courier New", 9))
                w.setFixedHeight(30)
                w.setStyleSheet(
                    f"QComboBox {{ background: #000d12; color: {C.TEXT}; "
                    f"border: 1px solid {C.BORDER}; border-radius: 3px; padding: 2px 8px; }}"
                    f"QComboBox QAbstractItemView {{ background: #000d12; color: {C.TEXT}; "
                    f"selection-background-color: {C.PRI_GHO}; }}")
                if stored is not None:
                    w.setCurrentText(str(stored))
            elif ftype == "toggle":
                w = QPushButton()
                w.setCheckable(True)
                w.setChecked(bool(stored))
                w.setFixedHeight(28)
                w.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
                w.setCursor(Qt.CursorShape.PointingHandCursor)
                self._style_toggle(w)
                w.toggled.connect(lambda _=False, b=w: self._style_toggle(b))
            else:  # text / password
                w = QLineEdit("" if stored is None else str(stored))
                w.setFont(QFont("Courier New", 10))
                w.setFixedHeight(30)
                w.setStyleSheet(self._fs)
                if field.get("placeholder"):
                    w.setPlaceholderText(str(field["placeholder"]))
                if ftype == "password":
                    w.setEchoMode(QLineEdit.EchoMode.Password)

            self._widgets[(ns, key)] = w
            self._types[(ns, key)]   = ftype
            form.addWidget(w)

        # optional test/connect action button + status line
        action = sec.get("action")
        if isinstance(action, dict) and callable(action.get("run")):
            form.addSpacing(2)
            ab = QPushButton(str(action.get("label") or "TEST"))
            ab.setFixedHeight(30)
            ab.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
            ab.setCursor(Qt.CursorShape.PointingHandCursor)
            ab.setStyleSheet(f"""
                QPushButton {{ background: #00091a; color: {C.PRI};
                    border: 1px solid {C.PRI_DIM}; border-radius: 3px; }}
                QPushButton:hover {{ background: {C.PRI_GHO}; border-color: {C.PRI}; }}
            """)
            ab.clicked.connect(lambda _=False, n=ns: self._run_action(n))
            form.addWidget(ab)

        status = self._lbl("", 8, color=C.TEXT_DIM)
        self._status_labels[ns] = status
        form.addWidget(status)

        line = QFrame(); line.setFrameShape(QFrame.Shape.HLine)
        line.setStyleSheet(f"color: {C.BORDER}; margin: 4px 0;")
        form.addWidget(line)

    def _style_toggle(self, btn: QPushButton):
        on = btn.isChecked()
        btn.setText("ON" if on else "OFF")
        if on:
            btn.setStyleSheet(f"QPushButton {{ background: {C.PRI_GHO}; color: {C.PRI}; "
                              f"border: 1px solid {C.PRI}; border-radius: 3px; }}")
        else:
            btn.setStyleSheet(f"QPushButton {{ background: transparent; color: {C.TEXT_MED}; "
                              f"border: 1px solid {C.BORDER}; border-radius: 3px; }}")

    # ── data ──────────────────────────────────────────────────────────────────
    def _gather(self, ns: str) -> dict:
        out = {}
        for (n, key), w in self._widgets.items():
            if n != ns:
                continue
            t = self._types.get((n, key), "text")
            if t == "choice":
                out[key] = w.currentText()
            elif t == "toggle":
                out[key] = w.isChecked()
            else:
                out[key] = w.text().strip()
        return out

    def _save_ns(self, ns: str):
        from memory.config_manager import save_plugin_config
        save_plugin_config(ns, self._gather(ns))

    def _save_all(self):
        for sec in self._sections:
            ns = sec.get("namespace") or sec.get("plugin")
            if ns:
                self._save_ns(ns)
                lbl = self._status_labels.get(ns)
                if lbl:
                    lbl.setText("Saved ✓")
                    lbl.setStyleSheet(f"color: {C.PRI}; background: transparent;")

    def _run_action(self, ns: str):
        sec = next((s for s in self._sections
                    if (s.get("namespace") or s.get("plugin")) == ns), None)
        if not sec:
            return
        run_fn = (sec.get("action") or {}).get("run")
        if not callable(run_fn):
            return
        self._save_ns(ns)                 # persist what the user typed before testing
        values = self._gather(ns)
        lbl = self._status_labels.get(ns)
        if lbl:
            lbl.setText("Testing…")
            lbl.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")

        def worker():
            try:
                res = run_fn(values)
                if isinstance(res, tuple) and len(res) == 2:
                    ok, msg = bool(res[0]), str(res[1])
                else:
                    ok, msg = bool(res), str(res)
            except Exception as e:
                ok, msg = False, str(e)
            self._test_done.emit(ns, ok, msg)

        threading.Thread(target=worker, daemon=True).start()

    def _on_test_done(self, ns: str, ok: bool, msg: str):
        lbl = self._status_labels.get(ns)
        if not lbl:
            return
        lbl.setText(msg)
        color = C.PRI if ok else "#ff6b6b"
        lbl.setStyleSheet(f"color: {color}; background: transparent;")


class FullscreenNewsModal(QWidget):
    """
    Stunning Fullscreen BT Holographic Intelligence Overlay.
    Provides glassmorphic backdrop, glowing neon cybernetic borders, 
    large title, full formatted story text, inside navigation arrows, and close button.
    """
    closed = pyqtSignal()
    prev_requested = pyqtSignal()
    next_requested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            FullscreenNewsModal {{
                background: rgba(0, 8, 14, 0.96);
                border: 2px solid {C.PRI};
                border-radius: 8px;
            }}
        """)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 14, 18, 14)
        lay.setSpacing(10)

        # Header bar
        hdr = QHBoxLayout()
        icon = QLabel("◈")
        icon.setFont(QFont("Courier New", 12, QFont.Weight.Bold))
        icon.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        hdr.addWidget(icon)

        title_badge = QLabel("J.A.R.V.I.S INTELLIGENCE ARCHIVE — FULLSCREEN INTEL")
        title_badge.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        title_badge.setStyleSheet(f"color: {C.PRI}; background: transparent; letter-spacing: 2px;")
        hdr.addWidget(title_badge)
        hdr.addStretch()

        self._counter_lbl = QLabel("[ 1 / 1 ]")
        self._counter_lbl.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        self._counter_lbl.setStyleSheet(f"color: {C.ACC2}; background: transparent;")
        hdr.addWidget(self._counter_lbl)

        hdr.addSpacing(10)
        close_btn = QPushButton("✕  CLOSE (ESC)")
        close_btn.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setStyleSheet(f"""
            QPushButton {{
                background: rgba(255, 51, 85, 0.15); color: {C.RED};
                border: 1px solid {C.RED}; border-radius: 4px; padding: 4px 10px;
            }}
            QPushButton:hover {{
                background: {C.RED}; color: #ffffff;
            }}
        """)
        close_btn.clicked.connect(self.hide_modal)
        hdr.addWidget(close_btn)
        lay.addLayout(hdr)

        # Main Article Title
        self._title_lbl = QLabel("")
        self._title_lbl.setFont(QFont("Segoe UI", 14, QFont.Weight.Bold))
        self._title_lbl.setStyleSheet(f"color: {C.WHITE}; background: transparent; padding: 4px 0;")
        self._title_lbl.setWordWrap(True)
        lay.addWidget(self._title_lbl)

        # Body row with inside navigation arrows
        body_row = QHBoxLayout()
        body_row.setSpacing(10)

        prev_btn = QPushButton("◀\n\nP\nR\nE\nV")
        prev_btn.setFixedWidth(38)
        prev_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        prev_btn.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        prev_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        prev_btn.setStyleSheet(f"""
            QPushButton {{
                background: rgba(0, 19, 30, 0.85); color: {C.PRI};
                border: 1px solid {C.BORDER_B}; border-radius: 5px;
            }}
            QPushButton:hover {{
                background: {C.PRI_GHO}; color: {C.WHITE}; border-color: {C.PRI};
            }}
        """)
        prev_btn.clicked.connect(self.prev_requested.emit)
        body_row.addWidget(prev_btn)

        self._text_edit = QTextEdit()
        self._text_edit.setReadOnly(True)
        self._text_edit.setFont(QFont("Segoe UI", 11))
        self._text_edit.setStyleSheet(f"""
            QTextEdit {{
                background: rgba(0, 10, 18, 0.80);
                color: {C.TEXT};
                border: 1px solid {C.BORDER};
                border-radius: 6px;
                padding: 14px 18px;
                line-height: 1.6;
            }}
            QScrollBar:vertical {{
                background: {C.BG}; width: 8px; border: none;
            }}
            QScrollBar::handle:vertical {{
                background: {C.BORDER_B}; border-radius: 4px; min-height: 24px;
            }}
        """)
        body_row.addWidget(self._text_edit)

        next_btn = QPushButton("▶\n\nN\nE\nX\nT")
        next_btn.setFixedWidth(38)
        next_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        next_btn.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        next_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        next_btn.setStyleSheet(f"""
            QPushButton {{
                background: rgba(0, 19, 30, 0.85); color: {C.PRI};
                border: 1px solid {C.BORDER_B}; border-radius: 5px;
            }}
            QPushButton:hover {{
                background: {C.PRI_GHO}; color: {C.WHITE}; border-color: {C.PRI};
            }}
        """)
        next_btn.clicked.connect(self.next_requested.emit)
        body_row.addWidget(next_btn)

        lay.addLayout(body_row)
        self.hide()

    def show_article(self, title: str, body: str, index: int = 1, total: int = 1):
        self._title_lbl.setText(title)
        self._text_edit.setPlainText(body)
        self._text_edit.moveCursor(self._text_edit.textCursor().MoveOperation.Start)
        self._counter_lbl.setText(f"[ {index} / {total} ]")
        self.show()
        self.raise_()

    def hide_modal(self):
        self.hide()
        self.closed.emit()


class TerminalExecutionCard(QWidget):
    """Live transparency card displayed in the HUD during terminal diagnostics,
    character-by-character typing, Enter gating, verification, or emergency abort."""

    abort_clicked = pyqtSignal()
    approve_clicked = pyqtSignal()
    ctrl_c_clicked = pyqtSignal()
    dismiss_clicked = pyqtSignal()
    copy_fallback_clicked = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("TermExecCard")
        self.setStyleSheet("""
            QWidget#TermExecCard {
                background: rgba(2, 13, 24, 240);
                border: 1.5px solid #144460;
                border-radius: 8px;
            }
        """)
        self._last_cmd = ""

        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(6)

        # Header: Phase pill + Risk Tier badge + Retry badge + Dismiss
        hdr = QHBoxLayout()
        hdr.setSpacing(6)

        self._phase_pill = QLabel("IDLE")
        self._phase_pill.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        self._phase_pill.setStyleSheet(
            "background: rgba(0,229,255,0.14); color: #00e5ff; border: 1px solid #00e5ff; border-radius: 3px; padding: 2px 7px;"
        )
        hdr.addWidget(self._phase_pill)

        self._risk_badge = QLabel("SAFE")
        self._risk_badge.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        self._risk_badge.setStyleSheet(
            "background: rgba(0,255,136,0.12); color: #00ff88; border: 1px solid #00ff88; border-radius: 3px; padding: 2px 7px;"
        )
        hdr.addWidget(self._risk_badge)

        self._retry_lbl = QLabel("")
        self._retry_lbl.setFont(QFont("Courier New", 7, QFont.Weight.Bold))
        self._retry_lbl.setStyleSheet("color: #6ba3b8; background: transparent;")
        self._retry_lbl.setVisible(False)
        hdr.addWidget(self._retry_lbl)

        hdr.addStretch()

        self._close_btn = QPushButton("✕")
        self._close_btn.setFixedSize(20, 20)
        self._close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._close_btn.setToolTip("Dismiss terminal card")
        self._close_btn.setStyleSheet(
            "QPushButton { background: transparent; color: #5a8fa8; border: 1px solid #144460; border-radius: 3px; }"
            "QPushButton:hover { color: #ffffff; border-color: #00e5ff; }"
        )
        self._close_btn.clicked.connect(self.dismiss_clicked.emit)
        hdr.addWidget(self._close_btn)
        lay.addLayout(hdr)

        # Command display line
        self._cmd_lbl = QLabel("")
        self._cmd_lbl.setWordWrap(True)
        self._cmd_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._cmd_lbl.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        self._cmd_lbl.setStyleSheet(
            "background: #01070e; color: #e0f7fc; border: 1px solid #10344c; border-radius: 4px; padding: 5px 8px;"
        )
        lay.addWidget(self._cmd_lbl)

        # Explanation + Rollback / Diagnostic / Setup hint line
        self._explain_lbl = QLabel("")
        self._explain_lbl.setWordWrap(True)
        self._explain_lbl.setFont(QFont("Segoe UI", 8))
        self._explain_lbl.setStyleSheet("color: #b8e4f0; background: transparent;")
        lay.addWidget(self._explain_lbl)

        self._rollback_lbl = QLabel("")
        self._rollback_lbl.setWordWrap(True)
        self._rollback_lbl.setFont(QFont("Segoe UI", 7))
        self._rollback_lbl.setStyleSheet("color: #ffaa00; background: transparent;")
        self._rollback_lbl.setVisible(False)
        lay.addWidget(self._rollback_lbl)

        # Controls row: STOP + APPROVE/ENTER + CTRL+C + Fallback Copy
        btn_row = QHBoxLayout()
        btn_row.setSpacing(6)

        self._stop_btn = QPushButton("■  ABORT / STOP (Esc×2)")
        self._stop_btn.setFixedHeight(26)
        self._stop_btn.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        self._stop_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._stop_btn.setStyleSheet(
            "QPushButton { background: rgba(255,23,68,0.18); color: #ff4d6d; border: 1.5px solid #ff1744; border-radius: 4px; padding: 0 10px; }"
            "QPushButton:hover { background: rgba(255,23,68,0.34); color: #ffffff; }"
        )
        self._stop_btn.clicked.connect(self.abort_clicked.emit)
        btn_row.addWidget(self._stop_btn)

        self._approve_btn = QPushButton("▸  APPROVE / ENTER")
        self._approve_btn.setFixedHeight(26)
        self._approve_btn.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        self._approve_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._approve_btn.setStyleSheet(
            "QPushButton { background: rgba(0,255,136,0.14); color: #00ff88; border: 1.5px solid #00ff88; border-radius: 4px; padding: 0 10px; }"
            "QPushButton:hover { background: rgba(0,255,136,0.28); color: #ffffff; }"
        )
        self._approve_btn.clicked.connect(self.approve_clicked.emit)
        btn_row.addWidget(self._approve_btn)

        self._ctrlc_btn = QPushButton("⚡ SEND CTRL+C")
        self._ctrlc_btn.setFixedHeight(26)
        self._ctrlc_btn.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        self._ctrlc_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._ctrlc_btn.setStyleSheet(
            "QPushButton { background: #010e1a; color: #ffaa00; border: 1px solid #ffaa00; border-radius: 4px; padding: 0 8px; }"
            "QPushButton:hover { background: rgba(255,170,0,0.18); }"
        )
        self._ctrlc_btn.clicked.connect(self.ctrl_c_clicked.emit)
        btn_row.addWidget(self._ctrlc_btn)

        self._copy_btn = QPushButton("📋 COPY CMD")
        self._copy_btn.setFixedHeight(26)
        self._copy_btn.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        self._copy_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._copy_btn.setToolTip("Copy command manually only when compositor blocks input injection")
        self._copy_btn.setStyleSheet(
            "QPushButton { background: #010e1a; color: #00e5ff; border: 1px solid #00e5ff; border-radius: 4px; padding: 0 8px; }"
            "QPushButton:hover { background: rgba(0,229,255,0.18); }"
        )
        self._copy_btn.clicked.connect(lambda: self.copy_fallback_clicked.emit(self._last_cmd))
        self._copy_btn.setVisible(False)
        btn_row.addWidget(self._copy_btn)

        btn_row.addStretch()
        lay.addLayout(btn_row)
        self.setVisible(False)

    def apply_snapshot(self, snap) -> None:
        phase = str(getattr(snap, "phase", "IDLE") or "IDLE").upper()
        if phase == "IDLE":
            self.setVisible(False)
            return

        self.setVisible(True)
        cmd = str(getattr(snap, "command", "") or "")
        self._last_cmd = cmd
        tier = int(getattr(snap, "risk_tier", 1) or 1)
        badge = str(getattr(snap, "risk_badge", "SAFE") or "SAFE").upper()
        explain = str(getattr(snap, "explanation", "") or "")
        rollback = str(getattr(snap, "rollback_note", "") or "")
        setup_hint = str(getattr(snap, "setup_hint", "") or "")
        typed_prev = str(getattr(snap, "typed_preview", "") or "")
        c_typed = int(getattr(snap, "chars_typed", 0) or 0)
        c_total = int(getattr(snap, "total_chars", 0) or 0)
        cd = float(getattr(snap, "countdown_sec", 0.0) or 0.0)
        retry_i = int(getattr(snap, "retry_count", 0) or 0)
        max_r = int(getattr(snap, "max_retries", 3) or 3)

        phase_txt = f"{phase} ({cd:.1f}s)" if (phase == "AWAITING ENTER" and cd > 0) else phase
        if phase == "TYPING" and c_total > 0:
            phase_txt = f"TYPING {c_typed}/{c_total}"
        self._phase_pill.setText(phase_txt)

        ph_colors = {
            "DIAGNOSING": ("#00e5ff", "rgba(0,229,255,0.14)"),
            "PLANNING": ("#00e5ff", "rgba(0,229,255,0.14)"),
            "TYPING": ("#ffaa00", "rgba(255,170,0,0.16)"),
            "AWAITING ENTER": ("#ffaa00", "rgba(255,170,0,0.22)"),
            "VERIFYING": ("#00e5ff", "rgba(0,229,255,0.14)"),
            "COMPLETED": ("#00ff88", "rgba(0,255,136,0.14)"),
            "ABORTED": ("#ff4d6d", "rgba(255,23,68,0.20)"),
            "FALLBACK_HUD": ("#ffaa00", "rgba(255,170,0,0.18)"),
        }
        p_fg, p_bg = ph_colors.get(phase, ("#00e5ff", "rgba(0,229,255,0.14)"))
        self._phase_pill.setStyleSheet(
            f"background: {p_bg}; color: {p_fg}; border: 1px solid {p_fg}; border-radius: 3px; padding: 2px 7px;"
        )

        if tier >= 3 or badge == "PRIVILEGED":
            r_fg, r_bg = "#ff4d6d", "rgba(255,23,68,0.16)"
        elif tier == 2 or badge == "STANDARD":
            r_fg, r_bg = "#ffaa00", "rgba(255,170,0,0.14)"
        else:
            r_fg, r_bg = "#00ff88", "rgba(0,255,136,0.12)"
        self._risk_badge.setText(badge)
        self._risk_badge.setStyleSheet(
            f"background: {r_bg}; color: {r_fg}; border: 1px solid {r_fg}; border-radius: 3px; padding: 2px 7px;"
        )

        if retry_i > 0:
            self._retry_lbl.setText(f"RETRY {retry_i}/{max_r}")
            self._retry_lbl.setVisible(True)
        else:
            self._retry_lbl.setVisible(False)

        if cmd:
            if phase == "TYPING" and typed_prev:
                self._cmd_lbl.setText(f"$ {typed_prev}▌")
            else:
                self._cmd_lbl.setText(f"$ {cmd}")
            self._cmd_lbl.setVisible(True)
        else:
            self._cmd_lbl.setVisible(False)

        self._explain_lbl.setText(explain or "Terminal agent active.")

        note_parts = []
        if rollback and (tier >= 3 or phase in ("AWAITING ENTER", "TYPING", "FALLBACK_HUD")):
            note_parts.append(f"Rollback: {rollback}")
        if setup_hint and phase == "FALLBACK_HUD":
            note_parts.append(setup_hint)
        note_str = "\n".join(note_parts)
        self._rollback_lbl.setText(note_str)
        self._rollback_lbl.setVisible(bool(note_str))

        is_live = phase in ("DIAGNOSING", "PLANNING", "TYPING", "AWAITING ENTER", "VERIFYING")
        self._stop_btn.setVisible(is_live)
        self._approve_btn.setVisible(phase == "AWAITING ENTER")
        self._ctrlc_btn.setVisible(phase in ("TYPING", "AWAITING ENTER", "VERIFYING", "COMPLETED"))
        self._copy_btn.setVisible(phase == "FALLBACK_HUD" and bool(cmd))
        self._close_btn.setVisible(not is_live or phase == "AWAITING ENTER")


class FileActionCard(QWidget):
    """Compact HUD card shown after file creation, edit, conversion, or organization."""

    open_clicked = pyqtSignal(str)
    reveal_clicked = pyqtSignal(str)
    undo_clicked = pyqtSignal(str, str)   # (backup_id, file_path)
    dismiss_clicked = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("FileActionCard")
        self.setStyleSheet("""
            QWidget#FileActionCard {
                background: rgba(2, 16, 28, 242);
                border: 1.5px solid #00a896;
                border-radius: 8px;
            }
        """)
        self._file_path = ""
        self._backup_id = ""

        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(5)

        hdr = QHBoxLayout(); hdr.setSpacing(6)
        self._kind_badge = QLabel("FILE CREATED")
        self._kind_badge.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        self._kind_badge.setStyleSheet(
            "background: rgba(0,255,136,0.14); color: #00ff88; border: 1px solid #00ff88; border-radius: 3px; padding: 2px 7px;"
        )
        hdr.addWidget(self._kind_badge)

        self._name_lbl = QLabel("")
        self._name_lbl.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
        self._name_lbl.setStyleSheet("color: #ffffff; background: transparent;")
        hdr.addWidget(self._name_lbl, 1)

        close_b = QPushButton("✕")
        close_b.setFixedSize(20, 20)
        close_b.setCursor(Qt.CursorShape.PointingHandCursor)
        close_b.setStyleSheet(
            "QPushButton { background: transparent; color: #5a8fa8; border: 1px solid #144460; border-radius: 3px; }"
            "QPushButton:hover { color: #ffffff; border-color: #00e5ff; }"
        )
        close_b.clicked.connect(self.dismiss_clicked.emit)
        hdr.addWidget(close_b)
        lay.addLayout(hdr)

        self._path_lbl = QLabel("")
        self._path_lbl.setWordWrap(True)
        self._path_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._path_lbl.setFont(QFont("Courier New", 7))
        self._path_lbl.setStyleSheet("color: #7eb8cf; background: transparent;")
        lay.addWidget(self._path_lbl)

        self._summary_lbl = QLabel("")
        self._summary_lbl.setWordWrap(True)
        self._summary_lbl.setFont(QFont("Segoe UI", 8))
        self._summary_lbl.setStyleSheet("color: #d0f4fc; background: transparent;")
        lay.addWidget(self._summary_lbl)

        row = QHBoxLayout(); row.setSpacing(6)
        _btn_css = (
            "QPushButton {{ background: {bg}; color: {fg}; border: 1px solid {fg}; border-radius: 4px; padding: 0 10px; }}"
            "QPushButton:hover {{ background: {hov}; color: #ffffff; }}"
        )

        self._open_btn = QPushButton("▸  OPEN FILE")
        self._open_btn.setFixedHeight(25)
        self._open_btn.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        self._open_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._open_btn.setStyleSheet(_btn_css.format(bg="rgba(0,229,255,0.12)", fg="#00e5ff", hov="rgba(0,229,255,0.28)"))
        self._open_btn.clicked.connect(lambda: self.open_clicked.emit(self._file_path))
        row.addWidget(self._open_btn)

        self._reveal_btn = QPushButton("📂  SHOW IN FOLDER")
        self._reveal_btn.setFixedHeight(25)
        self._reveal_btn.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        self._reveal_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._reveal_btn.setStyleSheet(_btn_css.format(bg="#010e1a", fg="#88c0d0", hov="rgba(0,229,255,0.16)"))
        self._reveal_btn.clicked.connect(lambda: self.reveal_clicked.emit(self._file_path))
        row.addWidget(self._reveal_btn)

        self._undo_btn = QPushButton("↩  UNDO EDIT")
        self._undo_btn.setFixedHeight(25)
        self._undo_btn.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        self._undo_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._undo_btn.setStyleSheet(_btn_css.format(bg="rgba(255,170,0,0.12)", fg="#ffaa00", hov="rgba(255,170,0,0.26)"))
        self._undo_btn.clicked.connect(lambda: self.undo_clicked.emit(self._backup_id, self._file_path))
        row.addWidget(self._undo_btn)

        row.addStretch()
        lay.addLayout(row)
        self.setVisible(False)

    def apply_event(self, ev) -> None:
        fpath = str(getattr(ev, "file_path", "") or "")
        if not fpath:
            self.setVisible(False)
            return
        self._file_path = fpath
        self._backup_id = str(getattr(ev, "backup_id", "") or "")
        kind = str(getattr(ev, "action_kind", "created") or "created").upper()
        lock_warn = str(getattr(ev, "lock_warning", "") or "")

        badge_colors = {
            "CREATED": ("#00ff88", "rgba(0,255,136,0.14)"),
            "EDITED": ("#00e5ff", "rgba(0,229,255,0.14)"),
            "CONVERTED": ("#38bdf8", "rgba(56,189,248,0.14)"),
            "ORGANIZED": ("#ffaa00", "rgba(255,170,0,0.14)"),
            "RESTORED": ("#a78bfa", "rgba(167,139,250,0.14)"),
        }
        fg, bg = badge_colors.get(kind, ("#00e5ff", "rgba(0,229,255,0.14)"))
        if lock_warn:
            fg, bg = "#ffaa00", "rgba(255,170,0,0.18)"

        self._kind_badge.setText(f"FILE {kind}" + (" (LOCK SIDECAR)" if lock_warn else ""))
        self._kind_badge.setStyleSheet(
            f"background: {bg}; color: {fg}; border: 1px solid {fg}; border-radius: 3px; padding: 2px 7px;"
        )
        self._name_lbl.setText(str(getattr(ev, "filename", "") or Path(fpath).name))
        self._path_lbl.setText(fpath)
        self._summary_lbl.setText(str(getattr(ev, "summary", "") or ""))
        self._open_btn.setVisible(os.path.isfile(fpath) or os.path.isdir(fpath))
        self._undo_btn.setVisible(kind != "RESTORED")
        self.setVisible(True)


class MainWindow(QMainWindow):
    _log_sig        = pyqtSignal(str)
    _state_sig      = pyqtSignal(str)
    _content_sig    = pyqtSignal(str, str)   # (title, text) — thread-safe content display
    _reconfig_sig   = pyqtSignal()           # trigger setup overlay from any thread
    _camera_sig     = pyqtSignal(bytes)      # show camera frame preview (small overlay)
    _cam_stream_sig = pyqtSignal(bool)       # True=start live stream, False=stop
    _cam_frame_sig  = pyqtSignal(bytes)      # live camera frame → HUD area
    _clipboard_sig  = pyqtSignal(str)        # clipboard text changed (thread-safe)
    _confirm_sig    = pyqtSignal(str, str)   # (title, detail) — irreversible-action gate
    _confirm_hide_sig = pyqtSignal()
    _wake_dl_sig    = pyqtSignal(bool, str)  # wake-word install finished (ok, message)
    _quiz_sig       = pyqtSignal(str, object, object)  # (topic, questions, grader)
    _quiz_hide_sig  = pyqtSignal()
    _review_sig     = pyqtSignal(str, str, object, object)  # document review payload
    _gesture_swipe_sig = pyqtSignal(str)       # "left" | "right" | "up" | "down"
    _gesture_zoom_sig  = pyqtSignal(float)     # scale factor from 2-hand gesture
    _gesture_pan_sig   = pyqtSignal(float, float) # (dx, dy) avatar look pan
    _finger_pointer_sig = pyqtSignal(float, float, str) # (norm_x, norm_y, action: "move"|"open_2finger"|"release")
    _news_cmd_sig       = pyqtSignal(str, int)          # ("close"|"open", index)
    _pip_np_frame_sig   = pyqtSignal(object)            # BGR numpy frame for pilot PIP overlay
    _pip_status_sig     = pyqtSignal(str, bool)         # (message, is_error) from Live HUD worker thread
    _gesture_feedback_sig = pyqtSignal(str)           # thread-safe gesture action HUD banner
    _gesture_state_sig  = pyqtSignal(str, str, int)     # (state, detail, generation) from GestureTracker
    _cam_state_sig      = pyqtSignal(str, str)          # kept for compatibility
    _disable_gestures_sig = pyqtSignal()                # closed fist -> thread-safe gesture disable
    _sleep_sig          = pyqtSignal(bool)              # low-power standby mode toggle (thread-safe)
    _toggle_gestures_sig = pyqtSignal(object)          # thread-safe gesture toggle (bool | None)
    _hotkey_sig         = pyqtSignal()                  # global HUD toggle hotkey pressed
    _mute_hotkey_sig    = pyqtSignal()                  # global mute/unmute hotkey (Alt+Shift+M) pressed
    _show_bt_sig        = pyqtSignal(object, str)       # (jpg_bytes_or_None, err_msg) from Show BT capture
    _show_bt_hk_sig     = pyqtSignal()                  # Show BT hotkey triggered from global hook
    _proto_mode_sig     = pyqtSignal(int, object)       # (mode, ProtocolMeta)
    _pomodoro_sig       = pyqtSignal(object)            # PomodoroState
    _guard_sig          = pyqtSignal(object)            # GuardWarning
    _screen_cap_sig     = pyqtSignal(bytes, str)        # captured screenshot (bytes, mime) -> main thread
    _ctx_cap_sig        = pyqtSignal(object)            # captured external CTX dict -> main thread
    _term_exec_sig      = pyqtSignal(object)            # TerminalExecutionSnapshot -> HUD card
    _file_action_sig    = pyqtSignal(object)            # FileActionEvent -> HUD file card
    _external_hide_sig  = pyqtSignal()                  # thread-safe HUD hide for capture/typing
    _external_restore_sig = pyqtSignal()                # thread-safe HUD restore after capture/abort
    _status_toast_sig   = pyqtSignal(str)               # thread-safe non-blocking HUD toast
    _p2a_state_sig      = pyqtSignal(object, object)    # (PointToAskState, CropRect|None) -> main thread
    _p2a_vision_sig     = pyqtSignal(bytes, str)        # (jpeg_bytes, mime) -> main thread
    _p2a_hide_sig       = pyqtSignal()                  # hide overlay safely on main thread
    _p2a_flash_sig      = pyqtSignal()                  # flash border fade safely on main thread
    _vision_fallback_sig = pyqtSignal(str, object, str, object)  # (cur_model, alt_cfg, retry_text, retry_images)
    _cap_hide_sig       = pyqtSignal(object)            # (threading.Event) hide windows for Win32 fallback capture
    _cap_restore_sig    = pyqtSignal()                  # restore windows after Win32 fallback capture
    _skill_pill_sig     = pyqtSignal(str, str)          # (skill_name, display_name) active skill pill update


    def __init__(self, face_path: str):
        super().__init__()
        self._face_path = face_path

        # Load customization from config
        _cfg = _read_full_config()
        self._assistant_name: str = (_cfg.get("assistant_name") or "BT-7274").strip()
        _display = self._assistant_name.upper()

        # Apply the saved UI colour BEFORE panels/stylesheets are built
        _ui_color = (_cfg.get("ui_color") or "").strip()
        if _ui_color and _ui_color.lower() != DEFAULT_UI_COLOR:
            apply_ui_accent(_ui_color)

        self.setWindowTitle(f"SRS // {_display} — {APP_PROTOCOL}")
        self.setWindowFlags(self.windowFlags() | Qt.WindowType.FramelessWindowHint)
        self.setMinimumSize(_MIN_W, _MIN_H)
        self.resize(_DEFAULT_W, _DEFAULT_H)

        scr_obj = QApplication.primaryScreen()
        if scr_obj is not None:
            screen = scr_obj.availableGeometry()
            self.move(
                screen.x() + max(0, (screen.width() - _DEFAULT_W) // 2),
                screen.y() + 8,
            )
        _metrics.ensure_started()

        self.on_text_command   = None
        self.on_rich_command   = None   # callable: (payload: dict) -> None (text + context + image)
        self.on_interrupt      = None   # callable: () -> None — stop BT mid-speech
        self.on_voice_change   = None   # callable: () -> None — rebuild session with new voice
        self.on_audio_device_change = None  # callable: () -> None — reopen audio streams
        self.on_backend_changed = None  # callable: () -> None — AI backend/key updated
        self.on_protocol_changed = None # callable: (mode: int) -> None
        self.on_voice_output_toggled = None  # callable: (enabled: bool) -> None
        self._force_quit       = False
        self._pending_context: dict | None = None
        self._pending_image: tuple[bytes, str] | None = None
        self._hotkey_mgr       = None
        self._hotkey_shortcut  = None
        self._mute_hotkey_mgr  = None
        self._mute_hotkey_sc   = None
        self._last_mute_hk     = 0.0
        self._show_bt_hk_mgr   = None
        self._show_bt_sc       = None
        self._show_bt_overlay  = None
        self._show_bt_inflight = False
        self._last_show_bt_hk  = 0.0
        self._live_hud_active  = False
        self._live_hud_stop    = threading.Event()
        self._live_hud_thread  = None
        self._live_hud_closing = False
        self._tray_icon        = None
        self._guard_banner     = None
        self._confirm_overlay  = None   # live ConfirmBanner, if one is on screen
        self.get_plugins       = None   # callable: () -> list[dict], set by BTLive
        self.get_plugin_settings = None # callable: () -> list[dict] settings schemas, set by BTLive
        self.on_wake_toggle    = None   # callable: (enable: bool) -> str, set by BTLive
        self.on_wake_manual    = None   # callable: () -> None — manual sleep/wake
        self.on_push_to_talk   = None   # callable: (enable: bool) -> str scope
        self.ptt_hold          = None   # callable: (held: bool) -> None — windowed chord
        self.wake_get_state    = None   # callable: () -> dict {enabled, awake, ready}
        self.on_sleep_toggle   = None   # callable: () -> bool
        self.on_wake_clicked   = None   # callable: () -> None
        self.enter_sleep_mode  = None   # callable: (reason, from_voice_tool) -> None
        self.exit_sleep_mode   = None   # callable: (reason) -> None
        self.toggle_sleep_mode = None   # callable: () -> bool
        self._muted            = False
        self._current_file: str | None = None
        self._customize_overlay: CustomizeOverlay | None = None

        central = QWidget()
        central.setStyleSheet(f"background: {C.BG};")
        self.setCentralWidget(central)

        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # 1. Custom Title Bar
        self._title_bar = CustomTitleBar(title=f"SRS // {_display} — {APP_PROTOCOL}", parent=self)
        root.addWidget(self._title_bar)

        # 2. Header Row
        root.addWidget(self._build_header())

        # 3. Main 3-Column Body
        body = QHBoxLayout()
        body.setContentsMargins(8, 4, 8, 4)
        body.setSpacing(8)

        self._left_panel = self._build_left_panel()
        body.addWidget(self._left_panel, stretch=0)

        # Center column: HUD + resizable content panel via QSplitter
        self.hud = HudCanvas(face_path, _display)
        self.hud.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.hud.on_card_click = self._on_floating_card_clicked
        self.hud.on_wake_clicked = self._on_hud_wake_clicked
        self._content_panel = self._build_content_panel()
        self._quiz_panel = self._build_quiz_panel()

        # Live camera container — replaces HUD when camera stream is active
        _cam_cont = QWidget()
        _cam_cont.setStyleSheet("background: #000308;")
        _cam_v = QVBoxLayout(_cam_cont)
        _cam_v.setContentsMargins(0, 0, 0, 0)
        _cam_v.setSpacing(0)
        _cam_hdr = QHBoxLayout()
        _cam_hdr.setContentsMargins(8, 5, 8, 5)
        _cam_title = QLabel("◈  CAMERA FEED")
        _cam_title.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        _cam_title.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        _cam_hdr.addWidget(_cam_title)
        _cam_hdr.addStretch()
        _cam_x = QPushButton("✕  CLOSE")
        _cam_x.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        _cam_x.setCursor(Qt.CursorShape.PointingHandCursor)
        _cam_x.setStyleSheet(f"""
            QPushButton {{
                color: {C.TEXT_DIM}; background: transparent;
                border: none; padding: 2px 6px;
            }}
            QPushButton:hover {{ color: {C.PRI}; }}
        """)
        _cam_x.clicked.connect(self.stop_camera_stream)
        _cam_hdr.addWidget(_cam_x)
        _cam_v.addLayout(_cam_hdr)
        self._cam_live_lbl = QLabel()
        self._cam_live_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._cam_live_lbl.setStyleSheet("background: transparent;")
        self._cam_live_lbl.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )
        _cam_v.addWidget(self._cam_live_lbl, stretch=1)

        # Stack: 0 = animated HUD, 1 = live camera
        self._hud_cam_stack = QStackedWidget()
        self._hud_cam_stack.addWidget(self.hud)
        self._hud_cam_stack.addWidget(_cam_cont)

        self._center_split = QSplitter(Qt.Orientation.Vertical)
        self._center_split.setStyleSheet(f"""
            QSplitter::handle {{
                background: {C.BORDER};
                height: 4px;
            }}
            QSplitter::handle:hover {{
                background: {C.PRI_DIM};
            }}
        """)
        self._center_split.addWidget(self._hud_cam_stack)
        self._center_split.addWidget(self._content_panel)
        self._center_split.addWidget(self._quiz_panel)
        self._center_split.setStretchFactor(0, 3)
        self._center_split.setStretchFactor(1, 1)
        self._center_split.setCollapsible(0, False)

        self._term_exec_card = TerminalExecutionCard()
        self._term_exec_card.abort_clicked.connect(self._on_term_abort_clicked)
        self._term_exec_card.approve_clicked.connect(self._on_term_approve_clicked)
        self._term_exec_card.ctrl_c_clicked.connect(self._on_term_ctrlc_clicked)
        self._term_exec_card.dismiss_clicked.connect(self._on_term_dismiss_clicked)
        self._term_exec_card.copy_fallback_clicked.connect(self._on_term_copy_fallback)

        center_wrap = QWidget()
        center_wrap.setStyleSheet("background: transparent; border: none;")
        center_lay = QVBoxLayout(center_wrap)
        center_lay.setContentsMargins(0, 0, 0, 0)
        center_lay.setSpacing(6)
        center_lay.addWidget(self._center_split, stretch=1)
        center_lay.addWidget(self._term_exec_card, stretch=0)

        self._file_action_card = FileActionCard()
        self._file_action_card.open_clicked.connect(self._on_file_card_open)
        self._file_action_card.reveal_clicked.connect(self._on_file_card_reveal)
        self._file_action_card.undo_clicked.connect(self._on_file_card_undo)
        self._file_action_card.dismiss_clicked.connect(lambda: self._file_action_card.setVisible(False))
        center_lay.addWidget(self._file_action_card, stretch=0)
        body.addWidget(center_wrap, stretch=5)

        self._right_panel = self._build_right_panel()
        body.addWidget(self._right_panel, stretch=0)

        root.addLayout(body, stretch=1)
        root.addWidget(self._build_footer())

        # Quick-access drawer (floating overlay, built after central widget layout is done)
        self._quick_drawer = self._build_quick_drawer()
        self._update_autostart_btn(self._check_autostart())
        from memory.config_manager import get_brief_enabled as _gbe
        self._update_brief_btn(_gbe())

        self._clock_tmr = QTimer(self)
        self._clock_tmr.timeout.connect(self._tick_clock)
        self._clock_tmr.start(1000)
        self._tick_clock()

        # Metric update timer
        self._metric_tmr = QTimer(self)
        self._metric_tmr.timeout.connect(self._update_metrics)
        self._metric_tmr.start(2000)
        self._update_metrics()

        self._log_sig.connect(self._log.append_log)
        self._state_sig.connect(self._apply_state)
        self._content_sig.connect(self._show_content)
        self._reconfig_sig.connect(self._show_setup)
        self._camera_sig.connect(self._show_camera_frame)
        self._confirm_sig.connect(self._show_confirm_banner)
        self._confirm_hide_sig.connect(self._hide_confirm_banner)
        self._cam_stream_sig.connect(self._on_cam_stream)
        self._cam_frame_sig.connect(self._on_cam_frame)
        self._wake_dl_sig.connect(self._on_wake_install_done)
        self._quiz_sig.connect(self._show_quiz)
        self._quiz_hide_sig.connect(self._hide_quiz)
        self._review_sig.connect(self._show_review)
        self._gesture_swipe_sig.connect(self._on_gesture_swipe)
        self._gesture_zoom_sig.connect(self._on_gesture_zoom)
        self._gesture_pan_sig.connect(self._on_gesture_pan)
        self._finger_pointer_sig.connect(self.hud.on_camera_finger_pointer)
        self._disable_gestures_sig.connect(lambda: self._toggle_gestures(False))
        self._toggle_gestures_sig.connect(self._toggle_gestures)
        self._sleep_sig.connect(self.set_sleep_mode)
        self._gesture_tracker = None
        self._gesture_gen = 0
        self._gesture_preview_dismissed = False
        self._cam_stop = threading.Event()
        self._hud_cam_active = False
        self._pip_feed_active = False
        self._cam_thread = None
        self._gesture_state_sig.connect(self._on_gesture_state)
        self._cam_state_sig.connect(self._on_cam_state)

        self._fullscreen_news_modal = FullscreenNewsModal(self.centralWidget())
        self._fullscreen_news_modal.prev_requested.connect(self._prev_fullscreen_news)
        self._fullscreen_news_modal.next_requested.connect(self._next_fullscreen_news)
        self.hud.on_card_open_fullscreen = self._open_fullscreen_news
        self._news_cmd_sig.connect(self._handle_news_cmd)

        # Camera preview overlay (child of central widget, positioned in resizeEvent)
        self._cam_preview = _CameraPreview(self.centralWidget())

        # Pilot live webcam PIP overlay (floats on top of all windows across desktop)
        self._pip_overlay = WebcamPIPOverlay(None)
        self._pip_overlay.on_closed = lambda: self._toggle_webcam_pip(False)
        self._pip_np_frame_sig.connect(self._on_pip_np_frame)
        self._pip_status_sig.connect(lambda msg, is_err: self._pip_overlay.show_camera_status(msg, is_error=is_err) if hasattr(self, '_pip_overlay') else None)
        self._gesture_feedback_sig.connect(self._on_gesture_feedback)

        # Clipboard popup disabled completely — keeps PROTOCOL 3 lines clean & unobstructed
        self._clipboard_panel = None

        self._overlay: SetupOverlay | None = None
        self._ready = self._check_config()
        if not self._ready:
            self._show_setup()

        sc_mute = QShortcut(QKeySequence("F4"), self)
        sc_mute.setContext(Qt.ShortcutContext.ApplicationShortcut)
        sc_mute.activated.connect(self._toggle_mute)
        self._mute_hotkey_sc = QShortcut(QKeySequence("Alt+Shift+M"), self)
        self._mute_hotkey_sc.setContext(Qt.ShortcutContext.ApplicationShortcut)
        self._mute_hotkey_sc.activated.connect(self._on_mute_hotkey_triggered)
        sc_full = QShortcut(QKeySequence("F11"), self)
        sc_full.activated.connect(self._toggle_fullscreen)
        sc_intr = QShortcut(QKeySequence("Escape"), self)
        sc_intr.activated.connect(self._on_escape_pressed)
        sc_gest_failsafe = QShortcut(QKeySequence("F8"), self)
        sc_gest_failsafe.setContext(Qt.ShortcutContext.ApplicationShortcut)
        sc_gest_failsafe.activated.connect(self._emergency_stop_gestures)
        sc_pilot_reset = QShortcut(QKeySequence("Alt+Shift+P"), self)
        sc_pilot_reset.setContext(Qt.ShortcutContext.ApplicationShortcut)
        sc_pilot_reset.activated.connect(self.reset_pilot)
        self._pilot_reset_sc = sc_pilot_reset
        self._pilot_reset_pending = "--reset-pilot" in sys.argv

        # Wire cross-platform HUD upgrades (hotkey, tray, context cache, protocols)
        self._hotkey_sig.connect(self._on_global_hotkey_triggered)
        self._mute_hotkey_sig.connect(self._on_mute_hotkey_triggered)
        self._show_bt_sig.connect(self._on_show_bt_captured)
        self._show_bt_hk_sig.connect(self._on_show_bt_hotkey)
        self._show_bt_sc = QShortcut(QKeySequence(_SHOW_BT_HOTKEY), self)
        self._show_bt_sc.setContext(Qt.ShortcutContext.ApplicationShortcut)
        self._show_bt_sc.activated.connect(self._on_show_bt_hotkey)
        self._proto_mode_sig.connect(self._on_protocol_mode_update)
        self._pomodoro_sig.connect(self._on_pomodoro_update)
        self._guard_sig.connect(self._on_guard_warning)
        self._screen_cap_sig.connect(self._set_captured_image)
        self._ctx_cap_sig.connect(self._set_captured_context)
        self._term_exec_sig.connect(self._on_terminal_exec_update)
        self._file_action_sig.connect(self._on_file_action_update)
        self._external_hide_sig.connect(self._do_external_hide)
        self._external_restore_sig.connect(self._summon_hud)
        self._status_toast_sig.connect(lambda m: self.hud.show_gesture_feedback(m))
        self._vision_fallback_sig.connect(self._on_vision_fallback)
        self._p2a_state_sig.connect(self._on_p2a_state_ui)
        self._p2a_vision_sig.connect(self._on_p2a_vision_ui)
        self._p2a_hide_sig.connect(self._on_p2a_hide_ui)
        self._p2a_flash_sig.connect(self._on_p2a_flash_ui)
        self._skill_pill_sig.connect(self._on_skill_pill_update)
        self._active_skill_name = ""
        self._active_skill_display = ""
        self._p2a_overlay = None
        self._p2a_geo = None
        self._p2a_dpr = 1.0
        self._wda_applied = False

        self._kill_shortcut = None
        self._init_terminal_agent_wiring()
        self._init_workspace_card_wiring()

        try:
            from core.protocols import PROTOCOL_META, get_protocol_manager
            pm = get_protocol_manager()
            pm.subscribe_mode(lambda m, meta: self._proto_mode_sig.emit(m, meta))
            pm.subscribe_pomodoro(lambda st: self._pomodoro_sig.emit(st))
            pm.subscribe_guard(lambda w: self._guard_sig.emit(w))
            pm.subscribe_log(lambda msg: self._log.append_log(msg))
            self._on_protocol_mode_update(pm.mode, PROTOCOL_META.get(pm.mode, {}))
        except Exception:
            pass

        self._ctx_cache_tmr = QTimer(self)
        self._ctx_cache_tmr.timeout.connect(self._poll_external_context)
        self._ctx_cache_tmr.start(1500)

        self._wda_hwnd = 0
        self._cap_hidden_windows: list = []
        self._cap_hide_sig.connect(self._on_cap_hide_for_fallback)
        self._cap_restore_sig.connect(self._on_cap_restore_after_fallback)
        if sys.platform == "win32":
            try:
                from core.platform import get_platform_adapter
                adapter = get_platform_adapter()
                if hasattr(adapter, "register_capture_visibility_hooks"):
                    adapter.register_capture_visibility_hooks(
                        self._request_hide_for_capture_bg,
                        self._request_restore_after_capture_bg,
                    )
            except Exception:
                pass
        try:
            from core.camera_devices import set_active_camera_provider
            set_active_camera_provider(self._get_active_camera_indices)
        except Exception:
            pass

        self._init_tray_icon()
        self._init_hotkey_manager()

    def _show_camera_frame(self, img_bytes: bytes):
        """Slot — display camera preview overlay (main thread)."""
        self._cam_preview.show_frame(img_bytes)
        cw = self.centralWidget()
        pw = _CameraPreview._W
        ph = self._cam_preview.height()
        self._cam_preview.setGeometry(
            cw.width() - _RIGHT_W - pw - 12,
            cw.height() - ph - 28,
            pw, ph,
        )

    # --- Live camera stream in HUD area ------------------------------------
    def _on_cam_stream(self, start: bool) -> None:
        if start:
            self._hud_cam_stack.setCurrentIndex(1)
        else:
            self._hud_cam_stack.setCurrentIndex(0)
            self._cam_live_lbl.clear()

    def _on_cam_frame(self, data: bytes) -> None:
        px = QPixmap()
        px.loadFromData(data)
        if not px.isNull():
            w, h = self._cam_live_lbl.width(), self._cam_live_lbl.height()
            if w > 1 and h > 1:
                self._cam_live_lbl.setPixmap(
                    px.scaled(w, h,
                              Qt.AspectRatioMode.KeepAspectRatio,
                              Qt.TransformationMode.SmoothTransformation)
                )

    def _on_pip_np_frame(self, frame_bgr) -> None:
        if getattr(self, "_gesture_tracker", None) is None and not getattr(self, "_live_hud_active", False):
            return
        if hasattr(self, '_pip_overlay') and self._pip_overlay.isVisible():
            self._pip_overlay.update_frame(frame_bgr)

    def _gestures_delivering_frames(self) -> bool:
        gt = getattr(self, "_gesture_tracker", None)
        return bool(gt is not None and gt.is_running and getattr(gt, "camera_state", "") == "active")

    def _on_gesture_feedback(self, text: str) -> None:
        self.hud.show_gesture_feedback(text)
        if hasattr(self, '_pip_overlay') and self._pip_overlay.isVisible():
            self._pip_overlay.show_feedback(text)

    def _on_gesture_state(self, state: str, detail: str, gen: int = -1) -> None:
        """Update Gesture UI strictly from the active tracker generation (no stale overwrite or false ON)."""
        if gen != -1 and gen != getattr(self, "_gesture_gen", 0):
            return
        if state == "starting":
            self._update_gesture_btn_ui(False, label_override="STARTING...")
            self.hud.show_gesture_feedback("◈ CAMERA: STARTING...")
            try:
                from core.subsystem_health import get_health_tracker
                get_health_tracker().set_status("gestures", "initializing", "Opening camera...", detail)
            except Exception:
                pass
        elif state == "active":
            self._update_gesture_btn_ui(True)
            self.hud.show_gesture_feedback("◈ GESTURE TRACKING ONLINE")
            if getattr(self, "_gesture_active_logged", False) is False:
                self._gesture_active_logged = True
                self._log.append_log(
                    f"SYS: BT-7274 Gesture Tracking online — {detail or 'camera active'} "
                    "(Fist->Open Desktop, Pointer, Click, 2F-Scroll/Skip, ThumbsUp-Play/Pause, ClosedFist-Off, 3F-Switch, Shaka-Vol)."
                )
            # Show passive hand-tracking HUD overlay automatically unless user closed it this session
            if hasattr(self, '_pip_overlay') and not getattr(self, "_gesture_preview_dismissed", False):
                self._reposition_pip(force=not getattr(self._pip_overlay, '_user_dragged', False))
                self._pip_overlay.show_camera_status("AI: [ GESTURE TRACKING ACTIVE ]", is_error=False)
                self._pip_overlay.show()
                self._pip_overlay.raise_()
                QTimer.singleShot(40, lambda: self._reposition_pip(force=not getattr(self._pip_overlay, '_user_dragged', False)))
            try:
                from core.subsystem_health import get_health_tracker
                get_health_tracker().set_status("gestures", "online", "OPTICAL ACTIVE", detail)
            except Exception:
                pass
        elif state == "reconnecting":
            self.hud.show_gesture_feedback("◈ CAMERA: RECONNECTING...")
            self._log.append_log(f"WARN: {detail or 'Camera feed interrupted; reconnecting...'}")
            if hasattr(self, '_pip_overlay') and self._pip_overlay.isVisible():
                self._pip_overlay.show_camera_status("CAMERA RECONNECTING...", is_error=False)
            try:
                from core.subsystem_health import get_health_tracker
                get_health_tracker().set_status("gestures", "degraded", "Reconnecting...", detail)
            except Exception:
                pass
        elif state == "error":
            self._gesture_active_logged = False
            gt = self._gesture_tracker
            self._gesture_tracker = None
            self._gesture_gen = getattr(self, "_gesture_gen", 0) + 1
            if gt is not None:
                try:
                    gt._running = False
                    gt.emergency_release()
                except Exception:
                    pass
                threading.Thread(target=gt.stop, daemon=True, name="stop-gesture-tracker-err").start()
            self._update_gesture_btn_ui(False)
            # Clear session choice on camera error so next click lets the pilot pick another camera
            try:
                from memory.config_manager import save_camera_index
                save_camera_index(None)
            except Exception:
                pass
            err_msg = detail or "Camera unavailable or blocked."
            self._log.append_log(f"ERR: {err_msg}")
            self.hud.show_gesture_feedback("◈ CAMERA ERROR — SEE LOG")
            if hasattr(self, '_pip_overlay') and self._pip_overlay.isVisible():
                self._pip_overlay.show_camera_status(err_msg, is_error=True)
            try:
                from core.subsystem_health import get_health_tracker
                get_health_tracker().set_status("gestures", "degraded", "Camera error", err_msg)
            except Exception:
                pass

    def _on_cam_state(self, state: str, detail: str) -> None:
        if state == "error" and detail:
            self._log.append_log(f"ERR: Camera — {detail}")

    def start_camera_stream(self, for_pip_only: bool = False) -> None:
        """No-op: standalone Pilot Live Feed stream removed so Gestures have exclusive camera access."""
        self._hud_cam_active = False
        self._pip_feed_active = False

    def _cam_loop(self) -> None:
        """Removed: standalone Pilot Live Feed loop disabled for rock-solid gesture tracking."""
        return

    def stop_camera_stream(self, for_pip_only: bool = False) -> None:
        """Safe no-op compatibility shim; camera lifetime is owned solely by CameraManager / Gestures."""
        self._hud_cam_active = False
        self._pip_feed_active = False
        self._cam_stop.set()
        try:
            self._cam_stream_sig.emit(False)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Icon generation — arc-reactor style, rendered with Pillow
    # ------------------------------------------------------------------
    @staticmethod
    def _build_bt_icon(out_path: Path) -> bool:
        """
        Render a BT titan core icon at 4× resolution and downsample
        for crisp results at all sizes. Saves a multi-res .ico to out_path.
        Returns True on success.
        """
        try:
            import math
            import PIL.Image
            import PIL.ImageDraw
            import PIL.ImageFilter
        except ImportError:
            return False

        CYAN   = (0, 212, 255)
        DIM    = (0, 100, 140)
        DARK   = (0, 6, 10)
        GLOW   = (0, 160, 200)
        WHITE  = (220, 240, 255)

        def _render(sz: int) -> PIL.Image.Image:
            S  = sz * 4                     # draw at 4× then downscale
            img = PIL.Image.new("RGBA", (S, S), (0, 0, 0, 0))
            d   = PIL.ImageDraw.Draw(img)
            cx = cy = S // 2

            # ── filled background circle ──────────────────────────────────
            R = S // 2 - 2
            d.ellipse([cx-R, cy-R, cx+R, cy+R], fill=(*DARK, 255))

            # ── outer border ring ─────────────────────────────────────────
            lw = max(2, S // 40)
            d.ellipse([cx-R, cy-R, cx+R, cy+R],
                      outline=(*CYAN, 220), width=lw)

            # ── mid decorative ring ───────────────────────────────────────
            R2 = int(R * 0.72)
            d.ellipse([cx-R2, cy-R2, cx+R2, cy+R2],
                      outline=(*DIM, 180), width=max(1, lw // 2))

            # ── 6 radial spokes (hex bolt) ────────────────────────────────
            R_inner = int(R * 0.30)
            R_outer = int(R * 0.62)
            spoke_w = max(1, S // 80)
            for i in range(6):
                angle = math.radians(i * 60 - 30)
                x1 = cx + int(R_inner * math.cos(angle))
                y1 = cy + int(R_inner * math.sin(angle))
                x2 = cx + int(R_outer * math.cos(angle))
                y2 = cy + int(R_outer * math.sin(angle))
                d.line([x1, y1, x2, y2], fill=(*GLOW, 200), width=spoke_w)

            # ── 6 tick marks on outer ring ────────────────────────────────
            for i in range(6):
                angle = math.radians(i * 60)
                for dr in range(lw * 2):
                    rx = (R - lw - dr)
                    d.point(
                        [cx + int(rx * math.cos(angle)),
                         cy + int(rx * math.sin(angle))],
                        fill=(*WHITE, 220),
                    )

            # ── inner glowing ring ────────────────────────────────────────
            Ri = int(R * 0.26)
            d.ellipse([cx-Ri, cy-Ri, cx+Ri, cy+Ri],
                      outline=(*CYAN, 255), width=max(2, lw))

            # ── bright glow soft blur applied before core ─────────────────
            # (draw a slightly larger cyan circle on a separate layer)
            glow_layer = PIL.Image.new("RGBA", (S, S), (0, 0, 0, 0))
            gd = PIL.ImageDraw.Draw(glow_layer)
            Rc = int(R * 0.13)
            gd.ellipse([cx-Rc*2, cy-Rc*2, cx+Rc*2, cy+Rc*2],
                       fill=(*CYAN, 110))
            glow_layer = glow_layer.filter(PIL.ImageFilter.GaussianBlur(S // 14))
            img = PIL.Image.alpha_composite(img, glow_layer)
            d   = PIL.ImageDraw.Draw(img)

            # ── core dot ──────────────────────────────────────────────────
            d.ellipse([cx-Rc, cy-Rc, cx+Rc, cy+Rc], fill=(*WHITE, 255))

            # ── downscale to target size ──────────────────────────────────
            return img.resize((sz, sz), PIL.Image.LANCZOS)

        try:
            sizes  = [256, 128, 64, 48, 32, 16]
            frames = [_render(s) for s in sizes]
            frames[0].save(
                out_path,
                format="ICO",
                append_images=frames[1:],
                sizes=[(s, s) for s in sizes],
            )
            return True
        except Exception as e:
            print(f"[Shortcut] ⚠️  Icon generation failed: {e}")
            return False

    @staticmethod
    def _create_lnk_windows(lnk: str, target: str, args: str,
                             work_dir: str, icon_loc: str) -> None:
        """
        Create a Windows .lnk shortcut WITHOUT launching PowerShell or cmd.
        Tries win32com (pywin32) first; falls back to wscript.exe + VBScript.
        wscript.exe is a GUI-mode host — it never opens a console window.
        """
        # ── Option 1: pywin32 (pure Python COM, zero subprocess) ──────────
        try:
            from win32com.client import Dispatch   # type: ignore
            sh = Dispatch("WScript.Shell")
            sc = sh.CreateShortCut(lnk)
            sc.TargetPath       = target
            sc.Arguments        = f'"{args}"'
            sc.WorkingDirectory = work_dir
            sc.Description      = "J.A.R.V.I.S AI Assistant"
            sc.IconLocation     = icon_loc
            sc.save()
            return
        except ImportError:
            pass

        # ── Option 2: wscript.exe + VBScript (always available on Windows,
        #    GUI-mode executable — never opens a console window) ────────────
        vbs = "\n".join([
            'Set ws = CreateObject("WScript.Shell")',
            f'Set sc = ws.CreateShortcut("{lnk}")',
            f'sc.TargetPath = "{target}"',
            f'sc.Arguments = Chr(34) & "{args}" & Chr(34)',
            f'sc.WorkingDirectory = "{work_dir}"',
            'sc.Description = "J.A.R.V.I.S AI Assistant"',
            f'sc.IconLocation = "{icon_loc}"',
            'sc.Save',
        ])
        import tempfile
        fd, tmp = tempfile.mkstemp(suffix=".vbs")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(vbs)
            proc = subprocess.Popen(
                ["wscript.exe", "/nologo", tmp],
                creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NO_WINDOW,
            )
            proc.wait(timeout=10)
        finally:
            try:
                os.unlink(tmp)
            except Exception:
                pass

    @staticmethod
    def _get_desktop_dir() -> Path:
        from core.platform import get_platform_adapter
        return get_platform_adapter().get_desktop_dir()

    def _create_desktop_shortcut(self):
        """Create a desktop shortcut via the active OS platform adapter."""
        script = resource_path("main.py")
        ico_path = resource_path("config/bt-7274.ico")
        if not ico_path.exists():
            ico_path = CONFIG_DIR / "bt-7274.ico"
            self._build_bt_icon(ico_path)
        try:
            from core.platform import get_platform_adapter
            res = get_platform_adapter().create_desktop_shortcut(script, ico_path if ico_path.exists() else None)
            self._log.append_log(("SYS: " if res.ok else "ERR: ") + res.message)
        except Exception as e:
            self._log.append_log(f"ERR: Shortcut failed — {e}")

    def _toggle_fullscreen(self):
        if self.isFullScreen():
            self.showNormal()
        else:
            self.showFullScreen()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        cw = self.centralWidget()
        if self._overlay and self._overlay.isVisible():
            ow = min(560, cw.width() - 24)
            oh = min(500, cw.height() - 16)
            self._overlay.setGeometry(
                (cw.width()  - ow) // 2,
                (cw.height() - oh) // 2,
                ow, oh,
            )
        if self._customize_overlay and self._customize_overlay.isVisible():
            ow = min(CustomizeOverlay._OW, cw.width() - 16)
            oh = min(CustomizeOverlay._OH, cw.height() - 16)
            self._customize_overlay.setFixedSize(ow, oh)
            self._customize_overlay.setGeometry(
                (cw.width()  - ow) // 2,
                (cw.height() - oh) // 2,
                ow, oh,
            )
        # Camera preview — bottom-right corner of the center/HUD area
        pw = _CameraPreview._W
        ph = self._cam_preview.height() or _CameraPreview._H
        self._cam_preview.setGeometry(
            cw.width() - _RIGHT_W - pw - 12,
            cw.height() - ph - 28,
            pw, ph,
        )
        if hasattr(self, '_fullscreen_news_modal') and self._fullscreen_news_modal.isVisible():
            self._fullscreen_news_modal.setGeometry(
                12, 12,
                cw.width() - 24,
                cw.height() - 24,
            )
        # Quick drawer — reposition if open
        if hasattr(self, '_quick_drawer') and self._quick_drawer.isVisible():
            self._position_quick_drawer()
        # Pilot live webcam PIP overlay — reposition if open
        if hasattr(self, '_pip_overlay') and self._pip_overlay.isVisible():
            self._reposition_pip()

    def showEvent(self, event):
        super().showEvent(event)
        self._apply_capture_exclusion(force=True)
        self._sync_pip_opacity()
        if hasattr(self, "media_player"):
            self.media_player.start_polling()
        if sys.platform == "win32":
            QTimer.singleShot(0, lambda: self._apply_capture_exclusion(force=False))

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == event.Type.WindowStateChange:
            self._sync_pip_opacity()
            if hasattr(self, "media_player"):
                if self.isMinimized():
                    self.media_player.stop_polling()
                elif self.isVisible():
                    self.media_player.start_polling()

    def hideEvent(self, event):
        if hasattr(self, "media_player"):
            self.media_player.stop_polling()
        super().hideEvent(event)
        self._sync_pip_opacity()

    def _sync_pip_opacity(self) -> None:
        """Keep Live HUD 20% transparent (0.80) when BT window is hidden/minimized, crisper (0.92) when open."""
        if not hasattr(self, "_pip_overlay"):
            return
        try:
            bt_open = bool(self.isVisible() and not self.isMinimized())
            self._pip_overlay.setWindowOpacity(0.92 if bt_open else 0.80)
        except Exception:
            pass

    def closeEvent(self, event):
        self._force_quit = True
        if hasattr(self, "media_player"):
            try:
                self.media_player.stop_polling()
            except Exception:
                pass
        for tmr_name in ("_clock_tmr", "_metric_tmr", "_ctx_cache_tmr"):
            tmr = getattr(self, tmr_name, None)
            if tmr is not None:
                try:
                    tmr.stop()
                except Exception:
                    pass
        try:
            _metrics.stop()
        except Exception:
            pass
        if getattr(self, "hud", None) is not None and getattr(self.hud, "_tmr", None) is not None:
            try:
                self.hud._tmr.stop()
            except Exception:
                pass
        for ov_attr in ("_overlay", "_confirm_overlay", "_customize_overlay"):
            ov = getattr(self, ov_attr, None)
            if ov is not None:
                try:
                    ov.hide()
                    ov.close()
                    ov.deleteLater()
                except Exception:
                    pass
                setattr(self, ov_attr, None)
        if getattr(self, "_hotkey_mgr", None):
            try:
                self._hotkey_mgr.stop()
            except Exception:
                pass
            self._hotkey_mgr = None
        if getattr(self, "_mute_hotkey_mgr", None):
            try:
                self._mute_hotkey_mgr.stop()
            except Exception:
                pass
            self._mute_hotkey_mgr = None
        if getattr(self, "_show_bt_hk_mgr", None):
            try:
                self._show_bt_hk_mgr.stop()
            except Exception:
                pass
            self._show_bt_hk_mgr = None
        self._live_hud_closing = True
        try:
            self._live_hud_stop.set()
        except Exception:
            pass
        if getattr(self, "_live_hud_active", False):
            self._live_hud_active = False
            try:
                from core.camera_manager import get_camera_manager
                get_camera_manager().release("live_hud", join_timeout=0.5)
            except Exception:
                pass
        if getattr(self, "_gesture_tracker", None):
            try:
                self._gesture_tracker.emergency_release()
            except Exception:
                pass
        try:
            from core.presence_monitor import get_presence_monitor
            get_presence_monitor().stop()
        except Exception:
            pass
        try:
            from core.camera_manager import get_camera_manager
            get_camera_manager().release_all()
        except Exception:
            pass
        try:
            from core.protocols import get_protocol_manager
            get_protocol_manager().stop()
        except Exception:
            pass
        try:
            from core.kill_switch import get_kill_switch
            ks = get_kill_switch()
            if getattr(self, "_ks_log_cb", None) is not None:
                ks.unregister_log_callback(self._ks_log_cb)
                self._ks_log_cb = None
            ks.stop_listener()
        except Exception:
            pass
        try:
            from core.terminal_agent import get_terminal_agent
            if getattr(self, "_term_agent_cb", None) is not None:
                get_terminal_agent().unsubscribe(self._term_agent_cb)
                self._term_agent_cb = None
        except Exception:
            pass
        try:
            from core.workspace_engine import unsubscribe_file_events
            if getattr(self, "_file_event_cb", None) is not None:
                unsubscribe_file_events(self._file_event_cb)
                self._file_event_cb = None
        except Exception:
            pass
        if self._gesture_tracker:
            try:
                self._gesture_tracker._running = False
                self._gesture_tracker.stop()
            except Exception:
                pass
            self._gesture_tracker = None
        self.stop_camera_stream(for_pip_only=False)
        self.stop_camera_stream(for_pip_only=True)
        try:
            from core.camera_manager import get_camera_manager
            get_camera_manager().shutdown(join_timeout=1.5)
        except Exception:
            pass
        if getattr(self, "_pip_overlay", None):
            try:
                self._pip_overlay.close()
            except Exception:
                pass
        tray = getattr(self, "_tray_icon", None)
        if tray is not None:
            self._tray_icon = None
            try:
                tray.hide()
                tray.setVisible(False)
                tray.deleteLater()
            except Exception:
                pass
        super().closeEvent(event)
        event.accept()
        app = QApplication.instance()
        if app is not None:
            QTimer.singleShot(0, app.quit)


    def _update_metrics(self):
        snap = _metrics.snapshot()

        # CPU
        cpu = snap["cpu"]
        if hasattr(self, 'sys_card'):
            self.sys_card.cpu_row.set_value(cpu, f"{cpu:.0f}%")
        elif hasattr(self, '_bar_cpu'):
            self._bar_cpu.set_value(cpu, f"{cpu:.0f}%")

        # MEM
        mem = snap["mem"]
        if hasattr(self, 'sys_card'):
            self.sys_card.ram_row.set_value(mem, f"{mem:.0f}%")
        elif hasattr(self, '_bar_mem'):
            self._bar_mem.set_value(mem, f"{mem:.0f}%")

        # NET
        net = snap["net"]
        if net < 1.0:
            net_str = f"{net*1024:.0f}KB/s"
        else:
            net_str = f"{net:.1f}MB/s"
        net_pct = min(100, net * 10)  # 10 MB/s = %100
        if hasattr(self, 'sys_card'):
            self.sys_card.sparkline.add_point(net * 100.0)
            self.sys_card.net_val_lbl.setText(net_str)
        elif hasattr(self, '_bar_net'):
            self._bar_net.set_value(net_pct, net_str)

        # GPU
        gpu = snap["gpu"]
        gpu_str = f"{gpu:.0f}%" if gpu >= 0 else "0%"
        if hasattr(self, 'sys_card'):
            self.sys_card.gpu_row.set_value(gpu if gpu >= 0 else 0, gpu_str)
        elif hasattr(self, '_bar_gpu'):
            self._bar_gpu.set_value(gpu if gpu >= 0 else 0, gpu_str)

        # TMP
        tmp = snap["tmp"]
        tmp_pct = min(100, (tmp / 100) * 100) if tmp >= 0 else 0
        tmp_str = f"{tmp:.0f}°C" if tmp >= 0 else "N/A"
        if hasattr(self, 'sys_card'):
            self.sys_card.temp_row.set_value(tmp if tmp >= 0 else 0, tmp_str)
        elif hasattr(self, '_bar_tmp'):
            self._bar_tmp.set_value(tmp_pct, tmp_str)

        try:
            boot_t  = psutil.boot_time()
            elapsed = time.time() - boot_t
            h = int(elapsed // 3600)
            m = int((elapsed % 3600) // 60)
            if hasattr(self, 'sys_card'):
                self.sys_card.uptime_clock.setText(f"{h:02d}:{m:02d}")
            elif hasattr(self, '_uptime_lbl'):
                self._uptime_lbl.setText(f"UP  {h:02d}:{m:02d}")
        except Exception:
            if hasattr(self, 'sys_card'):
                self.sys_card.uptime_clock.setText("--:--")
            elif hasattr(self, '_uptime_lbl'):
                self._uptime_lbl.setText("UP  --:--")

        try:
            proc_count = len(psutil.pids())
            if hasattr(self, 'sys_card') and hasattr(self.sys_card, 'ping_lbl'):
                self.sys_card.ping_lbl.setText(f"PING  {proc_count}")
            elif hasattr(self, '_proc_lbl'):
                self._proc_lbl.setText(f"PROC  {proc_count}")
        except Exception:
            pass


    def _build_header(self) -> QWidget:
        class _DraggableHeader(QWidget):
            def __init__(self, host_window, parent=None):
                super().__init__(parent)
                self._host = host_window

            def mousePressEvent(self, event):
                if event.button() == Qt.MouseButton.LeftButton and not self._host.isMaximized() and not self._host.isFullScreen():
                    wh = self._host.windowHandle()
                    if wh is not None and hasattr(wh, "startSystemMove"):
                        try:
                            if wh.startSystemMove():
                                event.accept()
                                return
                        except Exception:
                            pass
                    if sys.platform == "win32":
                        try:
                            import ctypes
                            hwnd = int(self._host.winId())
                            ctypes.windll.user32.ReleaseCapture()
                            ctypes.windll.user32.SendMessageW(hwnd, 0x00A1, 2, 0)  # WM_NCLBUTTONDOWN, HTCAPTION
                            event.accept()
                            return
                        except Exception:
                            pass
                super().mousePressEvent(event)

            def mouseDoubleClickEvent(self, event):
                if event.button() == Qt.MouseButton.LeftButton:
                    if self._host.isMaximized():
                        self._host.showNormal()
                    else:
                        self._host.showMaximized()
                    event.accept()
                    return
                super().mouseDoubleClickEvent(event)

        w = _DraggableHeader(self)
        w.setFixedHeight(50)
        w.setStyleSheet("background: #010810; border-bottom: 1px solid #0c2434;")
        lay = QHBoxLayout(w)
        lay.setContentsMargins(10, 0, 12, 0)
        lay.setSpacing(6)

        # 1. Clean Focus / Normal Mode Toggle
        self._prot_btn = QPushButton("●  NORMAL MODE")
        self._prot_btn.setFixedHeight(28)
        self._prot_btn.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        self._prot_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._prot_btn.setToolTip("Switch between Normal Mode and Focus Mode (DND + Pomodoro timer + concise AI)")
        self._prot_btn.setStyleSheet("""
            QPushButton {
                background: rgba(0, 229, 255, 0.08); color: #00e5ff;
                border: 1.5px solid #00e5ff; border-radius: 14px; padding: 0 12px;
                letter-spacing: 0.8px;
            }
            QPushButton:hover { background: rgba(0, 229, 255, 0.20); }
        """)
        self._prot_btn.clicked.connect(self._cycle_protocol_mode)
        lay.addWidget(self._prot_btn)

        # 1B. Pomodoro countdown pill (shown when Focus Mode is active)
        self._pom_btn = QPushButton("⏱ 25:00")
        self._pom_btn.setFixedHeight(28)
        self._pom_btn.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        self._pom_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._pom_btn.setToolTip("Click to Pause / Resume Pomodoro Timer")
        self._pom_btn.setStyleSheet("""
            QPushButton {
                background: rgba(255, 170, 0, 0.14); color: #ffaa00;
                border: 1px solid #ffaa00; border-radius: 14px; padding: 0 10px;
            }
        """)
        self._pom_btn.clicked.connect(self._toggle_pomodoro_click)
        self._pom_btn.setVisible(False)
        lay.addWidget(self._pom_btn)

        # 2. 🖐 GESTURES: OFF
        self._gesture_btn = QPushButton("🖐  GESTURES: OFF")
        self._gesture_btn.setFixedHeight(28)
        self._gesture_btn.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        self._gesture_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._gesture_btn.setToolTip(
            "BT-7274 Optical Hand Gestures:\n"
            "• Fist -> Reopen Hand: Show Desktop (Win+D)\n"
            "• Hold Fist (1.8s): Turn Gestures Off\n"
            "• Thumbs Up: Play / Pause Media\n"
            "• 4-Fingers: Switch Windows (Alt+Tab)\n"
            "• Pinky Only: Switch Tabs (Ctrl+Tab)\n"
            "• 2-Finger Move: Vertical Mouse Scroll Up / Down\n"
            "• 1-Finger Index: Smooth Pointer Control\n"
            "• Pinch: Click / Drag\n"
            "• 3-Finger Swipe: Switch Windows (Alt+Tab)\n"
            "• Shaka: System Volume Up / Down"
        )
        self._gesture_btn.setStyleSheet("""
            QPushButton {
                background: #020d18; color: #6ba3b8;
                border: 1px solid #144460; border-radius: 14px; padding: 0 12px;
                letter-spacing: 1px;
            }
            QPushButton:hover { color: #00e5ff; border-color: #00e5ff; }
        """)
        self._gesture_btn.setCheckable(True)
        self._gesture_btn.clicked.connect(self._toggle_gestures)
        lay.addWidget(self._gesture_btn)

        # 2B. 🎯 GESTURE PROFILE TOGGLE (BALANCED / SNAP / PRECISION)
        self._gesture_prof_btn = QPushButton("🎯  BALANCED")
        self._gesture_prof_btn.setFixedHeight(28)
        self._gesture_prof_btn.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        self._gesture_prof_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._gesture_prof_btn.setToolTip("Switch Gesture Profile: Balanced ➔ Snap/Flick ➔ Precision")
        self._gesture_prof_btn.setStyleSheet("""
            QPushButton {
                background: #020d18; color: #00e5ff;
                border: 1px solid #144460; border-radius: 14px; padding: 0 10px;
                letter-spacing: 1px;
            }
            QPushButton:hover { background: rgba(0, 229, 255, 0.12); border-color: #00e5ff; }
        """)
        self._gesture_prof_btn.clicked.connect(self.cycle_gesture_profile)
        lay.addWidget(self._gesture_prof_btn)

        # 2C. ◈ CONTEXT TAG PILL (TAB / MEDIA / WIN / DESKTOP)
        self._context_tag_lbl = QLabel("◈ CTX: DESKTOP")
        self._context_tag_lbl.setFixedHeight(28)
        self._context_tag_lbl.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        self._context_tag_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._context_tag_lbl.setStyleSheet("""
            QLabel {
                background: rgba(0, 229, 255, 0.06);
                color: #5a8fa8;
                border: 1px solid #0c2434;
                border-radius: 14px;
                padding: 0 10px;
                letter-spacing: 1px;
            }
        """)
        lay.addWidget(self._context_tag_lbl)

        # 3. ⚡ STANDBY
        self._standby_btn = QPushButton("⚡  STANDBY")
        self._standby_btn.setFixedHeight(28)
        self._standby_btn.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        self._standby_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._standby_btn.setToolTip("Toggle Low-Power Sleep / Standby Mode")
        self._standby_btn.setStyleSheet("""
            QPushButton {
                background: #020d18; color: #6ba3b8;
                border: 1px solid #144460; border-radius: 14px; padding: 0 12px;
                letter-spacing: 1px;
            }
            QPushButton:hover { color: #ffaa00; border-color: #ffaa00; }
            QPushButton:checked {
                background: #281704; color: #ffaa00;
                border: 1.5px solid #ffaa00;
            }
        """)
        self._standby_btn.setCheckable(True)
        self._standby_btn.clicked.connect(self._toggle_standby_btn)
        lay.addWidget(self._standby_btn)

        # 4. ⚙ SETTINGS
        self._settings_btn = QPushButton("⚙  SETTINGS")
        self._settings_btn.setFixedHeight(28)
        self._settings_btn.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        self._settings_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._settings_btn.setToolTip("Configure Vanguard Titan Subsystems & Hardware")
        self._settings_btn.setStyleSheet("""
            QPushButton {
                background: #020d18; color: #6ba3b8;
                border: 1px solid #144460; border-radius: 14px; padding: 0 12px;
                letter-spacing: 1px;
            }
            QPushButton:hover { color: #00e5ff; border-color: #00e5ff; background: rgba(0, 229, 255, 0.10); }
        """)
        self._settings_btn.clicked.connect(self._open_customize)
        lay.addWidget(self._settings_btn)

        lay.addStretch()

        # Center: Title
        mid = QVBoxLayout()
        mid.setSpacing(0)
        _disp = self._assistant_name.upper()
        self._title_lbl = QLabel(_disp)
        self._title_lbl.setFont(QFont("Segoe UI", 18, QFont.Weight.Bold))
        self._title_lbl.setStyleSheet("color: #ffffff; background: transparent; letter-spacing: 2px;")
        self._title_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._title_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        mid.addWidget(self._title_lbl)

        self._sub_lbl = QLabel("VANGUARD-CLASS TITAN // NEURAL LINK")
        self._sub_lbl.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        self._sub_lbl.setMinimumWidth(230)
        self._sub_lbl.setStyleSheet("color: #ffaa00; background: transparent; letter-spacing: 0.6px;")
        self._sub_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._sub_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        mid.addWidget(self._sub_lbl)
        lay.addLayout(mid, stretch=1)

        lay.addStretch()

        # Right: Digital Clock & Date
        right_col = QVBoxLayout()
        right_col.setSpacing(0)
        self._clock_lbl = QLabel("00:00:00")
        self._clock_lbl.setFont(QFont("Segoe UI", 13, QFont.Weight.Bold))
        self._clock_lbl.setStyleSheet("color: #00e5ff; background: transparent;")
        self._clock_lbl.setAlignment(Qt.AlignmentFlag.AlignRight)
        right_col.addWidget(self._clock_lbl)

        self._date_lbl = QLabel("")
        self._date_lbl.setFont(QFont("Segoe UI", 7))
        self._date_lbl.setStyleSheet("color: #5a8fa8; background: transparent;")
        self._date_lbl.setAlignment(Qt.AlignmentFlag.AlignRight)
        right_col.addWidget(self._date_lbl)
        lay.addLayout(right_col)

        return w

    def _tick_clock(self):
        self._clock_lbl.setText(time.strftime("%I:%M:%S %p"))
        self._date_lbl.setText(time.strftime("%a, %d %b %Y"))
        if hasattr(self, "_context_tag_lbl"):
            try:
                from core.context_router import get_context_tag
                tag = get_context_tag()
                self._context_tag_lbl.setText(f"◈ CTX: {tag}")
                if tag == "MEDIA":
                    self._context_tag_lbl.setStyleSheet("""
                        QLabel {
                            background: rgba(255, 170, 0, 0.12);
                            color: #ffaa00;
                            border: 1px solid #ffaa00;
                            border-radius: 14px;
                            padding: 0 10px;
                            letter-spacing: 1px;
                        }
                    """)
                elif tag == "TAB":
                    self._context_tag_lbl.setStyleSheet("""
                        QLabel {
                            background: rgba(0, 229, 255, 0.12);
                            color: #00e5ff;
                            border: 1px solid #00e5ff;
                            border-radius: 14px;
                            padding: 0 10px;
                            letter-spacing: 1px;
                        }
                    """)
                else:
                    self._context_tag_lbl.setStyleSheet("""
                        QLabel {
                            background: rgba(0, 229, 255, 0.06);
                            color: #5a8fa8;
                            border: 1px solid #0c2434;
                            border-radius: 14px;
                            padding: 0 10px;
                            letter-spacing: 1px;
                        }
                    """)
            except Exception:
                pass

    def _build_left_panel(self) -> QWidget:
        w = QWidget()
        w.setFixedWidth(_LEFT_W)
        w.setStyleSheet("background: transparent; border: none;")
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)

        self.sys_card = SysMonitorCard()
        lay.addWidget(self.sys_card)

        self.media_player = MediaPlayerCard()
        lay.addWidget(self.media_player)

        try:
            from memory.config_manager import get_pilot_lock_enabled
            self._pilot_lock_enabled = bool(get_pilot_lock_enabled())
        except Exception:
            self._pilot_lock_enabled = True

        self.vision_card = VisionControlsCard()
        self.vision_card.show_bt_clicked.connect(self._trigger_show_bt)
        self.vision_card.live_hud_clicked.connect(lambda: self._toggle_webcam_pip(None))
        self.vision_card.auto_pause_toggled.connect(self._on_auto_pause_toggled)
        self.vision_card.pilot_lock_toggled.connect(self._on_pilot_lock_toggled)
        self.vision_card.set_pilot_lock_state(self._pilot_lock_enabled, emit=False)
        lay.addWidget(self.vision_card)
        lay.addStretch()

        # Backward compatibility aliases
        self._bar_cpu = self.sys_card.cpu_row
        self._bar_mem = self.sys_card.ram_row
        self._bar_net = self.sys_card.sparkline
        self._bar_gpu = self.sys_card.gpu_row
        self._bar_tmp = self.sys_card.temp_row
        self._uptime_lbl = self.sys_card.uptime_clock
        self._proc_lbl = self.sys_card.ping_lbl

        return w
    def _build_right_panel(self) -> QWidget:
        w = QWidget()
        w.setFixedWidth(_RIGHT_W)
        w.setStyleSheet("background: transparent; border: none;")
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)

        # Card 1: Activity Log
        log_card = QWidget()
        log_card.setObjectName("LogCard")
        log_card.setStyleSheet("""
            QWidget#LogCard {
                background: #020d18;
                border: 1.5px solid #144460;
                border-radius: 8px;
            }
        """)
        lc_lay = QVBoxLayout(log_card)
        lc_lay.setContentsMargins(10, 8, 10, 8)
        lc_lay.setSpacing(6)

        l_hdr = QHBoxLayout()
        l_ic = MetricIcon("LOG", has_box=False)
        l_hdr.addWidget(l_ic)
        l_title = QLabel("ACTIVITY LOG")
        l_title.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        l_title.setStyleSheet("color: #00e5ff; background: transparent; letter-spacing: 1px;")
        l_hdr.addWidget(l_title)
        l_hdr.addStretch()

        self._clear_btn = QPushButton("CLEAR")
        self._clear_btn.setFixedHeight(18)
        self._clear_btn.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        self._clear_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._clear_btn.setToolTip("Clear visible chat view (keeps long-term memory)")
        self._clear_btn.setStyleSheet("""
            QPushButton {
                background: transparent; color: #00e5ff;
                border: 1px solid #144460; border-radius: 3px; padding: 0 8px;
            }
            QPushButton:hover { background: #082030; border-color: #00e5ff; }
        """)
        l_hdr.addWidget(self._clear_btn)
        lc_lay.addLayout(l_hdr)

        self._log = LogWidget()
        self._log.setStyleSheet("""
            QTextEdit {
                background: #01070e; color: #00e5ff;
                border: 1px solid #10344c; border-radius: 4px;
                font-family: 'Courier New'; font-size: 8pt;
                padding: 4px;
            }
            QScrollBar:vertical {
                background: #01070e; width: 6px; border: none;
            }
            QScrollBar::handle:vertical {
                background: #144460; border-radius: 3px; min-height: 20px;
            }
        """)
        self._clear_btn.clicked.connect(self._log.clear)
        lc_lay.addWidget(self._log)
        lay.addWidget(log_card, stretch=1)

        # Card 2: File Upload
        file_card = QWidget()
        file_card.setObjectName("FileCard")
        file_card.setStyleSheet("""
            QWidget#FileCard {
                background: #020d18;
                border: 1.5px solid #144460;
                border-radius: 8px;
            }
        """)
        fc_lay = QVBoxLayout(file_card)
        fc_lay.setContentsMargins(10, 8, 10, 8)
        fc_lay.setSpacing(5)

        f_hdr = QHBoxLayout()
        f_ic = MetricIcon("CLOUD_UPLOAD", has_box=False)
        f_hdr.addWidget(f_ic)
        f_title = QLabel("FILE UPLOAD")
        f_title.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        f_title.setStyleSheet("color: #00e5ff; background: transparent; letter-spacing: 1px;")
        f_hdr.addWidget(f_title)
        f_hdr.addStretch()
        fc_lay.addLayout(f_hdr)

        self._drop_zone = FileDropZone()
        self._drop_zone.file_selected.connect(self._on_file_selected)
        fc_lay.addWidget(self._drop_zone)

        self._file_hint = QLabel("- NO FILE LOADED")
        self._file_hint.setFont(QFont("Segoe UI", 6, QFont.Weight.Bold))
        self._file_hint.setStyleSheet("color: #4a788c; background: transparent;")
        fc_lay.addWidget(self._file_hint)
        lay.addWidget(file_card)

        # Card 3: Command Input
        cmd_card = QWidget()
        cmd_card.setObjectName("CmdCard")
        cmd_card.setStyleSheet("""
            QWidget#CmdCard {
                background: #020d18;
                border: 1.5px solid #144460;
                border-radius: 8px;
            }
        """)
        cc_lay = QVBoxLayout(cmd_card)
        cc_lay.setContentsMargins(10, 8, 10, 8)
        cc_lay.setSpacing(6)

        c_hdr = QHBoxLayout()
        c_ic = MetricIcon("COMMAND_INPUT", has_box=False)
        c_hdr.addWidget(c_ic)
        c_title = QLabel("COMMAND INPUT")
        c_title.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        c_title.setStyleSheet("color: #00e5ff; background: transparent; letter-spacing: 1px;")
        c_hdr.addWidget(c_title)
        c_hdr.addStretch()

        from memory.config_manager import get_voice_output_enabled, get_sound_cues_enabled
        self._hdr_tts_btn = QPushButton("🔊" if get_voice_output_enabled() else "🔇")
        self._hdr_tts_btn.setFixedSize(24, 20)
        self._hdr_tts_btn.setToolTip("Toggle Voice Output (TTS)")
        self._hdr_tts_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._hdr_tts_btn.setStyleSheet("QPushButton { background: #010e1a; color: #00e5ff; border: 1px solid #144460; border-radius: 3px; }")
        self._hdr_tts_btn.clicked.connect(self._toggle_voice_output_quick)
        c_hdr.addWidget(self._hdr_tts_btn)

        self._hdr_cue_btn = QPushButton("♪" if get_sound_cues_enabled() else "♪̶")
        self._hdr_cue_btn.setFixedSize(24, 20)
        self._hdr_cue_btn.setToolTip("Toggle Tactile UI Sound Cues")
        self._hdr_cue_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._hdr_cue_btn.setStyleSheet("QPushButton { background: #010e1a; color: #00ff88; border: 1px solid #144460; border-radius: 3px; }")
        self._hdr_cue_btn.clicked.connect(self._toggle_cues_quick)
        c_hdr.addWidget(self._hdr_cue_btn)
        cc_lay.addLayout(c_hdr)

        # Attachment chips (Active Context / Screenshot)
        self._attach_row = QWidget()
        self._attach_row.setStyleSheet("background: transparent;")
        att_lay = QHBoxLayout(self._attach_row)
        att_lay.setContentsMargins(0, 0, 0, 0)
        att_lay.setSpacing(4)
        self._ctx_chip_btn = QPushButton("")
        self._ctx_chip_btn.setFixedHeight(20)
        self._ctx_chip_btn.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        self._ctx_chip_btn.setStyleSheet("QPushButton { background: rgba(0,229,255,0.14); color: #00e5ff; border: 1px solid #00e5ff; border-radius: 3px; padding: 0 6px; }")
        self._ctx_chip_btn.clicked.connect(self._clear_context_attachment)
        self._ctx_chip_btn.setVisible(False)
        att_lay.addWidget(self._ctx_chip_btn)

        self._img_chip_btn = QPushButton("")
        self._img_chip_btn.setFixedHeight(20)
        self._img_chip_btn.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        self._img_chip_btn.setStyleSheet("QPushButton { background: rgba(0,255,136,0.14); color: #00ff88; border: 1px solid #00ff88; border-radius: 3px; padding: 0 6px; }")
        self._img_chip_btn.clicked.connect(self._clear_image_attachment)
        self._img_chip_btn.setVisible(False)
        att_lay.addWidget(self._img_chip_btn)

        self._skill_chip_btn = QPushButton("")
        self._skill_chip_btn.setFixedHeight(20)
        self._skill_chip_btn.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        self._skill_chip_btn.setToolTip("Click to unpin/clear active skill")
        self._skill_chip_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._skill_chip_btn.setStyleSheet("QPushButton { background: rgba(255,170,0,0.14); color: #ffaa00; border: 1px solid #ffaa00; border-radius: 3px; padding: 0 6px; }")
        self._skill_chip_btn.clicked.connect(self._clear_active_skill_pill)
        self._skill_chip_btn.setVisible(False)
        att_lay.addWidget(self._skill_chip_btn)
        att_lay.addStretch()
        self._attach_row.setVisible(False)
        cc_lay.addWidget(self._attach_row)

        # Input row
        inp_row = QHBoxLayout()
        inp_row.setSpacing(4)
        self._input = QLineEdit()
        self._input.setFixedHeight(28)
        self._input.setPlaceholderText("Type a command or question...")
        self._input.setFont(QFont("Segoe UI", 8))
        self._input.setStyleSheet("""
            QLineEdit {
                background: #010a14; color: #e0f7fc;
                border: 1px solid #144460; border-radius: 4px;
                padding: 2px 8px;
            }
            QLineEdit:focus { border: 1px solid #00e5ff; }
        """)
        self._input.returnPressed.connect(self._send)
        self._setup_skill_autocomplete(self._input)
        inp_row.addWidget(self._input)

        self._send_btn = QPushButton("»")
        self._send_btn.setFixedSize(28, 28)
        self._send_btn.setFont(QFont("Segoe UI", 12, QFont.Weight.Bold))
        self._send_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._send_btn.setStyleSheet("""
            QPushButton {
                background: #00e5ff; color: #010a14;
                border: none; border-radius: 4px; font-weight: bold;
            }
            QPushButton:hover { background: #66f2ff; }
        """)
        self._send_btn.clicked.connect(self._send)
        inp_row.addWidget(self._send_btn)
        cc_lay.addLayout(inp_row)

        # Quick-capture action bar
        btn_scr = QPushButton("🖥  SCREEN")
        btn_scr.setFixedHeight(28)
        btn_scr.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        btn_scr.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_scr.setToolTip("Capture full screenshot behind BT-7274 for vision reasoning")
        btn_scr.setStyleSheet("""
            QPushButton {
                background: #010e1a; color: #88c0d0;
                border: 1px solid #144460; border-radius: 4px;
                padding: 0 8px; letter-spacing: 0.8px;
            }
            QPushButton:hover { color: #00e5ff; border-color: #00e5ff; background: rgba(0,229,255,0.10); }
        """)
        btn_scr.clicked.connect(self._capture_screen_context)
        cc_lay.addWidget(btn_scr)

        self._interrupt_btn = QPushButton("■  INTERRUPT (ESC)")
        self._interrupt_btn.setFixedHeight(28)
        self._interrupt_btn.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        self._interrupt_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._interrupt_btn.setStyleSheet("""
            QPushButton {
                background: rgba(255, 23, 68, 0.12); color: #ff4d6d;
                border: 1.5px solid #ff1744; border-radius: 4px; letter-spacing: 1px;
            }
            QPushButton:hover { background: rgba(255, 23, 68, 0.25); color: #ffffff; }
        """)
        self._interrupt_btn.clicked.connect(self._do_interrupt)
        cc_lay.addWidget(self._interrupt_btn)

        self._mute_btn = QPushButton("🎙  MICROPHONE ACTIVE")
        self._mute_btn.setFixedHeight(28)
        self._mute_btn.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        self._mute_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._mute_btn.setStyleSheet("""
            QPushButton {
                background: rgba(0, 255, 136, 0.12); color: #00ff88;
                border: 1.5px solid #00ff88; border-radius: 4px; letter-spacing: 1px;
            }
            QPushButton:hover { background: rgba(0, 255, 136, 0.25); }
        """)
        self._mute_btn.setToolTip("Mute / Unmute microphone (Alt+Shift+M / F4)")
        self._mute_btn.clicked.connect(self._toggle_mute)
        self._style_mute_btn()
        cc_lay.addWidget(self._mute_btn)

        lay.addWidget(cmd_card)
        return w

    def _build_quick_drawer(self) -> QWidget:
        """Floating overlay panel shown when the ⚙ header button is toggled."""
        _BTN_STYLE_PRI = f"""
            QPushButton {{
                background: #00091a; color: {C.PRI};
                border: 1px solid {C.PRI_DIM}; border-radius: 3px;
                text-align: left; padding: 0 8px;
            }}
            QPushButton:hover {{ background: {C.PRI_GHO}; border-color: {C.PRI}; }}
        """
        _BTN_STYLE_DIM = f"""
            QPushButton {{
                background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 3px;
                text-align: left; padding: 0 8px;
            }}
            QPushButton:hover {{ color: {C.PRI}; border-color: {C.BORDER_B}; }}
        """

        w = QWidget(self.centralWidget())
        w.setObjectName("QuickDrawer")
        w.setStyleSheet(f"""
            QWidget#QuickDrawer {{
                background: {C.DARK};
                border: 1px solid {C.BORDER_B};
                border-top: none;
                border-radius: 0 0 6px 6px;
            }}
        """)
        w.hide()

        lay = QVBoxLayout(w)
        lay.setContentsMargins(10, 8, 10, 10)
        lay.setSpacing(5)

        hdr = QLabel("◈ CONTROLS")
        hdr.setFont(QFont("Courier New", 7, QFont.Weight.Bold))
        hdr.setStyleSheet(f"color: {C.PRI_DIM}; background: transparent; "
                          f"border-bottom: 1px solid {C.BORDER}; padding-bottom: 4px;")
        lay.addWidget(hdr)

        fs_btn = QPushButton("⛶  FULLSCREEN  [F11]")
        fs_btn.setFixedHeight(26)
        fs_btn.setFont(QFont("Courier New", 7))
        fs_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        fs_btn.setStyleSheet(_BTN_STYLE_DIM)
        fs_btn.clicked.connect(self._toggle_fullscreen)
        lay.addWidget(fs_btn)

        sc_btn = QPushButton("⊞  CREATE DESKTOP SHORTCUT")
        sc_btn.setFixedHeight(26)
        sc_btn.setFont(QFont("Courier New", 7))
        sc_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        sc_btn.setStyleSheet(_BTN_STYLE_DIM)
        sc_btn.clicked.connect(self._create_desktop_shortcut)
        lay.addWidget(sc_btn)

        self._autostart_btn = QPushButton("◉  AUTO-START: OFF")
        self._autostart_btn.setFixedHeight(26)
        self._autostart_btn.setFont(QFont("Courier New", 7))
        self._autostart_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._autostart_btn.clicked.connect(self._toggle_autostart)
        lay.addWidget(self._autostart_btn)

        cust_btn = QPushButton("⚙  CUSTOMISE ASSISTANT")
        cust_btn.setFixedHeight(26)
        cust_btn.setFont(QFont("Courier New", 7))
        cust_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        cust_btn.setStyleSheet(_BTN_STYLE_DIM)
        cust_btn.clicked.connect(self._open_customize)
        lay.addWidget(cust_btn)

        self._gesture_drawer_btn = QPushButton("🖐  GESTURES: OFF")
        self._gesture_drawer_btn.setFixedHeight(26)
        self._gesture_drawer_btn.setFont(QFont("Courier New", 7))
        self._gesture_drawer_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._gesture_drawer_btn.setStyleSheet(_BTN_STYLE_DIM)
        self._gesture_drawer_btn.clicked.connect(lambda: self._toggle_gestures())
        lay.addWidget(self._gesture_drawer_btn)

        self._brief_btn = QPushButton()
        self._brief_btn.setFixedHeight(26)
        self._brief_btn.setFont(QFont("Courier New", 7))
        self._brief_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._brief_btn.clicked.connect(self._toggle_brief)
        lay.addWidget(self._brief_btn)

        # ── Wake word ──────────────────────────────────────────────────────────
        self._wake_btn = QPushButton()
        self._wake_btn.setFixedHeight(26)
        self._wake_btn.setFont(QFont("Courier New", 7))
        self._wake_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._wake_btn.clicked.connect(self._toggle_wake_word)
        lay.addWidget(self._wake_btn)

        self._wake_sleep_btn = QPushButton()
        self._wake_sleep_btn.setFixedHeight(26)
        self._wake_sleep_btn.setFont(QFont("Courier New", 7))
        self._wake_sleep_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._wake_sleep_btn.clicked.connect(self._tap_wake_manual)
        lay.addWidget(self._wake_sleep_btn)
        # Neutral placeholder now; the real state (which may load the model to
        # check readiness) is resolved lazily the first time the drawer opens.
        self._wake_btn.setText("🎙  WAKE WORD")
        self._wake_btn.setStyleSheet(_BTN_STYLE_DIM)
        self._wake_sleep_btn.hide()

        self._ptt_btn = QPushButton()
        self._ptt_btn.setFixedHeight(26)
        self._ptt_btn.setFont(QFont("Courier New", 7))
        self._ptt_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._ptt_btn.clicked.connect(self._toggle_ptt)
        lay.addWidget(self._ptt_btn)

        self._refresh_talk_btns()

        audio_btn = QPushButton("🎧  AUDIO DEVICES")
        audio_btn.setFixedHeight(26)
        audio_btn.setFont(QFont("Courier New", 7))
        audio_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        audio_btn.setStyleSheet(_BTN_STYLE_DIM)
        audio_btn.clicked.connect(self._open_audio_devices)
        lay.addWidget(audio_btn)

        cam_dev_btn = QPushButton("📹  CAMERA DEVICE")
        cam_dev_btn.setFixedHeight(26)
        cam_dev_btn.setFont(QFont("Courier New", 7))
        cam_dev_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        cam_dev_btn.setStyleSheet(_BTN_STYLE_DIM)
        cam_dev_btn.clicked.connect(self._open_camera_devices)
        lay.addWidget(cam_dev_btn)

        mem_btn = QPushButton("🧠  MEMORY")
        mem_btn.setFixedHeight(26)
        mem_btn.setFont(QFont("Courier New", 7))
        mem_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        mem_btn.setStyleSheet(_BTN_STYLE_DIM)
        mem_btn.clicked.connect(self._open_memory_panel)
        lay.addWidget(mem_btn)

        plugin_btn = QPushButton("🧩  PLUGINS")
        plugin_btn.setFixedHeight(26)
        plugin_btn.setFont(QFont("Courier New", 7))
        plugin_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        plugin_btn.setStyleSheet(_BTN_STYLE_DIM)
        plugin_btn.clicked.connect(self._open_plugin_manager)
        lay.addWidget(plugin_btn)

        settings_btn = QPushButton("⚙  PLUGIN SETTINGS")
        settings_btn.setFixedHeight(26)
        settings_btn.setFont(QFont("Courier New", 7))
        settings_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        settings_btn.setStyleSheet(_BTN_STYLE_DIM)
        settings_btn.clicked.connect(self._open_plugin_settings)
        lay.addWidget(settings_btn)

        w.adjustSize()
        return w

    def _toggle_drawer(self, checked: bool):
        if checked:
            self._refresh_wake_btns()   # resolve wake state on open (lazy)
            self._position_quick_drawer()
            self._quick_drawer.show()
            self._quick_drawer.raise_()
        else:
            self._quick_drawer.hide()

    def _position_quick_drawer(self):
        if not hasattr(self, '_quick_drawer'):
            return
        _W = 220
        self._quick_drawer.setFixedWidth(_W)
        self._quick_drawer.adjustSize()
        self._quick_drawer.setGeometry(12, 54, _W, self._quick_drawer.sizeHint().height())

    def _update_gesture_btn_ui(self, active: bool, label_override: str = ""):
        btn_txt = f"◈ GESTURES: {label_override}" if label_override else ("◈ GESTURES: ON" if active else "◈ GESTURES: OFF")
        short_txt = f"🖐  GESTURES: {label_override}" if label_override else ("🖐  GESTURES: " + ("ON" if active else "OFF"))
        if hasattr(self, '_gesture_btn'):
            self._gesture_btn.blockSignals(True)
            self._gesture_btn.setChecked(active)
            self._gesture_btn.setText(btn_txt)
            self._gesture_btn.setStyleSheet(f"""
                QPushButton {{
                    background: {'#002b3d' if active else C.PANEL2};
                    color: {C.PRI if active else C.TEXT_MED};
                    border: 1px solid {C.PRI if active else C.BORDER_B};
                    border-radius: 2px; padding: 0 10px;
                    letter-spacing: 1px; font-weight: bold;
                }}
                QPushButton:hover {{ color: {C.PRI}; border-color: {C.PRI}; background: {C.PRI_GHO}; }}
            """)
            self._gesture_btn.blockSignals(False)

        if hasattr(self, '_gesture_drawer_btn'):
            self._gesture_drawer_btn.setText(short_txt)
            self._gesture_drawer_btn.setStyleSheet(f"""
                QPushButton {{
                    background: {C.PRI_GHO if active else 'transparent'};
                    color: {C.PRI if active else C.TEXT_MED};
                    border: 1px solid {C.PRI if active else C.BORDER};
                    border-radius: 3px;
                    text-align: left; padding: 0 8px;
                }}
                QPushButton:hover {{ color: {C.PRI}; border-color: {C.BORDER_B}; }}
            """)

        if hasattr(self, '_customize_overlay') and self._customize_overlay and self._customize_overlay.isVisible():
            if hasattr(self._customize_overlay, '_gesture_chk'):
                self._customize_overlay._gesture_chk.blockSignals(True)
                self._customize_overlay._gesture_chk.setChecked(active)
                self._customize_overlay._gesture_chk.setText(short_txt)
                self._customize_overlay._gesture_chk.setStyleSheet(f"""
                    QPushButton {{
                        background: {C.PRI_GHO if active else 'transparent'};
                        color: {C.PRI if active else C.TEXT_MED};
                        border: 1px solid {C.PRI if active else C.BORDER};
                        border-radius: 4px; padding: 0 10px;
                    }}
                """)
                self._customize_overlay._gesture_chk.blockSignals(False)

    def _on_p2a_state_ui(self, st, rect) -> None:
        ov = getattr(self, "_p2a_overlay", None)
        if ov is None:
            return
        geo = getattr(self, "_p2a_geo", None)
        dpr = max(float(getattr(self, "_p2a_dpr", 1.0) or 1.0), 0.5)
        try:
            if st.value in ("ANCHORED", "RESIZING"):
                ov.set_gesture_mode(True)
                if not ov.isVisible():
                    ov.show()
                    ov.raise_()
                if rect is not None and geo is not None:
                    lx = int(round((rect.x - geo.x() * dpr) / dpr))
                    ly = int(round((rect.y - geo.y() * dpr) / dpr))
                    lw = int(round(rect.width / dpr))
                    lh = int(round(rect.height / dpr))
                    ov.set_live_rect(lx, ly, lw, lh)
                else:
                    ov.clear_rect()
            elif st.value == "IDLE":
                ov.clear_rect()
                ov.hide()
        except Exception as exc:
            print(f"[P2A] BLOCKED_BY=overlay_state_err: {exc}", file=sys.stderr, flush=True)

    def _on_p2a_vision_ui(self, raw_bytes: bytes, mime: str) -> None:
        if not raw_bytes:
            self._log.append_log("WRN: Point-to-Ask capture failed — no desktop region captured.")
            return
        self._send_screen_crop_image(
            bytes(raw_bytes),
            mime or "image/jpeg",
            "Explain what is inside this selected screen region concisely and highlight any errors.",
            label="POINT-TO-ASK",
        )

    def _on_p2a_hide_ui(self) -> None:
        ov = getattr(self, "_p2a_overlay", None)
        if ov is not None:
            ov.hide()

    def _on_p2a_flash_ui(self) -> None:
        ov = getattr(self, "_p2a_overlay", None)
        if ov is not None:
            ov.flash_capture_complete()

    def _toggle_gestures(self, checked: bool = None):
        if checked is None:
            is_active = bool(self._gesture_tracker and self._gesture_tracker.is_running)
            checked = not is_active
        if checked:
            try:
                from core.gesture_tracker import GestureTracker as _GT
            except Exception:
                _GT = GestureTracker

            if _GT is None:
                self._log.append_log("ERR: Gesture Tracker not available (opencv/mediapipe missing).")
                self._update_gesture_btn_ui(False)
                return

            from memory.config_manager import get_camera_index, is_camera_user_selected
            cam_idx = get_camera_index()
            strict_cam = is_camera_user_selected()

            # Cleanly retire any previous tracker instance (unique consumer ID prevents release races).
            prev_gt = self._gesture_tracker
            self._gesture_tracker = None
            self._gesture_gen = getattr(self, "_gesture_gen", 0) + 1
            cur_gen = self._gesture_gen
            if prev_gt is not None:
                try:
                    prev_gt._running = False
                    prev_gt.emergency_release()
                except Exception:
                    pass
                threading.Thread(target=prev_gt.stop, daemon=True, name="stop-gesture-tracker-prev").start()

            self._gesture_active_logged = False
            self._gesture_preview_dismissed = False
            self._update_gesture_btn_ui(False, label_override="STARTING...")

            # Wire live Point-to-Ask controller + crisp click-through HUD overlay
            # All UI updates marshal strictly via real PyQt6 signals (safe from camera thread & Wayland).
            _p2a_ctrl = None
            try:
                from core.vision.point_to_ask import MonitorBounds, PointToAskController
                from core.vision.selection_overlay import SelectionOverlay

                scr = QApplication.primaryScreen()
                geo = scr.geometry() if scr is not None else None
                dpr = float(scr.devicePixelRatio()) if scr is not None else 1.0
                self._p2a_geo = geo
                self._p2a_dpr = dpr
                if geo is not None:
                    mon = MonitorBounds(
                        left=int(round(geo.x() * dpr)),
                        top=int(round(geo.y() * dpr)),
                        width=int(round(geo.width() * dpr)),
                        height=int(round(geo.height() * dpr)),
                    )
                else:
                    mon = MonitorBounds(0, 0, 1920, 1080)

                if getattr(self, "_p2a_overlay", None) is None:
                    self._p2a_overlay = SelectionOverlay(
                        gesture_click_through=True,
                        enable_outer_dim=True,
                    )
                ov = self._p2a_overlay
                if geo is not None:
                    ov.setGeometry(geo)

                def _on_p2a_vision(ctx, _rect):
                    import base64 as _b64
                    if ctx.image_b64:
                        raw = _b64.b64decode(ctx.image_b64)
                        self._p2a_vision_sig.emit(raw, ctx.image_mime or "image/jpeg")
                    self._p2a_flash_sig.emit()
                    return "dispatched"

                _p2a_ctrl = PointToAskController(
                    monitor=mon,
                    dpr=dpr,
                    flip_x=False,  # GestureTracker already mirrors frame once via cv2.flip(frame, 1)
                    margin=0.06,
                    debug="--point-to-ask-debug" in sys.argv,
                    overlay_hide_fn=lambda: (self._p2a_hide_sig.emit(), self._external_hide_sig.emit()),
                    overlay_restore_fn=lambda: self._external_restore_sig.emit(),
                    vision_dispatch_fn=_on_p2a_vision,
                    on_state_change=lambda st, rect: self._p2a_state_sig.emit(st, rect),
                    self_hwnd=int(self.winId()) if sys.platform == "win32" else None,
                )
            except Exception as _p2a_exc:
                import traceback as _tb
                print(f"[P2A] BLOCKED_BY=init_error: {_p2a_exc}", file=sys.stderr, flush=True)
                _tb.print_exc(file=sys.stderr)
                _p2a_ctrl = None

            try:
                gt = _GT(
                    camera_index=cam_idx,
                    strict_index=strict_cam,
                    on_feedback=lambda txt, _g=cur_gen: self._gesture_feedback_sig.emit(txt) if _g == self._gesture_gen else None,
                    on_swipe=lambda d, _g=cur_gen: self._gesture_swipe_sig.emit(d) if _g == self._gesture_gen else None,
                    on_pan=lambda dx, dy, _g=cur_gen: self._gesture_pan_sig.emit(dx, dy) if _g == self._gesture_gen else None,
                    on_finger_pointer=lambda x, y, act, _g=cur_gen: self._finger_pointer_sig.emit(x, y, act) if _g == self._gesture_gen else None,
                    on_frame=lambda fr, _g=cur_gen: self._pip_np_frame_sig.emit(fr) if _g == self._gesture_gen else None,
                    on_log=lambda txt, _g=cur_gen: self._log.append_log(txt) if _g == self._gesture_gen else None,
                    on_disable=lambda _g=cur_gen: self._disable_gestures_sig.emit() if _g == self._gesture_gen else None,
                    on_state=lambda st, det, _g=cur_gen: self._gesture_state_sig.emit(st, det, _g),
                    pilot_lock=bool(getattr(self, "_pilot_lock_enabled", True)),
                    point_to_ask=_p2a_ctrl,
                )
                self._gesture_tracker = gt
                if hasattr(self, "_current_gesture_profile"):
                    gt.set_profile(self._current_gesture_profile)
                if getattr(self, "_pilot_reset_pending", False):
                    self._pilot_reset_pending = False
                    try:
                        gt.reset_pilot()
                    except Exception:
                        pass
                started = bool(gt.start())
            except Exception as exc:
                started = False
                self._gesture_tracker = None
                self._log.append_log(f"ERR: Gesture module isolated safely ({exc}).")
                try:
                    from core.subsystem_health import get_health_tracker
                    get_health_tracker().set_status("gestures", "degraded", str(exc)[:40], str(exc))
                except Exception:
                    pass
                self._update_gesture_btn_ui(False)
                return

            if started:
                # Stay in STARTING state until CameraManager confirms real frames arrive.
                self.hud.show_gesture_feedback("◈ GESTURE TRACKING STARTING...")
                self._log.append_log(f"SYS: Starting Gesture Tracking (camera index {cam_idx})...")
            else:
                self._gesture_tracker = None
                self._update_gesture_btn_ui(False)
                try:
                    from core.subsystem_health import get_health_tracker
                    get_health_tracker().set_status("gestures", "degraded", "Camera unavailable")
                except Exception:
                    pass
        else:
            self._gesture_active_logged = False
            self._gesture_gen = getattr(self, "_gesture_gen", 0) + 1
            gt = self._gesture_tracker
            self._gesture_tracker = None
            if gt:
                try:
                    gt._running = False
                    gt.emergency_release()
                except Exception:
                    pass
                threading.Thread(target=gt.stop, daemon=True, name="stop-gesture-tracker").start()
            if hasattr(self, '_pip_overlay') and not getattr(self, "_live_hud_active", False):
                self._pip_overlay.hide()
            self.hud.show_gesture_feedback("◈ GESTURE TRACKING OFF")
            self._log.append_log("SYS: Gesture Tracking stopped.")
            self._update_gesture_btn_ui(False)
            try:
                from core.subsystem_health import get_health_tracker
                get_health_tracker().set_status("gestures", "disabled", "Standby (off)")
            except Exception:
                pass

    def _reposition_pip(self, force: bool = False) -> None:
        if not hasattr(self, '_pip_overlay'):
            return
        if getattr(self._pip_overlay, '_user_dragged', False) and not force:
            return
        pw, ph = WebcamPIPOverlay._W, WebcamPIPOverlay._H
        cursor_pos = QCursor.pos()
        screen = QGuiApplication.screenAt(cursor_pos) or QApplication.primaryScreen()
        if screen:
            geo = screen.availableGeometry()
            x = geo.x() + max(0, (geo.width() - pw) // 2)
            y = geo.y() + 8
        else:
            cw = self.centralWidget()
            x = max(0, ((cw.width() if cw else 1920) - pw) // 2)
            y = 58
        self._pip_overlay.setGeometry(x, y, pw, ph)
        if hasattr(self._pip_overlay, "_ensure_kwin_top_rule"):
            self._pip_overlay._ensure_kwin_top_rule(x, y)
        if hasattr(self._pip_overlay, "_apply_topmost_win32"):
            self._pip_overlay._apply_topmost_win32(x, y, pw, ph)
        self._sync_pip_opacity()

    def _toggle_webcam_pip(self, enable: bool = None) -> bool:
        """Open/close mirrored Live Camera HUD backed by the Shared Camera Hub ('live_hud')."""
        if not hasattr(self, '_pip_overlay'):
            return False
        if enable is None:
            enable = not (self._pip_overlay.isVisible() or getattr(self, "_live_hud_active", False))

        if enable:
            self._live_hud_active = True
            self._gesture_preview_dismissed = False
            self._live_hud_stop.clear()
            self._reposition_pip(force=not getattr(self._pip_overlay, '_user_dragged', False))
            self._pip_overlay.show_camera_status("LIVE HUD — OPENING CAMERA...", is_error=False)
            self._pip_overlay.show()
            self._pip_overlay.raise_()
            QTimer.singleShot(40, lambda: self._reposition_pip(force=not getattr(self._pip_overlay, '_user_dragged', False)))
            if hasattr(self, "vision_card"):
                self.vision_card.set_live_hud_state("ON", "Live Camera HUD active (mirrored, capped at 22 FPS)")

            if self._live_hud_thread is None or not self._live_hud_thread.is_alive():
                def _hud_worker():
                    from core.camera_manager import get_camera_manager, STATE_ERROR, STATE_RECONNECTING
                    mgr = get_camera_manager()
                    ok = False
                    try:
                        ok = bool(mgr.acquire("live_hud"))
                        if not ok:
                            err = "Camera unavailable — permission denied or busy."
                            if hasattr(self, "vision_card"):
                                self.vision_card.set_live_hud_state("NO CAM", err)
                            self._pip_status_sig.emit(err, True)
                            return
                        last_fid = 0
                        min_dt = 1.0 / 22.0
                        last_emit = 0.0
                        while not self._live_hud_stop.is_set() and getattr(self, "_live_hud_active", False):
                            if self._gestures_delivering_frames():
                                self._live_hud_stop.wait(0.08)
                                continue
                            fid, fr, _ts = mgr.get_latest_frame(
                                last_frame_id=last_fid,
                                timeout=0.25,
                                copy=False,
                                consumer_name="live_hud",
                            )
                            if fr is not None:
                                last_fid = fid
                                if not self._pip_overlay.isVisible() or self._pip_overlay.isMinimized():
                                    self._live_hud_stop.wait(0.05)
                                    continue
                                now = time.monotonic()
                                if (now - last_emit) < min_dt:
                                    continue
                                last_emit = now
                                try:
                                    import cv2 as _cv2
                                    mirrored = _cv2.flip(fr, 1)
                                except Exception:
                                    mirrored = fr[:, ::-1].copy()
                                self._pip_np_frame_sig.emit(mirrored)
                                if hasattr(self, "vision_card"):
                                    self.vision_card.set_live_hud_state("ON", "Live Camera HUD active (mirrored, capped at 22 FPS)")
                            else:
                                st, det = mgr.get_state()
                                if st == STATE_RECONNECTING:
                                    self._pip_status_sig.emit("Camera disconnected — retrying...", False)
                                elif st == STATE_ERROR:
                                    err_txt = det or "Camera unavailable — permission denied or disconnected."
                                    if hasattr(self, "vision_card"):
                                        self.vision_card.set_live_hud_state("NO CAM", err_txt)
                                    self._pip_status_sig.emit(err_txt, True)
                                    self._live_hud_stop.wait(0.5)
                    except Exception as exc:
                        err_txt = f"Camera error: {exc}"
                        if hasattr(self, "vision_card"):
                            self.vision_card.set_live_hud_state("NO CAM", err_txt)
                    finally:
                        if ok:
                            try:
                                mgr.release("live_hud", join_timeout=0.5)
                            except Exception:
                                pass

                self._live_hud_thread = threading.Thread(target=_hud_worker, daemon=True, name="bt-live-hud-feed")
                self._live_hud_thread.start()
            return True
        else:
            self._live_hud_active = False
            self._gesture_preview_dismissed = True
            self._live_hud_stop.set()
            try:
                from core.camera_manager import get_camera_manager
                get_camera_manager().release("live_hud", join_timeout=0.5)
            except Exception:
                pass
            if self._pip_overlay.isVisible():
                self._pip_overlay._suppress_close_cb = True
                try:
                    self._pip_overlay.hide()
                finally:
                    self._pip_overlay._suppress_close_cb = False
            if hasattr(self, "vision_card"):
                self.vision_card.set_live_hud_state("OFF", "")
            return False

    def toggle_gestures(self, enable: bool = None) -> bool:
        """Thread-safe toggle or set gesture tracking state from voice/commands/plugins."""
        from PyQt6.QtCore import QThread
        if self.thread() == QThread.currentThread():
            self._toggle_gestures(enable)
        else:
            self._toggle_gestures_sig.emit(enable)
        return bool(enable) if enable is not None else bool(self._gesture_tracker and self._gesture_tracker.is_running)

    def cycle_gesture_profile(self) -> str:
        """Cycle gesture profile across Balanced -> Snap/Flick -> Precision."""
        try:
            from core.gesture_tracker import GESTURE_PROFILES
            keys = list(GESTURE_PROFILES.keys())
        except Exception:
            keys = ["balanced", "snap", "precision"]
        cur = self.get_gesture_profile()
        idx = keys.index(cur) if cur in keys else 0
        next_p = keys[(idx + 1) % len(keys)]
        self.set_gesture_profile(next_p)
        return next_p

    def set_gesture_profile(self, profile: str) -> bool:
        """Set gesture profile on gesture tracker and update HUD button."""
        p = (profile or "").strip().lower()
        self._current_gesture_profile = p
        if hasattr(self, "_gesture_tracker") and self._gesture_tracker:
            try:
                self._gesture_tracker.set_profile(p)
            except Exception:
                pass
        if hasattr(self, "_gesture_prof_btn"):
            p_display = p.upper()
            if p == "snap":
                p_display = "SNAP/FLICK"
            self._gesture_prof_btn.setText(f"🎯  {p_display}")
        self._log.append_log(f"SYS: Gesture sensitivity profile set to {p.upper()}.")
        return True

    def get_gesture_profile(self) -> str:
        """Get active gesture profile."""
        if hasattr(self, "_gesture_tracker") and self._gesture_tracker:
            try:
                return self._gesture_tracker.get_profile()
            except Exception:
                pass
        return getattr(self, "_current_gesture_profile", "balanced")

    def _on_hud_wake_clicked(self):
        if callable(self.on_wake_clicked):
            self.on_wake_clicked()
        elif callable(self.exit_sleep_mode):
            self.exit_sleep_mode(reason="HUD tapped")
        else:
            self.set_sleep_mode(False)

    def _toggle_standby_btn(self):
        if callable(self.on_sleep_toggle):
            self.on_sleep_toggle()
        elif callable(self.toggle_sleep_mode):
            self.toggle_sleep_mode()
        else:
            self.set_sleep_mode(not self.hud.sleeping)

    def set_sleep_mode(self, sleeping: bool):
        sleeping = bool(sleeping)
        self.hud.set_sleep_mode(sleeping)
        if hasattr(self, '_standby_btn'):
            self._standby_btn.setChecked(sleeping)
            self._standby_btn.setText("⚡ ASLEEP" if sleeping else "⚡ STANDBY")
        if sleeping:
            self._metric_tmr.setInterval(10000)
            if getattr(self, '_gesture_tracker', None):
                try:
                    self._gesture_tracker.emergency_release()
                except Exception:
                    pass
                if self._gesture_tracker.is_running:
                    try:
                        self._toggle_gestures(False)
                    except Exception:
                        pass
            if getattr(self, '_pip_overlay', None) and self._pip_overlay.isVisible():
                self._pip_was_open = True
                self._toggle_webcam_pip(False)
            else:
                self._pip_was_open = False
        else:
            self._metric_tmr.setInterval(2000)
            if getattr(self, '_pip_was_open', False):
                self._toggle_webcam_pip(True)
                self._pip_was_open = False

    _THEME_PALETTES = [
        ("#00e5ff", "CYAN BT-7274"),
        ("#ff7b00", "SRS AMBER"),
        ("#ff3355", "CRIMSON PROTOCOL"),
        ("#00ff88", "MATRIX EMERALD"),
        ("#a855f7", "CYBER VIOLET"),
        ("#38bdf8", "TITAN BLUE"),
    ]

    def _on_gesture_swipe(self, direction: str):
        """Hand swipe triggers tactical servo glance and feedback."""
        direction = (direction or "").lower()
        if direction in ("left", "prev"):
            self.hud.glance(-1.0, 0.0, hold=0.6)
            self.hud.show_gesture_feedback("◈ TRACK PREV ⏮")
        elif direction in ("right", "next"):
            self.hud.glance(1.0, 0.0, hold=0.6)
            self.hud.show_gesture_feedback("◈ TRACK NEXT ⏭")
        else:
            self.hud.glance(0.0, -1.0, hold=0.5)
            self.hud.show_gesture_feedback("◈ TACTICAL OPTIC SCAN")
        _play_bt_hologram_sound()

    def _on_gesture_zoom(self, scale: float):
        pass

    def _on_gesture_pan(self, dx: float, dy: float):
        self.hud.glance(dx * 0.85, -dy * 0.85, hold=0.35)

    def _build_input_row(self) -> QHBoxLayout:
        row = QHBoxLayout(); row.setSpacing(5)
        self._input = QLineEdit()
        self._input.setPlaceholderText("Type a command or question…")
        self._input.setFont(QFont("Courier New", 9))
        self._input.setFixedHeight(30)
        self._input.setStyleSheet(f"""
            QLineEdit {{
                background: #000d14; color: {C.WHITE};
                border: 1px solid {C.BORDER}; border-radius: 3px; padding: 3px 7px;
            }}
            QLineEdit:focus {{ border: 1px solid {C.PRI}; }}
        """)
        self._input.returnPressed.connect(self._send)
        row.addWidget(self._input)

        send = QPushButton("▸")
        send.setFixedSize(30, 30)
        send.setFont(QFont("Courier New", 11, QFont.Weight.Bold))
        send.setCursor(Qt.CursorShape.PointingHandCursor)
        send.setStyleSheet(f"""
            QPushButton {{
                background: {C.PANEL}; color: {C.PRI};
                border: 1px solid {C.PRI_DIM}; border-radius: 3px;
            }}
            QPushButton:hover {{ background: {C.PRI_GHO}; border: 1px solid {C.PRI}; }}
        """)
        send.clicked.connect(self._send)
        row.addWidget(send)
        return row

    def _build_content_panel(self) -> QWidget:
        """
        Collapsible holographic glassmorphic news & briefing carousel panel.
        Contains inside-border navigation arrows (◀ / ▶) and prominent close cross (✕).
        """
        w = QWidget()
        w.setObjectName("ContentPanel")
        w.setStyleSheet(f"""
            QWidget#ContentPanel {{
                background: {C.PANEL};
                border-top: 2px solid {C.PRI_DIM};
                border-bottom: 1px solid {C.BORDER_B};
            }}
        """)
        w.hide()

        lay = QVBoxLayout(w)
        lay.setContentsMargins(10, 6, 10, 8)
        lay.setSpacing(4)

        # ── header row ───────────────────────────────────────────────────────
        hdr = QHBoxLayout(); hdr.setSpacing(8)

        dot = QLabel("◈")
        dot.setFont(QFont("Courier New", 10, QFont.Weight.Bold))
        dot.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        hdr.addWidget(dot)

        self._content_title_lbl = QLabel("NEWS & BRIEFINGS")
        self._content_title_lbl.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        self._content_title_lbl.setStyleSheet(
            f"color: {C.PRI}; background: transparent; letter-spacing: 1px;"
        )
        hdr.addWidget(self._content_title_lbl)

        hdr.addStretch()

        # Carousel Page Indicator
        self._carousel_counter_lbl = QLabel("[ 1 / 1 ]")
        self._carousel_counter_lbl.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        self._carousel_counter_lbl.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        hdr.addWidget(self._carousel_counter_lbl)

        self._content_ts_lbl = QLabel("")
        self._content_ts_lbl.setFont(QFont("Courier New", 7))
        self._content_ts_lbl.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
        hdr.addWidget(self._content_ts_lbl)

        # Trash / Clear Info Button
        self._content_trash_btn = QPushButton("🗑")
        self._content_trash_btn.setFont(QFont("Segoe UI Emoji", 9) if _OS == "Windows" else QFont("Segoe UI", 9))
        self._content_trash_btn.setFixedSize(22, 22)
        self._content_trash_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._content_trash_btn.setToolTip("Discard & Clear Info (or Swipe Down)")
        self._content_trash_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {C.TEXT_DIM};
                border: 1px solid {C.BORDER}; border-radius: 3px;
            }}
            QPushButton:hover {{ color: {C.RED}; border-color: {C.RED}; background: rgba(255, 23, 68, 0.15); }}
        """)
        self._content_trash_btn.clicked.connect(self._trash_content_panel)
        hdr.addWidget(self._content_trash_btn)

        # Prominent Close Cross Button
        self._content_close_btn = QPushButton("✕")
        self._content_close_btn.setFont(QFont("Courier New", 10, QFont.Weight.Bold))
        self._content_close_btn.setFixedSize(22, 22)
        self._content_close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._content_close_btn.setToolTip("Close News Panel (or Swipe Down)")
        self._content_close_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {C.TEXT_DIM};
                border: 1px solid {C.BORDER}; border-radius: 3px;
            }}
            QPushButton:hover {{ color: {C.RED}; border-color: {C.RED}; background: rgba(255, 51, 85, 0.15); }}
        """)
        self._content_close_btn.clicked.connect(self._close_content_panel)
        hdr.addWidget(self._content_close_btn)
        lay.addLayout(hdr)

        # ── body row with inside-border navigation arrows ────────────────────
        body_row = QHBoxLayout(); body_row.setSpacing(6)

        # Inside Left Border Arrow (◀ PREV)
        self._nav_left_btn = QPushButton("◀")
        self._nav_left_btn.setFixedWidth(28)
        self._nav_left_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        self._nav_left_btn.setFont(QFont("Courier New", 12, QFont.Weight.Bold))
        self._nav_left_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._nav_left_btn.setToolTip("Previous News (or Swipe Right)")
        self._nav_left_btn.setStyleSheet(f"""
            QPushButton {{
                background: rgba(0, 13, 20, 0.80); color: {C.PRI};
                border: 1px solid {C.BORDER}; border-radius: 4px;
            }}
            QPushButton:hover {{
                color: {C.WHITE}; border-color: {C.PRI}; background: {C.PRI_GHO};
            }}
        """)
        self._nav_left_btn.clicked.connect(self._prev_news_item)
        body_row.addWidget(self._nav_left_btn)

        # Middle Text Display Area (Transparent / Glassmorphic)
        self._content_display = QTextEdit()
        self._content_display.setReadOnly(True)
        self._content_display.setFont(QFont("Courier New", 9))
        self._content_display.setMinimumHeight(70)
        self._content_display.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )
        self._content_display.setStyleSheet(f"""
            QTextEdit {{
                background: {C.DARK};
                color: {C.TEXT};
                border: 1px solid {C.BORDER};
                border-radius: 4px;
                padding: 6px 10px;
                selection-background-color: {C.PRI_GHO};
            }}
            QScrollBar:vertical {{
                background: {C.BG}; width: 6px; border: none;
            }}
            QScrollBar::handle:vertical {{
                background: {C.BORDER_B}; border-radius: 3px; min-height: 16px;
            }}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
                height: 0; border: none;
            }}
        """)
        body_row.addWidget(self._content_display)

        # Inside Right Border Arrow (NEXT ▶)
        self._nav_right_btn = QPushButton("▶")
        self._nav_right_btn.setFixedWidth(28)
        self._nav_right_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        self._nav_right_btn.setFont(QFont("Courier New", 12, QFont.Weight.Bold))
        self._nav_right_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._nav_right_btn.setToolTip("Next News (or Swipe Left)")
        self._nav_right_btn.setStyleSheet(f"""
            QPushButton {{
                background: rgba(0, 13, 20, 0.80); color: {C.PRI};
                border: 1px solid {C.BORDER}; border-radius: 4px;
            }}
            QPushButton:hover {{
                color: {C.WHITE}; border-color: {C.PRI}; background: {C.PRI_GHO};
            }}
        """)
        self._nav_right_btn.clicked.connect(self._next_news_item)
        body_row.addWidget(self._nav_right_btn)

        lay.addLayout(body_row)
        return w

    def _show_content(self, title: str, text: str):
        """Slot — runs on Qt main thread. Updates and displays news carousel with sci-fi sound."""
        import time as _time
        _play_bt_hologram_sound()
        self.hud.glance(0.0, -0.85, hold=1.3)
        self._content_title_lbl.setText(title.upper()[:48])
        self._content_ts_lbl.setText(_time.strftime("%H:%M:%S"))

        raw = (text or "").strip()
        items = []
        # Parse by numbered items, bullets, or paragraphs
        parts = re.split(r'\n\s*(?:(?:\d+[\.\)]|\-|\*|•|##+)\s+)', raw)
        if len(parts) > 1:
            for p in parts:
                p_str = p.strip()
                if p_str:
                    items.append(p_str)
        else:
            paragraphs = [p.strip() for p in raw.split("\n\n") if p.strip()]
            if len(paragraphs) > 1:
                items = paragraphs
            else:
                items = [raw] if raw else ["No news items received."]

        self._news_items = items
        self._current_news_idx = 0
        self._update_news_card()

        # Spawn floating rectangular news widgets on left & right of HUD with arrows
        structured_cards = []
        for i, it in enumerate(items[:6]):
            lines = [l.strip(" #*-•") for l in it.strip().splitlines() if l.strip()]
            t = lines[0] if lines else f"News #{i+1}"
            b = it.strip()
            structured_cards.append({"title": t, "body": b})
        self.hud.set_floating_news(structured_cards)

        first_show = not self._content_panel.isVisible()
        self._content_panel.show()
        self._content_panel.raise_()
        if first_show:
            total = self._center_split.height()
            self._center_split.setSizes([max(total - 230, 120), 230])

    def _on_floating_card_clicked(self, card: dict):
        title = card.get("title", "NEWS")
        body = card.get("body", "")
        self._content_title_lbl.setText(title.upper()[:48])
        self._content_display.setPlainText(body)
        self._content_panel.show()
        self._content_panel.raise_()
        self.hud.show_gesture_feedback(f"◈ OPENED: {title[:18]} ↗")
        self.hud.glance(0.0, -0.6, hold=1.0)


    def _update_news_card(self):
        if not hasattr(self, '_news_items') or not self._news_items:
            self._content_display.setPlainText("")
            if hasattr(self, '_carousel_counter_lbl'):
                self._carousel_counter_lbl.setText("[ 0 / 0 ]")
            return
        total = len(self._news_items)
        idx = max(0, min(total - 1, self._current_news_idx))
        self._current_news_idx = idx
        if hasattr(self, '_carousel_counter_lbl'):
            self._carousel_counter_lbl.setText(f"[ {idx + 1} / {total} ]")
        item_text = self._news_items[idx]
        self._content_display.setPlainText(item_text)
        self._content_display.moveCursor(self._content_display.textCursor().MoveOperation.Start)

    def _next_news_item(self):
        if hasattr(self, '_news_items') and len(self._news_items) > 1:
            self._current_news_idx = (self._current_news_idx + 1) % len(self._news_items)
            self._update_news_card()
            _play_bt_hologram_sound()
            self.hud.show_gesture_feedback(f"◈ NEWS [{self._current_news_idx + 1}/{len(self._news_items)}] ▶")
            self.hud.glance(1.0, -0.4, hold=0.5)

    def _prev_news_item(self):
        if hasattr(self, '_news_items') and len(self._news_items) > 1:
            self._current_news_idx = (self._current_news_idx - 1) % len(self._news_items)
            self._update_news_card()
            _play_bt_hologram_sound()
            self.hud.show_gesture_feedback(f"◈ NEWS [{self._current_news_idx + 1}/{len(self._news_items)}] ◀")
            self.hud.glance(-1.0, -0.4, hold=0.5)

    def _emergency_stop_gestures(self):
        """Keyboard failsafe (F8 / ESC): immediately release mouse button and stop gestures."""
        if getattr(self, "_gesture_tracker", None):
            self._toggle_gestures(False)

    def _on_pilot_lock_toggled(self, enabled: bool) -> None:
        """Persist the Pilot Lock setting and apply it to the running gesture tracker."""
        self._pilot_lock_enabled = bool(enabled)
        try:
            from memory.config_manager import save_pilot_lock_enabled
            save_pilot_lock_enabled(self._pilot_lock_enabled)
        except Exception:
            pass
        gt = getattr(self, "_gesture_tracker", None)
        if gt is not None and hasattr(gt, "set_pilot_lock"):
            try:
                gt.set_pilot_lock(self._pilot_lock_enabled)
            except Exception:
                pass
        if hasattr(self, "vision_card"):
            self.vision_card.set_pilot_lock_state(self._pilot_lock_enabled, emit=False)
        if hasattr(self, "hud"):
            self.hud.show_gesture_feedback(
                "◈ PILOT LOCK: ON — LOOK AT CAMERA" if self._pilot_lock_enabled else "◈ PILOT LOCK: OFF"
            )

    def set_pilot_lock(self, enabled: bool) -> None:
        """Set Pilot Lock on or off from any thread (updates the toggle and tracker)."""
        if hasattr(self, "vision_card"):
            self.vision_card.set_pilot_lock_state(bool(enabled), emit=False)
        self._on_pilot_lock_toggled(bool(enabled))

    def reset_pilot(self) -> None:
        """Pilot Lock: forget the locked Pilot so the next clear steady face locks again."""
        gt = getattr(self, "_gesture_tracker", None)
        if gt is not None and hasattr(gt, "reset_pilot"):
            gt.reset_pilot()
            return
        self._pilot_reset_pending = True
        if hasattr(self, "hud"):
            self.hud.show_gesture_feedback("◈ PILOT LOCK RESET — LOOK AT CAMERA")

    def _on_escape_pressed(self):
        try:
            from core.kill_switch import get_kill_switch
            ks = get_kill_switch()
            if ks.notify_escape_press():
                self.hud.show_gesture_feedback("■ EXECUTION ABORTED BY PILOT")
                return
        except Exception:
            pass
        if getattr(self, "_gesture_tracker", None):
            self._emergency_stop_gestures()
        if hasattr(self, '_fullscreen_news_modal') and self._fullscreen_news_modal.isVisible():
            self._fullscreen_news_modal.hide_modal()
            return
        if hasattr(self, '_content_panel') and self._content_panel.isVisible():
            self._close_content_panel()
            return
        self._do_interrupt()

    def _open_fullscreen_news(self, card: dict):
        title = card.get("title", "INTELLIGENCE BRIEFING")
        body = card.get("body", "")
        idx = 1
        total = 1
        if hasattr(self, '_news_items') and self._news_items:
            total = len(self._news_items)
            for i, it in enumerate(self._news_items):
                if title.lower() in it.lower() or it.lower() in title.lower():
                    idx = i + 1
                    break
        cw = self.centralWidget()
        self._fullscreen_news_modal.setGeometry(12, 12, cw.width() - 24, cw.height() - 24)
        self._fullscreen_news_modal.show_article(title, body, idx, total)
        self.hud.glance(0.0, -0.6, hold=1.2)

    def _next_fullscreen_news(self):
        if hasattr(self, '_news_items') and len(self._news_items) > 1:
            self._current_news_idx = (self._current_news_idx + 1) % len(self._news_items)
            self._update_news_card()
            item_text = self._news_items[self._current_news_idx]
            lines = [l.strip(" #*-•") for l in item_text.splitlines() if l.strip()]
            t = lines[0] if lines else f"News #{self._current_news_idx+1}"
            self._fullscreen_news_modal.show_article(t, item_text, self._current_news_idx + 1, len(self._news_items))
            _play_bt_transition_sound()

    def _prev_fullscreen_news(self):
        if hasattr(self, '_news_items') and len(self._news_items) > 1:
            self._current_news_idx = (self._current_news_idx - 1) % len(self._news_items)
            self._update_news_card()
            item_text = self._news_items[self._current_news_idx]
            lines = [l.strip(" #*-•") for l in item_text.splitlines() if l.strip()]
            t = lines[0] if lines else f"News #{self._current_news_idx+1}"
            self._fullscreen_news_modal.show_article(t, item_text, self._current_news_idx + 1, len(self._news_items))
            _play_bt_transition_sound()

    def _handle_news_cmd(self, action: str, index: int = 0):
        if action == "close":
            self.close_all_news()
        elif action == "open":
            self.open_news_fullscreen(index)

    def close_all_news(self):
        self.floating_news = [] if hasattr(self, 'floating_news') else []
        self.hud.floating_news = []
        if hasattr(self, '_fullscreen_news_modal'):
            self._fullscreen_news_modal.hide_modal()
        if hasattr(self, '_content_panel'):
            self._content_panel.hide()
        _play_bt_hologram_sound()
        self.hud.show_gesture_feedback("◈ ALL NEWS CLOSED ✕")
        self.hud.update()

    def open_news_fullscreen(self, index: int = 0) -> bool:
        if not hasattr(self, '_news_items') or not self._news_items:
            return False
        idx = max(0, min(len(self._news_items) - 1, index))
        self._current_news_idx = idx
        item_text = self._news_items[idx]
        lines = [l.strip(" #*-•") for l in item_text.splitlines() if l.strip()]
        title = lines[0] if lines else f"News #{idx+1}"
        cw = self.centralWidget()
        self._fullscreen_news_modal.setGeometry(12, 12, cw.width() - 24, cw.height() - 24)
        self._fullscreen_news_modal.show_article(title, item_text, idx + 1, len(self._news_items))
        _play_bt_transition_sound()
        self.hud.show_gesture_feedback(f"◈ FULLSCREEN: {title[:16]} 📂")
        self.hud.glance(0.0, -0.6, hold=1.2)
        return True

    def _close_content_panel(self):
        if hasattr(self, '_content_panel'):
            self._content_panel.hide()
            self.hud.show_gesture_feedback("◈ NEWS CLOSED ✕")

    def _trash_content_panel(self):
        if hasattr(self, '_content_panel'):
            self._content_panel.hide()
        self._news_items = []
        if hasattr(self, '_content_display'):
            self._content_display.clear()
        if hasattr(self, 'hud') and hasattr(self.hud, 'floating_news'):
            self.hud.floating_news.clear()
            self.hud.update()
        _play_bt_hologram_sound()
        self.hud.show_gesture_feedback("◈ INFO DISCARDED 🗑️")


    # ── document review ──────────────────────────────────────────────────────
    # Rendered as rich text into the content panel that already exists, rather
    # than into a panel of its own. A review is read, not clicked, so QTextEdit
    # gives scrolling, selection and copy for nothing, and the HUD gains no
    # widget it has to lay out. Severity decides colour and order here because
    # that is presentation; the plugin supplies no styling and knows no palette,
    # which is also what lets a re-theme repaint a review correctly.

    # Severity is marked by a symbol and a colour, not by a word. The findings
    # themselves are in the user's language, and "[SERIOUS]" sitting inside a
    # Turkish sentence is the kind of seam this project tries not to have —
    # while translating the tag would mean a table per language, which is worse.
    # A shape carries it in every language, and shape plus colour still reads
    # for someone who cannot separate red from amber. What the marks mean
    # arrives the way everything else does: BT says it out loud.
    _REVIEW_MARKS = {"serious": ("RED", "▲"), "caution": ("ACC2", "●"), "note": ("PRI_DIM", "·")}

    @staticmethod
    def _esc(s) -> str:
        return (str(s or "").replace("&", "&amp;").replace("<", "&lt;")
                .replace(">", "&gt;").replace("\n", "<br>"))

    def _show_review(self, title: str, summary: str, findings, unclear):
        """Slot — Qt main thread. Lays a document review into the content panel."""
        e = self._esc
        parts = [f'<div style="color:{C.TEXT}; font-family:Courier New;">']

        if summary:
            parts.append(
                f'<div style="color:{C.WHITE}; border-left:2px solid {C.PRI};'
                f' padding-left:8px; margin-bottom:10px;">{e(summary)}</div>')

        for f in (findings or []):
            key, mark = self._REVIEW_MARKS.get(f.get("severity"), ("PRI_DIM", "·"))
            colour = getattr(C, key)
            parts.append(f'<div style="margin-bottom:11px;">')
            parts.append(
                f'<span style="color:{colour}; font-weight:bold;">{mark}</span> '
                f'<span style="color:{C.WHITE}; font-weight:bold;">'
                f'{e(f.get("heading"))}</span>')
            if f.get("detail"):
                parts.append(f'<div style="margin-left:12px;">{e(f["detail"])}</div>')
            if f.get("quote"):
                # The document's own wording, visually separated from the
                # explanation so the two are never mistaken for each other.
                parts.append(
                    f'<div style="margin-left:12px; color:{C.TEXT_DIM};'
                    f' border-left:1px solid {C.BORDER}; padding-left:7px;">'
                    f'&ldquo;{e(f["quote"])}&rdquo;</div>')
            if f.get("suggestion"):
                parts.append(
                    f'<div style="margin-left:12px; color:{C.PRI};">'
                    f'&rarr; {e(f["suggestion"])}</div>')
            parts.append('</div>')

        if unclear:
            parts.append(
                f'<div style="margin-top:6px; border-top:1px solid {C.BORDER};'
                f' padding-top:7px; color:{C.TEXT_MED};">'
                'The document does not settle:</div>')
            for u in unclear:
                parts.append(
                    f'<div style="margin-left:12px; color:{C.TEXT_MED};">'
                    f'&middot; {e(u)}</div>')
        parts.append('</div>')

        import time as _time
        self.hud.glance(0.0, -0.85, hold=1.3)
        # Left as written, not upper-cased. The other content-panel titles are
        # the app's own English labels, but this one is the document's name in
        # the user's language, and str.upper() applies English casing rules to
        # it: Turkish "Sözleşmesi" comes back "SÖZLEŞMESI", having lost the
        # dotted capital İ. Python has no locale-aware upper to reach for, and
        # imposing one language's rules on all of them is the bug, not the fix.
        self._content_title_lbl.setText((title or "Document")[:48])
        self._content_ts_lbl.setText(_time.strftime("%H:%M:%S"))
        self._content_display.setHtml("".join(parts))
        self._content_display.moveCursor(
            self._content_display.textCursor().MoveOperation.Start)
        first_show = not self._content_panel.isVisible()
        self._content_panel.show()
        if first_show:
            total = self._center_split.height()
            self._center_split.setSizes([max(total - 260, 120), 260, 0])

    # ── quiz panel ───────────────────────────────────────────────────────────
    # An interactive twin of the content panel. The plugin only ever hands over
    # questions; everything about asking, marking and reporting happens here,
    # and the finished result is pushed back into the conversation the same way
    # a dropped file is — as a message BT reads and responds to. That keeps
    # the tool call short (it returns the moment the board is up) and leaves the
    # talking to the assistant, in the user's own language.

    def _quiz_btn(self, text: str, primary: bool = False) -> QPushButton:
        b = QPushButton(text)
        b.setFont(QFont("Courier New", 8))
        b.setCursor(Qt.CursorShape.PointingHandCursor)
        b.setMinimumHeight(24)
        edge = C.BORDER_B if primary else C.BORDER
        col = C.PRI if primary else C.TEXT_MED
        b.setStyleSheet(f"""
            QPushButton {{
                background: {C.PANEL2}; color: {col};
                border: 1px solid {edge}; border-radius: 2px;
                padding: 3px 9px; text-align: left;
            }}
            QPushButton:hover {{ color: {C.WHITE}; border-color: {C.PRI_DIM}; }}
            QPushButton:disabled {{ color: {C.TEXT_DIM}; border-color: {C.BORDER}; }}
        """)
        return b

    def _build_quiz_panel(self) -> QWidget:
        w = QWidget()
        w.setObjectName("QuizPanel")
        w.setStyleSheet(f"""
            QWidget#QuizPanel {{
                background: {C.PANEL};
                border-top: 1px solid {C.BORDER_B};
            }}
        """)
        w.hide()

        lay = QVBoxLayout(w)
        lay.setContentsMargins(12, 7, 12, 8)
        lay.setSpacing(6)

        hdr = QHBoxLayout(); hdr.setSpacing(6)
        dot = QLabel("◈")
        dot.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        dot.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        hdr.addWidget(dot)

        self._quiz_title_lbl = QLabel("QUIZ")
        self._quiz_title_lbl.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        self._quiz_title_lbl.setStyleSheet(
            f"color: {C.PRI}; background: transparent; letter-spacing: 1px;")
        hdr.addWidget(self._quiz_title_lbl)
        hdr.addStretch()

        self._quiz_count_lbl = QLabel("")
        self._quiz_count_lbl.setFont(QFont("Courier New", 7))
        self._quiz_count_lbl.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
        hdr.addWidget(self._quiz_count_lbl)

        quit_btn = QPushButton("DISMISS  ✕")
        quit_btn.setFont(QFont("Courier New", 7))
        quit_btn.setFixedHeight(18)
        quit_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        quit_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {C.TEXT_DIM};
                border: 1px solid {C.BORDER}; border-radius: 2px; padding: 0 5px;
            }}
            QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
        """)
        quit_btn.clicked.connect(self._hide_quiz)
        hdr.addWidget(quit_btn)
        lay.addLayout(hdr)

        rule = QFrame(); rule.setFixedHeight(1)
        rule.setStyleSheet(f"background: {C.BORDER};")
        lay.addWidget(rule)

        self._quiz_q_lbl = QLabel("")
        self._quiz_q_lbl.setWordWrap(True)
        self._quiz_q_lbl.setFont(QFont("Courier New", 9))
        self._quiz_q_lbl.setStyleSheet(f"color: {C.WHITE}; background: transparent;")
        lay.addWidget(self._quiz_q_lbl)

        self._quiz_answers = QWidget()
        self._quiz_answers.setStyleSheet("background: transparent;")
        self._quiz_answers_lay = QVBoxLayout(self._quiz_answers)
        self._quiz_answers_lay.setContentsMargins(0, 2, 0, 0)
        self._quiz_answers_lay.setSpacing(4)
        lay.addWidget(self._quiz_answers)

        self._quiz_note_lbl = QLabel("")
        self._quiz_note_lbl.setWordWrap(True)
        self._quiz_note_lbl.setFont(QFont("Courier New", 8))
        self._quiz_note_lbl.setStyleSheet(f"color: {C.TEXT_MED}; background: transparent;")
        self._quiz_note_lbl.hide()
        lay.addWidget(self._quiz_note_lbl)

        foot = QHBoxLayout()
        foot.addStretch()
        self._quiz_next_btn = self._quiz_btn("NEXT  →", primary=True)
        self._quiz_next_btn.setFixedWidth(110)
        self._quiz_next_btn.clicked.connect(self._quiz_next)
        self._quiz_next_btn.hide()
        foot.addWidget(self._quiz_next_btn)
        lay.addLayout(foot)

        self._quiz = None
        return w

    def _show_quiz(self, topic: str, questions, grader=None):
        """Slot — Qt main thread. Puts a fresh quiz on the board."""
        if not questions:
            return
        self._quiz = {
            "topic": topic or "",
            "questions": list(questions),
            "grader": grader,
            "i": 0,
            "results": [],
            "answered": False,
        }
        self._quiz_title_lbl.setText((topic or "quiz").upper()[:48])
        self.hud.glance(0.0, -0.85, hold=1.3)
        first_show = not self._quiz_panel.isVisible()
        self._quiz_panel.show()
        if first_show:
            total = self._center_split.height()
            self._center_split.setSizes([max(total - 250, 120), 0, 250])
        self._quiz_render()

    def _hide_quiz(self):
        self._quiz = None
        self._quiz_panel.hide()

    def _quiz_clear_answers(self):
        while self._quiz_answers_lay.count():
            item = self._quiz_answers_lay.takeAt(0)
            child = item.widget()
            if child is not None:
                child.setParent(None)
                child.deleteLater()

    def _quiz_render(self):
        q = self._quiz["questions"][self._quiz["i"]]
        n, total = self._quiz["i"] + 1, len(self._quiz["questions"])
        self._quiz_count_lbl.setText(f"{n} / {total}")
        self._quiz_q_lbl.setText(q.get("question", ""))
        self._quiz_note_lbl.hide()
        self._quiz_next_btn.hide()
        self._quiz["answered"] = False
        self._quiz_clear_answers()

        opts = q.get("options") or []
        if opts:
            for text in opts:
                b = self._quiz_btn("   " + text)
                b.clicked.connect(lambda _=False, t=text: self._quiz_submit(t))
                self._quiz_answers_lay.addWidget(b)
        else:
            row = QWidget(); row.setStyleSheet("background: transparent;")
            h = QHBoxLayout(row); h.setContentsMargins(0, 0, 0, 0); h.setSpacing(6)
            field = QLineEdit()
            field.setFont(QFont("Courier New", 9))
            field.setPlaceholderText("your answer")
            field.setStyleSheet(f"""
                QLineEdit {{
                    background: {C.PANEL2}; color: {C.WHITE};
                    border: 1px solid {C.BORDER}; border-radius: 2px; padding: 4px 7px;
                }}
                QLineEdit:focus {{ border-color: {C.PRI_DIM}; }}
            """)
            send = self._quiz_btn("ANSWER", primary=True)
            send.setFixedWidth(90)
            field.returnPressed.connect(lambda: self._quiz_submit(field.text()))
            send.clicked.connect(lambda: self._quiz_submit(field.text()))
            h.addWidget(field, stretch=1)
            h.addWidget(send)
            self._quiz_answers_lay.addWidget(row)
            field.setFocus()

    def _quiz_submit(self, given: str):
        if self._quiz is None or self._quiz["answered"]:
            return
        self._quiz["answered"] = True
        q = self._quiz["questions"][self._quiz["i"]]
        grader = self._quiz.get("grader")
        verdict = None
        if callable(grader):
            try:
                verdict = grader(q, given)
            except Exception:
                verdict = None
        self._quiz["results"].append({
            "question": q.get("question", ""),
            "type": q.get("type", ""),
            "given": str(given or "").strip(),
            "answer": q.get("answer", ""),
            "correct": verdict,
        })

        for i in range(self._quiz_answers_lay.count()):
            wdg = self._quiz_answers_lay.itemAt(i).widget()
            if wdg is not None:
                wdg.setEnabled(False)

        if verdict is True:
            mark, colour = "✓  correct", C.GREEN
        elif verdict is False:
            mark, colour = "✕  " + str(q.get("answer", "")), C.RED
        else:
            # Open answers and near-miss gap-fills are BT's to judge. Saying
            # so is honest; marking it wrong here would be a guess.
            mark, colour = "…  noted — I'll go over this one with you", C.ACC2
        note = q.get("note") or ""
        self._quiz_note_lbl.setText(mark + (("\n" + note) if note else ""))
        self._quiz_note_lbl.setStyleSheet(f"color: {colour}; background: transparent;")
        self._quiz_note_lbl.show()

        last = self._quiz["i"] >= len(self._quiz["questions"]) - 1
        self._quiz_next_btn.setText("FINISH  →" if last else "NEXT  →")
        self._quiz_next_btn.show()
        self._quiz_next_btn.setFocus()

    def _quiz_next(self):
        if self._quiz is None:
            return
        if self._quiz["i"] >= len(self._quiz["questions"]) - 1:
            self._quiz_finish()
        else:
            self._quiz["i"] += 1
            self._quiz_render()

    def _quiz_finish(self):
        if self._quiz is None:
            return
        topic = self._quiz["topic"]
        results = self._quiz["results"]
        right = sum(1 for r in results if r["correct"] is True)
        unsure = sum(1 for r in results if r["correct"] is None)
        total = len(results)
        self._quiz_panel.hide()
        self._quiz = None

        self._log.append_log(f"QUIZ: {topic or 'quiz'} — {right}/{total} correct")

        # Hand it back to BT as a message, not as a tool return: the tool
        # call ended minutes ago. This is the same channel a dropped file uses.
        lines = [f"[QUIZ_DONE] topic={topic or 'general'} | "
                 f"auto-marked {right}/{total} correct"
                 + (f", {unsure} still need your marking" if unsure else "")]
        for i, r in enumerate(results, 1):
            state = ("correct" if r["correct"] is True
                     else "wrong" if r["correct"] is False else "NEEDS MARKING")
            lines.append(
                f"{i}. [{r['type']}] {r['question']} | they answered: "
                f"{r['given'] or '(blank)'} | expected: {r['answer']} | {state}")
        lines.append(
            "Mark every question flagged NEEDS MARKING yourself — accept an answer "
            "that means the same thing. Then tell them how they did in their own "
            "language: the score, what they got wrong and why, in a couple of "
            "sentences. Offer another round only if it fits. "
            "Remember something only if it would still matter next week — that they "
            "are working through a subject, or keep missing the same thing. A score "
            "from one session is not worth a memory, and a memory per quiz would "
            "bury the things that are.")
        msg = "\n".join(lines)
        if self.on_text_command:
            threading.Thread(target=self.on_text_command, args=(msg,), daemon=True).start()

    def _build_footer(self) -> QWidget:
        w = QWidget()
        w.setFixedHeight(30)
        w.setStyleSheet("background: #01070e; border-top: 1px solid #0c2434;")
        lay = QHBoxLayout(w)
        lay.setContentsMargins(12, 0, 12, 0)
        lay.setSpacing(8)

        # [F1] Help   [F11] Toggle Fullscreen
        f1_lbl = QLabel("F1")
        f1_lbl.setFont(QFont("Segoe UI", 6, QFont.Weight.Bold))
        f1_lbl.setStyleSheet("background: #031422; color: #00e5ff; border: 1px solid #144460; border-radius: 2px; padding: 1px 3px;")
        lay.addWidget(f1_lbl)

        h_lbl = QLabel("Help")
        h_lbl.setFont(QFont("Segoe UI", 7))
        h_lbl.setStyleSheet("color: #4a788c; background: transparent;")
        lay.addWidget(h_lbl)

        lay.addSpacing(6)

        f11_lbl = QLabel("F11")
        f11_lbl.setFont(QFont("Segoe UI", 6, QFont.Weight.Bold))
        f11_lbl.setStyleSheet("background: #031422; color: #00e5ff; border: 1px solid #144460; border-radius: 2px; padding: 1px 3px;")
        lay.addWidget(f11_lbl)

        fs_lbl = QLabel("Toggle Fullscreen")
        fs_lbl.setFont(QFont("Segoe UI", 7))
        fs_lbl.setStyleSheet("color: #4a788c; background: transparent;")
        lay.addWidget(fs_lbl)

        lay.addStretch()

        # Center beveled bracket
        self._footer_bracket = FooterBracket()
        lay.addWidget(self._footer_bracket)

        lay.addStretch()

        # Volume / Speaker
        vol_btn = QPushButton("🔊")
        vol_btn.setFixedSize(24, 24)
        vol_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        vol_btn.setStyleSheet("QPushButton { background: transparent; color: #6ba3b8; border: none; font-size: 12px; } QPushButton:hover { color: #00e5ff; }")
        vol_btn.clicked.connect(self._toggle_mute)
        lay.addWidget(vol_btn)

        # Settings
        self._drawer_btn = QPushButton("⚙")
        self._drawer_btn.setFixedSize(24, 24)
        self._drawer_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._drawer_btn.setToolTip("Settings & Configuration")
        self._drawer_btn.setStyleSheet("QPushButton { background: transparent; color: #6ba3b8; border: none; font-size: 13px; } QPushButton:hover { color: #00e5ff; }")
        self._drawer_btn.clicked.connect(self._open_customize)
        lay.addWidget(self._drawer_btn)

        return w

    def _on_file_selected(self, path: str):
        self._current_file = path
        p    = Path(path)
        cat  = _file_category(p)
        icon, _ = _FILE_ICONS.get(cat, _FILE_ICONS["unknown"])
        size = _fmt_size(p.stat().st_size)
        self._file_hint.setText(f"- {icon} {p.name} ({size})")
        self._log.append_log(f"FILE: {p.name} ({size}) loaded")
        if self.on_text_command:
            msg = (
                f"[FILE_UPLOADED] path={path} | name={p.name} | "
                f"type={p.suffix.lstrip('.')} | size={size} | "
                f"Briefly tell the user you can see the file '{p.name}' "
                f"({size}) has been uploaded and ask what they'd like to do with it."
            )
            threading.Thread(target=self.on_text_command, args=(msg,), daemon=True).start()

    # ── Auto-start ──────────────────────────────────────────────────────────────

    def _check_autostart(self) -> bool:
        """Returns True if auto-start is currently registered on this OS."""
        try:
            from core.platform import get_platform_adapter
            return get_platform_adapter().is_autostart_enabled()
        except Exception:
            return False

    def _toggle_autostart(self):
        currently_on = self._check_autostart()
        try:
            from core.platform import get_platform_adapter
            script = resource_path("main.py")
            res = get_platform_adapter().set_autostart(
                not currently_on, script, assistant_name=self._assistant_name
            )
            enabled = not currently_on if res.ok else currently_on
            self._update_autostart_btn(enabled)
            self._log.append_log(("SYS: " if res.ok else "ERR: ") + res.message)
        except Exception as e:
            self._log.append_log(f"ERR: Auto-start failed — {e}")

    def _update_autostart_btn(self, enabled: bool):
        if not hasattr(self, '_autostart_btn'):
            return
        if enabled:
            self._autostart_btn.setText("◉  AUTO-START: ON")
            self._autostart_btn.setStyleSheet(f"""
                QPushButton {{
                    background: #001a08; color: {C.GREEN};
                    border: 1px solid {C.GREEN_D}; border-radius: 3px;
                }}
                QPushButton:hover {{ background: #002010; }}
            """)
        else:
            self._autostart_btn.setText("◉  AUTO-START: OFF")
            self._autostart_btn.setStyleSheet(f"""
                QPushButton {{
                    background: transparent; color: {C.TEXT_DIM};
                    border: 1px solid {C.BORDER}; border-radius: 3px;
                }}
                QPushButton:hover {{ color: {C.TEXT}; border: 1px solid {C.BORDER_B}; }}
            """)

    def _toggle_brief(self):
        from memory.config_manager import get_brief_enabled, save_brief_enabled
        new_val = not get_brief_enabled()
        save_brief_enabled(new_val)
        self._update_brief_btn(new_val)

    # ── Wake word settings ───────────────────────────────────────────────────

    def _wake_state(self) -> dict:
        """Combined state for the two wake-word buttons. Readiness is a cheap,
        deterministic on-disk check now (see core.wake_word.is_ready), so there
        is nothing to cache — the button never flickers to a stale value."""
        if self.wake_get_state:
            try:
                s = self.wake_get_state()
                return {"ready": bool(s.get("ready")),
                        "enabled": bool(s.get("enabled")),
                        "awake": bool(s.get("awake"))}
            except Exception:
                pass
        # Before BTLive has wired its callback (drawer built at startup).
        ready, enabled = False, False
        try:
            from core.wake_word import is_ready
            from memory.config_manager import get_wake_word_enabled
            ready, enabled = is_ready(), get_wake_word_enabled()
        except Exception:
            pass
        return {"ready": ready, "enabled": enabled, "awake": True}

    def _refresh_wake_btns(self):
        if not hasattr(self, '_wake_btn'):
            return
        st = self._wake_state()
        _on = f"""
            QPushButton {{ background: #001a08; color: {C.GREEN};
                border: 1px solid {C.GREEN_D}; border-radius: 3px;
                text-align: left; padding: 0 8px; }}
            QPushButton:hover {{ background: #002010; }}"""
        _off = f"""
            QPushButton {{ background: transparent; color: {C.TEXT_DIM};
                border: 1px solid {C.BORDER}; border-radius: 3px;
                text-align: left; padding: 0 8px; }}
            QPushButton:hover {{ color: {C.TEXT}; border: 1px solid {C.BORDER_B}; }}"""
        self._wake_btn.setEnabled(True)
        if not st["ready"]:
            self._wake_btn.setText("⬇  WAKE WORD: DOWNLOAD")
            self._wake_btn.setStyleSheet(_off)
            self._wake_sleep_btn.hide()
        elif st["enabled"]:
            self._wake_btn.setText("🎙  WAKE WORD: ON")
            self._wake_btn.setStyleSheet(_on)
            self._wake_sleep_btn.show()
            self._wake_sleep_btn.setText("😴  SLEEP NOW" if st["awake"] else "👂  WAKE NOW")
            self._wake_sleep_btn.setStyleSheet(_off)
        else:
            self._wake_btn.setText("🎙  WAKE WORD: OFF")
            self._wake_btn.setStyleSheet(_off)
            self._wake_sleep_btn.hide()

    def _refresh_talk_btns(self):
        """Repaint the push-to-talk row from the saved setting."""
        if not hasattr(self, "_ptt_btn"):
            return
        from core.hotkey import chord_label
        from memory.config_manager import get_push_to_talk_enabled
        _on = f"""
            QPushButton {{ background: #001a08; color: {C.GREEN};
                border: 1px solid {C.GREEN_D}; border-radius: 3px;
                text-align: left; padding: 0 8px; }}
            QPushButton:hover {{ background: #002010; }}"""
        _off = f"""
            QPushButton {{ background: transparent; color: {C.TEXT_DIM};
                border: 1px solid {C.BORDER}; border-radius: 3px;
                text-align: left; padding: 0 8px; }}
            QPushButton:hover {{ color: {C.TEXT}; border: 1px solid {C.BORDER_B}; }}"""

        ptt = get_push_to_talk_enabled()
        self._ptt_btn.setText(f"🎚  PUSH-TO-TALK: {chord_label()}" if ptt
                              else "🎚  PUSH-TO-TALK: OFF")
        self._ptt_btn.setStyleSheet(_on if ptt else _off)
        self._ptt_btn.setToolTip(
            "Microphone stays closed until you hold the key — nothing is sent "
            "while you are not holding it." if ptt
            else "Hold a key to talk instead of streaming the mic continuously.")


    def _refresh_hud_btn(self):
        pass

    def _toggle_hud_style(self):
        pass

    def _toggle_ptt(self):
        from memory.config_manager import (get_push_to_talk_enabled,
                                           save_push_to_talk_enabled)
        want = not get_push_to_talk_enabled()
        save_push_to_talk_enabled(want)
        scope = None
        if self.on_push_to_talk:
            try:
                scope = self.on_push_to_talk(want)
            except Exception as e:
                self._log.append_log(f"ERR: Push-to-talk failed — {e}")
                save_push_to_talk_enabled(False)
                want = False
        self._apply_ptt_shortcut(want and scope != "global")
        self._refresh_talk_btns()

    def _apply_ptt_shortcut(self, needed: bool):
        """Bind the chord inside the window when no global hook is available.

        On macOS and Linux there is no dependency-free way to read global key
        state, so the chord is at least live whenever this window has focus.
        Qt gives no key-release for a QShortcut, so a press latches the mic open
        and a short timer closes it; held down, auto-repeat keeps pushing that
        timer out, which behaves like holding a key.
        """
        from PyQt6.QtGui import QKeySequence, QShortcut
        from core.hotkey import qt_sequence

        if not needed:
            sc = getattr(self, "_ptt_sc", None)
            if sc is not None:
                sc.setEnabled(False)
                self._ptt_sc = None
            self._ptt_hold(False)
            return
        if getattr(self, "_ptt_sc", None) is not None:
            return

        self._ptt_release = QTimer(self)
        self._ptt_release.setSingleShot(True)
        self._ptt_release.setInterval(420)
        self._ptt_release.timeout.connect(lambda: self._ptt_hold(False))

        def _press():
            self._ptt_hold(True)
            self._ptt_release.start()

        self._ptt_sc = QShortcut(QKeySequence(qt_sequence()), self)
        self._ptt_sc.setAutoRepeat(True)
        self._ptt_sc.activated.connect(_press)

    def _ptt_hold(self, held: bool):
        """Report a windowed press/release to whoever owns the microphone."""
        cb = getattr(self, "ptt_hold", None)
        if cb:
            try:
                cb(bool(held))
            except Exception:
                pass

    def _toggle_wake_word(self):
        st = self._wake_state()
        if not st["ready"]:
            # First time: download openwakeword + model in a worker thread.
            self._wake_btn.setText("⬇  DOWNLOADING… (one-time)")
            self._wake_btn.setEnabled(False)
            def _work():
                try:
                    from core.wake_word import install_and_download
                    ok, msg = install_and_download(
                        logger=lambda m: self._log_sig.emit(f"SYS: {m}"))
                except Exception as e:
                    ok, msg = False, str(e)
                if ok and self.on_wake_toggle:
                    try:
                        self.on_wake_toggle(True)   # auto-enable after a successful download
                    except Exception:
                        pass
                self._wake_dl_sig.emit(ok, msg)
            threading.Thread(target=_work, daemon=True).start()
            return
        # Already downloaded → just flip enabled/disabled through BTLive.
        if self.on_wake_toggle:
            try:
                self.on_wake_toggle(not st["enabled"])
            except Exception:
                pass
        self._refresh_wake_btns()

    def _on_wake_install_done(self, ok: bool, msg: str):
        self._log_sig.emit(f"SYS: {'Wake word ready.' if ok else 'Wake word setup failed: ' + msg}")
        self._refresh_wake_btns()

    def _tap_wake_manual(self):
        if self.on_wake_manual:
            try:
                self.on_wake_manual()
            except Exception:
                pass
        self._refresh_wake_btns()

    def _update_brief_btn(self, enabled: bool):
        if not hasattr(self, '_brief_btn'):
            return
        if enabled:
            self._brief_btn.setText("☀  MORNING BRIEF: ON")
            self._brief_btn.setStyleSheet(f"""
                QPushButton {{
                    background: #001a08; color: {C.GREEN};
                    border: 1px solid {C.GREEN_D}; border-radius: 3px;
                    text-align: left; padding: 0 8px;
                }}
                QPushButton:hover {{ background: #002010; }}
            """)
        else:
            self._brief_btn.setText("☀  MORNING BRIEF: OFF")
            self._brief_btn.setStyleSheet(f"""
                QPushButton {{
                    background: transparent; color: {C.TEXT_DIM};
                    border: 1px solid {C.BORDER}; border-radius: 3px;
                    text-align: left; padding: 0 8px;
                }}
                QPushButton:hover {{ color: {C.TEXT}; border: 1px solid {C.BORDER_B}; }}
            """)

    # ── Customization ────────────────────────────────────────────────────────────

    def _get_active_camera_indices(self) -> set[int]:
        try:
            from core.camera_manager import get_camera_manager
            return get_camera_manager().get_active_indices()
        except Exception:
            return set()

    def _on_settings_visibility_changed(self, visible: bool):
        """Throttle continuous 60fps HUD animation while Settings modal is open."""
        hud_tmr = getattr(getattr(self, "hud", None), "_tmr", None)
        if hud_tmr is None:
            return
        try:
            if visible:
                hud_tmr.setInterval(120)
            else:
                hud_tmr.setInterval(16)
        except Exception:
            pass

    def _open_customize(self):
        cfg = _read_full_config()
        cw = self.centralWidget()
        is_gestures = bool(getattr(self, '_gesture_tracker', None) and self._gesture_tracker.is_running)
        wake_on = self._wake_state().get("enabled", False)
        from memory.config_manager import get_push_to_talk_enabled
        ptt_on = get_push_to_talk_enabled()
        auto_on = self._check_autostart()
        brief_on = bool(cfg.get("morning_brief_enabled", False))
        pip_on = bool(getattr(self, '_pip_overlay', None) and self._pip_overlay.isVisible())

        # Reuse existing Settings window instead of tearing down and rebuilding 7 tabs.
        existing = self._customize_overlay
        if existing is not None:
            ow = min(CustomizeOverlay._OW, cw.width() - 16)
            oh = min(CustomizeOverlay._OH, cw.height() - 16)
            existing.setFixedSize(ow, oh)
            existing.setGeometry(
                (cw.width() - ow) // 2,
                (cw.height() - oh) // 2,
                ow, oh,
            )
            existing.refresh_quick_state(
                pip_enabled=pip_on,
                gestures_enabled=is_gestures,
                wake_enabled=wake_on,
                ptt_enabled=ptt_on,
                autostart_enabled=auto_on,
                brief_enabled=brief_on,
            )
            if not existing.isVisible():
                existing.show()
            existing.raise_()
            existing.activateWindow()
            return

        ov = CustomizeOverlay(
            assistant_name=cfg.get("assistant_name", "BT-7274") or "BT-7274",
            user_name=cfg.get("user_name", ""),
            ui_color=cfg.get("ui_color", "") or DEFAULT_UI_COLOR,
            voice=cfg.get("voice_name", ""),
            pip_enabled=pip_on,
            gestures_enabled=is_gestures,
            wake_enabled=wake_on,
            ptt_enabled=ptt_on,
            autostart_enabled=auto_on,
            brief_enabled=brief_on,
            parent=cw,
        )
        ow = min(CustomizeOverlay._OW, cw.width() - 16)
        oh = min(CustomizeOverlay._OH, cw.height() - 16)
        ov.setFixedSize(ow, oh)
        ov.setGeometry(
            (cw.width()  - ow) // 2,
            (cw.height() - oh) // 2,
            ow, oh,
        )
        ov.on_visibility_changed = self._on_settings_visibility_changed
        ov.on_preview = self._preview_ui_color
        ov.on_pip_toggled = self._toggle_webcam_pip
        ov.on_gesture_toggled = lambda en: self._toggle_gestures(en)
        ov.on_camera_changed = self._on_camera_device_applied
        ov.on_audio_devices = self._open_audio_devices
        ov.on_memory = self._open_memory_panel
        ov.on_plugins = self._open_plugin_manager
        ov.on_plugin_settings = self._open_plugin_settings
        ov.on_fullscreen = self._toggle_fullscreen
        ov.on_shortcut = self._create_desktop_shortcut
        ov.on_autostart = self._toggle_autostart
        ov.on_wake_toggle = self._toggle_wake_word
        ov.on_ptt_toggle = self._toggle_ptt
        ov.on_brief_toggle = self._toggle_brief
        ov.on_backend_changed = lambda: self.on_backend_changed() if callable(self.on_backend_changed) else None
        ov.on_voice_output_toggled = self._sync_voice_output_state
        ov.on_sound_cues_toggled = self._sync_cues_state
        ov.on_hotkey_changed = self._update_global_hotkey
        ov.on_protocol_selected = self._set_protocol_mode
        ov.on_terminal_config_changed = self._update_terminal_settings
        ov.saved.connect(self._apply_name_update)
        ov.show()
        ov.raise_()
        self._customize_overlay = ov

    def _preview_ui_color(self, hex_color: str):
        """Live preview — paints the whole interface the new colour (does NOT write to config)."""
        old = current_palette()
        if apply_ui_accent(hex_color):
            retheme_all_widgets(old, current_palette())

    def _apply_name_update(self, name: str, user_name: str, ui_color: str = "",
                           voice: str = ""):
        """Update all name/theme-dependent UI elements and persist to config."""
        self._assistant_name = name.strip() or "BT-7274"
        display = self._assistant_name.upper()
        self.setWindowTitle(f"SRS // {display} — {APP_PROTOCOL}")
        self._title_lbl.setText(display)
        if "BT" in display or "7274" in display:
            self._sub_lbl.setText("VANGUARD-CLASS TITAN // NEURAL LINK")
        elif display in ("BT", "BT-7274"):
            self._sub_lbl.setText("Just A Rather Very Intelligent System")
        else:
            self._sub_lbl.setText("VANGUARD-CLASS TITAN // NEURAL LINK")
        self._log._ai_name_lc = self._assistant_name.lower()
        self.hud._assistant_name = display

        color_changed = False
        if ui_color:
            old = current_palette()
            if apply_ui_accent(ui_color):
                # Live-paint the whole interface (panels, buttons, borders, HUD)
                retheme_all_widgets(old, current_palette())
                color_changed = old["PRI"] != C.PRI

        # Voice change → persist and, if it actually changed, rebuild the Live
        # session so the new voice takes effect (it's fixed at connect time).
        voice_changed = False
        if voice:
            from memory.config_manager import get_voice, save_voice
            if voice != get_voice():
                save_voice(voice)
                voice_changed = True

        try:
            from memory.config_manager import _patch_config
            patch = {
                "assistant_name": self._assistant_name,
                "user_name": user_name.strip(),
            }
            if ui_color:
                patch["ui_color"] = ui_color.strip().lower()
            _patch_config(**patch)
            self._log.append_log(f"SYS: Identity updated — {display}")
            if color_changed:
                self._log.append_log(f"SYS: UI colour applied — {ui_color}")
            if voice_changed:
                self._log.append_log(f"SYS: Voice set — {voice}")
        except Exception as e:
            self._log.append_log(f"ERR: Config save failed — {e}")

        if voice_changed and self.on_voice_change:
            self.on_voice_change()

    def _centre_overlay(self, ov) -> None:
        """Place a floating overlay in the middle of the HUD and show it."""
        cw = self.centralWidget()
        ov.adjustSize()
        ov.setGeometry(
            max(0, (cw.width()  - ov.width())  // 2),
            max(0, (cw.height() - ov.height()) // 2),
            ov.width(), ov.height(),
        )
        ov.show()
        ov.raise_()

    # ── Audio devices ────────────────────────────────────────────────────────

    def _open_audio_devices(self):
        ov = AudioDeviceOverlay(parent=self.centralWidget())
        ov.picked.connect(self._on_audio_devices_applied)
        self._centre_overlay(ov)
        self._audio_overlay = ov            # keep a reference so it isn't GC'd

    def _on_audio_devices_applied(self):
        self._log.append_log("SYS: Audio devices updated.")
        if self.on_audio_device_change:
            self.on_audio_device_change()

    # ── Camera device ────────────────────────────────────────────────────────

    def _open_camera_devices(self):
        ov = CameraDeviceOverlay(parent=self.centralWidget())
        ov.picked.connect(self._on_camera_device_applied)
        self._centre_overlay(ov)
        self._camera_overlay = ov

    def _on_camera_device_applied(self, new_idx: int):
        from core.camera_devices import get_camera_name
        from memory.config_manager import save_camera_index
        save_camera_index(int(new_idx))
        name = get_camera_name(new_idx)
        self._log.append_log(f"SYS: Camera device selected for this session: index {new_idx} ({name}).")
        self.hud.show_gesture_feedback(f"◈ CAM: {new_idx}")

        if getattr(self, "_pending_start_gestures", False):
            self._pending_start_gestures = False
            self._toggle_gestures(True)
            return

        # Live-switch the shared camera stream without restarting consumers
        try:
            from core.camera_manager import get_camera_manager
            get_camera_manager().set_camera_index(new_idx)
        except Exception as exc:
            self._log.append_log(f"ERR: Camera live-switch failed ({exc}).")

    # ── Memory panel ─────────────────────────────────────────────────────────

    def _open_memory_panel(self):
        ov = MemoryOverlay(parent=self.centralWidget())
        self._centre_overlay(ov)
        self._memory_overlay = ov

    # ── Irreversible-action confirmation ─────────────────────────────────────

    def _show_confirm_banner(self, title: str, detail: str):
        self._hide_confirm_banner()
        ov = ConfirmBanner(title, detail, parent=self.centralWidget())
        ov.answered.connect(self._on_confirm_answered)
        self._centre_overlay(ov)
        self._confirm_overlay = ov

    def _hide_confirm_banner(self):
        ov = getattr(self, "_confirm_overlay", None)
        if ov is not None:
            ov.hide()
            ov.deleteLater()
            self._confirm_overlay = None

    def _on_confirm_answered(self, accepted: bool):
        # Tear the banner down first: core.confirm.resolve() may be about to
        # shut the machine down, and a live widget mid-callback is not where you
        # want to be when that happens.
        self._hide_confirm_banner()
        try:
            from core.confirm import resolve
            resolve(bool(accepted))
        except Exception as e:
            self._log.append_log(f"ERR: Confirmation failed — {e}")

    def _open_plugin_manager(self):
        plugins = self.get_plugins() if self.get_plugins else []
        cw = self.centralWidget()
        ov = PluginManagerOverlay(plugins, parent=cw)
        ov.adjustSize()
        ov.setGeometry(
            (cw.width()  - ov.width())  // 2,
            (cw.height() - ov.height()) // 2,
            ov.width(), ov.height(),
        )
        ov.show()
        ov.raise_()
        self._plugin_manager_overlay = ov   # keep a reference so it isn't GC'd

    def _open_plugin_settings(self):
        sections = self.get_plugin_settings() if self.get_plugin_settings else []
        cw = self.centralWidget()
        ov = PluginSettingsOverlay(sections, parent=cw)
        ow = PluginSettingsOverlay._OW
        oh = min(560, cw.height() - 16)
        ov.setGeometry(
            (cw.width()  - ow) // 2,
            (cw.height() - oh) // 2,
            ow, oh,
        )
        ov.show()
        ov.raise_()
        self._plugin_settings_overlay = ov   # keep a reference so it isn't GC'd

    # ── Clipboard intelligence (Disabled — keeps PROTOCOL 3 clean) ─────────────────

    def _on_clipboard_changed(self):
        pass

    def _show_clipboard_panel(self, text: str):
        pass

    def _position_clipboard_panel(self):
        pass

    def _on_clipboard_action(self, cmd: str):
        pass

    # ────────────────────────────────────────────────────────────────────────────

    def _do_interrupt(self):
        if getattr(self, "_gesture_tracker", None):
            try:
                self._gesture_tracker.emergency_release()
            except Exception:
                pass
        if self.on_interrupt:
            self.on_interrupt()

    def _on_mute_hotkey_triggered(self):
        # Debounce so a simultaneous global hook + in-app QShortcut never double-toggles
        now = time.monotonic()
        if now - getattr(self, "_last_mute_hk", 0.0) < 0.30:
            return
        self._last_mute_hk = now
        self._toggle_mute()

    def _toggle_mute(self):
        self._muted = not self._muted
        self.hud.muted = self._muted
        self._style_mute_btn()
        if self._muted:
            self._apply_state("MUTED")
            self._log.append_log("SYS: Microphone muted.")
        else:
            self._apply_state("LISTENING")
            self._log.append_log("SYS: Microphone active.")

    def _style_mute_btn(self):
        if self._muted:
            self._mute_btn.setText("🔇  MICROPHONE MUTED")
            self._mute_btn.setStyleSheet(f"""
                QPushButton {{
                    background: #140800; color: {C.MUTED_C};
                    border: 1px solid {C.MUTED_C}; border-radius: 3px;
                }}
            """)
        else:
            self._mute_btn.setText("🎙  MICROPHONE ACTIVE")
            self._mute_btn.setStyleSheet(f"""
                QPushButton {{
                    background: #00140a; color: {C.GREEN};
                    border: 1px solid {C.GREEN}; border-radius: 3px;
                }}
                QPushButton:hover {{ background: #001f10; }}
            """)

    # ── Tray, Global Hotkey, Quick Capture, Protocols & System Guard ──────────

    def _init_tray_icon(self):
        try:
            if not QSystemTrayIcon.isSystemTrayAvailable():
                return
            icon_p = resource_path("config/bt-7274.ico")
            if not icon_p.exists():
                icon_p = resource_path("face.png")
            qicon = QIcon(str(icon_p)) if icon_p.exists() else self.windowIcon()
            tray = QSystemTrayIcon(qicon, self)
            tray.setToolTip("BT-7274 // Desktop Assistant")

            menu = QMenu(self)
            self._tray_menu = menu
            menu.setStyleSheet("QMenu { background: #020d18; color: #e0f7fc; border: 1px solid #144460; } QMenu::item:selected { background: #06304c; color: #00e5ff; }")

            act_show = QAction("Show / Hide HUD", self)
            act_show.triggered.connect(self._toggle_visibility_from_tray)
            menu.addAction(act_show)
            menu.addSeparator()

            act_scr = QAction("Quick Capture: Full Screen", self)
            act_scr.triggered.connect(lambda: (self._summon_hud(), self._capture_screen_context()))
            menu.addAction(act_scr)
            menu.addSeparator()

            for m, lbl_txt in [
                (1, "Normal Mode (Default)"),
                (2, "Focus Mode (DND + Pomodoro)"),
            ]:
                pa = QAction(lbl_txt, self)
                pa.triggered.connect(lambda _=False, mode=m: self._set_protocol_mode(mode))
                menu.addAction(pa)
            menu.addSeparator()

            act_mute = QAction("Mute / Unmute Mic (Alt+Shift+M)", self)
            act_mute.triggered.connect(self._toggle_mute)
            menu.addAction(act_mute)

            act_tts = QAction("Toggle Voice Output (TTS)", self)
            act_tts.triggered.connect(self._toggle_voice_output_quick)
            menu.addAction(act_tts)

            act_cue = QAction("Toggle UI Sound Cues", self)
            act_cue.triggered.connect(self._toggle_cues_quick)
            menu.addAction(act_cue)

            act_set = QAction("Settings", self)
            act_set.triggered.connect(lambda: (self._summon_hud(), self._open_customize()))
            menu.addAction(act_set)
            menu.addSeparator()

            act_quit = QAction("Quit BT-7274", self)
            act_quit.triggered.connect(self._quit_from_tray)
            menu.addAction(act_quit)

            tray.setContextMenu(menu)
            tray.activated.connect(self._on_tray_activated)
            tray.show()
            self._tray_icon = tray
        except Exception as exc:
            print(f"[Tray] Unavailable: {exc}")

    def _on_tray_activated(self, reason):
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            self._toggle_visibility_from_tray()

    def _toggle_visibility_from_tray(self):
        if self.isVisible() and not self.isMinimized() and self.isActiveWindow():
            self.hide()
            try:
                from core.sound_cues import play_cue
                play_cue("hud_close")
            except Exception:
                pass
        else:
            self._summon_hud()

    def _quit_from_tray(self):
        self._force_quit = True
        self.close()

    def _init_hotkey_manager(self):
        from memory.config_manager import get_global_hotkey
        chord = get_global_hotkey()
        self._register_qt_hotkey_fallback(chord)
        try:
            from core.hotkey import GlobalHotkeyManager
            mgr = GlobalHotkeyManager(
                on_trigger=lambda: self._hotkey_sig.emit(),
                chord=chord,
            )
            scope, detail = mgr.start()
            self._hotkey_mgr = mgr
            try:
                from core.subsystem_health import get_health_tracker
                st = "online" if scope == "global" else "degraded"
                get_health_tracker().set_status("hotkey", st, detail)
            except Exception:
                pass
        except Exception as exc:
            print(f"[Hotkey] Init note: {exc}")

        try:
            from core.hotkey import DEFAULT_MUTE_HOTKEY, GlobalHotkeyManager
            mute_mgr = GlobalHotkeyManager(
                on_trigger=lambda: self._mute_hotkey_sig.emit(),
                chord=DEFAULT_MUTE_HOTKEY,
                hotkey_id=0xB775,
            )
            mute_mgr.start()
            self._mute_hotkey_mgr = mute_mgr
        except Exception as exc:
            print(f"[MuteHotkey] Init note: {exc}")

        try:
            from core.hotkey import GlobalHotkeyManager
            sbt_mgr = GlobalHotkeyManager(
                on_trigger=lambda: self._show_bt_hk_sig.emit(),
                chord=_SHOW_BT_HOTKEY,
                hotkey_id=0xB776,
            )
            sbt_mgr.start()
            self._show_bt_hk_mgr = sbt_mgr
        except Exception:
            pass

    def _on_show_bt_hotkey(self) -> None:
        now = time.monotonic()
        if now - getattr(self, "_last_show_bt_hk", 0.0) < 0.4:
            return
        self._last_show_bt_hk = now
        self._trigger_show_bt()

    def _trigger_show_bt(self) -> None:
        """Instant screen capture & Gemini 3 Flash Vision dispatch (self-excluded, zero stale cache)."""
        if getattr(self, "_show_bt_inflight", False):
            return
        self._show_bt_inflight = True
        if hasattr(self, "vision_card"):
            self.vision_card.set_busy(True, "CAPTURING...")

        def _hide_self() -> None:
            try:
                self._external_hide_sig.emit()
            except Exception:
                pass

        def _restore_self() -> None:
            try:
                self._external_restore_sig.emit()
            except Exception:
                pass

        def _snap_and_analyze() -> None:
            import base64 as _b64
            jpg_bytes = None
            err = ""
            try:
                from core.vision.screen_capture import capture_active_screen
                hwnd = int(self.winId()) if sys.platform == "win32" else None
                ctx = capture_active_screen(
                    include_clipboard=True,
                    self_hwnd=hwnd,
                    hide_fn=_hide_self if sys.platform != "win32" else None,
                    restore_fn=_restore_self if sys.platform != "win32" else None,
                )
                if ctx.image_b64:
                    jpg_bytes = _b64.b64decode(ctx.image_b64)
                    if hasattr(self, "vision_card"):
                        QTimer.singleShot(0, self, lambda: self.vision_card.set_show_bt_status("ANALYZING..."))
                    self._show_bt_sig.emit(jpg_bytes, "")
                else:
                    err = "; ".join(ctx.warnings) or "No visual frame captured."
                    self._show_bt_sig.emit(None, err)
            except Exception as exc:
                self._show_bt_sig.emit(None, f"Screen capture failed: {exc}")

        threading.Thread(target=_snap_and_analyze, name="bt-show-bt-instant", daemon=True).start()

    def _on_show_bt_captured(self, jpg_bytes, err: str) -> None:
        if not jpg_bytes:
            self._show_bt_inflight = False
            if hasattr(self, "vision_card"):
                self.vision_card.set_busy(False, "SHOW BT")
            self._log.append_log(f"WRN: SHOW BT capture unavailable ({err or 'no frame'}).")
            return
        if not self.isVisible():
            self._summon_hud()
        prompt = "Analyze what is currently visible on my screen concisely and highlight any errors or key items."
        self._send_screen_crop_image(bytes(jpg_bytes), "image/jpeg", prompt, label="SHOW BT")
        self._show_bt_inflight = False
        if hasattr(self, "vision_card"):
            self.vision_card.set_busy(False, "SHOW BT")

    def _send_screen_crop_image(self, jpg_bytes: bytes, mime: str, prompt: str, *, label: str = "POINT-TO-ASK") -> None:
        """Strictly dispatch desktop SCREEN CAPTURE bytes (never tagged as webcam)."""
        if not jpg_bytes:
            self._log.append_log(f"WRN: {label} aborted — no desktop screen crop captured.")
            return
        self._log.append_log(f"YOU [{label}]: {prompt}")
        if self.on_rich_command:
            payload = {
                "text": prompt,
                "image_bytes": jpg_bytes,
                "image_mime": mime or "image/jpeg",
                "source": "screen",
            }
            threading.Thread(target=self.on_rich_command, args=(payload,), daemon=True).start()
            return
        def _fallback():
            try:
                from core.ai_router import AIRouter
                from memory.config_manager import DEFAULT_GEMINI_MODEL, get_gemini_key
                g_key = get_gemini_key()
                if not g_key:
                    self._log_sig.emit(f"WRN: Configure a Gemini API key to analyze {label} images.")
                    return
                r = AIRouter(config_override={"provider": "gemini", "model": DEFAULT_GEMINI_MODEL, "api_key": g_key})
                reply = r.generate_text(f"[IMAGE SOURCE: SCREEN CAPTURE]\n\n{prompt}", images=[(jpg_bytes, mime or "image/jpeg")])
                if reply:
                    self._log_sig.emit(f"{self._assistant_name}: {reply}")
            except Exception as exc:
                self._log_sig.emit(f"ERR: {label} failed — {exc}")

        threading.Thread(target=_fallback, name="bt-p2a-screen-send", daemon=True).start()

    def _send_show_bt_image(self, jpg_bytes: bytes, mime: str, prompt: str) -> None:
        self._show_bt_overlay = None
        self._log.append_log(f"YOU [SHOW BT]: {prompt}")
        if self.on_rich_command:
            payload = {
                "text": prompt,
                "image_bytes": jpg_bytes,
                "image_mime": mime or "image/jpeg",
                "source": "webcam",
            }
            threading.Thread(target=self.on_rich_command, args=(payload,), daemon=True).start()
            return
        # Direct one-off Gemini 3 Flash fallback if UI rich-command hook isn't attached
        def _fallback():
            try:
                from core.ai_router import AIRouter
                from memory.config_manager import DEFAULT_GEMINI_MODEL, get_gemini_key
                g_key = get_gemini_key()
                if not g_key:
                    self._log_sig.emit("WRN: Configure a Gemini API key to analyze Show BT images.")
                    return
                r = AIRouter(config_override={"provider": "gemini", "model": DEFAULT_GEMINI_MODEL, "api_key": g_key})
                reply = r.generate_text(prompt, images=[(jpg_bytes, mime or "image/jpeg")])
                if reply:
                    self._log_sig.emit(f"{self._assistant_name}: {reply}")
            except Exception as exc:
                self._log_sig.emit(f"ERR: Show BT failed — {exc}")

        threading.Thread(target=_fallback, name="bt-show-bt-send", daemon=True).start()

    def _on_auto_pause_toggled(self, enabled: bool) -> None:
        try:
            from core.presence_monitor import get_presence_monitor
            mon = get_presence_monitor()
            if hasattr(self, "vision_card"):
                mon.set_status_callback(self.vision_card.set_status)
            if enabled:
                def _start():
                    ok = mon.start()
                    if not ok and hasattr(self, "vision_card"):
                        self.vision_card.set_status("NO CAMERA")
                threading.Thread(target=_start, name="bt-auto-pause-start", daemon=True).start()
            else:
                threading.Thread(target=mon.stop, name="bt-auto-pause-stop", daemon=True).start()
        except Exception:
            if hasattr(self, "vision_card"):
                self.vision_card.set_status("NO CAMERA")

    def _register_qt_hotkey_fallback(self, chord: str):
        try:
            from core.hotkey import normalize_qt_hotkey
            qt_seq = normalize_qt_hotkey(chord)
            if self._hotkey_shortcut is not None:
                self._hotkey_shortcut.setEnabled(False)
                self._hotkey_shortcut.deleteLater()
            sc = QShortcut(QKeySequence(qt_seq), self)
            sc.setContext(Qt.ShortcutContext.ApplicationShortcut)
            sc.activated.connect(self._on_global_hotkey_triggered)
            self._hotkey_shortcut = sc
        except Exception:
            pass

    def _update_global_hotkey(self, chord: str):
        self._register_qt_hotkey_fallback(chord)
        if self._hotkey_mgr:
            scope, detail = self._hotkey_mgr.update_chord(chord)
            self._log.append_log(f"SYS: Global hotkey updated -> {chord} ({detail})")

    def _on_global_hotkey_triggered(self):
        # Capture pre-summon active external context before focusing HUD
        try:
            from core.context_router import snapshot_external_context
            ctx = snapshot_external_context()
            if ctx and (ctx.get("title") or ctx.get("text")):
                self._pending_context = ctx
                self._refresh_attachment_chips()
        except Exception:
            pass

        if self.isVisible() and self.isActiveWindow():
            self.hide()
            try:
                from core.sound_cues import play_cue
                play_cue("hud_close")
            except Exception:
                pass
        else:
            self._summon_hud()

    def _summon_hud(self):
        if self.isMinimized():
            self.showNormal()
        self.show()
        self.raise_()
        self.activateWindow()
        self._apply_capture_exclusion(force=True)
        self._input.setFocus(Qt.FocusReason.ShortcutFocusReason)
        try:
            from core.sound_cues import play_cue
            play_cue("hud_open")
        except Exception:
            pass

    def _poll_external_context(self):
        try:
            if not self.isActiveWindow():
                from core.context_router import update_external_context_cache
                update_external_context_cache()
        except Exception:
            pass

    def _do_external_hide(self):
        try:
            self.hide()
        except Exception:
            pass

    def _request_hide_for_capture_bg(self) -> bool:
        from PyQt6.QtCore import QThread
        if QThread.currentThread() == self.thread():
            ev = threading.Event()
            self._on_cap_hide_for_fallback(ev)
            return True
        ev = threading.Event()
        self._cap_hide_sig.emit(ev)
        return ev.wait(timeout=0.35)

    def _request_restore_after_capture_bg(self) -> None:
        from PyQt6.QtCore import QThread
        if QThread.currentThread() == self.thread():
            self._on_cap_restore_after_fallback()
            return
        self._cap_restore_sig.emit()

    def _on_cap_hide_for_fallback(self, done_ev: threading.Event):
        self._cap_hidden_windows = []
        try:
            for win in (self, getattr(self, "_pip_overlay", None)):
                if win is not None and win.isVisible():
                    win.hide()
                    self._cap_hidden_windows.append(win)
        finally:
            if done_ev is not None:
                done_ev.set()

    def _on_cap_restore_after_fallback(self):
        wins = self._cap_hidden_windows
        self._cap_hidden_windows = []
        for win in wins:
            try:
                win.show()
            except Exception:
                pass

    def _apply_capture_exclusion(self, force: bool = False):
        if sys.platform != "win32" or not self.isVisible():
            return
        try:
            hwnd = int(self.winId())
        except Exception:
            return
        if not hwnd or (not force and hwnd == getattr(self, "_wda_hwnd", 0)):
            return
        try:
            from core.platform import get_platform_adapter
            adapter = get_platform_adapter()
            if adapter.set_window_exclude_from_capture(hwnd, True):
                self._wda_hwnd = hwnd
            else:
                self._wda_hwnd = 0
        except Exception:
            self._wda_hwnd = 0
        pip = getattr(self, "_pip_overlay", None)
        if pip is not None and pip.isVisible() and hasattr(pip, "_apply_capture_exclusion"):
            pip._apply_capture_exclusion(force=force)

    def _get_capture_settle_s(self) -> float:
        try:
            from memory.config_manager import get_terminal_config
            return max(0.08, min(1.0, float(get_terminal_config().get("capture_settle_ms", 220)) / 1000.0))
        except Exception:
            return 0.22

    def _set_captured_context(self, ctx: dict):
        self._pending_context = ctx
        self._refresh_attachment_chips()
        self._summon_hud()
        try:
            from core.sound_cues import play_cue
            play_cue("capture")
        except Exception:
            pass

    def _capture_screen_context(self):
        try:
            from core.context_router import get_last_external_context, update_external_context_cache
            if not self.isActiveWindow():
                update_external_context_cache()
            ext = get_last_external_context() or {}
        except Exception:
            ext = {}

        settle_s = self._get_capture_settle_s()
        self.hide()

        def _worker():
            try:
                from core.paths import get_captures_dir
                from core.platform import get_platform_adapter
                from core.platform.base import prune_capture_files

                adapter = get_platform_adapter()
                target = str(ext.get("app_name") or ext.get("title") or "").strip()
                if target:
                    try:
                        adapter.window_action("focus", target)
                    except Exception:
                        pass
                time.sleep(settle_s)

                caps_dir = get_captures_dir()
                out_file = caps_dir / f"cap_{int(time.time() * 1000)}.jpg"
                raw, cap_mime = adapter.capture_screen("fullscreen", out_path=out_file)
                prune_capture_files(caps_dir, keep_max=10)
                if not raw:
                    self._log_sig.emit("ERR: Screen capture returned no pixels.")
                    self._external_restore_sig.emit()
                    return
                self._screen_cap_sig.emit(raw, cap_mime or "image/jpeg")
            except Exception as exc:
                self._log_sig.emit(f"ERR: Screen capture failed: {exc}")
                self._external_restore_sig.emit()

        threading.Thread(target=_worker, daemon=True, name="bt-screen-cap").start()

    def _on_vision_fallback(self, cur_model: str, alt_cfg: dict, retry_text: str, retry_images):
        label = str((alt_cfg or {}).get("label") or alt_cfg.get("provider") or "Vision Model")
        model = str((alt_cfg or {}).get("model") or "")
        self._log.append_log(f"WRN: Model '{cur_model}' is text-only — no OCR text detected.")
        box = QMessageBox(self)
        box.setWindowTitle("Vision Model Required")
        box.setText(f"'{cur_model}' does not support image input.\nSwitch to {label} ({model}) and retry?")
        sw_btn = box.addButton(f"Switch to {label}", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if box.clickedButton() == sw_btn:
            try:
                from memory.config_manager import save_ai_config
                save_ai_config(
                    provider=alt_cfg["provider"],
                    model=model,
                    base_url=alt_cfg.get("base_url", ""),
                )
                if callable(getattr(self, "on_backend_changed", None)):
                    self.on_backend_changed()
                if self.on_rich_command and retry_images:
                    payload = {
                        "text": retry_text,
                        "context": None,
                        "image_bytes": retry_images[0][0],
                        "image_mime": retry_images[0][1],
                    }
                    threading.Thread(target=self.on_rich_command, args=(payload,), daemon=True).start()
            except Exception as exc:
                self._log.append_log(f"ERR: Vision switch failed: {exc}")

    def _set_captured_image(self, raw: bytes, mime: str):
        self._pending_image = (raw, mime or "image/jpeg")
        try:
            pix = QPixmap()
            if raw and pix.loadFromData(raw):
                self._img_chip_btn.setIcon(QIcon(pix.scaled(32, 18, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)))
                self._img_chip_btn.setIconSize(QSize(32, 18))
        except Exception:
            pass
        self._refresh_attachment_chips()
        self._summon_hud()
        try:
            from core.sound_cues import play_cue
            play_cue("capture")
        except Exception:
            pass

    def _clear_context_attachment(self):
        self._pending_context = None
        self._refresh_attachment_chips()

    def _clear_image_attachment(self):
        self._pending_image = None
        self._refresh_attachment_chips()

    def _setup_skill_autocomplete(self, line_edit: QLineEdit) -> None:
        """Lightweight @skill / /skill autocomplete backed by the local skill registry."""
        try:
            from PyQt6.QtWidgets import QCompleter
            from core.skills.registry import get_default_registry
            names = [s.name for s in get_default_registry().list_usable()]
            words = [f"@{n}" for n in names] + [f"/{n}" for n in names]
            if not words:
                return
            comp = QCompleter(words, line_edit)
            comp.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
            comp.setFilterMode(Qt.MatchFlag.MatchStartsWith)
            line_edit.setCompleter(comp)
        except Exception:
            pass

    def _on_skill_pill_update(self, skill_name: str, display_name: str) -> None:
        self._active_skill_name = (skill_name or "").strip()
        self._active_skill_display = (display_name or skill_name or "").strip()
        self._refresh_attachment_chips()

    def _clear_active_skill_pill(self) -> None:
        self._active_skill_name = ""
        self._active_skill_display = ""
        try:
            from core.skills.registry import get_default_registry
            get_default_registry().set_pinned_skill(None)
        except Exception:
            pass
        self._refresh_attachment_chips()

    def _refresh_attachment_chips(self):
        has_ctx = bool(self._pending_context)
        has_img = bool(self._pending_image)
        has_skill = bool(getattr(self, "_active_skill_name", ""))
        self._attach_row.setVisible(has_ctx or has_img or has_skill)
        if has_ctx:
            lbl = str(self._pending_context.get("display_label") or "Context")[:20]
            self._ctx_chip_btn.setText(f"📋 {lbl} ×")
        self._ctx_chip_btn.setVisible(has_ctx)
        if has_img:
            kb = max(1, len(self._pending_image[0]) // 1024)
            self._img_chip_btn.setText(f"🖼 Capture ({kb}KB) ×")
        self._img_chip_btn.setVisible(has_img)
        if hasattr(self, "_skill_chip_btn"):
            if has_skill:
                short = (self._active_skill_display or self._active_skill_name).upper()[:18]
                self._skill_chip_btn.setText(f"SKILL: {short} ×")
            self._skill_chip_btn.setVisible(has_skill)

    def _cycle_protocol_mode(self):
        try:
            from core.protocols import get_protocol_manager
            pm = get_protocol_manager()
            nxt = 1 if pm.is_focus_mode else 2
            self._set_protocol_mode(nxt)
        except Exception:
            pass

    def _set_protocol_mode(self, mode: int):
        target = 2 if int(mode) == 2 else 1
        try:
            from core.protocols import get_protocol_manager
            pm = get_protocol_manager()
            if pm.mode != target:
                pm.set_mode(target)
                try:
                    from core.sound_cues import play_cue
                    play_cue("protocol_switch")
                except Exception:
                    pass
                if callable(self.on_protocol_changed):
                    self.on_protocol_changed(target)
        except Exception as exc:
            self._log.append_log(f"ERR: Mode switch failed: {exc}")

    def _on_protocol_mode_update(self, mode: int, meta):
        is_focus = (int(mode) == 2)
        name = "FOCUS" if is_focus else "NORMAL"
        accent = "#ffaa00" if is_focus else "#00e5ff"
        bg = "rgba(255, 170, 0, 0.14)" if is_focus else "rgba(0, 229, 255, 0.08)"
        hover = "rgba(255, 170, 0, 0.25)" if is_focus else "rgba(0, 229, 255, 0.20)"
        self._prot_btn.setText("🎯  FOCUS MODE" if is_focus else "●  NORMAL MODE")
        self._prot_btn.setStyleSheet(f"""
            QPushButton {{
                background: {bg}; color: {accent};
                border: 1.5px solid {accent}; border-radius: 14px; padding: 0 12px;
                letter-spacing: 0.8px;
            }}
            QPushButton:hover {{ background: {hover}; }}
        """)
        self._pom_btn.setVisible(is_focus)

    def _on_pomodoro_update(self, st):
        if st.running or st.phase != "IDLE":
            self._pom_btn.setVisible(True)
            tag = st.phase or "FOCUS"
            icon = "⏸" if st.paused else ("⏱" if st.running else "●")
            self._pom_btn.setText(f"{icon} {tag} {st.formatted}")
        else:
            self._pom_btn.setVisible(False)

    def _toggle_pomodoro_click(self):
        try:
            from core.protocols import get_protocol_manager
            pm = get_protocol_manager()
            if pm.pomodoro.running and not pm.pomodoro.paused:
                pm.pause_pomodoro()
            else:
                pm.start_pomodoro()
        except Exception:
            pass

    def _on_guard_warning(self, warning):
        try:
            from core.sound_cues import play_cue
            play_cue("alert")
        except Exception:
            pass
        title = getattr(warning, "title", "System Guard Alert")
        detail = getattr(warning, "message", "")
        self._log.append_log(f"SYS GUARD: [{title}] {detail}")
        self.hud.show_gesture_feedback(f"⚠ {title}: {detail[:46]}")

    def _toggle_voice_output_quick(self):
        from memory.config_manager import get_voice_output_enabled, save_voice_output_enabled
        nxt = not get_voice_output_enabled()
        save_voice_output_enabled(nxt)
        self._sync_voice_output_state(nxt)

    def _sync_voice_output_state(self, enabled: bool):
        if hasattr(self, "_hdr_tts_btn"):
            self._hdr_tts_btn.setText("🔊" if enabled else "🔇")
        if callable(self.on_voice_output_toggled):
            self.on_voice_output_toggled(enabled)

    def _toggle_cues_quick(self):
        from memory.config_manager import get_sound_cues_enabled, save_sound_cues_enabled
        nxt = not get_sound_cues_enabled()
        save_sound_cues_enabled(nxt)
        self._sync_cues_state(nxt)

    def _sync_cues_state(self, enabled: bool):
        if hasattr(self, "_hdr_cue_btn"):
            self._hdr_cue_btn.setText("♪" if enabled else "♪̶")
        if enabled:
            try:
                from core.sound_cues import play_cue
                play_cue("hud_open")
            except Exception:
                pass

    # ── Smart Terminal, Live Typing & Emergency Kill Switch Wiring ──────────

    def _init_terminal_agent_wiring(self):
        try:
            from core.kill_switch import get_kill_switch
            from core.terminal_agent import get_terminal_agent

            ks = get_kill_switch()
            def _on_ks_log(msg: str):
                self._log_sig.emit(f"SYS: {msg}")
                if "Esc x2" in msg:
                    try:
                        self._external_restore_sig.emit()
                        QTimer.singleShot(0, self, lambda m=msg: self.hud.show_gesture_feedback(m))
                    except Exception:
                        pass
            self._ks_log_cb = _on_ks_log
            ks.register_log_callback(self._ks_log_cb)
            ks.start_listener()
            self._register_kill_shortcut(ks.kill_hotkey)

            agent = get_terminal_agent()
            self._term_agent_cb = lambda snap: self._term_exec_sig.emit(snap)
            agent.subscribe(self._term_agent_cb)
        except Exception as exc:
            print(f"[TerminalAgent] HUD wiring note: {exc}")

    def _register_kill_shortcut(self, chord: str):
        try:
            from core.hotkey import normalize_qt_hotkey
            qt_seq = normalize_qt_hotkey(chord)
            if self._kill_shortcut is not None:
                self._kill_shortcut.setEnabled(False)
                self._kill_shortcut.deleteLater()
            sc = QShortcut(QKeySequence(qt_seq), self)
            sc.setContext(Qt.ShortcutContext.ApplicationShortcut)
            sc.activated.connect(self._on_term_abort_clicked)
            self._kill_shortcut = sc
        except Exception:
            pass

    def _update_terminal_settings(self, kill_hotkey: str):
        try:
            from core.kill_switch import get_kill_switch
            ks = get_kill_switch()
            ks.update_hotkey(kill_hotkey)
            self._register_kill_shortcut(kill_hotkey)
            self._log.append_log(f"SYS: Smart Terminal settings updated (Abort chord: {kill_hotkey}).")
        except Exception:
            pass

    def _on_terminal_exec_update(self, snap):
        if hasattr(self, "_term_exec_card"):
            self._term_exec_card.apply_snapshot(snap)

    def _on_term_abort_clicked(self):
        try:
            from core.terminal_agent import get_terminal_agent
            get_terminal_agent().abort("HUD ABORT / STOP")
            self.hud.show_gesture_feedback("■ EXECUTION ABORTED BY PILOT")
        except Exception:
            pass

    def _on_term_approve_clicked(self):
        try:
            from core.terminal_agent import get_terminal_agent
            threading.Thread(
                target=get_terminal_agent().approve_enter,
                daemon=True,
                name="bt-term-approve",
            ).start()
        except Exception:
            pass

    def _on_term_ctrlc_clicked(self):
        try:
            from core.terminal_agent import get_terminal_agent
            def _worker():
                msg = get_terminal_agent().send_ctrl_c()
                self._log_sig.emit(f"SYS: {msg}")
            threading.Thread(target=_worker, daemon=True, name="bt-term-ctrlc").start()
        except Exception:
            pass

    def _on_term_dismiss_clicked(self):
        try:
            from core.terminal_agent import get_terminal_agent
            get_terminal_agent().dismiss_card()
        except Exception:
            pass

    def _on_term_copy_fallback(self, cmd: str):
        if not cmd:
            return
        try:
            from core.platform import get_platform_adapter
            if get_platform_adapter().set_clipboard_text(cmd):
                self._log.append_log("SYS: Fallback command copied to clipboard by Pilot request.")
        except Exception:
            pass

    # ── Productivity File Action Card Wiring ─────────────────────────────────

    def _init_workspace_card_wiring(self):
        try:
            from core.workspace_engine import subscribe_file_events
            self._file_event_cb = lambda ev: self._file_action_sig.emit(ev)
            subscribe_file_events(self._file_event_cb)
        except Exception as exc:
            print(f"[WorkspaceCard] Wiring note: {exc}")

    def _on_file_action_update(self, ev):
        if hasattr(self, "_file_action_card"):
            self._file_action_card.apply_event(ev)

    def _on_file_card_open(self, path: str):
        if not path:
            return
        def _worker():
            try:
                from core.cross_app_bridge import open_in_default_app
                res = open_in_default_app(path)
                self._log_sig.emit(f"SYS: {res.get('message', 'Opened file.')}")
            except Exception as exc:
                self._log_sig.emit(f"ERR: Open failed: {exc}")
        threading.Thread(target=_worker, daemon=True, name="bt-open-file").start()

    def _on_file_card_reveal(self, path: str):
        if not path:
            return
        def _worker():
            try:
                from core.cross_app_bridge import show_in_folder
                res = show_in_folder(path)
                self._log_sig.emit(f"SYS: {res.get('message', 'Revealed in folder.')}")
            except Exception as exc:
                self._log_sig.emit(f"ERR: Reveal failed: {exc}")
        threading.Thread(target=_worker, daemon=True, name="bt-reveal-file").start()

    def _on_file_card_undo(self, backup_id: str, path: str):
        def _worker():
            try:
                from core.undo import undo_last
                from core.workspace_engine import FileActionEvent, emit_file_event
                from core.workspace_safety import restore_backup

                ok = False
                msg = ""
                if backup_id:
                    ok, msg = restore_backup(backup_id)
                if not ok:
                    msg = undo_last()
                    ok = not msg.startswith(("There is nothing", "Could not undo"))

                self._log_sig.emit(("SYS: " if ok else "ERR: ") + msg)
                if ok and path:
                    emit_file_event(FileActionEvent(
                        file_path=path,
                        filename=Path(path).name,
                        action_kind="restored",
                        summary=msg,
                        backup_id="",
                    ))
            except Exception as exc:
                self._log_sig.emit(f"ERR: Undo failed: {exc}")
        threading.Thread(target=_worker, daemon=True, name="bt-undo-file").start()

    def _send(self):
        txt = self._input.text().strip()
        ctx = self._pending_context
        img = self._pending_image
        if not txt and not ctx and not img:
            return
        self._input.clear()
        self._pending_context = None
        self._pending_image = None
        self._refresh_attachment_chips()

        badges = []
        if ctx:
            badges.append(f"[CTX: {ctx.get('display_label', 'Window')}]")
        if img:
            badges.append("[IMG]")
        pfx = " ".join(badges) + (" " if badges and txt else "")
        self._log.append_log(f"You: {pfx}{txt}")

        if self.on_rich_command:
            payload = {
                "text": txt,
                "context": ctx,
                "image_bytes": img[0] if img else None,
                "image_mime": img[1] if img else "image/jpeg",
                "source": "screen" if img else "",
            }
            threading.Thread(target=self.on_rich_command, args=(payload,), daemon=True).start()
        elif self.on_text_command and txt:
            threading.Thread(target=self.on_text_command, args=(txt,), daemon=True).start()

    def _apply_state(self, state: str):
        self.hud.state    = state
        self.hud.speaking = (state == "SPEAKING")

    def _check_config(self) -> bool:
        try:
            from memory.config_manager import is_configured
            return is_configured()
        except Exception:
            return False

    def _show_setup(self):
        if self._overlay:
            self._overlay.hide()
            self._overlay.deleteLater()
            self._overlay = None
        ov = SetupOverlay(self.centralWidget())
        cw = self.centralWidget()
        ow = min(560, cw.width() - 24)
        oh = min(500, cw.height() - 16)
        ov.setGeometry(
            (cw.width()  - ow) // 2,
            (cw.height() - oh) // 2,
            ow, oh,
        )
        ov.done.connect(self._on_setup_done)
        ov.show()
        self._overlay = ov

    def _on_setup_done(self, payload: dict):
        from memory.config_manager import save_ai_config
        provider = str((payload or {}).get("provider") or "gemini")
        model = str((payload or {}).get("model") or "")
        base_url = str((payload or {}).get("base_url") or "")
        api_key = (payload or {}).get("api_key")
        os_name = str((payload or {}).get("os_system") or _OS)
        live_voice = bool((payload or {}).get("live_voice", provider == "gemini"))

        save_ai_config(
            provider=provider,
            model=model,
            base_url=base_url,
            api_key=api_key,
            live_voice_enabled=live_voice,
        )
        self._ready = True
        if self._overlay:
            self._overlay.hide()
            self._overlay.deleteLater()
            self._overlay = None
        self._apply_state("LISTENING")
        self._assistant_name = _read_full_config().get("assistant_name", "BT-7274") or "BT-7274"
        self._log.append_log(
            f"SYS: BT-7274 ONLINE — Backend={provider.upper()} ({model or 'default'}), OS={os_name.upper()}."
        )
        if callable(self.on_backend_changed):
            self.on_backend_changed()


class _RootShim:
    def __init__(self, app: QApplication):
        self._app = app
    def mainloop(self):
        self._app.exec()
    def protocol(self, *_):
        pass


class BTUI:
    def __init__(self, face_path: str, size=None):
        self._app = QApplication.instance() or QApplication(sys.argv)
        self._app.setStyle("Fusion")
        self._win = MainWindow(face_path)
        self.root = _RootShim(self._app)
        self._win.show()

    @property
    def muted(self) -> bool:
        return self._win._muted

    @muted.setter
    def muted(self, v: bool):
        if v != self._win._muted:
            self._win._toggle_mute()

    @property
    def current_file(self) -> str | None:
        return self._win._drop_zone.current_file()

    @property
    def on_text_command(self):
        return self._win.on_text_command

    @on_text_command.setter
    def on_text_command(self, cb):
        self._win.on_text_command = cb

    @property
    def on_rich_command(self):
        return self._win.on_rich_command

    @on_rich_command.setter
    def on_rich_command(self, cb):
        self._win.on_rich_command = cb

    @property
    def on_backend_changed(self):
        return self._win.on_backend_changed

    @on_backend_changed.setter
    def on_backend_changed(self, cb):
        self._win.on_backend_changed = cb

    @property
    def on_protocol_changed(self):
        return self._win.on_protocol_changed

    @on_protocol_changed.setter
    def on_protocol_changed(self, cb):
        self._win.on_protocol_changed = cb

    @property
    def on_voice_output_toggled(self):
        return self._win.on_voice_output_toggled

    @on_voice_output_toggled.setter
    def on_voice_output_toggled(self, cb):
        self._win.on_voice_output_toggled = cb

    def set_protocol_mode(self, mode: int) -> None:
        try:
            from core.protocols import PROTOCOL_META
            self._win._proto_mode_sig.emit(int(mode), PROTOCOL_META.get(int(mode), {}))
        except Exception:
            pass

    def set_active_skill_pill(self, skill_name: str, display_name: str = "") -> None:
        """Thread-safe update of the subtle active-skill pill near Command Input."""
        try:
            self._win._skill_pill_sig.emit(str(skill_name or ""), str(display_name or skill_name or ""))
        except Exception:
            pass

    def stream_log_start(self, prefix: str = "BT-7274: ", stream_id: int | None = None) -> int:
        try:
            return self._win._log.start_stream(prefix, stream_id=stream_id)
        except Exception:
            return 0

    def stream_log_chunk(self, chunk: str, stream_id: int | None = None) -> None:
        try:
            self._win._log.append_stream_chunk(chunk, stream_id=stream_id)
        except Exception:
            pass

    def stream_log_end(self, stream_id: int | None = None) -> None:
        try:
            self._win._log.end_stream(stream_id=stream_id)
        except Exception:
            pass

    @property
    def on_interrupt(self):
        return self._win.on_interrupt

    @on_interrupt.setter
    def on_interrupt(self, cb):
        self._win.on_interrupt = cb

    @property
    def on_voice_change(self):
        return self._win.on_voice_change

    @on_voice_change.setter
    def on_voice_change(self, cb):
        self._win.on_voice_change = cb

    @property
    def on_audio_device_change(self):
        return self._win.on_audio_device_change

    @on_audio_device_change.setter
    def on_audio_device_change(self, cb):
        self._win.on_audio_device_change = cb

    def show_confirm(self, title: str, detail: str) -> None:
        """Thread-safe: raise the irreversible-action gate. Called from action
        handlers running in executor threads, so it goes through a signal."""
        self._win._confirm_sig.emit(str(title)[:140], str(detail)[:2500])

    def hide_confirm(self) -> None:
        """Thread-safe: take the gate down."""
        self._win._confirm_hide_sig.emit()

    @property
    def get_plugins(self):
        return self._win.get_plugins

    @get_plugins.setter
    def get_plugins(self, cb):
        self._win.get_plugins = cb

    @property
    def get_plugin_settings(self):
        return self._win.get_plugin_settings

    @get_plugin_settings.setter
    def get_plugin_settings(self, cb):
        self._win.get_plugin_settings = cb

    @property
    def on_wake_toggle(self):
        return self._win.on_wake_toggle

    @on_wake_toggle.setter
    def on_wake_toggle(self, cb):
        self._win.on_wake_toggle = cb

    @property
    def on_wake_manual(self):
        return self._win.on_wake_manual

    @on_wake_manual.setter
    def on_wake_manual(self, cb):
        self._win.on_wake_manual = cb

    @property
    def wake_get_state(self):
        return self._win.wake_get_state

    @wake_get_state.setter
    def wake_get_state(self, cb):
        self._win.wake_get_state = cb

    def set_audio_level(self, level: float) -> None:
        """Thread-safe: feed a 0.0–1.0 live audio level to the HUD waveform.
        Called from the audio threads; a plain float store is atomic under the
        GIL, so no signal/lock is needed for this cosmetic value."""
        try:
            self._win.hud.set_audio_level(level)
        except Exception:
            pass

    def glance(self, dx: float, dy: float, hold: float = 1.1) -> None:
        """Ask the avatar to look somewhere for a moment (see HoloAvatar.glance)."""
        try:
            if self._avatar is not None:
                self._avatar.glance(dx, dy, hold)
        except Exception:
            pass

    @property
    def ptt_hold(self):
        return self._win.ptt_hold

    @ptt_hold.setter
    def ptt_hold(self, cb):
        self._win.ptt_hold = cb

    @property
    def on_push_to_talk(self):
        return self._win.on_push_to_talk

    @on_push_to_talk.setter
    def on_push_to_talk(self, cb):
        self._win.on_push_to_talk = cb

    def push_visemes(self, frames, hop: float, at: float) -> None:
        """Thread-safe: post a schedule of (level, openness, width) mouth frames
        for BT's own speech. `at` is the wall-clock time the batch begins to
        sound, not the time of the call. See HudCanvas.push_visemes()."""
        try:
            self._win.hud.push_visemes(frames, hop, at)
        except Exception:
            pass

    def notify_phone_connected(self) -> None:
        try:
            self._win.notify_phone_connected()
        except Exception:
            pass

    def set_state(self, state: str):
        try:
            self._win._state_sig.emit(state)
        except Exception:
            pass

    def write_log(self, text: str):
        try:
            self._win._log_sig.emit(text)
        except Exception:
            pass

    def wait_for_api_key(self):
        while not getattr(self._win, '_ready', False):
            time.sleep(0.1)

    def show_content(self, title: str, text: str):
        """Thread-safe: display content in the panel below the HUD."""
        try:
            self._win._content_sig.emit(title[:48], text[:4000])
        except Exception:
            pass

    def hide_for_external_action(self) -> None:
        """Thread-safe: hide HUD before direct typing or screen capture."""
        try:
            self._win._external_hide_sig.emit()
        except Exception:
            pass

    def restore_after_external_action(self) -> None:
        """Thread-safe: restore HUD after capture or double-Esc abort."""
        try:
            self._win._external_restore_sig.emit()
        except Exception:
            pass

    def show_status_toast(self, message: str) -> None:
        """Thread-safe: display non-blocking HUD toast."""
        try:
            self._win._status_toast_sig.emit(str(message or "")[:80])
        except Exception:
            pass

    def show_vision_fallback_banner(self, cur_model: str, alt_cfg: dict, retry_text: str, retry_images) -> None:
        """Thread-safe: offer 1-click switch to a configured vision-capable model."""
        try:
            self._win._vision_fallback_sig.emit(str(cur_model), dict(alt_cfg or {}), str(retry_text), retry_images)
        except Exception:
            pass

    def close_all_news(self) -> None:
        """Thread-safe: close and dismiss all news widgets from screen."""
        try:
            self._win._news_cmd_sig.emit("close", 0)
        except Exception:
            pass

    def open_news_fullscreen(self, index: int = 0) -> None:
        """Thread-safe: open the specified news card in full screen."""
        try:
            self._win._news_cmd_sig.emit("open", int(index))
        except Exception:
            pass

    def show_quiz(self, topic: str, questions, grade=None) -> None:
        """Thread-safe: put an interactive quiz on the board.

        `grade(question, given)` decides each answer — the plugin supplies it so
        the marking rules live with the questions rather than being duplicated
        here. Returning None from it means "BT should judge this one", which
        is how open answers and near-miss gap-fills are handled.

        Returns immediately: the user answers at their own pace and the finished
        result is delivered back through on_text_command.
        """
        self._win._quiz_sig.emit(str(topic or ""), list(questions or []), grade)

    def hide_quiz(self) -> None:
        """Thread-safe: clear any quiz currently on the board."""
        self._win._quiz_hide_sig.emit()

    def show_review(self, title: str, summary: str, findings, unclear=None) -> None:
        """Thread-safe: lay a document review into the panel below the HUD.

        `findings` is a list of {heading, detail, severity, quote, suggestion};
        severity is one of 'serious' / 'caution' / 'note' and decides colour and
        order here, so the caller supplies no styling of its own.
        """
        self._win._review_sig.emit(str(title or ""), str(summary or ""),
                                   list(findings or []), list(unclear or []))

    def prompt_reconfig(self):
        """Thread-safe: show the API key setup overlay (e.g. after an auth error)."""
        self._win._ready = False
        self._win._reconfig_sig.emit()

    def show_camera_frame(self, img_bytes: bytes):
        """Thread-safe: show a webcam frame in the small overlay (screen captures)."""
        self._win._camera_sig.emit(img_bytes)

    def start_camera_stream(self) -> None:
        """Thread-safe: start live camera feed in the full HUD area."""
        self._win.start_camera_stream()

    def stop_camera_stream(self) -> None:
        """Thread-safe: stop the live camera feed."""
        self._win.stop_camera_stream()

    @property
    def assistant_name(self) -> str:
        return self._win._assistant_name

    def start_speaking(self):
        self.set_state("SPEAKING")

    def stop_speaking(self):
        if not self.muted:
            self.set_state("LISTENING")

    def toggle_webcam_pip(self, enable: bool = None) -> bool:
        """Thread-safe: toggle or set the top-center PIP pilot webcam feed."""
        return self._win._toggle_webcam_pip(enable)

    def toggle_gestures(self, enable: bool = None) -> bool:
        """Thread-safe: toggle or set gesture tracking state."""
        try:
            return self._win.toggle_gestures(enable)
        except Exception:
            return False

    def reset_pilot(self) -> None:
        """Thread-safe: reset Pilot Lock so the next clear steady face locks."""
        try:
            self._win.reset_pilot()
        except Exception:
            pass

    def set_pilot_lock(self, enabled: bool) -> None:
        """Thread-safe: turn Pilot Lock on or off."""
        try:
            self._win.set_pilot_lock(bool(enabled))
        except Exception:
            pass

    def set_sleep_mode(self, sleeping: bool) -> None:
        """Thread-safe: toggle low-power standby / sleep mode."""
        try:
            self._win._sleep_sig.emit(bool(sleeping))
        except Exception:
            pass

    @property
    def on_sleep_toggle(self):
        return getattr(self._win, "on_sleep_toggle", None)

    @on_sleep_toggle.setter
    def on_sleep_toggle(self, cb):
        self._win.on_sleep_toggle = cb

    @property
    def on_wake_clicked(self):
        return getattr(self._win, "on_wake_clicked", None)

    @on_wake_clicked.setter
    def on_wake_clicked(self, cb):
        self._win.on_wake_clicked = cb

    @property
    def enter_sleep_mode(self):
        return getattr(self._win, "enter_sleep_mode", None)

    @enter_sleep_mode.setter
    def enter_sleep_mode(self, cb):
        self._win.enter_sleep_mode = cb

    @property
    def exit_sleep_mode(self):
        return getattr(self._win, "exit_sleep_mode", None)

    @exit_sleep_mode.setter
    def exit_sleep_mode(self, cb):
        self._win.exit_sleep_mode = cb

    @property
    def toggle_sleep_mode(self):
        return getattr(self._win, "toggle_sleep_mode", None)

    @toggle_sleep_mode.setter
    def toggle_sleep_mode(self, cb):
        self._win.toggle_sleep_mode = cb

    @property
    def is_sleep_mode(self):
        return getattr(self._win, "is_sleep_mode", None)

    @is_sleep_mode.setter
    def is_sleep_mode(self, cb):
        self._win.is_sleep_mode = cb


# Backward-compatible alias
# BTUI is the primary interface

