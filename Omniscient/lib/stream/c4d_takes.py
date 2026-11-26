"""Cinema 4D Camera Takes Suite adapter.

Uses Cinema 4D's native Take System (`doc.GetTakeData()`) for per-take transform
and lens animation overrides, combined with scene-owned BaseContainer metadata
and the vendored pure Blender cores (`blender_take_core`) for:
- Non-destructive Original snapshot + monotonic numbered takes
- Immutable v2 raw wire archives (with identical Blender size/sample caps)
- Sticky replay refusal on joystick/origin changes (while retaining focal edits)
- Transactional stop (keyed animation preserved even if packing fails)
- Continue recording (frame-range punch-in splice into an existing take)
- Offline zero-phase re-smoothing with framing provenance replay
- Independent focal-length editing
"""

from __future__ import annotations

import json
import logging
import math
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .blender_take_core.framing import Pose
from .blender_take_core.take_continue import replay_segments, splice_archive, splice_keys
from .blender_take_core.take_core import (
    MAX_FRAMING_BYTES,
    MAX_FRAMING_EVENTS,
    MAX_RAW_BYTES,
    MAX_RAW_SAMPLES,
    MAX_SAMPLE_BYTES,
    action_name,
    pack_raw,
    raw_pose,
    take_plan,
    unpack_archive,
)
from .blender_take_core.take_framing import replay_framing
from .blender_take_core.take_resmooth_core import focal_curve, smooth_motion
from .c4d_framing import c4d_matrix_to_pose, pose_to_c4d_matrix


logger = logging.getLogger(__name__)

# Unique container IDs stored on the managed camera's BaseContainer.
OMNISCIENT_TAKES_CONTAINER_ID = 1063042
_KEY_META_JSON = 1001
_KEY_RAW_BASE = 2000
_CHUNK_CHARS = 512 * 1024  # Safe chunk size for C4D BaseContainer string entries.


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _matrix_to_quaternion_wxyz(r: Tuple[Tuple[float, ...], ...]) -> List[float]:
    trace = r[0][0] + r[1][1] + r[2][2]
    if trace > 0.0:
        scale = math.sqrt(trace + 1.0) * 2.0
        return [
            scale / 4.0,
            (r[2][1] - r[1][2]) / scale,
            (r[0][2] - r[2][0]) / scale,
            (r[1][0] - r[0][1]) / scale,
        ]
    i = max(range(3), key=lambda axis: r[axis][axis])
    j, k = (i + 1) % 3, (i + 2) % 3
    scale = math.sqrt(max(0.0, 1.0 + r[i][i] - r[j][j] - r[k][k])) * 2.0
    q = [0.0, 0.0, 0.0, 0.0]
    q[0] = (r[k][j] - r[j][k]) / scale
    q[i + 1] = scale / 4.0
    q[j + 1] = (r[j][i] + r[i][j]) / scale
    q[k + 1] = (r[k][i] + r[i][k]) / scale
    return q


def _quaternion_wxyz_to_matrix(q: Sequence[float]) -> Tuple[Tuple[float, float, float], ...]:
    w, x, y, z = float(q[0]), float(q[1]), float(q[2]), float(q[3])
    return (
        (1.0 - 2.0 * (y * y + z * z), 2.0 * (x * y - z * w), 2.0 * (x * z + y * w)),
        (2.0 * (x * y + z * w), 1.0 - 2.0 * (x * x + z * z), 2.0 * (y * z - x * w)),
        (2.0 * (x * z - y * w), 2.0 * (y * z + x * w), 1.0 - 2.0 * (x * x + y * y)),
    )


def _pose_to_euler_xyz(pose: Pose, c4d_module: Any, units_per_meter: float) -> Tuple[Tuple[float, float, float], Tuple[float, float, float]]:
    mg = pose_to_c4d_matrix(pose, c4d_module, units_per_meter=units_per_meter)
    hpb = c4d_module.utils.MatrixToHPB(mg)
    return (float(mg.off.x), float(mg.off.y), float(mg.off.z)), (float(hpb.x), float(hpb.y), float(hpb.z))


