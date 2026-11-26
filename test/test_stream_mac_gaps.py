"""Tests for remaining Cinema 4D Mac code gaps (Take overrides, FOV keying,
attempt-scoped deadlines, 5s post-reconnect no-video watchdog, support bundle,
cached Auto Depth raycast, and loopback QR hold)."""

from __future__ import annotations

import json
import math
import os
import sys
import tempfile
import types
import zipfile
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "Omniscient", "lib")))

from stream import c4d_actions
from stream.c4d_takes import C4DCameraTakesManager
from stream.connection_deadline import (
    NO_VIDEO_AFTER_RECONNECT_S,
    RESTART_SDP_PROGRESS_S,
    SDP_PROGRESS_S,
    TRANSPORT_PROGRESS_S,
    ConnectionAttemptWatchdog,
)
from stream.support_bundle import discover_c4d_crash_logs, export_support_bundle


class _FakeOverride:
    def __init__(self, target):
        self.target = target
        self.updated_descs = []

    def UpdateSceneNode(self, take_data, desc_id):
        self.updated_descs.append(desc_id)


class _FakeTake:
    def __init__(self, name):
        self.name = name
        self.override_nodes = []
        self.override_params = []
        self.children = []
        self._next = None

    def GetName(self):
        return self.name

    def SetName(self, name):
        self.name = name

    def GetDown(self):
        return self.children[0] if self.children else None

    def GetNext(self):
        return self._next

    def OverrideNode(self, take_data, node, delete_anim):
        self.override_nodes.append((node, bool(delete_anim)))
        return _FakeOverride(node)

    def FindOrAddOverrideParam(self, take_data, node, desc_id, value, deleteAnim=False):
        ov = _FakeOverride(node)
        self.override_params.append((desc_id, value, bool(deleteAnim), ov))
        return ov


class _FakeTakeData:
    def __init__(self):
        self.main = _FakeTake("Main")
        self.current = self.main
        self.takes = [self.main]

    def GetMainTake(self):
        return self.main

    def AddTake(self, name, parent, clone_from):
        t = _FakeTake(name)
        if parent is not None:
            if parent.children:
                parent.children[-1]._next = t
            parent.children.append(t)
        self.takes.append(t)
        return t

    def SetCurrentTake(self, take):
        self.current = take


class _FakeVector:
    def __init__(self, x=0.0, y=0.0, z=0.0):
        if isinstance(x, _FakeVector):
            self.x, self.y, self.z = x.x, x.y, x.z
        else:
            self.x, self.y, self.z = float(x), float(y), float(z)

    def __add__(self, other):
        return _FakeVector(self.x + other.x, self.y + other.y, self.z + other.z)

    def __sub__(self, other):
        return _FakeVector(self.x - other.x, self.y - other.y, self.z - other.z)

    def __mul__(self, scalar):
        return _FakeVector(self.x * scalar, self.y * scalar, self.z * scalar)

    def __neg__(self):
        return _FakeVector(-self.x, -self.y, -self.z)

    def __mod__(self, other):
        return _FakeVector(
            self.y * other.z - self.z * other.y,
            self.z * other.x - self.x * other.z,
            self.x * other.y - self.y * other.x,
        )

    def GetLength(self):
        return math.sqrt(self.x * self.x + self.y * self.y + self.z * self.z)

    def GetLengthSquared(self):
        return self.x * self.x + self.y * self.y + self.z * self.z

    def GetNormalized(self):
        l = self.GetLength()
        return _FakeVector(self.x / l, self.y / l, self.z / l) if l > 1e-12 else _FakeVector(0, 0, 1)


class _FakeMatrix:
    def __init__(self, off=None, v1=None, v2=None, v3=None):
        self.off = _FakeVector(off) if off is not None else _FakeVector()
        self.v1 = _FakeVector(v1) if v1 is not None else _FakeVector(1, 0, 0)
        self.v2 = _FakeVector(v2) if v2 is not None else _FakeVector(0, 1, 0)
        self.v3 = _FakeVector(v3) if v3 is not None else _FakeVector(0, 0, 1)

    def __invert__(self):
        return _FakeMatrix(off=-self.off, v1=self.v1, v2=self.v2, v3=self.v3)

    def __mul__(self, vec):
        return _FakeVector(vec.x + self.off.x, vec.y + self.off.y, vec.z + self.off.z)

    def MulV(self, vec):
        return _FakeVector(vec)


