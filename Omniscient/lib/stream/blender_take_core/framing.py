# Vendored verbatim from omniscient-blender-private (4e14396d20681e3d9cd306effb083e364e74393b)
# Source: OmniscientImporter/stream/framing.py
# Do not modify the math below this header.
"""DCC-independent framing. Pose rotation is a row-major camera basis (+Y up, -Z view).

At a vertical view, heading is taken from camera right. This deterministic pole
convention removes roll without an Euler decomposition or a previous-frame delay.
All state transitions are explicit; apply_framing never changes its inputs.
"""
import math
from dataclasses import dataclass, replace


@dataclass(frozen=True)
class Pose:
    position: tuple
    rotation: tuple


@dataclass(frozen=True)
class FramingState:
    horizon_lock: bool = False
    height_lock: bool = False
    tripod: bool = False
    height: float = 0.0
    tripod_position: tuple = (0.0, 0.0, 0.0)
    anchor: object = None
    home: object = None
    source: object = None
    target: object = None


def heading(pose):
    r = pose.rotation
    # Forward is local -Z; horizontal heading uses +Y as zero.
    x, y = -r[0][2], -r[1][2]
    if math.hypot(x, y) > 1e-10:
        return math.atan2(-x, y)
    return math.atan2(r[1][0], r[0][0])


def rotate_z(pose, angle, position=None):
    c, s = math.cos(angle), math.sin(angle)
    r = pose.rotation
    return Pose(pose.position if position is None else position, (
        tuple(c * r[0][i] - s * r[1][i] for i in range(3)),
        tuple(s * r[0][i] + c * r[1][i] for i in range(3)), r[2]))


def apply_framing(pose, state):
    """Apply mapping, then tripod/height and horizon constraints, in O(1)."""
    if state.source is not None:
        angle = heading(state.target) - heading(state.source)
        c, s = math.cos(angle), math.sin(angle)
        d = tuple(pose.position[i] - state.source.position[i] for i in range(3))
        t = state.target.position
        pose = rotate_z(pose, angle, (t[0] + c*d[0] - s*d[1], t[1] + s*d[0] + c*d[1], t[2] + d[2]))
    if not (state.tripod or state.height_lock or state.horizon_lock):
        return pose
    p, r = pose.position, pose.rotation
    if state.tripod:
        p = state.tripod_position
    elif state.height_lock:
        p = (p[0], p[1], state.height)
    if state.tripod or state.horizon_lock:
        f = (-r[0][2], -r[1][2], -r[2][2])
        h = math.hypot(f[0], f[1])
        if h > 1e-10:
            right = (f[1]/h, -f[0]/h, 0.0)
        else:
            yaw = heading(pose)
            right = (math.cos(yaw), math.sin(yaw), 0.0)
        up = (right[1]*f[2], -right[0]*f[2], right[0]*f[1]-right[1]*f[0])
        r = tuple((right[i], up[i], -f[i]) for i in range(3))
    return Pose(p, r)


def set_controls(state, displayed, **fields):
    changes = {key: value for key, value in fields.items()
               if key in ('horizon_lock', 'height_lock', 'tripod') and isinstance(value, bool)}
    if changes.get('height_lock') and not state.height_lock:
        changes['height'] = displayed.position[2]
    if changes.get('tripod') and not state.tripod:
        changes['tripod_position'] = displayed.position
    return replace(state, **changes)


def home_pose(position, yaw):
    """A cursor anchor stores only world location and heading."""
    c, s = math.cos(yaw), math.sin(yaw)
    return Pose(tuple(position), ((c, 0., s), (s, 0., -c), (0., 1., 0.)))


def recenter(state, raw):
    target = state.home or state.anchor
    if target is None:
        return state
    # Pitch and roll remain gravity referenced: only heading and position map.
    return replace(state, source=raw, target=target,
                   height=target.position[2], tripod_position=target.position)


def handle_message(state, message, raw, displayed):
    kind = message.get('type')
    if kind == 'framing.set':
        return set_controls(state, displayed, **{k: v for k, v in message.items() if k != 'type'})
    if kind in ('framing.recenter', 'framing.go_home'):
        if kind == 'framing.go_home' and state.home is None:
            return state
        return recenter(state, raw)
    return state
