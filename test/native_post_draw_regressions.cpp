// Execute the production function bodies against a deterministic fake host.
// No SDK/renderer is needed to reproduce admission and request scheduling.
#include "post_draw_gate.h"
#include <algorithm>
#include <array>
#include <atomic>
#include <cassert>
#include <chrono>
#include <cstring>
#include <iostream>
#include <mutex>
#include <string>
#include <vector>
using Bool = bool;
using Int32 = int32_t;
using UInt32 = uint32_t;
enum class CHECKISRUNNING { VIEWDRAWING };
enum class SCENEHOOKDRAW { DRAW_PASS, DRAW_PASS_AFTER_CLEAR, HIGHLIGHT };
enum class DRAWFLAGS { NO_THREAD=1, NO_ANIMATION=256, ONLY_BASEDRAW=4194304, FORCEFULLREDRAW=32768 };
DRAWFLAGS operator|(DRAWFLAGS a, DRAWFLAGS b) { return DRAWFLAGS(int(a) | int(b)); }
struct BaseSceneHook {}; struct BaseDrawHelp {}; struct BaseThread {};
struct BaseDraw { bool IsUvViewport() { return false; } } viewA, viewB;
struct BaseDocument { BaseDraw* view = &viewA; BaseDraw* GetActiveBaseDraw() { return view; } } document;
struct CapturePose { uint64_t identity[5] = {}; } g_copiedPose, g_captureCachePose;
std::atomic<bool> g_scenehookDrawSyncEnabled{true}, g_scenehookExecuteCaptureEnabled{true},
    g_postDrawEnabled{true}, g_poseTelemetryEnabled{true}, g_scenehookCaptureInProgress{false},
    g_isReady{true}, g_sceneHookRegistered{true}, g_postDrawVerificationFailed{false};
std::atomic<uint64_t> g_cachePostDrawSerial{1}, g_captureRequestSerial{2},
    g_drawCapturedRequestSerial{1}, g_captureRequestTickMs{1}, g_scenehookLastCacheAttemptTickMs{0},
    g_scenehookDrawSerial{1}, g_executeSerial{1}, g_callbackGeneration{1}, g_callbackExited{1};
uint64_t g_lastPostDrawGeneration=1, g_captureSource=0;
std::atomic<Int32> g_captureRequestWidth{2}, g_captureRequestHeight{2},
    g_scenehookCaptureIdleMs{1000}, g_scenehookCaptureIntervalMs{0};
std::atomic<UInt32> g_captureRequestFlags{0}, g_scenehookCacheReuseCount{0};
constexpr UInt32 OMNISCIENT_NATIVE_CAPTURE_FLAG_RENDER_WITHOUT_POST=1,
    OMNISCIENT_NATIVE_CAPTURE_FLAG_ACTIVE_BASEDRAW_ONLY=2;
std::mutex g_captureCacheMutex, g_postDrawMutex;
using TimedCacheMutexLock = std::lock_guard<std::mutex>;
std::vector<uint8_t> g_captureCacheRgba(16, 7);
Int32 g_captureCacheWidth=2, g_captureCacheHeight=2;
UInt32 g_captureCacheFlags=0;
uint64_t g_captureCacheDrawSerial=1;
std::array<std::atomic<uint64_t>, 11> g_postPerf{};
std::array<std::atomic<uint64_t>, 22> g_readPerf{};
double g_deferredReadMs = -1;
bool g_deferredDoubleRead = false;
uint64_t g_deferredArmGeneration=0;
int g_readPoint=0;
uint64_t EpochNanoseconds() { return 100000000; }
std::array<std::atomic<uint64_t>, static_cast<size_t>(omniscient::PostDrawSkip::count)> g_postSkips{};
std::array<std::atomic<uint64_t>, 65> g_postAgeHistogram{};
omniscient::PostDrawGate g_lastPostDraw, g_postDrawArm;
bool g_captureDueDrawOwned = false, g_captureDueDrawInProgress = false;
constexpr int OMNISCIENT_NATIVE_CAPTURE_OK=0, OMNISCIENT_NATIVE_CAPTURE_NOT_READY=-11,
    OMNISCIENT_NATIVE_CAPTURE_INVALID_ARGS=-22, OMNISCIENT_NATIVE_CAPTURE_DRAW_REQUIRED=-103;
