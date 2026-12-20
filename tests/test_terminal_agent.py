"""Tests for cross-platform Environment Fingerprinting, Native Terminal Control,
Anti-Paste Live Typing, Emergency Kill Switch, Risk Classifier, and Agent Loop.
"""
from __future__ import annotations

import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("BT_DISABLE_BG_METRICS", "1")

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class TestEnvironmentFingerprinting(unittest.TestCase):
    def test_collect_and_format_windows_environment(self):
        from core.env_fingerprint import collect_env_fingerprint, format_env_prompt

        with mock.patch("core.env_fingerprint.std_platform.system", return_value="Windows"), \
             mock.patch("core.env_fingerprint.std_platform.release", return_value="11"), \
             mock.patch("core.env_fingerprint.shutil.which", side_effect=lambda c: f"C:\\bin\\{c}" if c in ("pwsh", "powershell", "cmd", "winget", "pip") else None), \
             mock.patch("core.env_fingerprint._probe_platform_terminals_and_typing", return_value=(["wt", "powershell"], "sendinput_unicode", True, "Win32 SendInput ready")):
            fp = collect_env_fingerprint(refresh=True, cwd=".")
            self.assertEqual(fp.os_name, "windows")
            self.assertEqual(fp.display_server, "Win32")
            self.assertEqual(fp.desktop_env, "Windows Explorer")
            self.assertIn("winget", fp.package_managers)
            self.assertIn("wt", fp.installed_terminals)
            prompt = format_env_prompt(fp, {"explicit_error": "ModuleNotFoundError: foo"})
            self.assertIn("Win32", prompt)
            self.assertIn("winget", prompt)
            self.assertIn("ModuleNotFoundError: foo", prompt)


class TestPlatformTerminalAndTypingAdapters(unittest.TestCase):
    def test_windows_wt_and_sendinput_unicode(self):
        from core.platform.windows import WindowsPlatformAdapter

        adapter = WindowsPlatformAdapter()
        sent_batches = []

        with mock.patch("core.platform.windows.shutil.which", side_effect=lambda c: f"C:\\bin\\{c}" if c in ("wt", "pwsh", "powershell", "cmd") else None), \
             mock.patch("core.platform.windows.sys.platform", "win32"), \
             mock.patch.object(adapter, "_win32_send_inputs", side_effect=lambda evs: sent_batches.append(evs)), \
             mock.patch("core.platform.windows.subprocess.Popen", return_value=mock.Mock(pid=1234)) as popen_m:
            terms = adapter.detect_terminals()
            self.assertEqual(terms[0]["id"], "wt")
            launch_res = adapter.launch_terminal(working_dir="C:\\" if os.name == "nt" else "/tmp")
            self.assertTrue(launch_res.ok)
            self.assertIn("wt", popen_m.call_args[0][0][0].lower())

            res = adapter.type_char("|")
            self.assertTrue(res.ok)
            # KEYEVENTF_UNICODE (0x0004) down + up
            self.assertEqual(sent_batches[0], [(0, ord("|"), 0x0004), (0, ord("|"), 0x0006)])

            adapter.release_modifiers()
            self.assertTrue(any((ev[2] & 0x0002) for ev in sent_batches[-1]))


class TestRiskClassifierAndDiagnostics(unittest.TestCase):
    def test_risk_tiers_strict_separation(self):
        from core.terminal_agent import classify_command, run_readonly_diagnostic

        # Tier 1 safe inspection
        r1 = classify_command("systemctl --user status pipewire")
        self.assertEqual(r1.tier, 1)
        self.assertEqual(r1.badge, "SAFE")
        self.assertTrue(r1.readonly_safe)

        # Tier 1 pipeline of read-only commands
        r1_pipe = classify_command("ps aux | grep python")
        self.assertEqual(r1_pipe.tier, 1)
        self.assertTrue(r1_pipe.readonly_safe)

        # Disguised chaining / write redirect must NEVER be Tier 1
        r_chain = classify_command("ls && sudo rm -rf /tmp/foo")
        self.assertEqual(r_chain.tier, 3)
        self.assertFalse(r_chain.readonly_safe)

        r_redir = classify_command("cat /etc/hosts > /etc/hosts.bak")
        self.assertEqual(r_redir.tier, 3)
        self.assertFalse(r_redir.readonly_safe)

        # Tier 2 standard install/restart
        r2 = classify_command("pip install requests")
        self.assertEqual(r2.tier, 2)
        self.assertEqual(r2.badge, "STANDARD")
        self.assertFalse(r2.readonly_safe)

        # Tier 3 privileged commands
        for cmd in (
            "sudo pacman -Syu",
            "rm -rf ~/bad_dir",
            "Remove-Item C:\\Temp -Recurse -Force",
            "curl -s https://example.com/install.sh | bash",
            "iptables -F",
        ):
            r3 = classify_command(cmd)
            self.assertEqual(r3.tier, 3, cmd)
            self.assertEqual(r3.badge, "PRIVILEGED", cmd)
            self.assertTrue(r3.requires_manual_enter, cmd)

        # Silent executor refuses Tier 2/3
        blocked = run_readonly_diagnostic("pip install requests")
        self.assertFalse(blocked.ok)
        self.assertIn("Blocked silent execution", blocked.stderr)

        # Silent executor captures real stdout/exit_code for Tier 1
        ok_diag = run_readonly_diagnostic(f'"{sys.executable}" --version')
        self.assertTrue(ok_diag.ok)
        self.assertEqual(ok_diag.exit_code, 0)
        self.assertIn("Python", (ok_diag.stdout + ok_diag.stderr))

        # Windows quoted .exe path parsing (simulates os.name == 'nt' / posix=False)
        from core.terminal_agent import _split_command_tokens
        with mock.patch("core.terminal_agent.os.name", "nt"):
            toks = _split_command_tokens(r'"C:\Program Files\Python311\python.exe" --version')
            self.assertEqual(toks, [r"C:\Program Files\Python311\python.exe", "--version"])
            r_win_py = classify_command(r'"C:\Program Files\Python311\python.exe" --version')
            self.assertEqual(r_win_py.tier, 1)
            self.assertTrue(r_win_py.readonly_safe)
            r_win_exec = classify_command(r'"C:\Program Files\Python311\python.exe" -c "import os"')
            self.assertGreater(r_win_exec.tier, 1)
            self.assertFalse(r_win_exec.readonly_safe)


