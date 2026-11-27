#include "c4d.h"
#include "c4d_plugin.h"
#include "c4d_resource.h"
#include "maxon/gfx_image.h"
#include "maxon/gfx_image_colorprofile.h"
#include "maxon/gfx_image_pixelformats.h"

#include "../../include/omniscient_native_bridge.h"
#include "../../include/rgba_resampling.h"
#include "../../include/post_draw_gate.h"
#include <array>

#include <algorithm>
#include <atomic>
#include <cctype>
#include <chrono>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <cmath>
#include <limits>
#include <mutex>
#include <unordered_map>
#include <vector>

#ifdef __APPLE__
#include <Accelerate/Accelerate.h>
#include <dispatch/dispatch.h>
#endif


namespace
{
using namespace cinema;

#ifdef __APPLE__
dispatch_source_t g_captureDispatchTimer = nullptr;
#endif

constexpr Int32 OMNISCIENT_NATIVE_BOUNDARY_PLUGIN_ID = 1063036;
constexpr Int32 OMNISCIENT_NATIVE_BOUNDARY_SCENEHOOK_ID = 1063037;
constexpr UInt32 OMNISCIENT_NATIVE_CAPTURE_FLAG_RENDER_WITHOUT_POST = (1u << 0);
constexpr UInt32 OMNISCIENT_NATIVE_CAPTURE_FLAG_ACTIVE_BASEDRAW_ONLY = (1u << 1);
constexpr UInt32 OMNISCIENT_NATIVE_CAPTURE_FLAG_FINAL_BGRA_BIT = (1u << 2);
// Native capture must only run when loaded by the C4D plugin lifecycle.
// ctypes/dlopen-only loads keep this false and return NOT_READY safely.
std::atomic<bool> g_isReady{false};
std::atomic<bool> g_initSysCalled{false};
std::atomic<bool> g_pluginStartCalled{false};
std::atomic<bool> g_commandRegistered{false};
std::atomic<bool> g_sceneHookRegistered{false};
std::atomic<bool> g_scenehookDrawSyncEnabled{true};
std::atomic<bool> g_scenehookDrawCaptureEnabled{false};
std::atomic<bool> g_scenehookExecuteCaptureEnabled{false};
std::atomic<bool> g_allowDrawThreadFreshCapture{false};
std::atomic<bool> g_scenehookCacheRequireDrawSerial{false};
std::atomic<bool> g_loggedMissingDocument{false};
std::atomic<bool> g_loggedMissingBaseDraw{false};
std::atomic<bool> g_loggedLifecycleNotReady{false};
std::atomic<uint64_t> g_scenehookDrawSerial{0};
std::atomic<Int32> g_scenehookCacheMaxReuses{8};
std::atomic<uint32_t> g_scenehookCacheReuseCount{0};
std::atomic<bool> g_scenehookCaptureInProgress{false};
std::atomic<bool> g_preferCachedCaptureOnMainThread{true};
std::atomic<Int32> g_scenehookCaptureIntervalMs{67};
std::atomic<Int32> g_scenehookCaptureIdleMs{1000};
std::atomic<uint64_t> g_captureSuspendedUntilTickMs{0};
std::atomic<bool> g_captureEnabled{false};
std::atomic<uint64_t> g_scenehookLastCacheAttemptTickMs{0};
std::atomic<uint64_t> g_lastDrawCallTickMs{0};
std::atomic<Int32> g_directCapturePostDrawGuardMs{20};
std::atomic<Int32> g_drawThreadFreshCaptureIntervalMs{50};
std::atomic<uint64_t> g_lastDrawThreadFreshCaptureTickMs{0};
std::atomic<Int32> g_captureRequestWidth{0};
std::atomic<Int32> g_captureRequestHeight{0};
std::atomic<UInt32> g_captureRequestFlags{0u};
std::atomic<uint64_t> g_captureRequestTickMs{0};
std::atomic<uint64_t> g_captureRequestSerial{0};
std::atomic<uint64_t> g_drawCapturedRequestSerial{0};
std::mutex g_captureCacheMutex;
std::vector<uint8_t> g_captureCacheRgba;
Int32 g_captureCacheWidth = 0;
Int32 g_captureCacheHeight = 0;
UInt32 g_captureCacheFlags = 0;
uint64_t g_captureCacheDrawSerial = 0;

// Opt-in provenance travels with pixels, including cache hits. Never query a
// newer live camera on the publication worker to label an older framebuffer.
struct CapturePose
{
	double matrices[32] = {};
	double projection[18] = {};
	uint64_t acquisitionId = 0;
	uint64_t acquisitionEpochNs = 0;
	uint64_t identity[5] = {};
};
std::atomic<bool> g_poseTelemetryEnabled{false};
std::atomic<uint64_t> g_acquisitionId{0};
std::mutex g_poseMutex;
std::unordered_map<const BaseDraw*, CapturePose> g_drawPoses;
CapturePose g_captureCachePose;
thread_local CapturePose g_copiedPose;
thread_local uint64_t g_captureSource = 0;

// All new work is entered only when the exact opt-in flag is 1. The arm is
// thread-local and names one global request, draw, preparation and view.
std::atomic<bool> g_postDrawEnabled{false}; // either validated experiment
// -1 means OFF. Configuration is immutable after PluginStart.
double g_deferredReadMs = -1;
bool g_deferredDoubleRead = false;
thread_local uint64_t g_deferredArmGeneration = 0;
thread_local int g_readPoint = 0; // prior / post_draw / diagnostic second read
std::array<std::atomic<uint64_t>, 22> g_readPerf{};
std::atomic<uint64_t> g_executeSerial{0};
std::atomic<uint64_t> g_callbackGeneration{0};
std::atomic<uint64_t> g_callbackExited{0};
uint64_t g_lastPostDrawGeneration = 0; // admission mutex protected
struct CallbackExit
{
    ~CallbackExit() { g_callbackExited.fetch_add(1); }
};
std::mutex g_postDrawMutex;
omniscient::PostDrawGate g_lastPostDraw;
thread_local omniscient::PostDrawGate g_postDrawArm;
thread_local bool g_captureDueDrawOwned = false;
thread_local bool g_captureDueDrawInProgress = false;
std::atomic<uint64_t> g_cachePostDrawSerial{0};
std::atomic<bool> g_postDrawVerificationFailed{false};
std::array<std::atomic<uint64_t>, 11> g_postPerf{};
std::array<std::atomic<uint64_t>, static_cast<size_t>(omniscient::PostDrawSkip::count)> g_postSkips{};
// Source-4 capture-start minus render, 100 us bins; final bin is >= 6.4 ms.
std::array<std::atomic<uint64_t>, 65> g_postAgeHistogram{};

void CopyMatrix(const Matrix4d& matrix, double* dst)
{
	const auto columns = {matrix.v1, matrix.v2, matrix.v3, matrix.v4};
	for (const auto& column : columns)
	{
		*dst++ = column.x; *dst++ = column.y;
		*dst++ = column.z; *dst++ = column.w;
	}
}

CapturePose ReadCameraPose(BaseDocument* doc, BaseDraw* bd, bool rendered)
{
	CapturePose pose;
	if (doc == nullptr || bd == nullptr)
		return pose;
	BaseObject* camera = bd->HasCameraLink() ? bd->GetSceneCamera(doc) : bd->GetEditorCamera();
	if (camera == nullptr)
		return pose;
	const Matrix world = rendered ? bd->GetMg() : camera->GetMg();
	CopyMatrix(Matrix4d(world), pose.matrices);
	Matrix4d view = rendered ? bd->GetViewMatrix(DRAW_GET_VIEWMATRIX_INV_CAMERA) : Matrix4d(~world);
	if (!rendered)
	{
		// C4D's graphics view looks along -Z; its draw matrix reflects the
		// inverse camera's Z row. Keep the apply snapshot in that convention.
		view.v1.z = -view.v1.z; view.v2.z = -view.v2.z;
		view.v3.z = -view.v3.z; view.v4.z = -view.v4.z;
	}
	CopyMatrix(view, pose.matrices + 16);
	if (rendered)
	{
		CopyMatrix(bd->GetViewMatrix(DRAW_GET_VIEWMATRIX_PROJECTION), pose.projection);
		pose.projection[16] = bd->ZSensitiveNearClipping();
		pose.projection[17] = bd->ZSensitiveFarClipping();
	}
	if (rendered)
	{
		// SDK draw inversion can differ from the apply inversion by FP64
		// arithmetic order. Publish its canonical FP32 representation, which
		// the exact gate already supports; keep the camera world matrix FP64.
		for (Int32 i = 16; i < 32; ++i)
			pose.matrices[i] = static_cast<double>(static_cast<float>(pose.matrices[i]));
	}
	pose.identity[0] = reinterpret_cast<uintptr_t>(doc);
	pose.identity[1] = reinterpret_cast<uintptr_t>(bd);
	pose.identity[2] = reinterpret_cast<uintptr_t>(camera);
	pose.identity[3] = static_cast<uint64_t>(std::chrono::duration_cast<std::chrono::nanoseconds>(
		std::chrono::system_clock::now().time_since_epoch()).count());
	pose.identity[4] = bd->HasCameraLink() ? 1u : 0u;
	return pose;
}
// Separate native-resolution cache for the offscreen capture path.
// Populated by the GCD main-queue timer (safe main-thread context),
// so the offscreen capture can do aspect-ratio-correct center-crop.
std::mutex g_offscreenCacheMutex;
std::vector<uint8_t> g_offscreenCacheRgba;
Int32 g_offscreenCacheWidth = 0;
Int32 g_offscreenCacheHeight = 0;
std::atomic<uint64_t> g_perfCacheCopyAttempts{0};
std::atomic<uint64_t> g_perfCacheCopyHits{0};
std::atomic<uint64_t> g_perfCacheCopyMisses{0};
std::atomic<uint64_t> g_perfCacheCopyBytes{0};
std::atomic<uint64_t> g_perfCacheCopyNsTotal{0};
std::atomic<uint64_t> g_perfCachePresenceChecks{0};
std::atomic<uint64_t> g_perfCachePresenceHits{0};
std::atomic<uint64_t> g_perfCachePublishUpdates{0};
std::atomic<uint64_t> g_perfCachePublishBytes{0};
std::atomic<uint64_t> g_perfCacheMutexLockAcquires{0};
std::atomic<uint64_t> g_perfCacheMutexWaitNsTotal{0};
std::atomic<uint64_t> g_perfCacheMutexHoldNsTotal{0};

uint64_t MonotonicNanoseconds()
{
	const auto now = std::chrono::steady_clock::now();
	const auto nowNs = std::chrono::duration_cast<std::chrono::nanoseconds>(now.time_since_epoch());
	return static_cast<uint64_t>(nowNs.count());
}

uint64_t EpochNanoseconds()
{
    return static_cast<uint64_t>(std::chrono::duration_cast<std::chrono::nanoseconds>(
        std::chrono::system_clock::now().time_since_epoch()).count());
}

// Per-call totals and last samples include failures. Conversion begins after
// acquisition and includes pixel materialisation, row conversion and resample.
struct ReadTiming
{
    int point = g_readPoint;
    uint64_t getNs = 0, conversionStart = 0, conversionNs = 0;
    ~ReadTiming()
    {
        const uint64_t convertedNs = conversionNs ? conversionNs :
            (conversionStart ? MonotonicNanoseconds() - conversionStart : 0);
        g_readPerf[point * 3].fetch_add(1);
        g_readPerf[point * 3 + 1].fetch_add(getNs);
        g_readPerf[point * 3 + 2].fetch_add(convertedNs);
        g_readPerf[14 + point * 2].store(getNs);
        g_readPerf[15 + point * 2].store(convertedNs);
        g_readPerf[9].store(EpochNanoseconds());
    }
};

class TimedCacheMutexLock
{
public:
	explicit TimedCacheMutexLock(std::mutex& mutex)
	: _lock(mutex, std::defer_lock)
	{
		const uint64_t waitStartNs = MonotonicNanoseconds();
		_lock.lock();
		const uint64_t waitEndNs = MonotonicNanoseconds();
		const uint64_t waitNs = waitEndNs >= waitStartNs ? (waitEndNs - waitStartNs) : 0u;
		g_perfCacheMutexWaitNsTotal.fetch_add(waitNs);
		g_perfCacheMutexLockAcquires.fetch_add(1u);
		_holdStartNs = waitEndNs;
	}

