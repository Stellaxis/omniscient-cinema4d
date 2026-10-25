"""Exercise the production native selector with live host-list stand-ins."""
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'Omniscient/lib'))
from stream.viewport_capture import ViewportCapture
from test_stream_post_draw_gate import function_body


def test_native_view_binding_and_fallback(tmp_path):
    compiler = shutil.which('clang++') or shutil.which('g++')
    if not compiler:
        pytest.skip('No C++ compiler available')
    source = (Path(__file__).resolve().parents[1] /
              'native/c4d_bridge/src/omniscient_c4d_bridge.cpp').read_text()
    selector = function_body(source, 'BaseDraw* ResolveActiveBaseDraw(')
    fixture = r'''
#include <atomic>
#include <cassert>
#include <mutex>
#include <vector>
using UInt32 = unsigned; using Int32 = int; using Float = double;
struct BaseDraw {
 bool open = true;
 bool IsUvViewport() { return false; }
 void* GetEditorWindow() { return open ? this : nullptr; }
 int GetFrameScreen(Float* l, Float* t, Float* r, Float* b, Float*) {
  *l = *t = 0; *r = *b = 100; return 1;
 }
};
struct BaseDocument {
 std::vector<BaseDraw*> views; BaseDraw* active;
 BaseDraw* GetActiveBaseDraw() { return active; }
 int GetBaseDrawCount() { return views.size(); }
 BaseDraw* GetBaseDraw(int i) { return views[i]; }
};
struct CapturePose {};
std::atomic<bool> g_captureEnabled{true};
std::atomic<BaseDocument*> g_boundDocument{nullptr}; std::atomic<BaseDraw*> g_boundView{nullptr};
std::mutex g_captureCacheMutex;
std::vector<int> g_captureCacheRgba;
CapturePose g_captureCachePose;
'''
    main = r'''
int main() {
 BaseDraw a, b, panel;
 BaseDocument doc{{&a, &b, &panel}, &a};
 assert(ResolveActiveBaseDraw(&doc) == &a);
 doc.active = &b;
 assert(ResolveActiveBaseDraw(&doc) == &a); // activation stays bound
 doc.views.erase(doc.views.begin()); // layout removed bound view
 g_captureCacheRgba = {1};
 assert(ResolveActiveBaseDraw(&doc) == &b);
 assert(g_captureCacheRgba.empty());
 g_boundView = &panel; doc.active = &panel;
 panel.open = false; // closed panel can remain in the host list
 g_captureCacheRgba = {1};
 assert(ResolveActiveBaseDraw(&doc) == &b); // first usable; active unusable
 assert(g_captureCacheRgba.empty());
 BaseDocument next{{&a}, &a};
 assert(ResolveActiveBaseDraw(&next) == &a); // closed document -> new document
 g_captureEnabled = false; next.views.push_back(&b); next.active = &b;
 assert(ResolveActiveBaseDraw(&next) == &b);
}
'''
    path = tmp_path / 'binding.cpp'
    path.write_text(fixture + selector + main)
    binary = tmp_path / 'binding'
    subprocess.run([compiler, '-std=c++17', '-Wall', '-Wextra', '-Werror', str(path), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)


def test_closed_document_wrapper_rebinds_without_stopping_capture():
    class ClosedDocument:
        def __ne__(self, other):
            raise ReferenceError('the object is not alive')

    capture = ViewportCapture()
    capture._running = True
    capture._capture_document = ClosedDocument()
    capture._native_document_identity = 123
    capture._native_boundary = Mock(last_capture_rc=Mock(return_value=-11))
    capture._capture_rgba_bitmap = Mock(return_value=None)
    current = object()
    def native_read(*_args):
        assert capture._capture_document is current
        assert capture._native_document_identity is None
        assert capture.is_running()
        return None
    capture._capture_rgba_native = Mock(side_effect=native_read)
    api = SimpleNamespace(documents=SimpleNamespace(GetActiveDocument=lambda: current))
    with patch.dict(sys.modules, c4d=api):
        capture._capture_frame()
        capture._capture_frame()
    assert capture._capture_rgba_native.call_count == 2
    capture._native_boundary.reset_capture_cache.assert_called_once()
    assert capture.is_running()
