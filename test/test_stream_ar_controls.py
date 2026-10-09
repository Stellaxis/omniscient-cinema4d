"""Combined live camera input invariants, including playback and draw cadence."""
import math
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import test_stream_navigation as navigation
Vector, rotation = navigation.Vector, navigation.rotation


class Matrix:
    def __init__(self, off=None, v1=None, v2=None, v3=None):
        self.off = Vector(off) if off is not None else Vector()
        self.v1 = Vector(v1) if v1 is not None else Vector(1, 0, 0)
        self.v2 = Vector(v2) if v2 is not None else Vector(0, 1, 0)
        self.v3 = Vector(v3) if v3 is not None else Vector(0, 0, 1)
    def MulV(self, v): return self.v1*v.x+self.v2*v.y+self.v3*v.z
    def __invert__(self):
        result = Matrix(v1=Vector(self.v1.x,self.v2.x,self.v3.x),
                        v2=Vector(self.v1.y,self.v2.y,self.v3.y),
                        v3=Vector(self.v1.z,self.v2.z,self.v3.z))
        result.off = -result.MulV(self.off)
        return result


def hpb(matrix):
    return Vector(math.atan2(matrix.v3.x, matrix.v3.z), 0, 0)


def view(yaw=0):
    world = rotation(Vector(0,1,0), -yaw)
    # The test uses rotation-only view matrices; position comes from AR deltas.
    m = ~Matrix(v1=world.v1,v2=world.v2,v3=world.v3)
    return {'col0':[m.v1.x,m.v1.y,m.v1.z,0], 'col1':[m.v2.x,m.v2.y,m.v2.z,0],
            'col2':[m.v3.x,m.v3.y,m.v3.z,0], 'col3':[0,0,0,1]}


