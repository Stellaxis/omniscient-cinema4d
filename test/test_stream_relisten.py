"""Focused receiver relisten parity checks; no DCC or helper is launched."""
from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_stream_latency_parity import runtime
from stream.runtime import StreamRuntime


def ready_poll(instance, value, now, peer=''):
    instance.session.status.session_id = 'session'
    instance.session.status.signaling_url = 'http://receiver'
    raw = {'peer': {'sessionInstanceId': peer}} if peer else {}
    instance.signaling.ready_state = Mock(return_value=SimpleNamespace(ready=value, raw=raw))
    with patch('stream.runtime.time.monotonic', return_value=now):
        instance._poll_ready_state()


def stable_connection(instance, now=90, peer=''):
    with patch('stream.runtime.time.monotonic', return_value=now):
        instance._track_connection_state({'webrtc_connected': True, 'control_connected': True})
    ready_poll(instance, True, now, peer)


def test_connected_pulse_stops_once_and_starts_on_true(runtime):
    runtime._request_session_recovery = StreamRuntime._request_session_recovery.__get__(runtime)
    stable_connection(runtime)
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


import json
import urllib.error
import pytest


@pytest.mark.parametrize('reason', ['ready_false_reconnect_pulse', 'control_recovery_exhausted'])
def test_failed_fast_start_uses_delay_and_three_retry_limit(runtime, reason):
    runtime._request_session_recovery = StreamRuntime._request_session_recovery.__get__(runtime)
    runtime.session.status.session_id = 'session'
    runtime._ready_state = SimpleNamespace(ready=True)
    runtime._control_recovery_exhausted_since = 90
    runtime._recovery_helper_status = {'control_recovery_exhausted': True}
    runtime.session.stop_session = Mock()
    runtime.session.start_session = Mock(return_value=False)
    runtime._poll_ready_state = Mock(side_effect=lambda: setattr(
        runtime, '_ready_state', SimpleNamespace(ready=True)))
    runtime._peer_activity_age_s = Mock(return_value=0)
    thread = Mock()
    thread.is_alive.return_value = False
    now = 100.0
    with patch('stream.runtime.threading.Thread', return_value=thread):
        with patch('stream.runtime.time.monotonic', return_value=now):
            assert runtime._request_session_recovery(reason, immediate=True)
            runtime._recovery_worker(reason)
        for failure in range(1, 4):
            runtime._poll_ready_state()  # Runtime polls fresh readiness before queued retries.
            assert runtime._connection_retry.failures == failure
            deadline = runtime._connection_retry.next_attempt_mono
            with patch('stream.runtime.time.monotonic', return_value=deadline - .01):
                assert not runtime._request_session_recovery(reason, immediate=True)
            with patch('stream.runtime.time.monotonic', return_value=deadline):
                assert runtime._request_session_recovery(reason, immediate=True)
                runtime._recovery_worker(reason)
        runtime._poll_ready_state()
        with patch('stream.runtime.time.monotonic', return_value=1000):
            assert not runtime._request_session_recovery(reason, immediate=True)
            assert not runtime._request_session_recovery(reason)
    assert runtime._connection_retry.failures == 4
    assert runtime._connection_retry.waiting_reason == 'retry_limit_reconnect_phone'
    assert runtime.session.start_session.call_count == 4  # Initial + three retries.


def test_flapping_and_pulse_during_recovery_do_not_start_second_worker(runtime):
    runtime._request_session_recovery = StreamRuntime._request_session_recovery.__get__(runtime)
    stable_connection(runtime)
    thread = Mock()
    thread.is_alive.return_value = False
    with patch('stream.runtime.threading.Thread', return_value=thread):
        for i, value in enumerate((False, True, False, True, False, True)):
            ready_poll(runtime, value, 100 + i * .3)
    thread.start.assert_called_once()
    runtime._recovery_in_progress = True
    for i, value in enumerate((False, True, False)):
        ready_poll(runtime, value, 103 + i * .3)
    thread.start.assert_called_once()


