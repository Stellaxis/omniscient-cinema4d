"""Argument/output-layout tests only: no apps, helpers, devices or builds."""
import hashlib
import importlib.util
import json
import os
import threading
import runpy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('c4d_frame_latency_runner', ROOT / 'scripts/latency/run_c4d_frame_latency.py')
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


def arguments(*extra):
    return ['--archive', 'package.zip', '--output-dir', 'result', '--receiver', 'receiver14',
            '--fixture', 'fixture', '--reuse-phone-trace', 'maya-recorded-ar-0123456789abcdef.omni-replay', *extra]


def test_shared_cli_and_recording_context():
    args = runner.parse_args(arguments('--host-ip', '192.168.1.10', '--loops', '3',
        '--capture-mode', 'viewport', '--scenario', 'recording-context', '--phone-bench-probe',
        '--bench-input', 'touch', '--bench-trials', '4'))
    assert args.capture_mode == 'viewport' and args.loops == 3
    assert args.host_ip == '192.168.1.10' and args.receiver == Path('receiver14')
    assert args.scenario == 'recording-context' and args.bench_input == 'touch'
    assert args.reuse_phone_trace.endswith('.omni-replay')
    assert runner.parse_args(['--package', 'p.zip', '--output-dir', 'result', '--preflight-only']).archive == Path('p.zip')


@pytest.mark.parametrize('extra', [('--loops', '0'), ('--loops', '11'), ('--capture-mode', 'rendered'),
    ('--bench-input', 'yaw'), ('--bench-trials', '0'), ('--scenario', 'invalid'),
    ('--preflight-only', '--scenario', 'recording-context'),
    ('--phone-bench-probe', '--bench-input', 'yaw', '--bench-input-ab')])
def test_invalid_arguments_fail_before_any_side_effect(extra):
    with patch.object(runner.subprocess, 'Popen', side_effect=AssertionError('No launch')):
        with pytest.raises(SystemExit):
            runner.parse_args(arguments(*extra))


def test_physical_run_requires_exact_retained_trace():
    with pytest.raises(SystemExit):
        runner.parse_args(['--archive', 'p.zip', '--receiver', 'receiver14', '--fixture', 'fixture', '--output-dir', 'out'])


def test_isolated_paths_exclude_user_plugins_and_preferences(tmp_path):
    installation = tmp_path / 'Maxon Cinema 4D 2026'
    (installation / 'corelibs').mkdir(parents=True)
    executable = installation / 'Cinema 4D.app/Contents/MacOS/Cinema 4D'
    sandbox = tmp_path / 'disposable'
    command = runner.isolated_command(executable, sandbox)
    assert command == [str(executable), 'g_prefspath=' + str(sandbox / 'prefs'),
        'g_additionalModulePath=' + str(sandbox / 'prefs/plugins') + ';' + str(sandbox / 'worker'),
        'g_modulePath=' + str(installation / 'corelibs')]


