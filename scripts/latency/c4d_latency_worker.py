"""Observer-only message worker staged as .pyp in the disposable bench install."""
import math
import json
import time
import os
from pathlib import Path
import sys

import c4d
sys.path.insert(0, str(Path(__file__).resolve().parent))
from c4d_worker import AcceptanceWorker, PluginMessage, bootstrap


def retain_frame_checkpoints(frame, capture, output, *, cycle=0, scene=0):
    row = dict(frame_id=frame.frame_id, captureTimeNs=frame.metadata.get('captureTimeNs'),
        hostCheckpoints=frame.metadata.get('hostCheckpoints', []),
        hostFrameCheckpoints=list(capture._host_frame_checkpoints),
        nativeCaptureSource=frame.metadata.get('nativeCaptureSource', 'unknown'),
        nativeAcquisitionId=frame.metadata.get('nativeAcquisitionId'),
        nativeCaptureRenderEpochNs=frame.metadata.get('nativeRenderEpochNs', frame.metadata.get('nativeCaptureRenderEpochNs')),
        streamGeneration=frame.metadata.get('streamGeneration'), sourceRenderId=frame.metadata.get('sourceRenderId'),
        presentationGeneration=frame.metadata.get('presentationGeneration'),
        colorFrameReused=frame.metadata.get('colorFrameReused'), cycle=cycle, scene=scene)
    with (output / 'host-frame-checkpoints.jsonl').open('a') as log:
        log.write(json.dumps(row) + '\n')


