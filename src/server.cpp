#include "sunstrike/commands.hpp"
#include "sunstrike/protocol.hpp"

#include "network.hpp"

#ifndef _WIN32
#include <fcntl.h>
#include <signal.h>
#include <sys/stat.h>
#endif

#include <algorithm>
#include <cerrno>
#include <charconv>
#include <chrono>
#include <cstdint>
#include <iostream>
#include <optional>
#include <stdexcept>
#include <string>
#include <string_view>
#include <system_error>
#include <thread>
#include <utility>
#include <vector>

namespace {
using namespace std::chrono_literals;
using Clock = std::chrono::steady_clock;
constexpr std::size_t max_frame = 1024 * 1024;
constexpr std::size_t max_reply = 8 * 1024 * 1024;
constexpr std::size_t io_budget = 64 * 1024;
constexpr int command_budget = 32;
constexpr auto sweep_interval = 50ms;

volatile sig_atomic_t stopping = 0;

void stop(int) {
    stopping = 1;
}

void check(int result, const char* operation) {
    if (result < 0) {
        throw std::system_error(net::error(), operation);
    }
}

void install_signals() {
#ifdef _WIN32
    std::signal(SIGINT, stop);
    std::signal(SIGBREAK, stop);
#else
    struct sigaction action {};
    sigemptyset(&action.sa_mask);
    action.sa_handler = SIG_IGN;
    check(sigaction(SIGPIPE, &action, nullptr), "sigaction");
    action.sa_handler = stop;
    check(sigaction(SIGINT, &action, nullptr), "sigaction");
    check(sigaction(SIGTERM, &action, nullptr), "sigaction");
#endif
}

bool nonblocking(net::Socket fd) {
#ifdef _WIN32
    u_long enabled = 1;
    return ioctlsocket(fd, FIONBIO, &enabled) == 0;
#else
    const int flags = fcntl(fd, F_GETFL);
    return flags >= 0 && fcntl(fd, F_SETFL, flags | O_NONBLOCK) == 0;
#endif
}

bool retryable() {
#ifdef _WIN32
    return WSAGetLastError() == WSAEWOULDBLOCK || net::interrupted();
#else
    return errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR;
#endif
}

struct Client {
    sunstrike::Session session;
    net::Socket fd = net::invalid;
    std::string input;
    std::string output;
    std::size_t sent = 0;
    bool pending = false;
    bool closing = false;

    void fail(const char* error) {
        output += error;
        closing = true;
        pending = false;
    }

    bool notify(sunstrike::Stream stream, const std::string& name, const std::string& data) {
        if (fd == net::invalid || closing || session.stream != stream) return false;
        if (stream == sunstrike::Stream::channel ? name != session.filter
                                                 : !name.starts_with(session.filter)) return false;
        auto frame = sunstrike::event_frame(stream, name.substr(session.prefix.size()), data);
        if (sent >= io_budget) {
            output.erase(0, sent);
            sent = 0;
        }
        if (output.size() + frame.size() > max_reply) {
            // One stalled reader must not retain an unbounded event backlog.
            shutdown(fd, net::both);
            closing = true;
            return false;
        }
        output += frame;
        return true;
    }

    void process(sunstrike::Runtime& runtime) {
        std::string_view remaining(input);
        pending = false;
        for (int i = 0; i < command_budget && !remaining.empty() && !stopping; ++i) {
            sunstrike::Request request;
            try {
                request = sunstrike::parse(remaining);
            } catch (const std::invalid_argument&) {
                fail("-ERR malformed request\r\n");
                break;
            }
            if (request.consumed == 0) {
                if (remaining.size() == max_frame) fail("-ERR request too large\r\n");
                pending = false;
                break;
            }
            remaining.remove_prefix(request.consumed);
            auto reply = sunstrike::execute(runtime, session, request.args);
            if (reply.size() > max_reply) {
                fail("-ERR reply too large\r\n");
                break;
            }
            if (output.empty()) output = std::move(reply);
            else output += reply;
            pending = !remaining.empty();
            // Allow one reply to cross the high-water mark, then drain.
            if (output.size() >= io_budget) break;
        }
        input.erase(0, input.size() - remaining.size());
    }

