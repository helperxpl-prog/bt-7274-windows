"""
core/vision/selection_overlay.py — Crisp, zero-jitter BT-7274 Point-to-Ask HUD overlay.

Features:
  - Translucent outer dim (`rgba(0, 8, 16, 45)`) with crisp even-odd cutout inside the box
  - Anti-aliased 2px `#00E5FF` border + faint `rgba(0, 229, 255, 22)` inner fill
  - Sharp 14px L-shaped `#00F0FF` corner brackets (3px thick)
  - Compact rounded pill (`W×H  •  Release to Ask  •  Esc`) snapping above top-left,
    flipping below automatically when `top < 36 px` so it never clips
  - Hides box completely when `< 24×24 px` (shows tiny crisp crosshair dot at anchor)
  - Click-through (`WA_TransparentForMouseEvents`) in gesture mode, `WindowDoesNotAcceptFocus`,
    ~60 Hz repaint throttle, zero ghost trails, and ~120 ms post-capture flash fade
  - Import-safe in headless environments without a running QApplication
"""
from __future__ import annotations

import time
from typing import Callable, Optional

MIN_VISIBLE_BOX_PX = 24
PILL_TOP_FLIP_THRESHOLD_PX = 36
_REPAINT_MIN_INTERVAL_S = 1.0 / 60.0

try:
    from PyQt6.QtCore import QPoint, QRect, QRectF, Qt, QTimer
    from PyQt6.QtGui import QColor, QFont, QPainter, QPainterPath, QPen
    from PyQt6.QtWidgets import QWidget

    _QT_OK = True
except Exception:
    _QT_OK = False
    QWidget = object  # type: ignore[assignment,misc]


def format_dimension_pill(width: int, height: int) -> str:
    return f"{int(width)}×{int(height)}  •  Release to Ask  •  Esc"


def compute_pill_geometry(
    left: int,
    top: int,
    width: int,
    height: int,
    *,
    screen_height: int = 1080,
    pill_height: int = 22,
    gap: int = 6,
) -> tuple[int, int, int, int, str]:
    """Compute pill `(x, y, w, h, placement)` flipping below when `top < 36 px`."""
    label = format_dimension_pill(width, height)
    pill_w = max(210, len(label) * 7 + 16)
    if int(top) < PILL_TOP_FLIP_THRESHOLD_PX:
        py = min(int(screen_height) - pill_height - 4, int(top) + int(height) + gap)
        placement = "below"
    else:
        py = max(4, int(top) - pill_height - gap)
        placement = "above"
    return int(left), int(py), int(pill_w), int(pill_height), placement


def should_draw_box(width: int, height: int, min_size: int = MIN_VISIBLE_BOX_PX) -> bool:
    """Hide selection rectangle while smaller than `24×24 px`."""
    return int(width) >= int(min_size) and int(height) >= int(min_size)


