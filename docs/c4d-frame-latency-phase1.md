# C4D shared-phone latency bench — phase 1

Code and pure-Python unit tests only, on `c4d-latency-parity` from checkpoint
`4326ed5`. No DCC, helper, simulator, phone process, Xcode, native build, package
build, or iOS patch write was run. Candidate 29 and the user's installed build 20
remain untouched. Native compilation and rendered-pose validation are phase 2.

Changed/new files and purposes:

| File | Purpose |
| --- | --- |
| `Omniscient/lib/stream/state_publisher.py` | Legacy-compatible full clock-pong publisher contract. |
| `Omniscient/lib/stream/c4d_actions.py` | Real queued clock reply; apply-time camera identity guard and checkpoint snapshot notification. |
| `Omniscient/lib/stream/runtime.py` | Preserve clock ingress timestamp; propagate existing telemetry setting to capture. |
| `Omniscient/lib/stream/control_trace.py` | Exact uint64 parsing and canonical FP64/FP32 matrix/identity checks. |
| `Omniscient/lib/stream/native_boundary.py` | Lazily bind the optional, image-owner-verified pose ABI; immutable Python snapshots. |
| `Omniscient/lib/stream/viewport_capture.py` | Match applied pose to the image's native provenance; expose last successfully written payload profile. |
| `native/c4d_bridge/src/omniscient_c4d_bridge.cpp` | Isolated opt-in pose provenance alongside existing pixels/cache; existing capture scheduler and ABI remain. |
| `native/c4d_bridge/include/omniscient_native_bridge.h` | Declare three optional diagnostic exports for phase-2 compilation. |
| `scripts/acceptance/run_phone_acceptance.py` | Two-line optional HTTP delivery notification after writing the command response. Existing exchanges retain their behavior. |
| `scripts/latency/run_c4d_frame_latency.py` | Isolated physical shared-bench runner, shared analyzer import, profile verification, recording and owned cleanup. |
| `scripts/latency/c4d_latency_worker.py` | Disposable equivalent scene and observer-only production-dispatch worker. |
| `test/test_stream_control_trace.py` | Clock, exact matrix/identity/time gates, missing/stale/off cases, lazy binding and immutable snapshots. |
| `test/test_c4d_frame_latency_runner.py` | Arguments and output layout only, with launches/device calls excluded. |
| `test/test_stream_m1.py` | Replace the old latest-event overlay assertion with missing rendered identity remaining untagged. |
| This file | Compatibility report, implementation evidence and phase-2 handoff. |

The full pong fields are `seq`, `clientSendEpochNs`,
`virtualCameraRecvEpochNs`, and `virtualCameraSendEpochNs`. Receive is sampled at
runtime dispatch before queued main-thread work (`runtime.py:635–643`); send is
sampled when the queued reply is emitted. Epoch nanoseconds stay integers.
`id` and `serverEpochNs` are retained (`state_publisher.py:57`), together with the
existing queued reply's `blenderRecvEpochNs`, `blenderSendEpochNs` and `ts` aliases.
Invalid full-contract inputs do not fabricate valid clock checkpoints.

The previous frame overlay used the latest recent event without checking pixels.
The new opt-in snapshot occurs immediately after each AR/FPS camera `SetMg`,
before recording/evaluation/redraw (`c4d_actions.py:2551`, `2576`, `3103`, `3242`).
The synchronous action state callback snapshots the camera world/inverse-view
matrices and document/BaseDraw/camera identities (`viewport_capture.py:2500`;
native `OmniscientNative_SnapshotCameraPose`, `omniscient_c4d_bridge.cpp:1101`).
Controls of a camera outside the displayed view are excluded; missing event
identity clears the prior tag.

The native normal draw callback records the actual BaseDraw camera and
`DRAW_GET_VIEWMATRIX_INV_CAMERA` (`omniscient_c4d_bridge.cpp:903`). Records are
bounded to 32 BaseDraws. Image acquisition carries the matching BaseDraw record;
cache publication stores it with pixels under the cache mutex (`:615`, `:642`),
and cache hits copy both under that same mutex (`:537`). The optional
`CaptureViewportRGBAWithPose` export returns the captured snapshot in the same
call as the pixel copy, so Python cannot independently query a newer live view.

Tagging requires equal document/view/camera identity and mode, an unexpired
event, draw epoch at or after apply, and both camera and captured view matrices
equal to the applied FP64 values or their exact canonical FP32 representation
(`control_trace.py:16`, `:30`; `viewport_capture.py:2486`). There is no positional
epsilon. Reused, unproven fallback, mismatching and missing-identity pixels have
no event checkpoints. Offscreen experimental capture has no pose proof and is
also untagged.

