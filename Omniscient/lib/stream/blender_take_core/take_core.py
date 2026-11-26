# Vendored verbatim from omniscient-blender-private (4e14396d20681e3d9cd306effb083e364e74393b)
# Source: OmniscientImporter/stream/take_core.py
# Do not modify the math below this header.
"""DCC-independent take identifiers and lossless raw wire archive."""
import base64
import gc
import json
import math
import threading
import zlib

# 600 s * 120 Hz = 72,000 motion samples. 100,000 allows 39% headroom
# for rate jitter and lens events. Wire bytes allow ~932 bytes/sample at
# 72,000 samples; the decoded cap also allows derived poses and framing.
MAX_RAW_SAMPLES = 100_000
MAX_RAW_BYTES = 64 * 1024 * 1024
MAX_SAMPLE_BYTES = 16 * 1024
MAX_FRAMING_EVENTS = 100_000
MAX_FRAMING_BYTES = 8 * 1024 * 1024
MAX_ARCHIVE_BYTES = 128 * 1024 * 1024
MAX_COMPRESSED_BYTES = 128 * 1024 * 1024
MAX_ENCODED_BYTES = 176 * 1024 * 1024


def _json_bytes(value):
    return json.dumps(value, separators=(',', ':'), allow_nan=False).encode('utf8')


def _check_sample_bytes(samples):
    total = 0
    for sample in samples:
        if not isinstance(sample, dict) or not isinstance(sample.get('pose'), dict):
            raise ValueError('Malformed raw sample')
        size = len(_json_bytes(sample))
        if size > MAX_SAMPLE_BYTES:
            raise ValueError('Raw sample byte cap exceeded')
        total += size
        if total > MAX_RAW_BYTES:
            raise ValueError('Raw byte cap exceeded')


def next_take_index(indices, high_water=0):
    return max([high_water] + list(indices)) + 1


def take_plan(entries, high_water=0):
    """Never reuse an ordinal, and protect the pre-recording animation once."""
    entries = tuple(entries)
    return (not any(original for _, original in entries),
            next_take_index((index for index, _ in entries), high_water))


def action_name(camera_name, index):
    return '%s.Take.%03d' % (camera_name, index)


def _check_segments(segments):
    if not isinstance(segments, list) or not segments or len(segments) > MAX_RAW_SAMPLES:
        raise ValueError('Invalid recording segments')
    count = 0
    for segment in segments:
        archive = segment['archive']
        if 'segments' in archive or not isinstance(segment['settings'], dict):
            raise ValueError('Invalid nested recording segment')
        samples = archive['samples']
        count += len(samples)
        if count > MAX_RAW_SAMPLES:
            raise ValueError('Raw sample cap exceeded')
        _check_sample_bytes(samples)
        framing = archive.get('framing')
        if framing and (len(framing.get('events', ())) > MAX_FRAMING_EVENTS or len(_json_bytes(framing)) > MAX_FRAMING_BYTES):
            raise ValueError('Framing cap exceeded')
        start, end = segment['start'], segment['end']
        if not math.isfinite(start) or (end is not None and (not math.isfinite(end) or end < start)):
            raise ValueError('Invalid recording frame range')


def pack_raw(samples, framing=None, replay_issue="", segments=None):
    if len(samples) > MAX_RAW_SAMPLES:
        raise ValueError('Raw sample cap exceeded')
    _check_sample_bytes(samples)
    if framing and (len(framing.get('events', ())) > MAX_FRAMING_EVENTS or len(_json_bytes(framing)) > MAX_FRAMING_BYTES):
        raise ValueError('Framing cap exceeded')
    payload = json.dumps({'version': 2 if framing is not None else 1, 'source': 'cam_motion wire', **({'replay_issue': replay_issue} if replay_issue else {}), 'samples': samples, 'poses': [raw_pose(s) for s in samples], **({'framing': framing} if framing is not None else {})}, separators=(',', ':'), allow_nan=False)
    if segments is not None:
        _check_segments(segments)
        data = json.loads(payload)
        data['segments'] = segments
        payload = json.dumps(data, separators=(',', ':'), allow_nan=False)
    # Blender Text insertion of one multi-megabyte line is quadratic. Base64
    # whitespace is ignored by the decoder, preserving version-1 compatibility.
    encoded = payload.encode('utf8')
    if len(encoded) > MAX_ARCHIVE_BYTES:
        raise ValueError('Decoded archive byte cap exceeded')
    compressed = zlib.compress(encoded)
    if len(compressed) > MAX_COMPRESSED_BYTES:
        raise ValueError('Compressed archive byte cap exceeded')
    return base64.encodebytes(compressed).decode('ascii')


