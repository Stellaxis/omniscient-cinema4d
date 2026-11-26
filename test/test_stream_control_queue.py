"""Candidate42 control storm, identity, and recovery parity without a DCC."""
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'Omniscient/lib'))
from stream.c4d_actions import ActionResult, C4DActions, MainThreadActionQueue
from stream.control_trace import ControlEventIds
from stream.models import SessionPhase
from stream.runtime import StreamRuntime
import test_stream_ar_controls as ar
import test_stream_m5 as recording

BENCH = Path(os.environ.get('OMNISCIENT_TEST_MAYA_ROOT') or (Path(__file__).resolve().parents[2] / 'omniscient-maya'))


def stamped(kind, event, **payload):
    return dict(type=kind, controlEventId=event, clientSendEpochNs=100000 + event, **payload)


def drain(queue):
    while queue.has_items():
        queue.drain(16)


@pytest.fixture
def effects():
    actions = C4DActions()
    api = recording.ViewportModeTests._FakeC4D()
    seen = []
    original = actions._submit_coalesced_action
    # Production admission/coalescing/queue; isolate AR matrix SDK services.
    def coalesce(key, payload, apply):
        if key == 'cam_motion':
            apply = lambda p: seen.append(p['controlEventId']) or ActionResult(True, 'Applied recenter')
        return original(key, payload, apply)
    actions._submit_coalesced_action = coalesce
    actions._emit_control_trace_applied = lambda p, **kw: seen.append(p['controlEventId']) if p.get('controlEventId') else None
    with patch('stream.c4d_actions.c4d', api):
        yield actions, seen


@pytest.mark.parametrize('recover', [False, True])
def test_fault_script_final_seven_once_fifo_after_stall(effects, recover):
    sys.path.insert(0, str(BENCH))
    from scripts.acceptance.bench_faults import control_script, control_gate
    actions, seen = effects
    sent = []
    actions._cam_motion_last_rx_seq = 1504
    actions._cam_motion_rx_origin_id = 3
    script = control_script(storm=True)
    script += [dict(identity=1200 + i, payload=dict(type='timeline', action='pause')) for i in range(300)]
    with patch('stream.c4d_actions.time.monotonic', return_value=100):
        for row in script:
            payload = stamped(row['payload']['type'], row['identity'] + 10000,
                              **{k: v for k, v in row['payload'].items() if k != 'type'})
            sent.append(dict(kind='fault_control_send', identity=row['identity'], event=payload['controlEventId'], payload=payload))
            try:
                result = actions.dispatch(payload['type'], payload)
                assert result.success or (payload['type'] == 'cam_fps' and result.data.get('queue_rejected'))
            except RuntimeError:
                assert payload['type'] == 'cam_fps'
            assert actions.action_queue.size() <= 256
    assert not seen
    if recover:
        actions.clear_live_control_buffers(preserve_barriers=True)
        actions.action_queue.clear(preserve_barriers=True)
    with patch('stream.c4d_actions.time.monotonic', return_value=110):
        drain(actions.action_queue)
    expected = [11102, 11103, 11104, 11105, 11106, 11107, 11109]
    assert [event for event in seen if event in expected] == expected
    applied = [dict(event=event, payload=next(row['payload'] for row in sent if row['event'] == event), success=True)
               for event in seen]
    result = control_gate(sent, applied, dict(capture_mode='camera', recording=actions._timeline_recording,
        bench_fault=dict(queue_bound=256, queue_peak=actions.action_queue.queue_peak,
                         queue_rejections=actions.action_queue.queue_rejections)), storm=True)
    assert result
    assert actions.action_queue.queue_peak == 256
    assert actions.action_queue.queue_rejections > 0


@pytest.mark.parametrize('pending', [False, True])
def test_triple_release_once_across_real_helper_recovery(effects, pending):
    actions, seen = effects
    runtime = StreamRuntime()
    runtime.actions = actions
    actions.control_sender_callback = lambda: runtime._last_peer_session_instance
    runtime._last_peer_session_instance = 'phone-a'
    runtime._desired_running = True
    runtime.session.status.phase = SessionPhase.RUNNING
    runtime.session.stop_session = Mock(return_value=True)
    runtime.session.start_session = Mock(return_value=True)
    runtime._post_main_thread_event = Mock()
    payload = stamped('timeline', 44, action='release_live_camera')
    actions.dispatch('timeline', payload)
    if not pending:
        drain(actions.action_queue)
    runtime._recovery_worker('control_recovery_exhausted')
    for _ in range(2):
        actions.dispatch('timeline', dict(payload, __omniscient_recv_epoch_ns=999999))
    drain(actions.action_queue)
    assert seen.count(44) == 1
    runtime._last_peer_session_instance = 'phone-b'
    actions.dispatch('timeline', payload)
    drain(actions.action_queue)
    assert seen.count(44) == 2
    runtime.helper_control.close()


def test_mixed_play_pause_overflow_retains_latest_and_releases_shed_identity(effects):
    actions, seen = effects
    play = stamped('timeline', 1, action='play')
    actions.dispatch('timeline', play)
    actions.dispatch('timeline', stamped('timeline', 2, action='pause'))
    for i in range(254):
        actions.dispatch('timeline', stamped('timeline', i + 3, action='noop'))
    actions.dispatch('viewport_mode', stamped('viewport_mode', 1000, mode='camera'))
    drain(actions.action_queue)
    assert not actions._timeline_playing and 2 in seen and 1 not in seen
    actions.dispatch('timeline', play)
    drain(actions.action_queue)
    assert 1 in seen


