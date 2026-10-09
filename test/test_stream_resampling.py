"""Exercise the production native filter without requiring a C4D SDK."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class NativeResamplingTests(unittest.TestCase):
    def test_pixel_phase_crop_interpolation_and_padding(self):
        compiler = shutil.which('clang++') or shutil.which('g++')
        if not compiler:
            self.skipTest('No C++ compiler available')
        with tempfile.TemporaryDirectory(prefix='c4d-resampling-test-') as folder:
            binary = Path(folder) / 'resampling'
            subprocess.run([compiler, '-std=c++17', '-O3', '-Wall', '-Wextra', '-Werror',
                            str(ROOT / 'test/native_rgba_resampling.cpp'), '-o', str(binary)], check=True)
            result = subprocess.run([str(binary)], check=True, capture_output=True, text=True)
            self.assertIn('RGBA filter checks passed', result.stdout)
            print(result.stdout.strip())


if __name__ == '__main__':
    unittest.main()
