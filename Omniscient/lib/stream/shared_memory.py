"""Shared-memory ring writer compatible with omniscient-helper's consumer protocol.

Includes cross-process atomic slot transitions (macOS OSAtomic/memory barriers),
event-driven SHM wake signaling (Unix datagram socket on POSIX, Win32 Event on
Windows matching omniscient-helper 0.2.3+), and Windows-safe file cleanup.
"""

from __future__ import annotations

import ctypes
import hashlib
import logging
import mmap
import os
import socket
import struct
import sys
import threading
import time
from dataclasses import dataclass
from typing import Optional, Union


logger = logging.getLogger(__name__)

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

_SHM_WAKE_UNIX_MAX_BYTES = 100
_WIN_EVENT_MODIFY_STATE = 0x0002
_WIN_WAKE_OPEN_RETRY_INTERVAL_S = 1.0
_FILE_BACKED_SHM_UNLINK_RETRY_DELAYS_S = (0.02, 0.05, 0.10, 0.20)
_ASCII_LOWER_TRANS = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def default_shm_path(platform_name: Optional[str] = None) -> str:
    plat = (sys.platform if platform_name is None else str(platform_name)).strip().lower()
    if plat.startswith("win"):
        return "C:/Users/Public/omniscient_viewport.shm"
    return "/tmp/omniscient_viewport.shm"


def compute_shm_wake_target(shm_name: str, platform_name: Optional[str] = None) -> str:
    """Compute the cross-platform SHM wake target matching the Rust helper contract."""
    plat = (sys.platform if platform_name is None else str(platform_name)).strip().lower()
    shm_text = str(shm_name)
    if plat.startswith("win"):
        # ASCII-only case folding matches Rust `str::to_ascii_lowercase()` for non-ASCII paths.
        normalized = shm_text.replace("\\", "/").translate(_ASCII_LOWER_TRANS)
        digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]
        return "Local\\OmniscientShmWake_{0}".format(digest)
    candidate = "{0}.wake".format(shm_text)
    if len(candidate.encode("utf-8")) <= _SHM_WAKE_UNIX_MAX_BYTES:
        return candidate
    digest = hashlib.sha256(shm_text.encode("utf-8")).hexdigest()[:16]
    return "/tmp/omni-wake-{0}.sock".format(digest)


def remove_file_backed_shared_memory(path: str, *, platform_name: Optional[str] = None) -> bool:
    """Remove a file-backed shared memory file, retrying briefly on Windows."""
    plat = (sys.platform if platform_name is None else str(platform_name)).strip().lower()
    is_win = plat.startswith("win")
    last_error: Optional[OSError] = None
    for attempt, delay_s in enumerate((0.0,) + _FILE_BACKED_SHM_UNLINK_RETRY_DELAYS_S):
        if delay_s > 0.0:
            time.sleep(delay_s)
        try:
            os.unlink(path)
            return True
        except FileNotFoundError:
            return True
        except OSError as exc:
            last_error = exc
            if not is_win:
                break
            if attempt >= len(_FILE_BACKED_SHM_UNLINK_RETRY_DELAYS_S):
                break
    if last_error is not None:
        logger.warning("Failed to remove shared memory file '%s': %s", path, last_error)
    return False


def _load_libc():
    if sys.platform.startswith("win"):
        return None
    try:
        if sys.platform == "darwin":
            return ctypes.CDLL("libc.dylib", use_errno=True)
        return ctypes.CDLL("libc.so.6", use_errno=True)
    except OSError:
        return None


