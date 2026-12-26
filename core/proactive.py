"""
core/proactive.py — Lightweight Autonomous Proactive Speech Scheduler for BT-7274.

Runs on a low-overhead daemon thread and triggers brief, rate-limited check-ins:
  - Break / posture / water reminder (default 50 min, 45–60 min range with jitter)
  - Low-battery warning (cross-platform via optional `psutil`, warns once per
    discharge cycle and resets when plugged back in; silent skip if unavailable)
  - Optional long-focus / idle nudge (default 90 min)

Safety gate (`can_speak_now()`):
  1. Not currently speaking (`speech_stack.is_speaking == False`).
  2. Not mid-LLM generation or mid-tool-call (`is_busy_fn() == False`).
  3. No active user speech (`vad_active == False`) and >= 5 s since last user
     speech ended (`user_quiet_window_s`).
  4. Assistant is not muted / DND-blocked (`allow_tts_fn() == True`).
  5. Per-trigger cooldown has elapsed (never queues up missed triggers into a burst).

All internal timer ticks, deferrals, cooldowns, and fires log strictly at
DEBUG to `logging.getLogger("bt7274.proactive")` — zero chat UI spam.

Backward-compatible config in `config/api_keys.json` (either flat keys or
under `"proactive"`):
    {
      "proactive_enabled": true,
      "break_reminder_minutes": 50,
      "battery_warn_percent": 20,
      "resume_silence_sec": 1.5,
      "resume_ttl_sec": 90.0
    }
"""
from __future__ import annotations

import json
import logging
import random
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from core.persona_beats import (
    BATTERY_WARN_PHRASES,
    BREAK_CHECKIN_PHRASES,
    BREVITY_SYSTEM_RULE,
    FOCUS_NUDGE_PHRASES,
    PhraseRotator,
)

log = logging.getLogger("bt7274.proactive")

# Top-level toggle for quick silencing
PROACTIVE_ENABLED: bool = True

DEFAULT_PROACTIVE_CONFIG: dict[str, Any] = {
    "enabled": PROACTIVE_ENABLED,
    "proactive_enabled": PROACTIVE_ENABLED,
    "poll_interval_s": 15.0,
    "user_quiet_window_s": 5.0,
    # SpeechStack interrupt-and-resume defaults (backward-compatible)
    "resume_silence_sec": 1.8,
    "resume_ttl_sec": 120.0,
    # Break / posture / water reminder (50 min default; 45-60 min range with jitter)
    "break_enabled": True,
    "break_reminder_minutes": 50,
    "break_interval_s": 3000.0,
    "break_jitter_s": 180.0,
    "break_cooldown_s": 3000.0,
    # Battery alert via optional psutil (once per discharge cycle; reset on plug-in)
    "battery_enabled": True,
    "battery_warn_percent": 20,
    "battery_low_pct": 20.0,
    "battery_check_interval_s": 120.0,
    "battery_cooldown_s": 1800.0,
    # Optional long-focus / idle nudge (90 min default)
    "focus_nudge_enabled": True,
    "focus_nudge_interval_s": 5400.0,
    "focus_nudge_cooldown_s": 5400.0,
}


@dataclass
class ProactiveEvent:
    kind: str  # "break" | "battery_low" | "focus_nudge"
    prompt: str
    fallback_text: str
    metadata: dict[str, Any] = field(default_factory=dict)


