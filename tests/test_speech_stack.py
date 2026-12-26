"""
tests/test_speech_stack.py — Focused mocked verification for BT-7274's
unified persona, thread-safe SpeechStack (interrupt-and-resume), and
ProactiveSpeechScheduler (5-point can_speak_now gate & battery hysteresis).
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.persona_beats import (
    SELF_INTRO_BEATS,
    build_unified_persona_instruction,
    is_cancel_intent,
    is_self_intro_intent,
)
from core.presentation_script import CHAPTER_RESUME_BRIDGES
from core.proactive import ProactiveSpeechScheduler, load_proactive_config
from core.speech_stack import SpeechStack


class _FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class TestPersonaAndSpeechStack(unittest.TestCase):
    def test_unified_persona_instruction_single_source_of_truth(self) -> None:
        live = build_unified_persona_instruction(for_live=True)
        text = build_unified_persona_instruction(for_live=False)
        for p in (live, text):
            self.assertIn("1–2 crisp sentences", p)
            self.assertIn("gemini-helium", p)
            self.assertIn("Pilot Lock", p)
            self.assertIn("palm-normalized single-hand gesture", p.lower())
            self.assertIn("active-window awareness", p.lower())
            for plugin in (
                "vesktop_messenger",
                "window_control",
                "browser_tab_control",
                "media_control",
                "bt_tactical_suite",
            ):
                self.assertIn(plugin, p)
        self.assertNotIn("[TEXT / ROUTER MODE]", live)
        self.assertIn("[TEXT / ROUTER MODE]", text)

    def test_self_intro_intent_detection(self) -> None:
        self.assertTrue(is_self_intro_intent("Introduce yourself"))
        self.assertTrue(is_self_intro_intent("what can you do?"))
        self.assertTrue(is_self_intro_intent("explain how you work"))
        self.assertFalse(is_self_intro_intent("open spotify"))
        self.assertFalse(is_self_intro_intent("set volume to 40"))

    def test_mid_beat_interrupt_cancels_immediately_zero_overlap(self) -> None:
        started_b1 = threading.Event()
        stop_calls = []
        spoken = []
        active_now = 0
        max_concurrent = 0
        cnt_lock = threading.Lock()

        def speak_beat(text: str, gen_id: int, cancel_ev: threading.Event) -> bool:
            nonlocal active_now, max_concurrent
            with cnt_lock:
                active_now += 1
                max_concurrent = max(max_concurrent, active_now)
                spoken.append((gen_id, text))
            try:
                if "beat 1" in text:
                    started_b1.set()
                    return not cancel_ev.wait(5.0)
                return not cancel_ev.is_set()
            finally:
                with cnt_lock:
                    active_now -= 1

        stack = SpeechStack(
            speak_beat_fn=speak_beat,
            stop_audio_fn=lambda: stop_calls.append(1),
            default_pause_range=(0.01, 0.01),
        )
        try:
            gen1 = stack.enqueue_beats(["beat 1", "beat 2", "beat 3"], topic="demo")
            self.assertTrue(started_b1.wait(timeout=1.0))
            self.assertTrue(stack.is_speaking)

            snap = stack.interrupt(reason="user_barge_in")
            self.assertGreater(snap.generation_id, gen1)
            self.assertFalse(snap.speaking)
            self.assertTrue(snap.interrupted)
            self.assertEqual(list(snap.remaining_beats), ["beat 1", "beat 2", "beat 3"])
            self.assertGreaterEqual(len(stop_calls), 1)
            self.assertEqual(max_concurrent, 1)
        finally:
            stack.stop()

    def test_stale_generation_id_ignored(self) -> None:
        release_old = threading.Event()
        old_entered = threading.Event()
        speaking_events = []

        def speak_beat(text: str, gen_id: int, cancel_ev: threading.Event) -> bool:
            if text == "old":
                old_entered.set()
                release_old.wait(timeout=2.0)
                return True
            return True

        stack = SpeechStack(
            speak_beat_fn=speak_beat,
            on_speaking_change_fn=lambda v: speaking_events.append(v),
            default_pause_range=(0.0, 0.0),
        )
        try:
            g1 = stack.enqueue_beats(["old"], topic="t1")
            self.assertTrue(old_entered.wait(timeout=1.0))
            g2 = stack.enqueue_beats(["new"], topic="t2", start_async=False)
            self.assertGreater(g2, g1)
            release_old.set()
            threading.Event().wait(0.05)
            # Old worker must NOT have resurrected t1 or clobbered state
            self.assertEqual(stack.generation_id, g2)
            self.assertEqual(stack.remaining_beats, [])
        finally:
            stack.stop()

    def test_cancel_phrases_clear_remaining_beats(self) -> None:
        # "skip" is now chapter-skip navigation in the chaptered presentation stack
        for phrase in ("stop", "Never mind!", "Drop it", "forget it", "CANCEL", "end presentation", "that's enough"):
            started = threading.Event()
            stack = SpeechStack(
                speak_beat_fn=lambda t, g, ev: (started.set(), not ev.wait(5.0))[1],
                default_pause_range=(0.0, 0.0),
            )
            try:
                stack.enqueue_beats(["b1", "b2"], topic="intro")
                self.assertTrue(started.wait(timeout=1.0))
                stack.interrupt("test")
                self.assertTrue(stack.interrupted)
                self.assertEqual(stack.handle_user_utterance(phrase), "cancelled")
                self.assertFalse(stack.interrupted)
                self.assertEqual(stack.remaining_beats, [])
            finally:
                stack.stop()

    def test_silence_debounce_auto_resumes_with_bridge_phrase(self) -> None:
        spoken = []
        done = threading.Event()

        def speak_beat(text: str, gen_id: int, cancel_ev: threading.Event) -> bool:
            spoken.append(text)
            if text == "b1":
                cancel_ev.wait(0.05)
                return False
            if text == "b3":
                done.set()
            return True

        stack = SpeechStack(
            speak_beat_fn=speak_beat,
            default_pause_range=(0.0, 0.0),
            resume_silence_sec=0.05,
            resume_ttl_sec=90.0,
        )
        try:
            stack.enqueue_beats(["b1", "b2", "b3"], topic="intro", start_async=False)
            stack.interrupt("barge_in")
            # Re-seed remaining beats cleanly simulating interrupted beat 2
            stack._remaining_queue = [  # noqa: SLF001
                ("intro", "Identity and Mission", "b2"),
                ("intro", "Identity and Mission", "b3"),
            ]
            stack._active_chapter_id = "intro"  # noqa: SLF001
            stack._active_chapter_label = "Identity and Mission"  # noqa: SLF001
            stack._interrupted = True  # noqa: SLF001

            resumed = stack.schedule_resume_after_reply(silence_sec=0.05, run_async=False)
            self.assertTrue(resumed)
            self.assertTrue(done.is_set())
            resumed_first = spoken[-2]
            expected_prefixes = tuple(
                t.format(chapter_label="Identity and Mission") for t in CHAPTER_RESUME_BRIDGES
            )
            self.assertTrue(
                any(resumed_first.startswith(p) for p in expected_prefixes),
                msg=f"Missing chapter bridge phrase in {resumed_first!r}",
            )
            self.assertTrue(resumed_first.endswith("b2"))
            self.assertEqual(spoken[-1], "b3")
        finally:
            stack.stop()

    def test_ttl_expiry_drops_stale_beats(self) -> None:
        clock = _FakeClock(100.0)
        spoken = []
        stack = SpeechStack(
            speak_beat_fn=lambda t, g, ev: (spoken.append(t), True)[1],
            clock_fn=clock,
            resume_ttl_sec=90.0,
        )
        try:
            stack.enqueue_beats(["b1", "b2"], topic="intro", start_async=False)
            stack._remaining_queue = [("intro", "Identity and Mission", "b2")]  # noqa: SLF001
            stack._interrupted = True  # noqa: SLF001
            stack._interrupted_at = clock()  # noqa: SLF001
            clock.advance(95.0)

            resumed = stack.schedule_resume_after_reply(silence_sec=0.0, run_async=False)
            self.assertFalse(resumed)
            self.assertEqual(stack.remaining_beats, [])
            self.assertFalse(stack.interrupted)
        finally:
            stack.stop()

    def test_nested_interruption_preserves_order_without_duplication(self) -> None:
        started = threading.Event()
        stack = SpeechStack(
            speak_beat_fn=lambda t, g, ev: (started.set(), not ev.wait(5.0))[1],
            default_pause_range=(0.0, 0.0),
        )
        try:
            stack.enqueue_beats(list(SELF_INTRO_BEATS[:3]), topic="self_intro")
            self.assertTrue(started.wait(timeout=1.0))
            s1 = stack.interrupt("first")
            s2 = stack.interrupt("second")
            self.assertGreater(s2.generation_id, s1.generation_id)
            self.assertEqual(list(s2.remaining_beats), list(SELF_INTRO_BEATS[:3]))
        finally:
            stack.stop()

    def test_can_speak_now_all_five_guards(self) -> None:
        clock = _FakeClock(0.0)
        busy = {"v": False}
        allow_tts = {"v": True}
        vad = {"v": False}
        stack = SpeechStack(clock_fn=clock)
        try:
            sched = ProactiveSpeechScheduler(
                deliver_fn=lambda ev: True,
                is_busy_fn=lambda: busy["v"],
                allow_tts_fn=lambda: allow_tts["v"],
                speech_stack=stack,
                vad_active_fn=lambda: vad["v"],
                clock_fn=clock,
            )
            # Quiet window not elapsed yet (<5s)
            clock.advance(2.0)
            self.assertFalse(sched.can_speak_now())

            # Quiet window elapsed (>=5s)
            clock.advance(4.0)
            self.assertTrue(sched.can_speak_now())

            # 1. speech_stack.is_speaking blocks
            stack.set_external_speaking(True)
            self.assertFalse(sched.can_speak_now())
            stack.set_external_speaking(False)

            # 2. assistant busy blocks
            busy["v"] = True
            self.assertFalse(sched.can_speak_now())
            busy["v"] = False

            # 3. vad_active blocks
            vad["v"] = True
            self.assertFalse(sched.can_speak_now())
            vad["v"] = False

            # 4. muted / DND blocks
            allow_tts["v"] = False
            self.assertFalse(sched.can_speak_now())
            allow_tts["v"] = True

            # 5. per-trigger cooldown blocks
            sched._last_fired["break"] = clock()  # noqa: SLF001
            self.assertFalse(sched.can_speak_now(kind="break"))
            self.assertTrue(sched.can_speak_now(kind="battery_low"))
        finally:
            stack.stop()

    def test_battery_warns_once_per_discharge_cycle_and_resets_on_plugin(self) -> None:
        clock = _FakeClock(0.0)
        bat = {"percent": 18.0, "power_plugged": False}
        delivered = []
        sched = ProactiveSpeechScheduler(
            deliver_fn=lambda ev: (delivered.append(ev.kind), True)[1],
            battery_probe_fn=lambda: dict(bat),
            config={
                "enabled": True,
                "break_enabled": False,
                "focus_nudge_enabled": False,
                "battery_warn_percent": 20,
                "battery_check_interval_s": 10.0,
                "battery_cooldown_s": 10.0,
            },
            clock_fn=clock,
        )
        clock.advance(20.0)
        ev1 = sched.evaluate_once()
        self.assertIsNotNone(ev1)
        self.assertEqual(ev1.kind, "battery_low")

        # Still unplugged well past cooldown -> MUST NOT warn again this cycle
        clock.advance(500.0)
        self.assertIsNone(sched.evaluate_once())

        # Plug back in -> resets discharge-cycle warning flag
        bat["power_plugged"] = True
        clock.advance(20.0)
        self.assertIsNone(sched.evaluate_once())

        # Unplug again below threshold -> warns once for the new cycle
        bat["power_plugged"] = False
        clock.advance(20.0)
        ev2 = sched.evaluate_once()
        self.assertIsNotNone(ev2)
        self.assertEqual(ev2.kind, "battery_low")
        self.assertEqual(delivered, ["battery_low", "battery_low"])

    def test_flat_config_keys_backward_compatible(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "api_keys.json"
            p.write_text(
                json.dumps({
                    "proactive_enabled": False,
                    "break_reminder_minutes": 45,
                    "battery_warn_percent": 15,
                    "resume_silence_sec": 2.0,
                    "resume_ttl_sec": 120.0,
                }),
                encoding="utf-8",
            )
            cfg = load_proactive_config(p)
            self.assertFalse(cfg["enabled"])
            self.assertEqual(cfg["break_reminder_minutes"], 45.0)
            self.assertEqual(cfg["break_interval_s"], 2700.0)
            self.assertEqual(cfg["battery_warn_percent"], 15.0)
            self.assertEqual(cfg["resume_silence_sec"], 2.0)
            self.assertEqual(cfg["resume_ttl_sec"], 120.0)

    def test_main_wires_speech_stack_and_unified_persona(self) -> None:
        src = (REPO_ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("from core.speech_stack import SpeechStack", src)
        self.assertIn("build_unified_persona_instruction", src)
        self.assertIn('getattr(sc, "interrupted", False)', src)
        self.assertIn('interrupt(reason="live_barge_in")', src)
        self.assertIn("build_chapter_queue", src)
        self.assertIn("parse_presentation_trigger", src)


if __name__ == "__main__":
    unittest.main()