	~TimedCacheMutexLock()
	{
		if (!_lock.owns_lock())
			return;
		const uint64_t holdEndNs = MonotonicNanoseconds();
		const uint64_t holdNs = holdEndNs >= _holdStartNs ? (holdEndNs - _holdStartNs) : 0u;
		g_perfCacheMutexHoldNsTotal.fetch_add(holdNs);
	}

private:
	std::unique_lock<std::mutex> _lock;
	uint64_t _holdStartNs = 0u;
};

void ResetPerfCounters()
{
    for (auto& value : g_readPerf) value.store(0);
	g_perfCacheCopyAttempts.store(0u);
	g_perfCacheCopyHits.store(0u);
	g_perfCacheCopyMisses.store(0u);
	g_perfCacheCopyBytes.store(0u);
	g_perfCacheCopyNsTotal.store(0u);
	g_perfCachePresenceChecks.store(0u);
	g_perfCachePresenceHits.store(0u);
	g_perfCachePublishUpdates.store(0u);
	g_perfCachePublishBytes.store(0u);
	g_perfCacheMutexLockAcquires.store(0u);
	g_perfCacheMutexWaitNsTotal.store(0u);
	g_perfCacheMutexHoldNsTotal.store(0u);
    if (g_postDrawEnabled.load())
    {
        for (auto& value : g_postPerf) value.store(0);
        for (auto& value : g_postSkips) value.store(0);
        for (auto& value : g_postAgeHistogram) value.store(0);
    }
}

Bool ReadEnvBool(const char* key, Bool fallback)
{
	if (key == nullptr || key[0] == 0)
		return fallback;
	const char* raw = std::getenv(key);
	if (raw == nullptr || raw[0] == 0)
		return fallback;
	const char c0 = static_cast<char>(std::tolower(static_cast<unsigned char>(raw[0])));
	if (c0 == '1' || c0 == 't' || c0 == 'y')
		return true;
	if (c0 == '0' || c0 == 'f' || c0 == 'n')
		return false;
	if (c0 == 'o')
	{
		const char c1 = static_cast<char>(std::tolower(static_cast<unsigned char>(raw[1])));
		if (c1 == 'n')
			return true;
		if (c1 == 'f')
			return false;
	}
	return fallback;
}

Int32 ReadEnvInt(const char* key, Int32 fallback, Int32 minimum)
{
	if (key == nullptr || key[0] == 0)
		return fallback;
	const char* raw = std::getenv(key);
	if (raw == nullptr || raw[0] == 0)
		return fallback;
	char* endPtr = nullptr;
	const long parsed = std::strtol(raw, &endPtr, 10);
	if (endPtr == raw)
		return fallback;
	if (parsed < static_cast<long>(minimum))
		return minimum;
	if (parsed > static_cast<long>(std::numeric_limits<Int32>::max()))
		return std::numeric_limits<Int32>::max();
	return static_cast<Int32>(parsed);
}

uint64_t MonotonicMilliseconds()
{
	const auto now = std::chrono::steady_clock::now();
	const auto nowMs = std::chrono::duration_cast<std::chrono::milliseconds>(now.time_since_epoch());
	return static_cast<uint64_t>(nowMs.count());
}

uint64_t RecordCaptureRequest(Int32 width, Int32 height, UInt32 flags)
{
	g_captureRequestWidth.store(width);
	g_captureRequestHeight.store(height);
	g_captureRequestFlags.store(flags);
	g_captureRequestTickMs.store(MonotonicMilliseconds());
	return g_captureRequestSerial.fetch_add(1) + 1u;
}

bool IsCaptureSuspended(const uint64_t nowMs)
{
	const uint64_t suspendedUntilMs = g_captureSuspendedUntilTickMs.load();
	return !g_captureEnabled.load() || (suspendedUntilMs > 0 && nowMs < suspendedUntilMs);
}

void LogCaptureContextMissingOnce(Int32 rc)
{
	if (rc == OMNISCIENT_NATIVE_CAPTURE_NOT_READY)
	{
		bool expected = false;
		if (g_loggedLifecycleNotReady.compare_exchange_strong(expected, true))
			GePrint(String("Omniscient native capture: lifecycle readiness probe is false; capture is blocked for safety."));
		return;
	}
	if (rc == OMNISCIENT_NATIVE_CAPTURE_NO_DOCUMENT)
	{
		bool expected = false;
		if (g_loggedMissingDocument.compare_exchange_strong(expected, true))
			GePrint(String("Omniscient native capture: no active document visible to bridge."));
		return;
	}
	if (rc == OMNISCIENT_NATIVE_CAPTURE_NO_BASEDRAW)
	{
		bool expected = false;
		if (g_loggedMissingBaseDraw.compare_exchange_strong(expected, true))
			GePrint(String("Omniscient native capture: no active BaseDraw visible to bridge."));
	}
}

// These are identities only: never dereference a previously bound pointer. The
// current document's live view list must validate it before every host access.
std::atomic<BaseDocument*> g_boundDocument{nullptr};
std::atomic<BaseDraw*> g_boundView{nullptr};

BaseDraw* ResolveActiveBaseDraw(BaseDocument* doc, UInt32 captureFlags = 0u)
{
    (void)captureFlags;
    if (!doc) return nullptr;
    auto usable = [](BaseDraw* view) -> bool {
        if (!view || view->IsUvViewport() || !view->GetEditorWindow()) return false;
        Float l = 0, t = 0, r = 0, b = 0, scale = 1;
        return view->GetFrameScreen(&l, &t, &r, &b, &scale) && r - l > 1 && b - t > 1;
    };
    BaseDraw* active = doc->GetActiveBaseDraw();
    BaseDraw* first = nullptr;
    BaseDraw* preferred = nullptr;
    BaseDraw* bound = nullptr;
    for (Int32 i = 0; i < doc->GetBaseDrawCount(); ++i)
    {
        BaseDraw* view = doc->GetBaseDraw(i);
        if (!usable(view)) continue;
        if (!first) first = view;
        if (view == active) preferred = view;
        if (doc == g_boundDocument && view == g_boundView) bound = view;
    }
    BaseDraw* selected = g_captureEnabled.load() && bound ? bound : (preferred ? preferred : first);
    if (g_captureEnabled.load() && (doc != g_boundDocument || selected != g_boundView))
    {
        g_boundDocument = doc;
        g_boundView = selected;
        // A removed panel's cached image must never be returned for its fallback.
        std::lock_guard<std::mutex> guard(g_captureCacheMutex);
        g_captureCacheRgba.clear();
        g_captureCachePose = CapturePose{};
    }
    return selected;
}

Bool ConvertViewportImageRGBA(maxon::ImageRef& viewportImage, Int32 targetWidth,
    Int32 targetHeight, uint8_t* dstRgba, Int32 dstStrideBytes, Bool* outHasColor,
    Bool outputBgra = false)
{
	const Int srcWidth = viewportImage.GetWidth();
	const Int srcHeight = viewportImage.GetHeight();
	if (srcWidth <= 0 || srcHeight <= 0)
		return false;
	if (srcWidth > std::numeric_limits<Int32>::max() || srcHeight > std::numeric_limits<Int32>::max())
		return false;
	const Int32 srcWidth32 = static_cast<Int32>(srcWidth);
	const Int32 srcHeight32 = static_cast<Int32>(srcHeight);
	const Int32 copyStride = targetWidth * 4;
	const Int32 paddingBytes = dstStrideBytes - copyStride;

	const maxon::PixelFormat rgba8Format = outputBgra ? maxon::PixelFormats::BGRA::U8() : maxon::PixelFormats::RGBA::U8();
	const maxon::GETPIXELHANDLERFLAGS handlerFlags = maxon::GETPIXELHANDLERFLAGS::DONTAPPLYMASK;
	const auto getPixelResult = viewportImage.GetPixelHandler(
		rgba8Format,
		rgba8Format.GetChannelOffsets(),
		maxon::ColorProfile(),
		handlerFlags,
		nullptr);
	if (getPixelResult == maxon::FAILED)
		return false;
	auto& getPixel = getPixelResult.GetValue();

	// Fast path: no scaling requested. Fetch directly into destination rows.
	if (targetWidth == srcWidth32 && targetHeight == srcHeight32)
	{
#ifdef __APPLE__
		if (targetHeight >= 64)
		{
			struct DirectCopyCtx {
				maxon::ImageRef* image;
				const maxon::PixelFormat* format;
				maxon::GETPIXELHANDLERFLAGS flags;
				uint8_t* dst;
				Int32 width;
				Int32 height;
				Int32 stride;
				Int32 copyStride;
				Int32 paddingBytes;
				size_t bands;
				std::atomic<bool> ok;
			};
			constexpr size_t kBands = 8;
			DirectCopyCtx ctx{&viewportImage, &rgba8Format, handlerFlags, dstRgba, targetWidth,
			                  targetHeight, dstStrideBytes, copyStride, paddingBytes, kBands, true};
			dispatch_apply_f(kBands, DISPATCH_APPLY_AUTO, &ctx, [](void* raw, size_t band) {
				auto* c = static_cast<DirectCopyCtx*>(raw);
				const Int32 y0 = static_cast<Int32>((static_cast<size_t>(c->height) * band) / c->bands);
				const Int32 y1 = static_cast<Int32>((static_cast<size_t>(c->height) * (band + 1)) / c->bands);
				if (y0 >= y1) return;
				const auto handlerRes = c->image->GetPixelHandler(
					*c->format, c->format->GetChannelOffsets(), maxon::ColorProfile(), c->flags, nullptr);
				if (handlerRes == maxon::FAILED) { c->ok.store(false, std::memory_order_relaxed); return; }
				auto& h = handlerRes.GetValue();
				for (Int32 y = y0; y < y1; ++y)
				{
					uint8_t* dstRow = c->dst + (static_cast<size_t>(y) * static_cast<size_t>(c->stride));
					maxon::PixelMutableBuffer rowBuf(dstRow, c->format->GetBitsPerPixel());
					if (h.GetPixel(maxon::ImagePos(0, static_cast<Int>(y), static_cast<Int>(c->width)),
					               rowBuf, maxon::GETPIXELFLAGS::NONE) == maxon::FAILED)
					{
						c->ok.store(false, std::memory_order_relaxed);
						return;
					}
					if (c->paddingBytes > 0)
						std::memset(dstRow + c->copyStride, 0, static_cast<size_t>(c->paddingBytes));
				}
			});
			if (ctx.ok.load(std::memory_order_relaxed))
			{
				Bool hasColor = false;
				for (Int32 y = 0; y < targetHeight && !hasColor; ++y)
				{
					const uint8_t* dstRow = dstRgba + (static_cast<size_t>(y) * static_cast<size_t>(dstStrideBytes));
					for (Int32 x = 0; x < targetWidth; ++x)
					{
						uint32_t px = 0;
						std::memcpy(&px, dstRow + (static_cast<size_t>(x) * 4u), sizeof(px));
						if ((px & 0x00FFFFFFu) != 0u) { hasColor = true; break; }
					}
				}
				if (outHasColor != nullptr) *outHasColor = hasColor;
				return true;
			}
		}
#endif
		Bool hasColor = false;
		for (Int32 y = 0; y < targetHeight; ++y)
		{
			uint8_t* dstRow = dstRgba + (static_cast<size_t>(y) * static_cast<size_t>(dstStrideBytes));
			maxon::PixelMutableBuffer dstRowBuffer(dstRow, rgba8Format.GetBitsPerPixel());
			const auto pixelResult = getPixel.GetPixel(
				maxon::ImagePos(0, static_cast<Int>(y), srcWidth),
				dstRowBuffer,
				maxon::GETPIXELFLAGS::NONE);
			if (pixelResult == maxon::FAILED)
				return false;

			if (!hasColor)
			{
				for (Int32 x = 0; x < targetWidth; ++x)
				{
					uint32_t px = 0;
					std::memcpy(&px, dstRow + (static_cast<size_t>(x) * 4u), sizeof(px));
					if ((px & 0x00FFFFFFu) != 0u)
					{
						hasColor = true;
						break;
					}
				}
			}

			if (paddingBytes > 0)
				std::memset(dstRow + copyStride, 0, static_cast<size_t>(paddingBytes));
		}

		if (outHasColor != nullptr)
			*outHasColor = hasColor;
		return true;
	}

	// Center-crop the source to match the target aspect ratio before scaling.
	// This avoids aspect-ratio distortion when viewport and stream differ.
	const double srcAspect = static_cast<double>(srcWidth32) / static_cast<double>(srcHeight32);
	const double dstAspect = static_cast<double>(targetWidth) / static_cast<double>(targetHeight);
	Int32 cropX = 0, cropY = 0, cropW = srcWidth32, cropH = srcHeight32;
	if (srcAspect > dstAspect + 0.001)
	{
		// Source is wider — crop left and right.
		cropW = static_cast<Int32>(static_cast<double>(srcHeight32) * dstAspect);
		if (cropW > srcWidth32) cropW = srcWidth32;
		cropX = (srcWidth32 - cropW) / 2;
	}
	else if (srcAspect < dstAspect - 0.001)
	{
		// Source is taller — crop top and bottom.
		cropH = static_cast<Int32>(static_cast<double>(srcWidth32) / dstAspect);
		if (cropH > srcHeight32) cropH = srcHeight32;
		cropY = (srcHeight32 - cropH) / 2;
	}

#ifdef __APPLE__
	// Fast SIMD/AMX path on macOS: materialize only the cropped ROI columns
	// into a reusable thread-local scratch buffer and scale via Apple vImage.
	// vImageScale_ARGB8888 is channel-order agnostic (works identically for
	// both RGBA8 and BGRA8) and ~10-20x faster than scalar CPU resampling.
	if (cropW > 0 && cropH > 0)
	{
		thread_local std::vector<uint8_t> cropScratch;
		const size_t cropRowBytes = static_cast<size_t>(cropW) * 4u;
		const size_t cropTotalBytes = cropRowBytes * static_cast<size_t>(cropH);
		if (cropScratch.size() < cropTotalBytes)
			cropScratch.resize(cropTotalBytes);

		Bool fetchedAll = true;
		if (cropH >= 64)
		{
			struct CropFetchCtx {
				maxon::ImageRef* image;
				const maxon::PixelFormat* format;
				maxon::GETPIXELHANDLERFLAGS flags;
				uint8_t* dst;
				Int32 cropX;
				Int32 cropY;
				Int32 cropW;
				Int32 cropH;
				size_t rowBytes;
				size_t bands;
				std::atomic<bool> ok;
			};
			constexpr size_t kBands = 8;
			CropFetchCtx ctx{&viewportImage, &rgba8Format, handlerFlags, cropScratch.data(),
			                 cropX, cropY, cropW, cropH, cropRowBytes, kBands, true};
			dispatch_apply_f(kBands, DISPATCH_APPLY_AUTO, &ctx, [](void* raw, size_t band) {
				auto* c = static_cast<CropFetchCtx*>(raw);
				const Int32 y0 = static_cast<Int32>((static_cast<size_t>(c->cropH) * band) / c->bands);
				const Int32 y1 = static_cast<Int32>((static_cast<size_t>(c->cropH) * (band + 1)) / c->bands);
				if (y0 >= y1) return;
				const auto handlerRes = c->image->GetPixelHandler(
					*c->format, c->format->GetChannelOffsets(), maxon::ColorProfile(), c->flags, nullptr);
				if (handlerRes == maxon::FAILED) { c->ok.store(false, std::memory_order_relaxed); return; }
				auto& h = handlerRes.GetValue();
				for (Int32 y = y0; y < y1; ++y)
				{
					uint8_t* rowDst = c->dst + (static_cast<size_t>(y) * c->rowBytes);
					maxon::PixelMutableBuffer rowBuf(rowDst, c->format->GetBitsPerPixel());
					if (h.GetPixel(maxon::ImagePos(static_cast<Int>(c->cropX), static_cast<Int>(c->cropY + y), static_cast<Int>(c->cropW)),
					               rowBuf, maxon::GETPIXELFLAGS::NONE) == maxon::FAILED)
					{
						c->ok.store(false, std::memory_order_relaxed);
						return;
					}
				}
			});
			fetchedAll = ctx.ok.load(std::memory_order_relaxed);
		}
		else
		{
			for (Int32 y = 0; y < cropH; ++y)
			{
				uint8_t* rowDst = cropScratch.data() + (static_cast<size_t>(y) * cropRowBytes);
				maxon::PixelMutableBuffer rowBuffer(rowDst, rgba8Format.GetBitsPerPixel());
				if (getPixel.GetPixel(
						maxon::ImagePos(static_cast<Int>(cropX), static_cast<Int>(cropY + y), static_cast<Int>(cropW)),
						rowBuffer,
						maxon::GETPIXELFLAGS::NONE) == maxon::FAILED)
				{
					fetchedAll = false;
					break;
				}
			}
		}
		if (fetchedAll)
		{
			vImage_Buffer srcVBuf{};
			srcVBuf.data = cropScratch.data();
			srcVBuf.height = static_cast<vImagePixelCount>(cropH);
			srcVBuf.width = static_cast<vImagePixelCount>(cropW);
			srcVBuf.rowBytes = cropRowBytes;

			vImage_Buffer dstVBuf{};
			dstVBuf.data = dstRgba;
			dstVBuf.height = static_cast<vImagePixelCount>(targetHeight);
			dstVBuf.width = static_cast<vImagePixelCount>(targetWidth);
			dstVBuf.rowBytes = static_cast<size_t>(dstStrideBytes);

			if (vImageScale_ARGB8888(&srcVBuf, &dstVBuf, nullptr, kvImageNoFlags) == kvImageNoError)
			{
				Bool hasColor = false;
				for (Int32 y = 0; y < targetHeight; ++y)
				{
					uint8_t* dstRow = dstRgba + (static_cast<size_t>(y) * static_cast<size_t>(dstStrideBytes));
					if (!hasColor)
					{
						for (Int32 x = 0; x < targetWidth; ++x)
						{
							uint32_t px = 0;
							std::memcpy(&px, dstRow + (static_cast<size_t>(x) * 4u), sizeof(px));
							if ((px & 0x00FFFFFFu) != 0u)
							{
								hasColor = true;
								break;
							}
						}
					}
					if (paddingBytes > 0)
						std::memset(dstRow + copyStride, 0, static_cast<size_t>(paddingBytes));
				}
				if (outHasColor != nullptr)
					*outHasColor = hasColor;
				return true;
			}
		}
	}
#endif

	// Filtering keeps thin viewport lines visible as their pixel phase changes.
	// Read bulk SDK rows, then use a separable area/linear filter with bounded
	// scratch storage. The 1:1 copy above and graphics-thread guards are intact.
	thread_local omniscient::RgbaResampler resampler;
	bool hasColor = false;
	const bool resized = resampler.Resize(srcWidth32, srcHeight32, cropX, cropY,
		cropW, cropH, targetWidth, targetHeight, dstRgba, dstStrideBytes,
		[&](int y, uint8_t* row) {
			maxon::PixelMutableBuffer rowBuffer(row, rgba8Format.GetBitsPerPixel());
			return getPixel.GetPixel(maxon::ImagePos(0, static_cast<Int>(y), srcWidth),
				rowBuffer, maxon::GETPIXELFLAGS::NONE) != maxon::FAILED;
		}, hasColor);
	if (!resized)
		return false;

	if (outHasColor != nullptr)
		*outHasColor = hasColor;
	return true;
}

Bool CaptureViewportImageRGBA(
	BaseDraw& baseDraw,
	Int32 targetWidth,
	Int32 targetHeight,
	uint8_t* dstRgba,
	Int32 dstStrideBytes,
	UInt32 captureFlags,
	Bool* outHasColor)
{
	// Framebuffer readback can submit/wait on Metal work. Expression workers
	// must never access the viewport's main-thread graphics context.
	if (!GeIsMainThread())
		return false;
	if (dstRgba == nullptr || targetWidth <= 0 || targetHeight <= 0 || dstStrideBytes < (targetWidth * 4))
		return false;

	ReadTiming timing;
	maxon::ImageRef viewportImage;
	if ((captureFlags & OMNISCIENT_NATIVE_CAPTURE_FLAG_RENDER_WITHOUT_POST) != 0u)
	{
		baseDraw.RenderViewportWithoutPostEffects(viewportImage, maxon::ColorProfile());
	}
	else
	{
		const uint64_t getStart = MonotonicNanoseconds();
		baseDraw.GetViewportImage(viewportImage);
		timing.getNs += MonotonicNanoseconds() - getStart;
	}
	if (viewportImage == nullptr)
	{
		// Fallback path to improve robustness across host versions.
		const uint64_t getStart = MonotonicNanoseconds();
		baseDraw.GetViewportImage(viewportImage);
		timing.getNs += MonotonicNanoseconds() - getStart;
	}
	if (viewportImage == nullptr)
		return false;
    maxon::ImageRef secondImage;
    if (g_readPoint == 1 && g_deferredDoubleRead)
    {
        const uint64_t secondStart = MonotonicNanoseconds();
        baseDraw.GetViewportImage(secondImage);
        const uint64_t secondNs = MonotonicNanoseconds() - secondStart;
        g_readPerf[6].fetch_add(1);
        g_readPerf[7].fetch_add(secondNs);
        g_readPerf[18].store(secondNs);
        if (secondImage == nullptr) g_postPerf[5].fetch_add(1);
    }
	timing.conversionStart = MonotonicNanoseconds();
	// Presentation provenance is independent of control telemetry.
	{
		std::lock_guard<std::mutex> guard(g_poseMutex);
		const auto found = g_drawPoses.find(&baseDraw);
		g_copiedPose = found != g_drawPoses.end() ? found->second : CapturePose{};
		g_captureSource = g_captureSource == 2 ? 3 : 1;
		g_copiedPose.acquisitionId = g_acquisitionId.fetch_add(1) + 1;
		g_copiedPose.acquisitionEpochNs = static_cast<uint64_t>(std::chrono::duration_cast<std::chrono::nanoseconds>(
			std::chrono::system_clock::now().time_since_epoch()).count());
	}

    const Bool outputBgra = (captureFlags & OMNISCIENT_NATIVE_CAPTURE_FLAG_FINAL_BGRA_BIT) != 0u;
    const Bool converted = ConvertViewportImageRGBA(viewportImage, targetWidth, targetHeight,
        dstRgba, dstStrideBytes, outHasColor, outputBgra);
    // The second ImageRef was acquired immediately after the first, before any
    // conversion/resample, to isolate a one-time SDK/GPU wait.
    if (secondImage != nullptr && converted)
    {
        std::vector<uint8_t> second(static_cast<size_t>(dstStrideBytes) * targetHeight);
        Bool secondColor = false;
        const uint64_t secondConversionStart = MonotonicNanoseconds();
        const Bool secondConverted = ConvertViewportImageRGBA(secondImage, targetWidth, targetHeight,
            second.data(), dstStrideBytes, &secondColor, outputBgra);
        const uint64_t secondConversionNs = MonotonicNanoseconds() - secondConversionStart;
        g_readPerf[8].fetch_add(secondConversionNs);
        g_readPerf[19].store(secondConversionNs);
        g_postPerf[secondConverted && secondColor &&
            std::memcmp(dstRgba, second.data(), second.size()) == 0 ? 4 : 5].fetch_add(1);
        // Exclude second conversion from the first call's conversion timer.
        timing.conversionNs = secondConversionStart - timing.conversionStart;
    }
    return converted;
}

Bool TryCopyCachedCaptureFrame(
	Int32 width,
	Int32 height,
	Int32 strideBytes,
	uint8_t* dstRgba,
	Int32 dstSizeBytes,
	UInt32 flags,
	uint64_t drawSerial,
	Bool requireMatchingDrawSerial)
{
	if (!g_scenehookDrawSyncEnabled.load())
		return false;
	if (width <= 0 || height <= 0 || strideBytes < (width * 4) || dstRgba == nullptr)
		return false;
	if (dstSizeBytes < (strideBytes * height))
		return false;
	g_perfCacheCopyAttempts.fetch_add(1u);

	TimedCacheMutexLock guard(g_captureCacheMutex);
	if (g_captureCachePose.identity[0] != reinterpret_cast<uintptr_t>(GetActiveDocument()))
		return false;
	if (g_captureCacheWidth != width || g_captureCacheHeight != height)
	{
		g_perfCacheCopyMisses.fetch_add(1u);
		return false;
	}
	if (g_captureCacheFlags != flags)
	{
		g_perfCacheCopyMisses.fetch_add(1u);
		return false;
	}
	if (requireMatchingDrawSerial && g_captureCacheDrawSerial != drawSerial)
	{
		g_perfCacheCopyMisses.fetch_add(1u);
		return false;
	}
	const size_t expectedSize = static_cast<size_t>(width) * static_cast<size_t>(height) * 4u;
	if (g_captureCacheRgba.size() != expectedSize)
	{
		g_perfCacheCopyMisses.fetch_add(1u);
		return false;
	}

	const Int32 copyStride = width * 4;
	const uint64_t copyStartNs = MonotonicNanoseconds();
	// Presentation provenance is independent of control telemetry.
	{
		g_copiedPose = g_captureCachePose;
		g_captureSource = 2;
	}
	if (strideBytes == copyStride)
	{
		std::memcpy(dstRgba, g_captureCacheRgba.data(), expectedSize);
		const uint64_t copyEndNs = MonotonicNanoseconds();
		g_perfCacheCopyNsTotal.fetch_add(copyEndNs >= copyStartNs ? (copyEndNs - copyStartNs) : 0u);
		g_perfCacheCopyBytes.fetch_add(static_cast<uint64_t>(expectedSize));
		g_perfCacheCopyHits.fetch_add(1u);
		return true;
	}
	for (Int32 y = 0; y < height; ++y)
	{
		const uint8_t* src = g_captureCacheRgba.data() + (static_cast<size_t>(y) * static_cast<size_t>(copyStride));
		uint8_t* dst = dstRgba + (static_cast<size_t>(y) * static_cast<size_t>(strideBytes));
		std::memcpy(dst, src, static_cast<size_t>(copyStride));
	}
	const uint64_t copyEndNs = MonotonicNanoseconds();
	g_perfCacheCopyNsTotal.fetch_add(copyEndNs >= copyStartNs ? (copyEndNs - copyStartNs) : 0u);
	g_perfCacheCopyBytes.fetch_add(static_cast<uint64_t>(expectedSize));
	g_perfCacheCopyHits.fetch_add(1u);
	return true;
}

Bool HasCachedCaptureFrame(
	Int32 width,
	Int32 height,
	UInt32 flags,
	uint64_t drawSerial,
	Bool requireMatchingDrawSerial)
{
	if (!g_scenehookDrawSyncEnabled.load())
		return false;
	if (width <= 0 || height <= 0)
		return false;
	g_perfCachePresenceChecks.fetch_add(1u);

	TimedCacheMutexLock guard(g_captureCacheMutex);
	if (g_captureCachePose.identity[0] != reinterpret_cast<uintptr_t>(GetActiveDocument()))
		return false;
	if (g_captureCacheWidth != width || g_captureCacheHeight != height)
		return false;
	if (g_captureCacheFlags != flags)
		return false;
	if (requireMatchingDrawSerial && g_captureCacheDrawSerial != drawSerial)
		return false;
	const size_t expectedSize = static_cast<size_t>(width) * static_cast<size_t>(height) * 4u;
	const Bool hit = (g_captureCacheRgba.size() == expectedSize);
	if (hit)
		g_perfCachePresenceHits.fetch_add(1u);
	return hit;
}

void UpdateCachedCaptureFrame(
	Int32 width,
	Int32 height,
	Int32 strideBytes,
	const uint8_t* srcRgba,
	UInt32 flags,
	uint64_t drawSerial)
{
	if (!g_scenehookDrawSyncEnabled.load())
		return;
	if (width <= 0 || height <= 0 || strideBytes < (width * 4) || srcRgba == nullptr)
		return;
	const size_t expectedSize = static_cast<size_t>(width) * static_cast<size_t>(height) * 4u;
	const Int32 copyStride = width * 4;
	TimedCacheMutexLock guard(g_captureCacheMutex);
	if (g_captureCacheRgba.size() != expectedSize)
		g_captureCacheRgba.resize(expectedSize);
	if (strideBytes == copyStride)
	{
		std::memcpy(g_captureCacheRgba.data(), srcRgba, expectedSize);
	}
	else
	{
		for (Int32 y = 0; y < height; ++y)
		{
			const uint8_t* src = srcRgba + (static_cast<size_t>(y) * static_cast<size_t>(strideBytes));
			uint8_t* dst = g_captureCacheRgba.data() + (static_cast<size_t>(y) * static_cast<size_t>(copyStride));
			std::memcpy(dst, src, static_cast<size_t>(copyStride));
		}
	}
	g_captureCacheWidth = width;
	g_captureCacheHeight = height;
	g_captureCacheFlags = flags;
	g_captureCacheDrawSerial = drawSerial;
	g_captureCachePose = g_copiedPose;
	g_perfCachePublishUpdates.fetch_add(1u);
	g_perfCachePublishBytes.fetch_add(static_cast<uint64_t>(expectedSize));
    if (g_captureSource != 4)
    {
        const uint64_t published = EpochNanoseconds(), render = g_copiedPose.identity[3];
        g_readPerf[10].store(published);
        g_readPerf[11].store(render);
        if (render && published >= render)
        {
            g_readPerf[13].fetch_add(published - render);
            g_readPerf[20].store(published - render);
        }
    }

}

void UpdateCachedCaptureFrameOwned(
	Int32 width,
	Int32 height,
	UInt32 flags,
	uint64_t drawSerial,
	std::vector<uint8_t>&& ownedRgba)
{
	if (!g_scenehookDrawSyncEnabled.load())
		return;
	if (width <= 0 || height <= 0)
		return;
	const size_t expectedSize = static_cast<size_t>(width) * static_cast<size_t>(height) * 4u;
	if (ownedRgba.size() != expectedSize)
		return;

	TimedCacheMutexLock guard(g_captureCacheMutex);
	g_captureCacheWidth = width;
	g_captureCacheHeight = height;
	g_captureCacheFlags = flags;
	g_captureCacheDrawSerial = drawSerial;
	g_captureCacheRgba = std::move(ownedRgba);
	g_captureCachePose = g_copiedPose;
	g_perfCachePublishUpdates.fetch_add(1u);
	g_perfCachePublishBytes.fetch_add(static_cast<uint64_t>(expectedSize));
    if (g_captureSource != 4)
    {
        const uint64_t published = EpochNanoseconds(), render = g_copiedPose.identity[3];
        g_readPerf[10].store(published);
        g_readPerf[11].store(render);
        if (render && published >= render)
        {
            g_readPerf[13].fetch_add(published - render);
            g_readPerf[20].store(published - render);
        }
    }

}

Bool UpdateSceneHookCacheFromDraw(BaseDocument* doc, BaseDraw* bd, uint64_t drawSerial)
{
	if (!g_scenehookDrawSyncEnabled.load())
		return false;
	if (!g_scenehookExecuteCaptureEnabled.load())
		return false;
	// Execute can run on expression workers, or on the main thread before
	// drawing in synchronous controls/viewport playback. Read the completed
	// previous frame only in that main-thread pre-draw context. A serial capture
	// flag alone does not make a worker's graphics context legal.
	if (!GeIsMainThread())
		return false;
	if (doc == nullptr || bd == nullptr)
		return false;
	if (bd->IsUvViewport())
		return false;


	const uint64_t requestSerial = g_captureRequestSerial.load();
	if (requestSerial == 0)
		return false;
	if (requestSerial == g_drawCapturedRequestSerial.load())
		return false;

	if (g_captureRequestWidth.load() <= 0 || g_captureRequestHeight.load() <= 0)
		return false;

	const uint64_t nowMs = MonotonicMilliseconds();
	if (IsCaptureSuspended(nowMs))
		return false;
	const Int32 captureIdleMs = g_scenehookCaptureIdleMs.load();
	const uint64_t lastRequestMs = g_captureRequestTickMs.load();
	if (
		captureIdleMs > 0
		&& lastRequestMs > 0
		&& nowMs >= lastRequestMs
		&& (nowMs - lastRequestMs) > static_cast<uint64_t>(captureIdleMs))
	{
		return false;
	}

    // The owned synchronous draw reads immediately on return. Its pre-draw
    // Execute must not copy the preceding frame or sample against moving pixels.
    // Unarmed comparator probes and the old producer keep their existing checks.
    if (g_postDrawEnabled.load() && g_captureDueDrawInProgress)
        return false;

    if (g_postDrawEnabled.load() &&
        (g_captureRequestFlags.load() & OMNISCIENT_NATIVE_CAPTURE_FLAG_ACTIVE_BASEDRAW_ONLY) &&
        ResolveActiveBaseDraw(doc, g_captureRequestFlags.load()) != bd)
        return false;

    if (g_postDrawEnabled.load() && drawSerial != 0 && g_cachePostDrawSerial.load() == drawSerial)
    {
        // Rebinding invalidates the cache: resolve before taking its mutex.
        BaseDraw* expectedView = doc == GetActiveDocument() ?
            ResolveActiveBaseDraw(doc, g_captureRequestFlags.load()) : nullptr;
        TimedCacheMutexLock cache(g_captureCacheMutex);
        const Int32 width = g_captureRequestWidth.load(), height = g_captureRequestHeight.load();
        const UInt32 flags = g_captureRequestFlags.load();
        // A serial marker cannot serve another view, size or capture mode.
        if (doc == GetActiveDocument() && bd == expectedView &&
            g_captureCacheDrawSerial == drawSerial &&
            g_captureCachePose.identity[0] == reinterpret_cast<uintptr_t>(doc) &&
            g_captureCachePose.identity[1] == reinterpret_cast<uintptr_t>(bd) &&
            g_captureCacheWidth == width && g_captureCacheHeight == height &&
            g_captureCacheFlags == flags &&
            g_captureCacheRgba.size() == static_cast<size_t>(width) * height * 4u)
        {
            const uint64_t skips = g_postPerf[6].fetch_add(1) + 1;
            if (g_poseTelemetryEnabled.load() && skips % 10 == 0)
            {
                // Only pending, unsuspended requests reach this old pre-draw
                // read point. A mismatch resumes the old producer this capture.
                std::vector<uint8_t> sample(g_captureCacheRgba.size());
                Bool color = false;
                const CapturePose saved = g_copiedPose;
                const uint64_t savedSource = g_captureSource;
                if (IsCaptureSuspended(MonotonicMilliseconds()) ||
                    g_captureRequestSerial.load() != requestSerial ||
                    requestSerial == g_drawCapturedRequestSerial.load())
                    return false;
                const Bool equal = CaptureViewportImageRGBA(*bd, width, height,
                    sample.data(), width * 4,
                    flags & ~OMNISCIENT_NATIVE_CAPTURE_FLAG_RENDER_WITHOUT_POST, &color) &&
                    color && sample == g_captureCacheRgba;
                g_postPerf[equal ? 4 : 5].fetch_add(1);
                g_copiedPose = saved;
                g_captureSource = savedSource;
                if (equal) return false;
                g_cachePostDrawSerial.store(0);
                g_postDrawVerificationFailed.store(true);
            }
            else return false;
        }
    }

	const Int32 captureIntervalMs = g_scenehookCaptureIntervalMs.load();
	const uint64_t lastAttemptMs = g_scenehookLastCacheAttemptTickMs.load();
	if (
		captureIntervalMs > 0
		&& lastAttemptMs > 0
		&& nowMs >= lastAttemptMs
		&& (nowMs - lastAttemptMs) < static_cast<uint64_t>(captureIntervalMs))
	{
		return false;
	}
	g_scenehookLastCacheAttemptTickMs.store(nowMs);

	const UInt32 captureFlags = g_captureRequestFlags.load();
	if ((captureFlags & OMNISCIENT_NATIVE_CAPTURE_FLAG_ACTIVE_BASEDRAW_ONLY) != 0u)
	{
		BaseDraw* activeBaseDraw = ResolveActiveBaseDraw(doc, captureFlags);
		if (activeBaseDraw != nullptr && activeBaseDraw != bd)
			return false;
	}

	bool expected = false;
	if (!g_scenehookCaptureInProgress.compare_exchange_strong(expected, true))
		return false;

	const Int32 width = g_captureRequestWidth.load();
	const Int32 height = g_captureRequestHeight.load();
	if (width <= 0 || height <= 0)
	{
		g_scenehookCaptureInProgress.store(false);
		return false;
	}

	const Int32 strideBytes = width * 4;
	const size_t rgbaSize = static_cast<size_t>(width) * static_cast<size_t>(height) * 4u;
	std::vector<uint8_t> rgba(rgbaSize, 0u);
	if (rgba.empty())
	{
		g_scenehookCaptureInProgress.store(false);
		return false;
	}

	// Strip RENDER_WITHOUT_POST inside the draw pipeline — it triggers
	// DrawViews internally which causes recursive-draw assertions.
	const UInt32 safeFlags = captureFlags & ~OMNISCIENT_NATIVE_CAPTURE_FLAG_RENDER_WITHOUT_POST;
	Bool hasColor = false;
	if (!CaptureViewportImageRGBA(*bd, width, height, rgba.data(), strideBytes, safeFlags, &hasColor))
	{
		g_scenehookCaptureInProgress.store(false);
		return false;
	}
	if (!hasColor)
	{
		g_scenehookCaptureInProgress.store(false);
		return false;
	}

	UpdateCachedCaptureFrameOwned(width, height, captureFlags, drawSerial, std::move(rgba));
	g_scenehookCacheReuseCount.store(0u);
	g_drawCapturedRequestSerial.store(requestSerial);
	g_scenehookCaptureInProgress.store(false);
	return true;
}

#ifdef __APPLE__
// GCD main-queue timer callback that fires on the main thread even during macOS mouse-tracking
// (NSEventTrackingRunLoopMode). This is the only reliable capture path while panning/orbiting
// because SpecialEventAdd events and CoreMessage callbacks are blocked in tracking mode.
//
// It also populates the offscreen native-resolution cache so that the offscreen capture
// path can do aspect-ratio-correct center-crop + scale without calling GetViewportImage
// from unsafe thread contexts.
void CaptureTimerFired(void* context)
{
	(void)context;

	if (!g_isReady.load())
		return;
	if (!g_scenehookDrawCaptureEnabled.load())
		return;
	if (!GeIsMainThreadAndNoDrawThread())
		return;

	// Guard: skip capture if a SceneHook::Draw occurred very recently.
	// Metal may still have uncommitted command buffer encoders right after
	// a draw cycle, and calling GetViewportImage in that window triggers
	// "commit command buffer with uncommitted encoder" assertion failures.
	const uint64_t nowMs = MonotonicMilliseconds();
	if (IsCaptureSuspended(nowMs))
		return;
	const uint64_t lastDrawMs = g_lastDrawCallTickMs.load();
	if (lastDrawMs > 0 && nowMs >= lastDrawMs && (nowMs - lastDrawMs) < 5)
		return;

	const uint64_t requestSerial = g_captureRequestSerial.load();
	if (requestSerial == 0)
		return;

	if (g_captureRequestWidth.load() <= 0 || g_captureRequestHeight.load() <= 0)
		return;

	// Rate limiting.
	const Int32 captureIntervalMs = g_scenehookCaptureIntervalMs.load();
	const uint64_t lastAttemptMs = g_scenehookLastCacheAttemptTickMs.load();
	if (
		captureIntervalMs > 0
		&& lastAttemptMs > 0
		&& nowMs >= lastAttemptMs
		&& (nowMs - lastAttemptMs) < static_cast<uint64_t>(captureIntervalMs))
	{
		return;
	}
	g_scenehookLastCacheAttemptTickMs.store(nowMs);

	// Idle check — stop capturing if no recent requests from the worker thread.
	const Int32 captureIdleMs = g_scenehookCaptureIdleMs.load();
	const uint64_t lastRequestMs = g_captureRequestTickMs.load();
	if (
		captureIdleMs > 0
		&& lastRequestMs > 0
		&& nowMs >= lastRequestMs
		&& (nowMs - lastRequestMs) > static_cast<uint64_t>(captureIdleMs))
	{
		return;
	}

	const UInt32 captureFlags = g_captureRequestFlags.load();

	BaseDocument* doc = GetActiveDocument();
	if (doc == nullptr)
		return;

	BaseDraw* baseDraw = ResolveActiveBaseDraw(doc, captureFlags);
	if (baseDraw == nullptr)
		return;

	// --- Regular capture cache (when enabled) ---
	if (g_scenehookDrawCaptureEnabled.load())
	{
		const Int32 width = g_captureRequestWidth.load();
		const Int32 height = g_captureRequestHeight.load();
		if (width > 0 && height > 0)
		{
			bool captureExpected = false;
			if (g_scenehookCaptureInProgress.compare_exchange_strong(captureExpected, true))
			{
				const Int32 strideBytes = width * 4;
				const size_t rgbaSize = static_cast<size_t>(width) * static_cast<size_t>(height) * 4u;
				std::vector<uint8_t> rgba(rgbaSize, 0u);
				Bool hasColor = false;
				if (!rgba.empty() &&
					CaptureViewportImageRGBA(*baseDraw, width, height, rgba.data(), strideBytes, captureFlags, &hasColor) &&
					hasColor)
				{
					const uint64_t drawSerial = g_scenehookDrawSerial.load();
					UpdateCachedCaptureFrameOwned(width, height, captureFlags, drawSerial, std::move(rgba));
					g_scenehookCacheReuseCount.store(0u);
				}
				g_scenehookCaptureInProgress.store(false);
			}
		}
	}
}
#endif

Bool TryPostDrawPublish(Int32 width, Int32 height, Int32 stride, uint8_t* dst,
                        UInt32 flags, uint64_t requestSerial, bool* drew = nullptr)
{
    bool didDraw = false;
    if (drew) *drew = false;
    g_postPerf[0].fetch_add(1);
    const auto arm = g_postDrawArm;
    g_postDrawArm = {}; // only this thread's next request can consume it
    auto reject = [&](omniscient::PostDrawSkip reason) -> Bool {
        if (didDraw) g_postPerf[8].fetch_add(1);
        if (g_deferredReadMs >= 0) g_postPerf[10].fetch_add(1);
        g_postSkips[static_cast<size_t>(reason)].fetch_add(1);
        return false;
    };
    if (g_deferredReadMs >= 0 && GeIsMainThread()) StopDrawViewsThread();
    if (!GeIsMainThreadAndNoDrawThread()) return reject(omniscient::PostDrawSkip::thread);
    if (!arm.armNs) return reject(omniscient::PostDrawSkip::unarmed);
    if (arm.armedRequest != requestSerial) return reject(omniscient::PostDrawSkip::request);
    if (g_postDrawVerificationFailed.exchange(false)) return reject(omniscient::PostDrawSkip::raced);
    // Validate the capture-due arm before doing any new host rendering.
    auto makeGate = [&](const omniscient::PostDrawGate& token) {
        auto gate = g_lastPostDraw; // caller holds admission
        if (g_deferredReadMs >= 0)
            gate.armLimitNs = gate.drawLimitNs = static_cast<uint64_t>((g_deferredReadMs + 8) * 1000000);
        gate.armNs = token.armNs;
        gate.armedRequest = token.armedRequest;
        gate.armedDrawSerial = token.armedDrawSerial;
        gate.armedExecuteSerial = token.armedExecuteSerial;
        gate.armedView = token.armedView;
        gate.request = requestSerial;
        gate.nowNs = MonotonicNanoseconds();
        gate.drawSerial = g_scenehookDrawSerial.load();
        gate.executeSerial = g_executeSerial.load();
        gate.ready = g_isReady.load() && g_sceneHookRegistered.load() &&
            g_scenehookDrawSyncEnabled.load() && !IsCaptureSuspended(MonotonicMilliseconds());
        gate.renderWithoutPost = (flags & OMNISCIENT_NATIVE_CAPTURE_FLAG_RENDER_WITHOUT_POST) != 0;
        gate.mainNoDraw = GeIsMainThreadAndNoDrawThread();
        gate.viewDrawing = CheckIsRunning(CHECKISRUNNING::VIEWDRAWING);
        BaseDocument* active = GetActiveDocument();
        gate.view = reinterpret_cast<uintptr_t>(active ? ResolveActiveBaseDraw(active, flags) : nullptr);
        return gate;
    };
    {
        std::lock_guard<std::mutex> admission(g_postDrawMutex);
        const auto gate = makeGate(arm);
        const auto reason = g_captureDueDrawOwned ? omniscient::CheckCaptureDueDrawGate(gate) :
            omniscient::CheckPostDrawGate(gate);
        if (reason != omniscient::PostDrawSkip::none) return reject(reason);
        if (g_callbackGeneration.load() != g_callbackExited.load())
            return reject(omniscient::PostDrawSkip::raced);
    }
    BaseDocument* doc = GetActiveDocument();
    BaseDraw* bd = doc ? ResolveActiveBaseDraw(doc, flags) : nullptr;
    const uint64_t verifyMismatch = g_postPerf[5].load();
    // Build 35 owns its draw. Deferred mode only reads the armed runtime draw.
    // Never hold callback admission while stopping workers or drawing.
    if (g_deferredReadMs < 0) StopDrawViewsThread();
    // Intentionally omit PRIVATE_NO_WAIT_GL_FINISHED (ge_prepass.h:2898).
    // NO_THREAD/ONLY_BASEDRAW also avoid a later active-view event-loop draw.
    const DRAWFLAGS drawFlags = DRAWFLAGS::NO_THREAD | DRAWFLAGS::NO_ANIMATION |
        DRAWFLAGS::ONLY_BASEDRAW;
    if (!bd) return reject(omniscient::PostDrawSkip::view_changed);
    if (g_deferredReadMs < 0)
    {
        didDraw = true;
        if (drew) *drew = true;
        g_postPerf[7].fetch_add(1);
        const uint64_t drawStart = MonotonicNanoseconds();
        g_captureDueDrawInProgress = g_captureDueDrawOwned;
        const Bool drawn = DrawViews(drawFlags, bd);
        g_captureDueDrawInProgress = false;
        g_postPerf[9].fetch_add(MonotonicNanoseconds() - drawStart);
        if (!drawn) return reject(omniscient::PostDrawSkip::draw_changed);
        // Auxiliary passes completed inside this draw do not replace normal-pass
        // provenance. Any callback arriving AFTER the synchronous return rejects.
    }
    const uint64_t completedGeneration = g_deferredReadMs >= 0 ?
        g_deferredArmGeneration : g_callbackGeneration.load();
    if (g_deferredReadMs < 0) StopDrawViewsThread();
    std::lock_guard<std::mutex> admission(g_postDrawMutex);
    const uint64_t generation = g_callbackGeneration.load();
    const bool verificationFailed = g_postDrawVerificationFailed.exchange(false);
    if (generation != g_callbackExited.load() || generation != completedGeneration ||
        verificationFailed || g_postPerf[5].load() != verifyMismatch)
        return reject(omniscient::PostDrawSkip::raced);
    auto completed = arm;
    if (g_deferredReadMs < 0) completed.armNs = MonotonicNanoseconds();
    completed.armedDrawSerial = g_lastPostDraw.lastDrawSerial;
    completed.armedExecuteSerial = g_lastPostDraw.drawExecuteSerial;
    completed.armedView = g_lastPostDraw.lastView;
    auto gate = makeGate(completed);
    const auto reason = omniscient::CheckPostDrawGate(gate);
    if (reason != omniscient::PostDrawSkip::none) return reject(reason);
    if ((g_deferredReadMs < 0 && gate.drawSerial <= arm.armedDrawSerial) || gate.view != reinterpret_cast<uintptr_t>(bd) ||
        GetActiveDocument() != doc)
        return reject(omniscient::PostDrawSkip::draw_changed);
    // Never expose candidate pixels until the post-read generation validation.
    // Reuse a thread-local buffer to avoid 3.6 MB per-frame heap alloc + zero-fill.
    thread_local std::vector<uint8_t> candidate;
    const size_t candidateBytes = static_cast<size_t>(stride) * static_cast<size_t>(height);
    if (candidate.size() < candidateBytes)
        candidate.resize(candidateBytes);
    Bool hasColor = false;
    const uint64_t captureStartEpochNs = static_cast<uint64_t>(std::chrono::duration_cast<std::chrono::nanoseconds>(
        std::chrono::system_clock::now().time_since_epoch()).count());
    const uint64_t readStart = MonotonicNanoseconds();
    // Final host state check immediately before GetViewportImage; no event turn.
    if (CheckIsRunning(CHECKISRUNNING::VIEWDRAWING) || !GeIsMainThreadAndNoDrawThread() ||
        IsCaptureSuspended(MonotonicMilliseconds()) || generation != g_callbackGeneration.load())
        return reject(omniscient::PostDrawSkip::raced);
    g_readPoint = 1;
    const Bool read = CaptureViewportImageRGBA(*bd, width, height, candidate.data(), stride, flags, &hasColor);
    g_readPoint = 0;
    g_postPerf[2].fetch_add(MonotonicNanoseconds() - readStart);
    // Execute/Draw announce entry BEFORE waiting for admission, so a queued
    // callback invalidates this read even though it cannot change stored poses.
    const omniscient::PostDrawReadSnapshot before{generation, gate.drawSerial, gate.executeSerial,
        requestSerial, reinterpret_cast<uintptr_t>(doc), gate.view};
    const omniscient::PostDrawReadSnapshot after{g_callbackGeneration.load(), g_scenehookDrawSerial.load(),
        g_executeSerial.load(), g_captureRequestSerial.load(), reinterpret_cast<uintptr_t>(GetActiveDocument()),
        reinterpret_cast<uintptr_t>(GetActiveDocument() ? ResolveActiveBaseDraw(GetActiveDocument(), flags) : nullptr)};
    if (!omniscient::PostDrawReadValid(before, after, CheckIsRunning(CHECKISRUNNING::VIEWDRAWING),
        g_isReady.load() && !IsCaptureSuspended(MonotonicMilliseconds())))
        return reject(omniscient::PostDrawSkip::raced);
    if (g_deferredDoubleRead && g_postPerf[5].load() != verifyMismatch)
        return reject(omniscient::PostDrawSkip::raced);
    if (!read) return reject(omniscient::PostDrawSkip::read_failed);
    if (!hasColor) return reject(omniscient::PostDrawSkip::black);
    // GetViewportImage's pose must be the armed view's DRAW_PASS pose.
    if (g_copiedPose.identity[1] != gate.view) return reject(omniscient::PostDrawSkip::view_changed);
    g_captureSource = 4;
    UpdateCachedCaptureFrame(width, height, stride, candidate.data(), flags, gate.drawSerial);
    std::memcpy(dst, candidate.data(), candidateBytes);
    g_cachePostDrawSerial.store(gate.drawSerial);
    g_drawCapturedRequestSerial.store(requestSerial);
    g_scenehookCacheReuseCount.store(0);
    g_postPerf[1].fetch_add(1);
    const uint64_t publishEpochNs = EpochNanoseconds();
    g_readPerf[10].store(publishEpochNs);
    g_readPerf[11].store(g_copiedPose.identity[3]);
    if (g_copiedPose.identity[3] && publishEpochNs >= g_copiedPose.identity[3])
    {
        const uint64_t age = publishEpochNs - g_copiedPose.identity[3];
        g_readPerf[12].fetch_add(age);
        g_readPerf[21].store(age);
    }
    const uint64_t render = g_copiedPose.identity[3];
    if (render && captureStartEpochNs >= render)
    {
        const uint64_t age = captureStartEpochNs - render;
        g_postPerf[3].fetch_add(age);
        g_postAgeHistogram[std::min<uint64_t>(64, age / 100000)].fetch_add(1);
    }
    return true;
}

class OmniscientNativeBoundaryCommand final : public CommandData
{
public:
	virtual Bool Execute(BaseDocument* doc, GeDialog* parentManager)
	{
		(void)doc;
		(void)parentManager;
		GePrint(String("Omniscient native boundary is loaded."));
		return true;
	}
};

class OmniscientNativeBoundarySceneHook final : public SceneHookData
{
public:
	static NodeData* Alloc()
	{
		return NewObjClear(OmniscientNativeBoundarySceneHook);
	}

