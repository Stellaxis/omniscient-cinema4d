"""Cinema 4D adapter for AR Framing controls (horizon lock, height lock, tripod, recenter, home).

Wraps the vendored pure Blender framing core (`blender_take_core.framing`) with:
- Exact basis conversion between C4D left-handed (+Y up, +Z camera forward, doc units)
  and canonical right-handed (+Z up, -Z camera view, meters).
- Bounded 3-field coalesced toggle queue + 64-item ordered action queue.
- Zero-overhead bypass when inactive and no provenance recording is active.
"""

from __future__ import annotations

from collections import deque
from dataclasses import replace
import logging
import math
import threading
from typing import Any, Deque, Dict, List, Optional, Tuple

from .blender_take_core.framing import (
    FramingState,
    Pose,
    apply_framing,
    handle_message,
    heading,
    home_pose,
)


logger = logging.getLogger(__name__)

FRAMING_MESSAGE_TYPES = (
    "framing.set",
    "framing.recenter",
    "framing.go_home",
    "framing.home",
)
MAX_PENDING_ACTIONS = 64


def _normalize_vec3(x: float, y: float, z: float) -> Tuple[float, float, float]:
    length = math.sqrt(x * x + y * y + z * z)
    if not math.isfinite(length) or length <= 1e-12:
        return (0.0, 0.0, 0.0)
    return (x / length, y / length, z / length)


def c4d_matrix_to_pose(mg: Any, units_per_meter: float = 100.0) -> Pose:
    """Convert a C4D Matrix (off, v1, v2, v3) into canonical framing Pose (meters, +Z up, -Z view)."""
    u = float(units_per_meter) if units_per_meter and math.isfinite(units_per_meter) and units_per_meter > 0.0 else 100.0
    pos = (
        float(mg.off.x) / u,
        float(mg.off.z) / u,
        float(mg.off.y) / u,
    )
    # C4D camera columns: v1=right, v2=up, v3=forward (+Z).
    # Canonical world W(v) = (v.x, v.z, v.y); camera backward = -W(v3).
    c0 = _normalize_vec3(float(mg.v1.x), float(mg.v1.z), float(mg.v1.y))
    c1 = _normalize_vec3(float(mg.v2.x), float(mg.v2.z), float(mg.v2.y))
    c2 = _normalize_vec3(-float(mg.v3.x), -float(mg.v3.z), -float(mg.v3.y))
    rot = (
        (c0[0], c1[0], c2[0]),
        (c0[1], c1[1], c2[1]),
        (c0[2], c1[2], c2[2]),
    )
    return Pose(pos, rot)


def pose_to_c4d_matrix(pose: Pose, c4d_module: Any, units_per_meter: float = 100.0) -> Any:
    """Convert canonical framing Pose back into a C4D Matrix (doc units, +Y up, +Z forward)."""
    u = float(units_per_meter) if units_per_meter and math.isfinite(units_per_meter) and units_per_meter > 0.0 else 100.0
    p = pose.position
    r = pose.rotation
    mat = c4d_module.Matrix()
    mat.off = c4d_module.Vector(float(p[0]) * u, float(p[2]) * u, float(p[1]) * u)
    mat.v1 = c4d_module.Vector(float(r[0][0]), float(r[2][0]), float(r[1][0]))
    mat.v2 = c4d_module.Vector(float(r[0][1]), float(r[2][1]), float(r[1][1]))
    mat.v3 = c4d_module.Vector(-float(r[0][2]), -float(r[2][2]), -float(r[1][2]))
    return mat


def serialize_pose(pose: Optional[Pose]) -> Optional[Dict[str, Any]]:
    if pose is None:
        return None
    return {
        "position": [float(v) for v in pose.position],
        "rotation": [[float(v) for v in row] for row in pose.rotation],
    }


def serialize_state(state: FramingState) -> Dict[str, Any]:
    return {
        "horizon_lock": bool(state.horizon_lock),
        "height_lock": bool(state.height_lock),
        "tripod": bool(state.tripod),
        "height": float(state.height),
        "tripod_position": [float(v) for v in state.tripod_position],
        "anchor": serialize_pose(state.anchor),
        "home": serialize_pose(state.home),
        "source": serialize_pose(state.source),
        "target": serialize_pose(state.target),
    }


