"""Desktop courtesy for isolated DCC GUI acceptance runs (macOS).

Host Python needs PyObjC (AppKit/Quartz). No mouse/keyboard events are sent.
System Events changes only windows of the owned PID; DCCs are never activated.
"""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import re
import signal
import shutil
import subprocess
import sys
import threading
import time


def write_json(path, value):
    temporary = path.with_name(path.name+'.'+str(threading.get_ident())+'.tmp')
    temporary.write_text(json.dumps(value))
    temporary.replace(path)


def stop_guard(process):
    process.terminate()
    forced = False
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        forced = True
        process.kill()
        process.wait(timeout=5)
    if process.stdin:
        process.stdin.close()
    return forced


class Deferred(RuntimeError):
    pass


def select_display(displays):
    if not displays:
        raise RuntimeError('No displays reported by NSScreen')
    dell = next((d for d in displays if 'DELL U2518D' in d['name'].upper()), None)
    alternatives = [d for d in displays if not d['main']]
    chosen = dell or max(alternatives or displays, key=lambda d: d['frame'][2] * d['frame'][3])
    return {**chosen, 'display': 'shared' if len(displays) == 1 else 'dedicated'}


def cocoa_frame(frame, main_height):
    """CG/remote AX top-left frame -> AppKit NSAccessibility lower-left frame."""
    x,y,w,h = frame
    return [x,main_height-y-h,w,h]


def interactive_allowed(idle_s, window=None, now=None):
    if idle_s is not None and idle_s >= 300:
        return True
    if not window:
        return False
    start, end = (dt.datetime.strptime(v, '%H:%M').time() for v in window.split('-'))
    current = (now or dt.datetime.now()).time()
    return start <= current < end if start <= end else current >= start or current < end


def validate_interactive_window(value):
    if not re.fullmatch(r'\d{2}:\d{2}-\d{2}:\d{2}', value):
        raise ValueError('Expected local HH:MM-HH:MM')
    interactive_allowed(None, value)
    return value


def map_verdict(metrics, measured):
    if metrics.get('deferred'):
        return 'DEFERRED'
    if metrics.get('invalid_reason'):
        return 'INVALID'
    if metrics.get('visible') is False or metrics.get('visibility_verified') is False:
        return 'INVALID'
    if metrics.get('window_state_verified') is False:
        return 'INVALID'
    return measured


def osa(script):
    result = subprocess.run(['osascript', '-e', script], capture_output=True, text=True, timeout=3)
    if result.returncode:
        raise RuntimeError('System Events: '+result.stderr.strip())
    return result.stdout.strip()


def displays():
    import AppKit
    screens = list(AppKit.NSScreen.screens())
    # NSScreen uses bottom-left; CGWindow/AX use the main screen's top-left.
    top = screens[0].frame().size.height
    rows = []
    for index, screen in enumerate(screens):
        f = screen.frame()
        rows.append({'name': str(screen.localizedName()), 'id': int(screen.deviceDescription()['NSScreenNumber']),
                     'index': index + 1, 'main': index == 0,
                     'frame': [f.origin.x, top-f.origin.y-f.size.height, f.size.width, f.size.height]})
    return rows


def idle_seconds():
    result = subprocess.run(['ioreg', '-c', 'IOHIDSystem', '-d', '4'], capture_output=True, text=True, check=True)
    match = re.search(r'"HIDIdleTime"\s*=\s*(\d+)', result.stdout)
    return int(match[1]) / 1e9 if match else None


def front_pid():
    import AppKit
    AppKit.NSRunLoop.currentRunLoop().runUntilDate_(AppKit.NSDate.dateWithTimeIntervalSinceNow_(.001))
    app = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
    return app.processIdentifier() if app else None


def activate_pid(pid):
    import AppKit
    app = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
    return bool(app and app.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps))


