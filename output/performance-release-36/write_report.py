"""Reconcile the measured build-36 evidence into the existing repository report."""
import json
from pathlib import Path

OUT = Path(__file__).resolve().parent
ROOT = OUT.parents[1]
report = json.loads((OUT / 'sweep-evidence.json').read_text())
build = json.loads((OUT / 'build-evidence.json').read_text())
checks = json.loads((OUT / 'checks.json').read_text())
runs = json.loads((OUT / 'sweep-commands.json').read_text())

def metric(value):
    return 'N/A' if not value else f"{value['p50_ms']:.3f} / {value['p95_ms']:.3f} ({value['samples']})"

def bytes_result(row):
    return 'N/A' if row['byte_equal'] is None else f"{row['byte_equal']} / {row['byte_mismatch']}"

lines = ['## Final build-36 results', '',
    '**D1 does not qualify for a phone test in this sweep. Defaults remain OFF.**', '',
    'All 16 final profiles used the exact sealed ZIP below, the frozen Blender 3.0.28',
    'helper, one matching native image, disposable preferences under `output/s36/`,',
    'and exactly 1280×720 output. Each produced 30 ring frames. Every final cleanup',
    'list is empty; all runs recorded zero Metal assertions. Four OFF/build-35',
    'fixtures passed. The twelve deferred fixtures are **failed admission results**,',
    'not passing fresh-frame tests: all 360 frame attempts refused with `arm_expired`.',
    'The per-frame native refusal reasons below exclude the extra unarmed moving',
    'comparator probes. Their counters remain in the raw summaries.', '',
    'No deferred GetViewportImage or conversion call was admitted. Their timings',
    'are **N/A**, not zero. The delta-0 double diagnostic likewise acquired zero',
    'first/second images, so H-W versus H-I remains unresolved. Old-path fallback',
    'read timings are retained separately below and in `sweep-evidence.json`.',
    'The next best step is to repeat this sealed ZIP on an idle host and measure',
    'deferred event/read-entry latency before considering another scheduler. Keep',
    'the delta+8 ms gates and defaults unchanged; these loaded runs do not establish',
    'that D1 is impossible on an idle host or that the SDK acquisition cost is fixed.', '',
    '| Mode / profile | Hits / ticks | Fallbacks and frame reasons | Get p50 / p95 ms (n) | Conversion p50 / p95 ms (n) | All ring render→publish p50 / p95 ms (n) | Byte equal / mismatch | Metal assertions |',
    '| --- | --- | --- | --- | --- | --- | --- | --- |']
for row in report['rows']:
    mode = row['mode'] + ' / ' + row['motion']
    hit = 'N/A / 30' if row['mode'] == 'off' else f"{row['hits']} / {row['frames']}"
    refusal = 'N/A' if row['fallbacks'] is None else str(row['fallbacks']) + ': ' + ', '.join(
        f'{key}={value}' for key, value in row['refusal_reasons'].items())
    lines.append('| ' + ' | '.join((mode,hit,refusal,metric(row['get']),metric(row['conversion']),
        metric(row['render_to_publish']),bytes_result(row),str(row['metal_assertions']))) + ' |')
lines += ['',
    'Nearest-rank p50/p95; n is timing samples, not ring frames. Each split timer',
    'uses the last call at that read point in a tick and excludes the subsequent',
    'unarmed comparator probe. Failed reads can be timed. OFF timers cover the old',
    'prior-frame path; post35 timers cover its immediate native post-draw reads.',
    'All-ring age includes cache reuse and fallback frames and is **not phone',
    'presentation latency**. It does not represent a deferred fresh-frame result.',
    'Source-4 accepted-frame render→ring publication for post35 is:', '',
    '| Profile | Accepted render→publish p50 / p95 ms (n) |',
    '| --- | --- |']
for row in report['rows']:
    if row['mode'] == 'post35':
        lines.append('| ' + row['motion'] + ' | ' + metric(row['accepted_render_to_publish']) + ' |')
lines += ['',
    'Only post35 moving exercised byte equality in the final sweep (3 equal, 0',
    'mismatches). Stationary and refused D1 runs have zero sampled comparisons.',
    'Zero mismatches with zero samples does not demonstrate pixel equivalence.',
    'No D1 safety or sustained 30-fresh-fps claim follows from refusal-only runs.', '',
    'Every smoke is **loaded** because a recorded one-minute load exceeds 8.',
    'Launch and per-tick load values are preserved in every raw summary:', '',
    '| Mode / profile | Launch load | Per-tick load range | Mark |',
    '| --- | --- | --- | --- |']
for row in report['rows']:
    low,high=row['load_range']
    lines.append(f"| {row['mode']} / {row['motion']} | {row['load_at_launch']:.2f} | {low:.2f}–{high:.2f} | loaded |")
lines += ['', 'Old-path reads made while deferred candidates refused:', '',
    '| Mode / profile | Fallback Get p50 / p95 ms (n) | Fallback conversion p50 / p95 ms (n) |',
    '| --- | --- | --- |']
for row in report['rows']:
    if row['mode'] not in ('off', 'post35'):
        lines.append(f"| {row['mode']} / {row['motion']} | {metric(row['fallback_get'])} | {metric(row['fallback_conversion'])} |")
