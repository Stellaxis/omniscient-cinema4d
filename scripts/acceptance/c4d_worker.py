"""Test-only C4D message plugin; staged as .pyp only in isolated acceptance installs."""
import json
import math
import os
from pathlib import Path
import sys
import time
import traceback

import c4d

RUN_DIR = Path(os.environ['C4D_ACCEPTANCE_RUN_DIR'])
PLUGIN_ROOT = Path(os.environ['C4D_ACCEPTANCE_PLUGIN_ROOT'])
TOKEN = os.environ['C4D_ACCEPTANCE_TOKEN']
def bootstrap(stage, **fields):
    path = RUN_DIR / 'worker-bootstrap.json'
    path.write_text(json.dumps({'stage': stage, 'observed_at': time.time(), **fields}) + '\n')

bootstrap('importing', python_version=sys.version.split()[0], module_name=__name__)
sys.path.insert(0, str(PLUGIN_ROOT / 'lib'))
try:
    from stream.runtime import get_stream_runtime
except Exception as error:
    bootstrap('import_failed', error=str(error), traceback=traceback.format_exc())
    raise


def save_state(value):
    temporary = RUN_DIR / 'c4d-state.tmp'
    temporary.write_text(json.dumps(value, separators=(',', ':')))
    temporary.replace(RUN_DIR / 'c4d-state.json')


