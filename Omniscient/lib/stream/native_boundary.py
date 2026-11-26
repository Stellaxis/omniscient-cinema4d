"""Optional native C4D boundary loader for viewport capture."""

from __future__ import annotations

import ctypes
import hashlib
import logging
import math
import os
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional


def capture_experiment_config():
    """Validate bench switches before binding or scheduling host work."""
    post = os.environ.get("OMNISCIENT_C4D_POST_DRAW_PUBLISH", "1") == "1"
    raw = os.environ.get("OMNISCIENT_C4D_DEFERRED_READ_MS")
    delta = None
    if raw is not None:
        try:
            delta = float(raw)
        except ValueError:
            raise ValueError("OMNISCIENT_C4D_DEFERRED_READ_MS must be 0..20") from None
        if not math.isfinite(delta) or not 0 <= delta <= 20:
            raise ValueError("OMNISCIENT_C4D_DEFERRED_READ_MS must be 0..20")
        if post:
            raise ValueError("C4D post-draw and deferred-read flags are mutually exclusive")
    double = os.environ.get("OMNISCIENT_C4D_DEFERRED_DOUBLE_READ") == "1"
    if double and delta != 0:
        raise ValueError("C4D deferred double read requires deferred delta=0")
    return post, delta, double


logger = logging.getLogger(__name__)

_TRUE_STRINGS = {"1", "true", "yes", "on"}

NATIVE_ABI_VERSION = 1
NATIVE_CAPTURE_FLAG_FINAL_BGRA = 0x04
NATIVE_CAPTURE_OK = 0
NATIVE_CAPTURE_FAILED = -1
NATIVE_CAPTURE_NO_DOCUMENT = -2
NATIVE_CAPTURE_NO_BASEDRAW = -3
NATIVE_CAPTURE_ALLOC_FAILED = -4
NATIVE_CAPTURE_ENOSYS = -38
NATIVE_CAPTURE_NOT_READY = -11
NATIVE_CAPTURE_DRAW_REQUIRED = -103
NATIVE_CAPTURE_INVALID_ARGS = -22
NATIVE_CAPTURE_NO_IMAGE_REF = -101
NATIVE_CAPTURE_BLACK_FRAME = -102
NATIVE_BOUNDARY_COMMAND_PLUGIN_ID = 1063036
NATIVE_LIFECYCLE_INIT_SYS = 0x01
NATIVE_LIFECYCLE_PLUGIN_START = 0x02
NATIVE_LIFECYCLE_COMMAND_REGISTERED = 0x04
NATIVE_LIFECYCLE_READY_FLAG = 0x08
NATIVE_LIFECYCLE_MAINTHREAD_NODRAW = 0x10
NATIVE_LIFECYCLE_ACTIVE_DOCUMENT = 0x20
NATIVE_LIFECYCLE_ACTIVE_BASEDRAW = 0x40
NATIVE_PERF_CACHE_COPY_ATTEMPTS = 0
NATIVE_PERF_CACHE_COPY_HITS = 1
NATIVE_PERF_CACHE_COPY_MISSES = 2
NATIVE_PERF_CACHE_COPY_BYTES = 3
NATIVE_PERF_CACHE_COPY_NS_TOTAL = 4
NATIVE_PERF_CACHE_PRESENCE_CHECKS = 5
NATIVE_PERF_CACHE_PRESENCE_HITS = 6
NATIVE_PERF_CACHE_PUBLISH_UPDATES = 7
NATIVE_PERF_CACHE_PUBLISH_BYTES = 8
NATIVE_PERF_CACHE_MUTEX_LOCK_ACQUIRES = 9
NATIVE_PERF_CACHE_MUTEX_WAIT_NS_TOTAL = 10
NATIVE_PERF_CACHE_MUTEX_HOLD_NS_TOTAL = 11

_NATIVE_PERF_COUNTER_IDS: Dict[str, int] = {
    "cache_copy_attempts": NATIVE_PERF_CACHE_COPY_ATTEMPTS,
    "cache_copy_hits": NATIVE_PERF_CACHE_COPY_HITS,
    "cache_copy_misses": NATIVE_PERF_CACHE_COPY_MISSES,
    "cache_copy_bytes": NATIVE_PERF_CACHE_COPY_BYTES,
    "cache_copy_ns_total": NATIVE_PERF_CACHE_COPY_NS_TOTAL,
    "cache_presence_checks": NATIVE_PERF_CACHE_PRESENCE_CHECKS,
    "cache_presence_hits": NATIVE_PERF_CACHE_PRESENCE_HITS,
    "cache_publish_updates": NATIVE_PERF_CACHE_PUBLISH_UPDATES,
    "cache_publish_bytes": NATIVE_PERF_CACHE_PUBLISH_BYTES,
    "cache_mutex_lock_acquires": NATIVE_PERF_CACHE_MUTEX_LOCK_ACQUIRES,
    "cache_mutex_wait_ns_total": NATIVE_PERF_CACHE_MUTEX_WAIT_NS_TOTAL,
    "cache_mutex_hold_ns_total": NATIVE_PERF_CACHE_MUTEX_HOLD_NS_TOTAL,
}


def _env_true(name: str, default: str = "0") -> bool:
    return str(os.environ.get(name, default)).strip().lower() in _TRUE_STRINGS


def _file_md5(path: str) -> str:
    normalized = str(path or "").strip()
    if not normalized:
        return "unknown"
    try:
        digest = hashlib.md5()  # nosec B324 - non-cryptographic fingerprint for diagnostics only.
        with open(normalized, "rb") as handle:
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
        return digest.hexdigest()
    except Exception:
        return "unknown"


class _DlInfo(ctypes.Structure):
    _fields_ = [
        ("dli_fname", ctypes.c_char_p),
        ("dli_fbase", ctypes.c_void_p),
        ("dli_sname", ctypes.c_char_p),
        ("dli_saddr", ctypes.c_void_p),
    ]


def _symbol_image_path(function: Any) -> Optional[str]:
    """Resolve ownership without calling the exported function or C4D's SDK."""
    try:
        address = ctypes.cast(function, ctypes.c_void_p)
        if not address.value:
            return None
        if sys.platform == "win32":
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            get_module = kernel.GetModuleHandleExW
            get_module.argtypes = [ctypes.c_uint32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
            get_module.restype = ctypes.c_int
            module = ctypes.c_void_p()
            # FROM_ADDRESS | UNCHANGED_REFCOUNT: query only, never load/unload.
            if not get_module(0x04 | 0x02, address, ctypes.byref(module)):
                return None
            get_name = kernel.GetModuleFileNameW
            get_name.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint32]
            get_name.restype = ctypes.c_uint32
            name = ctypes.create_unicode_buffer(32768)
            count = get_name(module, name, len(name))
            return os.path.realpath(name.value) if 0 < count < len(name) else None
        resolve = ctypes.CDLL(None).dladdr
        resolve.argtypes = [ctypes.c_void_p, ctypes.POINTER(_DlInfo)]
        resolve.restype = ctypes.c_int
        info = _DlInfo()
        if resolve(address, ctypes.byref(info)) and info.dli_fname:
            return os.path.realpath(os.fsdecode(info.dli_fname))
    except Exception:
        pass
    return None


