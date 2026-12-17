"""Cross-platform test suite covering Linux & Windows OS adapters, secrets vault,
AI router & local server discovery, hotkeys, protocol modes (1/2/3), TTS/sound cues,
subsystem health isolation, context router, and packaging hygiene.
"""
from __future__ import annotations

import json
import os
import platform as std_platform
import stat
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class TestPackageAndPathHygiene(unittest.TestCase):
    def test_stdlib_platform_not_shadowed(self):
        self.assertTrue(hasattr(std_platform, "system"))
        self.assertIn(std_platform.system(), ("Linux", "Windows", "Darwin"))
        self.assertFalse((ROOT / "platform").exists(), "Root 'platform/' dir would shadow stdlib platform")

    def test_cross_platform_user_paths_respect_env(self):
        from core import paths

        with tempfile.TemporaryDirectory() as tmp:
            if sys.platform == "win32":
                env_key = "APPDATA"
                expected_cfg = Path(tmp) / "BT-7274"
            else:
                env_key = "XDG_CONFIG_HOME"
                expected_cfg = Path(tmp) / "bt-7274"

            with mock.patch.dict(os.environ, {env_key: tmp}, clear=False):
                cfg_dir = paths.get_user_config_dir()
                self.assertEqual(cfg_dir, expected_cfg)
                self.assertEqual(paths.get_api_keys_path(), expected_cfg / "api_keys.json")
                self.assertEqual(paths.get_secrets_path(), expected_cfg / "secrets.enc")
                self.assertEqual(paths.get_keystore_path(), expected_cfg / ".keystore")

    def test_config_get_os_always_live(self):
        import config

        os_name = config.get_os()
        self.assertIn(os_name, ("linux", "windows", "mac"))