def _normalize_config(raw_overrides: Optional[dict[str, Any]]) -> dict[str, Any]:
    """Merge flat and nested proactive keys while preserving backward compatibility."""
    cfg = dict(DEFAULT_PROACTIVE_CONFIG)
    if not isinstance(raw_overrides, dict):
        return cfg

    # Flat top-level keys (optional)
    if "proactive_enabled" in raw_overrides:
        val = bool(raw_overrides["proactive_enabled"])
        cfg["proactive_enabled"] = val
        cfg["enabled"] = val
    if "break_reminder_minutes" in raw_overrides:
        mins = max(1.0, float(raw_overrides["break_reminder_minutes"]))
        cfg["break_reminder_minutes"] = mins
        cfg["break_interval_s"] = mins * 60.0
        cfg["break_cooldown_s"] = min(float(cfg["break_cooldown_s"]), mins * 60.0)
    if "battery_warn_percent" in raw_overrides:
        pct = max(1.0, min(99.0, float(raw_overrides["battery_warn_percent"])))
        cfg["battery_warn_percent"] = pct
        cfg["battery_low_pct"] = pct
    if "resume_silence_sec" in raw_overrides:
        cfg["resume_silence_sec"] = max(0.0, float(raw_overrides["resume_silence_sec"]))
    if "resume_ttl_sec" in raw_overrides:
        cfg["resume_ttl_sec"] = max(1.0, float(raw_overrides["resume_ttl_sec"]))

    # Nested `"proactive"` dict takes precedence when explicitly present
    nested = raw_overrides.get("proactive")
    if isinstance(nested, dict):
        cfg.update(nested)
        if "enabled" in nested and "proactive_enabled" not in nested:
            cfg["proactive_enabled"] = bool(nested["enabled"])
        if "proactive_enabled" in nested and "enabled" not in nested:
            cfg["enabled"] = bool(nested["proactive_enabled"])
        if "break_reminder_minutes" in nested and "break_interval_s" not in nested:
            cfg["break_interval_s"] = max(1.0, float(nested["break_reminder_minutes"])) * 60.0
        if "battery_warn_percent" in nested and "battery_low_pct" not in nested:
            cfg["battery_low_pct"] = max(1.0, min(99.0, float(nested["battery_warn_percent"])))

    return cfg


