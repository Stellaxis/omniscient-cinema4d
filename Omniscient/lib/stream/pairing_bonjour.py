"""Diagnostic-only Bonjour advertisement, owned by the C4D pairing lifecycle.

Native registrars share the OS responder (dns_sd on macOS, dnsapi.dll on Windows,
libavahi on Linux); no socket competes for UDP 5353. All native calls and cleanup
run on one dedicated worker thread, never on Cinema 4D's UI thread.
"""

from __future__ import annotations

import atexit
import ctypes as C
import hashlib
import logging
import select
import socket
import sys
import threading
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlparse


logger = logging.getLogger(__name__)
SERVICE_TYPE = "_omni-pair._tcp"
DOMAIN = "local."


class Unavailable(RuntimeError):
    pass


def session_digest(session_id: str) -> str:
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:16]


def service_record(session_id: str, port: int) -> Tuple[str, int, Tuple[str, ...]]:
    if not session_id or not 0 < int(port) < 65536:
        raise ValueError("Invalid pairing advertisement")
    sid = session_digest(session_id)
    return ("Omniscient C4D {0}".format(sid), int(port), ("v=1", "sid={0}".format(sid), "app=c4d"))


def txt_wire(records) -> bytes:
    values = [record.encode("utf-8") for record in records]
    return b"".join(bytes([len(value)]) + value for value in values)


def _library(name: str, loader=C.CDLL):
    try:
        return loader(name)
    except OSError as exc:
        raise Unavailable(str(exc)) from exc


def _api(lib, name: str, result, *args):
    function = getattr(lib, name)
    function.restype = result
    function.argtypes = list(args)
    return function


class MacRegistration:
    backend = "dns_sd"

    def __init__(self, record):
        self.lib = _library("/usr/lib/libSystem.B.dylib")
        self.ref = C.c_void_p()
        self.error = 0
        self.ready = False
        callback_type = C.CFUNCTYPE(
            None, C.c_void_p, C.c_uint32, C.c_int32,
            C.c_char_p, C.c_char_p, C.c_char_p, C.c_void_p,
        )
        self.callback = callback_type(self._reply)
        self.free = _api(self.lib, "DNSServiceRefDeallocate", None, C.c_void_p)
        self.process = _api(self.lib, "DNSServiceProcessResult", C.c_int32, C.c_void_p)
        self.sock = _api(self.lib, "DNSServiceRefSockFD", C.c_int, C.c_void_p)
        register = _api(
            self.lib, "DNSServiceRegister", C.c_int32,
            C.POINTER(C.c_void_p), C.c_uint32, C.c_uint32, C.c_char_p,
            C.c_char_p, C.c_char_p, C.c_char_p, C.c_uint16,
            C.c_uint16, C.c_void_p, callback_type, C.c_void_p,
        )
        name, port, txt = record
        wire = txt_wire(txt)
        error = register(
            C.byref(self.ref), 0, 0, name.encode("utf-8"), SERVICE_TYPE.encode("utf-8"),
            DOMAIN.encode("utf-8"), None, socket.htons(port), len(wire), wire,
            self.callback, None,
        )
        if error:
            self.close()
            raise OSError(error, "DNSServiceRegister failed")

    def _reply(self, _ref, _flags, error, _name, _type, _domain, _context):
        self.error = error
        self.ready = not error

    def poll(self) -> bool:
        if select.select([self.sock(self.ref)], [], [], 0)[0]:
            error = self.process(self.ref)
            if error:
                raise OSError(error, "DNSServiceProcessResult failed")
        if self.error:
            raise OSError(self.error, "Bonjour registration failed")
        return self.ready

    def close(self) -> None:
        if self.ref:
            self.free(self.ref)
            self.ref = C.c_void_p()