class ARControlCompositionTests(unittest.TestCase):
    def fixture(self):
        actions, cam, api = navigation.NavigationParityTests().fixture()
        api.Matrix = Matrix
        api.utils.MatrixToHPB = hpb
        api.utils.HPBToMatrix = lambda v:rotation(Vector(0,1,0),v.x)
        api.DrawViews = Mock()
        api.EventAdd = Mock()
        cam.GetName = lambda:'OmniscientCamera'
        actions._live_control_scene_camera = lambda _:cam
        actions._refresh_camera_view_after_control = actions.__class__._refresh_camera_view_after_control.__get__(actions)
        actions._is_plain_timeline_playback_active = actions.__class__._is_plain_timeline_playback_active.__get__(actions)
        return actions, cam, api

    def send(self, actions, api, kind, payload, now):
        with patch('stream.c4d_actions.c4d', api), patch('stream.c4d_actions.time.monotonic', return_value=now):
            result = actions.dispatch(kind, payload)
            self.assertTrue(result.success, result.message)
            actions.action_queue.drain()

    def ar(self, actions, api, now, *, yaw=0, delta=.01, total=None, seq=None, origin=1):
        payload = {'viewMatrix':view(yaw), 'initialViewMatrix':view(),
                   'deltaTranslation':[delta,0,0], 'originId':origin}
        if total is not None: payload['translationTotal']=[total,0,0]
        if seq is not None: payload['motionSeq']=seq
        self.send(actions,api,'cam_motion',payload,now)

    def fps(self, actions, api, now, *, move=(0,0,0), look=(0,0)):
        self.send(actions,api,'cam_fps',{'move':move,'look':look,'moveSpeed':1,'lookSpeed':1,
                                      'dt':.1,'viewportInputMode':'joystick'},now)

    def test_ar_translation_keeps_joystick_displacement(self):
        actions, cam, api = self.fixture()
        start = Vector(cam.matrix.off)
        self.ar(actions,api,1)
        self.fps(actions,api,1.05,move=(1,0,0))
        after_joystick = Vector(cam.matrix.off)
        self.ar(actions,api,1.1)
        self.assertLess((cam.matrix.off-after_joystick-Vector(1,0,0)).GetLength(),1e-6)
        self.assertGreater(cam.matrix.off.x-start.x,10)

    def test_ar_rotation_keeps_joystick_yaw_offset(self):
        actions, cam, api = self.fixture()
        self.ar(actions,api,1,delta=0)
        self.fps(actions,api,1.05,look=(1,.5))
        joystick_yaw = hpb(cam.matrix).x
        self.ar(actions,api,1.1,yaw=.2,delta=0)
        self.assertAlmostEqual(hpb(cam.matrix).x,joystick_yaw+.2,places=6)
        self.assertAlmostEqual(cam.matrix.off.x,10)

    def test_ar_and_joystick_remain_live_during_plain_playback(self):
        actions, cam, api = self.fixture()
        actions._timeline_playing = True
        start = Vector(cam.matrix.off)
        self.ar(actions,api,1,yaw=.2)
        self.assertGreater((cam.matrix.off-start).GetLength(),.5)
        before = Vector(cam.matrix.off)
        self.fps(actions,api,1.05,move=(0,0,1))
        self.assertGreater((cam.matrix.off-before).GetLength(),5)
        self.assertTrue(actions._timeline_playing)

    def test_input_draws_wait_for_one_video_clock_refresh(self):
        actions, _, api = self.fixture()
        for index in range(60):
            self.ar(actions,api,1+index/60)
            self.fps(actions,api,1+index/60+.001,move=(.1,0,0))
        api.DrawViews.assert_not_called()
        with patch('stream.c4d_actions.c4d',api), patch('stream.c4d_actions.time.monotonic',return_value=2):
            actions.flush_redraw(capture_due=True)
        self.assertEqual(api.DrawViews.call_count,1)

    def test_duplicate_motion_sequence_does_not_repeat_translation(self):
        actions, cam, api = self.fixture()
        self.ar(actions,api,1,total=.01,seq=1)
        before = Vector(cam.matrix.off)
        self.ar(actions,api,1.05,total=.01,seq=1)
        self.assertLess((cam.matrix.off-before).GetLength(),1e-6)

    def test_video_draws_keep_their_clock_and_deferred_document_edits_are_not_lost(self):
        actions, _, api = self.fixture()
        with patch('stream.c4d_actions.c4d',api):
            for index, now in enumerate((1.0, 1.034, 1.068, 1.102)):
                if index < 2:
                    actions.request_redraw(document_changed=True)
                else:
                    actions.request_redraw(document_changed=False)
                with patch('stream.c4d_actions.time.monotonic',return_value=now):
                    self.assertTrue(actions.flush_redraw(capture_due=True))
                if index in (1, 2):
                    self.assertTrue(actions._document_update_pending)
                    self.assertFalse(actions._redraw_pending)
            self.assertEqual(api.DrawViews.call_count,4)
            self.assertEqual(api.EventAdd.call_count,2)
            self.assertFalse(actions._document_update_pending)

    def test_controls_only_document_refresh_keeps_the_thirty_hz_cadence(self):
        actions, _, api = self.fixture()
        with patch('stream.c4d_actions.c4d',api):
            for now, capture in ((1.0, True), (1.034, False), (1.068, False)):
                actions.request_redraw(document_changed=True)
                with patch('stream.c4d_actions.time.monotonic',return_value=now):
                    self.assertTrue(actions.flush_redraw(capture_due=capture))
            self.assertEqual(api.EventAdd.call_count,3)
            self.assertEqual(api.DrawViews.call_count,1)

    def test_video_completes_the_draw_and_seeks_still_evaluate_animation(self):
        actions, _, api = self.fixture()
        api.DRAWFLAGS_NO_THREAD = 1
        api.DRAWFLAGS_NO_ANIMATION = 2
        api.DRAWFLAGS_ONLY_ACTIVE_VIEW = 4
        api.DRAWFLAGS_SKIP_IF_THREADED_DRAW_ACTIVE = 8
        actions._sync_draw_views(api)
        api.DrawViews.assert_called_with(7)
        actions._sync_draw_views(api, animate=True)
        api.DrawViews.assert_called_with(5)

    def test_failed_document_notification_retries_on_the_next_video_ticket(self):
        actions, _, api = self.fixture()
        api.EventAdd.side_effect = [RuntimeError('host redraw busy'), None]
        with patch('stream.c4d_actions.c4d',api):
            actions.request_redraw(document_changed=True)
            with patch('stream.c4d_actions.time.monotonic',return_value=1.0):
                self.assertFalse(actions.flush_redraw(capture_due=True))
            self.assertTrue(actions._document_update_pending)
            with patch('stream.c4d_actions.time.monotonic',return_value=1.034):
                self.assertTrue(actions.flush_redraw(capture_due=True))
            self.assertEqual(api.EventAdd.call_count,2)
            self.assertFalse(actions._document_update_pending)

    def test_cumulative_translation_recovers_dropped_packets(self):
        actions, cam, api = self.fixture()
        start = Vector(cam.matrix.off)
        self.ar(actions,api,1,total=.01,seq=1)
        self.ar(actions,api,1.05,total=.05,seq=5)
        self.assertAlmostEqual(cam.matrix.off.x-start.x,5,places=6)

    def test_first_joystick_after_gap_preserves_active_ar_origin(self):
        actions, cam, api = self.fixture()
        actions._last_cam_fps_ts = .1
        self.ar(actions,api,2,yaw=.2)
        self.fps(actions,api,2.05,move=(1,0,0))
        self.assertEqual(actions._ar_last_origin_id,1)
        self.assertIsNotNone(actions._ar_base_yaw)

    def test_starting_scene_playback_keeps_live_heading_and_translation_origin(self):
        actions, cam, api = self.fixture()
        actions._emit_timeline_state_for_doc = Mock()
        actions._set_timeline_playback = Mock(return_value=True)
        self.ar(actions,api,1,total=.01,seq=1)
        self.fps(actions,api,1.05,look=(1,0))
        before = Vector(cam.matrix.off)
        heading = hpb(cam.matrix).x
        self.send(actions,api,'timeline',{'action':'play'},1.08)
        self.ar(actions,api,1.1,total=.02,seq=2)
        self.assertAlmostEqual(hpb(cam.matrix).x,heading,places=6)
        self.assertAlmostEqual((cam.matrix.off-before).GetLength(),1,places=6)
        self.assertTrue(actions._timeline_playing)

    def test_timeline_reset_rebases_cumulative_translation_without_jump(self):
        actions, cam, api = self.fixture()
        self.ar(actions,api,1,yaw=.2,total=.2,seq=1)
        actions._reset_camera_input_state()
        before = Vector(cam.matrix.off)
        heading = hpb(cam.matrix).x
        self.ar(actions,api,1.1,yaw=.2,total=.21,seq=2)
        self.assertLess((cam.matrix.off-before).GetLength(),1e-6)
        self.assertAlmostEqual(hpb(cam.matrix).x,heading,places=6)
        self.ar(actions,api,1.2,yaw=.21,total=.22,seq=3)
        self.assertAlmostEqual((cam.matrix.off-before).GetLength(),1,places=6)
        self.assertAlmostEqual(hpb(cam.matrix).x,heading+.01,places=6)

    def test_camera_keyed_playback_blocks_live_inputs_but_recording_accepts_them(self):
        actions, cam, api = self.fixture()
        doc = actions._active_doc()
        doc.GetTime = lambda:SimpleNamespace(GetFrame=lambda _:10)
        actions._camera_keyframes = lambda *_:({10,11},{10,11})
        actions._timeline_bounds = lambda *_:(0,30)
        actions._timeline_playing = True
        before = Vector(cam.matrix.off)
        self.ar(actions,api,1,yaw=.2,total=.1,seq=1)
        self.fps(actions,api,1.05,move=(1,0,0))
        self.assertLess((cam.matrix.off-before).GetLength(),1e-6)
        self.assertEqual(actions._ar_applied_samples,0)
        self.assertEqual(actions._fps_applied_samples,0)
        actions._timeline_recording = True
        self.ar(actions,api,1.1,total=.2,seq=2)
        self.fps(actions,api,1.15,move=(1,0,0))
        self.assertGreater((cam.matrix.off-before).GetLength(),.1)
        self.assertEqual(actions._ar_applied_samples,1)
        self.assertEqual(actions._fps_applied_samples,1)

    def test_ar_joystick_translation_ignores_roll_and_preserves_physical_tilt(self):
        actions, cam, api = self.fixture()
        self.ar(actions,api,1,delta=0)
        rolled = rotation(Vector(0,0,1),.3)
        actions._ar_final_rotation = rolled
        before = Vector(cam.matrix.off)
        self.fps(actions,api,1.05,move=(1,0,0),look=(0,1))
        self.assertLess((cam.matrix.off-before-Vector(10,0,0)).GetLength(),1e-6)
        self.assertLess((cam.matrix.v1-rolled.v1).GetLength(),1e-6)
        self.assertLess((cam.matrix.v2-rolled.v2).GetLength(),1e-6)

    def test_active_ar_and_joystick_target_the_same_scene_camera_in_editor_view(self):
        actions, cam, api = self.fixture()
        editor = SimpleNamespace(GetMg=Matrix, SetMg=Mock())
        actions._find_camera = lambda _:editor
        self.ar(actions,api,1,total=0,seq=1)
        before = Vector(cam.matrix.off)
        self.fps(actions,api,1.05,move=(1,0,0))
        self.assertAlmostEqual((cam.matrix.off-before).GetLength(),10,places=6)
        editor.SetMg.assert_not_called()


if __name__ == '__main__':
    unittest.main()
