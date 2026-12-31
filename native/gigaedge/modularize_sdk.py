"""Build adapter for the pinned SDK; fail closed if an upstream contract shifts.

Use the SDK's complete Stresser. The normalizer alone needs only the word
and ё dictionaries for abbreviation lookup. Never reconstruct stress stages.
The transformation is audited and tested on every SDK revision.
"""
import sys
from pathlib import Path
from textwrap import indent


def replace(text, old, new):
    if text.count(old) != 1:
        raise ValueError(f'SDK text interface changed: {old[:100]!r}')
    return text.replace(old, new, 1)


def span(text, begin, end):
    """Extract a complete SDK block between two unique declarations."""
    if text.count(begin) != 1 or text.count(end) != 1 or text.index(begin) >= text.index(end):
        raise ValueError(f'SDK preparation interface changed: {begin!r} .. {end!r}')
    return text[text.index(begin):text.index(end)]


def voice_input(h, c, marked):
    """Share the SDK's actual word parser and Prepare, without any stress sessions.

    The full text stage still uses Parse + Stress, with its normal overrides
    and hyphen rules. For external input Parse only groups words. The voice
    owns the two pronunciation tables for as long as it is attached.
    """
    parse = span(h, '  std::vector<StressItem> Parse(', '  void RestoreYo(')
    prepare = span(h, '  PreparedSentence Prepare(\n', '  PreparedSentence Prepare(std::string_view')
    aliases = span(h, '  using Words = ', '  std::vector<StressItem> Parse(')
    tables = span(h, '  WordMap overrides_;', '  std::optional<HomographTable> homographs_;')
    sets = span(h, '  Words prefixes_;', '  std::unique_ptr<StressModel> model_;')
    for block in (parse, aliases, tables, sets):
        h = replace(h, block, '')
    h = replace(h, prepare, '  using PulsarVoiceInput::Prepare;\n\n')
    h = replace(h, 'class Stresser {', '''class PulsarVoiceInput {
public:
  enum class Mode { FULL, TEXT, DICTIONARY, VOICE, PREPARED };
  PulsarVoiceInput(const std::string& directory, const IDataReaderPtr& data_reader, Mode mode);
''' + prepare + parse + '''
protected:
''' + aliases + tables + sets + '''};

class Stresser : private PulsarVoiceInput {''')
    marked = replace(marked, 'PreparedSentence Stresser::Prepare(', 'PreparedSentence PulsarVoiceInput::Prepare(')
    c = replace(c, 'Stresser::Parse(', 'PulsarVoiceInput::Parse(')
    c = replace(c, 'Stresser::MarkHyphenated(', 'PulsarVoiceInput::MarkHyphenated(')

    # Move the upstream table readers intact. The external parser must not
    # change the requested pronunciation or restore ё a second time.
    reader = span(c, '  const auto path = [&directory]', '  dictionary_.emplace(')
    eh = span(c, '  // e_to_eh:', '  if (const auto span = data_reader->ReadTransientData(path(kHomographsFile)))')
    hyphens = span(c, '  for_each_row(kHyphenFile,', '  for_each_row(kNoPauseFile,')
    pauses = span(c, '  for_each_row(kNoPauseFile,', '  for_each_row(kHomographPriorsFile,')
    for block in (eh, hyphens, pauses):
        c = replace(c, block, '')
    c = replace(c, ') {\n  const std::pair<const char*, double> confidences', ''')
  : PulsarVoiceInput(directory, data_reader, !params.pulsar_accent ? Mode::DICTIONARY
                                              : params.pulsar_pause ? Mode::FULL : Mode::TEXT) {
  const std::pair<const char*, double> confidences''')
    reader = replace(reader, '  // A table that is not in the package is skipped.\n', '')
    reader = replace(reader, '    if (!span) {', '''    if (!span && (mode == Mode::VOICE || mode == Mode::PREPARED)) {
      throw std::runtime_error("missing voice table: " + name);
    }
    if (!span) {''')
    impl = '''PulsarVoiceInput::PulsarVoiceInput(
  const std::string& directory, const IDataReaderPtr& data_reader, Mode mode
) {
''' + reader + '''  if (mode == Mode::VOICE || mode == Mode::PREPARED || mode == Mode::FULL) {
''' + indent(eh + pauses, '  ') + '''  }
  if (mode == Mode::TEXT || mode == Mode::PREPARED || mode == Mode::FULL) {
''' + indent(hyphens, '  ') + '''  }
  if (mode == Mode::PREPARED) {
    yo_first_.clear();
  }
}

'''
    # Put the constructor after the original one, outside its resource filters.
    return h, c, marked, impl


