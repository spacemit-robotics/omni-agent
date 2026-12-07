/*
 * Copyright (C) 2026 SpacemiT (Hangzhou) Technology Co. Ltd.
 * SPDX-License-Identifier: Apache-2.0
 */

#include <cmath>
#include <cstdlib>
#include <iostream>
#include <string>
#include <vector>

#include "peak_limiter.hpp"

namespace {

void require(bool condition, const std::string& message) {
    if (!condition) {
        std::cerr << "FAIL: " << message << std::endl;
        std::exit(1);
    }
}

std::vector<float> tone(int sample_rate, float seconds, float amplitude) {
    std::vector<float> x(static_cast<size_t>(sample_rate * seconds));
    for (size_t i = 0; i < x.size(); ++i) {
        x[i] = amplitude * static_cast<float>(std::sin(2.0 * M_PI * 440.0 * i / sample_rate));
    }
    return x;
}

}  // namespace

int main() {
    using omni_agent::limitPeaks;
    using omni_agent::peakLimitFromDbfs;
    constexpr int kRate = 48000;

    require(peakLimitFromDbfs(0.0f) == 0.0f, "0 dBFS means off");
    require(peakLimitFromDbfs(1.0f) == 0.0f && peakLimitFromDbfs(-40.0f) == 0.0f, "out of range means off");
    require(std::fabs(peakLimitFromDbfs(-6.0f) - 0.5012f) < 1e-3f, "-6 dBFS is about 0.501");

    const float limit = peakLimitFromDbfs(-3.0f);
    auto quiet = tone(kRate, 0.5f, 0.5f);
    auto before = quiet;
    limitPeaks(quiet, limit, kRate);
    require(quiet == before, "audio under the ceiling must not change");

    auto off = tone(kRate, 0.5f, 0.99f);
    before = off;
    limitPeaks(off, 0.0f, kRate);
    require(off == before, "limit 0 must leave audio untouched");

    // 0.5 s 中等音量，中间 50 ms 突然到满幅。
    auto x = tone(kRate, 0.5f, 0.5f);
    const size_t burst_start = kRate / 4, burst_end = burst_start + kRate / 20;
    for (size_t i = burst_start; i < burst_end; ++i) x[i] *= 1.98f;
    const auto original = x;
    limitPeaks(x, limit, kRate);

    float peak = 0.0f;
    for (float v : x) peak = std::max(peak, std::fabs(v));
    require(peak <= limit * 1.0001f, "peak must stay under the ceiling, got " + std::to_string(peak));

    const size_t attack = kRate * 2 / 1000, release = kRate * 60 / 1000;
    for (size_t i = 0; i + attack + 1 < burst_start; ++i) {
        require(x[i] == original[i], "audio well before the burst must not change");
    }
    for (size_t i = burst_end + release + 1; i < x.size(); ++i) {
        require(x[i] == original[i], "audio well after the burst must not change");
    }
    // 增益（输出 / 输入）在 (0, 1]，相邻采样最多变 1 / attack 采样数：没有突变就没有咔哒声。
    float prev_gain = -1.0f;
    for (size_t i = 0; i < x.size(); ++i) {
        if (std::fabs(original[i]) < 1e-3f) {
            prev_gain = -1.0f;
            continue;
        }
        const float gain = x[i] / original[i];
        require(gain > 0.0f && gain <= 1.0f, "gain must stay in (0, 1]");
        require(prev_gain < 0.0f || std::fabs(gain - prev_gain) <= 1.0f / attack + 1e-4f,
            "gain must ramp, not jump");
        prev_gain = gain;
    }

    std::cout << "PASS --peak-limiter" << std::endl;
    return 0;
}
