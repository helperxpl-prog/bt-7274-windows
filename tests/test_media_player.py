"""Unit and UI verification tests for core.media_controller and MediaPlayerCard."""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.media_controller import (
    MediaController,
    MediaState,
    _ArtworkCache,
    _format_source_app,
    _player_rank,
)


class _DummyBackend:
    def __init__(self, state: MediaState | None = None):
        self.state = state or MediaState()
        self.calls: list[tuple] = []

    def set_art_callback(self, cb):
        self.art_cb = cb

    def get_state(self) -> MediaState:
        return self.state

    def play_pause(self) -> bool:
        self.calls.append(("play_pause",))
        return True

    def next_track(self) -> bool:
        self.calls.append(("next",))
        return True

    def previous_track(self) -> bool:
        self.calls.append(("prev",))
        return True

    def seek(self, position_sec: float) -> bool:
        self.calls.append(("seek", position_sec))
        return True

    def set_volume(self, volume: float) -> bool:
        self.calls.append(("volume", volume))
        return True


class _CrashingBackend:
    def set_art_callback(self, cb):
        raise RuntimeError("boom")

    def get_state(self):
        raise RuntimeError("dbus vanished")

    def play_pause(self):
        raise RuntimeError("no player")

    def next_track(self):
        raise RuntimeError("no player")

    def previous_track(self):
        raise RuntimeError("no player")

    def seek(self, position_sec: float):
        raise RuntimeError("not seekable")

    def set_volume(self, volume: float):
        raise RuntimeError("no mixer")


class TestMediaController(unittest.TestCase):
    def test_format_source_app(self):
        self.assertEqual(_format_source_app("firefox.instance_1_65"), "Firefox")
        self.assertEqual(_format_source_app("spotify"), "Spotify")
        self.assertEqual(_format_source_app("org.mpris.MediaPlayer2.vlc"), "VLC")
        self.assertEqual(_format_source_app("mpv"), "mpv")
        self.assertEqual(_format_source_app("Vesktop"), "Vesktop")
        self.assertEqual(_format_source_app("Microsoft.ZuneMusic_8wekyb3d8bbwe!Microsoft.ZuneMusic"), "ZuneMusic")
        self.assertEqual(_format_source_app("chrome.exe"), "Chrome")

    def test_player_priority_playing_beats_paused_and_richer_metadata_wins(self):
        raw_ff = MediaState(active=True, is_playing=False, title="Song - YouTube", source_app="Firefox")
        pbi = MediaState(
            active=True, is_playing=False, title="Song", artist="Artist",
            source_app="Firefox", art_url="file:///tmp/x.jpg", duration_sec=200.0,
        )
        playing = MediaState(active=True, is_playing=True, title="Active", source_app="Spotify")
        self.assertGreater(_player_rank(pbi), _player_rank(raw_ff))
        self.assertGreater(_player_rank(playing), _player_rank(pbi))

    def test_controller_delegates_and_clamps(self):
        b = _DummyBackend(MediaState(active=True, is_playing=True, title="Test"))
        ctrl = MediaController(backend=b)
        self.assertTrue(ctrl.get_state().active)
        self.assertTrue(ctrl.play_pause())
        self.assertTrue(ctrl.next_track())
        self.assertTrue(ctrl.previous_track())
        self.assertTrue(ctrl.seek(-5.0))
        self.assertTrue(ctrl.set_volume(1.8))
        self.assertTrue(ctrl.set_volume(-0.2))
        self.assertEqual(b.calls, [
            ("play_pause",),
            ("next",),
            ("prev",),
            ("seek", 0.0),
            ("volume", 1.0),
            ("volume", 0.0),
        ])

    def test_crashing_backend_falls_back_cleanly(self):
        ctrl = MediaController(backend=_CrashingBackend())
        ctrl.set_art_loaded_callback(lambda: None)
        st = ctrl.get_state()
        self.assertFalse(st.active)
        self.assertFalse(ctrl.play_pause())
        self.assertFalse(ctrl.next_track())
        self.assertFalse(ctrl.previous_track())
        self.assertFalse(ctrl.seek(10.0))
        self.assertFalse(ctrl.set_volume(0.5))

    def test_artwork_cache_lru_and_file_url(self):
        cache = _ArtworkCache(max_items=2)
        cache.put("k1", b"a")
        cache.put("k2", b"b")
        cache.get("k1")
        cache.put("k3", b"c")
        self.assertIsNotNone(cache.get("k1"))
        self.assertIsNone(cache.get("k2"))
        self.assertIsNotNone(cache.get("k3"))


class TestMediaPlayerUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_old_status_cards_removed_from_ui_source(self):
        src = (ROOT / "ui.py").read_text(encoding="utf-8")
        self.assertNotIn("class StatusStackCard", src)
        self.assertNotIn("self.status_card", src)
        self.assertNotIn('"AI CORE"', src)
        self.assertNotIn('"VOICE / TTS"', src)
        self.assertNotIn('"SUBSYSTEMS"', src)
        self.assertIn("class MediaPlayerCard", src)

    def test_backend_tts_state_intact(self):
        tts_src = (ROOT / "core" / "tts.py").read_text(encoding="utf-8")
        self.assertIn("Voice muted (text-only mode)", tts_src)

    def test_widget_idle_active_live_and_zero_layout_jump(self):
        import ui

        with patch("core.media_controller.get_media_controller", return_value=MediaController(backend=_DummyBackend())):
            card = ui.MediaPlayerCard()
            card.setFixedWidth(180)
            card.show()
            idle_h = card.height()
            self.assertEqual(card._title_lbl.text(), "Nothing playing")
            self.assertTrue(card._idle_hint.isVisible())
            self.assertFalse(card._play_btn.isEnabled())
            self.assertFalse(card._prev_btn.isEnabled())
            self.assertFalse(card._next_btn.isEnabled())
            self.assertEqual(card._pos_lbl.text(), "--:--")
            self.assertEqual(card._dur_lbl.text(), "--:--")

            # Active track with very long title/artist
            long_title = "A Very Long Symphony Track Title That Definitely Exceeds Narrow Width"
            long_artist = "An Extremely Long Collaborative Artist Name Featuring Someone Else"
            card.apply_state(MediaState(
                active=True,
                is_playing=True,
                title=long_title,
                artist=long_artist,
                source_app="Spotify",
                position_sec=84.0,
                duration_sec=225.0,
                can_seek=True,
                can_play_pause=True,
                can_next=True,
                can_previous=True,
                volume=0.75,
            ))
            self.assertEqual(card.height(), idle_h)
            self.assertEqual(card._title_lbl.toolTip(), long_title)
            self.assertEqual(card._artist_lbl.toolTip(), long_artist)
            self.assertFalse(card._idle_hint.isVisible())
            self.assertTrue(card._play_btn.isEnabled())
            self.assertEqual(card._pos_lbl.text(), "1:24")
            self.assertEqual(card._dur_lbl.text(), "3:45")
            self.assertTrue(card._seek_bar._seekable)

            # Local 1s elapsed-time tick while playing
            card._on_local_tick()
            self.assertEqual(card._pos_lbl.text(), "1:25")

            # Non-seekable live stream
            card.apply_state(MediaState(
                active=True,
                is_playing=True,
                title="Lo-Fi Radio",
                artist="Stream",
                source_app="Chrome",
                position_sec=0.0,
                duration_sec=0.0,
                can_seek=False,
                can_play_pause=True,
                can_next=False,
                can_previous=False,
                is_live=True,
            ))
            self.assertEqual(card.height(), idle_h)
            self.assertEqual(card._dur_lbl.text(), "LIVE")
            self.assertFalse(card._seek_bar._seekable)
            self.assertFalse(card._next_btn.isEnabled())
            card.close()


if __name__ == "__main__":
    unittest.main()
