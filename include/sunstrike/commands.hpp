#pragma once

#include "sunstrike/broker.hpp"
#include "sunstrike/journal.hpp"
#include "sunstrike/metrics.hpp"

#include <functional>
#include <string>
#include <vector>

namespace sunstrike {
enum class Stream { none, channel, changes };

struct Session {
    std::string prefix;
    Stream stream = Stream::none;
    std::string filter;
};

struct Runtime {
    Broker& broker;
    Journal* journal;
    std::size_t limit;
    std::function<std::size_t()> clients;
    std::function<std::size_t(Stream, const std::string&, const std::string&)> broadcast;
    Metrics metrics{};
};

std::string event_frame(Stream stream, const std::string& name, const std::string& data);
std::string execute(Runtime& runtime, Session& session, std::vector<std::string>& args);
} // namespace sunstrike
