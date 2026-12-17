"""
core/cross_app_bridge.py — Cross-App Bridge ("Work With Whatever Is Open").

Detects what application the user is working in (LibreOffice, Microsoft Office,
VS Code/IDEs, Google Docs/Notion/browsers, chat apps), resolves open local file
paths where possible (including optional Windows Office COM hooks and LibreOffice
lock-file awareness), opens/reveals files via OS native handlers, and types live
character-by-character via `LiveTyper` into web apps or active text fields.
"""
from __future__ import annotations

import logging
import os
import re
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Optional

import psutil

from core.kill_switch import get_kill_switch
from core.live_typer import LiveTyper
from core.platform import get_platform_adapter
from core.workspace_engine import resolve_user_path
from core.workspace_safety import LockStatus, check_file_lock
from memory.config_manager import get_workspace_output_dir

log = logging.getLogger("bt7274.cross_app_bridge")

_DOC_EXTS = (".docx", ".pptx", ".xlsx", ".xlsm", ".pdf", ".md", ".txt", ".csv", ".odt", ".ods", ".odp")

_OFFICE_APPS = (
    "libreoffice", "soffice", "swriter", "simpress", "scalc",
    "winword", "microsoft word", "powerpnt", "microsoft powerpoint",
    "excel", "microsoft excel", "onlyoffice", "wps",
)

_BROWSER_APPS = (
    "firefox", "chrome", "google-chrome", "chromium", "brave", "msedge",
    "edge", "zen", "opera", "vivaldi", "safari",
)

_WEB_APP_MARKERS = {
    "google docs": "Google Docs",
    "google slides": "Google Slides",
    "google sheets": "Google Sheets",
    "notion": "Notion",
    "overleaf": "Overleaf",
    "gmail": "Gmail",
    "outlook": "Outlook Web",
    "discord": "Discord",
    "vesktop": "Discord / Vesktop",
    "slack": "Slack",
    "whatsapp": "WhatsApp",
    "docs.google.com": "Google Docs",
}

_EDITOR_APPS = ("code", "vscode", "cursor", "kate", "gedit", "sublime", "zed", "pycharm", "intellij", "nvim", "vim")


@dataclass
class ActiveAppContext:
    title: str = ""
    app_name: str = ""
    pid: int = 0
    category: str = "desktop_app"   # office_local | web_app | editor_ide | desktop_app
    web_app_name: str = ""
    local_file_path: str = ""
    lock_status: Optional[LockStatus] = None
    suggested_strategy: str = "direct_file"  # direct_file | live_typing

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        if self.lock_status is not None:
            d["lock_status"] = asdict(self.lock_status)
        return d


def _windows_com_active_doc_path(app_hint: str) -> str:
    """Optional Windows COM lookup for the active file inside Word / PowerPoint / Excel."""
    if sys.platform != "win32":
        return ""
    low = (app_hint or "").lower()
    try:
        import win32com.client  # type: ignore
    except Exception:
        return ""

    com_targets = []
    if "word" in low or "winword" in low:
        com_targets.append(("Word.Application", lambda app: app.ActiveDocument.FullName))
    elif "powerpoint" in low or "powerpnt" in low:
        com_targets.append(("PowerPoint.Application", lambda app: app.ActivePresentation.FullName))
    elif "excel" in low:
        com_targets.append(("Excel.Application", lambda app: app.ActiveWorkbook.FullName))
    else:
        com_targets = [
            ("Word.Application", lambda app: app.ActiveDocument.FullName),
            ("PowerPoint.Application", lambda app: app.ActivePresentation.FullName),
            ("Excel.Application", lambda app: app.ActiveWorkbook.FullName),
        ]

    for prog_id, getter in com_targets:
        try:
            inst = win32com.client.GetActiveObject(prog_id)
            if inst is not None:
                full = str(getter(inst) or "").strip()
                if full and Path(full).exists():
                    return str(Path(full).resolve())
        except Exception:
            continue
    return ""


def _search_roots() -> list[Path]:
    roots = [
        Path.cwd(),
        get_workspace_output_dir(),
        Path.home() / "Documents",
        Path.home() / "Desktop",
        Path.home() / "Downloads",
    ]
    uniq: list[Path] = []
    for r in roots:
        try:
            rp = r.expanduser().resolve()
            if rp.is_dir() and rp not in uniq:
                uniq.append(rp)
        except Exception:
            pass
    return uniq


def _resolve_local_file_from_process_or_title(title: str, app_name: str, pid: int) -> str:
    """Resolve active document path via COM, process open FDs, LibreOffice locks, or title matching."""
    com_path = _windows_com_active_doc_path(f"{app_name} {title}")
    if com_path:
        return com_path

    # 1. Process open_files() lookup
    if pid > 0:
        try:
            proc = psutil.Process(pid)
            for f in proc.open_files():
                p = Path(f.path)
                if p.suffix.lower() in _DOC_EXTS and not p.name.startswith(("~", ".~lock.")):
                    if p.is_file():
                        return str(p.resolve())
        except Exception:
            pass

    # 2. Filename extraction from window title (e.g. "report.docx — LibreOffice Writer")
    clean_title = (title or "").strip()
    m = re.search(
        r"([^\s/\\:*?\"<>|][^/\\:*?\"<>|]*\.(?:docx|pptx|xlsx|xlsm|pdf|md|txt|csv|odt|ods|odp))",
        clean_title,
        re.I,
    )
    candidate_names: list[str] = []
    if m:
        candidate_names.append(m.group(1).strip())
    # Also check stem before separator like "MyDeck — LibreOffice Impress"
    head_stem = re.split(r"\s[-—|•]\s", clean_title)[0].strip()
    if head_stem and len(head_stem) <= 120:
        candidate_names.append(head_stem)

    for root in _search_roots():
        # Check LibreOffice lock files first (gives exact open filename!)
        try:
            for lf in root.glob(".~lock.*#"):
                fname = lf.name[len(".~lock."):-1]
                cand = root / fname
                if cand.is_file() and (not candidate_names or any(c.lower() in fname.lower() for c in candidate_names)):
                    return str(cand.resolve())
        except Exception:
            pass

        for cname in candidate_names:
            direct = root / cname
            if direct.is_file():
                return str(direct.resolve())
            for ext in _DOC_EXTS:
                if not cname.lower().endswith(ext):
                    with_ext = root / f"{cname}{ext}"
                    if with_ext.is_file():
                        return str(with_ext.resolve())

    return ""


