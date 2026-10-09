# Validate and package the Cinema 4D iOS stream

This ExecPlan is a living document. Keep Progress, Surprises & Discoveries, Decision Log, and Outcomes & Retrospective current. Its format follows the companion iOS repository's `.agent/PLANS.md` because this work also extends the diagnostic iOS receiver.

## Purpose / Big Picture

Install one Cinema 4D plugin package, pair the current Omniscient iOS app, control a disposable camera and timeline, and receive live viewport video without a sibling helper checkout or shell configuration. A repeatable acceptance runner must install the exact package into an isolated Cinema 4D preferences directory, exercise the production pairing and receiver, and retain both successful and failed checks. A passing Python test or simulated receiver must never stand in for a physical-phone result.

## Progress

- [x] (2026-10-07) Inspect the C4D feature branch, current helper commit `0dff3d6`, current iOS source, installed C4D 2026.1, and existing Blender receiver driver.
- [x] (2026-10-07) User selected the reachable device named `iPhone 13` (iPhone 13 Pro, iOS 18.7.8); existing host signing identities are visible.
- [x] (2026-10-07) Close controls-only, fresh sequenced snapshots, compatibility, compact camera key metadata, finite/adaptive ranges, recording autoplay, verified document seek and live camera authority gaps. All 192 C4D Python tests and 30 focused Swift tests pass; the native bridge and signed diagnostic receiver compile.
- [x] (2026-10-07) Package the current helper and fresh native bridge with provenance, installed-path discovery, embedded signaling, artifact checks and the complete manifest-covered acceptance tools.
- [x] (2026-10-07) Add isolated C4D and physical-phone acceptance runners with observed camera/timeline state, fresh receive/decode/presentation counts, startup deadlines, exact-phone selection and owned-process cleanup.
- [x] (2026-10-07) Run the final ZIP's extracted helper/broker smoke tools: all nine actual IPC/broker checks pass and both owned services stop. Preserve current Swift results outside Xcode's pruned cache.
- [x] (2026-10-07) Complete physical C4D scene/video/control acceptance after the user restored C4D with version 2026.4. Final-archive run 13 passes all 19 checks from the ordinary isolated plugins folder without native/helper module search overrides, including persistent keyed-camera movement and original track restoration. All nine startup/development failures remain retained.
- [x] (2026-10-07) Confirm repeatability with three fresh ordinary installations of the exact final archive and its bundled tools. Runs 13, 14 and 15 each pass all 19 checks with no cleanup errors; retain the 3/3 qualification summary and all 15 development attempts.

## Surprises & Discoveries

The original integration plan still says C4D has no stream runtime, although camera, recording, video and scans are implemented. The current suite has 170 passing tests and one stale startup fake missing `ready_timeout_s()`. Helper socket retries leak failed sockets and make otherwise isolated tests slow. The iOS diagnostic receiver only accepts Blender QR URLs, and C4D is explicitly excluded from the integration target's remote-control flag. Current iOS consumes compact keyframe ranges and timeline snapshot sequence numbers and sends `controls_only` and `timeline_state_request`; the March C4D adapter lacks them. The first normal C4D launch took more than ten minutes and remained at its splash screen, so acceptance must have explicit startup deadlines and isolated preferences.

The first physical attempt (`test-results/c4d-phone-01`) installed and launched the current diagnostic app on iPhone 13 with local-network access confirmed. C4D 2026.1.2 then exited in Redshift Metal initialization with `Invalid MacOS version!` on macOS 27.0 build 26A5378n, before the test worker ran. The failure and its exact archive are retained. Use the supported `g_modulePath` configuration to exclude application-folder plugins only in the next isolated viewport acceptance process; do not alter the installed application.

A second physical attempt (`test-results/c4d-phone-02`) using built-in modules only also exits in Redshift initialization; this selects a newer bundled Redshift library but both reject macOS 27.0. The third attempt (`test-results/c4d-phone-03`) used a run-scoped linked module view to omit Redshift, but C4D rejects relocated built-in modules as illegal plugin identifiers and exits before the worker runs. This unsupported workaround was removed from the delivered runner. The installed C4D files remain untouched.

Final contract inspection also found ignored `set_range`/`end_infinite` and recording `autoplay` fields. C4D now implements finite document/preview ranges, a document-scoped adaptive range during recording, and recording without native autoplay. Three additional regression tests cover these outcomes. The diagnostic driver and 18-check phone runner exercise the new behavior through production iOS methods. The iOS base advanced to `3516ce1c4` through unrelated support work during this task; the companion patch and build evidence use that current base and preserve its unrelated edits.

The fourth attempt (`test-results/c4d-phone-04`) uses the then-current candidate and the latest signed receiver executable verified against its build evidence. It reproduces the ordinary-startup Redshift failure. That candidate's independent helper/broker smoke passes; it does not replace physical C4D evidence. Later device builds pruned the earlier Xcode result bundles, so the 30 focused Swift tests were rerun successfully with a retained result bundle under C4D's `test-results/ios-protocol-current`.