class TestPlatformAdapters(unittest.TestCase):
    def tearDown(self):
        from core.platform import set_platform_adapter
        set_platform_adapter(None)

    def test_linux_adapter_window_clipboard_media_and_dnd(self):
        from core.platform.linux import LinuxPlatformAdapter

        adapter = LinuxPlatformAdapter()
        self.assertEqual(adapter.os_name, "linux")

        fake_proc = mock.Mock()
        fake_proc.name.return_value = "code"

        def fake_which(cmd):
            return f"/usr/bin/{cmd}" if cmd in ("kdotool", "wl-paste", "playerctl") else None

        def fake_run(cmd, **kwargs):
            if cmd[:2] == ["kdotool", "getactivewindow"]:
                return mock.Mock(returncode=0, stdout="{1234}\n", stderr="")
            if cmd[:2] == ["kdotool", "getwindowname"]:
                return mock.Mock(returncode=0, stdout="main.py — VS Code\n", stderr="")
            if cmd[:2] == ["kdotool", "getwindowpid"]:
                return mock.Mock(returncode=0, stdout="4242\n", stderr="")
            if cmd[0] == "wl-paste":
                return mock.Mock(returncode=0, stdout="copied text\n", stderr="")
            if cmd[:2] == ["playerctl", "play-pause"]:
                return mock.Mock(returncode=0, stdout="", stderr="")
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch("core.platform.linux.shutil.which", side_effect=fake_which), \
             mock.patch("core.platform.linux.subprocess.run", side_effect=fake_run), \
             mock.patch("core.platform.linux.psutil.Process", return_value=fake_proc):
            win = adapter.get_active_window()
            self.assertEqual(win.pid, 4242)
            self.assertEqual(win.app_name, "code")
            self.assertIn("VS Code", win.title)

            clip = adapter.get_clipboard_text()
            self.assertEqual(clip.strip(), "copied text")

            media_res = adapter.media_control("play-pause")
            self.assertTrue(media_res.ok)
            media_res_u = adapter.media_control("play_pause")
            self.assertTrue(media_res_u.ok)

        stats = adapter.get_system_stats(include_processes=False)
        self.assertGreaterEqual(stats.cpu_percent, 0.0)
        self.assertGreater(stats.ram_total_gb, 0.0)

    def test_windows_adapter_importable_and_mocked_operations(self):
        from core.platform.windows import WindowsPlatformAdapter

        adapter = WindowsPlatformAdapter()
        self.assertEqual(adapter.os_name, "windows")
        self.assertEqual(adapter.normalize_app_name("files"), "explorer.exe")
        self.assertEqual(adapter.normalize_app_name("terminal"), "wt")

        # Mock Win32 window handle + title + pid + pyperclip clipboard
        fake_user32 = mock.Mock()
        fake_user32.GetForegroundWindow.return_value = 999
        fake_user32.GetWindowTextLengthW.return_value = 11

        def fake_get_text(hwnd, buf, n):
            buf.value = "Windows App"
            return 11

        fake_user32.GetWindowTextW.side_effect = fake_get_text
        fake_user32.GetClassNameW.return_value = 0
        fake_user32.GetWindowThreadProcessId.return_value = 1
        fake_windll = types.SimpleNamespace(user32=fake_user32)
        fake_pyperclip = types.SimpleNamespace(paste=lambda: "win clip", copy=lambda txt: None)

        with mock.patch("core.platform.windows.ctypes.windll", fake_windll, create=True), \
             mock.patch("core.platform.windows.psutil.Process") as mock_proc, \
             mock.patch.dict(sys.modules, {"pyperclip": fake_pyperclip}):
            mock_proc.return_value.name.return_value = "notepad.exe"
            win = adapter.get_active_window()
            self.assertEqual(win.title, "Windows App")
            self.assertEqual(adapter.get_clipboard_text(), "win clip")

        # Mock winreg for Windows Focus Assist DND
        fake_key = mock.MagicMock()
        fake_key.__enter__.return_value = fake_key
        fake_key.__exit__.return_value = False
        fake_winreg = types.SimpleNamespace(
            HKEY_CURRENT_USER=object(),
            KEY_READ=1,
            KEY_SET_VALUE=2,
            REG_DWORD=4,
            CreateKey=mock.Mock(return_value=fake_key),
            OpenKey=mock.Mock(return_value=fake_key),
            SetValueEx=mock.Mock(),
            QueryValueEx=mock.Mock(return_value=(0, 4)),
            CloseKey=mock.Mock(),
        )
        with mock.patch.dict(sys.modules, {"winreg": fake_winreg}):
            dnd_res = adapter.set_dnd(True)
            self.assertTrue(dnd_res.ok)
            self.assertTrue(adapter.get_dnd())

        # Mock executable discovery on Windows Start Menu / PATH
        with mock.patch("core.platform.windows.shutil.which", return_value="C:\\Windows\\notepad.exe"), \
             mock.patch("core.platform.windows.subprocess.Popen") as popen_mock:
            res = adapter.launch_app("notepad")
            self.assertTrue(res.ok)
            popen_mock.assert_called_once()

    def test_darwin_adapter_importable_and_mocked_operations(self):
        from core.platform.darwin import DarwinPlatformAdapter

        adapter = DarwinPlatformAdapter()
        self.assertEqual(adapter.os_name, "darwin")
        self.assertEqual(adapter.normalize_app_name("files"), "Finder")
        self.assertEqual(adapter.normalize_app_name("terminal"), "Terminal")

        def fake_which(cmd):
            return f"/usr/bin/{cmd}" if cmd in ("osascript", "open", "pbpaste", "pbcopy", "screencapture") else None

        def fake_run(cmd, **kwargs):
            if cmd[0] == "osascript":
                script = cmd[-1]
                if "frontmost" in script:
                    return mock.Mock(returncode=0, stdout="Terminal||1234||zsh\n", stderr="")
                return mock.Mock(returncode=0, stdout="", stderr="")
            if cmd[0] == "pbpaste":
                return mock.Mock(returncode=0, stdout="mac clipboard", stderr="")
            if cmd[0] == "open":
                return mock.Mock(returncode=0, stdout="", stderr="")
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch("core.platform.darwin.shutil.which", side_effect=fake_which), \
             mock.patch("core.platform.darwin.subprocess.run", side_effect=fake_run):
            win = adapter.get_active_window()
            self.assertEqual(win.app_name, "Terminal")
            self.assertEqual(win.title, "zsh")
            self.assertEqual(adapter.get_clipboard_text(), "mac clipboard")
            self.assertTrue(adapter.launch_app("Terminal").ok)
            self.assertTrue(adapter.set_dnd(True).ok)
            self.assertTrue(adapter.get_dnd())


