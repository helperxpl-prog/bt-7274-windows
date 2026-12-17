"""
Text-to-Speech engines for MARK XL.

EdgeTTS     – free Microsoft TTS (internet required, no API key)
Kokoro      – fully offline neural TTS (~330 MB model)
ElevenLabs  – cloud API (API key required, best quality)
"""
from __future__ import annotations

import asyncio
import json
import os
import queue as _queue
import shutil
import subprocess
import sys
import tempfile
import threading
import wave
from pathlib import Path
from typing import Callable, Optional

import numpy as np
try:
    import sounddevice as sd
except Exception as _sd_err:
    sd = None
    print(f"[INFO] sounddevice/PortAudio unavailable in TTS — audio playback disabled ({_sd_err})")

from core.paths import get_user_config_dir, get_user_data_dir, get_voices_dir, resource_path



# USE_TF=0 stops transformers from importing TensorFlow (saves 4-8 s startup).
# Do NOT set USE_TORCH or USE_JAX explicitly — forcing those values breaks
# transformers' lazy-loader on certain versions, causing AutoModel and other
# classes to vanish from the public namespace.  Auto-detection is reliable.
os.environ.setdefault("USE_TF",                 "0")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")


# ---------------------------------------------------------------------------
# Audio playback helpers
# ---------------------------------------------------------------------------

def _to_numpy(samples) -> np.ndarray:
    """Convert samples to float32 numpy array.

    Handles both numpy arrays and PyTorch tensors (Kokoro >= 0.9).

    PyTorch built against numpy 1.x raises RuntimeError('Numpy is not available')
    when numpy 2.x is installed.  The .tolist() fallback always works regardless
    of PyTorch / numpy version pairing.
    """
    if hasattr(samples, "detach"):                  # PyTorch tensor
        t = samples.detach().cpu().float()
        try:
            return t.numpy()                        # fast path (compatible versions)
        except RuntimeError:
            # PyTorch/numpy version mismatch — convert via Python list (always safe)
            return np.asarray(t.tolist(), dtype=np.float32)
    return np.asarray(samples, dtype=np.float32)


def _compress_silence(
    arr: np.ndarray,
    sample_rate: int    = 24_000,
    max_silence_ms: int = 500,    # cap punctuation pauses — keeps natural rhythm
    threshold: float    = 0.003,  # RMS below this = silence; lower = less clipping
) -> np.ndarray:
    """
    Shorten Kokoro's very long punctuation pauses (1-2 s → ≤500 ms).
    Conservative settings preserve natural prosody; only trims extreme pauses.
    """
    max_samp  = int(max_silence_ms * sample_rate / 1000)
    frame_len = 240                   # ~10 ms at 24 kHz
    out: list[np.ndarray] = []
    silent_acc = 0

    for i in range(0, len(arr), frame_len):
        chunk = arr[i : i + frame_len]
        if np.sqrt(np.mean(chunk ** 2) + 1e-12) < threshold:
            silent_acc += len(chunk)
            if silent_acc <= max_samp:
                out.append(chunk)
        else:
            silent_acc = 0
            out.append(chunk)

    return np.concatenate(out) if out else arr


def _play_np(samples, sample_rate: int) -> None:
    """Play float32 mono (or stereo) audio via sounddevice.
    Accepts numpy arrays or PyTorch tensors.
    """
    sd.play(_to_numpy(samples), sample_rate)
    sd.wait()


def _play_audio_bytes(audio_bytes: bytes) -> None:
    """Decode MP3/WAV/OGG bytes and play via sounddevice (uses miniaudio)."""
    import miniaudio
    decoded = miniaudio.decode(
        audio_bytes,
        output_format=miniaudio.SampleFormat.FLOAT32,
        nchannels=1,
    )
    samples = np.array(decoded.samples, dtype=np.float32)
    sd.play(samples, decoded.sample_rate)
    sd.wait()


# ---------------------------------------------------------------------------
# Engines
# ---------------------------------------------------------------------------

