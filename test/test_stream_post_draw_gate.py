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
