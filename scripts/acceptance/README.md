# C4D physical-phone acceptance

This package contains the macOS arm64 helper, a C4D 2026 native color bridge and the signaling broker. Extract its `Omniscient` folder into C4D's plugins directory and restart C4D. Open **Extensions → Omniscient Stream**, start streaming and pair the phone using its QR. The normal plugin needs no helper checkout, system Python or shell configuration. The current native bridge supplies color; real depth remains unsupported.

Install exactly one `Omniscient` folder. Disable plugin search paths pointing at the source repository, build output or acceptance-result folders in C4D Preferences → Plugins. C4D scans those roots recursively and can load historical native bridges alongside the intended package. Move any older standalone `omniscient_c4d_bridge` folder outside all plugin search paths before restarting. The loader verifies every native export's actual image and refuses capture if multiple macOS bridge images are loaded; its status includes the loaded image paths. Back up existing installations outside the plugins directory.

The acceptance runner creates its own preferences and disposable scene, installing the package in that isolated preferences directory's ordinary `plugins/Omniscient` folder. Only the test worker gets an additional module search root; the package and native bridge must load from the normal plugin directory. It removes helper/native overrides, audits every packaged file, selects exactly the named phone and installs only `com.stellaxis.omniscient.ios.debug`. It exercises production signaling, WebRTC, renderer and control methods. It records actual C4D camera, lens, timeline and recording state plus phone receive/decode/presentation counters. It never edits normal C4D preferences or a user scene.

The packaged message plugin owns normal SDK input/capture events. The test worker verifies that handler is registered and the runtime/actions modules load from the installed package; its timer reads results and handles test commands without an extra action drain. The explicit shutdown command still completes queued restoration. Reports retain these event-path checks. Older attempts with a timer drain remain distinct evidence because that additional test activity can affect camera pacing.

C4D 1.0.2 defaults to and caps streaming at 30 fps. For sustained idle, movement and recording measurements on the exact archive, use the separate [bundled performance guide](../performance/README.md). Functional acceptance checks and sustained frame-pacing qualification have separate reports; rerun both whenever the package changes.

Each report identifies the exact ZIP, C4D build, signed receiver and phone. The source workspace retains earlier passing and failed runs; use a new result directory for every attempt. Functional acceptance covers the listed workflows on the tested host and phone. Other hardware, large scenes, physical hand-motion quality and LiDAR sensing need their own checks.

## Prepare the receiver once per iOS source change

Use an installed Xcode and the current `omniscient-ios` repository. Its `Omniscient Diagnostics` scheme and `Debug Diagnostics` configuration must include the C4D diagnostic changes. `ios-c4d-diagnostics.patch` is the companion patch against iOS commit `3516ce1c4124b1b424d3650f348e80908f997a2e`; apply only if those changes are absent. Run `git apply --check` before `git apply`. Do not apply it twice. No changes to certificates, accounts or profiles are required.

From this acceptance directory:

```sh
python3 build_receiver.py --ios-repo /absolute/path/omniscient-ios --output-dir /absolute/path/ios-receiver
```

The script prints the signed diagnostic app path and writes `ios-build.json` with the source identity. It uses existing signing, performs no provisioning updates and redacts signing details from logs. Connect/unlock the selected phone, enable its existing Developer Mode and allow local-network access when the diagnostic app first requests it.

## Run the exact archive

Use a fresh result directory every time; a retry must retain the previous failure.

```sh
python3 run_phone_acceptance.py \
  --package /absolute/path/Omniscient_c4d_v1.0.2-macos-arm64-stream.zip \
  --ios-app '/absolute/path/omniscient-ios/.build/xcode-derived/Build/Products/Debug Diagnostics-iphoneos/Omniscient.app' \
  --ios-build-evidence /absolute/path/ios-receiver/ios-build.json \
  --device-name 'iPhone 13' \
  --extended-parity \
  --output-dir /absolute/path/c4d-phone-attempt-01
```

Default C4D: `/Applications/Maxon Cinema 4D 2026/Cinema 4D.app/Contents/MacOS/Cinema 4D`. Override with `--c4d` for the same tested API family. Use `--host-ip` if the automatically chosen LAN route is unreachable from the phone. `--startup-timeout` defaults to 120 seconds. For a startup failure in an application-folder plugin, `--core-modules-only` sets the supported C4D `g_modulePath` to its built-in `corelibs` directory, while retaining this package's modules. This affects only the owned process and is recorded in the report. It does not certify those omitted plugins. The run takes a few minutes and returns zero only when the selected checks and owned shutdown pass.

If the phone must stay on the desk, add `--defer-physical-ar` to `--extended-parity`. This runs the other 47 checks, including known-trajectory AR plus joystick/playback/recording over the phone's real control transport. It records `arkit_tracking_overlap: deferred` and `passed_with_deferred_checks` when the selected scope succeeds. This result does not certify real ARKit tracking or physical movement. Repeat the full command without this flag when the rear camera can face a lit, textured area. The ordinary full suite still requires all 48 checks.