lines += ['',
    'For every delta <=14 ms, hits are 0%, below the required 90%. No accepted',
    'deferred acquisition or publication percentiles exist to meet the other',
    'thresholds. Matched OFF prior-read p95 is 9.685 ms stationary and 9.291 ms',
    'moving (thus the +2 ms limits are 11.685 and 11.291 ms). The decision is',
    'negative under the prescribed rule, with load/event admission as material',
    'limitations. GPU wait versus conversion/materialisation cannot be inferred.', '',
    'The launch guard recorded both `pgrep -f "scripts/acceptance/bench.py run"`',
    'and `~/.device-locks/devlock status` before each launch. Guard observations',
    'and any sixty-second polling waits are in each summary. It never started',
    'C4D while either forbidden condition was present. No physical phone was used.', '',
    'Initial attempts remain under `smoke-*` and `preliminary/`; they are not the',
    'final sealed-archive sweep. They include an OFF cleanup EPERM with no remaining',
    'known owned PIDs, a post35 capture-ack timeout, and a delta6 stale-observation',
    'timeout. GUI-only fixture deadlines were increased (600 s sampling, 60 s',
    'acknowledgment/observation) without relaxing native gates or physical-bench',
    'observation rules. After the queued-event deadline fix, all sixteen modes',
    'were repeated against the final ZIP. Read-only Computer Use observed the owned',
    'C4D running in inventory; exact-path AX observation timed out under load.',
    'There were no UI actions or permission/settings changes.', '',
    '## Sealed artifact and verification', '',
    f"Clean packaged implementation: `{build['c4d_source']['commit']}`.",
    'Final full suite: **387 passed, 1 skipped in 125.86 s**. The existing skip is',
    'the sibling-helper broker fixture. Native gate/production-body and Python',
    'sequence regressions include the early queued-event deadline assertion.', '',
    '| Artifact | SHA-256 |', '| --- | --- |',
    f"| ZIP | `{build['archive_sha256']}` |",
    f"| Native bridge | `{build['native_bridge_sha256']}` |",
    f"| Native source | `{build['native_source_sha256']}` |",
    f"| Frozen helper | `{build['helper_sha256']}` |", '',
    'Build reports `BUILD SUCCEEDED`. Archive audit, arm64/dependencies/signatures,',
    'all 50 manifest files, all 29 packaged Python files and native source coverage',
    'pass. Native/helper bytes match the preliminary artifact; only Python deadline',
    'guard/fixture evidence changed. Exact commands and results:', '']
for check in checks['checks']:
    lines += ['```sh', check['command'], '```',
              f"Result: exit {check['exit_code']}; {check['result']}.", '']
lines += ['```sh', 'PYTHONDONTWRITEBYTECODE=1 /Users/raphael/miniforge3/bin/python3 output/performance-release-36/run_sweep.py',
          'PYTHONDONTWRITEBYTECODE=1 /Users/raphael/miniforge3/bin/python3 output/performance-release-36/summarize_sweep.py',
          '```',
          'Both collectors exit 0. Individual smoke exit codes are 0 for OFF/post35',
          'and 1 for the twelve deferred admission failures. `sweep-commands.json`',
          'contains every exact child command, flag, exit code and timing; each',
          '`final-*/summary.json` contains raw per-frame/native evidence and checks.', '',
          '## Deliverables and physical verification', '',
          'Implementation commits: `accd2c7` (D1/timers/diagnostic/regressions),',
          '`01d0c52` (GUI-only fixture timeouts), `cb543ff` (queued-event deadline).',
          'The subsequent evidence commit seals this report. No merge or push.', '',
          'Changed files:', '']
changed=['Omniscient/lib/OmniscientMessage.py','Omniscient/lib/stream/runtime.py',
 'Omniscient/lib/stream/c4d_actions.py','Omniscient/lib/stream/native_boundary.py',
 'Omniscient/lib/stream/viewport_capture.py','native/c4d_bridge/src/omniscient_c4d_bridge.cpp',
 'native/c4d_bridge/include/post_draw_gate.h','native/c4d_bridge/include/omniscient_native_bridge.h',
 'test/native_post_draw_gate.cpp','test/native_post_draw_regressions.cpp',
 'test/test_stream_post_draw_gate.py','scripts/latency/c4d_latency_worker.py',
 'scripts/latency/run_c4d_frame_latency.py','docs/c4d-fresh-frame.md',
 'output/performance-release-36/ (build, check, sweep and copy evidence)']
lines += ['- `'+name+'`' for name in changed]
lines += ['',
    'The final ZIP/build folder is copied only to the explicitly authorized',
    '`/Users/raphael/Documents/GitHub/Omniscient/omniscient-cinema4d/output/performance-release-36/`.',
    '`copy-evidence.json` records matching file counts and hashes. The installed',
    'build 20, user preferences/scenes, iOS checkout and other worktrees were not',
    'write targets.', '',
    'Before any phone qualification, obtain accepted D1 samples under the unchanged',
    'delta+8 ms limits and meet the exact <=14-ms rule on matched lower-load runs.',
    'Then physically verify matched control/first-response tags against frozen',
    'Blender, >=29.9 distinct fresh frames/s, render-to-display latency/publish gaps,',
    'source-4 provenance, mouse orbit and ten-Hz updates, Viewport mode, stall/resume',
    'and recovery, recording keys and ten-minute playback, and clean shutdown with',
    'zero Metal assertions/byte mismatches. Watch for draw cancellation/artifacts:',
    'SDK draw-thread quiescence is not a documented GPU fence. The double-read',
    'diagnostic and accepted deferred-read renderer safety remain physically',
    'unverified. Keep all defaults unchanged.', '']
p=ROOT/'docs/c4d-fresh-frame.md'
s=p.read_text(); boundary=s.index('\n---\n\n# C4D fresh-frame candidate 35')
prefix=s[:boundary]
if '\n## Final build-36 results' in prefix:
    prefix=prefix[:prefix.index('\n## Final build-36 results')]
s=prefix+'\n'+'\n'.join(lines)+s[boundary:]
p.write_text(s)
