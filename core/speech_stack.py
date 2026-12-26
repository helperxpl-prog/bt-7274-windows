"""
core/speech_stack.py — Thread-safe Chaptered Interrupt-and-Resume Conversation
Stack for BT-7274.

Design guarantees:
  - Protected by `threading.RLock`, a monotonic `generation_id: int`, and a
    `threading.Event` cancel token (`cancel_event`).
  - Every beat playback, inter-beat pause (`1.5–2.2 s`), inter-chapter pause
    (`2.5–3.0 s`), and post-Q&A resume timer captures its `generation_id` at
    start and aborts immediately if `current_generation_id != captured`.
  - Uses `cancel_event.wait(timeout)` exclusively (never `time.sleep()`).
  - Smart early/late beat re-queue: if interrupted `< 40%` through estimated
    spoken duration OR `< 2.0 s` elapsed, re-queue the cut-off beat at the
    front; otherwise advance cleanly so it doesn't repeat awkwardly.
  - Voice navigation commands: stop, skip chapter, pause/resume, repeat last
    interrupted beat, and jump to any chapter topic.
  - Chapter-aware resume bridge phrases parameterized by `{chapter_label}`.
  - TTL expiry defaults to `120.0 s` and is suspended while `paused == True`.
  - All state transitions log strictly at DEBUG to `bt7274.speech_stack`.
"""
from __future__ import annotations

import logging
import random
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional, Sequence

from core.persona_beats import (
    BRIDGE_PHRASES,
    PhraseRotator,
)
from core.presentation_script import (
    CHAPTER_RESUME_BRIDGES,
    build_chapter_queue,
    parse_presentation_control,
)

log = logging.getLogger("bt7274.speech_stack")

DEFAULT_RESUME_SILENCE_SEC: float = 1.8
DEFAULT_RESUME_TTL_SEC: float = 120.0
DEFAULT_PAUSE_RANGE: tuple[float, float] = (1.5, 2.2)
DEFAULT_CHAPTER_PAUSE_RANGE: tuple[float, float] = (2.5, 3.0)
EARLY_INTERRUPT_SECONDS: float = 2.0
EARLY_INTERRUPT_RATIO: float = 0.40

QueueItem = tuple[str, str, str]  # (chapter_id, chapter_label, beat_text)


@dataclass(frozen=True)
class SpeechSnapshot:
    speaking: bool
    paused: bool
    active_chapter_id: Optional[str]
    active_chapter_label: str
    current_beat: Optional[str]
    current_beat_started_at: float
    remaining_queue: tuple[QueueItem, ...]
    interrupted: bool
    interrupted_at: float
    generation_id: int

    @property
    def remaining_beats(self) -> tuple[str, ...]:
        return tuple(item[2] for item in self.remaining_queue)

    @property
    def last_topic(self) -> str:
        return self.active_chapter_label or (self.active_chapter_id or "")


def _estimate_beat_duration_s(text: str) -> float:
    """Rough spoken duration estimate (~2.6 words/sec) for early/late interrupt split."""
    words = max(1, len(str(text or "").split()))
    return max(1.5, words / 2.6)


def _default_speak_beat(text: str, gen_id: int, cancel_event: threading.Event) -> bool:
    """Fallback no-op speaker for headless/unit-test environments."""
    return not cancel_event.is_set()


