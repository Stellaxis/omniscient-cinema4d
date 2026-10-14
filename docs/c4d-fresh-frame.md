# C4D candidate 36 — deferred bare-read experiment

Workstream 7, branch `c4d-fresh-frame`. From build 41, post-draw publication is
ON by default; `OMNISCIENT_C4D_POST_DRAW_PUBLISH=0` disables it. Deferred read
remains OFF by default and requires that explicit post-draw OFF switch.
`OMNISCIENT_C4D_DEFERRED_READ_MS` accepts a finite number in 0..20; unset is OFF.
It is mutually exclusive with `OMNISCIENT_C4D_POST_DRAW_PUBLISH=1` (build 35's
single native draw). Invalid combinations fail validation in Python and native
plugin startup. `OMNISCIENT_C4D_DEFERRED_DOUBLE_READ=1` requires deferred delta=0.

The runtime completes its normal capture-due draw, arms the completed normal
pass, and posts a **separate** main-thread SDK event. A daemon timer posts delayed
events; delta=0 still queues an event, never calls the reader inline. No main-thread
sleep or extra draw is used. A queued event from a cancelled tick cannot consume
a newer tick before its draw-return-plus-delta deadline. Incoming controls/tickets
remain queued during the
gap, and ten-Hz document notifications are posted after the read. Worker capture
and optional forced/black/stale redraws cannot bypass this experiment's event.

Native first quiesces draw threads outside callback admission. It reuses build
35's thread, readiness, suspension, VIEWDRAWING, view/request/draw/Execute and
entered/exited generation checks. Arm and completed draw limits are delta+8 ms;
a callback after arming rejects the candidate. A refusal increments its reason
and deferred fallback count and reaches the unchanged old capture body without
another draw. Publication retains the normal DRAW_PASS pose/render epoch and
source=4 (`post_draw`); completion and publication epochs are separate telemetry.
A successful serial still suppresses the redundant old read, with the existing
every-tenth pending-request byte comparator.

Additive native counter IDs 50..71 expose prior/post/double read counts, isolated
GetViewportImage and conversion+resample totals/last samples, read completion,
render and native-cache publication epochs, and render-to-publication totals/last
samples. Failed reads are counted. Python tolerates old modules without these IDs.
The diagnostic acquires **both ImageRefs consecutively before converting either**;
second acquisition/conversion costs are separate, bytes are compared, and a
mismatch rejects publication. It never changes the first image's provenance.

Regression coverage extends the production-body native harness and gate table,
with default-OFF and build-35 call sequences, separate-event sequencing, deferred
refusal (including a read race and active draw), delta limits, mutual exclusion,
and render-epoch/read-completion provenance. The smoke fixture uses the production
scheduler/event and native reader. OFF has 30 prior-frame samples too. Each launch
records `pgrep -f "scripts/acceptance/bench.py run"` and `~/.device-locks/devlock
status`; it polls every 60 s for at most 90 min if a physical bench exists. One-minute
load is recorded at launch and per tick; any value >8 marks the smoke loaded.

Qualification rule (no default change): some delta <=14 ms must have acquisition
p95 <= matched OFF prior-read p95+2 ms, render-to-ring-publication p50 <=20 ms,
hits >=90%, zero Metal assertions and zero byte mismatches. Local results and
sealed build evidence are retained under `output/performance-release-36/`.
Physical phone qualification still needs matched control/first-response tags,
constant >=29.9 distinct fresh fps, recording/playback, mouse orbit, ten-Hz updates,
stalls/recovery and zero assertions/mismatches. SDK quiescence is not a GPU fence.

## Final build-36 results

**D1 does not qualify for a phone test in this sweep. Defaults remain OFF.**

All 16 final profiles used the exact sealed ZIP below, the frozen Blender 3.0.28
helper, one matching native image, disposable preferences under `output/s36/`,
and exactly 1280×720 output. Each produced 30 ring frames. Every final cleanup
list is empty; all runs recorded zero Metal assertions. Four OFF/build-35
fixtures passed. The twelve deferred fixtures are **failed admission results**,
not passing fresh-frame tests: all 360 frame attempts refused with `arm_expired`.
The per-frame native refusal reasons below exclude the extra unarmed moving
comparator probes. Their counters remain in the raw summaries.

No deferred GetViewportImage or conversion call was admitted. Their timings
are **N/A**, not zero. The delta-0 double diagnostic likewise acquired zero
first/second images, so H-W versus H-I remains unresolved. Old-path fallback
read timings are retained separately below and in `sweep-evidence.json`.
The next best step is to repeat this sealed ZIP on an idle host and measure
deferred event/read-entry latency before considering another scheduler. Keep
the delta+8 ms gates and defaults unchanged; these loaded runs do not establish
that D1 is impossible on an idle host or that the SDK acquisition cost is fixed.

| Mode / profile | Hits / ticks | Fallbacks and frame reasons | Get p50 / p95 ms (n) | Conversion p50 / p95 ms (n) | All ring render→publish p50 / p95 ms (n) | Byte equal / mismatch | Metal assertions |
| --- | --- | --- | --- | --- | --- | --- | --- |
| off / stationary | N/A / 30 | N/A | 6.988 / 9.685 (23) | 11.301 / 16.480 (23) | 785.017 / 7302.173 (30) | N/A | 0 |
| off / moving | N/A / 30 | N/A | 6.976 / 9.291 (9) | 12.897 / 14.512 (9) | 3250.912 / 14708.394 (30) | N/A | 0 |
| post35 / stationary | 17 / 30 | 13: draw_expired=13 | 8.587 / 10.436 (17) | 12.868 / 13.204 (17) | 26.641 / 9857.255 (30) | 0 / 0 | 0 |
| post35 / moving | 16 / 30 | 14: draw_expired=14 | 8.823 / 12.539 (16) | 12.713 / 16.974 (16) | 30.112 / 2846.012 (30) | 3 / 0 | 0 |
| delta0 / stationary | 0 / 30 | 30: arm_expired=30 | N/A | N/A | 2176.573 / 37563.512 (30) | 0 / 0 | 0 |
| delta0 / moving | 0 / 30 | 30: arm_expired=30 | N/A | N/A | 641.067 / 2461.484 (30) | 0 / 0 | 0 |
| delta6 / stationary | 0 / 30 | 30: arm_expired=30 | N/A | N/A | 492.083 / 790.149 (30) | 0 / 0 | 0 |
| delta6 / moving | 0 / 30 | 30: arm_expired=30 | N/A | N/A | 848.149 / 2193.623 (30) | 0 / 0 | 0 |
| delta10 / stationary | 0 / 30 | 30: arm_expired=30 | N/A | N/A | 422.783 / 6578.446 (30) | 0 / 0 | 0 |
| delta10 / moving | 0 / 30 | 30: arm_expired=30 | N/A | N/A | 968.266 / 2157.528 (30) | 0 / 0 | 0 |
| delta14 / stationary | 0 / 30 | 30: arm_expired=30 | N/A | N/A | 838.236 / 5404.608 (30) | 0 / 0 | 0 |
| delta14 / moving | 0 / 30 | 30: arm_expired=30 | N/A | N/A | 580.726 / 2155.867 (30) | 0 / 0 | 0 |
| delta18 / stationary | 0 / 30 | 30: arm_expired=30 | N/A | N/A | 166.176 / 341.612 (30) | 0 / 0 | 0 |
| delta18 / moving | 0 / 30 | 30: arm_expired=30 | N/A | N/A | 258.388 / 439.312 (30) | 0 / 0 | 0 |
| double0 / stationary | 0 / 30 | 30: arm_expired=30 | N/A | N/A | 353.550 / 789.697 (30) | 0 / 0 | 0 |
| double0 / moving | 0 / 30 | 30: arm_expired=30 | N/A | N/A | 797.812 / 2432.077 (30) | 0 / 0 | 0 |

