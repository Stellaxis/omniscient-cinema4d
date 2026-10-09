# C4D iOS stream verification — 2026-10-08

**Current 1.0.2 acceptance:** Build 29 passes all 47 selected desk-phone checks on C4D 2026.4 and the selected iPhone 13 Pro/iOS 18.7.8, including continuous AR with joystick, scene playback and recording, one packaged native image and clean shutdown. Real ARKit positioning remains deferred at the user’s request. Video defaults to and caps at 30 fps. Complete document updates are retained for live motion in every timeline state, at up to ten Hz during video; the packaged SDK handler owns stream events and the test timer only observes results. [Ordinary benchmark 59](../test-results/c4d-performance-59/summary.json) passes two-minute AR/joystick motion at 29.983 presented fps and completes ten-minute recording at 29.972 presented fps, with 18,066 keyed frames. All measured phases have zero decoder/presentation freezes and clean shutdown. The complete practical benchmark remains failed: one brief group of fresh-image windows reaches 26.135/s, below the unchanged 27/s floor. The package is accepted for functional progress with an explicit nonblocking pacing warning, following the user’s request; full performance qualification remains unqualified. Physical hand motion and complex-scene/thermal limits remain separate checks. The normal installation remains build 20 until the user saves the open scene and closes C4D. All **262 Python regressions** pass in [the current log](../test-results/performance-python-29.log). [Phone attempt 39](../test-results/c4d-phone-39/summary.json) records 47 passes and only the real ARKit check deferred. The helper is Blender 3.0.28’s exact latest signed artifact; native/helper/broker bytes remain unchanged from build 20. The latest iOS checkout’s stream/driver sources match the fixed receiver after applying the bundled companion patch. See [the compatibility audit](../test-results/qualification-evidence/current-ios-stream-compatibility-28.json), [parity matrix](ios-stream-parity.md), [AR correction](ios-stream-ar-overlap.md) and [performance report](ios-stream-performance.md).

**Retained 1.0.1 functional qualification:** C4D has a self-contained package with physical-phone acceptance on Cinema 4D 2026.4 and the selected iPhone 13. All 19 checks passed in three consecutive fresh installations using the final ZIP's bundled tools from the ordinary isolated `plugins/Omniscient` directory, without a package/native search-path override. Final-archive full-suite acceptance is **3/3**, with no cleanup errors. All nine earlier startup/development failures remain retained below; they belong to the earlier host builds, artifacts or checks and were not erased.

C4D has reached physical acceptance for its native color stream and the extended phone workflow. Blender-private has broader historical startup evidence: its [validation record](../../omniscient-blender-private/docs/observability-validation.md) documents an earlier 20/20 physical iPhone 13 startup trial and three confirmations of that earlier final artifact. Those results belong to the documented Blender artifacts; they do not certify this C4D package or the current Blender 3.0.28 ZIP. The current C4D helper is byte-identical to the 3.0.28 ZIP; the earlier independently rebuilt C4D helper only shared its declared source revision.

Historical 1.0.1 [sustained performance measurements](ios-stream-performance-1.0.1.md) do **not** qualify stable 30 fps across these workflows: explicit 30 fps recording averages 27.70 fps with a 150 ms presentation gap, and the usual 60 fps policy has a 233 ms recording freeze. Functional acceptance and performance qualification are separate results.

## Current deliverable and source identities

Build 29 archive SHA-256 is `c6cbce74b4076fda80747d0db93cd6b0877708cff03c5dc8d48e8e068c771cb5`. [Its package metadata](../output/performance-release-29/Omniscient_c4d_v1.0.2-macos-arm64-stream.json) covers all 49 installed files and the native source digest. Version 1.0.2 remains unpublished. Build 29 changes only `lib/stream/c4d_actions.py` and the bundled performance guide from build 28; the test tools otherwise remain byte-identical. Build 28 retains its functional pass and failed motion run in [its aggregate](../test-results/c4d-functional-acceptance-28.json). Build 20 remains the normal installation; earlier exact-archive results remain below.

