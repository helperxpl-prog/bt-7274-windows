"""
core/workspace_engine.py — Cross-Platform Document, Presentation, Spreadsheet, PDF & Code Engine.

Provides programmatic creation, in-place editing (preserving existing styles & templates),
universal format conversion, multi-file synthesis, code/Markdown scaffolding, and
dry-run-guarded batch organization with automatic versioned backups & file-lock protection.
"""
from __future__ import annotations

import csv
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

from core.undo import push_undo
from core.workspace_safety import (
    LockStatus,
    atomic_write_via_temp,
    create_backup,
    register_created_file_undo,
    resolve_safe_write_path,
)
from memory.config_manager import get_workspace_output_dir

log = logging.getLogger("bt7274.workspace_engine")

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

# ── HUD File Action Event Bus ─────────────────────────────────────────────────

@dataclass
class FileActionEvent:
    file_path: str
    filename: str
    action_kind: str        # created | edited | converted | organized | restored
    summary: str
    backup_id: str = ""
    lock_warning: str = ""
    timestamp: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_EVENT_LOCK = threading.RLock()
_FILE_LISTENERS: list[Callable[[FileActionEvent], None]] = []
_LAST_EVENT: Optional[FileActionEvent] = None


def subscribe_file_events(cb: Callable[[FileActionEvent], None]) -> None:
    with _EVENT_LOCK:
        if cb not in _FILE_LISTENERS:
            _FILE_LISTENERS.append(cb)
        last = _LAST_EVENT
    if last is not None:
        try:
            cb(last)
        except Exception:
            pass


def unsubscribe_file_events(cb: Callable[[FileActionEvent], None]) -> None:
    with _EVENT_LOCK:
        if cb in _FILE_LISTENERS:
            _FILE_LISTENERS.remove(cb)


def emit_file_event(ev: FileActionEvent) -> None:
    global _LAST_EVENT
    with _EVENT_LOCK:
        _LAST_EVENT = ev
        cbs = list(_FILE_LISTENERS)
    for cb in cbs:
        try:
            cb(ev)
        except Exception:
            pass


# ── Cross-Platform Path Resolution ────────────────────────────────────────────

_PATH_SHORTCUTS = {
    "desktop": lambda: Path.home() / "Desktop",
    "downloads": lambda: Path.home() / "Downloads",
    "documents": lambda: Path.home() / "Documents",
    "home": Path.home,
    "workspace": get_workspace_output_dir,
    "bt-7274": get_workspace_output_dir,
}


def resolve_user_path(raw_path: str, default_ext: str = "", for_create: bool = True) -> Path:
    """Resolve shortcuts, relative names, and extensions safely across OSes."""
    raw = (raw_path or "").strip()
    if not raw:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        ext = default_ext if default_ext.startswith(".") else (f".{default_ext}" if default_ext else ".txt")
        return (get_workspace_output_dir() / f"bt_document_{stamp}{ext}").resolve()

    low = raw.lower().strip("/")
    if low in _PATH_SHORTCUTS:
        p = _PATH_SHORTCUTS[low]()
        if default_ext and for_create:
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            ext = default_ext if default_ext.startswith(".") else f".{default_ext}"
            p = p / f"bt_output_{stamp}{ext}"
        return p.resolve()

    for key, fn in _PATH_SHORTCUTS.items():
        for sep in ("/", "\\"):
            prefix = f"{key}{sep}"
            if raw.lower().startswith(prefix):
                rest = raw[len(prefix):].replace("\\", "/")
                p = fn() / rest
                break
        else:
            continue
        break
    else:
        cand = Path(raw).expanduser()
        if not cand.is_absolute():
            p = get_workspace_output_dir() / cand
        else:
            p = cand

    if default_ext and for_create:
        ext = default_ext if default_ext.startswith(".") else f".{default_ext}"
        if not p.suffix:
            p = p.with_suffix(ext)
    return p.resolve()


def _prepare_write_target(target_path: Path, summary: str) -> tuple[Path, str, Optional[LockStatus]]:
    """Create backup if target exists & check lock guard before any write."""
    bak_id = ""
    if target_path.exists():
        rec = create_backup(target_path, summary=summary)
        if rec:
            bak_id = rec.backup_id
    write_path, lock = resolve_safe_write_path(target_path, on_lock="sidecar")
    return write_path, bak_id, lock


def _finalize_write_result(
    orig_path: Path,
    written_path: Path,
    action_kind: str,
    summary: str,
    backup_id: str,
    lock: Optional[LockStatus],
    extra: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    if not backup_id:
        reg = register_created_file_undo(written_path, label=summary)
        backup_id = reg.backup_id

    lock_warn = ""
    if lock and lock.locked:
        lock_warn = f"Original '{orig_path.name}' locked ({lock.reason}); saved sidecar copy as '{written_path.name}'."
        full_summary = f"{summary} ({lock_warn})"
    else:
        full_summary = summary

    ev = FileActionEvent(
        file_path=str(written_path),
        filename=written_path.name,
        action_kind=action_kind,
        summary=full_summary,
        backup_id=backup_id,
        lock_warning=lock_warn,
    )
    emit_file_event(ev)

    out = {
        "ok": True,
        "path": str(written_path),
        "original_path": str(orig_path),
        "filename": written_path.name,
        "action": action_kind,
        "summary": full_summary,
        "backup_id": backup_id,
        "locked_sidecar": bool(lock and lock.locked),
        "lock_warning": lock_warn,
    }
    if extra:
        out.update(extra)
    return out


# ── Minimal Pure-Python Fallback PDF Writer (Zero External Binary Required) ───

def _write_clean_text_pdf(dest: Path, title: str, lines: list[str]) -> None:
    """Write a standards-compliant multi-page PDF without requiring external binaries."""
    import textwrap

    wrapped_lines: list[str] = []
    if title:
        wrapped_lines.append(title)
        wrapped_lines.append("=" * min(72, len(title)))
        wrapped_lines.append("")
    for raw_ln in lines:
        s = str(raw_ln or "").replace("\r", "")
        if not s.strip():
            wrapped_lines.append("")
        else:
            wrapped_lines.extend(textwrap.wrap(s, width=88) or [""])

    def _pdf_escape(s: str) -> str:
        # Encode safely into PDF WinAnsi/Latin-1 compatible ASCII representation
        safe = s.encode("latin-1", errors="replace").decode("latin-1")
        return safe.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    lines_per_page = 48
    pages = [wrapped_lines[i:i + lines_per_page] for i in range(0, max(1, len(wrapped_lines)), lines_per_page)]

    # Build PDF objects manually
    objs: list[bytes] = []

    # 1: Catalog, 2: Pages placeholder, 3: Font
    font_obj_id = 3
    page_ids: list[int] = []
    next_id = 4
    page_pairs: list[tuple[int, int, list[str]]] = []
    for p_lines in pages:
        p_id = next_id
        c_id = next_id + 1
        next_id += 2
        page_ids.append(p_id)
        page_pairs.append((p_id, c_id, p_lines))

    kids_str = " ".join(f"{pid} 0 R" for pid in page_ids)
    objs.append(b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n")
    objs.append(f"2 0 obj\n<< /Type /Pages /Kids [ {kids_str} ] /Count {len(page_ids)} >>\nendobj\n".encode("ascii"))
    objs.append(b"3 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n")

    for p_id, c_id, p_lines in page_pairs:
        stream_cmds = ["BT", "/F1 10.5 Tf", "54 752 Td", "14 TL"]
        for ln in p_lines:
            stream_cmds.append(f"({_pdf_escape(ln)}) Tj T*")
        stream_cmds.append("ET")
        stream_bytes = ("\n".join(stream_cmds)).encode("latin-1", errors="replace")

        objs.append(
            f"{p_id} 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 {font_obj_id} 0 R >> >> /Contents {c_id} 0 R >>\nendobj\n".encode("ascii")
        )
        objs.append(
            f"{c_id} 0 obj\n<< /Length {len(stream_bytes)} >>\nstream\n".encode("ascii")
            + stream_bytes
            + b"\nendstream\nendobj\n"
        )

    out_buf = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: list[int] = [0]
    for obj in objs:
        offsets.append(len(out_buf))
        out_buf.extend(obj)

    xref_offset = len(out_buf)
    out_buf.extend(f"xref\n0 {len(offsets)}\n".encode("ascii"))
    out_buf.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out_buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out_buf.extend(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode("ascii")
    )
    atomic_write_via_temp(dest, lambda tmp: tmp.write_bytes(bytes(out_buf)))


# ── 1. Word Document Engine (.docx) ───────────────────────────────────────────

def _docx_set_cell_shading(cell, hex_color: str) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    tcPr = cell._tc.get_or_add_tcPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), hex_color.lstrip("#"))
    tcPr.append(shd)


