"""Candidate 31: gated early redraw and opt-in host/native checkpoints."""
import json
import os
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from test_stream_control_trace import NativeCaptureBoundary, StreamRuntime, ViewportCapture, TRACE
import test_stream_ar_controls as ar_controls


@pytest.mark.parametrize('enabled,recording,playing,ar_active,expected', [
    (False, False, False, False, 0), (True, False, False, False, 2),
    (True, True, False, False, 0), (True, False, True, False, 0),
    (True, True, True, False, 0), (True, False, False, True, 0)])
def test_early_joystick_wake_and_redraw_throttle(enabled, recording, playing, ar_active, expected):
    with patch.dict(os.environ, {'OMNISCIENT_C4D_EARLY_JOYSTICK_REDRAW': '1' if enabled else '0'}):
        runtime = StreamRuntime()
    actions, cam, api = ar_controls.ARControlCompositionTests().fixture()
    try:
        runtime.actions = actions
        actions._timeline_recording = recording
        actions._timeline_playing = playing
        actions._ar_active_until = 10 if ar_active else 0
        actions._eventadd_redraw_enabled = True
        # A faster investigative redraw override cannot bypass stream cadence.
        actions._min_redraw_interval_s = 0
        actions._last_redraw_ts = 0
        actions._record_live_playback_frame = Mock()
        actions._tick_camera_recording = Mock()
        runtime._post_main_thread_event = Mock()
        runtime._should_pump_capture = Mock(return_value=True)
        runtime._use_worker_native_capture = Mock(return_value=False)
        runtime._refresh_status_ui = Mock()
        runtime.session.capture_tick = Mock()
        order = []
        original_set = cam.SetMg
        cam.SetMg = lambda mg: (order.append('apply'), original_set(mg))[-1]
        actions._record_live_playback_frame.side_effect = lambda *args: order.append('record')
        api.EventAdd.side_effect = lambda *args: order.append('redraw')
        for now in (1, 1.01, 1.02, 1.04):
            with patch('stream.c4d_actions.c4d', api), patch('stream.c4d_actions.time.monotonic', return_value=now):
                runtime._dispatch_action({'type': 'cam_fps', 'move': [1, 0, 0],
                                          'look': [0, 0], 'dt': .01, 'viewportInputMode': 'joystick'})
                runtime.on_main_thread_event()
        assert runtime._post_main_thread_event.call_count == (4 if enabled else 0)
        assert api.EventAdd.call_count == expected
        api.DrawViews.assert_not_called()
        runtime.session.capture_tick.assert_not_called()
        assert order.count('apply') == order.count('record') == 4
        assert [item for item in order if item != 'redraw'] == ['apply', 'record'] * 4
        if expected:
            assert order[:3] == ['apply', 'record', 'redraw']
    finally:
        runtime.shutdown()


def test_recording_playback_keeps_packet_order_within_one_fps_slot():
    actions, cam, api = ar_controls.ARControlCompositionTests().fixture()
    actions._timeline_recording = actions._timeline_playing = True
    seen = []
    actions._record_live_playback_frame = lambda doc, camera, payload: seen.append(payload['controlEventId'])
    with patch('stream.c4d_actions.c4d', api):
        for event_id in (1, 2, 3):
            actions.dispatch('cam_fps', {'controlEventId': event_id, 'move': [1, 0, 0], 'look': [0, 0]})
        actions.action_queue.drain()
    assert seen == [1, 2, 3]


@pytest.mark.parametrize('source', [0, 1, 2, 3])
def test_native_diagnostics_are_per_call_and_off_uses_legacy(source):
    boundary = NativeCaptureBoundary(enabled=False)
    boundary._enabled = True
    boundary._capture_fn = Mock(return_value=0)
    boundary._refresh_plugin_registration_if_needed = Mock()
    boundary._read_lifecycle_state = Mock()
    boundary._capture_pose_fn = Mock(return_value=0)
    def capture(*args):
        args[-1][0], args[-1][1] = source, 1234
        return 0
    boundary._capture_diagnostics_fn = Mock(side_effect=capture)
    assert boundary.capture_rgba(2, 2) == bytes(16)
    boundary._capture_diagnostics_fn.assert_not_called()
    boundary._pose_telemetry_enabled = True
    assert boundary.capture_rgba(2, 2) == bytes(16)
    assert boundary.last_capture_source == ['unknown', 'fresh', 'cached', 'cached_then_fresh'][source]
    assert boundary.last_capture_render_epoch_ns == 1234
    boundary._capture_diagnostics_fn.return_value = -1
    boundary._capture_diagnostics_fn.side_effect = None
    assert boundary.capture_rgba(2, 2) is None
    assert boundary.last_capture_source == 'unknown'
    assert boundary.last_capture_render_epoch_ns == 0


