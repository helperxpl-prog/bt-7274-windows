"""
tests/test_upgrades_dry_run.py — Fully mocked dry-run unit & integration tests
for BT-7274 upgrades (no hardware flashing, no real screenshots leaked, no real process kills).
"""
from __future__ import annotations

import base64
import io
import os
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.qol.clipboard_copilot import (
    MAX_CLIPBOARD_CHARS,
    ClipboardCopilot,
    classify_clipboard,
    truncate_clipboard,
    wayland_shortcut_hint,
)
from core.qol.gaming_mode import (
    get_system_thermals,
    parse_nvidia_smi_csv,
    run_gaming_mode,
)
from core.tools.arduino_tool import arduino_compile_and_upload, arduino_list_boards
from core.tools.retry_loop import run_tool_retry_loop
from core.tools.router import ToolRouter
from core.tools.schemas import (
    TOOL_SCHEMAS,
    to_gemini_function_declarations,
    to_openai_tools,
    validate_tool_args,
)
from core.vision.screen_capture import capture_active_screen, compress_pil_image


class _FakeMemInfo:
    def __init__(self, mb: float) -> None:
        self.rss = int(mb * 1024 * 1024)


class _FakeProcess:
    def __init__(self, pid: int, name: str, mb: float) -> None:
        self.pid = pid
        self.info = {"pid": pid, "name": name, "memory_info": _FakeMemInfo(mb)}
        self.terminated = False
        self.killed = False

    def name(self) -> str:
        return self.info["name"]

    def memory_info(self) -> _FakeMemInfo:
        return self.info["memory_info"]

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True


class TestToolSchemasAndValidation(unittest.TestCase):
    def test_all_schemas_convert_to_gemini_and_openai(self) -> None:
        gemini_decls = to_gemini_function_declarations()
        openai_tools = to_openai_tools()
        self.assertEqual(len(gemini_decls), len(TOOL_SCHEMAS))
        self.assertEqual(len(openai_tools), len(TOOL_SCHEMAS))

        gemini_names = {d["name"] for d in gemini_decls}
        openai_names = {t["function"]["name"] for t in openai_tools}
        self.assertEqual(gemini_names, set(TOOL_SCHEMAS.keys()))
        self.assertEqual(openai_names, set(TOOL_SCHEMAS.keys()))

        for decl in gemini_decls:
            self.assertEqual(decl["parameters"]["type"], "OBJECT")
        for tool in openai_tools:
            self.assertEqual(tool["type"], "function")
            self.assertEqual(tool["function"]["parameters"]["type"], "object")

    def test_valid_and_invalid_tool_args(self) -> None:
        ok, clean, err = validate_tool_args("arduino_list_boards", {})
        self.assertTrue(ok, err)
        self.assertEqual(clean, {})

        ok, _, err = validate_tool_args("arduino_list_boards", {"unexpected": 1})
        self.assertFalse(ok)
        self.assertIn("unexpected", err)

        ok, clean, err = validate_tool_args(
            "arduino_compile_and_upload",
            {"sketch_name": "Blink_Test", "code": "void setup(){} void loop(){}"},
        )
        self.assertTrue(ok, err)
        self.assertFalse(clean["upload"])

        # Path traversal rejected
        ok, _, err = validate_tool_args(
            "arduino_compile_and_upload",
            {"sketch_name": "../evil", "code": "void setup(){}"},
        )
        self.assertFalse(ok)
        self.assertIn("forbidden", err)

        # Upload without port/fqbn rejected
        ok, _, err = validate_tool_args(
            "arduino_compile_and_upload",
            {"sketch_name": "Blink", "code": "void setup(){}", "upload": True},
        )
        self.assertFalse(ok)
        self.assertIn("fqbn", err)

        ok, clean, err = validate_tool_args("capture_active_screen", {})
        self.assertTrue(ok, err)
        self.assertTrue(clean["include_clipboard"])

        ok, _, err = validate_tool_args("run_gaming_mode", {"dry_run": "yes"})
        self.assertFalse(ok)
        self.assertIn("boolean", err)

        ok, _, err = validate_tool_args("get_system_thermals", {})
        self.assertTrue(ok, err)


