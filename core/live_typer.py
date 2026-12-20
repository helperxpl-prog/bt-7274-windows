"""
core/live_typer.py — Character-by-Character Live Typing Engine (Zero Clipboard).

Never touches the user's clipboard. Types commands one character at a time at
human-readable speed (default 20–35ms/char) via native OS keystroke injection,
checking the global/HUD Emergency Kill Switch before every single character and
handling safe Enter holds (never auto-pressing Enter on Tier 3 commands).
"""
from __future__ import annotations

import logging
import random
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

from core.kill_switch import KillSwitch, get_kill_switch
from core.platform import get_platform_adapter

log = logging.getLogger("bt7274.live_typer")

# Process-wide typing mutex so two LiveTyper instances (e.g. terminal_agent and
# cross_app_bridge) can never interleave key-down/key-up events.
_GLOBAL_TYPING_LOCK = threading.Lock()


@dataclass
class LiveTypeResult:
    ok: bool
    status: str            # completed | awaiting_enter | aborted | fallback_hud | error
    command: str
    chars_typed: int = 0
    total_chars: int = 0
    enter_sent: bool = False
    message: str = ""
    setup_hint: str = ""


class LiveTyper:
    """Sequential per-character keyboard injector with kill-switch abort & Enter safety."""

    def __init__(
        self,
        kill_switch: Optional[KillSwitch] = None,
        min_delay_ms: Optional[int] = None,
        max_delay_ms: Optional[int] = None,
    ) -> None:
        self._ks = kill_switch or get_kill_switch()
        self._min_ms = min_delay_ms
        self._max_ms = max_delay_ms
        self._manual_enter_ev = threading.Event()
        self._cancel_enter_ev = threading.Event()

    def _delay_bounds_ms(self) -> tuple[int, int]:
        if self._min_ms is not None and self._max_ms is not None:
            lo = max(1, int(self._min_ms))
            hi = max(lo, int(self._max_ms))
            return lo, hi
        try:
            from memory.config_manager import get_terminal_config
            cfg = get_terminal_config()
            lo = int(cfg.get("char_delay_min_ms", 15))
            hi = max(lo, int(cfg.get("char_delay_max_ms", 25)))
            return lo, hi
        except Exception:
            return 15, 25

    def approve_enter_now(self, focus_terminal: bool = True, preferred_terminal: str = "") -> bool:
        """Called when the user clicks 'Approve / Enter' on the HUD (refocuses terminal first)."""
        self._manual_enter_ev.set()
        adapter = get_platform_adapter()
        with _GLOBAL_TYPING_LOCK:
            if focus_terminal:
                try:
                    adapter.focus_terminal(target_title="", preferred=preferred_terminal)
                    time.sleep(0.14)
                except Exception:
                    pass
            res = adapter.type_char("\n")
        return bool(res.ok)

    def cancel_pending_enter(self) -> None:
        self._cancel_enter_ev.set()

    def _stream_characters(
        self,
        text: str,
        *,
        lo_ms: int,
        hi_ms: int,
        on_progress: Optional[Callable[[int, int, str], None]] = None,
        on_phase: Optional[Callable[[str, dict], None]] = None,
    ) -> LiveTypeResult:
        """Shared zero-clipboard character-by-character streamer checked against KillSwitch."""
        adapter = get_platform_adapter()
        diag = adapter.get_typing_diagnostics() if hasattr(adapter, "get_typing_diagnostics") else {"ready": True}
        if not diag.get("ready", False):
            return LiveTypeResult(
                ok=False,
                status="fallback_hud",
                command=text,
                chars_typed=0,
                total_chars=len(text),
                enter_sent=False,
                message=str(diag.get("message") or "Live character typing backend is unavailable."),
                setup_hint=str(diag.get("setup_hint") or ""),
            )

        total = len(text)
        typed_buf: list[str] = []
        if on_phase:
            try:
                on_phase("TYPING", {"total": total, "typed": 0})
            except Exception:
                pass

        with _GLOBAL_TYPING_LOCK:
            try:
                for idx, ch in enumerate(text):
                    if self._ks.is_triggered():
                        adapter.release_modifiers()
                        reason = self._ks.last_reason or ""
                        msg = (
                            "Typing stopped (Esc x2)"
                            if "esc" in reason.lower()
                            else f"Execution aborted by Pilot after {idx}/{total} characters."
                        )
                        return LiveTypeResult(
                            ok=False,
                            status="aborted",
                            command=text,
                            chars_typed=idx,
                            total_chars=total,
                            enter_sent=False,
                            message=msg,
                        )

                    res = adapter.type_char(ch)
                    if not res.ok:
                        adapter.release_modifiers()
                        new_diag = adapter.get_typing_diagnostics() if hasattr(adapter, "get_typing_diagnostics") else {}
                        return LiveTypeResult(
                            ok=False,
                            status="fallback_hud",
                            command=text,
                            chars_typed=idx,
                            total_chars=total,
                            enter_sent=False,
                            message=res.message or "Keystroke injection blocked mid-stream.",
                            setup_hint=str(new_diag.get("setup_hint") or diag.get("setup_hint") or ""),
                        )

                    typed_buf.append(ch)
                    if on_progress:
                        try:
                            on_progress(idx + 1, total, "".join(typed_buf))
                        except Exception:
                            pass

                    if idx < total - 1:
                        delay_s = random.uniform(lo_ms, hi_ms) / 1000.0
                        if self._ks.wait_abortable(delay_s):
                            adapter.release_modifiers()
                            reason = self._ks.last_reason or ""
                            msg = (
                                "Typing stopped (Esc x2)"
                                if "esc" in reason.lower()
                                else f"Execution aborted by Pilot after {idx + 1}/{total} characters."
                            )
                            return LiveTypeResult(
                                ok=False,
                                status="aborted",
                                command=text,
                                chars_typed=idx + 1,
                                total_chars=total,
                                enter_sent=False,
                                message=msg,
                            )
            finally:
                # Guarantee no stuck modifiers/keys remain if an exception occurs mid-stream.
                try:
                    adapter.release_modifiers()
                except Exception:
                    pass

        return LiveTypeResult(
            ok=True,
            status="typed",
            command=text,
            chars_typed=total,
            total_chars=total,
            enter_sent=False,
        )

    def type_prose(
        self,
        text: str,
        *,
        press_enter: bool = False,
        allow_execute: bool = False,
        target_is_terminal: bool = False,
        code_safe_indent: bool = False,
        char_delay_ms: Optional[tuple[int, int]] = None,
        on_progress: Optional[Callable[[int, int, str], None]] = None,
        on_phase: Optional[Callable[[str, dict], None]] = None,
    ) -> LiveTypeResult:
        """Live-type multi-line prose/code into editors, terminals, or web apps (zero clipboard).

        Strict No-Auto-Execute Rule:
        - When `allow_execute=False` (the default), trailing ``\\r``/``\\n`` are ALWAYS stripped
          and the final Enter key is NEVER sent.
        - When `target_is_terminal=True` and `allow_execute=False`, embedded newlines are
          collapsed to `` ; `` so partial commands can never silently execute.
        - When `code_safe_indent=True`, leading indentation that an auto-indenting IDE would
          already insert after Enter is trimmed so multi-line code is not double-indented.
        """
        clean = (text or "").replace("\r\n", "\n").replace("\r", "\n")
        if not allow_execute:
            clean = clean.rstrip("\r\n")
            if target_is_terminal and "\n" in clean:
                lines = [ln.strip() for ln in clean.split("\n") if ln.strip()]
                clean = " ; ".join(lines)
        if not clean:
            return LiveTypeResult(ok=False, status="error", command="", message="Empty text.")

        if code_safe_indent and "\n" in clean and not target_is_terminal:
            out_lines: list[str] = []
            prev_indent = ""
            for i, ln in enumerate(clean.split("\n")):
                if i == 0:
                    out_lines.append(ln)
                    prev_indent = ln[: len(ln) - len(ln.lstrip(" \t"))] if ln.strip() else prev_indent
                    continue
                cur_indent = ln[: len(ln) - len(ln.lstrip(" \t"))]
                if ln.strip():
                    # Editor carries over prev_indent after Enter; only type extra indent delta
                    if prev_indent and cur_indent.startswith(prev_indent):
                        out_lines.append(ln[len(prev_indent):])
                    else:
                        out_lines.append(ln)
                    prev_indent = cur_indent
                else:
                    out_lines.append("")
            clean = "\n".join(out_lines)

        lo, hi = char_delay_ms if char_delay_ms else self._delay_bounds_ms()
        res = self._stream_characters(
            clean, lo_ms=max(1, int(lo)), hi_ms=max(int(lo), int(hi)),
            on_progress=on_progress, on_phase=on_phase,
        )
        if not res.ok:
            return res
        enter_sent = False
        if allow_execute and press_enter and not self._ks.is_triggered():
            ent = get_platform_adapter().type_char("\n")
            enter_sent = bool(ent.ok)
        res.status = "completed"
        res.enter_sent = enter_sent
        res.message = f"Typed {res.total_chars} characters directly into active app."
        return res

    def type_command(
        self,
        command: str,
        *,
        risk_tier: int = 2,
        enter_mode: Optional[str] = None,
        countdown_seconds: Optional[float] = None,
        on_progress: Optional[Callable[[int, int, str], None]] = None,
        on_phase: Optional[Callable[[str, dict], None]] = None,
    ) -> LiveTypeResult:
        """Type a command cleanly character-by-character without pressing clipboard.

        - Tier 3 (`risk_tier >= 3`): NEVER auto-presses Enter; always returns `awaiting_enter`.
        - Tier 2 (`risk_tier <= 2`): obeys `enter_mode` ('hold' default OR 'countdown').
        - Checks `kill_switch` before every character and during every inter-key delay.
        """
        # Strip trailing newlines so we NEVER execute accidentally mid-string
        clean_cmd = (command or "").replace("\r\n", "\n").strip("\r\n").strip()
        if not clean_cmd:
            return LiveTypeResult(ok=False, status="error", command="", message="Empty command.")

        # Multi-line commands are collapsed or rejected for Tier 3 safety; never emit unguarded raw '\n'
        if "\n" in clean_cmd and risk_tier >= 3:
            return LiveTypeResult(
                ok=False,
                status="fallback_hud",
                command=clean_cmd,
                message="Multi-line Tier 3 privileged script requires manual HUD review instead of live multi-line typing.",
            )
        clean_cmd = clean_cmd.replace("\n", " ; ")

        self._manual_enter_ev.clear()
        self._cancel_enter_ev.clear()

        lo_ms, hi_ms = self._delay_bounds_ms()
        adapter = get_platform_adapter()
        stream_res = self._stream_characters(
            clean_cmd, lo_ms=lo_ms, hi_ms=hi_ms,
            on_progress=on_progress, on_phase=on_phase,
        )
        if not stream_res.ok:
            return stream_res
        total = stream_res.total_chars

        # Safe Enter policy
        resolved_mode = enter_mode
        resolved_cd = countdown_seconds
        if resolved_mode is None or resolved_cd is None:
            try:
                from memory.config_manager import get_terminal_config
                cfg = get_terminal_config()
                if resolved_mode is None:
                    resolved_mode = str(cfg.get("tier2_enter_mode", "hold"))
                if resolved_cd is None:
                    resolved_cd = float(cfg.get("countdown_seconds", 2.0))
            except Exception:
                resolved_mode = resolved_mode or "hold"
                resolved_cd = resolved_cd if resolved_cd is not None else 2.0

        # Tier 3 MUST NEVER auto-press Enter
        if risk_tier >= 3 or resolved_mode != "countdown":
            if on_phase:
                try:
                    on_phase("AWAITING ENTER", {"tier": risk_tier, "countdown": 0.0})
                except Exception:
                    pass
            return LiveTypeResult(
                ok=True,
                status="awaiting_enter",
                command=clean_cmd,
                chars_typed=total,
                total_chars=total,
                enter_sent=False,
                message=(
                    "Privileged command typed and held at prompt — inspect and press Enter manually."
                    if risk_tier >= 3
                    else "Command typed and held before Enter — press Enter or click Approve to run."
                ),
            )

        # Tier 1/2 Countdown mode (cancelable via KillSwitch or cancel_enter_ev)
        remaining = max(0.5, float(resolved_cd))
        step = 0.1
        while remaining > 0.0:
            if self._ks.is_triggered():
                adapter.release_modifiers()
                return LiveTypeResult(
                    ok=False,
                    status="aborted",
                    command=clean_cmd,
                    chars_typed=total,
                    total_chars=total,
                    enter_sent=False,
                    message="Execution aborted by Pilot during Enter countdown.",
                )
            if self._cancel_enter_ev.is_set():
                return LiveTypeResult(
                    ok=True,
                    status="awaiting_enter",
                    command=clean_cmd,
                    chars_typed=total,
                    total_chars=total,
                    enter_sent=False,
                    message="Auto-Enter countdown canceled; command remains in terminal for manual Enter.",
                )
            if self._manual_enter_ev.is_set():
                return LiveTypeResult(
                    ok=True,
                    status="completed",
                    command=clean_cmd,
                    chars_typed=total,
                    total_chars=total,
                    enter_sent=True,
                    message="Command approved and executed.",
                )
            if on_phase:
                try:
                    on_phase("AWAITING ENTER", {"tier": risk_tier, "countdown": round(remaining, 1)})
                except Exception:
                    pass
            tick = min(step, remaining)
            if self._ks.wait_abortable(tick):
                adapter.release_modifiers()
                return LiveTypeResult(
                    ok=False,
                    status="aborted",
                    command=clean_cmd,
                    chars_typed=total,
                    total_chars=total,
                    enter_sent=False,
                    message="Execution aborted by Pilot during Enter countdown.",
                )
            remaining -= tick

        # Final check before Enter key
        if self._ks.is_triggered():
            adapter.release_modifiers()
            return LiveTypeResult(
                ok=False,
                status="aborted",
                command=clean_cmd,
                chars_typed=total,
                total_chars=total,
                enter_sent=False,
                message="Execution aborted by Pilot right before Enter.",
            )

        ent = adapter.type_char("\n")
        return LiveTypeResult(
            ok=bool(ent.ok),
            status="completed" if ent.ok else "awaiting_enter",
            command=clean_cmd,
            chars_typed=total,
            total_chars=total,
            enter_sent=bool(ent.ok),
            message="Typed and executed command." if ent.ok else "Typed command, but Enter injection failed; press Enter manually.",
        )
