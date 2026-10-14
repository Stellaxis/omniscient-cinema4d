import hashlib
import importlib.util
import json
import os
from pathlib import Path
import socket
import stat
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'Omniscient/lib'))
sys.path.insert(0, str(ROOT / 'scripts/acceptance'))
from stream.c4d_actions import C4DActions
from stream.capture_activity import CaptureActivity
from stream.helper_control_client import ControlResponse, HelperControlClient
from stream.models import SessionPhase, StreamConfig
from stream.runtime import StreamRuntime
from stream.session_manager import StreamSessionManager
from stream.signaling_server import LocalSignalingServer
from stream.timeline_protocol import MAX_PACKET_BYTES, timeline_payload
from stream.viewport_capture import ViewportCapture
from archive_support import audit_archive
from run_phone_acceptance import Exchange, Suite


class TimelineProtocolTests(unittest.TestCase):
    def test_dense_long_take_has_exact_ranges_and_bounded_datagram(self):
        keys = range(-100, 60001)
        payload = timeline_payload({'frame': 30000, 'playing': True, 'recording': False}, keys, keys)
        self.assertEqual(payload['keyframe_ranges'], [[-100, 60000]])
        self.assertTrue(payload['keyframe_ranges_complete'])
        self.assertEqual(payload['keyframe_count'], 60101)
        self.assertTrue(payload['camera_transform_playback_authority'])
        self.assertLessEqual(len(payload['keyframes']), 128)
        runtime = StreamRuntime()
        messages = []
        runtime.state_publisher.register_sink(messages.append)
        try:
            runtime._publish_state('timeline_state', payload)
            data = json.dumps(messages[-1], separators=(',', ':')).encode()
            self.assertLessEqual(len(data), MAX_PACKET_BYTES)
            self.assertEqual(messages[-1]['protocolVersion'], 1)
            self.assertNotIn('addonVersion', messages[-1])
        finally:
            runtime.shutdown()

    def test_fragmented_take_explicitly_marks_partial_ranges(self):
        keys = range(0, 100000, 2)
        result = timeline_payload({'frame': 50000}, keys, keys)
        self.assertEqual(result['keyframe_count'], 50000)
        self.assertFalse(result['keyframe_ranges_complete'])
        self.assertFalse(result['camera_transform_keyframe_ranges_complete'])
        self.assertEqual(result['keyframe_ranges'][0], [0, 0])
        self.assertEqual(result['keyframe_ranges'][-1], [99998, 99998])
        self.assertIn([50000, 50000], result['keyframe_ranges'])
        self.assertLessEqual(len(json.dumps(result, separators=(',', ':')).encode()), MAX_PACKET_BYTES - 512)

    def test_recording_and_sparse_keys_do_not_claim_playback_authority(self):
        self.assertFalse(timeline_payload({'frame': 10, 'playing': True, 'recording': True}, [10, 11], [10, 11])['camera_transform_playback_authority'])
        self.assertFalse(timeline_payload({'frame': 10, 'playing': True}, [10, 12], [10, 12])['camera_transform_playback_authority'])
        self.assertTrue(timeline_payload({'frame': 0}, [0], [0])['camera_transform_keyframe'])

    def test_explicit_unchanged_snapshot_bypasses_dedup_and_increases_sequence(self):
        runtime = StreamRuntime()
        messages = []
        runtime.state_publisher.register_sink(messages.append)
        try:
            runtime._timeline_unchanged_publish_interval_s = 60
            runtime._publish_state('timeline_state', {'frame': 10, 'ts': 1})
            runtime._publish_state('timeline_state', {'frame': 10, 'ts': 2})
            runtime._publish_state('timeline_state', {'frame': 10, 'ts': 3, '__force_snapshot': True, 'snapshot_reason': 'requested'})
            self.assertEqual([m['sequence'] for m in messages], [1, 2])
            self.assertEqual(messages[-1]['snapshot_reason'], 'requested')
            self.assertNotIn('__force_snapshot', messages[-1])
            runtime.actions.queue_timeline_snapshot = Mock()
            runtime._post_main_thread_event = Mock()
            self.assertTrue(runtime.router.route({'type': 'timeline_state_request', 'reason': 'stale'}))
            runtime.actions.queue_timeline_snapshot.assert_called_once_with(reason='stale', force=True)
        finally:
            runtime.shutdown()

    def test_track_keys_refresh_on_external_same_count_move(self):
        curve = SimpleNamespace(frames=[0, 20], GetKeyCount=lambda: 2)
        curve.GetKey = lambda index: SimpleNamespace(GetTime=lambda: SimpleNamespace(GetFrame=lambda fps: curve.frames[index]))
        track = SimpleNamespace(GetCurve=lambda: curve, GetDescriptionID=lambda: [SimpleNamespace(id=100)])
        camera = SimpleNamespace(tracks={'x': track})
        actions = C4DActions()
        with patch('stream.c4d_actions.c4d', SimpleNamespace(ID_BASEOBJECT_POSITION=100)):
            keys, transforms = actions._camera_keyframes(camera, 30)
            self.assertEqual(transforms, {0, 20})
            curve.frames = [0, 25]
            actions._keyframe_refresh_ts -= 3
            keys, transforms = actions._camera_keyframes(camera, 30)
            self.assertEqual(keys, {0, 25})
            self.assertEqual(transforms, keys)

    def test_dirty_curve_cache_detects_external_key_moves_without_periodic_full_scans(self):
        curve = SimpleNamespace(frames=[0,20], dirty=1, GetKeyCount=lambda:2)
        curve.GetKey = Mock(side_effect=lambda index: SimpleNamespace(
            GetTime=lambda: SimpleNamespace(GetFrame=lambda fps:curve.frames[index])))
        curve.GetDirty = Mock(side_effect=lambda flags:curve.dirty)
        track = SimpleNamespace(GetCurve=lambda:curve, GetDescriptionID=lambda:[SimpleNamespace(id=100)])
        camera = SimpleNamespace(tracks={'x':track})
        actions = C4DActions()
        with patch('stream.c4d_actions.c4d', SimpleNamespace(
                ID_BASEOBJECT_POSITION=100, DIRTYFLAGS_DATA=1, DIRTYFLAGS_CHILDREN=2)):
            self.assertEqual(actions._camera_keyframes(camera,30)[0], {0,20})
            curve.GetKey.reset_mock()
            actions._keyframe_refresh_ts -= 600
            self.assertEqual(actions._camera_keyframes(camera,30)[0], {0,20})
            curve.GetKey.assert_not_called()
            curve.GetDirty.assert_called_with(3)
            curve.frames[1] = 25
            curve.dirty += 1
            self.assertEqual(actions._camera_keyframes(camera,30)[0], {0,25})
            self.assertEqual(curve.GetKey.call_count,2)

    def test_replacing_a_curve_with_the_same_count_and_checksum_refreshes_keys(self):
        def make_curve(frames):
            return SimpleNamespace(GetKeyCount=lambda:len(frames),GetDirty=lambda flags:1,
                GetKey=lambda index:SimpleNamespace(GetTime=lambda:SimpleNamespace(GetFrame=lambda fps:frames[index])))
        track = SimpleNamespace(curve=make_curve([0,20]),GetDescriptionID=lambda:[SimpleNamespace(id=100)])
        track.GetCurve = lambda:track.curve
        camera = SimpleNamespace(tracks={'x':track})
        actions = C4DActions()
        with patch('stream.c4d_actions.c4d', SimpleNamespace(
                ID_BASEOBJECT_POSITION=100,DIRTYFLAGS_DATA=1,DIRTYFLAGS_CHILDREN=2)):
            self.assertEqual(actions._camera_keyframes(camera,30)[0],{0,20})
            track.curve = make_curve([0,25])
            self.assertEqual(actions._camera_keyframes(camera,30)[0],{0,25})


