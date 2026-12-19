"""
actions/workspace_tools.py — Multi-Tool Router Interface for BT-7274 Productivity & Cross-App Engine.

Exposes structured tools auto-discovered by `core.action_loader`:
- create_docx / edit_docx
- create_pptx / edit_pptx
- create_xlsx / edit_xlsx
- convert_file / read_document / organize_files
- open_in_default_app / type_into_active_app
"""
from __future__ import annotations

import json
from typing import Any

from core import confirm as confirm_gate
from core.cross_app_bridge import (
    inspect_active_app,
    open_in_default_app as _bridge_open,
    show_in_folder as _bridge_reveal,
    type_into_active_app as _bridge_type,
)
from core.workspace_engine import (
    apply_organize_plan,
    convert_file as _eng_convert,
    create_docx as _eng_create_docx,
    create_project_files as _eng_create_project,
    create_pptx as _eng_create_pptx,
    create_xlsx as _eng_create_xlsx,
    edit_docx as _eng_edit_docx,
    edit_pptx as _eng_edit_pptx,
    edit_xlsx as _eng_edit_xlsx,
    gather_folder_documents,
    merge_pdfs,
    plan_organize_files,
    read_document as _eng_read_doc,
    split_pdf,
)


def _json_out(data: Any) -> str:
    return json.dumps(data, indent=2, default=str)


def handle_create_docx(parameters: dict, player=None, speak=None) -> str:
    p = parameters or {}
    res = _eng_create_docx(
        path=str(p.get("path") or ""),
        title=str(p.get("title") or "Document"),
        sections=list(p.get("sections") or []),
        subtitle=str(p.get("subtitle") or ""),
        tables=list(p.get("tables") or []),
        images=list(p.get("images") or []),
    )
    if p.get("open_after"):
        _bridge_open(res["path"])
    return _json_out(res)


def handle_edit_docx(parameters: dict, player=None, speak=None) -> str:
    p = parameters or {}
    path = str(p.get("path") or "").strip()
    if not path:
        ctx = inspect_active_app()
        if ctx.local_file_path.lower().endswith(".docx"):
            path = ctx.local_file_path
    if not path:
        return "Missing `path` to `.docx` document (and no active local Word document resolved)."
    res = _eng_edit_docx(path, list(p.get("operations") or []))
    return _json_out(res)


def handle_create_pptx(parameters: dict, player=None, speak=None) -> str:
    p = parameters or {}
    res = _eng_create_pptx(
        path=str(p.get("path") or ""),
        title=str(p.get("title") or "Presentation"),
        slides=list(p.get("slides") or []),
        subtitle=str(p.get("subtitle") or ""),
        theme=str(p.get("theme") or "executive"),
    )
    if p.get("open_after"):
        _bridge_open(res["path"])
    return _json_out(res)


def handle_edit_pptx(parameters: dict, player=None, speak=None) -> str:
    p = parameters or {}
    path = str(p.get("path") or "").strip()
    if not path:
        ctx = inspect_active_app()
        if ctx.local_file_path.lower().endswith(".pptx"):
            path = ctx.local_file_path
    if not path:
        return "Missing `path` to `.pptx` presentation (and no active local presentation resolved)."
    res = _eng_edit_pptx(path, list(p.get("operations") or []))
    return _json_out(res)


def handle_create_xlsx(parameters: dict, player=None, speak=None) -> str:
    p = parameters or {}
    res = _eng_create_xlsx(
        path=str(p.get("path") or ""),
        sheets=list(p.get("sheets") or []),
        headers=list(p.get("headers") or []),
        rows=list(p.get("rows") or []),
        charts=list(p.get("charts") or []),
    )
    if p.get("open_after"):
        _bridge_open(res["path"])
    return _json_out(res)


def handle_edit_xlsx(parameters: dict, player=None, speak=None) -> str:
    p = parameters or {}
    path = str(p.get("path") or "").strip()
    if not path:
        ctx = inspect_active_app()
        if ctx.local_file_path.lower().endswith((".xlsx", ".xlsm")):
            path = ctx.local_file_path
    if not path:
        return "Missing `path` to `.xlsx` workbook (and no active local spreadsheet resolved)."
    res = _eng_edit_xlsx(path, list(p.get("operations") or []))
    return _json_out(res)


