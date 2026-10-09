import mmap
import os
import struct
import sys
import tempfile
import unittest


REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
LIB_ROOT = os.path.join(REPO_ROOT, "Omniscient", "lib")
if LIB_ROOT not in sys.path:
    sys.path.insert(0, LIB_ROOT)

from stream.models import StreamConfig
from stream.runtime import StreamRuntime
from stream.shared_memory import (
    HEADER_SIZE,
    SHM_MAGIC,
    SLOT_PAYLOAD_OFFSET,
    SLOT_SIZE,
    TOTAL_SIZE,
    SharedMemoryWriter,
)
from stream.session_manager import StreamSessionManager
from stream.helper_control_client import ControlResponse
from stream.models import SessionPhase
from stream.viewport_capture import ViewportCapture, ViewportFrame


class DepthConfigTests(unittest.TestCase):
    def test_depth_disabled_by_default(self):
        cfg = StreamConfig()
        self.assertFalse(cfg.depth_enabled)

        parsed = StreamConfig.from_dict({})
        self.assertFalse(parsed.depth_enabled)

        enabled = StreamConfig.from_dict({"depth_enabled": True})
        self.assertTrue(enabled.depth_enabled)


class DefaultPolicyTests(unittest.TestCase):
    def test_stream_default_configuration_matches_runtime_defaults(self):
        runtime = None
        capture = None
        try:
            runtime = StreamRuntime()
            capture = ViewportCapture()
            self.assertEqual(runtime._max_stream_short_edge, 1280)
            self.assertTrue(capture._auto_downscale)
            self.assertAlmostEqual(capture._auto_downscale_factor, 0.7)
            self.assertEqual(capture._auto_downscale_min_short_edge, 180)
            self.assertFalse(capture._reuse_last_good_on_black)
            self.assertFalse(capture._reject_black_frames)
            self.assertEqual(capture._native_stale_redraw_streak, 4)
            self.assertFalse(capture._native_auto_enable_on_black)
            self.assertFalse(capture._native_black_retry_redraw)
        finally:
            if runtime is not None:
                runtime.shutdown()
            if capture is not None:
                capture.stop()

    def test_readme_defaults_are_kept_in_sync(self):
        readme_path = os.path.join(REPO_ROOT, "README.md")
        with open(readme_path, "r", encoding="utf-8") as handle:
            content = handle.read()

        self.assertIn("`OMNISCIENT_C4D_MAX_SHORT_EDGE`: cap requested stream size by short edge (default `1280`", content)
        self.assertIn("`OMNISCIENT_C4D_AUTO_DOWNSCALE`: `1` by default.", content)
        self.assertIn("`OMNISCIENT_C4D_AUTO_DOWNSCALE_FACTOR`: multiplicative downscale step (default `0.7`).", content)
        self.assertIn(
            "`OMNISCIENT_C4D_AUTO_DOWNSCALE_MIN_SHORT_EDGE`: lower bound for auto-downscale short edge (default `180`).",
            content,
        )
        self.assertIn("`OMNISCIENT_C4D_REJECT_BLACK_FRAMES`: `0` by default.", content)
        self.assertIn(
            "`OMNISCIENT_C4D_NATIVE_STALE_REDRAW_STREAK`: consecutive identical native frames during active control before a forced refresh (default `4`, set `0` to disable).",
            content,
        )
        self.assertIn("`OMNISCIENT_C4D_NATIVE_AUTO_ENABLE_ON_BLACK`: `0` by default", content)


class DepthSizingTests(unittest.TestCase):
    def test_runtime_dimension_fit_accounts_for_depth_payload(self):
        no_depth_w, no_depth_h = StreamRuntime._resolve_stream_dimensions("4k", 16.0 / 9.0, include_depth=False)
        depth_w, depth_h = StreamRuntime._resolve_stream_dimensions("4k", 16.0 / 9.0, include_depth=True)

        self.assertGreater(no_depth_w * no_depth_h, depth_w * depth_h)
        self.assertEqual(depth_w % 2, 0)
        self.assertEqual(depth_h % 2, 0)

        max_pixels_with_depth = (SLOT_SIZE - SLOT_PAYLOAD_OFFSET - 1024) // 8
        self.assertLessEqual(depth_w * depth_h, max_pixels_with_depth)

    def test_viewport_dimension_fit_accounts_for_depth_payload(self):
        width, height = ViewportCapture._resolve_dimensions(3840, 2160, include_depth=True)
        max_pixels_with_depth = (SLOT_SIZE - SLOT_PAYLOAD_OFFSET - 1024) // 8
        self.assertLessEqual(width * height, max_pixels_with_depth)
        self.assertEqual(width % 2, 0)
        self.assertEqual(height % 2, 0)


