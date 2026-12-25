#include "sunstrike/metrics.hpp"

#include <algorithm>
#include <array>
#include <charconv>
#include <iomanip>
#include <limits>
#include <locale>
#include <sstream>
#include <string_view>

namespace sunstrike {
namespace {
constexpr std::chrono::seconds window{60};
constexpr std::size_t max_routes = 256;
constexpr std::size_t max_route_bytes = 512;
// Reject overload rather than silently evicting unexpired observations.
constexpr std::size_t max_observations = 1'000'000;
constexpr std::array<std::string_view, 4> caches{"hit", "miss", "stale", "bypass"};

bool matches(std::string_view text, std::string_view upper) {
    if (text.size() != upper.size()) return false;
    for (std::size_t i = 0; i < text.size(); ++i) {
        char c = text[i];
        if (c >= 'a' && c <= 'z') c -= 'a' - 'A';
        if (c != upper[i]) return false;
    }
    return true;
}

bool number(std::string_view text, std::uint64_t& value) {
    auto [end, ec] = std::from_chars(text.data(), text.data() + text.size(), value);
    return ec == std::errc{} && end == text.data() + text.size();
}

// RESP arguments can contain arbitrary bytes; JSON strings must be UTF-8.
bool valid_utf8(std::string_view text) {
    while (!text.empty()) {
        unsigned char c = text.front();
        text.remove_prefix(1);
        if (c < 0x80) continue;
        if (c < 0xc2 || c > 0xf4) return false;
        unsigned count = c < 0xe0 ? 1 : c < 0xf0 ? 2 : 3;
        if (text.size() < count) return false;
        unsigned char next = text.front();
        if ((c == 0xe0 && next < 0xa0) || (c == 0xed && next >= 0xa0) ||
            (c == 0xf0 && next < 0x90) || (c == 0xf4 && next >= 0x90)) return false;
        for (unsigned i = 0; i < count; ++i) {
            if ((text[i] & 0xc0) != 0x80) return false;
        }
        text.remove_prefix(count);
    }
    return true;
}

std::string escaped(std::string_view route) {
    constexpr char hex[] = "0123456789abcdef";
    std::string out;
    for (unsigned char c : route) {
        if (c < 0x20) {
            out += "\\u00";
            out += hex[c >> 4];
            out += hex[c & 15];
        } else {
            if (c == '"' || c == '\\') out += '\\';
            out += static_cast<char>(c);
        }
    }
    return out;
}

struct Summary {
    std::vector<std::uint64_t> times;
    std::array<std::size_t, caches.size()> counts{};
    std::size_t errors = 0;

    void add(std::uint64_t elapsed, std::size_t cache, bool error) {
        times.push_back(elapsed);
        ++counts[cache];
        errors += error;
    }

    double percentile(unsigned p) {
        if (times.empty()) return 0;
        auto rank = times.begin() + (times.size() * p - 1) / 100;
        std::nth_element(times.begin(), rank, times.end());
        return static_cast<double>(*rank) / 1000;
    }
};
} // namespace

void Metrics::expire(Clock::time_point now) {
    while (!window_.empty() && now - window_.front().time >= window) {
        const auto& old = window_.front();
        bytes_ -= old.bytes;
        if (--old.route->second == 0) routes_.erase(old.route);
        window_.pop_front();
    }
}

std::string Metrics::execute(const std::vector<std::string>& args) {
    std::lock_guard lock(mutex_);
    const auto now = now_();
    expire(now);
    if (args.size() == 1 && matches(args[0], "METRICS")) return report();
    if (args.size() != 6 || !matches(args[0], "OBSERVE"))
        return "-ERR expected METRICS or OBSERVE route elapsed_us status bytes cache\r\n";

    const auto& name = args[1];
    if (name.empty() || name.size() > max_route_bytes || !valid_utf8(name))
        return "-ERR expected UTF-8 route of 1 to 512 bytes\r\n";
    std::uint64_t elapsed, status, bytes;
    if (!number(args[2], elapsed) || !number(args[3], status) || status < 100 || status > 599 ||
        !number(args[4], bytes) || bytes > std::numeric_limits<std::uint64_t>::max() - bytes_)
        return "-ERR invalid elapsed_us, HTTP status or byte count\r\n";
    auto cache = std::find(caches.begin(), caches.end(), args[5]);
    if (cache == caches.end()) return "-ERR expected hit, miss, stale or bypass\r\n";
    if (window_.size() >= max_observations) return "-ERR metrics window full\r\n";
    if (routes_.size() >= max_routes && !routes_.contains(name))
        return "-ERR metrics route limit reached\r\n";

    auto route = routes_.try_emplace(name, 0).first;
    window_.push_back({now, route, elapsed, bytes,
                       static_cast<std::size_t>(cache - caches.begin()), status >= 400});
    ++route->second;
    bytes_ += bytes;
    return "+OK\r\n";
}

std::string Metrics::report() const {
    Summary total;
    total.times.reserve(window_.size());
    std::map<std::string_view, Summary> endpoints;
    for (const auto& [name, count] : routes_) endpoints[name].times.reserve(count);
    for (const auto& item : window_) {
        total.add(item.elapsed_us, item.cache, item.error);
        endpoints.at(item.route->first).add(item.elapsed_us, item.cache, item.error);
    }

    std::ostringstream out;
    out.imbue(std::locale::classic());
    out << std::fixed << std::setprecision(6)
        << "{\"window_s\":" << window.count() << ",\"requests\":" << window_.size()
        << ",\"rps\":" << static_cast<double>(window_.size()) / window.count()
        << std::setprecision(3)
        << ",\"p50_ms\":" << total.percentile(50)
        << ",\"p95_ms\":" << total.percentile(95)
        << ",\"p99_ms\":" << total.percentile(99)
        << ",\"hits\":" << total.counts[0] << ",\"misses\":" << total.counts[1]
        << ",\"stale\":" << total.counts[2] << ",\"bypass\":" << total.counts[3]
        << ",\"errors\":" << total.errors << ",\"bytes\":" << bytes_ << ",\"endpoints\":[";
    bool first = true;
    for (auto& [name, endpoint] : endpoints) {
        if (!first) out << ',';
        first = false;
        out << "{\"route\":\"" << escaped(name) << "\",\"requests\":" << endpoint.times.size()
            << ",\"p95_ms\":" << endpoint.percentile(95)
            << ",\"hits\":" << endpoint.counts[0] << ",\"misses\":" << endpoint.counts[1]
            << ",\"errors\":" << endpoint.errors << '}';
    }
    out << "]}";
    auto json = out.str();
    return "$" + std::to_string(json.size()) + "\r\n" + json + "\r\n";
}
} // namespace sunstrike