class _FakeKey:
    def __init__(self):
        self.value = 0.0
        self.interp = None

    def SetValue(self, curve, val):
        self.value = float(val)

    def SetInterpolation(self, curve, interp):
        self.interp = interp


class _FakeCurve:
    def __init__(self):
        self.keys = {}
        self.defaults_called = 0

    def AddKey(self, bt):
        k = _FakeKey()
        self.keys[bt] = k
        return {"key": k, "nidx": len(self.keys) - 1}

    def SetKeyDefault(self, doc, idx):
        self.defaults_called += 1

    def GetKeyCount(self):
        return len(self.keys)


class _FakeTrack:
    def __init__(self, cam, track_id):
        self.cam = cam
        self.track_id = track_id
        self.curve = _FakeCurve()

    def GetCurve(self):
        return self.curve

    def GetDescriptionID(self):
        return self.track_id


class _FakeCam:
    def __init__(self):
        self.mg = _FakeMatrix()
        self.params = {900: 36.0, 901: 0.9}
        self.tracks = {}

    def GetName(self):
        return "OmniscientCamera"

    def GetMg(self):
        return self.mg

    def SetMg(self, mg):
        self.mg = mg

    def __getitem__(self, key):
        return self.params.get(key, 36.0 if key == 900 else 0.9)

    def __setitem__(self, key, val):
        self.params[key] = val

    def FindCTrack(self, tid):
        return self.tracks.get(tid)

    def InsertTrackSorted(self, track):
        self.tracks[track.track_id] = track


def _make_fake_c4d():
    mod = types.SimpleNamespace()
    mod.Vector = _FakeVector
    mod.Matrix = _FakeMatrix
    mod.DTYPE_VECTOR = 19
    mod.DTYPE_REAL = 20
    mod.ID_BASEOBJECT_POSITION = 100
    mod.ID_BASEOBJECT_ROTATION = 101
    mod.CAMERAOBJECT_APERTURE = 900
    mod.CAMERAOBJECT_FOV = 901
    mod.CAMERA_FOCUS = 902
    mod.CINTERPOLATION_LINEAR = 2
    mod.Opolygon = 5100
    mod.DescLevel = lambda id_, dtype, creator: (id_, dtype, creator)
    mod.DescID = lambda *levels: tuple(levels)
    mod.BaseTime = lambda frame, fps: (int(frame), int(fps))
    mod.CTrack = _FakeTrack
    mod.utils = types.SimpleNamespace(
        MatrixToHPB=lambda mg: _FakeVector(0, 0, 0),
        HPBToMatrix=lambda v: _FakeMatrix(),
        RotAxisToMatrix=lambda axis, ang: _FakeMatrix(),
    )
    return mod


def test_take_system_creates_explicit_overrides_and_syncs():
    fake_c4d = _make_fake_c4d()
    take_data = _FakeTakeData()
    doc = types.SimpleNamespace(GetTakeData=lambda: take_data)
    cam = _FakeCam()

    mgr = C4DCameraTakesManager()
    mgr.managed_takes_enabled = True
    entry, is_continue = mgr.begin_recording(
        doc, cam, fake_c4d, fps=30.0, start_frame=0.0, units_per_meter=100.0, lens_mm=35.0
    )
    assert entry is not None and not is_continue
    orig_take = next(t for t in take_data.takes if t.name.endswith(".Original"))
    new_take = next(t for t in take_data.takes if t.name == entry["native_take_name"])
    assert len(orig_take.override_nodes) == 1
    assert orig_take.override_nodes[0][1] is False
    # New take overrides position, rotation, components, FOV, FOCUS with deleteAnim=True
    assert len(new_take.override_params) >= 8
    assert all(p[2] is True for p in new_take.override_params)
    assert all(len(p[3].updated_descs) == 1 for p in new_take.override_params)

    synced = mgr.sync_take_overrides(doc, cam, fake_c4d, take_id=entry["id"])
    assert synced >= 8