def unpack_archive(payload):
    # JSON contains no reference cycles. Avoid repeated full-heap GC scans
    # while allocating a long take; restore the caller's GC setting on failure.
    if len(payload) > MAX_ENCODED_BYTES:
        raise ValueError('Encoded archive byte limit exceeded')
    try:
        compressed = base64.b64decode(b''.join(payload.encode('ascii').split()) if isinstance(payload, str) else b''.join(payload.split()), validate=True)
        if len(compressed) > MAX_COMPRESSED_BYTES:
            raise ValueError('Compressed archive byte limit exceeded')
        decoder = zlib.decompressobj()
        decoded = decoder.decompress(compressed, MAX_ARCHIVE_BYTES + 1)
        if len(decoded) > MAX_ARCHIVE_BYTES or decoder.unconsumed_tail:
            raise ValueError('Decoded archive byte limit exceeded')
        if not decoder.eof or decoder.unused_data:
            raise ValueError('Corrupt or trailing raw archive')
        decoded = decoded.decode('utf8')
    except (zlib.error, UnicodeError) as error:
        raise ValueError('Corrupt raw archive') from error
    enabled = gc.isenabled()
    try:
        if enabled:
            gc.disable()
        result = json.loads(decoded, parse_constant=lambda value: (_ for _ in ()).throw(ValueError('Nonfinite raw archive')))
    finally:
        if enabled:
            gc.enable()
    if not isinstance(result, dict) or result.get('version') not in (1, 2):
        raise ValueError('Unsupported raw take version')
    samples = result.get('samples')
    if not isinstance(samples, list) or len(samples) > MAX_RAW_SAMPLES:
        raise ValueError('Raw sample cap or invalid samples')
    _check_sample_bytes(samples)
    framing = result.get('framing')
    if framing and (not isinstance(framing, dict) or len(framing.get('events', ())) > MAX_FRAMING_EVENTS or len(_json_bytes(framing)) > MAX_FRAMING_BYTES):
        raise ValueError('Framing cap or invalid framing')
    if 'segments' in result:
        _check_segments(result['segments'])
    return result


def unpack_raw(payload):
    return unpack_archive(payload)['samples']


# The receiver never calls bpy. Ownership transfers to the main thread at stop.
_lock = threading.Lock()
_samples = None
_framing = None
_replay_issue = ""
_origin = None
_origin_seen = False
_raw_status = ""
_raw_bytes = 0
_framing_bytes = 0
_warn = None


def start_raw(live=None, warn=None):
    global _samples, _framing, _replay_issue, _origin, _origin_seen, _raw_status, _raw_bytes, _framing_bytes, _warn
    with _lock:
        _samples = []
        _framing = None
        _replay_issue = ""
        _raw_status = ""
        _raw_bytes = _framing_bytes = 0
        _warn = warn
        live = live or {}
        _origin = live.get("last_origin_id")
        _origin_seen = _origin is not None and live.get("ar_base_quat") is not None
        if live.get("navigation_mode", "free") not in (None, "free"):
            _replay_issue = "Walk navigation used"


def capture_raw(message, received):
    global _origin, _origin_seen, _replay_issue, _raw_bytes
    if _samples is None:
        return
    with _lock:
        if _samples is not None and not _raw_status:
            try:
                if not isinstance(message, dict):
                    _replay_issue = _replay_issue or "Malformed raw packet rejected"
                    return
                for key, length in (('position', 3), ('rotation', 4), ('translationTotal', 3), ('deltaTranslation', 3)):
                    if key in message and (not isinstance(message[key], (list, tuple)) or len(message[key]) != length or not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in message[key])):
                        _replay_issue = _replay_issue or "Malformed raw packet rejected"
                        return
                for key in ('viewMatrix', 'initialViewMatrix'):
                    if key in message:
                        view = message[key]
                        if not isinstance(view, dict) or any(not isinstance(view.get('col%d' % i), (list, tuple)) or len(view['col%d' % i]) != 4 or not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in view['col%d' % i]) for i in range(4)):
                            _replay_issue = _replay_issue or "Malformed raw matrix rejected"
                            return
                sample = {'received': received() if callable(received) else received, 'pose': message}
                # Validate every nested wire field and detach receiver-owned data.
                encoded = _json_bytes(sample)
                if len(encoded) > MAX_SAMPLE_BYTES:
                    _stop_capture('Raw sample byte cap reached')
                    return
                sample = json.loads(encoded)
            except (TypeError, ValueError, OverflowError, RecursionError):
                _replay_issue = _replay_issue or "Nonfinite or malformed raw packet rejected"
                return
            if message.get('type', 'cam_motion') == 'cam_motion':
                origin = message.get('originId')
                if _origin_seen and origin != _origin:
                    _replay_issue = _replay_issue or 'Origin changed during take'
                _origin, _origin_seen = origin, True
            if len(_samples) >= MAX_RAW_SAMPLES:
                _stop_capture('Raw sample cap reached')
                return
            if _raw_bytes + len(encoded) > MAX_RAW_BYTES:
                _stop_capture('Raw byte cap reached')
                return
            _raw_bytes += len(encoded)
            _samples.append(sample)


