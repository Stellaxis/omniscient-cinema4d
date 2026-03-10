# Omniscient Cinema 4D &middot; [![GitHub license](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](LICENSE)

A plugin to easily import tracking data and LiDAR scans recorded with the [Omniscient iOS app](https://omniscient-app.com/), into Cinema 4D.

## Installation

To install the Omniscient Cinema 4D plugin, follow these steps:

1. Download the latest release from the [releases page](https://github.com/Stellaxis/omniscient-cinema4D/releases).
2. Extract the downloaded .zip file.
3. Move the extracted folder to your Cinema 4D plugins directory.
4. Restart Cinema 4D to load the new plugin.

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

The plugin now includes an Omniscient iOS remote streaming control path through `omniscient-helper`.

1. In Cinema 4D, run `Extensions > Omniscient Stream`.
2. A pairing URL and QR SVG path will be shown. The QR SVG is also opened automatically by default.
3. In Omniscient iOS (Blender remote flow), scan the QR.
4. Use `Extensions > Omniscient Stream Pause/Resume` to pause or resume the helper session.
5. Run `Extensions > Omniscient Stream` again to stop the stream.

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
- `OMNISCIENT_C4D_NATIVE_BRIDGE_LIB`: explicit path to native boundary library (dylib/so/dll/xlib/xdl64/xso64). For SDK builds this is typically `Omniscient/native/omniscient_c4d_bridge.xlib`. When set, only this path is tried.
- `OMNISCIENT_C4D_NATIVE_REQUIRED_C4D_VERSION`: strict host guard for ctypes loading when using `.xlib/.xdl64/.xso64`. Native refuses to load those module types unless this is set and matches `c4d.GetC4DVersion()`.
- `OMNISCIENT_C4D_NATIVE_STRICT_READY`: `0` by default. Set `1` to hard-stop native capture when `OmniscientNative_IsReady()` reports not-ready.
- `OMNISCIENT_C4D_NATIVE_AUTO_ENABLE_ON_BLACK`: `0` by default (experimental). After sustained black frames, auto-attempt native capture if native mode was not explicitly configured.
- `OMNISCIENT_C4D_NATIVE_AUTO_ENABLE_BLACK_STREAK`: black-frame streak threshold for auto-enabling native capture (default `8`).
- `OMNISCIENT_C4D_NATIVE_BLACK_RETRY_REDRAW`: `0` by default. Set `1` to enable redraw-and-retry when native capture reports a black frame.
- `OMNISCIENT_C4D_NATIVE_BLACK_RETRY_COOLDOWN`: cooldown in seconds between native black-frame redraw retries (default `1.5`).
- `OMNISCIENT_C4D_NATIVE_BLACK_SKIP_RENDERDOC`: `1` by default. When native returns black frames, skip RenderDocument fallback unless you explicitly disable this.
- `OMNISCIENT_C4D_NATIVE_SCENEHOOK_DRAW_CAPTURE`: ignored for stability.
- `OMNISCIENT_C4D_NATIVE_SCENEHOOK_EXEC_CAPTURE`: `0` by default (stability mode). Set `1` to enable execute-time scene-hook cache refresh (higher risk of viewport re-entrancy on some C4D builds).
- `OMNISCIENT_C4D_NATIVE_CACHE_REQUIRE_DRAW_SERIAL`: ignored unless scene-hook execute cache refresh is enabled.
- `OMNISCIENT_C4D_SCREEN_CAPTURE_FALLBACK`: experimental. Requires both `OMNISCIENT_C4D_SCREEN_CAPTURE_FALLBACK=1` and `OMNISCIENT_C4D_ENABLE_EXPERIMENTAL_SCREEN_CAPTURE=1` (macOS Screen Recording permission required).
- `OMNISCIENT_C4D_SCREEN_CAPTURE_TIMEOUT_MS`: timeout for each macOS screen-grab call (default `250` ms).
- `OMNISCIENT_C4D_ADAPTIVE_CAPTURE_RATE`: `1` by default. Auto-throttles capture when RenderDocument is slow.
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

Native capture activation checklist (recommended for validation/production):

1. Set native capture env vars in the Cinema 4D process environment:
   - `OMNISCIENT_C4D_NATIVE_CAPTURE=1`
   - `OMNISCIENT_C4D_NATIVE_BRIDGE_LIB=/absolute/path/to/Omniscient/native/omniscient_c4d_bridge.xlib`
   - `OMNISCIENT_C4D_NATIVE_REQUIRED_C4D_VERSION=2026000` (example; use your exact `c4d.GetC4DVersion()` value, no angle brackets)
2. Disable fallback while validating native path:
   - `OMNISCIENT_C4D_RENDERDOCUMENT_FALLBACK=0`
3. Keep OS screen capture disabled unless explicitly testing it:
   - `OMNISCIENT_C4D_SCREEN_CAPTURE_FALLBACK=0`
   - `OMNISCIENT_C4D_ENABLE_EXPERIMENTAL_SCREEN_CAPTURE=0`
4. Ensure Cinema 4D can load the bridge module as a plugin (`Preferences > Plugins > Search Paths`) if you want command-plugin visibility in the UI.

macOS shell launch note:

- Exports must exist in the same shell that starts Cinema 4D.
- On macOS, launching from Dock/Finder can miss your shell exports.
- Start C4D from Terminal after exporting vars, for example:

```bash
export OMNISCIENT_C4D_NATIVE_CAPTURE=1
export OMNISCIENT_C4D_NATIVE_BRIDGE_LIB="/absolute/path/to/Omniscient/native/omniscient_c4d_bridge.xlib"
export OMNISCIENT_C4D_NATIVE_REQUIRED_C4D_VERSION=2026000
export OMNISCIENT_C4D_RENDERDOCUMENT_FALLBACK=0
"/Applications/Maxon Cinema 4D 2026/Cinema 4D.app/Contents/MacOS/Cinema 4D"
```

## Compatibility

- **Tested Cinema 4D Versions**: R26.107, 2023.1.3, 2023.2, 2024.0.2
- **Supported Omniscient iOS Version**: 1.14.0 or higher

## Packaging the plugin

To package the plugin into a zip file, use the package.py script provided in the repository. Unzip the output zip. Rename the unzipped folder to "Omniscient". Zip the "Omniscient" folder and rename the resulting zip file to match the name of the initial zip file generated by package.py.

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
