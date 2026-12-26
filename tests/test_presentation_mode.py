"""
tests/test_presentation_mode.py — Comprehensive simulation tests for BT-7274's
chaptered live self-presentation, smart early/late beat re-queueing, voice
navigation controls, chapter-aware auto-resume, and proactive silence gate.
"""
from __future__ import annotations

import sys
import threading
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.persona_beats import build_unified_persona_instruction
from core.presentation_script import (
    CHAPTER_BY_ID,
    CHAPTER_RESUME_BRIDGES,
    PRESENTATION_CHAPTERS,
    QUICK_PITCH_BEATS,
    build_chapter_queue,
    build_quick_pitch_queue,
    parse_presentation_control,
    parse_presentation_trigger,
)
from core.proactive import ProactiveSpeechScheduler
from core.speech_stack import SpeechStack


class _FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class TestLivePresentationSystem(unittest.TestCase):
    def test_script_chapters_grounded_and_markdown_free(self) -> None:
        ids = [c.chapter_id for c in PRESENTATION_CHAPTERS]
        self.assertEqual(
            ids,
            [
                "intro",
                "ai_voice_brain",
                "gestures_vision",
                "pilot_lock",
                "context_plugins",
                "architecture_closing",
            ],
        )
        for ch in PRESENTATION_CHAPTERS:
            self.assertGreaterEqual(len(ch.beats), 2)
            self.assertLessEqual(len(ch.beats), 4)
            for b in ch.beats:
                self.assertNotIn("`", b)
                self.assertNotIn("**", b)
                self.assertNotIn("- ", b)
        self.assertGreaterEqual(len(QUICK_PITCH_BEATS), 3)
        self.assertLessEqual(len(QUICK_PITCH_BEATS), 4)

    def test_persona_spoken_first_and_qa_rules(self) -> None:
        for mode in (True, False):
            prompt = build_unified_persona_instruction(for_live=mode)
            self.assertIn("SPOKEN-FIRST", prompt)
            self.assertIn("markdown symbols", prompt)
            self.assertIn("Good question—", prompt)
            self.assertIn("3–6 sentence technical answer", prompt)
            self.assertIn("Never invent benchmarks", prompt)

    def test_presentation_trigger_and_control_parsers(self) -> None:
        self.assertEqual(parse_presentation_trigger("present yourself"), ("full", None))
        self.assertEqual(parse_presentation_trigger("walk us through everything"), ("full", None))
        self.assertEqual(parse_presentation_trigger("explain every part of your app"), ("full", None))
        self.assertEqual(parse_presentation_trigger("introduce yourself"), ("quick", None))
        self.assertEqual(parse_presentation_trigger("quick intro"), ("quick", None))
        self.assertEqual(parse_presentation_trigger("explain Pilot Lock in detail"), ("chapter", "pilot_lock"))
        self.assertEqual(parse_presentation_trigger("present your gesture system"), ("chapter", "gestures_vision"))
        self.assertEqual(parse_presentation_trigger("walk through your plugins"), ("chapter", "context_plugins"))
        self.assertEqual(parse_presentation_trigger("explain your AI architecture"), ("chapter", "ai_voice_brain"))
        self.assertIsNone(parse_presentation_trigger("open Spotify"))

        self.assertEqual(parse_presentation_control("end presentation"), ("stop", None))
        self.assertEqual(parse_presentation_control("that's enough"), ("stop", None))
        self.assertEqual(parse_presentation_control("next section"), ("skip", None))
        self.assertEqual(parse_presentation_control("hold on"), ("pause", None))
        self.assertEqual(parse_presentation_control("continue"), ("resume", None))
        self.assertEqual(parse_presentation_control("repeat that"), ("repeat", None))
        self.assertEqual(parse_presentation_control("jump to Pilot Lock"), ("jump", "pilot_lock"))
        self.assertEqual(parse_presentation_control("skip to gestures"), ("jump", "gestures_vision"))
        self.assertEqual(parse_presentation_control("talk about plugins"), ("jump", "context_plugins"))

    def test_full_multi_chapter_presentation_runs_without_reprompt(self) -> None:
        spoken = []
        queue = build_chapter_queue()
        stack = SpeechStack(
            speak_beat_fn=lambda text, g, ev: (spoken.append(text), not ev.is_set())[1],
            default_pause_range=(0.0, 0.0),
            chapter_pause_range=(0.0, 0.0),
        )
        try:
            stack.enqueue_chapters(queue, start_async=False)
            self.assertEqual(len(spoken), len(queue))
            self.assertFalse(stack.is_speaking)
            self.assertFalse(stack.has_pending_presentation())
        finally:
            stack.stop()

    def test_early_vs_late_beat_interrupt_requeue(self) -> None:
        # Early interrupt (< 2.0s / < 40%) re-queues the cut-off beat
        clock_early = _FakeClock(10.0)
        entered_early = threading.Event()
        s_early = SpeechStack(
            speak_beat_fn=lambda t, g, ev: (entered_early.set(), not ev.wait(5.0))[1],
            clock_fn=clock_early,
            default_pause_range=(0.0, 0.0),
        )
        try:
            s_early.enqueue_chapters(
                [("pilot_lock", "Pilot Lock Security", "First beat."), ("pilot_lock", "Pilot Lock Security", "Second beat.")],
            )
            self.assertTrue(entered_early.wait(timeout=1.0))
            clock_early.advance(0.8)  # early (< 2.0s)
            snap_e = s_early.interrupt("early_q")
            self.assertEqual(list(snap_e.remaining_beats), ["First beat.", "Second beat."])
        finally:
            s_early.stop()

        # Late interrupt (>= 2.0s AND >= 40%) advances past the beat
        clock_late = _FakeClock(10.0)
        entered_late = threading.Event()
        s_late = SpeechStack(
            speak_beat_fn=lambda t, g, ev: (entered_late.set(), not ev.wait(5.0))[1],
            clock_fn=clock_late,
            default_pause_range=(0.0, 0.0),
        )
        try:
            short_beat = "Short beat one here."  # 4 words -> est 1.54s
            s_late.enqueue_chapters(
                [("pilot_lock", "Pilot Lock Security", short_beat), ("pilot_lock", "Pilot Lock Security", "Second beat.")],
            )
            self.assertTrue(entered_late.wait(timeout=1.0))
            clock_late.advance(2.5)  # late (>= 2.0s and > 40%)
            snap_l = s_late.interrupt("late_q")
            self.assertEqual(list(snap_l.remaining_beats), ["Second beat."])
        finally:
            s_late.stop()

    def test_skip_pause_resume_repeat_jump_and_stop_controls(self) -> None:
        clock = _FakeClock(100.0)
        spoken = []
        entered = threading.Event()

        def speaker(text: str, g: int, ev: threading.Event) -> bool:
            spoken.append(text)
            entered.set()
            return not ev.wait(0.05)

        stack = SpeechStack(
            speak_beat_fn=speaker,
            clock_fn=clock,
            default_pause_range=(0.0, 0.0),
            chapter_pause_range=(0.0, 0.0),
            resume_ttl_sec=120.0,
        )
        try:
            items = [
                ("intro", "Identity and Mission", "Intro beat one."),
                ("intro", "Identity and Mission", "Intro beat two."),
                ("pilot_lock", "Pilot Lock Security", "Pilot beat one."),
                ("context_plugins", "Active-Window Awareness and Plugins", "Plugins beat one."),
            ]
            stack.enqueue_chapters(items)
            self.assertTrue(entered.wait(timeout=1.0))

            # Pause suspends TTL expiry
            self.assertEqual(stack.handle_user_utterance("hold on"), "paused")
            self.assertTrue(stack.paused)
            clock.advance(600.0)
            self.assertFalse(stack.check_and_expire_ttl())

            # Resume picks up with chapter-aware bridge
            self.assertEqual(stack.handle_user_utterance("continue", start_async=False), "resumed")
            self.assertFalse(stack.paused)
            self.assertTrue(
                any(
                    any(tmpl.format(chapter_label="Identity and Mission") in s for tmpl in CHAPTER_RESUME_BRIDGES)
                    for s in spoken
                )
            )

            # Skip drops remaining beats of active chapter and starts next chapter
            entered.clear()
            stack.enqueue_chapters(items)
            self.assertTrue(entered.wait(timeout=1.0))
            self.assertEqual(stack.handle_user_utterance("skip", start_async=False), "skipped")
            self.assertEqual(stack.active_chapter_id, "context_plugins")

            # Repeat replays last interrupted beat
            entered.clear()
            stack.enqueue_chapters(items)
            self.assertTrue(entered.wait(timeout=1.0))
            stack.interrupt("q")
            self.assertEqual(stack.handle_user_utterance("repeat that", start_async=False), "repeated")
            self.assertEqual(spoken[-1], "Plugins beat one.")

            # Jump reorders directly to requested chapter
            self.assertEqual(stack.handle_user_utterance("jump to Pilot Lock", start_async=False), "jumped")
            self.assertIn(CHAPTER_BY_ID["pilot_lock"].beats[0], " ".join(spoken))

            # Stop clears everything
            stack.enqueue_chapters(items)
            self.assertEqual(stack.handle_user_utterance("end presentation"), "cancelled")
            self.assertFalse(stack.has_pending_presentation())
        finally:
            stack.stop()

    def test_chapter_aware_auto_resume_and_proactive_silence_gate(self) -> None:
        clock = _FakeClock(0.0)
        spoken = []
        entered = threading.Event()
        stack = SpeechStack(
            speak_beat_fn=lambda t, g, ev: (spoken.append(t), entered.set(), True)[2],
            clock_fn=clock,
            resume_silence_sec=0.05,
            resume_ttl_sec=120.0,
            default_pause_range=(0.0, 0.0),
            chapter_pause_range=(0.0, 0.0),
        )
        sched = ProactiveSpeechScheduler(
            deliver_fn=lambda ev: True,
            speech_stack=stack,
            clock_fn=clock,
        )
        try:
            # Queue and pause presentation -> proactive MUST stay silent!
            stack._remaining_queue = [  # noqa: SLF001
                ("pilot_lock", "Pilot Lock Security", "Offline face verification."),
            ]
            stack._active_chapter_id = "pilot_lock"  # noqa: SLF001
            stack._active_chapter_label = "Pilot Lock Security"  # noqa: SLF001
            stack._interrupted = True  # noqa: SLF001
            stack._interrupted_at = clock()  # noqa: SLF001
            clock.advance(20.0)
            self.assertTrue(stack.has_pending_presentation())
            self.assertFalse(sched.can_speak_now())

            # Auto-resume after silence fires with chapter-aware bridge phrase
            resumed = stack.schedule_resume_after_reply(silence_sec=0.02, run_async=False)
            self.assertTrue(resumed)
            expected_prefixes = tuple(
                tmpl.format(chapter_label="Pilot Lock Security") for tmpl in CHAPTER_RESUME_BRIDGES
            )
            self.assertTrue(
                any(spoken[-1].startswith(p) for p in expected_prefixes),
                msg=f"Expected chapter bridge in {spoken[-1]!r}",
            )
            self.assertTrue(spoken[-1].endswith("Offline face verification."))

            # Once presentation finishes and quiet window passes -> proactive allowed again
            self.assertFalse(stack.has_pending_presentation())
            clock.advance(10.0)
            self.assertTrue(sched.can_speak_now())
        finally:
            stack.stop()


if __name__ == "__main__":
    unittest.main()
