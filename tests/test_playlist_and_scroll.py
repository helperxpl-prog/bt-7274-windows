"""
tests/test_playlist_and_scroll.py — Regression tests for:
  1. Single-tab playlist/URL cap, dedup cooldown, and explicit SUCCESS return
  2. Scroll-down gesture Y-axis sign, ydotool CLI fix (no TypeError!), and debug logging
"""
from __future__ import annotations

import logging
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import actions.youtube_video as yt
import main
from core.gesture_tracker import GestureTracker


class TestPlaylistTabSpamGuard(unittest.TestCase):
    def setUp(self) -> None:
        yt._RECENT_URLS.clear()
        main._RECENT_TOOL_CALLS.clear()
        main._LAST_TOOL_SIG = ""
        main._LAST_TOOL_TS = 0.0
        main._reset_turn_tool_guard("play a chill playlist")

    def test_youtube_open_url_deduplicates_within_cooldown(self) -> None:
        with mock.patch("webbrowser.open", return_value=True) as mock_open:
            self.assertEqual(yt._open_url("https://www.youtube.com/playlist?list=RD123"), "opened")
            self.assertEqual(yt._open_url("https://www.youtube.com/playlist?list=RD123"), "deduped")
            self.assertEqual(mock_open.call_count, 1)

    def test_mood_mix_returns_explicit_success_and_opens_one_tab(self) -> None:
        fake_mood = SimpleNamespace(
            mood_key="CHILL",
            display_name="Chill",
            confidence=0.85,
            reason="calm voice",
            spoken_announcement="Playing chill mix.",
        )
        fake_mood_mod = SimpleNamespace(
            detect_mood=mock.Mock(return_value=fake_mood),
            MoodResult=SimpleNamespace,
            MOOD_PROFILES={"BALANCED_FALLBACK": {"display_name": "Balanced", "spoken": "Playing balanced.", "queries": ["ambient"]}},
        )
        fake_mixes_mod = SimpleNamespace(
            get_best_youtube_mix=mock.Mock(
                return_value=("https://www.youtube.com/watch?v=abc&list=RDabc", "Chill Mix", True)
            )
        )
        with mock.patch.dict(
            sys.modules,
            {"core.mood_detector": fake_mood_mod, "core.user_mixes": fake_mixes_mod},
        ), mock.patch("webbrowser.open", return_value=True) as mock_open:
            r1 = yt._handle_mood_mix({"query": "chill playlist"})
            r2 = yt._handle_mood_mix({"query": "chill playlist"})
            self.assertIn("SUCCESS: Opened playlist", r1)
            self.assertIn("SUCCESS:", r2)
            self.assertEqual(mock_open.call_count, 1)

    def test_main_tool_guard_blocks_duplicate_and_extra_tabs_per_turn(self) -> None:
        # 1st playlist open allowed
        self.assertIsNone(main._check_tool_guard("youtube_video", {"action": "play_mood_mix", "query": "lofi"}))
        # Consecutive identical call blocked
        b1 = main._check_tool_guard("youtube_video", {"action": "play_mood_mix", "query": "lofi"})
        self.assertIsNotNone(b1)
        self.assertIn("SUCCESS:", b1)
        # Different playlist/tab in same turn blocked by cap=1
        b2 = main._check_tool_guard("youtube_video", {"action": "play", "query": "rock playlist"})
        self.assertIsNotNone(b2)
        self.assertIn("Already opened 1 tab", b2)
        # Explicit multi-tab request lifts the per-turn cap (different URLs still work)
        main._reset_turn_tool_guard("open multiple tabs for coding")
        self.assertIsNone(main._check_tool_guard("browser_tab_control", {"action": "new_tab", "value": "https://a.com"}))
        self.assertIsNone(main._check_tool_guard("browser_tab_control", {"action": "new_tab", "value": "https://b.com"}))


class TestScrollDownGesture(unittest.TestCase):
    def test_ydotool_scroll_down_no_typeerror_and_correct_args(self) -> None:
        tracker = GestureTracker(on_log=lambda _m: None)
        with mock.patch("core.gesture_tracker.sys.platform", "linux"), mock.patch(
            "core.gesture_tracker.subprocess.run",
            return_value=SimpleNamespace(returncode=0, stderr=b""),
        ) as mock_run, self.assertLogs("bt7274.gestures", level=logging.DEBUG) as cm:
            tracker._send_scroll(-1)

        mock_run.assert_called_once()
        cmd = mock_run.call_args[0][0]
        self.assertEqual(cmd, ["ydotool", "mousemove", "-w", "--", "0", "-1"])
        self.assertTrue(any("wheel_y=-1" in line for line in cm.output))

    def test_scroll_down_evaluation_emits_negative_direction(self) -> None:
        tracker = GestureTracker(on_log=lambda _m: None)
        tracker._send_scroll = mock.MagicMock()

        def _peace(curr_y: float):
            pts = [SimpleNamespace(x=0.5, y=0.80, z=0.0) for _ in range(21)]
            pts[0] = SimpleNamespace(x=0.50, y=0.80, z=0.0)
            pts[9] = SimpleNamespace(x=0.50, y=0.60, z=0.0)   # palm = 0.20
            pts[2] = SimpleNamespace(x=0.44, y=0.70, z=0.0)
            pts[3] = SimpleNamespace(x=0.41, y=0.64, z=0.0)
            pts[4] = SimpleNamespace(x=0.35, y=0.55, z=0.0)   # thumb far away
            pts[5] = SimpleNamespace(x=0.48, y=0.60, z=0.0)
            pts[6] = SimpleNamespace(x=0.48, y=curr_y + 0.10, z=0.0)
            pts[8] = SimpleNamespace(x=0.48, y=curr_y, z=0.0)
            pts[10] = SimpleNamespace(x=0.54, y=curr_y + 0.10, z=0.0)
            pts[12] = SimpleNamespace(x=0.54, y=curr_y, z=0.0)
            for mcp, pip, tip, x in ((13, 14, 16, 0.58), (17, 18, 20, 0.62)):
                pts[mcp] = SimpleNamespace(x=x, y=0.62, z=0.0)
                pts[pip] = SimpleNamespace(x=x, y=0.58, z=0.0)
                pts[tip] = SimpleNamespace(x=x, y=0.72, z=0.0)
            return pts

        with self.assertLogs("bt7274.gestures", level=logging.DEBUG) as cm:
            tracker._process_hand_landmarks(_peace(0.30), 640, 640)
            tracker._last_scroll_time = 0.0
            tracker._process_hand_landmarks(_peace(0.36), 640, 640)  # dy = +0.06 > 0.010 => DOWN

        tracker._send_scroll.assert_called_once_with(-1)
        self.assertTrue(any("DOWN(-1)" in line for line in cm.output))


if __name__ == "__main__":
    unittest.main()
