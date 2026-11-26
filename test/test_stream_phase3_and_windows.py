"""Phase 3 & 4 tests: AR Framing, Camera Takes Suite, Bonjour, multi-NIC ICE, diagnostics, and Windows portability."""

from __future__ import annotations

import hashlib
import json
import math
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "Omniscient/lib"))

from stream.c4d_framing import (
    FramingController,
    MAX_PENDING_ACTIONS,
    c4d_matrix_to_pose,
    pose_to_c4d_matrix,
)
from stream.c4d_takes import C4DCameraTakesManager
from stream.network_diagnostics import (
    WINERROR_SMART_APP_CONTROL,
    collect_pairing_reachability_diagnostics,
    diagnose_macos_firewall,
    diagnose_windows_firewall,
    diagnose_windows_helper_error,
    redact_path,
)
from stream.pairing import (
    all_lan_ipv4_addresses,
    has_usable_lan_ip,
    loopback_signaling_url,
    make_pairing_url,
)
from stream.pairing_bonjour import BonjourAdvertiser, service_record, txt_wire


class _Vec:
    def __init__(self, x=0.0, y=0.0, z=0.0):
        self.x, self.y, self.z = float(x), float(y), float(z)


class _Mat:
    def __init__(self, off=None, v1=None, v2=None, v3=None):
        self.off = off or _Vec(0, 0, 0)
        self.v1 = v1 or _Vec(1, 0, 0)
        self.v2 = v2 or _Vec(0, 1, 0)
        self.v3 = v3 or _Vec(0, 0, 1)


class _FakeC4D:
    Vector = _Vec
    Matrix = _Mat
    UNDOTYPE_CHANGE = 1

    class utils:
        @staticmethod
        def MatrixToHPB(m):
            # Simple yaw/pitch extraction for tests.
            h = math.atan2(m.v3.x, m.v3.z)
            p = math.asin(max(-1.0, min(1.0, m.v3.y)))
            b = math.atan2(m.v1.y, m.v2.y)
            return _Vec(h, p, b)


class _FakeTakeNode:
    def __init__(self, name):
        self._name = name
        self._children = []

    def GetName(self):
        return self._name

    def SetName(self, name):
        self._name = name

    def GetDown(self):
        return self._children[0] if self._children else None

    def GetNext(self):
        return None


class _FakeTakeData:
    def __init__(self):
        self.main = _FakeTakeNode("Main")
        self.takes = [self.main]
        self.current = self.main

    def GetMainTake(self):
        return self.main

    def AddTake(self, name, parent, clone_from):
        del parent, clone_from
        node = _FakeTakeNode(name)
        self.takes.append(node)
        # Chain children cleanly for traversal
        self.main._children.append(node)
        return node

    def SetCurrentTake(self, node):
        self.current = node

    def DeleteTake(self, node):
        self.takes = [t for t in self.takes if t is not node]
        self.main._children = [t for t in self.main._children if t is not node]


class _FakeDoc:
    def __init__(self):
        self._take_data = _FakeTakeData()

    def GetTakeData(self):
        return self._take_data

    def StartUndo(self):
        pass

    def AddUndo(self, *_args):
        pass

    def EndUndo(self):
        pass


class _FakeCam:
    def __init__(self, name="OmniscientCamera"):
        self._name = name

    def GetName(self):
        return self._name


def test_vendored_blender_take_core_hashes_match_manifest():
    core_dir = REPO_ROOT / "Omniscient/lib/stream/blender_take_core"
    manifest = json.loads((core_dir / "manifest.json").read_text(encoding="utf-8"))
    assert len(manifest["files"]) == 5
    for filename, info in manifest["files"].items():
        raw = (core_dir / filename).read_bytes()
        # Strip the 3-line vendoring header and verify byte-for-byte identity.
        body = b"\n".join(raw.split(b"\n")[3:])
        assert hashlib.sha256(body).hexdigest() == info["source_sha256"]


