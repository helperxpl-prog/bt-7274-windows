"""
core/audio/ducking_guard.py — Smart TTS Audio Ducking & Active Call/Mic Guard.

Cross-platform & soft-failing:
  - Linux (PipeWire/PulseAudio): `pw-dump` / `pactl list source-outputs` for call detection;
    `wpctl` with `pactl` fallback for volume get/set.
  - Windows: optional `pycaw` (never breaks Linux builds).
  - Skips restoring volume if the user manually adjusted it significantly mid-speech.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
from typing import Callable, Iterator, Optional

log = logging.getLogger("bt7274.audio.ducking_guard")

DEFAULT_DUCK_PCT = 28
_MANUAL_OVERRIDE_DELTA = 10  # percentage points
CALL_APPS = ("vesktop", "discord", "zoom", "teams", "obs", "slack", "signal", "meet", "skype")


def _run_cmd(cmd: list[str], timeout: float = 1.5) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            cmd,
            shell=False,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode == 0, (proc.stdout or "").strip()
    except Exception:
        return False, ""


def detect_linux_call_active(run_fn: Optional[Callable[..., tuple[bool, str]]] = None) -> tuple[bool, str]:
    """Detect active voice/recording apps via `pactl list source-outputs` or `pw-dump`."""
    runner = run_fn or _run_cmd
    own_pid = str(os.getpid())

    if shutil.which("pactl") or run_fn is not None:
        ok, out = runner(["pactl", "list", "source-outputs"])
        if ok and out:
            blocks = re.split(r"Source Output #\d+", out)
            for block in blocks:
                low = block.lower()
                if not low.strip():
                    continue
                if f'process.id = "{own_pid}"' in low or "bt-7274" in low or "bt7274" in low:
                    continue
                for app in CALL_APPS:
                    if app in low:
                        return True, app
                if "application.name" in low:
                    return True, "external_mic"

    if shutil.which("pw-dump") or run_fn is not None:
        ok, out = runner(["pw-dump"])
        if ok and out:
            try:
                nodes = json.loads(out)
                if isinstance(nodes, list):
                    for n in nodes:
                        props = ((n.get("info") or {}).get("props") or {}) if isinstance(n, dict) else {}
                        media_cls = str(props.get("media.class") or "")
                        if media_cls != "Stream/Input/Audio":
                            continue
                        pid = str(props.get("application.process.id") or "")
                        app_name = str(props.get("application.name") or props.get("node.name") or "").lower()
                        if pid == own_pid or "bt-7274" in app_name or "bt7274" in app_name:
                            continue
                        for app in CALL_APPS:
                            if app in app_name:
                                return True, app
                        return True, app_name or "external_mic"
            except Exception:
                pass

    return False, ""


def detect_windows_call_active() -> tuple[bool, str]:
    if sys.platform != "win32":
        return False, ""
    try:
        from pycaw.pycaw import AudioUtilities  # type: ignore

        own_pid = os.getpid()
        for sess in AudioUtilities.GetAllSessions():
            proc = getattr(sess, "Process", None)
            if proc is None:
                continue
            if int(proc.pid) == own_pid:
                continue
            name = str(proc.name() or "").lower()
            if any(app in name for app in CALL_APPS):
                return True, name
    except Exception:
        pass
    return False, ""


def is_call_or_mic_active() -> tuple[bool, str]:
    if sys.platform == "win32":
        return detect_windows_call_active()
    if sys.platform.startswith("linux"):
        return detect_linux_call_active()
    return False, ""


def _linux_get_volume() -> Optional[int]:
    if shutil.which("wpctl"):
        ok, out = _run_cmd(["wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@"])
        if ok:
            m = re.search(r"([0-9]+(?:\.[0-9]+)?)", out)
            if m:
                return max(0, min(100, round(float(m.group(1)) * 100.0)))
    if shutil.which("pactl"):
        ok, out = _run_cmd(["pactl", "get-sink-volume", "@DEFAULT_SINK@"])
        if ok:
            m = re.search(r"(\d+)%", out)
            if m:
                return max(0, min(100, int(m.group(1))))
    return None


def _linux_set_volume(pct: int) -> bool:
    clamped = max(0, min(100, int(pct)))
    if shutil.which("wpctl"):
        ok, _ = _run_cmd(["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", f"{clamped / 100.0:.2f}"])
        if ok:
            return True
    if shutil.which("pactl"):
        ok, _ = _run_cmd(["pactl", "set-sink-volume", "@DEFAULT_SINK@", f"{clamped}%"])
        return ok
    return False


def _windows_get_volume() -> Optional[int]:
    if sys.platform != "win32":
        return None
    try:
        from ctypes import POINTER, cast
        from comtypes import CLSCTX_ALL  # type: ignore
        from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume  # type: ignore

        dev = AudioUtilities.GetSpeakers()
        ep = cast(dev.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None), POINTER(IAudioEndpointVolume))
        return max(0, min(100, round(float(ep.GetMasterVolumeLevelScalar()) * 100.0)))
    except Exception:
        return None


def _windows_set_volume(pct: int) -> bool:
    if sys.platform != "win32":
        return False
    try:
        from ctypes import POINTER, cast
        from comtypes import CLSCTX_ALL  # type: ignore
        from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume  # type: ignore

        dev = AudioUtilities.GetSpeakers()
        ep = cast(dev.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None), POINTER(IAudioEndpointVolume))
        ep.SetMasterVolumeLevelScalar(max(0, min(100, int(pct))) / 100.0, None)
        return True
    except Exception:
        return False


class AudioDuckingGuard:
    """Smoothly ducks system audio while TTS speaks and restores unless user intervened."""

    def __init__(
        self,
        *,
        duck_pct: int = DEFAULT_DUCK_PCT,
        get_volume_fn: Optional[Callable[[], Optional[int]]] = None,
        set_volume_fn: Optional[Callable[[int], bool]] = None,
        call_detect_fn: Optional[Callable[[], tuple[bool, str]]] = None,
        manual_override_delta: int = _MANUAL_OVERRIDE_DELTA,
    ) -> None:
        self.duck_pct = max(5, min(90, int(duck_pct)))
        self._get_vol = get_volume_fn or (_windows_get_volume if sys.platform == "win32" else _linux_get_volume)
        self._set_vol = set_volume_fn or (_windows_set_volume if sys.platform == "win32" else _linux_set_volume)
        self._call_detect = call_detect_fn or is_call_or_mic_active
        self._delta = max(1, int(manual_override_delta))

    def should_silence_tts(self) -> tuple[bool, str]:
        try:
            active, source = self._call_detect()
            return bool(active), source
        except Exception:
            return False, ""

    @contextlib.contextmanager
    def duck_during_speech(self) -> Iterator[dict[str, object]]:
        """Context manager returning status dict `{silenced, ducked, restored, skipped_restore, call_source}`."""
        state: dict[str, object] = {
            "silenced": False,
            "ducked": False,
            "restored": False,
            "skipped_restore": False,
            "call_source": "",
            "original_volume": None,
            "target_volume": None,
        }
        active, source = self.should_silence_tts()
        if active:
            state["silenced"] = True
            state["call_source"] = source
            yield state
            return

        orig: Optional[int] = None
        target: Optional[int] = None
        try:
            orig = self._get_vol()
            state["original_volume"] = orig
            if orig is not None and orig > self.duck_pct:
                target = self.duck_pct
                state["target_volume"] = target
                if self._set_vol(target):
                    state["ducked"] = True
        except Exception as exc:
            log.debug("Audio duck failed softly: %s", exc)

        try:
            yield state
        finally:
            if state["ducked"] and orig is not None and target is not None:
                try:
                    cur = self._get_vol()
                    if cur is not None and abs(cur - target) > self._delta:
                        # User manually changed volume mid-speech — respect their choice.
                        state["skipped_restore"] = True
                    else:
                        state["restored"] = bool(self._set_vol(orig))
                except Exception as exc:
                    log.debug("Audio restore failed softly: %s", exc)


__all__ = [
    "CALL_APPS",
    "DEFAULT_DUCK_PCT",
    "AudioDuckingGuard",
    "detect_linux_call_active",
    "detect_windows_call_active",
    "is_call_or_mic_active",
]
