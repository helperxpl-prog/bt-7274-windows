"""
core/pilot_verifier.py — BT-7274 "Pilot Lock" (first-face verification + hand-to-face binding).

Runs on CPU only with pure OpenCV ONNX models (YuNet face detector + SFace recognizer).
The same files work on EndeavourOS Linux and Windows 11 and bundle into PyInstaller builds:

    config/face_detection_yunet_2023mar.onnx
    config/face_recognition_sface_2021dec.onnx

Design:
    * Face recognition is a separate module. It runs on its own daemon worker thread
      and talks to the gesture loop only through an immutable PilotState snapshot
      guarded by a threading.Lock. The gesture loop never runs face detection or
      embedding math, and never waits for the worker.
    * Frames reach the worker through a max-size-1 latest-frame slot. Old frames are
      dropped instead of queuing up.
    * Enrollment: the first clear, steady face (area > 8% of the frame) is sampled
      over ENROLL_SAMPLE_COUNT good frames. The embeddings are averaged and
      L2-normalized in RAM only. Nothing is written to disk.
    * Matching: SFace cosine similarity with a realistic threshold (default 0.40)
      and hysteresis (MISS_TOLERANCE consecutive misses before the lock drops),
      plus a 2.75 s grace period for head turns or partial occlusion.
    * Every snapshot carries a time.monotonic() timestamp and its frame size (w, h).
      A stale snapshot can never prove the Pilot is alone in frame.
    * All models load from local bundled paths only. No network access, no downloads.
    * If the models are missing or OpenCV has no FaceDetectorYN, the verifier prints
      one console warning and disables itself (fail-open: gestures keep working).
    * Debug overlay is off by default. Set BT_PILOT_DEBUG=1 to turn it on.
"""
from __future__ import annotations

import math
import os
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

import numpy as np

YUNET_MODEL = "face_detection_yunet_2023mar.onnx"
SFACE_MODEL = "face_recognition_sface_2021dec.onnx"

# YuNet detection settings (lower than 0.9 so angled or dim faces still detect).
DETECT_SCORE_THRESHOLD = 0.6
DETECT_NMS_THRESHOLD = 0.3

# Grace period: keep the Pilot unlocked briefly after the face is lost or hidden.
PILOT_LOST_GRACE_SECONDS = 2.75
# How often to run face verification (scanned frames). Keeps the hand tracker smooth.
VERIFY_INTERVAL_FRAMES = 4
# Smallest other face (area ratio of frame) that counts as clearly visible.
OTHER_FACE_MIN_AREA_RATIO = 0.015
# Number of good steady frames averaged into the enrolled embedding.
ENROLL_SAMPLE_COUNT = 8
# Consecutive missed matches tolerated before the lock drops (anti-flicker hysteresis).
MISS_TOLERANCE = 2


def _find_model(name: str) -> Optional[str]:
    """Find a bundled ONNX model in dev mode and in frozen PyInstaller/Nuitka builds."""
    candidates: list[Path] = []
    try:
        from core.paths import resource_path
        candidates.append(resource_path(f"config/{name}"))
    except Exception:
        pass
    here = Path(__file__).resolve().parent
    candidates.append(here.parent / "config" / name)
    candidates.append(here / "config" / name)
    candidates.append(here / name)
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "config" / name)
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        candidates.append(exe_dir / "config" / name)
        candidates.append(exe_dir / "_internal" / "config" / name)
    for p in candidates:
        try:
            if p.exists() and p.stat().st_size > 10000:
                return str(p)
        except OSError:
            continue
    return None


def _box_dist(px: float, py: float, box: tuple[float, float, float, float]) -> float:
    """Euclidean distance from point (px, py) to a rectangle (x, y, w, h). Zero when inside."""
    x, y, w, h = box
    dx = max(x - px, 0.0, px - (x + w))
    dy = max(y - py, 0.0, py - (y + h))
    return math.hypot(dx, dy)