@dataclass
class RawTakeRecorder:
    """Captures immutable wire samples + canonical unframed poses during recording."""

    fps: float = 30.0
    start_frame: float = 0.0
    units_per_meter: float = 100.0
    initial_lens: float = 50.0
    initial_framing: Optional[Dict[str, Any]] = None
    samples: List[Dict[str, Any]] = field(default_factory=list)
    canonical_poses: List[Dict[str, Any]] = field(default_factory=list)
    replay_issue: str = ""
    raw_status: str = ""
    raw_bytes: int = 0
    origin_id: Optional[int] = None
    origin_seen: bool = False
    _warned_cap: bool = False

    def mark_replay_issue(self, reason: str) -> None:
        """Sticky refusal for motion replay (never cleared once set)."""
        if not self.replay_issue and reason:
            self.replay_issue = str(reason)

    def record_motion_sample(
        self,
        wire_payload: Dict[str, Any],
        raw_c4d_mg: Any,
        *,
        timestamp_s: float,
        frame: float,
        lens_mm: float,
    ) -> None:
        if self.raw_status:
            return
        if not isinstance(wire_payload, dict):
            self.mark_replay_issue("Malformed raw packet rejected")
            return
        origin = wire_payload.get("originId")
        try:
            oid = int(origin) if origin is not None else None
        except (TypeError, ValueError):
            oid = None
        if self.origin_seen and oid is not None and self.origin_id is not None and oid != self.origin_id:
            self.mark_replay_issue("Origin changed during recording")
        if oid is not None:
            self.origin_id = oid
            self.origin_seen = True

        pose = c4d_matrix_to_pose(raw_c4d_mg, units_per_meter=self.units_per_meter)
        q = _matrix_to_quaternion_wxyz(pose.rotation)
        sample = {
            "received": float(timestamp_s),
            "frame": float(frame),
            "lens": float(lens_mm),
            "canonical_position": [float(v) for v in pose.position],
            "canonical_quaternion_wxyz": [float(v) for v in q],
            "pose": {
                k: v
                for k, v in wire_payload.items()
                if not str(k).startswith("__")
            },
        }
        try:
            encoded_len = len(_json_bytes(sample))
        except (TypeError, ValueError):
            self.mark_replay_issue("Nonfinite raw packet rejected")
            return
        if encoded_len > MAX_SAMPLE_BYTES:
            self._trip_cap("Raw sample byte cap exceeded")
            return
        if len(self.samples) + 1 > MAX_RAW_SAMPLES or (self.raw_bytes + encoded_len) > MAX_RAW_BYTES:
            self._trip_cap("Raw archive capture cap exceeded")
            return
        self.samples.append(sample)
        self.raw_bytes += encoded_len

    def record_focal_event(self, lens_mm: float, *, timestamp_s: float, frame: float) -> None:
        if self.raw_status:
            return
        try:
            val = float(lens_mm)
        except (TypeError, ValueError):
            return
        if not math.isfinite(val) or val <= 0.0:
            return
        sample = {
            "received": float(timestamp_s),
            "frame": float(frame),
            "lens": val,
            "pose": {"type": "focal_length", "mm": val, "timestamp": float(timestamp_s)},
        }
        try:
            encoded_len = len(_json_bytes(sample))
        except (TypeError, ValueError):
            return
        if len(self.samples) + 1 > MAX_RAW_SAMPLES or (self.raw_bytes + encoded_len) > MAX_RAW_BYTES:
            self._trip_cap("Raw archive capture cap exceeded")
            return
        self.samples.append(sample)
        self.raw_bytes += encoded_len

    def _trip_cap(self, reason: str) -> None:
        self.raw_status = reason
        if not self._warned_cap:
            self._warned_cap = True
            logger.warning("Disabling raw archive capture for current take: %s", reason)

    def build_archive(self, framing_provenance: Optional[Dict[str, Any]] = None) -> Tuple[Optional[str], str]:
        """Pack captured raw samples into a compressed v2 archive string."""
        if self.raw_status:
            return None, self.raw_status
        if not self.samples:
            return None, "No raw samples captured"
        framing = framing_provenance if framing_provenance is not None else self.initial_framing
        if framing is not None:
            events = framing.get("events", ())
            try:
                if len(events) > MAX_FRAMING_EVENTS or len(_json_bytes(framing)) > MAX_FRAMING_BYTES:
                    return None, "Framing provenance cap exceeded"
            except (TypeError, ValueError):
                return None, "Invalid framing provenance"
        try:
            packed = pack_raw(
                self.samples,
                framing=framing,
                replay_issue=self.replay_issue,
            )
            return packed, ""
        except Exception as exc:
            return None, str(exc)