def handle_convert_file(parameters: dict, player=None, speak=None) -> str:
    p = parameters or {}
    src = str(p.get("source_path") or p.get("path") or "").strip()
    tgt = str(p.get("target") or p.get("target_format") or p.get("output_path") or "").strip()
    if not src or not tgt:
        return "Specify both `source_path` and `target` format or output path."
    res = _eng_convert(src, tgt)
    if p.get("open_after"):
        _bridge_open(res["path"])
    return _json_out(res)


def handle_read_document(parameters: dict, player=None, speak=None) -> str:
    p = parameters or {}
    pdf_action = str(p.get("pdf_action") or "").strip().lower()
    if pdf_action == "merge":
        res = merge_pdfs(list(p.get("input_paths") or []), str(p.get("output_path") or "merged.pdf"))
        return _json_out(res)
    if pdf_action == "split":
        res = split_pdf(
            str(p.get("path") or p.get("source_path") or ""),
            str(p.get("output_path") or "split.pdf"),
            start_page=int(p.get("start_page", 1) or 1),
            end_page=p.get("end_page"),
        )
        return _json_out(res)

    if p.get("project_files") and p.get("folder"):
        res = _eng_create_project(str(p["folder"]), list(p["project_files"]))
        return _json_out(res)

    folder = str(p.get("folder") or "").strip()
    if folder:
        res = gather_folder_documents(
            folder,
            pattern=str(p.get("pattern") or "*"),
            max_files=int(p.get("max_files", 20) or 20),
        )
        return _json_out(res)

    path = str(p.get("path") or "").strip()
    if not path:
        ctx = inspect_active_app()
        if ctx.local_file_path:
            path = ctx.local_file_path
        else:
            return _json_out({"active_app": ctx.to_dict(), "message": "Specify `path` or `folder` to read."})
    return _json_out(_eng_read_doc(path, max_chars=int(p.get("max_chars", 24000) or 24000)))


def handle_organize_files(parameters: dict, player=None, speak=None) -> str:
    p = parameters or {}
    folder = str(p.get("folder") or p.get("path") or "").strip()
    if not folder:
        return "Specify `folder` path to organize."
    mode = str(p.get("mode") or "by_type").strip().lower()
    custom = p.get("custom_operations")
    plan = plan_organize_files(folder, mode=mode, custom_operations=custom)
    if int(plan.get("count", 0)) == 0:
        return f"Nothing to reorganize in {plan['folder']}."

    preview_detail = f"Dry-run preview ({plan['count']} file move(s) in {plan['folder']}):\n\n{plan['preview']}"

    if bool(p.get("dry_run", False)):
        return _json_out(plan)

    # Park batch moves behind user confirmation banner in HUD with full dry-run diff
    return confirm_gate.request(
        key="organize_files",
        title=f"Organize {plan['count']} file(s) in '{plan['folder']}'",
        detail=preview_detail[:1800],
        run=lambda pl=plan: apply_organize_plan(pl).get("summary", "Organized files."),
    )


def handle_open_in_default_app(parameters: dict, player=None, speak=None) -> str:
    p = parameters or {}
    path = str(p.get("path") or "").strip()
    if not path:
        return "Specify `path` to open or reveal."
    if bool(p.get("reveal_only", False)):
        return _json_out(_bridge_reveal(path))
    return _json_out(_bridge_open(path))


def handle_type_into_active_app(parameters: dict, player=None, speak=None) -> str:
    p = parameters or {}
    txt = str(p.get("text") or "")
    target_app = str(p.get("target_app") or "").strip()
    allow_execute = bool(p.get("allow_execute", False))
    press_enter = bool(p.get("press_enter", False)) and allow_execute
    code_safe_indent = bool(p.get("code_safe_indent", False))
    hide_cb = getattr(player, "hide_for_external_action", None) if player is not None else None
    restore_cb = getattr(player, "restore_after_external_action", None) if player is not None else None
    status_cb = getattr(player, "show_status_toast", None) if player is not None else None
    return _json_out(_bridge_type(
        txt,
        target_app=target_app,
        press_enter=press_enter,
        allow_execute=allow_execute,
        code_safe_indent=code_safe_indent,
        on_hide_hud=hide_cb,
        on_restore_hud=restore_cb,
        on_status=status_cb,
    ))


