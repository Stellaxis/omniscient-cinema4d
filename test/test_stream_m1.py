import os
import sys
import time
import unittest
import uuid
from types import SimpleNamespace


REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
LIB_ROOT = os.path.join(REPO_ROOT, "Omniscient", "lib")
if LIB_ROOT not in sys.path:
    sys.path.insert(0, LIB_ROOT)

from stream.helper_process import HelperProcessConfig
from stream.models import SessionPhase
from stream.pairing import make_pairing_url, write_pairing_qr_svg
from stream.c4d_actions import C4DActions
from stream.models import StreamConfig
from stream.runtime import StreamRuntime
from stream.viewport_capture import ViewportCapture


class PairingTests(unittest.TestCase):
    def test_make_pairing_url_compact_host_port(self):
        url = make_pairing_url("abc123", "http://192.168.1.10:8787")
        self.assertIn("omniscient://c4d?", url)
        self.assertIn("mode=viewport", url)
        self.assertIn("session=abc123", url)
        self.assertIn("signalingHost=192.168.1.10", url)
        self.assertIn("signalingPort=8787", url)

    def test_make_pairing_url_compact_host_infers_https_port(self):
        url = make_pairing_url("abc123", "https://omniscient-app.com")
        self.assertIn("omniscient://c4d?", url)
        self.assertIn("mode=viewport", url)
        self.assertIn("session=abc123", url)
        self.assertIn("signalingHost=omniscient-app.com", url)
        self.assertIn("signalingPort=443", url)

    def test_make_pairing_url_fallback_full_signaling_when_port_unknown(self):
        url = make_pairing_url("abc123", "ftp://example.com")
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

    def test_write_pairing_qr_svg_accepts_payloads_above_legacy_110_bytes(self):
        file_name = "omniscient_test_pairing_{0}.svg".format(uuid.uuid4().hex)
        path = None
        long_but_valid = (
            "omniscient://c4d?mode=viewport&session=c4d-long-session-id-12345"
            "&signaling=https%3A%2F%2Fomniscient-app.com%2Fpair%2Fwebrtc"
        )
        self.assertGreater(len(long_but_valid.encode("utf-8")), 110)
        self.assertLessEqual(len(long_but_valid.encode("utf-8")), 134)
        try:
            path = write_pairing_qr_svg(long_but_valid, file_name)
            self.assertTrue(path)
            self.assertTrue(os.path.exists(path))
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

    def test_launch_script_ready_timeout_allows_rebuilds(self):
        cfg = HelperProcessConfig(executable_path="/tmp/launch.sh")
        self.assertEqual(cfg.ready_timeout_s(), 120.0)

    def test_direct_binary_ready_timeout_stays_short(self):
        cfg = HelperProcessConfig(executable_path="omniscient-helper")
        self.assertEqual(cfg.ready_timeout_s(), 30.0)


class ViewportTelemetryTests(unittest.TestCase):
    def test_viewport_capture_includes_control_trace_metadata(self):
        capture = ViewportCapture(shared_memory_path="/tmp/omniscient-test-control-trace.shm")
        capture.update_control_trace(
            {
                "controlEventId": 42,
                "controlClientSendEpochNs": 101,
                "controlVirtualCameraRecvEpochNs": 202,
                "controlVirtualCameraApplyEpochNs": 303,
            },
            expires_after_s=5.0,
        )

        metadata = capture._build_frame_metadata(
            c4d_module=None,
            doc=None,
            frame_id=7,
            width=1280,
            height=720,
            capture_time_ns=404,
        )

        self.assertEqual(metadata["controlEventId"], 42)
        self.assertEqual(metadata["controlClientSendEpochNs"], 101)
        self.assertEqual(metadata["controlVirtualCameraRecvEpochNs"], 202)
        self.assertEqual(metadata["controlVirtualCameraApplyEpochNs"], 303)
        self.assertEqual(metadata["captureTimeNs"], 404)

    def test_timeline_state_advertises_latency_telemetry_flag(self):
        events = []

        class FakeTime:
            def __init__(self, frame):
                self._frame = frame

            def GetFrame(self, fps):
                del fps
                return self._frame

        class FakeDoc:
            def GetFps(self):
                return 24

            def GetMinTime(self):
                return FakeTime(10)

            def GetMaxTime(self):
                return FakeTime(90)

            def GetTime(self):
                return FakeTime(33)

        actions = C4DActions(state_callback=lambda msg_type, payload: events.append((msg_type, payload)))
        actions.set_latency_telemetry_enabled(True)
        actions._emit_timeline_state_for_doc(FakeDoc())

        self.assertEqual(len(events), 1)
        msg_type, payload = events[0]
        self.assertEqual(msg_type, "timeline_state")
        self.assertTrue(payload["latency_telemetry_enabled"])
        self.assertEqual(payload["frame"], 33)
        self.assertEqual(payload["start"], 10)
        self.assertEqual(payload["end"], 90)
        self.assertEqual(payload["fps"], 24)