class AcceptanceWorker(c4d.plugins.MessageData):
    def __init__(self):
        self.runtime = None
        self.doc = None
        self.cam = None
        self.command_id = 0
        self.sequence = 0
        self.error = ''
        self.finished = False
        self.reentrant = False
        self.last_timeline = {}
        self.last_requested_timeline = {}
        self.production_message_plugin_registered = False
        self.runtime_module_paths = {}

    def GetTimer(self):
        return 100

    def make_scene(self):
        self.doc = c4d.documents.BaseDocument()
        self.doc.SetDocumentName('Omniscient C4D phone acceptance — disposable')
        self.doc.SetFps(30)
        self.doc.SetMinTime(c4d.BaseTime(0, 30))
        self.doc.SetMaxTime(c4d.BaseTime(600, 30))
        self.doc.SetLoopMinTime(c4d.BaseTime(0, 30))
        self.doc.SetLoopMaxTime(c4d.BaseTime(600, 30))
        self.cam = c4d.BaseObject(c4d.Ocamera)
        self.cam.SetName('OmniscientCamera')
        self.cam.SetAbsPos(c4d.Vector(0, 130, -600))
        self.cam[c4d.CAMERAOBJECT_APERTURE] = 36.0
        self.cam[c4d.CAMERAOBJECT_FOV] = 2.0 * math.atan(18.0 / 35.0)
        self.doc.InsertObject(self.cam)
        for index in range(3):
            cube = c4d.BaseObject(c4d.Ocube)
            cube.SetName('Acceptance cube ' + str(index))
            cube.SetAbsPos(c4d.Vector((index - 1) * 180, 0, 200 + index * 90))
            self.doc.InsertObject(cube)
        c4d.documents.InsertBaseDocument(self.doc)
        c4d.documents.SetActiveDocument(self.doc)
        bd = self.doc.GetActiveBaseDraw()
        if bd:
            bd.SetSceneCamera(self.cam)
        c4d.EventAdd()

    def execute(self, command):
        action = command.get('action')
        if action == 'start':
            if self.doc is None:
                self.make_scene()
            if not self.runtime.start_stream(session_id=os.environ['OMNISCIENT_SESSION_ID']):
                raise RuntimeError(self.runtime.session.status.last_error or 'Stream did not start')
        elif action == 'pause':
            if not self.runtime.pause_stream():
                raise RuntimeError('Host pause failed')
        elif action == 'resume':
            if not self.runtime.resume_stream():
                raise RuntimeError('Host resume failed')
        elif action == 'frame_snapshot':
            capture = self.runtime.session.viewport_capture
            width, height = capture._last_good_width, capture._last_good_height
            rgba = capture._last_good_rgba
            if width <= 0 or height <= 0 or len(rgba) != width * height * 4:
                raise RuntimeError('No complete native RGBA snapshot')
            # Save exact pre-encode bytes, without changing capture or rendering.
            name = 'native-frame-' + str(self.command_id)
            (RUN_DIR / (name + '.rgba')).write_bytes(rgba)
            (RUN_DIR / (name + '.json')).write_text(json.dumps({'width':width, 'height':height,
                'orientation':'bottom_up', 'format':'RGBA8', 'source':capture._last_color_source,
                'file':name + '.rgba'}) + '\n')
        elif action == 'finish':
            self.runtime.shutdown()
            self.runtime.on_main_thread_event()
            self.finished = True
        else:
            raise RuntimeError('Unknown host acceptance command')

    def observe(self):
        self.sequence += 1
        snapshot = self.runtime.get_diagnostics_snapshot()
        result = {'sequence': self.sequence, 'observed_at': time.time(), 'command_id': self.command_id,
                  'error': self.error, 'finished': self.finished, 'c4d_version': c4d.GetC4DVersion(),
                  'plugin_root': str(PLUGIN_ROOT), 'helper_path': self.runtime.helper_process.config.executable_path,
                  'native': self.runtime.session.viewport_capture._native_boundary.snapshot(),
                  'session': snapshot['session'], 'config': snapshot['config'],
                  'counters': snapshot['counters'], 'health': snapshot['health'],
                  'pairing': self.runtime.get_pairing_info(), 'timeline': self.last_timeline,
                  'requested_timeline': self.last_requested_timeline,
                  'production_message_plugin_registered': self.production_message_plugin_registered,
                  'runtime_module_paths': self.runtime_module_paths,
                  'worker_timer_drains_stream_actions': False,
                  'helper_alive': self.runtime.helper_process.is_running(),
                  'broker_alive': bool(self.runtime.signaling._thread and self.runtime.signaling._thread.is_alive()),
                  'capture_activity_active': bool(getattr(getattr(self.runtime, '_capture_activity', None), 'active', False)),
                  'capture_running': self.runtime.session.viewport_capture.is_running()}
        # Helper status includes run/session tokens; retain only observations needed by checks.
        result['session'].pop('last_helper_status', None)
        if self.doc is not None:
            fps = self.doc.GetFps()
            keys, transforms = self.runtime.actions._camera_keyframes(self.cam, fps)
            pos = self.cam.GetAbsPos()
            rotation = self.cam.GetAbsRot()
            bd = self.doc.GetActiveBaseDraw()
            scans = []
            for name in self.runtime.actions._iter_scan_object_names(self.doc):
                obj = self.doc.SearchObject(name)
                points = obj.GetAllPoints() if obj is not None else []
                scans.append({'name': name, 'points': len(points),
                              'polygons': obj.GetPolygonCount() if obj is not None else 0,
                              'extent': max((max(abs(p.x), abs(p.y), abs(p.z)) for p in points), default=0)})
            result.update({'frame': self.doc.GetTime().GetFrame(fps), 'fps': fps,
                           'timeline_start': self.doc.GetMinTime().GetFrame(fps),
                           'timeline_end': self.doc.GetMaxTime().GetFrame(fps),
                           'timeline_end_infinite': self.runtime.actions._is_timeline_end_infinite(self.doc),
                           'camera_position': [pos.x, pos.y, pos.z],
                           'camera_rotation': [rotation.x, rotation.y, rotation.z],
                           'capture_mode': self.runtime.actions._current_viewport_capture_mode(self.doc),
                           'camera_linked': bool(bd and bd.HasCameraLink()),
                           'render_mode': self.runtime.actions._current_render_mode(self.doc),
                           'render_textures': bool(bd and bd[c4d.BASEDRAW_DATA_TEXTURES]),
                           'render_hq': bool(bd and bd[c4d.BASEDRAW_DATA_HQ_VIEWPORT]),
                           'scans': scans, 'scan_anchor_id': self.runtime.actions._scan_active_anchor_id,
                           'motion_origin_id': self.runtime.actions._ar_last_origin_id,
                           'ar_applied_samples': getattr(self.runtime.actions, '_ar_applied_samples', 0),
                           'ar_applied_motion_seq': getattr(self.runtime.actions, '_ar_applied_motion_seq', 0),
                           'ar_joystick_yaw': getattr(self.runtime.actions, '_ar_joystick_yaw', 0),
                           'ar_active': time.monotonic() < getattr(self.runtime.actions, '_ar_active_until', 0),
                           'fps_applied_samples': getattr(self.runtime.actions, '_fps_applied_samples', 0),
                           'stabilization': {'version':self.runtime.actions._stabilization_config_version,
                               'rotation':self.runtime.actions._stabilize_rotation,
                               'translation':self.runtime.actions._stabilize_translation},
                           'focal_length': self.runtime.actions._active_scene_camera_focal_length_mm(self.doc),
                           'keyframe_count': len(keys), 'transform_keyframe_count': len(transforms),
                           'camera_anim_override_active': self.runtime.actions._camera_anim_override_active,
                           'camera_tracks_disabled': sum(
                               self.runtime.actions._get_track_animation_enabled(track) is False
                               for track in self.runtime.actions._iter_camera_tracks(self.cam)),
                           'playing': self.runtime.actions._timeline_playing,
                           'recording': self.runtime.actions._timeline_recording,
                           'viewport_source': self.runtime.session.viewport_capture._last_color_source,
                           'viewport_luma': self.runtime.session.viewport_capture._last_frame_luma_avg})
        return result

    def CoreMessage(self, mid, bc):
        if mid != c4d.MSG_TIMER or self.reentrant:
            return True
        self.reentrant = True
        try:
            if self.runtime is None:
                if not c4d.plugins.FindPlugin(1063029, c4d.PLUGINTYPE_COREMESSAGE):
                    raise RuntimeError('Production stream message plugin is missing')
                self.production_message_plugin_registered = True
                self.runtime = get_stream_runtime()
                for name, owner in (('runtime', self.runtime), ('actions', self.runtime.actions)):
                    module_path = Path(sys.modules[owner.__class__.__module__].__file__).resolve()
                    if not module_path.is_relative_to(PLUGIN_ROOT.resolve()):
                        raise RuntimeError('Runtime module loaded outside the installed package: ' + str(module_path))
                    self.runtime_module_paths[name] = str(module_path)
                self.runtime.state_publisher.register_sink(self.on_state)
            command_path = RUN_DIR / 'c4d-command.json'
            if command_path.exists() and command_path.stat().st_size <= 4096:
                command = json.loads(command_path.read_text())
                if command.get('token') == TOKEN and int(command.get('id', 0)) > self.command_id:
                    self.command_id = int(command['id'])
                    self.execute(command)
            # The packaged OmniscientMessage handles SDK stream events. The
            # test timer observes them; an extra drain here changes camera
            # updates and can consume a capture ticket ahead of its handler.
            save_state(self.observe())
        except Exception as error:
            self.error = str(error)
            traceback.print_exc()
            save_state({'sequence': self.sequence, 'observed_at': time.time(), 'command_id': self.command_id,
                        'error': self.error, 'finished': self.finished})
        finally:
            self.reentrant = False
        return True

    def on_state(self, payload):
        if payload.get('type') == 'timeline_state':
            self.last_timeline = dict(payload)
            if payload.get('snapshot_reason'):
                self.last_requested_timeline = dict(payload)


def PluginMessage(mid, data):
    if mid in (getattr(c4d, 'C4DPL_ENDACTIVITY', -1), getattr(c4d, 'C4DPL_END', -2)):
        get_stream_runtime().shutdown()
    return True


if __name__ == '__main__':
    registered = c4d.plugins.RegisterMessagePlugin(id=1098971, str='Omniscient Acceptance Worker', info=0, dat=AcceptanceWorker())
    bootstrap('registered' if registered else 'registration_failed')