@pytest.mark.parametrize('kind,payload', [('viewport_mode', dict(mode='camera')), ('camera_record', dict(action='stop'))])
def test_superseded_kind_only_and_rejected_identity_can_retry(effects, kind, payload):
    actions, seen = effects
    actions.dispatch(kind, stamped(kind, 1, **payload))
    for _ in range(255):
        actions.action_queue.submit(lambda: ActionResult(True))
    replacement = stamped(kind, 2, **payload)
    actions.dispatch(kind, replacement)
    rejected = stamped('timeline', 3, action='release_live_camera')
    with pytest.raises(RuntimeError):
        actions.dispatch('timeline', rejected)
    drain(actions.action_queue)
    assert seen == [2]
    actions.dispatch('timeline', rejected)
    drain(actions.action_queue)
    assert seen == [2, 3]


def test_sparse_completed_ids_bounded_pending_pinned():
    ledger = ControlEventIds()
    pending = ('timeline', 123, 456)
    ledger.admit(pending)
    for i in range(10000):
        ledger.add(('timeline', i * 1000000007, i))
    assert len(ledger.completed) == 1024 and ledger.contains(pending)
    ledger.discard(pending)
    assert not ledger.contains(pending)


@pytest.mark.parametrize('kind', ['cam_fps', 'cam_motion'])
def test_fresh_continuous_motion_reused_id_applies_with_no_ledger_work(kind):
    actions, cam, api = ar.ARControlCompositionTests().fixture()
    actions._control_event_ids.contains = Mock(side_effect=AssertionError('continuous dedupe'))
    with patch('stream.c4d_actions.c4d', api):
        for sequence in (2, 3):
            payload = stamped(kind, 42, originId=1, motionSeq=sequence,
                viewMatrix=ar.view(), deltaTranslation=[.01, 0, 0],
                move=[1, 0, 0], look=[0, 0], dt=.1, viewportInputMode='joystick')
            assert actions.dispatch(kind, payload).success
            drain(actions.action_queue)
    assert (actions._fps_applied_samples if kind == 'cam_fps' else actions._ar_applied_samples) == 2


def test_retained_motion_never_moves_after_barrier_and_reentrant_drain_preserves_order(effects):
    actions, seen = effects
    apply = lambda p: seen.append(p['v']) or ActionResult(True)
    actions._submit_coalesced_action('focal_length', dict(v='old'), apply)
    for _ in range(254):
        actions.dispatch('timeline', dict(action='pause'))
    actions.dispatch('timeline', stamped('timeline', 1, action='release_live_camera'))
    with pytest.raises(RuntimeError):
        actions._submit_coalesced_action('focal_length', dict(v='new'), apply)
    actions.action_queue.drain(64)
    actions._submit_coalesced_action('focal_length', dict(v='new'), apply)
    drain(actions.action_queue)
    assert seen == ['old', 1, 'new']
    queue, order = MainThreadActionQueue(), []
    def first():
        order.append('begin')
        assert queue.drain() == 0
        order.append('end')
    queue.submit(first)
    queue.submit(lambda: order.append('second'))
    drain(queue)
    assert order == ['begin', 'end', 'second']


def test_admitted_timeline_posts_main_event_even_while_capture_active():
    runtime = StreamRuntime()
    runtime._post_main_thread_event = Mock()
    runtime._dispatch_action(dict(type='timeline', action='pause'))
    runtime._post_main_thread_event.assert_called_once()
    runtime.helper_control.close()


def test_new_discrete_epoch_and_recenter_generation(effects):
    actions, seen = effects
    for epoch in (900000, 900001):
        actions.dispatch('timeline', dict(type='timeline', action='release_live_camera',
            controlEventId=10, clientSendEpochNs=epoch))
        drain(actions.action_queue)
    assert seen == [10, 10]
    recenter = stamped('cam_motion', 11, originId=7, motionSeq=1,
                       viewMatrix=ar.view(), initialViewMatrix=ar.view())
    recenter['clientSendEpochNs'] = 900002
    actions.dispatch('cam_motion', recenter)
    actions.clear_live_control_buffers()
    drain(actions.action_queue)
    assert seen == [10, 10]
    assert not actions._control_event_ids.pending


def test_full_independent_fifo_survives_recovery_and_defers_local_release(effects):
    actions, seen = effects
    runtime = StreamRuntime()
    runtime.actions = actions
    runtime._post_main_thread_event = Mock()
    runtime._should_pump_capture = Mock(return_value=False)
    runtime._refresh_status_ui = Mock()
    for i in range(256):
        actions.action_queue.submit(lambda i=i: seen.append(i) or ActionResult(True), persistent=True)
    runtime._invalidate_live_controls(preserve_barriers=True)
    assert actions.action_queue.size() == 256 and runtime._recovery_release_pending
    while actions.action_queue.has_items():
        runtime.on_main_thread_event()
    assert seen == list(range(256)) and not runtime._recovery_release_pending
    runtime.helper_control.close()
