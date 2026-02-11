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

// Lifecycle diagnostics bitmask for OmniscientNative_GetLifecycleState.
#define OMNISCIENT_NATIVE_LIFECYCLE_INIT_SYS 0x01
#define OMNISCIENT_NATIVE_LIFECYCLE_PLUGIN_START 0x02
#define OMNISCIENT_NATIVE_LIFECYCLE_COMMAND_REGISTERED 0x04
#define OMNISCIENT_NATIVE_LIFECYCLE_READY_FLAG 0x08
#define OMNISCIENT_NATIVE_LIFECYCLE_MAINTHREAD_NODRAW 0x10
#define OMNISCIENT_NATIVE_LIFECYCLE_ACTIVE_DOCUMENT 0x20
#define OMNISCIENT_NATIVE_LIFECYCLE_ACTIVE_BASEDRAW 0x40

#ifdef __cplusplus
extern "C" {
#endif

OMNISCIENT_NATIVE_EXPORT int32_t OmniscientNative_GetAbiVersion(void);
OMNISCIENT_NATIVE_EXPORT int32_t OmniscientNative_GetApiVersion(void);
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

#ifdef __cplusplus
}
#endif
