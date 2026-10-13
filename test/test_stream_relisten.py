"""Focused receiver relisten parity checks; no DCC or helper is launched."""
from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_stream_latency_parity import runtime
from stream.runtime import StreamRuntime


def ready_poll(instance, value, now):
    instance.session.status.session_id = 'session'
    instance.session.status.signaling_url = 'http://receiver'
    instance.signaling.ready_state = Mock(return_value=SimpleNamespace(ready=value, raw={}))
    with patch('stream.runtime.time.monotonic', return_value=now):
        instance._poll_ready_state()


def test_connected_pulse_stops_once_and_starts_on_true(runtime):
    runtime._request_session_recovery = StreamRuntime._request_session_recovery.__get__(runtime)
    runtime._webrtc_connected_once = True
    runtime._ready_state = SimpleNamespace(ready=True)
    runtime.session.stop_session = Mock()
    runtime.session.start_session = Mock(return_value=True)
    thread = Mock()
    thread.is_alive.return_value = True
    with patch('stream.runtime.threading.Thread', return_value=thread):
        ready_poll(runtime, False, 100)
        ready_poll(runtime, False, 100.3)
        assert thread.start.call_count == 1
        # Run the worker synchronously; its first wait observes the true edge.
        def receiver_edge(_delay):
            runtime.session.stop_session.assert_called_once()
            runtime.session.start_session.assert_not_called()
            ready_poll(runtime, True, 100.9)
            return False
        with patch.object(runtime._poll_stop, 'wait', side_effect=receiver_edge):
            with patch('stream.runtime.time.monotonic', return_value=100.6):
                # First worker poll still observes false, then wait delivers true.
                runtime._last_ready_poll_ts = 100.6
                runtime._recovery_worker('ready_false_reconnect_pulse')
        ready_poll(runtime, True, 101)
    runtime.session.stop_session.assert_called_once()
    runtime.session.start_session.assert_called_once()
    assert thread.start.call_count == 1


def test_exhaustion_restarts_at_three_seconds_and_cancels_if_recovered(runtime):
    runtime._request_session_recovery = StreamRuntime._request_session_recovery.__get__(runtime)
    runtime._ready_state = SimpleNamespace(ready=True)
    runtime._webrtc_connected_once = True
    runtime.session.stop_session = Mock()
    runtime.session.start_session = Mock(return_value=True)
    status = dict(webrtc_connected=True, control_connected=False,
                  control_recovery_exhausted=True)
    thread = Mock()
    thread.is_alive.return_value = False
    with patch('stream.runtime.threading.Thread', return_value=thread):
        for now in (100, 102.99):
            with patch('stream.runtime.time.monotonic', return_value=now):
                runtime._track_connection_state(status)
        thread.start.assert_not_called()
        with patch('stream.runtime.time.monotonic', return_value=103):
            runtime._track_connection_state(status)
            runtime._recovery_worker('control_recovery_exhausted')
        thread.start.assert_called_once()
        runtime.session.stop_session.assert_called_once()
        runtime.session.start_session.assert_called_once()
        for now, current in ((110, status), (112, dict(status, control_connected=True,
                                                     control_recovery_exhausted=False)),
                             (113, dict(status, control_recovery_exhausted=False))):
            with patch('stream.runtime.time.monotonic', return_value=now):
                runtime._track_connection_state(current)
        assert thread.start.call_count == 1


def test_steady_ready_true_does_nothing(runtime):
    runtime._webrtc_connected_once = True
    runtime._ready_state = SimpleNamespace(ready=True)
    for now in (100, 100.3, 100.6):
        ready_poll(runtime, True, now)
    runtime._request_session_recovery.assert_not_called()


def test_ready_false_before_first_connection_keeps_initial_negotiation(runtime):
    runtime._ready_state = SimpleNamespace(ready=True)
    runtime.session.status.last_helper_status = {'pipeline_state': 'connecting'}
    for now in (100, 101, 110):
        ready_poll(runtime, False, now)
    runtime._request_session_recovery.assert_not_called()
    assert runtime._ready_not_ready_since == 100