def inspect_active_app() -> ActiveAppContext:
    """Detect what desktop or web app the user has active (ignoring BT-7274 itself if focused)."""
    adapter = get_platform_adapter()
    title = ""
    app_name = ""
    pid = 0

    try:
        win = adapter.get_active_window()
        title = win.title or ""
        app_name = win.app_name or win.class_name or ""
        pid = int(win.pid or 0)
    except Exception:
        pass

    # If BT-7274 currently has focus, pull cached last external window from context_router
    hay_self = f"{title} {app_name}".lower()
    if not hay_self.strip() or "bt-7274" in hay_self:
        try:
            from core.context_router import get_last_external_context
            ext_ctx = get_last_external_context()
            if isinstance(ext_ctx, dict) and (ext_ctx.get("title") or ext_ctx.get("app_name")):
                title = str(ext_ctx.get("title") or "")
                app_name = str(ext_ctx.get("app_name") or "")
                pid = int(ext_ctx.get("pid") or 0)
        except Exception:
            pass

    hay = f"{app_name} {title}".lower()

    web_name = ""
    for marker, label in _WEB_APP_MARKERS.items():
        if marker in hay:
            web_name = label
            break

    is_browser = any(b in hay for b in _BROWSER_APPS)
    is_office = any(o in hay for o in _OFFICE_APPS)
    is_editor = any(e in hay for e in _EDITOR_APPS)

    local_path = ""
    lock_st: Optional[LockStatus] = None

    if web_name or is_browser:
        category = "web_app"
        strategy = "live_typing"
    elif is_office:
        category = "office_local"
        local_path = _resolve_local_file_from_process_or_title(title, app_name, pid)
        if local_path:
            lock_st = check_file_lock(local_path)
        strategy = "direct_file"
    elif is_editor:
        category = "editor_ide"
        local_path = _resolve_local_file_from_process_or_title(title, app_name, pid)
        strategy = "direct_file" if local_path else "live_typing"
    else:
        category = "desktop_app"
        strategy = "live_typing"

    return ActiveAppContext(
        title=title,
        app_name=app_name,
        pid=pid,
        category=category,
        web_app_name=web_name,
        local_file_path=local_path,
        lock_status=lock_st,
        suggested_strategy=strategy,
    )


def open_in_default_app(path: str) -> dict[str, Any]:
    p = resolve_user_path(path, for_create=False)
    res = get_platform_adapter().open_file_default(p)
    return {"ok": bool(res.ok), "path": str(p), "message": res.message}


def show_in_folder(path: str) -> dict[str, Any]:
    p = resolve_user_path(path, for_create=False)
    res = get_platform_adapter().reveal_in_folder(p)
    return {"ok": bool(res.ok), "path": str(p), "message": res.message}


def type_into_active_app(
    text: str,
    *,
    target_app: str = "",
    press_enter: bool = False,
    min_delay_ms: int = 8,
    max_delay_ms: int = 18,
) -> dict[str, Any]:
    """Type content character-by-character into active app/web editor via LiveTyper + KillSwitch.

    Never writes to clipboard. If BT-7274 HUD is focused, focuses `target_app` (or last
    external app window) first so text lands in the user's Google Doc / Notion / editor.
    """
    clean = (text or "")
    if not clean.strip():
        return {"ok": False, "status": "error", "message": "No text provided to type."}

    adapter = get_platform_adapter()
    ctx = inspect_active_app()

    # Ensure external target app has focus if BT-7274 is currently foreground
    focus_target = (target_app or "").strip()
    if not focus_target:
        cur = adapter.get_active_window()
        if "bt-7274" in (cur.title or "").lower():
            focus_target = ctx.app_name or ctx.web_app_name or ctx.title
    if focus_target:
        adapter.window_action("focus", focus_target)
        time.sleep(0.18)

    ks = get_kill_switch()
    seq = ks.arm()
    try:
        typer = LiveTyper(kill_switch=ks, min_delay_ms=min_delay_ms, max_delay_ms=max_delay_ms)
        res = typer.type_prose(
            clean,
            press_enter=press_enter,
            char_delay_ms=(min_delay_ms, max_delay_ms),
        )
        return {
            "ok": bool(res.ok),
            "status": res.status,
            "chars_typed": res.chars_typed,
            "total_chars": res.total_chars,
            "target_app": focus_target or ctx.web_app_name or ctx.app_name or "active window",
            "message": res.message,
            "setup_hint": res.setup_hint,
        }
    finally:
        ks.disarm(seq)