class StreamConfigDefaultsTests(unittest.TestCase):
    def test_stream_config_defaults_to_60_fps(self):
        self.assertEqual(StreamConfig().target_fps, 60)
        self.assertEqual(StreamConfig.from_dict({}).target_fps, 60)

    def test_runtime_production_defaults_disable_adaptive_capture_reducers(self):
        saved = {}
        keys = (
            "OMNISCIENT_C4D_PERF_PROFILE",
            "OMNISCIENT_C4D_ADAPTIVE_CAPTURE_RATE",
            "OMNISCIENT_C4D_RECEIVER_ADAPTIVE_CAPTURE",
        )
        for key in keys:
            saved[key] = os.environ.get(key)
            os.environ.pop(key, None)
        try:
            runtime = StreamRuntime()
            try:
                self.assertEqual(runtime._perf_profile, "production")
                self.assertFalse(runtime._receiver_adaptive_capture_enabled)
                self.assertEqual(os.environ.get("OMNISCIENT_C4D_ADAPTIVE_CAPTURE_RATE"), "0")
            finally:
                runtime.shutdown()
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


class RuntimeReceiverMitigationTests(unittest.TestCase):
    class _Diagnostics:
        def __init__(self):
            self.gauges = {}
            self.counters = {}

        def set_gauge(self, key, value):
            self.gauges[key] = value

        def set_counter(self, key, value):
            self.counters[key] = value

        def increment(self, key, amount=1):
            self.counters[key] = int(self.counters.get(key, 0)) + int(amount)

    class _HelperControl:
        def __init__(self, success=True):
            self.calls = 0
            self.success = success

        def request_keyframe(self, timeout_s=1.0):
            del timeout_s
            self.calls += 1
            return SimpleNamespace(success=self.success)

    class _HelperProcess:
        def __init__(self, exit_code=None):
            self.exit_code = exit_code

        def poll(self):
            return self.exit_code

    def _make_runtime_stub(self):
        runtime = StreamRuntime.__new__(StreamRuntime)
        runtime.session = SimpleNamespace(
            config=SimpleNamespace(target_fps=30, latency_telemetry_enabled=True)
        )
        runtime.diagnostics = self._Diagnostics()
        runtime.helper_control = self._HelperControl()
        runtime._last_receiver_latency_metrics = None
        runtime._last_receiver_latency_metrics_ts = 0.0
        runtime._receiver_report_count = 0
        runtime._receiver_high_latency_streak = 0
        runtime._last_receiver_latency_resync_ts = 0.0
        runtime._last_adaptive_capture_log_ts = 0.0
        runtime._receiver_adaptive_capture_enabled = True
        runtime._receiver_adaptive_capture_headroom_fps = 2.0
        runtime._receiver_adaptive_capture_min_fps = 20.0
        runtime._receiver_adaptive_capture_min_delta_fps = 3.0
        runtime._receiver_adaptive_capture_metrics_stale_s = 3.0
        runtime._receiver_adaptive_capture_log_interval_s = 5.0
        runtime._receiver_latency_resync_cooldown_s = 2.5
        runtime._safe_float = StreamRuntime._safe_float
        runtime._safe_int = StreamRuntime._safe_int
        runtime._watchdog_suppressed_until = 0.0
        runtime._suppress_watchdogs = StreamRuntime._suppress_watchdogs.__get__(runtime, StreamRuntime)
        runtime._watchdogs_suppressed = StreamRuntime._watchdogs_suppressed.__get__(runtime, StreamRuntime)
        runtime._desired_running = True
        runtime._recovery_in_progress = False
        runtime._lock = None
        return runtime

    def test_effective_capture_fps_tracks_receiver_video_fps(self):
        runtime = self._make_runtime_stub()
        runtime._last_receiver_latency_metrics = {"video_fps": 5.9}
        runtime._last_receiver_latency_metrics_ts = time.monotonic()

        effective = StreamRuntime._effective_capture_fps(runtime, time.monotonic())

        self.assertEqual(effective, 20.0)
        self.assertEqual(runtime.diagnostics.gauges["effective_capture_fps"], 20.0)

    def test_effective_capture_fps_stays_at_target_when_receiver_is_healthy(self):
        runtime = self._make_runtime_stub()
        runtime._last_receiver_latency_metrics = {"video_fps": 28.8}
        runtime._last_receiver_latency_metrics_ts = time.monotonic()

        effective = StreamRuntime._effective_capture_fps(runtime, time.monotonic())

        self.assertEqual(effective, 30.0)
        self.assertEqual(runtime.diagnostics.gauges["effective_capture_fps"], 30.0)

    def test_receiver_latency_report_requests_keyframe_on_severe_collapse(self):
        runtime = self._make_runtime_stub()

        StreamRuntime._record_receiver_latency_report(
            runtime,
            {
                "source": "ios_receiver",
                "video_fps": 5.9,
                "camera_fps": 29.4,
                "video_interframe_ms_p95": 865.7,
                "video_e2e_est_raw_ms_p95": 0.0,
                "video_e2e_est_ms_p95": 0.0,
                "camera_e2e_ms_p95": 0.0,
                "decode_to_display_ms_p95": 0.0,
                "display_queue_lead_ms_p95": 0.0,
                "display_backpressure_events": 0,
                "action_to_photon_ms_p95": 0.0,
                "action_return_video_ms_p95": 0.0,
                "action_apply_to_helper_encode_start_ms_p95": 0.0,
                "action_helper_send_to_decode_ms_p95": 0.0,
                "action_network_plus_decode_ms_p95": 0.0,
                "clock_rtt_ms": 0.0,
                "renderer_path": "rtc_metal",
                "hotspot_hint": "receiver_decode_or_network",
            },
        )

        self.assertEqual(runtime.helper_control.calls, 1)
        self.assertEqual(runtime.diagnostics.counters["receiver_keyframe_resync_requests"], 1)

    def test_watchdog_suppression_blocks_helper_exit_recovery(self):
        runtime = self._make_runtime_stub()
        runtime.helper_process = self._HelperProcess(exit_code=1)
        runtime.session = SimpleNamespace(status=SimpleNamespace(phase=SessionPhase.RUNNING))
        runtime._helper_reachable_state = SimpleNamespace(update=lambda reachable, now, debounce: (reachable, False))
        runtime._state_debounce_s = 0.75
        runtime._request_session_recovery = lambda reason, immediate=False: self.fail(
            f"unexpected recovery request: {reason} immediate={immediate}"
        )
        runtime._suppress_watchdogs(5.0)

        StreamRuntime._track_helper_health(runtime, helper_status={})

    def test_watchdog_suppression_window_expires(self):
        runtime = self._make_runtime_stub()
        runtime._suppress_watchdogs(0.01)
        self.assertTrue(runtime._watchdogs_suppressed())
        time.sleep(0.02)
        self.assertFalse(runtime._watchdogs_suppressed())

    def test_reset_health_tracking_preserves_prior_webrtc_connection(self):
        runtime = self._make_runtime_stub()
        runtime._webrtc_connected_once = True
        runtime._helper_reachable_state = object()
        runtime._webrtc_state = object()
        runtime._control_state = object()
        runtime._clock_sync_samples_ms = []
        runtime._last_reconnect_request_ts = 1.0
        runtime._last_control_udp_rx_ts = 1.0
        runtime._ready_not_ready_since = 1.0
        runtime._status_unknown_since = 1.0
        runtime._control_disconnected_since = 1.0
        runtime._webrtc_disconnected_since = 1.0
        runtime._watchdog_suppressed_until = 1.0
        runtime._last_peer_session_instance = "abc"
        runtime._stale_main_event_consecutive = 2

        StreamRuntime._reset_health_tracking(runtime)

        self.assertTrue(runtime._webrtc_connected_once)


if __name__ == "__main__":
    unittest.main()
