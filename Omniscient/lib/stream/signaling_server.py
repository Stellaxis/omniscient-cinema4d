"""Local signaling server lifecycle utilities for WebRTC pairing."""

from __future__ import annotations

import json
import importlib.util
import logging
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from http.server import ThreadingHTTPServer
from typing import Dict, IO, Optional

from .pairing import best_lan_ip
from .artifacts import bundled_signaling


logger = logging.getLogger(__name__)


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
        self.loopback_url: Optional[str] = None
        self.bound_port: Optional[int] = None
        self.advertised_ip: Optional[str] = None
        self.helper_dir: Optional[str] = None
        self.log_path: Optional[str] = None
        self._log_handle: Optional[IO[str]] = None
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._module_name: Optional[str] = None
        self._peer_activity_lock = threading.Lock()
        self._peer_activity_mono: Dict[str, float] = {}

    def _observe_peer_activity(self, module) -> None:
        original = getattr(module, "_log_signaling_event", None)
        if not callable(original):
            return

        def observe(event, session_id, **fields):
            # Same iOS-originated proof events as frozen signaling.py:50-57.
            if event in ("offer_request_received", "offer_consumed", "offer_response_started",
                         "offer_response_completed", "answer_stored") and session_id:
                with self._peer_activity_lock:
                    self._peer_activity_mono[str(session_id)] = time.monotonic()
            return original(event, session_id, **fields)

        module._log_signaling_event = observe

    def peer_activity_age_s(self, session_id: str, *, now: float) -> Optional[float]:
        with self._peer_activity_lock:
            seen = self._peer_activity_mono.get(str(session_id or ""))
        return max(0.0, now - seen) if seen is not None else None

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
        if self._thread is not None and self._thread.is_alive() and self.url:
            return self.url
        self.stop()
        script = bundled_signaling()
        if not script:
            helper_dir = self._discover_helper_dir()
            if helper_dir:
                self.helper_dir = helper_dir
                script = os.path.join(helper_dir, "scripts", "signaling_server.py")
        if not script or not os.path.isfile(script):
            logger.error("Signaling script missing from the plugin runtime")
            return None
        # Run the current helper's broker inside C4D's bundled Python. No shell,
        # external Python installation or separate firewall identity is required.
        name = "_omniscient_c4d_signaling_{0:x}".format(id(self))
        try:
            spec = importlib.util.spec_from_file_location(name, script)
            if spec is None or spec.loader is None:
                raise ImportError("Cannot load signaling module")
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            spec.loader.exec_module(module)
            self._observe_peer_activity(module)
            module.print = lambda *args, **kwargs: logger.debug("%s", " ".join(str(item) for item in args))
            self._module_name = name
            class Server(ThreadingHTTPServer):
                daemon_threads = True
                block_on_close = False
                allow_reuse_address = True
            ip = os.environ.get("OMNISCIENT_C4D_ADVERTISED_IP") or best_lan_ip()
            ports = [0] if self.preferred_port == 0 else range(self.preferred_port, self.preferred_port + 20)
            for port in ports:
                try:
                    server = Server(("0.0.0.0", port), module.Handler)
                except OSError:
                    continue
                thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1},
                                          name="Omniscient C4D signaling", daemon=True)
                self._server, self._thread = server, thread
                self.bound_port = int(server.server_port)
                self.advertised_ip = str(ip)
                self.url = "http://{0}:{1}".format(ip, server.server_port)
                self.loopback_url = "http://127.0.0.1:{0}".format(server.server_port)
                thread.start()
                return self.url
        except Exception:
            logger.exception("Could not start embedded signaling")
        sys.modules.pop(name, None)
        self._module_name = None
        return None

    def refresh_lan_url(self) -> Optional[str]:
        """Re-evaluate the best LAN IP for the running embedded listener."""
        if self._server is None or self.bound_port is None:
            return self.url
        ip = os.environ.get("OMNISCIENT_C4D_ADVERTISED_IP") or best_lan_ip()
        if ip and ip != self.advertised_ip:
            self.advertised_ip = str(ip)
            self.url = "http://{0}:{1}".format(ip, self.bound_port)
        return self.url

    def ready_state(self, base_url: str, session_id: str, *, timeout_s: float = 0.4) -> Optional[SignalingReadyState]:
        if not base_url or not session_id:
            return None
        url = "{0}/pair/webrtc/ready?session={1}".format(
            base_url.rstrip("/"),
            urllib.parse.quote(session_id, safe=""),
        )
        try:
            with urllib.request.urlopen(url, timeout=timeout_s) as response:
                payload = response.read()
            data = json.loads((payload or b"{}").decode("utf-8", "ignore"))
            if not isinstance(data, dict) or type(data.get("ready")) is not bool:
                return None
            return SignalingReadyState(ready=data["ready"], raw=data)
        except Exception:
            return None

    def stop(self) -> None:
        server, thread = self._server, self._thread
        self._server = self._thread = None
        if server is not None:
            if thread is not None and thread.is_alive():
                server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=1.5)
        if self._module_name:
            sys.modules.pop(self._module_name, None)
            self._module_name = None
        process = self.process
        self.process = None
        self.url = None
        self.loopback_url = None
        self.bound_port = None
        self.advertised_ip = None
        self._terminate_process(process)
        self._close_log_handle()


def discover_helper_dir() -> Optional[str]:
    """Public helper directory discovery utility."""
    return LocalSignalingServer._discover_helper_dir()