class TestArduinoRetryLoop(unittest.TestCase):
    def test_missing_arduino_cli_is_non_retryable_soft_fail(self) -> None:
        with mock.patch("core.tools.arduino_tool.find_arduino_cli", return_value=None):
            res = arduino_list_boards()
            self.assertFalse(res.ok)
            self.assertFalse(res.retryable)
            self.assertEqual(res.error_code, "ARDUINO_CLI_MISSING")

            router = ToolRouter()
            router.register("arduino_list_boards", lambda _a: arduino_list_boards())
            loop_res = run_tool_retry_loop(
                "List boards",
                tool_router=router,
                model_call=lambda _m, _t: {"tool_calls": [{"name": "arduino_list_boards", "arguments": {}}]},
            )
            self.assertFalse(loop_res.ok)
            self.assertEqual(loop_res.attempts, 1)
            self.assertIn("arduino-cli", loop_res.summary)

    def test_compile_fails_twice_then_succeeds_on_attempt_3(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            compile_calls = {"n": 0}
            seen_prompts: list[str] = []

            def fake_run(cmd, **_kwargs):
                compile_calls["n"] += 1
                if compile_calls["n"] == 1:
                    return subprocess.CompletedProcess(
                        cmd,
                        1,
                        stdout="",
                        stderr="Blink.ino:2:15: error: expected ';' before '}' token",
                    )
                if compile_calls["n"] == 2:
                    return subprocess.CompletedProcess(
                        cmd,
                        1,
                        stdout="",
                        stderr="Blink.ino:3:5: error: 'ledPin' was not declared in this scope",
                    )
                return subprocess.CompletedProcess(cmd, 0, stdout="Sketch uses 924 bytes.", stderr="")

            def fake_model(messages, _tools):
                seen_prompts.append(messages[-1]["content"])
                attempt_idx = len(seen_prompts)
                code_versions = [
                    "void setup() { pinMode(13, OUTPUT) }\nvoid loop() {}",
                    "void setup() { pinMode(ledPin, OUTPUT); }\nvoid loop() {}",
                    "const int ledPin = 13;\nvoid setup() { pinMode(ledPin, OUTPUT); }\nvoid loop() {}",
                ]
                return {
                    "tool_calls": [
                        {
                            "name": "arduino_compile_and_upload",
                            "arguments": {
                                "sketch_name": "BlinkDemo",
                                "code": code_versions[attempt_idx - 1],
                                "fqbn": "arduino:avr:uno",
                                "upload": False,
                            },
                        }
                    ]
                }

            router = ToolRouter()
            router.register(
                "arduino_compile_and_upload",
                lambda a: arduino_compile_and_upload(
                    sketch_name=a["sketch_name"],
                    code=a["code"],
                    fqbn=a.get("fqbn"),
                    port=a.get("port"),
                    upload=bool(a.get("upload", False)),
                    sketches_root=tmp_path,
                    cli_path="/fake/arduino-cli",
                ),
            )

            with mock.patch("core.tools.arduino_tool.subprocess.run", side_effect=fake_run):
                loop_res = run_tool_retry_loop(
                    "Compile BlinkDemo",
                    tool_router=router,
                    model_call=fake_model,
                )

            self.assertTrue(loop_res.ok)
            self.assertEqual(loop_res.attempts, 3)
            self.assertEqual(compile_calls["n"], 3)
            self.assertIn("expected ';'", seen_prompts[1])
            self.assertIn("ledPin", seen_prompts[2])
            self.assertTrue((tmp_path / "BlinkDemo" / "BlinkDemo.ino").exists())

    def test_compile_fails_all_3_attempts_stops_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)

            def always_fail(cmd, **_kwargs):
                return subprocess.CompletedProcess(
                    cmd,
                    1,
                    stdout="",
                    stderr="BadSketch.ino:1:1: error: stray '#' in program",
                )

            def always_call(_messages, _tools):
                return {
                    "tool_calls": [
                        {
                            "name": "arduino_compile_and_upload",
                            "arguments": {
                                "sketch_name": "BadSketch",
                                "code": "### invalid",
                                "fqbn": "arduino:avr:uno",
                                "upload": False,
                            },
                        }
                    ]
                }

            router = ToolRouter()
            router.register(
                "arduino_compile_and_upload",
                lambda a: arduino_compile_and_upload(
                    sketch_name=a["sketch_name"],
                    code=a["code"],
                    fqbn=a.get("fqbn"),
                    upload=False,
                    sketches_root=tmp_path,
                    cli_path="/fake/arduino-cli",
                ),
            )

            with mock.patch("core.tools.arduino_tool.subprocess.run", side_effect=always_fail):
                loop_res = run_tool_retry_loop(
                    "Compile BadSketch",
                    tool_router=router,
                    model_call=always_call,
                )

            self.assertFalse(loop_res.ok)
            self.assertEqual(loop_res.attempts, 3)
            self.assertIn("3/3", loop_res.summary)
            self.assertIn("stray '#'", loop_res.summary)


