"""Tests for BT-7274 Universal Document, Presentation, Spreadsheet, PDF, Backup/Lock,
Cross-App Bridge, Tool Discovery, and HUD File Action Card workflows.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class TestBackupsLocksAndCrossPlatformPaths(unittest.TestCase):
    def test_cross_platform_backups_dir_paths(self):
        from core import paths

        with tempfile.TemporaryDirectory() as tmp:
            # Windows -> %APPDATA%\BT-7274\backups
            with mock.patch.object(paths.sys, "platform", "win32"), \
                 mock.patch.dict(os.environ, {"APPDATA": tmp}, clear=False):
                bdir = paths.get_backups_dir()
                self.assertEqual(bdir, Path(tmp) / "BT-7274" / "backups")

            # Linux -> ~/.local/share/bt-7274/backups (via XDG_DATA_HOME)
            with mock.patch.object(paths.sys, "platform", "linux"), \
                 mock.patch.dict(os.environ, {"XDG_DATA_HOME": tmp}, clear=False):
                bdir = paths.get_backups_dir()
                self.assertEqual(bdir, Path(tmp) / "bt-7274" / "backups")

            # macOS -> ~/Library/Application Support/BT-7274/backups
            with mock.patch.object(paths.sys, "platform", "darwin"), \
                 mock.patch("core.paths.Path.home", return_value=Path(tmp)):
                bdir = paths.get_backups_dir()
                self.assertEqual(bdir, Path(tmp) / "Library" / "Application Support" / "BT-7274" / "backups")

    def test_backup_create_restore_and_file_lock_guard(self):
        from core.workspace_safety import check_file_lock, create_backup, resolve_safe_write_path, restore_backup

        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch("core.workspace_safety.get_backups_dir", return_value=Path(tmp) / "_backups"):
            doc_p = Path(tmp) / "report.docx"
            doc_p.write_text("original-v1", encoding="utf-8")

            rec = create_backup(doc_p, summary="Before edit")
            self.assertIsNotNone(rec)
            self.assertTrue(Path(rec.backup_path).exists())

            # Mutate file, then restore via 1-click backup_id
            doc_p.write_text("corrupted-v2", encoding="utf-8")
            ok, msg = restore_backup(rec.backup_id)
            self.assertTrue(ok, msg)
            self.assertEqual(doc_p.read_text(encoding="utf-8"), "original-v1")

            # LibreOffice lock detection forces non-corrupting sidecar path
            lo_lock = Path(tmp) / ".~lock.report.docx#"
            lo_lock.write_text(",user,host,time,", encoding="utf-8")
            lst = check_file_lock(doc_p)
            self.assertTrue(lst.locked)
            self.assertIn("LibreOffice", lst.reason)
            safe_p, _ = resolve_safe_write_path(doc_p, on_lock="sidecar")
            self.assertEqual(safe_p.name, "report_bt_edited.docx")
            lo_lock.unlink()

            # MS Office ~$ owner lock detection
            ms_lock = Path(tmp) / "~$report.docx"
            ms_lock.write_bytes(b"\x00owner")
            self.assertTrue(check_file_lock(doc_p).locked)


class TestDocumentEngines(unittest.TestCase):
    def test_docx_create_and_style_preserving_inplace_edit(self):
        from core.workspace_engine import create_docx, edit_docx, read_document

        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch("core.workspace_safety.get_backups_dir", return_value=Path(tmp) / "_backups"):
            p = str(Path(tmp) / "mission.docx")
            c_res = create_docx(
                p,
                title="BT-7274 Operations Report",
                subtitle="Telemetry Summary",
                sections=[
                    {"heading": "Overview", "paragraphs": ["Reactor output is NOMINAL."], "bullets": ["Core stable", "Shield 100%"]},
                    {"heading": "Metrics", "callout": "Maintain zero packet loss.", "table": {"headers": ["System", "State"], "rows": [["Link", "OLD_VAL"]]}},
                ],
            )
            self.assertTrue(c_res["ok"])
            self.assertTrue(Path(p).exists())

            e_res = edit_docx(p, [
                {"op": "find_replace", "old": "NOMINAL", "new": "OPTIMAL"},
                {"op": "update_table_cell", "table_index": 0, "row": 1, "col": 1, "value": "ONLINE"},
                {"op": "append_section", "heading": "Next Steps", "bullets": ["Deploy update"]},
            ])
            self.assertTrue(e_res["ok"])
            self.assertGreaterEqual(e_res["changes"], 3)

            read_back = read_document(p)
            self.assertIn("OPTIMAL", read_back["content"])
            self.assertIn("ONLINE", read_back["content"])
            self.assertIn("Next Steps", read_back["content"])

    def test_pptx_create_and_edit_slides_cleanly(self):
        from core.workspace_engine import create_pptx, edit_pptx, read_document

        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch("core.workspace_safety.get_backups_dir", return_value=Path(tmp) / "_backups"):
            p = str(Path(tmp) / "briefing.pptx")
            c_res = create_pptx(
                p,
                title="Photosynthesis Briefing",
                theme="obsidian",
                slides=[
                    {"layout": "bullets", "title": "Light Reactions", "bullets": ["Thylakoid membrane", "ATP synthesis"], "notes": "Explain ATP."},
                    {"layout": "two_column", "title": "Inputs vs Outputs", "left_title": "Inputs", "left": ["Water", "CO2"], "right_title": "Outputs", "right": ["Glucose", "O2"]},
                    {"layout": "chart", "title": "Yield Rate", "chart": {"type": "column", "categories": ["Low", "High"], "series": [{"name": "O2", "values": [10, 45]}]}},
                ],
            )
            self.assertTrue(c_res["ok"])
            self.assertEqual(c_res["slide_count"], 4)

            e_res = edit_pptx(p, [
                {"op": "add_slide", "title": "Summary Slide", "bullets": ["Light + Calvin cycle"], "notes": "Final wrap."},
                {"op": "edit_slide", "slide_number": 2, "old": "Thylakoid membrane", "new": "Chloroplast Thylakoid"},
                {"op": "delete_slide", "slide_number": 3},
            ])
            self.assertTrue(e_res["ok"])
            self.assertEqual(e_res["slide_count"], 4)
            txt = read_document(p)["content"]
            self.assertIn("Chloroplast Thylakoid", txt)
            self.assertIn("Summary Slide", txt)

    def test_xlsx_real_formulas_charts_and_edit(self):
        import openpyxl
        from core.workspace_engine import create_xlsx, edit_xlsx

        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch("core.workspace_safety.get_backups_dir", return_value=Path(tmp) / "_backups"):
            p = str(Path(tmp) / "budget.xlsx")
            c_res = create_xlsx(
                p,
                sheets=[{
                    "name": "Q1",
                    "headers": ["Item", "Cost"],
                    "rows": [
                        ["Server", 120],
                        ["Storage", 80],
                        ["Total", "=SUM(B2:B3)"],
                    ],
                }],
                charts=[{"sheet": "Q1", "type": "bar", "title": "Costs", "min_col": 2, "max_col": 2, "min_row": 1, "max_row": 3}],
            )
            self.assertTrue(c_res["ok"])
            e_res = edit_xlsx(p, [
                {"op": "set_cell", "sheet": "Q1", "cell": "C1", "value": "Avg"},
                {"op": "set_cell", "sheet": "Q1", "cell": "C2", "value": "=AVERAGE(B2:B3)"},
            ])
            self.assertTrue(e_res["ok"])

            wb = openpyxl.load_workbook(p, data_only=False)
            ws = wb["Q1"]
            self.assertEqual(ws["B4"].value, "=SUM(B2:B3)")
            self.assertEqual(ws["C2"].value, "=AVERAGE(B2:B3)")
            self.assertGreaterEqual(len(ws._charts), 1)

    def test_pdf_and_format_conversions_plus_organize_undo(self):
        from core.workspace_engine import (
            apply_organize_plan,
            convert_file,
            create_project_files,
            gather_folder_documents,
            merge_pdfs,
            plan_organize_files,
            read_document,
            split_pdf,
        )
        from core.undo import undo_last

        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch("core.workspace_safety.get_backups_dir", return_value=Path(tmp) / "_backups"):
            md = Path(tmp) / "notes.md"
            md.write_text("# Mission Brief\n\n- Check sensors\n- Verify cooling\n", encoding="utf-8")

            # MD -> DOCX & MD -> PDF (with soffice mocked absent to exercise fallback PDF generator too)
            r_docx = convert_file(str(md), str(Path(tmp) / "notes.docx"))
            self.assertTrue(r_docx["ok"])
            self.assertTrue(Path(r_docx["path"]).exists())

            with mock.patch("core.workspace_engine._convert_via_libreoffice", return_value=False):
                r_pdf = convert_file(str(md), str(Path(tmp) / "notes.pdf"))
                self.assertTrue(r_pdf["ok"])
                self.assertEqual(r_pdf["converter"], "python_text_pdf")
                extracted = read_document(r_pdf["path"])["content"]
                self.assertIn("Mission Brief", extracted)

            # PDF merge + split
            pdf2 = Path(tmp) / "notes2.pdf"
            with mock.patch("core.workspace_engine._convert_via_libreoffice", return_value=False):
                convert_file(str(md), str(pdf2))
            merged = merge_pdfs([r_pdf["path"], str(pdf2)], str(Path(tmp) / "combined.pdf"))
            self.assertTrue(merged["ok"])
            self.assertEqual(merged["merged_files"], 2)
            spl = split_pdf(merged["path"], str(Path(tmp) / "page1.pdf"), start_page=1, end_page=1)
            self.assertEqual(spl["pages_extracted"], 1)

            # CSV <-> XLSX
            csv_p = Path(tmp) / "data.csv"
            csv_p.write_text("Name,Score\nBT,99\nJack,95\n", encoding="utf-8")
            xlsx_r = convert_file(str(csv_p), "xlsx")
            self.assertTrue(Path(xlsx_r["path"]).suffix == ".xlsx")
            csv_r = convert_file(xlsx_r["path"], str(Path(tmp) / "roundtrip.csv"))
            self.assertIn("BT", Path(csv_r["path"]).read_text(encoding="utf-8"))

            # Multi-file synthesis & safe folder organization + Undo
            proj = create_project_files(str(Path(tmp) / "inbox"), [
                {"path": "a.txt", "content": "alpha text"},
                {"path": "b.py", "content": "print(1)"},
            ])
            self.assertEqual(len(proj["files"]), 2)
            gathered = gather_folder_documents(str(Path(tmp) / "inbox"))
            self.assertEqual(gathered["file_count"], 2)

            plan = plan_organize_files(str(Path(tmp) / "inbox"), mode="by_type")
            self.assertEqual(plan["count"], 2)
            self.assertIn("Documents/a.txt", plan["preview"])
            apply_organize_plan(plan)
            self.assertTrue((Path(tmp) / "inbox" / "Documents" / "a.txt").exists())
            undo_res = undo_last()
            self.assertIn("Undone", undo_res)
            self.assertTrue((Path(tmp) / "inbox" / "a.txt").exists())


class TestCrossAppBridgeToolsAndHUD(unittest.TestCase):
    def tearDown(self):
        from core.platform import set_platform_adapter
        set_platform_adapter(None)

    def test_cross_app_detection_open_reveal_and_live_typing_webapp(self):
        from core.cross_app_bridge import inspect_active_app, open_in_default_app, show_in_folder, type_into_active_app
        from core.platform import set_platform_adapter
        from core.platform.base import ActionResult, ActiveWindowInfo
        from core.platform.linux import LinuxPlatformAdapter
        from core.platform.windows import WindowsPlatformAdapter
        from core.platform.darwin import DarwinPlatformAdapter

        # Reveal/Open across Linux, Windows, Darwin adapters (mocked)
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "demo.docx"
            f.write_text("x", encoding="utf-8")

            la = LinuxPlatformAdapter()
            with mock.patch("core.platform.linux.shutil.which", side_effect=lambda c: f"/usr/bin/{c}" if c in ("xdg-open", "dolphin") else None), \
                 mock.patch("core.platform.linux.subprocess.Popen") as pop_m:
                self.assertTrue(la.open_file_default(f).ok)
                self.assertTrue(la.reveal_in_folder(f).ok)
                self.assertIn("dolphin", pop_m.call_args[0][0][0])

            wa = WindowsPlatformAdapter()
            with mock.patch("core.platform.windows.subprocess.Popen") as wpop, \
                 mock.patch("core.platform.windows.shutil.which", return_value="explorer.exe"), \
                 mock.patch.object(wa, "_startfile", return_value=True), \
                 mock.patch("core.platform.windows.sys.platform", "win32"):
                self.assertTrue(wa.open_file_default(f).ok)
                self.assertTrue(wa.reveal_in_folder(f).ok)
                self.assertIn("/select,", wpop.call_args[0][0][1])

            da = DarwinPlatformAdapter()
            with mock.patch("core.platform.darwin.shutil.which", return_value="/usr/bin/open"), \
                 mock.patch.object(da, "_run", return_value=(True, "")) as drun:
                self.assertTrue(da.open_file_default(f).ok)
                self.assertTrue(da.reveal_in_folder(f).ok)
                self.assertEqual(drun.call_args[0][0][:2], ["open", "-R"])

        # Web app fallback routes through LiveTyper char-by-char without clipboard
        typed = []
        fake_adapter = mock.MagicMock()
        fake_adapter.get_active_window.return_value = ActiveWindowInfo(
            title="Project Spec - Google Docs — Mozilla Firefox",
            app_name="firefox",
            class_name="firefox",
            pid=111,
        )
        fake_adapter.get_typing_diagnostics.return_value = {"ready": True, "backend": "fake", "message": "ok", "setup_hint": ""}
        fake_adapter.type_char.side_effect = lambda ch: (typed.append(ch), ActionResult(True, "ok"))[1]
        set_platform_adapter(fake_adapter)

        ctx = inspect_active_app()
        self.assertEqual(ctx.category, "web_app")
        self.assertEqual(ctx.web_app_name, "Google Docs")
        self.assertEqual(ctx.suggested_strategy, "live_typing")

        t_res = type_into_active_app("Hello Pilot")
        self.assertTrue(t_res["ok"])
        self.assertEqual("".join(typed), "Hello Pilot")
        fake_adapter.set_clipboard_text.assert_not_called()

    def test_all_11_tools_discovered_and_hud_file_card_offscreen(self):
        from core.action_loader import discover_actions
        from core.ai_router import to_openai_tools

        reg = discover_actions(ROOT / "actions")
        expected = {
            "create_docx", "edit_docx", "create_pptx", "edit_pptx",
            "create_xlsx", "edit_xlsx", "convert_file", "read_document",
            "organize_files", "open_in_default_app", "type_into_active_app",
        }
        self.assertTrue(expected.issubset(reg.names()), f"Missing tools: {expected - reg.names()}")
        openai_tools = to_openai_tools(reg.get_tool_declarations())
        o_names = {t["function"]["name"] for t in openai_tools}
        self.assertTrue(expected.issubset(o_names))

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        import ui
        from core.workspace_engine import FileActionEvent, emit_file_event

        app = QApplication.instance() or QApplication([])
        w = ui.MainWindow(str(ROOT / "face.png"))
        w.show()
        emit_file_event(FileActionEvent(
            file_path="/tmp/fake.docx",
            filename="fake.docx",
            action_kind="created",
            summary="Created fake.docx",
            backup_id="bak123",
        ))
        app.processEvents()
        self.assertTrue(w._file_action_card.isVisible())
        self.assertEqual(w._file_action_card._name_lbl.text(), "fake.docx")

        # Verify multiline dry-run ConfirmBanner renders scrollable QTextEdit cleanly
        w._show_confirm_banner("Organize 2 file(s)", "- a.txt -> Documents/a.txt\n- b.py -> Code/b.py")
        app.processEvents()
        self.assertIsNotNone(w._confirm_overlay)
        w._hide_confirm_banner()
        w.close()
        app.processEvents()


if __name__ == "__main__":
    unittest.main(verbosity=2)
