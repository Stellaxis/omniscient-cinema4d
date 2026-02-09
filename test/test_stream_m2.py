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

from stream.runtime import StreamRuntime
from stream.shared_memory import (
    HEADER_SIZE,
    NUM_SLOTS,
    PROTOCOL_VERSION,
    SHM_MAGIC,
    SLOT_PAYLOAD_OFFSET,
    SLOT_SIZE,
    STATE_READY,
    STATE_READING,
    TOTAL_SIZE,
    SharedMemoryWriter,
)


class SharedMemoryWriterTests(unittest.TestCase):
    def _slot_base(self, idx: int) -> int:
        return HEADER_SIZE + (idx * SLOT_SIZE)

    def test_write_frame_populates_header_and_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            shm_path = os.path.join(tmp, "viewport.shm")
            writer = SharedMemoryWriter(shm_path)

            metadata = b'{"frame_id":1}'
            color = bytes([10, 20, 30, 255] * 4)  # 2x2 RGBA
            ok = writer.write_frame(
                frame_id=1,
                width=2,
                height=2,
                metadata_json=metadata,
                color_rgba=color,
                depth_f32=None,
            )
            self.assertTrue(ok)
            writer.close()

            with open(shm_path, "rb") as handle:
                mm = mmap.mmap(handle.fileno(), TOTAL_SIZE, access=mmap.ACCESS_READ)
                try:
                    self.assertEqual(mm[0:4], SHM_MAGIC)
                    self.assertEqual(mm[4], PROTOCOL_VERSION)
                    self.assertEqual(mm[5], NUM_SLOTS)
                    self.assertEqual(struct.unpack_from("<Q", mm, 8)[0], 1)

                    slot_base = self._slot_base(0)
                    self.assertEqual(mm[slot_base], STATE_READY)
                    self.assertEqual(struct.unpack_from("<Q", mm, slot_base + 8)[0], 1)
                    self.assertEqual(struct.unpack_from("<I", mm, slot_base + 16)[0], len(metadata))
                    self.assertEqual(struct.unpack_from("<I", mm, slot_base + 20)[0], len(color))
                    self.assertEqual(struct.unpack_from("<I", mm, slot_base + 24)[0], 0)
                    self.assertEqual(struct.unpack_from("<I", mm, slot_base + 28)[0], 2)
                    self.assertEqual(struct.unpack_from("<I", mm, slot_base + 32)[0], 2)

                    payload_start = slot_base + SLOT_PAYLOAD_OFFSET
                    payload_end = payload_start + len(metadata)
                    self.assertEqual(mm[payload_start:payload_end], metadata)
                    self.assertEqual(mm[payload_end:payload_end + len(color)], color)
                finally:
                    mm.close()

    def test_drop_when_slot_is_being_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            shm_path = os.path.join(tmp, "viewport.shm")
            writer = SharedMemoryWriter(shm_path)
            self.assertTrue(writer.open())

            with open(shm_path, "r+b") as handle:
                mm = mmap.mmap(handle.fileno(), TOTAL_SIZE)
                try:
                    mm[self._slot_base(0)] = STATE_READING
                    mm.flush(0, HEADER_SIZE + 1)
                finally:
                    mm.close()

            ok = writer.write_frame(
                frame_id=1,
                width=2,
                height=2,
                metadata_json=b"{}",
                color_rgba=bytes([1, 2, 3, 4] * 4),
                depth_f32=None,
            )
            self.assertFalse(ok)
            self.assertEqual(writer.stats.frames_dropped_busy, 1)
            self.assertEqual(writer.stats.frames_written, 0)
            writer.close()

    def test_overwrite_stale_ready_slot(self):
        with tempfile.TemporaryDirectory() as tmp:
            shm_path = os.path.join(tmp, "viewport.shm")
            writer = SharedMemoryWriter(shm_path)
            self.assertTrue(writer.open())

            with open(shm_path, "r+b") as handle:
                mm = mmap.mmap(handle.fileno(), TOTAL_SIZE)
                try:
                    mm[self._slot_base(0)] = STATE_READY
                    mm.flush(0, HEADER_SIZE + 1)
                finally:
                    mm.close()

            ok = writer.write_frame(
                frame_id=42,
                width=2,
                height=2,
                metadata_json=b"{}",
                color_rgba=bytes([9, 9, 9, 255] * 4),
                depth_f32=None,
            )
            self.assertTrue(ok)
            self.assertEqual(writer.stats.frames_overwritten_ready, 1)
            self.assertEqual(writer.stats.frames_written, 1)
            writer.close()

    def test_reject_payload_that_exceeds_slot_capacity(self):
        with tempfile.TemporaryDirectory() as tmp:
            shm_path = os.path.join(tmp, "viewport.shm")
            writer = SharedMemoryWriter(shm_path)

            too_large = bytes(SLOT_SIZE)
            ok = writer.write_frame(
                frame_id=1,
                width=2,
                height=2,
                metadata_json=b"{}",
                color_rgba=too_large,
                depth_f32=None,
            )
            self.assertFalse(ok)
            self.assertGreaterEqual(writer.stats.write_errors, 1)
            writer.close()


class RuntimeGeometryTests(unittest.TestCase):
    def test_resolve_dimensions_clamps_to_slot_capacity(self):
        width, height = StreamRuntime._resolve_stream_dimensions("4k", 16.0 / 9.0)
        self.assertGreater(width, 0)
        self.assertGreater(height, 0)
        self.assertEqual(width % 2, 0)
        self.assertEqual(height % 2, 0)

        # 8MB slot minus metadata headroom in runtime helper.
        max_pixels = (SLOT_SIZE - SLOT_PAYLOAD_OFFSET - 1024) // 4
        self.assertLessEqual(width * height, max_pixels)

    def test_parse_aspect_ratio(self):
        self.assertAlmostEqual(StreamRuntime._parse_aspect_ratio("16:9"), 16.0 / 9.0)
        self.assertAlmostEqual(StreamRuntime._parse_aspect_ratio("0.75"), 0.75)
        self.assertIsNone(StreamRuntime._parse_aspect_ratio(""))
        self.assertIsNone(StreamRuntime._parse_aspect_ratio("bad"))


if __name__ == "__main__":
    unittest.main()