class TestScreenCaptureEyes(unittest.TestCase):
    def test_in_memory_resize_and_jpeg_compression(self) -> None:
        big_img = Image.new("RGB", (2560, 1440), color=(40, 120, 200))
        b64, mime, w, h = compress_pil_image(big_img, max_dim=1280, jpeg_quality=80)
        self.assertEqual(mime, "image/jpeg")
        self.assertLessEqual(max(w, h), 1280)
        raw = base64.b64decode(b64)
        decoded = Image.open(io.BytesIO(raw))
        self.assertEqual(decoded.format, "JPEG")
        self.assertLess(len(raw), 100_000)

    def test_exclusion_restored_even_when_capture_throws(self) -> None:
        events: list[str] = []

        def boom(_rect):
            events.append("grab_boom")
            raise RuntimeError("display disconnected")

        ctx = capture_active_screen(
            include_clipboard=True,
            self_hwnd=12345,
            exclude_fn=lambda _hwnd, flag: (events.append(f"wda:{flag}"), True)[1],
            hide_fn=lambda: events.append("hide"),
            restore_fn=lambda: events.append("restore"),
            mss_grab_fn=boom,
            wayland_override=False,
            window_title_override="VS Code",
            clipboard_override="print('hi')",
        )
        self.assertEqual(events, ["wda:True", "grab_boom", "wda:False"])
        self.assertEqual(ctx.source_mode, "metadata_fallback")
        self.assertEqual(ctx.window_title, "VS Code")
        self.assertEqual(ctx.clipboard_text, "print('hi')")

        # Linux hide/restore fallback must also run restore in finally
        events.clear()
        capture_active_screen(
            include_clipboard=False,
            hide_fn=lambda: events.append("hide"),
            restore_fn=lambda: events.append("restore"),
            mss_grab_fn=boom,
            wayland_override=False,
            window_title_override="Konsole",
            clipboard_override="",
        )
        self.assertEqual(events, ["hide", "grab_boom", "restore"])

    def test_wayland_blank_frame_falls_back_to_metadata(self) -> None:
        black_img = Image.new("RGB", (640, 480), color=(0, 0, 0))
        ctx = capture_active_screen(
            include_clipboard=True,
            mss_grab_fn=lambda _rect: black_img,
            spectacle_grab_fn=lambda: None,
            wayland_override=True,
            window_title_override="Kate — main.py",
            clipboard_override="ZeroDivisionError: division by zero",
        )
        self.assertEqual(ctx.source_mode, "metadata_fallback")
        self.assertIsNone(ctx.image_b64)
        self.assertEqual(ctx.window_title, "Kate — main.py")
        self.assertEqual(ctx.clipboard_text, "ZeroDivisionError: division by zero")
        self.assertTrue(any("blank" in w.lower() for w in ctx.warnings))


class TestClipboardCopilot(unittest.TestCase):
    def test_traceback_classification_and_async_worker(self) -> None:
        tb = (
            "Traceback (most recent call last):\n"
            '  File "app.py", line 10, in <module>\n'
            "    1 / 0\n"
            "ZeroDivisionError: division by zero\n"
        )
        self.assertEqual(classify_clipboard(tb), "traceback")
        self.assertEqual(classify_clipboard("def add(a, b):\n    return a + b"), "code")
        self.assertEqual(classify_clipboard("sudo pacman -S arduino-cli"), "command")

        long_text = "x" * (MAX_CLIPBOARD_CHARS + 500)
        clipped, was_trunc = truncate_clipboard(long_text)
        self.assertTrue(was_trunc)
        self.assertIn("truncated 500 chars", clipped)

        done_ev = threading.Event()
        captured = {}

        copilot = ClipboardCopilot(
            ai_fn=lambda kind, _content: f"FIX({kind}): Guard denominator != 0.",
            clipboard_fn=lambda: tb,
            on_result=lambda res: (captured.setdefault("res", res), done_ev.set()),
            session_type_override="linux-wayland",
        )
        scope, msg = copilot.start()
        self.assertEqual(scope, "wayland_ipc")
        self.assertIn("--copilot-trigger", msg)
        self.assertIn("KDE System Settings", wayland_shortcut_hint())

        started = copilot.trigger_async()
        self.assertTrue(started)
        self.assertTrue(done_ev.wait(timeout=3.0))
        res = captured["res"]
        self.assertTrue(res.ok)
        self.assertEqual(res.kind, "traceback")
        self.assertIn("FIX(traceback)", res.response)