def test_worker_imports_staged_sibling_without_c4d_adding_it_to_sys_path(tmp_path):
    worker = tmp_path / 'latency.pyp'
    worker.write_bytes((ROOT / 'scripts/latency/c4d_latency_worker.py').read_bytes())
    (tmp_path / 'c4d_worker.py').write_text(
        'class AcceptanceWorker: pass\nPluginMessage = bootstrap = lambda *args: None\n')
    api = SimpleNamespace(documents=SimpleNamespace(SetActiveDocument=Mock()))
    with patch.dict(runner.sys.modules, {'c4d': api}), \
         patch.object(runner.sys, 'path', list(runner.sys.path)):
        runner.sys.modules.pop('c4d_worker', None)
        try:
            loaded = runpy.run_path(str(worker))
            assert loaded['LatencyWorker'].__bases__[0].__name__ == 'AcceptanceWorker'
            instance = loaded['LatencyWorker']()
            instance.doc = object()
            instance.release_observer_installed = True
            draw, capture = Mock(), Mock(return_value=True)
            native = SimpleNamespace(_lock=threading.RLock(), _read_perf_counters_locked=lambda: {}, last_capture_source='fresh')
            arm, finish, flush = Mock(), Mock(), Mock(return_value=True)
            instance.runtime = SimpleNamespace(actions=SimpleNamespace(_sync_draw_views=draw,
                request_redraw=Mock(), flush_redraw=flush),
                session=SimpleNamespace(viewport_capture=SimpleNamespace(capture_tick=capture,
                    _last_payload_metadata={}, _native_boundary=native,
                    arm_capture_due_draw=arm, finish_capture_due_draw=finish)))
            instance.execute({'action': 'preflight_draw'})
            draw.assert_called_once()
            capture.assert_not_called()
            with patch.dict(os.environ, {'OMNISCIENT_C4D_POST_DRAW_PUBLISH': '0'}):
                instance.execute({'action': 'preflight_capture'})
            capture.assert_called_once_with(force=True)
            draw.return_value = True
            with patch.dict(os.environ, {'OMNISCIENT_C4D_POST_DRAW_PUBLISH': '1'}):
                instance.execute({'action': 'preflight_capture'})
            flush.assert_called_once_with(capture_due=True, native_draw_arm=arm)
            finish.assert_called_once_with()
            assert draw.call_count == 1  # setup draw only; native owns the ON frame draw
            capture.return_value = False
            instance.runtime.session.viewport_capture.last_error = lambda: 'native not ready'
            instance.execute({'action': 'preflight_capture'})
            assert instance.preflight_capture_ok is False
            assert instance.preflight_capture_error == 'native not ready'
        finally:
            runner.sys.modules.pop('c4d_worker', None)


def test_payload_profile_must_match_requested_mode_and_dimensions():
    state = {'capture_profile': {'scene_capture_mode': 'camera', 'last_payload_capture_mode': 'camera',
        'last_payload_width': 1280, 'last_payload_height': 720, 'render_mode': 'solid',
        'target_fps': 30, 'focal_length_mm': 35, 'latency_telemetry_enabled': True}}
    assert runner.profile_applied(state, 'camera')
    assert not runner.profile_applied(state, 'viewport')
    state['capture_profile']['focal_length_mm'] = None
    assert not runner.profile_applied(state, 'camera')
    state['capture_profile']['focal_length_mm'] = 35
    state['capture_profile']['last_payload_width'] = 1054
    assert not runner.profile_applied(state, 'camera')


def test_failed_run_still_writes_complete_summary_layout_without_launch(tmp_path):
    output = tmp_path / 'result'
    with patch.object(runner.subprocess, 'Popen', side_effect=AssertionError('No launch')), \
         patch.object(runner, 'device_call', side_effect=AssertionError('No phone')):
        assert runner.main(['--archive', str(tmp_path / 'missing.zip'), '--output-dir', str(output), '--preflight-only']) == 1
    report = json.loads((output / 'summary.json').read_text())
    assert report['status'] == 'failed'
    assert report['requested_capture_profile']['width'] == 1280
    assert report['requested_capture_profile']['render_mode'] == 'solid'
    assert report['applied_capture_profile'] is None
    assert report['cleanup_errors'] == []


def test_owned_group_cleanup_reaches_children_after_host_exit():
    process = SimpleNamespace(pid=12345)
    with patch.object(runner, 'stop_owned') as stop, patch.object(runner.os, 'killpg') as kill:
        runner.stop_owned_group(process)
        stop.assert_called_once_with(process)
        kill.assert_called_once_with(12345, runner.signal.SIGTERM)
    with patch.object(runner.os, 'killpg', side_effect=ProcessLookupError):
        with patch.object(runner, 'stop_owned'):
            runner.stop_owned_group(process)
            runner.stop_owned_group(None)


