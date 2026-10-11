import math
import os
import sys
import tempfile
import time
import unittest
from unittest import mock


REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
LIB_ROOT = os.path.join(REPO_ROOT, "Omniscient", "lib")
if LIB_ROOT not in sys.path:
    sys.path.insert(0, LIB_ROOT)

from stream.native_boundary import NATIVE_CAPTURE_BLACK_FRAME, NativeCaptureBoundary
from stream.c4d_actions import ActionResult, C4DActions, MainThreadActionQueue
from stream.viewport_capture import ViewportCapture, ViewportFrame


class NativeBoundaryTests(unittest.TestCase):
    def test_native_boundary_default_is_enabled_when_env_var_unset(self):
        key = "OMNISCIENT_C4D_NATIVE_CAPTURE"
        original = os.environ.get(key)
        original_probe = NativeCaptureBoundary._bridge_exists_on_disk
        try:
            os.environ.pop(key, None)
            NativeCaptureBoundary._bridge_exists_on_disk = lambda self: True
            boundary = NativeCaptureBoundary()
            self.assertTrue(boundary.is_enabled())
        finally:
            NativeCaptureBoundary._bridge_exists_on_disk = original_probe
            if original is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = original

    def test_native_boundary_can_be_forced_on(self):
        key = "OMNISCIENT_C4D_NATIVE_CAPTURE"
        original = os.environ.get(key)
        try:
            os.environ[key] = "1"
            boundary = NativeCaptureBoundary()
            self.assertTrue(boundary.is_enabled())
        finally:
            if original is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = original

    def test_native_boundary_can_be_forced_off(self):
        key = "OMNISCIENT_C4D_NATIVE_CAPTURE"
        original = os.environ.get(key)
        try:
            os.environ[key] = "0"
            boundary = NativeCaptureBoundary()
            self.assertFalse(boundary.is_enabled())
            self.assertFalse(boundary.is_available())
        finally:
            if original is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = original

    def test_native_boundary_missing_library_reports_error(self):
        boundary = NativeCaptureBoundary(
            enabled=True,
            library_path="/tmp/omniscient_missing_native_boundary.dylib",
        )
        self.assertFalse(boundary.is_available())
        self.assertIn("not found", (boundary.last_error() or ""))

    def test_native_boundary_capture_through_mocked_library(self):
        class _FakeFn:
            def __init__(self, callback):
                self._callback = callback
                self.argtypes = None
                self.restype = None

            def __call__(self, *args):
                return self._callback(*args)

        class _FakeLib:
            def __init__(self):
                self.OmniscientNative_GetAbiVersion = _FakeFn(lambda: 1)
                self.OmniscientNative_IsReady = _FakeFn(lambda: 1)

                def _capture(width, height, stride, dst, _dst_size, _flags):
                    total = int(stride) * int(height)
                    for idx in range(total):
                        dst[idx] = (idx * 3) % 251
                    return 0

                self.OmniscientNative_CaptureViewportRGBA = _FakeFn(_capture)

        with tempfile.NamedTemporaryFile() as handle:
            boundary = NativeCaptureBoundary(
                enabled=True,
                library_path=handle.name,
                cdll_loader=lambda _path: _FakeLib(),
            )
            self.assertTrue(boundary.is_available())
            rgba = boundary.capture_rgba(2, 2)
            self.assertIsNotNone(rgba)
            self.assertEqual(len(rgba), 16)
            self.assertEqual(rgba[0], 0)
            self.assertEqual(rgba[1], 3)
            rgba_second = boundary.capture_rgba(2, 2)
            self.assertEqual(rgba, rgba_second)
            self.assertIsNot(rgba, rgba_second)

    def test_native_boundary_can_suspend_capture(self):
        calls = []

        class _FakeFn:
            def __init__(self, callback):
                self._callback = callback
                self.argtypes = None
                self.restype = None

            def __call__(self, *args):
                return self._callback(*args)

        class _FakeLib:
            def __init__(self):
                self.OmniscientNative_GetAbiVersion = _FakeFn(lambda: 1)
                self.OmniscientNative_IsReady = _FakeFn(lambda: 1)
                self.OmniscientNative_CaptureViewportRGBA = _FakeFn(lambda *_args: 0)
                self.OmniscientNative_SuspendCaptureForMs = _FakeFn(lambda duration_ms: calls.append(int(duration_ms)) or 0)

        with tempfile.NamedTemporaryFile() as handle:
            boundary = NativeCaptureBoundary(
                enabled=True,
                library_path=handle.name,
                cdll_loader=lambda _path: _FakeLib(),
            )
            self.assertTrue(boundary.suspend_capture_for_ms(250))
            self.assertEqual(calls, [250])

    def test_transient_not_ready_during_native_suspend_does_not_disable_worker_capture(self):
        capture = ViewportCapture()

        class _SuspendedBoundary:
            def is_enabled(self):
                return True

            def suspend_capture_for_ms(self, _duration_ms):
                return True

            def capture_rgba(self, _width, _height, flags=0):
                self._flags = flags
                return None

            def last_capture_rc(self):
                return -11

            def last_error(self):
                return "native boundary is not ready"

            def snapshot(self):
                return {"enabled": True}

        capture._native_boundary = _SuspendedBoundary()
        capture._last_good_rgba = bytes([0, 0, 0, 255])
        capture._last_good_width = 1
        capture._last_good_height = 1
        self.assertTrue(capture.suspend_native_capture_for_ms(200))
        self.assertIsNone(capture.capture_tick_native_cached_only(force=True))
        self.assertFalse(capture._worker_native_unavailable)

    def test_single_not_ready_reuses_last_good_frame_without_disabling_worker_capture(self):
        capture = ViewportCapture()
        capture.configure(1, 1, target_fps=30)
        self.assertTrue(capture.start())

        class _TransientBoundary:
            def is_enabled(self):
                return True

            def capture_rgba(self, _width, _height, flags=0):
                self._flags = flags
                return None

            def last_capture_rc(self):
                return -11

            def last_error(self):
                return "native boundary is not ready"

            def snapshot(self):
                return {"enabled": True}

        capture._native_boundary = _TransientBoundary()
        capture._last_good_rgba = bytes([1, 2, 3, 255])
        capture._last_good_width = 1
        capture._last_good_height = 1
        capture._last_good_frame = ViewportFrame(frame_id=1, width=capture._last_good_width,
            height=capture._last_good_height, rgba_bytes=capture._last_good_rgba, depth_bytes=None,
            metadata={"captureTimeNs": 123, "sourceRenderId": 1, "captureMode": "viewport"}, capture_time_ns=123)
        frame = capture._capture_frame_native_cached_only(1, 1)
        self.assertIsNotNone(frame)
        self.assertTrue(frame.metadata.get("colorFrameReused"))
        self.assertEqual(frame.metadata.get("colorReuseReason"), "native_cached_only_not_ready")
        self.assertFalse(capture._worker_native_unavailable)
        self.assertEqual(capture._worker_native_not_ready_streak, 1)

    def test_native_not_ready_suspends_follow_up_capture_attempts(self):
        capture = ViewportCapture()
        calls = []

        class _Boundary:
            def is_enabled(self):
                return True

            def last_capture_rc(self):
                return -11

            def last_error(self):
                return "native boundary is not ready"

            def snapshot(self):
                return {"enabled": True}

        capture._native_boundary = _Boundary()
        capture._call_native_capture = lambda *_args: calls.append("capture") or None
        capture._native_not_ready_suspend_ms = 100

        self.assertIsNone(capture._capture_rgba_native(1, 1))
        self.assertEqual(calls, ["capture"])
        self.assertEqual(capture.stats.native_frames_failed, 0)
        self.assertGreater(capture._native_capture_suspended_until_mono, time.monotonic())

        capture._capture_rgba_native(1, 1)
        self.assertEqual(calls, ["capture"])

    def test_worker_native_cached_only_falls_back_to_main_thread_on_stale_identical_frames(self):
        capture = ViewportCapture()
        capture._native_stale_redraw_streak = 1

        class _Boundary:
            def is_enabled(self):
                return True

            def last_capture_rc(self):
                return 0

            def last_error(self):
                return None

            def snapshot(self):
                return {"enabled": True}

        capture._native_boundary = _Boundary()
        capture.update_control_trace({"controlEventId": 1})
        capture._capture_rgba_native = lambda _width, _height: bytes([9, 8, 7, 255])

        frame1 = capture._capture_frame_native_cached_only(1, 1)
        frame2 = capture._capture_frame_native_cached_only(1, 1)

        self.assertIsNotNone(frame1)
        self.assertIsNone(frame2)
        self.assertTrue(capture._worker_native_unavailable)

    def test_native_boundary_ready_probe_is_advisory_by_default(self):
        class _FakeFn:
            def __init__(self, callback):
                self._callback = callback
                self.argtypes = None
                self.restype = None

            def __call__(self, *args):
                return self._callback(*args)

        class _FakeLib:
            def __init__(self):
                self.OmniscientNative_GetAbiVersion = _FakeFn(lambda: 1)
                self.OmniscientNative_IsReady = _FakeFn(lambda: 0)

                def _capture(width, height, stride, dst, _dst_size, _flags):
                    total = int(stride) * int(height)
                    for idx in range(total):
                        dst[idx] = (idx * 11) % 251
                    return 0

                self.OmniscientNative_CaptureViewportRGBA = _FakeFn(_capture)

        with tempfile.NamedTemporaryFile() as handle:
            with mock.patch.dict(os.environ, {"OMNISCIENT_C4D_NATIVE_STRICT_READY": "0"}, clear=False):
                boundary = NativeCaptureBoundary(
                    enabled=True,
                    library_path=handle.name,
                    cdll_loader=lambda _path: _FakeLib(),
                )
                rgba = boundary.capture_rgba(2, 2)
                self.assertIsNotNone(rgba)
                self.assertEqual(len(rgba), 16)

    def test_native_boundary_ready_probe_can_hard_stop_when_requested(self):
        class _FakeFn:
            def __init__(self, callback):
                self._callback = callback
                self.argtypes = None
                self.restype = None

            def __call__(self, *args):
                return self._callback(*args)

        class _FakeLib:
            def __init__(self):
                self.OmniscientNative_GetAbiVersion = _FakeFn(lambda: 1)
                self.OmniscientNative_IsReady = _FakeFn(lambda: 0)
                self.OmniscientNative_CaptureViewportRGBA = _FakeFn(lambda *_args: 0)

        with tempfile.NamedTemporaryFile() as handle:
            with mock.patch.dict(os.environ, {"OMNISCIENT_C4D_NATIVE_STRICT_READY": "1"}, clear=False):
                boundary = NativeCaptureBoundary(
                    enabled=True,
                    library_path=handle.name,
                    cdll_loader=lambda _path: _FakeLib(),
                )
                rgba = boundary.capture_rgba(2, 2)
                self.assertIsNone(rgba)
                self.assertEqual(boundary.last_capture_rc(), -11)

    def test_native_boundary_not_ready_is_always_blocked_for_c4d_plugin_modules(self):
        class _FakeFn:
            def __init__(self, callback):
                self._callback = callback
                self.argtypes = None
                self.restype = None

            def __call__(self, *args):
                return self._callback(*args)

        class _FakeLib:
            def __init__(self):
                self.capture_called = False
                self.OmniscientNative_GetAbiVersion = _FakeFn(lambda: 1)
                self.OmniscientNative_IsReady = _FakeFn(lambda: 0)

                def _capture(*_args):
                    self.capture_called = True
                    return 0

                self.OmniscientNative_CaptureViewportRGBA = _FakeFn(_capture)

        key_required = "OMNISCIENT_C4D_NATIVE_REQUIRED_C4D_VERSION"
        key_strict = "OMNISCIENT_C4D_NATIVE_STRICT_READY"
        old_required = os.environ.get(key_required)
        old_strict = os.environ.get(key_strict)
        existing = sys.modules.get("c4d")

        class _FakeC4D:
            @staticmethod
            def GetC4DVersion():
                return 2026001

        try:
            os.environ[key_required] = "2026001"
            os.environ[key_strict] = "0"
            sys.modules["c4d"] = _FakeC4D()
            fake_lib = _FakeLib()
            with tempfile.NamedTemporaryFile(suffix=".xlib") as handle, mock.patch(
                "stream.native_boundary._symbol_image_path", side_effect=lambda _fn: os.path.realpath(handle.name)
            ):
                boundary = NativeCaptureBoundary(
                    enabled=True,
                    library_path=handle.name,
                    cdll_loader=lambda _path: fake_lib,
                )
                rgba = boundary.capture_rgba(2, 2)
                self.assertIsNone(rgba)
                self.assertEqual(boundary.last_capture_rc(), -11)
                self.assertFalse(fake_lib.capture_called)
                self.assertIn("blocked for safety", str(boundary.last_error() or ""))
        finally:
            if old_required is None:
                os.environ.pop(key_required, None)
            else:
                os.environ[key_required] = old_required
            if old_strict is None:
                os.environ.pop(key_strict, None)
            else:
                os.environ[key_strict] = old_strict
            if existing is None:
                sys.modules.pop("c4d", None)
            else:
                sys.modules["c4d"] = existing

    def test_native_boundary_candidates_include_c4d_platform_suffixes(self):
        boundary = NativeCaptureBoundary(enabled=False)
        candidates = boundary._candidate_paths()
        self.assertTrue(any(path.endswith(".xdl64") for path in candidates))
        self.assertTrue(any(path.endswith(".xso64") for path in candidates))

    def test_native_boundary_honors_required_host_version_guard(self):
        key = "OMNISCIENT_C4D_NATIVE_REQUIRED_C4D_VERSION"
        original = os.environ.get(key)
        existing = sys.modules.get("c4d")

        class _FakeC4D:
            @staticmethod
            def GetC4DVersion():
                return 2026001

        try:
            os.environ[key] = "2026002"
            sys.modules["c4d"] = _FakeC4D()
            with tempfile.NamedTemporaryFile(suffix=".xlib") as handle:
                boundary = NativeCaptureBoundary(enabled=True, library_path=handle.name)
                self.assertFalse(boundary.is_available())
                self.assertIn("host version mismatch", str(boundary.last_error() or ""))
        finally:
            if original is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = original
            if existing is None:
                sys.modules.pop("c4d", None)
            else:
                sys.modules["c4d"] = existing

    def test_native_boundary_allows_newer_host_than_required_guard(self):
        key = "OMNISCIENT_C4D_NATIVE_REQUIRED_C4D_VERSION"
        original = os.environ.get(key)
        existing = sys.modules.get("c4d")

        class _FakeFn:
            def __init__(self, callback):
                self._callback = callback
                self.argtypes = None
                self.restype = None

            def __call__(self, *args):
                return self._callback(*args)

        class _FakeLib:
            def __init__(self):
                self.OmniscientNative_GetAbiVersion = _FakeFn(lambda: 1)
                self.OmniscientNative_GetApiVersion = _FakeFn(lambda: 2026100)
                self.OmniscientNative_IsReady = _FakeFn(lambda: 0)
                self.OmniscientNative_CaptureViewportRGBA = _FakeFn(lambda *_args: 0)

        class _FakeC4D:
            @staticmethod
            def GetC4DVersion():
                return 2026102

        try:
            os.environ[key] = "2026000"
            sys.modules["c4d"] = _FakeC4D()
            with tempfile.NamedTemporaryFile(suffix=".xlib") as handle, mock.patch(
                "stream.native_boundary._symbol_image_path", side_effect=lambda _fn: os.path.realpath(handle.name)
            ):
                boundary = NativeCaptureBoundary(
                    enabled=True,
                    library_path=handle.name,
                    cdll_loader=lambda _path: _FakeLib(),
                )
                # Guard passes (host >= required), library remains available.
                self.assertTrue(boundary.is_available())
        finally:
            if original is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = original
            if existing is None:
                sys.modules.pop("c4d", None)
            else:
                sys.modules["c4d"] = existing

    def test_native_boundary_refuses_xlib_without_required_host_guard(self):
        key = "OMNISCIENT_C4D_NATIVE_REQUIRED_C4D_VERSION"
        original = os.environ.get(key)
        try:
            os.environ.pop(key, None)
            with tempfile.NamedTemporaryFile(suffix=".xlib") as handle:
                boundary = NativeCaptureBoundary(enabled=True, library_path=handle.name)
                self.assertFalse(boundary.is_available())
                self.assertIn("OMNISCIENT_C4D_NATIVE_REQUIRED_C4D_VERSION", str(boundary.last_error() or ""))
        finally:
            if original is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = original

    def test_native_boundary_rejects_bridge_built_for_newer_c4d_api(self):
        class _FakeFn:
            def __init__(self, callback):
                self._callback = callback
                self.argtypes = None
                self.restype = None

            def __call__(self, *args):
                return self._callback(*args)

        class _FakeLib:
            def __init__(self):
                self.OmniscientNative_GetAbiVersion = _FakeFn(lambda: 1)
                self.OmniscientNative_GetApiVersion = _FakeFn(lambda: 2026100)
                self.OmniscientNative_IsReady = _FakeFn(lambda: 0)
                self.OmniscientNative_CaptureViewportRGBA = _FakeFn(lambda *_args: 0)

        existing = sys.modules.get("c4d")

        class _FakeC4D:
            @staticmethod
            def GetC4DVersion():
                return 2026000

        try:
            sys.modules["c4d"] = _FakeC4D()
            with mock.patch.dict(
                os.environ,
                {"OMNISCIENT_C4D_NATIVE_REQUIRED_C4D_VERSION": "2026000"},
                clear=False,
            ):
                with tempfile.NamedTemporaryFile(suffix=".xlib") as handle, mock.patch(
                    "stream.native_boundary._symbol_image_path", side_effect=lambda _fn: os.path.realpath(handle.name)
                ):
                    boundary = NativeCaptureBoundary(
                        enabled=True,
                        library_path=handle.name,
                        cdll_loader=lambda _path: _FakeLib(),
                    )
                    self.assertFalse(boundary.is_available())
                    self.assertIn("native plugin API mismatch", str(boundary.last_error() or ""))
        finally:
            if existing is None:
                sys.modules.pop("c4d", None)
            else:
                sys.modules["c4d"] = existing

    def test_native_boundary_uses_process_image_when_registered_without_required_guard(self):
        key = "OMNISCIENT_C4D_NATIVE_REQUIRED_C4D_VERSION"
        original = os.environ.get(key)
        original_collect = NativeCaptureBoundary.__dict__["_collect_c4d_host_context"]
        original_try_bind = NativeCaptureBoundary._try_bind_symbols_from_process_image

        def _collect(_path):
            return {
                "plugin_registered": True,
                "plugin_registered_any_type": True,
                "c4d_version": 2026102,
                "startup_write_path": "/tmp",
                "prefs_plugins_dir": "/tmp/plugins",
                "bridge_in_prefs_plugins": True,
            }

        def _bind_from_process(self, path):
            self._library = object()
            self._loaded_path = path
            self._last_error = None
            self._capture_fn = object()
            return True

        try:
            os.environ.pop(key, None)
            NativeCaptureBoundary._collect_c4d_host_context = staticmethod(_collect)
            NativeCaptureBoundary._try_bind_symbols_from_process_image = _bind_from_process
            with tempfile.NamedTemporaryFile(suffix=".xlib") as handle:
                boundary = NativeCaptureBoundary(enabled=True, library_path=handle.name, cdll_loader=None)
                self.assertTrue(boundary.is_available())
                self.assertIsNone(boundary.last_error())
        finally:
            NativeCaptureBoundary._collect_c4d_host_context = original_collect
            NativeCaptureBoundary._try_bind_symbols_from_process_image = original_try_bind
            if original is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = original

    def test_native_boundary_refuses_direct_plugin_load_when_registered_rebind_fails(self):
        key_required = "OMNISCIENT_C4D_NATIVE_REQUIRED_C4D_VERSION"
        key_allow = "OMNISCIENT_C4D_NATIVE_ALLOW_DIRECT_PLUGIN_LOAD"
        old_required = os.environ.get(key_required)
        old_allow = os.environ.get(key_allow)
        original_collect = NativeCaptureBoundary.__dict__["_collect_c4d_host_context"]
        original_try_bind = NativeCaptureBoundary._try_bind_symbols_from_process_image
        original_try_bind_loaded = NativeCaptureBoundary._try_bind_symbols_from_loaded_module

        def _collect(_path):
            return {
                "plugin_registered": True,
                "plugin_registered_any_type": True,
                "c4d_version": 2026102,
                "startup_write_path": "/tmp",
                "prefs_plugins_dir": "/tmp/plugins",
                "bridge_in_prefs_plugins": True,
            }

        def _bind_from_process(_self, _path):
            return False

        def _bind_from_loaded(_self, _path):
            return False

        try:
            os.environ[key_required] = "2026000"
            os.environ.pop(key_allow, None)
            NativeCaptureBoundary._collect_c4d_host_context = staticmethod(_collect)
            NativeCaptureBoundary._try_bind_symbols_from_process_image = _bind_from_process
            NativeCaptureBoundary._try_bind_symbols_from_loaded_module = _bind_from_loaded
            with tempfile.NamedTemporaryFile(suffix=".xlib") as handle:
                boundary = NativeCaptureBoundary(enabled=True, library_path=handle.name, cdll_loader=None)
                self.assertFalse(boundary.is_available())
                self.assertIn("refusing direct ctypes load", str(boundary.last_error() or ""))
        finally:
            NativeCaptureBoundary._collect_c4d_host_context = original_collect
            NativeCaptureBoundary._try_bind_symbols_from_process_image = original_try_bind
            NativeCaptureBoundary._try_bind_symbols_from_loaded_module = original_try_bind_loaded
            if old_required is None:
                os.environ.pop(key_required, None)
            else:
                os.environ[key_required] = old_required
            if old_allow is None:
                os.environ.pop(key_allow, None)
            else:
                os.environ[key_allow] = old_allow

    def test_native_boundary_skips_rebind_when_already_bound_from_loaded_module(self):
        boundary = NativeCaptureBoundary(enabled=False)
        boundary._loaded_path = "/tmp/fake_bridge.xlib"
        boundary._plugin_registered = True
        boundary._bound_from_process_image = False
        boundary._bound_from_loaded_module = True
        boundary._registration_refresh_interval_s = 0.0
        boundary._last_registration_refresh_ts = 0.0
        boundary._query_plugin_registration = lambda: True
        boundary._query_plugin_registration_any_type = lambda: True

        def _unexpected_rebind(*_args, **_kwargs):
            raise AssertionError("Rebind should not be attempted when already bound from loaded module")

        boundary._try_bind_symbols_from_process_image = _unexpected_rebind
        boundary._try_bind_symbols_from_loaded_module = _unexpected_rebind
        boundary._refresh_plugin_registration_if_needed()

    def test_native_boundary_refresh_disabled_skips_registration_queries(self):
        boundary = NativeCaptureBoundary(enabled=False)
        boundary._loaded_path = "/tmp/fake_bridge.xlib"
        boundary._registration_refresh_interval_s = 0.0

        def _unexpected_query():
            raise AssertionError("Registration query should not run when refresh is disabled")

        boundary._query_plugin_registration = _unexpected_query
        boundary._query_plugin_registration_any_type = _unexpected_query
        boundary._refresh_plugin_registration_if_needed()

    def test_native_boundary_refresh_does_not_rebind_by_default(self):
        boundary = NativeCaptureBoundary(enabled=False)
        boundary._loaded_path = "/tmp/fake_bridge.xlib"
        boundary._plugin_registered = False
        boundary._plugin_registered_any_type = False
        boundary._bound_from_process_image = False
        boundary._bound_from_loaded_module = False
        boundary._registration_refresh_interval_s = 0.001
        boundary._last_registration_refresh_ts = 0.0
        boundary._rebind_on_registration_refresh = False
        boundary._query_plugin_registration = lambda: True
        boundary._query_plugin_registration_any_type = lambda: True

        def _unexpected_rebind(*_args, **_kwargs):
            raise AssertionError("Rebind should not run unless explicitly enabled")

        boundary._try_bind_symbols_from_process_image = _unexpected_rebind
        boundary._try_bind_symbols_from_loaded_module = _unexpected_rebind
        boundary._refresh_plugin_registration_if_needed()
        self.assertTrue(boundary._plugin_registered)
        self.assertTrue(boundary._plugin_registered_any_type)

    def test_sdk_entrypoint_delegates_to_shared_native_source(self):
        main_path = os.path.join(
            REPO_ROOT,
            "native",
            "c4d_bridge",
            "omniscient_c4d_bridge",
            "source",
            "main.cpp",
        )
        with open(main_path, "r", encoding="utf-8") as handle:
            content = handle.read().strip()
        self.assertEqual(content, '#include "../../src/omniscient_c4d_bridge.cpp"')

    def test_native_source_avoids_selector_probe_and_forced_redraw(self):
        src_path = os.path.join(
            REPO_ROOT,
            "native",
            "c4d_bridge",
            "src",
            "omniscient_c4d_bridge.cpp",
        )
        with open(src_path, "r", encoding="utf-8") as handle:
            content = handle.read()
        self.assertNotIn("GetViewPortBitmap", content)
        self.assertNotIn("FORCEFULLREDRAW", content)
        self.assertIn("GetViewportImage", content)
        self.assertIn("std::atomic<bool> g_isReady{false};", content)
        self.assertIn("capture is blocked for safety", content)
        self.assertIn("return OMNISCIENT_NATIVE_CAPTURE_NOT_READY;", content)
        self.assertNotIn("if (OmniscientNative_IsReady() == 0)", content)


