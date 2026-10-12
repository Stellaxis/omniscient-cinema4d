"""Run the requested native review reproductions against original build 33."""
import importlib.util
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('gate_tests', ROOT / 'test/test_stream_post_draw_gate.py')
tests = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tests)
source = subprocess.check_output(['git', '-C', str(ROOT), 'show',
                                 '55f5541:native/c4d_bridge/src/omniscient_c4d_bridge.cpp'], text=True)
with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
    binary = tests.compile_review_binary(shutil.which('clang++') or shutil.which('g++'), source, Path(directory))
    rows = []
    for case in ['suspension', 'cache_request', 'pending_execute', 'synchronous_read',
                 'sample_mismatch', 'draw_pass']:
        result = subprocess.run([str(binary), case], capture_output=True, text=True)
        assert result.returncode != 0, case + ' unexpectedly passed before the fix'
        rows.append(f'{case}: exit {result.returncode}\n{result.stderr}')
    log = '\n'.join(rows)
    (Path(__file__).parent / 'native-regressions-before.log').write_text(log)
    print(log)
