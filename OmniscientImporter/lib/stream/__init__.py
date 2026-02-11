"""Stream runtime modules for Omniscient Cinema 4D."""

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
from .shared_memory import SharedMemoryStats, SharedMemoryWriter
from .c4d_actions import C4DActions, ActionResult
from .session_manager import StreamSessionManager
from .runtime import DebouncedBooleanState, OMNISCIENT_STREAM_EVENT_ID, StreamRuntime, get_stream_runtime
from .pairing import PairingInfo, create_pairing_info, make_pairing_url, make_session_id
from .native_boundary import NativeCaptureBoundary

__all__ = [
    "ActionResult",
    "C4DActions",
    "DebouncedBooleanState",
    "ControlMessageRouter",
    "ControlResponse",
    "HelperControlClient",
    "HelperProcess",
    "HelperProcessConfig",
    "SessionPhase",
    "SessionStatus",
    "StatePublisher",
    "SharedMemoryStats",
    "SharedMemoryWriter",
    "StreamConfig",
    "StreamDiagnostics",
    "StreamSessionManager",
    "StreamStatusSnapshot",
    "StreamRuntime",
    "NativeCaptureBoundary",
    "ViewportCapture",
    "ViewportFrame",
    "get_stream_runtime",
    "OMNISCIENT_STREAM_EVENT_ID",
    "PairingInfo",
    "create_pairing_info",
    "make_pairing_url",
    "make_session_id",
]
