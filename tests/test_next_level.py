"""
tests/test_next_level.py — Exhaustive mocked tests for BT-7274 Features 1, 3, 4, 6, 7, 8
plus Remote Control removal, one-time startup banner, SHOW BT instant capture, and UI regressions.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.audio.ducking_guard import AudioDuckingGuard, detect_linux_call_active
from core.context.persona_router import PersonaRouter, classify_window_persona
from core.platform_adapter import ActiveWindowInfo
from core.tasks.mission_control import MissionControl, MissionState, MissionStep
from core.tools.arduino_sanity import analyze_sketch
from core.undo.ledger import UndoLedger
from core.vision.point_to_ask import (
    MonitorBounds,
    PointToAskController,
    PointToAskState,
    apply_mirror_and_margin,
    logical_to_physical_rect,
    map_normalized_to_physical,
    normalize_and_clamp_rect,
)


class TestRemoteControlRemoved(unittest.TestCase):
    def test_no_dashboard_server_or_port_8001_or_qr(self) -> None:
        self.assertFalse((ROOT / "dashboard" / "server.py").exists())
        main_src = (ROOT / "main.py").read_text(encoding="utf-8")
        ui_src = (ROOT / "ui.py").read_text(encoding="utf-8")
        self.assertNotIn("DashboardServer", main_src)
        self.assertNotIn("8001", main_src)
        self.assertNotIn("Remote key generated", ui_src)
        self.assertNotIn("RemoteKeyOverlay", ui_src)
        self.assertNotIn("import qrcode", ui_src)
        self.assertNotIn("REMOTE CONTROL", ui_src)


class TestOneTimeStartupBanner(unittest.TestCase):
    def test_emits_neural_link_established_exactly_once(self) -> None:
        import main as bt_main

        logs: list[str] = []

        class _FakeUI:
            def write_log(self, msg: str) -> None:
                logs.append(msg)

        bt_main._reset_startup_banner_for_tests()
        ui = _FakeUI()
        self.assertTrue(bt_main.emit_startup_banner(ui))
        # Simulate 3 subsequent reconnects / reloads
        self.assertFalse(bt_main.emit_startup_banner(ui))
        self.assertFalse(bt_main.emit_startup_banner(ui))
        self.assertFalse(bt_main.emit_startup_banner(ui))
        self.assertEqual(logs, ["SYS: BT-7274 NEURAL LINK ESTABLISHED."])


class TestShowBTAndUIRegressions(unittest.TestCase):
    def test_show_bt_uses_instant_screen_capture_and_busy_states(self) -> None:
        ui_src = (ROOT / "ui.py").read_text(encoding="utf-8")
        self.assertIn("capture_active_screen", ui_src)
        self.assertIn("CAPTURING...", ui_src)
        self.assertIn("ANALYZING...", ui_src)
        self.assertNotIn("warmup_frames=4", ui_src)

    def test_frameless_header_has_start_system_move_and_clean_layout(self) -> None:
        ui_src = (ROOT / "ui.py").read_text(encoding="utf-8")
        self.assertIn("class _DraggableHeader(QWidget):", ui_src)
        self.assertIn("wh.startSystemMove()", ui_src)
        self.assertIn("WM_NCLBUTTONDOWN", ui_src)
        self.assertIn("self.ping_lbl.setMinimumHeight(16)", ui_src)
        self.assertIn("self._sub_lbl.setMinimumWidth(230)", ui_src)


class TestUndoLedger(unittest.TestCase):
    def test_existing_and_new_file_rollback_and_ring_pruning(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            ledger = UndoLedger(base_dir=root / "undo", max_entries=3, max_bytes=1024 * 1024)

            # Existing file rollback
            f1 = root / "config.json"
            f1.write_text('{"v": 1}', encoding="utf-8")
            ledger.record_before_action("file_write", str(f1), allowed_roots=[root])
            f1.write_text('{"v": 2}', encoding="utf-8")
            res1 = ledger.undo_last()
            self.assertTrue(res1.ok)
            self.assertEqual(f1.read_text(encoding="utf-8"), '{"v": 1}')

            # Newly created file removal
            f2 = root / "new.ino"
            ledger.record_before_action("arduino_sketch_write", str(f2), allowed_roots=[root])
            f2.write_text("void setup(){}", encoding="utf-8")
            res2 = ledger.undo_last()
            self.assertTrue(res2.ok)
            self.assertFalse(f2.exists())

            # Ring buffer pruning (max_entries=3)
            for i in range(5):
                fp = root / f"f{i}.txt"
                fp.write_text(f"orig{i}", encoding="utf-8")
                ledger.record_before_action("file_write", str(fp), allowed_roots=[root])
            self.assertEqual(len(ledger.list_recent(limit=10)), 3)

    def test_gaming_mode_relaunch_metadata_skips_denylist(self) -> None:
        launched: list[list[str]] = []
        with tempfile.TemporaryDirectory() as tmpdir:
            fake_exe = Path(tmpdir) / "safe_app.sh"
            fake_exe.write_text("#!/bin/sh\n", encoding="utf-8")
            ledger = UndoLedger(
                base_dir=Path(tmpdir) / "undo",
                popen_fn=lambda cmd, **_kw: launched.append(cmd),
            )
            ledger.record_before_action(
                "gaming_mode_kill",
                "gaming_mode",
                {
                    "processes": [
                        {"name": "safe_app", "exe_path": str(fake_exe), "cmdline": [str(fake_exe), "--bg"]},
                        {"name": "plasmashell", "exe_path": str(fake_exe), "cmdline": ["plasmashell"]},
                    ]
                },
            )
            res = ledger.undo_last()
            self.assertTrue(res.ok)
            self.assertEqual(res.relaunched, ["safe_app"])
            self.assertEqual(len(launched), 1)


class TestPointToAskExhaustive(unittest.TestCase):
    def test_dpi_scaling_and_multimonitor_offsets(self) -> None:
        mon = MonitorBounds(left=1920, top=0, width=1920, height=1080)
        for dpr in (1.0, 1.25, 1.5, 2.0):
            px, py = map_normalized_to_physical(0.5, 0.5, mon, dpr=dpr, flip_x=False, margin=0.0)
            self.assertEqual(px, int(round(1920 + 0.5 * 1920 * dpr)))
            self.assertEqual(py, int(round(0 + 0.5 * 1080 * dpr)))

            lx1, ly1, lx2, ly2 = logical_to_physical_rect(
                1920 + 100, 50, 1920 + 300, 250, dpr=dpr, monitor_left=1920, monitor_top=0
            )
            self.assertEqual(lx2 - lx1, int(round(200 * dpr)))
            self.assertEqual(ly2 - ly1, int(round(200 * dpr)))

    def test_mirror_margin_drag_directions_microbox_and_clamp(self) -> None:
        mx, my = apply_mirror_and_margin(0.2, 0.5, flip_x=True, margin=0.0)
        self.assertAlmostEqual(mx, 0.8, places=4)
        self.assertAlmostEqual(my, 0.5, places=4)

        bounds = MonitorBounds(0, 0, 1000, 800)
        # All 4 drag directions produce identical normalized rect
        for coords in (
            (100, 100, 300, 250),
            (300, 250, 100, 100),
            (100, 250, 300, 100),
            (300, 100, 100, 250),
        ):
            r = normalize_and_clamp_rect(*coords, bounds)
            self.assertIsNotNone(r)
            assert r is not None
            self.assertEqual((r.x, r.y, r.width, r.height), (100, 100, 200, 150))

        # Micro-box rejected
        self.assertIsNone(normalize_and_clamp_rect(100, 100, 110, 110, bounds))
        # Out-of-bounds clamped strictly to monitor
        clamped = normalize_and_clamp_rect(-50, -20, 1200, 900, bounds)
        self.assertIsNotNone(clamped)
        assert clamped is not None
        self.assertEqual((clamped.x, clamped.y, clamped.width, clamped.height), (0, 0, 1000, 800))

    def test_fsm_escape_hand_lost_cooldown_and_idle_passthrough(self) -> None:
        now = {"t": 10.0}
        events: list[str] = []
        good_img = Image.new("RGB", (300, 200), color=(20, 180, 220))

        ctrl = PointToAskController(
            monitor=MonitorBounds(0, 0, 1000, 1000),
            flip_x=False,
            margin=0.0,
            clock_fn=lambda: now["t"],
            overlay_hide_fn=lambda: events.append("hide"),
            overlay_restore_fn=lambda: events.append("restore"),
            mss_grab_fn=lambda _rect: good_img,
            vision_dispatch_fn=lambda ctx, _rect: f"ok:{ctx.source_mode}",
            wayland_override=False,
        )

        # IDLE leaves normal pinch drag completely untouched
        self.assertFalse(ctrl.on_pinch_event(0.2, 0.2, is_pinching=True))
        self.assertEqual(ctrl.state, PointToAskState.IDLE)

        # ARM -> Escape cancels cleanly
        self.assertTrue(ctrl.arm())
        self.assertEqual(ctrl.state, PointToAskState.ARMED)
        self.assertTrue(ctrl.cancel("escape"))
        self.assertEqual(ctrl.state, PointToAskState.IDLE)

        # Hand-lost grace (400ms) holds then cancels
        ctrl.arm()
        ctrl.on_pinch_event(0.1, 0.1, is_pinching=True)
        self.assertEqual(ctrl.state, PointToAskState.ANCHORED)
        self.assertFalse(ctrl.on_hand_lost())
        now["t"] += 0.45
        self.assertTrue(ctrl.on_hand_lost())
        self.assertEqual(ctrl.state, PointToAskState.IDLE)

        # Full capture -> dispatch -> cooldown cycle
        ctrl.arm()
        ctrl.on_pinch_event(0.1, 0.1, is_pinching=True)
        ctrl.on_pinch_event(0.5, 0.5, is_pinching=True)
        ctrl.on_pinch_event(0.5, 0.5, is_pinching=False)
        self.assertEqual(ctrl.state, PointToAskState.COOLDOWN)
        self.assertIn("hide", events)
        self.assertIn("restore", events)
        self.assertFalse(ctrl.arm())  # blocked during cooldown
        now["t"] += 2.0
        self.assertEqual(ctrl.state, PointToAskState.IDLE)

    def test_wayland_blank_fallback_and_restore_on_exception(self) -> None:
        events: list[str] = []
        black_img = Image.new("RGB", (200, 150), color=(0, 0, 0))

        def boom(_rect):
            events.append("boom")
            raise RuntimeError("mss died")

        ctrl = PointToAskController(
            monitor=MonitorBounds(0, 0, 800, 600),
            overlay_hide_fn=lambda: events.append("hide"),
            overlay_restore_fn=lambda: events.append("restore"),
            mss_grab_fn=boom,
            spectacle_grab_fn=lambda _r, _m: black_img,
            wayland_override=True,
        )
        res = ctrl.on_mouse_drag(10, 10, 300, 250)
        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(events, ["hide", "boom", "restore"])
        self.assertEqual(res.context.source_mode, "metadata_fallback")


class TestPersonaRouter(unittest.TestCase):
    def test_classification_and_pin_override(self) -> None:
        self.assertEqual(classify_window_persona("code", "code", "main.py - VS Code"), "code_ide")
        self.assertEqual(classify_window_persona("konsole", "konsole", "bash"), "terminal")
        self.assertEqual(classify_window_persona("steam", "steam", "Euro Truck Simulator 2", is_fullscreen=True), "gaming_fullscreen")
        self.assertEqual(classify_window_persona("firefox", "firefox", "Docs"), "browser_reading")
        self.assertEqual(classify_window_persona("dolphin", "dolphin", "Home"), "default")

        router = PersonaRouter(
            window_fn=lambda: ActiveWindowInfo(title="Titanfall 2", app_name="steam", class_name="steam"),
            fullscreen_fn=lambda: True,
        )
        self.assertFalse(router.should_allow_tts(is_critical_thermal=False))
        self.assertTrue(router.should_allow_tts(is_critical_thermal=True))
        self.assertFalse(router.should_allow_popup(is_critical_thermal=False))

        self.assertTrue(router.pin_persona("code_ide"))
        self.assertEqual(router.get_active_persona().name, "code_ide")
        self.assertTrue(router.should_allow_tts())


class TestAudioDuckingAndCallGuard(unittest.TestCase):
    def test_duck_restore_exception_user_override_and_vesktop_silence(self) -> None:
        vol = {"v": 80}
        guard = AudioDuckingGuard(
            duck_pct=28,
            get_volume_fn=lambda: vol["v"],
            set_volume_fn=lambda nv: (vol.__setitem__("v", nv), True)[1],
            call_detect_fn=lambda: (False, ""),
        )
        with guard.duck_during_speech() as st:
            self.assertTrue(st["ducked"])
            self.assertEqual(vol["v"], 28)
        self.assertTrue(st["restored"])
        self.assertEqual(vol["v"], 80)

        # Restores even if exception occurs inside speech block
        try:
            with guard.duck_during_speech() as st2:
                self.assertEqual(vol["v"], 28)
                raise RuntimeError("tts crashed")
        except RuntimeError:
            pass
        self.assertTrue(st2["restored"])
        self.assertEqual(vol["v"], 80)

        # Skips restore if user changed volume manually mid-speech
        with guard.duck_during_speech() as st3:
            vol["v"] = 60  # manual change (>10 away from 28)
        self.assertTrue(st3["skipped_restore"])
        self.assertEqual(vol["v"], 60)

        # Active vesktop call silences TTS
        active, app = detect_linux_call_active(
            run_fn=lambda cmd: (True, 'Source Output #1\napplication.name = "vesktop"\n')
            if cmd[0] == "pactl"
            else (False, "")
        )
        self.assertTrue(active)
        self.assertEqual(app, "vesktop")

        call_guard = AudioDuckingGuard(
            get_volume_fn=lambda: 80,
            set_volume_fn=lambda _v: True,
            call_detect_fn=lambda: (True, "vesktop"),
        )
        with call_guard.duck_during_speech() as st4:
            self.assertTrue(st4["silenced"])
            self.assertFalse(st4["ducked"])


class TestMissionControl(unittest.TestCase):
    def test_3_step_mission_with_retry_pause_resume_cancel_and_checkpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cp = Path(tmpdir) / "checkpoints.json"
            mc = MissionControl(checkpoint_path=cp, max_step_attempts=3)
            seen = {"s1": 0}

            def executor(step: MissionStep):
                if step.id == "s1":
                    seen["s1"] += 1
                    if seen["s1"] == 1:
                        return False, "", "transient fail"
                    return True, "s1 ok", ""
                return True, f"{step.id} ok", ""

            steps = [
                MissionStep("s1", "Step 1"),
                MissionStep("s2", "Step 2"),
                MissionStep("s3", "Step 3"),
            ]
            m = mc.start_mission("Test Mission", steps, executor)
            self.assertTrue(mc.wait(timeout=3.0))
            self.assertEqual(m.state, MissionState.COMPLETED.value)
            self.assertEqual(steps[0].attempts, 2)
            self.assertIsNotNone(mc.load_checkpoint())

            # Pause / Resume / Cancel path
            gate = threading.Event()
            steps2 = [MissionStep("a", "A"), MissionStep("b", "B")]

            def exec2(step: MissionStep):
                if step.id == "a":
                    mc.pause()
                    gate.set()
                    time.sleep(0.05)
                return True, "ok", ""

            m2 = mc.start_mission("Cancelable", steps2, exec2)
            self.assertTrue(gate.wait(timeout=2.0))
            mc.cancel()
            self.assertTrue(mc.wait(timeout=2.0))
            self.assertEqual(m2.state, MissionState.CANCELLED.value)


class TestArduinoSanityGate(unittest.TestCase):
    def test_all_sanity_rules(self) -> None:
        clean = (
            "const int LED_PIN = 13;\n"
            "void setup() { pinMode(LED_PIN, OUTPUT); }\n"
            "void loop() { digitalWrite(LED_PIN, HIGH); }\n"
        )
        r_clean = analyze_sketch(clean, fqbn="arduino:avr:uno")
        self.assertFalse(r_clean.blocking)
        self.assertEqual(r_clean.errors, [])

        missing_pm = "void setup() {}\nvoid loop() { digitalWrite(7, HIGH); }\n"
        r_pm = analyze_sketch(missing_pm, fqbn="arduino:avr:uno")
        self.assertTrue(r_pm.blocking)
        self.assertTrue(any("pinMode" in e for e in r_pm.errors))

        serial_conflict = (
            "void setup() { Serial.begin(9600); pinMode(D0, OUTPUT); }\n"
            "void loop() { digitalWrite(D0, HIGH); }\n"
        )
        r_ser = analyze_sketch(serial_conflict, fqbn="arduino:avr:uno")
        self.assertTrue(r_ser.blocking)
        self.assertTrue(any("Serial pin conflict" in e for e in r_ser.errors))

        isr_delay = (
            "void myISR() { delay(100); }\n"
            "void setup() { attachInterrupt(0, myISR, RISING); }\n"
            "void loop() {}\n"
        )
        r_isr = analyze_sketch(isr_delay, fqbn="arduino:avr:uno")
        self.assertTrue(r_isr.blocking)
        self.assertTrue(any("ISR" in e for e in r_isr.errors))

        dup_define = "#define LED_PIN 5\n#define RELAY_PIN 5\nvoid setup(){}\nvoid loop(){}\n"
        r_dup = analyze_sketch(dup_define, fqbn="arduino:avr:uno")
        self.assertTrue(any("Duplicate pin assignment" in w for w in r_dup.warnings))

        esp_5v = "// Connect sensor 5V output directly\nvoid setup(){}\nvoid loop(){}\n"
        r_3v3 = analyze_sketch(esp_5v, fqbn="esp32:esp32:esp32")
        self.assertTrue(any("3.3V" in w for w in r_3v3.warnings))


class _LM:
    def __init__(self, x: float, y: float, z: float = 0.0) -> None:
        self.x = float(x)
        self.y = float(y)
        self.z = float(z)


def _transform_lms(lms: list[_LM], *, scale: float = 1.0, angle_deg: float = 0.0, tx: float = 0.5, ty: float = 0.5) -> list[_LM]:
    import math
    rad = math.radians(angle_deg)
    ca, sa = math.cos(rad), math.sin(rad)
    ox, oy = lms[0].x, lms[0].y
    out: list[_LM] = []
    for p in lms:
        rx = (p.x - ox) * scale
        ry = (p.y - oy) * scale
        out.append(_LM(tx + rx * ca - ry * sa, ty + rx * sa + ry * ca))
    return out


def _make_hand_base() -> list[_LM]:
    """21 landmarks in palm-normalized coords centered at wrist (0,0), middle MCP (0, -0.15)."""
    # palm = 0.15
    pts = [(0.0, 0.0)] * 21
    pts[0] = (0.0, 0.0)      # wrist
    pts[1] = (-0.05, -0.04)
    pts[2] = (-0.08, -0.08)
    pts[3] = (-0.09, -0.13)
    pts[4] = (-0.10, -0.17)  # thumb tip
    pts[5] = (-0.05, -0.14)  # index mcp
    pts[6] = (-0.05, -0.20)
    pts[7] = (-0.05, -0.25)
    pts[8] = (-0.05, -0.29)  # index tip
    pts[9] = (0.00, -0.15)   # middle mcp (palm = 0.15)
    pts[10] = (0.00, -0.21)
    pts[11] = (0.00, -0.26)
    pts[12] = (0.00, -0.30)  # middle tip
    pts[13] = (0.05, -0.14)  # ring mcp
    pts[14] = (0.05, -0.20)  # ring pip
    pts[15] = (0.05, -0.25)
    pts[16] = (0.05, -0.29)  # ring tip
    pts[17] = (0.09, -0.12)  # pinky mcp
    pts[18] = (0.09, -0.17)  # pinky pip
    pts[19] = (0.09, -0.21)
    pts[20] = (0.09, -0.24)  # pinky tip
    return [_LM(x + 0.5, y + 0.6) for x, y in pts]


def _make_3finger_pinch_pose() -> list[_LM]:
    lms = _make_hand_base()
    # Pinch 4, 8, 12 forward at (0.48, 0.42) -> dist from wrist (0.5, 0.6) ~ 0.181 / 0.15 = 1.21 >= 1.02
    lms[4] = _LM(0.47, 0.42)
    lms[8] = _LM(0.485, 0.415)
    lms[12] = _LM(0.50, 0.42)
    # Close ring (16) and pinky (20)
    lms[14] = _LM(0.55, 0.42)
    lms[16] = _LM(0.55, 0.48)
    lms[18] = _LM(0.59, 0.45)
    lms[20] = _LM(0.59, 0.50)
    return lms


def _make_1finger_pinch_pose() -> list[_LM]:
    lms = _make_hand_base()
    lms[4] = _LM(0.45, 0.40)
    lms[8] = _LM(0.46, 0.40)
    # Middle, ring, pinky extended
    return lms


def _make_closed_fist_pose() -> list[_LM]:
    lms = _make_hand_base()
    # All tips tucked deep into palm (wrist at 0.5, 0.6; dist/palm < 1.02)
    lms[4] = _LM(0.48, 0.50)
    lms[8] = _LM(0.47, 0.52)
    lms[12] = _LM(0.50, 0.52)
    lms[14] = _LM(0.55, 0.45)
    lms[16] = _LM(0.54, 0.52)
    lms[18] = _LM(0.59, 0.47)
    lms[20] = _LM(0.58, 0.53)
    return lms


def _make_peace_sign_pose() -> list[_LM]:
    lms = _make_hand_base()
    # Index & middle up, ring & pinky closed
    lms[14] = _LM(0.55, 0.42)
    lms[16] = _LM(0.55, 0.49)
    lms[18] = _LM(0.59, 0.45)
    lms[20] = _LM(0.59, 0.51)
    return lms


def _make_4finger_thumb_tucked_pose() -> list[_LM]:
    lms = _make_hand_base()
    # All 4 fingers extended, thumb tucked cleanly near index/middle MCP (0.45..0.50, 0.46)
    lms[3] = _LM(0.45, 0.48)
    lms[4] = _LM(0.47, 0.46)
    return lms


class TestThreeFingerPinchAndArbitration(unittest.TestCase):
    def test_pose_classifier_accepts_3f_and_rejects_other_poses(self) -> None:
        from core.vision.point_to_ask import is_three_finger_pinch

        res_3f = is_three_finger_pinch(_make_3finger_pinch_pose())
        self.assertTrue(res_3f.matched, res_3f)
        self.assertTrue(res_3f.ring_closed)
        self.assertTrue(res_3f.pinky_closed)
        self.assertTrue(res_3f.fist_guard_ok)
        self.assertIsNotNone(res_3f.centroid)

        # Normal 1-finger pinch (middle extended) -> False
        self.assertFalse(is_three_finger_pinch(_make_1finger_pinch_pose()).matched)
        # Closed fist -> rejected by fist guard
        fist = is_three_finger_pinch(_make_closed_fist_pose())
        self.assertFalse(fist.matched)
        self.assertFalse(fist.fist_guard_ok)
        # Open palm -> False
        self.assertFalse(is_three_finger_pinch(_make_hand_base()).matched)
        # Peace sign -> False
        self.assertFalse(is_three_finger_pinch(_make_peace_sign_pose()).matched)

    def test_scale_and_tilt_invariance(self) -> None:
        from core.vision.point_to_ask import is_three_finger_pinch

        base = _make_3finger_pinch_pose()
        for scale in (0.5, 1.0, 2.0):
            for angle in (0.0, 30.0, 60.0):
                transformed = _transform_lms(base, scale=scale, angle_deg=angle, tx=0.5, ty=0.5)
                res = is_three_finger_pinch(transformed)
                self.assertTrue(res.matched, f"Failed for scale={scale}, angle={angle}: {res}")

    def test_debounce_flicker_multihand_handlost_cooldown_and_preemption(self) -> None:
        from core.gesture_tracker import GestureTracker

        now = {"t": 100.0}
        vision_calls: list[object] = []
        good_img = Image.new("RGB", (300, 200), color=(0, 180, 255))
        p3 = _make_3finger_pinch_pose()
        p3_moved = _transform_lms(p3, tx=0.72, ty=0.72)
        p1 = _make_1finger_pinch_pose()
        p_open = _make_hand_base()

        p2a = PointToAskController(
            monitor=MonitorBounds(0, 0, 1000, 1000),
            flip_x=False,
            margin=0.0,
            clock_fn=lambda: now["t"],
            mss_grab_fn=lambda _r: good_img,
            vision_dispatch_fn=lambda ctx, rect: (vision_calls.append(rect), "ok")[1],
            wayland_override=False,
        )

        tracker = GestureTracker(pilot_lock=False, point_to_ask=p2a)
        mouse_ups = {"n": 0}
        tracker._send_mouse_up = lambda: mouse_ups.__setitem__("n", mouse_ups["n"] + 1)
        tracker._is_mouse_down = True
        tracker._is_pinching = True

        # Only 1 frame should NOT enter ANCHORED (enter debounce = 3)
        p2a.on_three_finger_frame(p3, handedness="Left")
        self.assertEqual(p2a.state, PointToAskState.IDLE)
        # 1 bad frame resets enter streak (flicker protection)
        p2a.on_three_finger_frame(p_open, handedness="Left")
        p2a.on_three_finger_frame(p3, handedness="Left")
        p2a.on_three_finger_frame(p3, handedness="Left")
        self.assertEqual(p2a.state, PointToAskState.IDLE)

        # 3 consecutive matching frames via GestureTracker pre-empts active 1-finger mouseDown!
        p2a.on_three_finger_frame(p_open, handedness="Left")
        for _ in range(3):
            tracker._process_hand_landmarks(p3, 640, 480, handedness="Left")
        self.assertEqual(p2a.state, PointToAskState.ANCHORED)
        self.assertGreaterEqual(mouse_ups["n"], 1)
        self.assertFalse(tracker._is_mouse_down)

        # Resize with Left hand
        d_res = p2a.on_three_finger_frame(p3_moved, handedness="Left")
        self.assertEqual(d_res.state, PointToAskState.RESIZING)
        rect_before = d_res.rect
        self.assertIsNotNone(rect_before)

        # Multi-hand lock: Right hand entering mid-drag must NOT jump corner 2
        other = _transform_lms(p3, tx=0.1, ty=0.1)
        d_other = p2a.on_three_finger_frame(other, handedness="Right")
        self.assertEqual(d_other.rect, rect_before)

        # Flicker protection: 2 bad frames do NOT prematurely end drag
        d_f1 = p2a.on_three_finger_frame(p_open, handedness="Left")
        d_f2 = p2a.on_three_finger_frame(p_open, handedness="Left")
        self.assertEqual(d_f1.state, PointToAskState.RESIZING)
        self.assertEqual(d_f2.state, PointToAskState.RESIZING)

        # Release (2 more bad frames = 4 total) triggers capture + 400ms exit cooldown
        p2a.on_three_finger_frame(p_open, handedness="Left")
        p2a.on_three_finger_frame(p_open, handedness="Left")
        self.assertEqual(len(vision_calls), 1)
        self.assertTrue(p2a.is_exit_cooldown_active())

        # During 200ms after release, momentary 1-finger pinch is suppressed (no phantom click!)
        now["t"] += 0.20
        d_cd = p2a.on_three_finger_frame(p1, handedness="Left")
        self.assertTrue(d_cd.suppress_normal)

        # After >400ms AND 1 clean non-pinched frame, normal gestures resume
        now["t"] += 0.30
        d_clean = p2a.on_three_finger_frame(p_open, handedness="Left")
        self.assertFalse(d_clean.suppress_normal)

    def test_hand_lost_grace_and_tiny_box_cancel(self) -> None:
        now = {"t": 50.0}
        vision_calls: list[object] = []
        p3 = _make_3finger_pinch_pose()
        p_open = _make_hand_base()
        p2a = PointToAskController(
            monitor=MonitorBounds(0, 0, 1000, 1000),
            flip_x=False,
            margin=0.0,
            clock_fn=lambda: now["t"],
            vision_dispatch_fn=lambda _c, r: (vision_calls.append(r), "ok")[1],
        )
        for _ in range(3):
            p2a.on_three_finger_frame(p3, handedness="Left")
        self.assertEqual(p2a.state, PointToAskState.ANCHORED)

        # Hand lost for 200ms -> still holding
        self.assertFalse(p2a.on_hand_lost())
        now["t"] += 0.20
        self.assertFalse(p2a.on_hand_lost())
        self.assertEqual(p2a.state, PointToAskState.ANCHORED)

        # Hand lost > 400ms -> cancels cleanly with ZERO Vision calls
        now["t"] += 0.25
        self.assertTrue(p2a.on_hand_lost())
        self.assertEqual(p2a.state, PointToAskState.IDLE)
        self.assertEqual(len(vision_calls), 0)

        # Tiny box release (no movement) -> cancels cleanly with zero Vision calls
        now["t"] += 1.0
        p2a.on_three_finger_frame(p_open, handedness="Left")
        for _ in range(3):
            p2a.on_three_finger_frame(p3, handedness="Left")
        for _ in range(4):
            p2a.on_three_finger_frame(p_open, handedness="Left")
        self.assertEqual(len(vision_calls), 0)

    def test_four_finger_gesture_triggers_alt_tab_not_ctrl_tab(self) -> None:
        from core.gesture_tracker import GestureTracker

        tracker = GestureTracker(pilot_lock=False)
        calls = {"alt_tab": 0, "ctrl_tab": 0}
        tracker._send_alt_tab = lambda: calls.__setitem__("alt_tab", calls["alt_tab"] + 1)
        tracker._send_ctrl_tab = lambda: calls.__setitem__("ctrl_tab", calls["ctrl_tab"] + 1)

        pose = _make_4finger_thumb_tucked_pose()
        with mock.patch("core.gesture_tracker.time.monotonic", side_effect=[10.0, 10.5]):
            tracker._process_hand_landmarks(pose, 640, 480)
            tracker._process_hand_landmarks(pose, 640, 480)

        self.assertEqual(calls["alt_tab"], 1)
        self.assertEqual(calls["ctrl_tab"], 0)


class TestThreeWaySeparationAndOverlay(unittest.TestCase):
    def test_exact_three_way_truth_table(self) -> None:
        from core.gesture_tracker import classify_primary_gesture

        # 1. 3-finger pinch -> ONLY POINT_TO_ASK
        f_p2a = {
            "valid": True,
            "d_ti": 0.25,
            "d_tm": 0.28,
            "d_im": 0.26,
            "index_ext": 1.20,
            "middle_ext": 1.20,
            "ring_closed": True,
            "pinky_closed": True,
            "ring_closed_hold": True,
            "pinky_closed_hold": True,
        }
        self.assertEqual(classify_primary_gesture(f_p2a), "POINT_TO_ASK")

        # 2. Scroll pose -> ONLY SCROLL
        f_scroll = {
            "valid": True,
            "d_ti": 0.95,
            "d_tm": 1.00,
            "d_im": 0.30,
            "index_ext": 1.65,
            "middle_ext": 1.65,
            "ring_closed": True,
            "pinky_closed": True,
            "ring_closed_hold": True,
            "pinky_closed_hold": True,
        }
        self.assertEqual(classify_primary_gesture(f_scroll), "SCROLL")

        # 3. Normal 1-finger pinch -> ONLY NORMAL_SELECT
        f_sel = {
            "valid": True,
            "d_ti": 0.22,
            "d_tm": 0.90,
            "d_im": 0.80,
            "index_ext": 1.15,
            "middle_ext": 1.60,
            "ring_closed": False,
            "pinky_closed": False,
            "ring_closed_hold": False,
            "pinky_closed_hold": False,
        }
        self.assertEqual(classify_primary_gesture(f_sel), "NORMAL_SELECT")

        # 4. Closed fist -> NONE (rejects all 3)
        f_fist = {
            "valid": True,
            "d_ti": 0.20,
            "d_tm": 0.25,
            "d_im": 0.22,
            "index_ext": 0.72,
            "middle_ext": 0.70,
            "ring_closed": True,
            "pinky_closed": True,
            "ring_closed_hold": True,
            "pinky_closed_hold": True,
        }
        self.assertEqual(classify_primary_gesture(f_fist), "NONE")

        # 5. Realistic slightly loose 3-finger pinch -> STILL triggers POINT_TO_ASK
        f_loose = {
            "valid": True,
            "d_ti": 0.48,
            "d_tm": 0.52,
            "d_im": 0.46,
            "index_ext": 0.92,
            "middle_ext": 0.94,
            "ring_closed": True,
            "pinky_closed": True,
            "ring_closed_hold": True,
            "pinky_closed_hold": True,
        }
        self.assertEqual(classify_primary_gesture(f_loose), "POINT_TO_ASK")

        # 6. Exact reject-reason diagnostics
        from core.gesture_tracker import explain_p2a_reject
        f_bad = dict(f_loose, d_tm=0.61, ring_closed=False)
        fails = explain_p2a_reject(f_bad)
        self.assertTrue(any("d_tm=0.61>=0.58" in s for s in fails), fails)
        self.assertIn("ring_closed=False", fails)

    def test_scroll_to_p2a_to_post_release_cooldown(self) -> None:
        from core.gesture_tracker import GestureTracker

        now = {"t": 200.0}
        vision_calls: list[object] = []
        good_img = Image.new("RGB", (300, 200), color=(0, 200, 255))
        p_scroll = _make_peace_sign_pose()
        p3 = _make_3finger_pinch_pose()
        p3_moved = _transform_lms(p3, tx=0.70, ty=0.70)
        p1 = _make_1finger_pinch_pose()
        p_open = _make_hand_base()

        p2a = PointToAskController(
            monitor=MonitorBounds(0, 0, 1000, 1000),
            flip_x=False,
            margin=0.0,
            clock_fn=lambda: now["t"],
            mss_grab_fn=lambda _r: good_img,
            vision_dispatch_fn=lambda _c, r: (vision_calls.append(r), "ok")[1],
            wayland_override=False,
        )
        tracker = GestureTracker(pilot_lock=False, point_to_ask=p2a)
        tracker._prev_scroll_y = 0.55

        # Transition from SCROLL -> POINT_TO_ASK stops scroll immediately
        tracker._process_hand_landmarks(p_scroll, 640, 480, handedness="Left")
        for _ in range(3):
            tracker._process_hand_landmarks(p3, 640, 480, handedness="Left")
        self.assertEqual(p2a.state, PointToAskState.ANCHORED)
        self.assertIsNone(tracker._prev_scroll_y)

        # Drag & release
        tracker._process_hand_landmarks(p3_moved, 640, 480, handedness="Left")
        for _ in range(4):
            tracker._process_hand_landmarks(p_open, 640, 480, handedness="Left")
        self.assertEqual(len(vision_calls), 1)
        self.assertTrue(p2a.is_exit_cooldown_active())

        # Brief NORMAL_SELECT (< 400ms) is blocked during cooldown
        now["t"] += 0.20
        mouse_downs = {"n": 0}
        tracker._start_window_drag = lambda *_a: mouse_downs.__setitem__("n", mouse_downs["n"] + 1)
        tracker._process_hand_landmarks(p1, 640, 480, handedness="Left")
        tracker._process_hand_landmarks(p1, 640, 480, handedness="Left")
        self.assertEqual(mouse_downs["n"], 0)

    def test_selection_overlay_pill_flip_and_microbox_hide(self) -> None:
        from core.vision.selection_overlay import compute_pill_geometry, should_draw_box

        # Near top edge -> flips below
        _x, py, _pw, _ph, placement = compute_pill_geometry(100, 12, 300, 180, screen_height=1080)
        self.assertEqual(placement, "below")
        self.assertGreater(py, 12 + 180)

        # Normal position -> stays above
        _x2, py2, _pw2, _ph2, placement2 = compute_pill_geometry(100, 200, 300, 180, screen_height=1080)
        self.assertEqual(placement2, "above")
        self.assertLess(py2, 200)

        # Micro-box (< 24x24) hidden
        self.assertFalse(should_draw_box(10, 10))
        self.assertFalse(should_draw_box(23, 40))
        self.assertTrue(should_draw_box(24, 24))

    def test_16x9_aspect_ratio_and_live_wiring_checks(self) -> None:
        import math
        from core.gesture_tracker import GestureTracker, classify_primary_gesture, extract_gesture_features
        from core.vision.point_to_ask import compute_hand_features, is_three_finger_pinch

        # Build a real 1280x720 pixel-space 3-finger pinch hand, rotated across 0, 30, 60 deg,
        # then normalize into [0..1] 16:9 MediaPipe coords.
        fw, fh = 1280, 720
        base_sq = _make_3finger_pinch_pose()
        for angle in (0.0, 30.0, 60.0):
            rad = math.radians(angle)
            ca, sa = math.cos(rad), math.sin(rad)
            ox, oy = base_sq[0].x, base_sq[0].y
            lms_16x9 = []
            for p in base_sq:
                # Hand scale in true square pixels = 720px reference
                dx_px = (p.x - ox) * 720.0
                dy_px = (p.y - oy) * 720.0
                rx = dx_px * ca - dy_px * sa
                ry = dx_px * sa + dy_px * ca
                lms_16x9.append(_LM((640.0 + rx) / fw, (360.0 + ry) / fh))

            hf = compute_hand_features(lms_16x9, frame_w=fw, frame_h=fh)
            self.assertTrue(hf.valid)
            res = is_three_finger_pinch(lms_16x9, frame_w=fw, frame_h=fh)
            self.assertTrue(res.matched, f"16:9 rotation {angle} failed: {res}")

            feats = extract_gesture_features(lms_16x9, frame_w=fw, frame_h=fh)
            self.assertEqual(classify_primary_gesture(feats), "POINT_TO_ASK")

        # Confirm main.py --point-to-ask-debug does NOT return early before UI launch
        main_src = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn('if "--point-to-ask" in sys.argv and "--point-to-ask-debug" not in sys.argv:', main_src)

        # Confirm ui.py uses real thread-safe Qt signals for overlay updates (no silent swallow)
        ui_src = (ROOT / "ui.py").read_text(encoding="utf-8")
        self.assertIn("_p2a_state_sig      = pyqtSignal(object, object)", ui_src)
        self.assertIn("BLOCKED_BY=init_error", ui_src)

        # Confirm GestureTracker._process_hand_landmarks genuinely invokes point_to_ask
        called = {"n": 0}
        class _SpyP2A:
            debug = False
            state = PointToAskState.IDLE
            def on_three_finger_frame(self, lms, handedness=None, frame_w=1, frame_h=1):
                called["n"] += 1
                self.assert_res = (frame_w, frame_h)
                from core.vision.point_to_ask import ArbiterDecision
                return ArbiterDecision(False, False, False, PointToAskState.IDLE)

        spy = _SpyP2A()
        tracker = GestureTracker(pilot_lock=False, point_to_ask=spy)
        tracker._process_hand_landmarks(base_sq, frame_width=1280, frame_height=720)
        self.assertEqual(called["n"], 1)
        self.assertEqual(spy.assert_res, (1280, 720))

    def test_point_to_ask_dispatches_screen_crop_never_webcam(self) -> None:
        import base64
        import io

        # Distinct fake webcam frame (solid red) vs fake desktop screenshot (solid cyan)
        _fake_webcam = Image.new("RGB", (320, 240), color=(255, 0, 0))
        fake_desktop_crop = Image.new("RGB", (200, 150), color=(0, 229, 255))
        dispatched: list[tuple[str, bytes | None]] = []

        ctrl = PointToAskController(
            monitor=MonitorBounds(0, 0, 1280, 720),
            flip_x=False,
            margin=0.0,
            mss_grab_fn=lambda _rect: fake_desktop_crop,
            spectacle_grab_fn=lambda _r, _m: None,
            vision_dispatch_fn=lambda ctx, _rect: (
                dispatched.append(
                    (ctx.source_mode, base64.b64decode(ctx.image_b64) if ctx.image_b64 else None)
                ),
                "ok",
            )[1],
            wayland_override=False,
        )
        res = ctrl.on_mouse_drag(100, 100, 300, 250)
        self.assertIsNotNone(res)
        self.assertEqual(len(dispatched), 1)
        src_mode, raw_bytes = dispatched[0]
        self.assertEqual(src_mode, "mss")
        self.assertIsNotNone(raw_bytes)
        assert raw_bytes is not None
        decoded = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
        r, g, b = decoded.getpixel((decoded.width // 2, decoded.height // 2))
        # Must match cyan desktop crop (NOT red webcam frame!)
        self.assertLess(r, 40)
        self.assertGreater(g, 180)
        self.assertGreater(b, 200)

        # If BOTH mss and spectacle fail, ZERO image bytes (never webcam!) are dispatched
        dispatched.clear()
        ctrl_fail = PointToAskController(
            monitor=MonitorBounds(0, 0, 1280, 720),
            flip_x=False,
            margin=0.0,
            mss_grab_fn=lambda _rect: (_ for _ in ()).throw(RuntimeError("mss failed")),
            spectacle_grab_fn=lambda _r, _m: None,
            vision_dispatch_fn=lambda ctx, _rect: (
                dispatched.append((ctx.source_mode, None if not ctx.image_b64 else b"LEAK")),
                "ok",
            )[1],
            wayland_override=True,
        )
        ctrl_fail.on_mouse_drag(100, 100, 300, 250)
        self.assertEqual(dispatched, [("metadata_fallback", None)])

        # Confirm ui.py routes Point-to-Ask through _send_screen_crop_image (source='screen', never 'webcam')
        ui_src = (ROOT / "ui.py").read_text(encoding="utf-8")
        self.assertIn("def _send_screen_crop_image(", ui_src)
        self.assertIn('"source": "screen"', ui_src)


class TestCpuBoost(unittest.TestCase):
    def test_linux_amd_intel_pkexec_windows_macos_and_commands(self) -> None:
        from actions.local_commands import handle_local_command
        from core.qol.cpu_boost import get_cpu_boost_status, set_cpu_boost, toggle_cpu_boost
        from core.tools.schemas import validate_tool_args

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            amd = root / "boost"
            intel = root / "no_turbo"

            # AMD direct read/write/toggle (1=on, 0=off)
            amd.write_text("1\n", encoding="utf-8")
            st = get_cpu_boost_status(platform_override="linux", amd_path=amd, intel_path=intel)
            self.assertTrue(st["ok"])
            self.assertTrue(st["enabled"])
            tog = toggle_cpu_boost("toggle", platform_override="linux", amd_path=amd, intel_path=intel)
            self.assertTrue(tog["ok"])
            self.assertFalse(tog["enabled"])
            self.assertEqual(amd.read_text(encoding="utf-8").strip(), "0")

            # Intel inverted (0=on, 1=off)
            amd.unlink()
            intel.write_text("1\n", encoding="utf-8")
            st_i = get_cpu_boost_status(platform_override="linux", amd_path=amd, intel_path=intel)
            self.assertTrue(st_i["ok"])
            self.assertFalse(st_i["enabled"])
            on_i = set_cpu_boost(True, platform_override="linux", amd_path=amd, intel_path=intel)
            self.assertTrue(on_i["ok"])
            self.assertEqual(intel.read_text(encoding="utf-8").strip(), "0")

            # PermissionError falls back cleanly to pkexec tee (shell=False)
            seen_cmds: list[list[str]] = []
            intel.write_text("1\n", encoding="utf-8")
            with mock.patch.object(Path, "write_text", side_effect=PermissionError("denied")):
                res_pk = set_cpu_boost(
                    True,
                    platform_override="linux",
                    amd_path=amd,
                    intel_path=intel,
                    run_fn=lambda cmd, **kw: (
                        seen_cmds.append(list(cmd)),
                        subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""),
                    )[1],
                )
            self.assertTrue(res_pk["ok"])
            self.assertEqual(res_pk["backend"], "linux_pkexec")
            self.assertTrue(seen_cmds and "pkexec" in seen_cmds[0][0])

        # Windows powercfg query & set
        win_cmds: list[list[str]] = []
        win_out = "Current AC Power Setting Index: 0x00000002\n"
        st_w = get_cpu_boost_status(
            platform_override="win32",
            run_fn=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=win_out, stderr=""),
        )
        self.assertTrue(st_w["ok"])
        self.assertTrue(st_w["enabled"])
        off_w = set_cpu_boost(
            False,
            platform_override="win32",
            run_fn=lambda cmd, **kw: (win_cmds.append(list(cmd)), subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""))[1],
        )
        self.assertTrue(off_w["ok"])
        self.assertEqual(len(win_cmds), 3)

        # macOS graceful soft-fail
        mac_st = toggle_cpu_boost("toggle", platform_override="darwin")
        self.assertFalse(mac_st["ok"])
        self.assertIn("macOS", mac_st["message"])

        # Schema validation
        ok, clean, err = validate_tool_args("toggle_cpu_boost", {"state": "off"})
        self.assertTrue(ok, err)
        self.assertEqual(clean["state"], "off")
        ok_bad, _, _ = validate_tool_args("toggle_cpu_boost", {"state": "invalid"})
        self.assertFalse(ok_bad)

        # Local command matching
        with mock.patch("core.qol.cpu_boost.toggle_cpu_boost", return_value={"ok": True, "message": "CPU Boost turned OFF."}) as m_tog:
            out = handle_local_command("turn off cpu boost")
            self.assertIsNotNone(out)
            m_tog.assert_called_once_with("off")


if __name__ == "__main__":
    unittest.main()