    virtual EXECUTIONRESULT Execute(BaseSceneHook* node, BaseDocument* doc, BaseThread* bt,
                                   Int32 priority, EXECUTIONFLAGS flags) override
    {
        if (!g_postDrawEnabled.load())
            return ExecuteOriginal(node, doc, bt, priority, flags);
        g_callbackGeneration.fetch_add(1);
        std::lock_guard<std::mutex> admission(g_postDrawMutex);
        CallbackExit exited; // announce exit before releasing admission
        g_executeSerial.fetch_add(1);
        return ExecuteOriginal(node, doc, bt, priority, flags);
    }

	EXECUTIONRESULT ExecuteOriginal(
		BaseSceneHook* node,
		BaseDocument* doc,
		BaseThread* bt,
		Int32 priority,
		EXECUTIONFLAGS flags)
	{
		(void)node;
		(void)bt;
		(void)priority;
		(void)flags;
		// Execute can run on expression workers. Only its main-thread pre-draw
		// invocation may resolve the viewport and read its completed prior frame.
		if (
			GeIsMainThread()
			&& g_scenehookDrawSyncEnabled.load()
			&& g_scenehookExecuteCaptureEnabled.load()
			&& doc != nullptr)
		{
			const UInt32 captureFlags = g_captureRequestFlags.load();
			BaseDraw* baseDraw = ResolveActiveBaseDraw(doc, captureFlags);
			if (baseDraw != nullptr)
			{
				const uint64_t drawSerial = g_scenehookDrawSerial.load();
				(void)UpdateSceneHookCacheFromDraw(doc, baseDraw, drawSerial);
			}
		}
		return SceneHookData::Execute(node, doc, bt, priority, flags);
	}