class TestGamingMode(unittest.TestCase):
    def test_denylist_protected_and_dry_run_makes_zero_kills(self) -> None:
        cur_pid = os.getpid()
        procs = [
            _FakeProcess(100, "explorer.exe", 120.0),
            _FakeProcess(101, "plasmashell", 350.0),
            _FakeProcess(102, "pipewire", 40.0),
            _FakeProcess(cur_pid, "python3", 200.0),
            _FakeProcess(103, "steam", 500.0),
            _FakeProcess(200, "OneDrive.exe", 180.0),
            _FakeProcess(201, "baloo_file_extractor", 420.0),
        ]

        preview = run_gaming_mode(
            dry_run=True,
            process_iter_fn=lambda: procs,
            protected_pids={cur_pid},
        )
        self.assertTrue(preview["ok"])
        self.assertTrue(preview["dry_run"])
        cand_names = {c["name"] for c in preview["candidates"]}
        self.assertEqual(cand_names, {"OneDrive.exe", "baloo_file_extractor"})
        self.assertAlmostEqual(preview["estimated_ram_freed_mb"], 600.0, places=1)
        for p in procs:
            self.assertFalse(p.terminated)
            self.assertFalse(p.killed)

        # Now execute with dry_run=False and verify denylisted items are untouched
        live = run_gaming_mode(
            dry_run=False,
            process_iter_fn=lambda: procs,
            wait_procs_fn=lambda to_wait, timeout=2.0: (to_wait, []),
            protected_pids={cur_pid},
        )
        self.assertTrue(live["ok"])
        self.assertEqual(len(live["terminated"]), 2)
        for p in procs:
            if p.name() in {"explorer.exe", "plasmashell", "pipewire", "python3", "steam"}:
                self.assertFalse(p.terminated, f"Denylisted process {p.name()} was terminated!")
                self.assertFalse(p.killed)
            else:
                self.assertTrue(p.terminated)

    def test_nvidia_smi_csv_parsing_and_missing_fallback(self) -> None:
        sample = "NVIDIA GeForce RTX 3050 Laptop GPU, 87, 3800, 4096, 98\n"
        parsed = parse_nvidia_smi_csv(sample)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["temp_c"], 87.0)
        self.assertEqual(parsed["vram_total_mb"], 4096.0)
        self.assertGreater(parsed["vram_used_pct"], 90.0)

        report = get_system_thermals(
            nvidia_smi_path="/usr/bin/nvidia-smi",
            run_fn=lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, stdout=sample, stderr=""),
        )
        self.assertTrue(report["ok"])
        self.assertTrue(any("HIGH GPU TEMP" in w for w in report["warnings"]))
        self.assertTrue(any("HIGH VRAM USAGE" in w for w in report["warnings"]))

        # Missing nvidia-smi fallback
        missing_report = get_system_thermals(nvidia_smi_path="")
        self.assertTrue(missing_report["ok"])
        self.assertIsNone(missing_report["gpu"])
        self.assertTrue(any("unavailable" in w.lower() for w in missing_report["warnings"]))


class TestSessionLogRegression(unittest.TestCase):
    def test_main_uses_one_time_startup_banner_guard(self) -> None:
        main_src = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("def emit_startup_banner", main_src)
        self.assertIn("_startup_banner_emitted", main_src)
        self.assertNotIn('self.ui.write_log("SYS: BT-7274 NEURAL LINK ESTABLISHED', main_src)


if __name__ == "__main__":
    unittest.main()
