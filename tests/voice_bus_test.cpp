/*
 * Copyright (C) 2026 SpacemiT (Hangzhou) Technology Co. Ltd.
 * SPDX-License-Identifier: Apache-2.0
 */

#include <grp.h>
#include <poll.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>

#include <atomic>
#include <chrono>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <iostream>
#include <memory>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>

#include <nlohmann/json.hpp>

#include "voice_bus.hpp"

using json = nlohmann::json;
using omni_agent::VoiceBus;
using omni_agent::VoiceBusCommand;
using omni_agent::VoiceBusReply;

namespace {

void require(bool condition, const std::string& message) {
    if (!condition) {
        std::cerr << "ASSERTION FAILED: " << message << std::endl;
        std::exit(1);
    }
}

class TestClient {
public:
    explicit TestClient(const std::string& path) {
        fd_ = socket(AF_UNIX, SOCK_STREAM, 0);
        require(fd_ >= 0, "client socket");
        sockaddr_un addr {};
        addr.sun_family = AF_UNIX;
        std::strncpy(addr.sun_path, path.c_str(), sizeof(addr.sun_path) - 1);
        require(connect(fd_, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) == 0,
            "connect " + path + ": " + std::strerror(errno));
    }
    ~TestClient() {
        if (fd_ >= 0) close(fd_);
    }

    void Send(const std::string& text) {
        size_t sent = 0;
        while (sent < text.size()) {
            const ssize_t n = write(fd_, text.data() + sent, text.size() - sent);
            require(n > 0, "client write");
            sent += static_cast<size_t>(n);
        }
    }

    void ShutdownWrite() { shutdown(fd_, SHUT_WR); }

    // 返回 false 表示连接已关闭（EOF）。超时视为失败。
    bool ReadLine(std::string* line, int timeout_ms = 3000) {
        for (;;) {
            const size_t newline = buffer_.find('\n');
            if (newline != std::string::npos) {
                *line = buffer_.substr(0, newline);
                buffer_.erase(0, newline + 1);
                return true;
            }
            pollfd pfd {fd_, POLLIN, 0};
            require(poll(&pfd, 1, timeout_ms) == 1, "timed out waiting for a line");
            char buf[65536];
            const ssize_t n = read(fd_, buf, sizeof(buf));
            if (n <= 0) return false;
            buffer_.append(buf, static_cast<size_t>(n));
        }
    }

    json ReadJson() {
        std::string line;
        require(ReadLine(&line), "connection closed while waiting for JSON");
        return json::parse(line);
    }

