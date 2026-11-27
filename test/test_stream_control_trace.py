"""Pure-Python contracts for opt-in C4D exact-frame latency checkpoints."""
from pathlib import Path
import struct
import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'Omniscient/lib'))
from stream.c4d_actions import C4DActions
from stream.control_trace import matrix_matches, positive_uint64
from stream.native_boundary import NativeCaptureBoundary
from stream.runtime import StreamRuntime
from stream.state_publisher import StatePublisher
from stream.viewport_capture import ViewportCapture

MATRIX = [1., 0., 0., 0., 0., 1., 0., 0., 0., 0., 1., 0., 120000.123456789, 1.3, -6., 1.]
TRACE = {'controlEventId': 42, 'controlClientSendEpochNs': 101,
         'controlVirtualCameraRecvEpochNs': 202, 'controlVirtualCameraApplyEpochNs': 303}


def pose():
    return {'identity': [1, 2, 3], 'mode': 'camera', 'cameraMatrix': list(MATRIX),
            'viewMatrix': list(MATRIX), 'renderEpochNs': 404}


def capture_with_trace():
    capture = ViewportCapture()
    capture._native_boundary = Mock()
    capture.set_latency_telemetry_enabled(True)
    capture._native_boundary.snapshot_camera_pose.return_value = pose()
    capture.update_control_trace(TRACE, expires_after_s=5)
    capture._captured_pose = pose()
    capture._last_color_source = 'native'
    return capture


def metadata(capture):
    return capture._build_frame_metadata(c4d_module=None, doc=None, frame_id=7,
        width=1280, height=720, capture_time_ns=505)


def test_exact_matrix_accepts_fp64_and_canonical_fp32_within_tolerance():
    assert matrix_matches(MATRIX, MATRIX)
    rounded = list(struct.unpack('16f', struct.pack('16f', *MATRIX)))
    assert matrix_matches(rounded, MATRIX)
    shifted = list(rounded)
    shifted[12] += 10.0  # Distinct camera pose (> 1e-5 relative at 120000) is rejected.
    assert not matrix_matches(shifted, MATRIX)
    assert not matrix_matches([float('nan')] * 16, MATRIX)
    assert not matrix_matches([float('inf')] * 16, MATRIX)
    assert not matrix_matches([], MATRIX)
    assert not matrix_matches(MATRIX, [1e100] * 16)


def test_matching_frame_carries_only_normalized_checkpoints():
    capture = capture_with_trace()
    assert all(metadata(capture)[key] == value for key, value in TRACE.items())
    assert metadata(capture)['captureMode'] == 'camera'
    assert metadata(capture)['viewMatrix'] == MATRIX
    assert '__camera_not_rendered' not in metadata(capture)


def test_canonical_draw_view_handles_sdk_inversion_order_without_loosening_world_gate():
    capture = capture_with_trace()
    # Observed C4D 2026.4 rotated-camera inverse translation values. The
    # camera world matrices were identical, but CPU inversion order differed.
    capture._applied_control_pose['viewMatrix'][12] = 10.999200015999854
    capture._captured_pose['viewMatrix'][12] = 10.999200015999856
    assert metadata(capture)['controlEventId'] == 42
    capture._captured_pose['viewMatrix'] = list(struct.unpack('16f', struct.pack(
        '16f', *capture._captured_pose['viewMatrix'])))
    assert metadata(capture)['controlEventId'] == 42
    capture._captured_pose['cameraMatrix'][12] += 10.0
    assert 'controlEventId' not in metadata(capture)


def test_applied_snapshot_is_immutable_and_taken_once_at_apply():
    capture = capture_with_trace()
    capture._native_boundary.snapshot_camera_pose.assert_called_once()
    metadata(capture)
    metadata(capture)
    capture._native_boundary.snapshot_camera_pose.assert_called_once()