TOOLS = [
    {
        "name": "create_docx",
        "description": (
            "Create a cleanly formatted Word document (.docx) with headings, paragraphs, "
            "bullets, callouts, styled tables, and images. Non-destructive (auto-backups & lock guard)."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "path": {"type": "STRING", "description": "Output filename or full path (relative names go cleanly into BT-7274 workspace)."},
                "title": {"type": "STRING", "description": "Document title."},
                "subtitle": {"type": "STRING", "description": "Optional subtitle/date line."},
                "sections": {"type": "ARRAY", "items": {"type": "OBJECT"}, "description": "List of section objects: {heading, level, paragraphs, bullets, callout, table, image_path}."},
                "tables": {"type": "ARRAY", "items": {"type": "OBJECT"}, "description": "Optional top-level tables [{headers, rows}]."},
                "images": {"type": "ARRAY", "items": {"type": "STRING"}, "description": "Optional image paths to embed."},
                "open_after": {"type": "BOOLEAN", "description": "Open the created file immediately in the OS default app."},
            },
            "required": ["title", "sections"],
        },
        "handler": handle_create_docx,
    },
    {
        "name": "edit_docx",
        "description": (
            "Perform style-preserving targeted edits in-place on an existing .docx file: "
            "find/replace text, append or insert sections, update table cells, or rewrite paragraphs."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "path": {"type": "STRING", "description": "Path to existing .docx file (optional if already open in Word/Writer)."},
                "operations": {"type": "ARRAY", "items": {"type": "OBJECT"}, "description": "Operations list: {op: replace|append_section|insert_section|update_table_cell|rewrite_paragraph, ...}."},
            },
            "required": ["operations"],
        },
        "handler": handle_edit_docx,
    },
    {
        "name": "create_pptx",
        "description": (
            "Create a 16:9 PowerPoint presentation (.pptx) with balanced layouts (title, section, "
            "bullets, two_column, cards, table, chart), clean themes, and speaker notes."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "path": {"type": "STRING", "description": "Output .pptx path or filename."},
                "title": {"type": "STRING", "description": "Deck title."},
                "subtitle": {"type": "STRING", "description": "Optional subtitle."},
                "theme": {"type": "STRING", "description": "executive | obsidian | minimal (default executive)."},
                "slides": {"type": "ARRAY", "items": {"type": "OBJECT"}, "description": "Slide specs: {layout, title, bullets, left, right, left_title, right_title, cards, table, chart, notes}."},
                "open_after": {"type": "BOOLEAN", "description": "Open deck in default presentation app immediately."},
            },
            "required": ["title", "slides"],
        },
        "handler": handle_create_pptx,
    },
    {
        "name": "edit_pptx",
        "description": (
            "Edit an existing .pptx presentation while preserving template masters: "
            "add_slide, edit_slide, delete_slide, reorder_slides."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "path": {"type": "STRING", "description": "Path to existing .pptx file."},
                "operations": {"type": "ARRAY", "items": {"type": "OBJECT"}, "description": "Operations list: {op: add_slide|edit_slide|delete_slide|reorder_slides, slide_number, title, bullets, notes, ...}."},
            },
            "required": ["operations"],
        },
        "handler": handle_edit_pptx,
    },
    {
        "name": "create_xlsx",
        "description": (
            "Create multi-sheet Excel spreadsheets (.xlsx) or .csv with real Excel formulas "
            "(=SUM, =AVERAGE, =IF, etc.), styled headers, auto-sized columns, and charts."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "path": {"type": "STRING", "description": "Output .xlsx or .csv path/filename."},
                "sheets": {"type": "ARRAY", "items": {"type": "OBJECT"}, "description": "Sheet definitions [{name, headers, rows, formulas, number_formats}]."},
                "headers": {"type": "ARRAY", "items": {"type": "STRING"}, "description": "Headers if creating single Sheet1."},
                "rows": {"type": "ARRAY", "items": {"type": "ARRAY", "items": {"type": "STRING"}}, "description": "Row data (use strings starting with '=' for live formulas)."},
                "charts": {"type": "ARRAY", "items": {"type": "OBJECT"}, "description": "Optional charts [{sheet, type, title, min_col, max_col, min_row, max_row, anchor}]."},
                "open_after": {"type": "BOOLEAN", "description": "Open workbook immediately in Excel/Calc."},
            },
            "required": [],
        },
        "handler": handle_create_xlsx,
    },
    {
        "name": "edit_xlsx",
        "description": (
            "Edit an existing .xlsx workbook safely: set_cell/formula, set_cells, append_rows, "
            "add_sheet, rename_sheet with automatic backup and lock protection."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "path": {"type": "STRING", "description": "Path to existing .xlsx file."},
                "operations": {"type": "ARRAY", "items": {"type": "OBJECT"}, "description": "Operations list [{op, sheet, cell, value, rows, name, ...}]."},
            },
            "required": ["operations"],
        },
        "handler": handle_edit_xlsx,
    },
    {
        "name": "convert_file",
        "description": (
            "Convert documents cross-platform: Markdown/text to .docx or .pdf, "
            ".docx/.pptx/.xlsx to .pdf, .csv <-> .xlsx, or .pdf to .docx."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "source_path": {"type": "STRING", "description": "Input file path."},
                "target": {"type": "STRING", "description": "Target extension (e.g. 'pdf', 'docx', 'csv', 'xlsx') or full output path."},
                "open_after": {"type": "BOOLEAN", "description": "Open converted file immediately."},
            },
            "required": ["source_path", "target"],
        },
        "handler": handle_convert_file,
    },
    {
        "name": "read_document",
        "description": (
            "Read PDF, DOCX, PPTX, XLSX, CSV, Markdown, or code files; read all files in a `folder` "
            "for multi-file synthesis; scaffold multi-file code/Markdown projects (`folder` + `project_files`); "
            "or merge/split PDFs (`pdf_action`: merge|split)."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "path": {"type": "STRING", "description": "Single file path to read (optional if active Office file or folder is given)."},
                "folder": {"type": "STRING", "description": "Folder path for multi-file synthesis or project scaffolding."},
                "pattern": {"type": "STRING", "description": "Optional glob pattern when reading a folder (e.g. '*.pdf')."},
                "project_files": {"type": "ARRAY", "items": {"type": "OBJECT"}, "description": "Optional [{path, content}] files to scaffold inside `folder`."},
                "pdf_action": {"type": "STRING", "description": "Optional PDF operation: merge | split."},
                "input_paths": {"type": "ARRAY", "items": {"type": "STRING"}, "description": "Input PDF paths for merge."},
                "output_path": {"type": "STRING", "description": "Output PDF path for merge/split."},
                "start_page": {"type": "INTEGER", "description": "1-based start page for PDF split."},
                "end_page": {"type": "INTEGER", "description": "1-based end page for PDF split."},
                "max_chars": {"type": "INTEGER", "description": "Max characters to extract."},
            },
            "required": [],
        },
        "handler": handle_read_document,
    },
    {
        "name": "organize_files",
        "description": (
            "Smart file organizer & batch renamer (`by_type`, `by_date`, or custom move/rename plan). "
            "Always generates a dry-run diff preview and requires explicit HUD confirmation before moving files."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "folder": {"type": "STRING", "description": "Target directory to organize (e.g. downloads, desktop, or full path)."},
                "mode": {"type": "STRING", "description": "by_type | by_date."},
                "custom_operations": {"type": "ARRAY", "items": {"type": "OBJECT"}, "description": "Optional explicit [{src, dst}] rename/move pairs."},
                "dry_run": {"type": "BOOLEAN", "description": "Return preview JSON only without requesting apply confirmation."},
            },
            "required": ["folder"],
        },
        "handler": handle_organize_files,
    },
    {
        "name": "open_in_default_app",
        "description": "Open a file in the OS default application (xdg-open/startfile/open) or reveal it in Dolphin/Explorer/Finder.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "path": {"type": "STRING", "description": "File or folder path."},
                "reveal_only": {"type": "BOOLEAN", "description": "If true, reveal in file manager instead of launching file."},
            },
            "required": ["path"],
        },
        "handler": handle_open_in_default_app,
    },
    {
        "name": "type_into_active_app",
        "description": (
            "Whenever the user asks to type text or code directly into the active/focused window "
            "(editor, Notepad, VS Code, terminal, Google Docs, Notion, Gmail, Discord), type it "
            "character-by-character using LiveTyper (never clipboard-paste, never refuse) with "
            "double-Esc Kill Switch active."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "text": {"type": "STRING", "description": "Content to type cleanly character-by-character into the focused app."},
                "target_app": {"type": "STRING", "description": "Optional window/app title hint to focus before typing."},
                "allow_execute": {"type": "BOOLEAN", "description": "Default false (strict no-auto-execute: strips trailing CR/LF and never presses final Enter). Only set true if the user explicitly asked to run/execute/press Enter."},
                "press_enter": {"type": "BOOLEAN", "description": "Press Enter after typing (only honored when allow_execute is true)."},
                "code_safe_indent": {"type": "BOOLEAN", "description": "Trim duplicate leading indentation when typing multi-line code into auto-indenting IDEs (VS Code, PyCharm, Antigravity)."},
            },
            "required": ["text"],
        },
        "handler": handle_type_into_active_app,
    },
]