def test_fov_track_keying_during_live_focal_and_reprocess():
    fake_c4d = _make_fake_c4d()
    cam = _FakeCam()
    doc = types.SimpleNamespace(
        GetFps=lambda: 30,
        GetTime=lambda: types.SimpleNamespace(GetFrame=lambda fps: 12),
        GetActiveBaseDraw=lambda: None,
        GetRenderBaseDraw=lambda: None,
        StartUndo=lambda: None,
        EndUndo=lambda: None,
    )
    with mock.patch.object(c4d_actions, "c4d", fake_c4d):
        actions = c4d_actions.C4DActions()
        actions._active_doc = lambda: doc
        actions._live_control_scene_camera = lambda d: cam
        actions._request_redraw = lambda: None
        actions._sync_draw_views = lambda *a, **k: None
        actions._timeline_recording = True
        actions.takes.managed_takes_enabled = True
        actions.takes.begin_recording(
            doc, cam, fake_c4d, fps=30.0, start_frame=0.0, units_per_meter=100.0, lens_mm=35.0
        )

        actions._handle_focal_length({"mm": 50.0})
        actions.action_queue.drain(10)

        fov_tid = ((fake_c4d.CAMERAOBJECT_FOV, fake_c4d.DTYPE_REAL, 0),)
        assert fov_tid in cam.tracks
        fov_curve = cam.tracks[fov_tid].GetCurve()
        assert (12, 30) in fov_curve.keys
        expected_fov = 2.0 * math.atan((36.0 * 0.5) / 50.0)
        assert math.isclose(fov_curve.keys[(12, 30)].value, expected_fov, rel_tol=1e-6)


def test_connection_attempt_watchdog_retires_stale_and_5s_post_reconnect_watchdog():
    wd = ConnectionAttemptWatchdog()
    wd.reset(now=100.0, pending=True, reconnected=False)

    # First attempt starts
    s1 = {"pipelineId": 1, "negotiationId": 10, "webrtc_connected": False}
    assert wd.observe_connect_progress(s1, peer_instance="ios-a", now=101.0) == "active"

    # Superseding negotiation retires attempt (1, 10) and grants restart budget
    s2 = {"pipelineId": 1, "negotiationId": 11, "webrtc_connected": False}
    assert wd.observe_connect_progress(s2, peer_instance="ios-a", now=105.0) == "active"
    assert wd.observe_connect_progress(s1, peer_instance="ios-a", now=200.0) == "stale"

    # Transport diagnostics move attempt into transport phase with fresh budget
    s2_ice = {"pipelineId": 1, "negotiationId": 11, "webrtc_connected": False,
              "transportDiagnostics": {"nominated_pair_count": 0}}
    assert wd.observe_connect_progress(s2_ice, peer_instance="ios-a", now=110.0) == "active"
    assert wd.phase == "transport"
    assert wd.observe_connect_progress(s2_ice, peer_instance="ios-a", now=110.0 + TRANSPORT_PROGRESS_S + 0.1) == "expired"

    # Post-reconnect 5s no-video watchdog
    wd.reset(now=300.0, pending=True, reconnected=True)
    connected = {"pipelineId": 2, "webrtc_connected": True, "mediaProgress": {"sentFramesTotal": 0}}
    assert wd.observe_post_reconnect_video(connected, now=301.0, viewport_enabled=True, paused=False, producer_fresh=True) is False
    assert wd.observe_post_reconnect_video(connected, now=301.0 + NO_VIDEO_AFTER_RECONNECT_S - 0.1, viewport_enabled=True, paused=False, producer_fresh=True) is False
    assert wd.observe_post_reconnect_video(connected, now=301.0 + NO_VIDEO_AFTER_RECONNECT_S + 0.1, viewport_enabled=True, paused=False, producer_fresh=True) is True

    # If video advances, watchdog disarms
    wd.reset(now=400.0, pending=True, reconnected=True)
    assert wd.observe_post_reconnect_video(connected, now=401.0, viewport_enabled=True, paused=False, producer_fresh=True) is False
    flowing = {"pipelineId": 2, "webrtc_connected": True, "mediaProgress": {"sentFramesTotal": 3}}
    assert wd.observe_post_reconnect_video(flowing, now=402.0, viewport_enabled=True, paused=False, producer_fresh=True) is False
    assert wd.reconnected_session is False