def _decode_c4d_archive_rows(
    archive: Dict[str, Any],
    settings: Dict[str, Any],
    start_frame: float,
    *,
    smoothing: float = 0.0,
    focal_mode: str = "RECORDED",
    focal_constant: float = 50.0,
    focal_scale: float = 1.0,
    focal_offset: float = 0.0,
    motion_only_focal: bool = False,
) -> List[Tuple[float, List[float], List[float], float]]:
    """Decode a C4D raw archive into `(frame, canonical_pos, canonical_quat_wxyz, lens_mm)` rows."""
    if not motion_only_focal:
        issue = archive.get("replay_issue")
        if issue:
            raise ValueError("Not re-smoothable: " + str(issue))

    samples = archive.get("samples") or []
    fps = float(settings.get("fps", 30.0) or 30.0)
    lens = float(settings.get("initial_lens", 50.0) or 50.0)
    times: List[float] = []
    frames: List[float] = []
    positions: List[List[float]] = []
    quaternions: List[List[float]] = []
    lenses: List[float] = []

    for sample in samples:
        wire = sample.get("pose") or {}
        kind = wire.get("type", "cam_motion")
        if kind == "focal_length":
            try:
                lens = float(wire.get("mm", sample.get("lens", lens)))
            except (TypeError, ValueError):
                pass
            continue
        pos = sample.get("canonical_position")
        quat = sample.get("canonical_quaternion_wxyz")
        if not (isinstance(pos, list) and len(pos) == 3 and isinstance(quat, list) and len(quat) == 4):
            continue
        t = float(sample.get("received", 0.0))
        if times and t <= times[-1]:
            t = times[-1] + 1e-6
        times.append(t)
        frames.append(float(sample.get("frame", start_frame + ((t - times[0]) * fps))))
        positions.append([float(v) for v in pos])
        quaternions.append([float(v) for v in quat])
        lenses.append(float(sample.get("lens", lens)))

    if not times:
        raise ValueError("Raw archive contains no motion samples")

    if not motion_only_focal:
        positions, quaternions = smooth_motion(times, positions, quaternions, smoothing)
        positions, quaternions = replay_framing(times, positions, quaternions, archive)

    lenses = focal_curve(
        lenses,
        mode=focal_mode,
        constant=focal_constant,
        scale=focal_scale,
        offset=focal_offset,
    )
    return list(zip(frames, positions, quaternions, lenses))


