"""Table-driven production gate checks without the Cinema 4D SDK."""
from pathlib import Path
import shutil
import subprocess

import pytest


def test_post_draw_gate(tmp_path):
    compiler = shutil.which('clang++') or shutil.which('g++')
    if not compiler:
        pytest.skip('No C++ compiler available')
    binary = tmp_path / 'post-draw-gate'
    subprocess.run([compiler, '-std=c++17', '-O2', '-Wall', '-Wextra', '-Werror',
                    str(Path(__file__).with_name('native_post_draw_gate.cpp')), '-o', str(binary)], check=True)
    result = subprocess.run([str(binary)], check=True, capture_output=True, text=True)
    assert 'Post-draw gate checks passed' in result.stdout


def function_body(source, signature):
    start = source.index(signature)
    opening = source.index('{', start)
    depth = 1
    end = opening + 1
    while depth:
        depth += (source[end] == '{') - (source[end] == '}')
        end += 1
    return source[start:end]


@pytest.fixture(scope='module')
def native_review_binary(tmp_path_factory):
    compiler = shutil.which('clang++') or shutil.which('g++')
    if not compiler:
        pytest.skip('No C++ compiler available')
    root = Path(__file__).resolve().parents[1]
    source = (root / 'native/c4d_bridge/src/omniscient_c4d_bridge.cpp').read_text()
    return compile_review_binary(compiler, source, tmp_path_factory.mktemp('native-review'))


def compile_review_binary(compiler, source, directory):
    root = Path(__file__).resolve().parents[1]
    functions = '\n'.join(function_body(source, signature) for signature in (
        'Bool UpdateSceneHookCacheFromDraw(', 'Bool TryPostDrawPublish('))
    draw = function_body(source, 'virtual Bool Draw(BaseSceneHook*').replace(' override', '')
    # Real callback wrapper, with only its old host callback body stubbed out.
    functions += '\nstruct TestHook {\n' + draw + '''
        Bool DrawOriginal(BaseSceneHook*, BaseDocument*, BaseDraw*, BaseDrawHelp*,
                          BaseThread*, SCENEHOOKDRAW) { ++g_scenehookDrawSerial; return true; }
    };\n'''
    (directory / 'bridge_under_test.h').write_text(functions)
    binary = directory / 'review'
    subprocess.run([compiler, '-std=c++17', '-O0', '-pthread',
                    '-I', str(directory), '-I', str(root / 'native/c4d_bridge/include'),
                    str(root / 'test/native_post_draw_regressions.cpp'), '-o', str(binary)], check=True)
    return binary


@pytest.mark.parametrize('case', ['suspension', 'cache_request', 'pending_execute',
                                 'synchronous_read', 'sample_mismatch', 'draw_pass'])
def test_native_review_reproductions(native_review_binary, case):
    subprocess.run([str(native_review_binary), case], check=True, capture_output=True, text=True)
