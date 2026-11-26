# Cinema 4D viewport matrix — 25 October 2026

Qualification of `dev` `baff6fab180a49d2ceb351ce30d4323f216aec5a` using the exact consolidated ZIP, SHA-256 `5ccca9517463f048cb30ff8afb4e1638caaade715d0183b2d21370e4307fc3b7`. Product sources, versions, installed plug-ins and GitHub were not changed during that original qualification. The later source fixes and reruns are recorded in “Fixes 2026-10-25” below. Evidence is local under `output/viewport-matrix-20261025/`; output is excluded from the commit.

Environment: Cinema 4D 2026.4.0, build `2026_4_0_061d550da2a6_2875090037` (Python API version `2026400`), macOS 27.0 build `26A5378n`, Apple M4 Max / 40-core GPU, Metal. External Python: `/Users/raphael/miniforge3/bin/python3`. All harness and C4D processes run at nice 10. Harness preparation and pilots preceded timed qualification. Unrelated iOS builds were observed during part of the work and were left untouched; the requested initial device build had finished before qualification. This is functional qualification, with no latency measurements.

## Method

The harness reuses `archive_support`, `c4d_worker`, `device_support` and the diagnostic receiver exchange in `run_phone_acceptance`. It audits the archive and installs it under each owned process's isolated `g_prefspath` in the ordinary `plugins/Omniscient` directory. Only the test worker has an additional module search root. Production runtime/actions must load from that installed package and exactly one product native bridge must be available. The worker observes the production message handler; it does not drain product actions or drive capture from its timer.

Each host scenario gets a fresh C4D process, preference directory, scene and signaling session. The disposable scene has three textured cubes, a partially transparent material, a floor, a shadow-casting light and a scene camera. The baseline uses a single Perspective view. The ordinary isolated startup can leave Cinema 4D Home in front of the editor; subsequent `--visible-ui` controls explicitly close Home before streaming. This UI state materially affects A12 and F03, and is retained as a condition of their failures. The preconditions are applied before streaming; the tested change is applied while streaming. The existing Blender `scripts/fake_webrtc_receiver.py` supplies a real local aiortc WebRTC peer, including production signaling and player-ready messages. No ready flag or product function is replaced to manufacture host capture. This peer is not evidence of phone reception.

The post-change recovery allowance is three seconds, followed by a 10.5-second hold. The frame-production check uses actual `ViewportCapture.stats.frames_written` deltas and C4D observation timestamps, requiring at least 90% of configured nominal capture rate (27 frames/s at nominal 30). The main-thread heartbeat may not be older than two seconds; mutation acknowledgements and reference snapshot requests are checked against two seconds. Three or more Python tracebacks in a scenario's console excerpt, with an Omniscient path, constitute an attributable exception storm. Native thread-affinity warnings are retained separately and are not Python exceptions.

Content uses exact cached pre-encode product RGBA, compared with a separate test-only C++ plug-in calling `BaseDraw::GetViewportImage` directly for the intended view. The reference plug-in is never compiled into or substituted for the product bridge. It is built from a private SDK copy under output; the shared SDK is untouched. The product image is bottom-up; independent SDK image rows are top-down. The reference receives the product's documented center crop, then area resampling to the capture size. RGB normalized mean absolute error (MAE) on 160×90 area-reduced images must be ≤0.02. There is no alignment search, colour fitting or orientation search. More than 99% black pixels fail the lit-fixture check even when the SDK reference is also black; that matching black reference identifies an unresolved host/source result. Nearly constant output against a structured reference also fails the blank check. Captured PNG, full reference PNG, fitted reference PNG, metrics, hold samples and console excerpt are retained per executed scenario.

Real GUI operations that have no public C4D API use the harness's `ui-request.json` / `ui-response.json` protocol and Computer Use. Each reply includes a matching request ID, explicit verification and saved fresh UI evidence. The protocol is portable; it does not emulate viewport selection with unsupported SDK bits. Without that driver, these rows are OBSERVE instead of passing. View layout command IDs were enumerated in the running 2026.4 editor: Single View 13620; two side-by-side views 13622; four views 13627; View 1 13635; Toggle Active View 13640; New View Panel 12544. C4D's Python `CallCommand` returns `None` even when the command executes, so resulting view state is the evidence. Real UI shortcuts F1/F2/F4 select Perspective/Top/Front and F5 restores four views; the in-process active-view index verifies the result.

The initial MAE limit of 0.06 accepted a visibly stale closed-panel frame (MAE 0.02918). Visual review rejected that false positive. The final limit is 0.02, validated against matching native/reference frames and that known wrong-view negative. Every retained executed image pair was re-evaluated using the final helper. Original `metrics.json` files remain unchanged; `analysis-v2.json`, `image-reanalysis.json` and `calibration-v2.json` retain the revision and checks. Only C03 changed verdict during reanalysis. The small test scene limits the discriminative power of this metric for nearly identical views in arbitrary scenes.

## Reproduction commands

The Home-foreground results below are historical. Reproducing that startup condition requires the original `codex/c4d-viewport-fixes` harness; the current courtesy harness always seeds Home off and records OS visibility. See “Running without disturbing the owner”.

Run from this branch's worktree. Use fresh output paths for every attempt.

```sh
PY=/Users/raphael/miniforge3/bin/python3
PACKAGE=/Users/raphael/Dev/Omniscient/cinema4d-worktree-outputs-20261025/c4d-dev/output/dev-consolidation-20261025/package/Omniscient_c4d_v1.1.0-macos-arm64-stream.zip
RECEIVER=/Users/raphael/Dev/Omniscient/omniscient-blender-private/scripts/fake_webrtc_receiver.py

nice -n 10 "$PY" scripts/acceptance/viewport_matrix.py \
  --package "$PACKAGE" --output-dir output/viewport-reference-build \
  --prepare-only --build-reference \
  --developer-dir /Applications/Xcode.app/Contents/Developer

REFERENCE=output/viewport-reference-build/build/bin/Release/plugins/viewport_reference
nice -n 10 "$PY" scripts/acceptance/viewport_matrix.py \
  --package "$PACKAGE" --output-dir output/viewport-matrix-rerun \
  --fresh-processes --ui-timeout 180 \
  --local-receiver "$RECEIVER" --reference-module "$REFERENCE"
```

