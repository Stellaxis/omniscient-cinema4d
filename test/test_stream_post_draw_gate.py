"""Table-driven production gate checks without the Cinema 4D SDK."""
from pathlib import Path
import shutil
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Omniscient/lib"))
import subprocess

import pytest


def test_post_draw_gate(tmp_path):
    compiler = shutil.which('clang++') or shutil.which('g++')
    if not compiler:
        pytest.skip('No C++ compiler available')
    binary = tmp_path / 'post-draw-gate'
    subprocess.run([compiler, '-std=c++17', '-O2', '-Wall', '-Wextra', '-Werror',
                    str(Path(__file__).with_name('native_post_draw_gate.cpp')), '-o', str(binary)], check=True)
    result = subprocess.run([str(binary)], check=True, capture_output=True, text=True)
    assert 'Post-draw gate checks passed' in result.stdout


def function_body(source, signature):
    start = source.index(signature)
    opening = source.index('{', start)
    depth = 1
    end = opening + 1
    while depth:
        depth += (source[end] == '{') - (source[end] == '}')
        end += 1
    return source[start:end]


@pytest.fixture(scope='module')
def native_review_binary(tmp_path_factory):
    compiler = shutil.which('clang++') or shutil.which('g++')
    if not compiler:
        pytest.skip('No C++ compiler available')
    root = Path(__file__).resolve().parents[1]
    source = (root / 'native/c4d_bridge/src/omniscient_c4d_bridge.cpp').read_text()
    return compile_review_binary(compiler, source, tmp_path_factory.mktemp('native-review'))


def compile_review_binary(compiler, source, directory):
    root = Path(__file__).resolve().parents[1]
    functions = '\n'.join(function_body(source, signature) for signature in (
        'Bool UpdateSceneHookCacheFromDraw(', 'Bool TryPostDrawPublish(',
        'int32_t OmniscientNative_ArmPostDrawPublish(', 'int32_t OmniscientNative_ArmCaptureDueDraw('))
    # Production dispatch through the old capture entry; stub only its unchanged
    # host-heavy fallback body after post-draw dispatch.
    dispatch = function_body(source, 'int32_t OmniscientNative_CaptureViewportRGBA(')
    functions += '\n' + dispatch[:dispatch.index('\tconst uint64_t nowMs')] + '\n++oldCaptures; return 0;\n}\n'
    draw = function_body(source, 'virtual Bool Draw(BaseSceneHook*').replace(' override', '')
    # Real callback wrapper, with only its old host callback body stubbed out.
    functions += '\nstruct TestHook {\n' + draw + '''
        Bool DrawOriginal(BaseSceneHook*, BaseDocument*, BaseDraw*, BaseDrawHelp*,
                          BaseThread*, SCENEHOOKDRAW) { ++g_scenehookDrawSerial; return true; }
    };\n'''
    (directory / 'bridge_under_test.h').write_text(functions)
    binary = directory / 'review'
    subprocess.run([compiler, '-std=c++17', '-O0', '-pthread',
                    '-I', str(directory), '-I', str(root / 'native/c4d_bridge/include'),
                    str(root / 'test/native_post_draw_regressions.cpp'), '-o', str(binary)], check=True)
    return binary


@pytest.mark.parametrize('case', ['suspension', 'cache_request', 'pending_execute',
                                 'synchronous_read', 'sample_mismatch', 'draw_pass', 'capture_due_sequence', 'deferred'])
def test_native_review_reproductions(native_review_binary, case):
    subprocess.run([str(native_review_binary), case], check=True, capture_output=True, text=True)


@pytest.mark.parametrize('mode', ['accepted', 'before_draw', 'after_draw', 'off', 'old_module', 'skipped', 'refused_arm'])
def test_runtime_capture_due_draw_sequence(mode):
    from types import SimpleNamespace
    from unittest.mock import Mock, patch
    from stream.runtime import StreamRuntime
    from stream.native_boundary import NATIVE_CAPTURE_DRAW_REQUIRED

    runtime = StreamRuntime()
    sequence = []
    try:
        capture = runtime.session.viewport_capture
        boundary = capture._native_boundary
        runtime._post_draw_publish_enabled = mode != 'off'
        capture._post_draw_publish_enabled = mode != 'off'
        boundary._post_draw_enabled = mode != 'off'
        boundary._enabled = True
        boundary.is_enabled = Mock(return_value=True)
        boundary._arm_capture_due_fn = (None if mode == 'old_module' else
            Mock(side_effect=lambda enabled: (sequence.append('arm') if enabled else None) or
                 (-11 if mode == 'refused_arm' and enabled else 0)))
        def native_capture(*args, **kwargs):
            if capture._capture_due_redraw is not None:
                if mode == 'before_draw':
                    sequence.append('refuse_before_draw')
                    boundary.last_capture_rc = Mock(return_value=NATIVE_CAPTURE_DRAW_REQUIRED)
                    return None
                sequence.append('native_draw')
                sequence.append('old_capture' if mode == 'after_draw' else 'post_draw_read')
            else:
                sequence.append('old_capture')
            return bytes([7] * 16)
        boundary.capture_rgba = Mock(side_effect=native_capture)
        fake = SimpleNamespace(DrawViews=Mock(side_effect=lambda *a: sequence.append('runtime_draw') or True),
                               EventAdd=Mock())
        runtime.actions._eventadd_redraw_enabled = True
        runtime.actions.request_redraw(document_changed=False)
        runtime._should_pump_capture = Mock(return_value=True)
        runtime._use_worker_native_capture = Mock(return_value=False)
        runtime._refresh_status_ui = Mock()
        runtime.session.capture_tick = Mock(side_effect=lambda **kw:
            None if mode == 'skipped' else capture._call_native_capture(2, 2, 0))
        with runtime._event_state_lock:
            runtime._capture_request_pending = True
        with patch('stream.c4d_actions.c4d', fake):
            runtime.on_main_thread_event()
        expected = {
            'accepted': ['arm', 'native_draw', 'post_draw_read'],
            'before_draw': ['arm', 'refuse_before_draw', 'runtime_draw', 'old_capture'],
            'after_draw': ['arm', 'native_draw', 'old_capture'],
            'off': ['runtime_draw', 'old_capture'],
            'old_module': ['runtime_draw', 'old_capture'],
            'skipped': ['arm', 'runtime_draw'],
            'refused_arm': ['arm', 'runtime_draw', 'old_capture'],
        }
        assert sequence == expected[mode]
        assert sequence.count('native_draw') + sequence.count('runtime_draw') == 1
        assert capture._capture_due_redraw is None
        assert not capture._capture_due_draw_delegated
    finally:
        runtime.shutdown()