class DepthPayloadTests(unittest.TestCase):
    def test_shared_memory_writer_records_depth_payload_length(self):
        with tempfile.TemporaryDirectory() as tmp:
            shm_path = os.path.join(tmp, "viewport_depth.shm")
            writer = SharedMemoryWriter(shm_path)

            metadata = b'{"frame_id":7}'
            color = bytes([11, 22, 33, 255] * 4)  # 2x2 RGBA
            depth_f32 = struct.pack("<4f", 0.1, 0.2, 0.3, 0.4)

            ok = writer.write_frame(
                frame_id=7,
                width=2,
                height=2,
                metadata_json=metadata,
                color_rgba=color,
                depth_f32=depth_f32,
            )
            self.assertTrue(ok)
            writer.close()

            with open(shm_path, "rb") as handle:
                mm = mmap.mmap(handle.fileno(), TOTAL_SIZE, access=mmap.ACCESS_READ)
                try:
                    slot_base = HEADER_SIZE
                    self.assertEqual(struct.unpack_from("<I", mm, slot_base + 24)[0], len(depth_f32))

                    payload_base = slot_base + SLOT_PAYLOAD_OFFSET
                    meta_end = payload_base + len(metadata)
                    color_end = meta_end + len(color)
                    depth_end = color_end + len(depth_f32)
                    self.assertEqual(mm[color_end:depth_end], depth_f32)
                finally:
                    mm.close()

    def test_luma_depth_fallback_shape_and_range(self):
        rgba_top_down = bytes(
            [
                255,
                255,
                255,
                255,
                0,
                0,
                0,
                255,
                128,
                128,
                128,
                255,
                64,
                32,
                16,
                255,
            ]
        )
        depth = ViewportCapture._build_luma_depth_f32(rgba_top_down, 2, 2)
        self.assertEqual(len(depth), 2 * 2 * 4)

        values = struct.unpack("<4f", depth)
        for value in values:
            self.assertGreaterEqual(value, 0.0)
            self.assertLessEqual(value, 1.0)


