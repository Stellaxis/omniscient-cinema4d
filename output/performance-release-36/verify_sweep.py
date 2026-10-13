"""Verify final raw smoke evidence and keep refusal-only limitations explicit."""
import json
from pathlib import Path

OUT = Path(__file__).resolve().parent
ROOT = OUT.parents[1]
build = json.loads((OUT / 'build-evidence.json').read_text())
runs = json.loads((OUT / 'sweep-commands.json').read_text())
assert len(runs) == 16
for run in runs:
    summary = json.loads((ROOT / run['summary']).read_text())
    assert summary['package_sha256'] == build['archive_sha256']
    assert summary['helper_sha256'] == build['helper_sha256']
    assert not summary['metal_assertions'] and not summary['cleanup_errors']
    assert summary['loaded']
    guard = summary['physical_bench_guard'][-1]
    assert guard['pgrep_rc'] == 1 and not guard['pgrep']
    assert guard['devlock_rc'] == 0 and 'Maya/latency-bench' not in guard['devlock']
    frames = [r['frame_measurement'] for r in summary['preflight_capture_attempts']]
    assert len(frames) == 30
    assert all(r['ok'] for r in summary['preflight_capture_attempts'])
    assert summary['applied_capture_profile']['last_payload_width'] == 1280
    assert summary['applied_capture_profile']['last_payload_height'] == 720
    if run['mode'] not in ('off', 'post35'):
        assert all(f['runtime_draws'] == 1 and f['native_draws'] == 0 for f in frames)
        assert all(f['hits'] == 0 and f['fallbacks']['post_draw_skip_arm_expired'] == 1 for f in frames)
        assert summary['preflight_native_counters']['read_post_reads'] == 0
        assert summary['preflight_native_counters']['read_double_reads'] == 0
        assert run['exit_code'] == 1  # preserve failed admission, never relabel a pass
    else:
        assert run['exit_code'] == 0
print('16 exact sealed-archive smokes, 480 ring frames, clean cleanup, zero assertions; 360 deferred arm-expiry refusals; diagnostic not sampled.')
