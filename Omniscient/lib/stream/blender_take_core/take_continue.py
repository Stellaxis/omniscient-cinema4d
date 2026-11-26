# Vendored verbatim from omniscient-blender-private (4e14396d20681e3d9cd306effb083e364e74393b)
# Source: OmniscientImporter/stream/take_continue.py
# Do not modify the math below this header.
"""Pure frame-range splice and independent recording-segment replay.

Keep each segment's full raw context: delta motion and framing snapshots before
an overwritten range are needed to decode the surviving tail correctly.
"""


def splice_keys(previous, incoming, start, end):
    """Rows begin with a frame; replace the inclusive punch-in range."""
    return sorted([row for row in previous if not start <= row[0] <= end] +
                  [row for row in incoming if start <= row[0] <= end], key=lambda row: row[0])


def splice_archive(previous, settings, frame_start, incoming, incoming_settings, start, end):
    segments = list(previous.get('segments', [dict(archive=previous, settings=settings,
                    start=frame_start, end=None)]))
    segments.append(dict(archive=incoming, settings=incoming_settings, start=start, end=end))
    return segments


def replay_segments(segments, decode):
    """Decode each recording in its own basis, then punch in by timeline frame."""
    rows = []
    for segment in segments:
        incoming = decode(segment['archive'], segment['settings'], segment['start'])
        # Epoch subtraction can put an exact recorded frame a few ULPs
        # beyond the punch boundary. Blender stores frame coordinates as floats.
        incoming = [(round(row[0]) if abs(row[0] - round(row[0])) < 1e-5 else row[0],
                     *row[1:]) for row in incoming]
        end = segment['end']
        if end is None:
            rows = incoming
        else:
            rows = splice_keys(rows, incoming, segment['start'], end)
    return rows
