#pragma once

#include <algorithm>
#include <cerrno>
#include <chrono>
#include <cstdint>
#include <malloc.h>
#include <poll.h>
#include <unistd.h>

// This bridge is serial: the caller has finished the last response before
// issuing another request. poll never delays an already available request.
// Freed glibc pages can be reclaimed without unloading the SDK or its models.
class IdleTrim {
 public:
  void BeforeRead() {
    using namespace std::chrono;
    auto delay = milliseconds(5000);
    const auto now = steady_clock::now();
    if (last_ != steady_clock::time_point{}) {
      delay = std::max(delay, duration_cast<milliseconds>(last_ + seconds(30) - now));
    }
    const auto deadline = now + delay;
    struct pollfd fd{STDIN_FILENO, POLLIN, 0};
    for (;;) {
      const auto remaining = duration_cast<milliseconds>(deadline - steady_clock::now()).count();
      const int status = poll(&fd, 1, static_cast<int>(std::max<int64_t>(0, remaining)));
      if (status > 0) return; // input or closed pipe: read it normally
      if (status < 0 && errno == EINTR) continue;
      if (status == 0) {
        malloc_trim(0);
        last_ = steady_clock::now();
      }
      return; // block in the ordinary framed read until the next request
    }
  }

 private:
  std::chrono::steady_clock::time_point last_{};
};
