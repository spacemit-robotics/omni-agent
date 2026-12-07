/*
 * Copyright (C) 2026 SpacemiT (Hangzhou) Technology Co. Ltd.
 * SPDX-License-Identifier: Apache-2.0
 */

/*
 * 本机语音总线
 *
 * Unix 域套接字，每行一个 JSON。omni_agent 把唤醒、收音、识别、对话轮次等事件推给所有连接方，
 * 并接收少量指令（say / cancel / wake / status）。协议见 README「语音总线」。
 *
 * 事件按 seq 顺序、无缺口地送达；某个连接积压超过 kMaxQueuedBytes 时直接断开它，
 * 重连后从 hello 里的当前状态重新开始，不影响其他连接和音频线程。
 */

#ifndef VOICE_BUS_HPP
#define VOICE_BUS_HPP

#include <cstddef>
#include <cstdint>
#include <functional>
#include <memory>
#include <string>

#include <nlohmann/json.hpp>

namespace omni_agent {

struct VoiceBusReply {
    bool ok = true;
    std::string code = "ok";
    std::string message;
    nlohmann::json data = nlohmann::json::object();
};

VoiceBusReply VoiceBusError(const std::string& code, const std::string& message);

struct VoiceBusCommand {
    nlohmann::json id;  // 原样回带：字符串或非负整数
    std::string name;
    nlohmann::json args = nlohmann::json::object();
};

// 解析客户端发来的一行。失败时返回 false，*error 为 bad_request 回复；能读到的 id 仍写入 cmd->id。
bool ParseVoiceBusCommand(const std::string& line, VoiceBusCommand* cmd, VoiceBusReply* error);

// 以下编码结果都以 '\n' 结尾。stamp_ns 为 CLOCK_MONOTONIC（steady_clock）纳秒。
std::string EncodeVoiceBusEvent(
        uint64_t seq, int64_t stamp_ns, const std::string& name, const nlohmann::json& data);
std::string EncodeVoiceBusReply(const nlohmann::json& id, const VoiceBusReply& reply);

// $XDG_RUNTIME_DIR/omni_agent/voice.sock；没有 XDG_RUNTIME_DIR 时用 ~/.cache/omni_agent/voice.sock。
// HOME 也没有时返回空串。
std::string DefaultVoiceBusPath();

class VoiceBus {
public:
    // 在总线线程上调用，不能阻塞，也不能调用 Stop()；可以调用 Publish()。
    using CommandHandler = std::function<VoiceBusReply(const std::string& name, const nlohmann::json& args)>;
    // 给 hello 和 status 提供当前状态；在总线线程上调用，不能调用 Publish()。
    using StateProvider = std::function<nlohmann::json()>;

    static constexpr int kProtocolVersion = 1;
    static constexpr size_t kMaxClients = 8;
    static constexpr size_t kMaxLineBytes = 64 * 1024;
    static constexpr size_t kMaxQueuedBytes = 1024 * 1024;

    VoiceBus();
    ~VoiceBus();

    VoiceBus(const VoiceBus&) = delete;
    VoiceBus& operator=(const VoiceBus&) = delete;

    // 须在 Start() 之前设置。status 指令由总线自己用 StateProvider 回复，不会传给 CommandHandler。
    void SetCommandHandler(CommandHandler handler);
    void SetStateProvider(StateProvider provider);

    // 须在 Start() 之前设置。group 非空时 socket 是 0660、属组为 group，同组的进程也能连；
    // 本次新建的父目录 0750、属组同，已存在的目录不改（要让这个组能进入）。
    // 组不存在、或者进程改不了属组（不在这个组里）时 Start() 失败，不会退回 0600。
    void SetSocketGroup(const std::string& group);

    // 绑定 socket_path（父目录不存在时按 0700 创建，socket 本身 0600；设了组见 SetSocketGroup）。
    // 路径上已有活着的总线、或者不是 socket 的文件时失败；残留的死 socket 会被删除后重建。
    bool Start(const std::string& socket_path, std::string* error);
    // 尽力把已排队的事件发出去后关闭所有连接，并删除自己创建的 socket 文件。
    void Stop();
    bool Running() const;
    const std::string& Path() const;

    // 任意线程可调用（实时音频回调除外）：只做加锁排队，不做阻塞 IO。总线没启动时什么都不做。
    // 返回排进了几个连接（0 = 没人收到）。
    size_t Publish(const std::string& name, nlohmann::json data = nlohmann::json::object());

private:
    struct Impl;
    std::unique_ptr<Impl> impl_;
};

}  // namespace omni_agent

#endif  // VOICE_BUS_HPP
