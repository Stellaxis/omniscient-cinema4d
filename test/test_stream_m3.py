import os
import json
import struct
import sys
import time
import unittest
import zlib
from collections import deque


REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
LIB_ROOT = os.path.join(REPO_ROOT, "Omniscient", "lib")
if LIB_ROOT not in sys.path:
    sys.path.insert(0, LIB_ROOT)

from stream.diagnostics import StreamDiagnostics
from stream.models import SessionPhase
from stream.runtime import DebouncedBooleanState, MainThreadEventState, StreamRuntime


class DebounceStateTests(unittest.TestCase):
    def test_initial_update_commits_immediately(self):
        state = DebouncedBooleanState()
        stable, changed = state.update(True, now_monotonic=0.0, debounce_s=0.5)
        self.assertTrue(stable)
        self.assertTrue(changed)

    def test_transition_is_debounced(self):
        state = DebouncedBooleanState(stable=True)

        stable, changed = state.update(False, now_monotonic=1.0, debounce_s=0.5)
        self.assertTrue(stable)
        self.assertFalse(changed)

        stable, changed = state.update(False, now_monotonic=1.2, debounce_s=0.5)
        self.assertTrue(stable)
        self.assertFalse(changed)

        stable, changed = state.update(False, now_monotonic=1.6, debounce_s=0.5)
        self.assertFalse(stable)
        self.assertTrue(changed)

    def test_pending_transition_resets_when_state_flaps_back(self):
        state = DebouncedBooleanState(stable=True)

        stable, changed = state.update(False, now_monotonic=0.0, debounce_s=0.5)
        self.assertTrue(stable)
        self.assertFalse(changed)

        stable, changed = state.update(True, now_monotonic=0.1, debounce_s=0.5)
        self.assertTrue(stable)
        self.assertFalse(changed)
        self.assertIsNone(state.pending)


class MainThreadEventStateTests(unittest.TestCase):
    def test_mark_pending_coalesces_posts(self):
        state = MainThreadEventState()
        self.assertTrue(state.mark_pending())
        self.assertFalse(state.mark_pending())

    def test_reentrant_begin_requests_repost(self):
        state = MainThreadEventState()
        self.assertTrue(state.mark_pending())
        self.assertTrue(state.begin_handling())
        self.assertFalse(state.begin_handling())
        self.assertTrue(state.repost_requested)
        self.assertTrue(state.finish_handling())

    def test_finish_without_repost(self):
        state = MainThreadEventState()
        self.assertTrue(state.mark_pending())
        self.assertTrue(state.begin_handling())
        self.assertFalse(state.finish_handling())

    def test_stale_pending_detection_and_clear(self):
        state = MainThreadEventState()
        self.assertTrue(state.mark_pending(now_monotonic=10.0))
        self.assertFalse(state.stale_pending(10.5, 1.0))
        self.assertTrue(state.stale_pending(11.1, 1.0))
        state.clear_pending()
        self.assertFalse(state.pending)
        self.assertFalse(state.stale_pending(12.0, 1.0))


