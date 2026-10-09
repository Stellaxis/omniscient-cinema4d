"""Run an exact packaged C4D build against one physical diagnostic iOS receiver."""
from __future__ import annotations
import argparse
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import plistlib
import secrets
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timezone
from archive_support import extract_package
from device_support import BUNDLE, device_call, redact, select_phone, stop_owned, validate_app

HERE = Path(__file__).resolve().parent
CHECKS = ['c4d_worker_started', 'packaged_runtime', 'native_single_image_binding', 'phone_connected', 'fresh_native_video', 'protocol_capabilities',
          'lens_control', 'camera_control', 'timeline_seek', 'timeline_snapshot_request',
          'timeline_range', 'record_no_autoplay', 'record_keyframes', 'adaptive_recording',
          'controls_only', 'controls_only_camera', 'controls_only_resume_video',
          'viewport_pause_resume', 'disconnect_reconnect', 'owned_shutdown']
PARITY_CHECKS = ['parity_driver', 'viewport_mode_viewport', 'viewport_mode_camera', 'viewport_modes_video',
                'render_mode_rendered', 'render_mode_solid', 'render_modes_video', 'camera_control_y',
                'camera_control_z', 'camera_rotation', 'touch_orbit', 'touch_pan', 'touch_dolly',
                'adaptive_navigation', 'stabilization', 'ar_camera_motion',
                'continuous_ar', 'ar_joystick_overlap', 'ar_joystick_release', 'ar_scene_playback',
                'ar_recording_overlap', 'camera_keyed_playback_authority', 'arkit_tracking_overlap',
                'scan_anchor', 'scan_create', 'scan_update', 'scan_remove', 'scan_reset']


def write_json(path, value):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, indent=2) + '\n')
    temporary.replace(path)


def lan_ip():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as channel:
        channel.connect(('1.1.1.1', 80))
        return channel.getsockname()[0]


def udp_port():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as channel:
        channel.bind(('127.0.0.1', 0))
        return channel.getsockname()[1]


class Exchange:
    def __init__(self, token, output):
        self.token = token
        self.output = output
        self.lock = threading.Lock()
        self.phone = {}
        self.command = {'id': 0}
        self.contact = 0.0

    def update(self, payload):
        if not isinstance(payload, dict) or not secrets.compare_digest(str(payload.get('token', '')), self.token):
            return None
        sequence = payload.get('sequence')
        if not isinstance(sequence, int) or isinstance(sequence, bool) or sequence <= 0:
            return None
        with self.lock:
            if sequence <= self.phone.get('sequence', 0):
                return None
            self.phone = {k: v for k, v in payload.items() if k != 'token'}
            self.contact = time.monotonic()
            with (self.output / 'phone-observations.jsonl').open('a') as log:
                log.write(redact(json.dumps(self.phone, separators=(',', ':'))) + '\n')
            return dict(self.command)

    def send(self, action, **fields):
        with self.lock:
            self.command = {'id': self.command['id'] + 1, 'action': action, **fields}
            return self.command['id']

    def state(self):
        with self.lock:
            return dict(self.phone), self.contact


def http_server(exchange):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if self.path != '/receiver' or not 0 < length <= 32768:
                    self.send_error(400)
                    return
                self.connection.settimeout(4)
                reply = exchange.update(json.loads(self.rfile.read(length)))
                if reply is None:
                    self.send_error(403)
                    return
                body = json.dumps(reply).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                if hasattr(exchange, 'mark_delivered'):
                    exchange.mark_delivered(reply['id'])
            except (ValueError, OSError, TypeError):
                self.send_error(400)
    server = ThreadingHTTPServer(('0.0.0.0', 0), Handler)
    server.daemon_threads = True
    return server


