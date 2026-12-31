#pragma once
// Convert already spoken Russian text to the SDK's sentence splitter input.
// Keep "+" before the stressed vowel. The SDK owns the sentence budget,
// silence, hyphen groups, voice alphabet, pronunciation rules and prosody.
#include "giga_edge/modules/tts/interpreter/backends/vits/encoding.h"
#include "giga_edge/modules/tts/interpreter/backends/vits/text/letters.h"
#include "giga_edge/modules/tts/interpreter/backends/vits/text/sentence_splitter.h"
#include "giga_edge/modules/tts/interpreter/backends/vits/utf8.h"
#include <stdexcept>
#include <string>
#include <string_view>
#include <utility>
#include <vector>

namespace pulsar {
inline auto PreparedPieces(std::string_view input) {
  using namespace giga_edge::vits;
  std::vector<Piece> pieces;
  std::string word;
  bool space = false;
  const auto flush = [&]() {
    if (!word.empty()) {
      pieces.push_back({std::move(word), PieceKind::WORD, space});
      word.clear();
      space = false;
    }
  };
  const auto lower = [](char32_t c) -> char32_t {
    if (c >= U'А' && c <= U'Я') return c + (U'а' - U'А');
    return c == U'Ё' ? U'ё' : c;
  };
  for (size_t pos = 0; pos < input.size();) {
    const auto symbol = DecodeUtf8(input, pos);
    pos += symbol.size;
    auto c = lower(symbol.value);
    if (IsRussianLower(c)) {
      AppendUtf8(word, c);
      continue;
    }
    if (c == U'+') {
      if (pos == input.size() || !IsVowel(lower(DecodeUtf8(input, pos).value)))
        throw std::invalid_argument("invalid stress mark");
      word += '+';
      continue;
    }
    if (c == U'-' && !word.empty() && pos < input.size()) {
      const auto next = lower(DecodeUtf8(input, pos).value);
      if (IsRussianLower(next) || next == U'+') {
        word += '-';
        continue;
      }
    }
    flush();
    if (IsLetter(c) || (c >= U'0' && c <= U'9'))
      throw std::invalid_argument("unexpanded word in prepared text");
    if (c == U'—' || c == U'–') c = U'-';
    if (c == U'«' || c == U'»' || c == U'“' || c == U'”') c = U'"';
    if (c == U'…' || c == U';') c = U'.';
    if (std::u32string_view(U".?!").find(c) != std::u32string_view::npos) {
      // As in the SDK, a run such as "?!.." has one question ending.
      if (!pieces.empty() && pieces.back().kind == PieceKind::END) {
        if (c == U'?' || (c == U'!' && pieces.back().text == "."))
          pieces.back().text = static_cast<char>(c);
      } else {
        pieces.push_back({std::string(1, static_cast<char>(c)), PieceKind::END, space});
      }
    } else if (c == U',' || c == U':' || c == U'-') {
      pieces.push_back({std::string(1, static_cast<char>(c)), PieceKind::CLAUSE, space});
    } else if (c == U'(' || c == U')' || c == U'"') {
      pieces.push_back({std::string(1, static_cast<char>(c)), PieceKind::MARK, space});
    } else {
      space = true;
      continue;
    }
    space = false;
  }
  flush();
  return pieces;
}
} // namespace pulsar
