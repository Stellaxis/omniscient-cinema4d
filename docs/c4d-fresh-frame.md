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

Build and smoke evidence will be appended after the exact archive is sealed.
