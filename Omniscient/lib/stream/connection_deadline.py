"""Attempt-scoped WebRTC progress deadlines and 5s post-reconnect no-video watchdog.

Ported from Blender add-on 3.1.2 / 3.2.7 (`connection_deadline.py`) so a superseded
connection attempt can never time out the active connection, and a reconnected
session whose video fails to resume within 5 s relaunches the helper within the
existing retry budget.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Set, Tuple


STATUS_INTERVAL_S = 2.0
SDP_PROGRESS_S = 2.0 + 2.0 + 2.0 + 15.0 + STATUS_INTERVAL_S
RESTART_SDP_PROGRESS_S = 15.0 + 12.0 + 0.5 + 2.0 + 2.0 + STATUS_INTERVAL_S
TRANSPORT_PROGRESS_S = 12.0 + 0.5 + 2.0 + 2.0 + STATUS_INTERVAL_S
NO_VIDEO_AFTER_RECONNECT_S = 5.0


@dataclass
class ConnectionAttemptWatchdog:
    """Tracks per-attempt WebRTC setup deadlines and post-reconnect video resume."""

    pipeline_epoch: int = 0
    connect_pending: bool = False
    deadline_mono: Optional[float] = None
    active_identity: Optional[Tuple[Any, ...]] = None
    phase: str = "sdp"
    retired: Set[Tuple[Any, ...]] = field(default_factory=set)

    # 5-second post-reconnect no-video watchdog state (Blender 3.1.2).
    connected_since_mono: Optional[float] = None
    connected_baseline_sent_frames: Optional[int] = None
    connected_pipeline_id: Optional[Any] = None
    reconnected_session: bool = False

    def reset(self, *, now: Optional[float] = None, pending: bool = False, reconnected: bool = False) -> None:
        self.pipeline_epoch += 1
        self.connect_pending = bool(pending)
        self.active_identity = None
        self.phase = "sdp"
        self.retired.clear()
        self.deadline_mono = (float(now) + SDP_PROGRESS_S) if (now is not None and self.connect_pending) else None
        self.connected_since_mono = None
        self.connected_baseline_sent_frames = None
        self.connected_pipeline_id = None
        self.reconnected_session = bool(reconnected)

    def _owner(self, peer_instance: str) -> Tuple[int, str]:
        return (int(self.pipeline_epoch), str(peer_instance or ""))

    def observe_connect_progress(
        self,
        status: Dict[str, Any],
        *,
        peer_instance: str,
        now: float,
    ) -> str:
        """Return 'active', 'stale', or 'expired' for the current connection attempt."""
        owner = self._owner(peer_instance)
        pipeline_id = status.get("pipelineId", status.get("pipeline_id"))
        negotiation_id = status.get("negotiationId", status.get("negotiation_id"))
        identity = (owner, pipeline_id, negotiation_id)

        if self.active_identity is not None and self.active_identity[0] != owner:
            self.active_identity = None
            self.retired.clear()

        if negotiation_id is not None and identity in self.retired:
            return "stale"

        if not self.connect_pending:
            return "active"

        # Fill in newly published negotiation_id for the same pipeline without resetting budget.
        if (
            self.active_identity is not None
            and self.active_identity[0] == owner
            and self.active_identity[1] == pipeline_id
            and self.active_identity[2] is None
            and negotiation_id is not None
        ):
            self.active_identity = identity

        if self.active_identity is None or self.active_identity != identity:
            replacement = self.active_identity is not None
            if self.active_identity is not None:
                self.retired.add(self.active_identity)
            self.active_identity = identity
            self.phase = "sdp"
            self.deadline_mono = float(now) + (RESTART_SDP_PROGRESS_S if replacement else SDP_PROGRESS_S)

        transport = status.get("transportDiagnostics") or status.get("transport_diagnostics") or {}
        nominated = int(transport.get("nominated_pair_count", transport.get("nominatedPairCount", 0)) or 0)
        if status.get("webrtc_connected") or nominated > 0:
            self.deadline_mono = None
            self.connect_pending = False
            return "active"

        if isinstance(transport, dict) and transport and self.phase == "sdp":
            self.phase = "transport"
            self.deadline_mono = float(now) + TRANSPORT_PROGRESS_S

        if self.deadline_mono is not None and float(now) >= self.deadline_mono:
            return "expired"
        return "active"

    def observe_post_reconnect_video(
        self,
        status: Dict[str, Any],
        *,
        now: float,
        viewport_enabled: bool,
        paused: bool,
        producer_fresh: bool,
    ) -> bool:
        """Return True if video failed to resume within 5 s after reconnect."""
        if not self.reconnected_session or not viewport_enabled or paused:
            self.connected_since_mono = None
            self.connected_baseline_sent_frames = None
            return False

        if not status.get("webrtc_connected"):
            self.connected_since_mono = None
            self.connected_baseline_sent_frames = None
            return False

        progress = status.get("mediaProgress")
        if not isinstance(progress, dict):
            return False
        sent_total = progress.get("sentFramesTotal")
        if not isinstance(sent_total, int) or sent_total < 0:
            return False

        pipeline_id = status.get("pipelineId", status.get("pipeline_id"))
        if self.connected_since_mono is None or self.connected_pipeline_id != pipeline_id:
            self.connected_since_mono = float(now)
            self.connected_baseline_sent_frames = sent_total
            self.connected_pipeline_id = pipeline_id
            return False

        if self.connected_baseline_sent_frames is not None and sent_total > self.connected_baseline_sent_frames:
            # Video is flowing after reconnect — disarm the 5s watchdog.
            self.reconnected_session = False
            self.connected_since_mono = None
            self.connected_baseline_sent_frames = None
            return False

        if not producer_fresh:
            return False

        return (float(now) - self.connected_since_mono) >= NO_VIDEO_AFTER_RECONNECT_S
