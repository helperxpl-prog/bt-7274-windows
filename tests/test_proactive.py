"""
tests/test_proactive.py — Unit tests for BT-7274's brevity system rule and
ProactiveSpeechScheduler (break, battery, focus nudge, cooldowns, busy guard,
debug-only logging).
"""
from __future__ import annotations

import json
import logging
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.proactive import (
    BREVITY_SYSTEM_RULE,
    PROACTIVE_ENABLED,
    ProactiveSpeechScheduler,
    load_proactive_config,
)


class _FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class TestProactiveSpeech(unittest.TestCase):
    def test_brevity_rule_and_config_override(self) -> None:
        self.assertTrue(PROACTIVE_ENABLED)
        self.assertIn("1–2 crisp sentences", BREVITY_SYSTEM_RULE)
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "api_keys.json"
            p.write_text(json.dumps({"proactive": {"break_interval_s": 1200, "battery_enabled": False}}), encoding="utf-8")
            cfg = load_proactive_config(p)
            self.assertEqual(cfg["break_interval_s"], 1200)
            self.assertFalse(cfg["battery_enabled"])

    def test_busy_or_suppressed_prevents_tts_overlap(self) -> None:
        clock = _FakeClock(0.0)
        delivered = []
        busy = {"v": True}
        sched = ProactiveSpeechScheduler(
            deliver_fn=lambda ev: (delivered.append(ev), True)[1],
            is_busy_fn=lambda: busy["v"],
            battery_probe_fn=lambda: {"percent": 12.0, "power_plugged": False},
            clock_fn=clock,
        )
        clock.advance(4000.0)
        with self.assertLogs("bt7274.proactive", level=logging.DEBUG):
            self.assertIsNone(sched.evaluate_once())
        self.assertEqual(delivered, [])

        # Once idle, low battery fires FIRST and cooldown blocks immediate repeat
        busy["v"] = False
        ev1 = sched.evaluate_once()
        self.assertIsNotNone(ev1)
        self.assertEqual(ev1.kind, "battery_low")
        self.assertEqual(len(delivered), 1)

        # Next tick after 130s: battery is on cooldown, break reminder fires
        clock.advance(130.0)
        ev2 = sched.evaluate_once()
        self.assertIsNotNone(ev2)
        self.assertEqual(ev2.kind, "break")

        # Immediately after: neither battery nor break repeats
        self.assertIsNone(sched.evaluate_once())

    def test_desktop_without_battery_skips_silently_and_disabled_flag(self) -> None:
        clock = _FakeClock(0.0)
        delivered = []
        sched = ProactiveSpeechScheduler(
            deliver_fn=lambda ev: (delivered.append(ev), True)[1],
            battery_probe_fn=lambda: None,
            config={"enabled": True, "break_interval_s": 60.0, "break_cooldown_s": 60.0},
            clock_fn=clock,
        )
        clock.advance(65.0)
        ev = sched.evaluate_once()
        self.assertEqual(ev.kind, "break")

        sched_off = ProactiveSpeechScheduler(
            deliver_fn=lambda ev: (delivered.append(ev), True)[1],
            config={"enabled": False},
            clock_fn=clock,
        )
        clock.advance(9999.0)
        self.assertIsNone(sched_off.evaluate_once())


if __name__ == "__main__":
    unittest.main()