    virtual Bool Draw(BaseSceneHook* node, BaseDocument* doc, BaseDraw* bd, BaseDrawHelp* bh,
                      BaseThread* bt, SCENEHOOKDRAW flags) override
    {
        if (!g_postDrawEnabled.load())
            return DrawOriginal(node, doc, bd, bh, bt, flags);
        const uint64_t generation = g_callbackGeneration.fetch_add(1) + 1;
        std::lock_guard<std::mutex> admission(g_postDrawMutex);
        CallbackExit exited;
        const Bool result = DrawOriginal(node, doc, bd, bh, bt, flags);
        if (flags != SCENEHOOKDRAW::DRAW_PASS || !result) return result;
        g_lastPostDrawGeneration = generation;
        g_lastPostDraw.lastDrawSerial = g_scenehookDrawSerial.load();
        g_lastPostDraw.drawExecuteSerial = g_executeSerial.load();
        g_lastPostDraw.lastDrawMain = GeIsMainThread();
        g_lastPostDraw.lastView = reinterpret_cast<uintptr_t>(bd);
        g_lastPostDraw.drawNs = MonotonicNanoseconds();
        return result;
    }

	Bool DrawOriginal(BaseSceneHook* node, BaseDocument* doc, BaseDraw* bd, BaseDrawHelp* bh, BaseThread* bt, SCENEHOOKDRAW flags)
	{
		if (flags == SCENEHOOKDRAW::DRAW_PASS)
		{
			const CapturePose pose = ReadCameraPose(doc, bd, true);
			std::lock_guard<std::mutex> guard(g_poseMutex);
			if (g_drawPoses.size() >= 32 && g_drawPoses.find(bd) == g_drawPoses.end())
				g_drawPoses.clear();
			g_drawPoses[bd] = pose;
		}
		(void)node;
		(void)doc;
		(void)bd;
		(void)bh;
		(void)bt;
		(void)flags;
		// Record the draw timestamp so the GCD capture timer can avoid calling
		// GetViewportImage while Metal command buffers may still be uncommitted.
		g_lastDrawCallTickMs.store(MonotonicMilliseconds());
		if (g_scenehookDrawSyncEnabled.load() &&
            (!g_postDrawEnabled.load() || flags == SCENEHOOKDRAW::DRAW_PASS))
			(void)g_scenehookDrawSerial.fetch_add(1);
		return SceneHookData::Draw(node, doc, bd, bh, bt, flags);
	}
};

Bool RegisterOmniscientNativeBoundary()
	{
		return RegisterCommandPlugin(
			OMNISCIENT_NATIVE_BOUNDARY_PLUGIN_ID,
			String("Omniscient Native Boundary"),
		0,
		nullptr,
			String("Internal native boundary entrypoint."),
			NewObjClear(OmniscientNativeBoundaryCommand));
	}

