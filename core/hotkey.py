"""
Push-to-talk — hold a key, speak, release.

Why this exists
---------------
Wake-word is hands-free but it is not always what you want: in a meeting, in a
noisy room, or when you simply do not feel like saying a name out loud, a key
you hold is faster and never mishears. It is also the natural way to use the
assistant while another window has focus.

How it works, and what it costs
-------------------------------
Zero new dependencies, best available mechanism per platform:

* **Windows** — `GetAsyncKeyState` polled from one small thread. This is
  deliberately *not* `RegisterHotKey`, which only reports a press: push-to-talk
  needs the release too, and it needs to work while another application has
  focus. Polling two virtual-key codes 30 times a second is a rounding error of
  CPU and needs no message loop.
* **macOS / Linux** — no portable way to read global key state without pulling
  in a new package or asking for accessibility permissions, so the chord is
  bound as an application shortcut instead: it works whenever the assistant's
  window has focus. `scope` reports which of the two you got, so the UI can say
  so honestly rather than pretending.

The class never raises. If the platform hook cannot be installed it simply
reports `scope == "window"` and the Qt shortcut carries it.
"""

from __future__ import annotations

import platform
import threading
import time
from typing import Callable

_OS = platform.system()

# The default chord. Ctrl+Space is free in most desktop environments and is the
# same finger shape on every keyboard layout, which matters for a worldwide app.
DEFAULT_CHORD = ("ctrl", "space")

# Windows virtual-key codes for the names we accept.
_VK = {
    "ctrl": 0x11, "shift": 0x10, "alt": 0x12,
    "space": 0x20, "f8": 0x77, "f9": 0x78, "f10": 0x79,
    "capslock": 0x14, "insert": 0x2D,
}

# Qt key sequence text for the same chord, used by the windowed fallback.
_QT_NAME = {"ctrl": "Ctrl", "shift": "Shift", "alt": "Alt", "space": "Space",
            "f8": "F8", "f9": "F9", "f10": "F10",
            "capslock": "CapsLock", "insert": "Ins"}

_POLL_HZ = 30.0
# A key has to be down this long before we call it speech. It stops a stray
# brush of the chord from opening the microphone.
_DEBOUNCE_S = 0.06


# ── Global HUD Summon Hotkey (default: Alt+Shift+B) ──────────────────────────
# Alt+Shift+B is a quick 3-key chord unbound by default across Windows 10/11,
# Linux DEs (KDE Plasma/KWin/KRunner, GNOME, Hyprland, Xfce), macOS, browsers, and IDEs.
DEFAULT_GLOBAL_HOTKEY = "Alt+Shift+B"

_WIN_MODS = {
    "alt": 0x0001,
    "ctrl": 0x0002,
    "control": 0x0002,
    "shift": 0x0004,
    "win": 0x0008,
    "super": 0x0008,
    "meta": 0x0008,
}

_WIN_VKS = {
    "space": 0x20,
    "enter": 0x0D,
    "return": 0x0D,
    "tab": 0x09,
    "escape": 0x1B,
    "esc": 0x1B,
    "f1": 0x70, "f2": 0x71, "f3": 0x72, "f4": 0x73,
    "f5": 0x74, "f6": 0x75, "f7": 0x76, "f8": 0x77,
    "f9": 0x78, "f10": 0x79, "f11": 0x7A, "f12": 0x7B,
}
for _c in "abcdefghijklmnopqrstuvwxyz0123456789":
    _WIN_VKS[_c] = ord(_c.upper())


def parse_hotkey_chord(chord_str: str = DEFAULT_GLOBAL_HOTKEY) -> tuple[list[str], str]:
    """Parse a chord like 'Ctrl+Alt+Shift+B' into (modifiers, main_key)."""
    parts = [p.strip().lower() for p in (chord_str or DEFAULT_GLOBAL_HOTKEY).split("+") if p.strip()]
    mods: list[str] = []
    key = "b"
    for p in parts:
        norm = {"control": "ctrl", "super": "meta", "win": "meta", "command": "meta"}.get(p, p)
        if norm in ("alt", "ctrl", "shift", "meta"):
            if norm not in mods:
                mods.append(norm)
        else:
            key = norm
    if not mods:
        mods = ["alt", "shift"]
    return mods, key


