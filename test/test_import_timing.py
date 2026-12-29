"""Exercise the importer and bake loop without a licensed Cinema 4D process."""

from contextlib import nullcontext
from fractions import Fraction
from importlib import import_module
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, mock_open, patch

import pytest


ROOT = Path(__file__).resolve().parents[1]
LIB = ROOT / "OmniscientImporter/lib"


RAW_23976 = 23.976024627685547


class Time(Fraction):
    def __new__(cls, frame, fps):
        assert type(frame) is int and type(fps) is int
        return super().__new__(cls, frame, fps)

    def GetFrame(self, fps):
        return round(self * fps)


@pytest.fixture
def modules(monkeypatch):
    monkeypatch.syspath_prepend(str(LIB))
    sdk = MagicMock(BaseTime=Time, DescLevel=lambda *args: args, DescID=lambda *args: args)
    sdk.utils.MatrixToHPB = lambda matrix: matrix.off
    with patch.dict(sys.modules, {"c4d": sdk, "OmniscientMessage": Mock(),
                                  "importerSettings": Mock(adjust_scale=lambda *args: nullcontext(True))}):
        for name in ("plugin_version", "cameraBaker", "videoBackground", "projectSettings",
                     "omniTiming", "OmniscientImporter"):
            sys.modules.pop(name, None)
        return import_module("OmniscientImporter"), import_module("videoBackground")


@pytest.fixture
def importer(modules):
    return modules[0]


@pytest.mark.parametrize("movie, declared, expected", [
    (24.0, "23.976", Fraction(24000, 1001)),
    (29.97002983, 30, Fraction(30000, 1001)),
    (None, "60000/1001", Fraction(60000, 1001)),
    (0, 25, 25),
    (25, 29.97, 25),
    (23.98, 24, Fraction(2398, 100)),
    ("nan", None, None),
    (0.1, "1/0", None),
])
def test_video_metadata(importer, movie, declared, expected):
    assert importer.video_rate(movie, declared) == expected


