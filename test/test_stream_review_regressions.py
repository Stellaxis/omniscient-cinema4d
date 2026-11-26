"""The six adversarial review reproductions, using SDK-free doubles."""
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

import test_stream_ar_controls as ar
import test_stream_m5 as recording
from test_stream_latency_parity import progress_status, runtime
from stream.c4d_actions import C4DActions
from stream.runtime import StreamRuntime


def use_real_recovery(runtime):
    runtime._request_session_recovery = StreamRuntime._request_session_recovery.__get__(runtime)
    runtime._ready_state = SimpleNamespace(ready=True)
    runtime.session.stop_session = Mock()
    runtime.session.start_session = Mock(return_value=True)
    thread = Mock()
    thread.is_alive.return_value = False
    return thread


def test_intermittent_missing_status_cannot_extend_disconnect_episode(runtime):
    runtime._webrtc_connected_once = True
    for second in range(120):
        now = 100 + second
        # The 15-second ceiling itself lands on a missing poll.
        status = None if second > 0 and second % 5 == 0 else {
            'webrtc_connected': False, 'control_connected': False,
            'peer_last_seen_ms_ago': 0}
        with patch('stream.runtime.time.monotonic', return_value=now):
            runtime._track_helper_health(status)
            runtime._track_connection_state(status)
        if second == 15:
            runtime._request_session_recovery.assert_called_with('webrtc_disconnected_timeout')
    assert runtime._webrtc_disconnected_since == 100


def test_expired_input_then_stop_flushes_every_transform_frame():
    api = recording.ViewportModeTests._FakeC4D()
    doc = api.documents.GetActiveDocument()
    actions = C4DActions()
    with patch('stream.c4d_actions.c4d', api):
        with patch('stream.c4d_actions.time.monotonic', return_value=100):
            actions.dispatch('camera_record', {'action': 'start'})
            actions.action_queue.drain()
            actions.dispatch('cam_fps', {'move': [1, 0, 0], 'dt': .1})
            actions.dispatch('camera_record', {'action': 'stop'})
            # A queued tick is behind stop; it cannot rescue a cleared take.
            actions.queue_recording_tick()
        doc._current_frame = 40
        with patch('stream.c4d_actions.time.monotonic', return_value=101):
            actions.action_queue.drain()
    cam = doc.SearchObject('OmniscientCamera')
    assert len(cam.tracks) == 6
    for track in cam.tracks.values():
        assert set(range(10, 41)) <= set(track.GetCurve().values)
    assert actions._fps_applied_samples == 0
    assert not actions._timeline_recording


def test_pending_restart_revalidates_new_helper_ice_progress(runtime):
    thread = use_real_recovery(runtime)
    status = {'webrtc_connected': True, 'control_connected': False,
              'control_recovery_attempts': 1, 'control_recovery_max_attempts': 3}
    with patch('stream.runtime.threading.Thread', return_value=thread):
        for now in (100, 118):
            with patch('stream.runtime.time.monotonic', return_value=now):
                runtime._track_connection_state(status)
        assert runtime._pending_recovery_reason == 'control_channel_timeout'
        status['control_recovery_attempts'] = 2
        with patch('stream.runtime.time.monotonic', return_value=119):
            runtime._track_connection_state(status)
        runtime._last_control_udp_rx_ts = 120
        with patch('stream.runtime.time.monotonic', return_value=120):
            assert not runtime._request_session_recovery('control_channel_timeout')
    thread.start.assert_not_called()
    assert runtime._pending_recovery_reason == ''
    assert runtime._connection_retry.failures == 0


def test_healed_media_cancels_pending_starvation_restart(runtime):
    thread = use_real_recovery(runtime)
    runtime.session.viewport_capture.last_fresh_publish_mono = 99
    with patch('stream.runtime.threading.Thread', return_value=thread):
        with patch('stream.runtime.time.monotonic', return_value=100):
            runtime._track_helper_health(progress_status())
        assert runtime._pending_recovery_reason == 'helper_media_starvation'
        with patch('stream.runtime.time.monotonic', return_value=101):
            runtime._track_helper_health(progress_status(age=0, total=11))
            runtime._track_connection_state({'webrtc_connected': True, 'control_connected': True})
        runtime._last_control_udp_rx_ts = 102
        with patch('stream.runtime.time.monotonic', return_value=102):
            if runtime._pending_recovery_reason:
                runtime._request_session_recovery(runtime._pending_recovery_reason)
    thread.start.assert_not_called()
    assert runtime._pending_recovery_reason == ''
    assert runtime._media_recovery_pipeline is None


def test_connected_channels_with_broken_media_cannot_renew_retry_budget(runtime):
    thread = use_real_recovery(runtime)
    with patch('stream.runtime.threading.Thread', return_value=thread):
        for attempt in range(5):
            now = 100 + attempt * 100
            runtime._ready_state = SimpleNamespace(ready=True)
            runtime.session.viewport_capture.last_fresh_publish_mono = now
            status = progress_status(pipeline=attempt + 1)
            status['control_connected'] = True
            with patch('stream.runtime.time.monotonic', return_value=now):
                runtime._track_helper_health(status)
                runtime._track_connection_state(status)
            runtime._last_control_udp_rx_ts = now + 40
            with patch('stream.runtime.time.monotonic', return_value=now + 40):
                if runtime._request_session_recovery('helper_media_starvation'):
                    runtime._recovery_worker('helper_media_starvation')
            with patch('stream.runtime.time.monotonic', return_value=now + 41):
                runtime._track_connection_state({'webrtc_connected': True, 'control_connected': True})
    assert thread.start.call_count == 3
    assert runtime.session.start_session.call_count == 3
    assert runtime._connection_retry.failures == 4


def test_fps_move_and_inverse_look_equal_sequential_packet_application():
    packets = [dict(move=[0, 1, 0], look=[1, 0]),
               dict(move=[0, -1, 0], look=[-1, 0])]
    poses = []
    for drain_each in (True, False):
        actions, cam, api = ar.ARControlCompositionTests().fixture()
        before = ar.Vector(cam.matrix.off)
        with patch('stream.c4d_actions.c4d', api):
            for index, packet in enumerate(packets):
                with patch('stream.c4d_actions.time.monotonic', return_value=100 + index * .1):
                    actions.dispatch('cam_fps', dict(packet, dt=.1, moveSpeed=1,
                        lookSpeed=10, viewportInputMode='joystick'))
                    if drain_each:
                        actions.action_queue.drain()
            with patch('stream.c4d_actions.time.monotonic', return_value=100.2):
                actions.action_queue.drain()
        poses.append(cam.matrix)
        assert (cam.matrix.off - before).GetLength() / 100 == pytest.approx(.09588510772084)
    for attr in ('off', 'v1', 'v2', 'v3'):
        assert (getattr(poses[0], attr) - getattr(poses[1], attr)).GetLength() < 1e-10