def normalize_qt_hotkey(chord_str: str = DEFAULT_GLOBAL_HOTKEY) -> str:
    mods, key = parse_hotkey_chord(chord_str)
    mod_labels = {"alt": "Alt", "ctrl": "Ctrl", "shift": "Shift", "meta": "Meta"}
    key_label = key.upper() if len(key) == 1 or key.startswith("f") else key.title()
    return "+".join([mod_labels[m] for m in mods] + [key_label])


class GlobalHotkeyManager:
    """
    Cross-platform global hotkey manager to summon/toggle the BT-7274 HUD.

    - Windows: native Win32 `RegisterHotKey` message loop on a daemon thread.
    - Linux X11: native `python3-xlib` `XGrabKey` on the root window.
    - Linux Wayland: best-effort XWayland grab + honest `'wayland_fallback'` scope
      so the Qt window shortcut & system tray carry invocation cleanly.
    """

    def __init__(self, on_trigger: Callable[[], None], chord: str = DEFAULT_GLOBAL_HOTKEY):
        self._on_trigger = on_trigger
        self._chord = normalize_qt_hotkey(chord)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._win_tid: int = 0
        self._scope: str = "window"
        self._status_msg: str = "Not started"
        self._last_fire: float = 0.0

    @property
    def chord(self) -> str:
        return self._chord

    @property
    def scope(self) -> str:
        return self._scope

    @property
    def status_message(self) -> str:
        return self._status_msg

    def _fire(self) -> None:
        now = time.monotonic()
        if now - self._last_fire < 0.25:
            return
        self._last_fire = now
        try:
            self._on_trigger()
        except Exception:
            pass

    def start(self) -> tuple[str, str]:
        self.stop()
        self._stop.clear()

        if _OS == "Windows":
            ok, msg = self._start_windows()
            self._scope = "global" if ok else "window"
            self._status_msg = msg
            return self._scope, msg

        if _OS == "Linux":
            import os
            is_wayland = (
                os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland"
                or bool(os.environ.get("WAYLAND_DISPLAY"))
            )
            has_display = bool(os.environ.get("DISPLAY"))
            if has_display:
                ok, msg = self._start_x11()
                if ok:
                    if is_wayland:
                        self._scope = "wayland_fallback"
                        self._status_msg = (
                            f"{self._chord}: Wayland restricts global grabs "
                            "(in-app + tray active; XWayland grab best-effort)"
                        )
                    else:
                        self._scope = "global"
                        self._status_msg = f"{self._chord}: Global X11 hotkey active"
                    return self._scope, self._status_msg
                self._scope = "wayland_fallback" if is_wayland else "window"
                self._status_msg = msg
                return self._scope, msg

            self._scope = "wayland_fallback" if is_wayland else "window"
            self._status_msg = (
                f"{self._chord}: Wayland safe fallback (in-app shortcut + system tray active)"
            )
            return self._scope, self._status_msg

        if _OS == "Darwin":
            self._scope = "window"
            self._status_msg = f"{self._chord}: macOS in-app + menu bar shortcut active"
            return self._scope, self._status_msg

        self._scope = "window"
        self._status_msg = f"{self._chord}: In-app shortcut active"
        return self._scope, self._status_msg

    def stop(self) -> None:
        self._stop.set()
        if _OS == "Windows" and self._win_tid:
            try:
                import ctypes
                ctypes.windll.user32.PostThreadMessageW(self._win_tid, 0x0012, 0, 0)  # WM_QUIT
            except Exception:
                pass
        t, self._thread = self._thread, None
        if t is not None and t.is_alive() and t != threading.current_thread():
            t.join(timeout=1.2)
        self._win_tid = 0

    def update_chord(self, new_chord: str) -> tuple[str, str]:
        self._chord = normalize_qt_hotkey(new_chord)
        return self.start()

    def _start_windows(self) -> tuple[bool, str]:
        mods, key = parse_hotkey_chord(self._chord)
        mod_mask = 0x4000  # MOD_NOREPEAT
        for m in mods:
            mod_mask |= _WIN_MODS.get(m, 0)
        vk = _WIN_VKS.get(key)
        if vk is None:
            return False, f"Unsupported Windows hotkey key '{key}' (using in-app shortcut)"

        ready_ev = threading.Event()
        status_box: dict = {"ok": False, "msg": ""}

        def _win_loop():
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            self._win_tid = int(kernel32.GetCurrentThreadId())
            hotkey_id = 0xB774
            if not user32.RegisterHotKey(None, hotkey_id, mod_mask, vk):
                err = kernel32.GetLastError()
                status_box["ok"] = False
                status_box["msg"] = f"{self._chord} already claimed by another app (err={err}); in-app shortcut active"
                ready_ev.set()
                return

            status_box["ok"] = True
            status_box["msg"] = f"{self._chord}: Global Windows hotkey active"
            ready_ev.set()

            msg = wintypes.MSG()
            try:
                while not self._stop.is_set():
                    ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                    if ret <= 0:
                        break
                    if msg.message == 0x0312 and msg.wParam == hotkey_id:  # WM_HOTKEY
                        self._fire()
            finally:
                try:
                    user32.UnregisterHotKey(None, hotkey_id)
                except Exception:
                    pass

        self._thread = threading.Thread(target=_win_loop, name="bt-global-hotkey-win", daemon=True)
        self._thread.start()
        ready_ev.wait(timeout=1.5)
        return bool(status_box["ok"]), str(status_box["msg"] or "Windows hotkey init timeout")

    def _start_x11(self) -> tuple[bool, str]:
        try:
            from Xlib import X, XK, display as xdisplay, error as xerror  # type: ignore
        except Exception as exc:
            return False, f"python3-xlib unavailable ({exc}); using in-app shortcut"

        mods, key = parse_hotkey_chord(self._chord)
        mod_map = {"shift": X.ShiftMask, "ctrl": X.ControlMask, "alt": X.Mod1Mask, "meta": X.Mod4Mask}
        base_mask = 0
        for m in mods:
            base_mask |= mod_map.get(m, 0)

        keysym_name = {
            "space": "space", "enter": "Return", "return": "Return", "tab": "Tab",
            "esc": "Escape", "escape": "Escape",
        }.get(key, key.upper() if key.startswith("f") else key)

        ready_ev = threading.Event()
        status_box: dict = {"ok": False, "msg": ""}

        def _x11_loop():
            dpy = None
            root = None
            keycode = 0
            masks = [base_mask, base_mask | X.LockMask, base_mask | X.Mod2Mask, base_mask | X.LockMask | X.Mod2Mask]
            try:
                dpy = xdisplay.Display()
                root = dpy.screen().root
                keysym = XK.string_to_keysym(keysym_name)
                if not keysym:
                    status_box["ok"] = False
                    status_box["msg"] = f"Unknown X11 keysym '{keysym_name}'"
                    ready_ev.set()
                    return
                keycode = dpy.keysym_to_keycode(keysym)
                if not keycode:
                    status_box["ok"] = False
                    status_box["msg"] = f"No X11 keycode for '{keysym_name}'"
                    ready_ev.set()
                    return

                root.change_attributes(event_mask=X.KeyPressMask)
                grab_err = xerror.CatchError()
                for m in masks:
                    root.grab_key(keycode, m, True, X.GrabModeAsync, X.GrabModeAsync, onerror=grab_err)
                dpy.sync()
                if grab_err.get_error() is not None:
                    status_box["ok"] = False
                    status_box["msg"] = f"{self._chord}: X11 key grab blocked/claimed; using in-app shortcut"
                    ready_ev.set()
                    return
                status_box["ok"] = True
                status_box["msg"] = f"{self._chord}: X11 hotkey registered"
                ready_ev.set()

                import select
                fd = dpy.fileno()
                while not self._stop.is_set():
                    r, _, _ = select.select([fd], [], [], 0.25)
                    if not r:
                        continue
                    while dpy.pending_events():
                        ev = dpy.next_event()
                        if ev.type == X.KeyPress and ev.detail == keycode:
                            self._fire()
            except Exception as exc:
                status_box["ok"] = False
                status_box["msg"] = f"X11 hotkey unavailable ({exc}); using in-app shortcut"
                ready_ev.set()
            finally:
                if dpy is not None and root is not None and keycode:
                    try:
                        for m in masks:
                            root.ungrab_key(keycode, m)
                        dpy.flush()
                        dpy.close()
                    except Exception:
                        pass

        self._thread = threading.Thread(target=_x11_loop, name="bt-global-hotkey-x11", daemon=True)
        self._thread.start()
        ready_ev.wait(timeout=1.5)
        return bool(status_box["ok"]), str(status_box["msg"] or "X11 hotkey init timeout")