@pytest.mark.parametrize("label, nominal, source, camera", [
    (23.976, 24, Fraction(24000, 1001), None),
    (RAW_23976, 24, Fraction(24000, 1001), None),
    (29.97, 30, Fraction(30000, 1001), "29.97"),
    (59.94, 60, Fraction(60000, 1001), "60000/1001"),
    (23.976, 24, Fraction(24000, 1001), 24),
    (29.97, 30, Fraction(30000, 1001), 60),
    (24, 24, 24, 24),
    (25, 25, 25, None),
    (30, 30, 30, 30),
    (60, 60, 60, 60),
])
def test_long_import(importer, movie, label, nominal, source, camera):
    count = 3003
    sdk = importer.c4d
    doc = Mock()
    doc.GetFps.return_value = 25
    render = {sdk.RDATA_FRAMERATE_SYNC_WITH_PROJECT: True}
    doc.GetActiveRenderData.return_value = render
    doc.GetActiveBaseDraw.return_value = MagicMock()
    shader = {"type": "bitmap"}
    sdk.BaseShader.return_value = shader
    loader = sdk.bitmaps.MovieLoader.return_value
    loader.GetInfo.return_value = (count, float(label))
    loader.frames = [0] + [i % 256 for i in range(count)]

    def set_fps(fps):
        assert type(fps) is int
        doc.GetFps.return_value = fps

    doc.SetFps.side_effect = set_fps
    for name in ("MinTime", "MaxTime", "Time"):
        setter, getter = getattr(doc, "Set" + name), getattr(doc, "Get" + name)
        setter.side_effect = lambda value, getter=getter: setattr(getter, "return_value", value)

    # Model Alembic playback from elapsed seconds after the one-frame offset.
    abc = MagicMock()
    abc.GetType.return_value = 1028083
    settings = {}
    abc.__setitem__.side_effect = settings.__setitem__
    doc.GetObjects.side_effect = [[], [abc]]
    sample_rate = camera if isinstance(camera, int) else source
    samples = []

    def evaluate(*args):
        elapsed = doc.GetTime() - settings[sdk.ALEMBIC_ANIMATION_OFFSET]
        sample = float(elapsed) * settings[sdk.ALEMBIC_ANIMATION_SPEED] * float(sample_rate)
        samples.append(sample)
        abc.GetMg.return_value = SimpleNamespace(off=(sample,) * 3)

    doc.ExecutePasses.side_effect = evaluate

    class Curve:
        def __init__(self):
            self.keys = []
            tracks.append(self.keys)

        def AddKey(self, time):
            key = SimpleNamespace(SetValue=lambda curve, value: self.keys.append((time, value)),
                                  SetInterpolation=lambda *_: None)
            return {"key": key, "nidx": len(self.keys)}

        def SetKeyDefault(self, doc, index):
            pass

    tracks = []
    sdk.CTrack.side_effect = lambda *_: SimpleNamespace(GetCurve=Curve)
    data = {"video": {"relative_path": "plate.mov", "fps": label},
            "camera": {"relative_path": "camera.abc"}}
    if camera is not None:
        data["camera"]["fps"] = camera
    with patch("builtins.open", mock_open(read_data=json.dumps({"data": data}))), \
            patch.object(importer.os.path, "isfile", return_value=True):
        importer.import_omni_file(doc, "shot.omni")

    loader.GetInfo.assert_called_once()
    abc.Remove.assert_called_once()
    assert doc.GetFps() == nominal
    assert doc.GetMinTime() == doc.GetTime() == shader[sdk.BITMAPSHADER_TIMING_RANGEFROM] == Time(1, nominal)
    assert doc.GetMaxTime() == shader[sdk.BITMAPSHADER_TIMING_RANGETO] == Time(count, nominal)
    doc.SetLoopMinTime.assert_called_once_with(doc.GetMinTime())
    doc.SetLoopMaxTime.assert_called_once_with(doc.GetMaxTime())
    assert shader[sdk.BITMAPSHADER_TIMING_TIMING] == sdk.BITMAPSHADER_TIMING_TIMING_AREA
    offset = int(label == RAW_23976)
    assert shader[sdk.BITMAPSHADER_TIMING_FROM] == offset
    assert shader[sdk.BITMAPSHADER_TIMING_TO] == count - 1 + offset
    assert shader[sdk.BITMAPSHADER_TIMING_FPS] == render[sdk.RDATA_FRAMERATE] == float(source)
    assert render[sdk.RDATA_FRAMERATE_SYNC_WITH_PROJECT] is (source == nominal)
    assert samples == pytest.approx(list(range(count)), rel=0, abs=1e-9)
    assert len(tracks) == 6
    expected = [(Time(i + 1, nominal), sample) for i, sample in enumerate(samples)]
    for track in tracks:
        assert track == expected


def test_pre_2025_render_settings(importer):
    del importer.c4d.RDATA_FRAMERATE_SYNC_WITH_PROJECT
    doc = Mock()
    render = {}
    doc.GetActiveRenderData.return_value = render
    importer.update_project_settings(doc, 1920, 1080, Fraction(24000, 1001))
    assert render[importer.c4d.RDATA_FRAMERATE] == 24000 / 1001


class ReusedBitmap:
    """Only the final pixel changes. Read mutates this same buffer every time."""
    def GetBw(self):
        return 2

    def GetBh(self):
        return 3

    def GetPixelCnt(self, x, y, width, row, stride, mode, flags):
        row[:] = bytes(6)
        if y == 2:
            row[-1] = self.value


@pytest.fixture
def movie(modules, monkeypatch):
    importer, video = modules
    monkeypatch.setattr(sys, "platform", "darwin")
    sdk = importer.c4d
    sdk.IMAGERESULT_OK = 1
    sdk.IMAGERESULT_MISC_ERROR = -6
    loader = sdk.bitmaps.MovieLoader.return_value
    loader.Open.return_value = True
    loader.GetInfo.return_value = (4, RAW_23976)
    loader.frames = [0, 0, 1, 2, 3]
    bitmap = ReusedBitmap()

    def read(index):
        if index >= len(loader.frames):
            return -6, None
        bitmap.value = loader.frames[index]
        return 1, bitmap

    loader.Read.side_effect = read
    return video, loader


