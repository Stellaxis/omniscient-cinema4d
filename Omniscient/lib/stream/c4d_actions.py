"""C4D action hooks for applying remote control messages."""

from __future__ import annotations

import logging
import threading
import time
import os
import math
from math import atan, exp as _exp, tan as _tan
from dataclasses import dataclass
from functools import wraps
from queue import Empty, Full, Queue
from typing import Any, Callable, Dict, List, Optional, Tuple

from .timeline_protocol import timeline_payload
from .control_trace import ControlEventIds, positive_uint64
from .c4d_framing import FRAMING_MESSAGE_TYPES, FramingController
from .c4d_takes import C4DCameraTakesManager

try:
    import c4d  # type: ignore
except ImportError:
    c4d = None  # type: ignore[assignment]

_log = logging.getLogger("stream.c4d_actions")


@dataclass
class ActionResult:
    success: bool
    message: str = ""
    data: Optional[Dict[str, Any]] = None


@dataclass(frozen=True)
class CameraPoseSample:
    frame_pos: float
    position: Tuple[float, float, float]
    rotation: Tuple[float, float, float]
    pose_sig: Tuple[float, ...]


@dataclass(frozen=True)
class _QueuedAction:
    callback: Callable[[], ActionResult]
    kind: str = "barrier"
    on_discard: Optional[Callable[[], None]] = None
    supersession: str = ""
    persistent: bool = False


class ActionQueueFull(RuntimeError):
    """Admission backpressure, distinct from an action/SDK failure."""


class MainThreadActionQueue:
    """Queue for scene mutations that must execute on C4D's main thread."""

    def __init__(self):
        self._queue: "Queue[_QueuedAction]" = Queue(maxsize=256)
        self._lock = threading.RLock()
        self._drain_lock = threading.Lock()
        self.queue_bound = self._queue.maxsize
        self.queue_peak = 0
        self.queue_rejections = 0

    def submit(self, fn: Callable[[], ActionResult], *, kind: str = "barrier",
               on_discard: Optional[Callable[[], None]] = None,
               supersession: str = "", persistent: bool = False) -> None:
        if kind not in {"camera", "record_tick", "barrier"}:
            raise ValueError("Unknown C4D action queue kind: " + str(kind))
        discarded = None
        with self._lock:
            # Continuous controls cannot consume the final 32 command slots.
            # Only noops or state commands superseded later in the FIFO (or by
            # this submission) may be shed. Never remove a sole/latest state.
            if kind == "camera" and self._queue.qsize() >= self._queue.maxsize - 32:
                self.queue_rejections += 1
                raise ActionQueueFull("C4D action queue is full; retry this command")
            if kind == "barrier" and self._queue.full():
                with self._queue.mutex:
                    pending = self._queue.queue
                    later = {supersession} if supersession else set()
                    candidates = []
                    for index in range(len(pending) - 1, -1, -1):
                        state = pending[index].supersession
                        if state == "noop" or (state and state in later):
                            # Prefer redundant timeline traffic so an overflow
                            # storm preserves meaningful mode/record transitions.
                            candidates.append((0 if state in {"noop", "playback"} else 1, index))
                        if state:
                            later.add(state)
                    if candidates:
                        _, index = min(candidates)
                        discarded = pending[index]
                        del pending[index]
                        self._queue.not_full.notify()
                        self.queue_rejections += 1
            try:
                self._queue.put_nowait(_QueuedAction(fn, kind, on_discard, supersession, persistent))
                self.queue_peak = max(self.queue_peak, self._queue.qsize())
            except Full as error:
                self.queue_rejections += 1
                raise ActionQueueFull("C4D action queue is full; retry this command") from error
        if discarded is not None and discarded.on_discard is not None:
            discarded.on_discard()

    def drain(self, max_items: int = 32) -> int:
        # SDK writes can reenter message callbacks. Keep retained FIFO order.
        if not self._drain_lock.acquire(blocking=False):
            return 0
        try:
            processed = 0
            for _ in range(max(0, max_items)):
                with self._lock:
                    try:
                        action = self._queue.get_nowait()
                    except Empty:
                        break
                action.callback()
                processed += 1
            return processed
        finally:
            self._drain_lock.release()

    def has_items(self) -> bool:
        with self._lock:
            return not self._queue.empty()

    def size(self) -> int:
        with self._lock:
            return int(self._queue.qsize())

    def clear(self, *, preserve_barriers: bool = False) -> int:
        discarded = []
        with self._lock:
            with self._queue.mutex:
                retained = []
                for action in self._queue.queue:
                    (retained if preserve_barriers and action.persistent else discarded).append(action)
                self._queue.queue.clear()
                self._queue.queue.extend(retained)
                self._queue.not_full.notify_all()
        for action in discarded:
            if action.on_discard is not None:
                action.on_discard()
        return len(discarded)