Add `--scenario A12` (repeatable) for a targeted reproduction. In fresh-process mode the current UI journal is under the path in `current-scenario.json`; the aggregate copies each completed scenario's evidence into its own ID directory. Without `--fresh-processes`, selected host scenarios reuse C4D; that mode reproduces the separate repeated-start finding below. In the historical harness, `--visible-ui` required a GUI driver to expose Main; the current harness always measures OS visibility and retains this flag for command compatibility. The built reference module requires a compatible Cinema 4D SDK; aiortc/Pillow/numpy are external harness dependencies. The native reference source supports SDK platforms; its supplied build helper is macOS/Xcode-specific. No Windows qualification was attempted.

## Startup and harness preparation evidence

The first isolated launch stopped at License Manager with “Unable to contact MaxonApp Service”, followed by “Invalid License”. The installed Maxon App also initially reported that its service was unavailable. Opening the installed Maxon App was followed by the local service becoming available; no repair, credential entry or licensing preference change was performed by the harness. A fresh isolated retry reached the editor. Screenshots and logs remain in `preparation/` and `preparation2/`.

A Computer Use app refresh after the first failed process had exited briefly launched an untitled default-preferences C4D instance. It was immediately quit without test edits. All scenes, plug-ins, tested settings and layouts used for qualification were subsequently confined to owned isolated processes. No user scene was loaded or edited.

The initial `corelibs`-only pilot excluded the preference-installed product plug-in in this C4D build. Normal module discovery resolved it. Other pilots retained and corrected driver errors involving `CallCommand` return values, native image orientation and the requirement for a real receiver before the production capture clock runs. Pilot failures are not product qualifications. `qualified-matrix/` is the independent-process qualification attempt.

The exact ZIP passed all nine existing helper/broker smoke checks; `helper-smoke/summary.json` also confirms helper and broker cleanup. Image-analysis selfchecks exercise matching pixels, black output and verdict precedence. These checks do not substitute for GUI or phone qualification.

## Results

Conservative outcomes retain a failure observed for a scenario even when a later visibility control passes. The foreground Home window condition is explicit below. These are functional qualification results, not a claim that every failure is caused by the plug-in.

**43 scenarios: 33 PASS / 4 FAIL / 5 OBSERVE / 1 SKIP.**

All measured holds are at least ten seconds. No crash or attributable Python exception storm was observed during these qualification holds. A12 fails the strict heartbeat proxy; C03 and E06 fail content/continuity; F03 fails nominal production and the lit-fixture black check during the retained startup condition.

| ID | Scenario | Verdict | Frames/s | RGB MAE | Evidence | Note |
|---|---|---|---:|---:|---|---|
| A01 | Gouraud shading | PASS | 30.01 | 0.00113 | [metrics](../output/viewport-matrix-20261025/qualified-matrix/A01/analysis-v2.json) |  |
| A02 | Gouraud shading (lines) | PASS | 30.00 | 0.00116 | [metrics](../output/viewport-matrix-20261025/qualified-matrix/A02/analysis-v2.json) |  |
| A03 | Quick shading | PASS | 29.91 | 0.00110 | [metrics](../output/viewport-matrix-20261025/qualified-matrix/A03/analysis-v2.json) |  |
| A04 | Constant shading | PASS | 30.00 | 0.00126 | [metrics](../output/viewport-matrix-20261025/qualified-matrix/A04/analysis-v2.json) |  |
| A05 | Hidden line | PASS | 30.00 | 0.00054 | [metrics](../output/viewport-matrix-20261025/qualified-matrix/A05/analysis-v2.json) |  |
| A06 | Lines | PASS | 30.00 | 0.00097 | [metrics](../output/viewport-matrix-20261025/qualified-matrix/A06/analysis-v2.json) |  |
| A07 | Wireframe style | PASS | 29.98 | 0.00097 | [metrics](../output/viewport-matrix-20261025/qualified-matrix/A07/analysis-v2.json) |  |
| A08 | Isoparms style | PASS | 29.99 | 0.00097 | [metrics](../output/viewport-matrix-20261025/qualified-matrix/A08/analysis-v2.json) |  |
| A09 | Box style | PASS | 30.01 | 0.00096 | [metrics](../output/viewport-matrix-20261025/qualified-matrix/A09/analysis-v2.json) |  |
| A10 | Textures off | PASS | 30.00 | 0.00080 | [metrics](../output/viewport-matrix-20261025/qualified-matrix/A10/analysis-v2.json) |  |
| A11 | Textures on | PASS | 29.99 | 0.00113 | [metrics](../output/viewport-matrix-20261025/qualified-matrix/A11/analysis-v2.json) |  |
| A12 | Enhanced viewport + SSAO + shadows + transparency | FAIL | 30.00 | 0.00084 | [metrics](../output/viewport-matrix-20261025/confirmations/A12/analysis-v2.json) | Home foreground: heartbeat gap; visible control passes |
| A13 | Viewport post effects | PASS | 30.00 | 0.00113 | [metrics](../output/viewport-matrix-20261025/qualified-matrix/A13/analysis-v2.json) |  |
| A14 | Viewport depth of field | PASS | 30.00 | 0.00113 | [metrics](../output/viewport-matrix-20261025/qualified-matrix/A14/analysis-v2.json) |  |
| A15 | HUD and grid off | PASS | 30.02 | 0.00056 | [metrics](../output/viewport-matrix-20261025/qualified-matrix/A15/analysis-v2.json) |  |
| A16 | HUD and grid on | PASS | 29.90 | 0.00113 | [metrics](../output/viewport-matrix-20261025/qualified-matrix/A16/analysis-v2.json) |  |
| B01 | Single view | PASS | 30.00 | 0.00113 | [metrics](../output/viewport-matrix-20261025/qualified-matrix/B01/analysis-v2.json) |  |
| B02 | Four views, streamed view active | PASS | 30.00 | 0.00150 | [metrics](../output/viewport-matrix-20261025/qualified-matrix/B02/analysis-v2.json) |  |
| B03 | Four views, original streamed view inactive | OBSERVE | 30.01 | 0.00150 | [metrics](../output/viewport-matrix-20261025/qualified-matrix/B03/analysis-v2.json) | Follows active Top view |
| B04 | Two views | PASS | 30.00 | 0.00149 | [metrics](../output/viewport-matrix-20261025/qualified-matrix/B04/analysis-v2.json) |  |
| B05 | Switch arrangements while streaming | PASS | 29.99 | 0.00150 | [metrics](../output/viewport-matrix-20261025/qualified-matrix/B05/analysis-v2.json) |  |
| B06 | Maximize view | PASS | 29.99 | 0.00113 | [metrics](../output/viewport-matrix-20261025/qualified-matrix/B06/analysis-v2.json) |  |
| B07 | Restore view | PASS | 30.00 | 0.00150 | [metrics](../output/viewport-matrix-20261025/qualified-matrix/B07/analysis-v2.json) |  |
| C01 | Switch active view between panels | OBSERVE | 29.94 | 0.00150 | [metrics](../output/viewport-matrix-20261025/qualified-matrix/C01/analysis-v2.json) | Follows active panel |
| C02 | Open new view panel and stream its view | OBSERVE | 30.00 | 0.00278 | [metrics](../output/viewport-matrix-20261025/qualified-matrix/C02/analysis-v2.json) | Follows active detached panel |
| C03 | Close streamed view panel | FAIL | 29.99 | 0.02918 | [metrics](../output/viewport-matrix-20261025/visible-confirmations/C03/analysis-v2.json) | Stale closed-panel pixels; also fails on phone |
| C04 | Observe pinned view versus active view | OBSERVE | 30.00 | 0.00150 | [metrics](../output/viewport-matrix-20261025/qualified-matrix/C04/analysis-v2.json) | Follows Top rather than original Perspective |
| D01 | Editor camera | PASS | 30.06 | 0.00168 | [metrics](../output/viewport-matrix-20261025/qualified-matrix/D01/analysis-v2.json) |  |
| D02 | Scene camera | PASS | 29.99 | 0.00113 | [metrics](../output/viewport-matrix-20261025/qualified-matrix/D02/analysis-v2.json) |  |
| D03 | Orthographic top | PASS | 29.99 | 0.00099 | [metrics](../output/viewport-matrix-20261025/qualified-matrix/D03/analysis-v2.json) |  |
| D04 | Orthographic front | PASS | 30.02 | 0.00127 | [metrics](../output/viewport-matrix-20261025/qualified-matrix/D04/analysis-v2.json) |  |
| D05 | Safe frames and film offset | PASS | 30.00 | 0.00108 | [metrics](../output/viewport-matrix-20261025/qualified-matrix/D05/analysis-v2.json) |  |
| D06 | Render resolution aspect change | PASS | 30.00 | 0.00119 | [metrics](../output/viewport-matrix-20261025/qualified-matrix/D06/analysis-v2.json) |  |
| E01 | Main window resize | PASS | 29.99 | 0.00111 | [metrics](../output/viewport-matrix-20261025/qualified-matrix/E01/analysis-v2.json) |  |
| E02 | View splitter resize | OBSERVE | — | — | [metrics](../output/viewport-matrix-20261025/qualified-matrix/E02/analysis-v2.json) | Splitter drag blocked by Computer Use coordinate mapping |
| E03 | Open second document | PASS | 30.00 | 0.00083 | [metrics](../output/viewport-matrix-20261025/qualified-matrix/E03/analysis-v2.json) |  |
| E04 | Switch documents | PASS | 30.00 | 0.00113 | [metrics](../output/viewport-matrix-20261025/qualified-matrix/E04/analysis-v2.json) |  |
| E05 | New document | PASS | 29.99 | 0.00087 | [metrics](../output/viewport-matrix-20261025/qualified-matrix/E05/analysis-v2.json) |  |
| E06 | Close active document | FAIL | 0.00 | 0.10818 | [metrics](../output/viewport-matrix-20261025/visible-confirmations/E06/analysis-v2.json) | No new frames after closing active document |
| E07 | Reopen test scene | PASS | 30.00 | 0.00090 | [metrics](../output/viewport-matrix-20261025/qualified-matrix/E07/analysis-v2.json) |  |
| F01 | Hardware viewport renderer | PASS | 30.00 | 0.00113 | [metrics](../output/viewport-matrix-20261025/qualified-matrix/F01/analysis-v2.json) |  |
| F02 | Standard viewport renderer | SKIP | — | — | [metrics](../output/viewport-matrix-20261025/qualified-matrix/F02/analysis-v2.json) | No separate Standard/software native backend exposed |
| F03 | Redshift Viewport Rendering | FAIL | 26.38 | 0.00002 | [metrics](../output/viewport-matrix-20261025/ipr-timed/F03/analysis-v2.json) | Home-foreground IPR startup; visibility control below |