Nearest-rank p50/p95; n is timing samples, not ring frames. Each split timer
uses the last call at that read point in a tick and excludes the subsequent
unarmed comparator probe. Failed reads can be timed. OFF timers cover the old
prior-frame path; post35 timers cover its immediate native post-draw reads.
All-ring age includes cache reuse and fallback frames and is **not phone
presentation latency**. It does not represent a deferred fresh-frame result.
Source-4 accepted-frame render→ring publication for post35 is:

| Profile | Accepted render→publish p50 / p95 ms (n) |
| --- | --- |
| stationary | 24.969 / 28.532 (17) |
| moving | 25.293 / 31.189 (16) |

Only post35 moving exercised byte equality in the final sweep (3 equal, 0
mismatches). Stationary and refused D1 runs have zero sampled comparisons.
Zero mismatches with zero samples does not demonstrate pixel equivalence.
No D1 safety or sustained 30-fresh-fps claim follows from refusal-only runs.

Every smoke is **loaded** because a recorded one-minute load exceeds 8.
Launch and per-tick load values are preserved in every raw summary:

| Mode / profile | Launch load | Per-tick load range | Mark |
| --- | --- | --- | --- |
| off / stationary | 34.34 | 34.74–46.34 | loaded |
| off / moving | 89.35 | 132.35–148.47 | loaded |
| post35 / stationary | 126.32 | 141.87–175.58 | loaded |
| post35 / moving | 170.39 | 130.73–153.19 | loaded |
| delta0 / stationary | 137.12 | 135.97–150.98 | loaded |
| delta0 / moving | 116.10 | 84.37–98.12 | loaded |
| delta6 / stationary | 76.25 | 61.59–66.87 | loaded |
| delta6 / moving | 61.15 | 58.21–80.51 | loaded |
| delta10 / stationary | 110.38 | 198.07–228.89 | loaded |
| delta10 / moving | 175.10 | 121.88–135.30 | loaded |
| delta14 / stationary | 170.36 | 243.35–315.08 | loaded |
| delta14 / moving | 259.01 | 152.91–196.18 | loaded |
| delta18 / stationary | 138.21 | 89.53–102.17 | loaded |
| delta18 / moving | 77.77 | 58.29–64.51 | loaded |
| double0 / stationary | 51.56 | 41.50–46.86 | loaded |
| double0 / moving | 42.48 | 44.35–120.38 | loaded |

Old-path reads made while deferred candidates refused:

| Mode / profile | Fallback Get p50 / p95 ms (n) | Fallback conversion p50 / p95 ms (n) |
| --- | --- | --- |
| delta0 / stationary | 7.308 / 9.698 (11) | 12.720 / 14.117 (11) |
| delta0 / moving | 8.983 / 8.983 (1) | 10.863 / 10.863 (1) |
| delta6 / stationary | 6.964 / 21.209 (30) | 10.701 / 12.268 (30) |
| delta6 / moving | 16.401 / 16.401 (1) | 11.276 / 11.276 (1) |
| delta10 / stationary | 6.442 / 7.487 (25) | 10.972 / 12.484 (25) |
| delta10 / moving | 8.472 / 8.472 (1) | 11.560 / 11.560 (1) |
| delta14 / stationary | 6.515 / 8.644 (18) | 10.667 / 12.635 (18) |
| delta14 / moving | 7.261 / 7.261 (1) | 11.205 / 11.205 (1) |
| delta18 / stationary | 6.150 / 7.440 (30) | 11.094 / 11.316 (30) |
| delta18 / moving | 6.599 / 6.599 (1) | 10.771 / 10.771 (1) |
| double0 / stationary | 7.059 / 15.991 (29) | 11.095 / 12.449 (29) |
| double0 / moving | 7.623 / 7.623 (1) | 11.163 / 11.163 (1) |

For every delta <=14 ms, hits are 0%, below the required 90%. No accepted
deferred acquisition or publication percentiles exist to meet the other
thresholds. Matched OFF prior-read p95 is 9.685 ms stationary and 9.291 ms
moving (thus the +2 ms limits are 11.685 and 11.291 ms). The decision is
negative under the prescribed rule, with load/event admission as material
limitations. GPU wait versus conversion/materialisation cannot be inferred.

The launch guard recorded both `pgrep -f "scripts/acceptance/bench.py run"`
and `~/.device-locks/devlock status` before each launch. Guard observations
and any sixty-second polling waits are in each summary. It never started
C4D while either forbidden condition was present. No physical phone was used.

Initial attempts remain under `smoke-*` and `preliminary/`; they are not the
final sealed-archive sweep. They include an OFF cleanup EPERM with no remaining
known owned PIDs, a post35 capture-ack timeout, and a delta6 stale-observation
timeout. GUI-only fixture deadlines were increased (600 s sampling, 60 s
acknowledgment/observation) without relaxing native gates or physical-bench
observation rules. After the queued-event deadline fix, all sixteen modes
were repeated against the final ZIP. Read-only Computer Use observed the owned
C4D running in inventory; exact-path AX observation timed out under load.
There were no UI actions or permission/settings changes.

## Sealed artifact and verification

Clean packaged implementation: `cb543ff83807e46f47f14db2e613ea870a399749`.
Final full suite: **387 passed, 1 skipped in 125.86 s**. The existing skip is
the sibling-helper broker fixture. Native gate/production-body and Python
sequence regressions include the early queued-event deadline assertion.

| Artifact | SHA-256 |
| --- | --- |
| ZIP | `a259ace944906d22319f13e91b9346a14b1e5aa899d0edaf6d8a3ae15e188081` |
| Native bridge | `095b6a6fc089ebf67d1ddf09ea8f789d0623a823c68153c6fd204957225fee4e` |
| Native source | `6c8a73ae4d1cfa7972dae64d84f3e5d4562e46123440b9f473ba765d79ed33f1` |
| Frozen helper | `46b70a92a6d63d588f1a445542734c4715600d2b1f40ce2e681a1032ae3e6dd3` |

Build reports `BUILD SUCCEEDED`. Archive audit, arm64/dependencies/signatures,
all 50 manifest files, all 29 packaged Python files and native source coverage
pass. Native/helper bytes match the preliminary artifact; only Python deadline
guard/fixture evidence changed. Exact commands and results:

```sh
OMNISCIENT_TEST_MAYA_ROOT=/Users/raphael/Documents/GitHub/Omniscient/omniscient-maya PYTHONDONTWRITEBYTECODE=1 /Users/raphael/miniforge3/bin/python3 -m pytest -q test/
```
Result: exit 0; 387 passed, 1 skipped in 125.86s (0:02:05); final source after deadline guard.