def test_newer_control_never_labels_old_pixels():
    capture = capture_with_trace()
    newer = pose()
    newer['cameraMatrix'][12] += 1
    capture._native_boundary.snapshot_camera_pose.return_value = newer
    capture.update_control_trace(dict(TRACE, controlEventId=43, controlVirtualCameraApplyEpochNs=500))
    assert metadata(capture)['controlEventId'] == 42  # Draw=404, before B=500.


def test_camera_view_identity_mode_and_render_time_all_must_match():
    for field, value in [('cameraMatrix', [2.] * 16), ('viewMatrix', [2.] * 16),
                         ('identity', [1, 2, 4]), ('identity', [0, 0, 0]),
                         ('mode', 'viewport'), ('renderEpochNs', 302)]:
        capture = capture_with_trace()
        capture._captured_pose[field] = value
        assert 'controlEventId' not in metadata(capture), field
    capture._captured_pose = None
    assert 'controlEventId' not in metadata(capture)


def test_expired_trace_is_not_attached():
    capture = capture_with_trace()
    with patch('stream.viewport_capture.time.monotonic', return_value=capture._latest_control_trace_expires_mono + 1):
        assert 'controlEventId' not in metadata(capture)


def test_reused_and_fallback_images_are_not_tagged():
    capture = capture_with_trace()
    capture._last_frame_reused = True
    assert 'controlEventId' not in metadata(capture)
    capture._last_frame_reused = False
    capture._last_color_source = 'screen_capture'
    assert 'controlEventId' not in metadata(capture)


def test_control_of_a_camera_outside_the_rendered_view_is_not_tagged():
    capture = capture_with_trace()
    capture.update_control_trace(None)
    capture.update_control_trace(dict(TRACE, __camera_not_rendered=True))
    assert 'controlEventId' not in metadata(capture)


def test_telemetry_off_preserves_activity_without_pose_work_and_disable_clears_it():
    capture = ViewportCapture()
    capture._native_boundary = Mock()
    capture.update_control_trace(TRACE)
    assert capture._has_recent_control_trace()  # Existing stale-image recovery signal.
    assert 'controlEventId' not in metadata(capture)
    assert not capture._recent_control_traces
    capture._native_boundary.snapshot_camera_pose.assert_not_called()
    capture._native_boundary.set_pose_telemetry_enabled.assert_not_called()
    capture = capture_with_trace()
    capture.set_latency_telemetry_enabled(False)
    assert capture._applied_control_pose is None and capture._captured_pose is None
    assert 'controlEventId' not in metadata(capture)
    actions = C4DActions(state_callback=Mock())
    with patch.object(actions, '_active_doc', side_effect=AssertionError('pose introspection')):
        actions._emit_control_trace_applied({'controlEventId': 42}, camera=Mock())
    actions.state_callback.assert_called_once()  # Preserve the old activity publication.


def test_exact_uint64_rejects_float_bool_and_out_of_range():
    for value in (True, 1.0, 'bad', 0, -1, 1 << 64):
        assert positive_uint64(value) == 0
    assert positive_uint64('1800000000000000123') == 1800000000000000123


def test_invalid_checkpoints_never_create_a_trace():
    capture = capture_with_trace()
    for key, value in [('controlEventId', True), ('controlClientSendEpochNs', 1.0),
                       ('controlVirtualCameraRecvEpochNs', 304)]:
        capture.update_control_trace(dict(TRACE, **{key: value}))
        assert 'controlEventId' not in metadata(capture)


def test_legacy_and_full_publisher_clock_contract():
    publisher, messages = StatePublisher(), []
    publisher.register_sink(messages.append)
    publisher.publish_clock_sync_pong('old', 300)
    assert messages[-1] == {'type': 'clock_sync_pong', 'id': 'old', 'serverEpochNs': 300}
    publisher.publish_clock_sync_pong('new', 300, sequence=7, client_send_ns=100, received_ns=200)
    assert messages[-1] == {'type': 'clock_sync_pong', 'id': 'new', 'serverEpochNs': 300,
        'seq': 7, 'clientSendEpochNs': 100, 'virtualCameraRecvEpochNs': 200, 'virtualCameraSendEpochNs': 300}
    publisher.publish_clock_sync_pong('bad', 300, sequence=7, client_send_ns=100, received_ns=301)
    assert 'virtualCameraRecvEpochNs' not in messages[-1]