class FocusGuard:
    """100 ms polling; follows intentional owner app changes, restores only DCC grabs."""
    def __init__(self, is_dcc, front=front_pid, restore=activate_pid, interval=.1):
        self.is_dcc, self.front, self.restore, self.interval = is_dcc, front, restore, interval
        self.previous = None
        self.events = []
        self.stop_event = threading.Event()
        self.thread = None
        self.last_tick = time.monotonic()

    def checkpoint(self):
        current = self.front()
        if current and not self.is_dcc(current):
            self.previous = current
        return self.previous

    def tick(self):
        begin_tick = time.monotonic()
        poll_gap = begin_tick - self.last_tick
        self.last_tick = begin_tick
        current = self.front()
        if self.is_dcc(current) and self.previous and not self.is_dcc(self.previous):
            begin = time.monotonic()
            requested = self.restore(self.previous)
            deadline = time.monotonic()+.7
            success = False
            while requested and time.monotonic() < deadline:
                if self.front() == self.previous:
                    success = True
                    break
                time.sleep(.01)
            self.events.append({'at': time.time(), 'dcc_pid': current, 'restore_pid': self.previous,
                                'restored': success, 'restore_s': time.monotonic()-begin,
                                'restoration_bound_s': poll_gap + time.monotonic()-begin_tick})
        elif current:
            self.previous = current

    def start(self, threaded=True):
        if self.thread and self.thread.is_alive():
            return self
        self.stop_event.clear()
        self.last_tick = time.monotonic()
        self.checkpoint()
        if not threaded:
            return self
        def loop():
            while not self.stop_event.wait(self.interval):
                self.tick()
        self.thread = threading.Thread(target=loop, name='dcc-focus-guard', daemon=True)
        self.thread.start()
        return self

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=2)


def bundle_pids(bundle):
    """Executable path, not command-line substrings; includes reparented XPC/appex."""
    import psutil
    result = set()
    for process in psutil.process_iter(['pid', 'exe']):
        if (process.info['exe'] or '').startswith(str(bundle.parent) + '/'):
            result.add(process.pid)
    return result


def owns_main(pid, executable, argv, binary, output, owned_pid=None):
    """Never kill a concurrently opened owner DCC or unrelated headless job."""
    main = executable == str(binary) or executable.endswith('/c4dpy.app/Contents/MacOS/c4dpy')
    return not main or pid == owned_pid or 'g_prefspath='+str(output/'prefs') in argv


def cleanup_candidates(bundle, baseline, binary, output, owned_pid=None):
    import psutil
    owned, protected = set(), set()
    for pid in bundle_pids(bundle)-set(baseline):
        try:
            process = psutil.Process(pid)
            target = owned if owns_main(pid, process.exe(), process.cmdline(), binary, output, owned_pid) else protected
            target.add(pid)
        except psutil.NoSuchProcess:
            pass
    # Preserve children of a new, unowned DCC as well.
    for pid in list(protected):
        try:
            protected.update(p.pid for p in psutil.Process(pid).children(recursive=True))
        except psutil.NoSuchProcess:
            pass
    return owned-protected, protected


def gui_processes():
    import psutil
    return [{'pid': p.pid, 'executable': p.info['exe']}
            for p in psutil.process_iter(['pid', 'exe'])
            if p.info['exe'] and (p.info['exe'].endswith('/Cinema 4D.app/Contents/MacOS/Cinema 4D')
                                 or p.info['exe'].endswith('/Maya.app/Contents/MacOS/Maya'))]


def wait_for_lane(output, timeout=4*3600, poll=120):
    deadline = time.monotonic() + timeout
    while True:
        processes = gui_processes()
        lock = subprocess.run([str(Path.home()/'.device-locks/devlock'), 'status'], capture_output=True, text=True)
        ready = not processes and lock.returncode == 0 and 'iPhone 13 Pro: free' in lock.stdout
        with (output/'gui-gate.jsonl').open('a') as log:
            log.write(json.dumps({'at': time.time(), 'processes': processes, 'locks': lock.stdout, 'ready': ready})+'\n')
        if ready:
            return
        if time.monotonic() >= deadline:
            raise RuntimeError('DCC / iPhone 13 gate blocked for four hours')
        print('[gate] Waiting for DCC GUI and iPhone 13 lock', flush=True)
        # Keep SIGINT responsive; journal cadence remains two minutes.
        for _ in range(int(poll)):
            time.sleep(1)


