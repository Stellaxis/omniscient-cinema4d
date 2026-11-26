# Vendored verbatim from omniscient-blender-private (4e14396d20681e3d9cd306effb083e364e74393b)
# Source: OmniscientImporter/stream/take_resmooth_core.py
# Do not modify the math below this header.
"""Offline, DCC-independent motion processing. Times are seconds; quaternions wxyz.

Three centered time-domain box passes approximate a Gaussian. Integrating a
piecewise-linear signal handles irregular samples without density weighting.
Odd position reflection preserves endpoint values and constant velocity.
Quaternion means use even reflection (positive weights), with pinned endpoints.
No causal filtering or Euler angles are used.
"""
import bisect
import math


def kernel_radius(amount):
    amount = float(amount)
    if not math.isfinite(amount) or not 0 <= amount <= 1:
        raise ValueError('Smoothing must be between 0 and 1')
    return 0.25 * amount ** 1.8


def _box(times, values, radius):
    """Centered mean: odd-reflected position, even-reflected quaternion."""
    n, width = len(times), len(values[0])
    duration = times[-1] - times[0]
    radius = min(radius, duration)
    prefix = [[0.0] * width]
    for i in range(1, n):
        dt = times[i] - times[i - 1]
        prefix.append([prefix[-1][j] + dt * (values[i - 1][j] + values[i][j]) * 0.5 for j in range(width)])

    def integral(t):
        if t < times[0]:
            reflected = integral(2 * times[0] - t)
            return [reflected[j] - 2 * (times[0] - t) * values[0][j] if j < 3 else -reflected[j] for j in range(width)]
        if t > times[-1]:
            reflected = integral(2 * times[-1] - t)
            return [reflected[j] + 2 * (t - times[-1]) * values[-1][j] if j < 3 else 2 * prefix[-1][j] - reflected[j] for j in range(width)]
        i = min(n - 2, max(0, bisect.bisect_right(times, t) - 1))
        dt = t - times[i]
        fraction = dt / (times[i + 1] - times[i])
        return [prefix[i][j] + dt * (values[i][j] + 0.5 * fraction * (values[i + 1][j] - values[i][j])) for j in range(width)]

    result = []
    for t in times:
        lo, hi = integral(t - radius), integral(t + radius)
        result.append([(hi[j] - lo[j]) / (2 * radius) for j in range(width)])
    result[0], result[-1] = list(values[0]), list(values[-1])
    return result


def _unit(q):
    norm = math.sqrt(sum(x * x for x in q))
    if not math.isfinite(norm) or norm < 1e-12:
        raise ValueError('Invalid quaternion')
    return [x / norm for x in q]


def smooth_motion(times, positions, quaternions, amount):
    """Return new arrays, preserving the exact input numbers when amount is zero.

    Rotations use a sign-continuous normalized chordal quaternion mean (never
    Euler channels). Near a degenerate antipodal mean retain the source rotation.
    Endpoint rotations are pinned. Very fast multiple turns inside a window can
    be ambiguous; the local mean does not preserve spin count.
    """
    radius = kernel_radius(amount)
    if len(times) != len(positions) or len(times) != len(quaternions):
        raise ValueError('Motion arrays must have equal lengths')
    if any(not math.isfinite(t) for t in times) or any(b <= a for a, b in zip(times, times[1:])):
        raise ValueError('Sample times must be finite and strictly increasing')
    if any(len(p) != 3 or not all(math.isfinite(x) for x in p) for p in positions):
        raise ValueError('Invalid position')
    if any(len(q) != 4 or not all(math.isfinite(x) for x in q) or sum(x*x for x in q) < 1e-24 for q in quaternions):
        raise ValueError('Invalid quaternion')
    if radius == 0 or len(times) < 2:
        return [list(p) for p in positions], [list(q) for q in quaternions]
    # Work relative to zero: phone timestamps are Unix epoch seconds. This
    # prevents small windows from losing precision when added to large epochs.
    origin_time = times[0]
    times = [t - origin_time for t in times]
    continuous = []
    for q in quaternions:
        q = _unit(q)
        if continuous and sum(a*b for a, b in zip(q, continuous[-1])) < 0:
            q = [-x for x in q]
        continuous.append(q)
    values = [list(p) + q for p, q in zip(positions, continuous)]
    for _ in range(3):
        values = _box(times, values, radius)
        for i, row in enumerate(values):
            row[3:] = _unit(row[3:]) if sum(x*x for x in row[3:]) > 1e-16 else continuous[i]
    rotations = []
    for row in values:
        q = row[3:]
        if rotations and sum(a*b for a, b in zip(q, rotations[-1])) < 0:
            q = [-x for x in q]
        rotations.append(q)
    return [row[:3] for row in values], rotations


