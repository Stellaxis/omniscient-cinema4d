"""Observer-only message worker staged as .pyp in the disposable bench install."""
import math
import os
from pathlib import Path
import sys

import c4d
sys.path.insert(0, str(Path(__file__).resolve().parent))
from c4d_worker import AcceptanceWorker, PluginMessage, bootstrap


class LatencyWorker(AcceptanceWorker):
    def __init__(self):
        super().__init__()
        self.baseline = None
        self.live_release_event = 0
        self.release_observer_installed = False
        self.preflight_capture_ok = False
        self.preflight_capture_error = ''

    def make_scene(self):
        super().make_scene()
        self.doc.SetDocumentName('Omniscient C4D latency bench — disposable')
        # Explicit centimetres, with the same physical positions/dimensions as
        # the Maya metre/Y-up and frozen Blender metre/Z-up scenes.
        units = c4d.UnitScaleData()
        units.SetUnitScale(1.0, c4d.DOCUMENT_UNIT_CM)
        self.doc[c4d.DOCUMENT_DOCUNIT] = units
        self.cam.SetAbsPos(c4d.Vector(0, 130, -600))
        self.cam.SetAbsRot(c4d.Vector(0))
        self.cam[c4d.CAMERAOBJECT_APERTURE] = 36.0
        self.cam[c4d.CAMERAOBJECT_FOV] = 2 * math.atan(18 / 35)
        self.baseline = c4d.Matrix(self.cam.GetMg())
        for index in range(3):
            cube = self.doc.SearchObject('Acceptance cube ' + str(index))
            cube[c4d.PRIM_CUBE_LEN] = c4d.Vector(110)
            cube.SetAbsPos(c4d.Vector((index - 1) * 150, 0, index * 100))
            cube[c4d.ID_BASEOBJECT_USECOLOR] = c4d.ID_BASEOBJECT_USECOLOR_ALWAYS
            cube[c4d.ID_BASEOBJECT_COLOR] = c4d.Vector(
                *[1 if channel == index else .15 for channel in range(3)])
        bd = self.doc.GetActiveBaseDraw()
        editor = bd.GetEditorCamera()
        editor.SetMg(c4d.Matrix(self.baseline))
        editor[c4d.CAMERAOBJECT_APERTURE] = 36.0
        editor[c4d.CAMERAOBJECT_FOV] = 2 * math.atan(18 / 35)
        render = self.doc.GetActiveRenderData()
        render[c4d.RDATA_XRES], render[c4d.RDATA_YRES] = 1280, 720
        # Select via the same routed production mode commands as the phone.
        self.runtime.router.route({'type': 'render_mode', 'mode': 'solid'})
        self.runtime.router.route({'type': 'viewport_mode',
                                   'mode': os.environ['C4D_LATENCY_CAPTURE_MODE']})
        c4d.EventAdd()

    def execute(self, command):
        if not self.release_observer_installed:
            original = self.runtime.actions._emit_control_trace_applied
            def observed_apply(payload, *args, **kwargs):
                original(payload, *args, **kwargs)
                if payload.get('action') == 'release_live_camera':
                    self.live_release_event = int(payload.get('controlEventId', 0))
            self.runtime.actions._emit_control_trace_applied = observed_apply
            self.release_observer_installed = True
        if command.get('action') == 'restore':
            if self.live_release_event != command['release_event']:
                raise RuntimeError('Phone camera release has not been applied')
            self.runtime.actions._set_document_frame(self.doc, 0, 30)
            self.cam.SetMg(c4d.Matrix(self.baseline))
            self.doc.GetActiveBaseDraw().GetEditorCamera().SetMg(c4d.Matrix(self.baseline))
            self.runtime.actions._reset_camera_input_state()
            self.runtime.actions.request_redraw()
            c4d.EventAdd()
        elif command.get('action') == 'source_idle':
            pass  # Three static cubes already provide the idle image baseline.
        elif command.get('action') == 'preflight_draw':
            c4d.documents.SetActiveDocument(self.doc)
            self.runtime.actions._sync_draw_views(c4d)
        elif command.get('action') == 'preflight_capture':
            # No peer means the production frame clock correctly stays idle.
            # This explicit GUI-only command checks one real native/ring frame;
            # it neither fakes a connection nor drains production actions.
            capture = self.runtime.session.viewport_capture
            self.preflight_capture_ok = bool(capture.capture_tick(force=True))
            self.preflight_capture_error = '' if self.preflight_capture_ok else str(capture.last_error())
        else:
            super().execute(command)
        if command.get('action') == 'start':
            self.runtime._apply_stream_config({'width': 1280, 'height': 720, 'fps': 30,
                'depth_enabled': False, 'latency_telemetry_enabled': True})

    def observe(self):
        result = super().observe()
        capture = self.runtime.session.viewport_capture
        native = capture._native_boundary
        if not getattr(native, '_capture_pose_fn', None):
            raise RuntimeError('Package lacks exact rendered-pose latency ABI; build candidate 30 first')
        metadata = getattr(capture, '_last_payload_metadata', None) or {}
        cfg = self.runtime.session.config
        focal_length = None
        if self.doc is not None:
            bd = self.doc.GetActiveBaseDraw()
            camera = bd.GetSceneCamera(self.doc) if bd.HasCameraLink() else bd.GetEditorCamera()
            if camera is not None:
                focal_length = float(camera[c4d.CAMERAOBJECT_APERTURE]) / (
                    2 * math.tan(float(camera[c4d.CAMERAOBJECT_FOV]) / 2))
        result.update(streaming=self.runtime.is_running(), live_release_event=self.live_release_event,
            preflight_capture_ok=self.preflight_capture_ok, preflight_capture_error=self.preflight_capture_error,
            source_frames=capture.stats.frames_written, active_capture_backend=capture._last_color_source,
            capture_profile={'scene_capture_mode': result.get('capture_mode'),
                'requested_resolution': '720p', 'configured_width': cfg.width, 'configured_height': cfg.height,
                'target_fps': cfg.target_fps, 'render_mode': result.get('render_mode'),
                'latency_telemetry_enabled': cfg.latency_telemetry_enabled,
                'focal_length_mm': focal_length,
                'last_payload_width': metadata.get('width'), 'last_payload_height': metadata.get('height'),
                'last_payload_capture_mode': metadata.get('captureMode'),
                'last_payload_capture_time_ns': metadata.get('captureTimeNs'),
                'last_payload_rendered_pose_epoch_ns': metadata.get('renderedPoseEpochNs'),
                'last_payload_control_event_id': metadata.get('controlEventId')})
        return result


if __name__ == '__main__':
    registered = c4d.plugins.RegisterMessagePlugin(id=1098971, str='Omniscient Latency Worker', info=0, dat=LatencyWorker())
    bootstrap('registered' if registered else 'registration_failed')