class _ShmAtomics:
    """Cross-process atomic primitives for the shared-memory ring buffer.

    Slot state occupies byte 0 of each 64-byte-aligned slot header, with bytes
    [1..4] reserved zero padding so both producer and Rust consumer can operate
    on the same 32-bit word without mixed-size atomic hazards.
    """

    def __init__(self, libc_handle):
        self._cas32 = None
        self._barrier = None
        if libc_handle is not None:
            cas32 = getattr(libc_handle, "OSAtomicCompareAndSwap32Barrier", None)
            barrier = getattr(libc_handle, "OSMemoryBarrier", None)
            if cas32 is not None:
                cas32.argtypes = [ctypes.c_int32, ctypes.c_int32, ctypes.POINTER(ctypes.c_int32)]
                cas32.restype = ctypes.c_bool
                self._cas32 = cas32
            if barrier is not None:
                barrier.argtypes = []
                barrier.restype = None
                self._barrier = barrier

    @property
    def supports_atomic_cas(self) -> bool:
        return self._cas32 is not None

    def memory_barrier(self) -> None:
        if self._barrier is not None:
            self._barrier()

    def load_u32_acquire(self, mm, offset: int) -> int:
        view = ctypes.c_uint32.from_buffer(mm, offset)
        try:
            value = int(view.value)
        finally:
            del view
        if self._barrier is not None:
            self._barrier()
        return value

    def cas_u32(self, mm, offset: int, expected: int, desired: int) -> bool:
        if self._cas32 is None:
            return False
        view = ctypes.c_int32.from_buffer(mm, offset)
        try:
            return bool(self._cas32(int(expected), int(desired), ctypes.byref(view)))
        finally:
            del view

    def store_u32_release(self, mm, offset: int, value: int) -> None:
        if self._barrier is not None:
            self._barrier()
        view = ctypes.c_uint32.from_buffer(mm, offset)
        try:
            view.value = int(value)
        finally:
            del view
        if self._barrier is not None:
            self._barrier()

    def store_u64_release(self, mm, offset: int, value: int) -> None:
        if self._barrier is not None:
            self._barrier()
        view = ctypes.c_uint64.from_buffer(mm, offset)
        try:
            view.value = int(value)
        finally:
            del view
        if self._barrier is not None:
            self._barrier()


_shm_atomics = _ShmAtomics(_load_libc())


@dataclass
class SharedMemoryStats:
    frames_written: int = 0
    frames_dropped_busy: int = 0
    frames_overwritten_ready: int = 0
    write_errors: int = 0
    wake_signals_sent: int = 0


