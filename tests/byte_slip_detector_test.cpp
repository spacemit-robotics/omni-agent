/*
 * Copyright (C) 2026 SpacemiT (Hangzhou) Technology Co. Ltd.
 * SPDX-License-Identifier: Apache-2.0
 */

#include <cmath>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <iostream>
#include <random>
#include <string>
#include <vector>

#include "byte_slip_detector.hpp"

namespace {

constexpr int kRate = 16000;
constexpr int kChannels = 4;
constexpr size_t kCallbackFrames = 160;

void require(bool condition, const std::string& message) {
    if (!condition) {
        std::cerr << "FAIL: " << message << std::endl;
        std::exit(1);
    }
}

// 4 路 int16，像 SPV：ch0 硬件回采（不播放时几乎是 0），ch1-3 麦克风。每秒换一种情形。
std::vector<int16_t> capture(float seconds) {
    std::mt19937 rng(7);
    std::normal_distribution<double> noise(0.0, 1.0);
    const size_t frames = static_cast<size_t>(seconds * kRate);
    std::vector<int16_t> x(frames * kChannels);
    for (size_t f = 0; f < frames; ++f) {
        const int second = static_cast<int>(f / kRate);
        const double t = static_cast<double>(f) / kRate;
        double loop = 6.0 * noise(rng), mic = 30.0 * noise(rng);  // 安静
        switch (second % 5) {
            case 1:  // 说话
                mic += 3000.0 * std::sin(2 * M_PI * 220 * t) * (0.6 + 0.4 * std::sin(2 * M_PI * 4 * t));
                break;
            case 2:  // 机器人在播：回采和麦克风都大
                loop = 9000.0 * std::sin(2 * M_PI * 330 * t);
                mic += 12000.0 * std::sin(2 * M_PI * 330 * t + 0.5);
                break;
            case 3:  // 贴着麦克风喊，削顶
                mic = 60000.0 * std::sin(2 * M_PI * 180 * t);
                break;
            case 4:  // 数字静音
                loop = mic = 0.0;
                break;
        }
        auto clip = [](double v) { return static_cast<int16_t>(std::lround(std::clamp(v, -32768.0, 32767.0))); };
        x[f * kChannels] = clip(loop);
        for (int c = 1; c < kChannels; ++c) x[f * kChannels + c] = clip(mic * (1.0 - 0.1 * c));
    }
    return x;
}

// 从第 at_frame 帧里的一个字节起少一个字节：之后每个采样是前一个的高字节拼后一个的低字节
std::vector<int16_t> slip(const std::vector<int16_t>& x, size_t at_frame) {
    std::vector<uint8_t> bytes(x.size() * 2);
    std::memcpy(bytes.data(), x.data(), bytes.size());
    bytes.erase(bytes.begin() + static_cast<long>(at_frame * kChannels * 2 + 3));
    bytes.push_back(0);
    std::vector<int16_t> y(x.size());
    std::memcpy(y.data(), bytes.data(), bytes.size());
    return y;
}

// 按回调的大小喂，返回每次报错位时的帧号
std::vector<size_t> run(const std::vector<int16_t>& x) {
    omni_agent::ByteSlipDetector detector(static_cast<size_t>(kRate / 2) * kChannels);
    std::vector<float> buf(kCallbackFrames * kChannels);
    std::vector<size_t> hits;
    for (size_t f = 0; f + kCallbackFrames <= x.size() / kChannels; f += kCallbackFrames) {
        for (size_t i = 0; i < buf.size(); ++i) buf[i] = x[f * kChannels + i] / 32768.0f;  // 同 PortAudio
        if (detector.Feed(buf.data(), buf.size())) hits.push_back(f + kCallbackFrames);
    }
    return hits;
}

}  // namespace

int main() {
    const auto clean = capture(20.0f);
    require(run(clean).empty(), "a clean stream (quiet, speech, playback, clipping, silence) is never slipped");

    // 在说话的那一秒中间错位：1.5 s 内要报
    const size_t at = static_cast<size_t>(6.3 * kRate);
    const auto hits = run(slip(clean, at));
    require(!hits.empty(), "a slipped stream is reported");
    require(hits.front() > at, "nothing is reported before the slip");
    require(hits.front() - at <= static_cast<size_t>(1.5 * kRate), "the slip is reported within 1.5 s");

    // 错位以后一直不重开，就一直报（每 1 s 一次）
    require(hits.size() >= 2, "a stream that stays slipped keeps being reported");

    std::cout << "byte_slip_detector_test passed (first report "
        << 1000.0 * static_cast<double>(hits.front() - at) / kRate << " ms after the slip)" << std::endl;
    return 0;
}
