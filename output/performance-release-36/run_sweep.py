"""Reproduce the build-36 GUI-only delta sweep using the sealed archive."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
OUT = Path(__file__).resolve().parent
ARCHIVE = OUT / 'Omniscient_c4d_v1.0.2-macos-arm64-stream.zip'
MODES = [('off', {}), ('post35', {'OMNISCIENT_C4D_POST_DRAW_PUBLISH': '1'})]
MODES += [('delta' + str(delta), {'OMNISCIENT_C4D_DEFERRED_READ_MS': str(delta)})
          for delta in (0, 6, 10, 14, 18)]
MODES += [('double0', {'OMNISCIENT_C4D_DEFERRED_READ_MS': '0', 'OMNISCIENT_C4D_DEFERRED_DOUBLE_READ': '1'})]
PREFIX = 'final'
KEYS = ('OMNISCIENT_C4D_POST_DRAW_PUBLISH', 'OMNISCIENT_C4D_DEFERRED_READ_MS',
        'OMNISCIENT_C4D_DEFERRED_DOUBLE_READ')
runs = []
for mode, flags in MODES:
    for motion in ('stationary', 'moving'):
        destination = OUT / (PREFIX + '-' + mode + '-' + motion)
        if (destination / 'summary.json').exists():
            raise RuntimeError('Refusing to overwrite retained smoke: ' + str(destination))
        env = {key: value for key, value in os.environ.items() if key not in KEYS}
        env.update(flags, PYTHONDONTWRITEBYTECODE='1')
        command = [sys.executable, 'scripts/latency/run_c4d_frame_latency.py', '--archive',
                   str(ARCHIVE.relative_to(ROOT)), '--preflight-only', '--output-dir',
                   str(destination.relative_to(ROOT)), '--sandbox-root', 'output/s36',
                   '--maya-root', '/Users/raphael/Documents/GitHub/Omniscient/omniscient-maya',
                   '--host-ip', '127.0.0.1']
        if motion == 'moving':
            command.append('--preflight-moving')
        print('START', mode, motion, 'load=', os.getloadavg()[0], flush=True)
        log_path = OUT / (destination.name + '-runner.log')
        start = time.time()
        with log_path.open('w') as log:
            result = subprocess.run(command, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
        row = dict(mode=mode, motion=motion, flags=flags, command=command,
                   exit_code=result.returncode, started_at=start, finished_at=time.time(),
                   summary=str((destination / 'summary.json').relative_to(ROOT)))
        runs.append(row)
        (OUT / 'sweep-commands.json').write_text(json.dumps(runs, indent=2) + '\n')
        summary = json.loads((destination / 'summary.json').read_text())
        frames = [r.get('frame_measurement') for r in summary.get('preflight_capture_attempts', [])
                  if r.get('frame_measurement')]
        print('DONE', mode, motion, summary['status'], 'frames=', len(frames),
              'hits=', sum(r.get('hits', 0) for r in frames),
              'loaded=', summary.get('loaded'), flush=True)
        # An assertion stops the experiment before exposing the host to further reads.
        if summary.get('metal_assertions'):
            raise RuntimeError('Metal assertion in ' + destination.name)
print('Sweep complete:', len(runs), 'runs', flush=True)
