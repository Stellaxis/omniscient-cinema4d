"""Exercise native image ownership using real SDK-free Mach-O fixtures."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
LIB = ROOT / "Omniscient/lib"
sys.path.insert(0, str(LIB))
from stream.native_boundary import NativeCaptureBoundary


class NativeBindingGuardTests(unittest.TestCase):
    def test_exact_loaded_handle_is_tried_before_process_symbols(self):
        with tempfile.NamedTemporaryFile(suffix=".xlib") as file:
            calls = []

            def loaded(boundary, path):
                calls.append("loaded")
                boundary._loaded_path = path
                boundary._capture_fn = object()
                return True

            with mock.patch("stream.native_boundary._loaded_bridge_image_paths", return_value=[file.name]), \
                 mock.patch.object(NativeCaptureBoundary, "_collect_c4d_host_context", return_value={"plugin_registered": True}), \
                 mock.patch.object(NativeCaptureBoundary, "_try_bind_symbols_from_loaded_module", loaded), \
                 mock.patch.object(NativeCaptureBoundary, "_try_bind_symbols_from_process_image", side_effect=AssertionError("global binding used")):
                boundary = NativeCaptureBoundary(enabled=True, library_path=file.name)
            self.assertTrue(boundary.is_available())
            self.assertEqual(calls, ["loaded"])

    def test_image_inventory_failure_blocks_native_calls(self):
        loader = mock.Mock(side_effect=AssertionError("native loader used"))
        with tempfile.NamedTemporaryFile(suffix=".xlib") as file, \
             mock.patch("stream.native_boundary._loaded_bridge_image_paths", side_effect=RuntimeError("dyld unavailable")):
            boundary = NativeCaptureBoundary(enabled=True, library_path=file.name, cdll_loader=loader)
        self.assertFalse(boundary.is_available())
        self.assertIn("cannot verify loaded native bridge images", boundary.last_error())
        loader.assert_not_called()

    def test_unverifiable_exports_are_rejected_before_abi_call(self):
        library = mock.Mock()
        boundary = NativeCaptureBoundary(enabled=False)
        with mock.patch("stream.native_boundary._symbol_image_path", return_value=None):
            self.assertFalse(boundary._bind_symbols(library, expected_path="/tmp/intended.xlib"))
        library.OmniscientNative_GetAbiVersion.assert_not_called()
        self.assertIn("unverifiable image", boundary.last_error())


@unittest.skipUnless(sys.platform == "darwin" and shutil.which("clang"), "Mach-O fixtures require macOS clang")
class MachONativeBindingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory(prefix="c4d-native-ownership-")
        cls.root = Path(cls.folder.name)
        source = cls.root / "bridge.c"
        source.write_text(textwrap.dedent("""
            static int abi_calls = 0;
            int OmniscientNative_GetAbiVersion(void) { ++abi_calls; return 1; }
            int OmniscientNative_GetApiVersion(void) { return 2026100; }
            int OmniscientNative_IsReady(void) { return 1; }
            int OmniscientNative_CaptureViewportRGBA(void) { return -1; }
            int OmniscientNative_CaptureOffscreenRGBA(void) { return -38; }
            int Fixture_AbiCalls(void) { return abi_calls; }
        """))
        for name in ("old", "current"):
            folder = cls.root / name
            folder.mkdir()
            subprocess.run(["clang", "-dynamiclib", "-o", str(folder / "omniscient_c4d_bridge.xlib"), str(source)],
                           check=True, capture_output=True, text=True)

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    def run_fixture(self, code):
        # Separate processes prevent RTLD_GLOBAL/dyld fixtures leaking into other tests.
        setup = """