@pytest.mark.parametrize('payload', [{}, {'ready': None}, {'ready': 'false'}, [], 'unknown'])
def test_unknown_ready_payload_is_ignored(runtime, payload):
    runtime._webrtc_connected_once = True
    runtime._ready_state = SimpleNamespace(ready=True)
    runtime.session.status.session_id = 'session'
    runtime.session.status.signaling_url = 'http://receiver'
    response = Mock()
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    response.read.return_value = json.dumps(payload).encode()
    with patch('stream.signaling_server.urllib.request.urlopen', return_value=response):
        with patch('stream.runtime.time.monotonic', return_value=100):
            runtime._poll_ready_state()
    assert runtime._ready_state.ready is True
    runtime._request_session_recovery.assert_not_called()


def test_http_ready_error_is_ignored(runtime):
    runtime._webrtc_connected_once = True
    runtime._ready_state = SimpleNamespace(ready=True)
    runtime.session.status.session_id = 'session'
    runtime.session.status.signaling_url = 'http://receiver'
    with patch('stream.signaling_server.urllib.request.urlopen', side_effect=urllib.error.HTTPError(
            'http://receiver', 503, 'unavailable', {}, None)):
        with patch('stream.runtime.time.monotonic', return_value=100):
            runtime._poll_ready_state()
    assert runtime._ready_state.ready is True
    runtime._request_session_recovery.assert_not_called()


def test_slow_status_keeps_ready_poll_deadlines(runtime):
    runtime._webrtc_connected_once = True
    runtime.session.status.session_id = 'session'
    runtime.session.status.signaling_url = 'http://receiver'
    clock = [100.0]
    polls = []
    def ready(*args, **kwargs):
        polls.append(clock[0])
        clock[0] += kwargs['timeout_s']  # Slow/erroring ready request too.
        return None
    def status(*, timeout_s):
        assert timeout_s <= .15 + 1e-9
        clock[0] += timeout_s
        return None
    def wait(delay):
        clock[0] += delay
        if len(polls) >= 5:
            runtime._poll_stop.set()
    runtime.signaling.ready_state = Mock(side_effect=ready)
    runtime.session.poll_helper_status = Mock(side_effect=status)
    for name in ('_update_remote_paused_state', '_sync_effective_pause_transition',
                 '_track_helper_health', '_track_connection_state', '_publish_latency_report',
                 '_queue_periodic_timeline_snapshot', '_monitor_capture_tick_stall',
                 '_recover_stale_main_thread_event', '_emit_status_logs'):
        setattr(runtime, name, Mock())
    with patch('stream.runtime.time.monotonic', side_effect=lambda: clock[0]):
        with patch.object(runtime._poll_stop, 'wait', side_effect=wait):
            runtime._poll_loop()
    assert len(polls) == 5
    assert all(b - a <= .5 for a, b in zip(polls, polls[1:]))


def test_pulse_during_another_recovery_does_not_start_worker(runtime):
    runtime._request_session_recovery = StreamRuntime._request_session_recovery.__get__(runtime)
    stable_connection(runtime)
    runtime._recovery_in_progress = True
    runtime._last_recovery_reason = 'helper_process_exit'
    with patch('stream.runtime.threading.Thread') as thread:
        ready_poll(runtime, False, 100)
        ready_poll(runtime, True, 100.3)
    thread.assert_not_called()
    assert runtime._last_recovery_reason == 'helper_process_exit'


@pytest.mark.parametrize('restart', ['bench_helper_restart', 'helper_process_exit',
                                   'helper_status_unknown_timeout'])
