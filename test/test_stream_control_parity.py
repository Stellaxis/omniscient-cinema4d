"""Blender-parity regressions for stalled live controls and recording coverage."""
from unittest.mock import patch

import pytest

import test_stream_ar_controls as ar
import test_stream_m5 as recording
from stream.c4d_actions import C4DActions


def test_one_second_stall_keeps_latest_focal_per_barrier_and_keys_the_take():
    api = recording.ViewportModeTests._FakeC4D()
    doc = api.documents.GetActiveDocument()
    actions = C4DActions()
    emitted = []
    actions.state_callback = lambda kind, payload: emitted.append((kind, payload))
    with patch('stream.c4d_actions.c4d', api):
        with patch('stream.c4d_actions.time.monotonic', return_value=100):
            actions.dispatch('camera_record', {'action': 'start'})
            actions.action_queue.drain()
            for mm in range(24, 124):
                actions.dispatch('focal_length', {'mm': mm})
                actions.dispatch('cam_fps', {'move': [1, 0, 0], 'dt': 1 / 60})
                actions.dispatch('cam_motion', {'originId': 1, 'motionSeq': mm,
                    'viewMatrix': ar.view(), 'deltaTranslation': [.01, 0, 0]})
            # Seal the first focal slot without changing record ownership.
            actions.dispatch('config', {})
        with patch('stream.c4d_actions.time.monotonic', return_value=101):
            for mm in range(124, 224):
                actions.dispatch('focal_length', {'mm': mm})
            doc._current_frame = 40  # 30-frame gap while the main thread stalled.
            actions.queue_recording_tick()
            assert actions.action_queue.size() == 5
            actions.action_queue.drain()
    assert [p['mm'] for kind, p in emitted if kind == 'focal_length'] == [123, 223]
    cam = doc.SearchObject('OmniscientCamera')
    assert len(cam.tracks) == 6
    for track in cam.tracks.values():
        assert set(range(10, 41)) <= set(track.GetCurve().values)
    assert actions._record_playback_frame_gap_total == 0
    assert actions._fps_applied_samples == actions._ar_applied_samples == 0


def test_live_slot_does_not_accumulate_expired_ar_deltas_during_stall():
    actions = C4DActions()
    actions._timeline_recording = actions._timeline_playing = True
    for index in range(61):
        with patch('stream.c4d_actions.time.monotonic', return_value=100 + index / 60):
            actions.dispatch('cam_motion', {'originId': 1, 'motionSeq': index + 1,
                                           'deltaTranslation': [1, 0, 0]})
    assert actions.action_queue.size() == 1
    assert actions._coalesced_payloads['cam_motion']['deltaTranslation'] == [16, 0, 0]


def test_coalescing_override_cannot_queue_or_replay_expired_live_fps():
    actions, cam, api = ar.ARControlCompositionTests().fixture()
    actions._coalesce_camera_controls = False
    before = ar.Vector(cam.matrix.off)
    with patch('stream.c4d_actions.c4d', api):
        with patch('stream.c4d_actions.time.monotonic', return_value=100):
            for _ in range(100):
                actions.dispatch('cam_fps', {'move': [1, 0, 0], 'dt': 1 / 60})
        assert actions.action_queue.size() == 1
        with patch('stream.c4d_actions.time.monotonic', return_value=101):
            actions.action_queue.drain()
    assert (cam.matrix.off - before).GetLength() == 0
    assert actions._fps_applied_samples == 0


@pytest.mark.parametrize('speeds,expected_m', [([1] * 12, .2), ([1] * 6 + [2] * 6, .3)])
def test_fps_burst_preserves_each_packet_duration_and_speed(speeds, expected_m):
    actions, cam, api = ar.ARControlCompositionTests().fixture()
    baseline, baseline_cam, baseline_api = ar.ARControlCompositionTests().fixture()
    before = ar.Vector(cam.matrix.off)
    distance = 0.0
    for index, speed in enumerate(speeds):
        with patch('stream.c4d_actions.c4d', baseline_api), patch(
                'stream.c4d_actions.time.monotonic', return_value=100 + index / 60):
            previous = ar.Vector(baseline_cam.matrix.off)
            baseline.dispatch('cam_fps', {'move': [1, 0, 0], 'look': [1, 0],
                'dt': 1 / 60, 'moveSpeed': speed, 'lookSpeed': speed, 'viewportInputMode': 'joystick'})
            baseline.action_queue.drain()
            distance += (baseline_cam.matrix.off - previous).GetLength() / 100
    with patch('stream.c4d_actions.c4d', api):
        for index, speed in enumerate(speeds):
            with patch('stream.c4d_actions.time.monotonic', return_value=100 + index / 60):
                actions.dispatch('cam_fps', {'move': [1, 0, 0], 'look': [1, 0],
                    'dt': 1 / 60, 'moveSpeed': speed, 'lookSpeed': speed, 'viewportInputMode': 'joystick'})
        assert actions.action_queue.size() == 1
        with patch('stream.c4d_actions.time.monotonic', return_value=100.2):
            actions.action_queue.drain()
    # Frozen camera_control_tick.py:657-677 selects remote dt per viewport
    # packet; fixed translation is move * move_speed * dt (751-752).
    # Movement while turning follows a curved path. Keep the constant-speed
    # integral equality and require the burst's final pose to match that path.
    assert distance == pytest.approx(expected_m)
    assert (cam.matrix.off - baseline_cam.matrix.off).GetLength() < 1e-8
    assert (cam.matrix.off - before).GetLength() > 0
    assert ar.hpb(cam.matrix).x == pytest.approx(expected_m)
    assert actions._fps_applied_samples == len(speeds)


def test_touch_burst_integrates_remote_dt_once_with_its_blender_gain():
    actions, cam, api = ar.ARControlCompositionTests().fixture()
    baseline, baseline_cam, baseline_api = ar.ARControlCompositionTests().fixture()
    with patch('stream.c4d_actions.c4d', baseline_api), patch('stream.c4d_actions.time.monotonic', return_value=100):
        baseline.dispatch('cam_fps', {'move': [1, 0, 0], 'look': [0, 0],
            'dt': .1, 'moveSpeed': 99, 'viewportInputMode': 'touch'})
        baseline.action_queue.drain()
    before = ar.Vector(cam.matrix.off)
    with patch('stream.c4d_actions.c4d', api):
        for index in range(6):
            with patch('stream.c4d_actions.time.monotonic', return_value=100 + index / 60):
                actions.dispatch('cam_fps', {'move': [1, 0, 0], 'look': [0, 0],
                    'dt': 1 / 60, 'moveSpeed': index + 1, 'viewportInputMode': 'touch'})
        with patch('stream.c4d_actions.time.monotonic', return_value=100.1):
            actions.action_queue.drain()
            once = ar.Vector(cam.matrix.off)
            actions.action_queue.drain()
    assert (cam.matrix.off - baseline_cam.matrix.off).GetLength() < 1e-6
    assert (once - before).GetLength() > 0
    assert (cam.matrix.off - once).GetLength() == 0