def focal_curve(raw, mode='RECORDED', constant=50.0, scale=1.0, offset=0.0):
    if mode not in ('RECORDED', 'CONSTANT', 'ADJUST'):
        raise ValueError('Unknown focal mode')
    result = [constant if mode == 'CONSTANT' else x * scale + offset if mode == 'ADJUST' else x for x in raw]
    if any(not math.isfinite(x) or x <= 0 for x in result):
        raise ValueError('Focal lengths must be finite and positive')
    return result


def qmul(a, b):
    w,x,y,z = a
    v,i,j,k = b
    return [w*v-x*i-y*j-z*k, w*i+x*v+y*k-z*j,
            w*j-x*k+y*v+z*i, w*k+x*j-y*i+z*v]


def qrotate(q, p):
    return qmul(qmul(q, [0] + list(p)), [q[0], -q[1], -q[2], -q[3]])[1:]


def archive_motion(archive, settings):
    """Decode fixed-origin free AR motion into the recorded Blender world basis.

    Position uses the transmitted scaled translationTotal/deltaTranslation, not
    the unscaled AR world translation, when available. This reproduces raw AR
    motion relative to the recording snapshot, bypassing live stabilization.
    Native navigation and origin changes require a richer replay archive.
    """
    issue = archive.get("replay_issue")
    if issue:
        raise ValueError("Not re-smoothable: " + issue)
    live = settings.get('live', {})
    if live.get('navigation_mode', 'free') not in (None, 'free'):
        raise ValueError('Re-smoothing requires a fixed-origin Free navigation take')
    samples, poses = archive['samples'], archive['poses']
    if len(samples) != len(poses):
        raise ValueError('Raw archive pose count mismatch')
    matrix = settings['matrix_world']
    position = list(live.get('framing_raw_position') or [matrix[i][3] for i in range(3)])
    base_yaw = float(live.get('ar_base_yaw') or 0)
    # A fresh AR session bases yaw on the scene camera. Existing sessions retain
    # their captured yaw. The bpy adapter supplies the camera yaw for fresh ones.
    if live.get('ar_base_quat') is None:
        base_yaw = float(settings.get('camera_yaw', 0))
    initial_yaw = settings.get('initial_yaw', live.get('cached_initial_yaw'))
    joystick = live.get('joystick_offset_quat') or [1,0,0,0]
    joystick = _unit(joystick)
    joystick_yaw = 2 * math.atan2(joystick[3], joystick[0])
    translation_yaw = base_yaw + joystick_yaw + float(live.get('ar_translation_yaw_offset') or 0)
    c,s = math.cos(translation_yaw),math.sin(translation_yaw)
    previous_total = live.get('last_translation_total')
    source_position = None
    origin = live.get('last_origin_id')
    seen_origin = False
    last_seq = None
    lens = float(settings.get('lens', 50))
    times, positions, quaternions, lenses = [], [], [], []
    # Basis conversion B * Q * B^-1 * camera offset; offset is X(+pi/2).
    half = math.sqrt(.5)
    basis = [half,half,0,0]
    orientation_offset = None
    for sample, pose in zip(samples, poses):
        wire = sample['pose']
        kind = wire.get('type', 'cam_motion')
        if kind == 'focal_length':
            lens = float(wire.get('mm', lens))
            continue
        if kind != 'cam_motion':
            continue
        seq = wire.get('motionSeqEnd', wire.get('motionSeq'))
        if seq is not None and last_seq is not None and seq <= last_seq:
            continue
        if seq is not None:
            last_seq = seq
        if not pose.get('position') or not pose.get('quaternion_wxyz'):
            raise ValueError('Raw motion contains an undecodable pose')
        if (seen_origin or live.get('ar_base_quat') is not None) and origin is not None and wire.get('originId') != origin:
            raise ValueError('Origin changes need navigation replay; raw was kept')
        origin, seen_origin = wire.get('originId'), True
        t = float(pose['timestamp'])
        if times and t <= times[-1]:
            raise ValueError('Raw motion timestamps must increase after sequence filtering')
        total = wire.get('translationTotal')
        delta = wire.get('deltaTranslation')
        if total is not None:
            delta = [float(a) - float(b) for a,b in zip(total, previous_total or [0,0,0])]
            previous_total = list(total)
        elif delta is None:
            # Legacy position-only archives: displacement from first AR pose.
            current = pose['position']
            delta = [a-b for a,b in zip(current,source_position or current)]
            source_position = list(current)
        else:
            previous_total = None
        x,y,z = float(delta[0]),-float(delta[2]),float(delta[1])
        position = [position[0]+c*x-s*y, position[1]+s*x+c*y, position[2]+z]
        # Camera offset equals B, so B*Q*B^-1*offset simplifies to B*Q.
        converted = qmul(basis, _unit(pose['quaternion_wxyz']))
        if orientation_offset is None:
            if initial_yaw is None:
                forward = qrotate(converted, [0,0,-1])
                initial_yaw = math.atan2(-forward[0], forward[1]) if math.hypot(forward[0],forward[1]) > 1e-8 else 2 * math.atan2(converted[3], converted[0])
            offset = base_yaw - float(initial_yaw)
            orientation_offset = qmul(joystick, [math.cos(offset/2),0,0,math.sin(offset/2)])
        quaternion = qmul(orientation_offset, converted)
        if pose.get('lens') is not None:
            lens = float(pose['lens'])
        times.append(t)
        positions.append(list(position))
        quaternions.append(quaternion)
        lenses.append(lens)
    if not times:
        raise ValueError('Take has no usable raw motion')
    return times, positions, quaternions, lenses


