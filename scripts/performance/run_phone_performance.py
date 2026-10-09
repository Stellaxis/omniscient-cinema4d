"""Measure an unchanged package with isolated C4D/physical-phone test instrumentation."""
import argparse
from datetime import datetime
import hashlib
import importlib
import json
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'acceptance'))
from archive_support import extract_package


class HostMotion:
    """Optional C4D load through the owned instance's production control UDP port."""
    def __init__(self, port, hz):
        self.port, self.hz = port, hz
        self.sent = 0
        self.error = ''
        self.stop = threading.Event()
        self.thread = None

    def __enter__(self):
        if self.hz:
            if not self.port:
                raise RuntimeError('Missing isolated C4D control port')
            self.thread = threading.Thread(target=self.run, name='c4d-performance-motion', daemon=True)
            self.thread.start()
        return self

    def run(self):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as transport:
                begin = deadline = time.monotonic()
                interval = 1 / self.hz
                while not self.stop.is_set():
                    now = time.monotonic()
                    if now < deadline:
                        self.stop.wait(deadline - now)
                        continue
                    payload = {'type':'cam_fps', 'move':[.15 if int((now-begin)/5)%2 == 0 else -.15,0,0],
                               'look':[0,0], 'moveSpeed':1, 'lookSpeed':1, 'dt':interval}
                    transport.sendto(json.dumps(payload).encode(), ('127.0.0.1', self.port))
                    self.sent += 1
                    deadline += interval
                    if deadline <= now:
                        deadline += (int((now - deadline) / interval) + 1) * interval
        except Exception as error:
            self.error = str(error)

    def __exit__(self, *args):
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=1)
            if self.thread.is_alive():
                raise RuntimeError('Host motion thread did not stop')


