"""
core/sound_cues.py — Cross-platform tactile sci-fi UI sound cues for BT-7274.

Plays lightweight bundled WAV assets from `config/sounds/` non-blockingly on
both Windows (`winsound` / `sounddevice`) and Linux (`sounddevice` / `pw-play` /
`paplay` / `aplay`), respecting the user's `sound_cues_enabled` preference.
"""
from __future__ import annotations

import io
import math
import shutil
import struct
import subprocess
import sys
import threading
import wave
from pathlib import Path

from core.paths import get_sounds_dir
from memory.config_manager import get_sound_cues_enabled

CUE_NAMES = ("hud_open", "hud_close", "capture", "protocol_switch", "alert")


def synthesize_cue_wav(kind: str, sample_rate: int = 22050) -> bytes:
    """Deterministically synthesize a crisp, lightweight sci-fi WAV cue."""
    sr = sample_rate
    frames = bytearray()

    if kind == "hud_open":
        dur = 0.20
        n = int(sr * dur)
        for i in range(n):
            t = i / sr
            f1 = 520.0 + 780.0 * (t / dur) ** 1.4
            f2 = 1040.0 + 1120.0 * (t / dur) ** 1.2
            env = (1.0 - (t / dur) ** 1.7) * min(1.0, t / 0.01)
            val = 0.55 * math.sin(2.0 * math.pi * f1 * t) + 0.45 * math.sin(2.0 * math.pi * f2 * t)
            frames.extend(struct.pack("<h", int(max(-32767, min(32767, val * env * 14000)))))
    elif kind == "hud_close":
        dur = 0.16
        n = int(sr * dur)
        for i in range(n):
            t = i / sr
            f1 = 1020.0 - 520.0 * (t / dur) ** 1.2
            env = (1.0 - (t / dur) ** 1.5) * min(1.0, t / 0.008)
            val = math.sin(2.0 * math.pi * f1 * t)
            frames.extend(struct.pack("<h", int(max(-32767, min(32767, val * env * 12000)))))
    elif kind == "capture":
        dur = 0.13
        n = int(sr * dur)
        for i in range(n):
            t = i / sr
            f = 1320.0 if t < 0.055 else 1760.0
            env = math.exp(-t * 22.0) * min(1.0, t / 0.004)
            val = 0.7 * math.sin(2.0 * math.pi * f * t) + 0.3 * math.sin(2.0 * math.pi * f * 1.5 * t)
            frames.extend(struct.pack("<h", int(max(-32767, min(32767, val * env * 14000)))))
    elif kind == "protocol_switch":
        dur = 0.30
        n = int(sr * dur)
        for i in range(n):
            t = i / sr
            f1 = 440.0 + 660.0 * math.sqrt(t / dur)
            f2 = 880.0 + 880.0 * (t / dur) ** 1.3
            env = (1.0 - (t / dur) ** 1.4) * min(1.0, t / 0.008)
            val = 0.5 * math.sin(2.0 * math.pi * f1 * t) + 0.5 * math.sin(2.0 * math.pi * f2 * t)
            frames.extend(struct.pack("<h", int(max(-32767, min(32767, val * env * 14000)))))
    else:  # "alert"
        dur = 0.28
        n = int(sr * dur)
        for i in range(n):
            t = i / sr
            pulse = 1.0 if (t < 0.11 or t > 0.16) else 0.15
            f = 880.0 if t < 0.14 else 660.0
            env = pulse * (1.0 - (t / dur) ** 1.8) * min(1.0, t / 0.005)
            val = math.sin(2.0 * math.pi * f * t)
            frames.extend(struct.pack("<h", int(max(-32767, min(32767, val * env * 14000)))))

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(frames))
    return buf.getvalue()


def ensure_bundled_sounds(target_dir: Path | None = None) -> list[Path]:
    """Ensure all standard cue WAV files exist in `target_dir` (defaults to config/sounds)."""
    out_dir = target_dir or get_sounds_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for name in CUE_NAMES:
        p = out_dir / f"{name}.wav"
        if not p.exists():
            p.write_bytes(synthesize_cue_wav(name))
        paths.append(p)
    return paths


def _play_wav_bytes(wav_bytes: bytes, wav_path: Path | None = None) -> None:
    if sys.platform == "win32":
        try:
            import winsound
            winsound.PlaySound(wav_bytes, winsound.SND_MEMORY | winsound.SND_ASYNC)  # type: ignore[attr-defined]
            return
        except Exception:
            pass

    # Cross-platform sounddevice playback (Linux / macOS / Windows fallback)
    try:
        import numpy as np
        import sounddevice as sd

        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            sr = wf.getframerate()
            raw = wf.readframes(wf.getnframes())
        arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        sd.play(arr, sr, blocking=False)
        return
    except Exception:
        pass

    # Linux CLI audio fallback when sounddevice unavailable
    if wav_path and wav_path.exists():
        for player in ("pw-play", "paplay", "aplay"):
            if shutil.which(player):
                try:
                    subprocess.Popen(
                        [player, str(wav_path)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    return
                except Exception:
                    continue


def play_cue(kind: str = "hud_open") -> None:
    """Play a UI sound cue asynchronously if sound cues are enabled."""
    try:
        if not get_sound_cues_enabled():
            return
    except Exception:
        pass

    cue = kind if kind in CUE_NAMES else "hud_open"

    def _worker():
        try:
            wav_path = get_sounds_dir() / f"{cue}.wav"
            wav_bytes = wav_path.read_bytes() if wav_path.exists() else synthesize_cue_wav(cue)
            _play_wav_bytes(wav_bytes, wav_path if wav_path.exists() else None)
        except Exception:
            pass

    threading.Thread(target=_worker, daemon=True, name=f"bt-cue-{cue}").start()