With Home dismissed before streaming, the four control results are recorded separately:

| ID | Visible-main verdict | Frames/s | MAE | Max heartbeat age (s) |
|---|---|---:|---:|---:|
| A12 | PASS | 30.01 | 0.00157 | 0.632 |
| C03 | FAIL | 29.99 | 0.02918 | 0.105 |
| E06 | FAIL | 0.00 | 0.10818 | 0.110 |
| F03 | PASS | 30.01 | 0.00040 | 0.439 |

The controlled runs are in `visible-confirmations/`. Passing controls do not erase the earlier observed condition. These controls ran later, so visibility and host/cache warmup were not experimentally separated. C02’s activation path opened two detached panels; its held source was index 8. The corrected single-panel C03 starts on index 4 and validates closure separately.

## Additional lifecycle finding

Repeated host stream starts in one C4D process produced only about 9.6–10.9 frames/s after a first stream near 30, despite nominal 30, matching content, no exception storm and responsive C4D. Fresh signaling IDs did not remove it: `isolation-check/A02` and `A03` reproduce it. Fresh C4D processes for the same Gouraud-lines and quick-shading changes returned to about 30 frames/s. Therefore the low rates in the reused-process attempts are not attributed to those display modes.

Reproduce with the command above, omit `--fresh-processes`, and select `--scenario A01 --scenario A02 --scenario A03`. Each row stops streaming, creates its independent scene and starts a new signaling session before applying its shading change. Suspected locations are `Omniscient/lib/stream/runtime.py` (`stop_stream`, `_stop_threads_locked`, `_run_capture_clock`, event coalescing and session recovery) and native capture enable/cache reset lifecycle in `native/c4d_bridge/src/omniscient_c4d_bridge.cpp`. This is a suspicion, not a root-cause claim. The packet's five known unit failures concern recovery/retry state, so this finding may be related; those unit tests were not changed or rerun. No product fix was attempted.

## Failure reproductions and suspected code

Use the common package/local-peer/reference command above with a fresh output directory and the indicated `--scenario`. These are candidate code locations, not established root causes; no product fix was made.