def test_shared_analyzer_creates_phone_trace_and_summary_by_read_only_path(tmp_path):
    # Real shared pure-Python analysis, with the phone file-copy API substituted.
    maya_root = Path(os.environ.get('OMNISCIENT_TEST_MAYA_ROOT', ROOT.parent / 'omniscient-maya'))
    latency = runner.bench_module(maya_root, 'frame_latency')
    device = runner.bench_module(maya_root, 'device_support')
    assert Path(latency.__file__).resolve() == maya_root / 'scripts/acceptance/frame_latency.py'
    report = runner.initial_report(runner.parse_args(arguments()))
    rows = [{'connection': 'one', 'frame_id': i, 'controlEventId': i,
        'controlClientSendEpochNs': 100, 'controlVirtualCameraRecvEpochNs': 200,
        'controlVirtualCameraApplyEpochNs': 300, 'captureTimeNs': 400,
        'presented_epoch_ns': 500, 'presented_uptime_s': i / 30,
        'source_identity': 'h264_sei_frame_id', 'presentation_source': 'metal_drawable',
        'probe_run_id': report['frame_latency_run_id']} for i in range(1, 101)]
    def copy_trace(argv, **kwargs):
        destination = Path(argv[argv.index('--destination') + 1])
        destination.write_text(''.join(json.dumps(row) + '\n' for row in rows))
    with patch.object(device, 'device_call', side_effect=copy_trace):
        latency.retain_phone_trace(SimpleNamespace(output=tmp_path, device_id='fake', report=report))
    runner.write_json(tmp_path / 'summary.json', report)
    assert (tmp_path / 'phone-frame-latency.jsonl').read_text().count('\n') == 100
    summary = json.loads((tmp_path / 'frame-latency-summary.json').read_text())
    assert summary['matched_frames'] == 100
    assert summary['analysis_source'] == 'frame-latency-analysis.py'
    assert summary['trace_file'] == 'phone-frame-latency.jsonl'
    assert (tmp_path / 'frame-latency-analysis.py').read_bytes() == latency._LOADED_SOURCE


def test_stale_host_state_reports_crash_instead_of_release_timeout(tmp_path):
    (tmp_path / 'c4d-state.json').write_text(json.dumps({'observed_at': 10, 'error': ''}))
    suite = runner.Bench(tmp_path, 'token', {})
    suite.host_process = SimpleNamespace(poll=lambda: None)
    with patch.object(runner.time, 'time', return_value=25):
        with pytest.raises(RuntimeError, match='C4D worker observations became stale'):
            suite.states(require_phone=False)


def test_host_timing_joins_actual_applies_without_frame_trace(tmp_path):
    (tmp_path / 'host-control-applied.jsonl').write_text(
        '\n'.join(json.dumps({'event': i, 'applied_monotonic': i / 30}) for i in range(1, 4)) + '\n')
    (tmp_path / 'phone-bench.jsonl').write_text(
        '\n'.join(json.dumps({'kind': 'replay_send', 'event': i, 'pass': 0,
            'source_ns': int(i * 1e9 / 30)}) for i in range(1, 4)) + '\n')
    report = {'checks': [{'name': 'host_replay_real_time', 'status': 'failed'}]}
    replay = SimpleNamespace(replay_timing=Mock(return_value={'passed': True}))
    runner.retain_host_replay_timing(SimpleNamespace(output=tmp_path, report=report), replay)
    assert report['host_replay_timing'] == {'0': {'passed': True}}
    assert report['checks'] == [{'name': 'host_replay_real_time', 'status': 'passed',
        'timing': {'0': {'passed': True}}}]
    samples = replay.replay_timing.call_args.args[0]
    assert len(samples) == 3 and samples[1]['observed_at_monotonic'] == 2 / 30
    assert not (tmp_path / 'phone-frame-latency.jsonl').exists()


def test_long_tmpdir_uses_internal_short_socket_parent():
    with patch.object(runner.tempfile, 'gettempdir', return_value='/private/tmp/' + 'x' * 120), \
         patch.object(runner.tempfile, 'TemporaryDirectory') as temporary:
        runner.latency_sandbox()
    temporary.assert_called_once_with(prefix='c4d-frame-latency-', dir='/private/tmp')