def stop_raw():
    global _samples
    with _lock:
        result, _samples = _samples, None
    return result or []


def recording_raw():
    return _samples is not None


def _raw_pose(sample):
    """Expose ARKit world pose (wxyz), without Blender axes/filtering.

    Original wire matrices remain authoritative. This conversion runs at stop.
    """
    wire = sample['pose']
    position = wire.get('position')
    quaternion = wire.get('rotation')
    view = wire.get('viewMatrix')
    if isinstance(view, dict) and all('col%d' % i in view for i in range(4)):
        # Inverse of rigid world->view: transpose rotation and -R^T translation.
        r = [[float(view['col%d' % row][col]) for col in range(3)] for row in range(3)]
        t = view['col3']
        position = [-sum(r[i][j] * t[j] for j in range(3)) for i in range(3)]
        trace = sum(r[i][i] for i in range(3))
        if trace > 0:
            scale = math.sqrt(trace + 1) * 2
            quaternion = [scale / 4, (r[2][1] - r[1][2]) / scale, (r[0][2] - r[2][0]) / scale, (r[1][0] - r[0][1]) / scale]
        else:
            i = max(range(3), key=lambda axis: r[axis][axis])
            j, k = (i + 1) % 3, (i + 2) % 3
            scale = math.sqrt(max(0, 1 + r[i][i] - r[j][j] - r[k][k])) * 2
            quaternion = [0.0] * 4
            quaternion[0] = (r[k][j] - r[j][k]) / scale
            quaternion[i + 1] = scale / 4
            quaternion[j + 1] = (r[j][i] + r[i][j]) / scale
            quaternion[k + 1] = (r[k][i] + r[i][k]) / scale
    return {'timestamp': wire.get('ts', sample['received']), 'position': position,
            'quaternion_wxyz': quaternion, 'lens': wire.get('lens', wire.get('focalLength', wire.get('mm')))}


def raw_pose(sample):
    try:
        return _raw_pose(sample)
    except (KeyError, IndexError, TypeError, ValueError, ZeroDivisionError, OverflowError):
        # Invalid live input must not prevent preserving the original wire data.
        return {'timestamp': sample['received'], 'position': None,
                'quaternion_wxyz': None, 'lens': None, 'decode_error': True}


def capture_framing(timestamp, state, messages):
    """Tick-owned accepted-sample events; receiver coalescing cannot retime them."""
    global _framing, _framing_bytes
    if _samples is None:
        return
    from dataclasses import asdict
    with _lock:
        if _samples is None or _raw_status:
            return
        if _framing is None:
            _framing = {'initial': asdict(state), 'events': []}
            try:
                _framing_bytes = len(_json_bytes(_framing))
            except (TypeError, ValueError, OverflowError, RecursionError):
                _stop_capture('Malformed framing state')
                return
            if _framing_bytes > MAX_FRAMING_BYTES:
                _stop_capture('Framing history byte cap reached')
                return
        if messages:
            event = {'timestamp': timestamp, 'messages': messages}
            try:
                encoded = _json_bytes(event)
            except (TypeError, ValueError, OverflowError, RecursionError):
                _stop_capture('Malformed framing event')
                return
            if len(_framing['events']) >= MAX_FRAMING_EVENTS or _framing_bytes + len(encoded) + 1 > MAX_FRAMING_BYTES:
                _stop_capture('Framing history cap reached')
                return
            _framing_bytes += len(encoded) + 1
            _framing['events'].append(json.loads(encoded))


def take_framing():
    global _framing
    with _lock:
        result, _framing = _framing, None
    return result


def mark_unreplayable(reason):
    global _replay_issue
    if _samples is None:
        return
    with _lock:
        if _samples is not None:
            _replay_issue = _replay_issue or reason


def raw_replay_issue():
    with _lock:
        return _replay_issue


def _stop_capture(reason):
    """Caller holds _lock; keep _samples present until Stop for operator guards."""
    global _raw_status
    if not _raw_status:
        _raw_status = 'Raw unavailable: ' + reason
        if _warn:
            _warn(_raw_status + '; keyed take continues')


def raw_status():
    with _lock:
        return _raw_status