class CaptureActivityTests(unittest.TestCase):
    def test_repeated_frames_share_one_activity_and_resume_gets_a_new_token(self):
        backend = Mock()
        first, second = object(), object()
        backend.begin.side_effect = [first,second]
        activity = CaptureActivity(lambda:backend)
        for _ in range(100):activity.set_active(True)
        self.assertTrue(activity.active)
        backend.begin.assert_called_once()
        activity.set_active(False)
        activity.set_active(False)
        backend.end.assert_called_once_with(first)
        self.assertFalse(activity.active)
        activity.set_active(True)
        self.assertTrue(activity.active)
        activity.set_active(False)
        self.assertEqual(backend.begin.call_count,2)
        backend.end.assert_called_with(second)

    def test_unsupported_platform_does_not_reload_or_claim_an_activity(self):
        factory = Mock(return_value=None)
        activity = CaptureActivity(factory)
        for _ in range(100):activity.set_active(True)
        activity.set_active(False)
        self.assertFalse(activity.active)
        factory.assert_called_once()

    def test_failed_begin_does_not_retry_each_frame_or_leak_a_token(self):
        backend = Mock()
        backend.begin.side_effect = RuntimeError('unavailable')
        activity = CaptureActivity(lambda:backend)
        with self.assertLogs('stream.capture_activity',level='ERROR'):
            activity.set_active(True)
        for _ in range(100):activity.set_active(True)
        activity.set_active(False)
        self.assertFalse(activity.active)
        backend.begin.assert_called_once()
        backend.end.assert_not_called()

    def test_capture_thread_exit_releases_its_activity_even_on_exception(self):
        runtime = StreamRuntime()
        backend = Mock()
        token = object()
        backend.begin.return_value = token
        runtime._capture_activity = CaptureActivity(lambda:backend)
        def failing_clock():
            runtime._capture_activity.set_active(True)
            raise RuntimeError('clock ended')
        runtime._run_capture_clock = failing_clock
        try:
            with self.assertRaisesRegex(RuntimeError,'clock ended'):
                runtime._capture_pump_loop()
            self.assertFalse(runtime._capture_activity.active)
            backend.end.assert_called_once_with(token)
        finally:
            runtime.shutdown()


