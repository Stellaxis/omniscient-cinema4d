# Vendored verbatim from omniscient-blender-private (4e14396d20681e3d9cd306effb083e364e74393b)
# Source: OmniscientImporter/stream/take_framing.py
# Do not modify the math below this header.
"""DCC-independent framing replay at accepted raw sample timestamps."""
from dataclasses import replace
from .framing import Pose, FramingState, apply_framing, handle_message


def _pose(value):
    return Pose(tuple(value['position']), tuple(tuple(row) for row in value['rotation']))


def replay_framing(times, positions, quaternions, archive):
    """Engage snapshots use the smoothed replay pose, never the live snapshot.

    Version-1 archives have no framing provenance and retain their old output.
    Events are stamped at the live accepted packet, including coalesced packets.
    """
    provenance = archive.get('framing')
    if not provenance:
        return positions, quaternions
    initial = dict(provenance['initial'])
    for key in ('anchor', 'home', 'source', 'target'):
        if initial.get(key) is not None:
            initial[key] = _pose(initial[key])
    state = FramingState(**initial)
    if not provenance['events'] and not (state.horizon_lock or state.height_lock or state.tripod or state.source):
        return positions, quaternions
    events = iter(provenance['events'])
    event = next(events, None)
    result_p, result_q = [], []
    for index, (t, p, q) in enumerate(zip(times, positions, quaternions)):
        w,x,y,z = q
        pose = Pose(tuple(p), ((1-2*(y*y+z*z), 2*(x*y-z*w), 2*(x*z+y*w)),
                               (2*(x*y+z*w), 1-2*(x*x+z*z), 2*(y*z-x*w)),
                               (2*(x*z-y*w), 2*(y*z+x*w), 1-2*(x*x+y*y))))
        if index == 0:
            mapped = apply_framing(pose, replace(state, height_lock=False, tripod=False))
            state = replace(state, height=mapped.position[2] if state.height_lock else state.height,
                            tripod_position=mapped.position if state.tripod else state.tripod_position)
        while event is not None and event['timestamp'] <= t:
            for message in event['messages']:
                if message['type'] == 'framing.home':
                    state = replace(state, home=_pose(message['pose']))
                else:
                    # Snapshot current smoothed pose through the prior mapping.
                    state = handle_message(state, message, pose, apply_framing(pose, state))
            event = next(events, None)
        output = apply_framing(pose, state)
        result_p.append(list(output.position))
        rotation = list(q) if output is pose else _quaternion(output.rotation)
        if result_q and sum(a*b for a,b in zip(rotation, result_q[-1])) < 0:
            rotation = [-v for v in rotation]
        result_q.append(rotation)
    return result_p, result_q


def _quaternion(r):
    """Orthonormal row-major matrix to wxyz; no Blender dependency."""
    import math
    trace = sum(r[i][i] for i in range(3))
    if trace > 0:
        scale = math.sqrt(trace + 1) * 2
        return [scale/4, (r[2][1]-r[1][2])/scale,
                (r[0][2]-r[2][0])/scale, (r[1][0]-r[0][1])/scale]
    i = max(range(3), key=lambda axis: r[axis][axis])
    j, k = (i+1)%3, (i+2)%3
    scale = math.sqrt(max(0, 1+r[i][i]-r[j][j]-r[k][k]))*2
    q = [0.0]*4
    q[0] = (r[k][j]-r[j][k])/scale
    q[i+1] = scale/4
    q[j+1] = (r[j][i]+r[i][j])/scale
    q[k+1] = (r[k][i]+r[i][k])/scale
    return q