def worker_source(source, profile=False):
    replacements = {
        "        self.last_timeline = {}": "        self.last_timeline = {}\n        self.last_presentation = {}\n        self.host_profile = {}\n        self.frame_uniqueness = {'frames':0, 'image_changes':0, 'last_crc':None}\n        self.capture_changed_at = time.monotonic()\n        self.last_capture_count = 0\n        self.startup_capture_trace = []\n        self.startup_capture_begin = None\n        self.startup_trace_saved = False",
        "        elif action == 'finish':": """        elif action == 'performance_config':
            config = {'fps': int(command['fps'])}
            if command.get('receiver_telemetry'):
                config['latency_telemetry_enabled'] = True
            self.runtime._apply_stream_config(config)
            self.runtime.actions.queue_timeline_snapshot(reason='performance_config', force=True)
        elif action == 'finish':""",
        "                  'capture_running': self.runtime.session.viewport_capture.is_running()}": """                  'capture_running': self.runtime.session.viewport_capture.is_running()}
        stats = self.runtime.session.viewport_capture.stats
        result['capture_stats'] = stats.to_dict()
        result['capture_stats']['capture_p95_ms'] = stats.capture_p95_ms()
        result['capture_stats']['capture_max_ms'] = max(stats._capture_ms_ring, default=0)
        import zlib
        result['frame_crc32'] = zlib.crc32(self.runtime.session.viewport_capture._last_good_rgba)
        result['capture_clock'] = {'effective_fps': snapshot.get('diagnostics', {}).get('gauges', {}).get('effective_capture_fps'),
            'suspended': self.runtime._capture_suspended(),
            'helper_reachable': self.runtime._helper_reachable,
            'should_pump': self.runtime._should_pump_capture(),
            'stop_requested': self.runtime._poll_stop.is_set(),
            'main_pending': self.runtime._event_state.pending,
            'main_handling': self.runtime._event_state.handling,
            'capture_thread_alive': bool(self.runtime._capture_thread and self.runtime._capture_thread.is_alive()),
            'poll_thread_alive': bool(self.runtime._poll_thread and self.runtime._poll_thread.is_alive()),
            'mac_activity_active': bool(getattr(getattr(self.runtime, '_capture_activity', None), 'active', False)),
            'worker_capture': self.runtime._use_worker_native_capture()}
        if stats.frames_captured != self.last_capture_count:
            self.last_capture_count = stats.frames_captured
            self.capture_changed_at = time.monotonic()
        if time.monotonic() - self.capture_changed_at >= 1:
            stacks = {}
            for name, thread in (('capture', self.runtime._capture_thread), ('poll', self.runtime._poll_thread)):
                frame = sys._current_frames().get(thread.ident) if thread else None
                stack = []
                while frame and len(stack) < 12:
                    stack.append([Path(frame.f_code.co_filename).name, frame.f_lineno, frame.f_code.co_name])
                    frame = frame.f_back
                stacks[name] = stack
            result['capture_clock']['stalled_stacks'] = stacks
        result['presentation'] = dict(self.last_presentation)
        result['frame_uniqueness'] = dict(self.frame_uniqueness)
        if self.startup_capture_begin is not None and not self.startup_trace_saved and time.monotonic() - self.startup_capture_begin > 15:
            (RUN_DIR / 'startup-capture-trace.json').write_text(json.dumps(self.startup_capture_trace) + chr(10))
            self.startup_trace_saved = True
        result['receiver_metrics'] = dict(self.runtime._last_receiver_latency_metrics or {})
        result['fps_floor'] = self.runtime._target_fps_floor
        result['host_profile'] = {k: {name: value for name, value in record.items() if name != 'samples'}
                                 for k, record in self.host_profile.items()}""",
        "                self.runtime.state_publisher.register_sink(self.on_state)": """                self.runtime.state_publisher.register_sink(self.on_state)
                self.runtime.router.register_handler('latency_report', self.observe_presentation)
                self.install_profile()""",
        "    def on_state(self, payload):": """    def install_profile(self):
        # Count changing native images as well as scheduled video frames. Idle
        # duplicates are normal; continuous 30 Hz motion must refresh the image.
        import zlib
        original_tick = self.runtime.session.viewport_capture.capture_tick
        def observed_frame(*args, **kwargs):
            capture = self.runtime.session.viewport_capture
            before = capture.stats.frames_written
            began_at = time.monotonic()
            try:
                return original_tick(*args, **kwargs)
            finally:
                if capture.stats.frames_written > before:
                    crc = zlib.crc32(capture._last_good_rgba)
                    self.frame_uniqueness['frames'] += 1
                    self.frame_uniqueness['image_changes'] += int(crc != self.frame_uniqueness['last_crc'])
                    self.frame_uniqueness['last_crc'] = crc
                    finished_at = time.monotonic()
                    if self.startup_capture_begin is None:
                        self.startup_capture_begin = began_at
                    if not self.startup_trace_saved and finished_at - self.startup_capture_begin <= 15:
                        self.startup_capture_trace.append({'began_at_monotonic':began_at, 'finished_at_monotonic':finished_at,
                            'finished_at_epoch':time.time(), 'frames_written':capture.stats.frames_written,
                            'capture_ms':capture.stats.last_capture_ms,
                            'capture_activity_active':self.runtime._capture_activity.active})
        self.runtime.session.viewport_capture.capture_tick = observed_frame
        if not PROFILE_HOST:
            return
        targets = ((self.runtime, 'on_main_thread_event'),
                   (self.runtime.actions, '_tick_camera_recording'),
                   (self.runtime.actions, '_insert_camera_record_keyframes'),
                   (self.runtime.actions, '_camera_keyframes'),
                   (self.runtime.actions, '_emit_timeline_state_for_doc'),
                   (self.runtime.actions, '_sync_draw_views'),
                   (self.runtime.actions, 'flush_redraw'),
                   (self.runtime, '_post_main_thread_event'),
                   (self.runtime.session.viewport_capture, 'capture_tick'),
                   (self.runtime.session.viewport_capture, 'capture_tick_native_cached_only'))
        for owner, name in targets:
            original = getattr(owner, name)
            record = {'calls':0, 'total_ms':0.0, 'max_ms':0.0, 'slow_calls':0, 'samples':[]}
            self.host_profile[name] = record
            def observed(*args, _original=original, _record=record, **kwargs):
                started = time.perf_counter()
                try:
                    return _original(*args, **kwargs)
                finally:
                    elapsed = (time.perf_counter() - started) * 1000
                    _record['calls'] += 1
                    _record['total_ms'] += elapsed
                    if elapsed > _record['max_ms']:
                        _record['max_ms'] = elapsed
                        _record['max_at_host'] = time.time()
                    _record['slow_calls'] += int(elapsed >= 16.67)
                    _record['last_ms'] = elapsed
            setattr(owner, name, observed)

        # Distinguish delayed background wakeups from work performed by C4D.
        original_wait = self.runtime._poll_stop.wait
        def observed_wait(timeout=None):
            import threading
            name = 'wait:' + threading.current_thread().name
            record = self.host_profile.setdefault(name, {'calls':0, 'total_ms':0.0,
                'max_ms':0.0, 'slow_calls':0, 'late_calls':0, 'samples':[]})
            started = time.perf_counter()
            try:
                return original_wait(timeout)
            finally:
                elapsed = (time.perf_counter() - started) * 1000
                record['calls'] += 1
                record['total_ms'] += elapsed
                record['last_ms'] = elapsed
                record['last_requested_ms'] = (timeout or 0) * 1000
                late = elapsed - record['last_requested_ms']
                record['late_calls'] += int(late >= 10)
                if elapsed > record['max_ms']:
                    record['max_ms'] = elapsed
                    record['max_at_host'] = time.time()
                record['max_late_ms'] = max(record.get('max_late_ms', 0), late)
        self.runtime._poll_stop.wait = observed_wait

    def observe_presentation(self, payload):
        self.runtime._dispatch_action(payload)
        if payload.get('report_kind') == 'presentation':
            self.last_presentation = {k: payload[k] for k in (
                'frames_presented_total', 'freeze_count_total', 'total_freeze_duration_ms',
                'longest_presentation_gap_ms', 'presentation_expected', 'presentation_source',
                'ongoing_presentation_gap_ms', 'report_sequence', 'observed_at_unix') if k in payload}
            self.last_presentation['received_at_host'] = time.time()

    def on_state(self, payload):""",
    }
    for before, after in replacements.items():
        if source.count(before) != 1:
            raise RuntimeError('Unsupported bundled worker instrumentation point: ' + before[:60])
        source = source.replace(before, after)
    source = 'PROFILE_HOST = ' + repr(profile) + '\n' + source
    compile(source, 'c4d_performance_worker.py', 'exec')
    return source


