/*
 * Copyright (C) 2026 SpacemiT (Hangzhou) Technology Co. Ltd.
 * SPDX-License-Identifier: Apache-2.0
 */

#include "voice_bus.hpp"

#include <fcntl.h>
#include <grp.h>
#include <poll.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/un.h>
#include <unistd.h>

#include <atomic>
#include <cerrno>
#include <chrono>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <exception>
#include <iomanip>
#include <iostream>
#include <mutex>
#include <sstream>
#include <string>
#include <thread>
#include <utility>
#include <vector>

#ifndef MSG_NOSIGNAL
#define MSG_NOSIGNAL 0  // macOS: SO_NOSIGPIPE is set on each socket instead
#endif

namespace omni_agent {

using json = nlohmann::json;

namespace {

// 与 voice_common 的时间戳同格式；不链接 voice_common，测试可以单独编译。
void logLine(const std::string& message) {
    const auto now = std::chrono::system_clock::now();
    const std::time_t seconds = std::chrono::system_clock::to_time_t(now);
    const auto ms = std::chrono::duration_cast<std::chrono::milliseconds>(now.time_since_epoch()) % 1000;
    std::tm local {};
    localtime_r(&seconds, &local);
    std::ostringstream line;
    line << "[" << std::setfill('0') << std::setw(2) << local.tm_hour << ":" << std::setw(2) << local.tm_min
        << ":" << std::setw(2) << local.tm_sec << "." << std::setw(3) << ms.count() << "] [Bus] " << message
        << "\n";
    std::cerr << line.str();
}

int64_t monotonicNs() {
    return std::chrono::duration_cast<std::chrono::nanoseconds>(
        std::chrono::steady_clock::now().time_since_epoch()).count();
}

bool setNonBlockingCloexec(int fd) {
    const int flags = fcntl(fd, F_GETFL, 0);
    if (flags < 0 || fcntl(fd, F_SETFL, flags | O_NONBLOCK) < 0) return false;
    return fcntl(fd, F_SETFD, FD_CLOEXEC) == 0;
}

void disableSigpipe(int fd) {
#ifdef SO_NOSIGPIPE
    const int on = 1;
    setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &on, sizeof(on));
#else
    (void)fd;
#endif
}

bool fillAddress(const std::string& path, sockaddr_un* addr) {
    std::memset(addr, 0, sizeof(*addr));
    addr->sun_family = AF_UNIX;
    if (path.size() >= sizeof(addr->sun_path)) return false;
    std::memcpy(addr->sun_path, path.c_str(), path.size() + 1);
    return true;
}

// 只在新建时设权限：没有组 0700，有组 0750 且属组为 gid。已存在的目录不改。
bool makeDirs(const std::string& dir, gid_t gid, std::string* error) {
    if (dir.empty()) return true;
    const bool grouped = gid != static_cast<gid_t>(-1);
    size_t pos = 0;
    while (pos != std::string::npos) {
        pos = dir.find('/', pos + 1);
        const std::string part = dir.substr(0, pos);
        if (part.empty()) continue;
        if (mkdir(part.c_str(), grouped ? 0750 : 0700) != 0) {
            if (errno == EEXIST) continue;
            *error = "cannot create " + part + ": " + std::strerror(errno);
            return false;
        }
        // mkdir 的权限受 umask 影响：新建的目录显式再设一次
        if (grouped && (chown(part.c_str(), static_cast<uid_t>(-1), gid) != 0 || chmod(part.c_str(), 0750) != 0)) {
            *error = "cannot give " + part + " to the socket group: " + std::strerror(errno);
            return false;
        }
    }
    struct stat st {};
    if (stat(dir.c_str(), &st) != 0 || !S_ISDIR(st.st_mode)) {
        *error = dir + " is not a directory";
        return false;
    }
    return true;
}

bool socketIsLive(const sockaddr_un& addr) {
    const int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) return false;
    const bool live = connect(fd, reinterpret_cast<const sockaddr*>(&addr), sizeof(addr)) == 0;
    close(fd);
    return live;
}

bool validId(const json& id) {
    return id.is_string() || id.is_number_unsigned() ||
        (id.is_number_integer() && id.get<int64_t>() >= 0);
}

}  // namespace