def seed_c4d(prefs, c4d, output):
    """Generate pristine native preferences headlessly, before the GUI exists."""
    prefs.mkdir(parents=True, exist_ok=True)
    # Reuse only the licensing-method selector, never account tokens or owner settings.
    candidates = sorted((Path.home()/'Library/Preferences/Maxon').glob('Maxon Cinema 4D 2026_*/licensetype.prf'))
    if candidates:
        shutil.copyfile(candidates[0], prefs/'licensetype.prf')
    script = output/'seed-c4d-prefs.py'
    script.write_text('import c4d\nbc=c4d.GetWorldContainerInstance()\n'
                      'bc.SetBool(465001650, False)\n'
                      'bc.SetInt32(465003000, c4d.GetC4DVersion())\n'
                      'c4d.SaveWorldPreferences()\n'
                      'print("ETIQUETTE_PREFS_SAVED", flush=True)\n')
    binary = c4d.parents[3]/'c4dpy.app/Contents/MacOS/c4dpy'
    seed_env = {k:v for k,v in os.environ.items() if not k.startswith(('OMNISCIENT_', 'C4D_ACCEPTANCE_', 'C4D_MATRIX_', 'g_'))}
    seed_env['PYTHONDONTWRITEBYTECODE'] = '1'
    with (output/'seed-c4d-prefs.log').open('w') as log:
        subprocess.run([str(binary), 'g_prefspath='+str(prefs), 'g_showSplashScreen=false', 'g_moduleNegatives=redshift4c4d;redshift', str(script)],
                       stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=seed_env, timeout=120, check=True)
    if not (prefs/'prefs/Cinema 4D.prf').exists():
        raise RuntimeError('c4dpy did not save isolated preferences')
    return {'home': 465001650, 'last_update': 465003000, 'splash': 'g_showSplashScreen=false'}


def seed_maya(app_dir, version='2026'):
    """Reusable Maya support; this repository currently launches only C4D."""
    prefs = app_dir/version/'prefs'
    prefs.mkdir(parents=True, exist_ok=True)
    (prefs/'userPrefs.mel').write_text('optionVar -iv "showHomeScreenOnStartup" 0;\n'
        'optionVar -iv "displayNewFeatureHighlights" 0;\n')
    return {'MAYA_APP_DIR': str(app_dir), 'MAYA_NO_HOME': '1', 'MAYA_DISABLE_CIP': '1',
            'MAYA_DISABLE_CER': '1'}


class LaunchedProcess:
    def __init__(self, pid):
        import psutil
        self.pid, self.returncode = pid, None
        self.process = psutil.Process(pid)

    def poll(self):
        import psutil
        if not self.process.is_running() or self.process.status() == psutil.STATUS_ZOMBIE:
            self.returncode = 0
        return self.returncode

    def wait(self, timeout=None):
        import psutil
        try:
            self.returncode = self.process.wait(timeout=timeout) or 0
        except psutil.TimeoutExpired:
            raise subprocess.TimeoutExpired(str(self.pid), timeout)
        return self.returncode

    def terminate(self):
        self.process.terminate()

    def kill(self):
        self.process.kill()


def launch_background(binary, args, env, log_path):
    bundle = next(p for p in binary.parents if p.suffix == '.app')
    if binary.name == 'Maya':
        if not env.get('MAYA_APP_DIR'):
            raise ValueError('Maya launch requires an isolated MAYA_APP_DIR')
        env = {**env, **seed_maya(Path(env['MAYA_APP_DIR']))}
        args = [*args, '-nosplash']
    baseline = bundle_pids(bundle)
    command = ['open', '-g', '-n', '-a', str(bundle), '--stdout', str(log_path), '--stderr', str(log_path)]
    for key, value in env.items():
        command += ['--env', key+'='+value]
    command += ['--args', *args]
    subprocess.run(command, env=env, check=True, capture_output=True, timeout=15)
    import psutil
    deadline = time.monotonic()+30
    while time.monotonic() < deadline:
        matches = [p.pid for p in psutil.process_iter(['pid', 'exe'])
                   if p.info['exe'] == str(binary) and p.pid not in baseline]
        if len(matches) == 1:
            # LaunchServices uses launchd, so restore the harness's inherited nice value.
            priority = max(os.getpriority(os.PRIO_PROCESS, os.getpid()), os.getpriority(os.PRIO_PROCESS, matches[0]))
            os.setpriority(os.PRIO_PROCESS, matches[0], priority)
            return LaunchedProcess(matches[0])
        if len(matches) > 1:
            raise RuntimeError('Ambiguous LaunchServices child PIDs: '+str(matches))
        time.sleep(.1)
    raise RuntimeError('LaunchServices did not expose a unique DCC PID')


