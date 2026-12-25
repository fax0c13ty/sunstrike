#include "sunstrike/protocol.hpp"

#include <array>
#include <charconv>

namespace sunstrike {
namespace {
constexpr std::size_t max_frame = 1 << 20;
constexpr std::size_t max_args = 16;

bool read_length(std::string_view input, std::size_t& pos, char marker, std::size_t& out) {
    if (pos == input.size()) return false;
    if (input[pos++] != marker) throw std::invalid_argument("unexpected RESP type");
    const auto end = input.find('\r', pos);
    if (end == input.npos || end + 1 == input.size()) {
        if (input.size() - pos > 11) throw std::invalid_argument("length too long");
        return false;
    }
    const auto last = input.data() + end;
    auto [ptr, ec] = std::from_chars(input.data() + pos, last, out);
    if (ec != std::errc{} || ptr != last || input[end + 1] != '\n' || end - pos > 10)
        throw std::invalid_argument("invalid RESP length");
    pos = end + 2;
    return true;
}
} // namespace

Request parse(std::string_view input) {
    std::size_t pos = 0, count = 0;
    if (!read_length(input, pos, '*', count)) return {};
    if (count == 0 || count > max_args) throw std::invalid_argument("invalid argument count");

    // Materialize arguments only once the entire frame has arrived.
    std::array<std::string_view, max_args> parts;
    for (std::size_t i = 0; i < count; ++i) {
        std::size_t len = 0;
        if (!read_length(input, pos, '$', len)) return {};
        if (len > max_frame || pos + len + 2 > max_frame)
            throw std::invalid_argument("request exceeds 1 MiB");
        if (input.size() < pos + len + 2) return {};
        parts[i] = input.substr(pos, len);
        pos += len;
        if (input.substr(pos, 2) != "\r\n") throw std::invalid_argument("missing CRLF");
        pos += 2;
    }
    Request result{pos, {}};
    result.args.reserve(count);
    for (std::size_t i = 0; i < count; ++i) result.args.emplace_back(parts[i]);
    return result;
}

std::string encode_request(const std::vector<std::string>& args) {
    if (args.empty() || args.size() > max_args) throw std::invalid_argument("invalid argument count");
    std::string frame = "*" + std::to_string(args.size()) + "\r\n";
    for (const auto& arg : args) {
        frame += "$" + std::to_string(arg.size()) + "\r\n";
        if (frame.size() + arg.size() + 2 > max_frame)
            throw std::invalid_argument("request exceeds 1 MiB");
        frame += arg;
        frame += "\r\n";
    }
    return frame;
}
} // namespace sunstrike
