"""
core/self_knowledge.py — Verified, codebase-grounded technical knowledge base
for BT-7274's live Q&A and self-presentation.

Every library name, OS API, threading detail, and algorithm below was verified
directly against `requirements.txt` and live `import` statements in this repo.
Zero unimplemented packages or fabricated benchmarks are included.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional, Sequence


@dataclass(frozen=True)
class SubsystemKnowledge:
    key: str
    label: str
    libraries: tuple[str, ...]
    deep_architecture: str
    keywords: tuple[str, ...]


SELF_KNOWLEDGE: dict[str, SubsystemKnowledge] = {
    "ai_voice": SubsystemKnowledge(
        key="ai_voice",
        label="AI Core and Voice Pipeline",
        libraries=(
            "google-genai SDK for Gemini Live bidirectional audio streaming and REST routing",
            "gemini-helium as the primary default model with thinking_level set to LOW for snappy tool calls",
            "gemini-3.5-flash-lite and gemini-3.8-flash as silent automatic fallback models on 429 or 503",
            "sounddevice (PortAudio) with 16 kHz 16-bit mono PCM mic input and 24 kHz audio playback",
            "numpy and core/echo.py EchoGuard for band-energy echo tail subtraction and adaptive room floor tracking",
            "core/tts.py local fallback chain using Piper or native OS TTS (spd-say, espeak-ng, SAPI, say)",
            "optional openwakeword for offline wake-word gating",
        ),
        deep_architecture=(
            "Live voice uses Gemini Live with AudioTranscriptionConfig (language_codes en-IN and en-US, "
            "custom_vocabulary for app/plugin names, mode SMART) and a 3-tier SDK compatibility fallback. "
            "Turn tuning defaults silence_duration_ms to 950 ms with EchoGuard subtracting recent speaker "
            "output energies across log-spaced bands so residual echo tails do not contaminate transcripts. "
            "On the REST/text routing layer, core/gemini.py tracks a 60-second or Retry-After in-memory cooldown "
            "map per model and buffers pre-first-token chunks so failover from gemini-helium to "
            "gemini-3.5-flash-lite or gemini-3.8-flash happens silently with zero stuttered speech. "
            "Presentation playback and mid-sentence interrupts are coordinated by SpeechStack using a "
            "threading.RLock, monotonic generation_id, and cancel_event so stale callbacks never overlap."
        ),
        keywords=(
            "ai", "voice", "gemini", "helium", "flash", "lite", "429", "quota",
            "fallback", "rate limit", "model", "models", "stt", "speech", "tts",
            "audio", "mic", "microphone", "echo", "vad", "silence", "sounddevice",
            "portaudio", "piper", "google-genai", "live api", "interrupt", "resume",
        ),
    ),
    "gestures_vision": SubsystemKnowledge(
        key="gestures_vision",
        label="Vision and Hand Gestures",
        libraries=(
            "opencv-contrib-python (cv2) for thread-safe shared webcam capture via core/camera_manager.py",
            "mediapipe (Tasks HandLandmarker with legacy mp.solutions.hands fallback) for 21-point hand landmarks",
            "OneEuroFilter and adaptive EMA smoothing (alpha 0.32 with 3 px grab deadzone) in core/gesture_tracker.py",
            "mss and Pillow (PIL) for in-memory desktop screen capture and JPEG resizing",
            "PyQt6 translucent overlay in core/vision/selection_overlay.py for Point-to-Ask box selection",
            "Linux Wayland spectacle fallback and ydotool/XWayland input dispatch",
        ),
        deep_architecture=(
            "A single shared cv2.VideoCapture daemon stream serves both hand gestures and Pilot Lock so "
            "the app never opens duplicate camera handles. Landmark distances are normalized by palm_size "
            "(distance from wrist landmark 0 to middle MCP landmark 9, skipping degenerate frames below 1e-4) "
            "so pinch ratios stay distance-invariant across camera distances. Pinch-drag uses hysteresis "
            "(enter 0.30, exit 0.44) with 3-frame enter/exit debounce, failsafe mouseUp release after more "
            "than 2 dropped frames, and an 8-frame debounce plus 600 ms cooldown on Show Desktop. "
            "A threading.Lock-protected GESTURE_STATE snapshot is injected into AI turns only when fresh "
            "(< 1.0 s), with zero chat UI spam. Point-to-Ask uses a 3-finger pinch to draw a desktop crop "
            "region and strictly sends only cropped desktop pixels (never the webcam frame)."
        ),
        keywords=(
            "gesture", "gestures", "hand", "hands", "mediapipe", "opencv", "cv2",
            "webcam", "camera", "pinch", "cursor", "scroll", "ema", "one euro",
            "oneeuro", "hysteresis", "debounce", "palm", "landmark", "landmarks",
            "point to ask", "point-to-ask", "selection", "crop", "mss", "pillow",
            "pil", "spectacle", "ydotool", "vision", "jitter",
        ),
    ),
    "pilot_lock": SubsystemKnowledge(
        key="pilot_lock",
        label="Pilot Lock Security",
        libraries=(
            "opencv-contrib-python (cv2) FaceDetectorYN with local YuNet ONNX face detection model",
            "opencv-contrib-python (cv2) FaceRecognizerSF with local SFace ONNX face recognition model",
            "numpy for feature arrays and cosine similarity scoring (default threshold 0.40)",
            "Python threading (dedicated daemon worker thread + threading.Lock-protected PilotState snapshot)",
        ),
        deep_architecture=(
            "Pilot Lock runs entirely on CPU with pure OpenCV ONNX models (YuNet detector plus SFace "
            "recognizer) on a decoupled daemon worker thread so inference latency never blocks the "
            "MediaPipe gesture loop or Qt UI thread. It reuses the existing shared camera feed without "
            "opening a second VideoCapture handle, binds the first verified pilot face into PilotState, "
            "and uses hand-to-face spatial binding so bystanders entering the frame cannot hijack cursor "
            "or gesture controls. It is 100 percent offline with zero cloud face uploads or biometric telemetry."
        ),
        keywords=(
            "pilot lock", "pilot", "face", "face recognition", "face verification",
            "yunet", "sface", "facedetectoryn", "facerecognizersf", "cosine",
            "onnx", "spatial", "binding", "bystander", "security", "privacy",
            "offline", "separate thread", "worker thread", "pilotstate",
        ),
    ),
    "window_plugins": SubsystemKnowledge(
        key="window_plugins",
        label="Active-Window Awareness and Plugins",
        libraries=(
            "core/screen_context.py with 0.75 s TTL cache and < 150 ms OS subprocess timeouts",
            "pyautogui, pyperclip, pygetwindow, and Playwright for desktop and browser automation",
            "requests and beautifulsoup4 for lightweight HTTP and HTML parsing",
            "ddgs (DuckDuckGo search), youtube-transcript-api, python-docx, python-pptx, openpyxl, pypdf, pdfplumber",
            "core/os_launcher.py unified cross-OS launcher (Linux .desktop/Flatpak/Snap/gtk-launch/krunner qdbus6, Windows Start Menu/WindowsApps/os.startfile/PowerShell UWP, macOS .app/open -a)",
            "core/platform adapters calling native OS tools (kdotool/pactl/brightnessctl on Linux Wayland, pywinauto/pycaw/pywin32/comtypes on Windows)",
        ),
        deep_architecture=(
            "Deictic cues like this window, that error, or here trigger lightweight active-window title "
            "and recent-window context injection without spamming screenshots on every turn; compressed "
            "JPEG screenshots (max 1280 px, quality 70, in-memory) attach only on visual inspection cues, "
            "with automatic text-only retry if a fallback model rejects images. Active plugins include "
            "window_control, browser_control (tab and URL management with duplicate-tab rate-limit guards), "
            "media_control, vesktop_messenger, and bt_tactical_suite (cross-platform system actions routed "
            "through core/platform). Custom skills load progressively from SKILL.md using PyYAML."
        ),
        keywords=(
            "plugin", "plugins", "window", "active window", "screen context",
            "launch", "launcher", "open_app", "apps", "krunner", "gtk-launch", "os_launcher",
            "browser", "tab", "tabs", "vesktop", "discord", "tactical",
            "automation", "playwright", "pyautogui", "pygetwindow", "pyperclip",
            "kdotool", "skills", "skill", "yaml", "pyyaml", "documents", "docx",
            "pptx", "xlsx", "pdf",
        ),
    ),
    "ui_media": SubsystemKnowledge(
        key="ui_media",
        label="HUD Interface and Live OS Media Player",
        libraries=(
            "PyQt6 and QPainter for the holographic animated face and frameless HUD (no OpenGL or GPU required)",
            "numpy for procedural avatar posing and viseme frame calculations",
            "jeepney (pure-Python D-Bus client) with playerctl and gdbus fallback for Linux MPRIS2 media sync",
            "winrt-Windows.Media.Control and winrt-Windows.Storage.Streams for Windows SMTC media sync",
            "psutil and pynvml for CPU, RAM, battery, and NVIDIA GPU telemetry",
        ),
        deep_architecture=(
            "The UI runs on PyQt6 with the animated face drawn in software using QPainter and posed via "
            "numpy from scheduled 20 ms viseme frames synchronized to audio playback latency. "
            "core/media_controller.py abstracts live OS media playback cleanly: on Linux it uses jeepney "
            "over D-Bus for zero-subprocess MPRIS2 polling with playerctl and gdbus fallbacks; on Windows "
            "it uses WinRT SMTC APIs with VK_MEDIA key fallback. System telemetry reads psutil and optional "
            "pynvml so missing GPU sensors degrade silently."
        ),
        keywords=(
            "ui", "hud", "pyqt", "pyqt6", "qt", "qpainter", "avatar", "face rendering",
            "viseme", "media player", "mpris", "mpris2", "dbus", "d-bus", "jeepney",
            "playerctl", "smtc", "winrt", "psutil", "pynvml", "gpu", "battery",
            "telemetry", "widget",
        ),
    ),
    "architecture_reliability": SubsystemKnowledge(
        key="architecture_reliability",
        label="Reliability, Security and Cross-Platform Packaging",
        libraries=(
            "cryptography for local secret encryption in core/secrets_store.py",
            "PyInstaller (.spec and build_windows.py) plus Inno Setup for standalone Windows and Linux packaging",
            "Python threading (RLock, Event, monotonic generation_id) paired with asyncio TaskGroup for Gemini Live",
            "Python logging (rotating session log via core/session_logger.py) separated from chat UI output",
        ),
        deep_architecture=(
            "BT-7274 runs a hybrid concurrency model: PyQt6 on the main GUI thread, an asyncio event loop "
            "for Gemini Live bidirectional streaming and tool calls, and isolated daemon threads for camera "
            "capture, Pilot Lock ONNX inference, proactive checks, and SpeechStack beat playback. "
            "Every optional binary or hardware dependency is fault-isolated behind structured fallbacks so a "
            "missing webcam, Wayland quirk, or API quota limit never crashes the core loop. Secrets are "
            "encrypted locally via cryptography, and internal diagnostics go solely to DEBUG logs."
        ),
        keywords=(
            "architecture", "reliability", "thread", "threading", "threads",
            "asyncio", "async", "lock", "rlock", "generation_id", "race condition",
            "pyinstaller", "inno setup", "packaging", "exe", "build", "windows",
            "linux", "wayland", "x11", "cryptography", "secrets", "logging",
            "fault isolation", "crash", "fallback",
        ),
    ),
}

_CHAPTER_TO_KNOWLEDGE: dict[str, str] = {
    "intro": "architecture_reliability",
    "ai_voice_brain": "ai_voice",
    "gestures_vision": "gestures_vision",
    "pilot_lock": "pilot_lock",
    "context_plugins": "window_plugins",
    "architecture_closing": "architecture_reliability",
    "quick_intro": "full_stack",
}

_FULL_STACK_RE = re.compile(
    r"\b(?:all\s+libraries|what\s+libraries|which\s+libraries|tech\s+stack|stack|"
    r"dependencies|packages|requirements|what\s+do\s+you\s+run\s+on|built\s+with)\b",
    re.I,
)


def _format_entry(entry: SubsystemKnowledge) -> str:
    libs = "; ".join(entry.libraries)
    return (
        f"SUBSYSTEM: {entry.label}\n"
        f"VERIFIED LIBRARIES & OS APIS: {libs}\n"
        f"ARCHITECTURE: {entry.deep_architecture}"
    )


def format_full_stack_summary() -> str:
    """Compact verified tech-stack overview across all subsystems."""
    lines = ["VERIFIED FULL-STACK LIBRARY INVENTORY:"]
    for entry in SELF_KNOWLEDGE.values():
        short_libs = ", ".join(lib.split(" for ")[0].split(" with ")[0] for lib in entry.libraries[:4])
        lines.append(f"- {entry.label}: {short_libs}")
    return "\n".join(lines)


def get_relevant_knowledge(
    query: str,
    active_chapter: Optional[str] = None,
    *,
    max_entries: int = 2,
) -> str:
    """Retrieve verified deep technical dossier(s) matching `query` and/or `active_chapter`."""
    raw = str(query or "").strip().lower()
    if raw and _FULL_STACK_RE.search(raw):
        parts = [format_full_stack_summary()]
        # Also include active chapter detail if user asked "what libraries does THAT use?"
        mapped = _CHAPTER_TO_KNOWLEDGE.get(active_chapter or "")
        if mapped and mapped in SELF_KNOWLEDGE:
            parts.append(_format_entry(SELF_KNOWLEDGE[mapped]))
        return "\n\n".join(parts)

    scores: list[tuple[int, str]] = []
    for key, entry in SELF_KNOWLEDGE.items():
        score = 0
        for kw in entry.keywords:
            if re.search(rf"\b{re.escape(kw)}\b", raw):
                score += 2 if " " in kw else 1
        if score > 0:
            scores.append((score, key))

    scores.sort(key=lambda x: x[0], reverse=True)
    selected_keys: list[str] = [k for _, k in scores[:max_entries]]

    # Pronoun/active-chapter grounding ("how does THAT work?", "what library does THAT use?")
    mapped_active = _CHAPTER_TO_KNOWLEDGE.get(active_chapter or "")
    if mapped_active and mapped_active in SELF_KNOWLEDGE and mapped_active not in selected_keys:
        if not selected_keys or re.search(r"\b(?:that|this|it|that one|this part)\b", raw):
            selected_keys.insert(0, mapped_active)
            selected_keys = selected_keys[:max_entries]

    if not selected_keys:
        return ""
    return "\n\n".join(_format_entry(SELF_KNOWLEDGE[k]) for k in selected_keys)


def build_runtime_qa_context(
    *,
    query: str,
    active_chapter_id: Optional[str] = None,
    active_chapter_label: str = "",
    last_spoken_beat: str = "",
    previous_spoken_beat: str = "",
    recent_turns: Optional[Sequence[str]] = None,
) -> str:
    """Build structured runtime Q&A context injected on interrupts and technical questions."""
    blocks: list[str] = []

    # Action-first guard: never bury OS/app/media/window action commands under
    # architecture essays when no presentation is active.
    if not (active_chapter_label or last_spoken_beat or previous_spoken_beat):
        try:
            from core.presentation_script import is_action_command
            if is_action_command(query):
                return ""
        except Exception:
            pass

    if active_chapter_label or last_spoken_beat or previous_spoken_beat:
        pres_lines = ["[ACTIVE PRESENTATION CONTEXT]"]
        if active_chapter_label:
            pres_lines.append(f"currently_presenting_chapter: {active_chapter_label}")
        if last_spoken_beat:
            pres_lines.append(f"last_spoken_beat: {last_spoken_beat}")
        if previous_spoken_beat:
            pres_lines.append(f"previous_spoken_beat: {previous_spoken_beat}")
        pres_lines.append(
            "Resolve pronouns like 'that', 'this', or 'it' directly against last_spoken_beat "
            "and currently_presenting_chapter."
        )
        blocks.append("\n".join(pres_lines))

    if recent_turns:
        trimmed = [str(t).strip() for t in recent_turns[-6:] if str(t).strip()]
        if trimmed:
            blocks.append("[RECENT CONVERSATION]\n" + "\n".join(trimmed))

    knowledge = get_relevant_knowledge(query, active_chapter=active_chapter_id)
    if knowledge:
        blocks.append(f"[VERIFIED SELF-KNOWLEDGE]\n{knowledge}")

    return "\n\n".join(blocks)


__all__ = [
    "SELF_KNOWLEDGE",
    "SubsystemKnowledge",
    "build_runtime_qa_context",
    "format_full_stack_summary",
    "get_relevant_knowledge",
]