class RedrawClockTests(unittest.TestCase):
    def test_capture_ticket_completes_the_view_before_the_frame_is_copied(self):
        actions = C4DActions()
        actions._eventadd_redraw_enabled = True
        view = {'camera':0, 'pixels':0, 'queued':False}
        def queue_update():
            view['queued'] = True
        def complete_view(flags):
            self.assertEqual(flags, 1 | 2 | 4)
            view['pixels'] = view['camera']
        fake = SimpleNamespace(EventAdd=queue_update, DrawViews=Mock(side_effect=complete_view),
                               DRAWFLAGS_NO_THREAD=1, DRAWFLAGS_NO_ANIMATION=2,
                               DRAWFLAGS_ONLY_ACTIVE_VIEW=4)
        with patch('stream.c4d_actions.c4d', fake):
            for camera in range(1,31):
                view['camera'] = camera
                actions.request_redraw()
                self.assertTrue(actions.flush_redraw(capture_due=True))
                # Copying before the queued update is consumed must already
                # observe the completed viewport rather than its old pixels.
                self.assertTrue(view['queued'])
                self.assertEqual(view['pixels'],camera)
                self.assertFalse(actions.flush_redraw(capture_due=True))
            self.assertEqual(fake.DrawViews.call_count,30)

    def test_regular_control_draws_still_present_and_seeks_evaluate_animation(self):
        fake = SimpleNamespace(DrawViews=Mock(), DRAWFLAGS_NO_THREAD=1,
                               DRAWFLAGS_NO_ANIMATION=2, DRAWFLAGS_ONLY_ACTIVE_VIEW=4)
        C4DActions._sync_draw_views(fake)
        fake.DrawViews.assert_called_with(1 | 2 | 4)
        C4DActions._sync_draw_views(fake, animate=True)
        fake.DrawViews.assert_called_with(1 | 4)

    def test_pure_video_refresh_draws_without_a_document_update(self):
        actions = C4DActions()
        actions._eventadd_redraw_enabled = True
        fake = SimpleNamespace(EventAdd=Mock(), DrawViews=Mock())
        with patch('stream.c4d_actions.c4d', fake):
            for _ in range(30):
                actions.request_redraw(document_changed=False)
                self.assertTrue(actions.flush_redraw(capture_due=True))
            fake.EventAdd.assert_not_called()
            self.assertEqual(fake.DrawViews.call_count, 30)

    def test_video_requests_preserve_pending_document_edits(self):
        actions = C4DActions()
        actions._eventadd_redraw_enabled = True
        fake = SimpleNamespace(EventAdd=Mock(), DrawViews=Mock(),
                               EVENT_FORCEREDRAW=8, EVENT_ENQUEUE_REDRAW=32)
        with patch('stream.c4d_actions.c4d', fake):
            actions.request_redraw()
            actions.request_redraw(document_changed=False)
            self.assertTrue(actions.flush_redraw(capture_due=True))
            fake.EventAdd.assert_called_once_with(8 | 32)
            actions.request_redraw(document_changed=False)
            self.assertTrue(actions.flush_redraw(capture_due=True))
            self.assertEqual(fake.EventAdd.call_count, 1)
            self.assertEqual(fake.DrawViews.call_count, 2)

    def test_failed_document_notification_is_retried(self):
        actions = C4DActions()
        actions._eventadd_redraw_enabled = True
        fake = SimpleNamespace(EventAdd=Mock(side_effect=[RuntimeError('busy'), None]), DrawViews=Mock())
        with patch('stream.c4d_actions.c4d', fake):
            actions.request_redraw()
            self.assertFalse(actions.flush_redraw(capture_due=True))
            self.assertTrue(actions.flush_redraw(capture_due=True))
            self.assertEqual(fake.EventAdd.call_count, 2)
            fake.DrawViews.assert_called_once()

    def test_non_video_document_update_keeps_the_asynchronous_redraw(self):
        actions = C4DActions()
        actions._eventadd_redraw_enabled = True
        fake = SimpleNamespace(EventAdd=Mock(), DrawViews=Mock(),
                               EVENT_FORCEREDRAW=8, EVENT_ENQUEUE_REDRAW=32)
        with patch('stream.c4d_actions.c4d', fake):
            actions.request_redraw()
            self.assertTrue(actions.flush_redraw())
            fake.EventAdd.assert_called_once_with(8)
            fake.DrawViews.assert_not_called()

    def test_live_motion_recording_and_playback_keep_full_document_updates(self):
        for playing, recording in ((False, False), (True, False), (False, True), (True, True)):
            with self.subTest(playing=playing, recording=recording):
                actions = C4DActions()
                actions._eventadd_redraw_enabled = True
                actions._timeline_playing = playing
                actions._timeline_recording = recording
                fake = SimpleNamespace(EventAdd=Mock(), DrawViews=Mock(),
                                       EVENT_FORCEREDRAW=8, EVENT_ENQUEUE_REDRAW=32)
                with patch('stream.c4d_actions.c4d', fake):
                    actions.request_redraw()
                    self.assertTrue(actions.flush_redraw(capture_due=True))
                    fake.EventAdd.assert_called_once_with(8 | 32)
                    fake.DrawViews.assert_called_once()

    def test_capture_tickets_refresh_at_30_fps_despite_callback_jitter(self):
        actions = C4DActions()
        actions._eventadd_redraw_enabled = True
        actions.set_target_fps(30)
        clock = [100.0]
        notifications = []
        redraw = Mock(side_effect=lambda:notifications.append(clock[0]))
        draw = Mock()
        with patch('stream.c4d_actions.c4d', SimpleNamespace(EventAdd=redraw, DrawViews=draw)), \
                patch('stream.c4d_actions.time.monotonic', side_effect=lambda:clock[0]):
            for index in range(30):
                clock[0] = 100 + index / 30 + (0.0002 if index % 2 else 0)
                actions.request_redraw()
                self.assertTrue(actions.flush_redraw(capture_due=True))
                self.assertFalse(actions.flush_redraw(capture_due=True))
            self.assertEqual(draw.call_count,30)
            self.assertLessEqual(redraw.call_count,10)
            self.assertGreaterEqual(redraw.call_count,7)
            self.assertTrue(all(b-a >= .1 for a,b in zip(notifications,notifications[1:])))
            actions.request_redraw()
            self.assertFalse(actions.flush_redraw())

    def test_explicit_redraw_override_remains_throttled(self):
        actions = C4DActions()
        actions._eventadd_redraw_enabled = True
        actions._redraw_hz_override = 10
        actions._min_redraw_interval_s = .1
        redraw = Mock()
        with patch('stream.c4d_actions.c4d', SimpleNamespace(EventAdd=redraw, DrawViews=Mock(return_value=True))), \
                patch('stream.c4d_actions.time.monotonic', side_effect=[100,100.03,100.11]):
            actions.request_redraw()
            self.assertTrue(actions.flush_redraw(capture_due=True))
            actions.request_redraw()
            self.assertFalse(actions.flush_redraw(capture_due=True))
            self.assertTrue(actions.flush_redraw(capture_due=True))
            self.assertEqual(redraw.call_count,2)


