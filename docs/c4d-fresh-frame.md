# C4D fresh-frame candidate 33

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

Only the exact `OMNISCIENT_C4D_POST_DRAW_PUBLISH=1` enables new work, independently
of telemetry. With the flag off Python does not look up the arm export or arm;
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

Local smoke evidence follows when the owned GUI attempts finish.
