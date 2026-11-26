// Test-only independent, uncached SDK readback. Never linked into the product.
#include "c4d.h"
#include "c4d_plugin.h"
#include "maxon/gfx_image.h"
#include "maxon/gfx_image_colorprofile.h"
#include "maxon/gfx_image_pixelformats.h"
#include <cstdint>
#include <chrono>
#include <mutex>
#include <sstream>
#include <cstdlib>
#include <fstream>
#include <string>
#include <vector>
using namespace cinema;
namespace {
std::mutex drawMutex;
std::vector<std::string> drawEvents;
class DrawProbe final : public SceneHookData {
public:
 static NodeData* Alloc() { return NewObjClear(DrawProbe); }
 Bool Draw(BaseSceneHook* node, BaseDocument* doc, BaseDraw* bd, BaseDrawHelp* bh,
           BaseThread* bt, SCENEHOOKDRAW flags) override {
  if (flags == SCENEHOOKDRAW::DRAW_PASS) {
   auto ns = std::chrono::duration_cast<std::chrono::nanoseconds>(
     std::chrono::system_clock::now().time_since_epoch()).count();
   std::ostringstream line;
   line << "{\"epoch_ns\":" << ns << ",\"document\":" << reinterpret_cast<uintptr_t>(doc)
        << ",\"view\":" << reinterpret_cast<uintptr_t>(bd) << "}\n";
   std::lock_guard<std::mutex> guard(drawMutex);
   drawEvents.push_back(line.str());
  }
  return SceneHookData::Draw(node, doc, bd, bh, bt, flags);
 }
};
class ProbeWriter final : public MessageData {
public:
 Int32 GetTimer() override { return 100; }
 Bool CoreMessage(Int32 id, const BaseContainer& bc) override {
  const char* root = std::getenv("C4D_ACCEPTANCE_RUN_DIR");
  if (root) {
   std::vector<std::string> events;
   { std::lock_guard<std::mutex> guard(drawMutex); events.swap(drawEvents); }
   if (!events.empty()) {
    std::ofstream output(std::string(root) + "/host-redraw.jsonl", std::ios::app);
    for (const auto& event : events) output << event;
   }
  }
  return true;
 }
};
class Reference final : public CommandData {
public:
 Bool Execute(BaseDocument* doc, GeDialog* parentManager) override {
  if (!GeIsMainThread() || !doc) return false;
  const char* root = std::getenv("C4D_ACCEPTANCE_RUN_DIR");
  if (!root) return false;
  std::ifstream request(std::string(root) + "/reference.request");
  int index = -1; request >> index;
  if (!request || index < 0 || index >= doc->GetBaseDrawCount()) return false;
  BaseDraw* bd = doc->GetBaseDraw(index);
  if (!bd) return false;
  maxon::ImageRef image;
  bd->GetViewportImage(image);
  if (!image) return false;
  const Int w = image.GetWidth(), h = image.GetHeight();
  if (w < 1 || h < 1 || w > 16384 || h > 16384) return false;
  const auto format = maxon::PixelFormats::RGBA::U8();
  const auto handlerResult = image.GetPixelHandler(format, format.GetChannelOffsets(),
    maxon::ColorProfile(), maxon::GETPIXELHANDLERFLAGS::NONE, nullptr);
  if (handlerResult == maxon::FAILED) return false;
  auto& handler = handlerResult.GetValue();
  std::ofstream output(std::string(root) + "/reference.raw", std::ios::binary | std::ios::trunc);
  // ASCII header is endian independent; payload is SDK row-order RGBA8.
  output << w << " " << h << "\n";
  std::vector<uint8_t> row(static_cast<size_t>(w) * 4);
  for (Int y = 0; y < h; ++y) {
   maxon::PixelMutableBuffer buffer(row.data(), format.GetBitsPerPixel());
   if (handler.GetPixel(maxon::ImagePos(0, y, w), buffer, maxon::GETPIXELFLAGS::NONE) == maxon::FAILED)
    return false;
   output.write(reinterpret_cast<const char*>(row.data()), row.size());
  }
  return output.good();
 }
};
}
cinema::Bool cinema::PluginStart() {
 return RegisterSceneHookPlugin(1098974, "Matrix independent draw probe"_s, PLUGINFLAG_HIDE,
   DrawProbe::Alloc, EXECUTIONPRIORITY_GENERATOR, 1) &&
  RegisterMessagePlugin(1098975, "Matrix independent draw log"_s, 0, NewObjClear(ProbeWriter)) &&
  RegisterCommandPlugin(1098973, "Matrix independent viewport reference"_s,
   0, nullptr, "Test-only BaseDraw readback"_s, NewObjClear(Reference));
}
void cinema::PluginEnd() {}
cinema::Bool cinema::PluginMessage(cinema::Int32 id, void* data) { return false; }
