#include "sunstrike/protocol.hpp"

#include "network.hpp"

#include <algorithm>
#include <cerrno>
#include <charconv>
#include <cctype>
#include <csignal>
#include <cstdint>
#include <iostream>
#include <stdexcept>
#include <string>
#include <string_view>
#include <system_error>
#include <vector>

namespace {

using Args = std::vector<std::string>;
constexpr std::size_t max_request = 1024 * 1024;
constexpr std::string_view help = R"(Usage: sunstrike-cli [--port 6380 | --socket PATH] [COMMAND arg ...]
Without COMMAND, read commands from stdin, one per line.
Use single or double quotes for spaces, or backslash escapes (\n, \r, \t).

  PING [message]
  SET key value [TTL 30s | EX seconds | PX milliseconds] [NX]
  GET key
  GETDEL key
  DEL key
  DELIF key expected
  SETIF lockKey token dataKey value TTL duration
  INCR key
  INCRBY key amount
  EXISTS key
  EXPIRE key duration
  PTTL key
  DBSIZE
  QPUSH queue payload [DELAY 1s] [DEDUP key]
  QTAKE queue [LEASE 30s]
  QID queue receipt
  QRENEW queue receipt 30s
  QFAIL queue receipt retries delay deadQueue
  QACK queue receipt
  QLEN queue
  USE path | USE /
  KEYS [prefix]
  QUEUES [prefix]
  PUBLISH channel message
  SUBSCRIBE channel      (Ctrl+C to stop)
  WATCH key-prefix       (Ctrl+C to stop)
  STATS
  OBSERVE route elapsed_us status bytes cache
  METRICS
  SAVE
  HELP
  EXIT
)";

Args split(std::string_view line) {
    Args args;
    char quote = 0;
    bool in_word = false;
    for (std::size_t i = 0; i < line.size(); ++i) {
        char c = line[i];
        if (!quote && std::isspace(static_cast<unsigned char>(c))) {
            in_word = false;
            continue;
        }
        if (!in_word) {
            args.emplace_back();
            in_word = true;
        }
        if (c == '\\') {
            if (++i == line.size()) throw std::invalid_argument("trailing backslash");
            c = line[i];
            if (c == 'n') c = '\n';
            else if (c == 'r') c = '\r';
            else if (c == 't') c = '\t';
        } else if (c == quote && quote) {
            quote = 0;
            continue;
        } else if (!quote && (c == '\'' || c == '"')) {
            quote = c;
            continue;
        }
        args.back() += c;
    }
    if (quote) throw std::invalid_argument("unterminated quote");
    return args;
}

[[noreturn]] void socket_error(const char* operation) {
    throw std::system_error(net::error(), operation);
}

class Client {
    net::Socket fd_ = net::invalid;
    std::uint16_t port_;
    std::string_view socket_path_;
    char buffer_[8192];
    std::string_view unread_;

    void connect_server() {
        if (!socket_path_.empty()) {
#ifdef _WIN32
            throw std::runtime_error("Use --port instead of --socket on Windows");
#else
            sockaddr_un addr{};
            if (socket_path_.size() >= sizeof addr.sun_path)
                throw std::runtime_error("--socket path too long");
            addr.sun_family = AF_UNIX;
            std::copy(socket_path_.begin(), socket_path_.end(), addr.sun_path);
            fd_ = ::socket(AF_UNIX, SOCK_STREAM, 0);
            if (fd_ < 0) socket_error("socket");
            if (::connect(fd_, reinterpret_cast<sockaddr*>(&addr), sizeof addr) < 0)
                socket_error("connect to UNIX socket");
            return;
#endif
        }
        sockaddr_in addr{};
        addr.sin_family = AF_INET;
        addr.sin_port = htons(port_);
        addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
        fd_ = ::socket(AF_INET, SOCK_STREAM, 0);
        if (fd_ == net::invalid) socket_error("socket");
        if (::connect(fd_, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) < 0) {
            throw std::system_error(net::error(),
                                    "connect to 127.0.0.1:" + std::to_string(port_));
        }
    }

    void send_all(std::string_view data) {
        while (!data.empty()) {
            const auto n = ::send(fd_, data.data(), data.size(), 0);
            if (n < 0 && net::interrupted()) continue;
            if (n < 0) socket_error("send");
            if (!n) throw std::runtime_error("connection closed during send");
            data.remove_prefix(static_cast<std::size_t>(n));
        }
    }

    void fill() {
        while (unread_.empty()) {
            const auto n = ::recv(fd_, buffer_, sizeof(buffer_), 0);
            if (n < 0 && net::interrupted()) continue;
            if (n < 0) socket_error("receive");
            if (!n) throw std::runtime_error("server closed connection before completing reply");
            unread_ = {buffer_, static_cast<std::size_t>(n)};
        }
    }

    char byte() {
        fill();
        char c = unread_.front();
        unread_.remove_prefix(1);
        return c;
    }

    void expect(char c) {
        if (byte() != c) throw std::runtime_error("invalid RESP line ending");
    }

