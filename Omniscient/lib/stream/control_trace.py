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


def matrix_matches(rendered, applied, *, rel_tol=1e-6, abs_tol=1e-5):
    """Compare rendered and applied 4x4 matrices within FP32/inversion tolerance.

    C4D's draw-time ``BaseDraw::GetViewMatrix`` and apply-time ``~camera.GetMg()``
    can differ by 1-2 FP32 ULPs depending on CPU/GPU inversion order; matching
    Maya's ``1e-5`` tolerance prevents false tag rejections while still strictly
    rejecting distinct poses.
    """
    try:
        if len(rendered) != 16 or len(applied) != 16:
            return False
        rendered, applied = tuple(map(float, rendered)), tuple(map(float, applied))
        if not all(math.isfinite(v) for v in rendered + applied):
            return False
        return all(
            math.isclose(r, a, rel_tol=rel_tol, abs_tol=abs_tol)
            for r, a in zip(rendered, applied)
        )
    except (TypeError, ValueError, OverflowError):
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
