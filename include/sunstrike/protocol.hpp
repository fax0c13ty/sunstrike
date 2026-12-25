#pragma once

#include <cstddef>
#include <stdexcept>
#include <string>
#include <string_view>
#include <vector>

namespace sunstrike {
struct Request {
    std::size_t consumed{};
    std::vector<std::string> args;
};

// A partial frame consumes no input. Invalid frames throw std::invalid_argument.
Request parse(std::string_view buffer);
std::string encode_request(const std::vector<std::string>& args);
} // namespace sunstrike
