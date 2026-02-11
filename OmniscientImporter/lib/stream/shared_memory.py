"""Shared-memory ring writer compatible with omniscient-helper's consumer protocol."""

from __future__ import annotations

import mmap
import os
import struct
import threading
from dataclasses import dataclass
from typing import Optional, Union


SHM_MAGIC = b"OMNI"
PROTOCOL_VERSION = 1

HEADER_SIZE = 64
SLOT_SIZE = 8 * 1024 * 1024
NUM_SLOTS = 4
TOTAL_SIZE = HEADER_SIZE + (SLOT_SIZE * NUM_SLOTS)
SLOT_PAYLOAD_OFFSET = 64
SLOT_PAYLOAD_CAPACITY = SLOT_SIZE - SLOT_PAYLOAD_OFFSET

STATE_EMPTY = 0
STATE_WRITING = 1
STATE_READY = 2
STATE_READING = 3


@dataclass
class SharedMemoryStats:
    frames_written: int = 0
    frames_dropped_busy: int = 0
    frames_overwritten_ready: int = 0
    write_errors: int = 0


class SharedMemoryWriter:
    """Single-producer shared-memory writer for helper frame ingestion."""

    def __init__(self, path: str):
        self.path = str(path).strip()
        self._fd: Optional[int] = None
        self._mmap: Optional[mmap.mmap] = None
        self._lock = threading.RLock()
        self._stats = SharedMemoryStats()

    @property
    def stats(self) -> SharedMemoryStats:
        return self._stats

    def is_open(self) -> bool:
        return self._mmap is not None

    def open(self) -> bool:
        with self._lock:
            if self._mmap is not None:
                return True
            if not self.path:
                self._stats.write_errors += 1
                return False

            fd: Optional[int] = None
            mm: Optional[mmap.mmap] = None
            try:
                parent = os.path.dirname(self.path)
                if parent:
                    os.makedirs(parent, exist_ok=True)

                fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o666)
                os.ftruncate(fd, TOTAL_SIZE)
                mm = mmap.mmap(fd, TOTAL_SIZE, access=mmap.ACCESS_WRITE)
            except OSError:
                self._stats.write_errors += 1
                if mm is not None:
                    try:
                        mm.close()
                    except Exception:
                        pass
                if fd is not None:
                    try:
                        os.close(fd)
                    except Exception:
                        pass
                return False

            self._fd = fd
            self._mmap = mm
            self._initialize_header()
            return True

    def close(self) -> None:
        with self._lock:
            mm = self._mmap
            fd = self._fd
            self._mmap = None
            self._fd = None

            if mm is not None:
                try:
                    mm.close()
                except Exception:
                    pass
            if fd is not None:
                try:
                    os.close(fd)
                except Exception:
                    pass

    def _initialize_header(self) -> None:
        mm = self._mmap
        if mm is None:
            return

        mm[:] = b"\x00" * TOTAL_SIZE
        mm[0:4] = SHM_MAGIC
        mm[4] = PROTOCOL_VERSION
        mm[5] = NUM_SLOTS
        self._write_u64(8, 0)   # write_idx
        self._write_u64(16, 0)  # read_idx

        for slot_idx in range(NUM_SLOTS):
            slot_base = HEADER_SIZE + (slot_idx * SLOT_SIZE)
            mm[slot_base] = STATE_EMPTY

    def _read_u64(self, offset: int) -> int:
        mm = self._mmap
        if mm is None:
            return 0
        return struct.unpack_from("<Q", mm, offset)[0]

    def _write_u64(self, offset: int, value: int) -> None:
        mm = self._mmap
        if mm is None:
            return
        struct.pack_into("<Q", mm, offset, int(value))

    def write_frame(
        self,
        *,
        frame_id: int,
        width: int,
        height: int,
        metadata_json: Union[bytes, bytearray, memoryview],
        color_rgba: Union[bytes, bytearray, memoryview],
        depth_f32: Optional[Union[bytes, bytearray, memoryview]] = None,
    ) -> bool:
        with self._lock:
            if self._mmap is None and not self.open():
                return False
            mm = self._mmap
            if mm is None:
                self._stats.write_errors += 1
                return False

            meta_len = len(metadata_json)
            color_len = len(color_rgba)
            depth_len = 0 if depth_f32 is None else len(depth_f32)
            payload_len = meta_len + color_len + depth_len
            if payload_len > SLOT_PAYLOAD_CAPACITY:
                self._stats.write_errors += 1
                return False

            write_idx = self._read_u64(8)
            slot_idx = int(write_idx % NUM_SLOTS)
            slot_base = HEADER_SIZE + (slot_idx * SLOT_SIZE)
            state = int(mm[slot_base])

            # Never overwrite a slot that the helper is currently touching.
            if state in (STATE_WRITING, STATE_READING):
                self._stats.frames_dropped_busy += 1
                return False
            if state == STATE_READY:
                # Freshness-first: replace stale unread data when the ring is full.
                self._stats.frames_overwritten_ready += 1

            mm[slot_base] = STATE_WRITING

            struct.pack_into("<Q", mm, slot_base + 8, int(frame_id))
            struct.pack_into("<I", mm, slot_base + 16, meta_len)
            struct.pack_into("<I", mm, slot_base + 20, color_len)
            struct.pack_into("<I", mm, slot_base + 24, depth_len)
            struct.pack_into("<I", mm, slot_base + 28, int(width))
            struct.pack_into("<I", mm, slot_base + 32, int(height))

            payload_base = slot_base + SLOT_PAYLOAD_OFFSET
            meta_end = payload_base + meta_len
            color_end = meta_end + color_len

            mm[payload_base:meta_end] = metadata_json
            mm[meta_end:color_end] = color_rgba
            if depth_len > 0 and depth_f32 is not None:
                mm[color_end:color_end + depth_len] = depth_f32

            mm[slot_base] = STATE_READY
            self._write_u64(8, write_idx + 1)
            self._stats.frames_written += 1
            return True