def place_window(pid, display, minimized=False):
    x,y,w,h = map(int, display['frame'])
    # Select by title; never window 1 (which can be Home or a floating manager).
    return osa(f'''tell application "System Events"
      tell first application process whose unix id is {pid}
        set candidates to windows whose name ends with " - Main"
        if (count candidates) is 0 then error "No DCC Main window"
        set targetWindow to item 1 of candidates
        if (value of attribute "AXMinimized" of targetWindow) is not {str(minimized).lower()} then
          set value of attribute "AXMinimized" of targetWindow to {str(minimized).lower()}
        end if
        if not {str(minimized).lower()} then
          set position of targetWindow to {{{x}, {y}}}
          set size of targetWindow to {{{w}, {h}}}
        end if
        return {{position of targetWindow, size of targetWindow, value of attribute "AXMinimized" of targetWindow}}
      end tell
    end tell''')


def main_ax_state(pid):
    raw = osa(f'''tell application "System Events"
      tell first application process whose unix id is {pid}
        set targetWindow to first window whose name ends with " - Main"
        return {{position of targetWindow, size of targetWindow, value of attribute "AXMinimized" of targetWindow}}
      end tell
    end tell''')
    values = re.findall(r'-?\d+(?:\.\d+)?', raw)
    if len(values) != 4:
        raise RuntimeError('Cannot read Main window AX geometry: '+raw)
    return {'bounds':list(map(float,values)), 'minimized':raw.endswith('true')}


def intersect(a, b):
    x,y = max(a[0],b[0]),max(a[1],b[1])
    r,t = min(a[0]+a[2],b[0]+b[2]),min(a[1]+a[3],b[1]+b[3])
    return [x,y,max(0,r-x),max(0,t-y)]


def subtract(a, b):
    x,y,w,h = intersect(a,b)
    if not w or not h:
        return [a]
    ax,ay,aw,ah = a
    return [r for r in ([ax,ay,aw,y-ay], [ax,y+h,aw,ay+ah-y-h],
                        [ax,y,x-ax,h], [x+w,y,ax+aw-x-w,h]) if r[2]>0 and r[3]>0]


def visibility(pid, display, window_id=None, expected_bounds=None, native_minimized=None):
    import Quartz as Q
    all_windows = list(Q.CGWindowListCopyWindowInfo(Q.kCGWindowListOptionAll, Q.kCGNullWindowID) or [])
    other_dcc_pids = sorted({w['kCGWindowOwnerPID'] for w in all_windows
                             if w.get('kCGWindowOwnerPID') != pid and w.get('kCGWindowOwnerName') in ('Maya','Cinema 4D')})
    rect = lambda w: [w['kCGWindowBounds'][k] for k in ('X','Y','Width','Height')]
    candidates = [w for w in all_windows if w.get('kCGWindowOwnerPID') == pid
                  and w.get('kCGWindowLayer') == 0 and rect(w)[2] > 500 and rect(w)[3] > 300]
    if window_id is not None:
        candidates = [w for w in candidates if w['kCGWindowNumber'] == window_id]
    elif expected_bounds is not None:
        candidates = [w for w in candidates if all(abs(a-b)<=2 for a,b in zip(rect(w), expected_bounds))]
    if not candidates and window_id is not None:
        ax = main_ax_state(pid) if native_minimized is None else {'minimized':native_minimized,'bounds':display['frame']}
        return {'visible':False, 'verified':bool(ax['minimized']), 'onscreen':False,
                'minimized':ax['minimized'], 'window_id':window_id, 'bounds':ax['bounds'],
                'unoccluded_fraction':0, 'display':display, 'at':time.time(), 'source':'CG absent + AXMinimized', 'other_dcc_pids':other_dcc_pids}
    if not candidates:
        return {'visible': False, 'verified': False, 'reason': 'No CG Main window matching AX geometry',
                'display': display, 'at': time.time(), 'other_dcc_pids':other_dcc_pids}
    main = max(candidates, key=lambda w: rect(w)[2]*rect(w)[3])
    bounds = rect(main)
    remaining = [intersect(bounds, display['frame'])]
    area = bounds[2]*bounds[3]
    occluders = []
    for window in all_windows[:all_windows.index(main)]:
        if not window.get('kCGWindowIsOnscreen') or window.get('kCGWindowAlpha',1) <= 0:
            continue
        if window.get('kCGWindowLayer',0) < 0:
            continue
        overlap = intersect(bounds,rect(window))
        if overlap[2]*overlap[3] > 0:
            remaining = [piece for r in remaining for piece in subtract(r,rect(window))]
            occluders.append({'id': window['kCGWindowNumber'], 'pid': window['kCGWindowOwnerPID'], 'layer':window.get('kCGWindowLayer'), 'alpha':window.get('kCGWindowAlpha'), 'bounds': rect(window)})
    fraction = sum(r[2]*r[3] for r in remaining)/max(1,area)
    minimized = (main_ax_state(pid)['minimized'] if native_minimized is None else native_minimized) if not main.get('kCGWindowIsOnscreen') else False
    return {'at': time.time(), 'verified': True, 'minimized': minimized, 'visible': bool(main.get('kCGWindowIsOnscreen')) and fraction >= 1 - 1e-6,
            'onscreen': bool(main.get('kCGWindowIsOnscreen')), 'other_dcc_pids':other_dcc_pids, 'unoccluded_fraction': fraction,
            'window_id': main['kCGWindowNumber'], 'bounds': bounds, 'display': display,
            'occluders': occluders, 'frontmost_pid': front_pid()}


