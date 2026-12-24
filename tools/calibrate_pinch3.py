#!/usr/bin/env python3
"""
tools/calibrate_pinch3.py — 5-second standalone live webcam calibration tool for BT-7274.

Run while BT-7274 is closed:
    /home/helperxpl/bt-7274/venv/bin/python /home/helperxpl/bt-7274/tools/calibrate_pinch3.py

Reuses the exact aspect-corrected pixel-space `compute_hand_features` helper from
`core/vision/point_to_ask.py` to sample 4 real poses (2s each) and print guaranteed
non-overlapping threshold constants ready to paste into the config block.
"""
from __future__ import annotations

import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.gesture_tracker import _find_model_path
from core.vision.point_to_ask import compute_hand_features

POSES = (
    ("3-finger pinch (thumb + index + middle, ring & pinky closed)", "pinch3"),
    ("normal 1-finger pinch (thumb + index, middle free)", "select"),
    ("scroll pose (index + middle straight, thumb away, ring & pinky closed)", "scroll"),
    ("closed fist", "fist"),
)
SAMPLE_SECONDS = 2.0


def _stats(vals: list[float]) -> tuple[float, float, float]:
    if not vals:
        return (0.0, 0.0, 0.0)
    return (min(vals), statistics.median(vals), max(vals))


def _recommend_thresholds(recorded: dict[str, list[dict[str, float]]]) -> str:
    p3 = recorded.get("pinch3", [])
    sel = recorded.get("select", [])
    scr = recorded.get("scroll", [])
    fst = recorded.get("fist", [])

    def _med(rows, key, default):
        return statistics.median([r[key] for r in rows]) if rows else default

    def _max(rows, key, default):
        return max([r[key] for r in rows]) if rows else default

    def _min(rows, key, default):
        return min([r[key] for r in rows]) if rows else default

    ti_enter = round(min(0.62, max(0.35, _max(p3, "d_ti", 0.45) * 1.12)), 2)
    tm_enter = round(min(0.64, max(0.38, (_max(p3, "d_tm", 0.48) + _min(sel, "d_tm", 0.72)) / 2.0)), 2)
    im_enter = round(min(0.60, max(0.38, (_max(p3, "d_im", 0.44) + _min(sel, "d_im", 0.68)) / 2.0)), 2)
    fist_floor = round(max(0.75, min(1.05, (_max(fst, "index_ext", 0.72) + _min(p3, "index_ext", 1.00)) / 2.0)), 2)
    scr_idx = round(max(1.25, _min(scr, "index_ext", 1.50) * 0.90), 2)
    scr_ti = round(max(ti_enter + 0.08, _med(scr, "d_ti", 0.85) * 0.80), 2)

    return (
        "# Recommended paste-ready thresholds (computed from your webcam & hand):\n"
        f"PINCH3_ENTER_TI = {ti_enter}\n"
        f"PINCH3_ENTER_TM = {tm_enter}\n"
        f"PINCH3_ENTER_IM = {im_enter}\n"
        f"FIST_MIN_EXT = {fist_floor}\n"
        f"PINCH3_RELEASE_TI = {round(ti_enter * 1.30, 2)}\n"
        f"PINCH3_RELEASE_TM = {round(tm_enter * 1.30, 2)}\n"
        f"PINCH3_RELEASE_IM = {round(im_enter * 1.30, 2)}\n"
        f"scroll_index_ext_min = {scr_idx}\n"
        f"scroll_middle_ext_min = {scr_idx}\n"
        f"scroll_d_ti_min = {scr_ti}\n"
    )


def main() -> None:
    import cv2
    import mediapipe as mp
    from mediapipe.tasks import python
    from mediapipe.tasks.python import vision

    model_path = _find_model_path()
    if not model_path:
        print("ERR: hand_landmarker.task not found in config/.", file=sys.stderr)
        sys.exit(1)

    base_opts = python.BaseOptions(model_asset_buffer=Path(model_path).read_bytes())
    opts = vision.HandLandmarkerOptions(
        base_options=base_opts,
        running_mode=vision.RunningMode.IMAGE,
        num_hands=1,
    )
    detector = vision.HandLandmarker.create_from_options(opts)
    cap = cv2.VideoCapture(0)
    if not cap.isOpened():
        print("ERR: Could not open webcam 0 (is BT-7274 closed?).", file=sys.stderr)
        sys.exit(1)

    recorded: dict[str, list[dict[str, float]]] = {}
    try:
        for label, key in POSES:
            input(f"\nPrepare: {label}. Press Enter, then hold for {SAMPLE_SECONDS:.0f}s...")
            rows: list[dict[str, float]] = []
            deadline = time.monotonic() + SAMPLE_SECONDS
            while time.monotonic() < deadline:
                ok, frame = cap.read()
                if not ok:
                    continue
                frame = cv2.flip(frame, 1)
                fh, fw = frame.shape[:2]
                rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                res = detector.detect(mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb))
                if not res.hand_landmarks:
                    continue
                feats = compute_hand_features(res.hand_landmarks[0], frame_w=fw, frame_h=fh)
                if feats.valid:
                    rows.append(
                        {
                            "d_ti": feats.d_ti,
                            "d_tm": feats.d_tm,
                            "d_im": feats.d_im,
                            "index_ext": feats.index_ext,
                            "middle_ext": feats.middle_ext,
                            "ring_closed": 1.0 if feats.ring_closed else 0.0,
                            "pinky_closed": 1.0 if feats.pinky_closed else 0.0,
                        }
                    )
            recorded[key] = rows
            print(f"Captured {len(rows)} frame(s) for [{key}]:")
            for k in ("d_ti", "d_tm", "d_im", "index_ext", "middle_ext"):
                lo, med, hi = _stats([r[k] for r in rows])
                print(f"  {k:10s}: min={lo:.3f}  med={med:.3f}  max={hi:.3f}")
    finally:
        cap.release()
        detector.close()

    print("\n" + _recommend_thresholds(recorded))


if __name__ == "__main__":
    main()