	Bool RegisterOmniscientNativeBoundarySceneHook()
	{
		return RegisterSceneHookPlugin(
			OMNISCIENT_NATIVE_BOUNDARY_SCENEHOOK_ID,
			String("Omniscient Native Boundary Scene Hook"),
			PLUGINFLAG_HIDE,
			OmniscientNativeBoundarySceneHook::Alloc,
			EXECUTIONPRIORITY_GENERATOR,
			1);
	}
} // namespace


extern "C"
{
int32_t OmniscientNative_GetAbiVersion(void)
{
	return OMNISCIENT_NATIVE_ABI_VERSION;
}

int32_t OmniscientNative_GetApiVersion(void)
{
	return API_VERSION;
}

int32_t OmniscientNative_SupportsFinalBgra(void)
{
	return 1;
}

int32_t OmniscientNative_GetLifecycleState(void)
{
	int32_t state = 0;
	if (g_initSysCalled.load())
		state |= OMNISCIENT_NATIVE_LIFECYCLE_INIT_SYS;
	if (g_pluginStartCalled.load())
		state |= OMNISCIENT_NATIVE_LIFECYCLE_PLUGIN_START;
	if (g_commandRegistered.load())
		state |= OMNISCIENT_NATIVE_LIFECYCLE_COMMAND_REGISTERED;
	if (g_isReady.load())
		state |= OMNISCIENT_NATIVE_LIFECYCLE_READY_FLAG;
	// Avoid touching Cinema APIs unless plugin lifecycle has marked itself ready.
	// In ctypes/dlopen-only states those wrappers can be uninitialized and crash.
	if (g_isReady.load())
	{
		if (GeIsMainThreadAndNoDrawThread())
			state |= OMNISCIENT_NATIVE_LIFECYCLE_MAINTHREAD_NODRAW;
		BaseDocument* doc = GetActiveDocument();
		if (doc != nullptr)
		{
			state |= OMNISCIENT_NATIVE_LIFECYCLE_ACTIVE_DOCUMENT;
			BaseDraw* baseDraw = ResolveActiveBaseDraw(doc);
			if (baseDraw != nullptr)
				state |= OMNISCIENT_NATIVE_LIFECYCLE_ACTIVE_BASEDRAW;
		}
	}

	return state;
}

int32_t OmniscientNative_IsReady(void)
{
	if (!g_isReady.load())
		return 0;
	if (!GeIsMainThread())
		return 0;
	const Bool allowDrawThreadFresh = g_allowDrawThreadFreshCapture.load();
	if (!allowDrawThreadFresh && !GeIsMainThreadAndNoDrawThread())
		return 0;
	BaseDocument* doc = GetActiveDocument();
	if (doc == nullptr)
		return 0;
	BaseDraw* baseDraw = ResolveActiveBaseDraw(doc);
	if (baseDraw == nullptr)
		return 0;
	return 1;
}

int32_t OmniscientNative_GetPerfCounter(int32_t counter_id, uint64_t* out_value)
{
	if (out_value == nullptr)
		return OMNISCIENT_NATIVE_CAPTURE_INVALID_ARGS;

    if (counter_id >= 12 && counter_id < 23)
    {
        *out_value = g_postPerf[counter_id - 12].load();
        return OMNISCIENT_NATIVE_CAPTURE_OK;
    }
    if (counter_id >= 32 && counter_id < 32 + static_cast<int>(omniscient::PostDrawSkip::count))
    {
        *out_value = g_postSkips[counter_id - 32].load();
        return OMNISCIENT_NATIVE_CAPTURE_OK;
    }
    if (counter_id >= 100 && counter_id < 165)
    {
        *out_value = g_postAgeHistogram[counter_id - 100].load();
        return OMNISCIENT_NATIVE_CAPTURE_OK;
    }
    if (counter_id >= 50 && counter_id < 72)
    {
        *out_value = g_readPerf[counter_id - 50].load();
        return OMNISCIENT_NATIVE_CAPTURE_OK;
    }
	switch (counter_id)
	{
		case OMNISCIENT_NATIVE_PERF_CACHE_COPY_ATTEMPTS:
			*out_value = g_perfCacheCopyAttempts.load();
			return OMNISCIENT_NATIVE_CAPTURE_OK;
		case OMNISCIENT_NATIVE_PERF_CACHE_COPY_HITS:
			*out_value = g_perfCacheCopyHits.load();
			return OMNISCIENT_NATIVE_CAPTURE_OK;
		case OMNISCIENT_NATIVE_PERF_CACHE_COPY_MISSES:
			*out_value = g_perfCacheCopyMisses.load();
			return OMNISCIENT_NATIVE_CAPTURE_OK;
		case OMNISCIENT_NATIVE_PERF_CACHE_COPY_BYTES:
			*out_value = g_perfCacheCopyBytes.load();
			return OMNISCIENT_NATIVE_CAPTURE_OK;
		case OMNISCIENT_NATIVE_PERF_CACHE_COPY_NS_TOTAL:
			*out_value = g_perfCacheCopyNsTotal.load();
			return OMNISCIENT_NATIVE_CAPTURE_OK;
		case OMNISCIENT_NATIVE_PERF_CACHE_PRESENCE_CHECKS:
			*out_value = g_perfCachePresenceChecks.load();
			return OMNISCIENT_NATIVE_CAPTURE_OK;
		case OMNISCIENT_NATIVE_PERF_CACHE_PRESENCE_HITS:
			*out_value = g_perfCachePresenceHits.load();
			return OMNISCIENT_NATIVE_CAPTURE_OK;
		case OMNISCIENT_NATIVE_PERF_CACHE_PUBLISH_UPDATES:
			*out_value = g_perfCachePublishUpdates.load();
			return OMNISCIENT_NATIVE_CAPTURE_OK;
		case OMNISCIENT_NATIVE_PERF_CACHE_PUBLISH_BYTES:
			*out_value = g_perfCachePublishBytes.load();
			return OMNISCIENT_NATIVE_CAPTURE_OK;
		case OMNISCIENT_NATIVE_PERF_CACHE_MUTEX_LOCK_ACQUIRES:
			*out_value = g_perfCacheMutexLockAcquires.load();
			return OMNISCIENT_NATIVE_CAPTURE_OK;
		case OMNISCIENT_NATIVE_PERF_CACHE_MUTEX_WAIT_NS_TOTAL:
			*out_value = g_perfCacheMutexWaitNsTotal.load();
			return OMNISCIENT_NATIVE_CAPTURE_OK;
		case OMNISCIENT_NATIVE_PERF_CACHE_MUTEX_HOLD_NS_TOTAL:
			*out_value = g_perfCacheMutexHoldNsTotal.load();
			return OMNISCIENT_NATIVE_CAPTURE_OK;
		default:
			return OMNISCIENT_NATIVE_CAPTURE_NOT_IMPLEMENTED;
	}
}

int32_t OmniscientNative_ResetPerfCounters(void)
{
	ResetPerfCounters();
	return OMNISCIENT_NATIVE_CAPTURE_OK;
}

int32_t OmniscientNative_SuspendCaptureForMs(int32_t duration_ms)
{
	const Int32 clampedDurationMs = std::max<Int32>(0, duration_ms);
	const uint64_t nowMs = MonotonicMilliseconds();
	g_captureSuspendedUntilTickMs.store(nowMs + static_cast<uint64_t>(clampedDurationMs));
	g_captureRequestTickMs.store(0);
	g_captureRequestSerial.store(0);
	g_drawCapturedRequestSerial.store(0);
	g_scenehookLastCacheAttemptTickMs.store(0);
	return OMNISCIENT_NATIVE_CAPTURE_OK;
}

int32_t OmniscientNative_ResetCaptureCache(void)
{
	{
		std::lock_guard<std::mutex> guard(g_captureCacheMutex);
		g_captureCacheRgba.clear();
		g_captureCachePose = CapturePose{};
	}
	{
		std::lock_guard<std::mutex> guard(g_poseMutex);
		g_drawPoses.clear();
	}
    if (g_postDrawEnabled.load())
    {
        std::lock_guard<std::mutex> guard(g_postDrawMutex);
        g_postDrawArm = {};
        g_captureDueDrawOwned = false;
        g_lastPostDraw = {};
        g_cachePostDrawSerial.store(0);
        g_lastPostDrawGeneration = 0;
        g_postDrawVerificationFailed.store(false);
        g_callbackGeneration.fetch_add(1);
        g_callbackExited.fetch_add(1); // reset invalidation is not a pending callback
    }
	return OMNISCIENT_NATIVE_CAPTURE_OK;
}

int32_t OmniscientNative_SetCaptureEnabled(int32_t enabled)
{
	const bool requested = enabled != 0;
	if (g_captureEnabled.exchange(requested) == requested)
		return OMNISCIENT_NATIVE_CAPTURE_OK;
	g_boundDocument = nullptr;
	g_boundView = nullptr;
	g_captureRequestTickMs.store(0);
	g_scenehookLastCacheAttemptTickMs.store(0);
	OmniscientNative_ResetCaptureCache();
	return OMNISCIENT_NATIVE_CAPTURE_OK;
}

int32_t OmniscientNative_SetPoseTelemetryEnabled(int32_t enabled)
{
	g_poseTelemetryEnabled.store(enabled != 0);
	return OMNISCIENT_NATIVE_CAPTURE_OK;
}

int32_t OmniscientNative_SnapshotCameraPose(double* matrices, uint64_t* identity)
{
	if (!g_poseTelemetryEnabled.load() || !g_isReady.load() || !GeIsMainThread()
		|| matrices == nullptr || identity == nullptr)
		return OMNISCIENT_NATIVE_CAPTURE_NOT_READY;
	BaseDocument* doc = GetActiveDocument();
	const CapturePose pose = ReadCameraPose(doc, doc ? doc->GetActiveBaseDraw() : nullptr, false);
	std::copy(pose.matrices, pose.matrices + 32, matrices);
	std::copy(pose.identity, pose.identity + 5, identity);
	return pose.identity[2] ? OMNISCIENT_NATIVE_CAPTURE_OK : OMNISCIENT_NATIVE_CAPTURE_NOT_READY;
}

int32_t OmniscientNative_CaptureViewportRGBAWithPose(
	int32_t width, int32_t height, int32_t stride_bytes, uint8_t* dst_rgba,
	int32_t dst_size_bytes, uint32_t flags, double* matrices, uint64_t* identity)
{
	if (matrices == nullptr || identity == nullptr)
		return OMNISCIENT_NATIVE_CAPTURE_INVALID_ARGS;
	g_copiedPose = CapturePose{};
	const int32_t rc = OmniscientNative_CaptureViewportRGBA(width, height, stride_bytes, dst_rgba, dst_size_bytes, flags);
	std::copy(g_copiedPose.matrices, g_copiedPose.matrices + 32, matrices);
	std::copy(g_copiedPose.identity, g_copiedPose.identity + 5, identity);
	return rc;
}

int32_t OmniscientNative_CaptureViewportRGBAWithPresentation(
    int32_t width, int32_t height, int32_t stride_bytes, uint8_t* dst_rgba,
    int32_t dst_size_bytes, uint32_t flags, double* matrices, uint64_t* identity,
    double* projection, uint64_t* acquisition)
{
    if (!matrices || !identity || !projection || !acquisition)
        return OMNISCIENT_NATIVE_CAPTURE_INVALID_ARGS;
    g_captureSource = 0;
    const int32_t rc = OmniscientNative_CaptureViewportRGBAWithPose(
        width, height, stride_bytes, dst_rgba, dst_size_bytes, flags, matrices, identity);
    std::copy(g_copiedPose.projection, g_copiedPose.projection + 18, projection);
    acquisition[0] = g_copiedPose.acquisitionId;
    acquisition[1] = g_copiedPose.acquisitionEpochNs;
    acquisition[2] = g_captureSource;
    acquisition[3] = reinterpret_cast<uintptr_t>(GetActiveDocument());
    return rc;
}

int32_t OmniscientNative_CaptureViewportRGBAWithDiagnostics(
    int32_t width, int32_t height, int32_t stride_bytes, uint8_t* dst_rgba,
    int32_t dst_size_bytes, uint32_t flags, double* matrices, uint64_t* identity,
    uint64_t* capture_diagnostics)
{
    if (capture_diagnostics == nullptr)
        return OMNISCIENT_NATIVE_CAPTURE_INVALID_ARGS;
    const bool telemetry = g_poseTelemetryEnabled.load();
    if (telemetry)
        g_captureSource = 0;
    const int32_t rc = OmniscientNative_CaptureViewportRGBAWithPose(
        width, height, stride_bytes, dst_rgba, dst_size_bytes, flags, matrices, identity);
    if (telemetry)
    {
        capture_diagnostics[0] = rc == OMNISCIENT_NATIVE_CAPTURE_OK ? g_captureSource : 0;
        capture_diagnostics[1] = rc == OMNISCIENT_NATIVE_CAPTURE_OK ? g_copiedPose.identity[3] : 0;
    }
    return rc;
}

int32_t OmniscientNative_ArmPostDrawPublish(void)
{
    if (!g_postDrawEnabled.load() || !GeIsMainThreadAndNoDrawThread())
        return OMNISCIENT_NATIVE_CAPTURE_NOT_READY;
    std::lock_guard<std::mutex> guard(g_postDrawMutex);
    g_captureDueDrawOwned = false;
    g_postDrawArm = {};
    g_deferredArmGeneration = g_callbackGeneration.load();
    g_postDrawArm.armNs = MonotonicNanoseconds();
    g_postDrawArm.armedRequest = g_captureRequestSerial.load() + 1;
    g_postDrawArm.armedDrawSerial = g_scenehookDrawSerial.load();
    g_postDrawArm.armedExecuteSerial = g_executeSerial.load();
    g_postDrawArm.armedView = g_lastPostDraw.lastView;
    return OMNISCIENT_NATIVE_CAPTURE_OK;
}

// Optional handoff: unlike the legacy arm, no previous completed draw is needed.
int32_t OmniscientNative_ArmCaptureDueDraw(int32_t enabled)
{
    if (!enabled)
    {
        if (!GeIsMainThreadAndNoDrawThread()) return OMNISCIENT_NATIVE_CAPTURE_NOT_READY;
        std::lock_guard<std::mutex> guard(g_postDrawMutex);
        g_postDrawArm = {};
        g_captureDueDrawOwned = false;
        return OMNISCIENT_NATIVE_CAPTURE_OK;
    }
    const int32_t rc = OmniscientNative_ArmPostDrawPublish();
    if (rc != OMNISCIENT_NATIVE_CAPTURE_OK) return rc;
    std::lock_guard<std::mutex> guard(g_postDrawMutex);
    BaseDocument* doc = GetActiveDocument();
    g_postDrawArm.armedView = reinterpret_cast<uintptr_t>(doc ? ResolveActiveBaseDraw(doc) : nullptr);
    if (!g_postDrawArm.armedView || !g_isReady.load() || !g_sceneHookRegistered.load() ||
        !g_scenehookDrawSyncEnabled.load() || IsCaptureSuspended(MonotonicMilliseconds()) ||
        CheckIsRunning(CHECKISRUNNING::VIEWDRAWING) || g_callbackGeneration.load() != g_callbackExited.load())
    {
        g_postDrawArm = {};
        return OMNISCIENT_NATIVE_CAPTURE_NOT_READY;
    }
    g_captureDueDrawOwned = true;
    return OMNISCIENT_NATIVE_CAPTURE_OK;
}

int32_t OmniscientNative_CaptureViewportRGBA(
	int32_t width,
	int32_t height,
	int32_t stride_bytes,
	uint8_t* dst_rgba,
	int32_t dst_size_bytes,
	uint32_t flags)
{
	if (width <= 0 || height <= 0 || stride_bytes < (width * 4) || dst_rgba == nullptr)
		return OMNISCIENT_NATIVE_CAPTURE_INVALID_ARGS;
	if (dst_size_bytes < (stride_bytes * height))
		return OMNISCIENT_NATIVE_CAPTURE_INVALID_ARGS;

	const UInt32 captureFlags = static_cast<UInt32>(flags);
    const uint64_t requestSerial = RecordCaptureRequest(width, height, captureFlags);
    if (g_postDrawEnabled.load())
    {
        const bool owned = g_captureDueDrawOwned;
        bool drew = false;
        const Bool published = TryPostDrawPublish(width, height, stride_bytes, dst_rgba, captureFlags, requestSerial, &drew);
        g_captureDueDrawOwned = false;
        if (published) return OMNISCIENT_NATIVE_CAPTURE_OK;
        // Python completes its ordinary draw before retrying the unarmed old path.
        if (owned && !drew) return OMNISCIENT_NATIVE_CAPTURE_DRAW_REQUIRED;
    }
	const uint64_t nowMs = MonotonicMilliseconds();
	const Bool captureSuspended = IsCaptureSuspended(nowMs);
	const uint64_t drawSerial = g_scenehookDrawSerial.load();
	const Bool requireMatchingDrawSerial = g_scenehookCacheRequireDrawSerial.load();
	const Bool preferFreshCapture = GeIsMainThreadAndNoDrawThread();
	const auto tryAnyCacheCopy = [&]() -> Bool
	{
		if (!g_sceneHookRegistered.load())
			return false;
		if (TryCopyCachedCaptureFrame(
			width,
			height,
			stride_bytes,
			dst_rgba,
			dst_size_bytes,
			captureFlags,
			drawSerial,
			true))
		{
			return true;
		}
		if (requireMatchingDrawSerial)
			return false;
		return TryCopyCachedCaptureFrame(
			width,
			height,
			stride_bytes,
			dst_rgba,
			dst_size_bytes,
			captureFlags,
			drawSerial,
			false);
	};
	Bool cachedFrameAvailable = false;
	if (g_sceneHookRegistered.load())
	{
		Bool cacheHit = false;
		if (preferFreshCapture)
		{
			cacheHit = HasCachedCaptureFrame(
				width,
				height,
				captureFlags,
				drawSerial,
				true) || (!requireMatchingDrawSerial && HasCachedCaptureFrame(
					width,
					height,
					captureFlags,
					drawSerial,
					false));
		}
		else
		{
			cacheHit = tryAnyCacheCopy();
		}
		if (cacheHit)
		{
			cachedFrameAvailable = true;
			if (preferFreshCapture && g_preferCachedCaptureOnMainThread.load() && tryAnyCacheCopy())
				return OMNISCIENT_NATIVE_CAPTURE_OK;
			const Int32 maxReuses = g_scenehookCacheMaxReuses.load();
			// When we are on the main thread with no draw thread active, we are in the
			// ideal context for a fresh GetViewportImage capture. Prefer direct capture
			// over returning a potentially stale cache — the SceneHook Execute cache
			// producer may not be running on the main thread (C4D 2026 expression threads)
			// so the cache might never get refreshed.
			if (!preferFreshCapture)
			{
				if (maxReuses <= 0)
				{
					g_scenehookCacheReuseCount.fetch_add(1);
					return OMNISCIENT_NATIVE_CAPTURE_OK;
				}
				const uint32_t currentReuses = g_scenehookCacheReuseCount.fetch_add(1) + 1u;
				if (currentReuses <= static_cast<uint32_t>(maxReuses))
					return OMNISCIENT_NATIVE_CAPTURE_OK;
			}
			// On main thread: fall through to fresh direct capture below.
			// The cached frame remains available as a fallback if direct capture fails.
		}
	}
	if (captureSuspended)
	{
		if (cachedFrameAvailable && tryAnyCacheCopy())
			return OMNISCIENT_NATIVE_CAPTURE_OK;
		return OMNISCIENT_NATIVE_CAPTURE_NOT_READY;
	}
	// Fresh capture requires lifecycle readiness and a legal thread context.
	// Cached-frame copies above are safe and can run even while drawing.
	if (!g_isReady.load())
	{
		if (cachedFrameAvailable && tryAnyCacheCopy())
			return OMNISCIENT_NATIVE_CAPTURE_OK;
		LogCaptureContextMissingOnce(OMNISCIENT_NATIVE_CAPTURE_NOT_READY);
		return OMNISCIENT_NATIVE_CAPTURE_NOT_READY;
	}
	if (!GeIsMainThread())
	{
		if (cachedFrameAvailable && tryAnyCacheCopy())
			return OMNISCIENT_NATIVE_CAPTURE_OK;
		return OMNISCIENT_NATIVE_CAPTURE_NOT_READY;
	}
	const Bool mainThreadNoDraw = GeIsMainThreadAndNoDrawThread();
	const Bool allowDrawThreadFresh = g_allowDrawThreadFreshCapture.load();
	if (!mainThreadNoDraw && !allowDrawThreadFresh)
	{
		if (cachedFrameAvailable && tryAnyCacheCopy())
			return OMNISCIENT_NATIVE_CAPTURE_OK;
		LogCaptureContextMissingOnce(OMNISCIENT_NATIVE_CAPTURE_NOT_READY);
		return OMNISCIENT_NATIVE_CAPTURE_NOT_READY;
	}
	if (!mainThreadNoDraw && allowDrawThreadFresh)
	{
		const Int32 minIntervalMs = g_drawThreadFreshCaptureIntervalMs.load();
		if (minIntervalMs > 0)
		{
			const uint64_t freshCaptureNowMs = MonotonicMilliseconds();
			const uint64_t lastCaptureMs = g_lastDrawThreadFreshCaptureTickMs.load();
			if (
				lastCaptureMs > 0
				&& freshCaptureNowMs >= lastCaptureMs
				&& (freshCaptureNowMs - lastCaptureMs) < static_cast<uint64_t>(minIntervalMs))
			{
				if (cachedFrameAvailable && tryAnyCacheCopy())
					return OMNISCIENT_NATIVE_CAPTURE_OK;
				return OMNISCIENT_NATIVE_CAPTURE_NOT_READY;
			}
		}
	}
	const Int32 postDrawGuardMs = g_directCapturePostDrawGuardMs.load();
	if (postDrawGuardMs > 0)
	{
		const uint64_t postDrawNowMs = MonotonicMilliseconds();
		const uint64_t lastDrawMs = g_lastDrawCallTickMs.load();
		if (
			lastDrawMs > 0
			&& postDrawNowMs >= lastDrawMs
			&& (postDrawNowMs - lastDrawMs) < static_cast<uint64_t>(postDrawGuardMs))
		{
			if (cachedFrameAvailable && tryAnyCacheCopy())
				return OMNISCIENT_NATIVE_CAPTURE_OK;
			return OMNISCIENT_NATIVE_CAPTURE_NOT_READY;
		}
	}

	BaseDocument* doc = GetActiveDocument();
	if (doc == nullptr)
	{
		if (cachedFrameAvailable && tryAnyCacheCopy())
			return OMNISCIENT_NATIVE_CAPTURE_OK;
		LogCaptureContextMissingOnce(OMNISCIENT_NATIVE_CAPTURE_NO_DOCUMENT);
		return OMNISCIENT_NATIVE_CAPTURE_NO_DOCUMENT;
	}

	BaseDraw* baseDraw = ResolveActiveBaseDraw(doc, captureFlags);
	if (baseDraw == nullptr)
	{
		if (cachedFrameAvailable && tryAnyCacheCopy())
			return OMNISCIENT_NATIVE_CAPTURE_OK;
		LogCaptureContextMissingOnce(OMNISCIENT_NATIVE_CAPTURE_NO_BASEDRAW);
		return OMNISCIENT_NATIVE_CAPTURE_NO_BASEDRAW;
	}

	Bool hasColor = false;
	if (!CaptureViewportImageRGBA(*baseDraw, width, height, dst_rgba, stride_bytes, captureFlags, &hasColor))
	{
		if (cachedFrameAvailable && tryAnyCacheCopy())
			return OMNISCIENT_NATIVE_CAPTURE_OK;
		return OMNISCIENT_NATIVE_CAPTURE_NO_IMAGE_REF;
	}
	if (!hasColor)
	{
		if (cachedFrameAvailable && tryAnyCacheCopy())
			return OMNISCIENT_NATIVE_CAPTURE_OK;
		return OMNISCIENT_NATIVE_CAPTURE_BLACK_FRAME;
	}
	if (!mainThreadNoDraw && allowDrawThreadFresh)
		g_lastDrawThreadFreshCaptureTickMs.store(MonotonicMilliseconds());
	if (g_sceneHookRegistered.load())
	{
		UpdateCachedCaptureFrame(width, height, stride_bytes, dst_rgba, captureFlags, drawSerial);
		g_scenehookCacheReuseCount.store(0u);
	}
	return OMNISCIENT_NATIVE_CAPTURE_OK;
}

// ---------------------------------------------------------------------------
// Offscreen BaseDraw experiment — render at arbitrary resolution without
// touching the user's visible viewport.
// ---------------------------------------------------------------------------
std::atomic<bool> g_offscreenCaptureInProgress{false};

// Suppress viewport chrome on a BaseDraw via its data container.
static void SuppressOverlays(BaseDraw& bd)
{
	BaseContainer* bc = bd.GetDataInstance();
	if (bc == nullptr)
		return;
	bc->SetBool(BASEDRAW_DISPLAYFILTER_GRID, false);
	bc->SetBool(BASEDRAW_DISPLAYFILTER_BASEGRID, false);
	bc->SetBool(BASEDRAW_DISPLAYFILTER_WORLDAXIS, false);
	bc->SetBool(BASEDRAW_DISPLAYFILTER_HORIZON, false);
	bc->SetBool(BASEDRAW_DISPLAYFILTER_HUD, false);
	bc->SetBool(BASEDRAW_DATA_SHOWSAFEFRAME, false);
	bc->SetBool(BASEDRAW_DATA_HQ_POST_EFFECTS, false);
	bc->SetInt32(BASEDRAW_DATA_VIEWPORT_CONTENT_SCALE,
		static_cast<Int32>(BASEDRAW_DATA_VIEWPORT_CONTENT_SCALE_1));
}

// Extract the active camera matrix and container from a document/basedraw.
static Bool ResolveCameraParams(BaseDocument* doc, BaseDraw* referenceBd,
	BaseContainer& outCamBc, Matrix& outCamMg, Float& outAspect)
{
	BaseObject* cam = nullptr;
	if (referenceBd != nullptr && referenceBd->HasCameraLink())
		cam = referenceBd->GetSceneCamera(doc);
	if (cam == nullptr)
		cam = referenceBd != nullptr ? referenceBd->GetEditorCamera() : nullptr;
	if (cam == nullptr)
		return false;

	outCamMg = cam->GetMg();
	BaseContainer* camData = cam->GetDataInstance();
	if (camData == nullptr)
		return false;
	outCamBc = *camData;  // deep copy
	outAspect = 1.0;
	return true;
}

int32_t OmniscientNative_CaptureOffscreenRGBA(
	int32_t width,
	int32_t height,
	int32_t stride_bytes,
	uint8_t* dst_rgba,
	int32_t dst_size_bytes,
	uint32_t flags,
	int32_t* out_diag_flags)
{
	if (width <= 0 || height <= 0 || stride_bytes < (width * 4) || dst_rgba == nullptr)
		return OMNISCIENT_NATIVE_CAPTURE_INVALID_ARGS;
	if (dst_size_bytes < (stride_bytes * height))
		return OMNISCIENT_NATIVE_CAPTURE_INVALID_ARGS;
	if (!g_isReady.load())
		return OMNISCIENT_NATIVE_CAPTURE_NOT_READY;

	// Seed the capture request so the SceneHook cache producer kicks in.
	RecordCaptureRequest(width, height, static_cast<UInt32>(flags));

	// Diagnostic flags returned to Python for logging.
	Int32 diagFlags = 0;
	const int DIAG_IS_OPENGL            = 0x04;
	const int DIAG_DRAWVIEWS_OK         = 0x08;
	const int DIAG_IMAGE_EXTRACTED      = 0x10;
	const int DIAG_HAS_COLOR            = 0x20;

	auto finish = [&](int32_t rc) -> int32_t
	{
		if (out_diag_flags != nullptr)
			*out_diag_flags = static_cast<int32_t>(diagFlags);
		return rc;
	};

	// ------------------------------------------------------------------
	// Read from the SceneHook cache which now stores center-cropped +
	// scaled frames (CaptureViewportImageRGBA handles the aspect-ratio
	// crop internally).  No direct GetViewportImage call here.
	// ------------------------------------------------------------------
	Int32 srcW = 0, srcH = 0;
	std::vector<uint8_t> srcBuf;

	{
		std::lock_guard<std::mutex> guard(g_captureCacheMutex);
		srcW = g_captureCacheWidth;
		srcH = g_captureCacheHeight;
		if (srcW <= 0 || srcH <= 0 || g_captureCacheRgba.empty())
			return finish(OMNISCIENT_NATIVE_CAPTURE_NOT_READY);

		diagFlags |= DIAG_IS_OPENGL | DIAG_DRAWVIEWS_OK | DIAG_IMAGE_EXTRACTED;

		// Copy the cache under the lock — it can be updated at any time.
		srcBuf = g_captureCacheRgba;
	}

	// Log dimensions on first success.
	static std::atomic<bool> loggedOnce{false};
	bool logExpected = false;
	if (loggedOnce.compare_exchange_strong(logExpected, true))
	{
		if (GeIsMainThread())
		{
			String msg = String("Omniscient offscreen capture: requested=")
				+ String::IntToString(width) + String("x") + String::IntToString(height)
				+ String(" cache=")
				+ String::IntToString(srcW) + String("x") + String::IntToString(srcH);
			GePrint(msg);
		}
	}

	const size_t srcStride = static_cast<size_t>(srcW) * 4;
	const size_t expectedSize = srcStride * static_cast<size_t>(srcH);
	if (srcBuf.size() < expectedSize)
		return finish(OMNISCIENT_NATIVE_CAPTURE_NO_IMAGE_REF);

	// Compute a center-crop region from the source that matches the
	// destination aspect ratio, then NN-scale that region into dst.
	const double dstAspect = static_cast<double>(width) / static_cast<double>(height);
	const double srcAspect = static_cast<double>(srcW) / static_cast<double>(srcH);

	Int32 cropX = 0, cropY = 0, cropW = srcW, cropH = srcH;
	if (srcAspect > dstAspect)
	{
		cropW = static_cast<Int32>(srcH * dstAspect);
		cropX = (srcW - cropW) / 2;
	}
	else if (srcAspect < dstAspect)
	{
		cropH = static_cast<Int32>(srcW / dstAspect);
		cropY = (srcH - cropH) / 2;
	}

	Bool hasColor = false;
	for (Int32 dy = 0; dy < height; ++dy)
	{
		const Int32 sy = cropY + static_cast<Int32>(
			(static_cast<int64_t>(dy) * cropH) / height);
		const uint8_t* srcRow = srcBuf.data() + (static_cast<size_t>(sy) * srcStride);
		uint8_t* dstRow = dst_rgba + (static_cast<size_t>(dy) * static_cast<size_t>(stride_bytes));

		for (Int32 dx = 0; dx < width; ++dx)
		{
			const Int32 sx = cropX + static_cast<Int32>(
				(static_cast<int64_t>(dx) * cropW) / width);
			const uint8_t* srcPx = srcRow + (static_cast<size_t>(sx) * 4);
			uint8_t* dstPx = dstRow + (static_cast<size_t>(dx) * 4);
			dstPx[0] = srcPx[0];
			dstPx[1] = srcPx[1];
			dstPx[2] = srcPx[2];
			dstPx[3] = srcPx[3];
			if (!hasColor && (srcPx[0] != 0 || srcPx[1] != 0 || srcPx[2] != 0))
				hasColor = true;
		}
	}

	if (hasColor)
		diagFlags |= DIAG_HAS_COLOR;

	if (!hasColor)
		return finish(OMNISCIENT_NATIVE_CAPTURE_BLACK_FRAME);
	return finish(OMNISCIENT_NATIVE_CAPTURE_OK);
}

}


