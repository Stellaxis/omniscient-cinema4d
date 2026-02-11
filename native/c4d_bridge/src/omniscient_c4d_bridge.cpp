#include "c4d.h"
#include "c4d_plugin.h"
#include "c4d_resource.h"
#include "maxon/gfx_image.h"
#include "maxon/gfx_image_colorprofile.h"
#include "maxon/gfx_image_pixelformats.h"

#include "../../include/omniscient_native_bridge.h"

#include <algorithm>
#include <atomic>
#include <cctype>
#include <chrono>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <limits>
#include <mutex>
#include <vector>


namespace
{
using namespace cinema;

constexpr Int32 OMNISCIENT_NATIVE_BOUNDARY_PLUGIN_ID = 1063036;
constexpr Int32 OMNISCIENT_NATIVE_BOUNDARY_SCENEHOOK_ID = 1063037;
constexpr UInt32 OMNISCIENT_NATIVE_CAPTURE_FLAG_RENDER_WITHOUT_POST = (1u << 0);
constexpr UInt32 OMNISCIENT_NATIVE_CAPTURE_FLAG_ACTIVE_BASEDRAW_ONLY = (1u << 1);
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
std::atomic<Int32> g_scenehookCaptureIntervalMs{67};
std::atomic<Int32> g_scenehookCaptureIdleMs{1000};
std::atomic<uint64_t> g_scenehookLastCacheAttemptTickMs{0};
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

BaseDraw* ResolveActiveBaseDraw(BaseDocument* doc, UInt32 captureFlags = 0u)
{
	if (doc == nullptr)
		return nullptr;

	auto pickIfUsable = [](BaseDraw* candidate) -> BaseDraw*
	{
		if (candidate == nullptr)
			return nullptr;
		if (candidate->IsUvViewport())
			return nullptr;
		return candidate;
	};

	auto scoreCandidate = [](BaseDraw* candidate) -> Float
	{
		if (candidate == nullptr)
			return -1.0;
		if (candidate->GetEditorWindow() == nullptr)
			return -1.0;

		Float cl = 0.0;
		Float ct = 0.0;
		Float cr = 0.0;
		Float cb = 0.0;
		Float windowScale = 1.0;
		const Int32 frameOk = candidate->GetFrameScreen(&cl, &ct, &cr, &cb, &windowScale);
		if (frameOk == 0)
			return -1.0;

		const Float width = cr - cl;
		const Float height = cb - ct;
		if (width <= 1.0 || height <= 1.0)
			return -1.0;
		return width * height;
	};

	BaseDraw* activeBaseDraw = pickIfUsable(doc->GetActiveBaseDraw());
	if ((captureFlags & OMNISCIENT_NATIVE_CAPTURE_FLAG_ACTIVE_BASEDRAW_ONLY) != 0u)
		return activeBaseDraw;
	Float bestScore = scoreCandidate(activeBaseDraw);
	BaseDraw* bestBaseDraw = activeBaseDraw;

	const Int32 drawCount = doc->GetBaseDrawCount();
	for (Int32 idx = 0; idx < drawCount; ++idx)
	{
		BaseDraw* candidate = pickIfUsable(doc->GetBaseDraw(idx));
		if (candidate == nullptr)
			continue;

		const Float candidateScore = scoreCandidate(candidate);
		if (candidateScore > bestScore)
		{
			bestScore = candidateScore;
			bestBaseDraw = candidate;
		}
		else if (bestBaseDraw == nullptr)
		{
			bestBaseDraw = candidate;
		}
	}

	if (bestBaseDraw != nullptr)
		return bestBaseDraw;

	BaseDraw* renderBaseDraw = pickIfUsable(doc->GetRenderBaseDraw());
	if (renderBaseDraw != nullptr)
		return renderBaseDraw;

	return nullptr;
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
	if (dstRgba == nullptr || targetWidth <= 0 || targetHeight <= 0 || dstStrideBytes < (targetWidth * 4))
		return false;

	maxon::ImageRef viewportImage;
	if ((captureFlags & OMNISCIENT_NATIVE_CAPTURE_FLAG_RENDER_WITHOUT_POST) != 0u)
	{
		baseDraw.RenderViewportWithoutPostEffects(viewportImage, maxon::ColorProfile());
	}
	else
	{
		baseDraw.GetViewportImage(viewportImage);
	}
	if (viewportImage == nullptr)
	{
		// Fallback path to improve robustness across host versions.
		baseDraw.GetViewportImage(viewportImage);
	}
	if (viewportImage == nullptr)
		return false;

	const Int srcWidth = viewportImage.GetWidth();
	const Int srcHeight = viewportImage.GetHeight();
	if (srcWidth <= 0 || srcHeight <= 0)
		return false;
	if (srcWidth > std::numeric_limits<Int32>::max() || srcHeight > std::numeric_limits<Int32>::max())
		return false;
	const Int32 srcWidth32 = static_cast<Int32>(srcWidth);
	const Int32 srcHeight32 = static_cast<Int32>(srcHeight);

	const maxon::PixelFormat rgba8Format = maxon::PixelFormats::RGBA::U8();
	const auto getPixelResult = viewportImage.GetPixelHandler(
		rgba8Format,
		rgba8Format.GetChannelOffsets(),
		maxon::ColorProfile(),
		maxon::GETPIXELHANDLERFLAGS::NONE,
		nullptr);
	if (getPixelResult == maxon::FAILED)
		return false;
	auto& getPixel = getPixelResult.GetValue();

	maxon::BaseArray<UChar> sourceRow;
	const Int sourceRowBytes = srcWidth * 4;
	if (sourceRowBytes <= 0)
		return false;
	if (sourceRow.Resize(sourceRowBytes) == maxon::FAILED)
		return false;
	if (sourceRow.IsEmpty())
		return false;

	maxon::PixelMutableBuffer sourceRowBuffer(sourceRow.GetFirst(), rgba8Format.GetBitsPerPixel());
	std::vector<Int32> sourceXByOutputX(static_cast<size_t>(targetWidth), 0);
	if (sourceXByOutputX.empty())
		return false;
	for (Int32 x = 0; x < targetWidth; ++x)
	{
		Int32 sourceX = (x * srcWidth32) / targetWidth;
		if (sourceX < 0)
			sourceX = 0;
		if (sourceX >= srcWidth32)
			sourceX = srcWidth32 - 1;
		sourceXByOutputX[static_cast<size_t>(x)] = sourceX;
	}

	Int32 lastSourceY = -1;
	Bool hasColor = false;
	for (Int32 y = 0; y < targetHeight; ++y)
	{
		Int32 sourceY = (y * srcHeight32) / targetHeight;
		if (sourceY < 0)
			sourceY = 0;
		if (sourceY >= srcHeight32)
			sourceY = srcHeight32 - 1;
		if (sourceY != lastSourceY)
		{
			const auto pixelResult = getPixel.GetPixel(
				maxon::ImagePos(0, static_cast<Int>(sourceY), srcWidth),
				sourceRowBuffer,
				maxon::GETPIXELFLAGS::NONE);
			if (pixelResult == maxon::FAILED)
				return false;
			lastSourceY = sourceY;
		}

		uint8_t* dstRow = dstRgba + (static_cast<size_t>(y) * static_cast<size_t>(dstStrideBytes));
		std::memset(dstRow, 0, static_cast<size_t>(dstStrideBytes));
		const uint8_t* srcRow = sourceRow.GetFirst();
		for (Int32 x = 0; x < targetWidth; ++x)
		{
			const Int32 sourceX = sourceXByOutputX[static_cast<size_t>(x)];
			const Int32 srcOffset = sourceX * 4;
			const Int32 dstOffset = x * 4;
			dstRow[dstOffset + 0] = srcRow[srcOffset + 0];
			dstRow[dstOffset + 1] = srcRow[srcOffset + 1];
			dstRow[dstOffset + 2] = srcRow[srcOffset + 2];
			dstRow[dstOffset + 3] = srcRow[srcOffset + 3];
			if (dstRow[dstOffset + 0] != 0 || dstRow[dstOffset + 1] != 0 || dstRow[dstOffset + 2] != 0)
				hasColor = true;
		}
	}

	if (outHasColor != nullptr)
		*outHasColor = hasColor;
	return true;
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

	std::lock_guard<std::mutex> guard(g_captureCacheMutex);
	if (g_captureCacheWidth != width || g_captureCacheHeight != height)
		return false;
	if (g_captureCacheFlags != flags)
		return false;
	if (requireMatchingDrawSerial && g_captureCacheDrawSerial != drawSerial)
		return false;
	const size_t expectedSize = static_cast<size_t>(width) * static_cast<size_t>(height) * 4u;
	if (g_captureCacheRgba.size() != expectedSize)
		return false;

	const Int32 copyStride = width * 4;
	for (Int32 y = 0; y < height; ++y)
	{
		const uint8_t* src = g_captureCacheRgba.data() + (static_cast<size_t>(y) * static_cast<size_t>(copyStride));
		uint8_t* dst = dstRgba + (static_cast<size_t>(y) * static_cast<size_t>(strideBytes));
		std::memcpy(dst, src, static_cast<size_t>(copyStride));
	}
	return true;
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
	std::vector<uint8_t> rgba(expectedSize, 0u);
	const Int32 copyStride = width * 4;
	for (Int32 y = 0; y < height; ++y)
	{
		const uint8_t* src = srcRgba + (static_cast<size_t>(y) * static_cast<size_t>(strideBytes));
		uint8_t* dst = rgba.data() + (static_cast<size_t>(y) * static_cast<size_t>(copyStride));
		std::memcpy(dst, src, static_cast<size_t>(copyStride));
	}
	std::lock_guard<std::mutex> guard(g_captureCacheMutex);
	g_captureCacheWidth = width;
	g_captureCacheHeight = height;
	g_captureCacheFlags = flags;
	g_captureCacheDrawSerial = drawSerial;
	g_captureCacheRgba.swap(rgba);
}

Bool UpdateSceneHookCacheFromDraw(BaseDocument* doc, BaseDraw* bd, uint64_t drawSerial)
{
	if (!g_scenehookDrawSyncEnabled.load())
		return false;
	if (!g_scenehookExecuteCaptureEnabled.load())
		return false;
	// Never refresh the cache from draw-thread context. Pulling viewport pixels while
	// the draw thread is active can re-enter C4D draw internals and deadlock/freeze.
	if (!GeIsMainThreadAndNoDrawThread())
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

	const Int32 width = g_captureRequestWidth.load();
	const Int32 height = g_captureRequestHeight.load();
	if (width <= 0 || height <= 0)
		return false;

	const uint64_t nowMs = MonotonicMilliseconds();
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
		BaseDraw* activeBaseDraw = doc->GetActiveBaseDraw();
		if (activeBaseDraw != nullptr && activeBaseDraw != bd)
			return false;
	}