With latency telemetry off, the original native capture function is used;
diagnostic exports are not resolved, matrices are not sampled/compared/copied,
and no extra native pose buffers or draw-map entries are produced. The existing
recent-control activity signal still drives stale-image recovery. Scheduling,
camera controls, redraws and helper behavior are unchanged. Unverified latency
checkpoint overlays are intentionally no longer published on frames when
telemetry is off. Tests cover both the off path and existing stale-image recovery.

Runner CLI (phase 2 only):

```sh
python scripts/latency/run_c4d_frame_latency.py \
  --archive output/performance-release-30/Omniscient_c4d_v1.0.2-macos-arm64-stream.zip \
  --receiver /path/to/receiver14 \
  --fixture /path/to/shared-recorded-ar-fixture \
  --reuse-phone-trace maya-recorded-ar-0123456789abcdef.omni-replay \
  --loops 10 --host-ip 192.168.1.10 --capture-mode camera \
  --phone-bench-probe --scenario recording-context \
  --output-dir test-results/c4d-frame-latency-30-recording-01
```

`--package` aliases `--archive`. Additional options: `--maya-root`, `--c4d`,
`--device-name`, `--preflight-only`, `--scenario replay`, `--bench-input
forward|yaw|touch`, `--bench-trials`, `--bench-input-ab`, and
`--diagnostic-continue-on-gate` (requires phone bench telemetry). Loops are 1–10.
Use `--capture-mode viewport --bench-input touch` for production touch steps.

The manifest-audited package is extracted under a fresh temporary
`prefs/plugins`; the launch uses `g_prefspath`, a separate worker
`g_additionalModulePath`, and built-in `g_modulePath=.../corelibs`, excluding
application-folder plugins. Native/helper/module ownership is verified; helper
SHA-256 is pinned to frozen Blender 3.0.28's `46b70a92…e6dd3` artifact. Only
owned processes are stopped. The scene is three 1.1-m cubes at x=-1.5/0/1.5 m,
z=0/1/2 m, with a camera at (0,1.3,-6) m, 35-mm lens, Solid and 1280×720/30 fps.
The test timer observes; it never drains stream actions.

Phone mode selection uses the production `viewport_mode` command. Applied mode
must match both scene state and the last successfully published payload's
`captureMode`; dimensions, lens, shading, FPS and telemetry are checked too.
Recording uses production `timeline_range` and `record` with autoplay, verifies
active recording/playback, then verifies stop and recorded keys. Receiver14 AR
runs additionally require at least 100 complete-loop AR first responses; mode
and recording commands cannot satisfy that coverage gate.

Output follows the Blender layout: `summary.json` includes requested and applied
capture profiles; `phone-frame-latency.jsonl`, `frame-latency-summary.json` and
`frame-latency-analysis.py` come from the Maya `frame_latency.py` imported by a
read-only path. Run ID, trace/analyzer hashes, incomplete tail, rejected frames,
first response, thermal/clock/input analysis and cleanup evidence are retained.
Imports disable bytecode writes to the Maya checkout. Failed attempts still
write `summary.json`; unavailable phone traces are disclosed, never fabricated.

Receiver compatibility, based on the patch sources read in this session:

| Capability / C4D diagnostic command | Shared bench receiver |
| --- | --- |
| C4D pairing and remote-control capability | `recorded-ar-receiver.patch` accepts `.cinema4D` and removes its remote-controls prohibition. |
| AR replay | Adds `replay_load`, `replay_release`, `replay_start`; release uses the production `release_live_camera` control. |
| Joystick/touch | Contains the same `camera_move` fields/modes; receiver14 adds `input_step`, `input_ab`, `input_stop` and DCC-agnostic presented-image evidence. |
| Camera/Viewport and shading | Same `viewport_mode`, `render_mode` production coordinator methods. |
| Recording and timeline | Same `record`/`autoplay`, `timeline`, `timeline_range`, `snapshot` commands. |
| Other C4D diagnostics | Also contains `focal_length`, `ar_motion`, `ar_run`, `ar_joystick`, `ar_stop`, `stabilization`, `scan`, `viewport_pause`. |
| Frame identity / split / thermal | Latency patch joins SEI frame IDs to actual Metal presentation; receiver14 bench patch adds clock, decode/present, thermal and input probes. |