import ctypes, json, os, sys
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, sys.argv[1])
from stream.native_boundary import NativeCaptureBoundary, _loaded_bridge_image_paths, _symbol_image_path
old_path = str(Path(sys.argv[2]) / 'old/omniscient_c4d_bridge.xlib')
current_path = str(Path(sys.argv[2]) / 'current/omniscient_c4d_bridge.xlib')
old = ctypes.CDLL(old_path, mode=os.RTLD_GLOBAL | os.RTLD_NOW)
current = ctypes.CDLL(current_path, mode=os.RTLD_LOCAL | os.RTLD_NOW)
"""
        result = subprocess.run([sys.executable, "-c", setup + textwrap.dedent(code), str(LIB), str(self.root)],
                                text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def test_old_process_export_is_rejected_before_native_call(self):
        result = self.run_fixture("""
            boundary = NativeCaptureBoundary(enabled=False)
            assert not boundary._try_bind_symbols_from_process_image(current_path)
            assert not boundary.is_available()
            assert old.Fixture_AbiCalls() == 0
            assert current.Fixture_AbiCalls() == 0
            assert 'native symbol image mismatch' in boundary.last_error()
            print(json.dumps({'old_abi_calls': old.Fixture_AbiCalls(), 'current_abi_calls': current.Fixture_AbiCalls()}))
        """)
        self.assertEqual(result, {"old_abi_calls": 0, "current_abi_calls": 0})

    def test_exact_handle_and_symlink_bind_to_current_image(self):
        result = self.run_fixture("""
            alias = str(Path(current_path).parent / 'alias.xlib')
            os.symlink(current_path, alias)
            boundary = NativeCaptureBoundary(enabled=False)
            assert boundary._try_bind_symbols_from_loaded_module(alias), boundary.last_error()
            assert _symbol_image_path(boundary._capture_fn) == os.path.realpath(current_path)
            assert boundary._bound_from_loaded_module
            assert not boundary._bound_from_process_image
            assert old.Fixture_AbiCalls() == 0
            assert current.Fixture_AbiCalls() == 1
            print(json.dumps({'owner': _symbol_image_path(boundary._capture_fn)}))
        """)
        self.assertEqual(result["owner"], str((self.root / "current/omniscient_c4d_bridge.xlib").resolve()))

    def test_foreign_optional_export_rejects_entire_binding_before_abi(self):
        result = self.run_fixture("""
            library = SimpleNamespace(**{name: getattr(current, name) for name in (
                'OmniscientNative_GetAbiVersion', 'OmniscientNative_GetApiVersion',
                'OmniscientNative_IsReady', 'OmniscientNative_CaptureViewportRGBA')})
            library.OmniscientNative_CaptureOffscreenRGBA = old.OmniscientNative_CaptureOffscreenRGBA
            boundary = NativeCaptureBoundary(enabled=False)
            assert not boundary._bind_symbols(library, expected_path=current_path)
            assert 'CaptureOffscreenRGBA' in boundary.last_error()
            assert old.Fixture_AbiCalls() == 0
            assert current.Fixture_AbiCalls() == 0
            print(json.dumps({'current_abi_calls': current.Fixture_AbiCalls()}))
        """)
        self.assertEqual(result["current_abi_calls"], 0)

    def test_duplicate_dyld_images_block_constructor_without_native_calls(self):
        result = self.run_fixture("""
            images = _loaded_bridge_image_paths()
            assert set(images) == {os.path.realpath(old_path), os.path.realpath(current_path)}, images
            boundary = NativeCaptureBoundary(enabled=True, library_path=current_path)
            assert not boundary.is_available()
            assert 'multiple native bridge images loaded (2)' in boundary.last_error()
            assert boundary.snapshot()['loaded_bridge_images'] == images
            assert old.Fixture_AbiCalls() == 0
            assert current.Fixture_AbiCalls() == 0
            print(json.dumps({'image_count': len(images), 'current_abi_calls': current.Fixture_AbiCalls()}))
        """)
        self.assertEqual(result, {"image_count": 2, "current_abi_calls": 0})


if __name__ == "__main__":
    unittest.main()
