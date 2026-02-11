"""Local signaling server lifecycle utilities for WebRTC pairing."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Dict, IO, Optional

from .pairing import best_lan_ip


@dataclass
class SignalingReadyState:
    ready: bool
    raw: Dict[str, object]


class LocalSignalingServer:
    """Best-effort local signaling server manager."""

    def __init__(self, preferred_port: int = 8787):
        self.preferred_port = int(preferred_port)
        self.process: Optional[subprocess.Popen] = None
        self.url: Optional[str] = None
        self.helper_dir: Optional[str] = None
        self.log_path: Optional[str] = None
        self._log_handle: Optional[IO[str]] = None

    @staticmethod
    def _terminate_process(process: Optional[subprocess.Popen]) -> None:
        if process is None:
            return
        try:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=1.5)
        except Exception:
            try:
                process.kill()
            except Exception:
                pass

    def _close_log_handle(self) -> None:
        handle = self._log_handle
        self._log_handle = None
        if handle is None:
            return
        try:
            handle.close()
        except Exception:
            pass

    @staticmethod
    def _proc_alive(process: Optional[subprocess.Popen]) -> bool:
        try:
            return process is not None and process.poll() is None
        except Exception:
            return False

    @staticmethod
    def _discover_helper_dir() -> Optional[str]:
        def normalize(path: str) -> str:
            return os.path.abspath(os.path.expanduser(path))

        def is_helper_dir(path: str) -> bool:
            scripts_dir = os.path.join(path, "scripts")
            return os.path.isdir(path) and os.path.isdir(scripts_dir)

        checked = set()

        def probe(path: str) -> Optional[str]:
            candidate = normalize(path)
            if candidate in checked:
                return None
            checked.add(candidate)
            if is_helper_dir(candidate):
                return candidate
            return None

        env = os.environ.get("OMNISCIENT_HELPER_DIR")
        if env:
            direct = probe(env)
            if direct:
                return direct

        helper_bin = os.environ.get("OMNISCIENT_HELPER_BIN")
        if helper_bin:
            helper_bin_abs = normalize(helper_bin)
            derived = probe(os.path.join(os.path.dirname(helper_bin_abs), ".."))
            if derived:
                return derived

        module_dir = normalize(os.path.dirname(__file__))
        repo_root = normalize(os.path.join(module_dir, "..", "..", ".."))
        cwd = normalize(os.getcwd())

        candidates = [
            os.path.join(cwd, "..", "omniscient-helper"),
            os.path.join(cwd, "..", "..", "omniscient-helper"),
            os.path.join(repo_root, "..", "omniscient-helper"),
            os.path.join(repo_root, "omniscient-helper"),
            os.path.join(repo_root, "..", "..", "omniscient-helper"),
        ]
        for path in candidates:
            resolved = probe(path)
            if resolved:
                return resolved
        return None

    @staticmethod
    def _port_open(host: str, port: int) -> bool:
        try:
            with socket.create_connection((host, int(port)), timeout=0.2):
                return True
        except OSError:
            return False

    @staticmethod
    def _supports_ready(base_url: str) -> bool:
        probe_url = "{0}/pair/webrtc/ready?session={1}".format(
            base_url.rstrip("/"),
            urllib.parse.quote("probe"),
        )
        try:
            with urllib.request.urlopen(probe_url, timeout=0.4) as response:
                code = getattr(response, "status", None) or response.getcode()
                payload = response.read()
            if int(code) not in (200, 202):
                return False
            data = json.loads((payload or b"{}").decode("utf-8", "ignore"))
            return isinstance(data, dict) and "peerByRole" in data
        except Exception:
            return False

    def ensure_running(self) -> Optional[str]:
        if self._proc_alive(self.process) and self.url:
            return self.url
        if self.process is not None and not self._proc_alive(self.process):
            self.process = None
            self.url = None
            self._close_log_handle()

        helper_dir = self._discover_helper_dir()
        if not helper_dir:
            return None
        self.helper_dir = helper_dir

        script = os.path.join(helper_dir, "scripts", "signaling_server.sh")
        if not os.path.exists(script):
            return None

        ip = best_lan_ip()
        for port in range(self.preferred_port, self.preferred_port + 20):
            candidate = "http://{0}:{1}".format(ip, port)
            if self._port_open(ip, port):
                if self._supports_ready(candidate):
                    self.process = None
                    self._close_log_handle()
                    self.url = candidate
                    return candidate
                continue

            log_path = os.path.join(
                os.path.abspath(os.path.join(os.path.expanduser("~"), "Library", "Logs")),
                "omniscient_c4d_signaling.log",
            )
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            log_handle = open(log_path, "a", buffering=1)
            process: Optional[subprocess.Popen] = None

            try:
                process = subprocess.Popen(
                    [script, "--bind", "0.0.0.0", "--port", str(port)],
                    cwd=helper_dir,
                    stdout=log_handle,
                    stderr=log_handle,
                    start_new_session=True,
                )
            except Exception:
                try:
                    log_handle.close()
                except Exception:
                    pass
                continue

            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline:
                if self._supports_ready(candidate):
                    self.process = process
                    self.url = candidate
                    self.log_path = log_path
                    self._close_log_handle()
                    self._log_handle = log_handle
                    return candidate
                time.sleep(0.1)
            self._terminate_process(process)
            try:
                log_handle.close()
            except Exception:
                pass

        return None

    def ready_state(self, base_url: str, session_id: str) -> Optional[SignalingReadyState]:
        if not base_url or not session_id:
            return None
        url = "{0}/pair/webrtc/ready?session={1}".format(
            base_url.rstrip("/"),
            urllib.parse.quote(session_id, safe=""),
        )
        try:
            with urllib.request.urlopen(url, timeout=0.4) as response:
                payload = response.read()
            data = json.loads((payload or b"{}").decode("utf-8", "ignore"))
            if not isinstance(data, dict):
                return None
            return SignalingReadyState(ready=bool(data.get("ready", False)), raw=data)
        except Exception:
            return None

    def stop(self) -> None:
        process = self.process
        self.process = None
        self.url = None
        self._terminate_process(process)
        self._close_log_handle()


def discover_helper_dir() -> Optional[str]:
    """Public helper directory discovery utility."""
    return LocalSignalingServer._discover_helper_dir()