class RenderModeParityTests(unittest.TestCase):
    def test_rendered_material_preview_and_solid_echo_the_applied_state(self):
        values = {}
        bd = values
        doc = SimpleNamespace(GetActiveBaseDraw=lambda: bd)
        fake = SimpleNamespace(BASEDRAW_DATA_SDISPLAYACTIVE=1, BASEDRAW_SDISPLAY_GOURAUD=0,
                               BASEDRAW_DATA_TEXTURES=2, BASEDRAW_DATA_HQ_VIEWPORT=3,
                               BASEDRAW_DATA_HQ_SHADOWS=4, BASEDRAW_DATA_HQ_REFLECTIONS=5,
                               DrawViews=Mock())
        events = []
        actions = C4DActions(state_callback=lambda name, data:events.append((name, data)))
        actions._active_doc = lambda:doc
        actions._emit_timeline_state_for_doc = Mock()
        with patch('stream.c4d_actions.c4d', fake):
            for mode, expected in (('rendered', True), ('solid', False)):
                self.assertTrue(actions.dispatch('render_mode', {'mode':mode}).success)
                actions.action_queue.drain()
                self.assertEqual(values[2], expected)
                self.assertEqual(values[3], expected)
                self.assertEqual(events[-1][0], 'render_mode')
                self.assertEqual(events[-1][1]['mode'], mode)
            before = dict(values)
            self.assertFalse(actions.dispatch('render_mode', {'mode':'unsupported'}).success)
            actions.action_queue.drain()
            self.assertEqual(values, before)


class ReceiverRecoveryTests(unittest.TestCase):
    def test_healthy_30_fps_latency_does_not_request_keyframes(self):
        runtime = StreamRuntime()
        try:
            runtime.session.config.latency_telemetry_enabled = True
            runtime.helper_control.request_keyframe = Mock()
            for _ in range(20):
                runtime._record_receiver_latency_report({'source':'ios_receiver', 'video_fps':30,
                    'camera_fps':30,'video_interframe_ms_p95':36,'clock_synced':True,
                    'video_e2e_est_ms_p95':60,'camera_e2e_ms_p95':42,
                    'hotspot_hint':'sender_or_network_latency'})
            runtime.helper_control.request_keyframe.assert_not_called()
            self.assertEqual(runtime._receiver_high_latency_streak,0)
        finally:
            runtime.shutdown()

    def test_presentation_counters_preserve_detailed_receiver_metrics(self):
        runtime = StreamRuntime()
        try:
            runtime.session.config.latency_telemetry_enabled = True
            runtime.helper_control.request_keyframe = Mock()
            report = {'source':'ios_receiver','video_fps':20,'video_interframe_ms_p95':120,
                      'hotspot_hint':'receiver_jitter'}
            runtime._record_receiver_latency_report(report)
            runtime._record_receiver_latency_report({'source':'ios_receiver','report_kind':'presentation',
                'frames_presented_total':300,'freeze_count_total':0})
            self.assertEqual(runtime._last_receiver_latency_metrics,report)
            self.assertEqual(runtime._receiver_high_latency_streak,1)
            runtime.helper_control.request_keyframe.assert_not_called()
        finally:
            runtime.shutdown()

    def test_sustained_pressure_resyncs_once_then_obeys_cooldown(self):
        runtime = StreamRuntime()
        try:
            runtime.session.config.latency_telemetry_enabled = True
            runtime.helper_control.request_keyframe = Mock(return_value=SimpleNamespace(success=True))
            report = {'source':'ios_receiver','video_fps':20,'video_interframe_ms_p95':120,
                      'hotspot_hint':'receiver_jitter'}
            with patch('stream.runtime.time.monotonic', return_value=100):
                for _ in range(2):runtime._record_receiver_latency_report(report)
                runtime.helper_control.request_keyframe.assert_not_called()
                runtime._record_receiver_latency_report(report)
                runtime.helper_control.request_keyframe.assert_called_once()
            with patch('stream.runtime.time.monotonic', return_value=105):
                runtime._record_receiver_latency_report(report)
                runtime.helper_control.request_keyframe.assert_called_once()
            with patch('stream.runtime.time.monotonic', return_value=111):
                runtime._record_receiver_latency_report(report)
                self.assertEqual(runtime.helper_control.request_keyframe.call_count,2)
        finally:
            runtime.shutdown()

    def test_unsynchronized_clock_alone_cannot_trigger_latency_resync(self):
        runtime = StreamRuntime()
        try:
            runtime.session.config.latency_telemetry_enabled = True
            runtime.helper_control.request_keyframe = Mock()
            for _ in range(6):
                runtime._record_receiver_latency_report({'source':'ios_receiver','video_fps':30,
                    'video_interframe_ms_p95':35,'clock_synced':False,'video_e2e_est_raw_ms_p95':300,
                    'hotspot_hint':'awaiting_clock_sync'})
            runtime.helper_control.request_keyframe.assert_not_called()
        finally:
            runtime.shutdown()