def test_movie_metadata_compatibility(movie):
    video, loader = movie
    assert video.get_movie_info("plate.mov") == (4, RAW_23976)
    loader.Read.assert_not_called()
    loader.Close.assert_called_once()


@pytest.mark.parametrize("rate", [
    24000 / 1001, 23.976018905640, 23.976, 23.977, 24, 25,
    29.970029830933, 59.940059661865, None,
])
def test_unaffected_rates_skip_decode(movie, rate):
    video, loader = movie
    assert video.detect_movie_frame_offset(loader, 4, rate) == 0
    loader.Read.assert_not_called()


@pytest.mark.parametrize("platform, count", [("win32", 4), ("darwin", 1), ("darwin", 0)])
def test_skip_windows_and_short_clips(movie, monkeypatch, platform, count):
    video, loader = movie
    monkeypatch.setattr(sys, "platform", platform)
    assert video.detect_movie_frame_offset(loader, count, RAW_23976) == 0
    loader.Read.assert_not_called()


@pytest.mark.parametrize("count, frames, expected", [
    (4, [0, 0, 1, 2, 3], 1),
    (2, [0, 0, 1], 1),
    (4, [0, 1, 2, 3, 3], 0),  # Reused buffer, extra index, no leading repeat
    (4, [0, 1, 2, 3], 0),     # Fixed decoder
    (4, [0, 0, 2, 3], 0),     # Genuine repeated opening
    (4, [0, 0, 1, 2, 3, 3], 0),  # Decoder clamps past end
    (8, [0, 0, 0, 0, 1, 2, 0, 0, 0], 1),  # Black at both ends
    (8, [0, 0, 0, 1, 2, 0, 0, 0], 0),
])
def test_decoder_boundaries(movie, count, frames, expected):
    video, loader = movie
    loader.frames = frames
    assert video.detect_movie_frame_offset(loader, count, RAW_23976) == expected


@pytest.mark.parametrize("index, result", [
    (0, (1, None)), (1, (-4, None)), (4, (1, None)), (4, (-4, ReusedBitmap())),
    (5, (-8, None)), (5, (-6, ReusedBitmap())),
])
def test_inconclusive_read(movie, index, result):
    video, loader = movie
    read = loader.Read.side_effect
    loader.Read.side_effect = lambda i: result if i == index else read(i)
    assert video.detect_movie_frame_offset(loader, 4, RAW_23976) == 0


def test_probe_exception_preserves_metadata(movie):
    video, loader = movie
    loader.Read.side_effect = RuntimeError("decoder unavailable")
    assert video.get_movie_info("plate.mov", include_offset=True) == (4, RAW_23976, 0)
    loader.Close.assert_called_once()


def test_movie_open_failure(movie):
    video, loader = movie
    loader.Open.return_value = False
    assert video.get_movie_info("missing.mov", include_offset=True) is None
    loader.Read.assert_not_called()
    loader.GetInfo.assert_not_called()


def test_shader_preserves_document_range(movie):
    video, loader = movie
    sdk = video.c4d
    doc = Mock()
    doc.GetFps.return_value = 24
    shader = {}
    video.calculate_and_set_frame_range(shader, "plate.mov", doc)
    assert shader[sdk.BITMAPSHADER_TIMING_RANGEFROM] == Time(1, 24)
    assert shader[sdk.BITMAPSHADER_TIMING_RANGETO] == Time(4, 24)
    assert shader[sdk.BITMAPSHADER_TIMING_FROM] == 1
    assert shader[sdk.BITMAPSHADER_TIMING_TO] == 4
    loader.Close.assert_called_once()