class ViewportRenderFlagTests(unittest.TestCase):
    def test_render_flags_default_to_safe_clone_behavior(self):
        key_no_clone = "OMNISCIENT_C4D_RENDER_NODOCCLONE"
        key_preview = "OMNISCIENT_C4D_RENDER_PREVIEW"
        old_no_clone = os.environ.get(key_no_clone)
        old_preview = os.environ.get(key_preview)
        try:
            os.environ.pop(key_no_clone, None)
            os.environ[key_preview] = "1"
            capture = ViewportCapture()

            class _C4D:
                RENDERFLAGS_EXTERNAL = 0x01
                RENDERFLAGS_NODOCUMENTCLONE = 0x02
                RENDERFLAGS_PREVIEWRENDER = 0x04

            flags = capture._build_render_flags(_C4D())
            self.assertEqual(flags & _C4D.RENDERFLAGS_EXTERNAL, _C4D.RENDERFLAGS_EXTERNAL)
            self.assertEqual(flags & _C4D.RENDERFLAGS_PREVIEWRENDER, _C4D.RENDERFLAGS_PREVIEWRENDER)
            self.assertEqual(flags & _C4D.RENDERFLAGS_NODOCUMENTCLONE, 0)
        finally:
            if old_no_clone is None:
                os.environ.pop(key_no_clone, None)
            else:
                os.environ[key_no_clone] = old_no_clone
            if old_preview is None:
                os.environ.pop(key_preview, None)
            else:
                os.environ[key_preview] = old_preview

    def test_render_flags_allow_opt_in_nodocumentclone(self):
        key = "OMNISCIENT_C4D_RENDER_NODOCCLONE"
        original = os.environ.get(key)
        try:
            os.environ[key] = "1"
            capture = ViewportCapture()

            class _C4D:
                RENDERFLAGS_EXTERNAL = 0x01
                RENDERFLAGS_NODOCUMENTCLONE = 0x02
                RENDERFLAGS_PREVIEWRENDER = 0x00

            flags = capture._build_render_flags(_C4D())
            self.assertEqual(flags & _C4D.RENDERFLAGS_NODOCUMENTCLONE, _C4D.RENDERFLAGS_NODOCUMENTCLONE)
        finally:
            if original is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = original

    def test_render_document_falls_back_when_preview_call_fails(self):
        key_preview = "OMNISCIENT_C4D_RENDER_PREVIEW"
        key_fallback = "OMNISCIENT_C4D_PREVIEW_FALLBACK"
        key_native = "OMNISCIENT_C4D_NATIVE_CAPTURE"
        old_preview = os.environ.get(key_preview)
        old_fallback = os.environ.get(key_fallback)
        old_native = os.environ.get(key_native)
        try:
            os.environ[key_preview] = "1"
            os.environ[key_fallback] = "1"
            os.environ[key_native] = "0"
            capture = ViewportCapture()

            class _RenderData:
                def GetData(self):
                    return {}

            class _Doc:
                def GetActiveRenderData(self):
                    return _RenderData()

            class _Bitmap:
                def Init(self, *_args):
                    return 0

                def GetPixelCnt(self, *_args):
                    mode = _args[5] if len(_args) >= 6 else None
                    if mode == "rgb":
                        dst = _args[3]
                        dst[0:3] = bytes([80, 120, 160])
                        return True
                    return False

            class _Bitmaps:
                @staticmethod
                def BaseBitmap():
                    return _Bitmap()

            class _Docs:
                @staticmethod
                def RenderDocument(_doc, _render_data, _bitmap, flags, *_rest):
                    if flags & 0x04:
                        raise RuntimeError("preview path failed")
                    return True

            class _C4D:
                IMAGERESULT_OK = 0
                RENDERFLAGS_EXTERNAL = 0x01
                RENDERFLAGS_PREVIEWRENDER = 0x04
                COLORMODE_RGB = "rgb"
                COLORMODE_ARGB = "argb"
                PIXELCNT_0 = 0
                bitmaps = _Bitmaps()
                documents = _Docs()

            rgba = capture._capture_rgba_bitmap(_C4D(), _Doc(), 1, 1)
            self.assertEqual(rgba, bytes([80, 120, 160, 255]))
            self.assertTrue(capture._preview_render_disabled)
            self.assertEqual(capture._last_color_source, "render_document")
        finally:
            if old_preview is None:
                os.environ.pop(key_preview, None)
            else:
                os.environ[key_preview] = old_preview
            if old_fallback is None:
                os.environ.pop(key_fallback, None)
            else:
                os.environ[key_fallback] = old_fallback
            if old_native is None:
                os.environ.pop(key_native, None)
            else:
                os.environ[key_native] = old_native

    def test_render_document_promotes_to_preview_when_non_preview_is_black(self):
        key_preview = "OMNISCIENT_C4D_RENDER_PREVIEW"
        key_fallback = "OMNISCIENT_C4D_PREVIEW_FALLBACK"
        key_native = "OMNISCIENT_C4D_NATIVE_CAPTURE"
        old_preview = os.environ.get(key_preview)
        old_fallback = os.environ.get(key_fallback)
        old_native = os.environ.get(key_native)
        try:
            os.environ[key_preview] = "0"
            os.environ[key_fallback] = "1"
            os.environ[key_native] = "0"
            capture = ViewportCapture()

            class _RenderData:
                def GetData(self):
                    return {}

            class _Doc:
                def GetActiveRenderData(self):
                    return _RenderData()

            class _Bitmap:
                def __init__(self):
                    self._is_preview = False

                def Init(self, *_args):
                    return 0

                def GetPixelCnt(self, *_args):
                    mode = _args[5] if len(_args) >= 6 else None
                    if mode == "rgb":
                        dst = _args[3]
                        if self._is_preview:
                            dst[0:3] = bytes([90, 130, 170])
                        else:
                            dst[0:3] = bytes([0, 0, 0])
                        return True
                    return False

            class _Bitmaps:
                @staticmethod
                def BaseBitmap():
                    return _Bitmap()

            class _Docs:
                @staticmethod
                def RenderDocument(_doc, _render_data, bitmap, flags, *_rest):
                    bitmap._is_preview = bool(flags & 0x04)
                    return True

            class _C4D:
                IMAGERESULT_OK = 0
                RENDERFLAGS_EXTERNAL = 0x01
                RENDERFLAGS_PREVIEWRENDER = 0x04
                COLORMODE_RGB = "rgb"
                COLORMODE_ARGB = "argb"
                PIXELCNT_0 = 0
                bitmaps = _Bitmaps()
                documents = _Docs()

            rgba = capture._capture_rgba_bitmap(_C4D(), _Doc(), 1, 1)
            self.assertEqual(rgba, bytes([90, 130, 170, 255]))
            self.assertTrue(capture._force_preview_render)
            self.assertFalse(capture._preview_render_disabled)
            self.assertEqual(capture._last_color_source, "render_document")
        finally:
            if old_preview is None:
                os.environ.pop(key_preview, None)
            else:
                os.environ[key_preview] = old_preview
            if old_fallback is None:
                os.environ.pop(key_fallback, None)
            else:
                os.environ[key_fallback] = old_fallback
            if old_native is None:
                os.environ.pop(key_native, None)
            else:
                os.environ[key_native] = old_native

    def test_render_data_prefers_getdatainstance_without_legacy_fallback(self):
        key = "OMNISCIENT_C4D_RENDERDATA_GETDATA_LEGACY"
        original = os.environ.get(key)
        try:
            os.environ[key] = "0"
            capture = ViewportCapture()

            class _RenderData:
                def __init__(self):
                    self.calls = []

                def GetData(self):
                    self.calls.append("GetData")
                    return {"kind": "legacy"}

                def GetDataInstance(self):
                    self.calls.append("GetDataInstance")
                    return {"kind": "instance"}

            rd = _RenderData()
            payload = capture._extract_render_data(rd)
            self.assertEqual(payload.get("kind"), "instance")
            self.assertEqual(rd.calls, ["GetDataInstance"])
        finally:
            if original is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = original

    def test_render_data_ignores_legacy_getdata_even_when_opted_in(self):
        key = "OMNISCIENT_C4D_RENDERDATA_GETDATA_LEGACY"
        original = os.environ.get(key)
        try:
            os.environ[key] = "1"
            capture = ViewportCapture()

            class _RenderData:
                def __init__(self):
                    self.calls = []

                def GetData(self):
                    self.calls.append("GetData")
                    return {"kind": "legacy"}

                def GetDataInstance(self):
                    self.calls.append("GetDataInstance")
                    return {"kind": "instance"}

            rd = _RenderData()
            payload = capture._extract_render_data(rd)
            self.assertEqual(payload.get("kind"), "instance")
            self.assertEqual(rd.calls, ["GetDataInstance"])
        finally:
            if original is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = original

    def test_all_zero_rgba_detection(self):
        self.assertTrue(ViewportCapture._looks_all_zero_rgba(bytes([0, 0, 0, 0] * 16)))
        self.assertFalse(ViewportCapture._looks_all_zero_rgba(bytes([0, 0, 0, 255] * 16)))
        mostly_zero = bytearray(32 * 1024)
        mostly_zero[-1] = 1
        self.assertFalse(ViewportCapture._looks_all_zero_rgba(bytes(mostly_zero)))

    def test_bitmap_to_rgba_prefers_bulk_rgb_before_getpixel_fallback(self):
        class _C4D:
            PIXELCNT_0 = 0
            COLORMODE_ARGB = "argb"
            COLORMODE_RGB = "rgb"

        class _Bitmap:
            def GetPixelCnt(self, *_args):
                mode = _args[5] if len(_args) >= 6 else None
                if mode == "argb":
                    # Simulate unusable ARGB payload.
                    return True
                if mode == "rgb":
                    dst = _args[3]
                    dst[0:3] = bytes([12, 34, 56])
                    return True
                return False

            def GetPixel(self, _x, _y):
                raise AssertionError("slow per-pixel fallback should not be used")

        rgba = ViewportCapture._bitmap_to_rgba(_C4D(), _Bitmap(), 1, 1)
        self.assertEqual(rgba, bytes([12, 34, 56, 255]))

    def test_bitmap_to_rgba_reads_rgb_scanlines_row_by_row(self):
        class _C4D:
            PIXELCNT_0 = 0
            COLORMODE_ARGB = None
            COLORMODE_RGB = "rgb"

        class _Bitmap:
            def __init__(self):
                self.rows = []

            def GetPixelCnt(self, x, y, cnt, dst, inc, mode, _flags):
                self.rows.append((x, y, cnt, inc, mode))
                if mode != "rgb":
                    return False
                if y == 0:
                    dst[0:6] = bytes([1, 2, 3, 4, 5, 6])
                else:
                    dst[0:6] = bytes([7, 8, 9, 10, 11, 12])
                return True

            def GetPixel(self, _x, _y):
                raise AssertionError("slow per-pixel fallback should not be used")

        bitmap = _Bitmap()
        rgba = ViewportCapture._bitmap_to_rgba(_C4D(), bitmap, 2, 2)
        self.assertEqual(
            rgba,
            bytes(
                [
                    1, 2, 3, 255,
                    4, 5, 6, 255,
                    7, 8, 9, 255,
                    10, 11, 12, 255,
                ]
            ),
        )
        self.assertEqual(bitmap.rows, [(0, 0, 2, 3, "rgb"), (0, 1, 2, 3, "rgb")])

    def test_bitmap_to_rgba_uses_getpixel_when_bulk_read_fails(self):
        class _C4D:
            PIXELCNT_0 = 0
            COLORMODE_ARGB = None
            COLORMODE_RGB = "rgb"

        class _Bitmap:
            def GetPixelCnt(self, *_args):
                return False

            def GetPixel(self, x, y):
                if x == 0 and y == 0:
                    return (9, 8, 7)
                return (6, 5, 4)

        rgba = ViewportCapture._bitmap_to_rgba(_C4D(), _Bitmap(), 2, 1)
        self.assertEqual(rgba, bytes([9, 8, 7, 255, 6, 5, 4, 255]))

    def test_detects_all_black_rgb(self):
        self.assertTrue(ViewportCapture._looks_all_black_rgb(bytes([0, 0, 0, 255] * 8)))
        self.assertFalse(ViewportCapture._looks_all_black_rgb(bytes([1, 0, 0, 255] * 8)))

    def test_sample_rgba_signal_reports_nonblack_ratio_and_luma(self):
        rgba = bytes(
            [
                0, 0, 0, 255,
                255, 255, 255, 255,
                64, 64, 64, 255,
                0, 0, 0, 255,
            ]
        )
        luma, ratio = ViewportCapture._sample_rgba_signal(rgba, width=2, height=2, sample_step=1)
        self.assertGreater(luma, 0.2)
        self.assertLess(luma, 0.8)
        self.assertAlmostEqual(ratio, 0.5, places=2)

    def test_capture_due_uses_adaptive_interval(self):
        key_rate = "OMNISCIENT_C4D_ADAPTIVE_CAPTURE_RATE"
        key_min = "OMNISCIENT_C4D_MIN_CAPTURE_INTERVAL"
        old_rate = os.environ.get(key_rate)
        old_min = os.environ.get(key_min)
        try:
            os.environ[key_rate] = "1"
            os.environ[key_min] = "0.2"
            capture = ViewportCapture()
            capture._target_fps = 60
            capture._last_capture_duration_s = 0.2
            capture._next_capture_deadline = 0.0

            self.assertTrue(capture._capture_due(10.0))
            # Adaptive interval should be max(1/60, 0.2, 0.2*1.5) == 0.3
            self.assertAlmostEqual(capture._next_capture_deadline, 10.3, places=3)
        finally:
            if old_rate is None:
                os.environ.pop(key_rate, None)
            else:
                os.environ[key_rate] = old_rate
            if old_min is None:
                os.environ.pop(key_min, None)
            else:
                os.environ[key_min] = old_min

    def test_auto_downscale_reduces_dimensions_when_capture_too_slow(self):
        key_enabled = "OMNISCIENT_C4D_AUTO_DOWNSCALE"
        key_budget = "OMNISCIENT_C4D_CAPTURE_BUDGET_MS"
        key_factor = "OMNISCIENT_C4D_AUTO_DOWNSCALE_FACTOR"
        key_min_edge = "OMNISCIENT_C4D_AUTO_DOWNSCALE_MIN_SHORT_EDGE"
        old_enabled = os.environ.get(key_enabled)
        old_budget = os.environ.get(key_budget)
        old_factor = os.environ.get(key_factor)
        old_min_edge = os.environ.get(key_min_edge)
        try:
            os.environ[key_enabled] = "1"
            os.environ[key_budget] = "100"
            os.environ[key_factor] = "0.5"
            os.environ[key_min_edge] = "240"

            capture = ViewportCapture()
            capture._width = 1280
            capture._height = 720
            capture._last_auto_downscale_ts = 0.0
            capture._maybe_auto_downscale(0.3, now_monotonic=10.0)

            self.assertLess(capture._width, 1280)
            self.assertLess(capture._height, 720)
            self.assertGreaterEqual(min(capture._width, capture._height), 240)
        finally:
            if old_enabled is None:
                os.environ.pop(key_enabled, None)
            else:
                os.environ[key_enabled] = old_enabled
            if old_budget is None:
                os.environ.pop(key_budget, None)
            else:
                os.environ[key_budget] = old_budget
            if old_factor is None:
                os.environ.pop(key_factor, None)
            else:
                os.environ[key_factor] = old_factor
            if old_min_edge is None:
                os.environ.pop(key_min_edge, None)
            else:
                os.environ[key_min_edge] = old_min_edge

    def test_auto_downscale_uses_dynamic_scale_when_capture_is_far_over_budget(self):
        key_enabled = "OMNISCIENT_C4D_AUTO_DOWNSCALE"
        key_budget = "OMNISCIENT_C4D_CAPTURE_BUDGET_MS"
        key_factor = "OMNISCIENT_C4D_AUTO_DOWNSCALE_FACTOR"
        key_min_edge = "OMNISCIENT_C4D_AUTO_DOWNSCALE_MIN_SHORT_EDGE"
        old_enabled = os.environ.get(key_enabled)
        old_budget = os.environ.get(key_budget)
        old_factor = os.environ.get(key_factor)
        old_min_edge = os.environ.get(key_min_edge)
        try:
            os.environ[key_enabled] = "1"
            os.environ[key_budget] = "100"
            os.environ[key_factor] = "0.7"
            os.environ[key_min_edge] = "120"

            capture = ViewportCapture()
            capture._width = 960
            capture._height = 540
            capture._last_auto_downscale_ts = 0.0
            capture._maybe_auto_downscale(2.0, now_monotonic=10.0)

            self.assertLess(capture._width, 400)
            self.assertLess(capture._height, 240)
        finally:
            if old_enabled is None:
                os.environ.pop(key_enabled, None)
            else:
                os.environ[key_enabled] = old_enabled
            if old_budget is None:
                os.environ.pop(key_budget, None)
            else:
                os.environ[key_budget] = old_budget
            if old_factor is None:
                os.environ.pop(key_factor, None)
            else:
                os.environ[key_factor] = old_factor
            if old_min_edge is None:
                os.environ.pop(key_min_edge, None)
            else:
                os.environ[key_min_edge] = old_min_edge

    def test_auto_downscale_skips_black_frame_streaks(self):
        capture = ViewportCapture()
        capture._width = 1280
        capture._height = 720
        capture._black_frame_streak = 5
        capture._last_frame_luma_avg = 0.0
        capture._last_frame_nonblack_ratio = 0.0
        capture._last_auto_downscale_ts = 0.0
        capture._maybe_auto_downscale(0.5, now_monotonic=10.0)
        self.assertEqual(capture._width, 1280)
        self.assertEqual(capture._height, 720)

    def test_capture_tick_does_not_undo_auto_downscale(self):
        capture = ViewportCapture()
        capture._running = True
        capture._width = 960
        capture._height = 540

        class _ShmStats:
            frames_written = 0
            frames_dropped_busy = 0
            frames_overwritten_ready = 0
            write_errors = 0

        class _Writer:
            def __init__(self):
                self.stats = _ShmStats()

            def write_frame(self, **_kwargs):
                return True

        capture._shm_writer = _Writer()

        capture._capture_frame = lambda: ViewportFrame(
            frame_id=1,
            width=960,
            height=540,
            rgba_bytes=bytes([1, 2, 3, 255]) * (960 * 540),
            metadata={},
        )

        def _fake_downscale(_elapsed_s: float, _now_monotonic: float) -> None:
            capture._width = 768
            capture._height = 432

        capture._maybe_auto_downscale = _fake_downscale

        ok = capture.capture_tick(force=True)
        self.assertTrue(ok)
        self.assertEqual(capture._width, 768)
        self.assertEqual(capture._height, 432)


