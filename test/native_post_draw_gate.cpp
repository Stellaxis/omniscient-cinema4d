#include "../native/c4d_bridge/include/post_draw_gate.h"
#include <cassert>
#include <iostream>
using namespace omniscient;

int main()
{
    PostDrawGate good;
    good.nowNs = 9000000; good.armNs = 8000000; good.drawNs = 7000000;
    good.request = good.armedRequest = 10;
    good.drawSerial = good.armedDrawSerial = good.lastDrawSerial = 20;
    good.executeSerial = good.armedExecuteSerial = good.drawExecuteSerial = 30;
    good.view = good.armedView = good.lastView = 40;
    good.ready = good.mainNoDraw = good.lastDrawMain = true;
    assert(CheckPostDrawGate(good) == PostDrawSkip::none);
    struct Case { PostDrawSkip reason; void (*mutate)(PostDrawGate&); };
    const Case cases[] = {
        {PostDrawSkip::unarmed, [](auto& g) { g.armNs = 0; }},
        {PostDrawSkip::request, [](auto& g) { ++g.request; }},
        {PostDrawSkip::arm_expired, [](auto& g) { g.armNs = 1; }},
        {PostDrawSkip::arm_expired, [](auto& g) { g.armNs = g.nowNs + 1; }},
        {PostDrawSkip::not_ready, [](auto& g) { g.ready = false; }},
        {PostDrawSkip::render_flags, [](auto& g) { g.renderWithoutPost = true; }},
        {PostDrawSkip::thread, [](auto& g) { g.mainNoDraw = false; }},
        {PostDrawSkip::view_drawing, [](auto& g) { g.viewDrawing = true; }},
        {PostDrawSkip::draw_not_main, [](auto& g) { g.lastDrawMain = false; }},
        {PostDrawSkip::draw_changed, [](auto& g) { ++g.drawSerial; }},
        {PostDrawSkip::draw_changed, [](auto& g) { ++g.lastDrawSerial; }},
        {PostDrawSkip::execute_changed, [](auto& g) { ++g.executeSerial; }},
        {PostDrawSkip::execute_changed, [](auto& g) { ++g.drawExecuteSerial; }},
        {PostDrawSkip::view_changed, [](auto& g) { ++g.view; }},
        {PostDrawSkip::view_changed, [](auto& g) { g.view = 0; }},
        {PostDrawSkip::draw_expired, [](auto& g) { g.drawNs = 1; }},
        {PostDrawSkip::draw_expired, [](auto& g) { g.drawNs = g.nowNs + 1; }}
    };
    for (const auto& test : cases)
    {
        auto gate = good;
        test.mutate(gate);
        assert(CheckPostDrawGate(gate) == test.reason);
    }
    good.nowNs = good.armNs + 5000000; good.drawNs = good.nowNs - 8000000;
    assert(CheckPostDrawGate(good) == PostDrawSkip::none);
    ++good.nowNs;
    assert(CheckPostDrawGate(good) == PostDrawSkip::arm_expired);
    for (uint64_t delta : {0, 6, 10, 14, 18, 20})
    {
        auto gate = good;
        gate.armLimitNs = gate.drawLimitNs = (delta + 8) * 1000000;
        gate.armNs = gate.drawNs = 1000000;
        gate.nowNs = gate.drawNs + gate.drawLimitNs;
        assert(CheckPostDrawGate(gate) == PostDrawSkip::none);
        ++gate.nowNs;
        assert(CheckPostDrawGate(gate) == PostDrawSkip::arm_expired);
    }
    const PostDrawReadSnapshot before{1, 2, 3, 4, 5, 6};
    assert(PostDrawReadValid(before, before, false, true));
    for (int field = 0; field < 6; ++field)
    {
        auto after = before;
        switch (field)
        {
            case 0: ++after.generation; break;
            case 1: ++after.draw; break;
            case 2: ++after.execute; break;
            case 3: ++after.request; break;
            case 4: ++after.document; break;
            case 5: ++after.view; break;
        }
        assert(!PostDrawReadValid(before, after, false, true));
    }
    assert(!PostDrawReadValid(before, before, true, true));
    assert(!PostDrawReadValid(before, before, false, false));
    std::cout << "Post-draw gate checks passed\n";
}
