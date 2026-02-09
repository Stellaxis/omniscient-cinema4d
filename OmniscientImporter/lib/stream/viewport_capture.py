"""Viewport capture scaffolding for the C4D streaming runtime."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Dict, Optional


@dataclass
class ViewportFrame:
    frame_id: int
    width: int
    height: int
    rgba_bytes: bytes = b""
    depth_bytes: Optional[bytes] = None
    metadata: Dict[str, Any] = field(default_factory=dict)
    capture_time_ns: int = 0


class ViewportCapture:
    """Capture pipeline surface used by the stream session manager.

    Implementation intentionally deferred to M1/M2; methods are safe no-ops for now.
    """

    def __init__(self):
        self._running = False
        self._frame_id = 0
        self._width = 0
        self._height = 0

    def configure(self, width: int, height: int) -> None:
        self._width = int(width)
        self._height = int(height)

    def start(self) -> bool:
        self._running = True
        return True

    def stop(self) -> None:
        self._running = False

    def is_running(self) -> bool:
        return self._running

    def read_frame(self) -> Optional[ViewportFrame]:
        if not self._running:
            return None

        self._frame_id += 1
        return ViewportFrame(
            frame_id=self._frame_id,
            width=self._width,
            height=self._height,
            metadata={},
            capture_time_ns=time.time_ns(),
        )