def _loaded_bridge_image_paths() -> List[str]:
    """Inventory C4D-loaded native bridges using dyld (macOS) or Win32 module lookup."""
    if sys.platform == "win32":
        try:
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            get_module = kernel.GetModuleHandleW
            get_module.argtypes = [ctypes.c_wchar_p]
            get_module.restype = ctypes.c_void_p
            module = get_module("omniscient_c4d_bridge.xdl64")
            if not module:
                return []
            get_name = kernel.GetModuleFileNameW
            get_name.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint32]
            get_name.restype = ctypes.c_uint32
            name = ctypes.create_unicode_buffer(32768)
            count = get_name(module, name, len(name))
            return [os.path.realpath(name.value)] if 0 < count < len(name) else []
        except Exception:
            return []
    if sys.platform != "darwin":
        return []
    process = ctypes.CDLL(None)
    count = process._dyld_image_count
    count.argtypes = []
    count.restype = ctypes.c_uint32
    get_name = process._dyld_get_image_name
    get_name.argtypes = [ctypes.c_uint32]
    get_name.restype = ctypes.c_char_p
    paths = set()
    for index in range(count()):
        name = get_name(index)
        if not name:
            continue
        path = os.fsdecode(name)
        if os.path.basename(path).lower() == "omniscient_c4d_bridge.xlib":
            paths.add(os.path.realpath(path))
    return sorted(paths)


@dataclass
class NativeBoundarySnapshot:
    enabled: bool
    loaded_path: str
    available: bool
    last_error: Optional[str]
    last_capture_rc: Optional[int]
    plugin_registered: Optional[bool] = None
    plugin_registered_any_type: Optional[bool] = None
    c4d_version: Optional[int] = None
    native_api_version: Optional[int] = None
    startup_write_path: str = ""
    prefs_plugins_dir: str = ""
    bridge_in_prefs_plugins: Optional[bool] = None
    bound_from_process_image: bool = False
    bound_from_loaded_module: bool = False
    loaded_bridge_images: Optional[List[str]] = None
    lifecycle_state: Optional[int] = None
    lifecycle_flags: Optional[List[str]] = None
    perf_counters: Optional[Dict[str, int]] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "enabled": bool(self.enabled),
            "loaded_path": str(self.loaded_path or ""),
            "available": bool(self.available),
            "last_error": self.last_error,
            "last_capture_rc": self.last_capture_rc,
            "plugin_registered": self.plugin_registered,
            "plugin_registered_any_type": self.plugin_registered_any_type,
            "c4d_version": self.c4d_version,
            "native_api_version": self.native_api_version,
            "startup_write_path": str(self.startup_write_path or ""),
            "prefs_plugins_dir": str(self.prefs_plugins_dir or ""),
            "bridge_in_prefs_plugins": self.bridge_in_prefs_plugins,
            "bound_from_process_image": bool(self.bound_from_process_image),
            "bound_from_loaded_module": bool(self.bound_from_loaded_module),
            "loaded_bridge_images": list(self.loaded_bridge_images or []),
            "lifecycle_state": self.lifecycle_state,
            "lifecycle_flags": list(self.lifecycle_flags or []),
            "perf_counters": dict(self.perf_counters or {}),
        }


