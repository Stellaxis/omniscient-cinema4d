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

        self.viewport_capture.set_shared_memory_path(self.helper_process.config.shared_memory_path)
        self.viewport_capture.configure(
            self.config.width,
            self.config.height,
            target_fps=self.config.target_fps,
            depth_enabled=self.config.depth_enabled,
        )
        # A controls-only connection still needs a stable ring for later resume.
        if not self.viewport_capture.start():
            self._set_error("Failed to start viewport capture")
            return False
        self.viewport_capture.set_native_capture_enabled(self.config.viewport_enabled)

        if not self.helper_process.start():
            self._set_error("Failed to start helper process")
            self.viewport_capture.stop()
            return False

        helper_ready_timeout_s = self.helper_process.config.ready_timeout_s()
        if not self.helper_process.wait_until_ready(timeout_s=helper_ready_timeout_s):
            self._set_error("Helper did not become ready")
            self.helper_process.stop()
            self.viewport_capture.stop()
            return False
        self.status.helper_running = True

        if not self.helper_control.connect():
            self._set_error("Failed to connect helper control socket")
            self.helper_process.stop()
            self.status.helper_running = False
            self.viewport_capture.stop()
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
            self.viewport_capture.stop()
            return False

        self.status.phase = SessionPhase.RUNNING
        self.diagnostics.record("info", "session", "Stream session started")
        self._sync_viewport_diagnostics()
        return True

    def stop_session(self) -> bool:
        was_active = self.status.phase != SessionPhase.IDLE or self.status.helper_running
        self.status.phase = SessionPhase.STOPPING
        self.diagnostics.record("info", "session", "Stopping stream session")

        self.viewport_capture.stop()

        response = self.helper_control.stop() if was_active else None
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
        self.viewport_capture.set_native_capture_enabled(False)
        # Do NOT stop viewport_capture here.  The capture pump loop already
        # skips capture ticks when the phase is PAUSED, so no frames are
        # written to shared memory.  Closing and reopening the shared memory
        # writer resets the ring-buffer header (write_idx/read_idx) which
        # confuses the helper's reader and causes it to miss every frame
        # after resume.
        self.diagnostics.record("info", "session", "Stream session paused")
        self._sync_viewport_diagnostics()
        return True

    def resume_session(self) -> bool:
        response = self.helper_control.resume()
        if not response or not response.success:
            self._set_error("Failed to resume helper stream")
            return False
        self.status.phase = SessionPhase.RUNNING
        self.viewport_capture.set_native_capture_enabled(self.config.viewport_enabled)
        # Viewport capture is kept alive across pause/resume; the pump loop
        # resumes writing frames as soon as phase changes back to RUNNING.
        # Only start if it was never started (e.g. first run).
        if self.config.viewport_enabled and not self.viewport_capture.is_running():
            self.viewport_capture.start()
        self.diagnostics.record("info", "session", "Stream session resumed")
        self._sync_viewport_diagnostics()
        return True

    def configure_session(self, config: StreamConfig) -> bool:
        previous = self.config
        response = self.helper_control.configure(config)
        if not response or not response.success:
            self._set_error("Failed to configure helper stream")
            return False
        if (previous.viewport_enabled != config.viewport_enabled
                and self.status.phase == SessionPhase.RUNNING):
            response = self.helper_control.resume() if config.viewport_enabled else self.helper_control.pause()
            if not response or not response.success:
                self.helper_control.configure(previous)
                self._set_error("Failed to change helper video suspension")
                return False
        self.config = config
        self.viewport_capture.set_shared_memory_path(self.helper_process.config.shared_memory_path)
        self.viewport_capture.configure(
            config.width,
            config.height,
            target_fps=config.target_fps,
            depth_enabled=config.depth_enabled,
        )
        if self.status.phase == SessionPhase.RUNNING:
            if not self.viewport_capture.is_running():
                self.viewport_capture.start()
        self.viewport_capture.set_native_capture_enabled(
            config.viewport_enabled and self.status.phase == SessionPhase.RUNNING
        )
        self.diagnostics.record("info", "session", "Stream session reconfigured")
        self._sync_viewport_diagnostics()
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

    def capture_tick(self, *, force: bool = False) -> bool:
        if self.status.phase != SessionPhase.RUNNING:
            return False
        if not self.config.viewport_enabled:
            return False

        result = self.viewport_capture.capture_tick(force=force)
        if result is None:
            return False

        if result:
            self.diagnostics.increment("viewport_frames_written")
        else:
            self.diagnostics.increment("viewport_frames_dropped")
            err = self.viewport_capture.last_error()
            if err:
                self.diagnostics.record("warning", "viewport", err)
        self._sync_viewport_diagnostics()
        return bool(result)

    def supports_worker_native_capture(self) -> bool:
        try:
            return bool(self.viewport_capture.supports_worker_native_capture())
        except Exception:
            return False

    def capture_tick_native_cached_only(self, *, force: bool = False) -> bool:
        if self.status.phase != SessionPhase.RUNNING:
            return False
        if not self.config.viewport_enabled:
            return False

        result = self.viewport_capture.capture_tick_native_cached_only(force=force)
        if result is None:
            return False

        if result:
            self.diagnostics.increment("viewport_frames_written")
        else:
            self.diagnostics.increment("viewport_frames_dropped")
            err = self.viewport_capture.last_error()
            if err:
                self.diagnostics.record("warning", "viewport", err)
        self._sync_viewport_diagnostics()
        return bool(result)

    def suspend_native_capture_for_ms(self, duration_ms: int) -> bool:
        try:
            return bool(self.viewport_capture.suspend_native_capture_for_ms(int(duration_ms)))
        except Exception:
            return False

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

    def _sync_viewport_diagnostics(self) -> None:
        stats = self.viewport_capture.stats
        shm = self.viewport_capture.shared_memory_stats
        self.diagnostics.set_counter("viewport_frames_attempted", stats.frames_attempted)
        self.diagnostics.set_counter("viewport_frames_captured", stats.frames_captured)
        self.diagnostics.set_counter("viewport_frames_written", stats.frames_written)
        self.diagnostics.set_counter("viewport_frames_dropped", stats.frames_dropped)
        self.diagnostics.set_counter("viewport_capture_errors", stats.capture_errors)
        self.diagnostics.set_counter("viewport_depth_frames_attempted", stats.depth_frames_attempted)
        self.diagnostics.set_counter("viewport_depth_frames_captured", stats.depth_frames_captured)
        self.diagnostics.set_counter("viewport_depth_frames_fallback", stats.depth_frames_fallback)
        self.diagnostics.set_counter("viewport_depth_frames_missing", stats.depth_frames_missing)
        self.diagnostics.set_counter("viewport_depth_capture_errors", stats.depth_capture_errors)
        self.diagnostics.set_counter("viewport_native_frames_attempted", stats.native_frames_attempted)
        self.diagnostics.set_counter("viewport_native_frames_captured", stats.native_frames_captured)
        self.diagnostics.set_counter("viewport_native_frames_failed", stats.native_frames_failed)
        self.diagnostics.set_counter("viewport_shm_written", shm.frames_written)
        self.diagnostics.set_counter("viewport_shm_dropped_busy", shm.frames_dropped_busy)
        self.diagnostics.set_counter("viewport_shm_overwritten_ready", shm.frames_overwritten_ready)
        self.diagnostics.set_counter("viewport_shm_write_errors", shm.write_errors)