class C4DActions:
    """Dispatcher for C4D scene actions coming from remote control."""

    _BLENDER_DEFAULT_CAMERA_POSITION_M = (0.0, 1.3, -1.0)
    _BLENDER_DEFAULT_CAMERA_APERTURE_MM = 36.0
    _BLENDER_DEFAULT_CAMERA_FOCAL_MM = 24.0
    _SCAN_OBJECT_PREFIX = "OmniScan_"

    def __init__(
        self,
        action_queue: Optional[MainThreadActionQueue] = None,
        state_callback: Optional[Callable[[str, Dict[str, Any]], None]] = None,
    ):
        self.action_queue = action_queue or MainThreadActionQueue()
        self.state_callback = state_callback
        self.record_start_finished_callback: Optional[Callable[[], None]] = None
        self._keyframe_camera = None
        self._keyframe_fps = 0
        self._keyframe_counts = ()
        self._keyframe_curves = ()
        self._keyframe_dirty = ()
        self._keyframe_refresh_ts = 0.0
        self._keyframes = set()
        self._transform_keyframes = set()
        self._timeline_playing = False
        self._timeline_recording = False
        self._timeline_range_doc = None
        self._timeline_end_infinite = False
        self._record_bake_every_frame = False
        self._record_next_frame = -1
        self._record_last_keyed_frame = -1
        self._record_last_keyframe_ts = 0.0
        self._record_last_keyed_pose_sig: Optional[Tuple[float, ...]] = None
        self._record_playback_frame_gap_total = 0
        self._record_duplicate_pose_skip_total = 0
        self._record_pose_samples: List[CameraPoseSample] = []
        self._record_last_pose_sample: Optional[CameraPoseSample] = None
        self._record_playback_start_epoch_ns = 0
        self._record_start_frame = -1
        self._recording_tick_enqueued = False
        self._recording_tick_lock = threading.Lock()
        self._camera_anim_override_active = False
        self._camera_anim_override_cam_name = ""
        self._camera_anim_override_cam = None
        self._camera_anim_override_doc = None
        self._camera_anim_override_track_states: Dict[Any, bool] = {}
        self._camera_manual_active_until = 0.0
        self._camera_manual_control_hold_s = 0.25
        self._current_focal_mm = 35.0
        self._latency_telemetry_enabled = False
        self._draw_control_ids = []
        self._redraw_pending = False
        self._document_update_pending = False
        self._redraw_lock = threading.Lock()
        self._dispatch_lock = threading.RLock()
        self._control_generation = 0
        self.control_sender_callback = lambda: ""
        self._control_event_sender = ""
        self._control_event_ids = ControlEventIds()
        self._release_control_event_id = 0
        self._release_client_send_epoch_ns = 0
        self._coalesced_lock = threading.Lock()
        self._coalesced_payloads: Dict[Any, Dict[str, Any]] = {}
        self._coalesced_enqueued: Dict[Any, bool] = {}
        # Repeated EventAdd calls during high-frequency camera control can trigger
        # recursive redraw pressure in C4D's AppKit draw cycle, so keep a strict
        # throttle. Redraw forcing is enabled by default to keep viewport streaming
        # responsive while interaction loops are active.
        self._eventadd_redraw_enabled = str(
            os.environ.get("OMNISCIENT_C4D_ACTION_EVENTADD", "1")
        ).strip().lower() in ("1", "true", "yes", "on")
        # Redraw Hz: defaults to target_fps (set via set_target_fps).
        # An explicit env override pins it to a fixed value.
        self._redraw_hz_override: Optional[float] = None
        try:
            env_hz = os.environ.get("OMNISCIENT_C4D_ACTION_REDRAW_HZ")
            if env_hz is not None:
                v = float(env_hz)
                if v > 0.0:
                    self._redraw_hz_override = v
        except (TypeError, ValueError):
            pass
        self._min_redraw_interval_s = 1.0 / (self._redraw_hz_override or 30.0)
        self._last_redraw_ts = 0.0
        # Video already draws the active view every frame. Document-wide
        # notifications refresh editor panels at ten Hz without queuing a
        # second draw on every AR/joystick/recording frame.
        self._min_document_update_interval_s = 0.1
        self._last_document_update_ts: Optional[float] = None

        # Orbit-around-pivot state for touch camera control.
        # Lazy-initialized on first touch cam_fps from camera's current pose.
        self._orbit_pivot = None        # c4d.Vector or None
        self._orbit_offset = None       # actual camera-to-pivot offset
        self._orbit_distance = 5.0
        self._orbit_rot = None          # c4d.Matrix or None — tracked orientation (like Blender's quaternion)
        self._orbit_default_target_distance = 5.0
        self._orbit_pan_distance_floor = 0.5
        self._orbit_dolly_distance_floor = 0.5
        self._orbit_dolly_gain = 1.0
        self._orbit_min_distance = 0.05
        self._orbit_frame_count = 0
        # Cached scene-surface Auto Depth raycast state (Blender 3.2.1 parity).
        self._auto_depth_cache_depth: Optional[float] = None
        self._auto_depth_cache_ts: float = 0.0
        self._auto_depth_cache_pos: Optional[Tuple[float, float, float]] = None
        self._auto_depth_cache_fwd: Optional[Tuple[float, float, float]] = None
        self._auto_depth_ttl_s: float = 0.15
        self._auto_depth_lateral_invalidate_m: float = 0.05
        # Sticky viewport input mode — coalescing can drop fields from
        # payloads that only include viewportInputMode on gesture begin.
        self._last_viewport_input_mode = ""
        self._last_move_mode = "fixed"
        self._last_move_multiplier = 1.0
        self.viewport_aspect_ratio = 16.0 / 9.0
        # Local dt tracking (like Blender) — more accurate than remote dt
        # because coalescing can merge multiple messages into one apply.
        self._last_cam_fps_ts = 0.0
        # Per-frame lookup caches — avoid repeated scene queries at 30-60 Hz.
        self._cached_camera: Optional[Any] = None
        self._cached_camera_ts = 0.0
        self._cached_units_value = 100.0
        self._cached_units_ts = 0.0
        # AR camera (cam_pose) state — matches Blender's camera_pose_state.
        self._ar_state_lock = threading.Lock()
        self._ar_base_yaw = None       # C4D camera heading when AR started
        self._ar_cam_pos = None        # Tracked position (stale mg.off workaround)
        self._ar_last_origin_id = None # Detect AR session restarts
        self._ar_prev_current_yaw = None
        self._ar_unwrapped_yaw_delta = 0.0
        self._ar_prev_motion_rx_ts = 0.0
        self._ar_active_until = 0.0
        self._ar_final_rotation = None
        self._ar_joystick_yaw = 0.0
        self._ar_last_translation_total = None
        self._ar_rebase_next_translation_total = False
        self._ar_rebase_next_rotation = False
        self._ar_initial_view_matrix = None
        self._ar_applied_samples = 0
        self._ar_applied_motion_seq = 0
        self._fps_applied_samples = 0
        self.framing = FramingController()
        self.takes = C4DCameraTakesManager()
        self._cam_motion_last_rx_seq = 0
        self._cam_motion_rx_origin_id = None
        self._stabilization_config_version = 0
        self._stabilize_rotation = False
        self._rotation_strength = 0.35
        self._stabilize_translation = False
        self._translation_strength = 0.25
        self._filtered_rotation = None
        self._filtered_translation_delta = None
        self._filter_last_ts = 0.0
        # cam_motion coalescing: accumulate deltaTranslation across messages
        # while keeping only the latest rotation payload.
        self._cam_motion_lock = threading.Lock()
        self._cam_motion_pending: Optional[Dict[str, Any]] = None
        self._cam_motion_accumulated_delta = [0.0, 0.0, 0.0]
        self._cam_motion_enqueued = False
        # Streaming-mode overlay suppression state.
        self._saved_overlay_state: Optional[Dict[int, Any]] = None
        self._scan_anchor_positions: Dict[int, Tuple[float, float, float]] = {}
        self._scan_active_anchor_id: Optional[int] = None
        self._scan_lock = threading.Lock()
        self._pending_full_scan_payload: Optional[Dict[str, Any]] = None
        self._pending_scan_upserts_by_anchor: Dict[str, Dict[str, Any]] = {}
        self._pending_scan_removed_anchor_ids: set[str] = set()
        self._pending_scan_anchor_id: Optional[int] = None
        self._scan_apply_enqueued = False
        self._scan_sync_redraw = str(
            os.environ.get("OMNISCIENT_C4D_SCAN_SYNC_REDRAW", "0")
        ).strip().lower() in ("1", "true", "yes", "on")
        try:
            self._scan_apply_slow_ms = max(
                0.0,
                float(os.environ.get("OMNISCIENT_C4D_SCAN_APPLY_SLOW_MS", "20.0")),
            )
        except (TypeError, ValueError):
            self._scan_apply_slow_ms = 20.0
        try:
            self._scan_max_upserts_per_apply = max(
                1,
                int(os.environ.get("OMNISCIENT_C4D_SCAN_MAX_UPSERTS_PER_APPLY", "4")),
            )
        except (TypeError, ValueError):
            self._scan_max_upserts_per_apply = 4
        try:
            self._scan_max_tris_per_apply = max(
                0,
                int(os.environ.get("OMNISCIENT_C4D_SCAN_MAX_TRIS_PER_APPLY", "20000")),
            )
        except (TypeError, ValueError):
            self._scan_max_tris_per_apply = 20000

    # -- Streaming-mode viewport overlay suppression ---------------------------

    # DISPLAYFILTER keys that represent viewport chrome (not scene content).
    _OVERLAY_FILTER_KEYS: Tuple[int, ...] = ()  # populated on first use

    @classmethod
    def _overlay_keys(cls) -> Tuple[int, ...]:
        if cls._OVERLAY_FILTER_KEYS:
            return cls._OVERLAY_FILTER_KEYS
        if c4d is None:
            return ()
        keys: list = []
        for name in (
            "BASEDRAW_DISPLAYFILTER_GRID",
            "BASEDRAW_DISPLAYFILTER_BASEGRID",
            "BASEDRAW_DISPLAYFILTER_WORLDAXIS",
            "BASEDRAW_DISPLAYFILTER_HORIZON",
        ):
            val = getattr(c4d, name, None)
            if val is not None:
                keys.append(int(val))
        safe = getattr(c4d, "BASEDRAW_DATA_SHOWSAFEFRAME", None)
        if safe is not None:
            keys.append(int(safe))
        cls._OVERLAY_FILTER_KEYS = tuple(keys)
        return cls._OVERLAY_FILTER_KEYS

    def suppress_viewport_overlays(self) -> None:
        """Queue a main-thread action that disables viewport overlays for streaming."""

        def _apply() -> ActionResult:
            if c4d is None:
                return ActionResult(success=False, message="c4d module unavailable")
            doc = c4d.documents.GetActiveDocument()
            if doc is None:
                return ActionResult(success=False, message="No active document")
            bd = doc.GetRenderBaseDraw() or doc.GetActiveBaseDraw()
            if bd is None:
                return ActionResult(success=False, message="No active BaseDraw")
            keys = self._overlay_keys()
            if not keys:
                return ActionResult(success=False, message="No overlay keys resolved")
            saved: Dict[int, Any] = {}
            for k in keys:
                saved[k] = bd[k]
                bd[k] = False
            self._saved_overlay_state = saved
            c4d.DrawViews(
                c4d.DRAWFLAGS_ONLY_ACTIVE_VIEW | c4d.DRAWFLAGS_NO_THREAD | c4d.DRAWFLAGS_NO_ANIMATION,
            )
            _log.info("Streaming overlay suppression applied (%d keys).", len(saved))
            return ActionResult(success=True)

        self.action_queue.submit(_apply)

    def restore_viewport_overlays(self) -> None:
        """Queue a main-thread action that restores viewport overlays saved at stream start."""

        def _apply() -> ActionResult:
            saved = self._saved_overlay_state
            if saved is None:
                return ActionResult(success=True, message="No saved state to restore")
            self._saved_overlay_state = None
            if c4d is None:
                return ActionResult(success=False, message="c4d module unavailable")
            doc = c4d.documents.GetActiveDocument()
            if doc is None:
                return ActionResult(success=False, message="No active document")
            bd = doc.GetRenderBaseDraw() or doc.GetActiveBaseDraw()
            if bd is None:
                return ActionResult(success=False, message="No active BaseDraw")
            for k, v in saved.items():
                bd[k] = v
            c4d.DrawViews(
                c4d.DRAWFLAGS_ONLY_ACTIVE_VIEW | c4d.DRAWFLAGS_NO_THREAD | c4d.DRAWFLAGS_NO_ANIMATION,
            )
            _log.info("Streaming overlay state restored (%d keys).", len(saved))
            return ActionResult(success=True)

        self.action_queue.submit(_apply)

    # -----------------------------------------------------------------------

    def dispatch(self, msg_type: str, payload: Dict[str, Any]) -> ActionResult:
        if msg_type in FRAMING_MESSAGE_TYPES:
            return self._handle_framing_message(msg_type, dict(payload or {}))
        handler_name = "_handle_{0}".format(msg_type)
        handler = getattr(self, handler_name, None)
        if handler is None:
            return ActionResult(success=False, message="Unhandled control message: {0}".format(msg_type))
        payload = dict(payload or {})
        payload.pop("__c4d_barrier_admission", None)
        payload.pop("__c4d_session_token", None)
        payload.pop("__c4d_partial_application", None)
        with self._dispatch_lock:
            recenter = msg_type in ("cam_motion", "cam_pose") and self._is_recenter(payload)
            discrete = msg_type in ("timeline", "viewport_mode", "camera_record") or recenter
            if discrete:
                sender = self.control_sender_callback()
                payload["__c4d_session_token"] = (sender, self._control_generation)
                if sender != self._control_event_sender:
                    self._control_event_sender = sender
                    self._control_event_ids = ControlEventIds()
                event = positive_uint64(payload.get("controlEventId", payload.get("control_event_id")))
                if event:
                    identity = ("cam_motion" if recenter else msg_type, event,
                        positive_uint64(payload.get("clientSendEpochNs", payload.get("client_send_epoch_ns"))))
                    if self._control_event_ids.contains(identity):
                        return ActionResult(True, "Ignored already admitted controlEventId")
                    payload["__c4d_barrier_admission"] = (self._control_event_ids, identity)
            barrier = recenter or msg_type not in ("cam_motion", "cam_pose", "cam_fps", "focal_length")
            if msg_type == "timeline" and payload.get("action") in ("seek", "set_frame", "scrub"):
                barrier = False
            if barrier:
                # Seal slots in their original FIFO positions; motion received
                # after this fence cannot replace pre-barrier motion.
                with self._coalesced_lock:
                    self._coalesced_payloads = {}
                    self._coalesced_enqueued = {}
            if msg_type == "viewport_mode":
                self._handle_config(payload)
            try:
                result = handler(payload)
            except ActionQueueFull as error:
                if barrier or discrete:
                    raise
                # Continuous traffic can hit the reserved command slots during
                # a stall. Report normal admission failure after slot cleanup;
                # do not present expected backpressure as a dispatch exception.
                return ActionResult(False, str(error), {"queue_rejected": True})
            if result.success and msg_type == "timeline" and payload.get("action") == "release_live_camera":
                sent = positive_uint64(payload.get("clientSendEpochNs", payload.get("client_send_epoch_ns")))
                event = positive_uint64(payload.get("controlEventId", payload.get("control_event_id")))
                if sent > self._release_client_send_epoch_ns:
                    self._release_client_send_epoch_ns = sent
                    self._release_control_event_id = event
                else:
                    self._release_control_event_id = max(self._release_control_event_id, event)
            if recenter:
                with self._coalesced_lock:
                    self._coalesced_payloads = {}
                    self._coalesced_enqueued = {}
            return result

    @classmethod
    def _is_recenter(cls, payload):
        return (isinstance(payload.get("initialViewMatrix"), dict)
                and cls._safe_int(payload.get("motionSeqStart", payload.get("motionSeq", 1)), 1) == 1)

    def _released_live_input(self, payload):
        event = positive_uint64(payload.get("controlEventId", payload.get("control_event_id")))
        sent = positive_uint64(payload.get("clientSendEpochNs", payload.get("client_send_epoch_ns")))
        if sent and self._release_client_send_epoch_ns:
            return (sent < self._release_client_send_epoch_ns or
                    (sent == self._release_client_send_epoch_ns and event <= self._release_control_event_id))
        return bool(event and event <= self._release_control_event_id)

    def _submit_control_action(self, callback, payload, *, on_discard=None, **kwargs):
        admission = payload.pop("__c4d_barrier_admission", None)
        token = payload.pop("__c4d_session_token", None)
        if not admission and token is None:
            return self.action_queue.submit(callback, on_discard=on_discard, **kwargs)
        ledger, identity = admission if admission else (None, None)

        def discard():
            if ledger is not None:
                ledger.discard(identity)
            if on_discard is not None:
                on_discard()

        @wraps(callback)
        def apply():
            with self._dispatch_lock:
                if token is not None and token != (self.control_sender_callback(), self._control_generation):
                    discard()
                    return ActionResult(False, "Discarded old phone session")
                try:
                    result = callback()
                except Exception:
                    if ledger is not None and payload.get("__c4d_partial_application"):
                        ledger.retain_partial(identity)
                        _log.exception("Control partially applied; retry quarantined: %s", identity)
                    else:
                        discard()
                    raise
                if ledger is not None:
                    if result.success:
                        ledger.add(identity)
                    elif payload.get("__c4d_partial_application") or (result.data or {}).get("partial_application"):
                        ledger.retain_partial(identity)
                        _log.warning("Control partially applied; retry quarantined: %s", identity)
                    else:
                        discard()
                return result

        if ledger is not None:
            ledger.admit(identity)
        try:
            self.action_queue.submit(apply, on_discard=discard, **kwargs)
        except Exception:
            discard()
            raise

    @staticmethod
    def _safe_float(value: Any, default: float = 0.0) -> float:
        try:
            candidate = float(value)
            if candidate != candidate:
                return default
            if candidate == float("inf") or candidate == float("-inf"):
                return default
            return candidate
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _safe_int(value: Any, default: int = 0) -> int:
        try:
            return int(round(float(value)))
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _clamp01(value: Any) -> float:
        try:
            candidate = float(value)
        except (TypeError, ValueError):
            return 0.0
        if not math.isfinite(candidate):
            return 0.0
        return max(0.0, min(1.0, candidate))

    @staticmethod
    def _parse_bool(value: Any, default: bool = False) -> bool:
        if isinstance(value, bool):
            return bool(value)
        try:
            text = str(value).strip().lower()
        except Exception:
            return bool(default)
        if text in ("1", "true", "yes", "on"):
            return True
        if text in ("0", "false", "no", "off"):
            return False
        return bool(default)

    @staticmethod
    def _normalized_angle_rad(value: Any) -> float:
        try:
            angle = float(value)
        except (TypeError, ValueError):
            return 0.0
        if not math.isfinite(angle):
            return 0.0
        wrapped = (angle + math.pi) % (2.0 * math.pi) - math.pi
        if wrapped <= -math.pi:
            wrapped += 2.0 * math.pi
        return wrapped

    @staticmethod
    def _alpha_from_strength(strength: float, dt: float) -> float:
        # Mirrors Blender smoothing curve: low strengths are subtle, high
        # strengths increase temporal smoothing aggressively.
        s = C4DActions._clamp01(strength)
        s_eff = math.pow(s, 1.8)
        safe_dt = max(0.0, min(float(dt or 0.0), 0.25))
        if safe_dt <= 0.0:
            safe_dt = 1.0 / 60.0
        tau_min = 0.02
        tau_max = 0.45
        tau_ratio = tau_max / tau_min if tau_max > tau_min else 1.0
        tau = tau_min * math.pow(tau_ratio, s_eff)
        alpha = safe_dt / (tau + safe_dt)
        return max(0.0, min(1.0, alpha))

    @staticmethod
    def _parse_vector3(value: Any) -> Tuple[float, float, float]:
        if isinstance(value, (list, tuple)):
            return (
                C4DActions._safe_float(value[0]) if len(value) > 0 else 0.0,
                C4DActions._safe_float(value[1]) if len(value) > 1 else 0.0,
                C4DActions._safe_float(value[2]) if len(value) > 2 else 0.0,
            )
        return (0.0, 0.0, 0.0)

    @staticmethod
    def _extract_col(matrix_payload: Dict[str, Any], key: str) -> Optional[Tuple[float, float, float, float]]:
        col = matrix_payload.get(key)
        if not isinstance(col, (list, tuple)) or len(col) < 4:
            return None
        return (
            C4DActions._safe_float(col[0]),
            C4DActions._safe_float(col[1]),
            C4DActions._safe_float(col[2]),
            C4DActions._safe_float(col[3]),
        )

    @staticmethod
    def _matrix_from_simd_dict(matrix_payload: Dict[str, Any]) -> Optional[Any]:
        if c4d is None:
            return None

        c0 = C4DActions._extract_col(matrix_payload, "col0")
        c1 = C4DActions._extract_col(matrix_payload, "col1")
        c2 = C4DActions._extract_col(matrix_payload, "col2")
        c3 = C4DActions._extract_col(matrix_payload, "col3")
        if not all((c0, c1, c2, c3)):
            return None

        return c4d.Matrix(
            off=c4d.Vector(c3[0], c3[1], c3[2]),
            v1=c4d.Vector(c0[0], c0[1], c0[2]),
            v2=c4d.Vector(c1[0], c1[1], c1[2]),
            v3=c4d.Vector(c2[0], c2[1], c2[2]),
        )

    @staticmethod
    def _active_doc():
        try:
            return c4d.documents.GetActiveDocument()
        except Exception:
            return None

    def _doc_units_per_meter(self, doc) -> float:
        """Return document-units-per-meter so movement matches Blender's 1 unit = 1 m.

        Cached for 5 s — document unit settings rarely change mid-session.
        """
        now = time.monotonic()
        if (now - self._cached_units_ts) < 5.0:
            return self._cached_units_value
        try:
            if doc is None:
                return 100.0
            us = doc[c4d.DOCUMENT_DOCUNIT]
            if us is None:
                return 100.0
            scale, unit = us.GetUnitScale()
            _base = {
                c4d.DOCUMENT_UNIT_KM: 1000.0,
                c4d.DOCUMENT_UNIT_M: 1.0,
                c4d.DOCUMENT_UNIT_CM: 0.01,
                c4d.DOCUMENT_UNIT_MM: 0.001,
                c4d.DOCUMENT_UNIT_UM: 1e-6,
                c4d.DOCUMENT_UNIT_NM: 1e-9,
            }
            meters_per_unit = scale * _base.get(unit, 0.01)
            result = (1.0 / meters_per_unit) if meters_per_unit > 0 else 100.0
            self._cached_units_value = result
            self._cached_units_ts = now
            return result
        except Exception:
            return 100.0

    def _invalidate_camera_cache(self) -> None:
        self._cached_camera = None
        self._cached_camera_ts = 0.0

    @staticmethod
    def _walk_scene_objects(root):
        node = root
        while node:
            yield node
            child = node.GetDown()
            if child is not None:
                for sub in C4DActions._walk_scene_objects(child):
                    yield sub
            node = node.GetNext()

    def _find_scene_camera(self, doc) -> Optional[Any]:
        if doc is None or c4d is None:
            return None

        preferred_names = ("OmniscientCamera", "Omniscient Camera", "Camera_Omni")
        for name in preferred_names:
            try:
                obj = doc.SearchObject(name)
            except Exception:
                obj = None
            if obj and obj.CheckType(c4d.Ocamera):
                return obj

        try:
            first = doc.GetFirstObject()
        except Exception:
            first = None
        for obj in self._walk_scene_objects(first):
            try:
                if obj.CheckType(c4d.Ocamera):
                    return obj
            except Exception:
                continue
        return None

    def _current_viewport_capture_mode(self, doc) -> str:
        if doc is None:
            return "viewport"
        try:
            bd = doc.GetActiveBaseDraw()
        except Exception:
            bd = None
        if bd is None:
            return "viewport"
        try:
            has_link = getattr(bd, "HasCameraLink", None)
            if callable(has_link) and has_link():
                scene_cam = bd.GetSceneCamera(doc)
                if scene_cam is not None:
                    return "camera"
        except Exception:
            pass
        return "viewport"

    def _copy_view_to_camera(self, doc, bd, cam) -> None:
        if c4d is None or bd is None or cam is None:
            return
        try:
            mg = bd.GetMg()
            if mg is not None:
                cam.SetMg(mg)
        except Exception:
            pass

        source_cam = None
        try:
            has_link = getattr(bd, "HasCameraLink", None)
            if callable(has_link) and has_link():
                source_cam = bd.GetSceneCamera(doc)
        except Exception:
            source_cam = None

        # Maxon's SDK documents that GetEditorCamera() can return a BaseObject that
        # is not a real camera object. Only copy camera parameters from an actual
        # linked scene camera to avoid invalid parameter access in the host.
        aperture = None
        fov = None
        if source_cam is not None:
            try:
                if source_cam.CheckType(c4d.Ocamera):
                    aperture = source_cam[c4d.CAMERAOBJECT_APERTURE]
            except Exception:
                aperture = None
            try:
                if source_cam.CheckType(c4d.Ocamera):
                    fov = source_cam[c4d.CAMERAOBJECT_FOV]
            except Exception:
                fov = None
        if aperture is not None:
            try:
                cam[c4d.CAMERAOBJECT_APERTURE] = aperture
            except Exception:
                pass
        if fov is not None:
            try:
                cam[c4d.CAMERAOBJECT_FOV] = fov
            except Exception:
                pass

    def _apply_default_scene_camera_pose(self, doc, cam) -> None:
        """Match Blender's fallback OmniscientCamera when C4D creates one from scratch."""
        if c4d is None or doc is None or cam is None:
            return
        try:
            doc_units_per_meter = self._doc_units_per_meter(doc)
            pos_m = self._BLENDER_DEFAULT_CAMERA_POSITION_M
            mg = c4d.Matrix()
            mg.off = c4d.Vector(
                float(pos_m[0]) * doc_units_per_meter,
                float(pos_m[1]) * doc_units_per_meter,
                float(pos_m[2]) * doc_units_per_meter,
            )
            cam.SetMg(mg)
        except Exception:
            pass

        aperture = float(self._BLENDER_DEFAULT_CAMERA_APERTURE_MM)
        focal = float(self._BLENDER_DEFAULT_CAMERA_FOCAL_MM)
        try:
            cam[c4d.CAMERAOBJECT_APERTURE] = aperture
        except Exception:
            pass
        try:
            cam[c4d.CAMERAOBJECT_FOV] = 2.0 * atan((aperture * 0.5) / focal)
        except Exception:
            pass

    def _ensure_scene_camera(self, doc, bd) -> Optional[Any]:
        if doc is None or c4d is None:
            return None

        existing = self._find_scene_camera(doc)
        if existing is not None:
            return existing

        try:
            cam = c4d.BaseObject(c4d.Ocamera)
        except Exception:
            return None
        if cam is None:
            return None

        try:
            cam.SetName("OmniscientCamera")
        except Exception:
            pass
        self._apply_default_scene_camera_pose(doc, cam)
        try:
            doc.InsertObject(cam)
        except Exception:
            return None
        self._invalidate_camera_cache()
        return cam

    def _live_control_scene_camera(self, doc) -> Optional[Any]:
        if doc is None or c4d is None:
            return None

        scene_cam = self._find_scene_camera(doc)
        if scene_cam is not None:
            return scene_cam

        try:
            bd = doc.GetActiveBaseDraw() or doc.GetRenderBaseDraw()
        except Exception:
            bd = None
        if bd is None:
            return None

        scene_cam = self._ensure_scene_camera(doc, bd)
        if scene_cam is not None:
            # When AR starts in viewport mode, seed OmniscientCamera from the
            # current editor view so live motion begins from what the user sees.
            self._copy_view_to_camera(doc, bd, scene_cam)
        return scene_cam

    @classmethod
    def _scan_object_name(cls, anchor_id: str) -> str:
        return "{0}{1}".format(cls._SCAN_OBJECT_PREFIX, anchor_id)

    def _iter_scan_object_names(self, doc) -> List[str]:
        if doc is None:
            return []
        names: List[str] = []
        try:
            first = doc.GetFirstObject()
        except Exception:
            first = None
        for obj in self._walk_scene_objects(first):
            try:
                name = str(obj.GetName() or "")
            except Exception:
                continue
            if name.startswith(self._SCAN_OBJECT_PREFIX):
                names.append(name)
        return names

    def _capture_scan_anchor_position(self, doc) -> Optional[Any]:
        if c4d is None or doc is None:
            return None
        cam = self._live_control_scene_camera(doc)
        if cam is None:
            return None
        try:
            mg = cam.GetMg()
            if mg is not None:
                return c4d.Vector(mg.off)
        except Exception:
            pass
        return None

    def _scan_anchor_vector(self, doc, scan_anchor_id: Optional[int]) -> Optional[Any]:
        if c4d is None or doc is None:
            return None
        if scan_anchor_id is not None:
            stored = self._scan_anchor_positions.get(int(scan_anchor_id))
            if stored is not None:
                return c4d.Vector(float(stored[0]), float(stored[1]), float(stored[2]))
        captured = self._capture_scan_anchor_position(doc)
        if captured is not None and scan_anchor_id is not None:
            self._scan_anchor_positions[int(scan_anchor_id)] = (
                float(captured.x),
                float(captured.y),
                float(captured.z),
            )
        return captured

    def _remove_scan_object(self, doc, anchor_id: str) -> None:
        if doc is None:
            return
        try:
            obj = doc.SearchObject(self._scan_object_name(anchor_id))
        except Exception:
            obj = None
        if obj is None:
            return
        try:
            obj.Remove()
        except Exception:
            pass

    def _clear_scan_objects(self, doc) -> None:
        if doc is None:
            return
        for name in self._iter_scan_object_names(doc):
            try:
                obj = doc.SearchObject(name)
            except Exception:
                obj = None
            if obj is None:
                continue
            try:
                obj.Remove()
            except Exception:
                pass

    def _build_scan_polygon_object(self, name: str, points, polygons):
        if c4d is None:
            return None
        poly_ctor = getattr(c4d, "PolygonObject", None)
        cpolygon_ctor = getattr(c4d, "CPolygon", None)
        if not callable(poly_ctor) or not callable(cpolygon_ctor):
            return None
        try:
            obj = poly_ctor(int(len(points)), int(len(polygons)))
        except Exception:
            return None
        try:
            obj.SetName(name)
        except Exception:
            pass
        try:
            obj.SetAllPoints(points)
        except Exception:
            return None
        for idx, (a, b, c_idx) in enumerate(polygons):
            try:
                obj.SetPolygon(int(idx), cpolygon_ctor(int(a), int(b), int(c_idx), int(c_idx)))
            except Exception:
                return None
        msg_update = getattr(c4d, "MSG_UPDATE", None)
        if msg_update is not None:
            try:
                obj.Message(msg_update)
            except Exception:
                pass
        return obj

    def _upsert_scan_object(self, doc, anchor_id: str, points, polygons, anchor_pos) -> bool:
        if c4d is None or doc is None:
            return False
        name = self._scan_object_name(anchor_id)
        try:
            existing = doc.SearchObject(name)
        except Exception:
            existing = None
        new_obj = self._build_scan_polygon_object(name, points, polygons)
        if new_obj is None:
            return False
        try:
            mg = c4d.Matrix()
            mg.off = c4d.Vector(anchor_pos)
            new_obj.SetMg(mg)
        except Exception:
            try:
                new_obj.SetMg(c4d.Matrix(off=c4d.Vector(anchor_pos)))
            except Exception:
                pass
        try:
            doc.InsertObject(new_obj)
        except Exception:
            return False
        if existing is not None:
            try:
                existing.Remove()
            except Exception:
                pass
        return True

    def _apply_scan_payload(self, payload: Dict[str, Any]) -> ActionResult:
        started = time.perf_counter()
        if c4d is None:
            return ActionResult(False, "c4d module unavailable")
        doc = self._active_doc()
        if doc is None:
            return ActionResult(False, "No active document")

        scans = payload.get("scans")
        if not isinstance(scans, list):
            return ActionResult(False, "scan payload missing scans")

        scan_anchor_id = payload.get("scanAnchorId")
        try:
            scan_anchor_id = int(scan_anchor_id) if scan_anchor_id is not None else None
        except Exception:
            scan_anchor_id = None
        is_delta = self._parse_bool(payload.get("isDelta", False), False)
        removed_anchor_ids = payload.get("removedAnchorIDs")
        if not isinstance(removed_anchor_ids, list):
            removed_anchor_ids = []

        if scan_anchor_id is not None:
            self._scan_active_anchor_id = int(scan_anchor_id)

        if not is_delta and not scans:
            self._clear_scan_objects(doc)
            self._finalize_scan_redraw()
            return ActionResult(True, "Cleared scan meshes")

        anchor_pos = self._scan_anchor_vector(
            doc,
            scan_anchor_id if scan_anchor_id is not None else self._scan_active_anchor_id,
        )
        if anchor_pos is None:
            return ActionResult(False, "No scan anchor position available")

        updated_anchor_ids = set()
        doc_units_per_meter = self._doc_units_per_meter(doc)
        for raw_anchor_id in removed_anchor_ids:
            if raw_anchor_id is None:
                continue
            self._remove_scan_object(doc, str(raw_anchor_id))

        for scan in scans:
            if not isinstance(scan, dict):
                continue
            anchor_id = str(scan.get("anchorID") or "_no_id_")
            updated_anchor_ids.add(anchor_id)
            raw_points = scan.get("vertices") or []
            raw_faces = scan.get("faces") or []
            points = []
            for raw_point in raw_points:
                if not isinstance(raw_point, (list, tuple)) or len(raw_point) < 3:
                    continue
                px = self._safe_float(raw_point[0]) * doc_units_per_meter
                py = self._safe_float(raw_point[1]) * doc_units_per_meter
                pz = self._safe_float(raw_point[2]) * doc_units_per_meter
                points.append(c4d.Vector(px, py, -pz))
            polygons = []
            for idx in range(0, max(0, len(raw_faces) - 2), 3):
                try:
                    polygons.append((int(raw_faces[idx]), int(raw_faces[idx + 1]), int(raw_faces[idx + 2])))
                except Exception:
                    continue
            if not points or not polygons:
                self._remove_scan_object(doc, anchor_id)
                continue
            if not self._upsert_scan_object(doc, anchor_id, points, polygons, anchor_pos):
                return ActionResult(False, "Failed to apply scan anchor {0}".format(anchor_id))

        if not is_delta:
            for name in self._iter_scan_object_names(doc):
                anchor_id = name[len(self._SCAN_OBJECT_PREFIX):]
                if anchor_id not in updated_anchor_ids:
                    self._remove_scan_object(doc, anchor_id)

        self._finalize_scan_redraw()
        elapsed_ms = max(0.0, (time.perf_counter() - started) * 1000.0)
        if elapsed_ms >= float(self._scan_apply_slow_ms):
            total_tris = int(sum(len((scan.get("faces") or [])) // 3 for scan in scans if isinstance(scan, dict)))
            _log.info(
                "Slow scan apply: %.1fms anchors=%d removed=%d tris=%d sync_redraw=%s",
                elapsed_ms,
                int(len(updated_anchor_ids)),
                int(len(removed_anchor_ids)),
                total_tris,
                bool(self._scan_sync_redraw),
            )
        return ActionResult(
            True,
            "Applied scan payload",
            data={"anchors": int(len(updated_anchor_ids)), "removed": int(len(removed_anchor_ids))},
        )

    def ensure_scene_camera_exists(self) -> bool:
        if c4d is None:
            return False
        try:
            doc = self._active_doc()
            if doc is None:
                return False
            bd = doc.GetActiveBaseDraw() or doc.GetRenderBaseDraw()
            if bd is None:
                return False
            cam = self._ensure_scene_camera(doc, bd)
            return cam is not None
        except Exception:
            return False

    def _find_camera(self, doc) -> Optional[Any]:
        """Return the camera that actually drives the active viewport.

        Uses ``BaseDraw.HasCameraLink()`` to distinguish between the
        editor camera and a linked scene camera — matching the way C4D
        itself resolves which camera object controls the viewport.
        Falls back to named Omniscient cameras or a scene walk only if
        the viewport query fails.

        Cached for 0.25 s — the active camera almost never changes during
        streaming, and the full fallback path walks the scene tree.
        """
        if doc is None:
            return None

        now = time.monotonic()
        cached = self._cached_camera
        if cached is not None and (now - self._cached_camera_ts) < 0.25:
            # Quick liveness check — C4D objects can become invalid.
            try:
                is_alive = getattr(cached, "IsAlive", None)
                if is_alive is None or is_alive():
                    return cached
            except Exception:
                pass

        # 1. Ask the viewport which camera is currently active.
        result = None
        bd = doc.GetActiveBaseDraw()
        if bd is not None:
            try:
                has_link = getattr(bd, "HasCameraLink", None)
                if callable(has_link) and has_link():
                    scene_cam = bd.GetSceneCamera(doc)
                    if scene_cam:
                        result = scene_cam
                if result is None:
                    # No scene camera linked → use the editor camera.
                    editor_cam = bd.GetEditorCamera()
                    if editor_cam:
                        result = editor_cam
            except Exception:
                pass

        # 2. Fallback: named Omniscient cameras.
        if result is None:
            preferred_names = ("Camera_Omni", "OmniscientCamera", "Omniscient Camera")
            for name in preferred_names:
                obj = doc.SearchObject(name)
                if obj and obj.CheckType(c4d.Ocamera):
                    result = obj
                    break

        # 3. Fallback: any scene camera on the render BaseDraw.
        if result is None:
            rbd = doc.GetRenderBaseDraw()
            if rbd is not None:
                scene_cam = rbd.GetSceneCamera(doc)
                if scene_cam and scene_cam.CheckType(c4d.Ocamera):
                    result = scene_cam

        # 4. Last resort: walk the scene for any camera object.
        if result is None:
            def walk(node):
                while node:
                    if node.CheckType(c4d.Ocamera):
                        return node
                    child = walk(node.GetDown())
                    if child:
                        return child
                    node = node.GetNext()
                return None
            result = walk(doc.GetFirstObject())

        self._cached_camera = result
        self._cached_camera_ts = now
        return result

    def _emit_state(self, msg_type: str, payload: Dict[str, Any]) -> None:
        if self.state_callback:
            self.state_callback(msg_type, payload)

    def set_target_fps(self, fps: int) -> None:
        """Align redraw throttle with stream target FPS (unless env override)."""
        if self._redraw_hz_override is not None:
            return
        hz = max(1.0, float(fps))
        self._min_redraw_interval_s = 1.0 / hz

    def set_latency_telemetry_enabled(self, enabled: bool) -> None:
        self._latency_telemetry_enabled = bool(enabled)
        self._draw_control_ids.clear()

    def _control_trace_payload(
        self,
        payload: Optional[Dict[str, Any]],
        *,
        apply_epoch_ns: Optional[int] = None,
    ) -> Optional[Dict[str, int]]:
        if not isinstance(payload, dict):
            return None
        parse = self._safe_int
        if self._latency_telemetry_enabled:
            from .control_trace import ControlEventIds, positive_uint64
            parse = positive_uint64
        event_id = parse(payload.get("controlEventId", payload.get("control_event_id")))
        if event_id <= 0:
            return None
        client_send_epoch_ns = parse(
            payload.get("clientSendEpochNs", payload.get("client_send_epoch_ns")),
        )
        recv_epoch_ns = parse(
            payload.get("__omniscient_recv_epoch_ns", payload.get("virtualCameraRecvEpochNs")),
        )
        applied_epoch_ns = (
            int(apply_epoch_ns)
            if apply_epoch_ns is not None and int(apply_epoch_ns) > 0
            else int(time.time_ns())
        )
        if self._latency_telemetry_enabled and (
                not client_send_epoch_ns or not recv_epoch_ns or applied_epoch_ns < recv_epoch_ns):
            return None
        return {
            "controlEventId": int(event_id),
            "controlClientSendEpochNs": int(client_send_epoch_ns),
            "controlVirtualCameraRecvEpochNs": int(recv_epoch_ns),
            "controlVirtualCameraApplyEpochNs": int(applied_epoch_ns),
        }

    def _emit_control_trace_applied(self, payload: Optional[Dict[str, Any]], camera=None) -> None:
        trace = self._control_trace_payload(payload)
        if trace:
            if self._latency_telemetry_enabled and camera is not None:
                self._draw_control_ids.append(trace["controlEventId"])
                del self._draw_control_ids[:-128]
                self._emit_state("host_checkpoint", {"stage": "apply",
                    "controlEventId": trace["controlEventId"],
                    "epochNs": trace["controlVirtualCameraApplyEpochNs"]})
                try:
                    doc = self._active_doc()
                    bd = doc.GetActiveBaseDraw()
                    rendered_camera = bd.GetSceneCamera(doc) if bd.HasCameraLink() else bd.GetEditorCamera()
                    trace['__camera_not_rendered'] = rendered_camera != camera
                except Exception:
                    trace['__camera_not_rendered'] = True
            self._emit_state("control_trace_applied", trace)
        elif self._latency_telemetry_enabled:
            # An unidentifiable applied control must not inherit an old event.
            self._emit_state("control_trace_applied", {})

    def _request_redraw(self, *, document_changed: bool = True) -> None:
        with self._redraw_lock:
            self._redraw_pending = True
            self._document_update_pending |= bool(document_changed)

    def request_redraw(self, *, document_changed: bool = True) -> None:
        self._request_redraw(document_changed=document_changed)

    def _finalize_scan_redraw(self) -> None:
        if c4d is None:
            return
        if self._scan_sync_redraw:
            self._sync_draw_views(c4d)
        self._request_redraw()

    @staticmethod
    def _sync_draw_views(c4d_mod, animate: bool = False) -> bool:
        """Synchronous viewport redraw so the next capture tick sees the update.

        EventAdd() is asynchronous — by the time C4D processes it the capture
        pump may have already grabbed the stale frame.  DrawViews() is
        synchronous and safe here because we are on the main thread.

        When *animate* is True the ``DRAWFLAGS_NO_ANIMATION`` flag is omitted
        so that C4D evaluates keyframes / expressions at the current time —
        required after a timeline seek or step.

        """
        try:
            draw_views = getattr(c4d_mod, "DrawViews", None)
            if callable(draw_views):
                dv_flags = int(getattr(c4d_mod, "DRAWFLAGS_NO_THREAD", 0))
                if not animate:
                    dv_flags |= int(getattr(c4d_mod, "DRAWFLAGS_NO_ANIMATION", 0))
                dv_flags |= int(getattr(c4d_mod, "DRAWFLAGS_ONLY_ACTIVE_VIEW", 0))
                return draw_views(dv_flags) is not False
        except Exception:
            pass
        return False

    def _refresh_camera_view_after_control(self, *, animate: bool = False) -> None:
        if c4d is None:
            return
        # AR and joystick inputs can each arrive at 60 Hz. Render their shared
        # latest pose once on the 30 fps video clock instead of drawing per
        # packet. Controls-only still queues C4D's throttled EventAdd redraw.
        if animate:
            self._sync_draw_views(c4d, animate=True)
        self._request_redraw()

    def _submit_coalesced_action(
        self,
        key: str,
        payload: Dict[str, Any],
        apply_payload: Callable[[Dict[str, Any]], ActionResult],
    ) -> None:
        payload_copy = dict(payload or {})
        continuous = key in ("cam_motion", "cam_fps", "focal_length") and not (key == "cam_motion" and self._is_recenter(payload_copy))
        slot_key = (key, payload_copy["__c4d_barrier_admission"][1]) if "__c4d_barrier_admission" in payload_copy else key
        if key in ("cam_motion", "cam_fps"):
            payload_copy.setdefault("__live_rx_mono", time.monotonic())
        with self._coalesced_lock:
            slots, enqueued = self._coalesced_payloads, self._coalesced_enqueued
            previous = slots.get(slot_key)
            if key == "cam_motion":
                # Frozen Blender bounds AR ingress to 180 packets and expires
                # live input at 250 ms. Refreshing the latest receipt must not
                # refresh the age of every earlier legacy translation delta.
                now = payload_copy["__live_rx_mono"]
                deltas = []
                if previous and previous.get("originId") == payload_copy.get("originId"):
                    deltas = [(rx, delta) for rx, delta in previous.get("__motion_deltas", [])
                              if now - rx <= 0.25]
                    if deltas and not isinstance(payload_copy.get("initialViewMatrix"), dict):
                        payload_copy["initialViewMatrix"] = previous.get("initialViewMatrix")
                deltas.append((now, self._parse_vector3(payload_copy.get("deltaTranslation"))))
                deltas = deltas[-180:]
                payload_copy["__motion_deltas"] = deltas
                payload_copy["deltaTranslation"] = [sum(delta[i] for _, delta in deltas) for i in range(3)]
            elif key == "cam_fps":
                packets = []
                if previous:
                    packets = [packet for packet in previous.get("__fps_packets", [])
                               if payload_copy["__live_rx_mono"] - packet["__live_rx_mono"] <= 0.25]
                packets.append(dict(payload_copy))
                payload_copy["__fps_packets"] = packets[-180:]
            slots[slot_key] = payload_copy
            if enqueued.get(slot_key, False):
                return
            enqueued[slot_key] = True
            generation = self._control_generation

        def _drain_latest() -> ActionResult:
            with self._dispatch_lock:
                with self._coalesced_lock:
                    latest_payload = slots.pop(slot_key, None)
                    enqueued.pop(slot_key, None)
                if generation != self._control_generation or latest_payload is None:
                    return ActionResult(True, "Discarded old control generation")
                if continuous and key in ("cam_motion", "cam_fps") and time.monotonic() - latest_payload["__live_rx_mono"] > 0.25:
                    # Expire movement, never the take's timeline sampling.
                    self._tick_camera_recording(self._active_doc(), include_playback=True)
                    return ActionResult(True, "Expired live camera control")
                if key == "cam_motion":
                    now = time.monotonic()
                    deltas = [(rx, delta) for rx, delta in latest_payload["__motion_deltas"]
                              if now - rx <= 0.25]
                    latest_payload["deltaTranslation"] = [sum(delta[i] for _, delta in deltas) for i in range(3)]
                elif key == "cam_fps":
                    result = ActionResult(True, "Expired live camera control")
                    for packet in self._fresh_fps_packets(latest_payload, now=time.monotonic()):
                        result = apply_payload(packet)
                        if not result.success:
                            break
                    return result
                return apply_payload(latest_payload)

        def discard():
            with self._coalesced_lock:
                slots.pop(slot_key, None)
                enqueued.pop(slot_key, None)

        try:
            self._submit_control_action(_drain_latest, payload_copy,
                kind="camera" if continuous else "barrier", on_discard=discard,
                persistent=not continuous)
        except Exception:
            discard()
            raise

    def _fresh_fps_packets(self, payload: Dict[str, Any], *, now: float) -> list[Dict[str, Any]]:
        """Keep fresh per-packet transforms in order, with bounded remote dt.

        Frozen camera_control_tick.py:657-677 clamps *each* remote dt and
        passes it to viewport navigation; :408 multiplies fixed movement by
        speed/dt, :369-370 does the same for look. Touch pan uses its fixed
        3*dt baseline (:409-410), adaptive movement uses multiplier (:93-106).
        Rotation changes the axes of subsequent movement (and touch/adaptive
        gains depend on the current pose), so scalar sums are not equivalent.
        """
        packets = []
        for packet in payload.get("__fps_packets", [payload]):
            if now - packet["__live_rx_mono"] > 0.25:
                continue
            dt = self._safe_float(packet.get("dt"), 1.0 / 60.0)
            if not math.isfinite(dt) or dt <= 0.0:
                dt = 1.0 / 60.0
            dt = max(1.0 / 240.0, min(0.1, dt))
            packets.append(dict(packet, dt=dt))
        return packets

    def _submit_scan_action(self, payload: Dict[str, Any]) -> None:
        payload_copy = dict(payload or {})
        scans = payload_copy.get("scans")
        if not isinstance(scans, list):
            scans = []
        removed_anchor_ids = payload_copy.get("removedAnchorIDs")
        if not isinstance(removed_anchor_ids, list):
            removed_anchor_ids = []
        try:
            raw_scan_anchor_id = payload_copy.get("scanAnchorId")
            scan_anchor_id = int(raw_scan_anchor_id) if raw_scan_anchor_id is not None else None
        except Exception:
            scan_anchor_id = None
        is_delta = self._parse_bool(payload_copy.get("isDelta", False), False)

        with self._scan_lock:
            if scan_anchor_id is not None:
                self._pending_scan_anchor_id = int(scan_anchor_id)
            if not is_delta:
                self._pending_full_scan_payload = payload_copy
                self._pending_scan_upserts_by_anchor.clear()
                self._pending_scan_removed_anchor_ids.clear()
            else:
                for raw_anchor_id in removed_anchor_ids:
                    if raw_anchor_id is None:
                        continue
                    anchor_id = str(raw_anchor_id)
                    self._pending_scan_removed_anchor_ids.add(anchor_id)
                    self._pending_scan_upserts_by_anchor.pop(anchor_id, None)
                for scan in scans:
                    if not isinstance(scan, dict):
                        continue
                    anchor_id = str(scan.get("anchorID") or "_no_id_")
                    self._pending_scan_removed_anchor_ids.discard(anchor_id)
                    self._pending_scan_upserts_by_anchor[anchor_id] = dict(scan)
            if self._scan_apply_enqueued:
                return
            self._scan_apply_enqueued = True

        def _drain_pending_scan() -> ActionResult:
            with self._scan_lock:
                payload_to_apply: Optional[Dict[str, Any]] = None
                if self._pending_full_scan_payload is not None:
                    payload_to_apply = dict(self._pending_full_scan_payload)
                    self._pending_full_scan_payload = None
                else:
                    upsert_items = []
                    total_tris = 0
                    for anchor_id, scan in list(self._pending_scan_upserts_by_anchor.items()):
                        if len(upsert_items) >= int(self._scan_max_upserts_per_apply):
                            break
                        scan_tris = 0
                        if isinstance(scan, dict):
                            raw_faces = scan.get("faces")
                            if isinstance(raw_faces, list):
                                scan_tris = max(0, len(raw_faces) // 3)
                        if (
                            upsert_items
                            and int(self._scan_max_tris_per_apply) > 0
                            and (total_tris + scan_tris) > int(self._scan_max_tris_per_apply)
                        ):
                            break
                        upsert_items.append((anchor_id, scan))
                        total_tris += scan_tris
                    removed = list(self._pending_scan_removed_anchor_ids)
                    for anchor_id, _scan in upsert_items:
                        self._pending_scan_upserts_by_anchor.pop(anchor_id, None)
                    self._pending_scan_removed_anchor_ids.clear()
                    if upsert_items or removed:
                        payload_to_apply = {
                            "type": "scan",
                            "scanAnchorId": self._pending_scan_anchor_id,
                            "isDelta": True,
                            "removedAnchorIDs": removed,
                            "scans": [dict(scan) for _anchor_id, scan in upsert_items],
                        }
                self._scan_apply_enqueued = False

            if payload_to_apply is None:
                return ActionResult(True, "No pending scan updates")

            result = self._apply_scan_payload(payload_to_apply)

            with self._scan_lock:
                should_resubmit = (
                    self._pending_full_scan_payload is not None
                    or bool(self._pending_scan_upserts_by_anchor)
                    or bool(self._pending_scan_removed_anchor_ids)
                ) and not self._scan_apply_enqueued
                if should_resubmit:
                    self._scan_apply_enqueued = True
            if should_resubmit:
                self.action_queue.submit(_drain_pending_scan)
            return result

        self.action_queue.submit(_drain_pending_scan)

    def flush_redraw(self, *, capture_due: bool = False, native_draw_arm=None, defer_notification=False) -> bool:
        """Complete video draws; notify C4D only when document data changes."""
        if not self._eventadd_redraw_enabled:
            with self._redraw_lock:
                self._redraw_pending = False
                self._document_update_pending = False
            return False
        if c4d is None:
            with self._redraw_lock:
                self._redraw_pending = False
                self._document_update_pending = False
            return False

        now = time.monotonic()
        should_redraw = False
        document_update_due = False
        with self._redraw_lock:
            if not self._redraw_pending:
                return False
            # A video-clock ticket already limits refreshes to the stream rate.
            # A second relative throttle loses frames when a callback arrives
            # just before its own deadline, or an extra control callback shifts
            # its phase. Preserve explicit redraw-rate investigation overrides.
            if (not (capture_due and self._redraw_hz_override is None)
                    and (now - self._last_redraw_ts) < self._min_redraw_interval_s):
                return False
            self._redraw_pending = False
            document_update_due = self._document_update_pending or not capture_due
            self._document_update_pending = False
            if (capture_due and document_update_due
                    and self._last_document_update_ts is not None
                    and now - self._last_document_update_ts < self._min_document_update_interval_s):
                document_update_due = False
                # Retain edits until a later ticket can notify C4D. The video
                # draw below still uses the latest camera pose this frame.
                self._document_update_pending = True
            self._last_redraw_ts = now
            should_redraw = True

        if not should_redraw:
            return False
        try:
            if self._latency_telemetry_enabled:
                draw_ids = tuple(self._draw_control_ids)
                request_ns = time.time_ns()
                for event_id in draw_ids:
                    self._emit_state("host_checkpoint", {"stage": "drawRequest",
                        "controlEventId": event_id, "epochNs": request_ns})
            if document_update_due:
                # Live camera edits need complete document updates even while
                # the timeline is stopped. Ordinary notifications alone can
                # stall C4D's editor processing during continuous motion.
                # Keep them queued behind an in-progress draw and retain the
                # ten-Hz notification limit; video still completes at 30 Hz.
                redraw_flags = int(getattr(c4d, "EVENT_FORCEREDRAW", 0))
                if capture_due:
                    redraw_flags |= int(getattr(c4d, "EVENT_ENQUEUE_REDRAW", 0))
                if defer_notification:
                    self._deferred_notification_flags = redraw_flags
                elif redraw_flags:
                    c4d.EventAdd(redraw_flags)
                else:
                    c4d.EventAdd()
                with self._redraw_lock:
                    self._last_document_update_ts = now
            if capture_due:
                # EventAdd is consumed after this callback returns. Complete
                # the active view on the video clock before copying its cache.
                # Skipping an active threaded draw did not sustain fresh
                # recording images in phone qualification; retain completion.
                # Native copies retain their post-draw safety guard.
                if native_draw_arm is not None and native_draw_arm(self.complete_capture_draw, self.record_capture_draw_complete):
                    return True
                return self.complete_capture_draw()
            return True
        except Exception:
            if document_update_due:
                with self._redraw_lock:
                    self._document_update_pending = True
                    self._redraw_pending = True
            return False

    def finish_deferred_notification(self) -> None:
        flags = getattr(self, "_deferred_notification_flags", None)
        self._deferred_notification_flags = None
        if flags is not None and c4d is not None:
            c4d.EventAdd(flags) if flags else c4d.EventAdd()

    def complete_capture_draw(self) -> bool:
        """Runtime draw used by the old path or a native refusal before drawing."""
        draw_completed = self._sync_draw_views(c4d)
        if draw_completed:
            self.record_capture_draw_complete(time.time_ns())
        return draw_completed

    def record_capture_draw_complete(self, complete_ns: int) -> None:
        if self._latency_telemetry_enabled and complete_ns:
            for event_id in tuple(self._draw_control_ids):
                self._emit_state("host_checkpoint", {"stage": "drawComplete",
                    "controlEventId": event_id, "epochNs": complete_ns})
            self._draw_control_ids.clear()

    def clear_live_control_buffers(self, *, reset_watermarks: bool = False, preserve_barriers: bool = False) -> None:
        """Drop queued camera/timeline live-control state to prevent stale replay."""
        if not preserve_barriers:
            self._control_generation += 1
            self._control_event_ids = ControlEventIds()
        with self._cam_motion_lock:
            self._cam_motion_pending = None
            self._cam_motion_accumulated_delta = [0.0, 0.0, 0.0]
            self._cam_motion_enqueued = False
            if reset_watermarks:
                self._cam_motion_last_rx_seq = 0
                self._cam_motion_rx_origin_id = None
                self._release_control_event_id = 0
                self._release_client_send_epoch_ns = 0
        with self._coalesced_lock:
            self._coalesced_payloads = {}
            self._coalesced_enqueued = {}
        with self._recording_tick_lock:
            self._recording_tick_enqueued = False
        with self._scan_lock:
            self._pending_full_scan_payload = None
            self._pending_scan_upserts_by_anchor.clear()
            self._pending_scan_removed_anchor_ids.clear()
            self._pending_scan_anchor_id = None
            self._scan_apply_enqueued = False
        with self._ar_state_lock:
            self._ar_prev_current_yaw = None
            self._ar_unwrapped_yaw_delta = 0.0
            self._ar_prev_motion_rx_ts = 0.0
            self._filtered_rotation = None
            self._filtered_translation_delta = None
            self._filter_last_ts = 0.0
        with self._redraw_lock:
            self._redraw_pending = False
            self._document_update_pending = False
            self._last_document_update_ts = None
        self._last_cam_fps_ts = 0.0

    @staticmethod
    def _doc_fps(doc: Any) -> int:
        try:
            return max(1, int(doc.GetFps()))
        except Exception:
            return 30

    @staticmethod
    def _timeline_bounds(doc: Any, fps: int) -> Tuple[int, int]:
        try:
            start = doc.GetMinTime().GetFrame(fps)
            end = doc.GetMaxTime().GetFrame(fps)
            if start <= end:
                return start, end
            return end, start
        except Exception:
            return 0, 0

    def _set_document_frame(self, doc: Any, frame: int, fps: int) -> int:
        if c4d is None:
            return int(frame)

        self._extend_recording_range(doc, fps, int(frame))
        start, end = self._timeline_bounds(doc, fps)
        clamped = max(start, min(int(frame), end))
        target = c4d.BaseTime(clamped, fps)

        set_doc_time = getattr(c4d.documents, "SetDocumentTime", None)
        if callable(set_doc_time):
            try:
                if set_doc_time(doc, target) and int(doc.GetTime().GetFrame(fps)) == clamped:
                    return clamped
            except Exception:
                pass

        try:
            doc.SetTime(target)
        except Exception:
            pass
        return clamped

    def _is_timeline_end_infinite(self, doc: Any) -> bool:
        return bool(self._timeline_end_infinite and doc == self._timeline_range_doc)

    def _extend_recording_range(self, doc: Any, fps: int, frame: int) -> None:
        # C4D has finite document/preview ranges. Keep an adaptive recording
        # range ahead of the playhead so native playback cannot wrap at its end.
        if c4d is None or not self._timeline_recording or not self._is_timeline_end_infinite(doc):
            return
        _, end = self._timeline_bounds(doc, fps)
        if int(frame) + 2 * fps < end:
            return
        end = max(end, int(frame)) + max(120, 10 * fps)
        doc.SetMaxTime(c4d.BaseTime(end, fps))
        doc.SetLoopMaxTime(c4d.BaseTime(end, fps))

    @staticmethod
    def _set_timeline_playback(doc: Any, playing: bool, forward: bool = True) -> bool:
        if c4d is None:
            return False

        run_animation = getattr(c4d.documents, "RunAnimation", None)
        if not callable(run_animation):
            return False
        try:
            return bool(run_animation(doc, not playing, bool(forward)))
        except Exception:
            return False

    @staticmethod
    def _curve_key_dirty(curve: Any) -> Optional[int]:
        # CCurve.SetKeyDirty uses CHILDREN, including same-count key moves.
        flags = (int(getattr(c4d, "DIRTYFLAGS_DATA", 0))
                 | int(getattr(c4d, "DIRTYFLAGS_CHILDREN", 0)))
        if not flags:
            return None
        try:
            return int(curve.GetDirty(flags))
        except Exception:
            return None

    def _camera_keyframes(self, cam: Any, fps: int, *, force: bool = False):
        tracks = self._iter_camera_tracks(cam)
        curves = []
        for track in tracks:
            try:
                curve = track.GetCurve()
                desc = track.GetDescriptionID()
                curves.append((desc[0].id, curve, curve.GetKeyCount()))
            except Exception:
                continue
        counts = tuple((desc, count) for desc, _, count in curves)
        curve_objects = tuple(curve for _, curve, _ in curves)
        dirty = tuple(self._curve_key_dirty(curve) for curve in curve_objects)
        dirty_supported = all(value is not None for value in dirty)
        now = time.monotonic()
        if (force or cam != self._keyframe_camera or fps != self._keyframe_fps
                or counts != self._keyframe_counts or curve_objects != self._keyframe_curves
                or dirty != self._keyframe_dirty
                or (not dirty_supported and now - self._keyframe_refresh_ts >= 2.0)):
            self._keyframes = set()
            self._transform_keyframes = set()
            transform_ids = {getattr(c4d, name, -1) for name in (
                "ID_BASEOBJECT_POSITION", "ID_BASEOBJECT_ROTATION", "ID_BASEOBJECT_SCALE",
                "ID_BASEOBJECT_REL_POSITION", "ID_BASEOBJECT_REL_ROTATION", "ID_BASEOBJECT_REL_SCALE",
            )}
            for desc, curve, count in curves:
                frames = {int(curve.GetKey(i).GetTime().GetFrame(fps)) for i in range(count)}
                self._keyframes.update(frames)
                if desc in transform_ids:
                    self._transform_keyframes.update(frames)
            self._keyframe_camera = cam
            self._keyframe_fps = fps
            self._keyframe_counts = counts
            self._keyframe_curves = curve_objects
            self._keyframe_dirty = dirty
            self._keyframe_refresh_ts = now
        return self._keyframes, self._transform_keyframes

    def _emit_timeline_state_for_doc(self, doc: Any, *, reason: str = "", force: bool = False) -> None:
        focal_mm = self._sync_focal_length_from_doc(doc, emit=True)
        fps = self._doc_fps(doc)
        start, end = self._timeline_bounds(doc, fps)
        frame = start
        try:
            frame = int(doc.GetTime().GetFrame(fps))
        except Exception:
            pass

        cam = self._find_camera(doc) if c4d is not None else None
        keys, transforms = self._camera_keyframes(cam, fps, force=force)
        state = timeline_payload({
            "frame": frame, "start": start, "end": end, "fps": fps,
            "end_infinite": self._is_timeline_end_infinite(doc),
            "playing": self._timeline_playing, "recording": self._timeline_recording,
            "focal_length": focal_mm, "mode": self._current_viewport_capture_mode(doc),
            "render_mode": self._current_render_mode(doc),
            "latency_telemetry_enabled": bool(self._latency_telemetry_enabled), "ts": time.time(),
        }, keys, transforms)
        if force:
            state["__force_snapshot"] = True
            state["snapshot_reason"] = reason
        self._emit_state(
            "timeline_state",
            state,
        )

    def _active_scene_camera_focal_length_mm(self, doc: Any) -> Optional[float]:
        if c4d is None or doc is None:
            return None
        try:
            bd = doc.GetActiveBaseDraw()
        except Exception:
            bd = None
        if bd is None:
            return None
        try:
            has_link = getattr(bd, "HasCameraLink", None)
            if not callable(has_link) or not has_link():
                return None
            cam = bd.GetSceneCamera(doc)
        except Exception:
            cam = None
        if cam is None:
            return None
        try:
            if not cam.CheckType(c4d.Ocamera):
                return None
        except Exception:
            return None
        try:
            aperture_value = cam[c4d.CAMERAOBJECT_APERTURE]
        except Exception:
            aperture_value = 0.0
        try:
            fov_value = cam[c4d.CAMERAOBJECT_FOV]
        except Exception:
            fov_value = 0.0
        aperture = self._safe_float(aperture_value, 0.0)
        fov = self._safe_float(fov_value, 0.0)
        if aperture <= 0.0 or fov <= 0.0 or fov >= (math.pi - 1e-3):
            return None
        mm = (aperture * 0.5) / _tan(fov * 0.5)
        if not math.isfinite(mm) or mm <= 0.0:
            return None
        return max(1.0, min(float(mm), 1000.0))

    def _sync_focal_length_from_doc(self, doc: Any, *, emit: bool) -> float:
        focal_mm = self._active_scene_camera_focal_length_mm(doc)
        if focal_mm is None:
            return float(self._current_focal_mm)
        if abs(float(focal_mm) - float(self._current_focal_mm)) <= 0.01:
            return float(self._current_focal_mm)
        self._current_focal_mm = float(focal_mm)
        if emit:
            self._emit_state(
                "focal_length",
                {
                    "mm": self._current_focal_mm,
                    "focal_length": self._current_focal_mm,
                    "ts": time.time(),
                },
            )
        return float(self._current_focal_mm)

    def _reset_camera_record_state(self) -> None:
        self._record_bake_every_frame = False
        self._record_next_frame = -1
        self._record_last_keyed_frame = -1
        self._record_last_keyframe_ts = 0.0
        self._record_last_keyed_pose_sig = None
        self._record_playback_frame_gap_total = 0
        self._record_duplicate_pose_skip_total = 0
        self._record_pose_samples = []
        self._record_last_pose_sample = None
        self._record_playback_start_epoch_ns = 0
        self._record_start_frame = -1
        self._camera_manual_active_until = 0.0

    def _log_camera_record_summary(self, reason: str) -> None:
        _log.info(
            "Camera recording summary (%s): missing_frames=%s duplicate_pose_skips=%s",
            str(reason or "unknown"),
            int(self._record_playback_frame_gap_total),
            int(self._record_duplicate_pose_skip_total),
        )

    def _finish_camera_recording_if_at_end(self, doc: Any, frame: int) -> bool:
        if c4d is None or doc is None:
            return False
        if self._is_timeline_end_infinite(doc):
            self._extend_recording_range(doc, self._doc_fps(doc), int(frame))
            return False
        _start, end = self._timeline_bounds(doc, self._doc_fps(doc))
        if int(frame) < int(end):
            return False
        self._log_camera_record_summary("timeline_end")
        self._restore_camera_anim_override(doc, None)
        self._timeline_recording = False
        self._timeline_playing = False
        self._reset_camera_record_state()
        self._set_timeline_playback(doc, False)
        return True

    @staticmethod
    def _vector_components(value: Any) -> Tuple[float, float, float]:
        try:
            return (
                C4DActions._safe_float(getattr(value, "x")),
                C4DActions._safe_float(getattr(value, "y")),
                C4DActions._safe_float(getattr(value, "z")),
            )
        except Exception:
            pass
        if isinstance(value, (list, tuple)):
            return (
                C4DActions._safe_float(value[0]) if len(value) > 0 else 0.0,
                C4DActions._safe_float(value[1]) if len(value) > 1 else 0.0,
                C4DActions._safe_float(value[2]) if len(value) > 2 else 0.0,
            )
        return (0.0, 0.0, 0.0)

    def _camera_pose_signature(self, cam: Any) -> Optional[Tuple[float, ...]]:
        sample = self._camera_pose_sample(cam)
        if sample is None:
            return None
        return sample.pose_sig

    def _camera_pose_sample(self, cam: Any, *, frame_pos: float = 0.0) -> Optional[CameraPoseSample]:
        if c4d is None or cam is None:
            return None
        try:
            mg = cam.GetMg()
        except Exception:
            return None
        if mg is None:
            return None
        pos = self._vector_components(getattr(mg, "off", None))
        rot = (0.0, 0.0, 0.0)
        try:
            utils = getattr(c4d, "utils", None)
            matrix_to_hpb = getattr(utils, "MatrixToHPB", None) if utils is not None else None
            if callable(matrix_to_hpb):
                rot = self._vector_components(matrix_to_hpb(mg))
        except Exception:
            rot = (0.0, 0.0, 0.0)
        pose_sig = tuple(round(float(v), 6) for v in (pos + rot))
        return CameraPoseSample(frame_pos=float(frame_pos), position=pos, rotation=rot, pose_sig=pose_sig)

    def _recording_target_frame_position_for_payload(
        self,
        doc: Any,
        payload: Optional[Dict[str, Any]],
        current_frame: int,
    ) -> float:
        fps = self._doc_fps(doc)
        start, end = self._timeline_bounds(doc, fps)
        frame = float(current_frame)
        if payload:
            recv_epoch_ns = self._safe_int(payload.get("__omniscient_recv_epoch_ns"), 0)
            if recv_epoch_ns > 0 and self._record_playback_start_epoch_ns > 0 and self._record_start_frame >= 0 and fps > 0:
                elapsed_ns = max(0, int(recv_epoch_ns) - int(self._record_playback_start_epoch_ns))
                frame_offset = (float(elapsed_ns) * float(fps)) / 1_000_000_000.0
                frame = float(self._record_start_frame) + frame_offset
        return max(float(start), min(float(frame), float(end)))

    def _build_camera_pose_sample(
        self,
        *,
        frame_pos: float,
        position: Tuple[float, float, float],
        rotation: Tuple[float, float, float],
    ) -> CameraPoseSample:
        pose_sig = tuple(round(float(v), 6) for v in (position + rotation))
        return CameraPoseSample(
            frame_pos=float(frame_pos),
            position=tuple(float(v) for v in position),
            rotation=tuple(float(v) for v in rotation),
            pose_sig=pose_sig,
        )

    def _store_record_pose_sample(self, frame_pos: float, sample: Optional[CameraPoseSample]) -> None:
        if sample is None:
            return
        timed_sample = self._build_camera_pose_sample(
            frame_pos=float(frame_pos),
            position=sample.position,
            rotation=sample.rotation,
        )
        inserted = False
        out: List[CameraPoseSample] = []
        epsilon = 1e-6
        for existing in self._record_pose_samples:
            if abs(float(existing.frame_pos) - float(timed_sample.frame_pos)) <= epsilon:
                if not inserted:
                    out.append(timed_sample)
                    inserted = True
                continue
            if (not inserted) and float(existing.frame_pos) > float(timed_sample.frame_pos):
                out.append(timed_sample)
                inserted = True
            out.append(existing)
        if not inserted:
            out.append(timed_sample)
        self._record_pose_samples = out

    def _interpolate_pose_sample(
        self,
        before: CameraPoseSample,
        after: CameraPoseSample,
        *,
        frame_pos: float,
    ) -> CameraPoseSample:
        span = float(after.frame_pos) - float(before.frame_pos)
        if span <= 1e-6:
            return after
        alpha = max(0.0, min(1.0, (float(frame_pos) - float(before.frame_pos)) / span))
        position = tuple(
            float(before.position[idx]) + ((float(after.position[idx]) - float(before.position[idx])) * alpha)
            for idx in range(3)
        )
        rotation = tuple(
            self._normalized_angle_rad(
                float(before.rotation[idx])
                + (self._normalized_angle_rad(float(after.rotation[idx]) - float(before.rotation[idx])) * alpha)
            )
            for idx in range(3)
        )
        return self._build_camera_pose_sample(frame_pos=float(frame_pos), position=position, rotation=rotation)

    def _resolve_record_pose_sample(self, frame: int, cam: Any) -> Optional[CameraPoseSample]:
        frame_pos = float(frame)
        epsilon = 1e-6
        before = self._record_last_pose_sample
        after = None
        keep: List[CameraPoseSample] = []
        for sample in self._record_pose_samples:
            if float(sample.frame_pos) <= (frame_pos + epsilon):
                before = sample
                continue
            if after is None:
                after = sample
            keep.append(sample)
        self._record_pose_samples = keep
        if before is not None:
            self._record_last_pose_sample = before

        if before is not None and abs(float(before.frame_pos) - frame_pos) <= epsilon:
            return self._build_camera_pose_sample(
                frame_pos=frame_pos,
                position=before.position,
                rotation=before.rotation,
            )
        if after is not None and abs(float(after.frame_pos) - frame_pos) <= epsilon:
            return self._build_camera_pose_sample(
                frame_pos=frame_pos,
                position=after.position,
                rotation=after.rotation,
            )
        if before is not None and after is not None:
            return self._interpolate_pose_sample(before, after, frame_pos=frame_pos)
        if before is not None:
            return self._build_camera_pose_sample(frame_pos=frame_pos, position=before.position, rotation=before.rotation)
        if after is not None:
            return self._build_camera_pose_sample(frame_pos=frame_pos, position=after.position, rotation=after.rotation)
        if self._record_bake_every_frame:
            return self._camera_pose_sample(cam, frame_pos=frame_pos)
        return None

    def _prepare_record_camera(self, doc: Any) -> Optional[Any]:
        if c4d is None or doc is None:
            return None
        try:
            bd = doc.GetActiveBaseDraw() or doc.GetRenderBaseDraw()
        except Exception:
            bd = None
        if bd is None:
            return None
        cam = self._ensure_scene_camera(doc, bd)
        if cam is None:
            return None
        self._copy_view_to_camera(doc, bd, cam)
        return cam

    def _camera_record_next_frame_if_due(self, doc: Any, now_mono: float, *, include_playback: bool) -> Optional[int]:
        if not self._timeline_recording or doc is None:
            return None
        fps = self._doc_fps(doc)
        frame_interval = (1.0 / float(fps)) if fps > 0 else (1.0 / 30.0)
        try:
            current_frame = int(doc.GetTime().GetFrame(fps))
        except Exception:
            current_frame = self._timeline_bounds(doc, fps)[0]
        self._extend_recording_range(doc, fps, max(current_frame, self._record_next_frame))
        start, end = self._timeline_bounds(doc, fps)

        if self._timeline_playing:
            if not include_playback:
                return None
            if current_frame <= self._record_last_keyed_frame:
                return None
            return current_frame

        if (float(now_mono) - float(self._record_last_keyframe_ts or 0.0)) < frame_interval:
            return None
        frame = current_frame if self._record_next_frame < 0 else int(self._record_next_frame)
        frame = max(start, min(frame, end))
        if frame != current_frame:
            self._set_document_frame(doc, frame, fps)
            self._sync_draw_views(c4d, animate=True)
        self._record_last_keyed_frame = frame
        self._record_next_frame = frame + 1
        self._record_last_keyframe_ts = float(now_mono)
        return frame

    def _flush_record_playback_samples(self, doc: Any, cam: Any, *, up_to_frame: int) -> bool:
        if c4d is None or doc is None or cam is None:
            return False
        fps = self._doc_fps(doc)
        start, end = self._timeline_bounds(doc, fps)
        target_frame = max(int(start), min(int(up_to_frame), int(end)))
        if target_frame <= int(self._record_last_keyed_frame):
            return False

        keyed_any = False
        for frame in range(int(self._record_last_keyed_frame) + 1, target_frame + 1):
            sample = self._resolve_record_pose_sample(int(frame), cam)
            if sample is None:
                if not self._record_bake_every_frame:
                    self._record_playback_frame_gap_total += 1
                    _log.warning(
                        "camera_record frame gap: prev=%s curr=%s missing=%s total_missing=%s",
                        int(self._record_last_keyed_frame),
                        int(frame),
                        1,
                        int(self._record_playback_frame_gap_total),
                    )
                    continue
            keyed = self._insert_camera_record_keyframes(
                doc, cam, frame=int(frame), sample=sample, defer_handle_update=True,
            )
            if keyed:
                keyed_any = True
                self._record_last_keyed_frame = int(frame)
                self._record_next_frame = int(frame) + 1
                self._record_last_keyframe_ts = time.monotonic()
                self._record_last_keyed_pose_sig = sample.pose_sig
        if keyed_any:
            self._finalize_record_curves(doc, cam)
        return keyed_any

    def _ensure_vector_track(self, cam: Any, desc_id: Any, component_index: int) -> Optional[Any]:
        if c4d is None or cam is None:
            return None
        try:
            vector_id = c4d.DescLevel(desc_id, c4d.DTYPE_VECTOR, 0)
            real_id = c4d.DescLevel(int(component_index) + 1000, c4d.DTYPE_REAL, 0)
            track_id = c4d.DescID(vector_id, real_id)
            find_track = getattr(cam, "FindCTrack", None)
            track = find_track(track_id) if callable(find_track) else None
            if track is None:
                track = c4d.CTrack(cam, track_id)
                cam.InsertTrackSorted(track)
            self._apply_camera_anim_override_to_track(cam, track)
            return track.GetCurve()
        except Exception:
            return None

    def _ensure_real_track(self, cam: Any, desc_id: Any) -> Optional[Any]:
        if c4d is None or cam is None or desc_id is None:
            return None
        try:
            real_id = c4d.DescLevel(desc_id, c4d.DTYPE_REAL, 0)
            track_id = c4d.DescID(real_id)
            find_track = getattr(cam, "FindCTrack", None)
            track = find_track(track_id) if callable(find_track) else None
            if track is None:
                track = c4d.CTrack(cam, track_id)
                cam.InsertTrackSorted(track)
            self._apply_camera_anim_override_to_track(cam, track)
            return track.GetCurve()
        except Exception:
            return None

    def _remove_real_track(self, cam: Any, desc_id: Any) -> bool:
        if c4d is None or cam is None or desc_id is None:
            return False
        try:
            real_id = c4d.DescLevel(desc_id, c4d.DTYPE_REAL, 0)
            track_id = c4d.DescID(real_id)
            find_track = getattr(cam, "FindCTrack", None)
            track = find_track(track_id) if callable(find_track) else None
            if track is None:
                return False
            remove_track = getattr(cam, "RemoveTrack", None)
            if callable(remove_track):
                try:
                    remove_track(track)
                    return True
                except Exception:
                    pass
            remove = getattr(track, "Remove", None)
            if callable(remove):
                try:
                    remove()
                    return True
                except Exception:
                    pass
            tracks = getattr(cam, "tracks", None)
            if isinstance(tracks, dict):
                tracks.pop(track_id, None)
                return True
        except Exception:
            return False
        return False

    def _finalize_record_curves(self, doc: Any, cam: Any) -> None:
        """Apply curve defaults / tangent updates once after a keyframe batch."""
        if c4d is None or doc is None or cam is None:
            return
        for track in self._iter_camera_tracks(cam):
            try:
                curve = track.GetCurve()
                if curve is None:
                    continue
                set_default = getattr(curve, "SetKeyDefault", None)
                get_count = getattr(curve, "GetKeyCount", None)
                if callable(set_default) and callable(get_count):
                    count = int(get_count() or 0)
                    if count > 0:
                        set_default(doc, count - 1)
            except Exception:
                continue

    def is_ar_active(self) -> bool:
        with self._ar_state_lock:
            return bool(time.monotonic() < self._ar_active_until and self._ar_final_rotation is not None)

    @staticmethod
    def _camera_object_name(cam: Any) -> str:
        if cam is None:
            return ""
        try:
            return str(cam.GetName() or "")
        except Exception:
            return str(getattr(cam, "name", "") or "")

    @staticmethod
    def _track_identifier(track: Any) -> Any:
        def _normalize(value: Any) -> Any:
            if value is None:
                return None
            try:
                hash(value)
                return value
            except Exception:
                pass
            try:
                return repr(value)
            except Exception:
                return str(type(value).__name__)

        if track is None:
            return None
        get_description_id = getattr(track, "GetDescriptionID", None)
        if callable(get_description_id):
            try:
                track_id = get_description_id()
                if track_id is not None:
                    return _normalize(track_id)
            except Exception:
                pass
        return _normalize(getattr(track, "track_id", None))

    def _iter_camera_tracks(self, cam: Any) -> Tuple[Any, ...]:
        if cam is None:
            return ()
        tracks = getattr(cam, "tracks", None)
        if isinstance(tracks, dict):
            return tuple(tracks.values())
        first_track = getattr(cam, "GetFirstCTrack", None)
        if not callable(first_track):
            return ()
        out = []
        try:
            track = first_track()
            while track is not None:
                out.append(track)
                get_next = getattr(track, "GetNext", None)
                track = get_next() if callable(get_next) else None
        except Exception:
            return tuple(out)
        return tuple(out)

    def _get_track_animation_enabled(self, track: Any) -> Optional[bool]:
        if c4d is None or track is None:
            return None
        track_animoff_id = getattr(c4d, "ID_CTRACK_ANIMOFF", None)
        if track_animoff_id is None:
            return None
        try:
            return bool(track[track_animoff_id])
        except Exception:
            values = getattr(track, "values", None)
            if isinstance(values, dict) and track_animoff_id in values:
                return bool(values.get(track_animoff_id))
        return None

    def _set_track_animation_enabled(self, track: Any, enabled: bool) -> bool:
        if c4d is None or track is None:
            return False
        track_animoff_id = getattr(c4d, "ID_CTRACK_ANIMOFF", None)
        if track_animoff_id is None:
            return False
        try:
            track[track_animoff_id] = bool(enabled)
            return True
        except Exception:
            values = getattr(track, "values", None)
            if isinstance(values, dict):
                values[track_animoff_id] = bool(enabled)
                return True
        return False

    def _apply_camera_anim_override_to_track(self, cam: Any, track: Any) -> None:
        if not self._camera_anim_override_active:
            return
        if self._camera_object_name(cam) != self._camera_anim_override_cam_name:
            return
        track_id = self._track_identifier(track)
        if track_id is None:
            return
        if track_id not in self._camera_anim_override_track_states:
            current_enabled = self._get_track_animation_enabled(track)
            self._camera_anim_override_track_states[track_id] = True if current_enabled is None else bool(current_enabled)
        self._set_track_animation_enabled(track, False)

    def _restore_camera_anim_override(self, doc: Any, cam: Any) -> bool:
        if not self._camera_anim_override_active:
            return False
        doc = self._camera_anim_override_doc if self._camera_anim_override_doc is not None else doc
        target = self._camera_anim_override_cam if self._camera_anim_override_cam is not None else cam
        if target is None and doc is not None:
            try:
                target = doc.SearchObject(self._camera_anim_override_cam_name)
            except Exception:
                target = None
        restored = False
        state_by_track = dict(self._camera_anim_override_track_states)
        for track in self._iter_camera_tracks(target):
            track_id = self._track_identifier(track)
            if track_id not in state_by_track:
                continue
            self._set_track_animation_enabled(track, bool(state_by_track[track_id]))
            restored = True
        self._camera_anim_override_active = False
        self._camera_anim_override_cam_name = ""
        self._camera_anim_override_cam = None
        self._camera_anim_override_doc = None
        self._camera_anim_override_track_states = {}
        self._camera_manual_active_until = 0.0
        if restored and doc is not None:
            fps = self._doc_fps(doc)
            try:
                current_frame = int(doc.GetTime().GetFrame(fps))
            except Exception:
                current_frame = 0
            self._set_document_frame(doc, current_frame, fps)
            self._sync_draw_views(c4d, animate=True)
            self._request_redraw()
        return restored

    def _set_camera_anim_override(self, doc: Any, cam: Any, *, manual_active: bool, now_mono: float) -> None:
        if c4d is None:
            return
        if manual_active:
            self._camera_manual_active_until = max(
                float(self._camera_manual_active_until or 0.0),
                float(now_mono) + float(self._camera_manual_control_hold_s),
            )
        # At a stopped keyed frame, C4D can evaluate the tracks again on a
        # redraw. Keep the live pose until a timeline command releases it.
        # During recording playback retain the existing short gesture hold.
        override_should_be_active = bool(manual_active or (
            self._camera_anim_override_active and not self._timeline_playing
        ) or (
            self._camera_manual_active_until and float(now_mono) < float(self._camera_manual_active_until)
        ))
        if not override_should_be_active:
            self._restore_camera_anim_override(doc, cam)
            return
        cam_name = self._camera_object_name(cam)
        if (self._camera_anim_override_active and self._camera_anim_override_cam == cam
                and self._camera_anim_override_doc == doc):
            for track in self._iter_camera_tracks(cam):
                self._apply_camera_anim_override_to_track(cam, track)
            return
        if self._camera_anim_override_active:
            self._restore_camera_anim_override(doc, None)
        self._camera_anim_override_active = True
        self._camera_anim_override_cam_name = cam_name
        self._camera_anim_override_cam = cam
        self._camera_anim_override_doc = doc
        self._camera_anim_override_track_states = {}
        for track in self._iter_camera_tracks(cam):
            track_id = self._track_identifier(track)
            if track_id is None:
                continue
            current_enabled = self._get_track_animation_enabled(track)
            self._camera_anim_override_track_states[track_id] = True if current_enabled is None else bool(current_enabled)
            self._set_track_animation_enabled(track, False)

    def _remove_vector_track(self, cam: Any, desc_id: Any, component_index: int) -> bool:
        if c4d is None or cam is None:
            return False
        try:
            vector_id = c4d.DescLevel(desc_id, c4d.DTYPE_VECTOR, 0)
            real_id = c4d.DescLevel(int(component_index) + 1000, c4d.DTYPE_REAL, 0)
            track_id = c4d.DescID(vector_id, real_id)
            find_track = getattr(cam, "FindCTrack", None)
            track = find_track(track_id) if callable(find_track) else None
            if track is None:
                return False
            remove_track = getattr(cam, "RemoveTrack", None)
            if callable(remove_track):
                try:
                    remove_track(track)
                    return True
                except Exception:
                    pass
            remove = getattr(track, "Remove", None)
            if callable(remove):
                try:
                    remove()
                    return True
                except Exception:
                    pass
            # Test fakes / last-resort mutable mapping.
            tracks = getattr(cam, "tracks", None)
            if isinstance(tracks, dict):
                tracks.pop(track_id, None)
                return True
        except Exception:
            return False
        return False

    def _clear_camera_record_tracks(self, cam: Any) -> bool:
        if c4d is None or cam is None:
            return False
        removed_any = False
        for desc_id in (c4d.ID_BASEOBJECT_POSITION, c4d.ID_BASEOBJECT_ROTATION):
            for idx in range(3):
                removed_any = self._remove_vector_track(cam, desc_id, idx) or removed_any
        fov_id = getattr(c4d, "CAMERAOBJECT_FOV", None)
        if fov_id is not None:
            removed_any = self._remove_real_track(cam, fov_id) or removed_any
        return removed_any

    def _delete_existing_keys_at_frame(self, curve: Any, frame: int, fps: int) -> None:
        if c4d is None or curve is None:
            return
        try:
            time_value = c4d.BaseTime(int(frame), int(fps))
        except Exception:
            time_value = None

        # Prefer FindKey/DelKey when the API is available.
        if time_value is not None:
            try:
                find_key = getattr(curve, "FindKey", None)
                del_key = getattr(curve, "DelKey", None)
                if callable(find_key) and callable(del_key):
                    while True:
                        found = find_key(time_value)
                        if not found:
                            break
                        key_index = None
                        if isinstance(found, dict):
                            key_index = found.get("idx", found.get("nidx"))
                        elif isinstance(found, (tuple, list)) and found:
                            key_index = found[0]
                        elif isinstance(found, int):
                            key_index = found
                        if key_index is None:
                            break
                        del_key(int(key_index))
                    return
            except Exception:
                pass

        # Fallback for tests or alternative curve APIs.
        try:
            values = getattr(curve, "values", None)
            if isinstance(values, dict):
                values.pop(int(frame), None)
        except Exception:
            pass

    def _create_or_update_key(
        self,
        doc: Any,
        curve: Any,
        frame: int,
        fps: int,
        value: float,
        *,
        defer_handle_update: bool = False,
    ) -> bool:
        if c4d is None or curve is None:
            return False
        try:
            time_value = c4d.BaseTime(int(frame), int(fps))
            self._delete_existing_keys_at_frame(curve, frame, fps)
            key_dict = curve.AddKey(time_value)
            if not key_dict:
                return False
            key = key_dict.get("key")
            key_index = key_dict.get("nidx", 0)
            if key is None:
                return False
            key.SetValue(curve, float(value))
            if not defer_handle_update:
                try:
                    curve.SetKeyDefault(doc, key_index)
                except Exception:
                    pass
            try:
                interpolation = getattr(c4d, "CINTERPOLATION_LINEAR", None)
                if interpolation is not None:
                    key.SetInterpolation(curve, interpolation)
            except Exception:
                pass
            return True
        except Exception:
            return False

    def _insert_camera_record_keyframes(
        self,
        doc: Any,
        cam: Any,
        *,
        frame: int,
        sample: Optional[CameraPoseSample] = None,
        fov_rad: Optional[float] = None,
        defer_handle_update: bool = False,
    ) -> bool:
        if c4d is None or doc is None or cam is None:
            return False
        fps = self._doc_fps(doc)
        pose_sample = sample if sample is not None else self._camera_pose_sample(cam)
        if pose_sample is None:
            return False
        position = pose_sample.position
        rotation = pose_sample.rotation
        self._camera_keyframes(cam, fps)

        ok_position = True
        ok_rotation = True
        for idx, value in enumerate(position):
            curve = self._ensure_vector_track(cam, c4d.ID_BASEOBJECT_POSITION, idx)
            ok_position = self._create_or_update_key(
                doc, curve, frame, fps, value, defer_handle_update=defer_handle_update,
            ) and ok_position
        for idx, value in enumerate(rotation):
            curve = self._ensure_vector_track(cam, c4d.ID_BASEOBJECT_ROTATION, idx)
            ok_rotation = self._create_or_update_key(
                doc, curve, frame, fps, value, defer_handle_update=defer_handle_update,
            ) and ok_rotation
        if fov_rad is not None:
            fov_id = getattr(c4d, "CAMERAOBJECT_FOV", None)
            if fov_id is not None:
                fov_curve = self._ensure_real_track(cam, fov_id)
                if fov_curve is not None:
                    self._create_or_update_key(
                        doc, fov_curve, frame, fps, float(fov_rad),
                        defer_handle_update=defer_handle_update,
                    )
        success = bool(ok_position and ok_rotation)
        if success:
            self._request_redraw()
            self._keyframes.add(int(frame))
            self._transform_keyframes.add(int(frame))
            try:
                tracks = self._iter_camera_tracks(cam)
                self._keyframe_counts = tuple(
                    (track.GetDescriptionID()[0].id, track.GetCurve().GetKeyCount())
                    for track in tracks
                )
                self._keyframe_curves = tuple(track.GetCurve() for track in tracks)
                self._keyframe_dirty = tuple(self._curve_key_dirty(curve) for curve in self._keyframe_curves)
            except Exception:
                self._keyframe_refresh_ts = 0.0
                self._keyframe_curves = ()
        return success

    def _tick_camera_recording(self, doc: Any, *, include_playback: bool) -> bool:
        if c4d is None or doc is None or not self._timeline_recording:
            return False
        now_mono = time.monotonic()
        self._set_camera_anim_override(doc, self._find_camera(doc), manual_active=False, now_mono=now_mono)
        frame = self._camera_record_next_frame_if_due(doc, now_mono, include_playback=include_playback)
        if frame is None:
            return False
        cam = self._prepare_record_camera(doc)
        if cam is None:
            return False
        if self._timeline_playing:
            if (not self._record_bake_every_frame) and not self._record_pose_samples:
                prev_keyed_frame = int(self._record_last_keyed_frame)
                if prev_keyed_frame >= 0 and int(frame) > (prev_keyed_frame + 1):
                    frame_gap = int(frame) - prev_keyed_frame - 1
                    self._record_playback_frame_gap_total += frame_gap
                    _log.warning(
                        "camera_record frame gap: prev=%s curr=%s missing=%s total_missing=%s",
                        prev_keyed_frame,
                        int(frame),
                        frame_gap,
                        int(self._record_playback_frame_gap_total),
                    )
                pose_sig = self._camera_pose_signature(cam)
                if pose_sig is not None and pose_sig == self._record_last_keyed_pose_sig:
                    self._record_duplicate_pose_skip_total += 1
                    _log.info(
                        "camera_record duplicate pose skip: frame=%s total_duplicate_pose_skips=%s",
                        int(frame),
                        int(self._record_duplicate_pose_skip_total),
                    )
                    self._finish_camera_recording_if_at_end(doc, int(frame))
                    return False
                keyed = self._insert_camera_record_keyframes(doc, cam, frame=int(frame))
                if keyed:
                    self._record_last_keyed_frame = int(frame)
                    self._record_next_frame = int(frame) + 1
                    self._record_last_keyframe_ts = time.monotonic()
                    self._record_last_keyed_pose_sig = pose_sig
                    self._record_last_pose_sample = self._camera_pose_sample(cam)
                self._finish_camera_recording_if_at_end(doc, int(frame))
                return keyed
            keyed = self._flush_record_playback_samples(doc, cam, up_to_frame=int(frame))
            self._finish_camera_recording_if_at_end(doc, int(frame))
            return keyed
        pose_sig = self._camera_pose_signature(cam)
        if (
            self._timeline_playing
            and (not self._record_bake_every_frame)
            and pose_sig is not None
            and pose_sig == self._record_last_keyed_pose_sig
        ):
            self._record_duplicate_pose_skip_total += 1
            _log.info(
                "camera_record duplicate pose skip: frame=%s total_duplicate_pose_skips=%s",
                int(frame),
                int(self._record_duplicate_pose_skip_total),
            )
            self._finish_camera_recording_if_at_end(doc, int(frame))
            return False
        keyed = self._insert_camera_record_keyframes(doc, cam, frame=int(frame))
        if keyed:
            self._record_last_keyed_pose_sig = pose_sig
        self._finish_camera_recording_if_at_end(doc, int(frame))
        return keyed

    def _record_live_playback_frame(self, doc: Any, cam: Any, payload: Optional[Dict[str, Any]] = None) -> bool:
        if c4d is None or doc is None or cam is None:
            return False
        if not (self._timeline_recording and self._timeline_playing):
            return False
        fps = self._doc_fps(doc)
        try:
            current_frame = int(doc.GetTime().GetFrame(fps))
        except Exception:
            return False

        target_frame_pos = self._recording_target_frame_position_for_payload(doc, payload, current_frame)
        sample = self._camera_pose_sample(cam, frame_pos=target_frame_pos)
        if sample is None:
            return False
        if (
            float(target_frame_pos) <= (float(self._record_last_keyed_frame) + 1e-6)
            and int(current_frame) <= int(self._record_last_keyed_frame)
        ):
            return False
        if float(target_frame_pos) > (float(self._record_last_keyed_frame) + 1e-6):
            self._store_record_pose_sample(float(target_frame_pos), sample)
        keyed = self._flush_record_playback_samples(doc, cam, up_to_frame=int(current_frame))
        self._finish_camera_recording_if_at_end(doc, int(current_frame))
        return keyed

    def is_recording_playback_active(self) -> bool:
        return bool(self._timeline_recording and self._timeline_playing)

    def _is_plain_timeline_playback_active(self) -> bool:
        return bool(self._timeline_playing and not self._timeline_recording)

    def _timeline_owns_camera_transform(self, doc: Any, cam: Any) -> bool:
        """Match Blender/iOS: adjacent camera keys own playback, scene animation does not."""
        if not self._is_plain_timeline_playback_active() or doc is None or cam is None:
            return False
        fps = self._doc_fps(doc)
        try:
            frame = int(doc.GetTime().GetFrame(fps))
            _, end = self._timeline_bounds(doc, fps)
        except Exception:
            return False
        _, transforms = self._camera_keyframes(cam, fps)
        return frame < end and frame in transforms and frame + 1 in transforms

    def _release_live_input_to_camera_playback(self, doc: Any, cam: Any) -> None:
        self._restore_camera_anim_override(doc, cam)
        self._reset_camera_input_state()

    def queue_recording_tick(self) -> bool:
        with self._recording_tick_lock:
            if self._recording_tick_enqueued:
                return False
            self._recording_tick_enqueued = True

        def _apply() -> ActionResult:
            try:
                doc = self._active_doc()
                if doc is None:
                    return ActionResult(False, "No active document")
                self._tick_camera_recording(doc, include_playback=True)
                return ActionResult(True, "Applied recording tick")
            finally:
                with self._recording_tick_lock:
                    self._recording_tick_enqueued = False

        def discard():
            with self._recording_tick_lock:
                self._recording_tick_enqueued = False
        try:
            self.action_queue.submit(_apply, kind="record_tick", on_discard=discard)
        except RuntimeError:
            discard()
            return False
        return True

    def queue_timeline_snapshot(self, *, reason: str = "", force: bool = False) -> None:
        def _apply() -> ActionResult:
            doc = self._active_doc()
            if doc is None:
                return ActionResult(False, "No active document")
            if self._is_plain_timeline_playback_active() and self._camera_anim_override_active:
                cam = self._find_camera(doc)
                if self._timeline_owns_camera_transform(doc, cam):
                    self._release_live_input_to_camera_playback(doc, cam)
                else:
                    self._set_camera_anim_override(doc, cam, manual_active=False,
                                                   now_mono=time.monotonic())
            self._emit_timeline_state_for_doc(doc, reason=reason, force=force)
            return ActionResult(True, "Published timeline snapshot")

        self.action_queue.submit(_apply, supersession="noop")

    def queue_release_live_camera(self) -> None:
        def _apply() -> ActionResult:
            self._restore_camera_anim_override(self._active_doc(), None)
            self._reset_camera_input_state()
            return ActionResult(True, "Released live camera animation")

        self.action_queue.submit(_apply)

    def _handle_cam_motion(self, payload: Dict[str, Any]) -> ActionResult:
        """AR camera from iOS.  Matches Blender's cam_motion pipeline:

        - Coordinate conversion iOS (right-handed) → C4D (left-handed)
        - Additive yaw (base camera heading + AR yaw delta)
        - Absolute pitch/roll from AR
        - Per-message deltaTranslation in world space
        """
        def _apply_from_payload(current_payload: Dict[str, Any]) -> ActionResult:
            if c4d is None:
                return ActionResult(False, "c4d module unavailable")

            doc = self._active_doc()
            cam = self._live_control_scene_camera(doc)
            if not cam:
                return ActionResult(False, "No camera found")

            if self._timeline_owns_camera_transform(doc, cam):
                self._release_live_input_to_camera_playback(doc, cam)
                return ActionResult(True, "Camera keyframes own playback")

            view_matrix = current_payload.get("viewMatrix")
            initial_view_matrix = current_payload.get("initialViewMatrix")
            delta_translation = current_payload.get("deltaTranslation")
            origin_id = current_payload.get("originId")
            translation_total = current_payload.get("translationTotal")
            if not isinstance(initial_view_matrix, dict):
                with self._ar_state_lock:
                    if self._safe_int(origin_id, -1) == self._ar_last_origin_id:
                        initial_view_matrix = self._ar_initial_view_matrix

            if not isinstance(view_matrix, dict):
                return ActionResult(False, "cam_motion missing viewMatrix")

            vm = self._matrix_from_simd_dict(view_matrix)
            if vm is None:
                return ActionResult(False, "cam_motion viewMatrix malformed")
            now_mono = time.monotonic()
            current_payload["__c4d_partial_application"] = True
            self._set_camera_anim_override(doc, cam, manual_active=True, now_mono=now_mono)

            # Current AR rotation in C4D space
            current_rot = self._ios_rot_to_c4d(~vm)
            current_hpb = c4d.utils.MatrixToHPB(current_rot)

            # ── Additive-yaw mode (needs initialViewMatrix) ──────
            if isinstance(initial_view_matrix, dict):
                ivm = self._matrix_from_simd_dict(initial_view_matrix)
                if ivm is not None:
                    initial_rot = self._ios_rot_to_c4d(~ivm)
                    initial_hpb = c4d.utils.MatrixToHPB(initial_rot)

                    # Detect AR session restarts via originId
                    try:
                        oid = int(origin_id) if origin_id is not None else None
                    except Exception:
                        oid = None

                    with self._ar_state_lock:
                        origin_changed = (
                            oid is not None and oid != self._ar_last_origin_id
                        )
                        if oid is not None:
                            self._ar_last_origin_id = oid
                        self._ar_initial_view_matrix = dict(initial_view_matrix)

                        # Capture base pose on first frame or origin change.
                        if self._ar_base_yaw is None or origin_changed:
                            mg = cam.GetMg()
                            base_hpb = c4d.utils.MatrixToHPB(mg)
                            self._ar_base_yaw = base_hpb.x
                            self._ar_cam_pos = c4d.Vector(mg.off)
                            self._ar_joystick_yaw = 0.0
                            self._ar_last_translation_total = None
                            self._ar_prev_current_yaw = float(current_hpb.x)
                            self._ar_unwrapped_yaw_delta = (0.0 if self._ar_rebase_next_rotation else
                                self._normalized_angle_rad(float(current_hpb.x) - float(initial_hpb.x)))
                            self._ar_rebase_next_rotation = False
                            self._ar_prev_motion_rx_ts = float(now_mono)
                            self._filtered_rotation = None
                            self._filtered_translation_delta = None
                            self._filter_last_ts = 0.0
                        else:
                            dt_motion = 1.0 / 60.0
                            prev_motion_ts = float(self._ar_prev_motion_rx_ts or 0.0)
                            if prev_motion_ts > 0.0 and now_mono > prev_motion_ts:
                                dt_motion = max(1.0 / 240.0, min(0.2, now_mono - prev_motion_ts))
                            self._ar_prev_motion_rx_ts = float(now_mono)

                            prev_sample_yaw = self._ar_prev_current_yaw
                            if prev_sample_yaw is None or not math.isfinite(float(prev_sample_yaw)):
                                self._ar_unwrapped_yaw_delta = self._normalized_angle_rad(
                                    float(current_hpb.x) - float(initial_hpb.x)
                                )
                            else:
                                yaw_step = self._normalized_angle_rad(float(current_hpb.x) - float(prev_sample_yaw))
                                max_yaw_step = max(0.18, min(math.pi, 8.0 * dt_motion))
                                if abs(yaw_step) > max_yaw_step:
                                    yaw_step = max(-max_yaw_step, min(max_yaw_step, yaw_step))
                                self._ar_unwrapped_yaw_delta = float(
                                    self._ar_unwrapped_yaw_delta or 0.0
                                ) + yaw_step
                            self._ar_prev_current_yaw = float(current_hpb.x)

                        base_yaw = float(self._ar_base_yaw or 0.0)
                        yaw_delta = float(self._ar_unwrapped_yaw_delta or 0.0)
                        joystick_yaw = float(self._ar_joystick_yaw)
                        self._ar_active_until = float(now_mono) + 0.25
                        tracked_cam_pos = (
                            c4d.Vector(self._ar_cam_pos)
                            if self._ar_cam_pos is not None
                            else c4d.Vector(cam.GetMg().off)
                        )
                        stabilize_rotation = bool(self._stabilize_rotation)
                        rotation_strength = self._clamp01(self._rotation_strength)
                        stabilize_translation = bool(self._stabilize_translation)
                        translation_strength = self._clamp01(self._translation_strength)
                        prev_filtered_rot = self._filtered_rotation
                        prev_filtered_delta = self._filtered_translation_delta
                        last_filter_ts = float(self._filter_last_ts or 0.0)
                        # Cumulative translation survives dropped packets and
                        # mirrored camera/control messages without double moves.
                        if isinstance(translation_total, (list, tuple)) and len(translation_total) >= 3:
                            total = c4d.Vector(*(self._safe_float(v) for v in translation_total[:3]))
                            if self._ar_rebase_next_translation_total:
                                source_delta = c4d.Vector(0.0, 0.0, 0.0)
                            else:
                                source_delta = total - self._ar_last_translation_total if self._ar_last_translation_total is not None else total
                            self._ar_last_translation_total = c4d.Vector(total)
                            self._ar_rebase_next_translation_total = False
                            delta_translation = [source_delta.x, source_delta.y, source_delta.z]
                        else:
                            self._ar_last_translation_total = None

                    # Heading: base + unwrapped delta. Pitch/bank are absolute AR.
                    final_hpb = c4d.Vector(
                        base_yaw + yaw_delta,
                        current_hpb.y,
                        current_hpb.z,
                    )

                    dt_filter = max(0.0, min(now_mono - last_filter_ts, 0.25)) if last_filter_ts > 0.0 else 0.0
                    if stabilize_rotation and rotation_strength > 1e-4:
                        alpha_rot = self._alpha_from_strength(rotation_strength, dt_filter)
                        if prev_filtered_rot is not None:
                            try:
                                prev_hpb = c4d.utils.MatrixToHPB(prev_filtered_rot)
                                final_hpb = c4d.Vector(
                                    float(prev_hpb.x) + self._normalized_angle_rad(float(final_hpb.x) - float(prev_hpb.x)) * alpha_rot,
                                    float(prev_hpb.y) + self._normalized_angle_rad(float(final_hpb.y) - float(prev_hpb.y)) * alpha_rot,
                                    float(prev_hpb.z) + self._normalized_angle_rad(float(final_hpb.z) - float(prev_hpb.z)) * alpha_rot,
                                )
                            except Exception:
                                pass

                    final_rot = c4d.utils.HPBToMatrix(final_hpb)
                    composed_rot = self._ar_rotation_with_joystick(final_rot, joystick_yaw)

                    # ── Delta translation ────────────────────────
                    new_off = c4d.Vector(tracked_cam_pos)
                    filtered_delta = c4d.Vector(0.0, 0.0, 0.0)
                    if isinstance(delta_translation, (list, tuple)) and len(delta_translation) >= 2:
                        dx = self._safe_float(delta_translation[0])
                        dy = self._safe_float(delta_translation[1])
                        dz = (
                            self._safe_float(delta_translation[2])
                            if len(delta_translation) > 2
                            else 0.0
                        )
                        # iOS → C4D position: negate Z for handedness
                        delta = c4d.Vector(dx, dy, -dz)
                        # Scale AR metres to document units
                        delta = delta * self._doc_units_per_meter(doc)
                        # Rotate by base yaw so movement aligns with C4D world
                        # (AR already reflects physical rotation — like Blender)
                        yaw_rot = c4d.utils.RotAxisToMatrix(
                            c4d.Vector(0, 1, 0), base_yaw + joystick_yaw
                        )
                        delta = yaw_rot.MulV(delta)
                        filtered_delta = c4d.Vector(delta)
                        if stabilize_translation and translation_strength > 1e-4:
                            alpha_translation = self._alpha_from_strength(translation_strength, dt_filter)
                            if prev_filtered_delta is not None:
                                filtered_delta = (
                                    c4d.Vector(prev_filtered_delta) * (1.0 - alpha_translation)
                                ) + (c4d.Vector(delta) * alpha_translation)
                        new_off = new_off + filtered_delta

                    new_mg = c4d.Matrix()
                    new_mg.v1 = composed_rot.v1
                    new_mg.v2 = composed_rot.v2
                    new_mg.v3 = composed_rot.v3
                    new_mg.off = new_off
                    units_per_meter = self._doc_units_per_meter(doc)
                    sample_ts = self._safe_float(current_payload.get("timestamp"), time.time())
                    if self.takes.active_recorder is not None:
                        fps_now = self._doc_fps(doc)
                        try:
                            cur_frame = float(doc.GetTime().GetFrame(fps_now))
                        except Exception:
                            cur_frame = 0.0
                        self.takes.active_recorder.record_motion_sample(
                            current_payload,
                            new_mg,
                            timestamp_s=sample_ts,
                            frame=cur_frame,
                            lens_mm=self._current_focal_mm,
                        )
                    display_mg = self.framing.apply_to_c4d_matrix(
                        new_mg,
                        c4d,
                        units_per_meter=units_per_meter,
                        sample_timestamp=sample_ts,
                    )
                    cam.SetMg(display_mg)
                    if self._latency_telemetry_enabled:
                        self._emit_control_trace_applied(current_payload, camera=cam)
                    self._ar_applied_samples += 1
                    self._ar_applied_motion_seq = self._safe_int(current_payload.get("motionSeq"), 0)
                    self._record_live_playback_frame(doc, cam, current_payload)
                    with self._ar_state_lock:
                        self._ar_cam_pos = c4d.Vector(new_off)
                        self._ar_final_rotation = final_rot
                        self._filtered_rotation = final_rot
                        self._filtered_translation_delta = filtered_delta
                        self._filter_last_ts = float(now_mono)
                    self._invalidate_orbit()
                    self._refresh_camera_view_after_control()
                    if self._timeline_recording and not self._timeline_playing:
                        self._tick_camera_recording(doc, include_playback=False)
                    if not self._latency_telemetry_enabled:
                        self._emit_control_trace_applied(current_payload)
                    return ActionResult(True, "Applied cam_motion (additive yaw)")

            # ── Fallback: simple mode (viewMatrix only) ──────────
            # Coordinate-converted world matrix — at least fixes inversions.
            c4d_world = self._ios_rot_to_c4d(~vm)
            world = ~vm
            c4d_world.off = c4d.Vector(world.off.x, world.off.y, -world.off.z)
            units_per_meter = self._doc_units_per_meter(doc)
            sample_ts = self._safe_float(current_payload.get("timestamp"), time.time())
            if self.takes.active_recorder is not None:
                fps_now = self._doc_fps(doc)
                try:
                    cur_frame = float(doc.GetTime().GetFrame(fps_now))
                except Exception:
                    cur_frame = 0.0
                self.takes.active_recorder.record_motion_sample(
                    current_payload,
                    c4d_world,
                    timestamp_s=sample_ts,
                    frame=cur_frame,
                    lens_mm=self._current_focal_mm,
                )
            display_world = self.framing.apply_to_c4d_matrix(
                c4d_world,
                c4d,
                units_per_meter=units_per_meter,
                sample_timestamp=sample_ts,
            )
            cam.SetMg(display_world)
            if self._latency_telemetry_enabled:
                self._emit_control_trace_applied(current_payload, camera=cam)
            self._ar_applied_samples += 1
            self._ar_applied_motion_seq = self._safe_int(current_payload.get("motionSeq"), 0)
            self._record_live_playback_frame(doc, cam, current_payload)
            self._invalidate_orbit()
            self._refresh_camera_view_after_control()
            if self._timeline_recording and not self._timeline_playing:
                self._tick_camera_recording(doc, include_playback=False)
            if not self._latency_telemetry_enabled:
                self._emit_control_trace_applied(current_payload)
            return ActionResult(True, "Applied cam_motion (simple)")

        payload = dict(payload or {})
        payload["__live_rx_mono"] = time.monotonic()
        with self._cam_motion_lock:
            origin = self._safe_int(payload.get("originId"), -1)
            sequence = positive_uint64(payload.get("motionSeqEnd", payload.get("motionSeq")))
            previous_origin, previous_sequence = self._cam_motion_rx_origin_id, self._cam_motion_last_rx_seq
            if self._released_live_input(payload):
                return ActionResult(True, "Ignored pre-release cam_motion")
            if self._cam_motion_rx_origin_id is not None and origin < self._cam_motion_rx_origin_id:
                return ActionResult(True, "Ignored old cam_motion origin")
            if sequence and not self._is_recenter(payload) and origin == self._cam_motion_rx_origin_id and sequence <= self._cam_motion_last_rx_seq:
                return ActionResult(True, "Ignored duplicate/stale cam_motion")
            if sequence:
                self._cam_motion_last_rx_seq = sequence
            self._cam_motion_rx_origin_id = origin
        try:
            self._submit_coalesced_action("cam_motion", payload, _apply_from_payload)
        except RuntimeError:
            # Rejected work must remain retryable, including its motion sequence.
            with self._cam_motion_lock:
                self._cam_motion_rx_origin_id = previous_origin
                self._cam_motion_last_rx_seq = previous_sequence
            raise
        return ActionResult(True, "Queued cam_motion")

    # ------------------------------------------------------------------
    # Orbit-around-pivot helpers
    # ------------------------------------------------------------------

    def _init_orbit_state(self, cam) -> None:
        """Determine orbit pivot from scene content centroid.

        Also captures the camera's current rotation matrix so we can track
        orientation between frames (like Blender tracks a quaternion).

        Uses the scene camera's current transform when linked. For editor
        views, BaseView.GetMg() supplies the displayed viewport orientation.
        """
        if c4d is None:
            return

        # Prefer BaseView.GetMg() — always reflects the actual viewport
        # orientation, even in orthographic / axonometric modes where the
        # camera object transform can diverge from the view.
        mg = None
        doc = self._active_doc()
        if doc is not None:
            bd = doc.GetActiveBaseDraw()
            if bd is not None:
                try:
                    if not bd.HasCameraLink():
                        mg = bd.GetMg()
                except Exception:
                    pass
        if mg is None:
            mg = cam.GetMg()

        pos = c4d.Vector(mg.off)
        forward = mg.v3.GetNormalized()  # C4D camera forward is +Z

        # Capture camera rotation matrix for tracked-orientation orbit.
        self._orbit_rot = c4d.Matrix()
        self._orbit_rot.v1 = c4d.Vector(mg.v1).GetNormalized()
        self._orbit_rot.v2 = c4d.Vector(mg.v2).GetNormalized()
        self._orbit_rot.v3 = c4d.Vector(mg.v3).GetNormalized()

        def _set_pivot(pivot, source):
            self._orbit_pivot = c4d.Vector(pivot)
            self._orbit_offset = pos - self._orbit_pivot
            self._orbit_distance = max(
                self._orbit_min_distance,
                (pos - self._orbit_pivot).GetLength(),
            )
            _log.debug(
                "Orbit pivot [%s]: (%.1f,%.1f,%.1f) dist=%.1f",
                source, pivot.x, pivot.y, pivot.z, self._orbit_distance,
            )

        # 1. Target expression tag — if the camera has an explicit target
        #    object, that's the most authoritative pivot.
        try:
            target_tag = cam.GetTag(c4d.Ttargetexpression)
            if target_tag:
                target_obj = target_tag[c4d.TARGETEXPRESSIONTAG_LINK]
                if target_obj:
                    _set_pivot(target_obj.GetMg().off, "target_tag")
                    return
        except Exception:
            pass

        # 2. Scene content centroid — walk all non-camera objects and
        #    compute the average position.  This gives an orbit center
        #    that matches what "Frame All" would orbit around, and feels
        #    natural for most scenes.  CAMERAOBJECT_TARGETDISTANCE is a
        #    static default (often 2000) that does NOT reflect where the
        #    actual content is, unlike Blender's r3d.view_location which
        #    always tracks the viewport pivot.
        if doc is not None:
            positions = []

            def _walk(node):
                while node:
                    try:
                        if not node.CheckType(c4d.Ocamera):
                            positions.append(c4d.Vector(node.GetMg().off))
                    except Exception:
                        pass
                    child = node.GetDown()
                    if child is not None:
                        _walk(child)
                    node = node.GetNext()

            try:
                first = doc.GetFirstObject()
                if first is not None:
                    _walk(first)
            except Exception as exc:
                _log.warning("Scene walk failed: %s", exc)

            _log.debug("Scene walk found %d non-camera objects", len(positions))

            if len(positions) > 0:
                centroid = c4d.Vector(0, 0, 0)
                for p in positions:
                    centroid = centroid + p
                centroid = centroid * (1.0 / len(positions))
                cam_to_centroid = (centroid - pos).GetLength()
                _log.debug(
                    "Scene centroid: (%.1f,%.1f,%.1f) cam_dist=%.1f",
                    centroid.x, centroid.y, centroid.z, cam_to_centroid,
                )
                if cam_to_centroid > self._orbit_min_distance:
                    _set_pivot(centroid, "scene_centroid({0})".format(len(positions)))
                    return

        # 3. Camera target distance — only if scene walk produced nothing
        #    AND the value has been explicitly changed from the C4D
        #    default of 2000.  The default is far too large for a useful
        #    orbit pivot — at 2000 units, orbit produces almost no
        #    parallax and feels like FPS look.
        try:
            target_dist = float(cam[c4d.CAMERAOBJECT_TARGETDISTANCE])
            # Only trust target_dist when it looks intentionally set
            # (anything other than the C4D default of 2000).
            if (
                target_dist > self._orbit_min_distance
                and abs(target_dist - 2000.0) > 1.0
            ):
                _set_pivot(pos + forward * target_dist, "target_distance")
                return
        except Exception:
            pass

        # 4. Fallback: place pivot at a sensible distance ahead of
        #    the camera.  Use the camera-to-origin distance (clamped)
        #    so the pivot roughly corresponds to the world center, or
        #    a modest fixed distance if the camera is near the origin.
        dist_from_origin = pos.GetLength()
        if dist_from_origin > self._orbit_min_distance:
            # Place pivot at the origin projection along camera forward,
            # but clamp to avoid extreme distances.
            to_origin = (c4d.Vector(0, 0, 0) - pos)
            along_forward = to_origin.x * forward.x + to_origin.y * forward.y + to_origin.z * forward.z
            if along_forward > self._orbit_min_distance:
                fallback_dist = min(along_forward, dist_from_origin)
            else:
                fallback_dist = min(300.0, max(5.0, dist_from_origin * 0.3))
        else:
            fallback_dist = self._orbit_default_target_distance
        _set_pivot(pos + forward * fallback_dist, "fallback")

    def _invalidate_orbit(self) -> None:
        """Invalidate orbit state so it re-initializes on next touch/joystick."""
        self._orbit_pivot = None
        self._orbit_offset = None
        self._orbit_distance = self._orbit_default_target_distance
        self._orbit_rot = None

    def _reset_orbit_state(self) -> None:
        """Clear orbit AND AR state (used on reconnect / mode switch)."""
        self._invalidate_orbit()
        with self._ar_state_lock:
            self._ar_base_yaw = None
            self._ar_cam_pos = None
            self._ar_last_origin_id = None
            self._ar_prev_current_yaw = None
            self._ar_unwrapped_yaw_delta = 0.0
            self._ar_prev_motion_rx_ts = 0.0
            self._ar_active_until = 0.0
            self._ar_final_rotation = None
            self._ar_joystick_yaw = 0.0
            self._ar_last_translation_total = None
            self._ar_rebase_next_translation_total = True
            self._ar_rebase_next_rotation = True
            self._ar_initial_view_matrix = None
            self._filtered_rotation = None
            self._filtered_translation_delta = None
            self._filter_last_ts = 0.0

    def _reset_camera_input_state(self) -> None:
        """Reset state that should not survive camera/viewport mode switches."""
        self._reset_orbit_state()
        self._last_cam_fps_ts = 0.0
        self._last_viewport_input_mode = ""
        self._last_move_mode = "fixed"
        self._last_move_multiplier = 1.0

    def _handle_cam_pose(self, payload: Dict[str, Any]) -> ActionResult:
        # iOS can emit `cam_pose` in some flows; treat it as `cam_motion`
        # with a view-matrix-only payload.
        return self._handle_cam_motion(payload)

    def _handle_cam_stabilization(self, payload: Dict[str, Any]) -> ActionResult:
        config_version = max(
            0,
            self._safe_int(payload.get("configVersion", payload.get("config_version")), 0),
        )
        stabilize_rotation = self._parse_bool(
            payload.get("stabilizeRotation", payload.get("stabilize_rotation")),
            False,
        )
        stabilize_translation = self._parse_bool(
            payload.get("stabilizeTranslation", payload.get("stabilize_translation")),
            False,
        )
        rotation_strength = self._clamp01(
            payload.get("rotationStrength", payload.get("rotation_strength"))
        )
        translation_strength = self._clamp01(
            payload.get("translationStrength", payload.get("translation_strength"))
        )

        with self._ar_state_lock:
            if config_version < int(self._stabilization_config_version):
                return ActionResult(True, "Ignored stale cam_stabilization")
            unchanged = (
                config_version == int(self._stabilization_config_version)
                and bool(self._stabilize_rotation) == bool(stabilize_rotation)
                and abs(float(self._rotation_strength) - float(rotation_strength)) <= 1e-6
                and bool(self._stabilize_translation) == bool(stabilize_translation)
                and abs(float(self._translation_strength) - float(translation_strength)) <= 1e-6
            )
            if unchanged:
                return ActionResult(True, "cam_stabilization unchanged")

            self._stabilization_config_version = int(config_version)
            self._stabilize_rotation = bool(stabilize_rotation)
            self._rotation_strength = float(rotation_strength)
            self._stabilize_translation = bool(stabilize_translation)
            self._translation_strength = float(translation_strength)
            self._filtered_rotation = None
            self._filtered_translation_delta = None
            self._filter_last_ts = 0.0

        return ActionResult(True, "Applied cam_stabilization")

    def _handle_cam_fps(self, payload: Dict[str, Any]) -> ActionResult:
        def _apply_from_payload(current_payload: Dict[str, Any]) -> ActionResult:
            if self._released_live_input(current_payload):
                return ActionResult(True, "Ignored pre-release cam_fps")
            if c4d is None:
                return ActionResult(False, "c4d module unavailable")

            doc = self._active_doc()
            with self._ar_state_lock:
                use_ar_camera = bool(time.monotonic() < self._ar_active_until and self._ar_final_rotation is not None)
            cam = self._live_control_scene_camera(doc) if use_ar_camera else self._find_camera(doc)
            if not cam:
                return ActionResult(False, "No camera found")

            if self._timeline_owns_camera_transform(doc, cam):
                self._release_live_input_to_camera_playback(doc, cam)
                return ActionResult(True, "Camera keyframes own playback")

            move_x, move_y, move_z = self._parse_vector3(current_payload.get("move"))
            look = (
                current_payload.get("look")
                if isinstance(current_payload.get("look"), (list, tuple))
                else [0.0, 0.0]
            )
            yaw = self._safe_float(look[0] if len(look) > 0 else 0.0)
            pitch = self._safe_float(look[1] if len(look) > 1 else 0.0)
            move_speed = self._safe_float(
                current_payload.get("moveSpeed", current_payload.get("move_speed", 2.0)),
                2.0,
            )
            look_speed = self._safe_float(
                current_payload.get("lookSpeed", current_payload.get("look_speed", 2.0)),
                2.0,
            )
            # The slot bounded each packet's remote duration, like Blender
            # viewport navigation. Apply its transform exactly once.
            now_mono = time.monotonic()
            if self._last_cam_fps_ts > 0.0 and now_mono - self._last_cam_fps_ts > 1.0:
                self._invalidate_orbit()
            self._last_cam_fps_ts = now_mono
            dt = self._safe_float(current_payload.get("dt"), 0.0)
            self._set_camera_anim_override(doc, cam, manual_active=True, now_mono=now_mono)
            # viewportInputMode is sticky: if the client sends it once on
            # gesture begin but omits it in subsequent delta updates, the
            # coalescer may replace the payload and lose the field.  Keep
            # the last explicitly sent value so orbit doesn't randomly
            # flip to FPS mode mid-gesture.
            vim_raw = current_payload.get(
                "viewportInputMode",
                current_payload.get("viewport_input_mode", current_payload.get("inputMode")),
            )
            if isinstance(vim_raw, str) and vim_raw.strip():
                self._last_viewport_input_mode = vim_raw.strip().lower()
            viewport_input_mode = self._last_viewport_input_mode
            is_touch = (viewport_input_mode == "touch")
            with self._ar_state_lock:
                ar_active = bool(now_mono < self._ar_active_until and self._ar_final_rotation is not None)
                ar_position = c4d.Vector(self._ar_cam_pos) if ar_active and self._ar_cam_pos is not None else None
                ar_rotation = (self._ar_rotation_with_joystick(self._ar_final_rotation, self._ar_joystick_yaw)
                               if ar_active else None)

            if is_touch:
                # ── Touch mode: orbit around pivot ──────────────────
                # Port of Blender's quaternion-based orbit.  We track the
                # camera's rotation matrix (_orbit_rot) between frames and
                # apply yaw/pitch to BOTH the rotation AND the offset vector,
                # exactly as Blender applies its quaternion to both.
                if self._orbit_pivot is None:
                    self._init_orbit_state(cam)

                rot = self._orbit_rot  # tracked rotation matrix
                pivot = c4d.Vector(self._orbit_pivot)
                # Derive rel from tracked state (same as joystick path)
                # instead of reading cam.GetMg().off which can be stale
                # after SetMg() — especially after joystick translation.
                stored_dist = max(
                    self._orbit_min_distance, self._orbit_distance
                )
                rel = (c4d.Vector(self._orbit_offset) if self._orbit_offset is not None
                       else (-c4d.Vector(rot.v3)).GetNormalized() * stored_dist)

                yaw_angle = yaw * look_speed * dt
                pitch_angle = pitch * look_speed * dt

                # Yaw gain compensation for steep pitch (matches Blender).
                # Uses camera forward from tracked rotation, not offset direction.
                if abs(yaw_angle) > 1e-9:
                    fwd = rot.v3.GetNormalized()  # C4D camera forward = +Z axis
                    horiz = (fwd.x * fwd.x + fwd.z * fwd.z) ** 0.5  # XZ = horizontal in Y-up
                    yaw_gain = 1.0 / max(0.6, min(1.0, horiz))
                    yaw_angle *= yaw_gain

                # Orbit: rotate BOTH orientation AND offset around pivot.
                # Yaw around world Y (Blender: world Z).
                # Preserve distance before rotation to prevent drift.
                orbit_dist_before = rel.GetLength()
                if abs(yaw_angle) > 1e-6:
                    yaw_rm = c4d.utils.RotAxisToMatrix(
                        c4d.Vector(0, 1, 0), yaw_angle
                    )
                    # Rotate orientation (like Blender: rot = yaw_q @ rot)
                    rot.v1 = yaw_rm.MulV(rot.v1)
                    rot.v2 = yaw_rm.MulV(rot.v2)
                    rot.v3 = yaw_rm.MulV(rot.v3)
                    # Rotate offset (like Blender: rel = yaw_q @ rel)
                    rel = yaw_rm.MulV(rel)

                # Pitch around camera right axis (like Blender: rot @ (1,0,0)).
                if abs(pitch_angle) > 1e-6:
                    right_axis = rot.v1.GetNormalized()  # camera right from tracked rotation
                    pitch_rm = c4d.utils.RotAxisToMatrix(
                        right_axis, pitch_angle
                    )
                    rot.v1 = pitch_rm.MulV(rot.v1)
                    rot.v2 = pitch_rm.MulV(rot.v2)
                    rot.v3 = pitch_rm.MulV(rot.v3)
                    rel = pitch_rm.MulV(rel)

                # Re-clamp rel to pre-rotation distance to prevent
                # floating-point drift accumulating over many frames.
                if abs(move_y) < 1e-9 and orbit_dist_before > self._orbit_min_distance:
                    rel_len_now = rel.GetLength()
                    if rel_len_now > 1e-6 and abs(rel_len_now - orbit_dist_before) > 1e-6:
                        rel = rel.GetNormalized() * orbit_dist_before

                # Re-orthogonalize to prevent numerical drift.
                # Blender does rot.normalize(); we re-orthogonalize the basis.
                v3 = rot.v3.GetNormalized()
                v1 = (rot.v2 % v3).GetNormalized()
                if v1.GetLengthSquared() < 1e-6:
                    v1 = c4d.Vector(1, 0, 0)
                v2 = (v3 % v1).GetNormalized()
                rot.v1 = v1
                rot.v2 = v2
                rot.v3 = v3

                # Derive world-space axes from tracked rotation
                # (like Blender: right_w = rot @ (1,0,0), etc.)
                right_w = c4d.Vector(rot.v1)
                up_w = c4d.Vector(rot.v2)

                # Blender touch navigation has a fixed view-proportional
                # baseline, independent of the joystick's metres/s slider.
                nav_scale = 3.0 * dt
                distance = max(self._orbit_min_distance, rel.GetLength())

                # FOV-aware pan gain using the actual projection matrix
                # from BaseDraw.GetViewMatrix() — matches Blender's
                # r3d.window_matrix approach exactly.
                p00 = 0.0
                p11 = 0.0
                try:
                    _doc = self._active_doc()
                    _bd = _doc.GetActiveBaseDraw() if _doc else None
                    if _bd is not None:
                        proj = _bd.GetViewMatrix(
                            c4d.DRAW_GET_VIEWMATRIX_PROJECTION
                        )
                        # 4x4 row-major → [0]=m00, [5]=m11
                        p00 = abs(float(proj[0]))
                        p11 = abs(float(proj[5]))
                except Exception:
                    pass
                # Fallback: derive from camera FOV property
                if p00 < 1e-6:
                    try:
                        fov_h = float(cam[c4d.CAMERAOBJECT_FOV] or 0)
                    except Exception:
                        fov_h = 0.0
                    p00 = (1.0 / _tan(fov_h / 2.0)) if fov_h > 0.01 else 2.0
                if p11 < 1e-6:
                    p11 = p00  # assume square pixels

                pan_distance = max(distance, self._orbit_pan_distance_floor)
                pan_gain_x = (2.0 * pan_distance / p00) if p00 > 1e-6 else (2.0 * pan_distance)
                pan_gain_y = (2.0 * pan_distance / p11) if p11 > 1e-6 else (2.0 * pan_distance)
                # Pan in view plane (horizontal sign inverted to match drag feel).
                pivot = (
                    pivot
                    + (-right_w * move_x * nav_scale * pan_gain_x)
                    + (up_w * move_z * nav_scale * pan_gain_y)
                )

                # Exponential dolly
                rel_len = rel.GetLength()
                rel_dir = rel.GetNormalized()
                if rel_len < 1e-6:
                    # Degenerate: place camera at stored distance behind pivot
                    # rel = pos - pivot, points from pivot TO camera,
                    # opposite of camera forward (+Z), so use -rot.v3
                    rel = (-rot.v3) * max(
                        self._orbit_min_distance, self._orbit_distance
                    )
                    rel_len = rel.GetLength()
                    rel_dir = rel.GetNormalized()
                if abs(move_y) > 1e-9:
                    dolly_boost = 1.0
                    if rel_len < self._orbit_dolly_distance_floor:
                        dolly_boost = min(
                            4.0,
                            self._orbit_dolly_distance_floor / max(rel_len, 1e-6),
                        )
                    zoom_factor = _exp(
                        -move_y * nav_scale * 0.65 * dolly_boost
                    )
                    target_dist = max(self._orbit_min_distance, rel_len * zoom_factor)
                    rel = rel_dir * target_dist

                # Write back camera using tracked rotation directly.
                # No VectorToHPB — avoids gimbal and ordering issues.
                new_mg = c4d.Matrix()
                new_mg.v1 = rot.v1
                new_mg.v2 = rot.v2
                new_mg.v3 = rot.v3
                new_mg.off = pivot + rel
                cam.SetMg(new_mg)
                if self._latency_telemetry_enabled:
                    self._emit_control_trace_applied(current_payload, camera=cam)
                self._record_live_playback_frame(doc, cam, current_payload)
                self._refresh_camera_view_after_control()

                # Update stored orbit state
                self._orbit_rot = rot
                self._orbit_pivot = pivot
                self._orbit_offset = c4d.Vector(rel)
                self._orbit_distance = rel.GetLength()

                self._orbit_frame_count += 1

            else:
                # ── Joystick mode: turn in place + FPS translation ──
                # Translation moves camera and pivot together; look changes
                # orientation while retaining the camera's world position.
                #
                # Unlike touch, we derive rel from the TRACKED orbit
                # state (rot + distance) instead of reading mg.off.
                # cam.SetMg() on the editor camera may not persist
                # between ticks, so re-reading mg.off gives a stale
                # position that corrupts the pivot-camera relationship
                # when large translations are involved.
                if self._orbit_pivot is None:
                    self._init_orbit_state(cam)

                rot = self._orbit_rot
                pivot = c4d.Vector(self._orbit_pivot)
                stored_dist = max(
                    self._orbit_min_distance, self._orbit_distance
                )
                # rel from tracked state: camera is behind pivot along
                # the opposite of the rotation's forward axis.
                rel = (c4d.Vector(self._orbit_offset) if self._orbit_offset is not None
                       else (-c4d.Vector(rot.v3)).GetNormalized() * stored_dist)
                position = pivot + rel
                if ar_active:
                    rot = ar_rotation
                    position = ar_position
                movement_rot = None
                if ar_active:
                    # Blender translates in the roll-free view basis before
                    # applying this joystick tick's yaw. Physical AR owns tilt.
                    move_hpb = c4d.utils.MatrixToHPB(rot)
                    movement_rot = c4d.utils.HPBToMatrix(c4d.Vector(move_hpb.x, move_hpb.y, 0.0))

                # Rotation from look joystick
                # (no yaw gain compensation — that is touch-only in Blender)
                yaw_angle = yaw * look_speed * dt
                pitch_angle = pitch * look_speed * dt
                if ar_active:
                    # Blender keeps physical AR tilt and adds joystick yaw.
                    pitch_angle = 0.0

                if abs(yaw_angle) > 1e-6:
                    yaw_rm = c4d.utils.RotAxisToMatrix(
                        c4d.Vector(0, 1, 0), yaw_angle
                    )
                    rot.v1 = yaw_rm.MulV(rot.v1)
                    rot.v2 = yaw_rm.MulV(rot.v2)
                    rot.v3 = yaw_rm.MulV(rot.v3)

                if abs(pitch_angle) > 1e-6:
                    right_axis = rot.v1.GetNormalized()
                    pitch_rm = c4d.utils.RotAxisToMatrix(
                        right_axis, pitch_angle
                    )
                    rot.v1 = pitch_rm.MulV(rot.v1)
                    rot.v2 = pitch_rm.MulV(rot.v2)
                    rot.v3 = pitch_rm.MulV(rot.v3)

                # Re-orthogonalize
                v3 = rot.v3.GetNormalized()
                v1 = (rot.v2 % v3).GetNormalized()
                if v1.GetLengthSquared() < 1e-6:
                    v1 = c4d.Vector(1, 0, 0)
                v2 = (v3 % v1).GetNormalized()
                rot.v1 = v1
                rot.v2 = v2
                rot.v3 = v3

                # FPS translation: move camera and pivot together.
                # Axis mapping matches Blender: mx=right, my=forward, mz=up.
                # Forward follows the view axis even with an off-axis pivot.
                # Scale by doc-units-per-meter so speed matches Blender.
                translation_rot = movement_rot if movement_rot is not None else rot
                right_w = c4d.Vector(translation_rot.v1)
                up_w = c4d.Vector(translation_rot.v2)
                forward_w = translation_rot.v3.GetNormalized()
                unit_scale = self._doc_units_per_meter(doc)
                nav_scale = move_speed * dt * unit_scale
                translate = (
                    (right_w * move_x)
                    + (forward_w * move_y)
                    + (up_w * move_z)
                ) * nav_scale
                if str(current_payload.get("moveMode", "fixed")).lower() == "adaptive":
                    # Match Blender's screen-proportional movement baseline
                    # using cached scene-surface Auto Depth raycast when available,
                    # falling back cleanly to the current orbit reference depth.
                    reference = pivot - position
                    fallback_depth = max(
                        self._orbit_min_distance,
                        abs(reference.x * forward_w.x + reference.y * forward_w.y
                            + reference.z * forward_w.z),
                    )
                    depth = self._probe_adaptive_depth(
                        doc,
                        cam,
                        position,
                        forward_w,
                        fallback_depth,
                        move_x=move_x,
                        move_z=move_z,
                        unit_scale=unit_scale,
                    )
                    try:
                        fov = self._safe_float(cam[c4d.CAMERAOBJECT_FOV], 0.9)
                    except Exception:
                        fov = 0.9
                    fov = max(0.01, min(3.0, fov))
                    horizontal_span = 2.0 * depth * _tan(fov / 2.0)
                    vertical_span = horizontal_span / max(0.01, self.viewport_aspect_ratio)
                    scale = 0.35 * max(1e-6, self._safe_float(current_payload.get("moveMultiplier"), 1.0)) * dt
                    translate = (right_w * move_x * horizontal_span
                                 + up_w * move_z * vertical_span
                                 + forward_w * move_y * ((horizontal_span + vertical_span) / 2.0)) * scale
                position = position + translate
                if abs(yaw_angle) > 1e-6 or abs(pitch_angle) > 1e-6:
                    # Blender joystick look turns in place. Re-anchor the
                    # pivot along the new view axis without moving the camera.
                    rel = (-rot.v3.GetNormalized()) * max(self._orbit_min_distance, rel.GetLength())
                    pivot = position - rel
                else:
                    pivot = pivot + translate

                # Write camera using tracked rotation
                new_mg = c4d.Matrix()
                new_mg.v1 = rot.v1
                new_mg.v2 = rot.v2
                new_mg.v3 = rot.v3
                new_mg.off = pivot + rel
                if ar_active:
                    # The shared live position includes joystick translation;
                    # the next AR packet must continue from it.
                    new_mg.off = position
                    with self._ar_state_lock:
                        self._ar_cam_pos = c4d.Vector(position)
                        self._ar_joystick_yaw += yaw_angle
                cam.SetMg(new_mg)
                if self._latency_telemetry_enabled:
                    self._emit_control_trace_applied(current_payload, camera=cam)
                self._record_live_playback_frame(doc, cam, current_payload)
                self._refresh_camera_view_after_control()

                self._orbit_rot = rot
                self._orbit_pivot = pivot
                self._orbit_offset = c4d.Vector(rel)
                self._orbit_distance = rel.GetLength()

            if self._timeline_recording and not self._timeline_playing:
                self._tick_camera_recording(doc, include_playback=False)
            self._fps_applied_samples += 1
            if self.takes.active_recorder is not None:
                self.takes.active_recorder.mark_replay_issue("Joystick navigation used")
            if not self._latency_telemetry_enabled:
                self._emit_control_trace_applied(current_payload)
            return ActionResult(True, "Applied cam_fps")

        # Preserve modes before coalescing, so a gesture-begin packet is not
        # lost when a later delta omits its optional navigation fields.
        payload = dict(payload or {})
        with self._coalesced_lock:
            input_mode = payload.get("viewportInputMode", payload.get("viewport_input_mode", payload.get("inputMode")))
            if isinstance(input_mode, str) and input_mode.strip():
                self._last_viewport_input_mode = input_mode.strip().lower()
            move_mode = payload.get("moveMode", payload.get("move_mode"))
            if isinstance(move_mode, str) and move_mode.strip().lower() in ("fixed", "adaptive"):
                self._last_move_mode = move_mode.strip().lower()
            multiplier = payload.get("moveMultiplier", payload.get("move_multiplier"))
            if multiplier is not None:
                self._last_move_multiplier = max(1e-6, self._safe_float(multiplier, 1.0))
            payload["viewportInputMode"] = self._last_viewport_input_mode
            payload["moveMode"] = self._last_move_mode
            payload["moveMultiplier"] = self._last_move_multiplier

        payload["__live_rx_mono"] = time.monotonic()
        self._submit_coalesced_action("cam_fps", payload, _apply_from_payload)
        return ActionResult(True, "Queued cam_fps")

    def _invalidate_auto_depth_cache(self) -> None:
        self._auto_depth_cache_depth = None
        self._auto_depth_cache_ts = 0.0
        self._auto_depth_cache_pos = None
        self._auto_depth_cache_fwd = None

    def _probe_adaptive_depth(
        self,
        doc: Any,
        cam: Any,
        position: Any,
        forward_w: Any,
        fallback_depth: float,
        *,
        move_x: float = 0.0,
        move_z: float = 0.0,
        unit_scale: float = 100.0,
    ) -> float:
        """Cached Auto Depth raycast against scene polygon objects (Blender 3.2.1 parity)."""
        if c4d is None or doc is None:
            return float(fallback_depth)
        utils = getattr(c4d, "utils", None)
        collider_cls = getattr(utils, "GeRayCollider", None) if utils is not None else None
        if collider_cls is None:
            return float(fallback_depth)

        now = time.monotonic()
        pos_t = (float(position.x), float(position.y), float(position.z))
        fwd_t = (float(forward_w.x), float(forward_w.y), float(forward_w.z))

        # Invalidate cache immediately on lateral strafing/panning or pose shift.
        lateral_active = abs(float(move_x)) > 1e-4 or abs(float(move_z)) > 1e-4
        if lateral_active:
            self._invalidate_auto_depth_cache()
        elif (
            self._auto_depth_cache_depth is not None
            and (now - self._auto_depth_cache_ts) < self._auto_depth_ttl_s
            and self._auto_depth_cache_pos is not None
            and self._auto_depth_cache_fwd is not None
        ):
            dx = pos_t[0] - self._auto_depth_cache_pos[0]
            dy = pos_t[1] - self._auto_depth_cache_pos[1]
            dz = pos_t[2] - self._auto_depth_cache_pos[2]
            moved_sq = dx * dx + dy * dy + dz * dz
            dot_fwd = (
                fwd_t[0] * self._auto_depth_cache_fwd[0]
                + fwd_t[1] * self._auto_depth_cache_fwd[1]
                + fwd_t[2] * self._auto_depth_cache_fwd[2]
            )
            max_lateral = max(1e-3, self._auto_depth_lateral_invalidate_m * float(unit_scale or 100.0))
            if moved_sq <= (max_lateral * max_lateral) and dot_fwd >= 0.999:
                return float(self._auto_depth_cache_depth)

        ray_length = max(1000.0, float(fallback_depth) * 100.0)
        best_dist: Optional[float] = None
        first = doc.GetFirstObject() if hasattr(doc, "GetFirstObject") else None
        if first is not None:
            poly_type = getattr(c4d, "Opolygon", None)
            collider = collider_cls()
            tested = 0
            for obj in self._walk_scene_objects(first):
                if tested >= 64:
                    break
                if obj is cam:
                    continue
                target_poly = None
                try:
                    if poly_type is not None and obj.CheckType(poly_type):
                        target_poly = obj
                    elif hasattr(obj, "GetCache"):
                        cache = obj.GetCache()
                        if cache is not None and (poly_type is None or cache.CheckType(poly_type)):
                            target_poly = cache
                except Exception:
                    continue
                if target_poly is None:
                    continue
                tested += 1
                try:
                    if not collider.Init(target_poly):
                        continue
                    inv_mg = ~target_poly.GetMg()
                    local_pos = inv_mg * position
                    local_dir = inv_mg.MulV(forward_w).GetNormalized()
                    if not collider.Intersect(local_pos, local_dir, ray_length):
                        continue
                    hit = collider.GetNearestIntersection()
                    if isinstance(hit, dict):
                        dist = self._safe_float(hit.get("distance"), -1.0)
                        if dist > self._orbit_min_distance and (best_dist is None or dist < best_dist):
                            best_dist = dist
                except Exception:
                    continue

        if best_dist is not None and math.isfinite(best_dist) and best_dist > self._orbit_min_distance:
            self._auto_depth_cache_depth = float(best_dist)
            self._auto_depth_cache_ts = now
            self._auto_depth_cache_pos = pos_t
            self._auto_depth_cache_fwd = fwd_t
            return float(best_dist)
        return float(fallback_depth)

    @staticmethod
    def _ar_rotation_with_joystick(rotation, yaw):
        result = c4d.Matrix()
        yaw_matrix = c4d.utils.RotAxisToMatrix(c4d.Vector(0, 1, 0), yaw)
        result.v1 = yaw_matrix.MulV(rotation.v1)
        result.v2 = yaw_matrix.MulV(rotation.v2)
        result.v3 = yaw_matrix.MulV(rotation.v3)
        return result

    @staticmethod
    def _ios_rot_to_c4d(m):
        """Convert an iOS-space rotation matrix to C4D coordinate space.

        iOS ARKit: right-handed (X-right, Y-up, -Z forward)
        C4D:       left-handed  (X-right, Y-up, +Z forward)

        Applies ``C @ M @ C`` where ``C = diag(1, 1, -1)`` (negate Z).
        """
        if c4d is None:
            return m
        r = c4d.Matrix()
        r.v1 = c4d.Vector(m.v1.x, m.v1.y, -m.v1.z)
        r.v2 = c4d.Vector(m.v2.x, m.v2.y, -m.v2.z)
        r.v3 = c4d.Vector(-m.v3.x, -m.v3.y, m.v3.z)
        return r

    def _handle_timeline(self, payload: Dict[str, Any]) -> ActionResult:
        action = str(payload.get("action", "")).strip().lower()

        # Seek/set_frame are coalesced so rapid iOS scrubbing only applies the
        # latest position instead of queueing every intermediate frame.
        if action in ("seek", "set_frame"):
            def _apply_seek(p: Dict[str, Any]) -> ActionResult:
                if c4d is None:
                    return ActionResult(False, "c4d module unavailable")
                doc = self._active_doc()
                if doc is None:
                    return ActionResult(False, "No active document")
                p["__c4d_partial_application"] = True
                self._restore_camera_anim_override(doc, None)
                self._reset_camera_input_state()
                fps = self._doc_fps(doc)
                frame = self._safe_int(p.get("frame"), doc.GetTime().GetFrame(fps))
                self._set_document_frame(doc, frame, fps)
                self._sync_draw_views(c4d, animate=True)
                self._emit_timeline_state_for_doc(doc)
                self._emit_control_trace_applied(p)
                return ActionResult(True, "Applied timeline seek -> {0}".format(frame))

            self._submit_coalesced_action("timeline_seek", payload, _apply_seek)
            return ActionResult(True, "Queued timeline seek (coalesced)")

        def _apply() -> ActionResult:
            if c4d is None:
                return ActionResult(False, "c4d module unavailable")

            doc = self._active_doc()
            if doc is None:
                return ActionResult(False, "No active document")

            fps = self._doc_fps(doc)
            changed = False

            preserve_live_pose = (
                action in ("play", "play_forward", "play_back", "play_backward", "resume", "set_range")
                and time.monotonic() < max(self._ar_active_until, self._camera_manual_active_until)
            )
            if action != "pause" and not preserve_live_pose:
                payload["__c4d_partial_application"] = True
                self._restore_camera_anim_override(doc, None)
                self._reset_camera_input_state()

            if action == "set_range":
                start, end = self._timeline_bounds(doc, fps)
                start = self._safe_int(payload.get("start"), start)
                end = max(start, self._safe_int(payload.get("end"), end))
                infinite = self._parse_bool(payload.get("end_infinite", payload.get("endInfinite")),
                                            self._is_timeline_end_infinite(doc))
                doc.SetMinTime(c4d.BaseTime(start, fps))
                payload["__c4d_partial_application"] = True
                doc.SetMaxTime(c4d.BaseTime(end, fps))
                doc.SetLoopMinTime(c4d.BaseTime(start, fps))
                doc.SetLoopMaxTime(c4d.BaseTime(end, fps))
                self._timeline_range_doc = doc
                self._timeline_end_infinite = infinite
                self._set_document_frame(doc, doc.GetTime().GetFrame(fps), fps)
                changed = True
            elif action == "release_live_camera":
                changed = True
            elif action in ("step", "step_forward", "next_frame"):
                direction = self._safe_int(payload.get("direction"), 1)
                direction = -1 if direction < 0 else 1
                current_frame = doc.GetTime().GetFrame(fps)
                self._set_document_frame(doc, current_frame + direction, fps)
                changed = True
            elif action in ("step_back", "step_backward", "prev_frame", "previous_frame"):
                current_frame = doc.GetTime().GetFrame(fps)
                self._set_document_frame(doc, current_frame - 1, fps)
                changed = True
            elif action in ("play_back", "play_backward"):
                changed = self._set_timeline_playback(doc, True, forward=False)
                self._timeline_playing = True
            elif action in ("play", "play_forward", "resume"):
                changed = self._set_timeline_playback(doc, True)
                self._timeline_playing = True
            elif action in ("pause", "stop"):
                payload["__c4d_partial_application"] = True
                changed = self._set_timeline_playback(doc, False)
                self._timeline_playing = False

            if changed:
                payload["__c4d_partial_application"] = True
                # Synchronous DrawViews so the SceneHook cache has the new
                # frame before the next capture-pump read.  EventAdd alone is
                # async and often too late.  animate=True so C4D evaluates
                # keyframes/expressions at the new time.
                self._sync_draw_views(c4d, animate=True)

            self._emit_timeline_state_for_doc(doc)
            self._emit_control_trace_applied(payload)
            return ActionResult(True, "Applied timeline {0}".format(action or "noop"))

        self._submit_control_action(_apply, payload, persistent=True, supersession="playback" if action in ("play", "play_forward", "play_back", "play_backward", "resume", "pause", "stop") else "noop" if action in ("", "noop", "snapshot") else "")
        return ActionResult(True, "Queued timeline")

    def _current_render_mode(self, doc: Any) -> str:
        try:
            bd = doc.GetActiveBaseDraw()
            return "rendered" if (bd[c4d.BASEDRAW_DATA_HQ_VIEWPORT]
                                  and bd[c4d.BASEDRAW_DATA_TEXTURES]) else "solid"
        except Exception:
            return "solid"

    def _handle_render_mode(self, payload: Dict[str, Any]) -> ActionResult:
        mode = str(payload.get("mode") or payload.get("render_mode") or "").strip().lower()
        if mode not in ("solid", "rendered"):
            return ActionResult(False, "Unsupported render_mode {0}".format(mode))

        def _apply() -> ActionResult:
            if c4d is None:
                return ActionResult(False, "c4d module unavailable")
            doc = self._active_doc()
            bd = doc.GetActiveBaseDraw() if doc is not None else None
            if bd is None:
                return ActionResult(False, "No active base draw")
            # The live material preview uses C4D's enhanced hardware viewport.
            # Redshift's separate progressive RenderView is not this framebuffer.
            rendered = mode == "rendered"
            bd[c4d.BASEDRAW_DATA_SDISPLAYACTIVE] = c4d.BASEDRAW_SDISPLAY_GOURAUD
            bd[c4d.BASEDRAW_DATA_TEXTURES] = rendered
            bd[c4d.BASEDRAW_DATA_HQ_VIEWPORT] = rendered
            for name in ("BASEDRAW_DATA_HQ_SHADOWS", "BASEDRAW_DATA_HQ_REFLECTIONS",
                         "BASEDRAW_DATA_HQ_TRANSPARENCY", "BASEDRAW_DATA_HQ_NOISES"):
                key = getattr(c4d, name, None)
                if key is not None:
                    bd[key] = rendered
            self._sync_draw_views(c4d)
            self._request_redraw()
            self._emit_state("render_mode", {"mode": self._current_render_mode(doc),
                                            "backend": "c4d_hardware_viewport", "ts": time.time()})
            self._emit_timeline_state_for_doc(doc)
            return ActionResult(True, "Applied render_mode {0}".format(mode))

        self.action_queue.submit(_apply)
        return ActionResult(True, "Queued render_mode")

    def _handle_viewport_mode(self, payload: Dict[str, Any]) -> ActionResult:
        def _apply() -> ActionResult:
            if c4d is None:
                return ActionResult(False, "c4d module unavailable")

            doc = self._active_doc()
            if doc is None:
                return ActionResult(False, "No active document")

            bd = doc.GetActiveBaseDraw()
            if bd is None:
                return ActionResult(False, "No active base draw")

            mode = str(payload.get("mode", "")).lower()
            if mode == "camera":
                cam = self._find_scene_camera(doc)
                if cam is None:
                    cam = self._ensure_scene_camera(doc, bd)
                if cam is None:
                    return ActionResult(False, "No scene camera available")
                try:
                    bd.SetSceneCamera(cam)
                except Exception:
                    return ActionResult(False, "Failed to switch to camera view")
                payload["__c4d_partial_application"] = True
                self._reset_camera_input_state()
                self._invalidate_camera_cache()
                self._sync_draw_views(c4d)
                self._request_redraw()
                self._emit_state(
                    "viewport_mode",
                    {"mode": "camera", "ts": time.time()},
                )
                self._emit_timeline_state_for_doc(doc)
                self._emit_control_trace_applied(payload)
                return ActionResult(True, "Applied viewport_mode camera")
            if mode == "viewport":
                try:
                    bd.SetSceneCamera(None)
                except Exception:
                    return ActionResult(False, "Failed to switch to viewport view")
                payload["__c4d_partial_application"] = True
                bd[c4d.BASEDRAW_DATA_SDISPLAYACTIVE] = c4d.BASEDRAW_SDISPLAY_GOURAUD
                self._reset_camera_input_state()
                self._invalidate_camera_cache()
                self._sync_draw_views(c4d)
                self._request_redraw()
                self._emit_state(
                    "viewport_mode",
                    {"mode": "viewport", "ts": time.time()},
                )
                self._emit_timeline_state_for_doc(doc)
                self._emit_control_trace_applied(payload)
                return ActionResult(True, "Applied viewport_mode viewport")
            elif mode in ("wireframe", "lines"):
                bd[c4d.BASEDRAW_DATA_SDISPLAYACTIVE] = c4d.BASEDRAW_SDISPLAY_NOSHADING
                payload["__c4d_partial_application"] = True
            else:
                return ActionResult(False, "Unsupported viewport_mode {0}".format(mode or ""))
            self._request_redraw()
            self._emit_control_trace_applied(payload)
            return ActionResult(True, "Applied viewport_mode")

        mode = str(payload.get("mode", "")).lower()
        # Viewport also writes shading, so neither dimension can safely shed it.
        supersession = "viewport_camera" if mode == "camera" else "viewport_shading" if mode in ("wireframe", "lines") else ""
        self._submit_control_action(_apply, payload, persistent=True, supersession=supersession)
        return ActionResult(True, "Queued viewport_mode")

    def _handle_scan_anchor_start(self, payload: Dict[str, Any]) -> ActionResult:
        try:
            scan_anchor_id = int(payload.get("scanAnchorId"))
        except Exception:
            return ActionResult(False, "scan_anchor_start missing scanAnchorId")

        def _apply() -> ActionResult:
            if c4d is None:
                return ActionResult(False, "c4d module unavailable")
            doc = self._active_doc()
            if doc is None:
                return ActionResult(False, "No active document")
            anchor_pos = self._scan_anchor_vector(doc, scan_anchor_id)
            if anchor_pos is None:
                return ActionResult(False, "Failed to capture scan anchor position")
            self._scan_active_anchor_id = int(scan_anchor_id)
            self._scan_anchor_positions[int(scan_anchor_id)] = (
                float(anchor_pos.x),
                float(anchor_pos.y),
                float(anchor_pos.z),
            )
            return ActionResult(True, "Applied scan_anchor_start")

        self.action_queue.submit(_apply)
        return ActionResult(True, "Queued scan_anchor_start")

    def _handle_scan(self, payload: Dict[str, Any]) -> ActionResult:
        payload_copy = dict(payload or {})
        self._submit_scan_action(payload_copy)
        return ActionResult(True, "Queued scan (coalesced)")

    def _handle_config(self, payload: Dict[str, Any]) -> ActionResult:
        framing = {}
        for mode in ("camera", "viewport"):
            value = payload.get(mode + "Framing", payload.get(mode + "_framing"))
            if payload.get("mode") == mode:
                value = payload.get("framingMode", value)
            if value in ("fit", "fill"):
                framing[mode] = value
        if framing:
            def _apply() -> ActionResult:
                self._emit_state("presentation_framing", framing)
                self._request_redraw()
                return ActionResult(True, "Applied presentation framing")
            self.action_queue.submit(_apply)
        return ActionResult(True, "Accepted config")

    def _handle_focal_length(self, payload: Dict[str, Any]) -> ActionResult:
        def _apply(current_payload) -> ActionResult:
            mm = max(1.0, min(self._safe_float(current_payload.get("mm",
                current_payload.get("focal_length", current_payload.get("focalLength", 35.0))), 35.0), 1000.0))
            self._current_focal_mm = mm
            if c4d is None:
                return ActionResult(False, "c4d module unavailable")

            doc = self._active_doc()
            cam = self._live_control_scene_camera(doc)
            if not cam:
                return ActionResult(False, "No scene camera found")

            aperture = self._safe_float(cam[c4d.CAMERAOBJECT_APERTURE], 36.0)
            fov = 2.0 * atan((aperture * 0.5) / mm)
            try:
                cam[c4d.CAMERAOBJECT_FOV] = fov
            except Exception:
                pass
            if self._timeline_recording and self.takes.active_recorder is not None:
                fps_now = self._doc_fps(doc)
                try:
                    cur_frame_int = int(doc.GetTime().GetFrame(fps_now))
                except Exception:
                    cur_frame_int = max(0, int(self._record_last_keyed_frame or 0))
                fov_id = getattr(c4d, "CAMERAOBJECT_FOV", None)
                if fov_id is not None:
                    fov_curve = self._ensure_real_track(cam, fov_id)
                    if fov_curve is not None:
                        self._create_or_update_key(doc, fov_curve, cur_frame_int, fps_now, fov)
            if self.takes.active_recorder is not None:
                fps_now = self._doc_fps(doc)
                try:
                    cur_frame = float(doc.GetTime().GetFrame(fps_now))
                except Exception:
                    cur_frame = 0.0
                self.takes.active_recorder.record_focal_event(
                    mm,
                    timestamp_s=self._safe_float(current_payload.get("timestamp"), time.time()),
                    frame=cur_frame,
                )
            self._request_redraw()

            self._emit_state(
                "focal_length",
                {
                    "mm": mm,
                    "focal_length": mm,
                    "ts": time.time(),
                },
            )
            self._emit_control_trace_applied(current_payload)
            return ActionResult(True, "Applied focal_length")

        self._submit_coalesced_action("focal_length", payload, _apply)
        return ActionResult(True, "Queued focal_length")

    def _handle_camera_record(self, payload: Dict[str, Any]) -> ActionResult:
        action = str(payload.get("action", "")).strip().lower()
        def _apply() -> ActionResult:
            doc = self._active_doc()
            if action == "start":
                self._timeline_recording = True
                payload["__c4d_partial_application"] = True
                self._timeline_playing = self._parse_bool(payload.get("autoplay"), True)
                self._reset_camera_record_state()
                self._record_bake_every_frame = True
            elif action in ("stop", "pause"):
                payload["__c4d_partial_application"] = True
                # Stop is a queue barrier. Flush through the current frame
                # while recording ownership and pending pose samples exist.
                try:
                    self._tick_camera_recording(doc, include_playback=True)
                    self._log_camera_record_summary(action)
                    if doc is not None and self.takes.active_recorder is not None:
                        cam_for_stop = self._prepare_record_camera(doc)
                        stop_fps = self._doc_fps(doc)
                        try:
                            stop_frame = float(doc.GetTime().GetFrame(stop_fps))
                        except Exception:
                            stop_frame = float(self._record_last_keyed_frame or 0)
                        framing_prov = self.framing.stop_recording_provenance()
                        self.takes.finish_recording(
                            cam_for_stop,
                            c4d,
                            end_frame=stop_frame,
                            framing_provenance=framing_prov,
                        )
                        self._finalize_record_curves(doc, cam_for_stop)
                        self.takes.sync_take_overrides(doc, cam_for_stop, c4d)
                finally:
                    self._timeline_recording = False
                    self._timeline_playing = False
                    self._reset_camera_record_state()
            if doc is not None:
                if action == "start":
                    cam = self._prepare_record_camera(doc)
                    if cam is not None:
                        start_frame = 0
                        start_fps = self._doc_fps(doc)
                        try:
                            start_frame = int(doc.GetTime().GetFrame(start_fps))
                        except Exception:
                            start_frame = 0
                        is_continue = False
                        if self.takes.should_manage_recording(cam, c4d):
                            framing_initial = self.framing.start_recording_provenance()
                            _entry, is_continue = self.takes.begin_recording(
                                doc,
                                cam,
                                c4d,
                                fps=float(start_fps),
                                start_frame=float(start_frame),
                                units_per_meter=self._doc_units_per_meter(doc),
                                lens_mm=self._current_focal_mm,
                                framing_initial=framing_initial,
                            )
                        if not is_continue:
                            self._clear_camera_record_tracks(cam)
                        start_sample = self._camera_pose_sample(cam, frame_pos=float(start_frame))
                        keyed = self._insert_camera_record_keyframes(doc, cam, frame=int(start_frame), sample=start_sample)
                        if keyed:
                            self._record_last_keyed_frame = int(start_frame)
                            self._record_next_frame = int(start_frame) + 1
                            self._record_last_keyframe_ts = time.monotonic()
                            self._record_last_keyed_pose_sig = start_sample.pose_sig if start_sample is not None else None
                            self._record_last_pose_sample = start_sample
                        self._record_start_frame = int(start_frame)
                        self._record_playback_start_epoch_ns = max(
                            0,
                            self._safe_int(payload.get("__omniscient_recv_epoch_ns"), 0),
                            int(time.time_ns()),
                        )
                    self._extend_recording_range(doc, self._doc_fps(doc), doc.GetTime().GetFrame(self._doc_fps(doc)))
                    self._set_timeline_playback(doc, self._timeline_playing)
                    self.queue_recording_tick()
                    self._sync_draw_views(c4d, animate=True)
                    if self.record_start_finished_callback is not None:
                        self.record_start_finished_callback()
                elif action in ("stop", "pause"):
                    self._restore_camera_anim_override(doc, None)
                    self._set_timeline_playback(doc, False)
                    self._sync_draw_views(c4d, animate=True)
                self._emit_timeline_state_for_doc(doc)
            else:
                self._emit_state(
                    "timeline_state",
                    {
                        "recording": self._timeline_recording,
                        "playing": self._timeline_playing,
                        "focal_length": self._current_focal_mm,
                        "latency_telemetry_enabled": bool(self._latency_telemetry_enabled),
                        "ts": time.time(),
                    },
                )
            self._emit_control_trace_applied(payload)
            return ActionResult(True, "Applied camera_record")

        self._submit_control_action(_apply, payload, persistent=True, supersession="camera_record" if action in ("start", "stop", "pause") else "")
        return ActionResult(True, "Queued camera_record")

    def _handle_framing_message(self, msg_type: str, payload: Dict[str, Any]) -> ActionResult:
        """Handle explicit framing.* messages from phone or local UI."""
        msg = dict(payload or {})
        msg["type"] = msg_type
        if self.framing.enqueue_message(msg):
            return ActionResult(True, "Queued {0}".format(msg_type))
        return ActionResult(False, "Rejected {0}".format(msg_type))

    def set_framing_home_from_pivot(self) -> ActionResult:
        """Resolve the current C4D active object / modeling pivot as AR framing Home."""
        if c4d is None:
            return ActionResult(False, "c4d module unavailable")
        doc = self._active_doc()
        if doc is None:
            return ActionResult(False, "No active document")
        pivot_obj = doc.GetActiveObject() if hasattr(doc, "GetActiveObject") else None
        if pivot_obj is None:
            return ActionResult(False, "Select an object to define the framing origin")
        mg = pivot_obj.GetMg() if hasattr(pivot_obj, "GetMg") else None
        if mg is None:
            return ActionResult(False, "Active object has no world matrix")
        ok = self.framing.set_home_from_c4d_matrix(mg, units_per_meter=self._doc_units_per_meter(doc))
        return ActionResult(ok, "Framing Home queued from pivot" if ok else "Could not queue framing Home")

    def reprocess_camera_take(
        self,
        take_id: str,
        *,
        smoothing: Optional[float] = None,
        focal_mode: Optional[str] = None,
        focal_constant: Optional[float] = None,
        focal_scale: Optional[float] = None,
        focal_offset: Optional[float] = None,
    ) -> ActionResult:
        """Offline re-smoothing and/or focal-length reprocessing for a managed take."""
        if c4d is None:
            return ActionResult(False, "c4d module unavailable")
        doc = self._active_doc()
        cam = self._live_control_scene_camera(doc)
        if doc is None or cam is None:
            return ActionResult(False, "No active document or scene camera")

        def _write_keys(target_doc, target_cam, rows, *, focal_only: bool = False):
            if hasattr(target_doc, "StartUndo"):
                target_doc.StartUndo()
            try:
                fov_id = getattr(c4d, "CAMERAOBJECT_FOV", None)
                if not focal_only:
                    self._clear_camera_record_tracks(target_cam)
                elif fov_id is not None:
                    self._remove_real_track(target_cam, fov_id)
                aperture = self._safe_float(target_cam[c4d.CAMERAOBJECT_APERTURE], 36.0)
                fps_val = self._doc_fps(target_doc)
                last_fov = None
                for frame_val, pos, hpb, lens_mm in rows:
                    frame_int = int(round(frame_val))
                    fov_rad = 2.0 * atan((aperture * 0.5) / max(1.0, float(lens_mm)))
                    last_fov = fov_rad
                    if not focal_only:
                        sample = CameraPoseSample(
                            frame_pos=float(frame_val),
                            position=pos,
                            rotation=hpb,
                            pose_sig=pos + hpb,
                        )
                        self._insert_camera_record_keyframes(
                            target_doc,
                            target_cam,
                            frame=frame_int,
                            sample=sample,
                            fov_rad=fov_rad,
                            defer_handle_update=True,
                        )
                    elif fov_id is not None:
                        fov_curve = self._ensure_real_track(target_cam, fov_id)
                        if fov_curve is not None:
                            self._create_or_update_key(
                                target_doc,
                                fov_curve,
                                frame_int,
                                fps_val,
                                fov_rad,
                                defer_handle_update=True,
                            )
                if last_fov is not None:
                    try:
                        target_cam[c4d.CAMERAOBJECT_FOV] = last_fov
                    except Exception:
                        pass
                self._finalize_record_curves(target_doc, target_cam)
                self.takes.sync_take_overrides(target_doc, target_cam, c4d, take_id=take_id)
            finally:
                if hasattr(target_doc, "EndUndo"):
                    target_doc.EndUndo()
            self._sync_draw_views(c4d, animate=True)

        try:
            rows = self.takes.reprocess_take(
                doc,
                cam,
                c4d,
                take_id,
                smoothing=smoothing,
                focal_mode=focal_mode,
                focal_constant=focal_constant,
                focal_scale=focal_scale,
                focal_offset=focal_offset,
                write_keys_callback=_write_keys,
            )
            return ActionResult(True, "Reprocessed take ({0} keys)".format(len(rows)))
        except Exception as exc:
            return ActionResult(False, str(exc))

    def _handle_playerReady(self, payload: Dict[str, Any]) -> ActionResult:
        def _apply() -> ActionResult:
            doc = self._active_doc()
            if doc is not None:
                self._emit_timeline_state_for_doc(doc)
            self._emit_state(
                "focal_length",
                {
                    "mm": self._current_focal_mm,
                    "focal_length": self._current_focal_mm,
                    "ts": time.time(),
                },
            )
            return ActionResult(True, "playerReady acknowledged")

        self.action_queue.submit(_apply)
        return ActionResult(True, "Queued playerReady")

    def _handle_clock_sync_ping(self, payload: Dict[str, Any]) -> ActionResult:
        from .control_trace import ControlEventIds, positive_uint64
        seq = positive_uint64(payload.get("seq"))
        client_send_epoch_ns = positive_uint64(payload.get("clientSendEpochNs", payload.get("client_send_epoch_ns")))
        now_ns = positive_uint64(payload.get("__omniscient_recv_epoch_ns")) or time.time_ns()

        def _apply() -> ActionResult:
            sent_ns = time.time_ns()
            reply = {"id": payload.get("id"), "serverEpochNs": sent_ns,
                     "seq": seq, "clientSendEpochNs": client_send_epoch_ns,
                     "blenderRecvEpochNs": now_ns, "blenderSendEpochNs": sent_ns,
                     "ts": time.time()}
            if seq > 0 and client_send_epoch_ns > 0 and 0 < now_ns <= sent_ns:
                reply.update(virtualCameraRecvEpochNs=now_ns, virtualCameraSendEpochNs=sent_ns)
            self._emit_state(
                "clock_sync_pong",
                reply,
            )
            return ActionResult(True, "Applied clock_sync_ping")

        self.action_queue.submit(_apply)
        return ActionResult(True, "Queued clock_sync_ping")
