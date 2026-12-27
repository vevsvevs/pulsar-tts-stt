#pragma once
// Model-specific representation only: no normalizer, dictionaries or stress
// inference. The shared frontend has already selected all pronunciation marks.
#include "giga_edge/modules/tts/interpreter/backends/vits/prepared_sentence.h"
#include "giga_edge/modules/tts/interpreter/backends/vits/utf8.h"
#include <stdexcept>
#include <string>
#include <string_view>

namespace pulsar {
inline void AppendPreparedUtf8(std::string& out,char32_t c) {
  if(c<0x80) out.push_back(static_cast<char>(c));
  else if(c<0x800) {
    out.push_back(static_cast<char>(0xc0|(c>>6)));
    out.push_back(static_cast<char>(0x80|(c&63)));
  } else if(c<0x10000) {
    out.push_back(static_cast<char>(0xe0|(c>>12)));
    out.push_back(static_cast<char>(0x80|((c>>6)&63)));
    out.push_back(static_cast<char>(0x80|(c&63)));
  } else throw std::runtime_error("unexpected acoustic symbol");
}
inline auto Prepared(std::string_view input, std::u32string_view alphabet) {
  using namespace giga_edge::vits;
  PreparedSentence result;
  bool accent = false, in_word = false;
  size_t pb = 0, mb = 0;
  auto finish = [&]() {
    if (in_word) {
      result.words.push_back({{pb, result.plain.size()-pb}, {mb, result.marked.size()-mb}});
      in_word = false;
    }
  };
  auto append_mark = [&](char32_t c) {
    if (alphabet.find(c) != std::u32string_view::npos) AppendPreparedUtf8(result.marked, c);
  };
  auto space = [&]() {
    if (!result.plain.empty() && result.plain.back() != ' ') {
      result.plain += ' ';
      result.marked += ' ';
    }
  };
  const auto vowels = std::u32string_view(U"аеёиоуыэюя");
  for (size_t pos=0; pos<input.size();) {
    auto sym = DecodeUtf8(input,pos); pos += sym.size;
    char32_t c=sym.value;
    if (c==U'+') { accent=true; continue; }
    if (c>=U'А' && c<=U'Я') c += U'а'-U'А';
    if (c==U'Ё') c=U'ё';
    if ((c>=U'а' && c<=U'я') || c==U'ё') {
      if (!in_word) { pb=result.plain.size(); mb=result.marked.size(); in_word=true; }
      AppendPreparedUtf8(result.plain,c);
      const bool stressed=(accent && vowels.find(c)!=std::u32string_view::npos) || c==U'ё';
      char32_t spoken = stressed ? (c==U'ё' ? U'Ё' : c-(U'а'-U'А')) : c;
      if (alphabet.find(spoken)==std::u32string_view::npos) spoken=c;
      if (alphabet.find(spoken)==std::u32string_view::npos) throw std::runtime_error("unsupported Russian letter");
      AppendPreparedUtf8(result.marked,spoken);
      accent=false; continue;
    }
    accent=false;
    // Keep hyphenated word ranges aligned; standalone dashes become marks.
    if (c==U'-' && in_word && pos<input.size()) {
      auto next=DecodeUtf8(input,pos).value;
      if ((next>=U'а'&&next<=U'я') || next==U'ё' || next==U'+'
          || (next>=U'А'&&next<=U'Я') || next==U'Ё') {
        result.plain+='-'; append_mark(U'-'); continue;
      }
    }
    finish();
    if (c==U'—' || c==U'–') c=U'-';
    if (c==U'«'||c==U'»'||c==U'“'||c==U'”') c=U'"';
    if (c==U'…') c=U'.';
    if (std::u32string_view(U".,;:?!-()\"").find(c)!=std::u32string_view::npos) {
      if (std::u32string_view(U".,;:?!").find(c)!=std::u32string_view::npos
          && !result.plain.empty() && result.plain.back()==' ') {
        result.plain.pop_back();
        if (!result.marked.empty() && result.marked.back()==' ') result.marked.pop_back();
      }
      if (std::u32string_view(U",;:").find(c)!=std::u32string_view::npos) append_mark(U'^');
      AppendPreparedUtf8(result.plain,c); append_mark(c);
      if (std::u32string_view(U".?!").find(c)!=std::u32string_view::npos && pos<input.size())
        append_mark(U'^');
    } else {
      space();
    }
  }
  finish();
  CheckWords(result);
  return result;
}
} // namespace pulsar
