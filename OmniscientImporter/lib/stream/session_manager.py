"""Session orchestration for C4D <-> helper streaming."""

from __future__ import annotations

from typing import Any, Dict, Optional

from .control_router import ControlMessageRouter
from .diagnostics import StreamDiagnostics
from .helper_control_client import HelperControlClient
from .helper_process import HelperProcess
from .models import SessionPhase, SessionStatus, StreamConfig, StreamStatusSnapshot
from .state_publisher import StatePublisher
from .viewport_capture import ViewportCapture


class StreamSessionManager:
    """Owns stream runtime collaborators and lifecycle transitions."""

    def __init__(
        self,
        helper_process: HelperProcess,
        helper_control: HelperControlClient,
        control_router: Optional[ControlMessageRouter] = None,
        state_publisher: Optional[StatePublisher] = None,
        viewport_capture: Optional[ViewportCapture] = None,
        diagnostics: Optional[StreamDiagnostics] = None,
        initial_config: Optional[StreamConfig] = None,
    ):
        self.helper_process = helper_process
        self.helper_control = helper_control
        self.control_router = control_router or ControlMessageRouter()
        self.state_publisher = state_publisher or StatePublisher()
        self.viewport_capture = viewport_capture or ViewportCapture()
        self.diagnostics = diagnostics or StreamDiagnostics()
        self.config = initial_config or StreamConfig()
        self.status = SessionStatus()

    def start_session(
        self,
        *,
        session_id: Optional[str] = None,
        signaling_url: Optional[str] = None,
        config: Optional[StreamConfig] = None,
    ) -> bool:
        if config is not None:
            self.config = config
        self.status.phase = SessionPhase.STARTING
        self.status.session_id = session_id or self.config.session_id
        self.status.signaling_url = signaling_url or self.config.signaling_url
        self.status.last_error = None
        self.diagnostics.record("info", "session", "Starting stream session")

        if not self.helper_process.start():
            self._set_error("Failed to start helper process")
            return False

        if not self.helper_process.wait_until_ready(timeout_s=30.0):
            self._set_error("Helper did not become ready")
            self.helper_process.stop()
            return False
        self.status.helper_running = True

        if not self.helper_control.connect():
            self._set_error("Failed to connect helper control socket")
            self.helper_process.stop()
            self.status.helper_running = False
            return False

        response = self.helper_control.start(
            self.config,
            session_id=self.status.session_id,
            signaling_url=self.status.signaling_url,
        )
        if not response or not response.success:
            self._set_error(
                "Helper start failed: {0}".format(response.error if response else "no response")
            )
            self.helper_control.close()
            self.helper_process.stop()
            self.status.helper_running = False
            return False

        self.status.phase = SessionPhase.RUNNING
        self.viewport_capture.configure(self.config.width, self.config.height)
        if self.config.viewport_enabled:
            self.viewport_capture.start()
        else:
            self.viewport_capture.stop()
        self.diagnostics.record("info", "session", "Stream session started")
        return True

    def stop_session(self) -> bool:
        self.status.phase = SessionPhase.STOPPING
        self.diagnostics.record("info", "session", "Stopping stream session")

        self.viewport_capture.stop()

        response = self.helper_control.stop()
        self.helper_control.close()
        self.helper_process.stop()
        self.status.helper_running = False
        self.status.webrtc_connected = False
        self.status.control_connected = False

        if response and not response.success:
            self._set_error("Helper stop failed: {0}".format(response.error))
            return False

        self.status.phase = SessionPhase.IDLE
        self.diagnostics.record("info", "session", "Stream session stopped")
        return True

    def pause_session(self) -> bool:
        response = self.helper_control.pause()
        if not response or not response.success:
            self._set_error("Failed to pause helper stream")
            return False
        self.status.phase = SessionPhase.PAUSED
        self.viewport_capture.stop()
        self.diagnostics.record("info", "session", "Stream session paused")
        return True

    def resume_session(self) -> bool:
        response = self.helper_control.resume()
        if not response or not response.success:
            self._set_error("Failed to resume helper stream")
            return False
        self.status.phase = SessionPhase.RUNNING
        if self.config.viewport_enabled:
            self.viewport_capture.start()
        else:
            self.viewport_capture.stop()
        self.diagnostics.record("info", "session", "Stream session resumed")
        return True

    def configure_session(self, config: StreamConfig) -> bool:
        self.config = config
        response = self.helper_control.configure(config)
        if not response or not response.success:
            self._set_error("Failed to configure helper stream")
            return False
        self.viewport_capture.configure(config.width, config.height)
        if self.status.phase == SessionPhase.RUNNING:
            if config.viewport_enabled:
                self.viewport_capture.start()
            else:
                self.viewport_capture.stop()
        self.diagnostics.record("info", "session", "Stream session reconfigured")
        return True

    def poll_helper_status(self, timeout_s: float = 0.3) -> Optional[Dict[str, Any]]:
        response = self.helper_control.status(timeout_s=timeout_s)
        if response is None:
            self.diagnostics.increment("helper_status_timeout")
            return None
        if not response.success:
            self.diagnostics.increment("helper_status_error")
            return None

        status = response.status or {}
        self.status.last_helper_status = status
        self.status.webrtc_connected = bool(status.get("webrtc_connected", False))
        self.status.control_connected = bool(status.get("control_connected", False))
        return status

    def handle_control_message(self, payload: Any) -> bool:
        return self.control_router.route(payload)

    def get_snapshot(self) -> StreamStatusSnapshot:
        diagnostic_snapshot = self.diagnostics.snapshot()
        return StreamStatusSnapshot(
            session=self.status,
            config=self.config,
            counters=diagnostic_snapshot.get("counters", {}),
            notes={"last_error": diagnostic_snapshot.get("last_error")},
        )

    def _set_error(self, message: str) -> None:
        self.status.phase = SessionPhase.ERROR
        self.status.last_error = message
        self.diagnostics.record("error", "session", message)