def shared_lifetime(header_dir, source_dir):
    """Keep the original sentence queue, pauses, acoustic model and streaming.

    Only the external path skips normalization, stress and their model loads.
    """
    header = header_dir / 'interpreter.h'
    source = source_dir / 'interpreter.cpp'
    model = source_dir / 'acoustic/acoustic_model.cpp'
    h = replace(header.read_text(), '  bool StartSynthesis(', '''  bool PulsarOpenText(
    const TtsInterpreterParams& params, const IDataReaderPtr& reader,
    const std::map<std::string, EnvironmentPtr>* environments, bool prepared = false);
  void PulsarStartPrepared(const std::vector<vits::Piece>& pieces);
  void PulsarAttach(const vits::AcousticParams& acoustic, const IDataReaderPtr& reader,
                    const std::map<std::string, EnvironmentPtr>* environments);
  void PulsarDetach();
  std::string PulsarText(const std::string& text);
  bool StartSynthesis(''')
    h = replace(h, '  std::optional<vits::AcousticModel> acoustic_;', '''
  std::optional<vits::PulsarVoiceInput> voice_input_;
  std::optional<vits::AcousticModel> acoustic_;''')
    prefix = '''bool VitsTtsInterpreter::Initialize(
  const TtsInterpreterParams& params,
  const IDataReaderPtr& data_reader,
  const std::map<std::string, EnvironmentPtr>* environments
) {'''
    c = replace(source.read_text(), prefix, prefix + '''
  if (!PulsarOpenText(params, data_reader, environments)) {
    return false;
  }
  voice_input_.emplace(params_.text_path, data_reader, vits::PulsarVoiceInput::Mode::VOICE);
  acoustic_.emplace(params_.acoustic, data_reader, environments);
  return true;
}

bool VitsTtsInterpreter::PulsarOpenText(
  const TtsInterpreterParams& params,
  const IDataReaderPtr& data_reader,
  const std::map<std::string, EnvironmentPtr>* environments, bool prepared
) {''')
    c = replace(c, '  normalizer_.reset();', '  voice_input_.reset();\n  normalizer_.reset();')
    limits = span(c, '  // A slower speech has more frames:', '  normalizer_.emplace(')
    c = replace(c, limits, '')
    c = replace(c, '  auto stress_params = params_.stress;', limits + '''
  if (prepared) {
    params_.sentences = sentences;
    voice_input_.emplace(params_.text_path, data_reader, vits::PulsarVoiceInput::Mode::PREPARED);
    acoustic_.emplace(params_.acoustic, data_reader, environments);
    return true;
  }
  auto stress_params = params_.stress;
  stress_params.pulsar_pause = false;''')
    c = replace(c, '  const auto items = stresser_->Stress(sentence.text);',
                '''  const auto items = stresser_ ? stresser_->Stress(sentence.text)
                               : voice_input_->Parse(sentence.text);''')
    c = replace(c, 'stresser_->Prepare(items, alphabet_, &dropped)',
                'voice_input_->Prepare(items, alphabet_, &dropped)')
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
  voice_input_.emplace(params_.text_path, reader, vits::PulsarVoiceInput::Mode::VOICE);
  acoustic_.emplace(selected, reader, environments);
}

void VitsTtsInterpreter::PulsarDetach() {
  StopSynthesis();
  acoustic_.reset();
  voice_input_.reset();
}

void VitsTtsInterpreter::PulsarStartPrepared(const std::vector<vits::Piece>& pieces) {
  if (!IsReady() || stresser_ || !voice_input_) {
    throw std::logic_error("unexpected prepared synthesis");
  }
  StopSynthesis();
  speaker_ = voice_speaker_;
  auto sentences = vits::SplitSentences(pieces, params_.sentences);
  sentences_.assign(std::make_move_iterator(sentences.begin()), std::make_move_iterator(sentences.end()));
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
    marked = c.with_name('marked.cpp')
    a, b, marking, impl = voice_input(a, b, marked.read_text())
    # Filter by filename before the SDK opens each optional resource. The
    # native text model and its own label/vocabulary data are inseparable.
    b = replace(b, 'const auto path = [&directory](const std::string& name) {', '''const auto path = [&directory, &params](const std::string& name) {
    const bool disabled =
      (!params.pulsar_accent && (name == kOverridesFile ||
          name == kModelFile || name == kModelVocabularyFile ||
          name == kHomographsFile || name == kHomographPriorsFile ||
          name == kHomographModelFile || name == kSecondHomographModelFile ||
          name == kHomographVocabularyFile || name == kSecondHomographVocabularyFile ||
          name == kHomographVariantsFile || name == kHomographReadingsFile));
    if (disabled) return directory + "/.pulsar-disabled/" + name;''')
    b = replace(b, 'std::vector<StressItem> PulsarVoiceInput::Parse(',
                impl + 'std::vector<StressItem> PulsarVoiceInput::Parse(')
    # Standalone text model sessions default to one intra-op thread.
    # Preserve the SDK's default at all its other call sites.
    b = replace(b, 'params.mmap_models);', 'params.mmap_models, params.pulsar_threads);')
    text_h = h.with_name('text_model.h')
    text_c = c.with_name('text_model.cpp')
    th = replace(text_h.read_text(), 'bool in_place = false', 'bool in_place = false, int threads = 1')
    tc = replace(text_c.read_text(), 'bool in_place\n)', 'bool in_place, int threads\n)')
    tc = replace(tc, 'params.onnx_params.use_environment = environment;',
                 'params.onnx_params.use_environment = environment;\n  params.onnx_params.intra_op_num_threads = threads;')
    marked.write_text(marking)
    h.write_text(a)
    c.write_text(b)
    text_h.write_text(th)
    text_c.write_text(tc)
    shared_lifetime(h.parent.parent, c.parent.parent)
    print('FRONTEND_SDK_CONTRACT_OK')


if __name__ == '__main__':
    apply(Path(sys.argv[1]))