class Session:
    def __init__(self, output, binary, interactive_window=None):
        self.output, self.binary = output, binary
        self.bundle = next(p for p in binary.parents if p.suffix == '.app')
        self.baseline = bundle_pids(self.bundle)
        self.display = select_display(displays())
        self.interactive_window = interactive_window
        self.guard_process = None
        self.process = None
        self.cover_process = None
        self.main_window_id = None
        self.native_window = self.native_state = None
        self.native_accessibility = False
        if self.display['display'] == 'shared':
            print('WARNING: display=shared; only one display is connected', flush=True)

    def start(self):
        # Separate watchdog exits on parent death; no orphan guard after SIGKILL/crash.
        config = {'parent': os.getpid(), 'bundle': str(self.bundle), 'binary':str(self.binary), 'baseline': list(self.baseline), 'pipe_lifecycle':True}
        (self.output/'guard-config.json').write_text(json.dumps(config))
        self.guard_process = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), '--guard', str(self.output)],
                                              stdin=subprocess.PIPE, start_new_session=True)
        deadline = time.monotonic()+10
        while not (self.output/'guard-ready').exists():
            if self.guard_process.poll() is not None or time.monotonic()>deadline:
                raise RuntimeError('Focus guard failed to start')
            time.sleep(.05)

    def checkpoint(self):
        if self.guard_process and self.guard_process.poll() is not None:
            raise RuntimeError('Focus guard exited during GUI phase')
        record = {'at': time.time(), 'pid': front_pid()}
        temporary = self.output/'guard-checkpoint.tmp'
        temporary.write_text(json.dumps(record))
        temporary.replace(self.output/'guard-checkpoint')
        with (self.output/'focus-checkpoints.jsonl').open('a') as log:
            log.write(json.dumps(record)+'\n')

    def require_interactive(self, instructions, row):
        self.checkpoint()
        idle = idle_seconds()
        allowed = interactive_allowed(idle, self.interactive_window)
        record = {'at':time.time(), 'scenario':row['id'], 'instructions':instructions,
                  'idle_s':idle, 'interactive_window':self.interactive_window, 'allowed':allowed}
        with (self.output/'interactive-queue.jsonl').open('a') as log:
            log.write(json.dumps(record)+'\n')
        if not allowed:
            raise Deferred('Queued GUI input: HIDIdleTime <300s and outside --interactive-window')

    def observe(self, native=None):
        native = native or (self.native_state() if self.native_state else {}) or {}
        windows = native.get('windows', [])
        main = next((w for w in windows if w['title'].endswith(' - Main')), None)
        if main and main.get('window_number'):
            self.main_window_id = main['window_number']
        ax = main_ax_state(self.process.pid) if self.main_window_id is None else None
        evidence = visibility(self.process.pid, self.display, self.main_window_id,
                              ax['bounds'] if ax else None, main.get('miniaturized') if main else None)
        if evidence.get('verified'):
            self.main_window_id = evidence.get('window_id')
        evidence['native_windows'] = windows
        evidence['active_display'] = max(displays(), key=lambda d: intersect(evidence.get('bounds',[0,0,0,0]),d['frame'])[2] * intersect(evidence.get('bounds',[0,0,0,0]),d['frame'])[3])
        return evidence

    def place_main(self, timeout=30, minimized=False):
        deadline = time.monotonic()+timeout
        visible_since = None
        while True:
            self.checkpoint()
            try:
                if self.native_accessibility:
                    x,y,w,h = self.display['frame']
                    main_height = next(d for d in displays() if d['main'])['frame'][3]
                    result = self.native_window({'frame':[x,y,w,h], 'cocoa_frame':cocoa_frame([x,y,w,h],main_height), 'minimized':minimized})
                    if result.get('error') or not any(w['title'].endswith(' - Main') for w in result.get('windows',[])):
                        raise RuntimeError('Native Accessibility: '+str(result))
                    placement = {'method':'in-process NSAccessibility', 'result':result}
                    evidence = self.observe(result) if not minimized else None
                else:
                    placement = {'method':'System Events', 'result':place_window(self.process.pid, self.display, minimized)}
                    evidence = self.observe() if not minimized else None
                if minimized:
                    return placement
                placement['visibility'] = evidence
                if evidence.get('visible'):
                    visible_since = visible_since or time.monotonic()
                    if time.monotonic()-visible_since >= 1:
                        return placement
                else:
                    visible_since = None
                if time.monotonic() >= deadline:
                    return placement  # Record INVALID if owner windows still cover the display.
                time.sleep(.2)
            except RuntimeError as error:
                with (self.output/'window-placement.jsonl').open('a') as log:
                    log.write(json.dumps({'at':time.time(), 'error':str(error)})+'\n')
                if self.native_window and 'not allowed assistive access' in str(error):
                    self.native_accessibility = True
                if self.process.poll() is not None or time.monotonic()>=deadline:
                    raise
                time.sleep(.2)

    def set_window_state(self, state):
        self.checkpoint()
        if self.cover_process:
            self.cover_process.terminate()
            self.cover_process.wait(timeout=5)
            self.cover_process = None
        placement = self.place_main(minimized=state == 'minimized')
        if state == 'covered':
            config = self.output/'cover-display.json'
            config.write_text(json.dumps(self.display))
            (self.output/'cover-ready.json').unlink(missing_ok=True)
            self.cover_process = subprocess.Popen([sys.executable, str(Path(__file__).resolve()),
                                                   '--cover', str(config)], start_new_session=True)
            deadline = time.monotonic()+5
            while not (self.output/'cover-ready.json').exists():
                if self.cover_process.poll() is not None or time.monotonic()>deadline:
                    raise RuntimeError('Nonactivating cover window did not start')
                time.sleep(.05)
        return placement

    def cleanup(self):
        # Only processes absent before admission, with executable inside this bundle.
        import psutil
        if self.cover_process:
            self.cover_process.terminate()
            self.cover_process.wait(timeout=5)
        killed = []
        candidates, protected = cleanup_candidates(self.bundle, self.baseline, self.binary, self.output, self.process.pid if self.process else None)
        for pid in candidates:
            try:
                p=psutil.Process(pid); p.terminate(); killed.append(pid)
            except psutil.NoSuchProcess:
                pass
        _, alive = psutil.wait_procs([psutil.Process(p) for p in killed if psutil.pid_exists(p)], timeout=5)
        for p in alive:
            try: p.kill()
            except psutil.NoSuchProcess: pass
        psutil.wait_procs(alive, timeout=5)
        forced_guard_stop = stop_guard(self.guard_process) if self.guard_process else False
        remaining, protected = cleanup_candidates(self.bundle, self.baseline, self.binary, self.output, self.process.pid if self.process else None)
        return {'terminated_pids':killed, 'remaining_bundle_pids':sorted(remaining), 'protected_unowned_pids':sorted(protected), 'guard_forced_stop':forced_guard_stop, 'guard_exit_code':self.guard_process.returncode if self.guard_process else None, 'display':self.display}