```sh
OMNISCIENT_TEST_MAYA_ROOT=/Users/raphael/Documents/GitHub/Omniscient/omniscient-maya PYTHONDONTWRITEBYTECODE=1 /Users/raphael/miniforge3/bin/python3 -m pytest -q test/test_stream_post_draw_gate.py test/test_c4d_frame_latency_runner.py
```
Result: exit 0; 57 passed in 25.12s; preliminary focused check before queued-event guard (covered again by final full suite).

```sh
OMNISCIENT_TEST_MAYA_ROOT=/Users/raphael/Documents/GitHub/Omniscient/omniscient-maya PYTHONDONTWRITEBYTECODE=1 /Users/raphael/miniforge3/bin/python3 -m pytest -q test/test_c4d_frame_latency_runner.py
```
Result: exit 0; 28 passed in 3.54s after GUI-only acknowledgment/observation timeout adjustment.

```sh
XCODE_XCCONFIG_FILE="$PWD/output/performance-release-36/xcode27-sdk2026.xcconfig" PYTHONDONTWRITEBYTECODE=1 /Users/raphael/miniforge3/bin/python3 package.py --offline --helper-root output/build33-inputs/helper --blender-root output/build33-inputs/blender --shared-helper-package /Users/raphael/Documents/GitHub/Omniscient/omniscient-blender-private/output/add-on-omniscient-v3.0.28.zip --native-developer-dir /Applications/Xcode.app/Contents/Developer --native-build-dir native/c4d_bridge/_sdk_build_release34_current --output-dir output/performance-release-36 --candidate-build 36
```
Result: exit 0; BUILD SUCCEEDED; final sealed build 36 from clean cb543ff; unchanged native/helper bytes.

```sh
PYTHONDONTWRITEBYTECODE=1 /Users/raphael/miniforge3/bin/python3 package.py --audit output/performance-release-36/Omniscient_c4d_v1.0.2-macos-arm64-stream.zip
```
Result: exit 0; Audit passed: macos-arm64; dependency/signature/helper checks.

```sh
PYTHONDONTWRITEBYTECODE=1 /Users/raphael/miniforge3/bin/python3 output/performance-release-36/verify_build.py
```
Result: exit 0; 50 manifest files, 29 Python files, native digest, helper and artifact hashes match.

```sh
git diff --check
```
Result: exit 0; passed.

```sh
PYTHONDONTWRITEBYTECODE=1 /Users/raphael/miniforge3/bin/python3 output/performance-release-36/verify_sweep.py
```
Result: exit 0; 16 exact sealed-archive smokes; 480 ring frames; clean cleanup; zero assertions; 360 deferred arm-expiry refusals; diagnostic not sampled.

```sh
PYTHONDONTWRITEBYTECODE=1 /Users/raphael/miniforge3/bin/python3 output/performance-release-36/run_sweep.py
PYTHONDONTWRITEBYTECODE=1 /Users/raphael/miniforge3/bin/python3 output/performance-release-36/summarize_sweep.py
```
Both collectors exit 0. Individual smoke exit codes are 0 for OFF/post35
and 1 for the twelve deferred admission failures. `sweep-commands.json`
contains every exact child command, flag, exit code and timing; each
`final-*/summary.json` contains raw per-frame/native evidence and checks.

## Deliverables and physical verification

Implementation commits: `accd2c7` (D1/timers/diagnostic/regressions),
`01d0c52` (GUI-only fixture timeouts), `cb543ff` (queued-event deadline).
The subsequent evidence commit seals this report. No merge or push.

Changed files:

- `Omniscient/lib/OmniscientMessage.py`
- `Omniscient/lib/stream/runtime.py`
- `Omniscient/lib/stream/c4d_actions.py`
- `Omniscient/lib/stream/native_boundary.py`
- `Omniscient/lib/stream/viewport_capture.py`
- `native/c4d_bridge/src/omniscient_c4d_bridge.cpp`
- `native/c4d_bridge/include/post_draw_gate.h`
- `native/c4d_bridge/include/omniscient_native_bridge.h`
- `test/native_post_draw_gate.cpp`
- `test/native_post_draw_regressions.cpp`
- `test/test_stream_post_draw_gate.py`
- `scripts/latency/c4d_latency_worker.py`
- `scripts/latency/run_c4d_frame_latency.py`
- `docs/c4d-fresh-frame.md`
- `output/performance-release-36/ (build, check, sweep and copy evidence)`

The final ZIP/build folder is copied only to the explicitly authorized
`/Users/raphael/Documents/GitHub/Omniscient/omniscient-cinema4d/output/performance-release-36/`.
`copy-evidence.json` records matching file counts and hashes. The installed
build 20, user preferences/scenes, iOS checkout and other worktrees were not
write targets.

Before any phone qualification, obtain accepted D1 samples under the unchanged
delta+8 ms limits and meet the exact <=14-ms rule on matched lower-load runs.
Then physically verify matched control/first-response tags against frozen
Blender, >=29.9 distinct fresh frames/s, render-to-display latency/publish gaps,
source-4 provenance, mouse orbit and ten-Hz updates, Viewport mode, stall/resume
and recovery, recording keys and ten-minute playback, and clean shutdown with
zero Metal assertions/byte mismatches. Watch for draw cancellation/artifacts:
SDK draw-thread quiescence is not a documented GPU fence. The double-read
diagnostic and accepted deferred-read renderer safety remain physically
unverified. Keep all defaults unchanged.

---

# C4D fresh-frame candidate 35 — one synchronous draw per capture tick

Workstream 3c on `c4d-fresh-frame`, based on `c980046`. The scheduling change is
complete; the requested moving read-plus-draw performance target is **not met**.
Post-draw publication remains OFF unless the environment value is exactly `1`.
No physical-phone run, merge, push, or installed-plugin update was performed.

The clean packaged implementation commit is
`27683b8fb3884d52f3ebe82712f0385e32a8d21d`. The following evidence commit also
retains two external smoke-fixture improvements: a 120-second stationary sample
allowance and a timer around the OFF native capture ABI. Those fixture scripts
are copied into disposable runs and are not packaged plugin changes.

## Draw ownership and refusal handling

`flush_redraw(capture_due=True)` keeps its document notifications and ten-Hz
notification policy. After that preparation it offers the optional
`ArmCaptureDueDraw(1)` handoff. Only acceptance skips the runtime synchronous
draw. An unavailable/old native module, suspended capture, offscreen capture,
or refused arm retains the runtime redraw and old capture path.

The new pre-draw admission checks the current view, readiness, thread, drawing
state, request/arm age and draw/Execute serials. It does not require a recent
previous completed draw: this ticket owns a new draw. After drawing, the existing
completed-normal-pass gate, including its eight-ms age limit, still applies.

