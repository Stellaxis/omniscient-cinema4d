"""Frozen Blender connection_retry.py policy, adapted to explicit C4D identity."""
from dataclasses import dataclass
import math
from typing import Optional, Tuple

MAX_AUTOMATIC_RETRIES = 3
PEER_ACTIVITY_MAX_AGE_S = 6.0


@dataclass
class ConnectionRetry:
    identity: Optional[Tuple[str, str]] = None
    failures: int = 0
    failed_at_mono: float = 0.0
    next_attempt_mono: float = 0.0
    saw_not_ready: bool = False
    waiting_reason: str = ""

    def reset(self):
        self.identity = None
        self.failures = 0
        self.failed_at_mono = self.next_attempt_mono = 0.0
        self.saw_not_ready = False
        self.waiting_reason = ""

    def record_failure(self, identity, *, now):
        if identity != self.identity:
            self.reset()
        self.identity = identity
        self.failures += 1
        self.failed_at_mono = now
        self.next_attempt_mono = now + min(30.0, 2.0 ** min(self.failures, 5))
        self.saw_not_ready = False
        self.waiting_reason = "retry_delay"

    def allowed(self, identity, *, ready, now, peer_activity_age=None):
        if not self.failures:
            return True
        if identity[0] != self.identity[0] or (identity[1] and identity[1] != self.identity[1]):
            self.reset()
            return True
        if ready is False:
            self.saw_not_ready = True
            return False
        if ready is not True:
            return False
        if self.saw_not_ready:
            self.reset()
            return True
        if self.failures > MAX_AUTOMATIC_RETRIES:
            self.waiting_reason = "retry_limit_reconnect_phone"
            return False
        if now < self.next_attempt_mono:
            self.waiting_reason = "retry_delay"
            return False
        fresh = (type(peer_activity_age) in (int, float) and math.isfinite(peer_activity_age)
                 and 0 <= peer_activity_age <= PEER_ACTIVITY_MAX_AGE_S
                 and now - peer_activity_age > self.failed_at_mono)
        self.waiting_reason = "" if fresh else "waiting_for_phone_activity"
        return fresh
