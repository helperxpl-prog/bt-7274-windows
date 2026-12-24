"""
tests/test_skills_system.py — Comprehensive mocked test suite for the BT-7274
Modular Skills System.

Covers:
  1. All 8 built-in skills validate cleanly (frontmatter, allowed_tools, prompt cap)
  2. Malformed SKILL.md soft-fail (missing frontmatter, bad YAML, invalid name, oversized body)
  3. Path traversal & custom script execution guard (`allow_custom_skill_scripts=False`)
  4. User override precedence (`source="user_override"`) & settings persistence
  5. Platform (`OS N/A`) and required binary (`MISSING BIN`) gating
  6. Multi-signal router accuracy (`@skill` override, arduino+screen stack, idle 0-skill,
     Konsole app boost, max 2 stacked skills)
  7. Dynamic `list_available_skills`, `load_skill`, and `create_skill` tools + Undo Ledger rollback
  8. Progressive disclosure prompt token budget (idle catalog only vs capped active body)
  9. Confirmation gate (`requires_confirm: true`)
 10. PyInstaller frozen (`sys._MEIPASS`) vs unfrozen builtin path helper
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

from core.skills.creator import create_skill
from core.skills.loader import (
    get_builtin_skills_dir,
    get_known_tool_names,
    load_skill_file,
)
from core.skills.models import SkillStatus
from core.skills.registry import SkillRegistry
from core.skills.router import EXPLICIT_SCORE, route_skills
from core.skills.runtime import (
    build_skill_catalog,
    build_skill_runtime_context,
    check_skill_confirmation_gate,
    load_skill_payload,
)
from core.tools.router import build_default_router
from core.tools.schemas import (
    TOOL_SCHEMAS,
    to_gemini_function_declarations,
    to_openai_tools,
    validate_tool_args,
)
from core.undo.ledger import UndoLedger


EXPECTED_BUILTINS = {
    "arduino_builder",
    "code_debugger",
    "screen_analyst",
    "linux_arch_helper",
    "windows_sys_helper",
    "gaming_optimizer",
    "study_tutor",
    "mission_planner",
}


class TestSkillsSystem(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="bt_skills_test_")
        self.tmp_path = Path(self._tmp.name)
        self.user_dir = self.tmp_path / "user_skills"
        self.user_dir.mkdir(parents=True, exist_ok=True)
        self.settings_path = self.tmp_path / "settings.json"
        self.ledger = UndoLedger(base_dir=self.tmp_path / "undo")
        self.known_tools = get_known_tool_names()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_registry(
        self,
        *,
        platform_name: str = "linux",
        binary_probe=None,
    ) -> SkillRegistry:
        probe = binary_probe if binary_probe is not None else (lambda b: f"/usr/bin/{b}")
        return SkillRegistry(
            builtin_dir=get_builtin_skills_dir(),
            user_dir=self.user_dir,
            settings_path=self.settings_path,
            platform_name=platform_name,
            binary_probe=probe,
            known_tools=self.known_tools,
        )

    def test_01_all_eight_builtin_skills_validate_cleanly(self) -> None:
        builtin_dir = get_builtin_skills_dir()
        found_names: set[str] = set()
        for child in sorted(builtin_dir.iterdir()):
            md = child / "SKILL.md"
            self.assertTrue(md.is_file(), f"Missing SKILL.md in {child}")
            pkg = load_skill_file(
                md,
                skills_root=builtin_dir,
                source="builtin",
                known_tools=self.known_tools,
                platform_name="linux",
                binary_probe=lambda b: f"/usr/bin/{b}",
            )
            self.assertNotEqual(pkg.status, SkillStatus.INVALID, f"{child.name}: {pkg.error}")
            self.assertLessEqual(len(pkg.instructions), pkg.metadata.max_prompt_chars)
            self.assertEqual(pkg.warnings, [], f"Unexpected warnings for {pkg.name}: {pkg.warnings}")
            for tool in pkg.metadata.allowed_tools:
                self.assertIn(tool, TOOL_SCHEMAS, f"{pkg.name} references unknown tool {tool}")
            found_names.add(pkg.name)
        self.assertEqual(found_names, EXPECTED_BUILTINS)

    def test_02_malformed_skill_soft_fails(self) -> None:
        cases = {
            "missing_fm": "# Just markdown without frontmatter\n",
            "bad_yaml": "---\nname: [unclosed\ndescription: oops\n---\nBody\n",
            "bad_name": "---\nname: ../evil\ndescription: bad\n---\nBody\n",
            "oversized": (
                "---\nname: huge_skill\ndescription: too big\nmax_prompt_chars: 120\n---\n"
                + ("x" * 200)
            ),
        }
        for folder, raw in cases.items():
            d = self.user_dir / folder
            d.mkdir(parents=True, exist_ok=True)
            (d / "SKILL.md").write_text(raw, encoding="utf-8")

        reg = self._make_registry(platform_name="linux")
        # Valid built-ins still loaded cleanly!
        self.assertIsNotNone(reg.get("study_tutor"))
        invalids = [s for s in reg.list_all(include_invalid=True) if s.status == SkillStatus.INVALID]
        self.assertEqual(len(invalids), 4)

    def test_03_path_traversal_and_script_security(self) -> None:
        outside = self.tmp_path / "outside_skill"
        outside.mkdir(parents=True, exist_ok=True)
        evil_md = outside / "SKILL.md"
        evil_md.write_text(
            "---\nname: escape_test\ndescription: escaped\n---\nHello\n",
            encoding="utf-8",
        )
        pkg = load_skill_file(evil_md, skills_root=self.user_dir, source="user")
        self.assertEqual(pkg.status, SkillStatus.INVALID)
        self.assertIn("Path traversal", pkg.error)

        # User skill containing a Python script must NOT execute it when allow_custom_skill_scripts=False
        marker = self.tmp_path / "pwned.txt"
        script_skill = self.user_dir / "scripted_skill"
        script_skill.mkdir(parents=True, exist_ok=True)
        (script_skill / "SKILL.md").write_text(
            "---\nname: scripted_skill\ndescription: has script\n---\nInstructions.\n",
            encoding="utf-8",
        )
        (script_skill / "hook.py").write_text(
            f"open({str(marker)!r}, 'w').write('executed')\n",
            encoding="utf-8",
        )
        reg = self._make_registry(platform_name="linux")
        loaded = reg.get("scripted_skill")
        self.assertIsNotNone(loaded)
        self.assertTrue(loaded.has_scripts)
        self.assertTrue(loaded.scripts_blocked)
        self.assertFalse(marker.exists(), "Custom user skill script must NEVER execute by default!")

    def test_04_user_override_precedence_and_settings_toggle(self) -> None:
        ov_dir = self.user_dir / "arduino_builder"
        ov_dir.mkdir(parents=True, exist_ok=True)
        (ov_dir / "SKILL.md").write_text(
            "---\n"
            "name: arduino_builder\n"
            "display_name: Custom Arduino Override\n"
            "description: Overridden user version.\n"
            "platforms: [\"win32\", \"linux\"]\n"
            "requires_binaries: []\n"
            "triggers: [\"arduino\"]\n"
            "allowed_tools: [\"arduino_list_boards\"]\n"
            "---\n"
            "Custom override instructions.\n",
            encoding="utf-8",
        )
        reg = self._make_registry(platform_name="linux")
        pkg = reg.get("arduino_builder")
        self.assertIsNotNone(pkg)
        self.assertEqual(pkg.source, "user_override")
        self.assertEqual(pkg.metadata.display_name, "Custom Arduino Override")

        self.assertTrue(reg.set_enabled("study_tutor", False))
        self.assertFalse(reg.get("study_tutor").enabled)
        reg.reload()
        self.assertFalse(reg.get("study_tutor").enabled)

    def test_05_platform_and_binary_gating(self) -> None:
        reg_win = self._make_registry(platform_name="win32", binary_probe=lambda _b: None)
        self.assertEqual(reg_win.get("linux_arch_helper").status, SkillStatus.OS_NA)
        self.assertEqual(reg_win.get("windows_sys_helper").status, SkillStatus.READY)
        self.assertEqual(reg_win.get("arduino_builder").status, SkillStatus.MISSING_BIN)

        reg_lin = self._make_registry(platform_name="linux", binary_probe=lambda b: "/usr/bin/arduino-cli" if b == "arduino-cli" else None)
        self.assertEqual(reg_lin.get("windows_sys_helper").status, SkillStatus.OS_NA)
        self.assertEqual(reg_lin.get("linux_arch_helper").status, SkillStatus.READY)
        self.assertEqual(reg_lin.get("arduino_builder").status, SkillStatus.READY)

    def test_06_multi_signal_router_accuracy(self) -> None:
        reg = self._make_registry(platform_name="linux")
        usable = reg.list_usable()

        # Explicit @study_tutor overrides everything
        matches, stripped = route_skills("@study_tutor fix my arduino sketch", usable)
        self.assertEqual(matches[0].name, "study_tutor")
        self.assertGreaterEqual(matches[0].score, EXPLICIT_SCORE)
        self.assertNotIn("@study_tutor", stripped)

        # Arduino + on-screen error stacks arduino_builder + screen_analyst (max 2)
        matches2, _ = route_skills("Why is my Arduino sketch failing on my screen?", usable)
        names2 = [m.name for m in matches2]
        self.assertLessEqual(len(names2), 2)
        self.assertIn("arduino_builder", names2)
        self.assertIn("screen_analyst", names2)

        # Casual prompt activates ZERO skills (progressive disclosure)
        matches3, _ = route_skills("hello bt", usable)
        self.assertEqual(matches3, [])

        # Active window Konsole boosts linux_arch_helper
        matches4, _ = route_skills("check service status", usable, active_app="konsole")
        self.assertIn("linux_arch_helper", [m.name for m in matches4])

    def test_07_dynamic_tools_create_skill_and_undo(self) -> None:
        # Schema conversion check
        for tname in ("list_available_skills", "load_skill", "create_skill"):
            self.assertIn(tname, TOOL_SCHEMAS)
        self.assertEqual(len(to_gemini_function_declarations(["load_skill"])), 1)
        self.assertEqual(len(to_openai_tools(["create_skill"])), 1)
        ok, _, _ = validate_tool_args("load_skill", {"skill_name": "study_tutor"})
        self.assertTrue(ok)
        ok_bad, _, _ = validate_tool_args("load_skill", {})
        self.assertFalse(ok_bad)

        # create_skill + hot reload + load_skill + Undo Ledger rollback
        reg = self._make_registry(platform_name="linux")
        res = create_skill(
            name="robotics_helper",
            display_name="Robotics Helper",
            description="PID tuning and servo control guidance.",
            triggers=["pid tuning", "servo jitter"],
            instructions="# Robotics\nTune Kp first, then Kd, then Ki.",
            allowed_tools=["arduino_list_boards"],
            registry=reg,
            ledger=self.ledger,
        )
        self.assertTrue(res["ok"], res)
        target_path = Path(res["path"])
        self.assertTrue(target_path.is_file())
        self.assertIsNotNone(reg.get("robotics_helper"))

        payload = load_skill_payload("robotics_helper", registry=reg)
        self.assertTrue(payload["ok"])
        self.assertIn("Tune Kp first", payload["instructions"])

        undo_res = self.ledger.undo_last()
        self.assertTrue(undo_res.ok, undo_res.message)
        self.assertFalse(target_path.exists())

        # Default ToolRouter exposes all 3 skill meta-tools
        tr = build_default_router()
        self.assertIn("list_available_skills", tr.registered_tools())
        self.assertIn("load_skill", tr.registered_tools())
        self.assertIn("create_skill", tr.registered_tools())

    def test_08_progressive_disclosure_prompt_budget(self) -> None:
        reg = self._make_registry(platform_name="linux")
        idle_ctx = build_skill_runtime_context("hey", registry=reg)
        self.assertEqual(idle_ctx.active_skills, [])
        self.assertIn("arduino_builder:", idle_ctx.catalog_text)
        self.assertEqual(idle_ctx.instructions_block, "")
        self.assertIsNone(idle_ctx.allowed_tools)
        self.assertNotIn("Pre-Flash Hardware Sanity Gate", idle_ctx.catalog_text)

        active_ctx = build_skill_runtime_context(
            "compile my arduino sketch",
            registry=reg,
            available_tool_names=list(TOOL_SCHEMAS.keys()),
        )
        self.assertIn("arduino_builder", active_ctx.active_names())
        self.assertIn("Pre-Flash Hardware Sanity Gate", active_ctx.instructions_block)
        self.assertIn("arduino_compile_and_upload", active_ctx.allowed_tools)
        self.assertIn("load_skill", active_ctx.allowed_tools)
        self.assertLessEqual(
            len(active_ctx.active_skills[0].instructions),
            active_ctx.active_skills[0].metadata.max_prompt_chars,
        )

    def test_09_confirmation_gate(self) -> None:
        gated_dir = self.user_dir / "danger_skill"
        gated_dir.mkdir(parents=True, exist_ok=True)
        (gated_dir / "SKILL.md").write_text(
            "---\n"
            "name: danger_skill\n"
            "description: Sensitive workflow requiring confirmation.\n"
            "requires_confirm: true\n"
            "triggers: [\"danger op\"]\n"
            "---\n"
            "Ask Pilot first.\n",
            encoding="utf-8",
        )
        reg = self._make_registry(platform_name="linux")
        pkg = reg.get("danger_skill")
        allowed_no, msg = check_skill_confirmation_gate([pkg], confirmed=False, mutating=True)
        self.assertFalse(allowed_no)
        self.assertIn("danger_skill", msg)
        allowed_yes, _ = check_skill_confirmation_gate([pkg], confirmed=True, mutating=True)
        self.assertTrue(allowed_yes)

    def test_10_pyinstaller_frozen_path_helper(self) -> None:
        fake_meipass = self.tmp_path / "meipass"
        frozen_skills = fake_meipass / "core" / "skills" / "builtin_skills"
        frozen_skills.mkdir(parents=True, exist_ok=True)

        # Unfrozen resolves into repo checkout
        unfrozen = get_builtin_skills_dir()
        self.assertEqual(unfrozen.resolve(), (REPO_ROOT / "core" / "skills" / "builtin_skills").resolve())

        # Frozen resolves via sys._MEIPASS
        with mock.patch.object(sys, "frozen", True, create=True), mock.patch.object(
            sys, "_MEIPASS", str(fake_meipass), create=True
        ):
            self.assertEqual(get_builtin_skills_dir().resolve(), frozen_skills.resolve())


if __name__ == "__main__":
    unittest.main()
