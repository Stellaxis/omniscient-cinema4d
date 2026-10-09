"""Unix domain socket control client for the helper process."""

from __future__ import annotations

import json
import socket
import struct
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from .models import StreamConfig


DEFAULT_SOCKET_PATH = "/tmp/omniscient_helper.sock"


@dataclass
class ControlResponse:
    msg_type: str
    success: bool
    error: Optional[str] = None
    status: Dict[str, Any] = field(default_factory=dict)
    raw: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "ControlResponse":
        return cls(
            msg_type=str(payload.get("type", "")),
            success=bool(payload.get("success", False)),
            error=payload.get("error"),
            status=payload.get("status") or {},
            raw=payload,
        )


class HelperControlClient:
    """Sends length-prefixed JSON commands to `omniscient-helper`."""

    def __init__(self, socket_path: str = DEFAULT_SOCKET_PATH, connect_timeout_s: float = 5.0):
        self.socket_path = socket_path
        self.connect_timeout_s = float(connect_timeout_s)
        self._socket: Optional[socket.socket] = None
        self._lock = threading.RLock()

    def is_connected(self) -> bool:
        return self._socket is not None

    def connect(self, timeout_s: Optional[float] = None) -> bool:
        timeout = self.connect_timeout_s if timeout_s is None else float(timeout_s)
        deadline = time.monotonic() + max(timeout, 0.0)
        last_error = None

        with self._lock:
            self.close()
            while time.monotonic() <= deadline:
                sock = None
                try:
                    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    sock.settimeout(0.25)
                    sock.connect(self.socket_path)
                    self._socket = sock
                    return True
                except OSError as exc:
                    if sock is not None:
                        sock.close()
                    last_error = exc
                    time.sleep(0.05)
            self._socket = None
            if last_error:
                return False
            return False

    def close(self) -> None:
        if self._socket is None:
            return
        try:
            self._socket.close()
        finally:
            self._socket = None

    def _send_message(self, payload: Dict[str, Any]) -> bool:
        if self._socket is None:
            return False

        body = json.dumps(payload).encode("utf-8")
        frame = struct.pack(">I", len(body)) + body

        try:
            self._socket.sendall(frame)
            return True
        except OSError:
            self.close()
            return False

    def _recv_exact(self, size: int) -> Optional[bytes]:
        if self._socket is None:
            return None
        data = b""
        while len(data) < size:
            chunk = self._socket.recv(size - len(data))
            if not chunk:
                return None
            data += chunk
        return data

    def _recv_response(self, timeout_s: float) -> Optional[ControlResponse]:
        if self._socket is None:
            return None

        self._socket.settimeout(max(timeout_s, 0.05))
        try:
            length_buf = self._recv_exact(4)
            if not length_buf:
                return None
            length = struct.unpack(">I", length_buf)[0]
            payload = self._recv_exact(length)
            if not payload:
                return None
            obj = json.loads(payload.decode("utf-8"))
            return ControlResponse.from_dict(obj)
        except (OSError, ValueError, struct.error):
            self.close()
            return None

    def send_command(
        self,
        msg_type: str,
        *,
        config: Optional[StreamConfig] = None,
        session_id: Optional[str] = None,
        signaling_url: Optional[str] = None,
        timeout_s: float = 5.0,
    ) -> Optional[ControlResponse]:
        with self._lock:
            if self._socket is None and not self.connect():
                return None

            payload: Dict[str, Any] = {"type": msg_type}
            if config is not None:
                payload["config"] = config.to_dict()
            if session_id:
                payload["session_id"] = session_id
            if signaling_url:
                payload["signaling_url"] = signaling_url

            if not self._send_message(payload):
                return None

            return self._recv_response(timeout_s=timeout_s)

    def start(
        self,
        config: StreamConfig,
        *,
        session_id: Optional[str] = None,
        signaling_url: Optional[str] = None,
        timeout_s: float = 20.0,
    ) -> Optional[ControlResponse]:
        return self.send_command(
            "start",
            config=config,
            session_id=session_id,
            signaling_url=signaling_url,
            timeout_s=timeout_s,
        )

    def configure(self, config: StreamConfig, timeout_s: float = 5.0) -> Optional[ControlResponse]:
        return self.send_command("configure", config=config, timeout_s=timeout_s)

    def stop(self, timeout_s: float = 5.0) -> Optional[ControlResponse]:
        return self.send_command("stop", timeout_s=timeout_s)

    def pause(self, timeout_s: float = 5.0) -> Optional[ControlResponse]:
        return self.send_command("pause", timeout_s=timeout_s)

    def resume(self, timeout_s: float = 5.0) -> Optional[ControlResponse]:
        return self.send_command("resume", timeout_s=timeout_s)

    def request_keyframe(self, timeout_s: float = 5.0) -> Optional[ControlResponse]:
        return self.send_command("keyframe", timeout_s=timeout_s)

    def ping(self, timeout_s: float = 2.0) -> bool:
        response = self.send_command("ping", timeout_s=timeout_s)
        return bool(response and response.msg_type == "pong")

    def status(self, timeout_s: float = 0.5) -> Optional[ControlResponse]:
        return self.send_command("status", timeout_s=timeout_s)
