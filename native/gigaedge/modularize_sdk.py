"""Build adapter for the pinned SDK; fail closed if an upstream contract shifts.

Use the SDK's complete Stresser. The normalizer alone needs only the word
and ё dictionaries for abbreviation lookup. Never reconstruct stress stages.
The transformation is audited and tested on every SDK revision.
"""
import sys
from pathlib import Path


def replace(text, old, new):
    if text.count(old) != 1:
        raise ValueError(f'SDK text interface changed: {old[:100]!r}')
    return text.replace(old, new, 1)


def apply(root):
    base = root / 'giga_edge/modules/tts'
    h = base / 'internal/giga_edge/modules/tts/interpreter/backends/vits/text/stress.h'
    c = base / 'src/interpreter/backends/vits/text/stress.cpp'
    a, b = h.read_text(), c.read_text()
    if 'pulsar_threads' in a:
        raise ValueError('SDK checkout already modified')
    a = replace(a, 'bool mmap_models = false;', '''bool mmap_models = false;
  // Pulsar private selection; original SDK defaults remain unchanged.
  bool pulsar_accent = true;
  bool pulsar_pause = true;
  int pulsar_threads = 1;''')
    # Filter by filename before the SDK opens each optional resource. The
    # native text model and its own label/vocabulary data are inseparable.
    b = replace(b, 'const auto path = [&directory](const std::string& name) {', '''const auto path = [&directory, &params](const std::string& name) {
    const bool disabled =
      (!params.pulsar_pause && name == kNoPauseFile) ||
      (!params.pulsar_accent && (name == kOverridesFile || name == kHyphenFile || name == kEToEhFile ||
          name == kModelFile || name == kModelVocabularyFile ||
          name == kHomographsFile || name == kHomographPriorsFile ||
          name == kHomographModelFile || name == kSecondHomographModelFile ||
          name == kHomographVocabularyFile || name == kSecondHomographVocabularyFile ||
          name == kHomographVariantsFile || name == kHomographReadingsFile));
    if (disabled) return directory + "/.pulsar-disabled/" + name;''')
    # Standalone text model sessions default to one intra-op thread.
    # Preserve the SDK's default at all its other call sites.
    b = replace(b, 'params.mmap_models);', 'params.mmap_models, params.pulsar_threads);')
    text_h = h.with_name('text_model.h')
    text_c = c.with_name('text_model.cpp')
    th = replace(text_h.read_text(), 'bool in_place = false', 'bool in_place = false, int threads = 1')
    tc = replace(text_c.read_text(), 'bool in_place\n)', 'bool in_place, int threads\n)')
    tc = replace(tc, 'params.onnx_params.use_environment = environment;',
                 'params.onnx_params.use_environment = environment;\n  params.onnx_params.intra_op_num_threads = threads;')
    h.write_text(a)
    c.write_text(b)
    text_h.write_text(th)
    text_c.write_text(tc)
    print('FRONTEND_SDK_CONTRACT_OK')


if __name__ == '__main__':
    apply(Path(sys.argv[1]))