class ViewportNativeCaptureIntegrationTests(unittest.TestCase):
    def test_screen_capture_fallback_is_used_when_render_path_unavailable(self):
        capture = ViewportCapture()
        capture._screen_capture_fallback = True

        class _DisabledNativeBoundary:
            def is_enabled(self):
                return False

            def snapshot(self):
                return {"enabled": False}

        class _FakeDocs:
            RenderDocument = None

        class _FakeC4D:
            documents = _FakeDocs()

        capture._native_boundary = _DisabledNativeBoundary()
        capture._capture_rgba_screencapture = lambda *_args: bytes([7, 8, 9, 255])
        rgba = capture._capture_rgba_bitmap(_FakeC4D(), object(), 1, 1)
        self.assertEqual(rgba, bytes([7, 8, 9, 255]))
        self.assertEqual(capture._last_color_source, "screen_capture")

    def test_native_capture_short_circuits_render_document_path(self):
        capture = ViewportCapture()
        capture._native_capture_disabled = False

        class _FakeNativeBoundary:
            def is_enabled(self):
                return True

            def is_available(self):
                return True

            def capture_rgba(self, width, height, flags=0):
                self._args = (width, height, flags)
                return bytes([10, 20, 30, 255] * (width * height))

            def last_capture_rc(self):
                return 0

            def snapshot(self):
                return {"enabled": True}

        class _FakeDocs:
            @staticmethod
            def RenderDocument(*_args):
                raise AssertionError("RenderDocument should not run when native capture succeeds")

        class _FakeC4D:
            documents = _FakeDocs()

        capture._native_boundary = _FakeNativeBoundary()
        rgba = capture._capture_rgba_bitmap(_FakeC4D(), object(), 1, 1)
        self.assertEqual(rgba, bytes([10, 20, 30, 255]))

    def test_native_capture_black_frames_do_not_disable_native_boundary(self):
        key_threshold = "OMNISCIENT_C4D_NATIVE_DISABLE_AFTER_FAILURES"
        key_retry = "OMNISCIENT_C4D_NATIVE_BLACK_RETRY_REDRAW"
        old_threshold = os.environ.get(key_threshold)
        old_retry = os.environ.get(key_retry)
        try:
            os.environ[key_threshold] = "2"
            os.environ[key_retry] = "0"
            capture = ViewportCapture()
            capture._native_capture_disabled = False

            class _FailingBoundary:
                def __init__(self):
                    self.calls = 0

                def is_enabled(self):
                    return True

                def capture_rgba(self, _width, _height, flags=0):
                    self.calls += 1
                    self._last_flags = flags
                    return None

                def last_capture_rc(self):
                    return NATIVE_CAPTURE_BLACK_FRAME

                def last_error(self):
                    return "native capture returned black frame"

                def snapshot(self):
                    return {"enabled": True}

            failing = _FailingBoundary()
            capture._native_boundary = failing

            self.assertIsNone(capture._capture_rgba_native(2, 2))
            self.assertFalse(capture._native_capture_disabled)
            self.assertIsNone(capture._capture_rgba_native(2, 2))
            self.assertFalse(capture._native_capture_disabled)
            self.assertIsNone(capture._capture_rgba_native(2, 2))
            self.assertFalse(capture._native_capture_disabled)
            self.assertEqual(failing.calls, 3)
        finally:
            if old_threshold is None:
                os.environ.pop(key_threshold, None)
            else:
                os.environ[key_threshold] = old_threshold
            if old_retry is None:
                os.environ.pop(key_retry, None)
            else:
                os.environ[key_retry] = old_retry

    def test_native_black_frame_skips_renderdocument_fallback(self):
        capture = ViewportCapture()
        capture._native_black_skip_renderdoc = True

        class _BlackNativeBoundary:
            def is_enabled(self):
                return True

            def is_available(self):
                return True

            def capture_rgba(self, width, height, flags=0):
                self._args = (width, height, flags)
                return None

            def last_capture_rc(self):
                return NATIVE_CAPTURE_BLACK_FRAME

            def last_error(self):
                return "native capture returned black frame"

            def snapshot(self):
                return {"enabled": True}

        class _FakeDocs:
            @staticmethod
            def RenderDocument(*_args):
                raise AssertionError("RenderDocument should not run on native black-frame short-circuit")

        class _FakeC4D:
            documents = _FakeDocs()

        capture._native_boundary = _BlackNativeBoundary()
        rgba = capture._capture_rgba_bitmap(_FakeC4D(), object(), 1, 1)
        self.assertIsNone(rgba)

    def test_renderdocument_fallback_is_disabled_in_native_enabled_sessions_by_default(self):
        key_native = "OMNISCIENT_C4D_NATIVE_CAPTURE"
        key_fallback = "OMNISCIENT_C4D_RENDERDOCUMENT_FALLBACK"
        old_native = os.environ.get(key_native)
        old_fallback = os.environ.get(key_fallback)
        try:
            os.environ[key_native] = "1"
            os.environ.pop(key_fallback, None)
            capture = ViewportCapture()
            self.assertFalse(capture._renderdocument_fallback)
        finally:
            if old_native is None:
                os.environ.pop(key_native, None)
            else:
                os.environ[key_native] = old_native
            if old_fallback is None:
                os.environ.pop(key_fallback, None)
            else:
                os.environ[key_fallback] = old_fallback

    def test_renderdocument_is_not_called_when_fallback_is_disabled(self):
        capture = ViewportCapture()
        capture._renderdocument_fallback = False

        class _FailingNativeBoundary:
            def is_enabled(self):
                return True

            def capture_rgba(self, _width, _height, flags=0):
                self._flags = flags
                return None

            def last_capture_rc(self):
                return -1

            def last_error(self):
                return "native failed"

            def snapshot(self):
                return {"enabled": True}

        class _FakeDocs:
            @staticmethod
            def RenderDocument(*_args):
                raise AssertionError("RenderDocument should not run when fallback is disabled")

        class _FakeC4D:
            documents = _FakeDocs()

        capture._native_boundary = _FailingNativeBoundary()
        self.assertIsNone(capture._capture_rgba_bitmap(_FakeC4D(), object(), 1, 1))

    def test_force_main_view_redraw_requires_main_thread(self):
        draw_called = {"value": False}

        class _Threading:
            @staticmethod
            def GeIsMainThreadAndNoDrawThread():
                return False

        class _FakeC4D:
            threading = _Threading()
            DRAWFLAGS_NO_THREAD = 1
            DRAWFLAGS_NO_ANIMATION = 2
            DRAWFLAGS_ONLY_ACTIVE_VIEW = 4
            DRAWFLAGS_FORCEFULLREDRAW = 8

            @staticmethod
            def DrawViews(*_args):
                draw_called["value"] = True
                return True

        existing = sys.modules.get("c4d")
        try:
            sys.modules["c4d"] = _FakeC4D()
            self.assertFalse(ViewportCapture._force_main_view_redraw())
            self.assertFalse(draw_called["value"])
        finally:
            if existing is None:
                sys.modules.pop("c4d", None)
            else:
                sys.modules["c4d"] = existing

    def test_capture_frame_passes_through_black_frame_by_default(self):
        capture = ViewportCapture()
        capture._width = 2
        capture._height = 2
        capture._depth_enabled = False
        capture._capture_rgba_bitmap = lambda *_args: bytes([0, 0, 0, 255] * 4)

        class _Docs:
            @staticmethod
            def GetActiveDocument():
                return object()

        class _Threading:
            @staticmethod
            def GeIsMainThreadAndNoDrawThread():
                return True

        class _FakeC4D:
            documents = _Docs()
            threading = _Threading()

        existing = sys.modules.get("c4d")
        try:
            sys.modules["c4d"] = _FakeC4D()
            frame = capture._capture_frame()
            self.assertIsNotNone(frame)
            self.assertEqual(frame.rgba_bytes, bytes([0, 0, 0, 255] * 4))
            self.assertEqual(capture._black_frame_streak, 1)
        finally:
            if existing is None:
                sys.modules.pop("c4d", None)
            else:
                sys.modules["c4d"] = existing

    def test_capture_frame_rejects_black_frame_when_configured(self):
        capture = ViewportCapture()
        capture._reject_black_frames = True
        capture._width = 2
        capture._height = 2
        capture._depth_enabled = False
        capture._capture_rgba_bitmap = lambda *_args: bytes([0, 0, 0, 255] * 4)

        class _Docs:
            @staticmethod
            def GetActiveDocument():
                return object()

        class _Threading:
            @staticmethod
            def GeIsMainThreadAndNoDrawThread():
                return True

        class _FakeC4D:
            documents = _Docs()
            threading = _Threading()

        existing = sys.modules.get("c4d")
        try:
            sys.modules["c4d"] = _FakeC4D()
            frame = capture._capture_frame()
            self.assertIsNone(frame)
            self.assertEqual(capture._black_frame_streak, 1)
        finally:
            if existing is None:
                sys.modules.pop("c4d", None)
            else:
                sys.modules["c4d"] = existing

    def test_capture_frame_reuses_last_good_frame_on_native_not_ready(self):
        capture = ViewportCapture()
        capture._width = 2
        capture._height = 2
        capture._depth_enabled = False
        capture._last_good_rgba = bytes([7, 8, 9, 255] * 4)
        capture._last_good_width = 2
        capture._last_good_height = 2
        capture._last_good_frame = ViewportFrame(frame_id=1, width=capture._last_good_width,
            height=capture._last_good_height, rgba_bytes=capture._last_good_rgba, depth_bytes=None,
            metadata={"captureTimeNs": 123, "sourceRenderId": 1, "captureMode": "viewport"}, capture_time_ns=123)
        capture._capture_rgba_bitmap = lambda *_args: self.fail("bitmap fallback should not run")

        class _Boundary:
            def last_capture_rc(self):
                return -11

        capture._native_boundary = _Boundary()
        capture._capture_rgba_native = lambda *_args: None

        class _Docs:
            @staticmethod
            def GetActiveDocument():
                return object()

        class _Threading:
            @staticmethod
            def GeIsMainThreadAndNoDrawThread():
                return True

        class _FakeC4D:
            documents = _Docs()
            threading = _Threading()

        existing = sys.modules.get("c4d")
        try:
            sys.modules["c4d"] = _FakeC4D()
            frame = capture._capture_frame()
            self.assertIsNotNone(frame)
            self.assertEqual(frame.rgba_bytes, capture._last_good_rgba)
            self.assertTrue(frame.metadata.get("colorFrameReused"))
            self.assertEqual(frame.metadata.get("colorReuseReason"), "native_not_ready")
        finally:
            if existing is None:
                sys.modules.pop("c4d", None)
            else:
                sys.modules["c4d"] = existing

    def test_capture_frame_tracks_identical_frame_streak(self):
        capture = ViewportCapture()
        capture._width = 2
        capture._height = 2
        capture._depth_enabled = False
        capture._capture_rgba_bitmap = lambda *_args: bytes([16, 32, 64, 255] * 4)

        active_doc = object()

        class _Docs:
            @staticmethod
            def GetActiveDocument():
                return active_doc

        class _Threading:
            @staticmethod
            def GeIsMainThreadAndNoDrawThread():
                return True

        class _FakeC4D:
            documents = _Docs()
            threading = _Threading()

        existing = sys.modules.get("c4d")
        try:
            sys.modules["c4d"] = _FakeC4D()
            frame1 = capture._capture_frame()
            frame2 = capture._capture_frame()
            frame3 = capture._capture_frame()
            self.assertIsNotNone(frame1)
            self.assertIsNotNone(frame2)
            self.assertIsNotNone(frame3)
            self.assertFalse(bool(frame1.metadata.get("colorFrameIdentical")))
            self.assertTrue(bool(frame2.metadata.get("colorFrameIdentical")))
            self.assertEqual(int(frame3.metadata.get("colorFrameIdenticalStreak", -1)), 2)
            self.assertEqual(capture._identical_frame_streak, 2)
            self.assertGreaterEqual(capture._max_identical_frame_streak, 2)
        finally:
            if existing is None:
                sys.modules.pop("c4d", None)
            else:
                sys.modules["c4d"] = existing

    def test_capture_frame_can_refresh_stale_native_frame(self):
        capture = ViewportCapture()
        capture._width = 2
        capture._height = 2
        capture._depth_enabled = False
        capture._native_stale_redraw_streak = 1
        capture._native_stale_redraw_cooldown_s = 0.0
        capture._capture_rgba_bitmap = lambda *_args: bytes([12, 34, 56, 255] * 4)

        class _NativeBoundary:
            @staticmethod
            def is_enabled():
                return True

        capture._native_boundary = _NativeBoundary()
        redraw_called = {"value": 0}

        def _force_redraw():
            redraw_called["value"] += 1
            return True

        refresh_calls = {"value": 0}
        refreshed_frames = {"value": 0}

        def _native_refresh(_w: int, _h: int):
            refresh_calls["value"] += 1
            if redraw_called["value"] <= 0:
                return None
            refreshed_frames["value"] += 1
            return bytes([200, 10, 20, 255] * 4)

        capture._force_main_view_redraw = _force_redraw
        capture._capture_rgba_native = _native_refresh

        active_doc = object()

        class _Docs:
            @staticmethod
            def GetActiveDocument():
                return active_doc

        class _Threading:
            @staticmethod
            def GeIsMainThreadAndNoDrawThread():
                return True

        class _FakeC4D:
            documents = _Docs()
            threading = _Threading()

        existing = sys.modules.get("c4d")
        try:
            sys.modules["c4d"] = _FakeC4D()
            frame1 = capture._capture_frame()
            capture.update_control_trace({"controlEventId": 1})
            frame2 = capture._capture_frame()
            self.assertIsNotNone(frame1)
            self.assertIsNotNone(frame2)
            self.assertFalse(bool(frame1.metadata.get("colorFrameIdentical")))
            self.assertFalse(bool(frame2.metadata.get("colorFrameIdentical")))
            self.assertEqual(frame2.rgba_bytes, bytes([200, 10, 20, 255] * 4))
            self.assertEqual(refresh_calls["value"], 3)
            self.assertEqual(refreshed_frames["value"], 1)
            self.assertEqual(redraw_called["value"], 1)
            self.assertEqual(capture._identical_frame_streak, 0)
        finally:
            if existing is None:
                sys.modules.pop("c4d", None)
            else:
                sys.modules["c4d"] = existing

    def test_auto_enables_native_after_black_streak_when_not_explicitly_configured(self):
        capture = ViewportCapture()
        capture._native_capture_env_explicit = False
        capture._native_auto_enable_on_black = True
        capture._native_auto_enable_black_streak = 3
        capture._black_frame_streak = 3

        class _DisabledBoundary:
            def is_enabled(self):
                return False

            def snapshot(self):
                return {"enabled": False}

        class _EnabledBoundary:
            def is_enabled(self):
                return True

            def is_available(self):
                return True

            def loaded_path(self):
                return "/tmp/omniscient_c4d_bridge.xlib"

            def snapshot(self):
                return {"enabled": True}

        enabled = _EnabledBoundary()
        capture._native_boundary = _DisabledBoundary()
        capture._create_enabled_native_boundary = staticmethod(lambda: enabled)
        capture._maybe_enable_native_on_black()
        self.assertTrue(capture._native_auto_enable_attempted)
        self.assertIs(capture._native_boundary, enabled)

    def test_does_not_auto_enable_native_when_native_env_was_explicit(self):
        capture = ViewportCapture()
        capture._native_capture_env_explicit = True
        capture._native_auto_enable_on_black = True
        capture._native_auto_enable_black_streak = 1
        capture._black_frame_streak = 4

        class _DisabledBoundary:
            def is_enabled(self):
                return False

            def snapshot(self):
                return {"enabled": False}

        capture._native_boundary = _DisabledBoundary()
        called = {"value": False}

        def _factory():
            called["value"] = True
            raise AssertionError("factory must not be called when env is explicit")

        capture._create_enabled_native_boundary = staticmethod(_factory)
        capture._maybe_enable_native_on_black()
        self.assertFalse(capture._native_auto_enable_attempted)
        self.assertFalse(called["value"])