def test_runtime_clock_reply_preserves_ingress_and_separate_send_checkpoint():
    runtime = StreamRuntime()
    messages = []
    runtime.state_publisher.clear_sinks()
    runtime.state_publisher.register_sink(messages.append)
    try:
        with patch('stream.runtime.time.time_ns', side_effect=[1800000000000000123, 1800000000000000456]):
            runtime._dispatch_action({'type': 'clock_sync_ping', 'id': 'ping', 'seq': '8',
                                      'clientSendEpochNs': '1800000000000000001'})
            assert not messages
            runtime.actions.action_queue.drain()
        pong = messages[-1]
        assert pong['seq'] == 8 and pong['id'] == 'ping'
        assert pong['clientSendEpochNs'] == 1800000000000000001
        assert pong['virtualCameraRecvEpochNs'] == pong['blenderRecvEpochNs'] == 1800000000000000123
        assert pong['virtualCameraSendEpochNs'] == pong['serverEpochNs'] == pong['blenderSendEpochNs'] == 1800000000000000456
    finally:
        runtime.shutdown()


def test_native_binding_uses_traced_call_only_when_enabled():
    boundary = NativeCaptureBoundary(enabled=False)
    boundary._enabled = True
    boundary._capture_fn = Mock(return_value=0)
    boundary._refresh_plugin_registration_if_needed = Mock()
    boundary._read_lifecycle_state = Mock()
    def traced(w, h, stride, pixels, size, flags, matrices, identity):
        for i, v in enumerate(MATRIX + MATRIX):
            matrices[i] = v
        for i, v in enumerate((1, 2, 3, 404, 1)):
            identity[i] = v
        return 0
    boundary._capture_pose_fn = Mock(side_effect=traced)
    assert boundary.capture_rgba(2, 2) == bytes(16)
    boundary._capture_pose_fn.assert_not_called()
    boundary._pose_telemetry_enabled = True
    assert boundary.capture_rgba(2, 2) == bytes(16)
    assert boundary.last_capture_pose == pose()
    boundary._capture_pose_fn.assert_called_once()
    # Old packages may still stream; absence is never an identity fallback.
    boundary._capture_pose_fn = None
    boundary.capture_rgba(2, 2)
    assert boundary.last_capture_pose is None


def test_optional_pose_exports_are_not_resolved_when_telemetry_is_off(monkeypatch):
    monkeypatch.setenv('OMNISCIENT_C4D_POST_DRAW_PUBLISH', '0')
    boundary = NativeCaptureBoundary(enabled=False)
    functions = {'OmniscientNative_GetAbiVersion': Mock(return_value=1),
        'OmniscientNative_IsReady': Mock(return_value=1), 'OmniscientNative_CaptureViewportRGBA': Mock(return_value=0)}
    optional = {'OmniscientNative_ArmPostDrawPublish': Mock(return_value=0),
        'OmniscientNative_SetPoseTelemetryEnabled': Mock(return_value=0),
        'OmniscientNative_SnapshotCameraPose': Mock(return_value=0),
        'OmniscientNative_CaptureViewportRGBAWithPose': Mock(return_value=0)}
    class Library:
        allow_pose = False
        def __getattr__(self, name):
            if name in optional:
                assert self.allow_pose, 'Telemetry-off diagnostic symbol lookup'
                return optional[name]
            return functions.get(name)
    library = Library()
    assert boundary._bind_symbols(library)
    boundary._library = library
    library.allow_pose = True
    assert boundary.set_pose_telemetry_enabled(True)
    optional['OmniscientNative_SetPoseTelemetryEnabled'].assert_called_once_with(1)
    assert boundary._capture_pose_fn is optional['OmniscientNative_CaptureViewportRGBAWithPose']


