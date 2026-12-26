#pragma once
// Independently selected native text stages. A normalizer-only instance maps
// just the two word dictionaries needed for uppercase-word recognition.
#include "giga_edge/modules/tts/interpreter/backends/vits/text/english.h"
#include "giga_edge/modules/tts/interpreter/backends/vits/text/morph_dict.h"
#include "giga_edge/modules/tts/interpreter/backends/vits/text/normalizer.h"
#include "giga_edge/modules/tts/interpreter/backends/vits/text/stress.h"
#include <memory>
#include <optional>

namespace pulsar {
class TextFrontend {
 public:
  TextFrontend(const giga_edge::VitsTtsInterpreterParams& params,
               const giga_edge::IDataReaderPtr& reader, bool norm=true, bool stress=true) {
    if (stress) stresser_ = std::make_unique<giga_edge::vits::Stresser>(
        StressConfig(params), params.text_path, reader, nullptr);
    if (!norm) return;
    if (!stress) {
      auto data = reader->ReadPersistentData(params.text_path + "/stress.dict");
      if (!data) throw std::runtime_error("missing stress dictionary");
      dictionary_.emplace(std::move(data), "stress.dict", params.verify_dictionaries);
      if (auto yo = reader->ReadPersistentData(params.text_path + "/yo.dict"))
        yo_.emplace(std::move(yo), "yo.dict", params.verify_dictionaries);
    }
    english_ = giga_edge::vits::EnglishReader::Open(
        *reader, params.text_path + "/english.dict", params.verify_dictionaries);
    normalizer_ = std::make_unique<giga_edge::vits::TextNormalizer>(
        *reader, params.text_path, params.sentences,
        [this](std::string_view word) {
          auto reading = english_ ? english_->Read(word) : std::string{};
          return reading.empty() ? giga_edge::vits::Transliterate(word) : reading;
        },
        [this](std::string_view word) {
          return stresser_ ? stresser_->KnowsWord(word) :
              dictionary_->Find(word).has_value() || (yo_ && yo_->Find(word).has_value());
        },
        giga_edge::vits::LoadMorphWordInfo(*reader, params.text_path, params.verify_dictionaries));
  }

  std::string Normalized(std::string_view raw) {
    if (!normalizer_) throw std::runtime_error("normalization disabled");
    std::string result;
    for (const auto& sentence : normalizer_->Normalize(raw)) {
      if (!result.empty()) result += ' ';
      result += sentence.text;
    }
    return result;
  }

  std::string Stressed(std::string_view raw) {
    if (!stresser_) throw std::runtime_error("stress disabled");
    return giga_edge::vits::StressedText(stresser_->Stress(raw));
  }

  // Compatibility with the previous isolated experiment.
  std::string Normalize(std::string_view raw) {
    if (!normalizer_ || !stresser_) throw std::runtime_error("frontend disabled");
    std::string result;
    for (const auto& sentence : normalizer_->Normalize(raw)) {
      if (!result.empty()) result += ' ';
      result += Stressed(sentence.text);
    }
    return result;
  }

 private:
  static giga_edge::vits::StressParams StressConfig(const giga_edge::VitsTtsInterpreterParams& params) {
    auto stress = params.stress;
    stress.environment.clear();
    stress.verify_dictionaries = params.verify_dictionaries;
    return stress;
  }
  std::unique_ptr<giga_edge::vits::Stresser> stresser_;
  std::optional<giga_edge::vits::StressDict> dictionary_, yo_;
  std::unique_ptr<giga_edge::vits::EnglishReader> english_;
  std::unique_ptr<giga_edge::vits::TextNormalizer> normalizer_;
};
} // namespace pulsar