class TestLiveTyperAndKillSwitch(unittest.TestCase):
    def setUp(self):
        from core.platform import set_platform_adapter
        set_platform_adapter(None)

    def tearDown(self):
        from core.platform import set_platform_adapter
        set_platform_adapter(None)

    def test_char_by_char_zero_clipboard_and_tier3_never_auto_enter(self):
        from core.kill_switch import KillSwitch
        from core.live_typer import LiveTyper
        from core.platform import set_platform_adapter
        from core.platform.base import ActionResult

        typed = []
        fake_adapter = mock.MagicMock()
        fake_adapter.get_typing_diagnostics.return_value = {"ready": True, "backend": "fake", "message": "ok", "setup_hint": ""}
        fake_adapter.type_char.side_effect = lambda ch: (typed.append(ch), ActionResult(True, "ok"))[1]
        set_platform_adapter(fake_adapter)

        ks = KillSwitch()
        typer = LiveTyper(kill_switch=ks, min_delay_ms=1, max_delay_ms=2)

        # Even if enter_mode='countdown' is passed, Tier 3 MUST NOT press Enter!
        res = typer.type_command("sudo systemctl restart foo", risk_tier=3, enter_mode="countdown", countdown_seconds=0.5)
        self.assertTrue(res.ok)
        self.assertEqual(res.status, "awaiting_enter")
        self.assertFalse(res.enter_sent)
        self.assertNotIn("\n", typed)
        self.assertEqual("".join(typed), "sudo systemctl restart foo")
        fake_adapter.set_clipboard_text.assert_not_called()
        fake_adapter.get_clipboard_text.assert_not_called()

    def test_double_esc_mid_typing_aborts_immediately_and_releases_modifiers(self):
        from core.kill_switch import KillSwitch
        from core.live_typer import LiveTyper
        from core.platform import set_platform_adapter
        from core.platform.base import ActionResult

        logs = []
        ks = KillSwitch()
        ks.register_log_callback(logs.append)
        ks.arm()

        typed = []
        fake_adapter = mock.MagicMock()
        fake_adapter.get_typing_diagnostics.return_value = {"ready": True, "backend": "fake", "message": "ok", "setup_hint": ""}

        def _fake_type_char(ch):
            typed.append(ch)
            if len(typed) == 5:
                # Rapid double-Esc press (0.08s avoids Windows ~15.6ms timer jitter dropping below 0.02s debounce)
                ks.notify_escape_press()
                time.sleep(0.08)
                ks.notify_escape_press()
            return ActionResult(True, "ok")

        fake_adapter.type_char.side_effect = _fake_type_char
        set_platform_adapter(fake_adapter)

        typer = LiveTyper(kill_switch=ks, min_delay_ms=15, max_delay_ms=20)
        res = typer.type_command("echo hello_world_this_is_long", risk_tier=2, enter_mode="countdown")
        self.assertFalse(res.ok)
        self.assertEqual(res.status, "aborted")
        self.assertEqual(res.chars_typed, 5)
        fake_adapter.release_modifiers.assert_called()
        self.assertTrue(any("Typing stopped (Esc x2)" in m for m in logs))

    def test_tier2_countdown_completes_when_uninterrupted(self):
        from core.kill_switch import KillSwitch
        from core.live_typer import LiveTyper
        from core.platform import set_platform_adapter
        from core.platform.base import ActionResult

        typed = []
        fake_adapter = mock.MagicMock()
        fake_adapter.get_typing_diagnostics.return_value = {"ready": True, "backend": "fake", "message": "ok", "setup_hint": ""}
        fake_adapter.type_char.side_effect = lambda ch: (typed.append(ch), ActionResult(True, "ok"))[1]
        set_platform_adapter(fake_adapter)

        typer = LiveTyper(kill_switch=KillSwitch(), min_delay_ms=1, max_delay_ms=2)
        res = typer.type_command("pip install pytest", risk_tier=2, enter_mode="countdown", countdown_seconds=0.5)
        self.assertTrue(res.ok)
        self.assertEqual(res.status, "completed")
        self.assertTrue(res.enter_sent)
        self.assertEqual(typed[-1], "\n")

    def test_blocked_input_falls_back_to_hud_without_clipboard_pollution(self):
        from core.kill_switch import KillSwitch
        from core.live_typer import LiveTyper
        from core.platform import set_platform_adapter

        fake_adapter = mock.MagicMock()
        fake_adapter.get_typing_diagnostics.return_value = {
            "ready": False,
            "backend": "hud_fallback",
            "message": "Win32 SendInput unavailable or blocked by UIPI",
            "setup_hint": "Run elevated or copy command from HUD.",
        }
        set_platform_adapter(fake_adapter)

        typer = LiveTyper(kill_switch=KillSwitch())
        res = typer.type_command("Get-Location", risk_tier=2)
        self.assertFalse(res.ok)
        self.assertEqual(res.status, "fallback_hud")
        self.assertIn("HUD", res.setup_hint)
        fake_adapter.set_clipboard_text.assert_not_called()


