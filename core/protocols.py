"""
core/protocols.py — BT-7274 Protocol Modes (1, 2, and 3).

- Protocol 1 — Link (Default):
    Standard assistant + OS quick actions.
- Protocol 2 — Uphold the Mission (Focus Mode):
    Launches configured focus/dev apps, starts a built-in Pomodoro timer in the HUD,
    enables OS Do-Not-Disturb / mutes non-essential alerts, and switches AI prompt
    instructions to concise, zero-filler technical mode.
- Protocol 3 — Protect the Pilot (System Guard):
    Lightweight background telemetry monitoring CPU, RAM, battery, thermals,
    runaway processes, and configurable long-session break reminders.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

from core.platform import get_platform_adapter
from memory.config_manager import (
    get_protocol_config,
    get_protocol_mode,
    save_protocol_mode,
)

log = logging.getLogger("bt7274.protocols")

PROTOCOL_META = {
    1: {
        "code": "NORMAL",
        "name": "NORMAL",
        "full": "NORMAL MODE",
        "description": "Standard assistant, quick OS actions & background health protection",
    },
    2: {
        "code": "FOCUS",
        "name": "FOCUS",
        "full": "FOCUS MODE",
        "description": "Do-Not-Disturb, Pomodoro timer & distraction-free concise AI",
    },
}


@dataclass
class GuardWarning:
    kind: str  # "runaway" | "ram" | "thermal" | "battery" | "break"
    title: str
    message: str
    pid: int = 0
    process_name: str = ""
    timestamp: float = field(default_factory=time.time)


@dataclass
class PomodoroState:
    running: bool = False
    paused: bool = False
    phase: str = "IDLE"  # "IDLE" | "FOCUS" | "BREAK"
    remaining_sec: int = 25 * 60
    cycles_completed: int = 0

    @property
    def formatted(self) -> str:
        mins, secs = divmod(max(0, int(self.remaining_sec)), 60)
        return f"{mins:02d}:{secs:02d}"


class ProtocolManager:
    """Coordinates Protocol 1/2/3 transitions, Pomodoro timer, and System Guard."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._mode: int = get_protocol_mode()
        self._cfg: dict = get_protocol_config()
        self._pomodoro = PomodoroState(remaining_sec=self._cfg["pomodoro_work_min"] * 60)
        self._dnd_enabled_by_us = False
        self._session_start = time.monotonic()
        self._last_break_prompt = self._session_start
        self._guard_cooldowns: dict[str, float] = {}
        self._runaway_streaks: dict[int, int] = {}

        self._mode_listeners: list[Callable[[int, dict], None]] = []
        self._pomo_listeners: list[Callable[[PomodoroState], None]] = []
        self._guard_listeners: list[Callable[[GuardWarning], None]] = []
        self._app_launch_listeners: list[Callable[[str], None]] = []

        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    @property
    def mode(self) -> int:
        with self._lock:
            return self._mode

    @property
    def pomodoro(self) -> PomodoroState:
        with self._lock:
            return PomodoroState(
                running=self._pomodoro.running,
                paused=self._pomodoro.paused,
                phase=self._pomodoro.phase,
                remaining_sec=self._pomodoro.remaining_sec,
                cycles_completed=self._pomodoro.cycles_completed,
            )

    def reload_config(self) -> None:
        with self._lock:
            self._cfg = get_protocol_config()
            if self._pomodoro.phase == "IDLE":
                self._pomodoro.remaining_sec = self._cfg["pomodoro_work_min"] * 60

    def is_dnd_active(self) -> bool:
        with self._lock:
            return self._mode == 2 and bool(self._cfg.get("protocol2_enable_dnd", True))

    @property
    def is_focus_mode(self) -> bool:
        return self.mode == 2

    def toggle_mode(self, launch_apps: bool = True) -> str:
        return self.set_mode(1 if self.is_focus_mode else 2, launch_apps=launch_apps)

    def get_prompt_modifier(self) -> str:
        with self._lock:
            mode = self._mode
        if mode == 2:
            return (
                "[FOCUS MODE ACTIVE]\n"
                "The Pilot is in deep focus. Respond with concise, zero-filler, "
                "high-signal technical answers. Avoid small talk, greetings, or unprompted digressions."
            )
        return ""

    def subscribe_mode(self, cb: Callable[[int, dict], None]) -> None:
        with self._lock:
            if cb not in self._mode_listeners:
                self._mode_listeners.append(cb)

    def subscribe_pomodoro(self, cb: Callable[[PomodoroState], None]) -> None:
        with self._lock:
            if cb not in self._pomo_listeners:
                self._pomo_listeners.append(cb)

    def subscribe_guard(self, cb: Callable[[GuardWarning], None]) -> None:
        with self._lock:
            if cb not in self._guard_listeners:
                self._guard_listeners.append(cb)

    def subscribe_log(self, cb: Callable[[str], None]) -> None:
        with self._lock:
            if cb not in self._app_launch_listeners:
                self._app_launch_listeners.append(cb)

    def _emit_log(self, msg: str) -> None:
        with self._lock:
            cbs = list(self._app_launch_listeners)
        for cb in cbs:
            try:
                cb(msg)
            except Exception:
                pass

    def _emit_mode(self) -> None:
        with self._lock:
            m = self._mode
            meta = dict(PROTOCOL_META[m])
            cbs = list(self._mode_listeners)
        for cb in cbs:
            try:
                cb(m, meta)
            except Exception:
                pass

    def _emit_pomo(self) -> None:
        st = self.pomodoro
        with self._lock:
            cbs = list(self._pomo_listeners)
        for cb in cbs:
            try:
                cb(st)
            except Exception:
                pass

    def _emit_guard(self, warning: GuardWarning) -> None:
        with self._lock:
            cbs = list(self._guard_listeners)
        for cb in cbs:
            try:
                cb(warning)
            except Exception:
                pass

    def start(self) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, daemon=True, name="bt-protocol-mgr")
            self._thread.start()
            # Apply initial mode side-effects safely on startup if saved mode is 2
            if self._mode == 2:
                self._activate_protocol2(launch_apps=False)

    def stop(self) -> None:
        self._stop.set()
        if self._dnd_enabled_by_us:
            try:
                get_platform_adapter().set_dnd(False)
            except Exception:
                pass
            self._dnd_enabled_by_us = False
        t, self._thread = self._thread, None
        if t and t.is_alive() and t != threading.current_thread():
            t.join(timeout=1.0)

    def set_mode(self, mode: int | str, launch_apps: bool = True) -> str:
        if isinstance(mode, str):
            raw = mode.strip().lower()
            m = 2 if raw in ("2", "focus", "focus_mode", "on", "enable") else 1
        else:
            m = 2 if int(mode) == 2 else 1

        self.reload_config()
        with self._lock:
            prev = self._mode
            self._mode = m
        save_protocol_mode(m)

        if prev == 2 and m != 2:
            self._deactivate_protocol2()

        if m == 2:
            self._activate_protocol2(launch_apps=launch_apps)
            dnd_note = "DND enabled, " if self._cfg.get("protocol2_enable_dnd", True) else ""
            msg = f"Focus Mode enabled — {dnd_note}Pomodoro {self._cfg['pomodoro_work_min']}m timer started, concise AI active."
        else:
            msg = "Normal Mode active — standard assistant & alerts restored."

        self._emit_mode()
        self._emit_log(f"SYS: {msg}")
        return msg

    def _activate_protocol2(self, launch_apps: bool = True) -> None:
        adapter = get_platform_adapter()
        if self._cfg.get("protocol2_enable_dnd", True):
            try:
                res = adapter.set_dnd(True)
                self._dnd_enabled_by_us = bool(res.ok)
            except Exception as exc:
                log.warning("Failed enabling DND: %s", exc)

        self.start_pomodoro()

        apps = list(self._cfg.get("protocol2_apps") or [])
        if launch_apps and apps:
            def _launch():
                for res in adapter.launch_app_group(apps):
                    self._emit_log(f"SYS: Focus app -> {res.message}")
            threading.Thread(target=_launch, daemon=True, name="bt-p2-apps").start()

    def _deactivate_protocol2(self) -> None:
        if self._dnd_enabled_by_us:
            try:
                get_platform_adapter().set_dnd(False)
            except Exception:
                pass
            self._dnd_enabled_by_us = False
        self.stop_pomodoro()

    # ── Pomodoro Timer ────────────────────────────────────────────────────────

    def start_pomodoro(self) -> str:
        self.reload_config()
        with self._lock:
            if self._pomodoro.phase == "IDLE":
                self._pomodoro.phase = "FOCUS"
                self._pomodoro.remaining_sec = int(self._cfg["pomodoro_work_min"]) * 60
            self._pomodoro.running = True
            self._pomodoro.paused = False
        self._emit_pomo()
        return f"Pomodoro {self._pomodoro.phase} timer started ({self._pomodoro.formatted})."

    def pause_pomodoro(self) -> str:
        with self._lock:
            if not self._pomodoro.running:
                return "Pomodoro timer is not running."
            self._pomodoro.paused = not self._pomodoro.paused
            state = "paused" if self._pomodoro.paused else "resumed"
        self._emit_pomo()
        return f"Pomodoro timer {state} ({self._pomodoro.formatted})."

    def stop_pomodoro(self) -> str:
        self.reload_config()
        with self._lock:
            self._pomodoro.running = False
            self._pomodoro.paused = False
            self._pomodoro.phase = "IDLE"
            self._pomodoro.remaining_sec = int(self._cfg["pomodoro_work_min"]) * 60
        self._emit_pomo()
        return "Pomodoro timer reset."

    def snooze_break_reminder(self) -> None:
        with self._lock:
            self._last_break_prompt = time.monotonic()

    # ── Background Loop (1s Pomodoro tick + 10s Protocol 3 Guard) ─────────────

    def _loop(self) -> None:
        tick = 0
        while not self._stop.wait(1.0):
            tick += 1
            self._tick_pomodoro()
            if tick % 10 == 0 and self.mode == 1:
                try:
                    self.check_guard_once()
                except Exception as exc:
                    log.debug("Guard check error: %s", exc)

    def _tick_pomodoro(self) -> None:
        transition: Optional[str] = None
        with self._lock:
            if not self._pomodoro.running or self._pomodoro.paused:
                return
            self._pomodoro.remaining_sec -= 1
            if self._pomodoro.remaining_sec <= 0:
                if self._pomodoro.phase == "FOCUS":
                    self._pomodoro.cycles_completed += 1
                    self._pomodoro.phase = "BREAK"
                    self._pomodoro.remaining_sec = int(self._cfg["pomodoro_break_min"]) * 60
                    transition = f"Focus block complete — take a {self._cfg['pomodoro_break_min']}m break, Pilot."
                else:
                    self._pomodoro.phase = "FOCUS"
                    self._pomodoro.remaining_sec = int(self._cfg["pomodoro_work_min"]) * 60
                    transition = "Break complete — returning to Focus block."
        self._emit_pomo()
        if transition:
            self._emit_log(f"SYS: {transition}")
            try:
                from core.sound_cues import play_cue
                play_cue("protocol_switch")
            except Exception:
                pass
            try:
                # Even during Focus DND, notify when timer completes via HUD + critical alert
                get_platform_adapter().send_notification("BT-7274 // POMODORO", transition, "normal")
            except Exception:
                pass

    def _can_warn(self, key: str, cooldown_sec: float = 300.0) -> bool:
        now = time.monotonic()
        last = self._guard_cooldowns.get(key)
        if last is None or (now - last) >= cooldown_sec:
            self._guard_cooldowns[key] = now
            return True
        return False

    def check_guard_once(self) -> list[GuardWarning]:
        """Run one Protocol 3 System Guard inspection pass and emit any warnings."""
        self.reload_config()
        stats = get_platform_adapter().get_system_stats(include_processes=True)
        warnings: list[GuardWarning] = []

        # 1. Runaway process detection (sustained CPU >= threshold across >=2 samples)
        runaway_thresh = float(self._cfg.get("protocol3_runaway_cpu_pct", 85.0))
        active_pids = set()
        for proc in stats.top_processes:
            active_pids.add(proc.pid)
            if proc.cpu_percent >= runaway_thresh:
                streak = self._runaway_streaks.get(proc.pid, 0) + 1
                self._runaway_streaks[proc.pid] = streak
                if streak >= 2 and self._can_warn(f"runaway:{proc.pid}", cooldown_sec=300.0):
                    warnings.append(
                        GuardWarning(
                            kind="runaway",
                            title="RUNAWAY PROCESS DETECTED",
                            message=f"{proc.name} (PID {proc.pid}) holding {proc.cpu_percent:.0f}% CPU / {proc.memory_mb:.0f} MB RAM.",
                            pid=proc.pid,
                            process_name=proc.name,
                        )
                    )
            else:
                self._runaway_streaks.pop(proc.pid, None)
        for old_pid in list(self._runaway_streaks):
            if old_pid not in active_pids:
                self._runaway_streaks.pop(old_pid, None)

        # 2. High RAM spike
        ram_thresh = float(self._cfg.get("protocol3_ram_pct", 88.0))
        if stats.ram_percent >= ram_thresh and self._can_warn("ram", cooldown_sec=300.0):
            warnings.append(
                GuardWarning(
                    kind="ram",
                    title="MEMORY PRESSURE WARNING",
                    message=f"RAM at {stats.ram_percent:.0f}% ({stats.ram_used_gb:.1f}/{stats.ram_total_gb:.1f} GB).",
                )
            )

        # 3. Thermal spike
        temp_thresh = float(self._cfg.get("protocol3_cpu_temp_c", 85.0))
        hot_temp = max(
            stats.cpu_temp_c if stats.cpu_temp_c is not None else -1.0,
            stats.gpu_temp_c if stats.gpu_temp_c is not None else -1.0,
        )
        if hot_temp >= temp_thresh and self._can_warn("thermal", cooldown_sec=240.0):
            warnings.append(
                GuardWarning(
                    kind="thermal",
                    title="THERMAL SPIKE DETECTED",
                    message=f"System thermal sensor reached {hot_temp:.0f}°C (limit {temp_thresh:.0f}°C).",
                )
            )

        # 4. Low battery warning
        bat_thresh = float(self._cfg.get("protocol3_battery_low_pct", 15.0))
        if (
            stats.battery_percent is not None
            and stats.battery_plugged is False
            and stats.battery_percent <= bat_thresh
            and self._can_warn("battery", cooldown_sec=300.0)
        ):
            warnings.append(
                GuardWarning(
                    kind="battery",
                    title="LOW BATTERY ALERT",
                    message=f"Battery at {stats.battery_percent:.0f}% and discharging. Connect power, Pilot.",
                )
            )

        # 5. Long-session break reminder
        break_interval_s = float(self._cfg.get("protocol3_break_min", 60)) * 60.0
        now = time.monotonic()
        if (now - self._last_break_prompt) >= break_interval_s and self._can_warn("break", cooldown_sec=break_interval_s):
            elapsed_m = int((now - self._session_start) // 60)
            self._last_break_prompt = now
            warnings.append(
                GuardWarning(
                    kind="break",
                    title="PILOT WELLBEING CHECK",
                    message=f"Continuous session at {elapsed_m} min. Consider stretching, hydrating, and resting your eyes.",
                )
            )

        for w in warnings:
            self._emit_guard(w)
            self._emit_log(f"WRN: [{w.title}] {w.message}")
        return warnings


_MANAGER: Optional[ProtocolManager] = None
_MGR_LOCK = threading.Lock()


def get_protocol_manager() -> ProtocolManager:
    global _MANAGER
    with _MGR_LOCK:
        if _MANAGER is None:
            _MANAGER = ProtocolManager()
        return _MANAGER
