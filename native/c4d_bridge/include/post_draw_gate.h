#pragma once
#include <cstdint>

namespace omniscient
{
enum class PostDrawSkip : uint32_t
{
    none, unarmed, request, arm_expired, not_ready, render_flags,
    thread, view_drawing, draw_not_main, draw_changed, execute_changed,
    view_changed, draw_expired, read_failed, black, raced, count
};

struct PostDrawGate
{
    uint64_t nowNs = 0, armNs = 0, drawNs = 0;
    uint64_t request = 0, armedRequest = 0;
    uint64_t drawSerial = 0, armedDrawSerial = 0, lastDrawSerial = 0;
    uint64_t executeSerial = 0, armedExecuteSerial = 0, drawExecuteSerial = 0;
    uintptr_t view = 0, armedView = 0, lastView = 0;
    uint64_t armLimitNs = 5000000, drawLimitNs = 8000000;
    bool ready = false, renderWithoutPost = false, mainNoDraw = false;
    bool viewDrawing = false, lastDrawMain = false;
};

inline PostDrawSkip CheckPostDrawGate(const PostDrawGate& g)
{
    if (!g.armNs) return PostDrawSkip::unarmed;
    if (g.request != g.armedRequest) return PostDrawSkip::request;
    if (g.nowNs < g.armNs || g.nowNs - g.armNs > g.armLimitNs) return PostDrawSkip::arm_expired;
    if (!g.ready) return PostDrawSkip::not_ready;
    if (g.renderWithoutPost) return PostDrawSkip::render_flags;
    if (!g.mainNoDraw) return PostDrawSkip::thread;
    if (g.viewDrawing) return PostDrawSkip::view_drawing;
    if (!g.lastDrawMain) return PostDrawSkip::draw_not_main;
    if (!g.drawSerial || g.drawSerial != g.armedDrawSerial || g.drawSerial != g.lastDrawSerial)
        return PostDrawSkip::draw_changed;
    if (g.executeSerial != g.armedExecuteSerial || g.executeSerial != g.drawExecuteSerial)
        return PostDrawSkip::execute_changed;
    if (!g.view || g.view != g.armedView || g.view != g.lastView) return PostDrawSkip::view_changed;
    if (!g.drawNs || g.nowNs < g.drawNs || g.nowNs - g.drawNs > g.drawLimitNs)
        return PostDrawSkip::draw_expired;
    return PostDrawSkip::none;
}

// Admission before our owned draw checks current state, not the old draw's age.
inline PostDrawSkip CheckCaptureDueDrawGate(const PostDrawGate& g)
{
    if (!g.armNs) return PostDrawSkip::unarmed;
    if (g.request != g.armedRequest) return PostDrawSkip::request;
    if (g.nowNs < g.armNs || g.nowNs - g.armNs > g.armLimitNs) return PostDrawSkip::arm_expired;
    if (!g.ready) return PostDrawSkip::not_ready;
    if (g.renderWithoutPost) return PostDrawSkip::render_flags;
    if (!g.mainNoDraw) return PostDrawSkip::thread;
    if (g.viewDrawing) return PostDrawSkip::view_drawing;
    if (!g.view || g.view != g.armedView) return PostDrawSkip::view_changed;
    if (g.drawSerial != g.armedDrawSerial) return PostDrawSkip::draw_changed;
    if (g.executeSerial != g.armedExecuteSerial) return PostDrawSkip::execute_changed;
    return PostDrawSkip::none;
}

struct PostDrawReadSnapshot
{
    uint64_t generation, draw, execute, request;
    uintptr_t document, view;
};

inline bool PostDrawReadValid(const PostDrawReadSnapshot& before,
                             const PostDrawReadSnapshot& after,
                             bool viewDrawing, bool ready)
{
    return ready && !viewDrawing && before.generation == after.generation &&
           before.draw == after.draw && before.execute == after.execute &&
           before.request == after.request && before.document == after.document &&
           before.view == after.view;
}

}