    bool service(short events, sunstrike::Runtime& runtime) {
        if (events & (POLLERR | POLLNVAL)) {
            return false;
        }
        if (!output.empty()) {
            if (!(events & (POLLOUT | POLLHUP))) {
                return true;
            }
            const auto count = send(fd, output.data() + sent,
                                    std::min(io_budget, output.size() - sent), 0);
            if (count < 0) {
                return retryable() && !(events & POLLHUP);
            }
            if (count == 0) {
                return false;
            }
            sent += static_cast<std::size_t>(count);
            if (sent < output.size()) {
                return true;
            }
            if (closing) {
                return false;
            }
            sent = 0;
            if (output.capacity() > io_budget) {
                std::string{}.swap(output);
            } else {
                output.clear();
            }
        }

        if (!pending) {
            if (!(events & (POLLIN | POLLHUP))) {
                return true;
            }
            char data[io_budget];
            const auto count = recv(fd, data, std::min(io_budget, max_frame - input.size()), 0);
            if (count < 0) {
                return retryable() && !(events & POLLHUP);
            }
            if (count == 0) {
                return false;
            }
            input.append(data, static_cast<std::size_t>(count));
        }
        process(runtime);
        return true;
    }
};

struct Options {
    std::uint16_t port = 6380;
    std::size_t limit = 0;
    std::size_t max_clients = 128;
    std::string directory;
    std::string socket_path;
};

#ifdef _WIN32
struct UnixListener {
    void start(const std::string&) { throw std::invalid_argument("Use --port on Windows"); }
    net::Socket fd() const { return net::invalid; }
};
#else
class UnixListener {
    int fd_ = -1;
    std::string path_;
    struct stat identity_{};

public:
    UnixListener() = default;
    UnixListener(const UnixListener&) = delete;
    UnixListener& operator=(const UnixListener&) = delete;

    void start(const std::string& path) {
        sockaddr_un address{};
        if (path.size() >= sizeof address.sun_path)
            throw std::invalid_argument("--socket path too long");
        address.sun_family = AF_UNIX;
        std::copy(path.begin(), path.end(), address.sun_path);
        path_ = path;
        fd_ = socket(AF_UNIX, SOCK_STREAM, 0);
        check(fd_, "socket");
        if (!nonblocking(fd_)) throw std::system_error(errno, std::generic_category(), "fcntl");

        // Never remove an existing path. Create the node private from the outset.
        const auto mask = umask(0177);
        const int result = bind(fd_, reinterpret_cast<sockaddr*>(&address), sizeof address);
        const int error = errno;
        umask(mask);
        if (result < 0) throw std::system_error(error, std::generic_category(), "bind " + path);
        struct stat node{};
        check(lstat(path.c_str(), &node), "lstat");
        if (!S_ISSOCK(node.st_mode) || node.st_uid != geteuid())
            throw std::runtime_error("socket path replaced");
        identity_ = node;
        check(listen(fd_, SOMAXCONN), "listen");
    }

    int fd() const { return fd_; }

