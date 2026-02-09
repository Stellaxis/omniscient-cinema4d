"""Stream runtime scaffold for Omniscient Cinema 4D.

M0 goal:
- Define module boundaries and lifecycle interfaces.
- Keep implementations lightweight and safe defaults.
- Avoid hard dependency on Cinema 4D APIs in this layer.
"""

from .models import (
    SessionPhase,
    SessionStatus,
    StreamConfig,
    StreamStatusSnapshot,
)
from .diagnostics import StreamDiagnostics
from .helper_process import HelperProcess, HelperProcessConfig
from .helper_control_client import HelperControlClient, ControlResponse
from .control_router import ControlMessageRouter
from .state_publisher import StatePublisher
from .viewport_capture import ViewportCapture, ViewportFrame
from .c4d_actions import C4DActions, ActionResult
from .session_manager import StreamSessionManager
from .runtime import OMNISCIENT_STREAM_EVENT_ID, StreamRuntime, get_stream_runtime

__all__ = [
    "ActionResult",
    "C4DActions",
    "ControlMessageRouter",
    "ControlResponse",
    "HelperControlClient",
    "HelperProcess",
    "HelperProcessConfig",
    "SessionPhase",
    "SessionStatus",
    "StatePublisher",
    "StreamConfig",
    "StreamDiagnostics",
    "StreamSessionManager",
    "StreamStatusSnapshot",
    "StreamRuntime",
    "ViewportCapture",
    "ViewportFrame",
    "get_stream_runtime",
    "OMNISCIENT_STREAM_EVENT_ID",
]