def _docx_add_callout(doc, text: str) -> None:
    """Add a styled left-accent shaded callout paragraph without adding to doc.tables."""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Inches, Pt, RGBColor

    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(6)
    p.paragraph_format.space_after = Pt(8)
    p.paragraph_format.left_indent = Inches(0.2)
    p.paragraph_format.right_indent = Inches(0.15)

    pPr = p._p.get_or_add_pPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), "EEF5FA")
    pPr.append(shd)

    pBdr = OxmlElement("w:pBdr")
    left = OxmlElement("w:left")
    left.set(qn("w:val"), "single")
    left.set(qn("w:sz"), "24")
    left.set(qn("w:space"), "8")
    left.set(qn("w:color"), "0E3A5A")
    pBdr.append(left)
    pPr.append(pBdr)

    run = p.add_run(str(text))
    run.font.name = "Calibri"
    run.font.size = Pt(10.5)
    run.font.italic = True
    run.font.color.rgb = RGBColor(0x0E, 0x3A, 0x5A)


def _docx_add_table(doc, headers: list[str], rows: list[list[Any]]) -> None:
    from docx.shared import Pt, RGBColor
    from docx.enum.table import WD_TABLE_ALIGNMENT

    ncols = max(len(headers or []), max((len(r) for r in (rows or [])), default=0))
    if ncols <= 0:
        return
    tbl = doc.add_table(rows=0, cols=ncols)
    tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    try:
        tbl.style = "Table Grid"
    except Exception:
        pass

    if headers:
        hdr_cells = tbl.add_row().cells
        for i in range(ncols):
            txt = str(headers[i]) if i < len(headers) else ""
            hdr_cells[i].text = ""
            run = hdr_cells[i].paragraphs[0].add_run(txt)
            run.bold = True
            run.font.name = "Calibri"
            run.font.size = Pt(10)
            run.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
            _docx_set_cell_shading(hdr_cells[i], "163A59")

    for r_idx, row in enumerate(rows or []):
        rcells = tbl.add_row().cells
        for c_idx in range(ncols):
            val = str(row[c_idx]) if c_idx < len(row) else ""
            rcells[c_idx].text = ""
            run = rcells[c_idx].paragraphs[0].add_run(val)
            run.font.name = "Calibri"
            run.font.size = Pt(10)
            if r_idx % 2 == 1:
                _docx_set_cell_shading(rcells[c_idx], "F4F8FB")


def _append_docx_section(doc, sec: dict[str, Any]) -> None:
    from docx.shared import Inches, Pt, RGBColor

    heading = str(sec.get("heading") or sec.get("title") or "").strip()
    level = max(1, min(3, int(sec.get("level", 1) or 1)))
    if heading:
        h = doc.add_heading(heading, level=level)
        for run in h.runs:
            run.font.name = "Calibri"
            run.font.color.rgb = RGBColor(0x16, 0x3A, 0x59)

    for para in (sec.get("paragraphs") or ([] if not sec.get("body") else [sec.get("body")])):
        txt = str(para or "").strip()
        if txt:
            p = doc.add_paragraph(txt)
            p.paragraph_format.space_after = Pt(6)
            p.paragraph_format.line_spacing = 1.15
            for run in p.runs:
                run.font.name = "Calibri"
                run.font.size = Pt(11)

    for b in (sec.get("bullets") or []):
        txt = str(b or "").strip()
        if txt:
            bp = doc.add_paragraph(txt, style="List Bullet")
            bp.paragraph_format.space_after = Pt(3)
            for run in bp.runs:
                run.font.name = "Calibri"
                run.font.size = Pt(11)

    if sec.get("callout"):
        _docx_add_callout(doc, str(sec["callout"]))

    tbl = sec.get("table")
    if isinstance(tbl, dict):
        _docx_add_table(doc, list(tbl.get("headers") or []), list(tbl.get("rows") or []))

    img = str(sec.get("image_path") or "").strip()
    if img and Path(img).expanduser().is_file():
        doc.add_picture(str(Path(img).expanduser()), width=Inches(5.6))


def create_docx(
    path: str,
    title: str = "Untitled Document",
    sections: Optional[list[dict[str, Any]]] = None,
    *,
    subtitle: str = "",
    tables: Optional[list[dict[str, Any]]] = None,
    images: Optional[list[str]] = None,
    author: str = "BT-7274",
) -> dict[str, Any]:
    """Create a cleanly formatted `.docx` Word document."""
    from docx import Document
    from docx.shared import Inches, Pt, RGBColor

    target = resolve_user_path(path, default_ext=".docx", for_create=True)
    summary = f"Created Word document '{target.name}'"
    write_path, bak_id, lock = _prepare_write_target(target, summary)

    doc = Document()
    doc.core_properties.title = title or target.stem
    doc.core_properties.author = author or "BT-7274"

    for s in doc.sections:
        s.top_margin = Inches(0.85)
        s.bottom_margin = Inches(0.85)
        s.left_margin = Inches(0.9)
        s.right_margin = Inches(0.9)
        ftr = s.footer.paragraphs[0]
        frun = ftr.add_run(f"{title}  •  Generated by BT-7274")
        frun.font.size = Pt(8.5)
        frun.font.color.rgb = RGBColor(0x6B, 0x7A, 0x89)

    normal_st = doc.styles["Normal"]
    normal_st.font.name = "Calibri"
    normal_st.font.size = Pt(11)

    if title:
        tp = doc.add_heading(title, level=0)
        for r in tp.runs:
            r.font.name = "Calibri"
            r.font.size = Pt(24)
            r.font.bold = True
            r.font.color.rgb = RGBColor(0x0E, 0x3A, 0x5A)

    if subtitle:
        sp = doc.add_paragraph(subtitle)
        sp.paragraph_format.space_after = Pt(10)
        for r in sp.runs:
            r.font.name = "Calibri"
            r.font.size = Pt(11.5)
            r.font.italic = True
            r.font.color.rgb = RGBColor(0x4A, 0x62, 0x78)

    for sec in (sections or []):
        if isinstance(sec, str):
            _append_docx_section(doc, {"paragraphs": [sec]})
        elif isinstance(sec, dict):
            _append_docx_section(doc, sec)

    for tbl in (tables or []):
        if isinstance(tbl, dict):
            doc.add_paragraph("")
            _docx_add_table(doc, list(tbl.get("headers") or []), list(tbl.get("rows") or []))

    for img in (images or []):
        p_img = Path(str(img)).expanduser()
        if p_img.is_file():
            doc.add_picture(str(p_img), width=Inches(5.6))

    atomic_write_via_temp(write_path, lambda tmp: doc.save(str(tmp)))
    return _finalize_write_result(target, write_path, "created", summary, bak_id, lock)


def _replace_in_paragraph(paragraph, old: str, new: str) -> int:
    """Replace `old` -> `new` in a docx paragraph, preserving run styling where possible."""
    if not old or old not in paragraph.text:
        return 0
    count = 0
    for run in paragraph.runs:
        if old in run.text:
            c = run.text.count(old)
            run.text = run.text.replace(old, new)
            count += c
    # Handle split runs where `old` spanned adjacent XML runs
    if old in paragraph.text and paragraph.runs:
        c = paragraph.text.count(old)
        updated = paragraph.text.replace(old, new)
        paragraph.runs[0].text = updated
        for r in paragraph.runs[1:]:
            r.text = ""
        count += c
    return count


