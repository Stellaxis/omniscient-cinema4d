# Omniscient C4D Native Boundary

This folder contains the native Cinema 4D plugin boundary for viewport capture.

Implementation layout:

- `src/omniscient_c4d_bridge.cpp`: single source of truth for native capture.
- `omniscient_c4d_bridge/source/main.cpp`: SDK project-definition entrypoint that includes `../../src/omniscient_c4d_bridge.cpp`.
- `CMakeLists.txt` also builds `src/omniscient_c4d_bridge.cpp` directly.

Current scope:

- Provides a valid C4D plugin module entrypoint (`PluginStart`, `PluginEnd`, `PluginMessage`).
- Registers a lightweight command plugin (`Omniscient Native Boundary`) for visibility/debug.
- Exposes a stable C ABI for Python/native interop:
  - `OmniscientNative_GetAbiVersion`
  - `OmniscientNative_IsReady`
  - `OmniscientNative_CaptureViewportRGBA`

Readiness behavior:

- The bridge can be loaded either by Cinema 4D's plugin loader or directly via `ctypes.CDLL(...)`.
- `OmniscientNative_IsReady` is conservative and returns `1` only when an active document and base draw are resolvable.
- `OmniscientNative_CaptureViewportRGBA` returns explicit status codes (`NO_DOCUMENT`, `NO_BASEDRAW`, `NO_IMAGE_REF`, `BLACK_FRAME`, etc.) so Python can decide fallback policy.
- Installing the `.xlib` in a Cinema 4D plugin search path is still recommended so the `Omniscient Native Boundary` command appears in UI for verification.

`OmniscientNative_CaptureViewportRGBA` captures color frames from the active
Cinema 4D viewport via `BaseDraw::GetViewportImage(...)` and returns RGBA pixels
(top-down scanlines). Depth is not included yet.

## Build (Recommended SDK Flow)

1. Install the Cinema 4D C++ SDK locally (for example at `~/SDKs/Maxon/Cinema4D/current`).
2. Build with the helper script:

```bash
native/c4d_bridge/build_with_sdk.sh
```

Optional:

```bash
C4D_SDK_ROOT=/path/to/Cinema_4D_CPP_SDK_2026_1_0 native/c4d_bridge/build_with_sdk.sh
```

This uses the official SDK project-definition pipeline (`project/projectdefinition.txt`) with Xcode
and installs:

`OmniscientImporter/native/omniscient_c4d_bridge.xlib`

It also stages a full plugin folder with required resources:

`OmniscientImporter/native_plugin/omniscient_c4d_bridge`

For Cinema 4D plugin-path loading, use the staged folder (contains `.xlib` and `res`), not only the standalone `.xlib`.

3. Native capture is opt-in. Enable it explicitly:

```bash
export OMNISCIENT_C4D_NATIVE_CAPTURE=1
export OMNISCIENT_C4D_NATIVE_BRIDGE_LIB=/absolute/path/to/omniscient_c4d_bridge.xlib
export OMNISCIENT_C4D_NATIVE_REQUIRED_C4D_VERSION=2026000
export OMNISCIENT_C4D_RENDERDOCUMENT_FALLBACK=0
```

RenderDocument fallback policy is controlled by `OMNISCIENT_C4D_RENDERDOCUMENT_FALLBACK`.
