"""Exact checkpoints and rendered-pose matching for opt-in latency telemetry."""
from collections import OrderedDict
import math
import struct
import threading


class ControlEventIds:
    """Pending barriers plus a bounded window of completed sender events.

    Pending work is bounded by the action queue and must stay deduplicated until
    it drains. Discarded work is forgotten so a retry can repair a lost barrier.
    Continuous camera samples never enter this ledger.
    """

    def __init__(self, limit=1024):
        self.limit = limit
        self.pending = set()
        self.completed = OrderedDict()
        self.partial = OrderedDict()
        self._lock = threading.RLock()

    def contains(self, event):
        with self._lock:
            return event in self.pending or event in self.completed or event in self.partial

    def retain_partial(self, event):
        """Quarantine uncertain effects separately; replay could repeat track edits."""
        with self._lock:
            self.pending.discard(event)
            self.partial[event] = None
            self.partial.move_to_end(event)
            while len(self.partial) > self.limit:
                self.partial.popitem(last=False)

    def admit(self, event):
        with self._lock:
            self.pending.add(event)

    def add(self, event):
        with self._lock:
            self.pending.discard(event)
            self.completed[event] = None
            self.completed.move_to_end(event)
            while len(self.completed) > self.limit:
                self.completed.popitem(last=False)

    def discard(self, event):
        with self._lock:
            self.pending.discard(event)


def positive_uint64(value):
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return 0
    try:
        number = int(value)
    except (ValueError, TypeError):
        return 0
    return number if 0 < number < 1 << 64 else 0


def matrix_matches(rendered, applied):
    """Compare exact FP64 or the applied matrix's canonical FP32 values."""
    try:
        if len(rendered) != 16 or len(applied) != 16:
            return False
        rendered, applied = tuple(map(float, rendered)), tuple(map(float, applied))
        if not all(math.isfinite(v) for v in rendered + applied):
            return False
        fp32 = struct.unpack('16f', struct.pack('16f', *applied))
        return all(math.isfinite(v) for v in fp32) and rendered in (applied, fp32)
    except (TypeError, ValueError, OverflowError, struct.error):
        return False


def pose_matches(rendered, applied, applied_ns):
    # Never treat fallback identity matrices as observed camera identity.
    if not rendered or not applied:
        return False
    identity = applied.get('identity')
    return (isinstance(identity, (list, tuple)) and len(identity) == 3
            and all(positive_uint64(v) for v in identity)
            and tuple(rendered.get('identity', ())) == tuple(identity)
            and rendered.get('mode') == applied.get('mode')
            and positive_uint64(rendered.get('renderEpochNs')) >= applied_ns > 0
            and matrix_matches(rendered.get('cameraMatrix'), applied.get('cameraMatrix'))
            and matrix_matches(rendered.get('viewMatrix'), applied.get('viewMatrix')))


def pose_mismatch_reason(rendered, applied, applied_ns):
    """Explain the unchanged exact pose predicate (telemetry only)."""
    if not rendered:
        return 'no_rendered_pose'
    if not applied:
        return 'no_applied_pose'
    identity = applied.get('identity')
    if (not isinstance(identity, (list, tuple)) or len(identity) != 3
            or not all(positive_uint64(v) for v in identity)
            or tuple(rendered.get('identity', ())) != tuple(identity)):
        return 'identity_mismatch'
    if rendered.get('mode') != applied.get('mode'):
        return 'mode_mismatch'
    if not positive_uint64(rendered.get('renderEpochNs')) >= applied_ns > 0:
        return 'render_before_apply'
    if not matrix_matches(rendered.get('cameraMatrix'), applied.get('cameraMatrix')):
        return 'camera_matrix_mismatch'
    if not matrix_matches(rendered.get('viewMatrix'), applied.get('viewMatrix')):
        return 'view_matrix_mismatch'
    return None


def matrix_max_ulp(rendered, applied):
    """Maximum FP64 ULP distance; null when either matrix is unavailable."""
    def ordered(value):
        value = float(value)
        if not math.isfinite(value):
            raise ValueError('nonfinite matrix')
        bits = struct.unpack('>Q', struct.pack('>d', value))[0]
        # Make +/-0 equal and preserve numeric ordering across the sign bit.
        return (1 << 63) - (bits & ((1 << 63) - 1)) if bits >> 63 else (1 << 63) + bits
    try:
        if len(rendered) != 16 or len(applied) != 16:
            return None
        return max(abs(ordered(a) - ordered(b)) for a, b in zip(rendered, applied))
    except (TypeError, ValueError, OverflowError, struct.error):
        return None
