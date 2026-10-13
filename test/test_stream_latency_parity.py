"""SDK-free regressions for recovery, control ordering and image freshness."""
import copy
import json
from pathlib import Path
import socket
import struct
import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'Omniscient/lib'))
from stream.c4d_actions import ActionResult, C4DActions
from stream.helper_control_client import HelperControlClient
from stream.models import SessionPhase
from stream.native_boundary import NativeCaptureBoundary
from stream.runtime import StreamRuntime
from stream.viewport_capture import ViewportCapture, ViewportFrame


def reply(kind):
    body = json.dumps({'type': kind, 'success': True, 'status': {'webrtc_connected': True}}).encode()
    return struct.pack('>I', len(body)) + body


@pytest.mark.parametrize('split', [2, 12])
def test_status_timeout_retains_partial_reply_and_one_pending_request(split):
    client = HelperControlClient()
    client._socket, peer = socket.socketpair()
    try:
        peer.sendall(reply('status')[:split])
        assert client.status(timeout_s=.001) is None
        assert client.is_connected()
        assert client._recv_buffer == reply('status')[:split]
        first_request = peer.recv(65536)
        assert b'status' in first_request
        assert client.status(timeout_s=.001) is None
        peer.sendall(reply('status')[split:])
        assert client.status(timeout_s=.01).msg_type == 'status'
        peer.settimeout(.001)
        with pytest.raises(socket.timeout):
            peer.recv(1)  # No repeated status requests accumulated.
    finally:
        client.close()
        peer.close()


def test_late_status_cannot_acknowledge_stop_and_eof_closes():
    client = HelperControlClient()
    client._socket, peer = socket.socketpair()
    try:
        assert client.status(timeout_s=.001) is None
        peer.recv(65536)
        peer.sendall(reply('status') + reply('stop'))
        assert client.stop(timeout_s=.01).msg_type == 'stop'
        assert b'stop' in peer.recv(65536)
        peer.close()
        assert client.status(timeout_s=.01) is None
        assert not client.is_connected()
        assert not client._recv_buffer and client._pending_response is None
    finally:
        client.close()
        peer.close()


def test_response_type_mismatch_closes_connection():
    client = HelperControlClient()
    client._socket, peer = socket.socketpair()
    try:
        peer.sendall(reply('stop'))
        assert client.status(timeout_s=.01) is None
        assert not client.is_connected()
    finally:
        client.close()
        peer.close()


@pytest.fixture
def runtime():
    instance = StreamRuntime()
    instance._desired_running = True
    instance.session.status.phase = SessionPhase.RUNNING
    instance.helper_process.poll = Mock(return_value=None)
    instance._request_session_recovery = Mock(return_value=True)
    instance._post_main_thread_event = Mock()
    yield instance
    instance._desired_running = False
    instance.helper_control.close()


def test_no_valid_status_recovers_only_after_ten_second_grace(runtime):
    with patch('stream.runtime.time.monotonic', return_value=100):
        runtime._track_helper_health(None)
    with patch('stream.runtime.time.monotonic', return_value=109.9):
        runtime._track_helper_health(None)
    runtime._request_session_recovery.assert_not_called()
    with patch('stream.runtime.time.monotonic', return_value=110):
        runtime._track_helper_health(None)
    runtime._request_session_recovery.assert_called_once_with('helper_status_unknown_timeout')
    runtime._remote_paused = True
    runtime._update_remote_paused_state(None)
    assert runtime._remote_paused


@pytest.mark.parametrize('barrier', ['viewport_mode', 'camera_record'])
@pytest.mark.parametrize('key', ['cam_motion', 'cam_fps', 'focal_length', 'timeline_seek'])
def test_continuous_slots_do_not_cross_barriers_or_change_record_flags_early(key, barrier):
    actions = C4DActions()
    actions._active_doc = Mock(return_value=None)
    seen = []
    apply = lambda payload: seen.append((payload['v'], actions._timeline_recording)) or ActionResult(True)
    actions._submit_coalesced_action(key, {'v': 'A'}, apply)
    if barrier == 'viewport_mode':
        actions._handle_viewport_mode = lambda payload: actions.action_queue.submit(
            lambda: seen.append(('barrier', False)) or ActionResult(True)) or ActionResult(True)
    actions.dispatch(barrier, {'action': 'start', 'mode': 'camera'})
    assert not actions._timeline_recording
    actions._submit_coalesced_action(key, {'v': 'B'}, apply)
    actions.action_queue.drain()
    if barrier == 'camera_record':
        assert seen == [('A', False), ('B', True)]
    else:
        assert seen == [('A', False), ('barrier', False), ('B', False)]