def archive_focal(archive, settings):
    """Independent lens event times, relative to first received motion (seconds)."""
    samples = archive['samples']
    first = next(s['received'] for s in samples if s['pose'].get('type', 'cam_motion') == 'cam_motion')
    values = {0.0: float(settings.get('lens', 50))}
    for sample, pose in zip(samples, archive['poses']):
        if pose.get('lens') is not None:
            values[max(0.0, float(sample['received']) - first)] = float(pose['lens'])
    times = sorted(values)
    return times, [values[t] for t in times]


# Blender bundles NumPy. Retain the scalar implementation for other DCC ports.
_smooth_motion_python = smooth_motion


def _box_numpy(np, times, values, radius):
    radius = min(radius, times[-1] - times[0])
    prefix = np.vstack((np.zeros((1, 7)), np.cumsum(
        np.diff(times)[:, None] * (values[:-1] + values[1:]) * .5, axis=0)))

    def integral(query):
        low, high = query < times[0], query > times[-1]
        reflected = np.where(low, 2*times[0]-query,
                             np.where(high, 2*times[-1]-query, query))
        indices = np.clip(np.searchsorted(times, reflected, side='right')-1, 0, len(times)-2)
        dt = (reflected-times[indices])[:, None]
        fraction = dt / (times[indices+1]-times[indices])[:, None]
        result = prefix[indices] + dt * (values[indices] + .5*fraction*(values[indices+1]-values[indices]))
        result[low, :3] -= 2*(times[0]-query[low])[:, None]*values[0, :3]
        result[low, 3:] *= -1
        result[high, :3] += 2*(query[high]-times[-1])[:, None]*values[-1, :3]
        result[high, 3:] = 2*prefix[-1, 3:]-result[high, 3:]
        return result

    result = (integral(times+radius)-integral(times-radius))/(2*radius)
    result[0], result[-1] = values[0], values[-1]
    return result


def _continuous_signs(np, rotations):
    dots = np.sum(rotations[:-1]*rotations[1:], axis=1)
    signs = np.r_[1., np.where(dots < 0, -1., 1.)]
    # Exactly orthogonal neighbors reset the scalar algorithm's sign choice.
    boundaries = [0] + (np.flatnonzero(dots == 0)+1).tolist() + [len(signs)]
    for start, end in zip(boundaries, boundaries[1:]):
        signs[start] = 1
        signs[start:end] = np.cumprod(signs[start:end])
    return signs


def smooth_motion(times, positions, quaternions, amount):
    """Vectorized centered integration; same scalar kernel and endpoint policy."""
    try:
        import numpy as np
    except ImportError:
        return _smooth_motion_python(times, positions, quaternions, amount)
    radius = kernel_radius(amount)
    if len(times) != len(positions) or len(times) != len(quaternions):
        raise ValueError('Motion arrays must have equal lengths')
    if len(times) == 0:
        return [], []
    t, p, q = (np.asarray(value, dtype=np.float64) for value in (times, positions, quaternions))
    if not np.isfinite(t).all() or (np.diff(t) <= 0).any():
        raise ValueError('Sample times must be finite and strictly increasing')
    if p.shape != (len(t), 3) or not np.isfinite(p).all():
        raise ValueError('Invalid position')
    if q.shape != (len(t), 4) or not np.isfinite(q).all() or (np.sum(q*q, axis=1) < 1e-24).any():
        raise ValueError('Invalid quaternion')
    if radius == 0 or len(t) < 2:
        return [list(v) for v in positions], [list(v) for v in quaternions]
    t = t-t[0]
    q = q/np.sqrt(np.sum(q*q, axis=1))[:, None]
    continuous = q*_continuous_signs(np, q)[:, None]
    values = np.column_stack((p, continuous))
    for _ in range(3):
        values = _box_numpy(np, t, values, radius)
        norm2 = np.sum(values[:, 3:]**2, axis=1)
        valid = norm2 > 1e-16
        values[valid, 3:] /= np.sqrt(norm2[valid])[:, None]
        values[~valid, 3:] = continuous[~valid]
    values[:, 3:] *= _continuous_signs(np, values[:, 3:])[:, None]
    return values[:, :3].tolist(), values[:, 3:].tolist()