**C4D-specific missing receiver commands/capabilities: none.** All 15 added
command cases in `ios-c4d-diagnostics.patch` exist in the shared replay patch.
The latency patch adds observation, rather than new control commands. Production
Camera touch remains unavailable for every DCC: the pinned touch path requires
Viewport; the shared step runner explicitly reports that case unavailable.
Use Viewport for touch. No iOS patch was modified or built.

Patch SHA-256 identities:

- C4D diagnostics: `ea529eece8720e47647ca2a9358951cf12b4edf98c1b1c5892edc9a576c81ce9`
- Shared replay: `c1844ac903e887f07be35ab0b2e3bdf086edcb61f5c53cdf9d841fb634472f43`
- Shared latency: `cdb9b093d8781f707d39b16f270f914bb848db3326856d3a977dffcf0e22e110`
- Receiver14 bench: `879bf511e58ef5a20061da6b1bce71a7b07e7fd20a448d47f84505f92f69c9d9`

C4D's AR handler currently edits the scene camera (`c4d_actions.py:2372`), while
Viewport can display the editor camera. The new identity gate deliberately
withholds tags for that mismatch. Camera-mode replay and Viewport input steps
are the next measurement paths; phase 2 must inspect actual coverage before
claiming parity for Viewport AR. This is a host behavior, not a receiver gap.

Validation: the requested protocol/acceptance/performance tests plus the touched
M1 and new trace/runner tests, and the existing M5 recovery tests, pass in one
pure-Python pytest process: **194 passed**. Command:

```sh
PYTHONDONTWRITEBYTECODE=1 python -m pytest -q \
  test/test_stream_protocol.py test/test_stream_acceptance.py \
  test/test_stream_performance.py test/test_stream_m1.py \
  test/test_stream_control_trace.py test/test_c4d_frame_latency_runner.py \
  test/test_stream_m5.py
```

Python syntax and `git diff --check` were also checked.
The runner argument/output-layout suite was rechecked after concurrent Maya
analyzer/bench edits: **14 passed** against that updated read-only reference.
Both repositories' git statuses were inspected; Maya contains the other task's
concurrent edits. This task made no writes there and did not change the ZIP or
the helper. No native compilation or real rendered-pose proof is claimed yet.

Ordered phase-2 checklist:

1. Compile the changed native source/header against the retained C4D SDK. Verify
   the three new optional exports and one loaded native image. Package candidate
   **build 30** into a fresh release directory, preserving build 29 and the frozen
   Blender 3.0.28 helper bytes; audit hashes/signatures/manifest.
2. Run isolated C4D 2026.4 GUI preflight in Camera and Viewport. Verify the scene,
   35-mm lens/Solid profile and production event ownership. Exercise actual
   translation and rotation; demonstrate matching draw matrices, mismatching
   cached pixels untagged, missing identity untagged, and telemetry-off behavior.
   Inspect the SceneHook draw boundary before accepting its pixel provenance.
3. After the current phone session ends, use the same signed receiver14, retained
   fixture/cache name, iPhone 13 Pro, host interface and thermal protocol as Maya
   and frozen Blender. Run Camera AR replay; then Viewport forward/yaw/touch
   steps, input A/B, and recording-context runs. Verify payload profiles and AR
   first-response coverage, including any Viewport AR limitation.
4. Compare run-for-run first response, stage splits, early/late p95, maxima,
   coverage/rejections, presentation gaps, replay timing and thermal state.
   Preserve failed attempts. Use those observations to isolate C4D latency fixes;
   keep diagnostic measurements separate from release qualification.

## Phase 2: candidate 30, isolated C4D 2026.4 verification (2026-10-10 NZ)

Candidate: `output/performance-release-30/Omniscient_c4d_v1.0.2-macos-arm64-stream.zip`.
The package contains current dirty-tree Python and freshly compiled native code;
`make_candidate.py` was deliberately not used because native sources changed.

| Artifact | SHA-256 |
| --- | --- |
| Build 30 ZIP | `fe427881e2d94db46a52aba055f7bb2bcb720db445a3960ad2552ff8c2d72684` |
| Packaged signed native bridge | `f1e1cc9943f3be96a44ebeb6146bde74938cb9607f6eadb4035bba83d6dac484` |
| Frozen signed helper | `46b70a92a6d63d588f1a445542734c4715600d2b1f40ce2e681a1032ae3e6dd3` |
| Preserved canonical build 29 ZIP | `c6cbce74b4076fda80747d0db93cd6b0877708cff03c5dc8d48e8e068c771cb5` |