def presentation_rates(samples):
    """Use counter/report pairs from one receiver clock, avoiding polling jitter."""
    reports = []
    for row in samples:
        report = row['presentation']
        if report.get('received_at_host', 0) < samples[0]['observed_at_host']:
            continue
        if reports and report['report_sequence'] == reports[-1]['report_sequence']:
            continue
        if reports and (report['report_sequence'] <= reports[-1]['report_sequence']
                        or report['observed_at_unix'] <= reports[-1]['observed_at_unix']
                        or report['frames_presented_total'] < reports[-1]['frames_presented_total']):
            raise RuntimeError('Presentation report clock or counters reset')
        reports.append(report)
    if len(reports) < 2:
        raise RuntimeError('Missing fresh presentation reports during phase')
    elapsed = reports[-1]['observed_at_unix'] - reports[0]['observed_at_unix']
    average = (reports[-1]['frames_presented_total'] - reports[0]['frames_presented_total']) / elapsed
    rates = []
    spans = []
    for start in range(len(reports)):
        for end in range(start + 1, len(reports)):
            seconds = reports[end]['observed_at_unix'] - reports[start]['observed_at_unix']
            if seconds >= 5:
                rates.append((reports[end]['frames_presented_total'] - reports[start]['frames_presented_total']) / seconds)
                spans.append(seconds)
                break
    if not rates:
        raise RuntimeError('Missing five-second receiver-clock presentation window')
    return average, min(rates), elapsed, min(spans)


def movement_freshness(samples):
    previous = samples[0]['frame_crc32']
    changed_at = samples[0]['t']
    changes = 0
    longest = 0.0
    for row in samples[1:]:
        longest = max(longest, row['t'] - changed_at)
        if row['frame_crc32'] != previous:
            changes += 1
            changed_at = row['t']
            previous = row['frame_crc32']
    positions = {tuple(row['camera_position']) for row in samples}
    return {'sampled_image_changes': changes, 'longest_unchanged_image_s': longest,
            'sampled_camera_positions': len(positions)}


def image_change_rates(samples):
    counts = [row['frame_uniqueness']['image_changes'] for row in samples]
    if any(b < a for a,b in zip(counts,counts[1:])):
        raise RuntimeError('Native image-change counters reset during measurement')
    elapsed = samples[-1]['t'] - samples[0]['t']
    if elapsed <= 0:
        raise RuntimeError('Invalid native image-change measurement duration')
    windows = []
    end = 0
    for start in range(len(samples)):
        end = max(end,start+1)
        while end < len(samples) and samples[end]['t'] - samples[start]['t'] < 5:
            end += 1
        if end == len(samples):
            break
        windows.append((counts[end]-counts[start]) / (samples[end]['t']-samples[start]['t']))
    if not windows:
        raise RuntimeError('Missing native image-change measurement window')
    return {'average_image_change_fps':(counts[-1]-counts[0])/elapsed,
            'minimum_5s_image_change_fps':min(windows)}


def phase_presentation_gaps(samples):
    """Separate active-phase evidence from a cumulative startup maximum."""
    reports = []
    for row in samples:
        report = row['presentation']
        if not reports or report.get('report_sequence') != reports[-1].get('report_sequence'):
            reports.append(report)
    known_gap = max((float(p.get('ongoing_presentation_gap_ms', 0)) for p in reports), default=0)
    unresolved = 0
    for previous, current in zip(reports, reports[1:]):
        peak = float(current.get('longest_presentation_gap_ms', 0))
        if peak > float(previous.get('longest_presentation_gap_ms', 0)):
            known_gap = max(known_gap, peak)
        count = current.get('freeze_count_total', 0) - previous.get('freeze_count_total', 0)
        duration = current.get('total_freeze_duration_ms', 0) - previous.get('total_freeze_duration_ms', 0)
        if count > 0:
            # One new freeze supplies its exact duration. Multiple freezes
            # supply only a lower bound; retain that measurement ambiguity.
            known_gap = max(known_gap, duration / count)
            unresolved += int(count > 1)
    return {'known_phase_gap_ms': known_gap, 'unresolved_multi_freeze_reports': unresolved,
            'freeze_duration_ms': reports[-1].get('total_freeze_duration_ms', 0)
                                  - reports[0].get('total_freeze_duration_ms', 0)}