class WindowsRegistration:
    backend = "dnsapi"

    def __init__(self, record):
        self.lib = _library("dnsapi.dll", C.WinDLL)
        pointer = C.c_void_p
        callback_type = C.WINFUNCTYPE(None, C.c_uint32, pointer, pointer)

        class Request(C.Structure):
            _fields_ = [
                ("version", C.c_uint32), ("interface", C.c_uint32),
                ("instance", pointer), ("callback", callback_type),
                ("context", pointer), ("credentials", pointer), ("unicast", C.c_int),
            ]

        self.done = threading.Event()
        self.error = 0
        self.instance = None
        self.pending = False
        self.free = _api(self.lib, "DnsServiceFreeInstance", None, pointer)
        self.register = _api(self.lib, "DnsServiceRegister", C.c_uint32, C.POINTER(Request), pointer)
        self.deregister = _api(self.lib, "DnsServiceDeRegister", C.c_uint32, C.POINTER(Request), pointer)
        construct = _api(
            self.lib, "DnsServiceConstructInstance", pointer,
            C.c_wchar_p, C.c_wchar_p, pointer, pointer, C.c_uint16,
            C.c_uint16, C.c_uint16, C.c_uint32,
            C.POINTER(C.c_wchar_p), C.POINTER(C.c_wchar_p),
        )
        name, port, txt = record
        pairs = [value.split("=", 1) for value in txt]
        keys = (C.c_wchar_p * len(pairs))(*(key for key, _ in pairs))
        values = (C.c_wchar_p * len(pairs))(*(value for _, value in pairs))
        self.instance = construct(
            "{0}.{1}.{2}".format(name, SERVICE_TYPE, DOMAIN),
            socket.gethostname().split(".")[0] + ".local.",
            None, None, port, 0, 0, len(pairs), keys, values,
        )
        if not self.instance:
            raise OSError("DnsServiceConstructInstance failed")
        self.callback = callback_type(self._reply)
        self.request = Request(1, 0, self.instance, self.callback, None, None, 0)
        error = self.register(C.byref(self.request), None)
        if error != 9506:  # DNS_REQUEST_PENDING
            self.free(self.instance)
            self.instance = None
            raise OSError(error, "DnsServiceRegister failed")
        self.pending = True

    def _reply(self, status, _context, instance):
        if instance:
            self.free(instance)
        self.error = status
        self.done.set()

    def poll(self) -> bool:
        if self.done.is_set() and self.error:
            raise OSError(self.error, "DNS service registration failed")
        return self.done.is_set()

    def close(self) -> None:
        if not self.instance:
            return
        if self.pending:
            self.done.wait(timeout=2.0)
            if not self.error:
                self.done.clear()
                error = self.deregister(C.byref(self.request), None)
                if error == 9506:
                    self.done.wait(timeout=2.0)
        self.free(self.instance)
        self.instance = None


def _default_registrar(record):
    if sys.platform == "darwin":
        return MacRegistration(record)
    if sys.platform.startswith("win"):
        return WindowsRegistration(record)
    raise Unavailable("Bonjour registrar unavailable on platform: {0}".format(sys.platform))


class BonjourAdvertiser:
    """Lifecycle-managed background advertiser for `_omni-pair._tcp.local.`."""

    def __init__(self, registrar_factory=_default_registrar):
        self._registrar_factory = registrar_factory
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._active_key: Optional[Tuple[str, int]] = None
        self._status: Dict[str, Any] = {
            "active": False,
            "ready": False,
            "backend": "",
            "error": "",
            "session_digest": "",
            "port": 0,
        }

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._status)

    def start(self, session_id: str, signaling_url: str) -> bool:
        port = 0
        try:
            parsed = urlparse(str(signaling_url or "").strip())
            if parsed.port:
                port = int(parsed.port)
        except Exception:
            port = 0
        if not session_id or not 0 < port < 65536:
            return False

        key = (str(session_id), int(port))
        with self._lock:
            if self._active_key == key and self._thread is not None and self._thread.is_alive():
                return True
        self.stop()
        with self._lock:
            self._stop_event.clear()
            self._active_key = key
            self._status = {
                "active": True,
                "ready": False,
                "backend": "",
                "error": "",
                "session_digest": session_digest(session_id),
                "port": port,
            }
            self._thread = threading.Thread(
                target=self._run,
                args=(session_id, port),
                name="omniscient-c4d-bonjour",
                daemon=True,
            )
            self._thread.start()
        return True

    def stop(self) -> None:
        with self._lock:
            thread = self._thread
            self._stop_event.set()
            self._active_key = None
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.5)
        with self._lock:
            self._thread = None
            self._status["active"] = False
            self._status["ready"] = False

    def _run(self, session_id: str, port: int) -> None:
        reg = None
        try:
            record = service_record(session_id, port)
            reg = self._registrar_factory(record)
            with self._lock:
                self._status["backend"] = str(getattr(reg, "backend", ""))
            while not self._stop_event.is_set():
                ready = bool(reg.poll())
                with self._lock:
                    self._status["ready"] = ready
                self._stop_event.wait(0.1)
        except Unavailable as exc:
            with self._lock:
                self._status["active"] = False
                self._status["error"] = str(exc)
            logger.debug("Bonjour advertisement unavailable: %s", exc)
        except Exception as exc:
            with self._lock:
                self._status["active"] = False
                self._status["error"] = str(exc)
            logger.warning("Bonjour advertisement failed: %s", exc)
        finally:
            if reg is not None:
                try:
                    reg.close()
                except Exception:
                    pass
            with self._lock:
                self._status["active"] = False
                self._status["ready"] = False


_GLOBAL_ADVERTISER = BonjourAdvertiser()
atexit.register(_GLOBAL_ADVERTISER.stop)


def get_bonjour_advertiser() -> BonjourAdvertiser:
    return _GLOBAL_ADVERTISER
