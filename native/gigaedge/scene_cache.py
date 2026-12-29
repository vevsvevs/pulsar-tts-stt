"""Adapt the pinned SDK at the boundary of a system+scene WARM request.

Keep the SDK's own chunking on a miss. Never serialize a GENERATE request,
dialogue history, tool results, or a partial prefill.
"""
import sys
from pathlib import Path


def replace(path, changes):
    text = path.read_text()
    for before, after in changes:
        if text.count(before) != 1:
            raise ValueError(f"Review SDK scene interface in {path}: {before[:60]}")
        text = text.replace(before, after)
    path.write_text(text)


def apply(root):
    llm = root / 'giga_edge/modules/llm'
    headers = llm / 'internal/giga_edge/modules/llm'
    for path, anchor, declaration, end in (
        ('interpreter/interpreter.h', '  virtual void PinRollbackPoint() {}',
         'virtual bool', ' { return false; }'),
        ('interpreter/engine/llama.cpp/engine.h', '  void PinRollbackPoint() override;',
         'bool', ' override;'),
    ):
        methods = ''.join(f'  {declaration} {name}(int, const std::vector<LlmToken>&){end}\n'
                          for name in ('SaveScene', 'RestoreScene'))
        replace(headers/path, [(anchor, methods + anchor)])
    with (llm/'src/interpreter/engine/llama.cpp/engine.cpp').open('a') as out:
        out.write('\n' + Path(__file__).with_name('scene.inc').read_text())
    replace(headers/'nodes/llm_generate/node.h', [
        ('  bool pin_after_prefill_ = false;', '''  bool pin_after_prefill_ = false;
  bool host_scene_ = false;
  bool restored_scene_ = false;''')])
    # One model and one serialized request stream per native Pulsar TTS/STT process.
    node = llm/'src/nodes/llm_generate/node.cpp'
    replace(node, [
        ('#include <algorithm>', '''#include <algorithm>
#include <atomic>
namespace {
std::atomic<int> scene_result{-1};
std::atomic<int> scene_fd{-1};
}
extern "C" void pulsar_prepare_scene(int fd) {
  scene_fd.store(fd);
  scene_result.store(0);
}
extern "C" int pulsar_scene_result() { return scene_result.load(); }
extern "C" void pulsar_cancel_scene() { scene_result.store(-1); }'''),
        ('  if (!PlanPrefill(request)) {', '''  host_scene_ = scene_result.load() == 0 && !active_generate_ &&
    request.kind == AssistantRequestKind::WARM && request.messages.size() == 2 &&
    request.messages.front().role == MessageRole::SYSTEM &&
    request.messages.back().role == MessageRole::SCENE;
  restored_scene_ = false;
  if (host_scene_) {
    scene_result.store(-2);
    ResetContext("explicit room prefill");
  }
  if (!PlanPrefill(request)) {
    if (host_scene_) scene_result.store(3);'''),
        ('  if (pending_tokens_.empty()) {\n    FinishPrefill();', '''  if (host_scene_ && !pending_tokens_.empty() && !pending_ends_.empty() &&
      kv_.Tokens() == 0 && interpreter_->RestoreScene(scene_fd.load(), pending_tokens_)) {
    kv_.Append(pending_text_, pending_ends_, pending_tokens_);
    prefilled_tokens_ = pending_tokens_.size();
    restored_scene_ = true;
    FinishPrefill();
    return;
  }
  if (pending_tokens_.empty()) {
    FinishPrefill();'''),
        ('void LlmGenerate::FinishPrefill() {', '''void LlmGenerate::FinishPrefill() {
  if (host_scene_) {
    const bool saved = !restored_scene_ && kv_.Tokens() == pending_tokens_.size() &&
      !pending_ends_.empty() && interpreter_->SaveScene(scene_fd.load(), pending_tokens_);
    scene_result.store(restored_scene_ ? 1 : (saved ? 2 : 3));
    host_scene_ = false;
  }''')])

if __name__ == '__main__':
    apply(Path(sys.argv[1]))