- **A12 — short main-thread observation stall with Home foreground.** Run `--scenario A12` without `--visible-ui`, leaving the isolated startup Home window open. Start streaming, enable HQ/SSAO/shadows/transparency and textures, and retain the recovery plus hold. The repeat has a 2.124-second heartbeat age, while the mutation acknowledgement is 0.111 seconds. It recovers inside the three-second frame allowance and then produces 30.001 frames/s with MAE 0.00084. With the Main viewport exposed it passes, and the phone run also passes. This is a strict main-thread-heartbeat failure under the foreground-Home condition, rather than a sustained stream stop. Suspected boundary: `native/c4d_bridge/src/omniscient_c4d_bridge.cpp` (`CaptureViewportImageRGBA`, post-draw/readback gating) and `Omniscient/lib/stream/runtime.py` capture/main-thread event scheduling. Host effect setup and UI visibility may contribute; no exception establishes attribution. Evidence: `qualified-matrix/A12`, `confirmations/A12`, `visible-confirmations/A12`.

- **C03 — closed view remains the cached source.** Run `--scenario C03 --ui-timeout 180`; open/activate the prepared new view, start streaming, and close that view through its native close button. Compare against the remaining Main view without activating a different viewport until after the hold. About 30 frames/s continue to be written, but the image retains the closed panel’s large HUD, border and framing. MAE is 0.02918 against the remaining view, above the final 0.02 limit. Across the repeat hold there are zero fresh cache publications and 318 `post_draw_skip_view_changed` increments. This also reproduces with Home closed beforehand and on the phone (MAE 0.03624); advancing receive counters do not establish correct content. Suspected locations: native `ResolveActiveBaseDraw` / post-draw view-change gate and `Omniscient/lib/stream/viewport_capture.py::_native_repeat_or_obsolete`, whose cache identity handling distinguishes documents while allowing repeated acquisition reuse. Evidence: `confirmations/C03/contact.png`, `confirmations/C03/samples.json`, `visible-confirmations/C03`, `phone-subset/C03`.

- **E06 — active-document close leaves a running but frozen session.** Run `--scenario E06`. The harness opens a second disposable fixture, starts streaming from it, then closes it with `KillDocument` and makes the original fixture active. After the three-second allowance, the full hold produces zero new frames and keeps the old document image (MAE 0.10818). C4D remains responsive, the helper/peer remain connected, and no recovery starts. The repeat records 126 capture attempts but no native capture/counter progress. This reproduces with the Main viewport exposed. Suspected locations: `Omniscient/lib/stream/viewport_capture.py::_capture_frame` document-reference comparison/cache invalidation and native document-generation/cache rearming; also `runtime.py` capture/recovery health detection because it reports a healthy running session. No exception storm or diagnostic error identifies the exact cause. Evidence: `qualified-matrix/E06`, `confirmations/E06`, `visible-confirmations/E06`.

- **F03 — integrated Redshift IPR startup with Home foreground.** Run `--scenario F03` without `--visible-ui`. Verified command 1040239 (`Start IPR`) is toggled while streaming, with no GUI-verification delay before the three-second allowance and hold. Production is 26.378 frames/s, below 27. The captured and independent SDK images both remain over 99.98% black at the snapshot; they match numerically, but the lit-fixture black check also fails. The matching black host reference prevents an encoder-specific attribution. A later settled IPR preview renders the textured scene normally. The visible-main timed control also passes at 30.01 frames/s with correct rendered content; the retained failure therefore has an explicit startup/window-state condition. Suspected boundary: host Redshift viewport initialization/visibility plus native `CaptureViewportImageRGBA` / post-draw publication and `runtime.py::_run_capture_clock`. The black host reference prevents attributing missing scene content solely to the plug-in. Evidence: `ipr-timed/F03`, `confirmations/F03`, `visible-confirmations/F03`.

## iPhone 13 end-to-end subset

One C4D signaling session and one diagnostic receiver process covered A12, B02, C03, D03 and E04 under `devlock`. Pairing completed unattended. The receiver is debug bundle `com.stellaxis.omniscient.ios.debug`, version 3.1.16 build 247, executable SHA-256 `1ca458628f31bc02a2ae625ecae7a68bddfb0ff5c3377c572c936d3da20423c5` (the same pinned receiver used by the Maya matrix). Existing signing was validated without changes. The iPhone 15 was not used.

**5/5 receive/decode/presentation continuity checks pass; combined host checks are 4 PASS / 1 FAIL (C03).** The phone’s monotonic observations show progress throughout every hold, with no progress gap exceeding the three-second continuity guard. This is a functional continuity check, not a latency benchmark.

| Case | Received / decoded / presented frame delta | Receiving | Combined host result |
|---|---|---|---|
| A12 | 311 / 311 / 313 | PASS | PASS |
| B02 | 319 / 319 / 319 | PASS | PASS |
| C03 | 319 / 319 / 319 | PASS | FAIL |
| D03 | 314 / 314 / 315 | PASS | PASS |
| E04 | 315 / 315 / 316 | PASS | PASS |

The stale-content failure after view closure remains present on the phone path despite continuing frame counters. `phone-subset/phone-observations.jsonl`, per-row metrics and `phone-continuity-validation.json` retain the evidence. C4D and the diagnostic receiver driver were stopped, the lock was released, and cleanup reports no errors.

```sh
nice -n 10 "$PY" scripts/acceptance/viewport_matrix.py \
  --package "$PACKAGE" --output-dir output/viewport-phone-rerun \
  --phone --ui-timeout 180 --reference-module "$REFERENCE" \
  --ios-app '/Users/raphael/Dev/Omniscient/omniscient-maya/output/receiver/maya-ar-scan-physical-03/Omniscient.app'
```

## Owner decisions, skips and remaining risks

