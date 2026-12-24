"""
core/qol/clipboard_copilot.py — One-shot Clipboard Copilot for BT-7274.

Supports:
  - Configurable global hotkey on Windows (Win32) & Linux X11 via existing GlobalHotkeyManager
  - Honest KDE Plasma Wayland fallback exposing `--copilot-trigger` CLI hint (never fails silently)
  - Content classification (`traceback`, `code`, `command`, `plain_text`)
  - 12,000-character truncation guard with explicit notice
  - Non-blocking worker-thread Gemini 3 Flash call via BT-7274's `AIRouter`
"""
from __future__ import annotations

import logging
import re
import sys
import threading
from dataclasses import dataclass
from typing import Callable, Optional

from core.ai_router import AIRouter
from core.hotkey import GlobalHotkeyManager
from core.platform_adapter import get_session_type, read_clipboard_text, send_notification

log = logging.getLogger("bt7274.qol.clipboard_copilot")

DEFAULT_COPILOT_HOTKEY = "Ctrl+Shift+B"
MAX_CLIPBOARD_CHARS = 12_000

_TRACEBACK_RE = re.compile(
    r"(Traceback \(most recent call last\):|\b[A-Za-z]+(?:Error|Exception):\s+.+|at\s+\S+\(.+:\d+:\d+\)|"
    r"error:\s+.+|panic:|Segmentation fault)",
    re.IGNORECASE,
)
_COMMAND_RE = re.compile(
    r"^\s*(?:sudo|pacman|yay|paru|apt|dnf|winget|pip|pip3|python|python3|git|docker|systemctl|nvidia-smi|arduino-cli|npm|cargo|ls|cd)\b",
    re.IGNORECASE | re.MULTILINE,
)
_CODE_RE = re.compile(
    r"(^\s*(?:def |class |import |from |function |const |let |var |#include|public |private |void |int |async )|=>|\{\s*$|;\s*$)",
    re.MULTILINE,
)


@dataclass
class CopilotResult:
    ok: bool
    kind: str
    truncated: bool
    response: str
    error: str = ""
    char_count: int = 0


def wayland_shortcut_hint() -> str:
    py_exe = sys.executable or "python"
    return (
        "Wayland restricts background global hotkey grabs. "
        "Bind a custom shortcut once in KDE System Settings -> Shortcuts -> Add Command: "
        f'"{py_exe}" main.py --copilot-trigger'
    )


def classify_clipboard(text: str) -> str:
    """Classify copied text into `traceback`, `code`, `command`, or `plain_text`."""
    sample = (text or "").strip()
    if not sample:
        return "plain_text"
    if _TRACEBACK_RE.search(sample):
        return "traceback"
    if _COMMAND_RE.search(sample) and len(sample.splitlines()) <= 5 and "{" not in sample and "def " not in sample:
        return "command"
    if _CODE_RE.search(sample):
        return "code"
    return "plain_text"


def truncate_clipboard(text: str, max_chars: int = MAX_CLIPBOARD_CHARS) -> tuple[str, bool]:
    raw = text or ""
    if len(raw) <= max_chars:
        return raw, False
    notice = f"\n\n[...truncated {len(raw) - max_chars} chars beyond {max_chars} limit...]"
    return raw[:max_chars] + notice, True


def _default_ai_analyze(kind: str, content: str) -> str:
    """Single-shot Gemini 3 Flash analysis via BT-7274's AIRouter."""
    router = AIRouter()
    system_prompt = (
        "You are BT-7274's Clipboard Copilot. Be concise and technical. "
        "Return: (1) Root-cause or summary, (2) Fixed snippet (if applicable), "
        "(3) Brief explanation. Avoid filler and never duplicate characters."
    )
    user_prompt = f"Content type: {kind}\n\n---\n{content}\n---"
    chunks: list[str] = []
    err = ""
    for ev in router.stream_chat(
        messages=[{"role": "user", "content": user_prompt}],
        system_prompt=system_prompt,
        max_tokens=1024,
        timeout=45.0,
    ):
        if ev.type == "delta" and ev.text:
            chunks.append(ev.text)
        elif ev.type == "done" and ev.content and not chunks:
            chunks.append(ev.content)
        elif ev.type == "error":
            err = ev.error
    if err and not chunks:
        raise RuntimeError(err)
    return "".join(chunks).strip()