def assess_pacing(metrics, fps, profile, require_image_rate=False):
    """Brief jitter warns in practical acceptance; strict diagnostics retain it."""
    failures, warnings = [], []
    minimum = fps * (.95 if profile == 'strict' else .90)
    for key in ('capture', 'presented'):
        if metrics['average_fps'][key] < fps * .97 or metrics['minimum_5s_fps'][key] < minimum:
            failures.append(key + '_fps')
    freeze = metrics['presentation_freezes'] or metrics['decoder_freezes']
    sender_strict = metrics['sender_worst_window_p95_ms'] > 50 or metrics['sender_max_gap_ms'] > 100
    cumulative = metrics['connection_longest_presentation_gap_ms']
    if profile == 'strict':
        if freeze:
            failures.append('freeze')
        if sender_strict:
            failures.append('sender_gap')
        if cumulative > 100:
            failures.append('connection_presentation_gap')
    else:
        gaps = metrics['phase_presentation_gaps']
        if gaps['known_phase_gap_ms'] > 250:
            failures.append('visible_presentation_pause')
        if gaps['freeze_duration_ms'] > metrics['elapsed_s'] * 1000 * .005:
            failures.append('repeated_presentation_hitches')
        if metrics['sender_max_gap_ms'] > 250:
            failures.append('visible_sender_pause')
        if freeze:
            warnings.append('brief_freezes_reported')
        if sender_strict:
            warnings.append('sender_jitter')
        if cumulative > 100:
            warnings.append('cumulative_connection_gap')
        if gaps['unresolved_multi_freeze_reports']:
            warnings.append('individual_freeze_durations_unresolved')
    if require_image_rate:
        fresh = metrics['movement_freshness']
        if fresh['average_image_change_fps'] < fps * .97 or fresh['minimum_5s_image_change_fps'] < minimum:
            failures.append('moving_image_fps')
    return failures, warnings


