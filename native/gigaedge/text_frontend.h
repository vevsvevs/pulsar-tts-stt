#pragma once

// Text-only use of the pinned SDK: deliberately no voice.json, BERT, VITS
// acoustic model, or audio engine. The caller owns the length-framed I/O.
#include "giga_edge/modules/tts/interpreter/backends/vits/text/english.h"
#include "giga_edge/modules/tts/interpreter/backends/vits/text/morph_dict.h"
#include "giga_edge/modules/tts/interpreter/backends/vits/text/normalizer.h"
#include "giga_edge/modules/tts/interpreter/backends/vits/text/stress.h"

namespace pulsar {
class TextFrontend {
 public:
  TextFrontend(const giga_edge::VitsTtsInterpreterParams& params,
               const giga_edge::IDataReaderPtr& reader)
      : stresser_(StressConfig(params), params.text_path, reader, nullptr),
        english_(giga_edge::vits::EnglishReader::Open(
            *reader, params.text_path + "/english.dict", params.verify_dictionaries)),
        normalizer_(*reader, params.text_path, params.sentences,
                    [this](std::string_view word) {
                      auto reading = english_ ? english_->Read(word) : std::string{};
                      return reading.empty() ? giga_edge::vits::Transliterate(word) : reading;
                    },
                    [this](std::string_view word) { return stresser_.KnowsWord(word); },
                    giga_edge::vits::LoadMorphWordInfo(
                        *reader, params.text_path, params.verify_dictionaries)) {}

  std::string Normalize(std::string_view raw) {
    std::string result;
    for (const auto& sentence : normalizer_.Normalize(raw)) {
      if (!result.empty()) result += ' ';
      result += giga_edge::vits::StressedText(stresser_.Stress(sentence.text));
    }
    return result;
  }

 private:
  static giga_edge::vits::StressParams StressConfig(const giga_edge::VitsTtsInterpreterParams& params) {
    auto stress = params.stress;
    stress.environment.clear(); // private one-thread text sessions, as in the standalone TTS bridge
    stress.verify_dictionaries = params.verify_dictionaries;
    return stress;
  }
  giga_edge::vits::Stresser stresser_;
  std::unique_ptr<giga_edge::vits::EnglishReader> english_;
  giga_edge::vits::TextNormalizer normalizer_;
};
}  // namespace pulsar