def guard_main(output):
    config=json.loads((output/'guard-config.json').read_text())
    bundle=Path(config['bundle'])
    import AppKit
    # Look at executable URL, including newly created modal/helper applications.
    def is_dcc(pid):
        app=AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid or 0)
        return bool(app and app.executableURL() and str(app.executableURL().path()).startswith(str(bundle.parent)+'/'))
    guard=FocusGuard(is_dcc).start(threaded=False)
    stopping=threading.Event()
    for sig in (signal.SIGTERM,signal.SIGINT):
        signal.signal(sig,lambda *_: stopping.set())
    if config.get('pipe_lifecycle'):
        def parent_pipe_closed():
            while os.read(sys.stdin.fileno(), 1):  # No buffered-I/O lock at interpreter shutdown.
                pass
            if stopping.is_set():
                return
            stopping.set()
            owned_file = output/'gui-owned.json'
            owned_pid = json.loads(owned_file.read_text())['pid'] if owned_file.exists() else None
            if owned_pid:
                try: os.kill(owned_pid, signal.SIGKILL)
                except ProcessLookupError: pass
            candidates, _ = cleanup_candidates(bundle, config['baseline'], Path(config['binary']), output, owned_pid)
            for pid in candidates:
                try: os.kill(pid, signal.SIGKILL)
                except ProcessLookupError: pass
            write_json(output/'focus-guard.json', {'stopped':True, 'reason':'parent_pipe_closed', 'events':guard.events})
            os._exit(0)
        threading.Thread(target=parent_pipe_closed, name='dcc-parent-watch', daemon=True).start()
    (output/'guard-ready').touch()
    try:
        while not stopping.wait(.1):
            guard.tick()
            if os.getppid()!=config['parent']:
                # Parent crash: terminate only its new bundle processes.
                owned_file = output/'gui-owned.json'
                owned_pid = json.loads(owned_file.read_text())['pid'] if owned_file.exists() else None
                candidates, _ = cleanup_candidates(bundle, config['baseline'], Path(config['binary']), output, owned_pid)
                for pid in candidates:
                    try: os.kill(pid,signal.SIGKILL)
                    except ProcessLookupError: pass
                break
            checkpoint=output/'guard-checkpoint'
            if checkpoint.exists():
                record = json.loads(checkpoint.read_text())
                checkpoint.unlink(missing_ok=True)
                if record['pid'] and not is_dcc(record['pid']):
                    guard.previous = record['pid']
            write_json(output/'focus-guard.json', {'previous_pid':guard.previous,'events':guard.events})
    finally:
        guard.stop()
        write_json(output/'focus-guard.json', {'stopped':True,'previous_pid':guard.previous,'events':guard.events})
        if config.get('pipe_lifecycle'):
            os._exit(0)  # This isolated helper has finished all writes; stop its daemon pipe reader.


