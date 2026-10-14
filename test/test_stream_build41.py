"""Build-40 review regressions; no host or helper is launched."""
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from test_stream_control_queue import effects, stamped, drain
from stream.c4d_actions import ActionResult
from stream.models import SessionPhase
from stream.native_boundary import capture_experiment_config
from stream.runtime import StreamRuntime


def attach_runtime(actions):
    runtime = StreamRuntime()
    runtime.actions = actions
    actions.control_sender_callback = lambda: runtime._last_peer_session_instance
    runtime._last_peer_session_instance = 'phone-a'
    runtime._desired_running = True
    runtime.session.status.phase = SessionPhase.RUNNING
    runtime.session.stop_session = Mock(side_effect=lambda: setattr(runtime.session.status, 'phase', SessionPhase.IDLE))
    runtime.session.start_session = Mock(return_value=True)
    runtime._post_main_thread_event = Mock()
    return runtime


def test_goodbye_invalidates_pending_record_start(effects):
    actions, seen = effects
    runtime = attach_runtime(actions)
    try:
        actions.dispatch('camera_record', stamped('camera_record', 41, action='start'))
        runtime._request_session_recovery = Mock()
        runtime._handle_goodbye({'sessionInstanceId': 'phone-a'})
        assert not actions._control_event_ids.pending
        runtime._recovery_worker('ios_goodbye')
        drain(actions.action_queue)
        assert 41 not in seen and not actions._timeline_recording
    finally:
        runtime.helper_control.close()


def test_recovery_replacement_phone_fences_retained_callbacks(effects):
    actions, seen = effects
    runtime = attach_runtime(actions)
    try:
        for kind, args in (('timeline', {'action': 'play'}), ('viewport_mode', {'mode': 'camera'}),
                           ('camera_record', {'action': 'start'})):
            actions.dispatch(kind, stamped(kind, len(seen) + actions.action_queue.size() + 1, **args))
        # Include legacy ID-less work and a callback already dequeued by drain.
        actions.dispatch('camera_record', {'action': 'start'})
        dequeued = actions.action_queue._queue.get_nowait()
        runtime.session.status.phase = SessionPhase.IDLE
        runtime._recovery_in_progress = True
        runtime._invalidate_live_controls(preserve_barriers=True)
        runtime.session.status.session_id = 'session'
        runtime.session.status.signaling_url = 'http://receiver'
        runtime.signaling.ready_state = Mock(return_value=SimpleNamespace(
            ready=True, raw={'peer': {'sessionInstanceId': 'phone-b'}}))
        runtime._request_session_recovery = Mock()
        runtime._poll_ready_state()
        assert runtime._last_peer_session_instance == 'phone-b'
        assert not dequeued.callback().success
        drain(actions.action_queue)
        assert not seen and not actions._timeline_recording and not actions._timeline_playing
        # Execution check also works if identity changes without a queue clear.
        actions.dispatch('camera_record', {'action': 'start'})
        runtime._last_peer_session_instance = 'phone-c'
        drain(actions.action_queue)
        assert not actions._timeline_recording
    finally:
        runtime.helper_control.close()


def test_shading_overflow_cannot_shed_camera_selection(effects):
    actions, seen = effects
    actions.dispatch('viewport_mode', stamped('viewport_mode', 1, mode='camera'))
    actions.dispatch('viewport_mode', stamped('viewport_mode', 2, mode='wireframe'))
    for _ in range(254):
        actions.action_queue.submit(lambda: ActionResult(True))
    actions.dispatch('viewport_mode', stamped('viewport_mode', 3, mode='lines'))
    drain(actions.action_queue)
    assert seen == [1, 3]
    assert actions._active_doc().GetActiveBaseDraw().scene_camera is not None


def test_failed_mode_retry_and_partial_application_quarantine(effects):
    actions, seen = effects
    payload = stamped('viewport_mode', 1, mode='camera')
    bd = actions._active_doc().GetActiveBaseDraw()
    with patch.object(bd, 'SetSceneCamera', side_effect=RuntimeError('definite switch failure')):
        actions.dispatch('viewport_mode', payload)
        drain(actions.action_queue)
    assert not actions._control_event_ids.contains(('viewport_mode', 1, 100001))
    with patch.object(actions, '_active_doc', side_effect=RuntimeError('before mutation')):
        actions.dispatch('viewport_mode', payload)
        with pytest.raises(RuntimeError, match='before mutation'):
            drain(actions.action_queue)
    assert not actions._control_event_ids.contains(('viewport_mode', 1, 100001))
    actions.dispatch('viewport_mode', payload)
    drain(actions.action_queue)
    actions.dispatch('viewport_mode', payload)
    drain(actions.action_queue)
    assert seen == [1]
    partial = stamped('viewport_mode', 2, mode='viewport')
    with patch.object(actions, '_reset_camera_input_state', side_effect=RuntimeError('after switch')):
        actions.dispatch('viewport_mode', partial)
        with pytest.raises(RuntimeError, match='after switch'):
            drain(actions.action_queue)
    identity = ('viewport_mode', 2, 100002)
    assert identity not in actions._control_event_ids.completed
    assert identity in actions._control_event_ids.partial
    actions.dispatch('viewport_mode', partial)
    assert not actions.action_queue.has_items()


def test_post_draw_default_on_and_explicit_off(monkeypatch, tmp_path):
    for key in ('OMNISCIENT_C4D_DEFERRED_READ_MS', 'OMNISCIENT_C4D_DEFERRED_DOUBLE_READ'):
        monkeypatch.delenv(key, raising=False)
    for flag, expected in ((None, True), ('1', True), ('0', False)):
        if flag is None:
            monkeypatch.delenv('OMNISCIENT_C4D_POST_DRAW_PUBLISH', raising=False)
        else:
            monkeypatch.setenv('OMNISCIENT_C4D_POST_DRAW_PUBLISH', flag)
        assert capture_experiment_config() == (expected, None, False)
        runtime = StreamRuntime()
        try:
            assert runtime._post_draw_publish_enabled is expected
            assert runtime.session.viewport_capture._native_boundary._post_draw_enabled is expected
        finally:
            runtime.helper_control.close()
    # Execute the actual native startup expression, without the C4D SDK.
    root = Path(__file__).resolve().parents[1]
    source = (root / 'native/c4d_bridge/src/omniscient_c4d_bridge.cpp').read_text()
    expression = re.search(r'const bool post = (.*);', source).group(1)
    native = tmp_path / 'default.cpp'
    native.write_text('#include <cstring>\n#include <cassert>\nint main() {\n'
        'const char* flags[] = {nullptr, "1", "0"};\nbool expected[] = {true, true, false};\n'
        'for (int i=0; i<3; ++i) { const char* postDrawFlag = flags[i];\n'
        f'const bool post = {expression};\nassert(post == expected[i]); }} }}\n')
    binary = tmp_path / 'default'
    subprocess.run([shutil.which('clang++'), '-std=c++17', str(native), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
