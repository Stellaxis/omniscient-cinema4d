"""Application-level stream runtime singleton for Cinema 4D integration."""

from __future__ import annotations

from collections import deque
import json
import logging
import math
import os
import socket
import struct
import sys
import threading
import time
import traceback
import urllib.parse
import webbrowser
import zlib
from dataclasses import dataclass
from typing import Any, Deque, Dict, Optional

from .c4d_actions import C4DActions
from .capture_activity import CaptureActivity
from .connection_deadline import ConnectionAttemptWatchdog
from .control_router import ControlMessageRouter
from .connection_retry import ConnectionRetry
from .diagnostics import StreamDiagnostics
from .support_bundle import export_support_bundle as _export_support_bundle
from .helper_control_client import (
    DEFAULT_CONTROL_HOST,
    DEFAULT_CONTROL_PORT,
    DEFAULT_CONTROL_TRANSPORT,
    DEFAULT_SOCKET_PATH,
    HelperControlClient,
)
from .helper_process import (
    DEFAULT_SHM_PATH,
    HelperProcess,
    HelperProcessConfig,
    find_free_loopback_port,
)
from .native_boundary import capture_experiment_config
from .models import SessionPhase, StreamConfig
from .c4d_framing import FRAMING_MESSAGE_TYPES
from .network_diagnostics import collect_pairing_reachability_diagnostics
from .pairing import (
    PairingInfo,
    all_lan_ipv4_addresses,
    create_pairing_info,
    has_usable_lan_ip,
    loopback_signaling_url,
    make_session_id,
)
from .pairing_bonjour import BonjourAdvertiser
from .phase_lock import CapturePhaseLock
from .session_manager import StreamSessionManager
from .shared_memory import SLOT_PAYLOAD_CAPACITY
from .signaling_server import LocalSignalingServer, SignalingReadyState, discover_helper_dir
from .state_publisher import StatePublisher
from .artifacts import bundled_helper
from .timeline_protocol import PROTOCOL_VERSION


logger = logging.getLogger(__name__)

OMNISCIENT_STREAM_EVENT_ID = 1063031
OMNISCIENT_DEFERRED_READ_EVENT_ID = 1063038
DEFAULT_CONTROL_UDP_PORT = 34951
DEFAULT_TO_IOS_UDP_PORT = 34952
DEFAULT_SIGNALING_URL = "https://omniscient-app.com"
LIVE_CONTROL_TYPES_WHILE_PAUSED = frozenset(
    ("cam_fps", "cam_motion", "cam_pose", "timeline", "camera_record")
)
SCAN_MESH_CHUNK_MAGIC = 0x4F4D5343  # "OMSC"
SCAN_MESH_CHUNK_VERSION = 1
SCAN_MESH_CHUNK_KIND_SCAN = 1
WEBRTC_DISCONNECT_GRACE_S = 6.0
WEBRTC_RECOVERY_CEILING_S = 15.0
CONTROL_REPAIR_PROGRESS_GRACE_S = 18.0
CONTROL_REPAIR_CEILING_S = 60.0
HELPER_ICE_RESTART_WINDOW_S = 10.0
RELISTEN_RESUME_WINDOW_S = 6.0
STARVATION_GRACE_MS = 5000

SCAN_MESH_CHUNK_HEADER_BYTES = 20
SCAN_MESH_CHUNK_MAX_COUNT = 4096


@dataclass
class DebouncedBooleanState:
    stable: Optional[bool] = None
    pending: Optional[bool] = None
    pending_since: float = 0.0

    def update(self, value: bool, now_monotonic: float, debounce_s: float) -> tuple[bool, bool]:
        incoming = bool(value)
        if self.stable is None:
            self.stable = incoming
            self.pending = None
            self.pending_since = 0.0
            return incoming, True

        if incoming == self.stable:
            self.pending = None
            self.pending_since = 0.0
            return self.stable, False

        if self.pending is None or self.pending != incoming:
            self.pending = incoming
            self.pending_since = float(now_monotonic)
            return self.stable, False

        if (now_monotonic - self.pending_since) >= max(0.0, float(debounce_s)):
            self.stable = incoming
            self.pending = None
            self.pending_since = 0.0
            return self.stable, True
        return self.stable, False


@dataclass
class MainThreadEventState:
    pending: bool = False
    handling: bool = False
    repost_requested: bool = False
    pending_since: float = 0.0
    handling_since: float = 0.0

    def mark_pending(self, now_monotonic: Optional[float] = None) -> bool:
        if self.pending:
            return False
        self.pending = True
        self.pending_since = float(time.monotonic() if now_monotonic is None else now_monotonic)
        return True

    def begin_handling(self, now_monotonic: Optional[float] = None) -> bool:
        # The currently delivered event is no longer pending.
        self.pending = False
        self.pending_since = 0.0
        if self.handling:
            self.repost_requested = True
            return False
        self.handling = True
        self.handling_since = float(time.monotonic() if now_monotonic is None else now_monotonic)
        self.repost_requested = False
        return True

    def finish_handling(self) -> bool:
        self.handling = False
        self.handling_since = 0.0
        should_repost = self.repost_requested
        self.repost_requested = False
        return should_repost

    def stale_pending(self, now_monotonic: float, max_age_s: float) -> bool:
        if max_age_s <= 0.0:
            return False
        if self.handling:
            return False
        if not self.pending or self.pending_since <= 0.0:
            return False
        return (float(now_monotonic) - self.pending_since) >= float(max_age_s)

    def clear_pending(self) -> None:
        self.pending = False
        self.pending_since = 0.0