VoiceBusReply VoiceBusError(const std::string& code, const std::string& message) {
    VoiceBusReply reply;
    reply.ok = false;
    reply.code = code;
    reply.message = message;
    return reply;
}

bool ParseVoiceBusCommand(const std::string& line, VoiceBusCommand* cmd, VoiceBusReply* error) {
    const auto fail = [error](const std::string& message) {
        *error = VoiceBusError("bad_request", message);
        return false;
    };
    const json request = json::parse(line, nullptr, false);
    if (request.is_discarded() || !request.is_object()) return fail("not a JSON object");
    if (auto it = request.find("id"); it != request.end() && validId(*it)) cmd->id = *it;
    const auto version = request.find("v");
    if (version == request.end() || !version->is_number_integer() ||
            version->get<int64_t>() != VoiceBus::kProtocolVersion) {
        return fail("unsupported protocol version");
    }
    const auto type = request.find("type");
    if (type == request.end() || !type->is_string() || type->get<std::string>() != "cmd") {
        return fail("type must be \"cmd\"");
    }
    if (cmd->id.is_null()) return fail("id must be a string or a non-negative integer");
    const auto name = request.find("name");
    if (name == request.end() || !name->is_string() || name->get<std::string>().empty()) {
        return fail("name must be a non-empty string");
    }
    cmd->name = name->get<std::string>();
    if (auto args = request.find("args"); args != request.end() && !args->is_null()) {
        if (!args->is_object()) return fail("args must be an object");
        cmd->args = *args;
    }
    return true;
}

std::string EncodeVoiceBusEvent(
        uint64_t seq, int64_t stamp_ns, const std::string& name, const json& data) {
    const json event = {
        {"v", VoiceBus::kProtocolVersion},
        {"type", "event"},
        {"name", name},
        {"seq", seq},
        {"stamp_ns", stamp_ns},
        {"clock_domain", "monotonic"},
        {"data", data},
    };
    return event.dump(-1, ' ', false, json::error_handler_t::replace) + "\n";
}

std::string EncodeVoiceBusReply(const json& id, const VoiceBusReply& reply) {
    const json encoded = {
        {"v", VoiceBus::kProtocolVersion},
        {"type", "reply"},
        {"id", id},
        {"ok", reply.ok},
        {"code", reply.code},
        {"message", reply.message},
        {"data", reply.data},
    };
    return encoded.dump(-1, ' ', false, json::error_handler_t::replace) + "\n";
}

std::string DefaultVoiceBusPath() {
    const char* runtime_dir = std::getenv("XDG_RUNTIME_DIR");
    if (runtime_dir && *runtime_dir) return std::string(runtime_dir) + "/omni_agent/voice.sock";
    const char* home = std::getenv("HOME");
    if (home && *home) return std::string(home) + "/.cache/omni_agent/voice.sock";
    return "";
}

struct VoiceBus::Impl {
    struct Client {
        int fd = -1;
        std::string in;                 // 只在总线线程访问
        std::atomic<bool> eof{false};   // 对端已关写端：回完已收到的指令就关闭，不再推事件
        std::string out;                // 以下受 mutex 保护
        bool overflow = false;
    };

    CommandHandler command_handler;
    StateProvider state_provider;
    std::string socket_group;

    std::string path;
    dev_t socket_dev = 0;
    ino_t socket_ino = 0;
    int listen_fd = -1;
    int wake_fds[2] = {-1, -1};
    std::thread thread;
    std::atomic<bool> running{false};
    std::atomic<bool> stop_requested{false};

    std::mutex mutex;
    // 只有总线线程增删元素（增删时持锁）；Publish 持锁遍历。
    std::vector<std::unique_ptr<Client>> clients;
    uint64_t seq = 0;

    // Publish 持锁调用，Stop 在关闭管道之前调用，所以不会写到已关闭（可能被复用）的 fd 上。
    void Wake() {
        const char byte = 1;
        const ssize_t written = write(wake_fds[1], &byte, 1);  // 管道满时总线线程反正会醒
        (void)written;
    }

    void DrainWake() {
        char buf[64];
        while (read(wake_fds[0], buf, sizeof(buf)) > 0) {
        }
    }

