"""Functional C4D GUI viewport matrix; no product edits or performance benchmark.

Run --help outside C4D. The same source is staged beside c4d_worker.py in a
private message plugin. UI-only operations use an explicit request/response
journal so Computer Use can drive the real UI without synthetic SDK selection.
Missing UI/reference support is OBSERVE, never PASS. See the qualification doc.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

HERE = Path(__file__).resolve().parent
SCENARIOS = HERE / 'viewport_matrix_scenarios.json'
PACKAGE_SHA = '5ccca9517463f048cb30ff8afb4e1638caaade715d0183b2d21370e4307fc3b7'
REFERENCE_COMMAND = 1098973


class C4DExited(RuntimeError):
    pass


def stop_owned(process):
    """Reuse acceptance cleanup on POSIX; retain a portable host fallback."""
    if process is None or process.poll() is not None:
        return
    if hasattr(process, 'process'):  # LaunchServices child; never signal its inherited process group.
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill(); process.wait(timeout=5)
        return
    if os.name != 'nt':
        from device_support import stop_owned as acceptance_stop
        try:
            acceptance_stop(process)
        except ProcessLookupError:
            pass
        return
    process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def dump(path, value):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, indent=2) + '\n')
    temporary.replace(path)


def register_worker():
    import c4d
    from c4d_worker import AcceptanceWorker, RUN_DIR, bootstrap

    from gui_etiquette import native_windows as mac_window_state

    class MatrixWorker(AcceptanceWorker):
        def __init__(self):
            super().__init__()
            self.owned = []
            self.action_result = {}
            self.applied = {}

        def make_scene(self):
            super().make_scene()
            self.owned.append(self.doc)
            for index in range(3):
                cube = self.doc.SearchObject('Acceptance cube ' + str(index))
                material = c4d.BaseMaterial(c4d.Mmaterial)
                material.SetName('Matrix textured material ' + str(index))
                material[c4d.MATERIAL_COLOR_COLOR] = c4d.Vector(.2 + index * .3, .7 - index * .2, .3)
                shader = c4d.BaseShader(c4d.Xbitmap)
                shader[c4d.BITMAPSHADER_FILENAME] = str(RUN_DIR / 'checker.png')
                material.InsertShader(shader)
                material[c4d.MATERIAL_COLOR_SHADER] = shader
                if index == 1:
                    material[c4d.MATERIAL_USE_TRANSPARENCY] = True
                    material[c4d.MATERIAL_TRANSPARENCY_BRIGHTNESS] = .45
                self.doc.InsertMaterial(material)
                tag = c4d.TextureTag()
                tag.SetMaterial(material)
                cube.InsertTag(tag)
                material.Message(c4d.MSG_UPDATE)
            floor = c4d.BaseObject(c4d.Oplane)
            floor.SetAbsPos(c4d.Vector(0, -105, 350))
            self.doc.InsertObject(floor)
            light = c4d.BaseObject(c4d.Olight)
            light.SetAbsPos(c4d.Vector(-250, 400, -250))
            light[c4d.LIGHT_SHADOWTYPE] = c4d.LIGHT_SHADOWTYPE_SOFT
            self.doc.InsertObject(light)
            self.cam[c4d.CAMERAOBJECT_TARGETDISTANCE] = 900.0
            self.doc.GetActiveBaseDraw()[c4d.BASEDRAW_HUD_CAMERA_NAME] = True
            self.params({'BASEDRAW_DATA_TEXTURES': True,
                         'BASEDRAW_DISPLAYFILTER_GRID': True,
                         'BASEDRAW_DISPLAYFILTER_HUD': True,
                         'BASEDRAW_DATA_SDISPLAYACTIVE': c4d.BASEDRAW_SDISPLAY_GOURAUD,
                         'BASEDRAW_DATA_SDISPLAYINACTIVE': c4d.BASEDRAW_SDISPLAY_GOURAUD})
            if not c4d.documents.SaveDocument(self.doc, str(RUN_DIR / 'fixture.c4d'),
                    c4d.SAVEDOCUMENTFLAGS_DONTADDTORECENTLIST, c4d.FORMAT_C4DEXPORT):
                raise RuntimeError('Could not save disposable fixture')
            c4d.EventAdd()

        def params(self, settings):
            bd = c4d.documents.GetActiveDocument().GetActiveBaseDraw()
            for name, value in settings.items():
                constant = getattr(c4d, name, None)
                if constant is None:
                    raise NotImplementedError('C4D does not expose ' + name)
                bd[constant] = value
                actual = bd[constant]
                if actual != value:
                    raise NotImplementedError(name + ' readback differs: ' + str(actual))
                self.applied[name] = {'id': constant, 'value': actual}

        def camera(self, mode):
            bd = c4d.documents.GetActiveDocument().GetActiveBaseDraw()
            if mode == 'editor':
                editor = bd.GetEditorCamera()
                editor.SetMg(self.cam.GetMg())
                bd.SetSceneCamera(None)
            else:
                bd.SetSceneCamera(self.cam)
                if mode == 'safe':
                    self.cam[c4d.CAMERAOBJECT_FILM_OFFSET_X] = .15
                    self.cam[c4d.CAMERAOBJECT_FILM_OFFSET_Y] = -.1
                    self.params({'BASEDRAW_DATA_SHOWSAFEFRAME': True,
                                 'BASEDRAW_DATA_RENDERSAFE': True,
                                 'BASEDRAW_DATA_TITLESAFE': True})

        def document(self, mode):
            active = c4d.documents.GetActiveDocument()
            if mode in ('second', 'open_second', 'reopen'):
                second = c4d.documents.LoadDocument(str(RUN_DIR / 'fixture.c4d'),
                    c4d.SCENEFILTER_OBJECTS | c4d.SCENEFILTER_MATERIALS)
                if second is None:
                    raise RuntimeError('Could not load second fixture')
                second.SetDocumentName('Matrix reopened fixture' if mode == 'reopen' else 'Matrix second document')
                if mode != 'reopen':
                    second.SearchObject('Acceptance cube 0').SetAbsPos(c4d.Vector(-100, 240, 300))
                c4d.documents.InsertBaseDocument(second)
                self.owned.append(second)
                c4d.documents.SetActiveDocument(second)
                second.GetActiveBaseDraw().SetSceneCamera(second.SearchObject('OmniscientCamera'))
            elif mode == 'switch':
                c4d.documents.SetActiveDocument(self.doc)
            elif mode == 'new':
                second = c4d.documents.BaseDocument()
                second.SetDocumentName('Matrix new empty document')
                c4d.documents.InsertBaseDocument(second)
                self.owned.append(second)
                c4d.documents.SetActiveDocument(second)
            elif mode == 'close':
                # Only this harness's disposable documents may be closed.
                if active not in self.owned:
                    raise RuntimeError('Refusing to close a document not owned by the harness')
                self.owned.remove(active)
                c4d.documents.KillDocument(active)
                c4d.documents.SetActiveDocument(self.doc)
            elif mode == 'aspect':
                render = active.GetActiveRenderData()
                render[c4d.RDATA_XRES], render[c4d.RDATA_YRES] = 720, 1280
            else:
                raise ValueError(mode)

        def command(self, identifier, contains=None):
            label = c4d.GetCommandName(identifier)
            if not label or (contains and contains.casefold() not in label.casefold()):
                raise NotImplementedError('Unverified command %s: %r' % (identifier, label))
            # C4D 2026.4's binding returns None even after executing a command.
            # Validate the resulting view geometry/state, not its return value.
            c4d.CallCommand(identifier)
            self.applied['command'] = {'id': identifier, 'label': label}

        def execute(self, command):
            action = command.get('action')
            if not action.startswith('matrix_'):
                return super().execute(command)
            self.action_result = {}
            try:
                if action == 'matrix_setup':
                    self.runtime.stop_stream()
                    if os.environ.get('C4D_MATRIX_ACTIVITY') == 'disabled':
                        self.runtime._capture_activity.set_active(False)
                        self.runtime._capture_activity = type('NoActivity', (), {
                            'set_active': lambda self, requested: None})()
                    os.environ['OMNISCIENT_SESSION_ID'] = 'matrix-' + secrets.token_hex(8)
                    for doc in self.owned:
                        c4d.documents.KillDocument(doc)
                    self.owned = []
                    self.doc = self.cam = None
                    self.applied = {}
                    self.make_scene()
                elif action == 'matrix_phone_reset':
                    # Keep one production stream and one receiver connection for
                    # the entire phone subset. Restore scene state without stop/start.
                    c4d.documents.SetActiveDocument(self.doc)
                    self.applied = {}
                    self.camera('scene')
                    self.cam[c4d.CAMERAOBJECT_FILM_OFFSET_X] = 0.0
                    self.cam[c4d.CAMERAOBJECT_FILM_OFFSET_Y] = 0.0
                    self.params({'BASEDRAW_DATA_SDISPLAYACTIVE': c4d.BASEDRAW_SDISPLAY_GOURAUD,
                                 'BASEDRAW_DATA_SDISPLAYINACTIVE': c4d.BASEDRAW_SDISPLAY_GOURAUD,
                                 'BASEDRAW_DATA_TEXTURES': True,
                                 'BASEDRAW_DATA_HQ_SSAO': False,
                                 'BASEDRAW_DATA_HQ_POST_EFFECTS': False,
                                 'BASEDRAW_DATA_HQ_DEPTHOFFIELD': False,
                                 'BASEDRAW_DATA_PROJECTION': c4d.Pperspective})
                elif action == 'matrix_apply':
                    row = command['row']
                    self.params(row.get('params', {}))
                    if 'surface' in row:
                        value = getattr(c4d, 'BASEDRAW_SDISPLAY_' + row['surface'])
                        self.params({'BASEDRAW_DATA_SDISPLAYACTIVE': value,
                                     'BASEDRAW_DATA_SDISPLAYINACTIVE': value})
                    if 'wire' in row:
                        value = getattr(c4d, 'BASEDRAW_WDISPLAY_' + row['wire'])
                        self.params({'BASEDRAW_DATA_WDISPLAYACTIVE': value,
                                     'BASEDRAW_DATA_WDISPLAYINACTIVE': value})
                    if 'camera' in row:
                        self.camera(row['camera'])
                    if 'projection' in row:
                        self.camera('editor')
                        self.params({'BASEDRAW_DATA_PROJECTION': getattr(c4d, 'P' + row['projection'].lower())})
                    if 'document' in row:
                        self.document(row['document'])
                    if 'command' in row:
                        self.command(row['command'], row.get('command_contains'))
                    for identifier in row.get('commands', []):
                        self.command(identifier)
                elif action == 'matrix_snapshot':
                    folder = RUN_DIR / command['folder']
                    capture = self.runtime.session.viewport_capture
                    data = capture._last_good_rgba
                    w, h = capture._last_good_width, capture._last_good_height
                    if w > 0 and h > 0 and len(data) == w * h * 4:
                        (folder / 'captured.rgba').write_bytes(data)
                        dump(folder / 'captured.json', {'width': w, 'height': h, 'orientation': 'bottom_up'})
                    else:
                        self.action_result['capture_unavailable'] = True
                    (RUN_DIR / 'reference.raw').unlink(missing_ok=True)
                    index = int(command.get('reference_index', self.active_index()))
                    (RUN_DIR / 'reference.request').write_text(str(index) + '\n')
                    if c4d.plugins.FindPlugin(REFERENCE_COMMAND, c4d.PLUGINTYPE_COMMAND):
                        c4d.CallCommand(REFERENCE_COMMAND)
                        if (RUN_DIR / 'reference.raw').exists():
                            shutil.copyfile(RUN_DIR / 'reference.raw', folder / 'reference.raw')
                        else:
                            self.action_result['reference_unavailable'] = 'SDK reference command failed'
                    else:
                        self.action_result['reference_unavailable'] = 'Independent SDK reference module not installed'
                elif action == 'matrix_window':
                    self.action_result = mac_window_state(command['placement'])
                elif action == 'matrix_quit':
                    for doc in self.owned:
                        c4d.documents.KillDocument(doc)
                    self.owned = []
                    self.doc = self.cam = None
                    c4d.CallCommand(12104)  # Quit; only unchanged initial documents remain.
                else:
                    raise ValueError(action)
                c4d.EventAdd()
            except NotImplementedError as error:
                self.action_result['unsupported'] = str(error)
            except Exception as error:
                import traceback
                self.action_result = {'error': str(error), 'traceback': traceback.format_exc()}

        def active_index(self):
            doc = c4d.documents.GetActiveDocument()
            bd = doc.GetActiveBaseDraw()
            return next((i for i in range(doc.GetBaseDrawCount()) if doc.GetBaseDraw(i) == bd), -1)

        def observe(self):
            self.sequence += 1
            if not hasattr(self, 'inventoried'):
                self.inventoried = True
                try:
                    commands = {str(p.GetID()): p.GetName() for p in
                                c4d.plugins.FilterPluginList(c4d.PLUGINTYPE_COMMAND, True)
                                if any(s in p.GetName().lower() for s in ('redshift', 'view', 'ipr'))}
                    dump(RUN_DIR / 'viewport-commands.json', commands)
                except Exception as error:
                    dump(RUN_DIR / 'viewport-commands.json', {'inventory_error': str(error)})
            snapshot = self.runtime.get_diagnostics_snapshot()
            snapshot['session'].pop('last_helper_status', None)
            doc = c4d.documents.GetActiveDocument()
            capture = self.runtime.session.viewport_capture
            try:
                capture_document_ready = capture._capture_document == doc and capture._last_good_frame is not None
            except ReferenceError:
                capture_document_ready = False
            if doc is None and self.finished:
                return {'sequence': self.sequence, 'observed_at': time.time(),
                        'command_id': self.command_id, 'error': '', 'finished': True}
            return {'sequence': self.sequence, 'observed_at': time.time(), 'observed_mono': time.monotonic(), 'command_id': self.command_id,
                    'error': self.error, 'finished': self.finished, 'c4d_version': c4d.GetC4DVersion(),
                    'runtime_module_paths': self.runtime_module_paths,
                    'production_message_plugin_registered': self.production_message_plugin_registered,
                    'worker_timer_drains_stream_actions': False,
                    'config': snapshot['config'], 'health': snapshot['health'],
                    'diagnostic_gauges': snapshot.get('diagnostics', {}).get('gauges', {}),
                    'diagnostic_error': snapshot.get('diagnostics', {}).get('last_error'),
                    'capture_error': capture.last_error(),
                    'counters': snapshot['counters'], 'session': snapshot['session'],
                    'capture_stats': capture.stats.to_dict(),
                    'capture_running': capture.is_running(),
                    'capture_document_ready': capture_document_ready,
                    'mac_window_state': mac_window_state(),
                    'home_on_startup': c4d.GetWorldContainerInstance().GetBool(465001650),
                    'activity_active': getattr(self.runtime._capture_activity, 'active', False),
                    'capture_identity': (capture._captured_pose or {}).get('identity'),
                    'last_fresh_publish_mono': capture.last_fresh_publish_mono,
                    'native': capture._native_boundary.snapshot(),
                    'viewport_source': capture._last_color_source,
                    'helper_alive': self.runtime.helper_process.is_running(),
                    'pairing': self.runtime.get_pairing_info(),
                    'document': doc.GetDocumentName(), 'active_view': self.active_index(),
                    'redshift_viewport_ipr': bool(c4d.IsCommandChecked(1040239)),
                    'views': [{'index': i, 'frame': doc.GetBaseDraw(i).GetFrame(),
                               'camera': (doc.GetBaseDraw(i).GetSceneCamera(doc).GetName()
                                          if doc.GetBaseDraw(i).GetSceneCamera(doc) else 'editor')}
                              for i in range(doc.GetBaseDrawCount())],
                    'applied': self.applied, 'action_result': self.action_result}

    registered = c4d.plugins.RegisterMessagePlugin(1098971, 'Omniscient viewport matrix worker', 0, MatrixWorker())
    bootstrap('registered' if registered else 'registration_failed')


def compare_images(folder):
    """Compare independent SDK pixels after the product's documented center crop.

    Fixed orientation, no alignment search or colour fitting. A 160x90 area
    reduction tolerates two independently implemented resampling filters.
    """
    from PIL import Image, ImageOps
    import numpy as np
    result = {'metric': 'RGB normalized MAE on 160x90 area-reduced images',
              'threshold': .02, 'reference': 'independent uncached BaseDraw::GetViewportImage'}
    if not (folder / 'captured.json').exists():
        return {**result, 'available': False, 'reason': 'No complete captured RGBA frame'}
    metadata = json.loads((folder / 'captured.json').read_text())
    size = metadata['width'], metadata['height']
    captured = Image.frombytes('RGBA', size, (folder / 'captured.rgba').read_bytes()).convert('RGB')
    captured = ImageOps.flip(captured)
    captured.save(folder / 'captured.png')
    pixels = np.asarray(captured, dtype=float) / 255
    result.update(capture_mean=float(pixels.mean()), capture_std=float(pixels.std()),
                  black_fraction=float((pixels.max(axis=2) < .01).mean()))
    result['capture_is_black'] = result['black_fraction'] > .99
    if not (folder / 'reference.raw').exists():
        return {**result, 'available': False, 'reason': 'Independent reference unavailable'}
    with (folder / 'reference.raw').open('rb') as stream:
        width, height = map(int, stream.readline().split())
        reference = Image.frombytes('RGBA', (width, height), stream.read()).convert('RGB')
    # SDK ImageRef rows are top-down. The product's transport RGBA is
    # bottom-up, flipped above; do not flip the independent SDK reference.
    reference.save(folder / 'reference.png')
    # Same geometric center crop as the native bridge; no best-match search.
    aspect = size[0] / size[1]
    crop_width, crop_height = width, height
    if width / height > aspect + .001:
        crop_width = int(height * aspect)
    elif width / height < aspect - .001:
        crop_height = int(width / aspect)
    left, top = (width - crop_width) // 2, (height - crop_height) // 2
    fitted = reference.crop((left, top, left + crop_width, top + crop_height)).resize(size, Image.Resampling.BOX)
    fitted.save(folder / 'reference-fitted.png')
    a = np.asarray(captured.resize((160, 90), Image.Resampling.BOX), dtype=float) / 255
    b = np.asarray(fitted.resize((160, 90), Image.Resampling.BOX), dtype=float) / 255
    mae = float(np.abs(a - b).mean())
    ref = np.asarray(fitted, dtype=float) / 255
    # The qualification fixture is lit. A black SDK reference identifies a
    # host/source issue; it cannot turn black output into a passing fixture.
    garbage = result['capture_is_black']
    blank = result['capture_std'] < .005 and float(ref.std()) > .03
    return {**result, 'available': True, 'mae': mae, 'black_or_blank': garbage or blank,
            'reference_is_black': bool((ref.max(axis=2) < .01).mean() > .99),
            'passed': mae <= .02 and not (garbage or blank), 'crop': [left, top, crop_width, crop_height]}


def phone_continuity(before, after, observations):
    """Require advancing receive/decode/presentation throughout the hold."""
    clock = 'receiver_observed_uptime_s'
    if clock not in before or clock not in after:
        return {'available': False, 'reason': 'Receiver lacks monotonic observation timestamps'}
    window = [o for o in observations if before['sequence'] <= o['sequence'] <= after['sequence']]
    checks = {}
    for key in ('frames_received', 'frames_decoded', 'frames_presented'):
        value, progress_time, maximum_gap = before[key], before[clock], 0
        for observation in window:
            at = observation[clock]
            maximum_gap = max(maximum_gap, at - progress_time)
            if observation[key] > value:
                value, progress_time = observation[key], at
        maximum_gap = max(maximum_gap, after[clock] - progress_time)
        delta = after[key] - before[key]
        checks[key] = {'delta': delta, 'max_progress_gap_s': maximum_gap,
                       'passed': delta > 0 and maximum_gap <= 3}
    return {'available': True, 'receiving': all(c['passed'] for c in checks.values()), 'counters': checks}


def build_reference(args, output):
    """Keep every SDK-generated file in the worktree; never alter the shared SDK."""
    sdk = output / 'sdk'
    shutil.copytree(args.sdk.resolve(), sdk, symlinks=True)
    # Same compatibility switch as the existing sealed package builder; private copy only.
    warnings = sdk / 'cmake/base_settings/warnings.clang.cmake'
    warnings.write_text(warnings.read_text().replace('set(MUTED_WARNINGS_CLANG_BASE\n',
        'set(MUTED_WARNINGS_CLANG_BASE\n-Wno-invalid-specialization\n'))
    build = output / 'build'
    build.mkdir()
    paths = build / 'custom_paths.txt'
    paths.write_text('MODULE ' + str(HERE / 'viewport_reference') + '\n')
    env = dict(os.environ)
    if args.developer_dir:
        env['DEVELOPER_DIR'] = str(args.developer_dir)
    commands = [['cmake', '-S', str(sdk), '-B', str(build), '-G', 'Xcode',
                 '-DCMAKE_OSX_DEPLOYMENT_TARGET=13.0', '-DCMAKE_OSX_ARCHITECTURES=arm64',
                 '-DMAXON_SDK_CUSTOM_PATHS_FILE=' + str(paths)],
                ['cmake', '--build', str(build), '--config', 'Release', '--target',
                 'viewport_reference', '--parallel', '2']]
    with (output / 'reference-build.log').open('w') as log:
        for command in commands:
            subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, env=env, check=True)
    module = build / 'bin/Release/plugins/viewport_reference'
    subprocess.run(['codesign', '--force', '--sign', '-', str(module / 'viewport_reference.xlib')], check=True)
    return module


class Host:
    def __init__(self, output, process, token, ui_timeout, etiquette=None):
        self.output, self.process, self.token = output, process, token
        self.command_id = self.ui_id = 0
        self.ui_timeout = ui_timeout
        self.etiquette = etiquette

    def state(self):
        if self.process.poll() is not None:
            raise C4DExited('Owned C4D exited: ' + str(self.process.returncode))
        path = self.output / 'c4d-state.json'
        if not path.exists():
            return {}
        state = json.loads(path.read_text())
        if state.get('error'):
            raise RuntimeError('Worker error: ' + state['error'])
        return state

    def send(self, action, timeout=10, **fields):
        if self.etiquette:
            self.etiquette.checkpoint()
        begin = time.monotonic()
        self.command_id += 1
        dump(self.output / 'c4d-command.json', {'id': self.command_id, 'token': self.token,
                                              'action': action, **fields})
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            state = self.state()
            if state.get('command_id', 0) >= self.command_id:
                state['_ack_elapsed_s'] = time.monotonic() - begin
                return state
            time.sleep(.05)
        raise TimeoutError('No main-thread acknowledgement: ' + action)

    def ui(self, instructions, row):
        if self.etiquette:
            self.etiquette.require_interactive(instructions, row)
        self.ui_id += 1
        request = {'id': self.ui_id, 'scenario': row['id'], 'instructions': instructions,
                   'protocol': 'Use real GUI; save fresh UI evidence, then write ui-response.json with matching id, verified:true, evidence:path; optional reference_index'}
        dump(self.output / 'ui-request.json', request)
        print('[UI] ' + json.dumps(request), flush=True)
        end = time.monotonic() + self.ui_timeout
        observations = []
        while time.monotonic() < end:
            observations.append(self.state())
            path = self.output / 'ui-response.json'
            if path.exists():
                response = json.loads(path.read_text())
                if response.get('id') == self.ui_id:
                    with (self.output / 'ui-journal.jsonl').open('a') as log:
                        log.write(json.dumps({'request': request, 'response': response}) + '\n')
                    if response.get('verified') and response.get('evidence'):
                        dump(self.output / ('ui-observations-' + str(self.ui_id) + '.json'), observations)
                        response['_observations'] = observations
                        return response
                    raise NotImplementedError('UI action not verified: ' + str(response))
            time.sleep(.1)
        raise NotImplementedError('UI action requires Computer Use adapter: ' + instructions)

    def hold(self, seconds):
        rows = []
        begin = time.monotonic()
        while time.monotonic() - begin < seconds or not rows:
            state = self.state()
            age = time.time() - state.get('observed_at', 0)
            visibility = self.etiquette.observe(state.get('mac_window_state')) if self.etiquette else None
            rows.append({'elapsed': time.monotonic() - begin, 'heartbeat_age_s': age, **state,
                         'os_visibility': visibility})
            # Preserve a full hold after a short stall so failed cases still
            # retain pixels and all checks. A >2s gap remains a FAIL.
            if age > 15:
                dump(self.output / 'stalled-hold.json', rows)
                raise TimeoutError('C4D main-thread heartbeat older than fifteen seconds')
            time.sleep(.1)
        state = self.state()
        rows.append({'elapsed': time.monotonic() - begin, **state,
                     'os_visibility': self.etiquette.observe(state.get('mac_window_state')) if self.etiquette else None})
        return rows


def verdict(metrics, row):
    from gui_etiquette import map_verdict
    courtesy = map_verdict(metrics, None)
    if courtesy:
        return courtesy
    if metrics.get('window_state') and (metrics.get('window_state_verified') is False
                                       or metrics.get('activity_state_verified') is False):
        return 'INVALID'  # A different OS state cannot qualify the requested control.
    content = metrics.get('content', {})
    if (metrics.get('failure') or metrics.get('exception_storm')
            or metrics.get('rate_pass') is False
            or (content.get('available') and content.get('passed') is False)):
        return 'FAIL'
    if metrics.get('unsupported'):
        return 'SKIP'
    if metrics.get('impossible'):
        return 'OBSERVE'
    if metrics.get('rate_pass') is not True or not content.get('available') or row.get('choice') or row.get('availability'):
        return 'OBSERVE'
    return 'PASS'


def run_row(host, row, args, exchange=None):
    from gui_etiquette import Deferred
    folder = host.output / row['id']
    folder.mkdir()
    metrics = {'scenario': row, 'hold_s_required': args.hold, 'recovery_budget_s': 3,
               'checks': {}, 'nominal_fps': None}
    log_path = host.output / 'c4d.log'
    log_offset = log_path.stat().st_size
    receiver = receiver_log = None
    try:
        needs_ui = row['id'].startswith('C') or any(
            key in row for key in ('ui', 'prepare_ui', 'availability'))
        if host.etiquette and needs_ui:
            host.etiquette.require_interactive('Scenario requires GUI input', row)
        if needs_ui and not args.ui_timeout:
            raise NotImplementedError('Real GUI operation requires --ui-timeout and a Computer Use driver')
        continuing_phone = exchange is not None and getattr(host, 'phone_connected', False)
        setup = host.send('matrix_phone_reset' if continuing_phone else 'matrix_setup', timeout=45)
        if setup.get('action_result'):
            raise RuntimeError('Fixture setup failed: ' + str(setup['action_result']))
        if not continuing_phone:
            baseline = host.send('matrix_apply', row={'commands': [13635, 13620], 'camera': 'scene',
                'params': {'BASEDRAW_DATA_PROJECTION': 0}})
            if baseline.get('action_result'):
                raise NotImplementedError('Could not establish independent single-view baseline: ' + str(baseline['action_result']))
        if host.etiquette:
            host.etiquette.checkpoint()
        # The UI journal makes layout restoration explicit and reviewable.
        prep = {key.removeprefix('prepare_'): value for key, value in row.items()
                if key in ('prepare_params', 'prepare_camera', 'prepare_document', 'prepare_command', 'prepare_commands')}
        if prep:
            prepared = host.send('matrix_apply', row=prep)
            if prepared['action_result']:
                raise RuntimeError('Preparation failed: ' + str(prepared['action_result']))
        if row.get('prepare_ui'):
            host.ui(row['prepare_ui'], row)
        if not continuing_phone:
            host.send('start', timeout=45)
        if not exchange:
            if not args.local_receiver:
                raise NotImplementedError('Host streaming requires a real local WebRTC peer: supply --local-receiver')
            pairing = host.state()['pairing']
            receiver_log = (folder / 'local-receiver.log').open('w')
            receiver = subprocess.Popen([sys.executable, str(args.local_receiver.resolve()),
                '--signaling-url', pairing['signaling_url'], '--session-id', pairing['session_id'],
                '--duration-s', '1200', '--send-player-ready', '--status-file', str(folder / 'local-peer.json')],
                stdout=receiver_log, stderr=subprocess.STDOUT, start_new_session=True)
        if exchange and not continuing_phone:
            phone, _ = exchange.state()
            command = exchange.send('connect', pair_url=host.state()['pairing']['pairing_url'])
            end = time.monotonic() + 45
            while time.monotonic() < end:
                phone, _ = exchange.state()
                if phone.get('command_id', 0) >= command and phone.get('connected'):
                    host.phone_connected = True
                    break
                time.sleep(.2)
            else:
                raise NotImplementedError('Phone pairing did not complete unattended; unlock iPhone 13 and allow local network / pairing in diagnostic receiver')
        end = time.monotonic() + 25
        while time.monotonic() < end:
            before = host.state()
            if (before.get('viewport_source') == 'native' and before.get('capture_document_ready')
                    and before['capture_stats']['frames_written'] > 5):
                break
            if receiver and receiver.poll() is not None:
                raise NotImplementedError('Local WebRTC peer exited; inspect local-receiver.log')
            time.sleep(.1)
        if before.get('viewport_source') != 'native' or not before.get('capture_document_ready'):
            raise NotImplementedError('Native color source for the active document not established: ' + str(before.get('viewport_source')))
        native = before.get('native', {})
        if not native.get('available') or len(native.get('loaded_bridge_images', [])) != 1:
            raise NotImplementedError('Exactly one available packaged native bridge is required')
        baseline_seconds = float(os.environ.get('C4D_MATRIX_BASELINE_HOLD_S', '0'))
        if baseline_seconds:
            baseline_samples = host.hold(baseline_seconds)
            dump(folder / 'baseline-samples.json', baseline_samples)
            first_baseline, before = baseline_samples[0], baseline_samples[-1]
            metrics['baseline_capture_fps'] = (
                before['capture_stats']['frames_written'] - first_baseline['capture_stats']['frames_written']
            ) / (before['observed_at'] - first_baseline['observed_at'])
        dump(folder / 'before.json', before)
        if args.window_state:
            if host.etiquette:
                metrics['window_placement'] = host.etiquette.set_window_state(args.window_state)
                metrics['visibility_before_mutation'] = host.etiquette.observe()
            else:
                host.ui('Measure window state: ' + args.window_state +
                        '. Keep this state throughout the upcoming change and timed hold.', row)
            metrics['window_state'] = args.window_state
            metrics['activity'] = os.environ.get('C4D_MATRIX_ACTIVITY', 'enabled')
        change_before = host.state()
        phone_before = exchange.state()[0] if exchange else None
        mutation_started = time.time()
        applied = host.send('matrix_apply', row=row)
        metrics['change_ack_s'] = applied['_ack_elapsed_s']
        if metrics['change_ack_s'] > 2:
            metrics['failure'] = 'C4D did not acknowledge the scenario change within two seconds'
        result = applied.get('action_result', {})
        if result.get('unsupported'):
            metrics['unsupported'] = result['unsupported']
            return metrics
        if result.get('error'):
            # A test driver error is not evidence of a product failure.
            metrics['impossible'] = 'Scenario driver error: ' + result['error']
            metrics['driver_traceback'] = result.get('traceback')
            return metrics
        response = host.ui(row['ui'], row) if row.get('ui') else {}
        mutation_started = response.get('action_epoch_s', mutation_started)
        if response.get('skip_reason'):
            metrics['unsupported'] = response['skip_reason']
            return metrics
        if row.get('availability'):
            availability = host.ui(row['availability'], row)
            if availability.get('skip_reason'):
                metrics['unsupported'] = availability['skip_reason']
                return metrics
        # Three-second recovery allowance, then a full >=10-second hold.
        recovery = host.hold(3)
        samples = host.hold(args.hold)
        phone_after = exchange.state()[0] if exchange else None
        dump(folder / 'recovery.json', recovery)
        dump(folder / 'samples.json', samples)
        if sys.platform == 'darwin':
            from gui_etiquette import gui_processes
            metrics['concurrent_dcc_pids'] = [p['pid'] for p in gui_processes() if p['pid'] != host.process.pid]
            if metrics['concurrent_dcc_pids']:
                metrics['invalid_reason'] = 'Another DCC GUI started after admission; rerun with the lane free'
        first, last = samples[0], samples[-1]
        if row.get('verify_ipr') and not last.get('redshift_viewport_ipr'):
            metrics['impossible'] = 'Redshift viewport IPR did not become active; inspect renderer availability'
        elapsed = last['observed_at'] - first['observed_at']
        produced = last['capture_stats']['frames_written'] - first['capture_stats']['frames_written']
        nominal = first['config']['target_fps']
        rate = produced / max(.001, elapsed)
        metrics.update(nominal_fps=nominal, produced_frames=produced, hold_elapsed_s=elapsed,
                       capture_fps=rate, rate_pass=rate >= .9 * nominal,
                       heartbeat_max_age_s=max(time.time() - last['observed_at'], 0),
                       before_view=before['active_view'], after_view=last['active_view'],
                       before_document=before['document'], after_document=last['document'])
        first_native, last_native = (s['native'].get('perf_counters', {}) for s in (first, last))
        metrics['native_publish_fps'] = (last_native.get('cache_publish_updates', 0) -
                                         first_native.get('cache_publish_updates', 0)) / elapsed
        metrics['native_capture_fps'] = (last['capture_stats']['native_frames_captured'] -
                                         first['capture_stats']['native_frames_captured']) / elapsed
        if args.window_state:
            metrics['fresh_publish_max_age_s'] = max(
                s['observed_mono'] - s['last_fresh_publish_mono'] for s in samples)
            metrics['fresh_cadence_pass'] = (metrics['native_publish_fps'] >= .9 * nominal
                                              and metrics['fresh_publish_max_age_s'] <= 2)
            if not metrics['fresh_cadence_pass']:
                metrics['failure'] = 'Fresh native publication cadence/age failed; repeated shared-memory writes are recorded separately'
            window_checks = []
            for sample in recovery + samples:
                observed = sample.get('os_visibility') or {}
                valid = observed.get('verified') and (
                    observed.get('visible') if args.window_state == 'visible' else
                    observed.get('onscreen') and observed.get('unoccluded_fraction', 1) <= 1e-6
                    if args.window_state == 'covered' else
                    not observed.get('onscreen') and observed.get('minimized'))
                window_checks.append(bool(valid))
            metrics['window_state_verified'] = all(window_checks)
            metrics['activity_active_during_hold'] = all(s.get('activity_active') for s in samples)
            requested_activity = os.environ.get('C4D_MATRIX_ACTIVITY', 'enabled') != 'disabled'
            metrics['activity_state_verified'] = all(bool(s.get('activity_active')) == requested_activity for s in samples)
            if not metrics['activity_state_verified']:
                metrics['impossible'] = 'Observed scoped activity does not match the requested control'
            if not metrics['window_state_verified']:
                metrics['impossible'] = 'CGWindow/Accessibility observations did not verify the requested window state throughout recovery and hold'
        identities = [s.get('capture_identity') for s in recovery + samples]
        original = before.get('capture_identity')
        if row.get('expected_binding') == 'stays_bound':
            metrics['stays_bound'] = bool(original) and all(i and i[:2] == original[:2] for i in identities)
            if not metrics['stays_bound']:
                metrics['failure'] = 'Capture moved away from its usable bound view'
        if row['id'] in ('C03', 'E06'):
            # Computer Use may spend seconds obtaining its post-action screenshot.
            # The UI wait already polls the worker: retain those observations so
            # that screenshot latency cannot inflate measured rebind latency.
            operation_samples = [s for s in response.get('_observations', [])
                                 if s.get('observed_at', 0) >= mutation_started] + recovery + samples
            metrics['session_alive'] = (before['pairing']['session_id'] == last['pairing']['session_id']
                and all(s['capture_running'] and s['helper_alive'] for s in operation_samples))
            if not metrics['session_alive']:
                metrics['failure'] = 'Stream session stopped during view recovery'
            final_identity = last.get('capture_identity')
            rebound = [s['observed_at'] - mutation_started for s in operation_samples
                       if final_identity and s.get('capture_identity') and
                       s['capture_identity'][:2] == final_identity[:2]]
            metrics['rebind_s'] = min(rebound, default=None)
            metrics['rebound'] = bool(original and final_identity and original[:2] != final_identity[:2])
            if not metrics['rebound'] or metrics['rebind_s'] is None or metrics['rebind_s'] > 3:
                metrics['failure'] = 'Bound view did not recover within three seconds'
        probe = host.output / 'host-redraw.jsonl'
        if probe.exists():
            events = [json.loads(line) for line in probe.read_text().splitlines()]
            start, end = first['observed_at'], last['observed_at']
            events = [e for e in events if start <= e['epoch_ns'] / 1e9 <= end]
            times = sorted(e['epoch_ns'] / 1e9 for e in events)
            metrics['host_redraw'] = {'draw_pass_count': len(events),
                'draw_pass_fps': len(events) / elapsed,
                'max_draw_gap_s': max((b - a for a, b in zip([start] + times, times + [end])), default=elapsed),
                'source': 'independent SDK SceneHookData DRAW_PASS timestamps'}
            dump(folder / 'host-redraw-events.json', events)
            all_events = [json.loads(line) for line in probe.read_text().splitlines()]
            recovery_times = sorted(e['epoch_ns'] / 1e9 for e in all_events
                                    if mutation_started <= e['epoch_ns'] / 1e9 <= start)
            recovery_elapsed = start - mutation_started
            metrics['host_redraw_recovery'] = {'elapsed_s': recovery_elapsed,
                'draw_pass_count': len(recovery_times),
                'draw_pass_fps': len(recovery_times) / max(.001, recovery_elapsed),
                'max_draw_gap_s': max((b - a for a, b in zip(
                    [mutation_started] + recovery_times, recovery_times + [start])), default=recovery_elapsed)}
            if args.window_state:
                metrics['native_publish_recovery_fps'] = (
                    first_native.get('cache_publish_updates', 0) -
                    change_before['native'].get('perf_counters', {}).get('cache_publish_updates', 0)
                ) / max(.001, recovery_elapsed)
        metrics['heartbeat_max_age_s'] = max(row.get('heartbeat_age_s', 0) for row in recovery + samples)
        if metrics['heartbeat_max_age_s'] > 2:
            metrics['failure'] = 'C4D main-thread heartbeat exceeded two seconds'
        result = host.send('matrix_snapshot', timeout=2, folder=row['id'],
                           reference_index=(before['active_view'] if row.get('expected_binding') == 'stays_bound'
                                            else response.get('reference_index', last['active_view'])))
        metrics['snapshot_result'] = result.get('action_result')
        metrics['content'] = compare_images(folder)
        metrics['checks'] = {'cadence': metrics['rate_pass'],
                             'content': metrics['content'].get('passed'),
                             'responsive': metrics['heartbeat_max_age_s'] <= 2 and metrics['change_ack_s'] <= 2}
        if needs_ui:
            host.ui('Close extra view panels and restore single Perspective view in the disposable document', row)
        if exchange:
            keys = ('frames_received', 'frames_decoded', 'frames_presented')
            deltas = {key: phone_after.get(key, 0) - phone_before.get(key, 0) for key in keys}
            metrics['phone'] = {'before': phone_before, 'after': phone_after, 'deltas': deltas}
            observations = []
            for line in (host.output / 'phone-observations.jsonl').read_text().splitlines():
                try:
                    observations.append(json.loads(line))
                except json.JSONDecodeError:
                    continue  # The next HTTP update can be appending concurrently.
            continuity = phone_continuity(phone_before, phone_after, observations)
            metrics['phone']['continuity'] = continuity
            if not continuity['available']:
                metrics['impossible'] = continuity['reason']
            elif not continuity['receiving']:
                metrics['failure'] = 'Phone receive/decode/presentation progress stopped during the hold'
            if not all(value > 0 for value in deltas.values()):
                metrics['failure'] = 'Phone receive/decode/presentation counters did not all advance'
    except Deferred as error:
        metrics['deferred'] = str(error)
    except NotImplementedError as error:
        metrics['impossible'] = str(error)
    except (TimeoutError, C4DExited) as error:
        metrics['failure'] = str(error)
    except Exception as error:
        metrics['impossible'] = str(error)
    finally:
        stop_owned(receiver)
        if receiver_log:
            receiver_log.close()
        with log_path.open('rb') as log:
            log.seek(log_offset)
            excerpt = log.read().decode(errors='replace')
        (folder / 'log-excerpt.txt').write_text(excerpt)
        metrics['traceback_count'] = excerpt.count('Traceback (most recent call last)')
        metrics['exception_storm'] = metrics['traceback_count'] >= 3 and 'Omniscient' in excerpt
        metrics.setdefault('checks', {})['exceptions'] = (not metrics['exception_storm']
            if 'hold_elapsed_s' in metrics else None)
        if host.etiquette:
            observations = [s['os_visibility'] for s in locals().get('recovery', []) + locals().get('samples', []) if s.get('os_visibility')]
            observed_peers = {pid for o in observations for pid in o.get('other_dcc_pids', [])}
            if observed_peers:
                metrics['concurrent_dcc_pids'] = sorted(observed_peers | set(metrics.get('concurrent_dcc_pids', [])))
                metrics['invalid_reason'] = 'Another DCC GUI overlapped the timed samples; rerun with the lane free'
            metrics['visibility'] = observations
            metrics['display'] = host.etiquette.display
            if observations:
                metrics['visibility_verified'] = all(o.get('verified') for o in observations)
                metrics['visible'] = all(o.get('visible') for o in observations)
            metrics['rerun_required'] = bool(observations) and not metrics.get('visible')
        measured = {k:v for k,v in metrics.items() if k not in ('visible','visibility_verified','window_state_verified','activity_state_verified','invalid_reason')}
        metrics['measured_verdict'] = verdict(measured, row)
        metrics['verdict'] = verdict(metrics, row)
        metrics['rerun_required'] = metrics['verdict'] == 'INVALID'
        dump(folder / 'metrics.json', metrics)
    return metrics


def main():
    from gui_etiquette import Session, launch_background, place_window, seed_c4d, wait_for_lane, validate_interactive_window
    from archive_support import extract_package
    from run_phone_acceptance import udp_port
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--interactive-window', type=validate_interactive_window, help='Permit GUI input in local HH:MM-HH:MM window; otherwise HIDIdleTime must be >=300s')
    parser.add_argument('--package', type=Path, required=True)
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--c4d', type=Path, default=Path('/Applications/Maxon Cinema 4D 2026/Cinema 4D.app/Contents/MacOS/Cinema 4D'))
    parser.add_argument('--hold', type=float, default=10.5)
    parser.add_argument('--startup-timeout', type=float, default=120)
    parser.add_argument('--core-modules-only', action='store_true', help='Optional startup diagnostic; may exclude preference plugins in some C4D builds')
    parser.add_argument('--ui-timeout', type=float, default=0, help='Wait for explicit Computer Use UI journal replies (seconds)')
    parser.add_argument('--visible-ui', action='store_true', help='Compatibility flag; OS visibility is always recorded')
    parser.add_argument('--window-state', choices=('visible', 'covered', 'minimized'),
                        help='Request a verified GUI window state before the timed mutation')
    parser.add_argument('--scenario', action='append', help='Select scenario ID, repeatable')
    parser.add_argument('--prepare-only', action='store_true')
    parser.add_argument('--fresh-processes', action='store_true', help='Use a fresh isolated C4D process for every host scenario')
    parser.add_argument('--reference-module', type=Path)
    parser.add_argument('--local-receiver', type=Path, help='Existing Blender scripts/fake_webrtc_receiver.py; requires aiortc; real local peer, no simulated ready flags')
    parser.add_argument('--build-reference', action='store_true')
    parser.add_argument('--sdk', type=Path, default=Path.home() / 'SDKs/Maxon/Cinema4D/current')
    parser.add_argument('--developer-dir', type=Path)
    parser.add_argument('--phone', action='store_true', help='One diagnostic session for the A-E subset; iPhone 13 only')
    parser.add_argument('--ios-app', type=Path)
    args = parser.parse_args()
    if args.hold < 10:
        parser.error('--hold must be >=10 seconds')
    if args.phone and not args.ios_app:
        parser.error('--phone requires --ios-app')
    if args.fresh_processes and (args.phone or args.prepare_only or args.build_reference):
        parser.error('--fresh-processes is for host scenarios with a prebuilt reference module')
    output = args.output_dir.resolve()
    if output.exists():
        parser.error('Use a fresh output directory')
    output.mkdir(parents=True, mode=0o700)
    if hasattr(os, 'nice'):
        os.nice(max(0, 10 - os.getpriority(os.PRIO_PROCESS, 0)))
    rows = json.loads(SCENARIOS.read_text())
    if args.phone:
        rows = [row for row in rows if row.get('phone')]
    if args.scenario:
        unknown = set(args.scenario) - {row['id'] for row in rows}
        if unknown:
            parser.error('Unknown scenario IDs: ' + str(sorted(unknown)))
        rows = [row for row in rows if row['id'] in args.scenario]
    if args.fresh_processes:
        report = {'status': 'running', 'scenarios': [], 'fresh_process_per_scenario': True,
                  'package_sha256': hashlib.sha256(args.package.read_bytes()).hexdigest()}
        child = None
        try:
            for row in rows:
                target = output / '_runs' / row['id']
                dump(output / 'current-scenario.json', {'scenario': row['id'], 'run_dir': str(target)})
                command = [sys.executable, str(Path(__file__).resolve()), '--package', str(args.package.resolve()),
                           '--output-dir', str(target), '--scenario', row['id'], '--c4d', str(args.c4d.resolve()),
                           '--hold', str(args.hold), '--ui-timeout', str(args.ui_timeout),
                           '--startup-timeout', str(args.startup_timeout)]
                for flag, value in (('--local-receiver', args.local_receiver), ('--reference-module', args.reference_module)):
                    if value:
                        command.extend([flag, str(value.resolve())])
                if args.interactive_window:
                    command.extend(['--interactive-window', args.interactive_window])
                if args.visible_ui:
                    command.append('--visible-ui')
                if args.window_state:
                    command.extend(['--window-state', args.window_state])
                print('[fresh C4D] ' + row['id'] + ' ' + row['name'], flush=True)
                child = subprocess.Popen(command)
                child.wait()
                summary = json.loads((target / 'summary.json').read_text())
                report['scenarios'].extend(summary['scenarios'])
                shutil.copytree(target / row['id'], output / row['id'])
                dump(output / 'summary.json', report)
            report['status'] = 'completed'
        except (Exception, KeyboardInterrupt) as error:
            report['status'], report['blocker'] = 'blocked', str(error)
            if child and child.poll() is None:
                child.send_signal(signal.SIGINT)
                child.wait(timeout=45)
        finally:
            report['counts'] = {v: sum(r['verdict'] == v for r in report['scenarios'])
                                for v in ('PASS', 'FAIL', 'OBSERVE', 'SKIP', 'INVALID', 'DEFERRED')}
            dump(output / 'summary.json', report)
        return 0 if report['status'] == 'completed' and all(r['verdict'] == 'PASS' for r in report['scenarios']) else 1
    report = {'status': 'preparing', 'scenarios': [], 'started_at': time.time(),
              'application_plugins_disabled': args.core_modules_only, 'no_product_changes': True,
              'package_sha256': hashlib.sha256(args.package.read_bytes()).hexdigest(),
              'packet_package_matches': hashlib.sha256(args.package.read_bytes()).hexdigest() == PACKAGE_SHA,
              'harness_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
              'gui_etiquette_sha256': hashlib.sha256((HERE/'gui_etiquette.py').read_bytes()).hexdigest(),
              'phone': 'not requested', 'checks_are_functional': True}
    process = phone_process = server = host = exchange = etiquette = None
    locked = False
    holder = 'c4d/viewport-matrix'
    devlock = Path.home() / '.device-locks/devlock'
    transport = tempfile.TemporaryDirectory(prefix='m-')  # Unix socket paths must stay below SUN_LEN
    handles = []
    def interrupted(signum, frame):
        raise KeyboardInterrupt('Signal ' + str(signum))
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, interrupted)
    try:
        plugin, manifest = extract_package(args.package.resolve(), output / 'prefs/plugins')
        report['manifest'] = manifest
        if args.local_receiver:
            report['local_receiver_sha256'] = hashlib.sha256(args.local_receiver.read_bytes()).hexdigest()
        reference = build_reference(args, output) if args.build_reference else args.reference_module
        if reference:
            shutil.copytree(reference.resolve(), output / 'prefs/plugins/viewport_reference')
        worker = output / 'worker/MatrixWorker'
        worker.mkdir(parents=True)
        for filename in ('c4d_worker.py', 'viewport_matrix.py', 'viewport_matrix_scenarios.json', 'gui_etiquette.py'):
            shutil.copyfile(HERE / filename, worker / filename)
        (worker / 'matrix.pyp').write_text("import sys, runpy\nfrom pathlib import Path\nsys.path.insert(0,str(Path(__file__).parent))\nrunpy.run_path(str(Path(__file__).with_name('viewport_matrix.py')),run_name='__main__')\n")
        from PIL import Image, ImageDraw
        image = Image.new('RGB', (256, 256), (220, 50, 20))
        draw = ImageDraw.Draw(image)
        for y in range(8):
            for x in range(8):
                if (x + y) % 2:
                    draw.rectangle((x*32, y*32, x*32+31, y*32+31), fill=(30, 150, 220))
        image.save(output / 'checker.png')
        token = secrets.token_hex(32)
        env = {key: value for key, value in os.environ.items() if not key.startswith(('OMNISCIENT_', 'C4D_ACCEPTANCE_', 'C4D_MATRIX_', 'g_'))}
        env['C4D_MATRIX_ACTIVITY'] = os.environ.get('C4D_MATRIX_ACTIVITY', 'enabled')
        env.update(C4D_MATRIX_WORKER='1', C4D_ACCEPTANCE_RUN_DIR=str(output),
                   C4D_ACCEPTANCE_PLUGIN_ROOT=str(plugin), C4D_ACCEPTANCE_TOKEN=token,
                   OMNISCIENT_SESSION_ID='matrix-' + secrets.token_hex(8),
                   OMNISCIENT_C4D_SHM_PATH=str(Path(transport.name) / 'viewport.shm'),
                   OMNISCIENT_C4D_HELPER_SOCKET=str(Path(transport.name) / 'helper.sock'),
                   OMNISCIENT_C4D_HELPER_TCP_PORT='0', OMNISCIENT_C4D_SIGNALING_PORT='0',
                   OMNISCIENT_C4D_CONTROL_UDP_PORT=str(udp_port()), OMNISCIENT_C4D_TO_IOS_UDP_PORT=str(udp_port()),
                   OMNISCIENT_C4D_HELPER_LOG_FILE=str(output / 'helper.log'),
                   OMNISCIENT_C4D_AUTO_OPEN_QR='0', PYTHONDONTWRITEBYTECODE='1')
        command = [str(args.c4d.resolve()), 'g_prefspath=' + str(output / 'prefs'),
                   'g_additionalModulePath=' + str(output / 'worker')]
        if args.core_modules_only:
            command.append('g_modulePath=' + str(args.c4d.resolve().parents[3] / 'corelibs'))
        command.append('g_showSplashScreen=false')
        report['launch_command'] = command
        if args.prepare_only:
            report['status'] = 'prepared_only'
            return 0
        if sys.platform == 'darwin':
            wait_for_lane(output)
            etiquette = Session(output, args.c4d.resolve(), args.interactive_window)
            etiquette.checkpoint()
            report['seeded_preferences'] = seed_c4d(output/'prefs', args.c4d.resolve(), output)
            wait_for_lane(output)  # Recheck after headless preparation, immediately before GUI work.
            etiquette.start()
            report['display'] = etiquette.display
        if args.phone:
            # Acquire only after preparation; never query/install/launch another phone.
            locked = True  # Also release if acquisition is interrupted just after success.
            subprocess.run([str(devlock), 'wait', '13', holder, 'C4D viewport functional subset', '30'], check=True)
            from device_support import BUNDLE, device_call, validate_app
            from run_phone_acceptance import Exchange, http_server, lan_ip
            candidates = [p for p in device_call(['list', 'devices'])['result']['devices']
                          if p.get('hardwareProperties', {}).get('udid') == '00008110-000E55311E84801E']
            if len(candidates) != 1:
                raise RuntimeError('Packet iPhone 13 is absent or ambiguous in paired-device inventory')
            phone = candidates[0]
            lock_state = device_call(['device', 'info', 'lockState', '--device', phone['identifier']], timeout=20)
            if lock_state.get('result', {}).get('passcodeRequired'):
                raise RuntimeError('Manual step: unlock iPhone 13 Pro using its passcode, then rerun the phone subset')
            report['ios_app'] = validate_app(args.ios_app.resolve(), phone)
            device_call(['device', 'install', 'app', '--device', phone['identifier'], str(args.ios_app.resolve())])
            exchange = Exchange(token, output)
            server = http_server(exchange)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            ip = lan_ip()
            env['OMNISCIENT_C4D_ADVERTISED_IP'] = ip
            device_env = json.dumps({'OMNI_BLENDER_RECEIVER_TEST_URL': f'http://{ip}:{server.server_port}/receiver',
                'OMNI_BLENDER_RECEIVER_TEST_TOKEN': token, 'OMNI_BLENDER_RECEIVER_TEST_DURATION': '1200'})
            phone_log = (output / 'device-driver.log').open('w'); handles.append(phone_log)
            phone_process = subprocess.Popen(['xcrun', 'devicectl', 'device', 'process', 'launch', '--device',
                phone['identifier'], '--terminate-existing', '--console', '--timeout', '1220',
                '--environment-variables', device_env, BUNDLE], stdout=phone_log, stderr=subprocess.STDOUT, start_new_session=True)
            report['phone'] = 'requested; one diagnostic process for A-E subset'
        log = (output / 'c4d.log').open('w'); handles.append(log)
        if etiquette:
            etiquette.checkpoint()
            process = launch_background(args.c4d.resolve(), command[1:], env, output/'c4d.log')
            etiquette.process = process
            dump(output/'gui-owned.json', {'pid':process.pid})
            report['launch_method'] = 'LaunchServices open -g -n; explicit env/stdout/stderr; executable PID inventory'
        else:
            process = subprocess.Popen(command, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        report['owned_pid'] = process.pid
        host = Host(output, process, token, args.ui_timeout, etiquette)
        if etiquette:
            etiquette.native_window = lambda placement: host.send('matrix_window', placement=placement)['action_result']
            etiquette.native_state = lambda: host.state().get('mac_window_state')
        end = time.monotonic() + args.startup_timeout
        while time.monotonic() < end:
            state = host.state()
            if state.get('sequence'):
                if etiquette:
                    etiquette.checkpoint()
                    report['placement'] = etiquette.place_main()
                    report['startup_visibility'] = etiquette.observe(state.get('mac_window_state'))
                    report['startup_windows'] = (state.get('mac_window_state') or {}).get('windows', [])
                    report['home_on_startup'] = state.get('home_on_startup')
                report['c4d_version'] = state['c4d_version']
                break
            time.sleep(.2)
        else:
            raise RuntimeError('Startup blocked: no worker heartbeat; inspect c4d.log and License Manager')
        for row in rows:
            print('[matrix] ' + row['id'] + ' ' + row['name'], flush=True)
            result = run_row(host, row, args, exchange)
            if result['verdict'] == 'INVALID' and not args.window_state and etiquette and not result.get('concurrent_dcc_pids'):
                # One bounded retry; retain the invalid attempt and never call it FAIL.
                target = output/(row['id']+'-invalid-attempt')
                (output/row['id']).rename(target)
                if etiquette.observe().get('visible'):
                    result = run_row(host, row, args, exchange)
                    result['invalid_attempt'] = str(target)
                else:
                    shutil.copytree(target, output/row['id'])
            report['scenarios'].append(result)
            dump(output / 'summary.json', report)
            if process.poll() is not None:
                report['blocker'] = 'C4D exited during ' + row['id'] + '; remaining rows require a fresh isolated launch'
                break
            if exchange and result.get('impossible') and 'pairing' in result['impossible']:
                report['phone'] = result['impossible']
                break
        report['status'] = 'completed'
    except (Exception, KeyboardInterrupt) as error:
        report['status'], report['blocker'] = 'blocked', str(error)
    finally:
        if exchange:
            exchange.send('finish')
        if host and process and process.poll() is None:
            try:
                host.send('finish', timeout=8)
                host.send('matrix_quit', timeout=2)
                process.wait(timeout=5)
            except C4DExited:
                pass
            except Exception as error:
                report['shutdown_observation'] = str(error)
        for owned in (phone_process, process):
            try:
                stop_owned(owned)
            except Exception as error:
                report.setdefault('cleanup_errors', []).append(str(error))
        if etiquette:
            try:
                report['gui_cleanup'] = etiquette.cleanup()
            except Exception as error:
                report.setdefault('cleanup_errors', []).append(str(error))
        if server:
            try:
                server.shutdown(); server.server_close()
            except Exception as error:
                report.setdefault('cleanup_errors', []).append(str(error))
        if locked:
            released = subprocess.run([str(devlock), 'release', '13', holder], capture_output=True, text=True)
            report['device_lock_released'] = released.returncode == 0
            if released.returncode:
                report.setdefault('cleanup_errors', []).append(released.stdout + released.stderr)
        for handle in handles:
            handle.close()
        transport.cleanup()
        (output / 'c4d-command.json').unlink(missing_ok=True)
        done = {result['scenario']['id'] for result in report['scenarios']}
        for row in rows:
            if row['id'] not in done:
                folder = output / row['id']; folder.mkdir(exist_ok=True)
                reason = report.get('blocker', 'Not executed')
                result = {'scenario': row, 'verdict': 'SKIP', 'reason': reason,
                          'executed': False, 'captured_png': None, 'reference_png': None,
                          'checks': {'cadence': None, 'content': None, 'exceptions': None, 'responsive': None}}
                dump(folder / 'metrics.json', result)
                (folder / 'log-excerpt.txt').write_text(reason + '\n')
                report['scenarios'].append(result)
        report['counts'] = {v: sum(r['verdict'] == v for r in report['scenarios'])
                            for v in ('PASS', 'FAIL', 'OBSERVE', 'SKIP', 'INVALID', 'DEFERRED')}
        dump(output / 'summary.json', report)
        print(json.dumps({'status': report['status'], 'counts': report['counts'],
                          'blocker': report.get('blocker'), 'output': str(output)}), flush=True)
    return 0 if report['status'] == 'prepared_only' or (report['status'] == 'completed' and not report['counts']['FAIL'] and not report['counts']['SKIP'] and not report['counts']['OBSERVE'] and not report['counts']['INVALID'] and not report['counts']['DEFERRED']) else 1


if __name__ == '__main__':
    if os.environ.get('C4D_MATRIX_WORKER') == '1':
        register_worker()
    else:
        raise SystemExit(main())
