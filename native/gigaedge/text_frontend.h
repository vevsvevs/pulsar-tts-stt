#pragma once
// One native text object, independently enabled stages. No acoustic model.
#include "giga_edge/modules/tts/interpreter/backends/vits/text/english.h"
#include "giga_edge/modules/tts/interpreter/backends/vits/text/morph_dict.h"
#include "giga_edge/modules/tts/interpreter/backends/vits/text/normalizer.h"
#include "giga_edge/modules/tts/interpreter/backends/vits/text/stress.h"
#include <map>
#include <memory>
#include <stdexcept>

namespace pulsar {
class TextFrontend {
 public:
  TextFrontend(const giga_edge::VitsTtsInterpreterParams& params,
               const giga_edge::IDataReaderPtr& reader, const std::string& stages="")
      : stages_(stages.empty() ? "nfyhdu" : stages == "s" ? "yhdu" :
          stages == "ns" ? "nfyhdu" : stages) {
    auto has=[&](char c) { return stages_.find(c)!=std::string::npos; };
    if (has('n') || has('y') || has('h') || has('d') || has('u')) {
      auto stress=params.stress;
      stress.environment.clear();
      stress.verify_dictionaries=params.verify_dictionaries;
      // The Giga normalizer also consults these dictionaries for upper-case
      // abbreviations. This is the same mapping, never another Stresser.
      stress.pulsar_dictionary=has('d') || has('n');
      stress.pulsar_lexical_rules=has('d');
      stress.pulsar_pause=false;
      stress.pulsar_yo=has('y') || has('n');
      stress.pulsar_homographs=has('h');
      stress.pulsar_unknown=has('u');
      if (has('h')) stress.homographs=giga_edge::vits::HomographMode::RULES_THEN_MODEL;
      stresser_=std::make_unique<giga_edge::vits::Stresser>(stress,params.text_path,reader,nullptr);
    }
    if (has('f')) {
      english_=giga_edge::vits::EnglishReader::Open(
        *reader,params.text_path+"/english.dict",params.verify_dictionaries);
      if (!english_) throw std::runtime_error("missing selected English dictionary");
    }
    if (has('n')) {
      normalizer_=std::make_unique<giga_edge::vits::TextNormalizer>(
        *reader,params.text_path,params.sentences,
        [this](std::string_view word) {
          if (auto it=translations_.find(word);it!=translations_.end()) return it->second;
          if (!english_) {
            // Mapping is built by the selected Pulsar foreign stage before
            // this call; a miss permits SDK's intrinsic spelled-letter fallback.
            return std::string{};
          }
          return Foreign(word);
        },
        [this](std::string_view word) { return stresser_->KnowsWord(word); },
        giga_edge::vits::LoadMorphWordInfo(*reader,params.text_path,params.verify_dictionaries));
    }
  }

  std::string Foreign(std::string_view raw) const {
    if (!english_) throw std::runtime_error("foreign stage disabled");
    auto reading=english_->Read(raw);
    return reading.empty() ? giga_edge::vits::Transliterate(raw) : reading;
  }

  std::string Normalized(std::string_view raw) {
    if (!normalizer_) throw std::runtime_error("normalization disabled");
    translations_.clear();
    // NUL separates original text from per-word external reader answers.
    auto separator=raw.find('\0');
    if (separator!=std::string_view::npos) {
      auto rows=raw.substr(separator+1);
      raw=raw.substr(0,separator);
      while (!rows.empty()) {
        auto end=rows.find('\n');
        auto row=rows.substr(0,end);
        auto tab=row.find('\t');
        if (tab==std::string_view::npos) throw std::runtime_error("bad reader map");
        translations_.emplace(std::string(row.substr(0,tab)),std::string(row.substr(tab+1)));
        if (end==std::string_view::npos) break;
        rows.remove_prefix(end+1);
      }
    }
    std::string result;
    for (const auto& sentence:normalizer_->Normalize(raw)) {
      if (!result.empty()) result+=' ';
      result+=sentence.text;
    }
    return result;
  }

  std::string Stage(std::string_view raw,char stage) {
    if (!stresser_) throw std::runtime_error("stress stage disabled");
    char enabled=static_cast<char>(stage-'A'+'a');
    if (stages_.find(enabled)==std::string::npos) throw std::runtime_error("unselected text stage");
    return giga_edge::vits::StressedText(stresser_->PulsarStage(raw,stage));
  }

  std::string Stressed(std::string_view raw) {
    if (!stresser_) throw std::runtime_error("stress disabled");
    return giga_edge::vits::StressedText(stresser_->Stress(raw));
  }

  // Compatibility with the original isolated experiment.
  std::string Normalize(std::string_view raw) {
    if (!normalizer_ || !stresser_) throw std::runtime_error("frontend disabled");
    return Stressed(Normalized(raw));
  }

 private:
  std::string stages_;
  std::map<std::string,std::string,std::less<>> translations_;
  std::unique_ptr<giga_edge::vits::Stresser> stresser_;
  std::unique_ptr<giga_edge::vits::EnglishReader> english_;
  std::unique_ptr<giga_edge::vits::TextNormalizer> normalizer_;
};
} // namespace pulsar
