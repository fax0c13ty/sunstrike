#pragma once

#include <cerrno>
#include <csignal>
#include <system_error>

#ifdef _WIN32
#include <winsock2.h>
#include <ws2tcpip.h>
#include <io.h>
#else
#include <arpa/inet.h>
#include <netinet/in.h>
#include <poll.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>
#endif

namespace net {
#ifdef _WIN32
using Socket = SOCKET;
constexpr Socket invalid = INVALID_SOCKET;
constexpr int both = SD_BOTH;
inline void close(Socket fd) { closesocket(fd); }
inline bool interrupted() { return WSAGetLastError() == WSAEINTR; }
inline bool terminal(int fd) { return _isatty(fd); }
inline std::error_code error() { return {WSAGetLastError(), std::system_category()}; }
struct Runtime {
    Runtime() {
        WSADATA data{};
        if (int status = WSAStartup(MAKEWORD(2, 2), &data))
            throw std::system_error(status, std::system_category(), "WSAStartup");
    }
    ~Runtime() { WSACleanup(); }
};
#else
using Socket = int;
constexpr Socket invalid = -1;
constexpr int both = SHUT_RDWR;
inline void close(Socket fd) { ::close(fd); }
inline bool interrupted() { return errno == EINTR; }
inline bool terminal(int fd) { return ::isatty(fd); }
inline std::error_code error() { return {errno, std::generic_category()}; }
struct Runtime {
    Runtime() { std::signal(SIGPIPE, SIG_IGN); }
};
#endif
}