def _scale_box(
    box: tuple[float, float, float, float],
    src_wh: Optional[tuple[int, int]],
    dst_wh: tuple[int, int],
) -> tuple[float, float, float, float]:
    """Map a face box from its scan frame size to the current frame size."""
    if not src_wh or src_wh == dst_wh:
        return box
    sw, sh = src_wh
    dw, dh = dst_wh
    sx = float(dw) / float(max(1, sw))
    sy = float(dh) / float(max(1, sh))
    return (box[0] * sx, box[1] * sy, box[2] * sx, box[3] * sy)


@dataclass(frozen=True)
class PilotState:
    """Small immutable snapshot published by the face worker. Guarded by a threading.Lock.

    - pilot_locked: True when the Pilot face is locked (inside the grace period).
    - pilot_box:    (x, y, w, h) in `frame_size` pixel space, or None.
    - other_faces:  unverified face boxes in `frame_size` pixel space.
    - frame_size:   (frame_w, frame_h) of the scan that made this snapshot.
    - timestamp:    time.monotonic() of the last verified Pilot match (or scan time
                    while searching). Used by the gesture loop to reject stale state.
    - faces:        overlay-only boxes: ((x, y, w, h), label, similarity).
    - state:        "searching" | "locked" | "unavailable".
    """
    pilot_locked: bool = False
    pilot_box: Optional[tuple[float, float, float, float]] = None
    other_faces: tuple[tuple[float, float, float, float], ...] = ()
    frame_size: Optional[tuple[int, int]] = None
    timestamp: float = 0.0
    faces: tuple[tuple[tuple[float, float, float, float], str, float], ...] = ()
    state: str = "unavailable"


