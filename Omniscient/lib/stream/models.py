"""Shared stream data models for the C4D runtime."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, Optional


class SessionPhase(str, Enum):
    """High-level session lifecycle state."""

    IDLE = "idle"
    STARTING = "starting"
    RUNNING = "running"
    PAUSED = "paused"
    STOPPING = "stopping"
    ERROR = "error"


@dataclass
class StreamConfig:
    """Helper stream config (mirrors helper `StreamConfig`)."""

    width: int = 1280
    height: int = 720
    target_fps: int = 30
    jpeg_quality: int = 85
    h264_bitrate_kbps: int = 4000
    depth_enabled: bool = False
    viewport_enabled: bool = True
    latency_telemetry_enabled: bool = False
    depth_downscale: int = 4
    signaling_url: Optional[str] = None
    session_id: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "width": int(self.width),
            "height": int(self.height),
            "target_fps": int(self.target_fps),
            "jpeg_quality": int(self.jpeg_quality),
            "h264_bitrate_kbps": int(self.h264_bitrate_kbps),
            "depth_enabled": bool(self.depth_enabled),
            "viewport_enabled": bool(self.viewport_enabled),
            "latency_telemetry_enabled": bool(self.latency_telemetry_enabled),
            "depth_downscale": int(self.depth_downscale),
            "signaling_url": self.signaling_url,
            "session_id": self.session_id,
        }

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "StreamConfig":
        return cls(
            width=int(payload.get("width", 1280)),
            height=int(payload.get("height", 720)),
            target_fps=int(payload.get("target_fps", 30)),
            jpeg_quality=int(payload.get("jpeg_quality", 85)),
            h264_bitrate_kbps=int(payload.get("h264_bitrate_kbps", 4000)),
            depth_enabled=bool(payload.get("depth_enabled", False)),
            viewport_enabled=bool(payload.get("viewport_enabled", True)),
            latency_telemetry_enabled=bool(payload.get("latency_telemetry_enabled", False)),
            depth_downscale=int(payload.get("depth_downscale", 4)),
            signaling_url=payload.get("signaling_url"),
            session_id=payload.get("session_id"),
        )


@dataclass
class SessionStatus:
    """Local session status tracked by the C4D runtime."""

    phase: SessionPhase = SessionPhase.IDLE
    session_id: Optional[str] = None
    signaling_url: Optional[str] = None
    webrtc_connected: bool = False
    control_connected: bool = False
    helper_running: bool = False
    last_error: Optional[str] = None
    last_helper_status: Dict[str, Any] = field(default_factory=dict)


@dataclass
class StreamStatusSnapshot:
    """Serializable status payload for diagnostics and UI."""

    session: SessionStatus
    config: StreamConfig
    counters: Dict[str, int] = field(default_factory=dict)
    notes: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "session": {
                "phase": self.session.phase.value,
                "session_id": self.session.session_id,
                "signaling_url": self.session.signaling_url,
                "webrtc_connected": self.session.webrtc_connected,
                "control_connected": self.session.control_connected,
                "helper_running": self.session.helper_running,
                "last_error": self.session.last_error,
                "last_helper_status": dict(self.session.last_helper_status),
            },
            "config": self.config.to_dict(),
            "counters": dict(self.counters),
            "notes": dict(self.notes),
        }
