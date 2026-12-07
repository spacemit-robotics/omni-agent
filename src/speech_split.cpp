/*
 * Copyright (C) 2026 SpacemiT (Hangzhou) Technology Co. Ltd.
 * SPDX-License-Identifier: Apache-2.0
 */

#include "speech_split.hpp"

#include <algorithm>
#include <cctype>
#include <cstring>

namespace omni_agent {
namespace {

// 句末的全角标点（UTF-8）：。！？；，：
const char* const kWideBreaks[] = {
    "\xE3\x80\x82", "\xEF\xBC\x81", "\xEF\xBC\x9F", "\xEF\xBC\x9B", "\xEF\xBC\x8C", "\xEF\xBC\x9A"};

size_t charLen(unsigned char c) {
    if (c < 0x80) return 1;
    if ((c & 0xE0) == 0xC0) return 2;
    if ((c & 0xF0) == 0xE0) return 3;
    if ((c & 0xF8) == 0xF0) return 4;
    return 1;
}

bool isDigit(const std::string& s, size_t i) {
    return i < s.size() && std::isdigit(static_cast<unsigned char>(s[i]));
}

// 第 i 个字节起的这个字符之后要不要切；len 是这个字符的字节数。
bool breaksAfter(const std::string& s, size_t i, size_t len) {
    if (len == 3) {
        for (const char* w : kWideBreaks) {
            if (std::memcmp(s.data() + i, w, 3) == 0) return true;
        }
        return false;
    }
    if (len != 1) return false;
    const char c = s[i];
    if (c == '!' || c == '?' || c == ';') return true;
    const bool between_digits = i > 0 && isDigit(s, i - 1) && isDigit(s, i + 1);
    if (c == ',' || c == ':') return !between_digits;
    if (c == '.') return !between_digits && (i + 1 >= s.size() || std::isspace(static_cast<unsigned char>(s[i + 1])));
    return false;
}

std::string trim(const std::string& s) {
    const size_t b = s.find_first_not_of(" \t\r\n");
    if (b == std::string::npos) return "";
    const size_t e = s.find_last_not_of(" \t\r\n");
    return s.substr(b, e - b + 1);
}

// 有没有字（不只是标点和空白）。
bool hasWord(const std::string& s) {
    for (size_t i = 0; i < s.size();) {
        const size_t len = charLen(static_cast<unsigned char>(s[i]));
        if (len > 1) {
            bool punct = false;
            for (const char* w : kWideBreaks) {
                if (i + 3 <= s.size() && std::memcmp(s.data() + i, w, 3) == 0) punct = true;
            }
            if (!punct && std::memcmp(s.data() + i, "\xE3\x80\x81", 3) != 0) return true;  // 、
        } else if (std::isalnum(static_cast<unsigned char>(s[i]))) {
            return true;
        }
        i += len;
    }
    return false;
}

size_t countChars(const std::string& s) {
    size_t n = 0;
    for (size_t i = 0; i < s.size(); i += charLen(static_cast<unsigned char>(s[i]))) ++n;
    return n;
}

// 第一句太长时在顿号处先切一刀，让第一段尽快出声；顿号前至少 kMinHead 个字，免得切出"嗯、"。
constexpr size_t kFirstMaxChars = 12;
constexpr size_t kMinHead = 3;

void splitLongFirst(std::vector<std::string>& out) {
    if (out.empty() || countChars(out[0]) <= kFirstMaxChars) return;
    const std::string& first = out[0];
    size_t chars = 0;
    for (size_t i = 0; i < first.size(); i += charLen(static_cast<unsigned char>(first[i]))) {
        ++chars;
        if (chars > kMinHead && first.compare(i, 3, "\xE3\x80\x81") == 0 && i + 3 < first.size()) {
            std::string head = first.substr(0, i + 3), tail = first.substr(i + 3);
            out[0] = head;
            out.insert(out.begin() + 1, tail);
            return;
        }
    }
}

}  // namespace

std::vector<std::string> splitSpeech(const std::string& text) {
    std::vector<std::string> out;
    std::string cur;
    auto flush = [&]() {
        const std::string piece = trim(cur);
        cur.clear();
        if (piece.empty()) return;
        if (!hasWord(piece)) {
            if (out.empty()) {
                cur = piece;  // 开头只有标点：留给下一句
            } else {
                out.back() += piece;  // 只有标点：并到前一句
            }
            return;
        }
        out.push_back(piece);
    };
    for (size_t i = 0; i < text.size();) {
        const size_t len = std::min(charLen(static_cast<unsigned char>(text[i])), text.size() - i);
        cur.append(text, i, len);
        const bool cut = breaksAfter(text, i, len);
        i += len;
        if (cut) flush();
    }
    flush();
    if (!cur.empty()) out.push_back(cur);  // 整段只有标点
    splitLongFirst(out);
    return out;
}

}  // namespace omni_agent
