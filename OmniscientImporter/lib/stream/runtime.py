"""Application-level stream runtime singleton for Cinema 4D integration."""

from __future__ import annotations

import json
import logging
import math
import os
import socket
import threading
import time
import urllib.parse
import webbrowser
from typing import Any, Dict, Optional

from .c4d_actions import C4DActions
from .control_router import ControlMessageRouter
from .diagnostics import StreamDiagnostics
from .helper_control_client import DEFAULT_SOCKET_PATH, HelperControlClient
from .helper_process import DEFAULT_SHM_PATH, HelperProcess, HelperProcessConfig
from .models import SessionPhase, StreamConfig
from .pairing import PairingInfo, create_pairing_info, make_session_id
from .session_manager import StreamSessionManager
from .shared_memory import SLOT_PAYLOAD_CAPACITY
from .signaling_server import LocalSignalingServer, SignalingReadyState, discover_helper_dir
from .state_publisher import StatePublisher


logger = logging.getLogger(__name__)

OMNISCIENT_STREAM_EVENT_ID = 1063031
DEFAULT_CONTROL_UDP_PORT = 34951
DEFAULT_TO_IOS_UDP_PORT = 34952
DEFAULT_SIGNALING_URL = "https://omniscient-app.com"


class StreamRuntime:
    """Coordinates stream session, control routing, polling, diagnostics, and pairing."""

    def __init__(self):
        self._lock = threading.RLock()
        self._poll_stop = threading.Event()
        self._poll_thread: Optional[threading.Thread] = None
        self._capture_thread: Optional[threading.Thread] = None
        self._udp_thread: Optional[threading.Thread] = None
        self._udp_socket: Optional[socket.socket] = None
        self._to_ios_socket: Optional[socket.socket] = None

        self._last_status_signature: Optional[str] = None
        self._last_status_text: str = ""
        self._last_ready_poll_ts = 0.0
        self._ready_state: Optional[SignalingReadyState] = None
        self._webrtc_connected_once = False
        self._webrtc_disconnected_since = 0.0
        self._last_reconnect_request_ts = 0.0
        self._last_qr_opened_path: Optional[str] = None
        self._last_timeline_snapshot_ts = 0.0
        try:
            interval = float(os.environ.get("OMNISCIENT_C4D_TIMELINE_POLL_INTERVAL", "0.25"))
        except (TypeError, ValueError):
            interval = 0.25
        self._timeline_snapshot_interval_s = max(0.1, interval)

        self.pairing_info: Optional[PairingInfo] = None

        helper_path = self._resolve_helper_executable()
        self.control_udp_port = int(
            os.environ.get("OMNISCIENT_C4D_CONTROL_UDP_PORT", str(DEFAULT_CONTROL_UDP_PORT))
        )
        self.to_ios_udp_port = int(
            os.environ.get("OMNISCIENT_C4D_TO_IOS_UDP_PORT", str(DEFAULT_TO_IOS_UDP_PORT))
        )
        self.auto_open_qr = os.environ.get("OMNISCIENT_C4D_AUTO_OPEN_QR", "1").lower() not in (
            "0",
            "false",
            "no",
        )

        self.signaling = LocalSignalingServer(
            preferred_port=int(os.environ.get("OMNISCIENT_C4D_SIGNALING_PORT", "8787"))
        )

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

        control_only = os.environ.get("OMNISCIENT_C4D_CONTROL_ONLY", "0").lower() not in (
            "0",
            "false",
            "no",
        )
        if control_only:
            self.session.config.viewport_enabled = False
            self.session.config.depth_enabled = False

        if "OMNISCIENT_C4D_TARGET_FPS" in os.environ:
            try:
                self.session.config.target_fps = max(1, int(os.environ.get("OMNISCIENT_C4D_TARGET_FPS", "30")))
            except (TypeError, ValueError):
                self.session.config.target_fps = 30

        if "OMNISCIENT_C4D_VIEWPORT_ENABLED" in os.environ:
            self.session.config.viewport_enabled = os.environ.get("OMNISCIENT_C4D_VIEWPORT_ENABLED", "0").lower() in (
                "1",
                "true",
                "yes",
                "on",
            )
        if "OMNISCIENT_C4D_DEPTH_ENABLED" in os.environ:
            self.session.config.depth_enabled = os.environ.get("OMNISCIENT_C4D_DEPTH_ENABLED", "0").lower() in (
                "1",
                "true",
                "yes",
                "on",
            )

        self.state_publisher.register_sink(self._send_state_to_helper_udp)
        self._register_control_handlers()

    @staticmethod
    def _resolve_helper_executable() -> str:
        explicit = os.environ.get("OMNISCIENT_HELPER_BIN")
        if explicit:
            return explicit

        helper_dir = discover_helper_dir()
        if helper_dir:
            launch = os.path.join(helper_dir, "scripts", "launch.sh")
            if os.path.exists(launch):
                return launch
        return "omniscient-helper"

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
        elif msg_type == "playerReady":
            response = self.helper_control.request_keyframe(timeout_s=1.0)
            if not response or not response.success:
                self.diagnostics.increment("keyframe_request_failures")

    def _apply_stream_config(self, payload: Dict[str, Any]) -> None:
        current = self.session.config
        cfg = StreamConfig.from_dict(current.to_dict())

        resolution = str(payload.get("resolution", "")).strip().lower()
        aspect = self._parse_aspect_ratio(payload.get("aspectRatio", payload.get("aspect_ratio")))
        fps_value = payload.get("fps", payload.get("target_fps", payload.get("targetFps")))
        if fps_value is not None:
            cfg.target_fps = max(1, min(self._safe_int(fps_value, cfg.target_fps), 120))

        requested_w = self._safe_int(payload.get("width"), 0)
        requested_h = self._safe_int(payload.get("height"), 0)
        if requested_w > 0 and requested_h > 0:
            cfg.width, cfg.height = self._fit_dimensions_to_slot(requested_w, requested_h)
        elif resolution or aspect is not None:
            if not resolution:
                resolution = self._infer_resolution_preset(cfg.width, cfg.height)
            ratio = (
                float(aspect)
                if aspect is not None
                else (float(cfg.width) / float(cfg.height) if cfg.height > 0 else (16.0 / 9.0))
            )
            cfg.width, cfg.height = self._resolve_stream_dimensions(resolution, ratio)

        try:
            self.session.configure_session(cfg)
            if self.session.status.phase == SessionPhase.RUNNING:
                self.helper_control.request_keyframe(timeout_s=1.0)
            self.diagnostics.record(
                "info",
                "control",
                "Applied stream config",
                {
                    "resolution": resolution,
                    "aspectRatio": aspect,
                    "fps": cfg.target_fps,
                    "width": cfg.width,
                    "height": cfg.height,
                },
            )
        except Exception:
            logger.exception("Failed applying config payload: %s", payload)

    @staticmethod
    def _safe_int(value: Any, default: int = 0) -> int:
        try:
            return int(round(float(value)))
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _parse_aspect_ratio(value: Any) -> Optional[float]:
        if value is None:
            return None
        try:
            raw = str(value).strip().lower()
        except Exception:
            return None
        if not raw:
            return None
        if ":" in raw:
            try:
                lhs, rhs = raw.split(":", 1)
                w = float(lhs.strip())
                h = float(rhs.strip())
                if not math.isfinite(w) or not math.isfinite(h) or w <= 0.0 or h <= 0.0:
                    return None
                return float(w / h)
            except Exception:
                return None
        try:
            ratio = float(raw.replace(",", "."))
            if not math.isfinite(ratio) or ratio <= 0.0:
                return None
            return ratio
        except Exception:
            return None

    @staticmethod
    def _infer_resolution_preset(width: int, height: int) -> str:
        short_edge = max(2, min(int(width), int(height)))
        presets = (360, 540, 720, 1080)
        closest = min(presets, key=lambda value: abs(value - short_edge))
        return "{0}p".format(closest)

    @staticmethod
    def _fit_dimensions_to_slot(width: int, height: int) -> tuple[int, int]:
        w = max(2, int(width))
        h = max(2, int(height))
        max_payload = max(4, SLOT_PAYLOAD_CAPACITY - 1024)
        max_pixels = max(1, max_payload // 4)  # RGBA only, depth disabled for M2.

        pixels = w * h
        if pixels > max_pixels:
            scale = math.sqrt(float(max_pixels) / float(max(1, pixels)))
            w = max(2, int(float(w) * scale))
            h = max(2, int(float(h) * scale))

        if w % 2 != 0:
            w -= 1
        if h % 2 != 0:
            h -= 1
        return max(2, w), max(2, h)

    @classmethod
    def _resolve_stream_dimensions(cls, resolution: str, aspect_ratio: float) -> tuple[int, int]:
        preset = str(resolution or "").strip().lower()
        if preset in ("sd", "540", "540p"):
            preset = "540p"
        elif preset in ("hd", "1080", "1080p"):
            preset = "1080p"
        elif preset in ("4k", "2160", "2160p"):
            preset = "2160p"
        elif preset not in ("360p", "540p", "720p", "1080p", "2160p"):
            preset = "720p"

        base_short = {
            "2160p": 2160,
            "1080p": 1080,
            "720p": 720,
            "540p": 540,
            "360p": 360,
        }.get(preset, 720)

        aspect = float(aspect_ratio or (16.0 / 9.0))
        if not math.isfinite(aspect) or aspect <= 0.0:
            aspect = 16.0 / 9.0

        if aspect >= 1.0:
            h = int(base_short)
            w = int(round(float(h) * aspect))
        else:
            w = int(base_short)
            h = int(round(float(w) / max(aspect, 1e-6)))

        return cls._fit_dimensions_to_slot(w, h)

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

    def _resolve_signaling_url(self, explicit_signaling_url: Optional[str]) -> str:
        if explicit_signaling_url:
            return explicit_signaling_url

        env_url = os.environ.get("OMNISCIENT_SIGNALING_URL")
        if env_url:
            return env_url

        use_local = os.environ.get("OMNISCIENT_C4D_USE_LOCAL_SIGNALING", "1").lower() not in (
            "0",
            "false",
            "no",
        )
        if use_local:
            local = self.signaling.ensure_running()
            if local:
                return local

        return DEFAULT_SIGNALING_URL

    def start_stream(self, signaling_url: Optional[str] = None, session_id: Optional[str] = None) -> bool:
        with self._lock:
            if self.is_running():
                return True
            self.pairing_info = None

            resolved_session = (session_id or os.environ.get("OMNISCIENT_SESSION_ID") or "").strip()
            if not resolved_session:
                resolved_session = make_session_id("c4d")
                os.environ["OMNISCIENT_SESSION_ID"] = resolved_session

            resolved_signaling = self._resolve_signaling_url(signaling_url).strip()
            if not resolved_signaling:
                resolved_signaling = DEFAULT_SIGNALING_URL

            self.session.config.signaling_url = resolved_signaling
            self.session.config.session_id = resolved_session

            self.helper_process.config.signaling_url = resolved_signaling
            self.helper_process.config.session_id = resolved_session
            self._apply_ice_allow_ip_hint(resolved_signaling)

            ok = self.session.start_session(
                signaling_url=resolved_signaling,
                session_id=resolved_session,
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
            self._start_capture_pump_locked()

            self.pairing_info = create_pairing_info(
                session_id=resolved_session,
                signaling_url=resolved_signaling,
            )
            self.diagnostics.record(
                "info",
                "pairing",
                "Pairing URL generated",
                {"pairing_url": self.pairing_info.pairing_url},
            )
            self._maybe_open_pairing_qr()

            self._webrtc_connected_once = False
            self._webrtc_disconnected_since = 0.0
            self._last_reconnect_request_ts = 0.0
            self._last_ready_poll_ts = 0.0
            self._last_timeline_snapshot_ts = 0.0
            self._ready_state = None
            self._post_main_thread_event()

            self.diagnostics.record("info", "runtime", "Stream runtime started")
            return True

    def _apply_ice_allow_ip_hint(self, signaling_url: str) -> None:
        try:
            parsed = urllib.parse.urlparse(signaling_url)
            host = (parsed.hostname or "").strip()
            if not host:
                self.helper_process.config.env_overrides.pop("OMNISCIENT_HELPER_ICE_ALLOW_IPS", None)
                return
            try:
                import ipaddress

                ip = ipaddress.ip_address(host)
                if ip.is_private or ip.is_loopback or ip.is_link_local:
                    self.helper_process.config.env_overrides["OMNISCIENT_HELPER_ICE_ALLOW_IPS"] = host
                    return
            except ValueError:
                pass
            self.helper_process.config.env_overrides.pop("OMNISCIENT_HELPER_ICE_ALLOW_IPS", None)
        except Exception:
            self.helper_process.config.env_overrides.pop("OMNISCIENT_HELPER_ICE_ALLOW_IPS", None)

    def stop_stream(self) -> bool:
        with self._lock:
            self._stop_threads_locked()
            ok = self.session.stop_session()
            self._ready_state = None
            self._webrtc_connected_once = False
            self._webrtc_disconnected_since = 0.0
            self.pairing_info = None

            if self._to_ios_socket is not None:
                try:
                    self._to_ios_socket.close()
                finally:
                    self._to_ios_socket = None

            self.diagnostics.record("info", "runtime", "Stream runtime stopped")
            self._post_main_thread_event()
            return ok

    def pause_stream(self) -> bool:
        ok = self.session.pause_session()
        if ok:
            self.diagnostics.record("info", "runtime", "Stream paused")
            self._post_main_thread_event()
        return ok

    def resume_stream(self) -> bool:
        ok = self.session.resume_session()
        if ok:
            self.helper_control.request_keyframe(timeout_s=1.0)
            self.diagnostics.record("info", "runtime", "Stream resumed")
            self._post_main_thread_event()
        return ok

    def request_keyframe(self) -> bool:
        response = self.helper_control.request_keyframe(timeout_s=1.0)
        return bool(response and response.success)

    def is_running(self) -> bool:
        return self.session.status.phase in (SessionPhase.RUNNING, SessionPhase.PAUSED)

    def shutdown(self) -> None:
        self.stop_stream()
        self.signaling.stop()

    def get_pairing_info(self) -> Optional[Dict[str, str]]:
        if not self.pairing_info:
            return None
        return {
            "session_id": self.pairing_info.session_id,
            "signaling_url": self.pairing_info.signaling_url,
            "pairing_url": self.pairing_info.pairing_url,
            "qr_svg_path": self.pairing_info.qr_svg_path or "",
        }

    def _maybe_open_pairing_qr(self) -> None:
        if not self.auto_open_qr or not self.pairing_info or not self.pairing_info.qr_svg_path:
            return
        path = os.path.abspath(self.pairing_info.qr_svg_path)
        if path == self._last_qr_opened_path:
            return
        self._last_qr_opened_path = path
        try:
            webbrowser.open("file://{0}".format(path))
        except Exception:
            self.diagnostics.increment("pairing_qr_open_errors")

    def _start_poller_locked(self) -> None:
        if self._poll_thread and self._poll_thread.is_alive():
            return
        self._poll_stop.clear()
        self._poll_thread = threading.Thread(target=self._poll_loop, name="omniscient-stream-poll", daemon=True)
        self._poll_thread.start()

    def _start_capture_pump_locked(self) -> None:
        if self._capture_thread and self._capture_thread.is_alive():
            return
        self._capture_thread = threading.Thread(
            target=self._capture_pump_loop,
            name="omniscient-stream-capture-pump",
            daemon=True,
        )
        self._capture_thread.start()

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
        if self._capture_thread and self._capture_thread.is_alive():
            self._capture_thread.join(timeout=1.0)

        self._udp_thread = None
        self._poll_thread = None
        self._capture_thread = None

    def _poll_loop(self) -> None:
        while not self._poll_stop.is_set():
            try:
                helper_status = self.session.poll_helper_status(timeout_s=0.2) or {}
                self._track_connection_state(helper_status)
                self._poll_ready_state()
                self._queue_periodic_timeline_snapshot()
                self._emit_status_logs(helper_status)
                self._post_main_thread_event()
            except Exception:
                logger.exception("Stream poll loop error")
            self._poll_stop.wait(0.5)

    def _capture_pump_loop(self) -> None:
        while not self._poll_stop.is_set():
            try:
                status = self.session.status
                cfg = self.session.config
                if status.phase != SessionPhase.RUNNING or not cfg.viewport_enabled:
                    self._poll_stop.wait(0.1)
                    continue

                fps = max(1, int(cfg.target_fps))
                interval = 1.0 / float(fps)
                self._post_main_thread_event()
                self._poll_stop.wait(max(0.001, min(interval, 0.1)))
            except Exception:
                logger.exception("Stream capture pump error")
                self._poll_stop.wait(0.25)

    def _queue_periodic_timeline_snapshot(self) -> None:
        if self.session.status.phase not in (SessionPhase.RUNNING, SessionPhase.PAUSED):
            return

        now = time.monotonic()
        if (now - self._last_timeline_snapshot_ts) < self._timeline_snapshot_interval_s:
            return
        self._last_timeline_snapshot_ts = now

        self.actions.queue_timeline_snapshot()
        self.diagnostics.increment("timeline_snapshots_queued")

    def _poll_ready_state(self) -> None:
        now = time.monotonic()
        if now - self._last_ready_poll_ts < 1.0:
            return
        self._last_ready_poll_ts = now

        signaling_url = self.session.status.signaling_url or self.session.config.signaling_url
        session_id = self.session.status.session_id or self.session.config.session_id
        if not signaling_url or not session_id:
            self._ready_state = None
            return

        ready = self.signaling.ready_state(signaling_url, session_id)
        if ready is None:
            return

        changed = self._ready_state is None or (self._ready_state.ready != ready.ready)
        self._ready_state = ready
        if changed:
            self.diagnostics.record("info", "pairing", "Ready state changed", {"ready": ready.ready})

    def _track_connection_state(self, helper_status: Dict[str, Any]) -> None:
        webrtc_connected = bool(helper_status.get("webrtc_connected", False))

        if webrtc_connected:
            self._webrtc_connected_once = True
            self._webrtc_disconnected_since = 0.0
            return

        if not self._webrtc_connected_once:
            return

        if self._webrtc_disconnected_since <= 0.0:
            self._webrtc_disconnected_since = time.monotonic()
            return

        now = time.monotonic()
        disconnected_for = now - self._webrtc_disconnected_since
        if disconnected_for < 2.0:
            return
        if (now - self._last_reconnect_request_ts) < 5.0:
            return

        self._last_reconnect_request_ts = now
        self.state_publisher.publish_reconnect_request("webrtc_disconnected")
        self.diagnostics.record("warning", "runtime", "Published reconnect_request")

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
        self.session.capture_tick()
        self._refresh_status_ui()

    def _emit_status_logs(self, helper_status: Dict[str, Any]) -> None:
        payload = {
            "phase": self.session.status.phase.value,
            "helper_running": self.session.status.helper_running,
            "webrtc_connected": bool(helper_status.get("webrtc_connected", False)),
            "control_connected": bool(helper_status.get("control_connected", False)),
            "ready": None if self._ready_state is None else self._ready_state.ready,
        }
        signature = json.dumps(payload, sort_keys=True)
        if signature != self._last_status_signature:
            self._last_status_signature = signature
            logger.info("Omniscient stream status: %s", signature)

    def _refresh_status_ui(self) -> None:
        try:
            import c4d  # type: ignore
        except Exception:
            return

        status = self.session.status
        ready = None if self._ready_state is None else self._ready_state.ready

        if status.phase == SessionPhase.ERROR and status.last_error:
            text = "Omniscient Stream error: {0}".format(status.last_error)
        elif status.phase in (SessionPhase.RUNNING, SessionPhase.PAUSED):
            hs = status.last_helper_status or {}
            webrtc = bool(hs.get("webrtc_connected", False))
            control = bool(hs.get("control_connected", False))
            if ready is False and not webrtc:
                text = "Omniscient Stream running | waiting for iOS scan"
            elif ready is True and not webrtc:
                text = "Omniscient Stream running | iOS ready, connecting"
            else:
                text = "Omniscient Stream {0} | webrtc={1} control={2}".format(
                    status.phase.value,
                    webrtc,
                    control,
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