class Suite:
    def __init__(self, output, token, exchange, c4d, phone_process, report):
        self.output, self.token, self.exchange = output, token, exchange
        self.c4d, self.phone_process, self.report = c4d, phone_process, report
        self.host_id = 0
        self.host_command_deadline = 0.0
        self.device_command_id = 0
        self.device_command_action = None

    def states(self, *, require_phone=True):
        if self.c4d.poll() is not None:
            raise RuntimeError('Owned C4D process exited; inspect c4d.log')
        path = self.output / 'c4d-state.json'
        c4d_state = json.loads(path.read_text()) if path.exists() else {}
        if c4d_state.get('error'):
            raise RuntimeError(c4d_state['error'])
        bootstrap = self.output / 'worker-bootstrap.json'
        if not c4d_state and bootstrap.exists():
            boot = json.loads(bootstrap.read_text())
            if boot.get('stage') in ('import_failed', 'registration_failed'):
                raise RuntimeError('C4D test worker: ' + boot.get('error', boot['stage']))
        waiting_for_host = (c4d_state.get('command_id', 0) < self.host_id
                            and time.monotonic() < self.host_command_deadline)
        if c4d_state and not waiting_for_host and time.time() - c4d_state.get('observed_at', 0) > 5:
            raise RuntimeError('C4D main-thread observations stalled for more than five seconds')
        phone, contact = self.exchange.state()
        if require_phone:
            if self.phone_process is not None and self.phone_process.poll() is not None:
                raise RuntimeError('Diagnostic phone process exited; inspect device-driver.log')
            if phone.get('error'):
                raise RuntimeError('Phone receiver: ' + str(phone['error']))
            # The diagnostic receiver retries bounded HTTP exchanges and
            # stops itself after twelve seconds without contact. Allow that
            # retry to complete; stream freshness has separate tighter checks.
            if phone and time.monotonic() - contact > 14:
                raise RuntimeError('Phone diagnostic observations stalled for more than fourteen seconds')
        return c4d_state, phone

    def wait(self, name, predicate, *, timeout=45, hold=0, require_phone=True):
        print('[C4D phone] ' + name, flush=True)
        begin = time.monotonic()
        stable = None
        last = ({}, {})
        try:
            while time.monotonic() - begin < timeout:
                last = self.states(require_phone=require_phone)
                if predicate(*last):
                    stable = time.monotonic() if stable is None else stable
                    if time.monotonic() - stable >= hold:
                        if name:
                            self.report['checks'].append({'name': name, 'status': 'passed',
                                'elapsed_s': round(time.monotonic() - begin, 3), 'c4d': last[0], 'phone': last[1]})
                        return last
                else:
                    stable = None
                time.sleep(0.2)
            raise RuntimeError('Timed out waiting for ' + name)
        except Exception as error:
            if name:
                self.report['checks'].append({'name': name, 'status': 'failed', 'error': redact(error),
                                             'c4d': last[0], 'phone': last[1]})
            raise

    def host(self, action):
        self.host_id += 1
        # The production start call synchronously waits for the helper socket
        # and its acknowledgement. Allow that bounded command to complete.
        self.host_command_deadline = time.monotonic() + (45 if action == 'start' else 10)
        write_json(self.output / 'c4d-command.json', {'token': self.token, 'id': self.host_id, 'action': action})
        return self.host_id

    def device(self, action, **fields):
        phone, _ = self.exchange.state()
        if phone.get('command_id', 0) < self.device_command_id:
            raise RuntimeError('Previous phone command is not acknowledged; wait before sending ' + action)
        self.device_command_id = self.exchange.send(action, **fields)
        self.device_command_action = action
        return self.device_command_id

    def finish_device(self):
        """Cancel pending test input once; cleanup must not send finish twice."""
        if self.device_command_action != 'finish':
            self.device_command_id = self.exchange.send('finish')
            self.device_command_action = 'finish'
        return self.device_command_id

    def video(self, name):
        baseline = {}
        def fresh(c, p):
            ready = (p.get('connected') and not p.get('tearing_down') and p.get('has_track')
                     and p.get('renderer_attached') and p.get('player_ready_sent')
                     and p.get('renderer_path') == 'rtc_metal' and c.get('viewport_source') == 'native'
                     and c.get('viewport_luma', 0) > 0.001)
            counts = [p.get(k, 0) for k in ('frames_received', 'frames_decoded', 'frames_presented')]
            if not ready:
                baseline.clear()
                return False
            if not baseline or any(a < b for a, b in zip(counts, baseline['counts'])):
                baseline.update(counts=counts, sequence=p.get('sequence', 0))
                return False
            return p.get('sequence', 0) > baseline['sequence'] and all(a >= b + 10 for a, b in zip(counts, baseline['counts']))
        return self.wait(name, fresh, timeout=60, hold=2)

    def run(self, plugin, startup_timeout):
        self.wait('c4d_worker_started', lambda c, p: bool(c.get('sequence')), timeout=startup_timeout, require_phone=False)
        command = self.host('start')
        self.wait('packaged_runtime', lambda c, p: c.get('command_id', 0) >= command
            and c.get('session', {}).get('phase') == 'running'
            and Path(c.get('plugin_root', '')) == plugin
            and c.get('production_message_plugin_registered')
            and c.get('worker_timer_drains_stream_actions') is False
            and set(c.get('runtime_module_paths', {})) == {'runtime', 'actions'}
            and all(Path(path).is_relative_to(plugin.resolve()) for path in c['runtime_module_paths'].values())
            and Path(c.get('helper_path', '')).is_relative_to(plugin)
            and Path(c.get('native', {}).get('loaded_path', '')).is_relative_to(plugin),
            require_phone=False)
        state = self.states(require_phone=False)[0]
        self.report['production_event_dispatch'] = {
            'message_plugin_registered': state['production_message_plugin_registered'],
            'runtime_module_paths': state['runtime_module_paths'], 'test_timer_drains_actions': False}
        expected_native = (plugin / 'native_plugin/omniscient_c4d_bridge/omniscient_c4d_bridge.xlib').resolve()
        def verified_native_binding(c, _p):
            native = c.get('native', {})
            images = native.get('loaded_bridge_images', [])
            return (native.get('available') and native.get('bound_from_loaded_module')
                    and not native.get('bound_from_process_image')
                    and Path(native.get('loaded_path', '')).resolve() == expected_native
                    and len(images) == 1 and Path(images[0]).resolve() == expected_native)
        self.wait('native_single_image_binding', verified_native_binding, require_phone=False)
        native = self.states(require_phone=False)[0]['native']
        self.report['native_binding'] = {key: native[key] for key in (
            'loaded_path', 'loaded_bridge_images', 'bound_from_loaded_module', 'bound_from_process_image')}
        pairing = self.states(require_phone=False)[0]['pairing']['pairing_url']
        command = self.device('connect', pair_url=pairing)
        self.wait('phone_connected', lambda c, p: p.get('command_id', 0) >= command and p.get('connected'))
        self.video('fresh_native_video')
        self.wait('protocol_capabilities', lambda c, p: p.get('protocol_version') == 1
            and p.get('supports_controls_only') and p.get('supports_viewport_pause')
            and not p.get('requires_addon_update') and p.get('timeline_sequence', 0) > 0)
        command = self.device('timeline_range', start=0, end=120, end_infinite=False)
        self.wait('timeline_range', lambda c, p: p.get('command_id', 0) >= command
            and c.get('timeline_start') == p.get('timeline_start') == 0
            and c.get('timeline_end') == p.get('timeline_end') == 120
            and not c.get('timeline_end_infinite') and not p.get('timeline_end_infinite'))
        command = self.device('focal_length', mm=50)
        self.wait('lens_control', lambda c, p: p.get('command_id', 0) >= command
            and abs(c.get('focal_length', 0) - 50) < 0.01 and p.get('focal_length') == 50)
        before = self.states()[0]['camera_position']
        untouched = before[1:]
        command = self.device('camera_move', x=1.0)
        self.wait('camera_control', lambda c, p: p.get('command_id', 0) >= command
            and abs(c.get('camera_position', before)[0] - before[0]) > 0.1
            and sum((a-b)**2 for a,b in zip(c.get('camera_position', before)[1:],untouched)) < .0001)
        if self.report.get('extended_parity'):
            self.extended_controls()
        command = self.device('timeline', timeline_action='set_frame', frame=20)
        self.wait('timeline_seek', lambda c, p: p.get('command_id', 0) >= command
            and c.get('frame') == 20 and p.get('timeline_frame') == 20)
        # Seeking can itself request recovery. The production iOS policy has a
        # 1.5 s request cooldown; wait for two quiet seconds before testing a
        # second explicit request rather than treating suppression as failure.
        request_count = [self.states()[1].get('timeline_requests', 0)]
        def requests_quiet(c, p):
            current = p.get('timeline_requests', 0)
            if current != request_count[0]:
                request_count[0] = current
                return False
            return p.get('connected')
        self.wait('', requests_quiet, hold=2, timeout=20)
        before = self.states()[1].get('timeline_requests', 0)
        before_sequence = self.states()[0].get('timeline', {}).get('sequence', 0)
        command = self.device('snapshot')
        self.wait('timeline_snapshot_request', lambda c, p: p.get('command_id', 0) >= command
            and p.get('timeline_requests', 0) > before
            and c.get('requested_timeline', {}).get('snapshot_reason') == 'device_acceptance'
            and c.get('requested_timeline', {}).get('sequence', 0) > before_sequence
            and p.get('timeline_sequence', 0) >= c.get('requested_timeline', {}).get('sequence', 1))
        command = self.device('record', record_action='start', autoplay=False)
        self.wait('record_no_autoplay', lambda c, p: p.get('command_id', 0) >= command
            and c.get('recording') and p.get('recording')
            and not c.get('playing') and not p.get('timeline_playing'))
        # A new take replaces the previous camera tracks, matching Blender.
        # Compare subsequent keys with this take, not with the old take.
        before = self.states()[0].get('keyframe_count', 0)
        before_position = self.states()[0]['camera_position']
        command = self.device('camera_move', x=-1.0)
        self.wait('record_keyframes', lambda c, p: p.get('command_id', 0) >= command
            and c.get('keyframe_count', 0) > before
            and c.get('transform_keyframe_count', 0) > 0 and p.get('keyframe_count', 0) > before
            and sum((a - b) ** 2 for a, b in zip(c.get('camera_position', before_position), before_position)) > 0.01)
        self.device('record', record_action='stop')
        self.wait('', lambda c, p: not c.get('recording') and not p.get('recording'))
        command = self.device('timeline_range', start=0, end=22, end_infinite=True)
        self.wait('', lambda c, p: p.get('command_id', 0) >= command
            and c.get('timeline_end_infinite') and p.get('timeline_end_infinite'))
        self.device('record', record_action='start', autoplay=True)
        self.wait('adaptive_recording', lambda c, p: c.get('recording') and p.get('recording')
            and c.get('playing') and p.get('timeline_playing')
            and c.get('frame', 0) > 22 and p.get('timeline_frame', 0) > 22
            and c.get('timeline_end', 0) > 22 and p.get('timeline_end', 0) > 22
            and c.get('timeline_end_infinite') and p.get('timeline_end_infinite'), hold=1)
        self.device('record', record_action='stop')
        self.wait('', lambda c, p: not c.get('recording') and not p.get('recording'))
        command = self.device('timeline_range', start=0, end=600, end_infinite=False)
        self.wait('', lambda c, p: p.get('command_id', 0) >= command
            and c.get('timeline_end') == p.get('timeline_end') == 600
            and not c.get('timeline_end_infinite') and not p.get('timeline_end_infinite'))
        command = self.device('controls_only', enabled=True)
        self.wait('', lambda c, p: p.get('command_id', 0) >= command and p.get('controls_only')
            and c.get('config', {}).get('viewport_enabled') is False and not c.get('capture_activity_active'))
        base = self.states()[0]
        written = base.get('counters', {}).get('viewport_frames_written', 0)
        native_updates = base.get('native', {}).get('perf_counters', {}).get('cache_publish_updates', 0)
        native_attempts = base.get('counters', {}).get('viewport_native_frames_attempted', 0)
        recoveries = base.get('health', {}).get('recovery_attempt', 0)
        self.wait('controls_only', lambda c, p: p.get('connected') and p.get('controls_only')
            and c.get('counters', {}).get('viewport_frames_written', 0) == written
            and c.get('native', {}).get('perf_counters', {}).get('cache_publish_updates', 0) == native_updates
            and c.get('counters', {}).get('viewport_native_frames_attempted', 0) == native_attempts
            and not c.get('capture_activity_active')
            and c.get('health', {}).get('recovery_attempt', 0) == recoveries, hold=4)
        before = self.states()[0]['camera_position']
        command = self.device('camera_move', x=1.0)
        self.wait('controls_only_camera', lambda c, p: p.get('command_id', 0) >= command
            and sum((a - b) ** 2 for a, b in zip(c.get('camera_position', before), before)) > 0.01
            and c.get('camera_anim_override_active') and c.get('camera_tracks_disabled', 0) > 0, hold=2)
        self.device('controls_only', enabled=False)
        self.wait('', lambda c, p: not p.get('controls_only') and c.get('config', {}).get('viewport_enabled'))
        self.video('controls_only_resume_video')
        self.device('viewport_pause', enabled=True)
        self.wait('', lambda c, p: p.get('viewport_paused') and not c.get('capture_activity_active'))
        self.device('viewport_pause', enabled=False)
        self.wait('', lambda c, p: not p.get('viewport_paused'))
        self.video('viewport_pause_resume')
        self.device('disconnect')
        self.wait('', lambda c, p: not p.get('connected') and not p.get('tearing_down'))
        self.device('connect', pair_url=pairing)
        self.video('disconnect_reconnect')
        self.finish_device()
        command = self.host('finish')
        self.wait('owned_shutdown', lambda c, p: c.get('command_id', 0) >= command
            and c.get('finished') and not c.get('helper_alive') and not c.get('broker_alive')
            and not c.get('capture_running') and not c.get('camera_anim_override_active')
            and not c.get('capture_activity_active')
            and c.get('camera_tracks_disabled') == 0, require_phone=False)

    def extended_controls(self):
        self.wait('parity_driver', lambda c, p: p.get('parity_driver_version', 0) >= 3, timeout=5)
        for mode in ('viewport', 'camera'):
            command = self.device('viewport_mode', mode=mode)
            self.wait('viewport_mode_' + mode, lambda c, p: p.get('command_id', 0) >= command
                and c.get('capture_mode') == p.get('capture_mode') == mode
                and c.get('camera_linked') is (mode == 'camera'))
        self.video('viewport_modes_video')
        snapshot = self.host('frame_snapshot')
        self.wait('', lambda c, p: c.get('command_id', 0) >= snapshot)
        for mode in ('rendered', 'solid'):
            command = self.device('render_mode', mode=mode)
            self.wait('render_mode_' + mode, lambda c, p: p.get('command_id', 0) >= command
                and c.get('render_mode') == p.get('render_mode') == mode
                and c.get('timeline', {}).get('render_mode') == mode
                and c.get('render_textures') is (mode == 'rendered')
                and c.get('render_hq') is (mode == 'rendered'))
            # Allow the guarded native producer to refresh before preserving
            # one pre-encode image for visual review of each shading mode.
            self.wait('', lambda c, p: c.get('render_mode') == mode, hold=2)
            snapshot = self.host('frame_snapshot')
            self.wait('', lambda c, p: c.get('command_id', 0) >= snapshot)
        self.video('render_modes_video')
        # Wire axes match Blender: X=right, Y=forward, Z=up.
        # C4D is Y-up, so Y input changes world Z and Z input changes world Y.
        for axis, index in (('y', 2), ('z', 1)):
            before = self.states()[0]['camera_position']
            command = self.device('camera_move', **{axis:1.0})
            self.wait('camera_control_' + axis, lambda c, p: p.get('command_id', 0) >= command
                and abs(c.get('camera_position', before)[index] - before[index]) > .1)
        before = self.states()[0]['camera_rotation']
        position = self.states()[0]['camera_position']
        command = self.device('camera_move', yaw=.5, pitch=.25)
        self.wait('camera_rotation', lambda c, p: p.get('command_id', 0) >= command
            and sum((a-b)**2 for a,b in zip(c.get('camera_rotation', before), before)) > .0001
            and sum((a-b)**2 for a,b in zip(c.get('camera_position', position), position)) < .0001)
        for name, fields in (('touch_orbit', {'yaw':.25,'pitch':.1}),
                             ('touch_pan', {'x':.1,'z':.1}), ('touch_dolly', {'y':.1}),
                             ('adaptive_navigation', {'x':.1,'move_mode':'adaptive','move_multiplier':2.0})):
            before = self.states()[0]['camera_position']
            command = self.device('camera_move', input_mode='touch' if name.startswith('touch_') else 'joystick', **fields)
            self.wait(name, lambda c,p:p.get('command_id',0)>=command
                and sum((a-b)**2 for a,b in zip(c.get('camera_position',before),before)) > .01)
        for version, enabled in ((1, True), (2, False)):
            command = self.device('stabilization', version=version, enabled=enabled)
            self.wait('', lambda c, p: p.get('command_id', 0) >= command
                and c.get('stabilization') == {'version':version, 'rotation':enabled, 'translation':enabled})
        command = self.device('stabilization', version=1, enabled=True)
        self.wait('stabilization', lambda c, p: p.get('command_id', 0) >= command
            and c.get('stabilization') == {'version':2, 'rotation':False, 'translation':False}, hold=1)
        command = self.device('ar_motion', translation_x=0.0)
        self.wait('', lambda c, p: p.get('command_id', 0) >= command and c.get('motion_origin_id') == 12345)
        before = self.states()[0]['camera_position']
        command = self.device('ar_motion', translation_x=.1)
        self.wait('ar_camera_motion', lambda c, p: p.get('command_id', 0) >= command
            and sum((a-b)**2 for a,b in zip(c.get('camera_position', before), before)) > .01)
        self.combined_ar_controls()
        command = self.device('scan', scan_action='anchor')
        self.wait('scan_anchor', lambda c, p: p.get('command_id', 0) >= command and c.get('scan_anchor_id') == 12345)
        command = self.device('scan', scan_action='create')
        self.wait('scan_create', lambda c, p: p.get('command_id', 0) >= command and len(c.get('scans', [])) == 1
            and c['scans'][0]['points'] == 3 and c['scans'][0]['polygons'] == 1)
        extent = self.states()[0]['scans'][0]['extent']
        command = self.device('scan', scan_action='update')
        self.wait('scan_update', lambda c, p: p.get('command_id', 0) >= command and len(c.get('scans', [])) == 1
            and abs(c['scans'][0]['extent'] - 2 * extent) < .01)
        command = self.device('scan', scan_action='remove')
        self.wait('scan_remove', lambda c, p: p.get('command_id', 0) >= command and c.get('scans') == [])
        command = self.device('scan', scan_action='create')
        self.wait('', lambda c, p: p.get('command_id', 0) >= command and len(c.get('scans', [])) == 1)
        command = self.device('scan', scan_action='reset')
        self.wait('scan_reset', lambda c, p: p.get('command_id', 0) >= command and c.get('scans') == [])
        # Start later recording checks from a fresh FPS/AR input origin.
        command = self.device('viewport_mode', mode='camera')
        self.wait('', lambda c, p: p.get('command_id', 0) >= command and c.get('capture_mode') == 'camera')

    def combined_ar_controls(self):
        def live(name, *, joystick=False, playing=False, recording=False, physical=False):
            before, phone = self.states()
            def advanced(c, p):
                pose_changed = (sum((a-b)**2 for a,b in zip(c.get('camera_rotation', []), before['camera_rotation'])) > .000001
                                or sum((a-b)**2 for a,b in zip(c.get('camera_position', []), before['camera_position'])) > .001)
                return (p.get('ar_driver_active') and c.get('ar_active')
                        and c.get('ar_applied_samples', 0) >= before.get('ar_applied_samples', 0) + 30
                        and c.get('ar_applied_motion_seq', 0) > before.get('ar_applied_motion_seq', 0)
                        and p.get('frames_presented', 0) >= phone.get('frames_presented', 0) + 50
                        and pose_changed and c.get('playing') is playing and c.get('recording') is recording
                        and (not playing or c.get('frame') != before.get('frame'))
                        and (not joystick or (c.get('fps_applied_samples', 0) >= before.get('fps_applied_samples', 0) + 20
                             and p.get('joystick_input_samples', 0) >= phone.get('joystick_input_samples', 0) + 20))
                        and (not recording or c.get('transform_keyframe_count', 0) > before.get('transform_keyframe_count', 0) + 10)
                        and (not physical or (p.get('ar_tracking_normal')
                             and p.get('ar_sensor_timestamp', 0) > phone.get('ar_sensor_timestamp', 0) + .5)))
            self.wait(name, advanced, timeout=20, hold=1)

        command = self.device('ar_run', mode='synthetic', duration=90.0, joystick=False)
        self.wait('', lambda c,p:p.get('command_id',0)>=command and p.get('ar_driver_mode')=='synthetic')
        live('continuous_ar')
        command = self.device('ar_joystick', enabled=True)
        self.wait('', lambda c,p:p.get('command_id',0)>=command and p.get('ar_joystick_enabled'))
        live('ar_joystick_overlap', joystick=True)
        command = self.device('ar_joystick', enabled=False)
        self.wait('', lambda c,p:p.get('command_id',0)>=command and not p.get('ar_joystick_enabled'))
        before, phone = self.states()
        self.wait('ar_joystick_release', lambda c,p:c.get('ar_active')
            and c.get('ar_applied_samples',0)>before.get('ar_applied_samples',0)+30
            and abs(c.get('ar_joystick_yaw',0)-before.get('ar_joystick_yaw',0))<.00001
            and p.get('frames_presented',0)>phone.get('frames_presented',0)+50, timeout=15, hold=1)
        command = self.device('timeline', timeline_action='play')
        self.wait('', lambda c,p:p.get('command_id',0)>=command and c.get('playing') and p.get('timeline_playing'))
        live('ar_scene_playback', playing=True)
        command = self.device('ar_joystick', enabled=True)
        self.wait('', lambda c,p:p.get('command_id',0)>=command and p.get('ar_joystick_enabled'))
        command = self.device('timeline_range', start=0, end=120, end_infinite=True)
        self.wait('', lambda c,p:p.get('command_id',0)>=command and c.get('timeline_end_infinite'))
        command = self.device('record', record_action='start', autoplay=True)
        self.wait('', lambda c,p:p.get('command_id',0)>=command and c.get('recording'))
        live('ar_recording_overlap', joystick=True, playing=True, recording=True)
        command = self.device('ar_stop')
        self.wait('', lambda c,p:p.get('command_id',0)>=command and not p.get('ar_driver_active'))
        command = self.device('record', record_action='stop')
        self.wait('', lambda c,p:p.get('command_id',0)>=command and not c.get('recording') and not c.get('playing'))
        # Preserve the take but seek inside its dense camera keys. Late live
        # packets must not replace the recorded camera during playback.
        keys = self.states()[0]['timeline'].get('camera_transform_keyframe_frames', [])
        dense = next((f for f in keys if f+1 in keys), None)
        if dense is None:
            raise RuntimeError('Combined AR recording did not produce adjacent camera keys')
        command = self.device('timeline', timeline_action='set_frame', frame=dense)
        self.wait('', lambda c,p:p.get('command_id',0)>=command and c.get('frame')==dense)
        command = self.device('timeline', timeline_action='play')
        self.wait('', lambda c,p:p.get('command_id',0)>=command and c.get('playing'))
        before = self.states()[0]
        command = self.device('camera_move', x=1.0)
        self.wait('camera_keyed_playback_authority', lambda c,p:p.get('command_id',0)>=command
            and c.get('timeline',{}).get('camera_transform_playback_authority')
            and not c.get('camera_anim_override_active') and c.get('camera_tracks_disabled')==0
            and c.get('fps_applied_samples',0)==before.get('fps_applied_samples',0), timeout=8)
        command = self.device('timeline', timeline_action='pause')
        self.wait('', lambda c,p:p.get('command_id',0)>=command and not c.get('playing'))
        if self.report.get('physical_ar_deferred'):
            self.report['checks'].append({'name':'arkit_tracking_overlap', 'status':'deferred',
                'reason':'Phone camera positioning is unavailable; known-trajectory overlap is tested separately.'})
            return
        command = self.device('ar_run', mode='tracking', duration=30.0, joystick=True)
        self.wait('', lambda c,p:p.get('command_id',0)>=command and p.get('ar_tracking_normal'), timeout=25)
        live('arkit_tracking_overlap', joystick=True, physical=True)
        command = self.device('ar_stop')
        self.wait('', lambda c,p:p.get('command_id',0)>=command and not p.get('ar_driver_active') and not p.get('ar_tracking'))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--package', required=True, type=Path)
    parser.add_argument('--ios-app', required=True, type=Path)
    parser.add_argument('--ios-build-evidence', type=Path)
    parser.add_argument('--device-name', default='iPhone 13')
    parser.add_argument('--c4d', type=Path, default=Path('/Applications/Maxon Cinema 4D 2026/Cinema 4D.app/Contents/MacOS/Cinema 4D'))
    parser.add_argument('--host-ip')
    parser.add_argument('--output-dir', required=True, type=Path)
    parser.add_argument('--startup-timeout', type=int, default=120)
    parser.add_argument('--extended-parity', action='store_true',
                        help='Also test viewport/shading, all-axis controls, continuous AR overlap, physical ARKit and synthetic meshes')
    parser.add_argument('--defer-physical-ar', action='store_true',
                        help='Run extended desk-phone checks and explicitly defer the real ARKit positioning check')
    parser.add_argument('--core-modules-only', action='store_true',
                        help='Use built-in C4D modules and this package, excluding application-folder plugins')
    args = parser.parse_args()
    if args.defer_physical_ar and not args.extended_parity:
        parser.error('--defer-physical-ar requires --extended-parity')
    output = args.output_dir.resolve()
    if output.exists():
        parser.exit(1, 'Use a fresh output directory for every attempt\n')
    output.mkdir(parents=True, mode=0o700)
    report = {'status': 'running', 'started_at': datetime.now(timezone.utc).isoformat(), 'checks': [],
              'scope': 'macOS arm64/C4D 2026; physical receiver and applied host controls; native color only'}
    report['application_plugins_disabled'] = args.core_modules_only
    report['extended_parity'] = args.extended_parity
    report['physical_ar_deferred'] = args.defer_physical_ar
    report['ar_scan_inputs'] = ('known synthetic AR trajectory/meshes over production channels; '
        + ('production ARKit positioning deferred' if args.defer_physical_ar else 'separate production ARKit+joystick run')
        if args.extended_parity else 'not exercised')
    report['package_module_path_override'] = False
    report['acceptance_runner_sha256'] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    c4d = phone_process = server = suite = None
    token = secrets.token_hex(32)
    transport = tempfile.TemporaryDirectory(prefix='c4d-phone-')
    handles = []
    try:
        saved_package = output / 'package.zip'
        shutil.copyfile(args.package.resolve(), saved_package)
        plugin, manifest = extract_package(saved_package, output / 'prefs' / 'plugins')
        report.update(package_sha256=hashlib.sha256(saved_package.read_bytes()).hexdigest(), package_manifest=manifest)
        info = plistlib.loads((args.c4d.resolve().parents[1] / 'Info.plist').read_bytes())
        report['c4d_application'] = {'path': str(args.c4d.resolve()),
            'version': info.get('CFBundleShortVersionString'), 'build': info.get('CFBundleVersion')}
        phone = select_phone(args.device_name)
        report['phone'] = {k: phone.get('deviceProperties', {}).get(k) for k in ('name', 'osVersionNumber')}
        report['phone']['model'] = phone.get('hardwareProperties', {}).get('marketingName')
        report['ios_app'] = validate_app(args.ios_app.resolve(), phone)
        if args.ios_build_evidence:
            evidence = json.loads(args.ios_build_evidence.read_text())
            if Path(evidence['app']).resolve() != args.ios_app.resolve():
                raise RuntimeError('iOS build evidence points to another app')
            if evidence.get('executable_sha256') != report['ios_app']['executable_sha256']:
                raise RuntimeError('iOS executable does not match the build evidence; rebuild the receiver')
            report['ios_source'] = evidence
        device_call(['device', 'install', 'app', '--device', phone['identifier'], str(args.ios_app.resolve())])
        host_ip = args.host_ip or lan_ip()
        exchange = Exchange(token, output)
        server = http_server(exchange)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        device_env = json.dumps({'OMNI_BLENDER_RECEIVER_TEST_URL': f'http://{host_ip}:{server.server_port}/receiver',
            'OMNI_BLENDER_RECEIVER_TEST_TOKEN': token, 'OMNI_BLENDER_RECEIVER_TEST_DURATION': '1200'})
        phone_process = subprocess.Popen(['xcrun', 'devicectl', 'device', 'process', 'launch', '--device', phone['identifier'],
            '--terminate-existing', '--console', '--timeout', '1220', '--environment-variables', device_env, BUNDLE],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
        def phone_log():
            with (output / 'device-driver.log').open('w') as log:
                for line in phone_process.stdout:
                    if any(marker in line for marker in ('BlenderReceiverRegression:', 'WebRTCStarvation',
                            'DecodeCadenceOutlier', 'VirtualCameraBurstOnset', 'VirtualCameraMitigation',
                            'WebRTCInboundVideoStats', 'VirtualCameraRecovery', 'VirtualCameraPresentationCadence',
                            'VirtualCameraArrivalGap')):
                        log.write(redact(line) + '\n')
                        log.flush()
        threading.Thread(target=phone_log, daemon=True).start()
        worker_root = output / 'worker'
        worker_dir = worker_root / 'OmniscientAcceptance'
        worker_dir.mkdir(parents=True)
        shutil.copyfile(HERE / 'c4d_worker.py', worker_dir / 'c4d_worker.pyp')
        env = {key: value for key, value in os.environ.items() if not key.startswith(('OMNISCIENT_', 'C4D_ACCEPTANCE_', 'g_'))}
        env.update({'C4D_ACCEPTANCE_RUN_DIR': str(output), 'C4D_ACCEPTANCE_PLUGIN_ROOT': str(plugin),
            'C4D_ACCEPTANCE_TOKEN': token, 'OMNISCIENT_SESSION_ID': 'c4d-accept-' + secrets.token_hex(8),
            'OMNISCIENT_C4D_SHM_PATH': str(Path(transport.name) / 'viewport.shm'),
            'OMNISCIENT_C4D_HELPER_SOCKET': str(Path(transport.name) / 'helper.sock'),
            'OMNISCIENT_C4D_HELPER_TCP_PORT': '0',
            'OMNISCIENT_C4D_HELPER_LOG_FILE': str(output / 'helper.log'),
            'OMNISCIENT_C4D_CONTROL_UDP_PORT': str(udp_port()), 'OMNISCIENT_C4D_TO_IOS_UDP_PORT': str(udp_port()),
            'OMNISCIENT_C4D_SIGNALING_PORT': '0', 'OMNISCIENT_C4D_ADVERTISED_IP': host_ip,
            'OMNISCIENT_C4D_AUTO_OPEN_QR': '0', 'PYTHONDONTWRITEBYTECODE': '1'})
        c4d_log = (output / 'c4d.log').open('w')
        handles.append(c4d_log)
        # Install the package in the ordinary preferences/plugins directory.
        # Only the test worker gets an extra search root; the package must
        # discover and load its native module without a module-path override.
        command = [str(args.c4d.resolve()), 'g_prefspath=' + str(output / 'prefs'),
                   'g_additionalModulePath=' + str(worker_root)]
        if args.core_modules_only:
            corelibs = args.c4d.resolve().parents[3] / 'corelibs'
            if not corelibs.is_dir():
                raise RuntimeError('Cannot locate built-in C4D modules for isolated startup')
            command.append('g_modulePath=' + str(corelibs))
        c4d = subprocess.Popen(command, env=env, stdout=c4d_log, stderr=subprocess.STDOUT, start_new_session=True)
        suite = Suite(output, token, exchange, c4d, phone_process, report)
        suite.run(plugin, args.startup_timeout)
        report['status'] = 'passed_with_deferred_checks' if args.defer_physical_ar else 'passed'
    except (Exception, KeyboardInterrupt) as error:
        report['status'] = 'failed'
        report['error'] = redact(error) or 'Interrupted'
        print('[C4D phone] failed: ' + report['error'], flush=True)
    finally:
        cleanup = []
        if suite and c4d and c4d.poll() is None:
            try:
                suite.finish_device()
                if not (output / 'c4d-state.json').exists() or not json.loads((output / 'c4d-state.json').read_text()).get('finished'):
                    command = suite.host('finish')
                    end = time.monotonic() + 8
                    while time.monotonic() < end:
                        state, _ = suite.states(require_phone=False)
                        if state.get('command_id', 0) >= command and state.get('finished'):
                            break
                        time.sleep(0.2)
                    else:
                        cleanup.append('C4D main thread did not acknowledge shutdown')
            except Exception as error:
                cleanup.append(redact(error))
        for process in (phone_process, c4d):
            try:
                stop_owned(process)
            except Exception as error:
                cleanup.append(redact(error))
        if server:
            server.shutdown()
            server.server_close()
        for handle in handles:
            handle.close()
        transport.cleanup()
        (output / 'c4d-command.json').unlink(missing_ok=True)
        report['cleanup_errors'] = cleanup
        if cleanup:
            report['status'] = 'failed'
        ran = {check['name'] for check in report['checks']}
        required = list(CHECKS) + (list(PARITY_CHECKS) if args.extended_parity else [])
        report['checks'] += [{'name': name, 'status': 'not_run'} for name in required if name not in ran]
        write_json(output / 'summary.json', report)
        lines = [f'# C4D physical-phone acceptance: {report["status"]}', '',
            'Every assertion uses observed C4D or production iOS receiver state. Native depth, camera QR recognition, app backgrounding, radio loss and long-take soak are outside this run.', '']
        lines += [f'- {check["name"]}: {check["status"]}' for check in report['checks']]
        if report.get('error'):
            lines += ['', 'Failure: ' + report['error']]
        if cleanup:
            lines += ['', 'Cleanup: ' + '; '.join(cleanup)]
        (output / 'summary.md').write_text('\n'.join(lines) + '\n')
        print('Report: ' + str(output / 'summary.md'), flush=True)
    return 0 if report['status'] in ('passed', 'passed_with_deferred_checks') else 1


if __name__ == '__main__':
    raise SystemExit(main())