    // 调用方持锁。
    void Enqueue(Client* client, const std::string& line) {
        if (client->overflow) return;
        if (client->out.size() + line.size() > kMaxQueuedBytes) {
            client->overflow = true;
            return;
        }
        client->out += line;
    }

    json State() {
        if (!state_provider) return json::object();
        try {
            return state_provider();
        } catch (const std::exception& e) {
            logLine(std::string("读取状态失败: ") + e.what());
            return json::object();
        }
    }

    std::string EncodeHello(uint64_t last_seq, const json& state) {
        const json hello = {
            {"v", kProtocolVersion},
            {"type", "hello"},
            {"seq", last_seq},  // 本连接收到的第一条事件是 seq + 1
            {"stamp_ns", monotonicNs()},
            {"clock_domain", "monotonic"},
            {"data", {{"protocol", kProtocolVersion}, {"state", state}}},
        };
        return hello.dump(-1, ' ', false, json::error_handler_t::replace) + "\n";
    }

    void AcceptClients() {
        for (;;) {
            const int fd = accept(listen_fd, nullptr, nullptr);
            if (fd < 0) {
                if (errno == EINTR) continue;
                if (errno != EAGAIN && errno != EWOULDBLOCK) {
                    // 如 EMFILE：连接留在队列里，poll 会立刻再报，稍等一下免得空转。
                    logLine(std::string("accept 失败: ") + std::strerror(errno));
                    std::this_thread::sleep_for(std::chrono::milliseconds(100));
                }
                return;
            }
            if (!setNonBlockingCloexec(fd)) {
                close(fd);
                continue;
            }
            disableSigpipe(fd);
            if (clients.size() >= kMaxClients) {
                const std::string line =
                    EncodeVoiceBusReply(nullptr, VoiceBusError("busy", "too many bus clients"));
                const ssize_t sent = send(fd, line.data(), line.size(), MSG_NOSIGNAL);
                (void)sent;
                close(fd);
                logLine("连接数已满 (" + std::to_string(kMaxClients) + ")，拒绝新连接");
                continue;
            }
            const json state = State();
            auto client = std::make_unique<Client>();
            client->fd = fd;
            std::lock_guard<std::mutex> lock(mutex);
            client->out = EncodeHello(seq, state);
            clients.push_back(std::move(client));
        }
    }

    VoiceBusReply Dispatch(const VoiceBusCommand& cmd) {
        if (cmd.name == "status") {
            VoiceBusReply reply;
            reply.data = State();
            return reply;
        }
        if (!command_handler) return VoiceBusError("unsupported", "unknown command: " + cmd.name);
        try {
            return command_handler(cmd.name, cmd.args);
        } catch (const std::exception& e) {
            return VoiceBusError("internal", e.what());
        }
    }

    void Reject(Client* client, const std::string& message) {
        std::lock_guard<std::mutex> lock(mutex);
        Enqueue(client, EncodeVoiceBusReply(nullptr, VoiceBusError("bad_request", message)));
        client->in.clear();
        client->eof = true;
    }

    void HandleLine(Client* client, const std::string& line) {
        VoiceBusCommand cmd;
        VoiceBusReply reply;
        if (ParseVoiceBusCommand(line, &cmd, &reply)) {
            reply = Dispatch(cmd);
        }
        const std::string encoded = EncodeVoiceBusReply(cmd.id, reply);
        std::lock_guard<std::mutex> lock(mutex);
        Enqueue(client, encoded);
    }

    void ReadClient(Client* client) {
        char buf[4096];
        for (;;) {
            const ssize_t n = recv(client->fd, buf, sizeof(buf), 0);
            if (n > 0) {
                client->in.append(buf, static_cast<size_t>(n));
                if (client->in.size() > kMaxLineBytes + sizeof(buf)) break;
                continue;
            }
            if (n == 0) {
                client->eof = true;
            } else if (errno == EINTR) {
                continue;
            } else if (errno != EAGAIN && errno != EWOULDBLOCK) {
                client->eof = true;
            }
            break;
        }

        size_t start = 0;
        for (;;) {
            const size_t newline = client->in.find('\n', start);
            if (newline == std::string::npos) break;
            std::string line = client->in.substr(start, newline - start);
            start = newline + 1;
            if (!line.empty() && line.back() == '\r') line.pop_back();
            if (line.empty()) continue;
            if (line.size() > kMaxLineBytes) {
                Reject(client, "line too long");
                return;
            }
            HandleLine(client, line);
        }
        client->in.erase(0, start);
        if (client->in.size() > kMaxLineBytes) Reject(client, "line too long");
    }