def test_recording_live_and_focal_backlogs_are_bounded_latest_slots():
    actions = C4DActions()
    actions._timeline_recording = actions._timeline_playing = True
    with patch('stream.c4d_actions.time.monotonic', return_value=100):
        for seq in range(1, 1001):
            actions.dispatch('cam_motion', {'originId': 1, 'motionSeq': seq, 'deltaTranslation': [1, 0, 0]})
            actions.dispatch('cam_fps', {'move': [seq, 0, 0]})
            actions.dispatch('focal_length', {'mm': seq})
    assert actions.action_queue.size() == 3
    assert actions._coalesced_payloads['cam_fps']['move'][0] == 1000
    assert actions._coalesced_payloads['focal_length']['mm'] == 1000
    assert actions._coalesced_payloads['cam_motion']['deltaTranslation'] == [180, 0, 0]


def test_ar_origin_and_release_watermarks_reject_delayed_mirrors():
    actions = C4DActions()
    event = 2**53 + 10
    for origin, seq in [(1, 10), (2, 11), (1, 10)]:
        actions.dispatch('cam_motion', {'originId': origin, 'motionSeq': seq, 'controlEventId': event})
    assert actions._cam_motion_rx_origin_id == 2
    assert actions._cam_motion_last_rx_seq == 11
    assert actions._coalesced_payloads['cam_motion']['originId'] == 2
    actions.dispatch('timeline', {'action': 'release_live_camera', 'controlEventId': event + 1})
    actions.dispatch('cam_motion', {'originId': 2, 'motionSeq': 12, 'controlEventId': str(event)})
    assert 'cam_motion' not in actions._coalesced_payloads
    actions.dispatch('cam_motion', {'originId': 2, 'motionSeq': 12, 'controlEventId': str(event + 2)})
    assert actions._cam_motion_last_rx_seq == 12


def test_live_control_expires_after_stall_and_generation_clear_invalidates_sealed_slots():
    actions = C4DActions()
    apply = Mock(return_value=ActionResult(True))
    with patch('stream.c4d_actions.time.monotonic', return_value=100):
        actions._submit_coalesced_action('cam_fps', {}, apply)
    with patch('stream.c4d_actions.time.monotonic', return_value=101):
        actions.action_queue.drain()
    apply.assert_not_called()
    actions._submit_coalesced_action('focal_length', {}, apply)
    actions.dispatch('config', {})  # Seal the slot before clearing the generation.
    actions.clear_live_control_buffers()
    newer = Mock(return_value=ActionResult(True))
    actions._submit_coalesced_action('focal_length', {'mm': 50}, newer)
    actions.action_queue.drain()
    apply.assert_not_called()
    newer.assert_called_once_with({'mm': 50})


def test_udp_dispatch_rejects_old_peer_session_and_local_generation(runtime):
    runtime.session.status.session_id = 'current-session'
    runtime._last_peer_session_instance = 'current-peer'
    runtime._dispatch_current_action = Mock()
    for extra in ({'sessionInstanceId': 'old-peer'}, {'sessionId': 'old-session'},
                  {'__control_generation': runtime._control_generation - 1}):
        runtime._dispatch_action(dict(type='cam_fps', **extra))
    runtime._recovery_in_progress = True
    runtime._dispatch_action({'type': 'cam_fps'})
    runtime._dispatch_current_action.assert_not_called()
    runtime._recovery_in_progress = False
    runtime._dispatch_action({'type': 'cam_fps', 'sessionInstanceId': 'current-peer'})
    runtime._dispatch_current_action.assert_called_once()


def test_recovery_discards_old_work_and_releases_live_camera_on_main_thread(runtime):
    old = Mock(return_value=ActionResult(True))
    actions = runtime.actions
    actions._restore_camera_anim_override = Mock()
    actions._reset_camera_input_state = Mock()
    actions._active_doc = Mock(return_value=None)
    actions._submit_coalesced_action('focal_length', {}, old)
    actions.action_queue.submit(old)
    runtime._webrtc_connected_once = True
    runtime.session.stop_session = Mock(return_value=True)
    runtime.session.start_session = Mock(return_value=True)
    runtime._recovery_worker('test')
    actions.action_queue.drain()
    old.assert_not_called()
    actions._restore_camera_anim_override.assert_called_once()
    actions._reset_camera_input_state.assert_called_once()
    assert runtime._control_generation == 1
    assert not runtime._webrtc_connected_once


