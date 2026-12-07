/*
 * Copyright (C) 2026 SpacemiT (Hangzhou) Technology Co. Ltd.
 * SPDX-License-Identifier: Apache-2.0
 */

/*
 * 播放峰值限幅
 *
 * 有的板子峰值接近满幅时输出会断 1~2 ms，听到咔哒声（SPV，2026-10-05 狗上 PCM 96：峰值超过约
 * -3 dBFS 出声，-3.9 dBFS 正常）。每段排队播放的音频整段先看一遍：增益在任何采样点都不超过
 * limit/|x|，峰值前 2 ms 降下来、峰值后 60 ms 回上去，只有最响的几个音节变小，增益变化本身不出声。
 */

#ifndef PEAK_LIMITER_HPP
#define PEAK_LIMITER_HPP

#include <algorithm>
#include <cmath>
#include <vector>

namespace omni_agent {

// dBFS 换成线性上限；0（关闭）或超出 (-40, 0) 返回 0。
inline float peakLimitFromDbfs(float dbfs) {
    if (!(dbfs < 0.0f && dbfs > -40.0f)) return 0.0f;
    return static_cast<float>(std::pow(10.0, dbfs / 20.0));
}

// limit <= 0 时不动。
inline void limitPeaks(std::vector<float>& x, float limit, int sample_rate) {
    if (limit <= 0.0f || x.size() < 2) return;
    float peak = 0.0f;
    for (float v : x) peak = std::max(peak, std::fabs(v));
    if (peak <= limit) return;
    const size_t n = x.size();
    std::vector<float> gain(n);
    for (size_t i = 0; i < n; ++i) {
        const float a = std::fabs(x[i]);
        gain[i] = a > limit ? limit / a : 1.0f;
    }
    const float attack = 1.0f / static_cast<float>(std::max(1, sample_rate * 2 / 1000));
    const float release = 1.0f / static_cast<float>(std::max(1, sample_rate * 60 / 1000));
    for (size_t i = n - 1; i-- > 0;) gain[i] = std::min(gain[i], gain[i + 1] + attack);
    for (size_t i = 1; i < n; ++i) gain[i] = std::min(gain[i], gain[i - 1] + release);
    for (size_t i = 0; i < n; ++i) x[i] *= gain[i];
}

}  // namespace omni_agent

#endif  // PEAK_LIMITER_HPP