int oldCaptures=0;
uint64_t RecordCaptureRequest(Int32 w, Int32 h, UInt32 flags) {
    g_captureRequestWidth=w; g_captureRequestHeight=h; g_captureRequestFlags=flags;
    return ++g_captureRequestSerial;
}
struct CallbackExit { ~CallbackExit() { ++g_callbackExited; } };
bool suspended=false, drawing=false, drawSucceeds=true, sampleEqual=true, injectPending=false, completedHighlight=false;
int reads=0, draws=0, stops=0;
uint64_t MonotonicNanoseconds() { return 4000000; }
uint64_t MonotonicMilliseconds() { return 4; }
bool IsCaptureSuspended(uint64_t) { return suspended; }
bool GeIsMainThread() { return true; }
bool GeIsMainThreadAndNoDrawThread() { return true; }
bool CheckIsRunning(CHECKISRUNNING) { return drawing; }
BaseDocument* GetActiveDocument() { return &document; }
BaseDraw* ResolveActiveBaseDraw(BaseDocument* doc, UInt32 = 0) { return doc->view; }
void StopDrawViewsThread() { ++stops; }
Bool CaptureViewportImageRGBA(BaseDraw& bd, Int32 w, Int32 h, uint8_t* dst, Int32, UInt32, Bool* color)
{
    assert(!drawing);
    ++reads;
    if (g_readPoint==1 && g_deferredDoubleRead) { ++reads; ++g_postPerf[4]; }
    g_copiedPose.identity[3]=90000000;
    g_readPerf[9]=EpochNanoseconds();
    std::fill(dst, dst + w*h*4, sampleEqual ? 7 : 9);
    *color=true;
    g_copiedPose.identity[0]=reinterpret_cast<uintptr_t>(&document);
    g_copiedPose.identity[1]=reinterpret_cast<uintptr_t>(&bd);
    if (injectPending) ++g_callbackGeneration;
    return true;
}
void UpdateCachedCaptureFrame(Int32, Int32, Int32, const uint8_t*, UInt32, uint64_t) {}
void UpdateCachedCaptureFrameOwned(Int32, Int32, UInt32, uint64_t, std::vector<uint8_t>&&) {}
Bool UpdateSceneHookCacheFromDraw(BaseDocument*, BaseDraw*, uint64_t);
Bool DrawViews(DRAWFLAGS flags, BaseDraw* bd)
{
    assert((int(flags) & (1 << 3)) == 0); // no PRIVATE_NO_WAIT_GL_FINISHED bit
    if (g_captureDueDrawOwned)
        assert(int(flags)==(1 | 256 | 4194304));
    ++draws;
    if (!drawSucceeds) return false;
    if (g_captureDueDrawOwned) UpdateSceneHookCacheFromDraw(&document, bd, g_scenehookDrawSerial);
    ++g_scenehookDrawSerial; ++g_callbackGeneration; ++g_callbackExited;
    g_lastPostDrawGeneration=g_callbackGeneration;
    g_lastPostDraw.lastDrawSerial=g_scenehookDrawSerial;
    g_lastPostDraw.drawExecuteSerial=g_executeSerial;
    g_lastPostDraw.drawNs=MonotonicNanoseconds();
    g_lastPostDraw.lastView=reinterpret_cast<uintptr_t>(bd);
    if (completedHighlight) { ++g_callbackGeneration; ++g_callbackExited; }
    return true;
}
#include "bridge_under_test.h"
void reset()
{
    suspended=drawing=injectPending=completedHighlight=false; drawSucceeds=sampleEqual=true;
    g_deferredReadMs=-1; g_deferredDoubleRead=false;
    reads=draws=stops=oldCaptures=0; g_captureDueDrawOwned=g_captureDueDrawInProgress=false; g_postDrawEnabled=true; g_postDrawVerificationFailed=false;
    g_captureRequestSerial=2; g_drawCapturedRequestSerial=1;
    g_captureRequestWidth=g_captureRequestHeight=2; g_captureRequestFlags=0;
    g_captureCacheWidth=g_captureCacheHeight=2; g_captureCacheFlags=0;
    g_cachePostDrawSerial=g_captureCacheDrawSerial=g_scenehookDrawSerial=1;
    g_executeSerial=g_callbackGeneration=g_callbackExited=1; g_lastPostDrawGeneration=1;
    g_scenehookLastCacheAttemptTickMs=0; g_scenehookCaptureInProgress=false;
    document.view=&viewA;
    g_captureCachePose.identity[0]=reinterpret_cast<uintptr_t>(&document);
    g_captureCachePose.identity[1]=reinterpret_cast<uintptr_t>(&viewA);
    for (auto& x:g_postPerf) x=0;
    g_postPerf[6]=9; // the reviewer's every-tenth-skip reproduction
    g_lastPostDraw={};
    g_lastPostDraw.lastDrawSerial=1; g_lastPostDraw.drawExecuteSerial=1;
    g_lastPostDraw.lastDrawMain=true; g_lastPostDraw.drawNs=3000000;
    g_lastPostDraw.lastView=reinterpret_cast<uintptr_t>(&viewA);
    g_postDrawArm={}; g_postDrawArm.armNs=3000000; g_postDrawArm.armedRequest=2;
    g_postDrawArm.armedDrawSerial=1; g_postDrawArm.armedExecuteSerial=1;
    g_postDrawArm.armedView=reinterpret_cast<uintptr_t>(&viewA);
}
int main(int argc, char** argv)
{
    assert(argc==2);
    const std::string test=argv[1]; reset();
    uint8_t pixels[16]={};
    if (test=="suspension")
    {
        suspended=true; g_captureRequestSerial=0; g_captureRequestWidth=0;
        UpdateSceneHookCacheFromDraw(&document, &viewA, 1);
        assert(reads==0 && g_postPerf[6]==9);
        reset(); suspended=true; // even if a request arrives during suspension
        UpdateSceneHookCacheFromDraw(&document, &viewA, 1); assert(reads==0);
        reset(); g_captureRequestSerial=0;
        UpdateSceneHookCacheFromDraw(&document, &viewA, 1); assert(reads==0);
    }
    else if (test=="cache_request")
    {
        for (int change=0; change<3; ++change)
        {
            reset(); g_postPerf[6]=0;
            if(change==0) g_captureRequestWidth=3;
            if(change==1) g_captureRequestFlags=2;
            if(change==2) document.view=&viewB;
            assert(UpdateSceneHookCacheFromDraw(&document, document.view, 1));
            assert(reads==1 && g_postPerf[6]==0);
        }
    }
    else if (test=="pending_execute")
    {
        ++g_callbackGeneration; // entered, paused before admission, serial unchanged
        assert(!TryPostDrawPublish(2,2,8,pixels,0,2)); assert(reads==0);
    }
    else if (test=="synchronous_read")
    {
        assert(TryPostDrawPublish(2,2,8,pixels,0,2));
        assert(draws==1 && stops>=2 && reads==1);
        reset(); completedHighlight=true; // normal draw plus completed auxiliary pass
        assert(TryPostDrawPublish(2,2,8,pixels,0,2)); assert(reads==1);
        reset(); drawSucceeds=false;
        assert(!TryPostDrawPublish(2,2,8,pixels,0,2)); assert(reads==0);
        reset(); injectPending=true;
        assert(!TryPostDrawPublish(2,2,8,pixels,0,2)); assert(g_postPerf[1]==0);
    }
    else if (test=="sample_mismatch")
    {
        sampleEqual=false;
        assert(UpdateSceneHookCacheFromDraw(&document, &viewA, 1));
        assert(reads==2 && g_postPerf[5]==1 && g_cachePostDrawSerial==0);
        assert(!TryPostDrawPublish(2,2,8,pixels,0,2)); assert(draws==0);
    }
    else if (test=="capture_due_sequence")
    {
        // A stale previous draw/Execute is fine: this ticket owns a new draw.
        g_lastPostDraw.drawNs=1; g_lastPostDraw.drawExecuteSerial=0;
        assert(OmniscientNative_ArmCaptureDueDraw(1)==0);
        assert(OmniscientNative_CaptureViewportRGBA(2,2,8,pixels,16,0)==0);
        assert(draws==1 && reads==1 && oldCaptures==0 && g_postPerf[7]==1);
        reset();
        assert(OmniscientNative_ArmCaptureDueDraw(1)==0);
        drawing=true; // refusal between accepted arm and capture, before drawing
        assert(OmniscientNative_CaptureViewportRGBA(2,2,8,pixels,16,0)==-103);
        assert(draws==0 && reads==0 && oldCaptures==0);
        drawing=false;
        DrawViews(DRAWFLAGS::NO_THREAD, &viewA); // runtime fallback
        assert(OmniscientNative_CaptureViewportRGBA(2,2,8,pixels,16,0)==0);
        assert(draws==1 && oldCaptures==1 && g_postPerf[7]==0);
        for (bool readRace : {false, true}) {
            reset(); assert(OmniscientNative_ArmCaptureDueDraw(1)==0);
            if (readRace) injectPending=true; else drawSucceeds=false;
            assert(OmniscientNative_CaptureViewportRGBA(2,2,8,pixels,16,0)==0);
            assert(draws==1 && oldCaptures==1 && g_postPerf[8]==1 && g_postPerf[1]==0);
        }
        reset(); g_postDrawEnabled=false;
        DrawViews(DRAWFLAGS::NO_THREAD, &viewA); // unchanged runtime draw
        assert(OmniscientNative_CaptureViewportRGBA(2,2,8,pixels,16,0)==0);
        assert(draws==1 && oldCaptures==1 && g_postPerf[0]==0 && g_postPerf[7]==0);
    }
    else if (test=="deferred")
    {
        g_deferredReadMs=10;
        assert(OmniscientNative_ArmPostDrawPublish()==0);
        assert(OmniscientNative_CaptureViewportRGBA(2,2,8,pixels,16,0)==0);
        assert(draws==0 && reads==1 && oldCaptures==0 && g_captureSource==4);
        assert(g_copiedPose.identity[3]==90000000);
        assert(g_readPerf[9]==100000000 && g_readPerf[10]==100000000 && g_readPerf[21]==10000000);
        reset(); g_deferredReadMs=0; g_deferredDoubleRead=true;
        assert(OmniscientNative_ArmPostDrawPublish()==0);
        assert(OmniscientNative_CaptureViewportRGBA(2,2,8,pixels,16,0)==0);
        assert(draws==0 && reads==2 && g_postPerf[4]==1);
        for (int refusal=0; refusal<3; ++refusal) {
            reset(); g_deferredReadMs=0;
            assert(OmniscientNative_ArmPostDrawPublish()==0);
            if (refusal==0) drawing=true;
            if (refusal==1) ++g_callbackGeneration;
            if (refusal==2) injectPending=true;
            assert(OmniscientNative_CaptureViewportRGBA(2,2,8,pixels,16,0)==0);
            assert(draws==0 && oldCaptures==1 && g_postPerf[10]==1 && g_postPerf[1]==0);
            if (refusal<2) assert(reads==0);
        }
    }
    else if (test=="draw_pass")
    {
        TestHook hook;
        for (auto pass:{SCENEHOOKDRAW::HIGHLIGHT, SCENEHOOKDRAW::DRAW_PASS_AFTER_CLEAR})
        {
            reset();
            hook.Draw(nullptr,&document,&viewB,nullptr,nullptr,pass);
            assert(g_lastPostDraw.lastView==reinterpret_cast<uintptr_t>(&viewA));
            assert(g_lastPostDraw.drawNs==3000000 && g_lastPostDrawGeneration==1);
        }
    }
    else assert(false);
    std::cout << test << " passed\n";
}