def edit_docx(path: str, operations: list[dict[str, Any]]) -> dict[str, Any]:
    """Perform style-preserving targeted edits on an existing `.docx` document."""
    from docx import Document

    target = resolve_user_path(path, default_ext=".docx", for_create=False)
    if not target.exists():
        raise FileNotFoundError(f"Word document not found: {target}")

    summary = f"Edited Word document '{target.name}' ({len(operations or [])} operation(s))"
    write_path, bak_id, lock = _prepare_write_target(target, summary)

    doc = Document(str(target))
    changes = 0

    for op in (operations or []):
        if not isinstance(op, dict):
            continue
        kind = str(op.get("op") or op.get("type") or op.get("action") or "").strip().lower()

        if kind in ("replace", "find_replace", "replace_text"):
            old = str(op.get("old") or op.get("find") or "")
            new = str(op.get("new") or op.get("replace") or "")
            if old:
                for p in doc.paragraphs:
                    changes += _replace_in_paragraph(p, old, new)
                for tbl in doc.tables:
                    for row in tbl.rows:
                        for cell in row.cells:
                            for p in cell.paragraphs:
                                changes += _replace_in_paragraph(p, old, new)

        elif kind in ("append_section", "add_section", "append"):
            _append_docx_section(doc, op)
            changes += 1

        elif kind in ("insert_section", "insert_after"):
            after_q = str(op.get("after_heading") or op.get("after") or "").strip().lower()
            anchor_p = None
            if after_q:
                for p in doc.paragraphs:
                    if after_q in p.text.lower():
                        anchor_p = p
                        break
            if anchor_p is None:
                _append_docx_section(doc, op)
                changes += 1
            else:
                # Build elements cleanly at end, then move their XML nodes right after anchor_p
                before_len = len(doc.element.body)
                _append_docx_section(doc, op)
                # Last elements before sectPr were newly added
                body = doc.element.body
                new_nodes = [body[i] for i in range(before_len - 1, len(body) - 1)]
                cursor = anchor_p._p
                for node in new_nodes:
                    body.remove(node)
                    cursor.addnext(node)
                    cursor = node
                changes += 1

        elif kind in ("update_table_cell", "set_cell"):
            t_idx = int(op.get("table_index", 0) or 0)
            r_idx = int(op.get("row", 0) or 0)
            c_idx = int(op.get("col", 0) or 0)
            val = str(op.get("value", ""))
            if 0 <= t_idx < len(doc.tables):
                tbl = doc.tables[t_idx]
                if 0 <= r_idx < len(tbl.rows) and 0 <= c_idx < len(tbl.rows[r_idx].cells):
                    cell = tbl.rows[r_idx].cells[c_idx]
                    p0 = cell.paragraphs[0]
                    if p0.runs:
                        p0.runs[0].text = val
                        for r in p0.runs[1:]:
                            r.text = ""
                    else:
                        p0.text = val
                    changes += 1

        elif kind in ("rewrite_paragraph", "replace_paragraph"):
            new_txt = str(op.get("new_text") or op.get("text") or "")
            p_idx = op.get("index")
            match_q = str(op.get("match") or "").strip().lower()
            target_p = None
            if p_idx is not None and 0 <= int(p_idx) < len(doc.paragraphs):
                target_p = doc.paragraphs[int(p_idx)]
            elif match_q:
                for p in doc.paragraphs:
                    if match_q in p.text.lower():
                        target_p = p
                        break
            if target_p is not None:
                if target_p.runs:
                    target_p.runs[0].text = new_txt
                    for r in target_p.runs[1:]:
                        r.text = ""
                else:
                    target_p.text = new_txt
                changes += 1

    atomic_write_via_temp(write_path, lambda tmp: doc.save(str(tmp)))
    return _finalize_write_result(
        target, write_path, "edited", summary, bak_id, lock, extra={"changes": changes}
    )


# ── 2. PowerPoint Presentation Engine (.pptx) ─────────────────────────────────

_PPTX_THEMES = {
    "obsidian": {
        "bg": (0x0A, 0x13, 0x1F),
        "card": (0x11, 0x22, 0x36),
        "title": (0xFF, 0xFF, 0xFF),
        "accent": (0x00, 0xD4, 0xFF),
        "accent2": (0xFF, 0xAA, 0x00),
        "text": (0xDC, 0xEA, 0xF5),
        "muted": (0x7E, 0x9F, 0xB8),
    },
    "executive": {
        "bg": (0xF8, 0xFA, 0xFC),
        "card": (0xFF, 0xFF, 0xFF),
        "title": (0x0F, 0x27, 0x44),
        "accent": (0x1D, 0x5B, 0x9B),
        "accent2": (0xD9, 0x77, 0x06),
        "text": (0x1E, 0x29, 0x3B),
        "muted": (0x64, 0x74, 0x8B),
    },
    "minimal": {
        "bg": (0xFF, 0xFF, 0xFF),
        "card": (0xF3, 0xF4, 0xF6),
        "title": (0x11, 0x18, 0x27),
        "accent": (0x25, 0x63, 0xEB),
        "accent2": (0x05, 0x96, 0x69),
        "text": (0x37, 0x41, 0x51),
        "muted": (0x6B, 0x72, 0x80),
    },
}


def _rgb(tup: tuple[int, int, int]):
    from pptx.dml.color import RGBColor
    return RGBColor(*tup)


def _apply_slide_bg(slide, color_tup: tuple[int, int, int]) -> None:
    bg = slide.background
    fill = bg.fill
    fill.solid()
    fill.fore_color.rgb = _rgb(color_tup)


def _add_header_and_footer(slide, heading: str, page_num: int, total_pages: int, theme: dict) -> None:
    from pptx.util import Inches, Pt

    # Accent top rule
    bar = slide.shapes.add_shape(1, Inches(0.65), Inches(0.45), Inches(0.55), Inches(0.06))  # rectangle
    bar.fill.solid()
    bar.fill.fore_color.rgb = _rgb(theme["accent"])
    bar.line.fill.background()

    tb = slide.shapes.add_textbox(Inches(0.65), Inches(0.55), Inches(12.0), Inches(0.85))
    tf = tb.text_frame
    tf.word_wrap = True
    p = tf.paragraphs[0]
    p.text = heading
    p.font.name = "Calibri"
    p.font.size = Pt(28)
    p.font.bold = True
    p.font.color.rgb = _rgb(theme["title"])

    ft = slide.shapes.add_textbox(Inches(0.65), Inches(7.05), Inches(12.0), Inches(0.32))
    ftf = ft.text_frame
    fp = ftf.paragraphs[0]
    fp.text = f"BT-7274 Presentation  •  {page_num} / {total_pages}"
    fp.font.name = "Calibri"
    fp.font.size = Pt(10)
    fp.font.color.rgb = _rgb(theme["muted"])


