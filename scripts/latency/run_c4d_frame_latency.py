"""Isolated C4D GUI/physical-phone latency bench. Run only in phase 2."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import importlib
import json
import math
import os
from pathlib import Path
import secrets
import signal
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from types import ModuleType

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
FROZEN_HELPER_SHA = '46b70a92a6d63d588f1a445542734c4715600d2b1f40ce2e681a1032ae3e6dd3'
# Build 39+ ship the same frozen helper re-signed with the stable Apple Development identity (firewall):
# identical __TEXT/__DATA/__LINKEDIT bytes, only the code signature differs. Evidence:
# omniscient-maya/output/helper-rc-03s4/shipped-helper-resign-evidence.md
FROZEN_HELPER_SHAS = {FROZEN_HELPER_SHA, '21bb9fa38c1a8e62827fbab9ffbe96890f353c4d9aaa8fa8a790c899275129c5'}
# Release candidates ship a newer helper: list their exact shipped helper sha256 (comma-separated) to bench them.
CANDIDATE_HELPER_ENV = 'OMNISCIENT_BENCH_C4D_CANDIDATE_HELPER_SHA256'
sys.path.insert(0, str(ROOT / 'scripts/acceptance'))
from archive_support import extract_package
from device_support import BUNDLE, device_call, redact, select_phone, stop_owned, validate_app
from run_phone_acceptance import Exchange, http_server, lan_ip, udp_port, write_json


def wait_for_no_physical_bench(report):
    """Read-only exclusion guard before every isolated C4D launch (90 min)."""
    observations = report.setdefault('physical_bench_guard', [])
    deadline = time.monotonic() + 90 * 60
    while True:
        process = subprocess.run(['pgrep', '-f', 'scripts/acceptance/bench.py run'],
                                 capture_output=True, text=True)
        lock = subprocess.run([str(Path.home() / '.device-locks/devlock'), 'status'],
                              capture_output=True, text=True)
        observations.append(dict(epoch=time.time(), pgrep_rc=process.returncode,
            pgrep=process.stdout.strip(), devlock_rc=lock.returncode, devlock=lock.stdout.strip()))
        if process.returncode not in (0, 1) or lock.returncode:
            raise RuntimeError('Cannot establish physical bench exclusion: ' + str(observations[-1]))
        if process.returncode == 1 and 'Maya/latency-bench' not in lock.stdout:
            return
        if time.monotonic() >= deadline:
            raise RuntimeError('Physical bench remains active after 90 minutes: ' + str(observations[-1]))
        time.sleep(60)


def bench_module(root, name):
    """Import the shared analyzer/tools by read-only path, without name collisions."""
    root = Path(root).resolve() / 'scripts/acceptance'
    namespace = '_c4d_bench_' + hashlib.sha256(str(root).encode()).hexdigest()[:12]
    # Imports, including deferred relative imports in retain_phone_trace, must
    # never create pycache in the concurrently edited Maya checkout.
    sys.dont_write_bytecode = True
    if namespace not in sys.modules:
        package = ModuleType(namespace)
        package.__path__ = [str(root)]
        sys.modules[namespace] = package
    return importlib.import_module(namespace + '.' + name)


def initialize_phone_latency_trace(suite):
    """Clear only our diagnostic output before launch; never reuse prior joins."""
    seed = suite.output / 'phone-frame-latency-initial-empty.jsonl'
    seed.write_bytes(b'')
    device_call(['device', 'copy', 'to', '--device', suite.device_id,
        '--domain-type', 'appDataContainer', '--domain-identifier', BUNDLE,
        '--source', str(seed), '--destination', 'Documents/maya-frame-latency.jsonl'], timeout=30)
    suite.report['phone_frame_trace_initialization'] = {
        'probe_run_id': suite.report['frame_latency_run_id'], 'probe_enabled': True,
        'source': seed.name, 'source_sha256': hashlib.sha256(b'').hexdigest(),
        'destination': 'Documents/maya-frame-latency.jsonl',
        'scope': 'Harness cleared prior diagnostic rows; receiver writes only real frame joins. Empty output means unavailable joins, never a measurement.'}


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bench-session-plan", type=Path)
    parser.add_argument('--archive', '--package', dest='archive', type=Path, required=True)
    parser.add_argument('--c4d', type=Path, default=Path(
        '/Applications/Maxon Cinema 4D 2026/Cinema 4D.app/Contents/MacOS/Cinema 4D'))
    parser.add_argument('--maya-root', type=Path, default=ROOT.parent / 'omniscient-maya')
    parser.add_argument('--receiver', type=Path)
    parser.add_argument('--fixture', type=Path)
    parser.add_argument('--reuse-phone-trace')
    parser.add_argument('--loops', type=int, default=10)
    parser.add_argument('--host-ip')
    parser.add_argument('--capture-mode', choices=('camera', 'viewport'), default='camera')
    parser.add_argument('--device-name', default=os.environ.get('OMNISCIENT_BENCH_DEVICE_NAME', 'iPhone 13'))
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--preflight-only', action='store_true')
    parser.add_argument('--preflight-moving', action='store_true', help='Move the isolated camera and require byte-compare samples')
    parser.add_argument('--sandbox-root', type=Path, help='Keep disposable C4D prefs inside this directory')
    parser.add_argument('--scenario', choices=('replay', 'recording-context'), default='replay')
    parser.add_argument('--phone-bench-probe', action='store_true')
    parser.add_argument('--diagnostic-continue-on-gate', action='store_true')
    parser.add_argument('--bench-input', choices=('forward', 'yaw', 'touch'))
    parser.add_argument('--bench-trials', type=int, default=140)
    parser.add_argument('--bench-input-ab', action='store_true')
    parser.add_argument('--bench-record-seconds', type=int, default=0)
    args = parser.parse_args(argv)
    if not 1 <= args.loops <= (24 if args.phone_bench_probe else 10):
        parser.error('Use 1–10 replay loops')
    if not 1 <= args.bench_trials <= 1000:
        parser.error('Use 1–1000 input trials')
    if args.preflight_moving and not args.preflight_only:
        parser.error('Moving GUI smoke requires --preflight-only')
    if not args.preflight_only and not all((args.receiver, args.fixture, args.reuse_phone_trace)):
        parser.error('Physical bench needs receiver, fixture and the exact retained phone trace')
    if args.bench_record_seconds and (not args.phone_bench_probe or args.bench_record_seconds != 120):
        parser.error('Recording context requires diagnostic phone bench and 120 seconds')
    if (args.bench_input or args.bench_input_ab or args.diagnostic_continue_on_gate) and not args.phone_bench_probe:
        parser.error('Input probes require receiver14 phone bench telemetry')
    if args.bench_input and args.bench_input_ab:
        parser.error('Choose input steps or input A/B')
    if args.preflight_only and (args.bench_input or args.bench_input_ab or args.scenario != 'replay'):
        parser.error('Phone scenarios cannot run in GUI-only preflight')
    return args


def initial_report(args):
    return {'status': 'running', 'started_at': datetime.now(timezone.utc).isoformat(),
        'scope': 'isolated C4D GUI preflight' if args.preflight_only else 'C4D physical shared-phone latency bench',
        'checks': [], 'cleanup_errors': [], 'frame_latency_run_id': secrets.token_hex(8),
        'frame_latency_probe': not args.preflight_only, 'phone_bench_probe': args.phone_bench_probe,
        'requested_capture_mode': args.capture_mode, 'requested_resolution': '720p',
        'requested_capture_profile': {'capture_mode': args.capture_mode, 'width': 1280,
            'height': 720, 'fps': 30, 'render_mode': 'solid', 'focal_length_mm': 35},
        'applied_capture_profile': None, 'scenario': args.scenario,
        'bench_input': args.bench_input, 'bench_trials': args.bench_trials, 'bench_input_ab': args.bench_input_ab,
        'diagnostic_continue_on_gate': args.diagnostic_continue_on_gate,
        'comparison_limits': 'Equivalent three-cube metre scene, 35 mm camera, Solid and 720p/30 fps. '
            'DCC render/capture boundaries differ; compare same-phone-clock first response. '
            'This diagnostic does not qualify production performance.'}


def profile_applied(state, mode):
    profile = state.get('capture_profile', {})
    return (profile.get('scene_capture_mode') == mode
        and profile.get('last_payload_capture_mode') == mode
        and profile.get('last_payload_width') == 1280 and profile.get('last_payload_height') == 720
        and profile.get('render_mode') == 'solid' and profile.get('target_fps') == 30
        and profile.get('latency_telemetry_enabled') is True
        and isinstance(profile.get('focal_length_mm'), (int, float))
        and abs(profile['focal_length_mm'] - 35) < .001)


def isolated_command(c4d, sandbox):
    c4d = Path(c4d).resolve()
    corelibs = c4d.parents[3] / 'corelibs'
    if not corelibs.is_dir():
        raise RuntimeError('Cannot locate built-in C4D modules for isolated startup: ' + str(corelibs))
    # Overriding g_modulePath also removes the default prefs/plugins search.
    return [str(c4d), 'g_prefspath=' + str(sandbox / 'prefs'),
            'g_additionalModulePath=' + str(sandbox / 'prefs/plugins') + ';' + str(sandbox / 'worker'),
            'g_modulePath=' + str(corelibs)]


def stop_owned_group(process):
    if process is None:
        return
    stop_owned(process)
    # Every runner launch owns a new session. A host crash can leave its
    # helper alive after the parent has exited, when stop_owned is a no-op.
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass


def check_shipped_helper(helper_sha256, shipped, maya_root):
    """Return how the shipped helper is accepted: frozen bytes, frozen code re-signed, or a listed candidate."""
    if helper_sha256 in FROZEN_HELPER_SHAS:
        return 'frozen'
    candidates = {value.strip() for value in os.environ.get(CANDIDATE_HELPER_ENV, '').split(',') if value.strip()}
    if helper_sha256 in candidates:
        if hashlib.sha256(Path(shipped).read_bytes()).hexdigest() != helper_sha256:
            raise RuntimeError('C4D candidate helper bytes differ from the package manifest')
        return 'candidate'
    # Any re-signing changes the sha256; compare the code itself (signature excluded).
    identity = bench_module(maya_root, 'helper_identity')
    if identity.code_digest(shipped) != identity.FROZEN_HELPER_CODE_DIGEST:
        raise RuntimeError('C4D helper differs from the frozen Blender 3.0.28 shared-bench artifact')
    return 'frozen-code'


def latency_sandbox(root=None):
    if root is not None:
        root = Path(root).resolve()
        root.mkdir(parents=True, exist_ok=True)
        return tempfile.TemporaryDirectory(prefix='c4d-', dir=root)
    # macOS Unix sockets have a small SUN_LEN limit. A task's TMPDIR can be
    # far longer than the helper.sock path permits; /private/tmp is internal.
    parent = tempfile.gettempdir()
    if len(os.fsencode(parent)) + 50 >= 104:
        parent = '/private/tmp'
    return tempfile.TemporaryDirectory(prefix='c4d-frame-latency-', dir=parent)


def retain_c4d_bug_reports(sandbox, output, report):
    copied = []
    sandbox = Path(sandbox)
    destination = Path(output) / 'c4d-bug-reports'
    try:
        reports = sorted(sandbox.rglob('_BugReport*.txt'))
    except Exception as error:
        report['cleanup_errors'].append('C4D bug report retention: ' + redact(error))
        report['c4d_bug_reports'] = copied
        return
    for source in reports:
        try:
            if not source.is_file():
                continue
            relative = source.relative_to(sandbox)
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
            copied.append(relative.as_posix())
        except Exception as error:
            report['cleanup_errors'].append('C4D bug report retention: ' + redact(error))
    report['c4d_bug_reports'] = copied


def final_status(report):
    return 'failed' if (report.get('error') or report['cleanup_errors'] or
        any(c['status'] == 'failed' for c in report['checks'])) else 'passed'


class DeliveredExchange(Exchange):
    """Finish returns from the receiver loop; it has delivery, not a later ack."""
    def __init__(self, token, output):
        super().__init__(token, output)
        self.delivered_command_id = 0
        self.delivery = threading.Condition(self.lock)

    def mark_delivered(self, command_id):
        with self.delivery:
            self.delivered_command_id = max(self.delivered_command_id, command_id)
            self.delivery.notify_all()

    def wait_delivered(self, command_id, timeout):
        with self.delivery:
            return self.delivery.wait_for(lambda: self.delivered_command_id >= command_id, timeout)


class Bench:
    def __init__(self, output, token, report):
        self.output, self.token, self.report = output, token, report
        self.exchange = DeliveredExchange(token, output)
        self.host_id = self.device_command_id = 0
        self.host_process = self.phone_process = None
        self.device_id = None

    def host(self, action, **fields):
        self.host_id += 1
        write_json(self.output / 'c4d-command.json',
                   {'token': self.token, 'id': self.host_id, 'action': action, **fields})
        return self.host_id

    def device(self, action, **fields):
        phone, _ = self.exchange.state()
        if phone.get('command_id', 0) < self.device_command_id:
            raise RuntimeError('Previous phone command is not acknowledged')
        self.device_command_id = self.exchange.send(action, **fields)
        return self.device_command_id

    def states(self, require_phone=True):
        if self.host_process.poll() is not None:
            raise RuntimeError('Owned C4D exited')
        path = self.output / 'c4d-state.json'
        state = json.loads(path.read_text()) if path.is_file() else {}
        stale_limit = 60 if self.report.get('scope') == 'isolated C4D GUI preflight' else 14
        if state and time.time() - state.get('observed_at', 0) > stale_limit:
            raise RuntimeError('C4D worker observations became stale; inspect c4d.log for a host crash')
        if state.get('error'):
            raise RuntimeError('C4D worker: ' + state['error'])
        phone, contact = self.exchange.state()
        if require_phone:
            if self.phone_process.poll() is not None or phone.get('error'):
                raise RuntimeError('Phone process exited or reported: ' + str(phone.get('error')))
            if contact and time.monotonic() - contact > 14:
                raise RuntimeError('Phone observations became stale')
        return state, phone

    def wait(self, name, predicate, timeout=45, require_phone=True, hold=0):
        deadline = time.monotonic() + timeout
        stable = None
        while time.monotonic() < deadline:
            state, phone = self.states(require_phone)
            if state:
                with (self.output / 'latency-observations.jsonl').open('a') as log:
                    log.write(json.dumps({'observed_at': state.get('observed_at'),
                        'source_frames': state.get('source_frames'), 'capture_profile': state.get('capture_profile'),
                        'phone_replay': phone.get('replay'), 'phone_sequence': phone.get('sequence'),
                        'phone_presented': phone.get('frames_presented')}) + '\n')
            if predicate(state, phone):
                stable = time.monotonic() if stable is None else stable
                if time.monotonic()-stable < hold:
                    time.sleep(.2)
                    continue
                self.report['checks'].append({'name': name, 'status': 'passed'})
                return state, phone
            stable = None
            time.sleep(.2)
        raise RuntimeError('Timed out waiting for ' + name)

    def phone_command(self, action, **fields):
        command = self.device(action, **fields)
        return self.wait(action + '_ack', lambda c, p: p.get('command_id', 0) >= command)

    def finish_phone(self):
        if self.report.get('phone_finish_delivered'):
            return
        # Finish deliberately cancels a pending bounded input/replay command.
        command = self.exchange.send('finish')
        if not self.exchange.wait_delivered(command, 8):
            raise RuntimeError('Phone finish was not delivered before trace retention')
        self.report['phone_finish_delivered'] = True
        if self.report.get('live_stream_required') and not self.exchange.wait_final():
            raise RuntimeError('Receiver16 final upload handshake missing')


def warmup_input(suite, axis):
    # Calibrate the required idle after motion has exercised the capture path.
    # Warmup uses the same production sender; its records stay in the trace.
    command = suite.device('input_step', input_mode='touch' if axis == 'touch' else 'joystick',
        axis='pan' if axis == 'touch' else axis, magnitude=1.0, hold_ms=400,
        trials=4, min_gap_ms=1600, max_gap_ms=2400, seed=27)
    suite.wait('input_warmup_completed', lambda c, p: p.get('command_id', 0) >= command
        and p.get('input_step', {}).get('completed') == 4
        and not p['input_step'].get('running', True), timeout=30)
    suite.report['input_warmup'] = {'trials': 4,
        'scope': 'Production motion before required six-second measured idle; excluded using last input_config'}


def run_phone(suite, args, modules):
    replay, latency, trace, phone_bench = modules
    frames, fixture = suite.fixture
    suite.report['recorded_ar_fixture'] = fixture
    suite.report['cached_phone_trace'] = trace.inspect_cached_trace(
        suite.device_id, args.reuse_phone_trace, fixture, suite.output)
    command = suite.device('connect', pair_url=suite.pairing_url)
    suite.wait('physical_c4d_video', lambda c, p: p.get('command_id', 0) >= command
        and p.get('connected') and p.get('frames_presented', 0) >= 30 and c.get('streaming'), timeout=90)
    suite.phone_command('render_mode', mode='solid')
    suite.phone_command('focal_length', mm=35)
    command = suite.device('viewport_mode', mode=args.capture_mode)
    state, _ = suite.wait('requested_capture_profile_applied', lambda c, p:
        p.get('command_id', 0) >= command and p.get('capture_mode') == args.capture_mode
        and profile_applied(c, args.capture_mode), timeout=30)
    suite.report['applied_capture_profile'] = state['capture_profile']
    if args.bench_session_plan:
        sys.path.insert(0, str(args.maya_root / 'scripts/acceptance'))
        from bench_session import run_session
        run_session(suite, args.bench_session_plan, 'c4d')
        suite.finish_phone()
        return
    if args.phone_bench_probe:
        phone_bench.cooldown(suite)
    command = suite.device('replay_load')
    suite.wait('original_trace_loaded', lambda c, p: p.get('command_id', 0) >= command
        and p.get('replay', {}).get('ready') and p['replay'].get('frame_count') == len(frames), timeout=60)
    suite.report['replay_passes'] = []
    if args.bench_record_seconds:
        phone_bench.run_recording_context(suite, args.bench_record_seconds)
    if args.bench_input:
        if args.scenario == 'recording-context':
            start_recording(suite)
        warmup_input(suite, args.bench_input)
        phone_bench.run_steps(suite)
    if args.bench_input_ab:
        suite.phone_command('input_ab')
    for index in range(0 if args.bench_input or args.bench_record_seconds else args.loops):
        command = suite.device('replay_release')
        _, phone = suite.wait('release_' + str(index + 1), lambda c, p: p.get('command_id', 0) >= command
            and p.get('replay', {}).get('release_event', 0) > 0
            and c.get('live_release_event') == p['replay']['release_event'])
        event = phone['replay']['release_event']
        command = suite.host('restore', release_event=event)
        suite.wait('restore_' + str(index + 1), lambda c, p: c.get('command_id', 0) >= command)
        if args.scenario == 'recording-context':
            start_recording(suite)
        before = phone.get('frames_presented', 0)
        command = suite.device('replay_start', stop_frame=len(frames) - 1, restored_event=event)
        state, phone = suite.wait('loop_' + str(index + 1), lambda c, p: p.get('command_id', 0) >= command
            and p.get('replay', {}).get('frame_index') == len(frames) - 1
            and not p['replay'].get('playing', True) and not p['replay'].get('sender', {}).get('pending', True)
            and p['replay'].get('scans', {}).get('pending', 0) == 0,
            timeout=fixture['source_duration_s'] * 1.5 + 15)
        if not profile_applied(state, args.capture_mode):
            raise RuntimeError('Applied capture profile changed during replay')
        suite.report['replay_passes'].append({'iteration': index + 1, 'replay': phone['replay'],
            'actual_presentations': phone.get('frames_presented', 0) - before,
            'capture_profile': state['capture_profile'], 'recording': state.get('recording'),
            'keyframe_count': state.get('keyframe_count')})
        if args.scenario == 'recording-context':
            stop_recording(suite)
        print('[C4D latency] loop ' + str(index + 1) + ' complete', flush=True)
    if args.bench_input_ab:
        suite.phone_command('input_stop')
    if args.scenario == 'recording-context' and args.bench_input:
        stop_recording(suite)
    suite.finish_phone()
    latency.retain_phone_trace(suite)
    if args.phone_bench_probe and not args.bench_input:
        events = suite.report['frame_latency'].get('ar_first_response', {}).get('events', 0)
        suite.report['checks'].append({'name': 'recorded_ar_exact_response_coverage',
            'status': 'passed' if events >= 100 else 'failed', 'first_response_events': events,
            'required_events': 100, 'scope': 'Complete-loop AR responses, excluding mode/record/cooldown controls'})


def retain_host_replay_timing(suite, replay):
    """Join receiver replay sends to observed production applies, independent of pixels."""
    host = suite.output / 'host-control-applied.jsonl'
    phone = suite.output / 'phone-bench.jsonl'
    if not host.exists() or not phone.exists():
        return
    applied = {}
    for line in host.read_text().splitlines():
        row = json.loads(line)
        applied.setdefault(row['event'], row['applied_monotonic'])
    groups = {}
    for line in phone.read_text().splitlines():
        row = json.loads(line)
        if row.get('kind') == 'replay_send' and row['event'] in applied:
            groups.setdefault(str(row['pass']), []).append({
                'payload': {'replaySourceTimestampNs': row['source_ns']},
                'observed_at_monotonic': applied[row['event']]})
    timing = {key: replay.replay_timing(samples) for key, samples in groups.items() if len(samples) >= 2}
    suite.report['host_replay_timing'] = timing
    suite.report['host_replay_timing_source'] = 'host-control-applied.jsonl: observer after production apply'
    checks = suite.report['checks']
    checks[:] = [c for c in checks if c['name'] != 'host_replay_real_time']
    checks.append({'name': 'host_replay_real_time', 'status': 'passed' if timing and
        all(t['passed'] for t in timing.values()) else 'failed', 'timing': timing})


def start_recording(suite):
    suite.phone_command('timeline_range', start=0, end=600, end_infinite=True)
    command = suite.device('record', record_action='start', autoplay=True)
    suite.wait('recording_context_active', lambda c, p: p.get('command_id', 0) >= command
               and c.get('recording') and c.get('playing'))


def stop_recording(suite):
    command = suite.device('record', record_action='stop')
    suite.wait('recording_context_stopped', lambda c, p: p.get('command_id', 0) >= command
               and not c.get('recording') and not c.get('playing') and c.get('keyframe_count', 0) > 0)


def main(argv=None):
    args = parse_args(argv)
    output = args.output_dir.resolve()
    output.mkdir(parents=True, exist_ok=False)
    report = initial_report(args)
    suite = Bench(output, secrets.token_hex(32), report)
    # Use receiver16's authenticated upload server from the selected Maya tools,
    # rather than C4D's older acceptance Exchange which only carries observations.
    shared_http = None
    server = None
    handles = []
    sandbox = latency_sandbox(args.sandbox_root)
    try:
        temporary = Path(sandbox.name)
        saved_package = output / 'package.zip'
        shutil.copyfile(args.archive.resolve(), saved_package)
        plugin, manifest = extract_package(saved_package, temporary / 'prefs/plugins')
        report.update(package_sha256=hashlib.sha256(saved_package.read_bytes()).hexdigest(), package_manifest=manifest)
        report['helper_sha256'] = manifest['artifacts']['helper']['sha256']
        report['helper_identity'] = check_shipped_helper(
            report['helper_sha256'], plugin / 'runtime/macos-arm64/bin/omniscient-helper', args.maya_root)
        worker_dir = temporary / 'worker/OmniscientLatency'
        worker_dir.mkdir(parents=True)
        for source, destination in ((HERE / 'c4d_latency_worker.py', 'c4d_latency_worker.pyp'),
                (ROOT / 'scripts/acceptance/c4d_worker.py', 'c4d_worker.py')):
            shutil.copyfile(source, worker_dir / destination)
            shutil.copyfile(source, output / source.name)
        if args.bench_session_plan:
            shutil.copyfile(args.maya_root / 'scripts/acceptance/bench_fault_worker.py',
                            worker_dir / 'bench_fault_worker.py')
        shutil.copyfile(Path(__file__), output / Path(__file__).name)
        host_ip = args.host_ip or lan_ip()
        report['host_ip'] = host_ip
        env = {k: v for k, v in os.environ.items() if not k.startswith(('OMNISCIENT_', 'C4D_', 'g_'))}
        env.update(C4D_ACCEPTANCE_RUN_DIR=str(output), C4D_ACCEPTANCE_PLUGIN_ROOT=str(plugin),
            C4D_ACCEPTANCE_TOKEN=suite.token, C4D_LATENCY_CAPTURE_MODE=args.capture_mode,
            OMNISCIENT_SESSION_ID='c4d-latency-' + report['frame_latency_run_id'],
            C4D_LATENCY_STEP_INPUT=args.bench_input or '',
            OMNISCIENT_C4D_SHM_PATH=str(temporary / 'viewport.shm'),
            OMNISCIENT_C4D_HELPER_SOCKET=(os.path.relpath(temporary / 'helper.sock', ROOT)
                if args.sandbox_root else str(temporary / 'helper.sock')), OMNISCIENT_C4D_HELPER_TCP_PORT='0',
            OMNISCIENT_C4D_CONTROL_UDP_PORT=str(udp_port()), OMNISCIENT_C4D_TO_IOS_UDP_PORT=str(udp_port()),
            OMNISCIENT_C4D_SIGNALING_PORT='0', OMNISCIENT_C4D_ADVERTISED_IP=host_ip,
            OMNISCIENT_C4D_HELPER_LOG_FILE=str(output / 'helper.log'), OMNISCIENT_C4D_AUTO_OPEN_QR='0',
            OMNISCIENT_C4D_LATENCY_TELEMETRY_ENABLED='1', OMNISCIENT_C4D_DEPTH_ENABLED='0',
            OMNISCIENT_C4D_TARGET_FPS='30', PYTHONDONTWRITEBYTECODE='1')
        if args.preflight_only:
            # This fixed-resolution comparator fixture must not silently change
            # dimensions when a local GUI capture exceeds the adaptive budget.
            env['OMNISCIENT_C4D_AUTO_DOWNSCALE'] = '0'
            report['preflight_auto_downscale'] = False
        if args.sandbox_root:
            env['C4D_LATENCY_SOCKET_CWD'] = str(ROOT)
        for flag in ('OMNISCIENT_C4D_POST_DRAW_PUBLISH', 'OMNISCIENT_C4D_DEFERRED_READ_MS',
                     'OMNISCIENT_C4D_DEFERRED_DOUBLE_READ'):
            if flag in os.environ:
                env[flag] = os.environ[flag]
        if 'OMNISCIENT_HELPER_SEND_PACING_HEADROOM_MS' in os.environ:
            env['OMNISCIENT_HELPER_SEND_PACING_HEADROOM_MS'] = os.environ['OMNISCIENT_HELPER_SEND_PACING_HEADROOM_MS']
        log = (output / 'c4d.log').open('w'); handles.append(log)
        # The guard protects the bench from standalone smoke runs; the bench
        # itself launches C4D through --bench-session-plan and must not wait on itself.
        if not args.bench_session_plan:
            wait_for_no_physical_bench(report)
        report['load_average_1m_at_launch'] = os.getloadavg()[0]
        report['loaded'] = report['load_average_1m_at_launch'] > 8
        suite.host_process = subprocess.Popen(isolated_command(args.c4d, temporary), env=env,
            stdout=log, stderr=subprocess.STDOUT, start_new_session=True, cwd=ROOT)
        suite.wait('owned_c4d_worker_started', lambda c, p: c.get('production_message_plugin_registered'),
                   timeout=120, require_phone=False)
        expected_native = (plugin / 'native_plugin/omniscient_c4d_bridge/omniscient_c4d_bridge.xlib').resolve()
        state, _ = suite.wait('isolated_package_binding', lambda c, p:
            Path(c.get('plugin_root', '')).resolve() == plugin.resolve()
            and Path(c.get('helper_path', '')).resolve().is_relative_to(plugin.resolve())
            and c.get('worker_timer_drains_stream_actions') is False
            and c.get('native', {}).get('available')
            and c['native'].get('bound_from_loaded_module')
            and not c['native'].get('bound_from_process_image')
            and Path(c['native'].get('loaded_path', '')).resolve() == expected_native
            and c['native'].get('loaded_bridge_images') == [str(expected_native)], require_phone=False)
        report['native_binding'] = state['native']
        command = suite.host('start')
        state, _ = suite.wait('c4d_pairing_ready', lambda c, p: c.get('command_id', 0) >= command
            and (c.get('pairing') or {}).get('pairing_url'), timeout=60, require_phone=False)
        suite.pairing_url = state['pairing']['pairing_url']
        if args.preflight_only:
            suite.wait('scene_capture_mode_applied', lambda c, p:
                c.get('capture_profile', {}).get('scene_capture_mode') == args.capture_mode,
                require_phone=False)
            command = suite.host('preflight_draw')
            suite.wait('preflight_draw_completed', lambda c, p: c.get('command_id', 0) >= command,
                require_phone=False)
            # Flag-off retains separate guarded ticks; flag-on draws/arms/reads
            # in one worker call so the optional post-draw gate is exercised.
            report['preflight_capture_attempts'] = []
            deadline = time.monotonic() + 600  # retain 30 samples even on an overloaded GUI host
            post_draw = (env.get('OMNISCIENT_C4D_POST_DRAW_PUBLISH', '1') == '1'
                         or 'OMNISCIENT_C4D_DEFERRED_READ_MS' in env)
            successes = 0
            while time.monotonic() < deadline:
                if not post_draw:
                    command = suite.host('preflight_draw', moving=args.preflight_moving)
                    suite.wait('prior_frame_draw', lambda c, p: c.get('command_id', 0) >= command,
                               require_phone=False)
                command = suite.host('preflight_capture', moving=args.preflight_moving)
                state, _ = suite.wait('preflight_capture_ack', lambda c, p:
                    c.get('command_id', 0) >= command and c.get('preflight_capture_completed_id', 0) >= command,
                    timeout=60, require_phone=False)
                report['preflight_capture_attempts'].append({'ok': state.get('preflight_capture_ok'),
                    'error': state.get('preflight_capture_error'), 'native': state.get('native'),
                    'frame_measurement': state.get('preflight_frame_measurement')})
                if state.get('preflight_capture_ok') and profile_applied(state, args.capture_mode):
                    successes += 1
                    samples = state.get('native', {}).get('perf_counters', {}).get('post_draw_verify_equal', 0)
                    if successes >= 30:
                        report['checks'].append({'name': 'requested_capture_profile_applied', 'status': 'passed'})
                        break
            else:
                raise RuntimeError('GUI capture profile not ready: ' + str(report['preflight_capture_attempts'][-1]))
            counters = state.get('native', {}).get('perf_counters', {})
            report['preflight_native_counters'] = counters
            report['preflight_motion_steps'] = state.get('preflight_motion_steps', 0)
            if args.preflight_moving and post_draw:
                report['checks'].append({'name': 'moving_camera_and_byte_compare_exercised',
                    'status': 'passed' if state.get('preflight_motion_steps', 0) >= 30
                        and counters.get('post_draw_verify_equal', 0) >= 3 else 'failed'})
            if post_draw:
                hits = counters.get('post_draw_hits', 0)
                report['checks'].append({'name': 'post_draw_hits_positive',
                                        'status': 'passed' if hits > 0 else 'failed', 'hits': hits})
                mismatches = counters.get('post_draw_verify_mismatch', 0)
                report['checks'].append({'name': 'zero_post_draw_verify_mismatches',
                                        'status': 'passed' if mismatches == 0 else 'failed', 'count': mismatches})
                bins = [counters.get('post_draw_age_bin_' + str(i), 0) for i in range(65)]
                median_rank = (sum(bins) + 1) // 2
                cumulative = 0
                for i, count in enumerate(bins):
                    cumulative += count
                    if median_rank and cumulative >= median_rank:
                        report['post_draw_capture_minus_render_p50_ms'] = i * .1
                        report['post_draw_capture_minus_render_p50_bin_width_ms'] = .1 if i < 64 else None
                        break
            measurements = [row['frame_measurement'] for row in report['preflight_capture_attempts']
                            if row.get('ok') and row.get('frame_measurement')]
            def timing(values):
                values = sorted(value / 1e6 for value in values)
                return {'mean_ms': sum(values) / len(values),
                        'p50_ms': values[max(0, math.ceil(.5 * len(values)) - 1)],
                        'p95_ms': values[max(0, math.ceil(.95 * len(values)) - 1)], 'samples': len(values)}
            api_times = [row.get('native_capture_api_ns') for row in measurements if row.get('native_capture_api_ns')]
            if api_times:
                report['native_capture_api_time'] = timing(api_times)
            if post_draw:
                counts = [row['runtime_draws'] + row['native_draws'] for row in measurements]
                report['per_frame_draw_counts'] = counts
                report['checks'].append({'name': 'one_draw_per_capture_tick',
                    'status': 'passed' if counts and all(count == 1 for count in counts) else 'failed'})
                reads = [row['read_ns'] for row in measurements if row['read_ns']]
                if reads:
                    report['native_read_time'] = timing(reads)
                    report['native_read_plus_draw_time'] = timing(
                        [row['read_ns'] + row['draw_ns'] for row in measurements if row['read_ns']])
            else:
                # OFF's single runtime draw is the separate preflight_draw command.
                report['per_frame_draw_counts'] = [1 + row['runtime_draws'] for row in measurements]
                report['native_read_time'] = None
            split = {}
            for point in ('prior', 'post', 'double'):
                for stage in ('get', 'conversion'):
                    values = [row['split_read']['read_' + point + '_' + stage + '_ns_last']
                              for row in measurements if row.get('read_counts', {}).get(point)
                              and 'read_' + point + '_' + stage + '_ns_last' in row.get('split_read', {})]
                    if values:
                        split[point + '_' + stage] = timing(values)
            report['split_read_time'] = split
            ages = [row['render_to_publish_ns'] for row in measurements if row.get('render_to_publish_ns')]
            report['render_to_publish_time'] = timing(ages) if ages else None
            report['loaded'] = report['loaded'] or any(row.get('load_average_1m', 0) > 8 for row in measurements)
            report['split_read_scope'] = 'Last call per point per tick; includes refusals, excludes subsequent unarmed comparator probes.'
            report['applied_capture_profile'] = state['capture_profile']
            report['preflight_capture_scope'] = 'Explicit GUI native capture/ring writes; no peer or phone presentation.'
        else:
            shared_http = bench_module(args.maya_root, 'run_phone_acceptance')
            suite.exchange = shared_http.Exchange(suite.token, output)
            modules = [bench_module(args.maya_root, name) for name in
                       ('recorded_ar', 'frame_latency', 'phone_trace', 'phone_bench')]
            suite.fixture = modules[0].load_fixture(args.fixture.resolve())
            if args.bench_input:
                report['step_scene'] = {'solid_geometry_checker': True, 'size_m': 20, 'tile_m': 1, 'height_m': -.56, 'cube_baseline_reset': True, 'contrast': 'Default-material tiles against background through geometric holes'}
            # Include bounded cooldown, replay, and input-step time. Long
            # retained traces must not outlive the receiver driver's deadline.
            duration = max(7200 if args.bench_session_plan else 1200, int(suite.fixture[1]['source_duration_s'] * args.loops * 1.5
                + args.bench_trials * 8 + 900))
            for module in modules:
                shutil.copyfile(module.__file__, output / Path(module.__file__).name)
            phone = bench_module(args.maya_root, 'device_support').select_phone(args.device_name)
            suite.device_id = phone['identifier']
            report['phone'] = {'name': phone.get('deviceProperties', {}).get('name'),
                'model': phone.get('hardwareProperties', {}).get('marketingName'),
                'os_version': phone.get('deviceProperties', {}).get('osVersionNumber')}
            app = args.receiver.resolve() / 'Omniscient.app'
            report['receiver'] = validate_app(app, phone)
            report['receiver_build'] = json.loads((args.receiver / 'ios-build.json').read_text())
            report['live_stream_required'] = report['receiver_build'].get('receiver_generation') == 16
            if not report['receiver_build'].get('latency_patch_sha256'):
                raise RuntimeError('Receiver lacks source-frame latency patch evidence')
            if args.phone_bench_probe and (not report['receiver_build'].get('bench_patch_sha256')
                    or report['receiver_build'].get('receiver_generation') not in (14, 15, 16)):
                raise RuntimeError('Phone bench needs receiver14 bench patch evidence')
            if args.bench_session_plan:
                sys.path.insert(0, str(args.maya_root / 'scripts/acceptance'))
                from bench import wait_for_machine, ensure_phone_idle
                report['bench_machine_wait_s'] = wait_for_machine(owned_pid=suite.host_process.pid)
                ensure_phone_idle(output)
            device_call(['device', 'install', 'app', '--device', suite.device_id, str(app)], timeout=90)
            if report['receiver_build'].get('receiver_generation') == 16:
                suite.exchange.begin_probe(output, report['frame_latency_run_id'])
                report['phone_frame_trace_initialization'] = {'probe_enabled': True,
                    'probe_run_id': report['frame_latency_run_id'], 'scope': 'Receiver16 resets trace at launch and every segment; live HTTP'}
            else:
                initialize_phone_latency_trace(suite)
            server = shared_http.http_server(suite.exchange)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            phone_env = {'OMNI_BLENDER_RECEIVER_TEST_URL': f'http://{host_ip}:{server.server_port}/receiver',
                'OMNI_BLENDER_RECEIVER_TEST_TOKEN': suite.token, 'OMNI_BLENDER_RECEIVER_TEST_DURATION': str(duration),
                'OMNI_AR_REPLAY_PATH': args.reuse_phone_trace, 'OMNI_AR_REPLAY_REMOVE_OWNED_TRACE': '0',
                'OMNI_MAYA_FRAME_LATENCY_PROBE': '1', 'OMNI_MAYA_FRAME_LATENCY_RUN_ID': report['frame_latency_run_id'],
                'NSUnbufferedIO': 'YES'}
            if args.phone_bench_probe:
                phone_env['OMNI_PHONE_BENCH_PROBE'] = '1'
            launch_command = ['xcrun', 'devicectl', 'device', 'process', 'launch',
                '--device', suite.device_id, '--console', '--timeout', str(duration + 20),
                '--environment-variables', json.dumps(phone_env), BUNDLE]
            if not args.bench_session_plan:
                launch_command.insert(8, '--terminate-existing')
            suite.phone_process = subprocess.Popen(launch_command, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, start_new_session=True)
            def phone_log():
                with (output / 'device-driver.log').open('w') as target:
                    for line in suite.phone_process.stdout:
                        target.write(redact(line)); target.flush()
            threading.Thread(target=phone_log, daemon=True).start()
            suite.wait('phone_network_ready', lambda c, p: p.get('sequence', 0) > 0, timeout=60)
            run_phone(suite, args, modules)
        report['status'] = 'failed' if any(c['status'] == 'failed' for c in report['checks']) else 'passed'
    except (Exception, KeyboardInterrupt) as error:
        report.update(status='failed', error=redact(str(error) or 'Interrupted'))
    finally:
        if suite.phone_process and suite.phone_process.poll() is None:
            try:
                suite.finish_phone()
                if not args.bench_session_plan and report['status'] == 'failed' and not report.get('frame_latency'):
                    bench_module(args.maya_root, 'frame_latency').retain_phone_trace(suite)
            except Exception as error:
                report['cleanup_errors'].append(redact(error))
        if suite.host_process and suite.host_process.poll() is None:
            try:
                command = suite.host('finish')
                suite.wait('owned_c4d_shutdown', lambda c, p: c.get('command_id', 0) >= command
                    and c.get('finished') and not c.get('helper_alive') and not c.get('broker_alive'),
                    timeout=10, require_phone=False)
            except Exception as error:
                report['cleanup_errors'].append(redact(error))
        for process in (suite.phone_process, suite.host_process):
            try:
                stop_owned_group(process)
            except Exception as error:
                report['cleanup_errors'].append(redact(error))
        if not args.bench_session_plan and args.phone_bench_probe and suite.device_id and not (output / 'phone-bench.jsonl').exists():
            try:
                bench_module(args.maya_root, 'phone_bench').retain_bench(suite)
            except Exception as error:
                report['cleanup_errors'].append('Independent phone bench retention: ' + redact(error))
        if not args.bench_session_plan and args.phone_bench_probe and suite.device_id:
            try:
                retain_host_replay_timing(suite, bench_module(args.maya_root, 'recorded_ar'))
            except Exception as error:
                report['cleanup_errors'].append('Host replay timing retention: ' + redact(error))
        if server:
            server.shutdown(); server.server_close()
        for handle in handles:
            handle.close()
        retain_c4d_bug_reports(sandbox.name, output, report)
        try:
            sandbox.cleanup()
        except Exception as error:
            report['cleanup_errors'].append('Disposable prefs cleanup: ' + redact(error))
        (output / 'c4d-command.json').unlink(missing_ok=True)
        c4d_log = output / 'c4d.log'
        assertions = [line for line in c4d_log.read_text(errors='replace').splitlines()
                      if 'failed assertion' in line.lower() or 'uncommitted encoder' in line.lower()] if c4d_log.exists() else []
        report['metal_assertions'] = assertions
        if c4d_log.exists():
            report['checks'].append({'name': 'zero_metal_assertions',
                                    'status': 'failed' if assertions else 'passed', 'count': len(assertions)})
        report['finished_at'] = datetime.now(timezone.utc).isoformat()
        # The shared analyzer's provisional timing check has now been replaced
        # by the independent host join, and all cleanup errors are retained.
        report['status'] = final_status(report)
        write_json(output / 'summary.json', report)
        print('Report: ' + str(output / 'summary.json'), flush=True)
    return 0 if report['status'] == 'passed' and not report['cleanup_errors'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
