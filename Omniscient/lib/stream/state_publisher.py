"""Outgoing state publication helpers (C4D -> iOS/helper)."""

from __future__ import annotations

import threading
from typing import Any, Callable, Dict, List, Optional


StateSink = Callable[[Dict[str, Any]], None]


class StatePublisher:
    """Fan-out publisher for state messages.

    In M0 this just routes in-process payloads to registered sinks.
    A transport-bound sink can be plugged in during M1.
    """

    def __init__(self):
        self._sinks: List[StateSink] = []
        self._lock = threading.Lock()

    def register_sink(self, sink: StateSink) -> None:
        with self._lock:
            self._sinks.append(sink)

    def clear_sinks(self) -> None:
        with self._lock:
            self._sinks = []

    def publish(self, msg_type: str, payload: Optional[Dict[str, Any]] = None) -> int:
        message: Dict[str, Any] = {"type": msg_type}
        if payload:
            message.update(payload)

        with self._lock:
            sinks = list(self._sinks)

        sent = 0
        for sink in sinks:
            try:
                sink(message)
                sent += 1
            except Exception:
                continue
        return sent

    def publish_timeline_state(self, frame: int, playing: bool) -> int:
        return self.publish(
            "timeline_state",
            {"frame": int(frame), "playing": bool(playing)},
        )

    def publish_focal_length(self, focal_length_mm: float) -> int:
        return self.publish("focal_length", {"value": float(focal_length_mm)})

    def publish_clock_sync_pong(self, ping_id: Any, now_epoch_ns: int, *,
                                sequence: int = 0, client_send_ns: int = 0,
                                received_ns: int = 0) -> int:
        payload = {"id": ping_id, "serverEpochNs": int(now_epoch_ns)}
        if sequence > 0 and client_send_ns > 0 and 0 < received_ns <= now_epoch_ns:
            payload.update(seq=sequence, clientSendEpochNs=client_send_ns,
                           virtualCameraRecvEpochNs=received_ns,
                           virtualCameraSendEpochNs=now_epoch_ns)
        return self.publish("clock_sync_pong", payload)

    def publish_reconnect_request(self, reason: str) -> int:
        return self.publish("reconnect_request", {"reason": reason})

    def publish_latency_report(self, payload: Dict[str, Any]) -> int:
        return self.publish("latency_report", payload)
