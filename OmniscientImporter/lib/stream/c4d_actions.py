"""C4D action hooks for applying remote control messages."""

from __future__ import annotations

import threading
import time
from math import atan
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

    def _handle_cam_motion(self, payload: Dict[str, Any]) -> ActionResult:
        def _apply() -> ActionResult:
            try:
                import c4d  # type: ignore
            except Exception:
                return ActionResult(False, "c4d module unavailable")

            doc = self._active_doc()
            cam = self._find_camera(doc)
            if not cam:
                return ActionResult(False, "No camera found")

            view_matrix = payload.get("viewMatrix")
            if isinstance(view_matrix, dict):
                vm = self._matrix_from_simd_dict(view_matrix)
                if vm is not None:
                    try:
                        cam.SetMg(~vm)
                    except Exception:
                        pass

            dx, dy, dz = self._parse_vector3(payload.get("deltaTranslation"))
            scale = self._safe_float(payload.get("scale", 1.0), 1.0)
            if any((dx, dy, dz)):
                mg = cam.GetMg()
                mg.off += c4d.Vector(dx * scale, dy * scale, dz * scale)
                cam.SetMg(mg)

            c4d.EventAdd()
            return ActionResult(True, "Applied cam_motion")

        self.action_queue.submit(_apply)
        return ActionResult(True, "Queued cam_motion")

    def _handle_cam_fps(self, payload: Dict[str, Any]) -> ActionResult:
        def _apply() -> ActionResult:
            try:
                import c4d  # type: ignore
            except Exception:
                return ActionResult(False, "c4d module unavailable")

            doc = self._active_doc()
            cam = self._find_camera(doc)
            if not cam:
                return ActionResult(False, "No camera found")

            move_x, move_y, move_z = self._parse_vector3(payload.get("move"))
            look = payload.get("look") if isinstance(payload.get("look"), (list, tuple)) else [0.0, 0.0]
            yaw = self._safe_float(look[0] if len(look) > 0 else 0.0)
            pitch = self._safe_float(look[1] if len(look) > 1 else 0.0)
            move_speed = self._safe_float(payload.get("moveSpeed", 1.0), 1.0)
            look_speed = self._safe_float(payload.get("lookSpeed", 1.0), 1.0)
            dt = self._safe_float(payload.get("dt", 1.0 / 60.0), 1.0 / 60.0)
            dt = max(0.0, min(dt, 0.25))

            mg = cam.GetMg()
            forward = -mg.v3.GetNormalized()
            right = mg.v1.GetNormalized()
            up = mg.v2.GetNormalized()
            delta = (right * move_x) + (up * move_y) + (forward * move_z)
            mg.off += delta * (move_speed * dt)
            cam.SetMg(mg)

            rot = cam.GetAbsRot()
            rot.y += yaw * look_speed * dt
            rot.x += pitch * look_speed * dt
            cam.SetAbsRot(rot)

            c4d.EventAdd()
            return ActionResult(True, "Applied cam_fps")

        self.action_queue.submit(_apply)
        return ActionResult(True, "Queued cam_fps")

    def _handle_cam_pose(self, payload: Dict[str, Any]) -> ActionResult:
        def _apply() -> ActionResult:
            try:
                import c4d  # type: ignore
            except Exception:
                return ActionResult(False, "c4d module unavailable")

            doc = self._active_doc()
            cam = self._find_camera(doc)
            if not cam:
                return ActionResult(False, "No camera found")

            view_matrix = payload.get("viewMatrix")
            if not isinstance(view_matrix, dict):
                return ActionResult(False, "cam_pose missing viewMatrix")

            vm = self._matrix_from_simd_dict(view_matrix)
            if vm is None:
                return ActionResult(False, "cam_pose viewMatrix malformed")

            cam.SetMg(~vm)
            c4d.EventAdd()
            return ActionResult(True, "Applied cam_pose")

        self.action_queue.submit(_apply)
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

            fps = max(1, int(doc.GetFps()))
            changed = False

            if action == "set_frame":
                frame = self._safe_int(payload.get("frame"), 0)
                doc.SetTime(c4d.BaseTime(frame, fps))
                changed = True
            elif action == "step":
                direction = self._safe_int(payload.get("direction"), 1)
                direction = -1 if direction < 0 else 1
                current_frame = doc.GetTime().GetFrame(fps)
                doc.SetTime(c4d.BaseTime(current_frame + direction, fps))
                changed = True
            elif action in ("play", "play_forward", "resume"):
                self._timeline_playing = True
            elif action in ("pause", "stop"):
                self._timeline_playing = False

            if changed:
                c4d.EventAdd()

            self._emit_state(
                "timeline_state",
                {
                    "frame": doc.GetTime().GetFrame(fps),
                    "fps": fps,
                    "playing": self._timeline_playing,
                    "recording": self._timeline_recording,
                    "ts": time.time(),
                },
            )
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
            c4d.EventAdd()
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
            c4d.EventAdd()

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
        return ActionResult(True, "playerReady acknowledged")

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
