"""Simulated Blender recovery budgets; no helper, DCC, or phone is launched."""
from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_stream_latency_parity import progress_status, runtime
from stream.runtime import StreamRuntime


def test_first_negotiation_is_owned_by_helper_until_terminal_status(runtime):
    runtime._ready_state = SimpleNamespace(ready=True)
    runtime._ready_connect_timeout_s = .1
    runtime._pending_recovery_reason = 'ready_connect_timeout'
    for now in (100, 108, 110, 114, 130, 190):
        with patch('stream.runtime.time.monotonic', return_value=now):
            runtime._track_connection_state({'webrtc_connected': False, 'control_connected': False,
                                            'pipeline_state': 'connecting'})
    runtime._request_session_recovery.assert_not_called()
    assert runtime._pending_recovery_reason == ''
    with patch('stream.runtime.time.monotonic', return_value=191):
        runtime._track_connection_state({'webrtc_connected': False, 'control_connected': False,
                                        'pipeline_state': 'connect_failed'})
    runtime._request_session_recovery.assert_called_once_with('helper_connect_failed')


def test_legacy_initial_status_cannot_restart_at_the_first_ice_deadline(runtime):
    runtime._ready_state = SimpleNamespace(ready=True)
    runtime._ready_connecting_since = 100
    runtime._ready_connect_timeout_s = .1
    with patch('stream.runtime.time.monotonic', return_value=114.9):
        runtime._track_connection_state({'webrtc_connected': False, 'control_connected': False})
    runtime._request_session_recovery.assert_not_called()
    with patch('stream.runtime.time.monotonic', return_value=115):
        runtime._track_connection_state({'webrtc_connected': False, 'control_connected': False})
    runtime._request_session_recovery.assert_called_once_with('ready_connect_timeout')


def test_local_start_ack_does_not_reset_three_retry_budget(runtime):
    # Exercise the real owner and worker with inert thread/session doubles.
    runtime._request_session_recovery = StreamRuntime._request_session_recovery.__get__(runtime)
    runtime._ready_state = SimpleNamespace(ready=True)
    runtime.session.stop_session = Mock()
    runtime.session.start_session = Mock(return_value=True)
    thread = Mock()
    thread.is_alive.return_value = False
    with patch('stream.runtime.threading.Thread', return_value=thread):
        now = 100.0
        for delay in (2, 4, 8):
            runtime._ready_state = SimpleNamespace(ready=True)
            with patch('stream.runtime.time.monotonic', return_value=now):
                assert not runtime._request_session_recovery('helper_connect_failed')
            with patch('stream.runtime.time.monotonic', return_value=now + delay - .01):
                assert not runtime._request_session_recovery('helper_connect_failed')
            # New peer activity must postdate the failure, like Blender.
            runtime._last_control_udp_rx_ts = now + delay
            with patch('stream.runtime.time.monotonic', return_value=now + delay):
                assert runtime._request_session_recovery('helper_connect_failed')
                runtime._recovery_worker('helper_connect_failed')
            now += delay + .1
        runtime._ready_state = SimpleNamespace(ready=True)
        with patch('stream.runtime.time.monotonic', return_value=now):
            assert not runtime._request_session_recovery('helper_connect_failed')
        runtime._last_control_udp_rx_ts = now + 100
        with patch('stream.runtime.time.monotonic', return_value=now + 100):
            assert not runtime._request_session_recovery('helper_connect_failed')
    assert thread.start.call_count == 3
    assert runtime.session.start_session.call_count == 3


def test_retry_waits_for_fresh_phone_proof_and_recovers_on_new_ready_edge(runtime):
    runtime._request_session_recovery = StreamRuntime._request_session_recovery.__get__(runtime)
    runtime._ready_state = SimpleNamespace(ready=True)
    thread = Mock()
    thread.is_alive.return_value = False
    with patch('stream.runtime.threading.Thread', return_value=thread):
        with patch('stream.runtime.time.monotonic', return_value=100):
            assert not runtime._request_session_recovery('helper_connect_failed')
        runtime._last_control_udp_rx_ts = 99
        with patch('stream.runtime.time.monotonic', return_value=102):
            assert not runtime._request_session_recovery('helper_connect_failed')
        runtime._ready_state = SimpleNamespace(ready=False)
        with patch('stream.runtime.time.monotonic', return_value=103):
            assert not runtime._request_session_recovery('helper_connect_failed')
        runtime._ready_state = SimpleNamespace(ready=True)
        with patch('stream.runtime.time.monotonic', return_value=104):
            assert runtime._request_session_recovery('helper_connect_failed')
    assert thread.start.call_count == 1


def test_unknown_status_clock_does_not_reset_an_existing_disconnect(runtime):
    runtime._webrtc_connected_once = True
    runtime._webrtc_disconnected_since = 90
    for now in (100, 109.9):
        with patch('stream.runtime.time.monotonic', return_value=now):
            runtime._track_helper_health({})
    assert runtime._webrtc_disconnected_since == 90
    runtime._request_session_recovery.assert_not_called()
    with patch('stream.runtime.time.monotonic', return_value=110):
        runtime._track_helper_health({})
    runtime._request_session_recovery.assert_called_once_with('helper_status_unknown_timeout')
    with patch('stream.runtime.time.monotonic', return_value=110):
        runtime._track_connection_state({})
    runtime._request_session_recovery.assert_called_with('webrtc_disconnected_timeout')


def test_proven_media_health_and_peer_change_reset_retry_budget(runtime):
    runtime._recovery_attempt = 3
    with patch('stream.runtime.time.monotonic', return_value=100):
        runtime._track_connection_state({'webrtc_connected': True, 'control_connected': True})
    assert runtime._recovery_attempt == 3
    runtime._track_media_progress(progress_status(age=0), 100)
    assert runtime._recovery_attempt == 0
    retry = runtime._connection_retry
    for now in (100, 102, 106, 114):
        retry.record_failure(('session', 'old-peer'), now=now)
    assert not retry.allowed(('session', 'old-peer'), ready=True, now=200, peer_activity_age=0)
    assert retry.allowed(('session', 'new-peer'), ready=True, now=200)
    assert retry.failures == 0


def test_signaling_phone_activity_proves_retry_without_helper_or_ready_pulse(runtime):
    runtime.helper_process.poll.return_value = 1
    runtime.session.status.session_id = 'session'
    runtime._ready_state = SimpleNamespace(ready=True)
    runtime._request_session_recovery = StreamRuntime._request_session_recovery.__get__(runtime)
    event_log = Mock()
    broker = SimpleNamespace(_log_signaling_event=event_log)
    runtime.signaling._observe_peer_activity(broker)
    thread = Mock()
    thread.is_alive.return_value = False
    with patch('stream.runtime.threading.Thread', return_value=thread):
        with patch('stream.runtime.time.monotonic', return_value=100):
            assert not runtime._request_session_recovery('helper_process_exit', immediate=True)
        with patch('stream.runtime.time.monotonic', return_value=101):
            broker._log_signaling_event('ready_request_received', 'session')
        with patch('stream.runtime.time.monotonic', return_value=102):
            assert not runtime._request_session_recovery('helper_process_exit', immediate=True)
            broker._log_signaling_event('offer_request_received', 'session')
            assert runtime._request_session_recovery('helper_process_exit', immediate=True)
            runtime._track_helper_health(None)
            runtime._track_connection_state({'webrtc_connected': False, 'pipeline_state': 'connect_failed'})
            assert not runtime._publish_reconnect_request('second-owner')
    assert thread.start.call_count == 1
    assert event_log.call_count == 2
