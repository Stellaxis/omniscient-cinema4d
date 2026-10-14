"""Real UDP workers survive a runtime stop/start; no host/helper is launched."""
import socket
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

from test_stream_latency_parity import StreamRuntime
from stream.models import SessionPhase


def test_control_udp_survives_stop_start(monkeypatch):
    runtime = StreamRuntime()
    received = threading.Event()
    runtime.control_udp_port = 0  # Let the OS reserve a real loopback port.
    runtime.session.start_session = Mock(side_effect=lambda **kw: (
        setattr(runtime.session.status, 'phase', SessionPhase.RUNNING) or True))
    runtime.session.stop_session = Mock(side_effect=lambda: (
        setattr(runtime.session.status, 'phase', SessionPhase.IDLE) or True))
    runtime.session.handle_control_message = Mock(side_effect=lambda payload: received.set())
    runtime.actions.ensure_scene_camera_exists = Mock(return_value=True)
    runtime.actions.suppress_viewport_overlays = Mock()
    runtime.actions.restore_viewport_overlays = Mock()
    runtime._post_main_thread_event = Mock()
    # Keep real worker creation and stop-event loops; stub SDK and helper HTTP work.
    runtime._should_pump_capture = Mock(return_value=False)
    runtime.helper_process.poll = Mock(return_value=None)
    runtime.auto_open_qr = False
    runtime._poll_ready_state = Mock()
    runtime.session.poll_helper_status = Mock(return_value=None)
    monkeypatch.setattr('stream.runtime.create_pairing_info', lambda **kw: SimpleNamespace(
        pairing_url='http://receiver/pair', qr_svg_path=None, session_id=kw['session_id']))
    start_thread = threading.Thread.start
    def checked_start(worker):
        assert not runtime._poll_stop.is_set(), worker.name
        start_thread(worker)
    monkeypatch.setattr(threading.Thread, 'start', checked_start)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
            for cycle in range(2):
                assert runtime.start_stream(signaling_url='http://127.0.0.1:1', session_id='test')
                assert runtime._udp_thread.is_alive()
                assert runtime._poll_thread.is_alive()
                assert runtime._capture_thread.is_alive()
                received.clear()
                sender.sendto(b'{"type":"ping"}', runtime._udp_socket.getsockname())
                assert received.wait(2), 'UDP dispatcher did not receive after start'
                # Thread-safe counter follows the dispatcher; wait for its iteration to finish.
                deadline = threading.Event()
                until = time.monotonic() + 2
                while runtime.diagnostics.get_counter('control_messages_received') < cycle + 1 and time.monotonic() < until:
                    deadline.wait(.001)
                assert runtime.diagnostics.get_counter('control_messages_received') == cycle + 1
                workers = (runtime._udp_thread, runtime._poll_thread, runtime._capture_thread)
                assert runtime.stop_stream()
                assert runtime._poll_stop.is_set()
                assert all(not worker.is_alive() for worker in workers)
    finally:
        runtime.stop_stream()
        runtime.helper_control.close()