    std::string line() {
        std::string result;
        for (char c = byte(); c != '\r'; c = byte()) {
            if (c == '\n' || result.size() >= max_request)
                throw std::runtime_error("invalid RESP line");
            result += c;
        }
        expect('\n');
        return result;
    }

    // Stream bulk data without allocating based on a server-supplied length.
    void bulk(std::uint64_t remaining) {
        while (remaining) {
            fill();
            const auto n = std::min<std::uint64_t>(remaining, unread_.size());
            std::cout << unread_.substr(0, n);
            unread_.remove_prefix(n);
            remaining -= n;
        }
        expect('\r');
        expect('\n');
        std::cout << '\n';
    }

    bool reply(unsigned depth = 0) {
        if (depth > 64) throw std::runtime_error("RESP nesting too deep");
        const char type = byte();
        const auto text = line();
        if (type == '-') {
            std::cerr << "Error: " << text << '\n';
            return false;
        }
        if (type == '+' || type == ':') {
            std::cout << text << '\n';
            return true;
        }
        if (type != '$' && type != '*') throw std::runtime_error("unknown RESP reply type");
        std::int64_t size;
        const auto end = text.data() + text.size();
        const auto [ptr, ec] = std::from_chars(text.data(), end, size);
        if (ec != std::errc{} || ptr != end || size < -1)
            throw std::runtime_error("invalid RESP length");
        if (size == -1) {
            std::cout << "(nil)\n";
        } else if (type == '$') {
            bulk(static_cast<std::uint64_t>(size));
        } else {
            if (!size) std::cout << "(empty array)\n";
            bool ok = true;
            for (std::int64_t i = 0; i < size; ++i) {
                if (net::terminal(1)) std::cout << i + 1 << ") ";
                if (!reply(depth + 1)) ok = false;
            }
            return ok;
        }
        return true;
    }

public:
    Client(std::uint16_t port, std::string_view socket_path) : port_(port), socket_path_(socket_path) {}
    Client(const Client&) = delete;
    Client& operator=(const Client&) = delete;
    ~Client() {
        if (fd_ != net::invalid) net::close(fd_);
    }

    bool run(const Args& args) {
        const auto request = sunstrike::encode_request(args);
        if (fd_ == net::invalid) connect_server();
        send_all(request);
        const bool ok = reply();
        std::cout.flush();
        auto command = args.front();
        for (auto& c : command) c = static_cast<char>(std::toupper(static_cast<unsigned char>(c)));
        if (ok && (command == "SUBSCRIBE" || command == "WATCH")) {
            while (reply()) std::cout.flush();
            return false;
        }
        return ok;
    }
};

int session(Client& client) {
    const bool interactive = net::terminal(0);
    bool ok = true;
    std::string input;
    while (true) {
        if (interactive) std::cout << "sunstrike> " << std::flush;
        if (!std::getline(std::cin, input)) {
            if (!std::cin.eof()) throw std::runtime_error("cannot read stdin");
            break;
        }
        Args args;
        try {
            args = split(input);
        } catch (const std::invalid_argument& e) {
            std::cerr << "Error: " << e.what() << '\n';
            ok = false;
            continue;
        }
        if (args.empty()) continue;
        if (args.size() == 1) {
            auto cmd = args.front();
            for (char& c : cmd) c = static_cast<char>(std::tolower(static_cast<unsigned char>(c)));
            if (cmd == "exit" || cmd == "quit") break;
            if (cmd == "help") {
                std::cout << help << std::flush;
                continue;
            }
        }
        try {
            if (!client.run(args)) ok = false;
        } catch (const std::invalid_argument& e) {
            std::cerr << "Error: " << e.what() << '\n';
            ok = false;
        }
    }
    return (interactive || ok) ? 0 : 1;
}

} // namespace

int main(int argc, char** argv) {
    int first = 1;
    unsigned port = 6380;
    std::string_view socket_path;
    if (first < argc && std::string_view(argv[first]) == "--socket") {
        if (++first == argc || !*argv[first]) {
            std::cerr << "Error: --socket requires a path\n";
            return 2;
        }
        socket_path = argv[first++];
    } else if (first < argc && std::string_view(argv[first]) == "--port") {
        ++first;
        const std::string_view value = first < argc ? argv[first++] : "";
        const auto end = value.data() + value.size();
        const auto [ptr, ec] = std::from_chars(value.data(), end, port);
        if (ec != std::errc{} || ptr != end || port == 0 || port > 65535) {
            std::cerr << "Error: --port requires a number from 1 to 65535\n";
            return 2;
        }
    }
    if (first < argc && (std::string_view(argv[first]) == "--help" ||
                         std::string_view(argv[first]) == "-h")) {
        std::cout << help;
        return 0;
    }
    try {
        net::Runtime network;
        Client client(static_cast<std::uint16_t>(port), socket_path);
        if (first == argc) return session(client);
        return client.run(Args(argv + first, argv + argc)) ? 0 : 1;
    } catch (const std::exception& e) {
        std::cerr << "Error: " << e.what() << '\n';
        return 1;
    }
}
