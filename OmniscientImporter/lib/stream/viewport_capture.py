"""Viewport capture + shared-memory producer for C4D helper streaming."""

from __future__ import annotations

import json
import logging
import math
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .helper_process import DEFAULT_SHM_PATH
from .shared_memory import SLOT_PAYLOAD_CAPACITY, SharedMemoryStats, SharedMemoryWriter


logger = logging.getLogger(__name__)

_IDENTITY_4X4_COL_MAJOR = [
    1.0, 0.0, 0.0, 0.0,
    0.0, 1.0, 0.0, 0.0,
    0.0, 0.0, 1.0, 0.0,
    0.0, 0.0, 0.0, 1.0,
]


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
        }


class ViewportCapture:
    """Capture C4D viewport frames and publish them to helper shared memory."""

    def __init__(self, shared_memory_path: str = DEFAULT_SHM_PATH):
        self._lock = threading.RLock()
        self._running = False
        self._frame_id = 0
        self._width = 1280
        self._height = 720
        self._target_fps = 30
        self._next_capture_deadline = 0.0
        self._last_error: Optional[str] = None
        self._stats = ViewportCaptureStats()
        self._shm_writer = SharedMemoryWriter(shared_memory_path)

    @property
    def stats(self) -> ViewportCaptureStats:
        return self._stats

    @property
    def shared_memory_stats(self) -> SharedMemoryStats:
        return self._shm_writer.stats

    def last_error(self) -> Optional[str]:
        return self._last_error

    def configure(self, width: int, height: int, target_fps: Optional[int] = None) -> None:
        with self._lock:
            clamped_w, clamped_h = self._resolve_dimensions(int(width), int(height))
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

    def start(self) -> bool:
        with self._lock:
            if self._running:
                return True
            if not self._shm_writer.open():
                self._record_error("Failed to open shared memory writer")
                return False
            self._running = True
            self._next_capture_deadline = 0.0
            self._last_error = None
            return True

    def stop(self) -> None:
        with self._lock:
            self._running = False
            self._next_capture_deadline = 0.0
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

            capture_started = time.perf_counter()
            frame = self._capture_frame()
            self._stats.last_capture_ms = (time.perf_counter() - capture_started) * 1000.0

            if frame is None:
                self._stats.frames_dropped += 1
                self._stats.capture_errors += 1
                return False
            self._stats.frames_captured += 1

            if frame.width != self._width or frame.height != self._height:
                self.configure(frame.width, frame.height, None)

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
            self._stats.last_frame_width = frame.width
            self._stats.last_frame_height = frame.height
            self._last_error = None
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
                "last_error": self._last_error,
                "capture": self._stats.to_dict(),
                "shared_memory": {
                    "frames_written": int(self._shm_writer.stats.frames_written),
                    "frames_dropped_busy": int(self._shm_writer.stats.frames_dropped_busy),
                    "frames_overwritten_ready": int(self._shm_writer.stats.frames_overwritten_ready),
                    "write_errors": int(self._shm_writer.stats.write_errors),
                },
            }

    def _capture_due(self, now_monotonic: float) -> bool:
        interval = 1.0 / max(1.0, float(self._target_fps))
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

    @staticmethod
    def _resolve_dimensions(width: int, height: int) -> Tuple[int, int]:
        w = max(2, int(width))
        h = max(2, int(height))

        # Reserve 1KB for metadata headroom and enforce RGBA-only payload fit.
        max_payload = max(4, SLOT_PAYLOAD_CAPACITY - 1024)
        max_pixels = max(1, max_payload // 4)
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

        try:
            doc = c4d.documents.GetActiveDocument()
        except Exception:
            doc = None
        if doc is None:
            self._record_error("No active Cinema 4D document")
            return None

        width, height = self._resolve_dimensions(self._width, self._height)
        rgba_top_down = self._capture_rgba_bitmap(c4d, doc, width, height)
        if rgba_top_down is None:
            self._record_error("Viewport render capture failed")
            return None
        if len(rgba_top_down) != (width * height * 4):
            self._record_error("Unexpected pixel payload size")
            return None

        rgba_bottom_up = self._flip_vertical_rgba(rgba_top_down, width, height)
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

        return ViewportFrame(
            frame_id=self._frame_id,
            width=width,
            height=height,
            rgba_bytes=rgba_bottom_up,
            depth_bytes=None,
            metadata=metadata,
            capture_time_ns=capture_time_ns,
        )

    def _capture_rgba_bitmap(self, c4d_module: Any, doc: Any, width: int, height: int) -> Optional[bytes]:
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
        rd_clone = self._clone_render_data(c4d_module, rd)
        self._set_render_resolution(c4d_module, rd_clone, width, height)

        render_data = self._extract_render_data(rd_clone)
        flags = (
            int(getattr(c4d_module, "RENDERFLAGS_EXTERNAL", 0))
            | int(getattr(c4d_module, "RENDERFLAGS_NODOCUMENTCLONE", 0))
            | int(getattr(c4d_module, "RENDERFLAGS_PREVIEWRENDER", 0))
        )

        render_fn = getattr(c4d_module.documents, "RenderDocument", None)
        if not callable(render_fn):
            return None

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
                return None
        if not self._render_result_ok(c4d_module, render_result):
            return None

        return self._bitmap_to_rgba(c4d_module, bitmap, width, height)

    @staticmethod
    def _clone_render_data(c4d_module: Any, render_data: Any) -> Any:
        clone_fn = getattr(render_data, "GetClone", None)
        if not callable(clone_fn):
            return render_data

        for args in ((), (getattr(c4d_module, "COPYFLAGS_0", 0),)):
            try:
                clone = clone_fn(*args)
                if clone is not None:
                    return clone
            except Exception:
                continue
        return render_data

    @staticmethod
    def _extract_render_data(render_data: Any) -> Any:
        for getter in ("GetData", "GetDataInstance"):
            fn = getattr(render_data, getter, None)
            if callable(fn):
                try:
                    result = fn()
                    if result is not None:
                        return result
                except Exception:
                    continue
        return render_data

    @staticmethod
    def _set_render_resolution(c4d_module: Any, render_data: Any, width: int, height: int) -> None:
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
        if key_engine is not None and engine_preview is not None:
            try:
                render_data[key_engine] = engine_preview
            except Exception:
                pass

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
            for args in (
                (0, 0, width * height, raw, 4, color_argb, pixel_count_flags),
                (0, 0, width, height, raw, color_argb, pixel_count_flags),
                (0, 0, width, height, raw, 4, color_argb, pixel_count_flags),
            ):
                try:
                    get_pixel_cnt(*args)
                    return ViewportCapture._argb_to_rgba(raw)
                except Exception:
                    continue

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
            return bytes(raw)

        if callable(get_pixel_cnt) and color_rgb is not None:
            raw_rgb = bytearray(width * height * 3)
            try:
                get_pixel_cnt(0, 0, width * height, raw_rgb, 3, color_rgb, pixel_count_flags)
            except Exception:
                return None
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
            return bytes(rgba)

        return None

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

        return {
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
