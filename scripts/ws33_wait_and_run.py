"""Wait for the shared bench to exit; run owned work at nice 15."""
import os
import subprocess
import sys
import time

while True:
    commands = subprocess.check_output(['ps', '-axo', 'command'], text=True)
    matches = [line for line in commands.splitlines()
               if line.startswith('caffeinate -ims python scripts/acceptance/bench.py')]
    if not matches:
        print('Bench guard clear; nice -n 15:', ' '.join(sys.argv[1:]), flush=True)
        break
    print('Waiting for bench:', '\n'.join(matches), flush=True)
    time.sleep(60)
os.execvp('nice', ['nice', '-n', '15', *sys.argv[1:]])