class _FakeHelperProcessConfig:
    def __init__(self, shared_memory_path: str):
        self.shared_memory_path = shared_memory_path

    def ready_timeout_s(self):
        return 30.0


class _FakeHelperProcess:
    def __init__(self, shared_memory_path: str):
        self.config = _FakeHelperProcessConfig(shared_memory_path)
        self.started = False
        self.stopped = False

    def start(self) -> bool:
        self.started = True
        return True

    def wait_until_ready(self, timeout_s: float = 30.0) -> bool:
        return True

    def stop(self) -> bool:
        self.stopped = True
        return True


class _FakeHelperControl:
    def __init__(self, shared_memory_path: str):
        self.shared_memory_path = shared_memory_path
        self.connected = False
        self.start_called = False

    def connect(self) -> bool:
        self.connected = True
        return True

    def close(self) -> None:
        self.connected = False

    def start(self, _config: StreamConfig, *, session_id=None, signaling_url=None) -> ControlResponse:
        self.start_called = True
        if not os.path.exists(self.shared_memory_path):
            return ControlResponse(msg_type="start", success=False, error="missing shared memory")
        with open(self.shared_memory_path, "rb") as handle:
            magic = handle.read(4)
        if magic != SHM_MAGIC:
            return ControlResponse(msg_type="start", success=False, error="invalid shared memory header")
        return ControlResponse(msg_type="start", success=True)

    def stop(self, timeout_s: float = 5.0) -> ControlResponse:
        return ControlResponse(msg_type="stop", success=True)


