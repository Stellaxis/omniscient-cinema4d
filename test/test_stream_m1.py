import os
import sys
import unittest
import uuid


REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
LIB_ROOT = os.path.join(REPO_ROOT, "Omniscient", "lib")
if LIB_ROOT not in sys.path:
    sys.path.insert(0, LIB_ROOT)

from stream.helper_process import HelperProcessConfig
from stream.pairing import make_pairing_url, write_pairing_qr_svg


class PairingTests(unittest.TestCase):
    def test_make_pairing_url_compact_host_port(self):
        url = make_pairing_url("abc123", "http://192.168.1.10:8787")
        self.assertIn("omniscient://c4d?", url)
        self.assertIn("mode=viewport", url)
        self.assertIn("session=abc123", url)
        self.assertIn("signalingHost=192.168.1.10", url)
        self.assertIn("signalingPort=8787", url)

    def test_make_pairing_url_fallback_full_signaling(self):
        # No explicit port -> fallback to full signaling query value.
        url = make_pairing_url("abc123", "https://omniscient-app.com")
        self.assertIn("omniscient://c4d?", url)
        self.assertIn("mode=viewport", url)
        self.assertIn("session=abc123", url)
        self.assertIn("signaling=", url)

    def test_write_pairing_qr_svg(self):
        file_name = "omniscient_test_pairing_{0}.svg".format(uuid.uuid4().hex)
        path = None
        try:
            path = write_pairing_qr_svg(
                "omniscient://c4d?mode=viewport&session=abc123&signalingHost=192.168.1.10&signalingPort=8787",
                file_name,
            )
            self.assertTrue(path)
            self.assertTrue(os.path.exists(path))
            with open(path, "r", encoding="utf-8") as handle:
                content = handle.read()
            self.assertIn("<svg", content)
            self.assertIn("<rect", content)
        finally:
            if path and os.path.exists(path):
                os.remove(path)


class HelperLaunchCommandTests(unittest.TestCase):
    def test_launch_script_command_shape(self):
        cfg = HelperProcessConfig(
            executable_path="/tmp/launch.sh",
            log_level="debug",
            use_webrtc=True,
            signaling_url="http://192.168.1.10:8787",
            session_id="sess-1",
        )
        cmd = cfg.build_command()
        self.assertEqual(cmd[0], "/tmp/launch.sh")
        self.assertIn("--debug", cmd)
        self.assertIn("--", cmd)
        self.assertIn("--webrtc", cmd)
        self.assertIn("--signaling-url", cmd)
        self.assertIn("http://192.168.1.10:8787", cmd)
        self.assertIn("--session-id", cmd)
        self.assertIn("sess-1", cmd)
        # launch.sh already controls --log-level/--shm/--socket itself
        self.assertNotIn("--log-level", cmd)
        self.assertNotIn("--socket", cmd)
        self.assertNotIn("--shm", cmd)

    def test_direct_binary_command_includes_core_flags(self):
        cfg = HelperProcessConfig(
            executable_path="omniscient-helper",
            log_level="info",
            use_webrtc=True,
            shared_memory_path="/tmp/custom.shm",
            socket_path="/tmp/custom.sock",
        )
        cmd = cfg.build_command()
        self.assertEqual(cmd[0], "omniscient-helper")
        self.assertIn("--shm", cmd)
        self.assertIn("/tmp/custom.shm", cmd)
        self.assertIn("--socket", cmd)
        self.assertIn("/tmp/custom.sock", cmd)
        self.assertIn("--log-level", cmd)


if __name__ == "__main__":
    unittest.main()