`TryPostDrawPublish` owns exactly one `DrawViews` with
`NO_THREAD | NO_ANIMATION | ONLY_BASEDRAW`, omitting
`PRIVATE_NO_WAIT_GL_FINISHED`. Both `StopDrawViewsThread` calls remain outside
admission. Entered/exited accounting, completed auxiliary-pass allowance,
normal-pass provenance, immediate `VIEWDRAWING` check, scratch-buffer read and
final generation validation remain intact. All six build-34 review regressions
still pass. The control-tag ring and matrix policy are unchanged.

A refusal before any `DrawViews` returns the additive `DRAW_REQUIRED` status.
Python completes the runtime draw and retries unarmed through the old native
capture body. A refusal after a draw falls straight through the old native body;
it increments `post_draw_fallback_after_draw` and does not request another draw.
Native counters 19..21 count draws, refusals after drawing, and synchronous draw
nanoseconds. The old counter IDs retain their meanings.

While the owned native draw is executing, its pre-draw Execute producer does not
read the preceding framebuffer. Its normal request/dimension/suspension/idle
checks remain before that bypass. Unarmed pending-request comparator probes keep
the existing cache matching and every-tenth verification behavior. Delegated
ticks also suppress optional forced, black-retry and stale-recovery redraws.
Finishing a tick cancels any unused handoff; if capture was skipped entirely,
the runtime completes its draw. Flag OFF retains the old call sequence and does
not bind or call the new arm export.

## Checks and build

Interpreter: `/Users/raphael/miniforge3/bin/python3`, Python 3.12.8, pytest 8.4.1.
The full requested suite passed: **373 passed, 1 skipped in 94.36 s**. The skip is
the existing sibling-helper broker test. Seven Python sequence cases count one
draw for acceptance, refusal before drawing, fallback after drawing, OFF, old
modules, skipped capture and refused arm. A seventh native production-body case
counts production dispatch/draws, a stale previous draw, the Execute bypass,
refusal before drawing, failed draw/read race fallback, and OFF. The six earlier
native cases and production gate table also pass.

The focused native/runtime/runner suite passed **43 tests in 9.86 s**. After the
external fixture-only changes, the runner suite passed **28 tests in 0.40 s**.
`git diff --check` passes. Exact commands and results are retained in
`output/performance-release-35/checks.json`.

Build 35 reports `BUILD SUCCEEDED`; archive audit, arm64/dependency/signature
checks, all 50 manifest files, all 29 packaged Python files and the native-source
digest pass. The helper bytes match frozen Blender 3.0.28 exactly. The initial
fresh SDK build was cancelled by signalling only its owned descendant processes;
the final build reused this worktree's retained SDK framework cache under
`_sdk_build_release34_current` and recompiled the changed bridge. The sealed
build-34 ZIP was not changed. Cancellation evidence and both attempt logs remain
in the build-35 output directory.

| Artifact | SHA-256 |
| --- | --- |
| ZIP | `04ff07d9aa30210f97086771412cb7e6bca449c6e7b966db1fbb28e6f63715b8` |
| Packaged native bridge | `1063ea7d7fa64beae0dec84c5c0c7df1cdcb0cdeeee4a672289e35d7cbb09810` |
| Frozen helper | `46b70a92a6d63d588f1a445542734c4715600d2b1f40ce2e681a1032ae3e6dd3` |
| Native source digest | `6c700894ec46de268ba272e3158ea7b12b5336c9e977e6c9171e5e047dcc7adf` |

```sh
OMNISCIENT_TEST_MAYA_ROOT=/Users/raphael/Documents/GitHub/Omniscient/omniscient-maya PYTHONDONTWRITEBYTECODE=1 /Users/raphael/miniforge3/bin/python3 -m pytest -q test/
XCODE_XCCONFIG_FILE="$PWD/output/performance-release-35/xcode27-sdk2026.xcconfig" PYTHONDONTWRITEBYTECODE=1 /Users/raphael/miniforge3/bin/python3 package.py --offline --helper-root output/build33-inputs/helper --blender-root output/build33-inputs/blender --shared-helper-package /Users/raphael/Documents/GitHub/Omniscient/omniscient-blender-private/output/add-on-omniscient-v3.0.28.zip --native-developer-dir /Applications/Xcode.app/Contents/Developer --native-build-dir native/c4d_bridge/_sdk_build_release34_current --output-dir output/performance-release-35 --candidate-build 35
PYTHONDONTWRITEBYTECODE=1 /Users/raphael/miniforge3/bin/python3 package.py --audit output/performance-release-35/Omniscient_c4d_v1.0.2-macos-arm64-stream.zip
PYTHONDONTWRITEBYTECODE=1 /Users/raphael/miniforge3/bin/python3 output/performance-release-35/verify_build.py
git diff --check
```

## Isolated local smoke results

All final runs use that sealed ZIP, one matching loaded native image, disposable
preferences under `output/s35/`, and owned-process cleanup. Computer Use observed
the owned C4D startup; an ON accessibility read reported `cannotComplete`, without
any UI action or preference change. Each final profile is exactly 1280×720.

| Final smoke | Draws per tick | Hits | Read mean / p95 ms | Read + draw mean / p95 ms | Capture − render p50 ms | Byte compares | Metal assertions |
| --- | --- | --- | --- | --- | --- | --- | --- |
| OFF `smoke-off-02` | 1 runtime (one sample) | N/A | ≤32.49 / ≤32.49* | N/A | N/A | N/A | 0 |
| Stationary ON `smoke-on-02` | 1 × 30, all native | 26 / 30 | 47.78 / 78.15 | 52.43 / 84.73 | 1.2–1.3 | 0 equal / 0 mismatch | 0 |
| Moving ON `smoke-moving-01` | 1 × 30: 28 native + 2 runtime | 26 / 30 | 59.28 / 83.76 | 62.78 / 86.09 | 1.2–1.3 | 5 equal / 0 mismatch | 0 |

*OFF has no isolated native read timer. Its fresh capture ABI call measured
32.489292 ms, including read, cache publication and pose copying, so this is a
read-time upper bound for that single acquisition, not an isolated read mean.
The fixture-only timer leaves the production OFF capture/draw sequence intact.
ON timing comes from per-frame native counter deltas for the 26 actual reads;
p95 is nearest rank. Read-plus-draw excludes other native/host/Python overhead
and fallback-path reads. Age is capture start minus normal DRAW_PASS epoch,
reported in a 0.1-ms histogram bin; it does not measure read completion or phone
presentation.

Stationary has four refusals after drawing, all draw expiry. Moving has two arm
expiries before drawing (runtime redraw + unarmed retry), and two draw expiries
after drawing (old-path fallback without a second draw). These real anomalies
exercise both refusal paths with one draw each. Moving's 30 extra unarmed
comparator probes and their preparation/draw commands are outside the stream
frame count. Its 62 native attempts comprise 30 frame attempts, 30 probes and two
unarmed retries. There are no probe failures. All final cleanup lists are empty.
The counted draws are explicit synchronous `DrawViews` calls in the capture
handoff, not every autonomous/internal renderer draw.

The first stationary run reached its old 30-second deadline after 18 samples
(9 hits, 9 draw-expiry fallbacks), all with one draw and zero assertions. It is
retained as failed fixture evidence, not passing acceptance. The final stationary
fixture uses the same 120-second sample allowance as moving. The earlier OFF
run also passed; OFF was repeated solely to add the capture-ABI timing bound.

