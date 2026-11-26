"""Viewport capture + shared-memory producer for C4D helper streaming."""

from __future__ import annotations

from array import array
import copy
import json
import logging
import math
import os
import subprocess
import struct
import sys
import tempfile
import threading
import time
import warnings
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from collections import deque

from .helper_process import DEFAULT_SHM_PATH
from .native_boundary import (
    NATIVE_CAPTURE_BLACK_FRAME,
    NATIVE_CAPTURE_ENOSYS,
    NATIVE_CAPTURE_FLAG_FINAL_BGRA,
    NATIVE_CAPTURE_NOT_READY,
    NATIVE_CAPTURE_DRAW_REQUIRED,
    NativeCaptureBoundary,
    capture_experiment_config,
)
from .shared_memory import SLOT_PAYLOAD_CAPACITY, SharedMemoryStats, SharedMemoryWriter


logger = logging.getLogger(__name__)

_IDENTITY_4X4_COL_MAJOR = [
    1.0, 0.0, 0.0, 0.0,
    0.0, 1.0, 0.0, 0.0,
    0.0, 0.0, 1.0, 0.0,
    0.0, 0.0, 0.0, 1.0,
]

_TRUE_STRINGS = {"1", "true", "yes", "on"}


def _env_true(name: str, default: str = "0") -> bool:
    return str(os.environ.get(name, default)).strip().lower() in _TRUE_STRINGS


def _env_float(name: str, default: float, minimum: float = 0.0) -> float:
    raw = os.environ.get(name)
    if raw is None:
        return float(default)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(value):
        return float(default)
    return max(float(minimum), value)


def _env_int(name: str, default: int, minimum: int = 0) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return int(default)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return int(default)
    return max(int(minimum), value)


@dataclass
class ViewportFrame:
    frame_id: int
    width: int
    height: int
    rgba_bytes: bytes = b""
    depth_bytes: Optional[bytes] = None
    metadata: Dict[str, Any] = field(default_factory=dict)
    capture_time_ns: int = 0


@dataclass
class ViewportCaptureStats:
    frames_attempted: int = 0
    frames_captured: int = 0
    frames_written: int = 0
    frames_dropped: int = 0
    capture_errors: int = 0
    last_capture_ms: float = 0.0
    last_write_ms: float = 0.0
    last_frame_width: int = 0
    last_frame_height: int = 0
    depth_frames_attempted: int = 0
    depth_frames_captured: int = 0
    depth_frames_fallback: int = 0
    depth_frames_missing: int = 0
    depth_capture_errors: int = 0
    native_frames_attempted: int = 0
    native_frames_captured: int = 0
    native_frames_failed: int = 0
    # Rolling window for p95 capture timing (last 120 samples ≈ 2-4 s at 30-60 fps).
    _capture_ms_ring: deque = field(default_factory=lambda: deque(maxlen=120))

    def record_capture_ms(self, ms: float) -> None:
        self._capture_ms_ring.append(ms)

    def capture_p95_ms(self) -> float:
        ring = self._capture_ms_ring
        if not ring:
            return 0.0
        s = sorted(ring)
        idx = min(int(len(s) * 0.95), len(s) - 1)
        return s[idx]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "frames_attempted": int(self.frames_attempted),
            "frames_captured": int(self.frames_captured),
            "frames_written": int(self.frames_written),
            "frames_dropped": int(self.frames_dropped),
            "capture_errors": int(self.capture_errors),
            "last_capture_ms": float(self.last_capture_ms),
            "last_write_ms": float(self.last_write_ms),
            "last_frame_width": int(self.last_frame_width),
            "last_frame_height": int(self.last_frame_height),
            "depth_frames_attempted": int(self.depth_frames_attempted),
            "depth_frames_captured": int(self.depth_frames_captured),
            "depth_frames_fallback": int(self.depth_frames_fallback),
            "depth_frames_missing": int(self.depth_frames_missing),
            "depth_capture_errors": int(self.depth_capture_errors),
            "native_frames_attempted": int(self.native_frames_attempted),
            "native_frames_captured": int(self.native_frames_captured),
            "native_frames_failed": int(self.native_frames_failed),
        }