def acquired(capture, width=2, height=2):
    metadata = {'frame_id': 7, 'width': width, 'height': height, 'captureTimeNs': 123,
                'captureMode': 'camera', 'framingMode': 'fit', 'presentationGeneration': 3,
                'contentRect': [0, 0, width, height], 'projectionMatrix': list(range(16)),
                'controlEventId': 42}
    capture._last_color_source = 'render_document'
    return capture._cache_acquired_frame(ViewportFrame(7, width, height, b'rgba' * width * height,
                                                      None, metadata, 123))


def test_reuse_preserves_acquisition_snapshot_and_never_reads_current_document():
    capture = ViewportCapture()
    original = acquired(capture)
    snapshot = copy.deepcopy(original.metadata)
    capture._build_frame_metadata = Mock(side_effect=AssertionError('current document sampled'))
    repeated = capture._build_reused_frame(c4d_module=None, doc=object(), width=2, height=2, reason='test')
    assert repeated.capture_time_ns == original.capture_time_ns == 123
    assert repeated.metadata['sourceRenderId'] == original.metadata['sourceRenderId']
    assert repeated.metadata['projectionMatrix'] == snapshot['projectionMatrix']
    assert repeated.metadata['presentationGeneration'] == 3
    assert repeated.rgba_bytes == original.rgba_bytes
    assert repeated.metadata['colorFrameReused'] and not repeated.metadata['freshCapture']
    assert 'controlEventId' not in repeated.metadata
    assert original.metadata == snapshot


def test_stop_start_discards_cached_image_and_requires_new_generation_draw():
    capture = ViewportCapture()
    capture._shm_writer = Mock(open=Mock(return_value=True))
    capture._native_boundary = Mock(last_capture_acquisition=None)
    assert capture.start()
    acquired(capture)
    generation = capture._stream_generation
    capture.stop()
    assert capture.start()
    assert capture._stream_generation > generation
    assert capture._build_reused_frame(c4d_module=None, doc=None, width=2, height=2, reason='test') is None
    cutoff = capture._generation_started_epoch_ns
    capture._native_boundary.last_capture_acquisition = {'id': 1, 'captureTimeNs': cutoff + 1}
    capture._captured_pose = {'identity': [1, 2, 3], 'renderEpochNs': cutoff - 1}
    assert capture._native_repeat_or_obsolete(None, 2, 2) == (True, None)
    capture._captured_pose['renderEpochNs'] = cutoff + 1
    assert capture._native_repeat_or_obsolete(None, 2, 2) == (False, None)


def test_scene_switch_invalidates_cache_before_native_read_or_fallback():
    capture = ViewportCapture()
    acquired(capture)
    previous, current = object(), object()
    capture._capture_document = previous
    capture._native_boundary = Mock(last_capture_acquisition=None, last_capture_rc=Mock(return_value=-11))
    def no_native(*_args):
        assert capture._last_good_frame is None
        return None
    capture._capture_rgba_native = no_native
    capture._capture_rgba_bitmap = Mock(return_value=None)
    api = SimpleNamespace(documents=SimpleNamespace(GetActiveDocument=lambda: current))
    with patch.dict(sys.modules, c4d=api):
        assert capture._capture_frame() is None
    capture._native_boundary.reset_capture_cache.assert_called_once()


def test_worker_document_change_on_not_ready_cannot_reuse_previous_scene():
    capture = ViewportCapture()
    acquired(capture)
    capture._native_document_identity = 1
    capture._native_boundary = SimpleNamespace(capture_rgba=lambda *_args, **_kw: None,
        last_capture_pose=None, last_capture_document_identity=2, reset_capture_cache=Mock())
    assert capture._call_native_capture(2, 2, 0) is None
    assert capture._last_good_frame is None
    assert capture._native_document_identity == 2