_archive_motion_python = archive_motion


def archive_motion(archive, settings):
    """Bulk fixed-origin translationTotal path; legacy/mixed packets use scalar replay."""
    try:
        import numpy as np
    except ImportError:
        return _archive_motion_python(archive, settings)
    issue = archive.get("replay_issue")
    if issue:
        raise ValueError("Not re-smoothable: " + issue)
    live = settings.get('live', {})
    samples, poses = archive['samples'], archive['poses']
    if len(samples) != len(poses):
        raise ValueError('Raw archive pose count mismatch')
    if live.get('navigation_mode', 'free') not in (None, 'free'):
        raise ValueError('Re-smoothing requires a fixed-origin Free navigation take')
    if not samples or any(s['pose'].get('type', 'cam_motion') != 'cam_motion'
                          or s['pose'].get('translationTotal') is None for s in samples):
        return _archive_motion_python(archive, settings)
    selected, last_seq = [], None
    origin = live.get('last_origin_id')
    seen_origin = False
    for i, sample in enumerate(samples):
        wire = sample['pose']
        seq = wire.get('motionSeqEnd', wire.get('motionSeq'))
        if seq is not None and last_seq is not None and seq <= last_seq:
            continue
        if seq is not None:
            last_seq = seq
        if (seen_origin or live.get('ar_base_quat') is not None) and origin is not None and wire.get('originId') != origin:
            raise ValueError('Origin changes need navigation replay; raw was kept')
        origin, seen_origin = wire.get('originId'), True
        if not poses[i].get('position') or not poses[i].get('quaternion_wxyz'):
            raise ValueError('Raw motion contains an undecodable pose')
        selected.append(i)
    times = [float(poses[i]['timestamp']) for i in selected]
    if any(b <= a for a,b in zip(times,times[1:])):
        raise ValueError('Raw motion timestamps must increase after sequence filtering')
    totals = np.asarray([samples[i]['pose']['translationTotal'] for i in selected], dtype=np.float64)
    delta = np.diff(totals, axis=0, prepend=[live.get('last_translation_total') or [0,0,0]])
    base_yaw = float(live.get('ar_base_yaw') or 0) if live.get('ar_base_quat') is not None else float(settings.get('camera_yaw', 0))
    joystick = _unit(live.get('joystick_offset_quat') or [1,0,0,0])
    angle = base_yaw + 2*math.atan2(joystick[3],joystick[0]) + float(live.get('ar_translation_yaw_offset') or 0)
    c,s = math.cos(angle),math.sin(angle)
    steps = np.column_stack((c*delta[:,0]+s*delta[:,2], s*delta[:,0]-c*delta[:,2], delta[:,1]))
    initial_position = live.get('framing_raw_position') or [settings['matrix_world'][i][3] for i in range(3)]
    # Include the starting position in cumsum to retain scalar addition order.
    positions = np.cumsum(np.vstack((initial_position,steps)),axis=0)[1:]
    rotations = np.asarray([poses[i]['quaternion_wxyz'] for i in selected],dtype=np.float64)
    norms = np.sqrt(np.sum(rotations*rotations,axis=1))
    if not np.isfinite(norms).all() or (norms < 1e-12).any():
        raise ValueError('Invalid quaternion')
    rotations /= norms[:,None]
    w,x,y,z = rotations.T
    h = math.sqrt(.5)
    converted = np.column_stack((h*w-h*x,h*x+h*w,h*y-h*z,h*z+h*y))
    initial_yaw = settings.get('initial_yaw', live.get('cached_initial_yaw'))
    if initial_yaw is None:
        forward = qrotate(converted[0].tolist(), [0,0,-1])
        initial_yaw = math.atan2(-forward[0],forward[1]) if math.hypot(forward[0],forward[1]) > 1e-8 else 2*math.atan2(converted[0,3],converted[0,0])
    offset = base_yaw-float(initial_yaw)
    a,b,c,d = qmul(joystick,[math.cos(offset/2),0,0,math.sin(offset/2)])
    w,x,y,z = converted.T
    quaternions = np.column_stack((a*w-b*x-c*y-d*z,a*x+b*w+c*z-d*y,a*y-b*z+c*w+d*x,a*z+b*y-c*x+d*w))
    lens = float(settings.get('lens',50)); lenses=[]
    for i in selected:
        if poses[i].get('lens') is not None:
            lens = float(poses[i]['lens'])
        lenses.append(lens)
    return times,positions.tolist(),quaternions.tolist(),lenses
