"""Application-level stream runtime singleton for Cinema 4D integration."""

from __future__ import annotations

import json
import logging
import os
import socket
import threading
import time
from typing import Any, Dict, Optional

from .c4d_actions import C4DActions
from .control_router import ControlMessageRouter
from .diagnostics import StreamDiagnostics
from .helper_control_client import DEFAULT_SOCKET_PATH, HelperControlClient
from .helper_process import DEFAULT_SHM_PATH, HelperProcess, HelperProcessConfig
from .models import SessionPhase, StreamConfig
from .session_manager import StreamSessionManager
from .state_publisher import StatePublisher


logger = logging.getLogger(__name__)

OMNISCIENT_STREAM_EVENT_ID = 1063031
DEFAULT_CONTROL_UDP_PORT = 34951
DEFAULT_TO_IOS_UDP_PORT = 34952


class StreamRuntime:
    """Coordinates stream session, control routing, polling, and diagnostics."""

    def __init__(self):
        self._lock = threading.RLock()
        self._poll_stop = threading.Event()
        self._poll_thread: Optional[threading.Thread] = None
        self._udp_thread: Optional[threading.Thread] = None
        self._udp_socket: Optional[socket.socket] = None
        self._to_ios_socket: Optional[socket.socket] = None
        self._last_logged_snapshot: Optional[str] = None
        self._last_status_text: str = ""

        helper_path = os.environ.get("OMNISCIENT_HELPER_BIN", "omniscient-helper")
        self.control_udp_port = int(os.environ.get("OMNISCIENT_C4D_CONTROL_UDP_PORT", DEFAULT_CONTROL_UDP_PORT))
        self.to_ios_udp_port = int(os.environ.get("OMNISCIENT_C4D_TO_IOS_UDP_PORT", DEFAULT_TO_IOS_UDP_PORT))

        process_config = HelperProcessConfig(
            executable_path=helper_path,
            shared_memory_path=os.environ.get("OMNISCIENT_C4D_SHM_PATH", DEFAULT_SHM_PATH),
            socket_path=os.environ.get("OMNISCIENT_C4D_HELPER_SOCKET", DEFAULT_SOCKET_PATH),
            log_level=os.environ.get("OMNISCIENT_C4D_HELPER_LOG_LEVEL", "info"),
            use_webrtc=True,
        )
        process_config.env_overrides.update(
            {
                "OMNISCIENT_HELPER_CONTROL_UDP": "127.0.0.1:{0}".format(self.control_udp_port),
                "OMNISCIENT_BLENDER_TO_IOS_UDP": str(self.to_ios_udp_port),
            }
        )

        self.diagnostics = StreamDiagnostics()
        self.state_publisher = StatePublisher()
        self.actions = C4DActions(state_callback=self._publish_state)
        self.router = ControlMessageRouter()
        self.helper_process = HelperProcess(process_config)
        self.helper_control = HelperControlClient(socket_path=process_config.socket_path)
        self.session = StreamSessionManager(
            helper_process=self.helper_process,
            helper_control=self.helper_control,
            control_router=self.router,
            state_publisher=self.state_publisher,
            diagnostics=self.diagnostics,
        )

        self.state_publisher.register_sink(self._send_state_to_helper_udp)
        self._register_control_handlers()

    def _register_control_handlers(self) -> None:
        handled_types = (
            "cam_motion",
            "cam_fps",
            "cam_pose",
            "timeline",
            "viewport_mode",
            "config",
            "focal_length",
            "camera_record",
            "playerReady",
            "clock_sync_ping",
        )
        for msg_type in handled_types:
            self.router.register_handler(msg_type, self._dispatch_action)

    def _dispatch_action(self, payload: Dict[str, Any]) -> None:
        msg_type = str(payload.get("type", "")).strip()
        result = self.actions.dispatch(msg_type, payload)
        if not result.success:
            self.diagnostics.record("warning", "control", result.message, {"type": msg_type})
        else:
            self.diagnostics.increment("control_messages_applied")

        if msg_type == "config":
            self._apply_stream_config(payload)

    def _apply_stream_config(self, payload: Dict[str, Any]) -> None:
        current = self.session.config
        cfg = StreamConfig(
            width=current.width,
            height=current.height,
            target_fps=current.target_fps,
            jpeg_quality=current.jpeg_quality,
            h264_bitrate_kbps=current.h264_bitrate_kbps,
            depth_enabled=current.depth_enabled,
            viewport_enabled=current.viewport_enabled,
            latency_telemetry_enabled=current.latency_telemetry_enabled,
            depth_downscale=current.depth_downscale,
            signaling_url=current.signaling_url,
            session_id=current.session_id,
        )

        resolution = str(payload.get("resolution", "")).strip().lower()
        if resolution:
            mapped = {
                "1080p": (1920, 1080),
                "720p": (1280, 720),
                "540p": (960, 540),
                "360p": (640, 360),
            }.get(resolution)
            if mapped:
                cfg.width, cfg.height = mapped

        try:
            self.session.configure_session(cfg)
        except Exception:
            logger.exception("Failed applying config payload: %s", payload)

    def _send_state_to_helper_udp(self, payload: Dict[str, Any]) -> None:
        message = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        try:
            if self._to_ios_socket is None:
                self._to_ios_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._to_ios_socket.sendto(message, ("127.0.0.1", self.to_ios_udp_port))
        except OSError:
            self.diagnostics.increment("state_publish_udp_errors")

    def _publish_state(self, msg_type: str, payload: Dict[str, Any]) -> None:
        enriched = dict(payload)
        enriched["type"] = msg_type
        self.state_publisher.publish(msg_type, enriched)

    def start_stream(self, signaling_url: Optional[str] = None, session_id: Optional[str] = None) -> bool:
        with self._lock:
            if self.is_running():
                return True

            if signaling_url is None:
                signaling_url = os.environ.get("OMNISCIENT_SIGNALING_URL")
            if session_id is None:
                session_id = os.environ.get("OMNISCIENT_SESSION_ID")

            if signaling_url:
                self.session.config.signaling_url = signaling_url
            if session_id:
                self.session.config.session_id = session_id

            ok = self.session.start_session(
                signaling_url=self.session.config.signaling_url,
                session_id=self.session.config.session_id,
                config=self.session.config,
            )
            if not ok:
                self.diagnostics.record("error", "runtime", "Failed to start stream session")
                return False

            try:
                self._start_udp_listener_locked()
            except OSError:
                self.diagnostics.record(
                    "error",
                    "runtime",
                    "Failed to bind control UDP listener on 127.0.0.1:{0}".format(self.control_udp_port),
                )
                self.session.stop_session()
                return False
            self._start_poller_locked()
            self.diagnostics.record("info", "runtime", "Stream runtime started")
            return True

    def stop_stream(self) -> bool:
        with self._lock:
            self._stop_threads_locked()
            ok = self.session.stop_session()
            if self._to_ios_socket is not None:
                try:
                    self._to_ios_socket.close()
                finally:
                    self._to_ios_socket = None
            self.diagnostics.record("info", "runtime", "Stream runtime stopped")
            return ok

    def is_running(self) -> bool:
        return self.session.status.phase in (SessionPhase.RUNNING, SessionPhase.PAUSED)

    def shutdown(self) -> None:
        self.stop_stream()

    def _start_poller_locked(self) -> None:
        if self._poll_thread and self._poll_thread.is_alive():
            return
        self._poll_stop.clear()
        self._poll_thread = threading.Thread(target=self._poll_loop, name="omniscient-stream-poll", daemon=True)
        self._poll_thread.start()

    def _start_udp_listener_locked(self) -> None:
        if self._udp_thread and self._udp_thread.is_alive():
            return

        self._udp_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._udp_socket.bind(("127.0.0.1", self.control_udp_port))
        self._udp_socket.settimeout(0.25)

        self._udp_thread = threading.Thread(target=self._udp_loop, name="omniscient-stream-udp", daemon=True)
        self._udp_thread.start()

    def _stop_threads_locked(self) -> None:
        self._poll_stop.set()
        if self._udp_socket is not None:
            try:
                self._udp_socket.close()
            except OSError:
                pass
            self._udp_socket = None

        if self._udp_thread and self._udp_thread.is_alive():
            self._udp_thread.join(timeout=1.0)
        if self._poll_thread and self._poll_thread.is_alive():
            self._poll_thread.join(timeout=1.0)

        self._udp_thread = None
        self._poll_thread = None

    def _poll_loop(self) -> None:
        while not self._poll_stop.is_set():
            try:
                status = self.session.poll_helper_status(timeout_s=0.2)
                self._emit_status_logs(status or {})
                self._post_main_thread_event()
            except Exception:
                logger.exception("Stream poll loop error")
            self._poll_stop.wait(0.5)

    def _udp_loop(self) -> None:
        while not self._poll_stop.is_set():
            sock = self._udp_socket
            if sock is None:
                break
            try:
                data, _addr = sock.recvfrom(65535)
            except (TimeoutError, socket.timeout):
                continue
            except OSError:
                break

            try:
                text = data.decode("utf-8")
                self.session.handle_control_message(text)
                self.diagnostics.increment("control_messages_received")
                self._post_main_thread_event()
            except Exception:
                self.diagnostics.record("warning", "control", "Failed to parse control UDP payload")

    def _post_main_thread_event(self) -> None:
        try:
            import c4d  # type: ignore

            c4d.SpecialEventAdd(OMNISCIENT_STREAM_EVENT_ID)
        except Exception:
            pass

    def on_main_thread_event(self) -> None:
        applied = self.actions.action_queue.drain(max_items=64)
        if applied:
            self.diagnostics.increment("main_thread_actions_applied", applied)
        self._refresh_status_ui()

    def _emit_status_logs(self, helper_status: Dict[str, Any]) -> None:
        payload = {
            "phase": self.session.status.phase.value,
            "helper_running": self.session.status.helper_running,
            "webrtc_connected": bool(helper_status.get("webrtc_connected", False)),
            "control_connected": bool(helper_status.get("control_connected", False)),
        }
        signature = json.dumps(payload, sort_keys=True)
        if signature != self._last_logged_snapshot:
            self._last_logged_snapshot = signature
            logger.info("Omniscient stream status: %s", signature)

    def _refresh_status_ui(self) -> None:
        try:
            import c4d  # type: ignore
        except Exception:
            return

        status = self.session.status
        if status.phase == SessionPhase.ERROR and status.last_error:
            text = "Omniscient Stream error: {0}".format(status.last_error)
        elif status.phase in (SessionPhase.RUNNING, SessionPhase.PAUSED):
            hs = status.last_helper_status or {}
            text = "Omniscient Stream {0} | webrtc={1} control={2}".format(
                status.phase.value,
                bool(hs.get("webrtc_connected", False)),
                bool(hs.get("control_connected", False)),
            )
        else:
            text = "Omniscient Stream {0}".format(status.phase.value)

        if text != self._last_status_text:
            self._last_status_text = text
            try:
                c4d.StatusSetText(text)
            except Exception:
                pass
            logger.info(text)


_runtime_singleton: Optional[StreamRuntime] = None


def get_stream_runtime() -> StreamRuntime:
    global _runtime_singleton
    if _runtime_singleton is None:
        _runtime_singleton = StreamRuntime()
    return _runtime_singleton