class RuntimeDefaultsTests(unittest.TestCase):
    class _DispatchResult:
        success = True
        message = "ok"

    def test_registers_camera_control_alias_message_types(self):
        runtime = StreamRuntime()
        try:
            known = runtime.router.known_message_types()
            self.assertIn("cam_pose", known)
            self.assertIn("cam_stabilization", known)
            self.assertIn("scan_anchor_start", known)
            self.assertIn("scan", known)
        finally:
            runtime.shutdown()

    def test_handle_scan_mesh_packet_routes_decoded_scan_payload(self):
        runtime = StreamRuntime()
        try:
            captured = []
            runtime.session.handle_control_message = lambda payload: captured.append(payload) or True
            payload = {
                "type": "scan",
                "scanAnchorId": 7,
                "scans": [
                    {
                        "anchorID": "anchor-1",
                        "vertices": [[1.0, 2.0, 3.0, 1.0]],
                        "faces": [0, 0, 0],
                    }
                ],
            }
            compressed = zlib.compress(json.dumps(payload).encode("utf-8"))
            packet = struct.pack(
                ">IBBIIHHH",
                0x4F4D5343,
                1,
                1,
                42,
                len(compressed),
                len(compressed),
                0,
                1,
            ) + compressed

            self.assertTrue(runtime._handle_scan_mesh_packet(packet))
            self.assertEqual(len(captured), 1)
            self.assertEqual(captured[0]["type"], "scan")
            self.assertEqual(captured[0]["scanAnchorId"], 7)
        finally:
            runtime.shutdown()

    def test_publish_state_suppresses_unchanged_timeline_state_bursts(self):
        runtime = StreamRuntime()
        try:
            sent = []
            runtime.state_publisher.register_sink(lambda message: sent.append(message))
            runtime._timeline_unchanged_publish_interval_s = 60.0

            payload = {
                "frame": 0,
                "start": 0,
                "end": 100,
                "fps": 30,
                "playing": False,
                "recording": False,
                "focal_length": 24.0,
                "mode": "camera",
                "latency_telemetry_enabled": False,
                "ts": 1.0,
            }
            runtime._publish_state("timeline_state", payload)
            runtime._publish_state("timeline_state", dict(payload, ts=2.0))
            runtime._publish_state("timeline_state", dict(payload, frame=1, ts=3.0))

            timeline_messages = [message for message in sent if message.get("type") == "timeline_state"]
            self.assertEqual(len(timeline_messages), 2)
            self.assertEqual(timeline_messages[0]["frame"], 0)
            self.assertEqual(timeline_messages[1]["frame"], 1)
        finally:
            runtime.shutdown()

    def test_drops_live_control_messages_while_paused(self):
        runtime = StreamRuntime()
        try:
            runtime.session.status.phase = SessionPhase.PAUSED
            runtime._effective_paused_last = True
            calls = []
            runtime.actions.dispatch = lambda msg_type, payload: calls.append((msg_type, payload)) or self._DispatchResult()
            runtime._dispatch_action({"type": "cam_motion", "viewMatrix": {"col0": [1, 0, 0, 0]}})
            self.assertEqual(calls, [])
            counters = runtime.diagnostics.snapshot().get("counters", {})
            self.assertEqual(int(counters.get("control_messages_dropped_paused", 0)), 1)
        finally:
            runtime.shutdown()

    def test_allows_non_live_control_messages_while_paused(self):
        runtime = StreamRuntime()
        try:
            runtime.session.status.phase = SessionPhase.PAUSED
            runtime._effective_paused_last = True
            calls = []
            runtime.actions.dispatch = lambda msg_type, payload: calls.append((msg_type, payload)) or self._DispatchResult()
            runtime._dispatch_action({"type": "focal_length", "focalLength": 35.0})
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0], "focal_length")
        finally:
            runtime.shutdown()

    def test_viewport_mode_transition_suspends_capture_before_dispatch(self):
        runtime = StreamRuntime()
        try:
            calls = []
            waited = []
            posts = []
            refreshes = []
            resets = []
            runtime.actions.dispatch = lambda msg_type, payload: calls.append((msg_type, dict(payload or {}))) or self._DispatchResult()
            runtime._wait_for_capture_idle = lambda timeout_s: waited.append(timeout_s) or True
            runtime._post_main_thread_event = lambda: posts.append("posted")
            runtime._schedule_viewport_switch_refresh = lambda delay_s: refreshes.append(delay_s)
            runtime._reset_receiver_adaptive_state = lambda reason="": resets.append(reason)

            runtime._dispatch_action({"type": "viewport_mode", "mode": "camera"})

            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0], "viewport_mode")
            self.assertEqual(waited, [runtime._viewport_switch_capture_idle_wait_s])
            self.assertEqual(posts, ["posted"])
            self.assertEqual(resets, ["viewport_mode_switch"])
            self.assertEqual(
                refreshes,
                [runtime._viewport_switch_capture_suspend_s + runtime._viewport_switch_refresh_delay_s],
            )
            self.assertTrue(runtime._capture_suspended())
        finally:
            runtime.shutdown()

    def test_camera_record_start_suspends_capture_before_dispatch(self):
        runtime = StreamRuntime()
        try:
            calls = []
            waited = []
            runtime.actions.dispatch = lambda msg_type, payload: calls.append((msg_type, dict(payload or {}))) or self._DispatchResult()
            runtime._wait_for_capture_idle = lambda timeout_s: waited.append(timeout_s) or True

            runtime._dispatch_action({"type": "camera_record", "action": "start"})

            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0], "camera_record")
            self.assertEqual(waited, [runtime._viewport_switch_capture_idle_wait_s])
            self.assertTrue(runtime._capture_suspended())
        finally:
            runtime.shutdown()

    def test_sync_effective_pause_transition_flushes_buffers(self):
        runtime = StreamRuntime()
        try:
            transitions = []
            runtime.actions.clear_live_control_buffers = lambda **_kwargs: transitions.append("cleared")
            runtime.actions.action_queue.clear = lambda: 2

            runtime.session.status.phase = SessionPhase.RUNNING
            runtime._remote_paused = False
            runtime._effective_paused_last = False

            runtime._remote_paused = True
            runtime._sync_effective_pause_transition()
            self.assertEqual(transitions, ["cleared"])
            self.assertTrue(runtime._effective_paused_last)

            runtime._remote_paused = False
            runtime._sync_effective_pause_transition()
            self.assertEqual(transitions, ["cleared", "cleared"])
            self.assertFalse(runtime._effective_paused_last)
        finally:
            runtime.shutdown()

    def test_ready_true_without_first_connection_recovers_after_timeout(self):
        runtime = StreamRuntime()
        try:
            runtime._desired_running = True
            runtime.session.status.phase = SessionPhase.RUNNING
            runtime._ready_state = type("Ready", (), {"ready": True})()
            runtime._ready_connect_timeout_s = 0.01
            calls = []
            runtime._request_session_recovery = lambda reason, immediate=False: calls.append((reason, immediate)) or True

            runtime._track_connection_state({"webrtc_connected": False, "control_connected": False})
            self.assertGreater(runtime._ready_connecting_since, 0.0)

            runtime._ready_connecting_since = time.monotonic() - 15.02
            runtime._track_connection_state({"webrtc_connected": False, "control_connected": False})

            self.assertEqual(calls, [("ready_connect_timeout", False)])
        finally:
            runtime.shutdown()

    def test_recording_playback_tick_is_not_throttled_by_timeline_snapshot_interval(self):
        runtime = StreamRuntime()
        try:
            runtime.session.status.phase = SessionPhase.RUNNING
            runtime._last_timeline_snapshot_ts = time.monotonic()
            runtime._timeline_snapshot_interval_s = 999.0
            recording_ticks = []
            snapshots = []
            runtime.actions.is_recording_playback_active = lambda: True
            runtime.actions.queue_recording_tick = lambda: recording_ticks.append("tick") or True
            runtime.actions.queue_timeline_snapshot = lambda: snapshots.append("snapshot")

            runtime._queue_periodic_timeline_snapshot()
            runtime._queue_periodic_timeline_snapshot()

            self.assertEqual(recording_ticks, ["tick", "tick"])
            self.assertEqual(snapshots, [])
        finally:
            runtime.shutdown()

    def test_recording_playback_uses_slower_timeline_snapshot_interval(self):
        runtime = StreamRuntime()
        try:
            runtime.session.status.phase = SessionPhase.RUNNING
            runtime._timeline_snapshot_interval_s = 0.033
            runtime._recording_timeline_snapshot_interval_s = 0.25
            runtime._last_timeline_snapshot_ts = time.monotonic() - 0.1
            recording_ticks = []
            snapshots = []
            runtime.actions.is_recording_playback_active = lambda: True
            runtime.actions.queue_recording_tick = lambda: recording_ticks.append("tick") or True
            runtime.actions.queue_timeline_snapshot = lambda: snapshots.append("snapshot")

            runtime._queue_periodic_timeline_snapshot()

            self.assertEqual(recording_ticks, ["tick"])
            self.assertEqual(snapshots, [])

            runtime._last_timeline_snapshot_ts = time.monotonic() - 0.3
            runtime._queue_periodic_timeline_snapshot()

            self.assertEqual(recording_ticks, ["tick", "tick"])
            self.assertEqual(snapshots, ["snapshot"])
        finally:
            runtime.shutdown()

    def test_control_only_defaults_to_disabled(self):
        key = "OMNISCIENT_C4D_CONTROL_ONLY"
        original = os.environ.get(key)
        runtime = None
        try:
            os.environ.pop(key, None)
            runtime = StreamRuntime()
            self.assertTrue(runtime.session.config.viewport_enabled)
            self.assertFalse(runtime.session.config.depth_enabled)
        finally:
            if runtime is not None:
                runtime.shutdown()
            if original is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = original

    def test_infers_connection_from_recent_control_udp(self):
        key = "OMNISCIENT_C4D_CONTROL_ONLY"
        original = os.environ.get(key)
        runtime = None
        try:
            os.environ[key] = "1"
            runtime = StreamRuntime()
            runtime._last_control_udp_rx_ts = 100.0
            runtime._control_udp_infer_window_s = 10.0
            webrtc, control = runtime._effective_connection_flags(
                {"webrtc_connected": False, "control_connected": False},
                now_monotonic=105.0,
            )
            self.assertTrue(webrtc)
            self.assertTrue(control)
        finally:
            if runtime is not None:
                runtime.shutdown()
            if original is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = original

    def test_does_not_infer_connection_from_udp_when_not_control_only(self):
        key = "OMNISCIENT_C4D_CONTROL_ONLY"
        original = os.environ.get(key)
        runtime = None
        try:
            os.environ[key] = "0"
            runtime = StreamRuntime()
            runtime._last_control_udp_rx_ts = 100.0
            runtime._control_udp_infer_window_s = 10.0
            webrtc, control = runtime._effective_connection_flags(
                {"webrtc_connected": False, "control_connected": False},
                now_monotonic=105.0,
            )
            self.assertFalse(webrtc)
            self.assertFalse(control)
        finally:
            if runtime is not None:
                runtime.shutdown()
            if original is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = original