| Component | Current identity |
| --- | --- |
| Helper | Exact Blender 3.0.28 signed macOS arm64 artifact `46b70a92…`; helper version 0.1.0; clean source and verified remote HEAD `0dff3d6…`; SDK 15.5/minimum macOS 11.0 |
| Native bridge | C4D SDK 2026 / Xcode 16.4, arm64 ABI 1; filtered color capture; artifact `dafdc959…`; depth unsupported |
| Broker | Installed embedded broker `d659d6e7…`, running inside C4D's Python process |
| Current diagnostics receiver | Omniscient 3.1.16 (247), Diagnostics bundle; bounded known-trajectory/real-tracker driver 05, executable `d35f063a…`; [build evidence](../output/ios-receiver-parity-05/ios-build.json) |
| Earlier performance receiver | Historical executable `d1211ecd…`; [build evidence](../output/ios-receiver-current/ios-build.json); retained reports identify their original receiver |
| Production iOS coordinator | Unchanged fingerprint `63886fd5…`; additional harness commands/observations are test-only |
| Physical phone and host | Selected `iPhone 13`, iPhone 13 Pro/iOS 18.7.8; Apple M4 Max/macOS 27.0; ordinary Cinema 4D 2026.4 |

Every attempt verifies the executable hash before installation and retains the exact ZIP. Device identifiers and signing/profile material remain out of reports. Shared-helper packaging verifies Blender's release/version/component hashes and its declared helper source reference; these checks establish release byte identity, not a reproducible binary source attestation.

## Retained 1.0.1 deliverable and source identities

[Omniscient_c4d_v1.0.1-macos-arm64-stream.zip](../output/Omniscient_c4d_v1.0.1-macos-arm64-stream.zip) is the retained unpublished 1.0.1 candidate. Its SHA-256 is `e50f05486ffa53d5db9de80073d7b1216ac38b2a4e5afd8f81021408ae02ed2a`. [Package metadata](../output/Omniscient_c4d_v1.0.1-macos-arm64-stream.json) contains every installed file hash and the final executable fingerprints. Version 1.0.1 is retained from the C4D feature branch; this work does not publish a release.

| Component | Identity and scope |
| --- | --- |
| C4D sources | `feat/c4d-ios-stream-integration`, base `ecdfd4f810b22f786c02500e632b1aaaf1abb648`, with the local changes covered by package file hashes |
| Helper | Clean pinned `0dff3d6e9f8fa0265cc189db2905a759550cf965`; locked Cargo dependencies; Xcode 26.6 / macOS SDK 26.5; deployment target 13.0 |
| Native bridge | Fresh C4D SDK 2026 build with Xcode 16.4; arm64, ABI 1; color capture; depth unsupported |
| iOS sources | Base `3516ce1c4124b1b424d3650f348e80908f997a2e` plus the included C4D companion patch; exact receiver source hashes in [build evidence](../output/ios-receiver-current/ios-build.json) |
| Receiver app | Omniscient 3.1.16 (247), `Omniscient Diagnostics` / `Debug Diagnostics`, dedicated `com.stellaxis.omniscient.ios.debug` bundle |
| Physical phone | Exact selected name `iPhone 13`; iPhone 13 Pro, iOS 18.7.8 |
| Host | Apple M4 Max; macOS 27.0 (26A5378n); installed C4D 2026.4, build `061d550da2a6ef25bb74a413bc9704007d50fd18`; runtime API 2026400 |

The receiver executable SHA-256 is `d1211ecded405bf71baa6075f4f7697c64808607f8b2f6adefe845df381aaf60`. Every qualification attempt verifies that hash against its build evidence before installation. Device identifiers and signing/profile material remain out of the reports.

The ZIP contains one `Omniscient` folder with the plugin, helper, native bridge/resources, embedded standard-library signaling broker, manifest, license and acceptance tools. Helper/native/signaling discovery prefers installed artifacts. Executable architecture, system-only dependencies, relative native install name, signatures and required exports passed the build audit. Every archive file is manifest-covered; extracted acceptance tools match their current source bytes. The broker runs in the plugin's Python process without a system Python subprocess.