```sh
OMNISCIENT_C4D_POST_DRAW_PUBLISH=0 PYTHONDONTWRITEBYTECODE=1 /Users/raphael/miniforge3/bin/python3 scripts/latency/run_c4d_frame_latency.py --archive output/performance-release-35/Omniscient_c4d_v1.0.2-macos-arm64-stream.zip --preflight-only --output-dir output/performance-release-35/smoke-off-02 --sandbox-root output/s35 --maya-root /Users/raphael/Documents/GitHub/Omniscient/omniscient-maya --host-ip 127.0.0.1
OMNISCIENT_C4D_POST_DRAW_PUBLISH=1 PYTHONDONTWRITEBYTECODE=1 /Users/raphael/miniforge3/bin/python3 scripts/latency/run_c4d_frame_latency.py --archive output/performance-release-35/Omniscient_c4d_v1.0.2-macos-arm64-stream.zip --preflight-only --output-dir output/performance-release-35/smoke-on-02 --sandbox-root output/s35 --maya-root /Users/raphael/Documents/GitHub/Omniscient/omniscient-maya --host-ip 127.0.0.1
OMNISCIENT_C4D_POST_DRAW_PUBLISH=1 PYTHONDONTWRITEBYTECODE=1 /Users/raphael/miniforge3/bin/python3 scripts/latency/run_c4d_frame_latency.py --archive output/performance-release-35/Omniscient_c4d_v1.0.2-macos-arm64-stream.zip --preflight-only --preflight-moving --output-dir output/performance-release-35/smoke-moving-01 --sandbox-root output/s35 --maya-root /Users/raphael/Documents/GitHub/Omniscient/omniscient-maya --host-ip 127.0.0.1
```

## Remaining performance blocker and phone qualification

The moving mean **62.78 ms** is above the requested **well-under-33-ms** budget.
The one-draw acceptance passes; performance acceptance remains open. No measured
readback improvement over build 34's 47.122-ms moving read mean can be claimed.
These separate runs are not a matched load-controlled comparison. Full GUI
capture-tick mean / p95 were 407.53 / 1099.47 ms moving, and
726.49 / 1345.03 ms stationary; they are explicit commands rather than a video
clock benchmark and do not establish sustained 30 fresh fps.

Next best work is to profile `GetViewportImage` GPU waiting separately from pixel
conversion/resampling and the complete capture/publication path, then optimize
against matching pixels and scene/receiver/helper conditions. Keep the current
safe flags, admission gates and default OFF. The retained SDK still provides no
explicit Metal GPU-completion guarantee or renderer-wide exclusion lease; the
build-34 contract discussion below continues to apply. Zero local assertions
and byte mismatches do not establish renderer safety in every scene.

Physical phone verification still requires matched controls/first responses and
tags; >=29.9 distinct fresh acquisitions/s; source-4 capture-minus-render p50
<5 ms; eligible hits/tags >=95%; draw/capture budgets and <=66.7-ms publish gaps;
recording keys and ten-minute playback; Viewport mode, mouse orbit, 10-Hz document
updates, stalls/recovery and clean shutdown with zero assertions/mismatches.
The user's iOS checkout, preferences/scenes, installed build 20 and other
worktrees were not used as write targets.

Changed files:

- `Omniscient/lib/stream/c4d_actions.py`, `native_boundary.py`, `runtime.py`,
  `viewport_capture.py`.
- `native/c4d_bridge/src/omniscient_c4d_bridge.cpp`,
  `native/c4d_bridge/include/omniscient_native_bridge.h`, `post_draw_gate.h`.
- `test/native_post_draw_regressions.cpp`, `test/test_stream_post_draw_gate.py`,
  `test/test_c4d_frame_latency_runner.py`.
- `scripts/latency/c4d_latency_worker.py`, `scripts/latency/run_c4d_frame_latency.py`.
- This report and retained build/check/hash/smoke evidence under
  `output/performance-release-35/`.

---

# C4D fresh-frame candidate 34 — review fixes

Build 34 supersedes the build-33 behavior described in the historical section
below. Post-draw publication remains OFF unless the environment value is exactly
`1`. The flag-OFF native capture bodies keep their old read/caching behavior;
control attribution telemetry changes independently.

## Review decisions and regression evidence

1. Execute verification sampling now follows pending-request, dimensions,
   suspension and idle checks, and rechecks request/suspension immediately before
   reading. The reviewer’s suspended tenth-skip sequence performs no read.
2. An eligible arm now authorizes an additional native synchronous redraw of the
   selected BaseDraw. `TryPostDrawPublish` owns that `DrawViews` return and the
   immediate read within one main-thread call, without an event-loop turn.
   `StopDrawViewsThread` runs outside admission before drawing and again after
   success. The flags are `NO_THREAD | NO_ANIMATION | ONLY_BASEDRAW`; `PRIVATE_NO_WAIT_GL_FINISHED` is omitted. `VIEWDRAWING` is
   checked immediately before readback. This conservative extra draw has a
   performance cost which requires phone measurement before default enablement.
3. Callback entered/exited counters are compared under admission, along with
   the normal draw’s Execute serial. An Execute announced but awaiting admission
   cannot disappear into the capture baseline. Reset invalidations advance both
   counters. Entry during readback invalidates the candidate.
4. Execute skipping validates cache document, resolved view, dimensions, flags,
   byte count and draw serial against the pending request.
5. Tags select the newest apply preceding the pixel’s recorded DRAW_PASS epoch
   before testing pose or expiry. A newer mismatched/expired apply blocks older
   entries. A=303 / B=500 / PA draw=600 stays untagged; draw=404 retains A.
6. Only successful normal DRAW_PASS callbacks update post-draw completion state.
   Highlight and AFTER_CLEAR callbacks cannot refresh its serial, view, main-thread
   flag or timestamp. Completed auxiliary passes inside our synchronous draw are
   allowed; pending callbacks or entry after its return invalidate admission.
7. `flush_redraw(capture_due=True)` returns the actual synchronous-draw result,
   so a failed draw cannot cause runtime to arm an older completed draw.

Sample mismatches invalidate the post-draw marker, resume the old Execute
producer, and latch a refusal for that capture. Refused gates, failed/unchanged
synchronous draws, unexpected generations, read failure/black and comparison
anomalies all count and fall through to the old native capture path. Candidate
bytes are never published before final validation.

The six native regressions execute the production function bodies against a
fake host. All six abort against `55f5541` at their intended assertions (see
`output/performance-release-34/native-regressions-before.log`). Python regressions
also fail before the fix for recurring-pose attribution and DrawViews=False.
These are scheduling/behavior checks, not evidence of renderer safety.

## Local SDK evidence and unresolved contract

The retained SDK root is `/Users/raphael/SDKs/Maxon/Cinema4D/current`.
`frameworks/cinema.framework/source/c4d_general.h:792` says
“Stops all draw views thread.” Its DrawViews comment at lines 885–890 says
“Must be called from the main thread.” and returns true on success.
`frameworks/cinema.framework/source/ge_prepass.h:2884` explicitly describes
`NO_THREAD` as “Synchronous call.” Line 2898 declares:

