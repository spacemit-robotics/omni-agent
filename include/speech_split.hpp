/*
 * Copyright (C) 2026 SpacemiT (Hangzhou) Technology Co. Ltd.
 * SPDX-License-Identifier: Apache-2.0
 */

/*
 * 播报分句
 *
 * 总线 say 收到的是一整段话。整段合成完才开始播，开口要等整段的合成时间（Matcha zh-en RTF 约 0.23，
 * 10 s 的话要等 2.2 s）。按句切开，第一句合成完就播，后面的边播边合成。
 *
 * 在 。！？；，： 和 ASCII ! ? ; , : 之后切；顿号 、 不切（切得太碎）。ASCII 的 . , : 在两个数字之间不切
 * （0.5 米、1,000、10:30），. 只在后面是空白或文末时切（英文句号）。只有标点、没有字的片段并到前一句。
 * 第一句超过 12 个字时在第一个顿号处再切一刀（顿号前至少 3 个字），让第一段尽快出声。
 */

#ifndef SPEECH_SPLIT_HPP
#define SPEECH_SPLIT_HPP

#include <string>
#include <vector>

namespace omni_agent {

std::vector<std::string> splitSpeech(const std::string& text);

}  // namespace omni_agent

#endif  // SPEECH_SPLIT_HPP