class C4DActionsCoalesceTests(unittest.TestCase):
    def test_main_thread_action_queue_clear_drops_pending_items(self):
        queue = MainThreadActionQueue()
        queue.submit(lambda: ActionResult(True, "one"))
        queue.submit(lambda: ActionResult(True, "two"))
        self.assertEqual(queue.clear(), 2)
        self.assertEqual(queue.size(), 0)

    def test_clear_live_control_buffers_resets_pending_control_state(self):
        actions = C4DActions(action_queue=MainThreadActionQueue())
        actions._cam_motion_pending = {"type": "cam_motion"}
        actions._cam_motion_accumulated_delta = [1.0, 2.0, 3.0]
        actions._cam_motion_enqueued = True
        actions._coalesced_payloads["timeline_seek"] = {"action": "seek", "frame": 42}
        actions._coalesced_enqueued["timeline_seek"] = True
        actions._ar_prev_current_yaw = 1.0
        actions._ar_unwrapped_yaw_delta = 2.0
        actions._ar_prev_motion_rx_ts = 3.0
        actions._filtered_rotation = object()
        actions._filtered_translation_delta = object()
        actions._filter_last_ts = 4.0
        actions._last_cam_fps_ts = 5.0
        actions._redraw_pending = True

        actions.clear_live_control_buffers()

        self.assertIsNone(actions._cam_motion_pending)
        self.assertEqual(actions._cam_motion_accumulated_delta, [0.0, 0.0, 0.0])
        self.assertFalse(actions._cam_motion_enqueued)
        self.assertEqual(actions._coalesced_payloads, {})
        self.assertEqual(actions._coalesced_enqueued, {})
        self.assertIsNone(actions._ar_prev_current_yaw)
        self.assertEqual(actions._ar_unwrapped_yaw_delta, 0.0)
        self.assertEqual(actions._ar_prev_motion_rx_ts, 0.0)
        self.assertIsNone(actions._filtered_rotation)
        self.assertIsNone(actions._filtered_translation_delta)
        self.assertEqual(actions._filter_last_ts, 0.0)
        self.assertEqual(actions._last_cam_fps_ts, 0.0)
        self.assertFalse(actions._redraw_pending)

    def test_coalesced_action_applies_latest_payload_only(self):
        queue = MainThreadActionQueue()
        actions = C4DActions(action_queue=queue)
        seen = []

        def _apply(payload):
            seen.append(int(payload.get("v", 0)))
            return ActionResult(True, "ok")

        actions._submit_coalesced_action("cam_pose", {"v": 1}, _apply)
        actions._submit_coalesced_action("cam_pose", {"v": 2}, _apply)
        actions._submit_coalesced_action("cam_pose", {"v": 3}, _apply)

        processed = queue.drain(max_items=8)
        self.assertEqual(processed, 1)
        self.assertEqual(seen, [3])

    def test_coalesced_action_requeues_when_new_payload_arrives_during_apply(self):
        queue = MainThreadActionQueue()
        actions = C4DActions(action_queue=queue)
        seen = []

        def _apply(payload):
            value = int(payload.get("v", 0))
            seen.append(value)
            if value == 1:
                actions._submit_coalesced_action("cam_motion", {"v": 2}, _apply)
            return ActionResult(True, "ok")

        actions._submit_coalesced_action("cam_motion", {"v": 1}, _apply)
        processed = queue.drain(max_items=8)
        self.assertEqual(processed, 2)
        self.assertEqual(seen, [1, 2])

    def test_flush_redraw_disabled_by_default_clears_pending_without_c4d(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            queue = MainThreadActionQueue()
            actions = C4DActions(action_queue=queue)
            actions._redraw_pending = True
            self.assertFalse(actions.flush_redraw())
            self.assertFalse(actions._redraw_pending)

    def test_flush_redraw_calls_event_add_when_enabled(self):
        with mock.patch.dict(os.environ, {"OMNISCIENT_C4D_ACTION_EVENTADD": "1"}, clear=False):
            queue = MainThreadActionQueue()
            actions = C4DActions(action_queue=queue)
            actions._redraw_pending = True
            actions._min_redraw_interval_s = 0.0

            class _FakeC4D:
                called = False

                @staticmethod
                def EventAdd():
                    _FakeC4D.called = True

            with mock.patch("stream.c4d_actions.c4d", _FakeC4D()):
                self.assertTrue(actions.flush_redraw())
                self.assertTrue(_FakeC4D.called)


class ViewportModeTests(unittest.TestCase):
    class _FakeVector:
        def __init__(self, x=0.0, y=0.0, z=0.0):
            if hasattr(x, "x") and hasattr(x, "y") and hasattr(x, "z") and y == 0.0 and z == 0.0:
                y = getattr(x, "y")
                z = getattr(x, "z")
                x = getattr(x, "x")
            self.x = float(x)
            self.y = float(y)
            self.z = float(z)

        def __getitem__(self, index):
            return (self.x, self.y, self.z)[int(index)]

        def __eq__(self, other):
            return (
                isinstance(other, ViewportModeTests._FakeVector)
                and abs(self.x - other.x) <= 1e-6
                and abs(self.y - other.y) <= 1e-6
                and abs(self.z - other.z) <= 1e-6
            )

    class _FakeMatrix:
        def __init__(self, off=None, hpb=None, label=""):
            self.off = off if off is not None else ViewportModeTests._FakeVector()
            self.hpb = hpb if hpb is not None else ViewportModeTests._FakeVector()
            self.v1 = ViewportModeTests._FakeVector(1.0, 0.0, 0.0)
            self.v2 = ViewportModeTests._FakeVector(0.0, 1.0, 0.0)
            self.v3 = ViewportModeTests._FakeVector(0.0, 0.0, 1.0)
            self.label = label

        def __eq__(self, other):
            return (
                isinstance(other, ViewportModeTests._FakeMatrix)
                and self.off == other.off
                and self.hpb == other.hpb
                and self.label == other.label
            )

    class _FakeTime:
        def __init__(self, frame, fps=30):
            self._frame = int(frame)
            self._fps = int(fps)

        def GetFrame(self, fps):
            del fps
            return self._frame

    class _FakeCamera:
        def __init__(self, type_id, name=""):
            self.type_id = type_id
            self.name = name
            self.values = {}
            self.mg = None
            self._next = None
            self._down = None
            self.tracks = {}
            self._doc = None

        def CheckType(self, type_id):
            return self.type_id == type_id

        def SetName(self, name):
            self.name = name

        def GetName(self):
            return self.name

        def SetMg(self, mg):
            self.mg = mg

        def GetMg(self):
            return self.mg

        def __getitem__(self, key):
            return self.values[key]

        def __setitem__(self, key, value):
            self.values[key] = value

        def GetNext(self):
            return self._next

        def GetDown(self):
            return self._down

        def FindCTrack(self, track_id):
            return self.tracks.get(track_id)

        def InsertTrackSorted(self, track):
            self.tracks[track.track_id] = track

        def RemoveTrack(self, track):
            self.tracks.pop(track.track_id, None)

        def Remove(self):
            if self._doc is None:
                return
            objects = list(self._doc._objects)
            if self in objects:
                objects.remove(self)
            for idx, obj in enumerate(objects):
                obj._next = objects[idx + 1] if idx + 1 < len(objects) else None
            self._doc._objects = objects
            self._doc = None

    class _FakeBaseDraw:
        def __init__(self, editor_camera):
            self.scene_camera = None
            self.editor_camera = editor_camera
            self.values = {}
            self.mg = ViewportModeTests._FakeMatrix(
                off=ViewportModeTests._FakeVector(1.0, 2.0, 3.0),
                hpb=ViewportModeTests._FakeVector(0.1, 0.2, 0.3),
                label="editor",
            )

        def HasCameraLink(self):
            return self.scene_camera is not None

        def GetSceneCamera(self, doc):
            del doc
            return self.scene_camera

        def GetEditorCamera(self):
            return self.editor_camera

        def SetSceneCamera(self, camera):
            self.scene_camera = camera

        def GetMg(self):
            return self.mg

        def __getitem__(self, key):
            return self.values.get(key)

        def __setitem__(self, key, value):
            self.values[key] = value

    class _FakeDoc:
        def __init__(self, c4d_module):
            self._c4d = c4d_module
            self._objects = []
            self.editor_camera = ViewportModeTests._FakeCamera(c4d_module.Ocamera, name="EditorCamera")
            self.editor_camera[c4d_module.CAMERAOBJECT_APERTURE] = 36.0
            self.editor_camera[c4d_module.CAMERAOBJECT_FOV] = 0.91
            self.base_draw = ViewportModeTests._FakeBaseDraw(self.editor_camera)
            self._fps = 30
            self._current_frame = 10
            self.run_animation_calls = []

        def GetActiveBaseDraw(self):
            return self.base_draw

        def SearchObject(self, name):
            for obj in self._objects:
                if obj.GetName() == name:
                    return obj
            return None

        def InsertObject(self, obj):
            obj._doc = self
            if self._objects:
                self._objects[-1]._next = obj
            self._objects.append(obj)

        def GetFirstObject(self):
            return self._objects[0] if self._objects else None

        def GetFps(self):
            return self._fps

        def GetMinTime(self):
            return ViewportModeTests._FakeTime(0, self._fps)

        def GetMaxTime(self):
            return ViewportModeTests._FakeTime(120, self._fps)

        def GetTime(self):
            return ViewportModeTests._FakeTime(self._current_frame, self._fps)

        def SetTime(self, value):
            self._current_frame = int(value.GetFrame(self._fps))

    class _FakeKey:
        def __init__(self, curve, frame):
            self._curve = curve
            self._frame = int(frame)
            self.interpolation = None

        def SetValue(self, curve, value):
            curve.values[self._frame] = float(value)

        def SetInterpolation(self, curve, interpolation):
            del curve
            self.interpolation = interpolation

    class _FakeCurve:
        def __init__(self):
            self.values = {}

        def AddKey(self, time_value):
            frame = int(time_value.GetFrame(30))
            return {"key": ViewportModeTests._FakeKey(self, frame), "nidx": frame}

        def SetKeyDefault(self, doc, key_index):
            del doc, key_index

    class _FakeTrack:
        def __init__(self, camera, track_id):
            self.camera = camera
            self.track_id = track_id
            self.curve = ViewportModeTests._FakeCurve()
            self.values = {ViewportModeTests._FakeC4D.ID_CTRACK_ANIMOFF: True}

        def GetCurve(self):
            return self.curve

        def __getitem__(self, key):
            return self.values[key]

        def __setitem__(self, key, value):
            self.values[key] = value

        def GetDescriptionID(self):
            return self.track_id

    class _FakeC4D:
        Ocamera = 1001
        CAMERAOBJECT_APERTURE = "aperture"
        CAMERAOBJECT_FOV = "fov"
        ID_BASEOBJECT_POSITION = "pos"
        ID_BASEOBJECT_ROTATION = "rot"
        DTYPE_VECTOR = "vector"
        DTYPE_REAL = "real"
        ID_CTRACK_ANIMOFF = "track_animoff"
        CINTERPOLATION_LINEAR = "linear"
        BASEDRAW_DATA_SDISPLAYACTIVE = "display"
        BASEDRAW_SDISPLAY_GOURAUD = "gouraud"
        BASEDRAW_SDISPLAY_NOSHADING = "noshading"
        DRAWFLAGS_NO_THREAD = 1
        DRAWFLAGS_NO_ANIMATION = 2
        DRAWFLAGS_ONLY_ACTIVE_VIEW = 4

        def __init__(self):
            self._doc = ViewportModeTests._FakeDoc(self)
            self.draw_views_calls = []

            class _Documents:
                def __init__(self, doc):
                    self._doc = doc

                def GetActiveDocument(self):
                    return self._doc

                def RunAnimation(self, doc, stop, forward):
                    doc.run_animation_calls.append((bool(stop), bool(forward)))
                    return True

            self.documents = _Documents(self._doc)
            self.utils = type(
                "_Utils",
                (),
                {"MatrixToHPB": staticmethod(lambda matrix: getattr(matrix, "hpb", ViewportModeTests._FakeVector()))},
            )()
            self.Matrix = ViewportModeTests._FakeMatrix
            self.Vector = ViewportModeTests._FakeVector

        def BaseObject(self, type_id):
            return ViewportModeTests._FakeCamera(type_id)

        def BaseTime(self, frame, fps):
            return ViewportModeTests._FakeTime(frame, fps)

        def DescLevel(self, desc_id, dtype, parent):
            return (desc_id, dtype, parent)

        def DescID(self, *levels):
            return tuple(levels)

        def CTrack(self, camera, track_id):
            return ViewportModeTests._FakeTrack(camera, track_id)

        def EventAdd(self):
            return None

        def DrawViews(self, flags):
            self.draw_views_calls.append(int(flags))
            return True

    def test_ensure_scene_camera_exists_creates_omniscient_camera(self):
        events = []
        queue = MainThreadActionQueue()
        actions = C4DActions(action_queue=queue, state_callback=lambda msg_type, payload: events.append((msg_type, payload)))
        fake_c4d = self._FakeC4D()

        with mock.patch("stream.c4d_actions.c4d", fake_c4d):
            self.assertTrue(actions.ensure_scene_camera_exists())

        doc = fake_c4d.documents.GetActiveDocument()
        created = doc.SearchObject("OmniscientCamera")
        self.assertIsNotNone(created)
        self.assertEqual(created.GetMg().off, self._FakeVector(0.0, 130.0, -100.0))
        self.assertAlmostEqual(created[fake_c4d.CAMERAOBJECT_APERTURE], 36.0, places=6)
        self.assertAlmostEqual(
            created[fake_c4d.CAMERAOBJECT_FOV],
            2.0 * math.atan((36.0 * 0.5) / 24.0),
            places=6,
        )
        self.assertEqual(events, [])

    def test_viewport_mode_camera_links_existing_scene_camera(self):
        events = []
        queue = MainThreadActionQueue()
        actions = C4DActions(action_queue=queue, state_callback=lambda msg_type, payload: events.append((msg_type, payload)))
        fake_c4d = self._FakeC4D()
        doc = fake_c4d.documents.GetActiveDocument()
        existing = self._FakeCamera(fake_c4d.Ocamera, name="ExistingCamera")
        doc.InsertObject(existing)
        doc.base_draw.scene_camera = existing

        with mock.patch("stream.c4d_actions.c4d", fake_c4d):
            result = actions.dispatch("viewport_mode", {"type": "viewport_mode", "mode": "camera"})
            self.assertTrue(result.success)
            queue.drain()

        self.assertIs(doc.base_draw.scene_camera, existing)
        self.assertEqual(len(fake_c4d.draw_views_calls), 1)
        self.assertTrue(any(msg == "viewport_mode" and payload.get("mode") == "camera" for msg, payload in events))
        self.assertTrue(any(msg == "timeline_state" and payload.get("mode") == "camera" for msg, payload in events))

    def test_viewport_mode_camera_creates_scene_camera_when_missing(self):
        events = []
        queue = MainThreadActionQueue()
        actions = C4DActions(action_queue=queue, state_callback=lambda msg_type, payload: events.append((msg_type, payload)))
        fake_c4d = self._FakeC4D()
        doc = fake_c4d.documents.GetActiveDocument()

        with mock.patch("stream.c4d_actions.c4d", fake_c4d):
            result = actions.dispatch("viewport_mode", {"type": "viewport_mode", "mode": "camera"})
            self.assertTrue(result.success)
            queue.drain()

        created = doc.SearchObject("OmniscientCamera")
        self.assertIsNotNone(created)
        self.assertIs(doc.base_draw.scene_camera, created)
        self.assertEqual(len(fake_c4d.draw_views_calls), 1)
        self.assertTrue(any(msg == "viewport_mode" and payload.get("mode") == "camera" for msg, payload in events))
        self.assertTrue(any(msg == "timeline_state" and payload.get("mode") == "camera" for msg, payload in events))

    def test_viewport_mode_switch_resets_camera_input_state(self):
        queue = MainThreadActionQueue()
        actions = C4DActions(action_queue=queue)
        fake_c4d = self._FakeC4D()
        doc = fake_c4d.documents.GetActiveDocument()

        actions._orbit_pivot = object()
        actions._orbit_rot = object()
        actions._orbit_distance = 42.0
        actions._last_cam_fps_ts = 123.0
        actions._last_viewport_input_mode = "joystick"

        with mock.patch("stream.c4d_actions.c4d", fake_c4d):
            result = actions.dispatch("viewport_mode", {"type": "viewport_mode", "mode": "camera"})
            self.assertTrue(result.success)
            queue.drain()

        self.assertIsNotNone(doc.base_draw.scene_camera)
        self.assertIsNone(actions._orbit_pivot)
        self.assertIsNone(actions._orbit_rot)
        self.assertEqual(actions._last_cam_fps_ts, 0.0)
        self.assertEqual(actions._last_viewport_input_mode, "")

    def test_viewport_mode_viewport_clears_scene_camera_link(self):
        events = []
        queue = MainThreadActionQueue()
        actions = C4DActions(action_queue=queue, state_callback=lambda msg_type, payload: events.append((msg_type, payload)))
        fake_c4d = self._FakeC4D()
        doc = fake_c4d.documents.GetActiveDocument()
        existing = self._FakeCamera(fake_c4d.Ocamera, name="ExistingCamera")
        doc.InsertObject(existing)
        doc.base_draw.scene_camera = existing

        with mock.patch("stream.c4d_actions.c4d", fake_c4d):
            result = actions.dispatch("viewport_mode", {"type": "viewport_mode", "mode": "viewport"})
            self.assertTrue(result.success)
            queue.drain()

        self.assertIsNone(doc.base_draw.scene_camera)
        self.assertEqual(doc.base_draw.values[fake_c4d.BASEDRAW_DATA_SDISPLAYACTIVE], fake_c4d.BASEDRAW_SDISPLAY_GOURAUD)
        self.assertEqual(len(fake_c4d.draw_views_calls), 1)
        self.assertTrue(any(msg == "viewport_mode" and payload.get("mode") == "viewport" for msg, payload in events))
        self.assertTrue(any(msg == "timeline_state" and payload.get("mode") == "viewport" for msg, payload in events))

    def test_timeline_state_reflects_scene_camera_focal_length_changes(self):
        events = []
        actions = C4DActions(state_callback=lambda msg_type, payload: events.append((msg_type, payload)))
        fake_c4d = self._FakeC4D()
        doc = fake_c4d.documents.GetActiveDocument()
        cam = self._FakeCamera(fake_c4d.Ocamera, name="OmniscientCamera")
        cam[fake_c4d.CAMERAOBJECT_APERTURE] = 36.0
        cam[fake_c4d.CAMERAOBJECT_FOV] = 2.0 * math.atan((36.0 * 0.5) / 85.0)
        doc.InsertObject(cam)
        doc.base_draw.scene_camera = cam

        with mock.patch("stream.c4d_actions.c4d", fake_c4d):
            actions._emit_timeline_state_for_doc(doc)

        focal_events = [payload for msg, payload in events if msg == "focal_length"]
        timeline_events = [payload for msg, payload in events if msg == "timeline_state"]
        self.assertEqual(len(focal_events), 1)
        self.assertEqual(len(timeline_events), 1)
        self.assertAlmostEqual(focal_events[0]["focal_length"], 85.0, places=1)
        self.assertAlmostEqual(timeline_events[0]["focal_length"], 85.0, places=1)

    def test_ensure_scene_camera_does_not_read_camera_fields_from_non_camera_editor_view(self):
        queue = MainThreadActionQueue()
        actions = C4DActions(action_queue=queue)
        fake_c4d = self._FakeC4D()
        doc = fake_c4d.documents.GetActiveDocument()
        doc.editor_camera = self._FakeCamera(9999, name="EditorViewObject")
        doc.base_draw.editor_camera = doc.editor_camera

        with mock.patch("stream.c4d_actions.c4d", fake_c4d):
            self.assertTrue(actions.ensure_scene_camera_exists())

        created = doc.SearchObject("OmniscientCamera")
        self.assertIsNotNone(created)
        self.assertEqual(created.GetMg().off, self._FakeVector(0.0, 130.0, -100.0))
        self.assertAlmostEqual(created[fake_c4d.CAMERAOBJECT_APERTURE], 36.0, places=6)
        self.assertAlmostEqual(
            created[fake_c4d.CAMERAOBJECT_FOV],
            2.0 * math.atan((36.0 * 0.5) / 24.0),
            places=6,
        )

    def test_scan_anchor_start_captures_current_camera_position(self):
        queue = MainThreadActionQueue()
        actions = C4DActions(action_queue=queue)
        fake_c4d = self._FakeC4D()
        doc = fake_c4d.documents.GetActiveDocument()
        cam = self._FakeCamera(fake_c4d.Ocamera, name="OmniscientCamera")
        cam.SetMg(self._FakeMatrix(off=self._FakeVector(4.0, 5.0, 6.0)))
        doc.InsertObject(cam)
        doc.base_draw.scene_camera = cam

        with mock.patch("stream.c4d_actions.c4d", fake_c4d):
            result = actions.dispatch("scan_anchor_start", {"type": "scan_anchor_start", "scanAnchorId": 3})
            self.assertTrue(result.success)
            queue.drain()

        self.assertEqual(actions._scan_active_anchor_id, 3)
        self.assertEqual(actions._scan_anchor_positions[3], (4.0, 5.0, 6.0))

    def test_scan_anchor_start_uses_omniscient_camera_even_in_viewport_mode(self):
        queue = MainThreadActionQueue()
        actions = C4DActions(action_queue=queue)
        fake_c4d = self._FakeC4D()
        doc = fake_c4d.documents.GetActiveDocument()
        doc.base_draw.scene_camera = None
        doc.editor_camera.SetMg(self._FakeMatrix(off=self._FakeVector(1.0, 2.0, 3.0)))
        cam = self._FakeCamera(fake_c4d.Ocamera, name="OmniscientCamera")
        cam.SetMg(self._FakeMatrix(off=self._FakeVector(40.0, 50.0, 60.0)))
        doc.InsertObject(cam)

        with mock.patch("stream.c4d_actions.c4d", fake_c4d):
            result = actions.dispatch("scan_anchor_start", {"type": "scan_anchor_start", "scanAnchorId": 9})
            self.assertTrue(result.success)
            queue.drain()

        self.assertEqual(actions._scan_active_anchor_id, 9)
        self.assertEqual(actions._scan_anchor_positions[9], (40.0, 50.0, 60.0))

    def test_focal_length_updates_omniscient_camera_in_viewport_mode(self):
        queue = MainThreadActionQueue()
        actions = C4DActions(action_queue=queue)
        fake_c4d = self._FakeC4D()
        doc = fake_c4d.documents.GetActiveDocument()
        doc.base_draw.scene_camera = None
        doc.editor_camera[fake_c4d.CAMERAOBJECT_APERTURE] = 36.0
        doc.editor_camera[fake_c4d.CAMERAOBJECT_FOV] = 2.0 * math.atan((36.0 * 0.5) / 22.0)
        cam = self._FakeCamera(fake_c4d.Ocamera, name="OmniscientCamera")
        cam[fake_c4d.CAMERAOBJECT_APERTURE] = 36.0
        cam[fake_c4d.CAMERAOBJECT_FOV] = 2.0 * math.atan((36.0 * 0.5) / 35.0)
        doc.InsertObject(cam)

        with mock.patch("stream.c4d_actions.c4d", fake_c4d):
            result = actions.dispatch("focal_length", {"type": "focal_length", "mm": 85.0})
            self.assertTrue(result.success)
            queue.drain()

        expected = 2.0 * math.atan((36.0 * 0.5) / 85.0)
        self.assertAlmostEqual(cam[fake_c4d.CAMERAOBJECT_FOV], expected, places=6)
        self.assertAlmostEqual(
            doc.editor_camera[fake_c4d.CAMERAOBJECT_FOV],
            2.0 * math.atan((36.0 * 0.5) / 22.0),
            places=6,
        )
        self.assertIsNone(doc.base_draw.scene_camera)

    def test_scan_payload_converts_vertices_and_uses_anchor_position(self):
        queue = MainThreadActionQueue()
        actions = C4DActions(action_queue=queue)
        fake_c4d = self._FakeC4D()
        doc = fake_c4d.documents.GetActiveDocument()
        cam = self._FakeCamera(fake_c4d.Ocamera, name="OmniscientCamera")
        cam.SetMg(self._FakeMatrix(off=self._FakeVector(10.0, 20.0, 30.0)))
        doc.InsertObject(cam)
        doc.base_draw.scene_camera = cam
        captured = []
        actions._upsert_scan_object = (
            lambda doc_obj, anchor_id, points, polygons, anchor_pos: captured.append(
                (doc_obj, anchor_id, list(points), list(polygons), anchor_pos)
            ) or True
        )

        with mock.patch("stream.c4d_actions.c4d", fake_c4d):
            actions.dispatch("scan_anchor_start", {"type": "scan_anchor_start", "scanAnchorId": 5})
            queue.drain()
            result = actions.dispatch(
                "scan",
                {
                    "type": "scan",
                    "scanAnchorId": 5,
                    "scans": [
                        {
                            "anchorID": "anchor-1",
                            "vertices": [[1.0, 2.0, 3.0, 1.0], [4.0, 5.0, 6.0, 1.0]],
                            "faces": [0, 1, 1],
                        }
                    ],
                },
            )
            self.assertTrue(result.success)
            queue.drain()

        self.assertEqual(len(captured), 1)
        _, anchor_id, points, polygons, anchor_pos = captured[0]
        self.assertEqual(anchor_id, "anchor-1")
        self.assertEqual(points, [self._FakeVector(100.0, 200.0, -300.0), self._FakeVector(400.0, 500.0, -600.0)])
        self.assertEqual(polygons, [(0, 1, 1)])
        self.assertEqual(anchor_pos, self._FakeVector(10.0, 20.0, 30.0))
        self.assertEqual(fake_c4d.draw_views_calls, [])

    def test_cam_motion_updates_omniscient_camera_without_switching_viewport_mode(self):
        class _InvertibleMatrix(self._FakeMatrix):
            def __invert__(self):
                return self

        queue = MainThreadActionQueue()
        actions = C4DActions(action_queue=queue)
        fake_c4d = self._FakeC4D()
        doc = fake_c4d.documents.GetActiveDocument()
        doc.base_draw.scene_camera = None
        doc.editor_camera.SetMg(self._FakeMatrix(off=self._FakeVector(1.0, 2.0, 3.0)))
        cam = self._FakeCamera(fake_c4d.Ocamera, name="OmniscientCamera")
        cam.SetMg(self._FakeMatrix(off=self._FakeVector(4.0, 5.0, 6.0)))
        doc.InsertObject(cam)

        actions._matrix_from_simd_dict = lambda _payload: _InvertibleMatrix(
            off=self._FakeVector(7.0, 8.0, 9.0),
            hpb=self._FakeVector(0.1, 0.2, 0.3),
            label="cam_motion",
        )
        actions._ios_rot_to_c4d = lambda _matrix: self._FakeMatrix(
            off=self._FakeVector(0.0, 0.0, 0.0),
            hpb=self._FakeVector(0.1, 0.2, 0.3),
            label="c4d_world",
        )
        actions._record_live_playback_frame = lambda *_args, **_kwargs: False
        actions._refresh_camera_view_after_control = lambda *args, **kwargs: None
        actions._emit_control_trace_applied = lambda *_args, **_kwargs: None
        actions._set_camera_anim_override = lambda *_args, **_kwargs: None

        with mock.patch("stream.c4d_actions.c4d", fake_c4d):
            result = actions._handle_cam_motion({"type": "cam_motion", "viewMatrix": {"col0": [1, 0, 0, 0]}})
            self.assertTrue(result.success)
            queue.drain()

        self.assertEqual(cam.GetMg().off, self._FakeVector(7.0, 8.0, -9.0))
        self.assertEqual(doc.editor_camera.GetMg().off, self._FakeVector(1.0, 2.0, 3.0))
        self.assertIsNone(doc.base_draw.scene_camera)

    def test_scan_delta_messages_are_coalesced_before_apply(self):
        queue = MainThreadActionQueue()
        actions = C4DActions(action_queue=queue)
        applied = []
        actions._apply_scan_payload = lambda payload: applied.append(payload) or ActionResult(True, "ok")

        result = actions.dispatch(
            "scan",
            {
                "type": "scan",
                "scanAnchorId": 9,
                "isDelta": True,
                "scans": [
                    {
                        "anchorID": "anchor-1",
                        "vertices": [[1.0, 2.0, 3.0, 1.0]],
                        "faces": [0, 0, 0],
                    }
                ],
            },
        )
        self.assertTrue(result.success)
        result = actions.dispatch(
            "scan",
            {
                "type": "scan",
                "scanAnchorId": 9,
                "isDelta": True,
                "removedAnchorIDs": ["anchor-3"],
                "scans": [
                    {
                        "anchorID": "anchor-1",
                        "vertices": [[4.0, 5.0, 6.0, 1.0]],
                        "faces": [0, 0, 0],
                    },
                    {
                        "anchorID": "anchor-2",
                        "vertices": [[7.0, 8.0, 9.0, 1.0]],
                        "faces": [0, 0, 0],
                    },
                ],
            },
        )
        self.assertTrue(result.success)
        self.assertEqual(queue.size(), 1)

        queue.drain()

        self.assertEqual(len(applied), 1)
        payload = applied[0]
        self.assertTrue(payload.get("isDelta"))
        self.assertEqual(payload.get("scanAnchorId"), 9)
        self.assertEqual(set(payload.get("removedAnchorIDs") or []), {"anchor-3"})
        scans_by_anchor = {scan.get("anchorID"): scan for scan in (payload.get("scans") or [])}
        self.assertEqual(set(scans_by_anchor), {"anchor-1", "anchor-2"})
        self.assertEqual(scans_by_anchor["anchor-1"]["vertices"], [[4.0, 5.0, 6.0, 1.0]])

    def test_scan_delta_batches_are_split_by_anchor_budget(self):
        queue = MainThreadActionQueue()
        actions = C4DActions(action_queue=queue)
        actions._scan_max_upserts_per_apply = 1
        applied = []
        actions._apply_scan_payload = lambda payload: applied.append(payload) or ActionResult(True, "ok")

        result = actions.dispatch(
            "scan",
            {
                "type": "scan",
                "scanAnchorId": 11,
                "isDelta": True,
                "scans": [
                    {"anchorID": "anchor-1", "vertices": [[1.0, 1.0, 1.0, 1.0]], "faces": [0, 0, 0]},
                    {"anchorID": "anchor-2", "vertices": [[2.0, 2.0, 2.0, 1.0]], "faces": [0, 0, 0]},
                ],
            },
        )
        self.assertTrue(result.success)

        queue.drain(max_items=1)
        self.assertEqual(len(applied), 1)
        self.assertTrue(queue.has_items())

        queue.drain(max_items=1)
        self.assertEqual(len(applied), 2)
        self.assertFalse(queue.has_items())
        seen = [payload["scans"][0]["anchorID"] for payload in applied]
        self.assertEqual(seen, ["anchor-1", "anchor-2"])

    def test_scan_delta_batches_are_split_by_triangle_budget(self):
        queue = MainThreadActionQueue()
        actions = C4DActions(action_queue=queue)
        actions._scan_max_upserts_per_apply = 4
        actions._scan_max_tris_per_apply = 2
        applied = []
        actions._apply_scan_payload = lambda payload: applied.append(payload) or ActionResult(True, "ok")

        result = actions.dispatch(
            "scan",
            {
                "type": "scan",
                "scanAnchorId": 12,
                "isDelta": True,
                "scans": [
                    {"anchorID": "anchor-1", "vertices": [[1.0, 1.0, 1.0, 1.0]], "faces": [0, 0, 0]},
                    {"anchorID": "anchor-2", "vertices": [[2.0, 2.0, 2.0, 1.0]], "faces": [0, 0, 0]},
                    {"anchorID": "anchor-3", "vertices": [[3.0, 3.0, 3.0, 1.0]], "faces": [0, 0, 0]},
                ],
            },
        )
        self.assertTrue(result.success)

        queue.drain(max_items=1)
        self.assertEqual(len(applied), 1)
        self.assertEqual(
            [scan["anchorID"] for scan in applied[0]["scans"]],
            ["anchor-1", "anchor-2"],
        )
        self.assertTrue(queue.has_items())

        queue.drain(max_items=1)
        self.assertEqual(len(applied), 2)
        self.assertEqual(
            [scan["anchorID"] for scan in applied[1]["scans"]],
            ["anchor-3"],
        )
        self.assertFalse(queue.has_items())

    def test_camera_record_start_autoplays_and_creates_scene_camera(self):
        events = []
        queue = MainThreadActionQueue()
        actions = C4DActions(action_queue=queue, state_callback=lambda msg_type, payload: events.append((msg_type, payload)))
        fake_c4d = self._FakeC4D()
        doc = fake_c4d.documents.GetActiveDocument()

        with mock.patch("stream.c4d_actions.c4d", fake_c4d):
            result = actions.dispatch("camera_record", {"type": "camera_record", "action": "start"})
            self.assertTrue(result.success)
            queue.drain()

        self.assertTrue(actions._timeline_recording)
        self.assertTrue(actions._timeline_playing)
        self.assertIsNotNone(doc.SearchObject("OmniscientCamera"))
        self.assertEqual(doc.run_animation_calls, [(False, True)])
        timeline_events = [payload for msg, payload in events if msg == "timeline_state"]
        self.assertTrue(timeline_events)
        self.assertTrue(timeline_events[-1]["recording"])
        self.assertTrue(timeline_events[-1]["playing"])

    def test_camera_record_start_bakes_current_frame_immediately(self):
        queue = MainThreadActionQueue()
        actions = C4DActions(action_queue=queue)
        fake_c4d = self._FakeC4D()
        doc = fake_c4d.documents.GetActiveDocument()
        current_frame = doc.GetTime().GetFrame(doc.GetFps())
        doc.base_draw.mg = self._FakeMatrix(
            off=self._FakeVector(3.0, 4.0, 5.0),
            hpb=self._FakeVector(0.1, 0.2, 0.3),
            label="record_start",
        )

        with mock.patch("stream.c4d_actions.c4d", fake_c4d):
            result = actions.dispatch("camera_record", {"type": "camera_record", "action": "start"})
            self.assertTrue(result.success)
            queue.drain()

        cam = doc.SearchObject("OmniscientCamera")
        self.assertIsNotNone(cam)
        self.assertGreaterEqual(actions._record_last_keyed_frame, current_frame)
        self.assertGreaterEqual(actions._record_next_frame, current_frame + 1)
        for track in cam.tracks.values():
            self.assertIn(current_frame, track.GetCurve().values)

    def test_recording_tick_records_camera_keys(self):
        events = []
        queue = MainThreadActionQueue()
        actions = C4DActions(action_queue=queue, state_callback=lambda msg_type, payload: events.append((msg_type, payload)))
        fake_c4d = self._FakeC4D()
        doc = fake_c4d.documents.GetActiveDocument()
        doc.base_draw.mg = self._FakeMatrix(
            off=self._FakeVector(11.0, 22.0, 33.0),
            hpb=self._FakeVector(0.4, 0.5, 0.6),
            label="record",
        )

        with mock.patch("stream.c4d_actions.c4d", fake_c4d):
            actions._timeline_recording = True
            actions._timeline_playing = True
            actions.queue_recording_tick()
            queue.drain()

        cam = doc.SearchObject("OmniscientCamera")
        self.assertIsNotNone(cam)
        self.assertEqual(len(cam.tracks), 6)
        for track in cam.tracks.values():
            self.assertIn(doc.GetTime().GetFrame(doc.GetFps()), track.GetCurve().values)
        timeline_events = [payload for msg, payload in events if msg == "timeline_state"]
        self.assertEqual(timeline_events, [])

    def test_camera_record_start_clears_existing_position_and_rotation_tracks(self):
        queue = MainThreadActionQueue()
        actions = C4DActions(action_queue=queue)
        fake_c4d = self._FakeC4D()
        doc = fake_c4d.documents.GetActiveDocument()
        existing = self._FakeCamera(fake_c4d.Ocamera, name="OmniscientCamera")
        doc.InsertObject(existing)
        doc.base_draw.scene_camera = existing

        stale_pos_track = fake_c4d.CTrack(existing, fake_c4d.DescID(
            fake_c4d.DescLevel(fake_c4d.ID_BASEOBJECT_POSITION, fake_c4d.DTYPE_VECTOR, 0),
            fake_c4d.DescLevel(1000, fake_c4d.DTYPE_REAL, 0),
        ))
        stale_rot_track = fake_c4d.CTrack(existing, fake_c4d.DescID(
            fake_c4d.DescLevel(fake_c4d.ID_BASEOBJECT_ROTATION, fake_c4d.DTYPE_VECTOR, 0),
            fake_c4d.DescLevel(1000, fake_c4d.DTYPE_REAL, 0),
        ))
        existing.InsertTrackSorted(stale_pos_track)
        existing.InsertTrackSorted(stale_rot_track)

        with mock.patch("stream.c4d_actions.c4d", fake_c4d):
            result = actions.dispatch("camera_record", {"type": "camera_record", "action": "start"})
            self.assertTrue(result.success)
            queue.drain()

        self.assertEqual(len(existing.tracks), 6)
        current_frame = doc.GetTime().GetFrame(doc.GetFps())
        for track in existing.tracks.values():
            self.assertEqual(set(track.GetCurve().values.keys()), {current_frame})

    def test_camera_record_counts_real_playback_frame_gaps(self):
        queue = MainThreadActionQueue()
        actions = C4DActions(action_queue=queue)
        fake_c4d = self._FakeC4D()
        doc = fake_c4d.documents.GetActiveDocument()

        with mock.patch("stream.c4d_actions.c4d", fake_c4d):
            actions._timeline_recording = True
            actions._timeline_playing = True
            actions.queue_recording_tick()
            queue.drain()
            doc._current_frame = 14
            doc.base_draw.mg = self._FakeMatrix(
                off=self._FakeVector(21.0, 22.0, 23.0),
                hpb=self._FakeVector(0.7, 0.8, 0.9),
                label="gap",
            )
            actions.queue_recording_tick()
            queue.drain()

        self.assertEqual(actions._record_playback_frame_gap_total, 3)
        self.assertEqual(actions._record_duplicate_pose_skip_total, 0)

    def test_camera_record_counts_duplicate_pose_skips_separately(self):
        queue = MainThreadActionQueue()
        actions = C4DActions(action_queue=queue)
        fake_c4d = self._FakeC4D()
        doc = fake_c4d.documents.GetActiveDocument()

        with mock.patch("stream.c4d_actions.c4d", fake_c4d):
            actions._timeline_recording = True
            actions._timeline_playing = True
            actions.queue_recording_tick()
            queue.drain()
            doc._current_frame = 11
            actions.queue_recording_tick()
            queue.drain()

        self.assertEqual(actions._record_playback_frame_gap_total, 0)
        self.assertEqual(actions._record_duplicate_pose_skip_total, 1)

    def test_queue_recording_tick_coalesces_until_main_thread_drain(self):
        queue = MainThreadActionQueue()
        actions = C4DActions(action_queue=queue)
        fake_c4d = self._FakeC4D()
        doc = fake_c4d.documents.GetActiveDocument()

        with mock.patch("stream.c4d_actions.c4d", fake_c4d):
            actions._timeline_recording = True
            actions._timeline_playing = True
            self.assertTrue(actions.queue_recording_tick())
            self.assertFalse(actions.queue_recording_tick())
            queue.drain()

        cam = doc.SearchObject("OmniscientCamera")
        self.assertIsNotNone(cam)
        self.assertFalse(actions._recording_tick_enqueued)

    def test_camera_record_start_bakes_duplicate_pose_frames(self):
        queue = MainThreadActionQueue()
        actions = C4DActions(action_queue=queue)
        fake_c4d = self._FakeC4D()
        doc = fake_c4d.documents.GetActiveDocument()

        with mock.patch("stream.c4d_actions.c4d", fake_c4d):
            result = actions.dispatch("camera_record", {"type": "camera_record", "action": "start"})
            self.assertTrue(result.success)
            queue.drain()
            self.assertTrue(actions.queue_recording_tick())
            queue.drain()
            doc._current_frame = 11
            self.assertTrue(actions.queue_recording_tick())
            queue.drain()

        cam = doc.SearchObject("OmniscientCamera")
        self.assertIsNotNone(cam)
        self.assertTrue(actions._record_bake_every_frame)
        self.assertEqual(actions._record_duplicate_pose_skip_total, 0)
        for track in cam.tracks.values():
            self.assertIn(10, track.GetCurve().values)
            self.assertIn(11, track.GetCurve().values)

    def test_camera_record_bake_every_frame_backfills_playback_gaps(self):
        queue = MainThreadActionQueue()
        actions = C4DActions(action_queue=queue)
        fake_c4d = self._FakeC4D()
        doc = fake_c4d.documents.GetActiveDocument()

        with mock.patch("stream.c4d_actions.c4d", fake_c4d):
            actions.dispatch("camera_record", {"type": "camera_record", "action": "start"})
            queue.drain()
            doc._current_frame = 13
            self.assertTrue(actions.queue_recording_tick())
            queue.drain()

        cam = doc.SearchObject("OmniscientCamera")
        self.assertIsNotNone(cam)
        self.assertEqual(actions._record_playback_frame_gap_total, 0)
        for track in cam.tracks.values():
            for frame in (10, 11, 12, 13):
                self.assertIn(frame, track.GetCurve().values)

    def test_recording_playback_control_refresh_skips_sync_draw(self):
        actions = C4DActions(action_queue=MainThreadActionQueue())
        fake_c4d = self._FakeC4D()
        actions._timeline_recording = True
        actions._timeline_playing = True

        with mock.patch("stream.c4d_actions.c4d", fake_c4d):
            actions._refresh_camera_view_after_control()

        self.assertEqual(len(fake_c4d.draw_views_calls), 0)
        self.assertTrue(actions._redraw_pending)

    def test_live_playback_recording_immediately_keys_current_frame(self):
        actions = C4DActions(action_queue=MainThreadActionQueue())
        fake_c4d = self._FakeC4D()
        doc = fake_c4d.documents.GetActiveDocument()
        cam = self._FakeCamera(fake_c4d.Ocamera, name="OmniscientCamera")
        cam.SetMg(
            self._FakeMatrix(
                off=self._FakeVector(4.0, 5.0, 6.0),
                hpb=self._FakeVector(0.1, 0.2, 0.3),
                label="live_playback",
            )
        )
        doc.InsertObject(cam)
        doc.base_draw.scene_camera = cam
        doc._current_frame = 3
        actions._timeline_recording = True
        actions._timeline_playing = True
        actions._record_bake_every_frame = True
        actions._record_last_keyed_frame = 0

        with mock.patch("stream.c4d_actions.c4d", fake_c4d):
            keyed = actions._record_live_playback_frame(doc, cam)

        self.assertTrue(keyed)
        self.assertEqual(actions._record_playback_frame_gap_total, 0)
        self.assertEqual(actions._record_last_keyed_frame, 3)
        self.assertEqual(actions._record_next_frame, 4)
        for track in cam.tracks.values():
            for frame in (1, 2, 3):
                self.assertIn(frame, track.GetCurve().values)

    def test_live_playback_recording_uses_distinct_control_samples_for_backfilled_frames(self):
        actions = C4DActions(action_queue=MainThreadActionQueue())
        fake_c4d = self._FakeC4D()
        doc = fake_c4d.documents.GetActiveDocument()
        cam = self._FakeCamera(fake_c4d.Ocamera, name="OmniscientCamera")
        doc.InsertObject(cam)
        doc.base_draw.scene_camera = cam
        actions._timeline_recording = True
        actions._timeline_playing = True
        actions._record_bake_every_frame = True
        actions._record_last_keyed_frame = 10
        actions._record_next_frame = 11
        actions._record_start_frame = 10
        actions._record_playback_start_epoch_ns = 1_000_000_000
        actions._record_last_pose_sample = actions._build_camera_pose_sample(
            frame_pos=10.0,
            position=(10.0, 0.0, 0.0),
            rotation=(0.10, 0.0, 0.0),
        )

        with mock.patch("stream.c4d_actions.c4d", fake_c4d):
            doc._current_frame = 11
            cam.SetMg(
                self._FakeMatrix(
                    off=self._FakeVector(11.0, 0.0, 0.0),
                    hpb=self._FakeVector(0.11, 0.0, 0.0),
                    label="frame11",
                )
            )
            self.assertTrue(
                actions._record_live_playback_frame(
                    doc,
                    cam,
                    {"__omniscient_recv_epoch_ns": 1_033_333_334},
                )
            )
            doc._current_frame = 12
            cam.SetMg(
                self._FakeMatrix(
                    off=self._FakeVector(12.0, 0.0, 0.0),
                    hpb=self._FakeVector(0.12, 0.0, 0.0),
                    label="frame12",
                )
            )
            self.assertTrue(
                actions._record_live_playback_frame(
                    doc,
                    cam,
                    {"__omniscient_recv_epoch_ns": 1_066_666_667},
                )
            )
            doc._current_frame = 13
            cam.SetMg(
                self._FakeMatrix(
                    off=self._FakeVector(13.0, 0.0, 0.0),
                    hpb=self._FakeVector(0.13, 0.0, 0.0),
                    label="frame13",
                )
            )
            self.assertTrue(
                actions._record_live_playback_frame(
                    doc,
                    cam,
                    {"__omniscient_recv_epoch_ns": 1_100_000_000},
                )
            )

        pos_x_track_id = fake_c4d.DescID(
            fake_c4d.DescLevel(fake_c4d.ID_BASEOBJECT_POSITION, fake_c4d.DTYPE_VECTOR, 0),
            fake_c4d.DescLevel(1000, fake_c4d.DTYPE_REAL, 0),
        )
        rot_x_track_id = fake_c4d.DescID(
            fake_c4d.DescLevel(fake_c4d.ID_BASEOBJECT_ROTATION, fake_c4d.DTYPE_VECTOR, 0),
            fake_c4d.DescLevel(1000, fake_c4d.DTYPE_REAL, 0),
        )
        self.assertEqual(cam.tracks[pos_x_track_id].GetCurve().values[11], 11.0)
        self.assertEqual(cam.tracks[pos_x_track_id].GetCurve().values[12], 12.0)
        self.assertEqual(cam.tracks[pos_x_track_id].GetCurve().values[13], 13.0)
        self.assertAlmostEqual(cam.tracks[rot_x_track_id].GetCurve().values[11], 0.11)
        self.assertAlmostEqual(cam.tracks[rot_x_track_id].GetCurve().values[12], 0.12)
        self.assertAlmostEqual(cam.tracks[rot_x_track_id].GetCurve().values[13], 0.13)

    def test_live_playback_recording_buffers_future_timed_sample_until_timeline_reaches_frame(self):
        actions = C4DActions(action_queue=MainThreadActionQueue())
        fake_c4d = self._FakeC4D()
        doc = fake_c4d.documents.GetActiveDocument()
        cam = self._FakeCamera(fake_c4d.Ocamera, name="OmniscientCamera")
        doc.InsertObject(cam)
        doc.base_draw.scene_camera = cam
        doc._current_frame = 11
        actions._timeline_recording = True
        actions._timeline_playing = True
        actions._record_bake_every_frame = True
        actions._record_last_keyed_frame = 10
        actions._record_next_frame = 11
        actions._record_start_frame = 10
        actions._record_playback_start_epoch_ns = 1_000_000_000

        with mock.patch("stream.c4d_actions.c4d", fake_c4d):
            cam.SetMg(
                self._FakeMatrix(
                    off=self._FakeVector(12.0, 0.0, 0.0),
                    hpb=self._FakeVector(0.12, 0.0, 0.0),
                    label="future_frame12",
                )
            )
            self.assertTrue(
                actions._record_live_playback_frame(
                    doc,
                    cam,
                    {"__omniscient_recv_epoch_ns": 1_066_666_667},
                )
            )

            pos_x_track_id = fake_c4d.DescID(
                fake_c4d.DescLevel(fake_c4d.ID_BASEOBJECT_POSITION, fake_c4d.DTYPE_VECTOR, 0),
                fake_c4d.DescLevel(1000, fake_c4d.DTYPE_REAL, 0),
            )
            self.assertIn(11, cam.tracks[pos_x_track_id].GetCurve().values)
            self.assertNotIn(12, cam.tracks[pos_x_track_id].GetCurve().values)

            doc._current_frame = 12
            self.assertTrue(actions._tick_camera_recording(doc, include_playback=True))

        self.assertEqual(cam.tracks[pos_x_track_id].GetCurve().values[12], 12.0)

    def test_live_playback_recording_stops_at_timeline_end(self):
        actions = C4DActions(action_queue=MainThreadActionQueue())
        fake_c4d = self._FakeC4D()
        doc = fake_c4d.documents.GetActiveDocument()
        cam = self._FakeCamera(fake_c4d.Ocamera, name="OmniscientCamera")
        cam.SetMg(
            self._FakeMatrix(
                off=self._FakeVector(7.0, 8.0, 9.0),
                hpb=self._FakeVector(0.4, 0.5, 0.6),
                label="timeline_end",
            )
        )
        doc.InsertObject(cam)
        doc.base_draw.scene_camera = cam
        doc._current_frame = 120
        actions._timeline_recording = True
        actions._timeline_playing = True
        actions._record_bake_every_frame = True
        actions._record_last_keyed_frame = 119

        with mock.patch("stream.c4d_actions.c4d", fake_c4d):
            keyed = actions._record_live_playback_frame(doc, cam)

        self.assertTrue(keyed)
        self.assertFalse(actions._timeline_recording)
        self.assertFalse(actions._timeline_playing)
        self.assertIn((True, True), doc.run_animation_calls)

    def test_live_playback_recording_skips_rekeying_same_frame(self):
        actions = C4DActions(action_queue=MainThreadActionQueue())
        fake_c4d = self._FakeC4D()
        doc = fake_c4d.documents.GetActiveDocument()
        cam = self._FakeCamera(fake_c4d.Ocamera, name="OmniscientCamera")
        cam.SetMg(
            self._FakeMatrix(
                off=self._FakeVector(10.0, 11.0, 12.0),
                hpb=self._FakeVector(0.2, 0.3, 0.4),
                label="same_frame",
            )
        )
        doc.InsertObject(cam)
        doc.base_draw.scene_camera = cam
        doc._current_frame = 12
        actions._timeline_recording = True
        actions._timeline_playing = True
        actions._record_bake_every_frame = True
        actions._record_last_keyed_frame = 12

        with mock.patch("stream.c4d_actions.c4d", fake_c4d):
            keyed = actions._record_live_playback_frame(doc, cam)

        self.assertFalse(keyed)
        self.assertEqual(cam.tracks, {})

    def test_cam_motion_coalesces_during_recording_playback(self):
        queue = MainThreadActionQueue()
        actions = C4DActions(action_queue=queue)
        actions._timeline_recording = True
        actions._timeline_playing = True

        first = actions._handle_cam_motion({"type": "cam_motion", "viewMatrix": {"col0": [1, 0, 0, 0]}})
        second = actions._handle_cam_motion({"type": "cam_motion", "viewMatrix": {"col0": [2, 0, 0, 0]}})

        self.assertTrue(first.success)
        self.assertTrue(second.success)
        self.assertEqual(queue.size(), 1)

    def test_cam_fps_coalesces_during_recording_playback(self):
        queue = MainThreadActionQueue()
        actions = C4DActions(action_queue=queue)
        actions._timeline_recording = True
        actions._timeline_playing = True

        first = actions._handle_cam_fps({"type": "cam_fps", "move": [0, 0, 0], "look": [0, 0]})
        second = actions._handle_cam_fps({"type": "cam_fps", "move": [0, 0, 0], "look": [1, 0]})

        self.assertTrue(first.success)
        self.assertTrue(second.success)
        self.assertEqual(queue.size(), 1)

    def test_cam_motion_is_queued_during_plain_timeline_playback(self):
        queue = MainThreadActionQueue()
        actions = C4DActions(action_queue=queue)
        actions._timeline_playing = True

        result = actions._handle_cam_motion({"type": "cam_motion", "viewMatrix": {"col0": [1, 0, 0, 0]}})

        self.assertTrue(result.success)
        self.assertEqual(result.message, "Queued cam_motion")
        self.assertEqual(queue.size(), 1)
        self.assertIn("cam_motion", actions._coalesced_payloads)
        self.assertTrue(actions._timeline_playing)

    def test_cam_fps_is_queued_during_plain_timeline_playback(self):
        queue = MainThreadActionQueue()
        actions = C4DActions(action_queue=queue)
        actions._timeline_playing = True

        result = actions._handle_cam_fps({"type": "cam_fps", "move": [0, 0, 0], "look": [1, 0]})

        self.assertTrue(result.success)
        self.assertEqual(result.message, "Queued cam_fps")
        self.assertEqual(queue.size(), 1)
        self.assertIn("cam_fps", actions._coalesced_payloads)
        self.assertTrue(actions._timeline_playing)

    def test_plain_playback_camera_tracks_resume_after_live_input_expires(self):
        actions = C4DActions(action_queue=MainThreadActionQueue())
        fake_c4d = self._FakeC4D()
        doc = fake_c4d.documents.GetActiveDocument()
        cam = self._FakeCamera(fake_c4d.Ocamera, name="OmniscientCamera")
        doc.InsertObject(cam)
        doc.base_draw.scene_camera = cam
        actions._timeline_playing = True
        with mock.patch("stream.c4d_actions.c4d", fake_c4d):
            actions._ensure_vector_track(cam, fake_c4d.ID_BASEOBJECT_POSITION, 0)
            actions._set_camera_anim_override(doc, cam, manual_active=True, now_mono=1.0)
            self.assertTrue(actions._camera_anim_override_active)
            self.assertTrue(all(not track[fake_c4d.ID_CTRACK_ANIMOFF] for track in cam.tracks.values()))
            actions._set_camera_anim_override(doc, cam, manual_active=False, now_mono=1.5)
            self.assertFalse(actions._camera_anim_override_active)
            self.assertTrue(all(track[fake_c4d.ID_CTRACK_ANIMOFF] for track in cam.tracks.values()))

    def test_recording_playback_control_disables_camera_track_animation(self):
        actions = C4DActions(action_queue=MainThreadActionQueue())
        fake_c4d = self._FakeC4D()
        doc = fake_c4d.documents.GetActiveDocument()
        cam = self._FakeCamera(fake_c4d.Ocamera, name="OmniscientCamera")
        doc.InsertObject(cam)
        doc.base_draw.scene_camera = cam
        actions._timeline_recording = True
        actions._timeline_playing = True
        actions._ensure_vector_track(cam, fake_c4d.ID_BASEOBJECT_POSITION, 0)
        actions._ensure_vector_track(cam, fake_c4d.ID_BASEOBJECT_ROTATION, 0)

        with mock.patch("stream.c4d_actions.c4d", fake_c4d):
            actions._set_camera_anim_override(doc, cam, manual_active=True, now_mono=1.0)

        for track in cam.tracks.values():
            self.assertFalse(track[fake_c4d.ID_CTRACK_ANIMOFF])

    def test_recording_tick_restores_camera_track_animation_after_manual_control_expires(self):
        actions = C4DActions(action_queue=MainThreadActionQueue())
        fake_c4d = self._FakeC4D()
        doc = fake_c4d.documents.GetActiveDocument()
        cam = self._FakeCamera(fake_c4d.Ocamera, name="OmniscientCamera")
        cam.SetMg(
            self._FakeMatrix(
                off=self._FakeVector(1.0, 2.0, 3.0),
                hpb=self._FakeVector(0.1, 0.2, 0.3),
                label="restore_override",
            )
        )
        doc.InsertObject(cam)
        doc.base_draw.scene_camera = cam
        actions._timeline_recording = True
        actions._timeline_playing = True
        actions._ensure_vector_track(cam, fake_c4d.ID_BASEOBJECT_POSITION, 0)
        actions._ensure_vector_track(cam, fake_c4d.ID_BASEOBJECT_ROTATION, 0)

        with mock.patch("stream.c4d_actions.c4d", fake_c4d):
            actions._set_camera_anim_override(doc, cam, manual_active=True, now_mono=1.0)
            actions._camera_manual_active_until = 0.0
            actions._tick_camera_recording(doc, include_playback=True)

        for track in cam.tracks.values():
            self.assertTrue(track[fake_c4d.ID_CTRACK_ANIMOFF])
        self.assertFalse(actions._camera_anim_override_active)

    def test_camera_anim_override_handles_unhashable_track_ids(self):
        actions = C4DActions(action_queue=MainThreadActionQueue())
        fake_c4d = self._FakeC4D()
        doc = fake_c4d.documents.GetActiveDocument()
        cam = self._FakeCamera(fake_c4d.Ocamera, name="OmniscientCamera")
        doc.InsertObject(cam)
        doc.base_draw.scene_camera = cam
        actions._timeline_recording = True
        actions._timeline_playing = True

        class _UnhashableDescID:
            def __repr__(self):
                return "UnhashableDescID(posx)"

            __hash__ = None

        unhashable_id = _UnhashableDescID()
        track = self._FakeTrack(cam, unhashable_id)
        cam.tracks = {0: track}

        with mock.patch("stream.c4d_actions.c4d", fake_c4d):
            actions._set_camera_anim_override(doc, cam, manual_active=True, now_mono=1.0)
            actions._camera_manual_active_until = 0.0
            restored = actions._restore_camera_anim_override(doc, cam)

        self.assertTrue(restored)
        self.assertTrue(track[fake_c4d.ID_CTRACK_ANIMOFF])

    def test_cam_pose_dispatch_aliases_to_cam_motion(self):
        actions = C4DActions(action_queue=MainThreadActionQueue())
        called = {"count": 0, "payload": None}

        def _fake_cam_motion(payload):
            called["count"] += 1
            called["payload"] = dict(payload or {})
            return ActionResult(True, "ok")

        actions._handle_cam_motion = _fake_cam_motion  # type: ignore[method-assign]
        result = actions.dispatch("cam_pose", {"type": "cam_pose", "viewMatrix": {"col0": [1, 0, 0, 0]}})
        self.assertTrue(result.success)
        self.assertEqual(called["count"], 1)
        self.assertEqual(called["payload"].get("type"), "cam_pose")

    def test_cam_stabilization_updates_and_rejects_stale_versions(self):
        actions = C4DActions(action_queue=MainThreadActionQueue())

        result = actions.dispatch(
            "cam_stabilization",
            {
                "type": "cam_stabilization",
                "configVersion": 2,
                "stabilizeRotation": True,
                "rotationStrength": 0.7,
                "stabilizeTranslation": True,
                "translationStrength": 0.4,
            },
        )
        self.assertTrue(result.success)
        self.assertEqual(actions._stabilization_config_version, 2)
        self.assertTrue(actions._stabilize_rotation)
        self.assertAlmostEqual(actions._rotation_strength, 0.7)
        self.assertTrue(actions._stabilize_translation)
        self.assertAlmostEqual(actions._translation_strength, 0.4)

        stale = actions.dispatch(
            "cam_stabilization",
            {
                "type": "cam_stabilization",
                "configVersion": 1,
                "stabilizeRotation": False,
                "rotationStrength": 0.0,
                "stabilizeTranslation": False,
                "translationStrength": 0.0,
            },
        )
        self.assertTrue(stale.success)
        self.assertIn("stale", stale.message.lower())
        self.assertEqual(actions._stabilization_config_version, 2)
        self.assertTrue(actions._stabilize_rotation)
        self.assertTrue(actions._stabilize_translation)


if __name__ == "__main__":
    unittest.main()