class RecoveryPolicyTests(unittest.TestCase):
    def test_backoff_is_exponential_and_capped(self):
        self.assertEqual(StreamRuntime._compute_recovery_backoff(1, 1.0, 10.0), 1.0)
        self.assertEqual(StreamRuntime._compute_recovery_backoff(2, 1.0, 10.0), 2.0)
        self.assertEqual(StreamRuntime._compute_recovery_backoff(3, 1.0, 10.0), 4.0)
        self.assertEqual(StreamRuntime._compute_recovery_backoff(8, 1.0, 10.0), 10.0)

    def test_env_float_parsing_and_clamping(self):
        key = "OMNISCIENT_C4D_TEST_FLOAT"
        original = os.environ.get(key)
        try:
            os.environ[key] = "0.05"
            self.assertEqual(StreamRuntime._env_float(key, 2.0, min_value=0.5), 0.5)

            os.environ[key] = "abc"
            self.assertEqual(StreamRuntime._env_float(key, 2.0, min_value=0.5), 2.0)

            os.environ[key] = "3.5"
            self.assertEqual(StreamRuntime._env_float(key, 2.0, min_value=0.5), 3.5)
        finally:
            if original is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = original

    def test_series_stats(self):
        values = deque([1.0, 2.0, 3.0, 4.0, 5.0])
        self.assertAlmostEqual(StreamRuntime._series_avg(values), 3.0)
        self.assertAlmostEqual(StreamRuntime._series_p95(values), 4.0)