class SpeechStack:
    """Thread-safe multi-chapter presentation & interrupt-and-resume state machine."""

    def __init__(
        self,
        *,
        speak_beat_fn: Optional[Callable[[str, int, threading.Event], bool]] = None,
        stop_audio_fn: Optional[Callable[[], None]] = None,
        is_vad_active_fn: Optional[Callable[[], bool]] = None,
        on_speaking_change_fn: Optional[Callable[[bool], None]] = None,
        bridge_phrases: Sequence[str] = BRIDGE_PHRASES,
        chapter_bridge_templates: Sequence[str] = CHAPTER_RESUME_BRIDGES,
        resume_silence_sec: float = DEFAULT_RESUME_SILENCE_SEC,
        resume_ttl_sec: float = DEFAULT_RESUME_TTL_SEC,
        default_pause_range: tuple[float, float] = DEFAULT_PAUSE_RANGE,
        chapter_pause_range: tuple[float, float] = DEFAULT_CHAPTER_PAUSE_RANGE,
        max_remaining_beats: int = 64,
        clock_fn: Callable[[], float] = time.monotonic,
        rng_fn: Optional[Callable[[float, float], float]] = None,
    ) -> None:
        self._lock = threading.RLock()
        self._speak_beat_fn = speak_beat_fn or _default_speak_beat
        self._stop_audio_fn = stop_audio_fn
        self._is_vad_active_fn = is_vad_active_fn or (lambda: False)
        self._on_speaking_change_fn = on_speaking_change_fn
        self._bridge_rotator = PhraseRotator(bridge_phrases or BRIDGE_PHRASES)
        self._chapter_bridge_rotator = PhraseRotator(
            chapter_bridge_templates or CHAPTER_RESUME_BRIDGES
        )
        self._clock = clock_fn
        self._rng = rng_fn or random.uniform

        self.resume_silence_sec = max(0.0, float(resume_silence_sec))
        self.resume_ttl_sec = max(1.0, float(resume_ttl_sec))
        self.default_pause_range = (
            max(0.0, float(default_pause_range[0])),
            max(float(default_pause_range[0]), float(default_pause_range[1])),
        )
        self.chapter_pause_range = (
            max(0.0, float(chapter_pause_range[0])),
            max(float(chapter_pause_range[0]), float(chapter_pause_range[1])),
        )
        self.max_remaining_beats = max(1, int(max_remaining_beats))

        # Core state protected by self._lock
        self._speaking: bool = False
        self._paused: bool = False
        self._active_chapter_id: Optional[str] = None
        self._active_chapter_label: str = ""
        self._current_beat: Optional[str] = None
        self._current_beat_started_at: float = 0.0
        self._current_item: Optional[QueueItem] = None
        self._last_interrupted_item: Optional[QueueItem] = None
        self._last_spoken_beat: str = ""
        self._previous_spoken_beat: str = ""
        self._remaining_queue: list[QueueItem] = []
        self._interrupted: bool = False
        self._interrupted_at: float = 0.0
        self._generation_id: int = 0
        self._cancel_event: threading.Event = threading.Event()
        self._last_user_speech_end: float = self._clock()
        self._vad_active: bool = False
        self._worker: Optional[threading.Thread] = None
        self._resume_worker: Optional[threading.Thread] = None
        self._stopped: bool = False

    # ── Read-only state properties ───────────────────────────────────────────

    @property
    def is_speaking(self) -> bool:
        with self._lock:
            return self._speaking

    @property
    def paused(self) -> bool:
        with self._lock:
            return self._paused

    @property
    def active_chapter_id(self) -> Optional[str]:
        with self._lock:
            return self._active_chapter_id

    @property
    def active_chapter_label(self) -> str:
        with self._lock:
            return self._active_chapter_label

    @property
    def current_beat(self) -> Optional[str]:
        with self._lock:
            return self._current_beat

    @property
    def last_spoken_beat(self) -> str:
        with self._lock:
            return self._last_spoken_beat

    @property
    def previous_spoken_beat(self) -> str:
        with self._lock:
            return self._previous_spoken_beat

    def build_interrupt_context(
        self,
        query: str,
        *,
        recent_turns: Optional[Sequence[str]] = None,
    ) -> str:
        """Build structured Q&A context with active chapter, last beat, and verified knowledge."""
        from core.self_knowledge import build_runtime_qa_context

        with self._lock:
            cid = self._active_chapter_id
            label = self._active_chapter_label
            last_beat = self._current_beat or self._last_spoken_beat
            prev_beat = self._previous_spoken_beat
        return build_runtime_qa_context(
            query=query,
            active_chapter_id=cid,
            active_chapter_label=label,
            last_spoken_beat=last_beat,
            previous_spoken_beat=prev_beat,
            recent_turns=recent_turns,
        )

    @property
    def current_beat_started_at(self) -> float:
        with self._lock:
            return self._current_beat_started_at

    @property
    def generation_id(self) -> int:
        with self._lock:
            return self._generation_id

    @property
    def interrupted(self) -> bool:
        with self._lock:
            return self._interrupted

    @property
    def last_topic(self) -> str:
        with self._lock:
            return self._active_chapter_label or (self._active_chapter_id or "")

    @property
    def remaining_queue(self) -> list[QueueItem]:
        with self._lock:
            return list(self._remaining_queue)

    @property
    def remaining_beats(self) -> list[str]:
        with self._lock:
            return [item[2] for item in self._remaining_queue]

    @property
    def interrupted_at(self) -> float:
        with self._lock:
            return self._interrupted_at

    @property
    def last_user_speech_end(self) -> float:
        with self._lock:
            return self._last_user_speech_end

    def has_pending_presentation(self) -> bool:
        """True while a presentation is speaking, paused, interrupted, or queued."""
        with self._lock:
            return bool(
                self._speaking
                or self._paused
                or (self._interrupted and self._remaining_queue)
                or self._remaining_queue
            )

    def is_vad_active(self) -> bool:
        with self._lock:
            local_vad = self._vad_active
        if local_vad:
            return True
        try:
            return bool(self._is_vad_active_fn())
        except Exception:
            return False

    def snapshot(self) -> SpeechSnapshot:
        with self._lock:
            return SpeechSnapshot(
                speaking=self._speaking,
                paused=self._paused,
                active_chapter_id=self._active_chapter_id,
                active_chapter_label=self._active_chapter_label,
                current_beat=self._current_beat,
                current_beat_started_at=self._current_beat_started_at,
                remaining_queue=tuple(self._remaining_queue),
                interrupted=self._interrupted,
                interrupted_at=self._interrupted_at,
                generation_id=self._generation_id,
            )

    # ── Internal helpers ─────────────────────────────────────────────────────

    def _set_speaking_locked(self, value: bool) -> Optional[Callable[[bool], None]]:
        if self._speaking == value:
            return None
        self._speaking = value
        return self._on_speaking_change_fn

    def _notify_speaking(self, cb: Optional[Callable[[bool], None]], value: bool) -> None:
        if cb is not None:
            try:
                cb(value)
            except Exception as exc:
                log.debug("on_speaking_change callback failed: %s", exc)

    def _bump_generation_locked(self) -> tuple[int, threading.Event]:
        self._cancel_event.set()
        self._generation_id += 1
        new_event = threading.Event()
        self._cancel_event = new_event
        return self._generation_id, new_event

    def _call_stop_audio(self) -> None:
        if self._stop_audio_fn is None:
            return
        try:
            self._stop_audio_fn()
        except Exception as exc:
            log.debug("stop_audio_fn failed softly: %s", exc)

    def _pick_pause(self, pause_range: tuple[float, float]) -> float:
        lo, hi = pause_range
        if hi <= lo:
            return max(0.0, lo)
        return max(0.0, float(self._rng(lo, hi)))

    def _format_bridge(self, chapter_label: str) -> str:
        label = (chapter_label or "").strip()
        if label:
            tmpl = self._chapter_bridge_rotator.next()
            try:
                return tmpl.format(chapter_label=label)
            except Exception:
                return f"Picking back up on {label}—"
        return self._bridge_rotator.next()

    def _should_requeue_current_beat(self, beat_text: str, started_at: float, now: float) -> bool:
        """Re-queue if interrupted < 40% through estimated duration OR < 2.0 s elapsed."""
        if started_at <= 0.0:
            return True
        elapsed = max(0.0, now - started_at)
        est = _estimate_beat_duration_s(beat_text)
        return elapsed < EARLY_INTERRUPT_SECONDS or (elapsed / est) < EARLY_INTERRUPT_RATIO

    def _clear_presentation_locked(self) -> None:
        self._remaining_queue.clear()
        self._current_item = None
        self._current_beat = None
        self._current_beat_started_at = 0.0
        self._active_chapter_id = None
        self._active_chapter_label = ""
        self._interrupted = False
        self._interrupted_at = 0.0
        self._paused = False

    # ── External speech / VAD hooks ──────────────────────────────────────────

    def set_external_speaking(self, value: bool) -> None:
        """Keep `speaking` synchronized with Live API or router TTS playback."""
        cb: Optional[Callable[[bool], None]] = None
        with self._lock:
            cb = self._set_speaking_locked(bool(value))
            log.debug("external speaking=%s gen=%d", value, self._generation_id)
        self._notify_speaking(cb, bool(value))

    def note_user_speech_start(self) -> None:
        with self._lock:
            self._vad_active = True
            self._last_user_speech_end = self._clock()
            log.debug("user speech start gen=%d", self._generation_id)

    def note_user_speech_end(self) -> None:
        with self._lock:
            self._vad_active = False
            self._last_user_speech_end = self._clock()
            log.debug("user speech end gen=%d", self._generation_id)

    def seconds_since_user_speech(self) -> float:
        with self._lock:
            if self._vad_active:
                return 0.0
            return max(0.0, self._clock() - self._last_user_speech_end)

    # ── TTL & stale topic cleanup ────────────────────────────────────────────

    def check_and_expire_ttl(self) -> bool:
        """Drop stale `remaining_queue` after `resume_ttl_sec` (exempt while paused)."""
        now = self._clock()
        with self._lock:
            if self._paused:
                return False
            if not self._interrupted or not self._remaining_queue:
                return False
            age = now - self._interrupted_at
            if age > self.resume_ttl_sec:
                log.debug(
                    "presentation TTL expired (chapter=%r age=%.1fs > %.1fs) gen=%d — dropping %d beats",
                    self._active_chapter_label,
                    age,
                    self.resume_ttl_sec,
                    self._generation_id,
                    len(self._remaining_queue),
                )
                self._clear_presentation_locked()
                return True
        return False

    # ── Queue & playback entry points ────────────────────────────────────────

    def enqueue_chapters(
        self,
        queue_items: Sequence[QueueItem],
        *,
        pause_range: Optional[tuple[float, float]] = None,
        chapter_pause_range: Optional[tuple[float, float]] = None,
        start_async: bool = True,
    ) -> int:
        """Start playing an ordered `(chapter_id, chapter_label, beat_text)` queue."""
        clean_items: list[QueueItem] = [
            (str(cid).strip(), str(label).strip(), str(text).strip())
            for cid, label, text in queue_items
            if str(text).strip()
        ][: self.max_remaining_beats]
        if not clean_items:
            return self.generation_id

        pr = pause_range if pause_range is not None else self.default_pause_range
        cpr = chapter_pause_range if chapter_pause_range is not None else self.chapter_pause_range

        self._call_stop_audio()

        with self._lock:
            if self._stopped:
                return self._generation_id
            gen_id, cancel_ev = self._bump_generation_locked()
            self._remaining_queue = list(clean_items)
            self._current_item = None
            self._current_beat = None
            self._current_beat_started_at = 0.0
            self._active_chapter_id = clean_items[0][0]
            self._active_chapter_label = clean_items[0][1]
            self._interrupted = False
            self._interrupted_at = 0.0
            self._paused = False
            cb = self._set_speaking_locked(True)
            log.debug(
                "enqueue_chapters count=%d first_chapter=%r gen=%d",
                len(clean_items),
                self._active_chapter_label,
                gen_id,
            )

        self._notify_speaking(cb, True)

        if start_async:
            t = threading.Thread(
                target=self._run_queue,
                args=(gen_id, cancel_ev, pr, cpr),
                daemon=True,
                name=f"bt-speech-pres-{gen_id}",
            )
            with self._lock:
                self._worker = t
            t.start()
        else:
            self._run_queue(gen_id, cancel_ev, pr, cpr)
        return gen_id

    def enqueue_beats(
        self,
        beats: Sequence[str],
        *,
        topic: str = "general",
        pause_range: Optional[tuple[float, float]] = None,
        start_async: bool = True,
    ) -> int:
        """Backward-compatible wrapper queuing plain beat strings under one chapter."""
        cid = str(topic or "general").strip().lower().replace(" ", "_") or "general"
        label = str(topic or "general").strip() or "general"
        items: list[QueueItem] = [(cid, label, str(b)) for b in beats if str(b).strip()]
        return self.enqueue_chapters(items, pause_range=pause_range, start_async=start_async)

    def _run_queue(
        self,
        gen_id: int,
        cancel_ev: threading.Event,
        pause_range: tuple[float, float],
        chapter_pause_range: tuple[float, float],
    ) -> None:
        beat_idx = 0
        try:
            while not cancel_ev.is_set():
                with self._lock:
                    if self._stopped or self._generation_id != gen_id or self._paused:
                        log.debug(
                            "queue worker aborted (stale/paused gen=%d cur=%d paused=%s)",
                            gen_id,
                            self._generation_id,
                            self._paused,
                        )
                        return
                    if not self._remaining_queue:
                        break
                    item = self._remaining_queue.pop(0)
                    cid, label, beat_text = item
                    self._current_item = item
                    self._current_beat = beat_text
                    if self._last_spoken_beat and self._last_spoken_beat != beat_text:
                        self._previous_spoken_beat = self._last_spoken_beat
                    self._last_spoken_beat = beat_text
                    self._current_beat_started_at = self._clock()
                    self._active_chapter_id = cid
                    self._active_chapter_label = label
                    next_cid = self._remaining_queue[0][0] if self._remaining_queue else None
                    remaining_after = len(self._remaining_queue)

                beat_idx += 1
                log.debug(
                    "beat start idx=%d chapter=%r gen=%d remaining=%d",
                    beat_idx,
                    cid,
                    gen_id,
                    remaining_after,
                )

                try:
                    completed = bool(self._speak_beat_fn(beat_text, gen_id, cancel_ev))
                except Exception as exc:
                    log.debug("speak_beat_fn error gen=%d: %s", gen_id, exc)
                    completed = False

                with self._lock:
                    if self._stopped or self._generation_id != gen_id or cancel_ev.is_set():
                        log.debug("beat stopped mid-flight idx=%d gen=%d", beat_idx, gen_id)
                        return
                    if self._current_item == item:
                        self._current_item = None
                        self._current_beat = None
                        self._current_beat_started_at = 0.0
                    more = bool(self._remaining_queue)

                if not completed:
                    log.debug("beat returned False without interrupt gen=%d", gen_id)
                    break

                if more:
                    is_chapter_change = next_cid is not None and next_cid != cid
                    use_range = chapter_pause_range if is_chapter_change else pause_range
                    pause_s = self._pick_pause(use_range)
                    log.debug(
                        "%s pause %.2fs gen=%d",
                        "chapter" if is_chapter_change else "beat",
                        pause_s,
                        gen_id,
                    )
                    if cancel_ev.wait(pause_s):
                        log.debug("pause interrupted gen=%d", gen_id)
                        return
        finally:
            cb: Optional[Callable[[bool], None]] = None
            with self._lock:
                if self._generation_id == gen_id:
                    cb = self._set_speaking_locked(False)
                    if not self._remaining_queue and not self._paused:
                        self._interrupted = False
                        self._interrupted_at = 0.0
                        self._current_item = None
                        self._current_beat = None
                        self._current_beat_started_at = 0.0
                    log.debug(
                        "queue worker done gen=%d remaining=%d paused=%s",
                        gen_id,
                        len(self._remaining_queue),
                        self._paused,
                    )
            self._notify_speaking(cb, False)

    # ── Interrupt, stop, pause, resume, skip, repeat, jump ──────────────────

    def interrupt(self, reason: str = "user_barge_in") -> SpeechSnapshot:
        """Immediately halt active speech with smart early/late beat re-queue."""
        now = self._clock()
        cb: Optional[Callable[[bool], None]] = None
        with self._lock:
            if self._current_item is not None:
                item = self._current_item
                started_at = self._current_beat_started_at
                self._last_interrupted_item = item
                if self._should_requeue_current_beat(item[2], started_at, now):
                    if not self._remaining_queue or self._remaining_queue[0] != item:
                        self._remaining_queue.insert(0, item)
                    log.debug(
                        "early interrupt (elapsed=%.2fs) — re-queued beat at front",
                        max(0.0, now - started_at),
                    )
                else:
                    log.debug(
                        "late interrupt (elapsed=%.2fs) — advancing past beat",
                        max(0.0, now - started_at),
                    )
                self._current_item = None
                self._current_beat = None
                self._current_beat_started_at = 0.0

            if self._remaining_queue or self._last_interrupted_item is not None:
                self._interrupted = bool(self._remaining_queue)
                self._interrupted_at = now if self._remaining_queue else 0.0
            else:
                self._interrupted = False
                self._interrupted_at = 0.0

            gen_id, _ = self._bump_generation_locked()
            cb = self._set_speaking_locked(False)
            snap = SpeechSnapshot(
                speaking=self._speaking,
                paused=self._paused,
                active_chapter_id=self._active_chapter_id,
                active_chapter_label=self._active_chapter_label,
                current_beat=self._current_beat,
                current_beat_started_at=self._current_beat_started_at,
                remaining_queue=tuple(self._remaining_queue),
                interrupted=self._interrupted,
                interrupted_at=self._interrupted_at,
                generation_id=gen_id,
            )
            log.debug(
                "interrupt reason=%s gen=%d preserved=%d chapter=%r",
                reason,
                gen_id,
                len(self._remaining_queue),
                self._active_chapter_label,
            )

        self._notify_speaking(cb, False)
        self._call_stop_audio()
        return snap

    def cancel(self, reason: str = "user_cancel") -> SpeechSnapshot:
        """Immediately halt speech AND discard all pending presentation items."""
        cb: Optional[Callable[[bool], None]] = None
        with self._lock:
            gen_id, _ = self._bump_generation_locked()
            dropped = len(self._remaining_queue)
            self._clear_presentation_locked()
            cb = self._set_speaking_locked(False)
            snap = SpeechSnapshot(
                speaking=False,
                paused=False,
                active_chapter_id=None,
                active_chapter_label="",
                current_beat=None,
                current_beat_started_at=0.0,
                remaining_queue=(),
                interrupted=False,
                interrupted_at=0.0,
                generation_id=gen_id,
            )
            log.debug("cancel reason=%s gen=%d dropped=%d", reason, gen_id, dropped)

        self._notify_speaking(cb, False)
        self._call_stop_audio()
        return snap

    stop_presentation = cancel

    def pause(self, reason: str = "user_pause") -> SpeechSnapshot:
        """Pause active presentation (suspends auto-resume & TTL expiry)."""
        snap = self.interrupt(reason=reason)
        with self._lock:
            self._paused = bool(self._remaining_queue or self._last_interrupted_item)
            log.debug("paused=%s gen=%d chapter=%r", self._paused, self._generation_id, self._active_chapter_label)
            return self.snapshot()

    def resume_from_pause(self, *, start_async: bool = True) -> bool:
        """Resume a paused presentation with a chapter-aware bridge phrase."""
        with self._lock:
            if not self._remaining_queue:
                self._paused = False
                return False
            self._paused = False
            items = list(self._remaining_queue)
            cid, label, first_text = items[0]
            bridge = self._format_bridge(label)
            items[0] = (cid, label, f"{bridge} {first_text}")
            log.debug("resume_from_pause chapter=%r beats=%d", label, len(items))
        self.enqueue_chapters(items, start_async=start_async)
        return True

    def skip_chapter(self, *, start_async: bool = True) -> bool:
        """Drop remaining beats of the active chapter and start the next chapter."""
        with self._lock:
            cur_cid = self._active_chapter_id
            if not cur_cid and self._remaining_queue:
                cur_cid = self._remaining_queue[0][0]
            next_items = [item for item in self._remaining_queue if item[0] != cur_cid]
            log.debug(
                "skip_chapter skipped=%r next_count=%d",
                cur_cid,
                len(next_items),
            )
        if not next_items:
            self.cancel(reason="skip_end_of_presentation")
            return False
        self.enqueue_chapters(next_items, start_async=start_async)
        return True

    def repeat_last_beat(self, *, start_async: bool = True) -> bool:
        """Replay the last interrupted beat, then continue the remaining queue."""
        with self._lock:
            item = self._last_interrupted_item
            if item is None:
                return False
            items = list(self._remaining_queue)
            if not items or items[0] != item:
                items.insert(0, item)
            log.debug("repeat_last_beat chapter=%r", item[1])
        self.enqueue_chapters(items, start_async=start_async)
        return True

    def jump_to_chapter(
        self,
        chapter_id: str,
        *,
        start_async: bool = True,
    ) -> bool:
        """Jump/reorder presentation directly to `chapter_id` and continue forward."""
        with self._lock:
            existing_ids = {item[0] for item in self._remaining_queue}
            target_idx = next(
                (i for i, item in enumerate(self._remaining_queue) if item[0] == chapter_id),
                None,
            )
            if target_idx is not None:
                items = list(self._remaining_queue[target_idx:])
            else:
                # Build fresh from that chapter onward (preserves full script continuity)
                from core.presentation_script import PRESENTATION_CHAPTERS

                all_ids = [c.chapter_id for c in PRESENTATION_CHAPTERS]
                if chapter_id not in all_ids:
                    return False
                start_i = all_ids.index(chapter_id)
                items = build_chapter_queue(all_ids[start_i:], include_transitions=False)
            log.debug(
                "jump_to_chapter target=%r in_queue=%s beats=%d",
                chapter_id,
                chapter_id in existing_ids,
                len(items),
            )
        if not items:
            return False
        self.enqueue_chapters(items, start_async=start_async)
        return True

    def handle_user_utterance(self, text: str, *, start_async: bool = True) -> str:
        """Process a finalized user utterance for silence timing & voice navigation.

        Returns one of:
          "cancelled" | "skipped" | "paused" | "resumed" | "repeated" | "jumped" | "ok"
        """
        self.note_user_speech_end()
        ctrl = parse_presentation_control(text)
        if ctrl is None:
            return "ok"
        action, arg = ctrl
        active = self.has_pending_presentation() or self._last_interrupted_item is not None
        if action == "stop":
            # Only swallow "stop" when a presentation is actually active/paused/interrupted.
            # Otherwise return "ok" so normal commands ("stop", "stop music") reach tools!
            if not active:
                return "ok"
            self.cancel(reason=f"voice_stop:{text!r}")
            return "cancelled"
        if not active and action != "jump":
            return "ok"
        if action == "skip":
            self.skip_chapter(start_async=start_async)
            return "skipped"
        if action == "pause":
            self.pause(reason=f"voice_pause:{text!r}")
            return "paused"
        if action == "resume":
            self.resume_from_pause(start_async=start_async)
            return "resumed"
        if action == "repeat":
            return "repeated" if self.repeat_last_beat(start_async=start_async) else "ok"
        if action == "jump" and arg:
            return "jumped" if self.jump_to_chapter(arg, start_async=start_async) else "ok"
        return "ok"

    # ── Auto-resume after Q&A silence ────────────────────────────────────────

    def schedule_resume_after_reply(
        self,
        *,
        silence_sec: Optional[float] = None,
        pause_range: Optional[tuple[float, float]] = None,
        run_async: bool = True,
    ) -> bool:
        """Wait for post-reply silence on matching `generation_id`, then resume."""
        if self.check_and_expire_ttl():
            return False

        wait_s = self.resume_silence_sec if silence_sec is None else max(0.0, float(silence_sec))
        with self._lock:
            if self._stopped or self._paused or not self._interrupted or not self._remaining_queue:
                return False
            gen_id = self._generation_id
            cancel_ev = self._cancel_event
            log.debug(
                "schedule_resume gen=%d wait=%.2fs chapter=%r beats=%d",
                gen_id,
                wait_s,
                self._active_chapter_label,
                len(self._remaining_queue),
            )

        if run_async:
            t = threading.Thread(
                target=self._resume_after_silence,
                args=(gen_id, cancel_ev, wait_s, pause_range),
                daemon=True,
                name=f"bt-speech-resume-{gen_id}",
            )
            with self._lock:
                self._resume_worker = t
            t.start()
            return True
        return self._resume_after_silence(gen_id, cancel_ev, wait_s, pause_range)

    def _resume_after_silence(
        self,
        gen_id: int,
        cancel_ev: threading.Event,
        wait_s: float,
        pause_range: Optional[tuple[float, float]],
    ) -> bool:
        if wait_s > 0.0 and cancel_ev.wait(wait_s):
            log.debug("resume cancelled during silence wait gen=%d", gen_id)
            return False

        if self.check_and_expire_ttl():
            return False

        if self.is_vad_active():
            log.debug("resume skipped: user VAD active gen=%d", gen_id)
            return False

        with self._lock:
            if (
                self._stopped
                or self._paused
                or self._generation_id != gen_id
                or self._speaking
                or not self._interrupted
                or not self._remaining_queue
            ):
                log.debug(
                    "resume aborted (stale/busy/paused) gen=%d cur=%d speaking=%s paused=%s",
                    gen_id,
                    self._generation_id,
                    self._speaking,
                    self._paused,
                )
                return False
            items = list(self._remaining_queue)
            cid, label, first_text = items[0]
            bridge = self._format_bridge(label)
            items[0] = (cid, label, f"{bridge} {first_text}")
            log.debug("resuming chapter=%r beats=%d from gen=%d", label, len(items), gen_id)

        self.enqueue_chapters(items, pause_range=pause_range, start_async=False)
        return True

    def stop(self) -> None:
        """Gracefully cancel any active beat/resume workers on shutdown."""
        with self._lock:
            self._stopped = True
            worker = self._worker
            resume_worker = self._resume_worker
        self.cancel(reason="shutdown")
        me = threading.current_thread()
        for th in (worker, resume_worker):
            if th is not None and th.is_alive() and th is not me:
                th.join(timeout=0.5)


__all__ = [
    "DEFAULT_CHAPTER_PAUSE_RANGE",
    "DEFAULT_PAUSE_RANGE",
    "DEFAULT_RESUME_SILENCE_SEC",
    "DEFAULT_RESUME_TTL_SEC",
    "EARLY_INTERRUPT_RATIO",
    "EARLY_INTERRUPT_SECONDS",
    "QueueItem",
    "SpeechSnapshot",
    "SpeechStack",
]