- The original B03, C01, C02 and C04 rows retained OBSERVE because source selection followed the active view. The owner has since chosen “stays on its view”; see “Fixes 2026-10-25” for the resulting contract and PASS/FAIL reruns.
- E02 remains OBSERVE and unqualified: Computer Use failed the splitter drag with `windowNotFoundAtPosition((2675.5, -1230.0))`, including after refreshing the main-window binding. The divider change was not applied, so no post-change pixels or hold are fabricated. Evidence is `qualified-matrix/_runs/E02/ui-before.jpg` and `ui-driver-blocker.txt`. Next option: service E02’s UI request with a manual splitter drag, then rerun it.
- F02 is SKIP: native viewport configuration exposes no separate Standard/software GPU backend here. The test log identifies Metal, and the Viewport configuration screenshot retains the available options. `HQ_VIEWPORT` is an effect-quality flag, not proof of a second backend. Maxon’s [C4D 2026 Viewport Hardware documentation](https://help.maxon.net/c4d/2026/en-us/Content/html/PREFSOPENGL-PREF_OPENGL_MAIN_GROUP.html) describes Metal as the macOS native framework. Integrated Redshift viewport rendering is tested separately in F03.
- The owner should decide the support contract for a streaming editor obscured by C4D Home. The foreground-Home A12 and F03 outcomes and visible-main controls are both retained, rather than flattening them into an unconditional renderer claim.
- The repeated-start slowdown is an additional observation outside the 43 independent matrix rows. Its preparation/window visibility and session lifecycle need a focused follow-up before assigning a root cause or relating it to the five known recovery/retry unit failures.
- The method qualifies this static lit/textured fixture, C4D 2026.4, macOS/GPU and phone receiver only. Larger or animated scenes, other displays/colour profiles, other GPUs, Windows/Intel, physical AR/LiDAR, interrupted Wi-Fi and extended soak remain untested. Renderer warmup and foreground-window state matter. The RGB metric has been checked against a real wrong-view negative, but near-identical views in other scenes need their own evidence.
- No product code, installed C4D plug-in or normal preference setting was edited for the matrix; all test changes and the SDK build were isolated. The brief unintended default-preferences app launch is disclosed above. No global configuration needed backup/restoration. Output artifacts are intentionally excluded from the commit. No version bump, push or GitHub Actions were performed.

## Fixes 2026-10-25

Work is confined to `codex/c4d-viewport-fixes`, created from `codex/c4d-viewport-matrix` `08ecbd1` in `/Users/raphael/Dev/omni-worktrees/omniscient-cinema4d/c4d-viewport-fixes`. The package remains 1.1.0. No push, version bump, or changes to master, dev, or other worktrees. Heavy work and owned C4D processes run at nice 10. Every GUI launch checks that Maya GUI is absent and the iPhone 13 lock is free, polling every two minutes for up to four hours. Gate journals retain the waits; completed holds also check for a concurrent Maya process.

### Binding and document recovery

The contract is now **stays on its view**. Activating another usable panel leaves the stream on its original view. Native selection validates the saved identity against the current document's live BaseDraw list, requiring an editor window and usable frame, without dereferencing the saved pointer. If that view becomes unusable, selection prefers the active usable view of the active document, then the first usable view in document order. A different active document selects its usable editor view. Capture transitions clear the binding. Draw gates and cache producers use the same selector; a binding change discards old cached pixels. Cache-invalidating selection runs before taking the cache mutex.

Python capture catches `ReferenceError` from comparing a document wrapper invalidated by `KillDocument`, invalidates the frame generation and native document identity, and continues in the active document without stopping the session. Added tests compile and exercise the production C++ selector for activation, layout removal, closed panel fallback and document replacement, and exercise continued Python capture after a deleted wrapper.

The final-package host subset is **11 PASS / 1 FAIL under the original strict cadence criterion**. C03 and E06 meet the requested three-second rebind and live-session requirements with correct pixels. E06 retains a cadence failure. B03/C01/C02/C04 now have PASS/FAIL expectations, with no owner-choice exemption. C01 leaves Front active during the hold; returning to Perspective cannot hide unwanted following.

| ID | Before | After | Frames/s | RGB MAE | Evidence / result |
|---|---|---|---:|---:|---|
| C03 | FAIL: stale panel | PASS | 29.983 | 0.00113 | [metrics](../output/viewport-fixes-20261025/final-functional/C03/metrics.json); rebind 1.960 s; session alive |
| E06 | FAIL: zero frames | FAIL | 10.469 | 0.00113 | [metrics](../output/viewport-fixes-20261025/final-functional/E06/metrics.json); rebind 0.904 s; session alive |
| B03 | OBSERVE: follows active | PASS | 29.973 | 0.00150 | [metrics](../output/viewport-fixes-20261025/final-functional/B03/metrics.json); stays bound |
| C01 | OBSERVE: follows active | PASS | 30.045 | 0.00150 | [metrics](../output/viewport-fixes-20261025/final-functional/C01/metrics.json); stays bound |
| C02 | OBSERVE: follows active | PASS | 30.001 | 0.00113 | [metrics](../output/viewport-fixes-20261025/final-functional/C02/metrics.json); stays bound |
| C04 | OBSERVE: follows active | PASS | 29.994 | 0.00150 | [metrics](../output/viewport-fixes-20261025/final-functional/C04/metrics.json); stays bound |
| A01 | PASS | PASS | 30.002 | 0.00113 | [metrics](../output/viewport-fixes-20261025/final-functional/A01/metrics.json) |
| B02 | PASS | PASS | 29.996 | 0.00150 | [metrics](../output/viewport-fixes-20261025/final-functional/B02/metrics.json) |
| D03 | PASS | PASS | 30.070 | 0.00099 | [metrics](../output/viewport-fixes-20261025/final-functional/D03/metrics.json) |
| E04 | PASS | PASS | 29.997 | 0.00113 | [metrics](../output/viewport-fixes-20261025/final-functional/E04/metrics.json) |
| E05 | PASS | PASS | 30.014 | 0.00125 | [metrics](../output/viewport-fixes-20261025/final-functional/E05/metrics.json) |
| E01 | PASS | PASS | 30.007 | 0.00111 | [metrics](../output/viewport-fixes-20261025/final-functional/E01/metrics.json) |

A separate E06 confirmation measured **22.621 fps before close / 11.996 fps after**, rebind **2.536 s**, correct pixels and the same live session. The final host run measured **10.469 fps** after close, with independent C4D draw callbacks and native publications at the same rate. The exposed Main window and active process assertion do not establish the cause of this reduced cadence. The frozen session is repaired; nominal-rate desktop qualification remains unresolved. See [baseline confirmation](../output/viewport-fixes-20261025/E06-confirmation/E06/metrics.json) and [final recovery/samples](../output/viewport-fixes-20261025/final-functional/E06).

Preparation errors are excluded: an initial overlong Unix socket path (now shortened inside the worktree); B03 F2/F5 layout changes that made the old view unusable; and initial coordinate failures. Corrected GUI actions verify Top/Front active indices while the original Perspective view remains usable. C03 keeps the closed panel's active index 4 during its hold while the capture identity moves to surviving Main view 0, so activation cannot hide a failed fallback. Earlier packages/runs remain as supporting evidence; the table above uses the final native binary.

### A12 / F03 attribution

The test-only SDK module records independent `SceneHookData::Draw(DRAW_PASS)` timestamps. It does not call the product bridge. The harness separately records native acquisition/publication counts, shared-memory writes, heartbeat ages, NSWindow visibility/minimization, and actual process activity state. Recovery and steady holds are separate. These callbacks observe C4D's redraws, including draws requested by the product; they are not a host-only natural-redraw control.

The product **already contained** a streaming-scoped `NSProcessInfo` activity using user-initiated and latency-critical options. It is unchanged. Assertion-off controls replace it only in the isolated test worker; actual state is checked throughout the hold. An early attempted off pilot failed to forward its environment flag and observed an active token; that pilot is excluded.

| Visible Main | Assertion | Result | C4D redraw/s | Native capture/s | Native publish/s | Max heartbeat age (s) | Max recovery draw gap (s) |
|---|---|---|---:|---:|---:|---:|---:|
| [A12](../output/viewport-fixes-20261025/windows-final/enabled-visible/A12/metrics.json) | on | FAIL | 29.958 | 29.958 | 29.958 | 2.832 | 2.662 |
| [F03](../output/viewport-fixes-20261025/windows-final/enabled-visible/F03/metrics.json) | on | FAIL | 29.511 | 29.511 | 29.227 | 0.648 | 0.622 |
| [A12](../output/viewport-fixes-20261025/windows-final/disabled-visible/A12/metrics.json) | off | FAIL | 28.906 | 28.906 | 28.811 | 2.288 | 2.302 |
| [F03](../output/viewport-fixes-20261025/windows-final/disabled-visible/F03/metrics.json) | off | PASS | 29.017 | 28.541 | 27.875 | 0.422 | 0.332 |

See [stall counter analysis](../output/viewport-fixes-20261025/windows-final/enabled-visible/A12/stall-attribution.json). A12 reproduces with an exposed, non-minimized Main window both with and without the assertion. In the assertion-on stall, consecutive worker observations span **2.847 s**, including **2654 ms summed inside six native synchronous C4D DrawViews calls** and **138 ms of viewport readback/conversion**. Independent recovery callbacks fall to **4.831/s**, then return to **29.958/s** during the hold. This locates the observed stall primarily in the host draw operation; it does not prove an obscuration/App Nap limit or exclude an interaction with product-driven draws. The existing activity does not remove the gap.

F03 with the assertion on produces **29.511 C4D redraws/s** and **29.227 native publications/s**, but both the capture and independent uncached SDK reference are **over 99.98% black** (MAE **0.00010**). With the assertion off, another fresh run renders the fixture correctly, with MAE **0.00061** and **27.875 native publications/s**. These single controls show variable IPR initialization; they do not prove the assertion causes the black image. There is no demonstrated steady publication drop while C4D continues to produce correct reference content. No new mitigation is justified by these measurements.

**Historical viewport-fixes blocker (superseded by the OS-verified controls below).** Full-size owned Finder and Zen cover windows were moved to the same DELL display, raised and zoomed, but C4D's native Main `occlusionState` remained visible. Minimize-button and Window > Minimize actions likewise left native `isMiniaturized=false` throughout the sampled holds. The covered runs timed out during UI preparation; minimized runs with the wrong native state are unqualified regardless of their raw content/heartbeat verdict. Evidence: [window suite](../output/viewport-fixes-20261025/windows-final), per-run `ui-journal.jsonl`, `ui-minimized-menu.json`, `c4d-state.json`, `recovery.json` and `samples.json`. That harness assigned OBSERVE when the requested OS/activity state was not verified; the courtesy harness assigns INVALID.

A further isolated pause/resume control confirms the automation blocker: both [minimize](../output/viewport-fixes-20261025/pause-minimized) and [cover with smaller Main](../output/viewport-fixes-20261025/pause-covered) record **zero frame writes and zero product DrawViews calls during the paused observation intervals**, yet Main remains natively visible and non-minimized. Resumed three-second intervals record 86/89 frame writes and 87/86 product draws respectively. The cover was independently selected in Zen's Window menu on DELL, with a 2560×1440 cover and a 1920×1050 Main target. The requested OS state still was not verified. This does not support the theory that continuous product capture immediately undid an otherwise successful minimize/cover action.

**Verdict:** the visible failures cannot be explained solely as macOS throttling of an obscured C4D window. A12 blocks in the host draw operation; F03 sometimes exposes a black host SDK source. Definitive host/platform-versus-product attribution requires verified covered/minimized controls and a host-only redraw/IPR control. Next best option, if the paused control also cannot establish the OS state, is a manual foreground minimize/cover operation servicing the same harness UI request, then the assertion-on/off three-state rerun. No platform limitation was declared and no speculative product change was added. The automated OS controls below replace that manual preparation step.

### GUI etiquette: OS-verified A12 / F03 controls

The previous three-state automation blocker is resolved for these retained controls. The worker uses its own NSAccessibility implementation when macOS denies `osascript` assistive access. Main's native window number binds every sample to CGWindowList. The Dell frame was discovered as `[2152, -1440, 2560, 1440]` in CG coordinates, with no hard-coded placement coordinates. All rows below verified the requested state and the enabled scoped activity throughout recovery and hold. The product ZIP is unchanged: `931531dad66e58c8a2affee020c0dd9d1ec11b48fbb4d9ba9bb45b401eb3fe9e`.

`Raw / qualification` separates existing numerical checks from desktop qualification. Covered and minimized controls are always INVALID for ordinary qualification, including when their raw checks pass. They are deliberate attribution controls, not desktop PASS results.

| State | Case | OS samples verified | Raw / qualification | Capture fps | Fresh publish/s | Max heartbeat age (s) | RGB MAE |
|---|---|---:|---|---:|---:|---:|---:|
| visible | [A12](../output/gui-etiquette-20261025/visible-A12-final/A12/metrics.json) | 103/103 | PASS / PASS | 29.998 | 29.998 | 1.430 | 0.00094 |
| visible | [F03](../output/gui-etiquette-20261025/visible-F03-v2/F03/metrics.json) | 67/67 | FAIL / FAIL | 28.674 | 28.483 | 2.148 | 0.00101 |
| covered | [A12](../output/gui-etiquette-20261025/covered-A12-final/A12/metrics.json) | 106/106 | PASS / INVALID | 29.999 | 29.999 | 0.684 | 0.00132 |
| covered | [F03](../output/gui-etiquette-20261025/covered-F03-v2/F03/metrics.json) | 120/120 | FAIL / INVALID | 29.995 | 29.901 | 2.135 | 0.00100 |
| minimized | [A12](../output/gui-etiquette-20261025/minimized-A12-v2/A12/metrics.json) | 90/90 | FAIL / INVALID | 29.442 | 29.442 | 2.180 | 0.00088 |
| minimized | [F03](../output/gui-etiquette-20261025/minimized-F03-v2/F03/metrics.json) | 110/110 | FAIL / INVALID | 30.002 | 29.335 | 2.159 | 0.00064 |

Every retained image/reference pair is non-black and passes the unchanged 0.02 MAE limit. Fresh publication remains above 27/s in all six controls. A12 passes visible and covered; its minimized control exceeds the two-second heartbeat limit. F03 exceeds that heartbeat limit in every state. The current controls reproduce a responsiveness issue across visibility states, without reproducing the previous black IPR source. They do not establish host-versus-product causation; a host-only redraw/IPR control and repeated assertion-off comparisons remain useful next steps. No product mitigation or threshold change is justified by these samples.

CGWindow geometry verifies zero exposed Main-frame area under the owned opaque cover. C4D's NSWindow `occlusion_visible` still stays true in that condition, so it must not be treated as proof that the viewport body is exposed or that macOS entered a particular throttling state. Minimized samples independently record native `miniaturized=true`, native `visible=false`, and no onscreen CG window. [Live minimized evidence](../output/gui-etiquette-20261025/live-minimized.json) and [covered geometry](../output/gui-etiquette-20261025/covered-F03-v2/F03/samples.json) retain the distinction.

Earlier visible A12 attempts intersected Finder/CodexBar windows and are INVALID. The first covered A12 attempt lost the requested activity state and reset its native publication counter; it is excluded. The repeated-process B02 control retains its genuine 10.999 fps FAIL with visible=true. Fresh-process final A01 and B02 both PASS at **29.989 / 30.008 fps**, with visible=true throughout, no Home dialog/dismissal, and normal guard exit code 0. See [final qualification](../output/gui-etiquette-20261025/qualification-final/summary.json). This preserves the existing repeated-start finding.

The ten requested pure/guard tests pass. A native lifecycle test verifies normal stop and guard exit within 0.052 seconds of parent SIGKILL, without a DCC launched for that crash test. A live idle-gate dry run at 0.369 seconds queues DEFERRED and sends zero input events. [Unit log](../output/gui-etiquette-20261025/unit-tests-final.log), [lifecycle evidence](../output/gui-etiquette-20261025/guard-lifecycle-final/results.json), [gate evidence](../output/gui-etiquette-20261025/input-gate-probe/result.json), [verification index](../output/gui-etiquette-20261025/verification.json).

Display evidence uses native application-window captures: [Dell C4D](../output/gui-etiquette-20261025/display-dell-window.png), [main-display Zen](../output/gui-etiquette-20261025/display-retina-window.png), [Acer Claude](../output/gui-etiquette-20261025/display-acer-window.png). Host full-desktop capture was denied; Computer Use also rejected capturing Codex itself, so an existing Zen window represents the main display. No screenshot hotkey was sent while the idle gate was closed. Raw captures and a lossless trim of the Dell capture's blank canvas are retained in [display metadata](../output/gui-etiquette-20261025/display-evidence.json). These window images do not claim to include desktop/menu-bar pixels outside their bounds. The next option for literal full-desktop captures is macOS Screenshot after HIDIdleTime reaches 300 seconds or inside an explicitly supplied interactive window.

An early Computer Use lookup raced a failed launch's cleanup and briefly started a default-preferences C4D instance. It was terminated immediately; the owner's main PRF retained its pre-existing modification time and size. All retained qualification and state-control runs use isolated preferences. Early PID-lookup, remote AX and guard-shutdown pilots remain as excluded preparation evidence. The final native guard stop/crash checks pass; no macOS permission setting was changed.

### iPhone 13

Final package tests use only iPhone 13 Pro UDID `00008110-000E55311E84801E`, under devlock. The existing pinned debug receiver (3.1.16 build 247) was validated and installed without signing changes. No iPhone 15 operation was performed. Both cases retain the same live signaling session across their respective close operations, with correct final pixels.

| Case | Result | Rebind (s) | Frames/s | Received / decoded / presented delta | Max progress gap (s) |
|---|---|---:|---:|---|---:|
| [C03](../output/viewport-fixes-20261025/phone-C03-timing/C03/metrics.json) | PASS | 0.153 | 30.003 | 859 / 859 / 858 | 1.199 |
| [E06](../output/viewport-fixes-20261025/phone-final/E06/metrics.json) | PASS | 1.320 | 29.996 | 370 / 369 / 365 | 1.402 |

The first final-package C03 run retained correct pixels, 29.989 fps and advancing phone counters, but recorded a **4.729 s upper bound** because rebind sampling started after the UI screenshot. That raw FAIL is retained in `phone-final/C03`. The harness now saves worker observations while waiting for the UI reply and includes them in rebind/session checks; the repeated final-package C03 sees the new source at **0.153 s**, before the screenshot finishes. See `phone-C03-timing/ui-observations-3.json`. The earlier first-package connected subset also passed both cases (C03 1.548 s / E06 0.654 s); it is supporting evidence, not substituted for the final-package results above.

Every completed phone run reports `device_lock_released=true` and no cleanup errors. The repeat respected a new Maya GUI/phone-lock wait before its launch.

### Tests and package

Final requested full pytest: **463 passed / 5 failed / 1 skipped in 60.60 s**, versus baseline **461 / 5 / 1**. The exact same five pre-existing failures remain: M1 reset-health `stream_generation`; M3 preconnect-ready-false and session-instance-change callbacks rejecting `timeout_s`; recovery-parity local-start-ack retry budget; and review-regressions connected-channels/broken-media retry. No recovery/retry test or runtime recovery logic was changed. Both new tests pass. Earlier focused view-binding/post-draw/latency parity selection passes **62/62**; the final full run also includes the final mutex-order correction. [Full log](../output/viewport-fixes-20261025/pytest-final.log), [focused log](../output/viewport-fixes-20261025/focused-final.log).

The native bridge was rebuilt with the installed C4D 2026.1 SDK and Xcode, using a private SDK copy under output. The independent reference/draw probe was built separately. The audited ZIP overlays only `viewport_capture.py` and the rebuilt native bridge onto the prior consolidated package, updates manifest hashes/provenance, and preserves helper bytes and version. Mach-O signature, arm64 architecture, dependency and archive audits pass. Final ZIP SHA-256: `931531dad66e58c8a2affee020c0dd9d1ec11b48fbb4d9ba9bb45b401eb3fe9e`. [Package metadata](../output/viewport-fixes-20261025/package-final/build.json), [package build log](../output/viewport-fixes-20261025/package-final-build.log), [native build log](../output/viewport-fixes-20261025/native-final-build.log). Output artifacts are not committed.

Final cleanup confirms **no Cinema 4D main, bundle helper/XPC, owned stream helper, local peer or test-controller process remains**. The disposable Zen and Finder cover windows were closed. The iPhone 13 lock is free. Dev remains `baff6fa`, master remains `d3f3137`, and the matrix base remains `08ecbd1`. [Cleanup evidence](../output/viewport-fixes-20261025/cleanup-final.json). At the end of the viewport-fixes job, nominal-rate desktop E06 qualification and complete A12/F03 three-state attribution remained blocked. The newer controls above establish the three OS states; causal host-only redraw/IPR and assertion-on/off work remains. This is not an all-green product matrix. No output artifacts are committed.

## Running without disturbing the owner

Use the host Python with PyObjC (`AppKit`, `Quartz`) and `psutil`; the documented miniforge Python has these dependencies. `gui_etiquette.py` provides the shared macOS launch, display, focus, input-gate, visibility and cleanup code. Before **every** GUI launch the harness waits for both Maya and Cinema 4D GUI executables to exit and for the iPhone 13 lock to be free. It journals admission every two minutes, for up to four hours. It never operates the iPhone 15.

The isolated preference directory is seeded **before launch** by C4D's headless `c4dpy`: `WPREF_COMMUNICATION_QUICKSTART_DIALOG` (`465001650`) is false, and `WPREF_QUICKSTART_LAST_UPDATE_VERSION` (`465003000`) records the installed version. The installed 2026 SDK's `ge_prepass.h` identifies these keys; `PREF_COMMUNICATION_QUICKSTART_DIALOG` (`1030`) is the preferences UI parameter mapped to the world preference. The isolated generator excludes Redshift, which is unnecessary for preference serialization; the GUI still loads its usual modules. Only the owner's licensing-method selector `licensetype.prf` is read and copied; owner preferences are never saved or edited. `g_showSplashScreen=false` suppresses the startup splash. There is no Home-dismissal UI request.

LaunchServices starts the app with `open -g -n -a`, explicit `--env`, `--stdout`, `--stderr`, and the original isolated arguments. The harness resolves the new executable PID against its prelaunch inventory, rather than tracking `open` or signaling a LaunchServices process group. A separate watchdog polls focus every 100 ms during GUI phases, remembers intentional owner app changes and the app before each scripted/UI step, and reactivates that app if the DCC or its installed helper grabs focus. It never activates the DCC. The watchdog pumps the macOS run loop to avoid stale NSWorkspace focus information. It stops on normal exit or SIGINT; a kernel-owned parent pipe also detects SIGKILL/crash even if the Cocoa observer stalls. Cleanup escalates a stuck guard after five seconds. Native lifecycle checks confirmed normal exit code 0 and guard disappearance within 0.052 seconds of a killed parent.

`NSScreen.localizedName` selects the DELL U2518D at runtime. Coordinates are converted using the main screen height: CGWindow and remote AX use a top-left origin, while the in-process [NSAccessibility position](https://developer.apple.com/documentation/appkit/nsaccessibility-swift.struct/attribute/position) uses the lower-left corner. Size is set before position. System Events first targets the owned PID's ` - Main` window. If macOS denies remote assistive access, the worker calls that same window's in-process `NSAccessibility` setters for `AXPosition`, `AXSize` and `AXMinimized`. The own-window path also orders Main above stray windows on the test display without making it key. Placement waits for one second of stable CG visibility (bounded to thirty seconds), since LaunchServices can finish background ordering after the first worker heartbeat. Neither path activates the app or uses macOS full-screen Spaces. CGWindow IDs come from the native NSWindow observer, so verification does not depend on remote AX permission or window-title disclosure. The fallback is the largest non-main screen; a single screen emits a `display=shared` warning. Display identity, frame, main-window bounds, CGWindow ID/onscreen flag, native NSWindow flags, frontmost PID, active display, occluders and unoccluded area are recorded with each timed sample. CGWindow bounds are available even when Screen Recording privacy hides window titles. Overlapping rectangles are subtracted as a union, so overlapping cover windows are not double-counted. Translucent covers are treated conservatively as occlusion.

A scenario with unverified visibility or an occluded/offscreen window is **INVALID**, even if its raw cadence/content checks fail. `measured_verdict` preserves those checks for attribution; it does not qualify a hidden run. A normal run retries once if the window is visible again, retains its invalid attempt, and otherwise leaves `rerun_required=true`. Explicit covered/minimized attribution controls also remain INVALID for ordinary qualification. Covered controls use an owned opaque AppKit window as an accessory app without making its window key or activating, ordered above the target on the selected display. Minimized controls set AXMinimized through the selected Accessibility path. Both use OS APIs without mouse/keyboard input and retain CG/AX state per sample.

Synthetic input requests are queued in `interactive-queue.jsonl` and reported **DEFERRED** while `HIDIdleTime < 300` seconds. To permit input during a known local-time window, pass `--interactive-window HH:MM-HH:MM` (overnight windows are supported). This is an input gate, not permission to activate the DCC. Scripted DCC APIs and nonactivating window placement are preferred. `--visible-ui` is retained as a compatibility flag; OS visibility is always measured. Computer Use adapters must recheck the idle/window gate immediately before each individual input event; read-only observation needs no idle allowance.

Cleanup first requests the existing worker's orderly shutdown and quit, then terminates new processes whose executables live in the C4D installation, including reparented `QuickLookThumbnailing.appex` and `MXAI_ImageSense` helpers, escalating remaining processes to kill. A baseline protects processes present before this harness session. Exact main-PID / isolated-argument ownership also protects a new owner-opened DCC or unrelated headless job and its children. `summary.json` retains remaining bundle/installation PIDs and cleanup errors.

This C4D harness contains no Maya launcher or Maya helper. The reusable launcher nevertheless enforces an isolated `MAYA_APP_DIR`, adds `-nosplash`, sets `MAYA_NO_HOME=1`, disables first-run CIP/CER prompts and seeds the actual installed Maya 2026 `showHomeScreenOnStartup` and `displayNewFeatureHighlights` optionVars. Maya GUI behavior is not qualified by C4D smoke tests.

Final GUI-etiquette cleanup reports no Cinema 4D installation process, owned stream helper, receiver, guard or cover process. The iPhone 13 lock is free. The owner main PRF hash is unchanged since pre-verification; its retained modification time is 15:19:50 on 25 October 2026. See [cleanup audit](../output/gui-etiquette-20261025/cleanup-final.json). No product file, scenario definition, existing numerical threshold, version or other worktree was changed. Output artifacts are excluded from the commit; no push was performed.