cinema::Bool cinema::PluginStart()
{
	g_pluginStartCalled.store(true);
    const char* postDrawFlag = std::getenv("OMNISCIENT_C4D_POST_DRAW_PUBLISH");
    const bool post = !postDrawFlag || std::strcmp(postDrawFlag, "1") == 0;
    const char* deferred = std::getenv("OMNISCIENT_C4D_DEFERRED_READ_MS");
    const char* doubleRead = std::getenv("OMNISCIENT_C4D_DEFERRED_DOUBLE_READ");
    g_deferredDoubleRead = doubleRead && std::strcmp(doubleRead, "1") == 0;
    if (deferred)
    {
        char* end = nullptr;
        g_deferredReadMs = std::strtod(deferred, &end);
        if (end == deferred || *end || !std::isfinite(g_deferredReadMs) ||
            g_deferredReadMs < 0 || g_deferredReadMs > 20 || post)
        {
            GePrint(String("Omniscient: invalid deferred-read configuration (0..20; mutually exclusive with post-draw)."));
            return false;
        }
    }
    if (g_deferredDoubleRead && g_deferredReadMs != 0)
    {
        GePrint(String("Omniscient: deferred double read requires delta=0."));
        return false;
    }
    g_postDrawEnabled.store(post || g_deferredReadMs >= 0);
	const Bool drawSyncEnabled = ReadEnvBool(
		"OMNISCIENT_C4D_NATIVE_SCENEHOOK_DRAW_SYNC",
		ReadEnvBool("OMNISCIENT_C4D_NATIVE_SCENEHOOK_CACHE", true));
	g_scenehookDrawSyncEnabled.store(drawSyncEnabled);
	const Bool drawCaptureRequested = ReadEnvBool("OMNISCIENT_C4D_NATIVE_SCENEHOOK_DRAW_CAPTURE", false);
	// On macOS, a CFRunLoop timer on kCFRunLoopCommonModes provides viewport capture
	// during mouse-tracking (NSEventTrackingRunLoopMode) where SpecialEventAdd is blocked.
	// The timer fires on the main thread between draw cycles, so GetViewportImage is safe.
	g_scenehookDrawCaptureEnabled.store(drawCaptureRequested);
	if (drawCaptureRequested)
	{
		GePrint(String("Omniscient native boundary: continuous capture timer enabled."));
	}
	const Bool executeCaptureEnabled = ReadEnvBool(
		"OMNISCIENT_C4D_NATIVE_SCENEHOOK_EXEC_CAPTURE",
		true);
	g_scenehookExecuteCaptureEnabled.store(executeCaptureEnabled);
	if (!executeCaptureEnabled)
	{
		GePrint(String("Omniscient native boundary: scenehook execute cache refresh is disabled."));
	}
	g_preferCachedCaptureOnMainThread.store(ReadEnvBool("OMNISCIENT_C4D_NATIVE_PREFER_CACHE_CAPTURE", true));
	g_directCapturePostDrawGuardMs.store(ReadEnvInt("OMNISCIENT_C4D_NATIVE_DIRECT_CAPTURE_POST_DRAW_GUARD_MS", 20, 0));
	g_allowDrawThreadFreshCapture.store(ReadEnvBool("OMNISCIENT_C4D_NATIVE_ALLOW_DRAW_THREAD_CAPTURE", false));
	g_drawThreadFreshCaptureIntervalMs.store(ReadEnvInt("OMNISCIENT_C4D_NATIVE_DRAW_THREAD_CAPTURE_INTERVAL_MS", 50, 0));
	g_lastDrawThreadFreshCaptureTickMs.store(0);
	if (g_allowDrawThreadFreshCapture.load())
	{
		GePrint(
			String("Omniscient native boundary: draw-thread fresh capture is enabled (interval=")
			+ String::IntToString(g_drawThreadFreshCaptureIntervalMs.load())
			+ String(" ms)."));
	}
	else
	{
		GePrint(String("Omniscient native boundary: draw-thread fresh capture is disabled."));
	}
	g_scenehookCacheMaxReuses.store(ReadEnvInt("OMNISCIENT_C4D_NATIVE_CACHE_MAX_REUSE", 0, 0));
	const Bool requireDrawSerialRequested = ReadEnvBool("OMNISCIENT_C4D_NATIVE_CACHE_REQUIRE_DRAW_SERIAL", false);
	const Bool cacheRefreshProducerEnabled = bool(executeCaptureEnabled);
	if (requireDrawSerialRequested && !cacheRefreshProducerEnabled)
	{
		GePrint(String("Omniscient native boundary: OMNISCIENT_C4D_NATIVE_CACHE_REQUIRE_DRAW_SERIAL=1 is ignored while scenehook execute cache refresh is disabled."));
	}
	g_scenehookCacheRequireDrawSerial.store(requireDrawSerialRequested && cacheRefreshProducerEnabled);
	g_scenehookCacheReuseCount.store(0u);
	g_scenehookCaptureInProgress.store(false);
	g_scenehookCaptureIntervalMs.store(ReadEnvInt("OMNISCIENT_C4D_NATIVE_SCENEHOOK_CAPTURE_INTERVAL_MS", 16, 0));
	g_scenehookCaptureIdleMs.store(ReadEnvInt("OMNISCIENT_C4D_NATIVE_SCENEHOOK_CAPTURE_IDLE_MS", 1000, 0));
	g_scenehookLastCacheAttemptTickMs.store(0);
	g_captureRequestWidth.store(0);
	g_captureRequestHeight.store(0);
	g_captureRequestFlags.store(0u);
	g_captureRequestTickMs.store(0);
	g_captureRequestSerial.store(0);
	g_drawCapturedRequestSerial.store(0);
	ResetPerfCounters();

	const Bool commandRegistered = RegisterOmniscientNativeBoundary();
	const Bool sceneHookRegistered = RegisterOmniscientNativeBoundarySceneHook();
	g_commandRegistered.store(commandRegistered);
	g_sceneHookRegistered.store(sceneHookRegistered);
	if (!commandRegistered)
	{
		GePrint(String("Omniscient native boundary: RegisterCommandPlugin failed (plugin id 1063036)."));
		g_isReady.store(false);
		return false;
	}
	if (!sceneHookRegistered)
	{
		GePrint(String("Omniscient native boundary: Scene hook registration failed; falling back to direct capture path."));
	}
	GePrint(String("Omniscient native boundary: PluginStart completed and command registered."));
	g_isReady.store(true);

#ifdef __APPLE__
	// Install a GCD timer on the main queue so it fires even during macOS
	// mouse-tracking (NSEventTrackingRunLoopMode). This is the only way to
	// capture viewport frames while the user is panning/orbiting, because
	// SpecialEventAdd and CoreMessage callbacks are blocked in tracking mode.
	if (drawCaptureRequested)
	{
		const uint64_t intervalNs = static_cast<uint64_t>(
			std::max(8, static_cast<int>(g_scenehookCaptureIntervalMs.load()))) * 1000000ULL;
		dispatch_source_t timer = dispatch_source_create(
			DISPATCH_SOURCE_TYPE_TIMER, 0, 0, dispatch_get_main_queue());
		if (timer != nullptr)
		{
			dispatch_source_set_timer(timer,
				dispatch_time(DISPATCH_TIME_NOW, static_cast<int64_t>(intervalNs)),
				intervalNs,
				intervalNs / 10);
			dispatch_source_set_event_handler_f(timer, CaptureTimerFired);
			dispatch_resume(timer);
			g_captureDispatchTimer = timer;
			GePrint(
				String("Omniscient native boundary: GCD main-queue capture timer installed (interval=")
				+ String::IntToString(static_cast<Int32>(intervalNs / 1000000ULL))
				+ String(" ms)."));
		}
	}
#endif

	return true;
}

