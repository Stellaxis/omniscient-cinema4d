"""WS36: exercise the session router/runtime, not just actions.dispatch."""
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from test_stream_build41 import attach_runtime
from test_stream_control_queue import BENCH, effects, stamped
from stream.c4d_actions import ActionResult
from stream.models import SessionPhase


@pytest.fixture
def routed(effects):
    actions, seen = effects
    runtime = attach_runtime(actions)
    runtime.session.status.session_id = 'session'
    runtime.session.status.signaling_url = 'http://receiver'
    runtime.session.start_session.side_effect = lambda **kw: (
        setattr(runtime.session.status, 'phase', SessionPhase.RUNNING) or True)
    runtime._should_pump_capture = Mock(return_value=False)
    runtime._refresh_status_ui = Mock()
    # Only capture/SDK services are stubbed; runtime transition hooks, router,
    # action admission, ledger, queue and main-thread drain remain production.
    runtime._viewport_switch_capture_suspend_s = 0
    runtime._record_start_capture_suspend_s = 0
    runtime._viewport_switch_capture_idle_wait_s = 0
    coalesce = actions._submit_coalesced_action
    def submit(key, payload, apply):
        if key == 'cam_fps':
            # The recording SDK fake cannot perform vector/orbit math. Keep
            # production admission/coalescing and the release watermark check.
            def apply(current):
                if actions._released_live_input(current):
                    return ActionResult(True, 'Ignored pre-release cam_fps')
                seen.append(current['controlEventId'])
                return ActionResult(True, 'Applied cam_fps')
        return coalesce(key, payload, apply)
    actions._submit_coalesced_action = submit
    try:
        yield runtime, actions, seen
    finally:
        runtime.helper_control.close()


def drain_runtime(runtime):
    while runtime.actions.action_queue.has_items():
        runtime.on_main_thread_event()


def relisten(runtime):
    runtime._webrtc_connected_once = True
    runtime._ready_since_helper_start = True
    runtime._resume_reconnect_until_mono = 0
    runtime._ready_state = SimpleNamespace(ready=True)
    runtime._last_ready_poll_ts = 0
    runtime.signaling.ready_state = Mock(return_value=SimpleNamespace(
        ready=False, raw={'peer': {'sessionInstanceId': 'phone-a'}}))
    runtime._request_session_recovery = Mock()
    runtime._poll_ready_state()
    runtime._request_session_recovery.assert_called_once_with(
        'ready_false_reconnect_pulse', immediate=True)
    runtime.signaling.ready_state.return_value = SimpleNamespace(
        ready=True, raw={'peer': {'sessionInstanceId': 'phone-a'}})
    runtime._last_ready_poll_ts = 0
    runtime._recovery_worker('ready_false_reconnect_pulse')
    assert not runtime._recovery_in_progress
    assert runtime._last_peer_session_instance == 'phone-a'


@pytest.mark.parametrize('pending', [True, False])
def test_storm_barriers_and_same_event_retries_across_relisten(routed, pending):
    import sys
    sys.path.insert(0, str(BENCH))
    from scripts.acceptance.bench_faults import control_script, control_gate
    runtime, actions, seen = routed
    sent = []
    # The phone session also contained continuous traffic with reused numeric
    # IDs. It is a different event when the immutable send epoch differs.
    with patch('stream.c4d_actions.time.monotonic', return_value=100):
        for row in control_script(storm=True):
            payload = stamped(row['payload']['type'], row['identity'],
                **{k: v for k, v in row['payload'].items() if k != 'type'})
            sent.append(dict(kind='fault_control_send', identity=row['identity'],
                             event=payload['controlEventId'], payload=payload))
            assert runtime.session.handle_control_message(dict(payload))
            assert actions.action_queue.size() <= 256
        assert not seen
        if not pending:
            drain_runtime(runtime)
        relisten(runtime)
        # Retry every authoritative event both pending/completed, with a fresh
        # receive epoch and transport generation but identical sender stamp.
        barriers = {r['event']: r['payload'] for r in sent
            if r['payload']['type'] != 'cam_fps' and r['payload'].get('action') != 'pause'}
        for payload in barriers.values():
            assert runtime.session.handle_control_message(dict(payload,
                __control_generation=runtime._control_generation,
                __omniscient_recv_epoch_ns=999999))
        drain_runtime(runtime)
    expected = [1102, 1103, 1104, 1105, 1106, 1107, 1109]
    assert [e for e in seen if e in expected] == expected
    applied = [dict(event=e, payload=next(r['payload'] for r in sent if r['event'] == e), success=True)
               for e in seen]
    control_gate(sent, applied, dict(capture_mode='camera', recording=actions._timeline_recording,
        bench_fault=dict(queue_bound=256, queue_peak=actions.action_queue.queue_peak,
                         queue_rejections=actions.action_queue.queue_rejections)), storm=True)
    assert not actions._timeline_recording


def test_rearm_probe_viewport_barriers_and_release_retry_on_real_route(routed):
    import sys
    sys.path.insert(0, str(BENCH))
    from scripts.acceptance.bench_faults import control_script, control_gate
    runtime, actions, seen = routed
    sent = []
    with patch('stream.c4d_actions.time.monotonic', return_value=100):
        for row in control_script(loss=True):
            identity = row['identity'] + 2000
            # Real phone logical identity 2004 was event 1113, not event 2004.
            event = row['identity'] + 1109
            payload = stamped(row['payload']['type'], event,
                **{k: v for k, v in row['payload'].items() if k != 'type'})
            sent.append(dict(kind='fault_control_send', identity=identity, event=event, payload=payload))
            assert runtime.session.handle_control_message(dict(payload))
            drain_runtime(runtime)
            if row['identity'] == 15:
                relisten(runtime)
    expected = [1111, 1112, 1113, 1114, 1115, 1116, 1124]
    assert [e for e in seen if e in expected] == expected
    applied = [dict(event=e, payload=next(r['payload'] for r in sent if r['event'] == e), success=True)
               for e in seen]
    control_gate(sent, applied, dict(capture_mode='camera', recording=actions._timeline_recording))
    assert actions._active_doc().GetActiveBaseDraw().scene_camera is not None
    assert seen.count(1124) == 1


def test_continuous_capacity_rejections_are_results_and_slots_can_retry(routed):
    runtime, actions, seen = routed
    results = []
    dispatch = actions.dispatch
    def observe(kind, payload):
        result = dispatch(kind, payload)
        results.append(result)
        return result
    actions.dispatch = observe
    for i in range(256):
        assert runtime.session.handle_control_message(stamped('timeline', i + 1, action='pause'))
    # Exact three rejected sends from the phone trace: 1101 twice, then 1108.
    for event in (1101, 1101, 1108):
        assert runtime.session.handle_control_message(stamped('cam_fps', event,
            move=[0, 0, 1], look=[.1, 0], dt=.033))
        assert not results[-1].success and results[-1].data == {'queue_rejected': True}
        assert not actions._coalesced_enqueued and not actions._coalesced_payloads
    assert actions.action_queue.queue_rejections == 3
    assert actions.action_queue.size() == 256
    drain_runtime(runtime)
    assert runtime.session.handle_control_message(stamped('cam_fps', 1101,
        move=[0, 0, 1], look=[.1, 0], dt=.033))
    assert results[-1].success
    drain_runtime(runtime)