def test_support_bundle_redacts_paths_and_uses_neutral_crash_names():
    with tempfile.TemporaryDirectory() as tmp:
        crash_dir = Path(tmp) / "crashes"
        crash_dir.mkdir()
        crash_file = crash_dir / "Cinema4D_raphael_personal_host.ips"
        crash_file.write_text("Crashed in /Users/secretuser/Projects/demo.c4d\n", encoding="utf-8")

        fake_runtime = types.SimpleNamespace(
            get_diagnostics_snapshot=lambda: {"helper": "/Users/secretuser/bin/omniscient-helper"},
            get_reachability_diagnostics=lambda: {"app_path": "/Users/secretuser/Cinema4D.app"},
            bonjour=types.SimpleNamespace(snapshot=lambda: {"active": True}),
        )
        out_zip = Path(tmp) / "diag.zip"
        result = export_support_bundle(fake_runtime, output_path=str(out_zip), crash_search_roots=[str(crash_dir)])
        assert Path(result).is_file()
        with zipfile.ZipFile(result) as zf:
            names = zf.namelist()
            assert "diagnostics.json" in names
            assert "crash_logs/c4d_crash_01.log" in names
            assert not any("raphael" in n or "personal" in n for n in names)
            diag_text = zf.read("diagnostics.json").decode("utf-8")
            crash_text = zf.read("crash_logs/c4d_crash_01.log").decode("utf-8")
            assert "secretuser" not in diag_text
            assert "secretuser" not in crash_text
            parsed = json.loads(diag_text)
            assert parsed["bonjour"]["active"] is True


def test_cached_auto_depth_raycast_and_lateral_invalidation():
    fake_c4d = _make_fake_c4d()
    ray_calls = {"count": 0, "dist": 12.5}

    class _FakeCollider:
        def Init(self, obj):
            return True

        def Intersect(self, pos, direction, length):
            ray_calls["count"] += 1
            return True

        def GetNearestIntersection(self):
            return {"distance": ray_calls["dist"]}

    fake_c4d.utils.GeRayCollider = _FakeCollider

    poly_obj = types.SimpleNamespace(
        CheckType=lambda t: t == fake_c4d.Opolygon,
        GetMg=lambda: _FakeMatrix(),
        GetDown=lambda: None,
        GetNext=lambda: None,
    )
    doc = types.SimpleNamespace(GetFirstObject=lambda: poly_obj)
    cam = _FakeCam()

    with mock.patch.object(c4d_actions, "c4d", fake_c4d):
        actions = c4d_actions.C4DActions()
        pos = _FakeVector(0, 0, 0)
        fwd = _FakeVector(0, 0, 1)

        d1 = actions._probe_adaptive_depth(doc, cam, pos, fwd, fallback_depth=5.0)
        assert d1 == pytest.approx(12.5)
        assert ray_calls["count"] == 1

        # Second call at same pose uses cache
        ray_calls["dist"] = 40.0
        d2 = actions._probe_adaptive_depth(doc, cam, pos, fwd, fallback_depth=5.0)
        assert d2 == pytest.approx(12.5)
        assert ray_calls["count"] == 1

        # Lateral move invalidates cache immediately
        d3 = actions._probe_adaptive_depth(doc, cam, pos, fwd, fallback_depth=5.0, move_x=0.5)
        assert d3 == pytest.approx(40.0)
        assert ray_calls["count"] == 2