    // 调用方持锁。返回 false 表示连接已坏。
    bool FlushLocked(Client* client) {
        while (!client->out.empty()) {
            const ssize_t n = send(client->fd, client->out.data(), client->out.size(), MSG_NOSIGNAL);
            if (n > 0) {
                client->out.erase(0, static_cast<size_t>(n));
                continue;
            }
            if (n < 0 && errno == EINTR) continue;
            return n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK);
        }
        return true;
    }

    void Loop() {
        std::vector<pollfd> fds;
        while (!stop_requested.load(std::memory_order_acquire)) {
            fds.clear();
            fds.push_back({wake_fds[0], POLLIN, 0});
            fds.push_back({listen_fd, POLLIN, 0});
            {
                std::lock_guard<std::mutex> lock(mutex);
                for (const auto& client : clients) {
                    short events = client->eof ? 0 : POLLIN;
                    if (!client->out.empty()) events |= POLLOUT;
                    fds.push_back({client->fd, events, 0});
                }
            }
            if (poll(fds.data(), fds.size(), -1) < 0) {
                if (errno == EINTR) continue;
                logLine(std::string("poll 失败: ") + std::strerror(errno));
                std::this_thread::sleep_for(std::chrono::milliseconds(100));
                continue;
            }
            if (fds[0].revents & POLLIN) DrainWake();

            // 先处理已有连接再接新连接：fds[i + 2] 与 clients[i] 一一对应。
            const size_t polled = fds.size() - 2;
            for (size_t i = 0; i < polled; ++i) {
                if (fds[i + 2].revents & (POLLIN | POLLHUP | POLLERR)) {
                    ReadClient(clients[i].get());
                }
            }
            if (fds[1].revents & POLLIN) AcceptClients();

            std::lock_guard<std::mutex> lock(mutex);
            for (auto it = clients.begin(); it != clients.end();) {
                Client* client = it->get();
                const bool healthy = !client->overflow && FlushLocked(client);
                if (client->overflow) {
                    logLine("连接积压超过 " + std::to_string(kMaxQueuedBytes) + " 字节，断开");
                }
                if (!healthy || (client->eof && client->out.empty())) {
                    close(client->fd);
                    it = clients.erase(it);
                } else {
                    ++it;
                }
            }
        }
    }

    void CloseAll() {
        std::lock_guard<std::mutex> lock(mutex);
        running.store(false, std::memory_order_release);
        for (auto& client : clients) {
            if (!client->overflow) FlushLocked(client.get());
            close(client->fd);
        }
        clients.clear();
        for (int& fd : wake_fds) {
            if (fd >= 0) close(fd);
            fd = -1;
        }
        if (listen_fd >= 0) close(listen_fd);
        listen_fd = -1;
    }
};

VoiceBus::VoiceBus() : impl_(std::make_unique<Impl>()) {}

VoiceBus::~VoiceBus() {
    Stop();
}

void VoiceBus::SetCommandHandler(CommandHandler handler) {
    impl_->command_handler = std::move(handler);
}

void VoiceBus::SetStateProvider(StateProvider provider) {
    impl_->state_provider = std::move(provider);
}

void VoiceBus::SetSocketGroup(const std::string& group) {
    impl_->socket_group = group;
}