class TestSecretsAndConfig(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._tmp_path = Path(self._tmp.name)
        from memory import config_manager

        self._orig_cfg = config_manager.CONFIG_FILE
        self._orig_dir = config_manager.CONFIG_DIR
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "XDG_CONFIG_HOME": str(self._tmp_path),
                "APPDATA": str(self._tmp_path),
                "GEMINI_API_KEY": "",
                "GOOGLE_API_KEY": "",
            },
            clear=False,
        )
        self._env_patch.start()
        cfg_dir = self._tmp_path / ("BT-7274" if sys.platform == "win32" else "bt-7274")
        cfg_dir.mkdir(parents=True, exist_ok=True)
        config_manager.CONFIG_DIR = cfg_dir
        config_manager.CONFIG_FILE = cfg_dir / "api_keys.json"
        config_manager.CONFIG_FILE.write_text(json.dumps({"ai_provider": "gemini"}), encoding="utf-8")

    def tearDown(self):
        from memory import config_manager
        config_manager.CONFIG_FILE = self._orig_cfg
        config_manager.CONFIG_DIR = self._orig_dir
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_secrets_roundtrip_and_permissions(self):
        from core.secrets_store import get_secret, set_secret
        from core.paths import get_secrets_path

        set_secret("gemini_api_key", "AIza_TEST_SECRET_VALUE")
        self.assertEqual(get_secret("gemini_api_key"), "AIza_TEST_SECRET_VALUE")
        sec_path = get_secrets_path()
        self.assertTrue(sec_path.exists())
        self.assertNotIn("AIza_TEST_SECRET_VALUE", sec_path.read_text(encoding="utf-8"))
        if os.name == "posix":
            mode = stat.S_IMODE(sec_path.stat().st_mode)
            self.assertEqual(mode & 0o077, 0)

    def test_multi_provider_config_and_is_configured(self):
        from memory import config_manager

        self.assertFalse(config_manager.is_configured())
        config_manager.save_ai_config(
            provider="ollama",
            model="qwen2.5:7b",
            base_url="http://localhost:11434",
            live_voice_enabled=False,
        )
        self.assertTrue(config_manager.is_configured())
        ai_cfg = config_manager.get_ai_config()
        self.assertEqual(ai_cfg["provider"], "ollama")
        self.assertEqual(ai_cfg["model"], "qwen2.5:7b")
        self.assertFalse(ai_cfg["live_voice_enabled"])

        config_manager.save_ai_config(
            provider="groq",
            model="llama-3.3-70b-versatile",
            api_key="gsk_test_key_123",
        )
        self.assertTrue(config_manager.is_configured())
        self.assertEqual(config_manager.get_ai_config()["api_key"], "gsk_test_key_123")
        raw_cfg = json.loads(config_manager.CONFIG_FILE.read_text(encoding="utf-8"))
        self.assertNotIn("gsk_test_key_123", json.dumps(raw_cfg))

        config_manager.save_protocol_mode(2)
        self.assertEqual(config_manager.get_protocol_mode(), 2)
        config_manager.save_global_hotkey("Ctrl+Shift+Space")
        self.assertEqual(config_manager.get_global_hotkey(), "Ctrl+Shift+Space")


