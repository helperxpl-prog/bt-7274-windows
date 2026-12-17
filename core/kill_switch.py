"""
core/kill_switch.py — Global & In-App Instant Emergency Stop for Live Typing & Terminal Agent.

Triggers:
- Rapid double-Esc press (two Escape taps within 0.45s) via background OS listener
  and/or Qt window key hook.
- Configurable emergency kill chord (default: Ctrl+Shift+X).
- Explicit HUD 'ABORT / STOP' button click (`KillSwitch.trigger(...)`).

Abort actions (executed immediately):
1. Set lock-free / event-based abort flag halting LiveTyper mid-character.
2. Release any stuck modifier keys (Shift, Ctrl, Alt, Super/Cmd) via OS adapter.
3. Cancel any pending auto-Enter countdown or active TerminalAgent loop.
4. Notify HUD listeners and log "Execution aborted by Pilot".
"""
from __future__ import annotations

import logging
import os
import platform as std_platform
import threading
import time
from typing import Callable, Optional

log = logging.getLogger("bt7274.kill_switch")

DEFAULT_KILL_HOTKEY = "Ctrl+Shift+X"
DOUBLE_ESC_WINDOW_S = 0.45


class KillSwitch:
    """Thread-safe emergency abort coordinator with independent background listener."""

    def __init__(self, kill_hotkey: str = DEFAULT_KILL_HOTKEY) -> None:
        self._lock = threading.RLock()
        self._abort_ev = threading.Event()
        self._active = False
        self._seq_id = 0
        self._last_reason = ""
        self._last_abort_ts = 0.0
        self._kill_hotkey = (kill_hotkey or DEFAULT_KILL_HOTKEY).strip()
        self._last_esc_tap: float = 0.0

        self._abort_callbacks: list[Callable[[str], None]] = []
        self._log_callbacks: list[Callable[[str], None]] = []

        self._listener_stop = threading.Event()
        self._listener_thread: Optional[threading.Thread] = None
        self._scope = "hud"

    @property
    def kill_hotkey(self) -> str:
        return self._kill_hotkey

    @property
    def scope(self) -> str:
        return self._scope

    @property
    def last_reason(self) -> str:
        return self._last_reason

    def register_abort_callback(self, cb: Callable[[str], None]) -> None:
        with self._lock:
            if cb not in self._abort_callbacks:
                self._abort_callbacks.append(cb)

    def register_log_callback(self, cb: Callable[[str], None]) -> None:
        with self._lock:
            if cb not in self._log_callbacks:
                self._log_callbacks.append(cb)

    def unregister_log_callback(self, cb: Callable[[str], None]) -> None:
        with self._lock:
            if cb in self._log_callbacks:
                self._log_callbacks.remove(cb)

    def _emit_log(self, msg: str) -> None:
        with self._lock:
            cbs = list(self._log_callbacks)
        for cb in cbs:
            try:
                cb(msg)
            except Exception:
                pass

    def arm(self) -> int:
        """Clear abort state for a fresh typing/agent run and return new run sequence ID."""
        with self._lock:
            self._abort_ev.clear()
            self._active = True
            self._last_reason = ""
            self._seq_id += 1
            return self._seq_id

    def disarm(self, seq_id: Optional[int] = None) -> None:
        with self._lock:
            if seq_id is None or seq_id == self._seq_id:
                self._active = False

    def reset(self) -> None:
        """Clear triggered flag cleanly between runs."""
        with self._lock:
            self._abort_ev.clear()
            self._last_reason = ""

    def is_triggered(self) -> bool:
        return self._abort_ev.is_set()

    def is_active(self) -> bool:
        with self._lock:
            return self._active

    def wait_abortable(self, seconds: float) -> bool:
        """Sleep up to `seconds`, waking immediately on abort. Returns True if aborted."""
        if seconds <= 0:
            return self._abort_ev.is_set()
        return self._abort_ev.wait(timeout=seconds)

    def notify_escape_press(self) -> bool:
        """Called on Escape key press from Qt window or global listener.

        Returns True if rapid double-Esc triggered an immediate abort.
        """
        now = time.monotonic()
        with self._lock:
            delta = now - self._last_esc_tap
            self._last_esc_tap = now
        if 0.02 <= delta <= DOUBLE_ESC_WINDOW_S:
            # Reset tap timer so a 3rd Esc starts a fresh window rather than double-firing
            with self._lock:
                self._last_esc_tap = 0.0
            self.trigger("Double-Esc emergency stop")
            return True
        return False

    def trigger(self, reason: str = "Pilot stop button") -> None:
        """Immediately halt live typing/agent loops, release modifiers, and log abort."""
        clean_reason = (reason or "Emergency stop").strip()
        with self._lock:
            already = self._abort_ev.is_set() and (time.monotonic() - self._last_abort_ts < 0.25)
            self._abort_ev.set()
            self._active = False
            self._last_reason = clean_reason
            self._last_abort_ts = time.monotonic()
            cbs = list(self._abort_callbacks)

        # Immediately release any held modifier keys natively
        try:
            from core.platform import get_platform_adapter
            get_platform_adapter().release_modifiers()
        except Exception as exc:
            log.debug("Modifier release skipped: %s", exc)

        for cb in cbs:
            try:
                cb(clean_reason)
            except Exception as exc:
                log.debug("Abort callback error: %s", exc)

        if not already:
            self._emit_log(f"Execution aborted by Pilot ({clean_reason}).")

    def update_hotkey(self, new_chord: str) -> str:
        self._kill_hotkey = (new_chord or DEFAULT_KILL_HOTKEY).strip()
        if self._listener_thread and self._listener_thread.is_alive():
            self.stop_listener()
            return self.start_listener()
        return self._scope

    # ── Independent Listener Thread ───────────────────────────────────────────

    def start_listener(self) -> str:
        """Start daemon thread listening for double-Esc and global kill chord."""
        self.stop_listener()
        self._listener_stop.clear()
        sys_name = std_platform.system().lower()

        if sys_name == "windows":
            self._scope = "global_win32"
            t = threading.Thread(target=self._win32_loop, name="bt-killswitch-win", daemon=True)
            self._listener_thread = t
            t.start()
            return self._scope

        if sys_name == "linux" and os.environ.get("DISPLAY"):
            try:
                import Xlib  # noqa: F401
                is_wl = (
                    os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland"
                    or bool(os.environ.get("WAYLAND_DISPLAY"))
                )
                self._scope = "xwayland_plus_hud" if is_wl else "global_x11"
                t = threading.Thread(target=self._x11_loop, name="bt-killswitch-x11", daemon=True)
                self._listener_thread = t
                t.start()
                return self._scope
            except Exception:
                pass

        if sys_name == "darwin":
            self._scope = "hud_plus_quartz"
            t = threading.Thread(target=self._darwin_loop, name="bt-killswitch-mac", daemon=True)
            self._listener_thread = t
            t.start()
            return self._scope

        self._scope = "hud_only"
        return self._scope

    def stop_listener(self) -> None:
        self._listener_stop.set()
        t, self._listener_thread = self._listener_thread, None
        if t is not None and t.is_alive() and t != threading.current_thread():
            t.join(timeout=1.0)

    def _win32_loop(self) -> None:
        try:
            import ctypes
            user32 = ctypes.windll.user32  # type: ignore[attr-defined]
            from core.hotkey import _WIN_VKS, parse_hotkey_chord
        except Exception:
            return

        vk_esc = 0x1B
        mods, key = parse_hotkey_chord(self._kill_hotkey)
        mod_vks = {
            "ctrl": 0x11,
            "alt": 0x12,
            "shift": 0x10,
            "meta": 0x5B,
        }
        chord_vks = [mod_vks[m] for m in mods if m in mod_vks]
        key_vk = _WIN_VKS.get(key)
        if key_vk is not None:
            chord_vks.append(key_vk)

        prev_esc = False
        prev_chord = False
        while not self._listener_stop.is_set():
            try:
                esc_down = bool(user32.GetAsyncKeyState(vk_esc) & 0x8000)
                if esc_down and not prev_esc:
                    self.notify_escape_press()
                prev_esc = esc_down

                if chord_vks:
                    chord_down = all(bool(user32.GetAsyncKeyState(vk) & 0x8000) for vk in chord_vks)
                    if chord_down and not prev_chord:
                        self.trigger(f"Kill hotkey {self._kill_hotkey}")
                    prev_chord = chord_down
            except Exception:
                pass
            self._listener_stop.wait(0.025)

    def _x11_loop(self) -> None:
        try:
            from Xlib import XK, display as xdisplay  # type: ignore
            from core.hotkey import parse_hotkey_chord
        except Exception:
            return

        dpy = None
        try:
            dpy = xdisplay.Display()
            esc_kc = dpy.keysym_to_keycode(XK.string_to_keysym("Escape"))

            mods, key = parse_hotkey_chord(self._kill_hotkey)
            mod_kc_pairs: list[tuple[int, int]] = []
            for m in mods:
                if m == "ctrl":
                    mod_kc_pairs.append((dpy.keysym_to_keycode(XK.string_to_keysym("Control_L")), dpy.keysym_to_keycode(XK.string_to_keysym("Control_R"))))
                elif m == "shift":
                    mod_kc_pairs.append((dpy.keysym_to_keycode(XK.string_to_keysym("Shift_L")), dpy.keysym_to_keycode(XK.string_to_keysym("Shift_R"))))
                elif m == "alt":
                    mod_kc_pairs.append((dpy.keysym_to_keycode(XK.string_to_keysym("Alt_L")), dpy.keysym_to_keycode(XK.string_to_keysym("Alt_R"))))
                elif m == "meta":
                    mod_kc_pairs.append((dpy.keysym_to_keycode(XK.string_to_keysym("Super_L")), dpy.keysym_to_keycode(XK.string_to_keysym("Super_R"))))
            ks_name = key.upper() if key.startswith("f") else key
            main_kc = dpy.keysym_to_keycode(XK.string_to_keysym(ks_name)) if ks_name else 0

            def _pressed(km, kc: int) -> bool:
                if not kc or kc // 8 >= len(km):
                    return False
                return bool(km[kc // 8] & (1 << (kc % 8)))

            prev_esc = False
            prev_chord = False
            while not self._listener_stop.is_set():
                km = dpy.query_keymap()
                esc_down = _pressed(km, esc_kc)
                if esc_down and not prev_esc:
                    self.notify_escape_press()
                prev_esc = esc_down

                if main_kc and mod_kc_pairs:
                    chord_down = _pressed(km, main_kc) and all(_pressed(km, a) or _pressed(km, b) for a, b in mod_kc_pairs)
                    if chord_down and not prev_chord:
                        self.trigger(f"Kill hotkey {self._kill_hotkey}")
                    prev_chord = chord_down

                self._listener_stop.wait(0.03)
        except Exception as exc:
            log.debug("X11 kill-switch listener exited: %s", exc)
        finally:
            if dpy is not None:
                try:
                    dpy.close()
                except Exception:
                    pass

    def _darwin_loop(self) -> None:
        try:
            import ctypes
            cg = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
            cg.CGEventSourceKeyState.restype = ctypes.c_bool
            cg.CGEventSourceKeyState.argtypes = [ctypes.c_int32, ctypes.c_uint16]
        except Exception:
            return

        # kCGEventSourceStateCombinedSessionState = 0, Escape = 53
        prev_esc = False
        while not self._listener_stop.is_set():
            try:
                esc_down = bool(cg.CGEventSourceKeyState(0, 53))
                if esc_down and not prev_esc:
                    self.notify_escape_press()
                prev_esc = esc_down
            except Exception:
                pass
            self._listener_stop.wait(0.03)


_KILL_SWITCH_SINGLETON: Optional[KillSwitch] = None


def get_kill_switch() -> KillSwitch:
    global _KILL_SWITCH_SINGLETON
    if _KILL_SWITCH_SINGLETON is None:
        chord = DEFAULT_KILL_HOTKEY
        try:
            from memory.config_manager import get_terminal_config
            chord = get_terminal_config().get("kill_hotkey", DEFAULT_KILL_HOTKEY)
        except Exception:
            pass
        _KILL_SWITCH_SINGLETON = KillSwitch(kill_hotkey=chord)
    return _KILL_SWITCH_SINGLETON