bool VoiceBus::Start(const std::string& socket_path, std::string* error) {
    Impl& d = *impl_;
    const auto fail = [&](const std::string& message) {
        if (error) *error = message;
        d.CloseAll();
        return false;
    };
    if (d.thread.joinable()) {
        if (error) *error = "voice bus already started";
        return false;
    }
    sockaddr_un addr {};
    if (socket_path.empty()) return fail("socket path is empty");
    if (!fillAddress(socket_path, &addr)) {
        return fail("socket path is longer than " + std::to_string(sizeof(addr.sun_path) - 1) + " bytes");
    }
    gid_t gid = static_cast<gid_t>(-1);
    if (!d.socket_group.empty()) {
        group gr {};
        group* found = nullptr;
        std::vector<char> buf(16384);
        if (getgrnam_r(d.socket_group.c_str(), &gr, buf.data(), buf.size(), &found) != 0 || found == nullptr) {
            return fail("unknown socket group " + d.socket_group);
        }
        gid = gr.gr_gid;
    }
    const size_t slash = socket_path.find_last_of('/');
    std::string dir_error;
    if (slash != std::string::npos && slash > 0 && !makeDirs(socket_path.substr(0, slash), gid, &dir_error)) {
        return fail(dir_error);
    }

    struct stat st {};
    if (lstat(socket_path.c_str(), &st) == 0) {
        if (!S_ISSOCK(st.st_mode)) return fail(socket_path + " exists and is not a socket");
        if (socketIsLive(addr)) return fail("another process is already serving " + socket_path);
        if (unlink(socket_path.c_str()) != 0) {
            return fail("cannot remove stale socket " + socket_path + ": " + std::strerror(errno));
        }
    }

    d.listen_fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (d.listen_fd < 0) return fail(std::string("socket: ") + std::strerror(errno));
    if (bind(d.listen_fd, reinterpret_cast<const sockaddr*>(&addr), sizeof(addr)) != 0) {
        return fail("bind " + socket_path + ": " + std::strerror(errno));
    }
    if (gid != static_cast<gid_t>(-1) && chown(socket_path.c_str(), static_cast<uid_t>(-1), gid) != 0) {
        const std::string message = "cannot give " + socket_path + " to group " + d.socket_group + ": " +
            std::strerror(errno) + " (the process must be a member of that group)";
        unlink(socket_path.c_str());
        return fail(message);
    }
    if (chmod(socket_path.c_str(), gid != static_cast<gid_t>(-1) ? 0660 : 0600) != 0 ||
            lstat(socket_path.c_str(), &st) != 0 ||
            listen(d.listen_fd, 16) != 0 || !setNonBlockingCloexec(d.listen_fd)) {
        const std::string message = socket_path + ": " + std::strerror(errno);
        unlink(socket_path.c_str());
        return fail(message);
    }
    d.socket_dev = st.st_dev;
    d.socket_ino = st.st_ino;
    if (pipe(d.wake_fds) != 0 || !setNonBlockingCloexec(d.wake_fds[0]) ||
            !setNonBlockingCloexec(d.wake_fds[1])) {
        const std::string message = std::string("pipe: ") + std::strerror(errno);
        unlink(socket_path.c_str());
        return fail(message);
    }

    d.path = socket_path;
    d.stop_requested.store(false, std::memory_order_release);
    d.running.store(true, std::memory_order_release);
    d.thread = std::thread([&d]() { d.Loop(); });
    return true;
}

void VoiceBus::Stop() {
    Impl& d = *impl_;
    if (!d.thread.joinable()) return;
    {
        std::lock_guard<std::mutex> lock(d.mutex);
        d.running.store(false, std::memory_order_release);
    }
    d.stop_requested.store(true, std::memory_order_release);
    d.Wake();
    d.thread.join();
    d.CloseAll();
    // 只删自己建的那个文件：期间若被别的进程换掉就不动。
    struct stat st {};
    if (lstat(d.path.c_str(), &st) == 0 && st.st_dev == d.socket_dev && st.st_ino == d.socket_ino) {
        unlink(d.path.c_str());
    }
}

bool VoiceBus::Running() const {
    return impl_->running.load(std::memory_order_acquire);
}

const std::string& VoiceBus::Path() const {
    return impl_->path;
}

size_t VoiceBus::Publish(const std::string& name, json data) {
    Impl& d = *impl_;
    if (!d.running.load(std::memory_order_acquire)) return 0;  // 没启用总线时不加锁
    std::lock_guard<std::mutex> lock(d.mutex);
    if (!d.running.load(std::memory_order_acquire)) return 0;   // Stop 持锁置 false，之后不再排队
    const std::string line = EncodeVoiceBusEvent(++d.seq, monotonicNs(), name, data);
    size_t queued = 0;
    for (auto& client : d.clients) {
        if (client->eof || client->overflow) continue;
        d.Enqueue(client.get(), line);
        if (!client->overflow) ++queued;
    }
    d.Wake();
    return queued;
}

}  // namespace omni_agent