@pytest.mark.parametrize('delta', ['0', '6', '10', '14', '18', '20'])
def test_deferred_event_sequence(monkeypatch, delta):
    from types import SimpleNamespace
    from unittest.mock import Mock, patch
    from stream.runtime import StreamRuntime, OMNISCIENT_DEFERRED_READ_EVENT_ID
    monkeypatch.delenv('OMNISCIENT_C4D_POST_DRAW_PUBLISH', raising=False)
    monkeypatch.setenv('OMNISCIENT_C4D_DEFERRED_READ_MS', delta)
    sequence, events = [], []
    runtime = StreamRuntime()
    try:
        capture = runtime.session.viewport_capture
        capture.arm_post_draw_publish = Mock(side_effect=lambda: sequence.append('arm') or True)
        runtime._should_pump_capture = Mock(return_value=True)
        runtime._use_worker_native_capture = Mock(return_value=False)
        runtime._refresh_status_ui = Mock()
        runtime.session.capture_tick = Mock(side_effect=lambda **kw: sequence.append('read'))
        runtime.actions._eventadd_redraw_enabled = True
        runtime.actions.request_redraw(document_changed=True)
        runtime._capture_request_pending = True
        fake = SimpleNamespace(DrawViews=Mock(side_effect=lambda *a: sequence.append('draw') or True),
                               EventAdd=Mock(side_effect=lambda *a: sequence.append('notification')),
                               SpecialEventAdd=Mock(side_effect=lambda event: events.append(event)))
        timer = Mock()
        with patch.dict('sys.modules', {'c4d': fake}), patch('stream.c4d_actions.c4d', fake), \
             patch('stream.runtime.threading.Timer', return_value=timer) as timer_class:
            runtime.on_main_thread_event()
            assert sequence == ['draw', 'arm']
            assert capture._deferred_capture_pending
            runtime.actions.action_queue.submit(lambda: sequence.append('control'))
            runtime.on_main_thread_event()
            assert sequence == ['draw', 'arm']
            if float(delta):
                # An older queued SDK event cannot consume a newer delay early.
                with patch('stream.runtime.time.monotonic', return_value=runtime._deferred_read_not_before - .001):
                    runtime.on_deferred_read_event()
                assert sequence == ['draw', 'arm']
                timer_class.call_args.args[1]()
            assert OMNISCIENT_DEFERRED_READ_EVENT_ID in events
            with patch('stream.runtime.time.monotonic', return_value=runtime._deferred_read_not_before):
                runtime.on_deferred_read_event()
            assert sequence == ['draw', 'arm', 'read', 'notification']
            assert not capture._deferred_capture_pending
            runtime.on_main_thread_event()
            assert 'control' in sequence
            runtime.on_deferred_read_event()  # consumed event cannot capture twice
            assert sequence.count('read') == 1
    finally:
        runtime.shutdown()


@pytest.mark.parametrize('env', [
    {'OMNISCIENT_C4D_DEFERRED_READ_MS': '-1'},
    {'OMNISCIENT_C4D_DEFERRED_READ_MS': '21'},
    {'OMNISCIENT_C4D_DEFERRED_READ_MS': 'nan'},
    {'OMNISCIENT_C4D_DEFERRED_READ_MS': ''},
    {'OMNISCIENT_C4D_DEFERRED_READ_MS': '0', 'OMNISCIENT_C4D_POST_DRAW_PUBLISH': '1'},
    {'OMNISCIENT_C4D_DEFERRED_DOUBLE_READ': '1'},
    {'OMNISCIENT_C4D_DEFERRED_READ_MS': '6', 'OMNISCIENT_C4D_DEFERRED_DOUBLE_READ': '1'},
])
def test_capture_experiment_validation(monkeypatch, env):
    from stream.native_boundary import capture_experiment_config
    for key in ('OMNISCIENT_C4D_POST_DRAW_PUBLISH', 'OMNISCIENT_C4D_DEFERRED_READ_MS',
                'OMNISCIENT_C4D_DEFERRED_DOUBLE_READ'):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(ValueError):
        capture_experiment_config()