def create_pptx(
    path: str,
    title: str,
    slides: list[dict[str, Any]],
    *,
    subtitle: str = "",
    theme: str = "executive",
) -> dict[str, Any]:
    """Create a balanced widescreen 16:9 PowerPoint (`.pptx`) deck with native layouts, tables & charts."""
    from pptx import Presentation
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE
    from pptx.enum.text import PP_ALIGN
    from pptx.util import Inches, Pt

    target = resolve_user_path(path, default_ext=".pptx", for_create=True)
    summary = f"Created presentation '{target.name}' ({len(slides or []) + 1} slide(s))"
    write_path, bak_id, lock = _prepare_write_target(target, summary)

    th = _PPTX_THEMES.get((theme or "executive").lower(), _PPTX_THEMES["executive"])
    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)
    blank_layout = prs.slide_layouts[6] if len(prs.slide_layouts) > 6 else prs.slide_layouts[-1]

    slide_specs = list(slides or [])
    has_explicit_title = bool(slide_specs and str(slide_specs[0].get("layout") or "").lower() == "title")
    if not has_explicit_title:
        slide_specs.insert(0, {"layout": "title", "title": title, "subtitle": subtitle})

    total_slides = len(slide_specs)
    for idx, spec in enumerate(slide_specs, start=1):
        sl = prs.slides.add_slide(blank_layout)
        _apply_slide_bg(sl, th["bg"])

        layout_kind = str(spec.get("layout") or "bullets").strip().lower()
        s_title = str(spec.get("title") or f"Slide {idx}").strip()
        notes = str(spec.get("notes") or spec.get("speaker_notes") or "").strip()
        if notes:
            sl.notes_slide.notes_text_frame.text = notes

        if layout_kind == "title":
            bar = sl.shapes.add_shape(1, Inches(1.0), Inches(2.2), Inches(1.2), Inches(0.08))
            bar.fill.solid()
            bar.fill.fore_color.rgb = _rgb(th["accent"])
            bar.line.fill.background()

            tb = sl.shapes.add_textbox(Inches(1.0), Inches(2.45), Inches(11.3), Inches(2.0))
            tf = tb.text_frame
            tf.word_wrap = True
            p = tf.paragraphs[0]
            p.text = s_title
            p.font.name = "Calibri"
            p.font.size = Pt(42)
            p.font.bold = True
            p.font.color.rgb = _rgb(th["title"])

            sub_txt = str(spec.get("subtitle") or subtitle or datetime.now().strftime("%B %d, %Y"))
            sb = sl.shapes.add_textbox(Inches(1.0), Inches(4.5), Inches(11.0), Inches(1.2))
            stf = sb.text_frame
            stf.word_wrap = True
            sp = stf.paragraphs[0]
            sp.text = sub_txt
            sp.font.name = "Calibri"
            sp.font.size = Pt(20)
            sp.font.color.rgb = _rgb(th["accent"])
            continue

        if layout_kind == "section":
            bar = sl.shapes.add_shape(1, Inches(1.0), Inches(3.25), Inches(2.0), Inches(0.07))
            bar.fill.solid()
            bar.fill.fore_color.rgb = _rgb(th["accent2"])
            bar.line.fill.background()

            tb = sl.shapes.add_textbox(Inches(1.0), Inches(3.5), Inches(11.0), Inches(1.6))
            tf = tb.text_frame
            tf.word_wrap = True
            p = tf.paragraphs[0]
            p.text = s_title
            p.font.name = "Calibri"
            p.font.size = Pt(36)
            p.font.bold = True
            p.font.color.rgb = _rgb(th["title"])
            continue

        _add_header_and_footer(sl, s_title, idx, total_slides, th)

        if layout_kind == "two_column":
            left_items = list(spec.get("left") or spec.get("bullets") or [])
            right_items = list(spec.get("right") or [])
            for col_i, (col_x, col_hdr, items) in enumerate([
                (0.65, str(spec.get("left_title") or ""), left_items),
                (6.85, str(spec.get("right_title") or ""), right_items),
            ]):
                card = sl.shapes.add_shape(5, Inches(col_x), Inches(1.55), Inches(5.83), Inches(5.2))  # rounded rect
                card.fill.solid()
                card.fill.fore_color.rgb = _rgb(th["card"])
                card.line.color.rgb = _rgb(th["accent"] if col_i == 0 else th["accent2"])

                tf = sl.shapes.add_textbox(Inches(col_x + 0.25), Inches(1.75), Inches(5.33), Inches(4.8)).text_frame
                tf.word_wrap = True
                first = True
                if col_hdr:
                    p = tf.paragraphs[0]
                    p.text = col_hdr
                    p.font.name = "Calibri"
                    p.font.size = Pt(20)
                    p.font.bold = True
                    p.font.color.rgb = _rgb(th["accent"] if col_i == 0 else th["accent2"])
                    p.space_after = Pt(10)
                    first = False
                for item in items:
                    p = tf.paragraphs[0] if first else tf.add_paragraph()
                    first = False
                    p.text = f"•  {item}"
                    p.font.name = "Calibri"
                    p.font.size = Pt(16)
                    p.font.color.rgb = _rgb(th["text"])
                    p.space_after = Pt(8)

        elif layout_kind == "cards":
            cards = list(spec.get("cards") or [])
            if not cards and spec.get("bullets"):
                cards = [{"title": f"Point {i + 1}", "body": b} for i, b in enumerate(spec["bullets"][:4])]
            n_cards = max(1, min(4, len(cards)))
            gap = 0.25
            total_w = 12.03
            card_w = (total_w - gap * (n_cards - 1)) / n_cards
            for c_i, cspec in enumerate(cards[:4]):
                cx = 0.65 + c_i * (card_w + gap)
                box = sl.shapes.add_shape(5, Inches(cx), Inches(1.65), Inches(card_w), Inches(5.0))
                box.fill.solid()
                box.fill.fore_color.rgb = _rgb(th["card"])
                box.line.color.rgb = _rgb(th["accent"])
                tf = sl.shapes.add_textbox(Inches(cx + 0.18), Inches(1.85), Inches(card_w - 0.36), Inches(4.6)).text_frame
                tf.word_wrap = True
                c_title = str(cspec.get("title") or "") if isinstance(cspec, dict) else ""
                c_body = str(cspec.get("body") or cspec.get("text") or "") if isinstance(cspec, dict) else str(cspec)
                p0 = tf.paragraphs[0]
                p0.text = c_title
                p0.font.name = "Calibri"
                p0.font.size = Pt(18)
                p0.font.bold = True
                p0.font.color.rgb = _rgb(th["accent"])
                p0.space_after = Pt(10)
                p1 = tf.add_paragraph()
                p1.text = c_body
                p1.font.name = "Calibri"
                p1.font.size = Pt(15)
                p1.font.color.rgb = _rgb(th["text"])

        elif layout_kind == "table" and isinstance(spec.get("table"), dict):
            tbl_spec = spec["table"]
            headers = list(tbl_spec.get("headers") or [])
            rows = list(tbl_spec.get("rows") or [])
            ncols = max(len(headers), max((len(r) for r in rows), default=0), 1)
            nrows = (1 if headers else 0) + len(rows)
            if nrows > 0:
                tshape = sl.shapes.add_table(nrows, ncols, Inches(0.65), Inches(1.6), Inches(12.03), Inches(min(5.1, 0.55 * nrows))).table
                r_offset = 0
                if headers:
                    for c_i in range(ncols):
                        cell = tshape.cell(0, c_i)
                        cell.text = str(headers[c_i]) if c_i < len(headers) else ""
                        cell.fill.solid()
                        cell.fill.fore_color.rgb = _rgb(th["accent"])
                        for p in cell.text_frame.paragraphs:
                            p.font.bold = True
                            p.font.size = Pt(14)
                            p.alignment = PP_ALIGN.LEFT
                    r_offset = 1
                for r_i, row in enumerate(rows):
                    for c_i in range(ncols):
                        cell = tshape.cell(r_i + r_offset, c_i)
                        cell.text = str(row[c_i]) if c_i < len(row) else ""
                        for p in cell.text_frame.paragraphs:
                            p.font.size = Pt(13)
                            p.font.color.rgb = _rgb(th["text"])

        elif layout_kind == "chart" and isinstance(spec.get("chart"), dict):
            ch = spec["chart"]
            cdata = CategoryChartData()
            cdata.categories = list(ch.get("categories") or [])
            for ser in (ch.get("series") or []):
                if isinstance(ser, dict):
                    cdata.add_series(str(ser.get("name") or "Series"), list(ser.get("values") or []))
            ctype_map = {
                "bar": XL_CHART_TYPE.COLUMN_CLUSTERED,
                "column": XL_CHART_TYPE.COLUMN_CLUSTERED,
                "line": XL_CHART_TYPE.LINE,
                "pie": XL_CHART_TYPE.PIE,
            }
            ctype = ctype_map.get(str(ch.get("type") or "column").lower(), XL_CHART_TYPE.COLUMN_CLUSTERED)
            sl.shapes.add_chart(ctype, Inches(0.8), Inches(1.6), Inches(11.7), Inches(5.1), cdata)

        else:
            # Default clean bullet/summary panel
            bullets = list(spec.get("bullets") or [])
            body = str(spec.get("body") or "").strip()
            if body and not bullets:
                bullets = [line.strip() for line in body.splitlines() if line.strip()]
            tf = sl.shapes.add_textbox(Inches(0.85), Inches(1.6), Inches(11.6), Inches(5.1)).text_frame
            tf.word_wrap = True
            font_sz = Pt(19 if len(bullets) <= 5 else (16 if len(bullets) <= 8 else 14))
            for b_i, b in enumerate(bullets):
                p = tf.paragraphs[0] if b_i == 0 else tf.add_paragraph()
                p.text = f"▸  {b}"
                p.font.name = "Calibri"
                p.font.size = font_sz
                p.font.color.rgb = _rgb(th["text"])
                p.space_after = Pt(10 if len(bullets) <= 5 else 6)

    atomic_write_via_temp(write_path, lambda tmp: prs.save(str(tmp)))
    return _finalize_write_result(
        target, write_path, "created", summary, bak_id, lock, extra={"slide_count": total_slides}
    )


def _reorder_pptx_slide(prs, from_idx: int, to_idx: int) -> bool:
    sld_id_lst = prs.slides._sldIdLst
    items = list(sld_id_lst)
    if not (0 <= from_idx < len(items) and 0 <= to_idx < len(items)):
        return False
    el = items[from_idx]
    sld_id_lst.remove(el)
    sld_id_lst.insert(to_idx, el)
    return True