class CapturePumpPolicyTests(unittest.TestCase):
    def test_capture_pump_waits_for_ready_or_webrtc_and_helper_reachable(self):
        runtime = StreamRuntime()
        try:
            runtime.session.status.phase = SessionPhase.RUNNING
            runtime.session.config.viewport_enabled = True
            runtime._helper_reachable = True
            runtime.session.status.last_helper_status = {"webrtc_connected": False, "control_connected": False}
            self.assertFalse(runtime._should_pump_capture())

            runtime._ready_state = type("Ready", (), {"ready": True})()
            self.assertTrue(runtime._should_pump_capture())

            runtime._ready_state = None
            runtime.session.status.last_helper_status = {"webrtc_connected": True, "control_connected": True}
            self.assertTrue(runtime._should_pump_capture())

            runtime._helper_reachable = False
            self.assertFalse(runtime._should_pump_capture())
        finally:
            runtime.shutdown()

    def test_worker_native_capture_disabled_during_recording_playback(self):
        runtime = StreamRuntime()
        try:
            runtime._direct_native_capture_pump = True
            runtime.session.supports_worker_native_capture = lambda: True
            runtime.actions.is_recording_playback_active = lambda: True

            self.assertFalse(runtime._use_worker_native_capture())
        finally:
            runtime.shutdown()

    def test_worker_native_capture_pump_is_disabled_by_default(self):
        runtime = StreamRuntime()
        try:
            self.assertFalse(runtime._direct_native_capture_pump)
        finally:
            runtime.shutdown()

    def test_caps_dimensions_by_max_short_edge(self):
        key = "OMNISCIENT_C4D_MAX_SHORT_EDGE"
        original = os.environ.get(key)
        runtime = None
        try:
            os.environ[key] = "360"
            runtime = StreamRuntime()
            w, h = runtime._cap_dimensions_for_performance(1920, 1080, include_depth=False)
            self.assertLessEqual(min(w, h), 360)
        finally:
            if runtime is not None:
                runtime.shutdown()
            if original is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = original

    def test_stale_main_event_pending_is_reposted(self):
        runtime = StreamRuntime()
        try:
            runtime._main_event_stall_s = 0.01
            runtime._event_state.pending = True
            runtime._event_state.pending_since = 1.0
            runtime._event_state.handling = False
            runtime._post_main_thread_event = lambda: runtime.diagnostics.increment("watchdog_reposts")

            import stream.runtime as runtime_module

            original_monotonic = runtime_module.time.monotonic
            runtime_module.time.monotonic = lambda: 2.0
            try:
                runtime._recover_stale_main_thread_event()
            finally:
                runtime_module.time.monotonic = original_monotonic

            self.assertFalse(runtime._event_state.pending)
            self.assertEqual(runtime.diagnostics.snapshot()["counters"].get("main_thread_event_stale_reposts"), 1)
            self.assertEqual(runtime.diagnostics.snapshot()["counters"].get("watchdog_reposts"), 1)
        finally:
            runtime.shutdown()