def test_c4d_bug_reports_are_retained_before_sandbox_cleanup(tmp_path):
    sandbox = tmp_path / 'sandbox'
    (sandbox / 'prefs/sub').mkdir(parents=True)
    (sandbox / 'prefs/_BugReport.txt').write_text('crash')
    (sandbox / 'prefs/sub/_BugReportUI.txt').write_text('ui crash')
    (sandbox / 'prefs/unrelated.txt').write_text('ignore')
    report = {'cleanup_errors': []}

    runner.retain_c4d_bug_reports(sandbox, tmp_path / 'output', report)

    assert (tmp_path / 'output/c4d-bug-reports/prefs/_BugReport.txt').read_text() == 'crash'
    assert (tmp_path / 'output/c4d-bug-reports/prefs/sub/_BugReportUI.txt').read_text() == 'ui crash'
    assert not (tmp_path / 'output/c4d-bug-reports/prefs/unrelated.txt').exists()
    assert report['c4d_bug_reports'] == ['prefs/_BugReport.txt', 'prefs/sub/_BugReportUI.txt']


def test_final_status_replaces_provisional_timing_failure_but_preserves_errors():
    report = {'status': 'failed', 'checks': [{'status': 'passed'}], 'cleanup_errors': []}
    assert runner.final_status(report) == 'passed'
    report['error'] = 'release failed'
    assert runner.final_status(report) == 'failed'
    report.pop('error')
    report['cleanup_errors'].append('prefs cleanup failed')
    assert runner.final_status(report) == 'failed'


def test_apply_observer_preserves_nullable_production_controls(tmp_path):
    worker = tmp_path / 'latency.pyp'
    worker.write_bytes((ROOT / 'scripts/latency/c4d_latency_worker.py').read_bytes())
    (tmp_path / 'c4d_worker.py').write_text(
        'class AcceptanceWorker: pass\nPluginMessage = bootstrap = lambda *args: None\n')
    original = Mock()
    with patch.dict(runner.sys.modules, {'c4d': SimpleNamespace()}), \
         patch.object(runner.sys, 'path', list(runner.sys.path)), \
         patch.dict(runner.os.environ, {'C4D_ACCEPTANCE_RUN_DIR': str(tmp_path)}):
        runner.sys.modules.pop('c4d_worker', None)
        try:
            loaded = runpy.run_path(str(worker))
            instance = loaded['LatencyWorker']()
            instance.runtime = SimpleNamespace(actions=SimpleNamespace(_emit_control_trace_applied=original))
            instance.execute({'action': 'source_idle'})
            observer = instance.runtime.actions._emit_control_trace_applied
            observer(None)
            original.assert_called_once_with(None)
            assert not (tmp_path / 'host-control-applied.jsonl').exists()
            observer({'action': 'release_live_camera', 'controlEventId': 123})
            assert instance.live_release_event == 123
            assert json.loads((tmp_path / 'host-control-applied.jsonl').read_text())['event'] == 123
        finally:
            runner.sys.modules.pop('c4d_worker', None)


def test_fresh_trace_initialization_cannot_relabel_stale_measurements(tmp_path):
    suite = SimpleNamespace(output=tmp_path, device_id='fake', report={'frame_latency_run_id': 'current'})
    with patch.object(runner, 'device_call') as copy:
        runner.initialize_phone_latency_trace(suite)
    args = copy.call_args.args[0]
    assert args[:3] == ['device', 'copy', 'to']
    assert args[args.index('--destination') + 1] == 'Documents/maya-frame-latency.jsonl'
    assert Path(args[args.index('--source') + 1]).read_bytes() == b''
    evidence = suite.report['phone_frame_trace_initialization']
    assert evidence['probe_run_id'] == 'current' and evidence['probe_enabled'] is True
    assert 'unavailable joins' in evidence['scope']