def _delete_pptx_slide(prs, idx: int) -> bool:
    sld_id_lst = prs.slides._sldIdLst
    items = list(sld_id_lst)
    if not (0 <= idx < len(items)):
        return False
    rId = items[idx].rId
    prs.part.drop_rel(rId)
    sld_id_lst.remove(items[idx])
    return True


def _resolve_slide_idx(op: dict[str, Any], total: int) -> Optional[int]:
    if "slide_number" in op and op["slide_number"] is not None:
        idx = int(op["slide_number"]) - 1
    elif "slide_index" in op and op["slide_index"] is not None:
        idx = int(op["slide_index"])
    else:
        return None
    return idx if 0 <= idx < total else None


def edit_pptx(path: str, operations: list[dict[str, Any]]) -> dict[str, Any]:
    """Edit an existing `.pptx` deck while preserving slide master & template styling."""
    from pptx import Presentation

    target = resolve_user_path(path, default_ext=".pptx", for_create=False)
    if not target.exists():
        raise FileNotFoundError(f"Presentation not found: {target}")

    summary = f"Edited presentation '{target.name}' ({len(operations or [])} operation(s))"
    write_path, bak_id, lock = _prepare_write_target(target, summary)

    prs = Presentation(str(target))
    changes = 0

    for op in (operations or []):
        if not isinstance(op, dict):
            continue
        kind = str(op.get("op") or op.get("type") or op.get("action") or "").strip().lower()

        if kind in ("add_slide", "append_slide"):
            # Pick content layout matching existing template cleanly
            layout = prs.slide_layouts[1] if len(prs.slide_layouts) > 1 else prs.slide_layouts[0]
            desired = str(op.get("layout_name") or "").strip().lower()
            if desired:
                for cand in prs.slide_layouts:
                    if desired in cand.name.lower():
                        layout = cand
                        break
            sl = prs.slides.add_slide(layout)
            if sl.shapes.title is not None and op.get("title"):
                sl.shapes.title.text = str(op["title"])
            bullets = list(op.get("bullets") or [])
            body_txt = str(op.get("body") or "")
            body_lines = bullets if bullets else ([ln.strip() for ln in body_txt.splitlines() if ln.strip()] if body_txt else [])
            if body_lines:
                ph = next((s for s in sl.placeholders if s.placeholder_format.idx != 0 and s.has_text_frame), None)
                if ph is not None:
                    tf = ph.text_frame
                    tf.clear()
                    for bi, line in enumerate(body_lines):
                        p = tf.paragraphs[0] if bi == 0 else tf.add_paragraph()
                        p.text = str(line)
            if op.get("notes"):
                sl.notes_slide.notes_text_frame.text = str(op["notes"])
            if "insert_at" in op and op["insert_at"] is not None:
                _reorder_pptx_slide(prs, len(prs.slides) - 1, max(0, min(len(prs.slides) - 1, int(op["insert_at"]))))
            changes += 1

        elif kind in ("edit_slide", "update_slide"):
            idx = _resolve_slide_idx(op, len(prs.slides))
            if idx is None:
                continue
            sl = prs.slides[idx]
            if op.get("title") is not None and sl.shapes.title is not None:
                sl.shapes.title.text = str(op["title"])
            if op.get("bullets") is not None:
                bullets = list(op["bullets"])
                target_shape = next((s for s in sl.placeholders if s != sl.shapes.title and s.has_text_frame), None)
                if target_shape is None:
                    target_shape = next((s for s in sl.shapes if s != sl.shapes.title and s.has_text_frame), None)
                if target_shape is not None:
                    tf = target_shape.text_frame
                    tf.clear()
                    for bi, line in enumerate(bullets):
                        p = tf.paragraphs[0] if bi == 0 else tf.add_paragraph()
                        p.text = str(line)
            if op.get("notes") is not None:
                sl.notes_slide.notes_text_frame.text = str(op["notes"])
            if op.get("old") and op.get("new") is not None:
                old_s, new_s = str(op["old"]), str(op["new"])
                for shp in sl.shapes:
                    if shp.has_text_frame:
                        for p in shp.text_frame.paragraphs:
                            for r in p.runs:
                                if old_s in r.text:
                                    r.text = r.text.replace(old_s, new_s)
            changes += 1

        elif kind in ("delete_slide", "remove_slide"):
            idx = _resolve_slide_idx(op, len(prs.slides))
            if idx is not None and _delete_pptx_slide(prs, idx):
                changes += 1

        elif kind in ("reorder_slide", "reorder_slides", "move_slide"):
            fi = int(op.get("from_index", 0))
            ti = int(op.get("to_index", 0))
            if _reorder_pptx_slide(prs, fi, ti):
                changes += 1

    atomic_write_via_temp(write_path, lambda tmp: prs.save(str(tmp)))
    return _finalize_write_result(
        target, write_path, "edited", summary, bak_id, lock, extra={"changes": changes, "slide_count": len(prs.slides)}
    )


# ── 3. Spreadsheet Engine (.xlsx / .csv) ──────────────────────────────────────

def _style_xlsx_sheet(ws, headers: list[str], rows: list[list[Any]], freeze_header: bool = True) -> None:
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    hdr_fill = PatternFill("solid", fgColor="163A59")
    hdr_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    zebra_fill = PatternFill("solid", fgColor="F2F7FB")
    body_font = Font(name="Calibri", size=10.5)
    thin = Side(style="thin", color="D0DCE5")
    cell_border = Border(left=thin, right=thin, top=thin, bottom=thin)

    if headers:
        ws.append([str(h) for h in headers])
        for c_idx in range(1, len(headers) + 1):
            c = ws.cell(row=1, column=c_idx)
            c.fill = hdr_fill
            c.font = hdr_font
            c.alignment = Alignment(horizontal="center", vertical="center")
            c.border = cell_border
        if freeze_header:
            ws.freeze_panes = "A2"

    start_row = 2 if headers else 1
    for r_i, row in enumerate(rows or []):
        clean_row = []
        for val in row:
            # Preserve Excel dynamic formulas strictly (`=SUM(...)`, `=AVERAGE(...)`, `=IF(...)`)
            clean_row.append(val)
        ws.append(clean_row)
        excel_r = start_row + r_i
        for c_idx in range(1, max(len(clean_row), len(headers)) + 1):
            c = ws.cell(row=excel_r, column=c_idx)
            c.font = body_font
            c.border = cell_border
            if r_i % 2 == 1:
                c.fill = zebra_fill

    # Auto-size columns safely
    for col_cells in ws.columns:
        max_len = 0
        col_letter = get_column_letter(col_cells[0].column)
        for c in col_cells:
            v = "" if c.value is None else str(c.value)
            if v.startswith("="):
                v = "123456.78"
            max_len = max(max_len, len(v))
        ws.column_dimensions[col_letter].width = max(11, min(46, max_len + 4))