def summarize(samples, fps, log_path, epoch_start, epoch_end, *, movement=False, require_image_rate=False,
              profile='practical'):
    def count(row, kind):
        if kind == 'capture':
            return row['counters'].get('viewport_frames_written', 0)
        return row['phone'].get('frames_' + kind, 0)
    elapsed = samples[-1]['t'] - samples[0]['t']
    average = {k: (count(samples[-1], k) - count(samples[0], k)) / elapsed
               for k in ('capture', 'received', 'decoded', 'presented')}
    sampled_presented = average['presented']
    presented_average, presented_minimum, presented_span, window_span = presentation_rates(samples)
    average['presented'] = presented_average
    windows = []
    end = 0
    for start in range(len(samples)):
        end = max(end, start + 1)
        while end < len(samples) and samples[end]['t'] - samples[start]['t'] < 5:
            end += 1
        if end == len(samples):
            break
        seconds = samples[end]['t'] - samples[start]['t']
        windows.append({k: (count(samples[end], k) - count(samples[start], k)) / seconds
                        for k in ('capture', 'presented')})
    if not windows or any(v < 0 for v in average.values()):
        raise RuntimeError('Missing measurement window or reset frame counters')
    sender = []
    for line in log_path.read_text().splitlines():
        if 'WebRTCVideoSenderCadence ' not in line:
            continue
        stamp = datetime.fromisoformat(line.split()[0].replace('Z', '+00:00')).timestamp()
        if not epoch_start <= stamp <= epoch_end:
            continue
        rate = re.search(r'targetFps=([\d.]+) sendFps=([\d.]+)', line)
        gaps = re.search(r'sendIntervalMs avg/p95/max=([\d.]+)/([\d.]+)/([\d.]+)', line)
        if rate and gaps:
            sender.append({'target_fps': float(rate[1]), 'fps': float(rate[2]),
                           'p95_ms': float(gaps[2]), 'max_ms': float(gaps[3])})
    if not sender:
        raise RuntimeError('No sender cadence measurements for phase')
    first, last = samples[0], samples[-1]
    freezes = last['presentation']['freeze_count_total'] - first['presentation']['freeze_count_total']
    decoder_freezes = last['phone'].get('freeze_count', 0) - first['phone'].get('freeze_count', 0)
    min_window = {k: min(w[k] for w in windows) for k in ('capture', 'presented')}
    min_window['presented'] = presented_minimum
    max_gap = max(s['presentation']['longest_presentation_gap_ms'] for s in samples)
    failures = []
    if any(tuple(s['size']) != (1280, 720) for s in samples):
        failures.append('resolution_changed')
    for key in ('viewport_frames_dropped', 'viewport_capture_errors', 'viewport_shm_write_errors'):
        if last['counters'].get(key, 0) != first['counters'].get(key, 0):
            failures.append(key)
    freshness = movement_freshness(samples) if movement else {}
    if movement and (freshness['sampled_camera_positions'] < 2 or freshness['sampled_image_changes'] < 2
                     or freshness['longest_unchanged_image_s'] > 2):
        failures.append('moving_image_freshness')
    if require_image_rate:
        freshness.update(image_change_rates(samples))
    metrics = {'elapsed_s': elapsed, 'epoch_start': epoch_start, 'epoch_end': epoch_end,
            'average_fps': average, 'minimum_5s_fps': min_window,
            'sampled_host_average_presented_fps': sampled_presented,
            'presentation_rate_source': 'production_metal_reports_on_receiver_clock',
            'presentation_rate_span_s': presented_span, 'minimum_presentation_window_s': window_span,
            'presentation_freezes': freezes, 'decoder_freezes': decoder_freezes,
            'connection_longest_presentation_gap_ms': max_gap,
            'sender_windows': len(sender), 'sender_fps_min': min(w['fps'] for w in sender),
            'sender_worst_window_p95_ms': max(w['p95_ms'] for w in sender),
            'sender_max_gap_ms': max(w['max_ms'] for w in sender),
            'capture_worst_rolling_p95_ms': max(s['capture_p95_ms'] for s in samples),
            'capture_max_ms': max(s['capture_max_ms'] for s in samples),
            'camera_keyframes_end': last['camera_keyframes'], 'movement_freshness':freshness,
            'phase_presentation_gaps': phase_presentation_gaps(samples),
            'acceptance_profile': profile, 'criteria_failed': failures}
    pacing_failures, warnings = assess_pacing(metrics, fps, profile, require_image_rate)
    metrics['criteria_failed'].extend(pacing_failures)
    metrics['warnings'] = warnings
    return metrics


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fps', type=int, choices=(30, 60), default=30)
    parser.add_argument('--acceptance-profile', choices=('practical', 'strict'), default='practical',
                        help='Practical acceptance or retained strict frame-pacing diagnostics')
    parser.add_argument('--warmup-seconds', type=int, default=20)
    parser.add_argument('--idle-seconds', type=int, default=180)
    parser.add_argument('--motion-seconds', type=int, default=60)
    parser.add_argument('--record-seconds', type=int, default=60)
    parser.add_argument('--profile-host', action='store_true', help='Time C4D functions in the test worker')
    parser.add_argument('--receiver-telemetry', action='store_true',
                        help='Enable existing detailed receiver latency telemetry for investigation')
    parser.add_argument('--sample-stalls', action='store_true',
                        help='Diagnose a stalled owned C4D instance with macOS sample (investigation only)')
    parser.add_argument('--main-thread-capture', action='store_true',
                        help='Investigate native readback with the Execute producer disabled (environment override)')
    parser.add_argument('--host-control-hz', type=int, choices=(0,30,60), default=0,
                        help='Add continuous camera controls through the isolated C4D UDP port during motion/recording')
    parser.add_argument('--ar-input', choices=('none', 'synthetic', 'tracking'), default='none',
                        help='Run continuous phone AR plus joystick: known test poses or the production ARKit tracker')
    parser.add_argument('--production-default', action='store_true', help='Observe package FPS policy without FPS overrides')
    options, remaining = parser.parse_known_args()
    if options.warmup_seconds < 1 or min(options.idle_seconds, options.motion_seconds, options.record_seconds) < 10:
        parser.error('Warmup must be positive and each measured phase must be at least ten seconds')
    total_seconds = options.warmup_seconds + options.idle_seconds + options.motion_seconds + options.record_seconds + 10
    if total_seconds > 9000:
        parser.error('The diagnostic receiver supports at most 9000 benchmark seconds plus setup')
    package_index = remaining.index('--package')
    package = Path(remaining[package_index + 1]).resolve()
    with tempfile.TemporaryDirectory(prefix='c4d-performance-tools-') as temporary:
        plugin, manifest = extract_package(package, Path(temporary) / 'toolkit')
        toolkit = plugin / 'acceptance'
        sys.path.insert(0, str(toolkit))
        base = importlib.import_module('run_phone_acceptance')
        instrumented = worker_source((toolkit / 'c4d_worker.py').read_text(), profile=options.profile_host)
        fixture = Path(temporary) / 'fixture'
        fixture.mkdir()
        (fixture / 'c4d_worker.py').write_text(instrumented)
        base.HERE = fixture
        base.CHECKS = ('c4d_worker_started', 'packaged_runtime', 'phone_connected', 'fresh_native_video',
                       'performance_config', 'idle', 'motion', 'record', 'cooldown', 'owned_shutdown')
        original_popen = base.subprocess.Popen
        test_transport = {}

        def instrumented_popen(command, *args, **kwargs):
            if isinstance(command, list) and any(str(v).startswith('g_prefspath=') for v in command):
                test_transport['port'] = int(kwargs['env']['OMNISCIENT_C4D_CONTROL_UDP_PORT'])
            if isinstance(command, list) and any(str(v).startswith('g_prefspath=') for v in command):
                env = dict(kwargs['env'])
                if not options.production_default:
                    env['OMNISCIENT_C4D_TARGET_FPS'] = str(options.fps)
                    env['OMNISCIENT_C4D_TARGET_FPS_FLOOR'] = str(options.fps)
                if options.main_thread_capture:
                    env['OMNISCIENT_C4D_NATIVE_SCENEHOOK_EXEC_CAPTURE'] = '0'
                    env['OMNISCIENT_C4D_NATIVE_PREFER_CACHE_CAPTURE'] = '0'
                kwargs['env'] = env
            if isinstance(command, list) and '--environment-variables' in command:
                command = list(command)
                index = command.index('--environment-variables') + 1
                env = json.loads(command[index])
                env['OMNI_BLENDER_RECEIVER_TEST_DURATION'] = str(max(900, total_seconds + 120))
                command[index] = json.dumps(env)
            return original_popen(command, *args, **kwargs)

        base.subprocess.Popen = instrumented_popen

        class PerformanceSuite(base.Suite):
            def run(self, installed, startup_timeout):
                (self.output / 'benchmark-tool.py').write_bytes(Path(__file__).read_bytes())
                (self.output / 'instrumented-worker.py').write_text(instrumented)
                self.report.update(scope='Sustained physical-phone performance; unchanged package; disposable three-cube scene',
                    benchmark_tool_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                    instrumented_worker_sha256=hashlib.sha256(instrumented.encode()).hexdigest(),
                    requested_fps=options.fps, fps_floor_override=None if options.production_default else options.fps,
                    production_default=options.production_default, host_profiling=options.profile_host,
                    per_frame_image_crc=True, startup_capture_trace=True, receiver_telemetry=options.receiver_telemetry,
                    native_stall_sampling=options.sample_stalls,
                    native_capture_environment_override=options.main_thread_capture,
                    host_control_hz=options.host_control_hz, ar_input=options.ar_input,
                    durations_s={'warmup':options.warmup_seconds,'idle':options.idle_seconds,
                                 'motion':options.motion_seconds,'record':options.record_seconds,'cooldown':10},
                    acceptance_profile=options.acceptance_profile,
                    criteria={'average_fps_min':options.fps * .97,
                              'minimum_5s_fps':options.fps * (.95 if options.acceptance_profile == 'strict' else .90),
                              'presentation_freezes':0 if options.acceptance_profile == 'strict' else 'warning',
                              'decoder_freezes':0 if options.acceptance_profile == 'strict' else 'warning',
                              'sender_worst_p95_ms':50 if options.acceptance_profile == 'strict' else 'warning above 50',
                              'sender_max_gap_ms':100 if options.acceptance_profile == 'strict' else 250,
                              'connection_presentation_gap_ms':100 if options.acceptance_profile == 'strict' else 'cumulative warning; active-phase limit 250',
                              'freeze_time_fraction_max':None if options.acceptance_profile == 'strict' else .005,
                              'moving_image_average_fps_min':options.fps * .97 if options.host_control_hz or options.ar_input != 'none' else None,
                              'moving_image_minimum_5s_fps':options.fps * (.95 if options.acceptance_profile == 'strict' else .90) if options.host_control_hz or options.ar_input != 'none' else None,
                              'ar_and_joystick_applied_hz_min':10 if options.ar_input != 'none' else None,
                              'moving_image_changes_min':2,'moving_image_gap_s_max':2},
                    note='Cumulative presentation max includes setup/warmup. Practical acceptance warns on brief jitter and fails visible/repeated pauses. Older strict reports remain unchanged.')
                self.wait('c4d_worker_started', lambda c,p:bool(c.get('sequence')), timeout=startup_timeout, require_phone=False)
                command = self.host('start')
                self.wait('packaged_runtime', lambda c,p:c.get('command_id',0) >= command
                    and c.get('session',{}).get('phase')=='running'
                    and Path(c.get('plugin_root',''))==installed
                    and c.get('production_message_plugin_registered')
                    and c.get('worker_timer_drains_stream_actions') is False
                    and set(c.get('runtime_module_paths',{}))=={'runtime','actions'}
                    and all(Path(path).is_relative_to(installed.resolve()) for path in c['runtime_module_paths'].values())
                    and Path(c.get('native',{}).get('loaded_path','')).is_relative_to(installed), require_phone=False)
                state = self.states(require_phone=False)[0]
                self.report['production_event_dispatch'] = {
                    'message_plugin_registered':state['production_message_plugin_registered'],
                    'runtime_module_paths':state['runtime_module_paths'], 'test_timer_drains_actions':False}
                pairing = self.states(require_phone=False)[0]['pairing']['pairing_url']
                command = self.device('connect', pair_url=pairing)
                self.wait('phone_connected', lambda c,p:p.get('command_id',0) >= command and p.get('connected'))
                self.video('fresh_native_video')
                if not options.production_default or options.receiver_telemetry:
                    self.host_id += 1
                    self.host_command_deadline = time.monotonic() + 10
                    base.write_json(self.output/'c4d-command.json', {'token':self.token,'id':self.host_id,
                        'action':'performance_config','fps':options.fps,'receiver_telemetry':options.receiver_telemetry})
                self.wait('performance_config', lambda c,p:c.get('command_id',0)>=self.host_id
                    and c.get('config',{}).get('target_fps')==options.fps
                    and c.get('presentation',{}).get('presentation_source')=='metal_drawable')
                self.sample_phase('warmup', options.warmup_seconds, measured=False)
                self.sample_phase('idle', options.idle_seconds)
                self.sample_phase('motion', options.motion_seconds, movement=True)
                command = self.device('timeline_range', start=0, end=600, end_infinite=True)
                self.wait('', lambda c,p:p.get('command_id',0)>=command and c.get('timeline_end_infinite'))
                command = self.device('record', record_action='start', autoplay=True)
                self.wait('', lambda c,p:p.get('command_id',0)>=command and c.get('recording') and p.get('recording'))
                self.sample_phase('record', options.record_seconds, movement=True)
                command = self.device('record', record_action='stop')
                self.wait('', lambda c,p:p.get('command_id',0)>=command and not c.get('recording'))
                self.sample_phase('cooldown', 10)
                self.finish_device()
                command = self.host('finish')
                self.wait('owned_shutdown', lambda c,p:c.get('command_id',0)>=command and c.get('finished')
                    and not any(c.get(k) for k in ('helper_alive','broker_alive','capture_running','camera_anim_override_active','capture_activity_active')),
                    require_phone=False)
                if any(c['status']=='failed' for c in self.report['checks']):
                    raise RuntimeError('Sustained performance criteria failed; see phase measurements')

            def sample_phase(self, name, duration, movement=False, measured=True):
                phone_motion = bool(movement and options.ar_input != 'none')
                if phone_motion:
                    command = self.device('ar_run', mode=options.ar_input, duration=float(duration+30), joystick=True)
                    self.wait('', lambda c,p:p.get('command_id',0)>=command
                        and p.get('ar_driver_mode')==options.ar_input and c.get('ar_active')
                        and (options.ar_input!='tracking' or p.get('ar_tracking_normal')), timeout=30, hold=1)
                with HostMotion(test_transport.get('port'), options.host_control_hz if movement else 0) as motion:
                    self.host_motion = motion
                    self.stall_samples = []
                    try:
                        self._sample_phase(name, duration, movement, measured)
                        self.wait('', lambda c,p:p.get('command_id',0)>=self.device_command_id, timeout=10)
                    finally:
                        if phone_motion:
                            command = self.device('ar_stop')
                            self.wait('', lambda c,p:p.get('command_id',0)>=command and not p.get('ar_driver_active'), timeout=10)
                        for process in self.stall_samples:
                            try:
                                process.wait(timeout=5)
                            except subprocess.TimeoutExpired:
                                process.terminate()
                                process.wait(timeout=5)

            def _sample_phase(self, name, duration, movement=False, measured=True):
                print('[C4D performance] ' + name + ': ' + str(duration) + 's', flush=True)
                begin = time.monotonic(); epoch_start = time.time(); rows=[]
                next_move=0.0; next_progress=30.0; pending=0; sent_at=0.0
                last_capture = None; capture_changed_at = begin
                while True:
                    c,p=self.states(); elapsed=time.monotonic()-begin
                    captures = c.get('counters', {}).get('viewport_frames_written')
                    if captures != last_capture:
                        last_capture = captures
                        capture_changed_at = time.monotonic()
                    if (options.sample_stalls and len(self.stall_samples) < 2
                            and time.monotonic() - capture_changed_at > .75
                            and not any(process.poll() is None for process in self.stall_samples)):
                        sample_path = self.output / (name + '-stall-' + str(len(self.stall_samples) + 1) + '.sample.txt')
                        self.stall_samples.append(subprocess.Popen(
                            ['sample', str(self.c4d.pid), '2', '2', '-file', str(sample_path)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
                    if self.host_motion.error:
                        raise RuntimeError('Host control load failed: ' + self.host_motion.error)
                    if not p.get('connected') or c.get('health',{}).get('recovery_attempt',0):
                        raise RuntimeError('Connection lost or recovered during ' + name)
                    if c.get('config',{}).get('target_fps')!=options.fps:
                        raise RuntimeError('Target FPS changed during ' + name)
                    observation=c.get('presentation',{})
                    if not observation or time.time()-observation.get('received_at_host',0)>4:
                        raise RuntimeError('Presentation telemetry stalled during ' + name)
                    row={'phase':name,'t':elapsed,'observed_at_host':time.time(),
                         'c4d_observed_at':c.get('observed_at'), 'c4d_sequence':c.get('sequence'), 'counters':c['counters'],
                         'phone':{k:p.get(k,0) for k in ('frames_received','frames_decoded','frames_presented','freeze_count','sequence','packets_lost',
                             'ar_driver_active','ar_driver_mode','ar_input_samples','joystick_input_samples','ar_tracking_normal','ar_sensor_timestamp')},
                         'frame_uniqueness':c.get('frame_uniqueness',{}),
                         'receiver_metrics':c.get('receiver_metrics',{}),
                         'presentation':observation,'capture_p95_ms':c['capture_stats']['capture_p95_ms'],
                         'capture_max_ms':c['capture_stats']['capture_max_ms'],
                         'size':[c['capture_stats']['last_frame_width'],c['capture_stats']['last_frame_height']],
                         'camera_keyframes':c.get('keyframe_count',0), 'host_profile':c.get('host_profile',{}),
                         'frame_crc32':c.get('frame_crc32'), 'capture_clock':c.get('capture_clock',{}),
                         'camera_position':c.get('camera_position'), 'camera_rotation':c.get('camera_rotation'),
                         'ar_applied_samples':c.get('ar_applied_samples',0), 'ar_applied_motion_seq':c.get('ar_applied_motion_seq',0),
                         'fps_applied_samples':c.get('fps_applied_samples',0), 'ar_joystick_yaw':c.get('ar_joystick_yaw',0),
                         'host_controls_sent':self.host_motion.sent}
                    rows.append(row)
                    with (self.output/'performance-samples.jsonl').open('a') as out:
                        out.write(json.dumps(row,separators=(',',':'))+'\n')
                    if elapsed>=duration:break
                    if pending and p.get('command_id',0)<pending and elapsed-sent_at>4:
                        raise RuntimeError('Movement command was not consumed during ' + name)
                    if movement and options.ar_input=='none' and elapsed>=next_move and (not pending or p.get('command_id',0)>=pending):
                        pending=self.device('camera_move',x=.25 if int(elapsed/5)%2==0 else -.25)
                        sent_at=elapsed;next_move=elapsed+.5
                    if elapsed>=next_progress:
                        print('[C4D performance] '+name+': '+str(round(elapsed))+'s',flush=True)
                        next_progress+=30
                    time.sleep(.25)
                if measured:
                    metrics=summarize(rows,options.fps,self.output/'helper.log',epoch_start,time.time(),
                                      movement=movement,require_image_rate=bool(movement and (options.host_control_hz or options.ar_input!='none')),
                                      profile=options.acceptance_profile)
                    if movement and options.host_control_hz:
                        elapsed = rows[-1]['t'] - rows[0]['t']
                        metrics['host_controls_sent_hz'] = (rows[-1]['host_controls_sent']-rows[0]['host_controls_sent']) / elapsed
                        metrics['host_controls_accepted_hz'] = (rows[-1]['counters'].get('control_messages_applied',0)
                            - rows[0]['counters'].get('control_messages_applied',0)) / elapsed
                        if min(metrics['host_controls_sent_hz'], metrics['host_controls_accepted_hz']) < options.host_control_hz * .95:
                            metrics['criteria_failed'].append('host_control_load')
                    if movement and options.ar_input != 'none':
                        elapsed = rows[-1]['t'] - rows[0]['t']
                        metrics['ar_applied_hz'] = (rows[-1]['ar_applied_samples']-rows[0]['ar_applied_samples']) / elapsed
                        metrics['joystick_applied_hz'] = (rows[-1]['fps_applied_samples']-rows[0]['fps_applied_samples']) / elapsed
                        if min(metrics['ar_applied_hz'], metrics['joystick_applied_hz']) < 10:
                            metrics['criteria_failed'].append('continuous_ar_joystick_input')
                        if options.ar_input == 'tracking':
                            metrics['ar_sensor_elapsed_s'] = rows[-1]['phone']['ar_sensor_timestamp']-rows[0]['phone']['ar_sensor_timestamp']
                            if metrics['ar_sensor_elapsed_s'] < elapsed * .9:
                                metrics['criteria_failed'].append('arkit_sensor_progress')
                    status='failed' if metrics['criteria_failed'] else 'passed'
                    self.report['checks'].append({'name':name,'status':status,'metrics':metrics})
                    print('[C4D performance] '+name+': '+status+' '+json.dumps(metrics),flush=True)
                    base.write_json(self.output/'performance-phases.json', [c for c in self.report['checks'] if 'metrics' in c])

        base.Suite=PerformanceSuite
        sys.argv=[sys.argv[0],*remaining]
        try:
            result = base.main()
            output = Path(remaining[remaining.index('--output-dir') + 1]).resolve()
            report_path = output / 'summary.json'
            if report_path.exists():
                report = json.loads(report_path.read_text())
                lines = ['# C4D phone performance: ' + report['status'], '',
                    'Exact supplied package; isolated disposable three-cube scene; 1280×720 native color. '
                    'Production Metal presentation reports use the receiver clock. Camera movement is approximately '
                    '2 Hz; an optional loopback control load stresses C4D independently. '
                    'Continuous AR tracking, depth and complex scenes require separate qualification.', '',
                    'Extra C4D loopback control load: ' + str(report.get('host_control_hz',0)) + ' Hz.', '',
                    'Package SHA-256: `' + report.get('package_sha256', 'unavailable') + '`', '',
                    '| Phase | Capture fps | Presented fps | Minimum presented fps | Sender max gap ms | Result |',
                    '|---|---:|---:|---:|---:|---|']
                for check in report['checks']:
                    metrics = check.get('metrics')
                    if metrics:
                        lines.append('| {name} | {capture:.2f} | {presented:.2f} | {minimum:.2f} | {gap:.2f} | {status} |'.format(
                            name=check['name'], capture=metrics['average_fps']['capture'],
                            presented=metrics['average_fps']['presented'], minimum=metrics['minimum_5s_fps']['presented'],
                            gap=metrics['sender_max_gap_ms'], status=check['status']))
                lines += ['', *['- ' + c['name'] + ': ' + c['status'] for c in report['checks']]]
                if report.get('error'):
                    lines += ['', 'Failure: ' + report['error']]
                if report.get('cleanup_errors'):
                    lines += ['', 'Cleanup: ' + '; '.join(report['cleanup_errors'])]
                else:
                    lines += ['', 'Owned cleanup completed without errors.']
                (output / 'summary.md').write_text('\n'.join(lines) + '\n')
            return result
        finally:base.subprocess.Popen=original_popen


if __name__=='__main__':
    raise SystemExit(main())
