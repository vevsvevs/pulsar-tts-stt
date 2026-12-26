"""Build adapter for the pinned SDK; fail closed if an upstream contract shifts.

Keep the upstream normal behavior ('A') for its public interpreter. The
private Pulsar bridge selects discrete stages and opens only needed resources.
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
    if 'PulsarStage' in a:
        raise ValueError('SDK checkout already modified')
    a = replace(a, 'bool mmap_models = false;', '''bool mmap_models = false;
  // Pulsar private selection; original SDK defaults remain unchanged.
  bool pulsar_dictionary = true;
  bool pulsar_lexical_rules = true;
  bool pulsar_pause = true;
  bool pulsar_yo = true;
  bool pulsar_homographs = true;
  bool pulsar_unknown = true;''')
    a = replace(a, '  std::vector<StressItem> Stress(std::string_view text);',
                '  std::vector<StressItem> Stress(std::string_view text);\n  std::vector<StressItem> PulsarStage(std::string_view text, char stage);')
    a = replace(a, 'Parse(std::string_view text) const;', 'Parse(std::string_view text, bool dictionary = true) const;')
    a = replace(a, 'void StressWord(StressItem& part);', "void StressWord(StressItem& part, char stage = 'A');")
    # Filter by filename before the SDK opens each optional resource. The
    # native text model and its own label/vocabulary data are inseparable.
    b = replace(b, 'const auto path = [&directory](const std::string& name) {', '''const auto path = [&directory, &params](const std::string& name) {
    const bool disabled =
      (!params.pulsar_yo && (name == kYoFile || name == kYoExtraFile)) ||
      (!params.pulsar_dictionary && name == kDictionaryFile) ||
      (!params.pulsar_lexical_rules && (name == kOverridesFile || name == kHyphenFile || name == kEToEhFile)) ||
      (!params.pulsar_pause && name == kNoPauseFile) ||
      (!params.pulsar_unknown && (name == kModelFile || name == kModelVocabularyFile)) ||
      (!params.pulsar_homographs && (name == kHomographsFile || name == kHomographPriorsFile || name == kHomographModelFile || name == kSecondHomographModelFile ||
          name == kHomographVocabularyFile || name == kSecondHomographVocabularyFile ||
          name == kHomographVariantsFile || name == kHomographReadingsFile));
    if (disabled) return directory + "/.pulsar-disabled/" + name;''')
    b = replace(b, '  dictionary_.emplace(\n    EnsureNotNull', '  if (params.pulsar_dictionary) dictionary_.emplace(\n    EnsureNotNull')
    b = replace(b, 'Stresser::Parse(std::string_view text) const', 'Stresser::Parse(std::string_view text, bool dictionary) const')
    b = replace(b, "word.find('-') != std::string_view::npos && found != overrides_.end()", "dictionary && word.find('-') != std::string_view::npos && found != overrides_.end()")
    b = replace(b, 'if (group.size() > 1) {', 'if (dictionary && group.size() > 1) {')
    # KnowsWord() and compound lookup tolerate an unselected word dictionary.
    b = replace(b, 'if (auto marks = dictionary_->Find(stem + ending)) {','if (auto marks = dictionary_ ? dictionary_->Find(stem + ending) : std::nullopt) {')
    b = replace(b, 'void Stresser::StressWord(StressItem& part) {','void Stresser::StressWord(StressItem& part, char stage) {')
    b = replace(b, 'found != overrides_.end()) {\n    SetVariant', "stage != 'U' && found != overrides_.end()) {\n    SetVariant")
    b = replace(b, 'part.compound && StressCompound(part)', "stage != 'U' && part.compound && StressCompound(part)")
    b = replace(b, 'const auto marks = dictionary_->Find(part.text); marks && MarksVowel(part.text, *marks)', "const auto marks = dictionary_ && stage != 'U' ? dictionary_->Find(part.text) : std::nullopt; marks && MarksVowel(part.text, *marks)")
    b = replace(b, '  } else if (model_ && letters <= model_->MaxLetters()) {', "  } else if (stage == 'D') {\n    return; // still unresolved, not a dictionary hit\n  } else if (model_ && letters <= model_->MaxLetters()) {")
    # Keep original ReadHomographs (rules, probabilities, candidate readings,
    # and fallback) untouched. The H stage calls it in the upstream order.
    marker = '} // namespace giga_edge::vits'
    b = replace(b, marker, '''std::vector<StressItem> Stresser::PulsarStage(std::string_view text, char stage) {
  auto items = Parse(text, stage == 'D');
  std::vector<StressItem*> parts;
  for (auto& item : items) if (item.is_word) {
    if (stage == 'Y') RestoreYo(item);
    parts.push_back(&item);
  }
  if (stage == 'H') ReadHomographs(items, parts);
  if (stage == 'D' || stage == 'U') {
    for (auto* part : parts) if (part->source == StressSource::NONE) StressWord(*part, stage);
  }
  return items;
}

''' + marker)
    # Adjust dictionary checks exactly; do not silently adapt unknown shapes.
    b = replace(b, 'if (dictionary_->Find(word))', 'if (dictionary_ && dictionary_->Find(word))')
    h.write_text(a)
    c.write_text(b)
    print('FRONTEND_SDK_CONTRACT_OK')


if __name__ == '__main__':
    apply(Path(sys.argv[1]))