class ControlsOnlyTests(unittest.TestCase):
    def test_short_record_guard_preserves_the_next_scheduled_frame(self):
        runtime = StreamRuntime()
        clock = [100.0]
        posts = []
        waits = []
        original_stop = runtime._poll_stop
        def wait(seconds):
            waits.append(seconds)
            clock[0] += seconds
        def post():
            posts.append(clock[0])
            if len(posts) == 1:
                runtime._capture_suspended_until = clock[0] + 0.02
        try:
            runtime._poll_stop = SimpleNamespace(
                is_set=lambda: len(posts) >= 3,
                wait=wait)
            runtime._should_pump_capture = Mock(return_value=True)
            runtime._effective_capture_fps = Mock(return_value=30)
            runtime._use_worker_native_capture = Mock(return_value=False)
            runtime._monitor_capture_tick_stall = Mock()
            runtime._recover_stale_main_thread_event = Mock()
            runtime._queue_periodic_timeline_snapshot = Mock()
            runtime._post_main_thread_event = post
            with patch('stream.runtime.time.monotonic', side_effect=lambda: clock[0]):
                runtime._capture_pump_loop()
            self.assertEqual(len(posts), 3)
            for index, at in enumerate(posts):
                self.assertAlmostEqual(at, 100 + index / 30)
            self.assertEqual(len(waits), 3)
            self.assertGreater(min(waits), 0.01)
        finally:
            runtime._poll_stop = original_stop
            runtime.shutdown()

    def test_record_guard_callback_follows_actual_main_thread_setup_and_redraw(self):
        actions = C4DActions()
        order = []
        doc = SimpleNamespace(GetTime=lambda: SimpleNamespace(GetFrame=lambda fps:0))
        actions._active_doc = Mock(return_value=doc)
        actions._prepare_record_camera = Mock(return_value=SimpleNamespace())
        actions._clear_camera_record_tracks = Mock()
        actions._camera_pose_sample = Mock(return_value=SimpleNamespace(pose_sig=(0,)*6))
        actions._insert_camera_record_keyframes = Mock(return_value=True)
        actions._extend_recording_range = Mock()
        actions._set_timeline_playback = Mock()
        actions._sync_draw_views = Mock(side_effect=lambda *a, **k:order.append('draw'))
        actions._emit_timeline_state_for_doc = Mock(side_effect=lambda *a, **k:order.append('state'))
        actions.record_start_finished_callback = lambda:order.append('guard')
        actions._handle_camera_record({'action':'start','autoplay':False})
        self.assertEqual(order, [])
        actions.action_queue.drain(max_items=1)
        self.assertEqual(order, ['draw','guard','state'])

    def test_record_start_guard_is_below_one_frame_and_rearmed_after_setup(self):
        runtime = StreamRuntime()
        try:
            self.assertLess(runtime._record_start_capture_suspend_s, 1 / 30)
            runtime.session.suspend_native_capture_for_ms = Mock(return_value=True)
            runtime._capture_suspended_until = 0
            runtime.actions.record_start_finished_callback()
            self.assertTrue(runtime._capture_suspended())
            runtime.session.suspend_native_capture_for_ms.assert_called_once_with(20)
        finally:
            runtime.shutdown()

    def test_one_pump_request_captures_once_despite_extra_control_events(self):
        runtime = StreamRuntime()
        try:
            runtime._should_pump_capture = Mock(return_value=True)
            runtime._use_worker_native_capture = Mock(return_value=False)
            runtime.session.capture_tick = Mock(return_value=True)
            runtime.actions.flush_redraw = Mock(return_value=False)
            runtime._refresh_status_ui = Mock()
            runtime.on_main_thread_event()
            runtime.session.capture_tick.assert_not_called()
            with runtime._event_state_lock:
                runtime._capture_request_pending = True
            runtime.on_main_thread_event()
            runtime.on_main_thread_event()
            runtime.session.capture_tick.assert_called_once_with(force=True)
            runtime.actions.flush_redraw.assert_called_once_with(capture_due=True,
                native_draw_arm=runtime.session.viewport_capture.arm_capture_due_draw)
        finally:
            runtime.shutdown()

    def test_pause_discards_pending_capture_without_delaying_controls(self):
        runtime = StreamRuntime()
        applied = Mock()
        try:
            runtime._should_pump_capture = Mock(return_value=False)
            runtime.session.capture_tick = Mock()
            runtime._refresh_status_ui = Mock()
            runtime.actions.action_queue.submit(applied)
            runtime._capture_request_pending = True
            runtime.on_main_thread_event()
            applied.assert_called_once()
            runtime.session.capture_tick.assert_not_called()
            self.assertFalse(runtime._capture_request_pending)
        finally:
            runtime.shutdown()

    def test_phone_and_legacy_environment_cannot_raise_c4d_above_30fps(self):
        with patch.dict(os.environ, {'OMNISCIENT_C4D_TARGET_FPS':'120',
                                     'OMNISCIENT_C4D_TARGET_FPS_FLOOR':'60',
                                     'OMNISCIENT_C4D_PERF_PROFILE':'ab60'}):
            runtime = StreamRuntime()
            try:
                self.assertEqual(runtime.session.config.target_fps, 30)
                runtime.session.configure_session = Mock(return_value=True)
                runtime.helper_control.request_keyframe = Mock(return_value=ControlResponse('ok', True))
                runtime._apply_stream_config({'fps':60})
                self.assertEqual(runtime.session.config.target_fps, 30)
                runtime._apply_stream_config({'fps':120, 'resolution':'1080p'})
                configured = runtime.session.configure_session.call_args.args[0]
                self.assertEqual(configured.target_fps, 30)
            finally:
                runtime.shutdown()

    def test_controls_only_handlers_keep_live_controls_enabled(self):
        runtime = StreamRuntime()
        try:
            def configure(config):
                runtime.session.config = config
                return True
            runtime.session.configure_session = Mock(side_effect=configure)
            runtime.helper_control.request_keyframe = Mock(return_value=ControlResponse("ok", True))
            runtime.actions.queue_timeline_snapshot = Mock()
            runtime._post_main_thread_event = Mock()
            runtime.router.route({'type': 'controls_only', 'enabled': True})
            self.assertFalse(runtime.session.config.viewport_enabled)
            self.assertTrue(runtime._control_only_mode)
            self.assertFalse(runtime._should_drop_live_control_while_paused('cam_fps'))
            runtime.router.route({'type': 'controls_only', 'controls_only': False, 'viewport_enabled': True})
            self.assertTrue(runtime.session.config.viewport_enabled)
            self.assertFalse(runtime._control_only_mode)
        finally:
            runtime.shutdown()

    def test_rejected_config_is_retryable_and_does_not_commit_local_state(self):
        runtime = StreamRuntime()
        try:
            runtime.session.configure_session = Mock(return_value=False)
            runtime._apply_stream_config({'viewport_enabled': False})
            runtime._apply_stream_config({'viewport_enabled': False})
            self.assertEqual(runtime.session.configure_session.call_count, 2)
            self.assertTrue(runtime.session.config.viewport_enabled)
            self.assertFalse(runtime._control_only_mode)
        finally:
            runtime.shutdown()

    def test_ring_and_native_gate_survive_controls_only_pause_resume(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / 'viewport.shm')
            capture = ViewportCapture(shared_memory_path=path)
            capture._native_boundary.set_capture_enabled = Mock(return_value=True)
            helper = SimpleNamespace(config=SimpleNamespace(shared_memory_path=path), stop=lambda: None)
            control = Mock()
            control.configure.return_value = ControlResponse("ok", True)
            control.pause.return_value = ControlResponse("ok", True)
            control.resume.return_value = ControlResponse("ok", True)
            manager = StreamSessionManager(helper, control, viewport_capture=capture)
            manager.status.phase = SessionPhase.RUNNING
            capture.start()
            writer = capture._shm_writer
            # A real ring header/frame, not a mocked open/close operation.
            writer.write_frame(frame_id=1, width=2, height=2, metadata_json=b'{}', color_rgba=bytes([20, 40, 60, 255]) * 4)
            original = Path(path).read_bytes()[:64]
            self.assertTrue(manager.configure_session(StreamConfig(viewport_enabled=False)))
            self.assertTrue(capture.is_running())
            self.assertEqual(Path(path).read_bytes()[:64], original)
            capture._native_boundary.set_capture_enabled.assert_called_with(False)
            control.pause.assert_called_once()
            self.assertTrue(manager.configure_session(StreamConfig(viewport_enabled=True)))
            self.assertEqual(Path(path).read_bytes()[:64], original)
            capture._native_boundary.set_capture_enabled.assert_called_with(True)
            control.resume.assert_called_once()
            capture.stop()
            capture._native_boundary.set_capture_enabled.assert_called_with(False)

    def test_failed_socket_connect_closes_every_attempt(self):
        sock = Mock()
        sock.connect.side_effect = ConnectionRefusedError()
        with patch('stream.helper_control_client.socket.socket', return_value=sock), patch('stream.helper_control_client.time.sleep'):
            client = HelperControlClient(socket_path='/tmp/test-not-running.sock')
            self.assertFalse(client.connect(timeout_s=0.01))
        self.assertEqual(sock.close.call_count, sock.connect.call_count)


