# Omniscient Cinema 4D &middot; [![GitHub license](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](LICENSE)

A plugin to easily import tracking data and LiDAR scans recorded with the [Omniscient iOS app](https://omniscient-app.com/), into Cinema 4D.

## Installation

To install the Omniscient Cinema 4D plugin, follow these steps:

1. Download the latest release from the [releases page](https://github.com/Stellaxis/omniscient-cinema4D/releases).
2. Extract the downloaded .zip file.
3. Move the extracted folder to your Cinema 4D plugins directory.
4. Restart Cinema 4D to load the new plugin.

Keep one installed `Omniscient` folder. Disable plugin search paths pointing at this source repository, build outputs or test-results directories; C4D scans them recursively. Back up older installations and standalone native bridges outside every plugin search path.

Verify that the plugin is loaded successfully by checking if the "Omniscient Importer" is present in the Extensions menu.

## Usage

To use the Omniscient Cinema 4D plugin, follow these steps:

1. Open the [Omniscient iOS app](https://omniscient-app.com/) and capture your shots.
2. From the iOS app, export your shots with at least the following options selected:

<table>
  <tr>
    <td><strong>Video</strong></td>
    <td>Source</td>
  </tr>
  <tr>
    <td><strong>Camera</strong></td>
    <td>.abc</td>
  </tr>
  <tr>
    <td><strong>Geometry</strong></td>
    <td>.obj</td>
  </tr>
  <tr>
    <td><strong>Third-party</strong></td>
    <td>C4D</td>
  </tr>
</table>

3. In Cinema 4D, you can either:
   - **Drag and Drop**: Simply drag and drop the `.omni` file into the scene.
   - **Menu Import**: Go to `Extensions > Omniscient Importer` and select the `.omni` file you exported.
4. The camera, mesh, and video will be automatically imported into your scene.

## Streaming (iOS Remote)

The macOS arm64 stream candidate bundles the exact latest helper shipped with Blender 3.0.28, the C4D 2026 native color bridge and an embedded signaling broker. The runtime uses installed artifacts without a sibling checkout or system Python. Download the [functional candidate ZIP](output/Omniscient_c4d_v1.0.2-macos-arm64-stream.zip); its [phone acceptance guide](scripts/acceptance/README.md) and [performance guide](scripts/performance/README.md) are included. Build 29 passes all 47 selected desk-phone checks on C4D 2026.4 and the selected iPhone 13 Pro/iOS 18.7.8, including continuous AR with joystick, scene playback and recording, one packaged native image and clean shutdown. Real ARKit positioning remains deferred at the user’s request. Video defaults to and caps at 30 fps. Complete document updates are retained for live motion in every timeline state, at up to ten Hz during video; the packaged SDK handler owns stream events and the test timer only observes results. [Ordinary benchmark 59](test-results/c4d-performance-59/summary.json) passes two-minute AR/joystick motion at 29.983 presented fps and completes ten-minute recording at 29.972 presented fps, with 18,066 keyed frames. All measured phases have zero decoder/presentation freezes and clean shutdown. The complete practical benchmark remains failed: one brief group of fresh-image windows reaches 26.135/s, below the unchanged 27/s floor. The package is accepted for functional progress with an explicit nonblocking pacing warning, following the user’s request; full performance qualification remains unqualified. Physical hand motion and complex-scene/thermal limits remain separate checks. The normal installation remains build 20 until the user saves the open scene and closes C4D. Camera navigation, lens, viewport/shading changes, timeline, recording, controls-only, stabilization and synthetic AR/scan commands are covered. Native capture filters resized pixels to preserve thin axes. See [the QR crash repair](docs/ios-stream-qr-crash.md), [parity matrix](docs/ios-stream-parity.md), [performance report](docs/ios-stream-performance.md) and [verification report](docs/ios-stream-verification.md) for evidence and differences from Blender.

1. Open `Extensions > Omniscient Stream` and start the stream in the panel.
2. Pair Omniscient iOS using the panel's C4D QR code.
3. Use the panel to pause, resume or stop the session; use the phone's controls-only toggle to suspend video while keeping controls live.

For repeatable device checks against the exact archive, see [the acceptance guide](scripts/acceptance/README.md). Each attempt uses isolated C4D preferences, a disposable scene, the production phone receiver and saved observations.

The [performance report](docs/ios-stream-performance.md) separates functional acceptance from sustained recording rates and retains earlier failures. Practical acceptance records brief jitter as a warning and fails visible or repeated pauses, stale images and actual stream errors. Use the [benchmark guide](scripts/performance/README.md) to repeat the exact archive's measurements; the earlier stricter profile remains available with `--acceptance-profile strict`.

Optional environment variables:

- `OMNISCIENT_HELPER_BIN`: path to helper executable or `scripts/launch.sh`.
- `OMNISCIENT_HELPER_DIR`: helper repo root (used for local signaling discovery).
- `OMNISCIENT_SIGNALING_URL`: explicit signaling URL (if not set, plugin attempts local signaling first).
- `OMNISCIENT_SESSION_ID`: fixed session ID (if not set, generated automatically).
- `OMNISCIENT_C4D_CONTROL_ONLY`: `0` by default (viewport streaming enabled). Set `1` for control-only mode.
- `OMNISCIENT_C4D_VIEWPORT_ENABLED`: force-enable/disable viewport channel (`1`/`0`).
- `OMNISCIENT_C4D_RENDER_PREVIEW`: `0` by default (stability-first). Set `1` to force preview render backend in viewport capture.
- `OMNISCIENT_C4D_PREVIEW_FALLBACK`: `1` by default. If preview render returns black frames, auto-fallback to non-preview capture.
- `OMNISCIENT_C4D_RENDERDOCUMENT_FALLBACK`: RenderDocument fallback policy. Default is `1` when native capture is disabled, `0` when native capture is enabled.
- `OMNISCIENT_C4D_RENDER_REDRAW_RETRY`: `0` by default. Set `1` to allow a redraw-and-retry pass for RenderDocument capture.
- `OMNISCIENT_C4D_RENDER_NODOCCLONE`: `0` by default. Set `1` only in known-safe contexts.
- `OMNISCIENT_C4D_BASEDRAW_INTROSPECTION`: `0` by default. Set `1` to enable BaseDraw-derived camera/depth metadata probes.
- `OMNISCIENT_C4D_NATIVE_CAPTURE`: `1` by default (auto-discovers via RTLD_NOLOAD). Set `0` to disable.
- `OMNISCIENT_C4D_NATIVE_BRIDGE_LIB`: explicit path to native boundary library (dylib/so/dll/xlib/xdl64/xso64). The package discovers `Omniscient/native_plugin/omniscient_c4d_bridge/omniscient_c4d_bridge.xlib` automatically. When set, only the explicit path is tried.
- `OMNISCIENT_C4D_NATIVE_REQUIRED_C4D_VERSION`: strict host guard for deliberate direct ctypes loading of an SDK module; must match `c4d.GetC4DVersion()`. The ordinary package binds the module already loaded by C4D and checks its 2026 API family automatically.
- `OMNISCIENT_C4D_NATIVE_STRICT_READY`: `0` by default. Set `1` to hard-stop native capture when `OmniscientNative_IsReady()` reports not-ready.
- `OMNISCIENT_C4D_NATIVE_AUTO_ENABLE_ON_BLACK`: `0` by default (experimental). After sustained black frames, auto-attempt native capture if native mode was not explicitly configured.
- `OMNISCIENT_C4D_NATIVE_AUTO_ENABLE_BLACK_STREAK`: black-frame streak threshold for auto-enabling native capture (default `8`).
- `OMNISCIENT_C4D_NATIVE_BLACK_RETRY_REDRAW`: `0` by default. Set `1` to enable redraw-and-retry when native capture reports a black frame.
- `OMNISCIENT_C4D_NATIVE_BLACK_RETRY_COOLDOWN`: cooldown in seconds between native black-frame redraw retries (default `1.5`).
- `OMNISCIENT_C4D_NATIVE_BLACK_SKIP_RENDERDOC`: `1` by default. When native returns black frames, skip RenderDocument fallback unless you explicitly disable this.
- `OMNISCIENT_C4D_POST_DRAW_PUBLISH`: `0` by default. Exact `1` enables the experimental one-shot publication after a completed synchronous video draw. See [gate, counters and validation](docs/c4d-fresh-frame.md).
- `OMNISCIENT_C4D_NATIVE_SCENEHOOK_DRAW_CAPTURE`: `0` by default. An experimental main-queue cache timer; keep disabled for the qualified path.
- `OMNISCIENT_C4D_NATIVE_SCENEHOOK_EXEC_CAPTURE`: `1` by default. Refreshes the cache before drawing, restricted to C4D's main thread; expression workers cannot read the framebuffer. Disabling it is an investigation override requiring image-freshness checks.
- `OMNISCIENT_C4D_NATIVE_CACHE_REQUIRE_DRAW_SERIAL`: ignored unless scene-hook execute cache refresh is enabled.
- `OMNISCIENT_C4D_SCREEN_CAPTURE_FALLBACK`: experimental. Requires both `OMNISCIENT_C4D_SCREEN_CAPTURE_FALLBACK=1` and `OMNISCIENT_C4D_ENABLE_EXPERIMENTAL_SCREEN_CAPTURE=1` (macOS Screen Recording permission required).
- `OMNISCIENT_C4D_SCREEN_CAPTURE_TIMEOUT_MS`: timeout for each macOS screen-grab call (default `250` ms).
- `OMNISCIENT_C4D_ADAPTIVE_CAPTURE_RATE`: `0` by default under the 30 fps production policy. Set `1` to investigate capture throttling when RenderDocument is slow.
- `OMNISCIENT_C4D_MIN_CAPTURE_INTERVAL`: minimum capture interval in seconds for adaptive mode (default `0.12`).
- `OMNISCIENT_C4D_MAX_SHORT_EDGE`: cap requested stream size by short edge (default `1280`, set `0` to disable).
- `OMNISCIENT_C4D_AUTO_DOWNSCALE`: `1` by default. Dynamically reduces capture size when capture cost exceeds budget.
- `OMNISCIENT_C4D_CAPTURE_BUDGET_MS`: per-frame capture budget before auto-downscale kicks in (default `220`).
- `OMNISCIENT_C4D_AUTO_DOWNSCALE_FACTOR`: multiplicative downscale step (default `0.7`).
- `OMNISCIENT_C4D_AUTO_DOWNSCALE_COOLDOWN`: cooldown between downscale steps in seconds (default `1.5`).
- `OMNISCIENT_C4D_AUTO_DOWNSCALE_MIN_SHORT_EDGE`: lower bound for auto-downscale short edge (default `180`).
- `OMNISCIENT_C4D_REUSE_LAST_GOOD_ON_BLACK`: `0` by default. Set `1` to reuse cached frames when capture returns black.
- `OMNISCIENT_C4D_REJECT_BLACK_FRAMES`: `0` by default. Set `1` to treat all-black frames as capture failures.
- `OMNISCIENT_C4D_BLACK_LUMA_THRESHOLD`: black-frame luma threshold for sampled detection (default `0.001`).
- `OMNISCIENT_C4D_BLACK_NONBLACK_RATIO_THRESHOLD`: black-frame sampled non-black ratio threshold (default `0.0`).
- `OMNISCIENT_C4D_NATIVE_STALE_REDRAW_STREAK`: consecutive identical native frames during active control before a forced refresh (default `4`, set `0` to disable).
- `OMNISCIENT_C4D_TIMELINE_POLL_INTERVAL`: timeline state poll cadence in seconds (default `0.25`).

Native boundary source:

- `native/c4d_bridge/` contains a C++ Cinema 4D plugin entrypoint and exported C ABI (`OmniscientNative_*`) for native color viewport capture integration.
- Native capture path uses `BaseDraw::GetViewportImage(...)` and avoids forced redraws/selector probing in the hot path.
- Build helper: `native/c4d_bridge/build_with_sdk.sh` (uses Cinema 4D SDK project-definition flow and installs the `.xlib` into `Omniscient/native/`).

Native capture activation checklist:

1. Install the complete stream ZIP's `Omniscient` folder once in C4D's ordinary plugins directory, then restart. Native capture and package discovery work without environment variables.
2. Disable repository/build/test plugin search paths and move older standalone bridges outside all plugin search roots.
3. Clear development `OMNISCIENT_C4D_NATIVE_BRIDGE_LIB` and direct-load overrides when testing the ordinary package. Native status must list exactly one image inside the installed `Omniscient/native_plugin` directory, bound from the loaded module handle.
4. Run the ZIP's bundled [acceptance checks](scripts/acceptance/README.md). RenderDocument and OS screen-capture fallbacks remain disabled on the ordinary native path.

The explicit native-path/host-version variables above are development overrides. Package a development build before installing it; adding the repository itself as a plugin search root can load historical bridge copies.

## Compatibility

- **Tested Cinema 4D Versions**: R26.107, 2023.1.3, 2023.2, 2024.0.2
- **Supported Omniscient iOS Version**: 1.14.0 or higher

## Packaging the plugin

Run `python3 package.py --platform macos-arm64` on Apple Silicon with the current helper source, current Blender release ZIP and a C4D 2026 SDK. The CLI verifies the clean helper source against remote HEAD, reuses Blender's exact signed helper bytes, builds the native bridge, audits architectures/dependencies/signatures and writes a manifest-covered archive under `output/`. Missing or stale shared artifacts fail the build; there is no silent independent helper rebuild. `--rebuild-helper` is an explicit development option that gives up shared binary identity. The ZIP contains exactly one `Omniscient` folder; extract it into the C4D plugins directory and restart. Run `python3 package.py --audit output/Omniscient_c4d_v1.0.2-macos-arm64-stream.zip` to check its contents. Other platforms/API families require their own build and acceptance evidence.

## Support

For support with the Omniscient Cinema 4D plugin, please contact us through our [website](https://omniscient-app.com/) or open an issue on the [GitHub repository](https://github.com/Stellaxis/omniscient-cinema4d/issues).

## Contributing

We welcome contributions to the Omniscient Cinema 4D plugin.

## Commit messages & Git hooks

This repository enforces Conventional Commits via a shared Git `commit-msg` hook. After cloning, run:

```
./scripts/setup-hooks.sh
```

This sets `core.hooksPath` to `.githooks` so Git will run the shared hook for all developers. Example messages:

- feat(auth): add OAuth2 login
- fix(ui)!: remove deprecated button
- chore: update dependencies

## License

The Omniscient Cinema 4D plugin is licensed under the [Apache-2.0 License](LICENSE).
