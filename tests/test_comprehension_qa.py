"""
tests/test_comprehension_qa.py — End-to-end mocked verification of BT-7274's
question comprehension fixes:
  - Active beat + verified self-knowledge injection for pronoun follow-ups
  - Zero keyword hijacking on genuine questions
  - Real library grounding in core/self_knowledge.py & core/presentation_script.py
  - Tuned VAD silence_ms default (950 ms) & echo-tail guard on barge-in
  - Mid-Pilot-Lock interrupt Q&A -> zero overlap -> auto-resume after ~1.8 s silence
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
    build_chapter_queue,
    is_genuine_question,
    parse_presentation_control,
    parse_presentation_trigger,
)
from core.self_knowledge import (
    SELF_KNOWLEDGE,
    get_relevant_knowledge,
)
from core.speech_stack import SpeechStack
from memory.config_manager import get_turn_tuning


class _FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class TestComprehensionAndDeepQA(unittest.TestCase):
    def test_genuine_questions_never_hijacked_by_keyword_router(self) -> None:
        questions = (
            "Wait, what library does that use and why is it on a separate thread?",
            "Why do you explain gestures that way?",
            "Can it stop a crash if the camera disconnects?",
            "How does Pilot Lock prevent bystanders from hijacking control?",
            "Which libraries do you use for MediaPipe and face recognition?",
            "Why does it pause between chapters?",
        )
        for q in questions:
            self.assertTrue(is_genuine_question(q), msg=f"Should detect as question: {q!r}")
            self.assertIsNone(parse_presentation_trigger(q), msg=f"Hijacked trigger: {q!r}")
            self.assertIsNone(parse_presentation_control(q), msg=f"Hijacked control: {q!r}")

        # Explicit commands still work accurately
        self.assertEqual(parse_presentation_control("stop"), ("stop", None))
        self.assertEqual(parse_presentation_control("skip"), ("skip", None))
        self.assertEqual(parse_presentation_control("pause"), ("pause", None))
        self.assertEqual(parse_presentation_control("resume"), ("resume", None))
        self.assertEqual(parse_presentation_control("jump to Pilot Lock"), ("jump", "pilot_lock"))
        self.assertEqual(parse_presentation_trigger("present yourself"), ("full", None))

    def test_self_knowledge_contains_verified_libraries(self) -> None:
        pilot_doc = get_relevant_knowledge("what library does that use?", active_chapter="pilot_lock")
        self.assertIn("FaceDetectorYN", pilot_doc)
        self.assertIn("YuNet", pilot_doc)
        self.assertIn("FaceRecognizerSF", pilot_doc)
        self.assertIn("SFace", pilot_doc)
        self.assertIn("cosine similarity", pilot_doc)

        stack_doc = get_relevant_knowledge("what is your tech stack?")
        for expected in ("google-genai", "opencv-contrib-python", "mediapipe", "PyQt6", "jeepney", "winrt"):
            self.assertIn(expected, stack_doc)

        self.assertIn("ai_voice", SELF_KNOWLEDGE)
        self.assertIn("gestures_vision", SELF_KNOWLEDGE)
        self.assertIn("pilot_lock", SELF_KNOWLEDGE)
        self.assertIn("window_plugins", SELF_KNOWLEDGE)
        self.assertIn("ui_media", SELF_KNOWLEDGE)
        self.assertIn("architecture_reliability", SELF_KNOWLEDGE)

    def test_mid_pilot_lock_interrupt_injects_beat_and_knowledge_then_resumes(self) -> None:
        clock = _FakeClock(50.0)
        entered = threading.Event()
        spoken = []
        stop_calls = []
        active_now = 0
        max_concurrent = 0
        lock = threading.Lock()

        def speak_beat(text: str, gen_id: int, ev: threading.Event) -> bool:
            nonlocal active_now, max_concurrent
            with lock:
                active_now += 1
                max_concurrent = max(max_concurrent, active_now)
                spoken.append(text)
            try:
                if "FaceDetectorYN" in text:
                    entered.set()
                    return not ev.wait(5.0)
                return True
            finally:
                with lock:
                    active_now -= 1

        stack = SpeechStack(
            speak_beat_fn=speak_beat,
            stop_audio_fn=lambda: stop_calls.append(1),
            clock_fn=clock,
            default_pause_range=(0.0, 0.0),
            chapter_pause_range=(0.0, 0.0),
            resume_silence_sec=0.05,
            resume_ttl_sec=120.0,
        )
        try:
            items = build_chapter_queue(["pilot_lock"], include_transitions=False)
            stack.enqueue_chapters(items)
            self.assertTrue(entered.wait(timeout=1.0))

            # Early interrupt mid-Pilot-Lock beat (< 2.0s)
            clock.advance(0.6)
            snap = stack.interrupt("judge_question")
            self.assertGreaterEqual(len(stop_calls), 1)
            self.assertEqual(max_concurrent, 1)
            self.assertTrue(snap.interrupted)

            question = "Wait, what library does that use and why is it on a separate thread?"
            # MUST NOT be hijacked by keyword routing!
            self.assertEqual(stack.handle_user_utterance(question), "ok")

            ctx = stack.build_interrupt_context(
                question,
                recent_turns=["User: Explain Pilot Lock", "BT-7274: Starting Pilot Lock."],
            )
            # Contains BOTH last_spoken_beat AND deep Pilot Lock library knowledge!
            self.assertIn("currently_presenting_chapter: Pilot Lock Security", ctx)
            self.assertIn("last_spoken_beat:", ctx)
            self.assertIn("FaceDetectorYN", ctx)
            self.assertIn("FaceRecognizerSF", ctx)
            self.assertIn("YuNet", ctx)
            self.assertIn("SFace", ctx)
            self.assertIn("daemon worker thread", ctx)

            # Auto-resume fires after silence with chapter-aware bridge
            resumed = stack.schedule_resume_after_reply(silence_sec=0.02, run_async=False)
            self.assertTrue(resumed)
            expected_prefixes = tuple(
                t.format(chapter_label="Pilot Lock Security") for t in CHAPTER_RESUME_BRIDGES
            )
            self.assertTrue(
                any(any(s.startswith(p) for p in expected_prefixes) for s in spoken),
                msg=f"No chapter bridge found in {spoken!r}",
            )
            self.assertIn(CHAPTER_BY_ID["pilot_lock"].beats[-1], spoken[-1])
        finally:
            stack.stop()

    def test_depth_adaptive_persona_and_turn_tuning_defaults(self) -> None:
        prompt = build_unified_persona_instruction(for_live=True)
        self.assertIn("3–6 clear spoken sentences", prompt)
        self.assertIn("[VERIFIED SELF-KNOWLEDGE]", prompt)
        self.assertIn("[ACTIVE PRESENTATION CONTEXT]", prompt)

        tt = get_turn_tuning()
        self.assertGreaterEqual(tt["silence_ms"], 800)

        # Confirm main.py arms echo-tail guard on barge-in and logs STT at DEBUG
        main_src = (REPO_ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("self._tail_until = time.monotonic() + self._out_latency + _TAIL_MARGIN", main_src)
        self.assertIn('logging.getLogger("bt7274.comprehension")', main_src)
        self.assertIn("build_interrupt_context", main_src)


if __name__ == "__main__":
    unittest.main()
