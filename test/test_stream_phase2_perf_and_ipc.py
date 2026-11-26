"""Phase 2 & 4 tests: SHM wake, atomics, TCP control transport, phase-lock, and final_bgra."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Omniscient/lib"))

from stream.helper_control_client import HelperControlClient
from stream.helper_process import HelperProcess, HelperProcessConfig, find_free_loopback_port
from stream.native_boundary import NATIVE_CAPTURE_FLAG_FINAL_BGRA
from stream.phase_lock import CapturePhaseLock, camera_phase_lock_enabled
from stream.shared_memory import (
    HEADER_SIZE,
    SLOT_PAYLOAD_OFFSET,
    STATE_READY,
    SharedMemoryWriter,
    compute_shm_wake_target,
    default_shm_path,
)
from stream.viewport_capture import ViewportCapture


def test_compute_shm_wake_target_cross_platform():
    assert compute_shm_wake_target("/tmp/omniscient_viewport.shm", "darwin") == "/tmp/omniscient_viewport.shm.wake"
    long_path = "/tmp/" + ("a" * 110) + ".shm"
    expected_unix = "/tmp/omni-wake-" + hashlib.sha256(long_path.encode("utf-8")).hexdigest()[:16] + ".sock"
    assert compute_shm_wake_target(long_path, "darwin") == expected_unix

    win_path = r"C:\Users\Public\Omniscient_Viewport.shm"
    # ASCII-only lowercase + backslash normalization matches Rust helper `48a3d08`.
    expected_win = "Local\\OmniscientShmWake_" + hashlib.sha256(
        "c:/users/public/omniscient_viewport.shm".encode("utf-8")
    ).hexdigest()[:16]
    assert compute_shm_wake_target(win_path, "win32") == expected_win

    # Non-ASCII uppercase stays intact under ASCII-only case folding (L/V/E fold, É/È do not).
    non_ascii = r"C:\Users\ÉLÈVE\Omni.SHM"
    expected_non_ascii = "Local\\OmniscientShmWake_" + hashlib.sha256(
        "c:/users/ÉlÈve/omni.shm".encode("utf-8")
    ).hexdigest()[:16]
    assert compute_shm_wake_target(non_ascii, "win32") == expected_non_ascii
    assert default_shm_path("win32") == "C:/Users/Public/omniscient_viewport.shm"
    assert default_shm_path("darwin") == "/tmp/omniscient_viewport.shm"


@pytest.mark.skipif(sys.platform.startswith("win"), reason="AF_UNIX datagram test is POSIX-only")
def test_shm_writer_signals_unix_datagram_wake():
    with tempfile.TemporaryDirectory(prefix="omnwake_") as tmpdir:
        shm_path = os.path.join(tmpdir, "v.shm")
        wake_path = compute_shm_wake_target(shm_path, "darwin")
        assert len(wake_path.encode("utf-8")) <= 100

        receiver = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        receiver.bind(wake_path)
        receiver.settimeout(1.0)
        writer = SharedMemoryWriter(shm_path)
        try:
            assert writer.open()
            ok = writer.write_frame(
                frame_id=7,
                width=2,
                height=2,
                metadata_json=b'{"frame_id":7}',
                color_rgba=bytes(16),
            )
            assert ok
            data, _ = receiver.recvfrom(16)
            assert data == b"\x01"
            assert writer.stats.frames_written == 1
            assert writer.stats.wake_signals_sent == 1
            assert writer._mmap[HEADER_SIZE] == STATE_READY
            assert struct.unpack_from("<Q", writer._mmap, 8)[0] == 1
            assert struct.unpack_from("<Q", writer._mmap, HEADER_SIZE + 8)[0] == 7
        finally:
            writer.cleanup()
            receiver.close()


def test_shm_writer_signals_windows_event_when_mocked():
    writer = SharedMemoryWriter("C:/Users/Public/omniscient_viewport.shm")
    writer._wake_target = compute_shm_wake_target(writer.path, "win32")
    kernel32 = SimpleNamespace(
        OpenEventW=Mock(return_value=12345),
        SetEvent=Mock(return_value=1),
        CloseHandle=Mock(return_value=1),
    )
    writer._wake_kernel32 = kernel32
    with patch("stream.shared_memory.sys.platform", "win32"):
        writer._signal_wake()
        writer._signal_wake()
        assert kernel32.OpenEventW.call_count == 1
        assert kernel32.SetEvent.call_count == 2
        assert writer.stats.wake_signals_sent == 2
        writer.close()
        kernel32.CloseHandle.assert_called_once_with(12345)


def test_helper_control_client_and_process_tcp_loopback():
    port = find_free_loopback_port(0)
    assert port > 0
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", port))
    server.listen(2)
    server.settimeout(2.0)

    def serve():
        try:
            conn, _ = server.accept()
            with conn:
                conn.settimeout(2.0)
                hdr = conn.recv(4)
                length = struct.unpack(">I", hdr)[0]
                req = json.loads(conn.recv(length).decode("utf-8"))
                assert req["type"] == "ping"
                body = json.dumps({"type": "pong", "success": True}).encode("utf-8")
                conn.sendall(struct.pack(">I", len(body)) + body)
        except OSError:
            pass

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        cfg = HelperProcessConfig(
            executable_path="omniscient-helper.exe",
            control_transport="tcp",
            control_host="127.0.0.1",
            control_port=port,
        )
        cmd = cfg.build_command()
        assert "--control-transport" in cmd
        assert cmd[cmd.index("--control-transport") + 1] == "tcp"
        assert cmd[cmd.index("--control-port") + 1] == str(port)

        client = HelperControlClient(
            control_transport="tcp",
            control_host="127.0.0.1",
            control_port=port,
            connect_timeout_s=2.0,
        )
        assert client.connect(timeout_s=2.0)
        assert client.ping(timeout_s=2.0)
        client.close()
    finally:
        server.close()
        thread.join(timeout=1.0)


def test_phase_lock_slews_toward_pose_arrival_and_respects_disable(monkeypatch):
    monkeypatch.setenv("OMNI_CAMERA_PHASE_LOCK", "1")
    assert camera_phase_lock_enabled()
    lock = CapturePhaseLock()
    interval = 1.0 / 30.0
    now = 100.0
    deadline = 100.0
    # Pose arrived 23ms before deadline (i.e. 10.3ms after prior frame) -> wraps positive, slews +3ms.
    adjusted = lock.adjust_next_deadline(
        now=now,
        current_deadline=deadline,
        next_deadline=deadline + interval,
        interval=interval,
        latest_pose_recv_mono=99.977,
    )
    step = adjusted - (deadline + interval)
    assert 0.0 < step <= 0.0030001

    # Duplicate pose timestamp does not slew again.
    same = lock.adjust_next_deadline(
        now=now + interval,
        current_deadline=deadline + interval,
        next_deadline=deadline + 2 * interval,
        interval=interval,
        latest_pose_recv_mono=99.977,
    )
    assert same == pytest.approx(deadline + 2 * interval)

    monkeypatch.setenv("OMNI_CAMERA_PHASE_LOCK", "0")
    assert not camera_phase_lock_enabled()
    disabled = lock.adjust_next_deadline(
        now=now + 2 * interval,
        current_deadline=deadline + 2 * interval,
        next_deadline=deadline + 3 * interval,
        interval=interval,
        latest_pose_recv_mono=now + 2 * interval - 0.01,
    )
    assert disabled == pytest.approx(deadline + 3 * interval)


def test_viewport_capture_final_bgra_skips_vertical_flip_and_sets_pixel_layout(monkeypatch):
    monkeypatch.setenv("OMNISCIENT_C4D_FINAL_BGRA", "1")
    cap = ViewportCapture(shared_memory_path="/tmp/test_bgra.shm")
    cap._native_boundary = SimpleNamespace(
        is_enabled=lambda: True,
        supports_final_bgra=lambda: True,
        last_capture_rc=lambda: 0,
        last_error=lambda: None,
        last_capture_acquisition=None,
        last_capture_pose=None,
        last_capture_source="fresh",
        last_capture_render_epoch_ns=0,
        reset_capture_cache=lambda: True,
    )
    captured_flags = []
    # Top row red in BGRA (B=0, G=0, R=255, A=255), bottom row blue in BGRA (B=255, G=0, R=0, A=255).
    bgra_top_down = bytes([0, 0, 255, 255, 0, 0, 255, 255, 255, 0, 0, 255, 255, 0, 0, 255])

    def fake_call(w, h, flags):
        captured_flags.append(flags)
        return bgra_top_down

    cap._call_native_capture = fake_call
    frame = cap._capture_frame_native_cached_only(2, 2)
    assert frame is not None
    assert captured_flags and (captured_flags[0] & NATIVE_CAPTURE_FLAG_FINAL_BGRA)
    # Zero vertical flip: bytes remain top-down BGRA verbatim.
    assert frame.rgba_bytes == bgra_top_down
    assert frame.metadata["pixelLayout"] == {
        "version": 1,
        "format": "bgra8",
        "orientation": "top_down",
    }