class EdgeTTSEngine:
    """Microsoft EdgeTTS – free, requires internet."""

    def __init__(self, voice: str = "en-US-GuyNeural"):
        self.voice = voice

    def speak(self, text: str) -> None:
        loop = asyncio.new_event_loop()
        try:
            audio_bytes = loop.run_until_complete(self._synth(text))
        finally:
            loop.close()
        if audio_bytes:
            _play_audio_bytes(audio_bytes)

    async def _synth(self, text: str) -> bytes:
        import edge_tts
        comm = edge_tts.Communicate(text, self.voice)
        buf  = bytearray()
        async for chunk in comm.stream():
            if chunk["type"] == "audio":
                buf.extend(chunk["data"])
        return bytes(buf)


# ---------------------------------------------------------------------------
# Kokoro import helper — auto-upgrades on version-mismatch errors
# ---------------------------------------------------------------------------

# Errors that indicate the installed kokoro uses old transformers classes
# (AlbertModel, AutoModel) that are no longer exported at the top level.
_KOKORO_COMPAT_ERRORS = ("AlbertModel", "AutoModel", "cannot import name")


def _import_kokoro_pipeline():
    """Import KPipeline, auto-upgrading kokoro if a version mismatch is found.

    Old kokoro (<0.9) imports AlbertModel / AutoModel from transformers.
    Newer transformers versions no longer export these at the top level,
    causing an ImportError.  kokoro>=0.9 removed these dependencies.

    When the error is detected we:
      1. Upgrade kokoro to >=0.9 via pip (silent, background)
      2. Flush stale kokoro entries from sys.modules
      3. Re-import — this time it should succeed
    """
    import sys

    def _try_import():
        from kokoro import KPipeline  # noqa: PLC0415
        return KPipeline

    try:
        return _try_import()
    except Exception as first_err:
        err_msg = str(first_err)
        if not any(marker in err_msg for marker in _KOKORO_COMPAT_ERRORS):
            # Unrelated error (kokoro not installed, etc.)
            raise RuntimeError(
                f"Kokoro import failed: {first_err}\n"
                "Run: pip install kokoro>=0.9 soundfile"
            ) from first_err

        # ── Version mismatch: upgrade kokoro silently and retry ──────────
        print("[TTS] Kokoro/transformers version mismatch detected — upgrading kokoro…")
        import subprocess
        result = subprocess.run(
            [sys.executable, "-m", "pip", "install", "kokoro>=0.9",
             "--upgrade", "--quiet", "--disable-pip-version-check"],
            capture_output=True,
        )
        if result.returncode != 0:
            stderr = result.stderr.decode(errors="replace").strip()
            raise RuntimeError(
                f"Kokoro auto-upgrade failed: {stderr[:200]}\n"
                "Run manually: pip install kokoro>=0.9 soundfile"
            ) from first_err

        # Flush any stale kokoro submodules from the import cache
        stale = [k for k in sys.modules if k == "kokoro" or k.startswith("kokoro.")]
        for key in stale:
            del sys.modules[key]

        print("[TTS] Kokoro upgraded — retrying import…")
        try:
            return _try_import()
        except Exception as retry_err:
            raise RuntimeError(
                f"Kokoro still broken after upgrade: {retry_err}\n"
                "Run manually: pip install --upgrade kokoro transformers"
            ) from retry_err


# Kokoro voice prefix → KPipeline lang_code mapping
_KOKORO_LANG_CODES = {
    "a": "a",   # American English  (af_*, am_*)
    "b": "b",   # British English   (bf_*, bm_*)
    "j": "j",   # Japanese          (jf_*, jm_*)
    "z": "z",   # Mandarin Chinese  (zf_*, zm_*)
    "s": "s",   # Spanish           (sf_*, sm_*)
    "f": "f",   # French            (ff_*, fm_*)
    "h": "h",   # Hindi             (hf_*, hm_*)
    "i": "i",   # Italian           (if_*, im_*)
    "p": "p",   # Brazilian Portuguese
    "r": "r",   # Russian           (rf_*, rm_*)
    "e": "e",   # German            (ef_*, em_*)
}


