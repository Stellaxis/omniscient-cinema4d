"""C4D timeline metadata understood by the current and legacy iOS receivers."""

from __future__ import annotations

import bisect
import json
from typing import Any, Dict, Iterable, List, Sequence


PROTOCOL_VERSION = 1
MAX_PACKET_BYTES = 8 * 1024
LEGACY_FRAME_LIMIT = 128


def compact_ranges(frames: Iterable[int]) -> List[List[int]]:
    result: List[List[int]] = []
    for frame in sorted(set(int(value) for value in frames)):
        if result and frame == result[-1][1] + 1:
            result[-1][1] = frame
        else:
            result.append([frame, frame])
    return result


def _window(items: Sequence[Any], frame: int, limit: int, ranges: bool = False) -> List[Any]:
    if len(items) <= limit:
        return list(items)
    positions = [item[1] for item in items] if ranges else items
    center = bisect.bisect_left(positions, frame)
    count = max(0, limit - 2)
    start = min(max(1, center - count // 2), len(items) - count - 1)
    return [items[0], *items[start:start + count], items[-1]]


def timeline_payload(state: Dict[str, Any], frames: Iterable[int], transform_frames: Iterable[int]) -> Dict[str, Any]:
    """Bound fragmented metadata explicitly; retain dense long takes exactly."""
    keys = sorted(set(int(value) for value in frames))
    transforms = sorted(set(int(value) for value in transform_frames))
    frame = int(state.get("frame", 0))
    key_ranges = compact_ranges(keys)
    transform_ranges = compact_ranges(transforms)
    payload = dict(state)
    payload.update({
        "keyframes": _window(keys, frame, LEGACY_FRAME_LIMIT),
        "camera_transform_keyframe_frames": _window(transforms, frame, LEGACY_FRAME_LIMIT),
        "keyframe_count": len(keys),
        "camera_transform_keyframe_count": len(transforms),
        "camera_transform_animation": bool(transforms),
        "camera_transform_keyframe": frame in transforms,
        "camera_transform_playback_authority": bool(
            payload.get("playing") and not payload.get("recording")
            and frame in transforms and frame + 1 in transforms
        ),
    })
    limit = 512
    while True:
        payload.update({
            "keyframe_ranges": _window(key_ranges, frame, limit, ranges=True),
            "camera_transform_keyframe_ranges": _window(transform_ranges, frame, limit, ranges=True),
            "keyframe_ranges_complete": len(key_ranges) <= limit,
            "camera_transform_keyframe_ranges_complete": len(transform_ranges) <= limit,
        })
        # Leave room for type, sequence, capability and capture state added by runtime.
        if len(json.dumps(payload, separators=(",", ":")).encode("utf-8")) <= MAX_PACKET_BYTES - 512:
            return payload
        if limit == 2:
            raise ValueError("Timeline state exceeds the local transport budget")
        limit = max(2, limit // 2)