```cpp
PRIVATE_NO_WAIT_GL_FINISHED = (1 << 3), ///< @markPrivate
```

This proves the flag’s identity and our omission of it, but **does not prove a
Metal GPU-completion contract**. No explicit wait/completion guarantee is present
in the retained headers. The requested header text proving those semantics is
therefore unavailable; inference from the flag name must not be represented as
proof. Next best evidence is same-call synchronous drawing, stopping draw workers,
final host-state checks, moving byte comparisons, and isolated assertion scans.
There is no documented renderer-wide exclusion lease: an internal renderer stage
could precede our hook’s admission. Live scene/phone stress remains necessary,
and even an assertion-free smoke does not establish safety for every renderer.

## Build 34 results

The final sealed archive uses clean source commit
`0181523e1b6af9c798d02c2884b162c43d1a5b62`; the native-source and all 29 packaged
Python file hashes match this worktree. Its manifest covers 50 files. Native
rebuild reports `BUILD SUCCEEDED`; archive audit and arm64/dependency/signature
checks pass. Helper bytes still match frozen Blender 3.0.28 exactly. The later
moving-smoke worker changes are external fixture tooling copied into each run,
not packaged plugin changes.

Final full suite: **365 passed, 1 skipped in 62.29 s**. The skip remains the existing
sibling-helper broker test. Interpreter: `/Users/raphael/miniforge3/bin/python3`
(Python 3.12.8, pytest 8.4.1). Exact commands/results are also retained in
`output/performance-release-34/checks.json`.

| Artifact | SHA-256 |
| --- | --- |
| ZIP | `4ce4751f8577c5b748ff03f6532647a6f006aeb880f0e1f0a667946d707cd134` |
| Packaged native bridge | `57c442fd151cba9d60a850ac395faa987c6f606fe41c258e2f1600af3b13808c` |
| Frozen helper | `46b70a92a6d63d588f1a445542734c4715600d2b1f40ce2e681a1032ae3e6dd3` |
| Native source digest | `3d2e12e83010f915861671aede2d3e1acc4cd9ed73c5745fad3f0470831d355f` |

```sh
OMNISCIENT_TEST_MAYA_ROOT=/Users/raphael/Documents/GitHub/Omniscient/omniscient-maya PYTHONDONTWRITEBYTECODE=1 python3 -m pytest -q test/
XCODE_XCCONFIG_FILE="$PWD/output/performance-release-34/xcode27-sdk2026.xcconfig" PYTHONDONTWRITEBYTECODE=1 python3 package.py --offline --helper-root output/build33-inputs/helper --blender-root output/build33-inputs/blender --shared-helper-package /Users/raphael/Documents/GitHub/Omniscient/omniscient-blender-private/output/add-on-omniscient-v3.0.28.zip --native-developer-dir /Applications/Xcode.app/Contents/Developer --native-build-dir native/c4d_bridge/_sdk_build_release34_current --output-dir output/performance-release-34 --candidate-build 34
PYTHONDONTWRITEBYTECODE=1 python3 package.py --audit output/performance-release-34/Omniscient_c4d_v1.0.2-macos-arm64-stream.zip
PYTHONDONTWRITEBYTECODE=1 python3 output/performance-release-34/verify_build.py
git diff --check
```

The moving smoke explicitly issues an extra **unarmed** native request after
its real frame and executes C4D’s expression preparation/synchronous draw. That
exercises the original Execute tenth-skip comparator on a genuine pending
request. The extra probes are not published as stream frames and must be
excluded when interpreting the moving run’s hit ratio. The moving fixture alone
sets `OMNISCIENT_C4D_AUTO_DOWNSCALE=0` in its disposable child environment to keep
the requested 1280×720 image; the production adaptive default is unchanged. It
snapshots each actual written metadata row before expression/document events can
invalidate the cached diagnostic row.

Earlier attempts remain local evidence: the first sealed candidate at `688d44d`
passed flag OFF but safely refused all 31 flag-ON captures (completed auxiliary
passes were being treated as generation races). `0181523` corrects that accounting
while preserving pending callback rejection; the final stationary flag-ON run
has 30/30 hits, age p50 0.5–0.6 ms, and zero assertions. Moving attempt 01 exercised
14 equal comparisons before a not-ready extra probe caused a fixture error;
attempt 02 continued counting these probes but failed the requested 720p profile
because production auto-downscale reduced dimensions. Zero mismatches/assertions
in either attempt do not make those failed fixtures passing evidence. Their
summaries and captured states remain under the named output directory.

| Final run | Result | Post-draw evidence | Assertions / cleanup |
| --- | --- | --- | --- |
| `smoke-off-02` | passed | exact native 1280×720 frame; no post-draw counters probed | 0 / clean |
| `smoke-on-02` | passed | 30 attempts / 30 hits; p50 0.5–0.6 ms; no comparisons | 0 / clean |
| `smoke-moving-03` | passed | 30 camera moves; 29 frame hits, 1 draw-expiry fallback; 30 extra unarmed probes; 5 equal comparisons / 0 mismatches; p50 1.3–1.4 ms | 0 / clean |

Moving native readback totals 1,366.549212 ms over 29 hits (mean **47.122 ms**);
stationary totals 446.559958 ms over 30 hits (mean **14.885 ms**). The age histogram
measures capture start minus recorded normal draw epoch, not read completion or
phone presentation. These explicit GUI commands are not a video-clock test; the
moving read cost does not demonstrate sustained 30 fresh fps. The extra redraw,
GPU/read costs, throttling and fallbacks need full physical-phone measurement.

All final launches use the exact sealed ZIP, disposable preferences under
`output/s34/`, one matching loaded native image, and only owned-process cleanup.
Computer Use observed the disposable C4D scene. No physical phone run was performed. The
default stays OFF; pending physical acceptance remains the full checklist in the
historical section: matched controls/first response and tags, >=29.9 distinct
fresh frames/s, source-4 p50 <5 ms, draw/capture budgets and <=66.7 ms publish
gaps, recording keys/ten-minute playback, Viewport mode, mouse orbit, 10 Hz
updates, stalls/recovery and clean shutdown with zero assertions/mismatches.

Exact final flag-OFF, flag-ON and moving commands:

```sh
OMNISCIENT_C4D_POST_DRAW_PUBLISH=0 PYTHONDONTWRITEBYTECODE=1 python3 scripts/latency/run_c4d_frame_latency.py --archive output/performance-release-34/Omniscient_c4d_v1.0.2-macos-arm64-stream.zip --preflight-only --output-dir output/performance-release-34/smoke-off-02 --sandbox-root output/s34 --maya-root /Users/raphael/Documents/GitHub/Omniscient/omniscient-maya --host-ip 127.0.0.1
OMNISCIENT_C4D_POST_DRAW_PUBLISH=1 PYTHONDONTWRITEBYTECODE=1 python3 scripts/latency/run_c4d_frame_latency.py --archive output/performance-release-34/Omniscient_c4d_v1.0.2-macos-arm64-stream.zip --preflight-only --output-dir output/performance-release-34/smoke-on-02 --sandbox-root output/s34 --maya-root /Users/raphael/Documents/GitHub/Omniscient/omniscient-maya --host-ip 127.0.0.1
OMNISCIENT_C4D_POST_DRAW_PUBLISH=1 PYTHONDONTWRITEBYTECODE=1 python3 scripts/latency/run_c4d_frame_latency.py --archive output/performance-release-34/Omniscient_c4d_v1.0.2-macos-arm64-stream.zip --preflight-only --preflight-moving --output-dir output/performance-release-34/smoke-moving-03 --sandbox-root output/s34 --maya-root /Users/raphael/Documents/GitHub/Omniscient/omniscient-maya --host-ip 127.0.0.1
```