## Protocol work completed

- Joystick look rotates in place; touch orbit preserves the actual camera-to-pivot offset. Translation follows wire X=right, Y=forward, Z=up and no longer jumps toward an off-axis centroid on first movement. Adaptive movement and its multiplier now apply, and gesture settings survive command coalescing.
- `render_mode` now applies Solid/Rendered hardware viewport settings and reports the actual applied state. Viewport/camera transitions and fresh video after view/shading changes are physically checked.
- Stabilization configuration ordering and synthetic AR pose/scan mesh lifecycle commands now have physical acceptance over their production phone channels. This does not measure real sensor tracking or LiDAR quality.
- Controls-only configuration is acknowledged before local state commits, suspends native capture and ring writes, keeps controls live and preserves the ring for video resume. Rejected configuration stays retryable.
- Explicit `timeline_state_request` produces a fresh increasing sequence even when timeline state is unchanged. Capability negotiation uses protocol version 1 and a separate C4D plugin version without Blender's add-on version floor.
- Camera key metadata includes compact ranges, total counts, completeness flags and playback authority. Dense long takes retain exact ranges; fragmented payloads retain a bounded playhead window within the 8 KiB transport budget. External key moves refresh the cache.
- Finite range commands update document and preview ranges and clamp the playhead. Adaptive recording extends C4D's finite ranges ahead of the playhead and reports `end_infinite`; it is scoped to the affected document. Recording honors `autoplay: false`, and `release_live_camera` restores track animation.
- A physical seek exposed a C4D API call reporting success without changing document time. Seek now verifies the actual frame and falls back to `SetTime` when necessary. The regression test reproduces that false-success case; the phone run observes the requested frame in C4D and on iOS.
- Manual camera control at a stopped keyed frame now bypasses track animation until a timeline command releases the live pose. This prevents C4D redraws from overwriting the movement after recording. Seek/play/release and stream shutdown restore the original track flags on the original camera/document; recording playback retains its existing brief gesture override.
- The companion iOS change enables C4D's existing remote controls. Its diagnostic harness uses production pairing, WebRTC, renderer and command methods, with bounded test commands and read-only observations. It restores saved viewport/controls preferences after finishing.

## Retained build 20 validation results and normal installation

| Check | Result | Retained evidence |
| --- | --- | --- |
| Exact-archive extended phone acceptance | 41/41; exact single-image binding, pairing/video/recording, original track restoration and owned shutdown pass | [Attempt 30](../test-results/c4d-phone-30/summary.json) |
| Python regressions | 242/242; seven new native binding checks include real SDK-free Mach-O libraries, wrong global exports, mixed optional exports, symlinks and duplicate dyld images | [Log](../test-results/performance-python-17.log) |
| Archive audit | All 49 files covered; native/helper/broker artifacts byte-identical to build 19; shared helper remote HEAD and peer artifact checked | [Metadata](../output/performance-release-20/Omniscient_c4d_v1.0.2-macos-arm64-stream.json) |
| Normal installation | Repository search path disabled; old standalone bridge backed up outside plugins; exact qualified ZIP installed | [Installation](../test-results/c4d-qr-crash-01/installation.json) |
| Normal C4D restart | Read-only module map contains exactly one bridge from the new preferences installation, with the qualified native hash | [Module inventory](../test-results/c4d-qr-crash-01/normal-startup-modules.json) |
| Sustained performance | No new sustained run for this startup/binding fix; frame clock, native capture, helper and receiver production coordinator unchanged | [Retained report](ios-stream-performance.md) |

## Retained build 19 validation results

