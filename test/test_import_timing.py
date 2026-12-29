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
LIB = ROOT / "Omniscient/lib"


class Time(Fraction):
    def __new__(cls, frame, fps):
        assert type(frame) is int and type(fps) is int
        return super().__new__(cls, frame, fps)

    def GetFrame(self, fps):
        return round(self * fps)


@pytest.fixture
def importer(monkeypatch):
    monkeypatch.syspath_prepend(str(LIB))
    sdk = MagicMock(BaseTime=Time, DescLevel=lambda *args: args, DescID=lambda *args: args)
    sdk.utils.MatrixToHPB = lambda matrix: matrix.off
    with patch.dict(sys.modules, {"c4d": sdk, "OmniscientMessage": Mock(),
                                  "importerSettings": Mock(adjust_scale=lambda *args: nullcontext(True))}):
        for name in ("plugin_version", "cameraBaker", "videoBackground", "projectSettings",
                     "omniTiming", "omniscient_importer"):
            sys.modules.pop(name, None)
        return import_module("omniscient_importer")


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
    (29.97, 30, Fraction(30000, 1001), "29.97"),
    (59.94, 60, Fraction(60000, 1001), "60000/1001"),
    (23.976, 24, Fraction(24000, 1001), 24),
    (29.97, 30, Fraction(30000, 1001), 60),
    (24, 24, 24, 24),
    (25, 25, 25, None),
    (30, 30, 30, 30),
    (60, 60, 60, 60),
])
def test_long_import(importer, label, nominal, source, camera):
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
    assert shader[sdk.BITMAPSHADER_TIMING_FROM] == 0
    assert shader[sdk.BITMAPSHADER_TIMING_TO] == count - 1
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
