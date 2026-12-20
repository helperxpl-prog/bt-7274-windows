"""Unit tests for core/camera_manager.py — shared ref-counted camera hub."""

from __future__ import annotations

import threading
import time
import types
import unittest

import numpy as np

from core.camera_manager import (
    CameraManager,
    STATE_ACTIVE,
    STATE_ERROR,
    STATE_IDLE,
    STATE_RECONNECTING,
    actionable_camera_error,
    get_backend_candidates,
    validate_cv2,
)


class _FakeCapture:
    """Thread-safe fake cv2.VideoCapture for deterministic camera lifecycle tests."""

    def __init__(
        self,
        index: int,
        backend: int | None,
        *,
        opened: bool = True,
        frames: list[tuple[bool, np.ndarray | None]] | None = None,
        repeat_frame: bool = True,
        fail_after: int | None = None,
    ):
        self.index = index
        self.backend = backend
        self._opened = opened
        self.released = False
        self.props: dict[int, object] = {}
        self._frames = list(frames) if frames is not None else []
        self._repeat = repeat_frame
        self._fail_after = fail_after
        self._reads = 0
        self._lock = threading.Lock()

    def isOpened(self) -> bool:
        return self._opened and not self.released

    def set(self, prop: int, value: object) -> bool:
        self.props[prop] = value
        return True

    def read(self):
        with self._lock:
            if not self.isOpened():
                return False, None
            self._reads += 1
            if self._fail_after is not None and self._reads > self._fail_after:
                return False, None
            if self._frames:
                item = self._frames.pop(0) if (len(self._frames) > 1 or not self._repeat) else self._frames[0]
                if item[1] is not None:
                    # Emit a fresh array with subtle per-frame variation like a real sensor
                    arr = item[1].copy()
                    arr = ((arr.astype(np.int16) + self._reads) % 256).astype(np.uint8)
                    return item[0], arr
                return item
            # Emit a textured gradient frame with per-frame shift (models a live webcam)
            base = np.arange(640, dtype=np.int16)[None, :, None]
            arr = np.broadcast_to(((base + (self._reads * 5)) % 256).astype(np.uint8), (480, 640, 3)).copy()
            time.sleep(0.005)
            return True, arr

    def release(self) -> None:
        self.released = True
        self._opened = False


class _FakeCV2:
    __version__ = "4.9.0-test"
    __file__ = "<fake-cv2>"
    CAP_DSHOW = 700
    CAP_MSMF = 1400
    CAP_V4L2 = 200
    CAP_AVFOUNDATION = 1200
    CAP_ANY = 0
    CAP_PROP_BUFFERSIZE = 38
    CAP_PROP_FRAME_WIDTH = 3
    CAP_PROP_FRAME_HEIGHT = 4
    CAP_PROP_FPS = 5

    def __init__(self, factory):
        self._factory = factory
        self.calls: list[tuple[int, int | None, _FakeCapture]] = []
        self._lock = threading.Lock()

    def VideoCapture(self, index, backend=None):
        cap = self._factory(index, backend)
        with self._lock:
            self.calls.append((index, backend, cap))
        return cap


def _wait_until(pred, timeout: float = 2.0, step: float = 0.01) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(step)
    return False