| Check | Result | Retained evidence |
| --- | --- | --- |
| Exact-archive extended phone acceptance | 40/40; original tracks restored; owned shutdown and cleanup pass | [Attempt 29](../test-results/c4d-phone-29/summary.json) |
| Python regressions | 235/235 in 47.180 seconds, including native filter and navigation invariants | [Log](../test-results/performance-python-16.log) |
| Packaged helper/broker | 9/9 acknowledgements; both stopped | [Summary](../test-results/c4d-helper-smoke-performance-19/summary.json) |
| Archive audit | All 49 files covered; arm64/system-only linkage/signatures/exports checked; shared helper byte identity enforced | [Metadata](../output/performance-release-19/Omniscient_c4d_v1.0.2-macos-arm64-stream.json) |
| Sustained practical performance | Final three-minute recording phase passes at 29.966 presented fps with zero freezes; complete benchmark retains a small motion image-rate failure. Previous ten-minute recording averages 29.931 fps with brief window-rate dips and zero freezes. | [Report](ios-stream-performance.md), [aggregate](../test-results/c4d-functional-acceptance-19.json) |

The native resampler's pixel-phase tests preserve integrated thin-line intensity where nearest-neighbor selection could discard a line. Its isolated 1600×900-to-1280×720 benchmark averages 3.111 ms in the current regression run. Actual phone visual improvement remains a nonblocking confirmation; this is not a claim of eliminating every encoder/display artifact.

Build 19 differs from build 18 only in acceptance-tool report assembly. The benchmark's tuple of required checks is normalized before combining optional parity checks, so failures still produce a complete report. A no-device regression verifies ordinary and extended early-failure paths. All production plugin/native/helper/broker/worker bytes remain unchanged; the previous 40-check physical pass and ten-minute recording observations remain separate evidence.

## Retained build 15 validation results

| Check | Result | Retained evidence |
| --- | --- | --- |
| Exact-archive phone acceptance | 3/3 fresh installs; all 19 checks, owned shutdown and track restoration pass | [23](../test-results/c4d-phone-23/summary.json), [24](../test-results/c4d-phone-24/summary.json), [25](../test-results/c4d-phone-25/summary.json) |
| C4D Python regressions | 221/221 passed in 45.786 seconds with local socket access | [Log](../test-results/performance-python-12.log) |
| Packaged helper/broker smoke | 9/9 passed; both stopped | [Summary](../test-results/c4d-helper-smoke-performance-15/summary.json) |
| Native/archive audit | arm64, system-only linkage, signatures/exports and all 49 installed file hashes checked | [Metadata](../output/performance-release-15/Omniscient_c4d_v1.0.2-macos-arm64-stream.json), [native build log](../output/performance-release-15/native-build.log) |
| Sustained 30 fps | Build 15's ordinary ten-minute attempt fails; strict qualification remains unqualified | [Performance report](ios-stream-performance.md) |

Archive SHA-256: `70cba4774ae136484c124b3c8e9a1bf4846c7e39c8084ade12126723a955418b`. The helper (`f0e77afe…`), broker (`d659d6e7…`) and signed receiver (`d1211ecd…`) remain byte-identical to the retained 1.0.1 validation. The native bridge changes to restrict viewport resolution/readback to the main thread while retaining its guarded cached producer; its current hash is `add38f4c…`. The synchronous redraw and later queued EventAdd changes are C4D Python only. Build 15 changes c4d_actions.py and runtime.py from build 14; native/helper/broker/tools are byte-identical. The video clock avoids redundant global updates while controls, scene edits and inserted keys still queue notifications. Package metadata covers the exact native source hash and local plugin changes; an unrelated later iOS checkout revision is not this receiver binary.

The earlier sandboxed Python attempt retains one embedded-broker bind failure. A direct probe returns `PermissionError(1, Operation not permitted)`; the identical source then passes all 218 tests with host socket access. See [the retained failed log](../test-results/performance-python-09.log). This is an environment failure rather than a passing test attempt.

The current runs execute the archive's own tools from the ordinary isolated plugins directory, with application plugins enabled and no package/native search-path override. Functional acceptance does not certify frame pacing. The historical 1.0.1 tables below retain their original archive identities and results.

## Retained 1.0.1 validation results

