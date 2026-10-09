"""Camera invariants for Blender-compatible input, independent of the SDK."""
import math
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'Omniscient/lib'))
from stream.c4d_actions import C4DActions


class Vector:
    def __init__(self, x=0, y=0, z=0):
        self.x, self.y, self.z = (x.x, x.y, x.z) if isinstance(x, Vector) else (x, y, z)
    def __add__(self, v): return Vector(self.x+v.x, self.y+v.y, self.z+v.z)
    def __sub__(self, v): return Vector(self.x-v.x, self.y-v.y, self.z-v.z)
    def __neg__(self): return Vector(-self.x, -self.y, -self.z)
    def __mul__(self, k): return Vector(self.x*k, self.y*k, self.z*k)
    def __mod__(self, v): return Vector(self.y*v.z-self.z*v.y, self.z*v.x-self.x*v.z, self.x*v.y-self.y*v.x)
    def GetLengthSquared(self): return self.x**2+self.y**2+self.z**2
    def GetLength(self): return math.sqrt(self.GetLengthSquared())
    def GetNormalized(self): return self*(1/self.GetLength()) if self.GetLength() else Vector()


class Matrix:
    def __init__(self):
        self.v1, self.v2, self.v3, self.off = Vector(1,0,0), Vector(0,1,0), Vector(0,0,1), Vector()
    def MulV(self, v): return self.v1*v.x+self.v2*v.y+self.v3*v.z


def rotation(axis, angle):
    axis = axis.GetNormalized()
    def rotated(v):
        dot = axis.x*v.x+axis.y*v.y+axis.z*v.z
        return v*math.cos(angle)+(axis % v)*math.sin(angle)+axis*(dot*(1-math.cos(angle)))
    matrix = Matrix()
    matrix.v1, matrix.v2, matrix.v3 = (rotated(v) for v in (matrix.v1,matrix.v2,matrix.v3))
    return matrix


class NavigationParityTests(unittest.TestCase):
    def fixture(self):
        cam = SimpleNamespace(matrix=Matrix())
        cam.matrix.off = Vector(10,130,-600)
        cam.GetMg = lambda:cam.matrix
        cam.SetMg = lambda m:setattr(cam,'matrix',m)
        stale_view = Matrix()
        stale_view.off = Vector(777,777,777)
        bd = SimpleNamespace(HasCameraLink=lambda:True, GetMg=lambda:stale_view)
        node = SimpleNamespace(CheckType=lambda _:False, GetMg=Matrix,
                               GetDown=lambda:None, GetNext=lambda:None)
        doc = SimpleNamespace(GetActiveBaseDraw=lambda:bd, GetFirstObject=lambda:node)
        actions = C4DActions()
        actions._active_doc = lambda:doc
        actions._find_camera = lambda _:cam
        actions._doc_units_per_meter = lambda _:100
        actions._is_plain_timeline_playback_active = lambda:False
        actions._set_camera_anim_override = Mock()
        actions._record_live_playback_frame = Mock()
        actions._refresh_camera_view_after_control = Mock()
        api = SimpleNamespace(Vector=Vector, Matrix=Matrix, Ocamera=1,
                              utils=SimpleNamespace(RotAxisToMatrix=rotation))
        return actions, cam, api

    def apply(self, actions, api, *, move=(0,0,0), look=(0,0), mode='joystick', **options):
        with patch('stream.c4d_actions.c4d', api):
            result = actions.dispatch('cam_fps', {'move':move, 'look':look, 'moveSpeed':1,
                'lookSpeed':1, 'dt':.1, 'viewportInputMode':mode, **options})
            self.assertTrue(result.success)
            actions.action_queue.drain()

    def test_first_move_preserves_other_axes_with_an_off_axis_scene_pivot(self):
        for move, delta in (((1,0,0),Vector(10,0,0)), ((0,1,0),Vector(0,0,10)),
                            ((0,0,1),Vector(0,10,0)), ((0,0,0),Vector())):
            with self.subTest(move=move):
                actions, cam, api = self.fixture()
                before = Vector(cam.matrix.off)
                self.apply(actions, api, move=move)
                self.assertLess((cam.matrix.off-before-delta).GetLength(),1e-6)
                # The linked camera, not a potentially stale BaseDraw matrix,
                # remains authoritative at a new gesture's first input.
                self.assertLess((actions._orbit_pivot+actions._orbit_offset-cam.matrix.off).GetLength(),1e-6)

    def test_joystick_look_changes_orientation_without_translating_camera(self):
        actions, cam, api = self.fixture()
        before = Vector(cam.matrix.off)
        self.apply(actions, api, look=(.5,.25))
        self.assertLess((cam.matrix.off-before).GetLength(),1e-6)
        self.assertGreater((cam.matrix.v3-Vector(0,0,1)).GetLength(),.01)
        self.assertAlmostEqual(cam.matrix.v3.GetLength(),1)

    def test_touch_look_orbits_and_preserves_distance(self):
        actions, cam, api = self.fixture()
        before = Vector(cam.matrix.off)
        self.apply(actions, api, look=(.5,.25),mode='touch')
        self.assertGreater((cam.matrix.off-before).GetLength(),1)
        self.assertAlmostEqual(cam.matrix.off.GetLength(),before.GetLength(),places=6)

    def test_adaptive_multiplier_changes_screen_proportional_translation(self):
        changes = []
        for multiplier in (1,2):
            actions, cam, api = self.fixture()
            before = Vector(cam.matrix.off)
            self.apply(actions, api, move=(1,0,0),moveMode='adaptive',moveMultiplier=multiplier)
            changes.append((cam.matrix.off-before).GetLength())
            self.assertAlmostEqual(cam.matrix.off.y,before.y)
            self.assertAlmostEqual(cam.matrix.off.z,before.z)
        self.assertGreater(changes[0],0)
        self.assertAlmostEqual(changes[1],2*changes[0],places=6)

    def test_coalescing_retains_gesture_begin_mode_for_later_deltas(self):
        actions, cam, api = self.fixture()
        before = Vector(cam.matrix.off)
        with patch('stream.c4d_actions.c4d', api):
            actions.dispatch('cam_fps', {'move':[0,0,0], 'look':[0,0], 'viewportInputMode':'touch'})
            actions.dispatch('cam_fps', {'move':[1,0,0], 'look':[0,0], 'dt':.1})
            actions.action_queue.drain()
        # Touch drag pans opposite to joystick movement; losing the begin
        # field would use FPS translation and move in the opposite direction.
        self.assertLess(cam.matrix.off.x,before.x)


if __name__ == '__main__':
    unittest.main()
