"""Lightweight diagnostics helpers for streaming runtime."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from threading import Lock
from typing import Any, Deque, Dict, List, Optional


@dataclass
class DiagnosticEvent:
    timestamp_utc: str
    level: str
    category: str
    message: str
    context: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "timestamp_utc": self.timestamp_utc,
            "level": self.level,
            "category": self.category,
            "message": self.message,
            "context": dict(self.context),
        }


class StreamDiagnostics:
    """Thread-safe in-memory diagnostics store."""

    def __init__(self, max_events: int = 300):
        self._events: Deque[DiagnosticEvent] = deque(maxlen=max_events)
        self._counters: Dict[str, int] = {}
        self._gauges: Dict[str, float] = {}
        self._last_error: Optional[str] = None
        self._lock = Lock()

    @staticmethod
    def _now_utc_iso() -> str:
        return datetime.now(timezone.utc).isoformat(timespec="milliseconds")

    def record(
        self,
        level: str,
        category: str,
        message: str,
        context: Optional[Dict[str, Any]] = None,
    ) -> None:
        event = DiagnosticEvent(
            timestamp_utc=self._now_utc_iso(),
            level=str(level).lower(),
            category=category,
            message=message,
            context=context or {},
        )
        with self._lock:
            self._events.append(event)
            if event.level in ("error", "critical"):
                self._last_error = message

    def increment(self, key: str, amount: int = 1) -> int:
        with self._lock:
            self._counters[key] = self._counters.get(key, 0) + int(amount)
            return self._counters[key]

    def set_counter(self, key: str, value: int) -> None:
        with self._lock:
            self._counters[key] = int(value)

    def get_counter(self, key: str) -> int:
        with self._lock:
            return self._counters.get(key, 0)

    def set_gauge(self, key: str, value: float) -> None:
        with self._lock:
            self._gauges[key] = float(value)

    def get_gauge(self, key: str) -> float:
        with self._lock:
            return float(self._gauges.get(key, 0.0))

    def last_error(self) -> Optional[str]:
        with self._lock:
            return self._last_error

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            events: List[Dict[str, Any]] = [event.to_dict() for event in self._events]
            return {
                "events": events,
                "counters": dict(self._counters),
                "gauges": dict(self._gauges),
                "last_error": self._last_error,
            }