class PausedCameraAuthorityTests(unittest.TestCase):
    def make_camera(self):
        from test_stream_m5 import ViewportModeTests
        fake = ViewportModeTests._FakeC4D()
        doc = fake.documents.GetActiveDocument()
        cam = ViewportModeTests._FakeCamera(fake.Ocamera, name='OmniscientCamera')
        doc.InsertObject(cam)
        doc.base_draw.scene_camera = cam
        actions = C4DActions()
        with patch('stream.c4d_actions.c4d', fake):
            actions._ensure_vector_track(cam, fake.ID_BASEOBJECT_POSITION, 0)
            actions._ensure_vector_track(cam, fake.ID_BASEOBJECT_ROTATION, 0)
        enabled, disabled = cam.tracks.values()
        enabled[fake.ID_CTRACK_ANIMOFF] = True
        disabled[fake.ID_CTRACK_ANIMOFF] = False
        return fake, doc, cam, actions, enabled, disabled

    def test_paused_manual_pose_survives_idle_and_release_restores_original_flags(self):
        fake, doc, cam, actions, enabled, disabled = self.make_camera()
        with patch('stream.c4d_actions.c4d', fake):
            actions._set_camera_anim_override(doc, cam, manual_active=True, now_mono=1)
            actions._set_camera_anim_override(doc, cam, manual_active=False, now_mono=10)
            self.assertTrue(actions._camera_anim_override_active)
            self.assertFalse(enabled[fake.ID_CTRACK_ANIMOFF])
            self.assertFalse(disabled[fake.ID_CTRACK_ANIMOFF])
            actions._handle_timeline({'type': 'timeline', 'action': 'release_live_camera'})
            actions.action_queue.drain()
        self.assertFalse(actions._camera_anim_override_active)
        self.assertTrue(enabled[fake.ID_CTRACK_ANIMOFF])
        self.assertFalse(disabled[fake.ID_CTRACK_ANIMOFF])

    def test_seek_releases_live_pose_and_resets_stale_navigation_state(self):
        fake, doc, cam, actions, enabled, _ = self.make_camera()
        with patch('stream.c4d_actions.c4d', fake):
            actions._set_camera_anim_override(doc, cam, manual_active=True, now_mono=1)
            actions._last_cam_fps_ts = 10
            actions._handle_timeline({'type': 'timeline', 'action': 'set_frame', 'frame': 25})
            actions.action_queue.drain()
        self.assertEqual(doc.GetTime().GetFrame(doc.GetFps()), 25)
        self.assertTrue(enabled[fake.ID_CTRACK_ANIMOFF])
        self.assertFalse(actions._camera_anim_override_active)
        self.assertEqual(actions._last_cam_fps_ts, 0)

    def test_shutdown_releases_original_camera_after_document_switch(self):
        fake, doc, cam, actions, enabled, disabled = self.make_camera()
        with patch('stream.c4d_actions.c4d', fake):
            actions._set_camera_anim_override(doc, cam, manual_active=True, now_mono=1)
            actions._active_doc = lambda: SimpleNamespace()
            runtime = StreamRuntime()
            runtime.actions = actions
            runtime.shutdown()
            actions.action_queue.drain()
        self.assertFalse(actions._camera_anim_override_active)
        self.assertTrue(enabled[fake.ID_CTRACK_ANIMOFF])
        self.assertFalse(disabled[fake.ID_CTRACK_ANIMOFF])