def test_c4d_framing_basis_roundtrip_and_locks():
    # Identity camera at (100, 200, 300) cm -> (1, 3, 2) m in canonical (+Z up).
    mg = _Mat(off=_Vec(100, 200, 300), v1=_Vec(1, 0, 0), v2=_Vec(0, 1, 0), v3=_Vec(0, 0, 1))
    pose = c4d_matrix_to_pose(mg, units_per_meter=100.0)
    assert pose.position == pytest.approx((1.0, 3.0, 2.0))
    back = pose_to_c4d_matrix(pose, _FakeC4D, units_per_meter=100.0)
    assert (back.off.x, back.off.y, back.off.z) == pytest.approx((100.0, 200.0, 300.0))
    assert (back.v1.x, back.v1.y, back.v1.z) == pytest.approx((1.0, 0.0, 0.0))
    assert (back.v2.x, back.v2.y, back.v2.z) == pytest.approx((0.0, 1.0, 0.0))
    assert (back.v3.x, back.v3.y, back.v3.z) == pytest.approx((0.0, 0.0, 1.0))

    # Inactive framing bypasses completely without allocating/converting.
    ctrl = FramingController()
    assert ctrl.is_bypassable()
    assert ctrl.apply_to_c4d_matrix(mg, _FakeC4D, units_per_meter=100.0) is mg

    # Engage horizon_lock + height_lock -> removes roll (v1.y == 0) and pins C4D Y height.
    ctrl.enqueue_message({"type": "framing.set", "horizon_lock": True, "height_lock": True, "ignored": 123})
    roll = math.radians(25.0)
    rolled = _Mat(
        off=_Vec(100, 200, 300),
        v1=_Vec(math.cos(roll), math.sin(roll), 0),
        v2=_Vec(-math.sin(roll), math.cos(roll), 0),
        v3=_Vec(0, 0, 1),
    )
    out1 = ctrl.apply_to_c4d_matrix(rolled, _FakeC4D, units_per_meter=100.0)
    assert abs(out1.v1.y) < 1e-6
    assert out1.off.y == pytest.approx(200.0)

    # Moving Y up to 450 stays pinned at 200 while height_lock is active.
    moved = _Mat(off=_Vec(150, 450, 350), v1=rolled.v1, v2=rolled.v2, v3=rolled.v3)
    out2 = ctrl.apply_to_c4d_matrix(moved, _FakeC4D, units_per_meter=100.0)
    assert out2.off.y == pytest.approx(200.0)
    assert out2.off.x == pytest.approx(150.0)
    assert abs(out2.v1.y) < 1e-6


def test_c4d_framing_queue_overflow_retains_final_tripod_false_and_go_home():
    ctrl = FramingController()
    ctrl.set_home_from_c4d_matrix(_Mat(off=_Vec(0, 150, 0)), units_per_meter=100.0)
    ctrl.enqueue_message({"type": "framing.set", "tripod": True})
    for _ in range(MAX_PENDING_ACTIONS + 10):
        ctrl.enqueue_message({"type": "framing.recenter"})
    ctrl.enqueue_message({"type": "framing.set", "tripod": False})
    ctrl.enqueue_message({"type": "framing.go_home"})
    ui = ctrl.ui_snapshot()
    assert ui["tripod"] is False
    assert ui["pending_actions"] == MAX_PENDING_ACTIONS
    out = ctrl.apply_to_c4d_matrix(_Mat(off=_Vec(500, 300, 400)), _FakeC4D, units_per_meter=100.0)
    assert ctrl.state.tripod is False
    assert (out.off.x, out.off.y, out.off.z) == pytest.approx((0.0, 150.0, 0.0), abs=1e-4)