if _QT_OK:
    class SelectionOverlay(QWidget):  # type: ignore[misc]
        """Frameless, always-on-top, flicker-free Point-to-Ask HUD selection overlay."""

        def __init__(
            self,
            *,
            on_selected: Optional[Callable[[float, float, float, float], None]] = None,
            on_cancelled: Optional[Callable[[], None]] = None,
            gesture_click_through: bool = False,
            enable_outer_dim: bool = True,
            parent=None,
        ) -> None:
            super().__init__(parent)
            self._on_selected = on_selected
            self._on_cancelled = on_cancelled
            self._gesture_click_through = bool(gesture_click_through)
            self._enable_outer_dim = bool(enable_outer_dim)
            self._start_pt: Optional[QPoint] = None
            self._anchor_pt: Optional[QPoint] = None
            self._rect = QRect()
            self._last_paint_t: float = 0.0
            self._flash_alpha: float = 0.0
            self._flash_tmr = QTimer(self)
            self._flash_tmr.setInterval(16)
            self._flash_tmr.timeout.connect(self._step_flash)

            flags = (
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.Tool
                | Qt.WindowType.WindowDoesNotAcceptFocus
            )
            self.setWindowFlags(flags)
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
            self.set_gesture_mode(gesture_click_through)

        def set_gesture_mode(self, enabled: bool) -> None:
            """Toggle click-through (`WA_TransparentForMouseEvents`) during gesture drags."""
            self._gesture_click_through = bool(enabled)
            self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, bool(enabled))
            self.setCursor(Qt.CursorShape.ArrowCursor if enabled else Qt.CursorShape.CrossCursor)

        def set_anchor(self, x: int, y: int) -> None:
            self._anchor_pt = QPoint(int(x), int(y))
            self._rect = QRect()
            self._request_update(force=True)

        def set_live_rect(self, x: int, y: int, width: int, height: int) -> None:
            self._rect = QRect(int(x), int(y), max(0, int(width)), max(0, int(height)))
            if width > 0 and height > 0:
                self._anchor_pt = QPoint(int(x), int(y))
            self._request_update(force=False)

        def clear_rect(self) -> None:
            self._rect = QRect()
            self._start_pt = None
            self._anchor_pt = None
            self._request_update(force=True)

        def flash_capture_complete(self) -> None:
            """Subtle ~120 ms single border fade after a crop is captured."""
            self._flash_alpha = 1.0
            if not self._flash_tmr.isActive():
                self._flash_tmr.start()
            self.update()

        def _step_flash(self) -> None:
            self._flash_alpha = max(0.0, self._flash_alpha - 0.14)
            if self._flash_alpha <= 0.0:
                self._flash_tmr.stop()
                self.hide()
            self.update()

        def _request_update(self, *, force: bool = False) -> None:
            now = time.monotonic()
            if force or (now - self._last_paint_t) >= _REPAINT_MIN_INTERVAL_S:
                self._last_paint_t = now
                self.update()

        def keyPressEvent(self, event) -> None:
            if event.key() == Qt.Key.Key_Escape:
                self.clear_rect()
                self.hide()
                if self._on_cancelled:
                    self._on_cancelled()
                event.accept()
                return
            super().keyPressEvent(event)

        def mousePressEvent(self, event) -> None:
            if self._gesture_click_through:
                event.ignore()
                return
            if event.button() == Qt.MouseButton.RightButton:
                self.clear_rect()
                self.hide()
                if self._on_cancelled:
                    self._on_cancelled()
                event.accept()
                return
            if event.button() == Qt.MouseButton.LeftButton:
                self._start_pt = event.position().toPoint()
                self._anchor_pt = self._start_pt
                self._rect = QRect(self._start_pt, self._start_pt).normalized()
                self._request_update(force=True)
                event.accept()

        def mouseMoveEvent(self, event) -> None:
            if self._gesture_click_through or self._start_pt is None:
                return
            cur = event.position().toPoint()
            self._rect = QRect(self._start_pt, cur).normalized()
            self._request_update(force=False)
            event.accept()

        def mouseReleaseEvent(self, event) -> None:
            if self._gesture_click_through:
                return
            if event.button() == Qt.MouseButton.LeftButton and self._start_pt is not None:
                end_pt = event.position().toPoint()
                s = self._start_pt
                self.clear_rect()
                self.hide()
                if self._on_selected:
                    self._on_selected(float(s.x()), float(s.y()), float(end_pt.x()), float(end_pt.y()))
                event.accept()

        def paintEvent(self, _event) -> None:
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

            has_box = should_draw_box(self._rect.width(), self._rect.height())

            # Subtle post-capture flash fade
            if self._flash_alpha > 0.0 and has_box:
                a = int(round(self._flash_alpha * 220))
                painter.setPen(QPen(QColor(0, 240, 255, a), 3))
                painter.setBrush(QColor(0, 229, 255, int(round(self._flash_alpha * 48))))
                painter.drawRect(self._rect)
                painter.end()
                return

            # Translucent outer dim with clear even-odd cutout inside selected box
            if self._enable_outer_dim:
                if has_box:
                    dim_path = QPainterPath()
                    dim_path.setFillRule(Qt.FillRule.OddEvenFill)
                    dim_path.addRect(QRectF(self.rect()))
                    dim_path.addRect(QRectF(self._rect))
                    painter.fillPath(dim_path, QColor(0, 8, 16, 45))
                elif not self._gesture_click_through:
                    painter.fillRect(self.rect(), QColor(0, 8, 16, 36))

            if not has_box:
                # Tiny crisp anchor crosshair dot while dragging out (< 24x24)
                if self._anchor_pt is not None:
                    ax, ay = self._anchor_pt.x(), self._anchor_pt.y()
                    painter.setPen(QPen(QColor(0, 240, 255, 230), 1.5))
                    painter.drawLine(ax - 7, ay, ax + 7, ay)
                    painter.drawLine(ax, ay - 7, ax, ay + 7)
                    painter.setBrush(QColor(0, 229, 255, 255))
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.drawEllipse(QPoint(ax, ay), 2, 2)
                painter.end()
                return

            r = self._rect
            # Faint inner cyan tint + crisp 2px border
            painter.fillRect(r, QColor(0, 229, 255, 22))
            painter.setPen(QPen(QColor(0, 229, 255, 235), 2))
            painter.drawRect(r)

            # Sharp 14px L-shaped corner brackets (3px thick #00F0FF)
            blen = min(14, r.width() // 3, r.height() // 3)
            painter.setPen(QPen(QColor(0, 240, 255, 255), 3))
            # Top-Left
            painter.drawLine(r.left(), r.top(), r.left() + blen, r.top())
            painter.drawLine(r.left(), r.top(), r.left(), r.top() + blen)
            # Top-Right
            painter.drawLine(r.right(), r.top(), r.right() - blen, r.top())
            painter.drawLine(r.right(), r.top(), r.right(), r.top() + blen)
            # Bottom-Left
            painter.drawLine(r.left(), r.bottom(), r.left() + blen, r.bottom())
            painter.drawLine(r.left(), r.bottom(), r.left(), r.bottom() - blen)
            # Bottom-Right
            painter.drawLine(r.right(), r.bottom(), r.right() - blen, r.bottom())
            painter.drawLine(r.right(), r.bottom(), r.right(), r.bottom() - blen)

            # Compact rounded pill snapped above top-left (flips below when top < 36 px)
            px, py, pw, ph, _ = compute_pill_geometry(
                r.left(), r.top(), r.width(), r.height(), screen_height=self.height()
            )
            pill_rect = QRectF(px, py, pw, ph)
            painter.setPen(QPen(QColor(0, 229, 255, 195), 1))
            painter.setBrush(QColor(2, 13, 24, 228))
            painter.drawRoundedRect(pill_rect, 6, 6)
            painter.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
            painter.setPen(QColor(224, 247, 252))
            painter.drawText(
                pill_rect,
                Qt.AlignmentFlag.AlignCenter,
                format_dimension_pill(r.width(), r.height()),
            )
            painter.end()
else:
    class SelectionOverlay:  # type: ignore[no-redef]
        """Headless stub when PyQt6 is unavailable."""

        def __init__(self, **_kwargs) -> None:
            pass

        def set_gesture_mode(self, _enabled: bool) -> None:
            pass

        def set_anchor(self, *_args) -> None:
            pass

        def set_live_rect(self, *_args) -> None:
            pass

        def clear_rect(self) -> None:
            pass

        def flash_capture_complete(self) -> None:
            pass


__all__ = [
    "MIN_VISIBLE_BOX_PX",
    "PILL_TOP_FLIP_THRESHOLD_PX",
    "SelectionOverlay",
    "compute_pill_geometry",
    "format_dimension_pill",
    "should_draw_box",
]
