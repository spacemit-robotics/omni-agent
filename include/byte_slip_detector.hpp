/*
 * Copyright (C) 2026 SpacemiT (Hangzhou) Technology Co. Ltd.
 * SPDX-License-Identifier: Apache-2.0
 */

/*
 * 采集流错了一个字节
 *
 * SPV 的 S16 采集流会突然少一个字节（go2edu 2026-11-09 三次，都在 0-7 核占满的时候），之后每个采样都是
 * 前一个采样的高字节拼上后一个的低字节：所有通道变成满幅白噪声，KWS、VAD 全聋，直到采集流重开。
 * omni 的队列没丢帧，PortAudio 按整帧读，字节是在它下面丢的（驱动、USB 或板子），这里只能发现了重开。
 *
 * 把字节往后错一位重新拼，错位的流就还原成正常的声音，正常的流反而拼成满幅噪声。每 0.5 s 比一次两种拼法
 * 的能量。11-09 的录音（4 路，0.5 s 一窗）：正常 9664 窗，原样/重拼的 RMS 比最大 0.56；错位 8024 窗最小 1.71。
 * 削顶的采样不算：连着削顶的两个采样重拼出来很小（0x7FFF 0x7FFF → 0xFF7F），满幅方波会被当成错位。
 */

#ifndef BYTE_SLIP_DETECTOR_HPP
#define BYTE_SLIP_DETECTOR_HPP

#include <algorithm>
#include <cmath>
#include <cstddef>
#include <cstdint>

namespace omni_agent {

class ByteSlipDetector {
public:
    // window_samples：一窗的采样数（各通道加起来），取 0.5 s。
    explicit ByteSlipDetector(size_t window_samples) : window_(std::max<size_t>(window_samples, 1)) {}

    // x：PortAudio 交来的交织采样（int16 / 32768）。连着两窗像错位时返回 true，然后重新数。
    bool Feed(const float* x, size_t n) {
        bool slipped = false;
        for (size_t i = 0; i < n; ++i) {
            const long v = std::lround(static_cast<double>(x[i]) * 32768.0);
            const auto s = static_cast<int16_t>(std::clamp(v, -32768L, 32767L));
            const auto u = static_cast<uint16_t>(s);
            const auto repaired = static_cast<int16_t>(static_cast<uint16_t>((prev_ >> 8) | ((u & 0xFFu) << 8)));
            const bool clipped = std::abs(static_cast<int>(s)) >= kClip ||
                std::abs(static_cast<int>(static_cast<int16_t>(prev_))) >= kClip;
            prev_ = u;
            if (!clipped) {
                as_is_ += static_cast<double>(s) * s;
                repaired_ += static_cast<double>(repaired) * repaired;
                ++used_;
            }
            if (++count_ < window_) continue;
            const bool loud = used_ > window_ / 2 && as_is_ >= kMinRms * kMinRms * static_cast<double>(used_);
            run_ = (loud && as_is_ > repaired_) ? run_ + 1 : 0;
            as_is_ = repaired_ = 0.0;
            count_ = used_ = 0;
            if (run_ >= kSlippedWindows) {
                run_ = 0;
                slipped = true;
            }
        }
        return slipped;
    }

    // 流重开以后调：上一个流的字节不再拼进来。
    void Reset() {
        prev_ = 0;
        as_is_ = repaired_ = 0.0;
        count_ = used_ = 0;
        run_ = 0;
    }

private:
    static constexpr int kClip = 32000;
    // 错位的流是满幅噪声（11-09 最小 RMS 4563）；更小的窗不判，静音时两种拼法都是 0
    static constexpr double kMinRms = 2000.0;
    static constexpr int kSlippedWindows = 2;

    size_t window_;
    uint16_t prev_ = 0;
    double as_is_ = 0.0;
    double repaired_ = 0.0;
    size_t count_ = 0;
    size_t used_ = 0;
    int run_ = 0;
};

}  // namespace omni_agent

#endif  // BYTE_SLIP_DETECTOR_HPP
