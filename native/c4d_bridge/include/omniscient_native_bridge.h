#pragma once

#include <stdint.h>

#if defined(_WIN32)
#define OMNISCIENT_NATIVE_EXPORT __declspec(dllexport)
#else
#define OMNISCIENT_NATIVE_EXPORT __attribute__((visibility("default")))
#endif

#define OMNISCIENT_NATIVE_ABI_VERSION 1

// Reserved for future options (e.g. depth capture).
#define OMNISCIENT_NATIVE_CAPTURE_FLAG_NONE 0u
#define OMNISCIENT_NATIVE_CAPTURE_FLAG_FINAL_BGRA 0x04u

// Return codes.
#define OMNISCIENT_NATIVE_CAPTURE_OK 0
#define OMNISCIENT_NATIVE_CAPTURE_FAILED -1
#define OMNISCIENT_NATIVE_CAPTURE_NO_DOCUMENT -2
#define OMNISCIENT_NATIVE_CAPTURE_NO_BASEDRAW -3
#define OMNISCIENT_NATIVE_CAPTURE_ALLOC_FAILED -4
#define OMNISCIENT_NATIVE_CAPTURE_INVALID_ARGS -22
#define OMNISCIENT_NATIVE_CAPTURE_NOT_IMPLEMENTED -38
#define OMNISCIENT_NATIVE_CAPTURE_NOT_READY -11
#define OMNISCIENT_NATIVE_CAPTURE_NO_IMAGE_REF -101
#define OMNISCIENT_NATIVE_CAPTURE_BLACK_FRAME -102
#define OMNISCIENT_NATIVE_CAPTURE_DRAW_REQUIRED -103

// Lifecycle diagnostics bitmask for OmniscientNative_GetLifecycleState.
#define OMNISCIENT_NATIVE_LIFECYCLE_INIT_SYS 0x01
#define OMNISCIENT_NATIVE_LIFECYCLE_PLUGIN_START 0x02
#define OMNISCIENT_NATIVE_LIFECYCLE_COMMAND_REGISTERED 0x04
#define OMNISCIENT_NATIVE_LIFECYCLE_READY_FLAG 0x08
#define OMNISCIENT_NATIVE_LIFECYCLE_MAINTHREAD_NODRAW 0x10
#define OMNISCIENT_NATIVE_LIFECYCLE_ACTIVE_DOCUMENT 0x20
#define OMNISCIENT_NATIVE_LIFECYCLE_ACTIVE_BASEDRAW 0x40

// Native perf counter ids for OmniscientNative_GetPerfCounter.
#define OMNISCIENT_NATIVE_PERF_CACHE_COPY_ATTEMPTS 0
#define OMNISCIENT_NATIVE_PERF_CACHE_COPY_HITS 1
#define OMNISCIENT_NATIVE_PERF_CACHE_COPY_MISSES 2
#define OMNISCIENT_NATIVE_PERF_CACHE_COPY_BYTES 3
#define OMNISCIENT_NATIVE_PERF_CACHE_COPY_NS_TOTAL 4
#define OMNISCIENT_NATIVE_PERF_CACHE_PRESENCE_CHECKS 5
#define OMNISCIENT_NATIVE_PERF_CACHE_PRESENCE_HITS 6
#define OMNISCIENT_NATIVE_PERF_CACHE_PUBLISH_UPDATES 7
#define OMNISCIENT_NATIVE_PERF_CACHE_PUBLISH_BYTES 8
#define OMNISCIENT_NATIVE_PERF_CACHE_MUTEX_LOCK_ACQUIRES 9
#define OMNISCIENT_NATIVE_PERF_CACHE_MUTEX_WAIT_NS_TOTAL 10
#define OMNISCIENT_NATIVE_PERF_CACHE_MUTEX_HOLD_NS_TOTAL 11
// Additive post-draw counters: 12 attempts, 13 hits, 14 read ns,
// 15 capture-minus-render ns, 16 verify equal, 17 mismatch, 18 Execute skips.
// 19 owned draws, 20 fallback after draw, 21 synchronous draw ns.
// 22 deferred refusals (including unarmed diagnostic probes).
// 50..71 additive read timers: prior/post/double count,get,conversion totals;
// completion/publish/render epochs; post/prior render-to-publish totals;
// prior/post/double last get,conversion; prior/post last render-to-publish.
// 32..47 skip counts in PostDrawSkip order; 100..164 age histogram (100 us).
#define OMNISCIENT_NATIVE_PERF_COUNTER_COUNT 23

