"""
tests/test_screen_context.py — Unit tests for intent-triggered active window
context, on-demand JPEG screenshots, TTL caching, Wayland/Win32 fallbacks,
and silent image-drop retry in AIRouter._stream_gemini.
"""
from __future__ import annotations

import base64
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core import gemini
from core.ai_router import AIRouter
from core.screen_context import (
    ACTIVE_WINDOW_SYSTEM_RULE,
    ScreenContextCollector,
    capture_visual_context_bytes,
    enrich_command_with_screen_context,
    needs_visual_screenshot,
    needs_window_context,
)


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


class TestScreenContext(unittest.TestCase):
    def setUp(self) -> None:
        gemini.clear_model_cooldowns()

    def tearDown(self) -> None:
        gemini.clear_model_cooldowns()

    def test_deictic_and_visual_trigger_precision(self) -> None:
        # Standalone non-referential commands stay untouched
        for cmd in ("open Spotify", "volume up", "mute", "pause", "what time is it", "hello", "remember that I prefer dark mode"):
            self.assertFalse(needs_window_context(cmd), f"Unexpected window trigger on: {cmd}")
            self.assertFalse(needs_visual_screenshot(cmd), f"Unexpected visual trigger on: {cmd}")

        # Window/tab deictic references trigger text tag ONLY (no screenshot waste)
        for cmd in ("close that", "close this window", "switch this tab", "minimize that", "what is this tab"):
            self.assertTrue(needs_window_context(cmd), f"Expected window trigger on: {cmd}")
            self.assertFalse(needs_visual_screenshot(cmd), f"Should NOT capture screenshot on: {cmd}")

        # Explicit visual queries trigger BOTH window tag AND screenshot
        for cmd in (
            "what's this error",
            "read this",
            "explain this",
            "what's on my screen",
            "summarize this",
            "what am I looking at",
        ):
            self.assertTrue(needs_window_context(cmd), f"Expected window trigger on: {cmd}")
            self.assertTrue(needs_visual_screenshot(cmd), f"Expected visual trigger on: {cmd}")

    def test_ttl_cache_and_recent_windows_skip_self(self) -> None:
        clock = _FakeClock()
        seq = iter([
            ("Konsole", "yay -Syu"),
            ("BT-7274", "SRS // BT-7274"),
            ("Firefox", "StackOverflow — Python ImportError"),
        ])
        calls = 0

        def probe():
            nonlocal calls
            calls += 1
            return next(seq)

        col = ScreenContextCollector(cache_ttl_s=0.75, probe_fn=probe, clock_fn=clock)
        s1 = col.get_snapshot()
        self.assertEqual(s1.app_name, "Konsole")
        self.assertEqual(calls, 1)

        # Within TTL: no extra probe call
        clock.advance(0.4)
        s1_cached = col.get_snapshot()
        self.assertEqual(s1_cached.app_name, "Konsole")
        self.assertEqual(calls, 1)

        # After TTL: BT-7274 self-window ignored in recent history
        clock.advance(0.5)
        col.get_snapshot()
        clock.advance(1.0)
        s3 = col.get_snapshot()
        self.assertEqual(s3.app_name, "Firefox")
        tag = s3.format_tag()
        self.assertIn("ACTIVE_WINDOW: Firefox", tag)
        self.assertIn("yay -Syu", tag)
        self.assertNotIn("BT-7274", tag)

    def test_enrichment_non_referential_vs_visual_fallback(self) -> None:
        col = ScreenContextCollector(
            cache_ttl_s=0.75,
            probe_fn=lambda: ("Firefox", "StackOverflow"),
        )
        # Non-referential command untouched
        e_plain = enrich_command_with_screen_context(
            "open Spotify",
            collector=col,
            screenshot_fn=lambda: (_ for _ in ()).throw(AssertionError("must not capture")),
        )
        self.assertEqual(e_plain.text, "open Spotify")
        self.assertFalse(e_plain.used_window_context)
        self.assertFalse(e_plain.used_screenshot)

        # Visual query with Wayland/capture unavailable falls back cleanly to [ACTIVE_WINDOW] text only
        e_fb = enrich_command_with_screen_context(
            "what's this error",
            collector=col,
            screenshot_fn=lambda: None,
        )
        self.assertTrue(e_fb.used_window_context)
        self.assertFalse(e_fb.used_screenshot)
        self.assertIn('[ACTIVE_WINDOW: Firefox — "StackOverflow"]', e_fb.text)

        # Visual query with screenshot attaches JPEG bytes
        fake_b64 = base64.b64encode(b"\xff\xd8\xfffakejpeg").decode("ascii")
        fake_ctx = SimpleNamespace(image_b64=fake_b64, image_mime="image/jpeg")
        got = capture_visual_context_bytes(capture_fn=lambda **_kw: fake_ctx)
        self.assertIsNotNone(got)
        self.assertEqual(got[1], "image/jpeg")
        self.assertTrue(got[0].startswith(b"\xff\xd8\xff"))

    def test_stream_gemini_drops_image_and_retries_text_only(self) -> None:
        calls: list[tuple[str, bool]] = []

        class _FakeModels:
            def generate_content_stream(self, *, model, contents, config=None):
                has_img = any(
                    getattr(part, "inline_data", None) is not None
                    for c in contents
                    for part in getattr(c, "parts", [])
                )
                calls.append((model, has_img))
                if has_img:
                    raise RuntimeError("413 Payload Too Large: image token limit exceeded")
                yield SimpleNamespace(text="That looks like a Firefox tab error.", candidates=[])

        class _FakePart:
            @staticmethod
            def from_text(text=""):
                return SimpleNamespace(text=text, inline_data=None)

            @staticmethod
            def from_bytes(data=b"", mime_type="image/jpeg"):
                return SimpleNamespace(text=None, inline_data=SimpleNamespace(data=data, mime_type=mime_type))

        class _FakeContent:
            def __init__(self, role="user", parts=None):
                self.role = role
                self.parts = parts or []

        class _FakeTypes:
            Part = _FakePart
            Content = _FakeContent

            @staticmethod
            def HttpOptions(timeout=10000):
                return SimpleNamespace(timeout=timeout)

            class GenerateContentConfig:
                def __init__(self, **kw):
                    self.__dict__.update(kw)

                def model_copy(self, *, update=None):
                    d = dict(self.__dict__)
                    if update:
                        d.update(update)
                    return _FakeTypes.GenerateContentConfig(**d)

        fake_genai = SimpleNamespace(Client=lambda **_kw: SimpleNamespace(models=_FakeModels()))
        router = AIRouter(config_override={"provider": "gemini", "model": "gemini-helium", "api_key": "k"})
        with mock.patch("core.ai_router.import_google_genai", return_value=(fake_genai, _FakeTypes)):
            events = list(
                router._stream_gemini(
                    {"api_key": "k", "model": "gemini-helium"},
                    [{"role": "user", "content": '[ACTIVE_WINDOW: Firefox — "Error"]\n\nwhat is this error'}],
                    None,
                    [(b"\xff\xd8\xff", "image/jpeg")],
                    ACTIVE_WINDOW_SYSTEM_RULE,
                    256,
                    15.0,
                )
            )
        self.assertEqual(calls, [("gemini-helium", True), ("gemini-helium", False)])
        done = [e for e in events if e.type == "done"][-1]
        self.assertEqual(done.content, "That looks like a Firefox tab error.")


if __name__ == "__main__":
    unittest.main()