def chord_label(chord=DEFAULT_CHORD) -> str:
    """Human-readable name of the chord, for the UI and the logs."""
    return "+".join(_QT_NAME.get(k, k.title()) for k in chord)


def qt_sequence(chord=DEFAULT_CHORD) -> str:
    """The same chord as a QKeySequence string."""
    return "+".join(_QT_NAME.get(k, k.title()) for k in chord)


class PushToTalk:
    """Calls `on_change(held: bool)` whenever the chord is pressed or released.

    Start it once; it is safe to start and stop repeatedly, and safe to stop a
    detector that never started.
    """

    def __init__(self, on_change: Callable[[bool], None], chord=DEFAULT_CHORD):
        self._on_change = on_change
        self._chord = tuple(chord)
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._held = False
        self._scope = "window"

    # ── state ───────────────────────────────────────────────────────────────

    @property
    def held(self) -> bool:
        return self._held

    @property
    def scope(self) -> str:
        """'global' once a system-wide hook is running, else 'window'."""
        return self._scope

    @property
    def label(self) -> str:
        return chord_label(self._chord)

    # ── lifecycle ───────────────────────────────────────────────────────────

    def start(self) -> str:
        """Begin watching. Returns the scope actually achieved."""
        self.stop()
        self._stop.clear()
        if _OS == "Windows" and self._can_poll():
            self._scope = "global"
            self._thread = threading.Thread(
                target=self._poll_loop, name="push-to-talk", daemon=True)
            self._thread.start()
        else:
            self._scope = "window"
        return self._scope

    def stop(self) -> None:
        self._stop.set()
        t, self._thread = self._thread, None
        if t is not None and t.is_alive():
            t.join(timeout=1.0)
        self._set_held(False)

    # ── the windowed fallback drives this directly ──────────────────────────

    def set_held(self, held: bool) -> None:
        """Feed a press/release from a Qt shortcut (non-Windows, or no hook)."""
        self._set_held(bool(held))

    # ── internals ───────────────────────────────────────────────────────────

    def _can_poll(self) -> bool:
        try:
            import ctypes
            ctypes.windll.user32.GetAsyncKeyState  # noqa: B018 — presence check
            return all(k in _VK for k in self._chord)
        except Exception:
            return False

    def _set_held(self, held: bool) -> None:
        if held == self._held:
            return
        self._held = held
        try:
            self._on_change(held)
        except Exception:
            pass          # a listener fault must never kill the watcher

    def _poll_loop(self) -> None:
        import ctypes
        user32 = ctypes.windll.user32
        codes = [_VK[k] for k in self._chord]
        period = 1.0 / _POLL_HZ
        down_since = 0.0

        while not self._stop.is_set():
            try:
                # The high bit of the return value is "currently down".
                down = all(user32.GetAsyncKeyState(c) & 0x8000 for c in codes)
            except Exception:
                break     # driver or session teardown — fall back to windowed
            now = time.monotonic()
            if down:
                if down_since == 0.0:
                    down_since = now
                elif now - down_since >= _DEBOUNCE_S:
                    self._set_held(True)
            else:
                down_since = 0.0
                self._set_held(False)
            self._stop.wait(period)

        self._set_held(False)
        self._scope = "window"
