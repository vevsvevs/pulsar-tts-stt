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


def shared_lifetime(header_dir, source_dir):
    """Split the SDK's own Initialize immediately before opening the acoustic sessions.

    Both paths still execute the original SDK text initialization and the
    unmodified StartSynthesis/GetAudioChunk/StopSynthesis implementations.
    No changes to the interpreter's layout or its virtual interface.
    """
    header = header_dir / 'interpreter.h'
    source = source_dir / 'interpreter.cpp'
    model = source_dir / 'acoustic/acoustic_model.cpp'
    h = replace(header.read_text(), '  bool StartSynthesis(', '''  bool PulsarOpenText(
    const TtsInterpreterParams& params, const IDataReaderPtr& reader,
    const std::map<std::string, EnvironmentPtr>* environments);
  void PulsarAttach(const vits::AcousticParams& acoustic, const IDataReaderPtr& reader,
                    const std::map<std::string, EnvironmentPtr>* environments);
  void PulsarDetach();
  std::string PulsarText(const std::string& text);
  bool StartSynthesis(''')
    prefix = '''bool VitsTtsInterpreter::Initialize(
  const TtsInterpreterParams& params,
  const IDataReaderPtr& data_reader,
  const std::map<std::string, EnvironmentPtr>* environments
) {'''
    c = replace(source.read_text(), prefix, prefix + '''
  if (!PulsarOpenText(params, data_reader, environments)) {
    return false;
  }
  acoustic_.emplace(params_.acoustic, data_reader, environments);
  return true;
}

bool VitsTtsInterpreter::PulsarOpenText(
  const TtsInterpreterParams& params,
  const IDataReaderPtr& data_reader,
  const std::map<std::string, EnvironmentPtr>* environments
) {''')
    c = replace(c, '''  acoustic_.emplace(params_.acoustic, data_reader, environments);
  return true;
}

bool VitsTtsInterpreter::StartSynthesis''', '''  return true;
}

void VitsTtsInterpreter::PulsarAttach(
  const vits::AcousticParams& acoustic, const IDataReaderPtr& reader,
  const std::map<std::string, EnvironmentPtr>* environments
) {
  if (!normalizer_ || !stresser_ || acoustic_) {
    throw std::logic_error("unexpected VITS attach");
  }
  // A cache view may only select a different graph format and optimization.
  auto selected = params_.acoustic;
  selected.optimization_level = acoustic.optimization_level;
  selected.mmap_models = acoustic.mmap_models;
  selected.onnx_environment = acoustic.onnx_environment;
  acoustic_.emplace(selected, reader, environments);
}

void VitsTtsInterpreter::PulsarDetach() {
  StopSynthesis();
  acoustic_.reset();
}

std::string VitsTtsInterpreter::PulsarText(const std::string& text) {
  std::string joined;
  for (const auto& sentence : normalizer_->Normalize(text)) {
    if (!joined.empty()) {
      joined += ' ';
    }
    joined += sentence.text;
  }
  return vits::StressedText(stresser_->Stress(joined));
}

bool VitsTtsInterpreter::StartSynthesis''')
    # Identify the failing graph in local, model-only diagnostics. Errors
    # never go on the audio IPC channel as text or include synthesis input.
    a = replace(model.read_text(), '  return MakeInterpreter(interpreter, name, models, environments);',
                '''  try {
    return MakeInterpreter(interpreter, name, models, environments);
  } catch (const std::bad_alloc&) {
    throw;
  } catch (const std::exception& error) {
    throw std::runtime_error(std::string(name) + ": " + error.what());
  }''')
    header.write_text(h)
    source.write_text(c)
    model.write_text(a)


def apply(root):
    base = root / 'giga_edge/modules/tts'
    h = base / 'internal/giga_edge/modules/tts/interpreter/backends/vits/text/stress.h'
    c = base / 'src/interpreter/backends/vits/text/stress.cpp'
    a, b = h.read_text(), c.read_text()
    if 'pulsar_threads' in a:
        raise ValueError('SDK checkout already modified')
    a = replace(a, 'bool mmap_models = false;', '''bool mmap_models = false;
  // Private settings for Pulsar TTS/STT. Keep the original SDK defaults.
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
    shared_lifetime(h.parent.parent, c.parent.parent)
    print('FRONTEND_SDK_CONTRACT_OK')


if __name__ == '__main__':
    apply(Path(sys.argv[1]))