The helper was copied byte-for-byte from Blender 3.0.28's signed
`OmniscientImporter/bin/macos-arm64/omniscient`, not rebuilt or re-signed.
Current sibling helper/Blender HEADs are newer; detached helper commit
`0dff3d6e9f8fa0265cc189db2905a759550cf965` and frozen release metadata were staged
under `output/c4d-build30-inputs`. Neither sibling working tree was changed.
An initial package selected the newer helper; its rejected package and failed
reports remain under `output/performance-release-30-rejected-helper329` and
`test-results`.

Xcode 16.4 is absent; `/Applications/Xcode.app` is Xcode 27.0. The retained SDK
is 2026.1.0. Compilation initially failed at SDK `maxon/apibase.h:562` because
new Clang rejects its `std::is_constructible` specialization. A build-only
xcconfig applies `-Wno-invalid-specialization` to all SDK framework targets;
no SDK header, helper, or build-script source was edited. Full native build
reported `** BUILD SUCCEEDED **`. Command (from repo root):

```sh
XCODE_XCCONFIG_FILE="$PWD/test-results/c4d-phase2-30/xcode27-sdk2026.xcconfig" \
PYTHONDONTWRITEBYTECODE=1 python package.py --offline \
  --helper-root output/c4d-build30-inputs/helper \
  --blender-root output/c4d-build30-inputs/blender \
  --shared-helper-package ../omniscient-blender-private/output/add-on-omniscient-v3.0.28.zip \
  --native-developer-dir /Applications/Xcode.app/Contents/Developer \
  --native-build-dir native/c4d_bridge/_sdk_build_candidate30b \
  --output-dir output/performance-release-30
PYTHONDONTWRITEBYTECODE=1 python package.py --audit \
  output/performance-release-30/Omniscient_c4d_v1.0.2-macos-arm64-stream.zip
```

Audit passed (hashes, Mach-O architecture/dependencies, signatures, manifest).
`nm -gU` confirmed `SetPoseTelemetryEnabled`, `SnapshotCameraPose`, and
`CaptureViewportRGBAWithPose`. Final source-digest and packaged-Python checks
match the working tree. Logs: `output/performance-release-30/native-build.log`,
`test-results/c4d-phase2-30/package-attempt-06-canonical-view.log`,
`package-audit-final-02.log`, and `final-identities.json`.

Two minimal native corrections came from real GUI matrices:

- C4D's graphics inverse-camera matrix reflects the inverse's Z row. The
  apply-time inverse now uses that convention (`omniscient_c4d_bridge.cpp:119`).
- SDK inversion arithmetic produced a two-ULP FP64 offset difference under
  rotation (10.999200015999854 versus 10.999200015999856). Rendered view values
  now carry exact canonical FP32 promoted to double (`:133`). World matrices
  remain FP64. The existing gate accepts that representation without epsilon;
  a regression test retains rejection of tiny FP64 world differences.

Full pure suite: `PYTHONDONTWRITEBYTECODE=1 python -m pytest -q test`:
**297 passed in 48.67s**, `test-results/c4d-phase2-30/full-pure-tests-final-02.log`.
`git diff --check` passed. Initial full suite before fixes was 294 passed.
Only native/harness regression coverage was added.

Actual C4D GUI evidence is retained in `test-results/c4d-pose-30-gui-11`.
C4D reports version 2026400, one loaded bridge image from disposable prefs,
production message-plugin registration, and no worker timer draining actions.
Computer Use displayed the disposable three-cube scene. The real production
router applied joystick translation/rotation and AR in Camera; joystick with
AR inactive applied translation/rotation in Viewport. Six matching frames from
four control events have exact FP64 world matrices equal to the actual `GetMg`
after control application, matching identities/modes/timestamps, and exact
canonical FP32 view matrices equal to both native draw values and the apply
inverse. Four 1280x720 RGBA snapshots remain alongside per-apply and per-frame
JSONL evidence. Clock pong seq 17 preserves `id`/`serverEpochNs` and supplies
ordered Maya-compatible receive/send fields plus legacy aliases.

Real native cache reads on a worker thread immediately after control apply
carried previous draw poses/pixels; all four stale cases stayed untagged.
Missing control identity stayed untagged. Telemetry-off yielded identical
control matrices, zero snapshot calls and zero pose-capture calls, one ordinary
legacy capture and another ring frame, with no pose/control metadata. Native
Draw/cache provenance work is guarded by the telemetry enable flag.