class ClipboardCopilot:
    """Background-threaded Clipboard Copilot with cross-platform hotkey & Wayland IPC fallback."""

    def __init__(
        self,
        *,
        hotkey: str = DEFAULT_COPILOT_HOTKEY,
        on_result: Optional[Callable[[CopilotResult], None]] = None,
        ai_fn: Optional[Callable[[str, str], str]] = None,
        clipboard_fn: Optional[Callable[[], str]] = None,
        notify_fn: Optional[Callable[[str, str], bool]] = None,
        session_type_override: Optional[str] = None,
    ) -> None:
        self.hotkey = hotkey or DEFAULT_COPILOT_HOTKEY
        self._on_result = on_result
        self._ai_fn = ai_fn or _default_ai_analyze
        self._clipboard_fn = clipboard_fn or read_clipboard_text
        self._notify_fn = notify_fn or (lambda title, msg: send_notification(title, msg))
        self._session_override = session_type_override
        self._hotkey_mgr: Optional[GlobalHotkeyManager] = None
        self._wayland_hint_logged = False
        self._lock = threading.Lock()
        self._busy = False

    def start(self) -> tuple[str, str]:
        """Register hotkey on Windows/X11, or emit one-time KDE Wayland setup hint."""
        session = self._session_override or get_session_type()
        if session == "linux-wayland":
            hint = wayland_shortcut_hint()
            if not self._wayland_hint_logged:
                log.info("Clipboard Copilot: %s", hint)
                self._wayland_hint_logged = True
            return "wayland_ipc", hint

        mgr = GlobalHotkeyManager(
            on_trigger=self.trigger_async,
            chord=self.hotkey,
            hotkey_id=0xB77C,
        )
        self._hotkey_mgr = mgr
        scope, msg = mgr.start()
        return scope, msg

    def stop(self) -> None:
        if self._hotkey_mgr is not None:
            self._hotkey_mgr.stop()
            self._hotkey_mgr = None

    def analyze_clipboard(self, text_override: Optional[str] = None) -> CopilotResult:
        """Synchronously snapshot, classify, truncate, and analyze clipboard text."""
        raw = text_override if text_override is not None else self._clipboard_fn()
        if not raw or not raw.strip():
            return CopilotResult(
                ok=False,
                kind="plain_text",
                truncated=False,
                response="",
                error="Clipboard is empty.",
                char_count=0,
            )

        clipped, truncated = truncate_clipboard(raw, MAX_CLIPBOARD_CHARS)
        kind = classify_clipboard(clipped)
        try:
            answer = self._ai_fn(kind, clipped)
            result = CopilotResult(
                ok=True,
                kind=kind,
                truncated=truncated,
                response=answer,
                char_count=len(raw),
            )
        except Exception as exc:
            result = CopilotResult(
                ok=False,
                kind=kind,
                truncated=truncated,
                response="",
                error=f"Clipboard Copilot failed: {exc}",
                char_count=len(raw),
            )
        return result

    def trigger_async(self, text_override: Optional[str] = None) -> bool:
        """Run Copilot analysis on a background daemon thread so UI never blocks."""
        with self._lock:
            if self._busy:
                return False
            self._busy = True

        def _worker() -> None:
            try:
                res = self.analyze_clipboard(text_override=text_override)
                if self._on_result is not None:
                    try:
                        self._on_result(res)
                    except Exception:
                        pass
                else:
                    summary = (res.response[:180] if res.ok else res.error) or "Done."
                    self._notify_fn(f"BT-7274 Copilot ({res.kind})", summary)
            finally:
                with self._lock:
                    self._busy = False

        threading.Thread(target=_worker, name="bt-clipboard-copilot", daemon=True).start()
        return True


__all__ = [
    "DEFAULT_COPILOT_HOTKEY",
    "MAX_CLIPBOARD_CHARS",
    "ClipboardCopilot",
    "CopilotResult",
    "classify_clipboard",
    "truncate_clipboard",
    "wayland_shortcut_hint",
]
