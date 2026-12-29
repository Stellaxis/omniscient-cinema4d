"""Frame rates used by the .omni importer, independent of the C4D SDK."""

from fractions import Fraction


_NTSC_RATES = tuple(Fraction(n, 1001) for n in (24000, 30000, 60000))


def frame_rate(value):
    """Accept numeric metadata, decimal labels and ratios such as '24000/1001'."""
    try:
        rate = Fraction(str(value))
    except (ValueError, ZeroDivisionError):
        return None
    if not 1 <= rate <= 2500:  # Cinema 4D project FPS limits
        return None
    for ntsc in _NTSC_RATES:
        # Covers the three-decimal labels and MovieLoader's float noise.
        if abs(rate - ntsc) < Fraction(1, 10000):
            return ntsc
    return rate


def video_rate(movie_fps, declared_fps):
    """Prefer the plate, recovering NTSC when a loader reports only nominal FPS."""
    movie = frame_rate(movie_fps)
    declared = frame_rate(declared_fps)
    if declared in _NTSC_RATES and movie == round(declared):
        return declared
    return movie or declared
