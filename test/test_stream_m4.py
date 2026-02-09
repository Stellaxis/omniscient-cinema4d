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
    SLOT_PAYLOAD_OFFSET,
    SLOT_SIZE,
    TOTAL_SIZE,
    SharedMemoryWriter,
)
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


if __name__ == "__main__":
    unittest.main()
