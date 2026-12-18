"""
_comms_core.py - Shared send-only input engine for Windows BT-7274 messaging plugins.

Delegates input injection and Win32 window focusing cleanly to `core.platform`
(`WindowsPlatformAdapter`). No clipboard mutation and zero Linux dependencies.
"""
from __future__ import annotations

import contextlib
import logging
import random
import threading
import time
from typing import List, Optional, Sequence, Union

log = logging.getLogger("bt7274.comms")

Key = Union[str, int]


class CommsError(RuntimeError):
    """Base class for all comms engine failures."""


class FocusError(CommsError):
    """Target window could not be found or focused."""


class AbortedError(CommsError):
    """Typing was aborted via TacticalCommsEngine.abort()."""


_UNICODE_MAP = str.maketrans({
    "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"',
    "\u2013": "-", "\u2014": "-", "\u2026": "...", "\u00a0": " ",
})


class TacticalCommsEngine:
    """Windows typing, key injection, and window focusing via core.platform."""

    def __init__(
        self,
        mean_delay: float = 0.075,
        jitter: float = 0.030,
        hesitation_chance: float = 0.04,
        **_: object,
    ) -> None:
        from core.platform import get_platform_adapter
        self._adapter = get_platform_adapter()
        self.mean_delay = mean_delay
        self.jitter = jitter
        self.hesitation_chance = hesitation_chance
        self._rng = random.Random()
        self._abort = threading.Event()
        self._lock = threading.RLock()

    @contextlib.contextmanager
    def session(self):
        """Serialize sends so two commands never interleave keystrokes."""
        with self._lock:
            self._abort.clear()
            yield self

    def abort(self) -> None:
        """Thread-safe: stop any typing in progress."""
        self._abort.set()

    def pause(self, low: float, high: Optional[float] = None) -> None:
        """Sleep for a random duration in [low, high] (or exactly low)."""
        time.sleep(low if high is None else self._rng.uniform(low, high))

    def press_keys(self, *keys: Key) -> None:
        flat: List[str] = []
        for k in keys:
            if isinstance(k, str) and "+" in k and k.strip() != "+":
                flat.extend(part for part in k.split("+") if part)
            else:
                flat.append(str(k))
        if not flat:
            raise CommsError("press_keys() called with no keys.")
        res = self._adapter.send_keys(*flat)
        if not res.ok:
            raise CommsError(res.message)

    def press_enter(self) -> None:
        self.press_keys("enter")

    def press_shift_enter(self) -> None:
        self.press_keys("shift", "enter")

    def clear_field(self) -> None:
        """Select-all + Backspace in the focused text field."""
        self.press_keys("ctrl", "a")
        self.pause(0.05, 0.12)
        self.press_keys("backspace")

    def human_type(self, text: str, pace: float = 1.0) -> int:
        """Direct Windows typing (newlines sent as Shift+Enter)."""
        text = text.translate(_UNICODE_MAP).replace("\r\n", "\n").replace("\r", "\n")
        lines = text.split("\n")
        typed = 0

        for i, line in enumerate(lines):
            if self._abort.is_set():
                raise AbortedError("Typing aborted.")
            if line:
                res = self._adapter.type_text(line)
                if not res.ok:
                    raise CommsError(res.message)
                typed += len(line)

            if i < len(lines) - 1:
                self.press_shift_enter()
                time.sleep(0.04)

        return typed

    def focus_window(
        self,
        names: Sequence[str] = (),
        classes: Sequence[str] = (),
        settle: float = 0.45,
        verify: bool = True,
    ) -> str:
        """Bring a matching window to foreground on Windows."""
        if not names and not classes:
            raise FocusError("focus_window() needs at least one name or class pattern.")

        for pattern in [*classes, *names]:
            res = self._adapter.window_action("focus", target=pattern)
            if res.ok:
                time.sleep(settle)
                return res.message
        raise FocusError(f"No window matched {list(classes) + list(names)}")


_engine: Optional[TacticalCommsEngine] = None
_engine_lock = threading.Lock()


def get_engine() -> TacticalCommsEngine:
    """Lazily build one engine shared by every comms plugin."""
    global _engine
    with _engine_lock:
        if _engine is None:
            _engine = TacticalCommsEngine()
        return _engine