@pytest.mark.parametrize('worker', [False, True])
def test_written_frame_checkpoints_bounded_and_gated(worker):
    capture = ViewportCapture()
    capture._running = True
    capture._native_boundary = Mock()
    capture._native_capture_disabled = capture._renderdocument_fallback = False
    frame = SimpleNamespace(frame_id=7, width=capture._width, height=capture._height,
        rgba_bytes=b'rgba', depth_bytes=None, metadata={'frameId': 7, 'controlEventId': 42,
            'nativeCaptureSource': 'cached', 'nativeCaptureRenderEpochNs': 123})
    capture._capture_frame = capture._capture_frame_native_cached_only = Mock(return_value=frame)
    capture._shm_writer.write_frame = Mock(return_value=True)
    capture._maybe_auto_downscale = Mock()
    capture._maybe_log_capture_heartbeat = Mock()
    tick = capture.capture_tick_native_cached_only if worker else capture.capture_tick
    capture.record_host_checkpoint('hostReceive', 42, 10)
    assert not capture._host_checkpoints
    assert tick(force=True)
    assert 'hostCaptureStartEpochNs' not in frame.metadata
    capture.set_latency_telemetry_enabled(True)
    for event_id in range(1, 150):
        capture.record_host_checkpoint('hostReceive', event_id, 10)
    assert len(capture._host_checkpoints) == 128
    capture.record_host_checkpoint('apply', 42, 20)
    assert tick(force=True)
    written = json.loads(capture._shm_writer.write_frame.call_args.kwargs['metadata_json'])
    assert written['hostCaptureStartEpochNs'] <= written['hostCaptureReturnEpochNs'] <= written['hostPublishEpochNs']
    assert written['hostCheckpoints'][-1] == {'frameId': 7, 'stage': 'apply', 'controlEventId': 42, 'epochNs': 20}
    assert capture._host_frame_checkpoints[-1]['hostPublishCompleteEpochNs'] >= written['hostPublishEpochNs']
    assert tick(force=True)
    assert json.loads(capture._shm_writer.write_frame.call_args.kwargs['metadata_json'])['hostFrameCheckpoints'][-1]['frameId'] == 7
    capture._shm_writer.write_frame.return_value = False
    count = len(capture._host_frame_checkpoints)
    assert not tick(force=True)
    assert len(capture._host_frame_checkpoints) == count
    capture.set_latency_telemetry_enabled(False)
    assert not capture._host_frame_checkpoints and not capture._host_checkpoints


def test_draw_stages_follow_apply_and_sync_draw_without_async_completion():
    actions, cam, api = ar_controls.ARControlCompositionTests().fixture()
    actions.set_latency_telemetry_enabled(True)
    actions._eventadd_redraw_enabled = True
    actions._min_redraw_interval_s = 0
    events = []
    actions._emit_state = lambda kind, payload: events.append((kind, payload))
    with patch('stream.c4d_actions.c4d', api):
        actions._emit_control_trace_applied(dict(TRACE, clientSendEpochNs=101,
            __omniscient_recv_epoch_ns=202), camera=cam)
        actions._request_redraw()
        assert actions.flush_redraw()
        stages = [row['stage'] for kind, row in events if kind == 'host_checkpoint']
        assert stages == ['apply', 'drawRequest']
        actions._request_redraw()
        assert actions.flush_redraw(capture_due=True)
    stages = [row['stage'] for kind, row in events if kind == 'host_checkpoint']
    assert stages == ['apply', 'drawRequest', 'drawRequest', 'drawComplete']
    times = [row['epochNs'] for kind, row in events if kind == 'host_checkpoint']
    assert times == sorted(times)
