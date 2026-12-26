"""
tests/test_gesture_hardening.py — Unit tests for hardened single-hand gesture
FSM, centralized GESTURE_CONFIG thresholds, 3 px grab deadzone, fail-safe
release, and atomic [GESTURE_STATE] AI bridge.
"""
from __future__ import annotations

import logging
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.gesture_tracker import (
    GESTURE_CONFIG,
    GestureTracker,
    format_gesture_state_tag,
    get_gesture_state_snapshot,
    update_gesture_state,
)


def _make_hand(*, pinch_gap: float = 0.02, palm: float = 0.15, curl_others: bool = False):
    """Build 21 normalized MediaPipe landmarks on a 1:1 coordinate frame."""
    pts = [SimpleNamespace(x=0.5, y=0.7, z=0.0) for _ in range(21)]
    pts[0] = SimpleNamespace(x=0.5, y=0.80, z=0.0)      # wrist
    pts[9] = SimpleNamespace(x=0.5, y=0.80 - palm, z=0.0)  # middle_mcp
    # Thumb
    pts[2] = SimpleNamespace(x=0.45, y=0.72, z=0.0)
    pts[3] = SimpleNamespace(x=0.43, y=0.66, z=0.0)
    pts[4] = SimpleNamespace(x=0.46, y=0.62, z=0.0)
    # Index tip positioned pinch_gap away from thumb tip
    pts[5] = SimpleNamespace(x=0.46, y=0.66, z=0.0)
    pts[6] = SimpleNamespace(x=0.46, y=0.60, z=0.0)
    pts[8] = SimpleNamespace(x=0.46 + pinch_gap, y=0.62, z=0.0)
    # Middle, Ring, Pinky
    if curl_others:
        for mcp, pip, tip, x in ((9, 10, 12, 0.50), (13, 14, 16, 0.55), (17, 18, 20, 0.60)):
            pts[mcp] = SimpleNamespace(x=x, y=0.66, z=0.0)
            pts[pip] = SimpleNamespace(x=x, y=0.60, z=0.0)
            pts[tip] = SimpleNamespace(x=x, y=0.72, z=0.0)
    else:
        for mcp, pip, tip, x in ((9, 10, 12, 0.53), (13, 14, 16, 0.58), (17, 18, 20, 0.63)):
            pts[mcp] = SimpleNamespace(x=x, y=0.66, z=0.0)
            pts[pip] = SimpleNamespace(x=x, y=0.58, z=0.0)
            pts[tip] = SimpleNamespace(x=x, y=0.46, z=0.0)
    return pts


class TestGestureHardening(unittest.TestCase):
    def setUp(self) -> None:
        self.tracker = GestureTracker(on_log=lambda _m: None)
        self.tracker._screen_w = 1000
        self.tracker._screen_h = 1000
        self.tracker._send_mouse_down = mock.MagicMock()
        self.tracker._send_mouse_up = mock.MagicMock()
        self.tracker._start_window_drag = mock.MagicMock()
        self.tracker._send_relative_move = mock.MagicMock()
        self.tracker._send_show_desktop = mock.MagicMock()
        update_gesture_state("IDLE", hand_visible=False, pinch_ratio=0.0, cursor_xy=[0.0, 0.0])

    def test_centralized_config_thresholds(self) -> None:
        self.assertEqual(GESTURE_CONFIG["pinch_enter_ratio"], 0.30)
        self.assertEqual(GESTURE_CONFIG["pinch_exit_ratio"], 0.44)
        self.assertEqual(GESTURE_CONFIG["pinch_enter_frames"], 3)
        self.assertEqual(GESTURE_CONFIG["pinch_exit_frames"], 3)
        self.assertEqual(GESTURE_CONFIG["pinch_drop_grace_frames"], 2)
        self.assertEqual(GESTURE_CONFIG["global_gesture_frames"], 8)
        self.assertEqual(GESTURE_CONFIG["global_gesture_cooldown_s"], 0.60)
        self.assertEqual(GESTURE_CONFIG["cursor_ema_alpha"], 0.32)
        self.assertEqual(GESTURE_CONFIG["pinch_drag_deadzone_px"], 3.0)

    def test_pinch_hysteresis_3frame_debounce_and_failsafe_release(self) -> None:
        # 2 frames pinching (<0.30) must NOT enter yet
        pinch_hand = _make_hand(pinch_gap=0.02, palm=0.15)  # ratio ~0.133
        self.tracker._process_hand_landmarks(pinch_hand, 640, 640)
        self.tracker._process_hand_landmarks(pinch_hand, 640, 640)
        self.assertFalse(self.tracker._is_pinching)

        # 3rd consecutive frame enters PINCH_HOLD and locks out Show Desktop
        self.tracker._process_hand_landmarks(pinch_hand, 640, 640)
        self.assertTrue(self.tracker._is_pinching)
        self.assertTrue(self.tracker._is_mouse_down)
        self.tracker._start_window_drag.assert_called_once()
        self.tracker._send_show_desktop.assert_not_called()

        snap = get_gesture_state_snapshot()
        self.assertEqual(snap["gesture"], "PINCH_HOLD")
        self.assertTrue(snap["hand_visible"])
        self.assertIn("state=PINCH_HOLD", format_gesture_state_tag())

        # Flicker inside hysteresis band (ratio ~0.37) keeps PINCH_HOLD latched!
        mid_hand = _make_hand(pinch_gap=0.056, palm=0.15)
        for _ in range(5):
            self.tracker._process_hand_landmarks(mid_hand, 640, 640)
        self.assertTrue(self.tracker._is_pinching)

        # Hand-lost fail-safe immediately releases left mouse button & resets to IDLE
        self.tracker._on_no_hand()
        self.assertFalse(self.tracker._is_pinching)
        self.assertFalse(self.tracker._is_mouse_down)
        self.assertEqual(get_gesture_state_snapshot()["gesture"], "IDLE")
        self.assertFalse(get_gesture_state_snapshot()["hand_visible"])

    def test_tiny_palm_size_skipped_safely(self) -> None:
        tiny = _make_hand(pinch_gap=0.0, palm=1e-5)
        self.tracker._process_hand_landmarks(tiny, 640, 640)
        self.assertFalse(self.tracker._is_pinching)

    def test_pinch_drag_3px_deadzone(self) -> None:
        # First call sets anchor origin (500, 500)
        self.tracker._update_window_drag(1.0, 0.500, 0.500)
        self.tracker._send_relative_move.assert_not_called()
        # 1.4 px move is inside 3 px deadzone -> ignored!
        self.tracker._update_window_drag(1.03, 0.501, 0.501)
        self.assertFalse(self.tracker._pinch_drag_armed)
        # 5 px move arms dragging cleanly
        self.tracker._update_window_drag(1.06, 0.505, 0.500)
        self.assertTrue(self.tracker._pinch_drag_armed)

    def test_gesture_state_bridge_freshness_and_debug_only(self) -> None:
        with self.assertLogs("bt7274.gestures", level=logging.DEBUG) as cm:
            update_gesture_state("CURSOR", hand_visible=True, pinch_ratio=0.65, cursor_xy=[0.2, 0.4])
        self.assertTrue(any("CURSOR" in line for line in cm.output))
        self.assertEqual(format_gesture_state_tag(1.0), "[GESTURE_STATE: hand=visible, state=CURSOR]")

        # Stale snapshot (> 1.0s old) emits empty string
        with mock.patch("core.gesture_tracker.time.time", return_value=time.time() + 5.0):
            self.assertEqual(format_gesture_state_tag(1.0), "")


if __name__ == "__main__":
    unittest.main()
