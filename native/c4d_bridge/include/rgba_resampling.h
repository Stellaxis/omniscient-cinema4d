#ifndef OMNISCIENT_RGBA_RESAMPLING_H
#define OMNISCIENT_RGBA_RESAMPLING_H

#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <vector>

namespace omniscient
{
// Area coverage when shrinking preserves subpixel lines. Pixel-centred linear
// interpolation when enlarging avoids the phase jumps of nearest-neighbour.
// Kept independent of the C4D SDK so the actual filter can be tested offline.
class RgbaResampler
{
    struct Tap { int pixel; float weight; };
    struct Span { size_t first; size_t count; };
    struct Axis
    {
        int source = 0, target = 0;
        std::vector<Tap> taps;
        std::vector<Span> spans;

        void Configure(int input, int output)
        {
            if (source == input && target == output)
                return;
            source = input;
            target = output;
            taps.clear();
            spans.clear();
            const double scale = double(input) / output;
            for (int p = 0; p < output; ++p)
            {
                const size_t first = taps.size();
                if (input > output)
                {
                    const double left = p * scale, right = (p + 1) * scale;
                    for (int s = int(std::floor(left)); s < std::min(input, int(std::ceil(right))); ++s)
                    {
                        const double coverage = std::min(right, double(s + 1)) - std::max(left, double(s));
                        if (coverage > 0)
                            taps.push_back({s, float(coverage / scale)});
                    }
                }
                else
                {
                    const double centre = (p + 0.5) * scale - 0.5;
                    const int low = int(std::floor(centre));
                    const float fraction = float(centre - low);
                    const int a = std::max(0, std::min(input - 1, low));
                    const int b = std::max(0, std::min(input - 1, low + 1));
                    taps.push_back({a, a == b ? 1.0f : 1.0f - fraction});
                    if (a != b && fraction > 0)
                        taps.push_back({b, fraction});
                }
                spans.push_back({first, taps.size() - first});
            }
        }
    };
    Axis _x, _y;
    std::vector<uint8_t> _sourceRow;
    std::vector<float> _rows[2], _accumulator;

public:
    // readRow(y, destination) supplies one full RGBA8 source row. Only two
    // horizontally filtered rows are cached; even a large downscale stays
    // bounded in memory and overlapping source rows are read only once.
    template<typename ReadRow>
    bool Resize(int sourceWidth, int sourceHeight, int cropX, int cropY,
                int cropWidth, int cropHeight, int width, int height,
                uint8_t* destination, int stride, ReadRow readRow, bool& hasColor)
    {
        if (!destination || width <= 0 || height <= 0 || sourceWidth <= 0 || sourceHeight <= 0
            || cropX < 0 || cropY < 0 || cropWidth <= 0 || cropHeight <= 0
            || cropWidth > sourceWidth - cropX || cropHeight > sourceHeight - cropY
            || size_t(width) * 4 > size_t(std::max(0, stride)))
            return false;
        _x.Configure(cropWidth, width);
        _y.Configure(cropHeight, height);
        _sourceRow.resize(size_t(sourceWidth) * 4);
        for (auto& row : _rows)
            row.resize(size_t(width) * 4);
        _accumulator.resize(size_t(width) * 4);
        int cachedY[2] = {-1, -1};
        int nextSlot = 0;
        hasColor = false;
        for (int y = 0; y < height; ++y)
        {
            std::fill(_accumulator.begin(), _accumulator.end(), 0.0f);
            const Span& sy = _y.spans[size_t(y)];
            for (size_t t = sy.first; t < sy.first + sy.count; ++t)
            {
                const Tap& yt = _y.taps[t];
                int slot = cachedY[0] == yt.pixel ? 0 : cachedY[1] == yt.pixel ? 1 : -1;
                if (slot < 0)
                {
                    slot = nextSlot;
                    nextSlot = 1 - slot;
                    if (!readRow(cropY + yt.pixel, _sourceRow.data()))
                        return false;
                    cachedY[slot] = yt.pixel;
                    auto& row = _rows[slot];
                    for (int x = 0; x < width; ++x)
                    {
                        const Span& sx = _x.spans[size_t(x)];
                        float values[4] = {};
                        for (size_t k = sx.first; k < sx.first + sx.count; ++k)
                        {
                            const Tap& xt = _x.taps[k];
                            const uint8_t* pixel = _sourceRow.data() + size_t(cropX + xt.pixel) * 4;
                            for (int c = 0; c < 4; ++c)
                                values[c] += pixel[c] * xt.weight;
                        }
                        for (int c = 0; c < 4; ++c)
                            row[size_t(x) * 4 + c] = values[c];
                    }
                }
                for (size_t c = 0; c < _accumulator.size(); ++c)
                    _accumulator[c] += _rows[slot][c] * yt.weight;
            }
            uint8_t* row = destination + size_t(y) * size_t(stride);
            for (size_t c = 0; c < _accumulator.size(); ++c)
                row[c] = uint8_t(std::max(0.0f, std::min(255.0f, std::floor(_accumulator[c] + 0.5f))));
            if (!hasColor)
                for (int x = 0; x < width; ++x)
                    if (row[x * 4] || row[x * 4 + 1] || row[x * 4 + 2])
                    {
                        hasColor = true;
                        break;
                    }
            std::memset(row + width * 4, 0, size_t(stride - width * 4));
        }
        return true;
    }
};
}
#endif
