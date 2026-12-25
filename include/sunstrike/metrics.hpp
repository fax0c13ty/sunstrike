#pragma once

#include <chrono>
#include <cstdint>
#include <deque>
#include <map>
#include <mutex>
#include <string>
#include <vector>

namespace sunstrike {
class Metrics {
public:
    using Clock = std::chrono::steady_clock;
    Metrics() = default;
    explicit Metrics(Clock::time_point (*now)()) : now_(now) {}

    std::string execute(const std::vector<std::string>& args);

private:
    using Routes = std::map<std::string, std::size_t>;
    struct Observation {
        Clock::time_point time;
        Routes::iterator route;
        std::uint64_t elapsed_us;
        std::uint64_t bytes;
        std::size_t cache;
        bool error;
    };

    void expire(Clock::time_point now);
    std::string report() const;

    Clock::time_point (*now_)() = Clock::now;
    std::mutex mutex_;
    Routes routes_; // Intern route names while referenced by the window.
    std::deque<Observation> window_;
    std::uint64_t bytes_ = 0;
};
} // namespace sunstrike
