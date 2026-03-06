"""Helper sidecar process lifecycle management."""

from __future__ import annotations

import os
import subprocess
import time
from dataclasses import dataclass, field
from threading import Lock
from typing import Dict, List, Optional


DEFAULT_SHM_PATH = "/tmp/omniscient_viewport.shm"
DEFAULT_SOCKET_PATH = "/tmp/omniscient_helper.sock"


@dataclass
class HelperProcessConfig:
    """Launch configuration for `omniscient-helper`."""

    executable_path: str = "omniscient-helper"
    shared_memory_path: str = DEFAULT_SHM_PATH
    socket_path: str = DEFAULT_SOCKET_PATH
    log_level: str = "info"
    tcp_port: int = 8765
    use_webrtc: bool = True
    signaling_url: Optional[str] = None
    session_id: Optional[str] = None
    extra_args: List[str] = field(default_factory=list)
    env_overrides: Dict[str, str] = field(default_factory=dict)
    cwd: Optional[str] = None

    def _is_launch_script(self) -> bool:
        base = os.path.basename(self.executable_path).lower()
        return base in ("launch.sh", "launch")

    def _build_helper_args(self) -> List[str]:
        args = [
            "--shm",
            self.shared_memory_path,
            "--socket",
            self.socket_path,
            "--log-level",
            self.log_level,
            "--tcp-port",
            str(self.tcp_port),
        ]
        if self.use_webrtc:
            args.append("--webrtc")
        if self.signaling_url:
            args.extend(["--signaling-url", self.signaling_url])
        if self.session_id:
            args.extend(["--session-id", self.session_id])
        args.extend(self.extra_args)
        return args

    def _build_helper_args_for_launch_script(self) -> List[str]:
        args: List[str] = []
        if self.tcp_port != 8765:
            args.extend(["--tcp-port", str(self.tcp_port)])
        if self.use_webrtc:
            args.append("--webrtc")
        if self.signaling_url:
            args.extend(["--signaling-url", self.signaling_url])
        if self.session_id:
            args.extend(["--session-id", self.session_id])
        args.extend(self.extra_args)
        return args

    def build_command(self) -> List[str]:
        if self._is_launch_script():
            cmd = [self.executable_path]
            level = self.log_level.lower()
            if level == "debug":
                cmd.append("--debug")
            elif level == "trace":
                cmd.append("--trace")
            cmd.append("--")
            cmd.extend(self._build_helper_args_for_launch_script())
            return cmd

        cmd = [self.executable_path]
        cmd.extend(self._build_helper_args())
        return cmd

    def ready_timeout_s(self) -> float:
        raw = os.environ.get("OMNISCIENT_C4D_HELPER_READY_TIMEOUT", "").strip()
        if raw:
            try:
                value = float(raw)
                if value > 0.0:
                    return value
            except (TypeError, ValueError):
                pass
        # Launch-script sessions may rebuild the helper before opening the control socket.
        # A release rebuild can exceed the old fixed 30s timeout on developer machines.
        if self._is_launch_script():
            return 120.0
        return 30.0


class HelperProcess:
    """Owns the helper subprocess for the session lifetime."""

    def __init__(self, config: HelperProcessConfig):
        self.config = config
        self._proc: Optional[subprocess.Popen] = None
        self._log_handle = None
        self._lock = Lock()

    @property
    def pid(self) -> Optional[int]:
        return None if self._proc is None else self._proc.pid

    def is_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def poll(self) -> Optional[int]:
        if self._proc is None:
            return None
        return self._proc.poll()

    def start(self) -> bool:
        with self._lock:
            if self.is_running():
                return True

            env = os.environ.copy()
            env.update(self.config.env_overrides)

            cmd = self.config.build_command()
            stdout_target = subprocess.DEVNULL
            stderr_target = subprocess.DEVNULL
            if self._log_handle is not None:
                try:
                    self._log_handle.close()
                except Exception:
                    pass
                self._log_handle = None
            log_path = str(env.get("OMNISCIENT_C4D_HELPER_LOG_FILE", "")).strip()
            if log_path:
                try:
                    parent = os.path.dirname(log_path)
                    if parent:
                        os.makedirs(parent, exist_ok=True)
                    self._log_handle = open(log_path, "ab")
                    stdout_target = self._log_handle
                    stderr_target = self._log_handle
                except OSError:
                    self._log_handle = None
            try:
                self._proc = subprocess.Popen(
                    cmd,
                    cwd=self.config.cwd,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=stdout_target,
                    stderr=stderr_target,
                )
            except OSError:
                self._proc = None
                if self._log_handle is not None:
                    try:
                        self._log_handle.close()
                    except Exception:
                        pass
                    self._log_handle = None
                return False

            return True

    def wait_until_ready(self, timeout_s: float = 5.0, poll_interval_s: float = 0.05) -> bool:
        deadline = time.monotonic() + max(timeout_s, 0.0)
        while time.monotonic() <= deadline:
            if not self.is_running():
                return False
            if os.path.exists(self.config.socket_path):
                return True
            time.sleep(poll_interval_s)
        return False

    def stop(self, timeout_s: float = 2.0) -> bool:
        with self._lock:
            if self._proc is None:
                if self._log_handle is not None:
                    try:
                        self._log_handle.close()
                    except Exception:
                        pass
                    self._log_handle = None
                return True
            proc = self._proc

            if proc.poll() is not None:
                self._proc = None
                if self._log_handle is not None:
                    try:
                        self._log_handle.close()
                    except Exception:
                        pass
                    self._log_handle = None
                return True

            proc.terminate()
            deadline = time.monotonic() + max(timeout_s, 0.0)
            while time.monotonic() <= deadline:
                if proc.poll() is not None:
                    self._proc = None
                    return True
                time.sleep(0.05)

            proc.kill()
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
            self._proc = None
            if self._log_handle is not None:
                try:
                    self._log_handle.close()
                except Exception:
                    pass
                self._log_handle = None
            return True

    def restart(self, timeout_s: float = 2.0) -> bool:
        self.stop(timeout_s=timeout_s)
        return self.start()