def test_native_repeated_render_and_publish_do_not_advance_fresh_progress():
    capture = ViewportCapture()
    original = acquired(capture)
    original.metadata.update(nativeAcquisitionId=10, nativeRenderEpochNs=100)
    capture._last_good_frame = copy.deepcopy(original)
    capture._native_boundary = SimpleNamespace(last_capture_acquisition={'id': 11, 'captureTimeNs': 124})
    capture._captured_pose = {'identity': [1, 2, 3], 'renderEpochNs': 100}
    handled, repeated = capture._native_repeat_or_obsolete(None, 2, 2)
    assert handled and repeated.metadata['colorFrameReused']
    assert repeated.metadata['sourceRenderId'] == original.metadata['sourceRenderId']
    capture._running = True
    capture._auto_downscale = False
    capture._shm_writer = Mock(write_frame=Mock(return_value=True))
    capture._capture_frame = Mock(return_value=repeated)
    assert capture.capture_tick(force=True)
    assert capture.last_fresh_publish_mono == 0
    capture._capture_frame = Mock(return_value=original)
    with patch('stream.viewport_capture.time.monotonic', return_value=100):
        assert capture.capture_tick(force=True)
    assert capture.last_fresh_publish_mono == 100


def test_presentation_contract_uses_render_projection_without_control_telemetry():
    capture = ViewportCapture()
    projection = [2., 0., 0., 0., 0., 3., 0., 0., 0., 0., -1., -1., 0., 0., -.2, 0.]
    capture._last_color_source = 'native'
    capture._captured_pose = {'mode': 'camera', 'viewMatrix': list(range(16))}
    capture._native_boundary = SimpleNamespace(last_capture_acquisition={'projectionMatrix': projection})
    build = lambda: capture._build_frame_metadata(c4d_module=None, doc=None, frame_id=7,
                                                   width=1280, height=720, capture_time_ns=123)
    metadata = build()
    assert metadata['captureMode'] == 'camera' and metadata['framingMode'] == 'fit'
    assert metadata['contentRect'] == [0, 0, 1280, 720]
    assert type(metadata['presentationGeneration']) is int
    assert metadata['projectionMatrix'] == projection and metadata['projectionAvailable']
    assert metadata['viewMatrix'] == list(range(16))
    assert 'controlEventId' not in metadata
    generation = metadata['presentationGeneration']
    assert build()['presentationGeneration'] == generation
    capture.set_presentation_framing({'camera': 'fill'})
    assert build()['framingMode'] == 'fill'
    assert build()['presentationGeneration'] > generation
    capture._captured_pose['mode'] = 'viewport'
    metadata = build()
    assert metadata['framingMode'] == 'fill' and metadata['presentationGeneration'] > generation


def test_native_presentation_abi_keeps_acquisition_identity_on_cached_copy():
    boundary = NativeCaptureBoundary(enabled=False)
    boundary._enabled = True
    boundary._capture_fn = Mock()
    boundary.is_available = Mock(return_value=True)
    def capture(_w, _h, _stride, _buffer, _size, _flags, matrices, identity, projection, acquisition):
        identity[:] = [1, 2, 3, 123, 1]
        matrices[:] = list(range(32))
        projection[:] = list(range(16)) + [.2, 2000.]
        acquisition[:] = [9, 120, 2, 1]
        return 0
    boundary._capture_presentation_fn = capture
    assert boundary.capture_rgba(2, 2) is not None
    assert boundary.last_capture_acquisition == {'id': 9, 'captureTimeNs': 120, 'projectionMatrix': list(range(16)), 'near': .2, 'far': 2000.}
    assert boundary.last_capture_pose['mode'] == 'camera'
    assert boundary.last_capture_source == 'cached'


def test_webrtc_grace_peer_progress_and_absolute_ceiling(runtime):
    runtime._webrtc_connected_once = True
    runtime._webrtc_disconnected_since = 100
    for now, peer_age in [(105.9, 7000), (106, 0), (114.9, 0)]:
        with patch('stream.runtime.time.monotonic', return_value=now):
            runtime._track_connection_state({'webrtc_connected': False, 'peer_last_seen_ms_ago': peer_age})
    runtime._request_session_recovery.assert_not_called()
    with patch('stream.runtime.time.monotonic', return_value=115):
        runtime._track_connection_state({'webrtc_connected': False, 'peer_last_seen_ms_ago': 0})
    runtime._request_session_recovery.assert_called_once_with('webrtc_disconnected_timeout')