def test_c4d_takes_lifecycle_resmooth_sticky_refusal_and_continue_recording():
    doc = _FakeDoc()
    cam = _FakeCam()
    mgr = C4DCameraTakesManager()
    mgr.managed_takes_enabled = True

    # Start Take 1 -> creates Original + Take 001.
    entry1, is_cont = mgr.begin_recording(
        doc, cam, _FakeC4D, fps=30.0, start_frame=0.0, units_per_meter=100.0, lens_mm=35.0
    )
    assert not is_cont
    assert entry1["ordinal"] == 1
    takes = mgr.list_takes(cam, _FakeC4D)
    assert len(takes) == 2
    assert takes[0]["is_original"] is True
    assert takes[1]["ordinal"] == 1

    # Record 5 samples along X with a sharp bump at frame 2.
    for i in range(5):
        x = i * 100.0 + (80.0 if i == 2 else 0.0)
        mgr.active_recorder.record_motion_sample(
            {"type": "cam_motion", "motionSeq": i + 1, "originId": 1},
            _Mat(off=_Vec(x, 150.0, 0.0)),
            timestamp_s=1000.0 + i * (1.0 / 30.0),
            frame=float(i),
            lens_mm=35.0,
        )
    done1 = mgr.finish_recording(cam, _FakeC4D, end_frame=4.0)
    assert done1["raw_available"] is True

    # Re-smooth Take 001 from raw archive -> endpoints pinned, interior smoothed.
    rows_raw = mgr.reprocess_take(doc, cam, _FakeC4D, entry1["id"], smoothing=0.0)
    rows_smooth = mgr.reprocess_take(doc, cam, _FakeC4D, entry1["id"], smoothing=0.8)
    assert len(rows_raw) == 5 and len(rows_smooth) == 5
    assert rows_smooth[0][1] == pytest.approx(rows_raw[0][1])
    assert rows_smooth[-1][1] == pytest.approx(rows_raw[-1][1])
    assert abs(rows_smooth[2][1][0] - rows_raw[2][1][0]) > 1.0

    # Continue recording into Take 001 (punch-in frames 2..4).
    entry_cont, is_cont = mgr.begin_recording(
        doc, cam, _FakeC4D, fps=30.0, start_frame=2.0, units_per_meter=100.0, lens_mm=50.0,
        continue_take_id=entry1["id"],
    )
    assert is_cont and entry_cont["id"] == entry1["id"]
    for i in range(2, 5):
        mgr.active_recorder.record_motion_sample(
            {"type": "cam_motion", "motionSeq": 100 + i, "originId": 2},
            _Mat(off=_Vec(i * 100.0, 300.0, 0.0)),
            timestamp_s=2000.0 + i * (1.0 / 30.0),
            frame=float(i),
            lens_mm=50.0,
        )
    mgr.finish_recording(cam, _FakeC4D, end_frame=4.0)
    spliced = mgr.reprocess_take(doc, cam, _FakeC4D, entry1["id"], smoothing=0.0)
    # Frames 0..1 retain Y=150, frames 2..4 punched in at Y=300!
    assert spliced[0][1][1] == pytest.approx(150.0)
    assert spliced[1][1][1] == pytest.approx(150.0)
    assert spliced[2][1][1] == pytest.approx(300.0)

    # Take 002 with joystick navigation -> sticky refusal blocks motion resmooth even at 0.0,
    # but independent focal-only edit still succeeds!
    entry2, _ = mgr.begin_recording(
        doc, cam, _FakeC4D, fps=30.0, start_frame=0.0, units_per_meter=100.0, lens_mm=24.0
    )
    assert entry2["ordinal"] == 2
    mgr.active_recorder.record_motion_sample(
        {"type": "cam_motion", "motionSeq": 1, "originId": 1},
        _Mat(off=_Vec(0, 100, 0)),
        timestamp_s=3000.0,
        frame=0.0,
        lens_mm=24.0,
    )
    mgr.active_recorder.mark_replay_issue("Joystick navigation used")
    mgr.finish_recording(cam, _FakeC4D, end_frame=0.0)
    with pytest.raises(ValueError, match="Not re-smoothable"):
        mgr.reprocess_take(doc, cam, _FakeC4D, entry2["id"], smoothing=0.0)
    focal_rows = mgr.reprocess_take(doc, cam, _FakeC4D, entry2["id"], focal_mode="CONSTANT", focal_constant=85.0)
    assert focal_rows[0][3] == pytest.approx(85.0)

    # Original cannot be renamed or deleted; Take 002 can.
    orig_id = takes[0]["id"]
    assert not mgr.rename_take(doc, cam, _FakeC4D, orig_id, "Nope")
    assert not mgr.delete_take(doc, cam, _FakeC4D, orig_id)
    assert mgr.rename_take(doc, cam, _FakeC4D, entry2["id"], "Hero Shot")
    assert mgr.delete_take(doc, cam, _FakeC4D, entry2["id"])