def test_warmup_uses_production_sender_and_acknowledges_completion():
    suite = SimpleNamespace(device=Mock(return_value=7), wait=Mock(), report={})
    runner.warmup_input(suite, 'yaw')
    assert suite.device.call_args.kwargs['trials'] == 4
    assert suite.device.call_args.kwargs['axis'] == 'yaw'
    predicate = suite.wait.call_args.args[1]
    assert predicate({}, {'command_id': 7, 'input_step': {'completed': 4, 'running': False}})
    assert not predicate({}, {'command_id': 7, 'input_step': {'completed': 4, 'running': True}})
    assert 'excluded' in suite.report['input_warmup']['scope']


def test_step_checker_is_static_geometry_and_does_not_override_solid_mode(tmp_path):
    worker = tmp_path / 'latency.pyp'
    worker.write_bytes((ROOT / 'scripts/latency/c4d_latency_worker.py').read_bytes())
    (tmp_path / 'c4d_worker.py').write_text('class AcceptanceWorker: pass\nPluginMessage = bootstrap = lambda *args: None\n')
    class Floor(dict):
        def SetName(self, name): self.name = name
        def SetAllPoints(self, points): self.points = points
        def SetPolygon(self, i, face): self.faces[i] = face
        def Message(self, message): pass
    floor = Floor();floor.faces = {}
    api = SimpleNamespace(Vector=lambda *x: x, CPolygon=lambda *x: x,
        PolygonObject=Mock(return_value=floor), ID_BASEOBJECT_USECOLOR=1,
        ID_BASEOBJECT_USECOLOR_ALWAYS=2, ID_BASEOBJECT_COLOR=3, MSG_UPDATE=4)
    with patch.dict(runner.sys.modules, {'c4d': api}), patch.object(runner.sys, 'path', list(runner.sys.path)):
        runner.sys.modules.pop('c4d_worker', None)
        try:
            loaded = runpy.run_path(str(worker));instance = loaded['LatencyWorker']()
            instance.doc = SimpleNamespace(InsertObject=Mock())
            instance.make_step_checker_ground()
            api.PolygonObject.assert_called_once_with(441, 200)
            assert (0, -56, 0) in floor.points
            assert floor.faces[0] == (0, 21, 22, 1)
            instance.doc.InsertObject.assert_called_once_with(floor)
        finally:runner.sys.modules.pop('c4d_worker', None)


def test_receiver16_shared_exchange_rejects_foreign_probe_without_device_copy(tmp_path):
    maya = Path(os.environ.get('OMNISCIENT_TEST_MAYA_ROOT', ROOT.parent / 'omniscient-maya'))
    http = runner.bench_module(maya, 'run_phone_acceptance')
    exchange = http.Exchange('x'*32, tmp_path)
    exchange.begin_probe(tmp_path, '0123456789abcdef')
    with patch.object(runner, 'device_call', side_effect=AssertionError('No transfer')):
        with pytest.raises(ValueError, match='Foreign probe'):
            exchange.upload({'token':'x'*32,'probe_run_id':'stale','rows':[]})
        assert exchange.upload({'token':'x'*32,'probe_run_id':'0123456789abcdef','rows':[]})['ack'] == 0


def test_session_option_allows_one_loop_without_changing_frozen_package():
    args = runner.parse_args(arguments('--loops','1','--phone-bench-probe','--bench-session-plan','plan.json'))
    assert args.bench_session_plan == Path('plan.json') and args.loops == 1


