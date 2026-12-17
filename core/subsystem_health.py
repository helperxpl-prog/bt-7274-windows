"""
core/subsystem_health.py — Independent subsystem health & fault isolation registry.

Each optional BT-7274 subsystem (AI backend, OS bridge, telemetry, audio I/O,
local TTS, gestures/camera, global hotkey, remote dashboard) registers and
updates its status independently without taking down the rest of the application.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

log = logging.getLogger("bt7274.health")

VALID_STATES = ("initializing", "online", "degraded", "offline", "disabled")


@dataclass
class SubsystemStatus:
    name: str
    label: str
    state: str = "initializing"
    summary: str = ""
    detail: str = ""
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "label": self.label,
            "state": self.state,
            "summary": self.summary,
            "detail": self.detail,
            "updated_at": self.updated_at,
        }


class SubsystemHealthTracker:
    """Thread-safe health tracker with change listeners for HUD indicators."""

    _DEFAULT_SUBSYSTEMS = (
        ("ai_backend", "AI CORE", "initializing", "Starting AI router"),
        ("os_bridge", "OS BRIDGE", "initializing", "Probing OS adapters"),
        ("telemetry", "TELEMETRY", "initializing", "Starting hardware sensors"),
        ("audio_io", "AUDIO I/O", "initializing", "Probing mic & speakers"),
        ("tts", "VOICE / TTS", "initializing", "Checking TTS pipeline"),
        ("gestures", "OPTICS / GESTURES", "disabled", "Standby (off)"),
        ("hotkey", "GLOBAL HOTKEY", "initializing", "Registering HUD hotkey"),
        ("dashboard", "REMOTE LINK", "disabled", "Starting dashboard"),
    )

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._items: dict[str, SubsystemStatus] = {}
        self._listeners: list[Callable[[dict[str, dict]], None]] = []
        for name, label, state, summary in self._DEFAULT_SUBSYSTEMS:
            self._items[name] = SubsystemStatus(
                name=name, label=label, state=state, summary=summary
            )

    def set_status(
        self,
        name: str,
        state: str,
        summary: str = "",
        detail: str = "",
        label: str | None = None,
    ) -> None:
        norm_state = state if state in VALID_STATES else "degraded"
        with self._lock:
            existing = self._items.get(name)
            if existing is None:
                existing = SubsystemStatus(
                    name=name,
                    label=label or name.upper(),
                )
                self._items[name] = existing
            elif label:
                existing.label = label
            existing.state = norm_state
            existing.summary = str(summary or "")[:160]
            existing.detail = str(detail or "")[:400]
            existing.updated_at = time.time()
            snap = {k: v.to_dict() for k, v in self._items.items()}
            listeners = list(self._listeners)

        if norm_state in ("degraded", "offline"):
            log.warning("[%s] %s — %s", name, norm_state.upper(), summary or detail)
        else:
            log.info("[%s] %s — %s", name, norm_state.upper(), summary)

        for cb in listeners:
            try:
                cb(snap)
            except Exception:
                pass

    def get(self, name: str) -> dict | None:
        with self._lock:
            item = self._items.get(name)
            return item.to_dict() if item else None

    def snapshot(self) -> dict[str, dict]:
        with self._lock:
            return {k: v.to_dict() for k, v in self._items.items()}

    def subscribe(self, cb: Callable[[dict[str, dict]], None]) -> None:
        with self._lock:
            if cb not in self._listeners:
                self._listeners.append(cb)

    def format_report(self) -> str:
        snap = self.snapshot()
        lines = []
        for entry in snap.values():
            line = f"{entry['label']}: {entry['state'].upper()}"
            if entry["summary"]:
                line += f" — {entry['summary']}"
            lines.append(line)
        return "\n".join(lines)


_TRACKER: SubsystemHealthTracker | None = None
_TRACKER_LOCK = threading.Lock()


def get_health_tracker() -> SubsystemHealthTracker:
    global _TRACKER
    with _TRACKER_LOCK:
        if _TRACKER is None:
            _TRACKER = SubsystemHealthTracker()
        return _TRACKER
