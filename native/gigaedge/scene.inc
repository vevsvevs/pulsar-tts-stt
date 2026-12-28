// Compiled inside the pinned llama.cpp interpreter. The anonymous file descriptor is
// inherited only from a single live agent owner. No path, token list, user
// turns, tool results, sampler state, or executable state is serialized.
#include <array>
#include <openssl/sha.h>
#include <sys/stat.h>
#include <unistd.h>

namespace giga_edge {
namespace {
using Digest = std::array<unsigned char, SHA256_DIGEST_LENGTH>;
constexpr size_t kMaxSceneBytes = 12 * 1024 * 1024 - sizeof(Digest) * 2;
struct SceneHeader {
  Digest input;
  Digest data;
};

bool PrivateSceneFd(int slot) {
  struct stat st{};
  if (slot < 3 || fstat(slot, &st) ||
      !S_ISREG(st.st_mode) || st.st_nlink || st.st_uid != geteuid() || (st.st_mode & 077))
    return false;
  return true;
}
}  // namespace

bool LlamaCppEngine::RestoreScene(int fd, const std::vector<LlmToken>& tokens) {
  if (!PrivateSceneFd(fd) || !is_initialized_ || prompt_head_ || tokens.empty() ||
      current_token_count_ != 0 || tokens.size() >= static_cast<size_t>(n_ctx_))
    return false;

  // The parent owns the descriptor per immutable configuration, model and SDK.
  // Digests are additional checks for changed token sequences or partial writes.
  SceneHeader header{};
  if (!SHA256(reinterpret_cast<const unsigned char*>(tokens.data()),
              tokens.size()*sizeof(LlmToken), header.input.data()))
    return false;
  struct stat status{};
  SceneHeader saved{};
  if (fstat(fd, &status) == 0 && status.st_size > static_cast<off_t>(sizeof(saved)) &&
      status.st_size <= static_cast<off_t>(sizeof(saved)+kMaxSceneBytes) &&
      pread(fd, &saved, sizeof(saved), 0) == static_cast<ssize_t>(sizeof(saved)) &&
      saved.input == header.input) {
    try {
      std::vector<uint8_t> data(static_cast<size_t>(status.st_size)-sizeof(saved));
      if (pread(fd, data.data(), data.size(), sizeof(saved)) == static_cast<ssize_t>(data.size()) &&
          SHA256(data.data(), data.size(), header.data.data()) && header.data == saved.data) {
        const auto count = llama_state_seq_set_data_ext(context_.get(), data.data(), data.size(), 0, 0);
        if (count == data.size() && llama_memory_seq_pos_max(llama_get_memory(context_.get()), 0)
              == static_cast<llama_pos>(tokens.size()-1)) {
          context_tokens_.assign(tokens.begin(), tokens.end());
          current_token_count_ = static_cast<int32_t>(tokens.size());
          calculate_logits_ = false;
          logits_index_ = -1;
          should_continue_predicting_ = true;
          return true;
        }
        ClearContext();
      }
    } catch (const std::exception&) {
      ClearContext();
    }
  }

  return false;
}

bool LlamaCppEngine::SaveScene(int fd, const std::vector<LlmToken>& tokens) {
  SceneHeader header{};
  if (!PrivateSceneFd(fd) || !is_initialized_ || prompt_head_ || tokens.empty() ||
      current_token_count_ != static_cast<int32_t>(tokens.size()) ||
      !SHA256(reinterpret_cast<const unsigned char*>(tokens.data()),
              tokens.size()*sizeof(LlmToken), header.input.data()))
    return false;
  try {
    const auto bytes = llama_state_seq_get_size_ext(context_.get(), 0, 0);
    if (!bytes || bytes > kMaxSceneBytes) return false;
    std::vector<uint8_t> data(bytes);
    const auto written = llama_state_seq_get_data_ext(context_.get(), data.data(), data.size(), 0, 0);
    if (!written || written > data.size() || !SHA256(data.data(), written, header.data.data()))
      return false;
    // Publish the header only after a complete payload.
    if (!ftruncate(fd, 0) && pwrite(fd, data.data(), written, sizeof(header)) == static_cast<ssize_t>(written)
        && pwrite(fd, &header, sizeof(header), 0) == static_cast<ssize_t>(sizeof(header)))
      return true;
  } catch (const std::exception&) {
    // Lack of scratch space must not fail the request.
  }
  return false;
}
}  // namespace giga_edge