class NativeCaptureBoundary:
    """Loads a native capture library with a small C ABI surface."""

    def __init__(
        self,
        *,
        enabled: Optional[bool] = None,
        library_path: Optional[str] = None,
        cdll_loader: Optional[Callable[[str], Any]] = None,
    ):
        self._lock = threading.RLock()
        self._requested_path = str(
            library_path
            if library_path is not None
            else os.environ.get("OMNISCIENT_C4D_NATIVE_BRIDGE_LIB", "")
        ).strip()
        if enabled is None:
            raw_enabled = os.environ.get("OMNISCIENT_C4D_NATIVE_CAPTURE")
            # Native capture is enabled by default. Bind the C4D-loaded module
            # via RTLD_NOLOAD and verify export ownership before native calls.
            self._enabled = str(raw_enabled).strip().lower() not in ("0", "false", "no", "off") if raw_enabled is not None else True
        else:
            self._enabled = bool(enabled)
        self._cdll_loader = cdll_loader or ctypes.CDLL
        self._library: Optional[Any] = None
        self._abi_fn: Optional[Any] = None
        self._ready_fn: Optional[Any] = None
        self._capture_fn: Optional[Any] = None
        self._offscreen_fn: Optional[Any] = None
        self._lifecycle_fn: Optional[Any] = None
        self._api_version_fn: Optional[Any] = None
        self._perf_counter_fn: Optional[Any] = None
        self._reset_perf_counters_fn: Optional[Any] = None
        self._suspend_capture_fn: Optional[Any] = None
        self._set_capture_enabled_fn: Optional[Any] = None
        self._set_pose_telemetry_fn = self._snapshot_pose_fn = self._capture_pose_fn = None
        post, self._deferred_read_ms, _ = capture_experiment_config()
        self._post_draw_enabled = post or self._deferred_read_ms is not None
        self._arm_post_draw_fn = None
        self._arm_capture_due_fn = None
        self._capture_diagnostics_fn = None
        self.last_capture_source = "unknown"
        self.last_capture_render_epoch_ns = 0
        self._capture_presentation_fn = self._reset_capture_cache_fn = None
        self._supports_final_bgra_fn = None
        self.last_capture_acquisition = None
        self.last_capture_document_identity = 0
        self._pose_telemetry_enabled = False
        self.last_capture_pose = None
        self._loaded_path = ""
        self._last_error: Optional[str] = None
        self._last_capture_rc: Optional[int] = None
        self._last_lifecycle_state: Optional[int] = None
        self._capture_buffer: Optional[Any] = None
        self._capture_buffer_size = 0
        self._capture_view: Optional[memoryview] = None
        self._plugin_registered: Optional[bool] = None
        self._plugin_registered_any_type: Optional[bool] = None
        self._c4d_version: Optional[int] = None
        self._native_api_version: Optional[int] = None
        self._startup_write_path = ""
        self._prefs_plugins_dir = ""
        self._bridge_in_prefs_plugins: Optional[bool] = None
        self._bound_from_process_image = False
        self._bound_from_loaded_module = False
        self._loaded_bridge_images: List[str] = []
        self._allow_direct_plugin_ctypes_load = _env_true("OMNISCIENT_C4D_NATIVE_ALLOW_DIRECT_PLUGIN_LOAD", "0")
        refresh_interval_raw = os.environ.get("OMNISCIENT_C4D_NATIVE_REGISTRATION_REFRESH_S", "0")
        try:
            refresh_interval = float(refresh_interval_raw)
        except (TypeError, ValueError):
            refresh_interval = 0.0
        self._registration_refresh_interval_s = max(0.0, refresh_interval)
        self._rebind_on_registration_refresh = _env_true(
            "OMNISCIENT_C4D_NATIVE_REBIND_ON_REFRESH",
            "0",
        )
        self._last_registration_refresh_ts = 0.0

        if self._enabled:
            self._load_library()

    def _bridge_exists_on_disk(self) -> bool:
        try:
            import c4d  # type: ignore  # noqa: F401
        except Exception:
            return False
        for path in self._candidate_paths():
            if os.path.exists(path):
                return True
        return False

    def bridge_exists_on_disk(self) -> bool:
        return self._bridge_exists_on_disk()

    def is_enabled(self) -> bool:
        return bool(self._enabled)

    def supports_final_bgra(self) -> bool:
        fn = self._supports_final_bgra_fn
        if not callable(fn):
            return False
        try:
            return int(fn()) == 1
        except Exception:
            return False

    def is_available(self) -> bool:
        with self._lock:
            if not self._enabled or self._capture_fn is None:
                return False
            return True

    def loaded_path(self) -> str:
        with self._lock:
            return str(self._loaded_path)

    def last_error(self) -> Optional[str]:
        with self._lock:
            return self._last_error

    def last_capture_rc(self) -> Optional[int]:
        with self._lock:
            return self._last_capture_rc

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            snap = NativeBoundarySnapshot(
                enabled=self._enabled,
                loaded_path=self._loaded_path,
                available=self.is_available(),
                last_error=self._last_error,
                last_capture_rc=self._last_capture_rc,
                plugin_registered=self._plugin_registered,
                plugin_registered_any_type=self._plugin_registered_any_type,
                c4d_version=self._c4d_version,
                native_api_version=self._native_api_version,
                startup_write_path=self._startup_write_path,
                prefs_plugins_dir=self._prefs_plugins_dir,
                bridge_in_prefs_plugins=self._bridge_in_prefs_plugins,
                bound_from_process_image=self._bound_from_process_image,
                bound_from_loaded_module=self._bound_from_loaded_module,
                loaded_bridge_images=self._loaded_bridge_images,
                lifecycle_state=self._last_lifecycle_state,
                lifecycle_flags=self._decode_lifecycle_state(self._last_lifecycle_state),
                perf_counters=self._read_perf_counters_locked(),
            )
            return snap.to_dict()

    def reset_perf_counters(self) -> bool:
        with self._lock:
            fn = self._reset_perf_counters_fn
            if not callable(fn):
                return False
            try:
                rc = int(fn())
            except Exception:
                return False
            return rc == NATIVE_CAPTURE_OK

    def suspend_capture_for_ms(self, duration_ms: int) -> bool:
        with self._lock:
            fn = self._suspend_capture_fn
            if not callable(fn):
                return False
            try:
                rc = int(fn(max(0, int(duration_ms))))
            except Exception:
                return False
            return rc == NATIVE_CAPTURE_OK

    def set_capture_enabled(self, enabled: bool) -> bool:
        with self._lock:
            fn = self._set_capture_enabled_fn
            if not callable(fn):
                return False
            try:
                return int(fn(int(bool(enabled)))) == NATIVE_CAPTURE_OK
            except Exception:
                return False

    def reset_capture_cache(self) -> bool:
        with self._lock:
            self.last_capture_acquisition = self.last_capture_pose = None
            fn = self._reset_capture_cache_fn
            return bool(callable(fn) and int(fn()) == NATIVE_CAPTURE_OK)

    def capture_rgba(self, width: int, height: int, flags: int = 0, *, capture_due_draw: bool = False) -> Optional[bytes]:
        with self._lock:
            if not self._enabled or self._capture_fn is None:
                return None
            self._refresh_plugin_registration_if_needed()
            lifecycle_state = self._read_lifecycle_state()

            # The accepted handoff must reach native admission even if readiness
            # changed: it returns DRAW_REQUIRED before touching the old path.
            if self._ready_fn is not None and not capture_due_draw:
                try:
                    ready = int(self._ready_fn())
                    if ready == 0:
                        self._last_capture_rc = NATIVE_CAPTURE_NOT_READY
                        strict_ready = _env_true("OMNISCIENT_C4D_NATIVE_STRICT_READY", "0")
                        if self._is_c4d_plugin_module(self._loaded_path):
                            strict_ready = strict_ready or (self._plugin_registered is not True)
                            registration_note = ""
                            if self._plugin_registered_any_type and self._plugin_registered is False:
                                registration_note = (
                                    "; plugin id is present but not as command type "
                                    "(possible plugin id collision)"
                                )
                            elif self._plugin_registered is False:
                                registration_note = (
                                    "; plugin command is not registered in C4D "
                                    "(install .xlib in a C4D plugin search path)"
                                )
                            lifecycle_note = ""
                            decoded = self._decode_lifecycle_state(lifecycle_state)
                            if lifecycle_state is not None:
                                lifecycle_note = "; lifecycle=0x{0:02x} ({1})".format(
                                    int(lifecycle_state),
                                    ",".join(decoded) if decoded else "none",
                                )
                            self._last_error = (
                                "native boundary reported not ready "
                                "({0} on C4D plugin modules{1}{2})".format(
                                    "capture blocked for safety" if strict_ready else "continuing with capture attempt",
                                    registration_note,
                                    lifecycle_note,
                                )
                            )
                        else:
                            self._last_error = "native boundary reported not ready"
                        if strict_ready:
                            return None
                except Exception as exc:
                    self._last_error = "native ready probe failed: {0}".format(exc)

            w = max(1, int(width))
            h = max(1, int(height))
            stride = w * 4
            payload_size = stride * h
            buffer = self._ensure_capture_buffer(payload_size)
            if buffer is None:
                self._last_capture_rc = None
                self._last_error = "native capture buffer allocation failed"
                return None

            try:
                self.last_capture_acquisition = None
                if self._capture_presentation_fn is not None:
                    matrices, identity = (ctypes.c_double * 32)(), (ctypes.c_uint64 * 5)()
                    projection, acquisition = (ctypes.c_double * 18)(), (ctypes.c_uint64 * 4)()
                    rc = int(self._capture_presentation_fn(w, h, stride, buffer, payload_size, int(flags),
                                                         matrices, identity, projection, acquisition))
                    self.last_capture_document_identity = int(acquisition[3])
                    self.last_capture_pose = self._decode_pose(matrices, identity) if rc == NATIVE_CAPTURE_OK else None
                    self.last_capture_source = {1: "fresh", 2: "cached", 3: "cached_then_fresh", 4: "post_draw"}.get(acquisition[2], "unknown")
                    self.last_capture_render_epoch_ns = int(identity[3])
                    if rc == NATIVE_CAPTURE_OK and acquisition[0] and acquisition[1]:
                        self.last_capture_acquisition = {"id": int(acquisition[0]), "captureTimeNs": int(acquisition[1]),
                                                         "projectionMatrix": list(projection[:16]), "near": float(projection[16]), "far": float(projection[17])}
                elif self._pose_telemetry_enabled:
                    self.last_capture_pose = None
                    self.last_capture_source = "unknown"
                    self.last_capture_render_epoch_ns = 0
                    if self._capture_pose_fn is not None:
                        matrices, identity = (ctypes.c_double * 32)(), (ctypes.c_uint64 * 5)()
                        if self._capture_diagnostics_fn is not None:
                            diagnostic = (ctypes.c_uint64 * 2)()
                            rc = int(self._capture_diagnostics_fn(w, h, stride, buffer, payload_size, int(flags), matrices, identity, diagnostic))
                            if rc == NATIVE_CAPTURE_OK:
                                self.last_capture_source = {1: "fresh", 2: "cached", 3: "cached_then_fresh", 4: "post_draw"}.get(diagnostic[0], "unknown")
                                self.last_capture_render_epoch_ns = int(diagnostic[1])
                        else:
                            rc = int(self._capture_pose_fn(w, h, stride, buffer, payload_size, int(flags), matrices, identity))
                        if rc == NATIVE_CAPTURE_OK:
                            self.last_capture_pose = self._decode_pose(matrices, identity)
                    else:
                        rc = int(self._capture_fn(w, h, stride, buffer, payload_size, int(flags)))
                else:
                    rc = int(self._capture_fn(w, h, stride, buffer, payload_size, int(flags)))
            except Exception as exc:
                self._last_capture_rc = None
                self._last_error = "native capture call failed: {0}".format(exc)
                return None

            self._last_capture_rc = rc
            if rc != NATIVE_CAPTURE_OK:
                if rc == NATIVE_CAPTURE_FAILED:
                    self._last_error = "native capture failed"
                elif rc == NATIVE_CAPTURE_NO_DOCUMENT:
                    self._last_error = "native capture failed: no active document"
                elif rc == NATIVE_CAPTURE_NO_BASEDRAW:
                    self._last_error = "native capture failed: no active base draw"
                elif rc == NATIVE_CAPTURE_ALLOC_FAILED:
                    self._last_error = "native capture failed: allocation failure"
                elif rc == NATIVE_CAPTURE_INVALID_ARGS:
                    self._last_error = "native capture failed: invalid arguments"
                elif rc == NATIVE_CAPTURE_ENOSYS:
                    self._last_error = "native boundary capture is not implemented"
                elif rc == NATIVE_CAPTURE_NOT_READY:
                    self._last_error = "native boundary is not ready"
                elif rc == NATIVE_CAPTURE_NO_IMAGE_REF:
                    self._last_error = "native capture failed to acquire viewport image reference"
                elif rc == NATIVE_CAPTURE_BLACK_FRAME:
                    self._last_error = "native capture returned black frame"
                else:
                    self._last_error = "native capture failed with code {0}".format(rc)
                return None

            self._last_error = None
            if self._capture_view is None:
                return None
            # Return an immutable snapshot for this frame. Returning a shared
            # memoryview causes stale-frame detection and size checks to read
            # mutated data when the buffer is reused on the next capture.
            return bytes(self._capture_view[:payload_size])

    @staticmethod
    def _decode_pose(matrices, identity):
        if not all(identity[:4]):
            return None
        return {'cameraMatrix': list(matrices[:16]), 'viewMatrix': list(matrices[16:]),
                'identity': list(identity[:3]), 'renderEpochNs': int(identity[3]),
                'mode': 'camera' if identity[4] else 'viewport'}

    def set_pose_telemetry_enabled(self, enabled):
        with self._lock:
            self._pose_telemetry_enabled = bool(enabled)
            self.last_capture_pose = None
            if enabled and self._set_pose_telemetry_fn is None and self._library is not None:
                # Default-off startup does not even resolve the diagnostic ABI.
                # Reuse the existing symbol-owner verification when opting in.
                if not self._bind_symbols(self._library, expected_path=self._loaded_path):
                    return False
            if self._set_pose_telemetry_fn is None:
                return False
            return int(self._set_pose_telemetry_fn(int(bool(enabled)))) == NATIVE_CAPTURE_OK

    def snapshot_camera_pose(self):
        with self._lock:
            if not self._pose_telemetry_enabled or self._snapshot_pose_fn is None:
                return None
            matrices, identity = (ctypes.c_double * 32)(), (ctypes.c_uint64 * 5)()
            if int(self._snapshot_pose_fn(matrices, identity)) != NATIVE_CAPTURE_OK:
                return None
            return self._decode_pose(matrices, identity)

    def capture_offscreen_rgba(self, width: int, height: int, flags: int = 0) -> Optional[bytes]:
        """Offscreen BaseDraw capture — experimental arbitrary-resolution path."""
        with self._lock:
            if not self._enabled or self._offscreen_fn is None:
                return None
            w = max(1, int(width))
            h = max(1, int(height))
            stride = w * 4
            payload_size = stride * h
            buffer = self._ensure_capture_buffer(payload_size)
            if buffer is None:
                self._last_capture_rc = None
                self._last_error = "offscreen capture buffer allocation failed"
                return None
            diag = ctypes.c_int32(0)
            try:
                rc = int(self._offscreen_fn(w, h, stride, buffer, payload_size, int(flags), ctypes.byref(diag)))
            except Exception as exc:
                self._last_capture_rc = None
                self._last_error = "offscreen capture call failed: {0}".format(exc)
                return None
            self._last_capture_rc = rc
            diag_val = int(diag.value)
            if rc != NATIVE_CAPTURE_OK:
                self._last_error = "offscreen capture rc={0} diag=0x{1:02x}".format(rc, diag_val)
                return None
            self._last_error = None
            if not getattr(self, "_offscreen_ok_logged", False):
                logger.info(
                    "Offscreen capture ok: %dx%d diag=0x%02x",
                    w, h, diag_val,
                )
                self._offscreen_ok_logged = True
            if self._capture_view is None:
                return None
            return bytes(self._capture_view[:payload_size])

    def _ensure_capture_buffer(self, payload_size: int) -> Optional[Any]:
        size = max(1, int(payload_size))
        if self._capture_buffer is not None and self._capture_buffer_size >= size:
            return self._capture_buffer
        try:
            buffer = (ctypes.c_uint8 * size)()
        except Exception:
            self._capture_buffer = None
            self._capture_buffer_size = 0
            self._capture_view = None
            return None
        self._capture_buffer = buffer
        self._capture_buffer_size = size
        self._capture_view = memoryview(buffer).cast("B")
        return buffer

    def _load_library(self) -> None:
        candidates = self._candidate_paths()
        if not candidates:
            self._last_error = "native boundary enabled but no library path was provided"
            return

        if any(self._is_c4d_plugin_module(path) and os.path.exists(path) for path in candidates):
            if not self._check_single_loaded_bridge():
                return

        for path in candidates:
            if not os.path.exists(path):
                continue
            context = self._collect_c4d_host_context(path)
            self._plugin_registered = context.get("plugin_registered")
            self._plugin_registered_any_type = context.get("plugin_registered_any_type")
            self._c4d_version = context.get("c4d_version")
            self._startup_write_path = str(context.get("startup_write_path") or "")
            self._prefs_plugins_dir = str(context.get("prefs_plugins_dir") or "")
            self._bridge_in_prefs_plugins = context.get("bridge_in_prefs_plugins")
            logger.info(
                "Native boundary host context: plugin_registered=%s plugin_registered_any_type=%s c4d_version=%s startup_write_path=%s prefs_plugins_dir=%s bridge_in_prefs_plugins=%s",
                self._plugin_registered,
                self._plugin_registered_any_type,
                self._c4d_version,
                self._startup_write_path or "none",
                self._prefs_plugins_dir or "none",
                self._bridge_in_prefs_plugins,
            )
            if self._plugin_registered is False and self._prefs_plugins_dir:
                logger.warning(
                    "C4D command plugin %d is not registered. Install/copy the bridge module into a C4D plugin path such as: %s",
                    NATIVE_BOUNDARY_COMMAND_PLUGIN_ID,
                    self._prefs_plugins_dir,
                )
            if self._plugin_registered_any_type and self._plugin_registered is False:
                logger.warning(
                    "C4D plugin id %d exists but is not registered as command type; possible plugin id collision.",
                    NATIVE_BOUNDARY_COMMAND_PLUGIN_ID,
                )
            if path.endswith((".xlib", ".xdl64", ".xso64")):
                fingerprint = _file_md5(path)
                if self._plugin_registered:
                    if self._try_bind_symbols_from_loaded_module(path):
                        logger.info(
                            "Native boundary symbols resolved from loaded module handle (RTLD_NOLOAD): %s (md5=%s)",
                            path,
                            fingerprint,
                        )
                        return
                    if self._try_bind_symbols_from_process_image(path):
                        logger.info(
                            "Native boundary symbols resolved from verified C4D process image: %s (md5=%s)",
                            path,
                            fingerprint,
                        )
                        return
                    if not self._allow_direct_plugin_ctypes_load:
                        binding_error = self._last_error
                        self._last_error = (
                            "native plugin module is already loaded by C4D, but symbols could not be "
                            "bound from process image/RTLD_NOLOAD; refusing direct ctypes load to avoid "
                            "duplicate module state. Set OMNISCIENT_C4D_NATIVE_ALLOW_DIRECT_PLUGIN_LOAD=1 "
                            "to override."
                        )
                        if binding_error:
                            self._last_error += " Binding error: " + binding_error
                        continue
                if not self._has_host_version_guard():
                    self._last_error = (
                        "refusing to load C4D plugin module via ctypes without "
                        "OMNISCIENT_C4D_NATIVE_REQUIRED_C4D_VERSION"
                    )
                    continue
                if not self._host_version_allowed():
                    continue
                logger.warning(
                    "Loading C4D plugin module via ctypes: %s (md5=%s). "
                    "Ensure host/version compatibility explicitly.",
                    path,
                    fingerprint,
                )
            else:
                fingerprint = _file_md5(path)
                if not self._host_version_allowed():
                    continue
            try:
                library = self._cdll_loader(path)
            except OSError as exc:
                self._last_error = "failed to load native library {0}: {1}".format(path, exc)
                continue
            except Exception as exc:
                self._last_error = "unexpected loader error for {0}: {1}".format(path, exc)
                continue

            if not self._bind_symbols(
                library, expected_path=path if self._is_c4d_plugin_module(path) else ""
            ):
                continue
            self._library = library
            self._loaded_path = path
            self._bound_from_process_image = False
            self._bound_from_loaded_module = False
            self._last_error = None
            logger.info("Native capture boundary loaded: %s (md5=%s)", path, fingerprint)
            return

        if self._requested_path and not os.path.exists(self._requested_path):
            self._last_error = "native library not found: {0}".format(self._requested_path)
        elif self._last_error is None:
            self._last_error = "native library not found in known locations"

    def _check_single_loaded_bridge(self) -> bool:
        try:
            self._loaded_bridge_images = _loaded_bridge_image_paths()
        except Exception as exc:
            self._last_error = "cannot verify loaded native bridge images: {0}".format(exc)
            return False
        if len(self._loaded_bridge_images) > 1:
            self._last_error = (
                "multiple native bridge images loaded ({0}); disable repository/build/test "
                "plugin search paths and restart Cinema 4D with one installed Omniscient folder"
            ).format(len(self._loaded_bridge_images))
            logger.error("%s: %s", self._last_error, self._loaded_bridge_images)
            return False
        return True

    def _bind_symbols(self, library: Any, *, expected_path: str = "") -> bool:
        abi_fn = getattr(library, "OmniscientNative_GetAbiVersion", None)
        api_version_fn = getattr(library, "OmniscientNative_GetApiVersion", None)
        supports_final_bgra_fn = getattr(library, "OmniscientNative_SupportsFinalBgra", None)
        ready_fn = getattr(library, "OmniscientNative_IsReady", None)
        capture_fn = getattr(library, "OmniscientNative_CaptureViewportRGBA", None)
        lifecycle_fn = getattr(library, "OmniscientNative_GetLifecycleState", None)
        perf_counter_fn = getattr(library, "OmniscientNative_GetPerfCounter", None)
        reset_perf_counters_fn = getattr(library, "OmniscientNative_ResetPerfCounters", None)
        suspend_capture_fn = getattr(library, "OmniscientNative_SuspendCaptureForMs", None)
        set_capture_enabled_fn = getattr(library, "OmniscientNative_SetCaptureEnabled", None)
        offscreen_fn = getattr(library, "OmniscientNative_CaptureOffscreenRGBA", None)
        capture_presentation_fn = getattr(library, "OmniscientNative_CaptureViewportRGBAWithPresentation", None)
        reset_capture_cache_fn = getattr(library, "OmniscientNative_ResetCaptureCache", None)
        arm_post_draw_fn = (getattr(library, "OmniscientNative_ArmPostDrawPublish", None)
                            if self._post_draw_enabled else None)
        arm_capture_due_fn = (getattr(library, "OmniscientNative_ArmCaptureDueDraw", None)
                              if self._post_draw_enabled else None)
        set_pose_fn = snapshot_pose_fn = capture_pose_fn = capture_diagnostics_fn = None
        if self._pose_telemetry_enabled:
            set_pose_fn = getattr(library, "OmniscientNative_SetPoseTelemetryEnabled", None)
            snapshot_pose_fn = getattr(library, "OmniscientNative_SnapshotCameraPose", None)
            capture_pose_fn = getattr(library, "OmniscientNative_CaptureViewportRGBAWithPose", None)
            capture_diagnostics_fn = getattr(library, "OmniscientNative_CaptureViewportRGBAWithDiagnostics", None)

        if not callable(abi_fn) or not callable(ready_fn) or not callable(capture_fn):
            self._last_error = "native boundary is missing required symbols"
            return False

        # CDLL(None) can resolve an old bridge, and even a specific handle can
        # inherit optional exports from another image. Verify every function
        # before the first native call, including the ABI/version getters.
        if expected_path:
            expected_owner = os.path.normcase(os.path.realpath(expected_path))
            for name, function in (
                ("GetAbiVersion", abi_fn), ("GetApiVersion", api_version_fn),
                ("SupportsFinalBgra", supports_final_bgra_fn),
                ("IsReady", ready_fn), ("CaptureViewportRGBA", capture_fn),
                ("GetLifecycleState", lifecycle_fn), ("GetPerfCounter", perf_counter_fn),
                ("ResetPerfCounters", reset_perf_counters_fn),
                ("SuspendCaptureForMs", suspend_capture_fn),
                ("SetCaptureEnabled", set_capture_enabled_fn),
                ("CaptureOffscreenRGBA", offscreen_fn),
                ("CaptureViewportRGBAWithPresentation", capture_presentation_fn),
                ("ResetCaptureCache", reset_capture_cache_fn),
                ("ArmPostDrawPublish", arm_post_draw_fn),
                ("ArmCaptureDueDraw", arm_capture_due_fn),
                ("SetPoseTelemetryEnabled", set_pose_fn),
                ("SnapshotCameraPose", snapshot_pose_fn),
                ("CaptureViewportRGBAWithPose", capture_pose_fn),
                ("CaptureViewportRGBAWithDiagnostics", capture_diagnostics_fn),
            ):
                if not callable(function):
                    continue
                owner = _symbol_image_path(function)
                if not owner or os.path.normcase(owner) != expected_owner:
                    self._last_error = (
                        "native symbol image mismatch for OmniscientNative_{0}: expected {1}, got {2}"
                    ).format(name, expected_path, owner or "unverifiable image")
                    return False

        try:
            abi_fn.argtypes = []
            abi_fn.restype = ctypes.c_int32
            if callable(api_version_fn):
                api_version_fn.argtypes = []
                api_version_fn.restype = ctypes.c_int32
            if callable(supports_final_bgra_fn):
                supports_final_bgra_fn.argtypes = []
                supports_final_bgra_fn.restype = ctypes.c_int32
            ready_fn.argtypes = []
            ready_fn.restype = ctypes.c_int32
            if callable(lifecycle_fn):
                lifecycle_fn.argtypes = []
                lifecycle_fn.restype = ctypes.c_int32
            capture_fn.argtypes = [
                ctypes.c_int32,
                ctypes.c_int32,
                ctypes.c_int32,
                ctypes.POINTER(ctypes.c_uint8),
                ctypes.c_int32,
                ctypes.c_uint32,
            ]
            capture_fn.restype = ctypes.c_int32
            if callable(arm_capture_due_fn):
                arm_capture_due_fn.argtypes = [ctypes.c_int32]
                arm_capture_due_fn.restype = ctypes.c_int32
            if callable(arm_post_draw_fn):
                arm_post_draw_fn.argtypes = []
                arm_post_draw_fn.restype = ctypes.c_int32
            if callable(set_pose_fn):
                set_pose_fn.argtypes = [ctypes.c_int32]
                set_pose_fn.restype = ctypes.c_int32
            if callable(snapshot_pose_fn):
                snapshot_pose_fn.argtypes = [ctypes.POINTER(ctypes.c_double), ctypes.POINTER(ctypes.c_uint64)]
                snapshot_pose_fn.restype = ctypes.c_int32
            if callable(capture_pose_fn):
                capture_pose_fn.argtypes = capture_fn.argtypes + [ctypes.POINTER(ctypes.c_double), ctypes.POINTER(ctypes.c_uint64)]
                capture_pose_fn.restype = ctypes.c_int32
            if callable(capture_presentation_fn):
                capture_presentation_fn.argtypes = capture_fn.argtypes + [ctypes.POINTER(ctypes.c_double), ctypes.POINTER(ctypes.c_uint64), ctypes.POINTER(ctypes.c_double), ctypes.POINTER(ctypes.c_uint64)]
                capture_presentation_fn.restype = ctypes.c_int32
            if callable(reset_capture_cache_fn):
                reset_capture_cache_fn.argtypes = []
                reset_capture_cache_fn.restype = ctypes.c_int32
            if callable(capture_diagnostics_fn):
                capture_diagnostics_fn.argtypes = capture_fn.argtypes + [ctypes.POINTER(ctypes.c_double), ctypes.POINTER(ctypes.c_uint64), ctypes.POINTER(ctypes.c_uint64)]
                capture_diagnostics_fn.restype = ctypes.c_int32
            if callable(perf_counter_fn):
                perf_counter_fn.argtypes = [ctypes.c_int32, ctypes.POINTER(ctypes.c_uint64)]
                perf_counter_fn.restype = ctypes.c_int32
            if callable(reset_perf_counters_fn):
                reset_perf_counters_fn.argtypes = []
                reset_perf_counters_fn.restype = ctypes.c_int32
            if callable(suspend_capture_fn):
                suspend_capture_fn.argtypes = [ctypes.c_int32]
                suspend_capture_fn.restype = ctypes.c_int32
            if callable(set_capture_enabled_fn):
                set_capture_enabled_fn.argtypes = [ctypes.c_int32]
                set_capture_enabled_fn.restype = ctypes.c_int32
            if callable(offscreen_fn):
                offscreen_fn.argtypes = [
                    ctypes.c_int32,
                    ctypes.c_int32,
                    ctypes.c_int32,
                    ctypes.POINTER(ctypes.c_uint8),
                    ctypes.c_int32,
                    ctypes.c_uint32,
                    ctypes.POINTER(ctypes.c_int32),
                ]
                offscreen_fn.restype = ctypes.c_int32
        except Exception as exc:
            self._last_error = "failed to bind native boundary symbols: {0}".format(exc)
            return False

        try:
            abi = int(abi_fn())
        except Exception as exc:
            self._last_error = "failed to read native ABI version: {0}".format(exc)
            return False
        if abi != NATIVE_ABI_VERSION:
            self._last_error = "native ABI mismatch: expected {0}, got {1}".format(NATIVE_ABI_VERSION, abi)
            return False
        native_api_version: Optional[int] = None
        if callable(api_version_fn):
            try:
                native_api_version = int(api_version_fn())
            except Exception:
                self._last_error = "failed to read native API version"
                return False
        self._native_api_version = native_api_version
        if not self._host_api_compatible(native_api_version):
            return False

        self._abi_fn = abi_fn
        self._api_version_fn = api_version_fn if callable(api_version_fn) else None
        self._supports_final_bgra_fn = supports_final_bgra_fn if callable(supports_final_bgra_fn) else None
        self._ready_fn = ready_fn
        self._capture_fn = capture_fn
        self._arm_capture_due_fn = arm_capture_due_fn if callable(arm_capture_due_fn) else None
        self._arm_post_draw_fn = arm_post_draw_fn if callable(arm_post_draw_fn) else None
        self._capture_diagnostics_fn = capture_diagnostics_fn if callable(capture_diagnostics_fn) else None
        if all(callable(fn) for fn in (set_pose_fn, snapshot_pose_fn, capture_pose_fn)):
            self._set_pose_telemetry_fn, self._snapshot_pose_fn, self._capture_pose_fn = set_pose_fn, snapshot_pose_fn, capture_pose_fn
        else:
            self._set_pose_telemetry_fn = self._snapshot_pose_fn = self._capture_pose_fn = None
        self._capture_presentation_fn = capture_presentation_fn if callable(capture_presentation_fn) else None
        self._reset_capture_cache_fn = reset_capture_cache_fn if callable(reset_capture_cache_fn) else None
        self._lifecycle_fn = lifecycle_fn if callable(lifecycle_fn) else None
        self._perf_counter_fn = perf_counter_fn if callable(perf_counter_fn) else None
        self._reset_perf_counters_fn = (
            reset_perf_counters_fn if callable(reset_perf_counters_fn) else None
        )
        self._suspend_capture_fn = (
            suspend_capture_fn if callable(suspend_capture_fn) else None
        )
        self._offscreen_fn = offscreen_fn if callable(offscreen_fn) else None
        self._set_capture_enabled_fn = set_capture_enabled_fn if callable(set_capture_enabled_fn) else None
        return True

    def arm_capture_due_draw(self) -> bool:
        if not self._post_draw_enabled:
            return False
        with self._lock:
            if not self._enabled or not callable(self._arm_capture_due_fn):
                return False
            try:
                return int(self._arm_capture_due_fn(1)) == NATIVE_CAPTURE_OK
            except Exception:
                return False

    def cancel_capture_due_draw(self) -> None:
        if self._post_draw_enabled:
            with self._lock:
                if callable(self._arm_capture_due_fn):
                    self._arm_capture_due_fn(0)

    def arm_post_draw_publish(self) -> bool:
        if not self._post_draw_enabled:
            return False
        with self._lock:
            if not self._enabled or not callable(self._arm_post_draw_fn):
                return False
            try:
                return int(self._arm_post_draw_fn()) == NATIVE_CAPTURE_OK
            except Exception:
                return False

    def _read_perf_counters_locked(self) -> Optional[Dict[str, int]]:
        fn = self._perf_counter_fn
        if not callable(fn):
            return None

        metrics: Dict[str, int] = {}
        for key, counter_id in _NATIVE_PERF_COUNTER_IDS.items():
            out = ctypes.c_uint64(0)
            try:
                rc = int(fn(int(counter_id), ctypes.byref(out)))
            except Exception:
                return None
            if rc != NATIVE_CAPTURE_OK:
                return None
            metrics[key] = int(out.value)
        if self._post_draw_enabled:
            names = ['attempts', 'hits', 'read_ns_total', 'capture_minus_render_ns_total',
                     'verify_equal', 'verify_mismatch', 'execute_skips',
                     'draws', 'fallback_after_draw', 'draw_ns_total', 'deferred_fallbacks']
            skips = ['none', 'unarmed', 'request', 'arm_expired', 'not_ready', 'render_flags',
                     'thread', 'view_drawing', 'draw_not_main', 'draw_changed', 'execute_changed',
                     'view_changed', 'draw_expired', 'read_failed', 'black', 'raced']
            extra = [('post_draw_' + name, 12 + index) for index, name in enumerate(names)]
            extra += [('post_draw_skip_' + name, 32 + index) for index, name in enumerate(skips)]
            extra += [('post_draw_age_bin_' + str(index), 100 + index) for index in range(65)]
            for name, counter_id in extra:
                out = ctypes.c_uint64(0)
                try:
                    if int(fn(counter_id, ctypes.byref(out))) == NATIVE_CAPTURE_OK:
                        metrics[name] = int(out.value)
                except Exception:
                    break
        # Additive read timers are available even when both experiments are OFF.
        names = [point + '_' + suffix for point in ('prior', 'post', 'double')
                 for suffix in ('reads', 'get_ns_total', 'conversion_ns_total')]
        names += ['read_complete_epoch_ns', 'publish_epoch_ns', 'render_epoch_ns',
                  'post_render_to_publish_ns_total', 'prior_render_to_publish_ns_total']
        names += [point + '_' + suffix for point in ('prior', 'post', 'double')
                  for suffix in ('get_ns_last', 'conversion_ns_last')]
        names += ['prior_render_to_publish_ns_last', 'post_render_to_publish_ns_last']
        for index, name in enumerate(names):
            out = ctypes.c_uint64(0)
            try:
                if int(fn(50 + index, ctypes.byref(out))) == NATIVE_CAPTURE_OK:
                    metrics['read_' + name] = int(out.value)
            except Exception:
                break
        return metrics

    def _host_api_compatible(self, native_api_version: Optional[int]) -> bool:
        if native_api_version is None:
            return True
        try:
            import c4d  # type: ignore
        except Exception:
            return True
        host_getter = getattr(c4d, "GetC4DVersion", None)
        if not callable(host_getter):
            return True
        try:
            host_version = int(host_getter())
        except Exception:
            return True
        if host_version < int(native_api_version):
            self._last_error = (
                "native plugin API mismatch: bridge was built for C4D API {0}, "
                "but host is {1}. Rebuild with a matching SDK or run a newer C4D build."
            ).format(native_api_version, host_version)
            return False
        return True

    def _host_version_allowed(self) -> bool:
        required_raw = str(os.environ.get("OMNISCIENT_C4D_NATIVE_REQUIRED_C4D_VERSION", "")).strip()
        if not required_raw:
            return True
        try:
            required = int(required_raw)
        except (TypeError, ValueError):
            self._last_error = (
                "invalid OMNISCIENT_C4D_NATIVE_REQUIRED_C4D_VERSION={0}".format(required_raw)
            )
            return False
        try:
            import c4d  # type: ignore
        except Exception:
            self._last_error = (
                "native host version guard is enabled but c4d module is unavailable"
            )
            return False
        host_getter = getattr(c4d, "GetC4DVersion", None)
        if not callable(host_getter):
            self._last_error = "native host version guard is enabled but GetC4DVersion is unavailable"
            return False
        try:
            host_version = int(host_getter())
        except Exception:
            self._last_error = "native host version guard failed to read current C4D version"
            return False
        # Treat required host version as a minimum compatibility floor so
        # patch/minor host updates (e.g. 2026102) remain valid for 2026100.
        if host_version < required:
            self._last_error = (
                "native host version mismatch: expected >= {0}, got {1}".format(required, host_version)
            )
            return False
        return True

    @staticmethod
    def _is_c4d_plugin_module(path: str) -> bool:
        return str(path).endswith((".xlib", ".xdl64", ".xso64"))

    @staticmethod
    def _has_host_version_guard() -> bool:
        return bool(str(os.environ.get("OMNISCIENT_C4D_NATIVE_REQUIRED_C4D_VERSION", "")).strip())

    def _candidate_paths(self) -> List[str]:
        if self._requested_path:
            return [self._requested_path]

        paths: List[str] = []

        plugin_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
        native_dir = os.path.join(plugin_root, "native")
        installed_dir = os.path.join(plugin_root, "native_plugin", "omniscient_c4d_bridge")
        for candidate in (
            os.path.join(installed_dir, "omniscient_c4d_bridge.xlib"),
            os.path.join(installed_dir, "omniscient_c4d_bridge.xdl64"),
            os.path.join(installed_dir, "omniscient_c4d_bridge.xso64"),
            os.path.join(native_dir, "libomniscient_c4d_bridge.dylib"),
            os.path.join(native_dir, "omniscient_c4d_bridge.dylib"),
            os.path.join(native_dir, "libomniscient_c4d_bridge.so"),
            os.path.join(native_dir, "omniscient_c4d_bridge.so"),
            os.path.join(native_dir, "omniscient_c4d_bridge.dll"),
            os.path.join(native_dir, "omniscient_c4d_bridge.xlib"),
            os.path.join(native_dir, "omniscient_c4d_bridge.xdl64"),
            os.path.join(native_dir, "omniscient_c4d_bridge.xso64"),
        ):
            if candidate not in paths:
                paths.append(candidate)

        # Probe the C4D preferences plugins directory.  C4D loads the .xlib
        # from this location, and RTLD_NOLOAD matches by the real path that
        # dlopen() originally used.  Without the exact installed path the
        # RTLD_NOLOAD lookup will fail even though the binary is identical.
        prefs_plugins_dir = self._detect_prefs_plugins_dir()
        if prefs_plugins_dir:
            bridge_subdir = os.path.join(prefs_plugins_dir, "omniscient_c4d_bridge")
            for candidate in (
                os.path.join(bridge_subdir, "omniscient_c4d_bridge.xlib"),
                os.path.join(bridge_subdir, "omniscient_c4d_bridge.xdl64"),
                os.path.join(bridge_subdir, "omniscient_c4d_bridge.xso64"),
            ):
                if candidate not in paths:
                    paths.append(candidate)

        return paths

    @staticmethod
    def _detect_prefs_plugins_dir() -> str:
        """Return the C4D preferences plugins directory, or empty string."""
        try:
            import c4d  # type: ignore
        except Exception:
            return ""
        storage_api = getattr(c4d, "storage", None)
        if storage_api is None:
            return ""
        get_startup_write_path = getattr(storage_api, "GeGetStartupWritePath", None)
        if not callable(get_startup_write_path):
            return ""
        try:
            startup_write_path = str(get_startup_write_path() or "").strip()
        except Exception:
            return ""
        if not startup_write_path:
            return ""
        return os.path.join(startup_write_path, "plugins")

    @staticmethod
    def _query_plugin_registration() -> Optional[bool]:
        try:
            import c4d  # type: ignore
        except Exception:
            return None
        plugins_api = getattr(c4d, "plugins", None)
        if plugins_api is None:
            return None
        find_plugin = getattr(plugins_api, "FindPlugin", None)
        plugin_type = getattr(c4d, "PLUGINTYPE_COMMAND", None)
        if not callable(find_plugin) or plugin_type is None:
            return None
        try:
            return find_plugin(int(NATIVE_BOUNDARY_COMMAND_PLUGIN_ID), int(plugin_type)) is not None
        except Exception:
            return None

    @staticmethod
    def _query_plugin_registration_any_type() -> Optional[bool]:
        try:
            import c4d  # type: ignore
        except Exception:
            return None
        plugins_api = getattr(c4d, "plugins", None)
        if plugins_api is None:
            return None
        find_plugin = getattr(plugins_api, "FindPlugin", None)
        plugin_type_any = getattr(c4d, "PLUGINTYPE_ANY", None)
        if not callable(find_plugin) or plugin_type_any is None:
            return None
        try:
            return find_plugin(int(NATIVE_BOUNDARY_COMMAND_PLUGIN_ID), int(plugin_type_any)) is not None
        except Exception:
            return None

    @staticmethod
    def _collect_c4d_host_context(bridge_path: str) -> Dict[str, Any]:
        context: Dict[str, Any] = {
            "plugin_registered": None,
            "plugin_registered_any_type": None,
            "c4d_version": None,
            "startup_write_path": "",
            "prefs_plugins_dir": "",
            "bridge_in_prefs_plugins": None,
        }
        try:
            import c4d  # type: ignore
        except Exception:
            return context

        get_version = getattr(c4d, "GetC4DVersion", None)
        if callable(get_version):
            try:
                context["c4d_version"] = int(get_version())
            except Exception:
                context["c4d_version"] = None

        storage_api = getattr(c4d, "storage", None)
        startup_write_path = ""
        if storage_api is not None:
            get_startup_write_path = getattr(storage_api, "GeGetStartupWritePath", None)
            if callable(get_startup_write_path):
                try:
                    startup_write_path = str(get_startup_write_path() or "").strip()
                except Exception:
                    startup_write_path = ""
        context["startup_write_path"] = startup_write_path
        if startup_write_path:
            prefs_plugins_dir = os.path.join(startup_write_path, "plugins")
            context["prefs_plugins_dir"] = prefs_plugins_dir
            bridge_name = os.path.basename(str(bridge_path or "").strip())
            if bridge_name:
                direct_path = os.path.join(prefs_plugins_dir, bridge_name)
                nested_path = os.path.join(prefs_plugins_dir, "omniscient_c4d_bridge", bridge_name)
                any_subdir_hit = False
                try:
                    if os.path.isdir(prefs_plugins_dir):
                        for entry in os.listdir(prefs_plugins_dir):
                            candidate = os.path.join(prefs_plugins_dir, entry, bridge_name)
                            if os.path.exists(candidate):
                                any_subdir_hit = True
                                break
                except Exception:
                    any_subdir_hit = False
                context["bridge_in_prefs_plugins"] = (
                    os.path.exists(direct_path) or os.path.exists(nested_path) or any_subdir_hit
                )

        plugins_api = getattr(c4d, "plugins", None)
        if plugins_api is None:
            return context
        find_plugin = getattr(plugins_api, "FindPlugin", None)
        plugin_type = getattr(c4d, "PLUGINTYPE_COMMAND", None)
        if not callable(find_plugin) or plugin_type is None:
            return context
        try:
            context["plugin_registered"] = (
                find_plugin(int(NATIVE_BOUNDARY_COMMAND_PLUGIN_ID), int(plugin_type)) is not None
            )
        except Exception:
            context["plugin_registered"] = None
        plugin_type_any = getattr(c4d, "PLUGINTYPE_ANY", None)
        if plugin_type_any is not None:
            try:
                context["plugin_registered_any_type"] = (
                    find_plugin(int(NATIVE_BOUNDARY_COMMAND_PLUGIN_ID), int(plugin_type_any)) is not None
                )
            except Exception:
                context["plugin_registered_any_type"] = None
        return context

    def _refresh_plugin_registration_if_needed(self) -> None:
        if not self._is_c4d_plugin_module(self._loaded_path):
            return
        if self._registration_refresh_interval_s <= 0.0:
            return
        now = time.monotonic()
        if (now - self._last_registration_refresh_ts) < self._registration_refresh_interval_s:
            return
        self._last_registration_refresh_ts = now
        latest_cmd = self._query_plugin_registration()
        latest_any = self._query_plugin_registration_any_type()
        if latest_cmd is not None and latest_cmd != self._plugin_registered:
            logger.info(
                "Native boundary plugin registration changed: command=%s -> %s",
                self._plugin_registered,
                latest_cmd,
            )
            self._plugin_registered = latest_cmd
        if latest_any is not None and latest_any != self._plugin_registered_any_type:
            logger.info(
                "Native boundary plugin registration changed: any_type=%s -> %s",
                self._plugin_registered_any_type,
                latest_any,
            )
            self._plugin_registered_any_type = latest_any
        if (
            self._rebind_on_registration_refresh
            and self._plugin_registered
            and not self._bound_from_process_image
            and not self._bound_from_loaded_module
        ):
            if not self._check_single_loaded_bridge():
                return
            if self._try_bind_symbols_from_loaded_module(self._loaded_path):
                return
            self._try_bind_symbols_from_process_image(self._loaded_path)

    def _try_bind_symbols_from_process_image(self, path: str) -> bool:
        try:
            process_library = ctypes.CDLL(None)
        except Exception:
            return False
        if not self._bind_symbols(process_library, expected_path=path):
            return False
        self._library = process_library
        self._loaded_path = path
        self._bound_from_process_image = True
        self._bound_from_loaded_module = False
        self._last_error = None
        logger.info("Native boundary symbols rebound from process image.")
        return True

    def _try_bind_symbols_from_loaded_module(self, path: str) -> bool:
        if sys.platform == "win32":
            try:
                kernel = ctypes.WinDLL("kernel32", use_last_error=True)
                get_module = kernel.GetModuleHandleW
                get_module.argtypes = [ctypes.c_wchar_p]
                get_module.restype = ctypes.c_void_p
                handle = get_module(path) or get_module(os.path.basename(path))
                if not handle:
                    return False
                loaded_library = ctypes.CDLL(path, handle=handle)
            except Exception:
                return False
            if not self._bind_symbols(loaded_library, expected_path=path):
                return False
            self._library = loaded_library
            self._loaded_path = path
            self._bound_from_process_image = False
            self._bound_from_loaded_module = True
            self._last_error = None
            logger.info("Native boundary symbols rebound from loaded Windows module handle.")
            return True
        rtld_noload = int(getattr(os, "RTLD_NOLOAD", 0))
        if rtld_noload == 0:
            return False
        mode = rtld_noload | int(getattr(os, "RTLD_NOW", 0)) | int(getattr(os, "RTLD_LOCAL", 0))
        try:
            loaded_library = ctypes.CDLL(path, mode=mode)
        except Exception:
            return False
        if not self._bind_symbols(loaded_library, expected_path=path):
            return False
        self._library = loaded_library
        self._loaded_path = path
        self._bound_from_process_image = False
        self._bound_from_loaded_module = True
        self._last_error = None
        logger.info("Native boundary symbols rebound from loaded module handle.")
        return True

    def _read_lifecycle_state(self) -> Optional[int]:
        if self._lifecycle_fn is None:
            return self._last_lifecycle_state
        try:
            self._last_lifecycle_state = int(self._lifecycle_fn())
        except Exception:
            return self._last_lifecycle_state
        return self._last_lifecycle_state

    @staticmethod
    def _decode_lifecycle_state(state: Optional[int]) -> List[str]:
        if state is None:
            return []
        value = int(state)
        flags: List[str] = []
        if value & NATIVE_LIFECYCLE_INIT_SYS:
            flags.append("init_sys")
        if value & NATIVE_LIFECYCLE_PLUGIN_START:
            flags.append("plugin_start")
        if value & NATIVE_LIFECYCLE_COMMAND_REGISTERED:
            flags.append("command_registered")
        if value & NATIVE_LIFECYCLE_READY_FLAG:
            flags.append("ready_flag")
        if value & NATIVE_LIFECYCLE_MAINTHREAD_NODRAW:
            flags.append("mainthread_nodraw")
        if value & NATIVE_LIFECYCLE_ACTIVE_DOCUMENT:
            flags.append("active_document")
        if value & NATIVE_LIFECYCLE_ACTIVE_BASEDRAW:
            flags.append("active_basedraw")
        return flags