class SessionStartupOrderingTests(unittest.TestCase):
    def test_start_session_initializes_shared_memory_before_helper_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            shm_path = os.path.join(tmp, "viewport.shm")
            helper_process = _FakeHelperProcess(shm_path)
            helper_control = _FakeHelperControl(shm_path)
            capture = ViewportCapture(shm_path)
            manager = StreamSessionManager(
                helper_process=helper_process,
                helper_control=helper_control,
                viewport_capture=capture,
            )

            config = StreamConfig(
                width=640,
                height=360,
                target_fps=30,
                viewport_enabled=True,
                depth_enabled=False,
            )
            ok = manager.start_session(
                session_id="session-test",
                signaling_url="http://127.0.0.1:8787",
                config=config,
            )
            self.assertTrue(ok)
            self.assertTrue(helper_process.started)
            self.assertTrue(helper_control.start_called)
            self.assertEqual(manager.status.phase, SessionPhase.RUNNING)
            self.assertTrue(capture.is_running())
            self.assertTrue(os.path.exists(shm_path))
            with open(shm_path, "rb") as handle:
                self.assertEqual(handle.read(4), SHM_MAGIC)

            self.assertTrue(manager.stop_session())
            self.assertTrue(helper_process.stopped)
            self.assertEqual(manager.status.phase, SessionPhase.IDLE)


if __name__ == "__main__":
    unittest.main()
