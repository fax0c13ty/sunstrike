#include "sunstrike/commands.hpp"

#include <charconv>
#include <chrono>
#include <cstdint>
#include <optional>
#include <utility>

namespace sunstrike {
namespace {
using namespace std::chrono_literals;
using Millis = std::chrono::milliseconds;
constexpr auto nil = "$-1\r\n";
constexpr auto syntax = "-ERR invalid arguments; try HELP\r\n";
constexpr auto bad_time = "-ERR expected positive duration, e.g. 500ms, 30s, 2m, 1h or 7d (max 365d)\r\n";
constexpr auto help =
    "PING [message]\nSET key value [TTL duration | EX seconds | PX milliseconds] [NX]\n"
    "GET key\nGETDEL key\nDEL key\nEXISTS key\nPTTL key\nEXPIRE key duration\n"
    "INCR key\nINCRBY key amount\nDELIF key expected\nSETIF lockKey token dataKey value TTL duration\n"
    "OBSERVE route elapsed_us status bytes cache\nMETRICS\nDBSIZE\nQPUSH queue payload [DELAY duration] [DEDUP key]\n"
    "QID queue receipt\n"
    "QTAKE queue [LEASE duration]\nQACK queue receipt\nQLEN queue\n"
    "QRENEW queue receipt duration\nQFAIL queue receipt retries delay deadQueue\n"
    "USE path | USE /\nKEYS [prefix]\nQUEUES [prefix]\nSTATS\nSAVE\n"
    "PUBLISH channel message\nSUBSCRIBE channel\nWATCH key-prefix\n"
    "Duration: positive integer + ms, s, m, h or d (max 365d)";

bool matches(std::string_view input, std::string_view upper) {
    if (input.size() != upper.size()) return false;
    for (std::size_t i = 0; i < upper.size(); ++i) {
        char c = input[i];
        if (c >= 'a' && c <= 'z') c -= 'a' - 'A';
        if (c != upper[i]) return false;
    }
    return true;
}

std::optional<std::uint64_t> positive(std::string_view text) {
    std::uint64_t n{};
    auto [end, ec] = std::from_chars(text.data(), text.data() + text.size(), n);
    if (ec != std::errc{} || end != text.data() + text.size() || n == 0) return {};
    return n;
}

std::optional<Millis> duration(std::string_view text, Millis unit = 0ms) {
    if (unit == 0ms) {
        if (text.ends_with("ms")) { unit = 1ms; text.remove_suffix(2); }
        else {
            if (text.ends_with('s')) unit = 1s;
            else if (text.ends_with('m')) unit = 1min;
            else if (text.ends_with('h')) unit = 1h;
            else if (text.ends_with('d')) unit = 24h;
            else return {};
            text.remove_suffix(1);
        }
    }
    auto n = positive(text);
    if (!n || *n > static_cast<std::uint64_t>((365 * 24h) / unit)) return {};
    return unit * static_cast<Millis::rep>(*n);
}

std::string bulk(const std::string& value) {
    return "$" + std::to_string(value.size()) + "\r\n" + value + "\r\n";
}

std::string integer(auto value) {
    return ":" + std::to_string(value) + "\r\n";
}

bool parse_integer(std::string_view text, std::int64_t& value) {
    const auto end = text.data() + text.size();
    const auto [ptr, ec] = std::from_chars(text.data(), end, value);
    return ec == std::errc{} && ptr == end;
}

std::string increment(Broker& broker, const std::string& key, std::string_view amount, bool& dirty) {
    constexpr auto invalid = "-ERR expected signed 64-bit integer\r\n";
    std::int64_t delta{};
    if (!parse_integer(amount, delta)) return invalid;
    auto value = broker.increment(key, delta);
    if (!value) return invalid;
    dirty = true;
    return integer(*value);
}

std::string dispatch(Runtime& runtime, Session& session, std::vector<std::string>& a, bool& dirty) {
    auto& broker = runtime.broker;
    if (a.empty()) return syntax;
    const auto& cmd = a[0];
    const auto n = a.size();
    if (session.stream != Stream::none) return "-ERR dedicated stream; disconnect to stop\r\n";
    if (matches(cmd, "PING") && n <= 2) return n == 1 ? "+PONG\r\n" : bulk(a[1]);
    if (matches(cmd, "HELP") && n == 1) return bulk(help);
    if (matches(cmd, "OBSERVE") || matches(cmd, "METRICS")) return runtime.metrics.execute(a);
    if (matches(cmd, "USE") && n == 2) {
        if (a[1].size() > 256 || a[1].empty()) return syntax;
        session.prefix = a[1] == "/" ? "" : a[1];
        if (!session.prefix.empty() && !session.prefix.ends_with('/')) session.prefix += '/';
        return "+OK\r\n";
    }
    if (matches(cmd, "STATS") && n == 1) {
        return "*12\r\n" + bulk("keys") + integer(broker.size())
            + bulk("queues") + integer(broker.queues("").size())
            + bulk("bytes") + integer(broker.bytes()) + bulk("limit") + integer(runtime.limit)
            + bulk("clients") + integer(runtime.clients())
            + bulk("persistence") + integer(runtime.journal != nullptr);
    }
    if (matches(cmd, "SAVE") && n == 1) {
        if (!runtime.journal) return "-ERR start with --data-dir to enable snapshots\r\n";
        runtime.journal->checkpoint(broker.dump());
        broker.take_changes();
        return "+OK\r\n";
    }
    if (matches(cmd, "DBSIZE") && n == 1)
        return integer(session.prefix.empty() ? broker.size() : broker.keys(session.prefix).size());
    if (n <= 2 && (matches(cmd, "KEYS") || matches(cmd, "QUEUES"))) {
        auto prefix = session.prefix + (n == 2 ? a[1] : "");
        auto names = matches(cmd, "KEYS") ? broker.keys(prefix) : broker.queues(prefix);
        auto result = "*" + std::to_string(names.size()) + "\r\n";
        for (const auto& name : names) {
            result += bulk(name.substr(session.prefix.size()));
            if (result.size() > 8 * 1024 * 1024) return "-ERR narrow the prefix\r\n";
        }
        return result;
    }
    if (n == 2 && (matches(cmd, "SUBSCRIBE") || matches(cmd, "WATCH"))) {
        const bool watch = matches(cmd, "WATCH");
        session.stream = watch ? Stream::changes : Stream::channel;
        session.filter = session.prefix + a[1];
        return "*3\r\n" + bulk(watch ? "watch" : "subscribe") + bulk(a[1]) + ":1\r\n";
    }
    if (n >= 2 && !session.prefix.empty()) a[1].insert(0, session.prefix);
    if (matches(cmd, "PUBLISH") && n == 3)
        return integer(runtime.broadcast(Stream::channel, a[1], a[2]));
    if ((matches(cmd, "GET") || matches(cmd, "GETDEL")) && n == 2) {
        auto value = broker.get(a[1]);
        if (value && matches(cmd, "GETDEL")) dirty = broker.del(a[1]);
        return value ? bulk(*value) : nil;
    }
    if (matches(cmd, "INCR") && n == 2) return increment(broker, a[1], "1", dirty);
    if (matches(cmd, "INCRBY") && n == 3) return increment(broker, a[1], a[2], dirty);
    if (matches(cmd, "EXISTS") && n == 2) return integer(broker.pttl(a[1]) != -2);
    if (matches(cmd, "EXPIRE") && n == 3) {
        auto ttl = duration(a[2]);
        if (!ttl) return bad_time;
        auto value = broker.get(a[1]);
        if (!value) return integer(0);
        broker.set(a[1], std::move(*value), *ttl);
        dirty = true;
        return integer(1);
    }
    if ((matches(cmd, "DEL") && n == 2) || (matches(cmd, "DELIF") && n == 3)) {
        if (n == 3 && broker.get(a[1]) != a[2]) return integer(0);
        dirty = broker.del(a[1]);
        return integer(dirty);
    }
    if (matches(cmd, "SETIF") && n == 7 && matches(a[5], "TTL")) {
        auto ttl = duration(a[6]);
        if (!ttl) return bad_time;
        auto data_key = session.prefix + a[3];
        if (data_key == a[1]) return syntax;
        if (broker.get(a[1]) != a[2]) return integer(0);
        // Write first: a rejected allocation must leave the lock intact.
        broker.set(std::move(data_key), a[4], *ttl);
        broker.del(a[1]);
        dirty = true;
        return integer(1);
    }
    if (matches(cmd, "PTTL") && n == 2) return integer(broker.pttl(a[1]));
    if (matches(cmd, "SET") && n >= 3) {
        bool nx = false;
        Millis ttl{};
        for (std::size_t i = 3; i < n; ++i) {
            const auto& opt = a[i];
            if (matches(opt, "NX") && !nx) { nx = true; continue; }
            if (i + 1 == n || ttl != 0ms) return syntax;
            Millis unit{};
            if (matches(opt, "EX")) unit = 1s;
            else if (matches(opt, "PX")) unit = 1ms;
            else if (!matches(opt, "TTL")) return syntax;
            auto parsed = duration(a[++i], unit);
            if (!parsed) return bad_time;
            ttl = *parsed;
        }
        if (nx && broker.pttl(a[1]) != -2) return nil;
        broker.set(a[1], a[2], ttl);
        dirty = true;
        return "+OK\r\n";
    }
    if (matches(cmd, "QPUSH") && (n == 3 || n == 5 || n == 7)) {
        Millis delay{};
        std::string dedup;
        for (std::size_t i = 3; i < n; i += 2) {
            if (matches(a[i], "DELAY") && delay == 0ms) {
                auto value = duration(a[i + 1]);
                if (!value) return bad_time;
                delay = *value;
            } else if (matches(a[i], "DEDUP") && dedup.empty() && !a[i + 1].empty()) {
                dedup = a[i + 1];
            } else return syntax;
        }
        if (!dedup.empty()) {
            if (auto id = broker.outstanding_id(a[1], dedup)) return integer(*id);
        }
        dirty = true;
        return integer(broker.push(a[1], a[2], delay, std::move(dedup)));
    }
    if (matches(cmd, "QID") && n == 3) {
        auto receipt = positive(a[2]);
        if (!receipt) return syntax;
        auto id = broker.job_id(a[1], *receipt);
        return id ? integer(*id) : nil;
    }
    if (matches(cmd, "QTAKE") && (n == 2 || (n == 4 && matches(a[2], "LEASE")))) {
        auto lease = n == 4 ? duration(a[3]) : std::optional<Millis>{30s};
        if (!lease) return bad_time;
        auto job = broker.take(a[1], *lease);
        if (!job) return nil;
        dirty = true;
        return "*2\r\n" + integer(job->receipt) + bulk(job->payload);
    }
    if (matches(cmd, "QACK") && n == 3) {
        auto receipt = positive(a[2]);
        if (!receipt) return syntax;
        dirty = broker.ack(a[1], *receipt);
        return integer(dirty);
    }
    if (matches(cmd, "QRENEW") && n == 4) {
        const auto receipt = positive(a[2]);
        const auto lease = duration(a[3]);
        if (!receipt) return syntax;
        if (!lease) return bad_time;
        dirty = broker.renew(a[1], *receipt, *lease);
        return integer(dirty);
    }
    if (matches(cmd, "QFAIL") && n == 6) {
        const auto receipt = positive(a[2]);
        const auto delay = duration(a[4]);
        std::int64_t retries{};
        auto dead = session.prefix + a[5];
        if (!receipt || !parse_integer(a[3], retries) || retries < 0 || retries > 1000 ||
            a[5].empty() || dead == a[1]) return syntax;
        if (!delay) return bad_time;
        int result = broker.fail(a[1], *receipt, static_cast<unsigned>(retries), *delay, dead);
        dirty = result != 0;
        return integer(result);
    }
    if (matches(cmd, "QLEN") && n == 2) return integer(broker.depth(a[1]));
    return syntax;
}
} // namespace

std::string event_frame(Stream stream, const std::string& name, const std::string& data) {
    return "*3\r\n" + bulk(stream == Stream::channel ? "message" : "change")
        + bulk(name) + bulk(data);
}

std::string execute(Runtime& runtime, Session& session, std::vector<std::string>& args) {
    bool dirty = false;
    std::string result;
    try {
        result = dispatch(runtime, session, args, dirty);
    } catch (const std::length_error&) {
        return "-ERR memory limit exceeded\r\n";
    }
    // No reply or event reaches the network until the commit succeeds.
    // Disk failures propagate to main: never continue with divergent state.
    if (dirty && runtime.journal) {
        auto changes = runtime.broker.take_changes();
        if (!runtime.journal->append_changes(changes)) {
            runtime.journal->checkpoint(runtime.broker.dump());
            runtime.broker.take_changes();
        }
    }
    return result;
}
} // namespace sunstrike