Read `summary.md` and `summary.json`; `not_run` or `deferred` means no acceptance evidence for that check. Each result folder retains the exact `package.zip`; `phone-observations.jsonl`, `c4d-state.json`, `worker-bootstrap.json`, `c4d.log`, `helper.log` and `device-driver.log` retain observations and failures. The report records the actual C4D application build. Phone IDs, profile material and test tokens stay out of reports. Device logs retain only diagnostic harness messages. Ordinary steps cannot overwrite an unacknowledged phone command. Cleanup cancels outstanding diagnostic input with one idempotent finish request, stops owned processes and removes temporary transport files.

The baseline 20 checks cover ordinary package discovery/pairing, exactly one loaded native image bound through the packaged module handle, native video receive/decode/presentation, protocol capabilities, finite/adaptive ranges, lens/FPS movement, seek/fresh snapshots, recording without autoplay, keyed recording, controls-only with persistent live movement, resumed video, pause/resume, reconnect and owned shutdown. Controls-only holds native capture attempts, cache publication and ring writes steady for four seconds. Shutdown also restores the camera's original track flags.

`--extended-parity` adds 28 checks, for 48 total: camera/editor view selection, fresh video after view switches, Solid/Rendered state and hardware preview settings, fresh video after shading switches, forward/vertical movement, yaw/pitch without position jumps, touch orbit/pan/dolly, adaptive movement and its multiplier, versioned stabilization, synthetic AR translation, and scan anchor/create/delta-update/remove/reset. It requires diagnostic phone driver version 3 from the companion patch. Commands go through the production phone coordinator and real helper camera/mesh channels. A bounded continuous trajectory exercises AR alone, AR plus joystick, joystick release, ordinary scene playback and recording; the suite checks applied AR sequences, camera pose, persistent heading, recorded keys and fresh phone frames. Recorded camera keys retain playback priority. A separate run starts Remote View's unchanged production ARKit tracker together with joystick input, checks advancing sensor timestamps and verifies both input sources reach C4D. The known trajectory and one-triangle meshes are synthetic; the real ARKit run proves tracking/transport overlap on the selected phone, while physical hand-motion quality and LiDAR scanning still need manual checks. The two AR sources never run together and both stop on cleanup. Exact native pre-encode RGBA snapshots are retained for visual review.

C4D's Rendered selection uses its enhanced hardware material viewport with textures, shadows, reflections and transparency. It does not capture Redshift's separate progressive RenderView, and its appearance need not match Blender's render engine. Adaptive navigation scales with the current pivot depth, projection and multiplier. Blender's surface-raycast Auto Depth is not implemented in C4D; qualify that behavior separately. Real depth, camera QR recognition, physical hand-motion/scan quality, backgrounding, interrupted Wi-Fi, indefinite thermal soak, Windows/Intel builds and other C4D API families remain outside this suite. Manual phone checks should also cover the thin axes while moving, the expected camera direction and recorded playback in a representative scene.

## Build and audit the archive from C4D source

```sh
python3 package.py --platform macos-arm64
python3 package.py --audit output/Omniscient_c4d_v1.0.2-macos-arm64-stream.zip
```

C4D packaging reuses the exact signed macOS arm64 helper from the current Blender release ZIP. The default source is the sibling `omniscient-blender-private` checkout's current `blender_manifest.toml` version and `output/extension_repository/add-on-omniscient-v<version>.zip`. Use `--blender-root` / `--shared-helper-package` for an equivalent location. Its component metadata must match the extracted bytes, its version must be current, and its release notes must declare the clean helper checkout's current commit. There is no automatic independent rebuild fallback. Default online packaging also verifies helper HEAD against its remote default HEAD. `--offline` skips that remote check; `--verify-helper-head` restores it. Update the helper checkout and Blender release artifact together before packaging a newer helper.

The manifest records the shared release/version, source-ref evidence and exact binary/ZIP hashes. Release notes declare source revision; component hashes establish shared binary identity, not a binary source attestation. Shared helper bytes are copied without re-signing. `--rebuild-helper` is an explicit development option that forfeits shared artifact identity; it uses pinned clean helper source, its lockfile and the installed Xcode 26.6 toolchain.

The native bridge uses current C4D source and `C4D_SDK_ROOT` with Xcode 16.4 by default. Final architectures, system dependencies, signatures, required exports and every packaged file hash are audited. Native resizing uses area coverage when shrinking and pixel-centred interpolation when enlarging, preserving thin lines that nearest-neighbor selection could omit. SDK graphics-thread and readback guards remain active. The archive has one top-level `Omniscient` folder and needs no source checkout at runtime. The test worker stays `.py` in `acceptance/`; only the isolated runner stages it as `.pyp`.

To check the real packaged helper and embedded broker independently of C4D startup, run `python3 helper_smoke.py --package /absolute/path/package.zip --output-dir /absolute/path/helper-smoke-01`. This tests actual start/configure/pause/resume/keyframe/status/stop acknowledgements and cleanup. Its JSON report explicitly excludes C4D video and phone acceptance.