class C4DCameraTakesManager:
    """Manages non-destructive camera takes on C4D's native Take System."""

    def __init__(self) -> None:
        self.managed_takes_enabled = False
        self.continue_recording_enabled = False
        self._active_recorder: Optional[RawTakeRecorder] = None
        self._active_take_id: Optional[str] = None
        self._active_continue_start_frame: Optional[float] = None
        # Fallback in-memory registry for SDK-free unit tests when camera has no BaseContainer.
        self._fallback_store: Dict[int, Dict[str, Any]] = {}

    @staticmethod
    def _get_store_container(cam: Any, c4d_module: Any) -> Optional[Any]:
        get_data = getattr(cam, "GetDataInstance", None)
        if not callable(get_data):
            return None
        bc = get_data()
        if bc is None:
            return None
        sub = bc.GetContainerInstance(OMNISCIENT_TAKES_CONTAINER_ID) if hasattr(bc, "GetContainerInstance") else None
        if sub is None and c4d_module is not None and hasattr(c4d_module, "BaseContainer"):
            sub = c4d_module.BaseContainer()
            bc.SetContainer(OMNISCIENT_TAKES_CONTAINER_ID, sub)
            sub = bc.GetContainerInstance(OMNISCIENT_TAKES_CONTAINER_ID) or sub
        return sub

    def _read_metadata(self, cam: Any, c4d_module: Any) -> Dict[str, Any]:
        sub = self._get_store_container(cam, c4d_module)
        if sub is not None and hasattr(sub, "GetString"):
            raw = str(sub.GetString(_KEY_META_JSON) or "").strip()
            if raw:
                try:
                    data = json.loads(raw)
                    if isinstance(data, dict):
                        return data
                except ValueError:
                    pass
        stored = self._fallback_store.get(id(cam))
        if isinstance(stored, dict):
            return dict(stored["meta"])
        return {"high_water": 0, "active_take_id": "", "takes": []}

    def _write_metadata(self, cam: Any, c4d_module: Any, meta: Dict[str, Any]) -> None:
        sub = self._get_store_container(cam, c4d_module)
        if sub is not None and hasattr(sub, "SetString"):
            sub.SetString(_KEY_META_JSON, json.dumps(meta, separators=(",", ":")))
        entry = self._fallback_store.setdefault(id(cam), {"meta": {}, "raw": {}})
        entry["meta"] = json.loads(json.dumps(meta))

    def _write_raw_blob(self, cam: Any, c4d_module: Any, slot_index: int, blob: str) -> None:
        entry = self._fallback_store.setdefault(id(cam), {"meta": {}, "raw": {}})
        entry["raw"][int(slot_index)] = blob
        sub = self._get_store_container(cam, c4d_module)
        if sub is not None and hasattr(sub, "SetString"):
            # Store in bounded chunks keyed under (_KEY_RAW_BASE + slot_index * 1000 + chunk_idx).
            base_key = _KEY_RAW_BASE + (int(slot_index) * 1000)
            chunks = [blob[i:i + _CHUNK_CHARS] for i in range(0, len(blob), _CHUNK_CHARS)] or [""]
            sub.SetInt32(base_key, len(chunks))
            for idx, chunk in enumerate(chunks):
                sub.SetString(base_key + 1 + idx, chunk)

    def _read_raw_blob(self, cam: Any, c4d_module: Any, slot_index: int) -> Optional[str]:
        sub = self._get_store_container(cam, c4d_module)
        if sub is not None and hasattr(sub, "GetInt32") and hasattr(sub, "GetString"):
            base_key = _KEY_RAW_BASE + (int(slot_index) * 1000)
            count = int(sub.GetInt32(base_key) or 0)
            if count > 0:
                parts = [str(sub.GetString(base_key + 1 + idx) or "") for idx in range(count)]
                return "".join(parts)
        entry = self._fallback_store.get(id(cam))
        if isinstance(entry, dict):
            return entry.get("raw", {}).get(int(slot_index))
        return None

    def is_camera_managed(self, cam: Any, c4d_module: Any = None) -> bool:
        meta = self._read_metadata(cam, c4d_module)
        return bool(meta.get("takes"))

    def should_manage_recording(self, cam: Any, c4d_module: Any = None) -> bool:
        return bool(self.managed_takes_enabled or self.is_camera_managed(cam, c4d_module))

    def list_takes(self, cam: Any, c4d_module: Any = None) -> List[Dict[str, Any]]:
        meta = self._read_metadata(cam, c4d_module)
        return [dict(item) for item in meta.get("takes", [])]

    def _find_native_take(self, doc: Any, native_name: str) -> Optional[Any]:
        get_take_data = getattr(doc, "GetTakeData", None)
        if not callable(get_take_data):
            return None
        take_data = get_take_data()
        if take_data is None:
            return None
        main_take = take_data.GetMainTake()
        if main_take is None:
            return None
        stack = [main_take]
        while stack:
            node = stack.pop()
            if hasattr(node, "GetName") and node.GetName() == native_name:
                return node
            child = node.GetDown() if hasattr(node, "GetDown") else None
            while child is not None:
                stack.append(child)
                child = child.GetNext()
        return None

    def _camera_override_desc_ids(self, c4d_module: Any) -> List[Any]:
        """Return the C4D DescIDs for camera transform & lens Take overrides."""
        if c4d_module is None or not hasattr(c4d_module, "DescID") or not hasattr(c4d_module, "DescLevel"):
            return []
        desc_ids: List[Any] = []
        dtype_vec = getattr(c4d_module, "DTYPE_VECTOR", None)
        dtype_real = getattr(c4d_module, "DTYPE_REAL", None)
        pos_id = getattr(c4d_module, "ID_BASEOBJECT_POSITION", None)
        rot_id = getattr(c4d_module, "ID_BASEOBJECT_ROTATION", None)
        if dtype_vec is not None and dtype_real is not None:
            for vec_id in (pos_id, rot_id):
                if vec_id is None:
                    continue
                vec_lvl = c4d_module.DescLevel(vec_id, dtype_vec, 0)
                desc_ids.append(c4d_module.DescID(vec_lvl))
                for comp in range(3):
                    desc_ids.append(
                        c4d_module.DescID(vec_lvl, c4d_module.DescLevel(1000 + comp, dtype_real, 0))
                    )
        if dtype_real is not None:
            for lens_attr in ("CAMERAOBJECT_FOV", "CAMERA_FOCUS"):
                lens_id = getattr(c4d_module, lens_attr, None)
                if lens_id is not None:
                    desc_ids.append(c4d_module.DescID(c4d_module.DescLevel(lens_id, dtype_real, 0)))
        return desc_ids

    def _ensure_take_camera_overrides(
        self,
        doc: Any,
        take: Any,
        cam: Any,
        c4d_module: Any,
        *,
        delete_anim: bool,
        snapshot_full_node: bool = False,
    ) -> int:
        """Create explicit Take System parameter/track overrides so takes stay isolated from Main/Original."""
        if doc is None or take is None or cam is None:
            return 0
        get_take_data = getattr(doc, "GetTakeData", None)
        if not callable(get_take_data):
            return 0
        take_data = get_take_data()
        if take_data is None:
            return 0

        if snapshot_full_node:
            override_node = getattr(take, "OverrideNode", None)
            if callable(override_node):
                try:
                    override = override_node(take_data, cam, bool(delete_anim))
                    if override is not None:
                        return 1
                except Exception:
                    pass

        find_or_add = getattr(take, "FindOrAddOverrideParam", None)
        if not callable(find_or_add):
            return 0

        created = 0
        for desc_id in self._camera_override_desc_ids(c4d_module):
            try:
                current_val = cam[desc_id]
            except Exception:
                current_val = None
            try:
                override = find_or_add(take_data, cam, desc_id, current_val, deleteAnim=bool(delete_anim))
            except TypeError:
                try:
                    override = find_or_add(take_data, cam, desc_id, current_val)
                except Exception:
                    override = None
            except Exception:
                override = None
            if override is not None:
                created += 1
                update_scene = getattr(override, "UpdateSceneNode", None)
                if callable(update_scene):
                    try:
                        update_scene(take_data, desc_id)
                    except Exception:
                        pass
        return created

    def sync_take_overrides(self, doc: Any, cam: Any, c4d_module: Any, take_id: Optional[str] = None) -> int:
        """Sync active take's BaseOverride scene node parameters after recording/reprocessing."""
        if doc is None or cam is None:
            return 0
        meta = self._read_metadata(cam, c4d_module)
        tid = take_id or meta.get("active_take_id") or ""
        target = next((t for t in meta.get("takes", []) if t.get("id") == tid), None)
        if target is None:
            return 0
        native_take = self._find_native_take(doc, target["native_take_name"])
        if native_take is None:
            return 0
        return self._ensure_take_camera_overrides(
            doc, native_take, cam, c4d_module, delete_anim=False, snapshot_full_node=False
        )

    def _ensure_native_take(self, doc: Any, name: str, *, activate: bool = True) -> Optional[Any]:
        get_take_data = getattr(doc, "GetTakeData", None)
        if not callable(get_take_data):
            return None
        take_data = get_take_data()
        if take_data is None:
            return None
        existing = self._find_native_take(doc, name)
        if existing is None:
            parent = take_data.GetMainTake()
            existing = take_data.AddTake(name, parent, None)
        if activate and existing is not None:
            take_data.SetCurrentTake(existing)
        return existing

    def begin_recording(
        self,
        doc: Any,
        cam: Any,
        c4d_module: Any,
        *,
        fps: float,
        start_frame: float,
        units_per_meter: float,
        lens_mm: float,
        framing_initial: Optional[Dict[str, Any]] = None,
        continue_take_id: Optional[str] = None,
    ) -> Tuple[Optional[Dict[str, Any]], bool]:
        """Prepare a new or continued managed take. Returns `(take_entry, is_continue)`."""
        meta = self._read_metadata(cam, c4d_module)
        takes: List[Dict[str, Any]] = list(meta.get("takes", []))
        high_water = int(meta.get("high_water", 0) or 0)
        cam_name = cam.GetName() if hasattr(cam, "GetName") else "OmniscientCamera"

        # Continue recording into an existing non-Original take when requested.
        target_id = continue_take_id or (meta.get("active_take_id") if self.continue_recording_enabled else "")
        if target_id:
            for item in takes:
                if item.get("id") == target_id and not item.get("is_original"):
                    native_take = self._ensure_native_take(doc, item["native_take_name"], activate=True)
                    self._ensure_take_camera_overrides(
                        doc, native_take, cam, c4d_module, delete_anim=False
                    )
                    meta["active_take_id"] = item["id"]
                    self._write_metadata(cam, c4d_module, meta)
                    self._active_take_id = item["id"]
                    self._active_continue_start_frame = float(start_frame)
                    self._active_recorder = RawTakeRecorder(
                        fps=fps,
                        start_frame=start_frame,
                        units_per_meter=units_per_meter,
                        initial_lens=lens_mm,
                        initial_framing=framing_initial,
                    )
                    return dict(item), True

        entries = [(int(t.get("ordinal", 0)), bool(t.get("is_original", False))) for t in takes]
        need_original, next_ordinal = take_plan(entries, high_water=high_water)

        if need_original:
            orig_name = "{0}.Original".format(cam_name)
            orig_take = self._ensure_native_take(doc, orig_name, activate=False)
            self._ensure_take_camera_overrides(
                doc, orig_take, cam, c4d_module, delete_anim=False, snapshot_full_node=True
            )
            takes.append({
                "id": "original-" + uuid.uuid4().hex[:8],
                "name": "Original",
                "native_take_name": orig_name,
                "ordinal": 0,
                "is_original": True,
                "raw_available": False,
                "raw_status": "Original snapshot",
                "replay_issue": "",
                "smoothing": 0.0,
                "focal_mode": "RECORDED",
                "focal_constant": float(lens_mm),
                "focal_scale": 1.0,
                "focal_offset": 0.0,
                "settings": {"fps": float(fps), "units_per_meter": float(units_per_meter), "initial_lens": float(lens_mm)},
            })

        native_name = action_name(cam_name, next_ordinal)
        new_take = self._ensure_native_take(doc, native_name, activate=False)
        self._ensure_take_camera_overrides(
            doc, new_take, cam, c4d_module, delete_anim=True
        )
        self._ensure_native_take(doc, native_name, activate=True)
        take_entry = {
            "id": "take-" + uuid.uuid4().hex[:8],
            "name": "Take {0:03d}".format(next_ordinal),
            "native_take_name": native_name,
            "ordinal": int(next_ordinal),
            "is_original": False,
            "raw_available": False,
            "raw_status": "Recording",
            "replay_issue": "",
            "smoothing": 0.0,
            "focal_mode": "RECORDED",
            "focal_constant": float(lens_mm),
            "focal_scale": 1.0,
            "focal_offset": 0.0,
            "start_frame": float(start_frame),
            "settings": {"fps": float(fps), "units_per_meter": float(units_per_meter), "initial_lens": float(lens_mm)},
        }
        takes.append(take_entry)
        meta["takes"] = takes
        meta["high_water"] = max(high_water, int(next_ordinal))
        meta["active_take_id"] = take_entry["id"]
        self._write_metadata(cam, c4d_module, meta)

        self._active_take_id = take_entry["id"]
        self._active_continue_start_frame = None
        self._active_recorder = RawTakeRecorder(
            fps=fps,
            start_frame=start_frame,
            units_per_meter=units_per_meter,
            initial_lens=lens_mm,
            initial_framing=framing_initial,
        )
        return dict(take_entry), False

    @property
    def active_recorder(self) -> Optional[RawTakeRecorder]:
        return self._active_recorder

    def finish_recording(
        self,
        cam: Any,
        c4d_module: Any,
        *,
        end_frame: float,
        framing_provenance: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Transactional stop: pack & attach raw archive without ever breaking Stop."""
        recorder = self._active_recorder
        take_id = self._active_take_id
        continue_start = self._active_continue_start_frame
        self._active_recorder = None
        self._active_take_id = None
        self._active_continue_start_frame = None
        if recorder is None or not take_id or cam is None:
            return None

        meta = self._read_metadata(cam, c4d_module)
        target = next((t for t in meta.get("takes", []) if t.get("id") == take_id), None)
        if target is None:
            return None

        try:
            packed, raw_err = recorder.build_archive(framing_provenance=framing_provenance)
            if packed is None:
                target["raw_available"] = False
                target["raw_status"] = raw_err or "Raw unavailable"
                target["replay_issue"] = recorder.replay_issue
            else:
                if continue_start is not None and target.get("raw_available"):
                    prev_blob = self._read_raw_blob(cam, c4d_module, int(target["ordinal"]))
                    if prev_blob:
                        prev_arch = unpack_archive(prev_blob)
                        inc_arch = unpack_archive(packed)
                        segments = splice_archive(
                            prev_arch,
                            target.get("settings") or {},
                            float(target.get("start_frame", 0.0)),
                            inc_arch,
                            {
                                "fps": recorder.fps,
                                "units_per_meter": recorder.units_per_meter,
                                "initial_lens": recorder.initial_lens,
                            },
                            float(continue_start),
                            float(end_frame),
                        )
                        combined_issue = target.get("replay_issue") or recorder.replay_issue
                        packed = pack_raw(
                            inc_arch["samples"],
                            framing=inc_arch.get("framing"),
                            replay_issue=combined_issue,
                            segments=segments,
                        )
                self._write_raw_blob(cam, c4d_module, int(target["ordinal"]), packed)
                target["raw_available"] = True
                target["raw_status"] = "Available"
                target["replay_issue"] = recorder.replay_issue
            self._write_metadata(cam, c4d_module, meta)
            return dict(target)
        except Exception as exc:
            logger.warning("Failed to persist raw archive for take %s (keyed animation preserved): %s", take_id, exc)
            target["raw_available"] = False
            target["raw_status"] = "Archive failed: {0}".format(exc)
            try:
                self._write_metadata(cam, c4d_module, meta)
            except Exception:
                pass
            return dict(target)

    def activate_take(self, doc: Any, cam: Any, c4d_module: Any, take_id: str) -> bool:
        meta = self._read_metadata(cam, c4d_module)
        target = next((t for t in meta.get("takes", []) if t.get("id") == take_id), None)
        if target is None:
            return False
        self._ensure_native_take(doc, target["native_take_name"], activate=True)
        meta["active_take_id"] = take_id
        self._write_metadata(cam, c4d_module, meta)
        return True

    def rename_take(self, doc: Any, cam: Any, c4d_module: Any, take_id: str, new_name: str) -> bool:
        cleaned = str(new_name or "").strip()
        if not cleaned:
            return False
        meta = self._read_metadata(cam, c4d_module)
        target = next((t for t in meta.get("takes", []) if t.get("id") == take_id), None)
        if target is None or target.get("is_original"):
            return False
        native_take = self._find_native_take(doc, target["native_take_name"])
        if native_take is not None and hasattr(native_take, "SetName"):
            if hasattr(doc, "StartUndo"):
                doc.StartUndo()
                doc.AddUndo(getattr(c4d_module, "UNDOTYPE_CHANGE", 0), native_take)
            native_take.SetName(cleaned)
            if hasattr(doc, "EndUndo"):
                doc.EndUndo()
            target["native_take_name"] = cleaned
        target["name"] = cleaned
        self._write_metadata(cam, c4d_module, meta)
        return True

    def delete_take(self, doc: Any, cam: Any, c4d_module: Any, take_id: str) -> bool:
        meta = self._read_metadata(cam, c4d_module)
        takes = list(meta.get("takes", []))
        target = next((t for t in takes if t.get("id") == take_id), None)
        if target is None or target.get("is_original"):
            return False
        remaining = [t for t in takes if t.get("id") != take_id]
        fallback = next((t for t in reversed(remaining) if not t.get("is_original")), None) or (
            remaining[0] if remaining else None
        )
        if fallback is not None:
            self._ensure_native_take(doc, fallback["native_take_name"], activate=True)
            meta["active_take_id"] = fallback["id"]
        else:
            meta["active_take_id"] = ""

        get_take_data = getattr(doc, "GetTakeData", None)
        native_take = self._find_native_take(doc, target["native_take_name"])
        if callable(get_take_data) and native_take is not None:
            take_data = get_take_data()
            if take_data is not None and hasattr(take_data, "DeleteTake"):
                take_data.DeleteTake(native_take)

        meta["takes"] = remaining
        self._write_metadata(cam, c4d_module, meta)
        return True

    def reprocess_take(
        self,
        doc: Any,
        cam: Any,
        c4d_module: Any,
        take_id: str,
        *,
        smoothing: Optional[float] = None,
        focal_mode: Optional[str] = None,
        focal_constant: Optional[float] = None,
        focal_scale: Optional[float] = None,
        focal_offset: Optional[float] = None,
        write_keys_callback=None,
    ) -> List[Tuple[float, Tuple[float, float, float], Tuple[float, float, float], float]]:
        """Reprocess a take from its immutable raw archive (smoothing + framing replay + focal)."""
        meta = self._read_metadata(cam, c4d_module)
        target = next((t for t in meta.get("takes", []) if t.get("id") == take_id), None)
        if target is None or target.get("is_original"):
            raise ValueError("Take not found or is Original")
        if not target.get("raw_available"):
            raise ValueError("Raw archive unavailable for take")

        blob = self._read_raw_blob(cam, c4d_module, int(target["ordinal"]))
        if not blob:
            raise ValueError("Raw archive payload missing")
        archive = unpack_archive(blob)

        eff_smoothing = float(target.get("smoothing", 0.0) if smoothing is None else smoothing)
        eff_focal_mode = str(target.get("focal_mode", "RECORDED") if focal_mode is None else focal_mode)
        eff_focal_const = float(target.get("focal_constant", 50.0) if focal_constant is None else focal_constant)
        eff_focal_scale = float(target.get("focal_scale", 1.0) if focal_scale is None else focal_scale)
        eff_focal_offset = float(target.get("focal_offset", 0.0) if focal_offset is None else focal_offset)
        focal_only = (smoothing is None and focal_mode is not None and bool(archive.get("replay_issue")))

        settings = dict(target.get("settings") or {})
        units_per_meter = float(settings.get("units_per_meter", 100.0) or 100.0)

        if "segments" in archive:
            def _decode_seg(seg_archive, seg_settings, seg_start):
                return _decode_c4d_archive_rows(
                    seg_archive,
                    seg_settings,
                    seg_start,
                    smoothing=eff_smoothing,
                    focal_mode=eff_focal_mode,
                    focal_constant=eff_focal_const,
                    focal_scale=eff_focal_scale,
                    focal_offset=eff_focal_offset,
                    motion_only_focal=focal_only,
                )
            rows = replay_segments(archive["segments"], _decode_seg)
        else:
            rows = _decode_c4d_archive_rows(
                archive,
                settings,
                float(target.get("start_frame", 0.0)),
                smoothing=eff_smoothing,
                focal_mode=eff_focal_mode,
                focal_constant=eff_focal_const,
                focal_scale=eff_focal_scale,
                focal_offset=eff_focal_offset,
                motion_only_focal=focal_only,
            )

        c4d_rows: List[Tuple[float, Tuple[float, float, float], Tuple[float, float, float], float]] = []
        for frame, pos, quat, lens_val in rows:
            pose = Pose(tuple(pos), _quaternion_wxyz_to_matrix(quat))
            c4d_pos, c4d_hpb = _pose_to_euler_xyz(pose, c4d_module, units_per_meter)
            c4d_rows.append((float(frame), c4d_pos, c4d_hpb, float(lens_val)))

        if callable(write_keys_callback):
            native_take = self._ensure_native_take(doc, target["native_take_name"], activate=True)
            self._ensure_take_camera_overrides(
                doc, native_take, cam, c4d_module, delete_anim=not focal_only
            )
            write_keys_callback(doc, cam, c4d_rows, focal_only=focal_only)
            self.sync_take_overrides(doc, cam, c4d_module, take_id=take_id)

        target["smoothing"] = eff_smoothing
        target["focal_mode"] = eff_focal_mode
        target["focal_constant"] = eff_focal_const
        target["focal_scale"] = eff_focal_scale
        target["focal_offset"] = eff_focal_offset
        self._write_metadata(cam, c4d_module, meta)
        return c4d_rows
