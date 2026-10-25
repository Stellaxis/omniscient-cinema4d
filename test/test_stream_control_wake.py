"""WS71: UDP receipt wakes the existing drain without issuing video tickets."""
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'Omniscient/lib'))
from stream.c4d_actions import ActionResult
from stream.runtime import OMNISCIENT_STREAM_EVENT_ID, StreamRuntime


@pytest.fixture
def runtime():
    instance = StreamRuntime()
    instance._should_pump_capture = Mock(return_value=True)
    instance._use_worker_native_capture = Mock(return_value=False)
    instance._early_joystick_redraw = False
    instance._refresh_status_ui = Mock()
    instance.session.capture_tick = Mock()
    instance.actions.flush_redraw = Mock(return_value=False)
    instance.actions._active_doc = Mock(return_value=object())
    instance.actions._live_control_scene_camera = Mock(return_value={'aperture': 36.0})
    instance.actions._emit_state = Mock()
    instance.actions._emit_control_trace_applied = Mock()
    api = SimpleNamespace(SpecialEventAdd=Mock(), CAMERAOBJECT_APERTURE='aperture',
                          CAMERAOBJECT_FOV='fov')
    with patch.dict(sys.modules, c4d=api), patch('stream.c4d_actions.c4d', api):
        try:
            yield instance, api.SpecialEventAdd
        finally:
            instance.helper_control.close()


def receive(runtime, *payloads):
    packets = [(json.dumps(p).encode(), ('127.0.0.1', 12345)) for p in payloads]
    runtime._udp_socket = SimpleNamespace(recvfrom=Mock(side_effect=packets + [OSError()]))
    runtime._udp_loop()


@pytest.mark.parametrize('capturing', [True, False])
def test_receipt_posts_and_drains_without_capture_ticket(runtime, capturing):
    instance, post = runtime
    instance._should_pump_capture.return_value = capturing
    receive(instance, dict(type='focal_length', mm=50))
    post.assert_called_once_with(OMNISCIENT_STREAM_EVENT_ID)
    assert instance.actions.action_queue.has_items()
    instance.actions._emit_control_trace_applied.assert_not_called()
    instance.on_main_thread_event()
    assert instance.actions._current_focal_mm == 50
    assert not instance.actions.action_queue.has_items()
    instance.session.capture_tick.assert_not_called()


def test_control_storm_has_one_pending_post_then_can_wake_again(runtime):
    instance, post = runtime
    receive(instance, *(dict(type='focal_length', mm=mm) for mm in range(1, 101)))
    post.assert_called_once_with(OMNISCIENT_STREAM_EVENT_ID)
    assert instance.actions.action_queue.size() == 1
    instance.on_main_thread_event()
    assert instance.actions._current_focal_mm == 100
    assert not instance._event_state.pending
    receive(instance, dict(type='focal_length', mm=120))
    assert post.call_count == 2
    instance.on_main_thread_event()
    assert instance.actions._current_focal_mm == 120


def test_udp_coalescing_stays_on_each_side_of_fifo_barrier(runtime):
    instance, post = runtime
    seen = []
    instance.actions._emit_control_trace_applied.side_effect = lambda p: seen.append(p['mm'])
    instance.actions._emit_state.side_effect = lambda kind, payload: (
        seen.append(kind) if kind == 'presentation_framing' else None)
    receive(instance, dict(type='focal_length', mm=30), dict(type='focal_length', mm=40),
            dict(type='config', cameraFraming='fit'),
            dict(type='focal_length', mm=50), dict(type='focal_length', mm=60))
    post.assert_called_once_with(OMNISCIENT_STREAM_EVENT_ID)
    assert instance.actions.action_queue.size() == 3
    assert seen == []
    instance.on_main_thread_event()
    assert seen == [40, 'presentation_framing', 60]


def test_receive_during_pending_capture_does_not_duplicate_its_post(runtime):
    instance, post = runtime
    instance._capture_request_pending = True
    instance._post_main_thread_event()
    receive(instance, dict(type='focal_length', mm=50))
    post.assert_called_once_with(OMNISCIENT_STREAM_EVENT_ID)
    instance.on_main_thread_event()
    instance.on_main_thread_event()
    instance.session.capture_tick.assert_called_once_with(force=True)


def test_deferred_read_guard_retains_controls_and_ticket(runtime):
    instance, post = runtime
    instance._deferred_read_pending = True
    instance._capture_request_pending = True
    receive(instance, dict(type='focal_length', mm=50))
    post.assert_called_once_with(OMNISCIENT_STREAM_EVENT_ID)
    instance.on_main_thread_event()
    assert instance.actions.action_queue.has_items()
    assert instance._capture_request_pending
    instance.actions._emit_control_trace_applied.assert_not_called()
    instance.session.capture_tick.assert_not_called()
    # The separate deferred-read event normally clears the guard and reposts.
    instance._deferred_read_pending = False
    instance._post_main_thread_event()
    instance.on_main_thread_event()
    assert not instance.actions.action_queue.has_items()
    instance.session.capture_tick.assert_called_once_with(force=True)


def test_old_session_control_does_not_queue_or_wake_during_capture(runtime):
    instance, post = runtime
    instance.session.status.session_id = 'current'
    receive(instance, dict(type='focal_length', mm=50, sessionId='old'))
    assert not instance.actions.action_queue.has_items()
    post.assert_not_called()


def test_scan_route_with_queued_work_also_wakes_during_capture(runtime):
    instance, post = runtime
    applied = Mock(return_value=ActionResult(True))
    instance._handle_scan_mesh_packet = Mock(side_effect=lambda data:
        instance.actions.action_queue.submit(applied) or True)
    receive(instance, dict(type='scan'))
    post.assert_called_once_with(OMNISCIENT_STREAM_EVENT_ID)
    applied.assert_not_called()
    instance.on_main_thread_event()
    applied.assert_called_once_with()