class ReadyAndGoodbyeSessionInstanceTests(unittest.TestCase):
    def test_extract_ready_peer_session_instance_prefers_flat_peer(self):
        token = StreamRuntime._extract_ready_peer_session_instance(
            {"peer": {"sessionInstanceId": "abc-123"}}
        )
        self.assertEqual(token, "abc-123")

    def test_extract_ready_peer_session_instance_falls_back_to_peer_by_role(self):
        token = StreamRuntime._extract_ready_peer_session_instance(
            {
                "peerByRole": {
                    "answerer": {"sessionInstanceId": "ios-token"},
                    "offerer": {"sessionInstanceId": "browser-token"},
                }
            }
        )
        self.assertEqual(token, "ios-token")

    def test_handle_goodbye_ignores_stale_session_instance(self):
        runtime = StreamRuntime()
        calls = []
        original_recovery = runtime._request_session_recovery
        try:
            runtime._last_peer_session_instance = "active-session"
            runtime._request_session_recovery = lambda reason, immediate=False: calls.append((reason, immediate)) or True
            runtime._handle_goodbye({"type": "goodbye", "sessionInstanceId": "old-session"})
            self.assertEqual(calls, [])
        finally:
            runtime._request_session_recovery = original_recovery
            runtime.shutdown()

    def test_poll_ready_state_triggers_recovery_on_session_instance_change(self):
        runtime = StreamRuntime()
        calls = []
        original_ready_state = runtime.signaling.ready_state
        original_recovery = runtime._request_session_recovery
        try:
            runtime._desired_running = True
            runtime.session.status.phase = SessionPhase.RUNNING
            runtime.session.status.signaling_url = "http://example.invalid"
            runtime.session.status.session_id = "session-a"
            runtime._last_ready_poll_ts = -100.0
            runtime._ready_state = type("Ready", (), {"ready": True, "raw": {"peer": {"sessionInstanceId": "old"}}})()
            runtime._last_peer_session_instance = "old"

            runtime.signaling.ready_state = lambda _u, _s, **_kwargs: type(
                "Ready", (), {"ready": True, "raw": {"peer": {"sessionInstanceId": "new"}}}
            )()
            runtime._request_session_recovery = (
                lambda reason, immediate=False: calls.append((reason, immediate)) or True
            )

            runtime._poll_ready_state()
            self.assertEqual(calls, [("ios_session_instance_changed", True)])
        finally:
            runtime.signaling.ready_state = original_ready_state
            runtime._request_session_recovery = original_recovery
            runtime.shutdown()

    def test_poll_ready_state_preconnect_ready_false_recovers_after_grace(self):
        runtime = StreamRuntime()
        calls = []
        original_ready_state = runtime.signaling.ready_state
        original_recovery = runtime._request_session_recovery
        try:
            runtime._desired_running = True
            runtime.session.status.phase = SessionPhase.RUNNING
            runtime.session.status.signaling_url = "http://example.invalid"
            runtime.session.status.session_id = "session-a"
            runtime._webrtc_connected_once = False
            runtime._webrtc_preconnect_ready_false_grace_s = 1.0
            runtime._last_ready_poll_ts = -100.0
            runtime._ready_state = type("Ready", (), {"ready": True, "raw": {"peer": {"sessionInstanceId": "old"}}})()
            runtime._last_peer_session_instance = "old"

            runtime.signaling.ready_state = lambda _u, _s, **_kwargs: type("Ready", (), {"ready": False, "raw": {}})()
            runtime._request_session_recovery = (
                lambda reason, immediate=False: calls.append((reason, immediate)) or True
            )

            import stream.runtime as runtime_module

            original_monotonic = runtime_module.time.monotonic
            clock = [10.0]
            runtime_module.time.monotonic = lambda: clock[0]
            try:
                runtime._poll_ready_state()
                clock[0] = 12.2
                runtime._poll_ready_state()
            finally:
                runtime_module.time.monotonic = original_monotonic

            self.assertEqual(calls, [("preconnect_ready_false", True)])
        finally:
            runtime.signaling.ready_state = original_ready_state
            runtime._request_session_recovery = original_recovery
            runtime.shutdown()