The user restored Cinema 4D with version 2026.4. Attempt 05 now reaches native initialization but reveals that the isolated worker search root must be the parent of a Python plugin folder. Attempt 06 loads the worker and native bridge, then exposes a premature five-second observation deadline during synchronous helper startup. Attempt 07 presents real native phone video but fails the harness's brightness check because luma is normalized to 0–1. These test issues were corrected with the proper install layout, a bounded command-specific startup grace period, and a normalized brightness threshold. Their failed reports and cleanup results remain retained.

Attempt 08 passes video and the first eight checks, then exposes a production seek bug: `SetDocumentTime` reports success while actual C4D time remains at frame 0. Verify `doc.GetTime()` before trusting success and fall back to `SetTime`; add a regression for the false-success case. Attempt 09 passes all 19 checks after that production fix. Rebuild the candidate with explicit native-attempt suspension and broker/capture shutdown assertions; attempt 10 passes all 19 checks with its own bundled tools, and all nine helper/broker smoke checks also pass.

Repeating the earlier candidate in attempt 11 exposes a second production failure: recorded track evaluation can overwrite a manual camera move while the timeline is stopped. Preserve the live animation override until a timeline command releases it; restore original flags on the original camera/document, including shutdown after a document switch. The runner must wait for its recording movement command to be consumed before issuing stop, require actual pose movement while keys are written, hold controls-only movement for two seconds, and observe restored track flags during owned shutdown. Three regressions cover idle/live authority, seek release and document-scoped shutdown. Attempt 12 passes all 19 stronger checks. Attempt 13 then passes from the ordinary isolated `prefs/plugins/Omniscient` install, without a search-root override for the package or native bridge; only the diagnostic worker needs an extra root.

Final-archive attempts 14 and 15 repeat the same ordinary install and current signed receiver with fresh result directories. Both pass all 19 checks and owned cleanup. The final archive has a 3/3 full-suite result; the complete preserved development history has 15 attempts, six full passes and nine failures. No prior failure was replaced by a passing result.

## Decision Log

On 2026-10-07, choose a macOS arm64/Cinema 4D 2026 package as the first verified artifact, matching the available hardware. Do not claim Windows, Intel Mac, Linux, or other C4D releases passed without running those environments. Embed the helper repository's standard-library Python signaling broker in C4D's bundled Python process; the Rust helper has no built-in broker. Use the protocol version for remote capabilities and a separate C4D plugin version: C4D must not impersonate Blender's 3.x add-on version. Keep true depth optional and explicitly unsupported by the native color bridge. Reuse the production iOS coordinator/renderer and extend its diagnostic driver; do not bypass negotiation or production ready flags. Preserve unrelated iOS support and metadata changes.

## Context and Orientation

The working repository is `/Users/raphael/Documents/GitHub/Omniscient/omniscient-cinema4d`. `Omniscient/Omniscient.pyp` registers the plugin and main-thread message integration. `Omniscient/lib/stream/runtime.py` owns pairing, helper and transport scheduling. `c4d_actions.py` applies camera/timeline changes through its main-thread queue. `session_manager.py` owns helper and shared-memory capture state. Shared memory is the local file carrying captured color frames to the separate Rust helper; WebRTC is the helper's video/control connection to the phone. `native/c4d_bridge` provides the C4D SDK viewport bridge.

The sibling `omniscient-helper` supplies the Rust sender and Python signaling broker. Signaling is the HTTP exchange that lets the phone and helper establish a WebRTC connection. The sibling `omniscient-ios` supplies `ARStreamCoordinator.swift`, `IntegrationTarget.swift`, and `tools/debug/BlenderReceiverRegressionHarness.swift`. The latter is available only in `Debug Diagnostics`/`OMNI_DIAGNOSTICS`, uses the real coordinator and video renderer, and exchanges bounded test commands and read-only observations with a run-scoped host endpoint. The selected phone is identified by exact name; device identifiers and signing assets must stay in memory and out of reports.

## Plan of Work

First add C4D protocol helpers for compact, bounded timeline keys and explicit protocol capabilities. Handle a fresh snapshot request even when the state is unchanged. Apply controls-only changes to the helper and local capture together, preserve the shared-memory ring across resume, and keep camera/timeline controls live. Add sequenced snapshots, recording playback authority and keyframe ranges while preserving old frame-array fields. Fix the stale startup test fake and failed-socket cleanup.

Next replace `package.py` with an import-safe CLI that stages plugin sources, a freshly built current helper, and the current native bridge into one top-level `Omniscient` folder. Require the selected platform and native SDK version, hash final executable bytes, verify local Mach-O dependencies/signatures, reject missing artifacts and forbidden files, and write a package manifest plus archive hash. Runtime discovery must prefer these bundled artifacts and embed the helper repository's HTTP broker in C4D's Python process.

Then implement a C4D test plugin/worker loaded only into a fresh isolated preferences directory. It must create a disposable scene, register/start the normal packaged runtime, process only run-token-authenticated bounded test commands on the main thread, and report the actually applied camera/timeline/config state. A host runner must control only its own C4D/phone processes, build and validate the dedicated diagnostic iOS app using existing signing, require fresh decode/presentation counters, and save per-check JSON/Markdown reports. Extend the diagnostic receiver to accept C4D and expose/send the common controls needed by those checks.

