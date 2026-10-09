#include "../native/c4d_bridge/include/rgba_resampling.h"
#include <cassert>
#include <chrono>
#include <iostream>

using omniscient::RgbaResampler;

static std::vector<uint8_t> image(int w, int h)
{
    std::vector<uint8_t> pixels(size_t(w * h) * 4, 0);
    for (int p = 0; p < w * h; ++p) pixels[size_t(p) * 4 + 3] = 255;
    return pixels;
}

static std::vector<uint8_t> resize(RgbaResampler& filter, const std::vector<uint8_t>& input,
    int sw, int sh, int cx, int cy, int cw, int ch, int w, int h, int padding = 0)
{
    const int stride = w * 4 + padding;
    std::vector<uint8_t> result(size_t(stride * h), 123);
    bool color = false;
    const bool ok = filter.Resize(sw, sh, cx, cy, cw, ch, w, h, result.data(), stride,
        [&](int y, uint8_t* row) {
            assert(y >= 0 && y < sh);
            std::memcpy(row, input.data() + size_t(y * sw) * 4, size_t(sw) * 4);
            return true;
        }, color);
    assert(ok);
    for (int y = 0; y < h; ++y)
    {
        for (int x = 0; x < w; ++x) assert(result[size_t(y * stride + x * 4 + 3)] == 255);
        for (int p = w * 4; p < stride; ++p) assert(result[size_t(y * stride + p)] == 0);
    }
    return result;
}

int main()
{
    RgbaResampler filter;
    // No source column or row may disappear at any sampling phase. The
    // expected integrated intensity is coverage * 255, independent of phase.
    for (bool vertical : {true, false})
        for (int phase = 0; phase < 13; ++phase)
        {
            auto source = image(13, 13);
            for (int p = 0; p < 13; ++p)
                source[size_t((vertical ? p * 13 + phase : phase * 13 + p) * 4)] = 255;
            auto result = resize(filter, source, 13, 13, 0, 0, 13, 13, 6, 6);
            int intensity = 0;
            for (int p = 0; p < 6; ++p) intensity += result[size_t((vertical ? p : p * 6) * 4)];
            assert(std::abs(intensity - 255.0 * 6 / 13) <= 1.5);
        }
    auto checker = image(256, 256);
    for (int y = 0; y < 256; ++y)
        for (int x = 0; x < 256; ++x)
            checker[size_t((y * 256 + x) * 4)] = (x + y) % 2 ? 255 : 0;
    auto average = resize(filter, checker, 256, 256, 0, 0, 256, 256, 64, 64);
    for (size_t p = 0; p < average.size(); p += 4) assert(average[p] == 128);

    auto edge = image(2, 1);
    edge[4] = 255;
    auto enlarged = resize(filter, edge, 2, 1, 0, 0, 2, 1, 4, 1, 8);
    assert(enlarged[0] == 0 && enlarged[4] == 64 && enlarged[8] == 191 && enlarged[12] == 255);
    auto exact = resize(filter, edge, 2, 1, 0, 0, 2, 1, 2, 1);
    assert(exact == edge);

    auto crop = image(8, 8);
    for (int y = 2; y < 6; ++y)
        for (int x = 2; x < 6; ++x) crop[size_t((y * 8 + x) * 4 + 1)] = 99;
    auto cropped = resize(filter, crop, 8, 8, 2, 2, 4, 4, 3, 3, 5);
    for (int y = 0; y < 3; ++y)
        for (int x = 0; x < 3; ++x) assert(cropped[size_t(y * 17 + x * 4 + 1)] == 99);
    bool color = true;
    uint8_t single[4] = {};
    assert(!filter.Resize(1, 1, 0, 0, 1, 1, 1, 1, single, 4,
        [](int, uint8_t*) { return false; }, color));
    assert(!filter.Resize(1, 1, 0, 0, 2, 1, 1, 1, single, 4,
        [](int, uint8_t*) { return true; }, color));

    auto frame = image(1600, 1000);
    const auto start = std::chrono::steady_clock::now();
    for (int i = 0; i < 20; ++i)
        resize(filter, frame, 1600, 1000, 0, 50, 1600, 900, 1280, 720);
    std::cout << "RGBA filter checks passed; 1600x900 to 1280x720 mean ms: "
              << std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - start).count() / 20 << '\n';
}
