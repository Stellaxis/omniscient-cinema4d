import os
import sys
import unittest
from collections import deque


REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
LIB_ROOT = os.path.join(REPO_ROOT, "OmniscientImporter", "lib")
if LIB_ROOT not in sys.path:
    sys.path.insert(0, LIB_ROOT)

from stream.diagnostics import StreamDiagnostics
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


class RuntimeDefaultsTests(unittest.TestCase):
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