| Check | Result | Retained evidence |
| --- | --- | --- |
| C4D Python suite | 192/192 passed, 45.791 seconds | [Summary](../test-results/protocol-validation/summary.json), [log](../test-results/protocol-validation/python-suite.log) |
| Focused Swift QR/protocol tests | 30/30 passed: 13 QR and 17 coordinator tests, iOS 26.5 simulator | [Summary](../test-results/ios-protocol-current/summary.json), [result bundle](../test-results/ios-protocol-current/Protocol.xcresult) |
| Current signed receiver | Compiled; source stability and exact executable hash recorded | [Build evidence](../output/ios-receiver-current/ios-build.json), [redacted log](../output/ios-receiver-current/ios-build.log) |
| Helper/broker from final ZIP | Nine real IPC/broker checks passed; helper and broker stopped | [Summary](../test-results/helper-smoke-05/summary.json) |
| Archive/native build | Passed architecture, linkage, signatures, exports, manifest and extraction checks | [Metadata](../output/Omniscient_c4d_v1.0.1-macos-arm64-stream.json), [native build log](../output/native-build.log) |
| Python/shell syntax and Git whitespace | Passed in affected files and both repositories | Checks run after final source edits |
| C4D physical acceptance | 3/3 fresh installs; all 19 checks passed each time; no cleanup errors | [Qualification summary](../test-results/c4d-final-qualification.json), [13](../test-results/c4d-phone-13/summary.json), [14](../test-results/c4d-phone-14/summary.json), [15](../test-results/c4d-phone-15/summary.json) |

The helper smoke test exercises actual embedded-broker readiness and helper startup, controls-only start, pause, video configuration, resume, keyframe, status and stop acknowledgements. It supplies no native viewport or phone video evidence.

## Retained 1.0.1 physical attempts

Each attempt retains its exact `package.zip`, report and logs. The current runner rejects reuse of result directories. Earlier failures remain in the history; final-archive repeat statistics are scoped to the exact archive SHA above.

| Attempt | Configuration and outcome |
| --- | --- |
| [01](../test-results/c4d-phone-01/summary.json) | Ordinary C4D startup. Diagnostic app launched and local-network permission confirmed; Redshift rejected macOS at `GPUComputing_METAL.mm:1178`. |
| [02](../test-results/c4d-phone-02/summary.json) | Supported built-in-module path excluding application-folder plugins. Receiver/local-network succeeded; another bundled Redshift library rejected macOS at line 891. |
| [03](../test-results/c4d-phone-03/summary.json) | Run-scoped linked module view omitting Redshift. C4D rejected relocated built-in modules as illegal plugin identifiers. This unsupported option was removed from the runner. |
| [04](../test-results/c4d-phone-04/summary.json) | Earlier candidate and freshly rebuilt receiver, ordinary C4D 2026.1.2 startup. Receiver launched; same Redshift failure at line 1178. All 18 required checks `not_run`; owned cleanup passed. |
| [05](../test-results/c4d-phone-05/summary.json) | User-restored C4D 2026.4 starts, but the test worker's plugin search-root layout prevents Python loading. All 18 checks `not_run`; shutdown acknowledgement missing. Fixed the isolated install layout. |
| [06](../test-results/c4d-phone-06/summary.json) | Worker loads and starts the packaged native bridge. The observation deadline incorrectly treats synchronous helper startup as a stall. One check passes; runtime check fails; 17 `not_run`. Added a bounded command-specific startup grace period. |
| [07](../test-results/c4d-phone-07/summary.json) | Real phone video received, decoded and presented. The check uses an incorrect brightness threshold for normalized 0–1 luma. Three checks pass; video check fails; 15 `not_run`. Corrected the threshold. |
| [08](../test-results/c4d-phone-08/summary.json) | Eight checks pass, including native video, finite range and lens/camera controls. Actual C4D time stays at frame 0 after a seek to 20; seek fails and 10 checks are `not_run`. Fixed production seek verification and fallback. |
| [09](../test-results/c4d-phone-09/summary.json) | Rebuilt development archive `0e239c7c…`: all 19 checks pass, with no cleanup errors. |
| [10](../test-results/c4d-phone-10/summary.json) | Earlier archive `e229efa3…`, executed exclusively with its bundled tools: all 19 checks pass, with no cleanup errors. Native capture attempts remain steady during controls-only; helper, broker and capture writer all stop. |
| [11](../test-results/c4d-phone-11/summary.json) | Repeat of archive `e229efa3…`: 14 checks pass, controls-only camera movement fails, four checks `not_run`; cleanup passes. Recorded camera tracks can overwrite manual movement while stopped. This earlier archive's full-suite outcome was 1/2, not 2/2. |
| [12](../test-results/c4d-phone-12/summary.json) | Rebuilt development archive `6d9276a6…`: all 19 checks pass with the camera-ownership fix, movement-command acknowledgement, a two-second persisted movement check and original track restoration on shutdown. |
| [13](../test-results/c4d-phone-13/summary.json) | Final archive `e50f0548…`, executed exclusively with its bundled tools from the ordinary isolated plugins directory: all 19 checks pass, with no cleanup errors and no package/native module-path override. |
| [14](../test-results/c4d-phone-14/summary.json) | Second fresh installation of the exact final archive: all 19 checks pass; owned cleanup and original camera track restoration pass. |
| [15](../test-results/c4d-phone-15/summary.json) | Third fresh installation of the exact final archive: all 19 checks pass; owned cleanup and original camera track restoration pass. |

