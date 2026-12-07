/*
 * Copyright (C) 2026 SpacemiT (Hangzhou) Technology Co. Ltd.
 * SPDX-License-Identifier: Apache-2.0
 */

#include <cstdlib>
#include <iostream>
#include <string>
#include <vector>

#include "speech_split.hpp"

namespace {

void expect(const std::string& text, const std::vector<std::string>& want) {
    const auto got = omni_agent::splitSpeech(text);
    if (got != want) {
        std::cerr << "FAIL: \"" << text << "\" ->";
        for (const auto& s : got) std::cerr << " [" << s << "]";
        std::cerr << std::endl;
        std::exit(1);
    }
}

}  // namespace

int main() {
    expect("", {});
    expect("   ", {});
    expect("好", {"好"});
    expect("好，往前走两米。", {"好，", "往前走两米。"});
    expect("往前走 0.5 米，再转 90 度。", {"往前走 0.5 米，", "再转 90 度。"});
    expect("现在是10:30，电量1,000毫安。", {"现在是10:30，", "电量1,000毫安。"});
    expect("我会走路、原地转身、导航，还能跳一下。想让我试试哪个？",
        {"我会走路、", "原地转身、导航，", "还能跳一下。", "想让我试试哪个？"});  // 第一句 13 个字，在顿号处再切
    expect("往前走两米、再坐下，好吗？", {"往前走两米、再坐下，", "好吗？"});  // 第一句不到 12 个字，不切
    expect("我会走路、原地转身、自己导航去客厅厨房门口充电桩，会坐下。",
        {"我会走路、", "原地转身、自己导航去客厅厨房门口充电桩，", "会坐下。"});
    expect("嗯、我想想这件事情到底应该怎么办才好，好吗？", {"嗯、我想想这件事情到底应该怎么办才好，", "好吗？"});
    expect("那边是指客厅、厨房、门口还是充电桩呀？", {"那边是指客厅、", "厨房、门口还是充电桩呀？"});
    expect("后面的长句客厅、厨房、门口、充电桩都不切。好的，那边是指客厅、厨房、门口还是充电桩呀？",
        {"后面的长句客厅、", "厨房、门口、充电桩都不切。", "好的，", "那边是指客厅、厨房、门口还是充电桩呀？"});
    expect("你好！！我在。", {"你好！！", "我在。"});
    expect("OK. Let's go! Ready?", {"OK.", "Let's go!", "Ready?"});
    expect("版本 v1.2 已就绪", {"版本 v1.2 已就绪"});
    expect("没有标点的一整句话", {"没有标点的一整句话"});
    expect("……好的", {"……好的"});
    expect("。好", {"。好"});
    expect("！", {"！"});
    std::cout << "PASS --speech-split" << std::endl;
    return 0;
}