class LatencyWorker(AcceptanceWorker):
    def __init__(self):
        super().__init__()
        self.baseline = None
        self.live_release_event = 0
        self.release_observer_installed = False
        self.preflight_prior_before = None
        self.preflight_capture_completed_id = 0
        self.preflight_capture_ok = False
        self.preflight_capture_error = ''
        self.preflight_motion_steps = 0
        self.preflight_frame_metadata = {}
        self.preflight_probe_failures = 0
        self.preflight_frame_measurement = {}
        self.record_insert_frames = []
        self.bench_observers_installed = False
        self.bench_cycle = 0
        self.bench_scene = 0
        self.bench_documents = []
        self.bench_faults = None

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
        if os.environ.get('C4D_LATENCY_STEP_INPUT'):
            self.make_step_checker_ground()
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

    def make_step_checker_ground(self):
        # Geometric holes preserve contrast in production Solid without textures.
        points = [c4d.Vector((x - 10) * 100, -56, (z - 10) * 100)
                  for z in range(21) for x in range(21)]
        faces = [(z * 21 + x, (z + 1) * 21 + x,
                  (z + 1) * 21 + x + 1, z * 21 + x + 1)
                 for z in range(20) for x in range(20) if (x + z) % 2 == 0]
        floor = c4d.PolygonObject(len(points), len(faces))
        floor.SetName('Acceptance geometric checker ground')
        floor.SetAllPoints(points)
        for i, face in enumerate(faces):
            floor.SetPolygon(i, c4d.CPolygon(*face))
        floor[c4d.ID_BASEOBJECT_USECOLOR] = c4d.ID_BASEOBJECT_USECOLOR_ALWAYS
        floor[c4d.ID_BASEOBJECT_COLOR] = c4d.Vector(.8)
        floor.Message(c4d.MSG_UPDATE)
        self.doc.InsertObject(floor)

    def execute(self, command):
        # C4D module loading changes cwd after Popen. Keep the explicitly
        # requested in-worktree sandbox's short relative Unix socket local.
        if command.get('action') == 'start' and os.environ.get('C4D_LATENCY_SOCKET_CWD'):
            os.chdir(os.environ['C4D_LATENCY_SOCKET_CWD'])
        if os.environ.get('OMNI_BENCH_ISOLATED_ROOT'):
            if self.bench_faults is None:
                from bench_fault_worker import FaultWorker
                self.bench_faults = FaultWorker(self.runtime, Path(os.environ['C4D_ACCEPTANCE_RUN_DIR']), 'c4d')
            if self.bench_faults.execute(command):
                return
        if command.get('action') == 'stop':
            self.runtime.stop_stream()
            self.bench_cycle += 1
            return
        if command.get('action') == 'bench_scene_switch':
            self.bench_documents.append(self.doc)
            self.doc = self.cam = None
            self.bench_scene += 1
            self.make_scene()
            c4d.documents.SetActiveDocument(self.doc)
            return
        if command.get('action') == 'finish':
            if self.bench_faults:
                self.bench_faults.close()
            for doc in self.bench_documents:
                c4d.documents.KillDocument(doc)
            self.bench_documents.clear()
        if command.get('action') == 'start' and not self.bench_observers_installed:
            capture = self.runtime.session.viewport_capture
            original_frame = capture._record_written_frame
            def observed_frame(frame):
                original_frame(frame)
                retain_frame_checkpoints(frame, capture, Path(os.environ['C4D_ACCEPTANCE_RUN_DIR']), cycle=self.bench_cycle, scene=self.bench_scene)
            capture._record_written_frame = observed_frame
            original_insert = self.runtime.actions._insert_camera_record_keyframes
            def observed_insert(*args, **kwargs):
                result = original_insert(*args, **kwargs)
                if result:
                    self.record_insert_frames.append(kwargs['frame'])
                return result
            self.runtime.actions._insert_camera_record_keyframes = observed_insert
            self.bench_observers_installed = True
        if not self.release_observer_installed:
            original = self.runtime.actions._emit_control_trace_applied
            def observed_apply(payload, *args, **kwargs):
                original(payload, *args, **kwargs)
                if not isinstance(payload, dict):
                    return
                # Observe the actual production apply; never drive the action queue.
                if payload.get('controlEventId'):
                    with (Path(os.environ['C4D_ACCEPTANCE_RUN_DIR']) / 'host-control-applied.jsonl').open('a') as log:
                        log.write(json.dumps({'event': payload['controlEventId'],
                            'applied_monotonic': time.monotonic()}) + '\n')
                if payload.get('action') == 'release_live_camera':
                    self.live_release_event = int(payload.get('controlEventId', 0))
            self.runtime.actions._emit_control_trace_applied = observed_apply
            self.release_observer_installed = True
        if command.get('action') in ('restore', 'bench_reset'):
            if self.live_release_event != command['release_event']:
                raise RuntimeError('Phone camera release has not been applied')
            self.runtime.actions._set_document_frame(self.doc, 0, 30)
            self.cam.SetMg(c4d.Matrix(self.baseline))
            self.doc.GetActiveBaseDraw().GetEditorCamera().SetMg(c4d.Matrix(self.baseline))
            self.runtime.actions._reset_camera_input_state()
            self.runtime.actions.request_redraw()
            c4d.EventAdd()
        elif command.get('action') == 'checker_ground':
            old = self.doc.SearchObject('Acceptance geometric checker ground')
            if old:
                old.Remove()
            self.make_step_checker_ground()
            c4d.EventAdd()
        elif command.get('action') == 'source_idle':
            pass  # Three static cubes already provide the idle image baseline.
        elif command.get('action') == 'preflight_draw':
            native = self.runtime.session.viewport_capture._native_boundary
            with native._lock:
                self.preflight_prior_before = native._read_perf_counters_locked() or {}
            if command.get('moving'):
                self.preflight_motion_steps += 1
                matrix = c4d.Matrix(self.baseline)
                matrix.off.x += 50.0 * math.sin(self.preflight_motion_steps * 0.15)
                self.cam.SetMg(matrix)
                self.doc.GetActiveBaseDraw().GetEditorCamera().SetMg(matrix)
            c4d.documents.SetActiveDocument(self.doc)
            self.runtime.actions._sync_draw_views(c4d)
        elif command.get('action') == 'preflight_capture':
            # No peer means the production frame clock correctly stays idle.
            # This explicit GUI-only command checks one real native/ring frame;
            # it neither fakes a connection nor drains production actions.
            capture = self.runtime.session.viewport_capture
            if command.get('moving') and (os.environ.get('OMNISCIENT_C4D_POST_DRAW_PUBLISH', '1') == '1'
                    or 'OMNISCIENT_C4D_DEFERRED_READ_MS' in os.environ):
                self.preflight_motion_steps += 1
                matrix = c4d.Matrix(self.baseline)
                matrix.off.x += 50.0 * math.sin(self.preflight_motion_steps * 0.15)
                self.cam.SetMg(matrix)
                self.doc.GetActiveBaseDraw().GetEditorCamera().SetMg(matrix)
            post_draw = os.environ.get('OMNISCIENT_C4D_POST_DRAW_PUBLISH', '1') == '1'
            deferred = os.environ.get('OMNISCIENT_C4D_DEFERRED_READ_MS') is not None
            native = capture._native_boundary
            with native._lock:
                before = native._read_perf_counters_locked() or {}
            if not (post_draw or deferred) and self.preflight_prior_before is not None:
                before = self.preflight_prior_before
                self.preflight_prior_before = None
            actions = self.runtime.actions
            runtime_draws = [0]
            original_draw = actions._sync_draw_views
            def counted_draw(*args, **kwargs):
                runtime_draws[0] += 1
                return original_draw(*args, **kwargs)
            actions._sync_draw_views = counted_draw
            api_times = []
            original_api = getattr(native, '_capture_presentation_fn', None)
            def timed_api(*args):
                api_start = time.perf_counter_ns()
                try:
                    return original_api(*args)
                finally:
                    api_times.append(time.perf_counter_ns() - api_start)
            if callable(original_api):
                native._capture_presentation_fn = timed_api
            started = time.perf_counter_ns()
            def read_and_record():
                try:
                    self.preflight_capture_ok = bool(capture.capture_tick(force=True))
                finally:
                    if post_draw:
                        capture.finish_capture_due_draw()
                    actions._sync_draw_views = original_draw
                    if callable(original_api):
                        native._capture_presentation_fn = original_api
                with native._lock:
                    after = native._read_perf_counters_locked() or {}
                def delta(key):
                    return after.get(key, 0) - before.get(key, 0)
                self.preflight_frame_measurement = dict(
                    runtime_draws=runtime_draws[0], native_draws=delta('post_draw_draws'),
                    read_ns=delta('post_draw_read_ns_total') if (post_draw or deferred) else None,
                    draw_ns=delta('post_draw_draw_ns_total') if (post_draw or deferred) else None,
                    hits=delta('post_draw_hits'), fallback_after_draw=delta('post_draw_fallback_after_draw'),
                    native_capture_api_ns=sum(api_times) if api_times else None,
                    capture_tick_ns=time.perf_counter_ns() - started,
                    source=native.last_capture_source,
                    split_read={key: value for key, value in after.items() if key.startswith('read_')},
                    read_counts={point: delta('read_' + point + '_reads') for point in ('prior', 'post', 'double')},
                    fallbacks={key: delta(key) for key in after if key.startswith('post_draw_skip_')},
                    load_average_1m=os.getloadavg()[0])
                self.preflight_capture_error = '' if self.preflight_capture_ok else str(capture.last_error())
                # Keep the actual just-written row before expression preparation
                # can invalidate the publication cache via document events.
                self.preflight_frame_metadata = dict(capture._last_payload_metadata or {})
                self.preflight_capture_completed_id = command.get('id', 0)
                render = self.preflight_frame_metadata.get('nativeCaptureRenderEpochNs', 0)
                published = self.preflight_frame_metadata.get('hostPublishCompleteEpochNs', 0)
                self.preflight_frame_measurement['render_to_publish_ns'] = published - render if render and published >= render else None
                if command.get('moving') and (post_draw or deferred) and self.preflight_capture_ok:
                    # GUI-only comparator probe: create a real pending request for
                    # the just-published draw, then run the normal pre-draw producer.
                    # Never publish the extra probe as a phone/stream frame.
                    cfg = self.runtime.session.config
                    if capture._native_boundary.capture_rgba(cfg.width, cfg.height,
                            flags=capture._native_capture_flags) is None:
                        self.preflight_probe_failures += 1
                    else:
                        self.doc.ExecutePasses(None, True, True, True, c4d.BUILDFLAGS_NONE)
                        self.runtime.actions._sync_draw_views(c4d, animate=True)

            if deferred:
                c4d.documents.SetActiveDocument(self.doc)
                actions.request_redraw(document_changed=False)
                actions.flush_redraw(capture_due=True, defer_notification=True)
                original_capture = self.runtime._capture_on_main_thread
                def deferred_capture():
                    try:
                        read_and_record()
                    finally:
                        self.runtime._capture_on_main_thread = original_capture
                self.runtime._capture_on_main_thread = deferred_capture
                self.runtime.schedule_deferred_read()
            else:
                if post_draw:
                    c4d.documents.SetActiveDocument(self.doc)
                    actions.request_redraw(document_changed=False)
                    actions.flush_redraw(capture_due=True, native_draw_arm=capture.arm_capture_due_draw)
                read_and_record()

        else:
            super().execute(command)
        if command.get('action') == 'start':
            self.runtime._apply_stream_config({'width': 1280, 'height': 720, 'fps': 30,
                'depth_enabled': False, 'latency_telemetry_enabled': True})
            # start_stream clears queued actions. Route the fixture profile
            # after startup so the production SDK handler can apply it.
            self.runtime.router.route({'type': 'render_mode', 'mode': 'solid'})
            self.runtime.router.route({'type': 'viewport_mode',
                                       'mode': os.environ['C4D_LATENCY_CAPTURE_MODE']})

    def observe(self):
        result = super().observe()
        result['worker_cwd'] = os.getcwd()
        result['helper_socket_path'] = self.runtime.helper_process.config.socket_path
        result['helper_pid'] = self.runtime.helper_process.pid
        result['helper_process_rc'] = self.runtime.helper_process.poll()
        capture = self.runtime.session.viewport_capture
        native = capture._native_boundary
        if not getattr(native, '_capture_pose_fn', None):
            raise RuntimeError('Package lacks exact rendered-pose latency ABI; build candidate 30 first')
        metadata = getattr(capture, '_last_payload_metadata', None) or self.preflight_frame_metadata
        cfg = self.runtime.session.config
        focal_length = None
        if self.doc is not None:
            bd = self.doc.GetActiveBaseDraw()
            camera = bd.GetSceneCamera(self.doc) if bd.HasCameraLink() else bd.GetEditorCamera()
            if camera is not None:
                focal_length = float(camera[c4d.CAMERAOBJECT_APERTURE]) / (
                    2 * math.tan(float(camera[c4d.CAMERAOBJECT_FOV]) / 2))
        # Observation runs before the first start creates the acceptance scene.
        transforms = (self.runtime.actions._camera_keyframes(self.cam, self.doc.GetFps())[1]
                      if self.doc is not None and self.cam is not None else {})
        result['bench_cycle'] = self.bench_cycle
        result['bench_scene'] = self.bench_scene
        if self.bench_faults:
            result['bench_fault'] = self.bench_faults.observe()
        result['viewport_frame'] = dict(metadata)
        result['helper_pid'] = self.runtime.helper_process.pid
        result['resources'] = dict(shared_memory=self.runtime.helper_process.config.shared_memory_path,
            helper_socket=self.runtime.helper_process.config.socket_path)
        result['recorded_key_frames'] = sorted(transforms)
        result['record_insert_frames'] = list(self.record_insert_frames)
        result['early_joystick_redraw'] = os.environ.get('OMNISCIENT_C4D_EARLY_JOYSTICK_REDRAW', '0')
        result.update(streaming=self.runtime.is_running(), live_release_event=self.live_release_event,
            preflight_motion_steps=self.preflight_motion_steps,
            preflight_capture_completed_id=self.preflight_capture_completed_id,
            preflight_probe_failures=self.preflight_probe_failures,
            preflight_frame_measurement=self.preflight_frame_measurement,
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
