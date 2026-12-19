"""
tests/test_master_upgrade.py — End-to-end tests for BT-7274 Master Architecture Upgrade:
- Seamless Structured Long-Term Memory & Continuity Engine (SQLite WAL + FTS5, v1->v2 migration, secret filter, in-place merge/contradiction overwrite, negative rules, two-stage recall)
- Zero Session Switcher clutter in HUD UI
- Adaptive Intent Router (5 modes, tool filtering, syntax self-check, vision resilience)
- Self-Hiding Screen & CTX helpers (PID exclusion, WDA_EXCLUDEFROMCAPTURE, capture pruning)
- Zero-popup direct typing (no-auto-execute, terminal guard, code_safe_indent, <20ms Esc x2 abort)
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("BT_DISABLE_BG_METRICS", "1")


class TestMemoryEngine(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "memory.db"

    def tearDown(self):
        self._tmp.cleanup()

    def test_structured_persistence_and_continuity_across_restart(self):
        from core.memory_engine import MemoryEngine

        eng1 = MemoryEngine(db_path=self.db_path)
        self.assertTrue(eng1.fts_enabled)
        rec, st = eng1.upsert_memory(
            "topics/quantum_mechanics",
            "Studying quantum mechanics and Schrödinger equation",
            pinned=True,
        )
        self.assertIsNotNone(rec)
        self.assertEqual(st, "created")
        self.assertEqual(rec.memory_id, "topics/quantum_mechanics")

        ok = eng1.append_recent_context(
            "Worked on fixing cv2 packaging in bt-7274",
            topic="bt-7274",
            app_context="VS Code",
        )
        self.assertTrue(ok)

        # Reopen fresh instance simulating full restart
        eng2 = MemoryEngine(db_path=self.db_path)
        self.assertTrue(eng2.fts_enabled)
        found = eng2.search_memories("quantum")
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].memory_id, "topics/quantum_mechanics")
        self.assertTrue(found[0].pinned)

        # Continuity digest persists across restart
        recent = eng2.get_recent_context(limit=5)
        self.assertEqual(len(recent), 1)
        self.assertIn("cv2 packaging", recent[0]["summary"])

        # Pin toggle and delete
        self.assertTrue(eng2.set_pinned("topics/quantum_mechanics", False))
        self.assertFalse(eng2.get_memory("topics/quantum_mechanics").pinned)
        self.assertTrue(eng2.delete_memory("topics/quantum_mechanics"))
        self.assertIsNone(eng2.get_memory("topics/quantum_mechanics"))
        self.assertEqual(eng2.search_memories("quantum"), [])

    def test_legacy_v1_schema_migration_drops_sessions_and_secrets(self):
        from core.memory_engine import MemoryEngine

        conn = sqlite3.connect(str(self.db_path))
        conn.executescript(
            """
            CREATE TABLE sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT,
                mode TEXT,
                created_at REAL,
                updated_at REAL,
                rolling_summary TEXT
            );
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id INTEGER,
                role TEXT,
                content TEXT,
                created_at REAL
            );
            CREATE TABLE memories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category TEXT,
                topic_key TEXT,
                content TEXT,
                confidence REAL,
                pinned INTEGER,
                source_session_id INTEGER,
                created_at REAL,
                updated_at REAL
            );
            """
        )
        now = time.time()
        conn.execute(
            "INSERT INTO sessions(title, mode, created_at, updated_at, rolling_summary) VALUES (?, ?, ?, ?, ?)",
            ("Old Session", "CODING", now, now, "old"),
        )
        conn.execute(
            "INSERT INTO messages(session_id, role, content, created_at) VALUES (1, 'user', 'Fixed parser import path', ?)",
            (now,),
        )
        conn.execute(
            "INSERT INTO messages(session_id, role, content, created_at) VALUES (1, 'user', 'password=SuperSecretPassword99', ?)",
            (now,),
        )
        conn.execute(
            "INSERT INTO memories(category, topic_key, content, confidence, pinned, source_session_id, created_at, updated_at) "
            "VALUES ('profile', 'stack', 'Stack: Python and Rust', 1.0, 1, 1, ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO memories(category, topic_key, content, confidence, pinned, source_session_id, created_at, updated_at) "
            "VALUES ('project', 'bt_7274', 'Building BT-7274 desktop assistant', 0.9, 0, 1, ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO memories(category, topic_key, content, confidence, pinned, source_session_id, created_at, updated_at) "
            "VALUES ('profile', 'leak', 'my key is AIzaSyD1234567890abcdefghij123456', 1.0, 0, 1, ?, ?)",
            (now, now),
        )
        conn.commit()
        conn.close()

        eng = MemoryEngine(db_path=self.db_path)
        self.assertTrue(eng.fts_enabled)
        # Obsolete tables removed
        check = sqlite3.connect(str(self.db_path))
        tables = {
            r[0] for r in check.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        check.close()
        self.assertNotIn("sessions", tables)
        self.assertNotIn("messages", tables)
        self.assertIn("recent_context", tables)

        # Valid memories migrated and searchable via FTS5
        prof = eng.get_memory("profile/main")
        self.assertIsNotNone(prof)
        self.assertIn("Python and Rust", prof.content)
        self.assertNotIn("AIza", prof.content)
        proj = eng.search_memories("BT-7274")
        self.assertEqual(len(proj), 1)
        self.assertEqual(proj[0].memory_id, "projects/bt_7274")

        # Secret message dropped, valid message moved to recent_context
        recent = eng.get_recent_context(limit=10)
        self.assertEqual(len(recent), 1)
        self.assertIn("parser import path", recent[0]["summary"])
        self.assertNotIn("SuperSecret", recent[0]["summary"])

    def test_in_place_merge_contradiction_overwrite_and_secret_redaction(self):
        from core.memory_engine import MemoryEngine, redact_and_filter

        eng = MemoryEngine(db_path=self.db_path)
        r1, s1 = eng.upsert_memory("preferences/style", "Preferred editor: VS Code")
        r2, s2 = eng.upsert_memory("preferences/style", "Preferred editor: Neovim")
        self.assertEqual(s1, "created")
        self.assertEqual(s2, "updated")
        self.assertEqual(r1.memory_id, r2.memory_id)
        all_ed = eng.search_memories("editor", prefix="preferences/")
        self.assertEqual(len(all_ed), 1)
        self.assertIn("Neovim", all_ed[0].content)
        self.assertNotIn("VS Code", all_ed[0].content)
        self.assertEqual(len(all_ed[0].content.splitlines()), 1)

        # Secret rejection
        for secret in (
            "my api key is AIzaSyD1234567890abcdefghij123456",
            "token = sk-1234567890abcdef1234567890",
            "password=SuperSecretPass123",
            "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload.sig",
            "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==",
        ):
            rec, status = eng.upsert_memory("profile/main", secret)
            self.assertIsNone(rec, msg=f"Secret should be blocked: {secret}")
            self.assertTrue(status.startswith("rejected:"), status)

        # Traceback / noise rejection
        cleaned, reason = redact_and_filter("Traceback (most recent call last):\n  File 'a.py', line 1")
        self.assertEqual(cleaned, "")
        self.assertTrue(bool(reason))

    def test_commands_forget_never_do_and_two_stage_recall_budget(self):
        from core.memory_engine import MemoryEngine

        eng = MemoryEngine(db_path=self.db_path)
        r_pin = eng.handle_memory_command("Remember that I prefer concise answers")
        self.assertIn("Saved under `preferences/style`", r_pin)
        r_list = eng.handle_memory_command("What do you remember about me?")
        self.assertIn("concise", r_list.lower())

        eng.append_recent_context("Pilot prefers concise answers in chat", topic="style")
        r_fgt = eng.handle_memory_command("Forget about concise answers")
        self.assertIn("Forgotten", r_fgt)
        self.assertIn("do-not-repeat rule", r_fgt)
        never_rule = eng.get_memory("rules/never_do")
        self.assertIsNotNone(never_rule)
        self.assertIn("concise answers", never_rule.content.lower())
        self.assertIsNone(eng.get_memory("preferences/style"))
        self.assertEqual(eng.get_recent_context(limit=5), [])

        # Do-not-repeat rule prevents re-learning & re-surfacing
        eng.consolidate_turn("I prefer concise answers", "Okay.")
        self.assertIsNone(eng.get_memory("preferences/style"))

        # Secret command refused
        r_sec = eng.handle_memory_command("Remember that my key is sk-abcdef1234567890abcdef")
        self.assertIn("secret", r_sec.lower())

        # Natural turn consolidation + two-stage selective recall
        eng.consolidate_turn(
            "My name is Jack and I'm building bt-7274 using Python. I use Neovim.",
            "Ready to help with BT-7274.",
            active_ctx="VS Code - bt-7274",
        )
        eng.upsert_memory("topics/cooking", "Favorite recipe: pasta carbonara")
        eng.upsert_memory("projects/parser", "AST parser handles Python expressions")

        sys_p = eng.recall_for_prompt(
            user_query="parser AST bug",
            active_ctx="bt-7274",
            base_system_prompt="BASE",
            total_token_budget=1536,
            max_topic_matches=2,
        )
        self.assertIn("BASE", sys_p)
        self.assertIn("Never say 'according to my memory database'", sys_p)
        self.assertIn("Jack", sys_p)
        self.assertIn("Neovim", sys_p)
        self.assertIn("projects/parser", sys_p)
        self.assertNotIn("carbonara", sys_p)
        self.assertIn("[RECENT WORK CONTINUITY]", sys_p)

    def test_no_session_switcher_in_hud_ui(self):
        ui_text = (Path(__file__).resolve().parent.parent / "ui.py").read_text(encoding="utf-8")
        for forbidden in (
            "Session Switcher",
            "SESSIONS",
            "_toggle_session_switcher",
            "btn_sess",
            "SessionSwitcher",
            "list_sessions",
            "create_session",
            "delete_session",
            "get_session_messages",
            "update_memory_by_id",
            "delete_memory_by_id",
        ):
            self.assertNotIn(forbidden, ui_text, msg=f"Obsolete symbol still in ui.py: {forbidden}")


class TestIntentRouterAndCaptureGuards(unittest.TestCase):
    def test_five_modes_tool_filter_syntax_and_vision(self):
        from core.intent_router import (
            MODE_CODING,
            MODE_DOCS,
            MODE_GENERAL,
            MODE_STUDY,
            MODE_TERMINAL,
            classify_intent,
            filter_tools_for_mode,
            model_supports_vision,
            verify_code_syntax,
        )

        self.assertEqual(classify_intent("Fix this Python traceback in app.py").mode, MODE_CODING)
        self.assertEqual(classify_intent("Check my steps on this physics integral homework").mode, MODE_STUDY)
        self.assertEqual(classify_intent("Run systemctl status on bash terminal").mode, MODE_TERMINAL)
        self.assertEqual(classify_intent("Create a 6-slide pptx presentation report").mode, MODE_DOCS)
        self.assertEqual(classify_intent("Good morning BT").mode, MODE_GENERAL)

        decls = [{"name": "code_helper"}, {"name": "create_pptx"}, {"name": "weather_report"}]
        coding_tools = filter_tools_for_mode(decls, MODE_CODING)
        self.assertEqual([t["name"] for t in coding_tools], ["code_helper"])

        with tempfile.TemporaryDirectory() as td:
            good_py = Path(td) / "ok.py"
            bad_py = Path(td) / "bad.py"
            good_py.write_text("x = 1 + 2\n", encoding="utf-8")
            bad_py.write_text("def broken(:\n", encoding="utf-8")
            self.assertTrue(verify_code_syntax(good_py)[0])
            self.assertFalse(verify_code_syntax(bad_py)[0])

            bad_json = Path(td) / "bad.json"
            bad_json.write_text("{bad}", encoding="utf-8")
            self.assertFalse(verify_code_syntax(bad_json)[0])

        self.assertTrue(model_supports_vision("gemini", "gemini-2.5-flash"))
        self.assertTrue(model_supports_vision("ollama", "qwen2.5-vl:7b"))
        self.assertFalse(model_supports_vision("ollama", "llama3.2:3b"))

    def test_self_window_terminal_detect_prune_and_wda(self):
        from core.context_router import is_self_window, is_terminal_window
        from core.platform.base import ActiveWindowInfo, prune_capture_files
        from core.platform.windows import WindowsPlatformAdapter

        own_pid_win = ActiveWindowInfo(title="Random Custom Title", pid=os.getpid())
        self.assertTrue(is_self_window(own_pid_win))
        ext_win = ActiveWindowInfo(title="notes.py - Visual Studio Code", app_name="code", pid=os.getpid() + 999)
        self.assertFalse(is_self_window(ext_win))
        self.assertTrue(is_terminal_window(ActiveWindowInfo(title="user@host", app_name="konsole")))
        self.assertTrue(is_terminal_window(ActiveWindowInfo(title="Windows PowerShell", app_name="wt.exe")))
        self.assertFalse(is_terminal_window(ext_win))

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            for i in range(15):
                p = d / f"cap_{i:02d}.jpg"
                p.write_bytes(b"img")
                os.utime(p, (1000 + i, 1000 + i))
            removed = prune_capture_files(d, keep_max=10)
            self.assertEqual(removed, 5)
            self.assertEqual(len(list(d.glob("*.jpg"))), 10)

        fake_u32 = mock.Mock()
        fake_u32.SetWindowDisplayAffinity.return_value = 1
        win_adapter = WindowsPlatformAdapter()
        with mock.patch("core.platform.windows.sys.platform", "win32"), \
             mock.patch.object(win_adapter, "_user32", return_value=fake_u32):
            self.assertTrue(win_adapter.set_window_exclude_from_capture(12345, True))
            fake_u32.SetWindowDisplayAffinity.assert_called_with(12345, 0x00000011)


class TestZeroPopupSafeTypingAndKillSwitch(unittest.TestCase):
    def test_no_auto_execute_terminal_guard_and_code_safe_indent(self):
        from core.kill_switch import KillSwitch
        from core.live_typer import LiveTyper
        from core.platform.base import ActionResult

        typed: list[str] = []
        fake_adapter = mock.Mock()
        fake_adapter.get_typing_diagnostics.return_value = {"ready": True, "backend": "mock", "message": "ok", "setup_hint": ""}
        fake_adapter.set_clipboard_text.side_effect = AssertionError("Clipboard must never be touched!")
        fake_adapter.type_char.side_effect = lambda ch: (typed.append(ch), ActionResult(True, "ok"))[1]
        fake_adapter.release_modifiers.return_value = ActionResult(True, "ok")

        ks = KillSwitch()
        with mock.patch("core.live_typer.get_platform_adapter", return_value=fake_adapter):
            typer = LiveTyper(kill_switch=ks, min_delay_ms=1, max_delay_ms=2)

            # 1. Trailing CR/LF stripped & Enter never sent when allow_execute=False
            res = typer.type_prose("echo hello\r\n\n", press_enter=True, allow_execute=False)
            self.assertTrue(res.ok)
            self.assertFalse(res.enter_sent)
            self.assertEqual("".join(typed), "echo hello")

            # 2. Terminal target collapses embedded newlines so partial commands never auto-run
            typed.clear()
            res_t = typer.type_prose("ls -la\npwd\n", allow_execute=False, target_is_terminal=True)
            self.assertTrue(res_t.ok)
            self.assertNotIn("\n", "".join(typed))
            self.assertEqual("".join(typed), "ls -la ; pwd")

            # 3. code_safe_indent trims duplicate leading indentation already supplied by editor
            typed.clear()
            code = "def f():\n    x = 1\n    y = 2\n"
            res_c = typer.type_prose(code, allow_execute=False, code_safe_indent=True)
            self.assertTrue(res_c.ok)
            self.assertEqual("".join(typed), "def f():\n    x = 1\ny = 2")

    def test_double_esc_mid_typing_restores_hud_and_releases_modifiers(self):
        from core.cross_app_bridge import type_into_active_app
        from core.kill_switch import KillSwitch
        from core.platform.base import ActionResult, ActiveWindowInfo

        typed: list[str] = []
        released: list[bool] = []
        hidden: list[bool] = []
        restored: list[bool] = []

        bt_win = ActiveWindowInfo(title="SRS // BT-7274", pid=os.getpid())
        ext_win = ActiveWindowInfo(title="editor.py - VS Code", app_name="code", pid=os.getpid() + 555)
        state = {"win": bt_win}

        fake_adapter = mock.Mock()
        fake_adapter.get_typing_diagnostics.return_value = {"ready": True, "backend": "mock", "message": "ok", "setup_hint": ""}
        fake_adapter.get_active_window.side_effect = lambda: state["win"]
        fake_adapter.window_action.side_effect = lambda act, tgt: state.__setitem__("win", ext_win)
        fake_adapter.type_char.side_effect = lambda ch: (typed.append(ch), ActionResult(True, "ok"))[1]
        fake_adapter.release_modifiers.side_effect = lambda: (released.append(True), ActionResult(True, "ok"))[1]
        fake_adapter.set_clipboard_text.side_effect = AssertionError("Clipboard must never be touched!")

        ks = KillSwitch()
        logs: list[str] = []
        ks.register_log_callback(logs.append)

        def _fire_esc():
            time.sleep(0.24)
            ks.notify_escape_press()
            time.sleep(0.08)
            ks.notify_escape_press()

        t = threading.Thread(target=_fire_esc, daemon=True)
        with mock.patch("core.cross_app_bridge.get_platform_adapter", return_value=fake_adapter), \
             mock.patch("core.cross_app_bridge.get_kill_switch", return_value=ks), \
             mock.patch("core.live_typer.get_platform_adapter", return_value=fake_adapter), \
             mock.patch("core.platform.get_platform_adapter", return_value=fake_adapter), \
             mock.patch("core.context_router.get_last_external_context", return_value={"app_name": "code", "title": ext_win.title}), \
             mock.patch.object(ks, "start_listener", return_value="mock"):
            t.start()
            res = type_into_active_app(
                "x = 1\n" * 60,
                allow_execute=False,
                min_delay_ms=15,
                max_delay_ms=20,
                on_hide_hud=lambda: hidden.append(True),
                on_restore_hud=lambda: restored.append(True),
            )
            t.join(timeout=1.0)

        self.assertEqual(hidden, [True])
        self.assertEqual(restored, [True])
        self.assertEqual(res["status"], "aborted")
        self.assertEqual(res["message"], "Typing stopped (Esc x2)")
        self.assertTrue(0 < res["chars_typed"] < res["total_chars"])
        self.assertTrue(released)
        self.assertTrue(any("Typing stopped (Esc x2)" in m for m in logs))


if __name__ == "__main__":
    unittest.main()