def create_xlsx(
    path: str,
    sheets: Optional[list[dict[str, Any]]] = None,
    *,
    headers: Optional[list[str]] = None,
    rows: Optional[list[list[Any]]] = None,
    charts: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    """Create a multi-sheet `.xlsx` (or `.csv`) workbook with real formulas, styling, and charts."""
    target = resolve_user_path(path, default_ext=".xlsx", for_create=True)
    summary = f"Created spreadsheet '{target.name}'"
    write_path, bak_id, lock = _prepare_write_target(target, summary)

    sheet_list = list(sheets or [])
    if not sheet_list:
        sheet_list = [{"name": "Sheet1", "headers": headers or [], "rows": rows or []}]

    if target.suffix.lower() == ".csv":
        s0 = sheet_list[0]
        hdrs = list(s0.get("headers") or [])
        data_rows = list(s0.get("rows") or [])
        def _write_csv(tmp: Path) -> None:
            with open(tmp, "w", encoding="utf-8", newline="") as f:
                w = csv.writer(f)
                if hdrs:
                    w.writerow(hdrs)
                w.writerows(data_rows)
        atomic_write_via_temp(write_path, _write_csv)
        return _finalize_write_result(target, write_path, "created", summary, bak_id, lock)

    import openpyxl
    from openpyxl.chart import BarChart, LineChart, PieChart, Reference

    wb = openpyxl.Workbook()
    first = True
    for s_spec in sheet_list:
        sname = str(s_spec.get("name") or "Sheet1")[:31]
        if first:
            ws = wb.active
            ws.title = sname
            first = False
        else:
            ws = wb.create_sheet(title=sname)

        _style_xlsx_sheet(
            ws,
            list(s_spec.get("headers") or []),
            list(s_spec.get("rows") or []),
            freeze_header=bool(s_spec.get("freeze_header", True)),
        )
        for cell_ref, val in (s_spec.get("formulas") or {}).items():
            ws[str(cell_ref)] = val
        for cell_ref, fmt in (s_spec.get("number_formats") or {}).items():
            ws[str(cell_ref)].number_format = str(fmt)

    for ch in (charts or []):
        if not isinstance(ch, dict):
            continue
        ws_name = str(ch.get("sheet") or wb.sheetnames[0])
        ws = wb[ws_name] if ws_name in wb.sheetnames else wb.active
        ctype = str(ch.get("type") or "bar").lower()
        chart_obj = {"line": LineChart, "pie": PieChart}.get(ctype, BarChart)()
        chart_obj.title = str(ch.get("title") or "Chart")
        min_col = int(ch.get("min_col", 2))
        max_col = int(ch.get("max_col", ws.max_column or 2))
        min_row = int(ch.get("min_row", 1))
        max_row = int(ch.get("max_row", ws.max_row or 2))
        data_ref = Reference(ws, min_col=min_col, max_col=max_col, min_row=min_row, max_row=max_row)
        chart_obj.add_data(data_ref, titles_from_data=True)
        if ws.max_row >= 2:
            cat_col = int(ch.get("cat_col", 1))
            cats = Reference(ws, min_col=cat_col, min_row=min_row + 1, max_row=max_row)
            chart_obj.set_categories(cats)
        ws.add_chart(chart_obj, str(ch.get("anchor") or "E2"))

    atomic_write_via_temp(write_path, lambda tmp: wb.save(str(tmp)))
    return _finalize_write_result(
        target, write_path, "created", summary, bak_id, lock, extra={"sheets": wb.sheetnames}
    )


def edit_xlsx(path: str, operations: list[dict[str, Any]]) -> dict[str, Any]:
    """Edit an existing `.xlsx` workbook cleanly (formulas, cells, rows, sheets) with backup."""
    import openpyxl

    target = resolve_user_path(path, default_ext=".xlsx", for_create=False)
    if not target.exists():
        raise FileNotFoundError(f"Spreadsheet not found: {target}")

    summary = f"Edited spreadsheet '{target.name}' ({len(operations or [])} operation(s))"
    write_path, bak_id, lock = _prepare_write_target(target, summary)

    wb = openpyxl.load_workbook(str(target))
    changes = 0

    for op in (operations or []):
        if not isinstance(op, dict):
            continue
        kind = str(op.get("op") or op.get("type") or op.get("action") or "").strip().lower()
        sname = str(op.get("sheet") or wb.active.title)
        ws = wb[sname] if sname in wb.sheetnames else wb.active

        if kind in ("set_cell", "set_formula"):
            ref = str(op.get("cell") or "")
            val = op.get("value")
            if ref:
                ws[ref] = val
                changes += 1
            elif "row" in op and "col" in op:
                ws.cell(row=int(op["row"]), column=int(op["col"]), value=val)
                changes += 1

        elif kind == "set_cells":
            for ref, val in (op.get("cells") or {}).items():
                ws[str(ref)] = val
                changes += 1

        elif kind in ("append_rows", "append_row"):
            rows_to_add = op.get("rows") or ([op["row"]] if op.get("row") else [])
            for r in rows_to_add:
                ws.append(list(r))
                changes += 1

        elif kind == "add_sheet":
            new_name = str(op.get("name") or f"Sheet{len(wb.sheetnames) + 1}")[:31]
            nws = wb.create_sheet(title=new_name)
            if op.get("headers") or op.get("rows"):
                _style_xlsx_sheet(nws, list(op.get("headers") or []), list(op.get("rows") or []))
            changes += 1

        elif kind == "rename_sheet":
            new_name = str(op.get("new_name") or "").strip()[:31]
            if new_name:
                ws.title = new_name
                changes += 1

    atomic_write_via_temp(write_path, lambda tmp: wb.save(str(tmp)))
    return _finalize_write_result(
        target, write_path, "edited", summary, bak_id, lock, extra={"changes": changes, "sheets": wb.sheetnames}
    )


# ── 4. PDF & Universal Reader / Converter Engine ──────────────────────────────

def _read_pdf_text(path: Path, max_chars: int = 24000) -> str:
    try:
        import pypdf  # type: ignore
        reader = pypdf.PdfReader(str(path))
        chunks = [f"[Page {i + 1}]\n{pg.extract_text() or ''}" for i, pg in enumerate(reader.pages)]
        return "\n\n".join(chunks)[:max_chars]
    except Exception:
        pass
    try:
        import PyPDF2  # type: ignore
        reader = PyPDF2.PdfReader(str(path))
        chunks = [f"[Page {i + 1}]\n{pg.extract_text() or ''}" for i, pg in enumerate(reader.pages)]
        return "\n\n".join(chunks)[:max_chars]
    except Exception:
        pass
    try:
        import pdfplumber  # type: ignore
        with pdfplumber.open(str(path)) as pdf:
            chunks = [f"[Page {i + 1}]\n{pg.extract_text() or ''}" for i, pg in enumerate(pdf.pages)]
        return "\n\n".join(chunks)[:max_chars]
    except Exception as exc:
        raise RuntimeError(f"PDF extraction failed: {exc}")


def read_document(path: str, max_chars: int = 24000) -> dict[str, Any]:
    """Read text and structure from `.docx`, `.pptx`, `.xlsx`, `.csv`, `.pdf`, `.md`, or code files."""
    p = resolve_user_path(path, for_create=False)
    if not p.exists():
        raise FileNotFoundError(f"File not found: {p}")

    ext = p.suffix.lower()
    content = ""
    meta: dict[str, Any] = {"extension": ext, "size_bytes": int(p.stat().st_size)}

    if ext == ".pdf":
        content = _read_pdf_text(p, max_chars=max_chars)
    elif ext == ".docx":
        from docx import Document
        doc = Document(str(p))
        parts = [para.text for para in doc.paragraphs if para.text.strip()]
        for ti, tbl in enumerate(doc.tables):
            rows_s = [" | ".join(c.text.strip() for c in r.cells) for r in tbl.rows]
            parts.append(f"[Table {ti + 1}]\n" + "\n".join(rows_s))
        content = "\n\n".join(parts)[:max_chars]
        meta["paragraph_count"] = len(doc.paragraphs)
        meta["table_count"] = len(doc.tables)
    elif ext == ".pptx":
        from pptx import Presentation
        prs = Presentation(str(p))
        parts = []
        for idx, sl in enumerate(prs.slides, 1):
            lines = [f"[Slide {idx}]"]
            for shp in sl.shapes:
                if shp.has_text_frame and shp.text_frame.text.strip():
                    lines.append(shp.text_frame.text.strip())
            if sl.has_notes_slide and sl.notes_slide.notes_text_frame.text.strip():
                lines.append(f"Notes: {sl.notes_slide.notes_text_frame.text.strip()}")
            parts.append("\n".join(lines))
        content = "\n\n".join(parts)[:max_chars]
        meta["slide_count"] = len(prs.slides)
    elif ext in (".xlsx", ".xlsm"):
        import openpyxl
        wb = openpyxl.load_workbook(str(p), data_only=False)
        parts = []
        for sname in wb.sheetnames:
            ws = wb[sname]
            rows_s = ["\t".join("" if v is None else str(v) for v in row) for row in ws.iter_rows(values_only=True)]
            parts.append(f"[Sheet: {sname}]\n" + "\n".join(rows_s[:200]))
        content = "\n\n".join(parts)[:max_chars]
        meta["sheets"] = wb.sheetnames
    else:
        content = p.read_text(encoding="utf-8", errors="ignore")[:max_chars]

    return {
        "ok": True,
        "path": str(p),
        "filename": p.name,
        "content": content,
        "truncated": len(content) >= max_chars,
        **meta,
    }


def merge_pdfs(input_paths: list[str], output_path: str) -> dict[str, Any]:
    """Merge multiple PDF files into one combined `.pdf`."""
    try:
        from pypdf import PdfWriter  # type: ignore
    except ImportError:
        from PyPDF2 import PdfMerger as PdfWriter  # type: ignore

    target = resolve_user_path(output_path, default_ext=".pdf", for_create=True)
    summary = f"Merged {len(input_paths)} PDF(s) into '{target.name}'"
    write_path, bak_id, lock = _prepare_write_target(target, summary)

    merger = PdfWriter()
    count = 0
    for rp in input_paths:
        src = resolve_user_path(rp, for_create=False)
        if not src.is_file():
            raise FileNotFoundError(f"PDF not found: {src}")
        merger.append(str(src))
        count += 1

    def _save(tmp: Path) -> None:
        with open(tmp, "wb") as f:
            merger.write(f)
        if hasattr(merger, "close"):
            merger.close()

    atomic_write_via_temp(write_path, _save)
    return _finalize_write_result(target, write_path, "created", summary, bak_id, lock, extra={"merged_files": count})


def split_pdf(source_path: str, output_path: str, start_page: int = 1, end_page: Optional[int] = None) -> dict[str, Any]:
    """Extract an inclusive 1-based page range from a PDF into a new PDF."""
    try:
        from pypdf import PdfReader, PdfWriter  # type: ignore
    except ImportError:
        from PyPDF2 import PdfReader, PdfWriter  # type: ignore

    src = resolve_user_path(source_path, for_create=False)
    if not src.is_file():
        raise FileNotFoundError(f"PDF not found: {src}")

    reader = PdfReader(str(src))
    total = len(reader.pages)
    lo = max(1, int(start_page))
    hi = min(total, int(end_page if end_page is not None else total))
    if lo > hi:
        raise ValueError(f"Invalid page range {lo}..{hi} for {total}-page PDF.")

    target = resolve_user_path(output_path, default_ext=".pdf", for_create=True)
    summary = f"Extracted pages {lo}-{hi} of '{src.name}' -> '{target.name}'"
    write_path, bak_id, lock = _prepare_write_target(target, summary)

    writer = PdfWriter()
    for idx in range(lo - 1, hi):
        writer.add_page(reader.pages[idx])

    def _save(tmp: Path) -> None:
        with open(tmp, "wb") as f:
            writer.write(f)

    atomic_write_via_temp(write_path, _save)
    return _finalize_write_result(target, write_path, "created", summary, bak_id, lock, extra={"pages_extracted": hi - lo + 1})


def _markdown_to_docx(src: Path, dest: Path) -> None:
    """Parse Markdown headings, lists, code, and pipe tables into styled Word `.docx`."""
    md_text = src.read_text(encoding="utf-8", errors="ignore")
    title = src.stem.replace("_", " ").replace("-", " ").title()
    sections: list[dict[str, Any]] = []
    cur_sec: dict[str, Any] = {"heading": "", "level": 1, "paragraphs": [], "bullets": []}

    lines = md_text.splitlines()
    i = 0
    while i < len(lines):
        ln = lines[i]
        stripped = ln.strip()
        if stripped.startswith("#"):
            m = re.match(r"^(#{1,3})\s+(.+)$", stripped)
            if m:
                lvl = len(m.group(1))
                htxt = m.group(2).strip()
                if lvl == 1 and not sections and not cur_sec["paragraphs"] and not cur_sec["bullets"] and not cur_sec["heading"]:
                    title = htxt
                else:
                    if cur_sec["heading"] or cur_sec["paragraphs"] or cur_sec["bullets"] or cur_sec.get("table"):
                        sections.append(cur_sec)
                    cur_sec = {"heading": htxt, "level": lvl, "paragraphs": [], "bullets": []}
                i += 1
                continue

        # Markdown pipe table block
        if "|" in stripped and i + 1 < len(lines) and re.match(r"^\s*\|?[\s:\-|]+\|[\s:\-|]*$", lines[i + 1]):
            hdrs = [c.strip() for c in stripped.strip("|").split("|")]
            i += 2
            tbl_rows = []
            while i < len(lines) and "|" in lines[i]:
                tbl_rows.append([c.strip() for c in lines[i].strip().strip("|").split("|")])
                i += 1
            cur_sec["table"] = {"headers": hdrs, "rows": tbl_rows}
            sections.append(cur_sec)
            cur_sec = {"heading": "", "level": 2, "paragraphs": [], "bullets": []}
            continue

        if re.match(r"^[-*+]\s+(.+)$", stripped):
            cur_sec["bullets"].append(re.sub(r"^[-*+]\s+", "", stripped))
        elif stripped:
            cur_sec["paragraphs"].append(stripped)
        i += 1

    if cur_sec["heading"] or cur_sec["paragraphs"] or cur_sec["bullets"] or cur_sec.get("table"):
        sections.append(cur_sec)

    create_docx(str(dest), title=title, sections=sections)


def _convert_via_libreoffice(src: Path, target_ext: str, dest: Path) -> bool:
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if not soffice:
        return False
    fmt = target_ext.lstrip(".").lower()
    with tempfile.TemporaryDirectory() as tmpdir:
        kw: dict[str, Any] = {"capture_output": True, "text": True, "timeout": 45, "check": False}
        if sys.platform == "win32":
            kw["creationflags"] = _CREATE_NO_WINDOW
        res = subprocess.run([soffice, "--headless", "--convert-to", fmt, "--outdir", tmpdir, str(src)], **kw)
        out_cand = Path(tmpdir) / f"{src.stem}.{fmt}"
        if res.returncode == 0 and out_cand.is_file():
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(out_cand, dest)
            return True
    return False


def convert_file(source_path: str, target_format_or_path: str) -> dict[str, Any]:
    """Convert documents cross-platform (`.md`->`.docx`/`.pdf`, `.docx`/`.pptx`/`.xlsx`->`.pdf`, `.csv`<->`.xlsx`)."""
    src = resolve_user_path(source_path, for_create=False)
    if not src.is_file():
        raise FileNotFoundError(f"Source file not found: {src}")

    raw_tgt = (target_format_or_path or "").strip()
    if not raw_tgt:
        raise ValueError("Target format or output path is required.")

    if "/" in raw_tgt or "\\" in raw_tgt or "." in raw_tgt.lstrip("."):
        dest = resolve_user_path(raw_tgt, for_create=True)
    else:
        ext = raw_tgt if raw_tgt.startswith(".") else f".{raw_tgt}"
        dest = src.with_suffix(ext.lower())

    s_ext = src.suffix.lower()
    d_ext = dest.suffix.lower()
    summary = f"Converted '{src.name}' ({s_ext} -> {d_ext})"

    # CSV <-> XLSX
    if s_ext == ".csv" and d_ext == ".xlsx":
        with open(src, "r", encoding="utf-8", errors="ignore", newline="") as f:
            all_rows = list(csv.reader(f))
        hdrs = all_rows[0] if all_rows else []
        rows = all_rows[1:] if len(all_rows) > 1 else []
        return create_xlsx(str(dest), headers=hdrs, rows=rows)

    if s_ext in (".xlsx", ".xlsm") and d_ext == ".csv":
        import openpyxl
        write_path, bak_id, lock = _prepare_write_target(dest, summary)
        wb = openpyxl.load_workbook(str(src), data_only=True)
        ws = wb.active
        def _save_csv(tmp: Path) -> None:
            with open(tmp, "w", encoding="utf-8", newline="") as f:
                w = csv.writer(f)
                for row in ws.iter_rows(values_only=True):
                    w.writerow(["" if v is None else v for v in row])
        atomic_write_via_temp(write_path, _save_csv)
        return _finalize_write_result(dest, write_path, "converted", summary, bak_id, lock)

    # Markdown / Text -> DOCX
    if s_ext in (".md", ".txt") and d_ext == ".docx":
        if str(dest) != str(src):
            _markdown_to_docx(src, dest)
            return _finalize_write_result(dest, dest, "converted", summary, "", None)

    # PDF -> DOCX (extract text per page into clean sections)
    if s_ext == ".pdf" and d_ext == ".docx":
        txt = _read_pdf_text(src)
        paras = [chunk.strip() for chunk in txt.split("\n\n") if chunk.strip()]
        return create_docx(str(dest), title=src.stem, sections=[{"heading": "Extracted Document", "paragraphs": paras}])

    # Anything -> PDF (LibreOffice headless -> pure Python fallback PDF)
    if d_ext == ".pdf":
        write_path, bak_id, lock = _prepare_write_target(dest, summary)
        used_lo = _convert_via_libreoffice(src, ".pdf", write_path)
        if not used_lo:
            doc_data = read_document(str(src))
            lines = doc_data["content"].splitlines()
            _write_clean_text_pdf(write_path, src.stem, lines)
        return _finalize_write_result(
            dest, write_path, "converted", summary, bak_id, lock,
            extra={"converter": "libreoffice_headless" if used_lo else "python_text_pdf"},
        )

    # Generic LibreOffice headless conversion fallback (e.g., .docx -> .odt/.html/.txt)
    write_path, bak_id, lock = _prepare_write_target(dest, summary)
    if _convert_via_libreoffice(src, d_ext, write_path):
        return _finalize_write_result(dest, write_path, "converted", summary, bak_id, lock, extra={"converter": "libreoffice_headless"})

    raise RuntimeError(f"Unsupported conversion: {s_ext} -> {d_ext} (install LibreOffice `soffice` for extra formats).")


# ── 5. Code, Markdown, Multi-File Synthesis & Safe Folder Organization ────────

def create_project_files(
    base_dir: str,
    files: list[dict[str, str]],
) -> dict[str, Any]:
    """Safely create multi-file code, Markdown, or config projects in `base_dir`."""
    root = resolve_user_path(base_dir, for_create=False).resolve()
    root.mkdir(parents=True, exist_ok=True)
    created_paths: list[str] = []

    for item in (files or []):
        rel = str(item.get("path") or item.get("filename") or "").strip().lstrip("/\\")
        if not rel:
            continue
        dest = (root / rel).resolve()
        if dest != root and root not in dest.parents:
            raise ValueError(f"Unsafe path traversal rejected: {rel}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            create_backup(dest, summary=f"Backup before project scaffold overwrite ({dest.name})")
        else:
            register_created_file_undo(dest, label=f"Created {dest.name}")
        content = str(item.get("content") or "")
        atomic_write_via_temp(dest, lambda tmp, c=content: tmp.write_text(c, encoding="utf-8"))
        created_paths.append(str(dest))

    summary = f"Created {len(created_paths)} file(s) in '{root.name}'"
    if created_paths:
        emit_file_event(FileActionEvent(
            file_path=created_paths[0],
            filename=Path(created_paths[0]).name,
            action_kind="created",
            summary=summary,
        ))
    return {"ok": True, "base_dir": str(root), "files": created_paths, "summary": summary}


def gather_folder_documents(
    folder: str,
    pattern: str = "*",
    max_files: int = 20,
    max_chars_total: int = 36000,
) -> dict[str, Any]:
    """Read and bundle contents from multiple files in a directory for AI synthesis."""
    root = resolve_user_path(folder, for_create=False)
    if not root.is_dir():
        raise NotADirectoryError(f"Folder not found: {root}")

    supported_exts = {".pdf", ".docx", ".pptx", ".xlsx", ".csv", ".md", ".txt", ".json", ".py", ".js", ".ts"}
    docs: list[dict[str, Any]] = []
    remaining = max_chars_total
    per_file_cap = max(1500, max_chars_total // max(1, min(max_files, 8)))

    for p in sorted(root.glob(pattern or "*")):
        if not p.is_file() or p.name.startswith((".", "~$")):
            continue
        if p.suffix.lower() not in supported_exts:
            continue
        if len(docs) >= max_files or remaining <= 200:
            break
        try:
            res = read_document(str(p), max_chars=min(per_file_cap, remaining))
            txt = res.get("content") or ""
            remaining -= len(txt)
            docs.append({"filename": p.name, "path": str(p), "extension": p.suffix.lower(), "content": txt})
        except Exception as exc:
            docs.append({"filename": p.name, "path": str(p), "extension": p.suffix.lower(), "error": str(exc)})

    return {"ok": True, "folder": str(root), "file_count": len(docs), "documents": docs}


_CATEGORY_MAP = {
    "Documents": {".pdf", ".doc", ".docx", ".odt", ".txt", ".md", ".rtf"},
    "Presentations": {".ppt", ".pptx", ".odp", ".key"},
    "Spreadsheets": {".xls", ".xlsx", ".ods", ".csv", ".tsv"},
    "Images": {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp"},
    "Audio": {".mp3", ".wav", ".flac", ".ogg", ".m4a"},
    "Video": {".mp4", ".mkv", ".mov", ".avi", ".webm"},
    "Code": {".py", ".js", ".ts", ".tsx", ".jsx", ".rs", ".go", ".cpp", ".c", ".h", ".java", ".sh", ".json", ".yaml", ".yml"},
    "Archives": {".zip", ".tar", ".gz", ".7z", ".rar", ".zst"},
}


def _category_for_ext(ext: str) -> str:
    low = ext.lower()
    for cat, exts in _CATEGORY_MAP.items():
        if low in exts:
            return cat
    return "Other"


def plan_organize_files(
    folder: str,
    mode: str = "by_type",
    custom_operations: Optional[list[dict[str, str]]] = None,
) -> dict[str, Any]:
    """Compute a non-destructive dry-run diff plan for organizing or renaming files."""
    root = resolve_user_path(folder, for_create=False).resolve()
    if not root.is_dir():
        raise NotADirectoryError(f"Folder not found: {root}")

    planned: list[dict[str, str]] = []
    if custom_operations:
        for op in custom_operations:
            src_raw = str(op.get("src") or op.get("source") or "").strip()
            dst_raw = str(op.get("dst") or op.get("destination") or "").strip()
            if not src_raw or not dst_raw:
                continue
            src = Path(src_raw) if Path(src_raw).is_absolute() else (root / src_raw)
            dst = Path(dst_raw) if Path(dst_raw).is_absolute() else (root / dst_raw)
            src = src.resolve()
            dst = dst.resolve()
            if src.is_file() and src != dst:
                planned.append({"src": str(src), "dst": str(dst), "label": f"{src.name}  ->  {dst.relative_to(root) if root in dst.parents else dst}"})
    else:
        norm_mode = (mode or "by_type").strip().lower()
        for item in sorted(root.iterdir()):
            if not item.is_file() or item.name.startswith((".", "~$")):
                continue
            if norm_mode == "by_date":
                dt = datetime.fromtimestamp(item.stat().st_mtime).strftime("%Y-%m")
                bucket = dt
            else:
                bucket = _category_for_ext(item.suffix)
            dest = (root / bucket / item.name).resolve()
            if dest != item.resolve():
                planned.append({"src": str(item.resolve()), "dst": str(dest), "label": f"{item.name}  ->  {bucket}/{item.name}"})

    diff_lines = [f"- {m['label']}" for m in planned[:35]]
    if len(planned) > 35:
        diff_lines.append(f"... and {len(planned) - 35} more file(s)")
    preview = "\n".join(diff_lines) if diff_lines else "No files need moving or renaming."
    return {
        "ok": True,
        "folder": str(root),
        "mode": mode,
        "count": len(planned),
        "moves": planned,
        "preview": preview,
    }


def apply_organize_plan(plan: dict[str, Any]) -> dict[str, Any]:
    """Execute a pre-computed organize plan with collision handling + full Undo registration."""
    moves = list(plan.get("moves") or [])
    executed: list[tuple[Path, Path]] = []
    for mv in moves:
        src = Path(mv["src"])
        dst = Path(mv["dst"])
        if not src.exists():
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        final_dst = dst
        idx = 2
        while final_dst.exists():
            final_dst = dst.with_name(f"{dst.stem}_{idx}{dst.suffix}")
            idx += 1
        shutil.move(str(src), str(final_dst))
        executed.append((src, final_dst))

    if executed:
        def _undo_moves() -> str:
            reverted = 0
            for orig_s, moved_d in reversed(executed):
                if moved_d.exists() and not orig_s.exists():
                    orig_s.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(moved_d), str(orig_s))
                    reverted += 1
            return f"Moved {reverted} file(s) back to original locations."

        push_undo(f"Organize {len(executed)} file(s) in {Path(plan['folder']).name}", _undo_moves)
        emit_file_event(FileActionEvent(
            file_path=str(plan["folder"]),
            filename=Path(plan["folder"]).name,
            action_kind="organized",
            summary=f"Organized {len(executed)} file(s) ({plan.get('mode', 'by_type')})",
        ))

    return {
        "ok": True,
        "moved_count": len(executed),
        "folder": str(plan.get("folder") or ""),
        "summary": f"Organized {len(executed)} file(s).",
    }
