"""
core/presentation_script.py — Easily editable chaptered live-presentation
script, quick pitch, chapter-aware resume bridges, and natural voice/text
navigation triggers for BT-7274.

Every capability referenced below has been verified in the actual codebase:
  - AI & Voice: Gemini Live bidirectional voice + `gemini-helium` default
    routing with silent fallback to `gemini-3.5-flash-lite` and
    `gemini-3.8-flash` on quota/rate limits (`core/gemini.py`).
  - Vision & Gestures: Single-hand MediaPipe tracking with palm-size
    normalization, stabilized cursor & pinch-drag, atomic `[GESTURE_STATE]`
    bridge (`core/gesture_tracker.py`), and Point-to-Ask desktop screen
    region capture (`core/vision/point_to_ask.py`).
  - Pilot Lock: Decoupled local face recognition on a dedicated worker thread
    (`core/pilot_verifier.py`, `PilotState`) with hand-to-face spatial
    binding — 100% offline with zero cloud face telemetry.
  - Context & Plugins: Real-time active-window awareness
    (`core/screen_context.py`), live OS-synced Media Player (MPRIS2 / SMTC,
    `core/media_controller.py`), and plugins (`window_control`,
    `browser_control`, `media_control`, `vesktop_messenger`,
    `bt_tactical_suite`).

Edit the beat texts directly below before your demo — keep each beat concise
(15–25 words) and markdown-free for natural TTS pacing.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class PresentationChapter:
    chapter_id: str
    label: str
    beats: tuple[str, ...]
    transition: str = ""
    aliases: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# Full Chaptered Presentation (edit freely for your live demo)
# ---------------------------------------------------------------------------

PRESENTATION_CHAPTERS: tuple[PresentationChapter, ...] = (
    PresentationChapter(
        chapter_id="intro",
        label="Identity and Mission",
        aliases=("intro", "introduction", "overview", "mission", "identity", "yourself"),
        transition="Starting from the top.",
        beats=(
            "I'm BT-7274, a native desktop AI co-pilot designed to run smoothly on both Linux Wayland and Windows.",
            "Instead of trapping you in a chat box, I connect directly to your screen, microphone, webcam, and desktop controls.",
            "Everything stays fast, grounded, and natural to talk to—whether you're working daily or running a live demo.",
        ),
    ),
    PresentationChapter(
        chapter_id="ai_voice_brain",
        label="AI Core and Voice Pipeline",
        aliases=(
            "ai", "voice", "brain", "ai core", "ai architecture", "voice pipeline",
            "gemini", "helium", "fallback", "model", "models", "routing",
        ),
        transition="Next up is the voice and reasoning pipeline.",
        beats=(
            "Live voice runs through the google-genai SDK over Gemini Live bidirectional audio, captured and played via sounddevice and PortAudio.",
            "Audio transcription runs with explicit language codes and custom app vocabulary, while EchoGuard uses numpy band-energy subtraction to stop echo tails.",
            "On the routing layer, I default to Gemini Helium with low thinking latency and silently fail over to Gemini 3.5 Flash Lite and Gemini 3.8 Flash on 429 limits.",
            "Because failover tracks 60-second cooldowns and buffers pre-first-token chunks, you never hear error apologies or stuttered mid-sentence restarts.",
        ),
    ),
    PresentationChapter(
        chapter_id="gestures_vision",
        label="Vision and Hand Gestures",
        aliases=(
            "gesture", "gestures", "gesture system", "hand gestures", "vision",
            "computer vision", "mediapipe", "point to ask", "screen capture",
        ),
        transition="Moving on to computer vision and hand control.",
        beats=(
            "Hand tracking pairs OpenCV shared camera frames with MediaPipe twenty-one landmark extraction, normalized by palm size so pinches work at any distance.",
            "Cursor movement passes through a One Euro filter and adaptive EMA smoothing with hysteresis and frame debouncing to prevent jitter and stuck clicks.",
            "When you speak, an atomic gesture state snapshot tells me whether you're dragging a window without spamming the chat feed.",
            "Point-to-Ask adds a three-finger pinch over a translucent PyQt6 overlay, cropping strictly desktop pixels via mss and Pillow—or spectacle on Wayland.",
        ),
    ),
    PresentationChapter(
        chapter_id="pilot_lock",
        label="Pilot Lock Security",
        aliases=(
            "pilot lock", "pilot", "lock", "security", "face", "face recognition",
            "spatial binding", "verification", "bystander", "privacy",
        ),
        transition="Now for Pilot Lock security.",
        beats=(
            "Pilot Lock uses OpenCV FaceDetectorYN with the local YuNet detector and FaceRecognizerSF with the SFace recognizer, scored via numpy cosine similarity.",
            "It runs on a decoupled daemon worker thread updating a lock-protected PilotState snapshot, so face inference never stalls the MediaPipe gesture loop.",
            "Once your face is verified, spatial binding ties control strictly to your bound hand so bystanders cannot hijack the cursor.",
            "Everything runs one hundred percent offline on CPU, with zero face images or biometric telemetry ever leaving your machine.",
        ),
    ),
    PresentationChapter(
        chapter_id="context_plugins",
        label="Active-Window Awareness and Plugins",
        aliases=(
            "plugin", "plugins", "context", "active window", "automation",
            "desktop automation", "media", "vesktop", "tactical suite", "browser",
        ),
        transition="Next is desktop context and automation plugins.",
        beats=(
            "Active-window awareness caches window titles quickly with sub-150-millisecond OS lookups and attaches compressed JPEG screenshots only for visual questions.",
            "Automation plugins run via pyautogui, pygetwindow, pyperclip, and Playwright covering window control, browser tab control, media control, Vesktop messaging, and the tactical suite.",
            "Live OS media sync uses jeepney over D-Bus for MPRIS2 on Linux with playerctl fallback, and WinRT SMTC APIs on Windows.",
            "Modular skills load progressively from YAML frontmatter using PyYAML, so idle prompts stay fast and focused.",
        ),
    ),
    PresentationChapter(
        chapter_id="architecture_closing",
        label="Reliability and Closing",
        aliases=(
            "architecture", "reliability", "closing", "summary", "wrap up",
            "packaging", "fault isolation", "stability",
        ),
        transition="Wrapping up with reliability and architecture.",
        beats=(
            "The interface runs on PyQt6 with QPainter software rendering for my animated face, paired with psutil and pynvml telemetry and cryptography secret storage.",
            "Concurrency cleanly splits PyQt6 on the main thread, asyncio for Gemini Live, and daemon threads for vision, Pilot Lock, and SpeechStack.",
            "It packages with PyInstaller and Inno Setup across EndeavourOS Linux Wayland and Windows from one fault-isolated Python codebase.",
            "That's the full tour—feel free to interrupt anytime or ask about any specific library or design decision.",
        ),
    ),
)

CHAPTER_BY_ID: dict[str, PresentationChapter] = {
    ch.chapter_id: ch for ch in PRESENTATION_CHAPTERS
}

# Short casual pitch for "introduce yourself" / "quick intro"
QUICK_PITCH_BEATS: tuple[str, ...] = (
    "I'm BT-7274, a native desktop AI co-pilot for Linux and Windows built around voice, vision, and real OS automation.",
    "I run Gemini Live voice with automatic Gemini Helium fallback, palm-normalized single-hand gestures, and Point-to-Ask screen cropping.",
    "Pilot Lock verifies your face locally offline so bystanders can't hijack controls, while modular plugins manage windows, tabs, media, and Vesktop.",
    "Jump in with a question anytime—I'll answer straight and pick right back up.",
)

# Varied chapter-aware resume bridge templates
CHAPTER_RESUME_BRIDGES: tuple[str, ...] = (
    "Picking back up on {chapter_label}—",
    "Anyway, back to {chapter_label}—",
    "Continuing where we left off on {chapter_label}—",
    "Right, returning to {chapter_label}—",
    "Let's jump back into {chapter_label}—",
)


# ---------------------------------------------------------------------------
# Queue builders
# ---------------------------------------------------------------------------

def build_chapter_queue(
    chapter_ids: Optional[tuple[str, ...] | list[str]] = None,
    *,
    include_transitions: bool = True,
) -> list[tuple[str, str, str]]:
    """Build ordered `(chapter_id, chapter_label, beat_text)` queue items."""
    selected = (
        [CHAPTER_BY_ID[cid] for cid in chapter_ids if cid in CHAPTER_BY_ID]
        if chapter_ids is not None
        else list(PRESENTATION_CHAPTERS)
    )
    queue: list[tuple[str, str, str]] = []
    for idx, ch in enumerate(selected):
        beats = list(ch.beats)
        if include_transitions and idx > 0 and ch.transition and beats:
            beats[0] = f"{ch.transition} {beats[0]}"
        for b in beats:
            queue.append((ch.chapter_id, ch.label, b))
    return queue


def build_quick_pitch_queue() -> list[tuple[str, str, str]]:
    """Build the 4-beat casual self-intro queue."""
    return [("quick_intro", "Quick Intro", b) for b in QUICK_PITCH_BEATS]


# ---------------------------------------------------------------------------
# Natural voice/text intent & navigation parsers
# ---------------------------------------------------------------------------

_PUNCT_RE = re.compile(r"[^\w\s'-]+")
_WS_RE = re.compile(r"\s+")


def _norm(text: str) -> str:
    cleaned = _PUNCT_RE.sub(" ", str(text or "").lower())
    return _WS_RE.sub(" ", cleaned).strip()


def resolve_chapter_id(text: str) -> Optional[str]:
    """Match a spoken/typed topic phrase to the closest presentation chapter_id."""
    n = _norm(text)
    if not n:
        return None
    # Match longest alias first so "pilot lock" beats "pilot" and "ai architecture" beats "ai"
    best: tuple[int, str] | None = None
    for ch in PRESENTATION_CHAPTERS:
        for alias in (ch.label.lower(), ch.chapter_id.replace("_", " "),) + ch.aliases:
            a = _norm(alias)
            if not a:
                continue
            if re.search(rf"\b{re.escape(a)}\b", n):
                cand = (len(a), ch.chapter_id)
                if best is None or cand[0] > best[0]:
                    best = cand
    return best[1] if best else None


_FULL_PRES_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bpresent\s+yourself\b", re.I),
    re.compile(r"\bstart\s+(?:the\s+)?presentation\b", re.I),
    re.compile(r"\bgive\s+(?:us\s+)?(?:a\s+|the\s+)?presentation\b", re.I),
    re.compile(r"\bwalk\s+(?:us|me)\s+through\s+(?:everything|the\s+(?:whole\s+)?app|your\s+app)\b", re.I),
    re.compile(r"\bexplain\s+every\s+part\s+of\s+(?:your\s+app|yourself)\b", re.I),
    re.compile(r"\bfull\s+(?:self[- ]?)?presentation\b", re.I),
)

_QUICK_INTRO_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bintroduce\s+yourself\b", re.I),
    re.compile(r"\bquick\s+intro(?:duction)?\b", re.I),
    re.compile(r"\bwhat\s+can\s+you\s+do\b", re.I),
    re.compile(r"\btell\s+me\s+about\s+yourself\b", re.I),
)

_CHAPTER_DEEP_DIVE_RE = re.compile(
    r"\b(?:explain|present|walk\s+(?:(?:us|me)\s+)?through|tell\s+(?:(?:us|me)\s+)?about|deep\s+dive\s+(?:on|into))\b",
    re.I,
)

_JUMP_RE = re.compile(
    r"\b(?:jump\s+to|skip\s+to|go\s+to|move\s+to|switch\s+to|talk\s+about)\s+(.+)",
    re.I,
)

_STOP_PHRASES: frozenset[str] = frozenset({
    "stop",
    "never mind",
    "nevermind",
    "that's enough",
    "thats enough",
    "end presentation",
    "stop presentation",
    "cancel",
    "drop it",
    "forget it",
})

_SKIP_PHRASES: frozenset[str] = frozenset({
    "skip",
    "next",
    "next section",
    "next part",
    "next chapter",
    "skip section",
    "skip chapter",
})

_PAUSE_PHRASES: frozenset[str] = frozenset({
    "pause",
    "hold on",
    "pause presentation",
    "wait a second",
})

_RESUME_PHRASES: frozenset[str] = frozenset({
    "continue",
    "resume",
    "go on",
    "keep going",
    "carry on",
    "resume presentation",
})

_REPEAT_PHRASES: frozenset[str] = frozenset({
    "repeat that",
    "say that again",
    "repeat",
    "one more time",
})


_QUESTION_LEAD_RE = re.compile(
    r"\b(?:what|why|how|which|where|when|who|whom|whose|can you|could you|do you|does|did|"
    r"is|are|was|were|will|would|should|library|libraries|package|packages|code|algorithm|"
    r"separate thread|difference)\b",
    re.I,
)

_EXPLICIT_CONTROL_PREFIXES: tuple[str, ...] = (
    "jump to ", "skip to ", "go to ", "move to ", "switch to ", "talk about ",
    "start presentation", "start the presentation", "present yourself",
    "end presentation", "stop presentation", "pause presentation", "resume presentation",
)


_ACTION_CMD_RE = re.compile(
    r"^\s*(?:please\s+|bt\s+)?(?:"
    r"open|launch|start\s+(?!the\s+presentation\b|presentation\b)|close|quit|kill|"
    r"minimize|maximize|switch\s+(?:to|window|tab)|focus|mute|unmute|volume|"
    r"play|send\s+(?:a\s+)?message|search|screenshot|take\s+a\s+screenshot|type|"
    r"(?:pause|stop|resume|skip)\s+(?:music|media|song|track|video|audio|spotify|youtube|playback|this\s+song|the\s+song)"
    r")\b",
    re.I,
)


def is_action_command(text: str) -> bool:
    """Return True for clear local OS/app/media/window action commands."""
    raw = str(text or "").strip()
    if not raw:
        return False
    return bool(_ACTION_CMD_RE.search(raw))


def is_genuine_question(text: str) -> bool:
    """Return True when `text` is a real question that MUST go to the LLM."""
    raw = str(text or "").strip()
    if not raw:
        return False
    n = _norm(raw)
    if not n:
        return False
    # Never treat exact single/short control words as questions
    if n in _STOP_PHRASES or n in _SKIP_PHRASES or n in _PAUSE_PHRASES or n in _RESUME_PHRASES or n in _REPEAT_PHRASES:
        return False
    if any(n.startswith(p) for p in _EXPLICIT_CONTROL_PREFIXES):
        return False
    if "?" in raw:
        return True
    if _QUESTION_LEAD_RE.search(n):
        return True
    # Any longer freeform utterance (> 5 words) without an explicit control prefix goes to LLM
    if len(n.split()) > 5:
        return True
    return False


def parse_presentation_trigger(text: str) -> Optional[tuple[str, Optional[str]]]:
    """Detect whether `text` asks to start a presentation or chapter deep dive.

    Strictly avoids hijacking genuine questions (e.g. "Why do you explain gestures?").
    """
    raw = str(text or "").strip()
    if not raw:
        return None
    if any(p.search(raw) for p in _FULL_PRES_PATTERNS):
        return ("full", None)
    if any(p.search(raw) for p in _QUICK_INTRO_PATTERNS):
        return ("quick", None)
    # Never hijack real questions into canned chapter scripts
    if is_genuine_question(raw):
        return None
    if _CHAPTER_DEEP_DIVE_RE.search(raw):
        cid = resolve_chapter_id(raw)
        if cid is not None:
            return ("chapter", cid)
    return None


def parse_presentation_control(text: str) -> Optional[tuple[str, Optional[str]]]:
    """Detect explicit voice navigation commands for an active/paused presentation.

    Strictly refuses to hijack action commands ("pause music", "stop music",
    "skip song", "resume spotify") or genuine questions.
    """
    raw = str(text or "").strip()
    n = _norm(raw)
    if not n:
        return None

    # Action commands ALWAYS go to the tool-calling pipeline
    if is_action_command(raw):
        return None

    # Allow explicit jump-to-chapter commands first
    jm = _JUMP_RE.search(n)
    if jm and not is_genuine_question(raw):
        cid = resolve_chapter_id(jm.group(1))
        if cid is not None:
            return ("jump", cid)

    # Exact matches always win
    if n in _STOP_PHRASES:
        return ("stop", None)
    if n in _REPEAT_PHRASES:
        return ("repeat", None)
    if n in _PAUSE_PHRASES:
        return ("pause", None)
    if n in _RESUME_PHRASES:
        return ("resume", None)
    if n in _SKIP_PHRASES:
        return ("skip", None)

    return None


__all__ = [
    "CHAPTER_BY_ID",
    "CHAPTER_RESUME_BRIDGES",
    "PRESENTATION_CHAPTERS",
    "PresentationChapter",
    "QUICK_PITCH_BEATS",
    "build_chapter_queue",
    "build_quick_pitch_queue",
    "is_action_command",
    "is_genuine_question",
    "parse_presentation_control",
    "parse_presentation_trigger",
    "resolve_chapter_id",
]