The final archive's three runs retain its exact ZIP bytes and the same current receiver executable. Their first accepted video observations show 142/141/138, 143/142/138 and 146/144/141 received/decoded/presented frames respectively through the production `rtc_metal` renderer. Each later resume/reconnect check also requires fresh counters. These three confirmations are a small acceptance sample, not a long-session or fleet reliability estimate. Across the complete development history, 15 attempts are retained: six full passes and nine failures.

Installed C4D files and normal preferences were not modified. The dedicated diagnostic iOS app remains installed. Existing signing assets were used without changing accounts, certificates, profiles or keychain settings; the workflow followed the [iOS signing guard](/Users/raphael/.codex/skills/ios-signing-guard/SKILL.md).

## Repeat the acceptance checks

Use the [bundled acceptance guide](../scripts/acceptance/README.md) and tools inside `Omniscient/acceptance` after extracting the ZIP. Rebuild the receiver whenever its sources change, then run the exact archive with its build evidence and a fresh output directory. Qualification uses ordinary C4D 2026.4 startup with application plugins enabled. The package installs in isolated preferences under `plugins/Omniscient`; only the diagnostic worker gets an extra module search root.

The original 19 checks cover installed component discovery, phone pairing, fresh received/decoded/presented native color, protocol capabilities, finite ranges, lens/camera control, timeline seek/snapshot, recording without autoplay, adaptive recording, controls-only suspension with live controls, fresh video after resume, viewport pause/resume, reconnect and owned shutdown. `--extended-parity` adds 21 checks for all-axis/touch/adaptive navigation, viewport and hardware shading modes, stabilization ordering, synthetic AR poses and scan mesh lifecycle. Every video check requires new counters and nonblack native output. Recording waits for the movement command to be consumed and for the actual pose to change while keys are created. Controls-only holds native attempts, cache publication and ring writes steady for four seconds without recovery, then requires movement on the stopped keyed camera to persist for two seconds. Shutdown observes the helper, embedded broker and capture writer stopped and the original camera track flags restored. Retain every fresh-start failure; one full current pass is functional acceptance, not a fleet startup reliability estimate.

Real depth, progressive render-engine appearance, camera QR recognition, real AR sensor/scan quality, app backgrounding, Wi-Fi interruption, indefinite or thermal soak, final phone display quality, Windows/Intel packages and other C4D API families remain outside the current candidate's validated scope. Synthetic AR/scan commands, hardware shading changes and extended navigation now pass the 40-check suite. Physical acceptance qualifies the covered stream workflow rather than every Blender add-on feature.
