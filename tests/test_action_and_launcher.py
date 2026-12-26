"""
tests/test_action_and_launcher.py — Verification for restored action-first
tool calling, non-hijacking routing, and unified cross-OS app launching
(`core/os_launcher.py` across Linux, Windows, and macOS).
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core import os_launcher
from core.persona_beats import ACTION_FIRST_TOOL_RULE, build_unified_persona_instruction
from core.presentation_script import (
    is_action_command,
    parse_presentation_control,
    parse_presentation_trigger,
)
from core.self_knowledge import build_runtime_qa_context, get_relevant_knowledge
from core.speech_stack import SpeechStack


class TestActionFirstRoutingAndTools(unittest.TestCase):
    def test_action_commands_never_hijacked_or_buried_in_qa_context(self) -> None:
        commands = (
            "open firefox",
            "open konsole",
            "open krunner",
            "launch discord",
            "close tab",
            "pause music",
            "pause media",
            "stop music",
            "skip song",
            "resume spotify",
            "switch window",
            "minimize chrome",
        )
        stack = SpeechStack()
        try:
            for cmd in commands:
                self.assertTrue(is_action_command(cmd), msg=f"Expected action command: {cmd!r}")
                self.assertIsNone(parse_presentation_trigger(cmd), msg=f"Trigger hijacked: {cmd!r}")
                self.assertIsNone(parse_presentation_control(cmd), msg=f"Control hijacked: {cmd!r}")
                self.assertEqual(stack.handle_user_utterance(cmd), "ok", msg=f"Stack swallowed: {cmd!r}")
                self.assertEqual(build_runtime_qa_context(query=cmd), "", msg=f"QA context polluted: {cmd!r}")

            # Bare "stop" with NO presentation running MUST reach normal tools
            self.assertEqual(stack.handle_user_utterance("stop"), "ok")
        finally:
            stack.stop()

    def test_action_first_rule_and_self_knowledge_intact(self) -> None:
        prompt = build_unified_persona_instruction(for_live=True)
        self.assertIn(ACTION_FIRST_TOOL_RULE, prompt)
        self.assertIn("open_app", prompt)
        self.assertIn("media_control", prompt)
        self.assertIn("window_control", prompt)

        doc = get_relevant_knowledge("what libraries do you use?")
        self.assertIn("core/os_launcher.py", get_relevant_knowledge("how do you launch apps?"))
        self.assertIn("google-genai", doc)

    def test_main_and_ai_router_pass_tools_on_live_and_fallback(self) -> None:
        main_src = (REPO_ROOT / "main.py").read_text(encoding="utf-8")
        router_src = (REPO_ROOT / "core" / "ai_router.py").read_text(encoding="utf-8")
        self.assertIn('tools=[{"function_declarations": _all_decls}]', main_src)
        self.assertIn("tools=all_decls", main_src)
        self.assertIn('base_kw["tools"] = [{"function_declarations": tools}]', router_src)


class TestCrossOSLauncher(unittest.TestCase):
    def test_linux_desktop_wayland_env_and_krunner_no_leaks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            apps_dir = Path(td)
            desk = apps_dir / "org.mozilla.firefox.desktop"
            desk.write_text(
                "[Desktop Entry]\nType=Application\nName=Firefox\nExec=/usr/bin/firefox %u\n",
                encoding="utf-8",
            )
            fake_env = dict(os.environ)
            fake_env["WAYLAND_DISPLAY"] = "wayland-0"
            with mock.patch("core.os_launcher.platform.system", return_value="Linux"), mock.patch(
                "core.os_launcher._linux_desktop_dirs", return_value=[apps_dir]
            ), mock.patch("core.os_launcher._linux_env", return_value=fake_env), mock.patch(
                "core.os_launcher.shutil.which",
                side_effect=lambda name: "/usr/bin/gtk-launch" if name == "gtk-launch" else None,
            ), mock.patch("core.os_launcher.subprocess.Popen") as mock_popen:
                out = os_launcher.launch_application("firefox")
                self.assertTrue(out.ok)
                self.assertEqual(out.method, "gtk-launch")
                args, kw = mock_popen.call_args
                self.assertEqual(args[0], ["/usr/bin/gtk-launch", "org.mozilla.firefox"])
                self.assertTrue(kw.get("start_new_session"))
                self.assertEqual(kw.get("env", {}).get("WAYLAND_DISPLAY"), "wayland-0")

            # Explicit krunner prefers qdbus6 on Plasma 6
            with mock.patch("core.os_launcher.platform.system", return_value="Linux"), mock.patch(
                "core.os_launcher.shutil.which",
                side_effect=lambda name: "/usr/bin/qdbus6" if name == "qdbus6" else None,
            ), mock.patch("core.os_launcher.subprocess.Popen") as mock_popen:
                out = os_launcher.launch_application("krunner: konsole")
                self.assertTrue(out.ok)
                self.assertEqual(out.method, "qdbus6")
                cmd = mock_popen.call_args[0][0]
                self.assertEqual(cmd[0], "/usr/bin/qdbus6")
                self.assertIn("org.kde.krunner.App.query", cmd)

    def test_windows_start_menu_and_detached_binary_no_linux_leaks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sm_dir = Path(td)
            lnk = sm_dir / "Spotify.lnk"
            lnk.write_bytes(b"lnk")
            with mock.patch("core.os_launcher.platform.system", return_value="Windows"), mock.patch(
                "core.os_launcher._windows_search_dirs", return_value=[sm_dir]
            ), mock.patch.object(os, "startfile", create=True) as mock_startfile, mock.patch(
                "core.os_launcher.subprocess.Popen"
            ) as mock_popen:
                out = os_launcher.launch_application("spotify")
                self.assertTrue(out.ok)
                self.assertEqual(out.method, "os.startfile")
                mock_startfile.assert_called_once_with(str(lnk))
                mock_popen.assert_not_called()

            # Verify krunner never leaks onto Windows
            with mock.patch("core.os_launcher.platform.system", return_value="Windows"):
                out_k = os_launcher.open_krunner("test")
                self.assertFalse(out_k.ok)

    def test_macos_app_bundle_open_a_no_linux_or_windows_leaks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            apps_dir = Path(td)
            app_bundle = apps_dir / "Visual Studio Code.app"
            app_bundle.mkdir()
            with mock.patch("core.os_launcher.platform.system", return_value="Darwin"), mock.patch(
                "core.os_launcher._macos_app_dirs", return_value=[apps_dir]
            ), mock.patch("core.os_launcher.subprocess.Popen") as mock_popen:
                out = os_launcher.launch_application("vscode")
                self.assertTrue(out.ok)
                self.assertEqual(out.method, "open -a")
                args, kw = mock_popen.call_args
                self.assertEqual(args[0], ["open", "-a", str(app_bundle)])
                self.assertTrue(kw.get("start_new_session"))

    def test_live_linux_desktop_or_binary_discovery(self) -> None:
        if os_launcher.platform.system() != "Linux":
            self.skipTest("Linux-specific discovery smoke test")
        # Dry-verify _expand_candidates + _find_linux_desktop_entry / PATH lookup without spawning GUI
        cands = os_launcher._expand_candidates("discord")
        self.assertIn("vesktop", cands)
        self.assertIn("discord", cands)


if __name__ == "__main__":
    unittest.main()