class PilotVerifier:
    """Single-user face verification and hand-to-Pilot spatial binding."""

    def __init__(
        self,
        *,
        match_threshold: Optional[float] = None,
        verify_interval: int = VERIFY_INTERVAL_FRAMES,
        enroll_min_area_ratio: float = 0.08,
        enroll_samples: int = ENROLL_SAMPLE_COUNT,
        grace_seconds: float = PILOT_LOST_GRACE_SECONDS,
        on_event: Optional[Callable[[str], None]] = None,
        debug: Optional[bool] = None,
    ):
        try:
            env_thr = os.environ.get("BT_PILOT_MATCH_THRESHOLD")
            self.match_threshold = float(env_thr) if env_thr else 0.40
        except Exception:
            self.match_threshold = 0.40
        if match_threshold is not None:
            self.match_threshold = float(match_threshold)
        if debug is None:
            try:
                debug = os.environ.get("BT_PILOT_DEBUG", "0").strip().lower() not in ("0", "false", "off", "no", "")
            except Exception:
                debug = False
        self.debug = bool(debug)
        self.verify_interval = max(1, int(verify_interval))
        self.enroll_min_area_ratio = float(enroll_min_area_ratio)
        self.enroll_samples = max(1, int(enroll_samples))
        self.grace_seconds = float(grace_seconds)
        self.on_event = on_event

        # Face state (worker writes, gesture loop reads) guarded by this lock.
        self._lock = threading.Lock()
        self._state: PilotState = PilotState(state="unavailable")
        self._reset_requested = False
        self._reset_epoch = 0

        # Internal worker-owned state, protected by _lock.
        self._embedding: Optional[np.ndarray] = None
        self._pilot_box: Optional[tuple[float, float, float, float]] = None
        self._pilot_wh: Optional[tuple[int, int]] = None
        self._last_match_t: float = 0.0
        self._cand_box: Optional[tuple[float, float, float, float]] = None
        self._enroll_buf: list[np.ndarray] = []
        self._miss_count: int = 0
        self._last_event_state = ""
        self._worker_frames = 0

        # Gesture-side gate result for the overlay (gesture loop writes, overlay reads).
        self._gate_lock = threading.Lock()
        self._hand_points: list[tuple[float, float]] = []
        self._gate_ok: bool = False
        self._gate_reason: str = "NO_PILOT"

        self.available = False
        self.reason = ""
        self._cv2 = None
        self._detector = None
        self._recognizer = None
        self._input_size: Optional[tuple[int, int]] = None

        # Max-size-1 latest-frame slot between the gesture loop and the face worker.
        self._slot_lock = threading.Lock()
        self._slot_cond = threading.Condition(self._slot_lock)
        self._slot_frame: Optional[np.ndarray] = None
        self._slot_wh: Optional[tuple[int, int]] = None
        self._stop_event = threading.Event()
        self._worker: Optional[threading.Thread] = None

        self._load_models()
        if self.available:
            self._start_worker()

    # ── Setup / worker lifecycle ─────────────────────────────────────────────

    def _load_models(self) -> None:
        try:
            import cv2
        except Exception as exc:
            self.reason = f"OpenCV import failed: {exc}"
            return
        if not hasattr(cv2, "FaceDetectorYN") or not hasattr(cv2, "FaceRecognizerSF"):
            self.reason = "OpenCV has no FaceDetectorYN / FaceRecognizerSF"
            return
        yunet = _find_model(YUNET_MODEL)
        sface = _find_model(SFACE_MODEL)
        if not yunet or not sface:
            self.reason = f"Pilot Lock model files missing in config/ ({YUNET_MODEL}, {SFACE_MODEL})"
            self._warn_once()
            return
        try:
            # Detection thresholds are deliberately moderate (not 0.9) for indoor webcams.
            detector = cv2.FaceDetectorYN.create(
                yunet, "", (640, 480),
                DETECT_SCORE_THRESHOLD, DETECT_NMS_THRESHOLD, 5000,
            )
            recognizer = cv2.FaceRecognizerSF.create(sface, "")
        except Exception as exc:
            self.reason = f"Pilot Lock model load failed: {exc}"
            self._warn_once()
            return
        self._cv2 = cv2
        self._detector = detector
        self._recognizer = recognizer
        self.available = True
        with self._lock:
            self._state = PilotState(state="searching")

    def _start_worker(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            return
        self._stop_event.clear()
        self._worker = threading.Thread(
            target=self._worker_loop,
            daemon=True,
            name="bt-pilot-face",
        )
        self._worker.start()

    def stop(self) -> None:
        """Stop the face worker thread. Safe to call from any thread."""
        self._stop_event.set()
        with self._slot_cond:
            self._slot_frame = None
            self._slot_wh = None
            self._slot_cond.notify_all()
        worker = self._worker
        cur = threading.current_thread()
        if worker is not None and worker.is_alive() and worker is not cur:
            try:
                worker.join(timeout=1.0)
            except Exception:
                pass
        self._worker = None

    def _warn_once(self) -> None:
        """Print one console warning when Pilot Lock cannot start. Never retries or downloads."""
        if getattr(self, "_warned", False):
            return
        self._warned = True
        try:
            print(f"[PilotLock] Disabled: {self.reason}", flush=True)
        except Exception:
            pass

    def _commit_event(self, text: str) -> None:
        with self._lock:
            if text == self._last_event_state:
                return
            self._last_event_state = text
        if self.on_event:
            try:
                self.on_event(text)
            except Exception:
                pass

    # ── Public API ───────────────────────────────────────────────────────────

    @property
    def locked(self) -> bool:
        with self._lock:
            return self._state.pilot_locked

    @property
    def snapshot(self) -> PilotState:
        """Latest immutable face snapshot. Instant, non-blocking read."""
        with self._lock:
            return self._state

    def reset_pilot(self) -> None:
        """Forget the current Pilot. The next clear steady face locks again. Safe from any thread."""
        with self._lock:
            self._reset_requested = True
            self._reset_epoch += 1
            self._reset_locked()

    def _reset_locked(self) -> None:
        self._embedding = None
        self._pilot_box = None
        self._pilot_wh = None
        self._last_match_t = 0.0
        self._cand_box = None
        self._enroll_buf = []
        self._miss_count = 0
        self._last_event_state = ""
        state_name = "searching" if self.available else "unavailable"
        self._state = PilotState(state=state_name, frame_size=self._state.frame_size)
        with self._gate_lock:
            self._gate_ok = False
            self._gate_reason = "NO_PILOT"

    def _submit_frame(self, frame_bgr: np.ndarray) -> None:
        """Put the newest frame into the size-1 slot. An older pending frame is dropped."""
        h, w = frame_bgr.shape[:2]
        with self._slot_cond:
            self._slot_frame = frame_bgr
            self._slot_wh = (int(w), int(h))
            self._slot_cond.notify()

    def process(
        self,
        frame_bgr: np.ndarray,
        palm_px: Optional[tuple[float, float]] = None,
        hand_points: Optional[list[tuple[float, float]]] = None,
    ) -> bool:
        """Submit one frame to the face worker and return True if a gesture is allowed now.

        This call never waits for face detection or matching. It only puts the frame in
        the latest-frame slot and reads the latest PilotState snapshot.
        Call once per camera frame (already mirrored, same frame MediaPipe sees).
        All points are pixel coordinates in that same frame:
          `palm_px`     - one hand point (wrist or palm), or None when no hand.
          `hand_points` - wrist (landmark 0) and middle knuckle (landmark 9) in pixels.
        """
        if not self.available or frame_bgr is None:
            return True

        h, w = frame_bgr.shape[:2]
        wh = (int(w), int(h))
        pts: list[tuple[float, float]] = []
        if hand_points:
            pts = [(float(p[0]), float(p[1])) for p in hand_points if p is not None]
        elif palm_px is not None:
            pts = [(float(palm_px[0]), float(palm_px[1]))]

        self._submit_frame(frame_bgr)
        snap = self.snapshot
        now = time.monotonic()
        ok, reason = self._gate(snap, pts, now, wh)
        with self._gate_lock:
            self._hand_points = pts
            self._gate_ok = ok
            self._gate_reason = reason
        return ok

    def gesture_blocked_reason(self) -> str:
        if not self.available:
            return ""
        snap = self.snapshot
        now = time.monotonic()
        with self._gate_lock:
            gate_reason = self._gate_reason
        if snap.state == "searching":
            return "WAITING FOR PILOT..."
        if snap.state == "locked" and (now - snap.timestamp) > self.grace_seconds:
            return "PILOT NOT IN VIEW"
        if gate_reason == "CLOSER_TO_OTHER":
            return "HAND CLOSER TO OTHER FACE"
        if gate_reason == "NO_PILOT":
            return "WAITING FOR PILOT..."
        return "HAND NOT BOUND TO PILOT"

    # ── Face worker thread ────────────────────────────────────────────────────

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            with self._slot_cond:
                while self._slot_frame is None and not self._stop_event.is_set():
                    self._slot_cond.wait(0.1)
                if self._stop_event.is_set():
                    return
                frame = self._slot_frame
                wh = self._slot_wh
                self._slot_frame = None
                self._slot_wh = None
            if frame is None or wh is None:
                continue
            try:
                self._process_frame(frame, wh)
            except Exception:
                # A face error must never kill the worker or stop the gesture loop.
                time.sleep(0.01)

    def _process_frame(self, frame_bgr: np.ndarray, wh: tuple[int, int]) -> None:
        w, h = wh
        with self._lock:
            if self._reset_requested:
                self._reset_requested = False
                self._reset_locked()
            snap = self._state
            scan_state = snap.state
            epoch = self._reset_epoch
            embedding = self._embedding
            pilot_box = self._pilot_box
            pilot_wh = self._pilot_wh
            last_match_t = self._last_match_t
            cand_box = self._cand_box
            enroll_buf = list(self._enroll_buf)
            miss_count = self._miss_count
            self._worker_frames += 1
            scan_index = self._worker_frames

        run_detect = scan_state == "searching" or (scan_index % self.verify_interval == 0)
        if not run_detect:
            return

        faces = self._detect_faces(frame_bgr, w, h)
        if scan_state == "searching":
            result = self._enroll_compute(frame_bgr, faces, w, h, cand_box, enroll_buf)
        elif scan_state == "locked":
            result = self._verify_compute(
                frame_bgr, faces, w, h, embedding, pilot_box, pilot_wh,
                last_match_t, miss_count, snap,
            )
        else:
            return

        now = time.monotonic()
        with self._lock:
            if self._reset_epoch != epoch:
                # Reset happened while we were scanning. Drop this stale result.
                return
            if "cand_box" in result:
                self._cand_box = result["cand_box"]
                self._enroll_buf = result["enroll_buf"]
            if result.get("unlock"):
                pass
            if result.get("lock"):
                self._embedding = result["embedding"]
                self._pilot_box = result["pilot_box"]
                self._pilot_wh = (w, h)
                self._last_match_t = result["timestamp"]
                self._miss_count = 0
                self._enroll_buf = []
                self._cand_box = None
            elif result.get("matched"):
                self._pilot_box = result["pilot_box"]
                self._pilot_wh = (w, h)
                self._last_match_t = result["timestamp"]
                self._miss_count = 0
            elif "miss_count" in result:
                self._miss_count = result["miss_count"]
                if result.get("refresh_match"):
                    self._last_match_t = result["timestamp"]
            self._state = result["state"]
        self._commit_event(result.get("event", ""))

    # ── Detection / enrollment / verification (worker thread only) ─────────────

    def _detect_faces(self, frame_bgr: np.ndarray, w: int, h: int) -> list[tuple[tuple[float, float, float, float], np.ndarray]]:
        """Return [(box, raw_face_row), ...] sorted largest first. At most 5 faces."""
        det = self._detector
        if det is None:
            return []
        try:
            # Keep the detector input size equal to the current frame size.
            if self._input_size != (w, h):
                det.setInputSize((w, h))
                self._input_size = (w, h)
            _retval, faces = det.detect(frame_bgr)
        except Exception:
            return []
        if faces is None or len(faces) == 0:
            return []
        out = []
        for row in faces[:5]:
            x, y, bw, bh = float(row[0]), float(row[1]), float(row[2]), float(row[3])
            if bw <= 1.0 or bh <= 1.0:
                continue
            out.append(((x, y, bw, bh), row))
        out.sort(key=lambda item: item[0][2] * item[0][3], reverse=True)
        return out

    def _feature(self, frame_bgr: np.ndarray, row: np.ndarray) -> Optional[np.ndarray]:
        try:
            aligned = self._recognizer.alignCrop(frame_bgr, row)
            feat = self._recognizer.feature(aligned)
            return np.asarray(feat, dtype=np.float32).reshape(1, -1)
        except Exception:
            return None

    def _similarity(self, feat_a: np.ndarray, feat_b: np.ndarray) -> float:
        try:
            return float(self._recognizer.match(feat_a, feat_b, self._cv2.FaceRecognizerSF_FR_COSINE))
        except Exception:
            a = feat_a.reshape(-1).astype(np.float32)
            b = feat_b.reshape(-1).astype(np.float32)
            na = float(np.linalg.norm(a))
            nb = float(np.linalg.norm(b))
            if na <= 1e-6 or nb <= 1e-6:
                return 0.0
            return float(np.dot(a, b) / (na * nb))

    @staticmethod
    def _avg_embedding(feats: list[np.ndarray]) -> Optional[np.ndarray]:
        """Average enrollment feature vectors and L2-normalize. Stays in RAM only."""
        if not feats:
            return None
        try:
            stacked = np.stack([np.asarray(f, dtype=np.float32).reshape(-1) for f in feats], axis=0)
            mean = stacked.mean(axis=0)
            norm = float(np.linalg.norm(mean))
            if norm <= 1e-6:
                return None
            return (mean / norm).reshape(1, -1).astype(np.float32)
        except Exception:
            return None

    def _enroll_compute(
        self,
        frame_bgr: np.ndarray,
        faces: list[tuple[tuple[float, float, float, float], np.ndarray]],
        w: int,
        h: int,
        cand_box: Optional[tuple[float, float, float, float]],
        enroll_buf: list[np.ndarray],
    ) -> dict:
        now = time.monotonic()
        frame_area = float(max(1, w * h))
        cand_idx = -1
        for idx, (box, _row) in enumerate(faces):
            if (box[2] * box[3]) / frame_area >= self.enroll_min_area_ratio:
                cand_idx = idx
                break

        # Show all detected faces as SCANNING until the pilot locks.
        face_entries = tuple(
            (box, "pilot" if idx == cand_idx else "other", 0.0)
            for idx, (box, _row) in enumerate(faces)
        )
        if cand_idx < 0:
            # Face lost while enrolling: start the sample buffer again.
            return {
                "faces": face_entries,
                "cand_box": None,
                "enroll_buf": [],
                "state": PilotState(
                    pilot_locked=False,
                    pilot_box=None,
                    other_faces=tuple(box for idx, (box, _r) in enumerate(faces) if idx != cand_idx),
                    frame_size=(w, h),
                    timestamp=now,
                    faces=face_entries,
                    state="searching",
                ),
                "event": "",
            }

        box, row = faces[cand_idx]
        cx = box[0] + box[2] / 2.0
        cy = box[1] + box[3] / 2.0
        steady = False
        if cand_box is not None:
            pcx = cand_box[0] + cand_box[2] / 2.0
            pcy = cand_box[1] + cand_box[3] / 2.0
            tol = 0.5 * max(cand_box[2], cand_box[3], box[2], box[3])
            steady = math.hypot(cx - pcx, cy - pcy) <= tol
        if not steady:
            enroll_buf = []

        feat = self._feature(frame_bgr, row)
        if feat is None:
            new_buf = enroll_buf
            new_cand = cand_box if steady else box
        else:
            new_buf = enroll_buf + [feat]
            new_cand = box

        if len(new_buf) >= self.enroll_samples and feat is not None:
            avg = self._avg_embedding(new_buf[:self.enroll_samples])
            if avg is not None:
                locked_faces = tuple(
                    (b, "pilot" if idx == cand_idx else "other", 1.0 if idx == cand_idx else 0.0)
                    for idx, (b, _r) in enumerate(faces)
                )
                return {
                    "faces": locked_faces,
                    "cand_box": None,
                    "enroll_buf": [],
                    "lock": True,
                    "embedding": avg,
                    "pilot_box": box,
                    "timestamp": now,
                    "state": PilotState(
                        pilot_locked=True,
                        pilot_box=box,
                        other_faces=tuple(b for idx, (b, _r) in enumerate(faces) if idx != cand_idx),
                        frame_size=(w, h),
                        timestamp=now,
                        faces=locked_faces,
                        state="locked",
                    ),
                    "event": "◈ PILOT LOCKED",
                }

        # Keep the buffer bounded while collecting samples.
        if len(new_buf) > self.enroll_samples:
            new_buf = new_buf[-self.enroll_samples:]
        return {
            "faces": face_entries,
            "cand_box": new_cand,
            "enroll_buf": new_buf,
            "state": PilotState(
                pilot_locked=False,
                pilot_box=None,
                other_faces=tuple(b for idx, (b, _r) in enumerate(faces) if idx != cand_idx),
                frame_size=(w, h),
                timestamp=now,
                faces=face_entries,
                state="searching",
            ),
            "event": "",
        }

    def _verify_compute(
        self,
        frame_bgr: np.ndarray,
        faces: list[tuple[tuple[float, float, float, float], np.ndarray]],
        w: int,
        h: int,
        embedding: Optional[np.ndarray],
        pilot_box: Optional[tuple[float, float, float, float]],
        pilot_wh: Optional[tuple[int, int]],
        last_match_t: float,
        miss_count: int,
        prev_snap: PilotState,
    ) -> dict:
        now = time.monotonic()
        if embedding is None:
            face_entries = tuple((box, "other", 0.0) for box, _row in faces)
            return {
                "faces": face_entries,
                "state": PilotState(
                    pilot_locked=False,
                    pilot_box=None,
                    other_faces=tuple(box for box, _row in faces),
                    frame_size=(w, h),
                    timestamp=now,
                    faces=face_entries,
                    state="searching",
                ),
                "event": "",
            }

        best_idx = -1
        best_sim = -1.0
        sims: list[float] = []
        for idx, (_box, row) in enumerate(faces):
            feat = self._feature(frame_bgr, row)
            sim = self._similarity(embedding, feat) if feat is not None else -1.0
            sims.append(sim)
            if sim > best_sim:
                best_sim = sim
                best_idx = idx

        matched = best_idx >= 0 and best_sim >= self.match_threshold
        if matched:
            box = faces[best_idx][0]
            if pilot_box is None or pilot_wh != (w, h):
                new_box = box
            else:
                a = 0.45
                px, py, pw, ph = pilot_box
                new_box = (
                    px + (box[0] - px) * a,
                    py + (box[1] - py) * a,
                    pw + (box[2] - pw) * a,
                    ph + (box[3] - ph) * a,
                )
            face_entries = tuple(
                (b, "pilot" if idx == best_idx else "other", sims[idx] if idx < len(sims) else 0.0)
                for idx, (b, _r) in enumerate(faces)
            )
            other_faces = tuple(b for idx, (b, _r) in enumerate(faces) if idx != best_idx)
            return {
                "faces": face_entries,
                "matched": True,
                "pilot_box": new_box,
                "timestamp": now,
                "state": PilotState(
                    pilot_locked=True,
                    pilot_box=new_box,
                    other_faces=other_faces,
                    frame_size=(w, h),
                    timestamp=now,
                    faces=face_entries,
                    state="locked",
                ),
                "event": "◈ PILOT LOCKED",
            }

        # Miss: hysteresis keeps the lock for a couple of consecutive misses.
        new_miss = miss_count + 1
        face_entries = tuple(
            (b, "other", sims[idx] if idx < len(sims) else 0.0)
            for idx, (b, _r) in enumerate(faces)
        )
        if new_miss <= MISS_TOLERANCE:
            # Tolerated miss: keep the Pilot box and the previous other-face list.
            ts = now
            return {
                "faces": face_entries,
                "matched": False,
                "miss_count": new_miss,
                "refresh_match": True,
                "timestamp": ts,
                "state": PilotState(
                    pilot_locked=True,
                    pilot_box=pilot_box,
                    other_faces=prev_snap.other_faces,
                    frame_size=(w, h),
                    timestamp=ts,
                    faces=face_entries,
                    state="locked",
                ),
                "event": "",
            }

        # Lock dropped: stop refreshing the match time. Grace still applies.
        return {
            "faces": face_entries,
            "matched": False,
            "miss_count": new_miss,
            "refresh_match": False,
            "state": PilotState(
                pilot_locked=True,
                pilot_box=pilot_box,
                other_faces=tuple(box for box, _row in faces),
                frame_size=(w, h),
                timestamp=last_match_t,
                faces=face_entries,
                state="locked",
            ),
            "event": "",
        }

    # ── Gate + overlay ───────────────────────────────────────────────────────

    def _zone(self, box: tuple[float, float, float, float], wh: tuple[int, int]) -> tuple[float, float, float, float]:
        """Pilot interaction zone in pixels, using the frame size of the current frame.

        Horizontal: 3.0 * face width to the left and right of the face center.
        Vertical:   1.0 * face height above the face center down to the frame bottom.
        """
        fw, fh = wh
        x, y, w, h = box
        cx = x + w / 2.0
        cy = y + h / 2.0
        x1 = max(0.0, cx - 3.0 * w)
        x2 = min(float(fw), cx + 3.0 * w)
        y1 = max(0.0, cy - 1.0 * h)
        y2 = float(fh)
        return (x1, y1, max(1.0, x2 - x1), max(1.0, y2 - y1))

    def _gate(
        self,
        snap: PilotState,
        hand_points: list[tuple[float, float]],
        now: float,
        frame_wh: tuple[int, int],
    ) -> tuple[bool, str]:
        if not snap.pilot_locked or snap.pilot_box is None:
            return False, "NO_PILOT"
        # Monotonic timestamp: a stale snapshot cannot prove the Pilot is alone.
        if (now - snap.timestamp) > self.grace_seconds:
            return False, "PILOT_LOST"
        if not hand_points:
            return True, ""

        src_wh = snap.frame_size
        pbox = _scale_box(snap.pilot_box, src_wh, frame_wh)
        pzone = self._zone(pbox, frame_wh)
        hx, hy = min(hand_points, key=lambda p: _box_dist(p[0], p[1], pzone))

        # Scale other faces into the current frame coordinate space.
        fw, fh = frame_wh
        frame_area = float(max(1, fw * fh))
        others: list[tuple[float, float, float, float]] = []
        for raw_box in snap.other_faces:
            obox = _scale_box(raw_box, src_wh, frame_wh)
            if (obox[2] * obox[3]) / frame_area >= OTHER_FACE_MIN_AREA_RATIO:
                others.append(obox)

        # No other unverified face present: allow all gestures immediately.
        if not others:
            return True, ""

        d_pilot = _box_dist(hx, hy, pbox)
        margin = max(10.0, 0.15 * pbox[2])
        for obox in others:
            d_other = _box_dist(hx, hy, obox)
            if d_other + margin < d_pilot:
                return False, "CLOSER_TO_OTHER"
        return True, ""

    def draw_overlay(self, frame_bgr: np.ndarray) -> None:
        """Draw the Pilot Lock overlay on the camera preview only. In place.

        Shows blue 'PILOT LOCKED' box, gray 'IGNORED' boxes. Debug mode is off by
        default; when on, it also shows the allowed zone and a hand-to-face link
        (green = allowed, orange/red = blocked with a short reason).
        """
        cv2 = self._cv2
        if not self.available or cv2 is None or frame_bgr is None:
            return
        try:
            fh_cur, fw_cur = frame_bgr.shape[:2]
            frame_wh = (int(fw_cur), int(fh_cur))
            snap = self.snapshot
            with self._gate_lock:
                hand_points = list(self._hand_points)
                gate_ok = self._gate_ok
                gate_reason = self._gate_reason

            src_wh = snap.frame_size
            faces = [dict(box=_scale_box(b, src_wh, frame_wh), label=label, sim=sim) for b, label, sim in snap.faces]
            if snap.pilot_locked and snap.pilot_box is not None and not any(f["label"] == "pilot" for f in faces):
                faces.insert(0, {"box": _scale_box(snap.pilot_box, src_wh, frame_wh), "label": "pilot", "sim": 1.0})
            for face in faces:
                x, y, w, h = face["box"]
                x1, y1 = int(x), int(y)
                x2, y2 = int(x + w), int(y + h)
                if face["label"] == "pilot":
                    color = (255, 140, 0)  # blue (BGR)
                    label = "PILOT LOCKED" if snap.state == "locked" else "SCANNING"
                    thick = 2
                else:
                    color = (130, 130, 130)  # gray
                    label = "IGNORED" if snap.state == "locked" else "SCANNING"
                    thick = 1
                cv2.rectangle(frame_bgr, (x1, y1), (x2, y2), color, thick, cv2.LINE_AA)
                ty = max(16, y1 - 7)
                cv2.putText(
                    frame_bgr,
                    label,
                    (max(4, x1), ty),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.44,
                    color,
                    1,
                    cv2.LINE_AA,
                )

            if not self.debug:
                return

            pilot_ok = snap.pilot_box is not None
            pbox = _scale_box(snap.pilot_box, src_wh, frame_wh) if pilot_ok else None
            if pbox is not None:
                zx, zy, zw, zh = self._zone(pbox, frame_wh)
                cv2.rectangle(
                    frame_bgr,
                    (int(zx), int(zy)),
                    (int(zx + zw), int(zy + zh)),
                    (90, 90, 60),
                    1,
                    cv2.LINE_AA,
                )

            if hand_points and pbox is not None:
                pzone = self._zone(pbox, frame_wh)
                hx, hy = min(hand_points, key=lambda p: _box_dist(p[0], p[1], pzone))
                hp = (int(hx), int(hy))
                fx, fy, fw, fh = pbox
                fc = (int(fx + fw / 2.0), int(fy + fh / 2.0))
                if gate_ok:
                    col = (0, 220, 0)  # green = HAND ALLOWED
                    txt = "HAND ALLOWED"
                else:
                    reason = gate_reason or "BLOCKED"
                    col = (0, 140, 255) if reason == "CLOSER_TO_OTHER" else (0, 0, 255)
                    txt = f"HAND BLOCKED: {reason}"
                cv2.line(frame_bgr, hp, fc, col, 2, cv2.LINE_AA)
                cv2.circle(frame_bgr, hp, 4, col, -1, cv2.LINE_AA)
                mx = int((hp[0] + fc[0]) / 2)
                my = int((hp[1] + fc[1]) / 2) - 6
                cv2.putText(
                    frame_bgr,
                    txt,
                    (max(4, mx), max(12, my)),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.38,
                    col,
                    1,
                    cv2.LINE_AA,
                )
        except Exception:
            pass
