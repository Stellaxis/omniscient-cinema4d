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
        self._recv_buffer = bytearray()
        self._pending_response: Optional[str] = None
        # Includes direct bench stop/start commands that bypass StreamRuntime.
        self.stream_generation = 0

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
        self._recv_buffer.clear()
        self._pending_response = None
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

    def _recv_response(self, timeout_s: float) -> Optional[ControlResponse]:
        if self._socket is None:
            return None

        deadline = time.monotonic() + max(timeout_s, 0.0)
        try:
            while self._socket is not None:
                if len(self._recv_buffer) >= 4:
                    length = struct.unpack(">I", self._recv_buffer[:4])[0]
                    if length <= 0 or length > 1024 * 1024:
                        raise ValueError("Invalid helper response length")
                    if len(self._recv_buffer) >= 4 + length:
                        payload = bytes(self._recv_buffer[4:4 + length])
                        del self._recv_buffer[:4 + length]
                        obj = json.loads(payload.decode("utf-8"))
                        if not isinstance(obj, dict) or obj.get("type") != self._pending_response:
                            raise ValueError("Helper response command type mismatch")
                        self._pending_response = None
                        return ControlResponse.from_dict(obj)
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    return None
                self._socket.settimeout(remaining)
                chunk = self._socket.recv(65536)
                if not chunk:
                    self.close()
                    return None
                self._recv_buffer.extend(chunk)
        except socket.timeout:
            # Keep both the connection and partial framing for the late reply.
            return None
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

            deadline = time.monotonic() + max(timeout_s, 0.0)
            if self._pending_response is not None:
                response = self._recv_response(timeout_s=timeout_s)
                if response is None:
                    return None
                if msg_type == "status" and response.msg_type == "status":
                    return response
                # Drain a late response before sending a different command;
                # a delayed status must never acknowledge stop/pause/configure.

            payload: Dict[str, Any] = {"type": msg_type}
            if config is not None:
                payload["config"] = config.to_dict()
            if session_id:
                payload["session_id"] = session_id
            if signaling_url:
                payload["signaling_url"] = signaling_url

            if not self._send_message(payload):
                return None
            self._pending_response = "pong" if msg_type == "ping" else msg_type
            return self._recv_response(timeout_s=max(0.0, deadline - time.monotonic()))

    def start(
        self,
        config: StreamConfig,
        *,
        session_id: Optional[str] = None,
        signaling_url: Optional[str] = None,
        timeout_s: float = 20.0,
    ) -> Optional[ControlResponse]:
        with self._lock:
            self.stream_generation += 1
            try:
                return self.send_command(
                    "start",
                    config=config,
                    session_id=session_id,
                    signaling_url=signaling_url,
                    timeout_s=timeout_s,
                )
            finally:
                self.stream_generation += 1

    def configure(self, config: StreamConfig, timeout_s: float = 5.0) -> Optional[ControlResponse]:
        return self.send_command("configure", config=config, timeout_s=timeout_s)

    def stop(self, timeout_s: float = 5.0) -> Optional[ControlResponse]:
        with self._lock:
            self.stream_generation += 1
            try:
                return self.send_command("stop", timeout_s=timeout_s)
            finally:
                self.stream_generation += 1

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