class TimelineRangeTests(unittest.TestCase):
    def make_host(self):
        # Reuse the existing C4D camera/curve fake without importing its test
        # class into this module's discovery namespace.
        from test_stream_m5 import ViewportModeTests
        fake = ViewportModeTests._FakeC4D()
        doc = fake.documents.GetActiveDocument()
        doc.start, doc.end = 0, 120
        doc.GetMinTime = lambda: fake.BaseTime(doc.start, doc.GetFps())
        doc.GetMaxTime = lambda: fake.BaseTime(doc.end, doc.GetFps())
        doc.SetMinTime = lambda value: setattr(doc, 'start', value.GetFrame(doc.GetFps()))
        doc.SetMaxTime = lambda value: setattr(doc, 'end', value.GetFrame(doc.GetFps()))
        doc.SetLoopMinTime = lambda value: setattr(doc, 'loop_start', value.GetFrame(doc.GetFps()))
        doc.SetLoopMaxTime = lambda value: setattr(doc, 'loop_end', value.GetFrame(doc.GetFps()))
        events = []
        actions = C4DActions(state_callback=lambda kind, value: events.append((kind, value)))
        return fake, doc, actions, events

    def test_finite_range_updates_document_preview_and_clamps_playhead(self):
        fake, doc, actions, events = self.make_host()
        with patch('stream.c4d_actions.c4d', fake):
            actions.dispatch('timeline', {'action': 'set_range', 'start': 20, 'end': 40, 'end_infinite': False})
            actions.action_queue.drain()
        self.assertEqual((doc.start, doc.end, doc.loop_start, doc.loop_end), (20, 40, 20, 40))
        self.assertEqual(doc.GetTime().GetFrame(30), 20)
        timeline = [value for kind, value in events if kind == 'timeline_state'][-1]
        self.assertEqual((timeline['start'], timeline['end']), (20, 40))
        self.assertFalse(timeline['end_infinite'])

    def test_seek_checks_document_time_instead_of_trusting_success_acknowledgement(self):
        fake, doc, actions, _ = self.make_host()
        fake.documents.SetDocumentTime = lambda doc, target: True
        with patch('stream.c4d_actions.c4d', fake):
            self.assertEqual(actions._set_document_frame(doc, 20, 30), 20)
        self.assertEqual(doc.GetTime().GetFrame(30), 20)

    def test_adaptive_recording_extends_past_original_end_and_is_document_scoped(self):
        fake, doc, actions, events = self.make_host()
        with patch('stream.c4d_actions.c4d', fake):
            actions.dispatch('timeline', {'action': 'set_range', 'start': 0, 'end': 20, 'end_infinite': True})
            actions.action_queue.drain()
            self.assertEqual(doc.end, 20)  # Changing the range alone does not enlarge a scene.
            actions._timeline_recording = actions._timeline_playing = True
            doc._current_frame = 20
            self.assertFalse(actions._finish_camera_recording_if_at_end(doc, 20))
            self.assertTrue(actions._timeline_recording)
            self.assertGreater(doc.end, 20)
            self.assertEqual(doc.loop_end, doc.end)
            self.assertFalse(actions._is_timeline_end_infinite(object()))
            actions.dispatch('timeline', {'action': 'set_range', 'start': 0, 'end': 20, 'end_infinite': False})
            actions.action_queue.drain()
            self.assertTrue(actions._finish_camera_recording_if_at_end(doc, 20))
            self.assertFalse(actions._timeline_recording)

    def test_record_autoplay_false_keys_camera_without_native_playback(self):
        fake, doc, actions, events = self.make_host()
        with patch('stream.c4d_actions.c4d', fake):
            actions.dispatch('camera_record', {'action': 'start', 'autoplay': False})
            actions.action_queue.drain()
        self.assertTrue(actions._timeline_recording)
        self.assertFalse(actions._timeline_playing)
        self.assertIsNotNone(doc.SearchObject('OmniscientCamera'))
        self.assertEqual(doc.run_animation_calls, [(True, True)])
        timeline = [value for kind, value in events if kind == 'timeline_state'][-1]
        self.assertTrue(timeline['recording'])
        self.assertFalse(timeline['playing'])


