#pragma once
#include <algorithm>
#include <cmath>
#include <cstddef>
#include <stdexcept>
#include <vector>

// The SDK hands us native PCM chunks already. Work on 5 ms blocks without
// waiting for more audio, with a smooth gain curve and a 30 ms release.
// No sample clipping, whole-utterance buffering or additional inference.
namespace pulsar {
class SpeechDynamics {
 public:
  static constexpr float ceiling = 0.85f;
  explicit SpeechDynamics(unsigned speaker)
      : makeup_(speaker == 1 ? 8.0f : 12.0f), previous_(makeup_) {}

  template<class Output>
  void Process(const std::vector<float>& chunk, Output output) {
    constexpr std::size_t block = 120; // 24 kHz
    constexpr float release = 0.1535183f; // 1 - exp(-5/30)
    for (float f : chunk)
      if (!std::isfinite(f)) throw std::runtime_error("invalid sample");

    // Interpolate between gain limits of adjacent blocks. Both endpoints
    // are <= this block's limit, so no sample may exceed the ceiling.
    for (std::size_t pos = 0; pos < chunk.size(); pos += block) {
      auto end = std::min(pos + block, chunk.size());
      float limit = Limit(chunk, pos, end);
      float next = end < chunk.size()
          ? Limit(chunk, end, std::min(end + block, chunk.size())) : limit;
      float begin = std::min(previous_, limit);
      float recovered = begin + release * (limit - begin);
      float finish = std::min(recovered, next);
      for (std::size_t i = pos; i < end; ++i) {
        float gain = begin + (finish - begin) * float(i - pos + 1) / float(end - pos);
        output(chunk[i] * gain);
      }
      previous_ = finish;
    }
  }

 private:
  float Limit(const std::vector<float>& chunk, std::size_t from, std::size_t to) const {
    float peak = 0.f;
    for (auto i = from; i < to; ++i) peak = std::max(peak, std::abs(chunk[i]));
    if (peak == 0.f) return makeup_;
    // Continuous soft knee between 0.40 and 0.60, ratio 2:1 above knee.
    constexpr float low = 0.4f, high = 0.6f, threshold = 0.5f;
    float x = peak * makeup_, y = x;
    if (x > high) y = threshold + (x - threshold) / 2.f;
    else if (x > low) {
      float d = x - low;
      y = x - d*d / (4.f * (high - low));
    }
    return std::min(makeup_, std::min(ceiling, y) / peak);
  }
  float makeup_, previous_;
};
}
