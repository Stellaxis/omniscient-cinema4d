"""Jitter-resistant p25 capture phase-lock for AR and joystick arrivals.

Ported from Blender add-on 3.3.0 (`OmniscientImporter/stream/helper_tick_timing.py`)
so C4D's capture pump aligns its frame deadline shortly after inbound pose
arrivals without disturbing fixed-phase cadence or creating catch-up bursts.
"""

from __future__ import annotations

from collections import deque
import math
import os
from typing import Deque, Optional, Tuple


TARGET_MARGIN_S = 0.0025
DEADBAND_S = 0.0012
MAX_STEP_S = 0.003
MAX_STEP_FRACTION = 0.12
MIN_FRESHNESS_S = 0.15
WINDOW_SIZE = 9
MIN_SMOOTH_SAMPLES = 3


def camera_phase_lock_enabled() -> bool:
    """Return True unless OMNI_CAMERA_PHASE_LOCK is explicitly disabled."""
    raw = str(os.environ.get("OMNI_CAMERA_PHASE_LOCK", "1") or "1").strip().lower()
    return raw not in {"0", "false", "off", "no"}


def wrap_phase_error(err: float, interval: float) -> float:
    """Wrap phase error (seconds) into (-interval/2, +interval/2]."""
    wrapped = err % interval
    if wrapped > (0.5 * interval):
        wrapped -= interval
    return wrapped


def _shift_phase_samples(samples: Deque[float], step: float, interval: float) -> None:
    if not samples or step == 0.0 or interval <= 0.0:
        return
    shifted = [wrap_phase_error(sample - step, interval) for sample in samples]
    samples.clear()
    samples.extend(shifted)


def _compute_raw_phase_error(
    *,
    now: float,
    deadline: float,
    interval: float,
    latest_pose_recv_mono: Optional[float],
    target_margin_s: float = TARGET_MARGIN_S,
) -> Tuple[Optional[float], Optional[float], bool]:
    if latest_pose_recv_mono is None:
        return None, None, True
    try:
        pose_recv = float(latest_pose_recv_mono)
        now_val = float(now)
        deadline_val = float(deadline)
        interval_val = float(interval)
    except (TypeError, ValueError):
        return None, None, False
    if (
        interval_val <= 0.0
        or not (
            math.isfinite(pose_recv)
            and math.isfinite(now_val)
            and math.isfinite(deadline_val)
            and math.isfinite(interval_val)
        )
    ):
        return None, None, False
    if pose_recv <= 0.0:
        return None, None, True

    pose_age = now_val - pose_recv
    max_pose_age = max(MIN_FRESHNESS_S, 3.0 * interval_val)
    if pose_age > max_pose_age:
        return None, None, True
    if pose_age < 0.0:
        return None, None, False

    raw_err = wrap_phase_error(pose_recv + float(target_margin_s) - deadline_val, interval_val)
    return raw_err, pose_recv, False


def _step_from_phase_error(
    phase_err: float,
    *,
    interval: float,
    deadband_s: float = DEADBAND_S,
) -> float:
    if abs(phase_err) <= float(deadband_s):
        return 0.0
    max_step = min(MAX_STEP_S, MAX_STEP_FRACTION * interval)
    if phase_err > max_step:
        return max_step
    if phase_err < -max_step:
        return -max_step
    return phase_err


class CapturePhaseLock:
    """Stateful p25 phase-lock slewer for C4D's capture pump clock."""

    def __init__(
        self,
        *,
        window_size: int = WINDOW_SIZE,
        target_margin_s: float = TARGET_MARGIN_S,
        deadband_s: float = DEADBAND_S,
    ):
        self._window_size = max(1, int(window_size))
        self._target_margin_s = float(target_margin_s)
        self._deadband_s = float(deadband_s)
        self._samples: Deque[float] = deque(maxlen=self._window_size)
        self._last_pose_recv_mono: Optional[float] = None
        self._last_interval_s: float = 0.0

    def reset(self) -> None:
        self._samples.clear()
        self._last_pose_recv_mono = None
        self._last_interval_s = 0.0

    def adjust_next_deadline(
        self,
        *,
        now: float,
        current_deadline: float,
        next_deadline: float,
        interval: float,
        latest_pose_recv_mono: Optional[float],
    ) -> float:
        """Return the phase-adjusted next deadline, bounded to prevent bursts."""
        if interval <= 0.0 or not camera_phase_lock_enabled():
            return next_deadline

        if self._last_interval_s != interval:
            self._samples.clear()
            self._last_pose_recv_mono = None
            self._last_interval_s = interval

        raw_err, pose_recv, should_clear = _compute_raw_phase_error(
            now=now,
            deadline=current_deadline,
            interval=interval,
            latest_pose_recv_mono=latest_pose_recv_mono,
            target_margin_s=self._target_margin_s,
        )
        if should_clear:
            self._samples.clear()
            self._last_pose_recv_mono = None
            return next_deadline
        if raw_err is None or pose_recv is None:
            return next_deadline
        if self._last_pose_recv_mono is not None and pose_recv == self._last_pose_recv_mono:
            return next_deadline

        self._samples.append(raw_err)
        self._last_pose_recv_mono = pose_recv

        if len(self._samples) >= MIN_SMOOTH_SAMPLES:
            ordered = sorted(self._samples)
            estimated_err = ordered[len(ordered) // 4]
        else:
            estimated_err = raw_err

        step = _step_from_phase_error(
            estimated_err,
            interval=float(interval),
            deadband_s=self._deadband_s,
        )
        if step == 0.0:
            return next_deadline

        min_next_deadline = now + 0.5 * interval
        if next_deadline < min_next_deadline:
            return next_deadline
        if next_deadline + step < min_next_deadline:
            step = min_next_deadline - next_deadline
        if step != 0.0:
            next_deadline += step
            _shift_phase_samples(self._samples, step, interval)
        return next_deadline