class FramingController:
    """Thread-safe AR framing intent queue and main-thread pose transformer."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._state = FramingState()
        self._pending_toggles: Dict[str, bool] = {}
        self._pending_home: Optional[Dict[str, Any]] = None
        self._pending_actions: Deque[Dict[str, Any]] = deque()
        self._overflow_warnings = 0
        self._recording_events: Optional[List[Dict[str, Any]]] = None
        self._last_raw_pose: Optional[Pose] = None
        self._last_displayed_pose: Optional[Pose] = None

    @property
    def state(self) -> FramingState:
        with self._lock:
            return self._state

    @property
    def last_raw_pose(self) -> Optional[Pose]:
        with self._lock:
            return self._last_raw_pose

    @property
    def last_displayed_pose(self) -> Optional[Pose]:
        with self._lock:
            return self._last_displayed_pose

    def is_bypassable(self) -> bool:
        """True when inactive, no pending commands, and not recording provenance."""
        with self._lock:
            s = self._state
            return (
                not (s.horizon_lock or s.height_lock or s.tripod or s.source is not None)
                and not self._pending_toggles
                and self._pending_home is None
                and not self._pending_actions
                and self._recording_events is None
            )

    def reset_session(self) -> None:
        with self._lock:
            self._state = FramingState()
            self._pending_toggles.clear()
            self._pending_home = None
            self._pending_actions.clear()
            self._recording_events = None
            self._last_raw_pose = None
            self._last_displayed_pose = None

    def enqueue_message(self, message: Dict[str, Any]) -> bool:
        """Accept a validated framing.* command from phone or local UI."""
        if not isinstance(message, dict):
            return False
        kind = str(message.get("type", "")).strip()
        if kind not in FRAMING_MESSAGE_TYPES:
            return False
        with self._lock:
            if kind == "framing.set":
                accepted = False
                for key in ("horizon_lock", "height_lock", "tripod"):
                    val = message.get(key)
                    if isinstance(val, bool):
                        self._pending_toggles[key] = val
                        accepted = True
                return accepted
            if kind == "framing.home":
                pose_data = message.get("pose")
                if not isinstance(pose_data, dict):
                    return False
                self._pending_home = {"type": "framing.home", "pose": pose_data}
                return True
            item = {"type": kind}
            if len(self._pending_actions) >= MAX_PENDING_ACTIONS:
                self._pending_actions.popleft()
                self._overflow_warnings += 1
                if self._overflow_warnings <= 3 or (self._overflow_warnings % 25) == 0:
                    logger.warning("Framing action queue overflowed (%d); dropped oldest action.", MAX_PENDING_ACTIONS)
            self._pending_actions.append(item)
            return True

    def set_home_from_c4d_matrix(self, mg: Any, units_per_meter: float = 100.0) -> bool:
        """Resolve a C4D modeling axis / pivot matrix into an internal framing.home intent."""
        if mg is None:
            return False
        pose = c4d_matrix_to_pose(mg, units_per_meter=units_per_meter)
        h_pose = home_pose(pose.position, heading(pose))
        return self.enqueue_message({"type": "framing.home", "pose": serialize_pose(h_pose)})

    def start_recording_provenance(self) -> Dict[str, Any]:
        """Begin capturing accepted framing events and return initial v2 framing snapshot."""
        with self._lock:
            self._recording_events = []
            return {
                "initial": serialize_state(self._state),
                "events": self._recording_events,
            }

    def stop_recording_provenance(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            events = self._recording_events
            self._recording_events = None
            if events is None:
                return None
            return {
                "initial": serialize_state(self._state),
                "events": list(events),
            }

    def apply_to_c4d_matrix(
        self,
        raw_mg: Any,
        c4d_module: Any,
        *,
        units_per_meter: float = 100.0,
        sample_timestamp: Optional[float] = None,
    ) -> Any:
        """Drain pending framing intents and apply active framing to `raw_mg`."""
        if self.is_bypassable():
            return raw_mg

        raw_pose = c4d_matrix_to_pose(raw_mg, units_per_meter=units_per_meter)
        with self._lock:
            state = self._state
            if state.anchor is None:
                state = replace(state, anchor=raw_pose)

            drained_messages: List[Dict[str, Any]] = []
            if self._pending_home is not None:
                home_msg = self._pending_home
                self._pending_home = None
                p = home_msg["pose"]
                resolved = Pose(
                    tuple(float(v) for v in p["position"]),
                    tuple(tuple(float(v) for v in row) for row in p["rotation"]),
                )
                state = replace(state, home=resolved)
                drained_messages.append(home_msg)
            if self._pending_toggles:
                toggle_msg: Dict[str, Any] = {"type": "framing.set"}
                toggle_msg.update(self._pending_toggles)
                self._pending_toggles.clear()
                displayed = apply_framing(raw_pose, state)
                state = handle_message(state, toggle_msg, raw_pose, displayed)
                drained_messages.append(toggle_msg)

            while self._pending_actions:
                action = self._pending_actions.popleft()
                if action["type"] == "framing.home":
                    p = action["pose"]
                    resolved = Pose(
                        tuple(float(v) for v in p["position"]),
                        tuple(tuple(float(v) for v in row) for row in p["rotation"]),
                    )
                    state = replace(state, home=resolved)
                    drained_messages.append(action)
                else:
                    displayed = apply_framing(raw_pose, state)
                    state = handle_message(state, action, raw_pose, displayed)
                    drained_messages.append(action)

            if self._recording_events is not None and drained_messages:
                ts = 0.0 if sample_timestamp is None else float(sample_timestamp)
                self._recording_events.append({"timestamp": ts, "messages": drained_messages})

            self._state = state
            output_pose = apply_framing(raw_pose, state)
            self._last_raw_pose = raw_pose
            self._last_displayed_pose = output_pose

        if output_pose is raw_pose:
            return raw_mg
        return pose_to_c4d_matrix(output_pose, c4d_module, units_per_meter=units_per_meter)

    def ui_snapshot(self) -> Dict[str, Any]:
        """Return effective toggle & home state (including pending edits) for UI panels."""
        with self._lock:
            s = self._state
            pending = self._pending_toggles
            return {
                "horizon_lock": pending.get("horizon_lock", s.horizon_lock),
                "height_lock": pending.get("height_lock", s.height_lock),
                "tripod": pending.get("tripod", s.tripod),
                "has_home": bool(s.home is not None or self._pending_home is not None),
                "has_mapping": bool(s.source is not None),
                "pending_actions": len(self._pending_actions),
            }