def test_pairing_bonjour_multi_nic_and_loopback():
    url = make_pairing_url("c4d-123", "http://192.168.1.42:8787", bonjour=True)
    assert "&bj=1" in url
    assert "signalingHost=192.168.1.42" in url
    assert loopback_signaling_url("http://192.168.1.42:8787") == "http://127.0.0.1:8787"
    assert loopback_signaling_url("https://omniscient-app.com") == "https://omniscient-app.com"
    assert has_usable_lan_ip("192.168.1.42")
    assert not has_usable_lan_ip("127.0.0.1")

    ifconfig_out = (
        "utun3: flags=8051\n\tinet 10.99.0.2\n"
        "en0: flags=8863\n\tinet 192.168.1.42\n"
        "en5: flags=8863\n\tinet 192.168.2.10\n"
    )
    ips = all_lan_ipv4_addresses(command_output=lambda args: ifconfig_out if args == ["ifconfig"] else "")
    assert ips == ["192.168.1.42", "192.168.2.10"]

    name, port, txt = service_record("c4d-123", 8787)
    assert name.startswith("Omniscient C4D ")
    assert port == 8787
    wire = txt_wire(txt)
    assert b"app=c4d" in wire

    closed = []

    class _FakeReg:
        backend = "fake"
        def poll(self):
            return True
        def close(self):
            closed.append(True)

    adv = BonjourAdvertiser(registrar_factory=lambda _rec: _FakeReg())
    assert adv.start("c4d-123", "http://192.168.1.42:8787")
    time.sleep(0.15)
    snap = adv.snapshot()
    assert snap["active"] and snap["ready"] and snap["backend"] == "fake"
    adv.stop()
    assert closed == [True]


def test_network_diagnostics_macos_and_windows_and_redaction():
    assert redact_path(r"C:\Users\John Doe\AppData\helper.exe") == r"C:\Users\<user>\AppData\helper.exe"
    assert redact_path("/Users/raphael/Dev/foo") == "/Users/<user>/Dev/foo"

    mac = diagnose_macos_firewall(
        "/Applications/Maxon Cinema 4D 2026/Cinema 4D.app",
        command_runner=lambda args: "Firewall is enabled" if "--getglobalstate" in args else (
            "Block all is enabled" if "--getblockall" in args else ""
        ),
    )
    assert mac["firewall_enabled"] and mac["block_all"]
    assert any("Block all" in g for g in mac["guidance"])

    sac = diagnose_windows_helper_error("OSError: [WinError 4551] An Application Control policy has blocked this file", WINERROR_SMART_APP_CONTROL)
    assert sac["smart_app_control_blocked"]
    assert any("Smart App Control" in g for g in sac["guidance"])

    win_fw = diagnose_windows_firewall(
        command_runner=lambda args: "State ON" if args[0] == "netsh" else "Norton 360\nWindows Firewall\n"
    )
    assert "Norton 360" in win_fw["third_party_firewalls"]
    combined = collect_pairing_reachability_diagnostics(
        platform_name="win32",
        helper_winerror=WINERROR_SMART_APP_CONTROL,
        command_runner=lambda args: "State ON" if args[0] == "netsh" else "",
    )
    assert combined["smart_app_control_blocked"]