def test_pose_decode_copies_native_buffer_and_mixed_symbol_ownership_is_rejected():
    matrices, identity = MATRIX + MATRIX, [1, 2, 3, 404, 1]
    decoded = NativeCaptureBoundary._decode_pose(matrices, identity)
    matrices[0], identity[2] = 50, 50
    assert decoded == pose()
    boundary = NativeCaptureBoundary(enabled=False)
    boundary._pose_telemetry_enabled = True
    capture_pose = Mock(return_value=0)
    library = SimpleNamespace(OmniscientNative_GetAbiVersion=Mock(return_value=1),
        OmniscientNative_IsReady=Mock(return_value=1), OmniscientNative_CaptureViewportRGBA=Mock(return_value=0),
        OmniscientNative_SetPoseTelemetryEnabled=Mock(return_value=0),
        OmniscientNative_SnapshotCameraPose=Mock(return_value=0), OmniscientNative_CaptureViewportRGBAWithPose=capture_pose)
    owner = lambda fn: str(Path('/tmp/old.xlib' if fn is capture_pose else '/tmp/current.xlib').resolve())
    with patch('stream.native_boundary._symbol_image_path', side_effect=owner):
        assert not boundary._bind_symbols(library, expected_path='/tmp/current.xlib')
    assert 'CaptureViewportRGBAWithPose' in boundary.last_error()


def test_applied_camera_identity_guard_runs_only_with_telemetry():
    messages = []
    actions = C4DActions(state_callback=lambda kind, value: messages.append(value))
    actions.set_latency_telemetry_enabled(True)
    camera, different_camera = object(), object()
    bd = SimpleNamespace(HasCameraLink=lambda: True, GetSceneCamera=lambda doc: different_camera)
    actions._active_doc = lambda: SimpleNamespace(GetActiveBaseDraw=lambda: bd)
    with patch('stream.c4d_actions.time.time_ns', return_value=303):
        actions._emit_control_trace_applied({'controlEventId': 42, 'clientSendEpochNs': 101,
            '__omniscient_recv_epoch_ns': 202}, camera=camera)
    assert messages[-1]['__camera_not_rendered'] is True


def test_missing_applied_event_identity_clears_previous_tag():
    capture = capture_with_trace()
    actions = C4DActions(state_callback=lambda kind, value: capture.update_control_trace(value))
    actions.set_latency_telemetry_enabled(True)
    actions._emit_control_trace_applied({'clientSendEpochNs': 101})
    assert 'controlEventId' not in metadata(capture)


def test_recent_controls_select_newest_apply_before_draw_without_pose_fallback():
    capture = capture_with_trace()
    newer = pose()
    newer['cameraMatrix'][12] += 1
    capture._native_boundary.snapshot_camera_pose.return_value = newer
    capture.update_control_trace(dict(TRACE, controlEventId=43, controlVirtualCameraApplyEpochNs=500))
    assert metadata(capture)['controlEventId'] == 42
    # Review reproduction: A=303, B=500, new PA draw=600 must not tag A.
    capture._captured_pose['renderEpochNs'] = 600
    assert 'controlEventId' not in metadata(capture)
    capture._captured_pose = dict(newer, renderEpochNs=600)
    assert metadata(capture)['controlEventId'] == 43
    # Consecutive identical poses: time still excludes the newer apply.
    capture._native_boundary.snapshot_camera_pose.return_value = newer
    capture.update_control_trace(dict(TRACE, controlEventId=44, controlVirtualCameraApplyEpochNs=700))
    assert metadata(capture)['controlEventId'] == 43
    capture._captured_pose['renderEpochNs'] = 800
    assert metadata(capture)['controlEventId'] == 44


def test_ring_expiry_bound_and_housekeeping():
    capture = capture_with_trace()
    for event in range(43, 53):
        capture.update_control_trace(dict(TRACE, controlEventId=event))
    assert len(capture._recent_control_traces) == 8
    assert metadata(capture)['controlEventId'] == 52
    with patch('stream.viewport_capture.time.monotonic', return_value=capture._latest_control_trace_expires_mono + 1):
        assert 'controlEventId' not in metadata(capture)
        assert capture._control_tag_reject[1]['controlTagReject'] == 'all_expired'
    capture.update_control_trace(None)
    assert not capture._recent_control_traces
    capture.update_control_trace(TRACE)
    capture.set_latency_telemetry_enabled(False)
    assert not capture._recent_control_traces


