"""
core/tasks/mission_control.py — Interruptible multi-step background task runner.

States: PENDING -> RUNNING -> PAUSED | COMPLETED | FAILED | CANCELLED
Supports Pause, Resume, Cancel, Rollback (via UndoLedger), Retry Loop execution,
compact HUD status callbacks, and atomic JSON checkpoint persistence.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Optional

from core.paths import get_user_data_dir
from core.undo.ledger import UndoLedger


class MissionState(str, Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    PAUSED = "PAUSED"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


@dataclass
class MissionStep:
    id: str
    title: str
    status: str = MissionState.PENDING.value
    tool_name: str = ""
    attempts: int = 0
    result_summary: str = ""
    error: str = ""
    undo_entry_id: Optional[str] = None


@dataclass
class Mission:
    mission_id: str
    title: str
    state: str = MissionState.PENDING.value
    steps: list[MissionStep] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)


StepExecutor = Callable[[MissionStep], tuple[bool, str, str]]


class MissionControl:
    """Thread-safe background mission runner with pause/resume/cancel/rollback & checkpoints."""

    def __init__(
        self,
        *,
        checkpoint_path: Optional[Path] = None,
        undo_ledger: Optional[UndoLedger] = None,
        on_update: Optional[Callable[[dict[str, Any]], None]] = None,
        max_step_attempts: int = 3,
    ) -> None:
        self.checkpoint_path = (
            Path(checkpoint_path)
            if checkpoint_path is not None
            else (get_user_data_dir() / "missions" / "checkpoints.json")
        )
        self._ledger = undo_ledger
        self._on_update = on_update
        self._max_attempts = max(1, min(int(max_step_attempts), 3))
        self._lock = threading.Lock()
        self._resume_ev = threading.Event()
        self._resume_ev.set()
        self._cancel_ev = threading.Event()
        self._active_mission: Optional[Mission] = None
        self._recent: list[Mission] = []
        self._worker: Optional[threading.Thread] = None

    @property
    def active_mission(self) -> Optional[Mission]:
        with self._lock:
            return self._active_mission

    def _emit_update(self, mission: Mission, note: str = "") -> None:
        if self._on_update is None:
            return
        payload = {
            "mission_id": mission.mission_id,
            "title": mission.title,
            "state": mission.state,
            "steps": [
                {"id": s.id, "title": s.title, "status": s.status, "attempts": s.attempts}
                for s in mission.steps
            ],
            "note": note,
        }
        try:
            self._on_update(payload)
        except Exception:
            pass

    def _save_checkpoint(self, mission: Mission) -> None:
        mission.updated_at = time.time()
        try:
            self.checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
            data = {
                "active": asdict(mission),
                "recent": [asdict(m) for m in self._recent[-10:]],
            }
            fd, tmp_name = tempfile.mkstemp(prefix=".bt_mc_", dir=str(self.checkpoint_path.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(data, fh, indent=2, ensure_ascii=False)
                os.replace(tmp_name, self.checkpoint_path)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
        except Exception:
            pass

    def load_checkpoint(self) -> Optional[dict[str, Any]]:
        if not self.checkpoint_path.exists():
            return None
        try:
            return json.loads(self.checkpoint_path.read_text(encoding="utf-8"))
        except Exception:
            return None

    def start_mission(
        self,
        title: str,
        steps: list[MissionStep],
        executor: StepExecutor,
        *,
        mission_id: Optional[str] = None,
    ) -> Mission:
        mid = mission_id or uuid.uuid4().hex[:10]
        mission = Mission(mission_id=mid, title=title, state=MissionState.RUNNING.value, steps=list(steps))
        with self._lock:
            self._cancel_ev.clear()
            self._resume_ev.set()
            self._active_mission = mission
        self._save_checkpoint(mission)
        self._emit_update(mission, "started")

        def _runner() -> None:
            for step in mission.steps:
                if self._cancel_ev.is_set():
                    step.status = MissionState.CANCELLED.value
                    mission.state = MissionState.CANCELLED.value
                    self._save_checkpoint(mission)
                    self._emit_update(mission, f"cancelled before {step.id}")
                    return

                # Wait while paused
                while not self._resume_ev.is_set():
                    if self._cancel_ev.is_set():
                        step.status = MissionState.CANCELLED.value
                        mission.state = MissionState.CANCELLED.value
                        self._save_checkpoint(mission)
                        self._emit_update(mission, f"cancelled while paused at {step.id}")
                        return
                    self._resume_ev.wait(timeout=0.05)

                step.status = MissionState.RUNNING.value
                self._save_checkpoint(mission)
                self._emit_update(mission, f"running {step.id}")

                step_ok = False
                last_err = ""
                last_summary = ""
                for attempt in range(1, self._max_attempts + 1):
                    if self._cancel_ev.is_set():
                        step.status = MissionState.CANCELLED.value
                        mission.state = MissionState.CANCELLED.value
                        self._save_checkpoint(mission)
                        self._emit_update(mission, f"cancelled during {step.id}")
                        return
                    step.attempts = attempt
                    try:
                        ok, summary, err = executor(step)
                    except Exception as exc:
                        ok, summary, err = False, "", f"{type(exc).__name__}: {exc}"
                    last_summary = summary
                    last_err = err
                    if ok:
                        step_ok = True
                        break

                if step_ok:
                    step.status = MissionState.COMPLETED.value
                    step.result_summary = last_summary
                    step.error = ""
                    self._save_checkpoint(mission)
                    self._emit_update(mission, f"completed {step.id}")
                else:
                    step.status = MissionState.FAILED.value
                    step.error = last_err or "Step failed."
                    mission.state = MissionState.FAILED.value
                    with self._lock:
                        self._recent.append(mission)
                    self._save_checkpoint(mission)
                    self._emit_update(mission, f"failed {step.id}")
                    return

            mission.state = MissionState.COMPLETED.value
            with self._lock:
                self._recent.append(mission)
            self._save_checkpoint(mission)
            self._emit_update(mission, "completed")

        t = threading.Thread(target=_runner, name=f"bt-mission-{mid}", daemon=True)
        self._worker = t
        t.start()
        return mission

    def pause(self) -> bool:
        with self._lock:
            if not self._active_mission or self._active_mission.state != MissionState.RUNNING.value:
                return False
            self._resume_ev.clear()
            self._active_mission.state = MissionState.PAUSED.value
            m = self._active_mission
        self._save_checkpoint(m)
        self._emit_update(m, "paused")
        return True

    def resume(self) -> bool:
        with self._lock:
            if not self._active_mission or self._active_mission.state != MissionState.PAUSED.value:
                return False
            self._active_mission.state = MissionState.RUNNING.value
            self._resume_ev.set()
            m = self._active_mission
        self._save_checkpoint(m)
        self._emit_update(m, "resumed")
        return True

    def cancel(self) -> bool:
        with self._lock:
            if not self._active_mission:
                return False
            self._cancel_ev.set()
            self._resume_ev.set()
            self._active_mission.state = MissionState.CANCELLED.value
            m = self._active_mission
        self._save_checkpoint(m)
        self._emit_update(m, "cancelled")
        return True

    def rollback_mission(self, mission: Optional[Mission] = None) -> list[str]:
        if self._ledger is None:
            return []
        m = mission or self.active_mission
        if m is None:
            return []
        messages: list[str] = []
        for step in reversed(m.steps):
            if step.undo_entry_id:
                res = self._ledger.undo_by_id(step.undo_entry_id)
                messages.append(res.message)
        return messages

    def wait(self, timeout: float = 5.0) -> bool:
        t = self._worker
        if t is None:
            return True
        t.join(timeout=timeout)
        return not t.is_alive()


__all__ = ["Mission", "MissionControl", "MissionState", "MissionStep", "StepExecutor"]