Changed files for build 34:

- Capture/attribution: `Omniscient/lib/stream/c4d_actions.py`,
  `Omniscient/lib/stream/viewport_capture.py`,
  `native/c4d_bridge/src/omniscient_c4d_bridge.cpp`.
- Requested regressions: `test/native_post_draw_regressions.cpp`,
  `test/test_stream_post_draw_gate.py`, `test/test_stream_control_trace.py`;
  existing fixtures adjusted in `test/test_stream_protocol.py` and
  `test/test_c4d_frame_latency_runner.py`.
- Isolated smoke tooling: `scripts/latency/c4d_latency_worker.py`,
  `scripts/latency/run_c4d_frame_latency.py`.
- This report, plus build/check/smoke evidence, hashes, reproducible verification
  script and retained xcconfig under `output/performance-release-34/`.

Commits: `688d44d` implements the review fixes and native/Python regressions;
`0181523` admits completed auxiliary passes within the owned synchronous draw.
The final commit seals build-34 evidence and fixed-resolution moving-smoke tooling. No merge, push or installed-plugin
changes were performed.

---

# Historical candidate 33

Workstream 3, based on `4bf03e8`, isolated branch `c4d-fresh-frame`.
The installed build 20, user preferences/scenes, iOS checkout and other worktrees
are not modified. No phone qualification or default enablement is implied.

## Tagging

Telemetry keeps eight recent applies, with their exact apply-time pose, apply
checkpoint and monotonic expiry. Frames select the newest unexpired entry which
passes the existing `pose_matches`; the predicate and camera/view matrix policy
are unchanged. The latest activity slot remains for stale-image recovery.
Invalid traces, missing identities, invalidation and telemetry toggles clear the
ring. Telemetry-off does not populate or inspect the ring.

Untagged native/non-reused frames record `controlTagReject`,
`controlTagCameraMaxUlp` and `controlTagViewMaxUlp` only in the existing
`hostFrameCheckpoints` row. The diagnostic candidate is the newest unexpired
apply at or before the rendered epoch (or the newest entry when render precedes
all applies). Reasons follow the unchanged predicate order. Missing matrix ULP
values are null. Reused/fallback frames remain untagged.

## Post-draw publication

From build 41, an unset `OMNISCIENT_C4D_POST_DRAW_PUBLISH` or the exact value
`1` enables post-draw work, independently of telemetry; explicit `0` disables it.
Builds through 40 required the exact value `1`. With the flag off Python does not look up the arm export or arm;
native code does not probe a token, update callback generations, lock admission,
read/verify post-draw pixels or read the new counters. Old Python never arms;
old native modules lack the optional export and keep streaming.

After a successful capture-due redraw flush, runtime arms before its capture.
The thread-local one-shot arm names the next global request serial and the
completed draw/prepare/view generations. A worker cannot consume another
thread's arm; an interleaved request rejects it. The 5 ms arm and 8 ms draw
limits remain. Lifecycle, suspension, render-without-post, thread, drawing,
serial/prepare and active-view gates must all pass.

C4D's public `StopDrawViewsThread()` quiesces existing draw workers before the
admission mutex is acquired. Execute and Draw announce entry atomically before
acquiring that same mutex. New callback state is mutex-protected. The read goes
into scratch memory; after it returns, callback/draw/prepare/request generations,
active document/view, running-draw state and capture readiness are revalidated.
A changed generation discards the candidate and falls back to the original
cache path without publishing candidate pixels or provenance. The mutex is
never held while stopping draw workers. A callback arriving during the read
announces its generation before waiting for admission.

This is quiescence plus detection, not a claim that a plugin mutex locks every
internal Metal stage. The SDK does not document a renderer-wide lock or a GPU
completion guarantee for `GetViewportImage` after `DrawViews`. An assertion-free
local smoke and the physical runs below are necessary evidence; they cannot
prove safety for every host/scene. Keep the default off.

A successful candidate publishes with the current serial and native source 4
(`post_draw`). The next pre-draw Execute skips redundant readback at that serial;
when pose telemetry is enabled every tenth skip compares the established
pre-draw read against cached bytes. That sample never replaces the cache.

Counters (additive ABI): 12..18 are attempts, hits, read ns total,
capture-minus-render ns total, verify equal/mismatch and Execute skips.
32..47 count individual skip reasons in `PostDrawSkip` order.
100..164 are source-4 capture-start-minus-render histograms in 100 us bins;
last bin is >=6.4 ms. Python exposes them only with the flag on. A smoke median
is reported as the lower bound of its bin, with its bin width.

The latency runner forwards only this additional Omniscient flag, scans
`c4d.log` for `failed assertion` and `uncommitted encoder`, and fails on matches.
Flag-on GUI preflight draws/arms/captures in a single worker callback for 30
successful captures; flag-off keeps the existing separated guarded calls.
`--sandbox-root` retains all disposable app prefs in this worktree. A relative
Unix socket path avoids macOS's socket length limit; the owned C4D launch uses
the repository as its working directory.

## Required physical-phone verification

Repeat Camera AR against the same frozen phone/receiver/helper: >=100 matched
frames and first-response events, >=95% eligible-frame tags and post-draw hits,
source-4 capture-minus-render p50 <5 ms, >=29.9 distinct fresh acquisitions/s,
zero assertions and byte-compare mismatches, draw p50 <=11.04 ms, capture-tick
p95 <=baseline+2 ms, maximum publish gap <=66.7 ms, correct recording keys and
clean owned shutdown. Inspect rejection ULP diagnostics before considering any
matrix-policy change. Then ten-minute recording/playback, Viewport mode, mouse
orbit and 10 Hz document updates must pass before default enablement.

## Build and local checks

The archive is sealed under `output/performance-release-33/` with 50 manifest
files, clean source commit `0d3d8ab32c407e053d6844d48fbf8b9cf2e2b610` and
candidate build 33. Archive audit and exact native-source/packaged-Python
coverage pass. Full final suite: **358 passed, 1 skipped in 104.57 s**.
The skip is the existing broker test whose sibling-helper path is absent in
this worktree. Two initial tests also assumed a sibling Maya checkout; their
explicit read-only `OMNISCIENT_TEST_MAYA_ROOT` override resolves that layout.

| Artifact | SHA-256 |
| --- | --- |
| ZIP | `c2e967efe7d5a9bf2726b2003d66c7303586361633b8fe2274e747aa1c22ffca` |
| Packaged native bridge | `fe0a3180b490a5b3e6b0757b2deaccd2e861e5f6c702f0350a5cb13f0f0329c4` |
| Frozen helper | `46b70a92a6d63d588f1a445542734c4715600d2b1f40ce2e681a1032ae3e6dd3` |