class ViewportCapture:
    """Capture C4D viewport frames and publish them to helper shared memory."""

    def __init__(self, shared_memory_path: str = DEFAULT_SHM_PATH):
        self._lock = threading.RLock()
        self._running = False
        self._frame_id = 0
        self._last_good_frame = None
        self._capture_document = None
        self._native_document_identity = None
        self._stream_generation = 0
        self._presentation_generation = 0
        self._presentation_signature = None
        self._presentation_framing = {"camera": "fit", "viewport": "fill"}
        self._generation_started_epoch_ns = 0
        self.last_fresh_publish_mono = 0.0
        self._width = 1280
        self._height = 720
        self._target_fps = 30
        self._depth_enabled = False
        self._depth_luma_fallback = _env_true("OMNISCIENT_C4D_DEPTH_LUMA_FALLBACK", "0")
        # RenderDocument with RENDERFLAGS_NODOCUMENTCLONE is only safe in restricted contexts.
        # Keep it disabled by default to avoid editor/main-thread crashes.
        self._unsafe_no_document_clone = _env_true("OMNISCIENT_C4D_RENDER_NODOCCLONE", "0")
        # Default to non-preview RenderDocument for stability on C4D 2026.
        self._force_preview_render = _env_true("OMNISCIENT_C4D_RENDER_PREVIEW", "0")
        self._preview_render_fallback = _env_true("OMNISCIENT_C4D_PREVIEW_FALLBACK", "1")
        self._preview_render_disabled = False
        # Deprecated BaseList2D.GetData() is noisy and can degrade capture-loop responsiveness.
        self._legacy_getdata_fallback = False
        # BaseDraw access can be unstable during viewport transitions; keep optional.
        self._basedraw_introspection = _env_true("OMNISCIENT_C4D_BASEDRAW_INTROSPECTION", "0")
        self._depth_unavailable_logged = False
        self._depth_fallback_logged = False
        self._next_capture_deadline = 0.0
        self._last_capture_duration_s = 0.0
        # Keep fixed-FPS pacing as the default so stream cadence follows target_fps.
        self._adaptive_capture_rate = _env_true("OMNISCIENT_C4D_ADAPTIVE_CAPTURE_RATE", "0")
        self._adaptive_min_interval_s = _env_float("OMNISCIENT_C4D_MIN_CAPTURE_INTERVAL", 0.0, minimum=0.0)
        self._auto_downscale = _env_true("OMNISCIENT_C4D_AUTO_DOWNSCALE", "1")
        self._auto_downscale_budget_s = _env_float("OMNISCIENT_C4D_CAPTURE_BUDGET_MS", 100.0, minimum=1.0) / 1000.0
        self._auto_downscale_factor = _env_float("OMNISCIENT_C4D_AUTO_DOWNSCALE_FACTOR", 0.7, minimum=0.25)
        self._auto_downscale_cooldown_s = _env_float("OMNISCIENT_C4D_AUTO_DOWNSCALE_COOLDOWN", 1.5, minimum=0.0)
        self._auto_downscale_min_short_edge = int(
            max(120.0, _env_float("OMNISCIENT_C4D_AUTO_DOWNSCALE_MIN_SHORT_EDGE", 180.0, minimum=120.0))
        )
        self._black_ratio_sample_step = _env_int("OMNISCIENT_C4D_BLACK_SAMPLE_STEP", 64, minimum=8)
        self._black_luma_threshold = _env_float("OMNISCIENT_C4D_BLACK_LUMA_THRESHOLD", 0.001, minimum=0.0)
        self._black_nonblack_ratio_threshold = _env_float(
            "OMNISCIENT_C4D_BLACK_NONBLACK_RATIO_THRESHOLD",
            0.0,
            minimum=0.0,
        )
        # Treating all-black frames as hard failures can drop valid dark scenes.
        # Keep pass-through behavior by default and provide strict rejection as opt-in.
        self._reject_black_frames = _env_true("OMNISCIENT_C4D_REJECT_BLACK_FRAMES", "0")
        self._reuse_last_good_on_black = _env_true("OMNISCIENT_C4D_REUSE_LAST_GOOD_ON_BLACK", "0")
        self._last_auto_downscale_ts = 0.0
        self._last_error: Optional[str] = None
        self._stats = ViewportCaptureStats()
        self._capture_heartbeat_interval = _env_int("OMNISCIENT_C4D_CAPTURE_HEARTBEAT_INTERVAL", 120, minimum=1)
        self._capture_heartbeat_last = 0
        self._latest_control_trace: Optional[Dict[str, int]] = None
        self._latest_control_trace_expires_mono = 0.0
        self._latency_telemetry_enabled = False
        self._recent_control_traces = deque(maxlen=8)
        self._control_tag_reject = None
        self._host_checkpoints = deque(maxlen=128)
        self._host_frame_checkpoints = deque(maxlen=32)
        self._applied_control_pose = None
        self._captured_pose = None
        self._last_payload_metadata = None
        self._shm_writer = SharedMemoryWriter(shared_memory_path)
        raw_native_capture = os.environ.get("OMNISCIENT_C4D_NATIVE_CAPTURE")
        self._native_capture_env_explicit = raw_native_capture is not None
        self._native_boundary = NativeCaptureBoundary()
        if not self._native_boundary.is_enabled() and not self._native_capture_env_explicit:
            try:
                bridge_present = bool(self._native_boundary.bridge_exists_on_disk())
            except Exception:
                bridge_present = False
            if bridge_present:
                logger.info(
                    "Native bridge detected on disk but disabled. "
                    "Set OMNISCIENT_C4D_NATIVE_CAPTURE=1 and "
                    "OMNISCIENT_C4D_NATIVE_BRIDGE_LIB=<path> to enable BaseDraw::GetViewportImage capture."
                )
        renderdoc_default = "1"
        if os.environ.get("OMNISCIENT_C4D_RENDERDOCUMENT_FALLBACK") is None and self._native_boundary.is_enabled():
            # Native-enabled sessions should not silently drop to RenderDocument unless
            # explicitly requested.
            renderdoc_default = "0"
        self._renderdocument_fallback = _env_true("OMNISCIENT_C4D_RENDERDOCUMENT_FALLBACK", renderdoc_default)
        self._renderdocument_redraw_retry = _env_true("OMNISCIENT_C4D_RENDER_REDRAW_RETRY", "0")
        # Experimental recovery path: enabling ctypes/native capture dynamically can crash
        # on some C4D/host combinations. Keep this opt-in.
        self._native_auto_enable_on_black = _env_true("OMNISCIENT_C4D_NATIVE_AUTO_ENABLE_ON_BLACK", "0")
        self._native_auto_enable_black_streak = _env_int(
            "OMNISCIENT_C4D_NATIVE_AUTO_ENABLE_BLACK_STREAK",
            8,
            minimum=1,
        )
        self._native_auto_enable_attempted = False
        self._native_auto_enable_error = ""
        self._native_capture_disabled = False
        # Prefer active editor draw selection by default without forcing a fresh render pass.
        self._native_capture_flags = _env_int("OMNISCIENT_C4D_NATIVE_CAPTURE_FLAGS", 2, minimum=0)
        self._final_bgra_enabled = _env_true("OMNISCIENT_C4D_FINAL_BGRA", "1")
        self._last_native_capture_bgra = False
        self._capture_due_redraw = None
        self._capture_due_draw_delegated = False
        self._capture_due_capture_called = False
        self._capture_due_completed = None
        self._post_draw_publish_enabled, self._deferred_read_ms, _ = capture_experiment_config()
        self._deferred_capture_pending = False
        self._offscreen_capture = _env_true("OMNISCIENT_C4D_OFFSCREEN_CAPTURE", "0")
        self._native_black_retry_redraw = _env_true("OMNISCIENT_C4D_NATIVE_BLACK_RETRY_REDRAW", "0")
        self._native_black_retry_cooldown_s = _env_float("OMNISCIENT_C4D_NATIVE_BLACK_RETRY_COOLDOWN", 1.5, minimum=0.0)
        self._native_force_redraw = _env_true("OMNISCIENT_C4D_NATIVE_FORCE_REDRAW", "0")
        self._native_force_redraw_interval = _env_int("OMNISCIENT_C4D_NATIVE_FORCE_REDRAW_INTERVAL", 1, minimum=1)
        self._native_call_slow_ms = _env_float("OMNISCIENT_C4D_NATIVE_CALL_SLOW_MS", 120.0, minimum=0.0)
        self._native_call_slow_log_interval_s = _env_float(
            "OMNISCIENT_C4D_NATIVE_CALL_SLOW_LOG_INTERVAL_S", 2.0, minimum=0.1
        )
        self._native_last_slow_log_ts = 0.0
        self._native_force_redraw_counter = 0
        self._native_black_skip_renderdoc = _env_true("OMNISCIENT_C4D_NATIVE_BLACK_SKIP_RENDERDOC", "1")
        self._native_disable_after_failures = _env_int("OMNISCIENT_C4D_NATIVE_DISABLE_AFTER_FAILURES", 0, minimum=0)
        self._native_stale_redraw_streak = _env_int("OMNISCIENT_C4D_NATIVE_STALE_REDRAW_STREAK", 4, minimum=0)
        self._native_stale_redraw_cooldown_s = _env_float(
            "OMNISCIENT_C4D_NATIVE_STALE_REDRAW_COOLDOWN", 0.75, minimum=0.0
        )
        self._native_not_ready_suspend_ms = _env_int(
            "OMNISCIENT_C4D_NATIVE_NOT_READY_SUSPEND_MS",
            100,
            minimum=0,
        )
        self._native_last_stale_redraw_ts = 0.0
        self._native_stale_redraw_attempts = 0
        self._native_stale_redraw_successes = 0
        self._native_stale_redraw_nochange = 0
        self._native_stale_redraw_unavailable = 0
        self._stale_screen_capture_streak = _env_int("OMNISCIENT_C4D_STALE_SCREEN_CAPTURE_STREAK", 0, minimum=0)
        # Keep screen capture opt-in only.
        screen_capture_default = "0"
        # Keep OS screen capture behind a second explicit opt-in to avoid accidental activation.
        screen_capture_requested = _env_true("OMNISCIENT_C4D_SCREEN_CAPTURE_FALLBACK", screen_capture_default)
        screen_capture_experimental = _env_true("OMNISCIENT_C4D_ENABLE_EXPERIMENTAL_SCREEN_CAPTURE", "0")
        self._screen_capture_fallback = bool(screen_capture_requested and screen_capture_experimental)
        self._screen_capture_timeout_s = (
            _env_float("OMNISCIENT_C4D_SCREEN_CAPTURE_TIMEOUT_MS", 250.0, minimum=10.0) / 1000.0
        )
        if screen_capture_requested and not screen_capture_experimental:
            logger.warning(
                "OMNISCIENT_C4D_SCREEN_CAPTURE_FALLBACK is ignored unless "
                "OMNISCIENT_C4D_ENABLE_EXPERIMENTAL_SCREEN_CAPTURE=1."
            )
        self._native_consecutive_failures = 0
        self._native_disabled_reason = ""
        self._native_last_black_retry_ts = 0.0
        self._native_black_fallback_logged = False
        self._native_size_error_logged = False
        self._native_active_logged = False
        self._native_last_failure_signature = ""
        self._worker_native_unavailable = False
        self._worker_native_not_ready_streak = 0
        self._native_capture_suspended_until_mono = 0.0
        self._last_color_source = "none"
        self._last_frame_luma_avg = 0.0
        self._last_frame_nonblack_ratio = 0.0
        self._black_frame_streak = 0
        self._last_frame_reused = False
        self._last_good_rgba: bytes = b""
        self._last_good_width = 0
        self._last_good_height = 0
        self._last_rgba_top_down: bytes = b""
        self._identical_frame_streak = 0
        self._max_identical_frame_streak = 0

    @property
    def stats(self) -> ViewportCaptureStats:
        return self._stats

    @property
    def shared_memory_stats(self) -> SharedMemoryStats:
        return self._shm_writer.stats

    def last_error(self) -> Optional[str]:
        return self._last_error

    def configure(
        self,
        width: int,
        height: int,
        target_fps: Optional[int] = None,
        depth_enabled: Optional[bool] = None,
        depth_luma_fallback: Optional[bool] = None,
    ) -> None:
        with self._lock:
            if depth_enabled is not None:
                self._depth_enabled = bool(depth_enabled)
            if depth_luma_fallback is not None:
                self._depth_luma_fallback = bool(depth_luma_fallback)
            clamped_w, clamped_h = self._resolve_dimensions(
                int(width),
                int(height),
                include_depth=self._depth_enabled,
            )
            self._width = clamped_w
            self._height = clamped_h
            if target_fps is not None:
                self._target_fps = max(1, int(target_fps))

    def set_shared_memory_path(self, path: str) -> None:
        normalized = str(path or "").strip()
        if not normalized:
            normalized = DEFAULT_SHM_PATH

        with self._lock:
            if normalized == self._shm_writer.path:
                return
            self._shm_writer.close()
            self._shm_writer = SharedMemoryWriter(normalized)

    def suspend_native_capture_for_ms(self, duration_ms: int) -> bool:
        with self._lock:
            duration_ms = max(0, int(duration_ms))
            try:
                suspended = bool(self._native_boundary.suspend_capture_for_ms(duration_ms))
            except Exception:
                suspended = False
            if suspended:
                self._next_capture_deadline = 0.0
                self._last_error = None
                self._native_capture_suspended_until_mono = time.monotonic() + (float(duration_ms) / 1000.0)
            return suspended

    def set_native_capture_enabled(self, enabled: bool) -> bool:
        with self._lock:
            try:
                return bool(self._native_boundary.set_capture_enabled(enabled))
            except Exception:
                return False

    def _invalidate_frame_cache(self) -> None:
        self._stream_generation += 1
        self._presentation_generation += 1
        self._generation_started_epoch_ns = time.time_ns()
        self._last_good_frame = None
        self._last_payload_metadata = None
        self._last_good_rgba = self._last_rgba_top_down = None
        self._last_good_width = self._last_good_height = 0
        self._captured_pose = self._applied_control_pose = self._latest_control_trace = None
        self._latest_control_trace_expires_mono = 0.0
        self._last_frame_reused = False
        self.last_fresh_publish_mono = 0.0
        self._host_checkpoints.clear()
        self._host_frame_checkpoints.clear()
        if self._latency_telemetry_enabled:
            self._recent_control_traces.clear()
        self._control_tag_reject = None
        try:
            self._native_boundary.reset_capture_cache()
        except Exception:
            pass

    def _cache_acquired_frame(self, frame: ViewportFrame) -> ViewportFrame:
        acquisition = getattr(self._native_boundary, "last_capture_acquisition", None) if self._last_color_source == "native" else None
        source_id = frame.frame_id
        if isinstance(acquisition, dict):
            frame.metadata["nativeAcquisitionId"] = acquisition["id"]
            frame.metadata["nativeRenderEpochNs"] = self._captured_pose["renderEpochNs"]
            frame.capture_time_ns = acquisition["captureTimeNs"]
            frame.metadata["captureTimeNs"] = frame.capture_time_ns
        frame.metadata.update(sourceRenderId=source_id, streamGeneration=self._stream_generation,
                              freshCapture=True, colorFrameReused=False)
        self._last_good_frame = copy.deepcopy(frame)
        self._last_good_rgba = frame.rgba_bytes
        self._last_good_width, self._last_good_height = frame.width, frame.height
        return frame

    def _native_repeat_or_obsolete(self, doc, width, height):
        acquisition = getattr(self._native_boundary, "last_capture_acquisition", None)
        if not isinstance(acquisition, dict):
            return False, None
        pose = self._captured_pose
        if (acquisition["captureTimeNs"] < self._generation_started_epoch_ns or not pose or
                pose.get("renderEpochNs", 0) < self._generation_started_epoch_ns):
            return True, None  # A new generation must wait for its first draw.
        identity = pose.get("identity", [None])[0]
        if self._native_document_identity is not None and identity != self._native_document_identity:
            self._native_document_identity = identity
            self._invalidate_frame_cache()
            return True, None
        self._native_document_identity = identity
        cached = self._last_good_frame
        if cached and (cached.metadata.get("nativeAcquisitionId") == acquisition["id"] or
                       cached.metadata.get("nativeRenderEpochNs") == pose["renderEpochNs"]):
            return True, self._build_reused_frame(c4d_module=None, doc=doc, width=width, height=height,
                                                   reason="native_acquisition_repeat")
        return False, None

    def start(self) -> bool:
        with self._lock:
            if self._running:
                return True
            if not self._shm_writer.open():
                self._record_error("Failed to open shared memory writer")
                return False
            try:
                reset_ok = bool(self._native_boundary.reset_perf_counters())
            except Exception:
                reset_ok = False
            if reset_ok:
                logger.info("Native capture perf counters reset for new stream run.")
            self._invalidate_frame_cache()
            self._capture_document = self._native_document_identity = None
            self._running = True
            self.set_native_capture_enabled(True)
            self._next_capture_deadline = 0.0
            self._last_error = None
            self._worker_native_unavailable = False
            self._worker_native_not_ready_streak = 0
            self._native_capture_suspended_until_mono = 0.0
            self._depth_unavailable_logged = False
            self._depth_fallback_logged = False
            return True

    def stop(self) -> None:
        with self._lock:
            self.set_native_capture_enabled(False)
            self._running = False
            self._invalidate_frame_cache()
            self._capture_document = self._native_document_identity = None
            self._next_capture_deadline = 0.0
            self._worker_native_not_ready_streak = 0
            self._native_capture_suspended_until_mono = 0.0
            self._shm_writer.close()

    def is_running(self) -> bool:
        return self._running

    def capture_tick(self, now_monotonic: Optional[float] = None, force: bool = False) -> Optional[bool]:
        with self._lock:
            if not self._running:
                return None

            now = time.monotonic() if now_monotonic is None else float(now_monotonic)
            if not force and not self._capture_due(now):
                return None

            self._stats.frames_attempted += 1

            requested_width = int(self._width)
            requested_height = int(self._height)
            capture_started = time.perf_counter()
            if self._latency_telemetry_enabled:
                capture_start_ns = time.time_ns()
            frame = self._capture_frame()
            if self._latency_telemetry_enabled:
                capture_return_ns = time.time_ns()
            capture_elapsed_s = max(0.0, time.perf_counter() - capture_started)
            self._last_capture_duration_s = capture_elapsed_s
            self._stats.last_capture_ms = capture_elapsed_s * 1000.0
            self._stats.record_capture_ms(capture_elapsed_s * 1000.0)

            if frame is None:
                self._stats.frames_dropped += 1
                self._stats.capture_errors += 1
                return False
            self._maybe_auto_downscale(capture_elapsed_s, now)
            self._stats.frames_captured += 1

            if frame.width != self._width or frame.height != self._height:
                # Auto-downscale updates target dimensions after the frame was captured.
                # Do not immediately upsize back to the just-captured frame dimensions.
                if not (frame.width == requested_width and frame.height == requested_height):
                    self.configure(frame.width, frame.height, None)

            if self._latency_telemetry_enabled and not frame.metadata.get("colorFrameReused", False):
                frame.metadata.update(hostCaptureStartEpochNs=capture_start_ns,
                                      hostCaptureReturnEpochNs=capture_return_ns,
                                      hostPublishEpochNs=time.time_ns(),
                                      hostCheckpoints=[dict(row, frameId=frame.frame_id)
                                                       for row in self._host_checkpoints],
                                      hostFrameCheckpoints=list(self._host_frame_checkpoints))
            meta_json = json.dumps(frame.metadata, separators=(",", ":")).encode("utf-8")
            write_started = time.perf_counter()
            ok = self._shm_writer.write_frame(
                frame_id=frame.frame_id,
                width=frame.width,
                height=frame.height,
                metadata_json=meta_json,
                color_rgba=frame.rgba_bytes,
                depth_f32=frame.depth_bytes,
            )
            self._stats.last_write_ms = (time.perf_counter() - write_started) * 1000.0

            if not ok:
                self._stats.frames_dropped += 1
                self._record_error("Shared-memory write failed")
                return False

            self._stats.frames_written += 1
            if not frame.metadata.get("colorFrameReused", False):
                self.last_fresh_publish_mono = time.monotonic()
            if self._latency_telemetry_enabled:
                self._last_payload_metadata = dict(frame.metadata)
                self._record_written_frame(frame)
            self._stats.last_frame_width = frame.width
            self._stats.last_frame_height = frame.height
            self._last_error = None
            self._maybe_log_capture_heartbeat()
            return True

    def supports_worker_native_capture(self) -> bool:
        with self._lock:
            return bool(
                self._running
                and self._native_boundary.is_enabled()
                and not self._native_capture_disabled
                and not self._renderdocument_fallback
                and not self._worker_native_unavailable
                and bool(self._last_good_rgba)
            )

    def capture_tick_native_cached_only(
        self,
        now_monotonic: Optional[float] = None,
        force: bool = False,
    ) -> Optional[bool]:
        """Capture/write using native cached frames only; avoids all C4D API calls in Python."""
        with self._lock:
            if not self._running:
                return None
            if self._native_capture_disabled or (not self._native_boundary.is_enabled()) or self._renderdocument_fallback:
                return None

            now = time.monotonic() if now_monotonic is None else float(now_monotonic)
            if not force and not self._capture_due(now):
                return None

            self._stats.frames_attempted += 1

            requested_width = int(self._width)
            requested_height = int(self._height)
            width, height = self._resolve_dimensions(
                requested_width,
                requested_height,
                include_depth=False,
            )

            capture_started = time.perf_counter()
            if self._latency_telemetry_enabled:
                capture_start_ns = time.time_ns()
            frame = self._capture_frame_native_cached_only(width, height)
            if self._latency_telemetry_enabled:
                capture_return_ns = time.time_ns()
            capture_elapsed_s = max(0.0, time.perf_counter() - capture_started)
            self._last_capture_duration_s = capture_elapsed_s
            self._stats.last_capture_ms = capture_elapsed_s * 1000.0
            self._stats.record_capture_ms(capture_elapsed_s * 1000.0)

            if frame is None:
                self._stats.frames_dropped += 1
                self._stats.capture_errors += 1
                return False
            self._maybe_auto_downscale(capture_elapsed_s, now)
            self._stats.frames_captured += 1

            if frame.width != self._width or frame.height != self._height:
                if not (frame.width == requested_width and frame.height == requested_height):
                    self.configure(frame.width, frame.height, None)

            if self._latency_telemetry_enabled and not frame.metadata.get("colorFrameReused", False):
                frame.metadata.update(hostCaptureStartEpochNs=capture_start_ns,
                                      hostCaptureReturnEpochNs=capture_return_ns,
                                      hostPublishEpochNs=time.time_ns(),
                                      hostCheckpoints=[dict(row, frameId=frame.frame_id)
                                                       for row in self._host_checkpoints],
                                      hostFrameCheckpoints=list(self._host_frame_checkpoints))
            meta_json = json.dumps(frame.metadata, separators=(",", ":")).encode("utf-8")
            write_started = time.perf_counter()
            ok = self._shm_writer.write_frame(
                frame_id=frame.frame_id,
                width=frame.width,
                height=frame.height,
                metadata_json=meta_json,
                color_rgba=frame.rgba_bytes,
                depth_f32=None,
            )
            self._stats.last_write_ms = (time.perf_counter() - write_started) * 1000.0

            if not ok:
                self._stats.frames_dropped += 1
                self._record_error("Shared-memory write failed")
                return False

            self._stats.frames_written += 1
            if not frame.metadata.get("colorFrameReused", False):
                self.last_fresh_publish_mono = time.monotonic()
            if self._latency_telemetry_enabled:
                self._last_payload_metadata = dict(frame.metadata)
                self._record_written_frame(frame)
            self._stats.last_frame_width = frame.width
            self._stats.last_frame_height = frame.height
            self._last_error = None
            self._maybe_log_capture_heartbeat()
            return True

    def read_frame(self) -> Optional[ViewportFrame]:
        with self._lock:
            if not self._running:
                return None
            return self._capture_frame()

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "running": bool(self._running),
                "width": int(self._width),
                "height": int(self._height),
                "target_fps": int(self._target_fps),
                "depth_enabled": bool(self._depth_enabled),
                "depth_luma_fallback": bool(self._depth_luma_fallback),
                "unsafe_no_document_clone": bool(self._unsafe_no_document_clone),
                "force_preview_render": bool(self._force_preview_render),
                "preview_render_fallback": bool(self._preview_render_fallback),
                "preview_render_disabled": bool(self._preview_render_disabled),
                "legacy_getdata_fallback": bool(self._legacy_getdata_fallback),
                "basedraw_introspection": bool(self._basedraw_introspection),
                "adaptive_capture_rate": bool(self._adaptive_capture_rate),
                "adaptive_min_interval_s": float(self._adaptive_min_interval_s),
                "auto_downscale": bool(self._auto_downscale),
                "capture_budget_ms": float(self._auto_downscale_budget_s * 1000.0),
                "auto_downscale_factor": float(self._auto_downscale_factor),
                "auto_downscale_min_short_edge": int(self._auto_downscale_min_short_edge),
                "renderdocument_fallback": bool(self._renderdocument_fallback),
                "renderdocument_redraw_retry": bool(self._renderdocument_redraw_retry),
                "native_auto_enable_on_black": bool(self._native_auto_enable_on_black),
                "native_auto_enable_black_streak": int(self._native_auto_enable_black_streak),
                "native_auto_enable_attempted": bool(self._native_auto_enable_attempted),
                "native_auto_enable_error": str(self._native_auto_enable_error or ""),
                "last_error": self._last_error,
                "capture": self._stats.to_dict(),
                **({"hostCheckpoints": list(self._host_checkpoints),
                    "hostFrameCheckpoints": list(self._host_frame_checkpoints)}
                   if self._latency_telemetry_enabled else {}),
                "capture_heartbeat_interval": int(self._capture_heartbeat_interval),
                "shared_memory": {
                    "frames_written": int(self._shm_writer.stats.frames_written),
                    "frames_dropped_busy": int(self._shm_writer.stats.frames_dropped_busy),
                    "frames_overwritten_ready": int(self._shm_writer.stats.frames_overwritten_ready),
                    "write_errors": int(self._shm_writer.stats.write_errors),
                },
                "native_boundary": self._native_boundary.snapshot(),
                "native_capture_disabled": bool(self._native_capture_disabled),
                "native_capture_flags": int(self._native_capture_flags),
                "native_black_retry_redraw": bool(self._native_black_retry_redraw),
                "native_black_retry_cooldown_s": float(self._native_black_retry_cooldown_s),
                "native_force_redraw": bool(self._native_force_redraw),
                "native_force_redraw_interval": int(self._native_force_redraw_interval),
                "native_black_skip_renderdoc": bool(self._native_black_skip_renderdoc),
                "native_disable_after_failures": int(self._native_disable_after_failures),
                "native_stale_redraw_streak": int(self._native_stale_redraw_streak),
                "native_stale_redraw_cooldown_s": float(self._native_stale_redraw_cooldown_s),
                "native_not_ready_suspend_ms": int(self._native_not_ready_suspend_ms),
                "native_stale_redraw_attempts": int(self._native_stale_redraw_attempts),
                "native_stale_redraw_successes": int(self._native_stale_redraw_successes),
                "native_stale_redraw_nochange": int(self._native_stale_redraw_nochange),
                "native_stale_redraw_unavailable": int(self._native_stale_redraw_unavailable),
                "stale_screen_capture_streak": int(self._stale_screen_capture_streak),
                "screen_capture_fallback": bool(self._screen_capture_fallback),
                "screen_capture_timeout_ms": float(self._screen_capture_timeout_s * 1000.0),
                "native_consecutive_failures": int(self._native_consecutive_failures),
                "native_disabled_reason": str(self._native_disabled_reason or ""),
                "last_color_source": str(self._last_color_source),
                "last_frame_luma_avg": float(self._last_frame_luma_avg),
                "last_frame_nonblack_ratio": float(self._last_frame_nonblack_ratio),
                "black_frame_streak": int(self._black_frame_streak),
                "last_frame_reused": bool(self._last_frame_reused),
                "identical_frame_streak": int(self._identical_frame_streak),
                "max_identical_frame_streak": int(self._max_identical_frame_streak),
                "reuse_last_good_on_black": bool(self._reuse_last_good_on_black),
                "reject_black_frames": bool(self._reject_black_frames),
                "black_luma_threshold": float(self._black_luma_threshold),
                "black_nonblack_ratio_threshold": float(self._black_nonblack_ratio_threshold),
            }

    def _capture_due(self, now_monotonic: float) -> bool:
        interval = 1.0 / max(1.0, float(self._target_fps))
        if self._adaptive_capture_rate:
            interval = max(
                interval,
                float(self._adaptive_min_interval_s),
                float(self._last_capture_duration_s) * 1.5,
            )
        deadline = float(self._next_capture_deadline or 0.0)
        if deadline <= 0.0:
            self._next_capture_deadline = now_monotonic + interval
            return True
        if now_monotonic < deadline:
            return False
        next_deadline = deadline + interval
        if next_deadline <= now_monotonic:
            missed = int((now_monotonic - next_deadline) / interval) + 1
            next_deadline += float(missed) * interval
        self._next_capture_deadline = next_deadline
        return True

    def _record_error(self, message: str) -> None:
        self._last_error = message
        logger.warning("Viewport capture: %s", message)

    def _maybe_auto_downscale(self, capture_elapsed_s: float, now_monotonic: float) -> None:
        if not self._auto_downscale:
            return
        if capture_elapsed_s <= self._auto_downscale_budget_s:
            return
        if (
            self._black_frame_streak > 0
            and self._last_frame_nonblack_ratio <= float(self._black_nonblack_ratio_threshold)
            and self._last_frame_luma_avg <= float(self._black_luma_threshold)
        ):
            # Black frames are typically source/path issues, not resolution pressure.
            # Avoid shrinking output quality due to black-frame streaks.
            return
        if (now_monotonic - self._last_auto_downscale_ts) < self._auto_downscale_cooldown_s:
            return

        short_edge = min(int(self._width), int(self._height))
        if short_edge <= self._auto_downscale_min_short_edge:
            return

        budget = max(1e-6, float(self._auto_downscale_budget_s))
        dynamic_scale = math.sqrt(budget / max(capture_elapsed_s, budget))
        if dynamic_scale > 0.90:
            dynamic_scale = 0.90
        dynamic_scale = max(0.20, min(0.95, dynamic_scale))

        configured_scale = max(0.20, min(0.95, float(self._auto_downscale_factor)))
        if dynamic_scale < configured_scale:
            scale = dynamic_scale
        else:
            scale = configured_scale if capture_elapsed_s >= (budget * 1.5) else dynamic_scale

        new_w, new_h = self._resolve_dimensions(
            int(float(self._width) * scale),
            int(float(self._height) * scale),
            include_depth=self._depth_enabled,
        )
        if new_w >= self._width and new_h >= self._height:
            return

        logger.info(
            "Viewport capture auto-downscale: %dx%d -> %dx%d (capture %.1fms > budget %.1fms)",
            self._width,
            self._height,
            new_w,
            new_h,
            capture_elapsed_s * 1000.0,
            self._auto_downscale_budget_s * 1000.0,
        )
        self._width = new_w
        self._height = new_h
        self._last_auto_downscale_ts = now_monotonic

    @staticmethod
    def _resolve_dimensions(width: int, height: int, include_depth: bool = False) -> Tuple[int, int]:
        w = max(2, int(width))
        h = max(2, int(height))

        # Reserve 1KB for metadata headroom and enforce payload fit.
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

    def _capture_frame(self) -> Optional[ViewportFrame]:
        try:
            import c4d  # type: ignore
        except Exception:
            self._record_error("c4d module unavailable")
            return None

        width, height = self._resolve_dimensions(
            self._width,
            self._height,
            include_depth=self._depth_enabled,
        )

        doc = None
        try:
            doc = c4d.documents.GetActiveDocument()
        except Exception:
            doc = None

        # C4D invalidates a Python document wrapper on KillDocument. Comparing
        # that wrapper can itself raise ReferenceError, preventing every later
        # capture from reaching the native bridge while the session stays alive.
        try:
            document_changed = self._capture_document is not None and doc != self._capture_document
        except ReferenceError:
            document_changed = True
        if document_changed:
            self._invalidate_frame_cache()
            self._native_document_identity = None
        self._capture_document = doc
        if doc is None:
            return None
        main_thread_no_draw = self._is_main_thread_and_no_draw_thread(c4d)
        rgba_top_down = self._capture_rgba_native(width, height)
        native_last_rc_fn = getattr(self._native_boundary, "last_capture_rc", None)
        native_last_rc = native_last_rc_fn() if callable(native_last_rc_fn) else None
        if rgba_top_down is not None:
            self._last_color_source = "native"
            handled, repeated = self._native_repeat_or_obsolete(doc, width, height)
            if handled:
                return repeated
        elif (
            native_last_rc == NATIVE_CAPTURE_NOT_READY
            or time.monotonic() < float(self._native_capture_suspended_until_mono)
        ):
            reused = self._build_reused_frame(
                c4d_module=c4d,
                doc=doc,
                width=width,
                height=height,
                reason="native_not_ready",
            )
            if reused is not None:
                return reused
        if rgba_top_down is None and not main_thread_no_draw:
            reused = self._build_reused_frame(
                c4d_module=c4d,
                doc=doc,
                width=width,
                height=height,
                reason="main_thread_draw_guard",
            )
            if reused is not None:
                return reused
            self._record_error("capture skipped: not on main thread")
            return None

        if rgba_top_down is None and doc is None:
            reused = self._build_reused_frame(
                c4d_module=c4d,
                doc=None,
                width=width,
                height=height,
                reason="no_active_document",
            )
            if reused is not None:
                return reused
            self._record_error("No active Cinema 4D document")
            return None

        if rgba_top_down is None:
            rgba_top_down = self._capture_rgba_bitmap(c4d, doc, width, height, False)
        if rgba_top_down is None:
            reused = self._build_reused_frame(
                c4d_module=c4d,
                doc=doc,
                width=width,
                height=height,
                reason="capture_failed",
            )
            if reused is not None:
                return reused
            self._record_error("Viewport render capture failed")
            return None
        if len(rgba_top_down) != (width * height * 4):
            self._record_error("Unexpected pixel payload size")
            return None
        rgba_top_down, identical_frame = self._maybe_refresh_stale_native_frame(rgba_top_down, width, height)
        rgba_top_down, identical_frame = self._maybe_refresh_stale_screen_capture(
            c4d, doc, rgba_top_down, width, height, identical_frame
        )

        luma_avg, nonblack_ratio = self._sample_rgba_signal(
            rgba_top_down,
            width=width,
            height=height,
            sample_step=max(1, int(self._black_ratio_sample_step)),
        )
        self._last_frame_luma_avg = float(luma_avg)
        self._last_frame_nonblack_ratio = float(nonblack_ratio)
        self._last_frame_reused = False

        rgba_bottom_up: bytes
        use_final_bgra = bool(self._last_color_source == "native" and self._last_native_capture_bgra)
        if self._looks_black_rgb(
            rgba_top_down,
            width=width,
            height=height,
            sampled_luma=luma_avg,
            sampled_nonblack_ratio=nonblack_ratio,
        ):
            self._black_frame_streak += 1
            self._maybe_enable_native_on_black()
            if not self._reject_black_frames:
                rgba_bottom_up = rgba_top_down if use_final_bgra else self._flip_vertical_rgba(rgba_top_down, width, height)
                if self._black_frame_streak == 1 or (self._black_frame_streak % 60) == 0:
                    logger.info(
                        "Viewport capture produced black frame and passed it through (%dx%d).",
                        width,
                        height,
                    )
            else:
                if (
                    self._reuse_last_good_on_black
                    and self._last_good_rgba
                    and self._last_good_width == width
                    and self._last_good_height == height
                ):
                    return self._build_reused_frame(c4d_module=c4d, doc=doc, width=width, height=height,
                                                    reason="black_frame")
                else:
                    self._record_error("Viewport render capture produced black frame")
                    if self._black_frame_streak == 1 or (self._black_frame_streak % 60) == 0:
                        logger.warning(
                            "Viewport capture produced black frame with no reusable frame cache (%dx%d).",
                            width,
                            height,
                        )
                    return None
        else:
            if self._black_frame_streak > 0:
                logger.info(
                    "Viewport capture recovered from black frames after %d frame(s).",
                    self._black_frame_streak,
                )
            self._black_frame_streak = 0
            rgba_bottom_up = rgba_top_down if use_final_bgra else self._flip_vertical_rgba(rgba_top_down, width, height)
            self._last_good_rgba = rgba_bottom_up
            self._last_good_width = width
            self._last_good_height = height

        depth_bytes: Optional[bytes] = None
        depth_source = ""

        if self._depth_enabled:
            self._stats.depth_frames_attempted += 1
            depth_top_down: Optional[bytes] = None
            try:
                depth_top_down, depth_source = self._capture_depth_buffer(c4d, doc, width, height)
            except Exception:
                depth_top_down = None
                depth_source = ""
                self._stats.depth_capture_errors += 1

            if depth_top_down is None and self._depth_luma_fallback:
                depth_source = "luma_fallback"
                depth_top_down = self._build_luma_depth_f32(rgba_top_down, width, height)

            if depth_top_down is not None:
                candidate = self._flip_vertical_f32(depth_top_down, width, height)
                expected_depth_len = width * height * 4
                if len(candidate) == expected_depth_len:
                    depth_bytes = candidate
                    self._depth_unavailable_logged = False
                    if depth_source == "luma_fallback":
                        self._stats.depth_frames_fallback += 1
                        if not self._depth_fallback_logged:
                            logger.info(
                                "Depth fallback active: using luma-derived depth. "
                                "Set OMNISCIENT_C4D_DEPTH_LUMA_FALLBACK=0 to disable synthetic depth."
                            )
                            self._depth_fallback_logged = True
                    else:
                        self._stats.depth_frames_captured += 1
                else:
                    self._stats.depth_capture_errors += 1
                    depth_source = ""

            if depth_bytes is None:
                self._stats.depth_frames_missing += 1
                if not self._depth_unavailable_logged:
                    logger.warning(
                        "Depth enabled but no usable C4D depth buffer was available; "
                        "continuing with color-only frames."
                    )
                    self._depth_unavailable_logged = True

        capture_time_ns = int(time.time_ns())
        self._frame_id += 1

        metadata = self._build_frame_metadata(
            c4d_module=c4d,
            doc=doc,
            frame_id=self._frame_id,
            width=width,
            height=height,
            capture_time_ns=capture_time_ns,
        )
        metadata["depthEnabled"] = bool(self._depth_enabled)
        metadata["depthAvailable"] = bool(depth_bytes is not None)
        metadata["colorLumaAvg"] = float(self._last_frame_luma_avg)
        metadata["colorNonBlackRatio"] = float(self._last_frame_nonblack_ratio)
        metadata["colorFrameReused"] = bool(self._last_frame_reused)
        metadata["colorFrameIdentical"] = bool(identical_frame)
        metadata["colorFrameIdenticalStreak"] = int(self._identical_frame_streak)
        if use_final_bgra:
            metadata["pixelLayout"] = {"version": 1, "format": "bgra8", "orientation": "top_down"}
        if depth_source:
            metadata["depthSource"] = depth_source

        return self._cache_acquired_frame(ViewportFrame(
            frame_id=self._frame_id,
            width=width,
            height=height,
            rgba_bytes=rgba_bottom_up,
            depth_bytes=depth_bytes,
            metadata=metadata,
            capture_time_ns=capture_time_ns,
        ))

    def _capture_frame_native_cached_only(self, width: int, height: int) -> Optional[ViewportFrame]:
        rgba_top_down = self._capture_rgba_native(width, height)
        if rgba_top_down is None:
            if self._native_boundary.last_capture_rc() == NATIVE_CAPTURE_NOT_READY:
                suspended = time.monotonic() < float(self._native_capture_suspended_until_mono)
                has_last_good = bool(
                    self._last_good_rgba
                    and self._last_good_width == width
                    and self._last_good_height == height
                )
                if suspended and not has_last_good:
                    return None
                if suspended:
                    if self._worker_native_not_ready_streak == 0:
                        self._worker_native_not_ready_streak = 1
                else:
                    self._worker_native_not_ready_streak += 1
                if has_last_good:
                    if self._worker_native_not_ready_streak == 1:
                        logger.info(
                            "Worker native cached capture hit transient rc=-11; reusing last good frame."
                        )
                    self._last_frame_reused = True
                    return self._build_reused_frame(
                        c4d_module=None,
                        doc=None,
                        width=width,
                        height=height,
                        reason="native_cached_only_not_ready",
                    )
                if self._worker_native_not_ready_streak < 3:
                    return None
                if not self._worker_native_unavailable:
                    logger.info(
                        "Worker native cached capture is unavailable after repeated rc=-11; "
                        "falling back to main-thread capture."
                    )
                self._worker_native_unavailable = True
            return None
        self._worker_native_not_ready_streak = 0
        self._last_color_source = "native"
        handled, repeated = self._native_repeat_or_obsolete(None, width, height)
        if handled:
            return repeated

        expected_len = int(width) * int(height) * 4
        if len(rgba_top_down) != expected_len:
            self._record_error("Unexpected native payload size in cached-only capture")
            return None

        identical_frame = False
        if self._last_rgba_top_down and len(self._last_rgba_top_down) == len(rgba_top_down):
            identical_frame = bool(rgba_top_down == self._last_rgba_top_down)
        self._last_rgba_top_down = rgba_top_down
        if identical_frame:
            self._identical_frame_streak += 1
            if self._identical_frame_streak > self._max_identical_frame_streak:
                self._max_identical_frame_streak = int(self._identical_frame_streak)
        else:
            self._identical_frame_streak = 0

        if self._maybe_disable_worker_native_on_stale_identical():
            return None

        luma_avg, nonblack_ratio = self._sample_rgba_signal(
            rgba_top_down,
            width=width,
            height=height,
            sample_step=max(1, int(self._black_ratio_sample_step)),
        )
        self._last_frame_luma_avg = float(luma_avg)
        self._last_frame_nonblack_ratio = float(nonblack_ratio)
        self._last_frame_reused = False
        self._last_color_source = "native"

        if self._looks_black_rgb(
            rgba_top_down,
            width=width,
            height=height,
            sampled_luma=luma_avg,
            sampled_nonblack_ratio=nonblack_ratio,
        ):
            self._black_frame_streak += 1
            if (
                self._reuse_last_good_on_black
                and self._last_good_rgba
                and self._last_good_width == width
                and self._last_good_height == height
            ):
                self._last_frame_reused = True
                return self._build_reused_frame(
                    c4d_module=None,
                    doc=None,
                    width=width,
                    height=height,
                    reason="native_cached_only_black",
                )
            if self._reject_black_frames:
                self._record_error("Native cached-only capture produced black frame")
                return None

        use_final_bgra = bool(self._last_native_capture_bgra)
        rgba_bottom_up = rgba_top_down if use_final_bgra else self._flip_vertical_rgba(rgba_top_down, width, height)
        self._last_good_rgba = rgba_bottom_up
        self._last_good_width = width
        self._last_good_height = height
        if self._black_frame_streak > 0:
            self._black_frame_streak = 0

        capture_time_ns = int(time.time_ns())
        self._frame_id += 1
        metadata = {
            "frame_id": int(self._frame_id),
            "width": int(width),
            "height": int(height),
            "viewMatrix": list(_IDENTITY_4X4_COL_MAJOR),
            "projectionMatrix": list(_IDENTITY_4X4_COL_MAJOR),
            "near": 0.1,
            "far": 1000.0,
            "isOrtho": False,
            "isReverseZ": False,
            "captureTimeNs": int(capture_time_ns),
            "depthEnabled": False,
            "depthAvailable": False,
            "depthSource": "none",
            "colorLumaAvg": float(self._last_frame_luma_avg),
            "colorNonBlackRatio": float(self._last_frame_nonblack_ratio),
            "colorFrameReused": bool(self._last_frame_reused),
            "colorFrameIdentical": bool(identical_frame),
            "colorFrameIdenticalStreak": int(self._identical_frame_streak),
            "colorCaptureMode": "native_cached_only",
        }
        if use_final_bgra:
            metadata["pixelLayout"] = {"version": 1, "format": "bgra8", "orientation": "top_down"}
        self._attach_presentation(metadata, None)
        self._attach_rendered_control(metadata)
        return self._cache_acquired_frame(ViewportFrame(
            frame_id=self._frame_id,
            width=width,
            height=height,
            rgba_bytes=rgba_bottom_up,
            depth_bytes=None,
            metadata=metadata,
            capture_time_ns=capture_time_ns,
        ))

    def _build_reused_frame(
        self,
        *,
        c4d_module: Any,
        doc: Any,
        width: int,
        height: int,
        reason: str,
    ) -> Optional[ViewportFrame]:
        cached = self._last_good_frame
        if cached is None or cached.width != int(width) or cached.height != int(height):
            return None
        frame = copy.deepcopy(cached)
        self._frame_id += 1  # Publication identity is separate from acquisition.
        frame.frame_id = self._frame_id
        frame.metadata["frame_id"] = frame.frame_id
        frame.metadata.update(colorFrameReused=True, colorFrameIdentical=True,
                              freshCapture=False, colorReuseReason=str(reason))
        for key in tuple(frame.metadata):
            if key.startswith("control") or key.startswith("host"):
                del frame.metadata[key]
        self._last_frame_reused = True
        return frame

    def _capture_depth_buffer(
        self,
        _c4d_module: Any,
        doc: Any,
        width: int,
        height: int,
    ) -> Tuple[Optional[bytes], str]:
        if not self._basedraw_introspection:
            return None, ""

        base_draw = None
        try:
            base_draw = doc.GetRenderBaseDraw() or doc.GetActiveBaseDraw()
        except Exception:
            base_draw = None
        if base_draw is None:
            return None, ""

        for method_name in ("GetZBuffer", "GetDepthBuffer", "GetDepthMap", "GetZBufferData"):
            method = getattr(base_draw, method_name, None)
            if not callable(method):
                continue

            depth = self._call_depth_method(method, doc, width, height)
            if depth is not None:
                return depth, "basedraw.{0}".format(method_name)
        return None, ""

    def _call_depth_method(
        self,
        method: Any,
        doc: Any,
        width: int,
        height: int,
    ) -> Optional[bytes]:
        for args in (
            (),
            (int(width), int(height)),
            (doc,),
            (doc, int(width), int(height)),
            (0, 0, int(width), int(height)),
            (doc, 0, 0, int(width), int(height)),
        ):
            try:
                result = method(*args)
            except TypeError:
                continue
            except Exception:
                continue

            depth = self._coerce_depth_result(result, width, height)
            if depth is not None:
                return depth
        return None

    def _coerce_depth_result(self, result: Any, width: int, height: int) -> Optional[bytes]:
        direct = self._coerce_depth_payload(result, width, height)
        if direct is not None:
            return direct

        if isinstance(result, dict):
            for key in ("depth", "zbuffer", "buffer", "data", "depthBuffer"):
                if key not in result:
                    continue
                candidate = self._coerce_depth_payload(result.get(key), width, height)
                if candidate is not None:
                    return candidate
            return None

        if isinstance(result, (tuple, list)):
            for item in result:
                candidate = self._coerce_depth_payload(item, width, height)
                if candidate is not None:
                    return candidate
            return None
        return None

    def _coerce_depth_payload(self, raw: Any, width: int, height: int) -> Optional[bytes]:
        if raw is None:
            return None

        expected_pixels = int(width) * int(height)
        expected_bytes = expected_pixels * 4

        if isinstance(raw, memoryview):
            raw = raw.tobytes()

        if isinstance(raw, (bytes, bytearray)):
            payload = bytes(raw)
            if len(payload) == expected_bytes:
                return payload
            if len(payload) == expected_pixels * 2:
                return self._u16_depth_to_f32(payload)
            return None

        if isinstance(raw, array):
            if raw.typecode in ("f", "d"):
                if len(raw) != expected_pixels:
                    return None
                values = array("f")
                values.fromlist([self._normalize_depth_value(v) for v in raw])
                return values.tobytes()
            if raw.typecode in ("H", "h"):
                if len(raw) != expected_pixels:
                    return None
                values = array("f")
                values.fromlist([float(max(0, int(v))) / 65535.0 for v in raw])
                return values.tobytes()
            return None

        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes, bytearray)):
            try:
                if len(raw) != expected_pixels:
                    return None
            except Exception:
                return None
            try:
                values = array("f")
                values.fromlist([self._normalize_depth_value(v) for v in raw])  # type: ignore[arg-type]
                return values.tobytes()
            except Exception:
                return None

        return None

    @staticmethod
    def _u16_depth_to_f32(payload_u16: bytes) -> bytes:
        count = len(payload_u16) // 2
        values = array("f", [0.0] * count)
        for idx in range(count):
            value_u16 = struct.unpack_from("<H", payload_u16, idx * 2)[0]
            values[idx] = float(value_u16) / 65535.0
        return values.tobytes()

    @staticmethod
    def _normalize_depth_value(value: Any) -> float:
        try:
            val = float(value)
        except Exception:
            return 0.0
        if not math.isfinite(val):
            return 0.0
        if val <= 0.0:
            return 0.0
        if val >= 1.0:
            return 1.0
        return val

    @staticmethod
    def _build_luma_depth_f32(rgba_top_down: bytes, width: int, height: int) -> bytes:
        expected = int(width) * int(height) * 4
        if len(rgba_top_down) < expected:
            return bytes()

        depth_values = array("f")
        idx = 0
        while idx + 3 < expected:
            r = rgba_top_down[idx + 0]
            g = rgba_top_down[idx + 1]
            b = rgba_top_down[idx + 2]
            luma = (0.2126 * float(r) + 0.7152 * float(g) + 0.0722 * float(b)) / 255.0
            depth_values.append(float(max(0.0, min(1.0, 1.0 - luma))))
            idx += 4
        return depth_values.tobytes()

    def _capture_rgba_bitmap(
        self,
        c4d_module: Any,
        doc: Any,
        width: int,
        height: int,
        allow_native: bool = True,
    ) -> Optional[bytes]:
        if allow_native:
            native_rgba = self._capture_rgba_native(width, height)
            if native_rgba is not None:
                self._last_color_source = "native"
                return native_rgba
        if self._native_boundary.is_enabled() and self._native_black_skip_renderdoc:
            if self._native_boundary.last_capture_rc() == NATIVE_CAPTURE_BLACK_FRAME:
                self._last_color_source = "native_black"
                return None

        renderdoc_allowed = bool(
            self._renderdocument_fallback or not self._native_boundary.is_enabled()
        )
        render_fn = getattr(c4d_module.documents, "RenderDocument", None) if renderdoc_allowed else None
        rgba: Optional[bytes] = None

        if callable(render_fn):
            def _render_once(force_preview_render: bool) -> Optional[bytes]:
                bitmap = c4d_module.bitmaps.BaseBitmap()
                init_result = bitmap.Init(int(width), int(height), 32)
                if isinstance(init_result, tuple):
                    init_result = init_result[0]
                ok_code = getattr(c4d_module, "IMAGERESULT_OK", None)
                if ok_code is not None and init_result != ok_code:
                    return None

                rd = doc.GetActiveRenderData()
                if rd is None:
                    return None
                flags = self._build_render_flags(c4d_module, force_preview_render=force_preview_render)

                render_data_variants = self._extract_render_data_variants(rd)
                for render_data in render_data_variants:
                    self._set_render_resolution(c4d_module, render_data, width, height, force_preview_render)
                    render_result = None
                    for args in (
                        (doc, render_data, bitmap, flags, None),
                        (doc, render_data, bitmap, flags),
                    ):
                        try:
                            render_result = render_fn(*args)
                            break
                        except TypeError:
                            continue
                        except Exception:
                            render_result = None
                            break
                    if render_result is None:
                        continue
                    if not self._render_result_ok(c4d_module, render_result):
                        continue
                    rendered_rgba = self._bitmap_to_rgba(c4d_module, bitmap, width, height)
                    if rendered_rgba is not None:
                        return rendered_rgba

                # If instance-based render data failed and legacy fallback is not globally enabled,
                # try one legacy GetData pass as a last resort for host/API compatibility.
                if not self._legacy_getdata_fallback:
                    legacy_get_data = getattr(rd, "GetData", None)
                    if callable(legacy_get_data):
                        try:
                            with warnings.catch_warnings():
                                warnings.simplefilter("ignore")
                                warnings.filterwarnings(
                                    "ignore",
                                    message=".*BaseList2D\\.GetData is deprecated.*",
                                )
                                legacy_data = legacy_get_data()
                        except Exception:
                            legacy_data = None
                        if legacy_data is not None:
                            self._set_render_resolution(c4d_module, legacy_data, width, height, force_preview_render)
                            render_result = None
                            for args in (
                                (doc, legacy_data, bitmap, flags, None),
                                (doc, legacy_data, bitmap, flags),
                            ):
                                try:
                                    render_result = render_fn(*args)
                                    break
                                except TypeError:
                                    continue
                                except Exception:
                                    render_result = None
                                    break
                            if render_result is not None and self._render_result_ok(c4d_module, render_result):
                                rendered_rgba = self._bitmap_to_rgba(c4d_module, bitmap, width, height)
                                if rendered_rgba is not None:
                                    return rendered_rgba
                return None

            use_preview = bool(self._force_preview_render and not self._preview_render_disabled)
            rgba = _render_once(use_preview)
            if (
                self._renderdocument_redraw_retry
                and not (self._capture_due_draw_delegated or self._deferred_capture_pending)
                and (rgba is None or self._looks_black_rgb(rgba, width=width, height=height))
            ):
                if self._force_main_view_redraw():
                    retry = _render_once(use_preview)
                    if retry is not None and not self._looks_black_rgb(retry, width=width, height=height):
                        rgba = retry
            if rgba is None:
                if self._preview_render_fallback:
                    fallback_preview = not use_preview
                    rgba = _render_once(fallback_preview)
                    if rgba is not None:
                        self._last_color_source = "render_document"
                        if use_preview:
                            self._preview_render_disabled = True
                            logger.warning(
                                "Preview render failed; falling back to non-preview RenderDocument capture."
                            )
                        else:
                            self._force_preview_render = True
                            self._preview_render_disabled = False
                            logger.warning(
                                "Non-preview RenderDocument failed; promoting to preview RenderDocument capture."
                            )
            elif (
                use_preview
                and self._preview_render_fallback
                and self._looks_black_rgb(rgba, width=width, height=height)
            ):
                # Retry preview once after a forced redraw before downgrading to non-preview.
                if (self._renderdocument_redraw_retry and not (self._capture_due_draw_delegated or self._deferred_capture_pending)
                        and self._force_main_view_redraw()):
                    preview_retry = _render_once(True)
                    if preview_retry is not None and not self._looks_black_rgb(preview_retry, width=width, height=height):
                        self._last_color_source = "render_document"
                        return preview_retry

                fallback = _render_once(False)
                if fallback is not None and not self._looks_black_rgb(fallback, width=width, height=height):
                    self._preview_render_disabled = True
                    self._last_color_source = "render_document"
                    logger.warning(
                        "Preview render produced black frames; falling back to non-preview RenderDocument capture."
                    )
                    return fallback
                if fallback is not None:
                    rgba = fallback
            elif (
                (not use_preview)
                and self._preview_render_fallback
                and self._looks_black_rgb(rgba, width=width, height=height)
            ):
                # Non-preview can return black frames on some C4D builds even when preview works.
                fallback = _render_once(True)
                if fallback is not None and not self._looks_black_rgb(fallback, width=width, height=height):
                    self._force_preview_render = True
                    self._preview_render_disabled = False
                    self._last_color_source = "render_document"
                    logger.warning(
                        "Non-preview RenderDocument produced black frames; promoting to preview RenderDocument capture."
                    )
                    return fallback
                if fallback is not None:
                    rgba = fallback

        if rgba is None or self._looks_black_rgb(rgba, width=width, height=height):
            screen_rgba = self._capture_rgba_screencapture(c4d_module, doc, width, height)
            if screen_rgba is not None and not self._looks_black_rgb(screen_rgba, width=width, height=height):
                self._last_color_source = "screen_capture"
                return screen_rgba
            if rgba is None:
                return None

        self._last_color_source = "render_document"
        return rgba

    def _capture_rgba_screencapture(self, c4d_module: Any, doc: Any, width: int, height: int) -> Optional[bytes]:
        if not self._screen_capture_fallback:
            return None
        if sys.platform != "darwin":
            return None

        base_draw = None
        try:
            base_draw = doc.GetActiveBaseDraw() or doc.GetRenderBaseDraw()
        except Exception:
            base_draw = None
        if base_draw is None:
            return None

        get_frame_screen = getattr(base_draw, "GetFrameScreen", None)
        if not callable(get_frame_screen):
            return None

        try:
            frame = get_frame_screen()
        except Exception:
            return None
        if not isinstance(frame, dict):
            return None

        try:
            cl = float(frame.get("cl"))
            ct = float(frame.get("ct"))
            cr = float(frame.get("cr"))
            cb = float(frame.get("cb"))
        except Exception:
            return None
        if not all(math.isfinite(v) for v in (cl, ct, cr, cb)):
            return None

        scale = 1.0
        for key in ("windowScale", "window_scale", "frameScale"):
            raw_scale = frame.get(key)
            if raw_scale is None:
                continue
            try:
                parsed = float(raw_scale)
            except Exception:
                continue
            if math.isfinite(parsed) and parsed > 0.0:
                scale = parsed
                break

        x = int(round(min(cl, cr) * scale))
        y = int(round(min(ct, cb) * scale))
        w = int(round(abs(cr - cl) * scale))
        h = int(round(abs(cb - ct) * scale))
        if w < 2 or h < 2:
            return None

        tmp_path = ""
        try:
            with tempfile.NamedTemporaryFile(prefix="omniscient_c4d_capture_", suffix=".png", delete=False) as tmp:
                tmp_path = tmp.name

            cmd = [
                "/usr/sbin/screencapture",
                "-x",
                "-R{0},{1},{2},{3}".format(x, y, w, h),
                tmp_path,
            ]
            proc = subprocess.run(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=self._screen_capture_timeout_s,
                check=False,
            )
            if proc.returncode != 0 or not os.path.exists(tmp_path):
                return None

            bitmap = c4d_module.bitmaps.BaseBitmap()
            init_arg: Any = tmp_path
            storage_module = getattr(c4d_module, "storage", None)
            filename_cls = getattr(storage_module, "Filename", None) if storage_module is not None else None
            if callable(filename_cls):
                try:
                    init_arg = filename_cls(tmp_path)
                except Exception:
                    init_arg = tmp_path
            init_result = bitmap.Init(init_arg)
            if isinstance(init_result, tuple):
                init_result = init_result[0]
            ok_code = getattr(c4d_module, "IMAGERESULT_OK", None)
            if ok_code is not None and init_result != ok_code:
                return None

            src_w = int(getattr(bitmap, "GetBw", lambda: w)())
            src_h = int(getattr(bitmap, "GetBh", lambda: h)())
            if src_w < 2 or src_h < 2:
                return None
            rgba = self._bitmap_to_rgba(c4d_module, bitmap, src_w, src_h)
            if rgba is None:
                return None
            if src_w != int(width) or src_h != int(height):
                return self._resize_rgba_nearest(rgba, src_w, src_h, int(width), int(height))
            return rgba
        except Exception:
            return None
        finally:
            if tmp_path:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    @staticmethod
    def _resize_rgba_nearest(
        rgba: bytes,
        src_w: int,
        src_h: int,
        dst_w: int,
        dst_h: int,
    ) -> bytes:
        if src_w <= 0 or src_h <= 0 or dst_w <= 0 or dst_h <= 0:
            return rgba
        if src_w == dst_w and src_h == dst_h:
            return rgba

        out = bytearray(dst_w * dst_h * 4)
        x_ratio = float(src_w) / float(dst_w)
        y_ratio = float(src_h) / float(dst_h)

        for y in range(dst_h):
            sy = min(src_h - 1, int(y * y_ratio))
            for x in range(dst_w):
                sx = min(src_w - 1, int(x * x_ratio))
                src_idx = (sy * src_w + sx) * 4
                dst_idx = (y * dst_w + x) * 4
                out[dst_idx:dst_idx + 4] = rgba[src_idx:src_idx + 4]
        return bytes(out)

    def _extract_render_data_variants(self, render_data: Any) -> List[Any]:
        variants: List[Any] = []

        def _append_unique(value: Any) -> None:
            if value is None:
                return
            for existing in variants:
                if existing is value:
                    return
            variants.append(value)

        for getter in ("GetDataInstance",):
            fn = getattr(render_data, getter, None)
            if not callable(fn):
                continue
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    warnings.filterwarnings(
                        "ignore",
                        message=".*BaseList2D\\.GetData is deprecated.*",
                    )
                    result = fn()
            except Exception:
                continue
            if result is None:
                continue
            _append_unique(result)
            clone_fn = getattr(result, "GetClone", None)
            if callable(clone_fn):
                try:
                    cloned = clone_fn()
                except TypeError:
                    try:
                        cloned = clone_fn(0)
                    except Exception:
                        cloned = None
                except Exception:
                    cloned = None
                _append_unique(cloned)

        _append_unique(render_data)
        return variants

    def _extract_render_data(self, render_data: Any) -> Any:
        variants = self._extract_render_data_variants(render_data)
        if variants:
            return variants[0]
        return render_data

    def _capture_rgba_native(self, width: int, height: int) -> Optional[bytes]:
        if self._native_capture_disabled:
            return None
        if not self._native_boundary.is_enabled():
            return None
        if time.monotonic() < float(self._native_capture_suspended_until_mono):
            return None

        # Experimental offscreen BaseDraw capture — arbitrary resolution, overlay-free.
        if self._offscreen_capture:
            return self._capture_rgba_offscreen(width, height)

        if not (self._capture_due_draw_delegated or self._deferred_capture_pending) and self._native_force_redraw and self._native_force_redraw_interval > 0:
            self._native_force_redraw_counter += 1
            if (self._native_force_redraw_counter % int(self._native_force_redraw_interval)) == 0:
                self._force_main_view_redraw()

        self._stats.native_frames_attempted += 1
        supports_bgra_fn = getattr(self._native_boundary, "supports_final_bgra", None)
        use_bgra = bool(self._final_bgra_enabled and callable(supports_bgra_fn) and supports_bgra_fn())
        flags = int(self._native_capture_flags)
        if use_bgra:
            flags |= NATIVE_CAPTURE_FLAG_FINAL_BGRA
        self._last_native_capture_bgra = use_bgra
        last_rc: Optional[int] = None
        last_err = ""
        rgba = self._call_native_capture(width, height, flags)
        if rgba is None:
            last_rc = self._native_boundary.last_capture_rc()
            last_err = self._native_boundary.last_error() or ""
            if last_rc == NATIVE_CAPTURE_NOT_READY:
                suspend_s = max(0.0, float(self._native_not_ready_suspend_ms) / 1000.0)
                if suspend_s > 0.0:
                    self._native_capture_suspended_until_mono = max(
                        float(self._native_capture_suspended_until_mono),
                        time.monotonic() + suspend_s,
                    )

            now = time.monotonic()
            should_retry = (
                last_rc == NATIVE_CAPTURE_BLACK_FRAME
                and not (self._capture_due_draw_delegated or self._deferred_capture_pending)
                and self._native_black_retry_redraw
                and (now - self._native_last_black_retry_ts) >= self._native_black_retry_cooldown_s
            )
            if should_retry:
                self._native_last_black_retry_ts = now
                if self._force_main_view_redraw():
                    rgba = self._call_native_capture(width, height, flags)
                    if rgba is not None:
                        last_rc = None
                        last_err = ""
                    else:
                        last_rc = self._native_boundary.last_capture_rc()
                        last_err = self._native_boundary.last_error() or ""

        if rgba is None:
            if last_rc != NATIVE_CAPTURE_NOT_READY:
                self._stats.native_frames_failed += 1
            self._mark_native_failure(last_rc, last_err)
            if last_rc == NATIVE_CAPTURE_ENOSYS:
                self._native_capture_disabled = True
                if self._renderdocument_fallback:
                    logger.info("Native boundary capture is not implemented; using RenderDocument fallback.")
                else:
                    logger.info("Native boundary capture is not implemented; RenderDocument fallback is disabled.")
                return None
            signature = "{0}|{1}".format(last_rc, last_err)
            if signature != self._native_last_failure_signature:
                self._native_last_failure_signature = signature
                if last_rc == NATIVE_CAPTURE_NOT_READY:
                    logger.info(
                        "Native boundary capture temporarily not ready (rc=%s, err=%s); reusing last good frame when available.",
                        last_rc,
                        last_err or "none",
                    )
                elif self._renderdocument_fallback:
                    logger.warning(
                        "Native boundary capture failed (rc=%s, err=%s); using RenderDocument fallback.",
                        last_rc,
                        last_err or "none",
                    )
                else:
                    logger.warning(
                        "Native boundary capture failed (rc=%s, err=%s); RenderDocument fallback is disabled.",
                        last_rc,
                        last_err or "none",
                    )
            return None

        expected_len = int(width) * int(height) * 4
        if len(rgba) < expected_len:
            self._stats.native_frames_failed += 1
            self._mark_native_failure(None, "native boundary returned unexpected payload size")
            if not self._native_size_error_logged:
                logger.warning(
                    "Native boundary returned unexpected payload size: got %d bytes, expected %d.",
                    len(rgba),
                    expected_len,
                )
                self._native_size_error_logged = True
            self._native_capture_disabled = True
            return None
        if len(rgba) > expected_len:
            if not self._native_size_error_logged:
                logger.warning(
                    "Native boundary returned oversized payload: got %d bytes, expected %d; truncating frame.",
                    len(rgba),
                    expected_len,
                )
                self._native_size_error_logged = True
            rgba = bytes(rgba[:expected_len])
        if self._looks_all_zero_rgba(rgba):
            self._stats.native_frames_failed += 1
            self._mark_native_failure(None, "native boundary returned all-zero rgba frame")
            return None
        if self._looks_black_rgb(rgba, width=width, height=height):
            self._stats.native_frames_failed += 1
            self._mark_native_failure(NATIVE_CAPTURE_BLACK_FRAME, "native boundary produced black rgb frame")
            if not self._native_black_fallback_logged:
                if self._renderdocument_fallback:
                    logger.warning("Native boundary produced black frames; using RenderDocument fallback.")
                else:
                    logger.warning("Native boundary produced black frames; RenderDocument fallback is disabled.")
                self._native_black_fallback_logged = True
            return None
        self._stats.native_frames_captured += 1
        self._mark_native_success()
        if not self._native_active_logged:
            self._native_active_logged = True
            logger.info("Native boundary capture is active.")
        return rgba

    def _call_native_capture(self, width: int, height: int, flags: int) -> Optional[bytes]:
        started = time.perf_counter()
        if self._capture_due_draw_delegated:
            self._capture_due_capture_called = True
        options = {"flags": flags}
        if self._capture_due_draw_delegated:
            options["capture_due_draw"] = True
        rgba = self._native_boundary.capture_rgba(width, height, **options)
        if (rgba is None and self._capture_due_redraw is not None
                and self._native_boundary.last_capture_rc() == NATIVE_CAPTURE_DRAW_REQUIRED):
            redraw, self._capture_due_redraw = self._capture_due_redraw, None
            redraw()
            rgba = self._native_boundary.capture_rgba(width, height, flags=flags)
        if rgba is not None and self._capture_due_completed is not None:
            self._capture_due_completed(getattr(self._native_boundary, "last_capture_render_epoch_ns", 0))
            self._capture_due_completed = None
        self._captured_pose = getattr(self._native_boundary, "last_capture_pose", None) if rgba is not None else None
        document_identity = getattr(self._native_boundary, "last_capture_document_identity", 0)
        if isinstance(document_identity, int) and document_identity:
            if self._native_document_identity is not None and document_identity != self._native_document_identity:
                self._native_document_identity = document_identity
                self._invalidate_frame_cache()
                return None
            self._native_document_identity = document_identity
        elapsed_ms = max(0.0, (time.perf_counter() - started) * 1000.0)
        threshold_ms = float(self._native_call_slow_ms)
        if threshold_ms <= 0.0 or elapsed_ms < threshold_ms:
            return rgba

        now = time.monotonic()
        if (now - self._native_last_slow_log_ts) < float(self._native_call_slow_log_interval_s):
            return rgba
        self._native_last_slow_log_ts = now
        logger.warning(
            "Native capture call was slow (%.1f ms, threshold=%.1f ms, size=%dx%d, flags=%d, rc=%s, err=%s).",
            elapsed_ms,
            threshold_ms,
            int(width),
            int(height),
            int(flags),
            self._native_boundary.last_capture_rc(),
            self._native_boundary.last_error() or "none",
        )
        return rgba

    def _capture_rgba_offscreen(self, width: int, height: int) -> Optional[bytes]:
        """Offscreen BaseDraw capture path — experimental."""
        self._stats.native_frames_attempted += 1
        if self._latency_telemetry_enabled:
            self._captured_pose = None
        started = time.perf_counter()
        rgba = self._native_boundary.capture_offscreen_rgba(width, height)
        elapsed_ms = max(0.0, (time.perf_counter() - started) * 1000.0)
        if rgba is not None:
            self._stats.native_frames_captured += 1
            if elapsed_ms > 50.0:
                logger.info("Offscreen capture: %.1f ms (%dx%d)", elapsed_ms, width, height)
            return rgba
        self._stats.native_frames_failed += 1
        rc = self._native_boundary.last_capture_rc()
        err = self._native_boundary.last_error() or "none"
        logger.warning("Offscreen capture failed: rc=%s err=%s (%.1f ms)", rc, err, elapsed_ms)
        return None

    def _maybe_refresh_stale_native_frame(self, rgba_top_down: bytes, width: int, height: int) -> Tuple[bytes, bool]:
        identical_frame = False
        if self._last_rgba_top_down and len(self._last_rgba_top_down) == len(rgba_top_down):
            identical_frame = bool(rgba_top_down == self._last_rgba_top_down)
        self._last_rgba_top_down = rgba_top_down

        if identical_frame:
            self._identical_frame_streak += 1
            if self._identical_frame_streak > self._max_identical_frame_streak:
                self._max_identical_frame_streak = int(self._identical_frame_streak)
        else:
            self._identical_frame_streak = 0

        threshold = int(self._native_stale_redraw_streak)
        if (
            (self._capture_due_draw_delegated or self._deferred_capture_pending)
            or threshold <= 0
            or not identical_frame
            or self._identical_frame_streak < threshold
            or not self._has_recent_control_trace()
            or not self._native_boundary.is_enabled()
            or self._native_capture_disabled
        ):
            return rgba_top_down, identical_frame

        now = time.monotonic()
        if (now - self._native_last_stale_redraw_ts) < float(self._native_stale_redraw_cooldown_s):
            return rgba_top_down, identical_frame

        self._native_last_stale_redraw_ts = now
        self._native_stale_redraw_attempts += 1
        if not self._force_main_view_redraw():
            self._native_stale_redraw_unavailable += 1
            return rgba_top_down, identical_frame

        refreshed = self._capture_rgba_native(width, height)
        if refreshed is None or len(refreshed) != len(rgba_top_down):
            self._native_stale_redraw_unavailable += 1
            return rgba_top_down, identical_frame
        if refreshed == rgba_top_down:
            self._native_stale_redraw_nochange += 1
            return rgba_top_down, identical_frame

        self._last_rgba_top_down = refreshed
        self._identical_frame_streak = 0
        self._native_stale_redraw_successes += 1
        logger.info(
            "Viewport capture refreshed stale native frame after %d identical frame(s).",
            threshold,
        )
        return refreshed, False

    def _maybe_disable_worker_native_on_stale_identical(self) -> bool:
        threshold = int(self._native_stale_redraw_streak)
        if (
            threshold <= 0
            or self._identical_frame_streak < threshold
            or not self._has_recent_control_trace()
            or self._worker_native_unavailable
        ):
            return False
        self._worker_native_unavailable = True
        logger.warning(
            "Worker native cached capture observed %d identical frame(s) during active control; "
            "falling back to main-thread native capture.",
            int(self._identical_frame_streak),
        )
        return True

    def _maybe_refresh_stale_screen_capture(
        self,
        c4d_module: Any,
        doc: Any,
        rgba_top_down: bytes,
        width: int,
        height: int,
        identical_frame: bool,
    ) -> Tuple[bytes, bool]:
        threshold = int(self._stale_screen_capture_streak)
        if threshold <= 0:
            return rgba_top_down, identical_frame
        if not identical_frame or self._identical_frame_streak < threshold:
            return rgba_top_down, identical_frame

        screen_rgba = self._capture_rgba_screencapture(c4d_module, doc, width, height)
        if screen_rgba is None or len(screen_rgba) != len(rgba_top_down):
            return rgba_top_down, identical_frame
        if self._looks_black_rgb(screen_rgba, width=width, height=height):
            return rgba_top_down, identical_frame
        if screen_rgba == rgba_top_down:
            return rgba_top_down, identical_frame

        self._last_rgba_top_down = screen_rgba
        self._identical_frame_streak = 0
        self._last_color_source = "screen_capture"
        logger.info(
            "Viewport capture stale-frame fallback: switched to screen capture after %d identical frame(s).",
            threshold,
        )
        return screen_rgba, False

    def _maybe_log_capture_heartbeat(self) -> None:
        interval = max(1, int(self._capture_heartbeat_interval))
        written = int(self._stats.frames_written)
        if written <= 0:
            return
        if (written - int(self._capture_heartbeat_last)) < interval:
            return
        self._capture_heartbeat_last = written
        logger.info(
            "Viewport capture heartbeat: frames=%d native=%d failed=%d capture_ms=%.1f p95=%.1f write_ms=%.1f "
            "shm_overwrite=%d shm_busy=%d identical_streak=%d stale_redraw[a=%d ok=%d same=%d miss=%d]",
            written,
            int(self._stats.native_frames_captured),
            int(self._stats.native_frames_failed),
            float(self._stats.last_capture_ms),
            float(self._stats.capture_p95_ms()),
            float(self._stats.last_write_ms),
            int(self._shm_writer.stats.frames_overwritten_ready),
            int(self._shm_writer.stats.frames_dropped_busy),
            int(self._identical_frame_streak),
            int(self._native_stale_redraw_attempts),
            int(self._native_stale_redraw_successes),
            int(self._native_stale_redraw_nochange),
            int(self._native_stale_redraw_unavailable),
        )

    def _mark_native_failure(self, rc: Optional[int], err: str) -> None:
        if rc in (NATIVE_CAPTURE_BLACK_FRAME, NATIVE_CAPTURE_NOT_READY):
            # Black-frame and not-ready returns can be intermittent while a viewport is warming up.
            # Keep native capture active and avoid pinning the session to RenderDocument.
            self._native_consecutive_failures = 0
            return
        self._native_consecutive_failures += 1
        threshold = int(self._native_disable_after_failures)
        if threshold <= 0:
            return
        if self._native_capture_disabled:
            return
        if self._native_consecutive_failures < threshold:
            return

        reason = str(err or ("native capture failed with code {0}".format(rc) if rc is not None else "native capture failed"))
        self._native_capture_disabled = True
        self._native_disabled_reason = reason
        logger.warning(
            "Native boundary disabled for this session after %d consecutive failures (%s).",
            self._native_consecutive_failures,
            reason,
        )

    def _mark_native_success(self) -> None:
        self._native_consecutive_failures = 0
        self._native_disabled_reason = ""
        self._native_last_failure_signature = ""

    @staticmethod
    def _create_enabled_native_boundary() -> NativeCaptureBoundary:
        return NativeCaptureBoundary(enabled=True)

    def _maybe_enable_native_on_black(self) -> None:
        if not self._native_auto_enable_on_black:
            return
        if self._native_capture_env_explicit:
            return
        if self._native_auto_enable_attempted:
            return
        if self._native_boundary.is_enabled():
            return
        if self._black_frame_streak < int(self._native_auto_enable_black_streak):
            return
        self._native_auto_enable_attempted = True
        self._native_auto_enable_error = ""
        try:
            candidate = self._create_enabled_native_boundary()
        except Exception as exc:
            self._native_auto_enable_error = "native boundary auto-enable failed: {0}".format(exc)
            logger.warning("Viewport black-frame recovery: %s", self._native_auto_enable_error)
            return

        if candidate.is_available():
            self._native_boundary = candidate
            loaded = candidate.loaded_path() or "<unknown>"
            logger.warning(
                "Viewport black-frame recovery: auto-enabled native capture boundary (%s).",
                loaded,
            )
            return

        self._native_auto_enable_error = candidate.last_error() or "native boundary unavailable"
        logger.warning(
            "Viewport black-frame recovery: native auto-enable failed (%s).",
            self._native_auto_enable_error,
        )

    @staticmethod
    def _force_main_view_redraw() -> bool:
        try:
            import c4d  # type: ignore
        except Exception:
            return False
        if not ViewportCapture._is_main_thread_and_no_draw_thread(c4d):
            return False

        draw_views = getattr(c4d, "DrawViews", None)
        if not callable(draw_views):
            return False

        # Hint C4D that a redraw is required before forcing a synchronous draw.
        event_add = getattr(c4d, "EventAdd", None)
        if callable(event_add):
            try:
                event_force = getattr(c4d, "EVENT_FORCEREDRAW", None)
                if event_force is None:
                    event_add()
                else:
                    event_add(int(event_force))
            except Exception:
                pass

        flags = int(getattr(c4d, "DRAWFLAGS_NO_THREAD", 0))
        flags |= int(getattr(c4d, "DRAWFLAGS_NO_ANIMATION", 0))
        flags |= int(getattr(c4d, "DRAWFLAGS_ONLY_ACTIVE_VIEW", 0))
        flags |= int(getattr(c4d, "DRAWFLAGS_FORCEFULLREDRAW", 0))
        flags_only_bd = int(getattr(c4d, "DRAWFLAGS_ONLY_BASEDRAW", 0))
        active_bd = None
        try:
            docs_api = getattr(c4d, "documents", None)
            get_active_doc = getattr(docs_api, "GetActiveDocument", None) if docs_api is not None else None
            doc = get_active_doc() if callable(get_active_doc) else None
            get_active_bd = getattr(doc, "GetActiveBaseDraw", None) if doc is not None else None
            active_bd = get_active_bd() if callable(get_active_bd) else None
        except Exception:
            active_bd = None

        if active_bd is not None:
            scoped_flags = flags | flags_only_bd
            for args in ((scoped_flags, active_bd), (scoped_flags,)):
                try:
                    result = draw_views(*args)
                    if bool(result):
                        return True
                except TypeError:
                    continue
                except Exception:
                    return False

        for args in ((flags,), (flags, None)):
            try:
                result = draw_views(*args)
                return bool(result)
            except TypeError:
                continue
            except Exception:
                return False
        return False

    @staticmethod
    def _is_main_thread_and_no_draw_thread(c4d_module: Any) -> bool:
        threading_module = getattr(c4d_module, "threading", None)
        if threading_module is None:
            return True

        no_draw_check = getattr(threading_module, "GeIsMainThreadAndNoDrawThread", None)
        if callable(no_draw_check):
            try:
                return bool(no_draw_check())
            except Exception:
                return False

        main_check = getattr(threading_module, "GeIsMainThread", None)
        if callable(main_check):
            try:
                return bool(main_check())
            except Exception:
                return False
        return True

    @staticmethod
    def _set_render_resolution(
        c4d_module: Any,
        render_data: Any,
        width: int,
        height: int,
        force_preview_render: bool,
    ) -> None:
        key_x = getattr(c4d_module, "RDATA_XRES", None)
        key_y = getattr(c4d_module, "RDATA_YRES", None)
        key_engine = getattr(c4d_module, "RDATA_RENDERENGINE", None)
        engine_preview = getattr(c4d_module, "RDATA_RENDERENGINE_PREVIEWHARDWARE", None)

        if key_x is not None:
            try:
                render_data[key_x] = int(width)
            except Exception:
                pass
        if key_y is not None:
            try:
                render_data[key_y] = int(height)
            except Exception:
                pass
        if force_preview_render and key_engine is not None and engine_preview is not None:
            try:
                render_data[key_engine] = engine_preview
            except Exception:
                pass

    def _build_render_flags(self, c4d_module: Any, force_preview_render: Optional[bool] = None) -> int:
        if force_preview_render is None:
            force_preview_render = self._force_preview_render
        flags = int(getattr(c4d_module, "RENDERFLAGS_EXTERNAL", 0))
        if force_preview_render:
            flags |= int(getattr(c4d_module, "RENDERFLAGS_PREVIEWRENDER", 0))
        if self._unsafe_no_document_clone:
            flags |= int(getattr(c4d_module, "RENDERFLAGS_NODOCUMENTCLONE", 0))
        return flags

    @staticmethod
    def _render_result_ok(c4d_module: Any, result: Any) -> bool:
        if isinstance(result, tuple):
            if not result:
                return False
            return ViewportCapture._render_result_ok(c4d_module, result[0])
        if isinstance(result, bool):
            return result
        if result is None:
            # Some API variants do not return an explicit status.
            return True
        if isinstance(result, int):
            ok = getattr(c4d_module, "RENDERRESULT_OK", None)
            return int(result) == int(ok if ok is not None else 0)
        return bool(result)

    @staticmethod
    def _bitmap_to_rgba(c4d_module: Any, bitmap: Any, width: int, height: int) -> Optional[bytes]:
        get_pixel_cnt = getattr(bitmap, "GetPixelCnt", None)
        pixel_count_flags = getattr(c4d_module, "PIXELCNT_0", 0)
        color_argb = getattr(c4d_module, "COLORMODE_ARGB", None)
        color_rgb = getattr(c4d_module, "COLORMODE_RGB", None)

        if callable(get_pixel_cnt) and color_argb is not None:
            raw = bytearray(width * height * 4)
            row_bytes = width * 4
            row_buffer = bytearray(row_bytes)
            ok = True
            for y in range(height):
                start = y * row_bytes
                try:
                    call_ok = get_pixel_cnt(0, y, width, row_buffer, 4, color_argb, pixel_count_flags)
                except Exception:
                    ok = False
                    break
                if call_ok is False:
                    ok = False
                    break
                raw[start:start + row_bytes] = row_buffer
            if ok:
                rgba = ViewportCapture._argb_to_rgba(raw)
                if not ViewportCapture._looks_all_zero_rgba(rgba):
                    return rgba

        if callable(get_pixel_cnt) and color_rgb is not None:
            raw_rgb = bytearray(width * height * 3)
            row_bytes = width * 3
            row_buffer = bytearray(row_bytes)
            ok = True
            for y in range(height):
                start = y * row_bytes
                try:
                    call_ok = get_pixel_cnt(0, y, width, row_buffer, 3, color_rgb, pixel_count_flags)
                except Exception:
                    ok = False
                    break
                if call_ok is False:
                    ok = False
                    break
                raw_rgb[start:start + row_bytes] = row_buffer
            if ok:
                rgba = bytearray(width * height * 4)
                src = 0
                dst = 0
                while src < len(raw_rgb):
                    rgba[dst + 0] = raw_rgb[src + 0]
                    rgba[dst + 1] = raw_rgb[src + 1]
                    rgba[dst + 2] = raw_rgb[src + 2]
                    rgba[dst + 3] = 0xFF
                    src += 3
                    dst += 4
                candidate = bytes(rgba)
                if not ViewportCapture._looks_all_zero_rgba(candidate):
                    return candidate

        # Keep this as a last resort: per-pixel access is significantly slower than
        # bulk GetPixelCnt paths and can stall the C4D UI at stream resolutions.
        get_pixel = getattr(bitmap, "GetPixel", None)
        if callable(get_pixel):
            raw = bytearray(width * height * 4)
            offset = 0
            for y in range(height):
                for x in range(width):
                    try:
                        pixel = get_pixel(x, y)
                    except Exception:
                        return None
                    if isinstance(pixel, (tuple, list)) and len(pixel) >= 3:
                        r = int(pixel[0]) & 0xFF
                        g = int(pixel[1]) & 0xFF
                        b = int(pixel[2]) & 0xFF
                    else:
                        r = g = b = 0
                    raw[offset + 0] = r
                    raw[offset + 1] = g
                    raw[offset + 2] = b
                    raw[offset + 3] = 0xFF
                    offset += 4
            candidate = bytes(raw)
            if not ViewportCapture._looks_all_zero_rgba(candidate):
                return candidate

        return None

    @staticmethod
    def _looks_all_zero_rgba(rgba: bytes) -> bool:
        if not rgba:
            return True
        return not any(rgba)

    @staticmethod
    def _sample_rgba_signal(
        rgba: bytes,
        *,
        width: int,
        height: int,
        sample_step: int = 64,
    ) -> Tuple[float, float]:
        if not rgba or width <= 0 or height <= 0:
            return 0.0, 0.0

        step = max(1, int(sample_step))
        stride = max(1, int(width)) * 4
        if stride <= 0:
            return 0.0, 0.0
        limit = len(rgba) - (len(rgba) % 4)
        if limit <= 0:
            return 0.0, 0.0

        nonblack = 0
        samples = 0
        luma_sum = 0.0

        y = 0
        while y < int(height):
            row_start = y * stride
            if row_start >= limit:
                break
            x = 0
            while x < int(width):
                idx = row_start + (x * 4)
                if idx + 2 >= limit:
                    break
                r = int(rgba[idx + 0])
                g = int(rgba[idx + 1])
                b = int(rgba[idx + 2])
                if r or g or b:
                    nonblack += 1
                luma_sum += ((0.2126 * float(r)) + (0.7152 * float(g)) + (0.0722 * float(b))) / 255.0
                samples += 1
                x += step
            y += step

        if samples <= 0:
            return 0.0, 0.0
        return float(luma_sum / float(samples)), float(nonblack / float(samples))

    def _looks_black_rgb(
        self,
        rgba: bytes,
        *,
        width: int,
        height: int,
        sampled_luma: Optional[float] = None,
        sampled_nonblack_ratio: Optional[float] = None,
    ) -> bool:
        if not rgba:
            return True
        luma = float(sampled_luma) if sampled_luma is not None else None
        nonblack_ratio = (
            float(sampled_nonblack_ratio) if sampled_nonblack_ratio is not None else None
        )
        if luma is None or nonblack_ratio is None:
            luma, nonblack_ratio = self._sample_rgba_signal(
                rgba,
                width=width,
                height=height,
                sample_step=max(8, int(self._black_ratio_sample_step)),
            )
        if nonblack_ratio > float(self._black_nonblack_ratio_threshold):
            return False
        if luma > float(self._black_luma_threshold):
            return False
        # Confirm via full scan only when sampled signal indicates a likely black frame.
        return self._looks_all_black_rgb(rgba)

    def _has_recent_control_trace(self) -> bool:
        return bool(self._control_trace_overlay())

    @staticmethod
    def _looks_all_black_rgb(rgba: bytes) -> bool:
        if not rgba:
            return True
        limit = len(rgba) - (len(rgba) % 4)
        idx = 0
        while idx < limit:
            if rgba[idx + 0] or rgba[idx + 1] or rgba[idx + 2]:
                return False
            idx += 4
        return True

    @staticmethod
    def _argb_to_rgba(raw_argb: bytearray) -> bytes:
        rgba = bytearray(len(raw_argb))
        src = 0
        dst = 0
        while src + 3 < len(raw_argb):
            a = raw_argb[src + 0]
            r = raw_argb[src + 1]
            g = raw_argb[src + 2]
            b = raw_argb[src + 3]
            rgba[dst + 0] = r
            rgba[dst + 1] = g
            rgba[dst + 2] = b
            rgba[dst + 3] = a
            src += 4
            dst += 4
        return bytes(rgba)

    @staticmethod
    def _flip_vertical_rgba(rgba_top_down: bytes, width: int, height: int) -> bytes:
        stride = int(width) * 4
        flipped = bytearray(len(rgba_top_down))
        for src_y in range(int(height)):
            dst_y = int(height) - 1 - src_y
            src_start = src_y * stride
            dst_start = dst_y * stride
            flipped[dst_start:dst_start + stride] = rgba_top_down[src_start:src_start + stride]
        return bytes(flipped)

    @staticmethod
    def _flip_vertical_f32(depth_top_down: bytes, width: int, height: int) -> bytes:
        stride = int(width) * 4
        expected = stride * int(height)
        if len(depth_top_down) != expected:
            return depth_top_down
        flipped = bytearray(expected)
        for src_y in range(int(height)):
            dst_y = int(height) - 1 - src_y
            src_start = src_y * stride
            dst_start = dst_y * stride
            flipped[dst_start:dst_start + stride] = depth_top_down[src_start:src_start + stride]
        return bytes(flipped)

    def _build_frame_metadata(
        self,
        *,
        c4d_module: Any,
        doc: Any,
        frame_id: int,
        width: int,
        height: int,
        capture_time_ns: int,
    ) -> Dict[str, Any]:
        view_matrix = list(_IDENTITY_4X4_COL_MAJOR)
        proj_matrix = list(_IDENTITY_4X4_COL_MAJOR)
        near = 0.1
        far = 1000.0
        is_ortho = False
        is_reverse_z = False

        if self._basedraw_introspection:
            base_draw = None
            try:
                base_draw = doc.GetRenderBaseDraw() or doc.GetActiveBaseDraw()
            except Exception:
                base_draw = None

            if base_draw is not None:
                view_matrix = self._read_base_draw_matrix(
                    c4d_module,
                    base_draw,
                    "DRAW_GET_VIEWMATRIX_INV_CAMERA",
                    view_matrix,
                )
                proj_matrix = self._read_base_draw_matrix(
                    c4d_module,
                    base_draw,
                    "DRAW_GET_VIEWMATRIX_PROJECTION",
                    proj_matrix,
                )

                camera = None
                get_scene_camera = getattr(base_draw, "GetSceneCamera", None)
                if callable(get_scene_camera):
                    try:
                        camera = get_scene_camera(doc)
                    except Exception:
                        camera = None
                if camera is not None:
                    near, far = self._camera_clip_planes(c4d_module, camera, near, far)
                    is_ortho = self._camera_is_ortho(c4d_module, camera)

        metadata = {
            "frame_id": int(frame_id),
            "width": int(width),
            "height": int(height),
            "viewMatrix": view_matrix,
            "projectionMatrix": proj_matrix,
            "near": float(near),
            "far": float(far),
            "isOrtho": bool(is_ortho),
            "isReverseZ": bool(is_reverse_z),
            "captureTimeNs": int(capture_time_ns),
        }
        self._attach_presentation(metadata, doc)
        self._attach_rendered_control(metadata)
        return metadata

    def set_presentation_framing(self, framing: Dict[str, str]) -> None:
        with self._lock:
            for mode, value in framing.items():
                if mode in self._presentation_framing and value in ("fit", "fill"):
                    self._presentation_framing[mode] = value

    def _attach_presentation(self, metadata, doc) -> None:
        # Helper 0dff3d6 src/protocol/frame.rs:101-141 requires these
        # mode/framing/generation fields to construct presentation SEI.
        pose = self._captured_pose if self._last_color_source == "native" else None
        acquisition = getattr(self._native_boundary, "last_capture_acquisition", None)
        mode = pose.get("mode") if pose else None
        if mode not in ("camera", "viewport") and doc is not None:
            try:
                mode = "camera" if doc.GetActiveBaseDraw().HasCameraLink() else "viewport"
            except Exception:
                pass
        if mode not in ("camera", "viewport"):
            mode = (self._last_good_frame.metadata["captureMode"] if self._last_good_frame else "viewport")
        framing = self._presentation_framing[mode]
        signature = (mode, framing, metadata["width"], metadata["height"])
        if signature != self._presentation_signature:
            self._presentation_signature = signature
            self._presentation_generation += 1
        metadata.update(captureMode=mode, framingMode=framing,
                        presentationGeneration=self._presentation_generation,
                        contentRect=[0, 0, metadata["width"], metadata["height"]],
                        projectionAvailable=False)
        if pose and isinstance(acquisition, dict):
            metadata.update(viewMatrix=list(pose["viewMatrix"]),
                            projectionMatrix=list(acquisition["projectionMatrix"]),
                            projectionAvailable=True)
            # C4D projection has perspective w=-z, orthographic w=1.
            metadata["isOrtho"] = metadata["projectionMatrix"][15] != 0
            near, far = acquisition.get("near"), acquisition.get("far")
            if (isinstance(near, (int, float)) and isinstance(far, (int, float))
                    and math.isfinite(near) and math.isfinite(far) and 0 < near < far):
                metadata.update(near=near, far=far)

    def _record_written_frame(self, frame) -> None:
        # Completion cannot be inserted into a slot already published. Retain
        # it in the host snapshot and carry the bounded history on later frames.
        complete_ns = time.time_ns()
        self._last_payload_metadata["hostPublishCompleteEpochNs"] = complete_ns
        self._host_frame_checkpoints.append({
            "frameId": frame.frame_id, "controlEventId": frame.metadata.get("controlEventId", 0),
            **{key: frame.metadata[key] for key in (
                "hostCaptureStartEpochNs", "hostCaptureReturnEpochNs", "hostPublishEpochNs",
                "nativeCaptureSource", "nativeCaptureRenderEpochNs") if key in frame.metadata},
            "hostPublishCompleteEpochNs": complete_ns,
            **(self._control_tag_reject[1] if self._control_tag_reject
               and self._control_tag_reject[0] == frame.frame_id else {})})

    def arm_capture_due_draw(self, redraw, completed=None) -> bool:
        self.finish_capture_due_draw()
        if (not self._post_draw_publish_enabled or self._offscreen_capture
                or self._native_capture_disabled or not self._native_boundary.is_enabled()
                or time.monotonic() < self._native_capture_suspended_until_mono):
            return False
        if not self._native_boundary.arm_capture_due_draw():
            return False
        self._capture_due_redraw = redraw
        self._capture_due_completed = completed
        self._capture_due_capture_called = False
        self._capture_due_draw_delegated = True
        return True

    def finish_capture_due_draw(self) -> None:
        if self._capture_due_draw_delegated:
            self._native_boundary.cancel_capture_due_draw()
        redraw = self._capture_due_redraw
        missed = self._capture_due_draw_delegated and not self._capture_due_capture_called
        self._capture_due_completed = None
        self._capture_due_redraw = None
        self._capture_due_draw_delegated = False
        if missed and redraw is not None:
            redraw()

    def arm_post_draw_publish(self) -> bool:
        if (not (self._post_draw_publish_enabled or self._deferred_read_ms is not None)
                or self._offscreen_capture):
            return False
        return self._native_boundary.arm_post_draw_publish()

    def record_host_checkpoint(self, stage, event_id, epoch_ns) -> None:
        if not self._latency_telemetry_enabled:
            return
        from .control_trace import positive_uint64
        event_id = positive_uint64(event_id)
        if event_id:
            with self._lock:
                self._host_checkpoints.append({"stage": stage, "controlEventId": event_id,
                                               "epochNs": int(epoch_ns)})

    def set_latency_telemetry_enabled(self, enabled: bool) -> None:
        enabled = bool(enabled)
        with self._lock:
            if enabled == self._latency_telemetry_enabled:
                return
            self._latency_telemetry_enabled = enabled
            self._host_checkpoints.clear()
            self._host_frame_checkpoints.clear()
            self._recent_control_traces.clear()
            self._control_tag_reject = None
            self._latest_control_trace = self._applied_control_pose = self._captured_pose = None
            self._last_payload_metadata = None
            self._latest_control_trace_expires_mono = 0.0
            self._native_boundary.set_pose_telemetry_enabled(enabled)

    def _attach_rendered_control(self, metadata) -> None:
        if not self._latency_telemetry_enabled:
            return
        metadata.update(nativeCaptureSource=getattr(self._native_boundary, "last_capture_source", "unknown")
                        if self._last_color_source == "native" and not self._last_frame_reused else "unknown",
                        nativeCaptureRenderEpochNs=getattr(self._native_boundary, "last_capture_render_epoch_ns", 0)
                        if self._last_color_source == "native" and not self._last_frame_reused else 0)
        from .control_trace import pose_matches, pose_mismatch_reason, matrix_max_ulp
        self._control_tag_reject = None
        if self._last_color_source != "native" or metadata.get("colorFrameReused", self._last_frame_reused):
            return
        pose = self._captured_pose
        if pose:
            metadata.update(viewMatrix=pose['viewMatrix'], captureMode=pose['mode'],
                            renderedCameraMatrix=pose['cameraMatrix'],
                            renderedPoseEpochNs=pose['renderEpochNs'])
        now = time.monotonic()
        with self._lock:
            entries = list(reversed(self._recent_control_traces))
        fresh = [entry for entry in entries if now <= entry['expiresMono']]
        # The draw-time epoch belongs to the pixels (including draw N-1 cache
        # copies). Select its newest preceding apply BEFORE checking pose or
        # expiry: neither a mismatch nor expiry may resurrect an older control.
        rendered_ns = pose.get('renderEpochNs', 0) if pose else 0
        entry = next((e for e in entries if e['applyNs'] <= rendered_ns), None)
        if entry and now <= entry['expiresMono'] and pose_matches(pose, entry['pose'], entry['applyNs']):
            metadata.update(entry['trace'])
            return
        # Diagnose the eligible apply, or the newest when the draw predates all.
        entry = entry or (entries[0] if entries else None)
        applied = entry['pose'] if entry else None
        reason = ('no_trace' if not entries else 'all_expired' if not fresh or (entry and now > entry['expiresMono'])
                  else pose_mismatch_reason(pose, applied, entry['applyNs']))
        self._control_tag_reject = (metadata['frame_id'], {
            'controlTagReject': reason,
            'controlTagCameraMaxUlp': matrix_max_ulp(pose.get('cameraMatrix') if pose else None,
                                                   applied.get('cameraMatrix') if applied else None),
            'controlTagViewMaxUlp': matrix_max_ulp(pose.get('viewMatrix') if pose else None,
                                                 applied.get('viewMatrix') if applied else None)})

    def update_control_trace(
        self,
        trace: Optional[Dict[str, Any]],
        *,
        expires_after_s: float = 0.75,
    ) -> None:
        if not isinstance(trace, dict):
            with self._lock:
                self._latest_control_trace = None
                self._latest_control_trace_expires_mono = 0.0
                if self._latency_telemetry_enabled:
                    self._applied_control_pose = None
                    self._recent_control_traces.clear()
            return

        normalized: Dict[str, int] = {}
        for key in (
            "controlEventId",
            "controlClientSendEpochNs",
            "controlVirtualCameraRecvEpochNs",
            "controlVirtualCameraApplyEpochNs",
        ):
            if self._latency_telemetry_enabled:
                from .control_trace import positive_uint64
                parsed = positive_uint64(trace.get(key))
            else:
                try:
                    parsed = int(trace.get(key, 0))
                except (TypeError, ValueError):
                    continue
            if parsed > 0:
                normalized[key] = parsed

        if not normalized.get('controlEventId') or (self._latency_telemetry_enabled and (
                len(normalized) != 4 or normalized['controlVirtualCameraApplyEpochNs'] < normalized['controlVirtualCameraRecvEpochNs'])):
            with self._lock:
                self._latest_control_trace = None
                self._latest_control_trace_expires_mono = 0.0
                if self._latency_telemetry_enabled:
                    self._applied_control_pose = None
                    self._recent_control_traces.clear()
            return

        with self._lock:
            if self._latency_telemetry_enabled:
                # Synchronous action callback: preserve the apply-time pose.
                self._applied_control_pose = (None if trace.get('__camera_not_rendered')
                                              else self._native_boundary.snapshot_camera_pose())
            self._latest_control_trace = normalized
            self._latest_control_trace_expires_mono = time.monotonic() + max(0.0, float(expires_after_s))
            if self._latency_telemetry_enabled:
                self._recent_control_traces.append({
                    'trace': normalized, 'pose': self._applied_control_pose,
                    'applyNs': normalized['controlVirtualCameraApplyEpochNs'],
                    'expiresMono': self._latest_control_trace_expires_mono})

    def _control_trace_overlay(self) -> Dict[str, int]:
        now_mono = time.monotonic()
        with self._lock:
            trace = self._latest_control_trace
            expires = float(self._latest_control_trace_expires_mono or 0.0)
            if not isinstance(trace, dict) or expires <= 0.0 or now_mono > expires:
                return {}
            return dict(trace)

    def _read_base_draw_matrix(
        self,
        c4d_module: Any,
        base_draw: Any,
        constant_name: str,
        fallback: List[float],
    ) -> List[float]:
        matrix_id = getattr(c4d_module, constant_name, None)
        if matrix_id is None:
            return list(fallback)
        try:
            matrix = base_draw.GetViewMatrix(matrix_id)
        except Exception:
            return list(fallback)
        return self._matrix_to_column_major(matrix, fallback)

    def _camera_clip_planes(
        self,
        c4d_module: Any,
        camera: Any,
        near_default: float,
        far_default: float,
    ) -> Tuple[float, float]:
        near = float(near_default)
        far = float(far_default)
        near_keys = ("CAMERAOBJECT_NEAR_CLIPPING", "CAMERAOBJECT_NEARCLIPPING")
        far_keys = ("CAMERAOBJECT_FAR_CLIPPING", "CAMERAOBJECT_FARCLIPPING")

        for name in near_keys:
            key = getattr(c4d_module, name, None)
            if key is None:
                continue
            try:
                near = float(camera[key])
                break
            except Exception:
                continue
        for name in far_keys:
            key = getattr(c4d_module, name, None)
            if key is None:
                continue
            try:
                far = float(camera[key])
                break
            except Exception:
                continue
        if near <= 0.0:
            near = near_default
        if far <= near:
            far = max(far_default, near + 0.1)
        return near, far

    def _camera_is_ortho(self, c4d_module: Any, camera: Any) -> bool:
        projection_key = None
        for name in ("CAMERA_PROJECTION", "CAMERAOBJECT_PROJECTION"):
            projection_key = getattr(c4d_module, name, None)
            if projection_key is not None:
                break
        if projection_key is None:
            return False

        try:
            projection_value = camera[projection_key]
        except Exception:
            return False

        ortho_values = []
        for name in ("Porthographic", "P_ORTHOGRAPHIC", "CAMERA_PROJECTION_ORTHOGRAPHIC"):
            value = getattr(c4d_module, name, None)
            if value is not None:
                ortho_values.append(value)
        return projection_value in ortho_values

    @staticmethod
    def _matrix_to_column_major(matrix: Any, fallback: Optional[List[float]] = None) -> List[float]:
        if matrix is None:
            return list(fallback or _IDENTITY_4X4_COL_MAJOR)

        # maxon matrix style: m.col[0..3][0..3]
        cols = getattr(matrix, "col", None)
        if cols is not None:
            try:
                result: List[float] = []
                for col_idx in range(4):
                    col = cols[col_idx]
                    if hasattr(col, "__iter__"):
                        values = list(col)
                        if len(values) >= 4:
                            result.extend(
                                [float(values[0]), float(values[1]), float(values[2]), float(values[3])]
                            )
                            continue
                    result.extend(
                        [
                            float(getattr(col, "x", 0.0)),
                            float(getattr(col, "y", 0.0)),
                            float(getattr(col, "z", 0.0)),
                            float(getattr(col, "w", 0.0)),
                        ]
                    )
                if len(result) == 16:
                    return result
            except Exception:
                pass

        # c4d.Matrix style: v1/v2/v3/off
        try:
            v1 = getattr(matrix, "v1")
            v2 = getattr(matrix, "v2")
            v3 = getattr(matrix, "v3")
            off = getattr(matrix, "off")
            rows = [
                [float(getattr(v1, "x")), float(getattr(v2, "x")), float(getattr(v3, "x")), float(getattr(off, "x"))],
                [float(getattr(v1, "y")), float(getattr(v2, "y")), float(getattr(v3, "y")), float(getattr(off, "y"))],
                [float(getattr(v1, "z")), float(getattr(v2, "z")), float(getattr(v3, "z")), float(getattr(off, "z"))],
                [0.0, 0.0, 0.0, 1.0],
            ]
            result = []
            for col in range(4):
                for row in range(4):
                    result.append(rows[row][col])
            return result
        except Exception:
            pass

        if isinstance(matrix, (list, tuple)) and len(matrix) >= 16:
            try:
                return [float(matrix[idx]) for idx in range(16)]
            except Exception:
                pass

        return list(fallback or _IDENTITY_4X4_COL_MAJOR)