## Milestones

The protocol milestone is complete when regression tests show controls continue with video disabled, unchanged-state requests generate a fresh increasing sequence, dense/fragmented timeline key metadata fits the local datagram limit, and the current iOS decoder accepts C4D capabilities. Run the focused Python suite and the affected Swift QR/protocol tests using one build-for-testing followed by test-without-building.

The package milestone is complete when `python3 package.py --platform macos-arm64` creates an archive whose extracted runtime resolves every executable/native component inside its own install, launches its own signaling broker without system Python, and passes package/provenance audits. Build native code with `native/c4d_bridge/build_with_sdk.sh` and the helper from a pinned clean checkout with a stable Xcode SDK. Generated artifacts go under ignored `output/`.

The acceptance milestone is complete when the isolated installed archive connects to the exact selected phone through ordinary C4D pairing, presents fresh video, applies camera/lens/timeline/record commands correctly, pauses/resumes, exits controls-only with new video, disconnects/reconnects, and cleans up its owned processes. Save every executed attempt; a retry cannot replace a failed attempt. If the app license, phone permissions, or hardware startup prevents a scenario, report an environment failure and retain the exact evidence while completing all independent work.

## Concrete Steps

From the C4D repository, run the focused and existing Python tests with `PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s test -p 'test_*.py'`, then `git diff --check`. Build with `python3 package.py --platform macos-arm64` and audit with `python3 package.py --audit output/Omniscient_c4d_v1.0.1-macos-arm64-stream.zip`. Build the device receiver with `python3 scripts/acceptance/build_receiver.py --ios-repo ../omniscient-ios --output-dir output/ios-receiver`. Run `scripts/acceptance/run_phone_acceptance.py` with the exact archive, printed diagnostic app path, `--ios-build-evidence output/ios-receiver/ios-build.json`, `--device-name "iPhone 13"` and a fresh `--output-dir`; its bundled README contains the full invocation. Use the iOS shared `Omniscient` scheme for focused simulator tests and `Omniscient Diagnostics` with `Debug Diagnostics` for the signed physical receiver. Reuse a stable DerivedData directory sequentially; select a separate stable directory when another build owns the normal cache.

## Validation and Acceptance

Reports must state package SHA-256, C4D/runtime versions, helper source identity, native ABI/SDK version, iOS version/source and phone model/OS. Assertions must use newly observed state after each command, not merely confirm that a message was sent. Video checks require increasing received/decoded/presented counters on the physical phone; intentional video suspension must not trigger the no-video recovery watchdog. Long keyframe payloads must remain within 8 KiB and explicitly mark fragmented ranges incomplete when reduced. The self-contained install must work with helper/native/signaling overrides removed from its environment.

## Idempotence and Recovery

Each acceptance attempt owns its output/preferences directory, transport paths, session ID and unpredictable token. Never open or overwrite a user scene, modify normal C4D search paths, kill unrelated C4D/helper processes, repair keychains, or renew profiles. Use existing development signing and the separate diagnostic app bundle. Leave unrelated sibling repository changes intact. Timeout and failed cleanup must produce a nonzero result and preserve evidence.

## Artifacts and Notes

Initial C4D baseline: 171 tests run, 170 passed, one fixture error. Current C4D source starts at `ecdfd4f`; current Blender comparison package is 3.0.28. These are starting identities, not final validation evidence.

## Interfaces and Dependencies

Keep plugin Python code compatible with C4D's bundled Python and use the standard library. Native capture stays in the official C4D SDK build. Host runners use Python's subprocess, HTTP, JSON and archive libraries plus installed Xcode/devicectl. Device signing follows `/Users/raphael/.codex/skills/ios-signing-guard/SKILL.md`; no credentials or account lifecycle changes are needed.

## Outcomes & Retrospective

The protocol, self-contained package and physical acceptance milestones are complete. The final candidate is `output/Omniscient_c4d_v1.0.1-macos-arm64-stream.zip`, SHA-256 `e50f05486ffa53d5db9de80073d7b1216ac38b2a4e5afd8f81021408ae02ed2a`. Installed acceptance tools, source identities, file hashes, artifact audits, 192 Python regressions, 30 current Swift QR/protocol tests, signed receiver compilation and the actual helper/broker smoke are recorded in [the verification report](ios-stream-verification.md).

Physical C4D acceptance passes all 19 checks in three consecutive fresh ordinary installs on C4D 2026.4, macOS 27.0 build 26A5378n and the selected iPhone 13 Pro running iOS 18.7.8. All nine earlier failed attempts, their exact archives and cleanup results remain intact. The earlier candidate's repeat result was 1/2; the final archive is 3/3. These results qualify the tested native color/control scenarios; depth, other platforms and full Blender feature/reliability parity remain outside this acceptance scope.

Revision note (2026-10-07): Created the execution plan after source inspection and the user's phone selection, with explicit package and real-device acceptance outcomes.

Revision note (2026-10-07): Resumed on the user's restored C4D 2026.4 installation, retained four further development failures, fixed the worker/deadline/brightness checks and actual document seek, and recorded physical acceptance of the final package.