def cover_main(config):
    """Disposable opaque attribution cover; never key or active, no HID events."""
    import AppKit as A
    app = A.NSApplication.sharedApplication()
    app.setActivationPolicy_(A.NSApplicationActivationPolicyAccessory)
    display = json.loads(config.read_text())
    x,y,w,h = display['frame']
    top = A.NSScreen.screens()[0].frame().size.height
    window = A.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        A.NSMakeRect(x,top-y-h,w,h), A.NSWindowStyleMaskBorderless, A.NSBackingStoreBuffered, False)
    window.setReleasedWhenClosed_(False)
    window.setTitle_('Disposable viewport attribution cover')
    window.setOpaque_(True)
    window.setBackgroundColor_(A.NSColor.blackColor())
    window.setLevel_(A.NSNormalWindowLevel+1)
    window.orderFrontRegardless()
    ready = config.parent/'cover-ready.json'
    ready.write_text(json.dumps({'pid':os.getpid(), 'window_id':window.windowNumber(), 'display':display}))
    parent = os.getppid()
    stopping = threading.Event()
    for sig in (signal.SIGINT,signal.SIGTERM):
        signal.signal(sig, lambda *_: stopping.set())
    try:
        while not stopping.is_set() and os.getppid()==parent:
            A.NSRunLoop.currentRunLoop().runUntilDate_(A.NSDate.dateWithTimeIntervalSinceNow_(.1))
    finally:
        window.orderOut_(None)
        window.close()