def test_reject_reasons_are_checkpoint_only_with_matrix_ulp_distances():
    cases = [('cameraMatrix', [2.] * 16, 'camera_matrix_mismatch'),
             ('viewMatrix', [2.] * 16, 'view_matrix_mismatch'),
             ('identity', [1, 2, 4], 'identity_mismatch'),
             ('mode', 'viewport', 'mode_mismatch'),
             ('renderEpochNs', 302, 'render_before_apply'),
             (None, None, 'no_rendered_pose')]
    for field, value, reason in cases:
        capture = capture_with_trace()
        if field:
            capture._captured_pose[field] = value
        else:
            capture._captured_pose = None
        row = metadata(capture)
        assert 'controlEventId' not in row
        assert 'controlTagReject' not in row
        capture._last_payload_metadata = row
        capture._record_written_frame(SimpleNamespace(frame_id=7, metadata=row))
        checkpoint = capture._host_frame_checkpoints[-1]
        assert checkpoint['controlTagReject'] == reason
        assert 'controlTagCameraMaxUlp' in checkpoint and 'controlTagViewMaxUlp' in checkpoint
        if field == 'cameraMatrix':
            assert checkpoint['controlTagCameraMaxUlp'] > 0
    capture = capture_with_trace()
    capture.update_control_trace(dict(TRACE, __camera_not_rendered=True))
    # A newer apply with no rendered camera must not resurrect an old ID.
    assert 'controlEventId' not in metadata(capture)
    capture.update_control_trace(None)
    assert 'controlEventId' not in metadata(capture)
    assert capture._control_tag_reject[1]['controlTagReject'] == 'no_trace'
    capture.update_control_trace(dict(TRACE, __camera_not_rendered=True))
    assert 'controlEventId' not in metadata(capture)
    assert capture._control_tag_reject[1]['controlTagReject'] == 'no_applied_pose'


def test_native_source_four_and_optional_arm_are_flag_gated(monkeypatch):
    monkeypatch.setenv('OMNISCIENT_C4D_POST_DRAW_PUBLISH', '0')
    boundary = NativeCaptureBoundary(enabled=False)
    boundary._enabled = True
    boundary._refresh_plugin_registration_if_needed = Mock()
    boundary._read_lifecycle_state = Mock()
    boundary._capture_fn = Mock(return_value=0)
    def presentation(w, h, stride, pixels, size, flags, matrices, identity, projection, acquisition):
        for i, v in enumerate(MATRIX + MATRIX):
            matrices[i] = v
        for i, v in enumerate((1, 2, 3, 404, 1)):
            identity[i] = v
        acquisition[2] = 4
        return 0
    boundary._capture_presentation_fn = presentation
    boundary.capture_rgba(2, 2)
    assert boundary.last_capture_source == 'post_draw'
    boundary._arm_post_draw_fn = Mock(return_value=0)
    assert not boundary.arm_post_draw_publish()
    boundary._arm_post_draw_fn.assert_not_called()
    boundary._post_draw_enabled = True
    assert boundary.arm_post_draw_publish()
    boundary._arm_post_draw_fn.assert_called_once_with()
    boundary._arm_post_draw_fn = None  # Old native modules remain supported.
    assert not boundary.arm_post_draw_publish()


def test_capture_due_failed_draw_is_not_reported_as_completed():
    actions = C4DActions()
    actions._eventadd_redraw_enabled = True
    actions.request_redraw(document_changed=False)
    fake = SimpleNamespace(DrawViews=Mock(return_value=False), EventAdd=Mock())
    with patch('stream.c4d_actions.c4d', fake):
        assert not actions.flush_redraw(capture_due=True)
    fake.DrawViews.assert_called_once()