def load_proactive_config(config_path: Optional[Path] = None) -> dict[str, Any]:
    """Load default config merged with optional overrides from api_keys.json."""
    try:
        path = config_path
        if path is None:
            from core.paths import get_api_keys_path

            path = get_api_keys_path()
        if path and Path(path).is_file():
            raw = json.loads(Path(path).read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return _normalize_config(raw)
    except Exception as exc:
        log.debug("Proactive config load skipped: %s", exc)
    return dict(DEFAULT_PROACTIVE_CONFIG)


def default_battery_probe() -> Optional[dict[str, Any]]:
    """Query battery via optional psutil (returns None silently on desktops)."""
    try:
        import psutil

        bat = psutil.sensors_battery()
        if bat is None:
            return None
        return {
            "percent": float(bat.percent),
            "power_plugged": bool(bat.power_plugged),
            "secsleft": int(bat.secsleft) if bat.secsleft is not None else -1,
        }
    except Exception as exc:
        log.debug("Battery probe unavailable: %s", exc)
        return None


class ProactiveSpeechScheduler:
    """Rate-limited, non-interrupting background proactive speech engine."""

    def __init__(
        self,
        *,
        deliver_fn: Callable[[ProactiveEvent], bool],
        is_busy_fn: Optional[Callable[[], bool]] = None,
        allow_tts_fn: Optional[Callable[[], bool]] = None,
        battery_probe_fn: Optional[Callable[[], Optional[dict[str, Any]]]] = None,
        speech_stack: Any = None,
        vad_active_fn: Optional[Callable[[], bool]] = None,
        config: Optional[dict[str, Any]] = None,
        clock_fn: Callable[[], float] = time.monotonic,
        jitter_fn: Optional[Callable[[float, float], float]] = None,
    ) -> None:
        self._deliver_fn = deliver_fn
        self._is_busy_fn = is_busy_fn or (lambda: False)
        self._allow_tts_fn = allow_tts_fn or (lambda: True)
        self._battery_probe_fn = battery_probe_fn or default_battery_probe
        self._speech_stack = speech_stack
        self._vad_active_fn = vad_active_fn
        self._clock = clock_fn
        self._jitter_fn = jitter_fn or random.uniform

        # Support both nested overrides and direct flat config dicts
        self.config = dict(DEFAULT_PROACTIVE_CONFIG)
        if config:
            merged = _normalize_config({"proactive": config})
            self.config.update(merged)

        self._break_rotator = PhraseRotator(BREAK_CHECKIN_PHRASES)
        self._focus_rotator = PhraseRotator(FOCUS_NUDGE_PHRASES)
        self._battery_rotator = PhraseRotator(BATTERY_WARN_PHRASES)

        now = self._clock()
        self._session_start = now
        self._last_fired: dict[str, float] = {
            "break": now,
            "battery_low": -1e9,
            "focus_nudge": now,
        }
        self._last_battery_check: float = -1e9
        self._battery_warned_this_cycle: bool = False
        self._last_user_activity: float = now
        self._break_jitter_offset_s: float = self._pick_break_jitter()
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    @property
    def enabled(self) -> bool:
        return bool(self.config.get("enabled", self.config.get("proactive_enabled", PROACTIVE_ENABLED)))

    def _pick_break_jitter(self) -> float:
        base_interval = float(
            self.config.get(
                "break_interval_s",
                float(self.config.get("break_reminder_minutes", 50.0)) * 60.0,
            )
        )
        j = max(0.0, min(float(self.config.get("break_jitter_s", 180.0)), base_interval * 0.08))
        if j <= 0.0:
            return 0.0
        try:
            return float(self._jitter_fn(-j, j))
        except Exception:
            return 0.0

    def note_user_activity(self) -> None:
        with self._lock:
            self._last_user_activity = self._clock()

    def _on_cooldown(self, kind: str, now: float, cooldown_key: str) -> bool:
        cd = float(self.config.get(cooldown_key, 1800.0))
        return (now - self._last_fired.get(kind, -1e9)) < cd

    def _is_vad_active(self) -> bool:
        if self._vad_active_fn is not None:
            try:
                if self._vad_active_fn():
                    return True
            except Exception:
                pass
        if self._speech_stack is not None:
            try:
                if self._speech_stack.is_vad_active():
                    return True
            except Exception:
                pass
        return False

    def can_speak_now(self, kind: Optional[str] = None, *, _now: Optional[float] = None) -> bool:
        """Strict 5-point safety gate before any autonomous speech fires."""
        if not self.enabled:
            return False

        now = self._clock() if _now is None else _now

        # 1. Not currently speaking and no presentation active or paused (SpeechStack check)
        if self._speech_stack is not None:
            try:
                if bool(self._speech_stack.is_speaking):
                    log.debug("can_speak_now=False: speech_stack.is_speaking")
                    return False
                if hasattr(self._speech_stack, "has_pending_presentation") and self._speech_stack.has_pending_presentation():
                    log.debug("can_speak_now=False: presentation active/paused")
                    return False
            except Exception:
                pass

        # 2. Not mid-LLM generation or mid-tool-call
        try:
            if self._is_busy_fn():
                log.debug("can_speak_now=False: assistant busy")
                return False
        except Exception as exc:
            log.debug("can_speak_now=False: busy check error (%s)", exc)
            return False

        # 3. No active user speech (VAD) and >= quiet window since last speech ended
        if self._is_vad_active():
            log.debug("can_speak_now=False: vad_active")
            return False

        quiet_s = float(self.config.get("user_quiet_window_s", 5.0))
        with self._lock:
            since_activity = now - self._last_user_activity
        if self._speech_stack is not None:
            try:
                since_stack = float(self._speech_stack.seconds_since_user_speech())
                since_activity = min(since_activity, since_stack)
            except Exception:
                pass
        if since_activity < quiet_s:
            log.debug("can_speak_now=False: quiet %.1fs < %.1fs", since_activity, quiet_s)
            return False

        # 4. Not muted / DND-blocked
        try:
            if not self._allow_tts_fn():
                log.debug("can_speak_now=False: muted/DND")
                return False
        except Exception:
            pass

        # 5. Per-trigger cooldown elapsed
        if kind == "battery_low" and self._on_cooldown("battery_low", now, "battery_cooldown_s"):
            log.debug("can_speak_now=False: battery_low on cooldown")
            return False
        if kind == "break" and self._on_cooldown("break", now, "break_cooldown_s"):
            log.debug("can_speak_now=False: break on cooldown")
            return False
        if kind == "focus_nudge" and self._on_cooldown("focus_nudge", now, "focus_nudge_cooldown_s"):
            log.debug("can_speak_now=False: focus_nudge on cooldown")
            return False

        return True

    def evaluate_once(self) -> Optional[ProactiveEvent]:
        """Evaluate triggers once and deliver at most one event if completely idle."""
        now = self._clock()
        if not self.can_speak_now(_now=now):
            return None

        candidate: Optional[ProactiveEvent] = None

        # 1. Low battery alert — once per discharge cycle, reset on plug-in
        if bool(self.config.get("battery_enabled", True)):
            chk_int = float(self.config.get("battery_check_interval_s", 120.0))
            if (now - self._last_battery_check) >= chk_int:
                self._last_battery_check = now
                bat = self._battery_probe_fn()
                if bat is not None:
                    plugged = bool(bat.get("power_plugged", False))
                    if plugged:
                        if self._battery_warned_this_cycle:
                            log.debug("Battery plugged in — discharge-cycle warning reset")
                        self._battery_warned_this_cycle = False
                    else:
                        pct = float(bat.get("percent", 100.0))
                        low_thr = float(
                            self.config.get(
                                "battery_low_pct",
                                self.config.get("battery_warn_percent", 20.0),
                            )
                        )
                        if (
                            pct <= low_thr
                            and not self._battery_warned_this_cycle
                            and not self._on_cooldown("battery_low", now, "battery_cooldown_s")
                        ):
                            fallback = self._battery_rotator.next().format(pct=int(pct))
                            candidate = ProactiveEvent(
                                kind="battery_low",
                                prompt=(
                                    f"[PROACTIVE ALERT — 1 short sentence max] Battery is at {int(pct)}% "
                                    "and discharging. Briefly remind the user to plug in."
                                ),
                                fallback_text=fallback,
                                metadata={"percent": pct},
                            )

        # 2. Break / posture / hydration reminder (with slight natural jitter)
        if candidate is None and bool(self.config.get("break_enabled", True)):
            base_interval = float(
                self.config.get(
                    "break_interval_s",
                    float(self.config.get("break_reminder_minutes", 50.0)) * 60.0,
                )
            )
            effective_interval = max(1.0, base_interval + self._break_jitter_offset_s)
            if (
                (now - self._last_fired.get("break", self._session_start)) >= effective_interval
                and not self._on_cooldown("break", now, "break_cooldown_s")
            ):
                mins = max(1, int(round((now - self._session_start) / 60.0)))
                candidate = ProactiveEvent(
                    kind="break",
                    prompt=(
                        f"[PROACTIVE CHECK-IN — 1 short sentence max] The user has been active for "
                        f"~{mins} minutes. Give a brief posture/water/break reminder with zero fluff."
                    ),
                    fallback_text=self._break_rotator.next(),
                    metadata={"active_minutes": mins},
                )

        # 3. Optional long-focus / idle nudge
        if candidate is None and bool(self.config.get("focus_nudge_enabled", True)):
            interval = float(self.config.get("focus_nudge_interval_s", 5400.0))
            if (
                (now - self._last_fired.get("focus_nudge", self._session_start)) >= interval
                and not self._on_cooldown("focus_nudge", now, "focus_nudge_cooldown_s")
            ):
                candidate = ProactiveEvent(
                    kind="focus_nudge",
                    prompt=(
                        "[PROACTIVE CHECK-IN — 1 short sentence max] Long focus block underway. "
                        "Offer one crisp focus check-in without filler."
                    ),
                    fallback_text=self._focus_rotator.next(),
                )

        if candidate is None:
            return None

        delivered = False
        try:
            delivered = bool(self._deliver_fn(candidate))
        except Exception as exc:
            log.debug("Proactive delivery failed for '%s': %s", candidate.kind, exc)

        if delivered:
            with self._lock:
                self._last_fired[candidate.kind] = now
                if candidate.kind == "battery_low":
                    self._battery_warned_this_cycle = True
                elif candidate.kind == "break":
                    self._break_jitter_offset_s = self._pick_break_jitter()
            log.debug("Proactive event delivered: kind=%s", candidate.kind)
            return candidate
        return None

    def _run_loop(self) -> None:
        poll_s = max(1.0, float(self.config.get("poll_interval_s", 15.0)))
        while not self._stop_event.wait(poll_s):
            try:
                self.evaluate_once()
            except Exception as exc:
                log.debug("Proactive poll error isolated: %s", exc)

    def start(self) -> None:
        if not self.enabled:
            log.debug("ProactiveSpeechScheduler disabled by config")
            return
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run_loop,
                daemon=True,
                name="bt-proactive-speech",
            )
            self._thread.start()
        log.debug("ProactiveSpeechScheduler started")

    def stop(self) -> None:
        self._stop_event.set()
        th = self._thread
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=1.0)
        self._thread = None


__all__ = [
    "BREVITY_SYSTEM_RULE",
    "DEFAULT_PROACTIVE_CONFIG",
    "PROACTIVE_ENABLED",
    "ProactiveEvent",
    "ProactiveSpeechScheduler",
    "default_battery_probe",
    "load_proactive_config",
]
