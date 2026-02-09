import mmap
import os
import struct
import sys
import tempfile
import unittest


REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
LIB_ROOT = os.path.join(REPO_ROOT, "OmniscientImporter", "lib")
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
from stream.viewport_capture import ViewportCapture


class DepthConfigTests(unittest.TestCase):
    def test_depth_disabled_by_default(self):
        cfg = StreamConfig()
        self.assertFalse(cfg.depth_enabled)

        parsed = StreamConfig.from_dict({})
        self.assertFalse(parsed.depth_enabled)

        enabled = StreamConfig.from_dict({"depth_enabled": True})
        self.assertTrue(enabled.depth_enabled)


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


class _FakeHelperProcessConfig:
    def __init__(self, shared_memory_path: str):
        self.shared_memory_path = shared_memory_path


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