    // 读到 EOF 为止，返回读到的行。
    std::vector<json> ReadUntilEof() {
        std::vector<json> lines;
        std::string line;
        while (ReadLine(&line)) lines.push_back(json::parse(line));
        return lines;
    }

private:
    int fd_ = -1;
    std::string buffer_;
};

// 前一组连接刚在客户端关掉时，服务端可能还没处理完断开、名额未释放：重试到拿到 hello。
std::unique_ptr<TestClient> ConnectWhenFree(const std::string& path, json* hello) {
    for (int attempt = 0; attempt < 100; ++attempt) {
        auto client = std::make_unique<TestClient>(path);
        *hello = client->ReadJson();
        if (hello->value("type", "") == "hello") return client;
        std::this_thread::sleep_for(std::chrono::milliseconds(10));
    }
    require(false, "no free bus slot");
    return nullptr;
}

std::string Cmd(const json& id, const std::string& name, const json& args = json::object()) {
    return json{{"v", 1}, {"type", "cmd"}, {"id", id}, {"name", name}, {"args", args}}.dump() + "\n";
}

void testParse() {
    VoiceBusCommand cmd;
    VoiceBusReply error;
    require(omni_agent::ParseVoiceBusCommand(
        R"({"v":1,"type":"cmd","id":"c-1","name":"say","args":{"text":"你好"}})", &cmd, &error),
        "valid command must parse");
    require(cmd.id == "c-1" && cmd.name == "say" && cmd.args["text"] == "你好", "command fields");

    VoiceBusCommand no_args;
    require(omni_agent::ParseVoiceBusCommand(R"({"v":1,"type":"cmd","id":7,"name":"status"})",
        &no_args, &error), "args may be omitted");
    require(no_args.id == 7 && no_args.args.is_object() && no_args.args.empty(), "default args");

    const std::vector<std::string> bad = {
        "not json",
        "[1,2]",
        R"({"type":"cmd","id":1,"name":"status"})",
        R"({"v":"1","type":"cmd","id":1,"name":"status"})",
        R"({"v":2,"type":"cmd","id":1,"name":"status"})",
        R"({"v":1,"type":42,"id":1,"name":"status"})",
        R"({"v":1,"type":"event","id":1,"name":"status"})",
        R"({"v":1,"type":"cmd","name":"status"})",
        R"({"v":1,"type":"cmd","id":-1,"name":"status"})",
        R"({"v":1,"type":"cmd","id":1.5,"name":"status"})",
        R"({"v":1,"type":"cmd","id":1,"name":""})",
        R"({"v":1,"type":"cmd","id":1,"name":3})",
        R"({"v":1,"type":"cmd","id":1,"name":"say","args":[]})",
    };
    for (const auto& line : bad) {
        VoiceBusCommand c;
        VoiceBusReply e;
        require(!omni_agent::ParseVoiceBusCommand(line, &c, &e), "must reject: " + line);
        require(!e.ok && e.code == "bad_request", "rejection must be bad_request: " + line);
    }
    VoiceBusCommand keeps_id;
    omni_agent::ParseVoiceBusCommand(R"({"v":2,"type":"cmd","id":"x","name":"status"})", &keeps_id, &error);
    require(keeps_id.id == "x", "a rejected command still echoes its id");

    const json event = json::parse(omni_agent::EncodeVoiceBusEvent(5, 123, "wake", {{"wake_id", 2}}));
    require(event["v"] == 1 && event["type"] == "event" && event["name"] == "wake" &&
        event["seq"] == 5 && event["stamp_ns"] == 123 && event["clock_domain"] == "monotonic" &&
        event["data"]["wake_id"] == 2, "event envelope");
    const std::string invalid_utf8 = omni_agent::EncodeVoiceBusEvent(1, 1, "asr.final", {{"text", "\xff"}});
    require(json::parse(invalid_utf8)["data"]["text"].is_string(), "invalid UTF-8 must not throw");
}

void testDefaultPath() {
    setenv("XDG_RUNTIME_DIR", "/run/user/1000", 1);
    require(omni_agent::DefaultVoiceBusPath() == "/run/user/1000/omni_agent/voice.sock", "XDG path");
    unsetenv("XDG_RUNTIME_DIR");
    setenv("HOME", "/home/k3", 1);
    require(omni_agent::DefaultVoiceBusPath() == "/home/k3/.cache/omni_agent/voice.sock", "HOME fallback");
}

void testCommandsAndEvents(const std::string& dir) {
    const std::string path = dir + "/sub/voice.sock";
    VoiceBus bus;
    require(bus.Publish("ignored") == 0, "Publish before Start reaches nobody");  // 未启动时什么都不做
    std::atomic<int> state_calls{0};
    bus.SetStateProvider([&]() {
        ++state_calls;
        return json{{"ready", true}};
    });
    bus.SetCommandHandler([&](const std::string& name, const json& args) {
        if (name == "say") {
            bus.Publish("turn.start", {{"text", args.value("text", "")}});
            VoiceBusReply reply;
            reply.data = {{"turn_id", 1}};
            return reply;
        }
        if (name == "boom") throw std::runtime_error("kaboom");
        return omni_agent::VoiceBusError("unsupported", "unknown command: " + name);
    });
    std::string error;
    require(bus.Start(path, &error), "start: " + error);
    require(bus.Running() && bus.Path() == path, "running");

    struct stat st {};
    require(stat(path.c_str(), &st) == 0 && S_ISSOCK(st.st_mode), "socket file exists");
    require((st.st_mode & 0777) == 0600, "socket must be 0600");
    require(stat((dir + "/sub").c_str(), &st) == 0 && (st.st_mode & 0777) == 0700, "created dir must be 0700");

    TestClient a(path);
    json hello = a.ReadJson();
    require(hello["type"] == "hello" && hello["seq"] == 0 && hello["data"]["protocol"] == 1 &&
        hello["data"]["state"]["ready"] == true, "hello: " + hello.dump());

    a.Send(Cmd("s1", "status"));
    json reply = a.ReadJson();
    require(reply["type"] == "reply" && reply["id"] == "s1" && reply["ok"] == true &&
        reply["data"]["ready"] == true, "status reply: " + reply.dump());

    a.Send(Cmd(2, "say", {{"text", "你好"}}));
    json event = a.ReadJson();
    require(event["type"] == "event" && event["name"] == "turn.start" && event["seq"] == 1 &&
        event["data"]["text"] == "你好", "event published inside the handler comes first: " + event.dump());
    reply = a.ReadJson();
    require(reply["id"] == 2 && reply["ok"] == true && reply["data"]["turn_id"] == 1, "say reply");

    a.Send(Cmd(3, "nope"));
    reply = a.ReadJson();
    require(reply["ok"] == false && reply["code"] == "unsupported", "unknown command");
    a.Send(Cmd(4, "boom"));
    reply = a.ReadJson();
    require(reply["ok"] == false && reply["code"] == "internal" && reply["message"] == "kaboom",
        "handler exception becomes internal");
    a.Send("{oops\r\n\n");
    reply = a.ReadJson();
    require(reply["ok"] == false && reply["code"] == "bad_request" && reply["id"].is_null(), "bad JSON");

    TestClient b(path);
    hello = b.ReadJson();
    require(hello["seq"] == 1, "second client starts after the last seq");
    for (int i = 0; i < 3; ++i) require(bus.Publish("tick", {{"i", i}}) == 2, "Publish counts live connections");
    for (TestClient* client : {&a, &b}) {
        for (int i = 0; i < 3; ++i) {
            event = client->ReadJson();
            require(event["seq"] == 2 + i && event["data"]["i"] == i, "ordered fan-out: " + event.dump());
        }
    }

    // 发完指令就关写端（socat 的用法）：仍然收到回复，然后被关闭，之后不再推事件。
    TestClient c(path);
    c.ReadJson();
    c.Send(Cmd("half", "status"));
    c.ShutdownWrite();
    auto rest = c.ReadUntilEof();
    require(rest.size() == 1 && rest[0]["id"] == "half", "half-closed client gets its reply then EOF");

    // 第二个实例不能抢同一个路径。
    VoiceBus other;
    require(!other.Start(path, &error) && error.find("already serving") != std::string::npos,
        "live socket must not be replaced: " + error);
    require(!bus.Start(path, &error) && error == "voice bus already started", "double start");
    require(bus.Running(), "failed double start must not stop the bus");

    bus.Publish("shutdown");
    bus.Stop();
    require(!bus.Running(), "stopped");
    rest = a.ReadUntilEof();
    require(rest.size() == 1 && rest[0]["name"] == "shutdown", "queued events are flushed on Stop");
    require(lstat(path.c_str(), &st) != 0, "Stop removes the socket file");
    require(bus.Publish("after-stop") == 0, "Publish after Stop reaches nobody");  // 不崩
    require(state_calls >= 4, "state provider used for hello and status");
}

void testLimits(const std::string& dir) {
    const std::string path = dir + "/limits.sock";
    VoiceBus bus;
    std::string error;
    require(bus.Start(path, &error), "start: " + error);

    // 超长行：回 bad_request 后断开。
    {
        TestClient client(path);
        client.ReadJson();
        client.Send(std::string(VoiceBus::kMaxLineBytes + 10, 'x'));
        auto rest = client.ReadUntilEof();
        require(rest.size() == 1 && rest[0]["code"] == "bad_request" && rest[0]["message"] == "line too long",
            "long line rejected");
    }

    // 连接数上限。
    {
        std::vector<std::unique_ptr<TestClient>> clients;
        for (size_t i = 0; i < VoiceBus::kMaxClients; ++i) {
            clients.push_back(std::make_unique<TestClient>(path));
            require(clients.back()->ReadJson()["type"] == "hello", "hello for client " + std::to_string(i));
        }
        TestClient extra(path);
        auto rest = extra.ReadUntilEof();
        require(rest.size() == 1 && rest[0]["code"] == "busy", "client over the limit is refused");
    }

    // 不读的连接积压过多被断开；一直在读的连接收到全部事件、不缺号。
    {
        json hello;
        auto stuck_client = ConnectWhenFree(path, &hello);
        TestClient& stuck = *stuck_client;
        auto reader_client = ConnectWhenFree(path, &hello);
        TestClient& reader = *reader_client;
        const uint64_t first = hello["seq"].get<uint64_t>() + 1;
        const int kEvents = 400;
        std::atomic<int> consumed{0};
        std::thread consumer([&]() {
            for (int i = 0; i < kEvents; ++i) {
                const json event = reader.ReadJson();
                require(event["seq"] == first + i, "reader must see every seq");
                ++consumed;
            }
        });
        // 读的那个最多落后 32 条（约 256 KB，远低于上限），不读的那个积压 3.2 MB：结果与机器快慢无关。
        const std::string payload(8 * 1024, 'p');
        for (int i = 0; i < kEvents; ++i) {
            while (i - consumed.load() > 32) {
                std::this_thread::sleep_for(std::chrono::microseconds(100));
            }
            bus.Publish("bulk", {{"payload", payload}});
        }
        consumer.join();
        // 断开前已经进了内核缓冲区的事件照样送达（macOS 上缓冲区只有 8 KB，可能一条完整的都没有）；
        // 最后一行可能被截断，ReadLine 在 EOF 时丢弃它。
        auto lines = stuck.ReadUntilEof();
        require(lines.size() < static_cast<size_t>(kEvents), "stuck client is dropped");
        for (size_t i = 0; i < lines.size(); ++i) {
            require(lines[i]["seq"] == first + i, "a dropped client sees no gap before EOF");
        }
    }
    bus.Stop();
}

void testExistingPath(const std::string& dir) {
    std::string error;
    // 残留的死 socket：删掉重建。
    const std::string stale = dir + "/stale.sock";
    {
        const int fd = socket(AF_UNIX, SOCK_STREAM, 0);
        sockaddr_un addr {};
        addr.sun_family = AF_UNIX;
        std::strncpy(addr.sun_path, stale.c_str(), sizeof(addr.sun_path) - 1);
        require(bind(fd, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) == 0, "bind stale");
        close(fd);
    }
    VoiceBus bus;
    require(bus.Start(stale, &error), "stale socket must be replaced: " + error);
    {
        TestClient client(stale);
        require(client.ReadJson()["type"] == "hello", "hello on the rebuilt socket");
    }
    bus.Stop();

    // 普通文件：不动它，启动失败。
    const std::string regular = dir + "/regular.sock";
    { std::ofstream(regular) << "keep me"; }
    VoiceBus refused;
    require(!refused.Start(regular, &error) && error.find("not a socket") != std::string::npos,
        "regular file must not be removed: " + error);
    std::ifstream kept(regular);
    std::string content;
    std::getline(kept, content);
    require(content == "keep me", "regular file content intact");

    require(!refused.Start(dir + "/" + std::string(120, 'n'), &error) &&
        error.find("longer than") != std::string::npos, "overlong path: " + error);
    require(!refused.Start("", &error), "empty path");
}

// 设了组：socket 0660、新建的目录 0750，属组都是这个组；组不存在就启动失败。
// 用进程自己的主组，不需要 root 就能改属组。
void testSocketGroup(const std::string& dir) {
    const group* own = getgrgid(getgid());
    require(own != nullptr, "own primary group has a name");
    const std::string name = own->gr_name;
    const std::string path = dir + "/grouped/voice.sock";
    std::string error;
    VoiceBus bus;
    bus.SetSocketGroup(name);
    require(bus.Start(path, &error), "start with group: " + error);
    struct stat st {};
    require(stat(path.c_str(), &st) == 0 && (st.st_mode & 0777) == 0660 && st.st_gid == getgid(),
        "grouped socket must be 0660 and owned by the group");
    require(stat((dir + "/grouped").c_str(), &st) == 0 && (st.st_mode & 0777) == 0750 && st.st_gid == getgid(),
        "created dir must be 0750 and owned by the group");
    {
        TestClient client(path);
        require(client.ReadJson()["type"] == "hello", "hello on the grouped socket");
    }
    bus.Stop();

    VoiceBus unknown;
    unknown.SetSocketGroup("no-such-group-omni-agent");
    require(!unknown.Start(dir + "/unknown.sock", &error) && error.find("unknown socket group") != std::string::npos,
        "unknown group must fail: " + error);
    require(stat((dir + "/unknown.sock").c_str(), &st) != 0, "no socket left behind");
}

}  // namespace

int main(int argc, char** argv) {
    require(argc == 2, "expected a temporary directory");
    const std::string dir = argv[1];
    testParse();
    testCommandsAndEvents(dir);
    testLimits(dir);
    testExistingPath(dir);
    testSocketGroup(dir);
    testDefaultPath();
    std::cout << "voice_bus_test: all passed" << std::endl;
    return 0;
}