void cinema::PluginEnd()
{
#ifdef __APPLE__
	if (g_captureDispatchTimer != nullptr)
	{
		dispatch_source_cancel(g_captureDispatchTimer);
		dispatch_release(g_captureDispatchTimer);
		g_captureDispatchTimer = nullptr;
	}
#endif
	g_isReady.store(false);
	g_commandRegistered.store(false);
	g_sceneHookRegistered.store(false);
	g_scenehookDrawSerial.store(0);
	g_scenehookCacheReuseCount.store(0u);
	g_scenehookCacheRequireDrawSerial.store(false);
	g_scenehookDrawCaptureEnabled.store(false);
	g_scenehookExecuteCaptureEnabled.store(false);
	g_preferCachedCaptureOnMainThread.store(true);
	g_allowDrawThreadFreshCapture.store(false);
	g_directCapturePostDrawGuardMs.store(20);
	g_drawThreadFreshCaptureIntervalMs.store(50);
	g_lastDrawThreadFreshCaptureTickMs.store(0);
	g_scenehookCaptureInProgress.store(false);
	g_scenehookLastCacheAttemptTickMs.store(0);
	g_captureRequestWidth.store(0);
	g_captureRequestHeight.store(0);
	g_captureRequestFlags.store(0u);
	g_captureRequestTickMs.store(0);
	g_captureRequestSerial.store(0);
	g_drawCapturedRequestSerial.store(0);
	{
		std::lock_guard<std::mutex> guard(g_captureCacheMutex);
		g_captureCacheWidth = 0;
		g_captureCacheHeight = 0;
		g_captureCacheFlags = 0;
		g_captureCacheDrawSerial = 0;
		g_captureCacheRgba.clear();
	}
	{
		std::lock_guard<std::mutex> guard(g_offscreenCacheMutex);
		g_offscreenCacheWidth = 0;
		g_offscreenCacheHeight = 0;
		g_offscreenCacheRgba.clear();
	}
}

cinema::Bool cinema::PluginMessage(cinema::Int32 id, void* data)
{
	(void)data;
	switch (id)
	{
		case C4DPL_INIT_SYS:
		{
			g_initSysCalled.store(true);
			if (!cinema::g_resource.Init())
			{
				GePrint(String("Omniscient native boundary: resource init failed; continuing without resource bundle."));
			}
			return true;
		}
	}
	return false;
}
