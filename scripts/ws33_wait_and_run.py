"""Wait for the shared bench to exit; run owned work at nice 15."""
import os
import subprocess
import sys
import time

deadline = time.monotonic() + 180 * 60
while True:
    commands = subprocess.check_output(['ps', '-axo', 'command'], text=True)
    matches = [line for line in commands.splitlines()
               if line.startswith('caffeinate -ims python scripts/acceptance/bench.py')]
    if not matches:
        print('Bench guard clear; nice -n 15:', ' '.join(sys.argv[1:]), flush=True)
        break
    print('Waiting for bench:', '\n'.join(matches), flush=True)
    if time.monotonic() >= deadline:
        raise SystemExit('Bench still running after 180 minutes; no command started')
    time.sleep(60)
os.execvp('nice', ['nice', '-n', '15', *sys.argv[1:]])