class SharedMemoryWriter:
    """Single-producer shared-memory writer for helper frame ingestion."""

    def __init__(self, path: str):
        raw = str(path or "").strip()
        if sys.platform.startswith("win") and raw.startswith("/") and len(raw) > 2 and raw[2] == ":":
            raw = raw[1:]
        self.path = raw
        self._fd: Optional[int] = None
        self._mmap: Optional[mmap.mmap] = None
        self._lock = threading.RLock()
        self._stats = SharedMemoryStats()
        self._wake_target: str = compute_shm_wake_target(self.path) if self.path else ""
        self._wake_sock: Optional[socket.socket] = None
        self._wake_win_handle = None
        self._wake_win_last_open_attempt_mono: float = 0.0
        self._wake_kernel32 = None

    @property
    def stats(self) -> SharedMemoryStats:
        return self._stats

    @property
    def wake_target(self) -> str:
        return self._wake_target

    def is_open(self) -> bool:
        return self._mmap is not None

    def open(self) -> bool:
        with self._lock:
            if self._mmap is not None:
                return True
            if not self.path:
                self._stats.write_errors += 1
                return False

            self._wake_target = compute_shm_wake_target(self.path)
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
            wake_sock = self._wake_sock
            self._wake_sock = None
            if wake_sock is not None:
                try:
                    wake_sock.close()
                except Exception:
                    pass
            self._close_win_wake_handle()
            self._wake_win_last_open_attempt_mono = 0.0
            self._wake_kernel32 = None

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

    def cleanup(self) -> bool:
        self.close()
        if not self.path:
            return True
        return remove_file_backed_shared_memory(self.path)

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

        zero_slot_header = bytes(SLOT_PAYLOAD_OFFSET)
        for slot_idx in range(NUM_SLOTS):
            slot_base = HEADER_SIZE + (slot_idx * SLOT_SIZE)
            mm[slot_base:slot_base + SLOT_PAYLOAD_OFFSET] = zero_slot_header
        _shm_atomics.memory_barrier()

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

    def _claim_slot_for_write(self, mm: mmap.mmap, slot_base: int) -> bool:
        """Atomically claim a ring slot for producer writes.

        Never overwrites STATE_READING or STATE_WRITING. On macOS, uses a
        32-bit atomic CAS to safely reclaim unread STATE_READY slots without
        racing the Rust helper's READY -> READING transition.
        """
        if _shm_atomics.supports_atomic_cas:
            for _ in range(2):
                if _shm_atomics.cas_u32(mm, slot_base, STATE_EMPTY, STATE_WRITING):
                    return True
                state = _shm_atomics.load_u32_acquire(mm, slot_base) & 0xFF
                if state == STATE_READY:
                    if _shm_atomics.cas_u32(mm, slot_base, STATE_READY, STATE_WRITING):
                        self._stats.frames_overwritten_ready += 1
                        return True
                    continue
                if state == STATE_EMPTY:
                    continue
                self._stats.frames_dropped_busy += 1
                return False
            self._stats.frames_dropped_busy += 1
            return False

        state = _shm_atomics.load_u32_acquire(mm, slot_base) & 0xFF
        if state in (STATE_WRITING, STATE_READING):
            self._stats.frames_dropped_busy += 1
            return False
        if state == STATE_READY:
            if sys.platform.startswith("win"):
                # Without a cross-process CAS primitive on Windows, never race
                # the Rust helper's READY -> READING transition.
                self._stats.frames_dropped_busy += 1
                return False
            self._stats.frames_overwritten_ready += 1
        _shm_atomics.store_u32_release(mm, slot_base, STATE_WRITING)
        return True

    def _get_win_kernel32(self):
        if self._wake_kernel32 is not None:
            return self._wake_kernel32
        kernel32 = None
        win_dll_ctor = getattr(ctypes, "WinDLL", None)
        if callable(win_dll_ctor):
            try:
                kernel32 = win_dll_ctor("kernel32", use_last_error=True)
            except Exception:
                kernel32 = None
        if kernel32 is None:
            windll = getattr(ctypes, "windll", None)
            kernel32 = getattr(windll, "kernel32", None) if windll is not None else None
        if kernel32 is None:
            return None
        try:
            open_event = getattr(kernel32, "OpenEventW", None)
            if open_event is not None and hasattr(open_event, "restype"):
                open_event.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p]
                open_event.restype = ctypes.c_void_p
            set_event = getattr(kernel32, "SetEvent", None)
            if set_event is not None and hasattr(set_event, "restype"):
                set_event.argtypes = [ctypes.c_void_p]
                set_event.restype = ctypes.c_int
            close_handle = getattr(kernel32, "CloseHandle", None)
            if close_handle is not None and hasattr(close_handle, "restype"):
                close_handle.argtypes = [ctypes.c_void_p]
                close_handle.restype = ctypes.c_int
        except Exception:
            pass
        self._wake_kernel32 = kernel32
        return kernel32

    def _close_win_wake_handle(self) -> None:
        handle = self._wake_win_handle
        self._wake_win_handle = None
        if not handle:
            return
        kernel32 = self._wake_kernel32
        if kernel32 is None:
            windll = getattr(ctypes, "windll", None)
            kernel32 = getattr(windll, "kernel32", None) if windll is not None else None
        if kernel32 is not None:
            try:
                kernel32.CloseHandle(handle)
            except Exception:
                pass

    def _signal_wake_unix(self) -> None:
        if not self._wake_target:
            return
        sock = self._wake_sock
        if sock is None:
            try:
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
                sock.setblocking(False)
                self._wake_sock = sock
            except OSError:
                return
        try:
            sock.sendto(b"\x01", self._wake_target)
            self._stats.wake_signals_sent += 1
        except (BlockingIOError, FileNotFoundError, ConnectionRefusedError, OSError):
            pass

    def _signal_wake_windows(self) -> None:
        if not self._wake_target:
            return
        kernel32 = self._get_win_kernel32()
        if kernel32 is None:
            return
        handle = self._wake_win_handle
        if not handle:
            now = time.monotonic()
            if (
                self._wake_win_last_open_attempt_mono > 0.0
                and (now - self._wake_win_last_open_attempt_mono) < _WIN_WAKE_OPEN_RETRY_INTERVAL_S
            ):
                return
            self._wake_win_last_open_attempt_mono = now
            try:
                handle = kernel32.OpenEventW(_WIN_EVENT_MODIFY_STATE, False, self._wake_target)
            except Exception:
                return
            if not handle:
                return
            self._wake_win_handle = handle
        try:
            ok = kernel32.SetEvent(handle)
            if ok:
                self._stats.wake_signals_sent += 1
            else:
                self._close_win_wake_handle()
        except Exception:
            pass

    def _signal_wake(self) -> None:
        if sys.platform.startswith("win"):
            self._signal_wake_windows()
            return
        self._signal_wake_unix()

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

            if not self._claim_slot_for_write(mm, slot_base):
                return False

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

            # Release-order slot readiness before publishing the new write_idx.
            _shm_atomics.store_u32_release(mm, slot_base, STATE_READY)
            _shm_atomics.store_u64_release(mm, 8, write_idx + 1)
            self._stats.frames_written += 1
            self._signal_wake()
            return True