def test_restart_new_connection_and_late_false_do_not_restart(runtime, restart):
    stable_connection(runtime)
    with patch('stream.runtime.time.monotonic', return_value=100):
        if restart == 'bench_helper_restart':
            # The physical bench bypasses the runtime worker and session manager.
            with patch.object(runtime.helper_control, 'send_command'):
                runtime.helper_control.stop()
                runtime.helper_control.start(runtime.session.config)
            runtime._track_connection_state({'webrtc_connected': True, 'control_connected': True})
        else:
            runtime.session.stop_session = Mock()
            runtime.session.start_session = Mock(return_value=True)
            runtime._recovery_worker(restart)
        assert runtime._resume_reconnect_until_mono == 106
    ready_poll(runtime, True, 100.1)  # A cached true before new connection cannot arm it.
    with patch('stream.runtime.time.monotonic', return_value=100.5):
        runtime._track_connection_state({'webrtc_connected': True, 'control_connected': True})
    ready_poll(runtime, True, 101)
    runtime._connection_retry.record_failure(('session', ''), now=102)
    runtime._pending_recovery_reason = 'ready_false_reconnect_pulse'
    ready_poll(runtime, False, 104)  # Receiver detects the dead previous peer late.
    with patch('stream.runtime.time.monotonic', return_value=104):
        assert not StreamRuntime._request_session_recovery(runtime, 'ready_false_reconnect_pulse')
    ready_poll(runtime, True, 104.3)
    assert runtime._connection_retry.failures == 1
    assert not runtime._connection_retry.saw_not_ready
    ready_poll(runtime, False, 106)  # Guard expiry alone cannot reuse its cached true.
    runtime._request_session_recovery.assert_not_called()
    assert runtime._webrtc_connected_once
    assert not runtime._ready_since_helper_start


def test_genuine_relisten_after_restart_guard_stops_and_restarts_once(runtime):
    runtime._request_session_recovery = StreamRuntime._request_session_recovery.__get__(runtime)
    runtime.session.stop_session = Mock()
    runtime.session.start_session = Mock(return_value=True)
    with patch('stream.runtime.time.monotonic', return_value=100):
        runtime._recovery_worker('helper_process_exit')
    stable_connection(runtime, 107, 'current')
    runtime.session.stop_session.reset_mock()
    runtime.session.start_session.reset_mock()
    thread = Mock()
    thread.is_alive.return_value = False
    with patch('stream.runtime.threading.Thread', return_value=thread):
        ready_poll(runtime, False, 120, 'current')
        ready_poll(runtime, False, 120.3, 'current')
        thread.start.assert_called_once()
        def receiver_edge(_delay):
            runtime.session.stop_session.assert_called_once()
            runtime.session.start_session.assert_not_called()
            ready_poll(runtime, True, 121, 'current')
            return False
        with patch('stream.runtime.time.monotonic', return_value=120.6):
            with patch.object(runtime._poll_stop, 'wait', side_effect=receiver_edge):
                runtime._recovery_worker('ready_false_reconnect_pulse')
    runtime.session.stop_session.assert_called_once()
    runtime.session.start_session.assert_called_once()


def test_old_session_false_after_pulse_restart_cannot_restart_current_session(runtime):
    runtime._request_session_recovery = StreamRuntime._request_session_recovery.__get__(runtime)
    stable_connection(runtime, peer='old')
    runtime.session.stop_session = Mock()
    runtime.session.start_session = Mock(return_value=True)
    thread = Mock()
    thread.is_alive.return_value = False
    with patch('stream.runtime.threading.Thread', return_value=thread):
        ready_poll(runtime, False, 100, 'old')
        ready_poll(runtime, True, 100.3, 'current')
        with patch('stream.runtime.time.monotonic', return_value=100.6):
            runtime._recovery_worker('ready_false_reconnect_pulse')
        stable_connection(runtime, 101, 'current')
        ready_poll(runtime, False, 104, 'old')
        assert runtime._ready_state.ready is True
        stable_connection(runtime, 108, 'current')
        ready_poll(runtime, False, 110, 'old')  # Explicit old identity, even after six seconds.
        assert runtime._ready_state.ready is True
    thread.start.assert_called_once()
    runtime.session.stop_session.assert_called_once()
    runtime.session.start_session.assert_called_once()
    assert runtime._last_peer_session_instance == 'current'