class TestAIRouter(unittest.TestCase):
    def test_to_openai_tools_normalizes_types(self):
        from core.ai_router import to_openai_tools

        decls = [{
            "name": "open_app",
            "description": "Open application",
            "parameters": {
                "type": "OBJECT",
                "properties": {"app_name": {"type": "STRING", "description": "App"}},
                "required": ["app_name"],
            },
        }]
        converted = to_openai_tools(decls)
        self.assertEqual(len(converted), 1)
        fn = converted[0]["function"]
        self.assertEqual(fn["name"], "open_app")
        self.assertEqual(fn["parameters"]["type"], "object")
        self.assertEqual(fn["parameters"]["properties"]["app_name"]["type"], "string")

    def test_scan_local_servers_and_connection_diagnostics(self):
        from core.ai_router import scan_local_llm_servers, test_provider_connection

        def fake_get(url, headers=None, timeout=None):
            resp = mock.Mock()
            if "11434/api/tags" in url:
                resp.status_code = 200
                resp.json.return_value = {"models": [{"name": "llama3.2:latest"}, {"name": "qwen2.5-vl"}]}
                return resp
            if "1234/v1/models" in url:
                raise ConnectionRefusedError("connection refused")
            if "api.groq.com" in url:
                resp.status_code = 401
                resp.text = "Invalid API Key"
                return resp
            resp.status_code = 404
            return resp

        with mock.patch("core.ai_router.requests.get", side_effect=fake_get):
            srvs = scan_local_llm_servers(timeout=0.5)
            ollama = next(s for s in srvs if s["provider"] == "ollama")
            lm = next(s for s in srvs if s["provider"] == "lmstudio")
            self.assertTrue(ollama["online"])
            self.assertEqual(ollama["models"], ["llama3.2:latest", "qwen2.5-vl"])
            self.assertFalse(lm["online"])

            res_ok = test_provider_connection("ollama", base_url="http://localhost:11434", model="llama3.2:latest")
            self.assertTrue(res_ok.ok)

            res_bad = test_provider_connection("groq", api_key="bad_key")
            self.assertFalse(res_bad.ok)
            self.assertIn("401", res_bad.diagnostic)

    def test_stream_ollama_multimodal_and_tool_calls(self):
        from core.ai_router import AIRouter

        chunks = [
            json.dumps({"message": {"content": "Affirmative, "}, "done": False}).encode(),
            json.dumps({"message": {"content": "Pilot."}, "done": False}).encode(),
            json.dumps({
                "message": {"content": "", "tool_calls": [{"function": {"name": "system_status", "arguments": {}}}]},
                "done": True,
            }).encode(),
        ]
        fake_resp = mock.MagicMock()
        fake_resp.__enter__.return_value = fake_resp
        fake_resp.raise_for_status = mock.Mock()
        fake_resp.iter_lines.return_value = iter(chunks)

        router = AIRouter()
        with mock.patch("core.ai_router.get_ai_config", return_value={
            "provider": "ollama",
            "model": "qwen2.5-vl",
            "base_url": "http://localhost:11434",
            "api_key": "",
        }), mock.patch("core.ai_router.requests.post", return_value=fake_resp) as post_mock:
            events = list(router.stream_chat(
                messages=[{"role": "user", "content": "Check screenshot"}],
                images=[(b"FAKEJPEG", "image/jpeg")],
                system_prompt="System",
            ))

        done = next(e for e in events if e.type == "done")
        self.assertEqual(done.content, "Affirmative, Pilot.")
        self.assertEqual(done.tool_calls[0]["function"]["name"], "system_status")
        sent_payload = post_mock.call_args.kwargs["json"]
        self.assertIn("images", sent_payload["messages"][-1])


