"""C4D action hooks for applying remote control messages."""

from __future__ import annotations

import threading
import time
import os
from math import atan, exp as _exp, tan as _tan
from dataclasses import dataclass
from queue import Empty, Queue
from typing import Any, Callable, Dict, Optional, Tuple


@dataclass
class ActionResult:
    success: bool
    message: str = ""
    data: Optional[Dict[str, Any]] = None


class MainThreadActionQueue:
    """Queue for marshaling scene mutations to the C4D main thread."""

    def __init__(self):
        self._queue: "Queue[Callable[[], ActionResult]]" = Queue()
        self._lock = threading.Lock()

    def submit(self, fn: Callable[[], ActionResult]) -> None:
        with self._lock:
            self._queue.put(fn)

    def drain(self, max_items: int = 32) -> int:
        processed = 0
        for _ in range(max(0, max_items)):
            try:
                fn = self._queue.get_nowait()
            except Empty:
                break
            fn()
            processed += 1
        return processed

    def has_items(self) -> bool:
        with self._lock:
            return not self._queue.empty()


class C4DActions:
    """Dispatcher for C4D scene actions coming from remote control."""

    def __init__(
        self,
        action_queue: Optional[MainThreadActionQueue] = None,
        state_callback: Optional[Callable[[str, Dict[str, Any]], None]] = None,
    ):
        self.action_queue = action_queue or MainThreadActionQueue()
        self.state_callback = state_callback
        self._timeline_playing = False
        self._timeline_recording = False
        self._current_focal_mm = 35.0
        self._redraw_pending = False
        self._redraw_lock = threading.Lock()
        self._coalesced_lock = threading.Lock()
        self._coalesced_payloads: Dict[str, Dict[str, Any]] = {}
        self._coalesced_enqueued: Dict[str, bool] = {}
        self._coalesce_camera_controls = str(
            os.environ.get("OMNISCIENT_C4D_COALESCE_CAMERA_CONTROLS", "1")
        ).strip().lower() in ("1", "true", "yes", "on")
        # Repeated EventAdd calls during high-frequency camera control can trigger
        # recursive redraw pressure in C4D's AppKit draw cycle, so keep a strict
        # throttle. Redraw forcing is enabled by default to keep viewport streaming
        # responsive while interaction loops are active.
        self._eventadd_redraw_enabled = str(
            os.environ.get("OMNISCIENT_C4D_ACTION_EVENTADD", "1")
        ).strip().lower() in ("1", "true", "yes", "on")
        try:
            redraw_hz = float(os.environ.get("OMNISCIENT_C4D_ACTION_REDRAW_HZ", "20.0"))
        except (TypeError, ValueError):
            redraw_hz = 20.0
        if redraw_hz <= 0.0:
            redraw_hz = 20.0
        self._min_redraw_interval_s = 1.0 / redraw_hz
        self._last_redraw_ts = 0.0

        # Orbit-around-pivot state for touch camera control.
        # Lazy-initialized on first touch cam_fps from camera's current pose.
        self._orbit_pivot = None        # c4d.Vector or None
        self._orbit_distance = 5.0
        self._orbit_default_target_distance = 5.0
        self._orbit_pan_distance_floor = 0.5
        self._orbit_dolly_distance_floor = 0.5
        self._orbit_dolly_gain = 1.0
        self._orbit_min_distance = 0.05

    def dispatch(self, msg_type: str, payload: Dict[str, Any]) -> ActionResult:
        handler_name = "_handle_{0}".format(msg_type)
        handler = getattr(self, handler_name, None)
        if handler is None:
            return ActionResult(success=False, message="Unhandled control message: {0}".format(msg_type))
        return handler(payload)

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
    def _parse_vector3(value: Any) -> Tuple[float, float, float]:
        if isinstance(value, (list, tuple)) and len(value) >= 3:
            return (
                C4DActions._safe_float(value[0]),
                C4DActions._safe_float(value[1]),
                C4DActions._safe_float(value[2]),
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
        try:
            import c4d  # type: ignore
        except Exception:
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
            import c4d  # type: ignore
            return c4d.documents.GetActiveDocument()
        except Exception:
            return None

    @staticmethod
    def _find_camera(doc) -> Optional[Any]:
        if doc is None:
            return None
        try:
            import c4d  # type: ignore
        except Exception:
            return None

        preferred_names = ("Camera_Omni", "OmniscientCamera", "Omniscient Camera")
        for name in preferred_names:
            obj = doc.SearchObject(name)
            if obj and obj.CheckType(c4d.Ocamera):
                return obj

        bd = doc.GetRenderBaseDraw() or doc.GetActiveBaseDraw()
        if bd:
            scene_cam = bd.GetSceneCamera(doc)
            if scene_cam and scene_cam.CheckType(c4d.Ocamera):
                return scene_cam

        def walk(node):
            while node:
                if node.CheckType(c4d.Ocamera):
                    return node
                child = walk(node.GetDown())
                if child:
                    return child
                node = node.GetNext()
            return None

        return walk(doc.GetFirstObject())

    def _emit_state(self, msg_type: str, payload: Dict[str, Any]) -> None:
        if self.state_callback:
            self.state_callback(msg_type, payload)

    def _request_redraw(self) -> None:
        with self._redraw_lock:
            self._redraw_pending = True

    def request_redraw(self) -> None:
        self._request_redraw()

    def _submit_coalesced_action(
        self,
        key: str,
        payload: Dict[str, Any],
        apply_payload: Callable[[Dict[str, Any]], ActionResult],
    ) -> None:
        payload_copy = dict(payload or {})
        with self._coalesced_lock:
            self._coalesced_payloads[key] = payload_copy
            if self._coalesced_enqueued.get(key, False):
                return
            self._coalesced_enqueued[key] = True

        def _drain_latest() -> ActionResult:
            with self._coalesced_lock:
                latest_payload = dict(self._coalesced_payloads.pop(key, {}))
                self._coalesced_enqueued[key] = False

            result = apply_payload(latest_payload)

            with self._coalesced_lock:
                should_resubmit = (key in self._coalesced_payloads) and not self._coalesced_enqueued.get(key, False)
                if should_resubmit:
                    self._coalesced_enqueued[key] = True
            if should_resubmit:
                self.action_queue.submit(_drain_latest)
            return result

        self.action_queue.submit(_drain_latest)

    def flush_redraw(self) -> bool:
        """Issue at most one EventAdd call for all actions applied in this cycle."""
        if not self._eventadd_redraw_enabled:
            with self._redraw_lock:
                self._redraw_pending = False
            return False
        try:
            import c4d  # type: ignore
        except Exception:
            with self._redraw_lock:
                self._redraw_pending = False
            return False

        now = time.monotonic()
        should_redraw = False
        with self._redraw_lock:
            if not self._redraw_pending:
                return False
            if (now - self._last_redraw_ts) < self._min_redraw_interval_s:
                return False
            self._redraw_pending = False
            self._last_redraw_ts = now
            should_redraw = True

        if not should_redraw:
            return False
        try:
            force_redraw = getattr(c4d, "EVENT_FORCEREDRAW", None)
            if force_redraw is None:
                c4d.EventAdd()
            else:
                c4d.EventAdd(int(force_redraw))
            return True
        except Exception:
            return False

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
        try:
            import c4d  # type: ignore
        except Exception:
            return int(frame)

        start, end = self._timeline_bounds(doc, fps)
        clamped = max(start, min(int(frame), end))
        target = c4d.BaseTime(clamped, fps)

        set_doc_time = getattr(c4d.documents, "SetDocumentTime", None)
        if callable(set_doc_time):
            try:
                if set_doc_time(doc, target):
                    return clamped
            except Exception:
                pass

        try:
            doc.SetTime(target)
        except Exception:
            pass
        return clamped

    @staticmethod
    def _set_timeline_playback(doc: Any, playing: bool, forward: bool = True) -> bool:
        try:
            import c4d  # type: ignore
        except Exception:
            return False

        run_animation = getattr(c4d.documents, "RunAnimation", None)
        if not callable(run_animation):
            return False
        try:
            return bool(run_animation(doc, not playing, bool(forward)))
        except Exception:
            return False

    def _emit_timeline_state_for_doc(self, doc: Any) -> None:
        fps = self._doc_fps(doc)
        start, end = self._timeline_bounds(doc, fps)
        frame = start
        try:
            frame = int(doc.GetTime().GetFrame(fps))
        except Exception:
            pass

        self._emit_state(
            "timeline_state",
            {
                "frame": frame,
                "start": start,
                "end": end,
                "fps": fps,
                "playing": self._timeline_playing,
                "recording": self._timeline_recording,
                "focal_length": self._current_focal_mm,
                "ts": time.time(),
            },
        )

    def queue_timeline_snapshot(self) -> None:
        def _apply() -> ActionResult:
            doc = self._active_doc()
            if doc is None:
                return ActionResult(False, "No active document")
            self._emit_timeline_state_for_doc(doc)
            return ActionResult(True, "Published timeline snapshot")

        self.action_queue.submit(_apply)

    def _handle_cam_motion(self, payload: Dict[str, Any]) -> ActionResult:
        def _apply_from_payload(current_payload: Dict[str, Any]) -> ActionResult:
            try:
                import c4d  # type: ignore
            except Exception:
                return ActionResult(False, "c4d module unavailable")

            doc = self._active_doc()
            cam = self._find_camera(doc)
            if not cam:
                return ActionResult(False, "No camera found")

            view_matrix = current_payload.get("viewMatrix")
            if isinstance(view_matrix, dict):
                vm = self._matrix_from_simd_dict(view_matrix)
                if vm is not None:
                    try:
                        cam.SetMg(~vm)
                    except Exception:
                        pass

            dx, dy, dz = self._parse_vector3(current_payload.get("deltaTranslation"))
            scale = self._safe_float(current_payload.get("scale", 1.0), 1.0)
            if any((dx, dy, dz)):
                mg = cam.GetMg()
                mg.off += c4d.Vector(dx * scale, dy * scale, dz * scale)
                cam.SetMg(mg)

            self._request_redraw()
            return ActionResult(True, "Applied cam_motion")

        if self._coalesce_camera_controls:
            self._submit_coalesced_action("cam_motion", payload, _apply_from_payload)
        else:
            self.action_queue.submit(lambda: _apply_from_payload(dict(payload or {})))
        return ActionResult(True, "Queued cam_motion")

    # ------------------------------------------------------------------
    # Orbit-around-pivot helpers
    # ------------------------------------------------------------------

    def _init_orbit_state(self, cam) -> None:
        """Determine orbit pivot from scene context (target, selection, or nearest object)."""
        try:
            import c4d  # type: ignore
        except Exception:
            return
        mg = cam.GetMg()
        pos = c4d.Vector(mg.off)
        forward = (-mg.v3).GetNormalized()

        # 1. Target camera: use target object position as pivot.
        try:
            target_tag = cam.GetTag(c4d.Ttargetexpression)
            if target_tag:
                target_obj = target_tag[c4d.TARGETEXPRESSIONTAG_LINK]
                if target_obj:
                    self._orbit_pivot = c4d.Vector(target_obj.GetMg().off)
                    self._orbit_distance = max(
                        self._orbit_min_distance,
                        (pos - self._orbit_pivot).GetLength(),
                    )
                    return
        except Exception:
            pass

        doc = None
        try:
            doc = cam.GetDocument() or c4d.documents.GetActiveDocument()
        except Exception:
            pass

        # 2. Active/selected object: orbit around it.
        if doc:
            try:
                active = doc.GetActiveObject()
                if active and active != cam:
                    self._orbit_pivot = c4d.Vector(active.GetMg().off)
                    self._orbit_distance = max(
                        self._orbit_min_distance,
                        (pos - self._orbit_pivot).GetLength(),
                    )
                    return
            except Exception:
                pass

        # 3. Nearest scene object: find the closest non-camera object.
        if doc:
            try:
                obj = doc.GetFirstObject()
                best_pivot = None
                best_dist = float('inf')
                checked = 0
                while obj and checked < 50:
                    if obj != cam:
                        op = obj.GetMg().off
                        d = (pos - op).GetLength()
                        if d > 0.1 and d < best_dist:
                            best_dist = d
                            best_pivot = c4d.Vector(op)
                    obj = obj.GetNext()
                    checked += 1
                if best_pivot is not None:
                    self._orbit_pivot = best_pivot
                    self._orbit_distance = best_dist
                    return
            except Exception:
                pass

        # 4. Fallback: place pivot along camera forward.
        self._orbit_pivot = pos + forward * self._orbit_default_target_distance
        self._orbit_distance = self._orbit_default_target_distance

    def _reset_orbit_state(self) -> None:
        """Clear orbit state so it re-initializes on next touch cam_fps."""
        self._orbit_pivot = None
        self._orbit_distance = self._orbit_default_target_distance

    def _handle_cam_fps(self, payload: Dict[str, Any]) -> ActionResult:
        def _apply_from_payload(current_payload: Dict[str, Any]) -> ActionResult:
            try:
                import c4d  # type: ignore
            except Exception:
                return ActionResult(False, "c4d module unavailable")

            doc = self._active_doc()
            cam = self._find_camera(doc)
            if not cam:
                return ActionResult(False, "No camera found")

            move_x, move_y, move_z = self._parse_vector3(current_payload.get("move"))
            look = (
                current_payload.get("look")
                if isinstance(current_payload.get("look"), (list, tuple))
                else [0.0, 0.0]
            )
            yaw = self._safe_float(look[0] if len(look) > 0 else 0.0)
            pitch = self._safe_float(look[1] if len(look) > 1 else 0.0)
            move_speed = self._safe_float(current_payload.get("moveSpeed") or 2.0, 2.0)
            look_speed = self._safe_float(current_payload.get("lookSpeed") or 2.0, 2.0)
            dt = self._safe_float(current_payload.get("dt", 1.0 / 60.0), 1.0 / 60.0)
            dt = max(0.0, min(dt, 0.25))
            viewport_input_mode = str(
                current_payload.get("viewportInputMode") or ""
            ).strip().lower()
            is_touch = (viewport_input_mode == "touch")

            mg = cam.GetMg()

            if is_touch:
                # ── Touch mode: orbit around pivot ──────────────────
                if self._orbit_pivot is None:
                    self._init_orbit_state(cam)

                pivot = c4d.Vector(self._orbit_pivot)
                pos = c4d.Vector(mg.off)
                rel = pos - pivot

                yaw_angle = yaw * look_speed * dt
                pitch_angle = pitch * look_speed * dt

                # Yaw gain compensation for steep pitch (matches Blender)
                if abs(yaw_angle) > 1e-9:
                    rel_n = rel.GetNormalized()
                    horiz = (rel_n.x * rel_n.x + rel_n.z * rel_n.z) ** 0.5
                    yaw_gain = 1.0 / max(0.6, min(1.0, horiz))
                    yaw_angle *= yaw_gain

                # Orbit: rotate offset vector around pivot
                if abs(yaw_angle) > 1e-6:
                    yaw_rot = c4d.utils.RotAxisToMatrix(
                        c4d.Vector(0, 1, 0), yaw_angle
                    )
                    rel = yaw_rot * rel

                if abs(pitch_angle) > 1e-6:
                    # Derive pitch axis from post-yaw look direction
                    rel_n = rel.GetNormalized()
                    right_axis = (c4d.Vector(0, 1, 0) % rel_n).GetNormalized()
                    if right_axis.GetLengthSquared() < 1e-6:
                        right_axis = c4d.Vector(1, 0, 0)
                    pitch_rot = c4d.utils.RotAxisToMatrix(
                        right_axis, pitch_angle
                    )
                    rel = pitch_rot * rel

                # Build look-at axes from camera-to-pivot direction.
                # v3 = direction from pivot to camera; camera looks along -v3.
                rel_dir = rel.GetNormalized()
                up_ref = c4d.Vector(0, 1, 0)
                v1 = (up_ref % rel_dir).GetNormalized()
                if v1.GetLengthSquared() < 1e-6:
                    v1 = (c4d.Vector(0, 0, 1) % rel_dir).GetNormalized()
                v2 = (rel_dir % v1).GetNormalized()

                nav_scale = move_speed * dt
                distance = max(self._orbit_min_distance, rel.GetLength())

                # FOV-aware pan gain (matches Blender's projection-based scaling)
                try:
                    fov_h = float(cam[c4d.CAMERAOBJECT_FOV] or 0)
                except Exception:
                    fov_h = 0.0
                if fov_h > 0.01:
                    p00 = 1.0 / _tan(fov_h / 2.0)
                else:
                    p00 = 2.0  # typical for default 36mm camera
                pan_distance = max(distance, self._orbit_pan_distance_floor)
                pan_gain = (2.0 * pan_distance / p00) if p00 > 1e-6 else (2.0 * pan_distance)
                pivot = (
                    pivot
                    + (-v1 * move_x * nav_scale * pan_gain)
                    + (v2 * move_z * nav_scale * pan_gain)
                )

                # Exponential dolly
                rel_len = rel.GetLength()
                if rel_len < 1e-6:
                    rel = rel_dir * max(
                        self._orbit_min_distance, self._orbit_distance
                    )
                    rel_len = rel.GetLength()
                if abs(move_y) > 1e-9:
                    dolly_boost = 1.0
                    if rel_len < self._orbit_dolly_distance_floor:
                        dolly_boost = min(
                            4.0,
                            self._orbit_dolly_distance_floor / max(rel_len, 1e-6),
                        )
                    zoom_factor = _exp(
                        move_y * nav_scale * self._orbit_dolly_gain * dolly_boost
                    )
                    target_dist = max(self._orbit_min_distance, rel_len * zoom_factor)
                    rel = rel_dir * target_dist

                # Write back camera with fresh look-at matrix
                new_mg = c4d.Matrix()
                new_mg.v1 = v1
                new_mg.v2 = v2
                new_mg.v3 = rel_dir
                new_mg.off = pivot + rel
                cam.SetMg(new_mg)

                self._orbit_pivot = pivot
                self._orbit_distance = rel.GetLength()

            else:
                # ── Joystick / default: FPS-style translation ───────
                forward = (-mg.v3).GetNormalized()
                right = mg.v1.GetNormalized()
                up = mg.v2.GetNormalized()
                delta = (right * move_x) + (up * move_y) + (forward * move_z)
                translate = delta * (move_speed * dt)
                mg.off = mg.off + translate
                cam.SetMg(mg)

                rot = cam.GetAbsRot()
                rot.y += yaw * look_speed * dt
                rot.x += pitch * look_speed * dt
                cam.SetAbsRot(rot)

                # Drag orbit pivot along so switching to touch doesn't snap
                if self._orbit_pivot is not None:
                    self._orbit_pivot = self._orbit_pivot + translate

            self._request_redraw()
            return ActionResult(True, "Applied cam_fps")

        if self._coalesce_camera_controls:
            self._submit_coalesced_action("cam_fps", payload, _apply_from_payload)
        else:
            self.action_queue.submit(lambda: _apply_from_payload(dict(payload or {})))
        return ActionResult(True, "Queued cam_fps")

    def _handle_cam_pose(self, payload: Dict[str, Any]) -> ActionResult:
        def _apply_from_payload(current_payload: Dict[str, Any]) -> ActionResult:
            try:
                import c4d  # type: ignore
            except Exception:
                return ActionResult(False, "c4d module unavailable")

            doc = self._active_doc()
            cam = self._find_camera(doc)
            if not cam:
                return ActionResult(False, "No camera found")

            view_matrix = current_payload.get("viewMatrix")
            if not isinstance(view_matrix, dict):
                return ActionResult(False, "cam_pose missing viewMatrix")

            vm = self._matrix_from_simd_dict(view_matrix)
            if vm is None:
                return ActionResult(False, "cam_pose viewMatrix malformed")

            cam.SetMg(~vm)
            self._reset_orbit_state()
            self._request_redraw()
            return ActionResult(True, "Applied cam_pose")

        if self._coalesce_camera_controls:
            self._submit_coalesced_action("cam_pose", payload, _apply_from_payload)
        else:
            self.action_queue.submit(lambda: _apply_from_payload(dict(payload or {})))
        return ActionResult(True, "Queued cam_pose")

    def _handle_timeline(self, payload: Dict[str, Any]) -> ActionResult:
        action = str(payload.get("action", "")).strip().lower()

        def _apply() -> ActionResult:
            try:
                import c4d  # type: ignore
            except Exception:
                return ActionResult(False, "c4d module unavailable")

            doc = self._active_doc()
            if doc is None:
                return ActionResult(False, "No active document")

            fps = self._doc_fps(doc)
            changed = False

            if action == "set_frame":
                frame = self._safe_int(payload.get("frame"), doc.GetTime().GetFrame(fps))
                self._set_document_frame(doc, frame, fps)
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
            elif action == "seek":
                frame = self._safe_int(payload.get("frame"), doc.GetTime().GetFrame(fps))
                self._set_document_frame(doc, frame, fps)
                changed = True
            elif action in ("play_back", "play_backward"):
                changed = self._set_timeline_playback(doc, True, forward=False)
                self._timeline_playing = True
            elif action in ("play", "play_forward", "resume"):
                changed = self._set_timeline_playback(doc, True)
                self._timeline_playing = True
            elif action in ("pause", "stop"):
                changed = self._set_timeline_playback(doc, False)
                self._timeline_playing = False

            if changed:
                self._request_redraw()

            self._emit_timeline_state_for_doc(doc)
            return ActionResult(True, "Applied timeline {0}".format(action or "noop"))

        self.action_queue.submit(_apply)
        return ActionResult(True, "Queued timeline")

    def _handle_viewport_mode(self, payload: Dict[str, Any]) -> ActionResult:
        def _apply() -> ActionResult:
            try:
                import c4d  # type: ignore
            except Exception:
                return ActionResult(False, "c4d module unavailable")

            doc = self._active_doc()
            if doc is None:
                return ActionResult(False, "No active document")

            bd = doc.GetActiveBaseDraw()
            if bd is None:
                return ActionResult(False, "No active base draw")

            mode = str(payload.get("mode", "")).lower()
            if mode == "viewport":
                bd[c4d.BASEDRAW_DATA_SDISPLAYACTIVE] = c4d.BASEDRAW_SDISPLAY_GOURAUD
            elif mode in ("wireframe", "lines"):
                bd[c4d.BASEDRAW_DATA_SDISPLAYACTIVE] = c4d.BASEDRAW_SDISPLAY_NOSHADING
            self._request_redraw()
            return ActionResult(True, "Applied viewport_mode")

        self.action_queue.submit(_apply)
        return ActionResult(True, "Queued viewport_mode")

    def _handle_config(self, payload: Dict[str, Any]) -> ActionResult:
        return ActionResult(True, "Accepted config")

    def _handle_focal_length(self, payload: Dict[str, Any]) -> ActionResult:
        mm = self._safe_float(
            payload.get("mm", payload.get("focal_length", payload.get("focalLength", 35.0))),
            35.0,
        )
        mm = max(1.0, min(mm, 1000.0))
        self._current_focal_mm = mm

        def _apply() -> ActionResult:
            try:
                import c4d  # type: ignore
            except Exception:
                return ActionResult(False, "c4d module unavailable")

            doc = self._active_doc()
            cam = self._find_camera(doc)
            if not cam:
                return ActionResult(False, "No camera found")

            aperture = self._safe_float(cam[c4d.CAMERAOBJECT_APERTURE], 36.0)
            fov = 2.0 * atan((aperture * 0.5) / mm)
            try:
                cam[c4d.CAMERAOBJECT_FOV] = fov
            except Exception:
                pass
            self._request_redraw()

            self._emit_state(
                "focal_length",
                {
                    "mm": mm,
                    "focal_length": mm,
                    "ts": time.time(),
                },
            )
            return ActionResult(True, "Applied focal_length")

        self.action_queue.submit(_apply)
        return ActionResult(True, "Queued focal_length")

    def _handle_camera_record(self, payload: Dict[str, Any]) -> ActionResult:
        action = str(payload.get("action", "")).strip().lower()
        if action == "start":
            self._timeline_recording = True
        elif action in ("stop", "pause"):
            self._timeline_recording = False

        def _apply() -> ActionResult:
            doc = self._active_doc()
            if doc is not None:
                self._emit_timeline_state_for_doc(doc)
            else:
                self._emit_state(
                    "timeline_state",
                    {
                        "recording": self._timeline_recording,
                        "playing": self._timeline_playing,
                        "focal_length": self._current_focal_mm,
                        "ts": time.time(),
                    },
                )
            return ActionResult(True, "Applied camera_record")

        self.action_queue.submit(_apply)
        return ActionResult(True, "Queued camera_record")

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
        seq = payload.get("seq")
        client_send_epoch_ns = self._safe_int(payload.get("clientSendEpochNs"), 0)
        now_ns = time.time_ns()

        def _apply() -> ActionResult:
            self._emit_state(
                "clock_sync_pong",
                {
                    "seq": seq,
                    "clientSendEpochNs": client_send_epoch_ns,
                    "blenderRecvEpochNs": now_ns,
                    "blenderSendEpochNs": time.time_ns(),
                    "ts": time.time(),
                },
            )
            return ActionResult(True, "Applied clock_sync_ping")

        self.action_queue.submit(_apply)
        return ActionResult(True, "Queued clock_sync_ping")