#ifdef __cplusplus
extern "C" {
#endif

OMNISCIENT_NATIVE_EXPORT int32_t OmniscientNative_GetAbiVersion(void);
OMNISCIENT_NATIVE_EXPORT int32_t OmniscientNative_GetApiVersion(void);
OMNISCIENT_NATIVE_EXPORT int32_t OmniscientNative_SupportsFinalBgra(void);
OMNISCIENT_NATIVE_EXPORT int32_t OmniscientNative_GetLifecycleState(void);
OMNISCIENT_NATIVE_EXPORT int32_t OmniscientNative_IsReady(void);
OMNISCIENT_NATIVE_EXPORT int32_t OmniscientNative_CaptureViewportRGBA(
    int32_t width,
    int32_t height,
    int32_t stride_bytes,
    uint8_t* dst_rgba,
    int32_t dst_size_bytes,
    uint32_t flags
);
OMNISCIENT_NATIVE_EXPORT int32_t OmniscientNative_GetPerfCounter(
    int32_t counter_id,
    uint64_t* out_value
);
OMNISCIENT_NATIVE_EXPORT int32_t OmniscientNative_ResetPerfCounters(void);
OMNISCIENT_NATIVE_EXPORT int32_t OmniscientNative_SuspendCaptureForMs(int32_t duration_ms);
// Persistent scene-hook capture gate. The shared-memory ring remains open.
OMNISCIENT_NATIVE_EXPORT int32_t OmniscientNative_ResetCaptureCache(void);
/* Additive ABI: projection[18] = matrix, near, far; acquisition[4] = id, epoch ns, source, active document. */
OMNISCIENT_NATIVE_EXPORT int32_t OmniscientNative_CaptureViewportRGBAWithPresentation(
    int32_t width, int32_t height, int32_t stride_bytes, uint8_t* dst_rgba,
    int32_t dst_size_bytes, uint32_t flags, double* matrices, uint64_t* identity,
    double* projection, uint64_t* acquisition);

OMNISCIENT_NATIVE_EXPORT int32_t OmniscientNative_SetCaptureEnabled(int32_t enabled);
// One-shot, main-thread-only arm associated with the next global capture
// request on this thread and the completed draw/view/preparation generations.
OMNISCIENT_NATIVE_EXPORT int32_t OmniscientNative_ArmPostDrawPublish(void);
// enabled=1 owns the next capture-due draw; 0 cancels an unused handoff.
// DRAW_REQUIRED means retry after a runtime draw.
OMNISCIENT_NATIVE_EXPORT int32_t OmniscientNative_ArmCaptureDueDraw(int32_t enabled);

// Optional latency ABI: 32 column-major doubles (camera, view); five uint64s
// (document, BaseDraw, camera identity, render epoch ns, camera-mode flag).
// Captured view values are canonical FP32 promoted to double; camera is FP64.
OMNISCIENT_NATIVE_EXPORT int32_t OmniscientNative_SetPoseTelemetryEnabled(int32_t enabled);
OMNISCIENT_NATIVE_EXPORT int32_t OmniscientNative_SnapshotCameraPose(double* matrices, uint64_t* identity);
OMNISCIENT_NATIVE_EXPORT int32_t OmniscientNative_CaptureViewportRGBAWithPose(
    int32_t width, int32_t height, int32_t stride_bytes, uint8_t* dst_rgba,
    int32_t dst_size_bytes, uint32_t flags, double* matrices, uint64_t* identity);

// Optional per-call diagnostics: two uint64s, captureSource [0] and
// captureRenderEpochNs [1]. Source: 0 unknown, 1 fresh, 2 cached,
// 3 cached_then_fresh, 4 post_draw; epoch ns belongs to the returned pixels (0 if unproven).
// Only populated when pose/latency telemetry is enabled. Existing ABI is unchanged.
OMNISCIENT_NATIVE_EXPORT int32_t OmniscientNative_CaptureViewportRGBAWithDiagnostics(
    int32_t width, int32_t height, int32_t stride_bytes, uint8_t* dst_rgba,
    int32_t dst_size_bytes, uint32_t flags, double* matrices, uint64_t* identity,
    uint64_t* capture_diagnostics);

// Offscreen BaseDraw capture — renders at arbitrary resolution without
// affecting the user's visible viewport.  Experimental.
// out_diag_flags (optional): bitmask of diagnostic info about the capture path.
OMNISCIENT_NATIVE_EXPORT int32_t OmniscientNative_CaptureOffscreenRGBA(
    int32_t width,
    int32_t height,
    int32_t stride_bytes,
    uint8_t* dst_rgba,
    int32_t dst_size_bytes,
    uint32_t flags,
    int32_t* out_diag_flags
);

// Diagnostic flag bits returned by OmniscientNative_CaptureOffscreenRGBA.
#define OMNISCIENT_NATIVE_OFFSCREEN_DIAG_USED_RENDER_BD  0x01
#define OMNISCIENT_NATIVE_OFFSCREEN_DIAG_USED_ALLOC_BD   0x02
#define OMNISCIENT_NATIVE_OFFSCREEN_DIAG_IS_OPENGL       0x04
#define OMNISCIENT_NATIVE_OFFSCREEN_DIAG_DRAWVIEWS_OK    0x08
#define OMNISCIENT_NATIVE_OFFSCREEN_DIAG_IMAGE_EXTRACTED 0x10
#define OMNISCIENT_NATIVE_OFFSCREEN_DIAG_HAS_COLOR       0x20

#ifdef __cplusplus
}
#endif