	bool expected = false;
	if (!g_scenehookCaptureInProgress.compare_exchange_strong(expected, true))
		return false;

	const Int32 strideBytes = width * 4;
	const size_t rgbaSize = static_cast<size_t>(width) * static_cast<size_t>(height) * 4u;
	std::vector<uint8_t> rgba(rgbaSize, 0u);
	if (rgba.empty())
	{
		g_scenehookCaptureInProgress.store(false);
		return false;
	}

	Bool hasColor = false;
	if (!CaptureViewportImageRGBA(*bd, width, height, rgba.data(), strideBytes, captureFlags, &hasColor))
	{
		g_scenehookCaptureInProgress.store(false);
		return false;
	}
	if (!hasColor)
	{
		g_scenehookCaptureInProgress.store(false);
		return false;
	}

	UpdateCachedCaptureFrame(width, height, strideBytes, rgba.data(), captureFlags, drawSerial);
	g_scenehookCacheReuseCount.store(0u);
	g_drawCapturedRequestSerial.store(requestSerial);
	g_scenehookCaptureInProgress.store(false);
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

	virtual EXECUTIONRESULT Execute(
		BaseSceneHook* node,
		BaseDocument* doc,
		BaseThread* bt,
		Int32 priority,
		EXECUTIONFLAGS flags) override
	{
		(void)node;
		(void)bt;
		(void)priority;
		(void)flags;
		if (
			g_scenehookDrawSyncEnabled.load()
			&& g_scenehookExecuteCaptureEnabled.load()
			&& GeIsMainThreadAndNoDrawThread()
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

	virtual Bool Draw(BaseSceneHook* node, BaseDocument* doc, BaseDraw* bd, BaseDrawHelp* bh, BaseThread* bt, SCENEHOOKDRAW flags) override
	{
		(void)node;
		(void)doc;
		(void)bd;
		(void)bh;
		(void)bt;
		(void)flags;
		if (g_scenehookDrawSyncEnabled.load())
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
	if (!GeIsMainThreadAndNoDrawThread())
		return 0;
	BaseDocument* doc = GetActiveDocument();
	if (doc == nullptr)
		return 0;
	BaseDraw* baseDraw = ResolveActiveBaseDraw(doc);
	if (baseDraw == nullptr)
		return 0;
	return 1;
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
	RecordCaptureRequest(width, height, captureFlags);
	const uint64_t drawSerial = g_scenehookDrawSerial.load();
	const Bool requireMatchingDrawSerial = g_scenehookCacheRequireDrawSerial.load();
	const auto tryRelaxedCacheCopy = [&]() -> Bool
	{
		if (requireMatchingDrawSerial)
			return false;
		if (!g_sceneHookRegistered.load())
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
		const Bool cacheHit = TryCopyCachedCaptureFrame(
			width,
			height,
			stride_bytes,
			dst_rgba,
			dst_size_bytes,
			captureFlags,
			drawSerial,
			true) || (!requireMatchingDrawSerial && TryCopyCachedCaptureFrame(
				width,
				height,
				stride_bytes,
				dst_rgba,
				dst_size_bytes,
				captureFlags,
				drawSerial,
				false));
		if (cacheHit)
		{
			cachedFrameAvailable = true;
			const Int32 maxReuses = g_scenehookCacheMaxReuses.load();
			if (maxReuses <= 0)
			{
				g_scenehookCacheReuseCount.fetch_add(1);
				return OMNISCIENT_NATIVE_CAPTURE_OK;
			}
			const uint32_t currentReuses = g_scenehookCacheReuseCount.fetch_add(1) + 1u;
			if (currentReuses <= static_cast<uint32_t>(maxReuses))
				return OMNISCIENT_NATIVE_CAPTURE_OK;
		}
	}
	// Fresh capture requires lifecycle readiness and a legal thread context.
	// Cached-frame copies above are safe and can run even while drawing.
	if (!g_isReady.load())
	{
		if (cachedFrameAvailable)
			return OMNISCIENT_NATIVE_CAPTURE_OK;
		if (tryRelaxedCacheCopy())
			return OMNISCIENT_NATIVE_CAPTURE_OK;
		LogCaptureContextMissingOnce(OMNISCIENT_NATIVE_CAPTURE_NOT_READY);
		return OMNISCIENT_NATIVE_CAPTURE_NOT_READY;
	}
	if (!GeIsMainThread())
	{
		if (cachedFrameAvailable)
			return OMNISCIENT_NATIVE_CAPTURE_OK;
		if (tryRelaxedCacheCopy())
			return OMNISCIENT_NATIVE_CAPTURE_OK;
		LogCaptureContextMissingOnce(OMNISCIENT_NATIVE_CAPTURE_NOT_READY);
		return OMNISCIENT_NATIVE_CAPTURE_NOT_READY;
	}
	const Bool mainThreadNoDraw = GeIsMainThreadAndNoDrawThread();
	if (!mainThreadNoDraw && !g_allowDrawThreadFreshCapture.load())
	{
		if (cachedFrameAvailable)
			return OMNISCIENT_NATIVE_CAPTURE_OK;
		if (tryRelaxedCacheCopy())
			return OMNISCIENT_NATIVE_CAPTURE_OK;
		LogCaptureContextMissingOnce(OMNISCIENT_NATIVE_CAPTURE_NOT_READY);
		return OMNISCIENT_NATIVE_CAPTURE_NOT_READY;
	}

	BaseDocument* doc = GetActiveDocument();
	if (doc == nullptr)
	{
		if (cachedFrameAvailable)
			return OMNISCIENT_NATIVE_CAPTURE_OK;
		if (tryRelaxedCacheCopy())
			return OMNISCIENT_NATIVE_CAPTURE_OK;
		LogCaptureContextMissingOnce(OMNISCIENT_NATIVE_CAPTURE_NO_DOCUMENT);
		return OMNISCIENT_NATIVE_CAPTURE_NO_DOCUMENT;
	}

	BaseDraw* baseDraw = ResolveActiveBaseDraw(doc, captureFlags);
	if (baseDraw == nullptr)
	{
		if (cachedFrameAvailable)
			return OMNISCIENT_NATIVE_CAPTURE_OK;
		if (tryRelaxedCacheCopy())
			return OMNISCIENT_NATIVE_CAPTURE_OK;
		LogCaptureContextMissingOnce(OMNISCIENT_NATIVE_CAPTURE_NO_BASEDRAW);
		return OMNISCIENT_NATIVE_CAPTURE_NO_BASEDRAW;
	}

	Bool hasColor = false;
	if (!CaptureViewportImageRGBA(*baseDraw, width, height, dst_rgba, stride_bytes, captureFlags, &hasColor))
	{
		if (cachedFrameAvailable)
			return OMNISCIENT_NATIVE_CAPTURE_OK;
		if (tryRelaxedCacheCopy())
			return OMNISCIENT_NATIVE_CAPTURE_OK;
		return OMNISCIENT_NATIVE_CAPTURE_NO_IMAGE_REF;
	}
	if (!hasColor)
	{
		if (cachedFrameAvailable)
			return OMNISCIENT_NATIVE_CAPTURE_OK;
		if (tryRelaxedCacheCopy())
			return OMNISCIENT_NATIVE_CAPTURE_OK;
		return OMNISCIENT_NATIVE_CAPTURE_BLACK_FRAME;
	}
	if (g_sceneHookRegistered.load())
	{
		UpdateCachedCaptureFrame(width, height, stride_bytes, dst_rgba, captureFlags, drawSerial);
		g_scenehookCacheReuseCount.store(0u);
	}
	return OMNISCIENT_NATIVE_CAPTURE_OK;
}
}


cinema::Bool cinema::PluginStart()
{
	g_pluginStartCalled.store(true);
	const Bool drawSyncEnabled = ReadEnvBool(
		"OMNISCIENT_C4D_NATIVE_SCENEHOOK_DRAW_SYNC",
		ReadEnvBool("OMNISCIENT_C4D_NATIVE_SCENEHOOK_CACHE", true));
	g_scenehookDrawSyncEnabled.store(drawSyncEnabled);
	const Bool drawCaptureRequested = ReadEnvBool("OMNISCIENT_C4D_NATIVE_SCENEHOOK_DRAW_CAPTURE", false);
	// Draw-thread capture is intentionally disabled for stability.
	g_scenehookDrawCaptureEnabled.store(false);
	if (drawCaptureRequested)
	{
		GePrint(String("Omniscient native boundary: OMNISCIENT_C4D_NATIVE_SCENEHOOK_DRAW_CAPTURE=1 is ignored for stability; cache refresh runs in safe main-thread/no-draw context only."));
	}
	const Bool executeCaptureEnabled = ReadEnvBool(
		"OMNISCIENT_C4D_NATIVE_SCENEHOOK_EXEC_CAPTURE",
		false);
	g_scenehookExecuteCaptureEnabled.store(executeCaptureEnabled);
	if (!executeCaptureEnabled)
	{
		GePrint(String("Omniscient native boundary: scenehook execute cache refresh is disabled (default stability mode)."));
	}
	g_allowDrawThreadFreshCapture.store(ReadEnvBool("OMNISCIENT_C4D_NATIVE_ALLOW_DRAW_THREAD_CAPTURE", false));
	g_scenehookCacheMaxReuses.store(ReadEnvInt("OMNISCIENT_C4D_NATIVE_CACHE_MAX_REUSE", 8, 0));
	const Bool requireDrawSerialRequested = ReadEnvBool("OMNISCIENT_C4D_NATIVE_CACHE_REQUIRE_DRAW_SERIAL", false);
	if (requireDrawSerialRequested && !executeCaptureEnabled)
	{
		GePrint(String("Omniscient native boundary: OMNISCIENT_C4D_NATIVE_CACHE_REQUIRE_DRAW_SERIAL=1 is ignored while scenehook execute cache refresh is disabled."));
	}
	g_scenehookCacheRequireDrawSerial.store(requireDrawSerialRequested && executeCaptureEnabled);
	g_scenehookCacheReuseCount.store(0u);
	g_scenehookCaptureInProgress.store(false);
	g_scenehookCaptureIntervalMs.store(ReadEnvInt("OMNISCIENT_C4D_NATIVE_SCENEHOOK_CAPTURE_INTERVAL_MS", 67, 0));
	g_scenehookCaptureIdleMs.store(ReadEnvInt("OMNISCIENT_C4D_NATIVE_SCENEHOOK_CAPTURE_IDLE_MS", 1000, 0));
	g_scenehookLastCacheAttemptTickMs.store(0);
	g_captureRequestWidth.store(0);
	g_captureRequestHeight.store(0);
	g_captureRequestFlags.store(0u);
	g_captureRequestTickMs.store(0);
	g_captureRequestSerial.store(0);
	g_drawCapturedRequestSerial.store(0);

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
	return true;
}

void cinema::PluginEnd()
{
	g_isReady.store(false);
	g_commandRegistered.store(false);
	g_sceneHookRegistered.store(false);
	g_scenehookDrawSerial.store(0);
	g_scenehookCacheReuseCount.store(0u);
	g_scenehookCacheRequireDrawSerial.store(false);
	g_scenehookDrawCaptureEnabled.store(false);
	g_scenehookExecuteCaptureEnabled.store(false);
	g_allowDrawThreadFreshCapture.store(false);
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