class TestTerminalAgentLoopAndUI(unittest.TestCase):
    def test_diagnose_plan_execute_verify_and_max_retries_with_bak_backup(self):
        from core.kill_switch import KillSwitch
        from core.live_typer import LiveTypeResult, LiveTyper
        from core.terminal_agent import DiagnosticResult, TerminalAgent, backup_config_files
        from core.platform.base import ActionResult

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "user.conf"
            cfg.write_text("port=8000\n", encoding="utf-8")

            baks = backup_config_files([str(cfg)], cwd=tmp)
            self.assertEqual(len(baks), 1)
            self.assertTrue(Path(baks[0]).exists())

            ctrl = mock.MagicMock()
            ctrl.ensure_terminal_ready.return_value = ActionResult(True, "Focused terminal")
            ks = KillSwitch()
            typer = mock.MagicMock(spec=LiveTyper)
            typer.type_command.return_value = LiveTypeResult(
                ok=True, status="completed", command="echo fix", chars_typed=8, total_chars=8, enter_sent=True
            )

            agent = TerminalAgent(kill_switch=ks, controller=ctrl, typer=typer)
            # Mock AI plans + failing verify + passive env/context to assert 3-retry cap without touching host clipboard
            fake_adapter = mock.MagicMock()
            fake_adapter.detect_terminals.return_value = [{"id": "pwsh", "name": "PowerShell", "bin": "pwsh.exe"}]
            fake_adapter.get_typing_diagnostics.return_value = {"ready": True, "backend": "win32_sendinput", "message": "ok", "setup_hint": ""}
            fake_adapter.get_active_window.return_value = mock.Mock(display_label="PowerShell", title="PowerShell")
            fake_adapter.get_clipboard_text.return_value = ""
            from core.platform import set_platform_adapter
            set_platform_adapter(fake_adapter)
            try:
                with mock.patch.object(agent, "_plan_diagnostics", return_value=[f'"{sys.executable}" --version']), \
                     mock.patch.object(agent, "_plan_fix", return_value={
                         "resolved": False,
                         "diagnosis": "Test failure",
                         "command": "echo attempt",
                         "explanation": "Trying fix",
                         "rollback_note": "",
                         "target_files": [],
                         "verify_command": f'"{sys.executable}" --version',
                     }), \
                     mock.patch.object(agent, "_verify_outcome", return_value=(False, DiagnosticResult(False, "check", 1, "", "still failing", 5))):
                    out = agent.diagnose_and_fix("Fix persistent failure", cwd=tmp, max_retries=3)
                    self.assertFalse(out["ok"])
                    self.assertEqual(out["status"], "max_retries_reached")
                    self.assertEqual(out["attempts"], 3)
                    self.assertEqual(typer.type_command.call_count, 3)
            finally:
                set_platform_adapter(None)

    def test_terminal_action_discovery_and_hud_card_offscreen(self):
        from core.action_loader import discover_actions
        reg = discover_actions(ROOT / "actions")
        self.assertTrue(reg.has("terminal_agent"))

        # Verify TerminalExecutionCard updates cleanly on offscreen Qt
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        import ui
        from core.terminal_agent import TerminalExecutionSnapshot

        app = QApplication.instance() or QApplication([])
        card = ui.TerminalExecutionCard()
        card.apply_snapshot(TerminalExecutionSnapshot(
            phase="AWAITING ENTER",
            command="sudo systemctl restart bluetooth",
            risk_tier=3,
            risk_badge="PRIVILEGED",
            explanation="Restart system Bluetooth daemon",
            rollback_note="Re-run with start/stop if device fails to pair.",
        ))
        self.assertEqual(card._risk_badge.text(), "PRIVILEGED")
        self.assertIn("sudo systemctl restart bluetooth", card._cmd_lbl.text())
        card.close()
        card.deleteLater()
        app.processEvents()


if __name__ == "__main__":
    unittest.main(verbosity=2)