class StreamRuntime:
    """Coordinates stream session, control routing, polling, diagnostics, and pairing."""

    def __init__(self):
        self._lock = threading.RLock()
        self._event_state_lock = threading.Lock()
        self._event_state = MainThreadEventState()
        self._capture_request_pending = False
        self._joystick_redraw_requested = False
        self._last_joystick_prime_ts = None
        self._post_draw_publish_enabled, self._deferred_read_ms, _ = capture_experiment_config()
        self._deferred_read_pending = False
        self._deferred_read_timer = None
        self._deferred_read_generation = 0
        self._early_joystick_redraw = os.environ.get("OMNISCIENT_C4D_EARLY_JOYSTICK_REDRAW") == "1"
        self._capture_activity = CaptureActivity()
        self._phase_lock = CapturePhaseLock()
        self._last_pose_recv_mono: Optional[float] = None
        self._poll_stop = threading.Event()
        self._poll_thread: Optional[threading.Thread] = None
        self._capture_thread: Optional[threading.Thread] = None
        self._udp_thread: Optional[threading.Thread] = None
        self._udp_socket: Optional[socket.socket] = None
        self._to_ios_socket: Optional[socket.socket] = None

        self._last_status_signature: Optional[str] = None
        self._last_applied_config_signature: Optional[Dict[str, Any]] = None
        self._last_status_text: str = ""
        self._helper_reachable: bool = False
        self._last_ready_poll_ts = 0.0
        self._ready_state: Optional[SignalingReadyState] = None
        self._desired_running = False
        self._recovery_thread: Optional[threading.Thread] = None
        self._recovery_in_progress = False
        self._recovery_attempt = 0
        self._next_recovery_allowed_ts = 0.0
        self._last_recovery_reason: str = ""
        self._last_recovery_success_ts = 0.0
        self._connection_retry = ConnectionRetry()
        self._attempt_watchdog = ConnectionAttemptWatchdog()
        self._pending_recovery_reason = ""
        self._recovery_helper_status = None
        self._peer_activity_mono = 0.0

        self._control_generation = 0
        self._recovery_release_pending = False
        self._control_recovery_attempts = 0
        self._control_recovery_progress_mono = 0.0
        self._control_recovery_exhausted_since = 0.0
        self._media_pipeline_id = None
        self._media_pipeline_since = 0.0
        self._media_totals = None
        self._media_recovery_pipeline = None
        self._producer_stall_logged = False
        self._status_unknown_since = 0.0
        self._control_disconnected_since = 0.0
        self._webrtc_connected_once = False
        self._ready_since_helper_start = False
        self._resume_reconnect_until_mono = 0.0
        self._helper_stream_generation = 0
        self._webrtc_disconnected_since = 0.0
        self._ready_not_ready_since = 0.0
        self._ready_connecting_since = 0.0
        self._last_peer_session_instance = ""
        self._last_reconnect_request_ts = 0.0
        self._last_qr_opened_path: Optional[str] = None
        self._last_timeline_snapshot_ts = 0.0
        self._last_latency_report_ts = 0.0
        self._last_latency_log_ts = 0.0
        self._watchdog_suppressed_until = 0.0
        self._last_receiver_latency_metrics: Optional[Dict[str, Any]] = None
        self._last_receiver_latency_metrics_ts = 0.0
        self._receiver_report_count = 0
        self._receiver_high_latency_streak = 0
        self._last_receiver_latency_resync_ts = 0.0
        self._last_adaptive_capture_log_ts = 0.0
        self._timeline_state_send_count = 0
        self._last_timeline_state_signature: Optional[str] = None
        self._last_timeline_state_publish_ts = 0.0
        self._last_native_perf_log_ts = 0.0
        self._last_native_perf_copy_bytes = 0
        self._last_mainthread_perf_log_ts = 0.0
        self._last_mainthread_actions_applied = 0
        self._last_mainthread_backlog_reposts = 0
        self._last_mainthread_event_posts = 0
        self._last_mainthread_event_handles = 0
        self._stale_main_event_consecutive = 0
        self._last_control_udp_rx_ts = 0.0
        self._scan_mesh_message_id: Optional[int] = None
        self._scan_mesh_expected = 0
        self._scan_mesh_total_len = 0
        self._scan_mesh_parts: Dict[int, bytes] = {}
        self._scan_mesh_started_ts = 0.0
        self._clock_sync_samples_ms: Deque[float] = deque(maxlen=120)
        self._remote_paused = False
        self._effective_paused_last: Optional[bool] = None
        self._last_paused_control_drop_log_ts = 0.0

        self._helper_reachable_state = DebouncedBooleanState()
        self._webrtc_state = DebouncedBooleanState()
        self._control_state = DebouncedBooleanState()

        self._poll_interval_s = self._env_float("OMNISCIENT_C4D_STATUS_POLL_INTERVAL", 0.5, min_value=0.1)
        self._state_debounce_s = self._env_float("OMNISCIENT_C4D_STATE_DEBOUNCE", 0.75, min_value=0.0)
        self._webrtc_disconnect_grace_s = self._env_float(
            "OMNISCIENT_C4D_WEBRTC_DISCONNECT_GRACE", WEBRTC_DISCONNECT_GRACE_S, min_value=0.0
        )
        self._control_disconnect_grace_s = self._env_float(
            "OMNISCIENT_C4D_CONTROL_DISCONNECT_GRACE", CONTROL_REPAIR_PROGRESS_GRACE_S, min_value=0.0
        )
        self._status_unknown_grace_s = self._env_float(
            "OMNISCIENT_C4D_STATUS_UNKNOWN_GRACE", 10.0, min_value=0.0
        )
        self._webrtc_preconnect_ready_false_grace_s = self._env_float(
            "OMNISCIENT_C4D_WEBRTC_PRECONNECT_READY_FALSE_GRACE", 1.5, min_value=0.0
        )
        self._ready_connect_timeout_s = self._env_float(
            "OMNISCIENT_C4D_READY_CONNECT_TIMEOUT_S", 15.0, min_value=WEBRTC_RECOVERY_CEILING_S
        )
        self._reconnect_request_cooldown_s = self._env_float(
            "OMNISCIENT_C4D_RECONNECT_COOLDOWN", 5.0, min_value=0.5
        )
        self._control_udp_infer_window_s = self._env_float(
            "OMNISCIENT_C4D_CONTROL_INFER_WINDOW", 15.0, min_value=0.0
        )
        self._network_recovery_after_s = self._env_float(
            "OMNISCIENT_C4D_NETWORK_RECOVERY_AFTER", WEBRTC_RECOVERY_CEILING_S, min_value=2.0
        )
        self._latency_report_interval_s = self._env_float(
            "OMNISCIENT_C4D_LATENCY_REPORT_INTERVAL", 2.0, min_value=0.2
        )
        self._native_perf_log_interval_s = self._env_float(
            "OMNISCIENT_C4D_NATIVE_PERF_LOG_INTERVAL", 5.0, min_value=0.5
        )
        self._mainthread_perf_log_interval_s = self._env_float(
            "OMNISCIENT_C4D_MAINTHREAD_PERF_LOG_INTERVAL", 5.0, min_value=0.5
        )
        self._capture_tick_slow_warn_s = self._env_float(
            "OMNISCIENT_C4D_CAPTURE_TICK_SLOW_WARN_S", 0.35, min_value=0.0
        )
        self._capture_tick_stall_warn_s = self._env_float(
            "OMNISCIENT_C4D_CAPTURE_TICK_STALL_WARN_S", 2.0, min_value=0.2
        )
        self._capture_tick_stall_log_interval_s = self._env_float(
            "OMNISCIENT_C4D_CAPTURE_TICK_STALL_LOG_INTERVAL_S", 5.0, min_value=0.5
        )
        self._capture_tick_stall_dump_stacks = (
            str(os.environ.get("OMNISCIENT_C4D_CAPTURE_TICK_STALL_DUMP_STACKS", "1")).strip().lower()
            in ("1", "true", "yes", "on")
        )
        self._main_event_stall_s = self._env_float(
            "OMNISCIENT_C4D_MAIN_EVENT_STALL_S",
            1.0,
            min_value=0.0,
        )
        self._main_thread_action_drain_max = max(
            1,
            self._safe_int(os.environ.get("OMNISCIENT_C4D_MAINTHREAD_ACTION_DRAIN_MAX", "16"), 16),
        )
        self._continuous_redraw_enabled = (
            str(os.environ.get("OMNISCIENT_C4D_CONTINUOUS_REDRAW", "1")).strip().lower()
            in ("1", "true", "yes", "on")
        )
        self._debug_perf_logs_enabled = (
            str(os.environ.get("OMNISCIENT_C4D_DEBUG_PERF_LOGS", "0")).strip().lower()
            in ("1", "true", "yes", "on")
        )
        # C4D production capture has one 30 fps budget, including recording.
        # Keep legacy profile names for diagnostics, but never raise the sender
        # above that budget in response to a phone preference or environment.
        perf_profile = str(os.environ.get("OMNISCIENT_C4D_PERF_PROFILE", "production")).strip().lower()
        if perf_profile in ("production", "prod"):
            self._perf_profile = "production"
            profile_floor_default = 30
            profile_adaptive_capture_default = False
        else:
            self._perf_profile = "ab"
            profile_floor_default = 30
            profile_adaptive_capture_default = False

        # Allow explicit override while providing profile-appropriate defaults.
        self._target_fps_ceiling = 30
        self._target_fps_floor = min(self._target_fps_ceiling, max(
            1,
            self._safe_int(
                os.environ.get("OMNISCIENT_C4D_TARGET_FPS_FLOOR", str(profile_floor_default)),
                profile_floor_default,
            ),
        ))
        if "OMNISCIENT_C4D_ADAPTIVE_CAPTURE_RATE" not in os.environ:
            os.environ["OMNISCIENT_C4D_ADAPTIVE_CAPTURE_RATE"] = (
                "1" if profile_adaptive_capture_default else "0"
            )
        self._receiver_adaptive_capture_enabled = (
            str(
                os.environ.get(
                    "OMNISCIENT_C4D_RECEIVER_ADAPTIVE_CAPTURE",
                    "1" if profile_adaptive_capture_default else "0",
                )
            )
            .strip()
            .lower()
            in ("1", "true", "yes", "on")
        )
        self._receiver_adaptive_capture_headroom_fps = self._env_float(
            "OMNISCIENT_C4D_RECEIVER_ADAPTIVE_HEADROOM_FPS", 2.0, min_value=0.0
        )
        self._receiver_adaptive_capture_min_fps = self._env_float(
            "OMNISCIENT_C4D_RECEIVER_ADAPTIVE_MIN_FPS", 20.0, min_value=1.0
        )
        self._receiver_adaptive_capture_min_delta_fps = self._env_float(
            "OMNISCIENT_C4D_RECEIVER_ADAPTIVE_MIN_DELTA_FPS", 3.0, min_value=0.0
        )
        self._receiver_adaptive_capture_metrics_stale_s = self._env_float(
            "OMNISCIENT_C4D_RECEIVER_ADAPTIVE_METRICS_STALE_S", 3.0, min_value=0.0
        )
        self._receiver_adaptive_capture_log_interval_s = self._env_float(
            "OMNISCIENT_C4D_RECEIVER_ADAPTIVE_LOG_INTERVAL_S", 5.0, min_value=0.5
        )
        self._receiver_latency_resync_cooldown_s = self._env_float(
            "OMNISCIENT_C4D_RECEIVER_RESYNC_COOLDOWN_S", 10.0, min_value=0.0
        )
        self._direct_native_capture_pump = (
            str(os.environ.get("OMNISCIENT_C4D_DIRECT_NATIVE_CAPTURE_PUMP", "0")).strip().lower()
            in ("1", "true", "yes", "on")
        )
        self._stream_overlay_suppress = (
            str(os.environ.get("OMNISCIENT_C4D_STREAM_OVERLAY_SUPPRESS", "0")).strip().lower()
            in ("1", "true", "yes", "on")
        )
        self._capture_watchdog_lock = threading.Lock()
        self._capture_tick_in_progress = False
        self._capture_tick_started_ts = 0.0
        self._capture_tick_last_stall_log_ts = 0.0
        self._capture_tick_last_thread_id: Optional[int] = None
        self._capture_suspended_until = 0.0
        self._viewport_switch_refresh_timer: Optional[threading.Timer] = None
        self._viewport_switch_capture_suspend_s = self._env_float(
            "OMNISCIENT_C4D_VIEWPORT_SWITCH_CAPTURE_SUSPEND_S",
            0.12,
            min_value=0.0,
        )
        self._viewport_switch_capture_idle_wait_s = self._env_float(
            "OMNISCIENT_C4D_VIEWPORT_SWITCH_CAPTURE_IDLE_WAIT_S",
            0.05,
            min_value=0.0,
        )
        self._record_start_capture_suspend_s = self._env_float(
            "OMNISCIENT_C4D_RECORD_START_CAPTURE_SUSPEND_S", 0.02, min_value=0.0,
        )
        self._viewport_switch_refresh_delay_s = self._env_float(
            "OMNISCIENT_C4D_VIEWPORT_SWITCH_REFRESH_DELAY_S",
            0.02,
            min_value=0.0,
        )
        self._last_main_event_handled_ts = 0.0
        self._max_stream_short_edge = max(
            0,
            self._safe_int(os.environ.get("OMNISCIENT_C4D_MAX_SHORT_EDGE", "1280"), 1280),
        )
        try:
            interval = float(os.environ.get("OMNISCIENT_C4D_TIMELINE_POLL_INTERVAL", "0.033"))
        except (TypeError, ValueError):
            interval = 0.033
        self._timeline_snapshot_interval_s = max(0.033, interval)
        try:
            recording_interval = float(
                os.environ.get("OMNISCIENT_C4D_RECORDING_TIMELINE_POLL_INTERVAL", "0.25")
            )
        except (TypeError, ValueError):
            recording_interval = 0.25
        self._recording_timeline_snapshot_interval_s = max(0.1, recording_interval)
        try:
            unchanged_publish_interval = float(
                os.environ.get("OMNISCIENT_C4D_TIMELINE_UNCHANGED_PUBLISH_INTERVAL", "1.0")
            )
        except (TypeError, ValueError):
            unchanged_publish_interval = 1.0
        self._timeline_unchanged_publish_interval_s = max(0.0, unchanged_publish_interval)

        self.pairing_info: Optional[PairingInfo] = None

        helper_path = self._resolve_helper_executable()
        logger.debug("Resolved helper executable: %s", helper_path)
        self.control_udp_port = int(
            os.environ.get("OMNISCIENT_C4D_CONTROL_UDP_PORT", str(DEFAULT_CONTROL_UDP_PORT))
        )
        self.to_ios_udp_port = int(
            os.environ.get("OMNISCIENT_C4D_TO_IOS_UDP_PORT", str(DEFAULT_TO_IOS_UDP_PORT))
        )
        self.auto_open_qr = os.environ.get("OMNISCIENT_C4D_AUTO_OPEN_QR", "0").lower() not in (
            "0",
            "false",
            "no",
        )

        self.signaling = LocalSignalingServer(
            preferred_port=int(os.environ.get("OMNISCIENT_C4D_SIGNALING_PORT", "8787"))
        )
        self.bonjour = BonjourAdvertiser()
        self._last_lan_refresh_ts = 0.0

        control_transport = (
            os.environ.get("OMNISCIENT_C4D_CONTROL_TRANSPORT", DEFAULT_CONTROL_TRANSPORT).strip().lower()
            or DEFAULT_CONTROL_TRANSPORT
        )
        control_host = os.environ.get("OMNISCIENT_C4D_CONTROL_HOST", DEFAULT_CONTROL_HOST).strip() or DEFAULT_CONTROL_HOST
        control_port = self._safe_int(os.environ.get("OMNISCIENT_C4D_CONTROL_PORT", str(DEFAULT_CONTROL_PORT)), DEFAULT_CONTROL_PORT)
        if control_transport == "tcp":
            control_port = find_free_loopback_port(control_port, host=control_host)

        process_config = HelperProcessConfig(
            executable_path=helper_path,
            shared_memory_path=os.environ.get("OMNISCIENT_C4D_SHM_PATH", DEFAULT_SHM_PATH),
            socket_path=os.environ.get("OMNISCIENT_C4D_HELPER_SOCKET", DEFAULT_SOCKET_PATH),
            control_transport=control_transport,
            control_host=control_host,
            control_port=control_port,
            tcp_port=int(os.environ.get("OMNISCIENT_C4D_HELPER_TCP_PORT", "8765")),
            log_level=os.environ.get("OMNISCIENT_C4D_HELPER_LOG_LEVEL", "info"),
            use_webrtc=True,
        )
        process_config.env_overrides.update(
            {
                "OMNISCIENT_HELPER_CONTROL_UDP": "127.0.0.1:{0}".format(self.control_udp_port),
                "OMNISCIENT_BLENDER_TO_IOS_UDP": str(self.to_ios_udp_port),
                "OMNISCIENT_REMOTE_APP": "c4d",
            }
        )

        self.diagnostics = StreamDiagnostics()
        self.state_publisher = StatePublisher()
        self.actions = C4DActions(state_callback=self._publish_state)
        self.actions.control_sender_callback = lambda: self._last_peer_session_instance
        self.actions.record_start_finished_callback = self._finish_camera_record_transition
        self.router = ControlMessageRouter()
        self.helper_process = HelperProcess(process_config)
        self.helper_control = HelperControlClient(
            socket_path=process_config.socket_path,
            control_transport=process_config.effective_control_transport(),
            control_host=process_config.control_host,
            control_port=process_config.control_port,
        )
        self.session = StreamSessionManager(
            helper_process=self.helper_process,
            helper_control=self.helper_control,
            control_router=self.router,
            state_publisher=self.state_publisher,
            diagnostics=self.diagnostics,
        )

        self._control_only_mode = os.environ.get("OMNISCIENT_C4D_CONTROL_ONLY", "0").lower() not in (
            "0",
            "false",
            "no",
        )
        if self._control_only_mode:
            self.session.config.viewport_enabled = False
            self.session.config.depth_enabled = False

        if "OMNISCIENT_C4D_TARGET_FPS" in os.environ:
            try:
                self.session.config.target_fps = max(1, int(os.environ.get("OMNISCIENT_C4D_TARGET_FPS", "30")))
            except (TypeError, ValueError):
                self.session.config.target_fps = 30
        self.session.config.target_fps = min(self._target_fps_ceiling,
                                           max(int(self._target_fps_floor), int(self.session.config.target_fps)))
        self.actions.set_target_fps(self.session.config.target_fps)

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
        if "OMNISCIENT_C4D_LATENCY_TELEMETRY_ENABLED" in os.environ:
            self.session.config.latency_telemetry_enabled = (
                os.environ.get("OMNISCIENT_C4D_LATENCY_TELEMETRY_ENABLED", "0").lower()
                in ("1", "true", "yes", "on")
            )
        self.actions.set_latency_telemetry_enabled(self.session.config.latency_telemetry_enabled)
        self.session.viewport_capture.set_latency_telemetry_enabled(self.session.config.latency_telemetry_enabled)
        self.session.config.width, self.session.config.height = self._fit_dimensions_to_slot(
            self.session.config.width,
            self.session.config.height,
            include_depth=self.session.config.depth_enabled,
        )
        self.session.config.width, self.session.config.height = self._cap_dimensions_for_performance(
            self.session.config.width,
            self.session.config.height,
            include_depth=self.session.config.depth_enabled,
        )

        self.state_publisher.register_sink(self._send_state_to_helper_udp)
        self._register_control_handlers()

    @staticmethod
    def _resolve_helper_executable() -> str:
        explicit = os.environ.get("OMNISCIENT_HELPER_BIN")
        if explicit:
            return explicit

        packaged = bundled_helper()
        if packaged:
            return packaged

        helper_dir = discover_helper_dir()
        if helper_dir:
            release_bin = os.path.join(helper_dir, "target", "release", "omniscient-helper")
            if os.path.isfile(release_bin):
                return release_bin
            launch = os.path.join(helper_dir, "scripts", "launch.sh")
            if os.path.exists(launch):
                return launch
        return "omniscient-helper"

    def _reset_scan_mesh_reassembly(self) -> None:
        self._scan_mesh_message_id = None
        self._scan_mesh_expected = 0
        self._scan_mesh_total_len = 0
        self._scan_mesh_parts = {}
        self._scan_mesh_started_ts = 0.0

    def _decode_scan_payload_bytes(self, compressed: bytes) -> bool:
        try:
            try:
                decoded = zlib.decompress(compressed, -zlib.MAX_WBITS)
            except Exception:
                decoded = zlib.decompress(compressed)
            payload = json.loads(decoded.decode("utf-8", errors="ignore"))
        except Exception as exc:
            logger.warning("VirtualCamera mesh decode error: %s", exc)
            return False

        if isinstance(payload, dict):
            payload.setdefault("type", "scan")
            handled = self.session.handle_control_message(payload)
        elif isinstance(payload, list):
            handled = self.session.handle_control_message({"type": "scan", "scans": payload})
        else:
            handled = False

        if handled:
            self._last_control_udp_rx_ts = time.monotonic()
        return bool(handled)

    def _handle_scan_mesh_packet(self, data: bytes) -> bool:
        if len(data) < SCAN_MESH_CHUNK_HEADER_BYTES:
            return False

        try:
            magic, version, kind, message_id, total_len, chunk_size, chunk_index, chunk_count = struct.unpack(
                ">IBBIIHHH",
                data[:SCAN_MESH_CHUNK_HEADER_BYTES],
            )
        except Exception:
            return False

        if magic != SCAN_MESH_CHUNK_MAGIC or version != SCAN_MESH_CHUNK_VERSION or kind != SCAN_MESH_CHUNK_KIND_SCAN:
            return False
        if chunk_count <= 0 or chunk_count > SCAN_MESH_CHUNK_MAX_COUNT or chunk_index >= chunk_count:
            return False
        if chunk_size <= 0 or total_len <= 0 or total_len > (chunk_size * chunk_count):
            return False

        payload_chunk = data[SCAN_MESH_CHUNK_HEADER_BYTES:]
        if len(payload_chunk) > chunk_size:
            return False
        if chunk_index + 1 < chunk_count and len(payload_chunk) != chunk_size:
            return False

        now = time.monotonic()
        if self._scan_mesh_message_id != message_id:
            self._scan_mesh_message_id = int(message_id)
            self._scan_mesh_expected = int(chunk_count)
            self._scan_mesh_total_len = int(total_len)
            self._scan_mesh_parts = {}
            self._scan_mesh_started_ts = now
        elif chunk_count != self._scan_mesh_expected or total_len != self._scan_mesh_total_len:
            self._scan_mesh_expected = int(chunk_count)
            self._scan_mesh_total_len = int(total_len)
            self._scan_mesh_parts = {}
            self._scan_mesh_started_ts = now

        self._scan_mesh_parts[int(chunk_index)] = payload_chunk
        if len(self._scan_mesh_parts) < self._scan_mesh_expected:
            if (now - self._scan_mesh_started_ts) > 1.0:
                self._reset_scan_mesh_reassembly()
            return True

        try:
            combined = b"".join(self._scan_mesh_parts[idx] for idx in range(self._scan_mesh_expected))
            if len(combined) != self._scan_mesh_total_len:
                return False
            return self._decode_scan_payload_bytes(combined)
        finally:
            self._reset_scan_mesh_reassembly()

    def _register_control_handlers(self) -> None:
        handled_types = (
            "cam_motion",
            "cam_pose",
            "cam_fps",
            "cam_stabilization",
            "scan_anchor_start",
            "scan",
            "timeline",
            "viewport_mode",
            "render_mode",
            "config",
            "focal_length",
            "camera_record",
            "playerReady",
            "clock_sync_ping",
            "latency_report",
            "controls_only",
            "timeline_state_request",
        ) + FRAMING_MESSAGE_TYPES
        for msg_type in handled_types:
            self.router.register_handler(msg_type, self._dispatch_action)
        self.router.register_handler("goodbye", self._handle_goodbye)

    def _dispatch_action(self, payload: Dict[str, Any]) -> None:
        with self._lock:
            token = self._extract_message_session_instance(payload)
            generation = payload.get("__control_generation", self._control_generation)
            session_id = payload.get("session_id", payload.get("sessionId"))
            if (self._recovery_in_progress or
                    (self._recovery_thread and self._recovery_thread.is_alive()) or
                    generation != self._control_generation or
                    (token and self._last_peer_session_instance and token != self._last_peer_session_instance) or
                    (session_id and self.session.status.session_id and session_id != self.session.status.session_id)):
                self.diagnostics.increment("control_messages_dropped_generation")
                return
            self._dispatch_current_action(payload)

    def _dispatch_current_action(self, payload: Dict[str, Any]) -> None:
        msg_type = str(payload.get("type", "")).strip()
        if msg_type == "timeline_state_request":
            reason = str(payload.get("reason", "requested"))[:96]
            self.actions.queue_timeline_snapshot(reason=reason, force=True)
            self._post_main_thread_event()
            return
        if msg_type == "controls_only":
            self._apply_stream_config(payload)
            self.actions.queue_timeline_snapshot(reason="controls_only", force=True)
            self._post_main_thread_event()
            return
        recv_epoch_ns = time.time_ns()
        if msg_type == "clock_sync_ping":
            self._record_clock_sync_ping(payload, recv_epoch_ns)
        if msg_type == "latency_report":
            self._record_receiver_latency_report(payload)
            self.diagnostics.increment("receiver_latency_reports_received")
            return
        if msg_type in ("cam_motion", "cam_pose", "cam_fps"):
            self._last_pose_recv_mono = time.monotonic()
        if msg_type in ("clock_sync_ping", "cam_motion", "cam_pose", "cam_fps", "timeline", "viewport_mode", "focal_length", "camera_record"):
            payload["__omniscient_recv_epoch_ns"] = int(recv_epoch_ns)
        if self._should_drop_live_control_while_paused(msg_type):
            now = time.monotonic()
            if (now - self._last_paused_control_drop_log_ts) >= 1.0:
                self._last_paused_control_drop_log_ts = now
                logger.info("Dropping live control packet while paused (type=%s)", msg_type)
            self.diagnostics.increment("control_messages_dropped_paused")
            return

        if msg_type in ("viewport_mode", "render_mode"):
            self._prepare_viewport_mode_transition(payload)
        elif msg_type == "camera_record":
            self._prepare_camera_record_transition(payload)

        if (self.session.config.latency_telemetry_enabled
                and msg_type in ("cam_fps", "cam_motion", "cam_pose")):
            self.session.viewport_capture.record_host_checkpoint(
                "hostReceive", payload.get("controlEventId", payload.get("control_event_id")), recv_epoch_ns)
        result = self.actions.dispatch(msg_type, payload)
        if not result.success:
            self.diagnostics.record("warning", "control", result.message, {"type": msg_type})
        else:
            self.diagnostics.increment("control_messages_applied")
            if msg_type == "cam_fps" and self._early_joystick_redraw:
                with self._event_state_lock:
                    self._joystick_redraw_requested = True
                self._post_main_thread_event()
            elif (msg_type in ("viewport_mode", "render_mode", "timeline", "camera_record")
                  or (msg_type in ("cam_motion", "cam_pose") and self.actions._is_recenter(payload))):
                self._post_main_thread_event()

        if msg_type == "config":
            self._apply_stream_config(payload)
        elif msg_type == "playerReady":
            response = self.helper_control.request_keyframe(timeout_s=1.0)
            if not response or not response.success:
                self.diagnostics.increment("keyframe_request_failures")

    def _handle_goodbye(self, payload: Dict[str, Any]) -> None:
        """iOS navigated away or disconnected.  Immediately restart the
        session (keeping pairing/signaling alive) so the QR code becomes
        active again without waiting for WebRTC timeout detection."""
        goodbye_session_instance = self._extract_message_session_instance(payload)
        active_session_instance = str(self._last_peer_session_instance or "").strip()
        if (
            goodbye_session_instance
            and active_session_instance
            and goodbye_session_instance != active_session_instance
        ):
            logger.info(
                "Ignoring stale goodbye from old iOS session instance (%s != %s)",
                goodbye_session_instance,
                active_session_instance,
            )
            self.diagnostics.record(
                "info",
                "runtime",
                "Ignored stale iOS goodbye",
                {
                    "goodbye_session_instance": goodbye_session_instance,
                    "active_session_instance": active_session_instance,
                },
            )
            return
        logger.info("Received goodbye from iOS; triggering immediate session recovery")
        self._publish_state("goodbye_ack", {"sessionInstanceId": goodbye_session_instance, "ts": time.time()})
        self.diagnostics.record("info", "runtime", "iOS goodbye received")
        self._suppress_watchdogs(5.0)
        self._invalidate_live_controls(reset_watermarks=True)
        self._request_session_recovery("ios_goodbye", immediate=True)

    def _suspend_capture(self, duration_s: float) -> None:
        until = time.monotonic() + max(0.0, float(duration_s))
        self._capture_suspended_until = max(float(self._capture_suspended_until), until)

    def _capture_suspended(self, now_monotonic: Optional[float] = None) -> bool:
        now = time.monotonic() if now_monotonic is None else float(now_monotonic)
        return now < float(self._capture_suspended_until)

    def _wait_for_capture_idle(self, timeout_s: float) -> bool:
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        while True:
            with self._capture_watchdog_lock:
                in_progress = bool(self._capture_tick_in_progress)
            if not in_progress:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.005)

    def _prepare_viewport_mode_transition(self, payload: Dict[str, Any]) -> None:
        mode = str(payload.get("mode", "")).strip().lower()
        if mode not in ("camera", "viewport"):
            return
        self._reset_receiver_adaptive_state("viewport_mode_switch")
        suspend_s = float(self._viewport_switch_capture_suspend_s)
        wait_s = float(self._viewport_switch_capture_idle_wait_s)
        if suspend_s > 0.0:
            self._suspend_capture(suspend_s)
            suspend_ms = max(1, int(round(suspend_s * 1000.0)))
            if not self.session.suspend_native_capture_for_ms(suspend_ms):
                logger.warning(
                    "Viewport mode switch could not suspend native capture bridge "
                    "(mode=%s duration_ms=%d).",
                    mode,
                    suspend_ms,
                )
        if wait_s > 0.0 and not self._wait_for_capture_idle(wait_s):
            logger.warning(
                "Viewport mode switch proceeding while capture tick is still active "
                "(mode=%s wait_ms=%.0f).",
                mode,
                wait_s * 1000.0,
            )
        if suspend_s > 0.0:
            self._suspend_capture(suspend_s)
            self._schedule_viewport_switch_refresh(suspend_s + float(self._viewport_switch_refresh_delay_s))

    def _prepare_camera_record_transition(self, payload: Dict[str, Any]) -> None:
        action = str(payload.get("action", "")).strip().lower()
        if action != "start":
            return
        suspend_s = float(self._record_start_capture_suspend_s)
        wait_s = float(self._viewport_switch_capture_idle_wait_s)
        if suspend_s > 0.0:
            self._suspend_capture(suspend_s)
            suspend_ms = max(1, int(round(suspend_s * 1000.0)))
            if not self.session.suspend_native_capture_for_ms(suspend_ms):
                logger.warning(
                    "Camera record start could not suspend native capture bridge "
                    "(action=%s duration_ms=%d).",
                    action,
                    suspend_ms,
                )
        if wait_s > 0.0 and not self._wait_for_capture_idle(wait_s):
            logger.warning(
                "Camera record start proceeding while capture tick is still active "
                "(wait_ms=%.0f).",
                wait_s * 1000.0,
            )

    def _finish_camera_record_transition(self) -> None:
        # Run after the main-thread record setup/redraw, not on packet receipt:
        # give the viewport encoders a short settling interval. Reusing the
        # full viewport/camera switch's 120 ms guard dropped four video frames.
        suspend_s = float(self._record_start_capture_suspend_s)
        if suspend_s > 0.0:
            self._suspend_capture(suspend_s)
            self.session.suspend_native_capture_for_ms(max(1, int(round(suspend_s * 1000))))

    def _schedule_viewport_switch_refresh(self, delay_s: float) -> None:
        delay = max(0.0, float(delay_s))
        existing = self._viewport_switch_refresh_timer
        if existing is not None:
            try:
                existing.cancel()
            except Exception:
                pass
        self._viewport_switch_refresh_timer = None

        def _fire() -> None:
            self._viewport_switch_refresh_timer = None
            if self._poll_stop.is_set():
                return
            self._post_main_thread_event()
            try:
                self.request_keyframe()
            except Exception:
                pass

        timer = threading.Timer(delay, _fire)
        timer.daemon = True
        self._viewport_switch_refresh_timer = timer
        timer.start()

    def _reset_receiver_adaptive_state(self, reason: str = "") -> None:
        self._last_receiver_latency_metrics = None
        self._last_receiver_latency_metrics_ts = 0.0
        self._receiver_high_latency_streak = 0
        self._last_adaptive_capture_log_ts = 0.0
        self.diagnostics.set_counter("receiver_high_latency_streak", 0)
        self.diagnostics.set_gauge(
            "effective_capture_fps",
            max(1.0, float(getattr(self.session.config, "target_fps", 30) or 30.0)),
        )
        if reason:
            self.diagnostics.record(
                "info",
                "runtime",
                "Reset receiver adaptive capture state",
                {"reason": str(reason)},
            )

    def _apply_stream_config(self, payload: Dict[str, Any]) -> None:
        current = self.session.config
        cfg = StreamConfig.from_dict(current.to_dict())
        viewport = self._parse_bool(payload.get("viewport_enabled", payload.get("viewportEnabled")))
        controls_only = self._parse_bool(payload.get("controls_only", payload.get("controlsOnly")))
        if controls_only is None and payload.get("type") == "controls_only":
            controls_only = self._parse_bool(payload.get("enabled"))
        if controls_only is not None:
            cfg.viewport_enabled = not controls_only
        elif viewport is not None:
            cfg.viewport_enabled = viewport

        resolution = str(payload.get("resolution", "")).strip().lower()
        aspect = self._parse_aspect_ratio(payload.get("aspectRatio", payload.get("aspect_ratio")))
        fps_value = payload.get("fps", payload.get("target_fps", payload.get("targetFps")))
        if fps_value is not None:
            cfg.target_fps = max(
                int(self._target_fps_floor),
                min(self._safe_int(fps_value, cfg.target_fps), self._target_fps_ceiling),
            )
        cfg.target_fps = min(self._target_fps_ceiling, max(int(self._target_fps_floor), int(cfg.target_fps)))

        telemetry_toggle = self._parse_bool(
            payload.get("latency_telemetry_enabled", payload.get("latencyTelemetryEnabled"))
        )
        if telemetry_toggle is not None:
            cfg.latency_telemetry_enabled = telemetry_toggle

        depth_toggle = self._parse_bool(payload.get("depth_enabled", payload.get("depthEnabled")))
        if depth_toggle is not None:
            cfg.depth_enabled = depth_toggle

        depth_downscale_value = payload.get("depth_downscale", payload.get("depthDownscale"))
        if depth_downscale_value is not None:
            cfg.depth_downscale = max(1, min(self._safe_int(depth_downscale_value, cfg.depth_downscale), 8))

        requested_w = self._safe_int(payload.get("width"), 0)
        requested_h = self._safe_int(payload.get("height"), 0)
        if requested_w > 0 and requested_h > 0:
            cfg.width, cfg.height = self._fit_dimensions_to_slot(
                requested_w,
                requested_h,
                include_depth=cfg.depth_enabled,
            )
        elif resolution or aspect is not None:
            if not resolution:
                resolution = self._infer_resolution_preset(cfg.width, cfg.height)
            ratio = (
                float(aspect)
                if aspect is not None
                else (float(cfg.width) / float(cfg.height) if cfg.height > 0 else (16.0 / 9.0))
            )
            cfg.width, cfg.height = self._resolve_stream_dimensions(
                resolution,
                ratio,
                include_depth=cfg.depth_enabled,
            )
        else:
            cfg.width, cfg.height = self._fit_dimensions_to_slot(
                cfg.width,
                cfg.height,
                include_depth=cfg.depth_enabled,
            )
        cfg.width, cfg.height = self._cap_dimensions_for_performance(
            cfg.width,
            cfg.height,
            include_depth=cfg.depth_enabled,
        )
        signature = {
            "width": int(cfg.width),
            "height": int(cfg.height),
            "target_fps": int(cfg.target_fps),
            "depth_enabled": bool(cfg.depth_enabled),
            "depth_downscale": int(cfg.depth_downscale),
            "latency_telemetry_enabled": bool(cfg.latency_telemetry_enabled),
            "viewport_enabled": bool(cfg.viewport_enabled),
        }
        current_signature = {
            "width": int(current.width),
            "height": int(current.height),
            "target_fps": int(current.target_fps),
            "depth_enabled": bool(current.depth_enabled),
            "depth_downscale": int(current.depth_downscale),
            "latency_telemetry_enabled": bool(current.latency_telemetry_enabled),
            "viewport_enabled": bool(current.viewport_enabled),
        }
        if signature == current_signature:
            return
        if signature == self._last_applied_config_signature:
            return

        try:
            if not self.session.configure_session(cfg):
                self.diagnostics.increment("config_apply_failures")
                return
            self._last_applied_config_signature = signature
            self._control_only_mode = not cfg.viewport_enabled
            self.actions.set_target_fps(cfg.target_fps)
            self.actions.viewport_aspect_ratio = float(cfg.width) / max(1, cfg.height)
            self.actions.set_latency_telemetry_enabled(cfg.latency_telemetry_enabled)
            self.session.viewport_capture.set_latency_telemetry_enabled(cfg.latency_telemetry_enabled)
            if self.session.status.phase == SessionPhase.RUNNING and cfg.viewport_enabled:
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
                    "depth_enabled": cfg.depth_enabled,
                    "depth_downscale": cfg.depth_downscale,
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
    def _parse_bool(value: Any) -> Optional[bool]:
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        if isinstance(value, str):
            raw = value.strip().lower()
            if raw in ("1", "true", "yes", "on"):
                return True
            if raw in ("0", "false", "no", "off"):
                return False
        return None

    @staticmethod
    def _extract_session_instance_token(payload: Optional[Dict[str, Any]]) -> str:
        if not isinstance(payload, dict):
            return ""
        value = payload.get("sessionInstanceId")
        if value is None:
            return ""
        try:
            token = str(value).strip()
        except Exception:
            return ""
        return token

    @classmethod
    def _extract_remote_paused_from_helper_status(cls, helper_status: Optional[Dict[str, Any]]) -> bool:
        if not isinstance(helper_status, dict):
            return False
        peer = helper_status.get("peer")
        if isinstance(peer, dict):
            parsed = cls._parse_bool(peer.get("paused"))
            if parsed is not None:
                return bool(parsed)

        peer_by_role = helper_status.get("peerByRole")
        if isinstance(peer_by_role, dict):
            preferred = peer_by_role.get("answerer") or peer_by_role.get("ios")
            candidates = []
            if isinstance(preferred, dict):
                candidates.append(preferred)
            for value in peer_by_role.values():
                if isinstance(value, dict) and value is not preferred:
                    candidates.append(value)
            for candidate in candidates:
                parsed = cls._parse_bool(candidate.get("paused"))
                if parsed is not None:
                    return bool(parsed)
        return False

    def _is_effectively_paused(self) -> bool:
        return bool(self.session.status.phase == SessionPhase.PAUSED or self._remote_paused)

    def _should_drop_live_control_while_paused(self, msg_type: str) -> bool:
        if not msg_type:
            return False
        return bool(self._is_effectively_paused() and msg_type in LIVE_CONTROL_TYPES_WHILE_PAUSED)

    def _update_remote_paused_state(self, helper_status: Optional[Dict[str, Any]]) -> None:
        remote_paused = self._extract_remote_paused_from_helper_status(helper_status)
        if helper_status is not None:
            self._remote_paused = bool(remote_paused)

    def _sync_effective_pause_transition(self) -> None:
        effective_paused = self._is_effectively_paused()
        self.session.viewport_capture.set_native_capture_enabled(
            not effective_paused and self.session.config.viewport_enabled
            and self.session.status.phase == SessionPhase.RUNNING
        )
        previous = self._effective_paused_last
        if previous is None:
            self._effective_paused_last = effective_paused
            return
        if bool(previous) == bool(effective_paused):
            return

        transition_reason = "pause_enter" if effective_paused else "pause_exit"
        self.actions.clear_live_control_buffers()
        dropped_actions = self.actions.action_queue.clear()
        self.actions.queue_release_live_camera()
        self._effective_paused_last = effective_paused
        self.diagnostics.record(
            "info",
            "control",
            "Cleared live control buffers",
            {
                "reason": transition_reason,
                "dropped_actions": int(dropped_actions),
            },
        )

    @classmethod
    def _extract_ready_peer_session_instance(cls, ready_raw: Optional[Dict[str, Any]]) -> str:
        if not isinstance(ready_raw, dict):
            return ""

        peer = ready_raw.get("peer")
        if isinstance(peer, dict):
            token = cls._extract_session_instance_token(peer)
            if token:
                return token

        peer_by_role = ready_raw.get("peerByRole")
        if isinstance(peer_by_role, dict):
            preferred = peer_by_role.get("answerer") or peer_by_role.get("ios")
            if isinstance(preferred, dict):
                token = cls._extract_session_instance_token(preferred)
                if token:
                    return token
            for value in peer_by_role.values():
                if not isinstance(value, dict):
                    continue
                token = cls._extract_session_instance_token(value)
                if token:
                    return token
        return ""

    @classmethod
    def _extract_message_session_instance(cls, message: Optional[Dict[str, Any]]) -> str:
        return cls._extract_session_instance_token(message)

    @staticmethod
    def _env_float(name: str, default: float, min_value: float = 0.0) -> float:
        raw = os.environ.get(name)
        if raw is None:
            return float(default)
        try:
            value = float(raw)
            if not math.isfinite(value):
                return float(default)
            return max(float(min_value), value)
        except (TypeError, ValueError):
            return float(default)

    @staticmethod
    def _compute_recovery_backoff(attempt: int, base_s: float, max_s: float) -> float:
        idx = max(1, int(attempt))
        backoff = float(base_s) * (2.0 ** float(idx - 1))
        return min(float(max_s), max(float(base_s), backoff))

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
    def _fit_dimensions_to_slot(width: int, height: int, include_depth: bool = False) -> tuple[int, int]:
        w = max(2, int(width))
        h = max(2, int(height))
        max_payload = max(4, SLOT_PAYLOAD_CAPACITY - 1024)
        bytes_per_pixel = 8 if include_depth else 4
        max_pixels = max(1, max_payload // bytes_per_pixel)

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

    def _cap_dimensions_for_performance(
        self,
        width: int,
        height: int,
        include_depth: bool = False,
    ) -> tuple[int, int]:
        cap = int(self._max_stream_short_edge)
        if cap <= 0:
            return int(width), int(height)

        w = max(2, int(width))
        h = max(2, int(height))
        short_edge = min(w, h)
        if short_edge <= cap:
            return w, h

        scale = float(cap) / float(short_edge)
        w = max(2, int(round(float(w) * scale)))
        h = max(2, int(round(float(h) * scale)))
        return self._fit_dimensions_to_slot(w, h, include_depth=include_depth)

    @classmethod
    def _resolve_stream_dimensions(
        cls,
        resolution: str,
        aspect_ratio: float,
        include_depth: bool = False,
    ) -> tuple[int, int]:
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

        return cls._fit_dimensions_to_slot(w, h, include_depth=include_depth)

    def _send_state_to_helper_udp(self, payload: Dict[str, Any]) -> None:
        message = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        try:
            if self._to_ios_socket is None:
                self._to_ios_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._to_ios_socket.sendto(message, ("127.0.0.1", self.to_ios_udp_port))
        except OSError:
            self.diagnostics.increment("state_publish_udp_errors")

    def _publish_state(self, msg_type: str, payload: Dict[str, Any]) -> None:
        if msg_type == "presentation_framing":
            self.session.viewport_capture.set_presentation_framing(payload)
            return
        if msg_type == "host_checkpoint":
            self.session.viewport_capture.record_host_checkpoint(
                payload["stage"], payload["controlEventId"], payload["epochNs"])
            return
        if msg_type == "control_trace_applied":
            try:
                self.session.viewport_capture.update_control_trace(payload)
            except Exception:
                logger.exception("Failed updating viewport control trace")
            return
        if msg_type == "timeline_state":
            force = bool(payload.get("__force_snapshot", False))
            stable_payload = {key: value for key, value in payload.items() if key not in ("ts", "__force_snapshot", "snapshot_reason")}
            try:
                signature = json.dumps(stable_payload, sort_keys=True, separators=(",", ":"))
            except Exception:
                signature = repr(sorted(stable_payload.items()))
            now = time.monotonic()
            unchanged_interval_s = float(self._timeline_unchanged_publish_interval_s)
            if (
                not force and signature == self._last_timeline_state_signature
                and unchanged_interval_s > 0.0
                and (now - self._last_timeline_state_publish_ts) < unchanged_interval_s
            ):
                return
            self._last_timeline_state_signature = signature
            self._last_timeline_state_publish_ts = now
            self._timeline_state_send_count += 1
            telemetry_enabled = bool(
                payload.get("latency_telemetry_enabled", payload.get("latencyTelemetryEnabled", False))
            )
            self.diagnostics.set_counter("timeline_state_sent_count", self._timeline_state_send_count)
            self.diagnostics.set_counter("timeline_state_latency_telemetry_enabled", int(telemetry_enabled))
            count = self._timeline_state_send_count
            if count <= 3 or count % 60 == 0:
                logger.info(
                    "Published timeline_state #%d: frame=%s fps=%s telemetry=%s",
                    count,
                    payload.get("frame"),
                    payload.get("fps"),
                    telemetry_enabled,
                )
        enriched = dict(payload)
        enriched.pop("__force_snapshot", None)
        if msg_type == "timeline_state":
            enriched.update({
                "sequence": self._timeline_state_send_count,
                "protocolVersion": PROTOCOL_VERSION,
                "remote_app": "c4d",
                "controls_only": not self.session.config.viewport_enabled,
                "viewport_enabled": self.session.config.viewport_enabled,
                "paused": self._is_effectively_paused(),
            })
            # The iOS add-on version floor belongs to Blender. C4D advertises
            # common capabilities by protocol version and its own version separately.
            try:
                from plugin_version import PLUGIN_INFO
                enriched["pluginVersion"] = PLUGIN_INFO["version"]
            except ImportError:
                pass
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
            self._desired_running = True
            self._invalidate_live_controls(reset_watermarks=True)

            resolved_session = (session_id or os.environ.get("OMNISCIENT_SESSION_ID") or "").strip()
            if not resolved_session:
                resolved_session = make_session_id("c4d")
                os.environ["OMNISCIENT_SESSION_ID"] = resolved_session

            resolved_signaling = self._resolve_signaling_url(signaling_url).strip()
            if not resolved_signaling:
                resolved_signaling = DEFAULT_SIGNALING_URL
            owns_local_signaling = bool(self.signaling.url and resolved_signaling == self.signaling.url)
            helper_signaling = (
                self.signaling.loopback_url
                if (owns_local_signaling and self.signaling.loopback_url)
                else resolved_signaling
            )

            self.session.config.signaling_url = helper_signaling
            self.session.config.session_id = resolved_session

            self.helper_process.config.signaling_url = helper_signaling
            self.helper_process.config.session_id = resolved_session
            self._apply_ice_allow_ip_hint(resolved_signaling)

            try:
                ensured_camera = bool(self.actions.ensure_scene_camera_exists())
                if ensured_camera:
                    logger.info("Ensured Omniscient scene camera exists before stream start.")
                else:
                    logger.warning("Could not ensure Omniscient scene camera before stream start.")
            except Exception:
                logger.exception("Failed to ensure scene camera before stream start")

            ok = self.session.start_session(
                signaling_url=helper_signaling,
                session_id=resolved_session,
                config=self.session.config,
            )
            if not ok:
                self._desired_running = False
                error_message = str(self.session.status.last_error or "Failed to start stream session")
                self.diagnostics.record("error", "runtime", error_message)
                logger.error(
                    "Failed to start stream session: %s (session_id=%s signaling_url=%s helper=%s)",
                    error_message,
                    resolved_session,
                    resolved_signaling,
                    self.helper_process.config.executable_path,
                )
                return False

            # All workers share this stop event; reset it before the first starts.
            self._poll_stop.clear()
            try:
                self._start_udp_listener_locked()
            except OSError as exc:
                self.diagnostics.record(
                    "error",
                    "runtime",
                    "Failed to bind control UDP listener on 127.0.0.1:{0}".format(self.control_udp_port),
                )
                logger.error(
                    "Failed to bind control UDP listener on 127.0.0.1:%d: %s",
                    self.control_udp_port,
                    exc,
                )
                self.session.stop_session()
                return False

            self._start_poller_locked()
            self._start_capture_pump_locked()

            bonjour_active = False
            if owns_local_signaling:
                bonjour_active = bool(self.bonjour.start(resolved_session, resolved_signaling))
            self.pairing_info = create_pairing_info(
                session_id=resolved_session,
                signaling_url=resolved_signaling,
                bonjour=bonjour_active,
            )
            self.diagnostics.record(
                "info",
                "pairing",
                "Pairing URL generated",
                {"pairing_url": self.pairing_info.pairing_url},
            )
            payload_bytes = len(self.pairing_info.pairing_url.encode("utf-8", errors="ignore"))
            if self.pairing_info.qr_svg_path:
                logger.debug(
                    "Pairing QR generated (session_id=%s payload_bytes=%d svg=%s)",
                    self.pairing_info.session_id,
                    payload_bytes,
                    self.pairing_info.qr_svg_path,
                )
            else:
                logger.warning(
                    "Pairing URL generated but QR SVG missing (session_id=%s payload_bytes=%d)",
                    self.pairing_info.session_id,
                    payload_bytes,
                )
            self._maybe_open_pairing_qr()

            self._webrtc_connected_once = False
            self._webrtc_disconnected_since = 0.0
            self._ready_not_ready_since = 0.0
            self._ready_connecting_since = 0.0
            self._last_peer_session_instance = ""
            self._last_reconnect_request_ts = 0.0
            self._last_ready_poll_ts = 0.0
            self._last_timeline_snapshot_ts = 0.0
            self._ready_state = None
            self._recovery_attempt = 0
            self._connection_retry.reset()
            self._pending_recovery_reason = ""
            self._next_recovery_allowed_ts = 0.0
            self._last_recovery_reason = ""
            self._remote_paused = False
            self._effective_paused_last = None
            self._last_paused_control_drop_log_ts = 0.0
            self._reset_health_tracking()
            self._last_native_perf_log_ts = 0.0
            self._last_native_perf_copy_bytes = 0
            self._last_mainthread_perf_log_ts = time.monotonic()
            self._last_mainthread_actions_applied = self.diagnostics.get_counter("main_thread_actions_applied")
            self._last_mainthread_backlog_reposts = self.diagnostics.get_counter("main_thread_backlog_reposts")
            self._last_mainthread_event_posts = self.diagnostics.get_counter("main_thread_event_posts")
            self._last_mainthread_event_handles = self.diagnostics.get_counter("main_thread_event_handles")
            if self._stream_overlay_suppress:
                self.actions.suppress_viewport_overlays()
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
                    allowed = [host]
                    if (
                        not os.environ.get("OMNISCIENT_C4D_ADVERTISED_IP")
                        and str(os.environ.get("OMNISCIENT_C4D_MULTI_NIC_ICE", "0")).strip().lower()
                        in ("1", "true", "yes", "on")
                    ):
                        for extra in all_lan_ipv4_addresses():
                            if extra not in allowed:
                                allowed.append(extra)
                    self.helper_process.config.env_overrides["OMNISCIENT_HELPER_ICE_ALLOW_IPS"] = ",".join(allowed)
                    return
            except ValueError:
                pass
            self.helper_process.config.env_overrides.pop("OMNISCIENT_HELPER_ICE_ALLOW_IPS", None)
        except Exception:
            self.helper_process.config.env_overrides.pop("OMNISCIENT_HELPER_ICE_ALLOW_IPS", None)

    def _maybe_refresh_pairing_lan_ip(self) -> None:
        """Refresh pairing QR & Bonjour if the local LAN IP changes before connect."""
        if self._webrtc_connected_once or not self.signaling.url or self.pairing_info is None:
            return
        now = time.monotonic()
        if (now - self._last_lan_refresh_ts) < 2.0:
            return
        self._last_lan_refresh_ts = now
        refreshed_url = self.signaling.refresh_lan_url()
        if refreshed_url and refreshed_url != self.pairing_info.signaling_url:
            session_id = self.pairing_info.session_id
            bonjour_active = bool(self.bonjour.start(session_id, refreshed_url))
            self.pairing_info = create_pairing_info(
                session_id=session_id,
                signaling_url=refreshed_url,
                bonjour=bonjour_active,
            )
            self._apply_ice_allow_ip_hint(refreshed_url)
            self.diagnostics.record(
                "info",
                "pairing",
                "Refreshed pairing QR after LAN IP change",
                {"signaling_url": refreshed_url},
            )

    def get_reachability_diagnostics(self) -> Dict[str, Any]:
        return collect_pairing_reachability_diagnostics(
            app_path=sys.executable or "",
            helper_error=str(getattr(self.helper_process, "last_start_error", "") or ""),
            helper_winerror=getattr(self.helper_process, "last_start_winerror", None),
        )

    def export_support_bundle(
        self,
        output_path: Optional[str] = None,
        *,
        crash_search_roots: Optional[Any] = None,
    ) -> str:
        """Export a redacted support diagnostics ZIP with bounded C4D crash logs."""
        return _export_support_bundle(
            self,
            output_path=output_path,
            crash_search_roots=crash_search_roots,
        )

    def stop_stream(self) -> bool:
        with self._lock:
            if self._deferred_read_ms is not None:
                self._cancel_deferred_read()
            self._desired_running = False
            self._stop_threads_locked()
            self.bonjour.stop()
            self.actions.framing.reset_session()
            self._invalidate_live_controls()
            ok = self.session.stop_session()
            self._ready_state = None
            self._webrtc_connected_once = False
            self._webrtc_disconnected_since = 0.0
            self._ready_not_ready_since = 0.0
            self._ready_connecting_since = 0.0
            self._last_peer_session_instance = ""
            self._status_unknown_since = 0.0
            self._control_disconnected_since = 0.0
            self._remote_paused = False
            self._effective_paused_last = None
            self._last_paused_control_drop_log_ts = 0.0
            self.pairing_info = None
            self._reset_health_tracking()

            if self._to_ios_socket is not None:
                try:
                    self._to_ios_socket.close()
                finally:
                    self._to_ios_socket = None

            if self._stream_overlay_suppress:
                self.actions.restore_viewport_overlays()
            self.diagnostics.record("info", "runtime", "Stream runtime stopped")
            self._post_main_thread_event()
            return ok

    def pause_stream(self) -> bool:
        ok = self.session.pause_session()
        if ok:
            self._sync_effective_pause_transition()
            self.diagnostics.record("info", "runtime", "Stream paused")
            self._post_main_thread_event()
        return ok

    def resume_stream(self) -> bool:
        ok = self.session.resume_session()
        if ok:
            self._sync_effective_pause_transition()
            self.diagnostics.record("info", "runtime", "Stream resumed")
            self._post_main_thread_event()
            # Request a keyframe on a background thread after a short delay
            # so the capture pump has time to write a fresh frame to shared
            # memory before the helper encodes the I-frame.
            t = threading.Timer(0.15, self._deferred_keyframe_after_resume)
            t.daemon = True
            t.start()
        return ok

    def _deferred_keyframe_after_resume(self) -> None:
        try:
            if self.session.status.phase == SessionPhase.RUNNING:
                self.helper_control.request_keyframe(timeout_s=1.0)
        except Exception:
            pass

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

    def get_diagnostics_snapshot(self) -> Dict[str, Any]:
        snapshot = self.session.get_snapshot().to_dict()
        snapshot["diagnostics"] = self.diagnostics.snapshot()
        snapshot["health"] = {
            "desired_running": bool(self._desired_running),
            "recovery_in_progress": bool(self._recovery_in_progress),
            "recovery_attempt": int(self._recovery_attempt),
            "recovery_failures": self._connection_retry.failures,
            "recovery_waiting_reason": self._connection_retry.waiting_reason,
            "next_recovery_allowed_in_s": max(0.0, self._next_recovery_allowed_ts - time.monotonic()),
            "last_recovery_reason": self._last_recovery_reason,
            "status_unknown_since_s": (
                0.0 if self._status_unknown_since <= 0.0 else (time.monotonic() - self._status_unknown_since)
            ),
            "webrtc_disconnected_since_s": (
                0.0 if self._webrtc_disconnected_since <= 0.0 else (time.monotonic() - self._webrtc_disconnected_since)
            ),
            "control_disconnected_since_s": (
                0.0
                if self._control_disconnected_since <= 0.0
                else (time.monotonic() - self._control_disconnected_since)
            ),
        }
        return snapshot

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
        if self._viewport_switch_refresh_timer is not None:
            try:
                self._viewport_switch_refresh_timer.cancel()
            except Exception:
                pass
            self._viewport_switch_refresh_timer = None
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
        if self._recovery_thread and self._recovery_thread.is_alive():
            if self._recovery_thread.ident != threading.get_ident():
                self._recovery_thread.join(timeout=1.0)

        self._udp_thread = None
        self._poll_thread = None
        self._capture_thread = None
        self._recovery_thread = None
        self._capture_activity.set_active(False)

    def _poll_loop(self) -> None:
        while not self._poll_stop.is_set():
            # Anchor the cadence before either network request. Readiness owns
            # the first slot; status gets only the remaining deadline budget.
            deadline = time.monotonic() + (0.25 if self._webrtc_connected_once else self._poll_interval_s)
            try:
                generation = self._control_generation
                self._maybe_refresh_pairing_lan_ip()
                self._poll_ready_state()
                helper_status = self.session.poll_helper_status(
                    timeout_s=max(0.001, min(0.2, deadline - time.monotonic())))
                if generation != self._control_generation or self._recovery_in_progress:
                    self._poll_stop.wait(max(0.0, deadline - time.monotonic()))
                    continue
                self._helper_reachable = helper_status is not None
                self._update_remote_paused_state(helper_status)
                self._sync_effective_pause_transition()
                self._track_helper_health(helper_status)
                self._track_connection_state(helper_status)
                self._publish_latency_report(helper_status)
                if self._pending_recovery_reason:
                    self._request_session_recovery(self._pending_recovery_reason)
                self._queue_periodic_timeline_snapshot()
                self._monitor_capture_tick_stall()
                self._recover_stale_main_thread_event()
                self._emit_status_logs(helper_status)
                if (not self._should_pump_capture()) or self.actions.action_queue.has_items():
                    self._post_main_thread_event()
            except Exception:
                logger.exception("Stream poll loop error")
            self._poll_stop.wait(max(0.0, deadline - time.monotonic()))

    def _capture_pump_loop(self) -> None:
        try:
            self._run_capture_clock()
        finally:
            self._capture_activity.set_active(False)

    def _run_capture_clock(self) -> None:
        next_deadline = 0.0
        while not self._poll_stop.is_set():
            try:
                now = time.monotonic()
                if self._capture_suspended(now):
                    # A brief scene-transition guard is not a paused stream.
                    # Preserve the clock and wake at its expiry; the generic
                    # 50 ms idle wait can otherwise turn a 20 ms guard into a
                    # three-frame hole at record start.
                    self._poll_stop.wait(max(0.001, min(0.05, self._capture_suspended_until - now)))
                    continue
                if not self._should_pump_capture():
                    self._capture_activity.set_active(False)
                    next_deadline = 0.0
                    self._phase_lock.reset()
                    self._poll_stop.wait(0.05)
                    continue

                self._capture_activity.set_active(True)
                interval = 1.0 / max(1.0, float(self._effective_capture_fps(time.monotonic())))

                now = time.monotonic()
                if next_deadline <= 0.0:
                    next_deadline = now
                if now < next_deadline:
                    self._poll_stop.wait(max(0.001, next_deadline - now))
                    continue

                current_deadline = next_deadline
                self._monitor_capture_tick_stall()
                self._recover_stale_main_thread_event()
                self._queue_periodic_timeline_snapshot()
                if self._use_worker_native_capture():
                    if self._continuous_redraw_enabled:
                        self.actions.request_redraw(document_changed=False)
                    # Keep main-thread events flowing so redraw requests and action
                    # drains are not starved while worker-thread cached capture runs.
                    self._post_main_thread_event()
                    capture_started = time.monotonic()
                    with self._capture_watchdog_lock:
                        self._capture_tick_in_progress = True
                        self._capture_tick_started_ts = capture_started
                        self._capture_tick_last_stall_log_ts = 0.0
                        self._capture_tick_last_thread_id = threading.get_ident()
                    try:
                        self.session.capture_tick_native_cached_only(force=True)
                    finally:
                        capture_elapsed_s = max(0.0, time.monotonic() - capture_started)
                        with self._capture_watchdog_lock:
                            self._capture_tick_in_progress = False
                            self._capture_tick_started_ts = 0.0
                            self._capture_tick_last_stall_log_ts = 0.0
                            self._capture_tick_last_thread_id = None
                        if (
                            self._capture_tick_slow_warn_s > 0.0
                            and capture_elapsed_s >= self._capture_tick_slow_warn_s
                        ):
                            logger.warning(
                                "Worker capture tick was slow (%.1f ms, threshold=%.1f ms).",
                                capture_elapsed_s * 1000.0,
                                self._capture_tick_slow_warn_s * 1000.0,
                            )
                else:
                    # The pump owns the frame clock. A delayed main-thread event
                    # must not hit a second, independently phased capture gate.
                    # Coalesce missed requests rather than replaying a burst.
                    with self._event_state_lock:
                        self._capture_request_pending = True
                    self._post_main_thread_event()
                next_deadline = current_deadline + interval
                if next_deadline <= now:
                    missed = int((now - next_deadline) / interval) + 1
                    next_deadline += float(missed) * interval
                next_deadline = self._phase_lock.adjust_next_deadline(
                    now=now,
                    current_deadline=current_deadline,
                    next_deadline=next_deadline,
                    interval=interval,
                    latest_pose_recv_mono=self._last_pose_recv_mono,
                )
                # The next iteration waits directly for the next frame deadline.
                # An extra 1 ms sleep here doubles wakeups and can itself be
                # deferred past the frame budget when C4D runs in the background.
            except Exception:
                logger.exception("Stream capture pump error")
                self._poll_stop.wait(0.25)

    def _should_pump_capture(self) -> bool:
        if self._capture_suspended():
            return False
        status = self.session.status
        cfg = self.session.config
        if status.phase != SessionPhase.RUNNING or not cfg.viewport_enabled:
            return False
        if not self._helper_reachable:
            return False

        helper_status = status.last_helper_status or {}
        webrtc_connected, _control_connected = self._effective_connection_flags(helper_status)
        if webrtc_connected:
            return True

        ready = None if self._ready_state is None else self._ready_state.ready
        return bool(ready)

    def _queue_periodic_timeline_snapshot(self) -> None:
        if self.session.status.phase not in (SessionPhase.RUNNING, SessionPhase.PAUSED):
            return

        recording_playback_active = False
        if self.actions.is_recording_playback_active():
            recording_playback_active = True
            if self.actions.queue_recording_tick():
                self.diagnostics.increment("recording_ticks_queued")

        now = time.monotonic()
        snapshot_interval_s = (
            self._recording_timeline_snapshot_interval_s
            if recording_playback_active
            else self._timeline_snapshot_interval_s
        )
        if (now - self._last_timeline_snapshot_ts) < snapshot_interval_s:
            return
        self._last_timeline_snapshot_ts = now

        self.actions.queue_timeline_snapshot()
        self.diagnostics.increment("timeline_snapshots_queued")

    def _poll_ready_state(self) -> None:
        now = time.monotonic()
        self._sync_helper_stream_generation(now)
        fast_poll = self._webrtc_connected_once or self._recovery_in_progress
        interval = 0.25 if fast_poll else 1.0
        if now - self._last_ready_poll_ts < interval:
            return
        self._last_ready_poll_ts = now

        signaling_url = self.session.status.signaling_url or self.session.config.signaling_url
        session_id = self.session.status.session_id or self.session.config.session_id
        if not signaling_url or not session_id:
            self._ready_state = None
            return

        ready = self.signaling.ready_state(signaling_url, session_id, timeout_s=0.1 if fast_poll else 0.4)
        # A direct helper restart may have overlapped the readiness request.
        if self._sync_helper_stream_generation(time.monotonic()):
            return
        if ready is None:
            return

        prev_ready = None if self._ready_state is None else self._ready_state.ready
        prev_session_instance = str(self._last_peer_session_instance or "").strip()
        session_instance = self._extract_ready_peer_session_instance(ready.raw)
        if (ready.ready is False and session_instance and prev_session_instance
                and session_instance != prev_session_instance):
            return  # A previous phone session cannot tear down the current one.

        if ready.ready and session_instance and session_instance != prev_session_instance:
            # Recovery can leave the helper IDLE. Phone identity still fences
            # every retained callback, independently of the helper phase.
            with self.actions._dispatch_lock:
                self._last_peer_session_instance = session_instance
                self._invalidate_live_controls(reset_watermarks=True)

        if (
            ready.ready
            and session_instance
            and prev_session_instance
            and session_instance != prev_session_instance
            and self.session.status.phase in (SessionPhase.RUNNING, SessionPhase.PAUSED)
            and self._desired_running
        ):
            self._last_peer_session_instance = session_instance
            self._ready_not_ready_since = 0.0
            self._ready_state = ready
            self.diagnostics.record(
                "warning",
                "pairing",
                "iOS session instance changed while active; recovering",
                {
                    "previous": prev_session_instance,
                    "current": session_instance,
                },
            )
            self._last_peer_session_instance = session_instance
            self._request_session_recovery("ios_session_instance_changed", immediate=True)
            return

        changed = self._ready_state is None or (self._ready_state.ready != ready.ready)
        self._ready_state = ready
        relisten_armed = (self._webrtc_connected_once and self._ready_since_helper_start
                          and now >= self._resume_reconnect_until_mono
                          and not self._recovery_in_progress)
        if (ready.ready is False and self._connection_retry.failures
                and now >= self._resume_reconnect_until_mono and not self._recovery_in_progress):
            self._connection_retry.saw_not_ready = True
        if changed:
            self.diagnostics.record("info", "pairing", "Ready state changed", {"ready": ready.ready})

        if (prev_ready is True and ready.ready is False and relisten_armed
                and self._desired_running
                and self.session.status.phase in (SessionPhase.RUNNING, SessionPhase.PAUSED)):
            self._request_session_recovery("ready_false_reconnect_pulse", immediate=True)
            return

        if ready.ready:
            self._ready_not_ready_since = 0.0
            if (self._webrtc_connected_once and not self._recovery_in_progress
                    and now >= self._resume_reconnect_until_mono):
                self._ready_since_helper_start = True
            if session_instance:
                self._last_peer_session_instance = session_instance
        else:
            if prev_ready is True and self._ready_not_ready_since <= 0.0:
                self._ready_not_ready_since = now
            elif self._ready_not_ready_since > 0.0 and (
                self.session.status.phase in (SessionPhase.RUNNING, SessionPhase.PAUSED)
                and not self._webrtc_connected_once
                and self._desired_running
            ):
                elapsed = now - self._ready_not_ready_since
                # A ready edge is phone intent, not a second negotiation
                # watchdog. The helper owns an in-flight initial connection.
                if (self.session.status.last_helper_status or {}).get("pipeline_state") == "connecting":
                    return
                if elapsed >= self._webrtc_preconnect_ready_false_grace_s:
                    if self._watchdogs_suppressed(now):
                        return
                    self._ready_not_ready_since = now
                    self.diagnostics.record(
                        "warning",
                        "pairing",
                        "Ready=false before first WebRTC connect; recovering stale pre-connect state",
                        {
                            "elapsed_s": round(elapsed, 3),
                            "grace_s": self._webrtc_preconnect_ready_false_grace_s,
                            "previous_ready": prev_ready,
                        },
                    )
                    self._request_session_recovery("preconnect_ready_false", immediate=True)

    def _reset_relisten_tracking(self, now: float) -> None:
        self._webrtc_connected_once = False
        self._ready_since_helper_start = False
        self._ready_state = None
        self._last_ready_poll_ts = 0.0
        self._ready_not_ready_since = 0.0
        self._resume_reconnect_until_mono = now + RELISTEN_RESUME_WINDOW_S

    def _sync_helper_stream_generation(self, now: float) -> bool:
        generation = self.helper_control.stream_generation
        if generation == self._helper_stream_generation:
            return False
        self._helper_stream_generation = generation
        self._reset_relisten_tracking(now)
        return True

    def _reset_health_tracking(self, *, reconnected: bool = False) -> None:
        self._recovery_helper_status = None
        self._media_pipeline_id = None
        self._media_totals = None
        self._media_recovery_pipeline = None
        self._helper_stream_generation = self.helper_control.stream_generation
        now_mono = time.monotonic()
        self._reset_relisten_tracking(now_mono)
        watchdog = getattr(self, "_attempt_watchdog", None)
        if watchdog is not None:
            watchdog.reset(
                now=now_mono,
                pending=bool(getattr(self, "_desired_running", False)),
                reconnected=bool(reconnected),
            )
        self._status_unknown_since = 0.0
        self._control_disconnected_since = 0.0
        self._webrtc_disconnected_since = 0.0
        self._ready_not_ready_since = 0.0
        self._ready_connecting_since = 0.0
        self._control_recovery_attempts = 0
        self._control_recovery_progress_mono = 0.0
        self._control_recovery_exhausted_since = 0.0
        self._stale_main_event_consecutive = 0
        self._last_reconnect_request_ts = 0.0
        self._last_control_udp_rx_ts = 0.0
        self._watchdog_suppressed_until = 0.0
        self._clock_sync_samples_ms.clear()
        self._last_receiver_latency_metrics = None
        self._last_receiver_latency_metrics_ts = 0.0
        self._receiver_report_count = 0
        self._receiver_high_latency_streak = 0
        self._last_receiver_latency_resync_ts = 0.0
        self._last_adaptive_capture_log_ts = 0.0
        self._helper_reachable_state = DebouncedBooleanState()
        self._webrtc_state = DebouncedBooleanState()
        self._control_state = DebouncedBooleanState()

    def _effective_connection_flags(
        self,
        helper_status: Optional[Dict[str, Any]],
        now_monotonic: Optional[float] = None,
    ) -> tuple[bool, bool]:
        payload = helper_status or {}
        webrtc_connected = bool(payload.get("webrtc_connected", False))
        control_connected = bool(payload.get("control_connected", False))

        # In control-only mode, helper runtime status may not update connection flags.
        # Use recent control UDP traffic as a best-effort proof that both channels are live.
        now = time.monotonic() if now_monotonic is None else float(now_monotonic)
        if self._control_only_mode and self._last_control_udp_rx_ts > 0.0:
            active_for = now - self._last_control_udp_rx_ts
            if active_for <= self._control_udp_infer_window_s:
                control_connected = True
                webrtc_connected = True

        return webrtc_connected, control_connected

    def _invalidate_live_controls(self, *, reset_watermarks: bool = False, preserve_barriers: bool = False) -> None:
        self._control_generation += 1
        with self.actions._dispatch_lock:
            self.actions.clear_live_control_buffers(reset_watermarks=reset_watermarks, preserve_barriers=preserve_barriers)
            if preserve_barriers:
                self.actions.action_queue.clear(preserve_barriers=True)
            else:
                self.actions.action_queue.clear()
            self._recovery_release_pending = False
            try:
                self.actions.queue_release_live_camera()
            except RuntimeError:
                if not preserve_barriers:
                    raise
                # An all-authoritative FIFO has no expendable entry. Restore
                # local camera ownership once the main drain creates a slot.
                self._recovery_release_pending = True
        self._post_main_thread_event()

    def _track_media_progress(self, status: Dict[str, Any], now: float) -> None:
        progress = status.get("mediaProgress")
        pipeline_id = status.get("pipelineId")
        if not isinstance(progress, dict) or progress.get("schema") != 1 or pipeline_id is None:
            return
        if pipeline_id != self._media_pipeline_id:
            self._media_pipeline_id = pipeline_id
            self._media_pipeline_since = now
            self._media_totals = None
            self._media_recovery_pipeline = None
            self._producer_stall_logged = False
        totals = tuple(progress.get(key) for key in ("ingestFramesTotal", "encodedFramesTotal", "sentFramesTotal"))
        if not all(type(value) is int and value >= 0 for value in totals):
            return
        if self._media_totals and any(new < old for new, old in zip(totals, self._media_totals)):
            self.diagnostics.record("warning", "runtime", "Media totals regressed within pipeline", {"pipelineId": pipeline_id})
            return
        previous_totals = self._media_totals
        self._media_totals = totals
        if (progress.get("paused") is True or self._is_effectively_paused() or
                not self.session.config.viewport_enabled or not status.get("webrtc_connected") or
                status.get("pipeline_state") == "connecting" or
                self._watchdogs_suppressed(now) or self._recovery_in_progress or
                (self._recovery_thread and self._recovery_thread.is_alive())):
            return
        fresh_at = self.session.viewport_capture.last_fresh_publish_mono
        producer_fresh = bool(fresh_at > 0 and (now - fresh_at) <= STARVATION_GRACE_MS / 1000.0)
        watchdog = getattr(self, "_attempt_watchdog", None)
        if watchdog is not None and watchdog.observe_post_reconnect_video(
            status,
            now=now,
            viewport_enabled=bool(self.session.config.viewport_enabled),
            paused=False,
            producer_fresh=producer_fresh,
        ):
            if self._media_recovery_pipeline != pipeline_id:
                self.diagnostics.record(
                    "warning",
                    "runtime",
                    "Post-reconnect video failed to resume within 5s; recovering",
                    {"pipelineId": pipeline_id, "sentFramesTotal": totals[2]},
                )
                if self._request_session_recovery("post_reconnect_no_video"):
                    self._media_recovery_pipeline = pipeline_id
            return
        ages = {key: progress.get(key) for key in ("lastIngestAgeMs", "lastEncodeAgeMs", "lastSendAgeMs")}
        stalled = any((type(age) in (int, float) and math.isfinite(age) and age > STARVATION_GRACE_MS) or
                      (age is None and (now - self._media_pipeline_since) * 1000 > STARVATION_GRACE_MS)
                      for age in ages.values())
        if not stalled:
            self._producer_stall_logged = False
            send_age = ages["lastSendAgeMs"]
            if (totals[2] > 0 and type(send_age) in (int, float) and
                    math.isfinite(send_age) and 0 <= send_age <= STARVATION_GRACE_MS and
                    (previous_totals is None or totals[2] > previous_totals[2])):
                # Transport connectivity and a local start ACK cannot prove
                # encoder/sender recovery. A recent sent frame can.
                self._cancel_pending_recovery("helper_media_starvation")
                self._media_recovery_pipeline = None
                self._connection_retry.reset()
                self._recovery_attempt = 0
            return
        if not producer_fresh:
            if not self._producer_stall_logged:
                self.diagnostics.record("warning", "runtime", "Producer stalled; keeping helper pipeline", dict(ages, pipelineId=pipeline_id))
                self._producer_stall_logged = True
            return
        if self._media_recovery_pipeline != pipeline_id:
            self.diagnostics.record("warning", "runtime", "Helper media starving despite fresh producer frames", dict(ages, pipelineId=pipeline_id))
            if self._request_session_recovery("helper_media_starvation"):
                self._media_recovery_pipeline = pipeline_id

    def _track_helper_health(self, helper_status: Optional[Dict[str, Any]]) -> None:
        if (not self._desired_running or self._recovery_in_progress or
                (self._recovery_thread and self._recovery_thread.is_alive())):
            return

        phase = self.session.status.phase
        active = phase in (SessionPhase.RUNNING, SessionPhase.PAUSED, SessionPhase.ERROR, SessionPhase.STARTING)
        if not active:
            return

        now = time.monotonic()
        helper_exit_code = self.helper_process.poll()
        if helper_exit_code is not None:
            if self._watchdogs_suppressed(now):
                return
            self.diagnostics.increment("helper_process_exits")
            self.diagnostics.record(
                "error",
                "runtime",
                "Helper process exited",
                {"exit_code": helper_exit_code},
            )
            self._request_session_recovery("helper_process_exit", immediate=True)
            return

        reachable = helper_status is not None
        _, changed = self._helper_reachable_state.update(reachable, now, self._state_debounce_s)
        if changed and self._helper_reachable_state.stable is not None:
            self.diagnostics.record(
                "info",
                "runtime",
                "Helper control status reachable={0}".format(self._helper_reachable_state.stable),
            )

        if helper_status is not None and "webrtc_connected" in helper_status:
            self._recovery_helper_status = dict(helper_status)
            self._track_media_progress(helper_status, now)
            if self._status_unknown_since > 0.0:
                self.diagnostics.record("info", "runtime", "Helper status recovered")
            self._status_unknown_since = 0.0
            return

        self.diagnostics.increment("helper_status_unknown")
        # Missing telemetry starts its own watchdog, without renewing an
        # existing disconnect episode or the helper's repair progress.
        if self._status_unknown_since <= 0.0:
            self._status_unknown_since = now
            self.diagnostics.record(
                "warning",
                "runtime",
                "Helper status unavailable; waiting grace window",
                {"grace_s": self._status_unknown_grace_s},
            )
            return

        unknown_for = now - self._status_unknown_since
        if unknown_for >= self._status_unknown_grace_s:
            self._request_session_recovery("helper_status_unknown_timeout")

    def _track_connection_state(self, helper_status: Optional[Dict[str, Any]]) -> None:
        if self._recovery_in_progress or (self._recovery_thread and self._recovery_thread.is_alive()):
            return

        now = time.monotonic()
        self._sync_helper_stream_generation(now)
        if self.helper_control.stream_generation % 2:
            return  # A stop/start command is still in flight.
        if helper_status is None or "webrtc_connected" not in helper_status:
            # Only already-observed disconnects run through missing polls.
            for reason in ("webrtc_disconnected_timeout", "control_channel_timeout"):
                if self._transport_failure_due(reason, now):
                    self._request_session_recovery(reason)
                    break
            return
        self._recovery_helper_status = dict(helper_status)
        peer_age = helper_status.get("peer_last_seen_ms_ago")
        if type(peer_age) in (int, float) and math.isfinite(peer_age) and peer_age >= 0:
            self._peer_activity_mono = max(self._peer_activity_mono, now - peer_age / 1000.0)
        webrtc_connected, control_connected = self._effective_connection_flags(helper_status, now)
        ready = bool(self._ready_state is not None and self._ready_state.ready)
        pipeline_state = str(helper_status.get("pipeline_state", "")).strip().lower()
        if pipeline_state == "connecting" and not self._webrtc_connected_once:
            if self._pending_recovery_reason in ("ready_connect_timeout", "preconnect_ready_false",
                                                  "helper_status_unknown_timeout"):
                # A fresh status gives negotiation back to the helper; do not
                # execute a restart scheduled from an earlier missing status.
                self._cancel_pending_recovery(self._pending_recovery_reason)
            watchdog = getattr(self, "_attempt_watchdog", None)
            if watchdog is not None:
                attempt_verdict = watchdog.observe_connect_progress(
                    helper_status,
                    peer_instance=self._last_peer_session_instance,
                    now=now,
                )
                if attempt_verdict == "stale":
                    return
                if attempt_verdict == "expired" and not self._watchdogs_suppressed(now):
                    self.diagnostics.record(
                        "warning",
                        "runtime",
                        "WebRTC connection attempt exceeded progress deadline; recovering",
                        {"phase": watchdog.phase},
                    )
                    self._request_session_recovery("webrtc_connect_deadline_expired")
                    return
        if pipeline_state == "connect_failed" and not webrtc_connected:
            self._request_session_recovery("helper_connect_failed")
            return

        _, webrtc_changed = self._webrtc_state.update(webrtc_connected, now, self._state_debounce_s)
        if webrtc_changed:
            self.diagnostics.record("info", "runtime", "WebRTC connected={0}".format(webrtc_connected))

        _, control_changed = self._control_state.update(control_connected, now, self._state_debounce_s)
        if control_changed:
            self.diagnostics.record("info", "runtime", "Control channel connected={0}".format(control_connected))

        if helper_status.get("control_recovery_exhausted") is True and not control_connected:
            if self._control_recovery_exhausted_since <= 0.0:
                self._control_recovery_exhausted_since = now
            if now - self._control_recovery_exhausted_since >= 3.0:
                self._request_session_recovery("control_recovery_exhausted", immediate=True)
                return
        else:
            self._control_recovery_exhausted_since = 0.0
            self._cancel_pending_recovery("control_recovery_exhausted")

        if webrtc_connected:
            watchdog = getattr(self, "_attempt_watchdog", None)
            if watchdog is not None:
                watchdog.observe_connect_progress(
                    helper_status,
                    peer_instance=self._last_peer_session_instance,
                    now=now,
                )
            self._webrtc_connected_once = True
            self._webrtc_disconnected_since = 0.0
            if control_connected:
                self._control_disconnected_since = 0.0
                if self._pending_recovery_reason in ("webrtc_disconnected_timeout", "control_channel_timeout",
                        "ready_connect_timeout", "preconnect_ready_false", "helper_connect_failed",
                        "helper_status_unknown_timeout"):
                    self._cancel_pending_recovery(self._pending_recovery_reason)
        elif self._webrtc_connected_once:
            if self._webrtc_disconnected_since <= 0.0:
                self._webrtc_disconnected_since = now
                self.diagnostics.record(
                    "warning",
                    "runtime",
                    "WebRTC disconnected; waiting grace window",
                    {"grace_s": self._webrtc_disconnect_grace_s},
                )
            if (helper_status.get("control_recovery_exhausted") is not True
                    and self._transport_failure_due("webrtc_disconnected_timeout", now)):
                self._request_session_recovery("webrtc_disconnected_timeout")
                return

        if webrtc_connected and not control_connected:
            if self._control_disconnected_since <= 0.0:
                self._control_disconnected_since = now
                self.diagnostics.record(
                    "warning",
                    "runtime",
                    "Control channel disconnected; waiting grace window",
                    {"grace_s": self._control_disconnect_grace_s},
                )
            attempts = helper_status.get("control_recovery_attempts")
            maximum = helper_status.get("control_recovery_max_attempts")
            valid = (type(attempts) is int and type(maximum) is int and 0 <= attempts <= maximum and maximum > 0)
            if valid and attempts > self._control_recovery_attempts:
                self._control_recovery_progress_mono = now
            if valid:
                self._control_recovery_attempts = attempts
            if self._transport_failure_due("control_channel_timeout", now):
                self._request_session_recovery("control_channel_timeout")
                return
        else:
            self._control_disconnected_since = 0.0
            self._control_recovery_attempts = 0
            self._control_recovery_progress_mono = 0.0

        if (
            ready
            and not webrtc_connected
            and not control_connected
            and not self._webrtc_connected_once
            and pipeline_state != "connecting"
            and self._desired_running
            and self.session.status.phase in (SessionPhase.RUNNING, SessionPhase.PAUSED)
        ):
            if self._ready_connecting_since <= 0.0:
                self._ready_connecting_since = now
                self.diagnostics.record(
                    "warning",
                    "pairing",
                    "Ready=true but first transport connect is still pending",
                    {"timeout_s": self._ready_connect_timeout_s},
                )
            elif self._ready_connect_timeout_s > 0.0:
                elapsed = now - self._ready_connecting_since
                if elapsed >= max(WEBRTC_RECOVERY_CEILING_S, self._ready_connect_timeout_s):
                    if self._watchdogs_suppressed(now):
                        return
                    self._ready_connecting_since = now
                    self.diagnostics.record(
                        "warning",
                        "pairing",
                        "Ready=true but first transport connect timed out; recovering",
                        {
                            "elapsed_s": round(elapsed, 3),
                            "timeout_s": self._ready_connect_timeout_s,
                        },
                    )
                    self._request_session_recovery("ready_connect_timeout")
        else:
            self._ready_connecting_since = 0.0

    def _publish_reconnect_request(self, reason: str, now_monotonic: Optional[float] = None) -> bool:
        now = time.monotonic() if now_monotonic is None else float(now_monotonic)
        if self._recovery_in_progress or (self._recovery_thread and self._recovery_thread.is_alive()):
            return False
        if (now - self._last_reconnect_request_ts) < self._reconnect_request_cooldown_s:
            return False
        self._last_reconnect_request_ts = now
        self.state_publisher.publish_reconnect_request(reason)
        self.diagnostics.increment("reconnect_requests_published")
        self.diagnostics.record("warning", "runtime", "Published reconnect_request", {"reason": reason})
        return True

    def _cancel_pending_recovery(self, reason: str) -> None:
        if self._pending_recovery_reason != reason:
            return
        self._pending_recovery_reason = ""
        self._next_recovery_allowed_ts = 0.0
        # The canceled request never started a worker; refund that reservation
        # without erasing failures from earlier executed attempts.
        self._connection_retry.failures = max(0, self._connection_retry.failures - 1)
        self._connection_retry.waiting_reason = ""

    def _transport_failure_due(self, reason: str, now: float) -> bool:
        if reason == "webrtc_disconnected_timeout":
            if self._webrtc_disconnected_since <= 0.0:
                return False
            elapsed = now - self._webrtc_disconnected_since
            peer_age = self._peer_activity_age_s(now)
            return (elapsed >= self._network_recovery_after_s or
                    (elapsed >= self._webrtc_disconnect_grace_s and
                     not (peer_age is not None and peer_age < WEBRTC_DISCONNECT_GRACE_S)))
        if self._control_disconnected_since <= 0.0:
            return False
        status = self._recovery_helper_status or {}
        if status.get("control_recovery_exhausted") is True:
            return False  # The separate three-second exhaustion clock owns repair.
        attempts, maximum = status.get("control_recovery_attempts"), status.get("control_recovery_max_attempts")
        valid = (type(attempts) is int and type(maximum) is int and 0 < attempts <= maximum)
        fresh = (valid and not status.get("control_recovery_exhausted") and
                 now - self._control_recovery_progress_mono < CONTROL_REPAIR_PROGRESS_GRACE_S)
        elapsed = now - self._control_disconnected_since
        return (elapsed >= CONTROL_REPAIR_CEILING_S or
                (elapsed >= CONTROL_REPAIR_PROGRESS_GRACE_S and not fresh))

    def _recovery_failure_active(self, reason: str, now: float) -> bool:
        if reason == "control_recovery_exhausted":
            return (self._control_recovery_exhausted_since > 0.0
                    and now - self._control_recovery_exhausted_since >= 3.0
                    and (self._recovery_helper_status or {}).get("control_recovery_exhausted") is True)
        if reason in ("webrtc_disconnected_timeout", "control_channel_timeout"):
            return self._transport_failure_due(reason, now)
        if reason == "helper_process_exit":
            return self.helper_process.poll() is not None
        if reason == "helper_status_unknown_timeout":
            return self._status_unknown_since > 0.0 and now - self._status_unknown_since >= self._status_unknown_grace_s
        status = self._recovery_helper_status
        if status is not None and reason in ("helper_connect_failed", "ready_connect_timeout", "preconnect_ready_false"):
            webrtc, control = self._effective_connection_flags(status, now)
            return not (webrtc and control) and status.get("pipeline_state") != "connecting"
        return True

    def _request_session_recovery(self, reason: str, immediate: bool = False) -> bool:
        with self._lock:
            if not self._desired_running:
                return False
            if self._poll_stop.is_set():
                return False
            if self._recovery_in_progress:
                return False
            if self._recovery_thread and self._recovery_thread.is_alive():
                return False
            now = time.monotonic()
            identity = (str(self.session.status.session_id or self.session.config.session_id or ""),
                        str(self._last_peer_session_instance or ""))
            # Only the observed event may bypass policy, never its queued retry.
            fast_recovery = (immediate and not self._pending_recovery_reason
                             and reason in ("ready_false_reconnect_pulse", "control_recovery_exhausted"))
            new_phone = reason in ("ios_goodbye", "ios_session_instance_changed")
            if new_phone:
                self._connection_retry.reset()
            elif not fast_recovery and not self._pending_recovery_reason:
                self._connection_retry.record_failure(identity, now=now)
                self._pending_recovery_reason = str(reason)
                self._next_recovery_allowed_ts = self._connection_retry.next_attempt_mono
            # Recheck the failure on every retry, including immediately before
            # claiming a worker. A newer helper ICE attempt may now own a
            # fresh repair window even while phone proof is still pending.
            if not fast_recovery and not new_phone and not self._recovery_failure_active(self._pending_recovery_reason, now):
                self._cancel_pending_recovery(self._pending_recovery_reason)
                return False
            previous_wait = self._connection_retry.waiting_reason
            retry_ready = None if self._ready_state is None else self._ready_state.ready
            if retry_ready is False and now < self._resume_reconnect_until_mono:
                retry_ready = None  # A late pulse is not renewed phone intent.
            if not fast_recovery and not self._connection_retry.allowed(identity,
                    ready=retry_ready,
                    now=now, peer_activity_age=self._peer_activity_age_s(now)):
                if self._connection_retry.waiting_reason != previous_wait:
                    self.diagnostics.record("warning", "runtime", "Session recovery waiting", {
                        "reason": self._connection_retry.waiting_reason,
                        "failures": self._connection_retry.failures,
                    })
                return False
            if not self._connection_retry.failures:
                self._recovery_attempt = 0
            self._pending_recovery_reason = ""
            # Claim ownership before starting the thread, so another clock
            # cannot schedule a replacement before the worker begins.
            self._recovery_in_progress = True
            self._suppress_watchdogs(5.0, now_monotonic=now)

            self._last_recovery_reason = str(reason)
            self._recovery_thread = threading.Thread(
                target=self._recovery_worker,
                name="omniscient-stream-recovery",
                args=(self._last_recovery_reason,),
                daemon=True,
            )
            try:
                self._recovery_thread.start()
            except RuntimeError:
                self._recovery_in_progress = False
                self._recovery_thread = None
                self._connection_retry.record_failure(identity, now=now)
                self._pending_recovery_reason = str(reason)
                self._next_recovery_allowed_ts = self._connection_retry.next_attempt_mono
                logger.exception("Could not start session recovery worker")
                return False
            return True

    def _peer_activity_age_s(self, now: float) -> Optional[float]:
        seen = max(self._peer_activity_mono, self._last_control_udp_rx_ts)
        ages = [now - seen] if seen > 0.0 and now >= seen else []
        session_id = self.session.status.session_id or self.session.config.session_id
        signaling_age = self.signaling.peer_activity_age_s(session_id, now=now)
        if signaling_age is not None:
            ages.append(signaling_age)
        return min(ages) if ages else None

    def _recovery_worker(self, reason: str) -> None:
        with self._lock:
            if not self._desired_running:
                self._recovery_in_progress = False
                self._recovery_thread = None
                return
            self._recovery_in_progress = True
            self._recovery_attempt += 1
            attempt = self._recovery_attempt
            was_paused = self.session.status.phase == SessionPhase.PAUSED
            session_id = self.session.status.session_id or self.session.config.session_id
            signaling_url = self.session.status.signaling_url or self.session.config.signaling_url
            config = StreamConfig.from_dict(self.session.config.to_dict())

        self.diagnostics.increment("session_recovery_attempts")
        self.diagnostics.record(
            "warning",
            "runtime",
            "Attempting session recovery",
            {"reason": reason, "attempt": attempt},
        )

        success = False
        try:
            with self._lock:
                if self._desired_running:
                    self._reset_relisten_tracking(time.monotonic())
                    self._invalidate_live_controls(preserve_barriers=bool(self._last_peer_session_instance)
                        and reason not in ("ios_goodbye", "ios_session_instance_changed"))
                    self.session.stop_session()
            # Keep the existing recovery owner while the receiver replaces its
            # peer connection. No offer may be sent during the false pulse.
            if reason == "ready_false_reconnect_pulse":
                while self._desired_running and not self._poll_stop.is_set():
                    self._poll_ready_state()
                    if self._ready_state is not None and self._ready_state.ready is True:
                        break
                    self._poll_stop.wait(0.1)
            with self._lock:
                if self._desired_running and not self._poll_stop.is_set():
                    success = self.session.start_session(
                        session_id=session_id,
                        signaling_url=signaling_url,
                        config=config,
                    )
                    if success and was_paused:
                        self.session.pause_session()
        except Exception:
            logger.exception("Recovery worker failed")
            success = False

        with self._lock:
            now = time.monotonic()
            if success:
                # A local start ACK is not a successful WebRTC connection.
                # Keep the retry budget until recent sent frames prove health.
                self._next_recovery_allowed_ts = 0.0
                self._last_recovery_success_ts = now
                self._reset_health_tracking(reconnected=True)
                self.diagnostics.increment("session_recovery_success")
                self.diagnostics.record(
                    "info",
                    "runtime",
                    "Session recovery succeeded",
                    {"reason": reason},
                )
                self._post_main_thread_event()
            else:
                self._connection_retry.record_failure((str(session_id or ""),
                    str(self._last_peer_session_instance or "")), now=now)
                self._pending_recovery_reason = str(reason)
                self._next_recovery_allowed_ts = self._connection_retry.next_attempt_mono
                backoff = self._next_recovery_allowed_ts - now
                self.diagnostics.increment("session_recovery_failures")
                self.diagnostics.record(
                    "error",
                    "runtime",
                    "Session recovery failed",
                    {
                        "reason": reason,
                        "attempt": self._recovery_attempt,
                        "next_retry_s": backoff,
                    },
                )
            self._recovery_in_progress = False
            self._recovery_thread = None

    def _suppress_watchdogs(self, duration_s: float, *, now_monotonic: Optional[float] = None) -> None:
        now = time.monotonic() if now_monotonic is None else float(now_monotonic)
        until = now + max(0.0, float(duration_s))
        self._watchdog_suppressed_until = max(float(self._watchdog_suppressed_until), until)

    def _watchdogs_suppressed(self, now_monotonic: Optional[float] = None) -> bool:
        now = time.monotonic() if now_monotonic is None else float(now_monotonic)
        return now < float(self._watchdog_suppressed_until)

    @staticmethod
    def _safe_float(value: Any, default: float = 0.0) -> float:
        try:
            parsed = float(value)
            if not math.isfinite(parsed):
                return float(default)
            return parsed
        except (TypeError, ValueError):
            return float(default)

    @staticmethod
    def _series_avg(values: Deque[float]) -> float:
        if not values:
            return 0.0
        return float(sum(values)) / float(len(values))

    @staticmethod
    def _series_p95(values: Deque[float]) -> float:
        if not values:
            return 0.0
        ordered = sorted(values)
        idx = int((len(ordered) - 1) * 0.95)
        return float(ordered[idx])

    def _record_clock_sync_ping(self, payload: Dict[str, Any], recv_epoch_ns: int) -> None:
        client_send_epoch_ns = self._safe_int(payload.get("clientSendEpochNs"), 0)
        if client_send_epoch_ns <= 0:
            return

        age_ms = (float(recv_epoch_ns) - float(client_send_epoch_ns)) / 1_000_000.0
        if not math.isfinite(age_ms) or age_ms < 0.0 or age_ms > 120000.0:
            return

        self._clock_sync_samples_ms.append(float(age_ms))
        self.diagnostics.increment("clock_sync_pings_received")
        self.diagnostics.set_gauge("clock_sync_age_ms_latest", age_ms)
        self.diagnostics.set_gauge("clock_sync_age_ms_avg", self._series_avg(self._clock_sync_samples_ms))
        self.diagnostics.set_gauge("clock_sync_age_ms_p95", self._series_p95(self._clock_sync_samples_ms))

    def _record_receiver_latency_report(self, payload: Dict[str, Any]) -> None:
        if not self.session.config.latency_telemetry_enabled:
            self._last_receiver_latency_metrics = None
            self._last_receiver_latency_metrics_ts = 0.0
            self._receiver_report_count = 0
            self._receiver_high_latency_streak = 0
            self._last_receiver_latency_resync_ts = 0.0
            return
        if str(payload.get("source", "")).strip() != "ios_receiver":
            return
        # Presentation counters have no latency window. They must not replace
        # detailed receiver metrics or reset a pressure streak with zero FPS.
        if str(payload.get("report_kind", "")).strip() == "presentation":
            return

        self._last_receiver_latency_metrics = dict(payload)
        self._last_receiver_latency_metrics_ts = time.monotonic()
        self._receiver_report_count += 1
        self.diagnostics.set_counter("receiver_latency_report_count", self._receiver_report_count)

        video_fps = self._safe_float(payload.get("video_fps"), 0.0)
        camera_fps = self._safe_float(payload.get("camera_fps"), 0.0)
        inter_p95 = self._safe_float(payload.get("video_interframe_ms_p95"), 0.0)
        camera_e2e_p95 = self._safe_float(payload.get("camera_e2e_ms_p95"), 0.0)
        video_e2e_raw_p95 = self._safe_float(payload.get("video_e2e_est_raw_ms_p95"), 0.0)
        video_e2e_p95 = self._safe_float(payload.get("video_e2e_est_ms_p95"), 0.0)
        decode_to_display_p95 = self._safe_float(payload.get("decode_to_display_ms_p95"), 0.0)
        frame_age_display_p95 = self._safe_float(payload.get("frame_age_at_display_ms_p95"), 0.0)
        display_queue_lead_p95 = self._safe_float(payload.get("display_queue_lead_ms_p95"), 0.0)
        display_backpressure_events = self._safe_int(payload.get("display_backpressure_events"), 0)
        action_to_photon_p95 = self._safe_float(payload.get("action_to_photon_ms_p95"), 0.0)
        action_return_video_p95 = self._safe_float(payload.get("action_return_video_ms_p95"), 0.0)
        action_apply_to_encode_p95 = self._safe_float(
            payload.get("action_apply_to_helper_encode_start_ms_p95"),
            0.0,
        )
        action_helper_send_to_decode_p95 = self._safe_float(
            payload.get("action_helper_send_to_decode_ms_p95"),
            0.0,
        )
        action_network_plus_decode_p95 = self._safe_float(
            payload.get("action_network_plus_decode_ms_p95"),
            0.0,
        )
        clock_rtt_ms = self._safe_float(payload.get("clock_rtt_ms"), 0.0)
        hotspot = str(payload.get("hotspot_hint", "n/a") or "n/a")
        renderer_path = str(payload.get("renderer_path", "unknown") or "unknown")

        self.diagnostics.set_gauge("receiver_video_fps", video_fps)
        self.diagnostics.set_gauge("receiver_camera_fps", camera_fps)
        self.diagnostics.set_gauge("receiver_video_interframe_ms_p95", inter_p95)
        self.diagnostics.set_gauge("receiver_camera_e2e_ms_p95", camera_e2e_p95)
        self.diagnostics.set_gauge("receiver_video_e2e_raw_ms_p95", video_e2e_raw_p95)
        self.diagnostics.set_gauge("receiver_video_e2e_ms_p95", video_e2e_p95)
        self.diagnostics.set_gauge("receiver_decode_to_display_ms_p95", decode_to_display_p95)
        self.diagnostics.set_gauge("receiver_frame_age_at_display_ms_p95", frame_age_display_p95)
        self.diagnostics.set_gauge("receiver_display_queue_lead_ms_p95", display_queue_lead_p95)
        self.diagnostics.set_counter("receiver_display_backpressure_events", display_backpressure_events)
        self.diagnostics.set_gauge("receiver_action_to_photon_ms_p95", action_to_photon_p95)
        self.diagnostics.set_gauge("receiver_action_return_video_ms_p95", action_return_video_p95)
        self.diagnostics.set_gauge("receiver_action_apply_to_encode_ms_p95", action_apply_to_encode_p95)
        self.diagnostics.set_gauge(
            "receiver_action_helper_send_to_decode_ms_p95",
            action_helper_send_to_decode_p95,
        )
        self.diagnostics.set_gauge(
            "receiver_action_network_plus_decode_ms_p95",
            action_network_plus_decode_p95,
        )
        self.diagnostics.set_gauge("receiver_clock_rtt_ms", clock_rtt_ms)

        target_fps = max(1.0, float(getattr(self.session.config, "target_fps", 30) or 30.0))
        expected_frame_ms = 1000.0 / target_fps
        hotspot_receiver_side = hotspot in ("receiver_decode_or_network", "receiver_jitter")
        receiver_pressure = hotspot_receiver_side and (
            (video_fps > 0.0 and video_fps <= max(8.0, target_fps * 0.85))
            or inter_p95 >= max(expected_frame_ms * 2.5, 80.0)
        )
        severe_receiver_pressure = hotspot_receiver_side and (
            (video_fps > 0.0 and video_fps <= max(6.0, target_fps * 0.35))
            or inter_p95 >= max(expected_frame_ms * 6.0, 250.0)
        )

        max_video_hotspot_p95 = max(video_e2e_raw_p95, video_e2e_p95)
        # Ordinary 30 fps capture/encode/presentation already takes more than
        # 45 ms. Requesting an IDR for that healthy latency creates needless
        # transport work. Match the validated Blender guard for sustained,
        # clock-synchronized video latency; cadence pressure remains separate.
        high_video_latency = bool(payload.get("clock_synced")) and max_video_hotspot_p95 >= 180.0
        if high_video_latency or receiver_pressure:
            self._receiver_high_latency_streak += 1
        else:
            self._receiver_high_latency_streak = 0
        self.diagnostics.set_counter("receiver_high_latency_streak", self._receiver_high_latency_streak)

        now_mono = time.monotonic()
        should_request_resync = severe_receiver_pressure or self._receiver_high_latency_streak >= 3
        if should_request_resync and (
            now_mono - float(self._last_receiver_latency_resync_ts)
        ) >= float(self._receiver_latency_resync_cooldown_s):
            response = self.helper_control.request_keyframe(timeout_s=1.0)
            if response and response.success:
                self._last_receiver_latency_resync_ts = now_mono
                self.diagnostics.increment("receiver_keyframe_resync_requests")
                reason = "severe_receiver_pressure" if severe_receiver_pressure else "sustained_receiver_latency"
                logger.warning(
                    "Requesting helper keyframe resync due to %s: video_fps=%.1f interframe_p95=%.1fms hotspot=%s",
                    reason,
                    video_fps,
                    inter_p95,
                    hotspot,
                )
            else:
                self.diagnostics.increment("receiver_keyframe_resync_failures")

        count = self._receiver_report_count
        if count <= 3 or count % 30 == 0:
            logger.info(
                "Omniscient receiver latency #%d: video_fps=%.1f camera_fps=%.1f "
                "interframe_p95=%.1fms video_e2e_p95=%.1fms decode_to_display_p95=%.1fms "
                "queue_p95=%.1fms action_to_photon_p95=%.1fms backpressure=%d renderer=%s hotspot=%s",
                count,
                video_fps,
                camera_fps,
                inter_p95,
                max_video_hotspot_p95,
                decode_to_display_p95,
                display_queue_lead_p95,
                action_to_photon_p95,
                display_backpressure_events,
                renderer_path,
                hotspot,
            )

    def _effective_capture_fps(self, now_mono: float) -> float:
        target_fps = max(1.0, float(getattr(self.session.config, "target_fps", 30) or 30.0))
        effective_fps = target_fps

        if not bool(getattr(self, "_receiver_adaptive_capture_enabled", False)):
            self.diagnostics.set_gauge("effective_capture_fps", effective_fps)
            return effective_fps

        rx_metrics = self._last_receiver_latency_metrics
        rx_ts = float(self._last_receiver_latency_metrics_ts or 0.0)
        if not isinstance(rx_metrics, dict) or rx_ts <= 0.0:
            self.diagnostics.set_gauge("effective_capture_fps", effective_fps)
            return effective_fps
        if (float(now_mono) - rx_ts) > float(self._receiver_adaptive_capture_metrics_stale_s):
            self.diagnostics.set_gauge("effective_capture_fps", effective_fps)
            return effective_fps

        video_fps = self._safe_float(rx_metrics.get("video_fps"), 0.0)
        if (not math.isfinite(video_fps)) or video_fps <= 1.0:
            self.diagnostics.set_gauge("effective_capture_fps", effective_fps)
            return effective_fps

        candidate_fps = min(
            target_fps,
            max(
                float(self._receiver_adaptive_capture_min_fps),
                video_fps + float(self._receiver_adaptive_capture_headroom_fps),
            ),
        )
        if candidate_fps < (target_fps - float(self._receiver_adaptive_capture_min_delta_fps)):
            effective_fps = candidate_fps
            if (float(now_mono) - float(self._last_adaptive_capture_log_ts)) >= float(
                self._receiver_adaptive_capture_log_interval_s
            ):
                self._last_adaptive_capture_log_ts = float(now_mono)
                logger.info(
                    "Adaptive capture pacing: target_fps=%.1f -> effective_fps=%.1f (receiver_video_fps=%.1f)",
                    target_fps,
                    effective_fps,
                    video_fps,
                )

        self.diagnostics.set_gauge("effective_capture_fps", effective_fps)
        return effective_fps

    def _publish_latency_report(self, helper_status: Optional[Dict[str, Any]]) -> None:
        if helper_status is None:
            return

        now = time.monotonic()
        latency_payload = helper_status.get("latency")
        latency = latency_payload if isinstance(latency_payload, dict) else None

        encoding_fps = self._safe_float(helper_status.get("encoding_fps"), 0.0)
        dropped_frames = self._safe_int(helper_status.get("dropped_frames"), 0)
        dropped_depth_frames = self._safe_int(helper_status.get("dropped_depth_frames"), 0)
        bitrate_kbps = self._safe_int(helper_status.get("current_bitrate_kbps"), 0)
        rtt_ms = self._safe_float(helper_status.get("rtt_ms"), 0.0)

        self.diagnostics.set_gauge("helper_encoding_fps", encoding_fps)
        self.diagnostics.set_gauge("helper_rtt_ms", rtt_ms)
        self.diagnostics.set_gauge("helper_bitrate_kbps", float(bitrate_kbps))
        self.diagnostics.set_counter("helper_dropped_frames", dropped_frames)
        self.diagnostics.set_counter("helper_dropped_depth_frames", dropped_depth_frames)

        if latency is not None:
            for key, gauge_key in (
                ("capture_to_helper_ms_avg", "latency_capture_to_helper_ms_avg"),
                ("capture_to_helper_ms_p95", "latency_capture_to_helper_ms_p95"),
                ("helper_total_ms_avg", "latency_helper_total_ms_avg"),
                ("helper_total_ms_p95", "latency_helper_total_ms_p95"),
                ("encode_ms_avg", "latency_encode_ms_avg"),
                ("send_video_ms_avg", "latency_send_video_ms_avg"),
                ("send_camera_ms_avg", "latency_send_camera_ms_avg"),
                ("depth_ms_avg", "latency_depth_ms_avg"),
                ("hotspot_ms_avg", "latency_hotspot_ms_avg"),
            ):
                self.diagnostics.set_gauge(gauge_key, self._safe_float(latency.get(key), 0.0))
            self.diagnostics.set_counter(
                "latency_sample_count",
                self._safe_int(latency.get("sample_count"), 0),
            )

        if (now - self._last_latency_report_ts) < self._latency_report_interval_s:
            return
        self._last_latency_report_ts = now

        clock_avg = self._series_avg(self._clock_sync_samples_ms)
        clock_p95 = self._series_p95(self._clock_sync_samples_ms)

        report: Dict[str, Any] = {
            "type": "latency_report",
            "ts": time.time(),
            "encoding_fps": encoding_fps,
            "dropped_frames": dropped_frames,
            "dropped_depth_frames": dropped_depth_frames,
            "current_bitrate_kbps": bitrate_kbps,
            "rtt_ms": rtt_ms,
            "clock_age_ms_avg": clock_avg,
            "clock_age_ms_p95": clock_p95,
            "clock_samples": len(self._clock_sync_samples_ms),
        }
        if latency is not None:
            report["latency"] = latency

        self.state_publisher.publish_latency_report(report)
        self.diagnostics.increment("latency_reports_published")

        if (now - self._last_latency_log_ts) >= max(1.0, self._latency_report_interval_s * 3.0):
            self._last_latency_log_ts = now
            logger.info(
                "Omniscient latency: rtt=%.1fms fps=%.1f dropped=%d clock_p95=%.1fms",
                rtt_ms,
                encoding_fps,
                dropped_frames,
                clock_p95,
            )

    def _udp_loop(self) -> None:
        while not self._poll_stop.is_set():
            sock = self._udp_socket
            if sock is None:
                break
            try:
                generation = self._control_generation
                data, _addr = sock.recvfrom(65535)
            except (TimeoutError, socket.timeout):
                continue
            except OSError:
                break

            if self._handle_scan_mesh_packet(data):
                self.diagnostics.increment("control_messages_received")
                if (not self._should_pump_capture()) or self.actions.action_queue.has_items():
                    self._post_main_thread_event()
                continue

            try:
                text = data.decode("utf-8")
                payload = json.loads(text)
                if isinstance(payload, dict):
                    payload["__control_generation"] = generation
                    self.session.handle_control_message(payload)
                    if generation == self._control_generation:
                        self._last_control_udp_rx_ts = time.monotonic()
                else:
                    self.session.handle_control_message(text)
                self.diagnostics.increment("control_messages_received")
                # Controls use the existing single-pending-event guard; do not
                # wait for the capture clock's next ticket to drain them.
                if (not self._should_pump_capture()) or self.actions.action_queue.has_items():
                    self._post_main_thread_event()
            except Exception:
                self.diagnostics.record("warning", "control", "Failed to parse control UDP payload")

    def _post_main_thread_event(self) -> None:
        should_post = False
        now = time.monotonic()
        with self._event_state_lock:
            should_post = self._event_state.mark_pending(now)
        if not should_post:
            return

        try:
            import c4d  # type: ignore

            c4d.SpecialEventAdd(OMNISCIENT_STREAM_EVENT_ID)
            self.diagnostics.increment("main_thread_event_posts")
        except Exception:
            with self._event_state_lock:
                self._event_state.clear_pending()

    def _capture_on_main_thread(self) -> None:
        capture_started = time.monotonic()
        with self._capture_watchdog_lock:
            self._capture_tick_in_progress = True
            self._capture_tick_started_ts = capture_started
            self._capture_tick_last_stall_log_ts = 0.0
            self._capture_tick_last_thread_id = threading.get_ident()
        try:
            self.session.capture_tick(force=True)
        finally:
            if self._post_draw_publish_enabled:
                self.session.viewport_capture.finish_capture_due_draw()
            capture_elapsed_s = max(0.0, time.monotonic() - capture_started)
            with self._capture_watchdog_lock:
                self._capture_tick_in_progress = False
                self._capture_tick_started_ts = 0.0
                self._capture_tick_last_stall_log_ts = 0.0
                self._capture_tick_last_thread_id = None
            if (
                self._capture_tick_slow_warn_s > 0.0
                and capture_elapsed_s >= self._capture_tick_slow_warn_s
            ):
                logger.warning(
                    "Main-thread capture tick was slow (%.1f ms, threshold=%.1f ms).",
                    capture_elapsed_s * 1000.0,
                    self._capture_tick_slow_warn_s * 1000.0,
                )

    def schedule_deferred_read(self) -> None:
        """Called after the runtime draw; a separate SDK event owns the read."""
        draw_return = time.monotonic()
        self._deferred_read_not_before = draw_return + self._deferred_read_ms / 1000.0
        self._deferred_read_pending = True
        self.session.viewport_capture._deferred_capture_pending = True
        self.session.viewport_capture.arm_post_draw_publish()
        self._deferred_read_generation += 1
        generation = self._deferred_read_generation
        def post():
            with self._event_state_lock:
                if not self._deferred_read_pending or generation != self._deferred_read_generation:
                    return
            import c4d
            c4d.SpecialEventAdd(OMNISCIENT_DEFERRED_READ_EVENT_ID)
        if self._deferred_read_ms == 0:
            post()
        else:
            self._deferred_read_timer = threading.Timer(max(0.0, draw_return + self._deferred_read_ms / 1000.0 - time.monotonic()), post)
            self._deferred_read_timer.daemon = True
            self._deferred_read_timer.start()

    def on_deferred_read_event(self) -> None:
        # No action drain or DrawViews here. Native quiesces/revalidates the
        # armed normal pass, and refuses to read inside a draw callback.
        if (not self._deferred_read_pending
                or time.monotonic() < self._deferred_read_not_before):
            return
        try:
            self._capture_on_main_thread()
        finally:
            self._cancel_deferred_read()
            self.session.viewport_capture._native_boundary.cancel_capture_due_draw()
            self.actions.finish_deferred_notification()
            if self._continuous_redraw_enabled:
                self.actions.request_redraw(document_changed=False)
            self._post_main_thread_event()

    def _cancel_deferred_read(self) -> None:
        self._deferred_read_pending = False
        self._deferred_read_generation += 1
        self.session.viewport_capture._deferred_capture_pending = False
        timer, self._deferred_read_timer = self._deferred_read_timer, None
        if timer is not None:
            timer.cancel()

    def on_main_thread_event(self) -> None:
        now = time.monotonic()
        with self._event_state_lock:
            should_handle = self._event_state.begin_handling(now)
        if not should_handle:
            return

        self.diagnostics.increment("main_thread_event_handles")
        try:
            self._last_main_event_handled_ts = now
            if self._deferred_read_pending:
                return  # retain controls/tickets until the separate read event
            applied = self.actions.action_queue.drain(max_items=int(self._main_thread_action_drain_max))
            if applied:
                self.diagnostics.increment("main_thread_actions_applied", applied)
            if self._recovery_release_pending:
                try:
                    self.actions.queue_release_live_camera()
                    self._recovery_release_pending = False
                except RuntimeError:
                    pass  # Another receive filled the slot; retry next event.
            if self.actions.action_queue.has_items():
                self.diagnostics.increment("main_thread_backlog_reposts")
                self._post_main_thread_event()

            should_pump_capture = self._should_pump_capture()
            with self._event_state_lock:
                capture_requested = self._capture_request_pending
                self._capture_request_pending = False
                joystick_redraw_requested = self._joystick_redraw_requested
                self._joystick_redraw_requested = False
            should_capture_on_main = (capture_requested and should_pump_capture
                                      and (not self._use_worker_native_capture()))

            try:
                # Default behavior leaves extra control redraws pending for
                # the next video ticket. Opt-in joystick priming is independently
                # cadence-limited even when the redraw-rate override is faster.
                joystick_prime_due = False
                if self._early_joystick_redraw and joystick_redraw_requested and applied > 0:
                    with self.actions._ar_state_lock:
                        joystick_prime_due = (not self.actions._timeline_recording
                                              and not self.actions._timeline_playing
                                              and time.monotonic() >= self.actions._ar_active_until)
                    if joystick_prime_due and self._last_joystick_prime_ts is not None:
                        prime_interval = 1.0 / max(1.0, self._effective_capture_fps(now))
                        joystick_prime_due = now - self._last_joystick_prime_ts >= prime_interval
                redraw_due = (should_capture_on_main or not should_pump_capture
                              or self._use_worker_native_capture() or joystick_prime_due)
                redraw_options = {"capture_due": should_capture_on_main}
                if self._post_draw_publish_enabled and should_capture_on_main:
                    self.actions.request_redraw(document_changed=False)
                    redraw_options["native_draw_arm"] = self.session.viewport_capture.arm_capture_due_draw
                if self._deferred_read_ms is not None and should_capture_on_main:
                    self.actions.request_redraw(document_changed=False)
                    redraw_options["defer_notification"] = True
                if redraw_due and self.actions.flush_redraw(**redraw_options):
                    if joystick_prime_due:
                        self._last_joystick_prime_ts = now
                    self.diagnostics.increment("main_thread_redraw_flushes")
                    if self._deferred_read_ms is not None and should_capture_on_main:
                        self.schedule_deferred_read()
                        return
            except Exception:
                logger.exception("Flushing redraw request failed on main thread")

            try:
                if should_capture_on_main:
                    self._capture_on_main_thread()
                if should_capture_on_main and self._continuous_redraw_enabled:
                    self.actions.request_redraw(document_changed=False)
            except Exception:
                logger.exception("Stream capture tick failed on main thread")

            self._refresh_status_ui()
        finally:
            with self._event_state_lock:
                should_repost = self._event_state.finish_handling()
            if should_repost:
                self._post_main_thread_event()

    def _recover_stale_main_thread_event(self) -> None:
        if self._main_event_stall_s <= 0.0:
            return
        now = time.monotonic()
        should_repost = False
        pending_age = 0.0
        with self._event_state_lock:
            if self._event_state.stale_pending(now, self._main_event_stall_s):
                pending_age = max(0.0, now - self._event_state.pending_since)
                self._event_state.clear_pending()
                should_repost = True
        if not should_repost:
            self._stale_main_event_consecutive = 0
            return
        self._stale_main_event_consecutive = int(self._stale_main_event_consecutive) + 1
        queue_depth = 0
        try:
            queue_depth = int(self.actions.action_queue.size())
        except Exception:
            queue_depth = 0
        event_posts = int(self.diagnostics.get_counter("main_thread_event_posts"))
        event_handles = int(self.diagnostics.get_counter("main_thread_event_handles"))
        self.diagnostics.increment("main_thread_event_stale_reposts")
        if self._stale_main_event_consecutive >= 2:
            logger.warning(
                "Main-thread event watchdog: reposting stale event after %.2fs pending "
                "(queue_depth=%d posts=%d handles=%d delta=%d consecutive=%d).",
                pending_age,
                queue_depth,
                event_posts,
                event_handles,
                max(0, event_posts - event_handles),
                int(self._stale_main_event_consecutive),
            )
        self._post_main_thread_event()

    def _monitor_capture_tick_stall(self) -> None:
        warn_after_s = float(self._capture_tick_stall_warn_s)
        if warn_after_s <= 0.0:
            return

        now = time.monotonic()
        with self._capture_watchdog_lock:
            if not self._capture_tick_in_progress or self._capture_tick_started_ts <= 0.0:
                return
            elapsed_s = max(0.0, now - self._capture_tick_started_ts)
            if elapsed_s < warn_after_s:
                return
            if (
                self._capture_tick_last_stall_log_ts > 0.0
                and (now - self._capture_tick_last_stall_log_ts) < self._capture_tick_stall_log_interval_s
            ):
                return
            self._capture_tick_last_stall_log_ts = now
            thread_id = self._capture_tick_last_thread_id

        logger.warning(
            "Capture tick appears stalled for %.2f s (warn_after=%.2f s, thread_id=%s).",
            elapsed_s,
            warn_after_s,
            thread_id if thread_id is not None else "unknown",
        )
        if self._capture_tick_stall_dump_stacks:
            self._dump_python_thread_stacks()

    @staticmethod
    def _dump_python_thread_stacks() -> None:
        try:
            frames = sys._current_frames()
        except Exception:
            logger.exception("Failed collecting Python thread frames for capture-stall diagnostics.")
            return
        name_by_id = {thread.ident: thread.name for thread in threading.enumerate() if thread.ident is not None}
        for thread_id, frame in frames.items():
            try:
                stack_text = "".join(traceback.format_stack(frame))
            except Exception:
                stack_text = "<stack unavailable>"
            logger.warning(
                "Capture-stall stack dump thread_id=%s name=%s\n%s",
                thread_id,
                name_by_id.get(thread_id, "unknown"),
                stack_text,
            )

    def _use_worker_native_capture(self) -> bool:
        if self._deferred_read_ms is not None:
            return False
        if not self._direct_native_capture_pump:
            return False
        try:
            if self.actions.is_recording_playback_active():
                return False
        except Exception:
            pass
        try:
            return bool(self.session.supports_worker_native_capture())
        except Exception:
            return False

    def _emit_status_logs(self, helper_status: Optional[Dict[str, Any]]) -> None:
        reachable = helper_status is not None
        webrtc_connected, control_connected = self._effective_connection_flags(helper_status)
        viewport_source = "none"
        viewport_last_error: Optional[str] = None
        viewport_luma_avg: Optional[float] = None
        viewport_nonblack_ratio: Optional[float] = None
        viewport_black_streak: Optional[int] = None
        viewport_frame_reused: Optional[bool] = None
        native_enabled: Optional[bool] = None
        native_available: Optional[bool] = None
        renderdocument_fallback: Optional[bool] = None
        native_last_rc: Optional[int] = None
        native_last_error: Optional[str] = None
        native_perf_counters: Optional[Dict[str, Any]] = None
        try:
            viewport_snapshot = self.session.viewport_capture.snapshot()
            viewport_source = str(viewport_snapshot.get("last_color_source", "none"))
            err = viewport_snapshot.get("last_error")
            viewport_last_error = None if err is None else str(err)
            luma = viewport_snapshot.get("last_frame_luma_avg")
            if luma is not None:
                viewport_luma_avg = round(float(luma), 3)
            ratio = viewport_snapshot.get("last_frame_nonblack_ratio")
            if ratio is not None:
                viewport_nonblack_ratio = round(float(ratio), 3)
            streak = viewport_snapshot.get("black_frame_streak")
            if streak is not None:
                viewport_black_streak = int(streak)
            reused = viewport_snapshot.get("last_frame_reused")
            if reused is not None:
                viewport_frame_reused = bool(reused)
            if not viewport_black_streak and not viewport_frame_reused:
                viewport_luma_avg = None
                viewport_nonblack_ratio = None
            native_snapshot = viewport_snapshot.get("native_boundary") or {}
            if isinstance(native_snapshot, dict):
                enabled = native_snapshot.get("enabled")
                if enabled is not None:
                    native_enabled = bool(enabled)
                available = native_snapshot.get("available")
                if available is not None:
                    native_available = bool(available)
                rc = native_snapshot.get("last_capture_rc")
                native_last_rc = None if rc is None else int(rc)
                err = native_snapshot.get("last_error")
                native_last_error = None if err is None else str(err)
                perf = native_snapshot.get("perf_counters")
                if isinstance(perf, dict):
                    native_perf_counters = perf
            fallback = viewport_snapshot.get("renderdocument_fallback")
            if fallback is not None:
                renderdocument_fallback = bool(fallback)
        except Exception:
            viewport_source = "none"
            viewport_last_error = None
            viewport_luma_avg = None
            viewport_nonblack_ratio = None
            viewport_black_streak = None
            viewport_frame_reused = None
            native_enabled = None
            native_available = None
            renderdocument_fallback = None
            native_last_rc = None
            native_last_error = None
            native_perf_counters = None

        if isinstance(native_perf_counters, dict):
            def _metric_int(key: str) -> int:
                try:
                    return int(native_perf_counters.get(key, 0) or 0)
                except Exception:
                    return 0

            cache_copy_attempts = _metric_int("cache_copy_attempts")
            cache_copy_hits = _metric_int("cache_copy_hits")
            cache_copy_misses = _metric_int("cache_copy_misses")
            cache_copy_bytes = _metric_int("cache_copy_bytes")
            cache_copy_ns_total = _metric_int("cache_copy_ns_total")
            cache_presence_checks = _metric_int("cache_presence_checks")
            cache_presence_hits = _metric_int("cache_presence_hits")
            cache_publish_updates = _metric_int("cache_publish_updates")
            cache_publish_bytes = _metric_int("cache_publish_bytes")
            cache_mutex_lock_acquires = _metric_int("cache_mutex_lock_acquires")
            cache_mutex_wait_ns_total = _metric_int("cache_mutex_wait_ns_total")
            cache_mutex_hold_ns_total = _metric_int("cache_mutex_hold_ns_total")

            self.diagnostics.set_counter("native_cache_copy_attempts", cache_copy_attempts)
            self.diagnostics.set_counter("native_cache_copy_hits", cache_copy_hits)
            self.diagnostics.set_counter("native_cache_copy_misses", cache_copy_misses)
            self.diagnostics.set_counter("native_cache_copy_bytes", cache_copy_bytes)
            self.diagnostics.set_counter("native_cache_presence_checks", cache_presence_checks)
            self.diagnostics.set_counter("native_cache_presence_hits", cache_presence_hits)
            self.diagnostics.set_counter("native_cache_publish_updates", cache_publish_updates)
            self.diagnostics.set_counter("native_cache_publish_bytes", cache_publish_bytes)
            self.diagnostics.set_counter("native_cache_mutex_lock_acquires", cache_mutex_lock_acquires)

            copy_ms_avg = (
                (float(cache_copy_ns_total) / 1_000_000.0) / float(cache_copy_hits)
                if cache_copy_hits > 0
                else 0.0
            )
            copy_hit_rate = (
                float(cache_copy_hits) / float(cache_copy_attempts)
                if cache_copy_attempts > 0
                else 0.0
            )
            presence_hit_rate = (
                float(cache_presence_hits) / float(cache_presence_checks)
                if cache_presence_checks > 0
                else 0.0
            )
            mutex_wait_us_avg = (
                (float(cache_mutex_wait_ns_total) / 1000.0) / float(cache_mutex_lock_acquires)
                if cache_mutex_lock_acquires > 0
                else 0.0
            )
            mutex_hold_us_avg = (
                (float(cache_mutex_hold_ns_total) / 1000.0) / float(cache_mutex_lock_acquires)
                if cache_mutex_lock_acquires > 0
                else 0.0
            )

            self.diagnostics.set_gauge("native_cache_copy_ms_avg", copy_ms_avg)
            self.diagnostics.set_gauge("native_cache_copy_hit_rate", copy_hit_rate)
            self.diagnostics.set_gauge("native_cache_presence_hit_rate", presence_hit_rate)
            self.diagnostics.set_gauge("native_cache_mutex_wait_us_avg", mutex_wait_us_avg)
            self.diagnostics.set_gauge("native_cache_mutex_hold_us_avg", mutex_hold_us_avg)

            now = time.monotonic()
            if (
                (now - self._last_native_perf_log_ts) >= self._native_perf_log_interval_s
                and (cache_copy_attempts > 0 or cache_presence_checks > 0 or cache_publish_updates > 0)
            ):
                elapsed_s = (
                    max(0.0, now - self._last_native_perf_log_ts)
                    if self._last_native_perf_log_ts > 0.0
                    else 0.0
                )
                delta_bytes = int(cache_copy_bytes) - int(self._last_native_perf_copy_bytes)
                if delta_bytes < 0:
                    delta_bytes = 0
                copy_mb_s = (
                    (float(delta_bytes) / 1_000_000.0) / elapsed_s
                    if elapsed_s > 1e-6
                    else 0.0
                )
                self._last_native_perf_log_ts = now
                self._last_native_perf_copy_bytes = int(cache_copy_bytes)
                if self._debug_perf_logs_enabled:
                    logger.info(
                        "Omniscient native cache: copy a/h/m=%d/%d/%d hit=%.2f avg=%.3fms "
                        "bw=%.1fMB/s presence h/c=%d/%d (%.2f) publish=%d mutex wait/hold=%.1f/%.1fus",
                        cache_copy_attempts,
                        cache_copy_hits,
                        cache_copy_misses,
                        copy_hit_rate,
                        copy_ms_avg,
                        copy_mb_s,
                        cache_presence_hits,
                        cache_presence_checks,
                        presence_hit_rate,
                        cache_publish_updates,
                        mutex_wait_us_avg,
                        mutex_hold_us_avg,
                    )

        now_mainthread = time.monotonic()
        if (now_mainthread - self._last_mainthread_perf_log_ts) >= self._mainthread_perf_log_interval_s:
            current_actions = self.diagnostics.get_counter("main_thread_actions_applied")
            current_reposts = self.diagnostics.get_counter("main_thread_backlog_reposts")
            current_event_posts = self.diagnostics.get_counter("main_thread_event_posts")
            current_event_handles = self.diagnostics.get_counter("main_thread_event_handles")
            delta_actions = max(0, int(current_actions) - int(self._last_mainthread_actions_applied))
            delta_reposts = max(0, int(current_reposts) - int(self._last_mainthread_backlog_reposts))
            delta_posts = max(0, int(current_event_posts) - int(self._last_mainthread_event_posts))
            delta_handles = max(0, int(current_event_handles) - int(self._last_mainthread_event_handles))
            elapsed_s = max(1e-6, now_mainthread - self._last_mainthread_perf_log_ts)
            actions_per_s = float(delta_actions) / elapsed_s
            reposts_per_s = float(delta_reposts) / elapsed_s
            posts_per_s = float(delta_posts) / elapsed_s
            handles_per_s = float(delta_handles) / elapsed_s
            self._last_mainthread_perf_log_ts = now_mainthread
            self._last_mainthread_actions_applied = int(current_actions)
            self._last_mainthread_backlog_reposts = int(current_reposts)
            self._last_mainthread_event_posts = int(current_event_posts)
            self._last_mainthread_event_handles = int(current_event_handles)
            if self._debug_perf_logs_enabled:
                logger.info(
                    "Omniscient main-thread: actions +%d (%.1f/s) backlog_reposts +%d (%.2f/s) "
                    "events p/h=+%d/+%d (%.2f/%.2f/s) delta=%d drain_max=%d",
                    delta_actions,
                    actions_per_s,
                    delta_reposts,
                    reposts_per_s,
                    delta_posts,
                    delta_handles,
                    posts_per_s,
                    handles_per_s,
                    max(0, delta_posts - delta_handles),
                    int(self._main_thread_action_drain_max),
                )
        payload = {
            "phase": self.session.status.phase.value,
            "helper_running": self.session.status.helper_running,
            "helper_reachable": reachable,
            "webrtc_connected": webrtc_connected,
            "control_connected": control_connected,
            "capture_source": viewport_source,
            "capture_last_error": viewport_last_error,
            "capture_luma_avg": viewport_luma_avg,
            "capture_nonblack_ratio": viewport_nonblack_ratio,
            "capture_black_streak": viewport_black_streak,
            "capture_frame_reused": viewport_frame_reused,
            "native_enabled": native_enabled,
            "native_available": native_available,
            "renderdocument_fallback": renderdocument_fallback,
            "native_last_rc": native_last_rc,
            "native_last_error": native_last_error,
            "ready": None if self._ready_state is None else self._ready_state.ready,
            "recovering": bool(self._recovery_in_progress),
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
        elif self._recovery_in_progress:
            text = "Omniscient Stream recovering | reason={0}".format(self._last_recovery_reason or "unknown")
        elif status.phase in (SessionPhase.RUNNING, SessionPhase.PAUSED):
            hs = status.last_helper_status or {}
            webrtc, control = self._effective_connection_flags(hs)
            helper_reachable = self._helper_reachable_state.stable
            if helper_reachable is False:
                text = "Omniscient Stream {0} | helper unreachable".format(status.phase.value)
            elif ready is False and not webrtc:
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