Xcode 16.4 is absent. The first Xcode 27 build hit the retained SDK's invalid
`std::is_constructible` specialization. The documented build-only xcconfig
uses `OTHER_CPLUSPLUSFLAGS = $(inherited) -Wno-invalid-specialization`; the SDK
is unchanged. Native rebuild and packaging report `BUILD SUCCEEDED`/exit 0.
Frozen helper commit `0dff3d6e9f8fa0265cc189db2905a759550cf965` is copied into
`output/build33-inputs/helper` from the local object database. Frozen Blender
3.0.28 manifest and release notes (`2f0e9ec`) are staged alongside it. Offline
packaging deliberately does not verify newer remote HEADs or rebuild/re-sign
the helper. The sealed bytes, not the canonical package, are used for smoke.

Commands, from this worktree:

```sh
OMNISCIENT_TEST_MAYA_ROOT=/Users/raphael/Documents/GitHub/Omniscient/omniscient-maya PYTHONDONTWRITEBYTECODE=1 python3 -m pytest -q test/
XCODE_XCCONFIG_FILE="$PWD/output/performance-release-33/xcode27-sdk2026.xcconfig" PYTHONDONTWRITEBYTECODE=1 python3 package.py --offline --helper-root output/build33-inputs/helper --blender-root output/build33-inputs/blender --shared-helper-package /Users/raphael/Documents/GitHub/Omniscient/omniscient-blender-private/output/add-on-omniscient-v3.0.28.zip --native-developer-dir /Applications/Xcode.app/Contents/Developer --native-build-dir native/c4d_bridge/_sdk_build_release33_current --output-dir output/performance-release-33 --candidate-build 33
PYTHONDONTWRITEBYTECODE=1 python3 package.py --audit output/performance-release-33/Omniscient_c4d_v1.0.2-macos-arm64-stream.zip
git diff --check
```

Retained logs: `tests-final.log`, `package.log`, `native-build.log`, `audit.log`;
failed toolchain attempts are retained separately. `checks.json` records exact
check commands/results; `build-evidence.json` and `SHA256SUMS` record identities.

## Local GUI smoke (deliverable D)

The exact sealed ZIP passes both final C4D 2026.4 preflights on this host. Each
launch uses only built-in modules plus the disposable packaged plugin/worker,
with preferences under `output/s33/`. Computer Use confirmed the launched C4D
GUI; licensing completed without a repair/sign-in. The runner terminates only
its own session/process group; final cleanup errors are empty.

| Run | Result | Native evidence | Metal assertions | Cleanup |
| --- | --- | --- | --- | --- |
| `smoke-off-04` | passed | exact single loaded module; native 1280x720 capture; no post-draw symbols/counters probed | 0 | clean |
| `smoke-on-01` | passed | 30 attempts / 30 hits; all skip reasons 0; source-4 age p50 bin **0.7–0.8 ms** | 0 | clean |

Flag-on readback total is **597.498 ms**, mean **19.917 ms** over 30 hits.
Native capture-minus-render total is 25.266 ms (mean 0.842 ms). Those times
measure a stationary GUI smoke, not action-to-phone latency or sustained
30-fresh-fps performance. Three redundant Execute reads were skipped. There
were **zero sampled comparisons**, so zero verify mismatches does **not**
validate the byte-compare path. The phone/moving-scene run must exercise it.
The age median is histogram-quantized; no more precise p50 is claimed.

Earlier failures are preserved: `smoke-off-01` and `smoke-off-02` loaded the
correct plugin but failed helper readiness; the second helper log establishes
`Failed to bind Unix control socket / No such file or directory`. C4D had
changed cwd to its volumes module directory after the runner's Popen.
The custom-sandbox worker now resets cwd to this repository immediately before
helper start and records cwd/socket/pid/process status for diagnosis.
`smoke-off-03` then captured native frames but failed the existing Solid profile
check: `start_stream` clears queued actions, including the initial fixture
request. The worker now routes Solid/capture mode after startup through the
production SDK handler. It does not drain production actions from its timer.
The ZIP/native bytes are unchanged throughout these tooling fixes and retries.

Exact final commands:

```sh
OMNISCIENT_C4D_POST_DRAW_PUBLISH=0 PYTHONDONTWRITEBYTECODE=1 python3 scripts/latency/run_c4d_frame_latency.py --archive output/performance-release-33/Omniscient_c4d_v1.0.2-macos-arm64-stream.zip --preflight-only --output-dir output/performance-release-33/smoke-off-04 --sandbox-root output/s33 --host-ip 127.0.0.1
OMNISCIENT_C4D_POST_DRAW_PUBLISH=1 PYTHONDONTWRITEBYTECODE=1 python3 scripts/latency/run_c4d_frame_latency.py --archive output/performance-release-33/Omniscient_c4d_v1.0.2-macos-arm64-stream.zip --preflight-only --output-dir output/performance-release-33/smoke-on-01 --sandbox-root output/s33 --host-ip 127.0.0.1
OMNISCIENT_TEST_MAYA_ROOT=/Users/raphael/Documents/GitHub/Omniscient/omniscient-maya PYTHONDONTWRITEBYTECODE=1 python3 -m pytest -q test/
```

Both smoke commands exit 0. After the final tooling changes the complete suite
again passes: **358 passed, 1 skipped in 54.75 s**. `git diff --check` passes.
`smoke-evidence.json` records every attempt, command, result, counter and
limitation; full summaries/logs remain in each attempt directory.

No phone was connected for these runs. The default remains 0. Runtime camera
motion, threaded mouse orbit, GPU completion, sampled byte equality, controls
and recording/playback correspondence, 30 fresh fps, stalls and recovery on
real scenes remain physical acceptance requirements. Public SDK quiescence and
callback-generation validation are implemented; a renderer-wide atomic lock
and GPU fence are not documented by these SDK headers, so general Metal safety
is not claimed from this stationary smoke.

## Changed files

- Tagging: `Omniscient/lib/stream/control_trace.py`, `Omniscient/lib/stream/viewport_capture.py`, `test/test_stream_control_trace.py`.
- Native publication and binding: `native/c4d_bridge/src/omniscient_c4d_bridge.cpp`, `native/c4d_bridge/include/omniscient_native_bridge.h`, `native/c4d_bridge/include/post_draw_gate.h`, `Omniscient/lib/stream/native_boundary.py`, `Omniscient/lib/stream/runtime.py`.
- Gate checks: `test/native_post_draw_gate.cpp`, `test/test_stream_post_draw_gate.py`.
- Latency tooling: `scripts/latency/run_c4d_frame_latency.py`, `scripts/latency/c4d_latency_worker.py`, `test/test_c4d_frame_latency_runner.py`.
- Documentation: `README.md`, this report.
- Committed build evidence: `output/performance-release-33/SHA256SUMS`, `build-evidence.json`, `checks.json`, `smoke-evidence.json`, `xcode27-sdk2026.xcconfig` (all under that output directory).

The ZIP and full logs remain local build artifacts in the named output
directory. Four commits implement A, B, C and D respectively; no merge or push
is performed. The frozen helper/source staging is local to this worktree.