def native_windows(change=None):
    """Observe own NSWindows; optional AX changes run on the DCC main thread."""
    if sys.platform != 'darwin':
        return None
    import ctypes
    objc = ctypes.CDLL('/usr/lib/libobjc.A.dylib')
    ptr = ctypes.c_void_p
    objc.objc_getClass.argtypes, objc.objc_getClass.restype = [ctypes.c_char_p], ptr
    objc.sel_registerName.argtypes, objc.sel_registerName.restype = [ctypes.c_char_p], ptr
    sel = lambda name: objc.sel_registerName(name.encode())
    obj = ctypes.CFUNCTYPE(ptr, ptr, ptr)(('objc_msgSend', objc))
    number = ctypes.CFUNCTYPE(ctypes.c_uint64, ptr, ptr)(('objc_msgSend', objc))
    flag = ctypes.CFUNCTYPE(ctypes.c_bool, ptr, ptr)(('objc_msgSend', objc))
    item = ctypes.CFUNCTYPE(ptr, ptr, ptr, ctypes.c_uint64)(('objc_msgSend', objc))
    string = ctypes.CFUNCTYPE(ctypes.c_char_p, ptr, ptr)(('objc_msgSend', objc))
    app = obj(objc.objc_getClass(b'NSApplication'), sel('sharedApplication'))
    windows = obj(app, sel('windows'))
    class Point(ctypes.Structure):
        _fields_ = [('x', ctypes.c_double), ('y', ctypes.c_double)]
    cstring = ctypes.CFUNCTYPE(ptr, ptr, ptr, ctypes.c_char_p)(('objc_msgSend', objc))
    nsstring = lambda value: cstring(objc.objc_getClass(b'NSString'), sel('stringWithUTF8String:'), value.encode())
    point_value = ctypes.CFUNCTYPE(ptr, ptr, ptr, Point)(('objc_msgSend', objc))
    bool_value = ctypes.CFUNCTYPE(ptr, ptr, ptr, ctypes.c_bool)(('objc_msgSend', objc))
    set_attribute = ctypes.CFUNCTYPE(None, ptr, ptr, ptr, ptr)(('objc_msgSend', objc))
    rows = []
    for i in range(number(windows, sel('count'))):
        window = item(windows, sel('objectAtIndex:'), i)
        title = string(obj(window, sel('title')), sel('UTF8String'))
        screen = obj(window, sel('screen'))
        screen_name = string(obj(screen, sel('localizedName')), sel('UTF8String'))
        decoded_title = (title or b'').decode('utf8', errors='replace')
        if change and decoded_title.endswith(' - Main'):
            # The app's own NSAccessibility implementation needs no remote AX grant.
            setter = sel('accessibilitySetValue:forAttribute:')
            responds = ctypes.CFUNCTYPE(ctypes.c_bool, ptr, ptr, ptr)(('objc_msgSend', objc))
            if not responds(window, sel('respondsToSelector:'), setter):
                raise RuntimeError('Main does not implement the NSAccessibility setter')
            if 'minimized' in change:
                value = bool_value(objc.objc_getClass(b'NSNumber'), sel('numberWithBool:'), bool(change['minimized']))
                set_attribute(window, setter, value, nsstring('AXMinimized'))
            if not change.get('minimized') and 'frame' in change:
                x,y,w,h = change['cocoa_frame']
                # NSAccessibility inside AppKit uses lower-left Cocoa coordinates.
                # Set size first so the final origin remains fixed.
                for attribute, pair, factory in (('AXSize',(w,h),'valueWithSize:'), ('AXPosition',(x,y),'valueWithPoint:')):
                    value = point_value(objc.objc_getClass(b'NSValue'), sel(factory), Point(*pair))
                    set_attribute(window, setter, value, nsstring(attribute))
                # Order only this window above stray owner windows on the test display.
                # This does not make the application active or its window key.
                order_front = ctypes.CFUNCTYPE(None, ptr, ptr)(('objc_msgSend', objc))
                order_front(window, sel('orderFrontRegardless'))
        rows.append({'window_number' : number(window, sel('windowNumber')), 'level': number(window, sel('level')), 'screen': (screen_name or b'').decode('utf8', errors='replace'), 'title': (title or b'').decode('utf8', errors='replace'),
                     'visible': bool(flag(window, sel('isVisible'))),
                     'miniaturized': bool(flag(window, sel('isMiniaturized'))),
                     'occlusion_visible': bool(number(window, sel('occlusionState')) & 2)})
    return {'application_active': bool(flag(app, sel('isActive'))), 'windows': rows}



if __name__ == '__main__':
    if sys.argv[1] == '--guard':
        guard_main(Path(sys.argv[2]))
    elif sys.argv[1] == '--cover':
        cover_main(Path(sys.argv[2]))