Ordinary default Camera tagging already succeeded in GUI attempt 07. GUI
attempt 09 showed that manual draws can outlast the production 750-ms tag
window; conservative untagging was correct. Final attempt 11 therefore used
**disposable diagnostic overrides only**: 60-second trace validity and fresh
main-thread capture preference. Production expiry/cache policy are unchanged.
These observations establish functional correctness; they do not qualify
latency, frame coverage, receiver presentation, or normal-window Viewport AR.
Verification command:
`PYTHONDONTWRITEBYTECODE=1 python test-results/c4d-phase2-30/verify_pose_evidence.py`:
all ten evidence checks passed, `pose-verification.json`.

Viewport finding: AR does **not** move the displayed editor camera. Scene
selection is `_live_control_scene_camera` (`c4d_actions.py:665`, return at :671),
used by AR at :2372 and joystick while AR is active at :2890. Viewport explicitly
unlinks the scene camera at :3485. In one main-thread batch, AR event 105 moved
scene X from 0 to 10 cm; joystick event 106 moved it to 15 cm and rotated it;
the editor matrix remained exactly unchanged. Neither event acquired an apply
snapshot/tag for the displayed view. Without active AR, Viewport joystick does
move the editor camera and tagged frames matched it.

No camera-routing fix was made: existing regression
`test_stream_ar_controls.py:240` expressly requires scene-camera routing and no
editor movement, and live scene camera transforms feed recording/playback
(`c4d_actions.py:2556`, :3106, :3245). The smallest proposed behavior change is
to mirror the final controlled scene pose to the editor camera in Viewport at
AR/active-AR joystick apply sites, then snapshot/tag the displayed editor while
retaining the scene camera for recording. That needs an explicit camera policy
and recording/playback/touch validation; switching AR to the editor alone would
change the established recording target. This task stops that fix as instructed.

Runner no-phone preflights both passed, including scene build, requested mode,
Solid/35-mm/720p/30 profile, native ring capture, isolated package binding,
pairing metadata and clean production start/stop:

```sh
PYTHONDONTWRITEBYTECODE=1 python scripts/latency/run_c4d_frame_latency.py \
  --archive output/performance-release-30/Omniscient_c4d_v1.0.2-macos-arm64-stream.zip \
  --preflight-only --capture-mode camera --host-ip 127.0.0.1 \
  --output-dir test-results/c4d-latency-30-camera-dryrun-05
PYTHONDONTWRITEBYTECODE=1 python scripts/latency/run_c4d_frame_latency.py \
  --archive output/performance-release-30/Omniscient_c4d_v1.0.2-macos-arm64-stream.zip \
  --preflight-only --capture-mode viewport --host-ip 127.0.0.1 \
  --output-dir test-results/c4d-latency-30-viewport-dryrun-01
```

Harness fixes: staged sibling import path; explicit prefs-plugin module path
when overriding default modules; resolved `/var` versus `/private/var` helper
ownership; displayed-camera lens reading; transient preflight capture retry;
explicit main-thread draw/capture when there is no peer; owned process-group
cleanup after host crash. Production event ownership remains intact. No phone
or simulator was used; unique loopback ports, sockets and prefs were used.
All failed reports remain. GUI attempt 08 crashed with a C4D Metal assertion
about an uncommitted encoder; its owned orphan helper alone was terminated,
with ownership evidence in `c4d-pose-30-gui-08/orphan-cleanup.json`. Later checks
passed. Treat that as a retained stability observation, not a latency result.

Isolation caveat: the first Computer Use app selection inadvertently launched
one normal C4D process (PID 2291), which was stopped before deliberate scene or
prefs edits. Installed build 20 files were not edited. Startup prefs writes from
that accidental launch were not verified absent. All verification launches
subsequently used isolated modules/prefs; no unrelated processes were stopped.

Additional phase-2 source edits: native bridge `.cpp` and header, both latency
runner/worker scripts, runner and control-trace regression tests, and this
handoff. Phase-1 Python changes remain intact and uncommitted.

Still requires the physical phone: same signed receiver14/fixture/trace as Maya
and frozen Blender, real connected frame-clock/cache/750-ms coverage, Camera AR
replay, Viewport joystick/touch and active-AR exclusions, input A/B and recording
contexts, presentation/stage-split first response, early/late p95/maxima,
coverage/rejections/gaps and thermal comparison. Viewport AR parity remains
blocked by the documented camera policy, not receiver instrumentation.
