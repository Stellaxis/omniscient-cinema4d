"""Pure courtesy decisions; no real desktop input or app launches."""
import datetime as dt
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'scripts/acceptance'))
from gui_etiquette import FocusGuard, interactive_allowed, map_verdict, select_display, subtract


def test_display_selection():
    main = {'name':'Retina', 'main':True, 'frame':[0,0,1512,982]}
    large = {'name':'Acer', 'main':False, 'frame':[-2000,-1000,3840,2160]}
    dell = {'name':'DELL U2518D', 'main':False, 'frame':[2152,-1440,2560,1440]}
    assert select_display([main,large,dell])['name'] == dell['name']
    assert select_display([main,large])['name'] == large['name']
    assert select_display([main])['display'] == 'shared'


def test_idle_gate_and_overnight_window():
    assert not interactive_allowed(299.99)
    assert interactive_allowed(300)
    assert not interactive_allowed(None)
    assert interactive_allowed(0,'23:00-01:00',dt.datetime(2026,10,25,0,30))
    assert not interactive_allowed(0,'23:00-01:00',dt.datetime(2026,10,25,12))
    assert interactive_allowed(0,'12:00-13:00',dt.datetime(2026,10,25,12))
    assert not interactive_allowed(0,'12:00-13:00',dt.datetime(2026,10,25,13))


def test_verdict_precedence():
    assert map_verdict({'deferred':'owner active','visible':False},'FAIL') == 'DEFERRED'
    assert map_verdict({'visible':False},'FAIL') == 'INVALID'
    assert map_verdict({'visibility_verified':False},'PASS') == 'INVALID'
    assert map_verdict({'visible':True},'FAIL') == 'FAIL'
    assert map_verdict({'invalid_reason':'Maya overlap'},'FAIL') == 'INVALID'
    assert map_verdict({'window_state_verified':False},'FAIL') == 'INVALID'


def test_guard_lifecycle_and_owner_changes():
    state={'front':1}
    restored=[]
    def restore(pid):
        restored.append(pid);state['front']=pid;return True
    guard=FocusGuard(lambda pid:pid==99,lambda:state['front'],restore,interval=.005)
    guard.start(); thread=guard.thread
    guard.start(); assert guard.thread is thread
    state['front']=2;guard.tick()
    state['front']=99;guard.tick()
    assert restored == [2]
    guard.stop();guard.stop()
    assert not thread.is_alive()
    guard.start();guard.stop()
    assert not guard.thread.is_alive()


def test_guard_stops_on_exception():
    guard=FocusGuard(lambda _:False,lambda:1,lambda _:True)
    try:
        guard.start()
        raise RuntimeError('host crash')
    except RuntimeError:
        pass
    finally:
        guard.stop()
    assert not guard.thread.is_alive()


def test_coverage_union_does_not_double_count_overlap():
    pieces=[[0,0,100,100]]
    for cover in ([0,0,60,100],[40,0,60,100]):
        pieces=[piece for r in pieces for piece in subtract(r,cover)]
    assert sum(r[2]*r[3] for r in pieces)==0
    assert sum(r[2]*r[3] for r in subtract([0,0,100,100],[0,0,50,100]))==5000


def test_harness_verdict_keeps_existing_checks():
    from viewport_matrix import verdict
    passing = {'visible': True, 'rate_pass': True, 'content': {'available': True, 'passed': True}}
    assert verdict(passing, {}) == 'PASS'
    assert verdict({**passing, 'rate_pass': False}, {}) == 'FAIL'
    assert verdict({**passing, 'failure': 'heartbeat >2s'}, {}) == 'FAIL'
    assert verdict({**passing, 'content': {'available': True, 'passed': False}}, {}) == 'FAIL'
    assert verdict({**passing, 'visible': False, 'failure': 'heartbeat >2s'}, {}) == 'INVALID'
    assert verdict({**passing, 'deferred': 'owner active'}, {}) == 'DEFERRED'


def test_accessibility_coordinate_conversion():
    from gui_etiquette import cocoa_frame
    assert cocoa_frame([2152,-1440,2560,1440],982) == [2152,982,2560,1440]
    assert cocoa_frame([0,0,1512,982],982) == [0,0,1512,982]


def test_cleanup_protects_unowned_dcc_and_headless_jobs():
    from gui_etiquette import owns_main
    binary=Path('/Applications/Cinema 4D.app/Contents/MacOS/Cinema 4D')
    output=Path('/tmp/run')
    assert owns_main(12,str(binary),[],binary,output,12)
    assert owns_main(13,str(binary),['g_prefspath=/tmp/run/prefs'],binary,output)
    assert not owns_main(14,str(binary),[],binary,output,12)
    assert not owns_main(15,'/Applications/c4dpy.app/Contents/MacOS/c4dpy',[],binary,output,12)
    assert owns_main(16,'/Applications/MXAI_ImageSense.app/Contents/MacOS/MXAI_ImageSense',[],binary,output,12)


def test_guard_stop_escalates_after_timeout():
    import subprocess
    from gui_etiquette import stop_guard
    class HungGuard:
        stdin=None
        def __init__(self): self.calls=[]
        def terminate(self): self.calls.append('terminate')
        def kill(self): self.calls.append('kill')
        def wait(self,timeout):
            self.calls.append('wait')
            if 'kill' not in self.calls: raise subprocess.TimeoutExpired('guard',timeout)
    process=HungGuard()
    assert stop_guard(process)
    assert process.calls == ['terminate','wait','kill','wait']