    ~UnixListener() {
        struct stat node{};
        if (S_ISSOCK(identity_.st_mode) && lstat(path_.c_str(), &node) == 0 &&
            S_ISSOCK(node.st_mode) && node.st_dev == identity_.st_dev && node.st_ino == identity_.st_ino)
            unlink(path_.c_str());
        if (fd_ >= 0) close(fd_);
    }
};

#endif

void run(net::Socket listener, const Options& options) {
    if (!nonblocking(listener)) {
        throw std::system_error(net::error(), "nonblocking");
    }
    const int reuse = 1;
#ifdef _WIN32
    check(setsockopt(listener, SOL_SOCKET, SO_EXCLUSIVEADDRUSE,
                     reinterpret_cast<const char*>(&reuse), sizeof reuse), "setsockopt");
#else
    check(setsockopt(listener, SOL_SOCKET, SO_REUSEADDR, &reuse, sizeof reuse), "setsockopt");
#endif
    sockaddr_in address{};
    address.sin_family = AF_INET;
    address.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    address.sin_port = htons(options.port);
    auto* addr = reinterpret_cast<sockaddr*>(&address);
#ifdef _WIN32
    int length = sizeof address;
#else
    socklen_t length = sizeof address;
#endif
    check(bind(listener, addr, length), "bind");
    check(listen(listener, SOMAXCONN), "listen");
    check(getsockname(listener, addr, &length), "getsockname");
    UnixListener local;
    if (!options.socket_path.empty()) local.start(options.socket_path);

    sunstrike::Broker broker;
    std::vector<Client> clients;
    std::optional<sunstrike::Journal> journal;
    if (!options.directory.empty()) {
        journal.emplace(options.directory);
        std::string changes;
        auto state = journal->load(changes);
        if (state || !changes.empty()) {
            if (!state) state = broker.dump();
            broker.restore(*state, changes);
        }
    }
    if (options.limit && broker.bytes() > options.limit)
        throw std::runtime_error("restored data exceeds --max-bytes; increase the limit");
    broker.set_limit(options.limit);
    if (journal) {
        // Establish a new replay base after converting interrupted leases to ready jobs.
        journal->checkpoint(broker.dump());
        broker.track_changes();
    }
    auto connected = [&] {
        return std::count_if(clients.begin(), clients.end(), [](const Client& c) { return c.fd != net::invalid; });
    };
    auto broadcast = [&](sunstrike::Stream stream, const std::string& name, const std::string& data) {
        std::size_t count = 0;
        for (auto& client : clients) count += client.notify(stream, name, data);
        return count;
    };
    sunstrike::Runtime runtime{broker, journal ? &*journal : nullptr, options.limit, connected, broadcast};
    broker.on_change = [&](const std::string& key, const std::string& action) {
        broadcast(sunstrike::Stream::changes, key, action);
    };
    std::vector<pollfd> fds;
#ifdef _WIN32
    std::vector<WSAPOLLFD> active;
#endif
    auto next_sweep = Clock::now() + sweep_interval;
    auto accept_after = Clock::now();
    std::cout << "READY 127.0.0.1:" << ntohs(address.sin_port) << std::endl;

    while (!stopping) {
        const auto now = Clock::now();
        if (now >= next_sweep) {
            broker.sweep();
            next_sweep = Clock::now() + sweep_interval;
        }
        std::erase_if(clients, [](const Client& client) { return client.fd == net::invalid; });
        const auto count_clients = clients.size();
        fds.resize(count_clients + 2);
        bool ready = false;
        for (std::size_t i = 0; i < clients.size(); ++i) {
            const auto& client = clients[i];
            ready |= client.pending && client.output.empty();
            const short interest = client.output.empty() ? POLLIN : POLLOUT;
            fds[i] = {client.fd, interest, 0};
        }
        const bool accepting = count_clients < options.max_clients && now >= accept_after;
        fds[count_clients] = {accepting ? listener : net::invalid, POLLIN, 0};
        fds[count_clients + 1] = {accepting ? local.fd() : net::invalid, POLLIN, 0};
        const auto wait = std::chrono::ceil<std::chrono::milliseconds>(next_sweep - Clock::now());
        const int timeout = ready || wait <= 0ms ? 0 : static_cast<int>(wait.count());
#ifdef _WIN32
        // WSAPoll can report POLLNVAL for unused slots instead of ignoring them.
        active.resize(fds.size());
        ULONG count = 0;
        for (const auto& item : fds)
            if (item.fd != net::invalid) active[count++] = item;
        if (!count) {
            std::this_thread::sleep_for(std::chrono::milliseconds(timeout));
            continue;
        }
        const int result = WSAPoll(active.data(), count, timeout);
        if (result >= 0) {
            count = 0;
            for (auto& item : fds)
                if (item.fd != net::invalid) item.revents = active[count++].revents;
        }
#else
        const int result = poll(fds.data(), static_cast<nfds_t>(fds.size()), timeout);
#endif
        if (result < 0 && net::interrupted()) {
            continue;
        }
        check(result, "poll");
        for (std::size_t i = 0; i < clients.size() && !stopping; ++i) {
            auto& client = clients[i];
            if (client.fd != net::invalid && !client.service(fds[i].revents, runtime)) {
                net::close(client.fd);
                client = Client{};
            }
        }
        for (std::size_t i = count_clients; i < fds.size(); ++i) {
            if (fds[i].fd == net::invalid) continue;
            if (fds[i].revents & (POLLERR | POLLHUP | POLLNVAL))
                throw std::runtime_error("listener failed");
            if (!(fds[i].revents & POLLIN)) continue;
            for (int budget = 16; !stopping && budget && clients.size() < options.max_clients; --budget) {
                const auto fd = accept(fds[i].fd, nullptr, nullptr);
                if (fd == net::invalid) {
                    if (!retryable()) {
                        // Avoid spinning on descriptor or memory exhaustion.
                        accept_after = Clock::now() + 100ms;
                    }
                    break;
                }
                if (nonblocking(fd)) {
                    clients.emplace_back().fd = fd;
                } else {
                    net::close(fd);
                }
            }
        }
    }
    if (journal) journal->checkpoint(broker.dump());
    for (const auto& client : clients) {
        if (client.fd != net::invalid) {
            net::close(client.fd);
        }
    }
}
} // namespace

int main(int argc, char** argv) {
    Options options;
    constexpr auto usage = "usage: sunstrike [--port 6380] [--socket PATH] [--data-dir PATH] [--max-bytes N] [--max-clients 128]\n";
    for (int i = 1; i < argc; ++i) {
        const std::string_view flag(argv[i]);
        if (flag == "--version") { std::cout << "Sunstrike " SUNSTRIKE_VERSION "\n"; return 0; }
        if (flag == "--help") { std::cout << usage; return 0; }
        if (++i == argc || !*argv[i]) {
            std::cerr << usage;
            return 1;
        }
        const std::string_view value(argv[i]);
        if (flag == "--socket") {
            options.socket_path = value;
            continue;
        }
        if (flag == "--data-dir") {
            options.directory = value;
            continue;
        }
        std::size_t number{};
        const auto [end, error] = std::from_chars(value.data(), value.data() + value.size(), number);
        if (error != std::errc{} || end != value.data() + value.size()) {
            std::cerr << usage;
            return 1;
        }
        if (flag == "--port" && number <= 65535) options.port = static_cast<std::uint16_t>(number);
        else if (flag == "--max-bytes") options.limit = number;
        else if (flag == "--max-clients" && number > 0 && number <= 65535) options.max_clients = number;
        else { std::cerr << usage; return 1; }
    }
    try {
        net::Runtime network;
        install_signals();
        const auto listener = socket(AF_INET, SOCK_STREAM, 0);
        if (listener == net::invalid) throw std::system_error(net::error(), "socket");
        run(listener, options);
        net::close(listener);
        return 0;
    } catch (const std::exception& error) {
        std::cerr << "sunstrike: " << error.what() << '\n';
        return 1;
    }
}