class TestCameraManager(unittest.TestCase):
    def test_windows_backend_fallback_order(self):
        fake = _FakeCV2(lambda i, b: _FakeCapture(i, b))
        backends = get_backend_candidates(fake, platform_name="win32")
        self.assertEqual(
            [name for name, _ in backends],
            ["CAP_DSHOW", "CAP_MSMF", "CAP_ANY"],
        )

    def test_linux_and_darwin_backend_order(self):
        fake = _FakeCV2(lambda i, b: _FakeCapture(i, b))
        self.assertEqual(
            [name for name, _ in get_backend_candidates(fake, platform_name="linux")],
            ["CAP_V4L2", "CAP_ANY"],
        )
        self.assertEqual(
            [name for name, _ in get_backend_candidates(fake, platform_name="darwin")],
            ["CAP_AVFOUNDATION", "CAP_ANY"],
        )

    def test_validate_cv2_detects_broken_namespace_module(self):
        broken = types.SimpleNamespace(__file__=None, __version__=None)
        ok, _, msg = validate_cv2(broken)
        self.assertFalse(ok)
        self.assertIn("missing VideoCapture", msg)

    def test_windows_warmup_rejects_empty_dshow_and_falls_back_to_msmf(self):
        # Use a textured frame so MSMF is immediately recognized as a live camera
        base = np.arange(640, dtype=np.int16)[None, :, None]
        good_frame = np.broadcast_to((base % 256).astype(np.uint8), (480, 640, 3)).copy()

        def factory(idx, backend):
            if backend == _FakeCV2.CAP_DSHOW:
                # Driver lies isOpened()==True but returns empty frames
                return _FakeCapture(idx, backend, opened=True, frames=[(False, None)], repeat_frame=True)
            if backend == _FakeCV2.CAP_MSMF:
                return _FakeCapture(idx, backend, opened=True, frames=[(True, good_frame)])
            return _FakeCapture(idx, backend, opened=False)

        fake = _FakeCV2(factory)
        mgr = CameraManager(cv2_mod=fake, platform_name="win32", get_index_fn=lambda: 0, warmup_timeout=0.25)
        try:
            self.assertTrue(mgr.acquire("gestures"))
            self.assertTrue(_wait_until(lambda: mgr.state == STATE_ACTIVE, timeout=4.0))
            info = mgr.get_opened_info()
            self.assertEqual(info["index"], 0)
            self.assertEqual(info["backend"], "CAP_MSMF")
            # Failed DSHOW capture must have been released
            dshow_caps = [c for _, b, c in fake.calls if b == _FakeCV2.CAP_DSHOW]
            self.assertTrue(dshow_caps and all(c.released for c in dshow_caps))
            # Windows sets width/height without forcing BUFFERSIZE/FPS before first read
            msmf_cap = [c for _, b, c in fake.calls if b == _FakeCV2.CAP_MSMF][0]
            self.assertEqual(msmf_cap.props.get(_FakeCV2.CAP_PROP_FRAME_WIDTH), 640)
            self.assertEqual(msmf_cap.props.get(_FakeCV2.CAP_PROP_FRAME_HEIGHT), 480)
            self.assertNotIn(_FakeCV2.CAP_PROP_BUFFERSIZE, msmf_cap.props)
            self.assertNotIn(_FakeCV2.CAP_PROP_FPS, msmf_cap.props)
        finally:
            mgr.shutdown()

    def test_windows_retries_native_defaults_when_set_breaks_frames(self):
        good_frame = np.arange(720 * 1280 * 3, dtype=np.uint8).reshape((720, 1280, 3))

        class _RejectSetCapture(_FakeCapture):
            def read(self):
                # If caller forced width/height, simulate driver returning empty frames
                if _FakeCV2.CAP_PROP_FRAME_WIDTH in self.props or _FakeCV2.CAP_PROP_FRAME_HEIGHT in self.props:
                    return False, None
                return super().read()

        def factory(idx, backend):
            if idx == 0 and backend == _FakeCV2.CAP_DSHOW:
                return _RejectSetCapture(idx, backend, opened=True, frames=[(True, good_frame)])
            return _FakeCapture(idx, backend, opened=False)

        fake = _FakeCV2(factory)
        mgr = CameraManager(cv2_mod=fake, platform_name="win32", get_index_fn=lambda: 0, warmup_timeout=0.2)
        try:
            mgr.acquire("gestures")
            self.assertTrue(_wait_until(lambda: mgr.state == STATE_ACTIVE, timeout=2.5))
            info = mgr.get_opened_info()
            self.assertEqual(info["index"], 0)
            self.assertEqual(info["backend"], "CAP_DSHOW")
            # First attempt (with cap.set) was released; second attempt (native defaults) won
            self.assertEqual(len(fake.calls), 2)
            self.assertTrue(fake.calls[0][2].released)
            self.assertFalse(fake.calls[1][2].released)
            self.assertEqual(fake.calls[1][2].props, {})
        finally:
            mgr.shutdown()

    def test_gesture_tracker_unique_consumer_ids_prevent_rapid_toggle_race(self):
        from core.gesture_tracker import GestureTracker

        fake = _FakeCV2(lambda i, b: _FakeCapture(i, b))
        mgr = CameraManager(cv2_mod=fake, platform_name="win32", get_index_fn=lambda: 0, warmup_timeout=0.25)
        try:
            gt1 = GestureTracker(camera_index=0, camera_manager=mgr)
            gt2 = GestureTracker(camera_index=0, camera_manager=mgr)
            self.assertNotEqual(gt1._consumer_name, gt2._consumer_name)
            mgr.acquire(gt1._consumer_name)
            mgr.acquire(gt2._consumer_name)
            self.assertTrue(_wait_until(lambda: mgr.state == STATE_ACTIVE, timeout=2.0))
            # Late release from gt1 must NOT kill gt2's camera subscription
            mgr.release(gt1._consumer_name)
            self.assertEqual(mgr.state, STATE_ACTIVE)
            self.assertEqual(mgr.get_active_consumers(), {gt2._consumer_name})
            # Releasing gt2 releases the hardware cleanly
            mgr.release(gt2._consumer_name)
            self.assertEqual(mgr.state, STATE_IDLE)
        finally:
            mgr.shutdown()

    def test_index_fallback_when_saved_index_fails(self):
        good_frame = np.zeros((480, 640, 3), dtype=np.uint8)

        def factory(idx, backend):
            if idx == 2:
                return _FakeCapture(idx, backend, opened=False)
            if idx == 0 and backend == _FakeCV2.CAP_DSHOW:
                return _FakeCapture(idx, backend, opened=True, frames=[(True, good_frame)])
            return _FakeCapture(idx, backend, opened=False)

        fake = _FakeCV2(factory)
        mgr = CameraManager(cv2_mod=fake, platform_name="win32", get_index_fn=lambda: 2, warmup_timeout=0.25)
        try:
            mgr.acquire("gestures")
            self.assertTrue(_wait_until(lambda: mgr.state == STATE_ACTIVE, timeout=2.5))
            info = mgr.get_opened_info()
            self.assertEqual(info["index"], 0)
            self.assertEqual(info["backend"], "CAP_DSHOW")
        finally:
            mgr.shutdown()

    def test_windows_error_surfaces_actionable_privacy_message(self):
        fake = _FakeCV2(lambda i, b: _FakeCapture(i, b, opened=False))
        states: list[tuple[str, str]] = []
        mgr = CameraManager(cv2_mod=fake, platform_name="win32", get_index_fn=lambda: 0, warmup_timeout=0.2)
        mgr.add_state_listener(lambda s, d: states.append((s, d)))
        try:
            mgr.acquire("gestures")
            self.assertTrue(_wait_until(lambda: mgr.state == STATE_ERROR, timeout=2.5))
            self.assertIn("Privacy & security", mgr.last_error)
            self.assertIn("Let desktop apps access your camera", mgr.last_error)
            # Consumers cleared cleanly on fatal open failure so next toggle retries 0 -> 1
            self.assertEqual(mgr.get_active_consumers(), set())
            self.assertTrue(any(s == STATE_ERROR for s, _ in states))
        finally:
            mgr.shutdown()

    def test_shared_stream_ref_counting_gestures_and_pilot_feed(self):
        fake = _FakeCV2(lambda i, b: _FakeCapture(i, b))
        mgr = CameraManager(cv2_mod=fake, platform_name="win32", get_index_fn=lambda: 0, warmup_timeout=0.25)
        try:
            # 0 -> 1: opens single VideoCapture
            self.assertTrue(mgr.acquire("gestures"))
            self.assertTrue(_wait_until(lambda: mgr.state == STATE_ACTIVE, timeout=2.0))
            self.assertEqual(len(fake.calls), 1)
            cap = fake.calls[0][2]

            # 1 -> 2: second consumer shares exact same stream, ZERO extra opens
            self.assertTrue(mgr.acquire("pilot_feed"))
            self.assertEqual(len(fake.calls), 1)
            self.assertEqual(mgr.get_active_consumers(), {"gestures", "pilot_feed"})

            fid1, frame1, _ = mgr.get_latest_frame(0, timeout=1.0, consumer_name="gestures")
            fid2, frame2, _ = mgr.get_latest_frame(0, timeout=1.0, consumer_name="pilot_feed")
            self.assertIsNotNone(frame1)
            self.assertIsNotNone(frame2)
            # Shared frame must be read-only to prevent in-place mutation races
            self.assertFalse(frame1.flags.writeable)
            self.assertFalse(frame2.flags.writeable)

            # 2 -> 1: releasing pilot_feed keeps camera open & delivering frames to gestures
            mgr.release("pilot_feed")
            self.assertFalse(cap.released)
            self.assertEqual(mgr.state, STATE_ACTIVE)
            fid3, frame3, _ = mgr.get_latest_frame(fid1, timeout=1.0, consumer_name="gestures")
            self.assertGreater(fid3, fid1)
            self.assertIsNotNone(frame3)

            # 1 -> 0: releasing last consumer stops capture thread and releases webcam
            mgr.release("gestures")
            self.assertTrue(cap.released)
            self.assertEqual(mgr.state, STATE_IDLE)
            self.assertEqual(mgr.get_active_consumers(), set())
        finally:
            mgr.shutdown()

    def test_slow_consumer_skips_stale_frames(self):
        fake = _FakeCV2(lambda i, b: _FakeCapture(i, b))
        mgr = CameraManager(cv2_mod=fake, platform_name="win32", get_index_fn=lambda: 0, warmup_timeout=0.25)
        try:
            mgr.acquire("gestures")
            mgr.acquire("pilot_feed")
            self.assertTrue(_wait_until(lambda: mgr.state == STATE_ACTIVE, timeout=2.0))
            fid_a, _, _ = mgr.get_latest_frame(0, timeout=1.0)
            time.sleep(0.1)
            fid_b, frame_b, _ = mgr.get_latest_frame(fid_a, timeout=1.0)
            self.assertIsNotNone(frame_b)
            # Multiple frames arrived during sleep; consumer jumped directly to newest
            self.assertGreater(fid_b, fid_a + 1)
        finally:
            mgr.shutdown()

    def test_reconnect_after_consecutive_failures_and_recover(self):
        attempts = {"count": 0}

        def factory(idx, backend):
            attempts["count"] += 1
            if attempts["count"] == 1:
                # First open works briefly, then stops delivering frames
                return _FakeCapture(idx, backend, opened=True, fail_after=3)
            return _FakeCapture(idx, backend, opened=True)

        fake = _FakeCV2(factory)
        seen_states: list[str] = []
        mgr = CameraManager(
            cv2_mod=fake,
            platform_name="win32",
            get_index_fn=lambda: 0,
            warmup_timeout=0.25,
            max_consecutive_failures=3,
            max_reconnect_attempts=2,
            reconnect_backoffs=(0.05, 0.05),
        )
        mgr.add_state_listener(lambda s, _d: seen_states.append(s))
        try:
            mgr.acquire("gestures")
            self.assertTrue(
                _wait_until(lambda: STATE_RECONNECTING in seen_states and mgr.state == STATE_ACTIVE, timeout=3.0)
            )
            self.assertGreaterEqual(attempts["count"], 2)
            # First capture was cleanly released before reopening
            self.assertTrue(fake.calls[0][2].released)
        finally:
            mgr.shutdown()

    def test_probe_indices_skips_active_camera(self):
        fake = _FakeCV2(lambda i, b: _FakeCapture(i, b))
        mgr = CameraManager(cv2_mod=fake, platform_name="win32", get_index_fn=lambda: 0, warmup_timeout=0.25)
        try:
            mgr.acquire("gestures")
            self.assertTrue(_wait_until(lambda: mgr.state == STATE_ACTIVE, timeout=2.0))
            calls_before = len(fake.calls)
            cams = mgr.probe_indices(max_indices=2, win_names=["Integrated Cam", "USB Cam"])
            indices = [c["index"] for c in cams]
            self.assertIn(0, indices)
            # Index 0 must NOT have been re-opened during probing
            reopened_zero = [c for i, _, c in fake.calls[calls_before:] if i == 0]
            self.assertEqual(reopened_zero, [])
        finally:
            mgr.shutdown()

    def test_live_camera_switch_keeps_consumers(self):
        fake = _FakeCV2(lambda i, b: _FakeCapture(i, b))
        mgr = CameraManager(cv2_mod=fake, platform_name="win32", get_index_fn=lambda: 0, warmup_timeout=0.25)
        try:
            mgr.acquire("gestures")
            mgr.acquire("pilot_feed")
            self.assertTrue(_wait_until(lambda: mgr.state == STATE_ACTIVE, timeout=2.0))
            self.assertEqual(mgr.get_opened_info()["index"], 0)
            mgr.set_camera_index(1)
            self.assertTrue(_wait_until(lambda: mgr.get_opened_info()["index"] == 1 and mgr.state == STATE_ACTIVE, timeout=2.0))
            self.assertEqual(mgr.get_active_consumers(), {"gestures", "pilot_feed"})
            self.assertTrue(fake.calls[0][2].released)
        finally:
            mgr.shutdown()

    def test_actionable_error_message_for_broken_cv2(self):
        msg = actionable_camera_error(platform_name="win32", cv2_error="missing VideoCapture")
        self.assertIn("opencv-contrib-python", msg)

    def test_windows_skips_static_virtual_cam_for_live_hardware_cam(self):
        from core.camera_manager import is_virtual_camera_name, normalize_bgr_frame

        self.assertTrue(is_virtual_camera_name("NVIDIA Broadcast"))
        self.assertTrue(is_virtual_camera_name("OBS Virtual Camera"))
        self.assertFalse(is_virtual_camera_name("HP TrueVision HD Camera"))

        # Test normalization of 2D gray and 4ch BGRA to contiguous uint8 BGR
        gray = np.full((60, 80), 120, dtype=np.uint8)
        bgr_g = normalize_bgr_frame(gray)
        self.assertEqual(bgr_g.shape, (60, 80, 3))
        self.assertTrue(bgr_g.flags["C_CONTIGUOUS"])
        bgra = np.full((60, 80, 4), 200, dtype=np.uint8)
        bgr_a = normalize_bgr_frame(bgra)
        self.assertEqual(bgr_a.shape, (60, 80, 3))
        self.assertTrue(bgr_a.flags["C_CONTIGUOUS"])

        # idx=1 outputs a completely frozen static graphic; idx=0 outputs live changing frames
        static_img = np.arange(480 * 640 * 3, dtype=np.uint8).reshape((480, 640, 3))

        class _StaticCap(_FakeCapture):
            def read(self):
                self._reads += 1
                return True, static_img.copy()

        class _LiveCap(_FakeCapture):
            def read(self):
                self._reads += 1
                base = np.arange(640, dtype=np.int16)[None, :, None]
                return True, np.broadcast_to(((base + (self._reads * 23)) % 256).astype(np.uint8), (480, 640, 3)).copy()

        def factory(idx, backend):
            if idx == 1 and backend == _FakeCV2.CAP_DSHOW:
                return _StaticCap(idx, backend, opened=True)
            if idx == 0 and backend == _FakeCV2.CAP_DSHOW:
                return _LiveCap(idx, backend, opened=True)
            return _FakeCapture(idx, backend, opened=False)

        fake = _FakeCV2(factory)
        mgr = CameraManager(cv2_mod=fake, platform_name="win32", get_index_fn=lambda: 1, warmup_timeout=0.25)
        try:
            mgr.acquire("gestures")
            self.assertTrue(_wait_until(lambda: mgr.state == STATE_ACTIVE, timeout=2.5))
            info = mgr.get_opened_info()
            self.assertEqual(info["index"], 0)
            self.assertEqual(info["backend"], "CAP_DSHOW")
        finally:
            mgr.shutdown()

    def test_session_only_camera_index_ignores_disk_and_strict_index(self):
        from memory import config_manager

        # Session camera index must always reset to default system camera 0 (ignoring api_keys.json)
        config_manager.save_camera_index(None)
        self.assertEqual(config_manager.get_camera_index(), 0)
        self.assertFalse(config_manager.is_camera_user_selected())
        config_manager.save_camera_index(1)
        self.assertEqual(config_manager.get_camera_index(), 1)
        self.assertTrue(config_manager.is_camera_user_selected())
        config_manager.save_camera_index(None)
        self.assertEqual(config_manager.get_camera_index(), 0)
        self.assertFalse(config_manager.is_camera_user_selected())

        # strict_index=True must ONLY attempt the chosen index (never jump to index 0)
        fake = _FakeCV2(lambda i, b: _FakeCapture(i, b, opened=(i == 0)))
        mgr = CameraManager(cv2_mod=fake, platform_name="win32", get_index_fn=lambda: 0, warmup_timeout=0.15)
        try:
            mgr.acquire("gestures", camera_index=2, strict_index=True)
            self.assertTrue(_wait_until(lambda: mgr.state == STATE_ERROR, timeout=2.0))
            tried_indices = {i for i, _, _ in fake.calls}
            self.assertEqual(tried_indices, {2})
        finally:
            mgr.shutdown()


if __name__ == "__main__":
    unittest.main()