def test_host_frame_checkpoint_observer_retains_exact_source_and_history(tmp_path):
    import ast
    path=ROOT/'scripts/latency/c4d_latency_worker.py'
    tree=ast.parse(path.read_text())
    fn=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='retain_frame_checkpoints')
    namespace=dict(json=json)
    exec(compile(ast.Module(body=[fn],type_ignores=[]),str(path),'exec'),namespace)
    checkpoint=dict(frameId=7,controlEventId=42,stage='apply',epochNs=20)
    frame=SimpleNamespace(frame_id=7,metadata=dict(hostCheckpoints=[checkpoint],nativeCaptureSource='fresh', nativeAcquisitionId=9, captureTimeNs=100, nativeCaptureRenderEpochNs=90, colorFrameReused=False))
    capture=SimpleNamespace(_host_frame_checkpoints=[dict(frameId=7,hostPublishCompleteEpochNs=30)])
    namespace['retain_frame_checkpoints'](frame,capture,tmp_path,cycle=99,scene=1)
    row=json.loads((tmp_path/'host-frame-checkpoints.jsonl').read_text())
    assert row['frame_id']==7 and row['hostCheckpoints']==[checkpoint]
    assert row['hostFrameCheckpoints'][0]['hostPublishCompleteEpochNs']==30
    assert row['nativeCaptureSource']=='fresh'
    assert row['nativeAcquisitionId']==9 and row['captureTimeNs']==100 and row['cycle']==99 and row['scene']==1


def test_cycle_scene_commands_are_owned_and_cleanup_faults_documents(tmp_path):
    worker = tmp_path / 'latency.pyp'
    worker.write_bytes((ROOT / 'scripts/latency/c4d_latency_worker.py').read_bytes())
    (tmp_path/'c4d_worker.py').write_text('class AcceptanceWorker:\n    def execute(self, command): pass\nPluginMessage = bootstrap = lambda *args: None\n')
    stopped=[];killed=[];active=[];closed=[]
    api=SimpleNamespace(documents=SimpleNamespace(KillDocument=killed.append,SetActiveDocument=active.append))
    with patch.dict(runner.sys.modules, {'c4d':api}), patch.object(runner.sys,'path',list(runner.sys.path)), patch.dict(runner.os.environ,{},clear=True):
        runner.sys.modules.pop('c4d_worker',None)
        try:
            loaded=runpy.run_path(str(worker));instance=loaded['LatencyWorker']()
            instance.runtime=SimpleNamespace(stop_stream=lambda:stopped.append(True))
            instance.doc='old';instance.cam='camera';instance.release_observer_installed=True
            instance.make_scene=lambda:setattr(instance,'doc','new')
            for _ in range(100):instance.execute({'action':'stop'})
            assert instance.bench_cycle==100 and len(stopped)==100
            instance.execute({'action':'bench_scene_switch'})
            assert instance.bench_scene==1 and active==['new']
            instance.bench_faults=SimpleNamespace(close=lambda:closed.append(True))
            instance.execute({'action':'finish'})
            assert killed==['old'] and closed and not instance.bench_documents
        finally:runner.sys.modules.pop('c4d_worker',None)


def test_shipped_helper_accepts_frozen_listed_candidate_and_rejects_others(tmp_path, monkeypatch):
    shipped = tmp_path / 'omniscient-helper'
    shipped.write_bytes(b'candidate helper')
    digest = hashlib.sha256(b'candidate helper').hexdigest()
    assert runner.check_shipped_helper(next(iter(runner.FROZEN_HELPER_SHAS)), shipped, None) == 'frozen'
    monkeypatch.setenv(runner.CANDIDATE_HELPER_ENV, 'other, ' + digest)
    assert runner.check_shipped_helper(digest, shipped, None) == 'candidate'
    shipped.write_bytes(b'tampered')
    with pytest.raises(RuntimeError, match='candidate helper bytes differ'):
        runner.check_shipped_helper(digest, shipped, None)
    monkeypatch.delenv(runner.CANDIDATE_HELPER_ENV)
    identity = SimpleNamespace(code_digest=lambda path: 'not-frozen', FROZEN_HELPER_CODE_DIGEST='frozen')
    monkeypatch.setattr(runner, 'bench_module', lambda root, name: identity)
    with pytest.raises(RuntimeError, match='differs from the frozen'):
        runner.check_shipped_helper(digest, shipped, None)