class TestHotkeyProtocolsHealthAudio(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        from memory import config_manager
        self._orig_cfg = config_manager.CONFIG_FILE
        self._orig_dir = config_manager.CONFIG_DIR
        self._env_patch = mock.patch.dict(
            os.environ,
            {"XDG_CONFIG_HOME": self._tmp.name, "APPDATA": self._tmp.name},
            clear=False,
        )
        self._env_patch.start()
        cfg_dir = Path(self._tmp.name) / ("BT-7274" if sys.platform == "win32" else "bt-7274")
        cfg_dir.mkdir(parents=True, exist_ok=True)
        config_manager.CONFIG_DIR = cfg_dir
        config_manager.CONFIG_FILE = cfg_dir / "api_keys.json"
        config_manager.CONFIG_FILE.write_text("{}", encoding="utf-8")

    def tearDown(self):
        from memory import config_manager
        config_manager.CONFIG_FILE = self._orig_cfg
        config_manager.CONFIG_DIR = self._orig_dir
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_hotkey_parser_and_wayland_fallback(self):
        from core.hotkey import DEFAULT_GLOBAL_HOTKEY, GlobalHotkeyManager, normalize_qt_hotkey, parse_hotkey_chord

        self.assertEqual(DEFAULT_GLOBAL_HOTKEY, "Alt+Shift+B")
        d_mods, d_key = parse_hotkey_chord(DEFAULT_GLOBAL_HOTKEY)
        self.assertEqual(set(d_mods), {"alt", "shift"})
        self.assertEqual(d_key, "b")
        self.assertEqual(normalize_qt_hotkey(DEFAULT_GLOBAL_HOTKEY), "Alt+Shift+B")

        mods, key = parse_hotkey_chord("Ctrl+Shift+Space")
        self.assertEqual(set(mods), {"ctrl", "shift"})
        self.assertEqual(key, "space")

        with mock.patch("core.hotkey.platform.system", return_value="Linux"), \
             mock.patch.dict(os.environ, {"XDG_SESSION_TYPE": "wayland", "DISPLAY": ""}, clear=False):
            mgr = GlobalHotkeyManager(on_trigger=lambda: None, chord=DEFAULT_GLOBAL_HOTKEY)
            scope, detail = mgr.start()
            self.assertEqual(scope, "wayland_fallback")
            self.assertIn("Wayland", detail)
            mgr.stop()

    def test_protocol_modes_and_guard_warnings(self):
        from core.platform.base import ActionResult, ProcessInfo, SystemStats
        from core.protocols import ProtocolManager
        from actions.protocol_control import protocol_control
        from memory import config_manager

        config_manager.save_protocol_config({
            "protocol2_apps": ["code"],
            "pomodoro_work_min": 15,
            "protocol2_enable_dnd": True,
            "protocol3_runaway_cpu_pct": 80.0,
            "protocol3_ram_pct": 85.0,
            "protocol3_cpu_temp_c": 80.0,
            "protocol3_break_min": 60,
        })

        fake_adapter = mock.Mock()
        fake_adapter.set_dnd.return_value = ActionResult(True, "DND set")
        fake_adapter.launch_app_group.return_value = [ActionResult(True, "Launched code")]
        fake_adapter.get_system_stats.return_value = SystemStats(
            cpu_percent=95.0,
            ram_percent=92.0,
            cpu_temp_c=89.0,
            battery_percent=12.0,
            battery_plugged=False,
            top_processes=[ProcessInfo(pid=1234, name="runaway_worker", cpu_percent=95.0, memory_percent=20.0)],
        )

        with mock.patch("core.protocols.get_platform_adapter", return_value=fake_adapter):
            pm = ProtocolManager()
            msg2 = pm.set_mode(2, launch_apps=True)
            self.assertIn("Focus Mode", msg2)
            self.assertTrue(pm.is_focus_mode)
            self.assertTrue(pm.is_dnd_active())
            self.assertIn("FOCUS MODE ACTIVE", pm.get_prompt_modifier())
            self.assertTrue(pm.pomodoro.running)
            fake_adapter.set_dnd.assert_called_with(True)
            fake_adapter.launch_app_group.assert_called_with(["code"])

            msg1 = pm.set_mode(1)
            self.assertIn("Normal Mode", msg1)
            self.assertFalse(pm.is_focus_mode)
            self.assertFalse(pm.is_dnd_active())
            fake_adapter.set_dnd.assert_called_with(False)

            warnings_tick1 = pm.check_guard_once()
            self.assertTrue(any(w.kind == "ram" for w in warnings_tick1))
            self.assertTrue(any(w.kind == "thermal" for w in warnings_tick1))
            self.assertTrue(any(w.kind == "battery" for w in warnings_tick1))

            warnings_tick2 = pm.check_guard_once()
            self.assertTrue(any(w.kind == "runaway" for w in warnings_tick2))

            fake_player = mock.Mock()
            out = protocol_control({"action": "status"}, player=fake_player)
            self.assertIn("Mode", out)

    def test_sound_cues_tts_and_subsystem_health(self):
        from core.sound_cues import CUE_NAMES, ensure_bundled_sounds, play_cue
        from core.tts import AutoLocalTTSEngine, create_tts_player, probe_tts_status
        from core.subsystem_health import SubsystemHealthTracker

        sounds_dir = Path(self._tmp.name) / "sounds"
        generated = ensure_bundled_sounds(sounds_dir)
        self.assertEqual(len(generated), len(CUE_NAMES))
        for path in generated:
            self.assertTrue(path.exists())
            self.assertGreater(path.stat().st_size, 100)

        with mock.patch("core.sound_cues.get_sound_cues_enabled", return_value=False):
            self.assertFalse(play_cue("hud_open"))

        with mock.patch("core.tts.PiperTTSEngine.available", new_callable=mock.PropertyMock, return_value=False), \
             mock.patch("core.tts.NativeOSTTSEngine.available", new_callable=mock.PropertyMock, return_value=False):
            eng_id, st, _summary = probe_tts_status({"tts_engine": "local_auto", "voice_output_enabled": True})
            self.assertEqual(eng_id, "text_only")
            self.assertEqual(st, "degraded")
            auto = AutoLocalTTSEngine()
            self.assertEqual(auto.backend_name, "text_only")
            player = create_tts_player({"tts_engine": "invalid_unknown"})
            player.speak("test silence")

        tracker = SubsystemHealthTracker()
        seen = []
        tracker.subscribe(lambda s: seen.append(s))
        tracker.set_status("gestures", "degraded", "Camera unplugged")
        self.assertEqual(tracker.snapshot()["gestures"]["state"], "degraded")
        self.assertTrue(len(seen) >= 1)
        self.assertIn("OPTICS", tracker.format_report())

    def test_schema_sanitizer_and_api_key_normalization(self):
        from core.action_loader import discover_actions, sanitize_tool_schema
        from core import gemini
        from memory.config_manager import _clean_api_key

        self.assertEqual(_clean_api_key('  "AQ.Ab8TestKey123"\n '), "AQ.Ab8TestKey123")

        raw = {"type": "OBJECT", "properties": {"rows": {"type": "ARRAY", "items": {"type": "ARRAY"}}}}
        sanitized = sanitize_tool_schema(raw)
        self.assertIn("items", sanitized["properties"]["rows"]["items"])

        # Ensure every active action schema passes strict ARRAY.items checks
        def _has_missing_items(node) -> bool:
            if isinstance(node, dict):
                if str(node.get("type") or "").upper() == "ARRAY" and "items" not in node:
                    return True
                return any(_has_missing_items(v) for v in node.values())
            if isinstance(node, list):
                return any(_has_missing_items(v) for v in node)
            return False

        reg = discover_actions(ROOT / "actions")
        for d in reg.get_tool_declarations():
            self.assertFalse(_has_missing_items(d.get("parameters")), d.get("name"))

        gemini._cached_key = "stale"
        gemini.invalidate_cache()
        self.assertIsNone(gemini._cached_key)


if __name__ == "__main__":
    unittest.main()