class KokoroTTSEngine:
    """Fully offline Kokoro neural TTS.

    Model (~330 MB) is downloaded from HuggingFace on first use,
    then cached locally — subsequent starts load from disk.

    Warmup strategy: _init() runs synchronously in the background
    _do_tts() thread (not the UI thread).  After the pipeline loads,
    a dummy inference compiles the PyTorch JIT graph immediately so
    the first real speak() call has zero compilation overhead.
    """

    def __init__(self, voice: str = "af_heart", speed: float = 1.0):
        self.voice     = voice
        self.speed     = speed
        self._pipeline = None
        self._lock     = threading.Lock()
        self._init()   # blocking, but called from background thread

    @property
    def _lang_code(self) -> str:
        prefix = self.voice[0].lower() if self.voice else "a"
        return _KOKORO_LANG_CODES.get(prefix, "a")

    def _init(self) -> None:
        if self._pipeline is not None:
            return

        lang = self._lang_code

        # Prefer GPU — Kokoro on CUDA is ~10x faster than CPU.
        try:
            import torch
            device = "cuda" if torch.cuda.is_available() else "cpu"
            if device == "cpu":
                import os as _os
                n_threads = max(1, min(4, (_os.cpu_count() or 4) // 2))
                try:
                    torch.set_num_threads(n_threads)
                    torch.set_num_interop_threads(2)
                except RuntimeError:
                    pass
                print(
                    f"[TTS] Kokoro on CPU — for faster speech install CUDA PyTorch:\n"
                    "      pip install torch --index-url https://download.pytorch.org/whl/cu118"
                )
        except Exception:
            device = "cpu"

        print(f"[TTS] Kokoro — loading (lang='{lang}', device='{device}')…")

        KPipeline = _import_kokoro_pipeline()

        def _create_pipeline():
            try:
                return KPipeline(lang_code=lang, device=device)
            except TypeError:
                return KPipeline(lang_code=lang)   # older build — no device param

        try:
            self._pipeline = _create_pipeline()
        except Exception as _first_err:
            # Offline flag set but model not cached yet → clear flags and download once.
            # Keywords cover multiple huggingface_hub error message variants across versions.
            _e = str(_first_err).lower()
            _offline_keywords = (
                "offline", "not found", "cache", "localentry",
                "does not exist", "outgoing", "local_files_only",
            )
            if any(k in _e for k in _offline_keywords):
                print("[TTS] Kokoro model not in local cache — downloading (one-time, internet required)…")
                os.environ.pop("HF_HUB_OFFLINE",      None)
                os.environ.pop("TRANSFORMERS_OFFLINE", None)
                os.environ.pop("HF_DATASETS_OFFLINE",  None)
                try:
                    self._pipeline = _create_pipeline()
                except Exception as _dl_err:
                    raise RuntimeError(
                        f"Kokoro model download failed.\n"
                        f"Internet access is required the first time to download the voice model (~330 MB).\n"
                        f"After the first download it runs fully offline.\n"
                        f"Tip: Switch to EdgeTTS (free, no download) in the Configure panel if offline.\n"
                        f"Details: {_dl_err}"
                    ) from _dl_err
            else:
                raise

        print("[TTS] Kokoro compiling (first-time only)…")
        # Warmup: compiles PyTorch JIT graph so first real speak() call is instant.
        try:
            for _ in self._pipeline("hello", voice=self.voice, speed=self.speed):
                pass
            print("[TTS] Kokoro ready.")
        except Exception as e:
            print(f"[TTS] Kokoro warmup warning: {e}")

    def speak(self, text: str) -> None:
        with self._lock:
            if self._pipeline is None:
                self._init()

        # ── Concurrent synthesise + playback ────────────────────────────────
        # Kokoro generates audio chunks lazily.  Without threading, we:
        #   synthesise chunk N → play N → synthesise N+1 → play N+1 …
        # With a producer/consumer pair, chunk N+1 synthesises WHILE chunk N
        # plays, cutting perceived latency by the playback duration of all but
        # the last chunk (typically 1-3 s on multi-sentence responses).
        audio_q: "_queue.Queue[np.ndarray | None]" = _queue.Queue(maxsize=4)
        synth_error: list[Exception] = []

        def _synth():
            try:
                for _, _, audio in self._pipeline(text, voice=self.voice, speed=self.speed):
                    if audio is not None:
                        arr = _to_numpy(audio)
                        arr = _compress_silence(arr)
                        if arr.size > 0:
                            audio_q.put(arr)          # blocks if player is slow (backpressure)
            except Exception as exc:
                synth_error.append(exc)
            finally:
                audio_q.put(None)                     # sentinel → player exits

        synth_thread = threading.Thread(target=_synth, daemon=True)
        synth_thread.start()

        # Player runs in this thread so sd.wait() doesn't block the synth thread.
        while True:
            arr = audio_q.get()
            if arr is None:
                break
            _play_np(arr, 24000)

        synth_thread.join()

        if synth_error:
            raise synth_error[0]


class ElevenLabsTTSEngine:
    """ElevenLabs cloud TTS – API key required."""

    def __init__(self, api_key: str, voice_id: str = "pNInz6obpgDQGcFmaJgB"):
        self.api_key  = api_key
        self.voice_id = voice_id

    def speak(self, text: str) -> None:
        import requests
        headers = {
            "xi-api-key":   self.api_key,
            "Content-Type": "application/json",
        }
        payload = {
            "text":     text,
            "model_id": "eleven_multilingual_v2",
            "voice_settings": {"stability": 0.5, "similarity_boost": 0.75},
        }
        resp = requests.post(
            f"https://api.elevenlabs.io/v1/text-to-speech/{self.voice_id}",
            json=payload, headers=headers, timeout=30,
        )
        resp.raise_for_status()
        _play_audio_bytes(resp.content)


class FishAudioTTSEngine:
    """Fish Audio neural cloud TTS – API key required."""

    def __init__(self, api_key: str = "", voice_id: str = ""):
        self.api_key  = api_key
        self.voice_id = voice_id

    def speak(self, text: str) -> None:
        import requests
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type":  "application/json",
        }
        payload = {
            "text":         text,
            "reference_id": self.voice_id,
            "format":       "mp3",
            "latency":      "normal",
        }
        resp = requests.post(
            "https://api.fish.audio/v1/tts",
            json=payload, headers=headers, timeout=30,
        )
        resp.raise_for_status()
        _play_audio_bytes(resp.content)


class MacSayTTSEngine:
    """macOS native say command – zero latency, completely offline, built into macOS."""

    def __init__(self, voice: str = "Daniel"):
        self.voice = voice

    def speak(self, text: str) -> None:
        try:
            cmd = ["say"]
            if self.voice:
                cmd.extend(["-v", self.voice])
            cmd.append(text)
            subprocess.run(cmd, check=True)
        except Exception as e:
            print(f"[MacSayTTS] Error running say: {e}")


def _find_piper_binary() -> Optional[str]:
    found = shutil.which("piper") or shutil.which("piper.exe")
    if found:
        return found
    exe_name = "piper.exe" if sys.platform == "win32" else "piper"
    for base in (get_user_data_dir() / "piper", get_user_config_dir() / "piper", resource_path("config/piper")):
        cand = base / exe_name
        if cand.is_file():
            return str(cand)
    return None


def _find_piper_model(explicit_path: str = "") -> Optional[Path]:
    if explicit_path:
        p = Path(explicit_path).expanduser()
        if p.is_file():
            return p
    for directory in (get_voices_dir(), get_user_config_dir() / "voices", resource_path("config/voices")):
        if directory.is_dir():
            models = sorted(directory.glob("*.onnx"))
            if models:
                return models[0]
    return None


class PiperTTSEngine:
    """Offline neural TTS via Piper binary + local ONNX voice model."""

    def __init__(self, model_path: str = ""):
        self.binary = _find_piper_binary()
        self.model = _find_piper_model(model_path)
        self._proc: Optional[subprocess.Popen] = None

    @property
    def available(self) -> bool:
        return bool(self.binary and self.model and self.model.is_file())

    def _sample_rate(self) -> int:
        if self.model:
            meta = Path(str(self.model) + ".json")
            if meta.is_file():
                try:
                    data = json.loads(meta.read_text(encoding="utf-8"))
                    sr = int(data.get("audio", {}).get("sample_rate", 22050))
                    if sr > 0:
                        return sr
                except Exception:
                    pass
        return 22050

    def speak(self, text: str) -> None:
        if not self.available or not text.strip():
            return
        sr = self._sample_rate()
        kw: dict = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
        }
        if sys.platform == "win32":
            kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        self._proc = subprocess.Popen(
            [self.binary, "--model", str(self.model), "--output-raw"],
            **kw,
        )
        raw_pcm, _ = self._proc.communicate(input=text.encode("utf-8"), timeout=30)
        rc = self._proc.returncode
        self._proc = None
        if rc != 0 or not raw_pcm:
            return

        if sd is not None:
            samples = np.frombuffer(raw_pcm, dtype=np.int16).astype(np.float32) / 32768.0
            sd.play(samples, sr)
            sd.wait()
            return

        # Fallback if sounddevice unavailable
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
                tmp = tf.name
            with wave.open(tmp, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(sr)
                wf.writeframes(raw_pcm)
            if sys.platform == "win32":
                import winsound
                winsound.PlaySound(tmp, winsound.SND_FILENAME)  # type: ignore[attr-defined]
            else:
                for player in ("pw-play", "paplay", "aplay"):
                    if shutil.which(player):
                        subprocess.run([player, tmp], capture_output=True, check=False)
                        break
        finally:
            if tmp and os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    def stop(self) -> None:
        if self._proc is not None:
            try:
                self._proc.terminate()
            except Exception:
                pass
            self._proc = None


class NativeOSTTSEngine:
    """Zero-dependency offline OS speech synthesis fallback (Windows SAPI5, Linux espeak-ng/spd-say, macOS say)."""

    def __init__(self) -> None:
        self._proc: Optional[subprocess.Popen] = None
        self._linux_bin = (
            shutil.which("spd-say")
            or shutil.which("espeak-ng")
            or shutil.which("espeak")
        )

    @property
    def available(self) -> bool:
        if sys.platform == "win32":
            return True
        if sys.platform == "darwin":
            return bool(shutil.which("say"))
        return bool(self._linux_bin)

    def speak(self, text: str) -> None:
        clean = (text or "").strip()
        if not clean:
            return
        if sys.platform == "win32":
            try:
                import win32com.client  # type: ignore
                sp = win32com.client.Dispatch("SAPI.SpVoice")
                sp.Speak(clean)
                return
            except Exception:
                pass
            try:
                import comtypes.client  # type: ignore
                sp = comtypes.client.CreateObject("SAPI.SpVoice")
                sp.Speak(clean)
                return
            except Exception:
                pass
            safe = clean.replace("'", "''")
            ps = (
                "Add-Type -AssemblyName System.Speech; "
                "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
                f"$s.Speak('{safe}')"
            )
            subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                capture_output=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                timeout=30,
                check=False,
            )
            return

        if sys.platform == "darwin":
            self._proc = subprocess.Popen(["say", clean], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self._proc.wait(timeout=30)
            self._proc = None
            return

        if self._linux_bin:
            cmd = [self._linux_bin]
            if os.path.basename(self._linux_bin) == "spd-say":
                cmd += ["-w", clean]
            else:
                cmd += ["-s", "165", clean]
            self._proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self._proc.wait(timeout=30)
            self._proc = None

    def stop(self) -> None:
        if self._proc is not None:
            try:
                self._proc.terminate()
            except Exception:
                pass
            self._proc = None


class SilentTextOnlyTTSEngine:
    """No-op silent fallback when no local TTS binary/model is available."""

    available = False

    def speak(self, text: str) -> None:
        return


class AutoLocalTTSEngine:
    """Tries Piper TTS -> Native OS TTS -> silent text-only degradation."""

    def __init__(self, piper_model_path: str = ""):
        self._piper = PiperTTSEngine(model_path=piper_model_path)
        self._os_tts = NativeOSTTSEngine()
        if self._piper.available:
            self._active = self._piper
            self.backend_name = "piper"
        elif self._os_tts.available:
            self._active = self._os_tts
            self.backend_name = "os_tts"
        else:
            self._active = SilentTextOnlyTTSEngine()
            self.backend_name = "text_only"

    def speak(self, text: str) -> None:
        self._active.speak(text)

    def stop(self) -> None:
        if hasattr(self._active, "stop"):
            self._active.stop()


def probe_tts_status(config: dict | None = None) -> tuple[str, str, str]:
    """Return (engine_id, health_state, summary) without synthesizing audio."""
    cfg = config or {}
    eng = str(cfg.get("tts_engine", "gemini_live") or "gemini_live").strip().lower()
    if not cfg.get("voice_output_enabled", True):
        return eng, "disabled", "Voice muted (text-only mode)"
    if eng == "gemini_live":
        return eng, "online", "Gemini Live audio stream"
    if eng == "piper":
        p = PiperTTSEngine(model_path=str(cfg.get("piper_model_path") or ""))
        if p.available:
            return eng, "online", f"Piper offline ({p.model.name})"
        return eng, "degraded", "Piper binary/model missing — falling back to OS/text"
    if eng == "local_auto":
        auto = AutoLocalTTSEngine(piper_model_path=str(cfg.get("piper_model_path") or ""))
        if auto.backend_name == "piper":
            return "piper", "online", "Piper neural TTS ready"
        if auto.backend_name == "os_tts":
            return "os_tts", "online", "Native OS speech synthesis ready"
        return "text_only", "degraded", "No local TTS binary found — text-only mode"
    if eng == "os_tts":
        o = NativeOSTTSEngine()
        if o.available:
            return eng, "online", "Native OS speech synthesis ready"
        return eng, "degraded", "OS speech engine unavailable — text-only mode"
    return eng, "online", f"{eng} TTS configured"


# ---------------------------------------------------------------------------
# Thread-safe player wrapper
# ---------------------------------------------------------------------------

class TTSPlayer:
    """
    Wraps any *Engine. Exposes a blocking speak() method
    meant to be called from a dedicated background thread.
    """

    def __init__(self, engine):
        self._engine  = engine
        self._playing = False
        self._lock    = threading.Lock()

    @property
    def is_playing(self) -> bool:
        return self._playing

    def speak(
        self,
        text:     str,
        on_start: Optional[Callable] = None,
        on_done:  Optional[Callable] = None,
    ) -> None:
        """Synthesise and play text. BLOCKING – call from a dedicated thread."""
        try:
            with self._lock:
                self._playing = True
            if on_start:
                on_start()
            self._engine.speak(text)
        except Exception as e:
            print(f"[TTS] Error: {e}")
        finally:
            with self._lock:
                self._playing = False
            if on_done:
                on_done()

    def stop(self) -> None:
        try:
            if sd is not None:
                sd.stop()
        except Exception:
            pass
        if hasattr(self._engine, "stop"):
            try:
                self._engine.stop()
            except Exception:
                pass
        if sys.platform == "darwin":
            try:
                subprocess.run(["killall", "say"], capture_output=True)
            except Exception:
                pass
        with self._lock:
            self._playing = False


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------

def create_tts_player(config: dict) -> TTSPlayer:
    engine_name = (config.get("tts_engine", "local_auto") or "local_auto").strip().lower()
    if engine_name in ("local_auto", "auto", "gemini_live"):
        engine = AutoLocalTTSEngine(piper_model_path=str(config.get("piper_model_path", "")))
    elif engine_name == "piper":
        p = PiperTTSEngine(model_path=str(config.get("piper_model_path", "")))
        engine = p if p.available else AutoLocalTTSEngine()
    elif engine_name == "os_tts":
        o = NativeOSTTSEngine()
        engine = o if o.available else SilentTextOnlyTTSEngine()
    elif engine_name in ("mac_say", "say"):
        voice = config.get("tts_voice", "Daniel")
        engine = MacSayTTSEngine(voice=voice)
    elif engine_name == "kokoro":
        voice = config.get("tts_voice", "af_heart")
        speed = float(config.get("tts_speed", 1.0))
        engine = KokoroTTSEngine(voice=voice, speed=speed)
    elif engine_name == "elevenlabs":
        api_key = config.get("elevenlabs_api_key", "")
        voice_id = config.get("elevenlabs_voice_id") or config.get("tts_voice", "pNInz6obpgDQGcFmaJgB")
        engine = ElevenLabsTTSEngine(api_key=api_key, voice_id=voice_id)
    elif engine_name in ("fish_audio", "fish"):
        api_key = config.get("fish_audio_api_key", "")
        voice_id = config.get("fish_voice_id", "")
        engine = FishAudioTTSEngine(api_key=api_key, voice_id=voice_id)
    else:  # edgetts
        voice = config.get("tts_voice", "en-US-GuyNeural")
        engine = EdgeTTSEngine(voice=voice)
    return TTSPlayer(engine)