class BundledSignalingTests(unittest.TestCase):
    def test_current_broker_runs_without_subprocess_and_cleans_up(self):
        broker = ROOT.parent / 'omniscient-helper/scripts/signaling_server.py'
        if not broker.exists():
            self.skipTest('Current helper broker unavailable in this checkout')
        manager = LocalSignalingServer(preferred_port=0)
        with patch('stream.signaling_server.bundled_signaling', return_value=str(broker)), patch('stream.signaling_server.best_lan_ip', return_value='127.0.0.1'), patch('stream.signaling_server.subprocess.Popen', side_effect=AssertionError('System Python must not be launched')):
            try:
                url = manager.ensure_running()
                self.assertTrue(url)
                with urllib.request.urlopen(url + '/pair/webrtc/ready?session=acceptance', timeout=2) as response:
                    self.assertIn('peerByRole', json.loads(response.read()))
                self.assertEqual(manager.ensure_running(), url)
                thread = manager._thread
                name = manager._module_name
            finally:
                manager.stop()
            self.assertFalse(thread.is_alive())
            self.assertNotIn(name, sys.modules)


class AcceptanceEvidenceTests(unittest.TestCase):
    def test_video_requires_normalized_nonblack_color_and_new_receiver_frames(self):
        suite = Suite(None, '', None, None, None, {})
        captured = {}
        suite.wait = lambda name, predicate, **options: captured.update(predicate=predicate)
        suite.video('video')
        check = captured['predicate']
        host = {'viewport_source': 'native', 'viewport_luma': 0.3}
        phone = {'connected': True, 'has_track': True, 'renderer_attached': True,
                 'player_ready_sent': True, 'renderer_path': 'rtc_metal',
                 'sequence': 1, 'frames_received': 100, 'frames_decoded': 99, 'frames_presented': 98}
        self.assertFalse(check(host, phone))
        phone['sequence'] += 1
        self.assertFalse(check(host, phone))  # New observations cannot replace new video.
        for key in ('frames_received', 'frames_decoded', 'frames_presented'):
            phone[key] += 10
        self.assertTrue(check(host, phone))
        self.assertFalse(check({'viewport_source': 'native', 'viewport_luma': 0.0}, phone))
        self.assertFalse(check(host, phone))  # Black output reset the fresh-frame baseline.

    def test_stale_host_grace_only_covers_a_pending_bounded_command(self):
        import time
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            state = {'sequence': 1, 'observed_at': time.time() - 20, 'command_id': 0}
            (output / 'c4d-state.json').write_text(json.dumps(state))
            exchange = Exchange('token', output)
            suite = Suite(output, 'token', exchange, SimpleNamespace(poll=lambda: None), None, {})
            with self.assertRaisesRegex(RuntimeError, 'stalled'):
                suite.states(require_phone=False)
            suite.host('start')
            self.assertEqual(suite.states(require_phone=False)[0]['command_id'], 0)
            suite.host_command_deadline = time.monotonic() - 1
            with self.assertRaisesRegex(RuntimeError, 'stalled'):
                suite.states(require_phone=False)
            suite.host_command_deadline = time.monotonic() + 30
            state['command_id'] = suite.host_id
            (output / 'c4d-state.json').write_text(json.dumps(state))
            with self.assertRaisesRegex(RuntimeError, 'stalled'):
                suite.states(require_phone=False)

    def test_exchange_requires_token_and_fresh_sequence(self):
        with tempfile.TemporaryDirectory() as directory:
            exchange = Exchange('private-token', Path(directory))
            self.assertIsNone(exchange.update({'token': 'wrong', 'sequence': 1}))
            self.assertEqual(exchange.update({'token': 'private-token', 'sequence': 1, 'connected': False}), {'id': 0})
            self.assertIsNone(exchange.update({'token': 'private-token', 'sequence': 1, 'connected': True}))
            self.assertFalse(exchange.state()[0]['connected'])
            self.assertNotIn('private-token', (Path(directory) / 'phone-observations.jsonl').read_text())

    def test_archive_rejects_unmanifested_files_and_path_traversal(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'bad.zip'
            for bad in ('../outside', 'Omniscient/../../outside', 'Omniscient/AGENTS.md'):
                with zipfile.ZipFile(path, 'w') as bundle:
                    bundle.writestr(bad, 'untrusted')
                with self.assertRaises(RuntimeError):
                    audit_archive(path)


if __name__ == '__main__':
    unittest.main()