class ConfigApplyPolicyTests(unittest.TestCase):
    def test_noop_config_is_ignored(self):
        runtime = StreamRuntime()
        calls = []
        original = runtime.session.configure_session
        try:
            def _configure(cfg):
                calls.append((cfg.width, cfg.height, cfg.target_fps))
                runtime.session.config = cfg
                return True

            runtime.session.configure_session = _configure
            runtime._apply_stream_config({})
            self.assertEqual(calls, [])
        finally:
            runtime.session.configure_session = original
            runtime.shutdown()

    def test_duplicate_config_payload_is_debounced(self):
        runtime = StreamRuntime()
        calls = []
        original = runtime.session.configure_session
        try:
            def _configure(cfg):
                calls.append((cfg.width, cfg.height, cfg.target_fps))
                runtime.session.config = cfg
                return True

            runtime.session.configure_session = _configure
            runtime._apply_stream_config({"fps": 75, "resolution":"1080p"})
            runtime._apply_stream_config({"fps": 75, "resolution":"1080p"})
            self.assertEqual(len(calls), 1)
        finally:
            runtime.session.configure_session = original
            runtime.shutdown()


class DiagnosticsGaugeTests(unittest.TestCase):
    def test_gauges_are_exposed_in_snapshot(self):
        diag = StreamDiagnostics()
        diag.set_gauge("helper_rtt_ms", 24.5)
        diag.set_counter("frames", 12)

        snapshot = diag.snapshot()
        self.assertIn("gauges", snapshot)
        self.assertEqual(snapshot["counters"]["frames"], 12)
        self.assertAlmostEqual(snapshot["gauges"]["helper_rtt_ms"], 24.5)


if __name__ == "__main__":
    unittest.main()