def test_control_repair_progress_grace_has_sixty_second_ceiling(runtime):
    runtime._control_disconnected_since = 100
    for now, attempts in [(100, 1), (117, 2), (134, 3), (151, 4), (159, 4)]:
        with patch('stream.runtime.time.monotonic', return_value=now):
            runtime._track_connection_state({'webrtc_connected': True, 'control_connected': False,
                'control_recovery_attempts': attempts, 'control_recovery_max_attempts': 10})
    runtime._request_session_recovery.assert_not_called()
    with patch('stream.runtime.time.monotonic', return_value=160):
        runtime._track_connection_state({'webrtc_connected': True, 'control_connected': False,
            'control_recovery_attempts': 5, 'control_recovery_max_attempts': 10})
    runtime._request_session_recovery.assert_called_once_with('control_channel_timeout')


def test_control_repair_without_new_progress_expires_after_eighteen_seconds(runtime):
    runtime._control_disconnected_since = 100
    status = {'webrtc_connected': True, 'control_connected': False,
              'control_recovery_attempts': 1, 'control_recovery_max_attempts': 3}
    with patch('stream.runtime.time.monotonic', return_value=100):
        runtime._track_connection_state(status)
    with patch('stream.runtime.time.monotonic', return_value=117.9):
        runtime._track_connection_state(status)
    runtime._request_session_recovery.assert_not_called()
    with patch('stream.runtime.time.monotonic', return_value=118):
        runtime._track_connection_state(status)
    runtime._request_session_recovery.assert_called_once_with('control_channel_timeout')


def test_initial_negotiation_outlives_helper_ice_restart_and_one_owner(runtime):
    runtime._ready_state = SimpleNamespace(ready=True)
    runtime._ready_connecting_since = 100
    runtime._ready_connect_timeout_s = 1  # Even overrides cannot preempt helper ICE.
    with patch('stream.runtime.time.monotonic', return_value=109.9):
        runtime._track_connection_state({'webrtc_connected': False, 'control_connected': False})
    runtime._request_session_recovery.assert_not_called()
    runtime._recovery_in_progress = True
    with patch('stream.runtime.time.monotonic', return_value=200):
        runtime._track_connection_state({'webrtc_connected': False, 'control_connected': False})
        assert not runtime._publish_reconnect_request('test')
    runtime._request_session_recovery.assert_not_called()


def progress_status(pipeline=1, age=6000, paused=False, total=10):
    return {'pipelineId': pipeline, 'webrtc_connected': True, 'mediaProgress': {
        'schema': 1, 'paused': paused, 'ingestFramesTotal': total, 'encodedFramesTotal': total,
        'sentFramesTotal': total, 'lastIngestAgeMs': age, 'lastEncodeAgeMs': age, 'lastSendAgeMs': age}}


def test_media_starvation_restarts_once_per_pipeline_only_with_fresh_producer(runtime):
    runtime.session.viewport_capture.last_fresh_publish_mono = 99
    runtime._track_media_progress(progress_status(), 100)
    runtime._track_media_progress(progress_status(), 101)
    runtime._request_session_recovery.assert_called_once_with('helper_media_starvation')
    runtime._track_media_progress(progress_status(pipeline=2, total=0, age=0), 102)
    runtime.session.viewport_capture.last_fresh_publish_mono = 108
    runtime._track_media_progress(progress_status(pipeline=2, total=1), 109)
    assert runtime._request_session_recovery.call_count == 2


def test_media_progress_missing_paused_producer_stall_and_regressed_totals_do_not_restart(runtime):
    runtime._track_media_progress({'webrtc_connected': True}, 100)
    runtime.session.viewport_capture.last_fresh_publish_mono = 99
    runtime._track_media_progress(progress_status(paused=True), 100)
    runtime._track_media_progress(dict(progress_status(), pipeline_state='connecting'), 100)
    runtime._track_media_progress(progress_status(age=5000), 100)
    runtime.session.viewport_capture.last_fresh_publish_mono = 90
    runtime._track_media_progress(progress_status(), 100)
    runtime.session.viewport_capture.last_fresh_publish_mono = 99
    runtime._track_media_progress(progress_status(total=1), 100)  # Same pipeline cannot reset counters.
    runtime._recovery_in_progress = True
    runtime._track_media_progress(progress_status(pipeline=2), 100)
    runtime._request_session_recovery.assert_not_called()
